"""NVMe 温度监控与健康度查询模块"""
import os
import re
import subprocess
import time

from app_state import state


# 缓存 TTL：sudo nvme smart-log 每 5 秒被 _update_nvme_temp_history 触发
# 每次执行都 spawn sudo + pam session，高频调用会拖垮系统（journalctl 刷屏、Flask 响应超时）
# 节流到 30 秒一次，温度历史采样仍足够（历史本身按调用追加，非实时）
NVME_CACHE_TTL = 30


def parse_nvme_temperature(val):
    """解析 nvme smart-log 的 temperature 字段值，统一返回整数摄氏度（失败返回 None）。

    ⚠️ nvme-cli 2.x 会随 LANG 本地化温度单位（2026-12-17 R9 实测）：
        LANG=C            -> "61 °C (334 K)"
        LANG=en_US.UTF-8  -> "141 °F (334 K)"   ← teslausb-web 服务环境即如此
    所以不能"取第一个整数"（会把华氏度当摄氏度显示），必须按单位识别：
        °C / C → 直接取整；°F / F → (F-32)*5/9；括号里的 K → K-273.15。
    都识别不到就返回 None（宁可显示 — 也不显示错值）。
    """
    s = val or ''
    m = re.search(r'(-?\d+(?:\.\d+)?)\s*(?:°|℃|Â°|\?)?\s*F\b', s)
    if m:
        return int(round((float(m.group(1)) - 32.0) * 5.0 / 9.0))
    m = re.search(r'(-?\d+(?:\.\d+)?)\s*(?:°|℃|Â°|\?)?\s*C\b', s)
    if m:
        return int(round(float(m.group(1))))
    m = re.search(r'\((-?\d+(?:\.\d+)?)\s*K\)', s)
    if m:
        return int(round(float(m.group(1)) - 273.15))
    return None


def _refresh_nvme_cache(force=False):
    """运行一次 nvme smart-log，同时解析温度和健康数据并缓存

    Args:
        force: 强制刷新（忽略 TTL）。默认节流 30 秒。
    """
    # 节流：缓存 30 秒内已刷新则直接返回，避免高频 sudo nvme smart-log
    if not force:
        with state.nvme_cache_lock:
            cached = getattr(state, 'nvme_cache', None)
            if cached and cached.get('timestamp') and \
               (time.time() - cached['timestamp']) < NVME_CACHE_TTL:
                return
    try:
        # 固定 C locale：nvme-cli 2.x 在 en_US.UTF-8 下会把温度打成 °F（见
        # parse_nvme_temperature 注释）。这里同时锁 locale + 按单位解析，双保险。
        result = subprocess.run(
            ['sudo', '-n', 'nvme', 'smart-log', '/dev/nvme0'],
            capture_output=True, text=True, timeout=5,
            env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'}
        )
        if result.returncode != 0:
            return
        raw_output = result.stdout
        now = time.time()

        # 解析温度
        temp = None
        health = {
            'available': False, 'percentage_used': None, 'available_spare': None,
            'critical_warning': None, 'power_on_hours': None,
            'data_units_written_gb': None, 'data_units_written_bytes': None, 'health_pct': None,
        }
        def _first_int(s):
            m = re.search(r'-?\d+', s)
            return int(m.group(0)) if m else None

        # nvme-cli 2.x（R9 trixie 2.13）输出与 1.x（R5 bullseye）不同，逐项兼容：
        #   temperature        : 58 °C (331 K) / 英文环境 136 °F (331 K) ← 单位随 LANG 变
        #   Data Units Written : 72815325 (37.28 TB)  ← key 带空格、val 带括注
        #   percentage_used    : 21% / available_spare : 100%
        for line in raw_output.split('\n'):
            if ':' not in line:
                continue
            key_raw, val = line.split(':', 1)
            key = key_raw.strip().lower().replace(' ', '_')

            if key == 'temperature':
                v = parse_nvme_temperature(val)
                if v is not None:
                    temp = v
            elif key == 'percentage_used':
                health['percentage_used'] = _first_int(val)
            elif key == 'available_spare':
                health['available_spare'] = _first_int(val)
            elif key == 'critical_warning':
                health['critical_warning'] = _first_int(val)
            elif key == 'power_on_hours':
                health['power_on_hours'] = _first_int(val)
            elif key == 'data_units_written':
                raw_int = _first_int(val)
                if raw_int is not None:
                    health['data_units_written_gb'] = round(raw_int * 1000 * 512 / (1024**3), 1)
                    health['data_units_written_bytes'] = raw_int * 1000 * 512

        if temp is not None:
            health['available'] = True
            if health['percentage_used'] is not None:
                health['health_pct'] = 100 - health['percentage_used']

        with state.nvme_cache_lock:
            state.nvme_cache = {'raw_output': raw_output, 'timestamp': now,
                           'temp': temp, 'health': health}
    except Exception:
        pass

def _get_nvme_cache():
    """获取缓存的 NVMe 数据（不主动刷新，由 broadcaster 定期刷新）"""
    with state.nvme_cache_lock:
        return state.nvme_cache.copy()

def _read_nvme_temp_raw():
    """读取 NVMe 温度（从缓存）"""
    cache = _get_nvme_cache()
    return cache.get('temp')

def get_nvme_temperature():
    """获取 NVMe 当前温度"""
    return _read_nvme_temp_raw()

def _update_nvme_temp_history():
    """更新 NVMe 温度历史（由 broadcaster 调用 — 统一刷新缓存 + 历史）"""
    _refresh_nvme_cache()
    cache = _get_nvme_cache()
    temp = cache.get('temp')
    if temp is not None:
        with state.nvme_temp_lock:
            state.nvme_temp_history.append(temp)
            if len(state.nvme_temp_history) > state.NVME_TEMP_MAX_HISTORY:
                state.nvme_temp_history.pop(0)

def get_nvme_temperature_fields():
    """获取 NVMe 温度统计：当前 / 最低 / 平均 / 最高"""
    cache = _get_nvme_cache()
    current = cache.get('temp')
    with state.nvme_temp_lock:
        if state.nvme_temp_history:
            return {
                'current': current,
                'min': round(min(state.nvme_temp_history), 1),
                'avg': round(sum(state.nvme_temp_history) / len(state.nvme_temp_history), 1),
                'max': round(max(state.nvme_temp_history), 1)
            }
    if current is not None:
        return {'current': current, 'min': current, 'avg': current, 'max': current}
    return {'current': None, 'min': None, 'avg': None, 'max': None}

def get_nvme_health():
    """获取 NVMe SMART 健康度数据（从缓存读取，由 broadcaster 定期刷新）"""
    cache = _get_nvme_cache()
    h = cache.get('health')
    if h and h.get('available'):
        return h
    return {
        'available': False, 'percentage_used': None, 'available_spare': None,
        'critical_warning': None, 'power_on_hours': None,
        'data_units_written_gb': None, 'data_units_written_bytes': None, 'health_pct': None,
    }

def fmt_power_on_hours(hours):
    """格式化通电时间: 1240h → '51天16小时' | 9500h → '1年1月10天20小时'"""
    if hours is None:
        return '—'
    hours = int(hours)
    days = hours // 24
    rem_hours = hours % 24
    if days >= 365:
        years = days // 365
        rem_days = days % 365
        months = rem_days // 30
        days_left = rem_days % 30
        parts = []
        if years > 0: parts.append(f'{years}年')
        if months > 0: parts.append(f'{months}月')
        if days_left > 0: parts.append(f'{days_left}天')
        return ''.join(parts)
    if days > 0:
        if rem_hours > 0:
            return f'{days}天{rem_hours}小时'
        return f'{days}天'
    return f'{hours}小时'

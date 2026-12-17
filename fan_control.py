#!/usr/bin/env python3
"""风扇温控服务 — 独立于看门狗，每5秒根据温度调整风扇转速

分工（v0.4.0.1，R9 实测）：
  - < 60°C：本服务按 data/fan_curve.json 曲线写 hwmon pwm1（低速常转）
  - ≥ 60°C：让位给内核 thermal step_wise（DT trip_point_0=60°C，经 cooling_device
            "pwm-fan" 按 cooling-levels 0/50/102/170/255 接管，避免两个 writer 互相覆盖）
  - ≤ 56°C：带滞回恢复由本服务接管（防止 60°C 边缘来回切换）
  - pwm1_enable：本服务控温时必须为 1（manual）；让位内核时切 2（automatic）。
    R9 的 pwm-fan 驱动开机默认 2，此时写 pwm1 会被内核 thermal 覆盖回 0
    （v0.4.0.3 实测：不切模式则 pwm1 在 0↔90 抖动、页面显示 0）。
"""
import glob, json, os, time

PWM_PATH = None
PWM_ENABLE_PATH = None
TEMP_PATH = None
CURVE_FILE = '/opt/radxa_data/teslausb/data/fan_curve.json'

YIELD_TEMP = 60.0        # 内核 pwm-fan cooling trip（thermal_zone0 trip_point_0_temp=60000）
RESUME_TEMP = 56.0       # 回差
LOWEST_PWM_DEFAULT = 90  # R9 实测 50/255(≈20%) 在该风扇临界起转区会"转一下停一下"

_yielding = False
_mode = None             # 已写入的 pwm1_enable 值（None=尚未设置）


def _find_hwmon():
    """自动检测 PWM 和温度路径。

    PWM 按 hwmon name == 'pwmfan' 匹配，不写死序号 —— R5 上 pwmfan 是 hwmon9，
    R9 上变成 hwmon1（hwmon 枚举顺序随机）。
    """
    global PWM_PATH, PWM_ENABLE_PATH, TEMP_PATH
    candidates = []
    for base in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
        pwm = os.path.join(base, 'pwm1')
        if not os.path.exists(pwm):
            continue
        name = ''
        try:
            with open(os.path.join(base, 'name'), 'r') as f:
                name = f.read().strip()
        except Exception:
            pass
        candidates.append((name, pwm))
    chosen = None
    for name, pwm in candidates:
        if name == 'pwmfan':
            chosen = pwm
            break
    if not chosen and candidates:
        chosen = candidates[0][1]
    if chosen:
        PWM_PATH = chosen
        en = os.path.join(os.path.dirname(chosen), 'pwm1_enable')
        PWM_ENABLE_PATH = en if os.path.exists(en) else None
    # CPU 温度
    for tp in ['/sys/class/thermal/thermal_zone0/temp', '/sys/class/hwmon/hwmon0/temp1_input']:
        if os.path.exists(tp):
            TEMP_PATH = tp
            break


def _has_kernel_fan_cooling():
    """内核是否把风扇注册成 thermal cooling device（有才让位，没有就全程自己控）"""
    for p in glob.glob('/sys/class/thermal/cooling_device*/type'):
        try:
            with open(p, 'r') as f:
                if f.read().strip() == 'pwm-fan':
                    return True
        except Exception:
            pass
    return False


def _set_pwm_mode(mode):
    """切换 pwm1_enable：1=manual（本服务写 pwm1 生效），2=automatic（内核 thermal 控）。

    R9 的 pwm-fan 驱动开机默认 2，此时用户态写 pwm1 会被内核覆盖回 0 →
    必须显式切 1。旧内核没有 pwm1_enable 文件时跳过，保持原行为（R5 兼容）。
    仅在模式变化时写一次（_mode 缓存），写失败不记缓存、下轮重试。
    """
    global _mode
    if _mode == mode:
        return
    if not PWM_ENABLE_PATH:
        _mode = mode
        return
    try:
        with open(PWM_ENABLE_PATH, 'w') as f:
            f.write(str(mode))
        _mode = mode
    except Exception:
        pass


def _read_temp():
    try:
        with open(TEMP_PATH, 'r') as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


def _load_curve():
    defaults = {
        'curve': [
            {'temp': 55, 'pwm': 102},
            {'temp': 60, 'pwm': 170},
            {'temp': 65, 'pwm': 210},
            {'temp': 70, 'pwm': 255},
        ],
        'lowest_pwm': LOWEST_PWM_DEFAULT,
    }
    try:
        with open(CURVE_FILE, 'r') as f:
            saved = json.load(f)
        if saved.get('curve'):
            return saved
    except Exception:
        pass
    return defaults


def apply_curve():
    """读温度 + 匹配曲线 + 写 PWM（≥60°C 让位内核，≤56°C 恢复）"""
    global _yielding
    if not PWM_PATH or not TEMP_PATH:
        _find_hwmon()
    if not PWM_PATH or not TEMP_PATH:
        return
    try:
        temp = _read_temp()
        if temp is None:
            return
        if _has_kernel_fan_cooling():
            if not _yielding and temp >= YIELD_TEMP:
                _yielding = True
                _set_pwm_mode(2)  # 交给内核 thermal 自动控（automatic）
                print(f'[fan_control] {temp:.1f}C >= {YIELD_TEMP:.0f}C -> yield to kernel thermal step_wise', flush=True)
                return
            if _yielding:
                if temp > RESUME_TEMP:
                    _set_pwm_mode(2)  # 写失败时下轮重试（_mode 未缓存）
                    return
                _yielding = False
                print(f'[fan_control] {temp:.1f}C <= {RESUME_TEMP:.0f}C -> resume PWM control', flush=True)
        # 本服务控温：先确保 manual 模式，否则写 pwm1 会被内核覆盖
        _set_pwm_mode(1)
        curve = _load_curve()
        target = curve.get('lowest_pwm', LOWEST_PWM_DEFAULT)
        for entry in sorted(curve.get('curve', []), key=lambda e: e['temp']):
            if temp >= entry['temp']:
                target = entry['pwm']
        with open(PWM_PATH, 'w') as f:
            f.write(str(target))
    except Exception:
        pass


if __name__ == '__main__':
    _find_hwmon()
    print(f'[fan_control] PWM={PWM_PATH} ENABLE={PWM_ENABLE_PATH} TEMP={TEMP_PATH}')
    while True:
        apply_curve()
        time.sleep(5)

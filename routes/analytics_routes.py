import os, json, time, subprocess, threading
from datetime import datetime
from flask import Blueprint, render_template, request, jsonify, Response, send_file, send_from_directory, redirect, url_for
from app_state import state

from cloud_archive_service import get_sync_stats
from utils.app_helpers import get_system_stats
from utils.hardware_stats import get_all_disks, get_cpu_temperature, get_gpu_temperature_fields, get_nvme_total_disk
from utils.nvme_monitor import get_nvme_temperature_fields
from utils.system_info import get_system_uptime, get_wifi_info
import utils.system_info
import utils.hardware_stats
import utils.nvme_monitor

import video_service
import cloud_archive_service


analytics_bp = Blueprint('analytics', __name__, url_prefix='')


def _format_timer_next(svc: str):
    """格式化 systemd timer 的下次触发时间。

    systemd 对 timer 提供两类下次触发时间：
      - NextElapseUSecRealtime：OnCalendar 定时器返回可读字符串（如
        "Sun 2026-08-23 03:04:31 CST"）；单调定时器（OnBootSec/OnUnitActiveSec，
        如 wifi-quick-check.timer）此字段为空或 0。
      - NextElapseUSecMonotonic：单调定时器返回相对时间（如 "10min 2.462289s"）。
    本函数按 Realtime(数字/可读串) → Monotonic(相对串) 依次提取，任一失败返回 None。
    """
    try:
        tr = subprocess.run(
            ['systemctl', 'show', svc,
             '--property=NextElapseUSecRealtime,NextElapseUSecMonotonic'],
            capture_output=True, text=True, timeout=3
        )
        if tr.returncode != 0:
            return None
        real = mono = ''
        for line in tr.stdout.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                if k == 'NextElapseUSecRealtime':
                    real = v.strip()
                elif k == 'NextElapseUSecMonotonic':
                    mono = v.strip()

        # 1) Realtime：微秒数字 → 绝对时间。
        #    守卫 '0'：部分 systemd 版本对未激活 timer 输出 0，fromtimestamp(0)
        #    会误显示 1970-01-01 且阻断下方 Monotonic 回退。
        if real and real != '0' and real.lower() != 'n/a':
            if real.isdigit():
                return datetime.fromtimestamp(int(real) / 1_000_000).strftime('%m/%d %H:%M')
            # 可读字符串如 "Sun 2026-08-23 03:04:31 CST" → 解析后按 %m/%d %H:%M 输出
            parts = real.split()
            idx = next((i for i, p in enumerate(parts)
                        if p.count('-') == 2 and p[:4].isdigit()), None)
            if idx is not None and idx + 1 < len(parts):
                try:
                    dt_val = datetime.strptime(
                        parts[idx] + ' ' + parts[idx + 1], '%Y-%m-%d %H:%M:%S')
                    return dt_val.strftime('%m/%d %H:%M')
                except ValueError:
                    pass

        # 2) 回退：Monotonic 相对时间（如 "10min 2.462289s"）
        if mono and mono != '0' and mono.lower() != 'n/a':
            return mono
        return None
    except Exception:
        return None

# Late imports from app.py (avoid circular imports at module load)
from utils.app_helpers import get_template_context, get_system_stats, _scan_video_folder


@analytics_bp.route('/analytics')
def analytics_page():
    return render_template('analytics.html', **get_template_context())


@analytics_bp.route('/api/analytics/push-health')
def api_analytics_push_health():
    """推送健康状态 - 读取 push_health.json + sentry.json 配置"""
    try:
        import config as app_config

        def _read_bots(path):
            """容错读取 bots 字典：文件缺失/为空/JSON 损坏均返回 None（不抛异常）。"""
            try:
                if not path or not os.path.exists(path):
                    return None
                with open(path, 'r', encoding='utf-8') as f:
                    raw = f.read().strip()
                if not raw:
                    return None
                data = json.loads(raw)
                if not isinstance(data, dict):
                    return None
                bots = data.get('bots', {})
                return bots if isinstance(bots, dict) else None
            except Exception:
                return None

        # 2026-12-18：统一读 config.PUSH_HEALTH_FILE；旧路径 /opt/teslausb-web/data
        # 作为回退（R5 遗留布局，旧版 weixin_notifier 写在那里）。此前硬编码新路径
        # 读到 0 字节文件，json.load 抛异常导致接口 500、页面显示「推送数据加载失败」。
        raw_bots = _read_bots(getattr(app_config, 'PUSH_HEALTH_FILE', ''))
        if raw_bots is None:
            raw_bots = _read_bots('/opt/teslausb-web/data/push_health.json')
        if raw_bots is None:
            raw_bots = {}
        bots = {}

        # 读取配置中的 webhook keys，用于匹配机器人名称
        bot_meta = {}
        sentry_cfg = getattr(app_config, 'SENTRY_CONFIG_FILE',
                             '/opt/radxa_data/teslausb/config/sentry.json')
        try:
            if os.path.exists(sentry_cfg):
                with open(sentry_cfg, 'r', encoding='utf-8') as f:
                    cfg = json.load(f)
                if cfg.get('wecom_sentry_webhook_key'):
                    bot_meta[cfg['wecom_sentry_webhook_key'][-8:]] = '哨兵事件'
                if cfg.get('wecom_status_webhook_key'):
                    bot_meta[cfg['wecom_status_webhook_key'][-8:]] = '系统通知'
        except Exception:
            pass

        # 转换数据格式
        for key_suffix, bot in raw_bots.items():
            bot_id = key_suffix or 'unknown'
            # 跳过空 key_suffix 的旧记录（已知 bug：key_suffix 为空导致推送失败）
            if bot_id == 'unknown' and bot.get('total_pushes', 0) <= 1:
                continue

            display_name = bot.get('name') or bot_meta.get(bot_id, bot_id)

            # 转换时间格式
            last_success = 0
            if bot.get('last_success'):
                try:
                    from datetime import datetime
                    last_success = int(datetime.fromisoformat(bot['last_success']).timestamp())
                except:
                    pass

            recent_failures = []
            for f in bot.get('recent_failures', [])[-5:]:
                try:
                    ts = int(datetime.fromisoformat(f['time']).timestamp()) if isinstance(f.get('time'), str) else f.get('time', 0)
                except:
                    ts = 0
                recent_failures.append({'time': ts, 'error': f.get('error', '')})

            bots[bot_id] = {
                'name': display_name,
                'total_pushes': bot.get('total_pushes', 0),
                'success_count': bot.get('success_count', 0),
                'fail_count': bot.get('fail_count', 0),
                'last_success_time': last_success,
                'recent_failures': recent_failures
            }

        return jsonify({'success': True, 'bots': bots})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@analytics_bp.route('/api/analytics/summary')
def api_analytics_summary():
    """哨兵事件统计摘要"""
    try:
        events = {
            'total': 0, 'uploaded': 0, 'pending': 0, 'failed': 0, 'upload_rate': 0
        }
        # 扫描视频文件夹获取事件数（_scan_video_folder 已内置 _mark_uploaded_events）
        all_evts = []
        for ft in video_service.VIDEO_FOLDERS:
            evts = video_service._scan_video_folder(ft)
            events['total'] += len(evts)
            all_evts.extend(evts)

        # 直接从扫描结果统计上传状态
        events['uploaded'] = sum(1 for e in all_evts if e.get('uploaded'))
        events['pending'] = events['total'] - events['uploaded']

        # 统计失败的同步记录数
        try:
            from cloud_archive_service import get_sync_stats
            sync_stats = get_sync_stats()
            events['failed'] = sync_stats.get('failed', 0)
        except Exception:
            pass

        if events['total'] > 0:
            events['upload_rate'] = round(events['uploaded'] / events['total'] * 100, 1)

        # 系统健康检查
        ss = get_system_stats()
        healthy = True
        issues = []
        if ss.get('cpu_percent', 0) > 90:
            healthy = False; issues.append('CPU 使用率过高')
        if ss.get('mem_percent', 0) > 90:
            healthy = False; issues.append('内存不足')
        if ss.get('cpu_temp') and ss['cpu_temp'] > 80:
            healthy = False; issues.append('CPU 温度过高')

        health = {
            'healthy': healthy,
            'issues': issues,
            'metrics': {
                'cpu_load': ss.get('cpu_percent', 0),
                'memory': {
                    'used_mb': ss.get('mem_used_mb', 0),
                    'total_mb': ss.get('mem_total_mb', 0),
                    'percent': ss.get('mem_percent', 0)
                },
                'temperature': ss.get('cpu_temp'),
                'network': get_wifi_info().get('connected', False)
            }
        }

        return jsonify({'success': True, 'events': events, 'health': health})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@analytics_bp.route('/api/analytics/disk')
def api_analytics_disk():
    """磁盘使用详情"""
    try:
        disks = get_all_disks()
        # 转换为前端友好的格式
        result = {}
        for name, info in disks.items():
            mounted = os.path.ismount(info.get('mount', ''))
            result[name] = {
                'mounted': mounted,
                'total': info.get('total', 0),
                'used': info.get('used', 0),
                'free': info.get('free', 0),
                'percent': info.get('percent', 0),
                'mount': info.get('mount', '')
            }
        return jsonify({'success': True, 'disks': result})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@analytics_bp.route('/api/analytics/services')
def api_analytics_services():
    """系统服务状态列表"""
    # cron 无业务依赖（系统定时任务均走 systemd timer），不再监控显示
    # v0.3.1.28: 新增 WiFi 智能切换（wifi-*-check.timer，oneshot service 常态 inactive 会误报，
    #            故展示 timer 的 active waiting 状态）+ 风扇温控（teslausb-fan）
    svc_list = ['teslausb-web', 'teslausb-sentry', 'teslausb-mode', 'teslausb-io-tune',
                'teslausb-fsck.timer', 'smbd',
                'wifi-quick-check.timer', 'wifi-full-check.timer', 'teslausb-fan']
    # M72: 服务名中文化（/system 页显示"中文名（原名）"）
    SERVICE_DISPLAY_NAMES = {
        'teslausb-web': 'Web 服务', 'teslausb-sentry': '哨兵监控',
        'teslausb-mode': '模式控制器', 'teslausb-io-tune': 'I/O 调度',
        'teslausb-fsck.timer': '文件系统检查', 'smbd': '网络共享',
        'wifi-quick-check.timer': 'WiFi 快速检测', 'wifi-full-check.timer': 'WiFi 完整检测',
        'teslausb-fan': '风扇温控',
    }
    services = {}
    try:
        for svc in svc_list:
            try:
                # oneshot 服务（如 teslausb-mode）用 ActiveState 判断更准确，
                # 避免 is-active 对 exited 状态误报（与 boot_notify.py 一致）
                r = subprocess.run(
                    ['systemctl', 'show', '-p', 'ActiveState', svc],
                    capture_output=True, text=True, timeout=3
                )
                if r.returncode == 0:
                    state = r.stdout.strip().split('=')[-1]
                    active = state == 'active'
                else:
                    # 回退到 is-active
                    r2 = subprocess.run(['systemctl', 'is-active', svc],
                                        capture_output=True, text=True, timeout=3)
                    active = r2.returncode == 0 and 'active' in (r2.stdout or '')

                # 对于 timer，获取下次触发时间
                timer_next = None
                if svc.endswith('.timer'):
                    timer_next = _format_timer_next(svc)

                services[svc] = {
                    'active': active,
                    'timer_next': timer_next,
                    'display': (SERVICE_DISPLAY_NAMES[svc] + '（' + svc + '）')
                               if svc in SERVICE_DISPLAY_NAMES else svc,
                }
            except:
                services[svc] = {'active': False, 'timer_next': None, 'display': svc}
        return jsonify({'success': True, 'services': services})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 车牌管理 (License Plate) ──────────────────────────────────


import os, json, re, time, subprocess, threading, random
from datetime import datetime
from flask import Blueprint, render_template, request, jsonify, Response, send_file, send_from_directory, redirect, url_for
from app_state import state

from utils.app_helpers import get_system_stats
from utils.system_info import get_ip_info, get_wifi_info, get_service_status, get_system_uptime
import utils.system_info

import weixin_notifier
import video_service
import config


system_bp = Blueprint('system', __name__, url_prefix='')

# ── 重启验证码（5 分钟有效，进程内，重启后失效） ──
_restart_verify_code = None
_restart_verify_expire = 0.0
_VERIFY_TTL = 300  # 秒

# ── 重启/关机尝试的**文件**日志（v0.3.1.101 / M169）──
# 2026-12-13 实证：点 Web 重启后 system journal 整段丢失（只剩 _UID=1000 的 748 条），
# 连「请求到没到、shutdown 返回什么」都查不到，只能靠 panic 式推断。
# 结论：发起型动作的证据不能只放 journald（M152 同一教训），必须同时落文件。
_POWER_LOG = '/var/log/teslausb.log'


def _log_power(kind: str, msg: str) -> None:
    """把重启/关机尝试追加到文件日志；任何异常都吞掉（日志不能影响主流程）。"""
    try:
        line = '[%s] [POWER] %s: %s\n' % (
            time.strftime('%Y-%m-%d %H:%M:%S'), kind, msg)
        with open(_POWER_LOG, 'a', encoding='utf-8') as f:
            f.write(line)
            f.flush()
            # 硬复位/断电会丢 page cache —— 关机卡死时的最后几条正是最关键的证据
            os.fsync(f.fileno())
    except Exception:
        pass

# 看门狗的外部重启请求文件（与 usb_guard.py 共用同一个路径与格式）
_REBOOT_REQUEST_FILE = '/opt/radxa_data/teslausb/data/usb_guard_reboot_request.json'


def _request_reboot_via_watchdog(reason: str) -> bool:
    """兜底：写 watchdog 的重启请求文件（硬件复位，约 25 秒生效）。

    为什么需要它：`sudo shutdown` 依赖 sudoers 的 NOPASSWD 白名单，而白名单会在
    重装 / 升级 / 换系统时丢失 —— 2026-11-16 实证：它一直是缺的，导致 Web 重启
    自上线起就是「假成功」。这条通道走文件 + watchdog，不依赖 sudo，
    能保证「点了总有反应」（代价是不走 clean shutdown）。
    """
    try:
        payload = {
            'requested_at': time.time(),
            'requested_at_str': time.strftime('%Y-%m-%d %H:%M:%S'),
            'reason': reason,
        }
        tmp = _REBOOT_REQUEST_FILE + '.web.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.replace(tmp, _REBOOT_REQUEST_FILE)
        return True
    except Exception:
        return False


def _run_shutdown(flag: str, delay: str = '+1'):
    """执行 shutdown 并**如实返回结果**。返回 (ok, detail)。

    M151（2026-11-16 实证）：旧实现是
        subprocess.Popen(['sudo','shutdown',...], stdout=DEVNULL, stderr=DEVNULL)
    既不检查返回值、又把输出丢掉 —— sudo 因为没有 NOPASSWD 直接失败（exit 1），
    前端却收到 `success: True 系统将在1分钟后重启`。用户等不到开机通知，
    最后只能去车里断电。教训：**发起型命令必须看返回码，输出不能丢**。
    """
    try:
        _log_power('shutdown', '执行 sudo -n shutdown %s %s' % (flag, delay))
        r = subprocess.run(['sudo', '-n', 'shutdown', flag, delay],
                           capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        # 超时不等于没发起：systemd 可能已排程，只是命令在等 tty/utmp。如实记录原文。
        _log_power('shutdown', '超时(10s)：无法判定是否已排程（flag=%s）' % flag)
        return False, '命令超时（10s）'
    except Exception as e:                                  # noqa: BLE001
        _log_power('shutdown', '异常：%s' % e)
        return False, str(e)
    if r.returncode == 0:
        _log_power('shutdown', 'rc=0 已排程：%s' % ((r.stdout or '').strip()[:300] or '(无输出)'))
        return True, ''
    msg = (r.stderr or r.stdout or '').strip()
    _log_power('shutdown', 'rc=%d stderr=%s' % (r.returncode, msg[:300] or '(空)'))
    return False, msg[:200] or ('exit %d' % r.returncode)


def _gen_verify_code() -> str:
    """生成 6 位随机数字验证码"""
    return ''.join(random.choices('0123456789', k=6))


def _is_user_away() -> bool:
    """检测用户是否外出（位置状态非 home）"""
    try:
        from location_detector import get_location_detector
        detector = get_location_detector()
        if not detector:
            return False  # 检测器未初始化，按在家处理
        info = detector.check_location()
        state = (info.state.value if info and info.state else '')
        return state == 'away'
    except Exception:
        return False  # 出错默认按在家处理


# Late imports from app.py (avoid circular imports at module load)
from utils.app_helpers import get_template_context, get_system_stats, get_disk_usage, _update_sentry_count, get_cached_sentry_events, _get_preview_status, _get_teslacam_health, _update_temp_histories, _update_nvme_temp_history, _update_disk_io, WECOM_BOTS, WECOM_CONFIG_PATH
from utils.hardware_stats import get_all_disks


@system_bp.route('/system')
def system_page():
    return render_template('system.html', **get_template_context())


@system_bp.route('/api/system/stats')
def api_system_stats():
    """API: 获取系统统计信息"""
    try:
        return jsonify({
            'success': True,
            'time': datetime.now().strftime("%H:%M:%S"),
            'service': get_service_status(),
            'sys_stats': get_system_stats(),
            'wifi': get_wifi_info(),
            'ip': get_ip_info(),
            'disk_total': get_disk_usage('/'),
            'disk': get_all_disks(),
            'preview_status': _get_preview_status(),
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 视频同步 API ──


@system_bp.route('/api/system/service', methods=['POST'])
def api_system_service():
    """控制 teslausb-web 服务"""
    data = request.get_json() or {}
    action = data.get('action', '')
    if action not in ('restart', 'stop', 'start'):
        return jsonify({'success': False, 'error': f'无效操作: {action}'}), 400

    actions_cn = {'restart': '重启', 'stop': '停止', 'start': '启动'}
    try:
        result = subprocess.run(
            ['sudo', 'systemctl', action, 'teslausb-web'],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            return jsonify({'success': True, 'message': f'服务已{actions_cn[action]}'})
        return jsonify({'success': False, 'error': result.stderr or result.stdout})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/reboot/verify-code', methods=['POST'])
def api_system_reboot_verify_code():
    """发送 6 位重启验证码到企业微信（系统通知 bot）"""
    global _restart_verify_code, _restart_verify_expire
    try:
        code = _gen_verify_code()
        _restart_verify_code = code
        _restart_verify_expire = time.time() + _VERIFY_TTL
        # 发送微信（纯文本消息，不使用企业微信 markdown 格式）
        try:
            notifier = weixin_notifier.WeixinNotifier(bot_name='系统通知')
            if notifier.config.webhook_key or notifier.config.webhook_url:
                msg = '🔐 重启验证码\n\n您的代码是：{code}\n\n5 分钟内有效，请勿泄露给他人。'.format(code=code)
                ok = notifier.send_text(msg)
                if not ok:
                    return jsonify({'success': False, 'error': '企业微信发送失败，请检查系统通知机器人配置'}), 500
            else:
                return jsonify({'success': False, 'error': '系统通知机器人未配置，请先在"健康与通知"中配置'}), 400
        except Exception as e:
            return jsonify({'success': False, 'error': f'微信发送异常: {e}'}), 500
        return jsonify({'success': True, 'message': '验证码已发送到企业微信，5 分钟内有效', 'expires_in': _VERIFY_TTL})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/reboot', methods=['POST'])
def api_system_reboot():
    """重启系统（需要 6 位验证码）"""
    global _restart_verify_code, _restart_verify_expire
    try:
        body = request.get_json(silent=True) or {}
        code = (body.get('code') or '').strip()
        if not code:
            return jsonify({'success': False, 'error': '请先获取验证码'}), 400
        if not _restart_verify_code or time.time() > _restart_verify_expire:
            return jsonify({'success': False, 'error': '验证码已过期，请重新获取'}), 400
        if code != _restart_verify_code:
            return jsonify({'success': False, 'error': '验证码错误'}), 403
        # 校验通过，单次有效
        _restart_verify_code = None
        _restart_verify_expire = 0.0
        _log_power('reboot', '收到重启请求，验证码校验通过')
        ok, detail = _run_shutdown('-r')
        if ok:
            _log_power('reboot', '接口返回 success（已排程，1 分钟后重启）')
            return jsonify({'success': True, 'message': '系统将在 1 分钟后重启'})
        # sudo 失败 → 降级到看门狗硬复位，保证「点了总有反应」（M151）
        if _request_reboot_via_watchdog('web: sudo shutdown 失败，降级硬复位；%s' % detail):
            _log_power('reboot', 'sudo 失败(%s)，已写看门狗请求文件（约 25s 硬复位）' % detail)
            return jsonify({'success': True, 'fallback': True,
                            'message': '正常重启命令失败（%s），已改用看门狗硬复位，约 25 秒后生效'
                                       % detail})
        _log_power('reboot', '失败：sudo 与看门狗兜底均不可用（%s）' % detail)
        return jsonify({'success': False,
                        'error': '重启失败：sudo 与看门狗兜底均不可用（%s）' % detail}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/shutdown', methods=['POST'])
def api_system_shutdown():
    """关机（用户外出时不可用）"""
    try:
        if _is_user_away():
            return jsonify({'success': False, 'error': '检测到您当前不在家，无法远程关机（请到家后操作）'}), 403
        # 关机没有安全兜底（硬复位 = 重启，不是关机），失败必须如实报错
        _log_power('poweroff', '收到关机请求')
        ok, detail = _run_shutdown('-h')
        if ok:
            _log_power('poweroff', '接口返回 success（已排程，1 分钟后关机）')
            return jsonify({'success': True, 'message': '系统将在 1 分钟后关机'})
        return jsonify({'success': False,
                        'error': '关机命令执行失败（检查 sudoers 是否允许 shutdown）: %s'
                                 % detail}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/format-teslacam', methods=['POST'])
def api_system_format_teslacam():
    """
    格式化 TeslaCam 分区 (/dev/nvme0n1p2)。

    流程：
    1. 检查分区存在 + 当前模式
    2. Present模式→停止USB Gadget
    3. 卸载 → mkfs.exfat -n TESLACAM
    3b. blkid 获取新 UUID → 更新 /etc/fstab (替换或追加)
    4. mount rw → 创建 TeslaCam/ 目录 → umount
    5. fsck.exfat 验证
    6. 恢复：Present→重启Gadget(带重试), Edit→mount ro+提醒

    注意：此操作会清除 TeslaCam 分区上的所有数据！
    """
    import time

    CAM_DEV = '/dev/nvme0n1p2'
    CAM_MP = '/mnt/teslacam'
    GADGET_SCRIPT = '/opt/radxa_data/usb_gadget_init.sh'
    MODE_FILE = '/tmp/teslausb_mode'
    # 所有需要通过 USB gadget 暴露的分区（stop/start 时需要确保全部释放）
    LUN_DEVICES = ['/dev/nvme0n1p2', '/dev/nvme0n1p3', '/dev/nvme0n1p4', '/dev/nvme0n1p5']

    try:
        # ── 1. 前置检查 ──
        if not os.path.exists(CAM_DEV):
            return jsonify({'success': False, 'error': f'设备 {CAM_DEV} 不存在'}), 400

        # 检查当前模式
        was_present = False
        try:
            with open(MODE_FILE, 'r') as f:
                was_present = (f.read().strip() == 'present')
        except Exception:
            pass

        # 检查分区是否被其他进程使用
        try:
            holders = os.listdir(f'/sys/block/nvme0n1/nvme0n1p2/holders')
            if holders:
                return jsonify({
                    'success': False,
                    'error': f'TeslaCam 分区被占用 ({", ".join(holders)})，请先切换到 Edit 模式',
                }), 400
        except FileNotFoundError:
            pass  # 目录不存在 = 未被 DM/LVM 占用，可继续

        lines = []

        # ── 2. 停止 Gadget（如果在 Present 模式）──
        if was_present:
            lines.append('🔌 正在断开 USB Gadget...')
            try:
                subprocess.run(
                    ['sudo', '-n', 'bash', GADGET_SCRIPT, 'stop'],
                    capture_output=True, text=True, timeout=30,
                )
                time.sleep(1)
                lines.append('  ✅ Gadget 已停止')
            except Exception as e:
                lines.append(f'  ⚠ Gadget 停止异常: {e}')

            # 强制卸载 TeslaCam
            subprocess.run(['sudo', '-n', 'umount', '-l', CAM_MP],
                         capture_output=True, text=True, timeout=5)

        # 如果 Edit 模式，也尝试卸载
        subprocess.run(['sudo', '-n', 'umount', '-l', CAM_MP],
                     capture_output=True, text=True, timeout=5)
        time.sleep(1)

        # ── 3. 格式化 ──
        lines.append('💿 正在格式化 TeslaCam 分区...')
        lines.append(f'  设备: {CAM_DEV}')

        # 先检查分区标记
        label_type = subprocess.run(
            ['sudo', '-n', 'blkid', '-s', 'TYPE', '-o', 'value', CAM_DEV],
            capture_output=True, text=True, timeout=5
        )
        current_type = label_type.stdout.strip()
        if current_type:
            lines.append(f'  当前文件系统: {current_type}')

        # 执行格式化
        result = subprocess.run(
            ['sudo', '-n', 'mkfs.exfat', '-n', 'TESLACAM', CAM_DEV],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            error_msg = result.stderr.strip() or result.stdout.strip() or '格式化失败'
            lines.append(f'  ❌ {error_msg}')
            return jsonify({
                'success': False,
                'error': error_msg,
                'output': '\n'.join(lines),
            }), 500

        lines.append('  ✅ 格式化成功')

        # ── 3b. 获取新 UUID 并更新 /etc/fstab ──
        new_uuid = ''
        try:
            uuid_result = subprocess.run(
                ['sudo', '-n', 'blkid', '-s', 'UUID', '-o', 'value', CAM_DEV],
                capture_output=True, text=True, timeout=10,
            )
            new_uuid = uuid_result.stdout.strip()
            if new_uuid:
                # 更新 /etc/fstab：替换 TeslaCam 分区的 UUID
                fstab_path = '/etc/fstab'
                fstab_bak = fstab_path + '.bak.' + datetime.now().strftime('%Y%m%d_%H%M%S')
                subprocess.run(
                    ['sudo', '-n', 'cp', fstab_path, fstab_bak],
                    capture_output=True, text=True, timeout=5,
                )
                with open(fstab_path, 'r') as f:
                    fstab_lines = f.readlines()
                updated = False
                with open(fstab_path + '.new', 'w') as f:
                    for line in fstab_lines:
                        stripped = line.strip()
                        if stripped and not stripped.startswith('#'):
                            parts = stripped.split()
                            # 行格式: UUID=xxx /mnt/teslacam ...
                            if len(parts) >= 2 and parts[1] == CAM_MP and parts[0].startswith('UUID='):
                                old_uuid = parts[0][5:]  # 去掉 "UUID=" 前缀
                                new_line = line.replace('UUID=' + old_uuid, 'UUID=' + new_uuid, 1)
                                f.write(new_line)
                                updated = True
                                continue
                        f.write(line)
                if updated:
                    subprocess.run(
                        ['sudo', '-n', 'mv', fstab_path + '.new', fstab_path],
                        capture_output=True, text=True, timeout=5,
                    )
                    lines.append(f'📝 已更新 /etc/fstab: UUID={new_uuid} (备份: {os.path.basename(fstab_bak)})')
                else:
                    os.unlink(fstab_path + '.new')
                    # fstab 中找不到 TeslaCam 行，追加新行
                    with open(fstab_path, 'a') as f:
                        new_entry = f'\nUUID={new_uuid} {CAM_MP} exfat defaults,noatime,utf8,umask=000 0 0\n'
                        f.write(new_entry)
                    lines.append(f'📝 已追加 TeslaCam 到 /etc/fstab: UUID={new_uuid} (备份: {os.path.basename(fstab_bak)})')
            else:
                lines.append('⚠ 无法获取新 UUID，请手动更新 /etc/fstab')
        except Exception as e:
            lines.append(f'⚠ 更新 fstab 失败: {e}（不影响格式化，但重启前请手动更新 UUID）')

        # ── 4. 创建 TeslaCam 目录结构（Tesla 需要此目录才能开始录像）──
        lines.append('📁 创建 TeslaCam 目录结构...')
        try:
            # 临时 rw 挂载以创建目录
            subprocess.run(
                ['sudo', '-n', 'mount', '-o', 'rw,noatime', CAM_DEV, CAM_MP],
                capture_output=True, text=True, timeout=10,
            )
            time.sleep(0.5)
            teslacam_dir = os.path.join(CAM_MP, 'TeslaCam')
            os.makedirs(teslacam_dir, exist_ok=True)
            lines.append(f'  ✅ 已创建 {teslacam_dir}')
            # 卸载，后续由正常流程重新挂载
            subprocess.run(
                ['sudo', '-n', 'umount', '-l', CAM_MP],
                capture_output=True, text=True, timeout=5,
            )
            time.sleep(0.5)
        except Exception as e:
            lines.append(f'  ⚠ 创建目录失败: {e}（不影响格式化，Tesla 首次连接时会自动创建）')

        # ── 5. 验证 ──
        fsck_result = subprocess.run(
            ['sudo', '-n', 'fsck.exfat', CAM_DEV],
            capture_output=True, text=True, timeout=30,
            input='y\n',  # 自动回答 yes
        )
        lines.append(f'  验证: {fsck_result.stdout.strip() or "OK"}')
        if fsck_result.stderr.strip():
            lines.append(f'  (fsck 备注: {fsck_result.stderr.strip()[:200]})')

        # ── 6. 恢复 Gadget / 挂载分区 ──
        if was_present:
            lines.append('')
            lines.append('🔌 正在恢复 USB Gadget (Present 模式)...')

            # 先确保所有分区已释放（umount -l 可能延迟释放）
            for dev in LUN_DEVICES:
                try:
                    subprocess.run(
                        ['sudo', '-n', 'umount', '-l', dev],
                        capture_output=True, text=True, timeout=5,
                    )
                except Exception:
                    pass
            time.sleep(2)

            gadget_ok = False
            for attempt in (1, 2):
                try:
                    result2 = subprocess.run(
                        ['sudo', '-n', 'bash', GADGET_SCRIPT, 'start'],
                        capture_output=True, text=True, timeout=90,
                    )
                    if result2.returncode == 0:
                        gadget_ok = True
                        lines.append(f'  ✅ Gadget 已恢复 (第 {attempt} 次尝试)')
                        break
                    else:
                        err = (result2.stderr or result2.stdout or '')[:300]
                        lines.append(f'  ⚠ 第 {attempt} 次尝试失败: {err}')
                        if attempt == 1:
                            # 重试前再次卸载所有分区
                            for dev in LUN_DEVICES:
                                subprocess.run(
                                    ['sudo', '-n', 'umount', '-l', dev],
                                    capture_output=True, text=True, timeout=5,
                                )
                            time.sleep(3)
                except subprocess.TimeoutExpired:
                    lines.append(f'  ⚠ 第 {attempt} 次尝试超时')
                except Exception as e:
                    lines.append(f'  ⚠ 第 {attempt} 次异常: {e}')

            if not gadget_ok:
                lines.append('')
                lines.append('❌ USB Gadget 恢复失败，Tesla 可能无法识别设备。')
                lines.append('   请尝试：1) 切到 Edit → 再切回 Present  2) 手动执行:')
                lines.append(f'   sudo bash {GADGET_SCRIPT} restart')
                lines.append(f'   sudo bash {GADGET_SCRIPT} status')
        else:
            # Edit 模式：手动挂载
            subprocess.run(
                ['sudo', '-n', 'mount', '-o', 'ro,noatime', CAM_DEV, CAM_MP],
                capture_output=True, text=True, timeout=10,
            )
            lines.append('📌 已挂载 TeslaCam (只读)')
            lines.append('⚠️  当前为 Edit 模式，请切换至 Present 模式后 Tesla 才能识别')

        return jsonify({
            'success': True,
            'message': 'TeslaCam 分区格式化完成',
            'output': '\n'.join(lines),
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/wecom-test', methods=['POST'])
def api_system_wecom_test():
    """测试企业微信推送（可通过 bot 参数指定机器人，默认系统通知）"""
    try:
        data = request.get_json(silent=True) or {}
        bot_key = data.get('bot', 'status')
        base = {b['bot_key']: b['config_key'] for b in WECOM_BOTS}.get(bot_key)
        if not base:
            return jsonify({'success': False, 'error': '无效的机器人'}), 400

        cfg = {}
        if os.path.exists(WECOM_CONFIG_PATH):
            with open(WECOM_CONFIG_PATH, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
        key = cfg.get(base) or ''
        if not key:
            return jsonify({'success': False, 'error': '该机器人未启用或未配置 KEY'})

        import urllib.request
        name = {b['bot_key']: b['name'] for b in WECOM_BOTS}.get(bot_key, bot_key)
        url = f'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}'
        payload = json.dumps({
            'msgtype': 'text',
            'text': {'content': f'🧪 TeslaUSB A7Z 测试推送\n机器人: {name}\nWeb 管理界面测试消息发送成功！'}
        }).encode('utf-8')
        req = urllib.request.Request(url, data=payload,
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode('utf-8', 'ignore')
        try:
            rj = json.loads(body)
            if rj.get('errcode') not in (0, None):
                return jsonify({'success': False,
                                'error': f"企业微信返回错误: {rj.get('errmsg', body)}"})
        except Exception:
            pass
        return jsonify({'success': True, 'message': f'测试推送已发送（{name}），请查看企业微信'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500



def _read_sentry_json():
    """读取 sentry.json（M72 推送配置存取用）"""
    from utils.app_helpers import _read_sentry_cfg
    return _read_sentry_cfg()


def _write_sentry_json(cfg):
    cfg_path = getattr(config, 'SENTRY_CONFIG_FILE', '') or '/opt/radxa_data/teslausb/config/sentry.json'
    with open(cfg_path, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# USB 链路守护配置（与 usb_guard.py DEFAULT_CFG / config/sentry.json 的 usb_guard 段保持一致）
USB_GUARD_DEFAULTS = {
    'enabled': True,
    'poll_interval_seconds': 3,
    'confirm_l1_seconds': 15,
    'confirm_l2_seconds': 30,
    'confirm_l25_seconds': 60,
    'confirm_l3_seconds': 150,
    'allow_platform_rebind': False,
    'breaker_window_seconds': 1800,
    'push_cooldown_seconds': 30,
}
USB_GUARD_RANGES = {
    'poll_interval_seconds': (1, 60),
    'confirm_l1_seconds': (5, 600),
    'confirm_l2_seconds': (6, 900),
    'confirm_l25_seconds': (7, 1500),
    'confirm_l3_seconds': (7, 1800),
    'breaker_window_seconds': (60, 86400),
    'push_cooldown_seconds': (1, 3600),
}


def _merged_usb_guard(cfg):
    """读取 usb_guard 段并与默认值合并（缺键补齐、越界收敛、阶梯单调、非法回落）。"""
    sect = cfg.get('usb_guard') or {}
    out = dict(USB_GUARD_DEFAULTS)
    if isinstance(sect, dict):
        for bk in ('enabled', 'allow_platform_rebind'):
            if bk in sect:
                out[bk] = bool(sect[bk])
        for k, (lo, hi) in USB_GUARD_RANGES.items():
            if k in sect:
                try:
                    out[k] = min(max(int(sect[k]), lo), hi)
                except (TypeError, ValueError):
                    pass
    # 阶梯必须单调递增（与 usb_guard.py 运行时修正保持一致，避免"文件与实况不符"）
    out['confirm_l2_seconds'] = max(out['confirm_l2_seconds'], out['confirm_l1_seconds'] + 1)
    out['confirm_l25_seconds'] = max(out['confirm_l25_seconds'], out['confirm_l2_seconds'] + 1)
    out['confirm_l3_seconds'] = max(out['confirm_l3_seconds'], out['confirm_l25_seconds'] + 1)
    return out


@system_bp.route('/api/system/push-config', methods=['GET'])
def api_push_config_get():
    """推送与报警配置读取（M72：胎压阈值 + 推送模板）"""
    try:
        from utils.app_helpers import PUSH_TEMPLATE_DEFAULTS, get_tpms_threshold
        cfg = _read_sentry_json()
        tpl = cfg.get('push_templates') or {}
        merged = {k: (tpl.get(k) or v) for k, v in PUSH_TEMPLATE_DEFAULTS.items()}
        return jsonify({
            'success': True,
            'tpms_alarm_threshold': get_tpms_threshold(),
            'templates': merged,
            'defaults': PUSH_TEMPLATE_DEFAULTS,
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/push-config', methods=['POST'])
def api_push_config_post():
    """推送与报警配置保存（M72）"""
    try:
        data = request.get_json(force=True) or {}
        threshold = data.get('tpms_alarm_threshold')
        try:
            threshold = float(threshold)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': '阈值必须为数字'}), 400
        if not (0 < threshold <= 5):
            return jsonify({'success': False, 'error': '阈值需在 0-5 bar 之间'}), 400
        templates = data.get('push_templates')
        if not isinstance(templates, dict):
            return jsonify({'success': False, 'error': 'push_templates 必须为对象'}), 400
        cfg = _read_sentry_json()
        cfg['tpms_alarm_threshold'] = round(threshold, 2)
        clean_tpl = {str(k): str(v)[:500] for k, v in templates.items()
                     if str(k) in ('boot', 'upgrade_success', 'tpms_alert', 'tpms_recovered')}
        cfg['push_templates'] = clean_tpl
        # v0.3.1.61：usb_guard 段改由独立端点 /api/system/usb-guard-config 管理，
        # 此处不再读写，避免「推送与报警」与「USB 模式」两组各自保存时互相覆盖。
        _write_sentry_json(cfg)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/usb-guard-config', methods=['GET'])
def api_usb_guard_config_get():
    """USB 链路守护配置读取（v0.3.1.61：从 push-config 解耦，仅供「USB 模式」组）"""
    try:
        cfg = _read_sentry_json()
        return jsonify({'success': True, 'usb_guard': _merged_usb_guard(cfg)})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/usb-guard-config', methods=['POST'])
def api_usb_guard_config_post():
    """USB 链路守护配置保存（v0.3.1.61：独立端点，只读写 usb_guard 段）

    与 push-config 解耦——前端块内自带保存按钮，不再依赖「保存全部」，
    避免「勾了 L2.5 却找不到保存入口」以及两组互相覆盖。
    """
    try:
        data = request.get_json(force=True) or {}
        ug = data.get('usb_guard')
        if not isinstance(ug, dict):
            return jsonify({'success': False, 'error': 'usb_guard 必须为对象'}), 400
        cfg = _read_sentry_json()
        merged = _merged_usb_guard({'usb_guard': ug})
        cfg['usb_guard'] = merged
        _write_sentry_json(cfg)
        # 回传落库后的值，供前端回读校验（防"提示已保存实则未生效"）
        return jsonify({'success': True, 'usb_guard': merged})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/system/wecom-config', methods=['GET', 'POST'])
def api_system_wecom_config():
    """读取/修改企业微信机器人配置（KEY / 启用开关）

    enabled=False 时把 key 从主字段 {base} 挪到 {base}_disabled，使所有
    cfg.get(base) 的推送点自动失效（禁用真正生效）；enabled=True 写回主字段。
    可逆，无需改动任何推送代码。
    """
    import re
    import tempfile
    
    if request.method == 'GET':
        # 返回当前配置状态
        cfg = {}
        if os.path.exists(WECOM_CONFIG_PATH):
            try:
                with open(WECOM_CONFIG_PATH, 'r', encoding='utf-8') as f:
                    cfg = json.load(f)
            except (json.JSONDecodeError, IOError):
                pass
        bots_status = []
        for b in WECOM_BOTS:
            base = b['config_key']
            active_key = cfg.get(base) or ''
            disabled_key = cfg.get(base + '_disabled') or ''
            has_key = bool(active_key or disabled_key)
            bots_status.append({
                'bot_key': b['bot_key'],
                'name': b['name'],
                'has_key': has_key,
                'enabled': bool(active_key),
                'key_preview': ('***' + (active_key or disabled_key)[-6:]) if (active_key or disabled_key) else '',
            })
        return jsonify({'success': True, 'bots': bots_status})

    # POST: 修改配置
    try:
        data = request.get_json(silent=True) or {}
        bot_key = data.get('bot')
        base = {b['bot_key']: b['config_key'] for b in WECOM_BOTS}.get(bot_key)
        if not base:
            return jsonify({'success': False, 'error': '无效的机器人'}), 400

        new_key = str(data.get('key') or '').strip()
        # bool("false") 是 True：外部脚本/表单传字符串 "false" 会被当成「启用」，
        # 与「禁用即真的不发」正好相反，而且不报错（M132）
        raw_enabled = data.get('enabled', True)
        if isinstance(raw_enabled, bool):
            enabled = raw_enabled
        elif raw_enabled in (0, 1):
            enabled = bool(raw_enabled)
        else:
            return jsonify({'success': False, 'error': 'enabled 必须是 true/false'}), 400

        cfg = {}
        if os.path.exists(WECOM_CONFIG_PATH):
            with open(WECOM_CONFIG_PATH, 'r', encoding='utf-8') as f:
                cfg = json.load(f)

        disabled_field = base + '_disabled'
        # 历史上手工编辑过的值可能带空格/换行；不 strip 会在下一步正则处
        # 报「KEY 格式无效」，用户面对一个自己没动过的 key 且永远开不了（M132）
        current_key = str(cfg.get(base) or cfg.get(disabled_field) or '').strip()
        # 提供了新 key 则用新的，否则沿用现有（只改开关时不覆盖 key）
        effective_key = new_key if new_key else current_key

        if not effective_key:
            # code 让前端区分「没配 key」和「其它失败」：前者要引导去填 key，
            # 不该被显示成网络错误（M132）
            return jsonify({'success': False, 'error': '请先填写 KEY',
                            'code': 'need_key'}), 400
        # 只校验**用户新输入**的 key。沿用历史 key 时不校验：手工写进 sentry.json
        # 的旧值可能带空格或长度不符，一旦校验，用户「只想把开关关掉」也会 400 ——
        # 结果既开不回来也关不掉（M132）
        if new_key and not re.fullmatch(r'[0-9a-fA-F-]{20,64}', new_key):
            return jsonify({'success': False, 'error': 'KEY 格式无效（应为企业微信 webhook key）'}), 400

        if enabled:
            cfg[base] = effective_key
            cfg.pop(disabled_field, None)
        else:
            cfg[disabled_field] = effective_key
            cfg.pop(base, None)

        # 原子写，避免写入中断损坏配置
        cfg_dir = os.path.dirname(WECOM_CONFIG_PATH)
        fd, tmp = tempfile.mkstemp(dir=cfg_dir, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            # mkstemp 建的是 0600，replace 会把 sentry.json 从 0644 收窄成 0600；
            # 同机若还有别的用户身份读它（哨兵推送等），会突然 PermissionError
            try:
                os.chmod(tmp, os.stat(WECOM_CONFIG_PATH).st_mode & 0o777)
            except OSError:
                os.chmod(tmp, 0o644)
            os.replace(tmp, WECOM_CONFIG_PATH)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

        name = {b['bot_key']: b['name'] for b in WECOM_BOTS}.get(bot_key, bot_key)
        state = '已启用' if enabled else '已禁用'
        resp = {'success': True, 'message': f'{name} 配置已保存（{state}）'}

        # 守护机器人「保存即双写」：A 本地存一份（自检报告/B 失联直连用），
        # 顺手同步给 B（设备失联告警由 B 发）。两件事分开报告结果——
        # B 不通不能让本地保存失败，否则用户会反复点保存。
        if bot_key == 'guard' and enabled:
            try:
                import guard_client
                sync_ok, sync_err = guard_client.push_bot_to_b()
                resp['b_sync'] = {'ok': sync_ok, 'error': sync_err}
                resp['message'] += '；僚机已同步' if sync_ok else f'；僚机未同步（{sync_err}）'
            except Exception as e:
                resp['b_sync'] = {'ok': False, 'error': str(e)}
                resp['message'] += f'；僚机同步异常（{e}）'

        return jsonify(resp)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 系统信息 API ──────────────────────────────────────────────


@system_bp.route('/api/system/location-status')
def api_system_location_status():
    """当前用户位置状态（用于电源控制按钮 enable/disable）"""
    try:
        from location_detector import get_location_detector
        detector = get_location_detector()
        if not detector:
            return jsonify({'success': True, 'state': 'unknown', 'display': '检测器未初始化', 'is_away': False})
        info = detector.check_location()
        # LocationState 是 Enum，取 .value 得到字符串 ('home'/'away'/'unknown')
        state = (info.state.value if info and info.state else 'unknown')
        display = {'home': '在家', 'away': '外出', 'unknown': '未知'}.get(state, '未知')
        return jsonify({'success': True, 'state': state, 'display': display, 'is_away': state == 'away'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'is_away': False}), 500


@system_bp.route('/api/system/info')
def api_system_info():
    """系统信息：发行版、内核、架构、CPU 型号、Python 版本"""
    try:
        info = {
            'distro': 'Unknown',
            'kernel': '',
            'arch': '',
            'cpu_model': '',
            'python_version': '',
            'hostname': ''
        }

        # 发行版
        try:
            with open('/etc/os-release', 'r') as f:
                for line in f:
                    if line.startswith('PRETTY_NAME='):
                        info['distro'] = line.split('=', 1)[1].strip().strip('"')
                        break
        except:
            pass

        # 内核版本
        try:
            with open('/proc/version', 'r') as f:
                info['kernel'] = f.read().split('(')[0].strip()
        except:
            pass

        # 架构
        import platform
        info['arch'] = platform.machine()

        # CPU 型号
        try:
            with open('/proc/cpuinfo', 'r') as f:
                cpuinfo = f.read()
            # 尝试 x86: model name
            for line in cpuinfo.split('\n'):
                if line.startswith('model name') and ':' in line:
                    info['cpu_model'] = line.split(':', 1)[1].strip()
                    break
                if line.startswith('Model') and ':' in line:
                    info['cpu_model'] = line.split(':', 1)[1].strip()
                    break
            # ARM 回退：从 implementer/part 识别，支持 big.LITTLE
            if not info['cpu_model']:
                arm_parts = {
                    '0xc07': 'Cortex-A7', '0xc08': 'Cortex-A8', '0xc09': 'Cortex-A9',
                    '0xc0f': 'Cortex-A15', '0xc0e': 'Cortex-A17',
                    '0xd03': 'Cortex-A53', '0xd04': 'Cortex-A35',
                    '0xd05': 'Cortex-A55', '0xd07': 'Cortex-A57',
                    '0xd08': 'Cortex-A72', '0xd09': 'Cortex-A73',
                    '0xd0a': 'Cortex-A75', '0xd0b': 'Cortex-A76',
                    '0xd0c': 'Cortex-A77', '0xd0d': 'Cortex-A78',
                    '0xd41': 'Cortex-A78AE', '0xd44': 'Cortex-X1',
                    '0xd46': 'Cortex-A510', '0xd47': 'Cortex-A710',
                    '0xd48': 'Cortex-X2', '0xd49': 'Cortex-A520',
                    '0xd4a': 'Cortex-A720', '0xd4b': 'Cortex-X925',
                }
                import collections
                core_counts = collections.Counter()
                arch_val = '8'
                for line in cpuinfo.split('\n'):
                    if line.startswith('CPU part') and ':' in line:
                        p = line.split(':', 1)[1].strip()
                        core_name = arm_parts.get(p, f'ARM-0x{p}')
                        core_counts[core_name] += 1
                    if line.startswith('CPU architecture') and ':' in line:
                        arch_val = line.split(':', 1)[1].strip()

                arch_str = f'ARMv{int(arch_val, 16) if arch_val else "?"}-A'
                if len(core_counts) == 1:
                    name, count = list(core_counts.items())[0]
                    info['cpu_model'] = f'{arch_str} {name} ({count} cores)'
                elif len(core_counts) > 1:
                    parts = []
                    for name, count in core_counts.items():
                        parts.append(f'{name} x{count}')
                    info['cpu_model'] = f'{arch_str} {" + ".join(parts)}'
        except:
            pass

        # Python 版本
        import sys
        info['python_version'] = sys.version.split()[0]
        info['python'] = info['python_version']  # 兼容前端 JS 字段名

        # 主机名
        import socket
        try:
            info['hostname'] = socket.gethostname()
        except:
            pass

        # 系统运行时间
        info['uptime'] = get_system_uptime()

        response = {'success': True, **info}
        return jsonify(response)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500



# ── 版本管理 API ──────────────────────────────────────────────

def _disk_version():
    """软链指向的版本号（= 磁盘上"应该跑"的版本）。读不到返回 ''。"""
    try:
        import upgrade_service
        d = upgrade_service.get_current_version_dir()
        if not d:
            return ''
        base = os.path.basename(os.path.realpath(d))
        m = re.match(r'^teslausb-v(\d+\.\d+\.\d+(?:\.\d+)?)$', base)
        return m.group(1) if m else ''
    except Exception:
        return ''


@system_bp.route('/api/version/check')
def api_version_check():
    """查询当前版本与 GitHub 最新 release

    v0.3.1.84：额外返回 running_version / disk_version / mixed。
    「回退只切软链、不重启」时，运行中的进程还是旧版本，而页面拿的是**运行中**的版本号
    → 显示"当前 v83"、再点回退却说"已是 v82"，自相矛盾且无法自愈（2026-11-10 实证）。
    把两个版本都摆出来，前端才能提示"需要重启服务"。
    """
    try:
        import version_service
        # `?force=1`：用户主动点「检查版本」时必须真去问 GitHub。
        # 不加这个，6 小时缓存会让人以为按钮坏了——现场是「先重启服务再点检查
        # 才能看到新版本」，因为重启把内存里的 _version_last_check 清零了（M144）。
        force = str(request.args.get('force') or '').lower() in ('1', 'true', 'yes')
        result = version_service.check_latest_release(force=force)
        running = str(result.get('current') or getattr(config, 'APP_VERSION', '') or '')
        disk = _disk_version()
        out = {'success': True, **result,
               'running_version': running,
               'disk_version': disk,
               'mixed': bool(running and disk and running != disk)}
        return jsonify(out)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/version/token', methods=['GET', 'POST'])
def api_version_token():
    """读取/保存 GitHub 版本检测令牌（写入 config/sentry.json）"""
    cfg_path = getattr(config, 'SENTRY_CONFIG_FILE', '') or '/opt/radxa_data/teslausb/config/sentry.json'
    if request.method == 'GET':
        token = ''
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path) as f:
                    token = json.load(f).get('github_version_token', '')
            except (json.JSONDecodeError, IOError):
                pass
        return jsonify({
            'success': True,
            'has_token': bool(token),
            'token_preview': (token[:8] + '***') if len(token) > 8 else ''
        })

    data = request.get_json(silent=True) or {}
    new_token = (data.get('token') or '').strip()
    cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path) as f:
                cfg = json.load(f)
        except (json.JSONDecodeError, IOError):
            pass

    if new_token:
        cfg['github_version_token'] = new_token
    else:
        cfg.pop('github_version_token', None)

    import tempfile
    cfg_dir = os.path.dirname(cfg_path)
    os.makedirs(cfg_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cfg_dir, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, cfg_path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        return jsonify({'success': False, 'error': '配置文件写入失败'}), 500

    return jsonify({
        'success': True,
        'has_token': bool(new_token),
        'message': '令牌已保存' if new_token else '令牌已清除'
    })


# 哨兵预览图配置（JPEG 质量）—— 允许值白名单，非法值回退默认 80
_PREVIEW_QUALITY_ALLOWED = {75, 80, 85, 90}
_PREVIEW_QUALITY_DEFAULT = 80


@system_bp.route('/api/sentry/preview-config', methods=['GET', 'POST'])
def api_sentry_preview_config():
    """读取/保存哨兵预览图 JPEG 质量配置（写入 config/sentry.json）"""
    cfg_path = getattr(config, 'SENTRY_CONFIG_FILE', '') or '/opt/radxa_data/teslausb/config/sentry.json'

    if request.method == 'GET':
        quality = _PREVIEW_QUALITY_DEFAULT
        watermark = True
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path) as f:
                    cfg = json.load(f)
                quality = cfg.get('preview_quality', _PREVIEW_QUALITY_DEFAULT)
                watermark = bool(cfg.get('watermark_enabled', True))
            except (json.JSONDecodeError, IOError):
                pass
        # 读取时也做白名单校验（配置文件可能被手工改坏）
        if quality not in _PREVIEW_QUALITY_ALLOWED:
            quality = _PREVIEW_QUALITY_DEFAULT
        return jsonify({
            'success': True,
            'preview_quality': quality,
            'watermark_enabled': watermark,
            'allowed': sorted(_PREVIEW_QUALITY_ALLOWED)
        })

    data = request.get_json(silent=True) or {}
    quality = data.get('preview_quality', _PREVIEW_QUALITY_DEFAULT)
    # 白名单校验：非法值回退默认，绝不接受任意数值
    if quality not in _PREVIEW_QUALITY_ALLOWED:
        quality = _PREVIEW_QUALITY_DEFAULT

    cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path) as f:
                cfg = json.load(f)
        except (json.JSONDecodeError, IOError):
            pass

    cfg['preview_quality'] = quality
    if 'watermark_enabled' in data:
        cfg['watermark_enabled'] = bool(data['watermark_enabled'])

    import tempfile
    cfg_dir = os.path.dirname(cfg_path)
    os.makedirs(cfg_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cfg_dir, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, cfg_path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        return jsonify({'success': False, 'error': '配置文件写入失败'}), 500

    return jsonify({
        'success': True,
        'preview_quality': quality,
        'message': f'已保存，重启哨兵服务后生效 (质量={quality})'
    })


def _schedule_restart():
    """延迟 1 秒后重启 web 服务（后台线程，不阻塞 HTTP 响应）。

    v0.3.1.25 修复（M43）：之前用 `sudo systemctl restart`，但 web 服务
    (teslausb-web.service) 以 root 运行（User=root），root 直接调 systemctl
    即可；sudo 需要密码而 daemon 线程无 tty，导致 sudo 实际失败 → 升级后
    web 从未真正重启，新代码不生效。现改为：
      1. 首选 root 直接 `systemctl restart`（无 sudo）
      2. 失败回退 `echo PWD | sudo -S systemctl restart`（密码读环境变量）
      3. 重启后延迟校验服务 active，确认真正生效
    """
    import threading, time as _time
    def _do_restart():
        _time.sleep(1)
        import subprocess
        # 方案 1: root 直连 systemd（无 sudo，服务 User=root）
        try:
            r = subprocess.run(["systemctl", "restart", "teslausb-web"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                _verify_restart()
                return
        except Exception:
            pass
        # 方案 2: 回退 sudo -S（读环境变量密码，与 deploy_manager 一致）
        try:
            pwd = os.environ.get("A7Z_PASSWORD", "radxa")
            r = subprocess.run(f"echo '{pwd}' | sudo -S systemctl restart teslausb-web",
                               shell=True, capture_output=True, text=True, timeout=30)
            if r.returncode == 0:
                _verify_restart()
        except Exception:
            pass
    def _verify_restart():
        """重启后轮询确认服务恢复 active（最多 30s），确保新代码真正生效"""
        import time as _t
        for _ in range(30):
            _t.sleep(1)
            try:
                r = subprocess.run(["systemctl", "is-active", "teslausb-web"],
                                   capture_output=True, text=True, timeout=5)
                if r.stdout.strip() == "active":
                    return
            except Exception:
                pass
    threading.Thread(target=_do_restart, daemon=True).start()


@system_bp.route('/api/version/upgrade', methods=['POST'])
def api_version_upgrade():
    """触发一键升级（同步执行，前端需等待）"""
    data = request.get_json(silent=True) or {}
    new_version = (data.get('version') or '').strip()
    asset_url = (data.get('asset_url') or '').strip()
    sha256 = (data.get('sha256') or '').strip()
    sig_url = (data.get('sig_url') or '').strip()

    if not all([new_version, asset_url, sha256]):
        return jsonify({'success': False, 'error': '缺少参数: version/asset_url/sha256 必需'}), 400

    try:
        import upgrade_service
        ok, msg = upgrade_service.do_upgrade(new_version, asset_url, sha256, sig_url or None)
        if ok:
            _schedule_restart()
            return jsonify({
                'success': True,
                'message': msg,
                'version': new_version,
                'need_restart': True,
            })
        return jsonify({'success': False, 'error': msg}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/version/upgrade/progress')
def api_version_upgrade_progress():
    """查询升级真实进度（v0.3.1.34：前端轮询替代模拟进度）"""
    try:
        import upgrade_service
        prog = upgrade_service.get_upgrade_progress()
        if prog is None:
            return jsonify({'success': True, 'running': False})
        return jsonify({'success': True, 'running': True, **prog})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/version/rollback-info')
def api_version_rollback_info():
    """查询是否可回退、回退到哪个版本"""
    try:
        import upgrade_service
        info = upgrade_service.get_rollback_info()
        return jsonify({
            'success': True,
            'can_rollback': info is not None,
            'rollback_info': info,
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/version/rollback/options')
def api_version_rollback_options():
    """列出所有本地可回退版本（v0.3.1.34：回退下拉选项）"""
    try:
        import upgrade_service
        options = upgrade_service.get_rollback_options()
        return jsonify({'success': True, 'options': options})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/version/rollback', methods=['POST'])
def api_version_rollback():
    """执行回退（v0.3.1.34：支持指定版本，兼容旧的无参调用）"""
    try:
        import upgrade_service
        data = request.get_json(silent=True) or {}
        version = (data.get('version') or '').strip() or None
        ok, msg = upgrade_service.do_rollback(version)
        if ok:
            # 切完软链必须重启：前端确认框早就承诺"并重启服务"，后端却只切链接，
            # 于是运行中进程仍是旧版本，页面与磁盘两个版本号互相打架（M138/M139）
            try:
                _schedule_restart()
                msg = msg if '重启' in msg else (msg + '，正在重启服务…')
            except Exception as exc:
                msg = msg + f'（自动重启失败：{exc}）请手动重启服务'
            return jsonify({'success': True, 'message': msg, 'restarting': True})
        return jsonify({'success': False, 'error': msg}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


def _extract_version_from_tarball(tarball_path: str):
    """从升级包内 config.py 提取 APP_VERSION（B3 修复：手动上传识别真实版本）。

    读取 tar 内 config.py（可能带目录前缀），正则提取 APP_VERSION = "x.y.z"。
    返回版本字符串（如 "0.3.1.34"）或 None。
    """
    import re as _re
    import tarfile as _tf
    try:
        with _tf.open(tarball_path, 'r:*') as t:
            for m in t.getmembers():
                if not m.isfile():
                    continue
                name = m.name.replace('\\', '/')
                if name.split('/')[-1] != 'config.py':
                    continue
                try:
                    content = t.extractfile(m).read().decode('utf-8', 'replace')
                except Exception:
                    continue
                match = _re.search(r'APP_VERSION\s*=\s*["\']([\d.]+)["\']', content)
                if match and _re.fullmatch(r'\d+\.\d+\.\d+(\.\d+)?', match.group(1)):
                    return match.group(1)
    except Exception:
        pass
    return None


@system_bp.route('/api/version/upgrade-upload', methods=['POST'])
def api_version_upgrade_upload():
    """手动上传 .tar.gz 升级包并安装"""
    import tempfile, shutil, hashlib
    try:
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': '未选择文件'}), 400
        
        file = request.files['file']
        if not file.filename or not file.filename.endswith('.tar.gz'):
            return jsonify({'success': False, 'error': '仅支持 .tar.gz 格式'}), 400
        
        expected_sha = (request.form.get('sha256') or '').strip().lower()
        
        # 保存到临时文件
        fd, tmp_path = tempfile.mkstemp(suffix='.tar.gz')
        try:
            with os.fdopen(fd, 'wb') as tmp:
                file.save(tmp)
            
            # SHA-256 校验（可选）
            if expected_sha:
                sha = hashlib.sha256()
                with open(tmp_path, 'rb') as f:
                    while True:
                        chunk = f.read(8192)
                        if not chunk: break
                        sha.update(chunk)
                actual_sha = sha.hexdigest()
                if actual_sha != expected_sha:
                    os.unlink(tmp_path)
                    return jsonify({
                        'success': False,
                        'error': f'SHA-256 校验失败\n期望: {expected_sha}\n实际: {actual_sha}'
                    }), 400
            
            import upgrade_service
            # v0.3.1.34 B3 修复：从 tar 包内 config.py 提取真实版本号
            # （原硬编码 'manual-upload' 不匹配版本号白名单 → 手动升级必失败）
            real_version = _extract_version_from_tarball(tmp_path)
            if not real_version:
                os.unlink(tmp_path)
                return jsonify({
                    'success': False,
                    'error': '无法从升级包中识别版本号（config.py 的 APP_VERSION 缺失或格式非法）'
                }), 400
            ok, msg = upgrade_service.do_upgrade_from_tarball(tmp_path, real_version)
            if ok:
                _schedule_restart()
                return jsonify({
                    'success': True,
                    'message': msg,
                    'need_restart': True,
                })
            return jsonify({'success': False, 'error': msg}), 500
        finally:
            # 清理临时文件
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except Exception:
                pass
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 系统挂载点 API ──────────────────────────────────────────────

@system_bp.route('/api/system/mounts')
def api_system_mounts():
    """系统挂载点信息（df -h + 缓存回退，支持 Present 模式下显示未挂载分区）"""
    try:
        mounts = []
        # 获取当前已挂载的文件系统
        result = subprocess.run(
            ['df', '-h', '--output=target,source,fstype,size,used,avail,pcent'],
            capture_output=True, text=True, timeout=5
        )
        mounted_paths = set()
        if result.returncode == 0:
            lines = result.stdout.strip().split('\n')
            if len(lines) > 1:
                for line in lines[1:]:
                    parts = line.split()
                    if len(parts) >= 7:
                        mount_point = parts[0]
                        mounted_paths.add(mount_point)
                        mounts.append({
                            'mount_point': mount_point,
                            'device': parts[1],
                            'fs_type': parts[2],
                            'total_fmt': parts[3],
                            'used_fmt': parts[4],
                            'avail': parts[5],
                            'mounted': True,
                            'mount': mount_point,
                            'source': parts[1],
                            'fstype': parts[2],
                            'size': parts[3],
                            'used': parts[4],
                            'percent': parts[6].rstrip('%')
                        })

        # 从缓存补充未挂载分区（Present 模式下非 teslacam 分区不可见）
        cache_file = '/opt/radxa_data/teslausb/data/disk_cache.json'
        if os.path.exists(cache_file):
            try:
                with open(cache_file, 'r') as f:
                    cache = json.load(f)
                for name, info in cache.items():
                    mp = '/mnt/' + name
                    if mp not in mounted_paths and os.path.exists(mp):
                        mounts.append({
                            'mount_point': mp,
                            'device': info.get('device', '—'),
                            'fs_type': info.get('fs_type', info.get('fstype', '—')),
                            'total_fmt': info.get('total_fmt', '—'),
                            'used_fmt': info.get('used_fmt', '—'),
                            'avail': info.get('free_fmt', '—'),
                            'mounted': False,
                            'mount': mp,
                            'source': info.get('device', '—'),
                            'fstype': info.get('fs_type', '—'),
                            'size': info.get('total_fmt', '—'),
                            'used': info.get('used_fmt', '—'),
                            'percent': str(info.get('percent', 0))
                        })
            except:
                pass

        return jsonify({'success': True, 'mounts': mounts})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 分析数据 API ──────────────────────────────────────────────

# ── Auto Present API (v92) ────────────────────────────────────

@system_bp.route('/api/auto-present/status')
def api_auto_present_status():
    """获取 Auto Present 状态（倒计时剩余秒数）"""
    try:
        import auto_present_service as aps
        return jsonify({"success": True, **aps.get_status()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@system_bp.route('/api/auto-present/config', methods=['GET', 'POST'])
def api_auto_present_config():
    """获取或更新 Auto Present 配置"""
    try:
        import auto_present_service as aps
        if request.method == 'GET':
            return jsonify({"success": True, **aps.get_status()})
        
        data = request.get_json(silent=True) or {}
        enabled = None
        timeout_minutes = None
        if 'enabled' in data:
            enabled = bool(data['enabled'])
        if 'timeout_minutes' in data:
            try:
                timeout_minutes = int(data['timeout_minutes'])
            except (ValueError, TypeError):
                return jsonify({"success": False, "error": "超时时间必须为整数（分钟）"}), 400
        
        config = aps.update_config(enabled=enabled, timeout_minutes=timeout_minutes)
        return jsonify({"success": True, **aps.get_status(), "message": "配置已保存"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@system_bp.route('/api/auto-present/cancel', methods=['POST'])
def api_auto_present_cancel():
    """手动取消当前倒计时（不切回 Present）"""
    try:
        import auto_present_service as aps
        aps.cancel_countdown()
        return jsonify({"success": True, "message": "倒计时已取消"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ── 风扇温控曲线 API ──────────────────────────────────────────


FAN_CURVE_FILE = '/opt/radxa_data/teslausb/data/fan_curve.json'
FAN_CURVE_DEFAULT = {
    "curve": [
        {"temp": 55, "pwm": 102},
        {"temp": 60, "pwm": 170},
        {"temp": 65, "pwm": 210},
        {"temp": 70, "pwm": 255},
    ],
    "lowest_pwm": 50,
}


def _load_fan_curve() -> dict:
    """加载风扇温控曲线配置"""
    if os.path.exists(FAN_CURVE_FILE):
        try:
            with open(FAN_CURVE_FILE, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return dict(FAN_CURVE_DEFAULT)


def _save_fan_curve(config: dict) -> bool:
    """保存风扇温控曲线配置"""
    try:
        os.makedirs(os.path.dirname(FAN_CURVE_FILE), exist_ok=True)
        with open(FAN_CURVE_FILE, 'w') as f:
            json.dump(config, f, indent=2)
        return True
    except IOError:
        return False


@system_bp.route('/api/fan/curve', methods=['GET', 'POST'])
def api_fan_curve():
    """读取或更新风扇温控曲线"""
    if request.method == 'GET':
        return jsonify({"success": True, "data": _load_fan_curve()})
    data = request.get_json(silent=True) or {}
    curve = data.get('curve')
    lowest = data.get('lowest_pwm')
    if curve is not None:
        # 验证曲线格式
        if not isinstance(curve, list) or len(curve) < 1:
            return jsonify({"success": False, "error": "curve 必须是非空数组"}), 400
        for e in curve:
            if not isinstance(e, dict) or 'temp' not in e or 'pwm' not in e:
                return jsonify({"success": False, "error": "每条曲线需包含 temp 和 pwm"}), 400
            e['temp'] = int(e['temp'])
            e['pwm'] = int(e['pwm'])
        curve.sort(key=lambda x: x['temp'])
    config = _load_fan_curve()
    if curve is not None:
        config['curve'] = curve
    if lowest is not None:
        config['lowest_pwm'] = max(0, min(255, int(lowest)))
    if _save_fan_curve(config):
        return jsonify({"success": True, "message": "已保存", "data": config})
    return jsonify({"success": False, "error": "保存失败"}), 500


# ── 分析数据 API ──────────────────────────────────────────────


@system_bp.route('/api/system/stats-stream')
def api_system_stats_stream():
    """SSE 系统状态实时流（替代 30s 轮询）"""
    import queue
    q = queue.Queue(maxsize=50)
    with state.stats_subscribers_lock:
        state.stats_subscribers.append(q)

    def generate():
        try:
            # 立即发送一次当前状态
            try:
                _update_temp_histories()
                _update_nvme_temp_history()
                _update_disk_io()
                stats = {
                    'time': datetime.now().strftime("%H:%M:%S"),
                    'service': get_service_status(),
                    'sys': (sys_init := get_system_stats()),
                    'wifi': get_wifi_info(),
                    'ip': get_ip_info(),
                    'disk_total': get_disk_usage('/'),
                    'disk': get_all_disks(),
                    'preview_status': _get_preview_status(),
                    'teslacam_health': _get_teslacam_health(),
                }
                stats['nvme_total_disk'] = sys_init.get('nvme_total_disk')
                stats['power_on_hours_fmt'] = sys_init.get('power_on_hours_fmt')
                stats['monthly_traffic'] = sys_init.get('monthly_traffic')
                stats['tesla_vehicle'] = sys_init.get('tesla_vehicle')  # M67：SSE 摊平清单与 JS 消费字段保持一致
                stats['gpu_npu'] = sys_init.get('gpu_npu')
                _update_sentry_count()
                stats['sentry_events'] = get_cached_sentry_events()
                # USB Gadget 状态
                try:
                    import gadget_health
                    stats['gadget_status'] = gadget_health.get_gadget_status()
                except Exception:
                    stats['gadget_status'] = {'udc_bound': None, 'last_error': 'gadget_health 加载失败'}
                yield f"data: {json.dumps(stats)}\n\n"
            except:
                pass

            while True:
                try:
                    stats = q.get(timeout=30)
                    yield f"data: {json.dumps(stats)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        except GeneratorExit:
            with state.stats_subscribers_lock:
                if q in state.stats_subscribers:
                    state.stats_subscribers.remove(q)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


# ═══════════════════════════════════════════════════════════════
# 缩略图服务
# ═══════════════════════════════════════════════════════════════



# ═══════════════════════════════════════════════════════════════
# 自检守护（v0.3.1.76）
#   只读：不触发网络请求、不改配置。心跳本体在 guard_client 的后台线程里。
# ═══════════════════════════════════════════════════════════════

@system_bp.route('/api/guard/status', methods=['GET'])
def api_guard_status():
    """最近一次心跳快照 + 发送器计数（设计文档 §3.4 状态页的最小实现）。"""
    try:
        import guard_client
        data = guard_client.get_last_status()
        cfg = guard_client.load_config()
        eps = cfg.get('endpoints') or {}
        return jsonify({
            'success': True,
            'available': bool(data.get('available')),
            'stale': bool(data.get('stale')),
            'enabled': bool(cfg.get('enabled')),
            'channels': {k: bool(v) for k, v in eps.items()},
            'running': guard_client.is_running(),
            # sender 单独提到顶层：仪表盘要显示「僚机」状态，而快照可能在
            # 未启用/刚启动时为空 —— 那种情况下仍然要能显示发送器的计数。
            'sender': data.get('sender') or guard_client.get_sender_stats(),
            'snapshot': data if data.get('available') else None,
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ── 自检守护配置（v0.3.1.77）────────────────────────────────────
#   GET  : 只读；token 只回 set + 掩码，响应里不含明文
#   POST : 归一化 → 原子落盘 → 热生效 → 回读归一化后的值
GUARD_EDITABLE = {
    'enabled', 'token', 'endpoints', 'ca_path',
    'interval_s', 'ts_timeout_s', 'https_timeout_s', 'probe_every_s',
    'states_interval_s', 'states_fast_s', 'queue_max', 'offline_default_s',
    'report_transition', 'report_daily_at', 'report_cooldown_s',
    'report_on_lock', 'lock_report_min_gap_s', 'lock_detect_fallback',
    'ping_fail_threshold',
    # 僚机包签名公钥（只有公钥，泄露无害；私钥在离线签名机上）
    'pkg_pubkey',
}


@system_bp.route('/api/guard/config', methods=['GET'])
def api_guard_config():
    """读守护配置（不含明文 token）。"""
    try:
        import guard_client
        cfg = guard_client.load_config()
        return jsonify({
            'success': True,
            'config': guard_client.public_config(cfg),
            'running': guard_client.is_running(),
            'limits': {
                'interval_s': [15, 60],
                'probe_every_s': [60, 150],
                'states_interval_s': [120, 1800],
                'states_fast_s': [20, 300],
                'queue_max': [1, 1000],
                'offline_default_s': [60, 21600],
                'report_cooldown_s': [300, 7200],
                'lock_report_min_gap_s': [120, 7200],
                'ping_fail_threshold': [2, 6],
                'ts_timeout_s': [2, 30],
                'https_timeout_s': [2, 30],
            },
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/config', methods=['POST'])
def api_guard_config_save():
    """保存守护配置。

    归一化 / 原子写 / 热生效三件事缺一不可：
      ① 归一化用与运行时**同一套**夹取，否则 UI 显示 600、实际跑 150；
      ② config/guard.json 含 token，必须原子写 + 0600；
      ③ 不调 apply_config 的话，用户改完必须手动重启 web 才生效（「配了没反应」）。
    """
    try:
        import guard_client
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'success': False, 'error': '请求体必须是 JSON 对象'}), 400

        cur = guard_client.load_config()
        raw = dict(cur)
        touched = [k for k in data if k in GUARD_EDITABLE]
        if not touched:
            return jsonify({'success': False, 'error': '没有可识别的字段'}), 400

        for k in touched:
            if k == 'endpoints':
                eps = data.get('endpoints')
                if not isinstance(eps, dict):
                    return jsonify({'success': False, 'error': 'endpoints 必须是对象'}), 400
                merged = dict(cur.get('endpoints') or {})
                for ck in ('ts', 'https'):
                    if ck in eps:
                        merged[ck] = str(eps.get(ck) or '').strip()
                raw['endpoints'] = merged
            elif k == 'token':
                tok = str(data.get('token') or '').strip()
                if tok:          # 空 = 不改：前端回填的是掩码，清空会把 token 抹掉
                    raw['token'] = tok
            else:
                raw[k] = data.get(k)

        cfg = guard_client.normalize_config(raw)

        # 公钥格式校验：只收 ed25519。接受别的算法等于把"签名强度"这个前提
        # 交给配置的人随手改（rsa1024 也能签，但那不是这套设计的前提）。
        if 'pkg_pubkey' in touched:
            pk = (cfg.get('pkg_pubkey') or '').strip()
            if pk and not pk.startswith('ssh-ed25519 '):
                return jsonify({'success': False,
                                'error': '僚机包公钥必须是 ssh-ed25519（离线签名机生成的那把）'}), 400

        # 启用前必须自洽，否则「保存成功但线程起不来」是最难排查的状态
        if cfg.get('enabled'):
            if not cfg.get('token'):
                return jsonify({'success': False, 'error': '启用守护必须填写令牌'}), 400
            eps = cfg.get('endpoints') or {}
            if not ((eps.get('ts') or '').strip() or (eps.get('https') or '').strip()):
                return jsonify({'success': False, 'error': '启用守护至少要配一个通道'}), 400
            https_ep = (eps.get('https') or '').strip()
            if https_ep and not https_ep.startswith('https://'):
                return jsonify({
                    'success': False,
                    'error': 'HTTPS 通道必须 https:// 开头（否则令牌会明文过公网）',
                }), 400
            if https_ep:
                ca = str(cfg.get('ca_path') or '').strip()
                if not ca or not os.path.isfile(ca):
                    # 这条不拦住的话：保存成功、线程启动，然后每次发送都撞 https_without_ca
                    # → 全部入队 → B 端 5 分钟后判设备失联。等于用一次"成功提示"换一条假告警。
                    return jsonify({
                        'success': False,
                        'error': '配了 HTTPS 通道就必须有可读的 ca_path（自签证书 pinning）',
                    }), 400

        ok_written = guard_client.atomic_write_json(guard_client.CONFIG_PATH, cfg, mode=0o600)
        if not ok_written:
            # 写失败还回"已保存"是最坏的体验：用户以为生效了，重启后配置又回退，
            # 排查方向会跑到 B 端或权限之外的地方。
            return jsonify({
                'success': False,
                'error': '配置写入失败（磁盘空间/权限），已拒绝热生效',
            }), 500
        applied = guard_client.apply_config(cfg)
        return jsonify({
            'success': True,
            'message': '已保存并生效',
            'config': guard_client.public_config(cfg),
            'applied': applied,
            'running': guard_client.is_running(),
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/test-report', methods=['POST'])
def api_guard_test_report():
    """让 A 自己推一条测试自检报告（验证「A → 企微」独立链路）。"""
    try:
        import guard_client
        ok, err = guard_client.send_test_report()
        if ok:
            return jsonify({'success': True, 'message': '测试报告已发送到「A7Z 守护」群'})
        hint = {
            'no_guard_bot_key': '还没配置「A7Z 守护」机器人的 Key（上方机器人列表里填）',
        }.get(err, err)
        return jsonify({'success': False, 'error': hint}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/push-bot', methods=['POST'])
def api_guard_push_bot():
    """手动把 A 端的守护机器人 key 同步给 B（保存时自动做过一次，失败可重试）。"""
    try:
        import guard_client
        ok, err = guard_client.push_bot_to_b()
        if ok:
            return jsonify({'success': True})
        hint = {
            'no_guard_bot_key': '还没配置「A7Z 守护」机器人的 Key',
            'no_endpoint': '还没配守护通道（TS/HTTPS 地址为空）',
        }
        msg = hint.get(err)
        if msg is None:
            msg = ('僚机拒绝了令牌（两侧 token 不一致）' if 'http_401' in err else err)
        return jsonify({'success': False, 'error': msg})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# ═══════════════════════════════════════════════════════════
# 僚机版本同步（v0.3.1.78）
#
# 设计前提（不要在实现里"简化"掉）：
#   · A 只分发、不签发：包的签名私钥在离线开发机，A 上只有公钥；
#   · B 独立验签 + **人工确认码**后才切换 → A 被拿下也换不掉见证者；
#   · 升级期间 B 必然停机，ping 会连续失败 → 用落盘窗口抑制假「B 侧失联」。
# ═══════════════════════════════════════════════════════════

# B 端错误码 → 中文。**逐条翻译**：笼统的"升级失败"会把排查方向带错。
PEER_ERR_CN = {
    'upgrade_disabled': '僚机未启用远程升级（需在 B 上把 GUARD_UPGRADE_ENABLE 设为 1）',
    'addr_not_allowed': '僚机只接受 Tailscale 网段发起的升级（当前来源被拒）',
    'verifier_missing': '僚机缺少验签模块（/opt/guard-b/.tools），需重新执行 install.sh',
    'ssh_keygen_missing': '僚机缺少 openssh-client，无法验签',
    'no_pubkey': '僚机未安装签名公钥（.trusted/pkg.pub）',
    'pubkey_identity_mismatch': '僚机公钥身份不是 a7z-guard（文件被换过？）',
    'no_signature': '包里缺 manifest.json.sig',
    'bad_signature': '签名校验不通过（包被改动，或不是这把私钥签的）',
    'hash_mismatch': '包内文件与清单不符（文件被替换）',
    'missing_file': '包缺清单里声明的文件',
    'unexpected_file': '包里有清单之外的文件（已拒绝整包）',
    'path_traversal': '包含路径穿越条目（已拒绝）',
    'absolute_path': '包含绝对路径条目（已拒绝）',
    'not_regular_file': '包含符号链接/设备等非普通文件（已拒绝）',
    'setuid_bit': '包含 setuid 位文件（已拒绝）',
    'forbidden_path': '试图修改禁止项（env / 状态 / 验签器）',
    'file_type_not_allowed': '包含不允许的文件类型（只允许 .py）',
    'not_newer': '版本不比僚机当前版本新（不支持降级）',
    'below_floor': '版本低于僚机的最低允许版本（防重放旧包）',
    'incompatible_from': '僚机当前版本不在本包的允许起跳列表里',
    'bad_version': '版本号格式非法',
    'pkg_too_large': '包超过 8MB 上限',
    'too_large': '解包后体积超限',
    'no_manifest': '包里没有 manifest.json',
    'bad_manifest': 'manifest.json 结构不合法',
    'no_local_package': 'A 端还没有已签名的僚机包（先上传）',
    'package_not_found': '指定版本的包不在 A 端库存里',
    'no_pkg_pubkey': 'A 端未配置僚机包公钥（设置页 → 守护 → 签名公钥）',
    'bad_code': '确认码不对',
    'confirm_expired': '确认码已过期（重发一次升级包即可）',
    'too_many_attempts': '确认码错太多次，本次升级已作废',
    'job_mismatch': '任务号不匹配（可能已被新的升级请求替换）',
    'no_pending': '僚机没有待确认的升级任务',
    'upgrade_in_progress': '僚机正在应用上一次升级，请稍后再试',
    'auth': '僚机令牌不匹配（两侧 token 不一致）',
    'unauthorized': '僚机令牌不匹配（两侧 token 不一致）',
    'http_401': '僚机令牌不匹配（两侧 token 不一致）',
    'http_403': '僚机拒绝了这次请求（403）',
    'b_5xx': '僚机内部错误（5xx）',
    'no_endpoint': '还没配守护通道（TS/HTTPS 地址为空）',
    'no_token': '守护令牌为空',
    'unreachable': '僚机连不上（网络/进程）',
    'timeout': '僚机响应超时',
    'no_channel': '没有可用通道',
}


def _peer_err(err):
    """把可能的 `ts=xxx; https=yyy` 组合错误拆开翻译，主要看非 auth 的那条。"""
    if not err:
        return ''
    parts = [p.strip() for p in str(err).split(';') if p.strip()]
    out = []
    for p in parts:
        code = p.split('=', 1)[-1] if '=' in p else p
        out.append(PEER_ERR_CN.get(code, code))
    seen = []
    for x in out:
        if x not in seen:
            seen.append(x)
    return '；'.join(seen)


@system_bp.route('/api/guard/peer', methods=['GET'])
def api_guard_peer():
    """僚机版本总览：可达性 + 版本 + 升级状态 + A 端本地包库存。"""
    try:
        import guard_client
        cfg = guard_client.load_config()
        eps = cfg.get('endpoints') or {}
        out = {
            'success': True,
            'configured': bool((eps.get('ts') or '').strip()
                               or (eps.get('https') or '').strip()),
            'enabled': bool(cfg.get('enabled')),
            'pubkey_set': bool((cfg.get('pkg_pubkey') or '').strip()),
            'packages': [{'version': p['version'], 'bytes': p['bytes'], 'at': p['at']}
                         for p in guard_client.list_local_packages()],
            'upgrade_window': guard_client.in_upgrade_window(),
            'reachable': False,
            'peer': None,
            'error': '',
        }
        if not out['configured']:
            out['error'] = PEER_ERR_CN['no_endpoint']
            return jsonify(out)

        ok, payload, err = guard_client.get_peer_status(cfg)
        if not ok:
            out['error'] = _peer_err(err)
            return jsonify(out)

        payload = payload if isinstance(payload, dict) else {}
        up = payload.get('upgrade') or {}
        out['reachable'] = True
        out['peer'] = {
            'version': payload.get('version'),
            'classify': payload.get('classify'),
            'alert_configured': bool((payload.get('alert') or {}).get('configured')),
            'upgrade_enabled': bool(up.get('enabled')),
            'state': up.get('state'),
            'job': up.get('job'),
            'target_version': up.get('version'),
            'confirm_code': up.get('confirm_code'),
            'confirm_expires_in': up.get('confirm_expires_in'),
            'upgrade_error': up.get('error'),
        }
        return jsonify(out)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/package', methods=['POST'])
def api_guard_peer_package():
    """上传 B 包：A 端先验签，坏包不进库存（fail fast）。"""
    try:
        import guard_client
        f = request.files.get('pkg')
        if f is None:
            return jsonify({'success': False, 'error': '没有收到文件'}), 400
        # 先看声明的长度再读流：A7Z 只有 959MB 内存，8MB 的包连读两次
        # 在内存紧张时会直接 OOM（Flask 解析 multipart 已缓冲一份）
        if request.content_length and request.content_length > guard_client.PKG_MAX_BYTES + 65536:
            return jsonify({'success': False, 'error': '包超过 8MB 上限'}), 413
        raw = f.read(guard_client.PKG_MAX_BYTES + 1)
        if len(raw) > guard_client.PKG_MAX_BYTES:
            return jsonify({'success': False, 'error': '包超过 8MB 上限'}), 413
        ok, err, info = guard_client.save_local_package(raw)
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        return jsonify({'success': True, 'package': info})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/upgrade', methods=['POST'])
def api_guard_peer_upgrade():
    """把本地已签名包推给 B 预置（**不生效**），返回待确认的任务号。"""
    try:
        import guard_client
        data = request.get_json(silent=True) or {}
        ver = str((data or {}).get('version') or '')
        ok, payload, err = guard_client.peer_prepare(version=ver)
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        payload = payload if isinstance(payload, dict) else {}
        return jsonify({
            'success': True,
            'job': payload.get('job'),
            'version': payload.get('version'),
            'files': payload.get('files'),
            'expires_in': payload.get('confirm_expires_in'),
            # B 端是否通过 API 回码（GUARD_UPGRADE_CODE_VIA_API）。为 0 时
            # 只能去 B 上看日志，UI 要提示这一点。
            'confirm_code': payload.get('confirm_code') or '',
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/confirm', methods=['POST'])
def api_guard_peer_confirm():
    """回传人工确认码 → B 切版本并重启。"""
    try:
        import guard_client
        data = request.get_json(silent=True) or {}
        job = str((data or {}).get('job') or '')
        code = str((data or {}).get('code') or '').strip()
        if not job or not code:
            return jsonify({'success': False, 'error': '任务号与确认码都必须填'}), 400
        ok, _payload, err = guard_client.peer_confirm(job=job, code=code)
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        return jsonify({'success': True, 'message': '已确认，僚机正在切换版本并重启（约 1 分钟）'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/releases', methods=['GET'])
def api_guard_peer_releases():
    """僚机本地保留的版本列表（给「回退到哪个版本」下拉用）。"""
    try:
        import guard_client
        ok, payload, err = guard_client.peer_list_releases()
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        payload = payload if isinstance(payload, dict) else {}
        return jsonify({'success': True,
                        'current': payload.get('current'),
                        'running': payload.get('running'),
                        'releases': payload.get('releases') or []})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/rollback', methods=['POST'])
def api_guard_peer_rollback():
    """让僚机回退到指定版本。

    校验全部在 B 端做（目标是否合法/完整、是否正在升级）；A 只转达，
    避免出现「A 认为可以、B 拒绝」这种两套判据打架的局面。
    """
    try:
        import guard_client
        data = request.get_json(silent=True) or {}
        ver = str(data.get('version') or '').strip()
        if not ver:
            return jsonify({'success': False, 'error': '缺少目标版本'}), 400
        ok, payload, err = guard_client.peer_rollback(version=ver)
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        payload = payload if isinstance(payload, dict) else {}
        return jsonify({'success': True,
                        'from': payload.get('from'), 'to': payload.get('to')})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@system_bp.route('/api/guard/peer/job', methods=['GET'])
def api_guard_peer_job():
    """轮询升级任务状态（B 的 journal）。"""
    try:
        import guard_client
        job = str(request.args.get('job') or '')
        ok, payload, err = guard_client.peer_upgrade_state(job=job)
        if not ok:
            return jsonify({'success': False, 'error': _peer_err(err)}), 400
        payload = payload if isinstance(payload, dict) else {}
        up = payload.get('upgrade') or {}
        if up.get('state') in ('healthy', 'rolled_back', 'failed'):
            # 任务已终态 → 关窗，恢复正常失联判定
            guard_client.close_upgrade_window()
        return jsonify({'success': True, 'peer_version': payload.get('version'),
                        'upgrade': up})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

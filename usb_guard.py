#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
usb_guard.py — USB Gadget 链路守护（独立常驻服务）
==================================================

背景（2026-09-19 实测）
----------------------
触碰/插拔 USB 线后，车机可能读不到 U 盘，且**不会自愈**，必须物理拔插一次
才恢复。实测两次故障：

    ① 16:04:01 – 16:04:57 (57s)   state=not attached
    ② 16:05:51 – 16:08:18 (147s)  state=default

两者共同签名：

    线在位(online=1, 5V) + UDC state != 'configured'

而原 gadget_health.py 只覆盖「UDC 完全未绑定」这一种情况，对「已绑定但链路
卡住」（state=default / not attached）完全落在盲区 → 全程零日志零动作。

判据（09-19 探针锁定）
----------------------
- 线在位: /sys/class/power_supply/tcpm-source-psy-14-004e/online  (1=在位 / 0=离位)
- 健康:   /sys/class/udc/<udc>/state == 'configured'

介质层判据（v0.3.1.101，M166 —— **只读观测版，不动作**）
---------------------------------------------------------
`state == 'configured'` 只证明 USB 设备**枚举**成功，证明不了「设备里的盘还在」。
主机（车机 / PC）下发 SCSI eject / START STOP UNIT 后，内核会把
`functions/mass_storage.usb0/lun.N/file` **清空**，而 UDC state 仍是 configured
→ 旧判据全程判健康，故障**静默不可观测**（与 M80 同类：判据维度少一层）。

故新增介质层采样 `_lun_snapshot()`，三态：
    ok / empty（真正掉了介质）/ mismatch（指向非期望设备）/ absent / unknown
本版**只记录、不动作**：目的是先取证「现场到底多久发生一次 eject、持续多久」。
累计数据落 data/usb_guard_lun_obs.json（跨重启），几日后据 `empty_episodes`
与 `total_empty_seconds` 决定是否升级为自动热回绑。

*注意1* current_speed **不能**单独当健康判据 —— 故障②卡死时它仍显示
        super-speed-plus，看着完全正常。
*注意2* 正常枚举瞬态实测仅 1–4s（16:05:04→05、16:05:32→33、16:08:18→22），
        故 15s 确认阈值留足余量，拔线/轻触抖动都不会误触发。

安全边界（五条）
----------------
1. 拔线闸: online=0 → 一律不动作（专治"拔线触发无限制重启、一夜约 160 次"）
2. 熔断:   **仅 L2/L3 这类重动作**计数——breaker_window 内重动作达上限
           （MAX_HEAVY_ACTIONS_PER_WINDOW）后，新故障期只记录不动作。
           ① L1（无损 soft rebind）不计数，可反复修复轻量故障
              （2026-09-20 离线回放实证：L1 若也计数，同窗口第二次故障被完全剥夺）；
           ② 上限为 3 而非 1——连续两次故障都应被救；真正的重启环（一夜数百次）
              仍会被卡住（2026-09-20 回放场景A 实证：上限 1 会让第二次故障零动作）
3. 同故障期内 L1/L2/L2.5/L3 各最多一次，恢复即清零（只升不重来）
4. 所有 gadget 写操作在 /var/run/usb_gadget_init.lock 全局锁内（M74 防抢绑）
5. DRY-RUN: 环境变量 USB_GUARD_DRY_RUN=1 时只判定不动作

处置阶梯（从故障起点计时）
--------------------------
    t >= confirm_l1 → L1 soft_connect 循环（不可用则 UDC 重绑回原控制器）
    t >= confirm_l2 → L2 usb_gadget_init.sh restart（完整兜底）
    t >= confirm_l25 → L2.5 平台驱动重绑（unbind/bind 12.usbc2，软件等价物理插拔）
    t >= confirm_l3 → L3 告警 + 写重启请求 → 硬件看门狗复位 A7Z

回滚
----
    systemctl disable --now teslausb-usb-guard.service
"""
import fcntl
import json
import logging
import os
import stat
import subprocess
import sys
import time
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s [USBGuard] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout,
)
logger = logging.getLogger("USBGuard")

# ── 路径常量 ──
GADGET_NAME = "tesla_usb"
GADGET_BASE_DIR = "/sys/kernel/config/usb_gadget"
GADGET_DIR = GADGET_BASE_DIR + "/" + GADGET_NAME
UDC_FILE = GADGET_DIR + "/UDC"
UDC_CLASS_DIR = "/sys/class/udc"
GADGET_INIT_SCRIPT = "/opt/radxa_data/usb_gadget_init.sh"
LOCK_FILE = "/var/run/usb_gadget_init.lock"

# L2.5 平台驱动重绑：故障实证（9-12 journal）显示 xhci-hcd remove / USB bus deregistered
# 发生在 12.usbc2（USB2 复合体）父设备层，gadget UDC 是其子设备。
# 对父设备做 unbind/bind = 触发驱动 remove()→probe() = 整条 USB2 复合体全量重探，
# 是"软件等价物理插拔"，且不必整机复位。
DWC3_PLATFORM_DRIVER = "/sys/bus/platform/drivers/sunxi-plat-dwc3"
DWC3_PLATFORM_DEVICE = "12.usbc2"
PLATFORM_REBIND_SETTLE = 2   # unbind → bind 之间的间隔（秒）
PLATFORM_REBIND_WAIT = 12    # bind 后等设备树重建的最长等待（秒）

# 线在位判据：ET7304 (i2c 14-004e) 的 TCPM 电源节点。
# online=1/voltage=5000000 表示车机侧 VBUS 在位；online=0/voltage=0 表示线离位。
PSU_DIR = "/sys/class/power_supply/tcpm-source-psy-14-004e"
PSU_ONLINE = PSU_DIR + "/online"
PSU_VOLTAGE = PSU_DIR + "/voltage_now"

SENTRY_CONFIG = "/opt/radxa_data/teslausb/config/sentry.json"
DATA_DIR = "/opt/radxa_data/teslausb/data"
STATUS_FILE = DATA_DIR + "/usb_guard_status.json"
REBOOT_REQUEST_FILE = DATA_DIR + "/usb_guard_reboot_request.json"

# 当前模式标志文件（由 routes/misc_routes.switch_mode、usb_gadget_init.sh、
# present_usb.sh 共同维护）：present / edit。用于区分「gadget 故意解绑」与
# 「链路卡死」——见 tick() 的 Edit 模式闸（教训 M103）。
MODE_FILE = "/tmp/teslausb_mode"

# ── 介质层（v0.3.1.101，M166；只读观测，不做任何写操作）──
# mass_storage 功能目录：lun.N/file 为空 = 主机 eject 后未回绑。
LUN_FUNC_DIR = GADGET_DIR + "/functions/mass_storage.usb0"
# 顺序与取值必须与 usb_gadget_init.sh 的 LUN_DEVICES 一致；
# 启动首个 tick 会比对实际值并打日志，双源漂移可观测（不自动改绑）。
LUN_EXPECTED = (
    (0, "/dev/nvme0n1p2"),   # TESLACAM（本地同时 ro 挂载在 /mnt/teslacam）
    (1, "/dev/nvme0n1p3"),   # MUSIC
    (2, "/dev/nvme0n1p4"),   # LIGHTSHOW
    (3, "/dev/nvme0n1p5"),   # BOOMBOX
)
LUN_LABELS = ("TESLACAM", "MUSIC", "LIGHTSHOW", "BOOMBOX")
# 观测累计（跨重启）：仅在状态跃迁时原子写，避免 microSD 写放大
LUN_OBS_FILE = DATA_DIR + "/usb_guard_lun_obs.json"

# 重启请求有效期（秒）：看门狗只认这个窗口内的请求，避免陈旧文件在重启后被消费。
REBOOT_REQUEST_TTL = 600

# 配置默认值（与 templates/system.html + config/sentry.json 的 usb_guard 段一致）
DEFAULT_CFG = {
    "enabled": True,
    "poll_interval_seconds": 3,
    "confirm_l1_seconds": 15,
    "confirm_l2_seconds": 30,
    "confirm_l25_seconds": 60,
    "confirm_l3_seconds": 150,
    "allow_platform_rebind": False,
    "breaker_window_seconds": 1800,
    "push_cooldown_seconds": 30,
}
# 数值键的合法区间（与 routes/system_routes.py 的 USB_GUARD_RANGES 保持一致）
CFG_RANGES = {
    "poll_interval_seconds": (1, 60),
    "confirm_l1_seconds": (5, 600),
    "confirm_l2_seconds": (6, 900),
    "confirm_l25_seconds": (7, 1500),
    "confirm_l3_seconds": (7, 1800),
    "breaker_window_seconds": (60, 86400),
    "push_cooldown_seconds": (1, 3600),
}
CFG_RELOAD_INTERVAL = 60  # 秒，定期重读配置，UI 改动免重启生效

# 重动作阶梯集合：只有这些计入熔断（L1 无损，不计数）。
HEAVY_STAGES = ("L2", "L2.5", "L3")
# 熔断上限：breaker_window 内允许的重动作次数，超过才静默。
# 取 3 而非 1 —— 连续两次故障都应被救；真正的重启环（一夜数百次）仍被卡住。
MAX_HEAVY_ACTIONS_PER_WINDOW = 3

DRY_RUN = os.environ.get("USB_GUARD_DRY_RUN", "") == "1"


# ═══════════════════════════════════════════════════════════
# 基础读取
# ═══════════════════════════════════════════════════════════
def _read_text(path: str, limit: int = 256) -> str:
    """读取 sysfs/普通文本文件，失败/不存在返回空串（绝不抛异常）。"""
    try:
        with open(path, "r") as f:
            return f.read(limit).strip()
    except (OSError, IOError):
        return ""


def _load_cfg() -> dict:
    """读取 sentry.json 的 usb_guard 段，缺失/非法键回落到默认值。"""
    cfg = dict(DEFAULT_CFG)
    try:
        with open(SENTRY_CONFIG, "r", encoding="utf-8") as f:
            raw = json.load(f)
        sect = raw.get("usb_guard") or {}
        if isinstance(sect, dict):
            for k, default in DEFAULT_CFG.items():
                v = sect.get(k, default)
                if isinstance(default, bool):
                    cfg[k] = bool(v)
                else:
                    lo, hi = CFG_RANGES.get(k, (1, 10 ** 9))
                    try:
                        cfg[k] = min(max(int(v), lo), hi)
                    except (TypeError, ValueError):
                        cfg[k] = default
    except (OSError, IOError, ValueError):
        pass
    # 阶梯必须单调递增，否则修正（防 UI 填错导致 L2 早于 L1）
    l1 = cfg["confirm_l1_seconds"]
    cfg["confirm_l2_seconds"] = max(cfg["confirm_l2_seconds"], l1 + 1)
    cfg["confirm_l25_seconds"] = max(cfg["confirm_l25_seconds"], cfg["confirm_l2_seconds"] + 1)
    cfg["confirm_l3_seconds"] = max(cfg["confirm_l3_seconds"], cfg["confirm_l25_seconds"] + 1)
    return cfg


def _udc_busy_elsewhere(name: str) -> bool:
    """该 UDC 是否被 tesla_usb 以外的 configfs gadget 占用（与 usb_gadget_init.sh 同规则，M188）。"""
    try:
        gadgets = os.listdir(GADGET_BASE_DIR)
    except OSError:
        return False
    for g in gadgets:
        if g == GADGET_NAME:
            continue
        if _read_text(os.path.join(GADGET_BASE_DIR, g, "UDC")) == name:
            return True
    return False


def _pick_udc() -> str:
    """挑一个 UDC 控制器名：车机口优先（名字含 *xhci* 或 *dwc3*，与 usb_gadget_init.sh 同规则，
    M188），跳过被其它 configfs gadget 占用的；都没有时退到任意第一个。"""
    try:
        names = sorted(os.listdir(UDC_CLASS_DIR))
    except OSError:
        return ""
    if not names:
        return ""
    free = [u for u in names if not _udc_busy_elsewhere(u)] or list(names)
    car = [u for u in free if ("xhci" in u or "dwc3" in u)]
    return (car + [u for u in free if u not in car])[0]


# online 不可读告警节流（模块级；5 分钟内只提醒一次，避免每 3s 刷屏）
_ONLINE_WARN_AT = [0.0]


def intended_mode() -> str:
    """当前**意图模式**：'present' / 'edit'，读不到或值非法返回 ''。

    Edit 模式下 gadget 是故意解绑的（车机线往往还插着），因此
    「线在位 + UDC 未 configured」是预期状态而非链路故障。读不到标志时
    返回 ''（调用方据此维持原有自愈行为，fail-open，不削弱 M80 的保护）。
    """
    m = _read_text(MODE_FILE)
    return m if m in ("present", "edit") else ""


def _is_block_device(dev: str) -> bool:
    """设备节点是否存在且为块设备（只用于 detail 说明，不影响三态判定）。"""
    try:
        return stat.S_ISBLK(os.stat(dev).st_mode)
    except OSError:
        return False


def _lun_snapshot() -> tuple:
    """介质层三态采样。返回 (state, detail)，绝不抛异常。

    ok       : 所有已创建的 lun 目录，file 值 == 期望设备
    empty    : 存在 lun 目录但 file 读回为空  ← 真正的「盘没了」
    mismatch : 非空但 != 期望值（人为改绑 / 外部脚本切换，不抢）
    absent   : gadget 在，但 mass_storage 功能目录不存在（清理残留 / 重建中）
    unknown  : gadget 目录本身不存在（Edit 模式 / 未初始化）

    只有 empty 是 fail，其余一律不处置（M159 三态：ok/failed/unknown，
    只有 failed 允许处置）。本版对 empty 也只记录。
    """
    if not os.path.isdir(GADGET_DIR):
        return "unknown", "gadget 目录不存在（Edit 模式或未初始化）"
    if not os.path.isdir(LUN_FUNC_DIR):
        return "absent", "mass_storage 功能目录不存在: %s" % LUN_FUNC_DIR

    empties, mismatches, missing_dev, oks = [], [], [], []
    for idx, dev in LUN_EXPECTED:
        lun_dir = "%s/lun.%d" % (LUN_FUNC_DIR, idx)
        if not os.path.isdir(lun_dir):
            continue      # 该 LUN 未创建（只绑了部分 LUN）→ 不算介质故障
        cur = _read_text(lun_dir + "/file")
        if not cur:
            empties.append("lun.%d(%s)" % (idx, LUN_LABELS[idx]))
            if not _is_block_device(dev):
                missing_dev.append(dev)
        elif cur != dev:
            mismatches.append("lun.%d=%s(期望 %s)" % (idx, cur, dev))
        else:
            oks.append("lun.%d" % idx)

    if empties:
        detail = "为空: %s" % ",".join(empties)
        if missing_dev:
            detail += "；期望设备不存在: %s" % ",".join(missing_dev)
        return "empty", detail
    if mismatches:
        return "mismatch", "指向非期望设备: %s" % ",".join(mismatches)
    if not oks:
        return "unknown", "未发现任何已创建的 lun 目录"
    return "ok", "已绑定: %s" % ",".join(oks)


def _load_lun_obs() -> dict:
    """读介质层观测累计。文件缺失/非法 → 全零基线（绝不抛异常）。"""
    base = {
        "empty_episodes": 0,      # 累计发生次数
        "empty_open": 0,          # 1=当前仍处于空档（跨重启接管用）
        "empty_since_ts": 0,      # 本次空档起点（epoch）
        "last_empty_at": "",
        "last_recover_at": "",
        "last_empty_seconds": 0,
        "total_empty_seconds": 0,
        "max_empty_seconds": 0,
        # 观测起点（首次落盘时写入，只为"这个统计从什么时候开始算"留证）
        "baseline_at": "",
        "baseline_state": "",
    }
    try:
        with open(LUN_OBS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, IOError, ValueError):
        return base
    if not isinstance(raw, dict):
        return base
    for k, dv in base.items():
        v = raw.get(k, dv)
        if isinstance(dv, int):
            if isinstance(v, bool):
                continue
            try:
                base[k] = max(0, int(v))
            except (TypeError, ValueError):
                pass
        elif isinstance(v, str):
            base[k] = v[:32]
    return base


def probe() -> dict:
    """只读采样当前链路状态。返回 dict，绝不抛异常。"""
    udc = _read_text(UDC_FILE)
    state = _read_text("%s/%s/state" % (UDC_CLASS_DIR, udc)) if udc else ""
    online = _read_text(PSU_ONLINE)
    voltage = _read_text(PSU_VOLTAGE)
    lun_state, lun_detail = _lun_snapshot()

    if online in ("0", "1"):
        cable = online == "1"
        cable_src = "online"
    else:
        # online 节点不可读 → 保守判「线离位」、一律不动作（拔线闸安全边界）。
        # 宁可漏动作也不误动作：拔线触发无限制重启正是本守护要消灭的原始故障。
        # 告警节流（5min）以便发现电源节点异常导致的「守护静默失效」。
        cable = False
        cable_src = "online_unreadable"
        _now = time.time()
        if _now - _ONLINE_WARN_AT[0] > 300:
            _ONLINE_WARN_AT[0] = _now
            logger.warning("online 节点不可读（%s），保守判定线离位、不动作", PSU_ONLINE)

    return {
        "udc": udc,
        "state": state,
        "online": online,
        "voltage": voltage,
        "cable": cable,
        "cable_src": cable_src,
        "healthy": bool(udc) and state == "configured",
        "gadget_ok": os.path.isdir(GADGET_DIR),
        "lun_state": lun_state,
        "lun_detail": lun_detail,
    }


# ═══════════════════════════════════════════════════════════
# 全局锁与 gadget 写操作
# ═══════════════════════════════════════════════════════════
def _op_l1(target: str) -> tuple:
    """
    L1 处置：最轻量的"模拟拔插"。
    先试 soft_connect 循环（只断/接 UDC，不动 configfs）；不可用则解绑再绑回原控制器。
    调用方须已持有全局锁。
    返回 (成功, 说明)。
    """
    if not target:
        return False, "无可绑定的 UDC 控制器"

    sc_path = "%s/%s/soft_connect" % (UDC_CLASS_DIR, target)
    sc_err = ""
    if os.path.exists(sc_path):
        try:
            with open(sc_path, "w") as f:
                f.write("disconnect")
            time.sleep(2)
            with open(sc_path, "w") as f:
                f.write("connect")
            # 写入成功 ≠ 链路恢复：回读 state 记入日志（M188）
            st = _read_text("%s/%s/state" % (UDC_CLASS_DIR, target))
            return True, "soft_connect 循环 (%s；回读 state=%s)" % (target, st or "(空)")
        except (OSError, IOError) as e:
            sc_err = str(e)

    # 回退：UDC 解绑 → 重新绑回原控制器（不卸载分区，不 fsck）
    try:
        with open(UDC_FILE, "w") as f:
            f.write("\n")
        time.sleep(2)
        with open(UDC_FILE, "w") as f:
            f.write(target)
    except (OSError, IOError) as e:
        return False, "UDC 重绑异常: %s" % e

    bound = _read_text(UDC_FILE)
    if bound == target:
        st = _read_text("%s/%s/state" % (UDC_CLASS_DIR, target))
        note = "UDC 重绑回 %s（回读 state=%s）" % (target, st or "(空)")
        if sc_err:
            note += "（soft_connect 不可用: %s）" % sc_err
        return True, note
    return False, "UDC 重绑验证失败: 期望 %s 实际 %s" % (target, bound or "(空)")


def _with_gadget_lock(fn, *args, **kwargs):
    """
    在 /var/run/usb_gadget_init.lock 全局锁内执行 gadget 写操作（M74 防并发抢绑）。
    拿不到锁 → 返回 None（本轮让行，绝不抢绑）。
    锁文件不可用 → fail-open 照常执行（与 usb_gadget_init.sh 的失败开放策略一致，
    避免"锁不可用 → 永不恢复"的连带故障）。
    """
    fd = None
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as e:
        logger.warning("全局锁不可用(%s)，fail-open 不加锁执行", e)
        return fn(*args, **kwargs)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("未取得 gadget 全局锁（另有实例在操作），本轮让行")
            return None
        return fn(*args, **kwargs)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _run_l2_restart() -> tuple:
    """
    L2 处置：完整 restart（stop → sleep 2 → start）。

    *注意* 这里**故意不持外层锁**：usb_gadget_init.sh 内部自带 flock -n，
    若外层已持锁，脚本会判定"另一实例在跑"而直接 exit 0 —— 看起来成功、
    实际什么都没做。故必须让脚本自己去拿锁。
    """
    if not os.path.isfile(GADGET_INIT_SCRIPT):
        return False, "初始化脚本不存在: %s" % GADGET_INIT_SCRIPT
    try:
        r = subprocess.run(
            ["/bin/bash", GADGET_INIT_SCRIPT, "restart"],
            capture_output=True, timeout=90, text=True,
        )
        if r.returncode == 0:
            return True, "usb_gadget_init.sh restart"
        return False, "restart rc=%d %s" % (r.returncode, (r.stderr or "")[:160])
    except subprocess.TimeoutExpired:
        return False, "restart 超时 (>90s)"
    except Exception as e:
        return False, "restart 异常: %s" % e


def _op_l25_platform_rebind() -> tuple:
    """L2.5 处置：对 12.usbc2 平台设备 unbind/bind，迫使整条 USB2 复合体重探。
    调用方须已持有全局锁。返回 (成功, 说明)。"""
    unbind = os.path.join(DWC3_PLATFORM_DRIVER, "unbind")
    bind = os.path.join(DWC3_PLATFORM_DRIVER, "bind")
    if not (os.path.exists(unbind) and os.path.exists(bind)):
        return False, "平台驱动 bind/unbind 节点不存在: %s" % DWC3_PLATFORM_DRIVER
    dev_dir = "/sys/bus/platform/devices/" + DWC3_PLATFORM_DEVICE
    try:
        with open(unbind, "w") as f:
            f.write(DWC3_PLATFORM_DEVICE)
        time.sleep(PLATFORM_REBIND_SETTLE)
        with open(bind, "w") as f:
            f.write(DWC3_PLATFORM_DEVICE)
    except (OSError, IOError) as e:
        return False, "平台 unbind/bind 异常: %s" % e
    # 等设备树重建 + configfs 重新绑回 UDC
    deadline = time.monotonic() + PLATFORM_REBIND_WAIT
    while time.monotonic() < deadline:
        if os.path.isdir(dev_dir) and _read_text(UDC_FILE):
            break
        time.sleep(1)
    if not os.path.isdir(dev_dir):
        return False, "平台设备 %s 未回来（bind 失败）" % DWC3_PLATFORM_DEVICE
    if not _read_text(UDC_FILE):
        return False, "平台设备已回来但 UDC 未重新绑定"
    return True, "平台重绑 %s 完成" % DWC3_PLATFORM_DEVICE


def _write_json_atomic(path: str, payload: dict) -> bool:
    """原子写 JSON（tmp + os.replace），避免看门狗读到半截文件。"""
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except (OSError, IOError, TypeError, ValueError) as e:
        logger.error("写 JSON 失败 %s: %s", path, e)
        return False


# ═══════════════════════════════════════════════════════════
# 守护主体
# ═══════════════════════════════════════════════════════════
class UsbGuard(object):
    """USB Gadget 链路守护状态机。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cfg_loaded_at = time.time()
        self.fault_since = None       # 本次故障期起点（None = 无故障）
        self.stages_done = set()      # 本故障期已执行的阶梯 {L1,L2,L2.5,L3}
        self.heavy_action_times = []  # 窗口内重动作时刻列表（L2/L3；L1 不计数）
        self.last_push_at = 0.0       # 上次告警推送时刻（冷却用）
        self.last_state = ""          # 上一轮 state，用于变化日志
        self.episode_suppressed = False  # 本故障期是否因熔断被抑制
        # 介质层观测（只读，M166）：跨重启接管未结束的空档，避免重启把同一次故障多计一次
        self.lun_obs = _load_lun_obs()
        self.lun_state_last = "empty" if self.lun_obs["empty_open"] else ""
        self.lun_empty_since = float(self.lun_obs["empty_since_ts"]) or None
        if self.lun_obs["empty_open"]:
            logger.warning("接管未结束的介质空档（自 %s 起，累计 %d 次），本次不重复计数",
                           self.lun_obs["last_empty_at"] or "(未知)",
                           self.lun_obs["empty_episodes"])
        self._baseline_done = False   # 启动基线是否已落盘（首个 tick 处理）

    # ── 告警推送（带冷却） ──
    def _push(self, text: str) -> None:
        cd = self.cfg["push_cooldown_seconds"]
        now = time.time()
        if now - self.last_push_at < cd:
            logger.info("告警冷却中（%.0fs < %ds），跳过推送", now - self.last_push_at, cd)
            return
        self.last_push_at = now
        if DRY_RUN:
            logger.info("[DRY-RUN] 本应推送: %s", text)
            return
        try:
            from weixin_notifier import WeixinNotifier
            ok = WeixinNotifier(bot_name="系统通知").send_text(text)
            logger.info("告警推送%s", "成功" if ok else "失败")
        except Exception as e:
            logger.warning("告警推送异常: %s", e)

    # ── 熔断判定（按"窗口内重动作次数"计，而非"距上次动作时长"）──
    def _prune_heavy(self, now: float) -> None:
        """丢掉滑出窗口的重动作记录。"""
        win = self.cfg["breaker_window_seconds"]
        self.heavy_action_times = [t for t in self.heavy_action_times if t >= now - win]

    def _breaker_open(self, now: float) -> bool:
        """熔断是否生效——窗口内重动作（L2/L3）次数达上限才生效。
        L1（无损 soft rebind）不计数，可反复修复轻量故障。"""
        self._prune_heavy(now)
        return len(self.heavy_action_times) >= MAX_HEAVY_ACTIONS_PER_WINDOW

    # ── L1 / L2 / L3 ──
    # 返回值约定：True=已实际执行（计入本故障期阶梯 + 重动作计数）；
    #            False=本轮未执行（让行/写失败），不计入、下一 tick 重试。
    def _do_l1(self, snap: dict) -> bool:
        want = _pick_udc()
        if snap["udc"] and want and snap["udc"] != want:
            # 绑错 UDC（M188）：gadget 绑到了非车机口的控制器（如 4100000），
            # soft_connect 只会打在那个错口上空转；直接完整重绑，让
            # usb_gadget_init.sh（修复后的 get_udc）选回 *xhci* 车机口。
            logger.warning("L1 检测到 UDC 绑错（当前=%s，应为=%s）→ 改为完整重绑",
                           snap["udc"], want)
            ok = self._do_l2(snap)
            # 实际执行的是 L2：tick() 收到 True 只会记 "L1" 且不计重动作
            # （L1 不在 HEAVY_STAGES）→ 下一 tick 会立刻再跑一次 restart，
            # 且熔断少计一次。这里补记 L2 + 重动作时间（M188 交叉审查 blocker）。
            self.stages_done.add("L2")
            self.heavy_action_times.append(time.time())
            return ok
        target = snap["udc"] or want
        logger.warning("L1 触发：轻量重绑（目标 UDC=%s, state=%s）",
                       target or "(无)", snap["state"] or "(空)")
        if DRY_RUN:
            logger.info("[DRY-RUN] 本应执行 L1：soft_connect 循环 / UDC 重绑")
            return True
        res = _with_gadget_lock(_op_l1, target)
        if res is None:
            logger.warning("L1 未取得全局锁（另有实例在操作），本轮让行、下轮重试")
            return False
        ok, note = res
        logger.warning("L1 结果：%s — %s", "成功" if ok else "失败", note)
        return True

    def _do_l2(self, snap: dict) -> bool:
        logger.warning("L2 触发：完整 restart gadget")
        if DRY_RUN:
            logger.info("[DRY-RUN] 本应执行 L2：%s restart", GADGET_INIT_SCRIPT)
            return True
        ok, note = _run_l2_restart()
        logger.warning("L2 结果：%s — %s", "成功" if ok else "失败", note)
        return True

    def _do_l25(self, snap: dict) -> bool:
        logger.warning("L2.5 触发：平台驱动重绑（%s / %s）", DWC3_PLATFORM_DEVICE, DWC3_PLATFORM_DRIVER)
        if not self.cfg.get("allow_platform_rebind", False):
            logger.warning("L2.5 未启用（allow_platform_rebind=false）—— 跳过真动作，继续交由 L3 兜底")
            return True
        if DRY_RUN:
            logger.info("[DRY-RUN] 本应执行 L2.5：unbind/bind %s + 重跑 gadget init", DWC3_PLATFORM_DEVICE)
            return True
        res = _with_gadget_lock(_op_l25_platform_rebind)
        if res is None:
            logger.warning("L2.5 未取得全局锁（另有实例在操作），本轮让行、下轮重试")
            return False
        ok, note = res
        logger.warning("L2.5 平台重绑结果：%s — %s", "成功" if ok else "失败", note)
        if not ok:
            # bind 失败 = USB2 复合体可能已消失，不能干等 L3 阈值，立即走整机复位
            logger.critical("L2.5 失败：平台设备未恢复，立即请求整机复位（不等 L3 阈值）")
            self._do_l3(snap)
            self.stages_done.add("L3")
            return True
        # 平台回来了 → 重跑 gadget init 重新绑定 configfs（不持锁：脚本自带 flock）
        ok2, note2 = _run_l2_restart()
        logger.warning("L2.5 后重绑 gadget：%s — %s", "成功" if ok2 else "失败", note2)
        return True

    def _do_l3(self, snap: dict) -> bool:
        logger.critical("L3 触发：L1/L2/L2.5 均未恢复链路，请求看门狗硬件复位 A7Z")
        detail = "udc=%s state=%s online=%s voltage=%s" % (
            snap["udc"] or "(无)", snap["state"] or "(空)",
            snap["online"] or "(无)", snap["voltage"] or "(无)")
        if DRY_RUN:
            logger.info("[DRY-RUN] 本应写重启请求 + 告警：%s", detail)
            return True
        wrote = _write_json_atomic(REBOOT_REQUEST_FILE, {
            "requested_at": time.time(),
            "requested_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reason": "usb_guard: 线在位但 UDC 链路持续未 configured，L1/L2/L2.5 无效",
            "detail": detail,
        })
        if not wrote:
            logger.error("重启请求写入失败，本轮不计入、下轮重试")
            return False
        _tried = ",".join(sorted(self.stages_done)) or "无"
        self._push(
            "【TeslaUSB】USB 存储链路卡死且软件层恢复无效，已请求重启设备。\n"
            "现象：线在位但车机识别不到 U 盘（%s）。\n"
            "已尝试阶梯：%s，均未恢复。" % (detail, _tried))
        return True

    # ── 故障期管理 ──
    def _reset_fault(self, snap: dict, reason: str = "") -> None:
        if self.fault_since is not None:
            dur = time.time() - self.fault_since
            if reason:
                logger.info("%s（故障期清零，持续 %.0fs，已执行阶梯: %s）",
                            reason, dur, ",".join(sorted(self.stages_done)) or "无")
            elif snap["healthy"]:
                logger.info("链路恢复正常（故障持续 %.0fs，已执行阶梯: %s）",
                            dur, ",".join(sorted(self.stages_done)) or "无")
            else:
                logger.info("线已离位，故障期清零（持续 %.0fs）", dur)
        self.fault_since = None
        self.stages_done = set()
        self.episode_suppressed = False

    # ── 介质层观测（只读，M166）──
    def _save_lun_obs(self) -> None:
        """仅在状态跃迁时调用：原子写，杜绝每 3s 写盘（microSD 写放大 + 半截文件）。"""
        self.lun_obs["empty_since_ts"] = int(self.lun_empty_since or 0)
        _write_json_atomic(LUN_OBS_FILE, self.lun_obs)

    def _ensure_lun_obs_baseline(self, snap: dict, now: float) -> None:
        """启动后首次 tick 落一次基线，让「观察几天」立刻有可读文件。

        只在两种情况写盘（正常重启零写放大；即使 10s 崩溃重启也不会反复写 SD 卡）：
          1) 文件不存在            → 建基线（全零计数 + 观测起点）
          2) 文件存在但无法解析（损坏）→ 回零基线重写并告警
        文件存在且可解析 → **绝不重写**，不覆盖已累计的 empty_episodes。
        """
        if os.path.exists(LUN_OBS_FILE):
            try:
                with open(LUN_OBS_FILE, "r", encoding="utf-8") as f:
                    json.load(f)
                return                      # 完好 → 不动
            except (OSError, IOError, ValueError):
                logger.warning("介质层观测文件损坏，重写零基线: %s", LUN_OBS_FILE)
        self.lun_obs["baseline_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        self.lun_obs["baseline_state"] = str(snap.get("lun_state", ""))[:16]
        self._save_lun_obs()
        logger.info("介质层观测基线已建立（起点 %s，当前 %s，%s）",
                    self.lun_obs["baseline_at"], self.lun_obs["baseline_state"],
                    snap.get("lun_detail", ""))

    def _observe_lun(self, snap: dict, now: float) -> None:
        """记录介质层状态跃迁。**不写 sysfs、不动作**，只留证据。

        落盘时机严格限定在跃迁点：ok→empty（新一次空档）、empty→非empty（恢复）。
        持续为空期间不重复写盘、不重复刷日志。
        """
        st = snap.get("lun_state", "")
        prev = self.lun_state_last
        if st == prev:
            return
        self.lun_state_last = st
        obs = self.lun_obs

        if st == "empty":
            self.lun_empty_since = now
            obs["empty_episodes"] = int(obs.get("empty_episodes", 0)) + 1
            obs["empty_open"] = 1
            obs["last_empty_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            logger.warning(
                "介质层异常（观测模式，不动作）：%s | udc=%s state=%s cable=%s online=%s | 累计第 %d 次",
                snap.get("lun_detail", ""), snap["udc"] or "(空)", snap["state"] or "(空)",
                snap["cable"], snap["online"] or "(无)", obs["empty_episodes"])
            self._save_lun_obs()
            return

        if prev == "empty":
            dur = int(max(0.0, now - (self.lun_empty_since or now)))
            self.lun_empty_since = None
            obs["empty_open"] = 0
            obs["last_recover_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            obs["last_empty_seconds"] = dur
            obs["total_empty_seconds"] = int(obs.get("total_empty_seconds", 0)) + dur
            obs["max_empty_seconds"] = max(int(obs.get("max_empty_seconds", 0)), dur)
            logger.warning(
                "介质层恢复：LUN 已重新绑定（本次为空 %ds，最长 %ds，累计 %ds / %d 次）",
                dur, obs["max_empty_seconds"], obs["total_empty_seconds"],
                obs["empty_episodes"])
            self._save_lun_obs()
            return

        if st in ("absent", "unknown", "mismatch"):
            logger.info("介质层: %s（%s）", st, snap.get("lun_detail", ""))

    def tick(self) -> None:
        # 定期重载配置（UI 改动免重启生效）
        now = time.time()
        if now - self.cfg_loaded_at >= CFG_RELOAD_INTERVAL:
            self.cfg = _load_cfg()
            self.cfg_loaded_at = now

        snap = probe()

        # 介质层观测（v0.3.1.101 只读版）：放在 enabled / Edit 闸之前——
        # 观测无副作用，disabled 与 Edit 期间同样需要留证据（否则"观察几天"会漏样本）。
        if not self._baseline_done:
            self._baseline_done = True
            self._ensure_lun_obs_baseline(snap, now)
        self._observe_lun(snap, now)

        # 状态变化时留痕（web 日志里能直接看到链路抖动）
        if snap["state"] != self.last_state:
            logger.info("UDC state: %s → %s（cable=%s/%s online=%s）",
                        self.last_state or "(空)", snap["state"] or "(空)",
                        snap["cable"], snap["cable_src"], snap["online"] or "(无)")
            self.last_state = snap["state"]

        if not self.cfg["enabled"]:
            return

        # ── Edit 模式闸（v0.3.1.64，教训 M103）────────────────────────────
        # Edit 模式下 gadget 是**故意**解绑的（车机线往往还插着），
        # 「线在位 + UDC 未 configured」属于预期状态，不是链路故障。不拦的话：
        #   切到 Edit ~30s 后触发 L2 `usb_gadget_init.sh restart`
        #   → 其 remount_all_ro 把 cam 分区强制打回只读 + 重新绑 gadget
        #   → 用户刚切到的 Edit 被"修"回 Present，且正在跑的手动清理
        #     每个文件都是 [Errno 30] Read-only file system（实测单次 4080 条）。
        # 判据取 /tmp/teslausb_mode（switch_mode 与 usb_gadget_init.sh 都会写）；
        # 读不到时维持原行为，不削弱对真实卡死的自愈（M80）。
        if intended_mode() == "edit":
            self._reset_fault(snap, reason="Edit 模式：gadget 为故意解绑，非链路故障")
            self._write_status(snap, "edit_mode", 0.0)
            return

        # 拔线闸 / 健康 → 一律不动作
        if (not snap["cable"]) or snap["healthy"]:
            self._reset_fault(snap)
            self._write_status(snap, "normal", 0.0)
            return

        # ── 进入故障期 ──
        now = time.time()
        if self.fault_since is None:
            self.fault_since = now
            self.stages_done = set()
            if self._breaker_open(now):
                self.episode_suppressed = True
                logger.warning(
                    "检测到故障（线在位但 state=%s），但熔断生效中"
                    "（窗口 %ds 内重动作已达 %d/%d 次）——本期只记录不动作",
                    snap["state"] or "(空)", self.cfg["breaker_window_seconds"],
                    len(self.heavy_action_times), MAX_HEAVY_ACTIONS_PER_WINDOW)
            else:
                logger.warning(
                    "检测到故障：线在位(online=%s) 但 UDC state=%s（udc=%s, gadget_ok=%s），"
                    "进入确认期（L1@%ds / L2@%ds / L2.5@%ds / L3@%ds）",
                    snap["online"] or "(无)", snap["state"] or "(空)",
                    snap["udc"] or "(未绑定)", snap["gadget_ok"],
                    self.cfg["confirm_l1_seconds"], self.cfg["confirm_l2_seconds"],
                    self.cfg["confirm_l25_seconds"], self.cfg["confirm_l3_seconds"])

        elapsed = now - self.fault_since
        self._write_status(snap, "fault", elapsed)

        if self.episode_suppressed:
            return

        # 阶梯：到点且本故障期未执行过 → 执行一次（熔断在动作前复查）
        ladder = (
            ("L1", self.cfg["confirm_l1_seconds"], self._do_l1),
            ("L2", self.cfg["confirm_l2_seconds"], self._do_l2),
            ("L2.5", self.cfg["confirm_l25_seconds"], self._do_l25),
            ("L3", self.cfg["confirm_l3_seconds"], self._do_l3),
        )
        for name, threshold, action in ladder:
            if elapsed < threshold or name in self.stages_done:
                continue
            if action(snap) is False:
                # 让行（未取得全局锁）或写失败：本轮不计入已执行、不计重动作次数，
                # 下一 tick 重试同一级——绝不因"没做过的事"提前升到更重的 L2/L3。
                break
            self.stages_done.add(name)
            if name in HEAVY_STAGES:
                # 只有重动作计数：L1 无损可反复做；窗口内允许 MAX 次重动作，
                # 超限才静默（防重启环，但不再"一次就锁死整个窗口"）。
                self.heavy_action_times.append(time.time())
            break  # 一轮只升一级，下一 tick 再评估

    # ── 状态落盘（供 /system 页与排障） ──
    def _write_status(self, snap: dict, phase: str, elapsed: float) -> None:
        _now = time.time()
        self._prune_heavy(_now)
        _write_json_atomic(STATUS_FILE, {
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "phase": phase,
            "cable": snap["cable"],
            "cable_source": snap["cable_src"],
            "online": snap["online"],
            "voltage": snap["voltage"],
            "udc": snap["udc"],
            "state": snap["state"],
            "healthy": snap["healthy"],
            "gadget_ok": snap["gadget_ok"],
            # 介质层（v0.3.1.101 只读观测）：只增字段，不改既有语义
            "lun_state": snap.get("lun_state", ""),
            "lun_detail": snap.get("lun_detail", ""),
            "lun_obs": {
                "empty_episodes": self.lun_obs.get("empty_episodes", 0),
                "empty_open": self.lun_obs.get("empty_open", 0),
                "last_empty_at": self.lun_obs.get("last_empty_at", ""),
                "last_recover_at": self.lun_obs.get("last_recover_at", ""),
                "last_empty_seconds": self.lun_obs.get("last_empty_seconds", 0),
                "total_empty_seconds": self.lun_obs.get("total_empty_seconds", 0),
                "max_empty_seconds": self.lun_obs.get("max_empty_seconds", 0),
            },
            "fault_elapsed_seconds": round(elapsed, 1),
            "stages_done": sorted(self.stages_done),
            "breaker_open": self._breaker_open(_now),
            "heavy_actions_in_window": len(self.heavy_action_times),
            "max_heavy_actions_per_window": MAX_HEAVY_ACTIONS_PER_WINDOW,
            "dry_run": DRY_RUN,
            "allow_platform_rebind": bool(self.cfg.get("allow_platform_rebind", False)),
        })

    def run_forever(self) -> None:
        interval = self.cfg["poll_interval_seconds"]
        logger.info("USB Guard 启动（interval=%ds, DRY_RUN=%s, 判据: online + state==configured + 介质层只读观测；"
                    "Edit 模式闸: %s）", interval, DRY_RUN, MODE_FILE)
        logger.info("配置: %s", json.dumps(self.cfg, ensure_ascii=False))
        while True:
            try:
                self.tick()
            except Exception as e:
                logger.error("守护循环异常: %s", e, exc_info=True)
            time.sleep(self.cfg["poll_interval_seconds"])


def main() -> int:
    cfg = _load_cfg()
    if not cfg["enabled"]:
        logger.warning("usb_guard 配置为 disabled，仍启动但只做只读监测（不动作）")
    guard = UsbGuard(cfg)
    try:
        guard.run_forever()
    except KeyboardInterrupt:
        logger.info("收到中断信号，退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())

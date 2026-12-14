"""
TeslaUSB A7Z - WiFi 服务模块
基于 NetworkManager (nmcli) 实现：
  - 当前连接查询 / WiFi 扫描 / 连接切换（含自动回档）
  - 连接列表 / 优先级管理 / 删除 / 重命名
  - AP 热点管理
"""

import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from ipaddress import ip_address, IPv4Address, IPv6Address
from typing import List, Optional, Tuple
from urllib.parse import urlparse

# ── 常量 ──
WIFI_INTERFACE = "wlan0"
WIFI_STATUS_FILE = "/tmp/teslausb_wifi_status.json"
AP_CONFIG_FILE = "/opt/radxa_data/teslausb/config/ap_config.json"
FORCE_MODE_FILE = "/tmp/teslausb_ap_force_mode"
AP_CONTROL_SCRIPT = "/opt/radxa_data/teslausb/ap_control.sh"

# AP 生命周期安全护栏（v0.3.1.31，防 8-28 同类事故）
AP_TRANSITION_FILE = "/var/run/teslausb-ap-transition"   # R6: AP 起停进行中标记（Web/timer 并发互斥）
AP_TRANSITION_TTL = 120                                   # transition 标记最长有效秒数（覆盖 NM restart 60s+轮询 30s 慢路径）
AP_START_TIME_FILE = "/var/run/teslausb-ap-start-time"    # R5: AP 启动时间戳（宽限期防震荡）；内容 JSON {ts, manual}
AP_GRACE_PERIOD_SEC = 900                                 # R5: fallback 自动开启 AP 的宽限期 15min（防震荡）
AP_MANUAL_GRACE_PERIOD_SEC = 180                          # v0.3.1.36: 手动开启 AP 的宽限期 3min（用户主动开，无震荡风险）
# v0.3.1.60（10-03 事故 R1）：fallback AP 的自愈「首探静默期」5min。
# 原设计把 fallback 15min 整段静默（_ap_grace_period_elapsed）同时用于
# ①full_check 全量扫描降频 ②_ap_self_heal 让出探测 —— 后者导致上游 WiFi 恢复了
# 也 15min 内零探测（用户体感「自动切到 AP 就不再切回、得手动关」）。
# 现将二者解耦：全量扫描仍 15min 降频（护住 v0.3.1.31 防子进程风暴目标），
# 让出探测改由本「首探静默期」+ 后续指数退避 + 切换冷却 + 客户端感知共同限流。
AP_FALLBACK_QUIET_SEC = 300                               # 自愈让出探测首探静默 5min（= AP_BACKOFF_INIT）
AP_BACKOFF_FILE = "/var/run/teslausb-ap-backoff"          # 自愈退避分钟数（持久化，timer 新进程可见）
AP_LAST_TRY_FILE = "/var/run/teslausb-ap-last-try"        # 自愈上次探测时间戳
AP_HAD_CLIENTS_FILE = "/var/run/teslausb-ap-had-clients"  # v0.3.1.36: 上次探测时是否有客户端（断开事件检测）
AP_BACKOFF_INIT = 5                                       # 退避起点 5min（S7：2min 过激进，减少 NM restart 断网窗口）
AP_BACKOFF_MAX = 30                                       # 退避上限 30min
DNSMASQ_AP_CONF = "/etc/dnsmasq.d/ap.conf"                # M46: AP 的 dnsmasq 配置（条件启动保护）
# ── v0.3.1.54: 检测链路活性 + AP 客户端断开快速让出 ──
# 9-8 事故：timer 显示 active 但 2h23m 零触发（PID1/journald 层静默死亡），
# v37 依赖 timer 的断开轮询永不执行 → AP 卡死只能断电。
# 对策：① 心跳文件让常驻进程可监控 timer 活性；② hostapd 事件驱动让出，脱离 timer。
WIFI_CHECK_HEARTBEAT_FILE = "/var/run/wifi_check_last_trigger"   # 每次检测运行写时间戳
AP_EVENT_CALLBACK = "/opt/radxa_data/teslausb/ap_client_event.sh"  # hostapd_cli -a 事件回调
AP_YIELD_PENDING_FILE = "/var/run/ap-yield-pending"    # DISCONNECTED → 15s 宽限让出标记
AP_YIELD_DELAY_SEC = 15                                # 断开后宽限秒数（防手机漫游抖动）
# ── v0.3.1.58: AP 带客户端持续开启提醒（9-22 事故 F4 落地）──
# 手机连着 AP 时 _ap_self_heal 主动让位（设计：不打断正在配置的设备），
# 但若用户配置完不主动关 AP，设备会一直停在热点模式、无上行网络。
# 对策：wifi_service 写「起始时间」标记 → 常驻 Web 进程的 SystemMonitor 读取并推提醒（不踢客户端）。
AP_CLIENT_STUCK_FILE = "/var/run/teslausb-ap-client-stuck"
# ── v0.3.1.59: 手动「关闭 AP」抑制（10-01 事故 R1）──
# 现象：AP 模式下点「关闭 AP」→ hostapd 确实被停掉，但 ≤2min 后被
# wifi-quick-check.timer → quick_check → full_check → _start_ap_fallback()
# 自动重开，用户观感为「关闭失效」。根因：stop_ap() 不带「手动关闭」语义，
# _start_ap_fallback() 唯一闸门是语义不符的持久 force-off 模式。
# 对策：stop_ap() 成功后写抑制标记（30min）→ 自动开 AP 的路径在抑制期内跳过；
# 用户手动开 AP / 显式改 AP 模式均清除标记。
# 注：只抑制「自动开 AP」，不抑制「连 WiFi」——用户关 AP 的目的正是回连 WiFi。
AP_MANUAL_OFF_FILE = "/var/run/teslausb-ap-manual-off"
AP_MANUAL_OFF_TTL_SEC = 1800                            # 抑制时长：30min（用户确认值）
# ── v0.3.1.59: web 层 wifi 动作持久日志（10-01 事故取证盲区）──
# 现状：stop_ap/start_ap/_ap_bring_down/switch_wifi 让出等模块级动作只经
# logging.getLogger("wifi_service") → Flask stderr → journald；而 journald 会出现
# 整段时间断层（09-29~10-01 实测），导致关键动作事后不可复原。
# 对策：补一个 SD 卡持久文件（与 kernel_log_capture 同思路），不再依赖 journald。
WIFI_SERVICE_LOG_FILE = "/var/log/teslausb-wifi.log"

# captive portal（v0.3.1.36）：AP 模式下 dnsmasq 提供 DNS（任意域名 → AP 网关）
# + iptables 将 80 端口重定向到 Web 5000，手机连 AP 开任意网页自动跳 A7Z 配置页。
# DNS 方案（8-30 实测优化）：**不触碰 systemd-resolved**（stop/start 有 D-Bus 竞态
# + Restart=always 触发 start-limit 限流），dnsmasq 用 8053 端口 + iptables
# 53→8053 REDIRECT（仅 wlan0 入站），与 resolved 的 127.0.0.53:53 完全隔离。
AP_WEB_PORT = 5000
AP_DNS_PORT = 8053                                        # dnsmasq DNS 端口（避开 53/5353）
# captive portal 规则集（list-of-lists，每条是完整 iptables 参数）：
AP_PORTAL_IPTABLES = [
    ["iptables", "-t", "nat", "-A", "PREROUTING", "-i", "wlan0", "-p", "tcp",
     "--dport", "80", "-j", "REDIRECT", "--to-ports", "5000"],
]
# DNS 转发规则：手机 → 42.1:53 → dnsmasq 8053（UDP + TCP）
AP_DNS_IPTABLES = [
    ["iptables", "-t", "nat", "-A", "PREROUTING", "-i", "wlan0", "-p", "udp",
     "--dport", "53", "-j", "REDIRECT", "--to-ports", str(AP_DNS_PORT)],
    ["iptables", "-t", "nat", "-A", "PREROUTING", "-i", "wlan0", "-p", "tcp",
     "--dport", "53", "-j", "REDIRECT", "--to-ports", str(AP_DNS_PORT)],
]

# ── v0.3.1.62: AP+STA 并发（AIC8800D80 支持 managed+AP 共存）──
# 旧路径（互斥切换）：wlan0 独占，AP 与 STA 二选一（上面 AP_PORTAL_IPTABLES/
#   AP_DNS_IPTABLES 均绑 wlan0）。
# 新路径（并发）：wlan0 恒为 STA，另建 ap0(__ap) 作紧急 AP；如下常量 + 独立
#   hostapd/dnsmasq 实例。默认关闭（config.AP_STA_CONCURRENT_DEFAULT=False）。
AP_VIF = "ap0"                                            # AP 虚拟接口名（phy0 第二 vif）
AP_VIF_RUN_DIR = "/tmp/a7z_ap"                            # 独立实例 conf/pid 目录
AP_VIF_HOSTAPD_CONF = "/tmp/a7z_ap/hostapd-ap0.conf"
AP_VIF_HOSTAPD_PID = "/tmp/a7z_ap/hostapd-ap0.pid"
AP_VIF_DNSMASQ_PID = "/tmp/a7z_ap/dnsmasq-ap0.pid"
AP_VIF_CTRL_DIR = "/var/run/hostapd-ap0"                  # hostapd ctrl_interface
AP_VIF_SETTLE_SEC = 1                                     # 建 vif 后等待秒数
AP_VIF_IFNAME_FILE = "/tmp/a7z_ap/ifname"                 # 实际 vif 名（供事件回调读取）


def _concurrent_default() -> bool:
    """并发开关的编译期默认值（来自 config.py，缺失时 False）。"""
    try:
        import config as _cfg
        return bool(getattr(_cfg, "AP_STA_CONCURRENT_DEFAULT", False))
    except Exception:
        return False


def _use_concurrent() -> bool:
    """是否走 AP+STA 并发路径（v0.3.1.62）。

    优先级：config/ap_config.json 的 "ap_sta_concurrent" > config.py 默认值。
    读取异常一律返回默认（fail-safe，绝不因配置错误误开新路径）。
    """
    try:
        cfg = get_ap_config()
        if "ap_sta_concurrent" in cfg:
            return bool(cfg["ap_sta_concurrent"])
    except Exception:
        pass
    return _concurrent_default()


# ─────────────────────────────────────────────
# WiFi 状态文件（切换结果持久化）
# ─────────────────────────────────────────────

def _save_wifi_status(status: dict):
    """保存 WiFi 切换结果到临时文件，供页面展示"""
    try:
        status["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(WIFI_STATUS_FILE, "w") as f:
            json.dump(status, f, ensure_ascii=False)
    except Exception:
        pass


def get_wifi_status() -> Optional[dict]:
    """读取上次 WiFi 切换的结果"""
    try:
        if os.path.exists(WIFI_STATUS_FILE):
            with open(WIFI_STATUS_FILE) as f:
                return json.load(f)
    except Exception:
        pass
    return None


def clear_wifi_status():
    """清除 WiFi 切换状态"""
    try:
        if os.path.exists(WIFI_STATUS_FILE):
            os.remove(WIFI_STATUS_FILE)
    except Exception:
        pass


# ─────────────────────────────────────────────
# 当前连接信息
# ─────────────────────────────────────────────

def get_current_wifi() -> dict:
    """获取当前已连接的 WiFi 信息（基于 nmcli）"""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[0] == "yes":
                    return {
                        "connected": True,
                        "ssid": parts[1] if len(parts) > 1 else "Unknown",
                        "signal": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None,
                    }
    except Exception:
        pass

    # Fallback: iw dev wlan0 link
    try:
        result = subprocess.run(
            ["iw", "dev", WIFI_INTERFACE, "link"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            if "Connected to" in result.stdout or "SSID:" in result.stdout:
                m = re.search(r"SSID:\s*(.+)", result.stdout)
                ssid = m.group(1).strip() if m else "Unknown"
                return {"connected": True, "ssid": ssid, "signal": None}
    except Exception:
        pass

    return {"connected": False, "ssid": None, "signal": None}


def _get_active_connection_name() -> Optional[str]:
    """获取当前激活的 WiFi 连接名称"""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,TYPE,STATE", "connection", "show", "--active"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split(":")
                if len(parts) >= 3 and "wireless" in parts[1].lower() and "activated" in parts[2].lower():
                    return parts[0]
    except Exception:
        pass
    return None


# ─────────────────────────────────────────────
# 扫描可用 WiFi
# ─────────────────────────────────────────────

def get_available_networks(rescan: bool = True) -> List[dict]:
    """扫描并返回周边 WiFi 列表"""
    try:
        if rescan:
            subprocess.run(
                ["sudo", "-n", "nmcli", "dev", "wifi", "rescan"],
                capture_output=True, timeout=10,
            )
            time.sleep(1)

        result = subprocess.run(
            ["sudo", "-n", "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "dev", "wifi", "list"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return []

        networks: List[dict] = []
        seen: set[str] = set()
        for line in result.stdout.splitlines():
            parts = line.split(":")
            if len(parts) < 2:
                continue
            ssid = parts[0].strip()
            signal_str = parts[1].strip() if len(parts) > 1 else "0"
            security = parts[2].strip() if len(parts) > 2 else ""
            if ssid and ssid not in seen:
                seen.add(ssid)
                networks.append({
                    "ssid": ssid,
                    "signal": int(signal_str) if signal_str.isdigit() else 0,
                    "secured": bool(security),
                })

        networks.sort(key=lambda x: x["signal"], reverse=True)
        return networks
    except Exception:
        return []


# ─────────────────────────────────────────────
# 连接管理
# ─────────────────────────────────────────────

def get_wifi_connections() -> List[dict]:
    """获取所有已配置的 WiFi 连接，按优先级降序排列"""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "NAME,TYPE,AUTOCONNECT,AUTOCONNECT-PRIORITY", "connection", "show"],
            capture_output=True, text=True, timeout=8,
        )
        if result.returncode != 0:
            return []

        connections: List[dict] = []
        for line in result.stdout.splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and "wireless" in parts[1].lower():
                name = parts[0].strip()
                autoconnect = parts[2].strip().lower() == "yes"
                try:
                    priority = int(parts[3].strip())
                except ValueError:
                    priority = 0
                ssid = _get_connection_ssid(name)
                # Check if this connection is currently active
                active_name = _get_active_connection_name()
                connections.append({
                    "name": name,
                    "ssid": ssid or name,
                    "priority": priority,
                    "autoconnect": autoconnect,
                    "active": (name == active_name),
                })

        # 按 SSID 去重：多个 profile 指向同一 SSID 时保留优先级最高的
        seen_ssids = {}
        unique = []
        for c in connections:
            ssid_key = c.get("ssid", "")
            if ssid_key in seen_ssids:
                # 保留优先级更高的
                existing = seen_ssids[ssid_key]
                if c["priority"] > existing["priority"]:
                    unique.remove(existing)
                    unique.append(c)
                    seen_ssids[ssid_key] = c
            else:
                seen_ssids[ssid_key] = c
                unique.append(c)
        connections = unique

        connections.sort(key=lambda x: x["priority"], reverse=True)
        return connections
    except Exception:
        return []


def _get_connection_ssid(con_name: str) -> str:
    """获取指定连接配置的 SSID"""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "802-11-wireless.ssid", "connection", "show", con_name],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if "802-11-wireless.ssid:" in line:
                    return line.split(":", 1)[1].strip()
    except Exception:
        pass
    return ""


def _activate_connection(con_name: str, timeout: int = 30) -> bool:
    """激活指定 NetworkManager 连接，返回是否成功"""
    try:
        result = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "up", con_name],
            capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode == 0:
            time.sleep(3)
            return get_current_wifi().get("connected", False)

        for _ in range(5):
            time.sleep(2)
            if get_current_wifi().get("connected", False):
                return True
        return False
    except Exception:
        return False


# ─────────────────────────────────────────────
# 切换 WiFi（核心：含自动回档）
# ─────────────────────────────────────────────

def _pick_best_bssid(ssid: str) -> Optional[str]:
    """
    扫描同名 SSID 的所有 BSSID，5GHz 优先选择。

    策略:
      1. 扫描 nmcli 获取所有同名 SSID 的 AP（含频段和信号）
      2. 分离 5GHz 和 2.4GHz
      3. 如果 5GHz 信号 >= 20%（-80dBm 以上），选 5GHz 中信号最强的
      4. 否则选信号最强的那个（不限频段）
      5. 只有一个 AP 时直接返回其 BSSID

    Returns:
        BSSID (MAC 地址) 或 None（无需指定 BSSID）
    """
    _5GHZ_MIN_SIGNAL = 20  # 5GHz 最低信号阈值

    try:
        r = subprocess.run(
            ["nmcli", "-t", "-f", "SSID,BSSID,FREQ,SIGNAL", "device", "wifi", "list"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return None

        ap_2g: list = []   # [(signal, bssid), ...]
        ap_5g: list = []   # [(signal, bssid), ...]
        # BSSID 格式: XX:XX:XX:XX:XX:XX
        _mac_re = re.compile(r'((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})')

        for line in r.stdout.splitlines():
            # 格式: SSID:BSSID:FREQ:SIGNAL（SSID 中冒号转义为 \:）
            # 从右向左解析: 最后两个数字是 SIGNAL 和 FREQ，再往前是 BSSID(MAC)
            line = line.strip()
            if not line:
                continue

            # 反向分割：取最后 3 段 BSSID:FREQ:SIGNAL
            parts = line.rsplit(":", 3)
            if len(parts) < 4:
                continue

            ap_ssid_raw = parts[0].replace("\\:", ":").strip()
            if ap_ssid_raw != ssid:
                continue

            try:
                freq = int(parts[2].strip())
                signal = int(parts[3].strip())
                bssid = parts[1].strip()
            except (ValueError, IndexError):
                continue

            # 验证 BSSID 格式
            if not _mac_re.fullmatch(bssid):
                continue

            if freq >= 5000:
                ap_5g.append((signal, bssid))
            else:
                ap_2g.append((signal, bssid))

        if not ap_5g and not ap_2g:
            return None  # 没扫到，正常连接

        # 只有一个频段 → 直接选信号最强的
        if ap_5g and not ap_2g:
            best = max(ap_5g, key=lambda x: x[0])
            return best[1]
        if ap_2g and not ap_5g:
            best = max(ap_2g, key=lambda x: x[0])
            return best[1]

        # 两个频段都有 → 5GHz 优先（需信号达标）
        best_5g = max(ap_5g, key=lambda x: x[0])
        best_2g = max(ap_2g, key=lambda x: x[0])

        if best_5g[0] >= _5GHZ_MIN_SIGNAL:
            return best_5g[1]

        # 5GHz 信号太差，用 2.4GHz
        return best_2g[1]

    except Exception:
        return None


def _ip_is_ap_subnet(addr: str) -> bool:
    """判断地址是否落在 AP 静态网段（由 AP_STATIC_IP 前3段推导）。

    用于排除「AP 已停但 wlan0 仍挂 AP 静态 IP」造成的假阳性 —— 该 IP 只说明 AP
    接口残留地址，不代表已获得 station 侧可用地址（交叉审查 R2）。
    """
    if not addr:
        return False
    ip = addr.split("/")[0].strip()
    parts = AP_STATIC_IP.split(".")
    if len(parts) != 4 or len(ip.split(".")) != 4:
        return False
    return ".".join(ip.split(".")[:3]) == ".".join(parts[:3])


def _wlan0_has_ip() -> bool:
    """探测 wlan0 是否已获得 IPv4 地址。

    探测手段全部失败时返回 **False**（"无 IP"），这是有意的安全方向：
    本返回值只被 `_restore_ap_after_failed_switch()` 使用，False 会把流程推向
    `start_ap()` 重开 AP。AP 是设备唯一的逃生通道 —— 误开 AP 只是中断当前会话
    （用户可重连 AP 处理），而"该开却没开"会让设备变成既无热点也无上行的离线砖。

    交叉审查 P2-1：此前只跑 `ip` 一条命令，一旦它抛异常（超时/二进制缺失）就会被
    外层 except 吞掉 → 兜底静默失效。故改为多手段探测，nmcli 兜底
    （本模块处处依赖 nmcli，可用性最高）。

    交叉审查 R2：两条探测分支**必须排除 AP 静态 IP（192.168.42.0/24）**——
    AP 让出后 wlan0 可能仍挂着 AP 静态地址 192.168.42.1，若只看 "inet " 是否存在
    会被误判为"已有可用 IP"，使 _restore_ap_after_failed_switch 跳过重开 AP → 设备失联。
    仅当存在**非 AP 子网**的 IPv4 地址才返回 True。
    """
    try:
        r = subprocess.run(
            ["ip", "-4", "addr", "show", "dev", WIFI_INTERFACE],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            # R2：逐行解析 `inet <addr>/<len>`，只认非 AP 子网地址
            for line in (r.stdout or "").splitlines():
                if "inet " in line:
                    toks = line.split()
                    for i, tok in enumerate(toks):
                        if tok == "inet" and i + 1 < len(toks):
                            addr = toks[i + 1]
                            if not _ip_is_ap_subnet(addr):
                                return True
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", WIFI_INTERFACE],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            # R2：形如 "IP4.ADDRESS[1]:192.168.1.5/24"；取 ":" 后、"/" 前地址，
            # 只认非 AP 子网地址
            for l in (r.stdout or "").splitlines():
                if "IP4.ADDRESS" in l and "/" in l:
                    addr = l.split(":", 1)[-1].split("/")[0].strip()
                    if addr and not _ip_is_ap_subnet(addr):
                        return True
    except Exception:
        pass
    return False


def _restore_ap_after_failed_switch() -> None:
    """M81 兜底：切换 WiFi 时主动关闭过 AP，但最终失败 → 重开 AP，避免设备彻底失联。

    「AP 已关 + 目标 WiFi 连不上」会让设备既无热点也无上行网络，只能断电恢复。
    这里按「手动开启 AP」语义重开（退避重置 + 3min 宽限期），用户可再次操作。

    安全前置：**仅当设备当前确实没有可用连接时才重开** —— 若已回连到其他 WiFi，
    再拉起 AP 会因单射频互斥把刚恢复的 station 连接掐断，反而制造新的断网。

    判据必须与 _ap_bring_down() 的成败口径一致（交叉审查 P1-1）：
    后者把「L2 已 connected 但 DHCP 未拿到 IP」判为**失败**（见 "AP 已停止但 wlan0 无 IP"），
    因此这里不能只看 `connected`，必须同时确认 wlan0 已获得 IPv4 地址；
    否则该失败分支下本兜底会被跳过，退化成「AP 已停 + 无 IP」的新失联路径。
    """
    try:
        cur = get_current_wifi()
        if cur.get("connected"):
            if _wlan0_has_ip():
                logging.getLogger(__name__).info(
                    "切换失败但已回连 '%s' 且拿到 IP，不重开 AP", cur.get("ssid"))
                return
            logging.getLogger(__name__).warning(
                "切换失败：wlan0 已关联 '%s' 但无 IP（DHCP 未完成）→ 仍重开 AP 兜底",
                cur.get("ssid"))
        r = start_ap()
        logging.getLogger(__name__).warning(
            "切换失败且已关闭 AP、当前无可用连接 → 兜底重开 AP: %s", (r or {}).get("message", ""))
    except Exception as e:
        logging.getLogger(__name__).error("兜底重开 AP 失败: %s", e)


def _ap_settle_after_down(max_wait: int = 30, interval: int = 3, target_ssid: str = "") -> None:
    """AP 让出后等待 wlan0 完成 AP→station 沉降（AIC8800 单射频需 10-30s）。

    对齐 _ap_self_heal 的轮询式等待（v0.3.1.39 修复，'AIC8800 从 AP 切回 station 后
    扫描需 10-30s'）。不加等待直接 _pick_best_bssid / 连接，新 SSID 常因扫描为空而报
    「找不到网络」（交叉审查 P1-2）。

    缺陷修复（交叉审查 R1）：原实现轮询里「只要 nmcli dev wifi list 非空即返回」，而
    list 常先吐切模式前的**旧缓存（非空）** → 函数几乎立即返回 → 沉降窗口形同虚设。
    改为「目标出现 或 达到最小沉降下限」二选一才返回：
        (a) 目标 ssid 已出现在当前列表中 → 立即返回（最强信号，说明扫描已刷新）；
        (b) 距进入函数已过的 wall-clock 时间达到最小沉降下限 min_settle=8s
            → 返回（目标始终扫不到时不必白等满 max_wait；连接本身还会再扫）。
    刻意**不**采用「列表与基线不同即提前返回」：rescan 常因邻频 SSID 抖动导致集合
    微变，会在射频尚未沉降时误判「已刷新」→ 重蹈 R1 的早返回覆辙。故以固定下限兜底，
    宁可多等数秒，也不给「新 SSID 首连失败」留窗口。

    交叉审查 P2-3：wall-clock 截止确保总耗时严格受 max_wait 约束，rescan/list 超时
    各自按剩余时间收敛。
    """
    min_settle = 8
    deadline = time.monotonic() + max_wait
    started = time.monotonic()

    def _list_ssids():
        """返回当前可见 SSID 列表；失败返回 None（与「空列表」区分）。"""
        try:
            r = subprocess.run(
                ["nmcli", "-t", "-f", "SSID", "dev", "wifi", "list"],
                capture_output=True, text=True,
                timeout=max(1, min(10, int(deadline - time.monotonic()))),
            )
            if r.returncode == 0:
                return [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
        except Exception:
            return None
        return None

    try:
        remain = deadline - time.monotonic()
        subprocess.run(["nmcli", "dev", "wifi", "rescan"],
                       capture_output=True, text=True,
                       timeout=max(1, min(15, int(remain))))
    except Exception:
        pass
    while True:
        remain = deadline - time.monotonic()
        if remain <= 0:
            return
        time.sleep(min(interval, remain))
        cur = _list_ssids()
        if cur is None:
            return
        if target_ssid and target_ssid in cur:
            return
        if time.monotonic() - started >= min_settle:
            return


def switch_wifi(ssid: str, password: str = "", prefer_5ghz: bool = True) -> dict:
    """切换到指定 WiFi，失败时自动回档到上一个连接
    
    Args:
        ssid: WiFi SSID
        password: WiFi 密码（开放网络留空）
        prefer_5ghz: True 时同一SSID有2.4G和5G则优选5GHz信号
    """
    if not ssid or len(ssid) > 32:
        raise ValueError("SSID 长度必须为 1-32 字符")
    if password and (len(password) < 8 or len(password) > 63):
        raise ValueError("密码长度必须为 8-63 字符（开放网络可留空）")

    # ── M81：AP 模式下手动切换必须先让出 AP ──
    # AP 运行时 _ap_bring_up() 已把 wlan0 置为 managed=no 并停掉 wpa_supplicant，
    # 此时 nmcli connection up 必然失败（现象：点已保存 WiFi 报错、必须手动「关闭 AP」才能连）。
    # 让出必须发生在 _pick_best_bssid / prev_* 捕获之前：
    #   ① AIC8800 单射频——AP 占用 wlan0 时主动扫描报 EBUSY(-16)；
    #   ② AP 关闭后 get_current_wifi() 才有有效结果，回档目标才合理。
    ap_was_up = False
    try:
        _hap = subprocess.run(
            ["systemctl", "is-active", "hostapd"],
            capture_output=True, text=True, timeout=5,
        )
        if _hap.stdout.strip() in ("active", "activating") and not _use_concurrent():
            if get_ap_force_mode() == "force-on":
                status = {"success": False, "action": "rejected", "ssid": ssid,
                          "message": "AP 处于「强制开启」模式，请先改为「自动」或手动关闭 AP 后再切换"}
                _save_wifi_status(status)
                return status
            ap_was_up = True
            _down_ok, _down_msg = _ap_bring_down()   # 与「关闭 AP」按钮同一条已验证路径
            if not _down_ok:
                _restore_ap_after_failed_switch()
                status = {"success": False, "action": "failed", "ssid": ssid,
                          "message": f"关闭 AP 失败（{_down_msg}），未执行切换"}
                _save_wifi_status(status)
                return status
            # P1-2：等 wlan0 完成 AP→station 沉降，否则随后的扫描/连接会误报「找不到网络」
            _ap_settle_after_down(target_ssid=ssid)
    except Exception as _ap_e:
        # AP 探测/让出异常不阻断切换（fail-open），但记录日志以免静默
        logging.getLogger(__name__).warning("AP 前置让出异常（忽略，继续切换）: %s", _ap_e)

    # 5GHz 优先: 扫描同名 SSID 的所有 BSSID，选最佳
    # 交叉审查 P2-2：以下三行位于「AP 已让出」之后、主 try 之前，一旦抛异常会直接冒泡，
    # 让设备停在「AP 已关 + 未切换」状态。当前三个被调函数各自有内部 try/except 兜底
    # （理论上不可达），但这是纯粹的隐患敞口，包一层保护成本极低。
    try:
        target_bssid = _pick_best_bssid(ssid) if prefer_5ghz else None
        prev_conn = get_current_wifi()
        prev_con_name = _get_active_connection_name()
        prev_ssid = prev_conn.get("ssid") if prev_conn.get("connected") else None
    except Exception as _cap_e:
        if ap_was_up:
            _restore_ap_after_failed_switch()
        raise RuntimeError(f"切换 WiFi 异常（准备阶段）：{_cap_e}")
    con_name = f"WiFi-{ssid}"

    try:
        # 查找已有连接中是否有相同 SSID 的 profile（避免重复创建）
        check = subprocess.run(
            ["nmcli", "-t", "-f", "NAME", "connection", "show"],
            capture_output=True, text=True, timeout=5,
        )
        existing_names = [n.strip() for n in check.stdout.splitlines()
                         if n.strip() and n.strip() not in ('lo', 'tailscale0')]
        # 查找已存在于此 SSID 的连接名（可能不带 "WiFi-" 前缀）
        for ename in existing_names:
            try:
                r_ssid = subprocess.run(
                    ["nmcli", "-t", "-f", "802-11-wireless.ssid", "connection", "show", ename],
                    capture_output=True, text=True, timeout=5,
                )
                raw_ssid = r_ssid.stdout.strip()
                if ':' in raw_ssid:
                    raw_ssid = raw_ssid.split(':', 1)[1]
                if raw_ssid == ssid:
                    con_name = ename
                    con_exists = True
                    break
            except Exception:
                continue
        else:
            con_exists = con_name in check.stdout.splitlines() if not any(
                n for n in existing_names
            ) else False

        if con_exists:
            if password:
                cmd = ["sudo", "-n", "nmcli", "connection", "modify", con_name,
                       "wifi.ssid", ssid, "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if r.returncode != 0:
                    raise RuntimeError(f"修改连接失败：{r.stderr.strip()}")
            # 未提供密码 = 使用已保存的凭据，不修改连接 profile
        else:
            if password:
                cmd = ["sudo", "-n", "nmcli", "device", "wifi", "connect", ssid,
                       "password", password, "name", con_name]
                if target_bssid:
                    cmd.insert(-2, "bssid")
                    cmd.insert(-2, target_bssid)
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if r.returncode != 0 and "No network with SSID" in (r.stderr or ""):
                    raise ValueError(f"找不到网络 '{ssid}'")
            else:
                # 开放网络：断开 NM → iw connect → NM 重新接管 DHCP
                subprocess.run(
                    ["sudo", "-n", "nmcli", "device", "disconnect", WIFI_INTERFACE],
                    capture_output=True, text=True, timeout=5,
                )
                time.sleep(1)
                iw_cmd = ["sudo", "-n", "/sbin/iw", "dev", WIFI_INTERFACE, "connect", ssid]
                if target_bssid:
                    iw_cmd.extend([target_bssid])
                subprocess.run(iw_cmd, capture_output=True, text=True, timeout=15)

        # 激活连接:
        # - 有密码或已有保存的连接: 使用 nmcli connection up
        # - 无密码且无保存的连接: 已通过 iw 连接（开放网络），跳过
        if password or con_exists:
            activate = subprocess.run(
                ["sudo", "-n", "nmcli", "connection", "up", con_name],
                capture_output=True, text=True, timeout=30,
            )
        else:
            activate = None

        time.sleep(3)
        curr = get_current_wifi()

        if curr.get("connected") and curr.get("ssid") == ssid:
            status = {"success": True, "message": f"已成功连接到 '{ssid}'",
                      "ssid": ssid, "prev_ssid": prev_ssid, "action": "connected"}
            _save_wifi_status(status)
            return status

        for _ in range(5):
            time.sleep(2)
            curr = get_current_wifi()
            curr_ssid = curr.get("ssid") if curr.get("connected") else None

            if curr.get("connected") and curr_ssid == ssid:
                status = {"success": True, "message": f"已成功连接到 '{ssid}'",
                          "ssid": ssid, "prev_ssid": prev_ssid, "action": "connected"}
                _save_wifi_status(status)
                return status

            if curr.get("connected") and prev_ssid and curr_ssid == prev_ssid:
                err = (activate.stderr.strip() if activate and activate.returncode != 0 else "连接验证失败")
                if ap_was_up:
                    _restore_ap_after_failed_switch()
                status = {"success": False,
                          "message": f"连接 '{ssid}' 失败，已自动回档到 '{prev_ssid}'",
                          "ssid": ssid, "prev_ssid": prev_ssid, "action": "reverted", "error": err}
                _save_wifi_status(status)
                return status

        reverted = False
        if prev_con_name and prev_ssid:
            reverted = _activate_connection(prev_con_name)

        err = (activate.stderr.strip() if activate and activate.returncode != 0 else "连接验证失败")
        if reverted:
            status = {"success": False,
                      "message": f"连接 '{ssid}' 失败，已回档到 '{prev_ssid}'",
                      "ssid": ssid, "prev_ssid": prev_ssid, "action": "reverted", "error": err}
        else:
            status = {"success": False,
                      "message": f"连接 '{ssid}' 失败，且回档失败，请手动检查网络",
                      "ssid": ssid, "prev_ssid": prev_ssid, "action": "failed", "error": err}
        if ap_was_up:
            _restore_ap_after_failed_switch()
        _save_wifi_status(status)
        return status

    except ValueError:
        # M81：AP 已让出后仍可能抛 ValueError（如 '找不到网络 xxx'，见上方
        # nmcli device wifi connect 的 No network with SSID 分支）→ 同样兜底重开，
        # 否则「AP 已停 + 目标网络没连上」会把设备彻底变成离线砖。
        if ap_was_up:
            _restore_ap_after_failed_switch()
        raise
    except Exception as e:
        # 已关闭 AP 时异常退出 → 同样兜底重开，避免设备失联
        if ap_was_up:
            _restore_ap_after_failed_switch()
        raise RuntimeError(f"切换 WiFi 异常：{e}")


# ─────────────────────────────────────────────
# 删除 / 优先级 / 重命名 / 自动连接
# ─────────────────────────────────────────────

def delete_wifi_connection(con_name: str) -> dict:
    """删除指定 WiFi 连接配置"""
    if not con_name:
        return {"success": False, "message": "连接名不能为空"}
    try:
        r = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "delete", con_name],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0:
            return {"success": True, "message": f"已删除连接 '{con_name}'"}
        return {"success": False, "message": f"删除失败：{r.stderr.strip()}"}
    except Exception as e:
        return {"success": False, "message": f"删除失败：{e}"}


def update_wifi_priority(con_name: str, priority: int) -> dict:
    """修改连接的自动连接优先级"""
    if not con_name:
        return {"success": False, "message": "连接名不能为空"}
    if not (0 <= priority <= 800):
        return {"success": False, "message": "优先级必须在 0-800 之间"}
    try:
        r = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "modify", con_name,
             "connection.autoconnect-priority", str(priority)],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0:
            return {"success": True, "message": f"'{con_name}' 优先级已更新为 {priority}"}
        return {"success": False, "message": f"修改失败：{r.stderr.strip()}"}
    except Exception as e:
        return {"success": False, "message": f"修改失败：{e}"}


def update_connection_autoconnect(con_name: str, autoconnect: bool) -> dict:
    """修改连接的自动连接开关"""
    if not con_name:
        return {"success": False, "message": "连接名不能为空"}
    try:
        value = "yes" if autoconnect else "no"
        r = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "modify", con_name,
             "connection.autoconnect", value],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0:
            status = "开启" if autoconnect else "关闭"
            return {"success": True, "message": f"'{con_name}' 自动连接已{status}", "autoconnect": autoconnect}
        return {"success": False, "message": f"修改失败：{r.stderr.strip()}"}
    except Exception as e:
        return {"success": False, "message": f"修改失败：{e}"}


def update_connection_name(old_name: str, new_name: str) -> dict:
    """修改连接名称"""
    if not old_name:
        return {"success": False, "message": "原连接名不能为空"}
    if not new_name:
        return {"success": False, "message": "新连接名不能为空"}
    if old_name == new_name:
        return {"success": True, "message": "连接名未变更"}
    try:
        r = subprocess.run(
            ["sudo", "-n", "nmcli", "connection", "modify", old_name,
             "connection.id", new_name],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0:
            return {"success": True, "message": f"连接名已更新为 '{new_name}'"}
        return {"success": False, "message": f"修改失败：{r.stderr.strip()}"}
    except Exception as e:
        return {"success": False, "message": f"修改失败：{e}"}


# ─────────────────────────────────────────────
# WiFi 连接详情
# ─────────────────────────────────────────────

def get_connection_details() -> dict:
    """获取当前 WiFi 连接的详细信息：MAC、IP、网关、DNS、信道等"""
    details = {
        "mac": None, "ip": None, "gateway": None, "dns": [],
        "channel": None, "frequency": None, "mode": None, "rate": None,
    }
    try:
        # IP 地址和 MAC
        result = subprocess.run(
            ["ip", "addr", "show", WIFI_INTERFACE],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            mac_match = re.search(r"link/ether\s+([0-9a-f:]{17})", result.stdout, re.I)
            if mac_match:
                details["mac"] = mac_match.group(1).upper()
            ip_match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", result.stdout)
            if ip_match:
                details["ip"] = ip_match.group(1)

        # 网关
        result = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            gw_match = re.search(r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)", result.stdout)
            if gw_match:
                details["gateway"] = gw_match.group(1)

        # DNS
        if os.path.exists("/etc/resolv.conf"):
            with open("/etc/resolv.conf", "r") as f:
                for line in f:
                    match = re.search(r"nameserver\s+(\d+\.\d+\.\d+\.\d+)", line)
                    if match:
                        details["dns"].append(match.group(1))

        # 信道、频率、速率（优先 iw，fallback nmcli）
        result = subprocess.run(
            ["iw", "dev", WIFI_INTERFACE, "link"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            ch_match = re.search(r"channel\s+(\d+)", result.stdout)
            if ch_match:
                details["channel"] = int(ch_match.group(1))
            freq_match = re.search(r"freq:\s+(\d+)", result.stdout)
            if freq_match:
                details["frequency"] = int(freq_match.group(1))
            rate_match = re.search(r"rx\s+rate:\s+([\d.]+\s+\w+)", result.stdout)
            if rate_match:
                details["rate"] = rate_match.group(1)

        # Fallback: nmcli dev wifi (iw not installed on some boards)
        if not details["channel"] or not details["rate"]:
            result = subprocess.run(
                ["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,CHAN,RATE", "dev", "wifi"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    parts = line.split(":")
                    if len(parts) >= 5 and parts[0] == "*":
                        try:
                            if not details["channel"]:
                                details["channel"] = int(parts[3]) if parts[3].isdigit() else None
                            if not details["rate"]:
                                details["rate"] = parts[4].strip()
                            # Guess frequency from channel
                            if not details["frequency"] and parts[3].isdigit():
                                ch = int(parts[3])
                                if 1 <= ch <= 14:
                                    details["frequency"] = 2412 + (ch - 1) * 5
                                elif 36 <= ch <= 165:
                                    details["frequency"] = 5180 + (ch - 36) * 5
                        except (ValueError, IndexError):
                            pass
                        break

    except Exception:
        pass

    return details


# ─────────────────────────────────────────────
# AP 模式管理
# ─────────────────────────────────────────────

def _ensure_ap_config_exists():
    """确保 AP 配置文件存在"""
    try:
        os.makedirs(os.path.dirname(AP_CONFIG_FILE), exist_ok=True)
        if not os.path.exists(AP_CONFIG_FILE):
            default_config = {
                "ssid": "TeslaUSB-Setup",
                "passphrase": "teslausb123",
                "enabled": True
            }
            with open(AP_CONFIG_FILE, "w") as f:
                json.dump(default_config, f, indent=2)
    except Exception:
        pass


def get_ap_config() -> dict:
    """获取 AP 配置"""
    _ensure_ap_config_exists()
    try:
        with open(AP_CONFIG_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {"ssid": "TeslaUSB-Setup", "passphrase": "teslausb123", "enabled": True}


def set_ap_config(ssid: str, passphrase: str, ap_sta_concurrent: Optional[bool] = None) -> dict:
    """设置 AP 配置

    v0.3.1.62（M4）：新增 `ap_sta_concurrent`（None=不改动）。控制 AP 与 STA
    是否并发（wlan0 恒作 STA、另建 ap0 作 AP）。切换该开关后，进行中的 AP
    需重启才完全生效（下次开启 AP 时按新值）。
    """
    if not ssid or len(ssid) < 1 or len(ssid) > 32:
        return {"success": False, "message": "SSID 必须为 1-32 字符"}
    if passphrase and (len(passphrase) < 8 or len(passphrase) > 63):
        return {"success": False, "message": "密码必须为 8-63 字符"}
    try:
        _ensure_ap_config_exists()
        config = get_ap_config()
        config["ssid"] = ssid
        if ap_sta_concurrent is not None:
            config["ap_sta_concurrent"] = bool(ap_sta_concurrent)
        # B2：密码留空 = 保持当前密码不变（前端"留空不修改"承诺），
        # 不得覆盖为空（空密码会在 bring_up 时回退默认 teslausb123，且 UI 警告失效）
        if passphrase:
            config["passphrase"] = passphrase
        with open(AP_CONFIG_FILE, "w") as f:
            json.dump(config, f, indent=2)
        return {"success": True, "message": "AP 配置已更新"}
    except Exception as e:
        return {"success": False, "message": f"保存配置失败: {e}"}


def _ap_is_running() -> bool:
    """hostapd 是否在运行（active/activating；并发路径 = 独立实例存活）。

    stop_ap() 专用：与 _ap_bring_down() 的「wlan0 是否恢复联网」口径**分离**——
    「关掉了但当下没 WiFi 可连」属正常，不应报失败（10-01 事故 R3）。
    查询失败保守返回 True（宁可不报「已关闭」，也不误报成功）。
    """
    try:
        if _use_concurrent():
            # v0.3.1.62：并发路径用独立 hostapd 实例（非 systemd hostapd.service）
            return _ap_vif_hostapd_running()
        r = subprocess.run(
            ["systemctl", "is-active", "hostapd"],
            capture_output=True, text=True, timeout=5,
        )
        return r.stdout.strip() in ("active", "activating")
    except Exception:
        return True


def get_ap_status() -> dict:
    """获取 AP 状态（hostapd 是否运行 + 手动关闭抑制剩余时间）"""
    try:
        ap_active = _ap_is_running()
        remain = _ap_manual_off_remaining()
        return {
            "available": True,
            "ap_active": ap_active,
            "active": ap_active,
            "concurrent": _use_concurrent(),
            "manual_off_active": remain > 0,
            "manual_off_remaining": remain,
            "manual_off_ttl": _ap_manual_off_ttl(),
            "message": "AP 已开启" if ap_active else "AP 已关闭"
        }
    except Exception:
        return {"available": False, "ap_active": False, "active": False,
                "concurrent": False,
                "manual_off_active": False, "manual_off_remaining": 0,
                "manual_off_ttl": AP_MANUAL_OFF_TTL_SEC, "message": "检查失败"}


def get_ap_force_mode() -> str:
    """获取当前 AP 强制模式"""
    try:
        if os.path.exists(FORCE_MODE_FILE):
            with open(FORCE_MODE_FILE, "r") as f:
                return f.read().strip()
    except Exception:
        pass
    return "auto"


def set_ap_force_mode(mode: str) -> dict:
    """设置 AP 强制模式: force-on / force-off / auto"""
    if mode not in ("force-on", "force-off", "auto"):
        return {"success": False, "message": "无效的模式"}
    try:
        if mode == "auto":
            if os.path.exists(FORCE_MODE_FILE):
                os.remove(FORCE_MODE_FILE)
        else:
            with open(FORCE_MODE_FILE, "w") as f:
                f.write(mode)
        _clear_ap_manual_off()   # v0.3.1.59：显式改 AP 模式 = 用户接管，取消「关闭」抑制
        return {"success": True, "message": f"AP 模式已设置为: {mode}"}
    except Exception as e:
        return {"success": False, "message": f"设置 AP 模式失败: {e}"}


# AP 静态 IP 与子网（与 ap_control.sh 保持一致）
AP_STATIC_IP = "192.168.42.1"


def _write_hostapd_conf(ifname: str = None, channel: int = None, conf_path: str = None) -> bool:
    """按当前 AP 配置重写 hostapd 配置，返回是否成功。

    始终重写（而非仅在文件缺失时生成），避免旧配置残留旧 SSID/密码，
    导致用户改过的 AP 名称不生效。

    v0.3.1.62：加 `ifname`/`channel`/`conf_path` 以支持 AP+STA 并发路径
    （AP 绑 ap0、信道跟随 STA、写入独立配置）。**不传参时行为与旧版完全一致**
    （interface=wlan0 / channel=6 / /etc/hostapd/hostapd.conf），确保 legacy 零回归。
    """
    config = get_ap_config()
    ssid = config.get("ssid", "TeslaUSB-Setup")
    passphrase = config.get("passphrase", "teslausb123")
    # hostapd 要求 WPA 密码 8-63 字符，过短会导致 hostapd 启动失败 → AP 无法广播
    if not passphrase or len(passphrase) < 8:
        passphrase = "teslausb123"

    iface = ifname or WIFI_INTERFACE
    chan = channel or 6
    hw_mode = "a" if chan > 14 else "g"          # >14 → 5G(802.11a)
    ctrl = AP_VIF_CTRL_DIR if iface != WIFI_INTERFACE else "/var/run/hostapd"

    conf = f"""interface={iface}
driver=nl80211
ctrl_interface={ctrl}
ssid={ssid}
hw_mode={hw_mode}
channel={chan}
wmm_enabled=0
macaddr_acl=0
auth_algs=1
ignore_broadcast_ssid=0
wpa=2
wpa_passphrase={passphrase}
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
"""
    target = conf_path or "/etc/hostapd/hostapd.conf"
    try:
        if target.startswith("/etc/"):
            # legacy：写临时文件 → sudo cp 到 /etc/hostapd/
            with open("/tmp/hostapd.conf.tmp", "w") as f:
                f.write(conf)
            subprocess.run(
                ["sudo", "-n", "mkdir", "-p", os.path.dirname(target)],
                capture_output=True, timeout=10,
            )
            r = subprocess.run(
                ["sudo", "-n", "cp", "/tmp/hostapd.conf.tmp", target],
                capture_output=True, timeout=10,
            )
            try:
                os.unlink("/tmp/hostapd.conf.tmp")
            except Exception:
                pass
            return r.returncode == 0
        # 并发：目标为 radxa 可写目录（/tmp/a7z_ap/），直接写
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w") as f:
            f.write(conf)
        return True
    except Exception:
        return False


# ── AP 生命周期安全护栏辅助（v0.3.1.31） ──

def _set_ap_transition():
    """标记 AP 起/停进行中（R6：Web 手动操作与 timer quick_check 的并发互斥）。

    quick_check 的 only_cleanup 自愈见到此标记（60s 内）即跳过，
    避免在 Web bring_up 的配置阶段（hostapd 仍 inactive）抢回 wlan0。
    """
    try:
        with open(AP_TRANSITION_FILE, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


def _clear_ap_transition():
    try:
        if os.path.exists(AP_TRANSITION_FILE):
            os.remove(AP_TRANSITION_FILE)
    except Exception:
        pass


def _ap_transition_active() -> bool:
    """AP 起/停是否正在进行（60s 内有效，防陈旧标记长期阻塞自愈）"""
    try:
        if os.path.exists(AP_TRANSITION_FILE):
            ts = int(open(AP_TRANSITION_FILE).read().strip())
            return (time.time() - ts) < AP_TRANSITION_TTL
    except Exception:
        pass
    return False


def _record_ap_start_time(manual: bool = False):
    """记录 AP 启动时间戳（R5：宽限期防 fallback 震荡；v0.3.1.36：区分手动/自动）。"""
    try:
        with open(AP_START_TIME_FILE, "w") as f:
            json.dump({"ts": int(time.time()), "manual": bool(manual)}, f)
    except Exception:
        pass


def _ap_grace_period_elapsed() -> bool:
    """AP 启动是否已过宽限期。手动开启 3min / fallback 15min。无记录时视为已过。"""
    try:
        if os.path.exists(AP_START_TIME_FILE):
            with open(AP_START_TIME_FILE) as f:
                data = json.load(f)
            ts = int(data.get("ts", 0))
            manual = bool(data.get("manual", False))
            grace = AP_MANUAL_GRACE_PERIOD_SEC if manual else AP_GRACE_PERIOD_SEC
            return (time.time() - ts) >= grace
    except Exception:
        pass
    return True


def _ap_started_manually() -> bool:
    """本轮 AP 是否由**用户手动**开启（读启动时间标记的 manual 字段）。

    并发路径下 STA 恒在线——若不加区分，用户手动开的 AP 会被自愈"一开就关"。
    手动开 = 用户明确意图，自愈不应自动关闭它（交回用户控制）。
    """
    try:
        if os.path.exists(AP_START_TIME_FILE):
            with open(AP_START_TIME_FILE) as f:
                return bool(json.load(f).get("manual", False))
    except Exception:
        pass
    return False


def _ap_quiet_period_elapsed() -> bool:
    """v0.3.1.60（10-03 R1）：自愈「让出探测」的首探静默期是否已过。

    与 _ap_grace_period_elapsed 的区别（二者已解耦）：
      - _ap_grace_period_elapsed：服务 full_check 全量扫描降频，fallback **15min**
        （护住 v0.3.1.31 防子进程风暴目标，保持不变）；
      - 本函数：只服务 _ap_self_heal 的让出探测，把原「15min 整段静默」缩为
        fallback **5min** / 手动 **3min**，之后交由 指数退避 + 切换冷却 + 客户端感知
        继续限流（见 _ap_self_heal 常规路径）。

    无记录 / 文件损坏时视为已过（fail-open，绝不把设备钉在 AP 模式）。
    """
    try:
        if os.path.exists(AP_START_TIME_FILE):
            with open(AP_START_TIME_FILE) as f:
                data = json.load(f)
            ts = int(data.get("ts", 0))
            manual = bool(data.get("manual", False))
            quiet = AP_MANUAL_GRACE_PERIOD_SEC if manual else AP_FALLBACK_QUIET_SEC
            return (time.time() - ts) >= quiet
    except Exception:
        pass
    return True


def _read_had_clients() -> bool:
    """读取上次探测时的客户端状态（v0.3.1.36 断开事件检测）"""
    try:
        if os.path.exists(AP_HAD_CLIENTS_FILE):
            return open(AP_HAD_CLIENTS_FILE).read().strip() == "1"
    except Exception:
        pass
    return False


def _write_had_clients(has: bool):
    try:
        with open(AP_HAD_CLIENTS_FILE, "w") as f:
            f.write("1" if has else "0")
    except Exception:
        pass


def _note_ap_client_stuck():
    """v0.3.1.58(F4)：记录「AP 开启且有客户端连接」的起始时间。

    只在首次观测时写入（后续观测保持不变，形成"持续时长"语义）；
    由常驻 Web 进程的 SystemMonitor 读取该文件决定是否推送提醒。
    """
    try:
        if not os.path.exists(AP_CLIENT_STUCK_FILE):
            with open(AP_CLIENT_STUCK_FILE, "w") as f:
                json.dump({"since": int(time.time())}, f)
    except Exception:
        pass


def _clear_ap_client_stuck():
    """v0.3.1.58(F4)：清除「AP 带客户端持续开启」计时标记。

    调用点：客户端已断开（含断开事件）/ AP 关闭 / AP 重新拉起 —— 均代表本轮结束。
    """
    try:
        if os.path.exists(AP_CLIENT_STUCK_FILE):
            os.remove(AP_CLIENT_STUCK_FILE)
    except Exception:
        pass


# ── v0.3.1.59: 手动「关闭 AP」抑制标记（10-01 事故 R1）──

def _ap_manual_off_ttl() -> int:
    """手动关闭抑制时长（秒）。固定 30min（用户确认值，v0.3.1.59）。"""
    return AP_MANUAL_OFF_TTL_SEC


def _write_json_atomic(path: str, obj: dict) -> None:
    """原子写 JSON（临时文件 + os.replace），避免并发读者读到半截文件（P2-1）。

    临时名带 pid（P2-3）：wifi_service.py --quick 每 2min 起独立进程，
    与常驻 Flask 进程可能并发写同一标记 → 共用 `.tmp` 会互相踩。
    """
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _note_ap_manual_off(reason: str = "") -> None:
    """v0.3.1.59：记录「用户手动关闭 AP」抑制标记（ts + ttl）。

    stop_ap() 成功关闭后调用 → _start_ap_fallback() 在抑制期内跳过自动重开，
    避免手动关闭后 ≤2min 被 timer 自动开回（10-01 事故 R1）。
    每次手动关闭都重写：刷新 ttl、并重置提醒节流基准（notified_at 由消费者写入）。
    """
    try:
        _write_json_atomic(AP_MANUAL_OFF_FILE,
                           {"ts": int(time.time()), "ttl": _ap_manual_off_ttl(),
                            "reason": reason})
    except Exception:
        pass


def _clear_ap_manual_off() -> None:
    """v0.3.1.59：清除手动关闭抑制标记。

    调用点（均为「用户或系统显式接管 AP」）：
      - 用户手动开 AP（start_ap）
      - 用户显式改 AP 模式（set_ap_force_mode：auto / force-on / force-off）
    注：抑制标记本身**不**由系统兜底重开 AP 清除 —— 抑制期内
    ``_start_ap_fallback()`` 直接跳过自动开 AP（见其内注释），这是既定设计
    （用户关 AP 后 30min 内不被自动重开）。超时后标记自然失效，兜底恢复。
    """
    try:
        if os.path.exists(AP_MANUAL_OFF_FILE):
            os.remove(AP_MANUAL_OFF_FILE)
    except Exception:
        pass


def _ap_manual_off_remaining() -> int:
    """手动关闭抑制剩余秒数；无标记 / 已过期 / 文件损坏 一律返回 0。

    返回 0 = 不抑制（fail-open）：标记损坏绝不能把设备永久钉死在「不开 AP」状态。
    """
    try:
        with open(AP_MANUAL_OFF_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        ts = int(d.get("ts", 0))
        ttl = int(d.get("ttl", 0)) or AP_MANUAL_OFF_TTL_SEC
        left = ts + ttl - int(time.time())
        return left if left > 0 else 0
    except Exception:
        return 0


def _attach_persistent_handler(lg: logging.Logger) -> None:
    """给指定 logger 幂等挂 SD 卡持久 handler（D2）。

    v0.3.1.59.1（P2-2）：用 **plain FileHandler（append）+ 外部每日轮转**，
    而不是 in-process RotatingFileHandler。原因：`wifi-quick-check.service` 是
    oneshot，每 2 分钟起一个**新进程**跑 `wifi_service.py --quick` → 每个进程各持
    一份轮转逻辑，与常驻 Flask 进程并发轮转会互相截断。项目既有约定是
    `utils/log_rotator.py`（teslausb-logrotate.timer 每日、copytruncate 语义）统一
    处理 `/var/log/*.log`；本文件已登记进其 LOG_FILES。append 模式（O_APPEND）
    对 copytruncate 天然安全。

    幂等判据：已存在指向 WIFI_SERVICE_LOG_FILE 的 FileHandler 则跳过。
    不用 logger 私有属性做标记，因为 ``WifiSmartSwitch._setup_logging()``
    会 ``self.log.handlers.clear()`` —— 标记还在、handler 已被清，会误判为"已挂"。
    """
    try:
        want = os.path.abspath(WIFI_SERVICE_LOG_FILE)
        for h in lg.handlers:
            if isinstance(h, logging.FileHandler) and \
                    os.path.abspath(getattr(h, "baseFilename", "")) == want:
                return
        fh = logging.FileHandler(WIFI_SERVICE_LOG_FILE, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
        lg.addHandler(fh)
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)
    except Exception:
        pass


def _ensure_wifi_file_logging() -> None:
    """v0.3.1.59（D2）：给 web 层 wifi 相关 logger 挂 SD 卡持久文件 handler。

    背景（10-01 事故取证盲区）：AP 控制动作（stop_ap / start_ap / _ap_bring_down /
    switch_wifi 让出）只经 journald；而 journald 实测会出现整段时间断层，
    导致「谁在什么时候关/开了 AP」事后不可复原。此处补一个不依赖 journald 的
    持久文件（与 kernel_log_capture 同思路，落 /var/log/teslausb-wifi.log）。

    v0.3.1.59.1（P1-2）：覆盖 **两个** logger —— 模块级动作走 "wifi_service"
    （``logging.getLogger(__name__)``），而自动检测/让出/fallback 全走
    ``WifiSmartSwitch`` 实例的 ``self.log``（同名 "WifiSmartSwitch"）。
    只挂前者会漏掉"自动开 AP"这条最关键的时间线，取证只达一半。

    /var/log 不可写时静默跳过（不影响主流程）。
    有界：由 `utils/log_rotator.py`（每日 timer）统一轮转（10MB 强制 + 保留 7 份）。
    """
    _attach_persistent_handler(logging.getLogger("wifi_service"))
    _attach_persistent_handler(logging.getLogger("WifiSmartSwitch"))


def _ap_add_portal_iptables():
    """添加 captive portal 规则：80→5000（Web 跳转）+ 53→8053（DNS 转发）。幂等。"""
    try:
        for rule in AP_PORTAL_IPTABLES + AP_DNS_IPTABLES:
            # 先删再加（幂等）：[:3] 保留 -t nat，[4:] 跳过 -A
            subprocess.run(rule[:3] + ["-D"] + rule[4:],
                           capture_output=True, text=True, timeout=10)
        for rule in AP_PORTAL_IPTABLES + AP_DNS_IPTABLES:
            subprocess.run(rule, capture_output=True, text=True, timeout=10)
    except Exception:
        pass


def _ap_del_portal_iptables():
    """删除 captive portal 规则（AP 关闭/回滚时调用）"""
    try:
        for rule in AP_PORTAL_IPTABLES + AP_DNS_IPTABLES:
            subprocess.run(rule[:3] + ["-D"] + rule[4:],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        pass


# ── v0.3.1.62: AP+STA 并发辅助函数 ──

def _ap_vif_actual_name() -> str:
    """返回 phy 上除 wlan0 / p2p 外的命名接口（并发 AP vif 的实际名）。

    udev 会把新建的 ap0 改名为 wlx<mac>，故必须以 iw dev 实际名引用。
    """
    try:
        r = subprocess.run(["/sbin/iw", "dev"], capture_output=True, text=True, timeout=5)
        names = []
        for line in r.stdout.splitlines():
            s = line.strip()
            if s.startswith("Interface "):
                names.append(s.split(None, 1)[1].strip())
        for n in names:
            if n != WIFI_INTERFACE:
                return n
    except Exception:
        pass
    return ""


def _ap_vif_add() -> Tuple[bool, str]:
    """并发路径：新建 AP vif。返回 (ok, 实际接口名 或 错误信息)。

    时序（10-04 真机实测，顺序不可颠倒）：
      1) iw dev wlan0 interface add ap0 type __ap  → phy 支持第二 vif，wlan0 不受扰
      2) 立刻 nmcli device set <实际名> managed no → 否则 NM 抢管并把 vif 打回 managed
      3) iw dev <实际名> set type __ap            → 强制 AP 类型
    """
    _ap_vif_del()  # 幂等：先清可能残留的旧 vif
    r = subprocess.run(
        ["sudo", "-n", "/sbin/iw", "dev", WIFI_INTERFACE,
         "interface", "add", AP_VIF, "type", "__ap"],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0:
        return False, f"创建 {AP_VIF} 失败: {(r.stderr or r.stdout).strip()[:160]}"
    time.sleep(AP_VIF_SETTLE_SEC)
    name = _ap_vif_actual_name()
    if not name:
        return False, f"创建 {AP_VIF} 后未找到新接口"
    subprocess.run(["sudo", "-n", "nmcli", "device", "set", name, "managed", "no"],
                   capture_output=True, text=True, timeout=10)
    subprocess.run(["sudo", "-n", "/sbin/iw", "dev", name, "set", "type", "__ap"],
                   capture_output=True, text=True, timeout=10)
    time.sleep(1)
    return True, name


def _ap_vif_del() -> None:
    """幂等删除 AP vif（无则 no-op）。"""
    name = _ap_vif_actual_name()
    if not name:
        return
    subprocess.run(["sudo", "-n", "ip", "link", "set", name, "down"],
                   capture_output=True, timeout=10)
    subprocess.run(["sudo", "-n", "/sbin/iw", "dev", name, "del"],
                   capture_output=True, timeout=10)


def _freq_to_channel(freq: int) -> Optional[int]:
    """频率→信道号（2.4G/5G/6G）。未知返回 None。"""
    if freq == 2484:
        return 14
    if 2412 <= freq <= 2472:
        return (freq - 2407) // 5
    if 5180 <= freq <= 5825:
        return (freq - 5000) // 5
    if 5955 <= freq <= 7115:
        return (freq - 5950) // 5
    return None


def _sta_link_freq() -> Optional[int]:
    """STA(wlan0) 已关联的频率(MHz)；未关联返回 None（区别于 _sta_current_channel 的回退 6）。"""
    try:
        r = subprocess.run(["/sbin/iw", "dev", WIFI_INTERFACE, "link"],
                           capture_output=True, text=True, timeout=5)
        m = re.search(r"freq:\s*(\d+)", r.stdout)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _sta_current_channel() -> int:
    """STA(wlan0) 当前信道（并发 AP 必须同信道）。取不到回退 6。"""
    f = _sta_link_freq()
    if f:
        ch = _freq_to_channel(f)
        if ch:
            return ch
    return 6


def _channel_to_freq(ch: int) -> int:
    """信道号→频率(MHz)。2.4G(1-14) 与 5G(36+) 覆盖，未知回退 2412。"""
    if ch == 14:
        return 2484
    if 1 <= ch <= 13:
        return 2407 + ch * 5
    if 36 <= ch <= 177:
        return 5000 + ch * 5
    return 2412


def _ap_vif_current_channel(ifname: str) -> Optional[int]:
    """AP vif 当前信道（iw dev <if> info → channel/ch<N>）。取不到返回 None。"""
    try:
        r = subprocess.run(["/sbin/iw", "dev", ifname, "info"],
                           capture_output=True, text=True, timeout=5)
        # 形如 "channel 1 (2412 MHz), width: 20 MHz"
        m = re.search(r"channel\s+(\d+)", r.stdout)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _hostapd_cli_chan_switch(ifname: str, freq: int) -> bool:
    """尝试用 CSA 平滑切换 AP 信道（客户端无感）。成功返回 True。"""
    try:
        r = subprocess.run(
            ["sudo", "-n", "/usr/sbin/hostapd_cli", "-p", AP_VIF_CTRL_DIR,
             "-i", ifname, "chan_switch", "10", str(freq)],
            capture_output=True, text=True, timeout=10,
        )
        out = (r.stdout or "").strip()
        # hostapd_cli 成功时通常回 "OK"
        return r.returncode == 0 and "FAIL" not in out.upper()
    except Exception:
        return False


def _sync_ap_channel() -> Tuple[bool, str]:
    """v0.3.1.62（M3）：并发 AP 跟随 STA 信道（单射频必须同信道）。

    触发：STA（wlan0）在 AP 运行期间换了信道（漫游/重连到不同信道）→
    ap0 必须跟随，否则并发失效（AP 射频与 STA 不在同一信道）。

    策略：① CSA（hostapd_cli chan_switch，客户端无感）——优先；
          ② 兜底：重启独立 hostapd（AP 客户端会瞬断一次）。
    返回 (ok, msg)；非并发/AP 未运行/信道一致 → 视为成功（no-op）。
    """
    if not _use_concurrent():
        return True, "非并发路径"
    if _ap_transition_active():
        return True, "AP 起停进行中，跳过信道同步"
    if not _ap_vif_hostapd_running():
        return True, "AP 未运行"
    ifname = _ap_vif_actual_name()
    if not ifname:
        return True, "无 AP vif"
    # 必须确认 STA **已关联**才能取其真实信道——否则 _sta_current_channel 会回退
    # 到默认 ch6，可能把运行中的 AP 误跟到 ch6（STA 掉线瞬间的危险误判）。
    sta_freq = _sta_link_freq()
    if not sta_freq:
        return True, "STA 未关联，跳过信道跟随（保持 AP 当前信道）"
    sta_ch = _freq_to_channel(sta_freq)
    if not sta_ch:
        return True, "STA 信道未知，跳过"
    ap_ch = _ap_vif_current_channel(ifname)
    if ap_ch is None or ap_ch == sta_ch:
        return True, f"信道一致(ch{sta_ch})"
    freq = _channel_to_freq(sta_ch)
    logger = logging.getLogger("wifi_service")
    logger.info("AP 信道跟随：ap0 ch%s → STA ch%s（freq=%s）", ap_ch, sta_ch, freq)
    # ① CSA 优先
    if _hostapd_cli_chan_switch(ifname, freq):
        time.sleep(2)
        if _ap_vif_current_channel(ifname) == sta_ch:
            logger.info("AP 信道跟随：CSA 成功（ap0 → ch%s）", sta_ch)
            return True, f"CSA 切换至 ch{sta_ch}"
    # ② 兜底：重启 hostapd（改 conf 后重启）
    logger.info("AP 信道跟随：CSA 未生效，重启 hostapd（ap0 → ch%s）", sta_ch)
    _hostapd_ap_stop()
    if not _write_hostapd_conf(ifname=ifname, channel=sta_ch, conf_path=AP_VIF_HOSTAPD_CONF):
        logger.warning("AP 信道跟随：重写配置失败")
        _hostapd_ap_start()  # 尽力恢复（按旧信道）
        return False, "重写 hostapd 配置失败"
    if not _hostapd_ap_start():
        logger.warning("AP 信道跟随：hostapd 重启失败")
        return False, "hostapd 重启失败"
    logger.info("AP 信道跟随：完成（ap0 → ch%s）", sta_ch)
    return True, f"重启至 ch{sta_ch}"


def _ap_vif_hostapd_running() -> bool:
    """独立 hostapd 实例是否在运行（读 pidfile + kill(0)）。"""
    try:
        if os.path.exists(AP_VIF_HOSTAPD_PID):
            pid = int(open(AP_VIF_HOSTAPD_PID).read().strip())
            os.kill(pid, 0)
            return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True   # root 进程存在但不可 signal
    except Exception:
        pass
    return False


def _hostapd_ap_start() -> bool:
    """启动独立 hostapd 实例（非 systemd，随 AP 生命周期）。"""
    try:
        os.makedirs(AP_VIF_RUN_DIR, exist_ok=True)
        subprocess.run(["sudo", "-n", "mkdir", "-p", AP_VIF_CTRL_DIR],
                       capture_output=True, timeout=10)
        subprocess.run(["sudo", "-n", "/usr/sbin/hostapd", "-B",
                        "-P", AP_VIF_HOSTAPD_PID, AP_VIF_HOSTAPD_CONF],
                       capture_output=True, text=True, timeout=30)
        time.sleep(3)
        return _ap_vif_hostapd_running()
    except Exception:
        return False


def _hostapd_ap_stop() -> None:
    """停止独立 hostapd 实例（pidfile + pkill 兜底，幂等）。"""
    try:
        if os.path.exists(AP_VIF_HOSTAPD_PID):
            pid = int(open(AP_VIF_HOSTAPD_PID).read().strip())
            subprocess.run(["sudo", "-n", "kill", str(pid)], capture_output=True, timeout=10)
    except Exception:
        pass
    subprocess.run(["sudo", "-n", "pkill", "-f", "hostapd-ap0.conf"],
                   capture_output=True, timeout=10)
    try:
        os.remove(AP_VIF_HOSTAPD_PID)
    except Exception:
        pass


def _ap_vif_dnsmasq_running() -> bool:
    """独立 dnsmasq 实例是否在运行。"""
    try:
        if os.path.exists(AP_VIF_DNSMASQ_PID):
            pid = int(open(AP_VIF_DNSMASQ_PID).read().strip())
            os.kill(pid, 0)
            return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        pass
    return False


def _dnsmasq_ap_start(ifname: str) -> bool:
    """启动独立 dnsmasq 实例：仅绑 AP vif，DHCP + 上游 DNS（提供真实上网）。

    与旧路径（系统 dnsmasq + 8053 + iptables 53→8053 + captive portal 劫持）
    不同：并发路径**不劫持 DNS**，AP 客户端可正常上网（wlan0 STA 提供上游），
    同时 192.168.42.1:5000 可达 A7Z Web。
    """
    _ap_prefix = ".".join(AP_STATIC_IP.split(".")[:3])
    cmd = ["sudo", "-n", "/usr/sbin/dnsmasq", "--conf-file=/dev/null",
           f"--interface={ifname}", "--bind-interfaces",
           f"--dhcp-range={_ap_prefix}.10,{_ap_prefix}.100,12h",
           f"--dhcp-option=3,{AP_STATIC_IP}",
           f"--dhcp-option=6,{AP_STATIC_IP}",
           f"--pid-file={AP_VIF_DNSMASQ_PID}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        time.sleep(1)
        if r.returncode != 0 and not _ap_vif_dnsmasq_running():
            return False
        return _ap_vif_dnsmasq_running()
    except Exception:
        return False


def _dnsmasq_ap_stop() -> None:
    """停止独立 dnsmasq 实例（幂等）。"""
    try:
        if os.path.exists(AP_VIF_DNSMASQ_PID):
            pid = int(open(AP_VIF_DNSMASQ_PID).read().strip())
            subprocess.run(["sudo", "-n", "kill", str(pid)], capture_output=True, timeout=10)
    except Exception:
        pass
    subprocess.run(["sudo", "-n", "pkill", "-f", "dnsmasq-ap0"],
                   capture_output=True, timeout=10)
    try:
        os.remove(AP_VIF_DNSMASQ_PID)
    except Exception:
        pass


def _ap_concurrent_iptables(ifname: str, add: bool) -> None:
    """并发路径 NAT + FORWARD 规则（AP 网段→wlan0 出，提供上网）。幂等。

    add=True 先删后加；add=False 仅删。仅作用于该 AP vif，不碰 wlan0 的 STA 流量。
    用绝对路径 /usr/sbin/iptables（非登录 shell/部分上下文 PATH 不含 /usr/sbin）。
    """
    prefix = ".".join(AP_STATIC_IP.split(".")[:3])
    ipt = "/usr/sbin/iptables"
    # (是否 nat 表, 参数列表[不含 -A/-D])
    specs = [
        (True, ["POSTROUTING", "-s", f"{prefix}.0/24", "-o", WIFI_INTERFACE, "-j", "MASQUERADE"]),
        (False, ["FORWARD", "-i", ifname, "-o", WIFI_INTERFACE, "-j", "ACCEPT"]),
        (False, ["FORWARD", "-i", WIFI_INTERFACE, "-o", ifname,
                 "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"]),
    ]
    for is_nat, params in specs:
        base = [ipt] + (["-t", "nat"] if is_nat else [])
        try:
            # 先删（幂等）
            subprocess.run(["sudo", "-n"] + base + ["-D"] + params,
                           capture_output=True, text=True, timeout=10)
            if add:
                subprocess.run(["sudo", "-n"] + base + ["-A"] + params,
                               capture_output=True, text=True, timeout=10)
        except Exception:
            pass


def _ap_ensure_resolved() -> bool:
    """保险：确保 systemd-resolved 正常运行（仅 failed 时修复，幂等）。

    v0.3.1.36 DNS 方案 dnsmasq 用 8053 端口 + iptables 53→8053 转发，
    与 resolved 的 127.0.0.53:53 完全隔离——开/关 AP 本不应影响 resolved。
    此函数仅清理**历史遗留**的 failed/start-limit 状态（8-30 调试期实测：
    resolved 单元 Restart=always + 反复 start 失败会触发 systemd 限流，该状态
    持久存在，只有 reset-failed 或成功 start 才能清除）。
    调用点：_ap_bring_up 开头（开 AP 前）+ _ap_bring_down 末尾（NM 稳定后）。
    """
    try:
        r = subprocess.run(
            ["systemctl", "is-active", "systemd-resolved"],
            capture_output=True, text=True, timeout=5,
        )
        if r.stdout.strip() == "active":
            return True  # 正常运行：零开销跳过
        subprocess.run(
            ["sudo", "-n", "systemctl", "reset-failed", "systemd-resolved"],
            capture_output=True, text=True, timeout=15,
        )
        for _i in range(3):
            r2 = subprocess.run(
                ["sudo", "-n", "systemctl", "start", "systemd-resolved"],
                capture_output=True, text=True, timeout=30,
            )
            if r2.returncode == 0:
                return True
            time.sleep(2)
        return False
    except Exception:
        return False


def _ap_probe_self() -> bool:
    """AP 启动自检：本机 curl AP 网关 Web 端口，确认 Web 监听可用。
    偶发不稳定窗口重试 3 次；全部失败仅告警（不阻塞 AP，captive portal
    全链路「域名→80→REDIRECT→5000」需真机手机验证，此处只探 Web 存活）。
    """
    last_err = ""
    for i in range(3):
        try:
            r = subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-m", "3",
                 f"http://{AP_STATIC_IP}:{AP_WEB_PORT}/"],
                capture_output=True, text=True, timeout=6,
            )
            if r.stdout.strip() == "200":
                return True
            last_err = f"code={r.stdout.strip()!r} err={r.stderr.strip()[:80]}"
        except Exception as e:
            last_err = str(e)[:80]
        time.sleep(2)
    logging.getLogger("WifiSmartSwitch").warning(
        "AP 自检: %s:%d 未响应（%s）", AP_STATIC_IP, AP_WEB_PORT, last_err)
    return False


def _rollback_wlan0_station():
    """bring_up 失败时的回滚：恢复 wlan0 管控 + 触发重连（R1，8-28 事故同类防护）。

    bring_up 曾执行 nmcli managed no + stop wpa_supplicant，任何后续失败
    都必须恢复 wlan0 到 station 模式，否则设备彻底断网。
    v0.3.1.36：不重启 NetworkManager（8-30 实测 NM restart 打断 resolved 的
    D-Bus → resolved 崩溃 → start-limit 限流），改用 nmcli device connect 局部重连。
    """
    try:
        subprocess.run(
            ["sudo", "-n", "nmcli", "device", "set", "wlan0", "managed", "yes"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        pass
    try:
        subprocess.run(
            ["sudo", "-n", "nmcli", "device", "connect", "wlan0"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        pass
    # v0.3.1.36：保险（仅 failed 时修复历史遗留 resolved 状态）+ 清理 portal 规则
    _ap_ensure_resolved()
    _ap_del_portal_iptables()


def _read_backoff() -> int:
    """读取自愈退避分钟数（持久化 /var/run，timer 每次新进程可见）"""
    try:
        if os.path.exists(AP_BACKOFF_FILE):
            return max(AP_BACKOFF_INIT, int(open(AP_BACKOFF_FILE).read().strip()))
    except Exception:
        pass
    return AP_BACKOFF_INIT


def _write_backoff(minutes: int):
    try:
        with open(AP_BACKOFF_FILE, "w") as f:
            f.write(str(min(max(minutes, AP_BACKOFF_INIT), AP_BACKOFF_MAX)))
    except Exception:
        pass


def _ap_last_try_elapsed(backoff_min: int) -> bool:
    """距上次自愈探测是否已过退避间隔"""
    try:
        if os.path.exists(AP_LAST_TRY_FILE):
            ts = int(open(AP_LAST_TRY_FILE).read().strip())
            return (time.time() - ts) >= backoff_min * 60
    except Exception:
        pass
    return True


def _record_ap_try():
    try:
        with open(AP_LAST_TRY_FILE, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass


def _ap_start_client_monitor() -> bool:
    """启动 hostapd 事件监听（v0.3.1.54）。

    客户端断开 → AP 卡死是 9-8 事故直接形态：v37 的断开检测跑在 wifi timer
    （quick=2min）里，timer 静默死亡时永不执行。这里改用 hostapd_cli -a
    事件驱动：AP-STA-DISCONNECTED 即时回调 ap_client_event.sh → 15s 宽限后
    让出回连，彻底脱离 timer 依赖。
    - hostapd 停止 → control socket 关闭 → hostapd_cli 自动退出（无需管理 pid）
    - start_new_session：wifi_service（timer CLI，运行数秒即退）退出后监听存活
    - hostapd.conf 需含 ctrl_interface=/var/run/hostapd（_write_hostapd_conf 已加）
    """
    try:
        # 单例守卫：bring_up 重入（hostapd 已运行时）会并存多个监听 → 重复让出
        _ap_stop_client_monitor()
        time.sleep(1.5)  # hostapd 刚启动，control socket 可能未就绪
        proc = subprocess.Popen(
            ["sudo", "-n", "hostapd_cli", "-a", AP_EVENT_CALLBACK, "-i", WIFI_INTERFACE],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ok = proc.poll() is None
        if not ok:
            logger = logging.getLogger("wifi_service")
            logger.warning("hostapd_cli 事件监听启动即退出 rc=%s", proc.returncode)
        return ok
    except Exception:
        return False


def _ap_start_client_monitor_vif(ifname: str) -> bool:
    """启动并发 AP 的 hostapd 事件监听（v0.3.1.62 M4）。

    与 legacy `_ap_start_client_monitor` 的区别：目标 hostapd 是**独立实例**
    （ctrl_interface=/var/run/hostapd-ap0）、接口是 AP vif（非 wlan0）。
    回调脚本 `ap_client_event.sh` 从 AP_VIF_IFNAME_FILE 读实际 vif 名。
    """
    try:
        _ap_stop_client_monitor()
        time.sleep(1.0)
        proc = subprocess.Popen(
            ["sudo", "-n", "hostapd_cli", "-p", AP_VIF_CTRL_DIR,
             "-a", AP_EVENT_CALLBACK, "-i", ifname],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        ok = proc.poll() is None
        if not ok:
            logging.getLogger("wifi_service").warning(
                "hostapd_cli 事件监听(并发)启动即退出 rc=%s", proc.returncode)
        return ok
    except Exception:
        return False


def _ap_stop_client_monitor() -> None:
    """停止 hostapd 事件监听（bring_down 时兜底清理）。

    正常路径 hostapd 停止会令 hostapd_cli 自动退出；此处 pkill 兜底
    清理异常残留的监听进程，防止"AP 已关但监听还活着"误触发让出。
    """
    try:
        subprocess.run(
            ["sudo", "-n", "pkill", "-f", "hostapd_cli.*ap_client_event"],
            capture_output=True, timeout=10,
        )
    except Exception:
        pass


def _ap_bring_up_concurrent(manual: bool = False) -> Tuple[bool, str]:
    """v0.3.1.62：AP+STA 并发启动（wlan0 保持 STA，另建 ap0 作紧急 AP）。

    与 legacy 的根本区别：**不释放 wlan0 的 STA 管控** —— wlan0 全程保持联网/
    探测，仅在 phy0 上新建 ap0 第二 vif 作 AP。故上游 WiFi 恢复时无需"切回"。
    独立 hostapd/dnsmasq 实例，随 AP 生命周期起停（不碰系统服务）。
    """
    _set_ap_transition()
    try:
        _clear_ap_client_stuck()  # AP 重新拉起 → 计时从本轮起算
        # 1) 新建 AP vif（不碰 wlan0）
        ok, name = _ap_vif_add()
        if not ok:
            _clear_ap_transition()
            return False, f"并发起 AP 失败：{name}"
        ifname = name
        # 2) 静态 IP + 接口 up
        subprocess.run(["sudo", "-n", "ip", "addr", "add", f"{AP_STATIC_IP}/24", "dev", ifname],
                       capture_output=True, text=True, timeout=10)
        subprocess.run(["sudo", "-n", "ip", "link", "set", ifname, "up"],
                       capture_output=True, text=True, timeout=10)
        # 3) hostapd 配置（interface=ap0，channel 跟随 STA —— 单射频须同信道）
        chan = _sta_current_channel()
        if not _write_hostapd_conf(ifname=ifname, channel=chan, conf_path=AP_VIF_HOSTAPD_CONF):
            _ap_vif_del()
            _clear_ap_transition()
            return False, "写并发 hostapd 配置失败"
        # 4) 独立 hostapd 实例
        if not _hostapd_ap_start():
            _hostapd_ap_stop()
            _ap_vif_del()
            _clear_ap_transition()
            return False, "并发 hostapd 未启动（AP-ENABLED 未达成）"
        # 5) 独立 dnsmasq（DHCP + 上游 DNS，提供真实上网）
        if not _dnsmasq_ap_start(ifname):
            _hostapd_ap_stop()
            _dnsmasq_ap_stop()
            _ap_vif_del()
            _clear_ap_transition()
            return False, "并发 dnsmasq 未启动"
        # 6) NAT + FORWARD（AP 网段 → wlan0 出）
        _ap_concurrent_iptables(ifname, add=True)
        # 7) 记录实际 vif 名（供 ap_client_event.sh 读取）+ 启动时间
        try:
            os.makedirs(AP_VIF_RUN_DIR, exist_ok=True)
            with open(AP_VIF_IFNAME_FILE, "w") as f:
                f.write(ifname)
        except Exception:
            pass
        _record_ap_start_time(manual=manual)
        # 8) hostapd 事件监听（M4：ifname 化后并发也可用）——客户端断开即时响应，
        #    不必等 timer（2min）。回调 ap_client_event.sh 读 ifname 文件 + --yield-ap。
        _ap_start_client_monitor_vif(ifname)
        _clear_ap_transition()
        return True, f"AP 已启动（并发 {ifname} @ ch{chan}，wlan0 保持 STA）"
    except Exception as e:
        try:
            _ap_stop_client_monitor()
            _hostapd_ap_stop()
            _dnsmasq_ap_stop()
            _ap_vif_del()
        except Exception:
            pass
        _clear_ap_transition()
        return False, f"并发启动 AP 异常: {e}"


def _ap_bring_down_concurrent() -> Tuple[bool, str]:
    """v0.3.1.62：并发路径关闭 AP（仅拆 ap0，wlan0 STA 零扰动）。

    返回 (ok, msg)：ok = ap0 是否已成功移除。
    与 legacy 不同：**不含**"恢复 wlan0 管控 / 重连等待"——STA 从未断开。
    """
    _set_ap_transition()
    try:
        ifname = _ap_vif_actual_name() or AP_VIF
        _ap_stop_client_monitor()
        _hostapd_ap_stop()
        _dnsmasq_ap_stop()
        _ap_concurrent_iptables(ifname, add=False)
        _ap_vif_del()
        try:
            os.remove(AP_VIF_IFNAME_FILE)
        except Exception:
            pass
        _write_had_clients(False)
        _clear_ap_client_stuck()
        removed = _ap_vif_actual_name() == ""
        _clear_ap_transition()
        if removed:
            return True, "AP 已关闭（并发，ap0 已移除，wlan0 未受影响）"
        return False, "ap0 未能移除（需人工检查）"
    except Exception as e:
        _clear_ap_transition()
        return False, f"并发关闭 AP 异常: {e}"


def _ap_bring_up(manual: bool = False) -> Tuple[bool, str]:
    """完整启动 AP 热点（对齐 ap_control.sh，补齐原实现缺失的关键步骤）。

    关键：必须先释放 NetworkManager/wpa_supplicant 对 wlan0 的 station 管控，
    否则 hostapd 无法把 wlan0 切换到 AP(master) 模式，导致 AP 不广播、手机搜不到。

    安全护栏（v0.3.1.31，防 8-28 同类事故）：
    - R6: 全程持有 transition 标记，防止 timer quick_check 并发抢回 wlan0
    - Y2: 先校验 hostapd 单元存在且未 mask，避免无谓释放 wlan0
    - R1: 任何失败路径立即回滚（_rollback_wlan0_station），不留"无主"断网窗口
    - R2: _write_hostapd_conf 返回值检查（写失败即失败，不静默用旧配置）
    - R3: dnsmasq 失败即失败，verify 同时校验 hostapd + dnsmasq

    v0.3.1.36（manual 参数 + captive portal）：
    - manual=True：Web 手动开启（退避已由 start_ap 重置、宽限期 3min）
    - captive portal：停 systemd-resolved 释放 53 → dnsmasq 提供 DNS
      （任意域名 → AP 网关）+ iptables 80→5000，手机连 AP 开任意网页跳 A7Z Web
    """
    if _use_concurrent():
        # v0.3.1.62：AP+STA 并发路径（wlan0 保持 STA）
        return _ap_bring_up_concurrent(manual)
    _set_ap_transition()
    try:
        # v0.3.1.36：开 AP 前确保 resolved 正常（dnsmasq 8053 与 resolved 隔离，
        # 仅修复历史遗留的 failed/start-limit 状态）
        _ap_ensure_resolved()
        _clear_ap_client_stuck()  # v0.3.1.58(F4)：AP 重新拉起 → 计时从本轮起算
        # 0) 前置校验：hostapd 单元必须存在且未 mask（Y2）
        r_unit = subprocess.run(
            ["systemctl", "is-enabled", "hostapd"],
            capture_output=True, text=True, timeout=5,
        )
        if "masked" in r_unit.stdout or "masked" in (r_unit.stderr or ""):
            _clear_ap_transition()
            return False, "hostapd 单元被 mask，无法启动 AP"
        if r_unit.returncode != 0 and "not-found" in (r_unit.stderr or "").lower():
            _clear_ap_transition()
            return False, "hostapd 单元不存在，无法启动 AP"

        # 1) 释放 station 管控 + 停止 wpa_supplicant（避免与 hostapd 争抢 wlan0）
        r_nm = subprocess.run(
            ["sudo", "-n", "nmcli", "device", "set", "wlan0", "managed", "no"],
            capture_output=True, text=True, timeout=10,
        )
        if r_nm.returncode != 0:
            _clear_ap_transition()
            return False, f"释放 wlan0 管控失败: {(r_nm.stderr or '').strip()[:120]}"
        subprocess.run(
            ["sudo", "-n", "systemctl", "stop", "wpa_supplicant"],
            capture_output=True, text=True, timeout=10,
        )

        # 2) 重写 hostapd.conf（始终按当前 AP 配置；失败立即回滚）
        if not _write_hostapd_conf():
            _rollback_wlan0_station()
            _clear_ap_transition()
            return False, "写 hostapd.conf 失败（已回滚 wlan0 管控）"

        # 3) 启动 hostapd（把 wlan0 置为 AP 模式并广播 SSID）
        r_hap = subprocess.run(
            ["sudo", "-n", "systemctl", "start", "hostapd"],
            capture_output=True, text=True, timeout=30,
        )
        time.sleep(2)

        # 4) 静态 IP（失败仅告警；dnsmasq 依赖此地址，若失败后续会暴露）
        subprocess.run(
            ["sudo", "-n", "ip", "addr", "add", f"{AP_STATIC_IP}/24", "dev", "wlan0"],
            capture_output=True, text=True, timeout=10,
        )

        # 5) dnsmasq DHCP + captive portal DNS（v0.3.1.36）
        #    DNS 方案：不触碰 systemd-resolved（stop/start 有 D-Bus 竞态 + Restart=always
        #    触发 start-limit 限流，8-30 实测），dnsmasq 用 port=8053 + iptables
        #    53→8053 REDIRECT（仅 wlan0 入站）→ 手机 DNS 查询转发到 dnsmasq。
        _ap_prefix = ".".join(AP_STATIC_IP.split(".")[:3])
        dnsmasq_conf = (
            f"port={AP_DNS_PORT}\n"                        # DNS 端口 8053（避开 53/5353）
            "bind-interfaces\n"                            # Y3：DNS/DHCP 仅绑 wlan0，隔离其他网口
            "interface=wlan0\n"
            f"dhcp-range={_ap_prefix}.10,{_ap_prefix}.100,12h\n"
            f"dhcp-option=3,{AP_STATIC_IP}\n"
            f"dhcp-option=6,{AP_STATIC_IP}\n"              # 手机 DNS = AP 网关（iptables 转 8053）
            f"address=/#/{AP_STATIC_IP}\n"                 # captive portal：任意域名 → AP 网关
        )
        try:
            with open("/tmp/ap-dnsmasq.conf.tmp", "w") as f:
                f.write(dnsmasq_conf)
            subprocess.run(
                ["sudo", "-n", "mkdir", "-p", "/etc/dnsmasq.d"],
                capture_output=True, timeout=10,
            )
            r_cp = subprocess.run(
                ["sudo", "-n", "cp", "/tmp/ap-dnsmasq.conf.tmp", DNSMASQ_AP_CONF],
                capture_output=True, timeout=10,
            )
            if r_cp.returncode != 0:
                # Y1：cp 失败（磁盘满/权限）→ 不能继续用旧/空配置启动 dnsmasq
                raise OSError(f"写入 {DNSMASQ_AP_CONF} 失败: rc={r_cp.returncode}")
        finally:
            try:
                os.unlink("/tmp/ap-dnsmasq.conf.tmp")
            except Exception:
                pass
        r_dns = subprocess.run(
            ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
            capture_output=True, text=True, timeout=30,
        )
        # v0.3.1.54: dnsmasq failed 粘滞态自愈——restart 对 failed 服务可能不重新
        # 执行 ExecStart（9-8 实锤：断电残留 ap.conf → 开机 failed → AP 起来 DHCP/DNS 死）。
        # reset-failed 清 failed 状态后重试一次 restart。
        _dns_st = subprocess.run(
            ["systemctl", "is-active", "dnsmasq"],
            capture_output=True, text=True, timeout=5,
        )
        if _dns_st.stdout.strip() == "failed":
            logging.getLogger("wifi_service").warning(
                "dnsmasq 处于 failed 粘滞态（9-8 残留场景）——reset-failed 后重试")
            subprocess.run(
                ["sudo", "-n", "systemctl", "reset-failed", "dnsmasq"],
                capture_output=True, timeout=10,
            )
            r_dns = subprocess.run(
                ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
                capture_output=True, text=True, timeout=30,
            )

        # 6) 校验 hostapd + dnsmasq 是否真的起来（R3：dnsmasq 失败不再静默）
        verify_hap = subprocess.run(
            ["systemctl", "is-active", "hostapd"],
            capture_output=True, text=True, timeout=5,
        )
        hap_ok = verify_hap.stdout.strip() == "active"
        dns_ok = r_dns.returncode == 0
        if dns_ok:
            verify_dns = subprocess.run(
                ["systemctl", "is-active", "dnsmasq"],
                capture_output=True, text=True, timeout=5,
            )
            dns_ok = verify_dns.stdout.strip() == "active"

        if hap_ok and dns_ok:
            # captive portal 端口重定向（80→5000 + 53→8053）+ 启动自检（v0.3.1.36）
            _ap_add_portal_iptables()
            _ap_probe_self()
            _record_ap_start_time(manual=manual)  # R5: 记录启动时间，宽限期内不自动关闭
            # v0.3.1.54: hostapd 事件监听（客户端断开 → 15s 让出回连，脱离 timer 依赖）
            _ap_start_client_monitor()
            _clear_ap_transition()
            return True, "AP 已启动"
        # 任一失败 → 回滚（R1：不留无主断网窗口）
        _ap_del_portal_iptables()    # v0.3.1.36: 清理 captive portal 规则
        _rollback_wlan0_station()
        _clear_ap_transition()
        if not hap_ok:
            return False, f"hostapd 未 active: {(r_hap.stderr or '').strip()[:200]}"
        return False, f"dnsmasq 未 active: {(r_dns.stderr or '').strip()[:200]}"
    except Exception as e:
        _ap_del_portal_iptables()
        _rollback_wlan0_station()
        _clear_ap_transition()
        return False, f"启动 AP 失败: {e}"


def _ap_bring_down() -> Tuple[bool, str]:
    """完整关闭 AP 并恢复 wlan0 的 station 模式（对齐 ap_control.sh stop_ap）。

    修复（2026-08-28）：原实现只 restart NetworkManager，未显式恢复 wlan0 的
    NM 管控（bring_up 曾 nmcli managed no 释放）、未校验重启结果、未确认重连，
    曾导致关热点后设备不自动重连 WiFi 而离线。现补齐对称恢复 + 校验 + 轮询 + 兜底。

    v0.3.1.31 增强：R6 transition 标记防并发；Y1 轮询追加 IP 确认（L2 connected
    但 DHCP 未完成不再误报"已重连"）。
    """
    if _use_concurrent():
        # v0.3.1.62：并发路径——仅拆 ap0，wlan0 STA 零扰动
        return _ap_bring_down_concurrent()
    _set_ap_transition()
    try:
        # 1) 停 hostapd / dnsmasq
        subprocess.run(
            ["sudo", "-n", "systemctl", "stop", "hostapd"],
            capture_output=True, text=True, timeout=30,
        )
        # v0.3.1.54: hostapd 停止后事件监听应自退；pkill 兜底清理残留
        _ap_stop_client_monitor()
        subprocess.run(
            ["sudo", "-n", "systemctl", "stop", "dnsmasq"],
            capture_output=True, text=True, timeout=30,
        )
        # 1.5) v0.3.1.36：清理 captive portal 规则 + 重置客户端状态。
        #      （DNS 方案不触碰 systemd-resolved——dnsmasq 8053 + iptables 53→8053，
        #        无需 stop/start resolved，8-30 实测消除 D-Bus 竞态与 start-limit）
        _ap_del_portal_iptables()
        _write_had_clients(False)  # AP 关闭 → 重置客户端状态（断开事件检测基准）
        _clear_ap_client_stuck()   # v0.3.1.58(F4)：AP 关闭 → 结束"带客户端持续开启"计时
        # 2) 清理 AP 静态 IP（不存在时 ip addr del 会返回非 0，忽略即可）
        subprocess.run(
            ["sudo", "-n", "ip", "addr", "del", f"{AP_STATIC_IP}/24", "dev", "wlan0"],
            capture_output=True, text=True, timeout=10,
        )
        # 3) 删除 AP 的 dnsmasq 配置：避免下次开机 dnsmasq（系统 enabled）自动带起
        #    在 wlan0 上的 DHCP 服务，干扰正常 station 模式的网络。
        subprocess.run(
            ["sudo", "-n", "rm", "-f", DNSMASQ_AP_CONF],
            capture_output=True, text=True, timeout=10,
        )
        # 4) 显式恢复 wlan0 管控（bring_up 曾 nmcli managed no 释放；对称恢复）
        subprocess.run(
            ["sudo", "-n", "nmcli", "device", "set", "wlan0", "managed", "yes"],
            capture_output=True, text=True, timeout=10,
        )
        # 5) v0.3.1.36：不重启 NetworkManager（8-30 实测 NM restart 会打断
        #    systemd-resolved 的 D-Bus 连接 → resolved 崩溃 → Restart=always 风暴
        #    → start-limit 限流 → 设备本机 DNS 损坏）。改用 nmcli device connect
        #    局部触发重连（NM 进程不重启，D-Bus 保持）。
        subprocess.run(
            ["sudo", "-n", "nmcli", "device", "connect", "wlan0"],
            capture_output=True, text=True, timeout=30,
        )
        time.sleep(3)

        # 6) 轮询等待 wlan0 恢复连接 + 获取 IP（最多 30s；Y1：L2 connected + DHCP 完成才算重连）
        for _i in range(15):
            time.sleep(2)
            r = subprocess.run(
                ["nmcli", "-t", "-f", "DEVICE,STATE", "dev", "status"],
                capture_output=True, text=True, timeout=10,
            )
            if "wlan0:connected" in r.stdout:
                r_ip = subprocess.run(
                    ["ip", "-4", "addr", "show", "dev", "wlan0"],
                    capture_output=True, text=True, timeout=5,
                )
                if "inet " in r_ip.stdout:
                    _ap_ensure_resolved()  # v0.3.1.36: 保险（仅 failed 时修复历史遗留）
                    _clear_ap_transition()
                    return True, "AP 已停止，wlan0 已重连并获取 IP"

        # 7) 兜底：显式激活 wlan0（NM 自动连接未触发时拉起已保存连接）
        subprocess.run(
            ["sudo", "-n", "nmcli", "device", "connect", "wlan0"],
            capture_output=True, text=True, timeout=30,
        )
        time.sleep(3)
        r2 = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,STATE", "dev", "status"],
            capture_output=True, text=True, timeout=10,
        )
        if "wlan0:connected" in r2.stdout:
            r_ip2 = subprocess.run(
                ["ip", "-4", "addr", "show", "dev", "wlan0"],
                capture_output=True, text=True, timeout=5,
            )
            if "inet " in r_ip2.stdout:
                _clear_ap_transition()
                return True, "AP 已停止，wlan0 已重连（兜底拉起）"
            _clear_ap_transition()
            return False, "AP 已停止但 wlan0 无 IP（L2 已连、DHCP 未完成，请检查网络）"
        _clear_ap_transition()
        return False, "AP 已停止但 wlan0 未能重连（NM 重启 + 兜底拉起均失败，需人工检查网络）"
    except Exception as e:
        _clear_ap_transition()
        return False, f"停止 AP 失败: {e}"


def _ap_ensure_down(only_cleanup: bool = False) -> Tuple[bool, str]:
    """确保 AP 处于关闭状态（幂等自愈，业务闭环的关键兜底）。

    两种模式：
    - only_cleanup=False（默认）：hostapd 运行中 → 完整 bring-down（停 hostapd/dnsmasq、
      删 ap.conf、恢复 station 管控）；仅配置残留 → 清理。
    - only_cleanup=True：只清理「hostapd 未运行但 ap.conf 残留」的脏状态，
      不触碰运行中的 AP（运行中 AP 由网络正常分支负责关闭），
      用于开机/每次检测前的低风险自愈，避免强制关 AP 造成 fallback 震荡。
    """
    try:
        # R6：AP 起/停进行中（Web 手动操作）→ 跳过，避免并发干扰
        if _ap_transition_active():
            return True, "AP 起停进行中，跳过自愈"

        # ── v0.3.1.62：并发路径 ──
        if _use_concurrent():
            if _ap_vif_hostapd_running():
                if only_cleanup:
                    return True, "AP 运行中（并发），跳过（由网络正常分支负责关闭）"
                return _ap_bring_down_concurrent()
            name = _ap_vif_actual_name()
            if name:
                _ap_concurrent_iptables(name, add=False)
                _dnsmasq_ap_stop()
                _hostapd_ap_stop()
                _ap_vif_del()
                _write_had_clients(False)
                _clear_ap_client_stuck()
                return True, "AP 残留已清理（并发）"
            return True, "AP 已处于关闭状态（并发）"

        r = subprocess.run(
            ["systemctl", "is-active", "hostapd"],
            capture_output=True, text=True, timeout=5,
        )
        # activating（启动中）也视为运行中：only_cleanup 时跳过，避免打断并发 bring_up
        hostapd_state = r.stdout.strip()
        if hostapd_state in ("active", "activating"):
            if only_cleanup:
                return True, "AP 运行中/启动中，跳过（由网络正常分支负责关闭）"
            return _ap_bring_down()

        # hostapd 未运行：清理残留配置，防止 dnsmasq 以 AP 配置在
        # station 模式下干扰 DHCP / 开机自动带起
        cleaned = False
        if os.path.exists(DNSMASQ_AP_CONF):
            r_rm = subprocess.run(
                ["sudo", "-n", "rm", "-f", DNSMASQ_AP_CONF],
                capture_output=True, text=True, timeout=10,
            )
            if r_rm.returncode != 0:
                return False, f"删除 {DNSMASQ_AP_CONF} 失败: {(r_rm.stderr or '').strip()[:120]}"
            cleaned = True
        if cleaned:
            r_dns = subprocess.run(
                ["sudo", "-n", "systemctl", "stop", "dnsmasq"],
                capture_output=True, text=True, timeout=30,
            )
            if r_dns.returncode != 0:
                return False, f"停止 dnsmasq 失败: {(r_dns.stderr or '').strip()[:120]}"
            # Y3: 清理 bring_up 残留的 AP 静态 IP（存在才删；不存在时 ip addr del 返回非 0，忽略）
            subprocess.run(
                ["sudo", "-n", "ip", "addr", "del", f"{AP_STATIC_IP}/24", "dev", "wlan0"],
                capture_output=True, text=True, timeout=10,
            )
        # v0.3.1.36：AP 异常退出残留场景 → 恢复 resolved + 清理 captive portal 规则（幂等）
        _ap_del_portal_iptables()
        _write_had_clients(False)
        _clear_ap_client_stuck()  # v0.3.1.58(F4)：AP 异常退出残留清理 → 同步结束计时
        # 恢复 wlan0 管控（_ap_bring_up 曾 nmcli managed no 释放；幂等，NM 会重新接管）。
        # 无残留时也执行：覆盖 bring_up 中途崩溃导致 wlan0 保持 unmanaged 的残留态。
        r_nm = subprocess.run(
            ["sudo", "-n", "nmcli", "device", "set", "wlan0", "managed", "yes"],
            capture_output=True, text=True, timeout=10,
        )
        if r_nm.returncode != 0:
            return False, f"恢复 wlan0 管控失败: {(r_nm.stderr or '').strip()[:120]}"
        return True, "AP 残留已清理" if cleaned else "AP 已处于关闭状态"
    except Exception as e:
        return False, f"清理 AP 残留失败: {e}"


def _ap_has_clients() -> bool:
    """AP 是否有手机客户端连接（iw station dump；需 root）。

    客户端感知：有手机连着 AP 时不得打断（用户可能正在配置）。
    安全语义（v0.3.1.36 B1 修复）：任何查询失败（sudo 无免密/iw 瞬时错误/
    接口抖动）一律保守返回 True（视为有客户端），绝不误判"无客户端"——
    否则配合断开事件检测会把正在配置的手机踢断。
    """
    try:
        if _use_concurrent():
            # v0.3.1.62：并发路径客户端挂在 ap0 上；ap0 不存在 = AP 未起 = 无客户端
            iface = _ap_vif_actual_name()
            if not iface:
                return False
        else:
            iface = WIFI_INTERFACE
        r = subprocess.run(
            ["sudo", "-n", "iw", "dev", iface, "station", "dump"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return True  # B1：查询失败（sudo 无免密等）→ 保守视为有客户端，不打断
        # 输出含 "Station <mac>" 行即表示有已关联客户端
        return "Station " in r.stdout
    except Exception:
        return True  # 查询失败时保守处理：视为有客户端，不打断


def _remote_lock_risk() -> Tuple[bool, str]:
    """v0.3.1.62（M94）：评估「手动开 AP 是否会自断唯一上行链路」的风险。

    仅 **legacy 路径**（并发关闭）有风险：legacy `_ap_bring_up` 会
    `nmcli device set wlan0 managed no` + 停 wpa_supplicant → 释放 wlan0；
    若此时 wlan0 是**唯一默认路由**（如运维经它接入），则设备失联。
    并发路径不释放 wlan0，无此风险。

    判据（保守）：legacy + wlan0 已连 + wlan0 承载默认路由 + **无其它默认路由**
    → 判为有风险。任何判定异常一律视为**有风险**（宁可不误开，也不自断链路）。
    """
    if _use_concurrent():
        return False, "并发路径不释放 wlan0"
    try:
        r = subprocess.run(["nmcli", "-t", "-f", "DEVICE,STATE", "dev", "status"],
                           capture_output=True, text=True, timeout=10)
        if "wlan0:connected" not in r.stdout:
            return False, "wlan0 未连接（无自锁风险）"
        rr = subprocess.run(["ip", "route"], capture_output=True, text=True, timeout=5)
        defaults = [l for l in rr.stdout.splitlines() if l.strip().startswith("default")]
        on_wlan0 = [l for l in defaults if "dev wlan0" in l]
        if not on_wlan0:
            return False, "wlan0 非默认路由（无自锁风险）"
        # 只要有**任何**非 wlan0 的默认路由，即视为有备份上行（更严谨：
        # 不能只看条数——两条默认路由可能都在 wlan0）。
        off_wlan0 = [l for l in defaults if "dev wlan0" not in l]
        if off_wlan0:
            return False, "存在非 wlan0 默认路由（有备份上行，风险低）"
        return True, "将释放 wlan0（当前唯一默认路由），可能导致远程失联"
    except Exception as e:
        return True, f"无法判定上行拓扑（{e}），保守拒绝"


def start_ap(force: bool = False) -> dict:
    """手动启动 AP（完整 bring-up）。

    v0.3.1.36（2B）：手动开启 = 用户主动操作（无 fallback 震荡风险）→
    重置自愈退避到初始值 + 宽限期缩短（manual 标记，_ap_grace_period_elapsed 读取）。
    否则设备在断网 fallback 期间退避可能已积累到 30min，手动开 AP 后
    手机断开也要等满退避 → "不切回 WiFi"。
    v0.3.1.59：手动开 AP 同时取消「关闭」抑制（用户接管 = 撤回先前的关闭意图）。
    v0.3.1.62（M94）：远程自锁安全闸——legacy 路径 + wlan0 为唯一上行时拒绝
    （除非 force=True），防止手动开 AP 自断链路（10-04 事故）。
    """
    # M94：远程自锁安全闸（放在最前，未通过则不改动任何状态）
    if not force:
        risk, why = _remote_lock_risk()
        if risk:
            logging.getLogger("wifi_service").warning("拒绝手动开 AP（远程自锁风险）：%s", why)
            return {"success": False,
                    "message": f"已拒绝以免自断链路：{why}。"
                               f"如确需（人已在设备旁），请带 force=true 重试；"
                               f"或启用「AP+STA 并发」开关（并发不释放 wlan0）。",
                    "risk": "remote_self_lock"}
    _clear_ap_manual_off()            # v0.3.1.59：手动开 AP = 取消关闭抑制
    _write_backoff(AP_BACKOFF_INIT)   # 2B：手动开 AP 退避归 5min
    _write_had_clients(False)         # 重置客户端状态（断开事件检测基准）
    try:
        if os.path.exists(AP_LAST_TRY_FILE):
            os.remove(AP_LAST_TRY_FILE)  # 🟢2：清上次探测时间戳，避免宽限期后仍等旧退避
    except Exception:
        pass
    ok, msg = _ap_bring_up(manual=True)
    logging.getLogger("wifi_service").info(
        "手动开启 AP（已清除关闭抑制）：%s（%s）", "成功" if ok else "失败", msg)
    return {"success": ok, "message": msg}


def stop_ap() -> dict:
    """手动停止 AP（完整 bring-down + 恢复 station）。

    v0.3.1.59（A2 / R3）：_ap_bring_down() 的返回值口径是「wlan0 是否恢复联网」
    （switch_wifi / _ap_self_heal / _yield_ap 需要真联网，故其语义保持不变）。
    但「关闭 AP」按钮只关心 **hostapd 是否停掉** —— 关掉后当下无可用 WiFi 属正常，
    不应报失败（否则前端/脚本误读为「没关成」）。故此处独立判定 ap_stopped。

    v0.3.1.59（A1 / R1）：成功关闭后写「手动关闭」抑制标记（默认 30min），
    阻止 wifi-quick-check.timer → _start_ap_fallback() 在抑制期内自动重开。

    v0.3.1.59.1（P1-1）：AP **本就没开**时属幂等 no-op —— 不跑 _ap_bring_down()、
    不写抑制标记，直接成功返回。原因：station 模式下 _ap_bring_down() 会
    ①``nmcli device connect wlan0`` 打断当前正常 WiFi；②打上 30min 抑制 →
    驶离已保存 WiFi 覆盖时不再自动开热点（离线隐患，用户最忌讳场景）。

    v0.3.1.59.2（P2-1/P2-2）：抑制标记 **先于** _ap_bring_down() 写入。原实现
    「bring_down 返回后再写」存在窗口：_ap_bring_down() 返回前就 _clear_ap_transition()，
    而 transition TTL 仅 120s < bring_down 最坏耗时（15 轮 ×2s + 兜底 ≈186s），
    窗口内 `_start_ap_fallback()` 的 transition 护栏已失效、抑制标记又未落盘 → timer
    可抢先重开热点。先占位后校验：若最终关闭失败（hostapd 仍在运行）再清除标记回滚。
    """
    _log = logging.getLogger("wifi_service")
    if not _ap_is_running():
        _log.info("手动关闭 AP：AP 当前未开启，幂等跳过（不碰网络、不写抑制）")
        return {"success": True, "message": "AP 当前未开启（无需关闭）",
                "manual_off": False, "manual_off_remaining": 0}
    # P2-1/P2-2：先写抑制标记（关闭失败则回滚）
    _note_ap_manual_off(reason="web stop_ap")
    ok, msg = _ap_bring_down()
    ap_stopped = not _ap_is_running()
    if ap_stopped:
        remain = _ap_manual_off_remaining()
        _log.info("手动关闭 AP 成功（抑制 %d 分钟，station 恢复=%s）：%s",
                  (remain + 59) // 60, ok, msg)
        if ok:
            return {"success": True, "message": msg,
                    "manual_off": True, "manual_off_remaining": remain}
        return {"success": True, "message": "AP 已关闭",
                "warning": f"当前无可连 WiFi，wlan0 未重连（{msg}）",
                "manual_off": True, "manual_off_remaining": remain}
    # 关闭失败（hostapd 仍在运行）→ 回滚抑制标记，避免"标记在但 AP 开着"的脏状态
    _clear_ap_manual_off()
    _log.warning("手动关闭 AP 未成功（hostapd 仍在运行，已回滚抑制标记）：%s", msg)
    return {"success": False, "message": msg}


# ═══════════════════════════════════════════════════════════════
# WifiSmartSwitch — 自动 WiFi 智能切换（从 wifi_smart_switch.sh 迁移）
# ═══════════════════════════════════════════════════════════════

SMART_SWITCH_LOCK_FILE = "/var/run/wifi-smart-switch.lock"
SMART_SWITCH_STATE_FILE = "/var/run/wifi-smart-switch.state"
SMART_SWITCH_FAILURE_COUNT_FILE = "/var/run/wifi-failure-count"
# ── 网络自愈阶梯（v0.3.1.91，2026-11-15 实证）───────────────────
# 那天 10:44:41「网络不通」起，同一动作（nmcli 重连 + 强制刷 DHCP）重复了 61 次、
# 每次都是「已关联但连通异常」，全部无效；12:56 整车下电（A7Z 断电重启）后
# 12:57:56 立刻恢复。说明缺的不是次数，是**升级手段**。
RECOVERY_STAGE_FILE = "/var/run/wifi-recovery-stage"           # 已执行到第几档（1..3）
RECOVERY_REBOOT_STAMP = "/var/run/wifi-reboot-requested-at"    # 重启请求的限流时间戳
RECOVERY_REBOOT_COOLDOWN_SEC = 7200                            # 2h 内最多请求重启一次
RECOVERY_STAGE_COUNTS = (5, 10, 15)                            # 三档的连续失败次数阈值
WIFI_DRIVER_MODULE = "aic8800_fdrv"                            # lsmod 实测（A733 + AIC8800D80）
WIFI_REBOOT_REQUEST_FILE = "/opt/radxa_data/teslausb/data/usb_guard_reboot_request.json"
SMART_SWITCH_LOG_FILE = "/var/log/wifi-smart-switch.log"
LOCATION_STATE_FILE = "/opt/radxa_data/teslausb/data/location_state.json"  # M69: web 位置判定落盘
SENTRY_CONFIG_FILE_WIFI = "/opt/radxa_data/teslausb/config/sentry.json"
LOCATION_STATE_MAX_AGE_SEC = 900  # 位置状态超过 15 分钟视为失效（按外出处理）
SMART_SWITCH_PRIORITY_CONFIG = "/opt/radxa_data/teslausb/config/wifi_priority.json"

# 默认优先级（从 shell 脚本继承）
DEFAULT_WIFI_PRIORITY = {
    "CD": 400, "C12345": 300, "HP-00J6O": 200,
    "C123": 100, "189-AP": 50, "YL-MIFI-000500": 150,
}

# 可调参数
SWITCH_COOLDOWN_SEC = 300      # 切换冷却时间（秒）
SIGNAL_THRESHOLD_DBM = 30      # 最低信号强度阈值
CONNECT_WAIT_SEC = 2           # 连接等待间隔（秒）
CONNECTIVITY_TARGETS = ["12.127.12.8", "12.127.12.245", "baidu.com"]
MAX_CONNECT_RETRIES = 3        # 单次切换重试次数

# ── 切换后「活体验证」+ 失败记忆（v0.3.1.101 / M170，2026-12-14 实测）────────
# 现象：`nmcli connect` 返回 0 只代表「关联成功」，不代表「能出网」。17:22:17 切到
# 家庭 WiFi C12345 记「切换成功」，8 分钟后自己断开、期间 13 条连接超时 —— 白折腾
# 一次断网，还触发看门狗一条「网络已恢复」推送。所以：切过去必须验外网，不通就回滚，
# 并把这个 SSID 记进 TTL 记忆，冷却期内不再拿它当目标。
SWITCH_VERIFY_WINDOW_SEC = 8     # 切换后活体验证总时限（_check_connectivity 自带 6s 上限）
SWITCH_VERIFY_TRIES = 2          # 最多验证轮数（受总时限约束）
BAD_SSID_FILE = "/var/run/wifi-ssid-fail.json"   # tmpfs：重启即清，不需要持久
BAD_SSID_TTL_SEC = 1800          # 失败记忆 30 分钟（M170：用户定的"冷静 30 分钟"）
BAD_SSID_MAX = 8                 # 最多记 8 条 —— 防全家网络被拉黑后设备无处可连
DRIVING_SPEED_KMH = 3            # 行驶判定阈值（与 hardware_watchdog._vehicle_driving 同口径）
GUARD_STATUS_FILE_WIFI = "/opt/radxa_data/teslausb/data/guard_status.json"
REASON_LOG_WINDOW_SEC = 60       # 同一 reason+ssid 60s 内只打一条（防刷屏，M160）


def _load_priority_config() -> dict:
    """加载 WiFi 优先级配置，优先读 JSON 文件，fallback 默认值"""
    try:
        if os.path.exists(SMART_SWITCH_PRIORITY_CONFIG):
            with open(SMART_SWITCH_PRIORITY_CONFIG, "r") as f:
                cfg = json.load(f)
                if isinstance(cfg, dict) and cfg:
                    # 确保值是 int
                    return {k: int(v) for k, v in cfg.items()}
    except Exception:
        pass
    return DEFAULT_WIFI_PRIORITY.copy()


class WifiSmartSwitch:
    """WiFi 智能切换引擎
    - 定期检测网络连通性（quick_check）
    - 按优先级自动切换到最优 WiFi（full_check）
    - 冷却机制、失败计数、锁文件防止并发
    """

    _stream_handler_attached = False
    # M170：reason 日志去重（(code, ssid) → 上次打印时刻）。类属性，跨实例共用。
    _reason_last = {}

    def __init__(self, log_to_file: bool = True):
        self.priority = self._load_nm_priorities() or _load_priority_config()
        self._setup_logging(log_to_file)

    def _setup_logging(self, to_file: bool):
        import logging
        self.log = logging.getLogger("WifiSmartSwitch")
        self.log.setLevel(logging.INFO)
        self.log.handlers.clear()
        fmt = logging.Formatter("%(asctime)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        if to_file:
            try:
                fh = logging.FileHandler(SMART_SWITCH_LOG_FILE)
                fh.setFormatter(fmt)
                self.log.addHandler(fh)
            except Exception:
                pass
        # StreamHandler 只附加一次（防止同进程多次实例化时日志翻倍）
        if not WifiSmartSwitch._stream_handler_attached:
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            self.log.addHandler(sh)
            WifiSmartSwitch._stream_handler_attached = True
        # v0.3.1.59.1（P1-2）：上面的 handlers.clear() 会清掉模块导入时挂的
        # SD 卡持久 handler → 每实例化一次就会丢一次取证。这里补挂（幂等）。
        _attach_persistent_handler(self.log)

    # ── 锁机制 ──

    def _acquire_lock(self) -> bool:
        """获取 PID 锁文件，防止并发执行"""
        try:
            if os.path.exists(SMART_SWITCH_LOCK_FILE):
                with open(SMART_SWITCH_LOCK_FILE, "r") as f:
                    old_pid = f.read().strip()
                if old_pid:
                    try:
                        os.kill(int(old_pid), 0)
                        self.log.info("脚本已在运行 (PID: %s)，退出", old_pid)
                        return False
                    except (OSError, ValueError):
                        os.remove(SMART_SWITCH_LOCK_FILE)
            with open(SMART_SWITCH_LOCK_FILE, "w") as f:
                f.write(str(os.getpid()))
            return True
        except Exception as e:
            self.log.warning("获取锁失败: %s", e)
            return False

    def _release_lock(self):
        try:
            if os.path.exists(SMART_SWITCH_LOCK_FILE):
                os.remove(SMART_SWITCH_LOCK_FILE)
        except Exception:
            pass

    # ── 优先级 ──

    def _load_nm_priorities(self) -> dict:
        """读取 NM 各连接的 autoconnect-priority（/wifi 页面写入的权威值），
        按 SSID 返回。非 WiFi 连接（SSID 为 "--"）跳过。
        失败返回空 dict（调用方回退 wifi_priority.json / 默认表）。"""
        try:
            r = subprocess.run(
                ["nmcli", "-t", "-f", "NAME,AUTOCONNECT-PRIORITY", "connection", "show"],
                capture_output=True, text=True, timeout=8,
            )
            if r.returncode != 0:
                return {}
            result: dict = {}
            for line in r.stdout.splitlines():
                if ":" not in line:
                    continue
                name, _, prio = line.rpartition(":")
                if not name or not prio.strip().lstrip("-").isdigit():
                    continue
                r2 = subprocess.run(
                    ["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", name],
                    capture_output=True, text=True, timeout=5,
                )
                ssid = r2.stdout.strip().replace("\\:", ":") if r2.returncode == 0 else ""
                if not ssid or ssid == "--":
                    continue
                # 同一 SSID 多 profile（如 "C12345" 与 "C12345 2"）→ 取最高优先级
                result[ssid] = max(result.get(ssid, 0), int(prio))
            return result
        except Exception:
            return {}

    def get_priority(self, ssid: str) -> int:
        """获取指定 SSID 的优先级（未配置的返回 0）"""
        return self.priority.get(ssid, 0)

    def reload_priority(self):
        """重新加载优先级配置（供 Web UI 修改后调用）"""
        self.priority = self._load_nm_priorities() or _load_priority_config()

    # ── 网络检测 ──

    def _get_current_ssid(self) -> str:
        """获取当前连接的 WiFi SSID（空字符串表示未连接）"""
        try:
            # 方法 1: nmcli device status
            r = subprocess.run(
                ["nmcli", "-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    if line.startswith("wlan0:connected:"):
                        con_name = line.split(":")[2].strip()
                        # M69: NM 连接名 ≠ SSID（如 profile "WiFi-YL-MIFI-000500" 的 SSID 是
                        # "YL-MIFI-000500"），不解析会导致同网跳过失效、优先级比较出 0 vs 150 幻觉，
                        # 每 10 分钟对同一 SSID 断开重连（单日 31 次断连的根因）
                        try:
                            r_ssid = subprocess.run(
                                ["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", con_name],
                                capture_output=True, text=True, timeout=5,
                            )
                            if r_ssid.returncode == 0:
                                ssid = r_ssid.stdout.strip().replace("\\:", ":")
                                if ssid and ssid != "--":
                                    return ssid
                        except Exception:
                            pass
                        return con_name  # 解析失败退回连接名（旧行为）

            # 方法 2: nmcli device wifi (当前活跃)
            r2 = subprocess.run(
                ["nmcli", "-t", "-f", "SSID,ACTIVE", "device", "wifi"],
                capture_output=True, text=True, timeout=5,
            )
            if r2.returncode == 0:
                for line in r2.stdout.splitlines():
                    if line.endswith(":yes"):
                        return line.rsplit(":", 1)[0].strip()

            # 方法 3: iwgetid
            r3 = subprocess.run(
                ["iwgetid", "-r"], capture_output=True, text=True, timeout=5,
            )
            if r3.returncode == 0 and r3.stdout.strip():
                return r3.stdout.strip()
        except Exception:
            pass
        return ""

    def _wifi_associated(self) -> bool:
        """检查 wlan0 是否已关联并拿到 IPv4 地址。

        用于避免 Tailscale(tailscale0)/以太网等其它接口仍可通时，误判"WiFi 正常"，
        导致断网后既不重连也不开启 AP。探测失败时返回 True，回退到纯 ping 判定，避免误伤。
        """
        try:
            r = subprocess.run(
                ["ip", "-4", "addr", "show", "dev", "wlan0"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode != 0:
                return False
            return re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)", r.stdout) is not None
        except Exception:
            return True

    def _check_connectivity(self) -> bool:
        """并行 ping 3 个目标，任一成功即视为网络正常"""
        from subprocess import Popen, DEVNULL

        # WiFi 关联性前置检查：wlan0 无 IP 时直接判为断网（见 _wifi_associated 说明）
        if not self._wifi_associated():
            return False

        processes = []
        for target in CONNECTIVITY_TARGETS:
            try:
                p = Popen(
                    ["ping", "-c", "2", "-W", "3", target],
                    stdout=DEVNULL, stderr=DEVNULL,
                )
                processes.append(p)
            except Exception:
                continue

        if not processes:
            return False

        # 等待任一成功（最多等 6 秒）
        deadline = time.time() + 6
        success = False
        while time.time() < deadline:
            for p in processes[:]:
                if p.poll() is not None:
                    if p.returncode == 0:
                        success = True
                    processes.remove(p)
            if success:
                break
            if not processes:
                break
            time.sleep(0.2)

        # 清理残留进程
        for p in processes:
            try:
                p.kill()
                p.wait()
            except Exception:
                pass

        return success

    # ── 扫描 ──

    def _scan_available(self) -> tuple:
        """扫描可用 WiFi，仅返回优先级列表中的网络，按优先级降序排列。

        v0.3.1.101 / M170：改为返回 `(results, diag)`。此前「扫描里没有」与
        「扫到了但优先级为 0 被过滤」都表现为空列表，日志只能打一句
        「白名单网络均不可见」—— 2026-12-14 实测同一时刻 `nmcli` 明明看得见
        C12345(97%)/189-AP(67%)，却 54 次判「不可见」，无法定位是哪一种。
        diag 里分别留下 seen（扫到的全部 SSID）/ prio_zero / low_signal。
        """
        diag = {"seen": [], "prio_zero": [], "low_signal": [], "error": ""}
        try:
            # 触发扫描
            r_scan = subprocess.run(
                ["sudo", "-n", "nmcli", "dev", "wifi", "rescan"],
                capture_output=True, text=True, timeout=8,
            )
            if r_scan.returncode != 0:
                diag["error"] = "rescan rc=%d" % r_scan.returncode
                self.log.debug("rescan 失败 (可能无 sudo 免密): %s",
                               r_scan.stderr.strip()[:120])
            time.sleep(1)

            r = subprocess.run(
                ["nmcli", "-t", "-f", "SSID,SIGNAL", "device", "wifi", "list"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode != 0:
                diag["error"] = "list rc=%d" % r.returncode
                return [], diag

            results: list = []
            seen: set = set()
            for line in r.stdout.splitlines():
                # 处理含冒号的 SSID
                parts = line.rsplit(":", 1)
                if len(parts) < 2:
                    continue
                ssid = parts[0].replace("\\:", ":").strip()
                signal_str = parts[1].strip()

                if not ssid or ssid in seen:
                    continue
                seen.add(ssid)
                diag["seen"].append(ssid)

                try:
                    signal = int(signal_str)
                except ValueError:
                    signal = 0

                prio = self.get_priority(ssid)
                if prio > 0:
                    if signal < SIGNAL_THRESHOLD_DBM:
                        diag["low_signal"].append("%s=%d" % (ssid, signal))
                    results.append({"ssid": ssid, "signal": signal, "priority": prio})
                else:
                    # 扫到了却没进优先级表 → 被过滤（**不是**"不可见"）
                    diag["prio_zero"].append("%s=%d" % (ssid, signal))

            # 先按优先级降序，再按信号降序
            results.sort(key=lambda x: (-x["priority"], -x["signal"]))
            return results, diag
        except Exception as e:                       # noqa: BLE001
            diag["error"] = str(e)[:120]
            return [], diag

    # ── 切换 ──

    def _can_switch(self) -> bool:
        """检查是否超过冷却时间"""
        try:
            if os.path.exists(SMART_SWITCH_STATE_FILE):
                with open(SMART_SWITCH_STATE_FILE, "r") as f:
                    last_ts = int(f.read().strip())
                if int(time.time()) - last_ts < SWITCH_COOLDOWN_SEC:
                    return False
        except Exception:
            pass
        return True

    def _save_switch_time(self):
        try:
            with open(SMART_SWITCH_STATE_FILE, "w") as f:
                f.write(str(int(time.time())))
        except Exception:
            pass

    def _switch_to(self, ssid: str, force: bool = False,
                   verify: bool = True, retries: int = MAX_CONNECT_RETRIES) -> bool:
        """切换到指定 WiFi（优先 5GHz），返回是否**真正可用**。

        v0.3.1.60（10-03 R2）：force=True 供「断网恢复」路径（full_check 的重连
        分支）使用 —— 此时设备已无上行网络，切换冷却（本意防「两个网络间来回
        抖动切换」）不该否决唯一可连网络，否则会把「能救」误判成「所有网络均
        无法连接」→ 凭空多开一次 AP。前台「切到更优网络」仍走默认 force=False，
        保持 300s 冷却防抖。

        v0.3.1.101 / M170：新增活体验证。`nmcli device wifi connect` 返回 0 只代表
        「关联成功」，不代表「能出网」—— 2026-12-14 17:22:17 切到家庭 WiFi C12345
        记「切换成功」，8 分钟后自己断开、期间 13 条连接超时，等于白断一次网并触发
        看门狗一条恢复推送。`verify=True` 时切换后必须过 `_check_connectivity()`，
        不通则回滚到切换前那个 SSID 并写入失败记忆（TTL 30 分钟）。
        `verify=False` **仅供回滚自身**使用，禁止递归验证。
        """
        if not self._can_switch():
            if not force:
                self.log.info("切换冷却中，跳过切换到 %s", ssid)
                return False
            # 恢复路径强制切换：打印以留取证（区分「冷却否决」vs「强制绕过」）
            self.log.info("恢复路径强制切换（绕过切换冷却）: %s", ssid)

        # 先记下"切之前是谁"，供验证失败时回滚（只取一次，下面复用）
        prev_ssid = self._get_current_ssid()

        # 5GHz 优先：扫描同名 SSID 的最佳 BSSID
        best_bssid = _pick_best_bssid(ssid)
        if best_bssid:
            self.log.info("5GHz优先: %s → BSSID %s", ssid, best_bssid)

        self.log.info("正在切换到WiFi: %s", ssid)

        # 🔧 检查是否已连接目标 SSID，避免不必要的断连
        # 原代码误用未定义的 get_current_wifi_ssid()，会抛 NameError 导致整个
        # 重连链路崩溃（这正是"断网后无法自动重连"的直接根因）。
        if prev_ssid and prev_ssid == ssid:
            # 已关联到目标 SSID，但若连通性仍异常（典型场景：车机热点网段变更后，
            # wlan0 仍在 L2 关联，却持有旧子网的 IP/默认路由，L3 不通），
            # 直接跳过会导致 DHCP 租约与默认路由永不刷新 → 永远无法真正恢复联网。
            # 此时必须强制重连以刷新 DHCP，不能跳过。
            if self._check_connectivity():
                self.log.info("已在目标网络 %s 且连通正常，跳过切换", ssid)
                self._save_switch_time()
                return True
            self.log.info("已关联 %s 但连通异常（疑似网段变更/旧租约），强制重连刷新 DHCP", ssid)

        # 断开当前连接
        try:
            subprocess.run(
                ["sudo", "-n", "nmcli", "device", "disconnect", "wlan0"],
                capture_output=True, timeout=5,
            )
        except Exception:
            pass
        time.sleep(CONNECT_WAIT_SEC)

        # 尝试连接，最多 3 次
        for attempt in range(1, max(1, int(retries)) + 1):
            try:
                cmd = ["sudo", "-n", "nmcli", "device", "wifi", "connect", ssid]
                if best_bssid:
                    cmd.extend(["bssid", best_bssid])
                r = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=20,
                )
                if r.returncode == 0:
                    if verify and not self._verify_after_switch(ssid):
                        self._remember_bad_ssid(ssid)
                        self.log.warning(
                            "切换后无外网: %s（关联成功但验证失败，attempt=%d）→ 记失败记忆 %ds",
                            ssid, attempt, BAD_SSID_TTL_SEC)
                        if prev_ssid and prev_ssid != ssid:
                            self.log.warning("回滚到切换前网络: %s", prev_ssid)
                            if self._switch_to(prev_ssid, force=True, verify=False, retries=1):
                                self._record_reason("rollback", ssid=ssid, back=prev_ssid)
                                return False
                        # 回滚失败/无路可退：交给调用方继续走既有恢复链（AP fallback 等），
                        # 这里**不能**假装成功，否则"无外网"会被当成"已恢复"。
                        self._record_reason("rollback_failed", ssid=ssid,
                                            prev=prev_ssid or "-")
                        return False
                    self.log.info("切换成功: %s（%s）", ssid,
                                  "已验证外网" if verify else "未验证/回滚路径")
                    if verify:
                        self._clear_bad_ssid(ssid)   # 真通了就撤销黑名单，不等 TTL
                    self._save_switch_time()
                    return True
            except Exception:
                pass
            if attempt < max(1, int(retries)):
                time.sleep(CONNECT_WAIT_SEC)

        self.log.info("切换失败: %s", ssid)
        return False

    # ── 活体验证 / 失败记忆 / 车态闸（v0.3.1.101 / M170）────────────

    def _verify_after_switch(self, ssid: str) -> bool:
        """切换后验证「能出网」，总时长受 SWITCH_VERIFY_WINDOW_SEC 约束。

        每轮复用 `_check_connectivity()`（内部 3 目标并行 ping，自带 ~6s 上限），
        所以最长约 2 轮 × 6s，且第二轮仅在还剩时间时才跑。单次调用方是 oneshot
        timer（`wifi-full-check.service`，TimeoutStartSec=180），不能无限等。

        先等 `wlan0` 拿到 IPv4（关联后 DHCP 通常 1~3s）：不等就 ping，会把
        「DHCP 还没回来」误判成「这个网没外网」→ 把好网拉黑并回滚（自伤）。
        """
        # 等关联 + DHCP：用满整个验证窗口（500ms 一轮）。AIC8800 上 WPA2 握手后
        # DHCP 常见 2~6s，原来只等 4s，会把"还没拿到 IP"误判成"这个网没外网"
        # → 把本来能用的网拉黑 30 分钟并回滚（交叉审查实测复现：6s 拿到 IP 的好网
        # 在 5.0s 被判死）。
        deadline = time.time() + SWITCH_VERIFY_WINDOW_SEC
        while time.time() < deadline:
            if self._wifi_associated():
                break
            time.sleep(0.5)
        for i in range(SWITCH_VERIFY_TRIES):
            if self._check_connectivity():
                return True
            if i + 1 < SWITCH_VERIFY_TRIES and time.time() < deadline:
                time.sleep(1)
        self._record_reason("verify_fail", ssid=ssid)
        return False

    def _bad_ssids(self) -> dict:
        """读失败记忆 `{ssid: 失败时刻}`，自动丢弃过期项。

        文件损坏/不可读一律按空处理（最坏是多试一次，**不能**反过来把设备卡死）。
        """
        try:
            with open(BAD_SSID_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as e:                       # noqa: BLE001
            self.log.warning("失败记忆不可解析（按空处理）: %s", e)
            return {}
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        out = {}
        for k, v in raw.items():
            if isinstance(v, (int, float)) and now - float(v) < BAD_SSID_TTL_SEC:
                out[str(k)] = float(v)
        return out

    def _remember_bad_ssid(self, ssid: str) -> None:
        """写入失败记忆（原子写 + 条数上限 + TTL）。"""
        data = self._bad_ssids()
        data[ssid] = time.time()
        if len(data) > BAD_SSID_MAX:
            data = dict(sorted(data.items(), key=lambda kv: kv[1])[-BAD_SSID_MAX:])
        d = os.path.dirname(BAD_SSID_FILE) or "/var/run"
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".badssid-", dir=d)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, BAD_SSID_FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:                       # noqa: BLE001
            # 写不进去不影响本次回滚，只影响"下次别再试它"
            self.log.warning("失败记忆写入失败（不阻止切换）: %s", e)

    def _clear_bad_ssid(self, ssid: str) -> None:
        """切换验证通过 → 撤销该 SSID 的失败记忆（一次误判不必等满 30 分钟）。"""
        if not os.path.exists(BAD_SSID_FILE):
            return
        data = self._bad_ssids()
        if data.pop(ssid, None) is None:
            return
        d = os.path.dirname(BAD_SSID_FILE) or "/var/run"
        try:
            fd, tmp = tempfile.mkstemp(prefix=".badssid-", dir=d)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, BAD_SSID_FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:                       # noqa: BLE001
            self.log.warning("失败记忆撤销失败（不影响本次切换）: %s", e)

    def _vehicle_driving(self) -> tuple:
        """车在行驶？返回 (是否行驶, 说明)。

        行驶中禁止**主动**切换 WiFi（导航/哨兵会因切网反复断）；但"已经断网"的
        恢复路径不拦（此时没有可用连接可破坏）。判据与 hardware_watchdog 同口径：
        guard 快照 mtime 与 age_s 双校验，任一过期即视为车态未知（放行/不拦）。
        """
        try:
            if time.time() - os.path.getmtime(GUARD_STATUS_FILE_WIFI) > 600:
                return False, "guard 快照过期（mtime），车态未知"
            with open(GUARD_STATUS_FILE_WIFI, "r", encoding="utf-8") as f:
                snap = json.load(f)
        except FileNotFoundError:
            return False, "guard 快照不存在，车态未知"
        except Exception as e:                       # noqa: BLE001
            return False, "guard 快照不可读（%s），车态未知" % str(e)[:60]
        v = snap.get("vehicle") if isinstance(snap.get("vehicle"), dict) else {}
        age = v.get("age_s")
        if not isinstance(age, (int, float)) or age > 600:
            return False, "guard 车态过期（age_s=%s），车态未知" % age
        if str(v.get("state") or "").strip().lower() == "driving":
            return True, "车在行驶（state=driving）"
        sp = v.get("speed")
        if isinstance(sp, (int, float)) and sp > DRIVING_SPEED_KMH:
            return True, "车在行驶（speed=%s）" % sp
        return False, ""

    def _record_reason(self, code: str, **kv) -> None:
        """统一 reason 日志（`reason=<code> k=v`），60s 内同码同 SSID 只打一条。

        M160 教训：这些日志在 2min/5min 的 timer 里高频出现，不加去重会刷屏。
        """
        key = (code, str(kv.get("ssid", "")))
        now = time.time()
        last = WifiSmartSwitch._reason_last.get(key, 0)
        if now - last < REASON_LOG_WINDOW_SEC:
            return
        WifiSmartSwitch._reason_last[key] = now
        extra = " ".join("%s=%s" % (k, v) for k, v in kv.items() if v not in (None, ""))
        self.log.info("reason=%s%s", code, (" " + extra) if extra else "")

    # ── 快速检测 ──

    # ── 网络自愈阶梯（v0.3.1.91）──────────────────────────────
    def _recovery_stage(self) -> int:
        """已执行到第几档（0=未执行）。文件在 /var/run（tmpfs），重启自动清零。"""
        try:
            with open(RECOVERY_STAGE_FILE, "r") as f:
                return int(f.read().strip() or 0)
        except Exception:
            return 0

    def _set_recovery_stage(self, n: int) -> None:
        try:
            with open(RECOVERY_STAGE_FILE, "w") as f:
                f.write(str(n))
        except Exception:
            pass

    def _escalate_recovery(self, count: int) -> None:
        """连续不通时按阶梯升级恢复手段（每档只执行一次，联网后整体复位）。

        2026-11-15 实证：10:44-12:50 期间「nmcli 重连 + 强制刷 DHCP」重复 61 次
        全部无效，最终靠整车下电（A7Z 断电）恢复 —— 原实现**没有任何升级路径**。

        阶梯：
          ① count≥5  ：重建网络栈（`nmcli networking off/on`）
          ② count≥10 ：卸载并重载无线驱动 `aic8800_fdrv`（「关联成功但 L3 不通」的靶心）
          ③ count≥15 ：写 usb_guard 的重启请求，交给看门狗硬复位（2h 限流）

        **不用 `systemctl restart NetworkManager`**：M53 实证会打断 AP+STA 并发，
        把「没网」升级成「连 AP 都没了」，现场排障入口一起消失。
        """
        stage = self._recovery_stage()
        if count < RECOVERY_STAGE_COUNTS[0] or stage >= 3:
            return
        try:
            if count >= RECOVERY_STAGE_COUNTS[2] and stage < 3:
                self.log.warning("网络连续失败 %d 次，阶梯用尽 → 请求看门狗重启设备", count)
                if self._request_reboot(count):
                    self._set_recovery_stage(3)
                return
            if count >= RECOVERY_STAGE_COUNTS[1] and stage < 2:
                self.log.warning("网络连续失败 %d 次 → 重载无线驱动 %s",
                                 count, WIFI_DRIVER_MODULE)
                ok = self._reload_wifi_driver()
                self._set_recovery_stage(2 if ok else 1)
                return
            if count >= RECOVERY_STAGE_COUNTS[0] and stage < 1:
                self.log.warning("网络连续失败 %d 次 → 重建网络栈（nmcli networking off/on）",
                                 count)
                self._rebuild_network_stack()
                self._set_recovery_stage(1)
        except Exception as e:
            self.log.error("恢复阶梯执行异常（不影响主流程）: %s", e)

    def _rebuild_network_stack(self) -> None:
        """第①档：让 NetworkManager 重建所有连接（不动 NM 进程，见 M53）。"""
        for cmd in (["sudo", "-n", "nmcli", "networking", "off"],
                    ["sudo", "-n", "nmcli", "networking", "on"]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
                if r.returncode != 0:
                    self.log.warning("%s 返回 %d: %s", " ".join(cmd[-2:]),
                                     r.returncode, (r.stderr or "").strip()[:160])
            except Exception as e:
                self.log.warning("执行 %s 失败: %s", " ".join(cmd[-2:]), e)
            time.sleep(5)

    def _reload_wifi_driver(self) -> bool:
        """第②档：卸载/重载 aic8800_fdrv。返回是否成功（失败不升级档位，下轮重试）。"""
        try:
            r = subprocess.run(["sudo", "-n", "modprobe", "-r", WIFI_DRIVER_MODULE],
                               capture_output=True, text=True, timeout=40)
            if r.returncode != 0:
                self.log.warning("卸载 %s 失败（可能仍被占用），下轮再试: %s",
                                 WIFI_DRIVER_MODULE, (r.stderr or "").strip()[:200])
                return False
            time.sleep(2)
            r2 = subprocess.run(["sudo", "-n", "modprobe", WIFI_DRIVER_MODULE],
                                capture_output=True, text=True, timeout=40)
            if r2.returncode != 0:
                # 驱动没加载回来 = 彻底没网，比原来更糟，必须显式喊出来
                self.log.error("重载 %s 失败，设备可能已无 WiFi，请人工介入: %s",
                               WIFI_DRIVER_MODULE, (r2.stderr or "").strip()[:200])
                return False
            time.sleep(3)
            self.log.info("无线驱动 %s 已重载", WIFI_DRIVER_MODULE)
            return True
        except Exception as e:
            self.log.error("重载驱动异常: %s", e)
            return False

    def _request_reboot(self, count: int) -> bool:
        """第③档：写重启请求（复用 M80 通道，由 hardware_watchdog 消费）。"""
        now = time.time()
        try:
            if os.path.exists(RECOVERY_REBOOT_STAMP):
                with open(RECOVERY_REBOOT_STAMP, "r") as f:
                    last = float(f.read().strip() or 0)
                if now - last < RECOVERY_REBOOT_COOLDOWN_SEC:
                    self.log.info("重启请求限流中（剩余 %d 分钟），本轮跳过",
                                  int((RECOVERY_REBOOT_COOLDOWN_SEC - (now - last)) / 60))
                    return False
        except Exception:
            pass
        try:
            _write_json_atomic(WIFI_REBOOT_REQUEST_FILE, {
                "requested_at": now,
                "requested_at_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                "reason": "wifi_service: 连续 %d 次自愈失败，阶梯已用尽" % count,
                "detail": "nmcli 重连/刷 DHCP、网络栈重建、驱动重载均无效",
            })
        except Exception as e:
            self.log.error("写重启请求失败: %s", e)
            return False
        try:
            with open(RECOVERY_REBOOT_STAMP, "w") as f:
                f.write(str(now))
        except Exception:
            pass
        self.log.critical("已写入重启请求（%s），等待看门狗复位", WIFI_REBOOT_REQUEST_FILE)
        return True

    def quick_check(self) -> None:
        """快速网络连通性检测，连续失败 2 次触发完整检查"""
        self.log.info("开始快速检测...")

        # v0.3.1.54: dnsmasq failed 自愈（9-8 实锤：断电残留 ap.conf → 开机
        # dnsmasq failed 且无任何重试 → AP 起来 DHCP/DNS 死、页面打不开）
        try:
            if os.path.exists(DNSMASQ_AP_CONF):
                _dns_st = subprocess.run(
                    ["systemctl", "is-active", "dnsmasq"],
                    capture_output=True, text=True, timeout=5,
                )
                if _dns_st.returncode != 0 and _dns_st.stdout.strip() == "failed":
                    self.log.warning("检测到 dnsmasq failed + ap.conf 残留，reset-failed 并重启")
                    subprocess.run(
                        ["sudo", "-n", "systemctl", "reset-failed", "dnsmasq"],
                        capture_output=True, timeout=5,
                    )
                    subprocess.run(
                        ["sudo", "-n", "systemctl", "restart", "dnsmasq"],
                        capture_output=True, timeout=10,
                    )
        except Exception as e:
            self.log.warning("dnsmasq failed 自愈异常: %s", e)

        # AP 残留自愈：只清理「hostapd 未运行 + ap.conf 残留」的脏状态，
        # 不强制关闭运行中的 AP（运行中 AP 由网络正常分支负责关闭，避免 fallback 震荡）
        try:
            if get_ap_force_mode() != "force-on":
                ok, msg = _ap_ensure_down(only_cleanup=True)
                if not ok:
                    self.log.warning("AP 残留自愈失败: %s", msg)
        except Exception:
            pass

        # v0.3.1.62（M3）：并发 AP 跟随 STA 信道（单射频必须同信道；
        # STA 漫游/重连换信道 → ap0 需跟随，否则并发失效）。非并发为 no-op。
        try:
            if _use_concurrent():
                _sync_ap_channel()
        except Exception:
            pass

        # v0.3.1.31 AP 自愈：AP 运行中按退避周期探测可回连网络
        # （客户端感知：有手机连接时不打断；扫描驱动：确认已知 WiFi 才让出）
        try:
            self._ap_self_heal()
        except Exception:
            pass

        if self._check_connectivity():
            # 网络正常，重置失败计数与恢复阶梯（阶梯必须复位，否则下次故障直接跳高档）
            try:
                for _f in (SMART_SWITCH_FAILURE_COUNT_FILE, RECOVERY_STAGE_FILE):
                    if os.path.exists(_f):
                        os.remove(_f)
            except Exception:
                pass
            self.log.info("网络正常")

            # 确保 AP 处于关闭状态（幂等自愈：hostapd 运行中则完整关闭，
            # 仅配置残留则清理 ap.conf + 停 dnsmasq，防止干扰 station 模式）
            # v0.3.1.62：**并发模式下不走这条"一刀切"关闭** —— 并发时 wlan0 恒为
            # STA、网络恒"正常"，此路径会每 2min 无条件关掉 AP（含手动开的）。
            # 改由 _ap_self_heal 关闭（它已按方案 B 处理：仅 fallback AP、STA 恢复
            # 且无客户端时才关）。非并发（legacy）保持原行为。
            try:
                force_mode = get_ap_force_mode()
                if force_mode != "force-on" and not _use_concurrent():
                    ok, msg = _ap_ensure_down()
                    if not ok:
                        self.log.warning("AP 关闭/清理失败: %s", msg)
            except Exception:
                pass

            return

        # 网络不通，累加失败计数
        count = 0
        try:
            if os.path.exists(SMART_SWITCH_FAILURE_COUNT_FILE):
                with open(SMART_SWITCH_FAILURE_COUNT_FILE, "r") as f:
                    count = int(f.read().strip())
        except Exception:
            pass

        count += 1
        try:
            with open(SMART_SWITCH_FAILURE_COUNT_FILE, "w") as f:
                f.write(str(count))
        except Exception:
            pass

        self.log.info("网络不通 (失败 %d 次)", count)

        if count >= 2:
            self.log.info("连续失败，触发完整检测")
            self.full_check()

        # ★ 恢复阶梯（v0.3.1.91）放在 full_check **之后**：
        #   先让常规「切回最佳网络」跑完整一轮，再升级手段。
        #   放在前面会让 modprobe -r 与同轮的 nmcli 重连互相干扰（wlan0 正在重建，
        #   扫描/关联必然失败，日志会被一串假失败刷满）。
        self._escalate_recovery(count)

    # ── 完整检测 ──

    def full_check(self) -> None:
        """完整 WiFi 检测与优化切换"""
        self.log.info("开始完整检测...")

        # v0.3.1.31 AP 模式降频：hostapd 运行中且距启动 <15min → 跳过本轮
        # 全量探测（减少子进程风暴，8-28 僵死叠加因素）。启动 >15min 后允许
        # 周期重试，网络恢复则回连退出 AP，由 quick_check 正常分支负责关闭。
        try:
            r_hap = subprocess.run(
                ["systemctl", "is-active", "hostapd"],
                capture_output=True, text=True, timeout=5,
            )
            if r_hap.stdout.strip() == "active" and not _ap_grace_period_elapsed():
                self.log.info("AP 运行中且距启动 <15min（降频窗口），跳过本轮全量探测")
                return
        except Exception:
            pass

        cur_ssid = self._get_current_ssid()
        is_connected = self._check_connectivity()
        cur_priority = self.get_priority(cur_ssid) if cur_ssid else 0

        # M69: 位置联动——在家时只在家庭白名单内选网（按页面优先级排序），
        # 防止无外网的车载热点在家抢占连接、导致推送反复失败
        loc_state, loc_age = self._read_location_state()
        at_home = loc_state == "home" and loc_age < LOCATION_STATE_MAX_AGE_SEC
        home_allowed = self._get_home_allowed() if at_home else set()
        if at_home:
            self.log.info("位置判定: 在家（%d 秒前），家庭白名单: %s", loc_age, sorted(home_allowed))

        if is_connected:
            self.log.info("当前连接: %s (优先级: %d)", cur_ssid or "未知", cur_priority)

            # M170（用户定策）：行驶中禁止**主动**切换 —— 导航/哨兵会因切网反复断。
            # 只拦"当前已能上网"的主动优化；真断网时下面的恢复路径不受影响。
            driving, drive_why = self._vehicle_driving()
            if driving:
                self.log.info("车在行驶，跳过主动切换（reason=driving）: %s", drive_why)
                self._record_reason("driving", ssid=cur_ssid or "-")
                self.log.info("完整检测完成")
                return

            # 扫描可用 WiFi（M170：带 diag ——「扫描里没有」与「被优先级过滤」必须能分开）
            available, diag = self._scan_available()
            bad = self._bad_ssids()
            for net in available:
                if at_home and net["ssid"] not in home_allowed:
                    self.log.info("在家，跳过非家庭网络: %s", net["ssid"])
                    continue
                ssid = net["ssid"]
                signal = net["signal"]
                net_priority = net["priority"]

                if ssid in bad:
                    # M170：验证失败过的网络，TTL 内不再当选目标（冷静期）
                    self._record_reason("bad_ssid", ssid=ssid,
                                        age=int(time.time() - bad[ssid]))
                    continue

                if net_priority > cur_priority and signal >= SIGNAL_THRESHOLD_DBM:
                    self.log.info(
                        "发现更优网络: %s (优先级: %d, 信号: %d%%)",
                        ssid, net_priority, signal,
                    )
                    if self._switch_to(ssid):
                        return  # 切换成功（且已验外网），退出

            if at_home and cur_ssid not in home_allowed:
                # 在家但连着非白名单网络 → 切到白名单内最优可见网络。
                # 白名单身份优先于页面优先级数值（YL=600 > C12345=500，
                # 但在家时 YL 无外网必须让位）；页面优先级仅用于白名单内部排序。
                allowed_nets = [n for n in available
                                if n["ssid"] in home_allowed
                                and n["signal"] >= SIGNAL_THRESHOLD_DBM
                                and n["ssid"] not in bad]
                if allowed_nets:
                    best = allowed_nets[0]  # _scan_available 已按 (-优先级, -信号) 排序
                    self.log.info("在家纠正: 非白名单 %s → 白名单最优 %s (优先级 %d)",
                                  cur_ssid, best["ssid"], best["priority"])
                    if self._switch_to(best["ssid"]):
                        return
                    # 被活体验证否决（已回滚 + 已记失败记忆）→ 本轮不再折腾，下轮自动跳过它
                    self._record_reason("correct_rejected", ssid=best["ssid"])
                else:
                    # M170 / M69 收口：白名单不可用或不可信时**只豁免「保持现状」**，
                    # 不再像旧实现那样静默回落到全表（2026-12-14 17:32 就是这样在
                    # 「在家」状态下切到非白名单热点的）。当前网络若也不通，才允许全表重连。
                    self.log.warning(
                        "M69 豁免：白名单均不可用/不可信（reason=m69_exempt），保持当前连接 %s"
                        "（扫到网络 %d 个，其中白名单可见 %d 个，优先级被过滤 %d 个，"
                        "信号不足 %d 个，失败记忆 %d 个%s）",
                        cur_ssid, len(diag["seen"]),
                        len([s for s in diag["seen"] if s in home_allowed]),
                        len(diag["prio_zero"]), len(diag["low_signal"]), len(bad),
                        ("，扫描异常: " + diag["error"]) if diag["error"] else "")
                    self._record_reason("m69_exempt", ssid=cur_ssid or "-",
                                        seen=len(diag["seen"]),
                                        prio0=len(diag["prio_zero"]),
                                        low=len(diag["low_signal"]))
                    # 不在「当前已连上」的分支里新开「回落全表」的口子（交叉审查指出：
                    # 旧实现这段本来就只保持现状，17:32 那次回落来自「已断开」分支）。
                    # 当前网络若真的不通，下一轮 `is_connected` 自会为 False → 走正常
                    # 恢复链；用一次 6s 探测的瞬时结果去改道，风险大于收益。
                    self.log.info("完整检测完成")
                    return
            else:
                self.log.info("未找到更优网络")

        else:
            self.log.info("网络连接异常，尝试重连...")
            self._recover_network(at_home, home_allowed)

        self.log.info("完整检测完成")

    def _recover_network(self, at_home: bool, home_allowed: set) -> None:
        """断网恢复：白名单优先 → 全表 → 已保存连接 → AP fallback。

        v0.3.1.101 / M170：从 `full_check` 的 else 分支原样抽出，供「M69 收口」
        （在家白名单不可信、且当前网络也不通）复用同一套恢复链，避免两份实现漂移。
        """
        available, _diag = self._scan_available()
        reconnected = False

        # M69: 在家时重连只尝试白名单网络
        if at_home:
            allowed = [n for n in available if n["ssid"] in home_allowed]
            if allowed:
                available = allowed
            else:
                self.log.info("在家但白名单网络不可见，保持完整重连流程")
        for net in available:
            ssid = net["ssid"]
            signal = net["signal"]

            # 恢复路径**不跳过**失败记忆里的网络：此刻已经断网，宁可再试一次
            # （失败记忆只用于"主动优化"不把设备往已知坏网里带）
            if signal >= SIGNAL_THRESHOLD_DBM:
                self.log.info("尝试连接: %s (信号: %d%%)", ssid, signal)
                # 恢复路径**不因"无外网"回滚/记黑名单**：这时很可能整条上行都断
                # （蜂窝/家里宽带都在故障），回滚无处可去，还会把唯一能关联的网络
                # 拉黑 30 分钟；更关键的是旧行为里"已关联"就算恢复 → 不开 AP，
                # 若改成"无外网=失败"会在整网故障时平白多开一个热点。所以：
                # 关联成功即算恢复，是否真的通了交给 `_net_watch` 判死与处置。
                if self._switch_to(ssid, force=True, verify=False):   # v0.3.1.60 R2：绕过冷却
                    reconnected = True
                    if not self._verify_after_switch(ssid):
                        self.log.warning("已关联 %s 但探测无外网（不启动 AP，交由看门狗判死）", ssid)
                    break

        # 优先级列表中无可连接网络 → 尝试所有 NetworkManager 已保存的网络
        # （此处**不再**跳过失败记忆里的网络：已经无路可走，宁可再试一次）
        if not reconnected and not available:
            self.log.info("优先级列表无可连接网络，尝试所有 NM 已保存连接...")
            saved = self._get_saved_connections()
            for ssid in saved:
                self.log.info("尝试已保存网络: %s", ssid)
                # 同样是恢复路径：关联成功即算恢复，不验证、不回滚、不拉黑
                if self._switch_to(ssid, force=True, verify=False, retries=1):
                    reconnected = True
                    break

        # 所有 WiFi 都无法连接 → 自动启用 AP 热点
        if not reconnected:
            self.log.info("所有网络均无法连接，启动 AP 热点...")
            self._start_ap_fallback()

    def _read_location_state(self):
        """读取 web 位置判定落盘（location_detector 每 30s 刷新）。
        返回 (state, age_seconds)；文件缺失/损坏返回 ("unknown", 极大值)。"""
        try:
            with open(LOCATION_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return str(data.get("state", "unknown")), time.time() - int(data.get("ts", 0))
        except Exception:
            return "unknown", float("inf")

    def _get_home_allowed(self) -> set:
        """家庭白名单 = sentry.json home_wifi_ssids（含 189-AP），兜底 C12345"""
        try:
            with open(SENTRY_CONFIG_FILE_WIFI, "r", encoding="utf-8") as f:
                ssids = json.load(f).get("home_wifi_ssids", []) or []
            return {str(x) for x in ssids} or {"C12345"}
        except Exception:
            return {"C12345"}

    def _get_saved_connections(self) -> list:
        """获取所有 NetworkManager 已保存的 WiFi 连接（排除当前连接）"""
        try:
            cur_ssid = self._get_current_ssid()
            r = subprocess.run(
                ["nmcli", "-t", "-f", "TYPE,NAME", "connection"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode != 0:
                return []
            connections = []
            for line in r.stdout.splitlines():
                parts = line.split(":", 1)
                if len(parts) == 2 and parts[0].strip() == "802-11-wireless":
                    name = parts[1].strip()
                    if name and name != cur_ssid:
                        connections.append(name)
            return connections
        except Exception:
            return []

    def _wait_scan_results(self, max_wait: int = 30, interval: int = 3) -> set:
        """轮询 nmcli wifi list 直到出现非空结果（v0.3.1.39 AP 退出修复）。

        AIC8800 从 AP 模式切回 station 后扫描需 10-30s，固定 sleep(5) 常拿到空
        结果 → 误判"无可回连网络"。轮询等待：每 interval 秒查一次，直到非空
        或超时。返回扫描到的 SSID 集合（可能为空=超时仍未扫到）。

        注意：-f SSID 为单列输出，行内容即 SSID（nmcli -t 将 SSID 内特殊字符
        转义，冒号显示为 \\:，需还原）；不做 rsplit 切分（含冒号 SSID 会被截断）。
        子进程 timeout 可能使单窗口略超 max_wait（约 +10s），无碍（多等即多等）。

        Args:
            max_wait: 最长等待秒数
            interval: 轮询间隔秒数
        """
        deadline = time.time() + max_wait
        while time.time() < deadline:
            try:
                r = subprocess.run(
                    ["nmcli", "-t", "-f", "SSID", "device", "wifi", "list"],
                    capture_output=True, text=True, timeout=10,
                )
                scanned = set()
                for line in r.stdout.splitlines():
                    ssid = line.strip().replace("\\:", ":")
                    if ssid:
                        scanned.add(ssid)
                if scanned:
                    return scanned
            except Exception:
                pass
            time.sleep(interval)
        return set()

    def _start_ap_fallback(self) -> None:
        """当所有 WiFi 不可用时自动启用 AP 热点（复用完整 bring-up 流程）"""
        try:
            # v0.3.1.59.1（P1-3）：AP 起/停动作进行中（Web 手动 stop_ap = _ap_bring_down
            # 持 transition 标记）→ 跳过。否则存在竞态：hostapd 已停、但 stop_ap()
            # 尚未写入抑制标记，timer 抢先调本函数会把热点重开 —— 正是用户报告的
            # "点关闭失效、≤2min 热点自己回来"的残留窗口。与 _ap_self_heal/_ap_ensure_down
            # 的 R6 护栏同一设计（transition TTL 120s，覆盖整个 bring-down 过程）。
            if _ap_transition_active():
                self.log.info("AP 起停进行中（手动操作），跳过自动启用")
                return

            force_mode = get_ap_force_mode()
            if force_mode == "force-off":
                self.log.info("AP 强制关闭，跳过自动启用")
                return

            # v0.3.1.59（10-01 事故 R1）：用户手动点「关闭 AP」后的抑制期内不自动重开。
            # 只挡「自动开 AP」，不挡「连 WiFi」——抑制期内仍会正常尝试回连已保存网络。
            _remain = _ap_manual_off_remaining()
            if _remain > 0:
                self.log.info("用户手动关闭 AP 中（抑制剩余约 %d 分钟），跳过自动启用",
                              (_remain + 59) // 60)
                return

            # 检查 hostapd 是否已在运行（v0.3.1.62：用 _ap_is_running，
            # 兼容并发路径的独立 hostapd 实例——否则并发下会误判"未运行"并反复重建 ap0）
            if _ap_is_running():
                self.log.info("AP 已运行")
                return

            self.log.info("正在启动 AP 热点...")
            ok, msg = _ap_bring_up()
            if ok:
                self.log.info("AP 热点已启动 (SSID: %s)", get_ap_config().get("ssid", "TeslaUSB-Setup"))
                # v0.3.1.60（10-03 R1）：新一轮 fallback 起 AP → 退避归初始值。
                # 使自愈首探在静默期（_ap_quiet_period_elapsed, 5min）结束后立即进行，
                # 不再被上一轮累积的大退避（最多 30min）推迟——这正是「切到 AP 后长时间
                # 不回连」的另一半原因。仅本函数（真·全新起 AP）会走到这里；
                # AP 已在运行时在函数上方已 return，不会重置。
                _write_backoff(AP_BACKOFF_INIT)
            else:
                self.log.error("AP 启动失败: %s", msg)
        except Exception as e:
            self.log.error("启动 AP 失败: %s", e)

    def _ap_self_heal(self) -> None:
        """AP 运行中的自愈探测（v0.3.1.31，解决「AP 开了出不来」的核心痛点）。

        流程（客户端感知 + 扫描驱动探测 + 指数退避）：
          1. force-on / hostapd 未运行 / 起停进行中 / 退避期内 → 跳过
          2. 客户端感知：有手机连着 AP → 跳过（配置中的用户不被踢断）
          3. 让出探测：完整 bring_down（恢复 wlan0）→ nmcli rescan（5s）→
             「已知 WiFi（NM 已保存）∩ 扫描结果」→ 有才尝试连接
               - 连上 → AP 保持关闭 ✅（重置退避）
               - 无已知 WiFi / 连接失败 → 立即重启 AP + 退避加倍（2→30min cap）
        """
        try:
            if get_ap_force_mode() == "force-on":
                return
            # ── v0.3.1.62：并发路径自愈（方案 B —— STA 一直在探测，无需"让出"）──
            if _use_concurrent():
                if not _ap_vif_hostapd_running():
                    _clear_ap_client_stuck()
                    return
                if _ap_transition_active():
                    return
                # 手动开启的 AP → 不自动关闭（并发下 STA 恒在线，否则会"一开就关"）。
                # 手动 = 用户明确意图，交回用户控制（用户可显式关闭）。
                if _ap_started_manually():
                    return
                # STA 是否已连上 WiFi（并发下 wlan0 始终是 STA）
                if not self._get_current_ssid():
                    return  # 上游无网 → 保留 AP
                has_clients = _ap_has_clients()
                _write_had_clients(has_clients)
                if has_clients:
                    # 方案 B：有客户端 → 不关、不踢；记 30min 提醒「WiFi 已恢复」
                    _note_ap_client_stuck()
                    self.log.info("AP(并发) WiFi 已恢复，但有客户端连接 → 等其断开再关（不打断）")
                    return
                # 方案 B：无客户端且 WiFi 已恢复 → 立即关 ap0（紧急使命完成）
                _clear_ap_client_stuck()
                self.log.info("AP(并发) WiFi 已恢复且无客户端 → 关闭 ap0（方案 B）")
                ok, msg = _ap_bring_down_concurrent()
                if ok:
                    _write_backoff(AP_BACKOFF_INIT)
                    _record_ap_try()
                else:
                    self.log.warning("AP(并发) 关闭 ap0 失败：%s", msg)
                return
            r = subprocess.run(
                ["systemctl", "is-active", "hostapd"],
                capture_output=True, text=True, timeout=5,
            )
            if r.stdout.strip() != "active":
                # v0.3.1.58(F4)：hostapd 不在运行（如被外部 kill）→ 结束"带客户端持续开启"计时，
                # 避免标记残留导致 SystemMonitor 误报「AP 已持续开启」
                _clear_ap_client_stuck()
                return
            # R6：AP 起停进行中（可能 Web 正在操作）→ 跳过
            if _ap_transition_active():
                return
            # ── 客户端感知（v0.3.1.36 前置：断开事件优先处理）──
            has_clients = _ap_has_clients()
            client_just_left = _read_had_clients() and not has_clients
            _write_had_clients(has_clients)
            if has_clients:
                # 有手机连着 AP → 不打断配置（2C：不记录 try，避免"断开后仍等满退避"）
                # v0.3.1.58(F4)：记录「AP 带客户端持续开启」起始时间，
                # 超 30min 由常驻 Web 进程的 SystemMonitor 推提醒（不踢客户端）
                _note_ap_client_stuck()
                self.log.info("AP 有客户端连接，跳过自愈探测（不打断配置）")
                return
            if client_just_left:
                _clear_ap_client_stuck()  # v0.3.1.58(F4)：客户端断开 → 结束计时
                # 2A：客户端「有→无」断开事件 = 用户配置完成/放弃 → 立即让出回连
                # （跳过宽限期/退避/冷却：bring_down 已含 NM restart+轮询确认 wlan0
                #   connected，依赖 NM 自动连接已保存 WiFi，不调 _switch_to 免冷却干扰）
                self.log.info("AP 客户端已断开，立即让出探测回连 WiFi...")
                ok, msg = _ap_bring_down()
                if ok:
                    _write_backoff(AP_BACKOFF_INIT)   # 成功回连：退避重置
                    _record_ap_try()
                    self.log.info("AP 自愈: 客户端断开后已回连，AP 保持关闭")
                else:
                    # 让出失败（wlan0 未恢复）→ 立即重启 AP 兜底，避免断网
                    # Y2：兜底重启带 manual=True（保持手动语义，宽限期 3min 而非 15min，
                    #     避免问题 2"断开不切回"复发窗口）
                    self.log.warning("AP 自愈: 断开后 bring_down 失败(%s)，重启 AP 兜底", msg)
                    _ap_bring_up(manual=True)
                    _write_backoff(min(_read_backoff() * 2, AP_BACKOFF_MAX))
                    _record_ap_try()
                return
            # ── 常规路径（无客户端、非断开事件）：首探静默 → 冷却 → 退避 ──
            _clear_ap_client_stuck()  # v0.3.1.58(F4)：无客户端 → 计时归零
            # v0.3.1.60（10-03 R1）：原「fallback 15min 整段静默（_ap_grace_period_elapsed）」
            # 改为「降频探测」——首探静默缩到 fallback 5min / 手动 3min，
            # 之后由下方 切换冷却 + 指数退避 + 客户端感知 三重限流继续约束。
            # 背景：15min 内零探测 + 全量扫描也被降频跳过 → 上游 WiFi 恢复了设备也回不去，
            # 用户体感「自动切到 AP 就不再切回、得手动进页面关掉才行」。
            # _ap_grace_period_elapsed（15min）仍服务 full_check 全量扫描降频，此处不再引用。
            if not _ap_quiet_period_elapsed():
                return
            # S2：切换冷却期内不让出（避免 _switch_to 被冷却挡住 → 误判失败重启 AP）
            if not self._can_switch():
                return
            # 退避检查：距上次探测不足退避间隔 → 跳过（指数退避 5→30min）
            backoff = _read_backoff()
            if not _ap_last_try_elapsed(backoff):
                return
            # 让出探测：完整关闭 AP（含恢复 wlan0 station 管控）
            self.log.info("AP 无客户端，让出探测已知 WiFi...")
            ok, msg = _ap_bring_down()
            if not ok:
                # bring_down 失败（wlan0 未恢复）→ 立即重启 AP 兜底，避免断网
                self.log.warning("AP 自愈: bring_down 失败(%s)，立即重启 AP 兜底", msg)
                _ap_bring_up()
                _write_backoff(min(backoff * 2, AP_BACKOFF_MAX))
                _record_ap_try()
                return
            # 主动扫描（v0.3.1.39 FIX：AIC8800 从 AP 切回 station 后扫描需 10-30s，
            # 原固定 rescan + sleep(5) 常扫不到已保存 WiFi → 误判"无可回连网络"
            # → 反复重启 AP + 退避加倍（手机断开不切回根因，8-31 日志
            # 12:44:24→35 实锤 11 秒误判）。改为轮询式等待 + 空结果重试。
            # 注：nmcli wifi list 可能先返回切模式前的旧扫描缓存（非空）→ 轮询
            # 提前返回旧 SSID。旧 SSID 是真实存在过的网络，_switch_to 会实际连接
            # 验证，连不上则走下方"无可回连"兜底，行为正确（最多多一次失败尝试）。）
            subprocess.run(
                ["nmcli", "dev", "wifi", "rescan"],
                capture_output=True, text=True, timeout=15,
            )
            time.sleep(3)
            scanned = self._wait_scan_results(max_wait=30, interval=3)
            if not scanned:
                # 空结果重试一次（再 rescan + 再轮询，最长约 +30s）
                self.log.info("AP 自愈: 首次扫描为空（可能仍在切模式），重试 rescan...")
                subprocess.run(
                    ["nmcli", "dev", "wifi", "rescan"],
                    capture_output=True, text=True, timeout=15,
                )
                time.sleep(3)
                scanned = self._wait_scan_results(max_wait=30, interval=3)
            # S1：全量扫描结果 ∩ NM 已保存连接（含未配置优先级的已保存 WiFi，
            # 避免 _scan_available 只返回优先级网络 → 误判"无可回连网络"）
            saved = set(self._get_saved_connections())
            known = [ssid for ssid in saved if ssid in scanned]
            if known:
                self.log.info("AP 自愈: 发现已知 WiFi %s，尝试回连", known)
                for ssid in known:
                    # AP 自愈是恢复路径：关联成功即算回连（verify 只会白耗 20s+）
                    if self._switch_to(ssid, verify=False):
                        _write_backoff(AP_BACKOFF_INIT)  # 成功：重置退避
                        _record_ap_try()
                        self.log.info("AP 自愈: 已回连 %s，AP 保持关闭", ssid)
                        return
            # 无已知 WiFi 或连接失败 → 立即重启 AP（不等 NM 空等 30s），退避加倍
            # v0.3.1.39：日志记录扫描结果数，便于区分「真无可回连」vs「扫描未完成」
            self.log.info("AP 自愈: 无可回连网络（已保存 %d, 扫描到 %d 个 SSID），重启 AP + 退避加倍(%d→%dmin)",
                          len(saved), len(scanned), backoff, min(backoff * 2, AP_BACKOFF_MAX))
            _ap_bring_up()
            _write_backoff(min(backoff * 2, AP_BACKOFF_MAX))
            _record_ap_try()
        except Exception as e:
            self.log.warning("AP 自愈异常: %s", e)
            try:
                _record_ap_try()
                _write_backoff(min(_read_backoff() * 2, AP_BACKOFF_MAX))
            except Exception:
                pass

    # ── 入口 ──

    def _yield_ap(self) -> int:
        """AP 客户端断开后让出回连（hostapd 事件回调触发，v0.3.1.54）。

        legacy：让出逻辑与 timer 自愈共用 _ap_bring_down（恢复 wlan0 station + 回连）。
        v0.3.1.62（M4）并发：客户端断开**即时**响应——若 STA 已连上 WiFi 则关 ap0
        （方案 B 的即时版）；手动 AP 不关、STA 未恢复（fallback）不关、仍有客户端不关。
        """
        if not self._acquire_lock():
            return 0
        try:
            if _use_concurrent():
                if _ap_started_manually():
                    self.log.info("AP 事件回调(并发): 手动 AP → 不自动关闭")
                    return 0
                if not self._get_current_ssid():
                    self.log.info("AP 事件回调(并发): STA 未恢复 → 保留 AP")
                    return 0
                if _ap_has_clients():
                    self.log.info("AP 事件回调(并发): 仍有客户端 → 不关闭")
                    return 0
                self.log.info("AP 事件回调(并发): 客户端断开且 WiFi 已恢复 → 关闭 ap0")
                ok, msg = _ap_bring_down_concurrent()
                if ok:
                    _write_backoff(AP_BACKOFF_INIT)
                    _record_ap_try()
                else:
                    self.log.warning("AP 事件回调(并发)关闭失败: %s", msg)
                return 0 if ok else 1
            self.log.info("AP 事件回调: 客户端断开超宽限期，让出回连 WiFi")
            ok, msg = _ap_bring_down()
            if ok:
                _write_backoff(AP_BACKOFF_INIT)
                _record_ap_try()
            else:
                self.log.warning("AP 事件回调让出失败: %s", msg)
            return 0 if ok else 1
        except Exception as e:
            self.log.error("AP 事件回调让出异常: %s", e)
            return 1
        finally:
            self._release_lock()

    def run(self, mode: str) -> int:
        """执行主逻辑，返回退出码"""
        if mode == "--yield-ap":
            return self._yield_ap()

        if not self._acquire_lock():
            return 0  # 锁冲突是正常竞争，不算错误

        try:
            if mode == "--quick":
                self.quick_check()
            else:
                self.full_check()
            # v0.3.1.54: 心跳写入——timer 每次真实触发即更新时间戳，
            # 供常驻进程判定「timer 是否静默死亡」（9-8 事故：active 但 2h+ 零触发）
            try:
                with open(WIFI_CHECK_HEARTBEAT_FILE, "w") as f:
                    f.write(str(int(time.time())))
            except Exception:
                pass
            return 0
        except Exception as e:
            self.log.error("执行异常: %s", e)
            return 1
        finally:
            self._release_lock()


def run_smart_switch(mode: str) -> int:
    """CLI 入口函数"""
    switcher = WifiSmartSwitch()
    return switcher.run(mode)


# ─────────────────────────────────────────────
# WiFi 智能切换 timer 自愈（v0.3.1.27）
# ─────────────────────────────────────────────
# 背景：wifi-quick-check.timer / wifi-full-check.timer 若被禁用或文件丢失，
# 自动重连与 AP 兜底将完全失效（设备曾因此自 2026-07-25 起智能切换从未运行，
# 断网 210 分钟既未切到家里 WiFi 也未开 AP）。
TIMER_SRC_DIR = "/opt/radxa_data/teslausb/services"
TIMER_DST_DIR = "/etc/systemd/system"


def _sudo(cmd: list) -> subprocess.CompletedProcess:
    """统一提权执行（与模块内其它命令一致：sudo -n；root 下等效直接执行）"""
    return subprocess.run(
        ["sudo", "-n"] + cmd,
        capture_output=True, text=True, timeout=30,
    )


def ensure_smart_switch_timers() -> dict:
    """确保 WiFi 智能切换 systemd timer 已部署并启用（幂等自愈）。

    步骤：
      0. 同步 .service 单元（timer 的触发目标；仅复制，不 enable，oneshot 无需 enable）
      1. 从应用目录 services/ 复制 timer 到 /etc/systemd/system/（缺失或内容不一致时）
      2. daemon-reload
      3. enable（未启用时）并 start（未激活时，立即触发一次检查）
    返回 {timer_name: {enabled, started, action}}，任何异常不向上抛出。
    """
    results = {}
    for timer_name in ("wifi-quick-check", "wifi-full-check"):
        entry = {"enabled": False, "started": False, "action": "none"}
        _unit_changed = False
        try:
            # 0) 同步 .service 单元：若缺失或内容不一致则复制（否则 timer 触发会失败）
            svc_src = os.path.join(TIMER_SRC_DIR, f"{timer_name}.service")
            svc_dst = os.path.join(TIMER_DST_DIR, f"{timer_name}.service")
            if os.path.exists(svc_src):
                svc_diff = True
                if os.path.exists(svc_dst):
                    try:
                        with open(svc_src, "rb") as f1, open(svc_dst, "rb") as f2:
                            svc_diff = f1.read() != f2.read()
                    except Exception:
                        svc_diff = True
                if svc_diff:
                    _sudo(["cp", svc_src, svc_dst])
                    entry["action"] = "svc-copied"
                    _unit_changed = True

            src = os.path.join(TIMER_SRC_DIR, f"{timer_name}.timer")
            dst = os.path.join(TIMER_DST_DIR, f"{timer_name}.timer")

            # 1) 源文件不存在则跳过（应用目录未部署，等升级包带上）
            if not os.path.exists(src):
                entry["action"] = "src-missing"
                results[timer_name] = entry
                continue

            # 2) 目标缺失或内容不一致 → 复制
            need_copy = False
            if not os.path.exists(dst):
                need_copy = True
            else:
                try:
                    with open(src, "rb") as f1, open(dst, "rb") as f2:
                        need_copy = f1.read() != f2.read()
                except Exception:
                    need_copy = True
            if need_copy:
                _sudo(["cp", src, dst])
                entry["action"] = "copied"
                _unit_changed = True

            # 3) 仅当单元文件有变化才重载 systemd 定义（避免每次无谓 daemon-reload）
            if _unit_changed:
                _sudo(["systemctl", "daemon-reload"])

            # 4) 启用（is-enabled 为 disabled/static 时执行 enable，并校验返回码）
            r = subprocess.run(
                ["systemctl", "is-enabled", f"{timer_name}.timer"],
                capture_output=True, text=True, timeout=10,
            )
            if r.stdout.strip() != "enabled":
                r_en = _sudo(["systemctl", "enable", f"{timer_name}.timer"])
                if r_en.returncode != 0:
                    entry["action"] = f"enable-failed: {(r_en.stderr or '').strip()[:100]}"
                    results[timer_name] = entry
                    continue
                entry["action"] = entry["action"] if entry["action"] != "none" else "enabled"
            entry["enabled"] = True

            # 5) 启动（未激活时 start，立即触发一次检查；校验返回码）
            r = subprocess.run(
                ["systemctl", "is-active", f"{timer_name}.timer"],
                capture_output=True, text=True, timeout=10,
            )
            if r.stdout.strip() != "active":
                r_st = _sudo(["systemctl", "start", f"{timer_name}.timer"])
                if r_st.returncode != 0:
                    entry["action"] = f"start-failed: {(r_st.stderr or '').strip()[:100]}"
                    results[timer_name] = entry
                    continue
                entry["action"] = "started"
            entry["started"] = True

        except Exception as e:
            entry["action"] = f"error: {e}"
        results[timer_name] = entry
    return results


# ─────────────────────────────────────────────
# 网络测速
# ─────────────────────────────────────────────

# 预设测速服务器（key → 显示名 + 基础URL，支持 ?bytes=N 参数）
_SPEED_TEST_SERVERS = {
    "cloudflare": {
        "name": "Cloudflare（全球）",
        "url": "https://speed.cloudflare.com/__down",
    },
    "__lan__": {
        "name": "局域网（网关测速）",
        "url": None,  # 动态获取
    },
}

_SPEED_TEST_DEFAULT_SERVER = "cloudflare"
_SPEED_TEST_TIMEOUT = 30  # 单次测试最大秒数
# 外网测速递增大小
_SPEED_TEST_SIZES = [
    (1 * 1024 * 1024, "1MB"),    # 预热
    (5 * 1024 * 1024, "5MB"),    # 正式
    (10 * 1024 * 1024, "10MB"),  # 大文件
]
# 局域网测速大小（网关页面通常较小，用多轮下载累加）
_LAN_TEST_SIZES = [
    (1 * 1024 * 1024, "1MB"),
    (5 * 1024 * 1024, "5MB"),
]

# SSRF 防护 — 禁止目标 IP 范围
_SSRF_BLOCKED_NETS = [
    # 回环
    (ip_address("127.0.0.0"),    ip_address("127.255.255.255")),
    (ip_address("::1"),           ip_address("::1")),
    # A/B/C 类私有
    (ip_address("10.0.0.0"),      ip_address("10.255.255.255")),
    (ip_address("172.16.0.0"),    ip_address("172.31.255.255")),
    (ip_address("192.168.0.0"),   ip_address("192.168.255.255")),
    # 链路本地
    (ip_address("169.254.0.0"),   ip_address("169.254.255.255")),
    (ip_address("fe80::"),        ip_address("febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff")),
    # 文档/测试
    (ip_address("0.0.0.0"),       ip_address("0.255.255.255")),
]


def _validate_speed_test_url(raw_url: str) -> str:
    """
    SSRF 安全校验：验证用户提供的测速 URL，返回规范化 URL 或抛出 ValueError。

    规则:
      1. 仅允许 http/https scheme
      2. 解析主机名 → DNS 解析 → 检查所有 IP 不在私有/回环/链路本地范围
      3. 规范化 URL（去除 fragment、多余斜杠）
    """
    raw = raw_url.strip()
    if not raw:
        raise ValueError("测速地址不能为空")

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http/https 协议")
    if not parsed.hostname:
        raise ValueError("无法解析服务器地址")

    hostname = parsed.hostname

    # 尝试将 hostname 解析为 IP（纯 IP 地址场景）
    try:
        addr = ip_address(hostname)
        _check_ip_not_blocked(addr)
    except ValueError:
        # 不是 IP 地址 → 是域名，做 DNS 解析
        try:
            infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
            ips = set(info[4][0] for info in infos)
            for ip_str in ips:
                _check_ip_not_blocked(ip_address(ip_str))
        except socket.gaierror:
            pass  # DNS 解析失败由 curl 在实际请求时报错

    # 规范化：去除 fragment，保留完整路径和查询参数
    normalized = parsed._replace(fragment="").geturl()
    return normalized


def _check_ip_not_blocked(addr):
    """检查 IP 是否在 SSRF 黑名单中（自动跳过不同 IP 版本）"""
    for lo, hi in _SSRF_BLOCKED_NETS:
        try:
            if lo <= addr <= hi:
                raise ValueError(f"禁止访问内网地址: {addr}")
        except TypeError:
            # IPv4 vs IPv6 无法比较，跳过
            continue


def _get_gateway_ip() -> Optional[str]:
    """获取当前默认网关 IP"""
    try:
        r = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0:
            m = re.search(r"via\s+(\S+)", r.stdout)
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def _build_test_url(server_key: str, custom_url: Optional[str]) -> Tuple[str, str, bool]:
    """
    根据选择的服务器构建测速 URL。

    Returns:
        (base_url, display_name, is_lan) — is_lan 表示局域网模式（不使用 ?bytes= 参数）
    """
    if server_key == "__custom__":
        if not custom_url:
            raise ValueError("请提供自定义测速服务器地址")
        validated = _validate_speed_test_url(custom_url)
        return validated, "自定义服务器", False
    if server_key == "__lan__":
        gw = _get_gateway_ip()
        if not gw:
            raise ValueError("无法获取网关IP，请使用自定义地址")
        return f"http://{gw}/", f"局域网 ({gw})", True
    if server_key in _SPEED_TEST_SERVERS:
        srv = _SPEED_TEST_SERVERS[server_key]
        return srv["url"], srv["name"], False
    raise ValueError(f"未知测速服务器: {server_key}")


def run_speed_test(server: Optional[str] = None, custom_url: Optional[str] = None) -> dict:
    """
    执行网络下载速度测试，返回结构化结果。

    使用 curl 从指定测速服务器下载测试文件，通过 curl -w 获取精确的
    传输时间和速度指标。分多轮递增测试（1MB→5MB→10MB），取最大值。

    Args:
        server: 预设服务器 key（默认 "cloudflare"），"__custom__" 使用自定义URL
        custom_url: 自定义测速服务器地址（仅 server="__custom__" 时生效）

    Returns:
        {
            "success": bool,
            "server": str,              # 使用的服务器名称
            "download_mbps": float,
            "latency_ms": float,
            "total_bytes": int,
            "total_time_s": float,
            "stages": [...],
            "connected_wifi": str or None,
            "error": str or None,
        }
    """
    # 默认 server
    if not server:
        server = _SPEED_TEST_DEFAULT_SERVER

    result = {
        "success": False,
        "server": server,
        "download_mbps": 0.0,
        "latency_ms": 0.0,
        "total_bytes": 0,
        "total_time_s": 0.0,
        "stages": [],
        "connected_wifi": None,
        "error": None,
    }

    # 构建测速 URL
    try:
        base_url, display_name, is_lan = _build_test_url(server, custom_url)
        result["server"] = display_name
    except ValueError as e:
        result["error"] = str(e)
        return result

    # 选择测试大小：局域网模式下网关页面通常较小，用更保守的大小
    test_sizes = _LAN_TEST_SIZES if is_lan else _SPEED_TEST_SIZES

    # 记录当前 WiFi
    current = get_current_wifi()
    result["connected_wifi"] = current.get("ssid") if current.get("connected") else None

    if not current.get("connected"):
        result["error"] = "设备未连接 WiFi，无法测速"
        return result

    best_mbps = 0.0

    for test_bytes, label in test_sizes:
        stage = {"label": label, "speed_mbps": 0.0, "time_s": 0.0,
                 "latency_ms": 0.0, "bytes": 0, "success": False}

        try:
            fmt = "%{time_namelookup}|%{time_connect}|%{time_starttransfer}|%{time_total}|%{speed_download}|%{size_download}"

            if is_lan:
                # 局域网模式：直接下载网关页面（不支持 ?bytes=N）
                url = base_url
                # 如果网关页面太小(<50KB)，下载多次累加
                if test_bytes > 50 * 1024:
                    # 用 curl range 请求多次模拟大文件
                    total_downloaded = 0
                    total_time = 0.0
                    loops = max(1, test_bytes // (50 * 1024))
                    t_start = time.time()
                    for _ in range(min(loops, 20)):  # 最多20轮防止过慢
                        p = subprocess.run(
                            ["curl", "-s", "-o", "/dev/null", "--max-time", "10", url],
                            capture_output=True, text=True, timeout=15,
                        )
                        if p.returncode != 0:
                            break
                    t_end = time.time()
                    total_time = t_end - t_start
                    total_downloaded = test_bytes  # 估算
                    if total_time > 0:
                        speed_mbps = (total_downloaded * 8) / total_time / 1_000_000
                        stage["speed_mbps"] = round(speed_mbps, 2)
                        stage["time_s"] = round(total_time, 2)
                        stage["latency_ms"] = 0.0
                        stage["bytes"] = total_downloaded
                        stage["success"] = True
                else:
                    # 单次下载
                    proc = subprocess.run(
                        ["curl", "-s", "-o", "/dev/null", "-w", fmt,
                         "--max-time", "10", url],
                        capture_output=True, text=True, timeout=15,
                    )
                    if proc.returncode == 0:
                        parts = proc.stdout.strip().split("|")
                        if len(parts) == 6:
                            speed_download = float(parts[4])
                            size_download = int(parts[5])
                            time_total = float(parts[3])
                            time_starttransfer = float(parts[2])
                            speed_mbps = (speed_download * 8) / 1_000_000
                            latency_ms = time_starttransfer * 1000
                            stage["speed_mbps"] = round(speed_mbps, 2)
                            stage["time_s"] = round(time_total, 2)
                            stage["latency_ms"] = round(latency_ms, 1)
                            stage["bytes"] = size_download
                            stage["success"] = True
                        else:
                            stage["error"] = "网关响应异常"
                    else:
                        stage["error"] = f"网关不可达 (curl {proc.returncode})"
            else:
                # 外网模式：使用 ?bytes=N 参数
                proc = subprocess.run(
                    ["curl", "-s", "-o", "/dev/null", "-w", fmt,
                     "--max-time", str(_SPEED_TEST_TIMEOUT),
                     f"{base_url}{'&' if '?' in base_url else '?'}bytes={test_bytes}"],
                    capture_output=True, text=True, timeout=_SPEED_TEST_TIMEOUT + 5,
                )

                if proc.returncode != 0:
                    stage["error"] = f"curl 退出码 {proc.returncode}: {proc.stderr[:200]}"
                    result["stages"].append(stage)
                    continue

                parts = proc.stdout.strip().split("|")
                if len(parts) != 6:
                    stage["error"] = f"curl 输出格式异常: {proc.stdout[:200]}"
                    result["stages"].append(stage)
                    continue

                time_starttransfer = float(parts[2])
                time_total = float(parts[3])
                speed_download = float(parts[4])
                size_download = int(parts[5])

                speed_mbps = (speed_download * 8) / 1_000_000
                latency_ms = time_starttransfer * 1000

                stage["speed_mbps"] = round(speed_mbps, 2)
                stage["time_s"] = round(time_total, 2)
                stage["latency_ms"] = round(latency_ms, 1)
                stage["bytes"] = size_download
                stage["success"] = True

            if stage["success"]:
                if stage["speed_mbps"] > best_mbps:
                    best_mbps = stage["speed_mbps"]
                    result["download_mbps"] = stage["speed_mbps"]
                    result["latency_ms"] = stage.get("latency_ms", 0.0)
                    result["total_bytes"] = stage["bytes"]
                    result["total_time_s"] = stage["time_s"]

        except subprocess.TimeoutExpired:
            stage["error"] = f"测试超时（>{_SPEED_TEST_TIMEOUT}s）"
        except ValueError as e:
            stage["error"] = f"解析失败: {e}"
        except Exception as e:
            stage["error"] = str(e)[:200]

        result["stages"].append(stage)

    if any(s["success"] for s in result["stages"]):
        result["success"] = True
    elif not result["error"]:
        last_err = next((s.get("error") for s in reversed(result["stages"])
                         if s.get("error")), "未知错误")
        result["error"] = last_err

    return result


# ─────────────────────────────────────────────
# 上传测速
# ─────────────────────────────────────────────

_UPLOAD_TEST_URL = "https://file.io"
_UPLOAD_TEST_TIMEOUT = 20
_UPLOAD_TEST_SIZES = [
    (256 * 1024, "256KB"),
    (1 * 1024 * 1024, "1MB"),
]


def run_upload_speed_test() -> dict:
    """
    执行网络上传速度测试。

    创建 tmpfs 临时文件 → curl -T 上传 → 清理。
    用 %{speed_upload} 获取 TCP 上行速率。

    Returns:
        {success, upload_mbps, total_bytes, total_time_s, stages[], connected_wifi, error}
    """
    result = {
        "success": False,
        "upload_mbps": 0.0,
        "total_bytes": 0,
        "total_time_s": 0.0,
        "stages": [],
        "connected_wifi": None,
        "error": None,
    }

    current = get_current_wifi()
    result["connected_wifi"] = current.get("ssid") if current.get("connected") else None
    if not current.get("connected"):
        result["error"] = "设备未连接 WiFi，无法测速"
        return result

    best_mbps = 0.0
    tmpfile = "/tmp/_speedtest_upload.bin"

    for test_bytes, label in _UPLOAD_TEST_SIZES:
        stage = {"label": label, "speed_mbps": 0.0, "time_s": 0.0,
                 "bytes": 0, "success": False}

        try:
            # 创建测试文件（tmpfs 零磁盘 IO）
            subprocess.run(
                ["dd", "if=/dev/zero", f"of={tmpfile}",
                 f"bs={test_bytes}", "count=1"],
                capture_output=True, timeout=5,
            )

            fmt = "%{speed_upload}|%{size_upload}|%{time_total}"
            proc = subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-w", fmt,
                 "-T", tmpfile, "--max-time", str(_UPLOAD_TEST_TIMEOUT),
                 _UPLOAD_TEST_URL],
                capture_output=True, text=True,
                timeout=_UPLOAD_TEST_TIMEOUT + 10,
            )

            # 清理
            try:
                os.remove(tmpfile)
            except Exception:
                pass

            if proc.returncode not in (0, 28, 52):
                # 28=timeout 52=empty reply 都可能是服务器正常行为
                if proc.returncode != 0:
                    continue

            parts = proc.stdout.strip().split("|")
            if len(parts) != 3:
                continue

            speed_upload = float(parts[0])
            size_upload = int(parts[1])
            time_total = float(parts[2])

            if size_upload < 4096:  # 忽略过小的结果
                stage["error"] = f"上传数据太少 ({size_upload}B)"
                result["stages"].append(stage)
                continue

            speed_mbps = (speed_upload * 8) / 1_000_000
            stage["speed_mbps"] = round(speed_mbps, 2)
            stage["time_s"] = round(time_total, 2)
            stage["bytes"] = size_upload
            stage["success"] = True

            if speed_mbps > best_mbps:
                best_mbps = speed_mbps
                result["upload_mbps"] = round(speed_mbps, 2)
                result["total_bytes"] = size_upload
                result["total_time_s"] = round(time_total, 2)

        except subprocess.TimeoutExpired:
            stage["error"] = f"上传超时"
        except Exception as e:
            stage["error"] = str(e)[:200]

        result["stages"].append(stage)

    # 清理可能遗留的文件
    try:
        os.remove(tmpfile)
    except Exception:
        pass

    if any(s["success"] for s in result["stages"]):
        result["success"] = True
    elif not result["error"]:
        result["error"] = next((s.get("error", "") for s in reversed(result["stages"]) if s.get("error")), "未知错误")

    return result


# v0.3.1.59（D2）：导入即挂 SD 卡持久文件 handler（幂等，失败静默）。
# 放在模块末尾调用，确保所需常量/函数均已定义。
_ensure_wifi_file_logging()


# 命令行直接执行
if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2 or sys.argv[1] not in ("--quick", "--full", "--yield-ap"):
        print("用法: python wifi_service.py [--quick|--full|--yield-ap]", file=sys.stderr)
        print("  --quick     快速检测网络连接", file=sys.stderr)
        print("  --full      完整检测并优化WiFi连接", file=sys.stderr)
        print("  --yield-ap  AP 客户端断开后让出回连（hostapd 事件回调用）", file=sys.stderr)
        sys.exit(1)
    sys.exit(run_smart_switch(sys.argv[1]))

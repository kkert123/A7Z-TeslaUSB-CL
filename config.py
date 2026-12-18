#!/usr/bin/env python3
"""
A7Z TeslaUSB 统一配置文件
===========================
所有模块应从此文件导入路径常量，避免路径碎片化。
"""

import os

# ─── 应用版本号 ───
APP_VERSION = "0.4.0.6"

# ─── AP+STA 并发开关（v0.3.1.62）───
# True  = 允许 AP 与 STA 同时工作（wlan0 始终作 STA，另建 ap0 作紧急 AP）；
# False = 旧「互斥切换」行为（wlan0 独占，AP↔STA 来回切）。
# 默认 False（灰度）：部署即等价现状；运行时可由 config/ap_config.json 的
# "ap_sta_concurrent" 覆盖（见 wifi_service._use_concurrent）。
AP_STA_CONCURRENT_DEFAULT = False

# ─── 升级系统 Ed25519 公钥（私钥 upgrade_key 本地保管，不进仓库） ───
UPGRADE_PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKeYRpMBX5sn0tsR+IRuwtUbI6qWu+5VTcK4NWL2AOt6 a7z-upgrade"

# ─── 数据根目录 ───
DATA_ROOT = "/opt/radxa_data"
TESLAUSB_ROOT = os.path.join(DATA_ROOT, "teslausb")

# ─── 分区挂载点（A7Z NVMe 分区布局） ───
PARTITIONS = {
    "cam": "/mnt/teslacam",
    "music": "/mnt/music",
    "boombox": "/mnt/boombox",
    "lightshow": "/mnt/lightshow",
}

# ─── TeslaCam 子目录 ───
SENTRY_CLIPS_PATH = os.path.join(PARTITIONS["cam"], "TeslaCam", "SentryClips")
RECENT_CLIPS_PATH = os.path.join(PARTITIONS["cam"], "TeslaCam", "RecentClips")
SAVED_CLIPS_PATH = os.path.join(PARTITIONS["cam"], "TeslaCam", "SavedClips")

# ─── 应用数据路径 ───
CONFIG_DIR = os.path.join(TESLAUSB_ROOT, "config")
DATA_DIR = os.path.join(TESLAUSB_ROOT, "data")
STATIC_DIR = os.path.join(TESLAUSB_ROOT, "static")
THUMBNAIL_DIR = os.path.join(STATIC_DIR, "thumbnails")

# ─── 共享缓存目录（v0.4.0.2）───
# 预览图（哨兵四宫格 JPEG）落盘目录。旧版各处硬编码 /opt/teslausb-web/data/previews
# （旧部署布局遗留，不在 DATA_ROOT 下 → 升级/回滚/清理/备份都管不到它，全新安装
# 也不存在该目录）。统一收敛到 DATA_ROOT/shared/previews，与 shared/thumbnails 同级。
SHARED_DIR = os.path.join(DATA_ROOT, "shared")
PREVIEW_DIR = os.path.join(SHARED_DIR, "previews")

# ─── 关键文件路径 ───
# 哨兵状态文件与 sentry_service.py / config/sentry.json 保持一致
SENTRY_STATE_FILE = os.path.join(DATA_ROOT, "data", "sentry_events.json")
SENTRY_CONFIG_FILE = os.path.join(CONFIG_DIR, "sentry.json")
PUSH_HEALTH_FILE = os.path.join(DATA_DIR, "push_health.json")
APP_CONFIG_FILE = os.path.join(TESLAUSB_ROOT, "config.json")

# ─── 日志路径 ───
LOG_DIR = "/var/log"
WEB_LOG = os.path.join(LOG_DIR, "teslausb.log")
SENTRY_LOG = os.path.join(LOG_DIR, "teslausb-sentry.log")
GADGET_LOG = os.path.join(LOG_DIR, "teslausb-gadgetd.log")
WIFI_LOG = os.path.join(LOG_DIR, "wifi-smart-switch.log")

# ─── USB Gadget 路径 ───
GADGET_SCRIPT = "/opt/radxa_data/usb_gadget_init.sh"
GADGET_SOCKET = "/tmp/teslausb-gadget.sock"
GADGET_PID_FILE = "/var/run/teslausb-gadgetd.pid"

# ─── WiFi SSID 配置 ───
TESLA_SSID_PREFIX = "Tesla"  # Tesla 车机 WiFi SSID 前缀，用于门控启动

# ─── 微信通知器数据路径 ───
# 覆盖 weixin_notifier.py 的硬编码路径
os.environ.setdefault("WECOM_DATA_DIR", DATA_DIR)

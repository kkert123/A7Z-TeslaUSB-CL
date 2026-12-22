#!/usr/bin/env python3
"""
TeslaUSB Neo - 硬件看门狗模块
==============================
功能：
1. 检测系统状态（CPU、内存、磁盘）
2. 监控关键服务健康
3. 触发硬件看门狗喂狗
4. 系统异常时自动重启

设计原理：
- Linux 标准硬件看门狗定时器
- 需要在 /boot/config.txt 启用: dtparam=watchdog=on
- systemd 可以配置 WatchdogSec 参数实现服务看门狗
- 本模块提供更细粒度的健康检查

作者: TeslaUSB-Neo 项目
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════
# 看门狗配置
# ═══════════════════════════════════════════════════════════

# 健康检查阈值
CPU_LOAD_THRESHOLD = 80      # CPU 负载百分比阈值
MEMORY_THRESHOLD = 85        # 内存使用百分比阈值
DISK_THRESHOLD = 95          # 磁盘使用百分比阈值
RESPONSE_TIMEOUT = 8        # 服务响应超时（秒），放宽避免单线程排队误报

# v0.3.1.66 / M107：启动宽限期（秒）——只推迟「动作」，**不推迟「喂狗」**。
# 硬件超时固定 16s（见 start_watchdog 日志）；宽限期必须 > 0 才不会在系统
# 启动阶段误判故障而复位，但**期间必须持续喂狗**，否则宽限期本身就成了
# 「重启该服务 = 整机复位」的窗口。
STARTUP_GRACE_SECONDS = 30

# v0.3.1.101 / M169：关机期兜底（2026-12-13 实证）
# 现象：点 Web 重启后 systemd 关机卡死 9.5 分钟，而本守护在收到 SIGTERM 的**瞬间**
# 就 magic close 解除武装 → 卡死后没有任何东西能复位，只能去车里断电。
# 改法：确认是「系统关机」时不再立即解除武装，而是 fork 一个脱离的子进程继续喂狗
# SHUTDOWN_FEED_SECONDS，窗口结束后**停止喂狗且不写 magic close**（留给硬件 16s 复位）。
# 覆盖范围：systemd 停 unit 的阶段（子进程不在被停的 unit 里，KillMode=process）——
# 该阶段若卡住，窗口结束 16s 后硬件自动复位整机。
#
# v0.3.1.104 / M173（2026-12-15 23:01 reboot 卡死 57min 实证）两处修正：
#   · 子进程**不再 SIG_IGN**：systemd-shutdown 接管后 `broadcast_signal(SIGTERM)`
#     会等所有进程退出，旧设计（忽略 SIGTERM 且活满 60s）让**每次正常重启多等 61s**；
#     改为收到 SIGTERM 立即退出（那一刻 systemd-shutdown 已完成第一次 sync，
#     余下 umount/reboot 由硬件 16s 倒计时接管；若走到 kernel_restart，则由内核
#     命令行 `watchdog.stop_on_reboot=0` 保证 notifier 不再解除武装，见
#     upgrade_service._ensure_kernel_watchdog_cmdline）。
#   · 不能只靠本窗口：`sunxi_wdt` probe 调 `watchdog_stop_on_reboot()`，内核 5.15
#     `watchdog_reboot_notifier` 在 SYS_RESTART(=SYS_DOWN) 时 `ops->stop()` 停掉
#     硬件看门狗 → 一旦走到 reboot(2) 之后的阶段（device_shutdown / machine_restart
#     (PSCI/ATF) / U-Boot）再挂死，硬件看门狗已被内核自己关掉、永远不会复位。
#
# 为什么不放宽超时：本机 `/sys/class/watchdog/watchdog0/` **没有** timeout/max_timeout
# 属性，sunxi_wdt 的 WDT_MAX_TIMEOUT=16，WDIOC_SETTIMEOUT(>16) 必返 EINVAL ——
# 那会静默退回 magic close，等于本特性从未生效（交叉审查指出，已实测确认属性缺失）。
#
# v0.4.0.7 / B（2026-12-18 两次「页面重启成功」取证后改）：子进程收到 SIGTERM
# **不再退出**，只把 `_shutdown_stop_feed` 置位让 `_feed_loop` 立刻停喂，进程带
# 打开的 fd 驻留等硬件复位。实测两次重启都在 SIGTERM 后恰好 16s 被看门狗复位
# （16:43:14→16:43:30、16:52:06→16:52:22，内核均打印 `watchdog did not stop!`），
# 说明 close 路径眼下靠着 WDIOF_MAGICCLOSE 没 disarm；改成驻留后彻底不依赖它，
# 并让 systemd-shutdown 停在 `Waiting for process`，不进入可能停表的 reboot(2) 阶段。
SHUTDOWN_FEED_SECONDS = 60


def _exit_child(code: int = 0) -> None:
    """子进程退出入口（类 os._exit；独立函数便于离线测试注入，不真杀测试进程）。"""
    os._exit(code)


# 关键服务列表（需监控）
# 注意：只列入常驻服务，teslausb-gadget 仅在 USB 连接 Tesla 时运行，不列入
CRITICAL_SERVICES = [
    "teslausb-web",
    "teslausb-sentry",
]

# 状态文件
HEALTH_STATUS_FILE = "/opt/radxa_data/teslausb/data/health_status.json"
LOG_FILE = "/var/log/teslausb-watchdog.log"

# 外部重启请求（v0.3.1.57 / M80）：usb_guard 在 L1/L2 均无法恢复 USB 链路时写入，
# 看门狗消费该文件并触发硬件复位。TTL 防陈旧文件在重启后被误消费 → 重启循环。
REBOOT_REQUEST_FILE = "/opt/radxa_data/teslausb/data/usb_guard_reboot_request.json"
REBOOT_REQUEST_TTL = 600  # 秒

# ── 网络判死（v0.3.1.91 引入 → v0.3.1.99 重构 / M161）─────────────────
# 2026-11-15 实证：A7Z 断网 2h12m（61 次重连全无效），看门狗 717 行日志全是
# 「健康检查通过」——网络不可达只进 issues、不改 healthy，于是没有任何兜底。
# v0.3.1.91 的修法是「连续 NET_FATAL_STREAK 次不可达（5s × 30 = 150s）→ 整机复位」，
# 但它本身有三个已确证的缺陷（12-04 复盘）：
#   1) 窗口太短：MIFI 掉电重启要 2~5 分钟，150s 窗口**必然**落进误判区
#   2) 判据缺前置：check_network_connectivity() 只 ping，不看 wlan0 有没有关联。
#      链路断 = 上游没网，重启 A7Z 不解决任何问题
#   3) 处置只有整机复位：而硬复位会打断 journal 写入 → `.journal~` 停在 90% 处损坏
#      → `system_journal=NULL` → 静默丢 `_UID=0` 日志（12-04 事故的上游原因）
#
# v0.3.1.99 改为「链路前置 + 时间窗 + 重连阶梯 + 2 小时兜底」：
#   · 前置：只有 wlan0 已关联（NM GENERAL.STATE=100）且有 IPv4 才累加「出不去」窗口
#   · 窗口：NET_FATAL_WINDOW_S=600（10 分钟），用 /proc/uptime 计时 —— 本机无 RTC，
#     墙钟会跳；uptime 单调。起点落 NET_STATE_FILE，watchdog 重启不丢
#   · 处置：`nmcli connection up <profile>`（链路未关联时 `nmcli device connect`），
#     冷却 10 分钟；连续 3 次无效 → 熔断 1 小时
#   · 兜底：首轮处置起满 2 小时仍无网 → 允许整机复位**一次**，24h 内最多一次
#     （把硬复位从「150 秒必然发生」降级为「2 小时后最多一次」）
NET_FATAL_WINDOW_S = 600          # 10 分钟：链路已连但出不去，才可能算本机侧故障
NET_LINK_DOWN_WINDOW_S = 600      # 10 分钟：链路未关联也要持续这么久才动手重连
NET_REMEDY_COOLDOWN = 600         # 两次处置动作的最小间隔
NET_REMEDY_MAX_INVALID = 3        # 连续无效处置次数上限
NET_REMEDY_BREAKER_S = 3600       # 熔断窗口（到点后计数清零、重新开始）
NET_FALLBACK_REBOOT_S = 7200      # 2 小时：首轮处置起满这么久仍无网 → 允许兜底复位
NET_FALLBACK_REBOOT_GAP = 86400   # 24 小时：两次兜底复位的最小间隔
NET_FALLBACK_VERIFY_S = 600       # 兜底复位后开机满这么久仍无网 → 判这次复位无效
# 本机没有 RTC：断网期间写的 last_fallback_at 是假时间（2026-04-13），用它算
# 「24h 间隔」恒为满足 → 限制失效。墙钟未校正时改用次数上限兜住。
NET_UNTRUSTED_FALLBACK_MAX = 2
NET_STATE_FILE = "/opt/radxa_data/teslausb/data/watchdog_net_state.json"
# v0.3.1.91~.98 的旧记录文件：只在新建状态文件不存在时迁移一次，
# 迁移 `at`（上次因网络复位时刻）到 `last_fallback_at`，避免升级瞬间就复位
NET_STATE_LEGACY_FILE = "/opt/radxa_data/teslausb/data/watchdog_net_reboot_at"
GUARD_STATUS_FILE = "/opt/radxa_data/teslausb/data/guard_status.json"
WLAN_IFACE = "wlan0"

# ── 恢复推送降噪 + 探测明细（v0.3.1.101 / M170，2026-12-14 实测）────────────
# 现象：一天推 18 条「网络已恢复」，其中 15 条「断开约 0 分钟、期间自动处置 0 次」
# —— 只要有一轮探测（3 目标 × 2s 全挂）失败，下一个成功 tick 就推一条，零信息量。
# 且 probe 失败只返回 False，**不落任何明细**，事后无法定位是哪个目标/哪条上行。
# 策略（用户 2026-12-14 定）：
#   · 断开 < net_push_min_down_s（默认 60s）且期间**没有**自动处置 → 只记日志不推；
#   · 有过处置（invalid>0）→ 必推（这是有价值的事件）；
#   · 两次推送间隔 < net_push_merge_s（默认 900s）且本次无处置 → 合并，不重复推；
#   · 探测失败明细追加到 /var/log/teslausb-net.log（绕开 journal，M152 教训），
#     同一结果 60s 内只写一条（M160 刷屏教训）。
NET_PUSH_MIN_DOWN_S = 60
NET_PUSH_MERGE_S = 900
NET_PUSH_STATE_FILE = "/opt/radxa_data/teslausb/data/net_push_state.json"
NET_PUSH_CFG_TTL_S = 60                 # 配置缓存 60s（别每 5s 读一次 JSON）
NET_DIAG_LOG = "/var/log/teslausb-net.log"
# v0.3.1.102（M171）：不再在这里做 2MB×2 轮转 —— 统一交 log_rotator 按天切分
NET_DIAG_MIN_INTERVAL_S = 60            # 同结果明细最小间隔
SENTRY_CONFIG_FILE_WD = "/opt/radxa_data/teslausb/config/sentry.json"


# ── Tailscale TUN 自愈（2026-12-01，同一缺陷两次复发后新增）──────────
# 现象：tailscale0 丢失 100.x 地址与 100.64.0.0/10 路由 → 所有 100.x 的 TCP
# 全部黑洞（Web / SSH 都打不开），但三个「健康信号」全假：
#   BackendState=Running、systemctl 显示 active、`tailscale ping` 还能通
#   （ping 走 tailscaled 内部 TSMP，不经过 TUN）。
# 唯一可信判据：`ip -4 addr show tailscale0` 里有没有 `inet 100.`。
#
# 已实证两条触发路径，同一处缺陷：
#   · 运行中 wlan0 抖动 → tailscaled "Clearing router settings" 后只做
#     "major, rebinding"（重建对端端点），不重建 router
#   · 开机竞态 → tailscaled 在 wlan0 拿到 IP 之前启动，"Bringing router up"
#     失败（只拿到 fe80::），wlan0 起来后同样只做 rebinding
# 所以只能由外部检测 + restart tailscaled 兜底。
TAILSCALE_HEAL_CONFIRM = 2        # 连续命中几次才动手（实际 interval=5s → 约 10 秒）
TAILSCALE_HEAL_COOLDOWN = 300      # 两次自愈的最小间隔（秒），防重启风暴

# 「等 wlan0 拿到 IP 再启动 tailscaled」单元的源与目标位置。
# 源随升级包分发到版本目录 services/；升级只替换版本目录，/usr/local/bin 与
# /etc/systemd/system 不会自动更新，所以每次 watchdog 启动时同步一次（幂等）。
# drop-in 用的是 `ExecStartPre=-/usr/local/bin/wait-wlan-ip.sh`（带 `-`），
# 即便本同步失败、脚本缺失，tailscaled 仍能正常启动，不会造成设备失联。
TAILSCALE_UNIT_SRC_DIR = "/opt/radxa_data/teslausb/services"
TAILSCALE_WAIT_SCRIPT_DST = "/usr/local/bin/wait-wlan-ip.sh"
TAILSCALE_DROPIN_DST = "/etc/systemd/system/tailscaled.service.d/10-wait-wlan.conf"

# ── journald 静默停写探针（2026-12-04 实证后新增，v0.3.1.96 / 方案 J1）──
# 事故：硬复位打断 journal 写入 → 下次启动 rotate 后新建 system.journal 失败 →
# `system_journal` 句柄变 NULL → **只丢 `_UID=0`**（root/服务/内核）日志，
# `_UID=1000` 的 user journal 一直正常；而 `systemd-journald` 报
# `Result=success` / `NRestarts=0`，**永远不会自己恢复**。
# 于是：`is-active` 绿、`journalctl -n` 有内容、日志却在静默丢失关键取证。
#
# 唯一能发现它的手段是「写一条 → 读回来」：
#   systemd-cat -t a7z-jprobe echo <nonce> → journalctl --sync → 回读命中
# 必须加 `--sync`：`journalctl` 读的是 journald **内存视图**，不 sync 时
# 「能读到」只证明内存链路通，不证明落盘（假阳性陷阱）。
# 处置**只重启 journald，不整机复位** —— 12-04 已证明重启机器不解决、反而制造损坏。
JOURNALD_PROBE_INTERVAL = 300      # 探针周期（秒）= 5 分钟
JOURNALD_PROBE_FAIL_LIMIT = 2      # 连续「确认失败」几次 → restart journald
JOURNALD_PROBE_ESCALATE = 4        # 连续失败几次 → 置 BROKEN，只告警不再重启
JOURNALD_PROBE_UNKNOWN_LIMIT = 6   # 连续「测不出来」几次 → 告警（但**不动** journald）
JOURNALD_RESTART_COOLDOWN = 1800   # 两次重启 journald 的最小间隔（30 分钟，防 restart 风暴）
JOURNALD_BROKEN_NOTIFY = 1800      # BROKEN 状态下重复告警的间隔（30 分钟）
JOURNALD_PROBE_TAG = "a7z-jprobe"
JOURNALD_PROBE_STATE_FILE = "/opt/radxa_data/teslausb/data/journald_probe.json"
# 探针三个子命令的超时（秒）。合计最坏 3+1+3+3=10s，给 16s 硬件窗口留 6s 余量（L1）。
JOURNALD_PW_TIMEOUT = 3
JOURNALD_PR_TIMEOUT = 3
# BROKEN / 恢复 的对外告警走企微直连（不经过 sentry_notify_queue：
# 那是独立 daemon，兜底组件不能依赖被兜底组件）
JOURNALD_ALERT_CFG = "/opt/radxa_data/teslausb/config/sentry.json"
JOURNALD_ALERT_KEY_NAMES = ("wecom_sentry_webhook_key", "wecom_guard_webhook_key")

# ── 心跳日志降噪（v0.3.1.98 / M160）────────────────────────────────
# 原来每轮（interval=5s）都写一条 `[INFO] 健康检查通过`，累积 186 万行 / 139MB，
# 而 /var/log/teslausb-watchdog.log 从未进轮转清单 → 无上限增长。
# 改为：状态变化（不健康→健康）立即写；常态每 HEALTHY_LOG_EVERY 轮汇总一条。
# interval=5s 时 ≈ 每分钟一条，信息量（CPU/内存趋势）保留，写入量降 12 倍。
HEALTHY_LOG_EVERY = 12


class HardwareWatchdog:
    """硬件看门狗监控器"""

    # v0.3.1.101 / M169：关机期兜底参数。
    # 设为**类属性**（值取模块常量）而不是代码里直接引用模块名 —— 离线测试才能
    # 把它覆写成毫秒级窗口；同时保留模块级常量作为文档与默认值。
    SHUTDOWN_FEED_SECONDS = SHUTDOWN_FEED_SECONDS

    # v0.3.1.100：状态文件写失败的告警限流开关（同进程只报一次）。
    # 类属性而非实例属性 —— 一处失败 = 整个目录不可写，所有实例共享事实。
    _netstate_write_warned = False

    def __init__(self):
        self.watchdog_dev = "/dev/watchdog"
        self.watchdog_fd = None   # 保持打开的看门狗文件描述符
        # v0.3.1.66 / M107：已决定重启 → 信号处理器不得 magic close（要保持武装）
        self._want_reboot = False
        # v0.3.1.101 / M169：关机喂狗子进程只允许 fork 一次（幂等闩锁）
        self._shutdown_feeder_spawned = False
        # 关机喂狗子进程收到 SIGTERM 后只「停喂」、不退出、不关 fd（见 _shutdown_feeder_hold）
        self._shutdown_stop_feed = False
        # 收到的信号编号（信号处理器只置标记，日志在 _shutdown_feeder_child_main 里打）
        self._shutdown_signal = None
        # v0.3.1.101 / M170：恢复推送降噪（上次推送时刻 / 配置缓存 / 明细限速）
        self._net_push_last_at = 0.0
        self._net_push_cfg_cache = None
        self._net_diag_last = 0.0
        self._net_ctx = {}               # 上一轮 _net_watch 的窗口快照（供明细日志）
        # v0.3.1.99 / M161：本次启动是否已判定过「上次兜底复位是否有效」。
        # 每次启动只判一次，判据是「开机满 NET_FALLBACK_VERIFY_S 时有没有网」。
        self._fallback_verified = False
        # v0.3.1.99：`--check` 单次诊断模式。**必须只读** —— 否则运维排障时会
        # 顺手改写网络状态、甚至把设备 arm 成待复位（交叉审查实测复现）。
        self.dry_run = False

        # 2026-12-01：Tailscale TUN 数据面自愈计数与上次自愈时间
        self._ts_bad_streak = 0
        self._ts_last_heal = 0.0
        self._ts_cooldown_noticed = False
        # v0.3.1.96/97：journald 停写探针
        self._jprobe_fail = 0            # 连续「确认失败」计数
        self._jprobe_unknown = 0         # 连续「测不出来」计数（不计入 fail）
        self._jprobe_last = 0.0          # 上次探针时刻（monotonic）
        self._jprobe_last_ok = 0.0       # 上次成功的墙钟时刻（仅展示）
        self._jprobe_last_ok_up = 0.0    # 上次成功的开机时长（乘性展示，不受 RTC 跳变影响）
        self._jprobe_restart_at = 0.0    # 上次 restart journald 的时刻（冷却用）
        self._jprobe_notify_at = 0.0     # 上次 BROKEN 告警时刻（防重复轰炸）
        self._journald_metric = {"ok": None, "fail_streak": 0,
                                 "unknown_streak": 0, "state": "init"}
        # v0.3.1.98（M160）：心跳日志降噪的状态
        self._healthy_rounds = 0          # 连续健康轮数（失败清零）
        self._wecom_key_cached = None
        self.status = {
            "healthy": True,
            "last_check": None,
            "issues": [],
            "metrics": {},
        }

    def is_watchdog_available(self) -> bool:
        """检查硬件看门狗设备是否可用（不打开设备）"""
        if os.path.exists(self.watchdog_dev):
            logger.info("硬件看门狗设备存在: %s", self.watchdog_dev)
            return True
        else:
            logger.warning("硬件看门狗设备不存在: %s", self.watchdog_dev)
            return False

    def start_watchdog(self) -> bool:
        """打开看门狗设备，启动硬件定时器（保持 fd 打开）"""
        if self.watchdog_fd is not None:
            logger.debug("看门狗已经启动")
            return True
        try:
            self.watchdog_fd = os.open(self.watchdog_dev, os.O_WRONLY)
            logger.info("硬件看门狗已启动，超时=16秒")
            return True
        except Exception as e:
            logger.error("打开看门狗失败: %s", e)
            self.watchdog_fd = None
            return False

    def stop_watchdog(self):
        """安全关闭看门狗（写入 magic char 'V' 后 close）"""
        if self.watchdog_fd is not None:
            try:
                os.write(self.watchdog_fd, b"V")
                os.close(self.watchdog_fd)
                logger.info("硬件看门狗已安全关闭（magic close）")
            except Exception as e:
                logger.error("关闭看门狗失败: %s", e)
                try:
                    os.close(self.watchdog_fd)
                except Exception:
                    pass
            finally:
                self.watchdog_fd = None

    def pet_watchdog(self) -> bool:
        """喂狗（向已打开的 fd 写入数据，重启定时器）"""
        if self.watchdog_fd is None:
            logger.warning("看门狗未启动，无法喂狗")
            return False
        try:
            os.write(self.watchdog_fd, b"\n")
            return True
        except Exception as e:
            logger.error("喂狗失败: %s", e)
            return False

    # ── 关机期兜底（v0.3.1.101 / M169）──

    def _system_is_shutting_down(self) -> bool:
        """区分「整机关机」与「只是 stop/restart 本服务」。

        只有前者才值得保持武装（后者若保持武装 = 一次 restart 就整机复位，M107）。
        `/run/nologin` 是 shutdown 二进制创建的，最快且无 fork；仅在它不存在时
        才退到 systemctl 查询，并且任何异常都按「不是关机」处理（保守）。
        """
        try:
            if os.path.exists("/run/nologin"):
                return True
            r = subprocess.run(["systemctl", "is-system-running"],
                               capture_output=True, text=True, timeout=2)
            return (r.stdout or "").strip() in ("stopping", "offline")
        except Exception:                             # noqa: BLE001
            return False

    def _feed_loop(self, seconds: float) -> None:
        """在 seconds 内持续喂狗；失败即止（**不**解除武装）。

        `_shutdown_stop_feed` 置位（子进程收到 SIGTERM）后**立刻**停止喂狗：
        不再等满窗口，把 16s 倒计时交还硬件。`time.sleep(2)` 被信号打断后按
        PEP 475 会睡完剩余时间，所以最坏延迟 ≤2s（相对 16s 超时仍有余量）。
        """
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._shutdown_stop_feed:
                return
            if not self.pet_watchdog():
                break
            time.sleep(2)

    def _spawn_shutdown_feeder(self) -> bool:
        """fork 一个脱离的喂狗子进程，返回 True 表示已交给它。

        两个关键点（都由交叉审查指出后核实）：
          1) 不在信号处理器里直接阻塞喂 60s —— systemd 的 stop job 要等本进程退出，
             阻塞 60s 等于**每次正常重启都多等 60 秒**。所以主进程立刻退出。
          2) 子进程必须 `setsid()` **且** unit 需要 `KillMode=process`：setsid 只换
             session/pgid、不换 cgroup，默认的 control-group 会在 unit 停止时把
             整个 cgroup 杀掉，兜底就落空。`services/teslausb-watchdog.service`
             已显式设置（该单元原先不在仓库，本次一并纳入）。
        """
        fork = getattr(os, "fork", None)
        if fork is None:                 # Windows/无 fork 平台：退化到内联（仅供测试）
            return False
        try:
            pid = fork()
        except OSError as e:
            logger.warning("fork 喂狗子进程失败（%s），退化为内联喂狗", e)
            return False
        if pid != 0:
            self._shutdown_feeder_spawned = True
            logger.info("已 fork 喂狗子进程 pid=%s，主进程立即退出以放行关机", pid)
            return True
        # ── 子进程 ──
        # 先立刻屏蔽继承来的 SIGTERM handler：fork 到安装本进程 handler 之间存在
        # 极短窗口，若恰在此时收到 SIGTERM，会走进父进程的 handle_stop_signal
        # 而再 fork 一代（交叉审查指出）。
        _st = getattr(signal, "SIGTERM", None)
        if _st is not None:
            try:
                signal.signal(_st, signal.SIG_IGN)
            except (ValueError, OSError):
                pass
        self._shutdown_feeder_child_main()
        _exit_child(0)

    def _shutdown_feeder_child_main(self) -> None:
        """关机喂狗子进程主体（fork 后在子进程内执行，v0.4.0.7 / B 修订）。

        B：收到 SIGTERM（systemd-shutdown 的 broadcast）后**不再退出** —— 只把
        `_shutdown_stop_feed` 置位让 `_feed_loop` 立刻停喂，进程带着打开的
        `/dev/watchdog` fd 驻留到硬件复位（`_shutdown_feeder_hold`）。两个理由：
          · 退出 = close fd，只能靠「sunxi_wdt 带 WDIOF_MAGICCLOSE、未写 `V`
            时 watchdog_release 打印 `watchdog did not stop!` 并保持武装」这一
            驱动语义（16:43/16:52 实测退出后确实 16s 才复位）；驻留 fd 打开则
            完全不依赖它（nowayout/驱动选项一变就静默 disarm 的风险归零）。
          · 驻留让 systemd-shutdown 停在 `Waiting for process: ...`（16:52 实测），
            不会走进 umount / reboot(2) 这些可能停掉看门狗的阶段（14:15 卡死即无复位）。
        SIGINT/SIGHUP 仍忽略：避免子进程再次进入 handle_stop_signal 又 fork 一代。
        """
        def _on_term(signum, _frame):
            # B（v0.4.0.7）：收到 SIGTERM 只停喂、不退出 —— 进程保持存活且 fd 不关闭，
            # 不依赖「close 不 disarm」的驱动语义；同时挡住 systemd-shutdown 继续往下走。
            # 信号处理器内只置 Python 原子标记（不做 logger/IO，避免在 handler 里阻塞/死锁）。
            self._shutdown_stop_feed = True
            self._shutdown_signal = signum

        _sig = getattr(signal, "SIGTERM", None)
        if _sig is not None:
            try:
                signal.signal(_sig, _on_term)
            except (ValueError, OSError):
                pass
        for _name in ("SIGINT", "SIGHUP"):
            _sig = getattr(signal, _name, None)
            if _sig is not None:
                try:
                    signal.signal(_sig, signal.SIG_IGN)
                except (ValueError, OSError):
                    pass
        setsid = getattr(os, "setsid", None)
        if setsid is not None:
            try:
                setsid()
            except OSError:
                pass
        try:
            self._feed_loop(self.SHUTDOWN_FEED_SECONDS)
            if self._shutdown_stop_feed:
                logger.warning("喂狗子进程收到信号 %s：systemd-shutdown 已接管，"
                               "立即停止喂狗但**保持进程存活、不关闭 watchdog fd**"
                               "（fd 保持打开，不依赖 close 语义；约 16s 后硬件看门狗复位整机）",
                               self._shutdown_signal)
            else:
                logger.warning("关机喂狗窗口结束（%.0fs），子进程停止喂狗并驻留"
                               "且**不**解除武装（若仍卡死，16s 后由硬件看门狗复位）",
                               self.SHUTDOWN_FEED_SECONDS)
            # 硬复位会丢 page cache：把本次判断与日志刷盘，保证事后可查
            try:
                os.sync()
            except Exception:            # noqa: BLE001
                pass
        except Exception:                # noqa: BLE001
            pass
        # 关键：停喂后进程一直活着、fd 一直开着，等硬件复位（不再 _exit_child）
        self._shutdown_feeder_hold()

    def _shutdown_feeder_hold(self) -> None:
        """停喂后驻留：不退出、不 close、不 magic close（离线测试可覆写为空）。"""
        while True:
            time.sleep(3600)

    def feed_through_shutdown(self, signum) -> None:
        """关机期间继续喂狗；窗口结束后**不解除武装**，留给硬件兜底。"""
        # 一律走 self.*（而非模块常量）：离线测试要能覆写成毫秒级窗口。
        if self._shutdown_feeder_spawned:
            logger.info("关机喂狗子进程已在运行，忽略重复的 %s", signum)
            return
        feed_s = self.SHUTDOWN_FEED_SECONDS
        logger.warning("收到信号 %s：系统关机中，保持看门狗武装 %.0fs —— "
                       "若关机卡死，此后约 %.0fs 由硬件自动复位",
                       signum, feed_s, feed_s + 16)
        if self._spawn_shutdown_feeder():
            return
        self._feed_loop(feed_s)
        logger.warning("关机喂狗窗口结束，退出且**不**解除武装"
                       "（无 fork 平台的退化路径，fd 随进程退出而被 close；"
                       "Linux 上走 fork 子进程驻留路径）")
        try:
            os.sync()
        except Exception:                # noqa: BLE001
            pass

    def handle_stop_signal(self, signum) -> None:
        """处理「被停止」：区分整机关机 / 服务 stop-restart / 已决定重启三种情形。

        抽成独立方法是为了可离线测试 —— 真实信号处理器会 os._exit，
        在单测里既不可断言也不可控（自审踩过）。
        """
        if self._want_reboot:
            logger.info("收到信号 %s：已决定重启，保持看门狗武装", signum)
        elif self._system_is_shutting_down():
            # M169：整机关机时不再立即解除武装 —— 否则关机卡死就没有兜底
            self.feed_through_shutdown(signum)
        else:
            logger.info("收到信号 %s：服务被停止（非关机），安全关闭看门狗后退出", signum)
            self.stop_watchdog()

    def install_signal_handlers(self) -> None:
        """v0.3.1.66 / M107：把「被停止」变成安全路径。

        原实现只在 `finally`（正常退出/KeyboardInterrupt）里 magic close，
        而 systemd 停止服务发的是 **SIGTERM** —— Python 默认动作直接终止进程，
        `finally` 根本不执行 → 硬件看门狗**保持武装**（nowayout），
        加上启动后 30s 不喂狗的空窗，`systemctl restart` 变成「必然整机复位」。
        实测内核证据：`watchdog: watchdog0: watchdog did not stop!`。
        """
        def _handler(signum, _frame):
            self.handle_stop_signal(signum)
            os._exit(0)

        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            sig = getattr(signal, name, None)   # SIGHUP 在部分平台不存在
            if sig is None:
                continue
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass

    def get_cpu_load(self) -> float:
        """获取 CPU 负载（1分钟平均）"""
        try:
            with open("/proc/loadavg", "r") as f:
                load = float(f.read().split()[0])
            # 获取 CPU 核心数
            with open("/proc/cpuinfo", "r") as f:
                cores = f.read().count("processor")
            if cores > 0:
                return (load / cores) * 100
            return load * 100
        except Exception as e:
            logger.error("获取 CPU 负载失败: %s", e)
            return 0.0

    def get_memory_usage(self) -> Dict:
        """获取内存使用情况"""
        try:
            with open("/proc/meminfo", "r") as f:
                lines = f.readlines()
            mem_info = {}
            for line in lines:
                parts = line.split()
                key = parts[0].rstrip(":")
                value = int(parts[1])
                mem_info[key] = value

            total = mem_info.get("MemTotal", 0)
            available = mem_info.get("MemAvailable", mem_info.get("MemFree", 0))
            used = total - available
            percent = (used / total * 100) if total > 0 else 0

            return {
                "total_mb": total // 1024,
                "used_mb": used // 1024,
                "available_mb": available // 1024,
                "percent": percent,
            }
        except Exception as e:
            logger.error("获取内存使用率失败: %s", e)
            return {"total_mb": 0, "used_mb": 0, "available_mb": 0, "percent": 0}

    def get_disk_usage(self, path: str = "/") -> Optional[Dict]:
        """获取磁盘使用情况"""
        try:
            stat = os.statvfs(path)
            total = stat.f_blocks * stat.f_frsize
            used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
            free = stat.f_bavail * stat.f_frsize
            return {
                "total_gb": total // (1024**3),
                "used_gb": used // (1024**3),
                "free_gb": free // (1024**3),
                "percent": int((stat.f_blocks - stat.f_bfree) * 100 / stat.f_blocks),
            }
        except Exception as e:
            logger.error("获取磁盘使用率失败: %s", e)
            return None

    def get_temperature(self) -> Optional[float]:
        """获取 CPU 温度（摄氏度）"""
        temp_paths = [
            "/sys/class/thermal/thermal_zone0/temp",
            "/sys/class/hwmon/hwmon0/temp1_input",
        ]
        for path in temp_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        raw = int(f.read().strip())
                        # 通常以毫度为单位
                        return raw / 1000.0
                except Exception:
                    continue
        return None

    def check_service_status(self, service_name: str) -> Dict:
        """检查 systemd 服务状态"""
        try:
            result = subprocess.run(
                ["systemctl", "is-active", service_name],
                capture_output=True,
                text=True,
                timeout=RESPONSE_TIMEOUT,
            )
            active = result.returncode == 0
            status = result.stdout.strip()

            # 获取更多详情
            # N4：两条 systemctl 各最坏 RESPONSE_TIMEOUT(8s)，中间不喂狗就是 16s，
            # 正好顶满硬件超时、零余量（交叉审查实测 16.0s）
            self._pet_if_active()
            result = subprocess.run(
                ["systemctl", "show", service_name, "--property=ActiveState,SubState,MainPID"],
                capture_output=True,
                text=True,
                timeout=RESPONSE_TIMEOUT,
            )
            details = {}
            for line in result.stdout.strip().split("\n"):
                if "=" in line:
                    key, value = line.split("=", 1)
                    details[key] = value

            return {
                "active": active,
                "status": status,
                "details": details,
            }
        except subprocess.TimeoutExpired:
            return {"active": False, "status": "timeout", "details": {}}
        except Exception as e:
            logger.error("检查服务 %s 失败: %s", service_name, e)
            return {"active": False, "status": "error", "error": str(e), "details": {}}

    def check_network_connectivity(self) -> bool:
        """检查网络连通性。

        每个目标之间补喂一次狗：3 个目标各 2s 超时，最坏 9s，加上前后各段
        子检查很容易越过 16s 硬件窗口（N4）。

        v0.3.1.101 / M170：失败时把**每个目标**的 rc/耗时落文件日志
        （`/var/log/teslausb-net.log`）。此前只返回 False，事后无法回答
        「是哪个目标挂了、花了多久、当时哪条上行」—— 12-14 的 18 条推送全靠猜。
        """
        test_hosts = ["8.8.8.8", "1.1.1.1", "baidu.com"]
        failed = []
        for host in test_hosts:
            self._pet_if_active()
            t0 = time.monotonic()
            try:
                result = subprocess.run(
                    ["ping", "-c", "1", "-W", "2", host],
                    capture_output=True,
                    timeout=3,
                )
                dt = time.monotonic() - t0
                if result.returncode == 0:
                    return True
                failed.append("%s rc=%d %.2fs" % (host, result.returncode, dt))
            except subprocess.TimeoutExpired:
                failed.append("%s timeout %.2fs" % (host, time.monotonic() - t0))
            except Exception as e:                   # noqa: BLE001
                failed.append("%s err=%s" % (host, str(e)[:40]))
        self._log_net_probe_fail(failed)
        return False

    def _net_push_cfg(self) -> Dict:
        """读推送降噪配置（默认值兜底，缺键/坏文件都不抛）。

        缓存 NET_PUSH_CFG_TTL_S 秒：本函数在主循环里每次"恢复"才调用，但主循环
        5s 一轮，直接读 JSON 会白耗 IO。
        """
        now = time.time()
        cached = getattr(self, "_net_push_cfg_cache", None)
        if cached and now - cached[0] < NET_PUSH_CFG_TTL_S:
            return cached[1]
        cfg = {"min_down_s": NET_PUSH_MIN_DOWN_S,
               "merge_s": NET_PUSH_MERGE_S,
               "enabled": True}
        try:
            with open(SENTRY_CONFIG_FILE_WD, "r", encoding="utf-8") as f:
                conf = json.load(f) or {}
            if isinstance(conf.get("net_push_enabled"), bool):
                cfg["enabled"] = conf["net_push_enabled"]
            for key, dst in (("net_push_min_down_s", "min_down_s"),
                             ("net_push_merge_s", "merge_s")):
                v = conf.get(key)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                    cfg[dst] = int(v)
        except Exception:                            # noqa: BLE001
            pass                                     # 缺文件/坏 JSON → 全默认
        self._net_push_cfg_cache = (now, cfg)
        return cfg

    def _load_net_push_state(self) -> float:
        """上次推送时刻（wall clock）。坏文件按 0（不阻塞推送）。"""
        try:
            with open(NET_PUSH_STATE_FILE, "r", encoding="utf-8") as f:
                v = json.load(f).get("last_push_at")
            return float(v) if isinstance(v, (int, float)) else 0.0
        except Exception:                            # noqa: BLE001
            return 0.0

    def _save_net_push_state(self, at: float) -> None:
        """原子写（M114/M122：常驻进程共享状态文件必须原子替换）。"""
        d = os.path.dirname(NET_PUSH_STATE_FILE) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".netpush-", dir=d)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"last_push_at": at}, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, NET_PUSH_STATE_FILE)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:                       # noqa: BLE001
            logger.warning("推送状态写入失败（不阻塞推送）: %s", e)

    def _log_net_probe_fail(self, details) -> None:
        """三目标全挂 → 追加一条明细到文件日志（限速；轮转交 log_rotator 按天）。

        `dry_run`（`--check` 单次诊断）下不写：该模式的契约是**只读**，
        运维排障不该顺手改任何落盘状态（M161 教训的同一约束）。
        """
        if self.dry_run:
            return
        now = time.time()
        if now - getattr(self, "_net_diag_last", 0) < NET_DIAG_MIN_INTERVAL_S:
            return
        self._net_diag_last = now
        m = self.status.get("metrics") or {}
        link = m.get("wlan_link") if isinstance(m.get("wlan_link"), dict) else {}
        ctx = getattr(self, "_net_ctx", {}) or {}
        line = ("%s [net-fail] ssid=%s link=%s why=%s uptime=%s "
                "since_up=%s link_since_up=%s invalid=%s | %s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    link.get("profile") or m.get("wifi_ssid") or "-",
                    link.get("connected"),
                    (link.get("reason") or "-")[:40],
                    int(self._uptime_seconds()),
                    int(ctx.get("since_up") or 0),
                    int(ctx.get("link_since_up") or 0),
                    int(ctx.get("invalid") or 0),
                    " ; ".join(details) or "-"))
        try:
            with open(NET_DIAG_LOG, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
        except Exception as e:                       # noqa: BLE001
            logger.warning("网络探测明细写入失败: %s", e)

    def check_web_service(self, port: int = 5000) -> bool:
        """检查 Web 服务是否响应"""
        try:
            result = subprocess.run(
                ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                 f"http://localhost:{port}/", "--connect-timeout", "5", "--max-time", "5"],
                capture_output=True,
                text=True,
                timeout=RESPONSE_TIMEOUT,
            )
            code = result.stdout.strip()
            return code.startswith("2") or code.startswith("3")
        except Exception as e:
            logger.error("检查 Web 服务失败: %s", e)
            return False

    def check_tailscale_tun(self) -> Tuple[bool, str]:
        """检测 tailscaled 的 TUN 数据面是否可用（2026-12-01）。

        判据全部来自内核（`ip`），**不调 `tailscale` CLI** —— 故障时 CLI 会挂住。
        三个前置条件必须同时成立才算「该有 TUN 却坏了」，否则跳过（防误判成重启风暴）：
          1. tailscaled 在跑（未安装 / 人为停用 → 不归本检查管）
          2. 本机有默认路由（设备真没网时重启也没用）
          3. tailscale0 接口存在（未登录 / `tailscale down` / userspace 模式下
             根本不会建这个接口，此时判坏会每 5 分钟无意义重启一次）

        地址与路由都要查：只查地址会漏掉「地址在、table 52 路由丢」的变体
        （2026-11-30 / 12-01 两次事故里 table 52 都是空的）。
        """
        try:
            r = subprocess.run(["systemctl", "is-active", "tailscaled"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                return True, "tailscaled 未运行，跳过"

            # N4：下面 5 次调用各有 5s 超时，最坏 25s，必须逐次补喂
            self._pet_if_active()
            r = subprocess.run(["ip", "-4", "route", "show", "default"],
                               capture_output=True, text=True, timeout=5)
            if "default" not in r.stdout:
                return True, "无默认路由（设备未联网），跳过"

            self._pet_if_active()
            r = subprocess.run(["ip", "link", "show", "tailscale0"],
                               capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                return True, "tailscale0 接口不存在（未启用），跳过"

            self._pet_if_active()
            r = subprocess.run(["ip", "-4", "addr", "show", "tailscale0"],
                               capture_output=True, text=True, timeout=5)
            if "inet 100." not in r.stdout:
                return False, "tailscale0 丢失 100.x 地址（TUN 数据面挂起）"

            # 地址在但路由丢是同一故障的变体，必须一起查。
            # 注意：不能匹配 "100.64.0.0/10" —— 实测这台设备 table 52 里是逐 peer 的
            # /32 路由（12.127.12.0/24、100.75.189.120 dev tailscale0 ...），
            # 没有聚合条目；故障时整张表是**空**的。所以判据是「有没有 tailscale0 路由」。
            self._pet_if_active()
            r = subprocess.run(["ip", "-4", "route", "show", "table", "52"],
                               capture_output=True, text=True, timeout=5)
            if "dev tailscale0" not in r.stdout:
                return False, "table 52 无 tailscale0 路由（TUN 路由丢失）"
            return True, "TUN 正常"
        except Exception as e:
            return True, "检测异常跳过: %s" % e

    def _pet_if_active(self) -> None:
        """补喂一次硬件看门狗（硬件超时 16s，健康检查/自愈都可能超过它）。"""
        if self.watchdog_fd is not None:
            self.pet_watchdog()

    def _pre_reboot_flush(self) -> None:
        """复位前尽量把页缓存与 journal 落盘。

        硬复位会打断 journal 写入 → `.journal~` 停在 90% 处损坏 → 下次 rotate 后
        `system_journal=NULL` → 静默丢 `_UID=0` 日志（12-04 事故的整条链）。
        `sync` + `journalctl --sync` 不等于「安全关机」，但能把损坏概率压下来，
        且不像 stop journald 那样把复位前的最后取证也一起清掉。
        """
        for cmd in (["sync"], ["journalctl", "--sync"]):
            self._pet_if_active()
            try:
                subprocess.run(cmd, capture_output=True, timeout=8)
            except Exception as e:
                logger.warning("复位前落盘 %s 失败（不影响复位）: %s", cmd[0], e)
        self._pet_if_active()

    def heal_tailscale_if_needed(self) -> None:
        """TUN 数据面自愈：连续命中 → restart tailscaled，带冷却。

        不改变健康判定、不计入 max_failures；但**会占用主循环时间**，
        所以动作前后必须补喂硬件看门狗，否则「修 TUN」反而触发整机复位。

        restart 用 `--no-block`：立即返回、由 systemd 异步重启。理由：
        tailscaled 的 ExecStartPre 最多等 wlan0 60 秒，同步等待必然撑爆
        16 秒硬件窗口；异步提交后，重启结果由下一轮 check 自然验证。
        """
        ok, reason = self.check_tailscale_tun()
        if ok:
            if self._ts_bad_streak:
                logger.info("Tailscale TUN 已恢复正常")
            self._ts_bad_streak = 0
            self._ts_cooldown_noticed = False
            return

        self._ts_bad_streak += 1
        if self._ts_bad_streak >= TAILSCALE_HEAL_CONFIRM:
            logger.warning("Tailscale TUN 确认异常: %s", reason)
        else:
            # 首轮只记 info：单次抖动不值得 warning，也避免异常态刷屏
            logger.info("Tailscale TUN 疑似异常 (%d/%d): %s",
                        self._ts_bad_streak, TAILSCALE_HEAL_CONFIRM, reason)
            return

        left = TAILSCALE_HEAL_COOLDOWN - (time.time() - self._ts_last_heal)
        if left > 0:
            # 冷却期内只观察不动作：计数归零（下轮重新累计），日志只打一次防刷屏
            if not self._ts_cooldown_noticed:
                logger.warning("Tailscale 自愈进入冷却（剩余 %d 秒），期间只观察", int(left))
                self._ts_cooldown_noticed = True
            self._ts_bad_streak = 0
            return
        self._ts_cooldown_noticed = False

        logger.warning("重启 tailscaled 以重建 tailscale0 地址与路由")
        self._pet_if_active()
        try:
            # timeout 必须 ≤ 8s（硬件超时 16s，前后各喂一次狗，30s 会撑爆窗口）。
            # 命令本身带 `--no-block`，systemctl 立即返回，8s 只是保险。
            r = subprocess.run(["systemctl", "--no-block", "restart", "tailscaled"],
                               capture_output=True, text=True, timeout=8, check=False)
            if r.returncode == 0:
                logger.info("已提交 tailscaled 重启（--no-block，异步生效）")
            else:
                logger.error("提交 tailscaled 重启失败，返回 %d: %s",
                             r.returncode, (r.stderr or "").strip()[:200])
        except Exception as e:
            logger.error("提交 tailscaled 重启失败: %s", e)
        finally:
            self._ts_last_heal = time.time()
            self._ts_bad_streak = 0
            self._pet_if_active()

    # ── journald 静默停写探针（v0.3.1.96 / 方案 J1）──────────────────
    def _should_log_healthy(self, recovered: bool) -> bool:
        """心跳日志节流判定（v0.3.1.98 / M160）。

        原来每轮都写 INFO，5s 一轮 → 186 万行 / 139MB。改为：
          · 从失败恢复的那一轮 —— 必写（这是最重要的信号）
          · 常态每 HEALTHY_LOG_EVERY 轮写一条（首轮即写）
        抽成独立方法是为了能被单测覆盖：节流逻辑写死在主循环里就只能靠肉眼验证。
        """
        if recovered:
            return True
        return (self._healthy_rounds % HEALTHY_LOG_EVERY) == 1

    def probe_journald(self) -> Tuple[str, Dict]:
        """写一条唯一 tag 的日志再读回来，判断 system journal 是否还能写。

        返回 ``(state, detail)``，state ∈ ``ok`` / ``failed`` / ``unknown``：

          · ``ok``      —— 本次 nonce 出现在某条记录里，**且同一条记录** ``_UID=0``
          · ``failed``  —— 命令成功返回，但 nonce 确实没出现（或出现在非 root 记录）
          · ``unknown`` —— 命令超时/不存在/异常：**测不出来 ≠ 坏了**（M159）

        v0.3.1.97 修掉的三处判据缺陷：
          1. 原来把 ``TimeoutExpired`` 也当失败 → 卡 IO 抖动就误计数、误重启 journald；
          2. 原来用 ``"\\n_UID=0\\n" in out`` 全窗口匹配 → 窗口内任意旧记录有
             `_UID=0` 就给假绿，nonce 与 `_UID=0` 可能来自不同记录；
          3. 原来用 ``--since=-3min`` 墙钟窗口 → 本机无 RTC，NTP 校正会让窗口错位。
             改用 ``-n 200`` 取最近记录，与时钟解耦。

        ``journalctl --sync`` 仍必须在回读前执行 —— 不然读到的是 journald
        **内存视图**，「能读到」只证明内存链路通，不证明能落盘。
        """
        detail = {"nonce": None, "found": False, "uid0": False, "state": None}
        nonce = "p%d" % (int(time.time() * 1000) % 10 ** 10)
        detail["nonce"] = nonce

        def _tri(rc, err, what):
            if rc == 124:
                return "unknown", "timeout"
            if rc == 127:
                return "unknown", "missing"
            return None, ""

        try:
            w = subprocess.run(
                ["systemd-cat", "-t", JOURNALD_PROBE_TAG, "--priority=info",
                 "echo", nonce],
                capture_output=True, text=True, timeout=JOURNALD_PW_TIMEOUT,
                check=False)
            if w.returncode != 0:
                tri, why = _tri(w.returncode, w.stderr, "write")
                if tri:
                    detail["state"] = tri
                    detail["error"] = "write %s" % why
                    return tri, detail
                detail["state"] = "failed"
                detail["error"] = "write rc=%d %s" % (
                    w.returncode, (w.stderr or "").strip()[:120])
                return "failed", detail

            time.sleep(1)
            try:
                subprocess.run(["journalctl", "--sync"],
                               capture_output=True, text=True,
                               timeout=JOURNALD_PR_TIMEOUT, check=False)
            except subprocess.TimeoutExpired:
                pass   # sync 超时只影响落盘时机，不改变下面回读的结论

            try:
                r = subprocess.run(
                    ["journalctl", "-t", JOURNALD_PROBE_TAG, "-n", "200",
                     "-o", "export", "--no-pager"],
                    capture_output=True, text=True, timeout=JOURNALD_PR_TIMEOUT,
                    check=False)
            except subprocess.TimeoutExpired:
                detail["state"] = "unknown"
                detail["error"] = "read timeout"
                return "unknown", detail

            if r.returncode in (124, 127) or r.returncode not in (0, 1):
                detail["state"] = "unknown"
                detail["error"] = "read rc=%d" % r.returncode
                return "unknown", detail

            hits = [rec for rec in self._parse_export(r.stdout or "")
                    if nonce in (rec.get("MESSAGE") or "")]
            detail["found"] = bool(hits)
            detail["uid0"] = any((rec.get("_UID") or rec.get("OBJECT_UID")) == "0"
                                 for rec in hits)
            if not hits:
                detail["state"] = "failed"
                return "failed", detail
            detail["state"] = "ok" if detail["uid0"] else "failed"
            return detail["state"], detail
        except Exception as e:
            detail["state"] = "unknown"
            detail["error"] = "%s: %s" % (type(e).__name__, e)
            return "unknown", detail

    @staticmethod
    def _parse_export(text: str) -> List[Dict]:
        """把 ``journalctl -o export`` 切成记录列表。

        记录之间以空行分隔；没有 ``=`` 的行是多行字段的续行，拼回上一个键
        （否则续行会被误当成新记录，字段配对就错了）。
        """
        records, cur, last_key = [], {}, None
        for line in (text or "").splitlines():
            if not line.strip():
                if cur:
                    records.append(cur)
                    cur, last_key = {}, None
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                cur[k] = v
                last_key = k
            elif last_key:
                cur[last_key] = cur[last_key] + "\n" + line
        if cur:
            records.append(cur)
        return records

    def check_journald_if_needed(self) -> None:
        """按周期跑 journald 探针；**确认失败**才重启 journald，且带冷却与熔断。

        三条硬约束（v0.3.1.97 / M159）：
          1. **绝不整机复位**：句柄是进程状态，重启机器不解决，反而在复位瞬间
             再制造一次文件损坏（12-04 的损坏正是这么来的）。
          2. **restart 前后必须各喂一次狗**：`systemctl restart` 在 journald 卡死
             场景下可能挂满超时（原实现 25s > 16s 硬件窗口），不喂狗会让
             「修复动作」变成整机复位 —— 恰好是本函数要防的失败模式。
             改用 `--no-block`（提交即返回），超时压到 10s。
          3. **测不出来不动手**：``unknown`` 只累计 unknown 计数并告警，
             不计入 fail_streak、不重启。把测量失败当故障会引发无谓重启。
        """
        now = time.monotonic()
        if self._jprobe_last and (now - self._jprobe_last) < JOURNALD_PROBE_INTERVAL:
            return
        self._jprobe_last = now

        self._pet_if_active()
        try:
            state, detail = self.probe_journald()
        finally:
            self._pet_if_active()

        if state == "ok":
            recovered = self._jprobe_fail
            self._jprobe_fail = 0
            self._jprobe_unknown = 0
            self._jprobe_last_ok = time.time()
            up = self._uptime_seconds()
            self._jprobe_last_ok_up = up if up else 0.0
            if recovered or self._journald_metric.get("state") in ("broken", "failed"):
                logger.info("journald 探针恢复（此前连续失败 %d 次）", recovered)
                self._notify_wecom("【A7Z】journald 已恢复可写（此前连续失败 %d 次）"
                                   % recovered)
            self._journald_metric = {"ok": True, "fail_streak": 0,
                                     "unknown_streak": 0, "state": "ok"}
            self._save_journald_probe_state("ok", detail, "")
            return

        if state == "unknown":
            self._jprobe_unknown += 1
            logger.warning("journald 探针测不出来（连续 %d 次）: %s —— 不动 journald",
                           self._jprobe_unknown, detail.get("error") or "")
            if self._jprobe_unknown >= JOURNALD_PROBE_UNKNOWN_LIMIT:
                if now - self._jprobe_notify_at >= JOURNALD_BROKEN_NOTIFY:
                    self._jprobe_notify_at = now
                    self._notify_wecom(
                        "【A7Z】journald 探针连续 %d 次测不出来（非确认故障，"
                        "未做处置）：%s" % (self._jprobe_unknown,
                                            detail.get("error") or ""))
            self._journald_metric = {"ok": None, "fail_streak": self._jprobe_fail,
                                     "unknown_streak": self._jprobe_unknown,
                                     "state": "unknown"}
            self._save_journald_probe_state("unknown", detail, "")
            return

        # state == "failed"
        self._jprobe_unknown = 0
        self._jprobe_fail += 1
        logger.warning("journald 探针失败（连续 %d 次）: %s",
                       self._jprobe_fail, detail.get("error") or detail)
        action = ""
        broken = self._jprobe_fail >= JOURNALD_PROBE_ESCALATE

        if broken:
            # 熔断：确认重启无效后只告警，不再每轮重启（防 restart 风暴）
            action = "BROKEN(no more restart)"
            if now - self._jprobe_notify_at >= JOURNALD_BROKEN_NOTIFY:
                self._jprobe_notify_at = now
                self._notify_wecom(
                    "【A7Z】journald 连续 %d 次写不进去且重启无效，已熔断（不再自动"
                    "重启）。请人工介入：journalctl --verify / "
                    "systemctl status systemd-journald" % self._jprobe_fail)
                logger.critical("journald 连续失败 %d 次且重启无效 → BROKEN 熔断",
                                self._jprobe_fail)
        elif self._jprobe_fail >= JOURNALD_PROBE_FAIL_LIMIT:
            if now - self._jprobe_restart_at < JOURNALD_RESTART_COOLDOWN:
                action = "restart_cooldown(%.0fs)" % (
                    JOURNALD_RESTART_COOLDOWN - (now - self._jprobe_restart_at))
                logger.warning("journald 仍写不进去，但处于重启冷却期，跳过（%s）",
                               action)
            else:
                action = self._restart_journald_safely()
                self._jprobe_restart_at = now
                # 重启后不等 5 分钟：清零间隔让下一轮立刻复探（L3）
                self._jprobe_last = 0.0
                self._notify_wecom(
                    "【A7Z】journald 连续 %d 次写不进去，已重启 journald（%s）"
                    % (self._jprobe_fail, action))

        self._journald_metric = {"ok": False, "fail_streak": self._jprobe_fail,
                                 "unknown_streak": self._jprobe_unknown,
                                 "state": "broken" if broken else "failed",
                                 "detail": {k: detail.get(k) for k in
                                            ("nonce", "found", "uid0", "error")}}
        self._save_journald_probe_state(
            "broken" if broken else "failed", detail, action)

    def _restart_journald_safely(self) -> str:
        """重启 journald —— 前后各喂一次狗，`--no-block` 提交即返回。

        `systemctl restart` 在 journald 卡死时会挂住等 job 完成；不喂狗地等
        超过 16s 就是整机复位。`--no-block` 只提交 job，正常 <1s 返回。
        """
        self._pet_if_active()
        try:
            r = subprocess.run(["systemctl", "restart", "--no-block",
                                "systemd-journald"],
                               capture_output=True, text=True, timeout=10,
                               check=False)
            rc = r.returncode
            err = (r.stderr or "").strip()[:120]
        except Exception as e:
            rc, err = -1, "%s: %s" % (type(e).__name__, e)
        finally:
            self._pet_if_active()
        if rc == 0:
            logger.warning("已提交 restart systemd-journald（--no-block）")
            return "restart_journald:submitted"
        logger.error("提交 restart systemd-journald 失败 rc=%s: %s", rc, err)
        return "restart_journald:rc=%s %s" % (rc, err)

    def _wecom_key(self) -> str:
        """读企微 webhook key（缓存）。读不到返回空串。

        为什么不复用 ``sentry_notify_queue``：那是独立 daemon，
        兜底组件依赖被兜底组件 = 一个挂了另一个也挂。
        """
        if self._wecom_key_cached is not None:
            return self._wecom_key_cached
        key = ""
        try:
            cfg = {}
            if os.path.isfile(JOURNALD_ALERT_CFG):
                with open(JOURNALD_ALERT_CFG, "r", encoding="utf-8") as f:
                    cfg = json.load(f) or {}
            for name in JOURNALD_ALERT_KEY_NAMES:
                if cfg.get(name):
                    key = str(cfg[name]).strip()
                    break
        except Exception as e:
            logger.warning("读取企微 key 失败（不阻断探针）: %s", e)
        self._wecom_key_cached = key
        return key

    def _notify_wecom(self, text: str) -> None:
        """最外层告警：journal 本身可能已不可信，必须走带外通道。

        只用标准库直连 webhook，5s 超时，前后喂狗，任何失败只记日志。
        """
        key = self._wecom_key()
        if not key:
            logger.warning("未配置企微 webhook key，告警仅落状态文件: %s", text[:80])
            return
        try:
            import urllib.request
            payload = json.dumps(
                {"msgtype": "text", "text": {"content": text}},
                ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + key,
                data=payload, headers={"Content-Type": "application/json"})
            self._pet_if_active()
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read(256)
            finally:
                self._pet_if_active()
        except Exception as e:
            logger.warning("企微告警投递失败（不影响探针）: %s", e)

    @staticmethod
    def _uptime_seconds() -> float:
        """开机时长（秒）。本机无 RTC，任何「经过多久」都该用它而不是墙钟差值。"""
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return float((f.read() or "0").split()[0] or 0)
        except (OSError, ValueError):
            return 0.0

    def _save_journald_probe_state(self, state: str, detail: Dict,
                                   action: str) -> None:
        """探针结果落持久文件 —— journal 已不可信，不能只写日志。原子写。"""
        try:
            path = JOURNALD_PROBE_STATE_FILE
            os.makedirs(os.path.dirname(path), exist_ok=True)
            rec = {
                "ts": int(time.time()),
                "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
                "state": state,
                "ok": state == "ok",
                "fail_streak": self._jprobe_fail,
                "unknown_streak": self._jprobe_unknown,
                "last_ok_ts": int(self._jprobe_last_ok) if self._jprobe_last_ok else 0,
                "last_ok_uptime_s": round(self._jprobe_last_ok_up, 1),
                "uptime_s": round(self._uptime_seconds(), 1),
                "action": action,
                "detail": detail,
            }
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception as e:
            logger.error("写 journald 探针状态失败: %s", e)

    def ensure_tailscale_wait_unit(self) -> None:
        """同步「等 wlan0 拿到 IP」的脚本与 drop-in（幂等，2026-12-01）。

        源文件随升级包发到版本目录 services/，但 /usr/local/bin 与
        /etc/systemd/system/tailscaled.service.d/ 属于系统路径，升级不会碰，
        所以每次守护进程启动时比对内容、不一致才覆盖。

        任何异常都不向上抛：drop-in 用 `ExecStartPre=-...`，本函数失败最多让
        「开机等待」失效（退化为原行为），绝不影响 tailscaled 启动。
        """
        pairs = [
            (os.path.join(TAILSCALE_UNIT_SRC_DIR, "wait-wlan-ip.sh"),
             TAILSCALE_WAIT_SCRIPT_DST, 0o755),
            (os.path.join(TAILSCALE_UNIT_SRC_DIR, "tailscaled-wait-wlan.conf"),
             TAILSCALE_DROPIN_DST, 0o644),
        ]
        changed = False
        for src, dst, mode in pairs:
            try:
                if not os.path.exists(src):
                    logger.warning("Tailscale 单元源文件缺失，跳过: %s", src)
                    continue
                need = True
                if os.path.exists(dst):
                    try:
                        with open(src, "rb") as f1, open(dst, "rb") as f2:
                            need = f1.read() != f2.read()
                    except Exception:
                        need = True
                if not need:
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                # 原子写（M114/M122）：写同目录临时文件再 os.replace，
                # 避免掉电/硬件复位时在 /etc/systemd 或 /usr/local/bin 留下半截文件。
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst),
                                           prefix=".tmp-tsunit-")
                try:
                    with os.fdopen(fd, "wb") as out, open(src, "rb") as fin:
                        shutil.copyfileobj(fin, out)
                        out.flush()
                        os.fsync(out.fileno())
                    os.chmod(tmp, mode)
                    os.replace(tmp, dst)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                changed = True
                logger.info("已同步 Tailscale 单元文件: %s", dst)
            except Exception as e:
                logger.error("同步 %s 失败（不影响 tailscaled 启动）: %s", dst, e)

        if changed:
            try:
                subprocess.run(["systemctl", "daemon-reload"],
                               capture_output=True, text=True, timeout=5, check=False)
                logger.info("daemon-reload 完成（tailscaled 单元已更新，下次启动生效）")
            except Exception as e:
                logger.error("daemon-reload 失败: %s", e)

    # ── 网络判死（v0.3.1.99 / M161 重构；设计动机见常量区注释）──────────
    def wlan_link_info(self) -> Tuple[bool, str, str]:
        """wlan0 链路是否可用。返回 (可用, 当前 profile 名, 不可用原因)。

        `nmcli -t -f GENERAL.STATE,GENERAL.CONNECTION device show wlan0` 输出形如
        `GENERAL.STATE:100 (connected)` 与 `GENERAL.CONNECTION:HomeWiFi`。
        只有 100（connected）**且拿到 IPv4** 才算链路可用。

        必须用 `-t -f`：默认输出带表头与对齐空白，跨 NM 版本不稳定。
        `-t` 的分隔符是 ':'，所以按**第一个** ':' 切分（profile 名里可能有 ':'）。
        """
        try:
            r = subprocess.run(
                ["nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION",
                 "device", "show", WLAN_IFACE],
                capture_output=True, text=True, timeout=5)
        except Exception as e:
            return False, "", "nmcli 调用失败: %s" % e
        if r.returncode != 0:
            return False, "", "nmcli 失败(rc=%d): %s" % (
                r.returncode, (r.stderr or "").strip()[:80])

        state, conn = "", ""
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("GENERAL.STATE:"):
                state = line.split(":", 1)[1].strip()
            elif line.startswith("GENERAL.CONNECTION:"):
                conn = line.split(":", 1)[1].strip()
        code = (state.split(" ", 1)[0] or "").strip()
        if code != "100":
            return False, conn, "wlan0 未关联（GENERAL.STATE=%s）" % (state or "?")
        if not conn or conn == "--":
            return False, "", "wlan0 已关联但 profile 名为空"

        # 链路层 100 不等于「拿到地址」：DHCP 卡住时 NM 也会短暂报 connected。
        # 没有 IPv4 → 仍按「链路不可用」处理（处置走 device connect 重试 DHCP）。
        try:
            r2 = subprocess.run(["ip", "-4", "addr", "show", WLAN_IFACE],
                                capture_output=True, text=True, timeout=5)
            if "inet " not in (r2.stdout or ""):
                return False, conn, "wlan0 已关联但无 IPv4（DHCP 未完成）"
        except Exception as e:
            return False, conn, "读取 wlan0 地址失败: %s" % e
        return True, conn, ""

    # 网络判死状态字段（全 0 = 一切正常）：
    #   since_up         本轮「链路已连但出不去」起点（/proc/uptime 秒）
    #   since_wall       同一时刻的墙钟（只供人读，不参与判定）
    #   link_since_up    本轮「链路未关联」起点（uptime）
    #   invalid          连续无效处置次数
    #   last_remedy_at   上次处置的墙钟（冷却用）
    #   last_remedy_up   上次处置时的 uptime
    #   first_remedy_at  本轮首次处置的墙钟（只供人读）
    #   first_remedy_up  本轮首次处置的 uptime —— **2 小时兜底用它计时**，
    #                    墙钟会因无 RTC 冷启动 + NTP 校正整体跳变，不能参与判定
    #   last_fallback_at 上次兜底复位的墙钟（24h 间隔，跨重启必须用墙钟）
    #   fallback_pending 兜底复位后尚未判定有效性
    #   fallback_armed   已决定兜底复位、等主循环走「连续不健康」通道
    #   armed_up         置 armed 时的 uptime —— 用来识别「armed 之后真的重启过了」，
    #                    否则重启后 armed 仍在 → 立刻又判致命 → 重启循环
    #   untrusted_fallbacks 墙钟未校正时期已执行的兜底复位次数（次数上限兜住 24h 限制）
    NET_STATE_FIELDS = ("since_up", "since_wall", "link_since_up", "invalid",
                        "last_remedy_at", "last_remedy_up", "first_remedy_at",
                        "first_remedy_up", "last_fallback_at", "fallback_pending",
                        "fallback_armed", "armed_up", "untrusted_fallbacks")

    def _net_state(self) -> Dict:
        """读网络判死状态。

        读失败/不可解析一律按「全新一轮」处理 —— 最坏后果是窗口重新计时
        （多等 10 分钟），绝不能反过来提前复位。
        """
        st = {k: 0 for k in self.NET_STATE_FIELDS}
        raw = ""
        try:
            with open(NET_STATE_FILE, "r", encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            raw = ""
        if raw.strip():
            try:
                d = json.loads(raw)
            except ValueError:
                logger.warning("网络判死状态不可解析，按全新一轮处理: %r", raw[:80])
                d = None
            if isinstance(d, dict):
                for k in self.NET_STATE_FIELDS:
                    v = d.get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        st[k] = v
                return st

        # 旧文件迁移（v0.3.1.91~.98）：`{"at": 上次因网络复位时刻}` 或裸浮点。
        # 迁移到 last_fallback_at，避免升级瞬间就满足 24h 间隔而立刻复位。
        try:
            with open(NET_STATE_LEGACY_FILE, "r", encoding="utf-8") as f:
                legacy = (f.read() or "").strip()
            at = 0.0
            if legacy:
                if legacy.startswith("{"):
                    at = float((json.loads(legacy) or {}).get("at") or 0)
                else:
                    at = float(legacy)
            if at > 0:
                st["last_fallback_at"] = at
                logger.info("已迁移旧网络复位记录：上次网络复位 %s",
                            time.strftime("%Y-%m-%d %H:%M:%S",
                                          time.localtime(at)))
                # v0.3.1.99 补修（M162，真机复现）：本函数一轮内会被调用两次
                # （_verify_fallback_reboot 一次、_net_watch 一次）。只改内存的话，
                # 第一次的迁移值会被第二次重新读出的全 0 覆盖 —— 真机实测结果是
                # 「日志说已迁移、文件里 last_fallback_at=0」，而旧文件当时已被删，
                # 24h 限流信息永久丢失。所以必须在读到的同一刻落盘。
                #
                # 旧文件**刻意不删**：新文件一旦存在，本函数会提前 return、永不读
                # 它。留着它的唯一用处是：新文件损坏/被删时，还能从旧记录里把
                # **`last_fallback_at` 这一个字段**恢复出来 —— 本函数只读 legacy
                # 的 `at`，其余字段（`invalid` / `untrusted_fallbacks` 等）一律不
                # 迁移、仍是 0（v0.3.1.100 审查实测纠正，此前误写成「计数也能恢复」）。
                #
                # ⚠️ 但它**不是安全兜底**（v0.3.1.100 审查纠正）：legacy 里的时间戳
                # 必然很旧，而 `_fallback_gap_blocked()` 的判据是
                # `last_fallback_at + 24h > now` 才拦 —— 远古值算出来是负数，直接
                # 放行。所以「新文件损坏 + legacy 复活」会让 24h 限流被绕过一次。
                # 真要保守得给迁移值打「不可信」标记走次数上限，本版未做，属已知取舍。
                # （M159：修复动作不能自己违反它要修的约束。）
                if not self.dry_run:
                    self._save_net_state(st)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return st

    def _save_net_state(self, st: Dict) -> None:
        """原子写（mkstemp + os.replace）。

        复位瞬间进程可能被硬件看门狗 kill，写一半读回来会变成「全新一轮」→
        2 小时兜底窗口与 24h 间隔一起丢失 → 立刻二次复位。必须原子替换。
        """
        d = os.path.dirname(NET_STATE_FILE) or "."
        try:
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".netstate-", dir=d)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(st, f)
                    f.flush()
                    # 复位瞬间可能被硬件看门狗 kill：不 fsync 会读到「空/半截」文件，
                    # 那时会被当成「全新一轮」→ 2 小时窗口与 24h 间隔一起丢失
                    os.fsync(f.fileno())
                os.replace(tmp, NET_STATE_FILE)
                # v0.3.1.100 审查：成功即复位告警开关。否则一次瞬时失败（磁盘
                # 短暂满 / 只读重挂）会让这个**常驻数周**的进程此后不再报任何
                # 真实写失败 —— 限流不能变成永久静音。
                type(self)._netstate_write_warned = False
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as e:
            # v0.3.1.100：`_net_state()` 迁移旧记录后会调本函数，而它一轮内被调
            # 两次、每次 5s 一轮 —— 目录真的不可写时这条 warning 会刷到 3.4 万行/天
            # （正是 M160 刚治好的病）。改为「连续失败只报一次」：失败本身仍然每轮
            # 重试（磁盘恢复后能自愈），写成功一次就重新武装开关。
            if not type(self)._netstate_write_warned:
                type(self)._netstate_write_warned = True
                logger.warning("网络判死状态写入失败（窗口可能重算，不阻止处置；"
                               "写成功一次即恢复告警）: %s", e)

    def _vehicle_driving(self) -> Tuple[bool, str]:
        """车在行驶？返回 (是否行驶, 说明)。

        说明非空但返回 False = 车态不可信（快照不可读/过期），**允许重连**。
        判据与 v0.3.1.91 相同（age_s 与文件 mtime 双校验）：`age_s` 是文件内字段，
        文件本身可能是几小时前写的（guard 线程死了），只看 age_s 会把
        「一小时前的 age_s=60」当成新鲜证据。
        """
        try:
            with open(GUARD_STATUS_FILE, "r", encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, ValueError) as e:
            return False, "guard 快照不可读（%s），车态未知" % e
        try:
            if time.time() - os.path.getmtime(GUARD_STATUS_FILE) > 600:
                return False, "guard 快照文件过期（mtime），车态未知"
        except OSError as e:
            return False, "guard 快照 mtime 读取失败（%s），车态未知" % e
        v = snap.get("vehicle") if isinstance(snap.get("vehicle"), dict) else {}
        age = v.get("age_s")
        if not isinstance(age, (int, float)) or age > 600:
            return False, "guard 车态过期（age_s=%s），车态未知" % age
        if str(v.get("state") or "").strip().lower() == "driving":
            return True, "车在行驶（state=driving）"
        sp = v.get("speed")
        if isinstance(sp, (int, float)) and sp > 3:
            return True, "车在行驶（speed=%s）" % sp
        return False, ""

    def _net_remedy_allowed(self, st: Dict, now_up: float) -> Tuple[bool, str]:
        """处置护栏：返回 (是否允许, 否决原因)。

        两类动作（重连 / 兜底复位）共用同一入口，但判据分级：
          · 冷却：距上次处置 < NET_REMEDY_COOLDOWN → 否决
          · 熔断：连续 NET_REMEDY_MAX_INVALID 次无效且未满 NET_REMEDY_BREAKER_S
            → 否决；满了就把计数清零重新开始（否则一次连败会永久停用）
          · 车在行驶（state=driving 或 speed>3）→ 否决（开出去脱热点是常态）
          · guard 快照不可读/过期 → **不否决**，只在 metrics 里留痕。
            刻意放宽：快照过期说明 sentry 侧也有问题，若因此连「重连」都不做，
            等于连最轻的手段一起放弃；兜底复位另有 2 小时窗口兜着。

        冷却用 **uptime** 计，不用墙钟：本机无 RTC，NTP 校正会让墙钟整体跳变，
        一次前跳就能让「刚处置过」变成「很久以前处置过」，冷却直接失效。
        """
        last_wall = float(st.get("last_remedy_at") or 0)
        last_up = float(st.get("last_remedy_up") or 0)
        invalid = int(st.get("invalid") or 0)
        elapsed = None
        if last_up > 0 and now_up > 0:
            elapsed = now_up - last_up
        elif last_wall > 0:
            elapsed = time.time() - last_wall   # uptime 读不到时的退路
        if elapsed is not None:
            breaker = invalid >= NET_REMEDY_MAX_INVALID
            gap = NET_REMEDY_BREAKER_S if breaker else NET_REMEDY_COOLDOWN
            if elapsed < gap:
                left = int((gap - max(0.0, elapsed)) / 60) + 1
                if breaker:
                    return False, ("熔断中（剩余 %d 分钟，已连续 %d 次处置无效）"
                                   % (left, invalid))
                return False, ("冷却中（剩余 %d 分钟，累计无效处置 %d 次）"
                               % (left, invalid))
            if breaker:
                # 熔断到期：清零重新开始，否则会永远卡在「熔断」分支
                st["invalid"] = 0
                logger.info("网络处置熔断到期，无效计数清零，重新开始重连")

        driving, why = self._vehicle_driving()
        if driving:
            return False, why
        if why:
            self.status["metrics"]["net_guard_note"] = why
        return True, ""

    def _fallback_gap_blocked(self, st: Dict, now: float) -> str:
        """兜底复位的间隔限制。返回空串 = 允许，否则返回否决原因。

        「24h 内最多一次」只有墙钟可信时才成立：兜底发生在断网期间，此时 NTP
        还没校时，写下的 `last_fallback_at` 是假时间（2026-04-13）。用「真实现在」
        减「假过去」恒为巨大 → 间隔永远满足 → 24h 限制形同虚设（审查已复现）。

        所以分两种口径：
          · 墙钟可信（不早于本文件 mtime）→ 按 24h 判
          · 不可信 → 按**次数**兜底：本轮未校时时期最多 2 次，等 verify 阶段
            网络恢复、时钟校正后再把时间戳改写成真实值
        """
        if not self._clock_trusted():
            n = int(st.get("untrusted_fallbacks") or 0)
            if n >= NET_UNTRUSTED_FALLBACK_MAX:
                return ("时钟未校正（无 RTC）且本轮已兜底复位 %d 次 → 不再复位，"
                        "等网络恢复校时后再计时" % n)
            return ""
        last_fb = float(st.get("last_fallback_at") or 0)
        if last_fb <= 0:
            return ""
        gap_left = (last_fb + NET_FALLBACK_REBOOT_GAP) - now
        if gap_left > 0:
            return ("兜底复位间隔未到（剩余 %d 分钟，24h 内仅一次）"
                    % (int(gap_left / 60) + 1))
        return ""

    def _clock_trusted(self) -> bool:
        """墙钟是否可信（本机没有 RTC，冷启动会从 2026-04-13 恢复）。

        判据：墙钟不得早于**本文件的 mtime**。升级包是 tar 打的，保留了构建机
        的真实时间，所以「文件 mtime」是一个不依赖本机时钟的时间锚点。
        否则会出现：断网期间写下的 `last_fallback_at` 是假时间（2026-04-13），
        真实时间减它恒为巨大 → 「24h 内最多一次」形同虚设（交叉审查已用桩复现）。
        """
        try:
            ref = os.path.getmtime(__file__)
        except OSError:
            return True                 # 读不到锚点就不阻断，宁可放行也不误锁
        return time.time() >= ref - 86400

    def _run_nmcli(self, args: List[str], timeout: int = 8) -> Tuple[bool, str]:
        """跑一条 nmcli，返回 (是否成功, 输出摘要)。

        **timeout 必须 ≤ 8 秒**：硬件看门狗 16s 超时，这个调用前后各喂一次狗，
        实测 nmcli 卡 17s 就会触发整机复位 —— 恰好在最需要修复的时刻。
        nmcli 自带 `--wait 5` 限制它内部等待，外部 timeout 只是保险。
        """
        cmd = ["nmcli", "--wait", "5"] + list(args)
        self._pet_if_active()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            out = ((r.stdout or "") + (r.stderr or "")).strip().replace("\n", " ")
            return r.returncode == 0, out[:120]
        except Exception as e:
            return False, str(e)[:120]
        finally:
            self._pet_if_active()

    def _net_remedy(self, st: Dict, profile: str, link_ok: bool) -> str:
        """执行一次网络处置，返回人类可读结果。**不动整机、不动 NetworkManager**。

        M53：禁 `systemctl restart NetworkManager`（会连带打断 AP+STA 与 Web）。

        为什么是「先 down 再 up」而不是只 up：对**已激活**的连接，`nmcli
        connection up` 往往是空操作（NM 直接返回 successfully activated，
        不重建数据面），只 up 等于把「处置无效」当常态、必然攒满 3 次。
        先 down 打断再 up 重建（重跑 DHCP、重选 BSSID）。
        up 失败时补一次 `device connect`，避免「down 成功、up 失败」把设备
        留在断网状态干等下一个 10 分钟。
        """
        if link_ok and profile:
            down_cmd = ["connection", "down", profile]
            up_cmd = ["connection", "up", profile]
        else:
            down_cmd = ["device", "disconnect", WLAN_IFACE]
            up_cmd = ["device", "connect", WLAN_IFACE]

        ok0, _out0 = self._run_nmcli(down_cmd)
        ok, out = self._run_nmcli(up_cmd)
        fallback_note = ""
        if not ok:
            ok2, out2 = self._run_nmcli(["device", "connect", WLAN_IFACE])
            if not ok2:
                fallback_note = "｜兜底 device connect 也失败: %s" % out2
            ok = ok2

        now = time.time()
        up = self._uptime_seconds()
        st["last_remedy_at"] = now
        st["last_remedy_up"] = up
        if not st.get("first_remedy_at"):
            st["first_remedy_at"] = now
        # 两个标记必须**各自独立**补：verify 阶段清掉 first_remedy_up 后，
        # 若这里只在 first_remedy_at 为空时写，uptime 会永远补不回来 →
        # elapsed 恒为 0 → 2 小时兜底永久失效（交叉审查已复现）。
        if not st.get("first_remedy_up"):
            st["first_remedy_up"] = up
        st["invalid"] = int(st.get("invalid") or 0) + 1
        # 刻意**不**重置 since_up：让 metrics 里的「已持续 N 分钟」保持真实
        # （否则每次处置后归零，看起来像「刚断网」）。重复处置由
        # NET_REMEDY_COOLDOWN 挡住，不依赖窗口重置。

        detail = "nmcli %s（先 %s=%s）→ %s%s" % (
            " ".join(up_cmd), " ".join(down_cmd),
            "成功" if ok0 else "失败",
            "成功" if ok else ("失败：" + out), fallback_note)
        logger.warning("网络处置第 %d 次：%s", st["invalid"], detail)
        self.status["metrics"]["net_remedy"] = detail
        self._notify_wecom("【A7Z】网络不通，第 %d 次自动处置：%s" % (st["invalid"], detail))
        return detail

    def _verify_fallback_reboot(self, network_ok: bool) -> None:
        """判定「上次兜底复位是否有效」，每次启动只判一次。

        时机：开机满 NET_FALLBACK_VERIFY_S 后的第一轮检查。用 uptime 而非墙钟 ——
        本机无 RTC，冷启动读到 2026-04-13，NTP 校正后墙钟整体跳变。
        有效 → 清无效计数与 2 小时窗口起点，保留 last_fallback_at（24h 间隔仍有效）
        无效 → 清 armed、24h 内不再复位，只告警
        """
        if self._fallback_verified:
            return
        if self.dry_run:
            return                      # --check 只读：不判定、不落盘
        st = self._net_state()
        if not st.get("fallback_pending"):
            self._fallback_verified = True
            return
        up = self._uptime_seconds()
        if up < NET_FALLBACK_VERIFY_S:
            return                      # 刚起来，还没到判定窗口
        self._fallback_verified = True
        st["fallback_pending"] = 0
        st["fallback_armed"] = 0
        st["armed_up"] = 0
        if network_ok:
            logger.info("兜底复位有效：网络已恢复 → 无效计数清零")
            st["invalid"] = 0
            st["first_remedy_at"] = 0
            st["first_remedy_up"] = 0
            # 此刻网络已通，NTP 大概率已把墙钟校正 —— 把复位时间戳改成真实值，
            # 否则 24h 间隔会一直拿假时间比（无 RTC）。
            if self._clock_trusted():
                st["last_fallback_at"] = time.time()
                st["untrusted_fallbacks"] = 0
        else:
            logger.critical("兜底复位无效（开机 %d 分钟仍无网）→ 停止自动复位（有网校时后"
                            "按 24h 计时，未校时时按次数上限）", int(up / 60))
            # 复位没救活：2 小时窗口必须重新起算，否则 first_remedy_up 留在旧值
            # （重启后已被回绕检查清 0）而 first_remedy_at 非 0 → 两个标记不同步，
            # elapsed 恒为 0 → 兜底永久失效（审查已复现）
            st["first_remedy_at"] = 0
            st["first_remedy_up"] = 0
            self._notify_wecom(
                "【A7Z】兜底复位无效：开机 %d 分钟仍无网络，已停止自动复位。\n"
                "疑似热点/运营商侧问题，请人工检查 MIFI。" % int(up / 60))
        self._save_net_state(st)

    def _armed_gate(self, st: Dict, dry: bool) -> bool:
        """armed 期间的统一把关。返回 True = 保持致命，继续走复位流程。

        车在行驶 → 撤销本次兜底。**两个分支都要过这道闸**：armed 期间链路掉了
        会走 link_down 分支，那里若不复查，等于「开着车整机复位」。

        撤销时把额度退回去（`last_fallback_at` 与次数上限都退），否则一次撤销白烧
        一次 24h 额度；无 RTC 时两次撤销就让兜底永久停摆（交叉审查已复现）。
        """
        driving, why_v = self._vehicle_driving()
        if not driving:
            return True
        logger.warning("兜底复位待执行，但%s → 撤销本次兜底，等停车后重新计时", why_v)
        st["fallback_armed"] = 0
        st["armed_up"] = 0
        st["fallback_pending"] = 0
        st["last_fallback_at"] = 0
        # 只退还「次数上限」的额度：墙钟可信时用的是 last_fallback_at，不涉及计数
        if not self._clock_trusted():
            st["untrusted_fallbacks"] = max(
                0, int(st.get("untrusted_fallbacks") or 0) - 1)
        if not dry:
            self._save_net_state(st)
        return False

    def _net_watch(self, network_ok: bool, link_ok: bool, profile: str,
                   link_why: str, dry_run: bool = False) -> None:
        """网络判死主逻辑（v0.3.1.99 / M161）。只写 self.status，不返回值。

        三态：
          ok          能出去 → 清所有窗口/计数，必要时补一条「已恢复」
          link_down   wlan0 未关联 → 上游问题，走 device connect，**不参与兜底复位**
          unreachable 链路已连但出不去 → 本机侧问题：10 分钟窗口 → 重连 → 2 小时兜底

        dry_run=True（`--check` 单次诊断）：只填 metrics / issues / 日志，
        **不处置、不写状态文件、不告警** —— 否则运维排障会顺手把设备 arm 成待复位。
        """
        m = self.status["metrics"]
        dry = bool(dry_run or self.dry_run)
        if dry:
            m["net_dry_run"] = True
        # 顺序要紧：先做「上次兜底复位是否有效」判定（它会写状态文件），
        # 再读状态 —— 反过来会把它的修改用内存里的旧副本覆盖掉。
        self._verify_fallback_reboot(network_ok)
        st = self._net_state()
        # M170：留给 `_log_net_probe_fail` 做上下文（探测在下一轮开始时先跑，
        # 拿到的是上一轮窗口快照 —— 差一个 5s tick，对定位「哪一轮开始断」足够）
        self._net_ctx = dict(st)
        now_up = self._uptime_seconds()

        # 状态文件里的起点比当前 uptime 还大 = 中间重启过，窗口天然失效。
        # now_up<=0 表示 /proc/uptime 读失败，此时**不能**拿它做比较，
        # 否则会把所有窗口清掉、兜底窗口静默归零（必须留痕）。
        if now_up <= 0:
            logger.warning("读取 /proc/uptime 失败（返回 %r）→ 本轮不做窗口换算，"
                           "兜底计时可能停滞", now_up)
            m["net_uptime_unknown"] = True
        else:
            for k in ("since_up", "link_since_up", "first_remedy_up"):
                if st[k] and st[k] > now_up:
                    st[k] = 0
            # armed 是「等待主循环走复位流程」的临时标志。重启后它必须立刻失效，
            # 否则重启后第一轮就判致命 → 连续 3 次 → 再复位 → 重启循环。
            if st["armed_up"] and st["armed_up"] > now_up:
                logger.warning("兜底复位已发生（armed_up=%.0f > uptime=%.0f）→ 解除 armed",
                               st["armed_up"], now_up)
                st["fallback_armed"] = 0
                st["armed_up"] = 0

        if network_ok:
            down_s = 0
            if st["since_up"] and now_up > 0:
                down_s = int(now_up - st["since_up"])
            elif st["link_since_up"] and now_up > 0:
                down_s = int(now_up - st["link_since_up"])
            if down_s or st["invalid"]:
                # M170：判据与「推送」分开 —— 日志永远记，推送按规则收敛
                duration = ("%d 秒" % down_s) if down_s < 60 else ("%d 分钟" % (down_s // 60))
                inv = int(st["invalid"])
                cfg = self._net_push_cfg()
                push = bool(inv > 0) or down_s >= cfg["min_down_s"]
                reason = "处置过(%d 次)" % inv if inv else "达阈值(%ds)" % cfg["min_down_s"]
                if push and not cfg["enabled"]:
                    push, reason = False, "推送已禁用(net_push_enabled=false)"
                if push and inv == 0:
                    last = getattr(self, "_net_push_last_at", 0.0)
                    if not last:
                        last = self._load_net_push_state()
                    delta = time.time() - last if last else None
                    if last and delta is not None and delta < 0:
                        # 无 RTC：时钟回拨会让 last 落在未来。不能拿它挡真实推送，
                        # 但也要留痕（M169 同型：时钟不可信时选保守方向）
                        logger.warning("上次推送时刻在未来（last=%.0f，疑似时钟回拨）→ 本轮不合并", last)
                    elif (last and delta is not None and delta < cfg["merge_s"]
                          and down_s < cfg["merge_s"]):
                        # 只在「短断开」时合并：断开本身已经超过合并窗口（例如 10 分钟
                        # 真断网）必须推，不能被"5 分钟前推过一次"吞掉（交叉审查指出）
                        push = False
                        reason = "已合并(%ds 内推过)" % int(delta)
                logger.info("网络已恢复（断开 %s，累计处置 %d 次）→ %s",
                            duration, inv,
                            ("推送：" + reason) if push else ("不推送：" + reason))
                if push and not dry:
                    self._notify_wecom(
                        "【A7Z】网络已恢复：断开 %s，期间自动处置 %d 次。"
                        % (duration, inv))
                    self._net_push_last_at = time.time()
                    self._save_net_push_state(self._net_push_last_at)
            st["since_up"] = 0
            st["link_since_up"] = 0
            st["invalid"] = 0
            st["first_remedy_at"] = 0
            st["first_remedy_up"] = 0
            # 只有「复位还没真的发生」时才撤销 pending（同一开机内网络自愈，
            # armed 仍在）。重启后的第一轮 armed 已被 armed_up 检查清掉，
            # pending 必须留着让 10 分钟后的 verify 校正 last_fallback_at、
            # 清次数上限 —— 否则 24h 间隔永远拿假时间比，等于没限流。
            arm_pending = bool(st["fallback_armed"])
            st["fallback_armed"] = 0
            st["armed_up"] = 0
            if arm_pending and now_up > 0:
                # uptime 读不到时无法区分「同一开机自愈」与「刚重启完」，
                # 此时宁可留着 pending 让 verify 处理，也不要丢掉 24h 校正机会
                st["fallback_pending"] = 0
            if self._clock_trusted():
                # 时钟还没校正时不动次数上限：NTP 不通但 ICMP 通的场景下，
                # 每轮都清一次会让上限被反复重置、失去兜底作用
                st["untrusted_fallbacks"] = 0
            m["net_state"] = "ok"
            if not dry:
                self._save_net_state(st)
            return

        if not link_ok:
            m["net_state"] = "link_down"
            m["net_link_reason"] = link_why
            if not st["link_since_up"]:
                st["link_since_up"] = now_up
                st["since_wall"] = int(time.time())
            st["since_up"] = 0          # 链路断了不算「出不去」窗口
            held = int(now_up - st["link_since_up"]) if now_up > 0 else 0
            m["net_link_down_s"] = held
            self.status["issues"].append(
                "网络不可达：%s（已持续 %d 分 %d 秒）"
                % (link_why, held // 60, held % 60))
            # 已 armed 但链路中途掉了：**不能**让连续不健康计数清零，否则兜底
            # 会被链路抖动无限期挂起（一边每 15s 复位计数、一边等不到复位）。
            # 但仍要过车态闸 —— 否则「开着车掉热点」也会整机复位。
            if st.get("fallback_armed"):
                if not self._armed_gate(st, dry):
                    return                  # 撤销时 _armed_gate 已落盘
                m["net_fatal"] = True
                self.status["issues"].append("已决定兜底整机复位（链路中途断开）")
                self.status["healthy"] = False
                if not dry:
                    self._save_net_state(st)
                return
            if held >= NET_LINK_DOWN_WINDOW_S:
                allowed, why = self._net_remedy_allowed(st, now_up)
                if allowed:
                    if dry:
                        m["net_remedy_dry"] = "nmcli device connect %s（未执行）" % WLAN_IFACE
                    else:
                        self._net_remedy(st, profile="", link_ok=False)
                else:
                    m["net_remedy_blocked"] = why
            if not dry:
                self._save_net_state(st)
            return

        # 链路已连、出不去 —— 唯一可能算「本机侧故障」的状态
        m["net_state"] = "unreachable"
        m["net_profile"] = profile
        if not st["since_up"]:
            st["since_up"] = now_up
            st["since_wall"] = int(time.time())
        st["link_since_up"] = 0
        held = int(now_up - st["since_up"]) if now_up > 0 else 0
        m["net_unreachable_s"] = held
        self.status["issues"].append(
            "网络不可达：wlan0 已关联(%s) 但出不去（已持续 %d 分 %d 秒）"
            % (profile or "?", held // 60, held % 60))

        # 已决定兜底复位：必须**每轮**保持 healthy=False，直到主循环走完
        # 「连续 3 次不健康」通道。只在置位那一轮返回 False 是不够的 ——
        # 下一轮窗口已被重置、条件不再成立，healthy 会翻回 True，连续计数清零，
        # 复位永远不会发生（v0.3.1.66 同型缺陷的死代码教训）。
        if st.get("fallback_armed"):
            if not self._armed_gate(st, dry):
                return
            m["net_fatal"] = True
            self.status["issues"].append("已决定兜底整机复位（等待连续不健康计数）")
            self.status["healthy"] = False
            if not dry:
                self._save_net_state(st)
            return

        if held < NET_FATAL_WINDOW_S:
            if not dry:
                self._save_net_state(st)
            return

        allowed, why = self._net_remedy_allowed(st, now_up)
        if not allowed:
            m["net_remedy_blocked"] = why
            if not dry:
                self._save_net_state(st)
            return

        if dry:
            m["net_remedy_dry"] = "nmcli connection down/up %s（未执行）" % (profile or "?")
            return

        self._net_remedy(st, profile=profile, link_ok=True)
        first_up = float(st.get("first_remedy_up") or 0)
        now = time.time()
        # 2 小时窗口用 uptime 计：墙钟在无 RTC 冷启动 + NTP 校正后会整体跳变，
        # 用墙钟会出现「一开机就算满 2 小时」→ 立刻兜底复位
        elapsed = (now_up - first_up) if (first_up and now_up > 0
                                         and first_up <= now_up) else 0
        m["net_remedy_elapsed_s"] = int(elapsed)
        if elapsed < NET_FALLBACK_REBOOT_S:
            self._save_net_state(st)
            return
        blocked = self._fallback_gap_blocked(st, now)
        if blocked:
            m["net_fatal_blocked"] = blocked
            self._save_net_state(st)
            return

        logger.critical(
            "网络已连续 %.0f 分钟不可达、自动处置 %d 次仍无效 → 兜底复位整机一次",
            elapsed / 60.0, int(st.get("invalid") or 0))
        st["fallback_armed"] = 1
        st["armed_up"] = now_up
        st["fallback_pending"] = 1
        # 兜底发生在断网期间，墙钟可能是假时间（无 RTC）。可信才写时间戳，
        # 不可信就只记次数 —— 用假时间算 24h 间隔恒为满足，等于没限流
        if self._clock_trusted():
            st["last_fallback_at"] = now
        else:
            st["untrusted_fallbacks"] = int(st.get("untrusted_fallbacks") or 0) + 1
            logger.warning("墙钟未校正（本机无 RTC），本次不写 last_fallback_at，"
                           "改用次数上限（已用 %d/%d）",
                           st["untrusted_fallbacks"], NET_UNTRUSTED_FALLBACK_MAX)
        m["net_fatal"] = True
        self.status["issues"].append(
            "网络已 %.0f 分钟不可达、处置 %d 次无效 → 兜底复位整机"
            % (elapsed / 60.0, int(st.get("invalid") or 0)))
        self.status["healthy"] = False
        self._notify_wecom(
            "【A7Z】网络已 %.0f 分钟不可达、自动处置 %d 次均无效，将兜底复位整机一次"
            "（24 小时内只会发生一次）。" % (elapsed / 60.0, int(st.get("invalid") or 0)))
        self._save_net_state(st)

    def run_health_check(self) -> Dict:
        """
        执行完整健康检查

        返回健康状态字典
        """
        self.status = {
            "healthy": True,
            "last_check": datetime.now().isoformat(),
            "issues": [],
            "metrics": {},
        }

        # 1. CPU 负载检查
        cpu_load = self.get_cpu_load()
        self.status["metrics"]["cpu_load"] = cpu_load
        if cpu_load > CPU_LOAD_THRESHOLD:
            self.status["issues"].append(f"CPU 负载过高: {cpu_load:.1f}%")
            if cpu_load > CPU_LOAD_THRESHOLD + 20:
                self.status["healthy"] = False

        # 2. 内存检查
        mem = self.get_memory_usage()
        self.status["metrics"]["memory"] = mem
        if mem["percent"] > MEMORY_THRESHOLD:
            self.status["issues"].append(f"内存使用过高: {mem['percent']:.1f}%")
            if mem["percent"] > MEMORY_THRESHOLD + 10:
                self.status["healthy"] = False

        # 3. 磁盘检查
        disk = self.get_disk_usage("/")
        if disk:
            self.status["metrics"]["disk_root"] = disk
            if disk["percent"] > DISK_THRESHOLD:
                self.status["issues"].append(f"根分区磁盘使用过高: {disk['percent']}%")
        # 检查 cam 分区（从容错配置读取，失败使用默认值）
        cam_path = "/mnt/teslacam"
        try:
            from config import PARTITIONS
            cam_path = PARTITIONS.get("cam", cam_path)
        except Exception:
            pass
        if os.path.ismount(cam_path):
            disk_cam = self.get_disk_usage(cam_path)
            if disk_cam:
                self.status["metrics"]["disk_cam"] = disk_cam

        # 4. 温度检查
        temp = self.get_temperature()
        if temp:
            self.status["metrics"]["temperature"] = temp
            if temp > 80:
                self.status["issues"].append(f"CPU 温度过高: {temp:.1f}°C")

        # 5. 关键服务检查
        self.status["metrics"]["services"] = {}
        service_all_ok = True
        for service in CRITICAL_SERVICES:
            # N4：`systemctl status` 单个最坏 8s，两个就 16s —— 每个之间补喂一次
            self._pet_if_active()
            svc_status = self.check_service_status(service)
            self.status["metrics"]["services"][service] = svc_status
            if not svc_status.get("active"):
                self.status["issues"].append("服务 %s 未运行" % service)
                service_all_ok = False
        if not service_all_ok:
            self.status["healthy"] = False

        # 6. 网络检查（v0.3.1.99 / M161：链路前置 + 10 分钟窗口 + 重连阶梯）
        # N4：这一段最耗时（3 次 ping 各 2s + web 5s），先补喂一次狗，
        # 避免整轮检查逼近 16s 硬件窗口被误判成卡死。
        self._pet_if_active()
        # M170：先刷一次窗口上下文 —— 探测失败时 `_log_net_probe_fail` 要用它；
        # 放在探测之后会让"断网第一轮"永远打出 since_up=0（交叉审查指出）
        try:
            self._net_ctx = dict(self._net_state())
        except Exception:                # noqa: BLE001
            pass
        network = self.check_network_connectivity()
        self.status["metrics"]["network"] = network
        link_ok, profile, link_why = self.wlan_link_info()
        self.status["metrics"]["wlan_link"] = {
            "connected": link_ok, "profile": profile, "reason": link_why}
        try:
            self._net_watch(network, link_ok, profile, link_why)
        except Exception as e:
            # 网络判死是「兜底中的兜底」，它自己抛异常绝不能连累整轮健康检查
            logger.error("网络判死逻辑异常（已忽略）: %s", e)
        self._pet_if_active()

        # 7. Web 服务检查
        web_ok = self.check_web_service()
        self.status["metrics"]["web_service"] = web_ok
        if not web_ok:
            self.status["issues"].append("Web 服务无响应")

        # 8. journald 探针结果（v0.3.1.97 / M159）
        # 探针在 run_health_check **之后**跑，若它直接写 self.status，会被下一轮
        # 的 `self.status = {...}` 重建覆盖 → 永远不落盘、前端永远看不到（真缺陷）。
        # 改为由探针写 self._journald_metric，这里每轮注入。
        self.status["metrics"]["journald"] = self._journald_metric
        if (self._journald_metric.get("state") or "") == "broken":
            # 只记 issue，不改 healthy —— 触发整机复位恰好是本模块要防的事
            self.status["issues"].append(
                "journald 写不进去且重启无效（已熔断，日志取证不可信）")
        elif (self._journald_metric.get("state") or "") == "unknown" and \
                self._jprobe_unknown >= JOURNALD_PROBE_UNKNOWN_LIMIT:
            self.status["issues"].append(
                "journald 探针连续 %d 次测不出来（非确认故障）" % self._jprobe_unknown)

        # 保存状态
        if not self.dry_run:            # --check 只读，不能覆盖 daemon 的状态文件
            self._save_status()

        return self.status

    def _save_status(self):
        """保存健康状态到文件"""
        try:
            os.makedirs(os.path.dirname(HEALTH_STATUS_FILE), exist_ok=True)
            with open(HEALTH_STATUS_FILE, "w") as f:
                json.dump(self.status, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error("保存健康状态失败: %s", e)

    def consume_reboot_request(self) -> Optional[str]:
        """消费外部重启请求（v0.3.1.57 / M80，由 usb_guard 写入）。

        返回原因字符串；无请求返回 None。

        无论请求是否有效都会删除该文件 —— 避免陈旧请求在下次开机后被重复消费
        造成重启循环。超过 TTL 的请求视为过期，只删除、不触发。
        """
        path = REBOOT_REQUEST_FILE
        if not os.path.isfile(path):
            return None

        payload = {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f) or {}
        except (OSError, IOError, ValueError) as e:
            logger.warning("重启请求文件不可解析(%s)，已忽略并删除", e)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

        try:
            req_at = float(payload.get("requested_at") or 0)
        except (TypeError, ValueError):
            req_at = 0
        age = (time.time() - req_at) if req_at else (REBOOT_REQUEST_TTL + 1)
        if age > REBOOT_REQUEST_TTL:
            logger.warning("忽略过期的重启请求（age=%.0fs > %ds）", age, REBOOT_REQUEST_TTL)
            return None

        reason = str(payload.get("reason") or "外部重启请求")
        logger.critical("收到外部重启请求（age=%.0fs）：%s | %s",
                        age, reason, payload.get("detail") or "")
        return reason

    def run_daemon(self, interval: int = 60) -> None:
        """
        以守护进程方式运行看门狗

        Args:
            interval: 健康检查间隔（秒），必须 < 16秒（看门狗超时）
        """
        if interval >= 16:
            logger.warning("健康检查间隔(%ds) 超过看门狗超时(16s)，强制改为5s", interval)
            interval = 5

        # v0.3.1.66 / M107：必须先挂信号处理器（让 systemd 的 SIGTERM 走 magic close），
        # 并且**立刻**打开看门狗 —— 原来的顺序是「先 sleep(30) 再 open」，
        # 于是 30s 空窗 > 16s 硬件超时 ⇒ 重启该服务必然整机复位。
        self.install_signal_handlers()

        logger.info("看门狗守护进程启动，检查间隔: %ds", interval)

        # 启动看门狗（打开 fd，启动定时器）
        watchdog_active = self.start_watchdog()
        if not watchdog_active:
            logger.warning("硬件看门狗不可用，仅进行健康监控")

        # 启动宽限期：只推迟「动作」（不在系统未就绪时判故障），期间**照常喂狗**
        if STARTUP_GRACE_SECONDS > 0:
            logger.info("等待系统完成启动（%d秒，期间持续喂狗）...", STARTUP_GRACE_SECONDS)
            grace_end = time.time() + STARTUP_GRACE_SECONDS
            while True:
                remaining = grace_end - time.time()
                if remaining <= 0:
                    break
                if watchdog_active:
                    self.pet_watchdog()
                time.sleep(min(interval, remaining))

        # 同步 Tailscale「等 wlan0 拿到 IP」单元（幂等；升级换版本目录后需重装）
        # 前后补喂狗：内容变更时会触发 daemon-reload，不能让它吃掉 16s 硬件窗口。
        # 整段包 try：本函数位于主循环 try/finally 之外，异常逃逸会跳过 magic close（M107）。
        self._pet_if_active()
        try:
            self.ensure_tailscale_wait_unit()
        except Exception as e:
            logger.error("同步 Tailscale 单元异常（已忽略）: %s", e)
        self._pet_if_active()

        consecutive_failures = 0
        max_failures = 3
        # 复位意图统一记在 self._want_reboot（信号处理器与 finally 都读它）。
        # 历史缺陷：这里曾有同名局部变量 `want_reboot = False`，之后再未赋值，
        # 导致 `if want_reboot` / `if not want_reboot` 全部恒为固定值 →
        # 软重启分支成死代码、finally 总是 magic close，
        # 外部重启请求 / 连续 3 次不健康 / 网络判死 三条复位路径**全部失效**（2026-12-02 修复）。

        try:
            while True:
                try:
                    # 已决定重启，不再喂狗，等待硬件看门狗超时
                    if self._want_reboot:
                        logger.info("已触发重启条件，等待硬件看门狗超时复位（16秒）...")
                        time.sleep(20)  # 等待超过16秒，让硬件复位
                        logger.warning("硬件看门狗未触发，执行软重启")
                        subprocess.run(["reboot"], check=False)
                        break

                    # 喂狗（确保看门狗在健康检查前已被喂过）
                    if watchdog_active:
                        self.pet_watchdog()

                    # v0.3.1.57 / M80：外部重启请求（usb_guard 层级恢复失败）优先处理。
                    # 命中后不再喂狗 → 交由硬件看门狗超时复位。
                    if self.consume_reboot_request():
                        self._want_reboot = True
                        continue

                    status = self.run_health_check()

                    # 关键：检查完成后立即再喂一次狗。
                    # 健康检查含多个子进程（curl/ping/systemctl），可能耗时 >10s，
                    # 若等到 sleep(interval) 之后才喂，累计间隔可能超过 16s 硬件窗口 → 误触发硬件重启。
                    if watchdog_active and not self._want_reboot:
                        self.pet_watchdog()

                    if status["healthy"]:
                        prev_fail = consecutive_failures
                        consecutive_failures = 0
                        self._healthy_rounds += 1
                        recovered = (prev_fail > 0)
                        # v0.3.1.98（M160）：不再每 5 秒一条（原 186 万行 / 139MB）。
                        # 恢复瞬间必写；常态每 HEALTHY_LOG_EVERY 轮汇总一条。
                        if self._should_log_healthy(recovered):
                            logger.info(
                                "健康检查通过，CPU: %.1f%%, 内存: %.1f%%%s",
                                status["metrics"].get("cpu_load", 0),
                                status["metrics"].get("memory", {}).get("percent", 0),
                                ("（此前失败 %d 次后恢复）" % prev_fail) if recovered
                                else ("（连续正常 %d 轮）" % self._healthy_rounds),
                            )
                    else:
                        consecutive_failures += 1
                        self._healthy_rounds = 0
                        logger.warning(
                            "健康检查失败 (%d/%d): %s",
                            consecutive_failures,
                            max_failures,
                            ", ".join(status["issues"]),
                        )

                        if consecutive_failures >= max_failures:
                            logger.critical(
                                "连续 %d 次健康检查失败，准备触发硬件重启...",
                                max_failures,
                            )
                            # v0.3.1.99：网络类复位只剩「2 小时兜底」一条通道，
                            # armed 标志与 24h 间隔戳都已在 _net_watch 里落盘，这里只记账
                            if (status.get("metrics") or {}).get("net_fatal"):
                                logger.critical(
                                    "本次复位由网络兜底触发（重连无效满 %d 小时，"
                                    "24 小时内仅一次）", NET_FALLBACK_REBOOT_S // 3600)
                                # 落盘再复位：硬复位打断 journal 写入正是 .journal~
                                # 损坏的成因（12-04）。这一步只为降低概率。
                                self._pre_reboot_flush()

                            # 不喂狗、不关闭看门狗，让硬件看门狗超时触发重启
                            self._want_reboot = True

                    # Tailscale TUN 自愈（2026-12-01）：不进健康判定，但会占用时间，
                    # 前后各补喂一次狗，避免「修 TUN」自己撑爆 16s 硬件窗口造成整机复位
                    if not self._want_reboot:
                        self._pet_if_active()
                        self.heal_tailscale_if_needed()
                        self._pet_if_active()

                    # journald 静默停写探针（v0.3.1.96）：5 分钟一次。
                    # 失败只重启 journald，**绝不整机复位**；函数内部前后各喂一次狗，
                    # 且从 tailscale 自愈结束那次喂狗起算总耗时 < 16s 硬件窗口。
                    if not self._want_reboot:
                        try:
                            self.check_journald_if_needed()
                        except Exception as e:
                            logger.error("journald 探针异常（已忽略）: %s", e)

                    time.sleep(interval)

                except Exception as e:
                    consecutive_failures += 1
                    logger.error(
                        "看门狗运行异常(#%d/%d): %s",
                        consecutive_failures,
                        max_failures,
                        e,
                    )

                    if consecutive_failures >= max_failures:
                        logger.critical(
                            "连续 %d 次异常，准备触发硬件重启...",
                            max_failures,
                        )
                        self._want_reboot = True

                    # 如果还没触发重启，等待下次检查
                    if not self._want_reboot:
                        time.sleep(interval)

        except KeyboardInterrupt:
            logger.info("收到退出信号，停止看门狗")
        finally:
            # 只有正常退出时才关闭看门狗
            # 如果 self._want_reboot（触发重启），不关闭看门狗，让硬件超时复位
            if not self._want_reboot:
                logger.info("看门狗守护进程退出，安全关闭看门狗")
                self.stop_watchdog()


def main():
    """CLI 入口"""
    import argparse

    parser = argparse.ArgumentParser(description="TeslaUSB Neo 硬件看门狗")
    parser.add_argument("--check", action="store_true", help="执行单次健康检查")
    parser.add_argument("--daemon", action="store_true", help="以守护进程方式运行")
    parser.add_argument("--interval", type=int, default=60, help="检查间隔（秒）")
    parser.add_argument("-v", "--verbose", action="store_true", help="详细输出")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_FILE, mode="a"),
        ],
    )

    watchdog = HardwareWatchdog()

    if args.check:
        # v0.3.1.99：`--check` 是诊断命令，**必须只读**。
        # 否则排障时会顺手改写 data/watchdog_net_state.json，甚至把设备 arm 成
        # 待复位（交叉审查实测：跑一次 --check 后 daemon 3 轮就整机复位）。
        watchdog.dry_run = True
        status = watchdog.run_health_check()
        print(json.dumps(status, ensure_ascii=False, indent=2))
        exit(0 if status["healthy"] else 1)

    if args.daemon:
        watchdog.run_daemon(interval=args.interval)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()

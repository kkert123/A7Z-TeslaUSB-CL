#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网络判死阶梯 + 看门狗网络判据 · 自检套件（可离线跑，也可直接在 A7Z 上跑）

随升级包部署，排在 `hardware_watchdog.py` 旁边。它不是常驻服务，只在手动
调用时执行：用桩（mock）把时间、nmcli/ip/ping、uptime 全部替换掉，检查
`hardware_watchdog` 的网络判据有没有被改坏。**不碰真实状态文件、不动网络**。

对应两段实证：
  · 2026-11-15：A7Z 断网 2h12m（61 次重连全无效），看门狗 717 行全是「健康检查
    通过」，最终靠整车下电才恢复 —— 必须有兜底。
  · 2026-12-04：v0.3.1.91 的兜底是「连续 30 次不可达（150s）→ 整机复位」，
    而 MIFI 掉电重启需 2~5 分钟，**必然**误判 → 硬复位打断 journal 写入 →
    `.journal~` 停在 90% 损坏 → `system_journal=NULL` → 静默丢日志。

v0.3.1.99 / M161 的判据（本套件钉住）：
  1. wlan0 未关联（链路断）→ 只做 `nmcli device connect`，**不参与兜底复位**
  2. 链路已连但出不去 → 10 分钟窗口才动手，先 `nmcli connection up <profile>`
  3. 处置有冷却（10 分钟）与熔断（3 次无效 → 1 小时，到期清零重新开始）
  4. 车在行驶 → 否决一切动作；guard 快照过期 → **不否决**重连，只留痕
  5. 首轮处置起满 2 小时仍无网 → 允许兜底复位一次，24h 内最多一次
  6. armed 必须每轮保持 healthy=False（否则连续计数清零、复位永不发生）
  7. armed 在重启后必须立刻失效（否则重启循环）
  8. 状态文件损坏 / uptime 回绕 → 窗口重算，绝不提前复位
  9. 旧版 `watchdog_net_reboot_at` 迁移后必须当场落盘（M162）

另外钉住 wifi_service 的自愈阶梯（5/10/15 档，每档只一次）。

运行： python3 recovery_ladder.py          （离线 / 设备上均可）
      python3 recovery_ladder.py --keep   （保留临时目录，便于事后看落盘文件）
输出： <通过>/<总数> passed；有失败时退出码 1

运行时的全部副作用（v0.3.1.100 审查清单，已逐项隔离）：
  · `NET_STATE_FILE` / `NET_STATE_LEGACY_FILE` / `GUARD_STATUS_FILE` /
    `WIFI_REBOOT_REQUEST_FILE` → 全部改指临时目录，真实 `data/` 一个字节不动
  · `_save_status` / `_notify_wecom` → 置空 / 只记内存数组，**不会发企微**
  · `subprocess.run` → `main()` 里全局兜底换成假函数，**不会真跑 nmcli 断网**；
    若某个 case 漏了自行 patch，会在末尾打 WARN 指出是哪条命令
  · 唯一真实副作用：`import wifi_service` 会在模块级挂 `/var/log/teslausb-wifi.log`
    的 handler（root 跑会创建该文件，不可写时静默跳过）—— 这是 wifi_service
    取证链路的设计，与本套件判据无关，不影响任何状态
"""

import json
import logging
import os
import shutil
import sys
import tempfile
import time
import traceback
import types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import hardware_watchdog as hw      # noqa: E402
import wifi_service as ws           # noqa: E402

TMP = tempfile.mkdtemp(prefix="a7z-recovery-")   # 落系统临时目录，别污染仓库根
KEEP_TMP = "--keep" in sys.argv                  # 排障时保留落盘文件
RESULTS = []


def case(fn):
    RESULTS.append(fn)
    return fn


# ── 辅助 ─────────────────────────────────────────────────────

def _guard_snapshot(vehicle, name="guard_status.json", age_s=None):
    p = os.path.join(TMP, name)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"vehicle": vehicle}, f)
    if age_s is not None:
        t = time.time() - age_s
        os.utime(p, (t, t))
    hw.GUARD_STATUS_FILE = p
    return p


def _fresh_state(**fields):
    """重置状态文件（可选预置字段），返回路径。"""
    p = os.path.join(TMP, "netstate.json")
    for path in (p, p + ".legacy"):
        if os.path.exists(path):
            os.remove(path)
    hw.NET_STATE_FILE = p
    hw.NET_STATE_LEGACY_FILE = p + ".legacy"
    if fields:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(fields, f)
    return p


def _mk_wd(network_ok=False, link_ok=True, profile="MIFI", link_why="",
           uptime=1000.0):
    """构造一个只测网络判据的看门狗（其余指标全部 mock 成健康）。"""
    wd = hw.HardwareWatchdog()
    wd.get_cpu_load = lambda: 10.0
    wd.get_memory_usage = lambda: {"percent": 40.0, "total_mb": 900,
                                   "used_mb": 360, "available_mb": 540}
    wd.get_disk_usage = lambda path="/": {"percent": 30, "total_gb": 20,
                                          "used_gb": 6, "free_gb": 14}
    wd.get_temperature = lambda: 45.0
    wd.check_service_status = lambda name: {"active": True, "status": "active",
                                           "details": {}}
    wd.check_web_service = lambda port=5000: True
    wd._save_status = lambda: None
    wd._jprobe_metric = {}
    wd.alerts = []
    wd._notify_wecom = lambda text: wd.alerts.append(text)
    wd.check_network_connectivity = lambda: network_ok
    wd.wlan_link_info = lambda: (link_ok, profile, link_why)
    wd._up = float(uptime)
    wd._uptime_seconds = lambda: wd._up
    return wd


class _FakeRun:
    """替代 subprocess.run，记录命令并按命令类型返回（nmcli / ip 分开给）。"""

    def __init__(self, rc=0, out="",
                 ip_out="    inet 192.168.1.50/24 brd 192.168.1.255 scope global wlan0\n"):
        self.calls = []
        self.rc = rc
        self.out = out
        self.ip_out = ip_out

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd and cmd[0] == "ip":
            return types.SimpleNamespace(returncode=0, stdout=self.ip_out, stderr="")
        return types.SimpleNamespace(returncode=self.rc, stdout=self.out,
                                     stderr="")


def _nmcli_calls(fake):
    return [" ".join(c) for c in fake.calls if c and c[0] == "nmcli"]


# ── 0：旧状态迁移必须当场落盘（M162，真机复现的缺陷）──────────

@case
def t_legacy_migration_persists_immediately():
    """迁移值必须当场落盘。

    真机事故：`_net_state()` 一轮内被调用两次（`_verify_fallback_reboot` 与
    `_net_watch` 各一次）。第一轮迁移只改内存就删掉旧文件，第二次重新读出的
    全 0 覆盖了它 —— 日志写着「已迁移 2026-12-09」，文件里却是
    `last_fallback_at: 0`，24h 限流信息永久丢失。
    """
    _fresh_state()                            # 新文件不存在
    with open(hw.NET_STATE_LEGACY_FILE, "w", encoding="utf-8") as f:
        json.dump({"at": 1796000000.0}, f)
    wd = _mk_wd()
    st = wd._net_state()
    assert st["last_fallback_at"] == 1796000000.0, st["last_fallback_at"]
    assert os.path.exists(hw.NET_STATE_FILE), "迁移后必须立刻写新文件"
    with open(hw.NET_STATE_FILE, encoding="utf-8") as f:
        on_disk = json.load(f)
    assert on_disk["last_fallback_at"] == 1796000000.0, on_disk
    # 旧文件刻意保留：新文件损坏/被删时能从它恢复 **`last_fallback_at` 一个字段**
    # （`_net_state()` 只读 legacy 的 `at`，`invalid` / `untrusted_fallbacks` 等
    # 计数一律不迁移、仍是 0）。
    # ⚠️ 它不是安全兜底：legacy 时间戳必然很旧，`_fallback_gap_blocked()` 判据是
    # `last_fallback_at + 24h > now` 才拦 → 远古值算出来是负数、直接放行，
    # 也就是「新文件损坏 + legacy 复活」会让 24h 限流被绕过一次（已知取舍）。
    assert os.path.exists(hw.NET_STATE_LEGACY_FILE), "旧文件不该被删"


@case
def t_legacy_migration_idempotent_across_two_reads():
    """同一轮内两次读到的迁移值必须一致（第二次不能被重新读出的 0 覆盖）。"""
    _fresh_state()
    with open(hw.NET_STATE_LEGACY_FILE, "w", encoding="utf-8") as f:
        f.write("1796000000.5")               # 裸浮点格式也要支持
    wd = _mk_wd()
    a = wd._net_state()
    b = wd._net_state()
    assert a["last_fallback_at"] == b["last_fallback_at"] == 1796000000.5, (a, b)
    # v0.3.1.100：只比返回值不够 —— 「不落盘但留 legacy」的实现两次读都会从
    # legacy 拿到同值、能混过上面那条。必须回读磁盘确认迁移值真的写下去了。
    assert os.path.exists(hw.NET_STATE_FILE), "迁移后必须有新文件"
    with open(hw.NET_STATE_FILE, encoding="utf-8") as f:
        on_disk = json.load(f)
    assert on_disk.get("last_fallback_at") == 1796000000.5, (
        "两次读到的值一致但磁盘上没有 → 下次进程重启就丢了", on_disk)


@case
def t_migrated_value_survives_legacy_removal():
    """旧文件消失后迁移值仍必须可读 —— 真机事故的准确复现。

    旧实现：迁移后 `unlink` 旧文件、又没落盘 → 第二次读（legacy 已没了）
    返回全 0，把迁移值覆盖掉。本测试把这个中间态显式做出来。
    """
    _fresh_state()
    with open(hw.NET_STATE_LEGACY_FILE, "w", encoding="utf-8") as f:
        json.dump({"at": 1796000000.0}, f)
    wd = _mk_wd()
    first = wd._net_state()
    # 实现**不应**自行删除 legacy（M162-① 的修复点之一）。先断言它还在，
    # 再手动删掉来模拟「旧实现迁移后删文件」的中间态。
    # 不能写成 `if exists: remove` —— 那样「落盘 + 删 legacy」的坏实现会直接
    # 跳过这一步、第二次读从新文件拿到值，本 case 变绿（审查已实测到 34/35）。
    assert os.path.exists(hw.NET_STATE_LEGACY_FILE), (
        "实现自行删除了旧文件 → 退回了 M162 修复前的行为")
    os.remove(hw.NET_STATE_LEGACY_FILE)       # 模拟旧实现迁移后删文件
    second = wd._net_state()
    assert first["last_fallback_at"] == 1796000000.0, first
    assert second["last_fallback_at"] == 1796000000.0, (
        "旧文件删除后迁移值丢了 → 24h 限流失效（真机事故复现）", second)


@case
def t_legacy_migration_readonly_in_dry_run():
    """--check 只读：迁移日志可以打，但绝不能写文件、不能删旧文件。"""
    _fresh_state()
    with open(hw.NET_STATE_LEGACY_FILE, "w", encoding="utf-8") as f:
        json.dump({"at": 1796000000.0}, f)
    wd = _mk_wd()
    wd.dry_run = True
    st = wd._net_state()
    assert st["last_fallback_at"] == 1796000000.0, st
    assert not os.path.exists(hw.NET_STATE_FILE), "--check 不得创建状态文件"
    assert os.path.exists(hw.NET_STATE_LEGACY_FILE), "--check 不得删旧文件"


# ── 1~2：窗口与链路前置 ──────────────────────────────────────

@case
def t_window_not_reached_no_action():
    """链路已连但才断 5 分钟 → 不满足 10 分钟窗口，只报 issue，不动手。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=700.0)          # uptime=1000 → 已持续 300s
    wd = _mk_wd()
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert st["healthy"] is True, st["issues"]
    assert st["metrics"]["net_state"] == "unreachable", st["metrics"]
    assert st["metrics"]["net_unreachable_s"] == 300, st["metrics"]
    assert not _nmcli_calls(fake), "窗口未到不该动手: %s" % _nmcli_calls(fake)
    assert "net_fatal" not in st["metrics"], st["metrics"]


@case
def t_window_reached_runs_remedy():
    """链路已连、持续 11 分钟 → `nmcli connection up <profile>`，且仍判健康。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(since_up=340.0)      # uptime=1000 → 已持续 660s
    wd = _mk_wd(profile="WiFi-YL-MIFI")
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    calls = _nmcli_calls(fake)
    assert any("connection up WiFi-YL-MIFI" in c for c in calls), calls
    # 必须先 down 再 up：对已激活连接只 up 是空操作（否则「处置无效」必攒满 3 次）
    assert any("connection down WiFi-YL-MIFI" in c for c in calls), calls
    assert calls.index([c for c in calls if "down" in c][0]) < \
        calls.index([c for c in calls if "up" in c][0]), calls
    assert st["healthy"] is True, ("网络问题不得直接判不健康", st["issues"])
    assert "net_fatal" not in st["metrics"], st["metrics"]
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["invalid"] == 1, saved
    assert saved["first_remedy_up"] == 1000.0, saved


@case
def t_link_down_never_arms_fatal():
    """wlan0 未关联 = 上游问题 → 只 device connect，永不参与兜底复位。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(link_since_up=100.0)     # uptime=1000 → 已持续 900s
    wd = _mk_wd(network_ok=False, link_ok=False,
                link_why="wlan0 未关联（GENERAL.STATE=30 (disconnected)）")
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    calls = _nmcli_calls(fake)
    assert any("device connect wlan0" in c for c in calls), calls
    assert any("device disconnect wlan0" in c for c in calls), calls
    assert st["metrics"]["net_state"] == "link_down", st["metrics"]
    assert st["metrics"]["net_link_down_s"] == 900, st["metrics"]
    assert st["healthy"] is True, st["issues"]
    assert "net_fatal" not in st["metrics"], st["metrics"]
    assert any("未关联" in i for i in st["issues"]), st["issues"]


@case
def t_link_down_does_not_count_outage_window():
    """链路断时 since_up 必须清零：否则「上游没网」会算成本机侧故障。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(since_up=340.0)
    wd = _mk_wd(network_ok=False, link_ok=False, link_why="wlan0 未关联")
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["since_up"] == 0, saved
    assert st["metrics"]["net_state"] == "link_down", st["metrics"]


# ── 3：冷却与熔断 ────────────────────────────────────────────

@case
def t_cooldown_blocks_second_remedy():
    """刚处置过（1 分钟前）→ 第二轮必须被冷却挡住，不再动 nmcli。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=340.0, last_remedy_at=time.time() - 60,
                 last_remedy_up=940.0, first_remedy_at=time.time() - 60,
                 first_remedy_up=940.0, invalid=1)
    wd = _mk_wd()
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert not _nmcli_calls(fake), _nmcli_calls(fake)
    assert "冷却" in str(st["metrics"].get("net_remedy_blocked", "")), st["metrics"]


@case
def t_breaker_blocks_then_resets():
    """连续 3 次无效 → 熔断 1 小时；到期后计数清零、重新可处置。

    冷却按 **uptime** 计（无 RTC，墙钟会被 NTP 跳变），所以这里给的是
    `last_remedy_up` 而不是墙钟。
    """
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=340.0, invalid=3, last_remedy_up=880.0,
                 last_remedy_at=time.time() - 120)
    wd = _mk_wd(uptime=1000.0)          # 距上次处置仅 120s
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert not _nmcli_calls(fake), "熔断期内不得处置"
    assert "熔断" in str(st["metrics"].get("net_remedy_blocked", "")), st["metrics"]

    # 熔断到期（uptime 口径：1 小时前处置过）
    _fresh_state(since_up=340.0, invalid=3, last_remedy_up=1000.0 - 3700,
                 last_remedy_at=time.time() - 3700)
    wd = _mk_wd(uptime=1000.0)
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st2 = wd.run_health_check()
    assert _nmcli_calls(fake), "熔断到期后应重新处置（否则一次连败永久停用）"
    assert st2["metrics"].get("net_remedy"), st2["metrics"]
    with open(hw.NET_STATE_FILE, encoding="utf-8") as f:
        saved = json.load(f)
    # 熔断到期必须先把 3 清零，再 +1（不是 4）
    assert saved["invalid"] == 1, saved


@case
def t_cooldown_uses_uptime_not_wallclock():
    """墙钟被 NTP 前跳时，冷却不能失效（用 uptime 判）。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    # 墙钟看起来是「2 小时前处置过」，但 uptime 只过了 60s → 必须仍然冷却
    _fresh_state(since_up=340.0, invalid=1, last_remedy_up=940.0,
                 last_remedy_at=time.time() - 7200)
    wd = _mk_wd(uptime=1000.0)
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert not _nmcli_calls(fake), ("墙钟跳变不该让冷却失效", _nmcli_calls(fake))
    assert "冷却" in str(st["metrics"].get("net_remedy_blocked", "")), st["metrics"]


# ── 4：护栏（车态 / 快照新鲜度）──────────────────────────────

@case
def t_driving_blocks_every_action():
    """车在行驶 → 一律否决（开出地库脱离热点是常态）。"""
    _guard_snapshot({"state": "driving", "speed": 45, "age_s": 5})
    _fresh_state(since_up=340.0)
    wd = _mk_wd()
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert not _nmcli_calls(fake), _nmcli_calls(fake)
    assert "行驶" in str(st["metrics"].get("net_remedy_blocked", "")), st["metrics"]
    assert st["healthy"] is True, st["issues"]


@case
def t_stale_guard_allows_remedy():
    """guard 快照过期 → **不否决**重连（放宽），但 metrics 必须留痕。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5}, age_s=1800)
    _fresh_state(since_up=340.0)
    wd = _mk_wd(profile="HomeWiFi")
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert _nmcli_calls(fake), "快照过期不该连重连都放弃"
    assert "过期" in str(st["metrics"].get("net_guard_note", "")), st["metrics"]


@case
def t_check_mode_is_read_only():
    """`--check`（dry_run）不得写状态文件、不得动 nmcli、不得告警。

    交叉审查实测过：旧写法跑一次 `--check` 就能把设备 arm 成待复位。
    """
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(since_up=340.0)
    with open(p, encoding="utf-8") as f:
        before = f.read()
    wd = _mk_wd()
    wd.dry_run = True
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert not _nmcli_calls(fake), ("诊断模式不得处置", _nmcli_calls(fake))
    assert not wd.alerts, wd.alerts
    with open(p, encoding="utf-8") as f:
        assert f.read() == before, "诊断模式改写了状态文件"
    assert st["metrics"].get("net_remedy_dry"), st["metrics"]


@case
def t_remedy_degrades_on_nmcli_failure():
    """nmcli 全部失败 → 不抛异常，计入 invalid 并照常落盘。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(since_up=340.0)
    wd = _mk_wd(profile="MIFI")
    fake = _FakeRun(rc=1, out="Error: Device 'wlan0' not found.")
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert "失败" in str(st["metrics"].get("net_remedy", "")), st["metrics"]
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["invalid"] == 1, saved


# ── 5~7：2 小时兜底与 armed 生命周期 ─────────────────────────

@case
def t_fallback_arms_after_two_hours():
    """首轮处置起满 2 小时仍无网 → 允许兜底复位一次，healthy 转 False。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=7340.0, first_remedy_at=time.time() - 7400,
                 first_remedy_up=600.0, invalid=2)
    wd = _mk_wd(uptime=8000.0)          # uptime - first_remedy_up = 7400s > 2h
    fake = _FakeRun()
    with mock.patch.object(hw.subprocess, "run", fake):
        st = wd.run_health_check()
    assert st["metrics"].get("net_fatal") is True, st["metrics"]
    assert st["healthy"] is False, ("2 小时兜底必须进连续不健康通道", st["issues"])
    assert any("兜底" in a for a in wd.alerts), wd.alerts


@case
def t_armed_keeps_unhealthy_until_reboot():
    """armed 后每一轮都要保持 healthy=False，否则连续计数清零、复位永不发生。

    `_fallback_verified` 在进程内是「一次即锁」的（真实运行里进程启动时
    pending=0 就已置位），所以这里手工置位，模拟「同一进程内 arm 之后」。
    """
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                 last_fallback_at=time.time())
    wd = _mk_wd()
    wd._fallback_verified = True
    for i in range(3):
        with mock.patch.object(hw.subprocess, "run", _FakeRun()):
            st = wd.run_health_check()
        assert st["healthy"] is False, ("第 %d 轮翻回健康 → 复位丢失" % (i + 1), st["issues"])
        assert st["metrics"].get("net_fatal") is True, st["metrics"]


@case
def t_armed_survives_link_drop():
    """armed 期间链路掉了：连续计数不得清零（否则兜底被链路抖动无限挂起）。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                 last_fallback_at=time.time())
    wd = _mk_wd(network_ok=False, link_ok=False, link_why="wlan0 未关联")
    wd._fallback_verified = True
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is False, st["issues"]
    assert st["metrics"].get("net_fatal") is True, st["metrics"]


@case
def t_armed_revoked_when_driving():
    """排队等复位期间车开起来 → 撤销 armed，且不消耗 24h 额度。"""
    _guard_snapshot({"state": "driving", "speed": 40, "age_s": 5})
    p = _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                     last_fallback_at=time.time())
    wd = _mk_wd()
    wd._fallback_verified = True
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is True, st["issues"]
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["fallback_armed"] == 0, saved
    assert saved["last_fallback_at"] == 0, saved


@case
def t_armed_revoked_while_driving_on_link_down():
    """armed 期间开车掉热点（走 link_down 分支）也必须撤销，绝不整机复位。"""
    _guard_snapshot({"state": "driving", "speed": 40, "age_s": 5})
    p = _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                     last_fallback_at=time.time())
    wd = _mk_wd(network_ok=False, link_ok=False, link_why="wlan0 未关联")
    wd._fallback_verified = True
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is True, ("行驶中不得复位", st["issues"])
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["fallback_armed"] == 0, saved


@case
def t_revoke_refunds_untrusted_quota():
    """无 RTC 下撤销 armed 必须把次数额度退回去，否则两次撤销就永久停摆。

    墙钟可信时用的是 `last_fallback_at` 而不是次数，所以这里要把
    `_clock_trusted` 桩成 False，才是在测「未校时」那条路径。
    """
    _guard_snapshot({"state": "driving", "speed": 40, "age_s": 5})
    p = _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                     untrusted_fallbacks=2, last_fallback_at=0)
    wd = _mk_wd()
    wd._fallback_verified = True
    wd._clock_trusted = lambda: False
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        wd.run_health_check()
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["untrusted_fallbacks"] == 1, saved

    # 墙钟可信时不碰次数计数（额度由 last_fallback_at 表达）
    p2 = _fresh_state(fallback_armed=1, armed_up=900.0, fallback_pending=1,
                      untrusted_fallbacks=2, last_fallback_at=time.time())
    wd2 = _mk_wd()
    wd2._fallback_verified = True
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        wd2.run_health_check()
    with open(p2, encoding="utf-8") as f:
        saved2 = json.load(f)
    assert saved2["untrusted_fallbacks"] == 2, saved2


@case
def t_recovery_after_reboot_keeps_pending():
    """重启后网络很快回来 → pending 必须留到 verify，否则 24h 间隔永远用假时间。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(fallback_armed=1, armed_up=5000.0,
                     fallback_pending=1, untrusted_fallbacks=1)
    wd = _mk_wd(network_ok=True, uptime=200.0)      # 开机 200s，verify 还要等到 600s
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        wd.run_health_check()
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["fallback_armed"] == 0, saved
    assert saved["fallback_pending"] == 1, ("pending 被提前清掉 → verify 失效", saved)


@case
def t_armed_cleared_after_reboot():
    """armed_up > 当前 uptime = 已经重启过了 → 立刻解除，绝不重启循环。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(fallback_armed=1, armed_up=5000.0, fallback_pending=1,
                 last_fallback_at=time.time())
    wd = _mk_wd(uptime=100.0)            # 刚开机 100s
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is True, ("重启后不得再判致命", st["issues"])
    assert "net_fatal" not in st["metrics"], st["metrics"]
    assert st["metrics"]["net_state"] == "unreachable", st["metrics"]


@case
def t_no_second_fallback_within_24h():
    """24h 内已兜底复位过 → 即使重新攒满 2 小时也只记 blocked，不再复位。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=7340.0, first_remedy_up=600.0,
                 first_remedy_at=time.time() - 7400,
                 last_fallback_at=time.time() - 3600, invalid=1)
    wd = _mk_wd(uptime=8000.0)
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is True, st["issues"]
    assert "间隔未到" in str(st["metrics"].get("net_fatal_blocked", "")), st["metrics"]


@case
def t_fallback_verify_effective_clears_counts():
    """兜底复位后开机满 10 分钟且网络已恢复 → 计数与 2 小时窗口一并清零。"""
    p = _fresh_state(fallback_pending=1, invalid=3, first_remedy_up=500.0)
    wd = _mk_wd(network_ok=True, uptime=700.0)
    wd._net_watch(True, True, "MIFI", "")
    assert wd._fallback_verified is True
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["invalid"] == 0 and saved["first_remedy_up"] == 0, saved
    assert saved["fallback_pending"] == 0, saved


@case
def t_fallback_verify_ineffective_alerts():
    """兜底复位后 10 分钟仍无网 → 告警 + 24h 内不再复位。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    p = _fresh_state(fallback_pending=1, invalid=3, last_fallback_at=time.time())
    wd = _mk_wd(network_ok=False, uptime=700.0)
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert wd._fallback_verified is True
    assert any("兜底复位无效" in a for a in wd.alerts), wd.alerts
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["fallback_armed"] == 0, saved
    assert st["healthy"] is True, ("重启后新一轮，不该立刻又致命", st["issues"])


# ── 8：状态文件健壮性 ────────────────────────────────────────

@case
def t_corrupt_state_resets_window():
    """状态文件损坏 → 按全新一轮处理（窗口重算，绝不提前复位）。"""
    p = _fresh_state()
    with open(p, "w", encoding="utf-8") as f:
        f.write("{{{ not json")
    wd = hw.HardwareWatchdog()
    st = wd._net_state()
    assert all(v == 0 for v in st.values()), st


@case
def t_legacy_stamp_migrated():
    """旧文件 {"at": 上次网络复位} → 迁移成 last_fallback_at，避免升级即复位。"""
    p = _fresh_state()
    with open(p + ".legacy", "w", encoding="utf-8") as f:
        json.dump({"at": 1700000000.0, "ineffective": 2}, f)
    wd = hw.HardwareWatchdog()
    st = wd._net_state()
    assert st["last_fallback_at"] == 1700000000.0, st
    assert st["invalid"] == 0, st


@case
def t_uptime_rollback_resets_window():
    """状态里的起点比当前 uptime 大 = 中途重启过 → 窗口失效。"""
    _guard_snapshot({"state": "online", "speed": 0, "age_s": 5})
    _fresh_state(since_up=9999.0)
    wd = _mk_wd(uptime=100.0)
    with mock.patch.object(hw.subprocess, "run", _FakeRun()):
        st = wd.run_health_check()
    assert st["healthy"] is True, st["issues"]
    assert st["metrics"]["net_unreachable_s"] < 5, st["metrics"]


@case
def t_recovery_clears_and_alerts():
    """网络恢复 → 清窗口/计数，并补一条「已恢复」（断开 11 分钟、处置 1 次）。"""
    p = _fresh_state(since_up=340.0, invalid=1, first_remedy_up=940.0)
    wd = _mk_wd(network_ok=True, uptime=1000.0)
    wd._net_watch(True, True, "MIFI", "")
    assert wd.status["metrics"]["net_state"] == "ok", wd.status["metrics"]
    assert any("已恢复" in a for a in wd.alerts), wd.alerts
    with open(p, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["since_up"] == 0 and saved["invalid"] == 0, saved


@case
def t_wlan_link_info_without_nmcli():
    """nmcli 不存在/抛异常 → 判定为「链路不可用」并给出原因，不得抛出。"""
    wd = hw.HardwareWatchdog()

    def _boom(cmd, **kw):
        raise FileNotFoundError("nmcli: not found")

    with mock.patch.object(hw.subprocess, "run", _boom):
        ok, profile, why = wd.wlan_link_info()
    assert ok is False, (ok, profile, why)
    assert "nmcli" in why, why


@case
def t_wlan_link_info_parses_netplan_style_output():
    """真实 nmcli -t 输出解析：100 (connected) + profile 名，且要求有 IPv4。"""
    wd = hw.HardwareWatchdog()
    out = "GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:WiFi-YL-MIFI-000500\n"
    fake = _FakeRun(rc=0, out=out)
    with mock.patch.object(hw.subprocess, "run", fake):
        ok, profile, why = wd.wlan_link_info()
    assert ok is True, (ok, profile, why)
    assert profile == "WiFi-YL-MIFI-000500", profile
    assert any("ip" in c for c in fake.calls), fake.calls

    fake2 = _FakeRun(rc=0, out="GENERAL.STATE:30 (disconnected)\nGENERAL.CONNECTION:\n")
    with mock.patch.object(hw.subprocess, "run", fake2):
        ok2, _, why2 = wd.wlan_link_info()
    assert ok2 is False and "未关联" in why2, (ok2, why2)

    # 链路层 100 但 DHCP 没拿到地址 → 仍算不可用（处置会重试 device connect）
    fake3 = _FakeRun(rc=0, out=out, ip_out="    inet6 fe80::1/64 scope link\n")
    with mock.patch.object(hw.subprocess, "run", fake3):
        ok3, _, why3 = wd.wlan_link_info()
    assert ok3 is False and "IPv4" in why3, (ok3, why3)


# ── WiFi 自愈阶梯 ────────────────────────────────────────────

def _fresh_ws():
    ws.RECOVERY_STAGE_FILE = os.path.join(TMP, "stage")
    ws.RECOVERY_REBOOT_STAMP = os.path.join(TMP, "reboot_at")
    ws.WIFI_REBOOT_REQUEST_FILE = os.path.join(TMP, "reboot_req.json")
    for p in (ws.RECOVERY_STAGE_FILE, ws.RECOVERY_REBOOT_STAMP,
              ws.WIFI_REBOOT_REQUEST_FILE):
        if os.path.exists(p):
            os.remove(p)
    obj = ws.WifiSmartSwitch.__new__(ws.WifiSmartSwitch)
    obj.log = logging.getLogger("t-ladder")
    obj.log.addHandler(logging.NullHandler())
    return obj


@case
def t_wifi_ladder_escalates_once_per_stage():
    """5→网络栈重建、10→驱动重载、15→重启请求；每档只执行一次。"""
    obj = _fresh_ws()
    fake = _FakeRun()
    with mock.patch.object(ws.subprocess, "run", fake), \
            mock.patch.object(ws.time, "sleep", lambda s: None):
        for c in range(1, 17):
            obj._escalate_recovery(c)

    cmds = [" ".join(c) for c in fake.calls]
    net = [c for c in cmds if "networking" in c]
    mod = [c for c in cmds if "modprobe" in c]

    assert len(net) == 2, ("网络栈只应重建一次（off+on），实际：%s" % net)
    assert any("networking" in c and "off" in c for c in net), net
    assert any("networking" in c and "on" in c for c in net), net
    assert any("modprobe" in c and "-r" in c for c in mod), mod
    assert any(ws.WIFI_DRIVER_MODULE in c and "-r" not in c.split("modprobe")[-1]
               for c in mod), mod
    assert os.path.exists(ws.WIFI_REBOOT_REQUEST_FILE), "未写重启请求文件"
    with open(ws.WIFI_REBOOT_REQUEST_FILE, encoding="utf-8") as f:
        req = json.load(f)
    assert "阶梯已用尽" in req.get("reason", ""), req
    assert obj._recovery_stage() == 3, obj._recovery_stage()


@case
def t_wifi_ladder_respects_cooldown():
    """2h 内第二次请求重启 → 必须被限流拒绝，且不改写请求文件。"""
    obj = _fresh_ws()
    fake = _FakeRun()
    with mock.patch.object(ws.subprocess, "run", fake), \
            mock.patch.object(ws.time, "sleep", lambda s: None):
        assert obj._request_reboot(15) is True
        first = os.path.getmtime(ws.WIFI_REBOOT_REQUEST_FILE)
        time.sleep(0.05)
        assert obj._request_reboot(16) is False, "冷却期内不应再次请求"
        assert os.path.getmtime(ws.WIFI_REBOOT_REQUEST_FILE) == first


@case
def t_wifi_driver_reload_failure_keeps_stage_low():
    """驱动加载失败 → 档位停在第 1 档（下轮重试），不得冒充成功。"""
    obj = _fresh_ws()

    class _Fail:
        def __call__(self, cmd, **kw):
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="module is in use")

    with mock.patch.object(ws.subprocess, "run", _Fail()), \
            mock.patch.object(ws.time, "sleep", lambda s: None):
        obj._escalate_recovery(10)
    assert obj._recovery_stage() == 1, obj._recovery_stage()


def main():
    passed = 0
    total = len(RESULTS)
    print("TMP=%s" % TMP)

    # 全局兜底（M162）：本套件随发布包上设备，运维会直接
    # `python3 recovery_ladder.py` 跑。只要有一个 case 忘了 patch
    # `subprocess.run`，设备上就会**真跑 nmcli connection down/up**（当场断网）。
    # 这种「靠每个 case 都记得 patch」的约定不能作为安全边界 —— 这里默认把
    # 外部命令换成假的，各 case 内部的 mock.patch 会覆盖它（内层优先），行为不变。
    sentinel = _FakeRun()
    leftover = []
    with mock.patch.object(hw.subprocess, "run", sentinel):
        for fn in RESULTS:
            name = fn.__name__
            before = len(sentinel.calls)
            try:
                fn()
                passed += 1
                print("  PASS  %s" % name)
            except AssertionError as exc:
                print("  FAIL  %s  -> %s" % (name, exc))
            except Exception:
                print("  ERROR %s" % name)
                traceback.print_exc()
            if len(sentinel.calls) > before:
                # 走到这里 = 该 case 有命令落到了全局兜底（即没自己 patch）
                leftover.append((name, sentinel.calls[before:]))

    if leftover:
        print("\n  WARN 以下 case 有外部命令落到全局兜底（未自行 patch，"
              "设备上跑务必确认目标命令安全）：")
        for name, calls in leftover:
            print("    %-46s %d 条  %s" % (name, len(calls),
                                          calls[0] if calls else ""))
    print("\n%d/%d passed" % (passed, total))
    if KEEP_TMP:
        print("临时目录已保留：%s" % TMP)
    else:
        shutil.rmtree(TMP, ignore_errors=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())

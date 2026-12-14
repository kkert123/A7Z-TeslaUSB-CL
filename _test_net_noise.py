#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M170 离线测试：恢复推送降噪（P0-B）+ 探测明细（P0-C）。

跑法：  python -u _test_net_noise.py        # 全 PASS 才允许部署
只测判定序列，不触网、不写真实状态文件（全部 monkeypatch 到临时路径/假函数）。
"""
import json
import os
import sys
import tempfile
import time
import types

sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hardware_watchdog as hw  # noqa: E402

PASS = 0
FAIL = 0


def check(name, ok, extra=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s   %s" % (name, extra))


def make_guard(**over):
    """构造一个不碰真实设备的 watchdog，全部 IO 打桩。"""
    w = hw.HardwareWatchdog()
    w.dry_run = False
    w._pushed = []
    w._verify_fallback_reboot = lambda network_ok: None
    w._net_state = lambda: dict(over.pop("st"))
    w._save_net_state = lambda st: None
    w._clock_trusted = lambda: True
    w._uptime_seconds = lambda: 1000.0
    w._net_push_cfg = lambda: over.pop("cfg", {
        "min_down_s": 60, "merge_s": 900, "enabled": True})
    w._save_net_push_state = lambda at: w.__dict__.setdefault("_saved_at", at)
    w._notify_wecom = lambda text: w._pushed.append(text)
    w.usb_state = {}                      # 不用
    for k, v in over.items():
        setattr(w, k, v)
    return w


def base_st(down=0, invalid=0):
    st = {k: 0 for k in hw.HardwareWatchdog.NET_STATE_FIELDS}
    if down:
        st["since_up"] = 1000.0 - down
    st["invalid"] = invalid
    return st


def run(w, st, cfg=None):
    w._net_state = lambda: dict(st)
    if cfg is not None:
        w._net_push_cfg = lambda: dict(cfg)
    w._net_ctx = dict(st)
    w._net_watch(True, True, "YL-MIFI-000500", "")


print("=== B. 推送降噪 ===")
w = make_guard(st=base_st(down=30))
run(w, base_st(down=30))
check("B1 断开30s+无处置 → 不推送", w._pushed == [], w._pushed)

w = make_guard(st=base_st(down=30, invalid=1))
run(w, base_st(down=30, invalid=1))
check("B2 断开30s+处置1次 → 必推", len(w._pushed) == 1, w._pushed)
check("B2b 文案含秒数", "断开 30 秒" in (w._pushed[0] if w._pushed else ""), w._pushed)

w = make_guard(st=base_st(down=130))
w._net_push_last_at = 0.0
run(w, base_st(down=130))
check("B3 断开130s 达阈值 → 推", len(w._pushed) == 1, w._pushed)
check("B3b 记录推送时刻并落盘", w._net_push_last_at > 0 and hasattr(w, "_saved_at"))

w = make_guard(st=base_st(down=130))
w._net_push_last_at = time.time() - 300
run(w, base_st(down=130))
check("B4 300s 内已推过且无处置 → 合并不推", w._pushed == [], w._pushed)

w = make_guard(st=base_st(down=130))
w._net_push_last_at = time.time() - 1000
run(w, base_st(down=130))
check("B5 超过合并窗口(900s) → 再推", len(w._pushed) == 1, w._pushed)

w = make_guard(st=base_st(down=130))
w._net_push_last_at = time.time() + 3600        # 时钟回拨：落在未来
run(w, base_st(down=130))
check("B6 last 在未来 → 仍推（不被假时间永久静音）", len(w._pushed) == 1, w._pushed)

# 重启后内存值丢了 → 必须靠 net_push_state.json 继续合并
w = make_guard(st=base_st(down=130))
w._net_push_last_at = 0.0
w._load_net_push_state = lambda: time.time() - 100
run(w, base_st(down=130))
check("B13 重启后靠落盘状态仍能合并", w._pushed == [], w._pushed)

# 断开本身已超过合并窗口（10 分钟真断网）→ 不能被"刚推过"吞掉
w = make_guard(st=base_st(down=1200))
w._net_push_last_at = time.time() - 100
run(w, base_st(down=1200))
check("B14 长断开(20min) 必推，不受合并窗口影响", len(w._pushed) == 1, w._pushed)

w = make_guard(st=base_st(down=30, invalid=3), cfg={
    "min_down_s": 60, "merge_s": 900, "enabled": False})
run(w, base_st(down=30, invalid=3), cfg={
    "min_down_s": 60, "merge_s": 900, "enabled": False})
check("B7 net_push_enabled=false → 全不推", w._pushed == [], w._pushed)

w = make_guard(st=base_st(down=59))
run(w, base_st(down=59))
check("B8 59s（阈值-1）→ 不推", w._pushed == [], w._pushed)

w = make_guard(st=base_st(down=60))
run(w, base_st(down=60))
check("B9 60s（阈值）→ 推", len(w._pushed) == 1, w._pushed)

# 状态清零（不能被降噪改动破坏）
w = make_guard(st=base_st(down=130, invalid=2))
st = base_st(down=130, invalid=2)
w._net_state = lambda: dict(st)
w._net_push_cfg = lambda: {"min_down_s": 60, "merge_s": 900, "enabled": True}
w._net_ctx = dict(st)
saved = {}
w._save_net_state = lambda s: saved.update(dict(s))
w._net_watch(True, True, "X", "")
check("B10 恢复后窗口/计数清零", saved.get("since_up") == 0 and saved.get("invalid") == 0, saved)

print("=== C. 探测明细 ===")
tmpdir = tempfile.mkdtemp(prefix="netnoise-")
hw.NET_DIAG_LOG = os.path.join(tmpdir, "teslausb-net.log")
w = make_guard(st=base_st())
w.status["metrics"]["wifi_ssid"] = "YL-MIFI-000500"
w.status["metrics"]["wlan_link"] = {"connected": True, "reason": "test"}
w._net_diag_last = 0.0
w._log_net_probe_fail(["8.8.8.8 rc=1 2.00s", "1.1.1.1 rc=1 2.01s", "baidu.com rc=1 2.02s"])
w._log_net_probe_fail(["second-should-be-suppressed"])
lines = open(hw.NET_DIAG_LOG, encoding="utf-8").read().splitlines()
check("C1 首次写入 1 条", len(lines) == 1, lines)
check("C2 60s 内同结果被限速（不写第二条）", len(lines) == 1 and "second" not in "".join(lines), lines)
check("C3 明细含三个目标与 ssid", "8.8.8.8" in lines[0] and "ssid=YL-MIFI-000500" in lines[0], lines)
w._net_diag_last = time.time() - 61
w._log_net_probe_fail(["after-window"])
check("C4 超过 60s 再写", len(open(hw.NET_DIAG_LOG, encoding="utf-8").read().splitlines()) == 2)

# 探测失败 → 返回 False 且落明细
calls = []


class R:
    returncode = 1


def fake_run(*a, **kw):
    calls.append(a)
    return R()


_real_run = hw.subprocess.run
hw.subprocess.run = fake_run
w._net_diag_last = 0.0
ok = w.check_network_connectivity()
hw.subprocess.run = _real_run
check("C5 三目标全挂 → False", ok is False)
check("C6 三个目标都被探测过", len(calls) == 3, len(calls))
check("C7 失败明细已落盘", "rc=1" in open(hw.NET_DIAG_LOG, encoding="utf-8").read())

# 一个目标通 → True 且不写明细（成功不该产生 net-fail）
before = len(open(hw.NET_DIAG_LOG, encoding="utf-8").read().splitlines())


class R0:
    returncode = 0


hw.subprocess.run = lambda *a, **kw: R0()
w._net_diag_last = 0.0
ok = w.check_network_connectivity()
hw.subprocess.run = _real_run
after = len(open(hw.NET_DIAG_LOG, encoding="utf-8").read().splitlines())
check("C8 任一目标通 → True 且不写 net-fail", ok is True and after == before, (ok, before, after))

# 配置解析：缺键/坏文件走默认
conf_path = os.path.join(tmpdir, "sentry.json")
hw.SENTRY_CONFIG_FILE_WD = conf_path
w2 = hw.HardwareWatchdog()
w2._net_push_cfg_cache = None
open(conf_path, "w", encoding="utf-8").write("{ not json")
cfg = w2._net_push_cfg()
check("C9 坏 JSON → 全默认", cfg == {"min_down_s": 60, "merge_s": 900, "enabled": True}, cfg)
open(conf_path, "w", encoding="utf-8").write(json.dumps(
    {"net_push_min_down_s": 120, "net_push_enabled": False}))
w2._net_push_cfg_cache = None
cfg = w2._net_push_cfg()
check("C10 部分配置生效+其余默认",
      cfg["min_down_s"] == 120 and cfg["merge_s"] == 900 and cfg["enabled"] is False, cfg)

# 推送状态：坏文件不阻塞
hw.NET_PUSH_STATE_FILE = os.path.join(tmpdir, "push_state.json")
open(hw.NET_PUSH_STATE_FILE, "w", encoding="utf-8").write("gg")
check("C11 推送状态坏文件 → 0（不阻塞）", w2._load_net_push_state() == 0.0)
w2._save_net_push_state(12345.0)
check("C12 推送状态可原子写回读", w2._load_net_push_state() == 12345.0)

print("")
print("=" * 46)
print("结果: %d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)

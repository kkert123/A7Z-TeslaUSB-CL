#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M170 离线测试：切换后活体验证 / 失败记忆 / 行驶闸 / M69 收口 / 扫描 diag。

跑法：  python -u _test_wifi_switch_verify.py
不触网、不动真实 NM：所有外部动作（nmcli/ping/状态文件）全部打桩。
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wifi_service as ws  # noqa: E402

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


class FakeLog:
    def __init__(self):
        self.lines = []

    def _add(self, lvl, msg, args):
        try:
            text = msg % args if args else msg
        except Exception:
            text = str(msg) + " " + str(args)
        self.lines.append("%s %s" % (lvl, text))

    def info(self, msg, *a):
        self._add("I", msg, a)

    def warning(self, msg, *a):
        self._add("W", msg, a)

    def debug(self, msg, *a):
        self._add("D", msg, a)

    def error(self, msg, *a):
        self._add("E", msg, a)

    def text(self):
        return "\n".join(self.lines)


def make_sw(priority=None):
    w = object.__new__(ws.WifiSmartSwitch)     # 跳过 __init__（不建日志文件/不读 NM）
    w.log = FakeLog()
    w.priority = priority or {"C12345": 500, "189-AP": 50, "YL-MIFI-000500": 600}
    w._save_switch_time = lambda: None
    ws.WifiSmartSwitch._reason_last = {}
    return w


TMP = tempfile.mkdtemp(prefix="wifiverify-")
ws.BAD_SSID_FILE = os.path.join(TMP, "wifi-ssid-fail.json")


class R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


_real_run = ws.subprocess.run
_real_bssid = ws._pick_best_bssid
_real_sleep = time.sleep


def patch_nmcli(rc=0):
    ws.subprocess.run = lambda *a, **kw: R(rc)


def unpatch():
    ws.subprocess.run = _real_run
    ws._pick_best_bssid = _real_bssid


# ── 1. 切换成功 + 验证通过 ──
w = make_sw()
w._can_switch = lambda: True
w._get_current_ssid = lambda: "YL-MIFI-000500"
w._check_connectivity = lambda: True
ws._pick_best_bssid = lambda ssid: None
patch_nmcli(0)
ok = w._switch_to("C12345")
unpatch()
check("A1 关联成功+验证通过 → True", ok is True)
check("A1b 没写失败记忆", w._bad_ssids() == {}, w._bad_ssids())
check("A1c 日志含「已验证外网」", "已验证外网" in w.log.text())

# ── 2. 关联成功但无外网 → 真实回滚（不走桩）+ 失败记忆 ──
w = make_sw()
w._can_switch = lambda: True
w._get_current_ssid = lambda: "YL-MIFI-000500"
w._wifi_associated = lambda: True
seq = [False, False, False]                 # 验证 2 轮 + 回滚分支里那次连通性判断


def conn():
    return seq.pop(0) if seq else False


w._check_connectivity = conn
ws._pick_best_bssid = lambda ssid: None
connects = []


def fake_run(cmd, *a, **kw):
    j = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
    if "wifi connect" in j:
        connects.append(j.split()[-1])
    if "disconnect" in j:
        connects.append("<disconnect>")
    return R(0)


ws.subprocess.run = fake_run
ok = w._switch_to("C12345")                 # 真实方法：内部会真的递归回滚
unpatch()
check("A2 验证失败 → 返回 False", ok is False, ok)
check("A2b 目标已进失败记忆", "C12345" in w._bad_ssids(), w._bad_ssids())
check("A2c 真的回滚连回了切换前网络",
      "<disconnect>" in connects and connects[-1] == "YL-MIFI-000500", connects)
check("A2d 日志含「切换后无外网」", "切换后无外网" in w.log.text())
check("A2e 回滚成功有 rollback 记录", "reason=rollback" in w.log.text(), w.log.text()[-200:])

# ── 3. 回滚也失败 → 不能假装成功 ──
w = make_sw()
w._can_switch = lambda: True
w._get_current_ssid = lambda: "YL-MIFI-000500"
w._wifi_associated = lambda: True
w._check_connectivity = lambda: False
ws._pick_best_bssid = lambda ssid: None
state = {"first": True}


def fake_run_failroll(cmd, *a, **kw):
    j = " ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
    if "wifi connect" in j:
        if state["first"]:
            state["first"] = False
            return R(0)                      # 首次连 C12345 成功
        return R(1)                          # 回滚连 YL 失败
    return R(0)


ws.subprocess.run = fake_run_failroll
ok = w._switch_to("C12345")
unpatch()
check("A3 回滚失败 → 仍返回 False", ok is False)
check("A3b 日志含 rollback_failed",
      "rollback_failed" in w.log.text(), w.log.text()[-300:])

# ── 3b. 成功切换会撤销该 SSID 的失败记忆 ──
w = make_sw()
w._can_switch = lambda: True
w._get_current_ssid = lambda: "YL-MIFI-000500"
w._wifi_associated = lambda: True
w._check_connectivity = lambda: True
ws._pick_best_bssid = lambda ssid: None
w._remember_bad_ssid("C12345")
check("A3c 前置：黑名单里有 C12345", "C12345" in w._bad_ssids())
patch_nmcli(0)
ok = w._switch_to("C12345")
unpatch()
check("A3d 验证通过后自动撤销黑名单", ok is True and "C12345" not in w._bad_ssids(),
      w._bad_ssids())

# ── 3c. DHCP 慢（关联 6s 才拿到 IP）不能被误判成"无外网" ──
w = make_sw()
w._can_switch = lambda: True
w._get_current_ssid = lambda: "YL-MIFI-000500"
ticks = {"n": 0}


def assoc_slow():
    ticks["n"] += 1
    return ticks["n"] > 12                   # 12 × 0.5s = 6s 后才"拿到 IP"


w._wifi_associated = assoc_slow
w._check_connectivity = lambda: True
ws._pick_best_bssid = lambda ssid: None
_real_sleep = time.sleep
time.sleep = lambda s: None                  # 测试里不真的等 6s
patch_nmcli(0)
ok = w._switch_to("C12345")
time.sleep = _real_sleep
unpatch()
check("A3e DHCP 6s → 仍判通过（不拉黑）", ok is True and "C12345" not in w._bad_ssids(),
      (ok, w._bad_ssids()))

# ── 4. 失败记忆 TTL / 上限 / 坏文件 ──
open(ws.BAD_SSID_FILE, "w", encoding="utf-8").write("{broken")
check("A4 坏文件 → 空记忆（不抛）", w._bad_ssids() == {})

w = make_sw()
w._remember_bad_ssid("C12345")
check("A5 写入后可读回", "C12345" in w._bad_ssids())
open(ws.BAD_SSID_FILE, "w", encoding="utf-8").write(
    json.dumps({"Old": time.time() - ws.BAD_SSID_TTL_SEC - 5}))
check("A6 过期项被丢弃", w._bad_ssids() == {}, w._bad_ssids())
os.unlink(ws.BAD_SSID_FILE)
for i in range(ws.BAD_SSID_MAX + 4):
    w._remember_bad_ssid("net%d" % i)
    time.sleep(0.002)
check("A7 超过上限只留 %d 条" % ws.BAD_SSID_MAX,
      len(w._bad_ssids()) == ws.BAD_SSID_MAX, len(w._bad_ssids()))
check("A7b 留下的是最近的", "net%d" % (ws.BAD_SSID_MAX + 3) in w._bad_ssids())

# ── 5. 车态闸 ──
gs = os.path.join(TMP, "guard_status.json")
ws.GUARD_STATUS_FILE_WIFI = gs
w = make_sw()
open(gs, "w", encoding="utf-8").write(json.dumps(
    {"vehicle": {"state": "driving", "speed": 0, "age_s": 5}}))
check("A8 state=driving → 禁切", w._vehicle_driving()[0] is True)
open(gs, "w", encoding="utf-8").write(json.dumps(
    {"vehicle": {"state": "online", "speed": 8.5, "age_s": 5}}))
check("A9 speed>3 → 禁切", w._vehicle_driving()[0] is True)
open(gs, "w", encoding="utf-8").write(json.dumps(
    {"vehicle": {"state": "online", "speed": 0, "age_s": 5}}))
check("A10 停着 → 允许切", w._vehicle_driving()[0] is False)
open(gs, "w", encoding="utf-8").write(json.dumps(
    {"vehicle": {"state": "online", "speed": 0, "age_s": 5000}}))
check("A11 age_s 过期 → 车态未知（放行）", w._vehicle_driving()[0] is False)
os.utime(gs, (time.time() - 5000, time.time() - 5000))
check("A12 文件 mtime 过期 → 车态未知（放行）", w._vehicle_driving()[0] is False)
os.unlink(gs)
check("A13 文件不存在 → 车态未知（放行）", w._vehicle_driving()[0] is False)

# ── 6. 扫描 diag：不可见 / 优先级为0 / 信号低 必须能分开 ──
w = make_sw()
lines = "C12345:97\nYL-MIFI-000500:92\nUnknown-Net:80\nWeakNet:10\n189-AP:67\n"
patch_nmcli(0)
ws.subprocess.run = lambda *a, **kw: R(0, lines, "")
nets, diag = w._scan_available()
unpatch()
names = [n["ssid"] for n in nets]
check("A14 优先级为 0 的网络被过滤出结果", "Unknown-Net" not in names, names)
check("A15 diag 记录 prio_zero", any("Unknown-Net" in x for x in diag["prio_zero"]), diag)
check("A16 diag 记录 seen 全部", len(diag["seen"]) == 5, diag["seen"])
check("A17 结果按优先级降序", names[0] == "YL-MIFI-000500", names)
ws.subprocess.run = lambda *a, **kw: R(1, "", "no sudo")
nets, diag = w._scan_available()
unpatch()
check("A18 nmcli 失败 → 空结果 + error 说明", nets == [] and diag["error"], diag)


# ── 7. full_check：行驶中不扫描、不切换 ──
def mk_full(connected=True, driving=(False, ""), scan=None, home=True):
    v = make_sw()
    v._read_location_state = lambda: (("home" if home else "away"), 5)
    v._get_home_allowed = lambda: {"C12345", "189-AP"}
    v._get_current_ssid = lambda: "YL-MIFI-000500"
    v._check_connectivity = lambda: connected
    v._vehicle_driving = lambda: driving
    v._scan_available = lambda: scan if scan is not None else ([], {
        "seen": [], "prio_zero": [], "low_signal": [], "error": ""})
    v._bad_ssids = lambda: {}
    v._switched = []
    v._recovered = []
    v._switch_to = lambda ssid, force=False, verify=True, retries=None: (
        v._switched.append(ssid) or True)
    v._recover_network = lambda at_home, allowed: v._recovered.append(at_home)
    v._start_ap_fallback = lambda: None
    return v


w = mk_full(connected=True, driving=(True, "state=driving"))
w.full_check()
check("A19 行驶中：不扫描不切换", w._switched == [] and "reason=driving" in w.log.text(),
      w.log.text()[-200:])

w = mk_full(connected=True, scan=([], {"seen": ["YL-MIFI-000500", "Other"],
                                      "prio_zero": ["Other=80"],
                                      "low_signal": [], "error": ""}))
w.full_check()
check("A20 在家+白名单不可见+当前能上网 → 保持现状且不回落",
      w._switched == [] and w._recovered == [], (w._switched, w._recovered))
check("A21 日志含 m69_exempt 与计数",
      "m69_exempt" in w.log.text() and "优先级被过滤 1 个" in w.log.text(),
      w.log.text()[-400:])

w = mk_full(connected=True, scan=([], {"seen": [], "prio_zero": [],
                                      "low_signal": [], "error": ""}))
w.full_check()
check("A22 白名单不可用时**不新开**「回落全表」入口（旧实现也无此路径）",
      w._recovered == [], w._recovered)
check("A23 日志不含 m69_fallback", "m69_fallback" not in w.log.text())

w = mk_full(connected=True, scan=([{"ssid": "C12345", "signal": 90, "priority": 500},
                                   {"ssid": "189-AP", "signal": 70, "priority": 50}],
                                  {"seen": ["C12345", "189-AP"], "prio_zero": [],
                                   "low_signal": [], "error": ""}))
w.full_check()
check("A24 在家+白名单可见 → 纠正到最优那个", w._switched == ["C12345"], w._switched)

# 失败记忆内的网络不入选（主动路径）
w = mk_full(connected=True, scan=([{"ssid": "C12345", "signal": 90, "priority": 500}],
                                  {"seen": ["C12345"], "prio_zero": [],
                                   "low_signal": [], "error": ""}))
w._bad_ssids = lambda: {"C12345": time.time() - 10}
w.full_check()
check("A25 失败记忆期内不再主动切它", w._switched == [], w._switched)
check("A26 日志含 reason=bad_ssid", "bad_ssid" in w.log.text(), w.log.text()[-300:])

# 断网恢复路径仍允许尝试失败记忆内的网络
w = mk_full(connected=False, scan=([{"ssid": "C12345", "signal": 90, "priority": 500}],
                                   {"seen": ["C12345"], "prio_zero": [],
                                    "low_signal": [], "error": ""}))
w._switch_to = lambda ssid, force=False, verify=True, retries=None: (w._switched.append(ssid) or True)
route = []
w._recover_network = ws.WifiSmartSwitch._recover_network.__get__(w)
w._start_ap_fallback = lambda: route.append("ap")
w.full_check()
check("A27 断网恢复不跳过失败记忆网络", w._switched == ["C12345"], w._switched)

# 恢复路径必须 verify=False（不因无外网回滚/拉黑，也不平白开 AP）
w = mk_full(connected=False, scan=([{"ssid": "C12345", "signal": 90, "priority": 500}],
                                   {"seen": ["C12345"], "prio_zero": [],
                                    "low_signal": [], "error": ""}))
ver = []
w._switch_to = lambda ssid, force=False, verify=True, retries=None: (
    ver.append((ssid, force, verify)) or True)
w._verify_after_switch = lambda ssid: False
ap = []
w._start_ap_fallback = lambda: ap.append(1)
w._recover_network = ws.WifiSmartSwitch._recover_network.__get__(w)
w.full_check()
check("A28 恢复路径 verify=False 且无外网也不开 AP",
      ver and ver[0][2] is False and ap == [], (ver, ap))
check("A29 无外网时留了 warning", "探测无外网" in w.log.text(), w.log.text()[-200:])

print("")
print("=" * 46)
print("结果: %d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)

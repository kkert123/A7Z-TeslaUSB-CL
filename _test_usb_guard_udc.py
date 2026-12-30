#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_test_usb_guard_udc.py — usb_guard L1 绑错 UDC 对齐 + 回读 state + 选口规则测试（M188）

覆盖：
1) _do_l1 发现 gadget 绑错口（snap.udc=4100000 ≠ _pick_udc()=6a00000）
   → 不再对错口 soft_connect，直接走 _do_l2 完整重绑；且补记 stages_done={"L2"} +
   重动作计数 1（防止 tick 下一轮重复 restart / 熔断少计）
2) _do_l1 正常（绑定=车机口）→ 走 _op_l1，target=snap.udc
3) _do_l1 snap.udc 为空 → target=_pick_udc()
4) _op_l1 soft_connect 分支：返回说明含「回读 state=」
5) _op_l1 回退分支（无 soft_connect）：绑回后说明含「回读 state=」
6) _pick_udc：优先 xhci/dwc3 车机口、跳过被其它 gadget 占用的 UDC

运行：python _test_usb_guard_udc.py
"""
import os
import shutil
import sys
import time
import types

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
if "fcntl" not in sys.modules:      # Windows 上无 fcntl；本测试不触达加锁路径
    sys.modules["fcntl"] = types.ModuleType("fcntl")
import usb_guard as ug  # noqa: E402

TMP = os.path.join(ROOT, ".workbuddy", "tmp", "guardudc_test")
XHCI = "6a00000.xhci2-controller"
SUNXI = "4100000.udc-controller"


def main():
    fails = 0

    def check(name, cond, extra=""):
        nonlocal fails
        print("%s %-46s %s" % ("PASS" if cond else "FAIL", name, extra))
        if not cond:
            fails += 1

    orig_pick = ug._pick_udc
    orig_lock = ug._with_gadget_lock
    orig_cls = ug.UDC_CLASS_DIR
    orig_file = ug.UDC_FILE
    orig_gab = ug.GADGET_BASE_DIR
    real_sleep = time.sleep
    try:
        g = ug.UsbGuard.__new__(ug.UsbGuard)
        g.stages_done = set()
        g.heavy_action_times = []
        hits = {"l2": 0, "targets": []}
        g._do_l2 = lambda snap: (hits.__setitem__("l2", hits["l2"] + 1) or True)
        ug._with_gadget_lock = lambda fn, target: (hits["targets"].append(target) or (True, "mock"))
        ug._pick_udc = lambda: XHCI

        # 1) 绑错 UDC → 转 L2，不 soft_connect 错口；补记 L2 + 重动作
        r = g._do_l1({"udc": SUNXI, "state": "not attached"})
        check("wrong_udc_routes_to_l2",
              r is True and hits["l2"] == 1 and hits["targets"] == []
              and g.stages_done == {"L2"} and len(g.heavy_action_times) == 1,
              "l2=%d targets=%s stages=%s heavy=%d" % (
                  hits["l2"], hits["targets"], sorted(g.stages_done), len(g.heavy_action_times)))

        # 2) 正常绑定 → 走 L1，target=snap.udc
        r = g._do_l1({"udc": XHCI, "state": "default"})
        check("correct_udc_uses_l1", r is True and hits["targets"] == [XHCI],
              "targets=%s" % hits["targets"])

        # 3) snap.udc 为空 → target=_pick_udc()
        r = g._do_l1({"udc": "", "state": ""})
        check("empty_udc_uses_pick", r is True and hits["targets"] == [XHCI, XHCI],
              "targets=%s" % hits["targets"])

        # 4/5) _op_l1 回读 state
        shutil.rmtree(TMP, ignore_errors=True)
        os.makedirs(os.path.join(TMP, "udc", XHCI))
        os.makedirs(os.path.join(TMP, "gadget"))
        udc_file = os.path.join(TMP, "gadget", "UDC")
        sc = os.path.join(TMP, "udc", XHCI, "soft_connect")
        st = os.path.join(TMP, "udc", XHCI, "state")
        open(st, "w").write("configured\n")
        open(sc, "w").write("")
        ug.UDC_CLASS_DIR = os.path.join(TMP, "udc")
        ug.UDC_FILE = udc_file
        time.sleep = lambda s: None

        ok, note = ug._op_l1(XHCI)
        check("op_l1_soft_connect_reads_state", ok is True and "回读 state=configured" in note,
              repr(note))

        os.remove(sc)               # 无 soft_connect → 回退 UDC 解绑/重绑
        open(udc_file, "w").write("\n")
        ok2, note2 = ug._op_l1(XHCI)
        bound = open(udc_file).read().strip()
        check("op_l1_fallback_reads_state",
              ok2 is True and bound == XHCI and "回读 state=configured" in note2,
              "bound=%r note=%r" % (bound, note2))

        # 6) _pick_udc（用真实原函数 + mock 目录）
        base = os.path.join(TMP, "pick")
        ucd = os.path.join(base, "udc")
        gab = os.path.join(base, "gadgets")
        os.makedirs(os.path.join(ucd, SUNXI))
        os.makedirs(os.path.join(ucd, XHCI))
        os.makedirs(os.path.join(gab, "tesla_usb"))
        open(os.path.join(gab, "tesla_usb", "UDC"), "w").write("\n")
        ug.UDC_CLASS_DIR = ucd
        ug.GADGET_BASE_DIR = gab
        check("pick_prefers_xhci", orig_pick() == XHCI, orig_pick())

        os.makedirs(os.path.join(gab, "other_g"))
        open(os.path.join(gab, "other_g", "UDC"), "w").write(XHCI + "\n")
        check("pick_skips_busy_elsewhere", orig_pick() == SUNXI, orig_pick())

        shutil.rmtree(os.path.join(gab, "other_g"))
        shutil.rmtree(os.path.join(ucd, XHCI))
        os.makedirs(os.path.join(ucd, "dwc3.0-controller"))
        check("pick_dwc3_name", orig_pick() == "dwc3.0-controller", orig_pick())
    finally:
        time.sleep = real_sleep
        ug._pick_udc = orig_pick
        ug._with_gadget_lock = orig_lock
        ug.UDC_CLASS_DIR = orig_cls
        ug.UDC_FILE = orig_file
        ug.GADGET_BASE_DIR = orig_gab
        shutil.rmtree(TMP, ignore_errors=True)

    print("=" * 60)
    print("RESULT: %s" % ("ALL PASS" if fails == 0 else "%d FAILED" % fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

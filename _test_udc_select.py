#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_test_udc_select.py — usb_gadget_init.sh get_udc() 选口回归测试（M188）

背景：dwc3 UDC(6a00000.xhci2-controller) 解绑后 state 残留 configured / 随后呈
default，旧 get_udc() 用 state=="not attached" 过滤会把车机口跳过，落到
4100000.udc-controller（sunxi USB2 UDC，非车机口）→「Edit→Present 切换后车机识别不到」。

做法：从 usb_gadget_init.sh 截出 _udc_busy_elsewhere/get_udc 原文，把 sysfs 路径
替换成临时 mock 目录后真正用 bash 跑，断言选中的 UDC 名。

运行：python _test_udc_select.py
"""
import os
import re
import shutil
import subprocess
import sys
ROOT = os.path.dirname(os.path.abspath(__file__))
TMP_BASE = os.path.join(ROOT, ".workbuddy", "tmp")
os.makedirs(TMP_BASE, exist_ok=True)


def to_msys(p):
    """Windows 绝对路径 → MSYS(/d/...) 形式（PortableGit bash 用）。"""
    p = p.replace("\\", "/")
    if len(p) > 1 and p[1] == ":":
        return "/" + p[0].lower() + p[2:]
    return p
SCRIPT = os.path.join(ROOT, "usb_gadget_init.sh")
BASH = os.environ.get("A7Z_TEST_BASH") or (
    r"C:\Users\OpenClaw\.workbuddy\binaries\PortableGit\versions\1.2.0\bin\bash.exe"
)
if not os.path.exists(BASH):
    BASH = shutil.which("bash") or "bash"


def extract_func(text, name):
    """截取 bash 函数 name() { ... } 的原文（到行首 '}' 为止）。"""
    lines = text.splitlines()
    out, on = [], False
    for ln in lines:
        if not on:
            if ln.startswith(name + "()"):
                on = True
                out.append(ln)
        else:
            out.append(ln)
            if ln.rstrip() == "}":
                break
    if not on:
        raise RuntimeError("函数不存在: %s" % name)
    return "\n".join(out)


# 旧版 get_udc（v0.4.0.7，内嵌快照）：仅用作「同一 mock 场景下旧逻辑确实误选 4100000」的
# 对照，证明本组用例确实覆盖根因。不能用 git HEAD 动态取——提交后 HEAD 就是新版，对照会自我失效。
LEGACY_GET_UDC = """get_udc() {
    for name in $(ls -1 /sys/class/udc/ 2>/dev/null); do
        state=$(cat /sys/class/udc/$name/state 2>/dev/null)
        [ "$state" = "not attached" ] || continue
        [[ "$name" == *xhci* ]] && { echo "$name"; return 0; }
    done
    for name in $(ls -1 /sys/class/udc/ 2>/dev/null); do
        state=$(cat /sys/class/udc/$name/state 2>/dev/null)
        [ "$state" = "not attached" ] && { echo "$name"; return 0; }
    done
    return 1
}"""


def build_runner(tmp_real, funcs):
    """把函数原文路径替换成 mock 目录，写成可 source 的 bash 文件。"""
    tmp = to_msys(tmp_real)
    src = funcs.replace("/sys/class/udc", tmp + "/udc")
    src = src.replace("/sys/kernel/config/usb_gadget", tmp + "/gadgets")
    path = os.path.join(tmp_real, "runner.sh")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("#!/bin/bash\nGADGET_NAME=\"tesla_usb\"\n" + src + "\nUDC=$(get_udc)\n_rc=$?\necho \"$UDC\"\nexit $_rc\n")
    return path


def setup_env(tmp, udcs, gadgets=None):
    """udcs: {name: state}; gadgets: {gadget: udc-or-empty}"""
    for sub in ("udc", "gadgets"):
        p = os.path.join(tmp, sub)
        shutil.rmtree(p, ignore_errors=True)
        os.makedirs(p)
    for name, state in udcs.items():
        d = os.path.join(tmp, "udc", name)
        os.makedirs(d)
        with open(os.path.join(d, "state"), "w", encoding="utf-8") as f:
            f.write(state + "\n")
    for g, u in (gadgets or {}).items():
        d = os.path.join(tmp, "gadgets", g)
        os.makedirs(d)
        with open(os.path.join(d, "UDC"), "w", encoding="utf-8") as f:
            f.write(u + "\n")


def run_runner(script):
    r = subprocess.run([BASH, to_msys(script)], capture_output=True, text=True, timeout=30)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def main():
    src = open(SCRIPT, encoding="utf-8").read()
    funcs = extract_func(src, "_udc_busy_elsewhere") + "\n" + extract_func(src, "get_udc")
    old_funcs = LEGACY_GET_UDC
    fails = 0

    def case(name, udcs, gadgets, expect, expect_rc=None):
        nonlocal fails
        tmp = os.path.join(TMP_BASE, "udcsel_%s" % name)
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        try:
            setup_env(tmp, udcs, gadgets)
            rc, out, err = run_runner(build_runner(tmp, funcs))
            ok = (out == expect) and (expect_rc is None or rc == expect_rc)
            if old_funcs and name == "residual_configured_reproduces_bug":
                # 对照：旧逻辑在同场景下必须选错（4100000），证明本用例确实覆盖根因
                setup_env(tmp, udcs, gadgets)
                orc, oout, _ = run_runner(build_runner(tmp, old_funcs))
                ok = ok and (oout == "4100000.udc-controller" and orc == 0)
                print("   [对照] 旧 get_udc → %r（预期误选 4100000）" % oout)
            print("%s %-42s out=%r rc=%d%s" % (
                "PASS" if ok else "FAIL", name, out, rc, (" err=" + err[:80]) if err else ""))
            if not ok:
                fails += 1
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    case("residual_configured_reproduces_bug",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "configured"}, {}, "6a00000.xhci2-controller")
    case("default_after_unbind",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "default"}, {}, "6a00000.xhci2-controller")
    case("attached_state",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "attached"}, {}, "6a00000.xhci2-controller")
    case("boot_both_not_attached",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "not attached"}, {}, "6a00000.xhci2-controller")
    case("dwc3_named_controller_priority",
         {"4100000.udc-controller": "not attached",
          "dwc3.0-controller": "configured"}, {}, "dwc3.0-controller")
    case("no_xhci_fallback_not_attached",
         {"4100000.udc-controller": "not attached"}, {}, "4100000.udc-controller")
    case("xhci_taken_by_other_gadget",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "configured"},
         {"other_gadget": "6a00000.xhci2-controller"}, "4100000.udc-controller")
    case("own_gadget_stale_not_busy",
         {"4100000.udc-controller": "not attached",
          "6a00000.xhci2-controller": "configured"},
         {"tesla_usb": "6a00000.xhci2-controller"}, "6a00000.xhci2-controller")
    case("fallback_first_when_no_not_attached",
         {"4100000.udc-controller": "default"}, {}, "4100000.udc-controller")
    case("no_udc_at_all", {}, {}, "", expect_rc=1)

    print("=" * 60)
    print("RESULT: %s" % ("ALL PASS" if fails == 0 else "%d FAILED" % fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

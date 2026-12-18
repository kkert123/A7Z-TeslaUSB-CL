#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TeslaUSB A7Z 异常关机 boot 日志自动采集器

由 systemd 单元 teslausb-bootlog.service 在每次启动时（multi-user.target）拉起一次：

  1) 读取 journal 中「上一次 boot」的末尾记录，判断是否为干净关机：
       出现 Journal stopped / systemd-shutdown / Reached target reboot|poweroff|halt
     → 干净关机；否则视为断电 / 硬复位 / 看门狗复位等异常结束。
  2) 异常时，把上一次 boot 的 journal / kernel / err 与本次启动的关键状态
     落盘到 /opt/radxa_data/boot_logs/bootlog-<上次boot_id前8位>-<时间>/。
  3) 同时统计上一次 boot 的 monotonic 与 wall 时间差并写入 summary.txt，并检索
     内核/systemd 的显式挂起标记（`PM: suspend` / `systemd-sleep`）：
     A7Z 无 RTC，冷启动后 NTP 校时会让 wall 时钟前跳，连 tailscaled 也会误报
     `time jump detected (slept ...)`；因此只有内核/systemd 显式标记才判
     suspend_suspected=True，wall/monotonic 差值与 tailscaled 线索仅作参考。
  4) 同一 boot_id 只处理一次（.state.json 原子写）；最多保留 20 份采集结果。

只依赖 Python 3 标准库与系统自带 journalctl / systemctl；任何失败都不影响启动
（退出码恒为 0，错误写入 stdout 由 journal 收录）。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

DEFAULT_OUT_DIR = "/opt/radxa_data/boot_logs"
STATE_FILE_NAME = ".state.json"
MAX_COLLECTIONS = 20
COLLECTION_PREFIX = "bootlog-"

# 干净关机标记（上一次 boot 末尾 60 行内出现任一即判为正常关机）
CLEAN_MARKERS = (
    "Journal stopped",
    "systemd-shutdown[",
    "Reached target reboot.target",
    "Reached target poweroff.target",
    "Reached target halt.target",
    "Reached target kexec.target",
)

# 时间跳变阈值（秒）：wall 增量 - monotonic 增量 超过该值仅作参考信息。
# 注意：A7Z 无 RTC 电池，冷启动后 NTP 校时会让 wall 时钟大幅跳变 → 不能仅凭差值判挂起。
TIME_JUMP_THRESHOLD_SEC = 60

# 显式挂起/恢复标记（journalctl -g 正则）：只认内核/systemd 的挂起标记。
# 注意：不能把 tailscaled 的 `time jump detected (slept ...)` 当挂起判据 ——
# A7Z 无 RTC，NTP 校时造成 wall 时钟前跳时 tailscaled 也会报 slept（实测 boot -1
# 被误报 slept 2m10s），只能作为时间跳变的辅助线索。
SUSPEND_MARKER_REGEX = (
    "PM: suspend (entry|exit)|systemd-sleep|systemd-suspend|"
    "Suspending system|Reached target sleep"
)
TIME_JUMP_MARKER_REGEX = "time jump detected \\(slept"


def _run(cmd, timeout=30):
    """执行命令，返回 (rc, stdout, stderr)；异常/超时返回 (-1, '', 原因)。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=timeout)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", "timeout after %ss: %s" % (timeout, " ".join(cmd))
    except Exception as e:  # noqa: BLE001
        return -1, "", "%s: %s" % (type(e).__name__, e)


def _current_boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return ""


def _read_state(out_dir):
    path = os.path.join(out_dir, STATE_FILE_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(out_dir, state):
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, STATE_FILE_NAME)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        print("[bootlog] 写状态文件失败: %s" % e)


def _list_boots():
    """解析 journalctl --list-boots，返回 [{'idx': int, 'boot_id': str, 'first': str, 'last': str}]。"""
    rc, out, err = _run(["journalctl", "--list-boots", "--no-pager"], timeout=20)
    boots = []
    if rc != 0:
        print("[bootlog] journalctl --list-boots 失败: %s" % (err or out).strip()[:300])
        return boots
    pat = re.compile(r"^\s*(-?\d+)\s+([0-9a-fA-F]{32})\s+(.*)$")
    for line in out.splitlines():
        m = pat.match(line)
        if not m:
            continue
        boots.append({
            "idx": int(m.group(1)),
            "boot_id": m.group(2).lower(),
            "span": m.group(3).strip(),
        })
    return boots


def _journal_tail(boot_idx, n=60, extra=None, timeout=25):
    cmd = ["journalctl", "-b", str(boot_idx), "-n", str(n),
           "--no-pager", "-o", "short-iso"]
    if extra:
        cmd.extend(extra)
    rc, out, err = _run(cmd, timeout=timeout)
    if rc != 0:
        return "", (err or out).strip()
    return out, ""


def classify_prev_boot(tail_text):
    """根据上一次 boot 末尾日志判断是否干净关机。

    返回 (is_clean, matched_marker_or_None)。
    """
    if not tail_text:
        return False, None
    for marker in CLEAN_MARKERS:
        if marker in tail_text:
            return True, marker
    return False, None


def _entry_time_bounds(boot_idx):
    """取某次 boot 首/末条 journal 的 (realtime_us, monotonic_us)，失败返回 None。"""
    def _one(extra):
        # journalctl -n +1 表示「从最开头起取 1 条」（首条）；-n 1 取末条
        cmd = ["journalctl", "-b", str(boot_idx), "--no-pager",
               "-o", "json"] + extra
        rc, out, _err = _run(cmd, timeout=20)
        if rc != 0 or not out.strip():
            return None
        line = out.strip().splitlines()[0]
        try:
            obj = json.loads(line)
            rt = int(obj.get("__REALTIME_TIMESTAMP", 0))
            mono = int(obj.get("__MONOTONIC_TIMESTAMP", 0))
            return rt, mono
        except Exception:  # noqa: BLE001
            return None

    first = _one(["-n", "+1"])
    last = _one(["-n", "1"])
    if not first or not last:
        return None
    return first, last


def detect_time_jump(boot_idx):
    """返回 dict: {'excess_sec': float|None, 'suspend_suspected': bool}。"""
    bounds = _entry_time_bounds(boot_idx)
    if not bounds:
        return {"excess_sec": None, "suspend_suspected": False}
    (rt1, mono1), (rt2, mono2) = bounds
    excess = ((rt2 - rt1) - (mono2 - mono1)) / 1_000_000.0
    return {
        "excess_sec": round(excess, 1),
        "suspend_suspected": excess > TIME_JUMP_THRESHOLD_SEC,
    }


def _find_markers(boot_idx, regex, timeout=25):
    """检索某次 boot 中匹配 regex 的日志行，返回 (lines[:20], err)。"""
    rc, out, err = _run(
        ["journalctl", "-b", str(boot_idx), "--no-pager", "-o", "short-iso",
         "-g", regex], timeout=timeout)
    if rc != 0:
        return [], (err or out).strip()
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return lines[:20], ""


def find_suspend_markers(boot_idx, timeout=25):
    """检索某次 boot 中显式的内核/systemd suspend/resume 日志标记。"""
    return _find_markers(boot_idx, SUSPEND_MARKER_REGEX, timeout=timeout)


def find_time_jump_markers(boot_idx, timeout=25):
    """检索 tailscaled 的 time jump 日志（仅辅助线索，不单独判 suspend）。"""
    return _find_markers(boot_idx, TIME_JUMP_MARKER_REGEX, timeout=timeout)


def _find_shutdown_trace_tail(n=2000):
    """取最新的 shutdown-trace 日志末尾 n 行（存在才取）。"""
    candidates = []
    try:
        for name in os.listdir("/var/log"):
            if name.startswith("shutdown-trace.log"):
                p = os.path.join("/var/log", name)
                if os.path.isfile(p):
                    candidates.append(p)
    except Exception:  # noqa: BLE001
        return ""
    if not candidates:
        return ""
    newest = max(candidates, key=lambda p: os.path.getmtime(p))
    try:
        with open(newest, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "# source: %s\n%s" % (newest, "".join(lines[-n:]))
    except Exception:  # noqa: BLE001
        return ""


def _system_state_text(current_boot_id):
    parts = []
    parts.append("date: %s" % time.strftime("%Y-%m-%d %H:%M:%S %z"))
    parts.append("current_boot_id: %s" % current_boot_id)
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            parts.append("uptime_sec: %s" % f.read().split()[0])
    except Exception:  # noqa: BLE001
        pass
    try:
        with open("/proc/cmdline", "r", encoding="utf-8") as f:
            parts.append("cmdline: %s" % f.read().strip())
    except Exception:  # noqa: BLE001
        pass
    for label, path in (
        ("nvme_state", "/sys/class/nvme/nvme0/state"),
        ("nvme_ps_max_latency_us", "/sys/module/nvme_core/parameters/default_ps_max_latency_us"),
        ("pcie_aspm_policy", "/sys/module/pcie_aspm/parameters/policy"),
        ("watchdog_stop_on_reboot", "/sys/module/watchdog/parameters/stop_on_reboot"),
    ):
        try:
            with open(path, "r", encoding="utf-8") as f:
                parts.append("%s: %s" % (label, f.read().strip()))
        except Exception:  # noqa: BLE001
            parts.append("%s: <unavailable>" % label)
    # v0.4.0.5：记录禁挂起配置状态（与 upgrade_service._ensure_no_suspend 对应）
    for target in ("sleep.target", "suspend.target", "hibernate.target",
                   "hybrid-sleep.target", "suspend-then-hibernate.target"):
        p = "/etc/systemd/system/" + target
        try:
            val = os.readlink(p) if os.path.islink(p) else "<not masked>"
        except OSError:
            val = "<unreadable>"
        parts.append("mask_%s: %s" % (target, val))
    parts.append("logind_no_suspend_conf: %s" % (
        "present" if os.path.isfile("/etc/systemd/logind.conf.d/10-a7z-no-suspend.conf")
        else "missing"))

    rc, out, _err = _run(["journalctl", "--list-boots", "--no-pager"], timeout=20)
    if rc == 0:
        parts.append("\n--- journalctl --list-boots ---\n" + out.strip())
    rc, out, _err = _run(["systemctl", "--failed", "--no-pager", "--no-legend"], timeout=15)
    parts.append("\n--- systemctl --failed ---\n" + (out.strip() or "(none)"))
    rc, out, _err = _run(["free", "-m"], timeout=10)
    if rc == 0:
        parts.append("\n--- free -m ---\n" + out.strip())
    return "\n".join(parts) + "\n"


def _prune_collections(out_dir, keep=MAX_COLLECTIONS):
    try:
        dirs = []
        for name in os.listdir(out_dir):
            if name.startswith(COLLECTION_PREFIX):
                p = os.path.join(out_dir, name)
                if os.path.isdir(p):
                    dirs.append(p)
        dirs.sort(key=lambda p: os.path.getmtime(p))
        while len(dirs) > keep:
            oldest = dirs.pop(0)
            shutil.rmtree(oldest, ignore_errors=True)
            print("[bootlog] 清理旧采集目录: %s" % oldest)
    except Exception as e:  # noqa: BLE001
        print("[bootlog] 清理旧采集失败: %s" % e)


def collect(out_dir, dry_run=False):
    os.makedirs(out_dir, exist_ok=True)
    current_id = _current_boot_id()
    state = _read_state(out_dir)
    if not current_id:
        print("[bootlog] 无法读取当前 boot_id，跳过")
        return 0
    if state.get("last_boot_id") == current_id:
        print("[bootlog] 本次 boot 已处理过（%s），跳过" % current_id[:8])
        return 0

    boots = _list_boots()
    prev = next((b for b in boots if b["idx"] == -1), None)
    if prev is None:
        print("[bootlog] 无上一次 boot 记录，初始化状态")
        if not dry_run:
            _write_state(out_dir, {
                "last_boot_id": current_id,
                "processed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "result": "no_previous_boot",
            })
        return 0

    prev_idx = prev["idx"]
    prev_id = prev["boot_id"]
    tail, tail_err = _journal_tail(prev_idx, n=60)
    clean, marker = classify_prev_boot(tail)
    jump = detect_time_jump(prev_idx)
    suspend_markers, suspend_err = find_suspend_markers(prev_idx)
    timejump_markers, timejump_err = find_time_jump_markers(prev_idx)
    suspend_suspected = bool(suspend_markers)

    print("[bootlog] 上一次 boot=%s span=%s clean=%s marker=%s time_excess=%ss "
          "suspend=%s markers=%d timejump_markers=%d"
          % (prev_id[:8], prev["span"], clean, marker,
             jump.get("excess_sec"), suspend_suspected,
             len(suspend_markers), len(timejump_markers)))

    if clean:
        if not dry_run:
            _write_state(out_dir, {
                "last_boot_id": current_id,
                "prev_boot_id": prev_id,
                "processed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "result": "clean_shutdown",
                "time_jump_excess_sec": jump.get("excess_sec"),
                "suspend_suspected": suspend_suspected,
                "suspend_markers": len(suspend_markers),
                "tailscaled_time_jump_markers": len(timejump_markers),
            })
        return 0

    # ── 异常关机：采集 ──
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dirname = "%s%s-%s" % (COLLECTION_PREFIX, prev_id[:8], stamp)
    target = os.path.join(out_dir, dirname)
    if dry_run:
        print("[bootlog] (dry-run) 将采集到 %s" % target)
        return 0

    os.makedirs(target, exist_ok=True)
    errors = []

    def _write(name, text):
        try:
            with open(os.path.join(target, name), "w", encoding="utf-8",
                      errors="replace") as f:
                f.write(text or "")
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (name, e))

    rc, out, err = _run(
        ["journalctl", "-b", str(prev_idx), "-n", "5000",
         "--no-pager", "-o", "short-iso"], timeout=40)
    _write("prev_boot_journal_tail.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    rc, out, err = _run(
        ["journalctl", "-b", str(prev_idx), "-k", "-n", "50000",
         "--no-pager", "-o", "short-iso"], timeout=60)
    _write("prev_boot_kernel.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    rc, out, err = _run(
        ["journalctl", "-b", str(prev_idx), "-p", "err", "-n", "5000",
         "--no-pager", "-o", "short-iso"], timeout=40)
    _write("prev_boot_errors.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    rc, out, err = _run(
        ["sh", "-c",
         "journalctl -b %d --no-pager -o short-iso -n +1 | head -n 200" % int(prev_idx)],
        timeout=25)
    _write("prev_boot_head.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    rc, out, err = _run(
        ["journalctl", "-b", "0", "-k", "-n", "50000",
         "--no-pager", "-o", "short-iso"], timeout=60)
    _write("current_boot_kernel.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    rc, out, err = _run(["dmesg"], timeout=20)
    _write("dmesg.txt", out if rc == 0 else "# rc=%s err=%s\n" % (rc, err))

    _write("shutdown_trace_tail.txt", _find_shutdown_trace_tail())
    _write("system_state.txt", _system_state_text(current_id))

    summary = []
    summary.append("TeslaUSB A7Z boot log collection")
    summary.append("collected_at: %s" % time.strftime("%Y-%m-%d %H:%M:%S %z"))
    summary.append("reason: previous boot did not end with clean shutdown markers")
    summary.append("previous_boot_id: %s" % prev_id)
    summary.append("previous_boot_span: %s" % prev["span"])
    summary.append("current_boot_id: %s" % current_id)
    summary.append("clean_marker_found: %s" % (marker or "none"))
    summary.append("prev_boot_tail_error: %s" % (tail_err or "none"))
    summary.append("time_jump_excess_sec: %s" % jump.get("excess_sec"))
    summary.append("suspend_markers_found: %d" % len(suspend_markers))
    summary.append("suspend_marker_error: %s" % (suspend_err or "none"))
    summary.append("tailscaled_time_jump_markers: %d" % len(timejump_markers))
    summary.append("tailscaled_time_jump_error: %s" % (timejump_err or "none"))
    summary.append("suspend_suspected: %s" % suspend_suspected)
    if suspend_suspected:
        summary.append("  note: explicit kernel/systemd suspend markers found in previous boot:")
        summary.extend("  " + ln for ln in suspend_markers)
    elif jump.get("excess_sec") is not None and jump.get("excess_sec") > TIME_JUMP_THRESHOLD_SEC:
        summary.append("  note: wall/monotonic difference > %ss but no kernel/systemd suspend "
                       "markers -> likely NTP clock step on RTC-less board (not definitive suspend)"
                       % TIME_JUMP_THRESHOLD_SEC)
        if timejump_markers:
            summary.append("  tailscaled time-jump lines (auxiliary only, NTP step also triggers):")
            summary.extend("  " + ln for ln in timejump_markers)
    summary.append("")
    summary.append("previous boot last 20 lines:")
    summary.append("\n".join(tail.splitlines()[-20:]))
    if errors:
        summary.append("")
        summary.append("collection_errors: %s" % "; ".join(errors))
    _write("summary.txt", "\n".join(summary) + "\n")

    _prune_collections(out_dir)
    _write_state(out_dir, {
        "last_boot_id": current_id,
        "prev_boot_id": prev_id,
        "processed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "result": "abnormal_collected",
        "collection_dir": target,
        "time_jump_excess_sec": jump.get("excess_sec"),
        "suspend_suspected": suspend_suspected,
        "suspend_markers": len(suspend_markers),
        "tailscaled_time_jump_markers": len(timejump_markers),
    })
    print("[bootlog] 已采集异常关机日志到 %s" % target)
    return 0


def status(out_dir):
    print("out_dir: %s" % out_dir)
    state = _read_state(out_dir)
    print("state: %s" % json.dumps(state, ensure_ascii=False))
    try:
        names = sorted(n for n in os.listdir(out_dir) if n.startswith(COLLECTION_PREFIX))
    except Exception:  # noqa: BLE001
        names = []
    print("collections (%d):" % len(names))
    for n in names:
        print("  %s" % n)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="TeslaUSB A7Z boot log collector")
    parser.add_argument("action", nargs="?", default="collect",
                        choices=("collect", "status"))
    parser.add_argument("--output-dir", default=os.environ.get(
        "BOOT_LOG_DIR", DEFAULT_OUT_DIR))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "status":
            return status(args.output_dir)
        return collect(args.output_dir, dry_run=args.dry_run)
    except Exception as e:  # noqa: BLE001
        print("[bootlog] 异常（忽略，不影响启动）: %s: %s" % (type(e).__name__, e))
        return 0


if __name__ == "__main__":
    sys.exit(main())

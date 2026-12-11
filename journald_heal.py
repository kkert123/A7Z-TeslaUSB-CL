#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A7Z journald 开机自愈（v0.3.1.97 / 方案 J2）

背景（2026-12-04 实证）
----------------------
06:49:18 硬件看门狗整机复位打断了 journal 写入，``system@...journal~`` 在 90%
位置留下 ``Bad message``。下次启动 rotate 后新建 ``system.journal`` 失败 →
``system_journal`` 句柄变 NULL → **只丢 ``_UID=0`` 的日志**（root / 服务 / 内核），
``_UID=1000`` 的 user journal 一直正常。

表现为「日志有内容」但关键取证全无，而 ``systemd-journald`` 报
``Result=success`` / ``NRestarts=0``，**永远不会自己恢复**。

本脚本把「下次损坏后自动恢复」变成开机动作。

判据设计（关键，别再踩）
------------------------
1. ``journalctl --verify`` 全部 PASS **不等于能写入**。12-04 那种「句柄 NULL」场景下
   没有任何文件处于损坏状态，verify 会全绿。所以 verify 只负责**找出要隔离的文件**，
   最终结论必须由**写入探针 + 回读**给出。
2. 回读必须 ``journalctl --sync`` 之后再读 —— 否则读到的是 journald 的**内存视图**，
   「能读到」只证明内存链路通，不证明落盘（假阳性陷阱）。
3. ``_UID=0`` 必须与 nonce **在同一条记录里**校验。只要窗口内出现任意 ``_UID=0``
   就判通过，会被旧记录骗过（v0.3.1.96 的真缺陷）。因此不再用 ``--since`` 墙钟窗口
   （本机无 RTC，时钟会跳），改用 ``-n 200`` 取最近记录。
4. **测不出来 ≠ 坏了**。命令超时/不存在 → ``unknown``，不计入「写不进去」。
   只在「命令成功返回且 nonce 确实没出现」时才判 ``failed``（系统性地把测量失败
   当故障，会引发无谓的 journald 重启 —— v0.3.1.96 的真缺陷）。

流程
----
  1. 运行态 verify → 收集 FAIL；排除**活跃** journal 文件（它们正被写，尾部不完整属正常）
  2. 有损坏：停 **socket + dev-log.socket + service** 三者 → 确认 inactive → 移文件 → 起
     （只停 service 不行：socket activation 会立刻把它拉活，隔离形同虚设）
  3. 探针验证（write + --sync + 按记录回读 + 同记录 ``_UID=0``）
  4. 探针 failed：``--rotate`` → restart journald → 再探针；unknown 不做动作
  5. 结果落 ``data/journald_heal_result.json``（持久分区，含 boot_id，不依赖 journal）

退出码：0 = ok 或 unknown（不制造开机噪音）；1 = failed（确实写不进去）。
"""

import argparse
import atexit
import json
import os
import shutil
import subprocess
import sys
import time

JOURNAL_ROOT = "/var/log/journal"
# L2（v0.3.1.97）：损坏文件移出 journal root —— 放进 root 内会被 --verify 反复扫到、
# 且不受 journald 配额约束，长时间运行会无限增长。放到持久数据分区并限保留份数。
CORRUPT_DIR = "/var/lib/teslausb/journald-corrupt"
CORRUPT_KEEP = 20            # 最多保留的损坏文件份数（超出按 mtime 删最旧）
RESULT_FILE = "/opt/radxa_data/teslausb/data/journald_heal_result.json"
BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"

# 停 journald 必须连 socket 一起停，否则任何进程写 /dev/log 都会通过 socket
# activation 把它拉回来（2026-12-10 实测：stop 后探针仍 True）。
JOURNALD_STOP_UNITS = ("systemd-journald.socket",
                       "systemd-journald-dev-log.socket",
                       "systemd-journald.service")
JOURNALD_START_UNITS = ("systemd-journald.socket",
                        "systemd-journald-dev-log.socket",
                        "systemd-journald.service")

PROBE_TAG = "a7z-jheal"
PROBE_TAGS = ("a7z-jheal", "a7z-jheal2")   # 两次探针用不同 tag，避免旧 nonce 命中
VERIFY_TIMEOUT = 120          # 600MB 归档实测几十秒；单元 TimeoutStartSec 已放宽到 360
WRITE_TIMEOUT = 8
READ_TIMEOUT = 10
STOP_WAIT = 10                # 等 journald 真正 inactive 的上限（秒）

_stopped_journald = [False]   # atexit 兜底用：脚本中途死掉也要把 journald 起回来


def log(msg):
    """标准输出（systemd 单元会 append 到 /var/log/teslausb-journald-heal.log）。"""
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def run(args, timeout=30):
    """执行命令，返回 (rc, stdout, stderr)；任何异常都折算成 rc=127/124，绝不抛。"""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", "timeout(%ss)" % timeout
    except FileNotFoundError:
        return 127, "", "not found: %s" % args[0]
    except Exception as e:
        return 127, "", "%s: %s" % (type(e).__name__, e)


def boot_id():
    try:
        with open(BOOT_ID_FILE, "r", encoding="utf-8") as f:
            return (f.read() or "").strip()
    except OSError:
        return ""


def journald_active():
    rc, out, _e = run(["systemctl", "is-active", "systemd-journald"], timeout=10)
    return (out or "").strip() == "active"


def stop_journald():
    """停 socket + service 并**确认 inactive**。返回 (stopped, detail)。

    必须在移动 journal 文件之前调用：journald 持有这些 inode 的 fd，
    进程活着时移文件既无法真正隔离，也会让新写入落到被移走的文件上。

    顺序是 **socket → service**：先断 socket 才能阻止「stop 之后立刻被
    socket activation 拉活」（2026-12-10 实测就是这个坑）。
    逐个 unit 单独停，某个名字在当前 systemd 版本不存在也不会连累其它。
    """
    rcs = {}
    for unit in JOURNALD_STOP_UNITS:
        rc, _o, err = run(["systemctl", "stop", unit], timeout=20)
        rcs[unit] = rc
    deadline = time.time() + STOP_WAIT
    while time.time() < deadline:
        if not journald_active():
            _stopped_journald[0] = True
            return True, {"rcs": rcs}
        time.sleep(0.5)
    return False, {"rcs": rcs, "still_active_after_s": STOP_WAIT}


def start_journald():
    """把 socket 与 service 起回来并确认 active。返回 (ok, detail)。"""
    rcs = {}
    for unit in JOURNALD_START_UNITS:
        rc, _o, _e = run(["systemctl", "start", unit], timeout=20)
        rcs[unit] = rc
    ok = journald_active()
    if ok:
        _stopped_journald[0] = False
    return ok, {"rcs": rcs, "active": ok}


def _restart_if_stopped():
    """atexit 兜底：脚本异常退出时也要把 journald 拉回来，避免整机无日志。"""
    if _stopped_journald[0]:
        log("atexit：检测到 journald 仍处停止态，强制启动")
        start_journald()


def _active_journal_names():
    """返回「正在写的」journal 文件名集合。

    ``system.journal`` / ``user-<uid>.journal`` 是 journald 当前活动文件，
    其尾部尚未落盘时 ``--verify`` 可能报 Bad message —— 那是正常写入中，
    不是损坏。把它们排除在隔离名单外（H4）。
    """
    act = set()
    try:
        for entry in os.listdir(JOURNAL_ROOT):
            d = os.path.join(JOURNAL_ROOT, entry)
            if not os.path.isdir(d) or os.path.realpath(d) == os.path.realpath(CORRUPT_DIR):
                continue
            try:
                for name in os.listdir(d):
                    if name == "system.journal" or (
                            name.startswith("user-") and name.endswith(".journal")):
                        act.add(name)
            except OSError:
                continue
    except OSError:
        pass
    return act


def verify_failures():
    """返回 ``(损坏文件列表, verify是否可用, 被排除的活跃文件列表)``。

    ``--verify`` 逐文件输出 PASS/FAIL（文件数只有几十行，不必加 ``--quiet``：
    不同 systemd 版本对 quiet 的抑制范围不一致，宁可直接按前缀过滤）。
    rc=1 表示存在问题。解析失败一律返回空列表 + 可用性 False，由探针兜底判定。
    """
    rc, out, err = run(["journalctl", "--verify"], timeout=VERIFY_TIMEOUT)
    text = (out or "") + "\n" + (err or "")
    found, active = [], []
    skip = _active_journal_names()
    for line in text.splitlines():
        line = line.strip()
        # 形如：FAIL: /var/log/journal/<id>/system@xxx.journal~ (Bad message)
        if not line.startswith("FAIL:"):
            continue
        rest = line[len("FAIL:"):].strip()
        path = rest.split(" (")[0].strip()
        if not os.path.isabs(path):
            continue
        if os.path.basename(path) in skip:
            if path not in active:
                active.append(path)
            continue
        if path not in found:
            found.append(path)
    usable = rc in (0, 1)
    if not usable:
        log("verify 不可用（rc=%s），跳过隔离，直接探针判定" % rc)
    if active:
        log("排除 %d 个活跃 journal 文件（写入中，尾部不完整属正常）" % len(active))
    return found, usable, active


def _within_journal_root(path):
    """只允许动 /var/log/journal 下的真实文件，防解析出错导致误移动。"""
    try:
        real = os.path.realpath(path)
        root = os.path.realpath(JOURNAL_ROOT)
    except OSError:
        return False
    return real.startswith(root + os.sep) and os.path.isfile(real)


def _prune_corrupt(keep=CORRUPT_KEEP):
    """corrupt/ 只保留最近的 keep 份（按 mtime）。

    证据要留，但不能无限增长：损坏文件常有几十 MB，长期累积能把数据分区吃满，
    进而让「自愈」本身变成新的故障源。删除前后都记日志，删了几份一目了然。
    """
    try:
        names = [n for n in os.listdir(CORRUPT_DIR)
                 if os.path.isfile(os.path.join(CORRUPT_DIR, n))]
    except OSError:
        return 0
    if len(names) <= keep:
        return 0
    names.sort(key=lambda n: os.path.getmtime(os.path.join(CORRUPT_DIR, n)))
    drop = names[:len(names) - keep]
    n = 0
    for name in drop:
        try:
            os.remove(os.path.join(CORRUPT_DIR, name))
            n += 1
        except OSError:
            pass
    if n:
        log("corrupt/ 超出保留上限 %d，已删除最旧 %d 份（剩余 %d）"
            % (keep, n, len(names) - n))
    return n


def isolate(paths, dry_run=False):
    """把损坏文件移到 corrupt/ 保留证据。返回 (移走的路径列表, 错误列表)。

    先按 /var/log/journal 边界过滤再建目录：全部越界时不产生空目录。
    ``os.replace`` 跨分区会抛 EXDEV，回退到 ``shutil.move``（复制后删源）。
    """
    moved, errors = [], []
    valid = []
    for p in paths or []:
        if _within_journal_root(p):
            valid.append(p)
        else:
            errors.append("拒绝移动（不在 %s 下）: %s" % (JOURNAL_ROOT, p))
    if not valid:
        return moved, errors
    if dry_run:
        log("[dry-run] 将隔离: %s" % ", ".join(valid))
        return moved, errors
    try:
        os.makedirs(CORRUPT_DIR, exist_ok=True)
    except OSError as e:
        return moved, errors + ["创建 %s 失败: %s" % (CORRUPT_DIR, e)]
    for real in valid:
        real = os.path.realpath(real)
        dst = os.path.join(CORRUPT_DIR, os.path.basename(real))
        if os.path.exists(dst):
            dst = "%s.%d" % (dst, int(time.time()))
        try:
            try:
                os.replace(real, dst)
            except OSError:
                shutil.move(real, dst)   # 跨分区（EXDEV）兜底
            moved.append(dst)
            log("已隔离: %s -> %s" % (real, dst))
        except OSError as e:
            errors.append("移动 %s 失败: %s" % (real, e))
    if moved:
        _prune_corrupt()
    return moved, errors


def _parse_export(text):
    """把 ``journalctl -o export`` 输出切成记录列表（dict）。

    记录之间以空行分隔。没有 ``=`` 的行是多行字段的续行，拼回上一个键 ——
    只要不把续行误当成新记录，字段配对就是对的。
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


def probe(tag, dry_run=False, wait=2):
    """写入探针 + 强制落盘 + 按记录回读。返回 (state, detail)，state ∈ ok/failed/unknown。

    ok 要求两个条件在**同一条记录**里成立：
      1. 本次唯一 nonce 出现在该记录的 MESSAGE
      2. 该记录的 ``_UID=0`` —— root 通道（system journal）真的活了
    unknown = 命令超时/不存在（测不出来），**不能当作 failed**。
    """
    nonce = "n%d" % (int(time.time() * 1000) % 10 ** 10)
    detail = {"tag": tag, "nonce": nonce, "found": False, "uid0": False}
    if dry_run:
        log("[dry-run] 探针 tag=%s nonce=%s" % (tag, nonce))
        return "ok", detail

    rc, _o, err = run(["systemd-cat", "-t", tag, "--priority=info",
                       "echo", nonce], timeout=WRITE_TIMEOUT)
    if rc in (124, 127):
        detail["error"] = "write %s: %s" % ("timeout" if rc == 124 else "missing", err)
        log("探针写入测不出来（rc=%d），本周期作废" % rc)
        return "unknown", detail
    if rc != 0:
        detail["error"] = "write rc=%d %s" % (rc, err)
        log("探针写入失败 rc=%d: %s" % (rc, err))
        return "failed", detail

    time.sleep(wait)
    run(["journalctl", "--sync"], timeout=READ_TIMEOUT)

    # -n 200 而非 --since：本机无 RTC，墙钟窗口在 NTP 校正前后会错位
    rc, out, err = run(["journalctl", "-t", tag, "-n", "200",
                        "-o", "export", "--no-pager"], timeout=READ_TIMEOUT)
    if rc in (124, 127) or rc not in (0, 1):
        detail["error"] = "read rc=%d %s" % (rc, err)
        log("探针回读测不出来（rc=%d），本周期作废" % rc)
        return "unknown", detail

    hits = [r for r in _parse_export(out) if nonce in (r.get("MESSAGE") or "")]
    detail["found"] = bool(hits)
    detail["uid0"] = any((r.get("_UID") or r.get("OBJECT_UID")) == "0" for r in hits)
    if not hits:
        log("探针回读未命中 nonce（%d 条记录）" % len(_parse_export(out)))
        return "failed", detail
    log("探针结果: found=True uid0=%s（nonce 所在记录）" % detail["uid0"])
    return ("ok" if detail["uid0"] else "failed"), detail


def active_system_journal_info():
    """返回活跃 system.journal 的 (路径, mtime)；找不到返回 (None, 0)。

    仅用于记录「是否真的新建了文件」，不作为失败条件 —— 旋转期间
    活跃文件名仍应是 ``system.journal``，但不同 systemd 版本有差异。
    """
    try:
        corrupt_real = os.path.realpath(CORRUPT_DIR)
        for entry in os.listdir(JOURNAL_ROOT):
            d = os.path.join(JOURNAL_ROOT, entry)
            if not os.path.isdir(d) or os.path.realpath(d) == corrupt_real:
                continue
            f = os.path.join(d, "system.journal")
            if os.path.isfile(f):
                return f, int(os.path.getmtime(f))
    except OSError:
        pass
    return None, 0


def _write_result(result):
    try:
        os.makedirs(os.path.dirname(RESULT_FILE), exist_ok=True)
        tmp = RESULT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, RESULT_FILE)
    except OSError as e:
        log("写结果文件失败: %s" % e)


def main():
    ap = argparse.ArgumentParser(description="A7Z journald 开机自愈")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不动作")
    ap.add_argument("--skip-verify", action="store_true",
                    help="跳过 verify（只在已知 journal 很大、赶时间时用）")
    args = ap.parse_args()

    started = time.time()
    steps = []
    atexit.register(_restart_if_stopped)
    log("=== journald 自愈开始（dry_run=%s boot_id=%s）==="
        % (args.dry_run, boot_id()[:8]))

    # ── 1. 运行态 verify 找损坏（活跃文件已排除）──────────────
    corrupt, verify_ok, active_skipped = (
        [], False, []) if args.skip_verify else verify_failures()
    steps.append({"step": "verify", "usable": verify_ok,
                  "corrupt": corrupt, "active_skipped": active_skipped})
    if corrupt:
        log("verify 发现 %d 个损坏文件" % len(corrupt))
    elif verify_ok:
        log("verify 无损坏（注意：这不代表能写入，继续探针）")

    # ── 2. 隔离（必须先停 socket+service 并确认 inactive）─────────
    if corrupt:
        if args.dry_run:
            isolate(corrupt, dry_run=True)
        else:
            stopped, sdet = stop_journald()
            steps.append({"step": "stop_journald", "ok": stopped, "detail": sdet})
            if not stopped:
                # 关键安全阀：journald 还活着就绝不移动文件（H3）
                log("journald 未能停止，放弃隔离（避免移走正在写的文件）")
                steps.append({"step": "isolate", "skipped": "journald_still_active"})
            else:
                moved, errors = isolate(corrupt)
                steps.append({"step": "isolate", "moved": moved, "errors": errors})
                ok, sdet = start_journald()
                steps.append({"step": "start_journald", "ok": ok, "detail": sdet})
                if not ok:
                    log("journald 启动失败: %s" % sdet)

    # ── 3. 探针 ────────────────────────────────────────────
    state, detail = probe(PROBE_TAGS[0], dry_run=args.dry_run)
    steps.append({"step": "probe1", "state": state, "detail": detail})

    # ── 4. 只有明确 failed 才动手；unknown 不做动作（H2）──────────
    if state == "failed" and not args.dry_run:
        log("探针 failed，尝试 rotate + restart journald")
        rc, _o, err = run(["journalctl", "--rotate"], timeout=60)
        steps.append({"step": "rotate", "rc": rc, "err": err})
        rc, _o, err = run(["systemctl", "restart", "systemd-journald"], timeout=25)
        steps.append({"step": "restart_journald", "rc": rc, "err": err})
        time.sleep(2)
        state, detail = probe(PROBE_TAGS[1], dry_run=False)
        steps.append({"step": "probe2", "state": state, "detail": detail})

    jpath, jmtime = active_system_journal_info()
    result = {
        "ts": int(time.time()),
        "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
        "boot_id": boot_id(),
        "state": state,
        "ok": state == "ok",
        "dry_run": args.dry_run,
        "elapsed_s": round(time.time() - started, 1),
        "system_journal": jpath,
        "system_journal_mtime": jmtime,
        "steps": steps,
    }

    if not args.dry_run:
        _write_result(result)

    log("=== journald 自愈结束 state=%s elapsed=%.1fs ==="
        % (state, result["elapsed_s"]))
    # unknown 也返回 0：测不出来不等于坏，不该给开机制造红色单元
    return 0 if state in ("ok", "unknown") else 1


if __name__ == "__main__":
    sys.exit(main())

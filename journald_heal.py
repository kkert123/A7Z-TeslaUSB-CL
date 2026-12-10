#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A7Z journald 开机自愈（v0.3.1.96 / 方案 J2）

背景（2026-12-04 实证）
----------------------
06:49:18 硬件看门狗整机复位打断了 journal 写入，``system@...journal~`` 在 90%
位置留下 ``Bad message``。下次启动 rotate 后新建 ``system.journal`` 失败 →
``system_journal`` 句柄变 NULL → **只丢 ``_UID=0`` 的日志**（root / 服务 / 内核），
``_UID=1000`` 的 user journal 一直正常。

表现为「日志有内容」但关键取证全无，而 ``systemd-journald`` 的
``Result=success`` / ``NRestarts=0``，**永远不会自己恢复**。

本脚本把「下次损坏后自动恢复」变成开机动作。

判据设计（关键，别再踩）
------------------------
``journalctl --verify`` 全部 PASS **不等于能写入**。12-04 那种「句柄 NULL」场景下
没有任何文件处于损坏状态，verify 会全绿。所以：
  · verify 只负责**找出要隔离的文件**
  · 最终结论必须由**写入探针 + 回读**给出：
    ``systemd-cat`` 写唯一 nonce → ``journalctl --sync`` → ``journalctl -t`` 回读，
    且回读内容里必须同时命中 ``_UID=0``（root 通道恢复才算真的好）。

流程
----
  1. verify → 收集 FAIL 文件
  2. 有损坏：停 journald → 移到 /var/log/journal/corrupt/（留证，绝不 rm）→ 起 journald
  3. 探针验证（write + sync + readback + _UID=0）
  4. 探针失败：``--rotate`` → restart journald → 再探针
  5. 结果落 ``data/journald_heal_result.json``（持久分区，不依赖 journal）

退出码：0 = 可写入（含「本来就好」）；1 = 仍不可写入。
"""

import argparse
import json
import os
import subprocess
import sys
import time

JOURNAL_ROOT = "/var/log/journal"
CORRUPT_DIR = "/var/log/journal/corrupt"
RESULT_FILE = "/opt/radxa_data/teslausb/data/journald_heal_result.json"
PROBE_TAG = "a7z-jheal"
VERIFY_TIMEOUT = 90          # 600MB 归档实测几十秒，留足余量
# 探针 tag 前缀，便于事后 grep；两次探针用不同 tag 以免旧 nonce 命中
PROBE_TAGS = ("a7z-jheal", "a7z-jheal2")


def log(msg):
    """标准输出（systemd 单元会 append 到 /var/log/teslausb-journald-heal.log）。"""
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def run(args, timeout=30):
    """执行命令，返回 (rc, stdout, stderr)；任何异常都折算成 rc=127，绝不抛。"""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", "timeout(%ss)" % timeout
    except FileNotFoundError:
        return 127, "", "not found: %s" % args[0]
    except Exception as e:
        return 127, "", "%s: %s" % (type(e).__name__, e)


def verify_failures():
    """返回 ``(损坏文件列表, verify是否可用)``。

    ``--verify`` 逐文件输出 PASS/FAIL（文件数只有几十行，不必加 ``--quiet``：
    不同 systemd 版本对 quiet 的抑制范围不一致，宁可直接按前缀过滤，也别冒险
    把 FAIL 行一起吞掉）。rc=1 表示存在问题。解析失败一律返回空列表 +
    可用性 False，由后续探针兜底判定 —— verify 只是「找文件」，不是结论。
    """
    rc, out, err = run(["journalctl", "--verify"], timeout=VERIFY_TIMEOUT)
    text = (out or "") + "\n" + (err or "")
    found = []
    for line in text.splitlines():
        line = line.strip()
        # 形如：FAIL: /var/log/journal/<id>/system@xxx.journal~ (Bad message)
        if not line.startswith("FAIL:"):
            continue
        rest = line[len("FAIL:"):].strip()
        path = rest.split(" (")[0].strip()
        if path.startswith("/") and path not in found:
            found.append(path)
    usable = rc in (0, 1)
    if not usable:
        log("verify 不可用（rc=%s），跳过隔离，直接探针判定" % rc)
    return found, usable


def _within_journal_root(path):
    """只允许动 /var/log/journal 下的真实文件，防解析出错导致误移动。"""
    try:
        real = os.path.realpath(path)
        root = os.path.realpath(JOURNAL_ROOT)
    except OSError:
        return False
    return real.startswith(root + os.sep) and os.path.isfile(real)


def isolate(paths, dry_run=False):
    """把损坏文件移到 corrupt/ 保留证据。返回 (移走的路径列表, 错误列表)。

    先按 /var/log/journal 边界过滤再建目录：全部越界时不产生空目录。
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
            os.replace(real, dst)
            moved.append(dst)
            log("已隔离: %s -> %s" % (real, dst))
        except OSError as e:
            errors.append("移动 %s 失败: %s" % (real, e))
    return moved, errors


def probe(tag, dry_run=False, wait=2):
    """写入探针 + 强制落盘 + 回读。返回 (ok, detail_dict)。

    ok 要求两个条件同时成立（缺一不算恢复）：
      1. 本次写入的唯一 nonce 能回读 —— client→journald→entries 链路通
      2. 回读记录里出现 ``_UID=0`` —— root 通道（system journal）真的活了
    加 ``--sync`` 的原因：``journalctl`` 读的是 journald **内存视图**，
    不 sync 时「能读到」只证明内存链路通，不证明能落盘（假阳性陷阱）。
    """
    nonce = "n%d" % (int(time.time() * 1000) % 10 ** 10)
    detail = {"tag": tag, "nonce": nonce, "found": False, "uid0": False}
    if dry_run:
        log("[dry-run] 探针 tag=%s nonce=%s" % (tag, nonce))
        return True, detail

    rc, _o, err = run(["systemd-cat", "-t", tag, "--priority=info",
                       "echo", nonce], timeout=8)
    if rc != 0:
        detail["write_error"] = err
        log("探针写入失败: %s" % err)
        return False, detail

    time.sleep(wait)
    run(["journalctl", "--sync"], timeout=20)

    rc, out, err = run(["journalctl", "-t", tag, "--since=-3min",
                        "-o", "export", "--no-pager"], timeout=20)
    if rc not in (0, 1):
        detail["read_error"] = err
    detail["found"] = nonce in (out or "")
    detail["uid0"] = "\n_UID=0\n" in ("\n" + (out or ""))

    ok = detail["found"] and detail["uid0"]
    log("探针结果: found=%s uid0=%s" % (detail["found"], detail["uid0"]))
    return ok, detail


def active_system_journal_info():
    """返回活跃 system.journal 的 (路径, mtime)；找不到返回 (None, 0)。

    仅用于记录「是否真的新建了文件」，不作为失败条件 —— 旋转期间
    活跃文件名仍应是 ``system.journal``，但不同 systemd 版本有差异。
    """
    try:
        for entry in os.listdir(JOURNAL_ROOT):
            d = os.path.join(JOURNAL_ROOT, entry)
            if not os.path.isdir(d):
                continue
            f = os.path.join(d, "system.journal")
            if os.path.isfile(f):
                return f, int(os.path.getmtime(f))
    except OSError:
        pass
    return None, 0


def main():
    ap = argparse.ArgumentParser(description="A7Z journald 开机自愈")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不动作")
    ap.add_argument("--skip-verify", action="store_true",
                    help="跳过 verify（只在已知 journal 很大、赶时间时用）")
    args = ap.parse_args()

    started = time.time()
    steps = []
    log("=== journald 自愈开始（dry_run=%s）===" % args.dry_run)

    # ── 1. verify 找损坏 ──────────────────────────────────────
    corrupt, verify_ok = ([], False) if args.skip_verify else verify_failures()
    steps.append({"step": "verify", "usable": verify_ok, "corrupt": corrupt})
    if corrupt:
        log("verify 发现 %d 个损坏文件" % len(corrupt))
    elif verify_ok:
        log("verify 无损坏（注意：这不代表能写入，继续探针）")

    # ── 2. 隔离（必须先停 journald，否则它仍持有这些 fd）─────────
    if corrupt:
        if args.dry_run:
            isolate(corrupt, dry_run=True)
        else:
            rc, _o, _e = run(["systemctl", "stop", "systemd-journald"],
                             timeout=20)
            steps.append({"step": "stop_journald", "rc": rc})
            moved, errors = isolate(corrupt)
            steps.append({"step": "isolate", "moved": moved, "errors": errors})
            rc, _o, err = run(["systemctl", "start", "systemd-journald"],
                              timeout=20)
            steps.append({"step": "start_journald", "rc": rc, "err": err})
            if rc != 0:
                log("journald 启动失败: %s" % err)

    # ── 3. 探针 ────────────────────────────────────────────
    ok, detail = probe(PROBE_TAGS[0], dry_run=args.dry_run)
    steps.append({"step": "probe1", "ok": ok, "detail": detail})

    # ── 4. 探针失败 → rotate + restart 再试一次 ────────────────
    if not ok and not args.dry_run:
        log("探针失败，尝试 rotate + restart journald")
        rc, _o, err = run(["journalctl", "--rotate"], timeout=40)
        steps.append({"step": "rotate", "rc": rc, "err": err})
        rc, _o, err = run(["systemctl", "restart", "systemd-journald"],
                          timeout=25)
        steps.append({"step": "restart_journald", "rc": rc, "err": err})
        time.sleep(2)
        ok, detail = probe(PROBE_TAGS[1], dry_run=False)
        steps.append({"step": "probe2", "ok": ok, "detail": detail})

    jpath, jmtime = active_system_journal_info()
    result = {
        "ts": int(time.time()),
        "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": ok,
        "dry_run": args.dry_run,
        "elapsed_s": round(time.time() - started, 1),
        "system_journal": jpath,
        "system_journal_mtime": jmtime,
        "steps": steps,
    }

    if not args.dry_run:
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

    log("=== journald 自愈结束 ok=%s elapsed=%.1fs ==="
        % (ok, result["elapsed_s"]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

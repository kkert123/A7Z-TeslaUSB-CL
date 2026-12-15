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
import re
import shutil
import subprocess
import sys
import time

# v0.3.1.98（M160）：journalctl 的 --verify 输出**带 ANSI 颜色转义码**：
#   \x1b[0;1;38;5;185mFAIL: /var/log/journal/…/system@….journal~ (Bad message)\x1b[0m
# 之前用 line.strip().startswith("FAIL:") 判断 → 行首是 \x1b[…，**一条都匹配不上**，
# 于是 verify 明明报了 8 个损坏文件，本函数却返回 found=0 / usable=True，
# 静默判定「无损坏」（2026-12-11 真机实证的假阴性）。
# 双保险：① 这里用正则剥掉转义序列；② run() 注入 SYSTEMD_COLORS=0 从源头关闭着色。
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text):
    """去掉 ANSI 颜色/控制序列，返回纯文本（None 安全）。"""
    if not text:
        return ""
    return ANSI_ESCAPE_RE.sub("", text)

JOURNAL_ROOT = "/var/log/journal"
# L2（v0.3.1.97）：损坏文件移出 journal root —— 放进 root 内会被 --verify 反复扫到、
# 且不受 journald 配额约束，长时间运行会无限增长。放到持久数据分区并限保留份数。
CORRUPT_DIR = "/var/lib/teslausb/journald-corrupt"
CORRUPT_KEEP = 20            # 最多保留的损坏文件份数（超出按 mtime 删最旧）
RESULT_FILE = "/opt/radxa_data/teslausb/data/journald_heal_result.json"
# v0.3.1.98（J5）：清理结果单独成文件 —— 绝不能覆盖 RESULT_FILE，
# 那里面的 boot_id 是开机自愈的幂等判据，被覆盖会导致下次开机重复跑自愈。
PRUNE_RESULT_FILE = "/opt/radxa_data/teslausb/data/journald_prune_result.json"
# 单次清理最多释放多少：457MB 一次清空虽然"干净"，但无 RTC 设备上一次时钟误判
# 就会不可逆地删光全部历史 .journal~。分批（每天 200MB）是可恢复的前提。
PRUNE_DELETE_BUDGET = 200 * 1048576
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
    """执行命令，返回 (rc, stdout, stderr)；任何异常都折算成 rc=127/124，绝不抛。

    v0.3.1.98（M160）：统一注入 ``SYSTEMD_COLORS=0`` —— systemd 工具在 stdout/stderr
    不是 tty 时**仍可能**给 FAIL 行上色（实测 systemd 247 的 ``journalctl --verify``
    就是如此），一旦上色，所有按行首前缀做的解析全部静默失效。关掉着色是源头修复。
    """
    env = dict(os.environ)
    env["SYSTEMD_COLORS"] = "0"
    env["SYSTEMD_PAGER"] = "cat"
    env["LC_ALL"] = "C"
    try:
        # text=True 会按**父进程** locale 解码，子进程的 LC_ALL=C 只管它自己的输出编码。
        # 若输出里出现非 ASCII（例如本地化的错误文案），父进程解码会抛 UnicodeDecodeError，
        # 被下面的 except 折成 rc=127 → verify 判不可用 → prune 整轮放弃（越需要越用不了）。
        # 显式 utf-8 + errors="replace" 保证「解码永远不失败」。
        r = subprocess.run(args, capture_output=True, timeout=timeout, env=env,
                           encoding="utf-8", errors="replace")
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
    raw_fail_lines = 0
    for line in text.splitlines():
        # v0.3.1.98（M160）：先剥 ANSI 再判前缀 —— 否则行首是 \x1b[…] 全部漏检
        line = strip_ansi(line).strip()
        # 形如：FAIL: /var/log/journal/<id>/system@xxx.journal~ (Bad message)
        if not line.startswith("FAIL:"):
            continue
        raw_fail_lines += 1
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
    elif rc == 1 and not found and not active:
        # ── 自洽校验（v0.3.1.98 / M160）───────────────────────────────
        # rc=1 意为「verify 检出了问题」，却一个 FAIL 都解析不出来 —— 两者矛盾。
        # 唯一解释是输出没被正确解析（颜色码 / 本地化 / 新版本换了前缀）。
        # **绝不能当成「无损坏」**：2026-12-11 就是在这里静默放过了 8 个真实
        # 损坏文件（129MB），自愈报 state=ok 而实际坏文件全在场。
        log("verify rc=1 但未解析出任何 FAIL（输出格式异常）→ 判不可用，交由探针判定")
        for s in [strip_ansi(l).strip() for l in text.splitlines() if l.strip()][:5]:
            log("  输出样本: %s" % s[:160])
        usable = False
    if raw_fail_lines and not found:
        log("原始 FAIL 行 %d 条，全部因「活跃文件」或路径非法被排除" % raw_fail_lines)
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


def _snapshot_open_inodes():
    """返回「当前被任意进程打开的 inode → 持有进程 comm 集合」映射。

    为什么需要（审查发现）：``.journal~`` 平时是 rotate 的**已完成**中间态，删掉无害；
    但 rotate 卡住时 journald 仍持有它的 fd —— 此时 ``unlink`` 不释放 inode，
    而它后续的 rename 会得到 ENOENT，**那一次 rotate 永久失败**
    （正是 ``system_journal`` 变 NULL 的老故障路径）。

    v0.3.1.102（M171）：此前只返回 inode 集合，任何持有者都跳过 → Web 常驻的
    ``journalctl -f`` 读者把 20 个 ``.journal~`` 全部钉住（扫 21 跳 21 删 0）。
    现在记录持有者 comm：**只有 systemd-journald 持有的才跳过**；只有读者
    （journalctl 等）持有的允许 unlink（名字立刻消失，空间在读者退出/重启后释放，
    调用方在报告里单列 deferred_bytes）。

    一次性快照而非逐文件扫 /proc：24 个候选文件 × 上千 fd，逐次扫是十几万次 stat。
    非 Linux / 无权限时返回空映射（不阻塞正常清理）。
    """
    held = {}
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return held
    for pid in pids:
        try:
            with open("/proc/%s/comm" % pid, "r", encoding="utf-8",
                      errors="replace") as f:
                comm = f.read().strip() or "?"
        except OSError:
            comm = "?"
        fd_dir = "/proc/%s/fd" % pid
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                st = os.stat(os.path.join(fd_dir, fd))
            except OSError:
                continue
            held.setdefault((st.st_dev, st.st_ino), set()).add(comm)
    return held


# 持有 .journal~ 且使 unlink 有旋转风险的进程名（只有 journald 自己要 rename 它）
_JOURNALD_HOLDER_COMMS = ("systemd-journald", "systemd-journal")


def prune_tilde(keep_days=3, dry_run=False, recent_guard_s=600):
    """清理 journald rotate 中断留下的 ``.journal~`` 残留（v0.3.1.98 / J5）。

    ``.journal~`` 是 rotate 的**中间态**：正常流程是「``system.journal`` 改名为
    ``system@xxx.journal~`` → 新建 ``system.journal`` → 把 ``~`` 改成最终归档名」，
    全程毫秒级。一旦旋转被打断（硬复位、journald 被杀），``~`` 就永久留在原地。

    2026-12-11 实测：24 个 ``~`` 共 457MB，占 journal 目录的 **78%**，
    其中 8 个（129MB）在 92% 处 ``Bad message`` —— 而自愈当时因 ANSI 解析缺陷
    把这 8 个全放过了（M160）。

    规则（方案 B）：
      1. verify 判 FAIL 的 → 移到 ``corrupt/`` 留证，**绝不 rm**
      2. mtime 在 ``recent_guard_s`` 内的 → 跳过（可能正在被 rotate）
      3. 其余年龄 > ``keep_days`` 的 → 删除（能读，但属历史归档）

    返回 dict 供调用方打印/落盘。
    """
    report = {"scan": 0, "fail_isolated": [], "deleted": [], "kept_recent": [],
              "kept_young": [], "errors": [], "freed_bytes": 0,
              "aborted": "", "skipped_held": [], "skipped_budget": [],
              "deleted_reader_held": [], "deferred_bytes": 0}

    # 下限保护（审查发现）：keep_days=0 会把所有 10 分钟以上的 ~ 全删掉，
    # 一次误输入就是一次不可逆的历史日志丢失。最少保留 1 天。
    keep_days = max(1, int(keep_days))

    corrupt, usable, _active = verify_failures()
    # 安全阀（审查发现）：verify 不可用时**不知道哪些是坏的**，此时若照删不误，
    # 等于「在失去判断力的情况下动手」。整轮放弃，只报错，等人来看。
    if not usable:
        report["aborted"] = "verify 不可用，拒绝执行清理（避免误删/误隔离）"
        report["errors"].append(report["aborted"])
        return report
    corrupt_set = set(os.path.realpath(p) for p in corrupt)

    candidates = []
    try:
        for entry in os.listdir(JOURNAL_ROOT):
            d = os.path.join(JOURNAL_ROOT, entry)
            if not os.path.isdir(d):
                continue
            if os.path.realpath(d) == os.path.realpath(CORRUPT_DIR):
                continue
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for name in names:
                if not name.endswith(".journal~"):
                    continue
                p = os.path.join(d, name)
                try:
                    candidates.append((p, os.path.getmtime(p), os.path.getsize(p)))
                except OSError as e:
                    report["errors"].append("%s: %s" % (p, e))
    except OSError as e:
        report["errors"].append("列目录失败: %s" % e)
        return report

    report["scan"] = len(candidates)

    now = time.time()

    # ── 时钟合理性（审查发现，高危）──────────────────────────────
    # 本机**没有 RTC**：开机早期墙钟可能落在 1970 或"未来"（fake-hwclock 的旧值），
    # NTP 校正是**整体跳变**。若墙钟在"未来"，now - mtime 会虚高几万天 →
    # 一次就把全部历史 .journal~ 判成"超期"删光，不可逆。
    # 判据：任何文件年龄超过 365 天 = 时钟不可信 = 整轮放弃（真实设备不会跑那么久）。
    MAX_REASONABLE_AGE = 365 * 86400
    weird = [(p, now - m) for p, m, _s in candidates if (now - m) > MAX_REASONABLE_AGE]
    if weird:
        report["aborted"] = (
            "时钟异常：%d 个文件 mtime 距今超过 365 天（无 RTC 设备墙钟漂移？）"
            "→ 拒绝执行，避免误删全部历史" % len(weird))
        report["errors"].append(report["aborted"])
        return report

    # ── 1. 损坏的先隔离（复用 isolate 的统一安全逻辑：只动 JOURNAL_ROOT 内的文件）
    # 审查补丁：损坏的若是**近期产生**的，同样不动 —— 它可能正处在 rotate 中途，
    # journald 还持有该 inode 的 fd，移走会让这次 rotate 永远完不成（反而制造新的残留）。
    bad = []
    for p, mtime, _size in candidates:
        if os.path.realpath(p) not in corrupt_set:
            continue
        if now - mtime < recent_guard_s:
            report["kept_recent"].append(p)
            continue
        bad.append(p)
    if bad:
        moved, errs = isolate(bad, dry_run=dry_run)
        report["fail_isolated"] = bad if dry_run else moved
        report["errors"].extend(errs)

    # ── 2. 其余按年龄处置
    # 审查补丁：① 删前查「是否有进程正持有这个 inode」（journald rotate 卡住时会），
    # 持有中的 unlink 不释放 inode，且会让它后续 rename 得到 ENOENT → rotate 永久失败；
    # ② 单次释放设上限，防止一次误判把 457MB 全清掉（分批清理是可恢复的前提）。
    held_inodes = _snapshot_open_inodes()
    freed = 0
    for p, mtime, size in candidates:
        if os.path.realpath(p) in corrupt_set:
            continue
        age = now - mtime
        if age < recent_guard_s:
            report["kept_recent"].append(p)
            continue
        if age < keep_days * 86400:
            report["kept_young"].append(p)
            continue
        reader_held = False
        try:
            st = os.stat(p)
            holders = held_inodes.get((st.st_dev, st.st_ino), set())
            if any(c in _JOURNALD_HOLDER_COMMS or c == "?" for c in holders):
                report["skipped_held"].append(p)
                log("跳过（systemd-journald/未知持有者仍持有）: %s" % p)
                continue
            reader_held = bool(holders)
        except OSError as e:
            report["errors"].append("%s: %s" % (p, e))
            continue
        if freed + size > PRUNE_DELETE_BUDGET:
            report["skipped_budget"].append(p)
            log("跳过（单次清理预算 %.0fMB 已用尽，下次再清）: %s"
                % (PRUNE_DELETE_BUDGET / 1048576.0, p))
            continue
        if dry_run:
            log("[dry-run] 将删除超期残留: %s (%.1fMB, %d 天前)%s"
                % (p, size / 1048576.0, age // 86400,
                   "（读者持有，空间待其退出释放）" if reader_held else ""))
            report["deleted"].append(p)
            report["freed_bytes"] += size
            freed += size
            if reader_held:
                report["deleted_reader_held"].append(p)
                report["deferred_bytes"] += size
            continue
        try:
            os.unlink(p)
            report["deleted"].append(p)
            report["freed_bytes"] += size
            freed += size
            if reader_held:
                # 只读读者持有 inode 时 unlink 安全：目录项立刻消失，磁盘空间
                # 要等持有者退出（如 Web 重启）才真正释放。如实单列，不谎报已回收。
                report["deleted_reader_held"].append(p)
                report["deferred_bytes"] += size
                log("已删除超期残留（读者持有，空间待其退出释放）: %s (%.1fMB, %d 天前)"
                    % (p, size / 1048576.0, age // 86400))
            else:
                log("已删除超期残留: %s (%.1fMB, %d 天前)"
                    % (p, size / 1048576.0, age // 86400))
        except OSError as e:
            report["errors"].append("%s: %s" % (p, e))
    return report


def _parse_export(text):
    """把 ``journalctl -o export`` 输出切成记录列表（dict）。

    记录之间以空行分隔。没有 ``=`` 的行是多行字段的续行，拼回上一个键 ——
    只要不把续行误当成新记录，字段配对就是对的。
    """
    records, cur, last_key = [], {}, None
    # v0.3.1.98（M160）：export 一般不带颜色，但一旦带了，字段值会变成
    # "0\x1b[0m" 而使 _UID=0 的等值比较失败 → 假 failed。入口统一剥一层，代价为零。
    for line in strip_ansi(text or "").splitlines():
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


def _run_prune(args):
    """``--prune-tilde`` 入口。结果写独立文件，不覆盖自愈结果 json。"""
    # 与 prune_tilde 内部的 clamp 保持一致：日志与落盘记录不得谎报实际执行值
    # （审查发现：原实现日志写 "keep_days=0" 而实际按 1 天执行，不可逆操作与审计记录不符）
    days = max(1, int(args.prune_tilde))
    log("=== .journal~ 清理开始（keep_days=%d dry_run=%s）===" % (days, args.dry_run))
    rep = prune_tilde(keep_days=days, dry_run=args.dry_run)
    if rep.get("aborted"):
        log("已中止：%s" % rep["aborted"])
    log("扫描 .journal~  : %d 个" % rep["scan"])
    log("隔离损坏        : %d 个" % len(rep["fail_isolated"]))
    for p in rep["fail_isolated"][:12]:
        log("  隔离: %s" % p)
    log("删除超期        : %d 个，计入 %.1fMB（其中 %.1fMB 待读者退出释放）"
        % (len(rep["deleted"]), rep["freed_bytes"] / 1048576.0,
           rep.get("deferred_bytes", 0) / 1048576.0))
    for p in rep["deleted"][:12]:
        log("  删除: %s" % p)
    log("保留(10 分钟内) : %d 个（可能正在 rotate）" % len(rep["kept_recent"]))
    log("保留(未超期)    : %d 个" % len(rep["kept_young"]))
    if rep["skipped_held"]:
        log("跳过(journald 持有): %d 个" % len(rep["skipped_held"]))
    if rep.get("deleted_reader_held"):
        log("其中读者持有    : %d 个，%.1fMB 待读者退出释放"
            % (len(rep["deleted_reader_held"]), rep["deferred_bytes"] / 1048576.0))
    if rep["skipped_budget"]:
        log("跳过(预算用尽)  : %d 个（下次运行继续）" % len(rep["skipped_budget"]))
    for e in rep["errors"][:10]:
        log("  错误: %s" % e)

    # 中止也要落盘：否则监控看不到「因 verify 不可用 / 时钟异常而放弃」，
    # 表现为"清理好像跑了但什么都没发生"（审查发现）
    if not args.dry_run:
        try:
            os.makedirs(os.path.dirname(PRUNE_RESULT_FILE), exist_ok=True)
            tmp = PRUNE_RESULT_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({
                    "ts": int(time.time()),
                    "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "keep_days": days,
                    "aborted": rep.get("aborted", ""),
                    "scan": rep["scan"],
                    "fail_isolated": rep["fail_isolated"],
                    "deleted_count": len(rep["deleted"]),
                    "freed_mb": round(rep["freed_bytes"] / 1048576.0, 1),
                    "kept_recent": len(rep["kept_recent"]),
                    "kept_young": len(rep["kept_young"]),
                    "skipped_held": len(rep["skipped_held"]),
                    "skipped_budget": len(rep["skipped_budget"]),
                    "deleted_reader_held": len(rep.get("deleted_reader_held", [])),
                    "deferred_bytes": rep.get("deferred_bytes", 0),
                    "deferred_mb": round(rep.get("deferred_bytes", 0) / 1048576.0, 1),
                    "errors": rep["errors"],
                }, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, PRUNE_RESULT_FILE)
        except OSError as e:
            log("写清理结果失败: %s" % e)
    log("=== .journal~ 清理结束 ===")
    if rep.get("aborted") or rep["errors"]:
        return 1
    return 0


def main():
    ap = argparse.ArgumentParser(description="A7Z journald 开机自愈")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不动作")
    ap.add_argument("--skip-verify", action="store_true",
                    help="跳过 verify（只在已知 journal 很大、赶时间时用）")
    ap.add_argument("--prune-tilde", nargs="?", const=3, type=int, metavar="DAYS",
                    help="清理 rotate 中断残留的 .journal~（默认保留最近 3 天）；"
                         "损坏的移入 corrupt/ 留证，超期的删除。可与 --dry-run 组合先看清单")
    args = ap.parse_args()

    if args.prune_tilde is not None:
        return _run_prune(args)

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

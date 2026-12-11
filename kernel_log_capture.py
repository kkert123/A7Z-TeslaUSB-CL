#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A7Z TeslaUSB 持久化内核日志捕获器
=================================

目的
----
在 Radxa Cubie A7Z（Debian 11）上，把内核日志**持久化**写到 SD 卡的
``/opt/radxa_data/teslausb/data/kernel_live.log``，并做 5MB 单文件轮转
（保留 ``kernel_live.log`` 与 ``kernel_live.log.1`` 两份）。

为什么直接用 /dev/kmsg，而不用 journalctl
-----------------------------------------
2026-09-23 的触碰测试期间，事后无法从 journald 复原内核日志——查证发现是
journald 对**那一次启动的 kernel transport 丢了**（该 boot 只有 user journal、
没有 system journal）。journald 在某些启动/缓冲条件下会丢内核 ring buffer 的早期
记录，事后 ``journalctl -k`` 查不到。

``/dev/kmsg`` 是内核直接暴露的字符设备，读取它**绕开 journald**，逐条拿到内核
原本写进 ring buffer 的记录（即便 journald 没接住）。本脚本以 O_RDONLY|O_NONBLOCK
打开并 select 轮询，把内核消息原样落盘，保证任何一次启动的内核证据都能事后查证。

轮转策略
--------
- 写前检查当前 ``kernel_live.log`` 大小，``>= 5MB`` 时把旧文件 ``os.replace`` 成
  ``kernel_live.log.1``（覆盖上一轮的 .1），始终只保留最新两份。
- 内核消息量通常很小，5MB/2 份对 SD 卡写入压力可忽略。

健壮性（常驻服务关键点）
------------------------
- 每条写入后 ``flush()``，避免断电丢缓冲。
- 处理 EAGAIN/EINTR（继续轮询）、EPIPE/ENODATA（kmsg 被清空→重开 fd 继续）。
- 主循环外层 try/except 兜住任何异常，绝不退出（配合 systemd Restart=always 双保险）。

停用方法
--------
``systemctl disable --now teslausb-kernel-log.service`` 即可；本脚本不写自启逻辑，
完全由 systemd 单元管理。也可以 ``systemctl mask`` 彻底禁用。

用法
----
    python3 kernel_log_capture.py            # 正常落盘到 data/kernel_live.log
    python3 kernel_log_capture.py --dry-run   # 只打印到 stdout，不落盘（本地冒烟用）
"""

import argparse
import logging
import os
import select
import sys
import time

# ── 配置常量 ──────────────────────────────────────────────
KMSG = "/dev/kmsg"
DATA_DIR = "/opt/radxa_data/teslausb/data"
LOG_FILE = DATA_DIR + "/kernel_live.log"
MAX_BYTES = 5 * 1024 * 1024      # 单文件上限 5MB
KEEP_FILES = 2                   # 保留 kernel_live.log + .1

# 每次 read 最多取 8KB；/dev/kmsg 一条记录即一次 read 返回。
READ_CHUNK = 8192
POLL_TIMEOUT = 1.0               # select 轮询超时（秒）
# v0.3.1.98（M160）：轮转检查周期。不能每条都 stat（内核日志高峰时每秒几十条），
# 也不能只在开机检查一次 —— 那正是 43.8MB 从不轮转的原因。
ROTATE_CHECK_S = 30.0

# ── 日志（仅 INFO 启动信息，运行时不在每行刷 logging 避免刷屏） ──
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("kernel_log_capture")


def ensure_data_dir():
    """确保持久化目录存在。"""
    os.makedirs(DATA_DIR, exist_ok=True)


def parse_record(raw):
    """
    解析一条 /dev/kmsg 原始记录，返回 ``(usec, message_bytes)``。

    kmsg 每条形如::
        <pri>,<seq>,<usec>,<flags>;<message>
        <pri>,<seq>,<usec>,-;<message>     # 有的版本 flags 字段为 '-'

    **``usec`` 是自开机起的单调微秒数，不是 Unix 时间戳。**
    早期实现直接 ``usec // 1_000_000`` 交给 ``localtime()``，于是所有行都被写成
    ``1970-01-01 08:xx:xx``（实测 43.8MB 日志里没有一行真实日期）——
    那不是"时间戳不准"，是整个时间轴错位，事后完全无法和 journal / 事件对时。
    换算统一交给 ``BootClock``，本函数只负责**如实取出**这个数。

    header 解析失败时返回 ``(None, raw)``，**绝不丢行**——原样交给上层写盘。
    """
    # message 部分在第一个 ';' 之后；';' 之前是 <pri>,<seq>,<usec>,<flags>
    semi = raw.find(b";")
    if semi == -1:
        # 没有 ';' 分隔，视为纯消息，原样返回
        return None, raw

    header = raw[:semi]
    message = raw[semi + 1:]

    # header 形如 b"6,12345,1695000000123,-"
    parts = header.split(b",")
    if len(parts) >= 3:
        try:
            return int(parts[2]), message
        except (ValueError, OverflowError):
            return None, raw
    return None, raw


class BootClock:
    """把 /dev/kmsg 的「开机相对微秒」换算成墙钟时间。

    为什么不能直接用 ``usec`` 当 epoch
    ----------------------------------
    kmsg 第 3 字段是**自本次开机起的单调微秒**。旧实现 ``localtime(usec//1e6)``
    得到的是 1970-01-01 08:xx:xx（epoch 附近 + 本地时区），整份日志时间轴全错。

    为什么不用 ``time.time() - usec/1e6``
    ------------------------------------
    那等价于假设「锚点固定」；本机**没有 RTC**，开机后 NTP 校正会让墙钟整体跳变，
    固定锚点会把跳变前所有记录的换算值一起带偏。这里按 ``uptime`` 周期刷新锚点，
    跳变只影响跳变前那一段（最多错一次），且锚点用 ``time.monotonic()`` 判老化，
    不受墙钟跳变影响。
    """

    def __init__(self, refresh_s=60.0):
        self._refresh_s = refresh_s
        self._anchor_wall = None      # 开机时刻（墙钟 epoch）
        self._anchor_mono = None      # 上次刷锚点时的 monotonic

    @staticmethod
    def _uptime_s():
        """读 /proc/uptime，失败返回 None。"""
        try:
            with open("/proc/uptime", "r") as f:
                return float((f.read() or "0").split()[0])
        except (OSError, ValueError, IndexError):
            return None

    def refresh(self, mono_now):
        up = self._uptime_s()
        if up is None:
            return
        self._anchor_wall = time.time() - up
        self._anchor_mono = mono_now

    def wall(self, usec, mono_now):
        """usec（开机相对微秒）→ epoch 秒。锚点不可用时返回 None。"""
        stale = (self._anchor_mono is None
                 or (mono_now - self._anchor_mono) >= self._refresh_s)
        if stale:
            self.refresh(mono_now)
        if self._anchor_wall is None:
            return None
        return self._anchor_wall + (usec / 1_000_000.0)


def maybe_rotate():
    """写前检查并轮转：>= MAX_BYTES 时把 .log 覆盖成 .log.1。

    返回 True 表示**确实发生了轮转** —— 调用方必须据此重开写句柄。
    否则 ``os.replace`` 之后旧 fd 仍指向被改名的 inode，继续写会全部落进
    ``.1``，而 ``kernel_live.log`` 从此不再增长（实测就是 43.8MB 卡着不动）。
    """
    try:
        if os.path.getsize(LOG_FILE) >= MAX_BYTES:
            os.replace(LOG_FILE, LOG_FILE + ".1")
            log.info("轮转：%s -> %s", LOG_FILE, LOG_FILE + ".1")
            return True
        return False
    except FileNotFoundError:
        # 文件还不存在，无需轮转
        return False
    except OSError as e:
        log.warning("轮转检查失败（继续）: %s", e)
        return False


def open_kmsg():
    """以非阻塞只读打开 /dev/kmsg，返回 fd。"""
    return os.open(KMSG, os.O_RDONLY | os.O_NONBLOCK)


def run(dry_run):
    """主循环：从 /dev/kmsg 读并落盘（或 dry-run 打印）。"""
    if not dry_run:
        ensure_data_dir()

    log.info("目标: %s 上限: %d bytes (dry_run=%s)",
             LOG_FILE, MAX_BYTES, dry_run)

    fd = None
    out = None
    clock = BootClock()
    last_rotate_check = 0.0
    try:
        if not dry_run:
            fd = open_kmsg()
            # 二进制模式下 buffering=1（行缓冲）不生效；也不要用 buffering=0 ——
            # RawIOBase.write 允许短写，磁盘满时会**静默截断半行**（旧缓冲写会抛异常）。
            # 用默认缓冲 + 每条 flush：write 保证写全，flush 保证落盘时机。
            out = open(LOG_FILE, "ab")

        while True:
            # 非阻塞模式下，先用 select 等待可读，1s 超时避免空转
            if fd is not None:
                rlist, _, _ = select.select([fd], [], [], POLL_TIMEOUT)
                if not rlist:
                    continue
                try:
                    data = os.read(fd, READ_CHUNK)
                except OSError as e:
                    if e.errno in (11, 4):  # EAGAIN / EINTR
                        continue
                    if e.errno in (32, 61):  # EPIPE / ENODATA：kmsg 被清空
                        log.info("kmsg 重置（EPIPE/ENODATA），重开 fd")
                        try:
                            if fd is not None:
                                os.close(fd)
                        except OSError:
                            pass
                        fd = open_kmsg()
                        continue
                    # 其它 OSError：记日志、稍后重开
                    log.error("读 kmsg 异常: %s，2s 后重开", e)
                    time.sleep(2)
                    try:
                        if fd is not None:
                            os.close(fd)
                    except OSError:
                        pass
                    fd = open_kmsg()
                    continue
            else:
                # dry-run 且无 /dev/kmsg：用 stdin 模拟，便于本地冒烟。
                # 若 stdin 是交互终端（无人喂数据），不阻塞，直接优雅退出。
                if sys.stdin.isatty():
                    log.info("无 %s 且 stdin 为终端，dry-run 无输入源，退出", KMSG)
                    break
                data = sys.stdin.buffer.readline()
                if not data:
                    # Windows 等无 kmsg 环境：管道 EOF，直接优雅退出
                    log.info("无 %s 且 stdin 已结束，退出 dry-run", KMSG)
                    break

            if fd is not None:
                # 真实模式：/dev/kmsg 一次 read 即一条完整记录，整体解析
                records = [data]
            else:
                # dry-run 从 stdin 喂样例：按行切分，每行当作一条记录
                records = [ln for ln in data.split(b"\n") if ln]

            for rec in records:
                # v0.3.1.98（M160）：usec 是开机相对微秒，必须经 BootClock 换算；
                # 换算不出（/proc/uptime 不可读）才用当前墙钟兜底，且不再谎报历史时间。
                mono_now = time.monotonic()
                usec, message = parse_record(rec)
                epoch = clock.wall(usec, mono_now) if usec is not None else None
                if epoch is None:
                    epoch = time.time()
                try:
                    ts = time.strftime("%Y-%m-%d %H:%M:%S",
                                       time.localtime(epoch))
                except (OSError, ValueError, OverflowError):
                    ts = time.strftime("%Y-%m-%d %H:%M:%S")
                # 同时落盘「开机后第几秒」：本机无 RTC，NTP 校正前墙钟可能落在 1970
                # （开机早期的内核回放段尤其如此）。有 uptime 偏移，即便墙钟错了也能
                # 精确定位到「开机后第几秒」，不会因为时间轴失真丢掉取证价值。
                offset = ("[+%.3f]" % (usec / 1_000_000.0)) if usec is not None else "[+?]"
                out_line = (ts.encode("ascii") + b" " + offset.encode("ascii")
                            + b" " + message + b"\n")

                if dry_run:
                    sys.stdout.buffer.write(out_line)
                    sys.stdout.buffer.flush()
                else:
                    # 周期检查轮转（v0.3.1.98）：真的轮转了就必须重开句柄，
                    # 否则旧 fd 继续写进已被改名的 .1，主文件永远不再增长。
                    if mono_now - last_rotate_check >= ROTATE_CHECK_S:
                        last_rotate_check = mono_now
                        if maybe_rotate():
                            try:
                                out.close()
                            except OSError:
                                pass
                            try:
                                out = open(LOG_FILE, "ab")
                                log.info("已重开写句柄: %s", LOG_FILE)
                            except OSError as e:
                                # 就地降级，**不 raise**：抛出去会让 main() 重开 kmsg，
                                # 从头回放整个 ring buffer（重复写最多 8MB），
                                # 磁盘仍满时还形成 2s 一次的无限重试。
                                log.error("重开写句柄失败（下轮重试）: %s", e)
                                out = None
                    if out is None:
                        try:
                            out = open(LOG_FILE, "ab")
                            log.info("写句柄已恢复: %s", LOG_FILE)
                        except OSError:
                            continue      # 本轮丢掉这一条，下轮再试
                    out.write(out_line)
                    out.flush()
    except (KeyboardInterrupt, SystemExit):
        log.info("收到退出信号")
    except Exception as e:  # 兜住任何异常，绝不退出循环
        log.exception("主循环未预期异常（不应发生）: %s", e)
        # 异常后也尝试重启主循环逻辑由外层处理；此处仅记录
        raise
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if out is not None:
            try:
                out.close()
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser(
        description="A7Z 持久化内核日志捕获（直采 /dev/kmsg）"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印到 stdout，不落盘（本地冒烟用）",
    )
    args = parser.parse_args()

    # 无 /dev/kmsg 的环境（如 Windows 开发机）给出清晰错误后优雅退出
    if not args.dry_run and not os.path.exists(KMSG):
        log.error("设备 %s 不存在，本脚本只能在 Linux/A7Z 上落盘运行。"
                  "本地冒烟请加 --dry-run。", KMSG)
        sys.exit(2)

    # 主循环外层：任何未预期异常都重启循环（与 systemd Restart=always 双保险）
    while True:
        try:
            run(args.dry_run)
            break  # run 正常返回（如 dry-run 无输入）才退出
        except Exception:
            log.exception("capture 循环异常退出，2s 后重启")
            time.sleep(2)
            continue


if __name__ == "__main__":
    main()

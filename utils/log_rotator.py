#!/usr/bin/env python3
"""
TeslaUSB A7Z — 日志轮转脚本
============================
由 systemd timer 每日触发，替代 logrotate（A7Z 未安装 logrotate 包）。

规则:
- 每日轮转一次
- 保留最近 7 天
- 超过 10MB 立即轮转
- 轮转后 gzip 压缩（最新一份 delaycompress）
"""

import gzip
import os
import shutil
import sys
from datetime import datetime, timedelta

# ── 配置 ──
LOG_FILES = [
    '/var/log/teslausb-bgpreview.log',
    '/var/log/teslausb-sentry.log',
    '/var/log/teslausb.log',
    '/var/log/teslausb-boot-notify.log',
    '/var/log/teslausb-notify-retry.log',
    '/var/log/wifi-smart-switch.log',
    '/var/log/teslausb-wifi.log',      # v0.3.1.59：web 层 wifi 动作持久日志（D2）
    # v0.3.1.98（M160）：此前漏配 → 每 5 秒一条「健康检查通过」，涨到 139MB / 186 万行。
    # 该文件与 journald 是**双写**的（同一条 INFO 既进 journal 也进文件），不轮转等于
    # 两处同时膨胀。注意：/etc/logrotate.d/teslausb 是历史遗留的死配置（A7Z 未装
    # logrotate 包），真正生效的只有本脚本 + teslausb-logrotate.timer。
    '/var/log/teslausb-watchdog.log',
]
ROTATE_KEEP = 7       # 保留最近 7 份
MAX_SIZE = 10 * 1024 * 1024  # 10MB 强制轮转
# v0.3.1.98（M160）：超大文件不再 copy2 —— 139MB copy 一份要瞬时占双倍空间，
# 在 28G 根分区 + eMMC 上既慢又增加写坏风险。改为流式 gzip（只多出压缩后的大小）。
COMPRESS_OVER = 50 * 1024 * 1024


def needs_rotation(filepath):
    """检查日志是否需要轮转"""
    try:
        return os.path.getsize(filepath) >= MAX_SIZE
    except OSError:
        return False


def _rotate_big(filepath, size):
    """超大日志：流式 gzip 成 ``.1.gz``，再把原文件截断。

    与 copy2 语义的区别只在「不产生一份未压缩副本」：139MB 的文件直接 copy
    要瞬时双倍空间，而 gzip 后通常只剩 3~5%，既保留证据又不撑爆分区。
    """
    dst = f"{filepath}.1.gz"
    tmp = dst + ".tmp"
    try:
        with open(filepath, 'rb') as fin, gzip.open(tmp, 'wb') as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
        # 压缩**成功之后**才动旧归档：否则中途 ENOSPC/IO 错会变成
        # 「上一份归档被删了、新的也没生成」，一次故障丢掉两份日志（审查发现）
        try:
            if os.path.isfile(f"{filepath}.1"):
                os.unlink(f"{filepath}.1")
        except OSError:
            pass
        os.replace(tmp, dst)          # 原子覆盖旧 .1.gz
        with open(filepath, 'wb') as f:
            f.truncate(0)
        new_size = os.path.getsize(dst) if os.path.isfile(dst) else 0
        print(f"  [BIG] {filepath}: {size // 1024 // 1024}MB -> "
              f"{dst} ({new_size // 1024}KB)")
    except OSError as e:
        print(f"  [WARN] {filepath}: 超大文件压缩失败 ({e})", file=sys.stderr)
        try:
            if os.path.isfile(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def rotate_log(filepath):
    """轮转单个日志文件"""
    if not os.path.isfile(filepath):
        return

    cleanup_old(filepath)

    # v0.3.1.98（M160）：超大文件走压缩分支，避免 copy2 撑出双倍占用
    try:
        cur_size = os.path.getsize(filepath)
    except OSError:
        cur_size = 0
    if cur_size >= COMPRESS_OVER:
        _rotate_big(filepath, cur_size)
        return

    # 复制当前日志 → .1，清空原文件（copytruncate 等效）
    rotated = f"{filepath}.1"
    temp_rotated = rotated + ".tmp"

    try:
        shutil.copy2(filepath, temp_rotated)
        os.replace(temp_rotated, rotated)
        # 清空原文件内容
        with open(filepath, 'w') as f:
            f.truncate(0)
    except OSError as e:
        print(f"  [WARN] {filepath}: 轮转失败 ({e})", file=sys.stderr)
        return

    # 压缩 .1 文件（除非还有 .0 在压缩中）
    # delaycompress: .1 是刚轮转出来的，不压缩；.2+ 压缩
    for i in range(2, ROTATE_KEEP + 10):
        src = f"{filepath}.{i}"
        gz = f"{filepath}.{i}.gz"
        if os.path.isfile(src) and not os.path.isfile(gz):
            try:
                with open(src, 'rb') as f_in:
                    with gzip.open(gz + '.tmp', 'wb') as f_out:
                        shutil.copyfileobj(f_in, f_out)
                os.replace(gz + '.tmp', gz)
                os.unlink(src)
            except OSError as e:
                print(f"  [WARN] {filepath}.{i}: 压缩失败 ({e})", file=sys.stderr)


def cleanup_old(filepath):
    """滚动轮转编号 + 删除超过保留数量的旧日志"""
    # .6 → .7, .5 → .6, ... .1 → .2
    # v0.3.1.98（M160）：**同时滚动 .gz**。原实现只滚无后缀的 .{i}，
    # 于是 _rotate_big 产出的 .1.gz 永远不会被滚成 .2.gz / 不会被回收，
    # 目录里会长期并存「.1（未压缩）+ .1.gz」，白占空间。
    for i in range(ROTATE_KEEP, 0, -1):
        for suffix in ('', '.gz'):
            src = f"{filepath}.{i}{suffix}"
            dst = f"{filepath}.{i + 1}{suffix}"
            if os.path.isfile(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass

    # 删除超过保留数量的旧文件
    for i in range(ROTATE_KEEP + 1, ROTATE_KEEP + 20):
        for suffix in ('', '.gz'):
            old = f"{filepath}.{i}{suffix}"
            try:
                if os.path.isfile(old):
                    os.unlink(old)
            except OSError:
                pass


def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 开始日志轮转...")
    rotated = 0

    for logfile in LOG_FILES:
        if needs_rotation(logfile):
            # getsize 与判定之间文件可能被删/重建，取不到就报 -1，不要抛
            try:
                mb = os.path.getsize(logfile) // 1024 // 1024
            except OSError:
                mb = -1
            print(f"  轮转: {logfile} ({mb}MB)")
            rotate_log(logfile)
            rotated += 1

    print(f"  完成: {rotated} 个文件轮转, {len(LOG_FILES)} 个检查")
    return 0


if __name__ == '__main__':
    sys.exit(main())

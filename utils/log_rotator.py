#!/usr/bin/env python3
"""
TeslaUSB A7Z — 日志轮转脚本（v0.3.1.102：按天切分 + 延迟压缩）
================================================================
由 systemd timer 每日触发，替代 logrotate（A7Z 未安装 logrotate 包）。

规则（v0.3.1.102 / M171）:
- 每日触发：活跃日志非空即切出一份按日期命名的归档
  （``x.log`` → ``x.log-YYYYMMDD``；同日多次运行追加 ``-HHMMSS``）
- 延迟压缩：归档日期距今 >= 2 天的文件压缩为 ``.gz``（第 1 天的日志第 3 天压）
- 保留 7 个自然日（含当天）：归档日期距今 >= 7 天的明文/压缩件都删除
- 旧版 ``.1/.2/.1.gz`` 归档按 mtime 迁入新命名（带 ``-legacyN``），不再混用
- 空文件/不存在的文件不切分
- 轮转采用 copy+truncate：先复制到 .tmp、原子 replace 成功后才截断活跃文件

注：所有会被轮转的写者都必须以 O_APPEND 打开日志（Python logging FileHandler、
shell ``>>``、``open(..., "a")``），这样 truncate 后新写入会从 0 开始。
"""
import argparse
import gzip
import os
import re
import shutil
import sys
from datetime import datetime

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
    '/var/log/teslausb-watchdog.log',
    # v0.3.1.102（M171）：其余 /var/log 业务日志统一纳入按天轮转
    '/var/log/teslausb-gadgetd.log',
    '/var/log/teslausb-journald-heal.log',
    '/var/log/teslausb-journald-prune.log',
    '/var/log/teslausb-fsck.log',
    '/var/log/teslausb-net.log',
    '/var/log/shutdown-trace.log',
    # 数据目录内的持久日志（v0.3.1.102：各自内部 .1 轮转逻辑已删除，统一由此管理）
    '/opt/radxa_data/teslausb/data/kernel_live.log',
    '/opt/radxa_data/teslausb/data/auth_audit.log',
]
KEEP_DAYS = 7              # 保留最近 7 个自然日（含当天）
COMPRESS_AFTER_DAYS = 2    # 归档日期距今 >= 2 天开始压缩（第 3 天起）
# 兼容旧调用方保留常量；每日切分已保证单文件 ≤ 单日量（不再用 10MB 阈值判轮转）
MAX_SIZE = 10 * 1024 * 1024


def _now_or(now):
    return now if isinstance(now, datetime) else datetime.now()


def _archive_date(filepath, path):
    """从归档文件名解析日期；无法解析返回 None。

    归档名：``<basename>-YYYYMMDD`` 或 ``<basename>-YYYYMMDD-HHMMSS[-N][.gz]``
    （旧版迁移件为 ``<basename>-YYYYMMDD-legacyN[.gz]``）。
    """
    base = os.path.basename(filepath)
    name = os.path.basename(path)
    if name.endswith('.gz'):
        name = name[:-3]
    if not name.startswith(base + '-'):
        return None
    token = name[len(base) + 1:].split('-', 1)[0]
    if len(token) != 8 or not token.isdigit():
        return None
    try:
        return datetime.strptime(token, '%Y%m%d').date()
    except ValueError:
        return None


def _archive_target(filepath, now):
    """生成不冲突的按天归档路径。"""
    base = "%s-%s" % (filepath, now.strftime('%Y%m%d'))
    if not os.path.exists(base) and not os.path.exists(base + ".gz"):
        return base
    stamp = "%s-%s" % (base, now.strftime('%H%M%S'))
    if not os.path.exists(stamp) and not os.path.exists(stamp + ".gz"):
        return stamp
    n = 1
    while True:
        cand = "%s-%d" % (stamp, n)
        if not os.path.exists(cand) and not os.path.exists(cand + ".gz"):
            return cand
        n += 1


def needs_rotation(filepath):
    """每日轮转判定：文件存在且非空就需要切分（不再看 10MB 阈值）。"""
    try:
        return os.path.getsize(filepath) > 0
    except OSError:
        return False


def _list_archives(filepath):
    """返回与该日志关联的归档文件路径列表（含旧编号件与 .gz）。"""
    d = os.path.dirname(filepath) or '.'
    base = os.path.basename(filepath)
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for name in names:
        if name.startswith(base + '-'):
            out.append(os.path.join(d, name))
    return out


def _migrate_legacy_numbered(filepath, dry_run=False):
    """把旧 ``.1/.2/.1.gz/.2.gz`` 按 mtime 迁成按天命名，避免新旧方案混用。"""
    d = os.path.dirname(filepath) or '.'
    base = os.path.basename(filepath)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    pat = re.compile(r'^' + re.escape(base) + r'\.(\d+)(\.gz)?$')
    moved = []
    for name in sorted(names):
        m = pat.match(name)
        if not m:
            continue
        src = os.path.join(d, name)
        idx, gz = m.group(1), m.group(2) or ''
        try:
            mtime = os.path.getmtime(src)
            day = datetime.fromtimestamp(mtime).strftime('%Y%m%d')
            dst = "%s-%s-legacy%s%s" % (filepath, day, idx, gz)
            n = 1
            while os.path.exists(dst):
                stem = "%s-%s-legacy%s-%d" % (filepath, day, idx, n)
                dst = stem + gz
                n += 1
            if dry_run:
                print("  [dry-run] 迁移旧归档: %s -> %s" % (src, dst))
                moved.append((src, dst))
                continue
            os.replace(src, dst)
            moved.append((src, dst))
        except OSError as e:
            print("  [WARN] 迁移旧归档失败 %s: %s" % (src, e), file=sys.stderr)
    return moved


def _compress_file(path, dry_run=False):
    """流式 gzip 压缩单个归档；成功后才删除原明文。保留原文件权限（如审计 0600）。"""
    dst = path + '.gz'
    tmp = dst + '.tmp'
    try:
        mode = os.stat(path).st_mode & 0o777
        with open(path, 'rb') as fin, gzip.open(tmp, 'wb') as fout:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
        os.unlink(path)
        return True
    except OSError as e:
        print("  [WARN] 压缩失败 %s: %s" % (path, e), file=sys.stderr)
        try:
            if os.path.isfile(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        return False


def _gz_ok(path):
    """流式解压一遍确认 .gz 完整（CRC 在 EOF 校验），用于清理「明文+.gz」双份残留。"""
    try:
        with gzip.open(path, 'rb') as f:
            while f.read(1024 * 1024):
                pass
        return True
    except (OSError, EOFError):
        return False


def cleanup_archives(filepath, now=None, dry_run=False):
    """迁移旧命名 → 清理陈旧 .tmp → 删除超期 → 延迟压缩。返回 stats dict。"""
    now = _now_or(now)
    today = now.date()
    stats = {"migrated": 0, "compressed": 0, "deleted": 0}
    stats["migrated"] = len(_migrate_legacy_numbered(filepath, dry_run=dry_run))

    for p in _list_archives(filepath):
        if p.endswith('.tmp'):
            # 崩溃残留的临时文件：10 分钟以上才清，避免误删并发中的 .tmp
            try:
                if now.timestamp() - os.path.getmtime(p) < 600:
                    continue
            except OSError:
                continue
            if dry_run:
                print("  [dry-run] 清理残留临时文件: %s" % p)
            else:
                try:
                    os.unlink(p)
                except OSError:
                    pass
            stats["deleted"] += 1
            continue
        adate = _archive_date(filepath, p)
        if adate is None:
            continue
        age = (today - adate).days
        if age >= KEEP_DAYS:
            if dry_run:
                print("  [dry-run] 删除超期归档: %s (%d 天)" % (p, age))
            else:
                try:
                    os.unlink(p)
                except OSError as e:
                    print("  [WARN] 删除归档失败 %s: %s" % (p, e), file=sys.stderr)
                    continue
            stats["deleted"] += 1
            continue
        if not p.endswith('.gz') and age >= COMPRESS_AFTER_DAYS:
            gz = p + '.gz'
            if os.path.exists(gz):
                # 上次 replace 成功但 unlink 明文失败 → 验证 gz 完整后补删明文
                if _gz_ok(gz):
                    if not dry_run:
                        try:
                            os.unlink(p)
                        except OSError:
                            pass
                    stats["deleted"] += 1
                continue
            if dry_run:
                print("  [dry-run] 压缩归档: %s" % p)
                stats["compressed"] += 1
                continue
            if _compress_file(p, dry_run=dry_run):
                stats["compressed"] += 1
    return stats


def rotate_log(filepath, now=None, dry_run=False):
    """轮转单个日志：先清理旧归档，再把当前日志切到按天归档。

    返回 stats dict（含 rotated/migrated/compressed/deleted）。
    """
    now = _now_or(now)
    stats = cleanup_archives(filepath, now=now, dry_run=dry_run)
    stats.setdefault("rotated", False)

    if not os.path.isfile(filepath):
        return stats
    try:
        size = os.path.getsize(filepath)
    except OSError:
        return stats
    if size <= 0:
        return stats

    target = _archive_target(filepath, now)
    if dry_run:
        print("  [dry-run] 轮转: %s (%dKB) -> %s"
              % (filepath, size // 1024, target))
        stats["rotated"] = True
        return stats

    tmp = target + '.tmp'
    try:
        shutil.copy2(filepath, tmp)
        # 归档先落盘再截断活跃文件：减少断电时「活跃已清空、归档未落盘」窗口
        with open(tmp, 'r+b') as f:
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        # 归档已落位后才截断活跃文件（copytruncate 语义，复制窗口内追加会丢）
        with open(filepath, 'w') as f:
            f.truncate(0)
        stats["rotated"] = True
    except OSError as e:
        print("  [WARN] 轮转失败 %s: %s" % (filepath, e), file=sys.stderr)
        try:
            if os.path.isfile(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="TeslaUSB A7Z 日志按天轮转")
    ap.add_argument("--dry-run", action="store_true", help="只打印不落盘")
    args = ap.parse_args(argv)
    now = datetime.now()
    print("[%s] 开始日志轮转（按天，dry_run=%s）..."
          % (now.strftime('%Y-%m-%d %H:%M:%S'), args.dry_run))
    totals = {"rotated": 0, "migrated": 0, "compressed": 0, "deleted": 0}
    for logfile in LOG_FILES:
        st = rotate_log(logfile, now=now, dry_run=args.dry_run)
        if st.get("rotated"):
            totals["rotated"] += 1
        for k in ("migrated", "compressed", "deleted"):
            totals[k] += st.get(k, 0)
    print("  完成: 轮转 %d / 迁移 %d / 压缩 %d / 删除 %d（检查 %d 个文件）"
          % (totals["rotated"], totals["migrated"], totals["compressed"],
             totals["deleted"], len(LOG_FILES)))
    return 0


if __name__ == '__main__':
    sys.exit(main())

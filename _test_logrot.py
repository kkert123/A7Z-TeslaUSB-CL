#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""utils/log_rotator.py 的回归测试（v0.3.1.102 / M171：按天切分 + 延迟压缩）

覆盖点：
  1. 每日非空即切分（不再依赖 10MB 阈值）；归档名带日期
  2. 同日重复运行不覆盖（追加 HHMMSS）
  3. 空文件/不存在文件不切分
  4. 第 3 天起压缩（归档日期距今 >= 2 天），此前保持明文
  5. 保留 7 天（含当天），超期明文/压缩件都删
  6. 旧 .1/.2(.gz) 按 mtime 迁入按天命名
  7. dry-run 不落盘
  8. 关键日志文件都已在 LOG_FILES 清单里（含本次并入的 net/shutdown/kernel/auth）
"""
import gzip
import importlib.util
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "log_rotator", os.path.join(HERE, "utils", "log_rotator.py"))
lr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lr)


class TestLogRotator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="logrot_")
        self.log = os.path.join(self.tmp, "app.log")
        self.today = datetime(2026, 12, 15, 0, 1, 0)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, path, data=b"x" * 1024):
        with open(path, "wb") as f:
            f.write(data)

    def test_registered_logs(self):
        for p in (
            '/var/log/teslausb-watchdog.log',
            '/var/log/teslausb-net.log',
            '/var/log/shutdown-trace.log',
            '/opt/radxa_data/teslausb/data/kernel_live.log',
            '/opt/radxa_data/teslausb/data/auth_audit.log',
            '/var/log/teslausb-gadgetd.log',
            '/var/log/teslausb-journald-heal.log',
            '/var/log/teslausb-journald-prune.log',
            '/var/log/teslausb-fsck.log',
        ):
            self.assertIn(p, lr.LOG_FILES, "%s 必须纳入统一轮转" % p)

    def test_daily_rotates_small_file(self):
        """低于旧 10MB 阈值的文件也必须按天切分。"""
        self._write(self.log, b"a" * 2048)
        st = lr.rotate_log(self.log, now=self.today)
        self.assertTrue(st["rotated"])
        arch = self.log + "-20261215"
        self.assertTrue(os.path.isfile(arch), "应生成按天归档")
        self.assertEqual(os.path.getsize(arch), 2048)
        self.assertEqual(os.path.getsize(self.log), 0, "活跃文件必须被清空")
        self.assertEqual(st["compressed"], 0, "当天归档不压缩")

    def test_same_day_no_overwrite(self):
        self._write(self.log, b"first")
        lr.rotate_log(self.log, now=self.today)
        self._write(self.log, b"second")
        lr.rotate_log(self.log, now=self.today + timedelta(minutes=5))
        self.assertEqual(open(self.log + "-20261215", "rb").read(), b"first")
        arch2 = self.log + "-20261215-000600"
        self.assertTrue(os.path.isfile(arch2), "同日第二次必须加时间后缀")
        self.assertEqual(open(arch2, "rb").read(), b"second")

    def test_empty_or_missing_not_rotated(self):
        self._write(self.log, b"")
        st = lr.rotate_log(self.log, now=self.today)
        self.assertFalse(st["rotated"])
        self.assertFalse(os.path.exists(self.log + "-20261215"))
        st2 = lr.rotate_log(os.path.join(self.tmp, "missing.log"), now=self.today)
        self.assertFalse(st2["rotated"])

    def test_delayed_compression(self):
        """今天-1 保持明文；今天-2（第 3 天）压缩。"""
        a1 = self.log + "-20261214"
        a2 = self.log + "-20261213"
        self._write(a1, b"y" * 100)
        self._write(a2, b"z" * 200)
        self._write(self.log, b"")
        st = lr.rotate_log(self.log, now=self.today)
        self.assertEqual(st["compressed"], 1)
        self.assertTrue(os.path.isfile(a1) and not os.path.exists(a1 + ".gz"),
                        "昨天的归档今天仍保持明文（delaycompress）")
        self.assertFalse(os.path.exists(a2), "第 3 天的归档应被压缩后删除明文")
        with gzip.open(a2 + ".gz", "rb") as f:
            self.assertEqual(f.read(), b"z" * 200)

    def test_retention_7_days(self):
        old_plain = self.log + "-20261208"      # 距今 7 天 → 删
        old_gz = self.log + "-20261207.gz"      # 距今 8 天 → 删
        keep_edge = self.log + "-20261209"      # 距今 6 天 → 保留
        self._write(old_plain, b"a")
        self._write(old_gz, b"b")
        self._write(keep_edge, b"c")
        lr.rotate_log(self.log, now=self.today)
        self.assertFalse(os.path.exists(old_plain))
        self.assertFalse(os.path.exists(old_gz))
        # 距今 6 天的归档仍在保留期内，且按延迟压缩规则已压成 .gz
        self.assertTrue(os.path.exists(keep_edge + ".gz"),
                        "保留 7 个自然日（含当天）")
        self.assertFalse(os.path.exists(keep_edge))

    def test_legacy_numbered_migrated(self):
        """旧 .1/.2.gz 按 mtime 迁成按天命名，不丢内容。"""
        l1 = self.log + ".1"
        l2 = self.log + ".2.gz"
        self._write(l1, b"one")
        with gzip.open(l2, "wb") as f:
            f.write(b"two")
        t_y = (self.today - timedelta(days=1)).timestamp()
        for p in (l1, l2):
            os.utime(p, (t_y, t_y))
        st = lr.rotate_log(self.log, now=self.today)
        self.assertEqual(st["migrated"], 2)
        self.assertFalse(os.path.exists(l1))
        self.assertFalse(os.path.exists(l2))
        m1 = [n for n in os.listdir(self.tmp) if "legacy1" in n]
        m2 = [n for n in os.listdir(self.tmp)
              if "legacy2" in n and n.endswith(".gz")]
        self.assertEqual(len(m1), 1)
        self.assertEqual(len(m2), 1)
        self.assertEqual(open(os.path.join(self.tmp, m1[0]), "rb").read(), b"one")

    def test_dry_run_touches_nothing(self):
        self._write(self.log, b"data")
        old = self.log + "-20261208"
        self._write(old, b"old")
        lr.rotate_log(self.log, now=self.today, dry_run=True)
        self.assertEqual(os.path.getsize(self.log), 4, "dry-run 不得截断活跃日志")
        self.assertFalse(os.path.exists(self.log + "-20261215"))
        self.assertTrue(os.path.exists(old), "dry-run 不得删除旧归档")

    def test_plain_and_gz_duplicate_cleaned(self):
        """上次 replace 成功但 unlink 明文失败 → 下次验证 gz 完整后补删明文。"""
        p = self.log + "-20261212"         # age 3，应已压缩
        payload = b"hello" * 100
        self._write(p, payload)
        with gzip.open(p + ".gz", "wb") as f:
            f.write(payload)
        st = lr.rotate_log(self.log, now=self.today)
        self.assertFalse(os.path.exists(p), "完整 .gz 存在时应删掉重复明文")
        self.assertTrue(os.path.exists(p + ".gz"))
        self.assertGreaterEqual(st["deleted"], 1)

    def test_stale_tmp_cleaned(self):
        tmp = self.log + "-20261214.tmp"
        self._write(tmp, b"partial")
        old_t = (self.today - timedelta(hours=1)).timestamp()
        os.utime(tmp, (old_t, old_t))
        lr.rotate_log(self.log, now=self.today)
        self.assertFalse(os.path.exists(tmp), "陈旧 .tmp 应被清理")


if __name__ == "__main__":
    unittest.main(verbosity=2)

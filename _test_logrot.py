#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""utils/log_rotator.py 的回归测试（v0.3.1.98 / M160）

覆盖点：
  1. 普通大小文件仍走 copytruncate 语义（.1 + 原文件清空）
  2. 超 COMPRESS_OVER 的文件走流式 gzip（.1.gz + 原文件清空），不产生未压缩副本
  3. ROTATE_KEEP 之外的文件被删除
  4. watchdog.log 已在 LOG_FILES 清单里（本次缺陷的回归锁）

全部在临时目录里跑，不碰真实 /var/log。
"""
import gzip
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "log_rotator", os.path.join(HERE, "utils", "log_rotator.py"))
lr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lr)


class TestLogRotator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="logrot_")
        self.log = os.path.join(self.tmp, "app.log")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, path, size):
        with open(path, "wb") as f:
            f.write(b"x" * size)

    def test_watchdog_log_in_list(self):
        """回归锁：teslausb-watchdog.log 必须在轮转清单里。

        2026-12-11 的缺陷就是它不在这里 → 涨到 139MB / 186 万行。
        """
        self.assertIn('/var/log/teslausb-watchdog.log', lr.LOG_FILES)

    def test_needs_rotation(self):
        self._write(self.log, 1024)
        self.assertFalse(lr.needs_rotation(self.log))
        self._write(self.log, lr.MAX_SIZE + 1)
        self.assertTrue(lr.needs_rotation(self.log))
        self.assertFalse(lr.needs_rotation(os.path.join(self.tmp, "nope.log")))

    def test_small_file_copytruncate(self):
        self._write(self.log, 200 * 1024)
        lr.rotate_log(self.log)
        self.assertTrue(os.path.isfile(self.log + ".1"), "应生成 .1")
        self.assertEqual(os.path.getsize(self.log), 0, "原文件必须被清空")
        self.assertEqual(os.path.getsize(self.log + ".1"), 200 * 1024)
        self.assertFalse(os.path.isfile(self.log + ".1.gz"),
                         "小文件不该走压缩分支")

    def test_big_file_stream_gzip(self):
        """超过 COMPRESS_OVER → 流式 gzip，且不留未压缩的 .1。"""
        old = lr.COMPRESS_OVER
        lr.COMPRESS_OVER = 4096          # 测试里压小阈值，免得造 50MB 文件
        try:
            self._write(self.log, 200 * 1024)
            lr.rotate_log(self.log)
        finally:
            lr.COMPRESS_OVER = old
        self.assertTrue(os.path.isfile(self.log + ".1.gz"), "应生成 .1.gz")
        self.assertFalse(os.path.isfile(self.log + ".1"),
                         "超大分支不得留下未压缩副本（正是要避免的双倍占用）")
        self.assertEqual(os.path.getsize(self.log), 0, "原文件必须被清空")
        with gzip.open(self.log + ".1.gz", "rb") as f:
            self.assertEqual(len(f.read()), 200 * 1024, "压缩内容必须完整")

    def test_keep_limit(self):
        """ROTATE_KEEP 之外的文件被删除。"""
        for i in range(1, lr.ROTATE_KEEP + 5):
            self._write(f"{self.log}.{i}", 10)
        lr.cleanup_old(self.log)
        # .1..KEEP 被滚成 .2..KEEP+1；超出 KEEP+1 的被删
        self.assertFalse(os.path.isfile(f"{self.log}.{lr.ROTATE_KEEP + 6}"),
                         "超期文件必须被清理")

    def test_missing_file_no_crash(self):
        lr.rotate_log(os.path.join(self.tmp, "missing.log"))   # 不应抛


if __name__ == "__main__":
    unittest.main(verbosity=2)

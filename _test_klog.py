#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kernel_log_capture 的回归测试（v0.3.1.98 / J4 / M160）

覆盖三个实测缺陷：
  1. parse_record 把 kmsg 的「开机相对微秒」当 epoch → 全写 1970
  2. maybe_rotate() 定义了但 run() 从未调用 → 43.8MB 从不轮转
  3. 轮转后旧 fd 指向改名后的 inode → 主文件永远不再增长

不碰 /dev/kmsg，全部在临时目录里跑。
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "klc", os.path.join(HERE, "kernel_log_capture.py"))
klc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(klc)


class TestParseRecord(unittest.TestCase):
    def test_returns_usec_not_string(self):
        """第三字段是 usec（开机相对微秒），必须以整数返回，不能就地转成时间串。"""
        usec, msg = klc.parse_record(b"6,12345,1695000000123,-;hello kernel\n")
        self.assertEqual(usec, 1695000000123)
        self.assertEqual(msg, b"hello kernel\n")

    def test_no_semicolon(self):
        usec, msg = klc.parse_record(b"bare message without header")
        self.assertIsNone(usec)
        self.assertEqual(msg, b"bare message without header")

    def test_bad_usec(self):
        usec, msg = klc.parse_record(b"6,1,notanumber,-;body\n")
        self.assertIsNone(usec)
        self.assertEqual(msg, b"6,1,notanumber,-;body\n")


class TestBootClock(unittest.TestCase):
    def setUp(self):
        self.c = klc.BootClock(refresh_s=60.0)

    def test_usec_converts_to_wall(self):
        """uptime=1000s 时，usec=500e6（开机后 500 秒）应换算成「现在 - 500 秒」。"""
        now = 1_800_000_000.0
        with mock.patch.object(klc.BootClock, "_uptime_s", staticmethod(lambda: 1000.0)):
            with mock.patch.object(klc.time, "time", lambda: now):
                got = self.c.wall(500 * 1_000_000, mono_now=100.0)
        self.assertAlmostEqual(got, now - 500.0, places=3)

    def test_not_1970(self):
        """回归锁：换算结果绝不能落在 1970 年附近。"""
        with mock.patch.object(klc.BootClock, "_uptime_s", staticmethod(lambda: 4200.0)):
            got = self.c.wall(22 * 1_000_000, mono_now=1.0)   # 开机后 22 秒
        self.assertGreater(got, 1_600_000_000,
                           "必须换算到当代时间，不能是 1970（旧实现输出 1970-01-01 08:22:33）")

    def test_uptime_unavailable_returns_none(self):
        with mock.patch.object(klc.BootClock, "_uptime_s", staticmethod(lambda: None)):
            self.assertIsNone(self.c.wall(1_000_000, mono_now=1.0))

    def test_anchor_refresh_after_interval(self):
        """锚点老化后必须重刷（NTP 跳变后不能让旧锚点一直生效）。"""
        calls = []

        def fake_uptime():
            calls.append(1)
            return 100.0 + len(calls)

        with mock.patch.object(klc.BootClock, "_uptime_s", staticmethod(fake_uptime)):
            self.c.wall(1_000_000, mono_now=10.0)      # 首次 → 刷一次
            n1 = len(calls)
            self.c.wall(1_000_000, mono_now=20.0)      # 未老化 → 不刷
            self.assertEqual(len(calls), n1)
            self.c.wall(1_000_000, mono_now=10.0 + 61)  # 超过 refresh_s → 刷
            self.assertGreater(len(calls), n1)


class TestRotate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="klog_")
        self.log = os.path.join(self.tmp, "kernel_live.log")
        self._orig = (klc.LOG_FILE, klc.MAX_BYTES)
        klc.LOG_FILE = self.log

    def tearDown(self):
        klc.LOG_FILE, klc.MAX_BYTES = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rotate_returns_true_and_moves_file(self):
        klc.MAX_BYTES = 100
        with open(self.log, "wb") as f:
            f.write(b"x" * 200)
        self.assertTrue(klc.maybe_rotate(), "超限必须返回 True（调用方据此重开 fd）")
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(os.path.getsize(self.log + ".1"), 200)

    def test_rotate_under_limit_returns_false(self):
        klc.MAX_BYTES = 1000
        with open(self.log, "wb") as f:
            f.write(b"x" * 10)
        self.assertFalse(klc.maybe_rotate())
        self.assertTrue(os.path.exists(self.log))

    def test_rotate_missing_file_returns_false(self):
        klc.MAX_BYTES = 10
        self.assertFalse(klc.maybe_rotate(), "文件不存在时不得抛、返回 False")

    @unittest.skipIf(sys.platform == "win32",
                     "Windows 不允许 rename 仍被打开的文件（Linux 允许）；"
                     "该用例只在设备侧有意义，本地跳过")
    def test_fd_must_be_reopened_after_rotate(self):
        """证明「轮转后必须重开句柄」这条不是多余要求。

        旧 fd 写进的是改名后的 .1；不重开则主文件永远停在 0 字节 ——
        这正是 43.8MB 卡住不动的机制。
        """
        klc.MAX_BYTES = 100
        with open(self.log, "wb") as f:
            f.write(b"y" * 200)
        old_fd = open(self.log, "ab", buffering=0)
        self.assertTrue(klc.maybe_rotate())
        old_fd.write(b"AFTER-ROTATE\n")          # 仍写旧 inode
        old_fd.close()
        self.assertTrue(os.path.exists(self.log) is False,
                        "此时主文件尚未重建（说明旧 fd 写不到主文件）")
        with open(self.log + ".1", "rb") as f:
            self.assertIn(b"AFTER-ROTATE", f.read(),
                          "旧句柄的写入落在 .1，证明必须重开否则主文件不再增长")
        # 重开之后才回到正确语义
        new_fd = open(self.log, "ab", buffering=0)
        new_fd.write(b"NEW\n")
        new_fd.close()
        self.assertEqual(os.path.getsize(self.log), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)

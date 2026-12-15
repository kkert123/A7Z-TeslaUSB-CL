#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kernel_log_capture 的回归测试（v0.3.1.102 / M171）

覆盖：
  1. parse_record 返回 usec（整数）与原始消息
  2. BootClock 把开机相对微秒换算成当代墙钟，而非 1970
  3. v0.3.1.102：文件轮转已移交 utils/log_rotator.py，本脚本不再有 maybe_rotate
"""
import importlib.util
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "klc", os.path.join(HERE, "kernel_log_capture.py"))
klc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(klc)


class TestParseRecord(unittest.TestCase):
    def test_returns_usec_not_string(self):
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
        now = 1_800_000_000.0
        with mock.patch.object(klc.BootClock, "_uptime_s",
                               staticmethod(lambda: 1000.0)):
            with mock.patch.object(klc.time, "time", lambda: now):
                got = self.c.wall(500 * 1_000_000, mono_now=100.0)
        self.assertAlmostEqual(got, now - 500.0, places=3)

    def test_not_1970(self):
        with mock.patch.object(klc.BootClock, "_uptime_s",
                               staticmethod(lambda: 4200.0)):
            got = self.c.wall(22 * 1_000_000, mono_now=1.0)
        self.assertGreater(got, 1_600_000_000)

    def test_uptime_unavailable_returns_none(self):
        with mock.patch.object(klc.BootClock, "_uptime_s",
                               staticmethod(lambda: None)):
            self.assertIsNone(self.c.wall(1_000_000, mono_now=1.0))

    def test_anchor_refresh_after_interval(self):
        calls = []

        def fake_uptime():
            calls.append(1)
            return 100.0 + len(calls)

        with mock.patch.object(klc.BootClock, "_uptime_s",
                               staticmethod(fake_uptime)):
            self.c.wall(1_000_000, mono_now=10.0)
            n1 = len(calls)
            self.c.wall(1_000_000, mono_now=20.0)
            self.assertEqual(len(calls), n1)
            self.c.wall(1_000_000, mono_now=10.0 + 61)
            self.assertGreater(len(calls), n1)


class TestNoInternalRotate(unittest.TestCase):
    def test_no_maybe_rotate(self):
        """回归锁：内部 .1 轮转已删除，避免与 log_rotator 双轨冲突。"""
        self.assertFalse(hasattr(klc, "maybe_rotate"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

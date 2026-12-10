#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""journald_heal.py 纯逻辑自测（v0.3.1.96）。

不依赖 DUT：只验证「解析 / 边界保护 / 探针判据拼接」这些能在本机跑的部分。
真机行为（--verify 实测、隔离真实文件、探针回读）必须上机验证。

用法： python _test_jheal.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import journald_heal as jh  # noqa: E402


class TestVerifyParse(unittest.TestCase):
    def _with_run(self, ret, fn):
        orig = jh.run
        jh.run = lambda args, timeout=30: ret
        try:
            return fn()
        finally:
            jh.run = orig

    def test_parse_two_fail(self):
        sample = (
            "PASS: /var/log/journal/abc/system@0001.journal\n"
            "FAIL: /var/log/journal/abc/system@0002.journal~ (Bad message)\n"
            "FAIL: /var/log/journal/abc/user-1000@0003.journal~ (Bad message)\n"
        )
        found, ok = self._with_run((1, sample, ""), jh.verify_failures)
        self.assertTrue(ok)
        self.assertEqual(len(found), 2)
        self.assertTrue(found[0].endswith("system@0002.journal~"))
        self.assertTrue(found[1].endswith("user-1000@0003.journal~"))

    def test_parse_clean(self):
        found, ok = self._with_run((0, "", ""), jh.verify_failures)
        self.assertEqual((found, ok), ([], True))

    def test_parse_unusable(self):
        found, ok = self._with_run((127, "", "not found: journalctl"),
                                   jh.verify_failures)
        self.assertEqual((found, ok), ([], False))

    def test_fail_without_path_ignored(self):
        found, ok = self._with_run((1, "FAIL: relative/path (bad)\n", ""),
                                   jh.verify_failures)
        self.assertEqual(found, [])


class TestIsolateGuard(unittest.TestCase):
    def test_reject_outside_root(self):
        moved, errs = jh.isolate(["/etc/passwd", "../../secret.journal"])
        self.assertEqual(moved, [])
        self.assertEqual(len(errs), 2)
        self.assertTrue(all("拒绝移动" in e for e in errs))

    def test_empty_input(self):
        self.assertEqual(jh.isolate([]), ([], []))


class TestProbe(unittest.TestCase):
    def test_dry_run_always_ok(self):
        ok, detail = jh.probe("a7z-jheal", dry_run=True)
        self.assertTrue(ok)
        self.assertIn("nonce", detail)

    def test_write_failure_detected(self):
        orig = jh.run
        jh.run = lambda args, timeout=30: (127, "", "not found: systemd-cat")
        try:
            ok, detail = jh.probe("a7z-jheal")
        finally:
            jh.run = orig
        self.assertFalse(ok)
        self.assertIn("write_error", detail)


class TestActiveJournal(unittest.TestCase):
    def test_missing_root_returns_none(self):
        orig = jh.JOURNAL_ROOT
        jh.JOURNAL_ROOT = os.path.join(os.path.dirname(__file__), "_no_such_dir_")
        try:
            path, mt = jh.active_system_journal_info()
        finally:
            jh.JOURNAL_ROOT = orig
        self.assertEqual((path, mt), (None, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)

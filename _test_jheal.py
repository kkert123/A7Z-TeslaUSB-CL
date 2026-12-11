#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""journald_heal.py 纯逻辑自测（v0.3.1.97）。

不依赖 DUT：只验证「解析 / 边界保护 / 三态判据 / 记录配对 / 保留上限」
这些能在本机跑的部分。真机行为（--verify 实测、隔离真实文件、探针回读、
socket 一起停）必须上机验证。

用法： python _test_jheal.py
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import journald_heal as jh  # noqa: E402


def _export(nonce, uid="0", extra=""):
    """构造一段 journalctl -o export 文本（两条记录 + 尾部空行）。"""
    return ("__CURSOR=c1\n_UID=%s\nMESSAGE=%s\n\n"
            "__CURSOR=c2\n_UID=1000\nMESSAGE=other-%s\n\n%s" % (uid, nonce, nonce, extra))


class _TmpRoot(unittest.TestCase):
    """把 JOURNAL_ROOT / CORRUPT_DIR 指到工作区内的临时目录，绝不碰真实 /var。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jheal_test_")
        self._old = (jh.JOURNAL_ROOT, jh.CORRUPT_DIR)
        jh.JOURNAL_ROOT = os.path.join(self.tmp, "journal")
        jh.CORRUPT_DIR = os.path.join(self.tmp, "corrupt")
        os.makedirs(jh.JOURNAL_ROOT, exist_ok=True)

    def tearDown(self):
        jh.JOURNAL_ROOT, jh.CORRUPT_DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestVerifyParse(_TmpRoot):
    def _with(self, ret, fn):
        orig = jh.run
        jh.run = lambda args, timeout=30: ret
        try:
            return fn()
        finally:
            jh.run = orig

    def test_parse_two_fail(self):
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        sample = (
            "PASS: %s/system@0001.journal\n"
            "FAIL: %s/system@0002.journal~ (Bad message)\n"
            "FAIL: %s/user-1000@0003.journal~ (Bad message)\n" % (d, d, d))
        found, ok, active = self._with((1, sample, ""), jh.verify_failures)
        self.assertTrue(ok)
        self.assertEqual(len(found), 2)
        self.assertEqual(active, [])
        self.assertTrue(found[0].endswith("system@0002.journal~"))

    def test_active_file_excluded(self):
        """活跃 journal 文件（system.journal / user-N.journal）不得进隔离名单。"""
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        # 制造「正在写」的文件，让 _active_journal_names 能识别
        for name in ("system.journal", "user-1000.journal"):
            with open(os.path.join(d, name), "w") as f:
                f.write("x")
        sample = ("FAIL: %s/system.journal (Bad message)\n"
                  "FAIL: %s/user-1000.journal (Bad message)\n"
                  "FAIL: %s/system@0009.journal~ (Bad message)\n" % (d, d, d))
        found, ok, active = self._with((1, sample, ""), jh.verify_failures)
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].endswith("system@0009.journal~"))
        self.assertEqual(len(active), 2)

    def test_parse_clean(self):
        self.assertEqual(
            self._with((0, "", ""), jh.verify_failures), ([], True, []))

    def test_parse_unusable(self):
        self.assertEqual(
            self._with((127, "", "not found: journalctl"), jh.verify_failures),
            ([], False, []))

    def test_fail_without_path_ignored(self):
        found, _ok, _a = self._with((1, "FAIL: relative/path (bad)\n", ""),
                                    jh.verify_failures)
        self.assertEqual(found, [])


class TestIsolateGuard(_TmpRoot):
    def test_reject_outside_root(self):
        moved, errs = jh.isolate(["/etc/passwd", "../../secret.journal"])
        self.assertEqual(moved, [])
        self.assertEqual(len(errs), 2)
        self.assertTrue(all("拒绝移动" in e for e in errs))

    def test_empty_input(self):
        self.assertEqual(jh.isolate([]), ([], []))

    def test_move_inside_root(self):
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "system@0001.journal~")
        with open(src, "w") as f:
            f.write("broken")
        moved, errs = jh.isolate([src])
        self.assertEqual(errs, [])
        self.assertEqual(len(moved), 1)
        self.assertFalse(os.path.exists(src))
        self.assertTrue(os.path.exists(moved[0]))

    def test_prune_corrupt_keeps_newest(self):
        os.makedirs(jh.CORRUPT_DIR, exist_ok=True)
        for i in range(25):
            p = os.path.join(jh.CORRUPT_DIR, "f%02d" % i)
            with open(p, "w") as f:
                f.write("x")
            os.utime(p, (1000 + i, 1000 + i))     # mtime 递增，f24 最新
        n = jh._prune_corrupt(keep=5)
        left = sorted(os.listdir(jh.CORRUPT_DIR))
        self.assertEqual(n, 20)
        self.assertEqual(left, ["f%02d" % i for i in range(20, 25)])


class TestParseExport(unittest.TestCase):
    def test_single_record(self):
        recs = jh._parse_export("_UID=0\nMESSAGE=hello\n\n")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["_UID"], "0")
        self.assertEqual(recs[0]["MESSAGE"], "hello")

    def test_two_records(self):
        recs = jh._parse_export(_export("n123"))
        self.assertEqual(len(recs), 2)
        self.assertEqual([r["_UID"] for r in recs], ["0", "1000"])

    def test_multiline_continuation_not_new_record(self):
        """没有 '=' 的行是续行，不得被当成新记录（否则字段配对全错）。"""
        recs = jh._parse_export("_UID=0\nMESSAGE=line1\nline2\n\n")
        self.assertEqual(len(recs), 1)
        self.assertIn("line2", recs[0]["MESSAGE"])


class TestProbeTriState(_TmpRoot):
    """三态判据：测不出来(unknown) 不得被当成 坏了(failed)。"""

    def _probe(self, write=(0, "", ""), read_mode="ok", uid="0"):
        nonce_box = {}

        def fake_run(args, timeout=30):
            if "systemd-cat" in args:
                nonce_box["n"] = args[-1]
                return write
            if "--sync" in args:
                return (0, "", "")
            if read_mode == "timeout":
                return (124, "", "timeout")
            if read_mode == "missing":
                return (127, "", "not found")
            if read_mode == "empty":
                return (0, "__CURSOR=c\n_UID=1000\nMESSAGE=unrelated\n\n", "")
            if read_mode == "nonzero":
                return (3, "", "boom")
            return (0, _export(nonce_box.get("n") or "x", uid=uid), "")

        orig = jh.run
        jh.run = fake_run
        try:
            return jh.probe("a7z-jheal", wait=0)
        finally:
            jh.run = orig

    def test_ok(self):
        state, detail = self._probe()
        self.assertEqual(state, "ok")
        self.assertTrue(detail["found"])
        self.assertTrue(detail["uid0"])

    def test_dry_run_is_ok(self):
        state, _d = jh.probe("a7z-jheal", dry_run=True)
        self.assertEqual(state, "ok")

    def test_write_missing_is_unknown(self):
        """命令不存在 = 测不出来，不能判 failed（v0.3.1.96 的真缺陷）。"""
        state, detail = self._probe(write=(127, "", "not found: systemd-cat"))
        self.assertEqual(state, "unknown")
        self.assertIn("error", detail)

    def test_write_generic_error_is_failed(self):
        self.assertEqual(self._probe(write=(1, "", "EACCES"))[0], "failed")

    def test_read_timeout_is_unknown(self):
        self.assertEqual(self._probe(read_mode="timeout")[0], "unknown")

    def test_read_nonzero_is_unknown(self):
        self.assertEqual(self._probe(read_mode="nonzero")[0], "unknown")

    def test_nonce_missing_is_failed(self):
        self.assertEqual(self._probe(read_mode="empty")[0], "failed")

    def test_nonce_in_nonroot_record_is_failed(self):
        """nonce 出现但那条记录 _UID=1000 → root 通道没活，必须判 failed。"""
        state, detail = self._probe(uid="1000")
        self.assertEqual(state, "failed")
        self.assertTrue(detail["found"])
        self.assertFalse(detail["uid0"])


class TestActiveJournalInfo(_TmpRoot):
    def test_missing_root_returns_none(self):
        jh.JOURNAL_ROOT = os.path.join(self.tmp, "_no_such_dir_")
        self.assertEqual(jh.active_system_journal_info(), (None, 0))

    def test_ignores_corrupt_dir(self):
        os.makedirs(os.path.join(jh.CORRUPT_DIR, "abc"), exist_ok=True)
        with open(os.path.join(jh.CORRUPT_DIR, "abc", "system.journal"), "w") as f:
            f.write("x")
        self.assertEqual(jh.active_system_journal_info(), (None, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)

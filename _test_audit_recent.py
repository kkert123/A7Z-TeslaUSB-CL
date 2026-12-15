#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""recent_audit 跨按天归档回退测试（v0.3.1.102 / M171）。"""
import gzip
import json
import os
import shutil
import tempfile
import unittest

import utils.auth_service as auth


class TestRecentAuditArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit_")
        self.orig = auth.AUDIT_FILE
        auth.AUDIT_FILE = os.path.join(self.tmp, "auth_audit.log")

    def tearDown(self):
        auth.AUDIT_FILE = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _line(self, ev):
        return json.dumps({"ts": "2026-12-15T00:00:00", "event": ev}) + "\n"

    def test_active_file_only(self):
        with open(auth.AUDIT_FILE, "w", encoding="utf-8") as f:
            f.write(self._line("a"))
            f.write(self._line("b"))
        got = auth.recent_audit(limit=10)
        self.assertEqual([g["event"] for g in got], ["b", "a"])

    def test_fills_from_latest_gz_archive_when_active_empty(self):
        # 轮转后活跃文件为空，最近审计应回退读归档（含 .gz）
        open(auth.AUDIT_FILE, "w").close()
        arch = auth.AUDIT_FILE + "-20261214.gz"
        with gzip.open(arch, "wt", encoding="utf-8") as f:
            f.write(self._line("old1"))
            f.write(self._line("old2"))
        with open(auth.AUDIT_FILE, "w", encoding="utf-8") as f:
            f.write(self._line("new1"))
        got = auth.recent_audit(limit=10)
        self.assertEqual([g["event"] for g in got], ["new1", "old2", "old1"])

    def test_respects_limit_across_files(self):
        open(auth.AUDIT_FILE, "w").close()
        for day, ev in (("20261213", "d13"), ("20261214", "d14")):
            with gzip.open(auth.AUDIT_FILE + "-%s.gz" % day, "wt",
                           encoding="utf-8") as f:
                f.write(self._line(ev))
        with open(auth.AUDIT_FILE, "w", encoding="utf-8") as f:
            f.write(self._line("now"))
        got = auth.recent_audit(limit=2)
        self.assertEqual([g["event"] for g in got], ["now", "d14"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

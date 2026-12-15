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
import time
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

    # ── v0.3.1.98（M160）：ANSI 颜色码与自洽校验 ───────────────────
    def test_ansi_colored_fail_parsed(self):
        """真机实测：journalctl --verify 的 FAIL 行带 ANSI 前缀。

        原始字节形如 ``\\x1b[0;1;38;5;185mFAIL: /path (Bad message)\\x1b[0m``，
        旧实现 line.strip().startswith("FAIL:") 一条都匹配不上（8 个损坏全漏）。
        """
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        esc = "\x1b[0;1;38;5;185m"
        reset = "\x1b[0m"
        sample = (
            "%sFAIL: %s/system@0002.journal~ (Bad message)%s\n"
            "PASS: %s/system@0003.journal\n" % (esc, d, reset, d))
        found, ok, active = self._with((1, sample, ""), jh.verify_failures)
        self.assertTrue(ok, "带颜色的 FAIL 行必须被解析出来，usable 应为 True")
        self.assertEqual(len(found), 1, "必须识别出 1 个损坏文件，而不是 0 个")
        self.assertTrue(found[0].endswith("system@0002.journal~"))
        self.assertEqual(active, [])

    def test_rc1_but_no_fail_is_unusable(self):
        """rc=1 却解析不出任何 FAIL = 解析失败，必须判不可用（不能当「无损坏」）。

        这正是 2026-12-11 的假阴性：8 个真实损坏被静默放过，自愈报 state=ok。
        """
        found, ok, active = self._with((1, "\x1b[31mSOMETHING ELSE\x1b[0m\n", ""),
                                       jh.verify_failures)
        self.assertEqual(found, [])
        self.assertFalse(ok, "rc=1 且解析出 0 条 → 必须 usable=False，绝不可当无损坏")
        self.assertEqual(active, [])

    def test_rc0_with_no_output_is_usable(self):
        """rc=0 且无输出 = 真的没损坏，仍应 usable。"""
        self.assertEqual(self._with((0, "", ""), jh.verify_failures),
                         ([], True, []))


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

    def test_ansi_wrapped_values_still_match(self):
        """v0.3.1.98（M160）：值被颜色码包裹时仍要能取到干净的 _UID。

        若 _UID 变成 "0\\x1b[0m"，等值比较 v == "0" 会失败 → 探针假 failed。
        """
        recs = jh._parse_export("\x1b[33m_UID=0\x1b[0m\nMESSAGE=n123\n\n")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["_UID"], "0")
        self.assertEqual(recs[0]["MESSAGE"], "n123")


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


class TestPruneTilde(_TmpRoot):
    """`.journal~` 残留清理（v0.3.1.98 / J5）。

    实测背景：24 个 ~ 文件 457MB 占 journal 目录 78%，其中 8 个损坏（129MB）。
    规则：损坏→隔离留证；10 分钟内的→不动（可能在 rotate 中）；超期→删除。
    """

    def _mk(self, name, age_days, size=1024):
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        t = time.time() - age_days * 86400
        os.utime(p, (t, t))
        return p

    def _with(self, corrupt, fn, usable=True):
        orig = jh.verify_failures
        jh.verify_failures = lambda: (list(corrupt), usable, [])
        try:
            return fn()
        finally:
            jh.verify_failures = orig

    def test_classification(self):
        bad = self._mk("system@bad.journal~", 5)
        old = self._mk("system@old.journal~", 5)
        young = self._mk("system@young.journal~", 1)
        fresh = self._mk("system@fresh.journal~", 0)
        rep = self._with([bad], lambda: jh.prune_tilde(keep_days=3, dry_run=True))
        self.assertEqual(rep["scan"], 4)
        self.assertEqual(rep["fail_isolated"], [bad], "损坏的应进隔离名单")
        self.assertIn(old, rep["deleted"], "超期且完好 → 删除")
        self.assertIn(young, rep["kept_young"], "未超期 → 保留")
        self.assertIn(fresh, rep["kept_recent"], "10 分钟内 → 保留（可能在 rotate）")

    def test_dry_run_touches_nothing(self):
        old = self._mk("system@old.journal~", 5)
        self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=True))
        self.assertTrue(os.path.exists(old), "dry-run 绝不能删任何文件")

    def test_real_run_deletes_and_frees(self):
        old = self._mk("system@old.journal~", 5, size=2048)
        rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        self.assertFalse(os.path.exists(old), "超期文件应被删除")
        self.assertIn(old, rep["deleted"])
        self.assertEqual(rep["freed_bytes"], 2048)

    def test_non_tilde_untouched(self):
        """只碰 `.journal~`，普通归档与活动文件一概不动。"""
        d = os.path.join(jh.JOURNAL_ROOT, "abc")
        os.makedirs(d, exist_ok=True)
        keep = os.path.join(d, "system@0001-0002.journal")
        active = os.path.join(d, "system.journal")
        for p in (keep, active):
            with open(p, "wb") as f:
                f.write(b"y" * 100)
            t = time.time() - 30 * 86400
            os.utime(p, (t, t))
        rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        self.assertTrue(os.path.exists(keep), "普通归档文件不得被删")
        self.assertTrue(os.path.exists(active), "活动文件不得被删")
        self.assertEqual(rep["deleted"], [])

    # ── 审查补丁（v0.3.1.98 代码审查阶段补的 3 条）─────────────────
    def test_aborts_when_verify_unusable(self):
        """verify 不可用时必须整轮放弃 —— 失去判断力时不得动手。"""
        old = self._mk("system@old.journal~", 5)
        rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False),
                         usable=False)
        self.assertTrue(rep["aborted"], "应明确标记中止原因")
        self.assertTrue(os.path.exists(old), "verify 不可用时绝不允许删任何文件")
        self.assertEqual(rep["deleted"], [])

    def test_recent_corrupt_not_isolated(self):
        """近期产生的损坏文件也可能正在 rotate 中，不能移走。"""
        fresh_bad = self._mk("system@freshbad.journal~", 0)
        old_bad = self._mk("system@oldbad.journal~", 5)
        rep = self._with([fresh_bad, old_bad],
                         lambda: jh.prune_tilde(keep_days=3, dry_run=True))
        self.assertIn(fresh_bad, rep["kept_recent"], "10 分钟内的损坏件 → 保留")
        self.assertIn(old_bad, rep["fail_isolated"], "超期的损坏件 → 隔离")

    def test_keep_days_floor(self):
        """keep_days=0 必须被夹到 1 —— 否则一次误输入删光所有历史 ~ 文件。"""
        p = self._mk("system@halfday.journal~", 0.5)     # 12 小时前
        rep = self._with([], lambda: jh.prune_tilde(keep_days=0, dry_run=False))
        self.assertTrue(os.path.exists(p), "0 天应被夹到 1 天，12 小时的文件必须留下")
        self.assertEqual(rep["deleted"], [])

    def test_clock_anomaly_aborts(self):
        """mtime 距今 > 365 天 = 墙钟不可信（无 RTC 设备会跳到未来），整轮放弃。

        没有这道闸，一次时钟跳变就会把 24 个 .journal~ 全判成"超期"删光。
        """
        p = self._mk("system@future.journal~", 400)      # 400 天前
        rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        self.assertTrue(rep["aborted"], "时钟异常必须中止整轮")
        self.assertTrue(os.path.exists(p), "时钟异常时绝不能删任何文件")
        self.assertEqual(rep["deleted"], [])

    def test_delete_budget_limits_batch(self):
        """单次释放量受预算约束（分批清理，误判时可恢复）。"""
        files = [self._mk("system@old%d.journal~" % i, 10, size=1024)
                 for i in range(4)]
        old_budget = jh.PRUNE_DELETE_BUDGET
        jh.PRUNE_DELETE_BUDGET = 2048        # 只够删 2 个
        try:
            rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        finally:
            jh.PRUNE_DELETE_BUDGET = old_budget
        self.assertEqual(len(rep["deleted"]), 2, "预算内只删 2 个")
        self.assertEqual(len(rep["skipped_budget"]), 2, "其余记入「预算用尽」")
        self.assertEqual(sum(os.path.exists(f) for f in files), 2)

    # ── v0.3.1.102（M171）：持有者分类 ────────────────────────────────
    def test_reader_held_deleted_and_report_deferred(self):
        """只读读者（journalctl）持有不应阻止删除；空间记 deferred，不谎报已回收。"""
        old = self._mk("system@reader.journal~", 10, size=2048)
        st = os.stat(old)
        orig = jh._snapshot_open_inodes
        jh._snapshot_open_inodes = lambda: {
            (st.st_dev, st.st_ino): {"journalctl"}}
        try:
            rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        finally:
            jh._snapshot_open_inodes = orig
        self.assertFalse(os.path.exists(old), "读者持有允许 unlink（名字立即消失）")
        self.assertEqual(rep["deleted"], [old])
        self.assertEqual(rep["deleted_reader_held"], [old])
        self.assertEqual(rep["deferred_bytes"], 2048)
        self.assertEqual(rep["skipped_held"], [])

    def test_journald_held_skipped(self):
        """systemd-journald 持有必须跳过（rotate 中，unlink 会破坏 rename）。"""
        old = self._mk("system@jd.journal~", 10)
        st = os.stat(old)
        orig = jh._snapshot_open_inodes
        jh._snapshot_open_inodes = lambda: {
            (st.st_dev, st.st_ino): {"systemd-journal", "journalctl"}}
        try:
            rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        finally:
            jh._snapshot_open_inodes = orig
        self.assertTrue(os.path.exists(old), "journald 持有不得删除")
        self.assertEqual(rep["skipped_held"], [old])
        self.assertEqual(rep["deleted"], [])

    def test_unknown_holder_conservative_skip(self):
        """comm 读取失败记为 '?' 的未知持有者必须保守跳过，不得误删 journald 文件。"""
        old = self._mk("system@unknown.journal~", 10)
        st = os.stat(old)
        orig = jh._snapshot_open_inodes
        jh._snapshot_open_inodes = lambda: {(st.st_dev, st.st_ino): {"?"}}
        try:
            rep = self._with([], lambda: jh.prune_tilde(keep_days=3, dry_run=False))
        finally:
            jh._snapshot_open_inodes = orig
        self.assertTrue(os.path.exists(old))
        self.assertEqual(rep["skipped_held"], [old])


if __name__ == "__main__":
    unittest.main(verbosity=2)

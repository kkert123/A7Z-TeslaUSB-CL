#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hardware_watchdog 的 journald 探针自测（v0.3.1.97）。

只测纯逻辑，不碰 /dev/watchdog、不碰 systemd、不碰网络：
  · 三态判据（unknown 不得计入失败）
  · 记录级配对（nonce 与 _UID=0 必须同一条记录）
  · 冷却 / 熔断（不出现 restart 风暴）
  · restart 前后必须喂狗 + --no-block（16s 硬件窗口）

用法： python _test_wd_journald.py
"""

import subprocess
import sys
import unittest
from unittest import mock

import hardware_watchdog as wd


def _export(nonce, uid="0"):
    return ("__CURSOR=c1\n_UID=%s\nMESSAGE=%s\n\n"
            "__CURSOR=c2\n_UID=1000\nMESSAGE=other\n\n" % (uid, nonce))


class TestParseExport(unittest.TestCase):
    def test_continuation(self):
        recs = wd.HardwareWatchdog._parse_export("_UID=0\nMESSAGE=a\nb\n\n")
        self.assertEqual(len(recs), 1)
        self.assertIn("b", recs[0]["MESSAGE"])

    def test_two(self):
        recs = wd.HardwareWatchdog._parse_export(_export("p1"))
        self.assertEqual([r["_UID"] for r in recs], ["0", "1000"])


class TestProbeJournald(unittest.TestCase):
    def setUp(self):
        self.w = wd.HardwareWatchdog()

    def _run(self, write=None, read=None):
        """write/read 为 (rc, stdout, stderr) 或 Exception 实例。"""
        box = {}

        def fake(cmd, **kw):
            if "systemd-cat" in cmd:
                box["n"] = cmd[-1]
                if isinstance(write, Exception):
                    raise write
                rc, out, err = write or (0, "", "")
                return subprocess.CompletedProcess(cmd, rc, out, err)
            if "--sync" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if isinstance(read, Exception):
                raise read
            rc, out, err = read or (0, "", "")
            return subprocess.CompletedProcess(cmd, rc, out, err)

        with mock.patch.object(wd.subprocess, "run", fake):
            # read 需要知道 nonce：再包一层，把 nonce 注入 export 文本
            def fake2(cmd, **kw):
                if "systemd-cat" in cmd:
                    return fake(cmd, **kw)
                if "--sync" in cmd:
                    return fake(cmd, **kw)
                if isinstance(read, Exception):
                    raise read
                rc, out, err = read if read is not None else (0, None, "")
                if out is None:
                    out = _export(box.get("n") or "x")
                return subprocess.CompletedProcess(cmd, rc, out, err)

            with mock.patch.object(wd.subprocess, "run", fake2):
                with mock.patch.object(wd.time, "sleep", lambda s: None):
                    return self.w.probe_journald()

    def test_ok(self):
        state, detail = self._run()
        self.assertEqual(state, "ok")
        self.assertTrue(detail["uid0"])

    def test_nonce_missing_is_failed(self):
        state, _d = self._run(read=(0, "__CURSOR=c\n_UID=0\nMESSAGE=nope\n\n", ""))
        self.assertEqual(state, "failed")

    def test_nonce_in_user_record_is_failed(self):
        box = {}

        def fake2(cmd, **kw):
            if "systemd-cat" in cmd:
                box["n"] = cmd[-1]
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if "--sync" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(
                cmd, 0, _export(box.get("n") or "x", uid="1000"), "")

        with mock.patch.object(wd.subprocess, "run", fake2), \
                mock.patch.object(wd.time, "sleep", lambda s: None):
            state, detail = self.w.probe_journald()
        self.assertEqual(state, "failed")
        self.assertTrue(detail["found"])
        self.assertFalse(detail["uid0"])

    def test_write_timeout_is_unknown(self):
        state, _d = self._run(write=subprocess.TimeoutExpired("systemd-cat", 3))
        self.assertEqual(state, "unknown")

    def test_read_timeout_is_unknown(self):
        state, _d = self._run(read=subprocess.TimeoutExpired("journalctl", 3))
        self.assertEqual(state, "unknown")

    def test_read_bad_rc_is_unknown(self):
        self.assertEqual(self._run(read=(3, "", "boom"))[0], "unknown")


class TestCheckPolicy(unittest.TestCase):
    """冷却 / 熔断 / unknown 不动手 —— 这些是 v0.3.1.96 的实际缺陷。"""

    def setUp(self):
        self.w = wd.HardwareWatchdog()
        self.restarts = []
        self.notifies = []
        self.saved = []
        self.pets = []
        self.w._pet_if_active = lambda: self.pets.append(1)
        self.w._notify_wecom = lambda t: self.notifies.append(t)
        self.w._save_journald_probe_state = lambda st, d, a: self.saved.append((st, a))
        self.w._jprobe_last = 0

    def _fake_restart(self):
        self.restarts.append(1)
        return "restart_journald:submitted"

    def _call(self, state):
        self.w._jprobe_last = 0
        self.w.probe_journald = lambda: (state, {"nonce": "x", "found": False,
                                                "uid0": False, "error": ""})
        self.w.check_journald_if_needed()

    def test_unknown_never_restarts(self):
        self.w._restart_journald_safely = self._fake_restart
        for _ in range(8):
            self._call("unknown")
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.w._jprobe_fail, 0)
        self.assertEqual(self.w._jprobe_unknown, 8)

    def test_failed_restarts_once_at_limit(self):
        self.w._restart_journald_safely = self._fake_restart
        self._call("failed")          # 1 次：未达阈值
        self.assertEqual(self.restarts, [])
        self._call("failed")          # 2 次：达阈值 → 重启
        self.assertEqual(len(self.restarts), 1)
        self.assertEqual(self.w._jprobe_last, 0.0)   # 立即下一轮复探

    def test_cooldown_prevents_storm(self):
        self.w._restart_journald_safely = self._fake_restart
        self._call("failed")
        self._call("failed")                 # 重启 #1
        self._call("failed")                 # 冷却期内
        self._call("failed")
        self.assertEqual(len(self.restarts), 1)

    def test_broken_stops_restart(self):
        self.w._restart_journald_safely = self._fake_restart
        for _ in range(6):
            self._call("failed")
        self.assertEqual(len(self.restarts), 1)          # 只重启过一次
        self.assertEqual(self.w._journald_metric["state"], "broken")
        self.assertTrue(any("熔断" in n for n in self.notifies))

    def test_ok_resets_and_notifies_recovery(self):
        self.w._restart_journald_safely = self._fake_restart
        self._call("failed")
        self._call("failed")
        n_before = len(self.notifies)
        self._call("ok")
        self.assertEqual(self.w._jprobe_fail, 0)
        self.assertEqual(self.w._jprobe_unknown, 0)
        self.assertEqual(len(self.notifies), n_before + 1)
        self.assertIn("恢复", self.notifies[-1])

    def test_metric_written_not_into_status(self):
        """探针结果必须留在 _journald_metric（status 每轮被重建会覆盖它）。"""
        self._call("ok")
        self.assertEqual(self.w._journald_metric["state"], "ok")
        self.assertEqual(self.w._journald_metric["ok"], True)

    def test_restart_pets_before_and_after(self):
        self.w._pet_if_active = lambda: self.pets.append(1)
        calls, timeouts = [], []

        def fake(cmd, **kw):
            calls.append(list(cmd))
            timeouts.append(kw.get("timeout"))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(wd.subprocess, "run", fake):
            r = self.w._restart_journald_safely()
        self.assertEqual(r, "restart_journald:submitted")
        self.assertEqual(len(self.pets), 2)                 # 前后各喂一次
        self.assertIn("--no-block", calls[0])               # 不阻塞等 job 完成
        # 超时必须远小于 16s 硬件窗口（v0.3.1.96 是 25s，会让重启变成整机复位）
        self.assertTrue(all(t is not None and t <= 10 for t in timeouts), timeouts)


class TestHealthyLogThrottle(unittest.TestCase):
    """心跳日志降噪（v0.3.1.98 / M160）。

    原实现每轮（5s）写一条 INFO → 186 万行 / 139MB。
    现规则：恢复那一轮必写；常态每 HEALTHY_LOG_EVERY 轮写一条。
    """

    def setUp(self):
        self.w = wd.HardwareWatchdog()

    def test_first_round_logs(self):
        self.w._healthy_rounds = 1
        self.assertTrue(self.w._should_log_healthy(False), "首轮应写一条，便于确认在跑")

    def test_throttled_in_between(self):
        self.w._healthy_rounds = 2
        self.assertFalse(self.w._should_log_healthy(False))
        self.w._healthy_rounds = wd.HEALTHY_LOG_EVERY - 1
        self.assertFalse(self.w._should_log_healthy(False))

    def test_periodic_round_logs(self):
        self.w._healthy_rounds = wd.HEALTHY_LOG_EVERY + 1
        self.assertTrue(self.w._should_log_healthy(False), "满一个周期应写一条")

    def test_recovery_always_logs(self):
        self.w._healthy_rounds = 3
        self.assertTrue(self.w._should_log_healthy(True), "从失败恢复必须写，不看节流")

    def test_ratio_is_12x(self):
        """一个周期内只写 1 条 —— 与旧行为（每轮 1 条）相比降 12 倍。"""
        w = self.w
        n = 0
        for r in range(1, wd.HEALTHY_LOG_EVERY * 5 + 1):
            w._healthy_rounds = r
            if w._should_log_healthy(False):
                n += 1
        self.assertEqual(n, 5, "5 个周期应只写 5 条")


if __name__ == "__main__":
    unittest.main(verbosity=2)

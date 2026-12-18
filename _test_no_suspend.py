#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.4.0.5 禁挂起自愈测试：安装 logind drop-in + mask 5 个 target，幂等。"""
import os
import shutil
import tempfile
import unittest

import upgrade_service as us


class TestNoSuspend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nosusp_")
        self.orig = (us.NO_SUSPEND_CONF_DST, us._run,
                     us._no_suspend_target_masked)
        us.NO_SUSPEND_CONF_DST = os.path.join(self.tmp, "logind.conf.d",
                                              us.NO_SUSPEND_CONF_NAME)
        self.masked = set()
        self.calls = []
        us._no_suspend_target_masked = lambda target: target in self.masked

        def fake(args, timeout=30):
            self.calls.append(list(args))
            if args[:2] == ["systemctl", "mask"]:
                self.masked.add(args[2])
            return 0, "", ""
        us._run = fake

    def tearDown(self):
        us.NO_SUSPEND_CONF_DST, us._run, us._no_suspend_target_masked = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_install_and_mask_then_noop(self):
        ok, msg = us._ensure_no_suspend()
        self.assertIs(ok, True, msg)
        self.assertTrue(os.path.isfile(us.NO_SUSPEND_CONF_DST))
        with open(us.NO_SUSPEND_CONF_DST, encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("HandleSuspendKey=ignore", txt)
        self.assertIn("IdleAction=ignore", txt)
        for t in us.NO_SUSPEND_TARGETS:
            self.assertIn(t, self.masked)
        self.assertIn(["systemctl", "mask", "suspend.target"], self.calls)
        self.assertIn(["systemctl", "daemon-reload"], self.calls)
        self.calls.clear()
        ok2, msg2 = us._ensure_no_suspend()
        self.assertIsNone(ok2, msg2)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

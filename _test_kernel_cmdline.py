#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reboot 路径看门狗 cmdline 自愈测试（v0.3.1.104 / M173）。

覆盖：
  1. 两文件都含参数 → 幂等返回 None，不调用 u-boot-update
  2. cmdline 缺参数 → 追加（保留原参数）、备份、u-boot-update、回读 extlinux
  3. cmdline 有但 extlinux 缺 → 不重写 cmdline，仅重建 extlinux
  4. u-boot-update 失败 → 恢复 cmdline 与 extlinux 原文件
  5. u-boot-update 成功但 extlinux 仍缺参数 → 回滚并返回 False
  6. 缺 /etc/kernel/cmdline → 拒绝改动（返回 False）
"""
import os
import shutil
import tempfile
import unittest

import upgrade_service as us

TOKEN = "watchdog.stop_on_reboot=0"
NVME_TOKENS = ("nvme_core.default_ps_max_latency_us=0", "pcie_aspm=off", "pcie_port_pm=off")
ALL_TOKENS = (TOKEN,) + NVME_TOKENS
TOKENS_TEXT = " ".join(ALL_TOKENS)
OLD_CMD = ("root=UUID=abc console=ttyAS0,115200 rootwait mac_addr=${mac} "
           "cma=128M quiet loglevel=4")


class TestKernelWatchdogCmdline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kcmd_")
        self.orig = (us.KERNEL_CMDLINE_PATH, us.EXTLINUX_CONF_PATH,
                     us.UBOOT_UPDATE_BIN, us.config.DATA_DIR, us._run)
        self.cmd = os.path.join(self.tmp, "cmdline")
        self.ext = os.path.join(self.tmp, "extlinux.conf")
        self.uboot = os.path.join(self.tmp, "u-boot-update")
        us.KERNEL_CMDLINE_PATH = self.cmd
        us.EXTLINUX_CONF_PATH = self.ext
        us.UBOOT_UPDATE_BIN = self.uboot
        us.config.DATA_DIR = os.path.join(self.tmp, "data")
        with open(self.uboot, "w") as f:
            f.write("#!/bin/sh\n")
        with open(self.cmd, "w") as f:
            f.write(OLD_CMD + "\n")
        with open(self.ext, "w") as f:
            f.write(self._ext_for(OLD_CMD))
        self.calls = []

    def tearDown(self):
        (us.KERNEL_CMDLINE_PATH, us.EXTLINUX_CONF_PATH,
         us.UBOOT_UPDATE_BIN, us.config.DATA_DIR, us._run) = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _rd(p):
        with open(p, encoding="utf-8") as f:
            return f.read()

    @staticmethod
    def _ext_for(cmdline):
        params = " ".join(t for t in cmdline.split()
                          if not t.startswith("root="))
        return ("default l0\n\nlabel l0\n\tlinux /boot/vmlinuz\n"
                "\tappend root=UUID=abc %s\n\nlabel l0r\n\tlinux /boot/vmlinuz\n"
                "\tappend root=UUID=abc %s single\n" % (params, params))

    def _make_runner(self, rc=0, write_ext=True, append_token=True):
        def fake(args, timeout=30):
            self.calls.append((list(args), timeout))
            if rc != 0:
                return rc, "", "simulated failure"
            if write_ext:
                cmdline = self._rd(self.cmd)
                if not append_token:
                    cmdline = OLD_CMD
                with open(self.ext, "w") as f:
                    f.write(self._ext_for(cmdline))
            return 0, "", ""
        return fake

    def test_already_ok_is_noop(self):
        with open(self.cmd, "w") as f:
            f.write(OLD_CMD + " " + TOKENS_TEXT + "\n")
        with open(self.ext, "w") as f:
            f.write(self._ext_for(OLD_CMD + " " + TOKENS_TEXT))
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIsNone(ok, msg)
        self.assertEqual(self.calls, [])

    def test_append_and_regenerate(self):
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, True, msg)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], [self.uboot])
        new = self._rd(self.cmd)
        self.assertTrue(new.endswith(" cma=128M quiet loglevel=4 " + TOKENS_TEXT + "\n"))
        self.assertIn("mac_addr=${mac}", new, "原参数必须保留")
        for t in ALL_TOKENS:
            self.assertEqual(new.count(t), 1)
            self.assertIn(t, self._rd(self.ext))
        # 备份存在
        bdir = os.path.join(us.config.DATA_DIR, "backup", "kernel-cmdline")
        stamps = os.listdir(bdir)
        self.assertEqual(len(stamps), 1)
        files = sorted(os.listdir(os.path.join(bdir, stamps[0])))
        self.assertEqual(files, ["cmdline", "extlinux.conf"])
        self.assertIn(OLD_CMD, self._rd(os.path.join(bdir, stamps[0], "cmdline")))

    def test_cmd_has_but_ext_missing_regenerates_only(self):
        with open(self.cmd, "w") as f:
            f.write(OLD_CMD + " " + TOKENS_TEXT + "\n")
        before = self._rd(self.cmd)
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, True, msg)
        self.assertEqual(self._rd(self.cmd), before, "cmdline 不应被重写")
        self.assertEqual(len(self.calls), 1)
        for t in ALL_TOKENS:
            self.assertIn(t, self._rd(self.ext))

    def test_uboot_update_failure_rolls_back(self):
        us._run = self._make_runner(rc=2)
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, False)
        self.assertIn("u-boot-update", msg)
        self.assertEqual(self._rd(self.cmd), OLD_CMD + "\n",
                         "失败必须恢复 cmdline 原文件")
        self.assertEqual(self._rd(self.ext), self._ext_for(OLD_CMD))

    def test_ext_missing_token_after_update_rolls_back(self):
        us._run = self._make_runner(write_ext=True, append_token=False)
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, False)
        self.assertIn("仍不含", msg)
        self.assertEqual(self._rd(self.cmd), OLD_CMD + "\n")
        self.assertEqual(self._rd(self.ext), self._ext_for(OLD_CMD))

    def test_missing_cmdline_refuses(self):
        os.unlink(self.cmd)
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, False)
        self.assertIn("找不到", msg)
        self.assertEqual(self.calls, [])

    def test_run_timeout_rolls_back(self):
        def boom(args, timeout=30):
            raise OSError("simulated timeout")
        us._run = boom
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, False)
        self.assertIn("异常", msg)
        self.assertEqual(self._rd(self.cmd), OLD_CMD + "\n",
                         "_run 抛异常也必须恢复 cmdline")
        self.assertEqual(self._rd(self.ext), self._ext_for(OLD_CMD))

    def test_old_param_dropped_by_update_rolls_back(self):
        # 模拟设备真实现状：extlinux 有 cma=128M，cmdline 没有 → 重生成会丢参
        no_cma = OLD_CMD.replace("cma=128M ", "")
        with open(self.cmd, "w") as f:
            f.write(no_cma + "\n")
        with open(self.ext, "w") as f:
            f.write(self._ext_for(OLD_CMD))          # ext 含 cma=128M
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, False)
        self.assertIn("丢弃原有启动参数", msg)
        self.assertIn("cma=128M", msg)
        self.assertEqual(self._rd(self.cmd), no_cma + "\n", "必须恢复 cmdline")
        self.assertEqual(self._rd(self.ext), self._ext_for(OLD_CMD),
                         "必须恢复 extlinux")

    def test_multi_label_all_append_lines_need_token(self):
        params = " ".join(t for t in OLD_CMD.split()
                          if not t.startswith("root="))
        with open(self.cmd, "w") as f:
            f.write(OLD_CMD + " " + TOKENS_TEXT + "\n")
        with open(self.ext, "w") as f:
            f.write("default l0\n\nlabel l0\n\tappend root=UUID=abc %s\n\n"
                    "label l0r\n\tappend root=UUID=abc %s single\n" % (params, params))
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, True, msg)
        self.assertEqual(len(self.calls), 1,
                         "任一个 label 缺 token 就必须重建（不能 any 跳过）")

    def test_only_nvme_missing_appends_nvme(self):
        # 设备已带 watchdog 参数但缺 NVMe 三参数（v0.4.0.5 场景）→ 只补缺失项
        with open(self.cmd, "w") as f:
            f.write(OLD_CMD + " " + TOKEN + "\n")
        with open(self.ext, "w") as f:
            f.write(self._ext_for(OLD_CMD + " " + TOKEN))
        us._run = self._make_runner()
        ok, msg = us._ensure_kernel_watchdog_cmdline()
        self.assertIs(ok, True, msg)
        new = self._rd(self.cmd)
        self.assertEqual(new.count(TOKEN), 1)
        for t in NVME_TOKENS:
            self.assertIn(t, new)
            self.assertIn(t, self._rd(self.ext))


if __name__ == "__main__":
    unittest.main(verbosity=2)

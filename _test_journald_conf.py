#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""journald 配置收敛测试（v0.3.1.102 / M171）

全部在临时目录跑，不碰真实 /etc 与 /opt。
覆盖：
  1. 主配置已知键被注释、未知键保留；99-a7z-limits.conf 移入备份
  2. 幂等：第二次调用不再改动/不再备份
  3. limits 含未知键 → 拒绝迁移、原文件不动
  4. _ensure_journald_tuning 校验失败 → 回滚主配置/limits/tuning 并重启 journald
  5. 生效值正确 → 返回 True 且重启一次
"""
import os
import shutil
import tempfile
import unittest

import upgrade_service as us


class TestJournaldMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jconf_")
        self.orig = (us.JOURNALD_MAIN_CONF, us.JOURNALD_LEGACY_LIMITS,
                     us.JOURNALD_TUNING_DST, us.config.DATA_DIR,
                     us._run, us._journald_effective_values,
                     us._migrate_journald_legacy)
        self.d = os.path.join(self.tmp, "journald.conf.d")
        os.makedirs(self.d, exist_ok=True)
        us.JOURNALD_MAIN_CONF = os.path.join(self.tmp, "journald.conf")
        us.JOURNALD_LEGACY_LIMITS = os.path.join(self.d, "99-a7z-limits.conf")
        us.JOURNALD_TUNING_DST = os.path.join(self.d, "99-a7z-tuning.conf")
        us.config.DATA_DIR = os.path.join(self.tmp, "data")
        with open(us.JOURNALD_MAIN_CONF, "w") as f:
            f.write("[Journal]\n"
                    "# comment\n"
                    "SystemMaxUse=1G\n"
                    "ForwardToSyslog=no\n")
        with open(us.JOURNALD_LEGACY_LIMITS, "w") as f:
            f.write("[Journal]\nSystemMaxUse=600M\nSystemMaxFileSize=64M\n"
                    "MaxRetentionSec=30day\n")

    def tearDown(self):
        (us.JOURNALD_MAIN_CONF, us.JOURNALD_LEGACY_LIMITS,
         us.JOURNALD_TUNING_DST, us.config.DATA_DIR,
         us._run, us._journald_effective_values,
         us._migrate_journald_legacy) = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_migrate_comments_and_backs_up(self):
        changed, msg, backups = us._migrate_journald_legacy()
        self.assertTrue(changed, msg)
        self.assertEqual(len(backups), 2)
        main = open(us.JOURNALD_MAIN_CONF).read()
        self.assertIn("# [v0.3.1.102 已迁移到 99-a7z-tuning.conf] SystemMaxUse=1G",
                      main)
        self.assertIn("ForwardToSyslog=no", main, "未知键必须保留")
        self.assertFalse(os.path.exists(us.JOURNALD_LEGACY_LIMITS),
                         "旧 limits drop-in 应移入备份后删除")
        self.assertEqual(len(os.listdir(os.path.dirname(backups[0][1]))), 2)

    def test_migrate_idempotent(self):
        us._migrate_journald_legacy()
        changed, msg, backups = us._migrate_journald_legacy()
        self.assertFalse(changed)
        self.assertEqual(msg, "")
        self.assertEqual(backups, [])

    def test_unknown_key_refused(self):
        with open(us.JOURNALD_LEGACY_LIMITS, "w") as f:
            f.write("[Journal]\nSystemMaxUse=600M\nStorage=persistent\n")
        before = open(us.JOURNALD_MAIN_CONF).read()
        changed, msg, backups = us._migrate_journald_legacy()
        self.assertFalse(changed)
        self.assertIn("拒绝迁移", msg)
        self.assertTrue(os.path.exists(us.JOURNALD_LEGACY_LIMITS))
        self.assertEqual(open(us.JOURNALD_MAIN_CONF).read(), before)

    def test_ensure_rolls_back_on_bad_effective(self):
        calls = []
        us._run = lambda args, timeout=30: (calls.append(args) or (0, "", ""))
        us._journald_effective_values = lambda: {
            "SyncIntervalSec": "30s", "SystemMaxFileSize": "16M",
            "SystemMaxUse": "1G"}
        ok, msg = us._ensure_journald_tuning()
        self.assertIs(ok, False)
        self.assertIn("已回滚", msg)
        main = open(us.JOURNALD_MAIN_CONF).read()
        self.assertIn("\nSystemMaxUse=1G\n", main, "校验失败必须恢复主配置原文")
        self.assertTrue(os.path.exists(us.JOURNALD_LEGACY_LIMITS),
                        "校验失败必须恢复 limits drop-in")
        self.assertFalse(os.path.exists(us.JOURNALD_TUNING_DST),
                         "新建的 tuning drop-in 也应回滚")
        self.assertTrue(any("restart" in c for c in calls))

    def test_ensure_success(self):
        calls = []
        us._run = lambda args, timeout=30: (calls.append(args) or (0, "", ""))
        us._journald_effective_values = lambda: {
            "SyncIntervalSec": "30s", "SystemMaxFileSize": "16M",
            "SystemMaxUse": "600M", "MaxRetentionSec": "30day"}
        ok, msg = us._ensure_journald_tuning()
        self.assertIs(ok, True, msg)
        self.assertTrue(os.path.isfile(us.JOURNALD_TUNING_DST))
        self.assertEqual(sum(1 for c in calls if "restart" in c), 1)
        ok2, _ = us._ensure_journald_tuning()
        self.assertIsNone(ok2, "第二次应幂等返回 None")
        self.assertEqual(sum(1 for c in calls if "restart" in c), 1,
                         "幂等轮不得再重启 journald")

    def test_ensure_rollback_when_restart_raises(self):
        """重启命令抛异常（如 TimeoutExpired）也必须回滚三处文件。"""
        def fake_run(args, timeout=30):
            if "restart" in args:
                raise RuntimeError("timeout")
            return (0, "", "")
        us._run = fake_run
        us._journald_effective_values = lambda: {
            "SyncIntervalSec": "30s", "SystemMaxFileSize": "16M",
            "SystemMaxUse": "600M", "MaxRetentionSec": "30day"}
        ok, msg = us._ensure_journald_tuning()
        self.assertIs(ok, False)
        self.assertIn("已回滚", msg)
        self.assertIn("\nSystemMaxUse=1G\n", open(us.JOURNALD_MAIN_CONF).read())
        self.assertTrue(os.path.exists(us.JOURNALD_LEGACY_LIMITS))
        self.assertFalse(os.path.exists(us.JOURNALD_TUNING_DST))

    def test_migration_oserror_is_reported_failure(self):
        """_migrate 返回失败文本（非「拒绝迁移」）也必须判失败，不进入成功分支。"""
        us._run = lambda args, timeout=30: (0, "", "")
        us._journald_effective_values = lambda: {
            "SyncIntervalSec": "30s", "SystemMaxFileSize": "16M",
            "SystemMaxUse": "600M", "MaxRetentionSec": "30day"}
        us._migrate_journald_legacy = lambda: (False, "journald 配置收敛失败: EIO", [])
        ok, msg = us._ensure_journald_tuning()
        self.assertIs(ok, False)
        self.assertIn("收敛失败", msg)
        self.assertFalse(os.path.exists(us.JOURNALD_TUNING_DST),
                         "失败时新建 tuning 也必须回滚")


if __name__ == "__main__":
    unittest.main(verbosity=2)

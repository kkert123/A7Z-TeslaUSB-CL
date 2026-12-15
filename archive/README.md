# archive/ — 已退役文件存档（不在生产环境使用）

本目录只保存已失效/被替代的历史脚本与配置，**不会随发布包分发**，也不被任何代码引用。

| 文件 | 退役版本 | 替代方案 |
|---|---|---|
| `ops/journald-limit.sh` | v0.3.1.102（M171） | `upgrade_service._ensure_journald_tuning()` 写唯一权威 drop-in `/etc/systemd/journald.conf.d/99-a7z-tuning.conf`（SyncIntervalSec=30s / SystemMaxFileSize=16M / SystemMaxUse=600M）；旧脚本会改主配置并留下重复键 |
| `deploy/teslausb-logrotate.conf` | v0.3.1.102（M171） | 设备未安装 logrotate 包，该配置从未生效；实际轮转由 `utils/log_rotator.py` + `services/teslausb-logrotate.timer` 按天切分 + 延迟压缩 |

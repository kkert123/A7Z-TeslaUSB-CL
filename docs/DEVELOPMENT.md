# A7Z TeslaUSB 开发手册

> 最后更新: 2026-12-12（v0.3.1.100，发布包 129 文件）
> 教训全量在 `reference/教训索引.md`；本文只放「每天要用到的」。

---

## 开发流程

### 日常小改（不进发布包，直接上机）

```bash
python deploy_manager.py deploy -f file1.py,file2.py -m "描述" -y
python deploy_manager.py rollback v{N}
```

### 正式发版（8 步，一步不能跳）

详见 `.workbuddy/skills/a7z-release/SKILL.md` 与 `how-to/发布新版本.md`。硬顺序：

```text
bump config.py → 回归 → 语法 → 模拟 → easy-code-review + 独立交叉审查
→ commit + push → build_release.py → ssh-keygen -Y sign
→ _releaseNN.py（闸门：本地包 sha256 == 脚本声明 + 签名真验）
→ _verify_release.py v<tag>（10 项全 PASS 才算发完）
```

- **顺序铁律（M158）**：`commit + push` 必须在**构建之前**，包必须能从 tag 复现。旧的 "build → commit" 作废。
- **签名坑（M161）**：先用 `mv` 把旧 `.sig` 挪走，否则 `ssh-keygen -Y sign` **静默不覆盖**。

### 部署到设备后的唯一判据（M106）

7 个常驻进程必须全部指向新版本目录：

```bash
for p in $(pgrep -f python3); do readlink /proc/$p/cwd; done
```

**不要**只看 `readlink /opt/radxa_data/teslausb` 或 `APP_VERSION`——会被"未重启的旧进程"骗过。

---

## 文件管理

- 新增 / 改名文件必须进 `deploy_manager.py` 的 `Config.MANAGED_FILES`（**当前 129 项**）。这是**唯一来源**：`build_release.py` 用正则从这段文本解析；`deploy.sh`、`upload_to_a7z.py` 里的副本**已落后**，不要以它们为准。
- **改名禁用 `git rm`**（本机会连父目录一起删）：用 `git add 新路径` + `git add 旧路径`，git 才会记成 rename。
- 部署自动完成：备份远程 → 上传 → SHA256 校验 → 版本记录 → 重启服务。
- 提交**禁用 `git add -A`**，只按文件名显式 add。

---

## 关键模块速查

| 模块 | 职责 |
|------|------|
| `utils/thumbnail_decision.py` | 缩略图缓存有效性判断（唯一决策中心） |
| `utils/mvhd_timestamp.py` | MP4 mvhd atom 时间戳提取（修正 Tesla 时钟偏差） |
| `utils/log_rotator.py` | 日志轮转（systemd timer 每日触发） |
| `utils/app_helpers.py` | SSE 广播器、仪表盘状态采集、预览队列管理 |
| `routes/system_routes.py` | SSE 端点、系统 API |
| `routes/misc_routes.py` | 日志 API、缩略图服务、历史日志查询 |
| `routes/video_routes.py` | 视频列表 / 事件管理（含 mvhd 时钟修正） |
| `bg_preview_generator.py` | 后台缩略图生成器（CPU 自适应） |
| `gif_service.py` | GIF 时光机合成 |
| `video_service.py` | 视频扫描、MP4 验证、缩略图路径 |
| `upgrade_service.py` | 升级 / 回滚 / 用户数据搬运（`_save/_restore_user_data` 已 5 元组，含根 `config.json`） |
| `hardware_watchdog.py` | 硬件看门狗 + 网络致命判据（M147）；**禁止 `systemctl restart`**，改码只能整机重启生效（M107） |
| `recovery_ladder.py` | **随包部署的自检套件**（35 项）。`--check` 只读不改状态；不带参数会注入故障到临时目录 |
| `guard_client.py` | A 端 ↔ B 端（guardian-b）通信，含按车态的离线窗口 |
| `utils/notified_ledger.py` | **已通知账本**（哨兵事件去重的唯一数据源）。真 FIFO（按事件时间戳）+ `flock` + 写后回读校验。JSON 细节只在 `_read_raw/_write_raw`，**换 SQLite 只改这两处** |
| `ops/check_notified_ledger.py` | 账本健康检查（只读）：升序 / 覆盖度 / **复发检测**。`--hours 24` 三项全 OK 才算正常 |

---

## 常见陷阱

1. **SSE 广播**：必须用 `put_nowait()` 或 `put(timeout=N)`，禁止 `put(block=True)`。
2. **`except: pass`**：后台循环至少留一条错误日志。
3. **缩略图修改**：3 个入口点都要改（`serve_thumbnail` / `_scan_missing` / `bg_preview`）。
4. **异步 JS**：`finally` 会在 `setTimeout` 回调完成前就执行。
5. **Format 后 fstab**：必须更新 UUID，否则启动进 emergency mode；**nvme 各行必须带 `nofail`**。
6. **新增 Python 文件**：要加入 `MANAGED_FILES` 白名单。
7. **排查顺序（M115）**：用户点名某台设备 / 某个系统时，**先在它上面取证**；断言「不是这台」必须四证齐全（代码全盘零命中 + 相关端点 404 + 日志零命中 + 进程/端口清单无对应服务）。
8. **多进程共享状态文件（M114）**：写必须原子（`mkstemp` + `os.replace`，tmp 名**不能用 pid**）；读必须假设可能读到坏内容，能隔离留证后自愈。
9. **一个 `try` 只包一个外部 import（M162）**：`import a, b, c` 放在同一个 `try` 里，一个模块不存在会把另外两个一起打成 `None`；删参数必须全文搜调用点——**位置传参少一个会静默错位**，不报错、功能全乱。
10. **有副作用的写 / 删不能放进会被多次调用的读函数（M162）**：`_net_state()` 一轮被调两次，把 `os.unlink` 放进去 → 迁移值 100% 丢。迁移 / 接管必须**当场落盘**，旧文件留作兜底。
11. **问「目录落在哪块盘」用 `df -h <path>`，不要用 `findmnt <子目录>`（M164）**：`findmnt` 只把参数当挂载点，传子目录恒返回空且不报错——与"命令没跑成"无法区分。`findmnt -T <path>` 才会回溯。Debian 11 的 `lsblk` 也不认 `MOUNTPOINTS`（复数是 2.37+），要用 `MOUNTPOINT`。
12. **要搬 / 要装的清单必须从系统现取，不能拿记忆里的数字反推（M165）**：本机单元是 **25 个 `teslausb-*` + 4 个 `wifi-*`**，而"7 个"只是常驻进程数。漏一个的症状是**装完起不来且无任何报错**（单元不存在 = 没人启动它，不是启动失败）。
13. **「集合 + 数量上限」不能当 FIFO 用（M153）**：`ids = list(set(x))[-N:]` 切掉的是**随机**一条，不是最老的。被挤掉的若还在对账窗口内 → 下轮判它"遗漏"→ 再补发 → 再挤掉，形成自我维持循环（实测同一事件单日补发 14 次、累计 29 次）。记账类写入必须三件套：**排他锁 + 写后回读校验 + 失败记 ERROR**；上限要远大于窗口内活跃条目数（3 天窗口 60 条 vs 上限 20000）。自查：`sudo python3 ops/check_notified_ledger.py --hours 24`。
14. **诊断日志要能回答「为什么」而不是「有多少」（M153）**：`发现 N 个遗漏` 无法定位；要打到 `对账判定遗漏: <id> (事件年龄 Xh, 账本条数 N, 本轮候选 M, 已在队列 bool)` 这一粒度，否则下次复发还要从头查一遍。

---

## 磁盘与系统层（迁移 / 换卡 / 重装必读）

| 位置 | 内容 | 重刷影响 |
|---|---|---|
| `mmcblk0p1` 16M | `/config` 启动链 | 随镜像重建 |
| `mmcblk0p2` 300M | boot（未挂载，extlinux 由 U-Boot 直读） | 随镜像重建 |
| `mmcblk0p3` 28.5G | `/`：**`/opt/radxa_data`、`config/`、`data/` 全在这** | **必丢，先备份** |
| `nvme0n1p2` 200G | `/mnt/teslacam`（已用约 125G） | 不碰 |
| `nvme0n1p3~p5` | music / lightshow / boombox | 不碰 |

- **系统层不在任何发布包里**，换机必须手工搬：`/etc/systemd/system/` 的 **29 个单元**（清单见 `reference/服务清单.md`）、`/etc/sudoers.d/` 的 **6 个**、`/etc/systemd/journald.conf.d/`、`/etc/udev/rules.d/99-usb-gadget.rules`、`/etc/NetworkManager/system-connections/`。
- **Debian 11 已 EOL（2026-08-31）**，唯一延续路线是重刷 R9（trixie + 6.6.98），**不是升级**。评估与执行计划见 `how-to/迁移到R9-trixie-影响评估与修复方案-20261210.md`。
- **R9 没有系统快照功能**（ext4 单根分区、`rsetup` 无备份/回滚）。回退靠**换卡**，不靠 btrfs。

---

## A7Z 连接信息

- Tailscale: `100.116.18.42`（**换卡后会变**：新系统 = 新 machine key = 新节点）
- SSH: `radxa@100.116.18.42`，**口令不写在文档里**（M150：明文密码曾进过公开仓库，已全局清理；轮换后由维护者单独保管）
- sudo：自动化走 `echo <pw> | sudo -S`，或 `/etc/sudoers.d/` 里的 NOPASSWD 白名单（**口令变更会导致整条自动化链静默失效**，改密码后必须同步）
- TeslaCam: `/mnt/teslacam/TeslaCam/{SentryClips,SavedClips,RecentClips}`
- 缩略图: `/opt/radxa_data/teslausb/static/thumbnails/`
- 日志: `/var/log/teslausb*.log` + `journalctl -u teslausb-*`

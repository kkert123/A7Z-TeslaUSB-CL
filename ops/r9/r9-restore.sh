#!/bin/bash
# =============================================================================
# r9-restore.sh — R9 上完整恢复系统层 + 配置 + 数据（以 root 运行，需已联网）
# =============================================================================
# 前置：r9-bootstrap.sh 已跑完；备份包已由 r9-transfer.sh push 到 /opt/r9-backup
#
# 本脚本做 8 件事：
#   1. 校验备份包完整性
#   2. 恢复系统层 /etc（单元、drop-in、sudoers、journald drop-in、udev、NM、cron、samba…）
#   3. 恢复程序层 /opt/radxa_data（程序 + 配置凭据 + 运行态数据 + 设备脚本）
#   4. 恢复两套预览/缩略图缓存
#   5. fstab：只合并 nvme 相关行（加 nofail），TF 卡的行保留 R9 自带
#   6. kernel cmdline：**只追加** watchdog.stop_on_reboot=0（绝不覆盖 R9 的 root UUID）
#   7. 装单元 → daemon-reload → enable 21 个 → start
#   8. 验收回读 + reboot 复验提示
#
# 关键设计（v2 修订，2026-12-16 静态审查后）：
#   ■ /etc/kernel/cmdline 绝不整份还原：R5 的 cmdline 里 root=UUID=2dda451c…，
#     而 u-boot-update 会读它并把 root= 写进 extlinux 的 append 行
#     （实测 /usr/sbin/u-boot-update 第 108-113 行）。R9 的 root UUID 不同 →
#     整份覆盖 = **开不了机（找不到 root 设备）**。解包时直接 --exclude 掉它。
#   ■ root UUID 一律从**实际根分区** blkid 取，不信任任何镜像/备份里的字面量。
#   ■ /etc/systemd/journald.conf 也排除：R5 那份只有 [Journal] 段（全默认），
#     真正的调优在 journald.conf.d/99-a7z-tuning.conf（那份会恢复）。
#   ■ /etc/apt/sources.list.d/tailscale.list 排除：R5 那份指向 bullseye，
#     覆盖 R9 会把 bullseye 源混进 trixie 系统。bootstrap 已写好 trixie 版。
#   ■ 备份里写死的 wlan0 全部按 R9 实测接口名改写：
#     wait-wlan-ip.sh（tailscaled 的 ExecStartPre）、a7z-local-route.sh（IFACE=）、
#     11 个 nmconnection（interface-name=）。不改 → Tailscale 启动竞态复现 → 设备失联。
#   ■ udev 里的旧 UDC 名（6a00000.xhci2-controller）按 R9 实测 UDC 改写。
# =============================================================================
set -uo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/r9-backup}"
APP_VER="${APP_VER:-teslausb-v0.3.1.104}"
RADXA_DATA=/opt/radxa_data
EXPECT_IP="${EXPECT_IP:-100.116.18.42}"
DO_REBOOT="${DO_REBOOT:-0}"

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[1;33m'; NC=$'\033[0m'
say()  { echo "${GRN}[*]${NC} $*"; }
warn() { echo "${YEL}[!]${NC} $*"; }
err()  { echo "${RED}[x]${NC} $*" >&2; }
die()  { err "$*"; exit 1; }
step() { echo; echo "${YEL}===== $* =====${NC}"; }

[[ "$(id -u)" == "0" ]] || die "必须 root 运行"
[[ -d "$BACKUP_DIR" ]] || die "备份目录不存在：$BACKUP_DIR"

# 运行时确实要用的单元（生产实测：12 个 enabled 服务 + 9 个 timer = 21）
ENABLE_LIST=(
  teslausb-bgpreview.service teslausb-boot-notify.service teslausb-fan.service
  teslausb-io-tune.service teslausb-journald-heal.service teslausb-kernel-log.service
  teslausb-mode.service teslausb-sentry.service teslausb-shutdown-trace.service
  teslausb-usb-guard.service teslausb-watchdog.service teslausb-web.service
  teslausb-fsck.timer teslausb-journald-prune.timer teslausb-logrotate.timer
  teslausb-notify-retry.timer teslausb-remount.timer teslausb-rtc-sync.timer
  teslausb-sync.timer wifi-full-check.timer wifi-quick-check.timer
)

# =============================================================================
# 通用：探测无线接口名 + 实际 UDC 名
# =============================================================================
detect_wifi_if() {
  local dev
  dev=$(nmcli -t -f DEVICE,TYPE device status 2>/dev/null | awk -F: '$2=="wifi"{print $1; exit}')
  if [[ -n "$dev" ]]; then echo "$dev"; return 0; fi
  for d in /sys/class/net/*/wireless; do
    [[ -d "$d" ]] || continue
    basename "$(dirname "$d")"; return 0
  done
  for n in wlan0 wlp2s0 wlp1s0 wl0; do
    [[ -e "/sys/class/net/$n" ]] && { echo "$n"; return 0; }
  done
  echo "wlan0"
}
detect_udc() {
  local u
  u=$(ls /sys/class/udc/ 2>/dev/null | head -1)
  [[ -n "$u" ]] && echo "$u" || echo ""
}

WIFI_IF="$(detect_wifi_if)"
UDC_NAME="$(detect_udc)"
say "无线接口：${WIFI_IF}    UDC：${UDC_NAME:-（无）}"

# =============================================================================
step "1/8 校验备份包"
# =============================================================================
[[ -f "$BACKUP_DIR/manifest.txt" ]] || die "缺 manifest.txt"
fails=0
while IFS=$'\t' read -r f s h n; do
  [[ -f "$BACKUP_DIR/$f" ]] || { err "缺归档 $f"; fails=$((fails+1)); continue; }
  as=$(stat -c%s "$BACKUP_DIR/$f"); ah=$(sha256sum "$BACKUP_DIR/$f" | awk '{print $1}')
  if [[ "$s" == "$as" && "$h" == "$ah" ]]; then
    say "  OK $f ($(du -h "$BACKUP_DIR/$f" | cut -f1), 条目 $n)"
  else
    err "  校验失败 $f (size=$as/$s)"; fails=$((fails+1))
  fi
done < "$BACKUP_DIR/manifest.txt"
[[ $fails -eq 0 ]] || die "备份包校验失败 $fails 项，停止"
say "备份包完整"

# =============================================================================
step "2/8 恢复系统层 /etc"
# =============================================================================
# ---- 先记下 R9 自己的 cmdline（兜底用）-------------------------------------
R9_CMDLINE_ORIG=""
if [[ -f /etc/kernel/cmdline ]]; then
  R9_CMDLINE_ORIG="$(cat /etc/kernel/cmdline)"
  cp -n /etc/kernel/cmdline /etc/kernel/cmdline.r9orig 2>/dev/null || true
  say "已备份 R9 自带 cmdline → /etc/kernel/cmdline.r9orig"
fi

# ---- 解包 L2（排除 3 个会污染 R9 的文件）-----------------------------------
say "解包 L2-system（排除 etc/kernel/cmdline、etc/systemd/journald.conf、etc/apt/sources.list.d/tailscale.list）"
tar xzf "$BACKUP_DIR/L2-system.tar.gz" -C / \
  --exclude='etc/kernel/cmdline' \
  --exclude='etc/systemd/journald.conf' \
  --exclude='etc/apt/sources.list.d/tailscale.list' \
  || die "L2 解包失败"

# ---- tailscale 源改回 trixie（R5 那份被排除，这里兜底修一次）--------------
if [[ -f /etc/apt/sources.list.d/tailscale.list ]]; then
  if grep -qE "bullseye|bookworm" /etc/apt/sources.list.d/tailscale.list; then
    sed -i 's| bullseye | trixie |g; s| bookworm | trixie |g' /etc/apt/sources.list.d/tailscale.list
    say "tailscale.list 已改回 trixie"
  else
    say "tailscale.list 已是 trixie"
  fi
fi

# ---- systemd ---------------------------------------------------------------
systemctl daemon-reload
# ⚠️ 判据必须用 `find -type f`：`ls | grep -cE '^teslausb-'` 会把 5 个
#    *.service.d drop-in **目录**也数进去 → 得 31 而不是 26（评估文档就栽在这）。
n=$(find /etc/systemd/system -maxdepth 1 -type f -name 'teslausb-*' | wc -l)
w=$(find /etc/systemd/system -maxdepth 1 -type f -name 'wifi-*' | wc -l)
d=$(find /etc/systemd/system -maxdepth 1 -type d -name '*.service.d' | wc -l)
say "单元文件：teslausb-* = $n（期望 26）  wifi-* = $w（期望 4）  drop-in 目录 = $d（期望 8）"
if [[ "$n" -ne 26 || "$w" -ne 4 ]]; then
  warn "单元数量与预期不符 —— 逐个列出看缺什么："
  find /etc/systemd/system -maxdepth 1 -type f \( -name 'teslausb-*' -o -name 'wifi-*' \) -printf '    %f\n' | sort | sed 's/^/    /'
fi

# ---- 用户（必须在 visudo 之前建好，否则 sudoers 里 teslausb 判为未知用户）----
if ! id radxa >/dev/null 2>&1; then
  useradd -m -s /bin/bash -G sudo,audio,video,plugdev radxa && say "已建 radxa 用户"
else
  say "radxa 用户已存在（uid $(id -u radxa)）"
fi
if ! id teslausb >/dev/null 2>&1; then
  if getent passwd 1002 >/dev/null 2>&1; then
    useradd -u 1003 -M -s /usr/sbin/nologin teslausb && say "已建 teslausb 用户 (uid 1003，1002 被占)"
  else
    useradd -u 1002 -M -s /usr/sbin/nologin teslausb && say "已建 teslausb 用户 (uid 1002)"
  fi
else
  say "teslausb 用户已存在（uid $(id -u teslausb)）"
fi
echo 'radxa:radxa' | chpasswd && say "radxa 口令已设为 radxa"

# ---- sudoers：语法错就隔离，绝不因为它 abort 整个恢复 ----------------------
say "检查 sudoers 语法"
sudo_out=$(visudo -c 2>&1); sudo_rc=$?
if [[ $sudo_rc -eq 0 ]]; then
  say "sudoers 语法 OK"
  echo "$sudo_out" | grep -iE "unknown user|warning" | head -5 | sed 's/^/    /'
else
  err "sudoers 语法错误 —— 把有问题的文件隔离为 .disabled 后继续"
  echo "$sudo_out" | tail -8 | sed 's/^/    /'
  for f in /etc/sudoers.d/*; do
    [[ -f "$f" ]] || continue
    if ! visudo -c -f "$f" >/dev/null 2>&1; then
      mv "$f" "$f.disabled" && warn "  已隔离 $f → $f.disabled"
    fi
  done
  visudo -c >/dev/null 2>&1 && say "隔离后 sudoers 恢复为合法" || warn "仍有 sudoers 问题，请人工检查"
fi

# ---- journald 回读 --------------------------------------------------------
if command -v systemd-analyze >/dev/null; then
  say "journald 生效配置："
  systemd-analyze cat-config systemd/journald.conf 2>/dev/null \
    | grep -E 'SystemMaxUse|SystemMaxFileSize|SyncIntervalSec|MaxRetentionSec' | sed 's/^/    /'
fi

# ---- udev：按 R9 实测 UDC 改写旧规则 ---------------------------------------
if [[ -n "$UDC_NAME" ]]; then
  if [[ -f /etc/udev/rules.d/99-usb-gadget.rules ]] \
     && grep -q "6a00000.xhci2-controller" /etc/udev/rules.d/99-usb-gadget.rules; then
    sed -i "s/6a00000\.xhci2-controller/${UDC_NAME}/g" /etc/udev/rules.d/99-usb-gadget.rules
    say "99-usb-gadget.rules 的旧 UDC 名已改写为 ${UDC_NAME}"
  fi
else
  warn "没有探测到 UDC —— 99-usb-gadget.rules 保持原样（可能写死旧名）"
fi
udevadm control --reload-rules 2>/dev/null && udevadm trigger 2>/dev/null
say "udev 规则已重载"

# ---- 把备份里写死的 wlan0 改写成 R9 实测接口名 ----------------------------
say "把写死的 wlan0 改写为 ${WIFI_IF}"
changed=0
# a) nmconnection
for f in /etc/NetworkManager/system-connections/*.nmconnection; do
  [[ -f "$f" ]] || continue
  if grep -q '^interface-name=wlan0$' "$f" 2>/dev/null; then
    sed -i "s/^interface-name=wlan0$/interface-name=${WIFI_IF}/" "$f"
    changed=$((changed+1))
  fi
done
# b) wait-wlan-ip.sh（tailscaled 的 ExecStartPre，功能代码写死了 wlan0）
if [[ -f /usr/local/bin/wait-wlan-ip.sh ]]; then
  if grep -qE 'ip link show wlan0|addr show wlan0' /usr/local/bin/wait-wlan-ip.sh; then
    sed -i "s/ip link show wlan0/ip link show ${WIFI_IF}/; s/addr show wlan0/addr show ${WIFI_IF}/" \
      /usr/local/bin/wait-wlan-ip.sh
    chmod 755 /usr/local/bin/wait-wlan-ip.sh
    changed=$((changed+1))
    say "  wait-wlan-ip.sh 的接口名已改写"
  fi
fi
# c) a7z-local-route.sh 的 IFACE=
if [[ -f /usr/local/sbin/a7z-local-route.sh ]]; then
  if grep -q '^IFACE=wlan0$' /usr/local/sbin/a7z-local-route.sh; then
    sed -i "s/^IFACE=wlan0$/IFACE=${WIFI_IF}/" /usr/local/sbin/a7z-local-route.sh
    chmod 755 /usr/local/sbin/a7z-local-route.sh
    changed=$((changed+1))
    say "  a7z-local-route.sh 的 IFACE 已改写"
  fi
fi
say "  共改写 $changed 处"

# ---- NetworkManager：只 reload profile，不重启 NM（M53 禁忌）---------------
if command -v nmcli >/dev/null; then
  nmcli connection reload 2>/dev/null && say "NM profile 已 reload（未重启 NetworkManager）"
  nmcli -t -f NAME,TYPE,DEVICE connection show 2>/dev/null | head -20 | sed 's/^/    /'
fi

# ---- tailscale 状态（幂等；bootstrap 已恢复过一次）------------------------
if [[ -f /var/lib/tailscale/tailscaled.state ]]; then
  chown root:root /var/lib/tailscale/tailscaled.state; chmod 600 /var/lib/tailscale/tailscaled.state
  systemctl restart tailscaled 2>/dev/null
fi

# ---- samba ----------------------------------------------------------------
if [[ -f /etc/samba/smb.conf ]]; then
  if command -v testparm >/dev/null; then
    if testparm -s /etc/samba/smb.conf >/dev/null 2>&1; then
      say "samba smb.conf 语法 OK"
    else
      warn "samba smb.conf 语法有问题 —— 保留原文件，出问题再手工修"
      testparm -s /etc/samba/smb.conf 2>&1 | tail -5 | sed 's/^/    /'
    fi
  fi
fi
if [[ -d /var/lib/samba/private ]]; then
  chmod 700 /var/lib/samba/private 2>/dev/null
  if command -v pdbedit >/dev/null; then
    if pdbedit -L 2>/dev/null | grep -q '^teslausb:'; then
      say "samba 账号 teslausb 已就绪（私库还原成功）"
    else
      warn "samba 私库还原后仍无 teslausb 账号 —— trixie 的 tdb 格式可能不兼容，需手工 smbpasswd -a teslausb"
    fi
  fi
fi

# ---- fan-auto：决策移除 ----------------------------------------------------
rm -f /etc/systemd/system/fan-auto.service /usr/local/bin/fan-auto.sh
systemctl disable fan-auto.service >/dev/null 2>&1
say "fan-auto 已移除（只保留 teslausb-fan）"

# =============================================================================
step "3/8 恢复程序层 $RADXA_DATA"
# =============================================================================
# ⚠️ 全新 R9 上 /opt/radxa_data 不存在 —— 不建目录直接解包会失败。
mkdir -p "$RADXA_DATA" || die "建不了 $RADXA_DATA"
say "解包 L1-core（排除 vmanual-upload/venv：里面是软链指向 python3.9，R9 上是 python3.13，无意义）"
tar xzf "$BACKUP_DIR/L1-core.tar.gz" -C "$RADXA_DATA" \
  --exclude='teslausb-vmanual-upload/venv' || die "L1-core 解包失败"

# 软链：当前版本 + gadget 脚本
ln -sfn "$RADXA_DATA/$APP_VER" "$RADXA_DATA/teslausb"
ln -sfn "$RADXA_DATA/teslausb/usb_gadget_init.sh" "$RADXA_DATA/usb_gadget_init.sh"
say "软链：teslausb → $APP_VER；usb_gadget_init.sh → teslausb/"

# 权限：config 是凭据 → root:root + 0600（所有 teslausb 服务都以 root 运行，安全无副作用）
chown -R root:root "$RADXA_DATA/$APP_VER/config" 2>/dev/null
find "$RADXA_DATA/$APP_VER/config" -type f -exec chmod 600 {} + 2>/dev/null
# data 目录**不 chown**：保留 tar 里的原属主（radxa:radxa），与 R5 一致
chmod 755 "$RADXA_DATA"/present_usb.sh "$RADXA_DATA"/edit_usb.sh "$RADXA_DATA"/fsck_check.sh \
      "$RADXA_DATA"/io_tuning.sh "$RADXA_DATA"/tesla_sync.sh "$RADXA_DATA"/wifi_smart_switch.sh 2>/dev/null
chmod 777 "$RADXA_DATA" 2>/dev/null
say "程序层恢复完成：$(ls -1 $RADXA_DATA | wc -l) 个顶层条目，$RADXA_DATA 权限 777（与 R5 一致）"

# =============================================================================
step "4/8 恢复两套预览/缩略图缓存"
# =============================================================================
mkdir -p /opt
if [[ -f "$BACKUP_DIR/L1-caches.tar.gz" ]]; then
  say "解包 L1-caches（约 1.1 GB）"
  tar xzf "$BACKUP_DIR/L1-caches.tar.gz" -C / || warn "L1-caches 解包失败（缓存可重建，不致命）"
fi
mkdir -p /opt/teslausb-web/static/thumbnails /opt/radxa_data/shared/thumbnails
say "shared/thumbnails 文件数：$(ls -1 /opt/radxa_data/shared/thumbnails 2>/dev/null | wc -l)"
say "teslausb-web/data/previews 文件数：$(ls -1 /opt/teslausb-web/data/previews 2>/dev/null | wc -l)"
say "static/thumbnails 软链：$(readlink "$RADXA_DATA/$APP_VER/static/thumbnails" 2>/dev/null)"

# =============================================================================
step "5/8 合并 fstab（只补 nvme 行，加 nofail）"
# =============================================================================
say "--- R9 自带 fstab ---"; grep -vE '^\s*#|^\s*$' /etc/fstab | sed 's/^/    /'
say "--- 备份里的 nvme 行 ---"; cat "$BACKUP_DIR/fstab.nvme" | sed 's/^/    /'

for m in /mnt/music /mnt/lightshow /mnt/boombox /mnt/teslacam; do
  mkdir -p "$m"
done
added=0
while IFS= read -r line; do
  [[ -n "$line" ]] || continue
  uuid=$(echo "$line" | awk '{print $1}')
  mp=$(echo "$line" | awk '{print $2}')
  # nvme 没参与重刷 → UUID 应当仍能对上；对不上要报出来
  if blkid 2>/dev/null | grep -qi "UUID=\"${uuid#UUID=}\""; then
    say "  UUID $uuid 在当前设备上存在"
  else
    warn "  UUID $uuid 在当前设备上找不到（nvme 没插好？）"
  fi
  if grep -q "^${uuid} " /etc/fstab 2>/dev/null; then
    say "  已存在，跳过：$mp"
    continue
  fi
  if [[ "$mp" == /*mnt/* ]]; then
    # 去掉已废弃的 utf8 参数，加 nofail
    newline=$(echo "$line" | sed 's/,utf8//' | sed 's| exfat | exfat nofail, |')
  else
    newline="$line"
  fi
  echo "$newline" >> /etc/fstab
  say "  已追加：$newline"
  added=$((added+1))
done < "$BACKUP_DIR/fstab.nvme"
say "共追加 $added 行"
say "--- 合并后 fstab ---"; grep -vE '^\s*#|^\s*$' /etc/fstab | sed 's/^/    /'

# =============================================================================
step "6/8 kernel cmdline（只追加，绝不整份覆盖）"
# =============================================================================
# ★ 关键：root UUID 一律从**实际根分区**取，不信任镜像或备份里的字面量。
ROOT_DEV=$(findmnt -no SOURCE --target / 2>/dev/null)
ROOT_UUID=$(blkid -s UUID -o value "$ROOT_DEV" 2>/dev/null)
[[ -n "$ROOT_UUID" ]] || die "取不到根分区 UUID（$ROOT_DEV）—— 无法保证引导参数正确，停止"
say "实际根分区：$ROOT_DEV  UUID=$ROOT_UUID"

# 基底 cmdline：优先用 R9 自带的；没有就从 extlinux 的 append 行反推
base_cmdline=""
if [[ -n "$R9_CMDLINE_ORIG" ]]; then
  base_cmdline="$R9_CMDLINE_ORIG"
  say "基底用 R9 自带 /etc/kernel/cmdline"
else
  base_cmdline=$(grep -m1 -E '^[[:space:]]*append ' /boot/extlinux/extlinux.conf 2>/dev/null | sed 's/^[[:space:]]*append[[:space:]]*//')
  say "R9 没有 /etc/kernel/cmdline —— 基底取自 extlinux 的 append 行"
fi
[[ -n "$base_cmdline" ]] || die "拿不到基底 cmdline，停止（乱写会开不了机）"

# 剥掉旧的 root=（R5 的 UUID 绝不能留），用实测 UUID 重建
new_cmdline=$(echo "$base_cmdline" | tr ' ' '\n' | grep -v '^root=' | grep -v '^$' | tr '\n' ' ' || true)
new_cmdline="root=UUID=${ROOT_UUID} ${new_cmdline}"
# 去重（保持首次出现）
new_cmdline=$(echo "$new_cmdline" | tr ' ' '\n' | awk '!seen[$0]++' | tr '\n' ' ')
new_cmdline=$(echo "$new_cmdline" | sed 's/[[:space:]]*$//')

if echo "$new_cmdline" | grep -q "watchdog.stop_on_reboot=0"; then
  say "cmdline 已含 watchdog.stop_on_reboot=0"
else
  new_cmdline="$new_cmdline watchdog.stop_on_reboot=0"
  say "已追加 watchdog.stop_on_reboot=0"
fi
say "新 cmdline：$new_cmdline"

# ⚠️ 写盘前自检：root= 必须在，且只有一个
root_count=$(echo "$new_cmdline" | tr ' ' '\n' | grep -c '^root=')
[[ "$root_count" -eq 1 ]] || die "新 cmdline 里 root= 出现 $root_count 次 —— 拒绝写入（会开不了机）"
echo "$new_cmdline" | grep -q "root=UUID=${ROOT_UUID}" || die "新 cmdline 的 root 与实际 UUID 不符 —— 拒绝写入"

echo "$new_cmdline" > /etc/kernel/cmdline
say "已写入 /etc/kernel/cmdline"

if command -v u-boot-update >/dev/null; then
  say "执行 u-boot-update"
  u-boot-update 2>&1 | tail -3
  l=$(grep -c "^label " /boot/extlinux/extlinux.conf 2>/dev/null || echo 0)
  n=$(grep -c "watchdog.stop_on_reboot=0" /boot/extlinux/extlinux.conf 2>/dev/null || echo 0)
  r=$(grep -c "root=UUID=${ROOT_UUID}" /boot/extlinux/extlinux.conf 2>/dev/null || echo 0)
  say "extlinux：$l 个 label，含 watchdog 参数 $n 处，含正确 root UUID $r 处"
  [[ "$n" -ge 1 ]] || warn "extlinux 没找到 watchdog.stop_on_reboot=0 —— reboot 路径会失去 16s 硬件兜底"
  [[ "$r" -ge 1 ]] || die "extlinux 里没有正确的 root=UUID=${ROOT_UUID} —— 引导会失败，请用 u-boot-update 手工修"
else
  warn "没有 u-boot-update —— 手工改 extlinux 的每个 append 行"
  sed -i -E "s|root=[^ ]*|root=UUID=${ROOT_UUID}|g" /boot/extlinux/extlinux.conf
  sed -i -E "/^[[:space:]]*append[[:space:]]/ { /watchdog\.stop_on_reboot=0/! s/(.*)\$/\1 watchdog.stop_on_reboot=0/ }" \
    /boot/extlinux/extlinux.conf
  r=$(grep -c "root=UUID=${ROOT_UUID}" /boot/extlinux/extlinux.conf 2>/dev/null || echo 0)
  say "extlinux 手工修补完成，含正确 root UUID $r 处"
  [[ "$r" -ge 1 ]] || die "extlinux 修补后仍找不到正确 root —— 检查 /boot/extlinux/extlinux.conf"
fi

# =============================================================================
step "7/8 装单元并启动"
# =============================================================================
systemctl daemon-reload
for u in "${ENABLE_LIST[@]}"; do
  if systemctl cat "$u" >/dev/null 2>&1; then
    systemctl enable "$u" >/dev/null 2>&1 && say "  enable $u"
  else
    warn "  单元不存在，跳过：$u"
  fi
done
say "启动服务"
for u in "${ENABLE_LIST[@]}"; do
  systemctl start "$u" >/dev/null 2>&1 || warn "  启动失败 $u"
done
sleep 8
for u in teslausb-web teslausb-sentry teslausb-bgpreview teslausb-usb-guard teslausb-kernel-log teslausb-watchdog teslausb-fan; do
  printf '    %-24s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null)"
done

# =============================================================================
step "8/8 验收回读"
# =============================================================================
echo "--- 根分区（扩过容了吗）---"
df -h / | tail -1 | sed 's/^/    /'
echo "--- 单元总数（期望 30）---"
systemctl list-unit-files 'teslausb-*' 'wifi-*' --no-pager 2>/dev/null | tail -1 | sed 's/^/    /'
echo "--- 引导参数（root 必须指向 ${ROOT_UUID}）---"
cat /proc/cmdline 2>/dev/null | sed 's/^/    /'
echo "--- Tailscale（铁律 3：数据面判据）---"
ts_addr=$(ip -4 addr show tailscale0 2>/dev/null | grep -oE 'inet 100\.[0-9.]+' | head -1)
ts_route=$(ip -4 route show table 52 2>/dev/null | grep -c 'dev tailscale0')
echo "    tailscale0 地址 = ${ts_addr:-无}"
echo "    table 52 dev tailscale0 条数 = ${ts_route:-0}"
[[ -n "$ts_addr" ]] && [[ "${ts_route:-0}" -gt 0 ]] \
  && echo "    ✓ Tailscale 数据面正常" \
  || echo "    ✗ Tailscale 数据面未就绪（is-active/status 不可信）"
echo "--- nvme 挂载 ---"
for m in /mnt/music /mnt/lightshow /mnt/boombox /mnt/teslacam; do
  printf '    %-16s %s\n' "$m" "$(findmnt -no SOURCE,FSTYPE,OPTIONS --target "$m" 2>/dev/null | head -1)"
done
echo "--- 风扇 pwm ---"
for h in /sys/class/hwmon/hwmon*; do
  [ -e "$h/pwm1" ] && echo "    $h name=$(cat $h/name 2>/dev/null) pwm1=$(cat $h/pwm1 2>/dev/null)"
done
echo "--- 缩略图目录 ---"
echo "    shared/thumbnails = $(ls -1 /opt/radxa_data/shared/thumbnails 2>/dev/null | wc -l) 个"
echo "    previews           = $(ls -1 /opt/teslausb-web/data/previews 2>/dev/null | wc -l) 个"
echo "--- journald 有 root 记录（M157 判据）---"
journalctl -b -o export 2>/dev/null | grep -c '^_UID=0' | sed 's/^/    _UID=0 条数: /'
echo "--- Web ---"
curl -s -o /dev/null -w "    http://localhost:5000/ -> %{http_code}\n" http://localhost:5000/ 2>/dev/null
echo "--- 磁盘 ---"
df -h / /mnt/teslacam 2>/dev/null | sed 's/^/    /'

cat <<EOF

========================================================================
恢复完成。请做最后两步：

  1) reboot 复验（M173）：
      sudo reboot
    预期 29-35 秒自动恢复。恢复后核对：
      - uname -r                              → 6.6.x-aw2511
      - grep stop_on_reboot /proc/cmdline     → 有 watchdog.stop_on_reboot=0
      - grep 'root=UUID=${ROOT_UUID}' /proc/cmdline → root 指向正确
      - systemctl list-unit-files 'teslausb-*' 'wifi-*' | tail -1 → 30
      - ip -4 addr show tailscale0 | grep inet → 有 100.x
      - readlink /proc/\$(pgrep -f 'app.py' | head -1)/cwd → ${APP_VER}

  2) 回退保险保留 7 天再删（PC 侧）：
      D:\\teslausb\\a7z\\R5\\r9-backup\\        ← 2.1GB 文件级备份
      C:\\Users\\OpenClaw\\Downloads\\radxa-a733_bullseye_cli_r5.output_512.img.xz
                                                  ← R5 官方镜像（二级回退：写卡→扩分区→灌备份）
========================================================================
EOF

if [[ "$DO_REBOOT" == "1" ]]; then
  say "DO_REBOOT=1 → 30 秒后自动重启"
  sleep 30
  systemctl reboot
fi

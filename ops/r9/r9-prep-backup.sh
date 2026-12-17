#!/bin/bash
# =============================================================================
# r9-prep-backup.sh — R5 → R9 迁移：设备侧备份（在 R5 设备上以 root 运行）
# =============================================================================
# 用法：
#   sudo bash r9-prep-backup.sh                 # 备份到 /opt/r9-backup
#   BACKUP_DIR=/mnt/xxx sudo bash r9-prep-backup.sh
#
# 产出（BACKUP_DIR 下）：
#   L1-core.tar.gz       程序 + 真配置(凭据) + 运行态数据 + 设备脚本      ~45 MB
#   L1-caches.tar.gz     两套预览/缩略图缓存（可重建，但省去重生成）      ~1.1 GB
#   L1-archives.tar.gz   手工上传存档 /media/teslausb-backups             ~980 MB
#   L2-system.tar.gz     系统层：单元/drop-in/sudoers/journald/udev/NM/…   ~5 MB
#   fstab.nvme           仅 nvme 相关 fstab 行（TF 卡行由 R9 自带，不备份）
#   tailscaled.state.b64 单行 base64，**供串口粘贴**（保住 100.116.18.42）
#   r5-baseline.txt      R5 基线快照（供 R9 逐项比对）
#   manifest.txt         各归档的 size / sha256 / 条目数（回读校验用）
#
# 设计约定：
#   - 停 7 个服务以保证 db-wal 一致；无论成败都用 trap 恢复服务
#   - 不备份：历史版本目录(.100~.103)、teslausb-bak、data.bak-*、config.bak-*、
#             tim、tdashcam、archive2.tgz、/opt/*.tgz、/var/log、apt 缓存
#   - tar 不解引用软链：teslausb-vX/static/thumbnails -> shared/thumbnails
#     是绝对软链，原样保留
# =============================================================================
set -uo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/r9-backup}"
APP_VER_DIR="${APP_VER_DIR:-/opt/radxa_data/teslausb-v0.3.1.104}"
RADXA_DATA=/opt/radxa_data

# 需要停的服务（与生产实测的 7 个常驻进程一致）
STOP_SERVICES=(
  teslausb-web teslausb-sentry teslausb-bgpreview teslausb-usb-guard
  teslausb-kernel-log teslausb-watchdog teslausb-fan
)

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[1;33m'; NC=$'\033[0m'
say()  { echo "${GRN}[*]${NC} $*"; }
warn() { echo "${YEL}[!]${NC} $*"; }
err()  { echo "${RED}[x]${NC} $*" >&2; }
die()  { err "$*"; exit 1; }

[[ "$(id -u)" == "0" ]] || die "必须 root 运行"
[[ -d "$APP_VER_DIR" ]] || die "找不到 $APP_VER_DIR（用 APP_VER_DIR 指定实际版本目录）"
command -v base64 >/dev/null || die "缺 base64"

# ---------------------------------------------------------------- 空间预检
need_kb=$(df -Pk / | awk 'NR==2{print $4}')
[[ "$need_kb" -gt 5000000 ]] || warn "系统卡可用空间仅 $((need_kb/1024)) MB，L1-caches/L1-archives 可能放不下"

# ---------------------------------------------------------------- 停服务
restore_services() {
  for s in "${STOP_SERVICES[@]}"; do
    systemctl start "$s" >/dev/null 2>&1 && say "已恢复服务 $s"
  done
}
if [[ "$VERIFY_ONLY" == "1" ]]; then
  say "VERIFY_ONLY=1 —— 只做校验，不停服务、不重新打包"
else
  trap 'echo; warn "收尾：恢复服务"; restore_services' EXIT

  say "停服务（保证 db-wal / file_index 一致）"
  for s in "${STOP_SERVICES[@]}"; do
    systemctl stop "$s" >/dev/null 2>&1 && say "  停止 $s" || warn "  停止 $s 失败（继续）"
  done
fi

# ---------------------------------------------------------------- 建目录
if [[ -e "$BACKUP_DIR" ]]; then
  if [[ "$VERIFY_ONLY" == "1" ]]; then
    say "复用已有备份目录 $BACKUP_DIR"
  else
    die "$BACKUP_DIR 已存在。换 BACKUP_DIR 或先手工删除。"
  fi
else
  mkdir -p "$BACKUP_DIR"
fi
cd "$BACKUP_DIR" || die "进不去 $BACKUP_DIR"

if [[ "$VERIFY_ONLY" == "1" ]]; then
  say "跳过打包与采集，直接进入校验"
else

# ---------------------------------------------------------------- 打包函数
# pack <输出名> <说明> <tar 参数...>
pack() {
  local out="$1"; local desc="$2"; shift 2
  say "打包 $out — $desc"
  if ! tar czf "$out" --warning=no-timestamp "$@" 2>pack.err; then
    err "打包失败 $out："; head -5 pack.err; rm -f pack.err; return 1
  fi
  rm -f pack.err
  printf '%-20s %10s  %s\n' "$out" "$(du -h "$out" | cut -f1)" "$desc"
}

# ---------------------------------------------------------------- L1-core
# 程序 + 真配置 + 运行态数据 + 第二数据根 + 不在包内的设备脚本
pack L1-core.tar.gz "程序+配置凭据+运行态数据+设备脚本" \
  -C "$RADXA_DATA" \
    "$(basename "$APP_VER_DIR")" \
    data \
    teslausb-vmanual-upload \
    present_usb.sh edit_usb.sh fsck_check.sh io_tuning.sh tesla_sync.sh wifi_smart_switch.sh

# ---------------------------------------------------------------- L1-caches
# 两套都在用的缓存：shared/thumbnails（主缩略图，代码经 static/thumbnails 软链访问）
#                    teslausb-web/data/previews（preview_generator/bg_preview/… 硬编码）
pack L1-caches.tar.gz "两套预览/缩略图缓存" \
  -C / \
    opt/radxa_data/shared/thumbnails \
    opt/teslausb-web/data \
    opt/teslausb-web/static

# ---------------------------------------------------------------- L1-archives
if [[ -d /media/teslausb-backups ]]; then
  pack L1-archives.tar.gz "手工上传存档 /media/teslausb-backups" \
    -C /media teslausb-backups
else
  warn "无 /media/teslausb-backups，跳过 L1-archives"
fi

# ---------------------------------------------------------------- L2-system
# 逐项校验存在性，缺一项就报出来（不静默）
L2_ITEMS=(
  etc/systemd/system
  etc/sudoers.d
  etc/systemd/journald.conf
  etc/systemd/journald.conf.d
  etc/udev/rules.d
  etc/NetworkManager
  etc/cron.d/wifi-smart-switch
  etc/kernel/cmdline
  etc/samba/smb.conf
  etc/sysctl.d/99-tailscale.conf
  etc/a7z-local-route.conf
  etc/apt/sources.list.d/tailscale.list
  usr/share/keyrings/tailscale-archive-keyring.gpg
  etc/hostname
  etc/hosts
  var/lib/samba/private
  var/lib/tailscale/tailscaled.state
  usr/local/bin/wait-wlan-ip.sh
  usr/local/bin/coscli
  usr/local/sbin/a7z-local-route.sh
)
missing=()
for it in "${L2_ITEMS[@]}"; do
  [[ -e "/$it" ]] || missing+=("$it")
done
if [[ ${#missing[@]} -gt 0 ]]; then
  warn "以下 L2 项不存在，备份中将缺失（确认是否可接受）："
  printf '     - %s\n' "${missing[@]}"
fi

# systemd 目录只取我们关心的单元与 drop-in，避免把整目录（94 项）打包
mapfile -t UNIT_FILES < <(find /etc/systemd/system -maxdepth 1 \
  \( -name 'teslausb-*' -o -name 'wifi-*' \) \( -name '*.service' -o -name '*.timer' \) -print | sort)
mapfile -t DROPIN_DIRS < <(find /etc/systemd/system -maxdepth 1 -type d -name '*.service.d' -print | sort)
L2_FULL=()
for f in "${UNIT_FILES[@]}"; do L2_FULL+=("${f#/}"); done
for d in "${DROPIN_DIRS[@]}"; do L2_FULL+=("${d#/}"); done
for it in "${L2_ITEMS[@]}"; do
  case "$it" in
    etc/systemd/system) continue ;;   # 单元与 drop-in 已按上面精细取，避免把整个 /etc/systemd/system 打包
  esac
  [[ -e "/$it" ]] && L2_FULL+=("$it")
done

say "L2 单元 ${#UNIT_FILES[@]} 个 + drop-in 目录 ${#DROPIN_DIRS[@]} 个 + 其他 ${#L2_ITEMS[@]} 项"
pack L2-system.tar.gz "系统层配置（etc + 单元 + drop-in + 凭据）" -C / "${L2_FULL[@]}"

# ---------------------------------------------------------------- fstab（只取 nvme）
say "提取 fstab 的 nvme 相关行（TF 卡行由 R9 自带，不备份）"
awk '$2=="/mnt/music"||$2=="/mnt/lightshow"||$2=="/mnt/boombox"||$2=="/mnt/teslacam" \
     || ($2=="none" && $3=="swap")' /etc/fstab > fstab.nvme
cat fstab.nvme
[[ -s fstab.nvme ]] || die "fstab.nvme 为空 —— fstab 结构与预期不符，停止"

# ---------------------------------------------------------------- Tailscale 状态（单行 base64，供串口粘贴）
say "导出 tailscaled.state（单行 base64，串口粘贴用）"
base64 -w0 /var/lib/tailscale/tailscaled.state > tailscaled.state.b64
printf '     长度 %s 字节\n' "$(wc -c < tailscaled.state.b64)"

# ---------------------------------------------------------------- 基线快照
say "采集 R5 基线"
{
  echo "=== 采集时间 $(date '+%F %T %Z') ==="
  echo; echo "--- uname -a ---";            uname -a
  echo; echo "--- os-release ---";          cat /etc/os-release
  echo; echo "--- python3 ---";             python3 -V
  echo; echo "--- systemd ---";             systemctl --version | head -1
  echo; echo "--- df -h ---";               df -h
  echo; echo "--- lsblk ---";               lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT 2>/dev/null || lsblk
  echo; echo "--- findmnt 关键路径 ---"
  for p in / /opt/radxa_data /mnt/teslacam /mnt/music /mnt/lightshow /mnt/boombox; do
    printf '%-18s %s\n' "$p" "$(findmnt -no SOURCE,FSTYPE,OPTIONS --target "$p" 2>/dev/null)"
  done
  echo; echo "--- fstab（全文，供参考）---"; cat /etc/fstab
  echo; echo "--- hwmon name/pwm ---"
  for h in /sys/class/hwmon/hwmon*; do
    printf '%s name=%s pwm=[%s]\n' "$h" "$(cat $h/name 2>/dev/null)" \
      "$(ls $h 2>/dev/null | grep -E '^pwm[0-9]' | tr '\n' ' ')"
  done
  echo; echo "--- thermal zones ---"
  for z in /sys/class/thermal/thermal_zone*; do
    printf '%s type=%s temp=%s\n' "$z" "$(cat $z/type 2>/dev/null)" "$(cat $z/temp 2>/dev/null)"
  done
  echo; echo "--- watchdog（sysfs 可能没有 nowayout，看 dmesg）---"
  ls /sys/class/watchdog/watchdog0/ 2>/dev/null
  dmesg 2>/dev/null | grep -iE "sunxi-wdt|watchdog" | tail -5
  echo; echo "--- UDC ---"; ls /sys/class/udc/ 2>/dev/null
  echo; echo "--- cmdline ---"; cat /etc/kernel/cmdline
  echo; echo "--- extlinux ---"; cat /boot/extlinux/extlinux.conf 2>/dev/null | head -40
  echo; echo "--- unit files ---"
  systemctl list-unit-files 'teslausb-*' 'wifi-*' --no-pager
  echo; echo "--- 单元启用状态 ---"
  for u in $(systemctl list-unit-files 'teslausb-*' 'wifi-*' --no-legend --no-pager | awk '{print $1}'); do
    printf '%-40s %s\n' "$u" "$(systemctl is-enabled "$u" 2>/dev/null)"
  done
  echo; echo "--- /opt/radxa_data 软链 ---"
  find /opt/radxa_data -maxdepth 4 -type l -printf '%p -> %l\n' 2>/dev/null
  echo; echo "--- dpkg 关键包 ---"
  dpkg -l 2>/dev/null | grep -E "^ii\s+(samba|exfatprogs|ffmpeg|rclone|dnsmasq|hostapd|tailscale|linux-image|systemd|python3)" | awk '{print $2, $3}'
  echo; echo "--- pip3 freeze ---"; pip3 freeze 2>/dev/null
} > r5-baseline.txt 2>&1
say "基线 ${#L2_ITEMS[@]} 项检查完成 → r5-baseline.txt"

fi   # end of VERIFY_ONLY 的 else 分支（打包与采集）

# ---------------------------------------------------------------- manifest + 回读校验
say "生成 manifest 并做回读校验"
if [[ "$VERIFY_ONLY" == "1" ]]; then
  # 只校验模式：对照【已存在的】manifest 比对，不覆盖它
  [[ -f manifest.txt ]] || die "VERIFY_ONLY=1 但没有 manifest.txt"
  fails=0
  while IFS=$'\t' read -r f s h n; do
    [[ -f "$f" ]] || { err "  缺归档 $f"; fails=$((fails+1)); continue; }
    as=$(stat -c%s "$f"); ah=$(sha256sum "$f" | awk '{print $1}'); an=$(tar tzf "$f" 2>/dev/null | wc -l)
    mark="OK"
    [[ "$s" == "$as" ]] || { mark="SIZE-MISMATCH"; fails=$((fails+1)); }
    [[ "$h" == "$ah" ]] || { mark="SHA-MISMATCH"; fails=$((fails+1)); }
    [[ "$n" == "$an" ]] || { mark="COUNT-MISMATCH"; fails=$((fails+1)); }
    echo "     $f  条目=$an  $mark"
  done < manifest.txt
else
  : > manifest.txt
  fails=0
  for f in L1-core.tar.gz L1-caches.tar.gz L1-archives.tar.gz L2-system.tar.gz; do
    [[ -f "$f" ]] || { warn "$f 不存在，跳过"; continue; }
    n=$(tar tzf "$f" 2>/dev/null | wc -l)
    h=$(sha256sum "$f" | awk '{print $1}')
    s=$(stat -c%s "$f")
    printf '%s\t%s\t%s\t%s\n' "$f" "$s" "$h" "$n" >> manifest.txt
    echo "     $f  条目=$n  sha256=${h:0:16}…"
  done
fi

# 关键项必须在包里（抽样回读，不只看条目数）
# ⚠️ 注意：这里不能用 `grep -q`——它会提前退出，让 tar 收到 SIGPIPE，
#    在 `set -o pipefail` 下整个管道返回非零 → 产生「明明有却说缺」的假阴性。
#    必须让 grep 读完整个流（不用 -q），或给管道加 `|| true`。
check_member() {
  local arc="$1"; local member="$2"
  if tar tzf "$arc" 2>/dev/null | grep -F -- "$member" >/dev/null 2>&1; then
    say "     ✓ $arc 含 $member"
  else
    err "     ✗ $arc 缺 $member"; fails=$((fails+1))
  fi
}
check_member L1-core.tar.gz      "teslausb-v0.3.1.104/config/sentry.json"
check_member L1-core.tar.gz      "teslausb-v0.3.1.104/config/rclone/rclone.conf"
check_member L1-core.tar.gz      "data/sentry_events.json"
check_member L1-core.tar.gz      "present_usb.sh"
check_member L1-caches.tar.gz    "opt/radxa_data/shared/thumbnails/"
check_member L1-caches.tar.gz    "opt/teslausb-web/data/previews/"
check_member L2-system.tar.gz    "var/lib/tailscale/tailscaled.state"
check_member L2-system.tar.gz    "etc/kernel/cmdline"
check_member L2-system.tar.gz    "etc/sudoers.d/a7z-shutdown"
check_member L2-system.tar.gz    "etc/NetworkManager/system-connections/"

# 抽样内容比对：归档内的 sentry.json 与磁盘上的是否一致
if tar xzOf L1-core.tar.gz "teslausb-v0.3.1.104/config/sentry.json" 2>/dev/null | sha256sum | \
   grep -q "$(sha256sum "$RADXA_DATA/teslausb-v0.3.1.104/config/sentry.json" | awk '{print $1}')"; then
  say "     ✓ 抽样比对通过（sentry.json 归档内 == 磁盘）"
else
  err "     ✗ 抽样比对失败（sentry.json）"; fails=$((fails+1))
fi

echo
if [[ $fails -eq 0 ]]; then
  say "备份完成，回读校验全通过 → $BACKUP_DIR"
  du -sh "$BACKUP_DIR"
  echo
  echo "下一步（在 PC 上执行）："
  echo "  bash ops/r9/r9-transfer.sh pull     # 回传到 D:\\teslausb\\a7z\\R5 并校验"
else
  err "回读校验失败 $fails 项 —— 不要外拷，先排查"
fi
exit $fails

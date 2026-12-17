#!/bin/bash
# =============================================================================
# r9-bootstrap.sh — R9 首次引导（在 R9 设备上以 root 运行，走串口 ttyAS0 115200）
# =============================================================================
# 目标：把刚刷完的 R9 变成「能联网、能被 SSH」的最小可用状态，
#       以便从 PC 把备份包推回来跑 r9-restore.sh。
#
# 本脚本做 6 件事（**顺序有讲究**）：
#   1. 修正 apt 源 + apt update        ← 必须最先做：后面装工具依赖 apt 能用
#   2. 扩容根分区（R9 镜像 root 只有 3717 MiB → 必须扩到整卡 ~28.5 GiB）
#   3. 安装依赖（apt，不 pip —— trixie PEP 668）
#   4. 配置 WiFi（交互，接口名动态探测，不硬编码 wlan0）
#   5. 恢复 Tailscale 身份 → IP 保持 100.116.18.42
#   6. radxa 口令沿用 radxa；建 teslausb 用户
#
# 用法：
#   # 在串口登录 R9 后：
#   bash r9-bootstrap.sh
#
# v2 修订（2026-12-16 静态审查 + 干跑测试后）：
#   - **顺序**：apt 源必须先修。R9 基础镜像基本没有 growpart/parted/sgdisk，
#     装它们要 apt 能用；而 R9 镜像的 sources.list 可能还残留 bullseye。
#     原 v1 把扩容放第 1 步 → 装不上工具 → 扩容失败。
#   - 扩容三级兜底：growpart → parted resizepart → sfdisk -N（sfdisk 属
#     util-linux，essential，一定在）。另加 parted 之前先 sgdisk -e 对齐
#     GPT backup header（刷卡后卡上残留 R5 的 backup header 在磁盘真末尾）。
#   - WiFi 接口名：R9 内核/trixie 下可能不是 wlan0 → 动态探测。
#   - Tailscale：写 state 前必须先 stop tailscaled（否则它用新 state 覆盖）；
#     判活按铁律 3（tailscale0 有 inet 100. + table 52 有 dev tailscale0），
#     不用 is-active / tailscale status（都是假阳性）。
# =============================================================================
set -uo pipefail

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[1;33m'; NC=$'\033[0m'
say()  { echo "${GRN}[*]${NC} $*"; }
warn() { echo "${YEL}[!]${NC} $*"; }
err()  { echo "${RED}[x]${NC} $*" >&2; }
die()  { err "$*"; exit 1; }
step() { echo; echo "${YEL}===== $* =====${NC}"; }

[[ "$(id -u)" == "0" ]] || die "必须 root 运行"

STATE_B64_FILE="${STATE_B64_FILE:-/root/tailscaled.state.b64}"
EXPECT_IP="${EXPECT_IP:-100.116.18.42}"
MIN_ROOT_KB="${MIN_ROOT_KB:-20000000}"     # 根分区至少 ~19.5 GiB

# =============================================================================
# 通用：探测无线接口名（R9 上不保证叫 wlan0）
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

# =============================================================================
step "0/6 环境自检"
# =============================================================================
# ⚠️ 根分区设备名**必须动态探测**：R5 上是 /dev/mmcblk0p3，R9 上实测是
#    /dev/mmcblk1p3（整块卡成了 mmcblk1，系统里根本没有 mmcblk0）。
#    写死 mmcblk0 的脚本在 R9 上会去操作一个不存在的设备。
ROOT_DEV="$(findmnt -no SOURCE --target / 2>/dev/null)"
ROOT_DISK="$(lsblk -no PKNAME "$ROOT_DEV" 2>/dev/null | head -1)"
ROOT_PARTNUM="$(cat "/sys/class/block/$(basename "$ROOT_DEV")/partition" 2>/dev/null)"
[[ -n "$ROOT_DEV" && -n "$ROOT_DISK" ]] || die "探测不到根分区设备（findmnt/lsblk 失败）"
say "根分区设备：${ROOT_DEV}（磁盘 /dev/${ROOT_DISK}，分区号 ${ROOT_PARTNUM}）"
say "设备容量：$(cat "/sys/block/${ROOT_DISK}/size" 2>/dev/null | awk '{printf "%.2f GiB", $1*512/1073741824}')"
say "系统：$(grep -m1 PRETTY_NAME /etc/os-release 2>/dev/null | cut -d'"' -f2)"
say "内核：$(uname -r)"
say "Python：$(python3 -V 2>&1)"
say "无线接口（探测）：$(detect_wifi_if)"
say "UDC：$(ls /sys/class/udc/ 2>/dev/null | head -1)"
say "现有工具：$(for c in growpart parted sgdisk sfdisk resize2fs curl nmcli; do printf '%s ' "$([ -x "$(command -v $c 2>/dev/null)" ] && echo "+$c" || echo "-$c")"; done)"

# =============================================================================
step "1/6 修正 apt 源"
# =============================================================================
echo "--- 现有 sources.list.d ---"
ls -la /etc/apt/sources.list.d/ 2>/dev/null | sed 's/^/    /'

# R9 本身就是 trixie，正常无需改。但要**兜住**两类污染：
#   ① 镜像里残留的 bullseye/bookworm 源（Debian 11 bullseye 已 EOL）
#   ② 官方 tailscale.list 模板里写死的 bullseye/bookworm
say "检查并修正非 trixie 的源"
for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list; do
  [[ -f "$f" ]] || continue
  if grep -qE "bullseye|bookworm" "$f"; then
    cp -n "$f" "$f.r9bak" 2>/dev/null || true
    sed -i 's|http://archive.debian.org/debian|https://deb.debian.org/debian|g;
            s|radxa-repo.github.io/bullseye|radxa-repo.github.io/trixie|g;
            s|radxa-repo.github.io/a733-bullseye|radxa-repo.github.io/a733-trixie|g;
            s| bullseye-backports | trixie-backports |g;
            s| bullseye-security | trixie-security |g;
            s| bullseye-updates | trixie-updates |g;
            s| bullseye | trixie |g;
            s| bookworm | trixie |g' "$f"
    say "  已改 $f（原文件备份为 $f.r9bak）"
  fi
done

# tailscale 源（按本机 codename；trixie/bookworm 官方都提供）
# ⚠️ URL 形状必须是 <codename>.noarmor.gpg / <codename>.tailscale-keyring.list
#    —— 写成 tailscale-keyring.gpg 是 404（v2 的 bug，2026-12-17 实测修正）
TS_CODENAME="$( . /etc/os-release 2>/dev/null && echo "${VERSION_CODENAME:-trixie}" )"
[[ -n "${TS_CODENAME:-}" ]] || TS_CODENAME=trixie
if ! grep -qs "pkgs.tailscale.com" /etc/apt/sources.list.d/tailscale.list 2>/dev/null; then
  say "添加 tailscale 源（codename=${TS_CODENAME}）"
  if command -v curl >/dev/null; then
    curl -fsSL "https://pkgs.tailscale.com/stable/debian/${TS_CODENAME}.noarmor.gpg" \
      -o /usr/share/keyrings/tailscale-archive-keyring.gpg || warn "keyring 下载失败"
    curl -fsSL "https://pkgs.tailscale.com/stable/debian/${TS_CODENAME}.tailscale-keyring.list" \
      -o /etc/apt/sources.list.d/tailscale.list || warn "tailscale.list 下载失败"
  else
    warn "没有 curl，跳过 tailscale 源（后面装 tailscale 会失败）"
  fi
else
  say "tailscale 源已存在"
fi

echo "--- 修正后的源 ---"
grep -rhvE '^\s*#|^\s*$' /etc/apt/sources.list /etc/apt/sources.list.d/*.list 2>/dev/null | sed 's/^/    /'

say "apt update"
apt-get update 2>&1 | grep -vE '^(Get|Hit|Ign)' | tail -8 | sed 's/^/    /'
say "apt update 完成"

# =============================================================================
step "2/6 扩容根分区"
# =============================================================================
cur=$(df -Pk / | awk 'NR==2{print $2}')
say "当前根分区 ${cur} KB（$(($cur/1024)) MB）"

if [[ "${cur}" -lt "${MIN_ROOT_KB}" ]]; then
  say "需要扩容"

  # --- 2a. 装工具（这一步必须在 apt 源修好之后）-----------------------------
  apt-get install -y -qq cloud-guest-utils e2fsprogs parted gdisk 2>&1 | tail -3 \
    || warn "工具安装有告警（继续，下面有兜底）"

  # --- 2b. 修正 GPT 布局 ---------------------------------------------------
  # balenaEtcher 只写镜像前 3.95 GiB，卡上 25 GiB 仍是 R5 残留（含 R5 的
  # backup GPT header，位置在磁盘真实末尾）。GPT 主头说"盘只有 3.95 GiB"，
  # backup 头却在真末尾 → sfdisk/growpart 会算错可用区。
  # sgdisk -e 把 backup header 移到真实末尾并对齐可用 LBA。
  if command -v sgdisk >/dev/null; then
    say "把 GPT backup header 移到磁盘真实末尾（清刷卡残留）"
    sgdisk -e "/dev/${ROOT_DISK}" 2>&1 | tail -2 || warn "sgdisk -e 返回非 0"
  else
    warn "没有 sgdisk，跳过 GPT 对齐（growpart 可能算错可用区）"
  fi

  # --- 2c. 扩分区表（三级兜底）-------------------------------------------
  grown=0
  if command -v growpart >/dev/null; then
    say "尝试 1/3 growpart /dev/${ROOT_DISK} ${ROOT_PARTNUM}"
    if growpart "/dev/${ROOT_DISK}" "${ROOT_PARTNUM}" 2>&1 | tail -3; then grown=1; else warn "growpart 失败"; fi
  fi
  if [[ $grown -eq 0 ]] && command -v parted >/dev/null; then
    say "尝试 2/3 parted resizepart ${ROOT_PARTNUM} 100%"
    if parted -s "/dev/${ROOT_DISK}" resizepart "${ROOT_PARTNUM}" 100% >/dev/null 2>&1; then
      grown=1
    else
      warn "parted 失败"
    fi
  fi
  if [[ $grown -eq 0 ]] && command -v sfdisk >/dev/null; then
    say "尝试 3/3 sfdisk -N ${ROOT_PARTNUM}（util-linux，essential，一定在）"
    # --force：跳过"分区正在使用"的交互确认（否则 sfdisk 会等 stdin 卡住）
    if printf ',+\n' | sfdisk --no-reread --force -N "${ROOT_PARTNUM}" "/dev/${ROOT_DISK}" 2>&1 | tail -3; then
      grown=1
    else
      warn "sfdisk 也失败"
    fi
  fi
  [[ $grown -eq 1 ]] || warn "分区表扩容未成功，仍继续（下面会校验结果）"

  partprobe "/dev/${ROOT_DISK}" 2>/dev/null || true
  sleep 3

  # --- 2d. 扩文件系统 ------------------------------------------------------
  if command -v resize2fs >/dev/null; then
    say "resize2fs ${ROOT_DEV}"
    resize2fs "$ROOT_DEV" 2>&1 | tail -3 || warn "resize2fs 返回非 0"
  else
    warn "没有 resize2fs —— 装 e2fsprogs 后重试"
    apt-get install -y -qq e2fsprogs >/dev/null 2>&1
    command -v resize2fs >/dev/null && resize2fs "$ROOT_DEV" 2>&1 | tail -3
  fi
else
  say "根分区已足够大（${cur} KB > ${MIN_ROOT_KB} KB），跳过扩容"
fi

df -h / | tail -1
newk=$(df -Pk / | awk 'NR==2{print $2}')
say "根分区现在 ${newk} KB（$(($newk/1024)) MB）"
if [[ "${newk}" -lt "${MIN_ROOT_KB}" ]]; then
  echo
  err "根分区扩容失败 —— 只有 $(($newk/1024)) MB，装不下 2.1GB 备份 + 缓存。"
  err "请在串口手工执行以下命令后再重跑本脚本："
  echo "    sgdisk -e /dev/${ROOT_DISK}"
  echo "    growpart /dev/${ROOT_DISK} ${ROOT_PARTNUM}      # 或 parted -s /dev/${ROOT_DISK} resizepart ${ROOT_PARTNUM} 100%"
  echo "    partprobe /dev/${ROOT_DISK}"
  echo "    resize2fs ${ROOT_DEV}"
  echo "    df -h /"
  exit 1
fi

# =============================================================================
step "3/6 安装依赖（apt，不用 pip）"
# =============================================================================
PKGS=(
  python3-flask python3-requests python3-paramiko python3-pil python3-bs4
  python3-psutil python3-protobuf python3-yaml python3-pycurl
  ffmpeg exfatprogs rclone rsync nvme-cli
  dnsmasq hostapd iw
  samba
  cloud-guest-utils e2fsprogs zstd
  curl ca-certificates
  sudo iproute2
)
missing=()
for p in "${PKGS[@]}"; do
  if dpkg -s "$p" >/dev/null 2>&1; then continue; fi
  say "安装 $p"
  if ! apt-get install -y -qq "$p"; then
    warn "  $p 安装失败"
    missing+=("$p")
  fi
done
if [[ ${#missing[@]} -gt 0 ]]; then
  warn "以下包未装上：${missing[*]}（下面 import 校验会点名）"
fi

say "验证关键 import"
python3 - <<'PY'
mods = ["flask","requests","paramiko","PIL","bs4","psutil","google.protobuf","yaml"]
bad = []
for m in mods:
    try:
        __import__(m); print("  OK  ", m)
    except Exception as e:
        print("  FAIL", m, type(e).__name__); bad.append(m)
raise SystemExit(1 if bad else 0)
PY
if [[ $? -eq 0 ]]; then say "依赖 import 全部通过"; else warn "有依赖缺失 —— 见上"; fi

# =============================================================================
step "4/6 配置 WiFi"
# =============================================================================
WIFI_IF="$(detect_wifi_if)"
say "无线接口：$WIFI_IF"
nmcli radio wifi on 2>/dev/null || true
nmcli dev status 2>/dev/null | head -6 | sed 's/^/    /'
echo "--- 扫描到的 SSID ---"
nmcli -t -f SSID,SIGNAL dev wifi list --rescan yes 2>/dev/null | head -15 | sed 's/^/    /'

read -rp "输入要连接的 WiFi SSID（家宽 C12345 / 车载热点 YL-MIFI-000500）： " WSSID
[[ -n "$WSSID" ]] || die "SSID 为空"
read -rsp "输入该 WiFi 密码（不回显）： " WPSK; echo
say "连接 $WSSID （接口 $WIFI_IF）"
nmcli dev wifi connect "$WSSID" password "$WPSK" ifname "$WIFI_IF" 2>&1 | tail -3

say "等待 DHCP"
for i in $(seq 1 10); do
  ip -4 addr show "$WIFI_IF" 2>/dev/null | grep -q 'inet ' && break
  sleep 3
done
echo "--- 连接后地址 ---"
ip -4 addr show "$WIFI_IF" 2>/dev/null | grep -E 'inet ' | sed 's/^/    /' \
  || warn "$WIFI_IF 还没有 IPv4"
ip route show default 2>/dev/null | head -2 | sed 's/^/    /'

# =============================================================================
step "5/6 恢复 Tailscale 身份（IP 保持 ${EXPECT_IP}）"
# =============================================================================
if ! dpkg -s tailscale >/dev/null 2>&1; then
  say "安装 tailscale"
  apt-get install -y -qq tailscale || die "tailscale 装不上（检查 apt 源）"
fi
systemctl enable tailscaled >/dev/null 2>&1

# ⚠️ 必须先停：tailscaled 运行时会把内存里的节点身份写回 state 文件，
#    覆盖我们刚恢复的旧身份 → 节点私钥变了 → IP 变、认证失效。
systemctl stop tailscaled 2>/dev/null || true
sleep 1

if [[ -s "$STATE_B64_FILE" ]]; then
  say "从 $STATE_B64_FILE 恢复 tailscaled.state"
  mkdir -p /var/lib/tailscale
  base64 -d < "$STATE_B64_FILE" > /var/lib/tailscale/tailscaled.state || die "base64 解码失败"
else
  say "未找到 $STATE_B64_FILE —— 请把 PC 上 R5/r9-backup/tailscaled.state.b64 整行粘贴："
  read -r STATE_B64
  [[ -n "$STATE_B64" ]] || die "没有拿到 state"
  mkdir -p /var/lib/tailscale
  printf '%s' "$STATE_B64" | base64 -d > /var/lib/tailscale/tailscaled.state || die "base64 解码失败"
fi
chown root:root /var/lib/tailscale/tailscaled.state
chmod 600 /var/lib/tailscale/tailscaled.state
ls -la /var/lib/tailscale/tailscaled.state | sed 's/^/    /'

systemctl restart tailscaled
sleep 8

echo "--- tailscale status（仅供参考，可能是假阳性）---"
tailscale status 2>&1 | head -5 | sed 's/^/    /'

# ✅ 铁律 3：唯一可信判据 = 数据面（tailscale0 有 inet 100. + table 52 有 dev tailscale0）
ts_addr=$(ip -4 addr show tailscale0 2>/dev/null | grep -oE 'inet 100\.[0-9.]+' | head -1)
ts_route=$(ip -4 route show table 52 2>/dev/null | grep -c 'dev tailscale0')
if [[ -n "$ts_addr" ]] && [[ "${ts_route:-0}" -gt 0 ]]; then
  say "Tailscale 数据面正常：${ts_addr}（table 52 有 ${ts_route} 条 dev tailscale0）"
  if [[ "$ts_addr" == *"$EXPECT_IP"* ]]; then
    say "节点身份保留成功，IP 仍是 ${EXPECT_IP}"
  else
    warn "IP 与预期 ${EXPECT_IP} 不同（实际 ${ts_addr}）—— 可能重新注册过"
  fi
else
  warn "Tailscale 数据面未就绪（tailscale0 地址='${ts_addr:-无}' table52 路由=${ts_route:-0}）"
  warn "is-active / tailscale status 都是假阳性来源，别用它们判断"
  journalctl -u tailscaled -n 20 --no-pager 2>/dev/null | sed 's/^/    /'
fi

# =============================================================================
step "6/6 用户与口令"
# =============================================================================
if id radxa >/dev/null 2>&1; then
  say "radxa 用户已存在（uid $(id -u radxa)）"
else
  useradd -m -s /bin/bash -G sudo,audio,video,plugdev radxa && say "已建 radxa 用户"
fi
echo 'radxa:radxa' | chpasswd && say "radxa 口令已设为 radxa（沿用现有方案）"
grep -q '^%sudo' /etc/sudoers 2>/dev/null && say "radxa 在 sudo 组"

if id teslausb >/dev/null 2>&1; then
  say "teslausb 用户已存在（uid $(id -u teslausb)）"
else
  if getent passwd 1002 >/dev/null 2>&1; then
    warn "uid 1002 已被 $(getent passwd 1002 | cut -d: -f1) 占用 → teslausb 改用 1003"
    useradd -u 1003 -M -s /usr/sbin/nologin teslausb && say "已建 teslausb 用户 (uid 1003)"
  else
    useradd -u 1002 -M -s /usr/sbin/nologin teslausb && say "已建 teslausb 用户 (uid 1002)"
  fi
fi

say "tailscaled 的 ExecStartPre 脚本稍后由恢复脚本放到 /usr/local/bin/"
say "（drop-in 带 '-' 前缀，脚本缺失不会阻止 tailscaled 启动）"

# =============================================================================
echo
say "引导完成。下一步："
cat <<EOF

  1) PC 上把备份推回设备（分块、逐块校验、可续传）：
       bash ops/r9/r9-transfer.sh push

  2) PC 上 SSH 进设备，跑完整恢复：
       tailscale ssh radxa@${EXPECT_IP} 'sudo bash /opt/r9-restore.sh'

  3) 恢复完成后按脚本提示做 reboot 复验

  本机无线接口名是：${WIFI_IF}
  （恢复脚本会自己再探测一次，并把备份里写死的 wlan0 全部改写成这个名字）

EOF

#!/bin/bash
# =============================================================================
# r9-transfer.sh — 备份包在设备(R5) 与 PC 之间传输 + 校验
# =============================================================================
# 在 **PC 上**（Git Bash / WSL）运行，不是设备上。
#
# 用法：
#   bash ops/r9/r9-transfer.sh pull      # 设备 → PC，分块可重试 + 逐块校验
#   bash ops/r9/r9-transfer.sh push      # PC → R9 设备（R9 已联网后用）
#   bash ops/r9/r9-transfer.sh verify    # 只校验 PC 上已有的备份
#
# 为什么分块：实测 R5 设备在 2.1GB 连续流式传输中 **wlan0 会断线重连**
# （13:56:41 associating → 4way_handshake → 重新 DHCP），断链约 60 秒，
# 一次性传输必然中途失败。改成 50MB 一块、每块独立连接 + 逐块 sha256 + 重试，
# 单块失败只需重传该块。
# =============================================================================
set -uo pipefail

DEST="${DEST:-/d/teslausb/a7z/R5}"
HOST="${HOST:-100.116.18.42}"
USER_="${USER_:-radxa}"
SUDO_PW="${SUDO_PW:-radxa}"
REMOTE_DIR="${REMOTE_DIR:-/opt/r9-backup}"
CHUNK_MB="${CHUNK_MB:-50}"
MAX_RETRY="${MAX_RETRY:-4}"
ARCHIVE="r9-backup.tar.gz"

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[1;33m'; NC=$'\033[0m'
say()  { echo "${GRN}[*]${NC} $*"; }
warn() { echo "${YEL}[!]${NC} $*"; }
err()  { echo "${RED}[x]${NC} $*" >&2; }

command -v tailscale >/dev/null || { err "本机没有 tailscale CLI"; exit 1; }

# =============================================================================
# 等设备可达（实测 wlan0 会周期性断线重连，每次约 60 秒）
# =============================================================================
wait_for_device() {
  local tries="${1:-15}"
  for i in $(seq 1 "$tries"); do
    if tailscale ping -c 1 --timeout 6s "$HOST" 2>&1 | grep -q pong; then
      say "设备可达（第 $i 次探测）"
      return 0
    fi
    printf '\r    等待设备上线… %d/%d' "$i" "$tries"
    sleep 10
  done
  printf '\n'
  err "设备 $HOST 仍不可达（试了 $tries 次）—— 先解决网络再继续"
  return 1
}

# =============================================================================
# 设备侧：把每个归档切成 N 块，并给出每块的 sha256
# =============================================================================
prepare_parts() {
  local attempt=1
  while [[ $attempt -le 3 ]]; do
    say "设备侧切块（${CHUNK_MB}MB/块）第 $attempt 次尝试"
    # 备份目录是 root 所有 → 切块必须走 sudo。
    # 幂等：已切好且块数自洽就跳过，避免每次重跑都白切 2.1GB。
    local out
    out=$(tailscale ssh "$USER_@$HOST" \
      "echo '$SUDO_PW' | sudo -S -p '' sh -c 'cd $REMOTE_DIR && \
         if [ -s parts.sha256 ] && [ \"\$(ls part-* 2>/dev/null | wc -l)\" -gt 0 ] && \
            [ \"\$(wc -l < parts.sha256)\" = \"\$(ls part-* 2>/dev/null | wc -l)\" ]; then
           echo ALREADY_SPLIT \$(wc -l < parts.sha256)
         else
           rm -f part-* parts.sha256
           for f in L1-core.tar.gz L1-caches.tar.gz L1-archives.tar.gz L2-system.tar.gz; do
             [ -f \"\$f\" ] || continue
             split -b ${CHUNK_MB}M -d -a 3 \"\$f\" \"part-\$f.\"
           done
           sha256sum part-* > parts.sha256
           chmod 644 parts.sha256 part-*
           echo SPLITTED \$(wc -l < parts.sha256)
         fi'" 2>&1)
    if echo "$out" | grep -qE '^(ALREADY_SPLIT|SPLITTED) '; then
      echo "$out" | grep -E '^(ALREADY_SPLIT|SPLITTED) '
      return 0
    fi
    attempt=$((attempt+1))
    sleep 10
    wait_for_device 10 || return 1
  done
  err "切块连续失败"
  return 1
}

# =============================================================================
# PC 侧：逐块拉取（带重试），再拼回归档
# =============================================================================
pull_parts() {
  local list="$DEST/parts.sha256"
  [[ -f "$list" ]] || { err "缺 $list（先跑 prepare_parts）"; return 1; }
  mkdir -p "$DEST/parts"

  local total=0 ok=0 fail=0
  total=$(wc -l < "$list")
  say "共 $total 块，开始逐块拉取（每块最多重试 $MAX_RETRY 次）"

  # ⚠️ 必须用独立 fd 读清单：循环体里的 ssh 会把循环自身的 stdin 吃掉，
  #    那样只会读到第一块就静默结束（"全部 1 块取回"的假成功）。
  while read -r sum path <&3; do
    [[ -n "${path:-}" ]] || continue
    local name; name="$(basename "$path")"
    local dst="$DEST/parts/$name"
    local want="$sum"

    # 已经拉过且校验过就跳过（断点续传）
    if [[ -f "$dst" ]] && [[ "$(sha256sum "$dst" | awk '{print $1}')" == "$want" ]]; then
      ok=$((ok+1)); continue
    fi

    local attempt=1 got=0
    while [[ $attempt -le $MAX_RETRY ]]; do
      if tailscale ssh "$USER_@$HOST" "cat '$REMOTE_DIR/$name'" < /dev/null > "$dst.part" 2>/dev/null \
         && [[ -s "$dst.part" ]] \
         && [[ "$(sha256sum "$dst.part" | awk '{print $1}')" == "$want" ]]; then
        mv "$dst.part" "$dst"; got=1; break
      fi
      rm -f "$dst.part"
      # 设备可能正好在断线重连窗口里 → 退避久一点，并确认设备是否回来了
      attempt=$((attempt+1))
      sleep 15
      tailscale ping -c 1 --timeout 5s "$HOST" >/dev/null 2>&1 \
        && printf '\r    设备在线，重试 %s（%d/%d）        ' "$name" "$attempt" "$MAX_RETRY"
    done
    if [[ $got -eq 1 ]]; then
      ok=$((ok+1)); printf '\r    已取 %d/%d' "$ok" "$total"
    else
      fail=$((fail+1)); printf '\n    ✗ %s 取不到（已重试 %d 次）\n' "$name" "$MAX_RETRY"
    fi
  done 3< "$list"
  printf '\n'
  if [[ $fail -ne 0 || $ok -ne $total ]]; then
    err "取块不完整：成功 $ok / 应有 $total，失败 $fail —— 再跑一次 pull 会自动续传"
    return 1
  fi
  say "全部 $ok 块取回并逐块校验通过"
}

# =============================================================================
# 拼回归档 + 对照 manifest 校验 + 解包
# =============================================================================
assemble_and_verify() {
  say "拼回归档"
  for f in L1-core.tar.gz L1-caches.tar.gz L1-archives.tar.gz L2-system.tar.gz; do
    local parts=("$DEST/parts/part-$f."*)
    [[ -e "${parts[0]}" ]] || { err "缺 $f 的分块"; return 1; }
    cat "${parts[@]}" > "$DEST/r9-backup/$f" || { err "拼接 $f 失败"; return 1; }
    say "  $f  $(du -h "$DEST/r9-backup/$f" | cut -f1)"
  done
  verify_dir "$DEST/r9-backup"
}

# =============================================================================
# pull
# =============================================================================
do_pull() {
  say "目标目录 $DEST"
  mkdir -p "$DEST" "$DEST/r9-backup" "$DEST/parts" || { err "建不了 $DEST"; return 1; }

  wait_for_device 15 || return 1

  prepare_parts || { err "设备侧切块失败"; return 1; }
  # 把分块清单拉回来（很小）
  tailscale ssh "$USER_@$HOST" "cat '$REMOTE_DIR/parts.sha256'" > "$DEST/parts.sha256" \
    || { err "分块清单拉取失败"; return 1; }

  # 其余小文件（校验清单 / fstab 行 / Tailscale state / 基线）也要拉
  say "拉取清单类小文件"
  for f in manifest.txt fstab.nvme tailscaled.state.b64 r5-baseline.txt; do
    local got=0 attempt=1
    while [[ $attempt -le 4 ]]; do
      if tailscale ssh "$USER_@$HOST" "cat '$REMOTE_DIR/$f'" > "$DEST/r9-backup/$f" 2>/dev/null \
         && [[ -s "$DEST/r9-backup/$f" ]]; then
        got=1; break
      fi
      rm -f "$DEST/r9-backup/$f"
      attempt=$((attempt+1)); sleep 10
    done
    if [[ $got -eq 1 ]]; then
      say "    ✓ $f ($(stat -c%s "$DEST/r9-backup/$f") B)"
    else
      err "    ✗ $f 拉取失败（重试 4 次）"; return 1
    fi
  done

  pull_parts || return 1
  assemble_and_verify || return 1

  # 设备侧回收切块空间
  say "设备侧清理切块"
  tailscale ssh "$USER_@$HOST" \
    "echo '$SUDO_PW' | sudo -S -p '' sh -c 'cd $REMOTE_DIR && rm -f part-* && df -h /opt | tail -1'" 2>/dev/null
}

# =============================================================================
# push：分块推送（与 pull 对称）
# -----------------------------------------------------------------------------
# 为什么必须分块：M174 实测 —— 设备在 2.1GB 连续流式传输中 wlan0 会断线重连
# （断链 60 秒～2 分钟自愈）。pull 侧已经改成 50MB 一块 + 逐块校验 + 续传，
# push 侧原来还是「一把梭 cat > /tmp/x.tar.gz」，必然中途失败且要重传 2.1GB。
# 这里用同一套机制：PC 侧切块 → 逐块推 → **设备侧立刻算 sha256 对账**
# （防 MSYS 行尾转换把二进制搞坏）→ 设备侧拼回 + 按 manifest 校验。
# =============================================================================
PUSH_PARTS_DIR="$DEST/push-parts"
# ⚠️ 绝不能放 /tmp：R9 上 /tmp 是 tmpfs 450MB（RAM 只有 899MB），2.1GB 会把它撑到 100%
#    并吃光内存 → 后续 cat > 创建 0 字节文件 + 传输速率掉到 0.75MB/s（2026-12-17 实测）
PUSH_REMOTE="/var/tmp/r9-push"

pc_split_parts() {
  say "PC 侧切块（${CHUNK_MB}MB/块）"
  rm -rf "$PUSH_PARTS_DIR"; mkdir -p "$PUSH_PARTS_DIR" || { err "建不了 $PUSH_PARTS_DIR"; return 1; }
  local f
  for f in L1-core.tar.gz L1-caches.tar.gz L1-archives.tar.gz L2-system.tar.gz; do
    [[ -f "$DEST/r9-backup/$f" ]] || { err "PC 上缺 $f"; return 1; }
    split -b "${CHUNK_MB}M" -d -a 3 "$DEST/r9-backup/$f" "$PUSH_PARTS_DIR/part-$f." \
      || { err "切块失败 $f"; return 1; }
  done
  # ⚠️ MSYS/Git-Bash 的 sha256sum 默认 binary 模式，输出是 `hash *file`（文件名前多一个 *）；
  #    Linux 上是 `hash  file`。这里把 `*` 统一去掉，否则后面 basename 会带出星号 → 找不到文件。
  ( cd "$PUSH_PARTS_DIR" && sha256sum part-* | sed 's/^\([0-9a-f]\{64,\}\) \*/\1  /' > "$DEST/push-parts.sha256" ) \
    || { err "算 push-parts.sha256 失败"; return 1; }
  say "共 $(wc -l < "$DEST/push-parts.sha256") 块"
}

push_parts() {
  local list="$DEST/push-parts.sha256"
  [[ -f "$list" ]] || { err "缺 $list（先 pc_split_parts）"; return 1; }

  tailscale ssh "$USER_@$HOST" "rm -rf $PUSH_REMOTE && mkdir -p $PUSH_REMOTE" \
    || { err "设备侧建目录失败"; return 1; }

  local total ok fail
  total=$(wc -l < "$list")
  say "共 $total 块，逐块推送（每块最多重试 $MAX_RETRY 次）"

  # ⚠️ 独立 fd 读清单：循环体里的 ssh 会吃掉循环自身的 stdin
  ok=0; fail=0
  while read -r sum path <&3; do
    [[ -n "${path:-}" ]] || continue
    # 容忍清单里残留的 binary 标记（*）—— MSYS 的 sha256sum 会把文件名写成 `*file`
    local name; name="$(basename "${path#\*}")"
    local src="$PUSH_PARTS_DIR/$name"
    [[ -f "$src" ]] || { err "PC 上缺块 $name"; fail=$((fail+1)); continue; }
    local attempt=1 got=0
    while [[ $attempt -le $MAX_RETRY ]]; do
      if tailscale ssh "$USER_@$HOST" "cat > $PUSH_REMOTE/$name" < "$src" 2>/dev/null; then
        # 设备侧立刻对账：MSYS 若把二进制搞坏了，这里当场暴露，而不是等拼完才发现
        local dev_sum
        dev_sum=$(tailscale ssh "$USER_@$HOST" \
          "sha256sum $PUSH_REMOTE/$name 2>/dev/null | awk '{print \$1}'" 2>/dev/null | tr -d '\r\n')
        if [[ "$dev_sum" == "$sum" ]]; then got=1; break; fi
        warn "    $name 设备侧校验不符（本地 ${sum:0:12}… / 设备 ${dev_sum:0:12}…）"
      fi
      attempt=$((attempt+1)); sleep 10
    done
    if [[ $got -eq 1 ]]; then
      ok=$((ok+1)); printf '\r    已推 %d/%d' "$ok" "$total"
    else
      fail=$((fail+1)); printf '\n    ✗ %s 推不过去（重试 %d 次）\n' "$name" "$MAX_RETRY"
    fi
  done 3< "$list"
  printf '\n'
  if [[ $fail -ne 0 || $ok -ne $total ]]; then
    err "推送不完整：成功 $ok / 应有 $total，失败 $fail —— 再跑一次 push 会重推缺失块"
    return 1
  fi
  say "全部 $ok 块推送完成，且**设备侧逐块 sha256 校验通过**"
}

# 设备侧：拼回归档 + 按 manifest 校验 + 放到位
push_assemble_remote() {
  say "设备侧拼回归档并按 manifest 校验"
  local runner="$DEST/.push-assemble.sh"
  cat > "$runner" <<'EOS'
set -uo pipefail
REMOTE=/var/tmp/r9-push
DEST=/opt/r9-backup
cd "$REMOTE" || { echo "cd $REMOTE 失败"; exit 1; }
# 全新 R9 上 /opt 是空的 → 必须先建（原先漏了这行，归档一路拼不进去）
mkdir -p "$DEST" || { echo "建不了 $DEST"; exit 1; }

echo "--- 小文件 ---"
for s in manifest.txt fstab.nvme tailscaled.state.b64 r5-baseline.txt; do
  if [ -f "$s" ]; then cp -f "$s" "$DEST/$s" && echo "  ✓ $s"; else echo "  ✗ 缺 $s"; fi
done

echo "--- 拼回归档 ---"
for f in L1-core.tar.gz L1-caches.tar.gz L1-archives.tar.gz L2-system.tar.gz; do
  cat part-$f.* > "$DEST/$f" && echo "  $f  $(du -h "$DEST/$f" | cut -f1)" || { echo "  ✗ 拼 $f 失败"; exit 1; }
done

echo "--- 按 manifest 校验 ---"
cd "$DEST" || exit 1
rc=0
while IFS=$'\t' read -r fn s h n; do
  [ -f "$fn" ] || { echo "  ✗ 缺 $fn"; rc=1; continue; }
  as=$(stat -c%s "$fn"); ah=$(sha256sum "$fn" | awk '{print $1}')
  if [ "$s" = "$as" ] && [ "$h" = "$ah" ]; then
    echo "  OK   $fn  条目 $n"
  else
    echo "  ✗ 校验失败 $fn size=$as/$s"; rc=1
  fi
done < manifest.txt
[ $rc -eq 0 ] && echo "全部归档校验通过" || { echo "有归档校验失败 —— 不要继续"; exit 1; }

rm -rf "$REMOTE"
echo "--- 最终产物 ---"
ls -la "$DEST"
df -h /opt | tail -1
EOS
  { printf '%s\n' "$SUDO_PW"; cat "$runner"; } \
    | tailscale ssh "$USER_@$HOST" 'sudo -S -p "" bash -s'
  local rc=$?
  rm -f "$runner"
  return $rc
}

do_push() {
  local src="$DEST/r9-backup"
  [[ -d "$src" ]] || { err "PC 上没有 $src（先 pull 或手工放置）"; return 1; }
  [[ -f "$src/manifest.txt" ]] || { err "$src 里没有 manifest.txt"; return 1; }

  wait_for_device 15 || return 1
  pc_split_parts || return 1
  push_parts || return 1

  # 小文件单独推（几 KB，直接传）
  say "推送小文件"
  for f in manifest.txt fstab.nvme tailscaled.state.b64 r5-baseline.txt; do
    if [[ -f "$src/$f" ]]; then
      tailscale ssh "$USER_@$HOST" "cat > $PUSH_REMOTE/$f" < "$src/$f" 2>/dev/null \
        && say "    ✓ $f" || { err "    ✗ $f"; return 1; }
    fi
  done

  push_assemble_remote || { err "设备侧拼装/校验失败"; return 1; }
  push_restore_script
}

# 顺手把恢复脚本也送过去（脚本本体在仓库里，不在备份包内）
push_restore_script() {
  local here; here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "$here/r9-restore.sh" ]]; then
    say "推送 r9-restore.sh 到设备"
    tailscale ssh "$USER_@$HOST" "cat > /tmp/r9-restore.sh" < "$here/r9-restore.sh"
    tailscale ssh "$USER_@$HOST" \
      "echo '$SUDO_PW' | sudo -S -p '' mv /tmp/r9-restore.sh /opt/r9-restore.sh && chmod +x /opt/r9-restore.sh && ls -la /opt/r9-restore.sh"
  else
    warn "没找到 r9-restore.sh —— 手动 scp 过去"
  fi
}

# =============================================================================
# 校验 PC 上的备份
# =============================================================================
verify_dir() {
  local d="$1"
  [[ -f "$d/manifest.txt" ]] || { err "缺 manifest.txt"; return 1; }
  local fails=0
  echo
  printf '    %-22s %-9s %-18s %-8s %s\n' "归档" "大小" "sha256(前16)" "条目" "结果"
  while IFS=$'\t' read -r f s h n; do
    [[ -f "$d/$f" ]] || { err "缺归档 $f"; fails=$((fails+1)); continue; }
    local as ah an mark="OK"
    as=$(stat -c%s "$d/$f"); ah=$(sha256sum "$d/$f" | awk '{print $1}')
    an=$(tar tzf "$d/$f" 2>/dev/null | wc -l)
    [[ "$s" == "$as" ]] || { mark="SIZE-MISMATCH"; fails=$((fails+1)); }
    [[ "$h" == "$ah" ]] || { mark="SHA-MISMATCH"; fails=$((fails+1)); }
    [[ "$n" == "$an" ]] || { mark="COUNT-MISMATCH"; fails=$((fails+1)); }
    printf '    %-22s %-9s %-18s %-8s %s\n' "$f" "$(du -h "$d/$f" | cut -f1)" "${ah:0:16}…" "$an" "$mark"
  done < "$d/manifest.txt"

  echo
  for pair in \
    "L1-core.tar.gz|teslausb-v0.3.1.104/config/sentry.json" \
    "L1-core.tar.gz|teslausb-v0.3.1.104/config/rclone/rclone.conf" \
    "L1-core.tar.gz|data/sentry_events.json" \
    "L1-core.tar.gz|present_usb.sh" \
    "L1-caches.tar.gz|opt/radxa_data/shared/thumbnails/" \
    "L1-caches.tar.gz|opt/teslausb-web/data/previews/" \
    "L2-system.tar.gz|var/lib/tailscale/tailscaled.state" \
    "L2-system.tar.gz|etc/kernel/cmdline" \
    "L2-system.tar.gz|etc/sudoers.d/a7z-shutdown" ; do
    local arc="${pair%%|*}"; local mem="${pair##*|}"
    # ⚠️ 不用 grep -q：它提前退出会让 tar 收到 SIGPIPE，在 pipefail 下产生假阴性
    if tar tzf "$d/$arc" 2>/dev/null | grep -F -- "$mem" >/dev/null 2>&1; then
      # etc/kernel/cmdline 在包里是**故意**的：r9-restore.sh 解包时会 --exclude 掉它
      # （R5 的 root=UUID 会让 R9 开不了机，见 M175）。这里只确认「备份完整」。
      if [[ "$mem" == "etc/kernel/cmdline" ]]; then
        say "    ✓ $arc 含 $mem（⚠️ 恢复时会被 --exclude，R5 的 root UUID 不能给 R9 用）"
      else
        say "    ✓ $arc 含 $mem"
      fi
    else
      err "    ✗ $arc 缺 $mem"; fails=$((fails+1))
    fi
  done
  [[ -s "$d/tailscaled.state.b64" ]] && say "    ✓ tailscaled.state.b64 存在（串口粘贴用）" \
                                      || { err "    ✗ 缺 tailscaled.state.b64"; fails=$((fails+1)); }

  echo
  if [[ $fails -eq 0 ]]; then
    say "校验全部通过"
  else
    err "校验失败 $fails 项 —— 不要继续下一步"
  fi
  return $fails
}

# =============================================================================
case "${1:-pull}" in
  pull)  do_pull ;;
  push)  do_push ;;
  verify) verify_dir "${DEST}/r9-backup" ;;
  *) echo "用法: $0 {pull|push|verify}"; exit 2 ;;
esac

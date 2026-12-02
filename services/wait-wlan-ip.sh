#!/bin/sh
# wait-wlan-ip.sh — 等待 wlan0 拿到可用 IPv4 再启动 tailscaled（2026-12-01）
#
# 背景（两次实证）：
#   tailscaled 早于 wlan0 完成 DHCP 启动时，"Bringing router up" 拿不到默认路由，
#   tailscale0 只拿到 fe80:: 链路本地地址；之后 wlan0 起来，tailscaled 只做
#   "major, rebinding"（重建对端 UDP 端点），**不重建 TUN 地址与 100.64.0.0/10 路由**。
#   结果：tailscale0 永久缺失 100.x 地址 → 所有 100.x 的 TCP 黑洞（Web/SSH 全打不开），
#   而 BackendState 仍是 Running、`tailscale ping` 也通（走内部 TSMP，不经 TUN）→ 无告警。
#
# 判据要点：
#   1. **接口不存在**（纯以太网板、驱动重载瞬间）→ 立即放行，不白等
#   2. **169.254.x.x（IPv4LL 链路本地）不算拿到 IP** —— 那是 DHCP 失败的产物，
#      此时放行恰好就落回本脚本要挡的开机竞态
#   3. AP 模式 192.168.42.1 要放行（此时没外网是正常的，tailscaled 会自己等网络）
#   4. **超时 15 秒必放行**：本脚本挂在 tailscaled 的 ExecStartPre 上，一旦阻塞，
#      tailscaled 就起不来 → 设备彻底失联，代价远大于本 bug。
#      15s 足够覆盖 DHCP 竞态，又不会与 16 秒硬件看门狗窗口打架。
#      注：同一条 restart 路径上，watchdog 用的是 `systemctl --no-block`，不会在此等待。

# 接口不存在 → 不是本脚本能解决的场景，直接放行
ip link show wlan0 >/dev/null 2>&1 || exit 0

i=0
while [ "$i" -lt 15 ]; do
    addr=$(ip -4 addr show wlan0 2>/dev/null | grep -o 'inet [0-9.]*' | head -1)
    case "$addr" in
        "inet 169.254."*) : ;;   # IPv4LL，DHCP 尚未成功，继续等
        "inet "*)         exit 0 ;;
        *)                : ;;
    esac
    sleep 1
    i=$((i + 1))
done

# 超时放行：宁可 tailscaled 早启（由 watchdog 兜底自愈），也不能让它起不来
exit 0

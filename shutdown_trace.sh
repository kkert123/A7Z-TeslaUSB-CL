#!/bin/sh
# shutdown_trace.sh - 关机卡死取证（v0.3.1.101 / M169）
#
# 2026-12-13 实证：点 Web 重启后 systemd 关机卡了 9.5 分钟，最终只能去车里断电。
# 事后查不到卡在哪一步 —— 因为 system journal 在关机前就停写了，systemd 的
# "A stop job is running for X" 全在 journal 里，一并丢失。
#
# 本脚本由 teslausb-shutdown-trace.service 的 ExecStop 以 setsid 启动，
# 刻意脱离 unit 的 KillMode=process 管控，在关机过程中持续采样：
#   · 每 2s 记录 systemctl list-jobs 与仍在运行的 service；
#   · 每 5 轮 sync 一次 —— 硬复位会丢 page cache，证据必须落盘；
#   · systemctl 带 timeout 3，且**记录失败码**：若它卡在 D 态杀不掉，日志里会
#     出现 rc=124，事后不会把"采样停了"误读成"关机卡在这一刻"。

LOG=/var/log/shutdown-trace.log
MAX_ROUNDS=150          # 150 × 2s = 5 分钟（systemctl 自身耗时会让实际更长）
ROTATE_BYTES=2097152    # 2MB

if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -ge "$ROTATE_BYTES" ]; then
    mv -f "$LOG" "$LOG.1" 2>/dev/null || true
fi

printf '%s | === trace start (boot %s) ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" \
    "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null | cut -c1-8)" >> "$LOG"
sync

i=0
while [ "$i" -lt "$MAX_ROUNDS" ]; do
    ts=$(date '+%Y-%m-%d %H:%M:%S')

    raw_jobs=$(timeout 3 systemctl list-jobs --no-legend --no-pager 2>&1)
    rc_jobs=$?
    jobs=$(printf '%s\n' "$raw_jobs" | awk 'NF>=2 {printf "%s(%s) ", $1, $2}')
    [ "$rc_jobs" -eq 124 ] && jobs="SYSTEMCTL_TIMEOUT $jobs"

    raw_run=$(timeout 3 systemctl list-units --type=service --state=running \
              --no-legend --no-pager 2>&1)
    rc_run=$?
    run=$(printf '%s\n' "$raw_run" | awk 'NF>=1 {printf "%s,", $1}')
    [ "$rc_run" -eq 124 ] && run="SYSTEMCTL_TIMEOUT ${run}"

    printf '%s | jobs=%s | running=%s\n' "$ts" "${jobs:-none}" "${run:-none}" >> "$LOG"

    # 每 5 轮刷盘，兼顾磨损与"硬复位不丢证据"
    if [ $((i % 5)) -eq 0 ]; then
        sync
    fi
    sleep 2
    i=$((i + 1))
done

printf '%s | === trace timeout (%s rounds) ===\n' "$(date '+%Y-%m-%d %H:%M:%S')" \
    "$MAX_ROUNDS" >> "$LOG"
sync
exit 0

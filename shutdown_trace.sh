#!/bin/sh
# shutdown_trace.sh - 关机卡死取证黑匣子（v0.3.1.101 / M169；2026-12-18 加固为 v2）
#
# 背景（三次事故的一个共同盲区）：
#   2026-12-13 点 Web 重启后 systemd 关机卡 9.5 分钟；2026-12-15 卡 57 分钟；
#   2026-12-18 14:15 卡 30 分钟直到断电（同一类故障）。
#   事后都查不到卡在哪一步，原因：
#     · journald 在 systemd-shutdown「Sending SIGTERM to remaining processes」时立刻
#       收到 SIGTERM 停写 → 之后 umount / reboot(2) / 内核 device_shutdown 全无日志；
#     · 本脚本旧版没忽略 SIGTERM → 同一秒被 systemd-shutdown 杀掉（12-18 实证：
#       日志最后一条 14:15:16，卡死在 14:15:17 之后，采样什么都没留下）。
#
# v2（2026-12-18 / 关机黑匣子）：
#   1) 忽略 TERM/INT/HUP —— trap 里记下信号到达（带时间戳）但继续采样；
#      只在写盘失败（root 已 remount-ro）或轮数用尽时退出；
#   2) 每 1s 采样（墙钟 + /proc/uptime 单调值，无 RTC 时不怕墙钟跳变）：
#        - systemctl list-jobs / running 服务（带超时与失败码；连续 2 次失败自动降级停调，
#          因为 PID1 切到 systemd-shutdown 后 D-Bus 不可用）；
#        - /proc 全量扫描：进程总数、Z 计数、D 态进程清单 pid:comm:wchan；
#        - PID1：comm/state/wchan/syscall 号/内核栈前 3 帧（判断卡在 umount / reboot syscall
#          还是设备 shutdwon / 内核里）；
#   3) 旁路内核消息：dmesg --follow-new 逐行追加（journald 死后内核的
#      "reboot: Restarting system"、驱动 shutdown 报错、panic 仍能落盘）；
#   4) 每轮 sync（关机窗口很短，硬复位/掉电前必须落盘）；写盘失败时把最后一行打到
#      /dev/kmsg 再退出。
#
# 本脚本由 teslausb-shutdown-trace.service 的 ExecStop 以 setsid 启动（KillMode=process，
# 单元 stop 不会杀它）。只观测，不参与任何关机决策。
# 环境变量仅用于单测：SHUTDOWN_TRACE_LOG / SHUTDOWN_TRACE_ROUNDS / SHUTDOWN_TRACE_INTERVAL。

LOG=${SHUTDOWN_TRACE_LOG:-/var/log/shutdown-trace.log}
MAX_ROUNDS=${SHUTDOWN_TRACE_ROUNDS:-300}      # 300 轮 × ~1.7s ≈ 8.5 分钟（sync+扫描开销）
INTERVAL=${SHUTDOWN_TRACE_INTERVAL:-1}
# v0.3.1.102（M171）：不在此 mv .1 轮转 —— 统一交 utils/log_rotator.py 按天切分

now() { date '+%Y-%m-%d %H:%M:%S'; }

emit() {
    # 追加一行；失败（例如 root 已只读）时把内容打到 kmsg 并返回非 0
    if printf '%s\n' "$1" >> "$LOG" 2>/dev/null; then
        return 0
    fi
    printf 'shutdown_trace: write %s failed, last=[%s]\n' "$LOG" "$1" > /dev/kmsg 2>/dev/null
    return 1
}

# ── 信号：不退出，只记录（systemd-shutdown 会 broadcast SIGTERM 给所有进程）──
on_sig() {
    emit "$(now) | === signal $1 received (ignored; keep sampling) ===" >/dev/null 2>&1 || true
    sync
}
trap 'on_sig TERM' TERM
trap 'on_sig INT' INT
trap 'on_sig HUP' HUP

boot8=$(cut -c1-8 /proc/sys/kernel/random/boot_id 2>/dev/null)
up0=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)
emit "$(now) | === trace start v2 (boot ${boot8:-?} uptime=${up0:-?} pid=$$ max_rounds=$MAX_ROUNDS interval=$INTERVAL) ===" || exit 0
sync

# ── 旁路内核消息（忽略 TERM；输出带内核单调时间戳，可与 up= 对齐）──
(
    trap '' TERM INT HUP
    dmesg --follow-new 2>/dev/null | while IFS= read -r kl; do
        printf 'K| %s\n' "$kl" >> "$LOG" 2>/dev/null
    done
) &
KMSG_PID=$!

sc_fail=0
sc_off=0
i=0
while [ "$i" -lt "$MAX_ROUNDS" ]; do
    up=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)
    ts=$(now)

    # systemctl：失败/超时累计 2 次后不再调用（PID1 切 systemd-shutdown 后 D-Bus 消失）
    jobs="-"; run="-"; sc=off
    if [ "$sc_off" -eq 0 ]; then
        raw_jobs=$(timeout -k 1 2 systemctl list-jobs --no-legend --no-pager 2>&1); rc_jobs=$?
        if [ "$rc_jobs" -eq 0 ]; then
            jobs=$(printf '%s\n' "$raw_jobs" | awk 'NF>=2 {printf "%s(%s) ", $1, $2}')
        elif [ "$rc_jobs" -eq 124 ]; then
            jobs="SYSTEMCTL_TIMEOUT"
        else
            jobs="SYSTEMCTL_RC$rc_jobs"
        fi
        raw_run=$(timeout -k 1 2 systemctl list-units --type=service --state=running --no-legend --no-pager 2>&1); rc_run=$?
        if [ "$rc_run" -eq 0 ]; then
            run=$(printf '%s\n' "$raw_run" | awk 'NF>=1 {printf "%s,", $1}')
        elif [ "$rc_run" -eq 124 ]; then
            run="SYSTEMCTL_TIMEOUT"
        else
            run="SYSTEMCTL_RC$rc_run"
        fi
        if [ "$rc_jobs" -ne 0 ] || [ "$rc_run" -ne 0 ]; then
            sc_fail=$((sc_fail + 1))
            sc="fail$sc_fail"
            if [ "$sc_fail" -ge 2 ]; then
                sc_off=1
                sc="${sc}->off"
            fi
        else
            sc=ok
            sc_fail=0
        fi
    fi

    # /proc 扫描：总数 + D 态清单(pid:comm:wchan) + Z 计数
    np=0; nz=0; dlist=""
    for p in /proc/[0-9]*; do
        [ -d "$p" ] || continue
        np=$((np + 1))
        st=$(cat "$p/stat" 2>/dev/null) || continue
        rest=${st##*) }
        state=${rest%% *}
        pid=${p#/proc/}
        case "$state" in
            D)
                comm=$(cat "$p/comm" 2>/dev/null)
                w=$(cat "$p/wchan" 2>/dev/null)
                dlist="${dlist}${pid}:${comm:-?}:D:${w:-?},"
                ;;
            Z) nz=$((nz + 1)) ;;
        esac
    done
    [ -n "$dlist" ] || dlist="none"

    # PID1：comm/state/wchan/syscall号/内核栈前3帧
    p1c=$(cat /proc/1/comm 2>/dev/null)
    p1st=$(cat /proc/1/stat 2>/dev/null); p1r=${p1st##*) }; p1s=${p1r%% *}
    p1w=$(cat /proc/1/wchan 2>/dev/null)
    p1sc=""
    if [ -r /proc/1/syscall ]; then
        read -r p1sc _ < /proc/1/syscall 2>/dev/null
    fi
    p1sk=$(head -3 /proc/1/stack 2>/dev/null | tr '\n' ';' | cut -c1-260)

    line="${ts} | up=${up:-?} | i=$i | sc=${sc} | np=${np} nz=${nz} | d=${dlist} | p1=${p1c:-?}:${p1s:-?}:w=${p1w:-?}:sc=${p1sc:-?} | p1stack=${p1sk:-none} | jobs=${jobs:-none} | running=${run:-none}"
    if ! emit "$line"; then
        # 根分区只读/日志不可写：不再空转
        break
    fi
    sync
    sleep "$INTERVAL"
    i=$((i + 1))
done

emit "$(now) | === trace end (rounds=$i uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null)) ===" || true
sync
kill "$KMSG_PID" 2>/dev/null
kill -9 "$KMSG_PID" 2>/dev/null   # 子 shell 已 trap '' TERM，必须 -9
exit 0

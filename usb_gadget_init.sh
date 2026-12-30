#!/bin/bash
# usb_gadget_init.sh - A7Z USB Gadget v9 (Present 模式只读挂载所有分区)
GADGET_NAME="tesla_usb"
GADGET_DIR="/sys/kernel/config/usb_gadget/$GADGET_NAME"
CONFIG_NAME="c.1"

# 全局互斥锁（M74）：gadget 生命周期唯一 owner 是 present_usb.sh/teslausb-mode；
# 历史遗留 usb-gadget.service 曾与其在开机并发执行本脚本、抢绑同一 UDC
# → U 盘瞬断 + dwc3 ep1out 写入被丢弃 → 车机退出哨兵。此锁为兜底：任何路径下
# 同一时刻只允许一个实例真正操作 gadget。
LOCK_FILE="/var/run/usb_gadget_init.lock"

LUN_DEVICES=("/dev/nvme0n1p2" "/dev/nvme0n1p3" "/dev/nvme0n1p4" "/dev/nvme0n1p5")
LUN_LABELS=("TESLACAM" "MUSIC" "LIGHTSHOW" "BOOMBOX")
# 分区 -> 挂载点映射
MOUNT_POINTS=(
    "/mnt/teslacam"
    "/mnt/music"
    "/mnt/lightshow"
    "/mnt/boombox"
)

green()  { echo -e "\e[32m$*\e[0m"; }
yellow() { echo -e "\e[33m$*\e[0m"; }
red()    { echo -e "\e[31m$*\e[0m"; }
die()    { red "X 致命错误: $*"; exit 1; }

# 该 UDC 是否被 tesla_usb 以外的 configfs gadget 占用（正常只有 tesla_usb 一个）
_udc_busy_elsewhere() {
    local u="$1" f g
    for f in /sys/kernel/config/usb_gadget/*/UDC; do
        [ -f "$f" ] || continue
        g="${f%/UDC}"; g="${g##*/}"
        [ "$g" = "$GADGET_NAME" ] && continue
        [ "$(cat "$f" 2>/dev/null | tr -d '[:space:]')" = "$u" ] && return 0
    done
    return 1
}

get_udc() {
    # 车机口优先：名字含 *xhci*（dwc3），**不再用 state=="not attached" 过滤**（M188）。
    # 实测：dwc3 UDC 解绑后 state 残留 configured、随后呈 default，永远 != "not attached"；
    # 旧逻辑切回 Present 时必然跳过 xhci，误选 4100000.udc-controller（sunxi USB2 UDC，
    # 非车机口）→ 车机识别不到；usb_guard 又基于同一错 UDC 自愈（L1 空转 / L2 restart
    # 再选错）→ 150s 后 L3 硬复位。只有开机首次（dwc3 刚注册、state 恰为 not attached）
    # 才选得对，所以此前只在「Edit → Present」切换时复现（2026-12-31）。
    local name state
    for name in $(ls -1 /sys/class/udc/ 2>/dev/null); do
        case "$name" in *xhci*|*dwc3*) ;; *) continue ;; esac
        if _udc_busy_elsewhere "$name"; then
            echo "    跳过被其它 gadget 占用的 UDC: $name" >&2
            continue
        fi
        echo "$name"; return 0
    done
    for name in $(ls -1 /sys/class/udc/ 2>/dev/null); do
        _udc_busy_elsewhere "$name" && continue
        state=$(cat "/sys/class/udc/$name/state" 2>/dev/null)
        [ "$state" = "not attached" ] && { echo "$name"; return 0; }
    done
    for name in $(ls -1 /sys/class/udc/ 2>/dev/null); do
        _udc_busy_elsewhere "$name" && continue
        echo "$name"; return 0
    done
    return 1
}

cleanup() {
    [ -d "$GADGET_DIR" ] || return 0
    echo "" > "$GADGET_DIR/UDC" 2>/dev/null || true
    sleep 1
    rm -f "$GADGET_DIR/configs/$CONFIG_NAME/"* 2>/dev/null || true
    rmdir "$GADGET_DIR/configs/$CONFIG_NAME" 2>/dev/null || true
    for i in 0 1 2 3; do rmdir "$GADGET_DIR/functions/mass_storage.usb0/lun.$i" 2>/dev/null || true; done
    rmdir "$GADGET_DIR/functions/mass_storage.usb0" 2>/dev/null || true
    rmdir "$GADGET_DIR/strings/0x409" 2>/dev/null || true
    rmdir "$GADGET_DIR" 2>/dev/null || true
}

# 只读挂载所有分区（Present 模式：Tesla 通过 USB 写入，A7Z 本地只读读取）
remount_all_ro() {
    green "  重新只读挂载分区（本地访问）..."
    for i in "${!LUN_DEVICES[@]}"; do
        dev="${LUN_DEVICES[$i]}"
        mp="${MOUNT_POINTS[$i]}"
        [ -z "$mp" ] && continue
        mkdir -p "$mp"
        # 检查是否已 RO 挂载，是则跳过（保持已有挂载）
        if mountpoint -q "$mp" 2>/dev/null; then
            fm=$(findmnt -n -o OPTIONS "$mp" 2>/dev/null)
            if echo "$fm" | grep -q "ro"; then
                green "    $mp (ro) 已挂载，保持"
                continue
            fi
        fi
        # 先尝试 umount（可能之前已挂载 RW）
        umount "$dev" 2>/dev/null || umount -l "$mp" 2>/dev/null || true
        sleep 0.5
        # 只读挂载；失败说明 Tesla 正在写入，跳过
        if mount -o ro,noatime "$dev" "$mp" 2>/dev/null; then
            green "    $dev -> $mp (ro)"
        else
            yellow "    $mp 跳过 (设备忙，Tesla 可能正在写入)"
        fi
    done
}

start_gadget() {
    green "=== USB Gadget v9 (Present 模式，全分区只读挂载) ==="

    # Present 模式不得有 Samba 持有分区（架构总览 §2：两边同时写 exFAT 必损坏）。
    # 收在此处而非各调用点：present_usb.sh（开机）、misc_routes 手动切 Present、
    # auto_present_service 超时自动切回——三条路径全都经过本函数（M74 单 owner 思想）。
    # 必须在「步骤 5 卸载分区」之前：smbd 若持着 p2 句柄，umount 会失败退 umount -l，
    # 旧 rw superblock 仍在写，与车机形成双写（M102 家族）。
    systemctl stop smbd nmbd 2>/dev/null || true

    echo "  步骤 1/9: ConfigFS..."
    mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config

    echo "  步骤 2/9: 加载内核模块..."
    modprobe libcomposite 2>/dev/null && echo "    libcomposite" || true
    modprobe usb_f_mass_storage 2>/dev/null && echo "    usb_f_mass_storage" || true

    echo "  步骤 3/9: 清理旧配置..."
    cleanup; sleep 1

    echo "  步骤 4/9: 检测 UDC 控制器..."
    UDC=$(get_udc)
    [ -z "$UDC" ] && die "未找到可用 UDC"
    green "    选中: $UDC"

    echo "  步骤 5/9: 卸载分区..."
    for dev in "${LUN_DEVICES[@]}"; do
        mp=$(findmnt -n -o TARGET "$dev" 2>/dev/null)
        # TeslaCam (nvme0n1p2) 保持 RO 挂载，不卸载（允许与 Gadget LUN 共存）
        if [ "$dev" = "/dev/nvme0n1p2" ]; then
            fm=$(findmnt -n -o OPTIONS "$dev" 2>/dev/null)
            if echo "$fm" | grep -q "ro"; then
                green "    保留 TeslaCam RO 挂载（与 Gadget 共享）"
                continue
            fi
        fi
        [ -n "$mp" ] && umount "$dev" 2>/dev/null || umount -l "$dev" 2>/dev/null || true
    done
    sync; sleep 3

    echo "  步骤 6/9: 验证分区已释放..."
    for dev in "${LUN_DEVICES[@]}"; do
        sn=$(basename "$dev")
        # TeslaCam 允许 RO 挂载与 Gadget 共存
        if [ "$dev" = "/dev/nvme0n1p2" ]; then
            fm=$(findmnt -n -o OPTIONS "$dev" 2>/dev/null)
            if echo "$fm" | grep -q "ro"; then
                green "    TeslaCam RO 挂载正常，继续"
                continue
            fi
        fi
        findmnt "$dev" &>/dev/null && die "$dev 仍在挂载中"
        h=$(ls /sys/block/nvme0n1/"$sn"/holders 2>/dev/null)
        [ -n "$h" ] && die "$dev 被占用: $h"
        echo "    $dev 空闲"
    done

    echo "  步骤 7/9: 创建 USB Gadget..."
    mkdir -p "$GADGET_DIR"
    echo "0x1d6b" > "$GADGET_DIR/idVendor"
    echo "0x0104" > "$GADGET_DIR/idProduct"
    echo "0x0100" > "$GADGET_DIR/bcdDevice"
    echo "0x0200" > "$GADGET_DIR/bcdUSB"
    mkdir -p "$GADGET_DIR/strings/0x409"
    echo "Radxa"          > "$GADGET_DIR/strings/0x409/manufacturer"
    echo "TeslaUSB A7Z"   > "$GADGET_DIR/strings/0x409/product"
    echo "A7Z-TESLA-0001" > "$GADGET_DIR/strings/0x409/serialnumber"

    echo "  步骤 8/9: 绑定分区 (nofua=1, removable=1)..."
    # 设备就绪闸（2026-12-13，M168）：nvme 分区不在 fstab（全靠脚本挂载），开机早期
    # 可能尚未枚举完成。LUN 绑定到不存在的设备会静默失败（下面的 continue 不中止）
    # → gadget 照样绑 UDC，车机看到一个「缺盘的空 U 盘」。
    # 放在此处而非 systemd 单元：present_usb（开机）/ misc_routes（手动切）/
    # auto_present（超时自动切回）/ usb_guard L2 四条路径都经过本函数，一处覆盖全部。
    # 实测 p2..p5 在 +4.58s 出现，正常情况零等待。
    for dev in "${LUN_DEVICES[@]}"; do
        _wn=0
        while [ ! -b "$dev" ] && [ "$_wn" -lt 60 ]; do
            sleep 0.5
            _wn=$((_wn + 1))
        done
        [ -b "$dev" ] || yellow "    $dev 未就绪（已等 30s，仍继续）"
    done
    mkdir -p "$GADGET_DIR/functions/mass_storage.usb0"
    for i in "${!LUN_DEVICES[@]}"; do
        device="${LUN_DEVICES[$i]}"
        label="${LUN_LABELS[$i]}"
        lun_dir="$GADGET_DIR/functions/mass_storage.usb0/lun.$i"
        mkdir -p "$lun_dir"
        echo "$device" > "$lun_dir/file" || { red "    LUN $i 绑定失败"; continue; }
        echo "$label"  > "$lun_dir/inquiry_string" 2>/dev/null || true
        echo 0         > "$lun_dir/ro"              2>/dev/null || true
        echo 1         > "$lun_dir/removable"       2>/dev/null || true
        echo 1         > "$lun_dir/nofua"           2>/dev/null || true
        green "    LUN $i: $device -> $label"
    done

    echo "  步骤 9/9: 激活 Gadget..."
    mkdir -p "$GADGET_DIR/configs/$CONFIG_NAME"
    ln -sf "$GADGET_DIR/functions/mass_storage.usb0" "$GADGET_DIR/configs/$CONFIG_NAME/"
    sleep 1
    # M68 可重入加固：UDC 已绑定（上次运行的 gadget 仍在）时先解绑，避免 EBUSY
    # v9 修正 D3：原 `[ -s UDC ]` 会把 `echo ""` 写入的 1 字节换行误判为"已绑定"
    # （日志里"检测到 UDC 已绑定 ()"的空括号即此），导致每次必然多做一次无谓解绑。
    # 改为去掉空白字符后判非空，只有真正绑定了控制器才解绑。
    _udc_cur="$(cat "$GADGET_DIR/UDC" 2>/dev/null | tr -d '[:space:]')"
    if [ -n "$_udc_cur" ]; then
        yellow "  检测到 UDC 已绑定 ($_udc_cur)，先解绑..."
        echo "" > "$GADGET_DIR/UDC" 2>/dev/null || true
        sleep 1
    fi
    echo "$UDC" > "$GADGET_DIR/UDC" || die "UDC 绑定失败"
    sleep 2
    [ "$(cat "$GADGET_DIR/UDC" 2>/dev/null)" = "$UDC" ] || die "UDC 验证失败"

    # === 关键修复：重新只读挂载所有分区 ===
    remount_all_ro

    # 写模式标志（v0.3.1.64，教训 M103）：让 /tmp/teslausb_mode 始终反映**真实意图**。
    # usb_guard 靠它区分「gadget 故意解绑(Edit)」与「链路卡死」，从而不再在 Edit
    # 模式下误判故障、跑 restart 把 cam 打回只读；auto_present_service 也是走本脚本
    # 切回 Present，若不写标志会留下 stale 'edit' 反而挡住真实自愈。
    echo "present" > /tmp/teslausb_mode 2>/dev/null || true

    green ""
    green "  USB Gadget 已激活! UDC=$UDC (nofua)"
    green "  连接特斯拉车机或 PC 即可识别"
    echo ""
    for i in "${!LUN_DEVICES[@]}"; do
        echo "    LUN $i: ${LUN_DEVICES[$i]} -> ${LUN_LABELS[$i]}"
    done
    yellow ""
    yellow "  提示: 所有分区已只读挂载到 /mnt/*，Web 界面可正常访问"
    yellow "  恢复: sudo bash $0 stop"
}

stop_gadget() {
    echo "停止 USB Gadget..."

    # 先写模式标志（v0.3.1.64，教训 M103）：切到 Edit（gadget 故意解绑）后立刻
    # 声明意图，usb_guard 才不会把「线在位 + UDC 未配置」误判成链路卡死。
    echo "edit" > /tmp/teslausb_mode 2>/dev/null || true

    # 先卸载本地只读挂载
    for mp in "${MOUNT_POINTS[@]}"; do
        mountpoint -q "$mp" && umount -l "$mp" 2>/dev/null || true
    done

    cleanup
    sync; sleep 2

    # fsck 非 TeslaCam 分区（p3/p4/p5 由 A7Z 管理，需 fsck）
    # TeslaCam (p2) 由 Tesla 车机写入，A7Z 运行 fsck 可能修改其文件系统元数据，
    # 导致车机 "其他" 容量显示异常。Tesla 车机会自行处理 fsck。
    echo "exFAT 检查（跳过 TeslaCam，仅检查 A7Z 管理的分区）..."
    for dev in /dev/nvme0n1p3 /dev/nvme0n1p4 /dev/nvme0n1p5; do
        if fsck.exfat -y "$dev" 2>/dev/null; then
            echo "  OK $dev"
        else
            echo "  SKIP $dev"
        fi
    done

    # 恢复挂载: TeslaCam 始终只读（A7Z 仅读取，不写入 TeslaCam 分区）
    # 先挂载 TeslaCam ro，再 mount -a 挂载其余分区（已挂载的 TeslaCam 会被跳过）
    mkdir -p /mnt/teslacam /mnt/music /mnt/lightshow /mnt/boombox
    mount -o ro,noatime /dev/nvme0n1p2 /mnt/teslacam 2>/dev/null || true
    mount -a 2>/dev/null || true
    swapon -a 2>/dev/null || true
    green "已停止，TeslaCam 已只读挂载，其他分区已恢复读写"
}

show_status() {
    echo "=== USB Gadget v9 ==="
    if [ -d "$GADGET_DIR" ]; then
        UDC=$(cat "$GADGET_DIR/UDC" 2>/dev/null || echo "未绑定")
        echo "  UDC: $UDC"
        for i in 0 1 2 3; do
            f="$GADGET_DIR/functions/mass_storage.usb0/lun.$i/file"
            if [ -f "$f" ]; then
                dev=$(cat "$f" 2>/dev/null || echo "?")
                nofua=$(cat "$GADGET_DIR/functions/mass_storage.usb0/lun.$i/nofua" 2>/dev/null || echo "?")
                echo "  LUN $i: $dev -> ${LUN_LABELS[$i]:-?} (nofua=$nofua)"
            fi
        done
        # 显示本地只读挂载状态
        echo "  本地挂载状态:"
        for i in "${!MOUNT_POINTS[@]}"; do
            mp="${MOUNT_POINTS[$i]}"
            if mountpoint -q "$mp" 2>/dev/null; then
                ro=$(findmnt -n -o OPTIONS "$mp" 2>/dev/null | grep -o 'ro' | head -1)
                echo "    $mp: 已挂载 ${ro:+($ro)}"
            else
                echo "    $mp: 未挂载"
            fi
        done
        green "  运行中"
    else
        yellow "  未运行"
        for dev in "${LUN_DEVICES[@]}"; do
            mp=$(findmnt -n -o TARGET "$dev" 2>/dev/null || echo "未挂载")
            echo "  $dev: $mp"
        done
    fi
}

# ── 全局互斥（M74）：同一时刻只允许一个实例操作 gadget ──
# flock -n 非阻塞：若已有实例在跑（含并发 start/restart），直接让行，避免抢绑。
# 正常单 owner 流程（present_usb.sh 独占）不会命中此分支。
# 失败开放（fail-open）：锁文件若打不开（异常环境），不加锁照常执行 —— 避免
# "锁不可用 → gadget 永不初始化 → 车机读不到 U 盘" 的连带故障。
if exec 9>"$LOCK_FILE" 2>/dev/null; then
    if ! flock -n 9; then
        yellow "检测到另一 usb_gadget_init 实例正在运行，跳过本次调用（防并发抢绑，M74）"
        exit 0
    fi
fi

case "${1:-start}" in
    start)   start_gadget ;;
    stop)    stop_gadget ;;
    status)  show_status ;;
    # restart 常被 usb_guard L2 调用：stop_gadget 会对 p3/p4/p5 跑 fsck.exfat -y，
    # 而 Samba 可能正持着 /mnt/music 的句柄（Edit 下共享）——必须先停 Samba 再卸载/fsck，
    # 否则等于对「仍被持有的文件系统」做修复（M102 家族）。start_gadget 内的 stop 此时幂等。
    restart) systemctl stop smbd nmbd 2>/dev/null || true; stop_gadget; sleep 2; start_gadget ;;
    *)       echo "用法: $0 {start|stop|status|restart}" ;;
esac

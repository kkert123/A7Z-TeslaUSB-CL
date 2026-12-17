#!/usr/bin/env python3
"""风扇温控服务 — 独立于看门狗，每5秒根据温度调整风扇转速

分工（v0.4.0.4，R9 实测）：
  - 本服务是风扇唯一 writer：按 data/fan_curve.json 曲线写 hwmon pwm1（低速常转）
  - 接管方式：把绑定了 pwm-fan cooling device 的 thermal zone policy 切到
    user_space（内核不再对非 critical trip 调 governor→set_cur_state，因此不会
    再把 pwm1 覆盖回 cooling-levels[0]=0）。critical trip（110°C 关机）由
    thermal core 独立处理，不受 policy 影响；zone5/6 的 idle 注入仍按 70/90°C 生效。
  - 接管失败（policy 不可写/回读不符）→ 本服务不写 pwm1，完全让内核 step_wise
    控风扇，避免两个 writer 互抢。
  - pwm1_enable：pwm-fan 驱动的电源模式（0=off/off，1=pwm off/reg on，
    2=pwm on/reg on，3=off/off），不是 manual/auto；本服务固定写 2。
  - A7Z 无转速传感器（hwmon 只有 pwm1/pwm1_enable，无 fan1_input），页面显示
    PWM 占空比。
"""
import glob, json, os, time

PWM_PATH = None
PWM_ENABLE_PATH = None
TEMP_PATH = None
CURVE_FILE = '/opt/radxa_data/teslausb/data/fan_curve.json'

LOWEST_PWM_DEFAULT = 90  # R9 实测 50/255(≈20%) 在该风扇临界起转区会"转一下停一下"

_mode = None             # 已写入的 pwm1_enable 值（None=尚未设置）
_own_state = None        # 接管状态：None=未检测，True=已接管，False=接管失败（让位内核）


def _find_hwmon():
    """自动检测 PWM 和温度路径。

    PWM 按 hwmon name == 'pwmfan' 匹配，不写死序号 —— R5 上 pwmfan 是 hwmon9，
    R9 上变成 hwmon1（hwmon 枚举顺序随机）。
    """
    global PWM_PATH, PWM_ENABLE_PATH, TEMP_PATH
    candidates = []
    for base in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
        pwm = os.path.join(base, 'pwm1')
        if not os.path.exists(pwm):
            continue
        name = ''
        try:
            with open(os.path.join(base, 'name'), 'r') as f:
                name = f.read().strip()
        except Exception:
            pass
        candidates.append((name, pwm))
    chosen = None
    for name, pwm in candidates:
        if name == 'pwmfan':
            chosen = pwm
            break
    if not chosen and candidates:
        chosen = candidates[0][1]
    if chosen:
        PWM_PATH = chosen
        en = os.path.join(os.path.dirname(chosen), 'pwm1_enable')
        PWM_ENABLE_PATH = en if os.path.exists(en) else None
    # CPU 温度
    for tp in ['/sys/class/thermal/thermal_zone0/temp', '/sys/class/hwmon/hwmon0/temp1_input']:
        if os.path.exists(tp):
            TEMP_PATH = tp
            break


def _set_pwm_mode(mode):
    """设置 pwm-fan 电源模式（2=pwm on/reg on）。仅在变化时写一次。

    旧内核没有 pwm1_enable 文件时跳过，保持原行为（R5 兼容）。
    """
    global _mode
    if _mode == mode:
        return
    if not PWM_ENABLE_PATH:
        _mode = mode
        return
    try:
        with open(PWM_ENABLE_PATH, 'w') as f:
            f.write(str(mode))
        _mode = mode
    except Exception:
        pass


def _ensure_fan_ownership():
    """确保内核 thermal 不再改写 pwm1（把绑定 pwm-fan 的 zone policy 切 user_space）。

    返回 True = 本服务可安全写 pwm1（已接管，或系统里根本没有 pwm-fan cooling device）；
    返回 False = 接管失败，调用方必须让位（不写 pwm1）。
    """
    global _own_state
    pwm_cdevs = set()
    for p in glob.glob('/sys/class/thermal/cooling_device*/type'):
        try:
            with open(p, 'r') as f:
                if f.read().strip() == 'pwm-fan':
                    pwm_cdevs.add(os.path.basename(os.path.dirname(p)))
        except Exception:
            pass
    if not pwm_cdevs:
        _own_state = True
        return True

    bound_zones = []
    for z in sorted(glob.glob('/sys/class/thermal/thermal_zone*')):
        for c in glob.glob(os.path.join(z, 'cdev*')):
            base = os.path.basename(c)
            if base.endswith('_trip_point') or base.endswith('_weight'):
                continue
            try:
                target = os.path.basename(os.path.realpath(c))
            except Exception:
                continue
            if target in pwm_cdevs:
                bound_zones.append(z)
                break
    if not bound_zones:
        _own_state = True
        return True

    ok = True
    for z in bound_zones:
        policy_path = os.path.join(z, 'policy')
        try:
            with open(policy_path, 'r') as f:
                cur = f.read().strip()
            if cur != 'user_space':
                with open(policy_path, 'w') as f:
                    f.write('user_space')
                with open(policy_path, 'r') as f:
                    cur = f.read().strip()
            if cur != 'user_space':
                ok = False
        except Exception:
            ok = False

    if ok != _own_state:
        if ok:
            print(f'[fan_control] claimed fan control: zones={[os.path.basename(z) for z in bound_zones]} policy=user_space', flush=True)
        else:
            print(f'[fan_control] WARN: cannot set user_space on {bound_zones}; yield to kernel thermal (pwm1 not written)', flush=True)
        _own_state = ok
    return ok


def _read_temp():
    try:
        with open(TEMP_PATH, 'r') as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


def _load_curve():
    defaults = {
        'curve': [
            {'temp': 55, 'pwm': 102},
            {'temp': 60, 'pwm': 170},
            {'temp': 65, 'pwm': 210},
            {'temp': 70, 'pwm': 255},
        ],
        'lowest_pwm': LOWEST_PWM_DEFAULT,
    }
    try:
        with open(CURVE_FILE, 'r') as f:
            saved = json.load(f)
        if saved.get('curve'):
            return saved
    except Exception:
        pass
    return defaults


def apply_curve():
    """读温度 + 匹配曲线 + 写 PWM（先确认已接管 thermal 控制权，失败则让位内核）"""
    if not PWM_PATH or not TEMP_PATH:
        _find_hwmon()
    if not PWM_PATH or not TEMP_PATH:
        return
    try:
        if not _ensure_fan_ownership():
            return
        temp = _read_temp()
        if temp is None:
            return
        _set_pwm_mode(2)
        curve = _load_curve()
        target = curve.get('lowest_pwm', LOWEST_PWM_DEFAULT)
        for entry in sorted(curve.get('curve', []), key=lambda e: e['temp']):
            if temp >= entry['temp']:
                target = entry['pwm']
        with open(PWM_PATH, 'w') as f:
            f.write(str(target))
    except Exception:
        pass


if __name__ == '__main__':
    _find_hwmon()
    print(f'[fan_control] PWM={PWM_PATH} ENABLE={PWM_ENABLE_PATH} TEMP={TEMP_PATH}')
    while True:
        apply_curve()
        time.sleep(5)

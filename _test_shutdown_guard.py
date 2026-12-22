"""关机期看门狗守护的离线测试（v0.3.1.101 / M169）。

真机验证代价是「整机复位」，所以这条逻辑必须先在离线证明：
  1) 确认是关机：继续喂狗、**不** magic close（否则卡死无兜底）
  2) 只是 stop/restart 服务：仍走 magic close（M107：否则一次 restart 就整机复位）
  3) 已决定重启（_want_reboot）：既不喂狗也不 close，保持原样
  4) fork 成功后父进程必须**立即返回**（否则每次正常重启都多等 60s）
"""
import os
import sys
import time
import types

# Windows 上没有 fcntl；hardware_watchdog 顶层 import fcntl，需先注入桩
if 'fcntl' not in sys.modules:
    _f = types.ModuleType('fcntl')
    _f.ioctl = lambda *a, **k: 0
    sys.modules['fcntl'] = _f

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hardware_watchdog as hw  # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('PASS  %s' % name)
    else:
        FAIL += 1
        print('FAIL  %s' % name)


def make(grace=0.2, spawn=False):
    w = hw.HardwareWatchdog()
    w.SHUTDOWN_FEED_SECONDS = grace
    w.watchdog_fd = 1                      # 占位，不真正打开设备
    events = []
    w.pet_watchdog = lambda: (events.append('feed'), True)[1]
    w.stop_watchdog = lambda: events.append('close')
    # 测试环境不真的 fork（Windows 无 fork，且断言需同进程）
    w._spawn_shutdown_feeder = lambda: spawn
    return w, events


# ── 1. 关机（内联喂狗路径）──
w, ev = make(grace=0.2)
w.feed_through_shutdown('SIGTERM')
check('关机时保持武装：有喂狗', 'feed' in ev)
check('关机时保持武装：**没有** magic close', 'close' not in ev)

# ── 2. fork 成功后父进程立即返回 ──
w, ev = make(grace=5, spawn=True)
t0 = time.monotonic()
w.feed_through_shutdown('SIGTERM')
elapsed = time.monotonic() - t0
check('fork 成功后父进程立即返回（不拖慢正常重启）', elapsed < 1.0)
check('fork 成功后父进程不自己喂狗', 'feed' not in ev)

# ── 3. 关机判定 ──
w, _ = make()
_orig_exists = hw.os.path.exists
hw.os.path.exists = lambda p: (p == '/run/nologin')
check('/run/nologin 存在 → 判定为关机', w._system_is_shutting_down())
hw.os.path.exists = lambda p: False


class _R:
    def __init__(self, out):
        self.stdout = out


_orig_run = hw.subprocess.run
hw.subprocess.run = lambda *a, **k: _R('stopping\n')
check('is-system-running=stopping → 判定为关机', w._system_is_shutting_down())
hw.subprocess.run = lambda *a, **k: _R('running\n')
check('is-system-running=running → 不判为关机（restart 服务）', not w._system_is_shutting_down())


def _boom(*a, **k):
    raise OSError('no systemctl')


hw.subprocess.run = _boom
check('systemctl 异常 → 保守判为「非关机」', not w._system_is_shutting_down())
hw.subprocess.run = _orig_run
hw.os.path.exists = _orig_exists

# ── 4. 分派逻辑（直接调方法，不装真信号）──
def dispatch(want_reboot=False, shutting=True, spawn=False):
    w, ev = make(grace=0.1, spawn=spawn)
    w._want_reboot = want_reboot
    w._system_is_shutting_down = lambda: shutting
    w.handle_stop_signal('SIGTERM')
    return ev


check('关机路径：走了喂狗', 'feed' in dispatch(shutting=True))
check('关机路径：没有 magic close', 'close' not in dispatch(shutting=True))
check('非关机（restart 服务）：走 magic close', dispatch(shutting=False) == ['close'])
check('已决定重启：既不喂狗也不 close', dispatch(want_reboot=True, shutting=True) == [])
check('关机 + fork 成功：父进程不喂狗也不 close', dispatch(shutting=True, spawn=True) == [])

# ── 4b. 喂狗子进程信号行为（v0.3.1.104 / M173）──
class _ChildExit(BaseException):
    """模拟 os._exit：继承 BaseException，不被子进程主体里的 except Exception 吞掉。"""
    def __init__(self, code=0):
        self.code = code


def run_child(grace=0.05, feed_fn=None, feed_done=0.0):
    w, ev = make(grace=grace)
    handlers, ignored = {}, []
    orig_exit = hw._exit_child
    orig_signal = hw.signal.signal
    orig_setsid = getattr(hw.os, 'setsid', None)

    def fake_exit(code=0):
        raise _ChildExit(code)

    def fake_signal(sig, handler):
        if handler is hw.signal.SIG_IGN:
            ignored.append(sig)
        else:
            handlers[sig] = handler

    hw._exit_child = fake_exit
    hw.signal.signal = fake_signal
    if orig_setsid is not None:
        hw.os.setsid = lambda: None
    if feed_fn is not None:
        w._feed_loop = lambda s: feed_fn(handlers)
    else:
        w._feed_loop = lambda s: (ev.append('feed'), time.sleep(feed_done))
    # B（v0.4.0.7）：停喂后子进程会驻留不退出；离线测试覆写为空（否则测试挂住）
    w._shutdown_feeder_hold = lambda: ev.append('hold')
    raised = None
    try:
        try:
            w._shutdown_feeder_child_main()
        except _ChildExit as e:
            raised = e
    finally:
        hw._exit_child = orig_exit
        hw.signal.signal = orig_signal
        if orig_setsid is not None:
            hw.os.setsid = orig_setsid
    return w, ev, handlers, ignored, raised


# 正常路径：喂满窗口后停喂并驻留（不退出、不 magic close）
w, ev, handlers, ignored, raised = run_child(grace=0.01)
check('子进程：窗口结束停喂并驻留（不退出，不 magic close）',
      raised is None and 'feed' in ev and 'hold' in ev and 'close' not in ev)
check('子进程：安装了 SIGTERM 处理器（不再 SIG_IGN）',
      getattr(hw.signal, 'SIGTERM', None) in handlers)
check('子进程：SIGINT 仍忽略（避免再 fork 一代）',
      getattr(hw.signal, 'SIGINT', None) in ignored)
if getattr(hw.signal, 'SIGHUP', None) is not None:
    check('子进程：SIGHUP 仍忽略',
          getattr(hw.signal, 'SIGHUP', None) in ignored)

# 收到 SIGTERM（systemd-shutdown broadcast）→ B：只停喂、不退出、不 close
t0 = time.monotonic()
w, ev, handlers, ignored, raised = run_child(
    grace=30, feed_fn=lambda hs: hs[getattr(hw.signal, 'SIGTERM')](15, None))
check('子进程：收到 SIGTERM **不退出**（fd 保持打开）',
      raised is None and 'hold' in ev and (time.monotonic() - t0) < 1.0)
check('子进程：收到 SIGTERM 置位停止喂狗标记', w._shutdown_stop_feed is True)
check('子进程：SIGTERM 不 magic close', 'close' not in ev)

# _feed_loop：停喂标记置位后立即返回，不再 pet
w, ev = make(grace=5)
w._shutdown_stop_feed = True
t0 = time.monotonic()
w._feed_loop(5)
check('_feed_loop：停喂标记置位后立即返回且不再喂狗',
      (time.monotonic() - t0) < 0.5 and 'feed' not in ev)

# ── 5. 常量合理性 ──
check('喂狗窗口 > 0 且不超 2 分钟', 0 < hw.SHUTDOWN_FEED_SECONDS <= 120)
check('喂狗窗口远大于历史正常关机（22s）', hw.SHUTDOWN_FEED_SECONDS > 22)

print('\n%d PASS / %d FAIL' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)

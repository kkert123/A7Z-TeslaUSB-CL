"""upgrade_service.py — 一键升级与回退

用法:
    from upgrade_service import do_upgrade, do_rollback, restart_service
    ok, msg = do_upgrade(version, asset_url, sha256, sig_url)
    ok, msg = do_rollback()
"""

import os
import json
import re
import hashlib
import tarfile
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime
import config

DEPLOY_BASE = "/opt/radxa_data"
SYMLINK = os.path.join(DEPLOY_BASE, "teslausb")
BACKUP_DIR = os.path.join(DEPLOY_BASE, "teslausb-backups")  # 旧版目录级备份（v0.3.1.35 起废弃，仅迁移/兼容扫描）
BAK_DIR = os.path.join(DEPLOY_BASE, "teslausb-bak")         # v0.3.1.35：运行版本压缩包备份（tar.gz + .sha256）
BAK_KEEP = 5                                                 # teslausb-bak 保留压缩包数量（v0.3.1.74：10→5）
MIN_BACKUP_BYTES = 200 * 1024                                    # 备份包体积下限（M139）
VERSION_DIR_KEEP = 5                                         # 版本目录保留数量（v0.3.1.74）
SHARED_DIR = os.path.join(DEPLOY_BASE, "shared")             # 跨版本共享目录（v0.3.1.74）
SHARED_THUMBNAILS = os.path.join(SHARED_DIR, "thumbnails")   # 缩略图唯一存放位置
KEEP_TMP_PREFIX = "upgrade-keep-"                            # 升级临时目录前缀（沿用 /tmp）
KEEP_TMP_MIN_AGE = 300                                       # 清理遗留临时目录的最小年龄（秒）
VERSION_FILE = os.path.join(config.DATA_DIR, "version_history.json")

# 备份打包时排除的运行时产物（白名单：仅打包代码 + config + data）
BACKUP_EXCLUDE_DIRS = {"__pycache__", "venv", ".git", "thumbnails", "logs", "gif_cache", "backups", "_deploy"}
BACKUP_EXCLUDE_EXT = {".pyc", ".log", ".tmp"}
BACKUP_EXCLUDE_FILES = {".DS_Store", "thumbs.db"}

# 升级进度文件（v0.3.1.34：前端轮询真实进度，替代模拟进度）
UPGRADE_PROGRESS_FILE = "/var/run/upgrade_progress.json"


def _write_progress(step: str, pct: int):
    """写入升级进度（前端每 1s 轮询展示真实步骤）"""
    try:
        with open(UPGRADE_PROGRESS_FILE, "w") as f:
            json.dump({"step": step, "progress": pct}, f)
    except Exception:
        pass


def _clear_progress():
    """升级结束（成功/失败）清除进度文件"""
    try:
        if os.path.exists(UPGRADE_PROGRESS_FILE):
            os.remove(UPGRADE_PROGRESS_FILE)
    except Exception:
        pass


def get_upgrade_progress():
    """读取当前升级进度（供 GET /api/version/upgrade/progress）"""
    try:
        with open(UPGRADE_PROGRESS_FILE) as f:
            return json.load(f)
    except Exception:
        return None


def _run(cmd_args, timeout=120):
    """执行命令，返回 (returncode, stdout, stderr)"""
    r = subprocess.run(cmd_args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def get_current_version_dir():
    if os.path.islink(SYMLINK):
        target = os.readlink(SYMLINK)
        return target if os.path.isabs(target) else os.path.join(DEPLOY_BASE, target)
    if os.path.isdir(SYMLINK):
        return SYMLINK
    return None


# ═══════════════════════════════════════════════════════════════
# 升级流程
# ═══════════════════════════════════════════════════════════════

class UserDataError(Exception):
    """用户配置/数据搬迁失败。

    调用方**必须中止升级**：此时软链还没切，中止是安全的；
    继续下去就会拿"半份配置"跑新版本（2026-11-10 实证）。
    """


# 文件名像临时产物的不参与"完整性"判定（在线写入会不断产生/消失）
_TMP_NAME_RE = re.compile(r'^\.|\.tmp(\.|$)|~$|\.swp$')


def _warn(msg):
    print("[upgrade] " + msg, flush=True)


def _required_names(directory):
    """取"必须存在"的文件相对路径集合（排除临时文件）。"""
    out = set()
    for root, _dirs, files in os.walk(directory):
        rel = os.path.relpath(root, directory)
        for f in files:
            if _TMP_NAME_RE.search(f):
                continue
            out.add(f if rel == "." else os.path.join(rel, f))
    return out


def _assert_copied(src_dir, dst_dir, what):
    """校验 dst 覆盖了 src 的全部"必须存在"文件。缺一个就抛错（不再静默）。"""
    if not os.path.isdir(dst_dir):
        raise UserDataError('%s 备份目录不存在' % what)
    missing = sorted(_required_names(src_dir) - _required_names(dst_dir))
    if missing:
        raise UserDataError('%s 备份不完整，缺 %d 个文件（如 %s）'
                            % (what, len(missing), ', '.join(missing[:3])))


def _sqlite_ok(path):
    try:
        conn = sqlite3.connect(path, timeout=2)
        try:
            row = conn.execute('PRAGMA quick_check').fetchone()
            return bool(row) and str(row[0]).lower() == 'ok'
        finally:
            conn.close()
    except Exception:
        return False


def _checkpoint_sqlite(directory):
    """尽量把 WAL 落盘。失败不致命——复制时 -wal/-shm 会一起带走。

    WAL 模式下 .db 与 -wal 是两个文件，在线复制顺序不定；能 checkpoint 就先并回去，
    把"表只存在于 WAL 里"的概率降到最低（2026-11-10：delete_queue 表就是这样消失的）。
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not name.endswith('.db'):
            continue
        try:
            conn = sqlite3.connect(os.path.join(directory, name), timeout=2)
            try:
                conn.execute('PRAGMA wal_checkpoint(FULL)')
            finally:
                conn.close()
        except Exception:
            pass


def _verify_sqlite_copies(src_dir, dst_dir):
    """复制出来的每个 .db 做 quick_check；坏了就用 VACUUM INTO 从源库重出一致快照。

    只校验"复制件"不够——复制件可能恰好缺表，所以坏了要重建；重建后仍坏才抛错。
    """
    for root, _dirs, files in os.walk(dst_dir):
        for f in files:
            if not f.endswith('.db'):
                continue
            dst = os.path.join(root, f)
            if _sqlite_ok(dst):
                continue
            rel = os.path.relpath(dst, dst_dir)
            src = os.path.join(src_dir, rel)
            _warn('%s 的 SQLite 复制件校验未通过，改用 VACUUM INTO 重建' % rel)
            try:
                for p in (dst, dst + '-wal', dst + '-shm'):
                    if os.path.exists(p):
                        os.unlink(p)
                conn = sqlite3.connect(src, timeout=3)
                try:
                    conn.execute('VACUUM INTO ?', (dst,))
                finally:
                    conn.close()
            except Exception as exc:
                raise UserDataError('%s 的数据一致性快照失败：%s' % (rel, exc))
            if not _sqlite_ok(dst):
                raise UserDataError('%s 的数据复制后仍不完整（SQLite 校验未通过）' % rel)


def _save_user_data(base_dir):
    """保存 config/、data/、static/thumbnails/ **以及根 config.json** 到临时目录，供升级后恢复。

    v0.3.1.84（M139）：失败**必须抛 UserDataError**，不再 `except: pass`。
    旧实现吞掉异常后会留下半份备份，恢复时把完整配置覆盖成半份，且全程零报错——
    现场表现就是"升级后企微 key 全空、守护线程起不来、sqlite 丢表"。

    v0.3.1.92（M149）：补上**根目录 `config.json`**。它一直是用户数据，却不在搬运范围里，
    因为包里带的历来就是用户真实配置 —— 覆盖后"看起来没变"，这个洞长期不可见。
    v0.3.1.91 打包开始脱敏该文件（M148），覆盖才第一次产生后果：`auth.users`（登录密码
    哈希）被清空。判据：**升级后只要包内文件与用户数据可能不同，就必须走保存/恢复**，
    不能依赖"内容恰好相同"这个隐含前提。
    """
    tmpd = tempfile.mkdtemp(prefix=KEEP_TMP_PREFIX)
    saved_cfg = None
    saved_data = None
    saved_thumbs = None
    saved_root_cfg = None
    try:
        old_cfg = os.path.join(base_dir, 'config')
        old_data = os.path.join(base_dir, 'data')
        old_thumbs = os.path.join(base_dir, 'static', 'thumbnails')
        root_cfg = os.path.join(base_dir, 'config.json')
        if os.path.isdir(old_cfg):
            saved_cfg = os.path.join(tmpd, 'config')
            shutil.copytree(old_cfg, saved_cfg, symlinks=True)
            _assert_copied(old_cfg, saved_cfg, 'config')
        if os.path.isfile(root_cfg):
            # 用不同的文件名存（不放 tmpd/config/ 里），避免与上面的 config 目录混淆
            saved_root_cfg = os.path.join(tmpd, 'root-config.json')
            shutil.copy2(root_cfg, saved_root_cfg)
            if os.path.getsize(saved_root_cfg) != os.path.getsize(root_cfg):
                raise UserDataError('config.json 备份不完整（大小不一致）')
        if os.path.isdir(old_data):
            _checkpoint_sqlite(old_data)
            saved_data = os.path.join(tmpd, 'data')
            shutil.copytree(old_data, saved_data, symlinks=True)
            _assert_copied(old_data, saved_data, 'data')
            _verify_sqlite_copies(old_data, saved_data)
        saved_thumbs = os.path.join(tmpd, 'thumbnails')
        if os.path.islink(old_thumbs):
            # 已共享 → 只复制链接本身（不要 copytree 上万张图）
            os.symlink(os.readlink(old_thumbs), saved_thumbs)
        elif os.path.isdir(old_thumbs):
            shutil.copytree(old_thumbs, saved_thumbs, symlinks=True)
        else:
            saved_thumbs = None
    except Exception as exc:
        shutil.rmtree(tmpd, ignore_errors=True)
        if isinstance(exc, UserDataError):
            raise
        raise UserDataError(str(exc))
    return tmpd, saved_cfg, saved_data, saved_thumbs, saved_root_cfg


def _release_keep_tmp(ctx):
    """删除本次升级的临时备份目录（幂等；失败不影响升级结果）。"""
    tmpd = (ctx or {}).get("keep_tmpd")
    if tmpd:
        shutil.rmtree(tmpd, ignore_errors=True)
        ctx["keep_tmpd"] = None


def _prune_old_dirs(parent, tag, keep=1):
    """只保留最新的 keep 个 `<tag>.old-*`（data.old 可能很大）。"""
    try:
        cands = sorted([d for d in os.listdir(parent) if d.startswith(tag + '.old-')],
                       reverse=True)
    except OSError:
        return
    for d in cands[keep:]:
        shutil.rmtree(os.path.join(parent, d), ignore_errors=True)


def _copy_dir_atomic(src_dir, dest_dir, tag):
    """把 src 复制到 dest：先拷到 `<tag>.new-<ts>`，再 rename 顶上；旧目录改名保留。

    绝不用 `rmtree(dest) + copytree`：那个窗口里目录**不存在**，任何读请求都会拿到
    "配置丢失"（2026-11-10：页面显示登录信息全空、守护线程起不来、迁移中断留半份）。
    rename 在同一目录内是原子的：读侧要么看到旧的、要么看到新的，没有空窗。
    """
    parent = os.path.dirname(dest_dir) or '.'
    stamp = time.strftime('%Y%m%d%H%M%S')
    tmp = os.path.join(parent, '%s.new-%s' % (tag, stamp))
    old = os.path.join(parent, '%s.old-%s' % (tag, stamp))
    if os.path.exists(tmp):
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        shutil.copytree(src_dir, tmp, symlinks=True)
        _assert_copied(src_dir, tmp, tag)
        if os.path.exists(dest_dir):
            os.rename(dest_dir, old)
        os.rename(tmp, dest_dir)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    _prune_old_dirs(parent, tag, keep=1)
    return old if os.path.exists(old) else ''


def _restore_user_data(target_dir, saved_cfg, saved_data, saved_thumbs=None,
                       saved_root_cfg=None):
    """恢复 config/、data/、static/thumbnails、根 config.json（原子替换 + 完整性校验）。"""
    if saved_cfg:
        if not os.path.isdir(saved_cfg):
            raise UserDataError('配置备份不可用（目录不存在）')
        _copy_dir_atomic(saved_cfg, os.path.join(target_dir, 'config'), 'config')
    if saved_data:
        if not os.path.isdir(saved_data):
            raise UserDataError('数据备份不可用（目录不存在）')
        _copy_dir_atomic(saved_data, os.path.join(target_dir, 'data'), 'data')
    if saved_root_cfg:
        # v0.3.1.92（M149）：根 config.json 同样用「临时名 + os.replace」落地，
        # 否则写入窗口里被读到半截 JSON，读侧会当成空配置（等于把登录/清理策略清空）。
        if not os.path.isfile(saved_root_cfg):
            raise UserDataError('config.json 备份不可用（文件不存在）')
        dest = os.path.join(target_dir, 'config.json')
        tmp = dest + '.restore-%s' % time.strftime('%H%M%S')
        try:
            shutil.copy2(saved_root_cfg, tmp)
            os.replace(tmp, dest)
        except Exception as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise UserDataError('config.json 恢复失败: %s' % exc)
    dest_thumbs = os.path.join(target_dir, 'static', 'thumbnails')
    if saved_thumbs and os.path.islink(saved_thumbs):
        # 共享目录模式：恢复成同样的 symlink（不要 copytree，否则又把 1.8G 复制一遍）
        if os.path.islink(dest_thumbs) or os.path.exists(dest_thumbs):
            try:
                if os.path.islink(dest_thumbs) or os.path.isfile(dest_thumbs):
                    os.unlink(dest_thumbs)
                else:
                    shutil.rmtree(dest_thumbs)
            except OSError:
                pass
        os.makedirs(os.path.dirname(dest_thumbs), exist_ok=True)
        os.symlink(os.readlink(saved_thumbs), dest_thumbs)
    elif saved_thumbs and os.path.isdir(saved_thumbs):
        if os.path.exists(dest_thumbs):
            shutil.rmtree(dest_thumbs)
        shutil.copytree(saved_thumbs, dest_thumbs, symlinks=True)


def _write_upgrade_marker(target_dir, version):
    """写入"升级成功"标记，供 web 重启后的开机通知识别为升级并带上版本号（M72）。

    为什么必须有：app.py 启动时读 data/upgrade_success.json，读到才推
    "系统升级成功 V{version}"，否则退化为普通"开机启动"文案。

    调用时机：必须在**切换 symlink 之后**。标记写在 data/ 下，而 data/ 由
    _restore_user_data 从旧版本恢复、随符号链接可达；提前写会落到即将被丢弃的目录。

    ⚠️ M77：两条升级路径（do_upgrade 在线升级 / do_upgrade_from_tarball 本地上传包）
    都必须调用。历史上只有本地上传包路径写了标记，导致长期走在线升级的用户
    升级后收到的仍是"开机启动"文案（2026-09-15 实锤）。

    返回 True 写入成功；False 失败（调用方仅记警告，不阻断升级）。
    """
    try:
        import time as _time
        _mk_dir = os.path.join(target_dir, "data")
        os.makedirs(_mk_dir, exist_ok=True)
        with open(os.path.join(_mk_dir, "upgrade_success.json"), "w", encoding="utf-8") as _f:
            _f.write(json.dumps({"version": version, "ts": _time.time()}))
        return True
    except Exception:
        return False


def do_upgrade(new_version, asset_url, sha256_expected=None, sig_url=None):
    """一键升级。返回 (success, message)

    步骤: 备份 → 下载 → SHA-256 → Ed25519验签 → 解压 → venv → 切symlink → 记录版本
          → 缩略图共享 → 清理旧版本目录 → 清理遗留临时目录

    v0.3.1.74：真正实现移到 _do_upgrade_impl，本函数只保证**临时备份目录一定被删**
    （成功、失败、异常都走 finally）。
    """
    ctx = {}
    try:
        return _do_upgrade_impl(ctx, new_version, asset_url, sha256_expected, sig_url)
    finally:
        _release_keep_tmp(ctx)


def _do_upgrade_impl(ctx, new_version, asset_url, sha256_expected=None, sig_url=None):
    steps = []

    # ── 0. 前置检查 ──
    # 版本号白名单校验：仅允许 数字.数字.数字(.数字) 格式，防目录穿越/注入
    import re as _re
    if not _re.fullmatch(r'\d+\.\d+\.\d+(\.\d+)?', str(new_version)):
        return False, f"非法版本号: {new_version!r}"

    current_dir = get_current_version_dir()
    if not current_dir:
        return False, "当前部署目录不存在，无法升级"

    new_dir = os.path.join(DEPLOY_BASE, f"teslausb-v{new_version}")
    if os.path.realpath(new_dir) == os.path.realpath(current_dir):
        return False, f"已是最新版本 v{new_version}，无需升级"
    if os.path.exists(new_dir):
        shutil.rmtree(new_dir)

    # ── 1. 下载 + SHA-256 校验（一体化：镜像/直连任一源校验失败自动换源）──
    tarball = os.path.join(tempfile.gettempdir(), f"upgrade-v{new_version}.tar.gz")
    sig_file = None
    try:
        _write_progress("下载升级包并校验 SHA-256", 12)
        steps.append("下载并校验 SHA-256...")
        _download(asset_url, tarball, sha256_expected)
        steps[-1] = "下载完成，SHA-256 校验通过"
        _write_progress("SHA-256 校验通过", 35)

        if sig_url:
            sig_file = tarball + ".sig"
            _download(sig_url, sig_file)
    except Exception as e:
        _clear_progress()
        _cleanup(tarball, sig_file)
        return False, f"下载或校验失败: {e}"

    # ── 2. 双保险：显式 SHA-256 校验（sha256_expected 为空时跳过）──
    if sha256_expected:
        _write_progress("SHA-256 复核", 45)
        ok, msg = _verify_sha256(tarball, sha256_expected)
        if not ok:
            _clear_progress()
            _cleanup(tarball, sig_file)
            return False, f"SHA-256 校验失败: {msg}"
        steps.append(f"SHA-256 复核通过 ({msg[:12]}...)")

    # ── 3. Ed25519 签名验证 ──
    if sig_url and sig_file and os.path.exists(sig_file):
        _write_progress("Ed25519 签名验证", 52)
        steps.append("签名验证...")
        ok, msg = _verify_ed25519(tarball, sig_file)
        if not ok:
            _clear_progress()
            _cleanup(tarball, sig_file)
            return False, f"签名验证失败: {msg}"
        steps[-1] = "签名验证通过"
    elif not sig_url:
        steps.append("(无签名文件，跳过验签)")

    # ── 4. 备份当前版本 ──
    _write_progress("备份当前版本", 60)
    steps.append("备份当前版本...")
    ok, msg = _backup_current()
    if not ok:
        # 没有备份就没有退路：宁可这次不升（2026-11-10 那次回退救不回来就是这个原因）
        _clear_progress()
        _cleanup(tarball, sig_file)
        return False, f"升级前备份失败，已中止（未改动任何文件）：{msg}"
    steps[-1] = f"已备份到 {msg}"

    # ── 5. 保存旧版本数据（升级后恢复，避免 config/wecom.json 等丢失）──
    _write_progress("保存配置", 66)
    steps.append("保存配置...")
    try:
        keep_tmpd, saved_cfg, saved_data, saved_thumbs, saved_root_cfg = _save_user_data(current_dir)
    except UserDataError as exc:
        _clear_progress()
        _cleanup(tarball, sig_file)
        return False, f"已中止升级（未改动任何文件）：{exc}"
    ctx["keep_tmpd"] = keep_tmpd   # finally 里统一删除（v0.3.1.74）

    # ── 6. 解压并安装 ──
    _write_progress("解压安装", 72)
    steps.append("解压安装...")
    # 直接内联 tar + 系统 pip3，不调用 _extract_and_setup
    # 原因：运行中的进程可能使用旧版 upgrade_service，_extract_and_setup 可能还走 venv 路径
    os.makedirs(new_dir, exist_ok=True)
    # 安全解压：校验每个成员路径，拒绝 ../ 或绝对路径（zip-slip 防护）
    try:
        import tarfile as _tf
        with _tf.open(tarball, 'r:*') as _t:
            for _m in _t.getmembers():
                _m_path = _m.name.replace('\\', '/')
                if _m_path.startswith('/') or '..' in _m_path.split('/'):
                    _clear_progress()
                    _cleanup(tarball, sig_file)
                    shutil.rmtree(new_dir, ignore_errors=True)
                    return False, f"升级包包含非法路径: {_m_path!r}，已中止"
            _extractall_safe(_t, new_dir)
    except Exception as _e:
        _clear_progress()
        _cleanup(tarball, sig_file)
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, f"解压失败: {_e}"
    # Windows tar 打包丢失 Unix 执行位 → 解压后统一 chmod +x
    # 根因: usb_gadget_init.sh 无 +x → present_usb.sh 报"不存在或不可执行" → mode 服务 failed
    try:
        for root, _, files in os.walk(new_dir):
            for f in files:
                if f.endswith('.sh'):
                    os.chmod(os.path.join(root, f), 0o755)
    except Exception:
        pass
    # 清除 tarball 中可能残留的 venv 目录（旧版本打包遗留）
    _legacy_venv = os.path.join(new_dir, "venv")
    if os.path.isdir(_legacy_venv):
        shutil.rmtree(_legacy_venv, ignore_errors=True)
    # 用系统 pip3 安装依赖（失败不阻塞——Flask 已在系统 python3 预装）
    _write_progress("安装依赖", 84)
    _req = os.path.join(new_dir, "requirements.txt")
    if os.path.exists(_req):
        _pip = shutil.which("pip3") or shutil.which("pip") or "python3 -m pip"
        if " " in _pip:
            _r, _, _e = _run(["python3", "-m", "pip", "install", "-r", _req], timeout=300)
        else:
            _r, _, _e = _run([_pip, "install", "-r", _req], timeout=300)
        if _r != 0:
            steps.append(f"pip 警告: {_e[:120] if _e else 'unknown'}（系统 python3 已预装核心依赖）")
    steps[-1] = "安装完成"
    _write_progress("安装完成", 90)

    # ── 恢复旧版本配置（原子替换；失败必须中止，绝不能切软链）──
    try:
        _restore_user_data(new_dir, saved_cfg, saved_data, saved_thumbs, saved_root_cfg)
    except UserDataError as exc:
        _clear_progress()
        _cleanup(tarball, sig_file)
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, f"已中止升级（软链未切换，当前版本不受影响）：{exc}"

    # ── 6. 切换 symlink ──
    _write_progress("切换版本", 94)
    steps.append("切换版本...")
    try:
        _switch_symlink(new_dir)
    except UserDataError as exc:
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, str(exc)

    # ── 7. 记录版本 ──
    _record_version(new_version, sha256_expected, "upgrade")

    # M77: 升级成功标记——web 重启后开机通知改推"系统升级成功 V{version}"。
    # 此前本函数（在线升级路径）漏写标记，只有 do_upgrade_from_tarball 写了，
    # 导致走在线升级的用户升级后收到的仍是普通"开机启动"文案。
    if not _write_upgrade_marker(new_dir, new_version):
        steps.append("升级标记写入警告（不影响升级）")

    _cleanup(tarball, sig_file)

    # 清理旧备份（bak 保留最近 BAK_KEEP 个）
    _prune_bak()

    # v0.3.1.40 post-install：部署随包 udev 规则到 /etc/udev/rules.d/（幂等）
    # ok=True 部署成功 / None 包内无规则正常跳过 / False 部署失败（警告不阻断）
    _ph_ok, _ph_msg = _run_post_install_hooks(new_dir)
    if _ph_ok is False:
        steps.append(f"post-install 警告: {_ph_msg}")
    elif _ph_ok is True:
        steps.append(_ph_msg)

    # v0.3.1.55 post-install：停用设备侧遗留 usb-gadget.service（消除与 present_usb.sh
    # 抢绑同一 UDC 的竞态，M74）。仅 disable 不加 --now，避免拆掉当前 gadget。
    _lg_ok, _lg_msg = _disable_legacy_gadget_service(new_dir)
    if _lg_ok is False:
        steps.append(f"post-install 警告: {_lg_msg}")
    elif _lg_ok is True:
        steps.append(_lg_msg)

    _post_upgrade_storage(new_dir, steps)

    _write_progress("等待重启生效", 98)
    steps.append("等待重启生效")  # 重启由 API 层异步执行，避免杀死 HTTP 响应
    # S4：成功返回前清除进度文件（防残留 98% 脏状态导致 progress API 误报 running）
    _clear_progress()
    return True, "\n".join(steps)


def do_upgrade_from_tarball(tarball_path, new_version):
    """从本地 tar.gz 升级（跳过下载+校验，调用方已做）。返回 (success, message)

    v0.3.1.74：同 do_upgrade，临时备份目录由 finally 保证删除。
    """
    ctx = {}
    try:
        return _do_upgrade_from_tarball_impl(ctx, tarball_path, new_version)
    finally:
        _release_keep_tmp(ctx)


def _do_upgrade_from_tarball_impl(ctx, tarball_path, new_version):
    steps = []
    import re as _re
    if not _re.fullmatch(r'\d+\.\d+\.\d+(\.\d+)?', str(new_version)):
        return False, f"非法版本号: {new_version!r}"
    current_dir = get_current_version_dir()
    if not current_dir:
        return False, "当前部署目录不存在，无法升级"

    new_dir = os.path.join(DEPLOY_BASE, f"teslausb-v{new_version}")
    if os.path.realpath(new_dir) == os.path.realpath(current_dir):
        return False, f"已是最新版本 v{new_version}，无需升级"
    if os.path.exists(new_dir):
        shutil.rmtree(new_dir)

    # 备份
    steps.append("备份当前版本...")
    ok, msg = _backup_current()
    if not ok:
        return False, f"升级前备份失败，已中止（未改动任何文件）：{msg}"
    steps[-1] = f"已备份到 {msg}"

    # 保存旧版本 config/data
    try:
        keep_tmpd, saved_cfg, saved_data, saved_thumbs, saved_root_cfg = _save_user_data(current_dir)
    except UserDataError as exc:
        _clear_progress()
        _cleanup(tarball, sig_file)
        return False, f"已中止升级（未改动任何文件）：{exc}"
    ctx["keep_tmpd"] = keep_tmpd   # finally 里统一删除（v0.3.1.74）

    # 解压安装（内联，不调用 _extract_and_setup——运行中进程可能用旧版）
    steps.append("解压安装...")
    os.makedirs(new_dir, exist_ok=True)
    # 安全解压：校验每个成员路径，拒绝 ../ 或绝对路径（zip-slip 防护）
    try:
        import tarfile as _tf
        with _tf.open(tarball_path, 'r:*') as _t:
            for _m in _t.getmembers():
                _m_path = _m.name.replace('\\', '/')
                if _m_path.startswith('/') or '..' in _m_path.split('/'):
                    shutil.rmtree(new_dir, ignore_errors=True)
                    return False, f"升级包包含非法路径: {_m_path!r}，已中止"
            _extractall_safe(_t, new_dir)
    except Exception as _e:
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, f"解压失败: {_e}"
    # Windows tar 打包丢失 Unix 执行位 → 解压后统一 chmod +x
    try:
        for root, _, files in os.walk(new_dir):
            for f in files:
                if f.endswith('.sh'):
                    os.chmod(os.path.join(root, f), 0o755)
    except Exception:
        pass
    _lv = os.path.join(new_dir, "venv")
    if os.path.isdir(_lv):
        shutil.rmtree(_lv, ignore_errors=True)
    _req = os.path.join(new_dir, "requirements.txt")
    if os.path.exists(_req):
        _pip = shutil.which("pip3") or shutil.which("pip") or "python3 -m pip"
        if " " in _pip:
            _r, _, _e = _run(["python3", "-m", "pip", "install", "-r", _req], timeout=300)
        else:
            _r, _, _e = _run([_pip, "install", "-r", _req], timeout=300)
        if _r != 0:
            steps.append(f"pip 警告(不影响): {_e[:120] if _e else '?'}")
    steps[-1] = "安装完成"

    # 恢复用户数据（原子替换；失败必须中止）
    try:
        _restore_user_data(new_dir, saved_cfg, saved_data, saved_thumbs, saved_root_cfg)
    except UserDataError as exc:
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, f"已中止升级（软链未切换，当前版本不受影响）：{exc}"

    # 切 symlink
    try:
        _switch_symlink(new_dir)
    except UserDataError as exc:
        shutil.rmtree(new_dir, ignore_errors=True)
        return False, str(exc)

    _record_version(new_version, "", "manual-upload")
    _prune_bak()

    # M72/M77: 升级成功标记——web 重启后开机通知改推"系统升级成功 V{version}"
    # （与在线升级路径共用 _write_upgrade_marker，避免两条路径再次漂移）
    if not _write_upgrade_marker(new_dir, new_version):
        steps.append("升级标记写入警告（不影响升级）")

    # v0.3.1.40 post-install：部署随包 udev 规则到 /etc/udev/rules.d/（幂等）
    _ph_ok, _ph_msg = _run_post_install_hooks(new_dir)
    if _ph_ok is False:
        steps.append(f"post-install 警告: {_ph_msg}")
    elif _ph_ok is True:
        steps.append(_ph_msg)

    # v0.3.1.55 post-install：停用设备侧遗留 usb-gadget.service（M74，同上）
    _lg_ok, _lg_msg = _disable_legacy_gadget_service(new_dir)
    if _lg_ok is False:
        steps.append(f"post-install 警告: {_lg_msg}")
    elif _lg_ok is True:
        steps.append(_lg_msg)

    _post_upgrade_storage(new_dir, steps)

    steps.append("等待重启生效")
    return True, "\n".join(steps)


# ═══════════════════════════════════════════════════════════════
# 回退流程
# ═══════════════════════════════════════════════════════════════

def _find_rollback_dir(version):
    """三级查找回退目标目录（v0.3.1.35）：

    ① 主目录 /opt/radxa_data/teslausb-vX 存在 → 直接用
    ② 无 → teslausb-bak 压缩包：SHA256 校验 → 解压到主目录 → 完整性检查
    ③ 都无 → 旧 teslausb-backups 目录（迁移兼容）

    Returns: (success, target_dir_or_msg)
    """
    version = str(version)
    target_dir = os.path.join(DEPLOY_BASE, f"teslausb-v{version}")
    if os.path.isdir(target_dir):
        return True, target_dir
    # 二级：teslausb-bak 压缩包（校验 → 解压 → 完整性）
    if os.path.isfile(os.path.join(BAK_DIR, f"teslausb-v{version}.tar.gz")):
        return _restore_from_bak(version)
    # 三级：旧 backups 目录（迁移兼容）
    backup_dir = os.path.join(BACKUP_DIR, f"teslausb-v{version}")
    if os.path.isdir(backup_dir):
        return True, backup_dir
    return False, f"版本不可用: v{version}（主目录/teslausb-bak/旧备份均无，可从 GitHub Release 重新下载）"


def do_rollback(version=None):
    """回退到指定版本（v0.3.1.34：支持任意本地保留版本；v0.3.1.35：三级查找含 bak 压缩包恢复）。

    Args:
        version: 目标版本号（如 "0.3.1.30"）；None 时回退到上一版本（兼容旧调用）

    Returns:
        (success, message)
    """
    import re as _re

    # 触发旧 backups 一次性归档迁移（幂等，失败不阻塞）
    _migrate_legacy_backups()

    if version:
        # ── 指定版本路径 ──
        if not _re.fullmatch(r'\d+\.\d+\.\d+(\.\d+)?', str(version)):
            return False, f"非法版本号: {version!r}"
        ok, res = _find_rollback_dir(version)
        if not ok:
            return False, res
        target_dir = res
        current = get_current_version_dir()
        if current and os.path.realpath(target_dir) == os.path.realpath(current):
            return False, f"当前已是 v{version}，无需回退"
        # 完整性校验（防回退到"解压中断残留 / 配置被搬走"的目录 → 服务起不来或配置全丢）
        missing = [f for f in ("app.py", "config.py", "requirements.txt") if not os.path.exists(os.path.join(target_dir, f))]
        if missing:
            return False, f"目标版本 v{version} 目录不完整（缺少 {', '.join(missing)}），拒绝回退"
        # v0.3.1.84（M139）：配置必须有内容。回退到"空 config"的目录，等于把企微 key、
        # 守护 token、登录保护全部清空 —— 比不回退更糟（2026-11-10 现场就是这个形态）。
        cfg_dir = os.path.join(target_dir, "config")
        if not os.path.isdir(cfg_dir) or not _required_names(cfg_dir):
            return False, f"目标版本 v{version} 的 config/ 为空，拒绝回退（会让企微/守护/登录配置全丢）"
        record_sha = ""
    else:
        # ── 旧逻辑：回退到上一版本 ──
        history = _read_version_history()
        if len(history) < 2:
            return False, "仅有当前版本，无可回退版本"
        prev = history[-2]
        version = prev["version"]
        ok, res = _find_rollback_dir(version)
        if not ok:
            return False, res
        target_dir = res
        record_sha = prev.get("sha256", "")

    # 切 symlink（真实目录布局直接拒绝，别把整个部署删了）
    try:
        _switch_symlink(target_dir)
    except UserDataError as exc:
        return False, str(exc)

    _record_version(version, record_sha, "rollback")

    # 路由层会立刻重启 web 服务：只切软链不重启 = 运行中进程仍是旧版本，
    # 页面显示"当前 v83"、再点回退却说"已是 v82"（2026-11-10 实证 M138/M139）
    return True, f"已回退到 v{version}，正在重启服务…"


def get_rollback_options():
    """列出所有本地可回退版本（v0.3.1.34；v0.3.1.35 合并 teslausb-bak 压缩包）。

    扫描主目录 teslausb-v* + teslausb-bak 压缩包 + 旧 backups 目录，排除当前
    symlink 指向的版本，按版本号降序返回。回退选项与版本保留策略联动——
    主目录（keep=2）+ bak 压缩包（keep=10）+ 旧 backups 迁移兼容。

    Returns:
        [{"version": "0.3.1.32", "dir": "...", "from_backup": bool, "from_bak": bool}, ...]
    """
    import re as _re
    # 触发旧 backups 一次性归档迁移（幂等，失败不阻塞）
    _migrate_legacy_backups()

    pattern_dir = _re.compile(r'^teslausb-v(\d+\.\d+\.\d+(?:\.\d+)?)$')
    pattern_bak = _re.compile(r'^teslausb-v(\d+\.\d+\.\d+(?:\.\d+)?)\.tar\.gz$')
    current = get_current_version_dir()
    current_real = os.path.realpath(current) if current else ""

    options = []
    seen = set()
    # 1) 主目录 + 旧 backups 目录
    for base in (DEPLOY_BASE, BACKUP_DIR):
        if not os.path.isdir(base):
            continue
        try:
            for name in os.listdir(base):
                m = pattern_dir.match(name)
                if not m:
                    continue
                ver = m.group(1)
                d = os.path.join(base, name)
                if not os.path.isdir(d) or os.path.islink(d):
                    continue
                if current_real and os.path.realpath(d) == current_real:
                    continue  # 排除当前版本
                if ver in seen:
                    continue
                seen.add(ver)
                options.append({"version": ver, "dir": d,
                                "from_backup": base == BACKUP_DIR, "from_bak": False})
        except OSError:
            continue
    # 2) teslausb-bak 压缩包（主目录已覆盖的版本跳过）
    if os.path.isdir(BAK_DIR):
        try:
            for name in os.listdir(BAK_DIR):
                m = pattern_bak.match(name)
                if not m:
                    continue
                ver = m.group(1)
                if ver in seen:
                    continue
                seen.add(ver)
                options.append({"version": ver,
                                "dir": os.path.join(BAK_DIR, name),
                                "from_backup": False, "from_bak": True})
        except OSError:
            pass

    # 按版本号降序（新 → 旧）
    options.sort(key=lambda x: [int(p) for p in x["version"].split(".")], reverse=True)
    return options


def get_rollback_info():
    """返回可回退的版本信息（含备份检测：旧 backups 目录 + teslausb-bak 压缩包）"""
    history = _read_version_history()

    # 初始化版本历史（首次安装）
    if not history:
        current_ver = getattr(config, 'APP_VERSION', '0')
        if current_ver and current_ver != '0':
            _record_version(current_ver, '', 'init')
        return None

    # 检查备份来源是否有可回退版本（旧 backups 目录 + teslausb-bak 压缩包）
    if len(history) < 2:
        # 旧 backups 目录
        if os.path.isdir(BACKUP_DIR):
            backups = sorted(
                [d for d in os.listdir(BACKUP_DIR) if os.path.isdir(os.path.join(BACKUP_DIR, d))],
                reverse=True
            )
            if backups:
                ver = backups[0].replace('teslausb-v', '')
                return {"version": ver, "installed_at": "", "from_backup": True}
        # 🟡7：teslausb-bak 压缩包
        if os.path.isdir(BAK_DIR):
            import re as _re
            bak_vers = sorted(
                [m.group(1) for f in os.listdir(BAK_DIR)
                 for m in [_re.match(r'^teslausb-v(\d+\.\d+\.\d+(?:\.\d+)?)\.tar\.gz$', f)]
                 if m],
                key=lambda v: [int(p) for p in v.split('.')], reverse=True,
            )
            if bak_vers:
                return {"version": bak_vers[0], "installed_at": "", "from_backup": True, "from_bak": True}

    if len(history) < 2:
        return None
    prev = history[-2]
    return {"version": prev["version"], "installed_at": prev.get("installed_at", "")}


# ═══════════════════════════════════════════════════════════════
# 内部实现
# ═══════════════════════════════════════════════════════════════

def _download(url, dest, sha256_expected=None):
    """下载文件 — 国内优先走镜像，直连做回退。

    若指定 sha256_expected，则下载后立即校验 SHA-256：
    校验失败说明该下载源返回了损坏/缓存污染内容，自动换源重试，
    全部源均不通过才抛异常（防止镜像返回错误文件导致升级失败）。
    """
    if sha256_expected:
        _download_verified(url, dest, sha256_expected)
        return
    _download_raw(url, dest)


def _download_raw(url, dest):
    """基础下载（不做校验），单源失败自动切备源"""
    max_retries = 2
    last_error = None

    mirror_url = url.replace(
        "https://github.com/",
        "https://ghproxy.net/https://github.com/"
    )

    # 镜像优先，直连做 fallback
    urls_to_try = [mirror_url, url]
    if mirror_url == url:
        urls_to_try = [url]

    for try_url in urls_to_try:
        for retry in range(max_retries):
            try:
                _http_get(try_url, dest)
                return  # 成功
            except Exception as e:
                last_error = e
                if hasattr(e, 'code') and e.code == 504:
                    break
                if retry < max_retries - 1:
                    import time
                    time.sleep((retry + 1) * 5)
                continue
    raise last_error or Exception("下载失败")


def _download_verified(url, dest, sha256_expected):
    """下载 + SHA-256 校验，失败自动换源（镜像 <-> 直连），全部失败抛异常"""
    mirror_url = url.replace(
        "https://github.com/",
        "https://ghproxy.net/https://github.com/"
    )
    urls_to_try = [mirror_url, url] if mirror_url != url else [url]
    errors = []
    for try_url in urls_to_try:
        try:
            _http_get(try_url, dest)
            ok, msg = _verify_sha256(dest, sha256_expected)
            if ok:
                return
            errors.append(f"{try_url}: 校验失败 {msg[:24]}")
        except Exception as e:
            errors.append(f"{try_url}: {e}")
    raise RuntimeError("下载内容校验失败，已尝试全部下载源： " + "; ".join(errors))


def _http_get(url, dest):
    """单次 HTTP 下载到文件"""
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "A7Z-TeslaUSB-Upgrade/1.0")
    with urllib.request.urlopen(req, timeout=300) as resp:
        with open(dest, "wb") as f:
            shutil.copyfileobj(resp, f)


def _verify_sha256(filepath, expected):
    rc, stdout, stderr = _run(["sha256sum", filepath])
    if rc != 0:
        return False, f"sha256sum 执行失败: {stderr}"
    actual = stdout.split()[0] if stdout else ""
    if actual.lower() != expected.lower():
        return False, f"期望 {expected[:16]}...  实际 {actual[:16]}..."
    return True, actual


def _verify_ed25519(data_file, sig_file):
    pubkey = getattr(config, "UPGRADE_PUBKEY", "")
    if not pubkey:
        return False, "未配置升级公钥"

    # Parse identity from pubkey comment
    identity = pubkey.split()[-1] if pubkey.split() else "a7z-upgrade"

    # Write temporary allowed_signers
    tmp_allowed = os.path.join(tempfile.gettempdir(), "upgrade_allowed")
    with open(tmp_allowed, "w") as f:
        f.write(f"{identity} {pubkey}\n")

    # Pipe file content through ssh-keygen verify
    try:
        with open(data_file, "rb") as fdata:
            r = subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-f", tmp_allowed,
                 "-I", identity, "-n", "file", "-s", sig_file],
                stdin=fdata, capture_output=True, text=True, timeout=30
            )
        return r.returncode == 0, r.stderr.strip() or r.stdout.strip() or "OK"
    finally:
        if os.path.exists(tmp_allowed):
            os.unlink(tmp_allowed)


def _pack_version_dir(src_dir, version):
    """提取 src_dir 运行版本文件 → 打包 teslausb-v{version}.tar.gz + SHA256 → 原子落位 BAK_DIR。

    v0.3.1.35：备份从「copytree 全量目录」（几百 MB）改为「白名单压缩包」（~1MB）。
    排除运行时产物（pycache/venv/thumbnails/logs/gif_cache），保留代码 + config + data。
    包内结构 = 相对 src_dir 的路径（与官方升级包一致，解压后可直接运行）。
    返回 (success, message)。
    """
    try:
        os.makedirs(BAK_DIR, exist_ok=True)
        version = str(version)
        # 🟡4：tmp 名加 pid 防并发写同一 tmp（cleanup 删前打包 vs 迁移打包同版本）
        tmp_tar = os.path.join(BAK_DIR, f".tmp-{version}-{os.getpid()}.tar.gz")
        final_tar = os.path.join(BAK_DIR, f"teslausb-v{version}.tar.gz")
        with tarfile.open(tmp_tar, "w:gz") as tar:
            for root, dirs, files in os.walk(src_dir):
                dirs[:] = [d for d in dirs if d not in BACKUP_EXCLUDE_DIRS]
                rel_root = os.path.relpath(root, src_dir)
                for f in files:
                    if f in BACKUP_EXCLUDE_FILES or f.endswith(tuple(BACKUP_EXCLUDE_EXT)):
                        continue
                    full = os.path.join(root, f)
                    arcname = os.path.join(rel_root, f) if rel_root != "." else f
                    try:
                        tar.add(full, arcname=arcname)
                    except OSError:
                        continue  # 单个文件读取失败跳过（如运行中被替换）
        # SHA256
        digest = _sha256_file(tmp_tar)
        # 原子落位
        os.replace(tmp_tar, final_tar)
        with open(final_tar + ".sha256", "w") as f:
            f.write(f"{digest}  {os.path.basename(final_tar)}\n")
        return True, final_tar
    except Exception as e:
        try:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)
        except Exception:
            pass
        return False, f"备份打包失败: {e}"


def _sha256_file(path):
    """计算文件 SHA256（分块，避免大文件全量入内存）"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extractall_safe(tf, dest):
    """带显式 filter 的 tarfile.extractall（v0.4.0.2 / M179）。

    背景：Python 3.12+ 的 TarFile.extractall 新增 filter 参数；3.13 不传会发
    DeprecationWarning，3.14 起默认改为 'data'。此前三处解包都没传 filter：
    现在行为取决于 Python 版本（"跨版本漂移"）。调用方已手工作过路径/链接校验，
    这里再显式传 filter='data' 把标准库层的防护（CVE-2007-4559：绝对路径、
    ..、符号链接/硬链接、设备文件、setuid/setgid 位）钉死，并在旧解释器
    （<3.12 无该参数）上自动回退。
    """
    try:
        tf.extractall(dest, filter='data')
    except TypeError as e:
        # 仅当旧解释器不认 filter 关键字（Python < 3.12）才回退；其余 TypeError 照常抛出
        if 'filter' not in str(e):
            raise
        tf.extractall(dest)


def _verify_bak_sha256(tar_path):
    """校验 bak 压缩包 SHA256（.sha256 存在则比对；缺失则现场计算补写）"""
    sha_file = tar_path + ".sha256"
    if not os.path.isfile(sha_file):
        # 缺 .sha256（老备份）→ 现场计算补写
        try:
            digest = _sha256_file(tar_path)
            with open(sha_file, "w") as f:
                f.write(f"{digest}  {os.path.basename(tar_path)}\n")
            return True
        except Exception:
            return True  # 补写失败不阻塞（本地备份，防损坏由存在性兜底）
    try:
        expected = open(sha_file).read().strip().split()[0]
        if len(expected) != 64:
            return False  # .sha256 内容非法 → 拒绝（防校验静默失效）
    except Exception:
        # .sha256 读取失败 → 现场重算写回（修复损坏的 .sha256 后视为一致）
        try:
            digest = _sha256_file(tar_path)
            with open(sha_file, "w") as f:
                f.write(f"{digest}  {os.path.basename(tar_path)}\n")
            return True
        except Exception:
            return False
    return _sha256_file(tar_path) == expected


def _restore_from_bak(version):
    """从 teslausb-bak 恢复：SHA256 校验 → 解压到 DEPLOY_BASE/teslausb-vX → 完整性检查。

    返回 (success, target_dir_or_msg)。
    """
    version = str(version)
    tar_path = os.path.join(BAK_DIR, f"teslausb-v{version}.tar.gz")
    if not os.path.isfile(tar_path):
        return False, f"teslausb-bak 无该版本压缩包: v{version}"
    # SHA256 校验（损坏拒绝恢复）
    if not _verify_bak_sha256(tar_path):
        return False, f"v{version} 备份 SHA256 校验失败，拒绝回退（备份可能损坏）"
    # 解压到目标目录
    target = os.path.join(DEPLOY_BASE, f"teslausb-v{version}")
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target, exist_ok=True)
    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            for m in tf.getmembers():
                p = m.name.replace("\\", "/")
                if p.startswith("/") or ".." in p.split("/"):
                    shutil.rmtree(target, ignore_errors=True)
                    return False, f"备份包含非法路径: {p!r}，已中止"
                # 🟡3：拒绝符号链接/硬链接成员（防解压逃逸到包外路径）
                if m.issym() or m.islnk():
                    shutil.rmtree(target, ignore_errors=True)
                    return False, f"备份包含链接成员（拒绝）: {p!r}，已中止"
            _extractall_safe(tf, target)
    except Exception as e:
        shutil.rmtree(target, ignore_errors=True)
        return False, f"备份解压失败: {e}"
    # 完整性检查（防解压中断残留 → 服务起不来）
    missing = [f for f in ("app.py", "config.py", "requirements.txt") if not os.path.exists(os.path.join(target, f))]
    if missing:
        shutil.rmtree(target, ignore_errors=True)
        return False, f"v{version} 恢复后不完整（缺少 {', '.join(missing)}），已回滚删除"
    return True, target


def _run_post_install_hooks(new_dir: str):
    """升级后置钩子（v0.3.1.40）——部署随包发布的系统级配置文件。

    背景：/etc/udev/rules.d/99-usb-gadget.rules 是系统级部署物（不在版本目录
    生效路径内）。v0.3.1.39 前仅 SSH 手部署、升级包不含 → 「git 有而包无」，
    全新部署/换机从包恢复会回归 5-09 旧版（bind 无条件重置 xhci-hcd +
    unbind 分支 → 运行中 gadget 被打断 → UI_a112 干扰源，9-3 三天审查 P1-1）。
    修复：升级包携带 udev/99-usb-gadget.rules（deploy_manager 白名单已加），
    升级成功且版本目录切换后自动 cp 到 /etc/udev/rules.d/ + udevadm reload。

    幂等性：规则内容一致时覆盖写入无副作用；reload-rules 重复执行安全。
    返回 (ok, msg)：ok=True 部署成功；ok=None 包内无规则（正常跳过，调用方
    不应提示警告）；ok=False 部署失败（仅记录，不阻断升级主流程——udev 规则
    属增强性修复，若部署失败设备仍可运行，仅丢失该防护）。
    """
    try:
        src = os.path.join(new_dir, "udev", "99-usb-gadget.rules")
        if not os.path.isfile(src):
            return None, "升级包无 udev/99-usb-gadget.rules（旧包或手工构建），跳过部署"
        dst = "/etc/udev/rules.d/99-usb-gadget.rules"
        shutil.copyfile(src, dst)
        os.chmod(dst, 0o644)
        rc, out, err = _run(["udevadm", "control", "--reload-rules"], timeout=20)
        if rc != 0:
            return False, f"udevadm reload-rules 失败: {err[:150]}"
        # 注：不执行 udevadm trigger —— 默认 action=change 与规则 ACTION=="bind"
        # 不匹配（无效）；下次真实 USB bind 事件（含车机插拔）自然触发新规则
        return True, "udev 规则已部署到 /etc/udev/rules.d/ 并 reload"
    except Exception as e:
        return False, f"post-install 钩子异常: {e}"


def _disable_legacy_gadget_service(new_dir: str = ""):
    """升级后置钩子（v0.3.1.55 / M74）——停用设备侧遗留 usb-gadget.service。

    背景：/etc/systemd/system/usb-gadget.service 是设备侧历史遗留单元（不在本仓库、
    不随包分发），其 ExecStart 与 teslausb-mode.service 调用的 present_usb.sh 指向
    同一条 /opt/radxa_data/usb_gadget_init.sh，两者均为 enabled、开机并发执行同一
    脚本 → 抢绑同一 UDC（6a00000.xhci2）→ U 盘瞬断 + dwc3 ep1out 写入被丢弃 →
    车机退出哨兵（2026-09-12 事故，M74）。

    修复：在设备侧停用该遗留单元，使 gadget 生命周期唯一 owner = present_usb.sh。

    注意：只 disable（阻止下次开机自启），**不加 --now**。因为升级流程只重启
    teslausb-web，不重启 teslausb-mode；若 `--now` 触发其 ExecStop（会解绑 gadget、
    卸载分区），会导致升级后车机长时间读不到 U 盘直到下次重启/mode 切换。当前那个
    已结束的 oneshot（RemainAfterExit）处于惰性状态，无需即时停止。

    幂等：单元不存在 / 未启用 / 已停用时返回 None（调用方不提示）。
    返回 (ok, msg)：ok=True 已停用；ok=None 无需处理；ok=False 失败（警告不阻断）。
    """
    svc = "usb-gadget.service"
    try:
        rc, out, _err = _run(["systemctl", "is-enabled", svc], timeout=15)
        state = (out or "").strip()
        # is-enabled 对不存在/未启用的单元返回非 enabled 字样 → 无需处理
        if not state.startswith("enabled"):
            return None, ""
        _run(["systemctl", "disable", svc], timeout=30)
        rc2, out2, _e2 = _run(["systemctl", "is-enabled", svc], timeout=15)
        if (out2 or "").strip() == "disabled":
            # 顺带清掉失败态标记（不触发 ExecStop，无副作用）
            try:
                _run(["systemctl", "reset-failed", svc], timeout=15)
            except Exception:
                pass
            return True, f"已停用遗留 {svc}（消除与 present_usb.sh 抢绑，M74）"
        # disable 未生效 → mask 兜底（阻止一切启动）
        _run(["systemctl", "mask", svc], timeout=20)
        return True, f"已 mask 遗留 {svc}（disable 未生效，M74）"
    except Exception as e:
        return False, f"停用遗留 gadget 服务异常: {e}"


GUARD_SVC = "teslausb-usb-guard.service"
GUARD_SVC_DST = "/etc/systemd/system/" + GUARD_SVC

KLOG_SVC = "teslausb-kernel-log.service"
KLOG_SVC_DST = "/etc/systemd/system/" + KLOG_SVC

# 异常关机 boot 日志采集单元（v0.4.0.5）：oneshot，每次启动检查上次 boot 是否干净关机
BOOTLOG_SVC = "teslausb-bootlog.service"
BOOTLOG_SVC_DST = "/etc/systemd/system/" + BOOTLOG_SVC

RTC_SVC = "teslausb-rtc-sync.service"
RTC_TIMER = "teslausb-rtc-sync.timer"

# v0.3.1.96 / 方案 J2+J3+J4：journald 自愈与参数调优
JHEAL_SVC = "teslausb-journald-heal.service"
JHEAL_SVC_DST = "/etc/systemd/system/" + JHEAL_SVC
# v0.3.1.98（J5）：每日清理 rotate 中断残留 .journal~
JPRUNE_SVC = "teslausb-journald-prune.service"
JPRUNE_TIMER = "teslausb-journald-prune.timer"
JPRUNE_SVC_DST = "/etc/systemd/system/" + JPRUNE_SVC
JPRUNE_TIMER_DST = "/etc/systemd/system/" + JPRUNE_TIMER
# v0.3.1.102（M171）：日志按天轮转单元（此前只在设备上，不在仓库/白名单）
LOGROTATE_SVC = "teslausb-logrotate.service"
LOGROTATE_TIMER = "teslausb-logrotate.timer"
LOGROTATE_SVC_DST = "/etc/systemd/system/" + LOGROTATE_SVC
LOGROTATE_TIMER_DST = "/etc/systemd/system/" + LOGROTATE_TIMER
# 注意文件名要排在既有的 `99-a7z-limits.conf` **之后**：journald 的 drop-in 按
# 文件名字典序生效，后者覆盖前者。't' > 'l'，所以 99-a7z-tuning.conf 的
# SystemMaxFileSize=16M 能盖住 limits 里的 64M（2026-12-10 真机核对发现）。
JOURNALD_TUNING_DST = "/etc/systemd/journald.conf.d/99-a7z-tuning.conf"
# v0.3.1.102（M171）：配置收敛目标——主配置旧键与手工 limits drop-in
JOURNALD_MAIN_CONF = "/etc/systemd/journald.conf"
JOURNALD_LEGACY_LIMITS = "/etc/systemd/journald.conf.d/99-a7z-limits.conf"

# v0.3.1.104 / M173：reboot 路径的硬件看门狗兜底（2026-12-15 23:01 实证）
# sunxi_wdt probe 调 watchdog_stop_on_reboot() → 内核 5.15 watchdog_core.c 注册
# watchdog_reboot_notifier，收到 SYS_RESTART(=SYS_DOWN) 时 ops->stop() 停掉硬件看门狗。
# 若随后卡在 device_shutdown / machine_restart(PSCI/ATF) / U-Boot，就再也没有任何复位源
# （设备死了 56 分钟，只能去车里断电）。stop_on_reboot 默认 -1（采用驱动设定）、sysfs
# 0444 只读，唯一覆盖方式 = 内核命令行 `watchdog.stop_on_reboot=0`：0 会清掉
# WDOG_STOP_ON_REBOOT → 不注册 notifier → WDT 保持武装 → 挂死最迟 16s 硬件复位。
KERNEL_WATCHDOG_CMDLINE_EXTRA = "watchdog.stop_on_reboot=0"
# v0.4.0.5（2026-12-17/18 两次 NVMe 问题）：禁用 NVMe APST + PCIe ASPM + PCIe 端口 PM。
# 12-17 16:29 NVMe 因 APST 100ms 进 PS3/PS4、PCIe 链路掉电进 D3cold 后无法回 D0，
# 控制器 CSTS=0xffffffff、reset 失败被内核永久 disable（直到重启）。内核日志原文：
#   nvme nvme0: Does your device have a faulty power saving mode enabled?
#   nvme nvme0: Try "nvme_core.default_ps_max_latency_us=0 pcie_aspm=off pcie_port_pm=off"
# 三个参数分别关闭设备 APST、PCIe 链路 ASPM、端口 runtime PM（D3cold）三层省电。
KERNEL_NVME_CMDLINE_EXTRA = (
    "nvme_core.default_ps_max_latency_us=0",
    "pcie_aspm=off",
    "pcie_port_pm=off",
)
KERNEL_CMDLINE_TOKENS = (KERNEL_WATCHDOG_CMDLINE_EXTRA,) + KERNEL_NVME_CMDLINE_EXTRA
KERNEL_CMDLINE_PATH = "/etc/kernel/cmdline"
EXTLINUX_CONF_PATH = "/boot/extlinux/extlinux.conf"
UBOOT_UPDATE_BIN = "/usr/sbin/u-boot-update"

# v0.4.0.5（2026-12-17 23:29 实测）：启动 62s 后发生 suspend→resume 22 分钟，
# 期间 Tailscale/Web 全部失联；A7Z 无显示器/无合盖，禁止系统挂起与休眠。
# 单元随包分发，由 startup_self_heal 的 _ensure_no_suspend() 幂等安装 mask + logind drop-in。
NO_SUSPEND_CONF_NAME = "10-a7z-no-suspend.conf"
NO_SUSPEND_CONF_DST = "/etc/systemd/logind.conf.d/" + NO_SUSPEND_CONF_NAME
NO_SUSPEND_TARGETS = (
    "sleep.target",
    "suspend.target",
    "hibernate.target",
    "hybrid-sleep.target",
    "suspend-then-hibernate.target",
)
SYSTEMD_UNIT_DIR = "/etc/systemd/system"

# v0.3.1.66（M106）：升级/开机后必须让**全部**本项目服务跑上新代码。
# 这几个原先既不在升级后置钩子里、也不在启动期自愈里，于是会一直运行
# 「已被删除的旧版本目录」中的代码（判据：`readlink /proc/<pid>/cwd`）——
# 旧行为以"看不见的写者/执行者"身份继续生效。10-15 实证：两个进程各持一份
# 内存快照轮流覆盖同一个 traffic_stats.json，`hotspot` 数值出现**倒退**。
REFRESH_SERVICES = (
    "teslausb-sentry.service",
    "teslausb-bgpreview.service",
    "teslausb-fan.service",
    # M107：该服务已加 SIGTERM→magic-close 且启动即喂狗，重启窗口 < 2s（< 硬件超时 16s）
    "teslausb-watchdog.service",
)
# 幂等标记：同一版本只刷一次（跨升级存活——data/ 由 _restore_user_data 保留）
REFRESH_MARKER = os.path.join(SYMLINK, "data", "services_refreshed.json")


def _ensure_usb_guard_service():
    """启动期幂等自愈（v0.3.1.57 / M80）——确保 USB 链路守护单元已安装并运行。

    依据两条既定教训：
      - M45：systemd 单元是"无主资产"，必须随包分发 + 由常驻服务幂等自愈；
      - M75：关键后置动作必须有启动期兜底，否则升级后置钩子跑在旧版本进程里、
             永远滞后一版才生效（升到 v57 时钩子函数还不在跑着的 v56 代码中）。

    步骤（全部幂等，重复调用无副作用）：
      1) services/teslausb-usb-guard.service → /etc/systemd/system/（缺失或内容不一致时）
      2) systemctl daemon-reload
      3) systemctl enable（未启用时）+ start（未运行时）

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services", GUARD_SVC)
    if not os.path.isfile(src):
        return False, f"单元源文件缺失: {src}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            want = f.read()

        have = ""
        if os.path.isfile(GUARD_SVC_DST):
            try:
                with open(GUARD_SVC_DST, "r", encoding="utf-8") as f:
                    have = f.read()
            except OSError:
                have = ""

        changed = (have != want)
        if changed:
            tmp = "/tmp/" + GUARD_SVC
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, GUARD_SVC_DST], timeout=30)
            if rc != 0:
                return False, f"安装 {GUARD_SVC} 失败: {err}"
            _run(["systemctl", "daemon-reload"], timeout=30)

        rc, out, _e = _run(["systemctl", "is-enabled", GUARD_SVC], timeout=15)
        enabled = (out or "").strip().startswith("enabled")
        if not enabled:
            _run(["systemctl", "enable", GUARD_SVC], timeout=30)

        rc, out, _e = _run(["systemctl", "is-active", GUARD_SVC], timeout=15)
        active = (out or "").strip() == "active"
        restarted = False
        msg_note = ""
        if active:
            # 已在运行：必须 restart 才能刷上本次升级的新代码——进程不重启会一直跑
            # 旧版本（M75 同源：升级后置动作跑在旧进程里，永远滞后一版）。
            # 例外：守护正处故障处置中（phase=fault）则跳过，以免打断 L1 的
            # 「UDC 断开→重连」窗口、把车机存储真的拆掉。
            in_fault = False
            try:
                with open("/opt/radxa_data/teslausb/data/usb_guard_status.json",
                          "r", encoding="utf-8") as _gf:
                    in_fault = (json.load(_gf) or {}).get("phase") == "fault"
            except Exception:
                in_fault = False
            if in_fault:
                msg_note = "守护正处故障处置中，跳过重启以免打断恢复"
            else:
                _run(["systemctl", "restart", GUARD_SVC], timeout=30)
                restarted = True
        else:
            _run(["systemctl", "start", GUARD_SVC], timeout=30)
            rc, out, _e = _run(["systemctl", "is-active", GUARD_SVC], timeout=15)
            active = (out or "").strip() == "active"

        if changed or not enabled or not active or restarted:
            tail = ("（%s）" % msg_note) if msg_note else ""
            return True, (f"{GUARD_SVC} 已安装并拉起"
                          f"（changed={changed} enabled={enabled} active={active} "
                          f"restarted={restarted}）{tail}")
        return None, ""
    except Exception as e:
        return False, f"确保 {GUARD_SVC} 异常: {e}"


def _ensure_kernel_log_service():
    """启动期幂等自愈（v0.3.1.58）——确保持久化内核日志采集单元已安装并运行。

    背景：设备 journald 归档曾出现"整份 system journal 缺失"（9-23 触碰测试那次
    boot 内核行=0），关键取证窗口不可复原。为绕开 journald 不确定性，新增
    kernel_log_capture.py 直读 /dev/kmsg 落盘到 data/kernel_live.log（SD 卡持久）。

    单元与 usb-guard 同样是"无主资产"，必须随包分发 + 常驻服务幂等自愈（M45/M75）：
    deploy_manager 的 MANAGED_FILES 只做上传白名单，不做 enable/daemon-reload，
    真正安装/启用靠本钩子。

    步骤（全部幂等，重复调用无副作用）：
      1) services/teslausb-kernel-log.service → /etc/systemd/system/（缺失或内容不一致时）
      2) systemctl daemon-reload
      3) systemctl enable（未启用时）+ start/restart（未运行或已在运行时刷新代码）

    采集器是被动日志进程，restart 无副作用（不像 usb-guard 故障期需避让），
    故运行中一律 restart 以刷上本次升级的新代码（M75 同源）。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services", KLOG_SVC)
    if not os.path.isfile(src):
        return False, f"单元源文件缺失: {src}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            want = f.read()

        have = ""
        if os.path.isfile(KLOG_SVC_DST):
            try:
                with open(KLOG_SVC_DST, "r", encoding="utf-8") as f:
                    have = f.read()
            except OSError:
                have = ""

        changed = (have != want)
        if changed:
            tmp = "/tmp/" + KLOG_SVC
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, KLOG_SVC_DST], timeout=30)
            if rc != 0:
                return False, f"安装 {KLOG_SVC} 失败: {err}"
            _run(["systemctl", "daemon-reload"], timeout=30)

        rc, out, _e = _run(["systemctl", "is-enabled", KLOG_SVC], timeout=15)
        enabled = (out or "").strip().startswith("enabled")
        if not enabled:
            _run(["systemctl", "enable", KLOG_SVC], timeout=30)

        rc, out, _e = _run(["systemctl", "is-active", KLOG_SVC], timeout=15)
        active = (out or "").strip() == "active"
        restarted = False
        if active:
            _run(["systemctl", "restart", KLOG_SVC], timeout=30)
            restarted = True
        else:
            _run(["systemctl", "start", KLOG_SVC], timeout=30)
            rc, out, _e = _run(["systemctl", "is-active", KLOG_SVC], timeout=15)
            active = (out or "").strip() == "active"

        if changed or not enabled or not active or restarted:
            return True, (f"{KLOG_SVC} 已安装并拉起"
                          f"（changed={changed} enabled={enabled} active={active} "
                          f"restarted={restarted}）")
        return None, ""
    except Exception as e:
        return False, f"确保 {KLOG_SVC} 异常: {e}"


def _ensure_bootlog_service():
    """启动期幂等自愈（v0.4.0.5）——确保异常关机 boot 日志采集单元已安装并启用。

    背景：断电/硬复位/看门狗复位后，下一次启动需要自动保留上一次 boot 的
    journal/kernel 日志用于取证（后续启动会轮转/覆盖旧 journal）。
    boot_log_collector.py 每次启动以 oneshot 运行：读取上一次 boot 末尾判断是否
    干净关机，异常时落盘到 /opt/radxa_data/boot_logs/（独立于版本目录，升级不丢）。

    与 kernel-log/usb-guard 同理（M45/M75）：单元随包分发 + 常驻服务幂等自愈安装。
    oneshot 不常驻，无需 restart；仅在首次安装/内容变化时启用并 start 一次
    （脚本按 boot_id 幂等，重复 start 无副作用）。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services", BOOTLOG_SVC)
    if not os.path.isfile(src):
        return False, f"单元源文件缺失: {src}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            want = f.read()

        have = ""
        if os.path.isfile(BOOTLOG_SVC_DST):
            try:
                with open(BOOTLOG_SVC_DST, "r", encoding="utf-8") as f:
                    have = f.read()
            except OSError:
                have = ""

        changed = (have != want)
        if changed:
            tmp = "/tmp/" + BOOTLOG_SVC
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, BOOTLOG_SVC_DST], timeout=30)
            if rc != 0:
                return False, f"安装 {BOOTLOG_SVC} 失败: {err}"
            _run(["systemctl", "daemon-reload"], timeout=30)

        rc, out, _e = _run(["systemctl", "is-enabled", BOOTLOG_SVC], timeout=15)
        enabled = (out or "").strip().startswith("enabled")
        if not enabled:
            _run(["systemctl", "enable", BOOTLOG_SVC], timeout=30)

        started = False
        if changed:
            _run(["systemctl", "start", "--no-block", BOOTLOG_SVC], timeout=30)
            started = True

        if changed or not enabled or started:
            return True, (f"{BOOTLOG_SVC} 已安装并启用"
                          f"（changed={changed} enabled={enabled} started={started}）")
        return None, ""
    except Exception as e:
        return False, f"确保 {BOOTLOG_SVC} 异常: {e}"


def _no_suspend_target_masked(target):
    """返回 target 是否已 mask（/etc/systemd/system/<target> -> /dev/null）。"""
    link = os.path.join(SYSTEMD_UNIT_DIR, target)
    try:
        return os.path.islink(link) and os.readlink(link) == "/dev/null"
    except OSError:
        return False


def _ensure_no_suspend():
    """启动期幂等自愈（v0.4.0.5 / M182）——禁止系统挂起/休眠。

    背景：2026-12-17 23:29:24 设备启动 62s 后发生过一次 suspend→resume（monotonic
    冻结 22m10s、wall 跳变、tailscaled 记录 `time jump detected (slept 22m24s)`），
    期间 Tailscale/Web 全部失联。A7Z 无显示器/无合盖，禁止挂起避免再次失联。

    动作（幂等）：
      1. 安装 /etc/systemd/logind.conf.d/10-a7z-no-suspend.conf（忽略挂起键、IdleAction=ignore）；
      2. mask sleep/suspend/hibernate/hybrid-sleep/suspend-then-hibernate.target；
      3. 回读配置内容与 mask 符号链接，全部确认才返回 True。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "services", NO_SUSPEND_CONF_NAME)
    if not os.path.isfile(src):
        return False, f"配置源文件缺失: {src}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            want = f.read()
        conf_changed = False
        dst_dir = os.path.dirname(NO_SUSPEND_CONF_DST)
        os.makedirs(dst_dir, exist_ok=True)
        have = ""
        if os.path.isfile(NO_SUSPEND_CONF_DST):
            with open(NO_SUSPEND_CONF_DST, "r", encoding="utf-8") as f:
                have = f.read()
        if have != want:
            tmp = NO_SUSPEND_CONF_DST + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, NO_SUSPEND_CONF_DST)
            with open(NO_SUSPEND_CONF_DST, "r", encoding="utf-8") as f:
                if f.read() != want:
                    return False, f"写入 {NO_SUSPEND_CONF_DST} 后回读不一致"
            conf_changed = True

        def _is_masked(target):
            return _no_suspend_target_masked(target)

        masked = []
        for target in NO_SUSPEND_TARGETS:
            if _is_masked(target):
                continue
            _rc, _o, err = _run(["systemctl", "mask", target], timeout=30)
            if not _is_masked(target):
                return False, f"mask {target} 失败: {err}"
            masked.append(target)
        if conf_changed or masked:
            _run(["systemctl", "daemon-reload"], timeout=30)
            return True, ("已禁止系统挂起/休眠（logind 配置%s，mask %s）"
                          % ("已更新" if conf_changed else "无变化",
                             ",".join(masked) if masked else "无变化"))
        return None, ""
    except Exception as e:
        return False, f"确保禁止挂起配置异常: {e}"


def _ensure_rtc_sync_service():
    """启动期幂等自愈（v0.3.1.59）——确保 RTC 回写单元（service + timer）已安装并启用。

    背景（10-01 事故 F1，设备实测）：A7Z 的 sunxi-rtc 掉电不保时——冷启动内核读到
    复位默认值（``dmesg: sunxi-rtc ... setting system clock to 1970-01-01T00:00:12``），
    NTP 同步前系统时钟错误 → journald 归档按错误时间戳排序，关键取证窗口被优先
    轮转删除（实测 09-29 / 09-30 连续两天各仅剩 2 行）。

    rtc_sync.py 只做软件侧能做的部分：时钟一旦有效就立即回写 RTC；脚本内部校验
    ``NTPSynchronized=yes``（未同步绝不写）→ 定时触发无副作用，不会把 1970 写进 RTC。

    与 usb-guard / kernel-log 同样是"无主资产"：随包分发 + 常驻服务幂等自愈（M45/M75）。
    装的是 **timer**（oneshot service 由 timer 拉起），service 不设 [Install]。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    pairs = [
        (RTC_SVC, "/etc/systemd/system/" + RTC_SVC),
        (RTC_TIMER, "/etc/systemd/system/" + RTC_TIMER),
    ]
    base = os.path.dirname(os.path.abspath(__file__))
    try:
        changed = False
        for name, dst in pairs:
            src = os.path.join(base, "services", name)
            if not os.path.isfile(src):
                return False, f"单元源文件缺失: {src}"
            with open(src, "r", encoding="utf-8") as f:
                want = f.read()
            have = ""
            if os.path.isfile(dst):
                try:
                    with open(dst, "r", encoding="utf-8") as f:
                        have = f.read()
                except OSError:
                    have = ""
            if have != want:
                tmp = "/tmp/" + name
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(want)
                os.chmod(tmp, 0o644)
                rc, _o, err = _run(["cp", "-f", tmp, dst], timeout=30)
                if rc != 0:
                    return False, f"安装 {name} 失败: {err}"
                changed = True
        if changed:
            _run(["systemctl", "daemon-reload"], timeout=30)

        rc, out, _e = _run(["systemctl", "is-enabled", RTC_TIMER], timeout=15)
        enabled_before = (out or "").strip().startswith("enabled")
        rc, out, _e = _run(["systemctl", "is-active", RTC_TIMER], timeout=15)
        active_before = (out or "").strip() == "active"
        if not enabled_before or not active_before:
            _run(["systemctl", "enable", "--now", RTC_TIMER], timeout=60)
        # 再读一次真实状态（避免用陈旧值导致每次开机都误报"已处理"）
        rc, out, _e = _run(["systemctl", "is-enabled", RTC_TIMER], timeout=15)
        enabled = (out or "").strip().startswith("enabled")
        rc, out, _e = _run(["systemctl", "is-active", RTC_TIMER], timeout=15)
        active = (out or "").strip() == "active"

        if changed or not enabled or not active:
            return True, (f"{RTC_TIMER} 已安装并启用"
                          f"（changed={changed} enabled={enabled} active={active}）")
        return None, ""
    except Exception as e:
        return False, f"确保 {RTC_TIMER} 异常: {e}"


def _refresh_project_services():
    """启动期幂等自愈（v0.3.1.66 / M106）——把本项目其余常驻服务重启到当前版本。

    为什么必须有：升级流程只重启 web 与 usb-guard/kernel-log，而 sentry /
    bgpreview / fan / watchdog 会**一直跑旧代码直到整机重启**。再叠加
    「模块导入即 `thread.start()`」的副作用（旧进程也起了一个统计广播线程），
    旧进程就成了共享状态文件的**第二个写入者** —— 于是"新代码明明装了、
    判据单跑也对，页面数字却还是旧口径"（10-15 实证，`hotspot` 数值倒退）。

    幂等：`data/services_refreshed.json` 里 version 与当前一致则跳过（同版本只刷一次）。
    best-effort；返回 (ok, msg)，语义同 startup_self_heal 的钩子约定。
    """
    version = getattr(config, "APP_VERSION", "") or ""
    if not version:
        return None, ""
    try:
        with open(REFRESH_MARKER, "r", encoding="utf-8") as f:
            if (json.load(f) or {}).get("version") == version:
                return None, ""
    except Exception:
        pass

    touched, failed = [], []
    for svc in REFRESH_SERVICES:
        if not os.path.exists("/etc/systemd/system/" + svc):
            continue
        try:
            rc, out, _ = _run(["systemctl", "is-active", svc], timeout=15)
            if rc != 0 or out.strip() != "active":
                continue            # 没在跑的就不主动拉起（尊重用户手动停用）
            rc, out, err = _run(["systemctl", "restart", svc], timeout=60)
            if rc == 0:
                touched.append(svc.replace("teslausb-", "").replace(".service", ""))
            else:
                failed.append("%s:%s" % (svc, (err or out)[:60]))
        except Exception as e:
            failed.append("%s:%s" % (svc, e))

    if failed:
        return False, "刷新服务失败 " + "；".join(failed)
    try:
        os.makedirs(os.path.dirname(REFRESH_MARKER), exist_ok=True)
        with open(REFRESH_MARKER, "w", encoding="utf-8") as f:
            json.dump({"version": version, "at": datetime.now().isoformat(),
                       "refreshed": touched}, f, ensure_ascii=False)
    except Exception:
        pass
    if touched:
        return True, "已重启服务刷新代码: " + "/".join(touched)
    return None, ""


def _journald_backup_dir():
    root = os.path.join(config.DATA_DIR, "backup", "journald-config")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = os.path.join(root, stamp)
    n = 1
    while os.path.exists(d):
        d = os.path.join(root, "%s-%d" % (stamp, n))
        n += 1
    return d


def _migrate_journald_legacy():
    """把 journald 配置收敛到单一权威 drop-in（v0.3.1.102 / M171）。

    现状（12-15 实测）三处重复键互相打架：
      · /etc/systemd/journald.conf 的 SystemMaxUse=1G（v74 手工脚本 ops/journald-limit.sh 留下）
      · /etc/systemd/journald.conf.d/99-a7z-limits.conf 的 600M/64M（同脚本手工产物）
      · /etc/systemd/journald.conf.d/99-a7z-tuning.conf 的 600M/16M（代码写入，实际生效）

    动作（仅当检测到旧配置时执行，幂等）：
      1. 备份原文件到 data/backup/journald-config/<ts>/
      2. 注释主配置里与 canonical drop-in 同名的生效键（其它键原样保留）
      3. 99-a7z-limits.conf **仅当只含这 4 个已知键** 时移入备份目录并移除；
         含未知键则拒绝迁移并报错（绝不静默删用户配置）

    返回 (changed, msg, backups)；backups 是 [(dst, bak)] 供校验失败时回滚。
    """
    changed = False
    backups = []
    main_path = JOURNALD_MAIN_CONF
    limits_path = JOURNALD_LEGACY_LIMITS
    try:
        main_text = None
        if os.path.isfile(main_path):
            with open(main_path, "r", encoding="utf-8") as f:
                main_text = f.read()

        limits_exists = os.path.isfile(limits_path)
        limits_unknown = []
        if limits_exists:
            with open(limits_path, "r", encoding="utf-8") as f:
                lim_text = f.read()
            allowed = ("SyncIntervalSec", "SystemMaxFileSize", "SystemMaxUse",
                       "MaxRetentionSec")
            for line in lim_text.splitlines():
                s = line.strip()
                if not s or s.startswith("#") or s.startswith(";") or s.startswith("["):
                    continue
                if "=" not in s:
                    limits_unknown.append(s[:40])
                    continue
                k = s.split("=", 1)[0].strip()
                if k not in allowed:
                    limits_unknown.append(k)
            if limits_unknown:
                return False, (
                    "99-a7z-limits.conf 含未知配置项 %s，拒绝迁移（保留原文件）"
                    % ",".join(limits_unknown[:5])), backups

        main_new = None
        if main_text is not None:
            out_lines = []
            for line in main_text.splitlines(keepends=True):
                s = line.lstrip()
                if re.match(r"^(SyncIntervalSec|SystemMaxFileSize|SystemMaxUse|MaxRetentionSec)\s*=", s):
                    out_lines.append(
                        "# [v0.3.1.102 已迁移到 99-a7z-tuning.conf] " + s)
                    changed = True
                else:
                    out_lines.append(line)
            main_new = "".join(out_lines)
            if main_new == main_text:
                main_new = None

        if main_new is None and not limits_exists:
            return False, "", backups

        # 先备份成功，再动任何文件
        bdir = _journald_backup_dir()
        os.makedirs(bdir, exist_ok=True)
        if main_new is not None:
            mbak = os.path.join(bdir, "journald.conf")
            shutil.copy2(main_path, mbak)
            backups.append((main_path, mbak))
        if limits_exists:
            lbak = os.path.join(bdir, "99-a7z-limits.conf")
            shutil.copy2(limits_path, lbak)
            backups.append((limits_path, lbak))

        if main_new is not None:
            st = os.stat(main_path)
            tmp = main_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(main_new)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, st.st_mode & 0o777)
            os.replace(tmp, main_path)

        if limits_exists:
            os.unlink(limits_path)

        return True, "已收敛 journald 配置（备份 %s）" % bdir, backups
    except OSError as e:
        # 尽力回滚已改部分
        _restore_journald_backups(backups)
        return False, "journald 配置收敛失败: %s" % e, backups


def _restore_journald_backups(backups):
    for dst, bak in backups or []:
        try:
            if os.path.isfile(bak):
                shutil.copy2(bak, dst)
        except OSError:
            pass


def _restore_journald_tuning(old_text, existed):
    try:
        if existed:
            with open(JOURNALD_TUNING_DST, "w", encoding="utf-8") as f:
                f.write(old_text)
        elif os.path.isfile(JOURNALD_TUNING_DST):
            os.unlink(JOURNALD_TUNING_DST)
    except OSError:
        pass


def _ensure_journald_tuning():
    """启动期幂等自愈（v0.3.1.96 / 方案 J3+J4，v0.3.1.102 收敛重复键）——写 journald 参数 drop-in。

    背景（2026-12-04 事故）：硬复位打断 journal 写入 → `system.journal` 损坏 →
    下次启动新建失败 → `system_journal` 句柄 NULL → 静默丢全部 `_UID=0` 日志。
    这里把「复位时未落盘窗口」和「单文件损坏损失面」同时压小：

      · SyncIntervalSec=30s   默认 5min → 缩短 10 倍（每 30s 一次 fsync，
                              按当前日志量负担可忽略）
      · SystemMaxFileSize=16M 默认（本项目此前设 64M）→ 16M，损坏最多丢 16M
      · SystemMaxUse=600M     总量上限（唯一来源）

    v0.3.1.102（M171）：顺带把主配置里 `/etc/systemd/journald.conf` 的
    SystemMaxUse=1G 与手工 drop-in `99-a7z-limits.conf`（600M/64M）收敛掉，
    并校验最终合并值；校验失败回滚备份并恢复原配置。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    want = (
        "[Journal]\n"
        "# A7Z v0.3.1.102（2026-12-04 journald 静默停写事故后新增）\n"
        "# 本文件是 journald 参数的**唯一权威来源**；主配置与 99-a7z-limits.conf 的\n"
        "# 同名旧键已由 _ensure_journald_tuning 迁移注释/移除（M171）。\n"
        "# 默认 5min；缩到 30s，把「复位瞬间未落盘窗口」缩短 10 倍\n"
        "SyncIntervalSec=30s\n"
        "# 单文件 64M -> 16M：损坏时最多丢 16M\n"
        "SystemMaxFileSize=16M\n"
        "SystemMaxUse=600M\n"
        "# 保留策略：与旧 99-a7z-limits.conf 的 MaxRetentionSec=30day 保持一致\n"
        "MaxRetentionSec=30day\n"
    )
    try:
        had_tuning = os.path.isfile(JOURNALD_TUNING_DST)
        have = ""
        if had_tuning:
            try:
                with open(JOURNALD_TUNING_DST, "r", encoding="utf-8") as f:
                    have = f.read()
            except OSError:
                have = ""
        tuned_changed = (have != want)
        if tuned_changed:
            d = os.path.dirname(JOURNALD_TUNING_DST)
            os.makedirs(d, exist_ok=True)
            tmp = JOURNALD_TUNING_DST + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, JOURNALD_TUNING_DST)

        mig_changed, mig_msg, backups = _migrate_journald_legacy()

        def _rollback():
            _restore_journald_backups(backups)
            if tuned_changed:
                _restore_journald_tuning(have, had_tuning)
            try:
                _run(["systemctl", "restart", "systemd-journald"], timeout=25)
            except Exception:
                pass

        # 迁移失败（含含未知键拒绝/OSError）必须按失败处理，不能靠子串猜
        if not mig_changed and mig_msg:
            if tuned_changed:
                _rollback()
            return False, mig_msg

        if tuned_changed or mig_changed:
            try:
                rc, _o, err = _run(["systemctl", "restart", "systemd-journald"],
                                   timeout=25)
            except Exception as e:
                _rollback()
                return False, "重启 journald 异常（已回滚）: %s" % e
            if rc != 0:
                _rollback()
                return False, ("写入 journald 配置但重启 journald 失败: %s"
                               % err)

        # 回读**最终合并值**：写完不算数，被后续 drop-in 覆盖才算白干
        # （2026-12-10 真机就是 50-a7z-tuning.conf 被 99-a7z-limits.conf 覆盖）。
        # v0.3.1.97（M159）：**内容没变也要复核** —— 原来只在 changed 分支校验，
        # 一旦别的 drop-in 后来插到更后面，永远发现不了（与 M158 同一类错误）。
        eff = _journald_effective_values()
        if not eff:
            # docstring 承诺「无法验证只提示、不判失败」，v0.3.1.96 这里反着写了
            import logging
            logging.getLogger(__name__).warning(
                "journald 生效值无法验证（systemd-analyze 不可用），跳过校验")
            return None, ""
        bad = []
        for k, v in (("SyncIntervalSec", "30s"),
                     ("SystemMaxFileSize", "16M"),
                     ("SystemMaxUse", "600M"),
                     ("MaxRetentionSec", "30day")):
            if eff.get(k) != v:
                bad.append("%s=%s(期望 %s)" % (k, eff.get(k), v))
        if bad:
            if mig_changed or tuned_changed:
                _rollback()
                return False, ("journald 调优未生效（%s），已回滚旧配置"
                               % ", ".join(bad))
            return False, ("journald 调优未生效（被其它 drop-in 覆盖？实际值：%s）"
                           % ", ".join(bad))
        if not tuned_changed and not mig_changed:
            return None, ""
        parts = []
        if tuned_changed:
            parts.append("写入 99-a7z-tuning.conf")
        if mig_msg:
            parts.append(mig_msg)
        return True, ("journald 配置已收敛并重启（%s；生效值 SyncIntervalSec=30s / "
                      "SystemMaxFileSize=16M / SystemMaxUse=600M / "
                      "MaxRetentionSec=30day）" % "；".join(parts))
    except Exception as e:
        return False, f"journald 调优异常: {e}"


def _journald_effective_values() -> dict:
    """读 journald 的**最终合并配置**（同名键取最后一次出现 = 生效值）。

    drop-in 按文件名字典序叠加，后出现的覆盖前面的 —— 只检查「我写的文件」
    无法发现被别的文件盖掉。`systemd-analyze cat-config` 不存在时返回空 dict，
    调用方按「无法验证」处理（只提示，不当作失败）。
    """
    try:
        rc, out, _e = _run(["systemd-analyze", "cat-config",
                            "systemd/journald.conf"], timeout=20)
        if rc != 0 or not out:
            return {}
        d = {}
        for line in out.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            if "=" in s:
                k, v = s.split("=", 1)
                d[k.strip()] = v.strip()
        return d
    except Exception:
        return {}


def _jheal_ran_this_boot() -> bool:
    """本 boot 是否已跑过 journald 自愈 —— 用 boot_id 比对，不碰时间。

    v0.3.1.97 修正（M159）：原实现用 `time.time() - /proc/uptime` 反推开机时刻，
    而本机**没有 RTC**，开机后 NTP 校正会把墙钟整体跳变 → 结论可能反转成
    「已跑过」而漏跑自愈。boot_id 由内核每次启动随机生成，与时钟无关。
    """
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as f:
            cur = (f.read() or "").strip()
        if not cur:
            return False
        with open("/opt/radxa_data/teslausb/data/journald_heal_result.json",
                  "r", encoding="utf-8") as f:
            rec = json.load(f)
        return (rec.get("boot_id") or "") == cur
    except Exception:
        return False


def _ensure_journald_heal_service():
    """启动期幂等自愈（v0.3.1.96 / 方案 J2）——安装并跑一次 journald 自愈单元。

    单元与 usb-guard / kernel-log 同样是「无主资产」：MANAGED_FILES 只负责上传，
    enable/daemon-reload 必须靠本钩子（M45/M75）。oneshot 的 ExecStart 本身幂等，
    所以每次启动都 start 一次即可（本次升级后当前 boot 已过 multi-user.target，
    不补这一次就要等下次开机才生效）。

    用 `--no-block` 异步拉起：脚本里 verify 扫 600MB 归档可能几十秒，
    不能阻塞启动期自愈线程。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services",
                       JHEAL_SVC)
    if not os.path.isfile(src):
        return False, f"单元源文件缺失: {src}"
    try:
        with open(src, "r", encoding="utf-8") as f:
            want = f.read()

        have = ""
        if os.path.isfile(JHEAL_SVC_DST):
            try:
                with open(JHEAL_SVC_DST, "r", encoding="utf-8") as f:
                    have = f.read()
            except OSError:
                have = ""

        changed = (have != want)
        if changed:
            tmp = "/tmp/" + JHEAL_SVC
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, JHEAL_SVC_DST], timeout=30)
            if rc != 0:
                return False, f"安装 {JHEAL_SVC} 失败: {err}"
            _run(["systemctl", "daemon-reload"], timeout=30)

        rc, out, _e = _run(["systemctl", "is-enabled", JHEAL_SVC], timeout=15)
        enabled = (out or "").strip().startswith("enabled")
        if not enabled:
            _run(["systemctl", "enable", JHEAL_SVC], timeout=30)

        # 本 boot 已成功跑过就不再重复（verify 扫归档很重，没必要每次自愈都跑）
        if not changed and _jheal_ran_this_boot():
            return None, ""

        # 注意：oneshot 用 `start` 而不是 `restart` —— restart 在「从未运行过」
        # 时行为等价，但 active(inactive) 判定在 oneshot 上不可靠，start 更简单。
        rc, _o, err = _run(["systemctl", "start", "--no-block", JHEAL_SVC],
                           timeout=20)
        if rc != 0:
            return False, f"拉起 {JHEAL_SVC} 失败: {err}"

        if changed or not enabled:
            return True, f"{JHEAL_SVC} 已安装并提交执行（changed={changed} enabled={enabled}）"
        return True, f"{JHEAL_SVC} 已提交执行"
    except Exception as e:
        return False, f"确保 {JHEAL_SVC} 异常: {e}"


def _ensure_journald_prune_timer():
    """每日清理 ``.journal~`` 残留（v0.3.1.98 / J5）—— 安装并 enable timer。

    为什么必须是 timer 而不能只给 CLI：``.journal~`` 是**持续产生**的
    （每次 rotate 被打断就留一个，实测 24 个 / 457MB 占 journal 目录 78%）。
    只发布一个没人调用的子命令 = 需求实际未生效。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败（警告不阻断）。
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services")
    touched = False
    for name, dst in ((JPRUNE_SVC, JPRUNE_SVC_DST),
                      (JPRUNE_TIMER, JPRUNE_TIMER_DST)):
        src = os.path.join(base, name)
        if not os.path.isfile(src):
            return False, f"单元源文件缺失: {src}"
        try:
            with open(src, "r", encoding="utf-8") as f:
                want = f.read()
            have = ""
            if os.path.isfile(dst):
                try:
                    with open(dst, "r", encoding="utf-8") as f:
                        have = f.read()
                except OSError:
                    have = ""
            if have == want:
                continue
            tmp = "/tmp/" + name
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, dst], timeout=30)
            if rc != 0:
                return False, f"安装 {name} 失败: {err}"
            touched = True
        except OSError as e:
            return False, f"安装 {name} 异常: {e}"

    if touched:
        _run(["systemctl", "daemon-reload"], timeout=30)

    rc, out, _e = _run(["systemctl", "is-enabled", JPRUNE_TIMER], timeout=15)
    if not (out or "").strip().startswith("enabled"):
        rc2, _o, err = _run(["systemctl", "enable", "--now", JPRUNE_TIMER],
                            timeout=40)
        if rc2 != 0:
            return False, f"enable {JPRUNE_TIMER} 失败: {err}"
        return True, f"已安装并启用 {JPRUNE_TIMER}（每日 04:00 清理 .journal~）"
    if touched:
        _run(["systemctl", "start", JPRUNE_TIMER], timeout=30)
        return True, f"已更新 {JPRUNE_TIMER}"
    return None, ""


def _ensure_logrotate_units():
    """启动期幂等自愈（v0.3.1.102 / M171）—— 安装并启用日志按天轮转 timer。

    此前 logrotate 的 service/timer 只存在于设备、仓库里只有脚本本身，也不在
    MANAGED_FILES；清理或换机即丢失（M45）。现随包分发，由本钩子安装/启用。
    首次安装或单元内容变化时立即跑一次轮转（把旧编号归档迁入按天命名）。
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "services")
    touched = False
    for name, dst in ((LOGROTATE_SVC, LOGROTATE_SVC_DST),
                      (LOGROTATE_TIMER, LOGROTATE_TIMER_DST)):
        src = os.path.join(base, name)
        if not os.path.isfile(src):
            return False, f"单元源文件缺失: {src}"
        try:
            with open(src, "r", encoding="utf-8") as f:
                want = f.read()
            have = ""
            if os.path.isfile(dst):
                try:
                    with open(dst, "r", encoding="utf-8") as f:
                        have = f.read()
                except OSError:
                    have = ""
            if have == want:
                continue
            tmp = "/tmp/" + name
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(tmp, 0o644)
            rc, _o, err = _run(["cp", "-f", tmp, dst], timeout=30)
            if rc != 0:
                return False, f"安装 {name} 失败: {err}"
            touched = True
        except OSError as e:
            return False, f"安装 {name} 异常: {e}"

    if touched:
        _run(["systemctl", "daemon-reload"], timeout=30)

    rc, out, _e = _run(["systemctl", "is-enabled", LOGROTATE_TIMER], timeout=15)
    enabled = (out or "").strip().startswith("enabled")
    if not enabled:
        rc2, _o, err = _run(["systemctl", "enable", "--now", LOGROTATE_TIMER],
                            timeout=40)
        if rc2 != 0:
            return False, f"enable {LOGROTATE_TIMER} 失败: {err}"
        rc3, _o3, err3 = _run(
            ["systemctl", "start", "--no-block", LOGROTATE_SVC], timeout=15)
        if rc3 != 0:
            return False, f"启动 {LOGROTATE_SVC} 失败: {err3}"
        return True, f"已安装并启用 {LOGROTATE_TIMER}（并提交一次按天轮转）"
    if touched:
        _run(["systemctl", "start", LOGROTATE_TIMER], timeout=30)
        rc3, _o3, err3 = _run(
            ["systemctl", "start", "--no-block", LOGROTATE_SVC], timeout=15)
        if rc3 != 0:
            return False, f"启动 {LOGROTATE_SVC} 失败: {err3}"
        return True, f"已更新 {LOGROTATE_TIMER} 并提交一次按天轮转"
    return None, ""


def _kernel_cmdline_backup_dir():
    root = os.path.join(config.DATA_DIR, "backup", "kernel-cmdline")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d = os.path.join(root, stamp)
    n = 1
    while os.path.exists(d):
        d = os.path.join(root, "%s-%d" % (stamp, n))
        n += 1
    return d


def _ensure_kernel_watchdog_cmdline():
    """启动期幂等自愈（v0.3.1.104 / M173；v0.4.0.5 扩展 NVMe 电源参数）——
    让 reboot() 之后硬件看门狗仍保持武装，并禁用 NVMe/PCIe 省电导致的 D3cold 挂死。

    背景（2026-12-15 23:01 `reboot` 后 57 分钟无响应、只能断电，M173）：
    `sunxi_wdt` probe 调 `watchdog_stop_on_reboot()`，内核据此注册 reboot notifier，
    在 `SYS_RESTART`(= `SYS_DOWN`) 时调 `ops->stop()` 停掉硬件看门狗。于是若系统卡在
    `reboot(2)` 之后的阶段（device_shutdown / machine_restart(ATF) / U-Boot），
    没有任何东西能复位整机 —— 用户态喂狗窗口只能覆盖 systemd 关机前段。
    内核命令行 `watchdog.stop_on_reboot=0` 会清掉该标志、不注册 notifier。

    背景（v0.4.0.5 / M182）：R9 上 NVMe 盘 APST 100ms 进 PS3/PS4 后 PCIe 链路掉电
    进入 D3cold，无法回到 D0（`Unable to change power state from D3cold to D0`），
    控制器失联。内核建议 `nvme_core.default_ps_max_latency_us=0 pcie_aspm=off
    pcie_port_pm=off`（分别关闭 APST / PCIe ASPM / 端口 runtime PM）。

    动作（仅当缺参时执行，幂等）：
      1. 备份 /etc/kernel/cmdline 与 /boot/extlinux/extlinux.conf 到
         `data/backup/kernel-cmdline/<ts>/`；
      2. cmdline 末尾追加缺失的参数（`KERNEL_CMDLINE_TOKENS`；已存在则只重建 extlinux）；
      3. 跑 `/usr/sbin/u-boot-update`，**回读** extlinux.conf 的 append 行确认参数全在；
      4. 任一步失败恢复两个备份并返回 False（警告不阻断启动）。

    返回 (ok, msg)：True 已处理 / None 无需处理 / False 失败。
    """
    tokens = KERNEL_CMDLINE_TOKENS
    try:
        if not os.path.isfile(KERNEL_CMDLINE_PATH):
            return False, f"找不到 {KERNEL_CMDLINE_PATH}（静态启动参数未知，拒绝改动）"
        with open(KERNEL_CMDLINE_PATH, "r", encoding="utf-8") as f:
            cur = f.read()
        cmd_tokens = set(cur.split())
        cmd_missing = [t for t in tokens if t not in cmd_tokens]

        ext_text = ""
        if os.path.isfile(EXTLINUX_CONF_PATH):
            try:
                with open(EXTLINUX_CONF_PATH, "r", encoding="utf-8") as f:
                    ext_text = f.read()
            except OSError:
                ext_text = ""

        def _append_lines(text):
            return [ln for ln in text.splitlines()
                    if ln.strip().startswith("append ")]

        old_appends = _append_lines(ext_text)
        ext_missing = [t for t in tokens if not (
            old_appends and all(t in ln.split() for ln in old_appends))]
        if not cmd_missing and not ext_missing:
            return None, ""
        if not os.path.isfile(UBOOT_UPDATE_BIN):
            return False, f"缺少 {UBOOT_UPDATE_BIN}，无法重新生成 extlinux.conf"

        old_tokens = set()
        for ln in old_appends:
            old_tokens.update(ln.split()[1:])

        bdir = _kernel_cmdline_backup_dir()
        os.makedirs(bdir, exist_ok=True)
        cmd_bak = os.path.join(bdir, "cmdline")
        ext_bak = os.path.join(bdir, "extlinux.conf")
        shutil.copy2(KERNEL_CMDLINE_PATH, cmd_bak)
        ext_existed = os.path.isfile(EXTLINUX_CONF_PATH)
        if ext_existed:
            shutil.copy2(EXTLINUX_CONF_PATH, ext_bak)

        def _rollback():
            """恢复两文件并**回读核对**；返回 False 表示恢复不完整（不得谎报已恢复）。"""
            ok = True
            try:
                if os.path.isfile(cmd_bak):
                    shutil.copy2(cmd_bak, KERNEL_CMDLINE_PATH)
                    with open(KERNEL_CMDLINE_PATH, "rb") as f1, \
                            open(cmd_bak, "rb") as f2:
                        if f1.read() != f2.read():
                            ok = False
            except OSError:
                ok = False
            try:
                if ext_existed and os.path.isfile(ext_bak):
                    shutil.copy2(ext_bak, EXTLINUX_CONF_PATH)
                    with open(EXTLINUX_CONF_PATH, "rb") as f1, \
                            open(ext_bak, "rb") as f2:
                        if f1.read() != f2.read():
                            ok = False
                elif not ext_existed and os.path.isfile(EXTLINUX_CONF_PATH):
                    os.unlink(EXTLINUX_CONF_PATH)
            except OSError:
                ok = False
            return ok

        def _rb_msg():
            return "" if _rollback() else (
                "；⚠️ 自动回滚未完整生效，请手工核对备份 %s" % bdir)

        if cmd_missing:
            new_text = cur.rstrip("\r\n") + " " + " ".join(cmd_missing) + "\n"
            tmp = KERNEL_CMDLINE_PATH + ".tmp"
            st = os.stat(KERNEL_CMDLINE_PATH)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(new_text)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, st.st_mode & 0o777)
            os.replace(tmp, KERNEL_CMDLINE_PATH)

        # 注意：_run 可能抛 TimeoutExpired/OSError（不是返回非 0），此时 cmdline 已改，
        # 必须在异常路径也回滚（v0.3.1.104 自审补）。
        try:
            rc, _o, err = _run([UBOOT_UPDATE_BIN], timeout=60)
            if rc != 0:
                return False, f"u-boot-update 失败: {err}" + _rb_msg()

            # 回读最终产物：写进 cmdline ≠ 生成的 extlinux.conf 里真的有
            try:
                with open(EXTLINUX_CONF_PATH, "r", encoding="utf-8") as f:
                    new_ext = f.read()
            except OSError:
                new_ext = ""
            new_appends = _append_lines(new_ext)
            new_tokens = set()
            for ln in new_appends:
                new_tokens.update(ln.split()[1:])
            missing_after = [t for t in tokens if not (
                new_appends and all(t in ln.split() for ln in new_appends))]
            if missing_after:
                return False, (
                    "u-boot-update 后 extlinux.conf 的 append 行仍不含 %s"
                    "（检查 U_BOOT_PARAMETERS 来源）" % " ".join(missing_after)) + _rb_msg()
            # 旧参数不得被 u-boot-update 悄悄丢掉（实测设备 extlinux 有 cma=128M
            # 而 /etc/kernel/cmdline 没有 —— 直接重生成会把它删掉，必须拦下）
            missing = sorted(old_tokens - new_tokens)
            if missing:
                return False, (
                    "u-boot-update 会丢弃原有启动参数 %s（cmdline 与 extlinux 不一致，"
                    "拒绝自动改：先对齐 /etc/kernel/cmdline 再重试）"
                    % " ".join(missing)) + _rb_msg()
        except Exception as e:
            return False, f"u-boot-update 执行异常: {e}" + _rb_msg()
        added = cmd_missing or ext_missing
        return True, ("已补齐启动参数 %s 并重新生成 extlinux.conf（备份 %s）"
                      % (" ".join(added), bdir))
    except Exception as e:
        return False, f"kernel cmdline 自愈异常: {e}"


def startup_self_heal():
    """启动期幂等自愈（v0.3.1.56 / M75）——供 app.py 开机调用，补齐钩子自举缺口。

    后置钩子在升级流程中由"当前运行的旧版本进程"执行，而钩子函数只存在于新版本
    代码中，因此它永远滞后一个版本才生效：从 v55 之前的版本直接升到 v55+，本次升级
    不会停用遗留 usb-gadget.service。改为每次启动都检查一次，覆盖所有升级路径。

    v0.3.1.57 / M80 起同时负责安装并拉起 teslausb-usb-guard.service（同理：新服务的
    systemd 单元不能依赖升级后置钩子自举）。

    v0.3.1.58 起再增 teslausb-kernel-log.service（持久化内核日志采集，绕开 journald
    归档缺失盲区），同样靠本启动期钩子安装并拉起。

    v0.3.1.59 起再增 teslausb-rtc-sync.timer（时钟有效即回写 RTC；RTC 掉电不保时
    导致冷启动时钟错、journald 归档被错误时间戳拖累，见 10-01 事故 F1）。

    幂等、best-effort；返回 (ok, msg)：
      True 有项目被处理 / None 全部无需处理 / False 有项目失败（调用方警告不阻断）。
    """
    done, failed = [], []
    for fn in (_disable_legacy_gadget_service, _ensure_usb_guard_service,
               _ensure_kernel_log_service, _ensure_rtc_sync_service,
               # v0.4.0.5：异常关机后自动采集上一次 boot 日志（独立于版本目录）
               _ensure_bootlog_service,
               # v0.4.0.5（M182）：禁止系统挂起/休眠（22 分钟失联的 suspend→resume）
               _ensure_no_suspend,
               # v0.3.1.96：先让调优配置生效（会 restart journald，顺带重建
               # 可能已 NULL 的 system_journal 句柄），再由 heal 服务做探针收尾
               _ensure_journald_tuning, _ensure_journald_heal_service,
               # v0.3.1.98（J5）：清理 rotate 中断残留的 .journal~（每日 timer）
               _ensure_journald_prune_timer,
               # v0.3.1.102（M171）：每日按天轮转（含 net/shutdown-trace/kernel_live/auth_audit）
               _ensure_logrotate_units,
               # v0.3.1.104（M173）：reboot 路径保持硬件看门狗武装（cmdline 参数，防再次死机）
               _ensure_kernel_watchdog_cmdline,
               _refresh_project_services):
        try:
            ok, msg = fn()
        except Exception as e:
            ok, msg = False, f"{getattr(fn, '__name__', 'hook')} 异常: {e}"
        if ok is True and msg:
            done.append(msg)
        elif ok is False:
            failed.append(msg or getattr(fn, "__name__", "hook"))
    if failed:
        return False, "；".join(failed)
    if done:
        return True, "；".join(done)
    return None, ""


def _backup_current():
    """备份当前运行版本到 teslausb-bak/。**升级前必须成功，否则不升级。**

    v0.3.1.84（M139）加三道校验——旧实现是"尽力而为"，失败只 warning 就继续升：
      ① base 必须是**真实版本目录**：目标缺失时 `get_current_version_dir()` 会拿到软链
         路径本身，包名变成 `teslausb-vteslausb.tar.gz`、内容近乎空（2026-11-10：8994 B）；
      ② 包内必须含 `app.py` 与 `config/`——否则"备份成功"也回不到能跑的版本；
      ③ 体积下限 `MIN_BACKUP_BYTES`。
    """
    current = get_current_version_dir()
    if not current or not os.path.isdir(current):
        return False, "当前部署目录不存在"
    real = os.path.realpath(current)
    m = _VERSION_DIR_RE.match(os.path.basename(real))
    if not m:
        return False, f"部署目录不是版本目录（{real}），拒绝备份"
    version = "%s.%s.%s" % (m.group(1), m.group(2), m.group(3))
    if m.group(4):
        version += "." + m.group(4)
    ok, msg = _pack_version_dir(real, version)
    if not ok:
        return False, msg
    try:
        size = os.path.getsize(msg)
        if size < MIN_BACKUP_BYTES:
            return False, f"备份包过小（{size} B < {MIN_BACKUP_BYTES}），疑似打包不完整"
        with tarfile.open(msg, "r:*") as tf:
            names = tf.getnames()
        has_app = any(n == "app.py" or n.endswith("/app.py") for n in names)
        has_cfg = any(n.startswith("config/") for n in names)
        if not has_app or not has_cfg:
            return False, "备份包内容不完整（app.py=%s, config=%s）" % (has_app, has_cfg)
    except Exception as exc:
        return False, f"备份包校验失败: {exc}"
    return True, f"teslausb-bak/{os.path.basename(msg)}"


def _switch_symlink(target_dir):
    """把部署根软链切到 target_dir。**拒绝**在"真实目录"布局上自动切换。

    旧代码对真实目录执行 `shutil.rmtree(SYMLINK)` —— 那会把整个部署（含 config/data）
    直接删掉再建软链（2026-11-10 实证：`/opt/radxa_data/teslausb` 一度是真目录，
    一次升级把它删了，配置靠"备份-恢复"侥幸拼回来，sqlite 丢了表）。
    """
    if os.path.islink(SYMLINK):
        os.unlink(SYMLINK)
    elif os.path.isdir(SYMLINK):
        raise UserDataError(
            "部署根 %s 是真实目录（旧扁平布局），拒绝自动切换；请先手工迁移成软链" % SYMLINK)
    os.symlink(target_dir, SYMLINK)


# ═══════════════════════════════════════════════════════════════
# 存储治理（v0.3.1.74）
#   缩略图共享目录 / 旧版本目录清理 / 遗留临时目录清理
#   安全原则：只碰 DEPLOY_BASE 下**名字严格匹配版本号**的真实目录，
#            永不删除符号链接、当前运行目录、以及 shared/ teslausb-bak/ 等特殊目录。
# ═══════════════════════════════════════════════════════════════
_VERSION_DIR_RE = re.compile(r'^teslausb-v(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$')
# 这些名字即使匹配规则也绝不参与清理
_VERSION_DIR_NEVER = {"shared", "teslausb", "teslausb-bak", "teslausb-backups"}


def _version_dir_key(name):
    """teslausb-v0.3.1.72 → (0,3,1,72)；不匹配返回 None（= 非版本目录，永不删除）。"""
    m = _VERSION_DIR_RE.match(name or "")
    if not m:
        return None
    return tuple(int(x or 0) for x in m.groups())


def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _merge_into_shared(src, dst):
    """把 src 下**共享目录里还没有的**条目搬进 dst（同文件系统下 os.replace 瞬时完成）。

    返回 (moved, skipped)。skipped = 共享目录已存在同名项（重复副本），
    调用方随后 rmtree(src) 即可去重，不会覆盖共享目录里的现有文件。
    """
    moved = skipped = 0
    os.makedirs(dst, exist_ok=True)
    for entry in os.scandir(src):
        target = os.path.join(dst, entry.name)
        if os.path.lexists(target):
            skipped += 1
            continue
        try:
            os.replace(entry.path, target)
            moved += 1
        except OSError:
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.copytree(entry.path, target, dirs_exist_ok=True, symlinks=True)
                else:
                    shutil.copy2(entry.path, target)
                moved += 1
            except Exception:
                skipped += 1
    return moved, skipped


def ensure_shared_thumbnails(version_dir=None):
    """把 <version_dir>/static/thumbnails 统一成指向共享目录的 symlink（幂等）。

    三种情形：
      · 已是 -> SHARED_THUMBNAILS 的链接：直接返回；
      · 是真实目录：内容并入共享目录（同名跳过）后删除，再建链接；
      · 链到别处：thumbnails 只是可再生缓存，改指共享目录。

    返回 (ok, message)。
    """
    version_dir = version_dir or get_current_version_dir()
    if not version_dir or not os.path.isdir(version_dir):
        return False, "版本目录不存在：%r" % (version_dir,)
    link = os.path.join(version_dir, "static", "thumbnails")
    shared_real = os.path.realpath(SHARED_THUMBNAILS)
    try:
        os.makedirs(SHARED_THUMBNAILS, exist_ok=True)
    except OSError as e:
        return False, "创建共享目录失败: %s" % e

    if os.path.islink(link):
        if os.path.realpath(link) == shared_real:
            return True, "已指向共享目录"
        try:
            os.unlink(link)
        except OSError as e:
            return False, "替换旧链接失败: %s" % e
    elif os.path.isdir(link):
        try:
            moved, skipped = _merge_into_shared(link, SHARED_THUMBNAILS)
            shutil.rmtree(link)
        except OSError as e:
            return False, "迁移旧缩略图失败: %s" % e
        try:
            os.symlink(SHARED_THUMBNAILS, link)
        except OSError as e:
            return False, "创建链接失败: %s" % e
        return True, "已迁移 %d 个文件（去重 %d 个）到共享目录" % (moved, skipped)

    try:
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(SHARED_THUMBNAILS, link)
    except OSError as e:
        return False, "创建链接失败: %s" % e
    return True, "已建立指向共享目录的链接"


def prune_version_dirs(keep=VERSION_DIR_KEEP, protect=None):
    """删除更早的版本目录，保留最近 keep 个。

    安全护栏（任一不满足就跳过该条目，绝不抛异常）：
      1. 只处理 DEPLOY_BASE 下**真实目录**且名字严格匹配 teslausb-v<数字>.<数字>.<数字>[.<数字>]
         —— tim/、shared/、teslausb-web/、vmanual-upload/ 等一律不碰；
      2. 路径 realpath 的父目录必须就是 DEPLOY_BASE（防 ../ 穿越）；
      3. 符号链接一律跳过；SYMLINK 当前指向的目录 + protect 列表永不删除；
      4. keep <= 0 时直接返回（防误配置成"全删"）。

    返回 (removed_names, freed_bytes, skipped_names)。
    """
    if not isinstance(keep, int) or keep <= 0:
        return [], 0, []
    base = os.path.realpath(DEPLOY_BASE)
    if not os.path.isdir(base):
        return [], 0, []

    prot = set()
    for p in (protect or []):
        if p:
            try:
                prot.add(os.path.realpath(p))
            except OSError:
                pass
    try:
        if os.path.islink(SYMLINK):
            prot.add(os.path.realpath(SYMLINK))
    except OSError:
        pass

    entries = []
    try:
        names = os.listdir(base)
    except OSError:
        return [], 0, []
    for name in names:
        if name in _VERSION_DIR_NEVER:
            continue
        full = os.path.join(base, name)
        key = _version_dir_key(name)
        if key is None:
            continue                      # 非版本目录 → 永不删除
        if os.path.islink(full) or not os.path.isdir(full):
            continue                      # 符号链接 / 非目录 → 跳过
        try:
            if os.path.dirname(os.path.realpath(full)) != base:
                continue                  # 父目录不是 DEPLOY_BASE → 跳过
        except OSError:
            continue
        entries.append((key, name, full))

    entries.sort(key=lambda x: x[0], reverse=True)
    removed, freed, skipped = [], 0, []
    for idx, (_key, name, full) in enumerate(entries):
        if idx < keep:
            continue                      # 最近 keep 个保留
        if os.path.realpath(full) in prot:
            skipped.append(name + "(在用)")
            continue
        size = _dir_size(full)
        try:
            shutil.rmtree(full)
        except Exception as e:
            skipped.append("%s(%s)" % (name, e))
            continue
        removed.append(name)
        freed += size
    return removed, freed, skipped


def cleanup_stale_temp(min_age=KEEP_TMP_MIN_AGE):
    """清理 /tmp 下**遗留**的 upgrade-keep-*（保留正在使用的：年龄 < min_age）。"""
    removed = []
    tmp = tempfile.gettempdir()
    now = time.time()
    try:
        names = os.listdir(tmp)
    except OSError:
        return removed
    for name in names:
        if not name.startswith(KEEP_TMP_PREFIX):
            continue
        p = os.path.join(tmp, name)
        try:
            if now - os.path.getmtime(p) < min_age:
                continue
        except OSError:
            continue
        try:
            shutil.rmtree(p, ignore_errors=True)
            removed.append(name)
        except OSError:
            pass
    return removed


def _post_upgrade_storage(new_dir, steps):
    """升级收尾：缩略图共享 + 旧版本清理 + 遗留临时目录清理（每步都不阻断升级）。"""
    try:
        ok, msg = ensure_shared_thumbnails(new_dir)
        steps.append(("缩略图共享: " + msg) if ok else ("缩略图共享警告: " + msg))
    except Exception as e:
        steps.append("缩略图共享异常: %s" % e)
    try:
        removed, freed, skipped = prune_version_dirs(keep=VERSION_DIR_KEEP, protect=[new_dir])
        if removed:
            steps.append("已清理旧版本 %d 个（释放 %.1f MB）: %s"
                         % (len(removed), freed / 1024.0 / 1024.0, ", ".join(removed)))
        if skipped:
            steps.append("未清理: %s" % ", ".join(skipped))
    except Exception as e:
        steps.append("旧版本清理异常: %s" % e)
    try:
        stale = cleanup_stale_temp()
        if stale:
            steps.append("已清理遗留临时目录 %d 个" % len(stale))
    except Exception as e:
        steps.append("临时目录清理异常: %s" % e)


def _prune_bak(keep=BAK_KEEP):
    """清理 teslausb-bak 多余压缩包（保留 keep 个最新的）。

    按版本号数字序排序（字符串序会把 .9 排在 .35 前面 → 误删最新备份）。
    """
    if not os.path.isdir(BAK_DIR):
        return
    try:
        tars = [f for f in os.listdir(BAK_DIR)
                if re.match(r'^teslausb-v\d+\.\d+\.\d+(\.\d+)?\.tar\.gz$', f)]
        tars.sort(key=lambda f: [int(p) for p in
                                 re.sub(r'^teslausb-v|\.tar\.gz$', '', f).split('.')],
                  reverse=True)
        for f in tars[keep:]:
            for p in (os.path.join(BAK_DIR, f), os.path.join(BAK_DIR, f + ".sha256")):
                try:
                    if os.path.exists(p):
                        os.unlink(p)
                except OSError:
                    pass
    except OSError:
        pass


def _migrate_legacy_backups():
    """一次性迁移：旧 teslausb-backups 目录级备份 → 打包归档到 teslausb-bak → 删除目录（幂等）。

    用户确认（v0.3.1.35）：旧备份一次性打包归档后废弃。
    幂等：bak 已有同版本压缩包则直接删旧目录；无则打包成功才删，失败保留。
    """
    if not os.path.isdir(BACKUP_DIR):
        return
    try:
        for name in os.listdir(BACKUP_DIR):
            d = os.path.join(BACKUP_DIR, name)
            if not os.path.isdir(d) or os.path.islink(d):
                continue
            # 🟡5：收紧正则，仅迁移标准版本目录（防 teslausb-vfoo 等非法名）
            m = re.match(r'^teslausb-v(\d+\.\d+\.\d+(?:\.\d+)?)$', name)
            if not m:
                continue
            ver = m.group(1)
            bak_tar = os.path.join(BAK_DIR, f"teslausb-v{ver}.tar.gz")
            if os.path.isfile(bak_tar):
                shutil.rmtree(d, ignore_errors=True)  # 已有备份 → 直接删旧目录
                continue
            ok, _ = _pack_version_dir(d, ver)
            if ok:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        # 迁移失败不阻塞主流程（旧目录仍可被兼容扫描使用）
        pass


def _extract_and_setup(tarball, target_dir):
    os.makedirs(target_dir, exist_ok=True)
    rc, stdout, stderr = _run(
        ["tar", "xzf", tarball, "-C", target_dir],
        timeout=120
    )
    if rc != 0:
        return False, f"解压失败: {stderr}"

    # 依赖安装：直接使用系统 python3/pip3
    # 注意：systemd service (teslausb-web) 使用 /usr/bin/python3，不依赖 venv
    req = os.path.join(target_dir, "requirements.txt")
    if os.path.exists(req):
        # 优先用系统 pip3，回退到 python3 -m pip
        system_pip = shutil.which("pip3") or shutil.which("pip")
        if system_pip:
            rc, stdout, stderr = _run([system_pip, "install", "-r", req], timeout=300)
        else:
            rc, stdout, stderr = _run(["python3", "-m", "pip", "install", "-r", req], timeout=300)
        if rc != 0:
            # 不阻塞升级：Flask 等核心依赖已在系统 python3 中预装
            import logging
            logging.getLogger(__name__).warning(f"依赖安装失败（服务使用系统 python3，可能不影响运行）: {stderr[:200]}")

    return True, target_dir


def _record_version(ver, sha256, source):
    history = _read_version_history()
    history.append({
        "version": ver,
        "installed_at": datetime.now().isoformat(),
        "sha256": sha256,
        "source": source,
    })
    os.makedirs(os.path.dirname(VERSION_FILE), exist_ok=True)
    with open(VERSION_FILE, "w") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)


def _read_version_history():
    if os.path.exists(VERSION_FILE):
        try:
            with open(VERSION_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return []
    return []


def _prune_backups(keep=2):
    """兼容旧入口：新备份走 teslausb-bak（_prune_bak），此处仅清理旧 backups 遗留目录"""
    if not os.path.isdir(BACKUP_DIR):
        return
    dirs = sorted(os.listdir(BACKUP_DIR), reverse=True)
    for d in dirs[keep:]:
        shutil.rmtree(os.path.join(BACKUP_DIR, d), ignore_errors=True)


def _cleanup(*paths):
    for p in paths:
        if p and os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                pass

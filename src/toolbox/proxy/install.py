"""固定发行版代理内核安装：可信 ZIP、受限解析及原子提交。

仅使用源码中固定的官方版本、长度和 SHA-256。下载、本地导入和每次
installed 检测均验证同一清单；保留可信 ZIP 以派生 exe 的校验值，
不信任本地 receipt、文件大小或曾经安装成功的标记。
下载入口仍为全局设置；本模块不执行内核，也不停止运行中的实例。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import os
import stat
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

from toolbox.component_trust import (
    AssetSpec, ComponentCancelled, ComponentTrustError, copy_verified_asset,
    download_asset, verify_asset,
)
from toolbox.config_manager import get_config_dir_readonly

CORE_VERSION = "v1.19.34"
CORE_ASSET = f"mihomo-windows-amd64-compatible-{CORE_VERSION}.zip"
CORE_URL = ("https://github.com/MetaCubeX/mihomo/releases/download/"
            f"{CORE_VERSION}/{CORE_ASSET}")
DOWNLOAD_PAGE = "https://github.com/MetaCubeX/mihomo/releases"
_CORE_SPEC = AssetSpec(
    "mihomo-windows-amd64-compatible", CORE_VERSION, CORE_URL, 22417383,
    "cd6738d4648cc1a5f48049a1343b697ab510889d648f045c5c780fc1ab443a79",
    ("release-assets.githubusercontent.com", "objects.githubusercontent.com"),
)

EXE_MIN_BYTES = 8 * 1024 * 1024
_EXE_MAX_BYTES = 80 * 1024 * 1024
_MAX_MEMBERS = 256
_MAX_UNPACKED = 160 * 1024 * 1024
_MAX_RATIO = 200
_CHUNK_BYTES = 256 * 1024
_MAX_SECONDS = 1800
_EXE_NAMES = {"mihomo.exe", "mihomo-windows-amd64-compatible.exe"}
_RESERVED = {"con", "prn", "aux", "nul", "clock$",
             *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_INSTALL_LOCK = threading.RLock()


class InstallError(RuntimeError):
    """Only fixed, non-sensitive messages may leave the installer."""


def _cancelled(cancel, started=None):
    try:
        stopped = cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel())
    except Exception:
        raise InstallError("无法确认内核安装状态，已停止操作") from None
    if stopped:
        raise InstallError("已取消内核安装，原有内核保持不变")
    if started is not None and time.monotonic() - started > _MAX_SECONDS:
        raise InstallError("内核安装超时，原有内核保持不变")


def _notify(callback, *args):
    if callback is not None:
        try:
            callback(*args)
        except Exception:
            raise InstallError("无法报告内核安装进度，已停止操作") from None


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _safe_path(path, *, directory=False):
    """Inspect before mkdir/open; never follow a link or Windows reparse point."""
    path = Path(path)
    if (not path.name or any(part == ".." for part in path.parts)
            or any(part.rstrip(" .") != part or ":" in part
                   or part.split(".", 1)[0].casefold() in _RESERVED
                   for part in path.parts if part != path.anchor)):
        raise InstallError("内核文件路径不安全，已停止操作")
    path = path.absolute()
    for parent in reversed(path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise InstallError("内核目录不安全，已停止操作")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (_is_link(info) or (not stat.S_ISDIR(info.st_mode) if directory else
                          not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise InstallError("内核文件类型不安全，已停止操作")
    return path


def _bin_dir(*, create=False):
    # settings.bin_dir() creates parents before inspection; use the owner's
    # side-effect-free path resolver and validate the same managed location.
    path = _safe_path(get_config_dir_readonly() / "proxy" / "bin", directory=True)
    if create:
        path.mkdir(parents=True, exist_ok=True)
        _safe_path(path, directory=True)
    return path


def part_path() -> Path:
    """兼容检测入口的缓存路径；仅复用整包校验通过的 ZIP，不做续传。"""
    try:
        return _safe_path(_bin_dir() / "mihomo.zip.part")
    except InstallError:
        raise
    except Exception:
        raise InstallError("无法安全访问内核缓存，已停止操作") from None


def sources() -> list[tuple[str, str]]:
    """仅允许固定官方资产；旧镜像与任意 core_mirror 均不读取或连接。"""
    return [("GitHub 固定版本", CORE_URL)]


def rank_sources(status=None) -> list[tuple[str, str]]:
    _notify(status, "仅使用固定版本与 SHA-256 校验的官方内核包")
    return sources()


def _ensure_idle(proxy_core=None):
    try:
        if proxy_core is None:
            from .core import core as proxy_core
        running = proxy_core.is_running()
    except Exception:
        raise InstallError("无法确认代理内核运行状态，已停止操作") from None
    if running is not False:
        raise InstallError("代理内核正在运行或状态未知，请先在网络代理页停止")
    return proxy_core


@contextmanager
def _operation_guard(cancel=None):
    acquired, started = False, time.monotonic()
    try:
        while not acquired:
            _cancelled(cancel)
            if time.monotonic() - started > 5:
                raise InstallError("另一项内核安装操作正在进行，已停止操作")
            acquired = _INSTALL_LOCK.acquire(timeout=0.1)
        yield
    finally:
        if acquired:
            _INSTALL_LOCK.release()


@contextmanager
def _commit_guard(cancel=None):
    """Share start/stop's existing lock only at the final mutation boundary."""
    proxy_core = _ensure_idle()
    lock = getattr(proxy_core, "_lock", None)
    if lock is None:
        raise InstallError("无法锁定代理内核状态，已停止操作")
    acquired = False
    try:
        started = time.monotonic()
        while not acquired:
            _cancelled(cancel, started)
            if time.monotonic() - started > 5:
                raise InstallError("代理内核状态繁忙，已停止操作")
            acquired = lock.acquire(timeout=0.1)
        _ensure_idle(proxy_core)
        _cancelled(cancel)
        yield
    finally:
        if acquired:
            lock.release()


def _snapshot(zip_path, cancel=None):
    """Read bounded immutable bytes and rehash after the public verifier."""
    source = _safe_path(verify_asset(zip_path, _CORE_SPEC, cancel=cancel))
    before = source.lstat()
    started = time.monotonic()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(source, flags), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (_identity(opened) != _identity(before) or _is_link(opened)
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
            raise InstallError("内核包在读取期间发生变化，已停止操作")
        output = bytearray()
        digest = hashlib.sha256()
        while True:
            _cancelled(cancel, started)
            chunk = handle.read(min(_CHUNK_BYTES, _CORE_SPEC.size - len(output) + 1))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > _CORE_SPEC.size:
                raise InstallError("内核包大小异常，已停止操作")
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    _safe_path(source)
    if (_identity(before) != _identity(after) or _identity(before) != _identity(source.lstat())
            or len(output) != _CORE_SPEC.size
            or not hmac.compare_digest(digest.hexdigest(), _CORE_SPEC.sha256)):
        raise InstallError("内核包完整性校验失败，原有内核保持不变")
    return bytes(output)


def _pick_member(archive: zipfile.ZipFile) -> zipfile.ZipInfo:
    entries = archive.infolist()
    if not entries or len(entries) > _MAX_MEMBERS:
        raise InstallError("内核包条目数量异常，已停止操作")
    seen, files, candidates, total = set(), set(), [], 0
    for entry in entries:
        # ZipInfo normalizes native separators and truncates at NUL. Inspect
        # its original spelling as well, rather than accepting that alias.
        name = entry.orig_filename
        path = name[:-1] if name.endswith("/") else name
        parts = path.split("/")
        if (name != entry.filename or not path or len(name) > 512
                or any(ord(c) < 32 or ord(c) > 126 for c in name)
                or any(c in name for c in '\\:<>"|?*')
                or any(not part or len(part) > 255 or part in (".", "..")
                       or part.rstrip(" .") != part
                       or part.split(".", 1)[0].casefold() in _RESERVED for part in parts)):
            raise InstallError("内核包包含不安全路径，已停止操作")
        normalized = path.casefold()
        mode = entry.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if (normalized in seen or entry.flag_bits & 1
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                or (kind == stat.S_IFDIR) != entry.is_dir() and kind != 0
                or entry.file_size < 0 or entry.compress_size < 0
                or entry.file_size > _EXE_MAX_BYTES
                or entry.file_size > max(1, entry.compress_size) * _MAX_RATIO):
            raise InstallError("内核包条目不安全或资源超限，已停止操作")
        seen.add(normalized)
        total += entry.file_size
        if total > _MAX_UNPACKED:
            raise InstallError("内核包解压总量超限，已停止操作")
        if not entry.is_dir():
            files.add(normalized)
            if parts[-1].casefold().endswith(".exe"):
                if parts[-1].casefold() not in _EXE_NAMES:
                    raise InstallError("内核包包含非预期可执行文件，已停止操作")
                candidates.append(entry)
    if any("/".join(name.split("/")[:level]) in files
           for name in seen for level in range(1, len(name.split("/")))):
        raise InstallError("内核包路径存在冲突，已停止操作")
    if len(candidates) != 1 or not EXE_MIN_BYTES <= candidates[0].file_size <= _EXE_MAX_BYTES:
        raise InstallError("内核包缺少唯一受信任内核，已停止操作")
    return candidates[0]


def _read_exe(archive, member, *, outgoing=None, cancel=None):
    digest, done, started = hashlib.sha256(), 0, time.monotonic()
    with archive.open(member) as incoming:
        while True:
            _cancelled(cancel, started)
            chunk = incoming.read(min(_CHUNK_BYTES, member.file_size - done + 1))
            if not chunk:
                break
            done += len(chunk)
            if done > member.file_size or done > _EXE_MAX_BYTES:
                raise InstallError("内核包解压大小异常，已停止操作")
            digest.update(chunk)
            if outgoing is not None:
                outgoing.write(chunk)
    if done != member.file_size:
        raise InstallError("内核包解压不完整，已停止操作")
    return AssetSpec("mihomo-executable", CORE_VERSION, CORE_URL, done, digest.hexdigest())


def require_verified_core(path: Path | None = None) -> Path:
    """执行边界：只接受受控位置，逐次从固定可信 ZIP 派生并复验 exe。"""
    try:
        target = _safe_path(_bin_dir() / "mihomo.exe")
        if path is not None and _safe_path(path) != target:
            raise InstallError("内核执行目标不在受控目录，已停止操作")
        with zipfile.ZipFile(io.BytesIO(_snapshot(part_path()))) as archive:
            spec = _read_exe(archive, _pick_member(archive))
        return verify_asset(target, spec)
    except Exception:
        raise InstallError("代理内核未通过完整性校验，请在全局设置重新安装固定版本") from None


def installed() -> Path | None:
    """缺少可信 ZIP、exe 被改动、链接或校验失败均不能判定已安装。"""
    try:
        return require_verified_core()
    except Exception:
        return None


def cache_ready() -> bool:
    """仅完整可信包可复用；非空的部分下载不能显示为可续传。"""
    try:
        return _zip_ready(part_path())
    except Exception:
        return False


def _extract(zip_path: Path, target: Path, *, cancel=None) -> None:
    temporary = None
    try:
        _cancelled(cancel)
        _ensure_idle()
        target = _safe_path(target)
        if target != _bin_dir() / "mihomo.exe":
            raise InstallError("内核安装目标不在受控目录，已停止操作")
        snapshot = _snapshot(zip_path, cancel)
        with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
            member = _pick_member(archive)
            _bin_dir(create=True)
            _safe_path(target)
            with tempfile.NamedTemporaryFile(prefix=".fmjj-mihomo-", suffix=".stage",
                                             dir=target.parent, delete=False) as outgoing:
                temporary = Path(outgoing.name)
                executable = _read_exe(archive, member, outgoing=outgoing, cancel=cancel)
                outgoing.flush()
                os.fsync(outgoing.fileno())
        verify_asset(temporary, executable, cancel=cancel)
        # Retain the independent pinned package, not a self-reported receipt.
        # Cache copy failures and cancellation still precede the exe commit.
        copy_verified_asset(zip_path, part_path(), _CORE_SPEC, cancel=cancel)
        with _commit_guard(cancel):
            _safe_path(target)
            copy_verified_asset(temporary, target, executable, cancel=cancel)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Only this call's random, owned staging file.


def _zip_ready(zip_path: Path) -> bool:
    try:
        verify_asset(zip_path, _CORE_SPEC)
        return True
    except Exception:
        return False


def _fetch(url: str, part: Path, progress=None, *, cancel=None) -> int:
    if url != CORE_URL or _safe_path(part) != part_path():
        raise InstallError("内核下载来源或缓存路径不受信任，已停止操作")
    download_asset(_CORE_SPEC, part, progress=progress, cancel=cancel)
    return _CORE_SPEC.size


def install_from_zip(zip_path: str | os.PathLike, progress=None, *, cancel=None) -> Path:
    """仅导入与固定官方资产清单完全相符的 ZIP。"""
    try:
        with _operation_guard(cancel):
            _cancelled(cancel)
            _ensure_idle()
            target = _safe_path(_bin_dir() / "mihomo.exe")
            _notify(progress, 0, _CORE_SPEC.size)
            _extract(Path(zip_path), target, cancel=cancel)
            return target  # No cancellable operation or callback after commit.
    except InstallError:
        raise
    except ComponentCancelled:
        raise InstallError("已取消内核安装，原有内核保持不变") from None
    except Exception:
        raise InstallError("内核包或文件安全校验失败，原有内核保持不变") from None


def download_core(progress=None, status=None, *, cancel=None) -> Path:
    """固定官方资产下载；缓存命中也验 SHA-256，失败不回退未知包。"""
    try:
        with _operation_guard(cancel):
            _cancelled(cancel)
            _ensure_idle()
            target = _safe_path(_bin_dir() / "mihomo.exe")
            rank_sources(status)
            _notify(status, "正在下载并校验固定官方内核包…")
            _fetch(CORE_URL, part_path(), progress=progress, cancel=cancel)
            _notify(status, "正在验证内核包并原子安装…")
            _extract(part_path(), target, cancel=cancel)
            return target
    except InstallError:
        raise
    except ComponentCancelled:
        raise InstallError("已取消内核安装，原有内核保持不变") from None
    except Exception:
        raise InstallError("官方内核下载或安全校验失败，原有内核保持不变") from None


def uninstall_core() -> tuple[bool, int, str]:
    """仅删除通过固定清单复核的受控 exe；未知状态和占用均拒绝。"""
    try:
        with _operation_guard(), _commit_guard():
            target = installed()
            if target is None:
                return False, 0, "未找到通过安全校验的内置代理内核"
            target = _safe_path(target)
            size = target.stat().st_size
            target.unlink()
            return True, size, "已卸载代理内核，可信 ZIP 缓存已保留"
    except InstallError as exc:
        return False, 0, str(exc)
    except PermissionError:
        return False, 0, "内核文件正在使用，未删除"
    except Exception:
        return False, 0, "无法安全删除内核文件，已停止操作"

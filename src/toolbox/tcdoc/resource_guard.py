"""腾讯文档完整物理数据根的协作磁盘预留。

总额包含全部代际、stage、数据库/WAL、日志、报表、图片及遗留 part/tmp。
预留是新增峰值而非净增长，故并发写入时保守计费；不自动删除历史资源。
锁只协调遵守本协议的 writer，不提供恶意目录替换或操作系统磁盘配额。
"""
from __future__ import annotations

import os
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MAX_RESOURCE_BYTES = 4 * 1024 * 1024 * 1024
MAX_RESOURCE_FILES = 200_000
SCAN_SECONDS = 10.0
LOCK_SECONDS = 10.0
_LOCK = threading.RLock()
_PREFIX = ".tcdoc-resource-reservation-"


class ResourceLimitError(ValueError):
    """资源限额或核账失败；调用方不可降级为无预算写入。"""


def _regular(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not
            (getattr(info, "st_file_attributes", 0) & 1024))


def _check_path(path, *, directory=False):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & 1024):
            raise ResourceLimitError("采集资源路径无效")
    if path.exists():
        info = path.lstat()
        if (directory and not stat.S_ISDIR(info.st_mode)) or (
                not directory and not _regular(info)):
            raise ResourceLimitError("采集资源路径无效")
    return path


def _open(path, exclusive=False):
    _check_path(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        observed = path.lstat()
        if not _regular(info) or (info.st_dev, info.st_ino) != (
                observed.st_dev, observed.st_ino):
            raise ResourceLimitError("采集资源锁无效")
        if info.st_size == 0:
            os.write(fd, b"0")
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _try_lock(stream):
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(stream):
    stream.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def _gate(root, check):
    deadline = time.monotonic() + LOCK_SECONDS
    while not _LOCK.acquire(timeout=0.05):
        check()
        if time.monotonic() >= deadline:
            raise ResourceLimitError("采集资源核账繁忙")
    stream = None
    locked = False
    try:
        stream = _open(root / ".tcdoc-resource.lock")
        while not _try_lock(stream):
            check()
            if time.monotonic() >= deadline:
                raise ResourceLimitError("采集资源核账繁忙")
            time.sleep(0.025)
        locked = True
        check()
        yield
    finally:
        if stream is not None:
            try:
                if locked:
                    _unlock(stream)
            finally:
                stream.close()
        _LOCK.release()


def _used(root, check):
    used = count = 0
    deadline = time.monotonic() + SCAN_SECONDS
    pending = [root]
    while pending:
        check()
        if time.monotonic() >= deadline:
            raise ResourceLimitError("采集资源核账超时")
        folder = _check_path(pending.pop(), directory=True)
        if not folder.exists():
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                if count > MAX_RESOURCE_FILES or time.monotonic() >= deadline:
                    raise ResourceLimitError("采集资源核账超出限制")
                check()
                # Windows DirEntry 的缓存元数据不含可靠的 nlink；按路径重取。
                info = os.lstat(entry.path)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                    raise ResourceLimitError("采集资源路径无效")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif _regular(info):
                    used += info.st_size
                else:
                    raise ResourceLimitError("采集资源文件无效")
    return used


def measure(root, *, check=None) -> int:
    """只读核算完整物理数据根；不得以当前已发布代目录代替物理根。"""
    check = check or (lambda: None)
    root = _check_path(root, directory=True)
    return _used(root, check)


def _root(root):
    if root is None:
        from . import config
        root = config.resource_root()
    root = _check_path(root, directory=True)
    root.mkdir(parents=True, exist_ok=True)
    return _check_path(root, directory=True)


def check_capacity(root=None, *, additional=0, check=None) -> int:
    """核对全根实际文件、活跃预留与新增峰值；返回当前实际字节数。

    此接口协调本应用 writer，不宣称阻止外部进程绕过协议直接写盘。
    """
    if type(additional) is not int or not 0 <= additional <= MAX_RESOURCE_BYTES:
        raise ResourceLimitError("采集资源预留超出限制")
    check = check or (lambda: None)
    check()
    root = _root(root)
    with _gate(root, check):
        used = _used(root, check)
        if used + _reserved(root, check) + additional > MAX_RESOURCE_BYTES:
            raise ResourceLimitError("腾讯文档数据总额已达到 4GiB，请手动管理历史资源")
    check()
    return used


def _reserved(root, check):
    total = count = 0
    with os.scandir(root) as entries:
        for entry in entries:
            count += 1
            if count > MAX_RESOURCE_FILES:
                raise ResourceLimitError("采集资源预留超出限制")
            check()
            if not (entry.name.startswith(_PREFIX) and entry.name.endswith(".lease")):
                continue
            path = Path(entry.path)
            stream = _open(path)
            try:
                if _try_lock(stream):
                    # 进程退出即释放 OS 锁；实际残留文件仍由 _used 计入。
                    _unlock(stream)
                    stream.close()
                    stream = None
                    path.unlink()
                    continue
                stream.seek(1)
                value = stream.read(64)
                if not (value.endswith(b"\n") and value[:-1].isdigit()
                        and len(value) <= 21):
                    raise ResourceLimitError("采集资源预留损坏")
                amount = int(value)
                if not 0 < amount <= MAX_RESOURCE_BYTES:
                    raise ResourceLimitError("采集资源预留损坏")
                total += amount
            finally:
                if stream is not None:
                    stream.close()
    return total


@contextmanager
def reserve(peak_bytes: int, *, root=None, check=None):
    """在创建临时文件前预留新增峰值；正常/异常结束都释放活跃预留。"""
    if type(peak_bytes) is not int or not 0 < peak_bytes <= MAX_RESOURCE_BYTES:
        raise ResourceLimitError("采集资源预留超出限制")
    check = check or (lambda: None)
    check()
    root = _root(root)
    lease = None
    lease_path = root / (_PREFIX + uuid.uuid4().hex + ".lease")
    try:
        with _gate(root, check):
            if _used(root, check) + _reserved(root, check) + peak_bytes > MAX_RESOURCE_BYTES:
                raise ResourceLimitError("腾讯文档数据总额已达到 4GiB，请手动管理历史资源")
            lease = _open(lease_path, exclusive=True)
            if not _try_lock(lease):
                raise ResourceLimitError("采集资源预留失败")
            lease.seek(1)
            lease.write(str(peak_bytes).encode("ascii") + b"\n")
            lease.flush()
            os.fsync(lease.fileno())
        check()
        yield
        check()
    finally:
        if lease is not None:
            # 清理不依赖仍可能失败的身份检查；不删除用户资源或历史 part。
            try:
                with _gate(root, lambda: None):
                    try:
                        _unlock(lease)
                    finally:
                        lease.close()
                        lease_path.unlink(missing_ok=True)
            finally:
                # 核账锁繁忙也必须释放本次 OS 租约；遗留元数据由下次
                # 在核账锁内确认失锁后回收，不带着活跃预留泄漏。
                if not lease.closed:
                    lease.close()


@contextmanager
def reserve_output(target, peak_bytes: int, *, check=None):
    """Reserve an output's added payload peak only inside the physical root.

    None is for a caller whose default output is inside that root. Explicit
    external exports keep their own sink limits and do not consume this quota.
    Resolving the configured root here never creates it; reserve creates its
    control files only after the output has been classified. This cooperative
    payload reservation does not account for future directory/lease entries or
    establish an OS disk quota. Callers must cap writes at the reserved peak.
    """
    if (type(peak_bytes) is not int or not 0 < peak_bytes <= MAX_RESOURCE_BYTES
            or check is not None and not callable(check)):
        raise ResourceLimitError("采集资源预留超出限制")
    check = check or (lambda: None)
    check()
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    root = Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]
    if ".." in root.parts or str(root).startswith(("\\\\", "//")):
        raise ResourceLimitError("采集资源路径无效")
    root = _check_path(root, directory=True)
    inside = target is None
    if target is not None:
        path = Path(target)
        if ".." in path.parts or str(path).startswith(("\\\\", "//")):
            raise ResourceLimitError("采集资源路径无效")
        path = _check_path(path)
        try:
            path.relative_to(root)
            inside = True
        except ValueError:
            pass
    check()
    if not inside:
        yield
        check()
        return
    primary = None

    def checkpoint():
        nonlocal primary
        try:
            check()
        except BaseException as exc:
            if primary is None:
                primary = exc
            raise

    try:
        with reserve(peak_bytes, root=root, check=checkpoint):
            try:
                yield
            except BaseException as exc:
                if primary is None:
                    primary = exc
                raise
    except BaseException:
        if primary is not None:
            # A failed lease cleanup must not replace the caller's identity or
            # cancellation exception. Failed writes remain failed, never success.
            raise primary from None
        raise

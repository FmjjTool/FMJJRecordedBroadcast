"""腾讯文档完整物理数据根的协作磁盘预留。

总额包含全部代际、stage、数据库/WAL、日志、报表、图片及遗留 part/tmp。
预留是新增峰值而非净增长，故并发写入时保守计费；不自动删除历史资源。
锁只协调遵守本协议的 writer，不提供恶意目录替换或操作系统磁盘配额。
"""
from __future__ import annotations

import os
import json
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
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


# Additive v2 foundation only. The v1 writers above keep their existing payload
# reservation contract until every same-root writer has been migrated together.
# P1-b must supply real deployment/version exclusion and owner-side create plans;
# a caller flag or a file marker is not proof that an old binary cannot write.
MAX_LEASE_V2_BYTES = 4096
_V2_KIND = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z", re.ASCII)
_V2_NONCE = re.compile(r"[0-9a-f]{32}\Z", re.ASCII)
_V2_RESERVED = frozenset(("CON", "PRN", "AUX", "NUL", "CLOCK$") + tuple(
    prefix + suffix for prefix in ("COM", "LPT")
    for suffix in ("1", "2", "3", "4", "5", "6", "7", "8", "9", "¹", "²", "³")))


def _v2_amount(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ResourceLimitError("采集资源计划无效")


@dataclass(frozen=True, slots=True)
class ResourcePlan:
    """Declared added peaks, not net growth; no admission token is implied.

    Owners must derive these amounts from their actual bounded creation set.
    Control bytes and all new filesystem entries are explicit, even when the
    payload is empty. Existing v1 reserve(int) does not gain this contract.
    """

    payload_bytes: int
    control_bytes: int
    new_files: int
    new_dirs: int
    kind: str
    schema: int = 2

    def __post_init__(self):
        for amount in (self.payload_bytes, self.control_bytes):
            _v2_amount(amount, MAX_RESOURCE_BYTES)
        for amount in (self.new_files, self.new_dirs):
            _v2_amount(amount, MAX_RESOURCE_FILES)
        if (self.payload_bytes + self.control_bytes > MAX_RESOURCE_BYTES or
                self.new_files + self.new_dirs > MAX_RESOURCE_FILES or
                type(self.schema) is not int or self.schema != 2 or
                type(self.kind) is not str or not _V2_KIND.fullmatch(self.kind)):
            raise ResourceLimitError("采集资源计划无效")


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """Read-only usage; an existing root itself counts as one directory."""

    file_bytes: int
    files: int
    dirs: int
    entries: int
    root_exists: bool

    def __post_init__(self):
        _v2_amount(self.file_bytes, MAX_RESOURCE_BYTES)
        for amount in (self.files, self.dirs, self.entries):
            _v2_amount(amount, MAX_RESOURCE_FILES)
        if (type(self.root_exists) is not bool or self.entries != self.files + self.dirs or
                (not self.root_exists and (self.file_bytes or self.entries)) or
                (self.root_exists and self.dirs < 1)):
            raise ResourceLimitError("采集资源核账无效")


@dataclass(frozen=True, slots=True)
class ResourceLeaseV2:
    """An immutable, validated amount record; it does not prove liveness."""

    nonce: str
    plan: ResourcePlan
    schema: int = 2

    def __post_init__(self):
        _v2_validate_plan(self.plan)
        _v2_validate_nonce(self.nonce)
        if type(self.schema) is not int or self.schema != 2:
            raise ResourceLimitError("采集资源预留损坏")


def _v2_validate_plan(plan):
    if type(plan) is not ResourcePlan:
        raise ResourceLimitError("采集资源计划无效")
    plan.__post_init__()


def _v2_validate_nonce(nonce):
    if type(nonce) is not str or not _V2_NONCE.fullmatch(nonce):
        raise ResourceLimitError("采集资源预留损坏")


class _V2Checkpoint:
    def __init__(self, callback):
        self.callback = callback
        self.error = None

    def __call__(self):
        if self.callback is not None:
            try:
                self.callback()
            except BaseException as exc:
                self.error = exc
                raise


def _v2_check(check):
    if check is not None and not callable(check):
        raise ResourceLimitError("采集资源检查无效")
    return _V2Checkpoint(check)


def resolve_root_readonly(root=None) -> Path:
    """Resolve a local root without creating it or reading account state.

    Only the final directory may be absent. Every existing ancestor must be an
    ordinary directory; reparse points, aliases through them, UNC/device paths,
    dot segments and reserved components are refused. This lexical/lstat check
    is not a substitute for the native canonical identity used by the v2 gate.
    """
    try:
        if root is None:
            from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
            root = Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]
        raw = os.fspath(root)
        if (type(raw) is not str or not raw or len(raw) > 32760 or "\0" in raw or
                raw.startswith(("\\\\", "//")) or
                any(part in (".", "..") for part in re.split(r"[\\/]", raw))):
            raise ResourceLimitError("采集资源路径无效")
        path = Path(raw)
        if not path.is_absolute() or len(path.parts) > 128:
            raise ResourceLimitError("采集资源路径无效")
        for component in path.parts[1:]:
            if (component.endswith((" ", ".")) or
                    any(char in component for char in '<>:"|?*') or
                    any(ord(char) < 32 for char in component) or
                    component.split(".", 1)[0].upper() in _V2_RESERVED):
                raise ResourceLimitError("采集资源路径无效")
        for current in (*reversed(path.parents), path):
            try:
                info = current.lstat()
            except FileNotFoundError:
                if current != path:
                    raise ResourceLimitError("采集资源父目录不存在") from None
                continue
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & 1024):
                raise ResourceLimitError("采集资源路径无效")
        return path
    except (OSError, TypeError, ValueError, ImportError, KeyError) as exc:
        if isinstance(exc, ResourceLimitError):
            raise
        raise ResourceLimitError("采集资源路径无效") from None


def _v2_stamp(info):
    # Windows Python 3.12 lstat/fstat disagree on ctime (birth/change time).
    # birthtime is consistent across both; mtime still detects content writes.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            getattr(info, "st_birthtime_ns", info.st_ctime_ns), info.st_nlink)


def measure_usage(root=None, *, check=None) -> ResourceUsage:
    """Bounded read-only scan, including the root and all control entries.

    This helper never creates/removes files or treats inactive leases as free.
    A consistent admission snapshot additionally requires the v2 native gate
    and complete cooperation from every writer; neither is implied by a scan.
    Individual lstat observations are not an atomic filesystem snapshot: an
    uncooperative writer may change a previously visited file afterwards. This
    helper cannot establish a hard quota or police an old/noncooperating binary.
    """
    check = _v2_check(check)
    check()
    root = resolve_root_readonly(root)
    deadline = time.monotonic() + SCAN_SECONDS
    try:
        initial = root.lstat()
    except FileNotFoundError:
        check()
        return ResourceUsage(0, 0, 0, 0, False)
    except OSError as exc:
        if check.error is exc:
            raise
        raise ResourceLimitError("采集资源核账失败") from None
    used = files = 0
    dirs = 1
    pending = [(root, initial)]
    try:
        while pending:
            check()
            if time.monotonic() >= deadline:
                raise ResourceLimitError("采集资源核账超时")
            folder, observed = pending.pop()
            before = folder.lstat()
            if (not stat.S_ISDIR(before.st_mode) or stat.S_ISLNK(before.st_mode) or
                    getattr(before, "st_file_attributes", 0) & 1024 or
                    _v2_stamp(before) != _v2_stamp(observed)):
                raise ResourceLimitError("采集资源核账期间发生变化")
            with os.scandir(folder) as entries:
                for entry in entries:
                    check()
                    if time.monotonic() >= deadline:
                        raise ResourceLimitError("采集资源核账超时")
                    info = os.lstat(entry.path)
                    if (stat.S_ISLNK(info.st_mode) or
                            getattr(info, "st_file_attributes", 0) & 1024):
                        raise ResourceLimitError("采集资源路径无效")
                    if stat.S_ISDIR(info.st_mode):
                        dirs += 1
                        pending.append((Path(entry.path), info))
                    elif _regular(info):
                        files += 1
                        used += info.st_size
                    else:
                        raise ResourceLimitError("采集资源文件无效")
                    if used > MAX_RESOURCE_BYTES or files + dirs > MAX_RESOURCE_FILES:
                        raise ResourceLimitError("采集资源核账超出限制")
            if _v2_stamp(folder.lstat()) != _v2_stamp(before):
                raise ResourceLimitError("采集资源核账期间发生变化")
        check()
        return ResourceUsage(used, files, dirs, files + dirs, True)
    except OSError as exc:
        if check.error is exc:
            raise
        raise ResourceLimitError("采集资源核账失败") from None


def encode_lease_v2(plan: ResourcePlan, nonce: str) -> bytes:
    """Canonical ASCII v2 record, including reserved lock byte and newline."""
    _v2_validate_plan(plan)
    _v2_validate_nonce(nonce)
    record = {"schema": 2, "nonce": nonce, "payload_bytes": plan.payload_bytes,
              "control_bytes": plan.control_bytes, "new_files": plan.new_files,
              "new_dirs": plan.new_dirs, "kind": plan.kind}
    data = b"0" + json.dumps(record, ensure_ascii=True, sort_keys=True,
                            separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"
    if len(data) > MAX_LEASE_V2_BYTES:
        raise ResourceLimitError("采集资源预留损坏")
    return data


def _v2_unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ResourceLimitError("采集资源预留损坏")
        result[key] = value
    return result


def parse_lease_v2(data: bytes, *, expected_nonce=None) -> ResourceLeaseV2:
    """Reject unknown/v1, duplicate, noncanonical, damaged or overlong records."""
    if (type(data) is not bytes or not 3 <= len(data) <= MAX_LEASE_V2_BYTES or
            not data.startswith(b"0{") or not data.endswith(b"\n")):
        raise ResourceLimitError("采集资源预留损坏")
    if expected_nonce is not None:
        _v2_validate_nonce(expected_nonce)
    try:
        record = json.loads(data[1:-1].decode("ascii"), object_pairs_hook=_v2_unique_object)
        fields = {"schema", "nonce", "payload_bytes", "control_bytes",
                  "new_files", "new_dirs", "kind"}
        if type(record) is not dict or set(record) != fields:
            raise ResourceLimitError("采集资源预留损坏")
        plan = ResourcePlan(**{key: value for key, value in record.items() if key != "nonce"})
        lease = ResourceLeaseV2(record["nonce"], plan, record["schema"])
        if ((expected_nonce is not None and lease.nonce != expected_nonce) or
                encode_lease_v2(plan, lease.nonce) != data):
            raise ResourceLimitError("采集资源预留损坏")
        return lease
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise ResourceLimitError("采集资源预留损坏") from None


def read_lease_v2(root, name: str, *, check=None) -> ResourceLeaseV2:
    """Read an existing record only; never recreate or reclaim a lost lease.

    Byte zero is reserved for a future live lease lock and intentionally not
    read: an active Windows writer may hold it. All declared amounts are
    in the bounded canonical record beginning at byte one.
    """
    check = _v2_check(check)
    check()
    if (type(name) is not str or not name.startswith(_PREFIX) or
            not name.endswith(".lease")):
        raise ResourceLimitError("采集资源预留损坏")
    nonce = name[len(_PREFIX):-len(".lease")]
    _v2_validate_nonce(nonce)
    path = resolve_root_readonly(root) / name
    fd = None
    primary = None
    try:
        before = path.lstat()
        if not _regular(before) or not 3 <= before.st_size <= MAX_LEASE_V2_BYTES:
            raise ResourceLimitError("采集资源预留损坏")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(fd)
        if not _regular(opened) or _v2_stamp(opened) != _v2_stamp(before):
            raise ResourceLimitError("采集资源预留发生变化")
        os.lseek(fd, 1, os.SEEK_SET)
        chunks = []
        size = 1
        while True:
            check()
            chunk = os.read(fd, min(1024, MAX_LEASE_V2_BYTES + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_LEASE_V2_BYTES:
                raise ResourceLimitError("采集资源预留损坏")
            chunks.append(chunk)
        if (_v2_stamp(os.fstat(fd)) != _v2_stamp(opened) or
                _v2_stamp(path.lstat()) != _v2_stamp(opened)):
            raise ResourceLimitError("采集资源预留发生变化")
        check()
        return parse_lease_v2(b"0" + b"".join(chunks), expected_nonce=nonce)
    except OSError as exc:
        primary = exc
        if check.error is exc:
            raise
        raise ResourceLimitError("采集资源预留读取失败") from None
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                if primary is None:
                    raise ResourceLimitError("采集资源预留关闭失败") from None


@contextmanager
def reserve_plan(plan: ResourcePlan, *, root=None, check=None):
    """Fail closed until all-writer v2 deployment and owner wiring are proven.

    This P1-a additive foundation deliberately has no enable flag, marker-file
    bypass, v1 fallback, disk mutation or functioning admission token. P1-b and
    the remaining owners must be completed before a write can be admitted.
    """
    check = _v2_check(check)
    check()
    _v2_validate_plan(plan)
    raise ResourceLimitError("资源条目预留尚未启用：需要统一版本写入方部署与接线验证")
    yield  # pragma: no cover - preserve contextmanager shape without admission

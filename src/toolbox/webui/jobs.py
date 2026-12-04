"""WebUI 后台任务（Qt-free）：线程执行、进度、日志与结果文件下载。"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from contextlib import contextmanager, nullcontext
from pathlib import Path

from toolbox.recording_download import DownloadError, RecordingDownload, RecordingReceipt
from toolbox.webui.errors import ApiError
from toolbox.webui.privacy import PrivacyError, clean_text, public_payload

_log = logging.getLogger(__name__)
_MAX_ACTIVE_JOBS = 4
_MAX_RETAINED_JOBS = 128
_MAX_JOB_FILES = 128
_MAX_LOG_LINE = 2000
_MAX_JOB_RESULT_BYTES = 1024 * 1024
_MAX_JOB_RESULT_NODES = 20000
_MAX_JOB_RESULT_DEPTH = 32
_MAX_JOB_SECONDS = 3600.0
_MAX_JOB_DISK_BYTES = 512 * 1024 * 1024
_MAX_RETAINED_DISK_BYTES = 2 * 1024 * 1024 * 1024
_MAX_WORKSPACE_ENTRIES = 4096
_MAX_STORAGE_ENTRIES = 16384
_MAX_DOWNLOAD_LEASES = 4
_MAX_JOB_DOWNLOAD_LEASES = 2
_MAX_DOWNLOAD_SECONDS = 60.0


class JobLimitError(RuntimeError):
    """Observed resource limit; does not claim a Python thread was killed."""


def _artifact_location(path, workspace):
    """Validate spelling before Windows can resolve aliases or named streams."""
    raw = Path(path)
    parts = raw.parts[1:] if raw.anchor else raw.parts
    devices = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    for part in parts:
        stem = part.partition(".")[0].rstrip(" ").upper()
        if (part in (".", "..") or part.endswith((".", " ")) or
                any(char in '<>:"|?*' or ord(char) < 32 or ord(char) == 127
                    for char in part) or stem in devices or
                (stem[:3] in ("COM", "LPT") and stem[3:] in "123456789¹²³"
                 and len(stem) == 4)):
            raise ValueError("任务产物路径无效")
    base = Path(os.path.abspath(workspace))
    target = Path(os.path.abspath(raw))
    try:
        relative = target.relative_to(base)
    except ValueError:
        raise ValueError("任务产物必须位于任务目录内") from None
    if not relative.parts:
        raise ValueError("任务产物不是普通文件")
    return base, target, relative


class _RecordingHandle:
    """Append-only native recording handle; closure failures remain sticky."""
    def __init__(self, path, *, maximum, timeout):
        from toolbox.recording_stream_output import RecordingOutput

        self._output = RecordingOutput(
            path, max_file_bytes=maximum, max_total_bytes=maximum,
            max_segments=1, timeout=timeout)
        self._close_attempted = self._close_ok = False

    def open(self):
        self._output.open()

    def verify(self):
        if self._close_attempted:
            raise OSError("任务原生输出已关闭或收尾状态不明")
        self._output.check()

    def write(self, data):
        self.verify()
        return self._output.write(data)

    def tell(self):
        self.verify()
        return self._output.size

    def seek(self, *_args):
        raise OSError("任务原生输出只允许顺序写入")

    def flush(self):
        self.verify()
        self._output.flush()

    def snapshot(self):
        self.verify()
        return self._output.snapshot()

    def close(self):
        if not self._close_attempted:
            self._close_attempted = True
            self._close_ok = self._output.close() is True
        if not self._close_ok:
            raise OSError("任务原生输出未能完整收尾")
        return True


class _QuotaFile:
    """Exclusive output sink; reserve growth before each write under one lock."""
    def __init__(self, job, path, *, native_recording=False):
        if type(native_recording) is not bool:
            raise ValueError("任务产物接口无效")
        self._job = job
        self._native_recording = native_recording
        self._closed = True
        self._handle = None
        self._digest = hashlib.sha256() if native_recording else None
        self._written_size = 0
        with job._disk_lock:
            job.checkpoint()
            try:
                base, target, relative = _artifact_location(path, job.workspace)
                parent = base
                for part in (None, *relative.parts[:-1]):
                    if part is not None:
                        parent /= part
                    info = parent.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or
                            getattr(info, "st_file_attributes", 0) & 0x400):
                        raise ValueError
                # Reserve the entry, then use an unbuffered handle: closing must
                # never flush previously uncounted bytes after task completion.
                _disk_usage(base, _MAX_JOB_DISK_BYTES, _MAX_WORKSPACE_ENTRIES - 1)
                job._checkpoint_state()
                _disk_usage(job._storage_root or base, _MAX_RETAINED_DISK_BYTES,
                            _MAX_STORAGE_ENTRIES - 1)
                job._checkpoint_state()
                self._path = target
                if native_recording:
                    remaining = min(1800.0, job._deadline - time.monotonic())
                    self._handle = _RecordingHandle(
                        target, maximum=_MAX_JOB_DISK_BYTES, timeout=remaining)
                    self._handle.open()
                else:
                    self._handle = target.open("xb", buffering=0)
                job._checkpoint_state()
                self._verify_identity()
                job._checkpoint_state()
            except BaseException as exc:
                cleanup_failed = False
                if self._handle is not None:
                    try:
                        self._handle.close()
                    except BaseException:
                        if native_recording:
                            cleanup_failed = True
                            job._outputs.add(self)
                            job._limit("output_close")
                if not isinstance(exc, (OSError, ValueError, TypeError, JobLimitError, JobCancelled)):
                    raise
                if cleanup_failed:
                    self._fail()
                if isinstance(exc, JobCancelled):
                    raise
                self._fail()
            self._closed = False
            job._outputs.add(self)

    def _fail(self):
        self._job._limit("output")
        raise JobLimitError(self._job.error) from None

    def _ensure_open(self):
        if self._job._finished.is_set():
            raise JobLimitError("任务已结束，不能再写入产物")
        if self._closed:
            self._fail()

    def _verify_identity(self):
        path = _artifact_path(self._path, self._job.workspace)
        if self._native_recording:
            self._handle.verify()
            info = os.lstat(path)
            if info.st_size != self._handle.tell():
                raise ValueError
            return
        opened = os.fstat(self._handle.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                not os.path.samestat(opened, os.lstat(path))):
            raise ValueError

    def write(self, data):
        job = self._job
        with job._disk_lock:
            self._ensure_open()
            job.checkpoint()
            try:
                if type(data) not in (bytes, bytearray, memoryview):
                    raise TypeError
                view = memoryview(data).cast("B")
                self._verify_identity()
                job._checkpoint_state()
                info = (os.lstat(self._path) if self._native_recording
                        else os.fstat(self._handle.fileno()))
                growth = max(0, self._handle.tell() + view.nbytes - info.st_size)
                used = _disk_usage(job.workspace, _MAX_JOB_DISK_BYTES, _MAX_WORKSPACE_ENTRIES)
                job._checkpoint_state()
                total = _disk_usage(job._storage_root or job.workspace,
                                    _MAX_RETAINED_DISK_BYTES, _MAX_STORAGE_ENTRIES)
                job._checkpoint_state()
                if growth > min(_MAX_JOB_DISK_BYTES - used, _MAX_RETAINED_DISK_BYTES - total):
                    raise JobLimitError
                written = 0
                while written < view.nbytes:
                    job.checkpoint()
                    part = view[written:written + 1024 * 1024]
                    if self._native_recording:
                        # The digest must cover the exact immutable bytes
                        # submitted, even if the producer mutates its buffer.
                        part = bytes(part)
                    count = self._handle.write(part)
                    if type(count) is not int or not 0 < count <= len(part):
                        raise OSError
                    if self._native_recording:
                        self._digest.update(part[:count])
                        self._written_size += count
                    written += count
                    job._checkpoint_state()
                self._handle.flush()
                job.checkpoint()
                return written
            except (OSError, ValueError, TypeError, JobLimitError):
                self._fail()

    def _position(self, method, *args):
        with self._job._disk_lock:
            self._ensure_open()
            self._job._checkpoint_state()
            try:
                result = getattr(self._handle, method)(*args)
                self._job._checkpoint_state()
                return result
            except (OSError, ValueError, TypeError):
                self._fail()

    def seek(self, *args):
        return self._position("seek", *args)

    def tell(self):
        return self._position("tell")

    def flush(self):
        return self._position("flush")

    def close(self):
        with self._job._disk_lock:
            if self._closed:
                if self._native_recording and self in self._job._outputs:
                    self._fail()
                return
            self._closed = True
            close_ok, receipt, failure = False, None, None
            job = self._job

            def can_issue_receipt():
                # Called under the state lock. Cleanup of a failed/terminal
                # job must release resources without minting a new receipt.
                if (not job._finished.is_set() and not job._limit_reason
                        and time.monotonic() >= job._deadline):
                    job._limit("deadline")
                return not (job._finished.is_set() or job._limit_reason
                            or job.cancel_requested or job._publication_rejected
                            or job.status in ("done", "error", "cancelled", "stopping"))

            with job._state_lock:
                seal_receipt = self._native_recording and can_issue_receipt()
            try:
                if seal_receipt:
                    self._handle.flush()
                    identity, size = self._handle.snapshot()
                    if size != self._written_size:
                        raise DownloadError()
                    receipt = RecordingReceipt(identity, size, self._digest.digest())
            except BaseException as exc:
                failure = exc
            finally:
                # Snapshot/flush failure must still attempt the real close.
                try:
                    closed = self._handle.close()
                    close_ok = closed is True if self._native_recording else True
                except BaseException as exc:
                    failure = failure or exc
                    close_ok = False
                if not self._native_recording or close_ok:
                    self._job._outputs.discard(self)
                else:
                    self._job._limit("output_close")
            if failure is not None or not close_ok:
                if failure is not None and not isinstance(failure, Exception):
                    self._job._limit("output_close")
                    raise failure
                self._fail()
            if receipt is not None:
                with job._state_lock:
                    # Cancellation/expiry during the real close also revokes
                    # receipt issuance, even if native resources closed cleanly.
                    if can_issue_receipt():
                        job._recording_receipts[self._path] = receipt

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _disk_usage(root: Path, byte_limit: int, entry_limit: int) -> int:
    """Count all workspace files, including unregistered and partial outputs.

    This is admission/publication validation and cooperative monitoring, not an
    OS filesystem quota: an uncooperative writer can exceed it between checks.
    """
    pending, total, entries = [root], 0, 0
    try:
        while pending:
            folder = pending.pop()
            info = folder.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & 0x400):
                raise JobLimitError("任务目录校验失败")
            with os.scandir(folder) as iterator:
                for entry in iterator:
                    entries += 1
                    if entries > entry_limit:
                        raise JobLimitError("任务目录条目超过上限")
                    # Windows DirEntry.stat() reports st_nlink=0 from cached
                    # enumeration data; lstat performs the real link-count query.
                    info = os.lstat(entry.path)
                    if (stat.S_ISLNK(info.st_mode) or
                            getattr(info, "st_file_attributes", 0) & 0x400):
                        raise JobLimitError("任务目录不允许链接")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        total += info.st_size
                        if total > byte_limit:
                            raise JobLimitError("任务目录字节配额超过上限")
                    else:
                        raise JobLimitError("任务目录包含非独立普通文件")
        return total
    except OSError:
        raise JobLimitError("任务目录校验失败") from None


def _artifact_path(path: str | Path, workspace: Path) -> Path:
    """Reject escaped, linked or non-regular task artifacts at each access."""
    base, target, relative = _artifact_location(path, workspace)
    current = base
    for index, part in enumerate((None, *relative.parts)):
        if part is not None:
            current = current / part
        info = current.lstat()
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) &
                getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("任务产物不允许链接")
        if index == len(relative.parts):
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("任务产物不是独立普通文件")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("任务目录无效")
    return target


class JobCancelled(Exception):
    """任务主动取消：由任务函数在检查取消标记后抛出。"""


class JobResultError(ValueError):
    """任务结果不满足有界 JSON 契约；不携带原始结果。"""


class JobPublicationError(RuntimeError):
    """An opt-in publication check failed; never includes checker details."""


_PUBLICATION_ERROR = "任务身份或安全校验失败；结果已停止发布，操作可能已执行，请先核对状态"


def _copy_result(value: dict | None) -> dict | None:
    """Bound work before serialization and detach all mutable result data."""
    if value is None:
        return None
    if type(value) is not dict:
        raise JobResultError("任务结果格式或资源限制校验失败")
    nodes = 0
    raw_bytes = 0
    active: set[int] = set()

    def reject() -> None:
        raise JobResultError("任务结果格式或资源限制校验失败")

    def charge(size: int) -> None:
        nonlocal raw_bytes
        raw_bytes += size
        if raw_bytes > _MAX_JOB_RESULT_BYTES:
            reject()

    def visit(item, depth: int):
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_JOB_RESULT_NODES or depth > _MAX_JOB_RESULT_DEPTH:
            reject()
        kind = type(item)
        if kind is str:
            # UTF-8 uses at least one byte per code point. Check before encoding.
            if len(item) > _MAX_JOB_RESULT_BYTES - raw_bytes:
                reject()
            charge(len(item.encode("utf-8")))
            return item
        if item is None or kind is bool:
            charge(4 if item is None or item is True else 5)
            return item
        if kind is int:
            if item.bit_length() > 4096:
                reject()
            charge(len(str(item)))
            return item
        if kind is float:
            if not math.isfinite(item):
                reject()
            charge(len(str(item)))
            return item
        if kind is not dict and kind is not list:
            reject()
        identity = id(item)
        if identity in active:
            reject()
        minimum_nodes = len(item) * (2 if kind is dict else 1)
        if minimum_nodes > _MAX_JOB_RESULT_NODES - nodes:
            reject()
        charge(2)
        active.add(identity)
        try:
            if kind is list:
                return [visit(child, depth + 1) for child in item]
            copied = {}
            for key, child in item.items():
                if type(key) is not str:
                    reject()
                copied[visit(key, depth + 1)] = visit(child, depth + 1)
            return copied
        finally:
            active.remove(identity)

    try:
        # Serialize the bounded private copy, never a producer's mutable object.
        copied = visit(value, 1)
        encoded = json.dumps(copied, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-8")) > _MAX_JOB_RESULT_BYTES:
            reject()
        return public_payload(copied)
    except (ValueError, TypeError, OverflowError, RuntimeError):
        raise JobResultError("任务结果格式或资源限制校验失败") from None


@dataclass(frozen=True)
class _RecordingArtifact:
    path: Path
    receipt: RecordingReceipt


@dataclass
class Job:
    id: str
    kind: str
    workspace: Path
    status: str = "queued"
    message: str = "排队中"
    progress: float | None = None
    result: dict | None = None
    error: str = ""
    logs: list[str] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    cancel_requested: bool = False
    _result_rejected: bool = field(default=False, init=False, repr=False)
    _deadline: float = field(default_factory=lambda: time.monotonic() + _MAX_JOB_SECONDS,
                             init=False, repr=False)
    _limit_reason: str = field(default="", init=False, repr=False)
    _finished: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _state_lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _disk_lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _storage_root: Path | None = field(default=None, init=False, repr=False)
    _outputs: set = field(default_factory=set, init=False, repr=False)
    _recording_receipts: dict = field(default_factory=dict, init=False, repr=False)
    _recording_artifacts: list = field(default_factory=list, init=False, repr=False)
    _download_leases: set = field(default_factory=set, init=False, repr=False)
    _recording_download_required: bool = field(default=False, init=False, repr=False)
    _native_export_receipts_allowed: bool = field(default=False, init=False, repr=False)
    _publication_guard: object = field(default=None, init=False, repr=False)
    _publication_effect_factory: object = field(default=None, init=False, repr=False)
    _publication_bound: bool = field(default=False, init=False, repr=False)
    _publication_rejected: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        # Mutable public DTO fields must not downgrade a native output receipt.
        self._native_export_receipts_allowed = self.kind in ("music_entity_basic_export", "douyin_emoji_download", "bili_room_download", "configuration_public_export")
        self._recording_download_required = self.kind == "record_repair" or self._native_export_receipts_allowed

    @property
    def active(self):
        with self._state_lock:
            return not self._finished.is_set()

    def bind_publication_guard(self, check, *, effect=None) -> None:
        """Bind one trusted publication check that returns None or raises.

        The caller owns its policy and original scope. Jobs without a binding
        retain their existing behavior and never read account state here.
        """
        with self._state_lock:
            if self._finished.is_set():
                raise JobPublicationError(_PUBLICATION_ERROR) from None
            if (self._publication_bound or not callable(check)
                    or effect is not None and not callable(effect)):
                self._publication_bound = True
                self._reject_publication()
                raise JobPublicationError(_PUBLICATION_ERROR) from None
            self._publication_bound = True
            self._publication_guard = check
            self._publication_effect_factory = effect
            with self._publication_effect():
                self._check_publication()

    @contextmanager
    def _publication_effect(self):
        """Optional trusted lease; entry/exit failures never publish a receipt."""
        factory = self._publication_effect_factory
        if factory is None:
            yield
            return
        try:
            lease = factory()
            lease.__enter__()
        except Exception:
            self._reject_publication()
            raise JobPublicationError(_PUBLICATION_ERROR) from None
        try:
            yield
        except BaseException:
            details = sys.exc_info()
            try:
                lease.__exit__(*details)
            except Exception:
                self._reject_publication()
                raise JobPublicationError(_PUBLICATION_ERROR) from None
            raise
        else:
            try:
                lease.__exit__(None, None, None)
            except Exception:
                self._reject_publication()
                raise JobPublicationError(_PUBLICATION_ERROR) from None

    def _reject_publication(self) -> None:
        self._publication_rejected = True
        self.cancel_requested = True
        # Cleanup must not re-enter result validation or a deadline-sensitive log.
        object.__setattr__(self, "result", None)
        self.files = []
        if not self._limit_reason:
            self.error = _PUBLICATION_ERROR
        self.message = "资源限制校验失败" if self._limit_reason else "失败"
        self.status = "error"

    def _check_publication(self) -> None:
        if not self._publication_bound:
            return
        with self._state_lock:
            if self._publication_rejected:
                raise JobPublicationError(_PUBLICATION_ERROR) from None
            try:
                if self._publication_guard is None or self._publication_guard() is not None:
                    raise ValueError
            except Exception:
                self._reject_publication()
                raise JobPublicationError(_PUBLICATION_ERROR) from None

    def open_output(self, path):
        return _QuotaFile(self, path)

    @contextmanager
    def native_output_scope(self, *, max_bytes, max_entries):
        """Lease quota-scan exclusion to one bounded trusted native producer.

        Admission reserves its entire worst-case growth before yielding. The
        caller must enforce those fixed byte/entry bounds before every native
        side effect. Cooperating quota writers share this lock; this is not an
        OS disk quota and cannot constrain uncooperative external writers.
        Native cancellation/deadline checks remain the producer's obligation.
        """
        if (type(max_bytes) is not int or not 0 < max_bytes <= _MAX_JOB_DISK_BYTES
                or type(max_entries) is not int or not 0 < max_entries <= _MAX_WORKSPACE_ENTRIES):
            raise ValueError("原生产物预算无效")
        self._checkpoint_state()
        with self._disk_lock:
            self._checkpoint_state()
            try:
                _disk_usage(self.workspace, _MAX_JOB_DISK_BYTES - max_bytes,
                            _MAX_WORKSPACE_ENTRIES - max_entries)
                self._checkpoint_state()
                _disk_usage(self._storage_root or self.workspace,
                            _MAX_RETAINED_DISK_BYTES - max_bytes,
                            _MAX_STORAGE_ENTRIES - max_entries)
                self._checkpoint_state()
            except JobLimitError:
                self._limit("disk")
                raise JobLimitError(self.error) from None
            yield
            self.checkpoint()

    def open_recording_output(self, path):
        """Native FILE_CREATE output with the same write-before Job quotas."""
        return _QuotaFile(self, path, native_recording=True)

    def _limit(self, reason):
        with self._state_lock:
            if not self._limit_reason:
                self._limit_reason = reason
            self.cancel_requested = True
            self.result = None
            self.files = []
            if not self._finished.is_set():
                self.status = "stopping"
                self.message = "已请求停止；后台操作仍可能继续，请先核对状态"
            else:
                self.status = "error"
                self.message = "资源限制校验失败"
            self.error = "任务资源限制校验失败；操作可能已执行，请先核对状态"

    def _check_time_limit(self):
        # Filesystem calls can outlive the deadline. Recheck on their return
        # without starting another scan; this does not interrupt native I/O.
        with self._state_lock:
            if self._limit_reason:
                raise JobLimitError(self.error)
            if not self._finished.is_set() and time.monotonic() >= self._deadline:
                self._limit("deadline")
                raise JobLimitError(self.error)

    def _checkpoint_state(self):
        with self._state_lock:
            if self._finished.is_set():
                raise JobLimitError("任务已结束，不能再写入产物")
            self._check_time_limit()
            if self.cancel_requested:
                raise JobCancelled()

    def check_limits(self):
        self._check_time_limit()
        try:
            with self._disk_lock:
                self._check_time_limit()
                _disk_usage(self.workspace, _MAX_JOB_DISK_BYTES, _MAX_WORKSPACE_ENTRIES)
                self._check_time_limit()
                if self._storage_root is not None:
                    _disk_usage(self._storage_root, _MAX_RETAINED_DISK_BYTES,
                                _MAX_STORAGE_ENTRIES)
                    self._check_time_limit()
        except JobLimitError:
            self._limit("disk")
            raise JobLimitError(self.error) from None

    def checkpoint(self):
        """Cooperative boundary for producers before each external side effect."""
        self._checkpoint_state()
        self.check_limits()
        self._checkpoint_state()

    def __setattr__(self, name, value) -> None:
        if name == "result":
            if value is None:
                object.__setattr__(self, name, None)
                return
            # The private copy and assignment share the same optional identity
            # lease. State observers also wait for a failing lease exit.
            lock = getattr(self, "_state_lock", None)
            with lock if lock is not None else nullcontext():
                with self._publication_effect():
                    self._check_publication()
                    try:
                        value = _copy_result(value)
                    except JobResultError:
                        # Wrappers must not turn a result rejection into success.
                        object.__setattr__(self, "_result_rejected", True)
                        raise
                    self._check_publication()
                    object.__setattr__(self, name, value)
            return
        object.__setattr__(self, name, value)

    def _check_result(self) -> None:
        self._check_publication()
        if self._result_rejected:
            raise JobResultError("任务结果格式或资源限制校验失败")
        self.result = self.result

    def log(self, text: str) -> None:
        if not self._finished.is_set() and time.monotonic() >= self._deadline:
            self._limit("deadline")
        if self._limit_reason:
            raise JobLimitError(self.error)
        try:
            line = clean_text(text).strip()[:_MAX_LOG_LINE]
        except PrivacyError:
            line = "[日志内容已拒绝]"
        if not line:
            return
        self.logs.append(line)
        if len(self.logs) > 300:
            self.logs = self.logs[-300:]
        self.message = line

    def update(self, message: str | None = None, progress: float | None = None) -> None:
        if message:
            self.log(message)
        if progress is not None:
            self.progress = max(0.0, min(1.0, float(progress)))

    def add_file(self, path: str | Path) -> None:
        with self._disk_lock:
            self.checkpoint()
            try:
                if (len(self.files) >= _MAX_JOB_FILES
                        or self._recording_download_required
                        and len(self._recording_artifacts) >= _MAX_JOB_FILES):
                    raise ValueError
                target = _artifact_path(path, self.workspace)
                receipt = self._recording_receipts.get(target)
                if self._recording_download_required and type(receipt) is not RecordingReceipt:
                    raise ValueError
            except (OSError, ValueError, TypeError):
                self._limit("artifact")
                raise ValueError("任务产物校验失败") from None
            self._checkpoint_state()
            if self._recording_download_required:
                self._recording_artifacts.append(_RecordingArtifact(target, receipt))
            self.files.append(target)

    def add_native_file(self, path: str | Path, receipt: RecordingReceipt) -> None:
        """Register the original native writer's sealed artifact capability."""
        with self._disk_lock:
            self.checkpoint()
            try:
                if not self._native_export_receipts_allowed or type(receipt) is not RecordingReceipt:
                    raise ValueError
                target = _artifact_path(path, self.workspace)
                if target in self._recording_receipts:
                    raise ValueError
            except (OSError, ValueError, TypeError):
                self._limit("artifact")
                raise ValueError("任务原生产物回执无效") from None
            self._recording_receipts[target] = receipt
            self.add_file(target)

    def public(self) -> dict:
        with self._state_lock:
            return self._public_locked()

    def _public_locked(self) -> dict:
        active = self.active
        payload = {
            "id": self.id, "kind": self.kind, "status": self.status,
            "message": self.message, "progress": self.progress,
            "result": None if active and self._publication_bound else _copy_result(self.result),
            "error": self.error,
            "logs": self.logs[-100:], "created": self.created,
        }
        if active and self._storage_root is not None and self.status in ("done", "error", "cancelled"):
            payload["status"] = "stopping" if self.cancel_requested else "running"
            payload["message"] = "正在停止；等待当前操作退出" if self.cancel_requested else "正在执行"
        if not active and self.status == "done" and self.files:
            payload["download"] = f"/api/jobs/{self.id}/download"
            payload["files"] = [path.name for path in self.files]
        return public_payload(payload)


class DownloadTicket:
    """One-shot lazy admission; creating a response opens no native input."""
    __slots__ = ("_manager", "_job", "_artifact", "_filename", "_kind",
                 "_size", "_lock", "_used")

    def __init__(self, manager, job, artifact):
        self._manager, self._job, self._artifact = manager, job, artifact
        self._filename, self._kind = artifact.path.name, "record_repair"
        self._size = artifact.receipt.size
        self._lock, self._used = threading.Lock(), False

    @property
    def filename(self):
        return self._filename

    @property
    def kind(self):
        return self._kind

    @property
    def size(self):
        return self._size

    def open(self):
        with self._lock:
            if self._used:
                raise DownloadError()
            self._used = True
        return self._manager._open_download(self)


class _DownloadLease:
    """Manager-owned accounting survives every uncertain native close."""
    def __init__(self, manager, job, artifact, *, deadline):
        self._manager, self._job = manager, job
        self._revoked = threading.Event()
        self._reader = RecordingDownload(
            artifact.path, artifact.receipt,
            deadline=deadline,
            check=self._check_current)

    @property
    def size(self):
        return self._reader.size

    @property
    def deadline(self):
        return self._reader.deadline

    def _check_current(self):
        manager, job = self._manager, self._job
        if self._revoked.is_set():
            raise DownloadError()
        with manager._lock:
            if (manager._closed or manager._jobs.get(job.id) is not job
                    or self not in manager._download_leases
                    or self not in job._download_leases):
                raise DownloadError()
            with job._state_lock:
                if (not job._finished.is_set() or job.status != "done"
                        or job.cancel_requested or job._limit_reason
                        or job._publication_rejected):
                    raise DownloadError()

    def _open(self):
        self._reader.open()
        self._reader.check()
        return self

    def read(self, count):
        return self._reader.read(count)

    def check(self):
        self._reader.check()

    def verify_end(self):
        self._reader.verify_end()

    def close(self):
        # Never enter manager -> reader: close/read take reader -> manager.
        # Revocation only sets an Event, including during native synchronous IO.
        if self._reader.close() is not True:
            return False
        self._manager._release_download(self)
        return True


def _job_retained(job):
    return bool(job._download_leases or job._outputs)


class JobManager:
    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._root = Path(tempfile.mkdtemp(prefix="fmjj_webui_"))
        self._closed = False
        self._disk_lock = threading.RLock()
        self._download_leases: set[_DownloadLease] = set()

    @contextmanager
    def _disk_admission(self):
        """Never wait for a native producer while holding the manager lock.

        Only submission and recording-download admission use this gate. Their
        existing scans remain reentrant; all other disk waits retain their
        existing behavior. Refusal precedes any job, directory or lease change.
        """
        if self._closed:
            raise ApiError("任务服务已关闭", status=503)
        if not self._disk_lock.acquire(blocking=False):
            raise ApiError("任务存储正忙，请稍后重试", status=429)
        try:
            yield
        finally:
            self._disk_lock.release()

    def submit(self, kind: str, fn) -> Job:
        now = time.time()
        with self._lock, self._disk_admission():
            if self._closed:
                raise ApiError("任务服务已关闭", status=503)
            self._prune_locked(now)
            try:
                with self._disk_lock:
                    _disk_usage(self._root, _MAX_RETAINED_DISK_BYTES,
                                _MAX_STORAGE_ENTRIES)
            except JobLimitError:
                raise ApiError("任务存储容量不足，请清理已完成任务或重启服务", status=507) from None
            if sum(job.active for job in self._jobs.values()) >= _MAX_ACTIVE_JOBS:
                raise ApiError("运行中任务过多，请稍后重试", status=429)
            while len(self._jobs) >= _MAX_RETAINED_JOBS:
                completed = [item for item in self._jobs.values()
                             if not item.active and not _job_retained(item)]
                if not completed:
                    raise ApiError("任务容量已满，请稍后重试", status=429)
                oldest = min(completed, key=lambda item: item.created)
                self._jobs.pop(oldest.id, None)
                with self._disk_lock:
                    shutil.rmtree(oldest.workspace, ignore_errors=True)
            job_id = uuid.uuid4().hex[:12]
            workspace = self._root / job_id
            with self._disk_lock:
                workspace.mkdir(parents=True, exist_ok=False)
            job = Job(id=job_id, kind=kind, workspace=workspace)
            job._disk_lock = self._disk_lock
            job._storage_root = self._root
            self._jobs[job_id] = job
        try:
            thread = threading.Thread(
                target=self._run, args=(job, fn), name=f"webui-job-{job_id}",
                daemon=True)
            thread.start()
        except Exception as exc:
            with self._lock:
                self._jobs.pop(job_id, None)
                remove_root = self._closed and not self._jobs
            with self._disk_lock:
                shutil.rmtree(workspace, ignore_errors=True)
            if remove_root:
                shutil.rmtree(self._root, ignore_errors=True)
            _log.error("WebUI task start failed; error_type=%s", type(exc).__name__)
            raise ApiError("任务启动失败，请稍后重试", status=503) from None
        return job

    def _run(self, job: Job, fn) -> None:
        monitor = None
        completed = False
        try:
            job.status = "running"
            job.log("开始执行")
            # Hold the active slot and workspace until the actual worker exits.
            # A monitor requests cancellation; it never kills a shared thread.
            monitor = threading.Thread(target=self._monitor, args=(job,),
                                       name=f"webui-budget-{job.id}", daemon=True)
            monitor.start()
            try:
                job.checkpoint()
                result = fn(job)
                job._check_publication()
                job.check_limits()
                job._check_publication()
                if isinstance(result, dict):
                    job.result = result
            except JobCancelled:
                job._check_result()
                job.message = "已取消"
                job.log("任务已取消")
                job.status = "cancelled"
            except (JobResultError, JobLimitError, JobPublicationError):
                raise
            except Exception as exc:
                job._check_result()
                job.error = "任务执行失败，请检查输入或稍后重试"
                job.message = "失败"
                job.log(job.error)
                _log.error("WebUI task failed; error_type=%s", type(exc).__name__)
                job.status = "error"
            else:
                # Also recheck receipts assigned and then mutated by the worker.
                job._check_result()
                completed = True
        except JobLimitError:
            job._limit(job._limit_reason or "resource")
        except JobPublicationError:
            job._reject_publication()
        except JobResultError:
            job.result = None
            job.error = "任务结果校验失败；操作可能已执行，请先核对状态"
            job.message = "失败"
            if not job._limit_reason:
                job.log(job.error)
            _log.error("WebUI task result rejected; error_type=JobResultError")
            job.status = "error"
        except Exception as exc:
            job.result = None
            job.error = "任务执行失败；操作可能已执行，请先核对状态"
            job.message = "失败"
            job.status = "error"
            _log.error("WebUI task failed; error_type=%s", type(exc).__name__)
        finally:
            # Serialize completion against output open/write. A leaked sink
            # invalidates the receipt and is revoked before releasing the slot.
            with job._disk_lock:
                outputs = tuple(job._outputs)
                if outputs:
                    job._limit("unclosed_output")
                for output in outputs:
                    try:
                        output.close()
                    except JobLimitError:
                        pass
                with job._state_lock:
                    try:
                        # Account writers wait until the final receipt, status
                        # and completion event are staged under the same lease.
                        # Public observers hold this state lock through lease
                        # exit, so an exit refusal cannot expose a success DTO.
                        with job._publication_effect():
                            job._check_publication()
                            if not job._limit_reason and time.monotonic() >= job._deadline:
                                job._limit("deadline")
                            if job._limit_reason:
                                job.result = None
                                job.files = []
                                job.status = "error"
                                job.message = "资源限制校验失败"
                            elif completed:
                                if job.cancel_requested:
                                    job.status = "cancelled"
                                    job.message = "已取消"
                                else:
                                    job.progress = 1.0
                                    job.message = "已完成"
                                    job.status = "done"
                            job._check_publication()
                            if job._publication_bound:
                                # A check can itself outlive the deadline or
                                # observe a concurrent cancellation request.
                                if not job._limit_reason and time.monotonic() >= job._deadline:
                                    job._limit("deadline")
                                if job._limit_reason:
                                    job.result = None
                                    job.files = []
                                    job.status = "error"
                                    job.message = "资源限制校验失败"
                                elif completed and job.cancel_requested:
                                    job.status = "cancelled"
                                    job.message = "已取消"
                            job._finished.set()
                    except JobPublicationError:
                        job._reject_publication()
                    finally:
                        # Entry refusal never stages the event; exit refusal
                        # replaces the staged receipt before releasing the lock.
                        if not job._finished.is_set():
                            job._finished.set()
                        # Do not retain an account scope in a completed history job.
                        job._publication_guard = None
                        job._publication_effect_factory = None
            if monitor is not None and monitor.is_alive():
                monitor.join(timeout=1)
            with self._lock:
                closed = self._closed
                if closed and not _job_retained(job):
                    self._jobs.pop(job.id, None)
                    remove_job = True
                else:
                    remove_job = False
                remove_root = closed and not self._jobs
            if remove_job:
                with self._disk_lock:
                    shutil.rmtree(job.workspace, ignore_errors=True)
            if remove_root:
                shutil.rmtree(self._root, ignore_errors=True)

    def _monitor(self, job: Job):
        while not job._finished.wait(0.1):
            # An in-flight write holds the shared disk lock. The deadline must
            # still request stopping; it does not claim that I/O was terminated.
            with job._state_lock:
                if job._finished.is_set():
                    return
                if time.monotonic() >= job._deadline:
                    job._limit("deadline")
                    return
            if not job._disk_lock.acquire(blocking=False):
                continue
            try:
                job.check_limits()
            except JobLimitError:
                job._limit(job._limit_reason or "total_disk")
                return
            finally:
                job._disk_lock.release()

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(str(job_id))
        if job is not None:
            return job
        return None

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or not job.active:
            return False
        with job._state_lock:
            job.cancel_requested = True
            if not job._limit_reason:
                job.status = "stopping"
                job.message = "正在停止；等待当前操作退出，操作仍可能继续"
        return True

    def download(self, job_id: str) -> Path | DownloadTicket | None:
        job = self.get(job_id)
        if job is not None and job._recording_download_required:
            with self._lock:
                if self._closed or self._jobs.get(str(job_id)) is not job:
                    return None
                with job._state_lock:
                    if (not job._finished.is_set() or job.status != "done"
                            or job.cancel_requested or job._limit_reason
                            or job._publication_rejected or not job._recording_artifacts):
                        return None
                    # Public files/kind are mutable DTOs, never capabilities.
                    return DownloadTicket(self, job, job._recording_artifacts[0])
        if job is None or job.active or job.status != "done" or not job.files:
            return None
        try:
            job.check_limits()
            return _artifact_path(job.files[0], job.workspace)
        except (OSError, ValueError, JobLimitError):
            return None

    def _open_download(self, ticket):
        deadline = time.monotonic() + _MAX_DOWNLOAD_SECONDS
        lease = None
        try:
            with self._lock, self._disk_admission():
                job, artifact = ticket._job, ticket._artifact
                if (self._closed or self._jobs.get(job.id) is not job
                        or not job._recording_download_required
                        or not any(item is artifact for item in job._recording_artifacts)
                        or job._recording_receipts.get(artifact.path) is not artifact.receipt
                        or len(self._download_leases) >= _MAX_DOWNLOAD_LEASES
                        or len(job._download_leases) >= _MAX_JOB_DOWNLOAD_LEASES):
                    raise DownloadError()
                with job._state_lock:
                    if (not job._finished.is_set() or job.status != "done"
                            or job.cancel_requested or job._limit_reason
                            or job._publication_rejected):
                        raise DownloadError()
                # Admission scans are bounded and precede the lease's native
                # IO. No shared lock crosses hashing or network transmission.
                job.check_limits()
                lease = _DownloadLease(self, job, artifact, deadline=deadline)
                self._download_leases.add(lease)
                job._download_leases.add(lease)
            return lease._open()
        except BaseException as exc:
            if lease is not None:
                lease.close()
            if not isinstance(exc, Exception):
                raise
            raise DownloadError() from None

    def _release_download(self, lease):
        job = lease._job
        with self._lock:
            if lease not in self._download_leases:
                return
            self._download_leases.remove(lease)
            job._download_leases.discard(lease)
            remove_job = (self._closed and not job.active and not _job_retained(job)
                          and self._jobs.get(job.id) is job)
            if remove_job:
                self._jobs.pop(job.id, None)
            remove_root = self._closed and not self._jobs
        if remove_job:
            with self._disk_lock:
                shutil.rmtree(job.workspace, ignore_errors=True)
        if remove_root:
            shutil.rmtree(self._root, ignore_errors=True)

    def _prune_locked(self, now: float) -> None:
        expired = [job_id for job_id, job in self._jobs.items()
                   if not job.active and not _job_retained(job)
                   and now - job.created > 2 * 3600]
        for job_id in expired:
            job = self._jobs.pop(job_id, None)
            if job is not None:
                with self._disk_lock:
                    shutil.rmtree(job.workspace, ignore_errors=True)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            completed = []
            for lease in self._download_leases:
                lease._revoked.set()
            for job_id, job in list(self._jobs.items()):
                if job.active:
                    job.cancel_requested = True
                elif not _job_retained(job):
                    completed.append(job)
                    self._jobs.pop(job_id, None)
            remove_root = not self._jobs
        with self._disk_lock:
            for job in completed:
                shutil.rmtree(job.workspace, ignore_errors=True)
        if remove_root:
            shutil.rmtree(self._root, ignore_errors=True)

"""L5 recording stream writer; the sole writer of its newly created media.

Windows local fixed disks only. Existing media are never opened or deleted.
New files use relative FILE_CREATE under pinned directories, retain a write
handle without write/delete sharing, and enforce byte limits before every write.
Resume capabilities transfer that same held handle, directory pins and session
budget once; neither a pathname nor timestamp authorizes append. Partial media
remain on failure. No schema, persisted token, credential or config is used.

SegmentPipeOutput gives FFmpeg two retained local named pipes, never media
paths. Each authenticated connection is a segment; this module assigns its real
file. Call bind_pid immediately after spawning, then finish after the producer
has exited. on_error must stop the caller-owned producer. Native blocking IO
and physical filesystem allocation are not a global disk quota or hard deadline.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as W
import errno
import math
import ntpath
import os
import secrets
import threading
import time

from .recording_cover_storage import (
    _WindowsApi, _UnicodeString, _ObjectAttributes,
    _IoStatusBlock, _INVALID_HANDLE, _valid_component, _local_path,
)
from .recording_sidecar_output import ReadOnlyRecordingDirectory as WindowsDirectoryGuard

_GIB = 1024 ** 3
_PROGRESS_FLUSH_SECONDS = 1.0
_RETAINED = []
_BLOCKED = threading.Event()


class RecordingOutputError(OSError):
    def __init__(self, message="录制文件状态或输出预算校验失败"):
        super().__init__(errno.EPERM, message)


class _StandardInfo(ctypes.Structure):
    _fields_ = [("allocated", ctypes.c_int64), ("size", ctypes.c_int64),
                ("links", ctypes.c_uint32), ("delete_pending", ctypes.c_ubyte),
                ("directory", ctypes.c_ubyte)]


class _OutputApi(_WindowsApi):
    def create_directory(self, parent, leaf):
        encoded = leaf.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2,
                              ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                  ctypes.pointer(name), 0x1040, None, None)
        io, handle = _IoStatusBlock(), ctypes.c_void_p()
        status = self._nt_create(ctypes.byref(handle), 0x1000A0,
            ctypes.byref(attrs), ctypes.byref(io), None, 0x10, 1, 2,
            0x200021, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise RecordingOutputError()
        return handle.value

    def create(self, parent, leaf):
        if not _valid_component(leaf):
            raise RecordingOutputError()
        encoded = leaf.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2,
                              ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                  ctypes.pointer(name), 0x1040, None, None)
        io, handle = _IoStatusBlock(), ctypes.c_void_p()
        # FILE_WRITE_DATA | FILE_APPEND_DATA | READ_ATTRIBUTES | SYNCHRONIZE.
        # Only readers may share. No external writer or name replacement can
        # coexist with this handle, including the interval between retries.
        status = self._nt_create(ctypes.byref(handle), 0x100086,
            ctypes.byref(attrs), ctypes.byref(io), None, 0x80, 1, 2,
            0x200060, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise RecordingOutputError()
        return handle.value

    def info(self, handle):
        info = _StandardInfo()
        if (not self._get_info(handle, 1, ctypes.byref(info), ctypes.sizeof(info))
                or self.attributes(handle) & 0x410 or info.directory
                or info.delete_pending or info.links != 1 or info.size < 0):
            raise RecordingOutputError()
        return self.identity(handle), int(info.size)


def _path(value):
    try:
        parsed = _local_path(os.fspath(value))
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or not parsed[1]:
        raise RecordingOutputError("录制输出必须是本地固定磁盘的绝对路径")
    path = parsed[0]
    parent, leaf = ntpath.split(path)
    if ntpath.splitext(leaf)[1].lower() not in {".ts", ".flv"}:
        raise RecordingOutputError("录制输出格式无效")
    return path, parent, leaf


def _integer(value, upper):
    return type(value) is int and 0 < value <= upper


def ensure_recording_directory(path):
    """Create only missing components relative to retained read-only parents.

    Existing ancestors require traversal/attributes, never directory-write
    access. FILE_CREATE never follows or replaces a concurrently created leaf.
    New directories are retained on failure; no recursive path IO is used.
    The eventual writer must pin and validate this path again when opening.
    """
    parsed = _local_path(os.fspath(path))
    if parsed is None or os.name != "nt" or _BLOCKED.is_set():
        raise RecordingOutputError("录制输出目录无效或先前输出未能收尾")
    canonical, components = parsed
    api, handles = _OutputApi(), []
    cleanup_ok = True
    try:
        if api._drive_type(canonical[:2] + "\\") != 3:
            raise RecordingOutputError("录制输出仅支持本地固定磁盘")
        root = api.open_root(canonical[:2], writable=False)
        handles.append(root)
        for component in components:
            try:
                handle = api.open_relative(handles[-1], component, directory=True)
            except OSError as error:
                if getattr(error, "winerror", None) not in {2, 3}:
                    raise
                try:
                    handle = api.create_directory(handles[-1], component)
                except OSError as race:
                    if getattr(race, "winerror", None) not in {80, 183}:
                        raise
                    handle = api.open_relative(handles[-1], component, directory=True)
            handles.append(handle)
            attributes = api.attributes(handle)
            if attributes & 0x400 or not attributes & 0x10:
                raise RecordingOutputError("录制输出目录含重解析点或非目录组件")
        return canonical
    finally:
        retained = []
        for handle in reversed(handles):
            try:
                api.close(handle)
            except Exception:
                retained.append(handle)
                cleanup_ok = False
        if not cleanup_ok:
            _BLOCKED.set()
            _RETAINED.append((api, retained))
            raise RecordingOutputError("录制输出目录未能完整收尾")


class _SidecarDirectory:
    """Pin NTFS ancestry without denying concurrent timeline publication in this directory."""
    def __init__(self, path):
        from .native_media_directory import locked_directory
        self.path = path
        self._context = locked_directory(path)
        self.handle = None

    def open(self):
        self.handle = self._context.__enter__().handle
        return True

    def close(self):
        if self.handle is not None:
            self._context.__exit__(None, None, None)
        return True


class _State:
    def __init__(self, path, max_file_bytes, max_total_bytes, max_segments, timeout, sidecars,
                 publish_progress):
        if (_BLOCKED.is_set() or not _integer(max_file_bytes, 32 * _GIB)
                or not _integer(max_total_bytes, 64 * _GIB)
                or not _integer(max_segments, 4096)
                or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 86400
                or type(publish_progress) is not bool):
            raise RecordingOutputError("录制输出预算无效或先前输出未能收尾")
        self.path, parent, self.leaf = _path(path)
        self.base_path = self.path
        self.directory = _SidecarDirectory(parent) if sidecars else WindowsDirectoryGuard(parent)
        self.api = None
        self.handle = self.identity = None
        self.lock = threading.RLock()
        self.closed = False
        self.cleanup_ok = True
        self.size = self.total = self.segments = 0
        self._progress_flushed = False
        self._progress_flush_at = 0.0
        self._publish_progress = publish_progress
        self.max_file, self.max_total, self.max_segments = max_file_bytes, max_total_bytes, max_segments
        self.deadline = time.monotonic() + timeout
        try:
            if not self.directory.open():
                raise RecordingOutputError("录制输出目录安全校验失败")
            self.api = _OutputApi()
            if self.api._drive_type(parent[:2] + "\\") != 3:
                raise RecordingOutputError("录制输出仅支持本地固定磁盘")
            self.create(self.path)
        except BaseException:
            self.close()
            raise

    def check(self):
        if self.closed or self.handle is None or time.monotonic() >= self.deadline:
            raise RecordingOutputError("录制输出已关闭或超过会话期限")
        identity, size = self.api.info(self.handle)
        if identity != self.identity or size != self.size:
            raise RecordingOutputError("录制文件身份或长度已变化")

    def create(self, path):
        path, parent, leaf = _path(path)
        if (ntpath.normcase(parent) != ntpath.normcase(self.directory.path)
                or self.segments >= self.max_segments
                or time.monotonic() >= self.deadline):
            raise RecordingOutputError("录制分段路径或数量预算无效")
        if isinstance(self.directory, _SidecarDirectory):
            parent_handle = self.directory.handle
        else:
            parent_handle = self.directory._handles[-1]
            self.directory._check_directory(parent_handle)
        handle = self.api.create(parent_handle, leaf)
        self.handle = handle
        try:
            identity, size = self.api.info(handle)
            if size != 0:
                raise RecordingOutputError()
            self.identity, self.size = identity, 0
            self._progress_flushed = False
            self.path, self.leaf = path, leaf
            self.segments += 1
        except BaseException:
            try:
                self.api.close(handle)
                self.handle = None
            except Exception:
                self.cleanup_ok = False
            raise

    def write(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise RecordingOutputError("录制输出数据无效")
        view = memoryview(data).cast("B")
        length = len(view)
        # Reject the entire caller chunk before any write if it exceeds a cap.
        with self.lock:
            self.check()
            if self.size + length > self.max_file or self.total + length > self.max_total:
                raise RecordingOutputError("录制输出超过文件或会话字节预算")
            while view:
                self.check()
                chunk = bytes(view[:65536])
                written = self.api.write(self.handle, chunk)
                if not 0 < written <= len(chunk):
                    raise RecordingOutputError("录制文件写入失败")
                self.size += written
                self.total += written
                view = view[written:]
            # NTFS directory enumeration can retain the creation-time size
            # while this writer stays open. Publish progress through the same
            # held handle, first on initial data and then at most once/second.
            # Never reopen the path or release exclusive writer ownership.
            now = time.monotonic()
            if (self._publish_progress and length and (not self._progress_flushed
                    or now - self._progress_flush_at >= _PROGRESS_FLUSH_SECONDS)):
                self.flush()
            return length

    def flush(self):
        with self.lock:
            self.check()
            self.api.flush(self.handle)
            self.check()
            self._progress_flush_at = time.monotonic()
            self._progress_flushed = True

    def rotate(self, path=None):
        with self.lock:
            self.flush()
            if self.segments >= self.max_segments:
                raise RecordingOutputError("录制分段数量超过预算")
            if path is None:
                root, ext = ntpath.splitext(self.base_path)
                path = root + "_%03d" % self.segments + ext
            # Validate destination before closing the current file.
            candidate, parent, _ = _path(path)
            if ntpath.normcase(parent) != ntpath.normcase(self.directory.path):
                raise RecordingOutputError("录制分段不能离开已固定的目录")
            try:
                self.api.close(self.handle)
                self.handle = None
            except Exception:
                self.cleanup_ok = False
                raise RecordingOutputError("录制输出未能完整收尾") from None
            self.create(candidate)
            return self.path

    def close(self):
        with self.lock:
            if self.closed:
                return self.cleanup_ok
            self.closed = True
            if self.handle is not None:
                try:
                    self.api.flush(self.handle)
                except Exception:
                    self.cleanup_ok = False
                try:
                    self.api.close(self.handle)
                    self.handle = None
                except Exception:
                    self.cleanup_ok = False
            try:
                if not self.directory.close():
                    self.cleanup_ok = False
            except Exception:
                self.cleanup_ok = False
            if not self.cleanup_ok:
                _BLOCKED.set()
                _RETAINED.append(self)
            return self.cleanup_ok


class RecordingOutput:
    def __init__(self, path, *, max_file_bytes=32 * _GIB, max_total_bytes=64 * _GIB,
                 max_segments=4096, timeout=86400, resume=None, sidecars=False,
                 publish_progress=False):
        self.requested_path = _path(path)[0]
        self.limits = (max_file_bytes, max_total_bytes, max_segments, timeout, sidecars,
                       publish_progress)
        self._resume = resume
        self._state = None
        self._used = False
        self._last_total = self._last_size = 0
        self._last_path = self.requested_path
        self._close_ok = True

    def open(self):
        if self._used:
            raise RecordingOutputError("录制输出不能重复打开")
        self._used = True
        if self._resume is None:
            self._state = _State(self.requested_path, *self.limits)
        elif isinstance(self._resume, ResumeCapability):
            self._state = self._resume._claim(self.requested_path)
            self._resume = None
        else:
            raise RecordingOutputError("续录能力无效")
        return self

    def _active(self):
        if self._state is None:
            raise RecordingOutputError("录制输出已关闭或已转移")
        return self._state

    @property
    def path(self):
        return self._state.path if self._state is not None else self._last_path

    @property
    def size(self):
        return self._state.size if self._state is not None else self._last_size

    @property
    def bytes_written(self):
        return self._state.total if self._state is not None else self._last_total

    def write(self, data):
        return self._active().write(data)

    def check(self):
        """Verify the held file under its lock without exporting its handle."""
        state = self._active()
        with state.lock:
            state.check()

    def snapshot(self):
        """Return immutable identity/size while the original writer is held."""
        state = self._active()
        with state.lock:
            state.check()
            return state.identity, state.size

    def flush(self):
        self._active().flush()

    def rotate(self, path=None):
        return self._active().rotate(path)

    def resume_capability(self, offset_ms, ttl=300):
        state = self._active()
        if (type(offset_ms) is not int or not 0 <= offset_ms < 2 ** 53
                or isinstance(ttl, bool) or not isinstance(ttl, (int, float))
                or not math.isfinite(ttl) or not 0 < ttl <= 3600):
            raise RecordingOutputError("续录期限或时间戳无效")
        with state.lock:
            state.flush()
            if (state.size <= 0 or state.segments != 1
                    or ntpath.splitext(state.path)[1].lower() != ".ts"):
                raise RecordingOutputError("此输出不能授权续录")
            capability = ResumeCapability._issue(state, offset_ms, ttl)
            self._last_total, self._last_size = state.total, state.size
            self._last_path = state.path
            self._state = None
            return capability

    def close(self):
        state, self._state = self._state, None
        if state is not None:
            self._last_total, self._last_size = state.total, state.size
            self._last_path = state.path
            self._close_ok = state.close()
        return self._close_ok


class ResumeCapability:
    def __init__(self):
        raise TypeError("resume capabilities are issued by RecordingOutput")

    @property
    def path(self):
        return self._path_snapshot

    @property
    def offset_ms(self):
        return self._offset_snapshot

    @property
    def deadline(self):
        return self._deadline

    @classmethod
    def _issue(cls, state, offset_ms, ttl):
        cap = object.__new__(cls)
        cap._state = state
        cap._path_snapshot, cap._offset_snapshot = state.path, offset_ms
        cap._deadline = min(state.deadline, time.monotonic() + ttl)
        cap._lock, cap._close_ok = threading.Lock(), True
        cap._timer = threading.Timer(max(0.001, cap.deadline - time.monotonic()), cap.close)
        cap._timer.daemon = True
        cap._timer.start()
        return cap

    def _claim(self, path):
        with self._lock:
            state = self._state
            if state is None or time.monotonic() >= self.deadline:
                raise RecordingOutputError("续录能力已使用、撤销或到期")
            if ntpath.normcase(_path(path)[0]) != ntpath.normcase(self.path):
                raise RecordingOutputError("续录能力不属于此输出文件")
            with state.lock:
                if ntpath.normcase(state.path) != ntpath.normcase(self._path_snapshot):
                    raise RecordingOutputError("续录能力与持有文件状态不一致")
                state.check()
            self._state = None
            self._timer.cancel()
            return state

    def take(self, path=None):
        return RecordingOutput(self.path if path is None else path, resume=self).open()

    def close(self):
        with self._lock:
            state, self._state = self._state, None
            self._timer.cancel()
        if state is not None:
            self._close_ok = state.close()
        return self._close_ok

    revoke = close


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", W.DWORD), ("offset_high", W.DWORD), ("event", W.HANDLE)]


class SegmentPipeOutput:
    """Two retained, PID-authenticated local pipe endpoints for segment muxer."""
    wrap = 2

    def __init__(self, path, *, on_media_start=None, on_error=None, on_chunk=None, **limits):
        self.base_path = _path(path)[0]
        self.on_media_start, self.on_error = on_media_start, on_error
        self.on_chunk = on_chunk
        root, ext = ntpath.splitext(self.base_path)
        self._first_path = root + "_000" + ext
        self._sink = RecordingOutput(self._first_path, **limits)
        self.pattern = r"\\.\pipe\fmjj-recording-" + secrets.token_hex(16) + "_%03d" + ext
        self._handles, self._threads = [], []
        self._stop, self._bound = threading.Event(), threading.Event()
        self._finishing = threading.Event()
        self._operations, self._ready = {}, []
        self._buffers = {}
        self._uncertain_io = False
        self._condition = threading.Condition()
        self._pid = None
        self._next = 0
        self._k = None
        self.error = ""
        self._opened = self._closed = False
        self._close_ok = True
        self.paths = []

    @property
    def path(self):
        return self._sink.path

    @property
    def bytes_written(self):
        return self._sink.bytes_written

    def open(self):
        if self._opened or self._closed:
            raise RecordingOutputError("分段输出不能重复打开")
        self._opened = True
        try:
            self._sink.open()
            k = self._k = ctypes.WinDLL("kernel32", use_last_error=True)
            declarations = {
                "CreateNamedPipeW": ([W.LPCWSTR,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.DWORD,W.LPVOID],W.HANDLE),
                "ConnectNamedPipe": ([W.HANDLE,W.LPVOID],W.BOOL),
                "GetNamedPipeClientProcessId": ([W.HANDLE,ctypes.POINTER(W.ULONG)],W.BOOL),
                "ReadFile": ([W.HANDLE,W.LPVOID,W.DWORD,ctypes.POINTER(W.DWORD),W.LPVOID],W.BOOL),
                "DisconnectNamedPipe": ([W.HANDLE],W.BOOL),
                "CancelIoEx": ([W.HANDLE,W.LPVOID],W.BOOL),
                "CloseHandle": ([W.HANDLE],W.BOOL),
                "CreateEventW": ([W.LPVOID,W.BOOL,W.BOOL,W.LPCWSTR],W.HANDLE),
                "ResetEvent": ([W.HANDLE],W.BOOL),
                "WaitForSingleObject": ([W.HANDLE,W.DWORD],W.DWORD),
                "GetOverlappedResult": ([W.HANDLE,W.LPVOID,ctypes.POINTER(W.DWORD),W.BOOL],W.BOOL),
            }
            for name, (args, result) in declarations.items():
                method = getattr(k, name)
                method.argtypes, method.restype = args, result
            for index in range(self.wrap):
                handle = k.CreateNamedPipeW(self.pattern % index,
                    # No pipe buffering: the next segment cannot finish a
                    # write until this consumer has completed the previous
                    # segment and rearmed its endpoint. This is backpressure,
                    # not a timing delay or an unbounded pending segment queue.
                    1 | 0x00080000 | 0x40000000, 0x8, 1, 0, 0, 0, None)
                if handle in (None, _INVALID_HANDLE):
                    raise RecordingOutputError("分段管道无法独占创建")
                self._handles.append(handle)
                operations = []
                for _ in range(2):
                    operation = _Overlapped()
                    operation.event = k.CreateEventW(None, True, False, None)
                    if not operation.event:
                        raise RecordingOutputError("分段管道事件创建失败")
                    operations.append(operation)
                    self._operations[handle] = operations
                self._ready.append(threading.Event())
            for index, handle in enumerate(self._handles):
                thread = threading.Thread(target=self._receive, args=(handle,index),
                    daemon=True, name="recording-segment-output")
                self._threads.append(thread)
                thread.start()
            if not all(ready.wait(2) for ready in self._ready) or self.error:
                raise RecordingOutputError("分段管道监听启动失败")
            return self
        except BaseException:
            self.close()
            raise

    def bind_pid(self, pid):
        if type(pid) is not int or pid <= 0 or self._pid is not None or self._closed:
            raise RecordingOutputError("分段进程身份无效")
        self._pid = pid
        self._bound.set()

    def _fail(self):
        first = not self.error
        self.error = "录制分段输出校验或写入失败"
        self._stop.set()
        with self._condition:
            self._condition.notify_all()
        if first and self.on_error is not None:
            try:
                self.on_error()
            except Exception:
                pass

    def _receive(self, handle, index):
        k = self._k
        connection, reading = self._operations[handle]
        try:
            while not self._stop.is_set() and not self._finishing.is_set():
                if not k.ResetEvent(connection.event):
                    raise RecordingOutputError()
                connected = k.ConnectNamedPipe(handle, ctypes.byref(connection))
                error = 0 if connected else ctypes.get_last_error()
                self._ready[index].set()
                if not connected and error == 997:
                    connected, error, _ = self._complete(handle, connection)
                if not connected and error != 535:
                    if error != 995 or not (self._stop.is_set() or self._finishing.is_set()):
                        raise RecordingOutputError()
                    return
                if not self._bound.wait(5) or self._stop.is_set():
                    if not self._stop.is_set():
                        raise RecordingOutputError()
                    return
                pid = W.ULONG()
                if not k.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)) or pid.value != self._pid:
                    raise RecordingOutputError()
                with self._condition:
                    while self._next % self.wrap != index and not self._stop.is_set():
                        self._condition.wait(.1)
                    if self._stop.is_set():
                        return
                    number = self._next
                if number:
                    root, ext = ntpath.splitext(self.base_path)
                    self._sink.rotate(root + "_%03d" % number + ext)
                path = self._sink.path
                self.paths.append(path)
                buffer, started = ctypes.create_string_buffer(65536), False
                self._buffers[handle] = buffer
                while not self._stop.is_set():
                    count = W.DWORD()
                    if not k.ResetEvent(reading.event):
                        raise RecordingOutputError()
                    okay = k.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), ctypes.byref(reading))
                    error = 0 if okay else ctypes.get_last_error()
                    if not okay and error == 997:
                        okay, error, completed = self._complete(handle, reading)
                        count.value = completed
                    if not okay:
                        if error == 109 or (self._stop.is_set() and error == 995):
                            break
                        raise RecordingOutputError()
                    if not count.value:
                        raise RecordingOutputError()
                    chunk = buffer.raw[:count.value]
                    self._sink.write(chunk)
                    if self.on_chunk is not None:
                        self.on_chunk(chunk)
                    if not started:
                        started = True
                        if self.on_media_start is not None:
                            try:
                                self.on_media_start(int(time.time() * 1000), path, 0)
                            except Exception:
                                pass
                if not self._stop.is_set():
                    self._sink.flush()
                if not k.DisconnectNamedPipe(handle) and not self._stop.is_set():
                    raise RecordingOutputError()
                with self._condition:
                    self._next += 1
                    self._condition.notify_all()
        except Exception:
            if not self._stop.is_set():
                self._fail()
        finally:
            self._ready[index].set()

    def _complete(self, handle, operation):
        k = self._k
        cancelled_at = None
        while True:
            if self._stop.is_set() and cancelled_at is None:
                k.CancelIoEx(handle, ctypes.byref(operation))
                cancelled_at = time.monotonic()
            waited = k.WaitForSingleObject(operation.event, 100)
            if waited == 0:
                count = W.DWORD()
                okay = k.GetOverlappedResult(handle, ctypes.byref(operation), ctypes.byref(count), False)
                return bool(okay), 0 if okay else ctypes.get_last_error(), count.value
            if waited != 258 or (cancelled_at is not None and time.monotonic() - cancelled_at >= 2):
                self._uncertain_io = True
                raise RecordingOutputError("分段管道未能完整收尾")

    def finish(self, timeout=5):
        # Cancel only pending accepts. Separate OVERLAPPED objects ensure that
        # this cannot cancel an already accepted segment's pending read.
        if isinstance(timeout, bool) or not isinstance(timeout, (int,float)) or not math.isfinite(timeout) or not 0 <= timeout <= 30:
            raise RecordingOutputError("分段收尾期限无效")
        self._finishing.set()
        if self._k is not None:
            for handle, operations in self._operations.items():
                self._k.CancelIoEx(handle, ctypes.byref(operations[0]))
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            if thread is not threading.current_thread() and thread.ident is not None:
                thread.join(max(0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in self._threads):
            self.error = self.error or "录制分段未能在期限内完成写入"
        return self.close()

    def close(self):
        if self._closed:
            return self._close_ok and not self.error
        self._closed = True
        self._stop.set()
        self._bound.set()
        with self._condition:
            self._condition.notify_all()
        if self._k is not None:
            for handle in self._handles:
                self._k.CancelIoEx(handle, None)
        for thread in self._threads:
            if thread is not threading.current_thread() and thread.ident is not None:
                thread.join(2)
            if thread.is_alive():
                self._close_ok = False
        if not self._close_ok or self._uncertain_io:
            self._close_ok = False
            _BLOCKED.set()
            _RETAINED.append(self)
            return False
        if self._k is not None:
            for handle in self._handles:
                if not self._k.CloseHandle(handle):
                    self._close_ok = False
            self._handles.clear()
            for operations in self._operations.values():
                for operation in operations:
                    if not self._k.CloseHandle(operation.event):
                        self._close_ok = False
            self._operations.clear()
            self._buffers.clear()
        self._close_ok = self._sink.close() and self._close_ok
        if not self._close_ok:
            _BLOCKED.set()
            _RETAINED.append(self)
        return self._close_ok and not self.error

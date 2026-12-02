"""L5 sole IO boundary for recording sidecars; existing formats are unchanged.

New timeline/JSONL/XML files retain one owner handle; historical CSV alone may
append. Relative opens under read-only local fixed-disk pins reject reparse
points, multiple links and competing writers. Identity, EOF, logical byte and
lifetime budgets are checked before IO. Partial final files are retained; only
identity-verified owned package temporaries may be deleted. No file is reopened
by path. Callers must check close(). This is not a physical
disk quota, crash-atomic update protocol, or hard deadline for blocking IO.
"""
from __future__ import annotations
from contextlib import contextmanager
import csv
import ctypes
import errno
import io
import json
import math
import ntpath
import os
from pathlib import Path
import threading
import time
import unicodedata
import uuid
from .recording_file_guard import RecordingDirectory, _RecordingApi, _Temporary
from .recording_cover_storage import (
    _UnicodeString, _ObjectAttributes, _IoStatusBlock, _INVALID_HANDLE,
    _local_path, _valid_component,
)

_MIB = 1024 ** 2
_MAX_PUBLISH_BYTES = 128 * 1024 ** 3
_OWNER_SECONDS = 86400
_COPY_SECONDS = 1800
_BLOCKED = threading.Event()
_RETAINED = []


class SidecarOutputError(OSError):
    def __init__(self):
        super().__init__(errno.EPERM, '录制附属文件安全校验、写入或收尾失败')


class _SidecarApi(_RecordingApi):
    def __init__(self):
        super().__init__()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self._seek = kernel.SetFilePointerEx
        self._seek.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.POINTER(ctypes.c_int64), ctypes.c_uint32]
        self._seek.restype = ctypes.c_int
        self._truncate = kernel.SetEndOfFile
        self._truncate.argtypes = [ctypes.c_void_p]
        self._truncate.restype = ctypes.c_int
        self._read = kernel.ReadFile
        self._read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        self._read.restype = ctypes.c_int

    def create_directory(self, parent, leaf):
        return self._relative(parent, leaf, 0x1000A0, 2, 0x200021, 0x10)

    def own_file(self, parent, leaf, append_existing=False):
        return self._relative(parent, leaf, 0x100087, 3 if append_existing else 2, 0x200060, 0x80)

    def _relative(self, parent, leaf, access, disposition, options, attributes):
        if not _valid_component(leaf):
            raise SidecarOutputError()
        encoded = leaf.encode('utf-16-le')
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(name), 0x1040, None, None)
        status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
        status = self._nt_create(ctypes.byref(handle), access, ctypes.byref(attrs),
            ctypes.byref(status_block), None, attributes, 1, disposition, options, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise SidecarOutputError()
        return handle.value

    def seek(self, handle, offset):
        result = ctypes.c_int64()
        if not self._seek(handle, offset, ctypes.byref(result), 0) or result.value != offset:
            raise SidecarOutputError()

    def truncate(self, handle, length):
        self.seek(handle, length)
        if not self._truncate(handle):
            raise SidecarOutputError()

    def read(self, handle, offset, length):
        self.seek(handle, offset)
        buffer, count = ctypes.create_string_buffer(length), ctypes.c_uint32()
        if not self._read(handle, buffer, length, ctypes.byref(count), None):
            raise SidecarOutputError()
        return buffer.raw[:count.value]


class ReadOnlyRecordingDirectory(RecordingDirectory):
    """Scoped recording pin with no directory ADD_FILE access at any level."""
    def __init__(self, path, *, create=False):
        super().__init__(os.fspath(path))
        self._create_missing = create

    def open(self):
        if self._opened or self._closed or not self.path or os.name != 'nt' or _BLOCKED.is_set():
            return False
        try:
            self._api = _RecordingApi()
            if self._api._drive_type(self.path[:2] + '\\') != 3:
                raise SidecarOutputError()
            root = self._api.open_root(self.path[:2], writable=False)
            self._handles.append(root)
            self._check_directory(root)
            creator = _SidecarApi() if self._create_missing else None
            for component in self._components:
                try:
                    handle = self._api.open_relative(self._handles[-1], component, directory=True, writable=False)
                except OSError as error:
                    if creator is None or getattr(error, 'winerror', None) not in {2, 3}:
                        raise
                    try:
                        handle = creator.create_directory(self._handles[-1], component)
                    except OSError as race:
                        if getattr(race, 'winerror', None) not in {80, 183}:
                            raise
                        handle = self._api.open_relative(self._handles[-1], component, directory=True, writable=False)
                self._handles.append(handle)
                self._check_directory(handle)
            self.identity = self._api.identity(self._handles[-1])
            self._opened = True
            return True
        except Exception:
            self.close()
            return False

    def close(self):
        ok = super().close()
        if not ok:
            _BLOCKED.set()
            if not any(item is self for item in _RETAINED):
                _RETAINED.append(self)
        return ok

    @contextmanager
    def temporary(self, suffix='.mp4'):
        allowed = {'.mp4', '.mkv', '.mov', '.flv', '.ts', '.m4a', '.aac', '.mp3', '.wav', '.txt'}
        if not self._opened or self._closed or type(suffix) is not str or suffix.lower() not in allowed:
            raise SidecarOutputError()
        leaf = '.recording-package-' + uuid.uuid4().hex + suffix.lower()
        handle = self._api.open_file(self._handles[-1], leaf, create=True)
        temporary = None
        try:
            temporary = _CopyTemporary(self, leaf, handle)
            yield temporary
        finally:
            try:
                if temporary is None:
                    self._api.close(handle)
                else:
                    temporary.discard()
            except Exception:
                self.cleanup_ok = False
                _BLOCKED.set()
                _RETAINED.append(temporary if temporary is not None else self)
                raise SidecarOutputError() from None


class _CopyTemporary(_Temporary):
    """No-clobber bounded copy publication under pins; final visibility is not atomic."""
    def __init__(self, directory, leaf, handle):
        super().__init__(directory, leaf, handle)
        self.deadline = time.monotonic() + _OWNER_SECONDS
        self._held_destination = None
        self._destination_api = None

    def publish(self, name):
        if (self.published or not _valid_component(name)
                or ntpath.splitext(name)[1].lower() != ntpath.splitext(self.leaf)[1].lower()):
            raise SidecarOutputError()
        source = destination = None
        api = self._destination_api = _SidecarApi()
        failed_cleanup = False
        deadline = min(self.deadline, time.monotonic() + _COPY_SECONDS)
        try:
            try:
                self._release()
            except Exception:
                failed_cleanup = True
                raise
            source = self._owned()
            identity, size = self.directory._api.file_info(source)
            if identity != self.identity or not 0 < size <= _MAX_PUBLISH_BYTES or time.monotonic() >= deadline:
                raise SidecarOutputError()
            destination = api.own_file(self.directory._handles[-1], name)
            self._held_destination = destination
            destination_id, initial_size = api.file_info(destination)
            if initial_size:
                raise SidecarOutputError()
            offset = 0
            while offset < size:
                if (time.monotonic() >= deadline
                        or self.directory._api.file_info(source) != (identity, size)
                        or api.file_info(destination) != (destination_id, offset)):
                    raise SidecarOutputError()
                block = api.read(source, offset, min(65536, size - offset))
                if not block:
                    raise SidecarOutputError()
                view = memoryview(block)
                while view:
                    if time.monotonic() >= deadline:
                        raise SidecarOutputError()
                    written = api.write(destination, bytes(view))
                    if not 0 < written <= len(view):
                        raise SidecarOutputError()
                    offset += written
                    view = view[written:]
            if (self.directory._api.file_info(source) != (identity, size)
                    or api.file_info(destination) != (destination_id, size)):
                raise SidecarOutputError()
            api.flush(destination)
            if (time.monotonic() >= deadline
                    or self.directory._api.file_info(source) != (identity, size)
                    or api.file_info(destination) != (destination_id, size)):
                raise SidecarOutputError()
            try:
                api.close(destination)
            except Exception:
                failed_cleanup = True
                raise
            destination = self._held_destination = None
            try:
                self.directory._api.close(source)
            except Exception:
                failed_cleanup = True
                raise
            source = None
            self.published = True
            return Path(self.directory.path) / name
        except Exception:
            raise SidecarOutputError() from None
        finally:
            if destination is not None:
                try:
                    api.close(destination)
                    self._held_destination = None
                except Exception:
                    failed_cleanup = True
            if source is not None:
                try:
                    self.directory._api.close(source)
                except Exception:
                    failed_cleanup = True
            if failed_cleanup:
                self.directory.cleanup_ok = False
                _BLOCKED.set()
                _RETAINED.append(self)

    def discard(self):
        # Publication copied, rather than renamed, the sole owned temporary.
        published, self.published = self.published, False
        try:
            super().discard()
        finally:
            self.published = published


@contextmanager
def locked_recording_directory(path):
    directory = ReadOnlyRecordingDirectory(path)
    if not directory.open():
        raise SidecarOutputError()
    try:
        yield directory
    finally:
        if not directory.close():
            raise SidecarOutputError()


def _limit(value, upper):
    return type(value) is int and 0 < value <= upper


class SidecarFile:
    """Single-use held binary owner; only CSV may open historical files."""
    def __init__(self, path, *, append_existing=False, max_file_bytes=64 * _MIB,
                 max_total_bytes=512 * _MIB, timeout=86400):
        parsed = _local_path(os.fspath(path))
        if (parsed is None or not parsed[1] or not _limit(max_file_bytes, 256 * _MIB)
                or not _limit(max_total_bytes, 1024 * _MIB)
                or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 86400):
            raise SidecarOutputError()
        self.path = parsed[0]
        parent, self.leaf = ntpath.split(self.path)
        extension = ntpath.splitext(self.leaf)[1].lower()
        if extension not in ({'.csv'} if append_existing else {'.json', '.jsonl', '.xml'}):
            raise SidecarOutputError()
        self.directory = ReadOnlyRecordingDirectory(parent, create=True)
        self.append_existing = append_existing
        self.max_file, self.max_total = max_file_bytes, max_total_bytes
        self.deadline = time.monotonic() + timeout
        self.api = self.handle = self.identity = None
        self.size = self.total = 0
        self.cleanup_ok = True
        self._used = self._closed = False
        self._lock = threading.RLock()

    def open(self):
        with self._lock:
            if self._used or self._closed or _BLOCKED.is_set():
                raise SidecarOutputError()
            self._used = True
            try:
                if not self.directory.open():
                    raise SidecarOutputError()
                self.api = _SidecarApi()
                self.handle = self.api.own_file(self.directory._handles[-1], self.leaf, self.append_existing)
                self.identity, self.size = self.api.file_info(self.handle)
                if self.size > self.max_file or (not self.append_existing and self.size):
                    raise SidecarOutputError()
                return self
            except BaseException:
                self.close()
                raise SidecarOutputError() from None

    def _check(self):
        if self._closed or self.handle is None or _BLOCKED.is_set() or time.monotonic() >= self.deadline:
            raise SidecarOutputError()
        self.directory._check_directory(self.directory._handles[-1])
        identity, size = self.api.file_info(self.handle)
        if identity != self.identity or size != self.size:
            raise SidecarOutputError()

    def read(self, offset, length):
        with self._lock:
            self._check()
            if type(offset) is not int or type(length) is not int or offset < 0 or not 0 <= length <= 65536:
                raise SidecarOutputError()
            data = self.api.read(self.handle, offset, length)
            self._check()
            return data

    def write_tail(self, offset, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise SidecarOutputError()
        view = memoryview(data).cast('B')
        length = len(view)
        with self._lock:
            self._check()
            if (type(offset) is not int or not 0 <= offset <= self.size
                    or (self.append_existing and offset != self.size)
                    or offset + length > self.max_file or self.total + length > self.max_total):
                raise SidecarOutputError()
            try:
                self.api.seek(self.handle, offset)
                position = offset
                while view:
                    self._check()
                    block = bytes(view[:65536])
                    written = self.api.write(self.handle, block)
                    if not 0 < written <= len(block):
                        raise SidecarOutputError()
                    position += written
                    self.size = max(self.size, position)
                    self.total += written
                    view = view[written:]
                self.api.truncate(self.handle, position)
                self.size = position
                self.flush()
                return length
            except BaseException:
                self.cleanup_ok = False
                self.close()
                raise SidecarOutputError() from None

    def write(self, data):
        return self.write_tail(self.size, data)

    def replace(self, data):
        return self.write_tail(0, data)

    def flush(self):
        with self._lock:
            self._check()
            self.api.flush(self.handle)
            self._check()

    def close(self):
        with self._lock:
            self._closed = True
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
            if not self.directory.close():
                self.cleanup_ok = False
            if not self.cleanup_ok:
                _BLOCKED.set()
                if not any(item is self for item in _RETAINED):
                    _RETAINED.append(self)
            return self.cleanup_ok


class SidecarJsonl:
    def __init__(self, path):
        self._sink = SidecarFile(path).open()

    def write(self, record):
        data = (json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
        if len(data) > 65536:
            raise SidecarOutputError()
        self._sink.write(data)

    def close(self):
        return self._sink.close()


def _csv_row(values):
    if type(values) not in (list, tuple) or not 1 <= len(values) <= 32:
        raise SidecarOutputError()
    cells = []
    for value in values:
        if (type(value) is not str or len(value) > 16384
                or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in value)):
            raise SidecarOutputError()
        if value.lstrip().startswith(('=', '+', '-', '@')):
            value = "'" + value
        cells.append(value)
    stream = io.StringIO(newline='')
    csv.writer(stream).writerow(cells)
    data = stream.getvalue().encode('utf-8')
    if len(data) > 65536:
        raise SidecarOutputError()
    return data


def append_recording_csv(path, row, header):
    """Bounded one-row append, strict historical header and final CRLF checks."""
    sink, ok = None, False
    try:
        encoded_header, encoded_row = _csv_row(header), _csv_row(row)
        if len(header) != len(row):
            raise SidecarOutputError()
        sink = SidecarFile(path, append_existing=True, max_file_bytes=32 * _MIB,
                           max_total_bytes=128 * _MIB, timeout=30).open()
        if sink.size:
            prefix = sink.read(0, min(sink.size, len(encoded_header) + 3))
            if (not (prefix.startswith(encoded_header) or prefix.startswith(b'\xef\xbb\xbf' + encoded_header))
                    or sink.read(max(0, sink.size - 2), 2) != b'\r\n'):
                raise SidecarOutputError()
            data = encoded_row
        else:
            data = b'\xef\xbb\xbf' + encoded_header + encoded_row
        sink.write(data)
        ok = True
    except Exception:
        ok = False
    finally:
        if sink is not None:
            ok = sink.close() and ok
    return ok

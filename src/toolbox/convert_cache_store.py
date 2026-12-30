"""Conversion-cache transactions on a pinned, local Windows directory.

This storage entry is deliberately separate from legacy best-effort JSON writes.
Only fixed cache and recording-toolbox configuration documents use this entry;
credential stores are never opened. All pathname operations after the volume
root are relative to held native directory handles.
"""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import json
import math
import ntpath
import os
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass


_MAX_BYTES = 16 * 1024 * 1024
_MAX_NODES = 300000
_MAX_DEPTH = 48
_READ = 0x1
_WRITE = 0x2
_ADD_DIRECTORY = 0x4
_TRAVERSE = 0x20
_ATTRIBUTES = 0x80
_DELETE = 0x10000
_SYNC = 0x100000
_DIRECTORY = 0x10
_REPARSE = 0x400
_DIR_ACCESS = _TRAVERSE | _ATTRIBUTES | _SYNC
_FILE_ACCESS = _READ | _ATTRIBUTES | _SYNC
_DIR_SHARE = 0x3  # Permit ordinary I/O, never parent rename/deletion.
_CACHE_SHARE = 0x5  # Deny in-place writes; allow our atomic replacement.
_MISSING = {2, 3}
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_THREAD_LOCKS = {name: threading.Lock()
                 for name in ("cache.json", "config.json", "organize.json")}


class ConvertCacheError(RuntimeError):
    """The cache could not be safely read or committed."""

    def __init__(self):
        super().__init__("convert_cache_unavailable")


class ConvertCacheBusyError(ConvertCacheError):
    """Another cache transaction already holds its lifetime lock."""

    def __init__(self):
        RuntimeError.__init__(self, "convert_cache_busy")


class _DirectoryAccessDenied(Exception):
    pass


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort),
                ("maximum_length", ctypes.c_ushort),
                ("buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32),
                ("root_directory", ctypes.c_void_p),
                ("object_name", ctypes.POINTER(_UnicodeString)),
                ("attributes", ctypes.c_uint32),
                ("security_descriptor", ctypes.c_void_p),
                ("security_quality_of_service", ctypes.c_void_p)]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]


class _FileInfo(ctypes.Structure):
    _fields_ = [("attributes", ctypes.c_uint32),
                ("creation_time", ctypes.c_uint32 * 2),
                ("access_time", ctypes.c_uint32 * 2),
                ("write_time", ctypes.c_uint32 * 2),
                ("volume", ctypes.c_uint32),
                ("size_high", ctypes.c_uint32),
                ("size_low", ctypes.c_uint32),
                ("links", ctypes.c_uint32),
                ("index_high", ctypes.c_uint32),
                ("index_low", ctypes.c_uint32)]


class _RenameInfo(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint32),
                ("root_directory", ctypes.c_void_p),
                ("filename_length", ctypes.c_uint32),
                ("filename", ctypes.c_wchar * 1)]


class _DispositionInfo(ctypes.Structure):
    _fields_ = [("delete_file", ctypes.c_int)]


def _component(value):
    if (not isinstance(value, str) or not value or value in {".", ".."}
            or value.endswith((".", " "))
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '\\/:*?"<>|'
                   for ch in value)):
        return False
    stem = value.split(".", 1)[0].upper()
    if (stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
            or (len(stem) == 4 and stem[:3] in {"COM", "LPT"}
                and stem[3] in "123456789¹²³")):
        return False
    try:
        return len(value.encode("utf-16-le")) <= 510
    except UnicodeEncodeError:
        return False


def _local_path(value):
    path = os.fspath(value)
    if not isinstance(path, str):
        raise ConvertCacheError()
    path = path.replace("/", "\\")
    if (len(path) < 3 or path[1:3] != ":\\"
            or path[0] not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        raise ConvertCacheError()
    tail = path[3:]
    if tail.endswith("\\"):
        tail = tail[:-1]
    parts = tail.split("\\") if tail else []
    if not parts or len(parts) > 64 or any(not _component(part) for part in parts):
        raise ConvertCacheError()
    canonical = path[0].upper() + ":\\" + "\\".join(parts)
    if len(canonical.encode("utf-16-le")) > 30000:
        raise ConvertCacheError()
    return canonical, parts


class _WindowsApi:
    def __init__(self):
        if os.name != "nt":
            raise ConvertCacheError()
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        native = ctypes.WinDLL("ntdll", use_last_error=True)
        self._create = native.NtCreateFile
        self._create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
                                 ctypes.POINTER(_ObjectAttributes),
                                 ctypes.POINTER(_IoStatus), ctypes.c_void_p,
                                 ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        self._create.restype = ctypes.c_int32
        self._set = native.NtSetInformationFile
        self._set.argtypes = [ctypes.c_void_p, ctypes.POINTER(_IoStatus),
                              ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
        self._set.restype = ctypes.c_int32
        self._dos = native.RtlNtStatusToDosError
        self._dos.argtypes, self._dos.restype = [ctypes.c_int32], ctypes.c_uint32
        self._query_dos = kernel.QueryDosDeviceW
        self._query_dos.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        self._query_dos.restype = ctypes.c_uint32
        self._drive_type = kernel.GetDriveTypeW
        self._drive_type.argtypes, self._drive_type.restype = [ctypes.c_wchar_p], ctypes.c_uint32
        self._info = kernel.GetFileInformationByHandle
        self._info.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FileInfo)]
        self._info.restype = ctypes.c_int
        self._type = kernel.GetFileType
        self._type.argtypes, self._type.restype = [ctypes.c_void_p], ctypes.c_uint32
        self._final = kernel.GetFinalPathNameByHandleW
        self._final.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
        self._final.restype = ctypes.c_uint32
        self._volume = kernel.GetVolumeInformationByHandleW
        self._volume.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p, ctypes.c_uint32]
        self._volume.restype = ctypes.c_int
        self._read = kernel.ReadFile
        self._read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                               ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        self._read.restype = ctypes.c_int
        self._write = kernel.WriteFile
        self._write.argtypes = self._read.argtypes
        self._write.restype = ctypes.c_int
        self._seek = kernel.SetFilePointerEx
        self._seek.argtypes = [ctypes.c_void_p, ctypes.c_longlong,
                               ctypes.POINTER(ctypes.c_longlong), ctypes.c_uint32]
        self._seek.restype = ctypes.c_int
        self._flush = kernel.FlushFileBuffers
        self._flush.argtypes, self._flush.restype = [ctypes.c_void_p], ctypes.c_int
        self._disposition = kernel.SetFileInformationByHandle
        self._disposition.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        self._disposition.restype = ctypes.c_int
        self._close = kernel.CloseHandle
        self._close.argtypes, self._close.restype = [ctypes.c_void_p], ctypes.c_int

    def mapped_volume(self, drive):
        if self._drive_type(drive + "\\") != 3:
            raise ConvertCacheError()
        buffer = ctypes.create_unicode_buffer(32768)
        size = self._query_dos(drive, buffer, len(buffer))
        if not size:
            raise ctypes.WinError(ctypes.get_last_error())
        mappings = [part for part in buffer[:size].split("\0") if part]
        if len(mappings) != 1 or not re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+", mappings[0]):
            raise ConvertCacheError()
        return mappings[0]

    def open(self, parent, name, *, directory, access, share, disposition=1):
        encoded = name.encode("utf-16-le")
        buffer = ctypes.create_unicode_buffer(name)
        unicode_name = _UnicodeString(len(encoded), len(encoded) + 2,
                                      ctypes.cast(buffer, ctypes.c_void_p))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                       ctypes.pointer(unicode_name), 0x1040, None, None)
        status_block, handle = _IoStatus(), ctypes.c_void_p()
        options = 0x20 | 0x200000 | (0x1 if directory else 0x40)
        status = self._create(ctypes.byref(handle), access, ctypes.byref(attributes),
                              ctypes.byref(status_block), None, 0x80, share,
                              disposition, options, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise ConvertCacheError()
        return handle.value

    def info(self, handle, *, directory):
        info = self.raw_info(handle)
        if (self._type(handle) != 1 or info.attributes & _REPARSE
                or bool(info.attributes & _DIRECTORY) != directory
                or (not directory and info.links != 1)):
            raise ConvertCacheError()
        return info

    def raw_info(self, handle):
        info = _FileInfo()
        if not self._info(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info

    @staticmethod
    def identity(info):
        return info.volume, (info.index_high << 32) | info.index_low

    def final(self, handle, native=False):
        buffer = ctypes.create_unicode_buffer(32768)
        size = self._final(handle, buffer, len(buffer), 2 if native else 0)
        if not 0 < size < len(buffer):
            raise ConvertCacheError()
        return buffer.value.rstrip("\\").casefold()

    def verify_paths(self, handle, dos_path, native_path):
        if (self.final(handle) != ("\\\\?\\" + dos_path).rstrip("\\").casefold()
                or self.final(handle, True) != native_path.rstrip("\\").casefold()):
            raise ConvertCacheError()

    def ntfs(self, handle):
        fs = ctypes.create_unicode_buffer(64)
        serial, maximum, flags = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_uint32()
        if not self._volume(handle, None, 0, ctypes.byref(serial), ctypes.byref(maximum),
                            ctypes.byref(flags), fs, len(fs)) or fs.value.upper() != "NTFS":
            raise ConvertCacheError()

    def read(self, handle):
        before = self.info(handle, directory=False)
        size = (before.size_high << 32) | before.size_low
        if size > _MAX_BYTES:
            raise ConvertCacheError()
        if not self._seek(handle, 0, None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        result, remaining = [], size
        while remaining:
            amount = min(remaining, 1024 * 1024)
            buffer, count = ctypes.create_string_buffer(amount), ctypes.c_uint32()
            if not self._read(handle, buffer, amount, ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not 0 < count.value <= amount:
                raise ConvertCacheError()
            result.append(buffer.raw[:count.value])
            remaining -= count.value
        after = self.info(handle, directory=False)
        if ((after.size_high << 32) | after.size_low) != size:
            raise ConvertCacheError()
        return b"".join(result)

    def write(self, handle, data):
        view = memoryview(data)
        while view:
            self.info(handle, directory=False)
            part = bytes(view[:1024 * 1024])
            buffer, count = ctypes.create_string_buffer(part), ctypes.c_uint32()
            if not self._write(handle, buffer, len(part), ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not 0 < count.value <= len(part):
                raise ConvertCacheError()
            self.info(handle, directory=False)
            view = view[count.value:]

    def flush(self, handle):
        if not self._flush(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def replace(self, handle, directory, name, *, replace_existing=True):
        encoded = name.encode("utf-16-le")
        offset = _RenameInfo.filename.offset
        buffer = ctypes.create_string_buffer(max(ctypes.sizeof(_RenameInfo), offset + len(encoded)))
        info = _RenameInfo.from_buffer(buffer)
        info.flags = 3 if replace_existing else 2
        info.root_directory, info.filename_length = directory, len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        status_block = _IoStatus()
        # Native FileRenameInformationEx supports a held RootDirectory.
        # POSIX replacement keeps the old read handle valid through commit.
        # Unsupported Windows/filesystems fail; no close-and-path-write fallback.
        status = self._set(handle, ctypes.byref(status_block), buffer, offset + len(encoded), 65)
        if status < 0:
            raise ctypes.WinError(self._dos(status))

    def delete(self, handle):
        info = _DispositionInfo(1)
        if not self._disposition(handle, 4, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self, handle):
        if not self._close(handle):
            raise ctypes.WinError(ctypes.get_last_error())


class _PinnedDirectory:
    def __init__(self, api, path):
        self.api = api
        self.path, self.parts = _local_path(path)
        self.native = ""
        self.handles = []
        self.volume = None

    @property
    def handle(self):
        return self.handles[-1]

    def _check(self, handle, index):
        info = self.api.info(handle, directory=True)
        if self.volume is not None and info.volume != self.volume:
            raise ConvertCacheError()
        dos = self.path[:3] + "\\".join(self.parts[:index])
        native = self.native + "\\" + "\\".join(self.parts[:index])
        self.api.verify_paths(handle, dos, native)
        return info

    def _open(self, parent, name, *, access=_DIR_ACCESS, disposition=1):
        try:
            return self.api.open(parent, name, directory=True, access=access,
                                  share=_DIR_SHARE, disposition=disposition)
        except OSError as exc:
            # Fallback is permitted only for native directory access denial.
            # Metadata/identity/close failures must never choose another store.
            if exc.winerror == 5:
                raise _DirectoryAccessDenied() from None
            raise

    def _permission_handle(self, index, permission):
        parent = self.handles[index - 1] if index else None
        name = self.parts[index - 1] if index else self.native + "\\"
        handle = self._open(parent, name, access=_DIR_ACCESS | permission)
        try:
            if self.api.identity(self._check(handle, index)) != self.api.identity(
                    self.api.info(self.handles[index], directory=True)):
                raise ConvertCacheError()
            return handle
        except BaseException:
            self.api.close(handle)
            raise

    def open(self, *, create=True, writable=True):
        self.native = self.api.mapped_volume(self.path[:2])
        root = self._open(None, self.native + "\\")
        self.handles.append(root)
        self.volume = self._check(root, 0).volume
        self.api.ntfs(root)
        for index, name in enumerate(self.parts):
            try:
                handle = self._open(self.handle, name)
            except OSError as exc:
                if exc.winerror not in _MISSING or not create:
                    raise
                permission = self._permission_handle(index, _ADD_DIRECTORY)
                try:
                    try:
                        handle = self._open(permission, name, disposition=2)
                    except OSError as create_error:
                        if create_error.winerror != 183:
                            raise
                        handle = self._open(self.handle, name)
                finally:
                    self.api.close(permission)
            self.handles.append(handle)
            self._check(handle, index + 1)
        if writable:
            permission = self._permission_handle(len(self.parts), _WRITE)
            self.api.close(permission)
        return self

    def file(self, name, *, access=_FILE_ACCESS, share=_CACHE_SHARE, disposition=1):
        if not _component(name):
            raise ConvertCacheError()
        handle = self.api.open(self.handle, name, directory=False, access=access,
                               share=share, disposition=disposition)
        try:
            info = self.api.info(handle, directory=False)
            if info.volume != self.volume:
                raise ConvertCacheError()
            self.api.verify_paths(handle, ntpath.join(self.path, name), self.native +
                                   "\\" + "\\".join(self.parts + [name]))
            return handle
        except BaseException:
            try:
                if disposition == 2:
                    cleanup = self.deleter(name, self.api.identity(self.api.raw_info(handle)),
                                           allow_owned_links=True)
                    try:
                        self.api.delete(cleanup)
                    finally:
                        self.api.close(cleanup)
            finally:
                self.api.close(handle)
            raise

    def deleter(self, name, identity, *, allow_owned_links=False):
        """Open DELETE separately; persistent writers must permit legacy reads.

        A cleanup-only handle may remove the opened link of our freshly created
        object even when an untrusted second hardlink was detected. Identity and
        no-follow checks still prevent deleting a replacement object by name.
        """
        handle = self.api.open(self.handle, name, directory=False,
                               access=_DELETE | _ATTRIBUTES | _SYNC, share=7)
        try:
            info = (self.api.raw_info(handle) if allow_owned_links
                    else self.api.info(handle, directory=False))
            if (self.api.identity(info) != identity or info.attributes & (_REPARSE | _DIRECTORY)
                    or info.volume != self.volume or self.api._type(handle) != 1):
                raise ConvertCacheError()
            self.api.verify_paths(handle, ntpath.join(self.path, name), self.native +
                                   "\\" + "\\".join(self.parts + [name]))
            return handle
        except BaseException:
            self.api.close(handle)
            raise

    def close(self):
        errors, remaining = [], []
        for handle in reversed(self.handles):
            try:
                self.api.close(handle)
            except Exception as exc:
                errors.append(exc)
                remaining.append(handle)
        self.handles = list(reversed(remaining))
        if errors:
            raise ConvertCacheError()


def _validate(value):
    pending, count, byte_budget = [(value, 0)], 0, 0

    def string_bytes(item):
        if len(item) > _MAX_BYTES:
            raise ConvertCacheError()
        try:
            return len(item.encode("utf-8"))
        except UnicodeEncodeError:
            raise ConvertCacheError() from None

    while pending:
        item, depth = pending.pop()
        count += 1
        if count > _MAX_NODES or depth > _MAX_DEPTH:
            raise ConvertCacheError()
        kind = type(item)
        if kind is dict:
            if len(item) + len(pending) + count > _MAX_NODES:
                raise ConvertCacheError()
            for key in item:
                if type(key) is not str:
                    raise ConvertCacheError()
                byte_budget += string_bytes(key) + 3
            pending.extend((child, depth + 1) for child in item.values())
        elif kind is list:
            if len(item) + len(pending) + count > _MAX_NODES:
                raise ConvertCacheError()
            pending.extend((child, depth + 1) for child in item)
        elif kind is str:
            byte_budget += string_bytes(item) + 2
        elif kind is float:
            if not math.isfinite(item):
                raise ConvertCacheError()
        elif kind is int:
            if item.bit_length() > 14000:
                raise ConvertCacheError()
        elif kind not in {str, int, bool, type(None)}:
            raise ConvertCacheError()
        byte_budget += 1
        if byte_budget > _MAX_BYTES:
            raise ConvertCacheError()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConvertCacheError()
        result[key] = value
    return result


def _decode(data, *, cache=True):
    if len(data) > _MAX_BYTES:
        raise ConvertCacheError()
    document = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _value: (_ for _ in ()).throw(ConvertCacheError()))
    if (type(document) is not dict
            or (cache and type(document.get("convert_cache", {})) is not dict)):
        raise ConvertCacheError()
    _validate(document)
    return document


class _CacheSession:
    def __init__(self, directory, *, filename="cache.json", lock_name=".convert-cache.lock"):
        self.directory, self.api = directory, directory.api
        self._filename, self._lock_name = filename, lock_name
        self._lock_handle = None
        self._cache_handle = None
        self._document = None
        self._identity = None
        self._closed = False
        self._allow_missing = False

    def _check_name(self, name, expected):
        handle = self.directory.file(name, access=_ATTRIBUTES | _SYNC, share=7)
        try:
            if self.api.identity(self.api.info(handle, directory=False)) != expected:
                raise ConvertCacheError()
        finally:
            self.api.close(handle)

    def _check_current(self):
        if self._closed or self._cache_handle is None and not self._allow_missing:
            raise ConvertCacheError()
        self.api.info(self._lock_handle, directory=False)
        if self._cache_handle is None:
            try:
                handle = self.directory.file(self._filename, access=_ATTRIBUTES | _SYNC, share=7)
            except OSError as exc:
                if exc.winerror in _MISSING:
                    return
                raise
            self.api.close(handle)
            raise ConvertCacheError()
        self._check_name(self._filename, self._identity)
        if self.api.identity(self.api.info(self._cache_handle, directory=False)) != self._identity:
            raise ConvertCacheError()

    def open(self, *, create_missing=True):
        if type(create_missing) is not bool:
            raise ConvertCacheError()
        self._allow_missing = not create_missing
        try:
            self._lock_handle = self.directory.file(self._lock_name,
                access=_FILE_ACCESS | _WRITE, share=0, disposition=3)
        except OSError as exc:
            if exc.winerror in {32, 33}:
                raise ConvertCacheBusyError() from None
            raise
        try:
            self._cache_handle = self.directory.file(self._filename)
        except OSError as exc:
            if exc.winerror not in _MISSING:
                raise
            if not create_missing:
                self._document = {}
                self._check_current()
                return self
            created = cleanup = None
            try:
                created = self.directory.file(self._filename,
                    access=_FILE_ACCESS | _WRITE, disposition=2)
                cleanup = self.directory.deleter(self._filename,
                    self.api.identity(self.api.info(created, directory=False)))
                self.api.write(created, b"{}\n")
                self.api.flush(created)
                self.api.info(created, directory=False)
                self._cache_handle, created = created, None
            except OSError as create_error:
                if create_error.winerror != 183:
                    raise
                self._cache_handle = self.directory.file(self._filename)
            finally:
                try:
                    if created is not None and cleanup is not None:
                        self.api.delete(cleanup)
                finally:
                    try:
                        if cleanup is not None:
                            self.api.close(cleanup)
                    finally:
                        if created is not None:
                            self.api.close(created)
        self._identity = self.api.identity(self.api.info(self._cache_handle, directory=False))
        self._document = _decode(self.api.read(self._cache_handle), cache=self._filename == "cache.json")
        self._check_current()
        return self

    def load(self):
        try:
            self._check_current()
            return copy.deepcopy(self._document.get("convert_cache", {}))
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None

    def save(self, cache):
        try:
            self._save(cache)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None

    def _save(self, cache):
        if type(cache) is not dict:
            raise ConvertCacheError()
        _validate(cache)
        self._check_current()
        document = copy.deepcopy(self._document)
        document["convert_cache"] = copy.deepcopy(cache)
        self._save_document(document)

    def _save_document(self, document):
        self._check_current()
        if type(document) is not dict:
            raise ConvertCacheError()
        _validate(document)
        data = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if len(data) > _MAX_BYTES:
            raise ConvertCacheError()
        staged, deleter, committed = None, None, False
        try:
            name = ".convert-cache-" + uuid.uuid4().hex + ".tmp"
            staged = self.directory.file(name, access=_FILE_ACCESS | _WRITE, disposition=2)
            identity = self.api.identity(self.api.info(staged, directory=False))
            deleter = self.directory.deleter(name, identity)
            self.api.write(staged, data)
            self.api.flush(staged)
            self.api.info(staged, directory=False)
            if self.api.read(staged) != data:
                raise ConvertCacheError()
            self._check_current()
            self.api.info(staged, directory=False)
            if self._identity is None:
                self.api.replace(deleter, self.directory.handle, self._filename, replace_existing=False)
            else:
                self.api.replace(deleter, self.directory.handle, self._filename)
            committed = True
            self._check_name(self._filename, identity)
            if self.api.read(staged) != data:
                raise ConvertCacheError()
            verified = _decode(data, cache=self._filename == "cache.json")
            self.api.close(deleter)
            deleter = None
            old, self._cache_handle = self._cache_handle, staged
            staged = None
            self._identity, self._document = identity, verified
            if old is not None:
                self.api.close(old)
            self._check_current()
        finally:
            if staged is not None:
                try:
                    if not committed and deleter is not None:
                        self.api.delete(deleter)
                finally:
                    try:
                        if deleter is not None:
                            self.api.close(deleter)
                    finally:
                        self.api.close(staged)

    def close(self):
        self._closed = True
        failed = False
        for name in ("_cache_handle", "_lock_handle"):
            handle = getattr(self, name)
            if handle is not None:
                try:
                    self.api.close(handle)
                    setattr(self, name, None)
                except Exception:
                    failed = True
        if failed:
            raise ConvertCacheError()


@contextmanager
def _open_document_transaction(primary, fallback, *, filename, lock_name, create_missing=True):
    """Yield load/save with nonblocking thread and process lifetime locks.

    The owner supplies both lexical locations. Only explicit installation-
    directory access denial selects fallback; leaf, lock, JSON and unknown
    failures reject. Successful saves are byte-verified native replacements.
    """
    if (filename, lock_name) not in {
            ("cache.json", ".convert-cache.lock"),
            ("config.json", ".subtitle-settings.lock"),
            ("organize.json", ".organize-settings.lock")}:
        raise ConvertCacheError()
    if type(create_missing) is not bool:
        raise ConvertCacheError()
    thread_lock = _THREAD_LOCKS[filename]
    if not thread_lock.acquire(blocking=False):
        raise ConvertCacheBusyError()
    directory = session = None
    try:
        try:
            api = _WindowsApi()
            directory = _PinnedDirectory(api, primary)
            try:
                directory.open(create=create_missing)
            except _DirectoryAccessDenied:
                directory.close()
                directory = _PinnedDirectory(api, fallback)
                directory.open(create=create_missing)
            session = _CacheSession(directory, filename=filename, lock_name=lock_name)
            session.open(create_missing=create_missing)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        # The caller owns exceptions raised inside its business operation.
        # In particular, task cancellation must retain its original class.
        yield session
    finally:
        failed = False
        try:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    failed = True
            if directory is not None:
                try:
                    directory.close()
                except Exception:
                    failed = True
        finally:
            thread_lock.release()
        if failed:
            raise ConvertCacheError()


@contextmanager
def open_convert_cache_transaction(primary, fallback):
    """Fixed cache target; clients hold the transaction for the whole batch."""
    with _open_document_transaction(primary, fallback, filename="cache.json",
                                     lock_name=".convert-cache.lock") as session:
        yield session


def save_subtitle_settings(primary, fallback, formats, same_dir, date_folder):
    """Patch only the three subtitle settings in the fixed config document."""
    allowed = {"text", "timed_text", "lrc", "ass", "srt"}
    if (type(formats) is not list or not 1 <= len(formats) <= len(allowed)
            or any(type(value) is not str or value not in allowed for value in formats)
            or len(set(formats)) != len(formats)
            or type(same_dir) is not bool or type(date_folder) is not bool):
        raise ValueError("invalid_subtitle_settings")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        document["subtitle_formats"] = list(formats)
        document["convert"] = dict(convert, subtitle_use_same_dir=same_dir,
                                    subtitle_use_date_folder=date_folder)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None


@dataclass(frozen=True)
class RenamePreviewDefaults:
    """config.json / rename.preview_defaults 的可选字段，旧配置无需迁移。"""

    portrait: str = "聊天"
    landscape: str = "游戏"
    edge_min: int = 2
    edge_max: int = 10
    center_range: int = 10
    MAX_SECONDS = 600

    def __post_init__(self):
        for name in (self.portrait, self.landscape):
            if type(name) is not str or len(name) > 120 or (name and not _component(name)):
                raise ValueError("invalid_rename_defaults")
        if (any(type(v) is not int or not 0 <= v <= self.MAX_SECONDS
                for v in (self.edge_min, self.edge_max, self.center_range))
                or self.edge_min > self.edge_max):
            raise ValueError("invalid_rename_defaults")


def _rename_patch(patch):
    allowed = {"account_list", "live_types", "platform_list", "video_suffix", "preview_defaults",
               "subtitle_match_threshold", "extra_info", "append_extra_info",
               "default_account", "default_platform"}
    if type(patch) is not dict or not patch or set(patch) - allowed:
        raise ValueError("invalid_rename_settings")
    for key, value in patch.items():
        if key in {"account_list", "live_types", "platform_list"}:
            minimum = 0 if key == "live_types" else 1
            if (type(value) is not list or not minimum <= len(value) <= 128
                    or any(type(item) is not str or len(item) > 120
                           or not _component(item) for item in value)
                    or len({item.casefold() for item in value}) != len(value)):
                raise ValueError("invalid_rename_settings")
        elif key in {"default_account", "default_platform"}:
            if type(value) is not str or len(value) > 120 or (value and not _component(value)):
                raise ValueError("invalid_rename_defaults")
        elif key == "preview_defaults":
            if type(value) is not dict or value.keys() != RenamePreviewDefaults.__dataclass_fields__.keys():
                raise ValueError("invalid_rename_defaults")
            RenamePreviewDefaults(**value)
        elif key == "video_suffix":
            if type(value) is not str or not re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", value):
                raise ValueError("invalid_rename_settings")
        elif key == "subtitle_match_threshold":
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or not 0 <= value <= 1):
                raise ValueError("invalid_rename_settings")
        elif key == "extra_info":
            if type(value) is not str or "\0" in value:
                raise ValueError("invalid_rename_settings")
            try:
                if len(value.encode("utf-8")) > 8192:
                    raise ValueError("invalid_rename_settings")
            except UnicodeError:
                raise ValueError("invalid_rename_settings") from None
        elif type(value) is not bool:
            raise ValueError("invalid_rename_settings")
    return copy.deepcopy(patch)


def save_rename_settings(primary, fallback, patch, *, default_live_types=None,
                         default_accounts=None, default_platforms=None):
    """Patch only public naming fields under the shared config-document lock."""
    patch = _rename_patch(patch)
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        rename = document.get("rename", {})
        if type(rename) is not dict:
            raise ConvertCacheError()
        for key, field, fallback_list in (("default_account", "account_list", default_accounts),
                                          ("default_platform", "platform_list", default_platforms)):
            if key in patch:
                choices = patch.get(field, rename.get(field, fallback_list))
                if type(choices) is not list or patch[key] not in (choices or [""]):
                    raise ValueError("invalid_rename_defaults")
        if "preview_defaults" in patch:
            types = patch.get("live_types", rename.get("live_types", default_live_types))
            defaults = patch["preview_defaults"]
            names = defaults["portrait"], defaults["landscape"]
            if type(types) is not list or any(name and name not in types for name in names):
                raise ValueError("invalid_rename_defaults")
        document["rename"] = dict(rename, **patch)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return copy.deepcopy(document["rename"])


def _launcher_items(items):
    allowed = {"name", "path", "icon", "type", "linked"}
    if type(items) is not list or len(items) > 128:
        raise ValueError("invalid_launcher_settings")
    for item in items:
        if type(item) is not dict or set(item) - allowed:
            raise ValueError("invalid_launcher_settings")
        if item.get("type", "") not in ("", "app", "link"):
            raise ValueError("invalid_launcher_settings")
        for key, value in item.items():
            if key == "linked":
                if type(value) is not bool:
                    raise ValueError("invalid_launcher_settings")
            elif (type(value) is not str or len(value) > {"name":256,"type":16,"path":4096,"icon":4096}[key]
                  or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                         for char in value)):
                raise ValueError("invalid_launcher_settings")
    data = json.dumps(items, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > 1024 * 1024:
        raise ValueError("invalid_launcher_settings")
    return copy.deepcopy(items), hashlib.sha256(data).hexdigest()


def save_config_preserving_tcdoc_scope(primary, fallback, document):
    """Save a public settings candidate while preserving current table authority.

    Generic settings snapshots can never grant, revoke, or replay this field.
    The current value is copied under the same lock as the dedicated CAS owner;
    every other candidate value retains the legacy caller's intended value.
    """
    if type(document) is not dict:
        raise ConvertCacheError()
    candidate = copy.deepcopy(document)
    if type(candidate.get("convert", {})) is not dict:
        raise ConvertCacheError()
    try:
        with _open_document_transaction(primary, fallback, filename="config.json",
                lock_name=".subtitle-settings.lock", create_missing=False) as session:
            current_convert = session._document.get("convert", {})
            if type(current_convert) is not dict:
                raise ConvertCacheError()
            convert = copy.deepcopy(candidate.get("convert", {}))
            if "tcdoc_sync_tabs" in current_convert:
                convert["tcdoc_sync_tabs"] = copy.deepcopy(current_convert["tcdoc_sync_tabs"])
            else:
                convert.pop("tcdoc_sync_tabs", None)
            if "convert" in candidate or convert:
                candidate["convert"] = convert
            if candidate != session._document:
                session._save_document(candidate)
            if session._document != candidate:
                raise ConvertCacheError()
    except ConvertCacheError:
        raise
    except Exception:
        raise ConvertCacheError() from None


def save_tcdoc_table_selection(primary, fallback, doc_key, tabs, expected_revision):
    """CAS only convert.tcdoc_sync_tabs[doc_key] under the existing owner lock.

    The explicit stable-ID value is the single selection for both sync and
    write authorization. Other documents and settings are preserved verbatim.
    """
    from .tcdoc import table_scope

    desired_value = table_scope.normalize_selection(tabs)
    # Validate document identity before touching any configuration path.
    table_scope.read_selection(doc_key, settings={})
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise table_scope.TableScopeError("缺少有效的子表选择版本，请重新打开后保存")
    try:
        with _open_document_transaction(primary, fallback, filename="config.json",
                lock_name=".subtitle-settings.lock", create_missing=False) as session:
            if session._identity is None:
                raise ConvertCacheError()
            document = copy.deepcopy(session._document)
            convert = document.get("convert", {})
            if type(convert) is not dict:
                raise ConvertCacheError()
            before = table_scope.read_selection(doc_key, settings=convert)
            if before["revision"] != expected_revision:
                raise table_scope.TableScopeError("子表选择已在其它窗口修改，请重新打开后保存")
            mapping = copy.deepcopy(convert.get("tcdoc_sync_tabs", {}))
            mapping[doc_key] = desired_value
            document["convert"] = dict(convert, tcdoc_sync_tabs=mapping)
            desired = table_scope.read_selection(doc_key, settings=document["convert"])
            if document != session._document:
                session._save_document(document)
            observed = table_scope.read_selection(
                doc_key, settings=session._document.get("convert", {}))
            if observed != desired:
                raise ConvertCacheError()
            return observed
    except (table_scope.TableScopeError, ConvertCacheError):
        raise
    except Exception:
        raise ConvertCacheError() from None


def save_launcher_settings(primary, fallback, items, expected_revision):
    items, _ = _launcher_items(items)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_launcher_revision")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        _, revision = _launcher_items(convert.get("launcher_items", []))
        if revision != expected_revision:
            raise ValueError("launcher_settings_changed")
        document["convert"] = dict(convert, launcher_items=items)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return copy.deepcopy(items)


_BOOKMARK_ICON_RE = re.compile(
    r"data:image/(?:png|jpeg|webp|gif|bmp|x-icon|vnd\.microsoft\.icon);base64,[A-Za-z0-9+/]+={0,2}")
_BOOKMARK_STATE_KEYS = {"version", "root_name", "source", "imported_at", "items"}
_BOOKMARK_FOLDER_KEYS = {"kind", "name", "children"}
_BOOKMARK_LINK_KEYS = {"kind", "name", "url", "icon"}


def _bookmark_text(value, limit, *, allow_empty=False):
    if type(value) is not str or len(value) > limit:
        raise ValueError("invalid_launcher_bookmarks")
    if not allow_empty and not value.strip():
        raise ValueError("invalid_launcher_bookmarks")
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
           for char in value):
        raise ValueError("invalid_launcher_bookmarks")
    return value


def _bookmark_url(value):
    from urllib.parse import urlsplit
    value = _bookmark_text(value, 4096)
    if any(ord(char) <= 32 for char in value):
        raise ValueError("invalid_launcher_bookmarks")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise ValueError("invalid_launcher_bookmarks") from None
    if (parts.scheme.lower() not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None):
        raise ValueError("invalid_launcher_bookmarks")
    return value


def _launcher_bookmarks(state):
    """Strict schema check for convert.launcher_bookmarks; returns (state, revision).

    Empty ``{}`` is the registered default and normalizes to the empty tree.
    """
    if state == {}:
        state = {"version": 1, "root_name": "个人收藏", "source": "",
                 "imported_at": "", "items": []}
    if type(state) is not dict or set(state) != _BOOKMARK_STATE_KEYS:
        raise ValueError("invalid_launcher_bookmarks")
    if type(state["version"]) is not int or state["version"] != 1:
        raise ValueError("invalid_launcher_bookmarks")
    root_name = _bookmark_text(state["root_name"], 64)
    source = _bookmark_text(state["source"], 256, allow_empty=True)
    imported_at = _bookmark_text(state["imported_at"], 32, allow_empty=True)
    items = state["items"]
    count = 0

    def walk(nodes, depth):
        nonlocal count
        if type(nodes) is not list or depth > 12:
            raise ValueError("invalid_launcher_bookmarks")
        result = []
        for node in nodes:
            if type(node) is not dict:
                raise ValueError("invalid_launcher_bookmarks")
            count += 1
            if count > 5000:
                raise ValueError("invalid_launcher_bookmarks")
            kind = node.get("kind")
            if kind == "folder":
                if set(node) != _BOOKMARK_FOLDER_KEYS:
                    raise ValueError("invalid_launcher_bookmarks")
                name = _bookmark_text(node["name"], 256)
                children = node["children"]
                if type(children) is not list:
                    raise ValueError("invalid_launcher_bookmarks")
                result.append({"kind": "folder", "name": name,
                               "children": walk(children, depth + 1)})
            elif kind == "link":
                if set(node) != _BOOKMARK_LINK_KEYS:
                    raise ValueError("invalid_launcher_bookmarks")
                name = _bookmark_text(node["name"], 256, allow_empty=True)
                url = _bookmark_url(node["url"])
                icon = node["icon"]
                if type(icon) is not str:
                    raise ValueError("invalid_launcher_bookmarks")
                if icon:
                    if len(icon) > 128 * 1024 or _BOOKMARK_ICON_RE.fullmatch(icon) is None:
                        raise ValueError("invalid_launcher_bookmarks")
                    try:
                        raw = base64.b64decode(icon.split(",", 1)[1], validate=True)
                    except Exception:
                        raise ValueError("invalid_launcher_bookmarks") from None
                    if not raw or len(raw) > 512 * 1024:
                        raise ValueError("invalid_launcher_bookmarks")
                result.append({"kind": "link", "name": name, "url": url, "icon": icon})
            else:
                raise ValueError("invalid_launcher_bookmarks")
        return result

    normalized_items = walk(items, 1)
    normalized = {"version": 1, "root_name": root_name, "source": source,
                  "imported_at": imported_at, "items": normalized_items}
    data = json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("invalid_launcher_bookmarks")
    return copy.deepcopy(normalized), hashlib.sha256(data).hexdigest()


def save_launcher_bookmarks(primary, fallback, bookmarks, expected_revision):
    """Replace only convert.launcher_bookmarks under an optimistic revision check."""
    state, _ = _launcher_bookmarks(bookmarks)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_launcher_bookmark_revision")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        _, revision = _launcher_bookmarks(convert.get("launcher_bookmarks", {}))
        if revision != expected_revision:
            raise ValueError("launcher_bookmarks_changed")
        document["convert"] = dict(convert, launcher_bookmarks=state)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return copy.deepcopy(state)


def migrate_launcher_links(primary, fallback, bookmarks, bookmarks_revision,
                           items, items_revision):
    """Atomically move legacy launcher link items into bookmarks root.

    Both keys are validated and CAS-checked in one locked document save so a
    link is never dropped from launcher_items without landing in bookmarks.
    Returns (bookmarks, bookmarks_revision, items, items_revision).
    """
    state, _ = _launcher_bookmarks(bookmarks)
    items, _ = _launcher_items(items)
    for value, error in ((bookmarks_revision, "invalid_launcher_bookmark_revision"),
                         (items_revision, "invalid_launcher_revision")):
        if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError(error)
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        _, current_bookmarks_revision = _launcher_bookmarks(
            convert.get("launcher_bookmarks", {}))
        if current_bookmarks_revision != bookmarks_revision:
            raise ValueError("launcher_bookmarks_changed")
        _, current_items_revision = _launcher_items(convert.get("launcher_items", []))
        if current_items_revision != items_revision:
            raise ValueError("launcher_settings_changed")
        document["convert"] = dict(convert, launcher_bookmarks=state,
                                   launcher_items=items)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        _, state_revision = _launcher_bookmarks(state)
        _, new_items_revision = _launcher_items(items)
        return (copy.deepcopy(state), state_revision,
                copy.deepcopy(items), new_items_revision)


def save_audio_settings(primary, fallback, patch):
    booleans = {"asr_enabled", "asr_skip_existing", "asr_output_txt", "asr_delete_audio"}
    enums = {"asr_engine": {"bijian", "jianying", "local", "whisper_api"},
             "asr_local_model": {"tiny", "base", "small", "medium", "large-v3"},
             "audio_extract_mode": {"first", "all"}}
    allowed = booleans | set(enums) | {"asr_language", "asr_chunk_minutes", "asr_concurrency"}
    if type(patch) is not dict or not patch or set(patch) - allowed:
        raise ValueError("invalid_audio_settings")
    for key, value in patch.items():
        if key in booleans:
            valid = type(value) is bool
        elif key in enums:
            valid = type(value) is str and value in enums[key]
        elif key == "asr_language":
            valid = (type(value) is str and len(value) <= 16
                     and (value == "auto" or re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", value) is not None))
        elif key == "asr_chunk_minutes":
            valid = type(value) in (int, float) and math.isfinite(value) and 0.5 <= value <= 60
        else:
            valid = type(value) is int and 1 <= value <= 5
        if not valid:
            raise ValueError("invalid_audio_settings")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        document["convert"] = dict(convert, **copy.deepcopy(patch))
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None


def save_memory_limit_settings(primary, fallback, limit_mb):
    """Patch one public runtime key under the existing native transaction owner."""
    if type(limit_mb) is not int or not 0 <= limit_mb <= 131072:
        raise ValueError("invalid_memory_limit")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        document["convert"] = dict(convert, memory_limit_mb=limit_mb)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return limit_mb


def save_page_lifecycle_settings(primary, fallback, limit_mb, unload_minutes, unload_on_pressure):
    """Patch memory and idle-page unload keys in one native transaction."""
    if type(limit_mb) is not int or not 0 <= limit_mb <= 131072:
        raise ValueError("invalid_memory_limit")
    if type(unload_minutes) is not int or not 0 <= unload_minutes <= 1440:
        raise ValueError("invalid_page_unload_minutes")
    if type(unload_on_pressure) is not bool:
        raise ValueError("invalid_unload_on_pressure")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        document["convert"] = dict(
            convert, memory_limit_mb=limit_mb, page_unload_minutes=unload_minutes,
            unload_pages_on_memory_pressure=unload_on_pressure)
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return {"memory_limit_mb": limit_mb, "page_unload_minutes": unload_minutes,
                "unload_pages_on_memory_pressure": unload_on_pressure}


def save_organize_auto_upload(primary, fallback, enabled):
    """Change the fixed organize.json switch; never rewrite credential stores."""
    if type(enabled) is not bool:
        raise ValueError("invalid_auto_upload_setting")
    with _open_document_transaction(primary, fallback, filename="organize.json",
                                     lock_name=".organize-settings.lock") as session:
        document = copy.deepcopy(session._document)
        document["auto_upload"] = enabled
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None


@contextmanager
def _readonly_probe_fixed(directory_path, *, require_writable, filename, pin_name=False):
    """Read a fixed config.json snapshot without creating or probe-writing.

    This implements the configuration owner's existing selection protocol:
    only native primary-directory access denial yields None. Missing paths,
    unsafe leaves, sharing/metadata failures and malformed JSON all reject.
    """
    directory = handle = None
    denied = False
    try:
        try:
            api = _WindowsApi()
            directory = _PinnedDirectory(api, directory_path)
            try:
                directory.open(create=False, writable=require_writable)
            except _DirectoryAccessDenied:
                if not require_writable:
                    raise ConvertCacheError() from None
                directory.close()
                directory = None
                denied = True
            if not denied:
                handle = directory.file(filename, share=1 if pin_name else _CACHE_SHARE)
                identity = api.identity(api.info(handle, directory=False))
                document = _decode(api.read(handle), cache=False)
                check = directory.file(filename, access=_ATTRIBUTES | _SYNC, share=7)
                try:
                    if api.identity(api.info(check, directory=False)) != identity:
                        raise ConvertCacheError()
                finally:
                    api.close(check)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        yield None if denied else document
    finally:
        failed = False
        if handle is not None:
            try:
                api.close(handle)
            except Exception:
                failed = True
        if directory is not None:
            try:
                directory.close()
            except Exception:
                failed = True
        if failed:
            raise ConvertCacheError()


@contextmanager
def config_readonly_probe(directory_path, *, require_writable):
    with _readonly_probe_fixed(directory_path, require_writable=require_writable,
                                filename="config.json") as document:
        yield document


@contextmanager
def config_readonly_session_probe(directory_path, *, require_writable):
    """Keep config.json identity and bytes fixed for one read-only operation."""
    with _readonly_probe_fixed(directory_path, require_writable=require_writable,
                                filename="config.json", pin_name=True) as document:
        yield document


@contextmanager
def organize_readonly_probe(directory_path, *, require_writable):
    with _readonly_probe_fixed(directory_path, require_writable=require_writable,
                                filename="organize.json") as document:
        yield document


_UPLOAD_FIELDS = {"title", "desc", "tags", "tid", "creation_statement", "season",
                  "source", "cover", "date", "auto_publish", "platform", "threads"}
_UPLOAD_TEXT_LIMITS = {"title": 512, "desc": 4096, "tags": 1024, "season": 128,
                       "source": 2048, "cover": 16000}


def _upload_text(value, maximum, *, multiline=False):
    if (type(value) is not str or len(value) > maximum
            or any((ord(char) < 32 and not (multiline and char in "\n\r\t"))
                   or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF
                   for char in value)):
        raise ValueError("invalid_upload_template")
    return value


def _upload_name(name):
    _upload_text(name, 30)
    if not name or name.strip() != name:
        raise ValueError("invalid_upload_template_name")
    return name


def _upload_settings(settings):
    if type(settings) is not dict or set(settings) != _UPLOAD_FIELDS:
        raise ValueError("invalid_upload_template")
    for key, maximum in _UPLOAD_TEXT_LIMITS.items():
        _upload_text(settings[key], maximum, multiline=key == "desc")
    if (type(settings["date"]) is not str or settings["date"] != ""
            or type(settings["creation_statement"]) is not str
            or settings["creation_statement"] not in {"self", "repost", "none", "ai", "fiction", "promotion", "opinion"}
            or type(settings["platform"]) is not str or settings["platform"] not in {"抖子", "B站"}
            or type(settings["tid"]) is not int or not 0 <= settings["tid"] <= 10_000_000
            or type(settings["threads"]) is not int or not 1 <= settings["threads"] <= 8
            or type(settings["auto_publish"]) is not bool):
        raise ValueError("invalid_upload_template")
    return copy.deepcopy(settings)


def _upload_templates(document):
    if type(document) is not dict:
        raise ValueError("invalid_upload_templates")
    templates = document.get("upload_templates", {})
    active = document.get("active_upload_template", "")
    if (type(templates) is not dict or len(templates) > 64 or type(active) is not str
            or active and active not in templates):
        raise ValueError("invalid_upload_templates")
    if active:
        _upload_name(active)
    return {_upload_name(name): _upload_settings(value) for name, value in templates.items()}, active


def _upload_revision(config, organize, organize_exists):
    if type(config) is not dict or type(organize) is not dict or type(organize_exists) is not bool:
        raise ConvertCacheError()
    _validate(config)
    _validate(organize)
    encoded = json.dumps({"config": config, "organize": organize, "organize_exists": organize_exists},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _upload_read_document(directory, filename, *, missing=False):
    """Pin one fixed document; only absent optional organize means empty data."""
    if filename not in {"config.json", "organize.json"}:
        raise ConvertCacheError()
    handle = None
    try:
        try:
            handle = directory.file(filename, share=1)
        except OSError as exc:
            if missing and exc.winerror in _MISSING:
                return None, {}, False
            raise
        identity = directory.api.identity(directory.api.info(handle, directory=False))
        document = _decode(directory.api.read(handle), cache=False)
        check = directory.file(filename, access=_ATTRIBUTES | _SYNC, share=7)
        try:
            if directory.api.identity(directory.api.info(check, directory=False)) != identity:
                raise ConvertCacheError()
        finally:
            directory.api.close(check)
        result, handle = handle, None
        return result, document, True
    finally:
        if handle is not None:
            directory.api.close(handle)


@contextmanager
def upload_readonly_probe(directory_path, *, require_writable):
    """Pin config first and optional organize next in one selected directory."""
    directory, handles, denied = None, [], False
    try:
        try:
            api = _WindowsApi()
            directory = _PinnedDirectory(api, directory_path)
            try:
                directory.open(create=False, writable=require_writable)
            except _DirectoryAccessDenied:
                if not require_writable:
                    raise ConvertCacheError() from None
                directory.close()
                directory, denied = None, True
            if not denied:
                handle, config, _ = _upload_read_document(directory, "config.json")
                handles.append(handle)
                handle, organize, exists = _upload_read_document(directory, "organize.json", missing=True)
                if handle is not None:
                    handles.append(handle)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        yield None if denied else (config, organize, exists)
    finally:
        failed = False
        for handle in reversed(handles):
            try:
                api.close(handle)
            except Exception:
                failed = True
        if directory is not None:
            try:
                directory.close()
            except Exception:
                failed = True
        if failed:
            raise ConvertCacheError()


def save_upload_template_settings(primary, fallback, name, settings_or_none, expected_revision,
                                  *, validate_documents):
    """CAS only organize template keys while config remains natively pinned.

    The optional absent organize document is never seeded before validation.
    Its first publication is no-clobber, so an intervening external creator is
    preserved. Existing documents use the shared native atomic publication.
    """
    name = _upload_name(name)
    settings = None if settings_or_none is None else _upload_settings(settings_or_none)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_upload_revision")
    if not callable(validate_documents):
        raise ValueError("invalid_upload_context_validator")
    directory = session = config_handle = None
    thread_lock, acquired = _THREAD_LOCKS["organize.json"], False
    try:
        try:
            api = _WindowsApi()
            directory = _PinnedDirectory(api, primary)
            try:
                directory.open(create=False, writable=True)
            except _DirectoryAccessDenied:
                directory.close()
                directory = _PinnedDirectory(api, fallback)
                directory.open(create=False, writable=True)
            config_handle, config, _ = _upload_read_document(directory, "config.json")
            acquired = thread_lock.acquire(blocking=False)
            if not acquired:
                raise ConvertCacheBusyError()
            session = _CacheSession(directory, filename="organize.json", lock_name=".organize-settings.lock")
            session.open(create_missing=False)
            document = copy.deepcopy(session._document)
            exists = session._cache_handle is not None
            if _upload_revision(config, document, exists) != expected_revision:
                raise ValueError("upload_settings_changed")
            validate_documents(config, document, exists)
            templates, active = _upload_templates(document)
            if settings is None:
                if name not in templates:
                    raise ValueError("upload_template_missing")
                del templates[name]
                if active == name:
                    active = next(iter(templates), "")
            else:
                if name not in templates and len(templates) >= 64:
                    raise ValueError("upload_template_limit")
                templates[name], active = settings, name
            document["upload_templates"], document["active_upload_template"] = templates, active
            session._save_document(document)
            # Return exactly the read-back document that survived native identity
            # and byte verification; the public owner reduces it to its DTO.
            return copy.deepcopy(config), copy.deepcopy(session._document), True
        except (ConvertCacheError, ValueError):
            raise
        except Exception:
            raise ConvertCacheError() from None
    finally:
        failed = False
        if session is not None:
            try:
                session.close()
            except Exception:
                failed = True
        if config_handle is not None:
            try:
                api.close(config_handle)
            except Exception:
                failed = True
        if directory is not None:
            try:
                directory.close()
            except Exception:
                failed = True
        if acquired:
            thread_lock.release()
        if failed:
            raise ConvertCacheError()


def save_dashboard_watch_settings(primary, fallback, selection, expected_revision):
    """CAS the complete config document, changing one existing dashboard key."""
    if selection is not None:
        if (type(selection) is not list or len(selection) > 500
                or any(type(key) is not str or not key or len(key) > 4096
                       or any(ord(char) < 32 or ord(char) == 127
                              or 0xD800 <= ord(char) <= 0xDFFF for char in key)
                       for key in selection)
                or len(set(selection)) != len(selection)):
            raise ValueError("invalid_dashboard_selection")
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_dashboard_revision")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        raw = json.dumps(document, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
        if hashlib.sha256(raw).hexdigest() != expected_revision:
            raise ValueError("dashboard_settings_changed")
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        document["convert"] = dict(convert, home_watch_accounts=copy.deepcopy(selection))
        try:
            session._save_document(document)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        return copy.deepcopy(session._document["convert"]["home_watch_accounts"])

# W18: scoped public image-sorter configuration; same config.json owner/lock.
_IMAGE_SORTER_FIELDS = {
    "source_folders", "work_dir", "classified_target_folders",
    "file_operation_mode", "auto_rename_enabled", "auto_rename_pattern",
    "sort_order", "view_mode", "random_sample_size", "duplicate_keep",
    "filter_screened_files", "shortcuts", "rename_templates", "rename_tags",
}


def _image_sorter_patch(patch):
    if type(patch) is not dict or not patch or set(patch) - _IMAGE_SORTER_FIELDS:
        raise ValueError("invalid_image_sorter_settings")
    library_fields = {"rename_templates", "rename_tags"}
    if set(patch) & library_fields and set(patch) != library_fields:
        raise ValueError("invalid_image_sorter_library_patch")
    enums = {"file_operation_mode": {"copy", "move"},
             "sort_order": {"path", "create_time", "random"},
             "view_mode": {"default", "date", "random"},
             "duplicate_keep": {"latest", "manual"}}
    def path(value, empty=False):
        if empty and value == "":
            return True
        return (type(value) is str and 3 < len(value) <= 16000
                and re.match(r"^[A-Za-z]:[\\/]", value) is not None
                and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value))
    for key, value in patch.items():
        if key in {"source_folders", "classified_target_folders"}:
            valid = (type(value) is list and len(value) <= (32 if key == "source_folders" else 128)
                     and all(path(item) for item in value)
                     and len({ntpath.normcase(ntpath.normpath(item)) for item in value}) == len(value))
        elif key == "work_dir":
            valid = path(value, empty=True)
        elif key in {"auto_rename_enabled", "filter_screened_files"}:
            valid = type(value) is bool
        elif key in enums:
            valid = type(value) is str and value in enums[key]
        elif key == "shortcuts":
            from image_sorter.core.shortcut_spec import validate_shortcuts
            validate_shortcuts(value, for_browser=True)
            valid = True
        elif key in {"rename_templates", "rename_tags"}:
            from image_sorter.core import rename_library_spec as library
            (library.templates if key == "rename_templates" else library.tags)(value)
            valid = True
        elif key == "random_sample_size":
            valid = type(value) is int and 1 <= value <= 2000
        else:
            valid = (type(value) is str and len(value) <= 1000
                     and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))
        if not valid:
            raise ValueError("invalid_image_sorter_settings")
    return copy.deepcopy(patch)


def _image_sorter_context(document, directory_path):
    from pathlib import Path
    from image_sorter.settings import DEFAULT_SETTINGS
    section = document.get("image_sorter", {})
    if type(section) is not dict:
        raise ValueError("invalid_image_sorter_settings")
    selected = {key: copy.deepcopy(section.get(key, DEFAULT_SETTINGS[key]))
                for key in _IMAGE_SORTER_FIELDS
                if key not in {"shortcuts", "rename_templates", "rename_tags"}}
    _image_sorter_patch(selected)
    from image_sorter.core.shortcut_spec import validate_shortcuts
    try:
        selected["shortcuts"] = validate_shortcuts(section.get("shortcuts", {}))
        shortcuts_valid = True
    except ValueError:
        # Do not expose or rewrite invalid legacy mappings. Other scoped
        # preferences remain usable; only custom shortcut editing is blocked.
        selected["shortcuts"] = {}
        shortcuts_valid = False
    from image_sorter.core import rename_library_spec as library
    try:
        selected["rename_templates"] = library.templates(section.get("rename_templates", {}))
        selected["rename_tags"] = library.tags(section.get("rename_tags", []))
        rename_library_valid = True
    except ValueError:
        # This empty view is never a patch. Only an explicit library save may
        # replace invalid legacy contents; unrelated preferences stay usable.
        selected["rename_templates"], selected["rename_tags"] = {}, []
        rename_library_valid = False
    raw = json.dumps(section, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > 1024 * 1024:
        raise ValueError("invalid_image_sorter_settings")
    return {"settings": selected, "revision": hashlib.sha256(raw).hexdigest(),
            "shortcuts_valid": shortcuts_valid,
            "rename_library_valid": rename_library_valid,
            "rename_library_reason": ("" if rename_library_valid else
                "现有模板或分类词库无法核实，请明确重置后保存。"),
            "cache_root": str(Path(directory_path) / "image_sorter")}


@contextmanager
def image_sorter_readonly_probe(directory_path, *, require_writable):
    with _readonly_probe_fixed(directory_path, require_writable=require_writable,
                               filename="config.json", pin_name=True) as document:
        yield None if document is None else _image_sorter_context(document, directory_path)


def save_image_sorter_settings(primary, fallback, patch, expected_revision):
    patch = _image_sorter_patch(patch)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_image_sorter_revision")
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        # Only the selected section participates in CAS; unrelated sections stay intact.
        before = _image_sorter_context(document, primary)
        if before["revision"] != expected_revision:
            raise ValueError("image_sorter_settings_changed")
        if "shortcuts" in patch:
            if not before["shortcuts_valid"]:
                raise ValueError("invalid_image_sorter_shortcuts")
        section = dict(document.get("image_sorter", {}), **patch)
        document["image_sorter"] = section
        _image_sorter_context(document, primary)
        session._save_document(document)


def save_collection_settings(primary, fallback, patch):
    """Merge explicitly submitted preferences into the current locked document."""
    from datetime import datetime
    keys = {"incremental": "inc_db_checked", "auto_download": "auto_dl_checked",
            "date_start": "fetch_date_start", "date_end": "fetch_date_end"}
    if type(patch) is not dict or not patch or set(patch) - keys.keys():
        raise ValueError("invalid_collection_settings")

    def validate(values):
        for key in ("incremental", "auto_download"):
            if type(values[key]) is not bool:
                raise ValueError("invalid_collection_settings")
        for key in ("date_start", "date_end"):
            value = values[key]
            if type(value) is not str or len(value) > 10:
                raise ValueError("invalid_collection_settings")
            if value:
                try:
                    if datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") != value:
                        raise ValueError
                except ValueError:
                    raise ValueError("invalid_collection_settings") from None
        if values["date_start"] and values["date_end"] and values["date_start"] > values["date_end"]:
            raise ValueError("invalid_collection_settings")

    defaults = {"incremental": True, "auto_download": False, "date_start": "", "date_end": ""}
    submitted = dict(defaults, **patch)
    validate(submitted)
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock") as session:
        document = copy.deepcopy(session._document)
        convert = document.get("convert", {})
        if type(convert) is not dict:
            raise ConvertCacheError()
        values = {key: copy.deepcopy(convert.get(storage, defaults[key]))
                  for key, storage in keys.items()}
        values.update(patch)
        validate(values)
        updated = copy.deepcopy(convert)
        for key, value in patch.items():
            updated[keys[key]] = copy.deepcopy(value)
        document["convert"] = updated
        session._save_document(document)
        observed = session._document.get("convert", {})
        if type(observed) is not dict:
            raise ConvertCacheError()
        result = {key: copy.deepcopy(observed.get(storage, defaults[key]))
                  for key, storage in keys.items()}
        validate(result)
        if any(result[key] != values[key] for key in keys):
            raise ConvertCacheError()
        return result


_WEBWIKI_FIELDS = {"webwiki_backend_port", "webwiki_site_port"}


def _webwiki_values(values):
    if type(values) is not dict or set(values) != _WEBWIKI_FIELDS:
        raise ValueError("invalid_webwiki_settings")
    api, site = values["webwiki_backend_port"], values["webwiki_site_port"]
    if (type(api) is not int or type(site) is not int
            or not 1024 <= api <= 65535 or not 1024 <= site <= 65535 or api == site):
        raise ValueError("invalid_webwiki_ports")
    return {"webwiki_backend_port": api, "webwiki_site_port": site}


def _webwiki_settings_context(document, default_export):
    convert = document.get("convert", {})
    if type(convert) is not dict:
        raise ValueError("invalid_webwiki_settings")
    values = _webwiki_values({
        "webwiki_backend_port": convert.get("webwiki_backend_port", 8000),
        "webwiki_site_port": convert.get("webwiki_site_port", 8090)})
    export = document.get("export_dir", "")
    if type(export) is not str:
        raise ValueError("invalid_webwiki_root")
    try:
        export, _ = _local_path(export or default_export)
        default_root, _ = _local_path(ntpath.join(export, "本地资料站"))
    except (ConvertCacheError, UnicodeError, TypeError):
        raise ValueError("invalid_webwiki_root") from None
    raw = json.dumps({"values": values, "export_dir": export}, sort_keys=True,
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {"values": values, "root": default_root,
            "default_root": default_root, "revision": hashlib.sha256(raw).hexdigest()}


def save_webwiki_settings(primary, fallback, values, expected_revision, default_export):
    """CAS only the two public site port keys; root is fixed to 导出目录/本地资料站."""
    values = _webwiki_values(values)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_webwiki_revision")
    try:
        return _commit_webwiki_settings(primary, fallback, values, expected_revision, default_export)
    except (ValueError, ConvertCacheError):
        raise
    except Exception:
        raise ConvertCacheError() from None


def _commit_webwiki_settings(primary, fallback, values, expected_revision, default_export):
    with _open_document_transaction(primary, fallback, filename="config.json",
                                     lock_name=".subtitle-settings.lock", create_missing=False) as session:
        if session._identity is None:
            raise ConvertCacheError()
        document = copy.deepcopy(session._document)
        before = _webwiki_settings_context(document, default_export)
        if before["revision"] != expected_revision:
            raise ValueError("webwiki_settings_changed")
        convert = dict(document.get("convert", {}), **values)
        convert.pop("webwiki_dir", None)
        document["convert"] = convert
        if document != session._document:
            session._save_document(document)
        return _webwiki_settings_context(session._document, default_export)


def _music_tag_settings_context(document):
    """Only public tag preferences, never locators or credential stores."""
    from music.tag_settings import PUBLIC_KEYS, settings_from_section
    convert = document.get("convert", {})
    if type(convert) is not dict:
        raise ValueError("invalid_music_tag_settings")
    section = convert.get("music_tag", {})
    settings = settings_from_section(section)
    raw = json.dumps(section, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {"settings": {key: copy.deepcopy(settings[key]) for key in PUBLIC_KEYS},
            "columns": copy.deepcopy(settings["columns"]),
            "revision": hashlib.sha256(raw).hexdigest()}


def save_music_tag_settings(primary, fallback, patch, expected_revision, *, columns=False):
    """CAS patch only convert.music_tag, using the existing native owner/lock."""
    from music.tag_settings import validate_patch
    patch = validate_patch(patch, columns=columns)
    if type(expected_revision) is not str or re.fullmatch(r"[0-9a-f]{64}", expected_revision) is None:
        raise ValueError("invalid_music_tag_revision")
    try:
        return _commit_music_tag_settings(primary, fallback, patch, expected_revision)
    except (ValueError, ConvertCacheError):
        raise
    except Exception:
        raise ConvertCacheError() from None


def _commit_music_tag_settings(primary, fallback, patch, expected_revision):
    with _open_document_transaction(primary, fallback, filename="config.json",
            lock_name=".subtitle-settings.lock", create_missing=False) as session:
        if session._identity is None:
            raise ConvertCacheError()
        document = copy.deepcopy(session._document)
        before = _music_tag_settings_context(document)
        if before["revision"] != expected_revision:
            raise ValueError("music_tag_settings_changed")
        convert = document.get("convert", {})
        section = dict(convert.get("music_tag", {}))
        section.update(copy.deepcopy(patch))
        document["convert"] = dict(convert, music_tag=section)
        desired = _music_tag_settings_context(document)
        if document != session._document:
            session._save_document(document)
        observed = _music_tag_settings_context(session._document)
        if observed != desired:
            raise ConvertCacheError()
        return observed


_PLAYBACK_READONLY_BLOCKED = threading.Event()
_PLAYBACK_READONLY_RETAINED = []
_PLAYBACK_READONLY_LOCK = threading.RLock()


class _PlaybackWindowsApi:
    """Track every playback-owned native handle, including internal cleanup."""
    def __init__(self, api):
        self._api = api
        self._live = []
        self._ambiguous = []
        self._close_attempts = set()
        self.uncertain = False

    def __getattr__(self, name):
        return getattr(self._api, name)

    def open(self, *args, **kwargs):
        with _PLAYBACK_READONLY_LOCK:
            if _PLAYBACK_READONLY_BLOCKED.is_set():
                raise ConvertCacheError()
            handle = self._api.open(*args, **kwargs)
            self._live.append(handle)
            self._close_attempts.discard(handle)
            return handle

    def _block(self, handle=None):
        if handle is not None:
            self._ambiguous.append(handle)
        if not self.uncertain:
            self.uncertain = True
            _PLAYBACK_READONLY_RETAINED.append(self)
        _PLAYBACK_READONLY_BLOCKED.set()

    def close(self, handle):
        with _PLAYBACK_READONLY_LOCK:
            if self.uncertain or _PLAYBACK_READONLY_BLOCKED.is_set():
                self._block()
                raise ConvertCacheError()
            if handle in self._close_attempts:
                self._block(handle)
                raise ConvertCacheError()
            self._close_attempts.add(handle)
            try:
                self._api.close(handle)
            except BaseException:
                self._block(handle)
                raise
            if handle in self._live:
                self._live.remove(handle)


@contextmanager
def _image_sorter_playback_probe(directory_path, *, require_writable, expected=None):
    """Owner-only selected-location probe; never changes legacy selection."""
    if type(require_writable) is not bool or _PLAYBACK_READONLY_BLOCKED.is_set():
        raise ConvertCacheError()
    api = directory = handle = check = None
    denied = False
    cleanup_failed = directory_close_started = False
    try:
        try:
            api = _PlaybackWindowsApi(_WindowsApi())
            directory = _PinnedDirectory(api, directory_path)
            try:
                directory.open(create=False, writable=require_writable)
            except _DirectoryAccessDenied:
                if not require_writable or expected is not None:
                    raise ConvertCacheError() from None
                directory_close_started = True
                try:
                    directory.close()
                except BaseException:
                    cleanup_failed = True
                    raise
                directory = None
                denied = True
            if not denied:
                identities = tuple(api.identity(directory._check(value, index))
                                   for index, value in enumerate(directory.handles))
                handle = directory.file('config.json', share=1)
                identity = api.identity(api.info(handle, directory=False))
                proof = (directory.path, directory.native, identities, identity)
                if expected is not None and proof != expected:
                    raise ConvertCacheError()
                document = _decode(api.read(handle), cache=False)
                check = directory.file('config.json', access=_ATTRIBUTES | _SYNC, share=7)
                try:
                    if api.identity(api.info(check, directory=False)) != identity:
                        raise ConvertCacheError()
                finally:
                    try:
                        api.close(check)
                    except BaseException:
                        cleanup_failed = True
                        raise
                    else:
                        check = None
                context = _image_sorter_context(document, directory.path)
        except ConvertCacheError:
            raise
        except Exception:
            raise ConvertCacheError() from None
        if _PLAYBACK_READONLY_BLOCKED.is_set():
            raise ConvertCacheError()
        yield None if denied else (context, proof)
    finally:
        failed = (cleanup_failed or _PLAYBACK_READONLY_BLOCKED.is_set()
                  or (api is not None and api.uncertain))
        if handle is not None and not failed:
            try:
                api.close(handle)
            except BaseException:
                failed = True
        if directory is not None and not failed and not directory_close_started:
            try:
                directory.close()
            except BaseException:
                failed = True
        if failed:
            _PLAYBACK_READONLY_BLOCKED.set()
            _PLAYBACK_READONLY_RETAINED.append((api, directory, handle, check))
            raise ConvertCacheError()

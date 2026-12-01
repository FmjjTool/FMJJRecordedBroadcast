"""Windows 直播封面存储：固定目录句柄下的独占创建和不覆盖发布。

只接受本地盘符绝对路径。每级目录均相对于上一已打开的目录打开，
拒绝重解析点且不共享删除；祖先目录另不共享写入，最终目录保留
重命名所需的写共享。临时文件从创建到发布始终持有独占句柄。
后续写入、重命名和失败清理均不再解析完整文件路径。
"""

from __future__ import annotations

import ctypes
import errno
import ntpath
import os
import uuid


_MAX_STAGE_BYTES = 8 * 1024 * 1024
_READ_ATTRIBUTES = 0x80
_TRAVERSE = 0x20
_ADD_FILE = 0x2
_DELETE = 0x10000
_SYNCHRONIZE = 0x100000
_SHARE_READ = 0x1
_SHARE_WRITE = 0x2
_OPEN_REPARSE_POINT = 0x200000
_SYNCHRONOUS = 0x20
_DIRECTORY_FILE = 0x1
_NON_DIRECTORY_FILE = 0x40
_DIRECTORY_ATTRIBUTE = 0x10
_REPARSE_ATTRIBUTE = 0x400
_INVALID_HANDLE = ctypes.c_void_p(-1).value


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


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("status", ctypes.c_void_p),
                ("information", ctypes.c_size_t)]


class _AttributeTagInfo(ctypes.Structure):
    _fields_ = [("attributes", ctypes.c_uint32),
                ("reparse_tag", ctypes.c_uint32)]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [("volume_serial", ctypes.c_uint64),
                ("identifier", ctypes.c_ubyte * 16)]


class _RenameInfo(ctypes.Structure):
    _fields_ = [("replace_if_exists", ctypes.c_ubyte),
                ("root_directory", ctypes.c_void_p),
                ("filename_length", ctypes.c_uint32),
                ("filename", ctypes.c_wchar * 1)]


class _DispositionInfo(ctypes.Structure):
    _fields_ = [("delete_file", ctypes.c_ubyte)]


def _valid_component(value):
    if (not isinstance(value, str) or not value or value in {".", ".."}
            or value.endswith((".", " "))
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '\\/:*?"<>|'
                   for ch in value)):
        return False
    stem = value.split(".", 1)[0].rstrip(" ").upper()
    if (stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
            or (len(stem) == 4 and stem[:3] in {"COM", "LPT"}
                and stem[3] in "123456789¹²³")):
        return False
    try:
        return len(value.encode("utf-16-le")) <= 510
    except UnicodeEncodeError:
        return False


def _local_path(value):
    try:
        path = os.fspath(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(path, str):
        return None
    path = path.replace("/", "\\")
    if (len(path) < 3 or path[1:3] != ":\\"
            or path[0] not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        return None
    # One trailing separator is conventional; empty internal components and
    # dot components are rejected rather than normalized through.
    tail = path[3:]
    if tail.endswith("\\"):
        tail = tail[:-1]
    components = tail.split("\\") if tail else []
    if any(not _valid_component(part) for part in components):
        return None
    canonical = path[0].upper() + ":\\" + "\\".join(components)
    if len(canonical.encode("utf-16-le")) > 65532:
        return None
    return canonical, components


class _WindowsApi:
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        native = ctypes.WinDLL("ntdll", use_last_error=True)
        self._create = kernel.CreateFileW
        self._create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_void_p]
        self._create.restype = ctypes.c_void_p
        self._drive_type = kernel.GetDriveTypeW
        self._drive_type.argtypes = [ctypes.c_wchar_p]
        self._drive_type.restype = ctypes.c_uint32
        self._nt_create = native.NtCreateFile
        self._nt_create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
                                    ctypes.POINTER(_ObjectAttributes),
                                    ctypes.POINTER(_IoStatusBlock), ctypes.c_void_p,
                                    ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                    ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        self._nt_create.restype = ctypes.c_int32
        self._nt_set_info = native.NtSetInformationFile
        self._nt_set_info.argtypes = [ctypes.c_void_p, ctypes.POINTER(_IoStatusBlock),
                                      ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
        self._nt_set_info.restype = ctypes.c_int32
        self._dos_error = native.RtlNtStatusToDosError
        self._dos_error.argtypes = [ctypes.c_int32]
        self._dos_error.restype = ctypes.c_uint32
        self._get_info = kernel.GetFileInformationByHandleEx
        self._get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                   ctypes.c_uint32]
        self._get_info.restype = ctypes.c_int
        self._write = kernel.WriteFile
        self._write.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        self._write.restype = ctypes.c_int
        self._flush = kernel.FlushFileBuffers
        self._flush.argtypes = [ctypes.c_void_p]
        self._flush.restype = ctypes.c_int
        self._set_info = kernel.SetFileInformationByHandle
        self._set_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                   ctypes.c_uint32]
        self._set_info.restype = ctypes.c_int
        self._close = kernel.CloseHandle
        self._close.argtypes = [ctypes.c_void_p]
        self._close.restype = ctypes.c_int

    def open_root(self, drive, *, writable):
        if self._drive_type(drive + "\\") not in {2, 3, 6}:
            raise OSError(errno.EPERM, "nonlocal cover directory")
        access = _READ_ATTRIBUTES | _TRAVERSE | _SYNCHRONIZE
        if writable:
            access |= _ADD_FILE
        share = _SHARE_READ | (_SHARE_WRITE if writable else 0)
        handle = self._create("\\\\?\\" + drive + "\\", access, share,
                              None, 3, 0x02000000 | 0x00200000, None)
        if handle in (None, _INVALID_HANDLE):
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def open_relative(self, parent, name, *, directory, writable=False):
        encoded = name.encode("utf-16-le")
        name_buffer = ctypes.create_unicode_buffer(name)
        unicode_name = _UnicodeString(len(encoded), len(encoded) + 2,
                                      ctypes.cast(name_buffer, ctypes.c_void_p))
        attributes = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent,
                                       ctypes.pointer(unicode_name), 0x40, None, None)
        status_block = _IoStatusBlock()
        handle = ctypes.c_void_p()
        if directory:
            access = _READ_ATTRIBUTES | _TRAVERSE | _SYNCHRONIZE
            if writable:
                access |= _ADD_FILE
            share, disposition = _SHARE_READ | (_SHARE_WRITE if writable else 0), 1
            options = _DIRECTORY_FILE | _SYNCHRONOUS | _OPEN_REPARSE_POINT
        else:
            access = _ADD_FILE | _READ_ATTRIBUTES | _DELETE | _SYNCHRONIZE
            share, disposition = 0, 2
            options = _NON_DIRECTORY_FILE | _SYNCHRONOUS | _OPEN_REPARSE_POINT
        status = self._nt_create(ctypes.byref(handle), access, ctypes.byref(attributes),
                                 ctypes.byref(status_block), None, 0x80, share,
                                 disposition, options, None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise OSError(errno.EIO, "invalid cover file handle")
        return handle.value

    def attributes(self, handle):
        info = _AttributeTagInfo()
        if not self._get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.attributes

    def identity(self, handle):
        info = _FileIdInfo()
        if not self._get_info(handle, 18, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.volume_serial, int.from_bytes(bytes(info.identifier), "little")

    def write(self, handle, data):
        buffer = ctypes.create_string_buffer(data)
        written = ctypes.c_uint32()
        if not self._write(handle, buffer, len(data), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return written.value

    def flush(self, handle):
        if not self._flush(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def rename(self, handle, directory, leaf):
        encoded = leaf.encode("utf-16-le")
        offset = _RenameInfo.filename.offset
        buffer = ctypes.create_string_buffer(max(ctypes.sizeof(_RenameInfo),
                                                  offset + len(encoded)))
        info = _RenameInfo.from_buffer(buffer)
        info.replace_if_exists = 0
        info.root_directory = directory
        info.filename_length = len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        status_block = _IoStatusBlock()
        # FileRenameInformation accepts a target directory handle and a relative
        # name. The destination therefore remains within the pinned directory.
        status = self._nt_set_info(handle, ctypes.byref(status_block), buffer,
                                   offset + len(encoded), 10)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))

    def delete(self, handle):
        info = _DispositionInfo(1)
        if not self._set_info(handle, 4, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self, handle):
        if not self._close(handle):
            raise ctypes.WinError(ctypes.get_last_error())


class WindowsDirectoryGuard:
    """Single-use local directory guard; failures never fall back to path I/O.

    ``cleanup_ok`` records failures even if a later close retry succeeds.
    ``identity`` is the opened final directory's volume serial and file index.
    """

    def __init__(self, path):
        parsed = _local_path(path)
        self.path, self._components = parsed if parsed is not None else ("", [])
        self.identity = None
        self.cleanup_ok = True
        self._api = None
        self._handles = []
        self._files = {}
        self._opened = False
        self._closed = False

    def open(self):
        if self._opened or self._closed or not self.path or os.name != "nt":
            return False
        try:
            self._api = _WindowsApi()
            root = self._api.open_root(self.path[:2], writable=not self._components)
            self._handles.append(root)
            self._check_directory(root)
            for index, component in enumerate(self._components):
                handle = self._api.open_relative(self._handles[-1], component,
                                                 directory=True,
                                                 writable=index == len(self._components) - 1)
                self._handles.append(handle)
                self._check_directory(handle)
            self.identity = self._api.identity(self._handles[-1])
            self._opened = True
            return True
        except Exception:
            self.close()
            return False

    def _check_directory(self, handle):
        attrs = self._api.attributes(handle)
        if attrs & _REPARSE_ATTRIBUTE or not attrs & _DIRECTORY_ATTRIBUTE:
            raise OSError(errno.EPERM, "unsafe cover directory")

    def _leaf(self, path):
        parsed = _local_path(path)
        if parsed is None:
            raise OSError(errno.EPERM, "invalid cover file path")
        canonical = parsed[0]
        parent, leaf = ntpath.split(canonical)
        if (ntpath.normcase(parent) != ntpath.normcase(self.path)
                or not _valid_component(leaf)):
            raise OSError(errno.EPERM, "outside guarded cover directory")
        return leaf, ntpath.normcase(canonical)

    def stage(self, data, base):
        if (not self._opened or self._closed
                or not isinstance(base, str) or not base or base in {".", ".."}
                or not _valid_component(base + "_封面.jpg")
                or not isinstance(data, (bytes, bytearray, memoryview))):
            return None
        try:
            view = memoryview(data).cast("B")
            if not 0 < len(view) <= _MAX_STAGE_BYTES:
                return None
        except (TypeError, ValueError):
            return None
        leaf = ".cover." + uuid.uuid4().hex + ".tmp"
        path = ntpath.join(self.path, leaf)
        key = ntpath.normcase(path)
        entry = None
        try:
            self._check_directory(self._handles[-1])
            handle = self._api.open_relative(self._handles[-1], leaf, directory=False)
            entry = {"handle": handle, "published": False, "delete_marked": False}
            self._files[key] = entry
            attrs = self._api.attributes(handle)
            if attrs & (_REPARSE_ATTRIBUTE | _DIRECTORY_ATTRIBUTE):
                raise OSError(errno.EPERM, "unsafe staged cover file")
            while view:
                chunk = bytes(view[:1024 * 1024])
                written = self._api.write(handle, chunk)
                if not 0 < written <= len(chunk):
                    raise OSError(errno.EIO, "short cover write")
                view = view[written:]
            self._api.flush(handle)
            return path
        except Exception:
            if entry is not None:
                self._dispose(key, entry)
            return None

    def publish(self, temp_path, final_path):
        if not self._opened or self._closed:
            raise OSError(errno.EBADF, "cover directory is closed")
        temp_leaf, key = self._leaf(temp_path)
        final_leaf, _ = self._leaf(final_path)
        entry = self._files.get(key)
        if entry is None or entry["published"] or temp_leaf.casefold() == final_leaf.casefold():
            raise OSError(errno.EPERM, "unowned staged cover file")
        self._check_directory(self._handles[-1])
        self._api.rename(entry["handle"], self._handles[-1], final_leaf)
        # A close error must never cause later cleanup to delete the publication.
        entry["published"] = True
        try:
            self._api.close(entry["handle"])
            del self._files[key]
        except Exception:
            self.cleanup_ok = False
        return True

    def _dispose(self, key, entry):
        ok = True
        if not entry["published"] and not entry["delete_marked"]:
            try:
                self._api.delete(entry["handle"])
                entry["delete_marked"] = True
            except Exception:
                ok = False
        try:
            self._api.close(entry["handle"])
            self._files.pop(key, None)
        except Exception:
            ok = False
        self.cleanup_ok = self.cleanup_ok and ok
        return ok

    def unlink(self, path):
        try:
            _, key = self._leaf(path)
        except (OSError, TypeError, ValueError):
            return False
        entry = self._files.get(key)
        if entry is None or entry["published"]:
            return False
        return self._dispose(key, entry)

    def close(self):
        self._closed = True
        self._opened = False
        for key, entry in list(self._files.items()):
            self._dispose(key, entry)
        remaining = []
        for handle in reversed(self._handles):
            try:
                self._api.close(handle)
            except Exception:
                self.cleanup_ok = False
                remaining.append(handle)
        self._handles = list(reversed(remaining))
        return self.cleanup_ok and not self._files and not self._handles

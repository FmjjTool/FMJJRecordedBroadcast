"""Private, bounded Windows mutex and pinned directory identities for config IO.

This is independent of the runtime snapshot gate and never inventories runtimes.
No account store, process or network access; no non-Windows locking fallback.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import hashlib
import os
from pathlib import Path
import sys

from .storage import StorageError, checked


class _Security(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]


class _Info(ctypes.Structure):
    _fields_ = [("attributes", w.DWORD), ("created", w.FILETIME),
                ("accessed", w.FILETIME), ("written", w.FILETIME),
                ("volume", w.DWORD), ("size_high", w.DWORD), ("size_low", w.DWORD),
                ("links", w.DWORD), ("index_high", w.DWORD), ("index_low", w.DWORD)]


class _Native:
    def __init__(self):
        if sys.platform != "win32":
            raise StorageError("代理配置锁不可用，已停止操作")
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer = ctypes.c_void_p
        pp = ctypes.POINTER(pointer)
        bindings = (
            (self.k, "CreateMutexW", [pointer, w.BOOL, w.LPCWSTR], w.HANDLE),
            (self.k, "WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD),
            (self.k, "ReleaseMutex", [w.HANDLE], w.BOOL),
            (self.k, "CloseHandle", [w.HANDLE], w.BOOL),
            (self.k, "LocalFree", [pointer], pointer),
            (self.k, "GetCurrentProcess", [], w.HANDLE),
            (self.k, "CreateFileW", [w.LPCWSTR, w.DWORD, w.DWORD, pointer, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE),
            (self.k, "GetFileInformationByHandle", [w.HANDLE, ctypes.POINTER(_Info)], w.BOOL),
            (self.k, "GetFileType", [w.HANDLE], w.DWORD),
            (self.k, "GetFinalPathNameByHandleW", [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD),
            (self.a, "OpenProcessToken", [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)], w.BOOL),
            (self.a, "GetTokenInformation", [w.HANDLE, ctypes.c_int, pointer, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL),
            (self.a, "ConvertSidToStringSidW", [pointer, pp], w.BOOL),
            (self.a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [w.LPCWSTR, w.DWORD, pp, pointer], w.BOOL),
            (self.a, "GetSecurityInfo", [w.HANDLE, ctypes.c_int, w.DWORD, pp, pp, pp, pp, pp], w.DWORD),
            (self.a, "GetSecurityDescriptorControl", [pointer, ctypes.POINTER(w.WORD), ctypes.POINTER(w.DWORD)], w.BOOL),
            (self.a, "GetAclInformation", [pointer, pointer, w.DWORD, ctypes.c_int], w.BOOL),
            (self.a, "GetAce", [pointer, w.DWORD, pp], w.BOOL),
        )
        for dll, name, args, result in bindings:
            function = getattr(dll, name)
            function.argtypes, function.restype = args, result
        token, needed = w.HANDLE(), w.DWORD()
        self.require(self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, ctypes.byref(token)))
        try:
            self.a.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
            self.require(0 < needed.value <= 65536)
            buffer = ctypes.create_string_buffer(needed.value)
            self.require(self.a.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(needed)))
            self.sid = self.sid_string(ctypes.cast(buffer, ctypes.POINTER(pointer))[0])
        finally:
            self.close(token)

    @staticmethod
    def require(value):
        if not value:
            raise StorageError("代理配置锁或目录身份校验失败，已停止操作")

    @staticmethod
    def cleanup_error():
        error = StorageError("代理配置保护句柄释放状态未确认，已停止后续操作")
        error.cleanup_incomplete = True
        return error

    def close(self, handle):
        if handle is not None and not self.k.CloseHandle(handle):
            raise self.cleanup_error()

    def free(self, value):
        if value and self.k.LocalFree(value) is not None:
            raise self.cleanup_error()

    def sid_string(self, value):
        text = ctypes.c_void_p()
        try:
            self.require(value and self.a.ConvertSidToStringSidW(value, ctypes.byref(text)))
            return ctypes.wstring_at(text)
        finally:
            self.free(text)

    def verify_acl(self, handle, *, object_type=6):
        owner, acl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        try:
            self.require(not self.a.GetSecurityInfo(handle, object_type, 5, ctypes.byref(owner), None,
                         ctypes.byref(acl), None, ctypes.byref(descriptor)))
            control, revision = w.WORD(), w.DWORD()
            sizes = (w.DWORD * 3)()
            self.require(acl and self.sid_string(owner) == self.sid
                         and self.a.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision))
                         and control.value & 0x1000
                         and self.a.GetAclInformation(acl, sizes, ctypes.sizeof(sizes), 2)
                         and sizes[0] == 2 and 8 <= sizes[1] <= 4096)
            principals = set()
            for index in range(2):
                ace = ctypes.c_void_p()
                self.require(self.a.GetAce(acl, index, ctypes.byref(ace)) and ace)
                header = (ctypes.c_ubyte * 4).from_address(ace.value)
                length = int.from_bytes(bytes(header[2:4]), "little")
                mask = 0x1f0001 if object_type == 6 else 0x1f01ff
                self.require(not header[0] and not header[1] and 16 <= length <= 1024
                             and ctypes.c_uint32.from_address(ace.value + 4).value == mask)
                principals.add(self.sid_string(ace.value + 8))
            self.require(principals == {self.sid, "S-1-5-18"})
        finally:
            self.free(descriptor)

    def mutex(self, root):
        descriptor, handle, acquired = ctypes.c_void_p(), None, False
        try:
            sddl = f"O:{self.sid}D:P(A;;GA;;;{self.sid})(A;;GA;;;SY)"
            self.require(self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None))
            security = _Security(ctypes.sizeof(_Security), descriptor.value, False)
            name = "Global\\FMJJ.ProxyConfiguration." + hashlib.sha256(
                os.path.normcase(str(root)).encode("utf-8")).hexdigest()
            handle = self.k.CreateMutexW(ctypes.byref(security), False, name)
            self.require(handle is not None)
            self.verify_acl(handle)  # Existing named objects ignore supplied ACLs.
            self.require(self.k.WaitForSingleObject(handle, 2000) in (0, 0x80))
            acquired = True
            allocation, descriptor = descriptor, ctypes.c_void_p()
            self.free(allocation)
            return handle
        except BaseException:
            failed = False
            if acquired:
                try:
                    self.require(self.k.ReleaseMutex(handle))
                except BaseException:
                    failed = True
            try:
                self.close(handle)
            except BaseException:
                failed = True
            if failed:
                raise self.cleanup_error() from None
            raise
        finally:
            self.free(descriptor)

    def pin(self, path):
        before = path.lstat()
        # FILE_LIST_DIRECTORY is required for DELETE sharing restrictions;
        # an attributes-only handle can still permit a directory rename.
        handle = self.k.CreateFileW(str(path), 0x81, 3, None, 3, 0x02200000, None)
        self.require(handle not in (None, ctypes.c_void_p(-1).value))
        try:
            actual = ctypes.create_unicode_buffer(4097)
            length = self.k.GetFinalPathNameByHandleW(handle, actual, len(actual), 0)
            value = actual.value
            if value.startswith(chr(92) * 2 + "?" + chr(92)):
                value = value[4:]
            after = checked(path, directory=True).lstat()
            info = _Info()
            self.require(0 < length < len(actual) and os.path.normcase(value) == os.path.normcase(str(path))
                         and (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
                         and self.k.GetFileInformationByHandle(handle, ctypes.byref(info))
                         and self.k.GetFileType(handle) == 1 and info.attributes & 0x10
                         and not info.attributes & 0x400 and (info.index_high or info.index_low)
                         and ((info.index_high << 32) | info.index_low) == after.st_ino)
            return handle
        except BaseException:
            self.close(handle)
            raise


@contextmanager
def acquire(root, *, create=False):
    """Lock before any record read; pin all existing ancestors without DELETE share."""
    root = checked(root, directory=True)
    native, mutex, directories = None, None, []
    try:
        native = _Native()
        mutex = native.mutex(root)
        for path in reversed((root, *root.parents)):
            if path.exists():
                directories.append(native.pin(path))
            elif create:
                checked(path, directory=True).mkdir()
                directories.append(native.pin(path))
        # Pin the member namespace itself; pinning its parent alone does not
        # prevent a child-directory rename/junction swap during member IO.
        members = checked(root / "providers", directory=True)
        if members.exists():
            directories.append(native.pin(members))
        elif create:
            members.mkdir()
            directories.append(native.pin(members))
        checked(root, directory=True)
        yield
        checked(root, directory=True)
    finally:
        failed = False
        for handle in reversed(directories):
            try:
                native.close(handle)
            except BaseException:
                failed = True
        if mutex is not None:
            try:
                native.require(native.k.ReleaseMutex(mutex))
            except BaseException:
                failed = True
            try:
                native.close(mutex)
            except BaseException:
                failed = True
        if failed:
            error = StorageError("代理配置锁释放状态未确认，已停止后续写入")
            error.cleanup_incomplete = True
            raise error from None

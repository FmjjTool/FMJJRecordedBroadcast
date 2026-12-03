"""Additive Windows v2 admission mutex; creates no filesystem control files.

The identity is the current process user SID plus a native canonical local
root. This gate only serializes cooperating callers; it does not establish a
quota, exclude old binaries, authenticate a lease or enable reserve_plan.
Unsupported platforms and uncertain identity/security states fail closed.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import math
import os
import sys
import time

from .resource_guard import ResourceLimitError, _v2_check, resolve_root_readonly

_MUTEX_ALL_ACCESS = 0x001F0001
_MUTEX_ACCESS = 0x00120001  # SYNCHRONIZE | READ_CONTROL | MUTEX_MODIFY_STATE
_MAX_WAIT_SECONDS = 10.0


class _Windows:
    """Small, lazily loaded Win32 boundary; no native calls during import."""

    def __init__(self, checkpoint):
        import ctypes
        from ctypes import wintypes

        self.c = ctypes
        self.w = wintypes
        self.checkpoint = checkpoint
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        P = ctypes.c_void_p
        PP = ctypes.POINTER(P)
        D = wintypes.DWORD
        PD = ctypes.POINTER(D)
        H = wintypes.HANDLE
        B = wintypes.BOOL

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("length", D), ("descriptor", P), ("inherit", B)]

        self.SecurityAttributes = SecurityAttributes
        signatures = (
            (self.k.GetCurrentProcess, [], H),
            (self.k.CloseHandle, [H], B),
            (self.k.LocalFree, [P], P),
            (self.k.CreateFileW, [wintypes.LPCWSTR, D, D, P, D, D, H], H),
            (self.k.GetFileInformationByHandleEx, [H, ctypes.c_int, P, D], B),
            (self.k.GetFinalPathNameByHandleW, [H, wintypes.LPWSTR, D, D], D),
            (self.k.CreateMutexExW, [ctypes.POINTER(SecurityAttributes), wintypes.LPCWSTR, D, D], H),
            (self.k.WaitForSingleObject, [H, D], D),
            (self.k.ReleaseMutex, [H], B),
            (self.a.OpenProcessToken, [H, D, ctypes.POINTER(H)], B),
            (self.a.GetTokenInformation, [H, ctypes.c_int, P, D, PD], B),
            (self.a.IsValidSid, [P], B),
            (self.a.GetLengthSid, [P], D),
            (self.a.EqualSid, [P, P], B),
            (self.a.ConvertSidToStringSidW, [P, ctypes.POINTER(wintypes.LPWSTR)], B),
            (self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW,
             [wintypes.LPCWSTR, D, PP, PD], B),
            (self.a.GetSecurityInfo, [H, ctypes.c_int, D, PP, PP, PP, PP, PP], D),
            (self.a.GetSecurityDescriptorControl,
             [P, ctypes.POINTER(wintypes.WORD), PD], B),
            (self.a.GetAce, [P, D, PP], B),
        )
        for function, arguments, result in signatures:
            function.argtypes = arguments
            function.restype = result

    @staticmethod
    def fail():
        raise ResourceLimitError("采集资源原生准入校验失败")

    def _free(self, pointer):
        if pointer and self.k.LocalFree(pointer) and sys.exc_info()[0] is None:
            self.fail()

    def process_sid(self):
        c, w = self.c, self.w
        self.checkpoint()
        token = w.HANDLE()
        if not self.a.OpenProcessToken(self.k.GetCurrentProcess(), 0x0008, c.byref(token)):
            self.fail()
        primary = None
        try:
            needed = w.DWORD()
            self.a.GetTokenInformation(token, 1, None, 0, c.byref(needed))
            if not 16 <= needed.value <= 65536:
                self.fail()
            buffer = c.create_string_buffer(needed.value)
            if not self.a.GetTokenInformation(token, 1, buffer, len(buffer), c.byref(needed)):
                self.fail()
            sid = c.cast(buffer, c.POINTER(c.c_void_p))[0]
            if not sid or not self.a.IsValidSid(sid):
                self.fail()
            length = self.a.GetLengthSid(sid)
            if not 8 <= length <= 256:
                self.fail()
            sid_copy = c.create_string_buffer(c.string_at(sid, length))
            text = w.LPWSTR()
            if not self.a.ConvertSidToStringSidW(sid_copy, c.byref(text)):
                self.fail()
            try:
                value = text.value
                if not value or len(value) > 256 or not value.startswith("S-1-"):
                    self.fail()
                self.checkpoint()
                return value, sid_copy
            finally:
                self._free(c.cast(text, c.c_void_p))
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if not self.k.CloseHandle(token) and primary is None:
                self.fail()

    def canonical_root(self, root):
        """Use a normalized volume-GUID path, stable across drive aliases."""
        c, w = self.c, self.w
        self.checkpoint()
        root = resolve_root_readonly(root)
        missing = not root.exists()
        existing = root.parent if missing else root
        handle = self.k.CreateFileW(str(existing), 0, 7, None, 3,
                                    0x02200000, None)  # OPEN_EXISTING, directory/no-follow
        if handle in (None, c.c_void_p(-1).value):
            self.fail()
        primary = None
        try:
            attrs = (w.DWORD * 2)()
            if (not self.k.GetFileInformationByHandleEx(handle, 9, attrs, c.sizeof(attrs)) or
                    not attrs[0] & 0x10 or attrs[0] & 0x400):
                self.fail()
            needed = self.k.GetFinalPathNameByHandleW(handle, None, 0, 1)
            if not 1 <= needed <= 32760:
                self.fail()
            buffer = c.create_unicode_buffer(needed + 1)
            length = self.k.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 1)
            if not 0 < length < len(buffer):
                self.fail()
            canonical = buffer.value.rstrip("\\")
            if not canonical.startswith("\\\\?\\Volume{"):
                self.fail()
            if missing:
                canonical += "\\" + root.name
            self.checkpoint()
            return canonical.casefold()
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if not self.k.CloseHandle(handle) and primary is None:
                self.fail()

    def create_mutex(self, name, sid_text):
        self.checkpoint()
        c, w = self.c, self.w
        descriptor = c.c_void_p()
        size = w.DWORD()
        # Kernel objects are not children of a filesystem directory. Supply an
        # explicit owner and protected current-user-only DACL, then verify the
        # actual object: an already existing object's DACL is not replaced.
        sddl = f"O:{sid_text}D:P(A;;0x{_MUTEX_ALL_ACCESS:08x};;;{sid_text})"
        if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, c.byref(descriptor), c.byref(size)):
            self.fail()
        handle = None
        try:
            attrs = self.SecurityAttributes(c.sizeof(self.SecurityAttributes), descriptor, False)
            handle = self.k.CreateMutexExW(c.byref(attrs), name, 0, _MUTEX_ACCESS)
            if not handle:
                self.fail()
        finally:
            try:
                self._free(descriptor)
            except BaseException:
                if handle:
                    self.k.CloseHandle(handle)
                raise
        return handle

    def verify_security(self, handle, sid):
        c, w = self.c, self.w
        self.checkpoint()
        owner, dacl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
        if self.a.GetSecurityInfo(handle, 6, 0x00000005, c.byref(owner), None,
                                  c.byref(dacl), None, c.byref(descriptor)):
            self.fail()
        try:
            control, revision = w.WORD(), w.DWORD()
            if (not owner or not dacl or not self.a.EqualSid(owner, sid) or
                    not self.a.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision)) or
                    control.value & 0x1004 != 0x1004):
                self.fail()
            acl_header = c.string_at(dacl, 8)
            acl_size = int.from_bytes(acl_header[2:4], "little")
            ace_count = int.from_bytes(acl_header[4:6], "little")
            if not 8 <= acl_size <= 4096 or ace_count != 1:
                self.fail()
            ace = c.c_void_p()
            if not self.a.GetAce(dacl, 0, c.byref(ace)) or not ace:
                self.fail()
            header = c.string_at(ace, 8)
            ace_size = int.from_bytes(header[2:4], "little")
            if (header[:2] != b"\0\0" or ace_size < 16 or
                    ace.value < dacl.value + 8 or ace.value + ace_size > dacl.value + acl_size or
                    int.from_bytes(header[4:8], "little") != _MUTEX_ALL_ACCESS):
                self.fail()
            ace_sid = c.c_void_p(ace.value + 8)
            if (not self.a.IsValidSid(ace_sid) or
                    self.a.GetLengthSid(ace_sid) + 8 != ace_size or
                    not self.a.EqualSid(ace_sid, sid)):
                self.fail()
            self.checkpoint()
        finally:
            self._free(descriptor)


def _name(sid_text, canonical_root):
    digest = hashlib.sha256((sid_text + "\0" + canonical_root).encode("utf-8")).hexdigest()
    return "Global\\FMJJ-TCDoc-Resource-v2-" + digest


@contextmanager
def admission_gate(root, *, check=None, timeout=10.0):
    """Serialize cooperating v2 callers without creating a root/lock/lease.

    A timeout, abandoned mutex, path drift or mismatched object security is a
    refusal, never a recovery/deletion instruction. Caller exceptions retain
    their identity and take priority over ReleaseMutex/CloseHandle failures.
    This mutex cannot exclude a v1 writer that does not acquire it.
    """
    check = _v2_check(check)
    check()
    if (type(timeout) not in (int, float) or not 0 < timeout <= _MAX_WAIT_SECONDS or
            not math.isfinite(timeout)):
        raise ResourceLimitError("采集资源准入超时设置无效")
    root = resolve_root_readonly(root)
    if os.name != "nt":
        raise ResourceLimitError("当前系统不支持资源条目原生准入")
    deadline = time.monotonic() + timeout

    def checkpoint():
        check()
        if time.monotonic() >= deadline:
            raise ResourceLimitError("采集资源核账繁忙")

    native = None
    handle = None
    owned = False
    body_started = False
    primary = None
    try:
        native = _Windows(checkpoint)
        sid_text, sid = native.process_sid()
        canonical = native.canonical_root(root)
        handle = native.create_mutex(_name(sid_text, canonical), sid_text)
        native.verify_security(handle, sid)
        while True:
            checkpoint()
            wait_ms = min(50, max(1, math.ceil((deadline - time.monotonic()) * 1000)))
            result = native.k.WaitForSingleObject(handle, wait_ms)
            if result in (0, 0x80):
                owned = True
                if result == 0x80:
                    raise ResourceLimitError("采集资源准入状态不确定")
                break
            if result != 0x102:
                native.fail()
        checkpoint()
        if native.canonical_root(root) != canonical:
            raise ResourceLimitError("采集资源路径发生变化")
        # Verify again after acquisition; creation can return a pre-existing
        # named object whose descriptor did not originate from this caller.
        native.verify_security(handle, sid)
        body_started = True
        yield
        check()
    except BaseException as exc:
        primary = exc
        if (not body_started and isinstance(exc, Exception) and not isinstance(exc, ResourceLimitError)
                and check.error is not exc):
            raise ResourceLimitError("采集资源原生准入校验失败") from None
        raise
    finally:
        failed = False
        if native is not None and handle:
            if owned and not native.k.ReleaseMutex(handle):
                failed = True
            if not native.k.CloseHandle(handle):
                failed = True
        if failed and primary is None:
            raise ResourceLimitError("采集资源原生准入释放失败")

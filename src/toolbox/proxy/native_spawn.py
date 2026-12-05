"""Private Windows creation boundary for the owned proxy process.

The caller owns its Job. This module owns only handles obtained here, creates
the child suspended, and never falls back to an unmitigated creation route.
Standard streams inherit one explicitly listed, newly opened NUL handle; no
other host handle is admitted by the attribute list.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import ntpath
import subprocess
import sys
import threading
import time


REQUIRED_MITIGATIONS = (1 << 44) | (1 << 52) | (1 << 56) | (1 << 60)
CREATION_FLAGS = 0x00000004 | 0x00000400 | 0x00080000 | 0x08000000
_MITIGATION_ATTRIBUTE = 0x00020007
_HANDLE_ATTRIBUTE = 0x00020002
_MAX_OWNERS = 4
_owners_lock = threading.RLock()
_owners = set()
_pending = set()


class NativeSpawnError(RuntimeError):
    def __init__(self, *, cleanup_incomplete=False, proc=None):
        super().__init__("代理原生启动保护未能确认，已停止本次操作")
        self.cleanup_incomplete = bool(cleanup_incomplete)
        self.proc = proc
        if cleanup_incomplete and proc is not None:
            with _owners_lock:
                _pending.add(proc)


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE)]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _kernel32():
    kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    signatures = (
        ("CreateFileW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                         wintypes.HANDLE], wintypes.HANDLE),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("InitializeProcThreadAttributeList", [ctypes.c_void_p, wintypes.DWORD,
                                               wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)],
         wintypes.BOOL),
        ("UpdateProcThreadAttribute", [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                       ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                       ctypes.c_void_p], wintypes.BOOL),
        ("DeleteProcThreadAttributeList", [ctypes.c_void_p], None),
        ("CreateProcessW", [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p,
                             ctypes.POINTER(_ProcessInformation)], wintypes.BOOL),
        ("GetProcessMitigationPolicy", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                        ctypes.c_size_t], wintypes.BOOL),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
        ("GetCurrentProcess", [], wintypes.HANDLE),
        ("DuplicateHandle", [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                              ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                              wintypes.BOOL, wintypes.DWORD], wintypes.BOOL),
        ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        ("GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
    )
    for name, arguments, result in signatures:
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result
    return kernel


def _valid_handle(value):
    return (type(value) is int and 0 < value
            < (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1)


def _units(value):
    return len(value.encode("utf-16-le")) // 2


def _local_path(value):
    if (type(value) is not str or not value or _units(value) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        return False
    drive, tail = ntpath.splitdrive(value)
    parts = tail.replace("/", "\\").split("\\")[1:]
    return (len(drive) == 2 and drive[0].isascii() and drive[0].isalpha()
            and drive[1] == ":" and tail.startswith(("\\", "/"))
            and all(part and part not in (".", "..") and ":" not in part
                    and not part.endswith((".", " ")) for part in parts))


def _inputs(argv, cwd, env):
    if (sys.platform != "win32" or type(argv) is not list or not 1 <= len(argv) <= 32
            or type(env) is not dict or not 1 <= len(env) <= 16):
        raise NativeSpawnError()
    arguments, environment = list(argv), dict(env)
    if (any(type(arg) is not str or not arg or _units(arg) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in arg) for arg in arguments)
            or not _local_path(arguments[0]) or not _local_path(cwd)):
        raise NativeSpawnError()
    normalized = {}
    for key, value in environment.items():
        if (type(key) is not str or not key or "=" in key
                or _units(key) > 256
                or any(ord(char) < 33 or ord(char) == 127 for char in key)
                or key.upper() in normalized or type(value) is not str
                or _units(value) > 32766
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise NativeSpawnError()
        normalized[key.upper()] = value
    command = subprocess.list2cmdline(arguments)
    block = "\0".join(key + "=" + normalized[key] for key in sorted(normalized)) + "\0\0"
    if _units(command) > 32766 or _units(block) > 32767:
        raise NativeSpawnError()
    return arguments[0], command, cwd, block


class NativeProcess:
    """Own the exact creation handles; each waiter gets its own handle.

    Polling never closes the primary process handle. Explicit close waits for
    registered waiters, so a watcher and stop cannot close a waited-on handle.
    All raw creation output is written directly into this pre-existing owner.
    """
    def __init__(self, kernel):
        self._kernel = kernel
        self._info = _ProcessInformation()
        self._condition = threading.Condition(threading.RLock())
        self._waiters = set()
        self._failed_wait_handles = set()
        self._launch_handles = set()
        self._uncertain_handles = set()
        self._close_receipts = {}
        self._launch_result = None
        self._attributes = None
        self._attributes_ready = False
        self._attributes_unknown = False
        self._attribute_values = []
        self._mitigations_verified = False
        self._resume_attempted = False
        self._resumed = False
        self.returncode = None

    @property
    def pid(self):
        return int(self._info.dwProcessId)

    @property
    def _handle(self):
        return self._info.hProcess

    @property
    def _thread_handle(self):
        return self._info.hThread

    def _close(self, handle):
        if handle in self._uncertain_handles:
            return False
        if self._close_receipts.get(handle) == "closed":
            return True
        # Consume this generation's close authority before the native call.
        # A caller interrupted before removing its stale field may acknowledge
        # the receipt, but cannot operate on the recycled numeric value.
        self._close_receipts[handle] = "unknown"
        try:
            if self._kernel.CloseHandle(handle):
                self._close_receipts[handle] = "closed"
                return True
        except BaseException:
            pass
        # A missing close receipt is not authority to use the same number
        # again: Windows may already have recycled it for an unrelated handle.
        self._uncertain_handles.add(handle)
        return False

    def _cleanup_launch(self):
        complete = not self._attributes_unknown
        if _valid_handle(self._launch_result):
            self._launch_handles.add(self._launch_result)
            self._launch_result = None
        if self._attributes_ready and not self._attributes_unknown:
            try:
                self._attributes_unknown = True
                self._kernel.DeleteProcThreadAttributeList(self._attributes)
                self._attributes_ready = False
                self._attributes = None
                self._attribute_values.clear()
                self._attributes_unknown = False
            except BaseException:
                # Delete has no result value. An exception may follow actual
                # deletion, so keep the backing values and never delete twice.
                self._attributes_unknown = True
                complete = False
        for handle in tuple(self._launch_handles):
            if self._close(handle):
                self._launch_handles.remove(handle)
                self._close_receipts.pop(handle, None)
            else:
                complete = False
        return complete

    def poll(self):
        try:
            with self._condition:
                if self.returncode is not None:
                    return self.returncode
                if not _valid_handle(self._handle):
                    if not self.pid:
                        return 0
                    raise NativeSpawnError(proc=self)
                if self._handle in self._uncertain_handles:
                    raise NativeSpawnError(cleanup_incomplete=True, proc=self)
                result = int(self._kernel.WaitForSingleObject(self._handle, 0))
                if result == 0x102:
                    return None
                if result != 0:
                    raise NativeSpawnError(proc=self)
                code = wintypes.DWORD()
                if not self._kernel.GetExitCodeProcess(self._handle, ctypes.byref(code)):
                    raise NativeSpawnError(proc=self)
                self.returncode = int(code.value)
                return self.returncode
        except NativeSpawnError:
            raise
        except Exception:
            raise NativeSpawnError(proc=self) from None

    def wait(self, timeout=None):
        duplicate = wintypes.HANDLE()
        try:
            if timeout is None:
                milliseconds = 0xFFFFFFFF
            else:
                seconds = float(timeout)
                if not math.isfinite(seconds) or seconds < 0:
                    raise NativeSpawnError(proc=self)
                milliseconds = min(0xFFFFFFFE, math.ceil(seconds * 1000))
            with self._condition:
                if self._failed_wait_handles or self._uncertain_handles:
                    raise NativeSpawnError(cleanup_incomplete=True, proc=self)
                code = self.poll()
                if code is not None:
                    return code
                current = self._kernel.GetCurrentProcess()
                if (not self._kernel.DuplicateHandle(current, self._handle, current,
                        ctypes.byref(duplicate), 0, False, 2)
                        or not _valid_handle(duplicate.value)):
                    raise NativeSpawnError(proc=self)
                # DuplicateHandle proves a new owned generation, even if a
                # previous successful close used the same number.
                self._close_receipts.pop(duplicate.value, None)
                self._waiters.add(duplicate.value)
            result = int(self._kernel.WaitForSingleObject(duplicate.value, milliseconds))
            if result == 0x102:
                raise subprocess.TimeoutExpired(self.pid, timeout)
            if result != 0:
                raise NativeSpawnError(proc=self)
            code = wintypes.DWORD()
            if not self._kernel.GetExitCodeProcess(duplicate.value, ctypes.byref(code)):
                raise NativeSpawnError(proc=self)
            with self._condition:
                self.returncode = int(code.value)
            return int(code.value)
        except (NativeSpawnError, subprocess.TimeoutExpired):
            raise
        except Exception:
            raise NativeSpawnError(proc=self) from None
        finally:
            if _valid_handle(duplicate.value):
                with self._condition:
                    self._failed_wait_handles.add(duplicate.value)
                    self._waiters.discard(duplicate.value)
                    closed = self._close(duplicate.value)
                    if closed:
                        self._failed_wait_handles.remove(duplicate.value)
                        self._close_receipts.pop(duplicate.value, None)
                    self._condition.notify_all()
                if not closed:
                    raise NativeSpawnError(cleanup_incomplete=True, proc=self) from None

    def terminate(self):
        try:
            with self._condition:
                if self.poll() is not None:
                    return
                if not self._kernel.TerminateProcess(self._handle, 1) and self.poll() is None:
                    raise NativeSpawnError(proc=self)
        except NativeSpawnError:
            raise
        except Exception:
            raise NativeSpawnError(proc=self) from None

    kill = terminate

    def has_open_handles(self):
        with self._condition:
            return bool(_valid_handle(self._handle) or _valid_handle(self._thread_handle)
                        or self._waiters or self._failed_wait_handles
                        or self._launch_handles or self._uncertain_handles
                        or _valid_handle(self._launch_result)
                        or self._attributes_ready or self._attributes_unknown)

    def release_exited_handles(self, timeout=3):
        try:
            deadline = time.monotonic() + max(0.0, min(3.0, float(timeout)))
            with self._condition:
                if self.poll() is None:
                    return False
                while self._waiters:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)
                complete = self._cleanup_launch()
                for handle in tuple(self._failed_wait_handles):
                    if self._close(handle):
                        self._failed_wait_handles.remove(handle)
                        self._close_receipts.pop(handle, None)
                    else:
                        complete = False
                for field in ("hThread", "hProcess"):
                    handle = getattr(self._info, field)
                    if _valid_handle(handle):
                        if self._close(handle):
                            setattr(self._info, field, None)
                            self._close_receipts.pop(handle, None)
                        else:
                            complete = False
                if complete and not self.has_open_handles():
                    with _owners_lock:
                        _pending.discard(self)
                        _owners.discard(self)
                    return True
                return False
        except Exception:
            return False


def _abort(proc):
    try:
        proc.kill()
        proc.wait(timeout=3)
        complete = proc.release_exited_handles()
    except BaseException:
        complete = False
    if not complete:
        with _owners_lock:
            _pending.add(proc)
    return complete


def create_suspended(argv, *, cwd, env):
    """Create with both required attributes and retain the primary thread."""
    proc = None
    try:
        executable, command, directory, environment = _inputs(argv, cwd, env)
        kernel = _kernel32()
        with _owners_lock:
            if _pending:
                # A new attempt does not acquire authority to stop an older
                # quarantined owner. Its strong reference stays in this module.
                raise NativeSpawnError(cleanup_incomplete=True)
            if len(_owners) >= _MAX_OWNERS:
                raise NativeSpawnError()
            proc = NativeProcess(kernel)
            _owners.add(proc)
        attributes_size = ctypes.c_size_t()
        ctypes.set_last_error(0)
        if (kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attributes_size))
                or ctypes.get_last_error() != 122 or not 0 < attributes_size.value <= 65536):
            raise NativeSpawnError(proc=proc)
        proc._attributes = ctypes.create_string_buffer(attributes_size.value)
        proc._attributes_unknown = True
        if not kernel.InitializeProcThreadAttributeList(
                proc._attributes, 2, 0, ctypes.byref(attributes_size)):
            raise NativeSpawnError(proc=proc)
        proc._attributes_ready = True
        proc._attributes_unknown = False
        mitigation = ctypes.c_uint64(REQUIRED_MITIGATIONS)
        proc._attribute_values.append(mitigation)
        if not kernel.UpdateProcThreadAttribute(proc._attributes, 0, _MITIGATION_ATTRIBUTE,
                ctypes.byref(mitigation), ctypes.sizeof(mitigation), None, None):
            raise NativeSpawnError(proc=proc)
        security = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), None, True)
        proc._launch_result = kernel.CreateFileW("NUL", 0xC0000000, 3, ctypes.byref(security), 3, 0x80, None)
        null = proc._launch_result
        if not _valid_handle(null):
            raise NativeSpawnError(proc=proc)
        proc._launch_handles.add(null)
        proc._launch_result = None
        handle_list = (wintypes.HANDLE * 1)(null)
        proc._attribute_values.append(handle_list)
        if not kernel.UpdateProcThreadAttribute(proc._attributes, 0, _HANDLE_ATTRIBUTE,
                ctypes.byref(handle_list), ctypes.sizeof(handle_list), None, None):
            raise NativeSpawnError(proc=proc)
        startup = _StartupInfoEx()
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        startup.StartupInfo.dwFlags = 0x100  # STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = null
        startup.StartupInfo.hStdOutput = null
        startup.StartupInfo.hStdError = null
        startup.lpAttributeList = ctypes.cast(proc._attributes, ctypes.c_void_p)
        command_buffer = ctypes.create_unicode_buffer(command)
        environment_buffer = ctypes.create_unicode_buffer(environment)
        # PROCESS_INFORMATION belongs to proc before the syscall. Even an
        # exception immediately after native success cannot lose its handles.
        if not kernel.CreateProcessW(executable, command_buffer, None, None, True,
                CREATION_FLAGS, environment_buffer, directory, ctypes.byref(startup),
                ctypes.byref(proc._info)):
            raise NativeSpawnError(proc=proc)
        if (not _valid_handle(proc._handle) or not _valid_handle(proc._thread_handle)
                or not proc.pid or not proc._info.dwThreadId):
            raise NativeSpawnError(proc=proc)
        if not proc._cleanup_launch():
            raise NativeSpawnError(cleanup_incomplete=True, proc=proc)
        return proc
    except BaseException as exc:
        if proc is not None:
            complete = _abort(proc)
            if complete and not isinstance(exc, Exception):
                raise
            raise NativeSpawnError(cleanup_incomplete=not complete,
                                   proc=None if complete else proc) from None
        if isinstance(exc, NativeSpawnError) or not isinstance(exc, Exception):
            raise
        raise NativeSpawnError() from None


def require_mitigations(proc):
    """Read back all four enforcement bits on the exact suspended process."""
    try:
        if type(proc) is not NativeProcess:
            raise NativeSpawnError()
        with proc._condition:
            proc._mitigations_verified = False
            if proc._resume_attempted or proc.poll() is not None:
                raise NativeSpawnError(proc=proc)
            signature, image = wintypes.DWORD(), wintypes.DWORD()
            if (not proc._kernel.GetProcessMitigationPolicy(proc._handle, 8,
                    ctypes.byref(signature), ctypes.sizeof(signature))
                    or signature.value & 1 != 1
                    or not proc._kernel.GetProcessMitigationPolicy(proc._handle, 10,
                    ctypes.byref(image), ctypes.sizeof(image))
                    or image.value & 7 != 7):
                raise NativeSpawnError(proc=proc)
            proc._mitigations_verified = True
    except NativeSpawnError:
        raise
    except Exception:
        raise NativeSpawnError(proc=proc if type(proc) is NativeProcess else None) from None


def resume(proc):
    """Resume only the retained primary thread after successful readback."""
    try:
        if type(proc) is not NativeProcess:
            raise NativeSpawnError()
        with proc._condition:
            if (not proc._mitigations_verified or proc._resume_attempted or proc.poll() is not None
                    or not _valid_handle(proc._thread_handle)):
                raise NativeSpawnError(proc=proc)
            proc._resume_attempted = True
            if int(proc._kernel.ResumeThread(proc._thread_handle)) != 1:
                raise NativeSpawnError(proc=proc)
            proc._resumed = True
            handle = proc._thread_handle
            if not proc._close(handle):
                raise NativeSpawnError(cleanup_incomplete=True, proc=proc)
            proc._info.hThread = None
            proc._close_receipts.pop(handle, None)
    except NativeSpawnError:
        raise
    except Exception:
        raise NativeSpawnError(proc=proc if type(proc) is NativeProcess else None) from None


def close_exited(proc, *, timeout=3):
    if type(proc) is not NativeProcess or not proc.release_exited_handles(timeout=timeout):
        raise NativeSpawnError(cleanup_incomplete=True,
                               proc=proc if type(proc) is NativeProcess else None)

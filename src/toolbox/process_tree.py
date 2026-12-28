# -*- coding: utf-8 -*-
"""Windows Job Object 进程树管理（父关子关）。

把子进程纳入 Job Object（KILL_ON_JOB_CLOSE）后：
- 本软件退出（Job 句柄随进程关闭）→ 整棵子进程树一并结束
- 主动 TerminateJobObject → 整棵子进程树立即结束
"""

import ctypes
from ctypes import wintypes
import ntpath
import os
import subprocess
import sys

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_SUSPENDED_LAUNCH_BLOCKED = False
_FAILED_SUSPENDED_CREATIONS = []
_PENDING_NATIVE_OWNERS = []


def _retain_suspended_creation(owner):
    """Do not lose native ownership when a failed startup cannot be reaped."""
    global _SUSPENDED_LAUNCH_BLOCKED
    _SUSPENDED_LAUNCH_BLOCKED = True
    if not any(item is owner for item in _FAILED_SUSPENDED_CREATIONS):
        _FAILED_SUSPENDED_CREATIONS.append(owner)


def _release_suspended_pin(proc):
    context = getattr(proc, "_executable_pin", None)
    if context is None:
        return not getattr(proc, "_executable_pin_failed", False)
    if getattr(proc, "_executable_pin_release_attempted", False):
        return False
    proc._executable_pin_release_attempted = True
    proc._executable_pin_failed = True
    try:
        context.__exit__(None, None, None)
        proc._executable_pin = None
        proc._executable_pin_failed = False
        return True
    except BaseException:
        # Keep the context reachable, but never repeat an uncertain exit.
        _retain_suspended_creation(proc)
        return False


def _suspended_environment_block():
    from .windows_process_environment import system_process_environment

    environment = system_process_environment()
    if type(environment) is not dict or not environment:
        raise ValueError("invalid child environment")
    names = set()
    entries = []
    for name, value in environment.items():
        if (type(name) is not str or not name or "=" in name or "\x00" in name
                or type(value) is not str or "\x00" in value
                or name.casefold() in names):
            raise ValueError("invalid child environment")
        names.add(name.casefold())
        entries.append((name, value))
    encoded = ("\x00".join(name + "=" + value for name, value in
                           sorted(entries, key=lambda item: item[0].casefold()))
               + "\x00\x00").encode("utf-16-le")
    if len(encoded) // 2 > 32767:
        raise ValueError("child environment exceeds native limit")
    # An exact byte buffer preserves UTF-16 surrogate pairs and two NUL units.
    return ctypes.create_string_buffer(encoded, len(encoded))


def _discard_suspended_creation(info, kernel32=None):
    """Reap only our not-yet-transferred suspended child; retain failed handles."""
    try:
        attempted = getattr(info, "_close_attempted", None)
        if attempted is not None and "hProcess" in attempted:
            return False
        handle = int(info.hProcess)
        if not _valid_handle(handle):
            return False
        kernel32 = kernel32 if kernel32 is not None else _kernel32()
        state = int(kernel32.WaitForSingleObject(handle, 0))
        if state == 0x102:
            kernel32.TerminateProcess(handle, 1)
            state = int(kernel32.WaitForSingleObject(handle, 5000))
        if state != 0:
            return False
        closed = True
        if attempted is None:
            attempted = info._close_attempted = set()
        for name in ("hThread", "hProcess"):
            value = getattr(info, name)
            if value:
                if name in attempted or not _valid_handle(int(value)):
                    closed = False
                    continue
                attempted.add(name)
                try:
                    if kernel32.CloseHandle(value):
                        setattr(info, name, None)
                    else:
                        closed = False
                except BaseException:
                    closed = False
        return closed
    except BaseException:
        return False


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = (
        ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("CreateProcessW", [wintypes.LPCWSTR, wintypes.LPWSTR,
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
                             wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                             ctypes.c_void_p, ctypes.c_void_p], wintypes.BOOL),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
        ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        ("GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
    )
    for name, arguments, result in signatures:
        function = getattr(kernel32, name)
        function.argtypes = arguments
        function.restype = result
    return kernel32


def _valid_handle(handle):
    return (type(handle) is int and 0 < handle
            < (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1)


def is_fully_qualified_windows_path(path):
    """Accept only local drive-rooted paths; reject UNC and device namespaces."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    try:
        drive, tail = ntpath.splitdrive(path)
        return (len(drive) == 2 and drive[0].isascii() and drive[0].isalpha()
                and drive[1] == ":"
                and tail.startswith(("\\", "/")) and ntpath.isabs(path))
    except (TypeError, ValueError):
        return False


def create_kill_job(*, name=None):
    """创建最后一个句柄关闭即结束全树的 Job，指定名称时拒绝复用已有对象。"""
    if _SUSPENDED_LAUNCH_BLOCKED or sys.platform != "win32":
        return None

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_void_p),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in
                    ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                     "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    job = None
    kernel32 = None
    owner = None
    try:
        kernel32 = _kernel32()
        owner = {"kernel": kernel32, "job": None, "returned": False}
        _PENDING_NATIVE_OWNERS.append(owner)
        if name is not None:
            ctypes.set_last_error(0)
        job = kernel32.CreateJobObjectW(None, name)
        already_exists = name is not None and ctypes.get_last_error() == 183
        owner["job"] = job
        owner["returned"] = True
        if not _valid_handle(job):
            job = None
            return None
        if already_exists:
            return None
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
                job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            return None
        result, job = job, None
        return result
    except BaseException as error:
        if owner is not None and not owner["returned"]:
            # No confirmed return: retain the pending owner without guessing
            # at a numeric HANDLE that native code has not transferred.
            _retain_suspended_creation(owner)
        if not isinstance(error, Exception):
            raise
        return None
    finally:
        if job is not None and kernel32 is not None:
            try:
                closed = bool(kernel32.CloseHandle(job))
            except BaseException:
                closed = False
            if not closed:
                owner["job"] = job
                _retain_suspended_creation(owner)
        if owner is not None:
            _PENDING_NATIVE_OWNERS[:] = [item for item in _PENDING_NATIVE_OWNERS if item is not owner]


def assign_job(job, proc):
    """把进程（及其后续子进程）纳入 Job Object。"""
    if sys.platform != "win32" or not _valid_handle(job):
        return False
    try:
        handle = int(proc._handle)
        if not _valid_handle(handle):
            return False
        return bool(_kernel32().AssignProcessToJobObject(job, handle))
    except Exception:
        return False


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _SuspendedProcess:
    """Small Popen-compatible owner for a child created in suspended state."""

    _WAIT_OBJECT_0 = 0
    _WAIT_TIMEOUT = 0x102
    _INFINITE = 0xFFFFFFFF

    def __init__(self, info):
        process_handle = int(info.hProcess)
        thread_handle = int(info.hThread)
        pid = int(info.dwProcessId)
        if not (_valid_handle(process_handle) and _valid_handle(thread_handle) and pid > 0):
            raise OSError("invalid created process ownership")
        self._handle = process_handle
        self._thread_handle = thread_handle
        self.pid = pid
        self.returncode = None

    def _close_handle(self, attr):
        handle = getattr(self, attr)
        if not _valid_handle(handle):
            return True
        attempted = getattr(self, "_native_close_attempted", None)
        if attempted is None:
            attempted = self._native_close_attempted = set()
        if attr in attempted:
            return False
        # An interrupted close may already have released this numeric HANDLE.
        # Retain uncertain ownership rather than closing a reused value later.
        attempted.add(attr)
        try:
            if _kernel32().CloseHandle(handle):
                setattr(self, attr, None)
                return True
        except BaseException:
            pass
        _retain_suspended_creation(self)
        return False

    def _close_exited_handles(self):
        thread_closed = self._close_handle("_thread_handle")
        process_closed = self._close_handle("_handle")
        pin_closed = _release_suspended_pin(self)
        return thread_closed and process_closed and pin_closed

    def has_open_handles(self):
        return (_valid_handle(getattr(self, "_thread_handle", None))
                or _valid_handle(getattr(self, "_handle", None))
                or getattr(self, "_executable_pin", None) is not None
                or getattr(self, "_executable_pin_failed", False))

    def release_exited_handles(self):
        """Retry releasing native handles after the process has exited."""
        try:
            if self.poll() is None:
                return False
            return self._close_exited_handles()
        except Exception:
            return False

    def poll(self):
        if self.returncode is not None:
            self._close_exited_handles()
            return self.returncode
        if not _valid_handle(self._handle):
            raise OSError("process handle is unavailable")
        kernel32 = _kernel32()
        result = int(kernel32.WaitForSingleObject(self._handle, 0))
        if result == self._WAIT_TIMEOUT:
            return None
        if result != self._WAIT_OBJECT_0:
            raise OSError(ctypes.get_last_error(), "WaitForSingleObject failed")
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
            raise OSError(ctypes.get_last_error(), "GetExitCodeProcess failed")
        self.returncode = int(code.value)
        self._close_exited_handles()
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is not None:
            self._close_exited_handles()
            return self.returncode
        if not _valid_handle(self._handle):
            raise OSError("process handle is unavailable")
        milliseconds = self._INFINITE if timeout is None else max(
            0, min(self._INFINITE - 1, int(float(timeout) * 1000)))
        result = int(_kernel32().WaitForSingleObject(self._handle, milliseconds))
        if result == self._WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self.pid, timeout)
        if result != self._WAIT_OBJECT_0:
            raise OSError(ctypes.get_last_error(), "WaitForSingleObject failed")
        code = self.poll()
        if code is None:
            raise OSError("process signaled without an exit code")
        return code

    def terminate(self):
        if self.poll() is not None:
            return
        if not _kernel32().TerminateProcess(self._handle, 1):
            if self.poll() is None:
                raise OSError(ctypes.get_last_error(), "TerminateProcess failed")

    def __del__(self):
        try:
            if getattr(self, "_executable_pin", None) is not None:
                # Losing a caller before resume must not release an unbound pin.
                _retain_suspended_creation(self)
                return
            self._close_handle("_thread_handle")
            self._close_handle("_handle")
        except Exception:
            pass


def create_suspended_process(executable):
    """Create one exact-path executable suspended for pre-resume Job binding."""
    if (_SUSPENDED_LAUNCH_BLOCKED or sys.platform != "win32"
            or not is_fully_qualified_windows_path(executable)
            or os.path.splitext(executable)[1].lower() not in (".exe", ".com")
            or not os.path.isfile(executable)):
        return None
    info = _ProcessInformation()
    startup = _StartupInfo()
    startup.cb = ctypes.sizeof(startup)
    pin = None
    created = False
    owner = None
    try:
        # Lazy imports avoid the ProcessError/process-tree module cycle.
        from .windows_executable import pinned_executable
        environment = _suspended_environment_block()
        context = pinned_executable(executable, allow_com=True)
        pinned = context.__enter__()
        pin = context
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline([pinned]))
        kernel32 = _kernel32()
        owner = {"info": info, "pin": pin, "kernel": kernel32,
                 "returned": False}
        _PENDING_NATIVE_OWNERS.append(owner)
        created = kernel32.CreateProcessW(
            pinned, command_line, None, None, False, 0x00000004 | 0x00000400,
            environment, ntpath.dirname(pinned), ctypes.byref(startup), ctypes.byref(info))
        owner["returned"] = True
        if not created:
            if info.hProcess or info.hThread:
                _retain_suspended_creation(owner)
                pin = None
            return None
        proc = _SuspendedProcess(info)
        proc._executable_pin = pin
        pin = None
        return proc
    except BaseException as error:
        if owner is not None and not owner["returned"] and not created:
            # The output buffer stays with the pending owner; an exceptional
            # native return is not permission to close unconfirmed handles.
            _retain_suspended_creation(owner)
            pin = None
        elif (created or info.hProcess or info.hThread) and not _discard_suspended_creation(
                info, owner["kernel"] if owner is not None else None):
            _retain_suspended_creation(owner if owner is not None else (info, pin))
            pin = None
        if not isinstance(error, Exception):
            raise
        return None
    finally:
        if pin is not None:
            try:
                pin.__exit__(None, None, None)
            except BaseException:
                _retain_suspended_creation((info, pin))
        if owner is not None:
            _PENDING_NATIVE_OWNERS[:] = [item for item in _PENDING_NATIVE_OWNERS if item is not owner]


def close_job(job):
    """Close an owned Job handle without changing its process state.

    Callers use this only when no process was assigned or after a confirmed
    termination. A failed close leaves ownership with the caller for retry.
    """
    if sys.platform != "win32" or not _valid_handle(job):
        return False
    try:
        return bool(_kernel32().CloseHandle(job))
    except Exception:
        return False


def resume_suspended_process(proc):
    """Resume the retained primary thread after it has joined its Job."""
    if sys.platform != "win32":
        return False
    if "_thread_handle" in getattr(proc, "_native_close_attempted", ()):
        return False
    try:
        thread_handle = int(proc._thread_handle)
        if not _valid_handle(thread_handle):
            return False
        previous_count = int(_kernel32().ResumeThread(thread_handle))
        if previous_count != 1:
            return False
        if not proc._close_handle("_thread_handle"):
            return False
        return _release_suspended_pin(proc)
    except Exception:
        return False


def terminate_job(job):
    """Terminate the Job and release the handle (legacy ownership contract)."""
    if sys.platform != "win32" or not _valid_handle(job):
        return False
    kernel32 = None
    terminated = closed = False
    try:
        kernel32 = _kernel32()
        terminated = bool(kernel32.TerminateJobObject(job, 0))
    except Exception:
        pass
    finally:
        if kernel32 is not None:
            try:
                closed = bool(kernel32.CloseHandle(job))
            except Exception:
                pass
    return terminated and closed


def terminate_job_preserving_handle(job):
    """Terminate a Job without closing it, for callers retaining failed ownership."""
    if sys.platform != "win32" or not _valid_handle(job):
        return False
    try:
        return bool(_kernel32().TerminateJobObject(job, 0))
    except Exception:
        return False

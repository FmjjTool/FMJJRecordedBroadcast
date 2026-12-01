# -*- coding: utf-8 -*-
"""Windows Job Object 进程树管理（父关子关）。

把子进程纳入 Job Object（KILL_ON_JOB_CLOSE）后：
- 本软件退出（Job 句柄随进程关闭）→ 整棵子进程树一并结束
- 主动 TerminateJobObject → 整棵子进程树立即结束
"""

import ctypes
from ctypes import wintypes
import sys

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = (
        ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
    )
    for name, arguments, result in signatures:
        function = getattr(kernel32, name)
        function.argtypes = arguments
        function.restype = result
    return kernel32


def _valid_handle(handle):
    return (type(handle) is int and 0 < handle
            < (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1)


def create_kill_job():
    """创建「句柄关闭即杀全树」的 Job Object，失败返回 None。"""
    if sys.platform != "win32":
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
    try:
        kernel32 = _kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not _valid_handle(job):
            job = None
            return None
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
                job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info), ctypes.sizeof(info)):
            return None
        result, job = job, None
        return result
    except Exception:
        return None
    finally:
        if job is not None and kernel32 is not None:
            try:
                kernel32.CloseHandle(job)
            except Exception:
                pass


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


def terminate_job(job):
    """终止整棵进程树并释放句柄。"""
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

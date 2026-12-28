"""Coordinate the local Dolt service between independent Windows entry processes.

Only discovery, startup and release are serialized. Each top-level client keeps
a handle to the same kill-on-close Job. Workers inherit neither handle nor lock.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes as w
from functools import lru_cache
import os
import re
import uuid


@lru_cache(maxsize=1)
def _kernel():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, args, result in (
        ("CreateMutexW", [ctypes.c_void_p, w.BOOL, w.LPCWSTR], w.HANDLE),
        ("WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD),
        ("ReleaseMutex", [w.HANDLE], w.BOOL),
        ("OpenJobObjectW", [w.DWORD, w.BOOL, w.LPCWSTR], w.HANDLE),
        ("OpenProcess", [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
        ("IsProcessInJob", [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)], w.BOOL),
        ("QueryFullProcessImageNameW", [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)], w.BOOL),
        ("CloseHandle", [w.HANDLE], w.BOOL),
    ):
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = args, result
    return dll


@contextmanager
def server_gate(port: int, timeout: float):
    """Guard the same TCP endpoint across sessions. Never hold this during collection."""
    if os.name != "nt":
        yield
        return
    wait_ms = int(min(120, max(0, timeout)) * 1000)
    kernel = _kernel()
    handle = kernel.CreateMutexW(None, False, rf"Global\FengMingToolbox.Dolt.Start.{port}")
    if not handle:
        raise RuntimeError("无法建立 Dolt 启停锁")
    try:
        # WAIT_ABANDONED also grants ownership. Always recheck the service and markers.
        if kernel.WaitForSingleObject(handle, wait_ms) not in (0, 0x80):
            raise RuntimeError("等待 Dolt 启停锁超时或失败")
        try:
            yield
        finally:
            if not kernel.ReleaseMutex(handle):
                raise RuntimeError("Dolt 启停锁释放失败")
    finally:
        kernel.CloseHandle(handle)


def new_job_name() -> str:
    return rf"Global\FengMingToolbox.Dolt.Job.{uuid.uuid4().hex}"


def _open_job(name: str):
    if type(name) is not str or not re.fullmatch(r"Global\\FengMingToolbox\.Dolt\.Job\.[0-9a-f]{32}", name):
        raise RuntimeError("Dolt 服务进程树标记无效")
    # JOB_OBJECT_QUERY only. A consumer cannot terminate or modify this Job.
    job = _kernel().OpenJobObjectW(0x0004, False, name)
    if not job and ctypes.get_last_error() != 2:  # ERROR_FILE_NOT_FOUND
        raise RuntimeError("无法核实 Dolt 服务进程树")
    return job


def job_exists(name: str) -> bool:
    job = _open_job(name)
    if not job:
        return False
    _kernel().CloseHandle(job)
    return True


def join_job(name: str, pid: int, executable):
    """Retain only a live Job containing the registered Dolt process at the configured path."""
    if type(pid) is not int or not 0 < pid < 2**32:
        raise RuntimeError("Dolt 服务进程标记无效")
    job = _open_job(name)
    if not job:
        return None
    kernel = _kernel()
    process = None
    try:
        process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        member = w.BOOL()
        path = ctypes.create_unicode_buffer(32768)
        size = w.DWORD(len(path))
        if (not process or not kernel.IsProcessInJob(process, job, ctypes.byref(member))
                or not member.value
                or not kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
                or os.path.normcase(path.value) != os.path.normcase(os.path.abspath(executable))):
            raise RuntimeError("Dolt 服务进程与登记的进程树不一致")
        result, job = job, None
        return result
    finally:
        if process:
            kernel.CloseHandle(process)
        if job:
            kernel.CloseHandle(job)

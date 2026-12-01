"""Owned proxy child: suspended creation, Job assignment, then primary resume.

Uses the shared Job API without changing existing launchers or their lifetime.
Only the Popen returned by this module is eligible for its failure cleanup.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys

from toolbox import process_tree
from . import install, launch_guard, settings, snapshot

CHILD_ENV_KEYS = frozenset({"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA",
                            "APPDATA", "USERPROFILE", "PROGRAMDATA", "COMSPEC", "PATHEXT"})


class ProcessError(RuntimeError):
    def __init__(self, message, *, cleanup_incomplete=False):
        super().__init__(message)
        self.cleanup_incomplete = cleanup_incomplete


def _resume(proc):
    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                    ("thread", wintypes.DWORD), ("owner", wintypes.DWORD),
                    ("base", wintypes.LONG), ("delta", wintypes.LONG), ("flags", wintypes.DWORD)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Thread32First", "Thread32Next"):
        function = getattr(kernel, name)
        function.argtypes, function.restype = [wintypes.HANDLE, ctypes.POINTER(Entry)], wintypes.BOOL
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.ResumeThread.argtypes, kernel.ResumeThread.restype = [wintypes.HANDLE], wintypes.DWORD
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)
    if snapshot in (None, ctypes.c_void_p(-1).value):
        return False
    ids = []
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        present = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while present:
            if entry.owner == proc.pid:
                ids.append(entry.thread)
            present = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        if len(ids) != 1 or proc.poll() is not None:
            return False
        thread = kernel.OpenThread(2, False, ids[0])
        if not thread:
            return False
        try:
            return kernel.ResumeThread(thread) == 1
        finally:
            kernel.CloseHandle(thread)
    finally:
        kernel.CloseHandle(snapshot)


def stop(proc, job):
    protected = True
    if job is not None:
        protected = process_tree.terminate_job(job)
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
        except (OSError, subprocess.SubprocessError):
            raise ProcessError("代理子任务未能停止，请检查本次操作状态",
                               cleanup_incomplete=True) from None
    if not protected:
        raise ProcessError("无法确认代理进程树已全部回收，请检查本次操作状态",
                           cleanup_incomplete=True)


def _spawn_owned(argv, *, cwd, env):
    """Private Job primitive; only start() supplies reviewed production inputs."""
    if (sys.platform != "win32" or not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv)
            or not Path(argv[0]).is_absolute() or not Path(cwd).is_absolute()
            or not isinstance(env, dict)):
        raise ProcessError("当前环境无法安全创建代理子任务，已停止操作")
    job = process_tree.create_kill_job()
    if job is None:
        raise ProcessError("无法建立代理子任务保护，已停止操作")
    proc = None
    try:
        proc = subprocess.Popen(argv, executable=argv[0], cwd=cwd, env=env, shell=False,
                                creationflags=0x4 | subprocess.CREATE_NO_WINDOW,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL, close_fds=True)
        if not process_tree.assign_job(job, proc) or not _resume(proc):
            raise ProcessError("无法绑定代理子任务保护，已停止操作")
        return proc, job
    except BaseException as exc:
        stop(proc, job)
        if not isinstance(exc, Exception):
            raise
        raise ProcessError("代理子任务未能安全启动，已停止操作") from None


def _launch_inputs(argv, cwd, env):
    if (type(argv) is not list or len(argv) != 5 or type(env) is not dict
            or len(env) > len(CHILD_ENV_KEYS)
            or any(type(arg) is not str or not arg or "\x00" in arg for arg in argv)):
        raise ProcessError("代理启动参数未通过安全校验，已停止操作")
    # Take owned snapshots before validation; caller mutation cannot change the
    # executable, flags or environment between this check and CreateProcess.
    argv, env = list(argv), dict(env)
    target = launch_guard.local_path(argv[0])
    directory = launch_guard.local_path(os.fspath(cwd))
    data_dir = launch_guard.local_path(argv[2])
    runtime = launch_guard.local_path(argv[4])
    if (argv[1] != "-d" or argv[3] != "-f" or directory != settings.proxy_dir()
            or data_dir != directory
            or target != settings.bin_dir() / "mihomo.exe"):
        raise ProcessError("代理启动目标或配置路径不受控，已停止操作")
    try:
        snapshot.require(runtime)
    except snapshot.SnapshotError:
        raise ProcessError("代理运行快照未通过保护校验，已停止操作") from None
    normalized = {}
    for key, value in env.items():
        if (type(key) is not str or key.upper() not in CHILD_ENV_KEYS
                or key.upper() in normalized or type(value) is not str
                or len(value) > 32767 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ProcessError("代理子任务环境未通过安全校验，已停止操作")
        normalized[key.upper()] = value
    if sum(len(key) + len(value) + 2 for key, value in normalized.items()) > 32766:
        raise ProcessError("代理子任务环境超过上限，已停止操作")
    return [str(target), "-d", str(directory), "-f", str(runtime)], str(directory), normalized


def start(argv, *, cwd, env):
    """The only production launch boundary: pin, verify, create, bind, resume."""
    proc = job = None
    try:
        argv, cwd, env = _launch_inputs(argv, cwd, env)
        with launch_guard.locked_executable(argv[0]) as target:
            # Re-derive the image digest from the pinned publisher ZIP while
            # the exact image and every ancestor are held against replacement.
            if install.require_verified_core(target) != target:
                raise ProcessError("代理内核未通过完整性校验，已停止操作")
            snapshot.require(argv[4])
            proc, job = _spawn_owned(argv, cwd=cwd, env=env)
        return proc, job
    except BaseException as exc:
        if proc is not None or job is not None:
            stop(proc, job)
        if isinstance(exc, ProcessError) or not isinstance(exc, Exception):
            raise
        raise ProcessError("代理启动文件或保护未通过校验，已停止操作") from None

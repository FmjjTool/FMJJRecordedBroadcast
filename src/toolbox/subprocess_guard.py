"""Bounded, shell-free execution of an explicitly selected local program.

Callers own the executable's provenance and the command's business policy. This
module enforces resource and lifecycle limits; it never logs argv or child data.
"""
from __future__ import annotations

import codecs
import ctypes
from ctypes import wintypes
import io
import math
import os
from pathlib import Path
import queue
import signal
import stat
import subprocess
import threading
import time

from .process_tree import (assign_job, close_job, create_kill_job,
                           terminate_job_preserving_handle)


_BLOCKED = threading.Event()
_RETAINED = []
_PENDING = []


class ProcessError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        messages = {
            "input": "外部程序参数无效", "start": "外部程序启动失败",
            "timeout": "外部程序执行超时", "cancelled": "已停止外部程序",
            "output": "外部程序输出超过安全上限",
            "pipe": "外部程序管道读取或写入失败",
            "tree": "无法建立外部程序进程树保护",
            "cleanup": "外部程序收尾失败", "exit": "外部程序执行失败",
        }
        super().__init__(messages.get(reason, "外部程序执行失败"))


def system_executable(relative: str) -> Path:
    """Resolve an OS component without PATH, COMSPEC or SystemRoot input."""
    if os.name != "nt" or relative not in {"cmd.exe", "WindowsPowerShell/v1.0/powershell.exe"}:
        raise ProcessError("input")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_dir = kernel.GetSystemDirectoryW
    get_dir.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    get_dir.restype = wintypes.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    size = get_dir(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise ProcessError("start")
    path = Path(buffer.value) / relative
    if not path.is_absolute() or not path.is_file():
        raise ProcessError("start")
    return path


def _resume_windows(proc):
    """Resume only the primary thread of our newly suspended child."""
    if _BLOCKED.is_set():
        raise ProcessError("cleanup")
    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD),
                    ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    definitions = (
        ("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        ("Thread32First", [wintypes.HANDLE, ctypes.POINTER(Entry)], wintypes.BOOL),
        ("Thread32Next", [wintypes.HANDLE, ctypes.POINTER(Entry)], wintypes.BOOL),
        ("OpenThread", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
    )
    for name, args, result in definitions:
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    snapshot = kernel.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise ProcessError("tree")
    owner = {"kernel": kernel, "snapshot": snapshot, "thread": None}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(entry)
        found = []
        valid = kernel.Thread32First(snapshot, ctypes.byref(entry))
        while valid:
            if entry.th32OwnerProcessID == proc.pid:
                found.append(entry.th32ThreadID)
            entry.dwSize = ctypes.sizeof(entry)
            valid = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18 or len(found) != 1:  # ERROR_NO_MORE_FILES
            raise ProcessError("tree")
        thread = kernel.OpenThread(2, False, found[0])  # THREAD_SUSPEND_RESUME
        if not thread:
            raise ProcessError("tree")
        owner["thread"] = thread
        if kernel.ResumeThread(thread) != 1:
            raise ProcessError("tree")
    finally:
        cleanup_ok = True
        for name in ("thread", "snapshot"):
            handle = owner[name]
            if handle is not None:
                try:
                    if kernel.CloseHandle(handle):
                        owner[name] = None
                    else:
                        cleanup_ok = False
                except BaseException:
                    cleanup_ok = False
        if not cleanup_ok:
            # Each numeric HANDLE was attempted once. Do not retry an
            # interrupted close after the value could have been reused.
            _RETAINED.append(owner)
            _BLOCKED.set()
            raise ProcessError("cleanup")


def run(cmd, *, timeout, cwd=None, env=None, input=None, stdin_file=None, capture_output=False,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False, encoding="utf-8",
        errors="replace", check=False, creationflags=0, cancel=None,
        on_stdout=None, on_stderr=None, max_output_bytes=8 * 1024 * 1024):
    """Run with a combined byte budget, quiet-child cancellation and tree cleanup.

    Line callbacks receive decoded lines (including their newline) on the calling
    thread. Binary capture remains byte-for-byte. Failure messages contain no
    command or child output. Process creation itself is an OS blocking call.
    stdin_file accepts only a caller-owned, read-only binary regular-file stream,
    mutually exclusive with input. Its native descriptor offset is used without
    seeking or closing the caller's stream. The caller owns native access rights
    and file identity protection; a Python read-only wrapper does not prove them.
    """
    if _BLOCKED.is_set():
        raise ProcessError("cleanup")
    if (not isinstance(cmd, (list, tuple)) or not cmd or len(cmd) > 512
            or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 86400
            or type(max_output_bytes) is not int or not 0 < max_output_bytes <= 64 * 1024 * 1024
            or stdout not in (subprocess.PIPE, subprocess.DEVNULL)
            or stderr not in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT)
            or type(creationflags) is not int or creationflags not in (0, 0x08000000)):
        raise ProcessError("input")
    try:
        args = [os.fspath(item) for item in cmd]
        if any(not isinstance(item, str) or "\x00" in item for item in args):
            raise ValueError
        executable = Path(args[0])
        if not executable.is_absolute() or not executable.is_file():
            raise ValueError
        if os.name == "nt" and executable.suffix.lower() != ".exe":
            raise ValueError
        args[0] = str(executable.resolve(strict=True))
        directory = Path(cwd).resolve(strict=True) if cwd is not None else executable.parent.resolve(strict=True)
        if not directory.is_dir() or sum(len(item) + 1 for item in args) > 30000:
            raise ValueError
        payload = input.encode(encoding, errors) if isinstance(input, str) else input
        if payload is not None and (not isinstance(payload, bytes) or len(payload) > 8 * 1024 * 1024):
            raise ValueError
        if stdin_file is not None:
            if input is not None or type(stdin_file) not in (io.FileIO, io.BufferedReader):
                raise ValueError
            raw = stdin_file.raw if type(stdin_file) is io.BufferedReader else stdin_file
            if (type(raw) is not io.FileIO or stdin_file.closed or raw.closed
                    or not stdin_file.readable() or stdin_file.writable() or not stdin_file.seekable()
                    or not raw.readable() or raw.writable() or not raw.seekable()
                    or not stat.S_ISREG(os.fstat(raw.fileno()).st_mode)):
                raise ValueError
        codecs.lookup(encoding)
    except (OSError, ValueError, TypeError, LookupError):
        raise ProcessError("input") from None
    if cancel is not None and cancel():
        raise ProcessError("cancelled")
    deadline = time.monotonic() + timeout
    job = proc = None
    threads = []
    failures = []
    stopped = threading.Event()
    chunks = queue.Queue(maxsize=16)
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    pending = {"stdout": "", "stderr": ""}
    decoders = {key: codecs.getincrementaldecoder(encoding)(errors=errors) for key in buffers}
    total = 0
    tree_stopped = False
    cleanup_ok = True
    spawn_owner = None

    def stop_owned_tree():
        nonlocal tree_stopped
        if tree_stopped:
            return True
        try:
            if job is not None:
                tree_stopped = bool(terminate_job_preserving_handle(job))
            elif proc is not None and os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                tree_stopped = True
            else:
                tree_stopped = True
        except Exception:
            return False
        return tree_stopped

    def read_pipe(pipe, name):
        try:
            read = getattr(pipe, "read1", pipe.read)
            while not stopped.is_set():
                block = read(65536)
                if not block:
                    break
                if not isinstance(block, bytes):
                    raise ValueError
                while not stopped.is_set():
                    try:
                        chunks.put((name, block), timeout=0.05)
                        break
                    except queue.Full:
                        continue
        except BaseException:
            if not stopped.is_set():
                failures.append("pipe")

    def write_input():
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except BaseException:
            if not stopped.is_set():
                failures.append("pipe")

    def deliver(name, block, final=False):
        callback = on_stdout if name == "stdout" else on_stderr
        if callback is None:
            return
        value = pending[name] + decoders[name].decode(block, final=final)
        lines = value.splitlines(keepends=True)
        pending[name] = ""
        if lines and not lines[-1].endswith(("\n", "\r")) and not final:
            pending[name] = lines.pop()
        if len(pending[name]) > 65536 or any(len(line) > 65536 for line in lines):
            raise ProcessError("output")
        for line in lines:
            callback(line)

    try:
        child_stdin = stdin_file if stdin_file is not None else (subprocess.PIPE if payload is not None else subprocess.DEVNULL)
        kwargs = dict(cwd=str(directory), env=env, stdin=child_stdin,
                      stdout=stdout, stderr=stderr, shell=False, close_fds=True)
        if os.name == "nt":
            job = create_kill_job()
            if job is None:
                raise ProcessError("tree")
            kwargs["creationflags"] = creationflags | 0x08000000 | 4
        else:
            kwargs["start_new_session"] = True
        spawn_owner = {"job": job, "proc": None, "threads": threads,
                       "returned": False}
        _PENDING.append(spawn_owner)
        try:
            proc = subprocess.Popen(args, **kwargs)
            spawn_owner["proc"] = proc
            spawn_owner["returned"] = True
        except OSError:
            raise ProcessError("start") from None
        if os.name == "nt":
            if not assign_job(job, proc):
                raise ProcessError("tree")
            if time.monotonic() >= deadline:
                raise ProcessError("timeout")
            if cancel is not None and cancel():
                raise ProcessError("cancelled")
            _resume_windows(proc)
        for name in buffers:
            pipe = getattr(proc, name)
            if pipe is not None:
                thread = threading.Thread(target=read_pipe, args=(pipe, name), daemon=True)
                threads.append(thread)
                thread.start()
        if payload is not None:
            thread = threading.Thread(target=write_input, daemon=True)
            threads.append(thread)
            thread.start()
        while True:
            if cancel is not None and cancel():
                raise ProcessError("cancelled")
            if time.monotonic() >= deadline:
                raise ProcessError("timeout")
            if failures:
                raise ProcessError(failures[0])
            # A grandchild may retain inherited stdout/stderr after the direct
            # child has exited. End our tree now, before waiting for pipe EOF.
            if proc.poll() is not None and not stop_owned_tree():
                raise ProcessError("cleanup")
            try:
                name, block = chunks.get(timeout=min(0.05, max(0.001, deadline - time.monotonic())))
            except queue.Empty:
                if all(not thread.is_alive() for thread in threads) and proc.poll() is not None:
                    break
                continue
            total += len(block)
            if total > max_output_bytes:
                raise ProcessError("output")
            buffers[name].extend(block)
            deliver(name, block)
        if failures:
            raise ProcessError(failures[0])
        for name in buffers:
            deliver(name, b"", final=True)
        try:
            returncode = proc.wait(timeout=max(0.001, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise ProcessError("timeout") from None
        if check and returncode:
            raise ProcessError("exit")
    finally:
        stopped.set()
        if spawn_owner is not None and not spawn_owner["returned"]:
            cleanup_ok = False
        try:
            cleanup_ok = stop_owned_tree() and cleanup_ok
        except BaseException:
            cleanup_ok = False
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
            except BaseException:
                cleanup_ok = False
        threads_stopped = True
        for thread in threads:
            try:
                thread.join(timeout=2)
            except BaseException:
                threads_stopped = False
        try:
            if any(thread.is_alive() for thread in threads):
                threads_stopped = False
        except BaseException:
            threads_stopped = False
        if not threads_stopped:
            cleanup_ok = False
        elif proc is not None:
            for name in ("stdin", "stdout", "stderr"):
                pipe = getattr(proc, name)
                if pipe is not None:
                    try:
                        pipe.close()
                    except BaseException:
                        cleanup_ok = False
        # Close also attempts KILL_ON_JOB_CLOSE when explicit termination failed.
        # Only a confirmed close releases ownership; otherwise retain the handle.
        if job is not None:
            try:
                if close_job(job):
                    job = None
                else:
                    cleanup_ok = False
            except BaseException:
                cleanup_ok = False
        if not cleanup_ok:
            owner = spawn_owner if spawn_owner is not None else {}
            owner.update(job=job, proc=proc, threads=tuple(threads))
            _RETAINED.append(owner)
            _BLOCKED.set()
        if spawn_owner is not None:
            _PENDING[:] = [item for item in _PENDING if item is not spawn_owner]
        if not cleanup_ok:
            raise ProcessError("cleanup") from None
    output = {name: (bytes(data).decode(encoding, errors) if text else bytes(data))
              for name, data in buffers.items()}
    return subprocess.CompletedProcess([], returncode, output["stdout"], output["stderr"])

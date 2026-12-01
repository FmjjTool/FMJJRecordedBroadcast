"""Bounded fixed-operation workers owned by the dedicated WebUI process.

This is process lifecycle isolation, not a filesystem or network sandbox. Only
the Bilibili room probe is admitted. A failed stop keeps its slot quarantined.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from toolbox.process_tree import assign_job, create_kill_job
from toolbox.subprocess_guard import _resume_windows
from toolbox.webui.errors import ApiError
from toolbox.webui.privacy import public_payload

_FLAG = "--webui-isolated-worker"
_OPERATION = "record_inspect_bili"
_MAX_INPUT = 16 * 1024
_MAX_OUTPUT = 1024 * 1024
_RESULT_KEYS = {"platform", "room", "name", "live", "online", "title",
                "qualities", "stream", "error"}


class IsolatedCallError(ApiError):
    def __init__(self, reason):
        self.reason = reason
        messages = {"input": "房间探测参数无效", "start": "房间探测进程启动失败",
                    "timeout": "房间探测超过总时限", "cancelled": "房间探测已停止",
                    "output": "房间探测输出超过安全上限", "protocol": "房间探测响应无效",
                    "exit": "房间探测执行失败", "tree": "无法建立房间探测进程树保护",
                    "cleanup": "房间探测进程停止未确认，执行槽位已保留",
                    "busy": "房间探测并发已满，请稍后重试", "closed": "房间探测服务已停止"}
        status = 429 if reason == "busy" else 504 if reason == "timeout" else 503
        if reason == "input":
            status = 400
        super().__init__(messages.get(reason, "房间探测执行失败"), status)


def validate_payload(payload):
    if (type(payload) is not dict or set(payload) != {"platform", "room"} or
            type(payload.get("platform")) is not str or payload["platform"] != "bili" or
            type(payload.get("room")) is not str or
            not 0 < len(payload["room"]) <= 2048):
        raise IsolatedCallError("input")
    room = payload["room"].strip()
    if not room or any(ord(char) < 32 for char in room):
        raise IsolatedCallError("input")
    return {"platform": "bili", "room": room}


def decode_json(data, limit):
    """Small exact JSON protocol: no duplicates, constants or deep structures."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError()
            result[key] = value
        return result

    def integer(value):
        if len(value) > 128:
            raise ValueError()
        return int(value)

    def constant(_):
        raise ValueError()

    if type(data) not in (bytes, bytearray) or not 0 < len(data) <= limit:
        raise IsolatedCallError("protocol")
    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                            parse_int=integer, parse_constant=constant)
        pending = [(result, 0)]
        nodes = 0
        while pending:
            item, depth = pending.pop()
            nodes += 1
            if depth > 12 or nodes > 4096:
                raise ValueError()
            if type(item) is dict:
                if len(item) > 256:
                    raise ValueError()
                pending.extend((value, depth + 1) for value in item.values())
            elif type(item) is list:
                if len(item) > 256:
                    raise ValueError()
                pending.extend((value, depth + 1) for value in item)
            elif type(item) is float and not math.isfinite(item):
                raise ValueError()
        return result
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise IsolatedCallError("protocol") from None


def validate_result(value):
    if (type(value) is not dict or set(value) != _RESULT_KEYS or
            type(value["platform"]) is not str or value["platform"] != "bili" or
            type(value["online"]) is not int or
            not 0 <= value["online"] <= 2 ** 63 - 1 or
            any(type(value[key]) is not bool for key in ("live", "stream")) or
            type(value["qualities"]) is not list or len(value["qualities"]) > 64):
        raise IsolatedCallError("protocol")
    for text in [value[key] for key in ("room", "name", "title", "error")] + value["qualities"]:
        if type(text) is not str or len(text) > 65536:
            raise IsolatedCallError("protocol")
    return public_payload(value)


@dataclass(eq=False)
class _OwnedCall:
    cancel: threading.Event = field(default_factory=threading.Event)
    lifecycle: threading.RLock = field(default_factory=threading.RLock)
    proc: object = None
    job: object = None
    threads: list = field(default_factory=list)
    output: bytearray = field(default_factory=bytearray)
    overflow: threading.Event = field(default_factory=threading.Event)
    pipe_error: threading.Event = field(default_factory=threading.Event)
    reader_done: threading.Event = field(default_factory=threading.Event)
    cleaned: bool = False


class IsolatedCalls:
    def __init__(self, *, timeout=30.0, max_active=4, max_output_bytes=_MAX_OUTPUT):
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or
                not 0 < timeout <= 300 or type(max_active) is not int or
                not 1 <= max_active <= 4 or type(max_output_bytes) is not int or
                not 1024 <= max_output_bytes <= _MAX_OUTPUT):
            raise IsolatedCallError("input")
        self._timeout = float(timeout)
        self._max_active = max_active
        self._max_output = max_output_bytes
        self._lock = threading.Lock()
        self._calls = set()
        self._closed = False

    @property
    def active_count(self):
        with self._lock:
            return len(self._calls)

    def _command(self):
        executable = str(Path(sys.executable).resolve())
        if getattr(sys, "frozen", False):
            return [executable, _FLAG]
        return [executable, str(Path(__file__).resolve().parents[3] / "main.py"), _FLAG]

    def _environment(self):
        allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "APPDATA",
                   "LOCALAPPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PROGRAMDATA",
                   "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
                   "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _checkpoint(self, owned, deadline, cancel):
        try:
            cancelled = owned.cancel.is_set() or (cancel is not None and bool(cancel()))
        except Exception:
            cancelled = True
        if cancelled:
            raise IsolatedCallError("cancelled")
        if time.monotonic() >= deadline:
            raise IsolatedCallError("timeout")

    def _read(self, owned):
        try:
            while True:
                block = owned.proc.stdout.read(65536)
                if not block:
                    break
                if len(block) > self._max_output - len(owned.output):
                    owned.overflow.set()
                elif not owned.overflow.is_set():
                    owned.output.extend(block)
        except (OSError, ValueError):
            owned.pipe_error.set()
        finally:
            owned.reader_done.set()

    @staticmethod
    def _write(owned, data):
        try:
            offset = 0
            while offset < len(data):
                written = owned.proc.stdin.write(data[offset:])
                if not written:
                    raise OSError()
                offset += written
            owned.proc.stdin.close()
        except (OSError, ValueError):
            owned.pipe_error.set()

    @staticmethod
    def _stop_job(owned, until):
        """Retain the Job handle until its active process count reaches zero."""
        if owned.job is None:
            return True
        class Accounting(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]
        try:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateJobObject.restype = wintypes.BOOL
            kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                         wintypes.DWORD, ctypes.c_void_p]
            kernel.QueryInformationJobObject.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            kernel.TerminateJobObject(owned.job, 1)
            while True:
                account = Accounting()
                if not kernel.QueryInformationJobObject(owned.job, 1, ctypes.byref(account), ctypes.sizeof(account), None):
                    return False
                if account.active == 0:
                    if not kernel.CloseHandle(owned.job):
                        return False
                    owned.job = None
                    return True
                if time.monotonic() >= until:
                    return False
                time.sleep(.01)
        except Exception:
            return False

    def _cleanup(self, owned):
        # This short cleanup allowance never grants additional business time.
        with owned.lifecycle:
            if owned.cleaned:
                return True
            until = time.monotonic() + 2.0
            tree_stopped = self._stop_job(owned, until)
            proc = owned.proc
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=max(.01, until - time.monotonic()))
                except Exception:
                    return False
                for thread in owned.threads:
                    if thread.ident is not None:
                        thread.join(max(0, until - time.monotonic()))
                if any(thread.is_alive() for thread in owned.threads):
                    return False
                for stream in (proc.stdin, proc.stdout):
                    try:
                        if stream is not None:
                            stream.close()
                    except (OSError, ValueError):
                        return False
            if not tree_stopped:
                return False
            owned.cleaned = True
            return True

    def _release(self, owned):
        with self._lock:
            self._calls.discard(owned)

    def call(self, operation, payload, *, cancel=None):
        deadline = time.monotonic() + self._timeout
        if type(operation) is not str or operation != _OPERATION:
            raise IsolatedCallError("input")
        payload = validate_payload(payload)
        try:
            data = json.dumps({"version": 1, "operation": operation, "payload": payload},
                              ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError):
            raise IsolatedCallError("input") from None
        if len(data) > _MAX_INPUT:
            raise IsolatedCallError("input")
        owned = _OwnedCall()
        with self._lock:
            if self._closed:
                raise IsolatedCallError("closed")
            if len(self._calls) >= self._max_active:
                raise IsolatedCallError("busy")
            self._calls.add(owned)
        try:
            with owned.lifecycle:
                self._checkpoint(owned, deadline, cancel)
                if os.name != "nt":
                    raise IsolatedCallError("tree")
                owned.job = create_kill_job()
                if owned.job is None:
                    raise IsolatedCallError("tree")
                try:
                    owned.proc = subprocess.Popen(self._command(), shell=False, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                        cwd=str(Path(__file__).resolve().parents[3]), env=self._environment(),
                        creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004)  # CREATE_SUSPENDED
                except (OSError, ValueError):
                    raise IsolatedCallError("start") from None
                if not assign_job(owned.job, owned.proc):
                    raise IsolatedCallError("tree")
                self._checkpoint(owned, deadline, cancel)
                try:
                    _resume_windows(owned.proc)
                except Exception:
                    raise IsolatedCallError("tree") from None
                owned.threads = [threading.Thread(target=self._read, args=(owned,), daemon=True),
                                 threading.Thread(target=self._write, args=(owned, data), daemon=True)]
                try:
                    for thread in owned.threads:
                        thread.start()
                except Exception:
                    raise IsolatedCallError("start") from None
            while True:
                self._checkpoint(owned, deadline, cancel)
                if owned.overflow.is_set():
                    raise IsolatedCallError("output")
                if owned.pipe_error.is_set():
                    raise IsolatedCallError("protocol")
                if owned.proc.poll() is not None and owned.reader_done.is_set():
                    break
                time.sleep(.01)
            if owned.proc.returncode != 0:
                raise IsolatedCallError("exit")
            envelope = decode_json(owned.output, self._max_output)
            if (type(envelope) is not dict or set(envelope) != {"version", "ok", "result"} or
                    type(envelope["version"]) is not int or envelope["version"] != 1 or
                    envelope["ok"] is not True):
                raise IsolatedCallError("protocol")
            result = validate_result(envelope["result"])
            self._checkpoint(owned, deadline, cancel)
            return result
        except IsolatedCallError:
            raise
        except Exception:
            raise IsolatedCallError("exit") from None
        finally:
            if self._cleanup(owned):
                self._release(owned)
            else:
                raise IsolatedCallError("cleanup") from None

    def close(self):
        with self._lock:
            self._closed = True
            calls = tuple(self._calls)
        for owned in calls:
            owned.cancel.set()
        for owned in calls:
            if self._cleanup(owned):
                self._release(owned)

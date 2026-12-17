"""L3 read-only migration comparisons in one owned, bounded worker.

There is no persistent state and no writer. Results describe the two files at
inspection time only; sampled equality never authorizes deletion or replacement.
The caller runs this synchronous service off the UI thread. All user-path I/O
takes place inside the terminable worker, never in the supervising thread.
"""
from __future__ import annotations

import json
import math
import ntpath
import os
from pathlib import PureWindowsPath
import re
import subprocess
import sys
import threading
import time

from .date_folders import is_date_folder
from .media_file_guard import valid_name, validate_relative_paths

MAX_SECONDS = 20.0
MAX_SAMPLE_BYTES = 2 * 1024 * 1024
SAMPLE_SEGMENTS = 16
SAMPLE_BYTES = 128 * 1024
_FLAG = "--migrate-compare-worker"
_MAX_REQUEST = 64 * 1024
_MAX_REPLY = 2048
_SLOT = threading.BoundedSemaphore(1)
_QUARANTINED = []
_STATUSES = frozenset({"size_different", "sample_different", "sample_equal",
                       "equal", "timeout", "unavailable", "cancelled"})
_REASONS = frozenset({"size", "content", "sample", "full", "timeout",
                      "cancelled", "busy", "input", "unsafe", "unreadable",
                      "changed", "resources", "start", "protocol", "cleanup"})
_STATE_NAMES = frozenset({
    ".git", ".codex", ".ssh", "appdata", "programdata", "windows", "system32",
    "syswow64", "config", "configs", "configuration", "settings", "auth",
    "log", "logs", "cache", "caches",
})
_STATE_WORDS = re.compile(
    r"cookie|credential|password|secret|token|storage[\W_]*state|tcdoc[\W_]*state"
    r"|profile|browser|session|login|oauth|accounts?|(?:^|[\W_])config(?:[\W_]|$)"
    r"|(?:^|[\W_])settings(?:[\W_]|$)|账号|账户|凭据|登录|会话|配置", re.I)
_STATUS_REASONS = {
    "size_different": {"size"}, "sample_different": {"content"},
    "sample_equal": {"sample"}, "equal": {"full"},
    "timeout": {"timeout"}, "cancelled": {"cancelled"},
    "unavailable": _REASONS - {"size", "content", "sample", "full", "timeout", "cancelled"},
}


class _Interrupted(Exception):
    pass


def protected_component(name):
    """Conservative policy for this inspection; never imports state readers."""
    if type(name) is not str:
        return True
    return (name.casefold() in _STATE_NAMES or bool(_STATE_WORDS.search(name))
            or ".fmjj-" in name.casefold())


def validate_root(root):
    """Pure lexical validation; no filesystem probing or normalization I/O."""
    if (type(root) is not str or not 1 <= len(root) <= 16000
            or root != root.strip() or not re.match(r"^[A-Za-z]:[\\/]", root)):
        raise ValueError("unsafe")
    parsed = PureWindowsPath(root)
    if (not re.fullmatch(r"[A-Za-z]:", parsed.drive) or len(parsed.parts) > 64
            or any(not valid_name(part) or protected_component(part)
                   or any(ord(char) == 127 for char in part) for part in parsed.parts[1:])):
        raise ValueError("unsafe")
    return ntpath.normpath(root)


def validate_relative_path(relative_path):
    """Accept a date-folder path; comparison additionally requires a leaf."""
    try:
        value = validate_relative_paths([relative_path], max_files=1)[0]
    except (ValueError, TypeError):
        raise ValueError("unsafe") from None
    parts = value.split("/")
    if (len(parts) > 32 or not is_date_folder(parts[0])
            or any(protected_component(part) or any(ord(char) == 127 for char in part)
                   for part in parts)):
        raise ValueError("unsafe")
    return value


def _request(source_root, target_root, relative_path):
    source, target = validate_root(source_root), validate_root(target_root)
    if (ntpath.splitdrive(source)[0].casefold() == ntpath.splitdrive(target)[0].casefold()
            and ntpath.commonpath([source.casefold(), target.casefold()])
            in (source.casefold(), target.casefold())):
        raise ValueError("unsafe")
    relative = validate_relative_path(relative_path)
    if len(relative.split("/")) < 2:
        raise ValueError("unsafe")
    return {"version": 1, "source_root": source, "target_root": target,
            "relative_path": relative}


def _base(status="unavailable", reason="unreadable"):
    return {"status": status, "reason": reason, "source_size": None,
            "target_size": None, "sampled_bytes": 0}


def _reply(data):
    def unique(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("protocol")
            result[key] = item
        return result
    value = json.loads(data.decode("ascii"), object_pairs_hook=unique)
    if (type(value) is not dict or set(value) != set(_base())
            or type(value.get("status")) is not str or value["status"] not in _STATUSES
            or type(value.get("reason")) is not str or value["reason"] not in _REASONS
            or any(part is not None and (type(part) is not int or not 0 <= part <= 2**63 - 1)
                   for part in (value["source_size"], value["target_size"]))
            or type(value["sampled_bytes"]) is not int
            or not 0 <= value["sampled_bytes"] <= MAX_SAMPLE_BYTES):
        raise ValueError("protocol")
    if value["reason"] not in _STATUS_REASONS[value["status"]]:
        raise ValueError("protocol")
    status, left, right, count = (value["status"], value["source_size"],
                                  value["target_size"], value["sampled_bytes"])
    if status in {"equal", "sample_equal", "sample_different", "size_different"}:
        if left is None or right is None:
            raise ValueError("protocol")
        if status == "size_different":
            if left == right or count:
                raise ValueError("protocol")
        elif left != right or count > left:
            raise ValueError("protocol")
        if status == "equal" and (left > MAX_SAMPLE_BYTES or count != left):
            raise ValueError("protocol")
        if status == "sample_equal" and (left <= MAX_SAMPLE_BYTES or count != MAX_SAMPLE_BYTES):
            raise ValueError("protocol")
        if status == "sample_different" and count == 0:
            raise ValueError("protocol")
    return value


def compare_files(source_root, target_root, relative_path, *, timeout=20.0, cancel=None):
    """Compare one same-relative-path pair using a total wall budget <=20s.

    The callback is a nonblocking cancellation signal, normally Event.is_set.
    Concurrent calls fail as busy rather than queueing behind other pairs.
    Unsupported storage, locks, unsafe paths and worker failures fail closed.
    Windows process creation/termination calls cannot themselves be preempted;
    the deadline bounds normal supervision and terminates stalled file reads.
    """
    started = time.monotonic()
    result = _base()
    if (type(timeout) not in (int, float) or not 0 < timeout <= MAX_SECONDS
            or not math.isfinite(timeout) or (cancel is not None and not callable(cancel))):
        result["reason"] = "input"
        result["elapsed_seconds"] = time.monotonic() - started
        return result
    deadline = started + timeout
    # Cleanup belongs to the same pair's budget, rather than an extra wait.
    work_deadline = deadline - min(1.5, timeout * .2)
    def cancelled():
        try:
            return cancel is not None and bool(cancel())
        except Exception:
            return True
    def finish(value):
        value["elapsed_seconds"] = round(time.monotonic() - started, 4)
        return value
    if cancelled():
        return finish(_base("cancelled", "cancelled"))
    try:
        request = _request(source_root, target_root, relative_path)
        payload = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(payload) > _MAX_REQUEST:
            raise ValueError("input")
    except (ValueError, TypeError, UnicodeError, OverflowError):
        return finish(_base(reason="unsafe"))
    if not _SLOT.acquire(blocking=False):
        return finish(_base(reason="busy"))
    process = job = None
    threads, output = [], bytearray()
    done, fault, overflow = threading.Event(), threading.Event(), threading.Event()
    pause = threading.Event()
    clean = True
    def read_output():
        try:
            while True:
                chunk = process.stdout.read(512)
                if not chunk:
                    break
                if len(chunk) > _MAX_REPLY - len(output):
                    overflow.set()
                elif not overflow.is_set():
                    output.extend(chunk)
        except (OSError, ValueError):
            fault.set()
        finally:
            done.set()
    def write_input():
        try:
            view = memoryview(payload)
            while view:
                count = process.stdin.write(view[:4096])
                if type(count) is not int or count <= 0:
                    raise OSError()
                view = view[count:]
            process.stdin.close()
        except (OSError, ValueError):
            fault.set()
    try:
        from .tcdoc.image_probe import _WindowsJob, _environment
        if time.monotonic() >= work_deadline:
            result = _base("timeout", "timeout")
        else:
            job = _WindowsJob()
            # Both executable and worker are fixed application runtime paths.
            # No stat/resolve/open of user roots happens in this supervisor.
            worker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrate_compare_worker.py")
            command = ([sys.executable, _FLAG] if getattr(sys, "frozen", False) else
                       [sys.executable, "-I", "-B", worker, "--worker"])
            if cancelled():
                raise _Interrupted("cancelled")
            if time.monotonic() >= work_deadline:
                raise _Interrupted("timeout")
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, shell=False, bufsize=0,
                cwd=os.path.dirname(worker), env=_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW | 0x00000004)
            if cancelled():
                raise _Interrupted("cancelled")
            if time.monotonic() >= work_deadline:
                raise _Interrupted("timeout")
            job.assign(process)
            for target in (read_output, write_input):
                thread = threading.Thread(target=target, daemon=True, name="migrate-compare-pipe")
                threads.append(thread)
                thread.start()
            while process.poll() is None or not done.is_set():
                if cancelled():
                    result = _base("cancelled", "cancelled")
                    break
                if time.monotonic() >= work_deadline:
                    result = _base("timeout", "timeout")
                    break
                if fault.is_set() or overflow.is_set():
                    result = _base(reason="protocol")
                    break
                pause.wait(min(.02, max(0, work_deadline - time.monotonic())))
            else:
                if cancelled():
                    result = _base("cancelled", "cancelled")
                elif time.monotonic() >= work_deadline:
                    result = _base("timeout", "timeout")
                elif process.returncode == 0 and not fault.is_set() and not overflow.is_set():
                    result = _reply(bytes(output))
                else:
                    result = _base(reason="protocol")
    except _Interrupted as interrupted:
        status = str(interrupted)
        result = _base(status, status)
    except Exception:
        result = _base(reason="resources" if process is None else "protocol")
    finally:
        try:
            if job is not None:
                clean = job.stop(deadline)
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=max(.001, deadline - time.monotonic()))
                for thread in threads:
                    thread.join(max(0, deadline - time.monotonic()))
                clean = clean and not any(thread.is_alive() for thread in threads)
                if clean:
                    for stream in (process.stdin, process.stdout):
                        if stream is not None:
                            stream.close()
        except Exception:
            clean = False
        if clean:
            _SLOT.release()
        else:
            # Retain ownership and the global slot if Windows cannot confirm
            # reaping, so repeated calls cannot accumulate unowned workers.
            _QUARANTINED.append((process, job, threads))
            result = _base(reason="cleanup")
    return finish(result)

"""Private, fixed-policy owner for TCDoc's single-handle metadata probe.

Source and verified-program pins belong to this owner until its entire native
tree and pipe/watchdog threads are gone. Uncertain cleanup quarantines the
owner, its ExitStack and its concurrency slot; it never releases reader pins.
This boundary does not authenticate arbitrary local DLLs or publishers.
"""
from __future__ import annotations

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import math
import os
from pathlib import Path
import subprocess
import threading
import time

_SLOTS = threading.BoundedSemaphore(2)
_BLOCKED = threading.Event()
_QUARANTINED = []
_MAX_OUTPUT = 4 * 1024 * 1024
_CLEANUP_SECONDS = 2.0
_DEMUXERS = {".mp4": "mov", ".mov": "mov", ".m4v": "mov", ".m4a": "mov",
             ".m4b": "mov", ".3gp": "mov", ".mkv": "matroska", ".webm": "matroska",
             ".avi": "avi", ".flv": "flv", ".ts": "mpegts", ".mts": "mpegts",
             ".m2ts": "mpegts", ".mpeg": "mpeg", ".mpg": "mpeg", ".vob": "mpeg",
             ".wmv": "asf", ".rmvb": "rm", ".amr": "amr"}
_ENTRIES = ("format=format_name,duration,size,bit_rate:format_tags=title,artist,album,date,comment:"
            "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,duration,bit_rate,sample_rate,channels:stream_tags=title,language")


class FFprobeProcessError(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__("媒体受控探测未完成")


def _arguments(path, executable, command, deadline, check):
    try:
        raw = os.fspath(executable)
        if (os.name != "nt" or type(raw) is not str or not 0 < len(raw) <= 16000
                or "\0" in raw or not Path(raw).is_absolute()
                or Path(raw).suffix.lower() != ".exe" or not isinstance(path, Path)
                or not path.is_absolute() or not callable(check)
                or type(deadline) not in (float, int) or not math.isfinite(deadline)
                or deadline - time.monotonic() > 20
                or type(command) not in (list, tuple) or len(command) != 18):
            raise ValueError
        demuxer = _DEMUXERS.get(path.suffix.lower())
        expected = [raw, "-v", "error", "-max_alloc", "67108864", "-probesize", "8388608",
                    "-analyzeduration", "5000000", "-protocol_whitelist", "fd", "-f", demuxer,
                    "-print_format", "json", "-show_entries", _ENTRIES, "fd:"]
        actual = [os.fspath(command[0]), *command[1:]]
        if (demuxer is None or any(type(x) is not str for x in actual)
                or actual != expected or sum(len(x) + 1 for x in actual) > 30000):
            raise ValueError
        return actual
    except (TypeError, ValueError, OSError):
        raise FFprobeProcessError("input") from None


class _WindowsJob:
    """Same fixed commit/process policy as TCDoc image_probe, before resume."""
    def __init__(self):
        self.handle = None
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
            ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
            ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            ("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ):
            fn = getattr(self.kernel, name)
            fn.argtypes, fn.restype = args, result
        class Basic(ctypes.Structure):
            _fields_ = [("user", ctypes.c_int64), ("job_user", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("minimum", ctypes.c_size_t),
                        ("maximum", ctypes.c_size_t), ("processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]
        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read", "write", "other", "read_bytes", "write_bytes", "other_bytes")]
        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Counters), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]
        limits = Extended()
        limits.basic.flags = 0x2000 | 0x100 | 0x200 | 0x8
        limits.basic.processes = 2
        limits.process_memory = 768 * 1024 * 1024
        limits.job_memory = 1024 * 1024 * 1024
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise FFprobeProcessError("resources")
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.kernel.CloseHandle(self.handle)
            self.handle = None
            raise FFprobeProcessError("resources")

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise FFprobeProcessError("resources")

    def resume(self, process):
        native = ctypes.WinDLL("ntdll")
        native.NtResumeProcess.argtypes = [wintypes.HANDLE]
        native.NtResumeProcess.restype = ctypes.c_long
        if native.NtResumeProcess(int(process._handle)) != 0:
            raise FFprobeProcessError("start")

    def terminate(self):
        return self.handle is None or bool(self.kernel.TerminateJobObject(self.handle, 1))

    def empty(self):
        class Account(ctypes.Structure):
            _fields_ = [(name, ctypes.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
                (name, wintypes.DWORD) for name in ("faults", "total", "active", "terminated")]
        account = Account()
        if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(account), ctypes.sizeof(account), None):
            raise FFprobeProcessError("cleanup")
        return account.active == 0

    def close(self):
        if self.handle is not None:
            if not self.kernel.CloseHandle(self.handle):
                raise FFprobeProcessError("cleanup")
            self.handle = None


class _Owner:
    def __init__(self, deadline, check):
        self.deadline, self.check = deadline, check
        self.pins = ExitStack()
        self.job = self.process = self.reader = self.watcher = self.cleaner = None
        self.stop = threading.Event()
        self.watch_done = threading.Event()
        self.read_done = threading.Event()
        self.cleanup_done = threading.Event()
        self.lock = threading.Lock()
        self.output = bytearray()
        self.failure = None
        self.stdout_closed = self.cleaned = False

    def checkpoint(self):
        if self.check():
            raise FFprobeProcessError("cancelled")
        if time.monotonic() >= self.deadline:
            raise FFprobeProcessError("timeout")
        if self.failure:
            raise FFprobeProcessError(self.failure)

    def terminate(self):
        # No waits or pipe closes here: watchdog must also work during close.
        with self.lock:
            if self.job is not None:
                self.job.terminate()
            if self.process is not None and self.process.poll() is None:
                self.process.kill()

    def watch(self):
        while not self.watch_done.wait(.02):
            if self.stop.is_set() or time.monotonic() >= self.deadline:
                self.stop.set()
                try:
                    self.terminate()
                except Exception:
                    self.failure = self.failure or "cleanup"

    def drain(self):
        try:
            while True:
                chunk = self.process.stdout.read(65536)
                if not chunk:
                    break
                if type(chunk) is not bytes:
                    raise ValueError
                if len(chunk) > _MAX_OUTPUT - len(self.output):
                    self.failure = "output"
                    self.stop.set()
                    break
                self.output.extend(chunk)
        except Exception:
            self.failure = self.failure or "pipe"
            self.stop.set()
        finally:
            try:
                self.process.stdout.close()
                self.stdout_closed = True
            except Exception:
                self.failure = self.failure or "cleanup"
            self.read_done.set()

    def start(self, path, executable, command):
        from toolbox.media_file_guard import locked_directory
        from toolbox.media_runtime import media_process_environment
        from toolbox.media_stream_process import pinned_media_executable
        self.checkpoint()
        directory = self.pins.enter_context(locked_directory(path.parent))
        source = self.pins.enter_context(directory.file(path.name))
        source.seek(0)
        verified = self.pins.enter_context(pinned_media_executable(executable, probe=True))
        if Path(verified) != Path(executable):
            raise FFprobeProcessError("input")
        command[0] = os.fspath(verified)
        environment = media_process_environment()
        self.checkpoint()
        self.job = _WindowsJob()
        self.watcher = threading.Thread(target=self.watch, daemon=True, name="tcdoc-ffprobe-deadline")
        self.watcher.start()
        self.checkpoint()
        try:
            self.process = subprocess.Popen(command, shell=False, close_fds=True, stdin=source,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                cwd=str(Path(verified).parent), env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
        except (OSError, ValueError):
            raise FFprobeProcessError("start") from None
        self.checkpoint()
        if self.stop.is_set():
            raise FFprobeProcessError("timeout")
        self.job.assign(self.process)
        self.reader = threading.Thread(target=self.drain, daemon=True, name="tcdoc-ffprobe-output")
        self.reader.start()
        self.checkpoint()
        if self.stop.is_set():
            raise FFprobeProcessError("timeout")
        self.job.resume(self.process)

    def cleanup(self):
        until = time.monotonic() + _CLEANUP_SECONDS
        try:
            self.terminate()
            if self.process is not None:
                self.process.wait(timeout=max(.001, until - time.monotonic()))
                if self.reader is not None and self.reader.ident is not None:
                    self.reader.join(max(0, until - time.monotonic()))
                    if self.reader.is_alive() or not self.stdout_closed:
                        return
                elif self.process.stdout is not None:
                    self.process.stdout.close()
                    self.stdout_closed = True
            if self.job is not None:
                while not self.job.empty():
                    if time.monotonic() >= until:
                        return
                    time.sleep(.01)
            self.watch_done.set()
            if self.watcher is not None and self.watcher.ident is not None:
                self.watcher.join(max(0, until - time.monotonic()))
                if self.watcher.is_alive():
                    return
            if self.job is not None:
                self.job.close()
            if self.process is not None:
                self.process._handle.Close()
            self.pins.close()
            self.cleaned = True
        except Exception:
            pass
        finally:
            self.cleanup_done.set()

    def close(self):
        self.stop.set()
        try:
            self.cleaner = threading.Thread(target=self.cleanup, daemon=True, name="tcdoc-ffprobe-cleanup")
            self.cleaner.start()
            # The cleanup thread itself owns pins while any close is blocked.
            self.cleaner.join(_CLEANUP_SECONDS + .25)
            cleaned = not self.cleaner.is_alive() and self.cleaned
        except BaseException:
            cleaned = False
        if not cleaned:
            _BLOCKED.set()
            _QUARANTINED.append(self)
            return False
        _SLOTS.release()
        return True


def run_ffprobe(path, executable, command, *, deadline, check):
    """Run only the existing fixed FFprobe metadata argv, never arbitrary args."""
    command = _arguments(path, executable, command, deadline, check)
    if _BLOCKED.is_set():
        raise FFprobeProcessError("cleanup")
    if not _SLOTS.acquire(blocking=False):
        raise FFprobeProcessError("busy")
    try:
        owner = _Owner(deadline, check)
    except BaseException:
        # Construction has not entered pins or created a child yet.
        _SLOTS.release()
        raise
    error = None
    try:
        owner.start(path, executable, command)
        while owner.process.poll() is None or not owner.read_done.is_set():
            owner.checkpoint()
            time.sleep(.01)
        owner.checkpoint()
        if owner.process.returncode != 0:
            raise FFprobeProcessError("exit")
    except BaseException as exc:
        error = exc
    cleaned = owner.close()
    if error is not None:
        raise error
    if not cleaned:
        raise FFprobeProcessError("cleanup")
    return bytes(owner.output)

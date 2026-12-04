"""Owned streaming media processes, with no persistent child diagnostics.

This is a lifecycle boundary, not a network or output-file policy. Callers own
input authorization, secret-free argv and output capabilities. Windows children
are suspended until assigned to a kill-on-close Job. The selected executable
and its ancestor directories remain pinned through creation. Local DLL contents
remain part of the user's existing local-software trust decision.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import subprocess
import threading
import time
from contextlib import contextmanager

from .media_runtime import (media_process_environment, verify_media_executable,
                            verify_media_preview_executable)
from .process_tree import (assign_job, close_job, create_kill_job,
                           terminate_job_preserving_handle)
from .subprocess_guard import ProcessError, _resume_windows
from .windows_executable import WindowsExecutablePin as _ExecutablePin

_BLOCKED = threading.Event()
_RETAINED = []


@contextmanager
def pinned_media_executable(executable, *, probe=False):
    """Hold the selected local program and directories through a bounded call.

    The caller still owns argv policy, process limits and file capabilities.
    This pin does not authenticate publishers or an arbitrary DLL closure.
    """
    if _BLOCKED.is_set():
        raise ProcessError('cleanup')
    if os.name != 'nt':
        raise ProcessError('start')
    try:
        raw = os.fspath(executable)
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            raise ValueError
        pin = _ExecutablePin(raw)
    except ProcessError:
        raise
    except Exception:
        raise ProcessError('start') from None
    retain = False
    try:
        try:
            verified = verify_media_executable(raw, probe=probe)
        except Exception:
            raise ProcessError('start') from None
        yield verified
    except ProcessError as error:
        if error.reason == 'cleanup':
            retain = True
            _BLOCKED.set()
            _RETAINED.append(pin)
        raise
    finally:
        if not retain:
            try:
                closed = pin.close()
            except BaseException:
                closed = False
            if not closed:
                _BLOCKED.set()
                _RETAINED.append(pin)
                raise ProcessError('cleanup') from None


class OwnedMediaProcess:
    """Small Popen-compatible owner; stderr is drained, bounded and discarded.

    stdout has exactly one consumer, supplied by the caller. A watchdog bounds
    even a quiet or backpressured child. ``close`` must follow consumer joining;
    it reports uncertain cleanup rather than claiming the process was reaped.
    """
    def __init__(self, command, *, stdin, stdout, timeout, max_stderr_bytes,
                 preview=False):
        if _BLOCKED.is_set():
            raise ProcessError('cleanup')
        if (os.name != 'nt' or type(preview) is not bool or not isinstance(command, (list, tuple))
                or not command or len(command) > 512
                or stdin not in (subprocess.PIPE, subprocess.DEVNULL)
                or stdout not in (subprocess.PIPE, subprocess.DEVNULL)
                or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 86400
                or type(max_stderr_bytes) is not int
                or not 0 < max_stderr_bytes <= 8 * 1024 * 1024):
            raise ProcessError('input')
        try:
            args = [os.fspath(item) for item in command]
            if (any(not isinstance(item, str) or '\0' in item for item in args)
                    or sum(len(item) + 1 for item in args) > 30000):
                raise ValueError
            if not Path(args[0]).is_absolute():
                raise ValueError
        except Exception:
            raise ProcessError('input') from None
        self._lock = threading.RLock()
        self._close_lock = threading.RLock()
        self._finished = threading.Event()
        self._proc = self._job = self._pin = None
        self._job_cleanup_attempted = False
        self._drainer = self._watcher = None
        self._failure = ''
        self._cleanup_ok = True
        self._spawn_attempted = False
        self._spawn_returned = False
        self._stderr_limit = max_stderr_bytes
        self.stderr_bytes = 0
        self.stderr = None  # Never expose native diagnostics to presentation.
        self._deadline = time.monotonic() + timeout
        try:
            self._pin = _ExecutablePin(args[0])
            args[0] = (verify_media_preview_executable(args[0]) if preview
                       else verify_media_executable(args[0]))
            environment = media_process_environment()
            self._job = create_kill_job()
            if not self._job:
                raise ProcessError('tree')
            self._spawn_attempted = True
            self._proc = subprocess.Popen(args, stdin=stdin, stdout=stdout,
                stderr=subprocess.PIPE, bufsize=0, close_fds=True,
                cwd=str(Path(args[0]).parent), env=environment,
                creationflags=0x08000000 | 0x4)
            self._spawn_returned = True
            if not assign_job(self._job, self._proc):
                raise ProcessError('tree')
            _resume_windows(self._proc)
            self._drainer = threading.Thread(target=self._drain, daemon=True,
                                             name='media-stderr-budget')
            self._watcher = threading.Thread(target=self._watch, daemon=True,
                                             name='media-process-deadline')
            self._drainer.start()
            self._watcher.start()
        except BaseException as error:
            if ((self._spawn_attempted and not self._spawn_returned)
                    or isinstance(error, ProcessError) and error.reason == 'cleanup'):
                self._cleanup_ok = False
                _BLOCKED.set()
                if self not in _RETAINED:
                    _RETAINED.append(self)
            self.terminate()
            if not self.close():
                raise ProcessError('cleanup') from None
            if isinstance(error, ProcessError) or not isinstance(error, Exception):
                raise
            raise ProcessError('start') from None

    @property
    def stdin(self):
        return self._proc.stdin if self._proc is not None else None

    @property
    def stdout(self):
        return self._proc.stdout if self._proc is not None else None

    @property
    def pid(self):
        return self._proc.pid

    @property
    def returncode(self):
        return self._proc.returncode

    def poll(self):
        return self._proc.poll() if self._proc is not None else None

    def _terminate_tree(self):
        with self._lock:
            if self._job is not None and not self._job_cleanup_attempted:
                # Consume native cleanup once. A failed close retains the
                # handle value without retrying a potentially stale number.
                self._job_cleanup_attempted = True
                try:
                    terminated = terminate_job_preserving_handle(self._job)
                except BaseException:
                    terminated = False
                try:
                    closed = close_job(self._job)
                except BaseException:
                    closed = False
                if closed:
                    self._job = None
                if not terminated or not closed:
                    self._cleanup_ok = False
            # A failed assignment still leaves our own suspended child to reap.
            if self._proc is not None:
                try:
                    if self._proc.poll() is None:
                        self._proc.kill()
                except BaseException:
                    self._cleanup_ok = False
            if not self._cleanup_ok:
                _BLOCKED.set()
                if self not in _RETAINED:
                    _RETAINED.append(self)

    def terminate(self):
        self._terminate_tree()

    kill = terminate

    def _drain(self):
        try:
            while True:
                chunk = self._proc.stderr.read(min(65536,
                    self._stderr_limit - self.stderr_bytes + 1))
                if not chunk:
                    return
                self.stderr_bytes += len(chunk)
                if self.stderr_bytes > self._stderr_limit:
                    self._failure = 'output'
                    self._terminate_tree()
                    return
        except BaseException:
            self._failure = 'pipe'
            self._terminate_tree()

    def _watch(self):
        try:
            while self._proc.poll() is None:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    self._failure = 'timeout'
                    self._terminate_tree()
                    break
                self._finished.wait(min(0.05, remaining))
            self._terminate_tree()  # Descendants must not outlive a normal exit.
        except BaseException:
            self._cleanup_ok = False
            self._terminate_tree()
        finally:
            self._finished.set()

    def wait(self, timeout=None):
        try:
            code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired([], timeout) from None
        self._terminate_tree()
        if self._drainer is not None and self._drainer.ident is not None:
            self._drainer.join(3)
            if self._drainer.is_alive():
                self._cleanup_ok = False
        if not self._cleanup_ok:
            raise ProcessError('cleanup')
        if self._failure:
            raise ProcessError(self._failure)
        return code

    def close(self):
        with self._close_lock:
            try:
                return self._close_owned()
            except BaseException:
                self._cleanup_ok = False
                _BLOCKED.set()
                if self not in _RETAINED:
                    _RETAINED.append(self)
                return False

    def _close_owned(self):
        if getattr(self, '_owned_close_attempted', False):
            return self._cleanup_ok
        self._owned_close_attempted = True
        self._terminate_tree()
        if self._proc is not None:
            try:
                self._proc.wait(timeout=3)
            except BaseException:
                self._cleanup_ok = False
        self._finished.set()
        threads_stopped = True
        for thread in (self._drainer, self._watcher):
            if thread is not None and thread.ident is not None and thread is not threading.current_thread():
                try:
                    thread.join(3)
                    if thread.is_alive():
                        threads_stopped = False
                except BaseException:
                    threads_stopped = False
        if not threads_stopped:
            self._cleanup_ok = False
        elif self._proc is not None:
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except BaseException:
                        self._cleanup_ok = False
        if self._pin is not None and self._cleanup_ok:
            try:
                closed = self._pin.close()
            except BaseException:
                closed = False
            if closed:
                self._pin = None
            else:
                self._cleanup_ok = False
        if not self._cleanup_ok:
            _BLOCKED.set()
            if self not in _RETAINED:
                _RETAINED.append(self)
        return self._cleanup_ok


def spawn_media_stream(command, *, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, timeout=86400,
                       max_stderr_bytes=1024 * 1024, preview=False):
    return OwnedMediaProcess(command, stdin=stdin, stdout=stdout, timeout=timeout,
                             max_stderr_bytes=max_stderr_bytes, preview=preview)

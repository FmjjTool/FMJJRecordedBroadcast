"""L1 private-pipe video capture worker, independent of Qt/auth/config."""
from __future__ import annotations

import json
import queue
import threading
import time

from toolbox.wechat_capture_worker import (
    _Commands as _ReadingCommands, _ParentWatch, _private_stdio, _SAFE_CODES,
    _MAX_COMMAND, _MAX_TIMEOUT, _ProtocolError, _command_json,
)
from toolbox.wechat_capture_windows import CaptureNativeError
from toolbox.wechat_video_protocol import DIAGNOSTIC_STAGES


class _Commands(_ReadingCommands):
    """Video-only mode extension; leave account detection's pipe unchanged."""

    def __init__(self, stream, wake):
        super().__init__(stream, wake)
        self.proxy_enabled = False

    def _read(self):
        first = True
        try:
            while True:
                line = self.stream.readline(_MAX_COMMAND + 1)
                if not line:
                    self.stop.set()
                    return
                if len(line) > _MAX_COMMAND or not line.endswith(b'\n'):
                    raise _ProtocolError()
                value = _command_json(line)
                if not isinstance(value, dict):
                    raise _ProtocolError()
                if first:
                    timeout = value.get('timeout', _MAX_TIMEOUT)
                    proxy_enabled = value.get('proxy_enabled', False)
                    if (value.get('command') != 'start'
                            or set(value) - {'command', 'timeout', 'proxy_enabled'}
                            or type(timeout) is not int or not 1 <= timeout <= _MAX_TIMEOUT
                            or type(proxy_enabled) is not bool):
                        raise _ProtocolError()
                    self.timeout, self.proxy_enabled = timeout, proxy_enabled
                    first = False
                    self.ready.set()
                    self.wake.set()
                elif value == {'command': 'stop'}:
                    self.stop.set()
                    return
                else:
                    raise _ProtocolError()
        except BaseException:
            self.bad.set()
            self.stop.set()
        finally:
            self.ready.set()
            self.wake.set()


def run_worker(reader, writer, *, certificate_factory=None, lease_factory=None,
               proxy_factory=None, cache_factory=None, parent_alive=None, retry_wait=None, clock=None):
    if cache_factory is None:
        from toolbox.wechat_video_cache import VideoCacheMonitor
        cache_factory = VideoCacheMonitor
    parent_alive = parent_alive or (lambda: True)
    retry_wait = retry_wait or threading.Event().wait
    clock = clock or time.monotonic
    wake, records = threading.Event(), queue.Queue(maxsize=200)
    commands = _Commands(reader, wake)
    output_failed = False
    armed = threading.Event()
    deadline = None
    diagnostic_lock = threading.Lock()
    diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)

    def record_stage(stage):
        if stage not in DIAGNOSTIC_STAGES:
            return
        with diagnostic_lock:
            diagnostics[stage] = min(1000000, diagnostics[stage] + 1)
        wake.set()

    def diagnostic_snapshot():
        with diagnostic_lock:
            return dict(diagnostics)

    def emit(state, **extra):
        nonlocal output_failed
        if output_failed:
            return
        line = (json.dumps(dict(state=state, diagnostics=diagnostic_snapshot(), **extra),
                           ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        try:
            pending = memoryview(line)
            while pending:
                n = writer.write(pending)
                if type(n) is not int or not 0 < n <= len(pending):
                    raise OSError
                pending = pending[n:]
            writer.flush()
        except BaseException:
            output_failed = True

    def capture(video):
        if armed.is_set():
            try:
                records.put_nowait(video)
                wake.set()
            except queue.Full:
                pass

    def interrupted(*, include_deadline=True):
        if commands.bad.is_set() or output_failed:
            return 'error'
        if commands.stop.is_set() or not parent_alive():
            return 'cancelled'
        if include_deadline and deadline is not None and clock() >= deadline:
            return 'expired'
        return None

    certificate = lease = proxy = cache = None
    state, code = 'error', None
    try:
        commands.start()
        handshake = clock() + 5
        while not commands.ready.is_set() and clock() < handshake and parent_alive():
            wake.wait(0.05)
            wake.clear()
        if not commands.ready.is_set():
            raise RuntimeError
        deadline = clock() + commands.timeout
        state = interrupted() or 'starting'
        if state == 'starting':
            emit('starting')
        if interrupted() is None and commands.proxy_enabled:
            if certificate_factory is None or lease_factory is None:
                from toolbox.wechat_video_native import VideoCertificate, WindowsVideoLease
                certificate_factory = certificate_factory or VideoCertificate
                lease_factory = lease_factory or WindowsVideoLease
            if proxy_factory is None:
                from toolbox.wechat_video_proxy import VideoCaptureProxy
                proxy_factory = VideoCaptureProxy
            certificate = certificate_factory()
            certificate.prepare()
        if interrupted() is None and commands.proxy_enabled:
            proxy = proxy_factory(server_context=certificate.context, on_capture=capture,
                                  on_diagnostic=record_stage)
            proxy.start()
        if interrupted() is None and commands.proxy_enabled:
            lease = lease_factory()
            lease.acquire(proxy.port, certificate.root_der)
        state = interrupted() or 'detecting'
        if state == 'detecting':
            armed.set()
            def cache_capture(video):
                record_stage('valid_media')
                capture(video)
            try:
                cache = cache_factory(on_capture=cache_capture, on_diagnostic=record_stage)
                cache.start()
            except Exception:
                record_stage('cache_errors')
                if not commands.proxy_enabled:
                    raise
            emit('detecting')
            last_diagnostics, last_diagnostic_emit = diagnostic_snapshot(), clock()
            while True:
                state = interrupted() or 'detecting'
                if state != 'detecting':
                    break
                if proxy is not None and not proxy.running:
                    state = 'error'
                    break
                if clock() >= deadline:
                    state = 'expired'
                    break
                now, current_diagnostics = clock(), diagnostic_snapshot()
                if current_diagnostics != last_diagnostics and now - last_diagnostic_emit >= 0.5:
                    emit('detecting')
                    last_diagnostics, last_diagnostic_emit = current_diagnostics, now
                try:
                    video = records.get_nowait()
                except queue.Empty:
                    wake.wait(0.1)
                    wake.clear()
                else:
                    emit('detecting', video=video)
    except BaseException as error:
        state = 'error'
        if isinstance(error, CaptureNativeError) and error.code in _SAFE_CODES:
            code = error.code
    finally:
        armed.clear()
        emit('restoring')
        cache_stop_pending = False
        if cache is not None:
            try:
                if cache.stop() is not True:
                    cache_stop_pending = True
                    record_stage('cache_errors')
            except BaseException:
                cache_stop_pending = True
                record_stage('cache_errors')
        # Keep the listener and certificate alive until the OS no longer uses it.
        # A slow cache must not delay restoring network settings, but the final
        # acknowledgement still requires its read-only thread to have stopped.
        for resource, method in ((lease, 'release'), (proxy, 'stop'), (certificate, 'close'),
                                 (cache if cache_stop_pending else None, 'stop')):
            if resource is None:
                continue
            while True:
                try:
                    result = getattr(resource, method)()
                    if (method == 'release' and result.get('ok') is not True) or (method == 'stop' and result is not True):
                        raise RuntimeError
                    break
                except BaseException:
                    emit('restoring', cleanup_failed=True)
                    try:
                        retry_wait(1.0)
                    except BaseException:
                        pass
        if interrupted(include_deadline=False) == 'error':
            state = 'error'
        emit(state, cleanup_ok=True, code=code)
    return int(state == 'error' or output_failed)


def main():
    reader = writer = parent = None
    try:
        reader, writer = _private_stdio()
        parent = _ParentWatch()
        return run_worker(reader, writer, parent_alive=parent.alive)
    except BaseException:
        return 2
    finally:
        if parent is not None:
            parent.close()
        for stream in (reader, writer):
            if stream is not None:
                try:
                    stream.close()
                except BaseException:
                    pass


if __name__ == '__main__':
    raise SystemExit(main())

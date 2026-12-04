"""L1 private-pipe owner of a single article/video network capture round."""
from __future__ import annotations

import json
import queue
import threading
import time

from toolbox.wechat_capture_worker import (
    _Candidate, _Commands, _DIAGNOSTIC_FIELDS, _MAX_COMMAND, _MAX_TIMEOUT,
    _ParentWatch, _ProtocolError, _SAFE_CODES, _private_stdio, _command_json,
)
from toolbox.wechat_capture_windows import CaptureNativeError
from toolbox.wechat_video_protocol import DIAGNOSTIC_STAGES


class _Modes(_Commands):
    def __init__(self, stream, wake):
        super().__init__(stream, wake)
        self._mode_lock = threading.Lock()
        self._reading = self._video = False
        self.finish = threading.Event()

    def modes(self):
        with self._mode_lock:
            return self._reading, self._video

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
                if not first and value == {'command': 'stop'}:
                    self.stop.set()
                    return
                if not first and value == {'command': 'finish'}:
                    # A user-completed round may hand off its candidate after
                    # restoration. Keep reading: a later hard stop must still
                    # discard it during a slow cleanup.
                    self.finish.set()
                    self.wake.set()
                    continue
                expected = {'command', 'reading_enabled', 'video_enabled'} | ({'timeout'} if first else set())
                reading, video = value.get('reading_enabled'), value.get('video_enabled')
                timeout = value.get('timeout', _MAX_TIMEOUT)
                if (set(value) != expected or value.get('command') != ('start' if first else 'modes')
                        or type(reading) is not bool or type(video) is not bool or not (reading or video)
                        or type(timeout) is not int or not 1 <= timeout <= _MAX_TIMEOUT):
                    raise _ProtocolError()
                with self._mode_lock:
                    if (self._reading and not reading) or (self._video and not video):
                        raise _ProtocolError()
                    self._reading, self._video = reading, video
                if first:
                    self.timeout = timeout
                    first = False
                    self.ready.set()
                self.wake.set()
        except BaseException:
            self.bad.set()
            self.stop.set()
        finally:
            self.ready.set()
            self.wake.set()


def run_worker(reader, writer, *, certificate_factory=None, lease_factory=None,
               proxy_factory=None, cache_factory=None, parent_alive=None,
               retry_wait=None, clock=None):
    """All native/network facilities are injectable for isolated verification."""
    if certificate_factory is None or lease_factory is None:
        from toolbox.wechat_unified_native import UnifiedCertificate, WindowsUnifiedLease
        certificate_factory = certificate_factory or UnifiedCertificate
        lease_factory = lease_factory or WindowsUnifiedLease
    if proxy_factory is None:
        from toolbox.wechat_unified_proxy import UnifiedCaptureProxy
        proxy_factory = UnifiedCaptureProxy
    if cache_factory is None:
        from toolbox.wechat_video_cache import VideoCacheMonitor
        cache_factory = VideoCacheMonitor
    clock = clock or time.monotonic
    parent_alive = parent_alive or (lambda: True)
    retry_wait = retry_wait or threading.Event().wait
    wake, armed = threading.Event(), threading.Event()
    commands = _Modes(reader, wake)
    candidate = _Candidate(wake)
    records = queue.Queue(maxsize=200)
    diagnostic_lock, capture_lock = threading.Lock(), threading.Lock()
    diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)
    reading_diagnostics = dict.fromkeys(_DIAGNOSTIC_FIELDS, 0)
    output_failed = False
    deadline = None

    def stage(name):
        with diagnostic_lock:
            for values in (diagnostics, reading_diagnostics):
                if name in values:
                    values[name] = min(1000000, values[name] + 1)
        wake.set()

    def emit(state, **extra):
        nonlocal output_failed
        if output_failed:
            return
        with diagnostic_lock:
            data = dict(state=state, diagnostics=dict(diagnostics),
                        reading_diagnostics=dict(reading_diagnostics), **extra)
        line = (json.dumps(data, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        try:
            pending = memoryview(line)
            while pending:
                count = writer.write(pending)
                if type(count) is not int or not 0 < count <= len(pending):
                    raise OSError
                pending = pending[count:]
            writer.flush()
        except BaseException:
            output_failed = True

    def capture_video(video):
        with capture_lock:
            if armed.is_set() and commands.modes()[1]:
                try:
                    records.put_nowait(video)
                    wake.set()
                except queue.Full:
                    pass

    def capture_reading(url):
        if commands.modes()[0] and candidate.capture(url):
            stage('valid_candidates')

    def interrupted(*, deadline_check=True, finish_check=True):
        if commands.bad.is_set() or output_failed:
            return 'error'
        if commands.stop.is_set() or not parent_alive():
            return 'cancelled'
        if finish_check and commands.finish.is_set():
            return 'finished'
        if deadline_check and deadline is not None and clock() >= deadline:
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
            raise _ProtocolError()
        deadline = clock() + commands.timeout
        state = interrupted() or 'starting'
        if state == 'starting':
            emit('starting')
        if interrupted() is None:
            certificate = certificate_factory()
            certificate.prepare()
        if interrupted() is None:
            reading, video = commands.modes()
            proxy = proxy_factory(server_context=certificate.context,
                                  on_capture=capture_video, on_reading=capture_reading,
                                  on_diagnostic=stage, reading_enabled=reading, video_enabled=video)
            proxy.start()
        if interrupted() is None:
            lease = lease_factory()
            lease.acquire(proxy.port, certificate.root_der)
        state = interrupted() or 'detecting'
        if state == 'detecting':
            armed.set()
            with candidate.lock:
                candidate.armed = True
            applied_modes = None
            last_emit = clock()
            emit('detecting')
            while True:
                state = interrupted() or 'detecting'
                if state != 'detecting':
                    break
                modes = commands.modes()
                if modes != applied_modes:
                    proxy.set_modes(reading_enabled=modes[0], video_enabled=modes[1])
                    applied_modes = modes
                if modes[1] and cache is None:
                    def cache_capture(video):
                        stage('valid_media')
                        capture_video(video)
                    try:
                        cache = cache_factory(on_capture=cache_capture, on_diagnostic=stage)
                        cache.start()
                    except Exception:
                        stage('cache_errors')  # The explicit network path can still capture.
                if modes[0] and not modes[1] and candidate.read():
                    state = 'succeeded'
                    break
                if not proxy.running:
                    state = 'error'
                    break
                try:
                    item = records.get_nowait()
                except queue.Empty:
                    if clock() - last_emit >= 0.5:
                        emit('detecting')
                        last_emit = clock()
                    wake.wait(0.1)
                    wake.clear()
                else:
                    emit('detecting', video=item)
    except BaseException as error:
        state = 'error'
        if isinstance(error, CaptureNativeError) and error.code in _SAFE_CODES:
            code = error.code
    finally:
        # Completion or stop can win the loop before an already accepted
        # video is dequeued. Seal producers and deliver that bounded tail
        # before announcing restoration; no row is lost at the shared stop.
        pending_records = []
        with capture_lock:
            armed.clear()
            while True:
                try:
                    pending_records.append(records.get_nowait())
                except queue.Empty:
                    break
        candidate.disarm()
        for video in pending_records:
            emit('detecting', video=video)
        pending_records.clear()
        emit('restoring')
        cache_pending = False
        if cache is not None:
            try:
                cache_pending = cache.stop() is not True
            except BaseException:
                cache_pending = True
            if cache_pending:
                stage('cache_errors')
        # Network restoration comes before waiting for a slow cache scanner.
        for resource, method in ((lease, 'release'), (proxy, 'stop'), (certificate, 'close'),
                                 (cache if cache_pending else None, 'stop')):
            if resource is None:
                continue
            while True:
                try:
                    result = getattr(resource, method)()
                    if ((method == 'release' and result.get('ok') is not True)
                            or (method == 'stop' and result is not True)):
                        raise RuntimeError
                    break
                except BaseException:
                    emit('restoring', cleanup_failed=True)
                    try:
                        retry_wait(1)
                    except BaseException:
                        pass
        state = interrupted(deadline_check=False, finish_check=False) or state
        if state in ('finished', 'expired') and candidate.read():
            state = 'succeeded'
        elif state == 'finished':
            state = 'cancelled'
        extra = dict(cleanup_ok=True, code=code)
        if state == 'succeeded':
            extra['url'] = candidate.read()
        emit(state, **extra)
        candidate.clear()
        while not records.empty():
            try:
                records.get_nowait()
            except queue.Empty:
                break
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

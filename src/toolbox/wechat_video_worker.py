"""L1 private-pipe video capture worker, independent of Qt/auth/config."""
from __future__ import annotations

import json
import queue
import threading
import time

from toolbox.wechat_capture_worker import _Commands, _ParentWatch, _private_stdio, _SAFE_CODES
from toolbox.wechat_capture_windows import CaptureNativeError


def run_worker(reader, writer, *, certificate_factory=None, lease_factory=None,
               proxy_factory=None, parent_alive=None, retry_wait=None, clock=None):
    from toolbox.wechat_video_native import VideoCertificate, WindowsVideoLease
    from toolbox.wechat_video_proxy import VideoCaptureProxy
    certificate_factory = certificate_factory or VideoCertificate
    lease_factory = lease_factory or WindowsVideoLease
    proxy_factory = proxy_factory or VideoCaptureProxy
    parent_alive = parent_alive or (lambda: True)
    retry_wait = retry_wait or threading.Event().wait
    clock = clock or time.monotonic
    wake, records = threading.Event(), queue.Queue(maxsize=200)
    commands = _Commands(reader, wake)
    output_failed = False
    armed = threading.Event()
    deadline = None

    def emit(state, **extra):
        nonlocal output_failed
        if output_failed:
            return
        line = (json.dumps(dict(state=state, **extra), ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        try:
            pending = memoryview(line)
            while pending:
                n = writer.write(pending)
                if not isinstance(n, int) or n <= 0:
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

    certificate = lease = proxy = None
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
        if interrupted() is None:
            certificate = certificate_factory()
            certificate.prepare()
        if interrupted() is None:
            proxy = proxy_factory(server_context=certificate.context, on_capture=capture)
            proxy.start()
        if interrupted() is None:
            lease = lease_factory()
            lease.acquire(proxy.port, certificate.root_der)
        state = interrupted() or 'detecting'
        if state == 'detecting':
            armed.set()
            emit('detecting')
            while True:
                state = interrupted() or 'detecting'
                if state != 'detecting':
                    break
                if not proxy.running:
                    state = 'error'
                    break
                if clock() >= deadline:
                    state = 'expired'
                    break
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
        # Keep the listener and certificate alive until the OS no longer uses it.
        for resource, method in ((lease, 'release'), (proxy, 'stop'), (certificate, 'close')):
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
    return int(state == 'error')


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

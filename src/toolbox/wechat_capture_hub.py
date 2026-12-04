"""L3 private transport for one explicitly consented desktop proxy round.

The article and video use cases keep their own presentation state. Only this
hub spawns a network worker, so both callers share its listener, certificate,
deadline and cleanup acknowledgement. No account data or settings are stored.
"""
from __future__ import annotations

from collections import deque
import atexit
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from toolbox.wechat_capture_worker import _DIAGNOSTIC_FIELDS, _SAFE_CODES
from toolbox.wechat_video_protocol import DIAGNOSTIC_STAGES

_LIMIT = 65536
_ACTIVE = frozenset(('starting', 'detecting', 'restoring'))
_TERMINAL = frozenset(('succeeded', 'cancelled', 'expired', 'error'))


def _spawn_worker():
    root = Path(__file__).resolve().parents[2]
    flag = '--wechat-unified-capture-worker'
    argv = ([sys.executable, flag] if getattr(sys, 'frozen', False) else
            [sys.executable, '-B', str(root / 'main.py'), flag])
    environment = os.environ.copy()
    for name in ('FMJJ_WECHAT_SESSION_ENDPOINT', 'FMJJ_WECHAT_SESSION_CAPABILITY', 'SSLKEYLOGFILE'):
        environment.pop(name, None)
    return subprocess.Popen(argv, cwd=str(root), env=environment, shell=False,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


class _Lines:
    """A bounded private byte stream; overflow fails closed, never drops a result."""

    def __init__(self):
        self._condition = threading.Condition()
        self._lines, self._tail = deque(), b''
        self._eof = self.closed = False

    def feed(self, data):
        line = (json.dumps(data, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        with self._condition:
            if self._eof or self.closed:
                return False
            if len(line) > _LIMIT or len(self._lines) >= 256:
                self._eof = True
                self._condition.notify_all()
                return False
            self._lines.append(line)
            self._condition.notify_all()
            return True

    def finish(self):
        with self._condition:
            self._eof = True
            self._condition.notify_all()

    def readline(self, limit=-1):
        with self._condition:
            while not self._tail and not self._lines and not self._eof and not self.closed:
                self._condition.wait()
            if self.closed:
                return b''
            line = self._tail or (self._lines.popleft() if self._lines else b'')
            if limit > 0 and len(line) > limit:
                self._tail = line[limit:]
                return line[:limit]
            self._tail = b''
            return line

    def close(self):
        with self._condition:
            self.closed = self._eof = True
            self._lines.clear()
            self._tail = b''
            self._condition.notify_all()


class _Input:
    def __init__(self, client):
        self._client, self._buffer = client, b''
        self.closed = False

    def write(self, value):
        if self.closed or not isinstance(value, (bytes, bytearray, memoryview)):
            raise OSError('private capture pipe unavailable')
        value = bytes(value)
        if len(self._buffer) + len(value) > 1024:
            self._client._hub.stop(self._client)
            raise OSError('invalid private capture command')
        self._buffer += value
        while b'\n' in self._buffer:
            line, self._buffer = self._buffer.split(b'\n', 1)
            try:
                data = json.loads(line)
                if not isinstance(data, dict):
                    raise ValueError
                self._client._hub.command(self._client, data)
            except (ValueError, UnicodeError, RecursionError):
                self._client._hub.stop(self._client)
                raise OSError('invalid private capture command') from None
        return len(value)

    def flush(self):
        if self.closed:
            raise OSError('private capture pipe closed')

    def close(self):
        if not self.closed:
            self.closed = True
            self._buffer = b''
            self._client._hub.stop(self._client)


class _Client:
    def __init__(self, hub, kind):
        self._hub, self.kind = hub, kind
        self.stdout, self.stdin = _Lines(), _Input(self)
        self._done = threading.Event()
        self.started = False
        self.capture_deadline = None
        self.returncode = None

    def wait(self, timeout=None):
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired('private unified capture', timeout)
        return self.returncode

    def poll(self):
        return self.returncode

    def finish(self, clean):
        self.returncode = 0 if clean else 1
        self.stdout.finish()
        self._done.set()


class WechatCaptureHub:
    """One round per process, joined only after each caller's own consent gate.

    Any subscriber stop ends the shared network round. A reading candidate is
    delivered only in the final clean result, after the worker has restored OS
    state. EOF without that attestation permanently blocks this hub instance.
    """

    def __init__(self, *, process_factory=None, clock=None):
        self._factory = process_factory or _spawn_worker
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._process = None
        self._clients = []
        self._reading = self._video = self._stopping = self._blocked = False
        self._finishing = False
        self._deadline = 0
        self._state = 'starting'
        self._diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)
        self._reading_diagnostics = dict.fromkeys(_DIAGNOSTIC_FIELDS, 0)

    def open(self, kind):
        if kind not in ('reading', 'video'):
            raise ValueError('invalid capture purpose')
        return _Client(self, kind)

    @staticmethod
    def _send(process, data):
        line = (json.dumps(data, separators=(',', ':')) + '\n').encode('ascii')
        remaining = memoryview(line)
        while remaining:
            count = process.stdin.write(remaining)
            if type(count) is not int or count <= 0:
                raise OSError('capture command failed')
            remaining = remaining[count:]
        process.stdin.flush()

    def _reject(self, client, *, blocked=False):
        if blocked:
            client.stdout.feed({'state': 'restoring', 'cleanup_failed': True})
        else:
            client.stdout.feed({'state': 'error', 'cleanup_ok': True, 'code': 'busy'})
        client.finish(not blocked)

    def command(self, client, data):
        with self._lock:
            if data == {'command': 'stop'} and client.started:
                self.stop(client)
                return
            if data == {'command': 'finish'} and client.started:
                self.finish(client)
                return
            allowed = {'command', 'timeout'} | ({'proxy_enabled'} if client.kind == 'video' else set())
            timeout = data.get('timeout', 120)
            if (client.started or data.get('command') != 'start' or set(data) - allowed
                    or type(timeout) is not int or not 1 <= timeout <= 120
                    or (client.kind == 'video' and data.get('proxy_enabled') is not True)):
                raise ValueError('invalid capture subscription')
            client.started = True
            if self._blocked or self._stopping or self._state == 'restoring':
                self._reject(client, blocked=self._blocked)
                return
            if any(other.kind == client.kind for other in self._clients):
                self._reject(client)
                return
            if self._process is not None and self._clock() >= self._deadline:
                self.stop()
                self._reject(client)
                return
            reading, video = self._reading or client.kind == 'reading', self._video or client.kind == 'video'
            if self._process is None:
                try:
                    self._process = self._factory()
                except Exception:
                    self._reject(client)
                    return
                self._deadline = self._clock() + timeout
                self._state = 'starting'
                self._diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)
                self._reading_diagnostics = dict.fromkeys(_DIAGNOSTIC_FIELDS, 0)
                command = dict(command='start', timeout=timeout,
                               reading_enabled=reading, video_enabled=video)
                first = True
            else:
                command = dict(command='modes', reading_enabled=reading, video_enabled=video)
                first = False
            self._reading, self._video = reading, video
            self._clients.append(client)
            client.capture_deadline = self._deadline
            self._deliver(client, {'state': self._state})
            if first:
                try:
                    threading.Thread(target=self._read, args=(self._process,), daemon=True,
                                     name='wechat-unified-events').start()
                except Exception:
                    # The child has not received start, so EOF cancels its
                    # handshake before native facilities can be armed. Never
                    # activate a worker whose output has no available reader.
                    self._blocked = True
                    for stream in (self._process.stdin, self._process.stdout):
                        try:
                            stream.close()
                        except Exception:
                            pass
                    stopped = False
                    try:
                        stopped = type(self._process.wait(timeout=3)) is int
                    except Exception:
                        pass
                    self._reject(client, blocked=True)
                    self._clients.clear()
                    if stopped:
                        self._process = None
                    self._reading = self._video = self._stopping = self._finishing = False
                    return
            try:
                self._send(self._process, command)
            except Exception:
                self.stop()

    def stop(self, client=None):
        with self._lock:
            if client is not None and (not client.started or client._done.is_set()
                                       or client not in self._clients):
                return
            if self._process is not None and (not self._stopping or self._finishing):
                self._stopping = True
                self._finishing = False
                try:
                    self._send(self._process, {'command': 'stop'})
                except Exception:
                    try:
                        self._process.stdin.close()  # EOF asks the child to restore.
                    except Exception:
                        pass

    def finish(self, client):
        """Restore first, then publish a candidate; never imply cancellation."""
        with self._lock:
            if (not client.started or client._done.is_set()
                    or client not in self._clients or self._stopping):
                return
            if self._process is not None:
                self._stopping = self._finishing = True
                try:
                    self._send(self._process, {'command': 'finish'})
                except Exception:
                    self.stop(client)

    @staticmethod
    def _counts(value, names):
        return (isinstance(value, dict) and set(value) == set(names)
                and all(type(n) is int and 0 <= n <= 1000000 for n in value.values()))

    def _deliver(self, client, data):
        state = data['state']
        event = {key: data[key] for key in ('state', 'cleanup_ok', 'cleanup_failed', 'code') if key in data}
        if client.kind == 'reading':
            event['diagnostics'] = dict(self._reading_diagnostics)
            if state == 'succeeded' and data.get('cleanup_ok') is True:
                event['url'] = data['url']
        else:
            event['diagnostics'] = dict(self._diagnostics)
            if state == 'succeeded':
                event['state'] = 'cancelled'
            if state == 'detecting' and 'video' in data:
                event['video'] = data['video']
        if not client.stdout.feed(event):
            self.stop()

    def _read(self, process):
        clean = False
        terminal = None
        malformed = False
        try:
            while True:
                line = process.stdout.readline(_LIMIT + 1)
                if not line:
                    break
                try:
                    if len(line) > _LIMIT or not line.endswith(b'\n'):
                        raise ValueError
                    data = json.loads(line)
                    if (not isinstance(data, dict) or terminal is not None
                            or data.get('state') not in _ACTIVE | _TERMINAL
                            or set(data) - {'state', 'diagnostics', 'reading_diagnostics',
                                            'cleanup_ok', 'cleanup_failed', 'code', 'video', 'url'}):
                        raise ValueError
                    for key, names in (('diagnostics', DIAGNOSTIC_STAGES),
                                       ('reading_diagnostics', _DIAGNOSTIC_FIELDS)):
                        if not self._counts(data.get(key), names):
                            raise ValueError
                    state = data['state']
                    if (('url' in data and (state != 'succeeded' or not self._reading))
                            or ('video' in data and (state != 'detecting' or not self._video))
                            or ('code' in data and data['code'] is not None and data['code'] not in _SAFE_CODES)
                            or (data.get('cleanup_ok') is True and data.get('cleanup_failed') is True)):
                        raise ValueError
                    with self._lock:
                        if (any(data['diagnostics'][k] < self._diagnostics[k] for k in DIAGNOSTIC_STAGES)
                                or any(data['reading_diagnostics'][k] < self._reading_diagnostics[k]
                                       for k in _DIAGNOSTIC_FIELDS)):
                            raise ValueError
                    if state in _TERMINAL:
                        if data.get('cleanup_ok') is not True:
                            raise ValueError
                        if state == 'succeeded' and (not isinstance(data.get('url'), str)
                                                     or len(data['url']) > 32768):
                            raise ValueError
                        terminal = data
                        continue  # Wait for EOF before publishing either terminal.
                    with self._lock:
                        self._diagnostics = dict(data['diagnostics'])
                        self._reading_diagnostics = dict(data['reading_diagnostics'])
                        self._state = state
                        for client in tuple(self._clients):
                            self._deliver(client, data)
                except (ValueError, UnicodeError, RecursionError, KeyError, TypeError):
                    malformed = True
                    self.stop()
            clean = bool(terminal and not malformed)
            with self._lock:
                # Do not join another subscriber while final process exit is
                # being checked. stop() may still revoke candidate publication.
                self._state = 'restoring'
        except Exception:
            clean = False
            with self._lock:
                self._blocked = True
        finally:
            # Close our pipe only. Never kill a child which may still own a lease.
            stopped, pipes_closed, exit_code = False, True, None
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()
                except BaseException:
                    pipes_closed = False
            try:
                exit_code = process.wait(timeout=3)
                stopped = type(exit_code) is int
            except BaseException:
                pass
            with self._lock:
                clean = (clean and stopped and pipes_closed
                         and exit_code == int(terminal['state'] == 'error'))
                self._blocked = not clean
                if clean:
                    if (terminal['state'] == 'succeeded'
                            and self._stopping and not self._finishing):
                        # Restoration is attested, but a hard stop still
                        # revokes publication until final exit is confirmed.
                        terminal.pop('url', None)
                        terminal['state'] = 'cancelled'
                    self._diagnostics = dict(terminal['diagnostics'])
                    self._reading_diagnostics = dict(terminal['reading_diagnostics'])
                    for client in tuple(self._clients):
                        self._deliver(client, terminal)
                else:
                    for client in tuple(self._clients):
                        self._deliver(client, {'state': 'restoring', 'cleanup_failed': True})
                for client in self._clients:
                    client.finish(clean)
                self._clients.clear()
                # An unconfirmed process remains owned by this blocked hub.
                # A later round must never replace the only retained handle.
                self._process = None if stopped and pipes_closed else process
                self._reading = self._video = self._stopping = self._finishing = False
                self._state = 'starting' if clean else 'restoring'
                if terminal is not None:
                    terminal.clear()


_hub = None
_hub_lock = threading.Lock()


def get_capture_hub():
    global _hub
    with _hub_lock:
        if _hub is None:
            _hub = WechatCaptureHub()
            atexit.register(_hub.stop)
        return _hub

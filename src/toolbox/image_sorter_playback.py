"""L3 instance-scoped W18 video sessions and independently positioned leases.

This module owns admission, bounded lifetimes and close accounting. It neither
serves HTTP nor locates files/configuration. Native reads happen outside its
state lock; a pending read prevents its source from being closed underneath it.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
import json
import math
import re
import secrets
import threading
import time

from .media_playback_input import CHUNK_BYTES, MAX_BYTES
from .output_privacy import json_bytes, public_payload

_REF = re.compile(r'[a-f0-9]{32}:[0-9]{1,5}')
_TOKEN = re.compile(r'[a-f0-9]{64}')
_RETAINED = []
_RETAIN_LOCK = threading.Lock()


class PlaybackError(ValueError):
    def __init__(self):
        super().__init__('媒体播放会话、预算或源校验未通过，请重新选择媒体')


@dataclass(frozen=True)
class PlaybackLimits:
    sessions: int = 4
    active_requests: int = 8
    requests_per_session: int = 512
    reads_per_session: int = 262144
    session_bytes: int = 16 * 1024**3
    total_bytes: int = 64 * 1024**3
    prepare_bytes: int = 64 * 1024**3
    prepare_attempts: int = 64
    idle_seconds: float = 30
    absolute_seconds: float = 7200
    request_seconds: float = 15
    prepare_seconds: float = 120

    def validate(self):
        maximum = PlaybackLimits()
        for item in fields(self):
            value, cap = getattr(self, item.name), getattr(maximum, item.name)
            if item.name.endswith('_seconds'):
                valid = (type(value) in (int, float) and math.isfinite(value) and 0 < value <= cap)
            else:
                valid = type(value) is int and 0 < value <= cap
            if not valid:
                raise PlaybackError()


@dataclass(eq=False)
class _Session:
    token: str
    created: float
    prepare_deadline: float
    cancel: object
    source: object = None
    state: str = 'preparing'
    preparing: bool = True
    close_started: bool = False
    idle_deadline: float = 0
    absolute_deadline: float = 0
    charged: int = 0
    reads: int = 0
    requests: int = 0
    leases: set = field(default_factory=set)


class PlaybackLease:
    """One range request; close after every outcome, including disconnect.

    Pausing a browser is not a release. The session survives a successfully
    closed request until explicit release, TTL or manager close.
    """
    def __init__(self, manager, session, offset, length, deadline, cancel):
        self._manager, self._session = manager, session
        self._offset, self._length, self._deadline = offset, length, deadline
        self._cancel = cancel
        self._position = 0
        self._busy = self._closed = self._close_requested = False

    @property
    def size(self):
        return self._session.source.size

    @property
    def length(self):
        return self._length

    @property
    def deadline(self):
        return self._deadline

    @property
    def content_type(self):
        return self._session.source.content_type

    def check(self):
        self._manager._check_lease(self)

    def read(self, count):
        return self._manager._read(self, count)

    def verify_end(self):
        self.check()
        with self._manager._lock:
            if self._position != self.length or self._busy:
                raise PlaybackError()

    def close(self):
        return self._manager._close_lease(self)


class PlaybackManager:
    def __init__(self, source_factory=None, *, clock=time.monotonic,
                 limits=None, sweep_interval=1.0):
        limits = PlaybackLimits() if limits is None else limits
        if (type(limits) is not PlaybackLimits or not callable(clock)
                or source_factory is not None and not callable(source_factory)
                or sweep_interval is not None and (type(sweep_interval) not in (int, float)
                    or not math.isfinite(sweep_interval) or not 0 < sweep_interval <= 5)):
            raise PlaybackError()
        limits.validate()
        if source_factory is None:
            from .image_sorter_plans import playback_source
            source_factory = playback_source
        self._factory, self._clock, self._limits = source_factory, clock, limits
        self._lock = threading.RLock()
        self._sessions, self._released = {}, set()
        self._closed = self._retained = False
        self._prepares = self._charged = self._prepare_charged = 0
        self._prefix = secrets.token_hex(12)
        self._stop = threading.Event()
        self._interval, self._thread = sweep_interval, None

    def _now(self):
        value = self._clock()
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise PlaybackError()
        return value

    @staticmethod
    def _cancelled(callback):
        if callback is not None:
            try:
                if callback():
                    raise PlaybackError()
            except Exception:
                raise PlaybackError() from None

    def _token(self, token):
        if (type(token) is not str or _TOKEN.fullmatch(token) is None
                or not token.startswith(self._prefix)):
            raise PlaybackError()
        return token

    def _start_sweeper(self):
        # Called only while the state lock is held. No worker exists before
        # the first admitted preparation, or when explicitly disabled in tests.
        if self._interval is not None and self._thread is None:
            thread = threading.Thread(target=self._sweep, name='W18-playback-reaper', daemon=True)
            thread.start()
            self._thread = thread

    def _sweep(self):
        while not self._stop.wait(self._interval):
            try:
                self.reap()
            except BaseException:
                self._fail_closed()

    def _fail_closed(self):
        with self._lock:
            self._closed = True
            self._stop.set()
            sessions = list(self._sessions.values())
            for session in sessions:
                if session.state != 'uncertain':
                    session.state = 'closing'
        # Draining does not require the broken clock or repeat the failed
        # reap. Active leases/prepares remain charged for explicit close.
        for session in sessions:
            self._drain(session)
        with self._lock:
            if self._sessions:
                self._retain()

    @staticmethod
    def _public_metadata(token, source):
        value = {'playback_id': token, 'size': source.size,
                 'content_type': source.content_type}
        encoded = json_bytes(public_payload(value))
        if type(encoded) is not bytes or len(encoded) > 512:
            raise PlaybackError()
        result = json.loads(encoded)
        if (type(result) is not dict or set(result) != set(value)
                or any(type(result[key]) is not type(original) or result[key] != original
                       for key, original in value.items())
                or json_bytes(result) != encoded):
            raise PlaybackError()
        return result

    def _state_live(self, session, *, preparing=False):
        with self._lock:
            now = self._now()
            state = 'preparing' if preparing else 'ready'
            deadline = session.prepare_deadline if preparing else session.absolute_deadline
            if (self._closed or self._sessions.get(session.token) is not session
                    or session.state != state or now >= deadline
                    or not preparing and not session.leases and now >= session.idle_deadline):
                raise PlaybackError()

    def _live(self, session, *, preparing=False):
        self._state_live(session, preparing=preparing)
        if preparing:
            self._cancelled(session.cancel)
            self._state_live(session, preparing=True)

    def _charge_prepare(self, session, count):
        with self._lock:
            self._state_live(session, preparing=True)
            if (type(count) is not int or not 0 < count <= 2 * MAX_BYTES
                    or self._prepare_charged + count > self._limits.prepare_bytes):
                raise PlaybackError()
            self._prepare_charged += count

    def _drain(self, session):
        with self._lock:
            if self._sessions.get(session.token) is not session:
                return True
            if (session.state != 'closing' or session.preparing or session.leases
                    or session.close_started):
                return False
            session.close_started = True
            source = session.source
        try:
            closed = source is None or source.close() is True
        except BaseException:
            closed = False
        with self._lock:
            if closed:
                del self._sessions[session.token]
                self._released.add(session.token)
                if not self._sessions and self._retained:
                    # Only positively drained managers leave pending retention.
                    # An uncertain source remains a session, so cannot enter.
                    with _RETAIN_LOCK:
                        _RETAINED[:] = [item for item in _RETAINED if item is not self]
                    self._retained = False
            else:
                session.state = 'uncertain'
                self._retain()
        return closed

    def _retain(self):
        if not self._retained:
            self._retained = True
            with _RETAIN_LOCK:
                _RETAINED.append(self)

    def reap(self):
        with self._lock:
            now = self._now()
            sessions = list(self._sessions.values())
            for session in sessions:
                expired = (now >= session.prepare_deadline if session.preparing else
                           now >= session.absolute_deadline or not session.leases and now >= session.idle_deadline)
                if (self._closed or expired) and session.state != 'uncertain':
                    session.state = 'closing'
                # Request TTL can also retire an abandoned non-reading lease.
                for lease in list(session.leases):
                    if self._closed or session.state != 'ready' or now >= lease.deadline:
                        lease._close_requested = True
                        if not lease._busy and now >= lease.deadline:
                            lease._closed = True
                            session.leases.discard(lease)
        for session in sessions:
            self._drain(session)

    def prepare(self, ref, *, is_cancelled=None):
        if (type(ref) is not str or _REF.fullmatch(ref) is None
                or is_cancelled is not None and not callable(is_cancelled)):
            raise PlaybackError()
        self._cancelled(is_cancelled)
        self.reap()
        with self._lock:
            if (self._closed or len(self._sessions) >= self._limits.sessions
                    or self._prepares >= self._limits.prepare_attempts):
                raise PlaybackError()
            now = self._now()
            token = self._prefix + secrets.token_hex(20)
            session = _Session(token, now, now + self._limits.prepare_seconds, is_cancelled)
            self._sessions[token] = session
            self._prepares += 1
        try:
            with self._lock:
                self._start_sweeper()
            source = self._factory(ref)
            with self._lock:
                session.source = source
            check = lambda: self._live(session, preparing=True)
            check()
            source.open(check, lambda count: self._charge_prepare(session, count))
            check()
            if (type(source.size) is not int or not 0 < source.size <= MAX_BYTES
                    or type(source.content_type) is not str
                    or source.content_type not in {'video/mp4', 'video/webm', 'video/quicktime',
                        'video/x-matroska', 'video/x-msvideo', 'video/x-flv', 'video/mp2t'}):
                raise PlaybackError()
            result = self._public_metadata(token, source)
            with self._lock:
                self._state_live(session, preparing=True)
                now = self._now()
                session.preparing = False
                session.cancel = None
                session.state = 'ready'
                session.absolute_deadline = now + self._limits.absolute_seconds
                session.idle_deadline = now + self._limits.idle_seconds
            return result
        except BaseException as error:
            with self._lock:
                session.preparing, session.state = False, 'closing'
            self._drain(session)
            if not isinstance(error, Exception):
                raise
            raise PlaybackError() from None

    def acquire(self, token, offset, length, *, is_cancelled=None):
        self._token(token)
        if (type(offset) is not int or offset < 0 or type(length) is not int
                or not 0 < length <= MAX_BYTES or is_cancelled is not None and not callable(is_cancelled)):
            raise PlaybackError()
        self._cancelled(is_cancelled)
        self.reap()
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                raise PlaybackError()
            self._state_live(session)
            if (offset + length > session.source.size
                    or session.requests >= self._limits.requests_per_session
                    or sum(len(s.leases) for s in self._sessions.values()) >= self._limits.active_requests):
                raise PlaybackError()
            now = self._now()
            lease = PlaybackLease(self, session, offset, length,
                                  min(session.absolute_deadline, now + self._limits.request_seconds), is_cancelled)
            session.leases.add(lease)
            session.requests += 1
        try:
            lease.check()
            return lease
        except BaseException as error:
            lease.close()
            if not isinstance(error, Exception):
                raise
            raise PlaybackError() from None

    def _lease_state(self, lease):
        session = lease._session
        self._state_live(session)
        with self._lock:
            if (lease._closed or lease._close_requested or lease not in session.leases
                    or self._now() >= lease.deadline):
                raise PlaybackError()

    def _lease_live(self, lease):
        self._lease_state(lease)
        self._cancelled(lease._cancel)
        self._lease_state(lease)

    def _check_lease(self, lease):
        reserved, failed = False, True
        try:
            self._lease_live(lease)
            with self._lock:
                self._lease_state(lease)
                if lease._busy:
                    raise PlaybackError()
                lease._busy, reserved = True, True
            lease._session.source.check(lambda: self._lease_live(lease))
            self._lease_live(lease)
            failed = False
        except Exception:
            raise PlaybackError() from None
        finally:
            if reserved:
                self._finish(lease, failed)

    def _finish(self, lease, failed):
        session = lease._session
        with self._lock:
            lease._busy = False
            if failed:
                lease._close_requested = True
            if lease._close_requested:
                lease._closed = True
                session.leases.discard(lease)
            if not self._closed and session.state == 'ready':
                session.idle_deadline = self._now() + self._limits.idle_seconds
        self._drain(session)

    def _read(self, lease, count):
        if type(count) is not int or not 0 < count <= CHUNK_BYTES:
            raise PlaybackError()
        self._lease_live(lease)
        session = lease._session
        with self._lock:
            self._lease_state(lease)
            if lease._busy:
                raise PlaybackError()
            expected = min(count, lease.length - lease._position)
            if not expected:
                return b''
            if (session.reads >= self._limits.reads_per_session
                    or session.charged + expected > self._limits.session_bytes
                    or self._charged + expected > self._limits.total_bytes):
                raise PlaybackError()
            offset = lease._offset + lease._position
            lease._busy = True
            session.reads += 1
            session.charged += expected
            self._charged += expected
        failed = True
        try:
            data = session.source.read_at(offset, expected, lambda: self._lease_live(lease))
            self._lease_live(lease)
            if type(data) is not bytes or len(data) != expected:
                raise PlaybackError()
            with self._lock:
                self._lease_state(lease)
                lease._position += len(data)
            failed = False
            return data
        except Exception:
            raise PlaybackError() from None
        finally:
            self._finish(lease, failed)

    def _close_lease(self, lease):
        session = lease._session
        with self._lock:
            lease._close_requested = True
            if lease._busy:
                return False
            lease._closed = True
            session.leases.discard(lease)
            if not self._closed and session.state == 'ready':
                session.idle_deadline = self._now() + self._limits.idle_seconds
        self._drain(session)
        return True

    def release(self, token):
        """Reject new reads now; True only after strict source close succeeds.

        An existing request lease remains charged until its caller closes it
        or its request deadline elapses; a busy native operation also has to
        return. False never means the file is ready for mutation.
        """
        self._token(token)
        with self._lock:
            if token in self._released:
                return True
            session = self._sessions.get(token)
            if session is None:
                raise PlaybackError()
            if session.state != 'uncertain':
                session.state = 'closing'
        return self._drain(session)

    def stats(self):
        with self._lock:
            sessions = list(self._sessions.values())
            return {'closed': self._closed, 'sessions': len(sessions),
                    'preparing': sum(s.preparing for s in sessions),
                    'uncertain': sum(s.state == 'uncertain' for s in sessions),
                    'requests': sum(len(s.leases) for s in sessions),
                    'prepares': self._prepares, 'charged_bytes': self._charged,
                    'prepare_charged_bytes': self._prepare_charged,
                    'sweeper_alive': self._thread is not None and self._thread.is_alive()}

    def close(self):
        """Stop admission and the reaper; report unresolved source/lease pins.

        Callers must close requests in finally blocks. Repeating this manager
        close can finish drained requests, but never retries an unsure source
        close or claims that synchronous native IO has been interrupted.
        """
        self._fail_closed()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.25)
        with self._lock:
            ok = not self._sessions and not (thread is not None and thread.is_alive())
            if not ok:
                self._retain()
            return ok

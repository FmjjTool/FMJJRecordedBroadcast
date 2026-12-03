"""Single-request parent-side queries over one borrowed archive input registry.

No transport, worker, ownership transfer, lifecycle delegation or archive
success verdict is provided. Reply budgets prepay whole potential frames;
short reads do not refund. Limits and cancellation remain cooperative.
"""
from __future__ import annotations

from contextlib import contextmanager
import math
import struct
import threading
import time

from archive_safety import ArchiveSafetyError
from .archive_output import ensure_archive_output_available
from .archive_input_registry import ArchiveInputRegistry
from .archive_input_protocol import (
    OP_COUNT, OP_ENTRY, OP_READ, decode_request, encode_reply,
)

_REQUESTS = 1000000
_REPLY_BYTES = 256 * 1024**3
_INDEX = struct.Struct('<I')
_READ = struct.Struct('<IQI')
_ENTRY = struct.Struct('<IQ32sI')
_RANGE = struct.Struct('<IQ')


def _integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ArchiveSafetyError()
    return value


class ArchiveInputBroker:
    """One immutable registry binding; each dispatch returns exactly one frame.

COUNT/ENTRY linearize at their final public manifest observation and READ at
its public registry.read success. Later healthy registry.close does not
withdraw copied history; this broker's own revocation still denies replies.
    """
    def __init__(self, registry, *, run_id, check, max_requests,
                 max_reply_bytes, timeout=60):
        self._request_limit = _integer(max_requests, _REQUESTS)
        self._reply_limit = _integer(max_reply_bytes, _REPLY_BYTES)
        self._timeout = _integer(timeout, 1800)
        if (type(registry) is not ArchiveInputRegistry or not callable(check)
                or type(run_id) is not bytes or len(run_id) != 16):
            raise ArchiveSafetyError()
        try:
            manifest = registry.manifest
            if type(manifest) is not tuple or not 1 <= len(manifest) <= 10000:
                raise ArchiveSafetyError()
        except BaseException:
            raise ArchiveSafetyError() from None
        self._registry = registry
        self._manifest = manifest
        self._run_id = run_id
        self._external_check = check
        self._requests = self._reply_bytes = 0
        self._next_seq = 1
        self._deadline = None
        self._lock = threading.RLock()
        self._revoked = threading.Event()
        self._active = None
        self._generation = object()
        self._close_started = False
        self._state = 'accepting'

    def _pure(self, token):
        now = time.monotonic() if self._deadline is not None else None
        ensure_archive_output_available()
        if (self._active is not token or self._close_started or self._revoked.is_set()
                or self._state != 'accepting' or self._deadline is None
                or type(now) not in (int, float) or not math.isfinite(now)
                or now > self._deadline):
            raise ArchiveSafetyError()

    def _checkpoint(self, token):
        self._pure(token)
        self._external_check()
        self._pure(token)

    def _reserve_reply(self, length):
        if self._reply_bytes + length > self._reply_limit:
            raise ArchiveSafetyError()
        self._reply_bytes += length

    @contextmanager
    def _operation(self):
        with self._lock:
            if self._active is not None:
                self.abort()
                raise ArchiveSafetyError()
            if self._state != 'accepting' or self._close_started or self._revoked.is_set():
                raise ArchiveSafetyError()
            token = object()
            self._active = token
            try:
                if self._deadline is None:
                    now = time.monotonic()
                    if type(now) not in (int, float) or not math.isfinite(now):
                        raise ArchiveSafetyError()
                    self._deadline = now + self._timeout
                self._pure(token)
                yield token
            except BaseException:
                self._revoked.set()
                self._state = 'failed'
                raise ArchiveSafetyError() from None
            finally:
                if self._active is token:
                    self._active = None

    def dispatch(self, request_frame):
        """Query one exact frame; invalid accepted calls permanently revoke."""
        with self._operation() as token:
            request = decode_request(request_frame)
            if (request.run_id != self._run_id or request.seq != self._next_seq
                    or self._requests >= self._request_limit):
                raise ArchiveSafetyError()
            self._requests += 1
            self._next_seq += 1
            self._checkpoint(token)
            if request.op == OP_COUNT:
                self._reserve_reply(52)
                if self._registry.manifest is not self._manifest:
                    raise ArchiveSafetyError()
                payload = _INDEX.pack(len(self._manifest))
            elif request.op == OP_ENTRY:
                index = _INDEX.unpack(request.payload)[0]
                if index >= len(self._manifest):
                    raise ArchiveSafetyError()
                entry = self._manifest[index]
                name = entry.name.encode('utf-8', errors='strict')
                self._reserve_reply(96 + len(name))
                if self._registry.manifest is not self._manifest:
                    raise ArchiveSafetyError()
                payload = _ENTRY.pack(index, entry.size, entry.sha256, len(name)) + name
            elif request.op == OP_READ:
                index, offset, length = _READ.unpack(request.payload)
                if index >= len(self._manifest) or offset + length > self._manifest[index].size:
                    raise ArchiveSafetyError()
                self._reserve_reply(60 + length)
                block = self._registry.read(index, offset, length)
                self._pure(token)
                if (type(block) is not bytes or len(block) > length
                        or (length and not block) or (not length and block)):
                    raise ArchiveSafetyError()
                payload = _RANGE.pack(index, offset) + block
            else:
                raise ArchiveSafetyError()
            reply = encode_reply(request_frame, payload=payload)
            self._pure(token)
        return reply

    def abort(self):
        self._revoked.set()

    def close(self):
        self.abort()
        with self._lock:
            if self._active is not None:
                raise ArchiveSafetyError()
            if self._close_started:
                return True
            self._close_started = True
            self._state = 'closed'
            self._generation = None
            self._registry = self._manifest = self._external_check = None
            return True

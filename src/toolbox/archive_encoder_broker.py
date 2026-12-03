"""Parent-side bounded stream parser and sole seekable-output dispatcher.

The parent must supply an already opened exact ArchiveSeekableOutput. Only its
type is checked here; finished does not attest the owner's open or seal state.
This module does not provide transport, processes, sealing, closing, keeping,
or publication. FINISH plus end_input confirms only well-formed session input.
Cancellation is cooperative: an owner call already in flight may make partial
progress. Revocation visible at the final checkpoint prevents its acknowledgement.
"""
from __future__ import annotations

from contextlib import contextmanager
import math
import struct
import threading
import time

from archive_safety import ArchiveSafetyError
from .archive_seekable_output import ArchiveSeekableOutput
from .archive_encoder_protocol import (
    HEADER_SIZE, MAX_FRAME_SIZE, MAX_PAYLOAD,
    OP_TELL, OP_SEEK, OP_WRITE, OP_SET_SIZE, OP_FLUSH, OP_FINISH, OP_FAIL,
    decode_header, decode_request, encode_reply,
)

_WIRE_BYTES = 256 * 1024**3
_FRAMES = 1000000
_FEEDS = 4000000


def _positive_integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ArchiveSafetyError()
    return value


class ArchiveOutputBroker:
    """One non-reusable run, with strict sequence and independent limits.

max_bytes counts all wire bytes, including headers. Empty feeds count toward
max_feeds. At most 65,584 pending bytes are held; a feed is at most 65,536
bytes. At most 1,366 56-byte replies can be returned by any feed (including
a previously partial minimum-size frame). A rejected feed returns no tuple;
operations already dispatched by that feed cannot be rolled back.
    Each data-frame acknowledgement also requires output.check(), including
    that owner's existing operation-budget and native identity-check costs.

The operation RLock serializes callers and detects same-thread reentry. The
sticky Event revokes without waiting for an owner operation or this lock.
"""
    def __init__(self, output, *, run_id, check, max_bytes, max_frames,
                 max_feeds, timeout=60):
        if (type(output) is not ArchiveSeekableOutput
                or type(run_id) is not bytes or len(run_id) != 16
                or not callable(check)
                or type(timeout) not in (int, float)
                or not 0 < timeout <= 1800 or not math.isfinite(timeout)):
            raise ArchiveSafetyError()
        self._max_bytes = _positive_integer(max_bytes, _WIRE_BYTES)
        self._max_frames = _positive_integer(max_frames, _FRAMES)
        self._max_feeds = _positive_integer(max_feeds, _FEEDS)
        self._output = output
        self._run_id = run_id
        self._external_check = check
        try:
            now = time.monotonic()
            if type(now) not in (int, float) or not math.isfinite(now):
                raise ArchiveSafetyError()
            self._deadline = now + timeout
        except BaseException:
            raise ArchiveSafetyError() from None
        self._lock = threading.RLock()
        self._revoked = threading.Event()
        self._active = None
        self._state = 'accepting'
        self._pending = bytearray()
        self._header = None
        self._next_seq = 1
        self._wire_bytes = self._frames = self._feeds = 0

    @property
    def finished(self):
        """True only after a valid FINISH and successful end_input."""
        return (self._state == 'finished' and self._active is None
                and not self._revoked.is_set())

    def abort(self):
        """Revoke promptly without closing or interrupting the output owner."""
        self._revoked.set()

    def _pure(self, token, *, states=('accepting', 'candidate')):
        # Time is read before the final state/token/Event checks. No external
        # checkpoint or owner IO follows the final invocation before return.
        now = time.monotonic()
        if (type(now) not in (int, float) or not math.isfinite(now)
                or now > self._deadline or self._active is not token
                or self._state not in states or self._revoked.is_set()):
            raise ArchiveSafetyError()

    def _checkpoint(self, token):
        self._pure(token)
        self._external_check()
        self._pure(token)

    @contextmanager
    def _operation(self, *, candidate=False):
        with self._lock:
            if self._active is not None:
                self._revoked.set()
                raise ArchiveSafetyError()
            token = object()
            self._active = token
            try:
                self._pure(token, states=('candidate',) if candidate else ('accepting',))
                yield token
            except BaseException:
                self._revoked.set()
                self._state = 'failed'
                self._pending.clear()
                self._header = None
                raise ArchiveSafetyError() from None
            finally:
                if self._active is token:
                    self._active = None

    def _accept_header(self):
        header = decode_header(bytes(self._pending))
        if (header.run_id != self._run_id or header.seq != self._next_seq
                or self._frames >= self._max_frames):
            raise ArchiveSafetyError()
        self._frames += 1
        self._next_seq += 1
        self._header = header

    def _dispatch(self, request, token):
        op, payload = request.header.op, request.payload
        self._checkpoint(token)
        if op == OP_TELL:
            result = self._output.tell()
        elif op == OP_SEEK:
            result = self._output.seek(*struct.unpack('<qI', payload))
        elif op == OP_WRITE:
            result = self._output.write(payload)
            if type(result) is not int or result != len(payload):
                raise ArchiveSafetyError()
        elif op == OP_SET_SIZE:
            result = self._output.set_size(struct.unpack('<Q', payload)[0])
            if result is not None:
                raise ArchiveSafetyError()
            result = 0
        elif op == OP_FLUSH:
            result = self._output.flush()
            if result is not None:
                raise ArchiveSafetyError()
            result = 0
        elif op == OP_FINISH:
            result = 0
        elif op == OP_FAIL:
            raise ArchiveSafetyError()
        else:
            raise ArchiveSafetyError()
        self._checkpoint(token)
        if op != OP_FINISH:
            self._output.check()
        reply = encode_reply(op, run_id=self._run_id, seq=request.header.seq, result=result)
        if op == OP_FINISH:
            self._state = 'candidate'
        self._pure(token)
        return reply

    def feed(self, data):
        """Consume exact bytes, accepting split and coalesced frames."""
        with self._operation() as token:
            if (type(data) is not bytes or len(data) > MAX_PAYLOAD
                    or self._feeds >= self._max_feeds
                    or self._wire_bytes + len(data) > self._max_bytes):
                raise ArchiveSafetyError()
            self._feeds += 1
            self._wire_bytes += len(data)
            self._checkpoint(token)
            offset, replies = 0, []
            while offset < len(data):
                if self._state != 'accepting':
                    raise ArchiveSafetyError()
                if self._header is None:
                    amount = min(HEADER_SIZE - len(self._pending), len(data) - offset)
                    self._pending.extend(data[offset:offset + amount])
                    offset += amount
                    if len(self._pending) < HEADER_SIZE:
                        break
                    self._accept_header()
                target = HEADER_SIZE + self._header.payload_len
                amount = min(target - len(self._pending), len(data) - offset)
                self._pending.extend(data[offset:offset + amount])
                offset += amount
                if len(self._pending) > MAX_FRAME_SIZE:
                    raise ArchiveSafetyError()
                if len(self._pending) < target:
                    break
                request = decode_request(bytes(self._pending))
                self._pending.clear()
                self._header = None
                replies.append(self._dispatch(request, token))
            result = tuple(replies)
            self._pure(token)
            return result

    def end_input(self):
        """Accept exactly one candidate FINISH with no incomplete frame."""
        with self._operation(candidate=True) as token:
            self._checkpoint(token)
            if self._pending or self._header is not None:
                raise ArchiveSafetyError()
            self._pure(token, states=('candidate',))
            self._state = 'finished'
            self._pure(token, states=('finished',))

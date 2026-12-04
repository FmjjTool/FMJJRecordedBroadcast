"""Bounded synchronous routing over borrowed archive input and output owners.

The host supplies a private synchronous transport and an absolute deadline.
This module creates no worker, native codec, thread, path or transport owner.
A returned candidate records a completed protocol history, not an archive,
native result, live capability, seal, publication or business-success verdict.
Cancellation cannot interrupt a callback or undo IO already in progress.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct
import threading
import time

from archive_safety import ArchiveSafetyError
from .archive_output import ensure_archive_output_available
from .archive_seekable_output import ArchiveSeekableOutput
from .archive_input_registry import ArchiveInputRegistry
from .archive_encoder_broker import ArchiveOutputBroker
from .archive_input_broker import ArchiveInputBroker
from . import archive_encoder_protocol as _output_wire
from . import archive_input_protocol as _input_wire

_CHUNK = 65536
_BYTES = 256 * 1024**3
_REQUESTS = 1000000
_IO_OPERATIONS = 4000000
_HEADER = struct.Struct('<4sBBH16sQQII')
_LEASE_LOCK = threading.RLock()
_ACTIVE_RESOURCES = {}


def _integer(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ArchiveSafetyError()
    return value


@dataclass(frozen=True, slots=True)
class EncoderCandidate:
    """Historical protocol candidate only; this DTO grants no authority."""
    run_id: bytes


class ArchiveEncoderSession:
    """One run combining the real input broker and P0 output broker.

    The registry must already be open and the output freshly open/writable;
    public check cannot independently establish the latter precondition.
    Only these top-level objects are leased, not hidden source aliases or
    direct host calls. Borrowed lifecycles always remain with the host.
    """
    def __init__(self, registry, output, *, read, write, check, run_id,
                 deadline, max_requests, max_read_bytes, max_write_bytes,
                 max_io_operations):
        try:
            if (type(registry) is not ArchiveInputRegistry
                    or type(output) is not ArchiveSeekableOutput
                    or not callable(read) or not callable(write) or not callable(check)
                    or type(run_id) is not bytes or len(run_id) != 16
                    or type(deadline) not in (int, float) or not math.isfinite(deadline)):
                raise ArchiveSafetyError()
            self._request_limit = _integer(max_requests, _REQUESTS)
            self._read_limit = _integer(max_read_bytes, _BYTES)
            self._write_limit = _integer(max_write_bytes, _BYTES)
            self._io_limit = _integer(max_io_operations, _IO_OPERATIONS)
            self._registry, self._output = registry, output
            self._read, self._write, self._check = read, write, check
            self._run_id, self._deadline = run_id, deadline
            self._lock = threading.RLock()
            self._revoked = threading.Event()
            self._active = self._lease = None
            self._state = 'new'
            self._requests = self._read_bytes = self._write_bytes = self._io_operations = 0
            self._input_seq = self._output_seq = 1
            self._input_broker = self._output_broker = None
            self._cleanup_started = self._close_started = False
            self._cleanup_ok = self._close_ok = False
        except BaseException:
            raise ArchiveSafetyError() from None

    def abort(self):
        """Revoke without waiting for a synchronous callback or run lock."""
        self._revoked.set()

    def _claim(self, token):
        with _LEASE_LOCK:
            conflicts = tuple(_ACTIVE_RESOURCES.get(resource)
                              for resource in (self._registry, self._output))
            if any(lease is not None for lease in conflicts):
                self._revoked.set()
                for lease in conflicts:
                    if lease is not None:
                        lease[0]._revoked.set()
                raise ArchiveSafetyError()
            lease = (self, token)
            self._lease = lease
            try:
                for resource in (self._registry, self._output):
                    _ACTIVE_RESOURCES[resource] = lease
            except BaseException:
                self._release_locked()
                raise

    def _release_locked(self):
        lease = self._lease
        if lease is not None:
            for resource in (self._registry, self._output):
                if _ACTIVE_RESOURCES.get(resource) is lease:
                    del _ACTIVE_RESOURCES[resource]
            self._lease = None

    def _pure(self, token, *, first=False, terminal=False):
        # The last external clock read precedes one atomic pure state gate,
        # terminal commit and lease release. No callback follows that commit.
        now = time.monotonic()
        with _LEASE_LOCK:
            ensure_archive_output_available()
            if (type(now) not in (int, float) or not math.isfinite(now)
                    or now > self._deadline
                    or (first and self._deadline - now > 1800)
                    or self._active is not token or self._state != 'running'
                    or self._close_started or self._revoked.is_set()
                    or self._lease is None
                    or _ACTIVE_RESOURCES.get(self._registry) is not self._lease
                    or _ACTIVE_RESOURCES.get(self._output) is not self._lease):
                raise ArchiveSafetyError()
            if terminal:
                if not self._cleanup_started or not self._cleanup_ok:
                    raise ArchiveSafetyError()
                self._state = 'candidate'
                self._active = None
                self._release_locked()

    def _checkpoint(self, token):
        self._pure(token)
        self._check()
        self._pure(token)

    def _output_check(self, token):
        self._checkpoint(token)
        if self._output.check() is not None:
            raise ArchiveSafetyError()
        self._pure(token)

    def _reserve_io(self, length, *, write=False):
        used, limit = ((self._write_bytes, self._write_limit) if write
                       else (self._read_bytes, self._read_limit))
        if self._io_operations >= self._io_limit or used + length > limit:
            raise ArchiveSafetyError()
        self._io_operations += 1
        if write:
            self._write_bytes += length
        else:
            self._read_bytes += length

    def _raw_read(self, token, length):
        self._checkpoint(token)
        self._reserve_io(length)
        block = self._read(length)
        self._pure(token)
        if type(block) is not bytes or len(block) > length:
            raise ArchiveSafetyError()
        return block

    def _read_exact(self, token, length):
        pending = bytearray()
        while len(pending) < length:
            block = self._raw_read(token, length - len(pending))
            if not block:
                raise ArchiveSafetyError()
            pending.extend(block)
        return bytes(pending)

    def _write_all(self, token, reply):
        offset = 0
        while offset < len(reply):
            chunk = reply[offset:offset + _CHUNK]
            self._checkpoint(token)
            self._reserve_io(len(chunk), write=True)
            count = self._write(chunk)
            self._pure(token)
            if type(count) is not int or not 1 <= count <= len(chunk):
                raise ArchiveSafetyError()
            offset += count

    def _accept_header(self, header):
        if header[:4] == _output_wire.REQUEST_MAGIC:
            record = _output_wire.decode_header(header)
            op, seq, length = record.op, record.seq, record.payload_len
            if record.run_id != self._run_id or seq != self._output_seq:
                raise ArchiveSafetyError()
            output = True
        elif header[:4] == _input_wire.REQUEST_MAGIC:
            magic, version, op, flags, run_id, seq, stream, length, reserved = _HEADER.unpack(header)
            if (magic != _input_wire.REQUEST_MAGIC or version != _input_wire.VERSION
                    or op not in (_input_wire.OP_COUNT, _input_wire.OP_ENTRY, _input_wire.OP_READ)
                    or flags or run_id != self._run_id or seq != self._input_seq
                    or stream or reserved
                    or length != {_input_wire.OP_COUNT: 0, _input_wire.OP_ENTRY: 4,
                                  _input_wire.OP_READ: 16}[op]):
                raise ArchiveSafetyError()
            output = False
        else:
            raise ArchiveSafetyError()
        if self._requests >= self._request_limit:
            raise ArchiveSafetyError()
        self._requests += 1
        if output:
            self._output_seq += 1
        else:
            self._input_seq += 1
        return output, op, seq, length

    def _output_reply(self, token, frame, op, seq, length):
        reply = None
        for offset in range(0, len(frame), _CHUNK):
            self._checkpoint(token)
            replies = self._output_broker.feed(frame[offset:offset + _CHUNK])
            self._pure(token)
            last = offset + _CHUNK >= len(frame)
            if type(replies) is not tuple or len(replies) != (1 if last else 0):
                raise ArchiveSafetyError()
            if last:
                reply = replies[0]
        decoded = _output_wire.decode_reply(reply)
        header = decoded.header
        if ((header.op, header.run_id, header.seq, header.stream_id)
                != (op, self._run_id, seq, 1)
                or (op == _output_wire.OP_WRITE and decoded.result != length)):
            raise ArchiveSafetyError()
        self._pure(token)
        return reply

    def _drive(self, token):
        while True:
            header = self._read_exact(token, _output_wire.HEADER_SIZE)
            output, op, seq, length = self._accept_header(header)
            frame = header + self._read_exact(token, length)
            if output:
                reply = self._output_reply(token, frame, op, seq, length)
            else:
                _input_wire.decode_request(frame)
                self._checkpoint(token)
                reply = self._input_broker.dispatch(frame)
                self._pure(token)
                _input_wire.decode_reply(reply, request_frame=frame)
            self._write_all(token, reply)
            if output and op == _output_wire.OP_FINISH:
                if self._raw_read(token, 1) != b'':
                    raise ArchiveSafetyError()
                self._checkpoint(token)
                self._output_broker.end_input()
                self._pure(token)
                finished = self._output_broker.finished
                self._pure(token)
                if finished is not True:
                    raise ArchiveSafetyError()
                return

    def _cleanup(self):
        # No caller check is required to revoke our own already-owned helpers.
        # A first unknown result retains the complete local graph and leases.
        if self._cleanup_started:
            return self._cleanup_ok
        self._cleanup_started = True
        try:
            if self._output_broker is not None:
                self._output_broker.abort()
            if self._input_broker is not None:
                self._input_broker.abort()
                if self._input_broker.close() is not True:
                    raise ArchiveSafetyError()
            self._cleanup_ok = True
            self._input_broker = self._output_broker = None
        except BaseException:
            self._cleanup_ok = False
        return self._cleanup_ok

    def run(self):
        """Route one mixed stream and return only its historical candidate."""
        if not self._lock.acquire(blocking=False):
            self.abort()
            raise ArchiveSafetyError() from None
        token = None
        try:
            with _LEASE_LOCK:
                if (self._active is not None or self._state != 'new'
                        or self._close_started or self._revoked.is_set()):
                    self.abort()
                    raise ArchiveSafetyError()
                token = object()
                self._active, self._state = token, 'running'
            self._claim(token)
            self._pure(token, first=True)
            self._output_check(token)
            checkpoint = lambda: self._checkpoint(token)
            self._checkpoint(token)
            self._output_broker = ArchiveOutputBroker(
                self._output, run_id=self._run_id, check=checkpoint, timeout=1800,
                max_bytes=self._read_limit, max_frames=self._request_limit,
                max_feeds=2 * self._request_limit)
            self._checkpoint(token)
            self._input_broker = ArchiveInputBroker(
                self._registry, run_id=self._run_id, check=checkpoint, timeout=1800,
                max_requests=self._request_limit, max_reply_bytes=self._write_limit)
            self._checkpoint(token)
            self._drive(token)
            if not self._cleanup():
                raise ArchiveSafetyError()
            self._output_check(token)
            self._checkpoint(token)
            candidate = EncoderCandidate(self._run_id)
            self._pure(token, terminal=True)
            return candidate
        except BaseException:
            if token is not None:
                self.abort()
                cleaned = self._cleanup()
                with _LEASE_LOCK:
                    if self._active is token:
                        self._active = None
                        self._state = 'failed' if cleaned else 'quarantined'
                        if cleaned:
                            self._release_locked()
            raise ArchiveSafetyError() from None
        finally:
            self._lock.release()

    def close(self):
        """Release local references only; unknown cleanup remains sticky."""
        self.abort()
        if not self._lock.acquire(blocking=False):
            raise ArchiveSafetyError() from None
        try:
            with _LEASE_LOCK:
                if self._active is not None:
                    raise ArchiveSafetyError()
                if self._close_started:
                    return self._close_ok
                self._close_started = True
            self._close_ok = self._cleanup()
            if not self._close_ok:
                return False
            with _LEASE_LOCK:
                self._release_locked()
                self._state = 'closed'
                self._registry = self._output = None
                self._read = self._write = self._check = None
            return True
        except BaseException:
            raise ArchiveSafetyError() from None
        finally:
            self._lock.release()


def run_encoder(session):
    """Drive an exact session; this function never fabricates a candidate."""
    try:
        if type(session) is not ArchiveEncoderSession:
            raise ArchiveSafetyError()
        return session.run()
    except BaseException:
        raise ArchiveSafetyError() from None

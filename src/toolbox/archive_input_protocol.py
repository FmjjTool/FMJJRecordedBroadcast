"""Bounded single-query bytes for borrowed archive input metadata and reads.

This codec has no transport, source ownership or archive-success meaning.
Replies are decoded only with their complete original request. Metadata is
historical; a range reply is not an independently authenticated full digest.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct
import unicodedata

from archive_safety import ArchiveSafetyError, safe_component

REQUEST_MAGIC = b'A7IQ'
REPLY_MAGIC = b'A7IP'
VERSION = 1
HEADER_SIZE = 48
MAX_REQUEST_SIZE = 64
MAX_REPLY_SIZE = 65596
MAX_READ_BYTES = 65536
MAX_NAME_BYTES = 4096

OP_COUNT = 1
OP_ENTRY = 2
OP_READ = 3

_HEADER = struct.Struct('<4sBBH16sQQII')
_INDEX = struct.Struct('<I')
_READ = struct.Struct('<IQI')
_ENTRY = struct.Struct('<IQ32sI')
_RANGE = struct.Struct('<IQ')
_FILE_BYTES = 16 * 1024**3
_ENTRIES = 10000
_MAX_U64 = (1 << 64) - 1
_OPS = (OP_COUNT, OP_ENTRY, OP_READ)


@dataclass(frozen=True, slots=True)
class InputRequest:
    op: int
    run_id: bytes
    seq: int
    payload: bytes


@dataclass(frozen=True, slots=True)
class InputReply:
    op: int
    run_id: bytes
    seq: int
    payload: bytes


def _identity(op, run_id, seq):
    if (type(op) is not int or op not in _OPS
            or type(run_id) is not bytes or len(run_id) != 16
            or type(seq) is not int or not 1 <= seq <= _MAX_U64):
        raise ArchiveSafetyError()


def _request_payload(op, payload):
    if type(payload) is not bytes or len(payload) > 16:
        raise ArchiveSafetyError()
    if len(payload) != {OP_COUNT: 0, OP_ENTRY: 4, OP_READ: 16}[op]:
        raise ArchiveSafetyError()
    if op == OP_ENTRY:
        if _INDEX.unpack(payload)[0] >= _ENTRIES:
            raise ArchiveSafetyError()
    elif op == OP_READ:
        index, offset, length = _READ.unpack(payload)
        if (index >= _ENTRIES or offset > _FILE_BYTES
                or length > MAX_READ_BYTES or offset + length > _FILE_BYTES):
            raise ArchiveSafetyError()


def _name(data):
    if type(data) is not bytes or not 1 <= len(data) <= MAX_NAME_BYTES:
        raise ArchiveSafetyError()
    name = data.decode('utf-8', errors='strict')
    if unicodedata.normalize('NFC', name) != name:
        raise ArchiveSafetyError()
    parts = name.split('/')
    if len(parts) > 32:
        raise ArchiveSafetyError()
    for part in parts:
        safe_component(part, max_length=255)


def _reply_payload(request, payload):
    if type(payload) is not bytes or len(payload) > MAX_REPLY_SIZE - HEADER_SIZE:
        raise ArchiveSafetyError()
    op = request.op
    if op == OP_COUNT:
        if len(payload) != 4 or not 1 <= _INDEX.unpack(payload)[0] <= _ENTRIES:
            raise ArchiveSafetyError()
    elif op == OP_ENTRY:
        if not 49 <= len(payload) <= 48 + MAX_NAME_BYTES:
            raise ArchiveSafetyError()
        index, size, digest, name_size = _ENTRY.unpack(payload[:48])
        if (index != _INDEX.unpack(request.payload)[0] or size > _FILE_BYTES
                or not 1 <= name_size <= MAX_NAME_BYTES or len(payload) != 48 + name_size):
            raise ArchiveSafetyError()
        _name(payload[48:])
    elif op == OP_READ:
        if not 12 <= len(payload) <= 12 + MAX_READ_BYTES:
            raise ArchiveSafetyError()
        index, offset = _RANGE.unpack(payload[:12])
        expected_index, expected_offset, length = _READ.unpack(request.payload)
        actual = len(payload) - 12
        if (index != expected_index or offset != expected_offset or actual > length
                or (length and not actual) or (not length and actual)):
            raise ArchiveSafetyError()


def _pack(magic, op, run_id, seq, payload):
    return _HEADER.pack(magic, VERSION, op, 0, run_id, seq, 0, len(payload), 0) + payload


def _header(frame, *, reply):
    maximum = MAX_REPLY_SIZE if reply else MAX_REQUEST_SIZE
    if type(frame) is not bytes or not HEADER_SIZE <= len(frame) <= maximum:
        raise ArchiveSafetyError()
    magic, version, op, flags, run_id, seq, stream, length, reserved = _HEADER.unpack(frame[:HEADER_SIZE])
    _identity(op, run_id, seq)
    if (magic != (REPLY_MAGIC if reply else REQUEST_MAGIC) or version != VERSION
            or flags or stream or reserved or len(frame) != HEADER_SIZE + length):
        raise ArchiveSafetyError()
    if reply:
        lower, upper = {OP_COUNT: (4, 4), OP_ENTRY: (49, 4144), OP_READ: (12, 65548)}[op]
        if not lower <= length <= upper:
            raise ArchiveSafetyError()
    elif length != {OP_COUNT: 0, OP_ENTRY: 4, OP_READ: 16}[op]:
        raise ArchiveSafetyError()
    return op, run_id, seq


def _request(frame):
    op, run_id, seq = _header(frame, reply=False)
    payload = frame[HEADER_SIZE:]
    _request_payload(op, payload)
    return InputRequest(op, run_id, seq, payload)


def encode_request(op, *, run_id, seq, payload=b''):
    """Return exact bytes for one bounded COUNT, ENTRY or READ query."""
    try:
        _identity(op, run_id, seq)
        _request_payload(op, payload)
        return _pack(REQUEST_MAGIC, op, run_id, seq, payload)
    except BaseException:
        raise ArchiveSafetyError() from None


def decode_request(frame):
    """Return a flat immutable DTO only after complete request validation."""
    try:
        return _request(frame)
    except BaseException:
        raise ArchiveSafetyError() from None


def encode_reply(request_frame, *, payload):
    """Return exact reply bytes bound to a complete original request."""
    try:
        if type(payload) is not bytes or len(payload) > MAX_REPLY_SIZE - HEADER_SIZE:
            raise ArchiveSafetyError()
        request = _request(request_frame)
        _reply_payload(request, payload)
        return _pack(REPLY_MAGIC, request.op, request.run_id, request.seq, payload)
    except BaseException:
        raise ArchiveSafetyError() from None


def decode_reply(frame, *, request_frame):
    """Validate schema and all request correlation before returning a DTO."""
    try:
        op, run_id, seq = _header(frame, reply=True)
        request = _request(request_frame)
        if (op, run_id, seq) != (request.op, request.run_id, request.seq):
            raise ArchiveSafetyError()
        payload = frame[HEADER_SIZE:]
        _reply_payload(request, payload)
        return InputReply(op, run_id, seq, payload)
    except BaseException:
        raise ArchiveSafetyError() from None

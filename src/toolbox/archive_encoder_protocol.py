"""Bounded binary messages for an untrusted seekable archive encoder.

This module describes bytes only. A FINISH message is a candidate end of input,
not a seal, publication, native encoder result, or successful archive verdict.
No user-controlled string is accepted as an error or encoded in a reply.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct

from archive_safety import ArchiveSafetyError

REQUEST_MAGIC = b'A7RQ'
REPLY_MAGIC = b'A7RP'
VERSION = 1
HEADER_SIZE = 48
MAX_PAYLOAD = 65536
MAX_FRAME_SIZE = HEADER_SIZE + MAX_PAYLOAD
REPLY_SIZE = HEADER_SIZE + 8

OP_TELL = 1
OP_SEEK = 2
OP_WRITE = 3
OP_SET_SIZE = 4
OP_FLUSH = 5
OP_FINISH = 6
OP_FAIL = 7

_HEADER = struct.Struct('<4sBBH16sQQII')
_SEEK = struct.Struct('<qI')
_U64 = struct.Struct('<Q')
_U32 = struct.Struct('<I')
_MAX_U64 = (1 << 64) - 1
_OPS = (OP_TELL, OP_SEEK, OP_WRITE, OP_SET_SIZE, OP_FLUSH, OP_FINISH, OP_FAIL)


@dataclass(frozen=True)
class FrameHeader:
    magic: bytes
    version: int
    op: int
    flags: int
    run_id: bytes
    seq: int
    stream_id: int
    payload_len: int
    reserved: int


@dataclass(frozen=True)
class Request:
    header: FrameHeader
    payload: bytes


@dataclass(frozen=True)
class Reply:
    header: FrameHeader
    result: int


def _identity(op, run_id, seq, stream_id):
    if (type(op) is not int or op not in _OPS
            or type(run_id) is not bytes or len(run_id) != 16
            or type(seq) is not int or not 1 <= seq <= _MAX_U64
            or type(stream_id) is not int or stream_id != 1):
        raise ArchiveSafetyError()


def _request_length(op, length):
    expected = {OP_TELL: 0, OP_SEEK: 12, OP_SET_SIZE: 8,
                OP_FLUSH: 0, OP_FINISH: 0, OP_FAIL: 4}
    if (not 0 <= length <= MAX_PAYLOAD
            or (op != OP_WRITE and length != expected[op])):
        raise ArchiveSafetyError()


def _request_payload(op, payload):
    if type(payload) is not bytes:
        raise ArchiveSafetyError()
    _request_length(op, len(payload))
    if op == OP_SEEK and _SEEK.unpack(payload)[1] not in (0, 1, 2):
        raise ArchiveSafetyError()
    if op == OP_FAIL and _U32.unpack(payload)[0] not in (1, 2, 3, 4):
        raise ArchiveSafetyError()


def encode_request(op, *, run_id, seq, payload=b'', stream_id=1):
    """Encode one exact request; numeric and byte subclasses are rejected."""
    _identity(op, run_id, seq, stream_id)
    _request_payload(op, payload)
    return _HEADER.pack(REQUEST_MAGIC, VERSION, op, 0, run_id, seq,
                        stream_id, len(payload), 0) + payload


def decode_header(header, *, reply=False):
    """Validate a complete 48-byte header before accepting its body."""
    if type(header) is not bytes or len(header) != HEADER_SIZE or type(reply) is not bool:
        raise ArchiveSafetyError()
    result = FrameHeader(*_HEADER.unpack(header))
    _identity(result.op, result.run_id, result.seq, result.stream_id)
    if (result.magic != (REPLY_MAGIC if reply else REQUEST_MAGIC)
            or result.version != VERSION or result.flags or result.reserved):
        raise ArchiveSafetyError()
    if reply:
        if result.op == OP_FAIL or result.payload_len != 8:
            raise ArchiveSafetyError()
    else:
        _request_length(result.op, result.payload_len)
    return result


def decode_request(frame):
    """Decode one complete frame, rejecting missing or trailing bytes."""
    if type(frame) is not bytes or not HEADER_SIZE <= len(frame) <= MAX_FRAME_SIZE:
        raise ArchiveSafetyError()
    header = decode_header(frame[:HEADER_SIZE])
    if len(frame) != HEADER_SIZE + header.payload_len:
        raise ArchiveSafetyError()
    payload = frame[HEADER_SIZE:]
    _request_payload(header.op, payload)
    return Request(header, payload)


def _reply_result(op, result):
    if (op == OP_FAIL or type(result) is not int or not 0 <= result <= _MAX_U64
            or (op == OP_WRITE and result > MAX_PAYLOAD)
            or (op not in (OP_TELL, OP_SEEK, OP_WRITE) and result != 0)):
        raise ArchiveSafetyError()


def encode_reply(op, *, run_id, seq, result=0, stream_id=1):
    """Encode a bounded numeric acknowledgement, never arbitrary content."""
    _identity(op, run_id, seq, stream_id)
    _reply_result(op, result)
    return _HEADER.pack(REPLY_MAGIC, VERSION, op, 0, run_id, seq,
                        stream_id, 8, 0) + _U64.pack(result)


def decode_reply(frame):
    """Decode an exact numeric reply; correlation is the caller's duty."""
    if type(frame) is not bytes or len(frame) != REPLY_SIZE:
        raise ArchiveSafetyError()
    header = decode_header(frame[:HEADER_SIZE], reply=True)
    result = _U64.unpack(frame[HEADER_SIZE:])[0]
    _reply_result(header.op, result)
    return Reply(header, result)

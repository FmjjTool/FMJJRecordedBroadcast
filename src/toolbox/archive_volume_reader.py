"""Bounded logical reads over one borrowed, already-sealed exact volume group.

The captured receipt is historical, not a live lease or a new range digest.
Only public group.read is used; lifecycle and native budgets stay with the
host. Short reads return their continuous prefix without filling the segment.
"""
from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
import math
import threading
import time

from archive_safety import ArchiveSafetyError
from .archive_output import ensure_archive_output_available
from .archive_volume_output import ArchiveVolumeOutput, GroupReceipt, MemberReceipt

_CHUNK = 65536
_FILE_BYTES = 16 * 1024**3
_GROUP_BYTES = 64 * 1024**3
_READ_BYTES = 256 * 1024**3
_OPERATIONS = 1000000
_MEMBERS = 1024
_ENDED = object()


def _integer(value, maximum, *, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ArchiveSafetyError()
    return value


class _VolumeBlocks:
    __slots__ = ('_reader', '_offset', '_block_size', '_done')

    def __init__(self, reader, block_size):
        self._reader = reader
        self._offset = 0
        self._block_size = block_size
        self._done = False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            if type(self) is not _VolumeBlocks or type(self._reader) is not ArchiveVolumeReader:
                raise ArchiveSafetyError()
            result = self._reader._step(self)
        except BaseException:
            raise ArchiveSafetyError() from None
        if result is _ENDED:
            raise StopIteration
        return result


class ArchiveVolumeReader:
    """One stateless logical address space, with local cumulative read limits.

    N prepays M+2 construction units, then 4+3K for a healthy read with K
    public group calls. A successful EOF step costs seven units once; later
    exhausted steps only check local reentry and bounded iterator state.
    """
    def __init__(self, group, *, check, max_read_bytes, max_operations, timeout=1800):
        try:
            self._read_limit = _integer(max_read_bytes, _READ_BYTES)
            self._operation_limit = _integer(max_operations, _OPERATIONS)
            self._timeout = _integer(timeout, 1800)
            if type(group) is not ArchiveVolumeOutput or not callable(check):
                raise ArchiveSafetyError()
            self._operations = self._read_bytes = 0
            self._charge(1)
            receipt = group.receipt
            if (type(receipt) is not GroupReceipt or type(receipt.members) is not tuple
                    or not 1 <= len(receipt.members) <= _MEMBERS
                    or type(receipt.sha256) is not bytes or len(receipt.sha256) != 32):
                raise ArchiveSafetyError()
            _integer(receipt.total_bytes, _GROUP_BYTES)
            members = receipt.members
            self._charge(len(members) + 1)
            prefix, total, width = [0], 0, None
            for index, member in enumerate(members):
                if (type(member) is not MemberReceipt or type(member.index) is not int
                        or member.index != index or type(member.sha256) is not bytes
                        or len(member.sha256) != 32):
                    raise ArchiveSafetyError()
                size = _integer(member.size, _FILE_BYTES)
                if width is None:
                    width = size
                if (size != width if index < len(members) - 1 else size > width):
                    raise ArchiveSafetyError()
                total += size
                if total > _GROUP_BYTES:
                    raise ArchiveSafetyError()
                prefix.append(total)
            if total != receipt.total_bytes:
                raise ArchiveSafetyError()
            self._prefix = tuple(prefix)
            self._total = total
            self._group = group
            self._receipt = receipt
            self._external_check = check
            self._lock = threading.RLock()
            self._revoked = threading.Event()
            self._active = self._deadline = None
            self._generation = object()
            self._close_started = False
            self._state = 'accepting'
        except BaseException:
            raise ArchiveSafetyError() from None

    def _charge(self, count):
        if self._operations + count > self._operation_limit:
            raise ArchiveSafetyError()
        self._operations += count

    def _fail(self):
        self._revoked.set()
        if not self._close_started:
            self._state = 'failed'

    def _pure(self, token):
        now = time.monotonic()
        ensure_archive_output_available()
        if (self._active is not token or self._revoked.is_set() or self._close_started
                or self._state != 'accepting' or self._deadline is None
                or type(now) not in (int, float) or not math.isfinite(now)
                or now > self._deadline):
            raise ArchiveSafetyError()

    def _iterator_args(self, iterator):
        _integer(iterator._offset, self._total, zero=True)
        _integer(iterator._block_size, _CHUNK)

    @contextmanager
    def _operation(self, iterator=None):
        with self._lock:
            if self._active is not None:
                self.abort()
                raise ArchiveSafetyError() from None
            if iterator is not None:
                try:
                    if type(iterator) is not _VolumeBlocks or type(iterator._done) is not bool:
                        raise ArchiveSafetyError()
                    if iterator._done:
                        self._iterator_args(iterator)
                        yield None
                        return
                except BaseException:
                    self._fail()
                    raise ArchiveSafetyError() from None
            if self._state != 'accepting' or self._close_started or self._revoked.is_set():
                raise ArchiveSafetyError() from None
            token = object()
            self._active = token
            try:
                if self._deadline is None:
                    now = time.monotonic()
                    if type(now) not in (int, float) or not math.isfinite(now):
                        raise ArchiveSafetyError()
                    self._deadline = now + self._timeout
                self._pure(token)
                # Attempt, final bounded join, and final pure/return.
                self._charge(3)
                yield token
            except BaseException:
                self._fail()
                raise ArchiveSafetyError() from None
            finally:
                if self._active is token:
                    self._active = None

    def _read_at(self, token, offset, length):
        _integer(offset, self._total, zero=True)
        _integer(length, _CHUNK, zero=True)
        if offset + length > self._total:
            raise ArchiveSafetyError()
        index = (len(self._prefix) - 2 if offset == self._total
                 else bisect_right(self._prefix, offset) - 1)
        member_offset = offset - self._prefix[index]
        self._charge(1)
        self._pure(token)
        self._external_check()
        self._pure(token)
        if self._read_bytes + length > self._read_limit:
            raise ArchiveSafetyError()
        self._read_bytes += length
        chunks, remaining = [], length
        while True:
            amount = min(remaining, self._prefix[index + 1] - self._prefix[index] - member_offset)
            # Prepay group-call pre, post/pure, and schema/bounded append.
            self._charge(3)
            self._pure(token)
            block = self._group.read(index, member_offset, amount)
            self._pure(token)
            if (type(block) is not bytes or len(block) > amount
                    or (amount and not block) or (not amount and block)):
                raise ArchiveSafetyError()
            chunks.append(block)
            remaining -= len(block)
            if not remaining or len(block) < amount:
                break
            index += 1
            member_offset = 0
        result = b''.join(chunks)
        self._pure(token)
        return result

    def read(self, offset, length):
        with self._operation() as token:
            result = self._read_at(token, offset, length)
        return result

    def blocks(self, block_size=_CHUNK):
        try:
            return _VolumeBlocks(self, block_size)
        except BaseException:
            raise ArchiveSafetyError() from None

    def _step(self, iterator):
        with self._operation(iterator) as token:
            if token is None:
                return _ENDED
            self._iterator_args(iterator)
            offset = iterator._offset
            result = self._read_at(token, offset, min(iterator._block_size, self._total - offset))
            if offset == self._total:
                iterator._done = True
                return _ENDED
            iterator._offset = offset + len(result)
        return result

    def abort(self):
        self._revoked.set()

    def close(self):
        self.abort()
        with self._lock:
            if self._active is not None:
                raise ArchiveSafetyError() from None
            if self._close_started:
                return True
            self._close_started = True
            self._state = 'closed'
            self._generation = None
            self._group = self._receipt = self._prefix = self._external_check = None
            return True

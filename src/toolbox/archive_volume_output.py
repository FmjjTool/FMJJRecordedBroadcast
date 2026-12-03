"""L5 scratch-only group of bounded, independently seekable archive members.

The group owns its anchor, children, capabilities and shared ledger. It is not
a cross-volume logical stream, encoder, transport or publisher. Business
operation costs have fixed control/owner partitions; cleanup is quota-exempt
and bounded by the acquired resource graph. IO deadlines are cooperative.
First uncertain ownership or cleanup retains every unreleased child and pin.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import threading
import time

from archive_safety import ArchiveSafetyError
from .archive_output import ArchiveOutputDirectory, _retain, ensure_archive_output_available
from .archive_seekable_output import ArchiveSeekableBudget, ArchiveSeekableOutput

_CHUNK = 65536
_FILE_BYTES = 16 * 1024**3
_GROUP_BYTES = 64 * 1024**3
_FLOW_BYTES = 256 * 1024**3
_OPERATIONS = 1000000
_MEMBERS = 1024


def _integer(value, maximum, *, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ArchiveSafetyError()
    return value


def _stamp(value):
    if type(value) is not tuple or len(value) != 2:
        raise ArchiveSafetyError()
    _integer(value[0], (1 << 64) - 1, zero=True)
    _integer(value[1], (1 << 128) - 1, zero=True)
    return value


@dataclass(frozen=True, slots=True)
class MemberReceipt:
    index: int
    size: int
    sha256: bytes


@dataclass(frozen=True, slots=True)
class GroupReceipt:
    members: tuple[MemberReceipt, ...]
    total_bytes: int
    sha256: bytes


@dataclass(slots=True, eq=False)
class _MemberEntry:
    index: int
    child: object = None
    capability: object = None
    position: int = 0
    size: int = 0
    released: bool = False


class ArchiveVolumeMember:
    """Opaque group-issued writer capability, never an independent owner."""
    __slots__ = ('_owner', '_generation', '_entry')

    def __new__(cls, *args, **kwargs):
        raise ArchiveSafetyError()

    def _forward(self, operation, *args):
        if type(self) is not ArchiveVolumeMember:
            raise ArchiveSafetyError()
        owner = getattr(self, '_owner', None)
        if type(owner) is not ArchiveVolumeOutput:
            raise ArchiveSafetyError()
        return owner._member_call(self, operation, args)

    def tell(self):
        return self._forward('tell')

    def seek(self, offset, whence=0):
        return self._forward('seek', offset, whence)

    def write(self, data):
        return self._forward('write', data)

    def set_size(self, size):
        return self._forward('set_size', size)

    def flush(self):
        return self._forward('flush')

    def check(self):
        return self._forward('check')


class ArchiveVolumeOutput:
    """Single-use member group with a live, first-opened parent anchor.

    Lock order is group, shared child budget, child directory. Caller checks
    run with a group token already occupied. All acquired member capabilities
    address their own entry while writing; reads require the entire seal.
    _retain and the anchor's _check_open are explicit L5 internal composition,
    not child ledger mutation or a new public native-handle API.
    """
    def __init__(self, parent, *, volume_bytes, max_bytes, max_write_bytes,
                 max_operations, max_members, check, timeout=1800):
        if type(parent) is not str or not callable(check):
            raise ArchiveSafetyError()
        self._volume_bytes = _integer(volume_bytes, _FILE_BYTES)
        self._max_bytes = _integer(max_bytes, _GROUP_BYTES)
        self._max_write_bytes = _integer(max_write_bytes, _FLOW_BYTES)
        self._max_operations = _integer(max_operations, _OPERATIONS)
        self._max_members = _integer(max_members, _MEMBERS)
        self._timeout = _integer(timeout, 1800)
        self._anchor = ArchiveOutputDirectory(parent, create=False)
        self._parent = self._anchor.path
        if not self._parent:
            raise ArchiveSafetyError()
        depth = len(self._parent[3:].split(chr(92))) if self._parent[3:] else 0
        self._anchor_cost = 4 * (depth + 1) + 5
        self._control_limit = max(self._anchor_cost + 32, max_operations // 4)
        self._owner_limit = max_operations - self._control_limit
        if self._control_limit >= max_operations or self._owner_limit < self._anchor_cost + 8:
            raise ArchiveSafetyError()
        self._budget = ArchiveSeekableBudget(max_bytes=max_bytes,
            max_write_bytes=max_write_bytes, max_operations=self._owner_limit,
            max_members=max_members)
        self._control_used = 0
        self._external_check = check
        self._lock = threading.RLock()
        self._aborted = threading.Event()
        self._generation = object()
        self._entries = []
        self._cap_entries = {}
        self._anchor_opened = False
        self._anchor_identity = None
        self._active = self._current_entry = None
        self._deadline = None
        self._state = 'new'
        self._stopped = False
        self._close_started = self._close_ok = False
        self._receipt_value = None
        self.cleanup_ok = True
        self._archive_retained = []

    def _unknown(self, resource=None):
        self._stopped = True
        self._state = 'unknown'
        self._aborted.set()
        self._receipt_value = None
        _retain(self, resource)

    def _classify(self):
        entry = self._current_entry
        uncertain = not self.cleanup_ok or not self._anchor.cleanup_ok
        if entry is not None and (type(entry.child) is not ArchiveSeekableOutput
                                  or not entry.child.cleanup_ok):
            uncertain = True
        try:
            ensure_archive_output_available()
        except BaseException:
            uncertain = True
        if uncertain:
            self._unknown(entry)
        else:
            self._stopped = True
            self._state = 'stopped'
            self._receipt_value = None

    def _pure(self, token):
        now = time.monotonic() if self._deadline is not None else None
        ensure_archive_output_available()
        if (self._active is not token or self._close_started or self._stopped
                or self._aborted.is_set() or not self.cleanup_ok
                or self._state not in ('new', 'opening', 'writing', 'sealing', 'sealed')
                or (self._deadline is not None and now > self._deadline)):
            raise ArchiveSafetyError()
        if self._anchor_opened:
            try:
                self._anchor._check_open()
                if _stamp(self._anchor.identity) != self._anchor_identity:
                    raise ArchiveSafetyError()
            except BaseException:
                self._unknown(self._anchor)
                raise
        entry = self._current_entry
        if entry is not None and (type(entry.child) is not ArchiveSeekableOutput
                                  or not entry.child.cleanup_ok or entry.released):
            self._unknown(entry)
            raise ArchiveSafetyError()

    def _charge(self, count=1):
        if self._control_used + count > self._control_limit:
            raise ArchiveSafetyError()
        self._control_used += count

    def _checkpoint(self, token):
        self._pure(token)
        self._charge()
        self._external_check()
        self._pure(token)

    def _child_check(self, entry):
        token = self._active
        if token is None or self._current_entry is not entry:
            self._unknown(entry)
            raise ArchiveSafetyError()
        self._checkpoint(token)

    def _child_call(self, token, entry, function, *args):
        self._current_entry = entry
        self._pure(token)
        self._charge()
        result = function(*args)
        self._charge()
        self._pure(token)
        return result

    def _final(self, token):
        self._charge()
        self._pure(token)

    @contextmanager
    def _operation(self, states, validate=None):
        with self._lock:
            if self._active is not None:
                self.abort()
                raise ArchiveSafetyError()
            if (self._state not in states or self._stopped or self._close_started
                    or self._aborted.is_set()):
                raise ArchiveSafetyError()
            entry = validate() if validate is not None else None
            token = object()
            self._active, self._current_entry = token, entry
            try:
                self._pure(token)
                self._charge()
                yield token, entry
            except BaseException:
                self._classify()
                raise
            finally:
                if self._active is token:
                    self._active = self._current_entry = None

    def open(self):
        with self._operation(('new',)) as (token, _):
            self._state = 'opening'
            self._deadline = time.monotonic() + self._timeout
            self._checkpoint(token)
            self._charge(self._anchor_cost)
            if not self._anchor.open():
                raise ArchiveSafetyError()
            self._anchor_opened = True
            try:
                self._anchor_identity = _stamp(self._anchor.identity)
            except ArchiveSafetyError:
                self._unknown(self._anchor)
                raise
            self._state = 'writing'
            self._final(token)
        return self

    def _index(self, index):
        _integer(index, self._max_members - 1, zero=True)
        if index >= len(self._entries):
            raise ArchiveSafetyError()
        entry = self._entries[index]
        if type(entry) is not _MemberEntry or entry.index != index or entry.released:
            self._unknown(entry)
            raise ArchiveSafetyError()
        return entry

    def acquire(self, index):
        def validate():
            _integer(index, self._max_members - 1, zero=True)
            if index != len(self._entries):
                raise ArchiveSafetyError()
        with self._operation(('writing',), validate) as (token, _):
            self._checkpoint(token)
            self._charge()
            entry = _MemberEntry(index)
            child = ArchiveSeekableOutput(self._parent, max_bytes=self._volume_bytes,
                max_write_bytes=self._max_write_bytes, max_operations=self._owner_limit,
                budget=self._budget, timeout=self._timeout,
                expected_parent_identity=self._anchor_identity,
                check=lambda: self._child_check(entry))
            entry.child = child
            self._entries.append(entry)
            self._current_entry = entry
            if self._child_call(token, entry, child.open) is not child:
                self._unknown(entry)
                raise ArchiveSafetyError()
            capability = object.__new__(ArchiveVolumeMember)
            capability._owner, capability._generation, capability._entry = self, self._generation, entry
            entry.capability = capability
            self._cap_entries[capability] = entry
            self._final(token)
        return capability

    def _member(self, capability):
        if type(capability) is not ArchiveVolumeMember:
            raise ArchiveSafetyError()
        entry = self._cap_entries.get(capability)
        if (entry is None or capability._owner is not self
                or capability._generation is not self._generation or capability._entry is not entry):
            raise ArchiveSafetyError()
        if (self._index(entry.index) is not entry or entry.capability is not capability):
            self._unknown(entry)
            raise ArchiveSafetyError()
        return entry

    def _member_call(self, capability, operation, args):
        def validate():
            entry = self._member(capability)
            if operation == 'seek':
                offset, whence = args
                if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
                    raise ArchiveSafetyError()
                target = offset + (0 if whence == 0 else entry.position if whence == 1 else entry.size)
                if not 0 <= target <= entry.size:
                    raise ArchiveSafetyError()
            elif operation == 'write':
                if type(args[0]) is not bytes or len(args[0]) > _CHUNK:
                    raise ArchiveSafetyError()
            elif operation == 'set_size':
                _integer(args[0], self._volume_bytes, zero=True)
                if args[0] > entry.size:
                    raise ArchiveSafetyError()
            elif operation not in ('tell', 'flush', 'check'):
                raise ArchiveSafetyError()
            return entry
        with self._operation(('writing',), validate) as (token, entry):
            self._checkpoint(token)
            child = entry.child
            if operation == 'tell':
                result = self._child_call(token, entry, child.tell)
                expected = entry.position
            elif operation == 'seek':
                offset, whence = args
                expected = offset + (0 if whence == 0 else entry.position if whence == 1 else entry.size)
                result = self._child_call(token, entry, child.seek, offset, whence)
                if type(result) is int and result == expected:
                    entry.position = result
            elif operation == 'write':
                data = args[0]
                if data:
                    self._charge()
                result = self._child_call(token, entry, child.write, data)
                expected = len(data)
                if type(result) is int and result == expected:
                    entry.position += result
                    entry.size = max(entry.size, entry.position)
            elif operation == 'set_size':
                result = self._child_call(token, entry, child.set_size, args[0])
                expected = None
                if result is None:
                    entry.size = args[0]
                    entry.position = min(entry.position, entry.size)
            elif operation == 'flush':
                result = self._child_call(token, entry, child.flush)
                expected = None
            else:
                result = self._child_call(token, entry, child.check)
                expected = None
            if ((expected is None and result is not None)
                    or (expected is not None and (type(result) is not int or result != expected))):
                self._unknown(entry)
                raise ArchiveSafetyError()
            self._final(token)
        return result

    def seal(self):
        with self._operation(('writing',)) as (token, _):
            self._checkpoint(token)
            if not self._entries:
                raise ArchiveSafetyError()
            self._state = 'sealing'
            digests = []
            for index, entry in enumerate(self._entries):
                self._charge()
                self._current_entry = entry
                self._pure(token)
                if (entry.size != self._volume_bytes if index < len(self._entries) - 1
                        else not 1 <= entry.size <= self._volume_bytes):
                    raise ArchiveSafetyError()
                digest = self._child_call(token, entry, entry.child.seal)
                if type(digest) is not bytes or len(digest) != 32:
                    self._unknown(entry)
                    raise ArchiveSafetyError()
                digests.append(digest)
            combined, total, receipts = hashlib.sha256(), 0, []
            for index, entry in enumerate(self._entries):
                self._charge()
                self._current_entry = entry
                self._pure(token)
                digest, offset = hashlib.sha256(), 0
                while offset < entry.size:
                    block = self._child_call(token, entry, entry.child.read, offset,
                                             min(_CHUNK, entry.size - offset))
                    if type(block) is not bytes or not 0 < len(block) <= entry.size - offset:
                        self._unknown(entry)
                        raise ArchiveSafetyError()
                    self._charge()
                    digest.update(block)
                    combined.update(block)
                    offset += len(block)
                value = digest.digest()
                if value != digests[index]:
                    self._unknown(entry)
                    raise ArchiveSafetyError()
                # This entry unit also prepays its fixed tuple-freeze copy.
                self._charge()
                receipts.append(MemberReceipt(index, offset, value))
                total += offset
            if not 0 < total <= self._max_bytes:
                self._unknown()
                raise ArchiveSafetyError()
            candidate = GroupReceipt(tuple(receipts), total, combined.digest())
            self._receipt_value = candidate
            self._state = 'sealed'
            self._final(token)
        return candidate

    def _read_entry(self, index, offset, length):
        entry = self._index(index)
        _integer(offset, entry.size, zero=True)
        _integer(length, _CHUNK, zero=True)
        if offset + length > entry.size:
            raise ArchiveSafetyError()
        return entry

    def read(self, index, offset, length):
        with self._operation(('sealed',), lambda: self._read_entry(index, offset, length)) as (token, entry):
            self._checkpoint(token)
            block = self._child_call(token, entry, entry.child.read, offset, length)
            if length:
                self._charge()
            self._final(token)
        return block

    def blocks(self, index, block_size=_CHUNK):
        offset = 0
        def validate():
            _integer(block_size, _CHUNK)
            return self._index(index)
        while True:
            with self._operation(('sealed',), validate) as (token, entry):
                self._checkpoint(token)
                if offset == entry.size:
                    self._final(token)
                    return
                block = self._child_call(token, entry, entry.child.read, offset,
                                         min(block_size, entry.size - offset))
                self._charge()
                offset += len(block)
                self._final(token)
            yield block

    @property
    def receipt(self):
        if self._receipt_value is None:
            return None
        now = time.monotonic()
        try:
            ensure_archive_output_available()
        except ArchiveSafetyError:
            return None
        if (self._active is not None or self._state != 'sealed' or self._stopped
                or self._close_started or not self.cleanup_ok or self._aborted.is_set()
                or self._deadline is None or now > self._deadline):
            return None
        return self._receipt_value

    def abort(self):
        self._aborted.set()

    def close(self):
        self.abort()
        with self._lock:
            if self._active is not None:
                raise ArchiveSafetyError()
            if self._close_started:
                return self._close_ok
            self._close_started, self._close_ok = True, False
            self._generation = object()
            self._receipt_value = None
            current = None
            try:
                ensure_archive_output_available()
                if not self.cleanup_ok or not self._anchor.cleanup_ok:
                    return False
                for entry in reversed(self._entries):
                    current = entry
                    ensure_archive_output_available()
                    if entry.released:
                        continue
                    if type(entry.child) is not ArchiveSeekableOutput or not entry.child.cleanup_ok:
                        return False
                    if entry.child.close() is not True:
                        return False
                    entry.released = True
                current = self._anchor
                ensure_archive_output_available()
                if self._anchor.close() is not True:
                    return False
                self._anchor_opened = False
                self._state, self._close_ok = 'closed', True
                return True
            except BaseException:
                return False
            finally:
                if not self._close_ok:
                    self._unknown(current)

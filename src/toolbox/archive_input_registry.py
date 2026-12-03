"""Bounded registry of borrowed, already-sealed seekable archive sources.

The fixed manifest records completed scans, not simultaneous live leases.
Only public source blocks/read/check are used. Source lifecycle and native
budgets stay with the host; abort is cooperative across source boundaries.
Registry limits are cooperative, not OS quotas or hard IO deadlines.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import threading
import time
import unicodedata

from archive_safety import ArchiveSafetyError, safe_component
from .archive_output import ensure_archive_output_available
from .archive_seekable_output import ArchiveSeekableOutput

_CHUNK = 65536
_FILE_BYTES = 16 * 1024**3
_TOTAL_BYTES = 64 * 1024**3
_READ_BYTES = 256 * 1024**3
_OPERATIONS = 1000000
_ENTRIES = 10000
_NAME_BYTES = 4 * 1024**2


def _integer(value, maximum, *, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ArchiveSafetyError()
    return value


@dataclass(frozen=True, slots=True)
class InputEntry:
    index: int
    name: str
    size: int
    sha256: bytes


class ArchiveInputRegistry:
    """One fixed collection, scanned once, with separately charged reads.

    N charges registry control attempts; source checks and native operations
    retain their independent source budgets. Every scan next conservatively
    prepays 64 KiB, including EOF. Local close never closes a borrowed source.
    """
    def __init__(self, sources, *, max_bytes, max_read_bytes, max_operations,
                 check, timeout=1800):
        self._operation_limit = _integer(max_operations, _OPERATIONS)
        self._max_bytes = _integer(max_bytes, _TOTAL_BYTES)
        self._read_limit = _integer(max_read_bytes, _READ_BYTES)
        self._timeout = _integer(timeout, 1800)
        if type(sources) is not tuple or not 1 <= len(sources) <= _ENTRIES or not callable(check):
            raise ArchiveSafetyError()
        self._operations = self._read_bytes = 0
        self._sources = ()
        self._owners = set()
        self._manifest_value = self._candidate = self._iterator = None
        self._external_check = check
        self._lock = threading.RLock()
        self._aborted = threading.Event()
        self._active = self._deadline = None
        self._generation = object()
        self._close_started = False
        self._state = 'new'
        self._charge()
        records, nodes, name_bytes = [], {}, 0
        try:
            for pair in sources:
                # Also prepays the fixed source-record and tuple-element copy.
                self._charge()
                if type(pair) is not tuple or len(pair) != 2:
                    raise ArchiveSafetyError()
                name, source = pair
                if (type(name) is not str or not 1 <= len(name) <= 4096
                        or type(source) is not ArchiveSeekableOutput or source in self._owners):
                    raise ArchiveSafetyError()
                if len(name.encode('utf-8')) > 4096 or unicodedata.normalize('NFC', name) != name:
                    raise ArchiveSafetyError()
                parts = name.split('/')
                if len(parts) > 32:
                    raise ArchiveSafetyError()
                for depth, part in enumerate(parts, 1):
                    self._charge()
                    safe_component(part, max_length=255)
                    prefix = '/'.join(parts[:depth])
                    key = unicodedata.normalize('NFC', prefix.casefold())
                    directory = depth < len(parts)
                    previous = nodes.get(key)
                    if previous is not None:
                        if previous != (prefix, directory) or not directory:
                            raise ArchiveSafetyError()
                    else:
                        size = len(prefix.encode('utf-8')) + 2
                        if len(nodes) >= _ENTRIES or name_bytes + size > _NAME_BYTES:
                            raise ArchiveSafetyError()
                        name_bytes += size
                        nodes[key] = prefix, directory
                self._owners.add(source)
                records.append((name, source))
            self._sources = tuple(records)
        except BaseException:
            raise ArchiveSafetyError() from None

    def _charge(self, count=1):
        if self._operations + count > self._operation_limit:
            raise ArchiveSafetyError()
        self._operations += count

    def _reserve_read(self, length):
        if self._read_bytes + length > self._read_limit:
            raise ArchiveSafetyError()
        self._read_bytes += length

    def _pure(self, token):
        now = time.monotonic() if self._deadline is not None else None
        ensure_archive_output_available()
        if (self._active is not token or self._close_started or self._aborted.is_set()
                or self._state not in ('new', 'opening', 'opened')
                or (self._deadline is not None and now > self._deadline)):
            raise ArchiveSafetyError()

    def _checkpoint(self, token):
        self._pure(token)
        self._charge()
        self._external_check()
        self._pure(token)

    def _source_call(self, token, function, *args):
        self._pure(token)
        self._charge()
        result = function(*args)
        self._charge()
        self._pure(token)
        return result

    def _next(self, token, iterator):
        self._pure(token)
        self._charge()
        self._reserve_read(_CHUNK)
        ended, block = False, None
        try:
            block = next(iterator)
        except StopIteration:
            ended = True
        self._charge()
        self._pure(token)
        return block, ended

    def _final(self, token):
        self._charge()
        self._pure(token)

    @contextmanager
    def _operation(self, states, validate=None):
        with self._lock:
            if self._active is not None:
                self.abort()
                raise ArchiveSafetyError()
            if (self._state not in states or self._close_started or self._aborted.is_set()):
                raise ArchiveSafetyError()
            try:
                value = validate() if validate is not None else None
            except BaseException:
                raise ArchiveSafetyError() from None
            token = object()
            self._active = token
            try:
                self._pure(token)
                self._charge()
                yield token, value
            except BaseException:
                self._aborted.set()
                self._state = 'stopped'
                self._manifest_value = self._candidate = self._iterator = None
                raise ArchiveSafetyError() from None
            finally:
                if self._active is token:
                    self._active = None

    def open(self):
        with self._operation(('new',)) as (token, _):
            self._state = 'opening'
            self._deadline = time.monotonic() + self._timeout
            self._checkpoint(token)
            candidate, total = [], 0
            self._candidate = candidate
            for index, (name, source) in enumerate(self._sources):
                iterator = self._source_call(token, source.blocks, _CHUNK)
                self._iterator = iterator
                digest, size = hashlib.sha256(), 0
                while True:
                    self._checkpoint(token)
                    block, ended = self._next(token, iterator)
                    if ended:
                        break
                    if (type(block) is not bytes or not 1 <= len(block) <= _CHUNK
                            or size + len(block) > _FILE_BYTES
                            or total + len(block) > self._max_bytes):
                        raise ArchiveSafetyError()
                    self._charge()
                    digest.update(block)
                    size += len(block)
                    total += len(block)
                self._iterator = iterator = None
                self._checkpoint(token)
                if self._source_call(token, source.check) is not None:
                    raise ArchiveSafetyError()
                # Prepays this immutable entry's final tuple-element copy.
                self._charge()
                candidate.append(InputEntry(index, name, size, digest.digest()))
            self._manifest_value = tuple(candidate)
            self._candidate = None
            self._state = 'opened'
            self._final(token)
        return self

    def _read(self, index, offset, amount, *, block_mode=False):
        def validate():
            _integer(index, len(self._sources) - 1, zero=True)
            entry = self._manifest_value[index]
            _integer(offset, entry.size, zero=True)
            _integer(amount, _CHUNK, zero=not block_mode)
            length = min(amount, entry.size - offset) if block_mode else amount
            if offset + length > entry.size:
                raise ArchiveSafetyError()
            return length, entry.size
        with self._operation(('opened',), validate) as (token, sizes):
            length, size = sizes
            self._checkpoint(token)
            source = self._sources[index][1]
            self._reserve_read(length)
            block = self._source_call(token, source.read, offset, length)
            if (type(block) is not bytes or len(block) > length
                    or (length and not block) or (not length and block)):
                raise ArchiveSafetyError()
            if length:
                self._charge()
            self._checkpoint(token)
            if self._source_call(token, source.check) is not None:
                raise ArchiveSafetyError()
            self._final(token)
        return block, size

    def read(self, index, offset, length):
        return self._read(index, offset, length)[0]

    def blocks(self, index, block_size=_CHUNK):
        offset = 0
        while True:
            # The helper owns the sole dispatch/token; no source-bearing
            # frame, entry or bound source method survives this call.
            block, size = self._read(index, offset, block_size, block_mode=True)
            if offset == size:
                return
            offset += len(block)
            yield block

    @property
    def manifest(self):
        if self._manifest_value is None:
            return None
        try:
            now = time.monotonic()
            ensure_archive_output_available()
        except BaseException:
            return None
        if (self._active is not None or self._state != 'opened' or self._close_started
                or self._aborted.is_set() or self._deadline is None or now > self._deadline):
            return None
        return self._manifest_value

    def abort(self):
        self._aborted.set()

    def close(self):
        self.abort()
        with self._lock:
            if self._active is not None:
                raise ArchiveSafetyError()
            if self._close_started:
                return True
            self._close_started = True
            self._generation = None
            self._state = 'closed'
            self._manifest_value = self._candidate = self._iterator = None
            self._sources = ()
            self._owners.clear()
            self._external_check = None
            return True

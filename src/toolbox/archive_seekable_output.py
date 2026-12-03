"""L5 sole writer for bounded, disposable seekable archive staging files.

Not wired to an encoder. No sparse seeks, SetSize growth, writable handle
transfer or publication. A shared reservation ledger bounds future groups.
Limits are cooperative, not physical quotas or hard IO deadlines.
First uncertain IO or cleanup failure retains its acquisition and pins.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import threading
import time
import uuid

from archive_safety import ArchiveSafetyError
from .archive_output import ArchiveOutputDirectory, _retain, ensure_archive_output_available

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


def _parent_identity(value):
    if type(value) is not tuple or len(value) != 2:
        raise ArchiveSafetyError()
    _integer(value[0], (1 << 64) - 1, zero=True)
    _integer(value[1], (1 << 128) - 1, zero=True)
    return value


class ArchiveSeekableBudget:
    """Exact-type group ledger; cumulative costs never refund.

    logical_bytes plus pending_growth_bytes bounds reserved live EOFs.
    growth_bytes/write_bytes charge requested growth/writes before IO,
    including overwrites. written_bytes records confirmed progress.
    operations charges public operations and bounded raw command attempts,
    including every short-write/read iteration. Cleanup is quota-exempt.
    """
    def __init__(self, *, max_bytes, max_write_bytes, max_operations,
                 max_members=1, max_growth_bytes=None):
        self.max_bytes = _integer(max_bytes, _GROUP_BYTES)
        self.max_write_bytes = _integer(max_write_bytes, _FLOW_BYTES)
        self.max_operations = _integer(max_operations, _OPERATIONS)
        self.max_members = _integer(max_members, _MEMBERS)
        self.max_growth_bytes = _integer(
            max_write_bytes if max_growth_bytes is None else max_growth_bytes, _FLOW_BYTES)
        self._lock = threading.RLock()
        self._logical = self._pending = self._growth = 0
        self._write = self._written = self._operations = self._members = 0

    def snapshot(self):
        with self._lock:
            return dict(logical_bytes=self._logical, pending_growth_bytes=self._pending,
                        growth_bytes=self._growth, write_bytes=self._write,
                        written_bytes=self._written, operations=self._operations,
                        members=self._members)

    def _member(self):
        if self._members >= self.max_members:
            raise ArchiveSafetyError()
        self._members += 1

    def _charge(self, count):
        if self._operations + count > self.max_operations:
            raise ArchiveSafetyError()
        self._operations += count

    def _reserve(self, size, growth):
        if (self._logical + self._pending + growth > self.max_bytes
                or self._write + size > self.max_write_bytes
                or self._growth + growth > self.max_growth_bytes):
            raise ArchiveSafetyError()
        self._write += size
        self._growth += growth
        self._pending += growth

    def _progress(self, written, growth):
        self._written += written
        self._pending -= growth
        self._logical += growth


class ArchiveSeekableOutput:
    """Single-use writer followed by one sealed read capability.

    Lock order is budget then directory. An operation token is reserved before
    any caller checkpoint; nested operations reject, close may revoke. Each
    checkpoint rechecks pure ownership before inspecting any native handle.
    An expected parent stamp checks this acquisition only; its host must keep
    the source anchor live through cleanup to prevent cross-lifetime reuse.
    """
    def __init__(self, parent, *, max_bytes, max_write_bytes, max_operations,
                 check, budget=None, timeout=1800, expected_parent_identity=None):
        self.limit = _integer(max_bytes, _FILE_BYTES)
        self.write_limit = _integer(max_write_bytes, _FLOW_BYTES)
        self.operation_limit = _integer(max_operations, _OPERATIONS)
        self.timeout = _integer(timeout, 1800)
        if not callable(check) or (budget is not None and type(budget) is not ArchiveSeekableBudget):
            raise ArchiveSafetyError()
        self._expected_parent_identity = (None if expected_parent_identity is None
                                          else _parent_identity(expected_parent_identity))
        self._budget = (ArchiveSeekableBudget(max_bytes=max_bytes,
                        max_write_bytes=max_write_bytes, max_operations=max_operations)
                        if budget is None else budget)
        self._directory = ArchiveOutputDirectory(parent, create=False)
        self._external_check = check
        self._leaf = '.archive-seek-' + uuid.uuid4().hex + '.part'
        self._key = self._leaf.casefold()
        self._writer_entry = self._reader_entry = None
        self._detached = False
        self._identity = self._digest_value = None
        self._position = self._size = self._write_bytes = self._operations = 0
        self._pending_growth = 0
        self._state = 'new'
        self._stopped = False
        self._active = None
        self._deadline = None
        self._close_started = self._close_ok = False
        self.cleanup_ok = True
        self._archive_retained = []

    def _fail(self, resource=None):
        if not self._close_started:
            self._state = 'failed'
            _retain(self._directory, resource)
            _retain(self, resource)

    def _pure(self, token, *, opening=False):
        directory = self._directory
        ensure_archive_output_available()
        if (self._active is not token or self._close_started or self._stopped or not self.cleanup_ok
                or self._state not in (('opening',) if opening else ('writing', 'sealed'))
                or (self._deadline is not None and time.monotonic() > self._deadline)):
            raise ArchiveSafetyError()
        if opening and not directory._opened:
            if directory._closed or not directory.cleanup_ok:
                self._fail(self._reader_entry or self._writer_entry)
                raise ArchiveSafetyError()
            return
        if (not directory._opened or directory._closed or not directory.cleanup_ok
                or not directory._handles or directory._lease is not self):
            self._fail(self._reader_entry or self._writer_entry)
            raise ArchiveSafetyError()
        directory._check_open(lease=self)
        if self._state == 'writing':
            entry = self._writer_entry
            if (entry is None or directory._files.get(self._key) is not entry
                    or entry.get('_dispose_started') or entry['published']):
                self._fail(entry)
                raise ArchiveSafetyError()
        elif self._state == 'sealed':
            if self._reader_entry is None:
                raise ArchiveSafetyError()
            try:
                directory._check_reader_capability(self._reader_entry)
            except BaseException:
                self._fail(self._reader_entry)
                raise

    def _charge(self, count=1):
        if self._operations + count > self.operation_limit:
            raise ArchiveSafetyError()
        self._budget._charge(count)
        self._operations += count

    def _raw(self, token, function, *args, opening=False, **kwargs):
        self._pure(token, opening=opening)
        self._charge()
        try:
            result = function(*args, **kwargs)
        except BaseException:
            self._fail(self._reader_entry or self._writer_entry)
            raise
        self._pure(token, opening=opening)
        return result

    def _acquire(self, token, *, reader=False):
        self._pure(token, opening=True)
        self._charge()
        directory, entry = self._directory, None
        try:
            handle = directory._api.relative(directory._handles[-1], self._leaf,
                                             create=not reader, delete=reader)
            if reader:
                entry = self._reader_entry = directory._register_reader(handle)
                self._detached = False
            else:
                entry = {'handle': handle, 'published': False, 'delete_marked': False}
                self._writer_entry = entry
                directory._files[self._key] = entry
        except BaseException:
            self._fail(entry)
            raise
        self._pure(token, opening=True)
        return handle

    def _checkpoint(self, token, *, opening=False):
        self._external_check()
        self._pure(token, opening=opening)
        directory, api = self._directory, self._directory._api
        if opening and not directory._opened:
            return
        self._raw(token, directory._check_directory, directory._handles[-1], opening=opening)
        parent_identity = self._raw(token, api.identity, directory._handles[-1], opening=opening)
        if self._expected_parent_identity is not None:
            try:
                _parent_identity(parent_identity)
                _parent_identity(directory.identity)
            except ArchiveSafetyError:
                self._fail(self._reader_entry or self._writer_entry)
                raise
        if parent_identity != directory.identity:
            self._fail(self._reader_entry or self._writer_entry)
            raise ArchiveSafetyError()
        entry = self._reader_entry if self._state == 'sealed' else self._writer_entry
        if entry is not None:
            stamp = self._raw(token, api.file_info, entry['handle'], opening=opening)
            if (type(stamp) is not tuple or len(stamp) != 2
                    or type(stamp[1]) is not int or stamp != (self._identity, self._size)):
                self._fail(entry)
                raise ArchiveSafetyError()
        return parent_identity

    @contextmanager
    def _operation(self, *, opening=False):
        with self._budget._lock, self._directory._archive_lock:
            if self._active is not None or self._close_started:
                raise ArchiveSafetyError()
            token = object()
            self._active = token
            try:
                self._pure(token, opening=opening)
                self._charge()
                yield token
            except BaseException:
                self._stopped = True
                raise
            finally:
                if self._active is token:
                    self._active = None

    def open(self):
        with self._budget._lock, self._directory._archive_lock:
            if self._state != 'new' or self._close_started or self._active is not None:
                raise ArchiveSafetyError()
            self._state = 'opening'
            self._deadline = time.monotonic() + self.timeout
            with self._operation(opening=True) as token:
                self._budget._member()
                self._checkpoint(token, opening=True)
                # Reserve the bounded no-callback relative directory walk.
                self._charge(4 * (len(self._directory._components) + 1) + 5)
                if not self._directory.open():
                    raise ArchiveSafetyError()
                self._directory._lease = self
                parent_identity = self._checkpoint(token, opening=True)
                if (self._expected_parent_identity is not None
                        and parent_identity != self._expected_parent_identity):
                    raise ArchiveSafetyError()
                api = self._directory._api
                handle = self._acquire(token)
                stamp = self._raw(token, api.file_info, handle, opening=True)
                if (type(stamp) is not tuple or len(stamp) != 2
                        or type(stamp[1]) is not int or stamp[1] != 0):
                    self._fail(self._writer_entry)
                    raise ArchiveSafetyError()
                self._identity = stamp[0]
                self._state = 'writing'
                self._checkpoint(token)
            return self

    def tell(self):
        with self._operation() as token:
            self._checkpoint(token)
            return self._position

    def seek(self, offset, whence=0):
        if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
            raise ArchiveSafetyError()
        with self._operation() as token:
            self._checkpoint(token)
            if self._state != 'writing':
                raise ArchiveSafetyError()
            target = offset + (0 if whence == 0 else self._position if whence == 1 else self._size)
            if not 0 <= target <= self._size:
                raise ArchiveSafetyError()
            self._position = target
            return target

    def write(self, data):
        if type(data) is not bytes or len(data) > _CHUNK:
            raise ArchiveSafetyError()
        with self._operation() as token:
            self._checkpoint(token)
            if self._state != 'writing':
                raise ArchiveSafetyError()
            size = len(data)
            growth = max(0, self._position + size - self._size)
            if self._position + size > self.limit or self._write_bytes + size > self.write_limit:
                raise ArchiveSafetyError()
            self._budget._reserve(size, growth)
            self._write_bytes += size
            self._pending_growth += growth
            offset = 0
            while offset < size:
                self._checkpoint(token)
                api, handle = self._directory._api, self._writer_entry['handle']
                self._raw(token, api.seek, handle, self._position)
                count = self._raw(token, api.write, handle, data[offset:])
                if type(count) is not int or not 0 < count <= size - offset:
                    self._fail(self._writer_entry)
                    raise ArchiveSafetyError()
                old_size = self._size
                self._position += count
                self._size = max(self._size, self._position)
                gained = self._size - old_size
                self._pending_growth -= gained
                self._budget._progress(count, gained)
                offset += count
            self._checkpoint(token)
            return size

    def set_size(self, size):
        _integer(size, self.limit, zero=True)
        with self._operation() as token:
            self._checkpoint(token)
            if self._state != 'writing' or size > self._size:
                raise ArchiveSafetyError()
            if size != self._size:
                self._raw(token, self._directory._api.truncate, self._writer_entry['handle'], size)
                self._budget._logical -= self._size - size
                self._size, self._position = size, min(self._position, size)
                self._checkpoint(token)

    def flush(self):
        with self._operation() as token:
            self._checkpoint(token)
            if self._state != 'writing':
                raise ArchiveSafetyError()
            self._raw(token, self._directory._api.flush, self._writer_entry['handle'])
            self._checkpoint(token)

    def check(self):
        with self._operation() as token:
            self._checkpoint(token)

    def _read_raw(self, token, handle, offset, length):
        block = self._raw(token, self._directory._api.read, handle, offset, length)
        if type(block) is not bytes or len(block) > length:
            self._fail(self._reader_entry or self._writer_entry)
            raise ArchiveSafetyError()
        return block

    def _digest(self, token, handle):
        digest, offset = hashlib.sha256(), 0
        while offset < self._size:
            self._checkpoint(token)
            block = self._read_raw(token, handle, offset, min(_CHUNK, self._size - offset))
            if not block:
                self._fail(self._reader_entry or self._writer_entry)
                raise ArchiveSafetyError()
            digest.update(block)
            offset += len(block)
        self._checkpoint(token)
        if self._read_raw(token, handle, self._size, 1):
            self._fail(self._reader_entry or self._writer_entry)
            raise ArchiveSafetyError()
        self._checkpoint(token)
        return digest.digest()

    def seal(self):
        with self._operation() as token:
            self._checkpoint(token)
            if self._state == 'sealed':
                return self._digest_value
            api, entry = self._directory._api, self._writer_entry
            self._raw(token, api.flush, entry['handle'])
            first = self._digest(token, entry['handle'])
            self._checkpoint(token)
            self._charge()
            if not self._directory._dispose(self._key, entry, delete=False):
                self._fail(entry)
                raise ArchiveSafetyError()
            self._writer_entry = None
            self._detached = True
            self._state = 'opening'
            # No external checkpoint in the capability-transfer gap. The
            # read acquisition is registered before any caller can cancel.
            handle = self._acquire(token, reader=True)
            self._state = 'sealed'
            self._checkpoint(token)
            second = self._digest(token, handle)
            if first != second:
                self._fail(self._reader_entry)
                raise ArchiveSafetyError()
            self._digest_value = first
            return first

    def read(self, offset, length):
        _integer(offset, self.limit, zero=True)
        _integer(length, _CHUNK, zero=True)
        with self._operation() as token:
            self._checkpoint(token)
            if self._state != 'sealed' or offset + length > self._size:
                raise ArchiveSafetyError()
            block = self._read_raw(token, self._reader_entry['handle'], offset, length) if length else b''
            if length and not block:
                self._fail(self._reader_entry)
                raise ArchiveSafetyError()
            self._checkpoint(token)
            return block

    def blocks(self, block_size=_CHUNK):
        _integer(block_size, _CHUNK)
        offset = 0
        while True:
            with self._operation() as token:
                self._checkpoint(token)
                if self._state != 'sealed':
                    raise ArchiveSafetyError()
                if offset == self._size:
                    return
                block = self._read_raw(token, self._reader_entry['handle'], offset,
                                       min(block_size, self._size - offset))
                if not block:
                    self._fail(self._reader_entry)
                    raise ArchiveSafetyError()
                self._checkpoint(token)
                offset += len(block)
            yield block

    def close(self, keep=False):
        if type(keep) is not bool:
            raise ArchiveSafetyError()
        with self._budget._lock, self._directory._archive_lock:
            if self._close_started:
                return self._close_ok
            if keep and (self._state != 'sealed' or self._digest_value is None):
                raise ArchiveSafetyError()
            self._close_started, self._close_ok = True, False
            self._active = None
            directory = self._directory
            try:
                if not self.cleanup_ok or not directory.cleanup_ok:
                    return False
                if ((self._writer_entry is not None or self._reader_entry is not None or self._detached)
                        and (not directory._opened or directory._closed
                             or not directory._handles or directory._lease is not self)):
                    return False
                if self._detached:
                    # A known closed writer can lose its business budget or
                    # deadline before reader acquisition. Cleanup remains a
                    # relative, identity-verified acquisition under live pins.
                    handle = directory._api.relative(directory._handles[-1],
                                                     self._leaf, delete=True)
                    self._reader_entry = directory._register_reader(handle)
                    self._detached = False
                if self._writer_entry is not None:
                    if not directory._dispose(self._key, self._writer_entry):
                        return False
                    self._writer_entry = None
                if self._reader_entry is not None:
                    entry = self._reader_entry
                    handle = directory._check_reader_capability(entry)
                    if (not directory._opened or directory._closed or not directory._handles
                            or directory._lease is not self):
                        return False
                    directory._check_directory(directory._handles[-1])
                    parent_identity = directory._api.identity(directory._handles[-1])
                    if self._expected_parent_identity is not None:
                        _parent_identity(parent_identity)
                        _parent_identity(directory.identity)
                    if (parent_identity != directory.identity
                            or directory._api.file_info(handle) != (self._identity, self._size)):
                        return False
                    if not keep:
                        directory._api.delete(handle)
                    if not directory._close_reader(handle, entry):
                        return False
                    self._reader_entry = None
                if not directory.close():
                    return False
                if not keep:
                    self._budget._logical -= self._size
                    self._budget._pending -= self._pending_growth
                    self._pending_growth = 0
                    self._size = 0
                self._state, self._close_ok = 'closed', True
                return True
            except BaseException:
                return False
            finally:
                if not self._close_ok:
                    self._state = 'failed'
                    _retain(directory, self._reader_entry or self._writer_entry)
                    _retain(self, self._reader_entry or self._writer_entry)

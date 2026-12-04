"""L5 sole owner for a bounded set of host-written, disposable input files.

No path snapshot, directory enumeration, native transport or publication is
provided. All ordinary files, including empty ones, become exact seekable
sources in one borrowed exact registry. The host keeps this owner alive until
all registry consumers finish. Limits and cancellation remain cooperative.

Lock acquisition on this owner is always nonblocking: registry/source checks
arrive while their own locks are held. L5 internal composition is limited to
the anchor's _check_open and archive_output._retain; no child private state,
native handle, registry deadline or shared ledger is modified here.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import math
import threading
import time
import unicodedata

from archive_safety import ArchiveSafetyError, safe_component
from .archive_output import ArchiveOutputDirectory, _retain, ensure_archive_output_available
from .archive_seekable_output import ArchiveSeekableBudget, ArchiveSeekableOutput
from .archive_input_registry import ArchiveInputRegistry, InputEntry

_CHUNK = 65536
_FILE_BYTES = 16 * 1024**3
_TOTAL_BYTES = 64 * 1024**3
_FLOW_BYTES = 256 * 1024**3
_OPERATIONS = 1000000
_MEMBERS = 1024
_NODES = 10000
_NAME_BYTES = 4 * 1024**2


def _integer(value, maximum, *, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value <= maximum:
        raise ArchiveSafetyError()
    return value


def _finite(value):
    if type(value) not in (int, float):
        raise ArchiveSafetyError()
    try:
        if not math.isfinite(value):
            raise ArchiveSafetyError()
    except (OverflowError, ValueError):
        raise ArchiveSafetyError() from None
    return value


def _now():
    return _finite(time.monotonic())


def _stamp(value):
    if type(value) is not tuple or len(value) != 2:
        raise ArchiveSafetyError()
    _integer(value[0], (1 << 64) - 1, zero=True)
    _integer(value[1], (1 << 128) - 1, zero=True)
    return value


@dataclass(slots=True, eq=False)
class _InputSlot:
    index: int
    name: str
    expected_size: int
    child: object = None
    size: int = 0
    sha256: object = None
    released: bool = False


class ArchiveInputStaging:
    """Single-use collection with C/R/S operation partitions.

    C is this owner's control budget; R is the real registry's budget;
    S=N-C-R belongs to the real shared source ledger. Cleanup is exempt.
    Every external check occupies a callback token before invoking the host.
    Active close requests revoke and reject before consuming first cleanup.
    A first started cleanup result, including uncertainty, is never retried.
    """
    def __init__(self, parent, records, *, max_bytes, max_write_bytes,
                 max_read_bytes, max_operations, control_operations,
                 registry_operations, check, deadline):
        if type(parent) is not str or not callable(check):
            raise ArchiveSafetyError()
        _finite(deadline)
        self._max_bytes = _integer(max_bytes, _TOTAL_BYTES)
        self._write_limit = _integer(max_write_bytes, _FLOW_BYTES)
        self._read_limit = _integer(max_read_bytes, _FLOW_BYTES)
        self._operation_limit = _integer(max_operations, _OPERATIONS)
        self._control_limit = _integer(control_operations, self._operation_limit)
        self._registry_limit = _integer(registry_operations, self._operation_limit)
        self._source_limit = max_operations - control_operations - registry_operations
        _integer(self._source_limit, self._operation_limit)
        now = _now()
        if not 0 < deadline - now <= 1800:
            raise ArchiveSafetyError()
        self._deadline = deadline
        self._control_used = self._write_bytes = 0
        self._external_check = check
        self._lock = threading.RLock()
        self._aborted = threading.Event()
        self._active = self._dispatch = self._current_entry = None
        self._callback_active = False
        self._state = 'new'
        self._stopped = False
        self._close_started = self._close_ok = False
        self._anchor_opened = False
        self._anchor_identity = None
        self._registry = self._registry_manifest = None
        self._registry_timeout = None
        self._registry_released = False
        self.cleanup_ok = True
        self._archive_retained = []
        self._charge()
        self._entries, self._expected_total = self._records(records)
        try:
            self._anchor = ArchiveOutputDirectory(parent, create=False)
        except BaseException:
            raise ArchiveSafetyError() from None
        self._parent = self._anchor.path
        if not self._parent:
            raise ArchiveSafetyError()
        depth = len(self._parent[3:].split(chr(92))) if self._parent[3:] else 0
        self._anchor_cost = 4 * (depth + 1) + 5
        # Preflight only construction and the known minimum open control.
        # Future writes, sealing and borrowed reads charge actual sites
        # and may exhaust C later without any refund.
        minimum = self._control_used + self._anchor_cost + 3 + 6 * len(self._entries)
        if minimum > self._control_limit:
            raise ArchiveSafetyError()
        self._budget = ArchiveSeekableBudget(
            max_bytes=self._max_bytes, max_write_bytes=self._write_limit,
            max_growth_bytes=self._write_limit, max_operations=self._source_limit,
            max_members=len(self._entries))

    def _charge(self, count=1):
        if self._control_used + count > self._control_limit:
            raise ArchiveSafetyError()
        self._control_used += count

    def _records(self, records):
        # Mirrors the real registry's pure name checks. That constructor
        # repeats them at seal; neither check treats names as disk paths.
        if type(records) is not tuple or not 1 <= len(records) <= _MEMBERS:
            raise ArchiveSafetyError()
        entries, nodes, name_bytes, total = [], {}, 0, 0
        try:
            for index, pair in enumerate(records):
                # This record unit also prepays its slot/tuple copy.
                self._charge()
                if type(pair) is not tuple or len(pair) != 2:
                    raise ArchiveSafetyError()
                name, size = pair
                _integer(size, _FILE_BYTES, zero=True)
                if total + size > self._max_bytes or total + size > self._write_limit:
                    raise ArchiveSafetyError()
                if type(name) is not str or not 1 <= len(name) <= 4096:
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
                        cost = len(prefix.encode('utf-8')) + 2
                        if len(nodes) >= _NODES or name_bytes + cost > _NAME_BYTES:
                            raise ArchiveSafetyError()
                        name_bytes += cost
                        nodes[key] = prefix, directory
                entries.append(_InputSlot(index, name, size))
                total += size
        except BaseException:
            raise ArchiveSafetyError() from None
        return tuple(entries), total

    def _unknown(self, resource=None):
        self._stopped = True
        self._state = 'unknown'
        self._registry_manifest = None
        self.abort()
        _retain(self, resource)

    def _classify(self, entry=None):
        uncertain = not self.cleanup_ok or not self._anchor.cleanup_ok
        if entry is not None and (type(entry) is not _InputSlot
                                  or type(entry.child) is not ArchiveSeekableOutput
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
            self._registry_manifest = None
            self.abort()

    def _slot(self, index):
        _integer(index, len(self._entries) - 1, zero=True)
        entry = self._entries[index]
        if type(entry) is not _InputSlot or entry.index != index or entry.released:
            self._unknown(entry)
            raise ArchiveSafetyError()
        return entry

    def _entry_check(self, entry):
        if (type(entry) is not _InputSlot or self._slot(entry.index) is not entry
                or type(entry.child) is not ArchiveSeekableOutput or not entry.child.cleanup_ok):
            self._unknown(entry)
            raise ArchiveSafetyError()

    def _pure(self, token, entry=None):
        now = _now()
        ensure_archive_output_available()
        if (self._active is not token or self._close_started or self._stopped
                or self._aborted.is_set() or not self.cleanup_ok
                or self._state not in ('new', 'opening', 'writing', 'sealing', 'sealed')
                or now > self._deadline):
            raise ArchiveSafetyError()
        if self._anchor_opened:
            try:
                self._anchor._check_open()
                if _stamp(self._anchor.identity) != self._anchor_identity:
                    raise ArchiveSafetyError()
            except BaseException:
                self._unknown(self._anchor)
                raise
        if entry is not None:
            self._entry_check(entry)

    def _host_check(self, token, entry=None):
        self._pure(token, entry)
        self._charge()
        if self._callback_active:
            self.abort()
            raise ArchiveSafetyError()
        self._callback_active = True
        try:
            if self._external_check() is not None:
                raise ArchiveSafetyError()
            self._pure(token, entry)
        finally:
            self._callback_active = False

    def _callback(self, entry=None):
        # No waiting while the caller owns registry/budget/directory locks.
        if not self._lock.acquire(blocking=False):
            self.abort()
            raise ArchiveSafetyError() from None
        temporary, token = False, None
        try:
            if self._callback_active:
                self.abort()
                raise ArchiveSafetyError()
            token = self._active
            if token is None:
                if self._state != 'sealed':
                    raise ArchiveSafetyError()
                token = object()
                self._active = token
                temporary = True
            else:
                dispatch = self._dispatch
                if (dispatch is None
                        or (dispatch[0] == 'child' and (entry is None or dispatch[1] is not entry))
                        or (dispatch[0] == 'registry' and self._state != 'sealing')
                        or dispatch[0] not in ('child', 'registry')):
                    self.abort()
                    raise ArchiveSafetyError()
            self._host_check(token, entry)
        except BaseException:
            self._classify(entry)
            raise ArchiveSafetyError() from None
        finally:
            if temporary and self._active is token:
                self._active = None
            self._lock.release()

    def _registry_check(self):
        return self._callback()

    def _child_check(self, entry):
        return self._callback(entry)

    def _call(self, token, kind, entry, function, *args):
        dispatch = (kind, entry)
        self._dispatch = dispatch
        self._current_entry = entry
        try:
            self._pure(token, entry)
            self._charge()
            result = function(*args)
            self._charge()
            self._pure(token, entry)
            return result
        finally:
            if self._dispatch is dispatch:
                self._dispatch = None

    def _final(self, token):
        self._charge()
        self._pure(token)

    @contextmanager
    def _operation(self, states, validate=None):
        if not self._lock.acquire(blocking=False):
            self.abort()
            raise ArchiveSafetyError() from None
        token = None
        try:
            if self._active is not None or self._callback_active:
                self.abort()
                raise ArchiveSafetyError()
            if (self._state not in states or self._stopped or self._close_started
                    or self._aborted.is_set()):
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
                self._classify(self._current_entry)
                raise ArchiveSafetyError() from None
        finally:
            if token is not None and self._active is token:
                self._active = self._dispatch = self._current_entry = None
            self._lock.release()

    def open(self):
        with self._operation(('new',)) as (token, _):
            self._state = 'opening'
            self._host_check(token)
            self._charge(self._anchor_cost)
            if self._anchor.open() is not True:
                raise ArchiveSafetyError()
            self._anchor_opened = True
            try:
                self._anchor_identity = _stamp(self._anchor.identity)
            except BaseException:
                self._unknown(self._anchor)
                raise
            self._pure(token)
            for entry in self._entries:
                self._charge()
                child = ArchiveSeekableOutput(
                    self._parent, max_bytes=max(1, entry.expected_size),
                    max_write_bytes=self._write_limit, max_operations=self._source_limit,
                    budget=self._budget, timeout=1800,
                    expected_parent_identity=self._anchor_identity,
                    check=lambda entry=entry: self._child_check(entry))
                entry.child = child
                if self._call(token, 'child', entry, child.open) is not child:
                    self._unknown(entry)
                    raise ArchiveSafetyError()
            self._state = 'writing'
            self._final(token)
        return self

    def write(self, index, data):
        def validate():
            entry = self._slot(index)
            if (type(data) is not bytes or len(data) > _CHUNK
                    or entry.size + len(data) > entry.expected_size):
                raise ArchiveSafetyError()
            return entry
        with self._operation(('writing',), validate) as (token, entry):
            self._host_check(token, entry)
            size = len(data)
            if self._write_bytes + size > self._write_limit:
                raise ArchiveSafetyError()
            self._write_bytes += size
            result = self._call(token, 'child', entry, entry.child.write, data)
            if type(result) is not int or result != size:
                self._unknown(entry)
                raise ArchiveSafetyError()
            entry.size += result
            self._final(token)
        return result

    def seal(self):
        with self._operation(('writing',)) as (token, _):
            self._host_check(token)
            for entry in self._entries:
                self._charge()
                if entry.size != entry.expected_size:
                    raise ArchiveSafetyError()
            self._state = 'sealing'
            sources = []
            for entry in self._entries:
                self._charge()
                digest = self._call(token, 'child', entry, entry.child.seal)
                if type(digest) is not bytes or len(digest) != 32:
                    self._unknown(entry)
                    raise ArchiveSafetyError()
                entry.sha256 = digest
                self._charge()  # Prepays the pair and final tuple-element copy.
                sources.append((entry.name, entry.child))
            now = _now()
            timeout = min(1800, int((self._deadline - now) // 2))
            if timeout < 1:
                raise ArchiveSafetyError()
            self._charge()
            registry = ArchiveInputRegistry(
                tuple(sources), max_bytes=self._max_bytes, max_read_bytes=self._read_limit,
                max_operations=self._registry_limit, check=self._registry_check, timeout=timeout)
            self._registry, self._registry_timeout = registry, timeout
            self._charge()
            self._pure(token)
            if self._call(token, 'registry', None, registry.open) is not registry:
                self._unknown(registry)
                raise ArchiveSafetyError()
            # open's internal deadline was set no later than this observation.
            # This public bound proves its terminal gate cannot extend D.
            if _now() + timeout > self._deadline:
                raise ArchiveSafetyError()
            manifest = registry.manifest
            if type(manifest) is not tuple or len(manifest) != len(self._entries):
                raise ArchiveSafetyError()
            for entry, item in zip(self._entries, manifest):
                self._charge()
                if (type(item) is not InputEntry
                        or (item.index, item.name, item.size, item.sha256)
                        != (entry.index, entry.name, entry.expected_size, entry.sha256)):
                    self._unknown(entry)
                    raise ArchiveSafetyError()
            self._registry_manifest = manifest
            self._state = 'sealed'
            self._final(token)

    @property
    def registry(self):
        if not self._lock.acquire(blocking=False):
            self.abort()
            raise ArchiveSafetyError() from None
        token = None
        try:
            if self._active is not None or self._callback_active:
                self.abort()
                raise ArchiveSafetyError()
            if (self._state != 'sealed' or self._stopped or self._close_started
                    or self._aborted.is_set() or self._registry_manifest is None):
                return None
            token = object()
            self._active = token
            try:
                self._pure(token)
                self._charge()
                registry = self._registry
                if (type(registry) is not ArchiveInputRegistry
                        or registry.manifest is not self._registry_manifest):
                    self._final(token)
                    return None
                self._final(token)
                return registry
            except BaseException:
                self._classify()
                return None
        finally:
            if token is not None and self._active is token:
                self._active = None
            self._lock.release()

    def abort(self):
        self._aborted.set()
        registry = self._registry
        if type(registry) is ArchiveInputRegistry:
            registry.abort()

    def close(self):
        self.abort()
        if not self._lock.acquire(blocking=False):
            raise ArchiveSafetyError() from None
        try:
            if self._active is not None or self._callback_active:
                raise ArchiveSafetyError()
            if self._close_started:
                return self._close_ok
            self._close_started, self._close_ok = True, False
            self._registry_manifest = None
            current = None
            try:
                ensure_archive_output_available()
                if not self.cleanup_ok or not self._anchor.cleanup_ok:
                    return False
                registry = self._registry
                if registry is not None:
                    current = registry
                    if type(registry) is not ArchiveInputRegistry or registry.close() is not True:
                        return False
                    self._registry_released = True
                for entry in reversed(self._entries):
                    if entry.child is None or entry.released:
                        continue
                    current = entry
                    ensure_archive_output_available()
                    if (type(entry.child) is not ArchiveSeekableOutput or not entry.child.cleanup_ok
                            or entry.child.close() is not True):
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
        finally:
            self._lock.release()

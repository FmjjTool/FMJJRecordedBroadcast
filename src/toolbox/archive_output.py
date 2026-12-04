"""L5 owner for disposable archive outputs on Windows local fixed disks.

Staging, cache comparisons, no-clobber publication and deletion use relative
handles. Only registered files are deleted; directories are never traversed
for cleanup. First cleanup failures remain sticky. Returned permanent paths
are not pinned after the operation unless publish_pinned transfers the output
directory and verified reader to a consumer owner. Disposable videos retain
read pins until their owner closes. Cooperative limits do not interrupt IO.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import threading
import uuid

from archive_safety import ArchiveSafetyError
from .recording_cover_storage import (WindowsDirectoryGuard, _UnicodeString,
    _ObjectAttributes, _IoStatusBlock, _INVALID_HANDLE, _valid_component)
from .recording_sidecar_output import ReadOnlyRecordingDirectory, _SidecarApi

_RETAINED = []
_BLOCKED = threading.Event()


def ensure_archive_output_available():
    if _BLOCKED.is_set():
        raise ArchiveSafetyError()


def _retain(owner, resource=None):
    owner.cleanup_ok = False
    _BLOCKED.set()
    if resource is not None and not any(item is resource for item in owner._archive_retained):
        owner._archive_retained.append(resource)
    if not any(item is owner for item in _RETAINED):
        _RETAINED.append(owner)


def _handle_digest(api, handle, stamp, check):
    digest, offset = hashlib.sha256(), 0
    while offset < stamp[1]:
        check()
        if api.file_info(handle) != stamp:
            raise ArchiveSafetyError()
        block = api.read(handle, offset, min(65536, stamp[1] - offset))
        if not block:
            raise ArchiveSafetyError()
        digest.update(block)
        offset += len(block)
    check()
    if api.file_info(handle) != stamp or api.read(handle, offset, 1):
        raise ArchiveSafetyError()
    return digest.digest()


class _ArchiveApi(_SidecarApi):
    def relative(self, parent, leaf, *, create=False, directory=False, delete=False):
        if not _valid_component(leaf):
            raise ArchiveSafetyError()
        encoded = leaf.encode('utf-16-le')
        buffer = ctypes.create_unicode_buffer(leaf)
        name = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.cast(buffer, ctypes.c_void_p))
        attrs = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ctypes.pointer(name), 0x1040, None, None)
        status_block, handle = _IoStatusBlock(), ctypes.c_void_p()
        access = 0x100080 | (0x20 if directory else 1)
        if create and not directory:
            access |= 2
        if delete or (create and not directory):
            access |= 0x10000
        status = self._nt_create(ctypes.byref(handle), access, ctypes.byref(attrs),
            ctypes.byref(status_block), None, 0x10 if directory else 0x80,
            0 if create and not directory else 1, 2 if create else 1,
            0x200020 | (1 if directory else 0x40), None, 0)
        if status < 0:
            raise ctypes.WinError(self._dos_error(status))
        if handle.value in (None, _INVALID_HANDLE):
            raise ArchiveSafetyError()
        return handle.value


class _ArchiveLifecycle:
    def _init_archive_lifecycle(self):
        self._archive_lock = threading.RLock()
        self._close_started = self._close_ok = False
        self._archive_retained = []
        self._readers, self._reader_entries = [], {}
        self._lease = None

    def _check_open(self, *, lease=None):
        ensure_archive_output_available()
        if (not self._opened or self._closed or not self.cleanup_ok
                or not self._handles or self._lease is not lease):
            raise ArchiveSafetyError()

    def _dispose(self, key, entry, *, delete=True):
        with self._archive_lock:
            if entry.get('_dispose_started'):
                return entry['_dispose_ok']
            if not self.cleanup_ok or self._files.get(key) is not entry:
                _retain(self, entry)
                return False
            # Cache failure before native IO. An unknown disposition or close
            # is never retried, even by a suspended stage's finally block.
            entry['_dispose_started'], entry['_dispose_ok'] = True, False
            try:
                if delete and not entry['published'] and not entry['delete_marked']:
                    self._api.delete(entry['handle'])
                    entry['delete_marked'] = True
                self._api.close(entry['handle'])
                if self._files.get(key) is not entry:
                    raise ArchiveSafetyError()
                del self._files[key]
                entry['_dispose_ok'] = True
                return True
            except BaseException:
                _retain(self, entry)
                return False

    def _register_reader(self, handle):
        entry = {'handle': handle, 'close_started': False, 'close_ok': False}
        if handle in self._reader_entries or handle in self._readers:
            _retain(self, entry)
            raise ArchiveSafetyError()
        self._readers.append(handle)
        self._reader_entries[handle] = entry
        return entry

    def _check_reader_capability(self, entry):
        handle = entry['handle']
        if (self._reader_entries.get(handle) is not entry
                or handle not in self._readers or entry['close_started']):
            _retain(self, entry)
            raise ArchiveSafetyError()
        return handle

    def _check_reader(self, entry, stamp, check, *, lease=None):
        check()
        self._check_open(lease=lease)
        handle = self._check_reader_capability(entry)
        self._check_directory(self._handles[-1])
        if self._api.file_info(handle) != stamp:
            _retain(self, entry)
            raise ArchiveSafetyError()

    def _close_reader(self, handle, entry=None):
        with self._archive_lock:
            entry = self._reader_entries.get(handle) if entry is None else entry
            if entry is not None and entry['close_started']:
                return entry['close_ok']
            if (not self.cleanup_ok or entry is None
                    or self._reader_entries.get(handle) is not entry
                    or handle not in self._readers):
                _retain(self, entry)
                return False
            entry['close_started'] = True
            try:
                self._api.close(handle)
                del self._reader_entries[handle]
                self._readers.remove(handle)
                entry['close_ok'] = True
                return True
            except BaseException:
                _retain(self, entry)
                return False

    def _close_pins(self):
        while self._handles:
            try:
                self._api.close(self._handles[-1])
                self._handles.pop()
            except BaseException:
                _retain(self)
                return False
        return True


class _ArchiveReadOnlyDirectory(_ArchiveLifecycle, ReadOnlyRecordingDirectory):
    """Archive-only pin; unknown child close freezes every ancestor."""
    def __init__(self, path, *, create=False):
        super().__init__(path, create=create)
        self._init_archive_lifecycle()

    def open(self):
        with self._archive_lock:
            ensure_archive_output_available()
            return super().open()

    def close(self):
        with self._archive_lock:
            if self._close_started:
                return self._close_ok
            self._close_started = True
            self._closed, self._opened = True, False
            try:
                if not self.cleanup_ok:
                    return False
                for key, entry in list(self._files.items()):
                    if not self._dispose(key, entry):
                        return False
                for handle in list(getattr(self._api, 'files', ())):
                    self._api.close(handle)
                self._close_ok = self._close_pins()
                return self._close_ok
            except BaseException:
                return False
            finally:
                if not self._close_ok:
                    _retain(self)


class _Stage:
    def __init__(self, directory, leaf, max_bytes, check):
        if type(max_bytes) is not int or not 0 < max_bytes <= 16 * 1024**3 or not callable(check):
            raise ArchiveSafetyError()
        self.directory, self.leaf = directory, leaf
        self.path = Path(directory.path) / leaf
        self.limit, self.check = max_bytes, check
        self.position = 0
        self.written_digest = hashlib.sha256()
        self.key = directory._leaf(str(self.path))[1]
        check()
        self._check_owner()
        handle = directory._api.relative(directory._handles[-1], leaf, create=True)
        self.entry = {'handle': handle, 'published': False, 'delete_marked': False}
        directory._files[self.key] = self.entry
        self.identity, size = directory._api.file_info(handle)
        if size:
            raise ArchiveSafetyError()

    def tell(self):
        return self.position

    def seek(self, *args):
        raise OSError('forward-only archive output')

    def _check_owner(self):
        self.directory._check_open()

    def _check(self, reader_entry=None, reader_stamp=None):
        self.check()
        self._check_owner()
        directory = self.directory
        if (directory._files.get(self.key) is not self.entry
                or self.entry['published']):
            _retain(directory, self.entry)
            raise ArchiveSafetyError()
        if reader_entry is not None:
            directory._check_reader_capability(reader_entry)
        directory._check_directory(directory._handles[-1])
        if directory._api.file_info(self.entry['handle']) != (self.identity, self.position):
            _retain(directory, self.entry)
            raise ArchiveSafetyError()
        if (reader_entry is not None and
                directory._api.file_info(reader_entry['handle']) != reader_stamp):
            _retain(directory, reader_entry)
            raise ArchiveSafetyError()

    def write(self, data):
        with self.directory._archive_lock:
            self._check()
            view = memoryview(data).cast('B')
            size = len(view)
            if self.position + size > self.limit:
                raise ArchiveSafetyError()
            while view:
                self._check()
                self.directory._api.seek(self.entry['handle'], self.position)
                block = bytes(view[:65536])
                written = self.directory._api.write(self.entry['handle'], block)
                if not 0 < written <= len(block):
                    raise ArchiveSafetyError()
                self.written_digest.update(block[:written])
                self.position += written
                view = view[written:]
            return size

    def flush(self):
        with self.directory._archive_lock:
            self._check()
            self.directory._api.flush(self.entry['handle'])
            self._check()

    def _digest(self, handle, stamp, reader_entry=None, reader_stamp=None):
        checkpoint = (self._check if reader_entry is None else
                      lambda: self._check(reader_entry, reader_stamp))
        return _handle_digest(self.directory._api, handle, stamp, checkpoint)

    def publish(self, name, *, reuse=False):
        directory, api = self.directory, self.directory._api
        with directory._archive_lock:
            if not _valid_component(name) or name.casefold() == self.leaf.casefold():
                raise ArchiveSafetyError()
            self.flush()
            if not self.position:
                raise ArchiveSafetyError()
            if reuse:
                existing = None
                try:
                    existing = api.relative(directory._handles[-1], name)
                except OSError as error:
                    if getattr(error, 'winerror', None) not in {2, 3}:
                        raise
                if existing is not None:
                    reader_entry = directory._register_reader(existing)
                    try:
                        stamp = api.file_info(existing)
                        if (stamp[1] != self.position or
                                self._digest(existing, stamp, reader_entry, stamp) !=
                                self._digest(self.entry['handle'], (self.identity, self.position), reader_entry, stamp)):
                            raise ArchiveSafetyError()
                    finally:
                        if not directory._close_reader(existing, reader_entry):
                            raise ArchiveSafetyError()
                    return Path(directory.path) / name
            self._check()
            api.rename(self.entry['handle'], directory._handles[-1], name)
            self.entry['published'] = True
            # Retain a publication on any close failure; never delete it.
            if not directory._dispose(self.key, self.entry):
                raise ArchiveSafetyError()
            return Path(directory.path) / name


    def publish_pinned(self, name, *, reuse=False):
        """Transfer this directory and a sealed publication to one consumer."""
        directory, api = self.directory, self.directory._api
        with directory._archive_lock:
            if (directory._lease is not None or not _valid_component(name) or
                    name.casefold() == self.leaf.casefold()):
                raise ArchiveSafetyError()
            self.flush()
            if not self.position:
                raise ArchiveSafetyError()
            reader = None
            if reuse:
                try:
                    reader = api.relative(directory._handles[-1], name)
                except OSError as error:
                    if getattr(error, 'winerror', None) not in {2, 3}:
                        raise
            if reader is not None:
                reader_entry = directory._register_reader(reader)
                stamp = api.file_info(reader)
                if (stamp[1] != self.position or
                        self._digest(reader, stamp, reader_entry, stamp) != self.written_digest.digest()):
                    raise ArchiveSafetyError()
            else:
                self._check()
                api.rename(self.entry['handle'], directory._handles[-1], name)
                self.entry['published'] = True
                if not directory._dispose(self.key, self.entry):
                    raise ArchiveSafetyError()
                # The exclusive writer must close before a consumer reader.
                reader = api.relative(directory._handles[-1], name)
                reader_entry = directory._register_reader(reader)
                stamp = (self.identity, self.position)
                checkpoint = lambda: directory._check_reader(reader_entry, stamp, self.check)
                if (api.file_info(reader) != stamp or
                        _handle_digest(api, reader, stamp, checkpoint) != self.written_digest.digest()):
                    raise ArchiveSafetyError()
            directory._check_reader(reader_entry, stamp, self.check)
            owner = ArchivePublishedFile(directory, Path(directory.path) / name, reader_entry, stamp)
            directory._lease = owner
            return owner


class ArchivePublishedFile:
    """Permanent derived output; retains all pins until its consumer closes."""
    def __init__(self, directory, path, reader_entry, stamp):
        self.directory, self.path = directory, path
        self._reader_entry, self._stamp = reader_entry, stamp
        self._reader = reader_entry['handle']
        self._closed = False
        self._close_started = self._close_ok = False

    def check(self):
        directory = self.directory
        with directory._archive_lock:
            if self._closed:
                raise ArchiveSafetyError()
            directory._check_reader(self._reader_entry, self._stamp, lambda: None, lease=self)

    @property
    def size(self):
        with self.directory._archive_lock:
            self.check()
            value = self._stamp[1]
            if type(value) is not int or value <= 0:
                raise ArchiveSafetyError()
            return value

    def _read_check(self, check):
        if self._closed or not callable(check) or check() is not None:
            raise ArchiveSafetyError()
        # Trusted lifecycle callbacks may revoke the owner reentrantly.
        # Check the acquisition identity and the lease again after callback.
        if self._closed:
            raise ArchiveSafetyError()
        self.directory._check_reader(self._reader_entry, self._stamp,
                                     lambda: None, lease=self)

    def read_at(self, offset, count, check):
        """Read one bounded range from the same sealed consumer reader."""
        directory = self.directory
        with directory._archive_lock:
            if (type(offset) is not int or offset < 0 or type(count) is not int
                    or not 0 < count <= 65536 or offset + count > self._stamp[1]):
                raise ArchiveSafetyError()
            self._read_check(check)
            handle = directory._check_reader_capability(self._reader_entry)
            block = directory._api.read(handle, offset, count)
            self._read_check(check)
            if type(block) is not bytes or len(block) != count:
                raise ArchiveSafetyError()
            return block

    def close(self):
        with self.directory._archive_lock:
            if self._close_started:
                return self._close_ok
            self._close_started, self._closed = True, True
            self._close_ok = self.directory.close() is True
            if not self._close_ok and not any(item is self for item in _RETAINED):
                _RETAINED.append(self)
            return self._close_ok


class ArchiveOutputDirectory(_ArchiveLifecycle, WindowsDirectoryGuard):
    def __init__(self, path, *, create=False):
        super().__init__(os.fspath(path))
        self.create = create
        self._init_archive_lifecycle()
        self._creator = None

    def open(self):
        with self._archive_lock:
            ensure_archive_output_available()
            if self._opened or self._closed:
                return False
            expected = None
            # Creation is only a hint; every existing directory and race
            # outcome must still pass the relative no-reparse walk below.
            if self.create and not os.path.isdir(self.path):
                creator = self._creator = _ArchiveReadOnlyDirectory(self.path, create=True)
                if not creator.open():
                    if not creator.cleanup_ok:
                        _retain(self, creator)
                    raise ArchiveSafetyError()
                expected = creator.identity
                if not creator.close():
                    _retain(self, creator)
                    raise ArchiveSafetyError()
                self._creator = None
            if not super().open():
                return False
            try:
                self._api = _ArchiveApi()
                if self._api._drive_type(self.path[:2] + chr(92)) != 3 or (expected is not None and self.identity != expected):
                    raise ArchiveSafetyError()
                return True
            except BaseException:
                self.close()
                raise

    @contextmanager
    def stage(self, max_bytes, *, check):
        with self._archive_lock:
            self._check_open()
            staged = _Stage(self, '.archive-' + uuid.uuid4().hex + '.part', max_bytes, check)
        try:
            yield staged
        finally:
            with self._archive_lock:
                if not self._dispose(staged.key, staged.entry):
                    raise ArchiveSafetyError()

    def close(self):
        with self._archive_lock:
            if self._close_started:
                return self._close_ok
            self._close_started = True
            self._closed, self._opened = True, False
            try:
                if not self.cleanup_ok:
                    return False
                for handle in list(self._readers):
                    if not self._close_reader(handle):
                        return False
                for key, entry in list(self._files.items()):
                    if not self._dispose(key, entry):
                        return False
                self._close_ok = self._close_pins()
                return self._close_ok
            except BaseException:
                return False
            finally:
                if not self._close_ok:
                    _retain(self)


@contextmanager
def archive_output_directory(path, *, create=False):
    directory = ArchiveOutputDirectory(path, create=create)
    try:
        if not directory.open():
            raise ArchiveSafetyError()
        yield directory
    finally:
        if not directory.close():
            raise ArchiveSafetyError()


class ArchiveTemporaryDirectory(_ArchiveLifecycle, WindowsDirectoryGuard):
    """One disposable file, pinned for reading; close never recursively deletes."""
    def __init__(self, parent):
        self.parent = _ArchiveReadOnlyDirectory(os.fspath(parent))
        self.leaf = 'replay_' + uuid.uuid4().hex
        super().__init__(str(Path(parent) / self.leaf))
        self._init_archive_lifecycle()
        self._reader = self._owned = None
        self._reader_entry = self._writer_active = None
        self._directory_created = False
        self._cleanup_handles = []
        self._cleanup_entries = {}

    def _check_open(self, *, lease=None):
        parent = self.parent
        if (not parent._opened or parent._closed or not parent.cleanup_ok
                or not parent._handles):
            _retain(self, parent)
            raise ArchiveSafetyError()
        super()._check_open(lease=lease)

    def _register_cleanup_handle(self, handle):
        self._cleanup_handles.append(handle)
        self._cleanup_entries[handle] = {'close_started': False, 'close_ok': False}

    def _close_cleanup_handle(self, handle):
        entry = self._cleanup_entries[handle]
        if entry['close_started']:
            return entry['close_ok']
        entry['close_started'] = True
        try:
            self._api.close(handle)
            self._cleanup_handles.remove(handle)
            del self._cleanup_entries[handle]
            entry['close_ok'] = True
            return True
        except BaseException:
            _retain(self, entry)
            return False

    def open(self):
        with self._archive_lock:
            ensure_archive_output_available()
            if self._opened or self._closed:
                return False
            try:
                if not self.parent.open():
                    raise ArchiveSafetyError()
                self._api = _ArchiveApi()
                handle = self._api.relative(self.parent._handles[-1], self.leaf, create=True, directory=True)
                self._handles.append(handle)
                self._directory_created = True
                self._check_directory(handle)
                self.identity = self._api.identity(handle)
                self._opened = True
                return True
            except BaseException:
                self.close()
                raise

    @contextmanager
    def writer(self, name, max_bytes, *, check):
        with self._archive_lock:
            self._check_open()
            if self._owned is not None or self._writer_active is not None:
                raise ArchiveSafetyError()
            reservation = self._writer_active = object()
        try:
            with self._archive_lock:
                staged = _Stage(self, name, max_bytes, check)
                self._owned = (name, staged.identity, 0)
            yield staged
            with self._archive_lock:
                staged.flush()
                self._owned = (name, staged.identity, staged.position)
                if not self._dispose(staged.key, staged.entry, delete=False):
                    raise ArchiveSafetyError()
                self._reader = self._api.relative(self._handles[-1], name)
                self._reader_entry = self._register_reader(self._reader)
                stamp = (staged.identity, staged.position)
                checkpoint = lambda: self._check_reader(self._reader_entry, stamp, check)
                if (self._api.file_info(self._reader) != stamp or
                        _handle_digest(self._api, self._reader, stamp, checkpoint) != staged.written_digest.digest()):
                    raise ArchiveSafetyError()
                checkpoint()
        finally:
            with self._archive_lock:
                if self._writer_active is reservation:
                    self._writer_active = None

    def close(self):
        with self._archive_lock:
            if self._close_started:
                return self._close_ok
            self._close_started = True
            self._closed, self._opened = True, False
            try:
                if (not self.cleanup_ok or not self.parent.cleanup_ok
                        or (self._directory_created and (self.identity is None
                            or not self.parent._opened or self.parent._closed
                            or not self.parent._handles))):
                    return False
                for key, entry in list(self._files.items()):
                    if not self._dispose(key, entry):
                        return False
                    self._owned = None
                if self._reader is not None:
                    if not self._close_reader(self._reader, self._reader_entry):
                        return False
                    self._reader = self._reader_entry = None
                if self._owned is not None:
                    if not self._handles or self._files:
                        return False
                    name, identity, size = self._owned
                    handle = self._api.relative(self._handles[-1], name, delete=True)
                    self._register_cleanup_handle(handle)
                    if self._api.file_info(handle) != (identity, size):
                        raise ArchiveSafetyError()
                    self._api.delete(handle)
                    self._owned = None
                    if not self._close_cleanup_handle(handle):
                        return False
                if not self._close_pins():
                    return False
                if self.identity is not None:
                    if not self.parent._handles:
                        return False
                    handle = self._api.relative(self.parent._handles[-1], self.leaf, directory=True, delete=True)
                    self._register_cleanup_handle(handle)
                    self._check_directory(handle)
                    if self._api.identity(handle) != self.identity:
                        raise ArchiveSafetyError()
                    self._api.delete(handle)
                    self.identity, self._directory_created = None, False
                    if not self._close_cleanup_handle(handle):
                        return False
                if self._cleanup_handles or self._files or self._readers:
                    return False
                if not self.parent.close():
                    return False
                self._close_ok = True
                return True
            except BaseException:
                return False
            finally:
                if not self._close_ok:
                    _retain(self)

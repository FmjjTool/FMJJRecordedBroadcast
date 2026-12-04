"""L5: bounded, identity pinned NTFS tree deletion with explicit receipts.

This owner neither locates application configuration nor records classification.
Callers must durably record all ``media_md5`` values and successfully close that
ledger before calling ``delete_all``. Only this object's verified member handles
can be disposed; the trusted root and selected target directory are retained.
"""
from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import os
from pathlib import PureWindowsPath
import re
import struct
import time

from .media_file_guard import _Native, valid_name

MAX_ENTRIES = 1000
MAX_DEPTH = 20
MAX_FILE_BYTES = 8 * 1024**3
MAX_READ_BYTES = 32 * 1024**3
MAX_SECONDS = 120
MAX_MANIFEST_BYTES = 2 * 1024**2
MAX_HANDLES = 4096
_UNKNOWN_HANDLES = []  # Never guess whether a failed CloseHandle consumed ownership.
_PROTECTED = {
    '.git', '.svn', '.hg', 'config', 'logs', 'appdata', 'localappdata',
    'cookies', 'cookie', 'credentials', 'credential', 'tokens', 'token',
    'system volume information', '$recycle.bin', 'desktop.ini', 'thumbs.db',
    'classified_cache.db', 'cache.db', 'image_sorter_cache.db',
    'configs', 'settings', 'auth', 'profile', 'profiles', 'login', 'session',
    'sessions', 'account', 'accounts', '.codex', '.ssh', 'config.json',
    'cookies.json', 'cookie.json', 'cookie.txt', 'cookies.txt',
    'storage_state.json', 'tcdoc_state.json', 'accounts.json', 'credentials.json',
}


class TreeDeleteError(ValueError):
    def __init__(self, code='tree_rejected'):
        super().__init__('目录状态变化或安全校验未通过，清空已拒绝')
        self.code = code


class TreeCancelled(TreeDeleteError):
    def __init__(self):
        super().__init__('cancelled')


def _leaf(name):
    if (not valid_name(name) or any(ord(ch) == 127 for ch in name)
            or name.casefold() in _PROTECTED
            or name.casefold().startswith(('.fmjj-', '$', '.recording-'))
            or re.search(r'(?i)(?:cookie|credential|token|secret)(?:[._-]|$)', name)):
        raise TreeDeleteError('protected_name')
    return name


def _relative(value):
    if type(value) is not str or not 0 < len(value) <= 4096:
        raise TreeDeleteError('invalid_target')
    if '\\' in value or PureWindowsPath(value).drive:
        raise TreeDeleteError('invalid_target')
    parts = value.split('/')
    if len(parts) > MAX_DEPTH:
        raise TreeDeleteError('depth_budget')
    for part in parts:
        _leaf(part)
    return value


def _formats(values):
    if not isinstance(values, (set, frozenset, list, tuple)) or not 0 < len(values) <= 100:
        raise TreeDeleteError('invalid_formats')
    result = []
    for value in values:
        if type(value) is not str or not re.fullmatch(r'\.[a-z0-9]{1,12}', value):
            raise TreeDeleteError('invalid_formats')
        result.append(value)
    return sorted(set(result))


def _meta(info):
    ticks = (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)
    return {'identity': [int(info.volume), int(info.index_high), int(info.index_low)],
            'size': (int(info.size_high) << 32) | int(info.size_low),
            'mtime_ns': (ticks - 116444736000000000) * 100}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


class _Budget:
    def __init__(self, cancel=None, progress=None):
        self.start, self.read_bytes, self.entries = time.monotonic(), 0, 0
        self.cancel, self.progress = cancel, progress

    def check(self):
        try:
            stopped = self.cancel is not None and bool(self.cancel())
        except BaseException:
            stopped = True
        if stopped:
            raise TreeCancelled()
        if time.monotonic() - self.start > MAX_SECONDS:
            raise TreeDeleteError('time_budget')

    def reading(self, size):
        self.check()
        self.read_bytes += size
        if self.read_bytes > MAX_READ_BYTES:
            raise TreeDeleteError('read_budget')

    def entry(self):
        self.check()
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise TreeDeleteError('entry_budget')

    def notify(self, phase):
        self.check()
        if self.progress is not None:
            self.progress({'phase': phase, 'entries': self.entries, 'read_bytes': self.read_bytes})
        self.check()


class _API(_Native):
    def __init__(self):
        super().__init__()
        w = self.w
        self.n.NtQueryDirectoryFile.argtypes = [w.HANDLE, w.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(self.IO), ctypes.c_void_p, w.ULONG, ctypes.c_int, w.BOOLEAN,
            ctypes.c_void_p, w.BOOLEAN]
        self.n.NtQueryDirectoryFile.restype = w.LONG
        self.n.NtQueryInformationFile.argtypes = [w.HANDLE, ctypes.POINTER(self.IO),
            ctypes.c_void_p, w.ULONG, ctypes.c_int]
        self.n.NtQueryInformationFile.restype = w.LONG
        self.k.ReadFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self.k.ReadFile.restype = w.BOOL
        self.k.SetFilePointerEx.argtypes = [w.HANDLE, ctypes.c_int64, ctypes.c_void_p, w.DWORD]
        self.k.SetFilePointerEx.restype = w.BOOL

    def open(self, name, parent=None, *, directory=True, delete=False, lock=False):
        if parent is not None and not valid_name(name):
            raise TreeDeleteError('invalid_name')
        encoded = name.encode('utf-16-le')
        buffer = ctypes.create_unicode_buffer(name)
        value = self.Unicode(len(encoded), len(encoded) + 2, ctypes.cast(buffer, self.w.LPWSTR))
        attributes = self.Attributes(ctypes.sizeof(self.Attributes), parent, ctypes.pointer(value),
            0x1040, None, None)
        output, io = self.w.HANDLE(), self.IO()
        access = 0x100081 | (0x10000 if delete or lock else 0)
        share = 0 if lock else 1
        # Open the final object itself, not its reparse destination. Directories
        # intentionally omit FILE_DIRECTORY_FILE: its documented compatible
        # options exclude FILE_OPEN_REPARSE_POINT. Type is verified by handle.
        options = 0x20 | 0x200000 | (0 if directory else 0x40) | (0x1000 if lock else 0)
        status = int(self.n.NtCreateFile(ctypes.byref(output), access, ctypes.byref(attributes),
            ctypes.byref(io), None, 0, share, 2 if lock else 1, options, None, 0)) & 0xffffffff
        handle = output.value
        if status or handle in (None, 0, ctypes.c_void_p(-1).value):
            if handle not in (None, 0, ctypes.c_void_p(-1).value):
                if not self.close(handle):
                    _UNKNOWN_HANDLES.append(handle)
                    raise TreeDeleteError('open_close_unknown')
            raise TreeDeleteError('native_open_rejected')
        return handle

    def close(self, handle):
        return bool(self.k.CloseHandle(handle))

    def names(self, handle, budget):
        buffer = ctypes.create_string_buffer(65536)
        restart, names = True, []
        while True:
            budget.check()
            io = self.IO()
            status = int(self.n.NtQueryDirectoryFile(handle, None, None, None, ctypes.byref(io),
                buffer, len(buffer), 1, True, None, restart)) & 0xffffffff
            restart = False
            if status == 0x80000006:
                break
            if status or not 64 <= io.information <= len(buffer):
                raise TreeDeleteError('directory_enumeration')
            raw = bytes(buffer[:io.information])
            next_offset, name_size = struct.unpack_from('<I', raw)[0], struct.unpack_from('<I', raw, 60)[0]
            if next_offset or name_size % 2 or not 0 < name_size <= 510 or 64 + name_size > len(raw):
                raise TreeDeleteError('directory_enumeration')
            name = raw[64:64 + name_size].decode('utf-16-le', errors='strict')
            if name in ('.', '..'):
                continue
            _leaf(name)
            attributes = struct.unpack_from('<I', raw, 56)[0]
            if attributes & (0x400 | 0x40):
                raise TreeDeleteError('unsupported_node')
            names.append({'name': name, 'kind': 'directory' if attributes & 0x10 else 'file'})
            if len(names) > MAX_ENTRIES:
                raise TreeDeleteError('entry_budget')
        names.sort(key=lambda row: (row['name'].casefold(), row['name']))
        if len({row['name'].casefold() for row in names}) != len(names):
            raise TreeDeleteError('ambiguous_namespace')
        return names

    def streams(self, handle, directory):
        buffer, io = ctypes.create_string_buffer(65536), self.IO()
        status = int(self.n.NtQueryInformationFile(handle, ctypes.byref(io), buffer, len(buffer), 22)) & 0xffffffff
        if status or io.information > len(buffer):
            raise TreeDeleteError('stream_enumeration')
        raw, at, names = bytes(buffer[:io.information]), 0, []
        while at < len(raw):
            if at + 24 > len(raw):
                raise TreeDeleteError('stream_enumeration')
            nxt, size = struct.unpack_from('<II', raw, at)
            if size % 2 or at + 24 + size > len(raw):
                raise TreeDeleteError('stream_enumeration')
            names.append(raw[at + 24:at + 24 + size].decode('utf-16-le', errors='strict'))
            if len(names) > 1 or (nxt and (nxt < 24 + size or at + nxt >= len(raw))):
                raise TreeDeleteError('alternate_stream')
            if not nxt:
                break
            at += nxt
        if (directory and names not in ([], ['::$DATA'])) or (not directory and names != ['::$DATA']):
            raise TreeDeleteError('alternate_stream')

    def digest(self, handle, size, media, budget):
        if size > MAX_FILE_BYTES:
            raise TreeDeleteError('file_budget')
        if not self.k.SetFilePointerEx(handle, 0, None, 0):
            raise TreeDeleteError('native_read')
        sha, md5, total = hashlib.sha256(), hashlib.md5() if media else None, 0
        buffer, count = ctypes.create_string_buffer(1024 * 1024), self.w.DWORD()
        while True:
            budget.check()
            if not self.k.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None):
                raise TreeDeleteError('native_read')
            if count.value > len(buffer):
                raise TreeDeleteError('native_read')
            budget.reading(count.value)
            if not count.value:
                break
            total += count.value
            if total > size:
                raise TreeDeleteError('file_changed')
            content = buffer.raw[:count.value]
            sha.update(content)
            if md5 is not None:
                md5.update(content)
        if total != size:
            raise TreeDeleteError('file_changed')
        return sha.hexdigest(), md5.hexdigest() if md5 is not None else ''

    def dispose(self, handle):
        disposition = ctypes.c_ubyte(1)
        return bool(self.k.SetFileInformationByHandle(handle, 4, ctypes.byref(disposition), 1))


class Tree:
    def __init__(self, root, target, expected, *, formats, cancel=None, progress=None,
                 forbidden_roots=(), _delete=True):
        self.target, self.formats = _relative(target), _formats(formats)
        text = os.fspath(root)
        self.root = PureWindowsPath(text)
        if (type(text) is not str or len(text) > 16000 or not re.match(r'^[A-Za-z]:[\\/]', text)
                or not self.root.parts[1:] or len(self.root.parts) > 64
                or any(not valid_name(v) or v.casefold() in _PROTECTED
                       or v.casefold().startswith('.fmjj-') for v in self.root.parts[1:])):
            raise TreeDeleteError('invalid_root')
        self.expected, self.cancel, self.progress = copy.deepcopy(expected), cancel, progress
        if type(forbidden_roots) not in (tuple, list) or len(forbidden_roots) > 100:
            raise TreeDeleteError('invalid_forbidden_roots')
        self.forbidden_roots = tuple(forbidden_roots)
        self.api, self._handles, self._pins = _API(), [], {}
        self._forbidden_devices = []
        self._delete, self._used, self._entered = _delete, False, False
        self.close_status, self.finish, self.snapshot = 'open', None, None
        self._budget = _Budget(cancel, progress)

    @property
    def media_md5(self):
        return list(self._baseline['media_md5']) if self.snapshot else []

    def _open(self, name, parent=None, **options):
        self._budget.check()
        if len(self._handles) >= MAX_HANDLES:
            raise TreeDeleteError('handle_budget')
        handle = self.api.open(name, parent, **options)
        self._handles.append(handle)
        return handle

    def _verified(self, handle, directory, expected_path=None):
        try:
            info, native = self.api.info(handle)
        except (ValueError, OSError):
            raise TreeDeleteError('node_verification') from None
        if bool(info.attributes & 0x10) != directory:
            raise TreeDeleteError('node_type')
        if expected_path is not None and native != os.path.normcase(os.path.normpath(expected_path)):
            raise TreeDeleteError('native_location')
        self.api.streams(handle, directory)
        return _meta(info), native

    def _start(self):
        api, budget = self.api, self._budget
        budget.check()
        self._device = api.device(self.root.drive)
        current = self._open(self._device + '\\')
        filesystem = ctypes.create_unicode_buffer(32)
        if (not api.k.GetVolumeInformationByHandleW(current, None, 0, None, None, None, filesystem, 32)
                or filesystem.value != 'NTFS'):
            raise TreeDeleteError('not_local_ntfs')
        expected_native, ancestors = self._device, []
        volume_meta, _ = self._verified(current, True, expected_native)
        ancestors.append({'path': expected_native, 'identity': volume_meta['identity']})
        for part in self.root.parts[1:]:
            budget.check()
            expected_native += '\\' + part
            current = self._open(part, current)
            meta, _ = self._verified(current, True, expected_native)
            ancestors.append({'path': expected_native, 'identity': meta['identity']})
        self._root_handle = current
        root_meta, _ = self._verified(current, True)
        for part in self.target.split('/'):
            budget.check()
            expected_native += '\\' + part
            current = self._open(part, current)
            meta, _ = self._verified(current, True, expected_native)
            ancestors.append({'path': expected_native, 'identity': meta['identity']})
        self._target_handle = current
        target_meta, _ = self._verified(current, True)
        if self._delete:
            key = tuple(target_meta['identity'])
            lock_name = '.fmjj-recording-lock-' + hashlib.sha256(repr(key).encode('ascii')).hexdigest() + '.lock'
            self._lock_handle = self._open(lock_name, self._root_handle, directory=False, lock=True)
            self._verified(self._lock_handle, False)
        result = {'version': 1, 'target': self.target, 'formats': self.formats,
            'root_identity': root_meta['identity'], 'target_identity': target_meta['identity'],
            'ancestors': ancestors, 'entries': [], 'directories': [], 'media_md5': [],
            'forbidden_roots': []}
        self._walk('', current, expected_native, 0, result)
        result['forbidden_roots'] = self._pin_forbidden(result)
        budget.notify('pinned')
        self._check_names(result, budget)
        if api.device(self.root.drive) != self._device:
            raise TreeDeleteError('device_changed')
        result['media_md5'] = sorted({row['md5'] for row in result['entries'] if row['md5']})
        result['key'] = hashlib.sha256(_json(result)).hexdigest()
        if len(_json(result)) > MAX_MANIFEST_BYTES:
            raise TreeDeleteError('manifest_budget')
        if self.expected is not None and self.expected != result:
            raise TreeDeleteError('snapshot_changed')
        self.snapshot = copy.deepcopy(result)
        self._baseline = result

    def _pin_forbidden(self, snapshot):
        selected = {tuple(value['identity']) for value in snapshot['ancestors'] + snapshot['directories']}
        target_identity = tuple(snapshot['target_identity'])
        bindings = []
        for raw in self.forbidden_roots:
            value = os.fspath(raw)
            path = PureWindowsPath(value)
            if (type(value) is not str or len(value) > 16000
                    or not re.match(r'^[A-Za-z]:[\\/]', value) or len(path.parts) > 64
                    or any(not valid_name(part) for part in path.parts[1:])):
                raise TreeDeleteError('invalid_forbidden_root')
            device = self.api.device(path.drive)
            self._forbidden_devices.append((path.drive, device))
            native = device
            handle = self._open(device + '\\')
            filesystem = ctypes.create_unicode_buffer(32)
            if (not self.api.k.GetVolumeInformationByHandleW(handle, None, 0, None, None, None, filesystem, 32)
                    or filesystem.value != 'NTFS'):
                raise TreeDeleteError('forbidden_not_local_ntfs')
            meta, _ = self._verified(handle, True, native)
            chain = [meta['identity']]
            for part in path.parts[1:]:
                native += '\\' + part
                handle = self._open(part, handle)
                meta, _ = self._verified(handle, True, native)
                chain.append(meta['identity'])
            if (tuple(meta['identity']) in selected
                    or target_identity in {tuple(identity) for identity in chain}):
                raise TreeDeleteError('forbidden_overlap')
            if self.api.device(path.drive) != device:
                raise TreeDeleteError('device_changed')
            bindings.append({'identity': meta['identity'], 'ancestors': chain,
                'path_key': hashlib.sha256(native.encode('utf-16-le')).hexdigest()})
        return bindings

    def _walk(self, path, parent, native_parent, depth, result):
        budget = self._budget
        if depth > MAX_DEPTH:
            raise TreeDeleteError('depth_budget')
        meta, _ = self._verified(parent, True, native_parent)
        names = self.api.names(parent, budget)
        result['directories'].append({'path': path, 'identity': meta['identity'], 'names': names})
        self._pins[path] = {'handle': parent, 'directory': True, 'meta': meta,
            'native': native_parent, 'names': names}
        for row in names:
            budget.entry()
            name, directory = row['name'], row['kind'] == 'directory'
            child = path + '/' + name if path else name
            if len(child) > 4096 or depth + 1 > MAX_DEPTH:
                raise TreeDeleteError('depth_budget')
            handle = self._open(name, parent, directory=directory, delete=self._delete)
            native = native_parent + '\\' + name
            metadata, _ = self._verified(handle, directory, native)
            sha, md5 = ('', '') if directory else self.api.digest(handle, metadata['size'],
                PureWindowsPath(name).suffix.lower() in self.formats, budget)
            after, _ = self._verified(handle, directory, native)
            if metadata != after:
                raise TreeDeleteError('file_changed')
            entry_id = hashlib.sha256(_json([child, row['kind'], metadata['identity']])).hexdigest()[:24]
            entry = {'entry_id': entry_id, 'path': child, 'kind': row['kind'], **metadata, 'sha256': sha, 'md5': md5}
            result['entries'].append(entry)
            if len(_json(result)) > MAX_MANIFEST_BYTES:
                raise TreeDeleteError('manifest_budget')
            self._pins[child] = {'handle': handle, 'directory': directory, 'meta': metadata,
                'native': native, 'parent': parent, 'name': name}
            if directory:
                self._walk(child, handle, native, depth + 1, result)
                self._pins[child].update(parent=parent, name=name)
        budget.check()

    def _check_names(self, snapshot, budget):
        for drive, device in self._forbidden_devices:
            if self.api.device(drive) != device:
                raise TreeDeleteError('device_changed')
        for directory in snapshot['directories']:
            pin = self._pins[directory['path']]
            meta, _ = self._verified(pin['handle'], True, pin['native'])
            if meta['identity'] != directory['identity'] or self.api.names(pin['handle'], budget) != directory['names']:
                raise TreeDeleteError('namespace_changed')

    def _predelete(self):
        budget = _Budget(self.cancel, self.progress)
        self._check_names(self._baseline, budget)
        for row in self._baseline['entries']:
            budget.entry()
            pin = self._pins[row['path']]
            meta, _ = self._verified(pin['handle'], pin['directory'], pin['native'])
            if meta != {k: row[k] for k in ('identity', 'size', 'mtime_ns')}:
                raise TreeDeleteError('file_changed')
            if not pin['directory']:
                sha, md5 = self.api.digest(pin['handle'], meta['size'], bool(row['md5']), budget)
                if (sha, md5) != (row['sha256'], row['md5']):
                    raise TreeDeleteError('file_changed')
        self._check_names(self._baseline, budget)
        if self.api.device(self.root.drive) != self._device:
            raise TreeDeleteError('device_changed')
        budget.notify('predelete_verified')
        return budget

    def __enter__(self):
        if self._entered or self.close_status != 'open':
            raise TreeDeleteError('session_used')
        self._entered = True
        try:
            self._start()
            return self
        except BaseException as exc:
            self.close()
            if self.close_status != 'verified':
                error = TreeDeleteError('close_unknown')
                error.close_status = self.close_status
                raise error from None
            raise

    def _close_one(self, handle):
        if handle not in self._handles:
            raise TreeDeleteError('handle_ownership')
        # Remove before the native call: a failing close must never be retried.
        self._handles.remove(handle)
        try:
            closed = self.api.close(handle)
        except BaseException:
            closed = False
        if not closed:
            _UNKNOWN_HANDLES.append(handle)
            self.close_status = 'uncertain'
            return False
        return True

    def delete_all(self, *, before_delete=None):
        if not self._entered or not self._delete or self._used or self.close_status != 'open':
            raise TreeDeleteError('session_used')
        self._used = True
        rows = [{'entry_id': v['entry_id'], 'path': v['path'], 'kind': v['kind'],
            'status': 'not_attempted', 'deletion_verified': False, 'effect_possible': False}
            for v in self._baseline['entries']]
        result = {'status': 'rejected', 'possible_effect': False, 'entries': rows,
            'target_verified': False, 'close_status': self.close_status, 'error': ''}
        self.finish = result
        by_path = {row['path']: row for row in rows}
        try:
            budget = self._predelete()
            if before_delete is not None and before_delete() is not True:
                raise TreeDeleteError('ledger_not_confirmed')
            self._check_names(self._baseline, budget)
            budget.check()
            # Files first. Directory handles remain pinned until every owned
            # descendant has been positively closed and its name disappeared.
            ordered = sorted(self._baseline['entries'],
                key=lambda v: (v['kind'] == 'directory', -v['path'].count('/'), v['path']))
            for item in ordered:
                budget.check()
                pin, row = self._pins[item['path']], by_path[item['path']]
                if pin['directory'] and self.api.names(pin['handle'], budget):
                    raise TreeDeleteError('new_children')
                meta, _ = self._verified(pin['handle'], pin['directory'], pin['native'])
                if meta['identity'] != item['identity']:
                    raise TreeDeleteError('identity_changed')
                # Both the receipt and operation mark possible effect BEFORE
                # entering a native call, including exception/fault paths.
                row.update(status='uncertain', effect_possible=True)
                result['possible_effect'] = True
                if not self.api.dispose(pin['handle']):
                    raise TreeDeleteError('disposition_unknown')
                if not self._close_one(pin['handle']):
                    raise TreeDeleteError('close_unknown')
                pin['handle'] = None
                remaining = self.api.names(pin['parent'], budget)
                if any(v['name'].casefold() == pin['name'].casefold() for v in remaining):
                    raise TreeDeleteError('name_still_present')
                row.update(status='deleted', deletion_verified=True)
                budget.notify('entry_deleted')
            identity, _ = self._verified(self._target_handle, True)
            if identity['identity'] != self._baseline['target_identity'] or self.api.names(self._target_handle, budget):
                raise TreeDeleteError('target_not_empty')
            if self.api.device(self.root.drive) != self._device:
                raise TreeDeleteError('device_changed')
            for drive, device in self._forbidden_devices:
                if self.api.device(drive) != device:
                    raise TreeDeleteError('device_changed')
            result.update(status='completed', target_verified=True)
        except BaseException as exc:
            result['error'] = exc.code if isinstance(exc, TreeDeleteError) else 'native_unknown'
            if any(v['effect_possible'] and not v['deletion_verified'] for v in rows):
                result['status'] = 'uncertain'
            elif any(v['deletion_verified'] for v in rows):
                result['status'] = 'partial'
            else:
                result['status'] = 'cancelled' if isinstance(exc, TreeCancelled) else 'rejected'
        result['close_status'] = self.close_status
        return result

    def close(self):
        if self.close_status == 'verified':
            return True
        unknown = self.close_status == 'uncertain'
        for handle in list(reversed(self._handles)):
            try:
                if not self._close_one(handle):
                    unknown = True
            except BaseException:
                unknown = True
                self.close_status = 'uncertain'
        self.close_status = 'uncertain' if unknown else 'verified'
        if self.finish is not None:
            self.finish['close_status'] = self.close_status
            if unknown:
                self.finish.update(status='uncertain', error='close_unknown')
        return not unknown

    def __exit__(self, kind, value, traceback):
        self.close()
        return False


def pinned_tree(root, target, expected, *, formats, cancel=None, progress=None, forbidden_roots=()):
    if type(expected) is not dict:
        raise TreeDeleteError('invalid_snapshot')
    return Tree(root, target, expected, formats=formats, cancel=cancel, progress=progress,
                forbidden_roots=forbidden_roots)


def observe(root, target, *, formats, cancel=None, progress=None, forbidden_roots=()):
    owner = Tree(root, target, None, formats=formats, cancel=cancel, progress=progress,
                 forbidden_roots=forbidden_roots, _delete=False)
    with owner:
        snapshot = copy.deepcopy(owner.snapshot)
    if owner.close_status != 'verified':
        raise TreeDeleteError('close_unknown')
    return snapshot

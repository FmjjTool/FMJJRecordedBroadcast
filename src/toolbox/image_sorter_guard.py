"""Native, bounded media observations and no-clobber classification effects.

This module never locates application configuration or follows user links.
All accepted roots are pinned local NTFS directories. Handles, not resolved
path strings, own reads and mutations; output publication never replaces data.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import time

from .media_file_guard import Directory, valid_name, validate_relative_paths
from .native_media_directory import locked_directory
from .recording_file_store import recording_directory as _recording_directory, RecordingPartialError, _metadata

MAX_ENTRIES = 5000
MAX_DEPTH = 20
MAX_FILE_BYTES = 8 * 1024**3
MAX_TOTAL_BYTES = 32 * 1024**3
MAX_SECONDS = 120
PROTECTED = {'config', 'configs', 'settings', 'auth', 'credentials', 'profile',
             'profiles', 'login', 'session', 'sessions', 'cookie', 'cookies',
             'token', 'tokens', 'account', 'accounts', '.git', '.codex', '.ssh', 'logs'}
STATE_FILES = {'config.json', 'cookies.json', 'cookie.json', 'cookie.txt', 'cookies.txt',
               'storage_state.json', 'tcdoc_state.json', 'accounts.json', 'credentials.json'}
_ARCHIVE = re.compile(r'^\.fmjj-image-sorter-archived-[a-f0-9]{24}$')


class Cancelled(ValueError):
    pass


class Budget:
    def __init__(self, cancel=None, progress=None):
        self.cancel, self.progress = cancel, progress
        self.deadline = time.monotonic() + MAX_SECONDS
        self.total_bytes = 0
        self.entries = 0

    def check(self):
        try:
            stopped = self.cancel is not None and bool(self.cancel())
        except Exception:
            stopped = True
        if stopped:
            raise Cancelled('媒体处理已取消，请核对实际回执')
        if time.monotonic() >= self.deadline:
            raise ValueError('媒体处理超过时间预算，请缩小范围')

    def visit(self):
        self.check()
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise ValueError('目录条目超过完整扫描预算，请缩小范围')

    def consume(self, size):
        self.check()
        self.total_bytes += size
        if not 0 <= size <= MAX_FILE_BYTES or self.total_bytes > MAX_TOTAL_BYTES:
            raise ValueError('媒体内容超过校验预算，请缩小范围')

    def report(self, done, total, message):
        self.check()
        if self.progress is not None:
            self.progress(done, total, message)


def root(value):
    if (type(value) is not str or value != value.strip() or not 3 < len(value) <= 16000
            or re.match(r'^[A-Za-z]:[\\/]', value) is None):
        raise ValueError('请选择已有的本地 NTFS 媒体目录')
    parsed = PureWindowsPath(value)
    if (not parsed.parts[1:] or len(parsed.parts) > MAX_DEPTH
            or any(not valid_name(part) or part.casefold() in PROTECTED
                   or part.casefold() in STATE_FILES for part in parsed.parts[1:])):
        raise ValueError('此目录不允许用于媒体筛选')
    return os.path.normpath(value)


def relative(value, *, internal=False):
    value = validate_relative_paths([value], MAX_ENTRIES)[0]
    if (len(value.split('/')) > MAX_DEPTH
            or any(p.casefold() in PROTECTED or p.casefold() in STATE_FILES
                   or p.startswith('.fmjj-') and not internal for p in value.split('/'))):
        raise ValueError('处理范围包含受保护目录或状态文件')
    return value


def leaf(value):
    if type(value) is not str or '/' in value or '\\' in value:
        raise ValueError('名称不能包含路径')
    return relative(value)


def meta(snapshot):
    return {key: snapshot[key] for key in ('identity', 'size', 'mtime_ns')}


def same(left, right):
    return meta(left) == meta(right)


@contextmanager
def recording_directory(base, folder='', *, write=False, rename_folder=False):
    """Retain effective ancestor pins around one recording-file session.

    Folder rename deliberately leaves its leaf unpinned while retaining every
    parent. All pathname consumers otherwise keep their full session directory
    fixed until the underlying file owner has finished closing.
    """
    if type(folder) is not str or rename_folder and not folder:
        raise ValueError('媒体目录路径格式无效')
    relative_folder = validate_relative_paths([folder])[0] if folder else ''
    path = Path(base).joinpath(*relative_folder.split('/')) if relative_folder else Path(base)
    with ExitStack() as pins:
        try:
            pins.enter_context(locked_directory(path.parent if rename_folder else path))
        except OSError:
            raise ValueError('无法安全打开媒体目录') from None
        with _recording_directory(base, folder, write=write, rename_folder=rename_folder) as owner:
            yield owner


@contextmanager
def opened_file(base, rel, *, write=False, expected_root=None, expected=None):
    base, rel = root(base), relative(rel)
    parent, _, name = rel.rpartition('/')
    with recording_directory(base, parent, write=write) as owner:
        if expected_root is not None and owner.root_identity != expected_root:
            raise ValueError('媒体根目录身份已变化，请重新扫描')
        snapshot = owner.snapshot(name)
        if expected is not None and not same(expected, snapshot):
            raise ValueError('媒体文件已变化，请重新扫描')
        yield owner, name, snapshot


def digest(owner, name, snapshot, budget, algorithm='sha256'):
    budget.consume(snapshot['size'])
    if algorithm == 'sha256':
        return owner.hash(name, max_bytes=MAX_FILE_BYTES, expected=meta(snapshot), check=budget.check)
    if algorithm != 'md5':
        raise ValueError('未知内容校验方式')
    pin = owner._open(name)
    owner._verify(pin, meta(snapshot))
    value = hashlib.md5(usedforsecurity=False)
    count = 0
    with owner._stream(pin) as stream:
        while True:
            budget.check()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            count += len(chunk)
            if count > snapshot['size']:
                raise ValueError('媒体文件在读取时变化')
            value.update(chunk)
    if count != snapshot['size'] or not same(snapshot, owner.snapshot(name)):
        raise ValueError('媒体文件在读取时变化')
    return value.hexdigest()


def observe(base, *, formats, budget=None, recursive=True):
    """Complete bounded namespace observation; links and unknown files reject.

    All directory entries count against the budget, including unsupported media
    and hidden files. Accepted media keep an identity snapshot for later checks.
    No metadata decoders or cache constructors are called during a scan.
    """
    base, budget = root(base), budget or Budget()
    entries, rows, pending, root_id = {}, [], [''], None
    with recording_directory(base) as anchor:
        root_id = anchor.root_identity
        while pending:
            budget.check()
            folder = pending.pop()
            with recording_directory(base, folder) as owner:
                if owner.root_identity != root_id:
                    raise ValueError('媒体根目录在扫描时变化')
                names = owner.names(MAX_ENTRIES)
                entries[folder] = {'identity': owner.directory_snapshot()['identity'], 'names': names}
                children = []
                for name in names:
                    budget.visit()
                    raw_rel = folder + '/' + name if folder else name
                    parts = raw_rel.split('/')
                    archived = _ARCHIVE.fullmatch(name) is not None
                    internal = (any(_ARCHIVE.fullmatch(part) is not None for part in parts)
                                and all(not part.startswith('.fmjj-') or _ARCHIVE.fullmatch(part) is not None
                                        for part in parts))
                    rel = relative(raw_rel, internal=internal)
                    try:
                        info = os.stat(owner.path / name, follow_symlinks=False)
                    except OSError:
                        raise ValueError('媒体目录在扫描时变化') from None
                    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                        raise ValueError('媒体目录包含链接或重解析点')
                    if stat.S_ISDIR(info.st_mode):
                        with recording_directory(base, rel) as child:
                            identity = child.directory_snapshot()['identity']
                        entries[rel] = {'identity': identity, 'names': None}
                        # Restorable archives are not active media sources.
                        # A folder operation still binds their complete tree.
                        if archived and formats is not None:
                            continue
                        if recursive and (formats is None or not name.startswith('.')):
                            children.append(rel)
                    elif stat.S_ISREG(info.st_mode):
                        if archived:
                            raise ValueError('内部恢复目录名称被其它文件占用')
                        snap = owner.snapshot(name)
                        if formats is None or Path(name).suffix.lower() in formats:
                            pin = owner._open(name)
                            native_info, _ = owner.native.info(pin.handle)
                            created = (int(native_info.created.dwHighDateTime) << 32) | int(native_info.created.dwLowDateTime)
                            rows.append({'rel': rel, 'snapshot': snap,
                                         'created_ns': (created - 116444736000000000) * 100})
                    else:
                        raise ValueError('媒体目录包含不支持的文件类型')
                if names != owner.names(MAX_ENTRIES):
                    raise ValueError('媒体目录在扫描时变化')
                pending.extend(reversed(children))
        if anchor.root_identity != root_id:
            raise ValueError('媒体根目录在扫描时变化')
    return {'root': base, 'identity': root_id, 'entries': entries, 'rows': rows}


def namespace(owner, expected, *, root_identity=None):
    if ((root_identity is not None and owner.root_identity != root_identity)
            or owner.directory_snapshot()['identity'] != expected['identity']
            or owner.names(MAX_ENTRIES) != expected['names']):
        raise ValueError('目录身份或内容已变化，请重新预览')


def copy_file(source, name, snapshot, target, target_name, budget):
    proof = {}
    try:
        return _copy_file(source, name, snapshot, target, target_name, budget, proof)
    except RecordingPartialError:
        raise
    except Exception:
        temporary = proof.get('temporary')
        if temporary is not None and temporary.published:
            raise RecordingPartialError({'name': target_name, 'published': True,
                                         'verified': False}) from None
        raise


def _copy_file(source, name, snapshot, target, target_name, budget, proof):
    leaf(target_name)
    pin = source._open(name)
    source._verify(pin, meta(snapshot))
    digest_value, count = hashlib.sha256(), 0
    budget.consume(snapshot['size'])
    with target.external_output('.tmp') as temporary:
        proof['temporary'] = temporary
        with source._stream(pin) as stream, open(temporary.path, 'wb') as output:
            while True:
                budget.check()
                data = stream.read(1024 * 1024)
                if not data:
                    break
                count += len(data)
                if count > snapshot['size']:
                    raise ValueError('源媒体在复制时变化')
                output.write(data)
                digest_value.update(data)
            output.flush()
            os.fsync(output.fileno())
        if count != snapshot['size'] or (snapshot.get('sha256') and digest_value.hexdigest() != snapshot['sha256']):
            raise ValueError('源媒体内容与已确认计划不一致')
        with target.seal_external(temporary, max(1, snapshot['size'])):
            verify = hashlib.sha256()
            with Directory(target.native, target.path, target.handle).file(temporary.name) as stream:
                while True:
                    budget.check()
                    data = stream.read(1024 * 1024)
                    if not data:
                        break
                    verify.update(data)
            if verify.digest() != digest_value.digest():
                raise ValueError('媒体输出内容校验失败')
            target.publish_external(temporary, target_name, None)
    result = target.snapshot(target_name)
    return {**result, 'sha256': digest_value.hexdigest()}


def move_file(source, name, snapshot, target, target_name, budget):
    leaf(target_name)
    budget.check()
    pin = source._open(name)
    source._verify(pin, meta(snapshot))
    if source.root_identity[0] != target.root_identity[0]:
        raise ValueError('受保护移动目前仅支持同一 NTFS 卷；可先选择复制')
    if snapshot.get('sha256'):
        digest(source, name, snapshot, budget)
        if pin.sha256 != snapshot['sha256']:
            raise ValueError('源媒体内容与已确认计划不一致')
    try:
        after = source._move(pin, target_name, parent=target.handle)
        _, actual = source.native.info(pin.handle)
        _, native_parent = target.native.info(target.handle)
        if actual != os.path.normcase(os.path.normpath(native_parent + '\\' + target_name)):
            raise ValueError('媒体输出位置未核实')
        return {**after, 'sha256': snapshot.get('sha256', '')}
    except Exception:
        if pin.name == target_name:
            raise RecordingPartialError({'source': name, 'target': target_name,
                                         'moved': True, 'verified': False}) from None
        raise


def create_folder(owner, name):
    name = leaf(name)
    try:
        with owner.native.opened(name, owner.handle, directory=True, temp=True) as (_, info, _):
            return _metadata(info)
    except FileExistsError:
        raise
    except Exception:
        # FILE_CREATE may already have succeeded before native postvalidation
        # failed. Never represent this as proof that nothing was created.
        raise RecordingPartialError({'name': name, 'folder_created': 'unknown',
                                     'verified': False}) from None


def rename_folder(base, old, new, expected, budget, *, internal=False):
    old = relative(old)
    if internal and type(new) is str and new.startswith('.fmjj-image-sorter-archived-') and valid_name(new):
        pass
    else:
        new = leaf(new)
    changed = False
    try:
        with recording_directory(root(base), old, write=True, rename_folder=True) as owner:
            if owner.directory_snapshot()['identity'] != expected['identity']:
                raise ValueError('分类目录身份已变化')
            budget.check()
            owner.rename_folder(new)
            changed = True
            return owner.directory_snapshot()
    except RecordingPartialError:
        raise
    except Exception:
        if changed:
            raise RecordingPartialError({'name': old, 'target': new,
                                         'folder_renamed': True,'verified': False}) from None
        raise

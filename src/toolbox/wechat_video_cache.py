"""L4 read-only, bounded desktop kvcomm media adapter.

Capability: extract a media URL and uint64 decoding seed from the original
tool's statically verified comma-adjacent text format. No cache decryption,
timeline, authentication, persistence, network, system settings or subprocess.
Only an explicitly started monitor reads candidate kvcomm files. Its keys,
signed URLs and path/change metadata belong to this session and are discarded
on stop. Real-platform compatibility still requires separate verification.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import time
from urllib.parse import unquote, urlsplit

from toolbox.wechat_video_protocol import MAX_ITEMS, VideoError, media_url

MAX_FILE_BYTES = 1024 * 1024
MAX_SCAN_BYTES = 4 * MAX_FILE_BYTES
MAX_DEPTH = 10
MAX_DIRECTORIES = 512
MAX_ENTRIES = 8192
MAX_SCAN_FILES = 64
MAX_KEYS = 512
MAX_TRACKED_FILES = 1024
MAX_SEEN_MEDIA = 512
_OVERLAP = 32768
_POLL_SECONDS = 1.0
_RECENT_SECONDS = 3600
_URL = re.compile(r'https?://[a-zA-Z0-9:/?.&=+%_-]+')
_SEED = re.compile(r'[0-9]{1,20}\Z')
_REPARSE = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


def _seed(value):
    return (isinstance(value, str) and _SEED.fullmatch(value) is not None
            and int(value) < 2**64)


def _media(value):
    try:
        value = media_url(value)
        parts = urlsplit(value)
        if not (parts.path == '/251/20302' or parts.path.startswith('/251/20302/')):
            return None
        parameters = {}
        fields = parts.query.split('&')
        if len(fields) > 100:
            return None
        for field in fields:
            name, separator, raw = field.partition('=')
            if separator and name in ('encfilekey', 'token'):
                if name in parameters:
                    return None
                # The original uses unquote, not form-style unquote_plus.
                parameters[name] = unquote(raw, errors='strict')
        key = parameters.get('encfilekey', '')
        if (not key or len(key) > 8192
                or any(ord(c) < 33 or ord(c) > 126 for c in key)):
            return None
        return value, key, bool(parameters.get('token'))
    except (VideoError, ValueError, UnicodeError):
        return None


def _remember(mapping, key, value, maximum):
    mapping.pop(key, None)
    mapping[key] = value
    while len(mapping) > maximum:
        mapping.pop(next(iter(mapping)))


def _cache_candidates(text, keys):
    if not isinstance(text, str):
        return []
    while len(keys) > MAX_KEYS:
        keys.pop(next(iter(keys)))
    candidates = []
    # The file reader supplies no more than this bound; public callers have
    # the same memory/work ceiling and cannot turn this into a large parser.
    for physical_line in text[-MAX_FILE_BYTES:].splitlines():
        line = physical_line.replace('\0', '')
        fields = line.split(',')
        exact = {field: fields[index + 1] if index + 1 < len(fields) else None
                 for index, field in enumerate(fields)}
        for match in _URL.finditer(line):
            value = match.group(0)
            parsed = _media(value)
            if parsed is None:
                continue
            value, encfilekey, signed = parsed
            if value in exact:
                seed = exact[value]
                if not _seed(seed):
                    continue
                _remember(keys, encfilekey, seed, MAX_KEYS)
            if signed:
                candidates.append((value, encfilekey))
            if len(candidates) >= MAX_ITEMS * 4:
                break
        if len(candidates) >= MAX_ITEMS * 4:
            break
    return candidates


def _dtos(candidates, keys):
    found, seen = [], set()
    for value, encfilekey in candidates:
        seed = keys.get(encfilekey)
        if not _seed(seed):
            continue
        identifier = hashlib.sha256(value.encode('ascii')).hexdigest()[:20]
        if identifier in seen:
            continue
        seen.add(identifier)
        found.append({'id': identifier, 'title': '视频号视频（缓存捕获）',
                      'author': '', 'url': value, 'decode_key': seed,
                      'size': 0, 'duration': 0, 'source': 'cache'})
        if len(found) >= MAX_ITEMS:
            break
    return found


def parse_cache_text(text, key_map=None) -> list[dict]:
    """Parse bounded text without IO; update only the optional in-memory map.

    A new seed association requires an entire comma-separated URL field and
    its immediately following ASCII decimal field on the same physical line.
    Other occurrences may reuse a validated seed by the exact decoded
    encfilekey. Unlike the original, malformed/empty/overflowing seeds cannot
    create a downloadable DTO. At most 200 DTOs and 512 seed entries survive.
    """
    keys = {} if key_map is None else key_map
    return _dtos(_cache_candidates(text, keys), keys)


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & _REPARSE)


def _safe_path(path, root):
    """Reject links/reparse components; never resolve through an unchecked one."""
    path, root = Path(path), Path(root)
    try:
        path.relative_to(root)
        for component in (path, *path.parents):
            if _linked(component.lstat()):
                return False
        return path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False


def _open_readonly(path, root):
    """Open a verified regular file and validate the final Windows handle path."""
    if not _safe_path(path, root):
        raise OSError('unsafe cache candidate')
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                             | getattr(os, 'O_NONBLOCK', 0))
    else:
        import ctypes
        from ctypes import wintypes
        import msvcrt
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = (wintypes.HANDLE,), wintypes.BOOL
        final = kernel.GetFinalPathNameByHandleW
        final.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
        final.restype = wintypes.DWORD
        handle = create(str(path), 0x80000000, 7, None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise OSError('cache open failed')
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            length = final(handle, buffer, len(buffer), 0)
            if not 0 < length < len(buffer):
                raise OSError('cache path verification failed')
            actual = buffer.value
            if actual.startswith('\\\\?\\UNC\\'):
                raise OSError('remote cache not supported')
            if actual.startswith('\\\\?\\'):
                actual = actual[4:]
            if not Path(actual).is_relative_to(root) or not _safe_path(Path(actual), root):
                raise OSError('cache path escaped')
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            handle = None
        finally:
            if handle is not None:
                close(handle)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or _linked(info) or not _safe_path(path, root):
            raise OSError('cache candidate changed')
        return os.fdopen(descriptor, 'rb', buffering=0)
    except BaseException:
        os.close(descriptor)
        raise


class VideoCacheMonitor:
    """Session-only adapter; construction has no filesystem or OS side effects."""
    def __init__(self, on_capture, on_diagnostic, roots=None, clock=None):
        self._on_capture, self._on_diagnostic = on_capture, on_diagnostic
        self._roots = None if roots is None else tuple(roots)
        self._clock = clock or time.time
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._keys, self._files, self._seen = OrderedDict(), OrderedDict(), OrderedDict()
        self._pending = OrderedDict()
        self._walk = None

    def _stage(self, stage):
        if self._on_diagnostic is not None:
            try:
                self._on_diagnostic(stage)
            except Exception:
                pass

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name='wechat-video-cache', daemon=True)
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is threading.current_thread():
            return False
        if thread is not None:
            thread.join(2.0)
            if thread.is_alive():
                return False
        self._close_walk()
        self._keys.clear()
        self._files.clear()
        self._seen.clear()
        self._pending.clear()
        return True

    def _run(self):
        try:
            while not self._stop.is_set():
                try:
                    self._scan_once()
                except Exception:
                    self._stage('cache_errors')
                self._stop.wait(_POLL_SECONDS)
        finally:
            self._close_walk()
            self._keys.clear()
            self._files.clear()
            self._seen.clear()
            self._pending.clear()

    def _close_walk(self):
        walk, self._walk = self._walk, None
        if walk is not None:
            walk.close()

    def _publish_pending(self):
        for item in _dtos(list(self._pending.items()), self._keys):
            if self._stop.is_set():
                return
            if item['id'] not in self._seen:
                try:
                    self._on_capture(item)
                except Exception:
                    self._stage('cache_errors')
                    continue
                _remember(self._seen, item['id'], True, MAX_SEEN_MEDIA)
                self._stage('cache_media')
            self._pending.pop(item['url'], None)

    def _entries(self):
        """Resume a bounded BFS between polls, holding at most one scandir."""
        roots = self._roots
        if roots is None:
            appdata = os.environ.get('APPDATA')
            roots = ([Path(appdata) / 'Tencent' / name for name in ('xwechat', 'WeChat')]
                     if appdata and Path(appdata).is_absolute() else [])
        pending = deque()
        for value in roots[:8]:
            root = Path(os.path.abspath(value))
            if root.drive.startswith('\\\\'):
                continue
            if _safe_path(root, root) and root.is_dir():
                pending.append((root, root, 0))
        while pending and not self._stop.is_set():
            directory, root, depth = pending.popleft()
            if not _safe_path(directory, root):
                continue
            yield 'directory', None, root, None
            try:
                with os.scandir(directory) as children:
                    for child in children:
                        if self._stop.is_set():
                            break
                        try:
                            info = child.stat(follow_symlinks=False)
                            path = Path(child.path)
                            if not _linked(info) and stat.S_ISDIR(info.st_mode):
                                if depth < MAX_DEPTH and len(pending) < MAX_DIRECTORIES:
                                    pending.append((path, root, depth + 1))
                            yield 'entry', path, root, info
                        except OSError:
                            self._stage('cache_errors')
                            yield 'entry', None, root, None
            except OSError:
                self._stage('cache_errors')

    def _scan_once(self):
        self._stage('cache_scans')
        self._publish_pending()
        if self._walk is None:
            self._walk = self._entries()
        directories = entries = candidates = read_bytes = 0
        now = self._clock()
        while (not self._stop.is_set() and directories < MAX_DIRECTORIES and entries < MAX_ENTRIES
               and candidates < MAX_SCAN_FILES and read_bytes < MAX_SCAN_BYTES):
            try:
                kind, path, root, info = next(self._walk)
            except StopIteration:
                self._walk = None
                break
            if kind == 'directory':
                directories += 1
                continue
            entries += 1
            if (info is None or _linked(info) or not stat.S_ISREG(info.st_mode)
                    or 'kvcomm' not in str(path.relative_to(root)).lower()
                    or not now - _RECENT_SECONDS <= info.st_mtime <= now + 60):
                continue
            self._stage('cache_candidates')
            try:
                # Windows DirEntry.stat leaves dev/ino at zero; lstat supplies
                # stable identity. Every open still verifies the final handle.
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or _linked(info):
                    continue
                signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                previous = self._files.get(str(path))
                if previous == signature:
                    continue
                candidates += 1
                with _open_readonly(path, root) as source:
                    current = os.fstat(source.fileno())
                    if not now - _RECENT_SECONDS <= current.st_mtime <= now + 60:
                        continue
                    size = current.st_size
                    amount = min(MAX_FILE_BYTES, MAX_SCAN_BYTES - read_bytes)
                    start = max(0, size - amount)
                    if (previous is not None and previous[:2] == signature[:2]
                            and 0 <= previous[2] < size):
                        start = max(start, previous[2] - _OVERLAP)
                    source.seek(start)
                    data = source.read(min(amount, size - start))
                    read_bytes += len(data)
                    if start:
                        data = data.partition(b'\n')[2]
                    signature = (current.st_dev, current.st_ino, size, current.st_mtime_ns)
                _remember(self._files, str(path), signature, MAX_TRACKED_FILES)
                for value, key in _cache_candidates(data.decode('utf-8', errors='ignore'), self._keys):
                    _remember(self._pending, value, key, MAX_ITEMS)
                self._publish_pending()
            except (OSError, RuntimeError, ValueError):
                self._stage('cache_errors')

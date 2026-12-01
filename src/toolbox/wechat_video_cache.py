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
        exact = {}
        for index, field in enumerate(fields):
            if field.startswith('https://finder.video.qq.com/'):
                adjacent = exact.setdefault(field, set())
                if len(adjacent) < 2:
                    adjacent.add(fields[index + 1] if index + 1 < len(fields) else None)
        for match in _URL.finditer(line):
            value = match.group(0)
            parsed = _media(value)
            if parsed is None:
                continue
            value, encfilekey, signed = parsed
            association = (urlsplit(value).path, encfilekey)
            seed = None
            if value in exact:
                adjacent = exact[value]
                if len(adjacent) != 1 or not _seed(next(iter(adjacent))):
                    # Contradictory occurrences of this exact URL are not an
                    # authorization to choose one of their decoding seeds.
                    if any(_seed(candidate) for candidate in adjacent):
                        _remember(keys, association, '', MAX_KEYS)
                    continue
                seed = next(iter(adjacent))
                remembered = keys.get(association)
                _remember(keys, association,
                          seed if association not in keys or remembered == seed else '', MAX_KEYS)
            if signed:
                # Preserve a directly observed pair even if a later record
                # makes reuse of this path/key association ambiguous.
                candidates.append((value, association, seed))
            if len(candidates) >= MAX_ITEMS * 4:
                break
        if len(candidates) >= MAX_ITEMS * 4:
            break
    return candidates


def _dtos(candidates, keys):
    found, seen = [], set()
    for value, association, explicit_seed in candidates:
        seed = explicit_seed if explicit_seed is not None else keys.get(association)
        if not _seed(seed):
            continue
        identifier = hashlib.sha256((value + '\0' + seed).encode('ascii')).hexdigest()[:20]
        if identifier in seen:
            continue
        seen.add(identifier)
        found.append({'id': identifier, 'title': '视频号视频（缓存捕获）',
                      'author': '', 'url': value, 'decode_key': seed,
                      'size': 0, 'duration': 0, 'source': 'cache',
                      'metadata_source': 'cache', 'metadata_status': 'missing'})
        if len(found) >= MAX_ITEMS:
            break
    return found


def parse_cache_text(text, key_map=None) -> list[dict]:
    """Parse bounded text without IO; update only the optional in-memory map.

    A new seed association requires an entire comma-separated URL field and
    its immediately following ASCII decimal field on the same physical line.
    Other occurrences may reuse a validated seed only for the exact media
    path and decoded encfilekey, and only while that association is unambiguous.
    Direct URL/seed pairs never inherit a later record's seed. Malformed,
    empty or overflowing seeds cannot create a downloadable DTO. At most
    200 DTOs and 512 seed entries survive.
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
        self._priority = deque()
        self._priority_files_first = False
        self._queued_directories = 0
        self._root_cursor = 0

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
        while self._priority:
            _, _, children = self._priority.popleft()
            if children is not None:
                children.close()
        self._queued_directories = 0

    def _publish_pending(self):
        candidates = [(value, association, seed)
                      for (value, seed), association in self._pending.items()]
        for item in _dtos(candidates, self._keys):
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
            self._pending.pop((item['url'], item['decode_key']), None)
            self._pending.pop((item['url'], None), None)

    def _root_paths(self):
        roots = self._roots
        if roots is None:
            appdata = os.environ.get('APPDATA')
            roots = ([Path(appdata) / 'Tencent' / name for name in ('xwechat', 'WeChat')]
                     if appdata and Path(appdata).is_absolute() else [])
        for value in roots[:8]:
            root = Path(os.path.abspath(value))
            if not root.drive.startswith('\\\\'):
                yield root

    @staticmethod
    def _signature(kind, root, info):
        return (kind, str(root), info.st_dev, info.st_ino,
                info.st_size if kind == 'file' else 0, info.st_mtime_ns)

    def _queue_priority(self, path, root, info):
        if (len(self._priority) >= min(4, MAX_DIRECTORIES // 4)
                or self._queued_directories + len(self._priority) >= MAX_DIRECTORIES
                or len(path.relative_to(root).parts) > MAX_DEPTH
                or any(path == job[0] for job in self._priority)
                or not stat.S_ISDIR(info.st_mode) or _linked(info)):
            return False
        self._priority.append((path, root, None))
        return True

    def _probe_changes(self):
        # Metadata-only probes are bounded independently of the retained BFS.
        # Files and directories share the existing 1024-entry memory ceiling.
        for root in self._root_paths():
            try:
                info = root.lstat()
                if (self._files.get(str(root)) != self._signature('directory', root, info)
                        and _safe_path(root, root)):
                    self._queue_priority(root, root, info)
            except (OSError, RuntimeError, ValueError):
                continue
        changed_files = []
        for _ in range(min(64, len(self._files))):
            if self._stop.is_set():
                break
            value, previous = self._files.popitem(last=False)
            self._files[value] = previous
            path, root = Path(value), Path(previous[1])
            try:
                info = path.lstat()
                if _linked(info):
                    continue
                if previous[0] != 'file':
                    if previous != self._signature(previous[0], root, info):
                        self._queue_priority(path, root, info)
                elif previous != self._signature('file', root, info):
                    changed_files.append((path, root, info))
            except (OSError, RuntimeError, ValueError):
                continue
        return changed_files

    def _scan_priority(self, now, budget, limits):
        while (self._priority and not self._stop.is_set()
               and all(value < limit for value, limit in zip(budget, limits))):
            directory, root, children = self._priority.popleft()
            if children is None:
                budget[0] += 1
                try:
                    info = directory.lstat()
                    if (_linked(info) or not stat.S_ISDIR(info.st_mode)
                            or not _safe_path(directory, root)):
                        continue
                    children = os.scandir(directory)
                    _remember(self._files, str(directory),
                              self._signature('directory', root, info), MAX_TRACKED_FILES)
                except (OSError, RuntimeError, ValueError):
                    self._stage('cache_errors')
                    continue
                self._priority.append((directory, root, children))
                continue
            try:
                child = next(children)
            except StopIteration:
                children.close()
                continue
            except OSError:
                children.close()
                self._stage('cache_errors')
                continue
            self._priority.append((directory, root, children))
            budget[1] += 1
            try:
                info, path = child.stat(follow_symlinks=False), Path(child.path)
                if not _linked(info) and stat.S_ISDIR(info.st_mode):
                    info = path.lstat()
                    if _linked(info) or not stat.S_ISDIR(info.st_mode):
                        continue
                    if (len(path.relative_to(root).parts) <= MAX_DEPTH
                            and self._files.get(str(path)) != self._signature('directory', root, info)
                            and not any(path == job[0] for job in self._priority)
                            and not self._queue_priority(path, root, info)):
                        # Retry this parent after slots become available; never
                        # retain an unbounded second directory queue.
                        previous = self._files.get(str(directory))
                        if previous is not None:
                            self._files[str(directory)] = (*previous[:-1], -1)
                        # Give the child this slot, even with a one-slot test
                        # budget; the dirty parent can be revisited later.
                        self._priority.remove((directory, root, children))
                        children.close()
                        self._queue_priority(path, root, info)
                else:
                    self._read_candidate(path, root, info, now, budget, limits)
            except (OSError, RuntimeError, ValueError):
                self._stage('cache_errors')

    def _entries(self):
        """Retain the main BFS; priority probes never reset its position."""
        pending = deque()
        # Keep room for a root that appears while a large directory is open.
        pending_limit = MAX_DIRECTORIES - min(4, MAX_DIRECTORIES // 4)
        roots = tuple(self._root_paths())
        start = self._root_cursor
        for offset in range(len(roots)):
            index = (start + offset) % len(roots)
            root = roots[index]
            if _safe_path(root, root) and root.is_dir():
                if len(pending) < pending_limit:
                    pending.append((root, root, 0))
                    self._root_cursor = (index + 1) % len(roots)
        self._queued_directories = len(pending)
        while pending and not self._stop.is_set():
            directory, root, depth = pending.popleft()
            self._queued_directories = len(pending)
            if not _safe_path(directory, root):
                continue
            try:
                yield 'directory', directory, root, directory.lstat()
                with os.scandir(directory) as children:
                    for child in children:
                        if self._stop.is_set():
                            break
                        try:
                            info = child.stat(follow_symlinks=False)
                            path = Path(child.path)
                            if not _linked(info) and stat.S_ISDIR(info.st_mode):
                                if (depth < MAX_DEPTH
                                        and len(pending) < pending_limit):
                                    pending.append((path, root, depth + 1))
                                    self._queued_directories = len(pending)
                            yield 'entry', path, root, info
                        except OSError:
                            self._stage('cache_errors')
                            yield 'entry', None, root, None
            except OSError:
                self._stage('cache_errors')
        self._queued_directories = 0

    def _read_candidate(self, path, root, info, now, budget, limits):
        if (info is None or _linked(info) or not stat.S_ISREG(info.st_mode)
                or 'kvcomm' not in str(path.relative_to(root)).lower()
                or not now - _RECENT_SECONDS <= info.st_mtime <= now + 60
                or budget[2] >= limits[2] or budget[3] >= limits[3]):
            return
        self._stage('cache_candidates')
        try:
            # Windows DirEntry.stat leaves dev/ino at zero; lstat supplies
            # stable identity. Every open still verifies the final handle.
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or _linked(info):
                return
            signature = self._signature('file', root, info)
            previous = self._files.get(str(path))
            if previous == signature:
                return
            if previous is not None:
                self._files.move_to_end(str(path))
            budget[2] += 1
            with _open_readonly(path, root) as source:
                current = os.fstat(source.fileno())
                if not now - _RECENT_SECONDS <= current.st_mtime <= now + 60:
                    return
                size = current.st_size
                amount = min(MAX_FILE_BYTES, limits[3] - budget[3])
                start = max(0, size - amount)
                if (previous is not None and previous[:4] == signature[:4]
                        and 0 <= previous[4] < size):
                    start = max(start, previous[4] - _OVERLAP)
                source.seek(start)
                data = source.read(min(amount, size - start))
                budget[3] += len(data)
                if start:
                    data = data.partition(b'\n')[2]
                signature = self._signature('file', root, current)
            _remember(self._files, str(path), signature, MAX_TRACKED_FILES)
            for value, key, seed in _cache_candidates(data.decode('utf-8', errors='ignore'), self._keys):
                _remember(self._pending, (value, seed), key, MAX_ITEMS)
            self._publish_pending()
        except (OSError, RuntimeError, ValueError):
            self._stage('cache_errors')

    def _scan_once(self):
        self._stage('cache_scans')
        self._publish_pending()
        resuming = self._walk is not None or bool(self._priority)
        if self._walk is None:
            self._walk = self._entries()
        budget = [0, 0, 0, 0]
        limits = (MAX_DIRECTORIES, MAX_ENTRIES, MAX_SCAN_FILES, MAX_SCAN_BYTES)
        now = self._clock()
        # At least three quarters of every resource remain available to the
        # main cursor, even while old files keep changing or roots appear.
        priority_limits = tuple(value // 4 for value in limits)
        if resuming and all(priority_limits):
            changed_files = self._probe_changes()
            # Alternate the first consumer so a changing large file cannot
            # block new-directory discovery, or the converse, forever.
            if not self._priority_files_first:
                self._scan_priority(now, budget, priority_limits)
            for path, root, info in changed_files:
                if self._stop.is_set():
                    break
                self._read_candidate(path, root, info, now, budget, priority_limits)
            if self._priority_files_first:
                self._scan_priority(now, budget, priority_limits)
            self._priority_files_first = not self._priority_files_first
        while (not self._stop.is_set()
               and all(value < limit for value, limit in zip(budget, limits))):
            try:
                kind, path, root, info = next(self._walk)
            except StopIteration:
                self._walk = None
                break
            if kind == 'directory':
                budget[0] += 1
                if not any(path == job[0] for job in self._priority):
                    _remember(self._files, str(path),
                              self._signature('directory', root, info), MAX_TRACKED_FILES)
                continue
            budget[1] += 1
            if (info is not None and not _linked(info) and stat.S_ISDIR(info.st_mode)
                    and len(path.relative_to(root).parts) <= MAX_DEPTH
                    and str(path) not in self._files):
                try:
                    # Observe queued parents too: the main BFS may not reach
                    # their contents until after a large sibling subtree.
                    directory_info = path.lstat()
                    if not _linked(directory_info) and stat.S_ISDIR(directory_info.st_mode):
                        _remember(self._files, str(path),
                                  self._signature('pending_directory', root, directory_info), MAX_TRACKED_FILES)
                except OSError:
                    pass
            self._read_candidate(path, root, info, now, budget, limits)

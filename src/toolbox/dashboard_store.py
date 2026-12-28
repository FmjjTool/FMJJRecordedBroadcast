"""Dashboard read adapter; existing business owners remain the only writers.

No application owner initialization, migrations, source SQLite connections or
credential files. Native handles pin local NTFS components and allow shared I/O
so the app's own SQLite connections can coexist; identity, size, write time and
link counts are checked before and after each read/copy and any concurrent
change is rejected. SQLite sidecars are processed only in private temp.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from . import config_manager
from .convert_cache_store import (_WindowsApi, _PinnedDirectory,
                                  config_readonly_session_probe)

MAX_JSON = 16 * 1024**2
MAX_DATABASE = 512 * 1024**2
# FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE：应用自身的 SQLite 连接以
# 读写方式打开业务库，只允许共享读会把正常占用误判为读取失败并阻塞对方释放；
# 完整性由句柄身份与读取/复制前后的元数据校验保证，期间发生修改仍拒绝。
_SHARED_READ = 0x7


class DashboardReadError(ValueError):
    def __init__(self, message="本地数据暂时无法安全完整读取"):
        super().__init__(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def revision(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result: raise DashboardReadError("本地数据存在重复字段")
        result[key] = value
    return result


def decode(data):
    try:
        value = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_pairs,
                           parse_constant=lambda _value: (_ for _ in ()).throw(DashboardReadError()))
        # Iterative bounds before callers traverse arbitrary stored JSON.
        pending, nodes = [(value, 0)], 0
        while pending:
            item, depth = pending.pop(); nodes += 1
            if nodes > 100000 or depth > 24: raise DashboardReadError()
            if isinstance(item, dict): pending.extend((child, depth+1) for child in item.values())
            elif isinstance(item, list): pending.extend((child, depth+1) for child in item)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise DashboardReadError() from None


def config_snapshot():
    """Location precedence stays in config owner; the probe is no-write/native."""
    @contextmanager
    def probe(directory, *, require_writable):
        with config_readonly_session_probe(directory, require_writable=require_writable) as document:
            yield None if document is None else (document, Path(directory))
    try:
        with config_manager.open_config_readonly_snapshot(probe) as pair:
            document, directory = pair
            convert = config_manager._merge_convert_document(document)
            root = config_manager.get_app_root()
            raw = document.get("export_dir")
            if raw is not None and (type(raw) is not str or not raw): raise DashboardReadError()
            export = Path(raw) if raw else root / "download"
            # The same native path validator is used before any data access.
            from .convert_cache_store import _local_path
            _local_path(export)
            return {"root": root, "config": directory, "export": export,
                    "convert": convert, "document": document, "revision": revision(document)}
    except Exception:
        raise DashboardReadError("本地设置暂时无法安全读取") from None


def _metadata(api, handle):
    value = api.info(handle, directory=False)
    return (api.identity(value), (value.size_high << 32) | value.size_low,
            tuple(value.write_time), value.links)


class ReadFiles:
    """Short-lived pinned sources; never requests create/write/delete access.

    Shared I/O keeps already-open business readers/writers compatible; a change
    during read is still rejected by the before/after metadata comparison.
    """
    def __init__(self):
        self.stack = ExitStack()
        self.api = _WindowsApi()
        self.deadline = time.monotonic() + 10
        self.directories = {}

    def __enter__(self): return self

    def __exit__(self, *args): return self.stack.__exit__(*args)

    def check(self):
        if time.monotonic() > self.deadline: raise DashboardReadError("读取达到时间预算，请缩小范围")

    def directory(self, path):
        self.check(); key = str(path)
        if key not in self.directories:
            directory = _PinnedDirectory(self.api, path)
            self.stack.callback(directory.close)
            directory.open(create=False, writable=False)
            self.directories[key] = directory
        return self.directories[key]

    def open(self, path, missing=True):
        self.check(); path = Path(path)
        try:
            directory = self.directory(path.parent)
            handle = directory.file(path.name, share=_SHARED_READ)
        except OSError as exc:
            if missing and (isinstance(exc, FileNotFoundError) or getattr(exc, "winerror", None) in (2, 3)):
                return None
            raise DashboardReadError() from None
        except Exception:
            raise DashboardReadError() from None
        self.stack.callback(self.api.close, handle)
        return handle

    @contextmanager
    def stream(self, handle):
        import msvcrt
        from ctypes import wintypes as w
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = w.HANDLE
        kernel.DuplicateHandle.argtypes = [w.HANDLE,w.HANDLE,w.HANDLE,ctypes.POINTER(w.HANDLE),w.DWORD,w.BOOL,w.DWORD]
        kernel.DuplicateHandle.restype = w.BOOL
        process, duplicate = kernel.GetCurrentProcess(), w.HANDLE()
        if not kernel.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2): raise DashboardReadError()
        try: fd = msvcrt.open_osfhandle(duplicate.value, os.O_RDONLY | os.O_BINARY)
        except Exception:
            self.api.close(duplicate.value); raise DashboardReadError() from None
        with os.fdopen(fd, "rb") as reader:
            reader.seek(0); yield reader

    def read(self, handle, maximum=MAX_JSON):
        before = _metadata(self.api, handle)
        if before[1] > maximum: raise DashboardReadError("本地文件超过读取预算")
        chunks, size = [], 0
        with self.stream(handle) as reader:
            while True:
                self.check(); chunk = reader.read(min(1024**2, maximum-size+1))
                if not chunk: break
                size += len(chunk)
                if size > maximum: raise DashboardReadError("本地文件超过读取预算")
                chunks.append(chunk)
        if size != before[1] or _metadata(self.api, handle) != before: raise DashboardReadError()
        return b"".join(chunks)

    def json(self, path, default=None):
        handle = self.open(path)
        return default if handle is None else decode(self.read(handle))

    def binding(self, handle, data):
        return [_metadata(self.api, handle), hashlib.sha256(data).hexdigest()]


def read_bytes(path, maximum=MAX_JSON, default=None):
    try:
        with ReadFiles() as files:
            handle = files.open(path)
            return default if handle is None else files.read(handle, maximum)
    except DashboardReadError: raise
    except Exception: raise DashboardReadError() from None


def read_json(path, expected=None, default=None):
    data = read_bytes(path)
    value = default if data is None else decode(data)
    if value is not None and expected is not None and type(value) is not expected: raise DashboardReadError()
    return value


@contextmanager
def _child_directory(parent, path):
    """祖先目录仍被固定。只打开并校验当前一级，不为每个子目录重走卷根。"""
    child = _PinnedDirectory(parent.api, path)
    if child.path[:3] != parent.path[:3] or child.parts[:-1] != parent.parts:
        raise DashboardReadError()
    child.native, child.volume = parent.native, parent.volume
    handle = child._open(parent.handle, child.parts[-1])
    try:
        child.handles.append(handle)
        child._check(handle, len(child.parts))
        yield child
    finally:
        child.close()


def files(root, depth=2, maximum=20000, *, match=None, json_lengths=False):
    """按固定深度筛选。只对命中项复核硬链接，清单在目录句柄有效时读完。"""
    result, visited = [], 0

    def scan(folder, directory, level):
        nonlocal visited
        sources.check()
        with os.scandir(folder) as entries:
            for item in entries:
                sources.check()
                visited += 1
                if visited > maximum:
                    raise DashboardReadError("目录条目超过读取预算")
                if item.is_symlink() or item.stat(follow_symlinks=False).st_file_attributes & 0x400:
                    continue
                path = Path(item.path)
                if item.is_dir(follow_symlinks=False):
                    if level < depth:
                        with _child_directory(directory, path) as child:
                            scan(path, child, level + 1)
                    continue
                if not item.is_file(follow_symlinks=False) or (match and not match(path)):
                    continue
                # Windows DirEntry 不提供可靠的硬链接计数。复查实际文件，仍拒绝链接。
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_file_attributes & 0x400:
                    continue
                if json_lengths:
                    handle = directory.file(item.name, share=_SHARED_READ)
                    try:
                        value = decode(sources.read(handle))
                        if not isinstance(value, list):
                            raise DashboardReadError()
                        result.append(len(value))
                    finally:
                        sources.api.close(handle)
                else:
                    result.append(path)

    try:
        with ReadFiles() as sources:
            try:
                directory = sources.directory(root)
            except FileNotFoundError:
                return []
            scan(Path(root), directory, 0)
            sources.check()
        return result
    except DashboardReadError: raise
    except Exception: raise DashboardReadError() from None


def copy_database(source, target, *, maximum=MAX_DATABASE):
    """Pin DB/WAL/journal together before copying; source never enters SQLite.

    The source may already be held open by the app's own SQLite connections;
    shared I/O permits a consistent snapshot while metadata and digests reject
    any change made during the copy.
    """
    source, target = Path(source), Path(target)
    with ReadFiles() as files:
        handles = [files.open(Path(str(source)+suffix)) for suffix in ("", "-wal", "-journal")]
        if handles[0] is None: return None
        metadata = [_metadata(files.api, handle) if handle is not None else None for handle in handles]
        if metadata[2] is not None and metadata[2][1]: raise DashboardReadError("历史数据库尚待恢复")
        total = sum(value[1] for value in metadata if value is not None)
        if total > maximum: raise DashboardReadError("历史数据库超过快照预算")
        digests = []
        for handle, suffix in zip(handles[:2], ("", "-wal")):
            if handle is None: continue
            digest = hashlib.sha256()
            with files.stream(handle) as reader, Path(str(target)+suffix).open("xb") as writer:
                remaining = maximum
                while True:
                    files.check(); chunk = reader.read(min(1024**2,remaining+1))
                    if not chunk: break
                    remaining -= len(chunk)
                    if remaining < 0: raise DashboardReadError()
                    writer.write(chunk)
                    digest.update(chunk)
            digests.append([suffix, digest.hexdigest()])
        if metadata != [_metadata(files.api,h) if h is not None else None for h in handles]: raise DashboardReadError()
        return {"size": total, "binding": [metadata, digests]}


class _QueryBudget:
    """同一 SQLite 副本累计限制执行时间和步数，等待其他来源不计时。"""

    def __init__(self):
        self.remaining = 3.0
        self.calls = 0
        self.started = time.monotonic()

    def progress(self):
        self.calls += 1
        return int(self.calls > 2000 or time.monotonic() - self.started > self.remaining)

    def fetch(self, connection, sql, params):
        if self.remaining <= 0 or self.calls > 2000:
            raise DashboardReadError()
        self.started = time.monotonic()
        try:
            rows = connection.execute(sql, params).fetchmany(10001)
        finally:
            self.remaining -= time.monotonic() - self.started
        if self.remaining < 0 or len(rows) > 10000:
            raise DashboardReadError()
        return rows


def configure_query(connection):
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA query_only=ON")
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024**2)
    connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    budget = _QueryBudget()
    connection.set_progress_handler(budget.progress, 1000)
    return budget

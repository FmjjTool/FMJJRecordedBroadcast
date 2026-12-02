"""Pinned access to the desktop media cache, without legacy path probes.

The schema and MD5 set remain the desktop cache.db schema. Windows handles
pin the database and every SQLite sidecar before SQLite receives a pathname;
none can be renamed, hard-linked or replaced during the transaction.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path
import re
import sqlite3
import time

MAX_DATABASE = 128 * 1024 * 1024
MAX_HASHES = 500000
_SIDECARS = ('cache.db', 'cache.db-wal', 'cache.db-shm')
_COLUMNS = {
    'media_group_time_cache': ['path', 'size', 'mtime_ns', 'ctime_ns', 'group_ts', 'updated_at'],
    'media_md5_cache': ['path', 'size', 'mtime_ns', 'md5', 'updated_at'],
    'classified_md5': ['md5', 'added_at'],
}
_DDL = (
    'CREATE TABLE IF NOT EXISTS media_group_time_cache (path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, group_ts REAL, updated_at REAL NOT NULL)',
    'CREATE INDEX IF NOT EXISTS idx_media_group_time_cache_group_ts ON media_group_time_cache(group_ts)',
    'CREATE TABLE IF NOT EXISTS media_md5_cache (path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, md5 TEXT NOT NULL, updated_at REAL NOT NULL)',
    'CREATE INDEX IF NOT EXISTS idx_media_md5_cache_md5 ON media_md5_cache(md5)',
    'CREATE TABLE IF NOT EXISTS classified_md5 (md5 TEXT PRIMARY KEY, added_at REAL NOT NULL)',
)


@contextmanager
def _pin(directory, name):
    native = directory.native
    encoded = name.encode('utf-16-le')
    buffer = ctypes.create_unicode_buffer(name)
    unicode = native.Unicode(len(encoded), len(encoded) + 2, ctypes.cast(buffer, native.w.LPWSTR))
    attrs = native.Attributes(ctypes.sizeof(native.Attributes), directory.handle,
                              ctypes.pointer(unicode), 0x1040, None, None)
    io, result = native.IO(), native.w.HANDLE()
    # Read/write sharing is needed by SQLite; DELETE sharing is deliberately absent.
    status = int(native.n.NtCreateFile(ctypes.byref(result), 0x100083,
        ctypes.byref(attrs), ctypes.byref(io), None, 0, 3, 3, 0x60, None, 0)) & 0xffffffff
    handle = result.value
    if status or handle in (None, 0, ctypes.c_void_p(-1).value):
        if handle not in (None, 0, ctypes.c_void_p(-1).value):
            native.k.CloseHandle(handle)
        raise ValueError('媒体缓存被占用或包含链接，已拒绝操作')
    try:
        info, actual = native.info(handle)
        _, parent = native.info(directory.handle)
        if info.attributes & 0x10 or actual != os.path.normcase(os.path.normpath(parent + '\\' + name)):
            raise ValueError('媒体缓存位置未核实')
        if (info.size_high << 32 | info.size_low) > MAX_DATABASE:
            raise ValueError('媒体缓存超过大小预算')
        yield handle
    finally:
        native.k.CloseHandle(handle)


def _validate(connection):
    rows = connection.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema').fetchmany(100)
    if len(rows) >= 100:
        raise ValueError('媒体缓存结构超过预算')
    for kind, name, table, sql in rows:
        if kind == 'table' and name not in _COLUMNS:
            raise ValueError('媒体缓存包含不兼容的表')
        if kind not in {'table', 'index'} or table not in _COLUMNS:
            raise ValueError('媒体缓存包含不兼容的结构')
        if kind == 'index' and name not in {
            'idx_media_group_time_cache_group_ts', 'idx_media_md5_cache_md5',
            'sqlite_autoindex_media_group_time_cache_1',
            'sqlite_autoindex_media_md5_cache_1', 'sqlite_autoindex_classified_md5_1'}:
            raise ValueError('媒体缓存包含不兼容的索引')
    present = {row[1] for row in rows if row[0] == 'table'}
    for name in present:
        columns = connection.execute('PRAGMA table_info(' + name + ')').fetchall()
        if [row[1] for row in columns] != _COLUMNS[name] or not columns[0][5]:
            raise ValueError('媒体缓存字段不兼容')


@contextmanager
def _bootstrap_lock(directory, handle):
    native, w = directory.native, directory.native.w
    class Overlapped(ctypes.Structure):
        _fields_=[('internal',ctypes.c_size_t),('high',ctypes.c_size_t),
                  ('offset',w.DWORD),('offset_high',w.DWORD),('event',w.HANDLE)]
    native.k.LockFileEx.argtypes=[w.HANDLE,w.DWORD,w.DWORD,w.DWORD,w.DWORD,ctypes.POINTER(Overlapped)]
    native.k.LockFileEx.restype=w.BOOL
    native.k.UnlockFileEx.argtypes=[w.HANDLE,w.DWORD,w.DWORD,w.DWORD,ctypes.POINTER(Overlapped)]
    native.k.UnlockFileEx.restype=w.BOOL
    lock=Overlapped()
    if not native.k.LockFileEx(handle,3,0,0xffffffff,0xffffffff,ctypes.byref(lock)):
        raise ValueError('媒体缓存正由其它操作使用，已拒绝初始化')
    try:
        yield
    finally:
        if not native.k.UnlockFileEx(handle,0,0xffffffff,0xffffffff,ctypes.byref(lock)):
            raise ValueError('媒体缓存初始化锁未能正常释放')


def _bootstrap(directory, handle):
    info,_=directory.native.info(handle)
    if info.size_high or info.size_low:
        return
    # SQLite's own byte-range locks also honor this short whole-file lock.
    # A desktop connection initializing the same file makes us fail closed.
    with _bootstrap_lock(directory,handle):
        _bootstrap_locked(directory,handle)


def _bootstrap_locked(directory, handle):
    """Serialize SQLite's own empty schema into a newly created pinned file.

    The SQLite database header's read/write format bytes select WAL (2). This
    avoids an unpinned rollback journal while switching a new empty database
    from SQLite's default format. Existing databases are never rewritten here.
    """
    info, _ = directory.native.info(handle)
    if info.size_high or info.size_low:
        return
    memory = sqlite3.connect(':memory:')
    try:
        for sql in _DDL:
            memory.execute(sql)
        data = bytearray(memory.serialize())
    finally:
        memory.close()
    if data[:16] != b'SQLite format 3\x00':
        raise ValueError('媒体缓存初始化失败')
    data[18:20] = b'\x02\x02'
    # The pin has no DELETE sharing. Duplicate it instead of reopening a path.
    import msvcrt
    native, w = directory.native, directory.native.w
    native.k.GetCurrentProcess.restype = w.HANDLE
    native.k.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE,
        ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]
    native.k.DuplicateHandle.restype = w.BOOL
    process, duplicate = native.k.GetCurrentProcess(), w.HANDLE()
    if not native.k.DuplicateHandle(process, handle, process, ctypes.byref(duplicate), 0, False, 2):
        raise ValueError('媒体缓存初始化失败')
    try:
        descriptor = msvcrt.open_osfhandle(duplicate.value, os.O_RDWR | os.O_BINARY)
    except Exception:
        native.k.CloseHandle(duplicate)
        raise
    with os.fdopen(descriptor, 'r+b') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class Cache:
    def __init__(self, connection, check):
        self.connection, self.check = connection, check

    def classified(self):
        self.check()
        rows = self.connection.execute('SELECT md5 FROM classified_md5').fetchmany(MAX_HASHES + 1)
        if len(rows) > MAX_HASHES or any(type(row[0]) is not str or re.fullmatch('[0-9a-f]{32}', row[0]) is None for row in rows):
            raise ValueError('已分类记录无效或超过预算')
        return {row[0] for row in rows}

    def mark(self, hashes):
        values = list(hashes)
        if len(values) > 5000 or any(type(value) is not str or re.fullmatch('[0-9a-f]{32}', value) is None for value in values):
            raise ValueError('分类内容校验值无效')
        self.check()
        self.connection.executemany('INSERT INTO classified_md5(md5,added_at) VALUES(?,?) ON CONFLICT(md5) DO NOTHING',
                                    [(value, time.time()) for value in values])
        self.check()
        # Commit each actual classification before reporting it as recorded.
        self.connection.commit()
        if values:
            placeholders = ','.join('?' for _ in values)
            found = {row[0] for row in self.connection.execute(
                'SELECT md5 FROM classified_md5 WHERE md5 IN (' + placeholders + ')', values)}
            if found != set(values):
                raise ValueError('已分类记录写后核对失败')
        self.connection.execute('BEGIN IMMEDIATE')


@contextmanager
def session(cache_root, *, check=lambda: None):
    """Open only the owner-selected canonical cache, after native pinning.

    No user-supplied SQL, attachment, extension or schema migration is accepted.
    The existing three desktop tables are created only on explicit analysis or
    confirmed classification, never on overview/scan/metadata/preview.
    """
    from toolbox.native_media_directory import locked_directory
    from toolbox.recording_file_store import _lifetime_lock
    connection = None
    with ExitStack() as stack:
        directory = stack.enter_context(locked_directory(cache_root, create=True))
        info, _ = directory.native.info(directory.handle)
        stack.enter_context(_lifetime_lock(directory.native, directory.handle,
                                           (info.volume, info.index_high, info.index_low)))
        pins = [stack.enter_context(_pin(directory, name)) for name in _SIDECARS]
        try:
            check()
            # A rollback journal indicates a legacy/incomplete transaction. It
            # cannot be recovered while its path is pinned; leave it untouched.
            try:
                with directory.file('cache.db-journal') as journal:
                    if journal.read(1):
                        raise ValueError('媒体缓存存在未完成事务，请先在桌面核对')
            except FileNotFoundError:
                pass
            _bootstrap(directory, pins[0])
            uri = (Path(cache_root) / 'cache.db').as_uri() + '?mode=rw&cache=private'
            connection = sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None)
            connection.enable_load_extension(False)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
            connection.set_progress_handler(lambda: _interrupted(check), 1000)
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA busy_timeout=3000')
            connection.execute('PRAGMA temp_store=MEMORY')
            connection.execute('PRAGMA max_page_count=32768')
            _validate(connection)
            if connection.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
                raise ValueError('媒体缓存需要先由桌面完成 WAL 初始化')
            connection.execute('PRAGMA synchronous=FULL')
            connection.execute('BEGIN IMMEDIATE')
            for sql in _DDL:
                connection.execute(sql)
            _validate(connection)
            connection.commit()
            denied = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
                      sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VTABLE,
                      sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_DROP_TABLE,
                      sqlite3.SQLITE_DROP_INDEX}
            connection.set_authorizer(lambda action, a, b, db, origin:
                                      sqlite3.SQLITE_DENY if action in denied else sqlite3.SQLITE_OK)
            connection.execute('BEGIN IMMEDIATE')
            yield Cache(connection, check)
            check()
            connection.commit()
            for handle in pins:
                current, _ = directory.native.info(handle)
                if current.size_high << 32 | current.size_low > MAX_DATABASE:
                    raise ValueError('媒体缓存超过大小预算')
        except (sqlite3.Error, OSError) as exc:
            raise ValueError('媒体缓存不可用，已停止处理；请核对实际回执') from exc
        finally:
            if connection is not None:
                if connection.in_transaction:
                    connection.rollback()
                connection.close()


def _interrupted(check):
    try:
        check()
        return 0
    except Exception:
        return 1

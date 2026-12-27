"""L5 read-only reader for the existing weibo_chaohua_store primary database.

No schema, migration, configuration, account or credential writes occur here.
The configuration owner selects the existing directory. Native component-wise
no-follow handles pin only weibo_chaohua.db and its known transaction sidecars,
denying source writes/deletion throughout a bounded in-memory SQLite session.
Nonempty WAL/journal files are refused rather than ignored. No source SQLite
connection is opened, so SQLite cannot create/update a source SHM or journal.
The canonical writer and schema remain weibo_chaohua_store, unchanged.
"""
from __future__ import annotations

import ctypes
import sqlite3
import time
from contextlib import contextmanager

from toolbox.config_manager import open_config_readonly_snapshot
from toolbox.convert_cache_store import (
    _ATTRIBUTES, _SYNC, _DirectoryAccessDenied, _PinnedDirectory, _WindowsApi,
)

_MAX_DATABASE_BYTES = 64 * 1024 * 1024
_READ_SECONDS = 5
_NAME = "weibo_chaohua.db"


class ChaohuaReadError(ValueError):
    """A fixed public error; never includes a source path or database value."""


class _MissingDatabase(Exception):
    pass


def _stamp(info):
    return (info.volume, info.index_high, info.index_low, info.size_high,
            info.size_low, tuple(info.write_time))


@contextmanager
def _directory_probe(path, *, require_writable):
    directory = None
    try:
        api = _WindowsApi()
        directory = _PinnedDirectory(api, path)
        try:
            directory.open(create=False, writable=require_writable)
        except _DirectoryAccessDenied:
            if not require_writable:
                raise ChaohuaReadError("超话数据库目录不可安全读取") from None
            directory.close()
            directory = None
        except OSError as error:
            if error.winerror in {2, 3}:
                raise _MissingDatabase() from None
            raise
        yield directory
    finally:
        if directory is not None:
            directory.close()


def _read_main(api, handle, deadline):
    before = api.info(handle, directory=False)
    size = (before.size_high << 32) | before.size_low
    if not 100 <= size <= _MAX_DATABASE_BYTES:
        raise ChaohuaReadError("超话数据库为空、损坏或超过只读大小预算")
    if not api._seek(handle, 0, None, 0):
        raise ChaohuaReadError("超话数据库读取失败")
    parts, remaining = [], size
    while remaining:
        if time.monotonic() >= deadline:
            raise ChaohuaReadError("超话数据库读取超过时间预算")
        amount = min(1024 * 1024, remaining)
        buffer, count = ctypes.create_string_buffer(amount), ctypes.c_uint32()
        if (not api._read(handle, buffer, amount, ctypes.byref(count), None)
                or not 0 < count.value <= amount):
            raise ChaohuaReadError("超话数据库读取失败")
        parts.append(buffer.raw[:count.value])
        remaining -= count.value
    if _stamp(api.info(handle, directory=False)) != _stamp(before):
        raise ChaohuaReadError("超话数据库读取期间发生变化")
    data = bytearray(b"".join(parts))
    if data[:16] != b"SQLite format 3\0":
        raise ChaohuaReadError("超话数据库格式不支持")
    # A closed WAL-mode database may retain its WAL header flags even after
    # checkpoint. Both sidecars are pinned and proved empty before this copy.
    # Only the in-memory copy changes to rollback format; source bytes do not.
    if data[18] not in (1, 2) or data[19] not in (1, 2):
        raise ChaohuaReadError("超话数据库格式不支持")
    data[18] = data[19] = 1
    return bytes(data)


@contextmanager
def read_database():
    """Yield a query-only memory connection or None for an absent store.

    This is intentionally Windows/local NTFS only. Busy, unsafe, malformed,
    oversize and active-transaction stores fail closed; none become empty data.
    """
    handles, connection, api = [], None, None
    deadline = time.monotonic() + _READ_SECONDS
    try:
        from toolbox import dolt_runtime as _dolt_rt
        if _dolt_rt.enabled():
            try:
                from platforms.weibo_chaohua_store import db_path as _chaohua_db_path
                _path = _chaohua_db_path()
            except Exception:
                _path = None
            _entry = _dolt_rt.get_entry_for_path(_path) if _path is not None else None
            if _entry is not None:
                if not _path.is_file():
                    yield None
                    return
                connection = sqlite3.connect(str(_path), timeout=1)
                try:
                    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
                    connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
                    connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
                    connection.row_factory = sqlite3.Row
                    connection.execute("PRAGMA trusted_schema=OFF")
                    connection.execute("PRAGMA temp_store=MEMORY")
                    connection.execute("PRAGMA query_only=ON")
                    connection.set_progress_handler(
                        lambda: int(time.monotonic() >= deadline), 1000)
                    yield connection
                finally:
                    connection.close()
                    connection = None
                return
        try:
            with open_config_readonly_snapshot(_directory_probe) as directory:
                api = directory.api
                try:
                    handle = directory.file(_NAME, share=1)
                except OSError as error:
                    if error.winerror in {2, 3}:
                        raise _MissingDatabase() from None
                    raise
                handles.append(handle)
                before = _stamp(api.info(handle, directory=False))
                for suffix in ("-wal", "-journal"):
                    try:
                        sidecar = directory.file(_NAME + suffix, share=1)
                    except OSError as error:
                        if error.winerror in {2, 3}:
                            continue
                        raise
                    handles.append(sidecar)
                    info = api.info(sidecar, directory=False)
                    if info.size_high or info.size_low:
                        raise ChaohuaReadError(
                            "超话数据库存在活动 WAL 或回滚日志，请等待采集写入结束后重试")
                data = _read_main(api, handle, deadline)
                check = directory.file(_NAME, access=_ATTRIBUTES | _SYNC, share=7)
                try:
                    if _stamp(api.info(check, directory=False)) != before:
                        raise ChaohuaReadError("超话数据库读取期间发生变化")
                finally:
                    api.close(check)
                connection = sqlite3.connect(":memory:", timeout=1)
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
                connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
                connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
                connection.deserialize(data)
                del data
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("PRAGMA temp_store=MEMORY")
                connection.execute("PRAGMA query_only=ON")
                connection.set_progress_handler(
                    lambda: int(time.monotonic() >= deadline), 1000)
                try:
                    yield connection
                finally:
                    connection.close()
                    connection = None
        except _MissingDatabase:
            yield None
        except ChaohuaReadError:
            raise
        except Exception:
            raise ChaohuaReadError(
                "超话数据库正在使用、结构不支持或无法安全只读，请稍后重试") from None
    finally:
        if connection is not None:
            connection.close()
        if api is not None:
            failed = False
            for handle in reversed(handles):
                try:
                    api.close(handle)
                except Exception:
                    failed = True
            if failed:
                raise ChaohuaReadError("超话数据库只读会话未能正常结束") from None

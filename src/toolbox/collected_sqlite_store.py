"""Native file primitive for the existing collected/increment owners' strict path.

The two business owners retain their schemas and write responsibilities. SQLite
only sees a bounded in-memory image; existing paths, journals and recovery
copies are handled exclusively by recording_file_store's native owner.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time
import math

from .recording_file_store import recording_directory, RecordingPartialError

MAX_BYTES = 64 * 1024**2
MAX_BACKUPS = 16
MAX_BACKUP_BYTES = 128 * 1024**2
MAX_BATCH_ITEMS = 100_000
MAX_BATCH_BYTES = 64 * 1024**2
MAX_BATCH_ROW_BYTES = 2 * 1024**2


class BatchBudget:
    """Bound materialized SQL parameters while each strict row is constructed."""
    def __init__(self, items):
        if type(items) is not list or len(items) > MAX_BATCH_ITEMS:
            raise ValueError('采集批次格式或数量超过预算')
        self.count = 0
        self.size = 0

    def add(self, row):
        if self.count >= MAX_BATCH_ITEMS:
            raise ValueError('采集批次数量超过预算')
        # Account for each bound field, including duplicate raw JSON/column data,
        # and reserve row overhead even for empty strings and duplicate keys.
        size = 64
        for value in row:
            remaining = min(MAX_BATCH_ROW_BYTES - size, MAX_BATCH_BYTES - self.size - size)
            if type(value) is str:
                if len(value) > remaining:
                    raise ValueError('采集批次序列化大小超过预算')
                value_size = len(value.encode('utf-8'))
            elif type(value) is bytes:
                value_size = len(value)
            elif value is None or type(value) is int:
                value_size = 8
            elif type(value) is float and math.isfinite(value):
                value_size = 8
            else:
                raise ValueError('采集批次含无效数据库字段')
            if value_size > remaining:
                raise ValueError('采集批次序列化大小超过预算')
            size += value_size
        self.count += 1
        self.size += size


@contextmanager
def database(path, *, initialize, validate, check=None):
    """Yield one schema-owner connection, then verify and publish its full image."""
    path = Path(path)
    if (not path.is_absolute() or path.name not in {'collected.db', 'increment.db'}
            or not callable(initialize) or not callable(validate)
            or check is not None and not callable(check)):
        raise ValueError('采集数据库路径或会话参数无效')
    if not all(hasattr(sqlite3.Connection, name) for name in ('serialize', 'deserialize', 'setlimit')):
        raise ValueError('当前 SQLite 不支持安全采集存储')
    connection = None
    deadline, steps = time.monotonic() + 15, [0]

    def ready():
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise ValueError('采集数据库操作超过时间预算')

    def progress():
        try:
            ready()
            steps[0] += 1000
            return int(steps[0] > 5_000_000)
        except Exception:
            return 1

    from . import dolt_runtime as _dolt_rt
    _dolt_entry = _dolt_rt.get_entry_for_path(path) if _dolt_rt.enabled() else None
    if _dolt_entry is not None:
        try:
            connection = sqlite3.connect(str(path), timeout=0)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024**2)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
            connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
            connection.set_progress_handler(progress, 1000)
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA temp_store=MEMORY')
            connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in {
                sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_CREATE_VTABLE,
                sqlite3.SQLITE_DROP_VTABLE} else sqlite3.SQLITE_OK)
            ready()
            initialize(connection)
            connection.commit()
            validate(connection)
            ready()
            yield connection
            connection.commit()
            ready()
            validate(connection)
        finally:
            if connection is not None:
                connection.close()
        return

    try:
        with recording_directory(path.parent, write=True) as owner:
            def inspect():
                ready()
                names = owner.names(4096)
                folded = {name.casefold() for name in names}
                if any((path.name + suffix).casefold() in folded
                       for suffix in ('-wal', '-shm', '-journal')):
                    raise ValueError('采集数据库存在活动或待恢复日志，请稍后重试')
                backups = [name for name in names if name.startswith(path.name + '.fmjj-recovery-')
                           and name.endswith('.bak')]
                if len(backups) >= MAX_BACKUPS:
                    raise ValueError('采集数据库恢复备份达到数量预算，请先人工核对')
                size = sum(owner.snapshot(name)['size'] for name in backups)
                if size > MAX_BACKUP_BYTES:
                    raise ValueError('采集数据库恢复备份超过大小预算')
                return size

            backups = inspect()
            snapshot = owner.snapshot(path.name, missing_ok=True)
            if snapshot is not None and backups + snapshot['size'] > MAX_BACKUP_BYTES:
                raise ValueError('采集数据库恢复备份超过大小预算')
            original = owner.read(path.name, MAX_BYTES, snapshot) if snapshot is not None else None
            if original is not None:
                if (len(original) < 100 or not original.startswith(b'SQLite format 3\0')
                        or original[18:20] not in (b'\1\1', b'\2\2')):
                    raise ValueError('采集数据库格式无效，原文件保留')
                page = int.from_bytes(original[16:18], 'big')
                page = 65536 if page == 1 else page
                if not 512 <= page <= 65536 or page & (page - 1) or len(original) % page:
                    raise ValueError('采集数据库分页结构无效，原文件保留')
            ready()
            connection = sqlite3.connect(':memory:', timeout=0)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * 1024**2)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
            connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 256)
            connection.set_progress_handler(progress, 1000)
            if original is not None:
                # deserialize's memory-file backend does not enforce the pager's
                # max_page_count during growth. Copy its already bounded image
                # into a regular in-memory pager before allowing owner writes.
                image = sqlite3.connect(':memory:', timeout=0)
                try:
                    image.deserialize(original[:18] + b'\1\1' + original[20:])
                    image.backup(connection, pages=64, progress=lambda *_: ready(), sleep=0)
                finally:
                    image.close()
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA temp_store=MEMORY')
            page = connection.execute('PRAGMA page_size').fetchone()[0]
            if type(page) is not int or not 512 <= page <= 65536 or page & (page - 1):
                raise ValueError('采集数据库分页大小无效')
            pages = MAX_BYTES // page
            if (pages < 1 or connection.execute('PRAGMA page_count').fetchone()[0] > pages
                    or connection.execute(f'PRAGMA max_page_count={pages}').fetchone() != (pages,)):
                raise ValueError('采集数据库分页超过大小预算')
            connection.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in {
                sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_CREATE_VTABLE,
                sqlite3.SQLITE_DROP_VTABLE} else sqlite3.SQLITE_OK)
            if original is None:
                initialize(connection)
                connection.commit()
            validate(connection)
            ready()
            yield connection
            connection.commit()
            ready()
            validate(connection)
            data = connection.serialize()
            if len(data) > MAX_BYTES:
                raise ValueError('采集数据库超过大小预算')
            inspect()
            ready()
            # A duplicate/no-op does not create another recovery copy.
            if data != original:
                receipt = owner.backup_replace(path.name, data, snapshot)
                try:
                    if owner.read(path.name, MAX_BYTES) != data:
                        raise ValueError
                except Exception:
                    raise RecordingPartialError(dict(receipt, verified=False)) from None
    finally:
        if connection is not None:
            connection.close()

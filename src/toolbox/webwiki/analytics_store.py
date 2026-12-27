"""Existing statistics DB owner, native pins and bounded in-memory SQLite.

SQLite never opens a source pathname. Nonempty WAL/journal is an explicit busy
result. Writes publish one checked DB image through the existing native owner;
up to 16 recent recovery copies stay beside the database, and before a write
needs room the oldest app-owned copies are removed by identity inside the
locked folder. This is not an atomic swap.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, closing
import ctypes
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from toolbox import config_manager
from toolbox.convert_cache_store import config_readonly_session_probe, _decode
from toolbox.native_media_directory import locked_directory
from toolbox.recording_file_store import recording_directory, RecordingPartialError

DB_NAME = '访问统计.db'
MAX_DB = 16 * 1024**2
MAX_ROWS = 20000
MAX_RECOVERIES = 16
_RECOVERY_NAME = re.compile(re.escape(DB_NAME) + r'\.fmjj-recovery-[0-9a-f]{32}\.bak\Z')


class AnalyticsStoreError(ValueError):
    def __init__(self, message='统计历史暂时无法安全读取', *, code='storage', unknown=False):
        super().__init__(message)
        self.code, self.unknown = code, unknown


@contextmanager
def configuration():
    @contextmanager
    def probe(directory, *, require_writable):
        with config_readonly_session_probe(directory, require_writable=require_writable) as document:
            yield None if document is None else (document, Path(directory))
    with ExitStack() as stack:
        try:
            document, directory = stack.enter_context(config_manager.open_config_readonly_snapshot(probe))
            convert = config_manager._merge_convert_document(document)
            export = document.get('export_dir') or str(config_manager.get_app_root()/'download')
            if type(export) is not str: raise ValueError
            from toolbox.convert_cache_store import _local_path
            _local_path(export)
            digest = hashlib.sha256(json.dumps(document, ensure_ascii=False, sort_keys=True,
                allow_nan=False, separators=(',', ':')).encode()).hexdigest()
        except Exception:
            raise AnalyticsStoreError('统计设置暂时无法安全读取', code='configuration') from None
        yield {'config':directory,'export':Path(export),'convert':convert,'revision':digest}


def read_secret(context):
    """Read the existing owner file only; no migration, mkdir or write probe."""
    try:
        with locked_directory(context['config']) as directory:
            try:
                with directory.file('webwiki_analytics.json') as stream:
                    raw = stream.read(65537)
            except FileNotFoundError: return ''
        if len(raw) > 65536: raise ValueError
        value = _decode(raw, cache=False)
        password = value.get('password')
        if type(password) is not str or len(password) > 4096: raise ValueError
        return password
    except Exception:
        raise AnalyticsStoreError('已存访问凭据暂时无法安全读取', code='credential') from None


def _layout(connection):
    def normalized(sql):
        parts = re.split(r"('(?:''|[^'])*')", sql)
        for index in range(0, len(parts), 2):
            item = re.sub(r'\bIF\s+NOT\s+EXISTS\b', '', parts[index], flags=re.I)
            parts[index] = re.sub(r'[\s"`\[\]]+', '', item).lower()
        return ''.join(parts).rstrip(';')
    rows = connection.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema').fetchall()
    if len(rows) > 8: raise AnalyticsStoreError('统计历史结构不受支持', code='schema')
    return {(kind,name):(table,normalized(sql) if sql is not None else None)
            for kind,name,table,sql in rows}


def _validate(connection, schema):
    if connection.execute('PRAGMA user_version').fetchone() != (0,):
        raise AnalyticsStoreError('统计历史版本不受支持', code='schema')
    with closing(sqlite3.connect(':memory:')) as expected:
        for statement in schema: expected.execute(statement)
        expected_layout = _layout(expected)
    if _layout(connection) != expected_layout:
        raise AnalyticsStoreError('统计历史结构不受支持，已有数据保留', code='schema')
    if connection.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
        raise AnalyticsStoreError('统计历史未通过完整性检查', code='schema')
    if connection.execute('SELECT count(*) FROM snapshots').fetchone()[0] > MAX_ROWS:
        raise AnalyticsStoreError('统计历史超过读取预算', code='limited')
    if connection.execute('SELECT count(*) FROM fetch_log').fetchone()[0] > 300:
        raise AnalyticsStoreError('统计日志超过读取预算', code='limited')
    # Validate fixed metadata without loading arbitrary historical payloads.
    rows = connection.execute('SELECT stat_date,scope,generated_at,visitors,sessions,'
                              'pageviews,online,fetched_at,typeof(payload),length(CAST(payload AS BLOB)) FROM snapshots').fetchall()
    for row in rows:
        day, scope, generated, *rest = row
        try:
            if (type(day) is not str or len(day) != 10 or date.fromisoformat(day).isoformat() != day
                    or scope not in ('human','qualified','all') or type(generated) is not str
                    or len(generated.encode()) > 128 or any(type(n) is not int or not 0<=n<=2**53-1 for n in rest[:4])
                    or type(rest[4]) is not str or len(rest[4].encode()) > 64
                    or rest[5] != 'text' or type(rest[6]) is not int or rest[6] > 1024**2): raise ValueError
        except (TypeError, ValueError, UnicodeError):
            raise AnalyticsStoreError('统计历史内容不受支持，已有数据保留', code='schema') from None


def _recovery_mtime(guard, name):
    with guard.native.opened(name, guard.handle, directory=False) as (_, info, _path):
        return (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)


def _delete_recovery(guard, name):
    native = guard.native
    value = ctypes.c_ubyte(1)
    with native.opened(name, guard.handle, directory=False, delete=True, links=1) as (handle, _, _path):
        if not native.k.SetFileInformationByHandle(handle, 4, ctypes.byref(value), ctypes.sizeof(value)):
            raise OSError('恢复副本无法清理')


def _prune_recoveries(guard, names):
    recoveries = [name for name in names if _RECOVERY_NAME.fullmatch(name)]
    excess = len(recoveries) - (MAX_RECOVERIES - 1)
    if excess <= 0:
        return
    ordered = sorted(recoveries, key=lambda name: (_recovery_mtime(guard, name), name))
    for name in ordered[:excess]:
        _delete_recovery(guard, name)


class Database:
    def __init__(self, connection, owner, guard, snapshot, checks, schema, write):
        self.connection, self.owner, self.guard, self.snapshot = connection, owner, guard, snapshot
        self.checks, self.schema, self.write = checks, schema, write
        self.receipt = None

    def publish(self):
        if not self.write: raise AnalyticsStoreError('统计会话不可写')
        if getattr(self, '_dolt_mode', False):
            self.connection.commit()
            _validate(self.connection, self.schema)
            self.receipt = {'status': 'saved', 'verified': True, 'backend': 'dolt', 'db': 'site_visit_stats'}
            return self.receipt
        self.connection.commit()
        _validate(self.connection, self.schema)
        data = self.connection.serialize()
        if len(data) > MAX_DB: raise AnalyticsStoreError('统计历史超过大小预算', code='limited')
        for name, snapshot in self.checks:
            self.owner.snapshot(name, missing_ok=True, expected=snapshot)
        try:
            try:
                _prune_recoveries(self.guard, self.owner.names(128))
            except Exception:
                raise AnalyticsStoreError('统计恢复副本已达保留上限，请先核对已有历史',code='limited') from None
            self.receipt = self.owner.backup_replace(DB_NAME, data, self.snapshot)
            if (self.owner.read(DB_NAME,MAX_DB) != data
                    or self.owner.hash(DB_NAME,MAX_DB) != hashlib.sha256(data).hexdigest()):
                raise AnalyticsStoreError('统计已写入但核对未完成，请刷新后核对', unknown=True)
            return self.receipt
        except AnalyticsStoreError: raise
        except RecordingPartialError:
            raise AnalyticsStoreError('统计写入结果待核对，请刷新后核对', unknown=True) from None
        except Exception:
            raise AnalyticsStoreError('统计未能完成保存，已有数据保留') from None


@contextmanager
def database(schema, *, context=None, write=False):
    connection = None
    yielded = False
    try:
        with ExitStack() as stack:
            context = context or stack.enter_context(configuration())
            folder = context['export']/'站点监控数据'
            from toolbox import dolt_runtime as _dolt_rt
            _entry = _dolt_rt.get_entry_for_path(folder / DB_NAME) if _dolt_rt.enabled() else None
            if _entry is not None:
                connection = sqlite3.connect(str(folder / DB_NAME), timeout=0)
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024**2+8192)
                connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 16384)
                connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
                connection.execute('PRAGMA trusted_schema=OFF')
                connection.execute('PRAGMA temp_store=MEMORY')
                connection.execute('PRAGMA max_page_count=32768')
                _validate(connection, schema)
                if not write:
                    connection.execute('PRAGMA query_only=ON')
                session = Database(connection, None, None, None, [], schema, write)
                session._dolt_mode = True
                yielded = True
                yield session
                return
            stack.enter_context(locked_directory(context['export'], create=write))
            folder_guard = stack.enter_context(locked_directory(folder, create=write))
            owner = stack.enter_context(recording_directory(folder, write=write))
            owner.names(128)
            snapshot = owner.snapshot(DB_NAME, missing_ok=True)
            checks = []
            for suffix in ('-wal','-shm','-journal'):
                name = DB_NAME+suffix
                item = owner.snapshot(name, missing_ok=True)
                if item is not None and (item['size'] > 1024**2 or suffix != '-shm' and item['size']):
                    raise AnalyticsStoreError('统计历史正在使用或尚有未保存日志，请稍后重试', code='busy')
                checks.append((name,item))
            if snapshot is None and not write:
                yielded = True
                yield None
                return
            raw = owner.read(DB_NAME,MAX_DB) if snapshot is not None else None
            snapshot = owner.snapshot(DB_NAME) if snapshot is not None else None
            connection = sqlite3.connect(':memory:', timeout=0)
            if not callable(getattr(connection,'deserialize',None)) or not callable(getattr(connection,'serialize',None)):
                raise AnalyticsStoreError('当前环境不支持安全读取统计历史')
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024**2+8192)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,16384)
            connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED,0)
            if raw is not None:
                if len(raw)<100 or not raw.startswith(b'SQLite format 3\0') or raw[18:20] not in (b'\1\1',b'\2\2'):
                    raise AnalyticsStoreError('统计历史格式不受支持',code='schema')
                page = int.from_bytes(raw[16:18],'big')
                page = 65536 if page == 1 else page
                if not 512<=page<=65536 or page & (page-1) or len(raw)%page:
                    raise AnalyticsStoreError('统计历史格式不受支持',code='schema')
                connection.deserialize(raw[:18]+b'\1\1'+raw[20:])
            deadline, steps = time.monotonic()+10, [0]
            def progress():
                steps[0] += 1000
                return int(steps[0]>2_000_000 or time.monotonic()>deadline)
            connection.set_progress_handler(progress,1000)
            connection.execute('PRAGMA trusted_schema=OFF')
            connection.execute('PRAGMA temp_store=MEMORY')
            connection.execute('PRAGMA max_page_count=32768')
            if raw is None:
                for statement in schema: connection.execute(statement)
            _validate(connection,schema)
            if not write: connection.execute('PRAGMA query_only=ON')
            yielded = True
            yield Database(connection,owner,folder_guard,snapshot,checks,schema,write)
    except AnalyticsStoreError: raise
    except FileNotFoundError:
        if yielded: raise
        if write: raise AnalyticsStoreError('统计保存目录不可用') from None
        yield None
    except Exception:
        if yielded: raise
        raise AnalyticsStoreError() from None
    finally:
        if connection is not None: connection.close()

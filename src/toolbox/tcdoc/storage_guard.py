"""腾讯文档本地 owner 的协作写入、已知 schema 与迁移保护。

锁只协调采用本模块的进程；路径检查不是恶意目录下的句柄级隔离。
FULL/fsync 降低异常退出的数据丢失风险，不承诺硬件断电持久性。
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import tempfile
import threading
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache, wraps
from pathlib import Path

from toolbox.durable_io import exclusive_file_lock

CAPTURE_SCHEMA = """
CREATE TABLE IF NOT EXISTS _tcdoc_capture_state (
    doc_key TEXT PRIMARY KEY, generation INTEGER NOT NULL);
"""
MAX_CAPTURE_GENERATION = (1 << 63) - 1
_local = threading.local()


class StorageSchemaError(RuntimeError):
    """不识别的本地库；拒绝建表、迁移与版本回写。"""


class StaleCaptureError(RuntimeError):
    """采集启动后已有更新的采集，旧结果不得发布。"""


class StorageBusyError(RuntimeError):
    """另一个本地流程仍持有库锁；本次未进入受锁保护的操作。"""


def validate_capture_key(value):
    if type(value) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value) is None:
        raise ValueError('文档采集标识无效')
    return value


def validate_capture_generation(value):
    if type(value) is not int or not 1 <= value <= MAX_CAPTURE_GENERATION:
        raise ValueError('采集代次无效')
    return value


def capture_input(*, generation=False):
    """置于文件锁与路径装饰器外，在任何文件副作用前拒绝无效票据输入。"""
    def decorate(function):
        @wraps(function)
        def guarded(*args, **kwargs):
            validate_capture_key(args[0] if args else kwargs.get('doc_key'))
            if generation:
                validate_capture_generation(args[1] if len(args) > 1 else kwargs.get('generation'))
            return function(*args, **kwargs)
        return guarded
    return decorate


def check_active():
    from . import http_api
    scope = http_api._JOB_IDENTITY.get()
    if scope is not None:
        scope.check()


@contextmanager
def effect():
    from . import http_api
    scope = http_api._JOB_IDENTITY.get()
    if scope is None:
        yield
    else:
        with scope.effect():
            yield


def checked_path(path) -> Path:
    value = Path(path).absolute()
    if '..' in Path(path).parts or str(value).startswith(('\\\\', '//')):
        raise ValueError('本地存储路径无效')
    cursor = Path(value.anchor)
    for part in value.parts[1:]:
        cursor /= part
        try:
            info = cursor.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0)
                & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 1024)
                or stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
            raise ValueError('本地存储路径不允许链接')
    return value


def checked_sqlite_path(path) -> Path:
    """连接前检查主库及已存在的 WAL/SHM/journal；不宣称消除路径竞态。"""
    value = checked_path(path)
    for suffix in ('', '-wal', '-shm', '-journal'):
        candidate = checked_path(value.with_name(value.name + suffix))
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('本地数据库及附属文件必须为普通单链接文件')
    return value


def connect(path, *, readonly=False, timeout=10.0):
    """文件型 SQLite 连接的统一入口；拒绝检查与打开后已观察到的异常。"""
    check_active()
    path = checked_sqlite_path(path)
    target = path.as_uri() + '?mode=ro' if readonly else str(path)
    conn = sqlite3.connect(target, uri=readonly, timeout=timeout)
    try:
        checked_sqlite_path(path)
        check_active()
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def workflow_gate(path):
    """按库串行化完整 save→派生产物；同线程的 owner 内部调用可重入。"""
    check_active()
    path = checked_sqlite_path(path)
    key = os.path.normcase(str(path))
    held = getattr(_local, 'held', None)
    if held is None:
        held = _local.held = set()
    from . import http_api
    scope = http_api._JOB_IDENTITY.get()
    if key in held:
        if scope is not None:
            scope.remaining()
        yield
        if scope is not None:
            scope.remaining()
        return
    lock_path = checked_path(path.with_name(path.name + '.workflow.lock'))
    # durable_io 的线程等待与 OS 等待各最多 timeout；总等待合作式限制在 10 秒内。
    timeout = min(5.0, scope.remaining() / 2) if scope is not None else 5.0
    with ExitStack() as locks:
        try:
            locks.enter_context(exclusive_file_lock(lock_path, timeout=timeout))
        except TimeoutError:
            raise StorageBusyError('腾讯文档本地处理正在进行，请稍后重试') from None
        if scope is not None:
            scope.remaining()
        check_active()
        held.add(key)
        try:
            yield
            if scope is not None:
                scope.remaining()
        finally:
            held.remove(key)


def serialized(default_path, position=0):
    def decorate(function):
        @wraps(function)
        def guarded(*args, **kwargs):
            path = kwargs.get('path', args[position] if len(args) > position else None)
            with workflow_gate(path or default_path()):
                return function(*args, **kwargs)
        return guarded
    return decorate


def configure(conn):
    conn.execute('PRAGMA busy_timeout=10000')
    conn.execute('PRAGMA synchronous=FULL')


def commit(conn):
    with effect():
        conn.commit()
    check_active()


def sync_parent(path):
    """POSIX 目录项同步；Windows 由 SQLite/文件 flush 提供可用边界。"""
    if os.name == 'nt':
        return
    descriptor = os.open(str(Path(path).parent), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _normalize(sql):
    # 只规整 SQL 语法空白/标识符，字符串默认值必须逐字保留。
    parts = re.split(r"('(?:''|[^'])*')", str(sql))
    for index in range(0, len(parts), 2):
        value = re.sub(r'\bIF\s+NOT\s+EXISTS\b', '', parts[index], flags=re.I)
        parts[index] = re.sub(r'[\s"\x60\[\]]+', '', value).lower()
    return ''.join(parts).rstrip(';')


def _layout(conn):
    rows = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    return {(row[0], row[1]): (row[2], _normalize(row[3])) for row in rows}


@lru_cache(maxsize=64)
def _template(script):
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript(script)
        return _layout(conn)


def validate_schema(conn, scripts, version, *, optional_scripts=(), meta_version=False):
    """仅接受枚举的历史结构；未知列/表/索引/触发器/版本均先拒绝。"""
    check_active()
    declared = conn.execute('PRAGMA user_version').fetchone()[0]
    if declared not in range(version + 1):
        raise StorageSchemaError('本地数据库版本不受支持，请先升级程序')
    actual = _layout(conn)
    if meta_version and ('table', 'archive_meta') in actual:
        row = conn.execute("SELECT value FROM archive_meta WHERE key='schema_version'").fetchone()
        if row and str(row[0]) not in tuple(str(number) for number in range(1, version + 1)):
            raise StorageSchemaError('正文数据库版本不受支持，请先升级程序')
    optional = [_template(script) for script in optional_scripts]
    for script in scripts:
        expected = dict(_template(script))
        remaining = dict(actual)
        for layout in optional:
            if any(key in remaining for key in layout):
                if any(remaining.get(key) != value for key, value in layout.items()):
                    break
                for key in layout:
                    remaining.pop(key)
        else:
            # 已知索引缺失可修复，但同名索引定义改变、额外索引不可忽略。
            required = {key: value for key, value in expected.items() if key[0] != 'index'}
            if (all(remaining.get(key) == value for key, value in required.items())
                    and all(expected.get(key) == value for key, value in remaining.items())):
                check_active()
                return bool(actual), declared
    raise StorageSchemaError('本地数据库结构不受支持，已停止修改')


def _logical_digest(conn):
    """对同一读快照的结构和逐值内容取摘要，不比较 SQLite 文件页布局。"""
    digest = hashlib.sha256()
    def feed(value):
        if value is None:
            tag, data = b"n", b""
        elif isinstance(value, bytes):
            tag, data = b"b", value
        elif isinstance(value, str):
            tag, data = b"s", value.encode("utf-8")
        elif isinstance(value, int):
            tag, data = b"i", str(value).encode("ascii")
        else:
            tag, data = b"f", float(value).hex().encode("ascii")
        digest.update(tag + len(data).to_bytes(8, "big") + data)
    feed(conn.execute("PRAGMA user_version").fetchone()[0])
    tables = conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' "
        "AND (name NOT LIKE 'sqlite_%' OR name='sqlite_sequence') ORDER BY name").fetchall()
    for name, sql in tables:
        check_active()
        feed(name)
        feed(_normalize(sql))
        quoted = '"' + name.replace('"', '""') + '"'
        columns = [row[1] for row in conn.execute("PRAGMA table_info(" + quoted + ")")]
        order = ','.join('"' + column.replace('"', '""') + '"' for column in columns)
        count = 0
        for row in conn.execute("SELECT * FROM " + quoted + " ORDER BY " + order):
            check_active()
            for value in row:
                feed(value)
            count += 1
        feed(count)
    return digest.hexdigest()


def _backup_snapshot(conn, backup):
    """保留源读快照的自增状态；兼容导出后仍须通过完整摘要校验。"""
    # Dolt 的 backup 会吞掉 progress 的普通异常；原生 SQLite 又忽略
    # 回调返回值。仅在这次调用内跨过该吞异常边界，随后重抛原停止原因。
    class Interrupted(BaseException):
        pass

    def progress(*_):
        try:
            check_active()
        except Exception as exc:
            raise Interrupted() from exc

    check_active()
    try:
        conn.backup(backup, pages=64, progress=progress)
    except Interrupted as exc:
        raise exc.__cause__
    check_active()
    # 兼容层只导出用户表，目标 AUTOINCREMENT 会按现存行重建序列，
    # 丢失源库高水位或空序列。只修临时备份，不改源库，也不放宽摘要。
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
    ).fetchone()
    if present:
        backup.execute('DELETE FROM sqlite_sequence')
        with closing(conn.execute('SELECT name,seq FROM sqlite_sequence')) as cursor:
            while True:
                check_active()
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                backup.executemany('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)', rows)
        check_active()
        backup.commit()
    check_active()


def migration_backup(conn, path, suffix, validate, *, versioned=False):
    """与源库一致才采用；显式允许时为合法历史备份另存新版本。"""
    path = checked_path(path)
    target = checked_path(path.with_name(path.name + suffix))
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    fd = temporary = None
    try:
        source_digest = _logical_digest(conn)
        def backup_digest(candidate):
            with closing(connect(candidate, readonly=True)) as backup:
                backup.execute("BEGIN")
                result = backup.execute('PRAGMA integrity_check').fetchall()
                if result != [('ok',)]:
                    raise StorageSchemaError('迁移备份完整性校验失败')
                present, _ = validate(backup)
                if not present:
                    raise StorageSchemaError('迁移备份没有可验证的数据库结构')
                return _logical_digest(backup)
        def verify(candidate):
            if backup_digest(candidate) != source_digest:
                raise StorageSchemaError('迁移备份与当前数据库内容不一致，已停止修改')
        if target.exists():
            if backup_digest(target) == source_digest:
                return source_digest
            if not versioned:
                raise StorageSchemaError('迁移备份与当前数据库内容不一致，已停止修改')
            # 已通过完整性与已知结构检查的历史备份保持不动。正文库可在
            # 迁移前继续合法变化；为本次源快照单独备份，不覆盖旧恢复点。
            target = checked_path(target.with_name(target.name + '.' + source_digest))
            if target.exists():
                verify(target)
                return source_digest
        fd, temporary = tempfile.mkstemp(prefix=target.name + '.', suffix='.tmp', dir=target.parent)
        os.close(fd)
        fd = None
        with closing(connect(temporary)) as backup:
            configure(backup)
            _backup_snapshot(conn, backup)
        verify(temporary)
        with open(temporary, 'r+b') as stream:
            os.fsync(stream.fileno())
        check_active()
        try:
            with effect():
                checked_path(target)
                if os.name == 'nt':
                    os.rename(temporary, target)
                else:
                    os.link(temporary, target)
                    os.unlink(temporary)
                sync_parent(target)
        except FileExistsError:
            verify(target)
        check_active()
        return source_digest
    finally:
        if fd is not None:
            os.close(fd)
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
        if started:
            conn.rollback()


def initialize(conn, path, schema, *, version, legacy=(), current_variants=(), optional=(),
               suffix='.pre-sec17-history-storage.bak', migrate=None, meta_version=False,
               versioned_backup=False):
    """识别→验证备份→单事务迁移；失败回滚 DDL、数据与版本。"""
    scripts = (schema, *current_variants, *legacy, '')
    validate = lambda source: validate_schema(source, scripts, version,
        optional_scripts=optional, meta_version=meta_version)
    present, declared = validate(conn)
    actual = _layout(conn)
    current_match = any(all(actual.get(k) == v for k, v in _template(script).items())
                        for script in (schema, *current_variants))
    needs_backup = present and (declared == 0 or not current_match)
    backup_digest = migration_backup(conn, path, suffix, validate,
        versioned=versioned_backup) if needs_backup else None
    conn.execute('PRAGMA journal_mode=WAL')
    configure(conn)
    conn.execute('BEGIN IMMEDIATE')
    try:
        validate(conn)
        if backup_digest is not None and _logical_digest(conn) != backup_digest:
            raise StorageSchemaError("数据库在备份后发生变化，已停止迁移")
        for statement in schema.split(';'):
            if statement.strip():
                check_active()
                conn.execute(statement.strip())
        if migrate is not None:
            migrate(conn)
        conn.execute('PRAGMA user_version=' + str(int(version)))
        if meta_version:
            conn.execute("INSERT OR REPLACE INTO archive_meta VALUES ('schema_version',?)", (str(version),))
        validate_schema(conn, (schema, *current_variants), version, optional_scripts=optional, meta_version=meta_version)
        commit(conn)
    except BaseException:
        conn.rollback()
        raise


def issue_ticket(conn, doc_key):
    doc_key = validate_capture_key(doc_key)
    row = conn.execute('SELECT generation FROM _tcdoc_capture_state WHERE doc_key=?',
                       (doc_key,)).fetchone()
    previous = validate_capture_generation(row[0]) if row else 0
    if previous == MAX_CAPTURE_GENERATION:
        raise ValueError('采集代次已达上限')
    value = previous + 1
    conn.execute('INSERT OR REPLACE INTO _tcdoc_capture_state VALUES (?,?)',
                 (doc_key, value))
    return value


def assert_ticket(conn, doc_key, expected):
    if expected is None:
        return
    doc_key = validate_capture_key(doc_key)
    validate_capture_generation(expected)
    row = conn.execute('SELECT generation FROM _tcdoc_capture_state WHERE doc_key=?',
                       (doc_key,)).fetchone()
    if row is None or validate_capture_generation(row[0]) != expected:
        raise StaleCaptureError('已有更新的采集开始，旧结果已停止保存，请重试')

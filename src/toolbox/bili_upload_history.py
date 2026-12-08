"""Bounded upload history over the native recording file owner.

SQLite runs only in memory. Main bytes use pinned handles; pending rollback or
WAL sidecars are preserved and cause refusal. No legacy schema is migrated.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from .recording_file_store import recording_directory, RecordingPartialError
from .sidecar_merge import _decode_bounded

MAX_DB = 8 * 1024**2
MAX_ROWS = 10000
MAX_ROW = 256 * 1024
MAX_BACKUPS = 256
MAX_BACKUP_BYTES = 64 * 1024**2
STATES = frozenset({'uploading', 'submitting', 'uncertain', 'published', 'failed', 'uploaded'})
_SCHEMA = 'CREATE TABLE jobs (id TEXT PRIMARY KEY, state TEXT, data TEXT)'


class HistoryError(ValueError):
    pass


class HistoryPartialError(HistoryError):
    def __init__(self, receipt):
        super().__init__('投稿历史发布未能完整核实；恢复备份已保留，请核对后再操作')
        self.receipt = dict(receipt)


def _key(value):
    if type(value) is not str or re.fullmatch('[a-f0-9]{64}', value) is None:
        raise HistoryError('投稿任务标识无效')
    return value


def _data(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
        if type(value) is not dict or len(encoded) > MAX_ROW:
            raise ValueError
        parsed = _decode_bounded(encoded)
        if type(parsed) is not dict:
            raise ValueError
        return encoded.decode('utf-8')
    except Exception:
        raise HistoryError('投稿历史数据无效或超过大小预算') from None


def _decode(value):
    if type(value) is not str:
        raise HistoryError('投稿历史记录结构无效')
    try:
        encoded = value.encode('utf-8')
        if len(encoded) > MAX_ROW:
            raise ValueError
        result = _decode_bounded(encoded)
        if type(result) is not dict:
            raise ValueError
        return result
    except Exception:
        raise HistoryError('投稿历史记录损坏或超过预算，已保留原库') from None


def _schema(db):
    rows = db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    normalize = lambda value: re.sub(r'[\s"\x60\[\]]+', '', str(value)).lower()
    if len(rows) != 1 or rows[0][:2] != ('table', 'jobs') or normalize(rows[0][2]) != normalize(_SCHEMA):
        raise HistoryError('投稿历史数据库结构未知，已保留原库')
    if db.execute('PRAGMA user_version').fetchone()[0] != 0:
        raise HistoryError('投稿历史数据库版本未知，已保留原库')
    if db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] > MAX_ROWS:
        raise HistoryError('投稿历史记录数量超过预算，已保留原库')
    if db.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
        raise HistoryError('投稿历史数据库校验失败，已保留原库')


class UploadHistory:
    def __init__(self, path=None):
        if path is None:
            from .config_manager import get_config_dir_readonly
            path = get_config_dir_readonly() / 'bili_upload.db'
        self.path = str(path)

    @contextmanager
    def connect(self, *, write=True):
        path = Path(self.path)
        if not path.is_absolute() or path.name != 'bili_upload.db':
            raise HistoryError('投稿历史路径无效')
        if not hasattr(sqlite3.Connection, 'deserialize') or not hasattr(sqlite3.Connection, 'serialize'):
            raise HistoryError('当前 SQLite 不支持受保护的投稿历史接口，已停止操作')
        if not write:
            cursor = Path(path.anchor)
            for part in path.parts[1:-1]:
                cursor /= part
                try:info = cursor.lstat()
                except FileNotFoundError:
                    yield None
                    return
                if getattr(info, 'st_file_attributes', 0) & 0x400 or not cursor.is_dir():
                    raise HistoryError('投稿历史父目录不安全')
        db = None
        try:
            with recording_directory(path.parent, write=write) as owner:
                def sidecars_and_budget():
                    names = owner.names(10000)
                    folded = {name.casefold() for name in names}
                    if any((path.name + suffix).casefold() in folded for suffix in ('-wal', '-shm', '-journal')):
                        raise HistoryError('投稿历史含未合并的数据库日志，已保留并停止操作')
                    if write:
                        backups = [name for name in names if name.startswith(path.name + '.fmjj-recovery-') and name.endswith('.bak')]
                        if len(backups) >= MAX_BACKUPS:
                            raise HistoryError('投稿历史恢复备份数量达到预算，请先在全局设置中核对备份')
                        total = sum(owner.snapshot(name)['size'] for name in backups)
                        if total > MAX_BACKUP_BYTES:
                            raise HistoryError('投稿历史恢复备份达到大小预算，已停止写入')
                        return total
                    return 0
                backups = sidecars_and_budget()
                expected = owner.snapshot(path.name, missing_ok=True)
                if expected is None and not write:
                    yield None
                    return
                if expected is not None and (not 0 < expected['size'] <= MAX_DB or write and backups + expected['size'] > MAX_BACKUP_BYTES):
                    raise HistoryError('投稿历史或恢复备份超过大小预算，已保留原库')
                blob = owner.read(path.name, MAX_DB, expected) if expected else None
                if blob is not None:
                    if len(blob) < 100 or blob[:16] != b'SQLite format 3\0' or blob[18:20] != b'\1\1':
                        raise HistoryError('投稿历史格式或日志模式未知，已保留原库')
                    page = int.from_bytes(blob[16:18], 'big');page = 65536 if page == 1 else page
                    if page < 512 or page > 65536 or page & (page - 1) or len(blob) % page:
                        raise HistoryError('投稿历史分页结构无效，已保留原库')
                db = sqlite3.connect(':memory:', timeout=2)
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_DB)
                db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
                deadline = time.monotonic() + 15
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                db.execute('PRAGMA trusted_schema=OFF')
                if blob is not None:
                    db.deserialize(blob)
                db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in {
                    sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_CREATE_VTABLE,
                    sqlite3.SQLITE_DROP_VTABLE} else sqlite3.SQLITE_OK)
                if blob is not None:
                    _schema(db)
                else:
                    db.execute(_SCHEMA)
                    db.commit()
                if not write:
                    db.execute('PRAGMA query_only=ON')
                yield db
                if write:
                    db.commit()
                    _schema(db)
                    encoded = db.serialize()
                    if len(encoded) > MAX_DB:
                        raise HistoryError('投稿历史超过大小预算，已停止发布')
                    sidecars_and_budget()
                    if blob != encoded:
                        owner.backup_replace(path.name, encoded, expected)
        except HistoryError:
            raise
        except RecordingPartialError as exc:
            raise HistoryPartialError(exc.receipt) from None
        except Exception:
            raise HistoryError('无法安全读写投稿历史，已有文件已保留，请核对状态') from None
        finally:
            if db is not None:
                db.close()

    def claim(self, key, data, *, legacy_key=None):
        key = _key(key);encoded = _data(data)
        legacy_key = _key(legacy_key) if legacy_key is not None else None
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if legacy_key is not None and legacy_key != key:
                legacy = db.execute('SELECT state FROM jobs WHERE id=?', (legacy_key,)).fetchone()
                if legacy and legacy[0] != 'failed':
                    raise HistoryError('旧版任务已上传、正在处理或结果不明；已保留防重状态，请核对官方投稿管理')
            row = db.execute('SELECT state,data FROM jobs WHERE id=?', (key,)).fetchone()
            if row and row[0] in {'uploading', 'submitting', 'uncertain', 'published'}:
                raise HistoryError('此任务正在处理、已投稿或结果不明；已拦截重复投稿')
            if row and row[0] not in STATES:
                raise HistoryError('投稿历史状态未知，已停止操作')
            result = _decode(encoded)
            previous = _decode(row[1]) if row else {}
            if row and ('sources' in result or 'sources' in previous) and any(
                    previous.get(field) != result.get(field) for field in ('sources', 'paths', 'account')):
                raise HistoryError('投稿历史的账号或内容快照不一致，已停止复用分片')
            result['videos'] = previous.get('videos', []) if row else []
            db.execute('INSERT OR REPLACE INTO jobs VALUES (?,?,?)', (key, 'uploading', _data(result)))
        return result

    def save(self, key, state, data):
        key = _key(key)
        if type(state) is not str or state not in STATES:
            raise HistoryError('投稿历史状态无效')
        encoded = _data(data)
        with self.connect() as db:
            row = db.execute('SELECT state FROM jobs WHERE id=?', (key,)).fetchone()
            if row is None or row[0] not in STATES:
                raise HistoryError('投稿任务不存在或状态未知')
            if row[0] in {'published', 'uncertain', 'submitting'} and state in {'failed', 'uploading', 'uploaded'}:
                raise HistoryError('此任务已投稿或结果不明，禁止自动清除防重状态')
            db.execute('UPDATE jobs SET state=?,data=? WHERE id=?', (state, encoded, key))

    def release(self, key):
        """人工在官方投稿管理核对没有相同稿件后，解除防重以便重试。

        只有用户显式确认才走这里；自动流程一律不能清除防重状态。
        """
        key = _key(key)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state,data FROM jobs WHERE id=?', (key,)).fetchone()
            if row is None or row[0] not in STATES:
                raise HistoryError('投稿任务不存在或状态未知')
            state = row[0]
            if state == 'published':
                raise HistoryError('该任务已成功投稿，不能解除防重')
            if state == 'failed':
                return state
            data = _decode(row[1])
            data['released_at'] = int(time.time())
            db.execute('UPDATE jobs SET state=?,data=? WHERE id=?',
                       ('failed', _data(data), key))
            return 'failed'

    def recent(self):
        with self.connect(write=False) as db:
            if db is None:
                return []
            result = []
            for key, state, data in db.execute('SELECT id,state,data FROM jobs ORDER BY rowid DESC LIMIT 30'):
                _key(key)
                if state not in STATES:
                    raise HistoryError('投稿历史状态未知，已保留原库')
                result.append((key, state, _decode(data)))
            return result

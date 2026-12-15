"""L5 本机刷题数据唯一写入方。config/quiz/quiz.db，schema 1，不随代码分发。

题库按本地 id 唯一，题目 id 在库内稳定。修改保存为新版本，旧版本与历史关联；
删除进回收区，不清理原件。练习记录为主数据，stats 是交卷时同事务更新的统计。
仅由刷题用例读取；不扫描或迁移外部目录。未知库不接管、不自动重建。
"""
import json
import sqlite3
import stat
import time
from contextlib import contextmanager, closing
from pathlib import Path, PureWindowsPath

from toolbox.config_manager import get_config_dir_readonly


class StoreError(ValueError):
    pass


def local_path(raw, *, file=False):
    path = Path(raw)
    if (not path.is_absolute() or str(path).startswith(('\\\\', '//')) or '..' in path.parts
            or any(':' in p or p.endswith((' ', '.')) or PureWindowsPath(p).is_reserved()
                   for p in path.parts[1:])):
        raise StoreError('路径不安全，请选择本机普通文件或目录')
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise StoreError('路径包含链接，请选择本机原始目录')
        if part == path and file:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise StoreError('文件类型不受支持，请选择本机普通文件')
        elif not stat.S_ISDIR(info.st_mode):
            raise StoreError('目录不可用，请检查保存位置')
    return path


_SCHEMA = (
    'CREATE TABLE banks (id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT DEFAULT "", '
    'favorite INTEGER DEFAULT 0, archived INTEGER DEFAULT 0, recent INTEGER DEFAULT 0, edition INTEGER)',
    'CREATE UNIQUE INDEX active_names ON banks(name COLLATE NOCASE) WHERE archived=0',
    'CREATE TABLE editions (id INTEGER PRIMARY KEY, bank INTEGER REFERENCES banks, data TEXT NOT NULL)',
    'CREATE TABLE sessions (id INTEGER PRIMARY KEY, bank INTEGER REFERENCES banks, '
    'edition INTEGER REFERENCES editions, mode TEXT, started INTEGER, deadline INTEGER, '
    'updated INTEGER, finished INTEGER DEFAULT 0, revision INTEGER DEFAULT 0, data TEXT, summary TEXT)',
    'CREATE INDEX session_index ON sessions(bank,updated DESC)',
    'CREATE TABLE stats (bank INTEGER REFERENCES banks, question INTEGER, attempts INTEGER, '
    'correct INTEGER, wrong INTEGER, PRIMARY KEY(bank,question))',
    'CREATE TABLE preferences (id INTEGER PRIMARY KEY, data TEXT)',
)
_CONFLICT = '内容已在其他窗口更改，请刷新后重试'


def encode(data):
    result = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(result.encode('utf-8')) > 16 * 1024 * 1024:
        raise StoreError('单条记录超过 16 MiB，请拆分题库或缩短答案')
    return result


@contextmanager
def connection(write=False):
    try:
        root = local_path(get_config_dir_readonly() / 'quiz')
        root.mkdir(parents=True, exist_ok=True)
        path = root / 'quiz.db'
        for suffix in ('', '-wal', '-shm', '-journal'):
            local_path(str(path) + suffix, file=True)
        with closing(sqlite3.connect(path, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA foreign_keys=ON')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1) or (not version and db.execute('SELECT 1 FROM sqlite_master').fetchone()):
                raise StoreError('刷题数据版本不兼容，请核对数据来源')
            if not version:
                if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                    raise StoreError('本机存储不支持安全写入，请更换存储位置')
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if not db.execute('PRAGMA user_version').fetchone()[0]:
                        for sql in _SCHEMA:
                            db.execute(sql)
                        db.execute('PRAGMA user_version=1')
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
    except sqlite3.IntegrityError as exc:
        if getattr(exc, 'sqlite_errorname', '') == 'SQLITE_CONSTRAINT_UNIQUE':
            raise StoreError('题库名称已存在，请换一个名称后重试') from None
        raise StoreError('数据写入未完成，请刷新后重试') from None
    except (sqlite3.Error, OSError, OverflowError):
        raise StoreError('刷题数据读写失败，请检查磁盘空间和目录权限后重试') from None


def catalog(archived=False):
    with connection() as db:
        return [dict(row) for row in db.execute(
            'SELECT * FROM banks WHERE archived=? ORDER BY favorite DESC,recent DESC,id DESC', (int(archived),))]


def read_bank(bank):
    with connection() as db:
        row = db.execute('SELECT b.*,e.data FROM banks b JOIN editions e ON b.edition=e.id '
                         'AND e.bank=b.id WHERE b.id=? AND b.archived=0', (bank,)).fetchone()
        if not row:
            raise StoreError('题库不存在，请刷新列表')
        stats = {r['question']: dict(r) for r in db.execute('SELECT * FROM stats WHERE bank=?', (bank,))}
        pending = db.execute('SELECT id FROM sessions WHERE bank=? AND finished=0 '
                             'ORDER BY updated DESC,id DESC LIMIT 1', (bank,)).fetchone()
        return dict(row, pending=pending[0] if pending else None), stats


def save_edition(bank, previous, data, name=''):
    payload = encode(data)
    with connection(True) as db:
        if bank is None:
            bank = db.execute('INSERT INTO banks(name) VALUES(?)', (name,)).lastrowid
        edition = db.execute('INSERT INTO editions(bank,data) VALUES(?,?)', (bank, payload)).lastrowid
        if not db.execute('UPDATE banks SET edition=? WHERE id=? AND edition IS ? AND archived=0',
                          (edition, bank, previous)).rowcount:
            raise StoreError(_CONFLICT)
        return bank, edition


def change_bank(bank, field, value):
    if field not in ('name', 'favorite', 'archived', 'category', 'recent'):
        raise StoreError('不支持此项修改')
    with connection(True) as db:
        if not db.execute(f'UPDATE banks SET {field}=? WHERE id=?', (value, bank)).rowcount:
            raise StoreError(_CONFLICT)


def clear_wrong(bank):
    with connection(True) as db:
        db.execute('UPDATE stats SET wrong=0 WHERE bank=?', (bank,))


def save_keys(keys):
    with connection(True) as db:
        db.execute('INSERT OR REPLACE INTO preferences VALUES (1,?)', (encode(keys),))


def read_keys():
    with connection() as db:
        row = db.execute('SELECT data FROM preferences WHERE id=1').fetchone()
        try:
            return json.loads(row[0]) if row else None
        except (ValueError, TypeError, RecursionError):
            raise StoreError('快捷键数据不完整，请重新设置') from None


def begin(bank, edition, mode, started, deadline, data):
    with connection(True) as db:
        if not db.execute('UPDATE banks SET recent=? WHERE id=? AND edition=? AND archived=0',
                          (time.time_ns(), bank, edition)).rowcount:
            raise StoreError(_CONFLICT)
        return db.execute('INSERT INTO sessions(bank,edition,mode,started,deadline,updated,data) '
                          'VALUES(?,?,?,?,?,?,?)', (bank, edition, mode, started, deadline,
                                                    started, encode(data))).lastrowid


def save_progress(sid, bank, edition, revision, data, finished=0, summary=None, marks=()):
    with connection(True) as db:
        if not db.execute('UPDATE sessions SET data=?,updated=?,finished=?,summary=?,revision=revision+1 '
                          'WHERE id=? AND bank=? AND edition=? AND revision=? AND finished=0',
                          (encode(data), int(time.time()), finished, encode(summary),
                           sid, bank, edition, revision)).rowcount:
            raise StoreError(_CONFLICT)
        if finished:
            db.executemany('INSERT INTO stats VALUES(?,?,1,?,?) ON CONFLICT(bank,question) DO UPDATE SET '
                           'attempts=attempts+1,correct=correct+excluded.correct,'
                           'wrong=CASE WHEN excluded.correct THEN 0 ELSE wrong+1 END',
                           ((bank, qid, int(ok), int(not ok)) for qid, ok in marks))


def read_session(sid):
    with connection() as db:
        row = db.execute('SELECT s.*,b.name,e.data AS questions FROM sessions s '
                         'JOIN banks b ON b.id=s.bank JOIN editions e ON e.id=s.edition AND e.bank=b.id '
                         'WHERE s.id=? AND b.archived=0', (sid,)).fetchone()
        if not row:
            raise StoreError('练习不存在，请检查题库是否在回收区')
        return dict(row)


def records(bank=None):
    # 历史列表只读取摘要和定位字段，题目快照在恢复时才读取。
    with connection() as db:
        rows = db.execute("""
            SELECT s.id,b.name,s.bank,s.mode,s.started,s.updated,s.finished,s.summary,s.revision,
                   json_array_length(s.data,'$.order') AS total,
                   json_extract(s.data,'$.index') AS position,
                   json_extract(s.data,'$.status') AS status,
                   json_extract(s.data,'$.subset_id') AS subset_id,
                   json_extract(s.data,'$.subset_name') AS subset_name,
                   CASE WHEN s.summary IS NULL OR s.summary='null' THEN
                     (SELECT count(*) FROM json_each(s.data,'$.answers')) END AS answered
            FROM sessions s JOIN banks b ON b.id=s.bank
            WHERE b.archived=0 AND (? IS NULL OR s.bank=?)
            ORDER BY s.updated DESC, s.id DESC
        """, (bank, bank))
        return [dict(row) for row in rows]


def delete_record(sid, revision):
    with connection(True) as db:
        if not db.execute('DELETE FROM sessions WHERE id=? AND revision=?', (sid, revision)).rowcount:
            raise StoreError(_CONFLICT)


def regroup(old, new):
    with connection(True) as db:
        return db.execute('UPDATE banks SET category=? WHERE category=? AND archived=0', (new, old)).rowcount

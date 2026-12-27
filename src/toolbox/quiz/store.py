"""L5 本机刷题数据唯一写入方。config/quiz/quiz.db，schema 2，不随代码分发。

题目、选项、标签、子集、练习进度与作答都按行存入关系表，不再把整库塞进 JSON
大字段。题库按本地 id 唯一，题目 id 在库内稳定；每次编辑生成新的 editions
版本，旧版本仍供历史记录回看。删除进回收区，不清理原件。仅由刷题用例读取；
不扫描或迁移外部目录，未知版本不接管、不自动重建。schema 1 首次打开时自动
备份并升级为 schema 2。
"""
import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager, closing
from pathlib import Path, PureWindowsPath

from toolbox.config_manager import get_config_dir_readonly


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


class StoreError(ValueError):
    pass


def local_path(raw, *, file=False):
    path = Path(raw)
    if (not path.is_absolute() or str(path).startswith(('\\\\', '//')) or '..' in path.parts
            or any(':' in p or p.endswith((' ', '.')) or _is_reserved(p)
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
    'CREATE TABLE banks (id INTEGER PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT "", '
    'favorite INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, '
    'recent INTEGER NOT NULL DEFAULT 0, edition INTEGER)',
    'CREATE UNIQUE INDEX active_names ON banks(name COLLATE NOCASE) WHERE archived=0',
    'CREATE TABLE editions (id INTEGER PRIMARY KEY, bank INTEGER NOT NULL REFERENCES banks(id), '
    'created_at INTEGER NOT NULL, next_id INTEGER NOT NULL, source_file TEXT, source_hash TEXT NOT NULL DEFAULT "")',
    'CREATE TABLE questions (edition INTEGER NOT NULL REFERENCES editions(id), '
    'question_id INTEGER NOT NULL, position INTEGER NOT NULL, question_type TEXT NOT NULL, '
    'content TEXT NOT NULL, answer TEXT NOT NULL DEFAULT "", explanation TEXT NOT NULL DEFAULT "", '
    'match_mode TEXT NOT NULL DEFAULT "exact", fuzzy_threshold REAL NOT NULL DEFAULT 0.8, '
    'score INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(edition, question_id))',
    'CREATE UNIQUE INDEX question_position ON questions(edition, position)',
    'CREATE TABLE question_options (edition INTEGER NOT NULL, question_id INTEGER NOT NULL, '
    'position INTEGER NOT NULL, label TEXT NOT NULL, content TEXT NOT NULL, '
    'PRIMARY KEY(edition, question_id, position), '
    'FOREIGN KEY(edition, question_id) REFERENCES questions(edition, question_id))',
    'CREATE TABLE question_tags (edition INTEGER NOT NULL, question_id INTEGER NOT NULL, '
    'position INTEGER NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(edition, question_id, position), '
    'FOREIGN KEY(edition, question_id) REFERENCES questions(edition, question_id))',
    'CREATE TABLE subsets (edition INTEGER NOT NULL REFERENCES editions(id), name TEXT NOT NULL, '
    'position INTEGER NOT NULL, subset_id TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT "", '
    'last_practiced_at TEXT NOT NULL DEFAULT "", PRIMARY KEY(edition, name))',
    'CREATE TABLE subset_questions (edition INTEGER NOT NULL, subset_name TEXT NOT NULL, '
    'position INTEGER NOT NULL, question_id INTEGER NOT NULL, PRIMARY KEY(edition, subset_name, position), '
    'FOREIGN KEY(edition, subset_name) REFERENCES subsets(edition, name), '
    'FOREIGN KEY(edition, question_id) REFERENCES questions(edition, question_id))',
    'CREATE TABLE sessions (id INTEGER PRIMARY KEY, bank INTEGER NOT NULL REFERENCES banks(id), '
    'edition INTEGER NOT NULL REFERENCES editions(id), mode TEXT NOT NULL, practice_mode TEXT NOT NULL DEFAULT "", '
    'sort_mode TEXT NOT NULL DEFAULT "", started INTEGER NOT NULL, deadline INTEGER NOT NULL DEFAULT 0, '
    'updated INTEGER NOT NULL, finished INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0, '
    'position INTEGER NOT NULL DEFAULT 0, score_cap INTEGER NOT NULL DEFAULT 100, '
    'timer_seconds INTEGER NOT NULL DEFAULT 0, subset_id TEXT NOT NULL DEFAULT "", '
    'subset_name TEXT NOT NULL DEFAULT "", status TEXT NOT NULL DEFAULT "", '
    'exam_student TEXT NOT NULL DEFAULT "", exam_class TEXT NOT NULL DEFAULT "", '
    'exam_grade TEXT NOT NULL DEFAULT "", exam_school TEXT NOT NULL DEFAULT "", '
    'summary_total INTEGER, summary_answered INTEGER, summary_correct INTEGER, '
    'summary_accuracy REAL, summary_total_score INTEGER, summary_earned_score INTEGER, '
    'summary_score_rate REAL)',
    'CREATE INDEX session_index ON sessions(bank, updated DESC)',
    'CREATE TABLE session_questions (session INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, '
    'position INTEGER NOT NULL, question_id INTEGER NOT NULL, PRIMARY KEY(session, position))',
    'CREATE TABLE session_answers (session INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, '
    'question_id INTEGER NOT NULL, answer TEXT NOT NULL, PRIMARY KEY(session, question_id))',
    'CREATE TABLE stats (bank INTEGER NOT NULL REFERENCES banks(id), question INTEGER NOT NULL, '
    'attempts INTEGER NOT NULL DEFAULT 1, correct INTEGER NOT NULL DEFAULT 0, wrong INTEGER NOT NULL DEFAULT 0, '
    'PRIMARY KEY(bank, question))',
    'CREATE TABLE shortcuts (action TEXT PRIMARY KEY, sequence TEXT NOT NULL)',
)
_CONFLICT = '内容已在其他窗口更改，请刷新后重试'
_SUMMARY_COLUMNS = ('summary_total', 'summary_answered', 'summary_correct', 'summary_accuracy',
                    'summary_total_score', 'summary_earned_score', 'summary_score_rate')


def _summary_values(summary):
    if summary is None:
        return (None,) * 7
    if not isinstance(summary, dict):
        raise StoreError('练习摘要格式不正确')
    return (summary.get('total'), summary.get('answered'), summary.get('correct'),
            summary.get('accuracy'), summary.get('total_score'), summary.get('earned_score'),
            summary.get('score_rate'))


def _session_fields(data):
    if not isinstance(data, dict):
        raise StoreError('练习进度格式不正确')
    info = data.get('student') or {}
    if isinstance(info, (list, tuple)):
        info = dict(zip(('student', 'class', 'grade', 'school'), info))
    if not isinstance(info, dict):
        raise StoreError('考试信息格式不正确')

    def exam_value(key):
        value = info.get(key, '')
        return '' if value is None else str(value)

    return {
        'position': int(data.get('index') or 0),
        'score_cap': int(data.get('cap') or 100),
        'timer_seconds': int(data.get('timer_seconds') or 0),
        'practice_mode': str(data.get('practice_mode') or ''),
        'sort_mode': str(data.get('sort_mode') or ''),
        'subset_id': str(data.get('subset_id') or ''),
        'subset_name': str(data.get('subset_name') or ''),
        'status': str(data.get('status') or ''),
        'exam_student': exam_value('student'),
        'exam_class': exam_value('class'),
        'exam_grade': exam_value('grade'),
        'exam_school': exam_value('school'),
    }


def _insert_session_rows(db, sid, data):
    order = data.get('order') or []
    if not isinstance(order, list):
        raise StoreError('练习题目顺序格式不正确')
    db.executemany('INSERT INTO session_questions(session, position, question_id) VALUES(?,?,?)',
                   ((sid, index, int(qid)) for index, qid in enumerate(order, 1)))
    answers = data.get('answers') or {}
    if not isinstance(answers, dict):
        raise StoreError('练习作答格式不正确')
    db.executemany('INSERT INTO session_answers(session, question_id, answer) VALUES(?,?,?)',
                   ((sid, int(qid), str(answer)) for qid, answer in answers.items()))


def _edition_snapshot(db, edition):
    """把某个题库版本还原为内存模型使用的字典（只读查询）。"""
    erow = db.execute('SELECT next_id, source_file, source_hash FROM editions WHERE id=?',
                      (edition,)).fetchone()
    if erow is None:
        raise StoreError('题库版本不存在，请检查本机数据')
    option_rows = db.execute(
        'SELECT question_id, content FROM question_options WHERE edition=? '
        'ORDER BY question_id, position', (edition,)).fetchall()
    options = {}
    for row in option_rows:
        options.setdefault(row['question_id'], []).append(row['content'])
    tag_rows = db.execute(
        'SELECT question_id, tag FROM question_tags WHERE edition=? '
        'ORDER BY question_id, position', (edition,)).fetchall()
    tags = {}
    for row in tag_rows:
        tags.setdefault(row['question_id'], []).append(row['tag'])
    questions = []
    for row in db.execute(
            'SELECT question_id, question_type, content, answer, explanation, match_mode, '
            'fuzzy_threshold, score FROM questions WHERE edition=? ORDER BY position', (edition,)):
        qid = row['question_id']
        questions.append({
            'id': qid, 'question_type': row['question_type'], 'content': row['content'],
            'options': options.get(qid, []), 'answer': row['answer'],
            'explanation': row['explanation'], 'score': row['score'],
            'match_mode': row['match_mode'], 'fuzzy_threshold': row['fuzzy_threshold'],
            'tags': tags.get(qid, []),
        })
    groups, meta = {}, {}
    for row in db.execute(
            'SELECT name, subset_id, created_at, last_practiced_at FROM subsets '
            'WHERE edition=? ORDER BY position', (edition,)):
        name = row['name']
        groups[name] = []
        item = {'id': row['subset_id'], 'created_at': row['created_at']}
        if row['last_practiced_at']:
            item['last'] = row['last_practiced_at']
        meta[name] = item
    for row in db.execute(
            'SELECT subset_name, question_id FROM subset_questions WHERE edition=? '
            'ORDER BY subset_name, position', (edition,)):
        if row['subset_name'] in groups:
            groups[row['subset_name']].append(row['question_id'])
    return {
        'questions': questions, 'groups': groups, 'subset_meta': meta,
        'next_id': erow['next_id'], 'source_file': erow['source_file'],
        'source_hash': erow['source_hash'],
    }


def _write_edition_rows(db, edition, data):
    questions = data.get('questions') or []
    if not isinstance(questions, list):
        raise StoreError('题库数据不完整，请检查后重试')
    q_rows, opt_rows, tag_rows = [], [], []
    for position, item in enumerate(questions, 1):
        qid = int(item['id'])
        q_rows.append((edition, qid, position, item['question_type'], item['content'],
                       item.get('answer', '') or '', item.get('explanation', '') or '',
                       item.get('match_mode', 'exact') or 'exact',
                       float(item.get('fuzzy_threshold', 0.8)), int(item.get('score', 0) or 0)))
        options = item.get('options') or []
        for option_index, option in enumerate(options[:8], 1):
            opt_rows.append((edition, qid, option_index, chr(64 + option_index), str(option)))
        for tag_index, tag in enumerate(item.get('tags') or [], 1):
            tag_rows.append((edition, qid, tag_index, str(tag)))
    db.executemany('INSERT INTO questions(edition, question_id, position, question_type, content, '
                   'answer, explanation, match_mode, fuzzy_threshold, score) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   q_rows)
    db.executemany('INSERT INTO question_options(edition, question_id, position, label, content) '
                   'VALUES(?,?,?,?,?)', opt_rows)
    db.executemany('INSERT INTO question_tags(edition, question_id, position, tag) VALUES(?,?,?,?)',
                   tag_rows)
    subset_rows, subset_item_rows = [], []
    groups = data.get('groups') or {}
    meta = data.get('subset_meta') or {}
    if not isinstance(groups, dict):
        raise StoreError('题组数据格式不正确')
    for position, (name, ids) in enumerate(groups.items(), 1):
        item = meta.get(name) or {}
        subset_rows.append((edition, str(name), position, str(item.get('id') or uuid.uuid4().hex),
                            str(item.get('created_at') or ''), str(item.get('last') or '')))
        for qindex, qid in enumerate(ids or [], 1):
            subset_item_rows.append((edition, str(name), qindex, int(qid)))
    db.executemany('INSERT INTO subsets(edition, name, position, subset_id, created_at, '
                   'last_practiced_at) VALUES(?,?,?,?,?,?)', subset_rows)
    db.executemany('INSERT INTO subset_questions(edition, subset_name, position, question_id) '
                   'VALUES(?,?,?,?)', subset_item_rows)


def _backup_legacy(db, path):
    candidate = path.with_name('quiz.v1.bak')
    index = 2
    while candidate.exists():
        candidate = path.with_name(f'quiz.v1.{index}.bak')
        index += 1
    local_path(candidate, file=True)
    try:
        target = sqlite3.connect(candidate)
        try:
            db.backup(target)
        finally:
            target.close()
    except (sqlite3.Error, OSError):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass
        raise StoreError('无法备份旧版刷题数据，已停止格式升级') from None
    return candidate


def _migrate_v1(db, path):
    """schema 1 整库备份后升级为按表存储的 schema 2；失败保持原库不变。"""
    try:
        old_banks = [dict(r) for r in db.execute('SELECT * FROM banks')]
        old_editions = [dict(r) for r in db.execute('SELECT * FROM editions')]
        old_sessions = [dict(r) for r in db.execute('SELECT * FROM sessions')]
        old_stats = [dict(r) for r in db.execute('SELECT * FROM stats')]
        pref = db.execute('SELECT data FROM preferences WHERE id=1').fetchone()
    except sqlite3.Error:
        raise StoreError('旧版刷题数据不完整，未完成格式升级') from None

    converted_editions, converted_sessions, shortcuts = [], [], []
    try:
        for row in old_editions:
            data = json.loads(row['data'])
            if not isinstance(data, dict) or not isinstance(data.get('questions'), list):
                raise ValueError
            converted_editions.append((row, data))
        for row in old_sessions:
            data = json.loads(row['data'])
            if not isinstance(data, dict) or not isinstance(data.get('order'), list):
                raise ValueError
            summary = json.loads(row['summary']) if row['summary'] not in (None, '', 'null') else None
            if summary is not None and not isinstance(summary, dict):
                raise ValueError
            converted_sessions.append((row, data, summary))
        if pref is not None:
            keys = json.loads(pref[0])
            if isinstance(keys, dict) and all(isinstance(k, str) and isinstance(v, str)
                                               for k, v in keys.items()):
                shortcuts = list(keys.items())
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise StoreError('旧版刷题数据不完整，未完成格式升级') from None

    _backup_legacy(db, path)
    now = int(time.time())
    try:
        db.execute('BEGIN IMMEDIATE')
        for table in ('stats', 'sessions', 'editions', 'banks', 'preferences'):
            db.execute(f'DROP TABLE {table}')
        for sql in _SCHEMA:
            db.execute(sql)
        db.executemany('INSERT INTO banks(id, name, category, favorite, archived, recent, edition) '
                       'VALUES(?,?,?,?,?,?,?)',
                       [(r['id'], r['name'], r['category'] or '', int(r['favorite'] or 0),
                         int(r['archived'] or 0), int(r['recent'] or 0), r['edition'])
                        for r in old_banks])
        for row, data in converted_editions:
            question_ids = [int(q['id']) for q in data['questions']]
            next_id = int(data.get('next_id') or (max(question_ids, default=0) + 1))
            db.execute('INSERT INTO editions(id, bank, created_at, next_id, source_file, source_hash) '
                       'VALUES(?,?,?,?,?,?)',
                       (row['id'], row['bank'], now, next_id, data.get('source_file'),
                        data.get('source_hash') or ''))
            _write_edition_rows(db, row['id'], data)
        db.executemany('INSERT INTO stats(bank, question, attempts, correct, wrong) VALUES(?,?,?,?,?)',
                       [(r['bank'], r['question'], r['attempts'], r['correct'], r['wrong'])
                        for r in old_stats])
        for row, data, summary in converted_sessions:
            fields = _session_fields(data)
            values = _summary_values(summary)
            db.execute(
                'INSERT INTO sessions(id, bank, edition, mode, practice_mode, sort_mode, started, '
                'deadline, updated, finished, revision, position, score_cap, timer_seconds, '
                'subset_id, subset_name, status, exam_student, exam_class, exam_grade, exam_school, '
                + ', '.join(_SUMMARY_COLUMNS) + ') '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (row['id'], row['bank'], row['edition'], row['mode'], fields['practice_mode'],
                 fields['sort_mode'], row['started'], row['deadline'], row['updated'],
                 int(bool(row['finished'])), int(row['revision'] or 0), fields['position'],
                 fields['score_cap'], fields['timer_seconds'], fields['subset_id'],
                 fields['subset_name'], fields['status'], fields['exam_student'],
                 fields['exam_class'], fields['exam_grade'], fields['exam_school'], *values))
            _insert_session_rows(db, row['id'], data)
        db.executemany('INSERT INTO shortcuts(action, sequence) VALUES(?,?)', shortcuts)
        db.execute('PRAGMA user_version=2')
        db.commit()
    except (sqlite3.Error, StoreError, ValueError, TypeError, KeyError, OverflowError):
        db.rollback()
        raise StoreError('旧版刷题数据升级失败，原数据已保留') from None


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
            if version not in (0, 1, 2) or (not version and db.execute('SELECT 1 FROM sqlite_master').fetchone()):
                raise StoreError('刷题数据版本不兼容，请核对数据来源')
            if not version:
                if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                    raise StoreError('本机存储不支持安全写入，请更换存储位置')
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if not db.execute('PRAGMA user_version').fetchone()[0]:
                        for sql in _SCHEMA:
                            db.execute(sql)
                        db.execute('PRAGMA user_version=2')
            elif version == 1:
                _migrate_v1(db, path)
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
    except StoreError:
        raise
    except sqlite3.IntegrityError as exc:
        if getattr(exc, 'sqlite_errorname', '') == 'SQLITE_CONSTRAINT_UNIQUE':
            raise StoreError('题库名称已存在，请换一个名称后重试') from None
        raise StoreError('数据写入未完成，请刷新后重试') from None
    except (sqlite3.Error, OSError, OverflowError):
        raise StoreError('刷题数据读写失败，请检查磁盘空间和目录权限后重试') from None


def catalog(archived=False):
    with connection() as db:
        return [dict(row) for row in db.execute(
            'SELECT * FROM banks WHERE archived=? ORDER BY favorite DESC,recent DESC,id DESC',
            (int(archived),))]


def read_bank(bank):
    with connection() as db:
        row = db.execute('SELECT b.* FROM banks b JOIN editions e ON e.id=b.edition '
                         'AND e.bank=b.id WHERE b.id=? AND b.archived=0', (bank,)).fetchone()
        if not row:
            raise StoreError('题库不存在，请刷新列表')
        stats = {r['question']: dict(r) for r in db.execute(
            'SELECT question, attempts, correct, wrong FROM stats WHERE bank=?', (bank,))}
        pending = db.execute('SELECT id FROM sessions WHERE bank=? AND finished=0 '
                             'ORDER BY updated DESC,id DESC LIMIT 1', (bank,)).fetchone()
        result = dict(row)
        result['data'] = _edition_snapshot(db, row['edition'])
        result['pending'] = pending[0] if pending else None
        return result, stats


def save_edition(bank, previous, data, name=''):
    now = int(time.time())
    with connection(True) as db:
        if bank is None:
            bank = db.execute('INSERT INTO banks(name) VALUES(?)', (name,)).lastrowid
        edition = db.execute(
            'INSERT INTO editions(bank, created_at, next_id, source_file, source_hash) '
            'VALUES(?,?,?,?,?)',
            (bank, now, int(data.get('next_id') or 1), data.get('source_file'),
             data.get('source_hash') or '')).lastrowid
        _write_edition_rows(db, edition, data)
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
        db.execute('DELETE FROM shortcuts')
        db.executemany('INSERT INTO shortcuts(action, sequence) VALUES(?,?)',
                       ((str(key), str(value)) for key, value in keys.items()))


def read_keys():
    with connection() as db:
        rows = db.execute('SELECT action, sequence FROM shortcuts ORDER BY rowid').fetchall()
        if not rows:
            return None
        if any(not isinstance(row['action'], str) or not isinstance(row['sequence'], str) for row in rows):
            raise StoreError('快捷键数据不完整，请重新设置')
        return {row['action']: row['sequence'] for row in rows}


def begin(bank, edition, mode, started, deadline, data):
    fields = _session_fields(data)
    with connection(True) as db:
        if not db.execute('UPDATE banks SET recent=? WHERE id=? AND edition=? AND archived=0',
                          (time.time_ns(), bank, edition)).rowcount:
            raise StoreError(_CONFLICT)
        sid = db.execute(
            'INSERT INTO sessions(bank, edition, mode, practice_mode, sort_mode, started, deadline, '
            'updated, finished, revision, position, score_cap, timer_seconds, subset_id, subset_name, '
            'status, exam_student, exam_class, exam_grade, exam_school) '
            'VALUES(?,?,?,?,?,?,?,?,0,0,?,?,?,?,?,?,?,?,?,?)',
            (bank, edition, mode, fields['practice_mode'], fields['sort_mode'], started, deadline,
             started, fields['position'], fields['score_cap'], fields['timer_seconds'],
             fields['subset_id'], fields['subset_name'], fields['status'], fields['exam_student'],
             fields['exam_class'], fields['exam_grade'], fields['exam_school'])).lastrowid
        _insert_session_rows(db, sid, data)
        return sid


def save_progress(sid, bank, edition, revision, data, finished=0, summary=None, marks=()):
    fields = _session_fields(data)
    summary_values = _summary_values(summary)
    with connection(True) as db:
        updated = db.execute(
            'UPDATE sessions SET practice_mode=?, sort_mode=?, updated=?, finished=?, '
            'revision=revision+1, position=?, score_cap=?, timer_seconds=?, subset_id=?, '
            'subset_name=?, status=?, exam_student=?, exam_class=?, exam_grade=?, exam_school=?, '
            + ', '.join(f'{column}=?' for column in _SUMMARY_COLUMNS) +
            ' WHERE id=? AND bank=? AND edition=? AND revision=? AND finished=0',
            (fields['practice_mode'], fields['sort_mode'], int(time.time()), int(bool(finished)),
             fields['position'], fields['score_cap'], fields['timer_seconds'], fields['subset_id'],
             fields['subset_name'], fields['status'], fields['exam_student'], fields['exam_class'],
             fields['exam_grade'], fields['exam_school'], *summary_values,
             sid, bank, edition, revision))
        if not updated.rowcount:
            raise StoreError(_CONFLICT)
        answers = data.get('answers') or {}
        if not isinstance(answers, dict):
            raise StoreError('练习作答格式不正确')
        db.execute('DELETE FROM session_answers WHERE session=?', (sid,))
        db.executemany('INSERT INTO session_answers(session, question_id, answer) VALUES(?,?,?)',
                       ((sid, int(qid), str(answer)) for qid, answer in answers.items()))
        if finished:
            db.executemany('INSERT INTO stats VALUES(?,?,1,?,?) ON CONFLICT(bank,question) DO UPDATE SET '
                           'attempts=attempts+1,correct=correct+excluded.correct,'
                           'wrong=CASE WHEN excluded.correct THEN 0 ELSE wrong+1 END',
                           ((bank, qid, int(ok), int(not ok)) for qid, ok in marks))


def read_session(sid):
    with connection() as db:
        row = db.execute('SELECT s.*, b.name FROM sessions s JOIN banks b ON b.id=s.bank '
                         'WHERE s.id=? AND b.archived=0', (sid,)).fetchone()
        if not row:
            raise StoreError('练习不存在，请检查题库是否在回收区')
        snapshot = _edition_snapshot(db, row['edition'])
        order = [r['question_id'] for r in db.execute(
            'SELECT question_id FROM session_questions WHERE session=? ORDER BY position', (sid,))]
        answers = {r['question_id']: r['answer'] for r in db.execute(
            'SELECT question_id, answer FROM session_answers WHERE session=?', (sid,))}
        exam = {'student': row['exam_student'], 'class': row['exam_class'],
                'grade': row['exam_grade'], 'school': row['exam_school']}
        data = {
            'order': order, 'index': row['position'], 'answers': answers,
            'cap': row['score_cap'], 'student': exam if any(exam.values()) else {},
            'timer_seconds': row['timer_seconds'], 'practice_mode': row['practice_mode'],
            'sort_mode': row['sort_mode'], 'subset_id': row['subset_id'],
            'subset_name': row['subset_name'], 'status': row['status'],
        }
        result = {key: row[key] for key in
                  ('id', 'bank', 'edition', 'mode', 'started', 'deadline', 'updated',
                   'finished', 'revision', 'name')}
        result.update(data=data, questions=snapshot)
        return result


def records(bank=None):
    # 历史列表直接读取关系表，题目快照在恢复时才读取。
    with connection() as db:
        rows = db.execute(
            'SELECT s.id, b.name, s.bank, s.mode, s.started, s.updated, s.finished, s.revision, '
            's.position, s.subset_id, s.subset_name, s.status, s.summary_total, '
            's.summary_answered, s.summary_correct, s.summary_accuracy, s.summary_total_score, '
            's.summary_earned_score, s.summary_score_rate, '
            'COALESCE(q.total, 0) AS total, COALESCE(a.answered_count, 0) AS answered_count '
            'FROM sessions s JOIN banks b ON b.id=s.bank '
            'LEFT JOIN (SELECT session, COUNT(*) AS total FROM session_questions GROUP BY session) q ON q.session=s.id '
            'LEFT JOIN (SELECT session, COUNT(*) AS answered_count FROM session_answers GROUP BY session) a ON a.session=s.id '
            'WHERE b.archived=0 AND (? IS NULL OR s.bank=?) '
            'ORDER BY s.updated DESC, s.id DESC', (bank, bank))
        result = []
        for row in rows:
            summary = None
            if row['summary_total'] is not None:
                summary = {
                    'total': row['summary_total'], 'answered': row['summary_answered'],
                    'correct': row['summary_correct'], 'accuracy': row['summary_accuracy'],
                    'total_score': row['summary_total_score'],
                    'earned_score': row['summary_earned_score'],
                    'score_rate': row['summary_score_rate'],
                    'earned': row['summary_earned_score'],
                    'full': row['summary_total_score'],
                }
            item = {
                'id': row['id'], 'name': row['name'], 'bank': row['bank'], 'mode': row['mode'],
                'started': row['started'], 'updated': row['updated'],
                'finished': row['finished'], 'revision': row['revision'],
                'position': row['position'], 'status': row['status'],
                'subset_id': row['subset_id'], 'subset_name': row['subset_name'],
                'total': row['total'],
                'answered': (row['summary_answered'] if row['summary_answered'] is not None
                             else row['answered_count']),
                'summary': summary,
            }
            result.append(item)
        return result


def delete_record(sid, revision):
    with connection(True) as db:
        if not db.execute('DELETE FROM sessions WHERE id=? AND revision=?', (sid, revision)).rowcount:
            raise StoreError(_CONFLICT)


def regroup(old, new):
    with connection(True) as db:
        return db.execute('UPDATE banks SET category=? WHERE category=? AND archived=0',
                          (new, old)).rowcount

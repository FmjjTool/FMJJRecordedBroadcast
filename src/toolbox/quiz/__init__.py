"""桌面刷题用例入口。题库、题组、进度均为本机数据，不依赖窗口对象。"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from . import exchange, store
from .practice import (ANSWER, BY_TYPE, DEFAULT_KEYS, EXAM, FILL, JUDGE, LETTERS, MAX_ANSWER,
                       MAX_QUESTIONS, MAX_SCORE, MEMORIZE, MODES, MULTI, ORDERS, ORIGINAL,
                       PRACTICE, RANDOM, SAMPLE, SCOPES, SEQUENCE, SINGLE, TYPES, WRONG,
                       PracticeSession, Question, QuizError, normalize_answer, number, select_questions, text)
from .exchange import stamp
from .store import StoreError

ERRORS = (QuizError, StoreError)
PAGE_SIZE = 200


@dataclass(frozen=True)
class Bank:
    id: int
    name: str
    category: str
    favorite: bool
    edition: int
    questions: list[Question]
    groups: dict[str, list[int]]
    next_id: int
    stats: dict
    pending: int | None

    @property
    def wrong(self):
        return {q.id: self.stats[q.id]['wrong'] for q in self.questions
                if self.stats.get(q.id, {}).get('wrong')}


def _questions(data):
    rows = data['questions']
    if not isinstance(rows, list) or len(rows) > MAX_QUESTIONS:
        raise ValueError
    questions = [Question.parse(q['id'], q) for q in rows]
    ids = {q.id for q in questions}
    if len(ids) != len(rows):
        raise ValueError
    number(data['next_id'], max(ids, default=0) + 1, 2**63 - 1)
    groups = data['groups']
    if not isinstance(groups, dict):
        raise ValueError
    for name, members in groups.items():
        text(name, required=True)
        if not isinstance(members, list) or not members or len(set(members)) != len(members):
            raise ValueError
        if any(type(key) is not int or key not in ids for key in members):
            raise ValueError
    return questions


def load_bank(bank_id):
    row, stats = store.read_bank(number(bank_id, 1, 2**63 - 1))
    try:
        data = json.loads(row['data'])
        return Bank(row['id'], row['name'], row['category'], bool(row['favorite']), row['edition'],
                    _questions(data), data['groups'], data['next_id'], stats, row['pending'])
    except (KeyError, TypeError, ValueError, RecursionError):
        raise QuizError('题库数据不完整，请检查题库或重新导入') from None


def catalog(query='', category='', favorite=False, archived=False):
    return filter_catalog(store.catalog(archived), query, category, favorite)


def filter_catalog(entries, query, category, favorite):
    query = query.strip().casefold()
    return [b for b in entries if query in b['name'].casefold()
            and (not category or b['category'] == category) and (not favorite or b['favorite'])]


def find_questions(bank, query, kind):
    query = query.strip().casefold()
    wrong = bank.wrong if kind == '错题本' else None
    return [(i, q) for i, q in enumerate(bank.questions, 1)
            if (kind not in TYPES or q.question_type == kind)
            and (wrong is None or q.id in wrong)
            and (not query or query in q.content.casefold() or query in q.explanation.casefold())]


def create_bank(name, questions=(), cancel=None):
    name = text(name, required=True)
    if len(questions) > MAX_QUESTIONS:
        raise QuizError('单个题库最多 10000 题，请拆分后重试')
    items = []
    for idx, q in enumerate(questions, 1):
        exchange.check(cancel)
        items.append(asdict(Question.parse(idx, asdict(q))))
    exchange.check(cancel)
    return store.save_edition(None, None, dict(questions=items, groups={}, next_id=len(items)+1), name)


def change_bank(bank_id, field, value):
    if field in ('favorite', 'archived') and type(value) is not bool:
        raise QuizError('请检查题库状态')
    if field in ('name', 'category'):
        value = text(value, required=field == 'name')
    store.change_bank(number(bank_id, 1, 2**63-1), field, value)


def _revise(bank, questions, groups, next_id):
    if len(questions) > MAX_QUESTIONS:
        raise QuizError('题目已达上限，请新建题库')
    values = dict(questions=[asdict(q) for q in questions], groups=groups, next_id=next_id)
    return store.save_edition(bank.id, bank.edition, values)


def save_question(bank, values, qid=None):
    questions = bank.questions.copy()
    q = Question.parse(qid if qid is not None else bank.next_id, values)
    if qid is None:
        questions.append(q)
    else:
        index = next((i for i, old in enumerate(questions) if old.id == qid), None)
        if index is None:
            raise QuizError('题目不存在，请刷新后重试')
        questions[index] = q
    return _revise(bank, questions, bank.groups, bank.next_id + int(qid is None))


def delete_questions(bank, selection):
    ids = set(selection)
    if not ids or not ids <= {q.id for q in bank.questions}:
        raise QuizError('请选择当前题库的题目')
    groups = {key: [n for n in group if n not in ids] for key, group in bank.groups.items()}
    return _revise(bank, [q for q in bank.questions if q.id not in ids],
                   {key: value for key, value in groups.items() if value}, bank.next_id)


def set_scores(bank, scores):
    if not scores or set(scores) - set(TYPES):
        raise QuizError('请至少选择一种题型')
    for value in scores.values():
        number(value, 0, MAX_SCORE)
    questions = [replace(q, score=scores.get(q.question_type, q.score)) for q in bank.questions]
    return _revise(bank, questions, bank.groups, bank.next_id)


def update_group(bank, name, selection, previous=None):
    groups = bank.groups.copy()
    if previous is not None:
        if previous not in groups:
            raise QuizError('题组不存在，请刷新后重试')
        del groups[previous]
    if selection is not None:
        name = text(name, required=True)
        ids = set(selection)
        if not ids or not ids <= {q.id for q in bank.questions}:
            raise QuizError('请勾选当前题库的题目')
        if name in groups:
            raise QuizError('题组已存在，请使用其他名称')
        groups[name] = [q.id for q in bank.questions if q.id in ids]
    return _revise(bank, bank.questions, groups, bank.next_id)


def clear_wrong(bank):
    store.clear_wrong(bank.id)


def shortcuts(values=None):
    keys = values if values is not None else store.read_keys()
    if keys is None:
        return DEFAULT_KEYS.copy()
    if not isinstance(keys, dict) or keys.keys() != DEFAULT_KEYS.keys():
        raise QuizError('请检查快捷键设置')
    keys = {key: text(value, 80) for key, value in keys.items()}
    nonempty = [v.casefold() for v in keys.values() if v]
    if len(nonempty) != len(set(nonempty)):
        raise QuizError('快捷键有重复，请调整后重试')
    if values is not None:
        store.save_keys(keys)
    return keys


def sample():
    return [Question(1, SINGLE, '一个小时有多少分钟？', ('30', '60', '90'), 'B', '1 小时等于 60 分钟。'),
            Question(2, MULTI, '下列哪些数是偶数？', ('2', '3', '4', '5'), 'AC', '偶数能被 2 整除。'),
            Question(3, JUDGE, '正方形的四条边长度相等。', answer='对', explanation='四边等长是正方形的性质。'),
            Question(4, FILL, '一年有 ____ 个月，平年有 ____ 天。', answer='12|365', explanation='闰年比平年多一天。')]


def read_file(path, sheets=None, cancel=None):
    names, questions = exchange.read_questions(path, sheets, cancel)
    return Path(path).stem[:80], names, questions


def export_bank(bank, ext, cancel=None):
    return exchange.export(bank.name, bank.questions, ext, cancel=cancel)


def export_template(ext, split=False, cancel=None):
    return exchange.export('示例', sample(), ext, template=True, split=split, cancel=cancel)


def export_result(session, ext, cancel=None):
    return exchange.export(session.name, session.questions, ext, result=session, cancel=cancel)


def _student(values):
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        raise QuizError('请填写考试信息')
    return tuple(text(v, 40, required=i == 0) for i, v in enumerate(values))


def start(bank, *, mode=ANSWER, scope=SEQUENCE, order=ORIGINAL, count=0, types=TYPES,
          selected=None, cap=100, minutes=0, student=()):
    if mode not in MODES:
        raise QuizError('请选择学习模式')
    number(cap, 1, MAX_SCORE)
    number(count, 0, MAX_QUESTIONS)
    number(minutes, 20 if minutes or mode == EXAM else 0, 900)
    student = _student(student) if mode == EXAM else ()
    questions = select_questions(bank.questions, scope, order, count, types, selected, bank.wrong)
    if mode == EXAM and any(not q.answer for q in questions):
        raise QuizError('考试题目缺少答案，请先在题目管理中补全')
    started = int(time.time())
    session = PracticeSession(bank.id, bank.edition, bank.name, questions, mode, cap, started,
                              started + minutes * 60 if minutes else 0, student)
    session.id = store.begin(bank.id, bank.edition, mode, started, session.deadline, session.snapshot())
    return session


def save(session, *, finish=False):
    if session.finished:
        return
    finished = 0
    summary, marks = None, []
    if finish or session.expired:
        finished = min(int(time.time()), session.deadline or 2**63-1)
        summary = session.summary()
        if session.mode != MEMORIZE:
            for q in session.questions:
                result = session.result(q)
                if result is not None:
                    marks.append((q.id, result))
    store.save_progress(session.id, session.bank_id, session.edition, session.revision,
                        session.snapshot(), finished, summary, marks)
    session.revision += 1
    session.finished = finished


def resume(sid):
    row = store.read_session(number(sid, 1, 2**63-1))
    try:
        data = json.loads(row['data'])
        by_id = {q.id: q for q in _questions(json.loads(row['questions']))}
        order = data['order']
        if not isinstance(order, list) or not order or len(order) != len(set(order)) or row['mode'] not in MODES:
            raise ValueError
        items = [by_id[number(key, 1, 2**63 - 1)] for key in order]
        answers = {}
        for key, value in data['answers'].items():
            q = by_id[int(key)]
            normalized = normalize_answer(q.question_type, value, q.options)
            if not normalized or normalized != value or str(q.id) != key:
                raise ValueError
            if q.question_type == FILL and value.count('|') > q.answer.count('|'):
                raise ValueError
            answers[q.id] = value
        revealed = set(data['revealed'])
        if not revealed <= answers.keys() <= set(order) or (revealed and row['mode'] != PRACTICE):
            raise ValueError
        student = _student(data['student']) if row['mode'] == EXAM else ()
        session = PracticeSession(row['bank'], row['edition'], row['name'], items, row['mode'],
                                  number(data['cap'], 1, MAX_SCORE), row['started'], row['deadline'], student,
                                  number(data['index'], 0, len(items)-1), answers, revealed,
                                  sid, row['revision'], row['finished'])
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise QuizError('进度记录不完整，请选择其他练习') from None
    if session.expired:
        save(session, finish=True)
    return session


def stamp_now():
    return stamp(time.time())


def history(bank=None, *, day=None, pending=False, page=0):
    if bank is not None:
        number(bank, 1, 2**63-1)
    start, end = 0, 2**63-1
    if day is not None:
        try:
            start = int(datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=exchange.LOCAL_TIME).timestamp())
            end = start + 86400
        except (TypeError, ValueError, OverflowError, OSError):
            raise QuizError('请检查练习日期') from None
    rows, total = store.history(bank, start, end, pending, number(page, 0, 1000000) * PAGE_SIZE, PAGE_SIZE)
    try:
        for row in rows:
            row['summary'] = json.loads(row['summary'] or 'null')
            summary = row['summary']
            if row['finished']:
                total_questions = number(summary['total'], 1, MAX_QUESTIONS)
                answered = number(summary['answered'], 0, total_questions)
                number(summary['correct'], 0, answered)
                number(summary['earned'], 0, number(summary['full'], 0, MAX_SCORE))
            elif summary is not None:
                raise ValueError
            row['expired'] = bool(row['deadline'] and not row['finished'] and row['deadline'] <= time.time())
    except (TypeError, ValueError, KeyError, RecursionError):
        raise QuizError('历史记录不完整，请检查本机数据') from None
    return rows, total

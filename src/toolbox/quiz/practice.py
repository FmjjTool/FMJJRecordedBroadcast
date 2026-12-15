"""刷题工具的题型、选题和判分。沿用原刷题项目的分值分配与逐空匹配规则。"""
from __future__ import annotations

import math
import random
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from toolbox.output_privacy import PrivacyError, clean_text


class QuizError(ValueError):
    """可直接呈现的校验错误，不包含文件路径或原始输入。"""


TYPES = SINGLE, MULTI, JUDGE, FILL = ("单选题", "多选题", "判断题", "填空题")
MODES = ANSWER, PRACTICE, MEMORIZE, EXAM = ("答题模式", "摸题模式", "背题模式", "考试模式")
SCOPES = SEQUENCE, RANDOM, SAMPLE, WRONG = ("顺序练习", "随机练习", "按数量练习", "错题本模式")
ORDERS = ORIGINAL, SHUFFLE, BY_TYPE = ("原始顺序", "乱序", "按题型")
LETTERS = 'ABCDEFGH'
MAX_QUESTIONS = 10000
MAX_SCORE = 99999
MAX_ANSWER = 1024
DEFAULT_KEYS = {
    '上一题': 'Ctrl+Left', '下一题': 'Ctrl+Right', '提交答案': 'Ctrl+S', '结束练习': 'Ctrl+E',
    **{f'选项 {key}': key for key in LETTERS}, '判断对': 'Y', '判断错': 'N',
}


def text(value, limit=80, *, required=False):
    if not isinstance(value, str) or len(value) > limit or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', value):
        raise QuizError(f'文本格式不正确或超过 {limit} 字，请检查后重试')
    value = value.strip()
    if required and not value:
        raise QuizError('请填写必填内容')
    try:
        cleaned = clean_text(value)
    except PrivacyError:
        raise QuizError('文本格式不正确，请检查后重试') from None
    if cleaned != value:
        raise QuizError('内容包含不宜保存的信息，请检查后重试')
    return value


def number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise QuizError(f'数值应为 {low} 到 {high} 之间的整数，请检查后重试')
    return value


def normalize_answer(kind, value, options):
    value = text(value, MAX_ANSWER)
    if not value:
        return ''
    if kind == FILL:
        if value.count('|') >= 32:
            raise QuizError('填空题最多支持 32 空，请拆分题目')
        return '|'.join(part.strip() for part in value.split('|'))
    if kind == JUDGE:
        if value.upper() in ('对', '正确', '是', '√', 'TRUE', 'T', 'Y', '1', 'A'):
            return '对'
        if value.upper() in ('错', '错误', '否', '×', 'FALSE', 'F', 'N', '0', 'B'):
            return '错'
        raise QuizError('判断题答案应为对或错')
    keys = set(re.sub(r'[\s,，、;；]+', '', value.upper()))
    if not keys or keys - set(LETTERS[:len(options)]) or (kind == SINGLE and len(keys) != 1):
        raise QuizError('答案与选项不匹配，请检查选项字母')
    return ''.join(sorted(keys))


@dataclass(frozen=True)
class Question:
    id: int
    question_type: str
    content: str
    options: tuple[str, ...] = ()
    answer: str = ''
    explanation: str = ''
    score: int = 0
    match_mode: str = 'exact'
    fuzzy_threshold: float = 0.8

    @classmethod
    def parse(cls, qid, values):
        kind = values.get('question_type')
        if kind not in TYPES:
            raise QuizError('无法识别题型，请选择单选、多选、判断或填空')
        options = values.get('options', ()) if kind in (SINGLE, MULTI) else ()
        if not isinstance(options, (tuple, list)) or len(options) > len(LETTERS):
            raise QuizError('选项格式不正确，最多支持 A 到 H')
        if kind in (SINGLE, MULTI) and len(options) < 2:
            raise QuizError('选择题至少需要两个选项')
        options = tuple(text(option, 2048, required=True) for option in options)
        answer = normalize_answer(kind, values.get('answer', ''), options)
        if kind == FILL and answer and '' in answer.split('|'):
            raise QuizError('请用 | 分隔各空的答案，每空都需要填写')
        mode = values.get('match_mode', 'exact')
        threshold = values.get('fuzzy_threshold', 0.8)
        if mode not in ('exact', 'fuzzy') or type(threshold) not in (float, int) or not 0 < threshold <= 1:
            raise QuizError('匹配方式或相似度不正确，请检查后重试')
        return cls(number(qid, 1, 2**63-1), kind, text(values.get('content'), 8192, required=True),
                   options, answer, text(values.get('explanation', ''), 8192),
                   number(values.get('score', 0), 0, MAX_SCORE), mode, threshold)

    def check(self, answer):
        if not self.answer or not answer:
            return None
        if self.question_type != FILL:
            return self.answer == answer
        expected = self.answer.casefold().split('|')
        given = answer.casefold().split('|')
        if len(expected) != len(given) or not all(given):
            return False
        if self.match_mode == 'exact':
            return expected == given
        return all(SequenceMatcher(None, left, right).ratio() >= self.fuzzy_threshold
                   for left, right in zip(expected, given))


# 移植自刷题工具 practice_session.allocate_scores。指定分优先，余数从前往后分配。
def allocate_scores(questions, total_cap):
    fixed = {q.id: q.score for q in questions if q.score}
    total = sum(fixed.values())
    free = [q.id for q in questions if not q.score]
    if total > total_cap:
        fixed = {key: score * total_cap // total for key, score in fixed.items()}
        fixed[next(reversed(fixed))] += total_cap - sum(fixed.values())
    base, extra = divmod(max(0, total_cap - total), len(free) or 1)
    fixed.update({key: base + int(i < extra) for i, key in enumerate(free)})
    return fixed


def select_questions(questions, scope, order, count, types, selected, wrong):
    if scope not in SCOPES or order not in ORDERS or not types or set(types) - set(TYPES):
        raise QuizError('请检查练习方式并至少选择一种题型')
    ids = None if selected is None else set(selected)
    items = [q for q in questions if q.question_type in types and (ids is None or q.id in ids)]
    if scope == WRONG:
        items = [q for q in items if q.id in wrong]
        items.sort(key=lambda q: -wrong[q.id])
    if not items:
        raise QuizError('没有符合条件的题目，请检查题型、选题范围或错题本')
    if scope in (SAMPLE, WRONG) and count:
        count = number(count, 1, MAX_QUESTIONS)
        if count < len(items):
            sample = set(random.sample(range(len(items)), count))
            items = [item for i, item in enumerate(items) if i in sample]
    if scope == RANDOM or order == SHUFFLE:
        random.shuffle(items)
    if order == BY_TYPE:
        items.sort(key=lambda q: TYPES.index(q.question_type))
    return items


@dataclass
class PracticeSession:
    """一次练习持有固定版本和题序。草稿与已揭晓答案分开，统计只在交卷事务更新。"""
    bank_id: int
    edition: int
    name: str
    questions: list[Question]
    mode: str
    cap: int
    started: int
    deadline: int = 0
    student: tuple = ()
    index: int = 0
    answers: dict[int, str] = field(default_factory=dict)
    revealed: set[int] = field(default_factory=set)
    id: int = 0
    revision: int = 0
    finished: int = 0

    def __post_init__(self):
        self.scores = allocate_scores(self.questions, self.cap)

    @property
    def current(self):
        return self.questions[self.index]

    @property
    def remaining(self):
        return max(0, math.ceil(self.deadline - time.time())) if self.deadline else None

    @property
    def expired(self):
        return bool(self.deadline and not self.finished and self.remaining == 0)

    def visible(self, q):
        return self.finished or self.mode == MEMORIZE or q.id in self.revealed

    def answer(self, value, *, submit=False):
        q = self.current
        if self.expired or self.visible(q):
            raise QuizError('本题已结束，无法继续修改')
        value = normalize_answer(q.question_type, value, q.options)
        if q.question_type == FILL and value.count('|') > q.answer.count('|'):
            raise QuizError('请按题目空数填写答案')
        if value.strip('| '):
            self.answers[q.id] = value
        else:
            self.answers.pop(q.id, None)
        if submit and (not value or (q.question_type == FILL and not all(value.split('|')))):
            raise QuizError('请先完整作答')
        if self.mode == PRACTICE and value and (submit or q.question_type in (SINGLE, JUDGE)):
            self.revealed.add(q.id)

    def result(self, q):
        return q.check(self.answers.get(q.id))

    def summary(self):
        correct = [q.id for q in self.questions if self.result(q)]
        return dict(total=len(self.questions), answered=len(self.answers), correct=len(correct),
                    earned=sum(self.scores[k] for k in correct), full=sum(self.scores.values()))

    def snapshot(self):
        return dict(order=[q.id for q in self.questions], index=self.index, answers=self.answers,
                    revealed=sorted(self.revealed), cap=self.cap, student=self.student)

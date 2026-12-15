"""刷题工具 v1 存储与外部交换格式的字段校验。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from toolbox.output_privacy import PrivacyError, clean_text


class QuizError(ValueError):
    """可直接呈现的校验错误，不包含文件路径或原始输入。"""


TYPES = SINGLE, MULTI, JUDGE, FILL = ("单选题", "多选题", "判断题", "填空题")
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
        if mode not in ('exact', 'fuzzy') or type(threshold) not in (float, int) or not 0 <= threshold <= 1:
            raise QuizError('匹配方式或相似度不正确，请检查后重试')
        return cls(number(qid, 1, 2**63-1), kind, text(values.get('content'), 8192, required=True),
                   options, answer, text(values.get('explanation', ''), 8192),
                   number(values.get('score', 0), 0, MAX_SCORE), mode, threshold)

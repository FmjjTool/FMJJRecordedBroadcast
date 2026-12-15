import random
from difflib import SequenceMatcher
from typing import Dict, List, Optional
from .models import Question, QuestionType, QuestionBank, FILL_MATCH_EXACT
from enum import Enum

# 分值系统默认值
DEFAULT_TOTAL_SCORE_CAP = 100
MIN_TOTAL_SCORE_CAP = 1
MAX_TOTAL_SCORE_CAP = 99999


def allocate_scores(questions: List[Question], total_cap: int) -> Dict[int, int]:
    """按题目分值配置分配每题分值（纯函数，便于测试）。

    规则优先级：
    1. 单题已显式设置分值（question.score > 0）→ 直接使用；
    2. 未设置分值的题目 → 平分「总分上限 - 已显式分值之和」的剩余分数，
       无法整除的余数依次补给前面的题目（保证总和精确等于上限）；
    3. 防溢出：若显式分值之和已超过总分上限，则对显式分值按权重等比缩放，
       缩放后总和精确等于上限，未设置分值的题目记 0 分。

    返回 {question_id: score}，所有分值均为非负整数。
    """
    result: Dict[int, int] = {}
    if not questions:
        return result

    cap = int(total_cap)
    if cap < MIN_TOTAL_SCORE_CAP:
        cap = MIN_TOTAL_SCORE_CAP
    elif cap > MAX_TOTAL_SCORE_CAP:
        cap = MAX_TOTAL_SCORE_CAP

    explicit: Dict[int, int] = {}
    unset_ids: List[int] = []
    for q in questions:
        raw = int(getattr(q, 'score', 0) or 0)
        if raw > 0:
            explicit[q.id] = raw
        else:
            unset_ids.append(q.id)

    explicit_sum = sum(explicit.values())

    # 情况 3：显式分值溢出 → 等比缩放
    if explicit_sum > cap:
        ids = list(explicit.keys())
        acc = 0
        for i, qid in enumerate(ids):
            if i < len(ids) - 1:
                val = int(explicit[qid] * cap / explicit_sum)
                result[qid] = val
                acc += val
            else:
                result[qid] = max(0, cap - acc)
        for qid in unset_ids:
            result[qid] = 0
        return result

    # 情况 1 + 2
    result.update(explicit)
    if unset_ids:
        remaining = cap - explicit_sum
        base = remaining // len(unset_ids)
        extra = remaining - base * len(unset_ids)
        for i, qid in enumerate(unset_ids):
            result[qid] = base + (1 if i < extra else 0)
    return result


def check_fill_blank(correct_answer: str, user_answer: str,
                      mode: str, threshold: float) -> bool:
    """填空题判分（纯函数，便于测试）。

    - exact：逐空忽略首尾空格、大小写后完全相等（多空以 '|' 分隔，数量必须一致）。
    - fuzzy：逐空计算字符相似度（SequenceMatcher.ratio），全部 ≥ threshold 才判对。
    """
    has_multi = '|' in correct_answer or '|' in user_answer
    if has_multi:
        correct_parts = correct_answer.split('|')
        user_parts = user_answer.split('|')
        if len(correct_parts) != len(user_parts):
            return False
        pairs = list(zip(correct_parts, user_parts))
    else:
        pairs = [(correct_answer, user_answer)]

    if mode == FILL_MATCH_EXACT:
        return all(c.strip() == u.strip() for c, u in pairs)
    # fuzzy
    return all(SequenceMatcher(None, c.strip(), u.strip()).ratio() >= threshold
               for c, u in pairs)


class PracticeMode(Enum):
    SEQUENTIAL = "顺序练习"
    RANDOM = "随机练习"
    BY_COUNT = "按数量练习"
    WRONG = "错题本模式"


class StudyMode(Enum):
    ANSWER = "答题模式"
    PRACTICE = "摸题模式"
    MEMORIZE = "背题模式"
    EXAM = "考试模式"


class SortMode(Enum):
    SHUFFLE = "乱序"
    BY_TYPE = "按题型"
    ORIGINAL = "原始顺序"


class PracticeSession:
    def __init__(self, question_bank: QuestionBank, practice_mode: PracticeMode,
                 study_mode: StudyMode, sort_mode: SortMode,
                 count: Optional[int] = None, question_types: Optional[List[QuestionType]] = None,
                 wrong_questions_only: bool = False,
                 total_score_cap: int = DEFAULT_TOTAL_SCORE_CAP,
                 wrong_ids: Optional[List[int]] = None):
        self.question_bank = question_bank
        self.practice_mode = practice_mode
        self.study_mode = study_mode
        self.sort_mode = sort_mode
        self.count = count
        self.question_types = question_types
        self.wrong_questions_only = wrong_questions_only
        self.total_score_cap = int(total_score_cap or DEFAULT_TOTAL_SCORE_CAP)
        # 持久化错题本（按账户+题库）传入的错题 id；None 表示退化为按做题记录判断
        self.wrong_ids = list(wrong_ids) if wrong_ids is not None else None

        self.questions: List[Question] = []
        self.current_index = 0
        self.answered_count = 0
        self.correct_count = 0
        self.user_answers = {}
        self.answer_results = {}
        self.question_scores: Dict[int, int] = {}

        self._prepare_questions()
        self.question_scores = allocate_scores(self.questions, self.total_score_cap)

    def _prepare_questions(self):
        all_questions = self.question_bank.get_all_questions()

        if self.question_types:
            filtered_questions = []
            for q in all_questions:
                if q.question_type in self.question_types:
                    filtered_questions.append(q)
            all_questions = filtered_questions

        if self.wrong_questions_only:
            if self.wrong_ids is not None:
                # 优先用持久化错题本（按账户隔离），并保持错题本的排序（错得多的在前）
                order = {qid: i for i, qid in enumerate(self.wrong_ids)}
                all_questions = [q for q in all_questions if q.id in order]
                all_questions.sort(key=lambda q: order[q.id])
            else:
                all_questions = [q for q in all_questions
                                 if q.attempt_count > 0 and q.correct_count < q.attempt_count]

        if self.sort_mode == SortMode.BY_TYPE:
            all_questions = sorted(all_questions, key=lambda q: q.question_type.value)
        elif self.sort_mode == SortMode.SHUFFLE:
            random.shuffle(all_questions)

        if self.practice_mode == PracticeMode.RANDOM:
            selected_count = min(len(all_questions), self.count or len(all_questions))
            self.questions = random.sample(all_questions, selected_count)
        elif self.practice_mode == PracticeMode.SEQUENTIAL:
            self.questions = all_questions[:self.count] if self.count else all_questions
        elif self.practice_mode == PracticeMode.BY_COUNT:
            if self.count and self.count < len(all_questions):
                self.questions = random.sample(all_questions, self.count)
            else:
                self.questions = all_questions
        elif self.practice_mode == PracticeMode.WRONG:
            # 错题本模式：wrong_questions_only 已在上面过滤，这里按题量取子集
            if self.count and self.count < len(all_questions):
                self.questions = random.sample(all_questions, self.count)
            else:
                self.questions = all_questions

    def get_current_question(self) -> Optional[Question]:
        if self.current_index < len(self.questions):
            return self.questions[self.current_index]
        return None

    def submit_answer(self, answer: str) -> bool:
        current_q = self.get_current_question()
        if not current_q:
            return False

        qid = current_q.id
        already_answered = qid in self.user_answers
        prev_result = self.answer_results.get(qid)

        self.user_answers[qid] = answer

        is_correct = self._check_answer(current_q, answer)
        self.answer_results[qid] = is_correct

        if not already_answered:
            # 首次作答：记录一次做题次数
            self.answered_count += 1
            current_q.attempt_count += 1
            if is_correct:
                current_q.correct_count += 1
                self.correct_count += 1
        else:
            # 修改答案：不重复累加做题次数，仅修正正确计数
            if prev_result and not is_correct:
                current_q.correct_count = max(0, current_q.correct_count - 1)
                self.correct_count = max(0, self.correct_count - 1)
            elif not prev_result and is_correct:
                current_q.correct_count += 1
                self.correct_count += 1

        return is_correct

    def _check_answer(self, question: Question, user_answer: str) -> bool:
        correct_answer = question.answer.strip().upper()
        user_answer = user_answer.strip().upper()

        if question.question_type == QuestionType.MULTIPLE_CHOICE:
            correct_set = set(correct_answer.replace(',', '').replace('，', '').replace(' ', ''))
            user_set = set(user_answer.replace(',', '').replace('，', '').replace(' ', ''))
            return correct_set == user_set
        elif question.question_type == QuestionType.FILL_BLANK:
            mode = getattr(question, 'match_mode', FILL_MATCH_EXACT)
            threshold = getattr(question, 'fuzzy_threshold', 0.8)
            return check_fill_blank(correct_answer, user_answer, mode, threshold)
        else:
            return correct_answer == user_answer

    def next_question(self) -> bool:
        if self.current_index < len(self.questions) - 1:
            self.current_index += 1
            return True
        return False

    def previous_question(self) -> bool:
        if self.current_index > 0:
            self.current_index -= 1
            return True
        return False

    def jump_to_question(self, index: int) -> bool:
        if 0 <= index < len(self.questions):
            self.current_index = index
            return True
        return False

    def get_progress(self) -> tuple:
        return (self.current_index + 1, len(self.questions))

    def get_user_answer(self, question_id: int) -> Optional[str]:
        return self.user_answers.get(question_id)

    def is_answered(self, question_id: int) -> bool:
        return question_id in self.user_answers

    def get_answer_result(self, question_id: int) -> Optional[bool]:
        return self.answer_results.get(question_id)

    # ---------- 分值系统 ----------
    def get_question_score(self, question_id: int) -> int:
        """单题分值（未参与本次练习的题目返回 0）。"""
        return int(self.question_scores.get(question_id, 0))

    def get_total_score(self) -> int:
        """本次练习满分（所有题目分值之和）。"""
        return int(sum(self.question_scores.values()))

    def get_earned_score(self) -> int:
        """本次练习已得分（仅答对的题目计分）。"""
        earned = 0
        for qid, ok in self.answer_results.items():
            if ok:
                earned += int(self.question_scores.get(qid, 0))
        return earned

    def get_score_rate(self) -> float:
        """得分率（百分比）。"""
        total = self.get_total_score()
        return (self.get_earned_score() / total * 100) if total > 0 else 0.0

    def get_statistics(self) -> dict:
        total_score = self.get_total_score()
        earned_score = self.get_earned_score()
        return {
            'total': len(self.questions),
            'answered': self.answered_count,
            'correct': self.correct_count,
            'accuracy': (self.correct_count / self.answered_count * 100) if self.answered_count > 0 else 0,
            'total_score': total_score,
            'earned_score': earned_score,
            'score_rate': (earned_score / total_score * 100) if total_score > 0 else 0.0
        }

    def get_answer_card_data(self) -> List[dict]:
        card_data = []
        for idx, question in enumerate(self.questions):
            status = 'unanswered'
            if question.id in self.user_answers:
                if self.answer_results.get(question.id):
                    status = 'correct'
                else:
                    status = 'wrong'

            card_data.append({
                'index': idx,
                'question_id': question.id,
                'type': question.question_type.value,
                'status': status,
                'is_current': idx == self.current_index
            })

        return card_data

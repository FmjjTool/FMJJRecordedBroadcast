"""练习生命周期。保留开始时的题目版本，交卷时以同一事务写入最终进度和判分。"""
import time
from dataclasses import dataclass
from datetime import datetime

from . import load_bank, store
from .practice import MAX_ANSWER, MAX_SCORE, QuizError, number, text
from .practice_session import PracticeMode, PracticeSession, SortMode, StudyMode, allocate_scores

STATUS_COMPLETED = 'completed'
STATUS_LABEL = {'active': '练习中', 'paused': '已暂停', 'completed': '已完成'}


def _iso(seconds):
    return datetime.fromtimestamp(seconds).isoformat()


@dataclass
class PracticeRecord:
    session_id: int
    revision: int
    bank_key: str
    bank_name: str
    study_mode: str
    status: str
    total: int
    answered: int
    correct: int
    started_at: str
    updated_at: str

    @property
    def accuracy(self):
        return self.correct * 100 / self.answered if self.answered else 0


class ProgressService:
    def __init__(self):
        self.sid = None

    @property
    def is_running(self):
        return self.sid is not None

    def list_records(self, bank_path=None):
        result = []
        for row in store.records(int(bank_path) if bank_path else None):
            stats = row['summary'] or {}
            status = STATUS_COMPLETED if row['finished'] else ('active' if row['id'] == self.sid else 'paused')
            result.append(PracticeRecord(row['id'], row['revision'], str(row['bank']), row['name'],
                                         row['mode'], status, row['total'] or 0,
                                         stats.get('answered', row['answered'] or 0),
                                         stats.get('correct', 0), _iso(row['started']), _iso(row['updated'])))
        return result

    def delete(self, record):
        if record.session_id == self.sid:
            raise QuizError('请先结束当前练习')
        store.delete_record(record.session_id, record.revision)

    def _snapshot(self, session, seconds):
        return dict(order=[q.id for q in session.questions], index=session.current_index,
                    answers={qid: text(a, MAX_ANSWER) for qid, a in session.user_answers.items()},
                    cap=session.total_score_cap, student=self.exam_info, timer_seconds=seconds,
                    practice_mode=session.practice_mode.value, sort_mode=session.sort_mode.value,
                    subset_id=self.subset_id, subset_name=self.subset_name)

    def start_session(self, session, subset, exam_info, seconds, deadline=0):
        if self.is_running:
            raise QuizError('请先结束当前练习')
        self.exam_info = {k: text(v, 80) for k, v in (exam_info or {}).items()}
        self.subset_id, self.subset_name = (subset.id, subset.name) if subset else ('', '')
        self.bank, self.edition = int(session.question_bank.key), session.question_bank.edition
        self.revision = 0
        self.sid = store.begin(self.bank, self.edition, session.study_mode.value, int(time.time()), int(deadline),
                               self._snapshot(session, seconds))

    def sync_session(self, session, timer_seconds=0, *, finish=False):
        if not self.is_running or int(session.question_bank.key) != self.bank:
            raise QuizError('未找到对应的练习记录，请重新开始')
        stats = session.get_statistics()
        stats.update(earned=stats['earned_score'], full=stats['total_score'])
        marks = session.answer_results.items() if finish and session.study_mode != StudyMode.MEMORIZE else ()
        store.save_progress(self.sid, self.bank, self.edition, self.revision,
                            self._snapshot(session, timer_seconds), int(time.time()) if finish else 0,
                            stats, marks)
        self.revision += 1
        if finish:
            self.sid = None

    def restore(self, record):
        if self.is_running:
            raise QuizError('请先结束当前练习')
        row = store.read_session(record.session_id)
        if row['finished'] or row['revision'] != record.revision:
            raise QuizError('记录已更改，请刷新后再试')
        try:
            data = row['data']
            if not isinstance(data, dict):
                raise ValueError
            bank = load_bank(row['bank'], snapshot=row['questions'])
            bank.edition = row['edition']
            mode = StudyMode(row['mode'])
            cap = number(data['cap'], 1, MAX_SCORE)
            session = PracticeSession(bank, PracticeMode(data.get('practice_mode', '顺序练习')), mode,
                                      SortMode(data.get('sort_mode', '原始顺序')), total_score_cap=cap)
            lookup = {q.id: q for q in bank.questions}
            session.questions = [lookup[qid] for qid in data['order']]
            if not session.questions or len(set(data['order'])) != len(session.questions):
                raise QuizError('题目列表不可用')
            session.question_scores = allocate_scores(session.questions, cap)
            for i, q in enumerate(session.questions):
                answer = data['answers'].get(str(q.id))
                if answer is None:
                    answer = data['answers'].get(q.id)
                if answer:
                    session.current_index = i
                    session.submit_answer(text(answer, MAX_ANSWER))
            session.current_index = number(data['index'], 0, len(session.questions)-1)
            self.subset_id, self.subset_name = data.get('subset_id', ''), data.get('subset_name', '')
            info = data.get('student') or {}
            if isinstance(info, list):
                info = dict(zip(('student', 'class', 'grade', 'school'), info))
            self.exam_info = {key: text(value) for key, value in info.items()}
            seconds = number(data.get('timer_seconds', 0), 0, 900 * 60)
            # 早期记录保存的是绝对交卷时间，已到期的记录应立即结算。
            if row['deadline']:
                seconds = max(0, row['deadline'] - int(time.time()))
            started = datetime.fromtimestamp(row['started'])
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
            raise QuizError('无法恢复该记录，请检查题库和进度') from None
        self.bank, self.edition = row['bank'], row['edition']
        self.sid, self.revision = row['id'], row['revision']
        return session, started, seconds, bool(row['deadline'] and not seconds)

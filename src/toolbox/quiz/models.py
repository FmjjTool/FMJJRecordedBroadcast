from dataclasses import dataclass, field
from typing import List, Optional
from enum import Enum



class QuestionType(Enum):
    SINGLE_CHOICE = "单选题"
    MULTIPLE_CHOICE = "多选题"
    TRUE_FALSE = "判断题"
    FILL_BLANK = "填空题"


# 填空题匹配模式
FILL_MATCH_EXACT = "exact"      # 精确匹配（忽略首尾空格、大小写）
FILL_MATCH_FUZZY = "fuzzy"      # 模糊匹配（字符相似度 ≥ 阈值）
DEFAULT_FILL_MATCH_MODE = FILL_MATCH_EXACT
DEFAULT_FUZZY_THRESHOLD = 0.8   # 相似度阈值默认 0.8（0~1）


@dataclass
class Question:
    id: int
    question_type: QuestionType
    content: str
    options: List[str] = field(default_factory=list)
    answer: str = ""
    explanation: str = ""
    tags: List[str] = field(default_factory=list)
    attempt_count: int = 0
    correct_count: int = 0
    match_mode: str = DEFAULT_FILL_MATCH_MODE        # 填空题匹配模式：exact / fuzzy
    fuzzy_threshold: float = DEFAULT_FUZZY_THRESHOLD  # 模糊匹配相似度阈值 0~1
    score: int = 0                                    # 单题分值：0 表示未设置（按默认平均分配）

    def to_dict(self):
        return {
            'id': self.id,
            'question_type': self.question_type.value,
            'content': self.content,
            'options': self.options,
            'answer': self.answer,
            'explanation': self.explanation,
            'tags': self.tags,
            'attempt_count': self.attempt_count,
            'correct_count': self.correct_count,
            'match_mode': self.match_mode,
            'fuzzy_threshold': self.fuzzy_threshold,
            'score': self.score
        }

    @staticmethod
    def from_dict(data):
        question_type = QuestionType(data['question_type'])
        return Question(
            id=data['id'],
            question_type=question_type,
            content=data['content'],
            options=data.get('options', []),
            answer=data.get('answer', ''),
            explanation=data.get('explanation', ''),
            tags=data.get('tags', []),
            attempt_count=data.get('attempt_count', 0),
            correct_count=data.get('correct_count', 0),
            match_mode=data.get('match_mode', DEFAULT_FILL_MATCH_MODE),
            fuzzy_threshold=float(data.get('fuzzy_threshold', DEFAULT_FUZZY_THRESHOLD)),
            score=int(data.get('score', 0))
        )

    def get_accuracy(self) -> float:
        if self.attempt_count == 0:
            return 0.0
        return (self.correct_count / self.attempt_count) * 100


class QuestionBank:
    def __init__(self, name: str = "默认题库"):
        self.name = name
        self.questions: List[Question] = []
        self.key = ""  # 题库稳定标识，重命名后不变
        self.edition = None
        self.next_id = 1
        # 导入来源（xlsx / csv 原文件路径），用于"回写源文件"
        self.source_file: Optional[str] = None
        self.source_hash = ""
        self.groups = {}
        self.subset_meta = {}

    def add_question(self, question: Question):
        self.questions.append(question)

    def remove_question(self, question_id: int):
        self.questions = [q for q in self.questions if q.id != question_id]

    def get_question_by_id(self, question_id: int) -> Optional[Question]:
        for q in self.questions:
            if q.id == question_id:
                return q
        return None

    def get_questions_by_type(self, question_type: QuestionType) -> List[Question]:
        return [q for q in self.questions if q.question_type == question_type]

    def get_all_questions(self) -> List[Question]:
        return self.questions.copy()

    def __len__(self):
        return len(self.questions)

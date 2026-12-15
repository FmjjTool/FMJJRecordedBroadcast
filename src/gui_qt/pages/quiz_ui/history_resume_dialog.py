"""历史进度对话框（针对当前题库）

点击主界面「历史进度」按钮弹出：

- 若该题库有未完成的进度 → 显示「已答/总题、正确率、最后练习时间」+
  [恢复进度][重新开始][取消]
- 若该题库进度已完成（已答完全部题目）→ 仅显示 [重新开始][取消]
- 若该题库没有任何进度 → 提示「暂无保存的进度」+ [取消]

不再像旧版那样直接开始练习，而是先让用户确认。
"""
import logging
from datetime import datetime

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QPushButton, QFrame)
from PySide6.QtCore import Qt

from toolbox.quiz.progress import STATUS_COMPLETED
from .style import apply_style

logger = logging.getLogger("quiz.history_resume_dialog")


def _fmt_time(iso: str) -> str:
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return iso


class HistoryResumeDialog(QDialog):
    def __init__(self, parent, progress_service, bank):
        super().__init__(parent)
        apply_style(self)
        self.ps = progress_service
        self.bank = bank
        self.selected_record = None
        self.restart_requested = False

        self.setWindowTitle("历史进度")
        self.resize(420, 320)
        self.setModal(True)
        self._build_ui()
        self._load()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        # 题库名
        name = getattr(self.bank, 'name', '') or '(未命名题库)'
        title = QLabel(f"历史进度 · {name}")
        title.setProperty("role", "dialogTitle")
        layout.addWidget(title)

        # 进度摘要卡片
        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        self.info_label = QLabel("")
        self.info_label.setWordWrap(True)
        card_layout.addWidget(self.info_label)
        layout.addWidget(card)

        # 提示
        self.hint_label = QLabel("")
        self.hint_label.setProperty("role", "muted")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

        layout.addStretch()

        # 按钮
        bar = QHBoxLayout()
        self.resume_btn = QPushButton("恢复进度")
        self.resume_btn.setProperty("variant", "primary")
        self.resume_btn.setDefault(True)
        self.resume_btn.clicked.connect(self._on_resume)

        self.restart_btn = QPushButton("重新开始")
        self.restart_btn.clicked.connect(self._on_restart)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setProperty("variant", "ghost")
        self.cancel_btn.clicked.connect(self.reject)

        bar.addStretch()
        bar.addWidget(self.resume_btn)
        bar.addWidget(self.restart_btn)
        bar.addWidget(self.cancel_btn)
        layout.addLayout(bar)

    # ---------------- 加载 ----------------

    def _load(self):
        recs = [r for r in self.ps.list_records(bank_path=getattr(self.bank, 'key', None))
                if r.total > 0]
        if not recs:
            self.info_label.setText("该题库暂无保存的进度。\n点击「取消」可正常开始一次新练习。")
            self.hint_label.setText("")
            self.resume_btn.setVisible(False)
            self.restart_btn.setVisible(False)
            return

        rec = recs[0]  # 最近一次
        self.record = rec
        answered = rec.answered
        total = rec.total
        acc = rec.accuracy
        last = _fmt_time(rec.updated_at or rec.started_at)

        self.info_label.setText(
            f"已答：{answered} / {total} 题\n"
            f"正确率：{acc:.1f}%\n"
            f"最后练习：{last}"
        )

        completed = rec.status == STATUS_COMPLETED
        if completed:
            self.resume_btn.setVisible(False)
            self.hint_label.setText("该题库进度已完成。可选择「重新开始」从第一题做起。")
        else:
            self.resume_btn.setVisible(True)
            self.hint_label.setText("选择「恢复进度」从中断处继续，或「重新开始」另开一轮。")

    # ---------------- 操作 ----------------

    def _on_resume(self):
        self.selected_record = getattr(self, 'record', None)
        if self.selected_record is None:
            self.reject()
            return
        self.accept()

    def _on_restart(self):
        self.restart_requested = True
        self.accept()

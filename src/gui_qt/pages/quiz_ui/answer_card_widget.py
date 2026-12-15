"""答题卡面板（右侧，实时显示答题状态，支持点击跳题）"""
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QPushButton,
                             QLabel, QGridLayout, QScrollArea)
from PySide6.QtCore import Qt, Signal
from toolbox.quiz.practice_session import StudyMode


LEGEND_COLORS = {
    "idle": "#CBD5E1",
    "answered": "#F59E0B",
    "correct": "#16A34A",
    "wrong": "#DC2626",
    "current": "#2563EB",
}


class AnswerCardWidget(QWidget):
    # 点击题号 -> 请求跳转到该题（信号解耦；无连接时回退到 parent 回调）
    cardClicked = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.parent_window = parent
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = QLabel("答题卡")
        title.setProperty("role", "sectionTitle")
        title_row.addWidget(title)
        title_row.addStretch(1)
        self.summary_label = QLabel("")
        self.summary_label.setProperty("role", "muted")
        title_row.addWidget(self.summary_label)
        layout.addLayout(title_row)

        # 动态图例容器
        self.legend_widget = QWidget()
        self.legend_layout = QHBoxLayout(self.legend_widget)
        self.legend_layout.setContentsMargins(0, 0, 0, 0)
        self.legend_layout.setSpacing(10)
        layout.addWidget(self.legend_widget)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.card_container = QWidget()
        self.card_layout = QGridLayout(self.card_container)
        self.card_layout.setSpacing(6)
        self.card_layout.setContentsMargins(0, 2, 0, 0)
        self.card_layout.setAlignment(
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)

        scroll.setWidget(self.card_container)
        layout.addWidget(scroll, 1)

    def _clear_legend(self):
        while self.legend_layout.count():
            item = self.legend_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _clear_card(self):
        while self.card_layout.count():
            item = self.card_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _build_legend(self, items):
        for text, state in items:
            color = LEGEND_COLORS[state]
            lab = QLabel(f"<span style='color:{color}; font-size:11pt;'>●</span> {text}")
            lab.setProperty("role", "muted")
            self.legend_layout.addWidget(lab)
        self.legend_layout.addStretch()

    def update_card(self, card_data, study_mode=None):
        self._clear_legend()
        self._clear_card()
        self.summary_label.setText("")

        if not card_data:
            return

        answer_only = study_mode in (StudyMode.ANSWER, StudyMode.EXAM)
        answered = sum(1 for d in card_data if d.get('status') != 'unanswered')
        if answer_only:
            self.summary_label.setText(f"已做 {answered}/{len(card_data)}")
            # 答题 / 考试模式：只显示已做 / 未做，不提前暴露对错
            self._build_legend([("未做", "idle"), ("已做", "answered"), ("当前", "current")])
        else:
            correct = sum(1 for d in card_data if d.get('status') == 'correct')
            wrong = sum(1 for d in card_data if d.get('status') == 'wrong')
            self.summary_label.setText(f"对 {correct} · 错 {wrong}")
            self._build_legend([("未答", "idle"), ("正确", "correct"),
                                ("错误", "wrong"), ("当前", "current")])

        cols = 5
        for idx, data in enumerate(card_data):
            row = idx // cols
            col = idx % cols

            btn = QPushButton(str(data['index'] + 1))
            btn.setObjectName("CardButton")
            btn.setFixedSize(44, 32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(f"第 {data['index'] + 1} 题")
            btn.clicked.connect(lambda checked, i=data['index']: self.jump_to_question(i))

            if data['is_current']:
                state = "current"
            elif answer_only:
                state = "answered" if data['status'] in ('correct', 'wrong') else "idle"
            elif data['status'] == 'correct':
                state = "correct"
            elif data['status'] == 'wrong':
                state = "wrong"
            else:
                state = "idle"
            btn.setProperty("state", state)
            self.card_layout.addWidget(btn, row, col)

    def jump_to_question(self, index):
        """优先走信号；没有接收方时回退到 parent 回调（兼容旧用法）"""
        try:
            if self.receivers(self.cardClicked) > 0:
                self.cardClicked.emit(index)
                return
        except Exception:
            pass
        if self.parent_window and hasattr(self.parent_window, 'jump_to_question'):
            self.parent_window.jump_to_question(index)

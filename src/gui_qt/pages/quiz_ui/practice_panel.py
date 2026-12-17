"""答题面板（中 + 右）

负责：顶部状态栏、题目显示、选项/填空输入、结果反馈、翻页按钮、答题卡。

只处理"显示与交互"，落盘与进度保存通过信号交给外部，保持面板可独立测试。
"""
import logging

from PySide6.QtWidgets import (QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                             QPushButton, QRadioButton, QCheckBox, QLineEdit,
                             QTextEdit, QButtonGroup, QScrollArea, QMessageBox,
                             QFrame, QSizePolicy, QProgressBar)
from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QCursor

from toolbox.quiz.models import QuestionType
from toolbox.quiz.practice_session import StudyMode
from .answer_card_widget import AnswerCardWidget
from .style import repolish, set_variant

logger = logging.getLogger("quiz.practice_panel")


class _CardRadio(QRadioButton):
    """选项整行卡片都是原生单选命中区（绘制与命中同源，仍由 Qt 原生切换）。"""

    def hitButton(self, pos):
        return self.rect().contains(pos)


class _CardCheckBox(QCheckBox):
    """选项整行卡片都是原生复选命中区（绘制与命中同源，仍由 Qt 原生切换）。"""

    def hitButton(self, pos):
        return self.rect().contains(pos)


class PracticePanel(QWidget):
    """中面板（题目 + 答题）与右面板（答题卡）的组合"""

    # ---- 对外信号 ----
    answer_submitted = Signal(object, str)   # question, user_answer -> 外部落盘
    question_changed = Signal(int)           # 当前题号变化
    finish_requested = Signal()              # 结束练习
    card_jumped = Signal(int)                # 答题卡跳转
    progress_save_requested = Signal()       # 末题提示时请求立即保存进度

    def __init__(self, parent=None):
        super().__init__(parent)
        self.practice_session = None
        self.question_bank = None
        self._restoring_answer = False
        self.button_group = None
        self.checkboxes = []
        self.fill_blank_inputs = []
        self._fill_confirmed_answer = None
        self._fill_input_generation = 0

        # center / right 在本控件内构造，并挂到 self 的 QHBoxLayout。
        # ⚠️ 关键：PracticePanel 绝不能游离在布局之外，否则会以默认几何浮在
        #    窗口左上角，盖住其它控件。
        self.center = self._build_center()
        self.right = self._build_right()

        # 宽屏下限制答题区最大宽度并居中（resizeEvent 中按可用宽度调整左右边距）
        self._row = QWidget()
        inner = QHBoxLayout(self._row)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(16)
        inner.addWidget(self.center, stretch=1)
        inner.addWidget(self.right, stretch=0)

        self._outer = QHBoxLayout(self)
        self._outer.setContentsMargins(20, 16, 20, 16)
        self._outer.setSpacing(0)
        self._outer.addWidget(self._row)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        outer = getattr(self, "_outer", None)
        if outer is not None:
            side = max(20, (self.width() - 1320) // 2)
            outer.setContentsMargins(side, 16, side, 16)

    # ---------------- 构建 UI ----------------

    @staticmethod
    def _style_option(w):
        """选项卡片：占满整行、手型光标"""
        w.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        w.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        return w

    def _build_center(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Card")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        # ---- 顶部状态行：进度 / 模式 / 计时 / 自动保存 / 正确率 ----
        header = QHBoxLayout()
        header.setSpacing(8)
        self.progress_label = QLabel("第 0 / 0 题")
        self.progress_label.setProperty("role", "sectionTitle")
        header.addWidget(self.progress_label)

        self.mode_label = QLabel("—")
        self.mode_label.setProperty("role", "chip")
        header.addWidget(self.mode_label)

        self.timer_label = QLabel("剩余时间 --:--:--")
        self.timer_label.setProperty("role", "timer")
        self.timer_label.setVisible(False)
        header.addWidget(self.timer_label)

        header.addStretch(1)

        self.auto_save_label = QLabel("")
        self.auto_save_label.setProperty("role", "muted")
        self.auto_save_label.setVisible(False)
        header.addWidget(self.auto_save_label)

        self.stats_label = QLabel("")
        self.stats_label.setProperty("role", "muted")
        header.addWidget(self.stats_label)
        layout.addLayout(header)

        # 进度条：细条样式，直观显示做到第几题
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        # ---- 题型 + 做题统计 ----
        meta = QHBoxLayout()
        meta.setSpacing(8)
        self.question_type_label = QLabel("")
        self.question_type_label.setProperty("role", "typeBadge")
        self.question_type_label.setVisible(False)
        meta.addWidget(self.question_type_label)
        self.question_stat_label = QLabel("")
        self.question_stat_label.setProperty("role", "muted")
        meta.addWidget(self.question_stat_label)
        meta.addStretch(1)
        layout.addLayout(meta)

        # ---- 题目内容 ----
        self.question_content = QTextEdit()
        self.question_content.setObjectName("QuestionContent")
        self.question_content.setReadOnly(True)
        self.question_content.setFrameShape(QFrame.Shape.NoFrame)
        self.question_content.setMinimumHeight(56)
        self.question_content.setMaximumHeight(160)
        layout.addWidget(self.question_content, 0)

        # ---- 答题区（选项 / 填空输入，可滚动） ----
        self.options_widget = QWidget()
        self.options_widget.setObjectName("OptionsArea")
        self.options_layout = QVBoxLayout(self.options_widget)
        self.options_layout.setContentsMargins(0, 0, 0, 0)
        self.options_layout.setSpacing(8)
        self.options_widget.setVisible(False)

        self.answer_input_widget = QWidget()
        self.answer_input_widget.setObjectName("FillArea")
        self.answer_input_layout = QVBoxLayout(self.answer_input_widget)
        self.answer_input_layout.setContentsMargins(0, 0, 0, 0)
        self.answer_input_layout.setSpacing(10)
        self.answer_input_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.answer_input_widget.setVisible(False)

        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(0)
        holder_layout.addWidget(self.options_widget)
        holder_layout.addWidget(self.answer_input_widget)
        holder_layout.addStretch(1)

        answers_scroll = QScrollArea()
        answers_scroll.setWidgetResizable(True)
        answers_scroll.setFrameShape(QFrame.Shape.NoFrame)
        answers_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        answers_scroll.setWidget(holder)
        layout.addWidget(answers_scroll, 3)

        # ---- 结果反馈（默认隐藏，有结果时才出现） ----
        self.feedback_box = QFrame()
        self.feedback_box.setObjectName("FeedbackBox")
        self.feedback_box.setProperty("state", "info")
        fb_layout = QVBoxLayout(self.feedback_box)
        fb_layout.setContentsMargins(14, 10, 14, 10)
        fb_layout.setSpacing(4)
        self.result_label = QLabel("")
        self.result_label.setObjectName("ResultLabel")
        self.result_label.setWordWrap(True)
        fb_layout.addWidget(self.result_label)
        self.explanation_text = QTextEdit()
        self.explanation_text.setObjectName("ExplanationText")
        self.explanation_text.setReadOnly(True)
        self.explanation_text.setFrameShape(QFrame.Shape.NoFrame)
        self.explanation_text.setMaximumHeight(96)
        fb_layout.addWidget(self.explanation_text)
        self.feedback_box.setVisible(False)
        layout.addWidget(self.feedback_box)

        # ---- 末题提示（仅在最后一题继续点「下一题」时短暂出现） ----
        self.notice_label = QLabel("")
        self.notice_label.setProperty("role", "notice")
        self.notice_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.notice_label.setVisible(False)
        layout.addWidget(self.notice_label)
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self.notice_label.hide)

        # ---- 底部操作 ----
        btn = QHBoxLayout()
        btn.setSpacing(10)
        self.prev_btn = QPushButton("← 上一题")
        self.prev_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.prev_btn.clicked.connect(self.previous_question)
        btn.addWidget(self.prev_btn)
        btn.addStretch(1)

        self.submit_btn = QPushButton("提交答案")
        self.submit_btn.setProperty("variant", "primary")
        self.submit_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.submit_btn.clicked.connect(self.submit_answer)
        btn.addWidget(self.submit_btn)

        self.next_btn = QPushButton("下一题 →")
        self.next_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.next_btn.clicked.connect(self.next_question)
        btn.addWidget(self.next_btn)

        self.finish_btn = QPushButton("结束练习")
        self.finish_btn.setProperty("variant", "danger")
        self.finish_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.finish_btn.setToolTip("结束本次练习并查看结果（Esc）")
        self.finish_btn.clicked.connect(self.finish_requested.emit)
        btn.addWidget(self.finish_btn)
        layout.addLayout(btn)

        return panel

    def _build_right(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Card")
        panel.setFixedWidth(288)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        self.answer_card = AnswerCardWidget(self)
        self.answer_card.cardClicked.connect(self.jump_to_question)
        layout.addWidget(self.answer_card)
        return panel

    # ---------------- 反馈区 ----------------

    def _set_feedback(self, text: str = "", state: str = "info", explanation: str = ""):
        """显示 / 隐藏结果反馈。state: correct / wrong / info"""
        if not text:
            self.feedback_box.setVisible(False)
            self.result_label.setText("")
            self.explanation_text.clear()
            return
        self.feedback_box.setProperty("state", state)
        self.result_label.setProperty("state", state)
        repolish(self.feedback_box)
        repolish(self.result_label)
        self.result_label.setText(text)
        self.explanation_text.setText(explanation)
        self.explanation_text.setVisible(bool(explanation))
        self.feedback_box.setVisible(True)

    # ---------------- 会话注入 ----------------

    def set_session(self, session, bank=None):
        self.practice_session = session
        if bank is not None:
            self.question_bank = bank
        if session is None:
            self.clear_all()
        else:
            self.display_question()
            self.update_answer_card()

    def _hide_notice(self):
        self._notice_timer.stop()
        self.notice_label.setVisible(False)

    def show_end_hint(self):
        """已在最后一题：提示全卷已保存并引导交卷"""
        self.progress_save_requested.emit()
        self.notice_label.setText("全卷已保存，如已完成请交卷")
        self.notice_label.setVisible(True)
        self._notice_timer.start(4000)

    def clear_all(self):
        self.question_type_label.setText("")
        self.question_type_label.setVisible(False)
        self.question_stat_label.setText("")
        self.question_content.clear()
        self._hide_notice()
        self.finish_btn.setText("结束练习")
        self.finish_btn.setToolTip("结束本次练习并查看结果（Esc）")
        self._set_feedback("")
        self.progress_label.setText("第 0 / 0 题")
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.stats_label.setText("")
        self.mode_label.setText("—")
        self.timer_label.setText("剩余时间 --:--:--")
        self.timer_label.setVisible(False)
        self.auto_save_label.setVisible(False)
        self._clear_options()
        self._clear_fill_inputs()
        self.options_widget.setVisible(False)
        self.answer_input_widget.setVisible(False)
        set_variant(self.next_btn, "default")
        self.answer_card.update_card([])

    # ---------------- 显示题目 ----------------

    def display_question(self):
        if not self.practice_session:
            return
        question = self.practice_session.get_current_question()
        if not question:
            return

        self.question_type_label.setText(question.question_type.value)
        self.question_type_label.setVisible(True)
        self._hide_notice()
        if question.attempt_count > 0:
            stat = f"已做 {question.attempt_count} 次 · 正确率 {question.get_accuracy():.1f}%"
        else:
            stat = "尚未做过"
        self.question_stat_label.setText(stat)

        study_mode = self.practice_session.study_mode
        if study_mode == StudyMode.MEMORIZE:
            text = f"{question.content}\n\n【答案】{question.answer}"
            if question.explanation:
                text += f"\n\n【解析】{question.explanation}"
            self.question_content.setText(text)
        else:
            self.question_content.setText(question.content)

        self._clear_options()
        self._clear_fill_inputs()
        self._set_feedback("")

        if question.question_type == QuestionType.SINGLE_CHOICE:
            self.answer_input_widget.hide()
            self.options_widget.show()
            self.button_group = QButtonGroup()
            for option in question.options:
                radio = self._style_option(_CardRadio(option))
                if study_mode != StudyMode.MEMORIZE:
                    radio.toggled.connect(self.on_answer_changed)
                self.button_group.addButton(radio)
                self.options_layout.addWidget(radio)
                if study_mode == StudyMode.MEMORIZE:
                    radio.setEnabled(False)

        elif question.question_type == QuestionType.MULTIPLE_CHOICE:
            self.answer_input_widget.hide()
            self.options_widget.show()
            self.checkboxes = []
            for option in question.options:
                cb = self._style_option(_CardCheckBox(option))
                if study_mode != StudyMode.MEMORIZE:
                    cb.toggled.connect(self.on_answer_changed)
                self.checkboxes.append(cb)
                self.options_layout.addWidget(cb)
                if study_mode == StudyMode.MEMORIZE:
                    cb.setEnabled(False)

        elif question.question_type == QuestionType.TRUE_FALSE:
            self.answer_input_widget.hide()
            self.options_widget.show()
            self.button_group = QButtonGroup()
            for option in ["对", "错"]:
                radio = self._style_option(_CardRadio(option))
                if study_mode != StudyMode.MEMORIZE:
                    radio.toggled.connect(self.on_answer_changed)
                self.button_group.addButton(radio)
                self.options_layout.addWidget(radio)
                if study_mode == StudyMode.MEMORIZE:
                    radio.setEnabled(False)

        else:
            self.options_widget.hide()
            self.answer_input_widget.show()
            blank_count = question.answer.count('|') + 1 if '|' in question.answer else 1
            self.fill_blank_inputs = []
            for i in range(blank_count):
                row = QHBoxLayout()
                row.setSpacing(10)
                label = QLabel(f"第 {i+1} 空")
                label.setProperty("role", "fieldLabel")
                label.setFixedWidth(48)
                edit = QLineEdit()
                edit.setPlaceholderText(f"请输入第 {i+1} 个空的答案")
                if study_mode != StudyMode.MEMORIZE:
                    edit.returnPressed.connect(self._on_fill_return_pressed)
                if study_mode in (StudyMode.ANSWER, StudyMode.EXAM, StudyMode.PRACTICE):
                    generation = self._fill_input_generation
                    question_id = question.id
                    edit.editingFinished.connect(
                        lambda qid=question_id, gen=generation:
                            self._queue_fill_blank_save(qid, gen))
                if study_mode == StudyMode.MEMORIZE:
                    edit.setEnabled(False)
                row.addWidget(label)
                row.addWidget(edit, 1)
                self.answer_input_layout.addLayout(row)
                self.fill_blank_inputs.append(edit)

        # 回填答案 / 结果
        if study_mode == StudyMode.MEMORIZE:
            self.restore_answer_selection(question, question.answer)
        else:
            user_answer = self.practice_session.get_user_answer(question.id)
            if user_answer:
                self.restore_answer_selection(question, user_answer)
                if study_mode == StudyMode.PRACTICE:
                    self.show_answer_result(user_answer)

        # 提交按钮可见性：摸题 / 背题需要手动提交，其余模式即选即存
        show_submit = study_mode not in (StudyMode.ANSWER, StudyMode.EXAM, StudyMode.MEMORIZE)
        self.submit_btn.setEnabled(show_submit)
        self.submit_btn.setVisible(show_submit)
        set_variant(self.next_btn, "default" if show_submit else "primary")
        if study_mode in (StudyMode.ANSWER, StudyMode.EXAM):
            self.finish_btn.setText("交卷")
            self.finish_btn.setToolTip("交卷并查看成绩（Esc）")
        else:
            self.finish_btn.setText("结束练习")
            self.finish_btn.setToolTip("结束本次练习并查看结果（Esc）")

        current, total = self.practice_session.get_progress()
        self.progress_label.setText(f"第 {current} / {total} 题")
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(current)

        if study_mode in (StudyMode.ANSWER, StudyMode.EXAM):
            self.stats_label.setText("")
        else:
            stats = self.practice_session.get_statistics()
            self.stats_label.setText(
                f"正确率 {stats['accuracy']:.1f}% ({stats['correct']}/{stats['answered']})")

        self.question_changed.emit(self.practice_session.current_index)

    def _clear_options(self):
        while self.options_layout.count():
            item = self.options_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.checkboxes = []
        self.button_group = None

    def _clear_fill_inputs(self):
        self._fill_input_generation += 1
        self._fill_confirmed_answer = None
        while self.answer_input_layout.count():
            item = self.answer_input_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    child = item.layout().takeAt(0)
                    if child.widget():
                        child.widget().deleteLater()
        self.fill_blank_inputs = []

    # ---------------- 作答 ----------------

    def on_answer_changed(self):
        if not self.practice_session or self._restoring_answer:
            return
        question = self.practice_session.get_current_question()
        if not question:
            return

        study_mode = self.practice_session.study_mode
        if study_mode not in (StudyMode.ANSWER, StudyMode.EXAM, StudyMode.PRACTICE):
            return

        user_answer = self.get_user_input()
        if not user_answer:
            return
        if self.practice_session.get_user_answer(question.id) == user_answer:
            return  # 答案未变，跳过，避免重复提交导致统计失真

        self.practice_session.submit_answer(user_answer)
        if (study_mode == StudyMode.PRACTICE
                and question.question_type != QuestionType.MULTIPLE_CHOICE):
            self.show_answer_result(user_answer)
        self.update_answer_card()
        self.answer_submitted.emit(question, user_answer)

    def on_fill_blank_changed(self):
        """保存当前填空答案；组内切换焦点时由调用方跳过。"""
        if not self.practice_session or self._restoring_answer:
            return
        question = self.practice_session.get_current_question()
        if not question or question.question_type != QuestionType.FILL_BLANK:
            return
        if self.practice_session.study_mode not in (
                StudyMode.ANSWER, StudyMode.EXAM, StudyMode.PRACTICE):
            return

        user_answer = self.get_user_input()
        if not user_answer:
            return
        if self.practice_session.get_user_answer(question.id) == user_answer:
            return
        self.practice_session.submit_answer(user_answer)
        if self.practice_session.study_mode == StudyMode.PRACTICE:
            self.show_answer_result(user_answer)
        self.update_answer_card()
        self.answer_submitted.emit(question, user_answer)

    def _queue_fill_blank_save(self, question_id: int, generation: int):
        """等焦点切换完成后判断是否已离开整组输入框。"""
        QTimer.singleShot(
            0, lambda qid=question_id, gen=generation:
                self._save_fill_blank_if_focus_left(qid, gen))

    def _save_fill_blank_if_focus_left(self, question_id: int, generation: int):
        if generation != self._fill_input_generation or not self.practice_session:
            return
        question = self.practice_session.get_current_question()
        if not question or question.id != question_id:
            return
        if QApplication.focusWidget() in self.fill_blank_inputs:
            return
        self.on_fill_blank_changed()

    def save_current_fill_answer(self):
        """在翻页或交卷前同步保存，避免延迟失焦回调丢失当前答案。"""
        if not self.practice_session:
            return
        question = self.practice_session.get_current_question()
        if question and question.question_type == QuestionType.FILL_BLANK:
            self.on_fill_blank_changed()

    def restore_answer_selection(self, question, user_answer):
        self._restoring_answer = True
        try:
            if question.question_type == QuestionType.SINGLE_CHOICE:
                for btn in self.button_group.buttons():
                    if btn.text().split('.')[0].strip() == user_answer:
                        btn.setChecked(True)
                        break
            elif question.question_type == QuestionType.MULTIPLE_CHOICE:
                for cb in self.checkboxes:
                    if cb.text().split('.')[0].strip() in user_answer:
                        cb.setChecked(True)
            elif question.question_type == QuestionType.TRUE_FALSE:
                for btn in self.button_group.buttons():
                    if btn.text() == user_answer:
                        btn.setChecked(True)
                        break
            elif question.question_type == QuestionType.FILL_BLANK:
                answers = user_answer.split('|') if '|' in user_answer else [user_answer]
                for i, field in enumerate(self.fill_blank_inputs):
                    if i < len(answers):
                        field.setText(answers[i])
        finally:
            self._restoring_answer = False

    def get_user_input(self) -> str:
        if not self.practice_session:
            return ""
        question = self.practice_session.get_current_question()
        if not question:
            return ""

        if question.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.TRUE_FALSE):
            selected = self.button_group.checkedButton() if self.button_group else None
            if not selected:
                return ""
            text = selected.text()
            if question.question_type == QuestionType.TRUE_FALSE:
                return text
            return text.split('.')[0].strip()

        if question.question_type == QuestionType.MULTIPLE_CHOICE:
            picked = [cb.text().split('.')[0].strip()
                      for cb in self.checkboxes if cb.isChecked()]
            return ''.join(sorted(picked))

        answers = [f.text().strip() for f in self.fill_blank_inputs]
        return '|'.join(answers) if any(answers) else ""

    def submit_answer(self):
        if not self.practice_session:
            return
        question = self.practice_session.get_current_question()
        if not question:
            return

        study_mode = self.practice_session.study_mode
        if study_mode != StudyMode.PRACTICE and self.practice_session.is_answered(question.id):
            QMessageBox.information(self, "提示", "该题已提交过答案！")
            return

        user_answer = self.get_user_input()
        if not user_answer:
            QMessageBox.warning(self, "警告", "请先选择或输入答案！")
            return

        self.practice_session.submit_answer(user_answer)

        if study_mode in (StudyMode.PRACTICE, StudyMode.MEMORIZE):
            self.show_answer_result(user_answer)
        else:
            self._set_feedback("已记录答案", "info")

        if study_mode in (StudyMode.ANSWER, StudyMode.EXAM):
            self.stats_label.setText("")
        else:
            stats = self.practice_session.get_statistics()
            self.stats_label.setText(
                f"正确率 {stats['accuracy']:.1f}% ({stats['correct']}/{stats['answered']})")

        self.update_answer_card()
        self.answer_submitted.emit(question, user_answer)

    def show_answer_result(self, user_answer: str):
        question = self.practice_session.get_current_question()
        if not question:
            return
        is_correct = self.practice_session._check_answer(question, user_answer)
        explanation = f"解析: {question.explanation}" if question.explanation else "暂无解析"
        if is_correct:
            self._set_feedback("✓ 回答正确！", "correct", explanation)
        else:
            self._set_feedback(f"✗ 回答错误！正确答案: {question.answer}", "wrong", explanation)

    # ---------------- 翻页 ----------------

    def next_question(self):
        if not self.practice_session:
            return
        self.save_current_fill_answer()
        # 已是最后一题：不再翻页，提示保存并可交卷
        if self.practice_session.current_index >= len(self.practice_session.questions) - 1:
            self.show_end_hint()
            return
        if self.practice_session.next_question():
            self.question_changed.emit(self.practice_session.current_index)
            self.display_question()
            self.update_answer_card()

    def previous_question(self):
        if not self.practice_session:
            return
        self.save_current_fill_answer()
        if self.practice_session.previous_question():
            self.question_changed.emit(self.practice_session.current_index)
            self.display_question()
            self.update_answer_card()

    def jump_to_question(self, index: int):
        if not self.practice_session:
            return
        self.save_current_fill_answer()
        if self.practice_session.jump_to_question(index):
            self.question_changed.emit(index)
            self.display_question()
            self.update_answer_card()

    def update_answer_card(self):
        if not self.practice_session:
            return
        self.answer_card.update_card(
            self.practice_session.get_answer_card_data(),
            self.practice_session.study_mode)

    # ---------------- 状态显示 ----------------

    def set_mode_text(self, text: str):
        self.mode_label.setText(text)

    def set_timer_text(self, text: str, visible: bool = True):
        self.timer_label.setText(text)
        self.timer_label.setVisible(visible)

    def set_auto_save_text(self, text: str, visible: bool = True):
        self.auto_save_label.setText(text)
        self.auto_save_label.setVisible(visible)

    # ---------------- 快捷键支持（供 MainWindow 调用）----------------

    def select_option(self, index: int):
        """快捷键选择第 index 个选项（0-based）"""
        if not self.practice_session:
            return
        q = self.practice_session.get_current_question()
        if not q:
            return
        if q.question_type == QuestionType.SINGLE_CHOICE or q.question_type == QuestionType.TRUE_FALSE:
            buttons = self.button_group.buttons() if self.button_group else []
            if index < len(buttons):
                buttons[index].setChecked(True)
        elif q.question_type == QuestionType.MULTIPLE_CHOICE:
            if index < len(self.checkboxes):
                cb = self.checkboxes[index]
                cb.setChecked(not cb.isChecked())

    def select_true(self):
        self.select_option(0)

    def select_false(self):
        self.select_option(1)

    def _on_fill_return_pressed(self):
        """多空依次聚焦，末空确认后再次回车切题；单空保持提交/切题。"""
        if not self.practice_session:
            return
        if len(self.fill_blank_inputs) > 1:
            field = self.sender()
            if field in self.fill_blank_inputs[:-1]:
                self.fill_blank_inputs[self.fill_blank_inputs.index(field) + 1].setFocus()
                return
            answer = self.get_user_input()
            if answer and answer == self._fill_confirmed_answer:
                self.next_question()
            elif answer:
                self.on_fill_blank_changed()
                self._fill_confirmed_answer = answer
            return
        q = self.practice_session.get_current_question()
        if q and self.practice_session.is_answered(q.id):
            self.next_question()
        else:
            self.submit_answer()

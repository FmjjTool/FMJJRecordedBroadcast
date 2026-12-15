from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QLineEdit, QTextEdit, QComboBox, QPushButton,
                             QGroupBox, QMessageBox, QGridLayout, QDoubleSpinBox,
                             QSpinBox)
from PySide6.QtCore import Qt
from toolbox.quiz.models import (Question, QuestionType,
                      FILL_MATCH_EXACT, FILL_MATCH_FUZZY,
                      DEFAULT_FILL_MATCH_MODE, DEFAULT_FUZZY_THRESHOLD)
from .style import apply_style


class QuestionEditorDialog(QDialog):
    """题目编辑对话框"""
    
    def __init__(self, parent=None, question=None):
        super().__init__(parent)
        apply_style(self)
        self.question = question
        self.is_edit_mode = question is not None
        self.init_ui()
        
        if self.is_edit_mode:
            self.load_question_data()
    
    def init_ui(self):
        self.setWindowTitle("编辑题目" if self.is_edit_mode else "添加题目")
        self.setMinimumWidth(700)
        self.setMinimumHeight(600)
        
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        # 题型选择
        type_layout = QHBoxLayout()
        type_layout.addWidget(QLabel("题型:"))
        self.type_combo = QComboBox()
        self.type_combo.addItems(["单选题", "多选题", "判断题", "填空题"])
        self.type_combo.currentIndexChanged.connect(self.on_type_changed)
        type_layout.addWidget(self.type_combo)
        type_layout.addStretch()
        layout.addLayout(type_layout)
        
        # 题目内容
        layout.addWidget(QLabel("题目内容:"))
        self.content_edit = QTextEdit()
        self.content_edit.setMaximumHeight(100)
        layout.addWidget(self.content_edit)
        
        # 选项区域
        self.options_group = QGroupBox("选项 (选择题需要填写)")
        options_layout = QGridLayout()
        self.options_group.setLayout(options_layout)
        
        self.option_edits = {}
        for i, key in enumerate(['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H']):
            row = i // 2
            col = (i % 2) * 2
            options_layout.addWidget(QLabel(f"{key}:"), row, col)
            edit = QLineEdit()
            self.option_edits[key] = edit
            options_layout.addWidget(edit, row, col + 1)
        
        layout.addWidget(self.options_group)
        
        # 答案
        answer_layout = QHBoxLayout()
        answer_layout.addWidget(QLabel("答案:"))
        self.answer_edit = QLineEdit()
        self.answer_edit.setPlaceholderText("单选:A 多选:ABC 判断:对/错 填空:答案文本")
        answer_layout.addWidget(self.answer_edit)
        layout.addLayout(answer_layout)
        
        # 解析
        layout.addWidget(QLabel("解析:"))
        self.explanation_edit = QTextEdit()
        self.explanation_edit.setMaximumHeight(80)
        layout.addWidget(self.explanation_edit)
        
        # 标签
        tags_layout = QHBoxLayout()
        tags_layout.addWidget(QLabel("标签:"))
        self.tags_edit = QLineEdit()
        self.tags_edit.setPlaceholderText("多个标签用逗号分隔")
        tags_layout.addWidget(self.tags_edit)
        layout.addLayout(tags_layout)

        # 填空匹配（仅填空题可见）
        self.match_group = QGroupBox("填空匹配（仅填空题）")
        match_layout = QHBoxLayout()
        match_layout.addWidget(QLabel("匹配模式:"))
        self.match_mode_combo = QComboBox()
        self.match_mode_combo.addItems(["精确匹配", "模糊匹配"])
        self.match_mode_combo.currentTextChanged.connect(self._on_match_mode_changed)
        match_layout.addWidget(self.match_mode_combo)
        match_layout.addWidget(QLabel("相似度阈值:"))
        self.match_threshold_spin = QDoubleSpinBox()
        self.match_threshold_spin.setRange(0.0, 1.0)
        self.match_threshold_spin.setSingleStep(0.05)
        self.match_threshold_spin.setDecimals(2)
        self.match_threshold_spin.setValue(DEFAULT_FUZZY_THRESHOLD)
        self.match_threshold_spin.setEnabled(False)
        match_layout.addWidget(self.match_threshold_spin)
        self.match_group.setLayout(match_layout)
        self.match_group.setVisible(False)  # 默认非填空，隐藏
        layout.addWidget(self.match_group)

        # 分值（0 = 未设置，练习时自动平分剩余分数）
        score_layout = QHBoxLayout()
        score_layout.addWidget(QLabel("本题分值:"))
        self.score_spin = QSpinBox()
        self.score_spin.setRange(0, 99999)
        self.score_spin.setValue(0)
        self.score_spin.setSpecialValueText("自动（平分）")
        self.score_spin.setToolTip(
            "0 表示不单独设分值，练习时与其他未设分值的题目平分剩余分数。")
        score_layout.addWidget(self.score_spin)
        score_layout.addStretch()
        layout.addLayout(score_layout)

        # 按钮
        button_layout = QHBoxLayout()
        button_layout.addStretch()
        self.save_btn = QPushButton("保存")
        self.cancel_btn = QPushButton("取消")
        self.save_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)
        button_layout.addWidget(self.save_btn)
        button_layout.addWidget(self.cancel_btn)
        layout.addLayout(button_layout)
    
    def on_type_changed(self, index):
        """题型改变时更新UI"""
        # 判断题和填空题不需要选项
        is_choice = index in [0, 1]  # 单选或多选
        self.options_group.setVisible(is_choice)
        # 填空匹配设置仅填空题可见
        self.match_group.setVisible(index == 3)  # 填空题

    def _on_match_mode_changed(self, text):
        self.match_threshold_spin.setEnabled(text == "模糊匹配")

    def _get_match_mode(self) -> str:
        return FILL_MATCH_FUZZY if self.match_mode_combo.currentText() == "模糊匹配" \
            else FILL_MATCH_EXACT
    
    def load_question_data(self):
        """加载题目数据到表单"""
        if not self.question:
            return
        
        # 设置题型
        type_map = {
            QuestionType.SINGLE_CHOICE: 0,
            QuestionType.MULTIPLE_CHOICE: 1,
            QuestionType.TRUE_FALSE: 2,
            QuestionType.FILL_BLANK: 3
        }
        self.type_combo.setCurrentIndex(type_map.get(self.question.question_type, 0))
        
        # 设置题目内容
        self.content_edit.setPlainText(self.question.content)
        
        # 设置选项
        for option in self.question.options:
            if '. ' in option:
                key, value = option.split('. ', 1)
                if key in self.option_edits:
                    self.option_edits[key].setText(value)
        
        # 设置答案
        self.answer_edit.setText(self.question.answer)
        
        # 设置解析
        self.explanation_edit.setPlainText(self.question.explanation)
        
        # 设置标签
        if self.question.tags:
            self.tags_edit.setText(','.join(self.question.tags))

        # 设置填空匹配
        self.match_mode_combo.setCurrentText(
            "模糊匹配" if getattr(self.question, 'match_mode', DEFAULT_FILL_MATCH_MODE)
            == FILL_MATCH_FUZZY else "精确匹配")
        self.match_threshold_spin.setValue(
            float(getattr(self.question, 'fuzzy_threshold', DEFAULT_FUZZY_THRESHOLD)))

        # 设置分值
        self.score_spin.setValue(int(getattr(self.question, 'score', 0) or 0))
    
    def get_question_data(self):
        """从表单获取题目数据"""
        # 题型
        type_map = {
            0: QuestionType.SINGLE_CHOICE,
            1: QuestionType.MULTIPLE_CHOICE,
            2: QuestionType.TRUE_FALSE,
            3: QuestionType.FILL_BLANK
        }
        q_type = type_map[self.type_combo.currentIndex()]
        
        # 题目内容
        content = self.content_edit.toPlainText().strip()
        if not content:
            QMessageBox.warning(self, "提示", "请输入题目内容")
            return None
        
        # 选项
        options = []
        if q_type in [QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE]:
            for key in ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H']:
                value = self.option_edits[key].text().strip()
                if value:
                    options.append(f"{key}. {value}")
            
            if len(options) < 2:
                QMessageBox.warning(self, "提示", "选择题至少需要2个选项")
                return None
        
        # 答案
        answer = self.answer_edit.text().strip()
        if not answer:
            QMessageBox.warning(self, "提示", "请输入答案")
            return None
        
        # 解析
        explanation = self.explanation_edit.toPlainText().strip()
        
        # 标签
        tags = []
        tags_text = self.tags_edit.text().strip()
        if tags_text:
            tags = [t.strip() for t in tags_text.split(',') if t.strip]

        # 填空匹配（仅填空题有意义，其它题型用默认值）
        if q_type == QuestionType.FILL_BLANK:
            match_mode = self._get_match_mode()
            fuzzy_threshold = self.match_threshold_spin.value()
        else:
            match_mode = DEFAULT_FILL_MATCH_MODE
            fuzzy_threshold = DEFAULT_FUZZY_THRESHOLD

        return {
            'question_type': q_type,
            'content': content,
            'options': options,
            'answer': answer,
            'explanation': explanation,
            'tags': tags,
            'match_mode': match_mode,
            'fuzzy_threshold': fuzzy_threshold,
            'score': int(self.score_spin.value())
        }

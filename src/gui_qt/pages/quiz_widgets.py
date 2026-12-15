"""刷题页的原生表单和短操作对话框。"""
from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QKeySequence, QPalette
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QFrame, QHBoxLayout, QKeySequenceEdit, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from gui_qt.navigation import line_icon
from gui_qt.theme import current_palette
from toolbox import quiz


def label(value='', role='', wrap=False):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(value)
    widget.setWordWrap(wrap)
    if role:
        widget.setProperty('role', role)
    return widget


def row(*widgets):
    layout = QHBoxLayout()
    layout.setSpacing(8)
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def card():
    panel = QFrame()
    panel.setProperty('variant', 'card')
    body = QVBoxLayout(panel)
    body.setContentsMargins(12, 12, 12, 12)
    body.setSpacing(10)
    return panel, body


def scroll(content):
    area = QScrollArea()
    area.setFrameShape(QFrame.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(content)
    return area


def combo(options=()):
    field = QComboBox()
    field.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    field.setMinimumContentsLength(4)
    field.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    field.addItems(options)
    return field


def spin(low, high, value, suffix=''):
    field = QSpinBox()
    field.setRange(low, high)
    field.setValue(value)
    field.setSuffix(suffix)
    return field


def attach_menu(widget, menu):
    widget.setProperty('menuButton', True)
    widget.setMenu(menu)
    # 在 Qt 原生菜单箭头旁为图标和最后一个字留出空间。
    widget.setMinimumWidth(widget.sizeHint().width() + 12)


def set_icon(button):
    role = QPalette.HighlightedText if button.property('variant') == 'primary' else QPalette.ButtonText
    button.setIcon(line_icon(button.property('quizIcon'), current_palette().color(role).name(), 16))
    button.setIconSize(QSize(16, 16))


def button(title, callback=None, icon=None, variant='secondary'):
    widget = QPushButton(title)
    widget.setProperty('variant', variant)
    if icon:
        widget.setProperty('quizIcon', icon)
        set_icon(widget)
    if callback:
        widget.clicked.connect(lambda: callback())
    return widget


def check_item(view, title, value, checked=False):
    item = QListWidgetItem(title)
    item.setData(Qt.UserRole, value)
    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
    item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
    view.addItem(item)
    return item


def checked_items(view):
    return [item.data(Qt.UserRole) for i in range(view.count())
            if (item := view.item(i)).checkState() == Qt.Checked]


def confirm(parent, title, effect, verb):
    box = QMessageBox(parent)
    box.setWindowTitle('刷题工具')
    box.setTextFormat(Qt.PlainText)
    box.setText(title)
    box.setInformativeText(effect)
    cancel = box.addButton('取消', QMessageBox.RejectRole)
    action = box.addButton(verb, QMessageBox.DestructiveRole)
    action.setProperty('variant', 'danger')
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    accepted = box.clickedButton() == action
    box.deleteLater()
    return accepted


class Form(QDialog):
    """提交时校验，错误保留表单内容。"""

    def __init__(self, parent, title, verb='保存'):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(420, 300)
        self.resize(QSize(720, 520).boundedTo(parent.window().size()).boundedTo(self.screen().availableSize()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        body = QWidget()
        self.form = QFormLayout(body)
        self.form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.form.setSpacing(10)
        layout.addWidget(scroll(body), 1)
        self.error = label(wrap=True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox()
        buttons.addButton('取消', QDialogButtonBox.RejectRole)
        ok = buttons.addButton(verb, QDialogButtonBox.AcceptRole)
        ok.setProperty('variant', 'primary')
        ok.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._snapshot = None

    def ask(self, read, *, track=False):
        self._read = read
        if track:
            self._snapshot = self.fields()
        try:
            return self.value if self.exec() else None
        finally:
            self.deleteLater()

    def accept(self):
        try:
            self.value = self._read()
        except quiz.ERRORS as exc:
            self.error.setText(str(exc))
            self.error.show()
            return
        super().accept()

    def reject(self):
        if self._snapshot is not None and self.fields() != self._snapshot:
            if not confirm(self, '放弃本次修改？', '未保存的修改将丢失。', '放弃修改'):
                return
        super().reject()


def ask_name(parent, title, initial='', verb='保存', optional=False):
    dialog = Form(parent, title, verb)
    edit = QLineEdit(initial)
    edit.setMaxLength(80)
    edit.setPlaceholderText('留空移出分类' if optional else '请输入名称')
    edit.selectAll()
    dialog.resize(dialog.width(), 300)
    dialog.form.addRow('名称', edit)
    return dialog.ask(lambda: quiz.text(edit.text(), required=not optional))


def ask_sheets(parent, names):
    dialog = Form(parent, '选择要合并导入的工作表', '读取')
    view = QListWidget()
    for name in names:
        check_item(view, name, name, True)
    dialog.form.addRow(view)

    def selected():
        if not (values := checked_items(view)):
            raise quiz.QuizError('请至少选择一张工作表')
        return values

    return dialog.ask(selected)


def ask_student(parent):
    dialog = Form(parent, '考试信息', '开始考试')
    fields = []
    for key in ('姓名', '班级', '年级', '学校'):
        edit = QLineEdit()
        edit.setMaxLength(40)
        if not fields:
            edit.setText('默认考试人')
            edit.selectAll()
        else:
            edit.setPlaceholderText('选填')
        fields.append(edit)
        dialog.form.addRow(key, edit)
    dialog.form.addRow(label('信息会保留在本次练习和导出的成绩单中。限时考试离开页面仍会计时。', 'muted', True))
    return dialog.ask(lambda: tuple(quiz.text(f.text(), 40, required=i == 0) for i, f in enumerate(fields)))


def edit_scores(parent, bank):
    dialog = Form(parent, '按题型设置每题分值')
    fields = {}
    for kind in quiz.TYPES:
        if any(q.question_type == kind for q in bank.questions):
            check = QCheckBox(kind)
            value = spin(0, quiz.MAX_SCORE, 0, ' 分')
            value.setSpecialValueText('自动分配')
            value.setEnabled(False)
            check.toggled.connect(value.setEnabled)
            dialog.form.addRow(check, value)
            fields[kind] = check, value
    dialog.form.addRow(label('只修改勾选的题型。自动分配会平分剩余分值，指定分值超过总分时按比例缩减。', 'muted', True))

    def read():
        scores = {k: v.value() for k, (c, v) in fields.items() if c.isChecked()}
        if not scores:
            raise quiz.QuizError('请至少勾选一种题型')
        return scores

    return dialog.ask(read)


def edit_shortcuts(parent, values, warning=''):
    dialog = Form(parent, '练习快捷键')
    if warning:
        dialog.form.addRow(label(warning, wrap=True))
    edits = {}
    for action, key in values.items():
        edit = QKeySequenceEdit(QKeySequence(key))
        edit.setMaximumSequenceLength(1)
        edit.setClearButtonEnabled(True)
        edits[action] = edit
        dialog.form.addRow(action, edit)

    def reset():
        for action, edit in edits.items():
            edit.setKeySequence(QKeySequence(quiz.DEFAULT_KEYS[action]))

    dialog.form.addRow(button('恢复默认', reset))
    return dialog.ask(lambda: quiz.shortcuts({a: e.keySequence().toString() for a, e in edits.items()}))


class QuestionEditor(Form):
    def __init__(self, parent, question=None):
        super().__init__(parent, '编辑题目' if question else '新增题目')
        self.kind = combo(quiz.TYPES)
        self.content = QPlainTextEdit()
        self.content.setPlaceholderText('请输入题干')
        self.options = QPlainTextEdit()
        self.options.setPlaceholderText('每行一个选项，无需写字母，支持 2 到 8 项')
        self.explanation = QPlainTextEdit()
        for field, height in ((self.content, 82), (self.options, 120), (self.explanation, 72)):
            field.setMinimumHeight(height)
            field.setMaximumHeight(height + 36)
        self.answer = QLineEdit()
        self.answer.setMaxLength(quiz.MAX_ANSWER)
        self.score = spin(0, quiz.MAX_SCORE, 0, ' 分')
        self.score.setSpecialValueText('自动分配')
        self.match = combo(('精确匹配', '模糊匹配'))
        self.threshold = QDoubleSpinBox()
        self.threshold.setRange(0.01, 1)
        self.threshold.setSingleStep(0.05)
        self.threshold.setValue(0.8)
        if question:
            self.kind.setCurrentText(question.question_type)
            self.content.setPlainText(question.content)
            self.options.setPlainText('\n'.join(question.options))
            self.explanation.setPlainText(question.explanation)
            self.answer.setText(question.answer)
            self.score.setValue(question.score)
            self.match.setCurrentIndex(int(question.match_mode == 'fuzzy'))
            self.threshold.setValue(question.fuzzy_threshold)
        for key, widget in (('题型', self.kind), ('题目', self.content), ('选项', self.options),
                            ('答案', self.answer), ('匹配方式', self.match), ('相似度', self.threshold),
                            ('解析', self.explanation), ('分值', self.score)):
            self.form.addRow(key, widget)
        self.kind.currentIndexChanged.connect(self._sync)
        self.match.currentIndexChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        kind = self.kind.currentText()
        self.form.setRowVisible(self.options, kind in (quiz.SINGLE, quiz.MULTI))
        self.form.setRowVisible(self.match, kind == quiz.FILL)
        self.form.setRowVisible(self.threshold, kind == quiz.FILL and self.match.currentIndex() == 1)
        self.answer.setPlaceholderText({quiz.SINGLE: '如 B', quiz.MULTI: '如 AC', quiz.JUDGE: '对或错',
                                        quiz.FILL: '多空用 | 分隔，如 12|365'}[kind])

    def fields(self):
        return dict(question_type=self.kind.currentText(), content=self.content.toPlainText(),
                    options=self.options.toPlainText().strip().splitlines(), answer=self.answer.text(),
                    explanation=self.explanation.toPlainText(), score=self.score.value(),
                    match_mode='fuzzy' if self.match.currentIndex() else 'exact',
                    fuzzy_threshold=self.threshold.value())

    def read_question(self):
        def read():
            values = self.fields()
            quiz.Question.parse(1, values)
            return values

        return self.ask(read, track=True)

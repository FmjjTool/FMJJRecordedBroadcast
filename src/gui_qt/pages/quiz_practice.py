"""刷题的作答区和答题卡。计时、判题和持久化只通过刷题用例执行。"""
from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QPalette, QShortcut, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLineEdit, QListWidget, QMenu,
    QProgressBar, QRadioButton, QSizePolicy, QVBoxLayout, QWidget,
)

from gui_qt.theme import current_palette
from toolbox import quiz
from .quiz_widgets import attach_menu, button, card, confirm, label, row, scroll


def _wrapped(text, font, width):
    # 换行仍交给标准按钮自身绘制、命中、聚焦和切换，保留题面中的 & 字符。
    lines = []
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    for paragraph in text.split('\n'):
        encoded = paragraph.encode('utf-16-le')
        layout = QTextLayout(paragraph, font)
        layout.setTextOption(opt)
        layout.beginLayout()
        while (line := layout.createLine()).isValid():
            line.setLineWidth(max(width, 60))
            start = line.textStart()
            lines.append(encoded[start*2:(start+line.textLength())*2].decode('utf-16-le'))
        layout.endLayout()
    return '\n'.join(lines).replace('&', '&&')


class PracticeView(QWidget):
    def __init__(self, page):
        super().__init__()
        self.page = page
        self.session = None
        self.controls = {}
        self.blanks = []
        self.keys = []
        self.dirty = False
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self._tick)
        self.autosave = QTimer(self, interval=10000)
        self.autosave.timeout.connect(self.persist)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        self.back = button('保存退出', self.leave, 'arrow_left')
        self.title = label(role='sectionTitle')
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.clock = label(role='sectionTitle')
        self.finish_button = button('交卷', self.finish, 'check', 'primary')
        self.export = button('导出成绩', icon='download')
        menu = QMenu(self.export)
        menu.addAction('Excel 答题明细', lambda: page.export_result('.xlsx'))
        menu.addAction('PNG 成绩单', lambda: page.export_result('.png'))
        attach_menu(self.export, menu)
        head = row(self.back, self.title, self.clock, self.finish_button, self.export)
        head.setStretch(1, 1)
        root.addLayout(head)
        self.summary = label(role='sectionTitle', wrap=True)
        root.addWidget(self.summary)
        center = QHBoxLayout()
        center.setSpacing(12)
        root.addLayout(center, 1)
        paper, body = card()
        center.addWidget(paper, 1)
        self.counter = label(role='muted')
        self.save_state = label(role='caption')
        body.addLayout(row(self.counter, None, self.save_state))
        self.area = scroll(QWidget())
        self.area.viewport().installEventFilter(self)
        body.addWidget(self.area, 1)
        self.prev = button('上一题', lambda: self.step(-1), 'skip_prev')
        self.next = button('下一题', lambda: self.step(1), 'skip_next')
        self.submit = button('提交答案', self.submit_answer, variant='primary')
        body.addLayout(row(self.prev, None, self.submit, self.next))
        sidebar, side = card()
        sidebar.setMinimumWidth(144)
        sidebar.setMaximumWidth(196)
        center.addWidget(sidebar)
        side.addWidget(label('答题卡', 'sectionTitle'))
        self.count = label(role='muted')
        side.addWidget(self.count)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(8)
        side.addWidget(self.progress)
        self.sheet = QListWidget()
        self.sheet.setUniformItemSizes(True)
        self.sheet.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sheet.setSpacing(2)
        self.sheet.currentRowChanged.connect(self.jump)
        side.addWidget(self.sheet, 1)

    def open_session(self, session, keys):
        self.session = session
        self.dirty = False
        self.save_state.setText('')
        self.title.setText(f'{session.name}  ·  {session.mode}')
        self.progress.setRange(0, len(session.questions))
        with QSignalBlocker(self.sheet):
            self.sheet.clear()
            self.sheet.addItems([''] * len(session.questions))
        self._head()
        self.render()
        if not session.finished:
            self.autosave.start()
            if session.deadline:
                self.timer.start()
                self._tick()
        for action, value in keys.items():
            if not value:
                continue
            key = QShortcut(QKeySequence(value), self, context=Qt.WidgetWithChildrenShortcut)
            key.setAutoRepeat(False)
            key.activated.connect(lambda a=action: self._shortcut(a))
            self.keys.append(key)
        self.sheet.setFocus()

    def _shortcut(self, action):
        if action == '上一题':
            self.step(-1)
        elif action == '下一题':
            self.step(1)
        elif action == '提交答案':
            if self.submit.isVisible():
                self.submit_answer()
        elif action == '结束练习':
            self.finish()
        elif (key := action[-1]) in self.controls:
            self.controls[key].click()

    def _head(self):
        s = self.session
        done = bool(s.finished)
        scoring = s.mode != quiz.MEMORIZE
        self.finish_button.setVisible(not done)
        self.finish_button.setText('交卷' if s.mode == quiz.EXAM else '结束练习')
        self.export.setVisible(done and scoring)
        self.back.setText('返回题库' if done else '保存退出')
        self.clock.setVisible(bool(s.deadline and not done))
        self.summary.setVisible(done)
        if done:
            self.timer.stop()
            self.autosave.stop()
            self.save_state.setText('已结束')
            data = s.summary()
            result = (f"得分 {data['earned']} / {data['full']}    正确 {data['correct']} 题    "
                      f"未答 {data['total'] - data['answered']} 题" if scoring else f"已背题  ·  共 {data['total']} 题")
            self.summary.setText(result + '    ' + quiz.stamp(s.finished))
        self.refresh_sheet()

    def _tick(self):
        s = self.session
        if not s or s.finished:
            return
        remaining = s.remaining
        self.clock.setText(f'剩余 {remaining // 3600:02d}:{remaining // 60 % 60:02d}:{remaining % 60:02d}')
        if not remaining:
            self.timer.stop()
            self.area.setEnabled(False)
            if self.persist(finish=True):
                self.page.app.toast('时间到，练习已结束', 'info')

    def persist(self, finish=False):
        s = self.session
        if not s or s.finished or not (self.dirty or s.expired or finish):
            return True
        try:
            quiz.save(s, finish=finish)
        except quiz.ERRORS as exc:
            self.save_state.setText('保存失败')
            self.page.app.toast(str(exc), 'error')
            return False
        self.dirty = False
        self.save_state.setText('已保存')
        if s.finished:
            self.area.setEnabled(True)
            self._head()
            self.render()
        return True

    def finish(self):
        s = self.session
        if not s or s.finished:
            return
        verb = self.finish_button.text()
        count = len(s.questions) - len(s.answers)
        effect = '结束后仍可回看本次题目。' if s.mode == quiz.MEMORIZE else f'还有 {count} 题未答，提交后无法修改答案。'
        if s.expired or confirm(self, f'{verb}「{s.name}」？', effect, verb):
            self.persist(finish=True)

    def leave(self):
        s = self.session
        if not self.persist():
            if not confirm(self, '放弃尚未保存的进度？', '仅保留上次成功保存的内容。', '放弃并返回'):
                return
        self.timer.stop()
        self.autosave.stop()
        for key in self.keys:
            key.setEnabled(False)
            key.deleteLater()
        self.keys.clear()
        self.session = None
        self.controls.clear()
        self.blanks.clear()
        self.area.setWidget(QWidget())
        self.page.return_to_library(s.bank_id)

    def _mark(self, index):
        s = self.session
        q = s.questions[index]
        item = self.sheet.item(index)
        role = QPalette.PlaceholderText
        if s.mode == quiz.MEMORIZE:
            state = q.question_type
        elif q.id not in s.answers:
            state = '未答'
        elif not s.visible(q):
            state, role = '已答', QPalette.Link
        else:
            state, role = {True: ('正确', QPalette.LinkVisited), False: ('错误', QPalette.BrightText),
                           None: ('未判分', QPalette.Text)}[s.result(q)]
        item.setText(f'{index+1:02d}    {state}')
        item.setForeground(current_palette().color(role))

    def refresh_sheet(self):
        if self.session:
            for index in range(len(self.session.questions)):
                self._mark(index)

    def _update_progress(self):
        s = self.session
        reading = s.mode == quiz.MEMORIZE
        current = s.index + 1 if reading else len(s.answers)
        self.count.setText(f'{"当前" if reading else "已答"} {current} / {len(s.questions)}')
        self.progress.setValue(current)
        self._mark(s.index)

    def step(self, offset):
        self.jump(self.session.index + offset)

    def jump(self, index):
        s = self.session
        if s and 0 <= index < len(s.questions) and index != s.index:
            s.index = index
            if not s.finished:
                self.dirty = True
            self.render()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize:
            self._wrap_options()
        return super().eventFilter(obj, event)

    def _wrap_options(self):
        for option in self.controls.values():
            option.setText(_wrapped(option.property('fullText'), option.font(), self.area.viewport().width() - 60))

    def render(self):
        s = self.session
        q = s.current
        visible = bool(s.visible(q))
        self.counter.setText(f'{s.index+1} / {len(s.questions)}    {q.question_type}    {s.scores[q.id]} 分')
        self.prev.setEnabled(s.index > 0)
        self.next.setEnabled(s.index + 1 < len(s.questions))
        self.submit.setVisible(not visible and s.mode == quiz.PRACTICE and q.question_type in (quiz.MULTI, quiz.FILL))
        with QSignalBlocker(self.sheet):
            self.sheet.setCurrentRow(s.index)
        self._update_progress()
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(12)
        prompt = label(q.content, 'sectionTitle', True)
        prompt.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(prompt)
        self.blanks.clear()
        self.controls.clear()
        value = s.answers.get(q.id, '')
        if q.question_type == quiz.FILL and s.mode != quiz.MEMORIZE:
            parts = value.split('|')
            for i in range(q.answer.count('|') + 1):
                edit = QLineEdit(parts[i] if i < len(parts) else '')
                edit.setPlaceholderText(f'第 {i+1} 空')
                edit.setMaxLength(quiz.MAX_ANSWER)
                edit.setReadOnly(visible)
                edit.textEdited.connect(self._answer)
                edit.returnPressed.connect(self.submit_answer)
                layout.addWidget(edit)
                self.blanks.append(edit)
        else:
            choices = [(key, f'{key}.  {v}') for key, v in zip(quiz.LETTERS, q.options)]
            if q.question_type == quiz.JUDGE:
                choices = [('对', '对'), ('错', '错')]
            for key, text in choices:
                option = QCheckBox() if q.question_type == quiz.MULTI else QRadioButton()
                option.setProperty('fullText', text)
                option.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                option.setChecked(key in value)
                option.setEnabled(not visible)
                option.clicked.connect(self._answer)
                layout.addWidget(option)
                self.controls[key] = option
        self.feedback = label(wrap=True)
        self.feedback.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        layout.addStretch()
        self._wrap_options()
        self.area.setWidget(body)
        self.area.verticalScrollBar().setValue(0)
        if visible:
            self._show_answer()

    def _show_answer(self):
        s = self.session
        q = s.current
        for control in self.controls.values():
            control.setEnabled(False)
        for edit in self.blanks:
            edit.setReadOnly(True)
        self.submit.hide()
        state = ''
        if s.mode != quiz.MEMORIZE:
            result = {True: '回答正确', False: '回答错误', None: '未判分'}[s.result(q)]
            state = (result if q.id in s.answers else '未答') + '    '
        lines = [state + '参考答案  ' + (q.answer.replace('|', '  /  ') or '暂无')]
        if q.explanation:
            lines.append('解析  ' + q.explanation)
        self.feedback.setText('\n\n'.join(lines))
        self.feedback.show()

    def submit_answer(self):
        if self.submit.isVisible():
            self._answer(submit=True)

    def _answer(self, *_args, submit=False):
        s = self.session
        q = s.current
        if self.blanks:
            parts = [edit.text() for edit in self.blanks]
            value = '|'.join(parts)
        else:
            value = ''.join(k for k, option in self.controls.items() if option.isChecked())
        try:
            if self.blanks and any('|' in v for v in parts):
                raise quiz.QuizError('请在每个输入框内填写一空，无需分隔符')
            s.answer(value, submit=submit)
        except quiz.ERRORS as exc:
            self.page.app.toast(str(exc), 'warning')
            if not submit:
                previous = s.answers.get(q.id, '').split('|')
                for i, edit in enumerate(self.blanks):
                    edit.setText(previous[i] if i < len(previous) else '')
            if s.expired:
                self._tick()
            return
        self.dirty = True
        self.save_state.setText('待保存')
        self._update_progress()
        if s.visible(q):
            self._show_answer()

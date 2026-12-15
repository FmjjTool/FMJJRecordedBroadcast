"""本地工具 · 刷题工具。题库和练习在当前工作台内打开。"""
from __future__ import annotations

import threading
from functools import partial

from PySide6.QtCore import QDate, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox, QDateEdit, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton,
    QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt.common import run_bg
from gui_qt.pages.base import BasePage
from toolbox import quiz
from .quiz_practice import PracticeView
from .quiz_widgets import (QuestionEditor, ask_name, ask_sheets, ask_student, attach_menu, button, card,
                           check_item, combo, confirm, edit_scores, edit_shortcuts,
                           label, row, scroll, set_icon, spin)


class QuizPage(BasePage):
    SESSION_FIELDS = ()

    def __init__(self, app):
        super().__init__(app)
        self.bank = None
        self._banks = []
        self._cancel = None
        self._shown = False
        self._loaded = False
        self._deferred = None
        self._history_page = 0
        self._checked = set()
        self._questions_version = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self.library = QWidget()
        self.stack.addWidget(self.library)
        body = QVBoxLayout(self.library)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)
        self._toolbar(body)
        center = QHBoxLayout()
        center.setSpacing(12)
        body.addLayout(center, 1)
        center.addWidget(self._bank_panel(), 1)
        self.workspace = QStackedWidget()
        center.addWidget(self.workspace, 2)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._settings(), '开始练习')
        self.tabs.addTab(self._manager(), '题目管理')
        self.tabs.addTab(self._history(), '练习历史')
        self.tabs.currentChanged.connect(self._tab_changed)
        self.workspace.addWidget(self.tabs)
        empty, box = card()
        box.addStretch()
        self.empty_title = label('还没有题库', 'sectionTitle', True)
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_note = label('导入已有题库，或用四道示例题试一试。', 'muted', True)
        self.empty_note.setAlignment(Qt.AlignCenter)
        self.try_sample = button('使用示例题库', self._sample, 'play', 'primary')
        self.restore = button('恢复题库', self._restore, 'undo', 'primary')
        box.addWidget(self.empty_title)
        box.addWidget(self.empty_note)
        box.addLayout(row(None, self.try_sample, self.restore, None))
        box.addStretch()
        self.workspace.addWidget(empty)
        self.workspace.setCurrentIndex(1)
        self.practice = PracticeView(self)
        self.stack.addWidget(self.practice)
        self.status_bar = QWidget()
        footer = QHBoxLayout(self.status_bar)
        footer.setContentsMargins(0, 0, 0, 0)
        self.status = label(role='muted', wrap=True)
        footer.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        footer.addWidget(self.progress, 1)
        self.stop = button('取消', self._cancel_task)
        footer.addWidget(self.stop)
        layout.addWidget(self.status_bar)
        self.status_bar.hide()

    def _toolbar(self, body):
        self.import_button = button('导入题库', self._import, 'upload', 'primary')
        self.new_button = button('新建题库', self._new, 'plus')
        template = button('生成模板', icon='download')
        menu = QMenu(template)
        for title, ext, split in (('Excel 单表', '.xlsx', False), ('Excel 按题型分表', '.xlsx', True),
                                  ('CSV 单表', '.csv', False), ('CSV 按题型分文件', '.csv', True)):
            menu.addAction(title, partial(self._template, ext, split))
        attach_menu(template, menu)
        body.addLayout(row(self.import_button, self.new_button, template, None,
                           button('快捷键', self._keys, 'keyboard'), button('刷新', self.reload, 'refresh')))

    def _bank_panel(self):
        panel, box = card()
        panel.setMinimumWidth(208)
        panel.setMaximumWidth(340)
        self.bank_count = label('题库', 'sectionTitle')
        self.bank_mode = combo(('全部题库', '仅收藏', '回收区'))
        self.bank_mode.currentIndexChanged.connect(self._mode_changed)
        box.addLayout(row(self.bank_count, self.bank_mode))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索题库名称')
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        box.addWidget(self.search)
        self.category = combo(('全部分类',))
        self.category.currentIndexChanged.connect(self._filter)
        box.addWidget(self.category)
        self.banks = QListWidget()
        self.banks.setSpacing(2)
        self.banks.setTextElideMode(Qt.ElideRight)
        self.banks.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.banks.currentRowChanged.connect(self._select_bank)
        self.banks.itemDoubleClicked.connect(lambda: self.start() if self.bank else None)
        box.addWidget(self.banks, 1)
        self.favorite = button('收藏', self._favorite, 'star')
        self.more = button('管理')
        menu = QMenu(self.more)
        menu.addAction('重命名', partial(self._rename, 'name'))
        menu.addAction('设置分类', partial(self._rename, 'category'))
        menu.addSeparator()
        menu.addAction('导出为 Excel', partial(self._export_bank, '.xlsx'))
        menu.addAction('导出为 CSV', partial(self._export_bank, '.csv'))
        menu.addSeparator()
        menu.addAction('清空错题本', self._clear_wrong)
        menu.addAction('移到回收区', self._archive)
        attach_menu(self.more, menu)
        box.addLayout(row(self.favorite, self.more))
        return panel

    def _settings(self):
        panel, box = card()
        self.bank_info = label(role='sectionTitle', wrap=True)
        box.addWidget(self.bank_info)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(4, 4, 8, 4)
        form.setSpacing(12)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.mode = combo(quiz.MODES)
        form.addRow('学习模式', self.mode)
        self.mode_note = label(role='muted', wrap=True)
        form.addRow(self.mode_note)
        self.scope = combo(quiz.SCOPES)
        form.addRow('练习方式', self.scope)
        self.group = combo(('全部题目',))
        form.addRow('选题范围', self.group)
        choices = QGridLayout()
        self.types = {}
        for i, kind in enumerate(quiz.TYPES):
            field = QCheckBox(kind)
            field.setChecked(True)
            choices.addWidget(field, i // 2, i % 2)
            self.types[kind] = field
        form.addRow('题型', choices)
        self.order = combo(quiz.ORDERS)
        form.addRow('题目顺序', self.order)
        self.count = spin(0, quiz.MAX_QUESTIONS, 10, ' 题')
        self.count.setSpecialValueText('全部')
        form.addRow('抽取数量', self.count)
        self.cap = spin(1, quiz.MAX_SCORE, 100, ' 分')
        form.addRow('总分上限', self.cap)
        self._exam_timing = False
        self.timed = QCheckBox('限时')
        self.minutes = spin(20, 900, 60, ' 分钟')
        form.addRow(self.timed, self.minutes)
        self.mode.currentIndexChanged.connect(self._sync_mode)
        self.scope.currentIndexChanged.connect(self._sync_mode)
        self.timed.toggled.connect(self.minutes.setEnabled)
        self._settings_form = form
        self._sync_mode()
        box.addWidget(scroll(form_widget), 1)
        self.resume_button = button('继续上次', lambda: self._resume(self.bank.pending), 'undo')
        self.start_button = button('开始练习', self.start, 'play', 'primary')
        self.wrong_button = button('练错题', self._practice_wrong)
        box.addLayout(row(self.wrong_button, None, self.resume_button, self.start_button))
        return panel

    def _sync_mode(self):
        mode = self.mode.currentText()
        self.mode_note.setText({
            quiz.ANSWER: '作答时可以修改，结束后统一查看答案和解析。',
            quiz.PRACTICE: '单选和判断即时显示解析，多选和填空提交后显示。',
            quiz.MEMORIZE: '直接查看参考答案和解析，不计入答题统计。',
            quiz.EXAM: '限时 20 至 900 分钟，保存退出后仍计时，到时自动交卷。',
        }[mode])
        self._settings_form.setRowVisible(self.count, self.scope.currentText() in (quiz.SAMPLE, quiz.WRONG))
        self._settings_form.setRowVisible(self.cap, mode != quiz.MEMORIZE)
        if mode == quiz.EXAM and not self._exam_timing:
            self._was_timed = self.timed.isChecked()
            self.timed.setChecked(True)
        elif mode != quiz.EXAM and self._exam_timing:
            self.timed.setChecked(self._was_timed)
        self._exam_timing = mode == quiz.EXAM
        self.timed.setEnabled(not self._exam_timing)
        self.minutes.setEnabled(mode == quiz.EXAM or self.timed.isChecked())
        self.timed.setText('考试限时' if mode == quiz.EXAM else '限时')
        if hasattr(self, 'start_button'):
            self.start_button.setText('开始考试' if mode == quiz.EXAM else '开始练习')

    def _manager(self):
        panel, box = card()
        self.find_question = QLineEdit()
        self.find_question.setPlaceholderText('搜索题目或解析')
        self.find_question.setClearButtonEnabled(True)
        self.find_question.textChanged.connect(self._filter_questions)
        self.question_type = combo(('所有题型', *quiz.TYPES, '错题本'))
        self.question_type.currentIndexChanged.connect(self._filter_questions)
        box.addLayout(row(self.find_question, self.question_type))
        self.edit_button = button('编辑', lambda: self._edit_question(True), 'edit')
        self.scores_button = button('批量设分', self._scores)
        box.addLayout(row(button('新增', self._edit_question, 'plus', 'primary'), self.edit_button,
                          self.scores_button, None))
        self.questions = QListWidget()
        self.questions.setUniformItemSizes(True)
        self.questions.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.questions.setTextElideMode(Qt.ElideRight)
        self.questions.itemChanged.connect(self._check_changed)
        self.questions.itemDoubleClicked.connect(lambda: self._edit_question(True))
        self.questions.currentRowChanged.connect(lambda i: self.edit_button.setEnabled(i >= 0))
        box.addWidget(self.questions, 1)
        self.checked_count = label(role='muted')
        self.selection_menu = button('勾选操作')
        menu = QMenu(self.selection_menu)
        menu.addAction('勾选筛选结果', partial(self._check_all, True))
        menu.addAction('取消全部勾选', partial(self._check_all, False))
        menu.addSeparator()
        menu.addAction('删除勾选题目', self._delete_questions)
        attach_menu(self.selection_menu, menu)
        box.addLayout(row(self.checked_count, None, self.selection_menu))
        self.edit_group = combo(('新题组',))
        self.edit_group.currentIndexChanged.connect(self._select_group)
        manage = button('题组')
        menu = QMenu(manage)
        menu.addAction('将勾选题目另存为新题组', partial(self._group, 'new'))
        menu.addAction('用勾选题目更新当前题组', partial(self._group, 'save'))
        menu.addAction('重命名当前题组', partial(self._group, 'rename'))
        menu.addAction('删除当前题组', partial(self._group, 'delete'))
        attach_menu(manage, menu)
        self.use_checked = button('练习勾选题', self._start_checked, variant='primary')
        box.addLayout(row(self.edit_group, manage, self.use_checked))
        return panel

    def _history(self):
        panel, box = card()
        self.pending = QCheckBox('只看未完成')
        self.pending.toggled.connect(self._refresh_history)
        self.all_banks = QCheckBox('所有题库')
        self.all_banks.toggled.connect(self._refresh_history)
        box.addLayout(row(self.pending, self.all_banks, None))
        self.date_filter = QCheckBox('按日期')
        self.date = QDateEdit()
        self.date.setCalendarPopup(True)
        self.date.setDate(QDate.fromString(quiz.stamp_now()[:10], 'yyyy-MM-dd'))
        self.date.setDisplayFormat('yyyy-MM-dd')
        self.date.setEnabled(False)
        self.date_filter.toggled.connect(self.date.setEnabled)
        self.date_filter.toggled.connect(self._refresh_history)
        self.date.dateChanged.connect(self._refresh_history)
        box.addLayout(row(self.date_filter, self.date, label('北京时间', 'caption'), None))
        self.history = QListWidget()
        self.history.setTextElideMode(Qt.ElideRight)
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.history.setSpacing(2)
        self.history.itemDoubleClicked.connect(self._open_record)
        box.addWidget(self.history, 1)
        self.history_info = label(role='muted')
        box.addWidget(self.history_info)
        self._last_page = 0
        self.first_records = button('首页', self._refresh_history)
        self.previous_records = button('上一页', lambda: self._records(self._history_page - 1))
        self.next_records = button('下一页', lambda: self._records(self._history_page + 1))
        self.last_records = button('末页', lambda: self._records(self._last_page))
        self.open_record = button('打开记录', self._open_record, variant='primary')
        box.addLayout(row(self.first_records, self.previous_records, self.next_records, self.last_records,
                          None, self.open_record))
        return panel

    def on_show(self):
        self._shown = True
        if self._deferred is not None:
            callback, self._deferred = self._deferred, None
            callback()
        elif not self._loaded:
            self.reload()
        if self.practice.session and self.practice.session.expired:
            self.practice.persist(finish=True)

    def on_hide(self):
        self._shown = False
        self.practice.persist()

    def shutdown(self):
        self.on_hide()
        if self._cancel:
            self._cancel.set()
        self.practice.timer.stop()
        self.practice.autosave.stop()

    def has_active_tasks(self):
        return bool(self._cancel or self._deferred or self.practice.session)

    def on_theme_changed(self):
        for widget in self.findChildren(QPushButton):
            if widget.property('quizIcon'):
                set_icon(widget)
        for index in range(self.banks.count()):
            item = self.banks.item(index)
            if not item.icon().isNull():
                item.setIcon(self.favorite.icon())
        self.practice.refresh_sheet()

    def session_restored(self):
        self._sync_mode()
        self.date.setEnabled(self.date_filter.isChecked())

    def _cancel_task(self):
        if self._cancel:
            self._cancel.set()
            self.status.setText('正在取消')
            self.stop.setEnabled(False)

    def _run(self, title, work, done, *, cancellable=True):
        """后台只处理本机数据。切走时延后展示结果，避免从其他页弹出表单。"""
        if self._cancel or self._deferred:
            return
        cancel = self._cancel = threading.Event()
        self.status.setText(title)
        self.stop.setVisible(cancellable)
        self.stop.setEnabled(True)
        self.status_bar.show()
        self.stack.setEnabled(False)

        def worker():
            try:
                return work(cancel.is_set), None
            except quiz.ERRORS as exc:
                return None, str(exc)

        def complete(result, error):
            self._cancel = None
            self.status_bar.hide()
            self.stack.setEnabled(True)
            value, message = (None, '操作失败，请检查本机数据后重试') if error else result

            def show_result():
                if message:
                    self.app.toast(message, 'info' if message == '已取消' else 'error')
                else:
                    done(value)

            if self._shown:
                show_result()
            else:
                self._deferred = show_result

        run_bg(worker, complete, owner=self)

    def _keys(self):
        warning = ''
        try:
            keys = quiz.shortcuts()
        except quiz.ERRORS as exc:
            warning = f'{exc}。当前显示默认快捷键，保存后替换本机设置。'
            keys = quiz.DEFAULT_KEYS
        if edit_shortcuts(self, keys, warning) is not None:
            self.app.toast('已保存练习快捷键', 'success')

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, '导入题库', '',
                                              '题库文件 (*.xlsx *.csv *.docx *.json)')
        if path:
            self._read_file(path)

    def _read_file(self, path, sheets=None):
        def loaded(result):
            name, names, questions = result
            if names:
                selected = ask_sheets(self, names)
                if selected:
                    self._read_file(path, selected)
                return
            self._create(f'导入 {len(questions)} 道题', name, questions, '导入')

        self._run('正在读取题库', lambda cancel: quiz.read_file(path, sheets, cancel), loaded)

    def _new(self):
        self._create('新建题库', '', (), '新建')

    def _sample(self):
        self._create('使用示例题库', '示例题库', quiz.sample(), '创建')

    def _create(self, title, initial, questions, verb):
        name = ask_name(self, title, initial, verb)
        if not name:
            return

        def created(bank_id):
            self.tabs.setCurrentIndex(0 if questions else 1)
            self._reveal_bank(bank_id)
            self.app.toast(f'已创建题库，共 {len(questions)} 题', 'success')

        self._run('正在保存题库', lambda cancel: quiz.create_bank(name, questions, cancel), created)

    def _template(self, ext, split):
        self._run('正在生成模板', lambda cancel: quiz.export_template(ext, split, cancel), self._exported)

    def _export_bank(self, ext):
        bank = self.bank
        self._run('正在导出题库', lambda cancel: quiz.export_bank(bank, ext, cancel), self._exported)

    def export_result(self, ext):
        session = self.practice.session
        self._run('正在导出成绩', lambda cancel: quiz.export_result(session, ext, cancel), self._exported)

    def _exported(self, files):
        subject = files[0] if len(files) == 1 else f'{len(files)} 个文件'
        self.app.toast(f'已保存到导出目录的「刷题工具」文件夹，{subject}', 'success')

    def _reveal_bank(self, bank_id):
        with QSignalBlocker(self.bank_mode), QSignalBlocker(self.search), QSignalBlocker(self.category):
            self.bank_mode.setCurrentIndex(0)
            self.search.clear()
            self.category.setCurrentIndex(0)
        self.reload(bank_id)

    def _mode_changed(self):
        self.reload()

    def reload(self, preferred=None):
        if self._cancel or self.practice.session:
            return
        try:
            self._banks = quiz.catalog(archived=self.bank_mode.currentIndex() == 2)
        except quiz.ERRORS as exc:
            self.app.toast(str(exc), 'error')
            return
        self._loaded = True
        with QSignalBlocker(self.category):
            old = self.category.currentData()
            self.category.clear()
            self.category.addItem('全部分类')
            for name in sorted({b['category'] for b in self._banks if b['category']}):
                self.category.addItem(name, name)
            self.category.setCurrentIndex(max(0, self.category.findData(old)))
        self._filter(preferred=preferred, force=True)

    def _filter(self, *, preferred=None, force=False):
        if not self._loaded:
            return
        current = self.banks.currentItem()
        if preferred is None and current:
            preferred = current.data(Qt.UserRole)
        entries = quiz.filter_catalog(self._banks, self.search.text(), self.category.currentData(),
                                      self.bank_mode.currentIndex() == 1)
        with QSignalBlocker(self.banks):
            self.banks.clear()
            chosen = 0
            for index, bank in enumerate(entries):
                title = bank['name']
                if bank['category']:
                    title += '  ·  ' + bank['category']
                item = QListWidgetItem(title, self.banks)
                item.setData(Qt.UserRole, bank['id'])
                if bank['favorite']:
                    item.setIcon(self.favorite.icon())
                if bank['id'] == preferred:
                    chosen = index
            self.banks.setCurrentRow(chosen if entries else -1)
        self.bank_count.setText(f'题库 {len(entries)}')
        self._select_bank(force=force)

    def _select_bank(self, *, force=False):
        item = self.banks.currentItem()
        archived = self.bank_mode.currentIndex() == 2
        selected = item.data(Qt.UserRole) if item else None
        if not force and self.bank and self.bank.id == selected and not archived:
            return
        previous = self.bank
        self.bank = None
        self.workspace.setCurrentIndex(1)
        self.favorite.setEnabled(False)
        self.more.setEnabled(False)
        self.restore.setVisible(bool(archived and item))
        self.try_sample.setVisible(not self._banks and not self.bank_mode.currentIndex())
        if archived or not item:
            if archived and item:
                self.empty_title.setText(item.text())
                self.empty_note.setText('恢复后可以继续练习并查看历史。')
            elif not self._banks and self.bank_mode.currentIndex() == 0:
                self.empty_title.setText('还没有题库')
                self.empty_note.setText('导入已有题库，或用四道示例题试一试。')
            else:
                self.empty_title.setText('回收区为空' if archived and not self._banks else '没有符合条件的题库')
                self.empty_note.setText('请切回全部题库，或调整关键词和分类。')
            return
        changed = previous is None or previous.id != selected
        try:
            self.bank = quiz.load_bank(selected)
        except quiz.ERRORS as exc:
            self.empty_title.setText('无法打开题库')
            self.empty_note.setText(str(exc))
            return
        self._show_bank(changed)

    def _show_bank(self, changed):
        bank = self.bank
        self.workspace.setCurrentIndex(0)
        self.favorite.setEnabled(True)
        self.favorite.setText('取消收藏' if bank.favorite else '收藏')
        self.more.setEnabled(True)
        self.start_button.setEnabled(bool(bank.questions))
        self.scores_button.setEnabled(bool(bank.questions))
        self.wrong_button.setEnabled(bool(bank.wrong))
        self.resume_button.setEnabled(bool(bank.pending))
        attempts = sum(s['attempts'] for s in bank.stats.values())
        correct = sum(s['correct'] for s in bank.stats.values())
        detail = f'共 {len(bank.questions)} 题    错题 {len(bank.wrong)} 道'
        if attempts:
            detail += f'    累计正确率 {correct / attempts:.1%}（{correct}/{attempts}）'
        if not bank.questions:
            detail = '还没有题目，请在「题目管理」中新增。'
        self.bank_info.setText(f'{bank.name}    {detail}')
        if changed:
            self._checked.clear()
            with QSignalBlocker(self.find_question), QSignalBlocker(self.question_type):
                self.find_question.clear()
                self.question_type.setCurrentIndex(0)
        else:
            self._checked.intersection_update(q.id for q in bank.questions)
        for field, title in ((self.group, '全部题目'), (self.edit_group, '新题组')):
            with QSignalBlocker(field):
                old = None if changed else field.currentData()
                field.clear()
                field.addItem(title)
                for name, ids in bank.groups.items():
                    field.addItem(f'{name}（{len(ids)} 题）', name)
                field.setCurrentIndex(max(0, field.findData(old)))
        self._questions_version = None
        self._tab_changed()

    def _change(self, field, value):
        bank_id = self.banks.currentItem().data(Qt.UserRole)
        try:
            quiz.change_bank(bank_id, field, value)
        except quiz.ERRORS as exc:
            self.app.toast(str(exc), 'error')
            return
        if field == 'archived' and not value:
            self._reveal_bank(bank_id)
        else:
            self.reload(bank_id)

    def _favorite(self):
        self._change('favorite', not self.bank.favorite)

    def _rename(self, field):
        category = field == 'category'
        value = ask_name(self, '设置分类' if category else '重命名题库', getattr(self.bank, field),
                         optional=category)
        if value is not None:
            self._change(field, value)

    def _archive(self):
        if confirm(self, f'将「{self.bank.name}」移到回收区？', '练习进度和历史会一起保留，可随题库恢复。', '移到回收区'):
            self._change('archived', True)

    def _restore(self):
        self._change('archived', False)

    def _clear_wrong(self):
        if not self.bank.wrong:
            self.app.toast('当前题库没有错题', 'info')
            return
        if confirm(self, f'清空「{self.bank.name}」的错题本？', '历史记录和累计答题统计会保留，清空后无法撤销。', '清空'):
            try:
                quiz.clear_wrong(self.bank)
                self.reload()
            except quiz.ERRORS as exc:
                self.app.toast(str(exc), 'error')

    def _tab_changed(self):
        if not self.bank:
            return
        if self.tabs.currentIndex() == 1 and self._questions_version != self.bank.edition:
            self._filter_questions()
        if self.tabs.currentIndex() == 2:
            self._refresh_history()

    def _filter_questions(self):
        if not self.bank:
            return
        kind = self.question_type.currentText()
        rows = quiz.find_questions(self.bank, self.find_question.text(), kind)
        current = self.questions.currentItem()
        selected = current.data(Qt.UserRole) if current and self._questions_version == self.bank.edition else None
        with QSignalBlocker(self.questions):
            self.questions.clear()
            for number, question in rows:
                stats = self.bank.stats.get(question.id)
                extra = f"    答对 {stats['correct']}/{stats['attempts']}" if stats else ''
                score = f'    {question.score} 分' if question.score else ''
                content = ' '.join(question.content.split())
                title = f'{number}.  {question.question_type}{extra}{score}    {content}'
                item = check_item(self.questions, title, question.id, question.id in self._checked)
                if question.id == selected:
                    self.questions.setCurrentItem(item)
        self._questions_version = self.bank.edition
        self.edit_button.setEnabled(self.questions.currentRow() >= 0)
        self._selection_status()

    def _selection_status(self):
        count = self.questions.count()
        description = f'筛选出 {count} 题' if count else '没有匹配题目'
        self.checked_count.setText(f'{description}    已勾选 {len(self._checked)} 题')
        self.use_checked.setEnabled(bool(self._checked))

    def _check_changed(self, item):
        qid = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            self._checked.add(qid)
        else:
            self._checked.discard(qid)
        self._selection_status()

    def _check_all(self, enabled):
        with QSignalBlocker(self.questions):
            if not enabled:
                self._checked.clear()
            for i in range(self.questions.count()):
                item = self.questions.item(i)
                item.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
                if enabled:
                    self._checked.add(item.data(Qt.UserRole))
        self._selection_status()

    def _select_group(self):
        if self.bank:
            self._checked = set(self.bank.groups.get(self.edit_group.currentData(), ()))
            self._filter_questions()

    def _revise(self, action, *args, group=None):
        bank = self.bank

        def saved(bank_id):
            self.reload(bank_id)
            if self.bank and self.bank.id == bank_id and group:
                self.edit_group.setCurrentIndex(self.edit_group.findData(group))
            self.app.toast('题库已更新', 'success')

        self._run('正在更新题库', lambda _: action(bank, *args), saved, cancellable=False)

    def _group(self, action):
        previous = self.edit_group.currentData() if action != 'new' else None
        if action != 'new' and not previous:
            self.app.toast('请先选择已有题组', 'warning')
            return
        name = previous
        selection = self._checked.copy()
        if action == 'delete':
            if not confirm(self, f'删除题组「{previous}」？', '仅移除分组，题库中的原题会保留。', '删除'):
                return
            selection = None
        elif action == 'rename':
            selection = self.bank.groups[previous]
        elif not selection:
            self.app.toast('请先勾选题目', 'warning')
            return
        if action == 'save' and not confirm(self, f'更新题组「{previous}」？',
                                            f'用勾选的 {len(selection)} 道题替换原有题组内容。', '更新'):
            return
        if action in ('rename', 'new'):
            name = ask_name(self, '重命名题组' if previous else '新建题组', previous or '')
            if not name:
                return
        self._revise(quiz.update_group, name, selection, previous, group=name if selection else None)

    def _edit_question(self, edit=False):
        question = None
        if edit:
            item = self.questions.currentItem()
            if not item:
                return
            question = next(q for q in self.bank.questions if q.id == item.data(Qt.UserRole))
        values = QuestionEditor(self, question).read_question()
        if values:
            self._revise(quiz.save_question, values, question.id if question else None)

    def _scores(self):
        scores = edit_scores(self, self.bank)
        if scores:
            self._revise(quiz.set_scores, scores)

    def _delete_questions(self):
        if not self._checked:
            self.app.toast('请先勾选题目', 'warning')
            return
        if confirm(self, f'删除已勾选的 {len(self._checked)} 道题？',
                   '包括筛选隐藏的勾选题。将同步移出题组，保留已开始的练习和历史。', '删除'):
            self._revise(quiz.delete_questions, self._checked.copy())

    def _practice_wrong(self):
        self.scope.setCurrentText(quiz.WRONG)
        self.group.setCurrentIndex(0)
        self.count.setValue(0)
        for field in self.types.values():
            field.setChecked(True)
        self.start()

    def _start_checked(self):
        if self._checked:
            self.start(self._checked.copy())

    def start(self, selected=None):
        if not self.bank or self.practice.session or self._cancel:
            return
        mode = self.mode.currentText()
        student = ask_student(self) if mode == quiz.EXAM else ()
        if student is None:
            return
        minutes = self.minutes.value() if mode == quiz.EXAM or self.timed.isChecked() else 0
        types = [kind for kind, field in self.types.items() if field.isChecked()]
        scope = self.scope.currentText()
        if selected is not None:
            types, scope = quiz.TYPES, quiz.SEQUENCE
        else:
            selected = self.bank.groups.get(self.group.currentData())
        try:
            keys = quiz.shortcuts()
            session = quiz.start(self.bank, mode=mode, scope=scope, order=self.order.currentText(),
                                 count=self.count.value(), types=types, selected=selected,
                                 cap=self.cap.value(), minutes=minutes, student=student)
        except quiz.ERRORS as exc:
            self.app.toast(str(exc), 'warning')
            return
        self.stack.setCurrentWidget(self.practice)
        self.practice.open_session(session, keys)

    def _resume(self, sid):
        if not sid or self.practice.session:
            return
        try:
            keys = quiz.shortcuts()
            session = quiz.resume(sid)
        except quiz.ERRORS as exc:
            self.app.toast(str(exc), 'error')
            return
        self.stack.setCurrentWidget(self.practice)
        self.practice.open_session(session, keys)

    def return_to_library(self, bank_id):
        self.stack.setCurrentWidget(self.library)
        self.reload(bank_id)

    def _refresh_history(self):
        self._records(0)

    def _records(self, page):
        if not self.bank or self.tabs.currentIndex() != 2:
            return
        bank_id = None if self.all_banks.isChecked() else self.bank.id
        day = self.date.date().toString('yyyy-MM-dd') if self.date_filter.isChecked() else None
        try:
            rows, total = quiz.history(bank_id, day=day, pending=self.pending.isChecked(), page=page)
        except quiz.ERRORS as exc:
            self.history.clear()
            self.history_info.setText(str(exc))
            return
        pages = max(1, (total + quiz.PAGE_SIZE - 1) // quiz.PAGE_SIZE)
        if page >= pages:
            self._records(pages - 1)
            return
        self._history_page = page
        self._last_page = pages - 1
        self.history.clear()
        for record in rows:
            summary = record['summary']
            if summary and record['mode'] == quiz.MEMORIZE:
                state = f"已结束    共 {summary['total']} 题"
            elif summary:
                state = f"得分 {summary['earned']} / {summary['full']}    正确 {summary['correct']} 题"
            elif record['expired']:
                state = '已到时，打开查看成绩'
            elif record['deadline']:
                state = '未完成    截止 ' + quiz.stamp(record['deadline'])
            else:
                state = '未完成'
            title = f"{quiz.stamp(record['started'])}    {record['mode']}    {record['name']}\n{state}"
            item = QListWidgetItem(title, self.history)
            item.setData(Qt.UserRole, record['id'])
        self.history.setCurrentRow(0 if rows else -1)
        caption = f'第 {page+1} / {pages} 页 · 共 {total:,} 条'.replace(',', ' ')
        self.history_info.setText(caption if total else '暂无练习记录，请检查筛选条件或开始练习。')
        self.first_records.setEnabled(page > 0)
        self.previous_records.setEnabled(page > 0)
        self.next_records.setEnabled(page + 1 < pages)
        self.last_records.setEnabled(page + 1 < pages)
        self.open_record.setEnabled(bool(rows))

    def _open_record(self):
        item = self.history.currentItem()
        if item:
            self._resume(item.data(Qt.UserRole))

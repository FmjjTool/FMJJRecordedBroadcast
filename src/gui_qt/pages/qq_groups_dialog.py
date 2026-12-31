"""QQ 群弹窗：群资料与人数历史统一面板、编辑订阅来源、批量导入。

入口：粉丝群页 QQ 群表格的双击/右键，以及「更多」菜单中的订阅管理操作。
"""

from __future__ import annotations

import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

from gui_qt.common import run_bg
from toolbox import qq_groups_service as service


class _BulkImportDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("批量导入订阅")
        self.resize(760, 500)
        self.setMinimumSize(520, 360)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)
        hint = QLabel("每行粘贴一条完整群资料分享链接（免登录）或一个群号（需登录）；"
                      "每个群的分享链接须分别复制，并保留全部参数。")
        hint.setProperty("role", "caption")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText(
            "每行一条从 QQ 完整复制的群资料分享链接（免登录）\n"
            "或每行一个群号（需登录）")
        self.edit.setMinimumHeight(240)
        layout.addWidget(self.edit, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("导入")
        buttons.button(QDialogButtonBox.Ok).setProperty("variant", "primary")
        buttons.button(QDialogButtonBox.Ok).setDefault(True)
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self):
        if not self.urls():
            QMessageBox.warning(self, "没有输入",
                                "请至少粘贴一条完整群资料分享链接（免登录）或群号（需登录）。")
            return
        self.accept()

    def urls(self) -> list[str]:
        return [line.strip() for line in self.edit.toPlainText().splitlines()
                if line.strip()]


class QQGroupDetailDialog(QDialog):
    """群资料与人数历史同屏展示；刷新资料不新增人数记录。"""

    _HISTORY_COLUMNS = ["采集时间", "人数", "上限", "变化", "来源"]
    _SOURCE_TEXT = {"login": "按群号", "share": "分享链接",
                    "task": "定时任务", "import": "导入历史"}

    def __init__(self, parent, no, *, name=''):
        super().__init__(parent)
        self.no = no
        self._cancel = None
        self._loading = False
        self._profile = None
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle('群资料与历史')
        self.setMinimumSize(640, 500)
        self.resize(820, 640)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)
        self.title = QLabel()
        self.title.setTextFormat(Qt.PlainText)
        self.title.setProperty('role', 'sectionTitle')
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._set_title(name or no)
        layout.addWidget(self.title)

        profile_card = QFrame()
        profile_card.setProperty('variant', 'card')
        profile_layout = QVBoxLayout(profile_card)
        profile_layout.setContentsMargins(12, 12, 12, 12)
        profile_layout.setSpacing(8)
        profile_title = QLabel('群资料')
        profile_title.setProperty('role', 'sectionTitle')
        profile_layout.addWidget(profile_title)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName('群资料')
        self.details.setMinimumHeight(150)
        self.details.setMaximumHeight(190)
        self.details.setPlaceholderText('正在读取已有资料…')
        profile_layout.addWidget(self.details)
        self.profile_status = QLabel('正在读取已有资料…')
        self.profile_status.setTextFormat(Qt.PlainText)
        self.profile_status.setProperty('role', 'caption')
        self.profile_status.setWordWrap(True)
        profile_layout.addWidget(self.profile_status)
        layout.addWidget(profile_card)

        history_head = QHBoxLayout()
        history_head.setSpacing(8)
        history_title = QLabel('人数历史')
        history_title.setProperty('role', 'sectionTitle')
        history_head.addWidget(history_title)
        self.history_summary = QLabel('正在读取人数历史…')
        self.history_summary.setTextFormat(Qt.PlainText)
        self.history_summary.setProperty('role', 'caption')
        self.history_summary.setWordWrap(True)
        history_head.addWidget(self.history_summary, 1)
        layout.addLayout(history_head)
        self.history_table = QTableWidget(0, len(self._HISTORY_COLUMNS))
        self.history_table.setHorizontalHeaderLabels(self._HISTORY_COLUMNS)
        self.history_table.setAccessibleName('人数历史')
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.history_table.setSelectionMode(QTableWidget.SingleSelection)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setWordWrap(False)
        header = self.history_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for index, width in ((1, 80), (2, 80), (3, 80), (4, 90)):
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.history_table.setColumnWidth(index, width)
        layout.addWidget(self.history_table, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.hide()
        layout.addWidget(self.progress)

        buttons = QDialogButtonBox()
        self.close_btn = buttons.addButton('关闭', QDialogButtonBox.RejectRole)
        self.refresh_btn = buttons.addButton('刷新资料', QDialogButtonBox.ActionRole)
        self.refresh_btn.setProperty('variant', 'primary')
        self.refresh_btn.setDefault(True)
        self.refresh_btn.setToolTip('查询此群最新公开资料，不会新增人数记录')
        self.close_btn.clicked.connect(self.reject)
        self.refresh_btn.clicked.connect(lambda: self._load(True))
        layout.addWidget(buttons)
        self._load(False)

    def _set_title(self, name):
        compact = ' '.join(str(name or '').split()) or self.no
        self.title.setText((compact if len(compact) <= 36 else compact[:35] + '…')
                           + ' · ' + self.no)

    def _set_busy(self, busy: bool):
        self._loading = busy
        self.refresh_btn.setEnabled(not busy and bool(
            self._profile and self._profile.get('source')))
        self.close_btn.setText('停止' if busy else '关闭')
        self.close_btn.setEnabled(True)
        self.progress.setVisible(busy)

    def _load(self, fresh: bool):
        if self._loading:
            return
        self._cancel = event = threading.Event()
        self._set_busy(True)
        if fresh:
            self.profile_status.setText('正在查询群资料…')

        def work():
            profile, profile_error = None, ''
            try:
                profile = service.group_profile(
                    self.no, refresh=fresh, cancel=event.is_set)
            except Exception as exc:  # noqa: BLE001 - 在面板内显示固定提示
                profile_error = str(exc) or '读取资料失败'
            items, history_error = [], ''
            try:
                items = service.history(self.no)
            except Exception as exc:  # noqa: BLE001 - 历史失败不遮住已有资料
                history_error = str(exc) or '读取历史失败'
            return profile, profile_error, items, history_error

        def done(result, err):
            from shiboken6 import isValid
            if not isValid(self):
                return
            self._cancel = None
            self._set_busy(False)
            if err:
                self.profile_status.setText(f'读取群资料与历史失败：{err}')
                return
            profile, profile_error, items, history_error = result
            cancelled = event.is_set()
            if profile is not None:
                self._show_profile(profile, fresh)
            elif cancelled:
                self.profile_status.setText('已取消')
            else:
                self.profile_status.setText(f'读取群资料失败：{profile_error}')
            self._show_history(items, history_error)
            self.refresh_btn.setEnabled(not self._loading and bool(
                self._profile and self._profile.get('source')))

        run_bg(work, done, owner=self)

    def _show_profile(self, data, fresh):
        self._profile = data
        self._set_title(data.get('name') or self.no)
        source = {'login': '登录查询', 'share': '分享链接'}.get(data.get('source'), '未订阅')
        limit = data.get('limit')
        if limit is None and data.get('last_limit') is not None:
            limit = f"{data['last_limit']}（历史记录：{data['limit_at']}）"
        fields = [('群名', data.get('name')), ('群号', self.no),
                  ('人数', data.get('members')), ('人数上限', limit),
                  ('建群时间', data.get('created')), ('群标签', data.get('tags')),
                  ('来源', source), ('查询时间' if fresh else '最近记录', data.get('updated')),
                  ('群简介', data.get('notice'))]
        self.details.setPlainText('\n'.join(
            f"{key}：{value if value not in ('', None) else '暂无资料'}"
            for key, value in fields))
        self.profile_status.setText(
            ('已读取本次群资料，未公开的字段显示为暂无资料。刷新资料只查询此群，不会新增人数记录。'
             if fresh else '当前显示本地记录。刷新资料只查询此群，不会新增人数记录。')
            if data.get('source') else '该群未订阅，仅展示已有资料。')
        self.refresh_btn.setEnabled(bool(data.get('source')) and not self._loading)
        self.refresh_btn.setToolTip(
            '查询此群最新公开资料，不会新增人数记录'
            if data.get('source') else '该群未订阅，只能查看已有资料')

    def _show_history(self, items, history_error):
        if history_error:
            self.history_summary.setText(f'读取人数历史失败：{history_error}')
            self.history_table.setRowCount(0)
            return
        if not items:
            self.history_summary.setText('还没有人数记录（刷新人数或等待定时任务后会保存）')
            self.history_table.setRowCount(0)
            return
        self.history_summary.setText(f'共 {len(items)} 条记录（最新在前）')
        self.history_table.setRowCount(len(items))
        for row, item in enumerate(items):
            count = item.get('member_count')
            previous = items[row + 1].get('member_count') if row + 1 < len(items) else None
            if isinstance(count, int) and isinstance(previous, int):
                change = count - previous
                change_text = f'+{change}' if change > 0 else str(change)
            else:
                change_text = '-'
            time_item = QTableWidgetItem(str(item.get('fetched_at') or ''))
            time_item.setToolTip(str(item.get('fetched_at') or '-'))
            self.history_table.setItem(row, 0, time_item)
            for column, value in ((1, count), (2, item.get('member_limit')),
                                  (3, change_text)):
                cell = QTableWidgetItem('-' if value is None else str(value))
                cell.setTextAlignment(Qt.AlignCenter)
                self.history_table.setItem(row, column, cell)
            source = str(item.get('source') or '')
            source_item = QTableWidgetItem(self._SOURCE_TEXT.get(source, source or '-'))
            source_item.setTextAlignment(Qt.AlignCenter)
            self.history_table.setItem(row, 4, source_item)

    def reject(self):
        if self._loading and self._cancel is not None:
            self._cancel.set()
            self.close_btn.setEnabled(False)
            self.close_btn.setText('正在停止…')
            return
        super().reject()


class QQEditSourceDialog(QDialog):
    """更换单个群的查询来源；编辑时不回显原链接。"""

    def __init__(self, parent, no, *, edit_row, on_saved=None):
        super().__init__(parent)
        if edit_row is None:
            raise ValueError('缺少要编辑的订阅')
        self.no = no
        self._row = edit_row
        self._on_saved = on_saved
        self._cancel = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle('编辑订阅')
        self.setMinimumSize(440, 320)
        self.resize(580, 320)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        card = QFrame()
        card.setProperty('variant', 'card')
        form = QVBoxLayout(card)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)
        self.title = QLabel()
        self.title.setTextFormat(Qt.PlainText)
        self.title.setProperty('role', 'sectionTitle')
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._set_title(edit_row.name)
        form.addWidget(self.title)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName('订阅来源')
        self.details.setPlainText('当前来源：' + ('分享链接' if edit_row.source == 'share' else '登录查询')
                                  + '\n只替换此群的查询来源，保留群名和人数历史。')
        form.addWidget(self.details, 1)
        field = QHBoxLayout()
        label = QLabel('新来源 *')
        self.input = QLineEdit()
        self.input.setPlaceholderText('该群完整资料分享链接，或原群号（需登录）')
        self.input.setAccessibleName('新订阅来源')
        self.input.setClearButtonEnabled(True)
        label.setBuddy(self.input)
        field.addWidget(label)
        field.addWidget(self.input, 1)
        form.addLayout(field)
        self.status = QLabel('* 为必填。完整资料分享链接可免登录查询。')
        self.status.setTextFormat(Qt.PlainText)
        self.status.setProperty('role', 'caption')
        self.status.setWordWrap(True)
        form.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        form.addWidget(self.progress)
        layout.addWidget(card, 1)
        buttons = QDialogButtonBox()
        self.close_btn = buttons.addButton('取消', QDialogButtonBox.RejectRole)
        self.save_btn = buttons.addButton('保存', QDialogButtonBox.ActionRole)
        self.save_btn.setProperty('variant', 'primary')
        self.save_btn.setDefault(True)
        self.close_btn.clicked.connect(self.reject)
        self.save_btn.clicked.connect(self._submit)
        layout.addWidget(buttons)
        self.input.setFocus()

    def _set_title(self, name):
        compact = ' '.join(str(name or '').split()) or self.no
        self.title.setText((compact if len(compact) <= 36 else compact[:35] + '…')
                           + ' · ' + self.no)

    def _submit(self):
        if self._cancel is not None:
            return
        text = self.input.text().strip()
        if not text:
            self.status.setText('请输入该群的新来源')
            self.input.setFocus()
            return
        if not self._confirm('更换订阅来源', f'更换群 {self.no} 的订阅来源？',
                             '验证成功后将使用新来源刷新，已有历史保留。', '更换来源'):
            return
        self._load(text)

    def _confirm(self, title, text, note, action):
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        box.setInformativeText(note)
        cancel = box.addButton('取消', QMessageBox.RejectRole)
        yes = box.addButton(action, QMessageBox.AcceptRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is yes

    def _load(self, text):
        self._cancel = event = threading.Event()
        self.save_btn.setEnabled(False)
        self.close_btn.setText('停止')
        self.progress.show()
        self.input.setEnabled(False)
        self.status.setText('正在核对群号和订阅来源…')

        def work():
            return service.edit_source(self.no, text, revision=self._row.revision,
                                       confirmed=True, cancel=event.is_set)

        def done(result, err):
            from shiboken6 import isValid
            if not isValid(self):
                return
            self._cancel = None
            self.progress.hide()
            self.close_btn.setEnabled(True)
            self.close_btn.setText('取消')
            self.save_btn.setEnabled(True)
            self.input.setEnabled(True)
            if event.is_set():
                self.status.setText('已取消')
                self.save_btn.setText('重试')
                self.input.setFocus()
                return
            if err:
                self.status.setText('保存失败：' + str(err))
                self.save_btn.setText('重试')
                self.input.setFocus()
                return
            self.input.clear()
            if self._on_saved is not None:
                self._on_saved(result)
            else:
                parent = self.parentWidget()
                callback = getattr(parent, '_source_saved', None)
                if callable(callback):
                    callback(result)
            self.accept()

        run_bg(work, done, owner=self)

    def reject(self):
        if self._cancel is not None:
            self._cancel.set()
            self.close_btn.setEnabled(False)
            self.status.setText('正在停止，请等待当前查询结束…')
            return
        if self.input.text() and not self._confirm(
                '放弃修改', '放弃修改？', '新输入的来源不会保存。', '放弃修改'):
            return
        super().reject()

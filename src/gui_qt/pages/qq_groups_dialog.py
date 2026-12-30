"""QQ群人数订阅弹窗。

入口：粉丝群页的「QQ群订阅」按钮。
数据源：QQ群资料分享页（每个群一条分享链接，无需登录）。
定时刷新复用「任务 → 粉丝群快照」，本弹窗只负责订阅名单、手动刷新与导出。
"""

from __future__ import annotations

import os
import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.fan_group_sort import GroupTableSort
from toolbox import qq_groups_service as service
from toolbox import qq_share_generator as share_generator

_COLUMNS = ["群名", "群号", "人数", "变化", "状态", "来源"]
_HINT = ("完整 QQ 群资料分享链接可免登录查询和订阅人数，每个群需各自一条有效链接；"
         "也支持群号（需登录）。配置好本机 SnowLuma 后，选中群点「生成分享链接」即可自动获取并订阅。")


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


class QQProfileDialog(QDialog):
    """资料按群号读取，编辑时固定弹窗打开时选中的订阅。"""

    def __init__(self, parent, no, *, edit_row=None):
        super().__init__(parent)
        self.no = no
        self._row = edit_row
        self._cancel = None
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle('编辑订阅' if edit_row else '群资料')
        self.setMinimumSize(440, 320)
        self.resize(580, 320 if edit_row else 410)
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
        self.title.setText(f'群号：{no}')
        form.addWidget(self.title)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName('群资料')
        form.addWidget(self.details, 1)
        if edit_row:
            self._set_title(edit_row.name)
            self.details.setPlainText('当前来源：' + ('分享链接' if edit_row.source == 'share' else '登录查询')
                                      + '\n只替换此群的查询来源，保留群名和人数历史。')
            field = QHBoxLayout()
            label = QLabel('新来源 *')
            self.input = QLineEdit()
            self.input.setPlaceholderText('该群完整资料分享链接，或原群号（需登录）')
            self.input.setEchoMode(QLineEdit.Password)
            self.input.setAccessibleName('新订阅来源')
            self.input.setClearButtonEnabled(True)
            label.setBuddy(self.input)
            field.addWidget(label)
            field.addWidget(self.input, 1)
            form.addLayout(field)
        self.status = QLabel('* 为必填。完整资料分享链接可免登录查询。' if edit_row else '正在读取已有资料…')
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
        self.close_btn = buttons.addButton('取消' if edit_row else '关闭', QDialogButtonBox.RejectRole)
        self.submit = buttons.addButton('保存' if edit_row else '刷新资料', QDialogButtonBox.ActionRole)
        self.submit.setProperty('variant', 'primary')
        self.submit.setDefault(True)
        self.close_btn.clicked.connect(self.reject)
        self.submit.clicked.connect(self._submit)
        layout.addWidget(buttons)
        if edit_row:
            self.input.setFocus()
        else:
            self._load(False)

    def _set_title(self, name):
        compact = ' '.join(name.split())
        self.title.setText((compact if len(compact) <= 36 else compact[:35] + '…') + ' · ' + self.no)

    def _show_data(self, data, fresh):
        self._set_title(data['name'])
        source = {'login': '登录查询', 'share': '分享链接'}.get(data['source'], '未订阅')
        limit = data['limit']
        if limit is None and data.get('last_limit') is not None:
            limit = f"{data['last_limit']}（历史记录：{data['limit_at']}）"
        fields = [('群名', data['name']), ('群号', self.no), ('人数', data['members']), ('人数上限', limit),
                  ('建群时间', data['created']), ('群标签', data['tags']), ('来源', source),
                  ('查询时间' if fresh else '最近记录', data['updated']), ('群简介', data['notice'])]
        self.details.setPlainText('\n'.join(
            f"{key}：{value if value not in ('', None) else '暂无资料'}" for key, value in fields))
        self.submit.setEnabled(bool(data['source']))
        self.status.setText(('已读取本次群资料，未公开的字段显示为暂无资料。' if fresh else
                             '当前显示本地记录。刷新资料只查询此群，不会新增人数记录。')
                            if data['source'] else '该群未订阅，仅展示已有资料。')

    def _submit(self):
        if self._cancel is not None:
            return
        if not self._row:
            self._load(True)
            return
        text = self.input.text().strip()
        if not text:
            self.status.setText('请输入该群的新来源')
            self.input.setFocus()
            return
        if not self._confirm('更换订阅来源', f'更换群 {self.no} 的订阅来源？',
                             '验证成功后将使用新来源刷新，已有历史保留。', '更换来源'):
            return
        self._load(True, text)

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

    def _load(self, fresh, text=''):
        self._cancel = event = threading.Event()
        self.submit.setEnabled(False)
        self.close_btn.setText('停止')
        self.progress.show()
        if self._row:
            self.input.setEnabled(False)
            self.status.setText('正在核对群号和订阅来源…')
        elif fresh:
            self.status.setText('正在查询群资料…')

        def work():
            if self._row:
                return service.edit_source(self.no, text, revision=self._row.revision,
                                           confirmed=True, cancel=event.is_set)
            return service.group_profile(self.no, refresh=fresh, cancel=event.is_set)

        def done(result, err):
            from shiboken6 import isValid
            if not isValid(self):
                return
            self._cancel = None
            self.progress.hide()
            self.close_btn.setEnabled(True)
            self.close_btn.setText('取消' if self._row else '关闭')
            self.submit.setEnabled(True)
            if self._row:
                self.input.setEnabled(True)
            if err or (event.is_set() and not self._row):
                self.status.setText('已取消' if event.is_set() else
                                    ('保存失败：' if self._row else '读取资料失败：') + err)
                self.submit.setText('重试')
                if self._row:
                    self.input.setFocus()
                return
            if self._row:
                self.input.clear()
                self.parentWidget()._source_saved(result)
                self.accept()
            else:
                self._show_data(result, fresh)

        run_bg(work, done, owner=self)

    def reject(self):
        if self._cancel is not None:
            self._cancel.set()
            self.close_btn.setEnabled(False)
            self.status.setText('正在停止，请等待当前查询结束…')
            return
        if self._row and self.input.text() and not self._confirm(
                '放弃修改', '放弃修改？', '新输入的来源不会保存。', '放弃修改'):
            return
        super().reject()


class QQGroupsDialog(QDialog):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.setWindowTitle("QQ群订阅")
        self.setModal(False)
        self.resize(1040, 720)
        self.setMinimumSize(760, 520)
        self.setAttribute(Qt.WA_DeleteOnClose, False)

        self._rows: list[service.QQGroupRow] = []
        self._deltas: dict[str, tuple[int | None, bool]] = {}
        self._busy = False
        self._cancel: threading.Event | None = None
        self._positioned = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        hint = QLabel(_HINT)
        hint.setProperty("role", "caption")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        toolbar = QFrame()
        toolbar.setProperty("variant", "toolbar")
        tv = QVBoxLayout(toolbar)
        tv.setContentsMargins(12, 12, 12, 12)
        tv.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.input = QLineEdit()
        self.input.setEchoMode(QLineEdit.Password)
        self.input.setClearButtonEnabled(True)
        self.input.setPlaceholderText(
            "完整群资料分享链接（免登录）或群号（需登录）")
        self.input.returnPressed.connect(self._save_link)
        row.addWidget(self.input, 1)

        self.bulk_btn = QPushButton("批量导入")
        self.bulk_btn.clicked.connect(self._bulk_import)
        row.addWidget(self.bulk_btn)

        self.save_btn = QPushButton("保存链接")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.clicked.connect(self._save_link)
        row.addWidget(self.save_btn)
        tv.addLayout(row)
        source_row = row

        row = QHBoxLayout()
        row.setSpacing(8)
        self.edit_btn = QPushButton("编辑")
        self.edit_btn.setToolTip("选中已订阅的群，更换该群的查询来源")
        self.edit_btn.clicked.connect(self._edit_source)
        row.addWidget(self.edit_btn)
        self.profile_btn = QPushButton("查看资料")
        self.profile_btn.setToolTip("查看所选群的基本资料，双击群行也可打开")
        self.profile_btn.clicked.connect(self._show_profile)
        row.addWidget(self.profile_btn)
        self.generate_btn = QPushButton("生成分享链接")
        self.generate_btn.setToolTip(
            "通过本机 SnowLuma（OneBot HTTP 的 get_group_share_link）为所选群生成完整群资料分享链接，"
            "读取分享页后免登录订阅；不会显示或外传链接内容")
        self.generate_btn.clicked.connect(self._generate_link)
        row.addWidget(self.generate_btn)
        self.history_btn = QPushButton("人数历史")
        self.history_btn.setToolTip("查看选中群的人数历史")
        self.history_btn.clicked.connect(self._show_history)
        row.addWidget(self.history_btn)
        row.addStretch(1)

        self.avatar_btn = QPushButton("下载头像")
        self.avatar_btn.setToolTip("下载全部已订阅群的头像")
        self.avatar_btn.clicked.connect(self._download_avatars)
        row.addWidget(self.avatar_btn)
        self.refresh_btn = QPushButton("刷新全部")
        self.refresh_btn.clicked.connect(self._refresh)
        row.addWidget(self.refresh_btn)

        self.more_btn = QPushButton("更多")
        self.more_btn.setProperty("menuButton", True)
        more = QMenu(self)
        export_action = more.addAction("导出 Excel")
        export_action.triggered.connect(self._export)
        dir_action = more.addAction("打开保存目录")
        dir_action.triggered.connect(self._open_dir)
        avatar_action = more.addAction("重下群头像（覆盖已有）")
        avatar_action.triggered.connect(self._refresh_avatars)
        more.addSeparator()
        self.login_action = more.addAction("按群号订阅全部（需登录）")
        self.login_action.triggered.connect(self._subscribe_catalog_by_login)
        self.generate_missing_action = more.addAction("为缺少分享链接的群生成")
        self.generate_missing_action.triggered.connect(self._generate_missing)
        self.snowluma_dir_action = more.addAction("SnowLuma 目录…")
        self.snowluma_dir_action.triggered.connect(self._choose_snowluma_dir)
        more.addSeparator()
        self.delete_action = more.addAction("删除订阅")
        self.delete_action.setEnabled(False)
        self.delete_action.triggered.connect(self._delete)
        self.more_btn.setMenu(more)
        source_row.insertWidget(source_row.indexOf(self.save_btn), self.more_btn)

        tv.addLayout(row)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setTextVisible(True)
        progress_row.addWidget(self.progress, 1)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setVisible(False)
        self.stop_btn.clicked.connect(self._stop)
        progress_row.addWidget(self.stop_btn)
        tv.addLayout(progress_row)

        self.status = QLabel("")
        self.status.setProperty("role", "caption")
        self.status.setWordWrap(True)
        tv.addWidget(self.status)
        layout.addWidget(toolbar)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for index, width in ((1, 110), (2, 80), (3, 70), (4, 190), (5, 90)):
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.table.setColumnWidth(index, width)
        self.table.itemSelectionChanged.connect(self._on_selection)
        self.table.cellDoubleClicked.connect(self._show_profile)
        self._sorter = GroupTableSort(self.table, 1)
        layout.addWidget(self.table, 1)

        self.footnote = QLabel("定时刷新在「任务 → 粉丝群快照」设置；QQ 群与粉丝群共用该任务。")
        self.footnote.setProperty("role", "caption")
        self.footnote.setWordWrap(True)
        layout.addWidget(self.footnote)

        self._reload_rows()

    # ---------- 数据 ----------
    def _reload_rows(self):
        rows = service.catalog()
        for row in rows:
            if row.no in self._deltas:
                row.change, row.is_new = self._deltas[row.no]
        self._apply_rows(rows)
        subscribed = sum(1 for row in rows if row.share_url)
        if not self.status.text():
            self.status.setText(
                f"共 {len(rows)} 个群，已订阅 {subscribed} 个；未订阅的群不会抓人数。"
                "完整资料分享链接可免登录订阅，按群号订阅需要登录。")
        sync = getattr(self.page, "_refresh_task_label", None)
        if callable(sync):
            sync()
        view = getattr(self.page, "_refresh_qq_view", None)
        if callable(view):
            view()

    def _apply_rows(self, rows: list[service.QQGroupRow]):
        selected = self._sorter.selected_number()
        self._rows = rows
        self._sorter.attach(self._rows)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            name = QTableWidgetItem(row.name or "-")
            name.setToolTip(row.name or "")
            self.table.setItem(index, 0, name)
            number = QTableWidgetItem(row.no)
            number.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(index, 1, number)
            member = QTableWidgetItem(row.member_text)
            member.setTextAlignment(Qt.AlignCenter)
            if row.member_count is not None:
                member.setData(table_sort.SORT_KEY_ROLE, row.member_count)
            self.table.setItem(index, 2, member)
            delta = QTableWidgetItem(row.delta_text)
            delta.setTextAlignment(Qt.AlignCenter)
            if row.change is not None:
                delta.setData(table_sort.SORT_KEY_ROLE, row.change)
            self.table.setItem(index, 3, delta)
            status = QTableWidgetItem(row.status or "-")
            status.setTextAlignment(Qt.AlignCenter)
            status.setToolTip(f"{row.status} {row.fetched_at}".strip())
            self.table.setItem(index, 4, status)
            if row.source == "share":
                link_text = "分享链接"
                link_tip = "已保存完整群资料分享链接，刷新无需登录（不显示链接内容）"
            elif row.source == "login":
                link_text = "登录查询"
                link_tip = "已按群号订阅，刷新需要登录"
            else:
                link_text = "未订阅"
                link_tip = "粘贴该群完整资料分享链接（免登录）或群号（需登录）即可订阅"
            link = QTableWidgetItem(link_text)
            link.setTextAlignment(Qt.AlignCenter)
            link.setToolTip(link_tip)
            self.table.setItem(index, 5, link)
        self._sorter.apply()
        self._sorter.select_number(selected)
        self._on_selection()

    def _selected(self) -> service.QQGroupRow | None:
        selection = self.table.selectionModel().selectedRows()
        row = selection[0].row() if len(selection) == 1 else -1
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def _on_selection(self):
        row = self._selected()
        selected = not self._busy and row is not None
        subscribed = selected and bool(row.share_url)
        self.delete_action.setEnabled(subscribed)
        self.edit_btn.setEnabled(subscribed)
        self.profile_btn.setEnabled(selected)
        self.history_btn.setEnabled(selected)
        self.generate_btn.setEnabled(selected)

    def _show_profile(self):
        row = self._selected()
        if row and not self._busy:
            QQProfileDialog(self, row.no).show()

    def _edit_source(self):
        row = self._selected()
        if row and row.share_url and not self._busy:
            QQProfileDialog(self, row.no, edit_row=row).show()

    def _source_saved(self, result):
        self._reload_rows()
        for index, row in enumerate(self._rows):
            if row.no == result['no']:
                self.table.selectRow(index)
                break
        self.status.setText(f"已更换群 {result['no']} 的订阅来源，核对时为 {result['members']} 人。")

    # ---------- 状态 ----------
    def _set_busy(self, busy: bool, text: str = "", indeterminate: bool = False,
                  total: int = 0):
        self._busy = busy
        for widget in (self.input, self.save_btn, self.bulk_btn,
                       self.refresh_btn, self.avatar_btn, self.more_btn,
                       self.generate_btn):
            widget.setEnabled(not busy)
        self._on_selection()
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0 if indeterminate else max(1, total))
            self.progress.setValue(0)
        self.stop_btn.setVisible(busy and self._cancel is not None)
        self.stop_btn.setEnabled(True)
        if text:
            self.status.setText(text)

    def _set_progress(self, index: int, total: int, label: str):
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(index)
        self.status.setText(f"正在处理 {index}/{total}：{label}")

    def _stop(self):
        if self._cancel is not None:
            self._cancel.set()
            self.stop_btn.setEnabled(False)
            self.status.setText("正在停止，当前请求完成后结束...")

    # ---------- 操作 ----------
    def _save_link(self):
        if self._busy:
            return
        text = self.input.text().strip()
        if not text:
            self.status.setText("请粘贴完整群资料分享链接（免登录）或群号（需登录）")
            return
        self._cancel = None
        self._set_busy(True, "正在读取 QQ 群资料...", indeterminate=True)

        def done(result, err):
            if err:
                self._set_busy(False, f"保存失败：{err}")
                return
            self.input.clear()
            self._deltas[result.no] = (result.change, result.is_new)
            self._reload_rows()
            for index, row in enumerate(self._rows):
                if row.no == result.no:
                    self.table.selectRow(index)
                    break
            self._set_busy(False, f"已更新：{result.name}（{result.member_text} 人）")

        run_bg(lambda: service.save_link(text), done, owner=self)

    def _generate_link(self):
        if self._busy:
            return
        row = self._selected()
        if row is None:
            self.status.setText("请先在列表中选择一个群，再点「生成分享链接」。")
            return
        self._cancel = None
        shown = row.name or row.no
        self._set_busy(True, f"正在通过本机 SnowLuma 为 {shown} 生成分享链接...",
                       indeterminate=True)

        def done(result, err):
            if err:
                self._set_busy(False, f"生成分享链接失败：{err}")
                return
            self._deltas[result.no] = (result.change, result.is_new)
            self._reload_rows()
            for index, item in enumerate(self._rows):
                if item.no == result.no:
                    self.table.selectRow(index)
                    break
            self._set_busy(False, f"已生成分享链接并订阅：{result.name}（{result.member_text} 人）")

        run_bg(lambda: share_generator.subscribe_group(row.no), done, owner=self)

    def _generate_missing(self):
        if self._busy:
            return
        pending = sum(1 for row in service.catalog() if row.source != "share")
        if not pending:
            self.status.setText("所有群都已保存完整分享链接，无需生成。")
            return
        self._cancel = threading.Event()
        self._set_busy(True, f"正在通过本机 SnowLuma 为 {pending} 个群生成分享链接...",
                       total=pending)

        def progress(index, count, label):
            post_to_main(self._set_progress, index, count, label)

        def work():
            return share_generator.subscribe_missing(
                progress=progress, cancel=self._cancel)

        def done(result, err):
            if err:
                self._set_busy(False, f"生成分享链接失败：{err}")
                return
            for row in result["results"]:
                self._deltas[row.no] = (row.change, row.is_new)
            self._reload_rows()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {result['ok']}/{result['total']} 个群）"
            elif errors and not result["ok"]:
                text = f"生成分享链接失败：{errors[0][1]}"
            elif errors:
                text = (f"已生成分享链接并订阅 {result['ok']}/{result['total']} 个群，"
                        f"失败 {len(errors)} 个：{errors[0][1]}")
            else:
                text = f"已生成分享链接并订阅 {result['ok']} 个群"
            self._set_busy(False, text)

        run_bg(work, done, owner=self)

    def _choose_snowluma_dir(self):
        if self._busy:
            return
        folder = QFileDialog.getExistingDirectory(
            self, "选择 SnowLuma-QQShare 目录（包含 config/onebot_*.json）",
            share_generator.snowluma_start_dir())
        if not folder:
            return
        try:
            saved = share_generator.set_snowluma_dir(folder)
        except Exception as exc:  # noqa: BLE001 - 返回明确设置失败原因
            self.status.setText(f"SnowLuma 目录设置失败：{exc}")
            return
        self.status.setText(f"SnowLuma 目录已设为：{saved}")

    def _bulk_import(self):
        if self._busy:
            return
        dialog = _BulkImportDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        urls = dialog.urls()
        if not urls:
            return
        self._cancel = threading.Event()
        self._set_busy(True, f"正在导入 {len(urls)} 条订阅...",
                       total=len(urls))

        def work():
            results, errors = [], []
            for index, url in enumerate(urls, 1):
                if self._cancel is not None and self._cancel.is_set():
                    break
                post_to_main(self._set_progress, index, len(urls),
                             f"第 {index} 条")
                try:
                    results.append(service.save_link(url))
                except Exception as exc:  # noqa: BLE001 - 逐条返回错误
                    errors.append((index, str(exc)))
            return {"results": results, "errors": errors,
                    "cancelled": bool(self._cancel and self._cancel.is_set())}

        def done(result, err):
            if err:
                self._set_busy(False, f"批量导入失败：{err}")
                return
            for row in result["results"]:
                self._deltas[row.no] = (row.change, row.is_new)
            self._reload_rows()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {len(result['results'])}/{len(urls)} 条）"
            elif errors:
                text = (f"已导入 {len(result['results'])}/{len(urls)} 条，"
                        f"失败 {len(errors)} 条：{errors[0][1]}")
            else:
                text = f"已导入 {len(result['results'])} 条订阅"
            self._set_busy(False, text)

        run_bg(work, done, owner=self)

    def _subscribe_catalog_by_login(self):
        if self._busy:
            return
        self._cancel = threading.Event()
        total = len(service.catalog())
        self._set_busy(True, "正在按群号订阅预置群...", total=total)

        def progress(index, count, label):
            post_to_main(self._set_progress, index, count, label)

        def work():
            return service.subscribe_catalog_by_login(
                progress=progress, cancel=self._cancel)

        def done(result, err):
            if err:
                self._set_busy(False, f"按群号订阅失败：{err}")
                return
            for row in result["results"]:
                self._deltas[row.no] = (row.change, row.is_new)
            self._reload_rows()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {result['ok']}/{result['total']} 个群）"
            elif errors and not result["ok"]:
                text = f"按群号订阅失败：{errors[0][1]}"
            elif errors:
                text = (f"已按群号订阅 {result['ok']}/{result['total']} 个群，"
                        f"失败 {len(errors)} 个：{errors[0][1]}")
            else:
                text = f"已按群号订阅 {result['ok']}/{result['total']} 个群"
            self._set_busy(False, text)

        run_bg(work, done, owner=self)

    def _download_avatars(self):
        """一键下载：只补缺失的头像，已有文件直接复用。"""
        if self._busy:
            return
        total = sum(1 for row in self._rows if row.share_url)
        if not total:
            self.status.setText("还没有订阅的群，可粘贴完整资料分享链接（免登录）或群号（需登录）订阅")
            return
        self._cancel = None
        self._set_busy(True, "正在下载群头像...", total=total)

        def progress(index, count, label):
            post_to_main(self._set_progress, index, count, label)

        def done(result, err):
            if err:
                self._set_busy(False, f"下载头像失败：{err}")
                return
            self._reload_rows()
            if result["errors"]:
                self._set_busy(False, f"已下载 {result['ok']}/{result['total']} 个头像，"
                                      f"失败 {len(result['errors'])} 个")
            else:
                self._set_busy(False, f"已下载 {result['ok']}/{result['total']} 个群头像")

        run_bg(lambda: service.refresh_avatars(force=False, progress=progress),
               done, owner=self)

    def _show_history(self):
        row = self._selected()
        if row is None:
            self.status.setText("请先选中一个群")
            return
        items = service.history(row.no)
        dialog = QDialog(self)
        dialog.setWindowTitle(f"{row.name or row.no} · 人数历史")
        dialog.setModal(False)
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        dialog.resize(720, 520)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)
        head = QLabel(
            f"群号 {row.no} · 共 {len(items)} 条记录（库文件 {service.db_file().name}，最新在前）")
        head.setProperty("role", "caption")
        head.setWordWrap(True)
        layout.addWidget(head)

        table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels(["采集时间", "人数", "上限", "变化", "来源"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for index, width in ((1, 80), (2, 80), (3, 80), (4, 90)):
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            table.setColumnWidth(index, width)
        table.setRowCount(len(items))
        source_text = {"login": "按群号", "share": "分享链接",
                       "task": "定时任务", "import": "导入历史"}
        for r, item in enumerate(items):
            count = item.get("member_count")
            prev = items[r + 1].get("member_count") if r + 1 < len(items) else None
            if isinstance(count, int) and isinstance(prev, int):
                change = count - prev
                change_text = f"+{change}" if change > 0 else str(change)
            else:
                change_text = "-"
            table.setItem(r, 0, QTableWidgetItem(str(item.get("fetched_at") or "")))
            for col, value in ((1, count), (2, item.get("member_limit")), (3, change_text)):
                cell = QTableWidgetItem("-" if value is None else str(value))
                cell.setTextAlignment(Qt.AlignCenter)
                table.setItem(r, col, cell)
            src = QTableWidgetItem(source_text.get(str(item.get("source") or ""),
                                                  item.get("source") or "-"))
            src.setTextAlignment(Qt.AlignCenter)
            table.setItem(r, 4, src)
        layout.addWidget(table, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        dialog.show()
        dialog.raise_()

    def _refresh_avatars(self):
        if self._busy:
            return
        total = sum(1 for row in self._rows if row.share_url)
        if not total:
            self.status.setText("还没有订阅的群，可粘贴完整资料分享链接（免登录）或群号（需登录）订阅")
            return
        self._cancel = None
        self._set_busy(True, "正在重新下载群头像...", total=total)

        def progress(index, count, label):
            post_to_main(self._set_progress, index, count, label)

        def done(result, err):
            if err:
                self._set_busy(False, f"下载头像失败：{err}")
                return
            self._reload_rows()
            if result["errors"]:
                self._set_busy(False, f"已重下 {result['ok']}/{result['total']} 个头像，"
                                      f"失败 {len(result['errors'])} 个")
            else:
                self._set_busy(False, f"已重下 {result['ok']}/{result['total']} 个群头像")

        run_bg(lambda: service.refresh_avatars(progress=progress), done, owner=self)

    def _refresh(self):
        if self._busy:
            return
        total = sum(1 for row in self._rows if row.share_url)
        if not total:
            self.status.setText(
                "还没有订阅的群，可粘贴完整资料分享链接（免登录）或群号（需登录）订阅。")
            return
        self._cancel = threading.Event()
        self._set_busy(True, "正在刷新 QQ 群人数...", total=total)

        def progress(index, count, label):
            post_to_main(self._set_progress, index, count, label)

        def work():
            return service.refresh_all(progress=progress, cancel=self._cancel)

        def done(result, err):
            if err:
                self._set_busy(False, f"刷新失败：{err}")
                return
            for row in result["results"]:
                self._deltas[row.no] = (row.change, row.is_new)
            self._reload_rows()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {result['ok']}/{result['total']} 个群）"
            elif errors:
                text = (f"已刷新 {result['ok']}/{result['total']} 个群，"
                        f"失败 {len(errors)} 个：{errors[0][1]}")
            else:
                text = f"已刷新 {result['ok']}/{result['total']} 个群"
            self._set_busy(False, text)

        run_bg(work, done, owner=self)

    def _delete(self):
        if self._busy:
            return
        row = self._selected()
        if row is None:
            self.status.setText("请先选中一行")
            return
        if not row.share_url:
            self.status.setText("该群还没有订阅来源")
            return
        box = QMessageBox(self)
        box.setWindowTitle("取消订阅")
        box.setText(f"取消订阅「{row.name}」？")
        box.setInformativeText("将停止定时刷新人数，已有快照保留。")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        confirm = box.addButton("取消订阅", QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        if service.remove(row.no):
            self._deltas.pop(row.no, None)
            self._reload_rows()
            self.status.setText(f"已取消订阅：{row.name}（快照保留）")
        else:
            self.status.setText("取消失败：这条订阅已不存在")

    def _export(self):
        if self._busy:
            return
        rows = list(self._rows)
        if not any(row.share_url for row in rows):
            self.status.setText("还没有可导出的群")
            return
        self._cancel = None
        self._set_busy(True, "正在导出 Excel...", indeterminate=True)

        def done(path, err):
            if err:
                self._set_busy(False, f"导出失败：{err}")
                return
            self.status.setText(f"已导出：{os.path.basename(str(path))}")
            self.status.setToolTip(str(path))
            self._set_busy(False)

        run_bg(lambda: service.export_rows(rows), done, owner=self)

    def _open_dir(self):
        path = service.export_dir()
        try:
            if not path.exists():
                self.status.setText("保存目录尚未创建（先刷新一次人数）")
                return
            os.startfile(str(path))
        except OSError as exc:
            self.status.setText(f"打开目录失败：{exc}")

    def showEvent(self, event):
        super().showEvent(event)
        if not self._positioned:
            self._positioned = True
            screen = self.screen()
            if screen is not None:
                available = screen.availableGeometry()
                self.resize(min(self.width(), max(760, available.width() - 40)),
                            min(self.height(), max(520, available.height() - 40)))
            parent = self.parentWidget()
            if parent is not None:
                geometry = parent.window().frameGeometry()
                self.move(geometry.center().x() - self.width() // 2,
                          geometry.center().y() - self.height() // 2)
        if not self._busy:
            self._reload_rows()

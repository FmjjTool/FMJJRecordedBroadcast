"""Local, read-only fan-group overview and record details."""
from __future__ import annotations

from datetime import datetime, timedelta
from html import escape

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QActionGroup, QColor, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QInputDialog, QLabel,
    QMenu, QProgressBar, QPushButton, QSpinBox, QStackedWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui_qt import table_sort, theme
from gui_qt.common import run_bg
from gui_qt.safe_image import qimage_from_raster
from gui_qt.table_columns import configure_table_columns
from toolbox import fan_groups_history as history
from toolbox.image_safety import image_raster


def _count_text(count, change):
    """Same idea as the media tracker: value plus an arrow to the last capture."""
    if count is None:
        return '未知'
    text = f'{count:,}'
    if change is None:
        return text
    if change > 0:
        return f'{text} ↑{change:,}'
    if change < 0:
        return f'{text} ↓{-change:,}'
    return text


class FanGroupHistoryDialog(QDialog):
    PAGE_SIZE = 200
    _FIELDS = ('fetched_at', 'member_count', 'member_limit', 'entry_limit', 'name')
    _OVERVIEW_FIELDS = ('name', 'member_count', 'fetched_at')

    def __init__(self, parent, platform: str, owner_id: str, group_id: str = ''):
        super().__init__(parent)
        self._ui_ready = False
        short_owner = ('全部群' if owner_id == 'all' else
                       owner_id if len(owner_id) <= 16 else owner_id[:6] + '…' + owner_id[-4:])
        self._title = f'粉丝群历史 · {history.PLATFORM_LABELS.get(platform, platform)} · {short_owner}'
        self.setWindowTitle(self._title)
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setProperty('windowSurface', True)
        self.resize(960, 720)
        self.setMinimumSize(600, 480)
        self._platform, self._owner_id = platform, owner_id
        self._requested_group = group_id
        self._records, self._filtered, self._overview, self._detail_records = [], [], [], []
        self._preview_cache = {}
        self._page = self._overview_page = 1
        self._read_limit = 200
        self._positioned = False
        self._snapshot_count, self._truncated = 0, False
        self._load_error = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)
        tools = QHBoxLayout()
        tools.addWidget(QLabel('群'))
        self.group_box = QComboBox()
        self.group_box.setMinimumWidth(120)
        self.group_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group_box.setMinimumContentsLength(8)
        self.group_box.setFocusPolicy(Qt.StrongFocus)
        self.group_box.setAccessibleName('选择群')
        self.group_box.addItem('全部群', '')
        self.group_box.currentIndexChanged.connect(self._group_changed)
        tools.addWidget(self.group_box, 1)
        tools.addWidget(QLabel('时间'))
        self.range_box = QComboBox()
        self.range_box.setFocusPolicy(Qt.StrongFocus)
        self.range_box.setAccessibleName('历史时间范围')
        for text, days in (('全部已保存', 0), ('近 7 天', 7), ('近 30 天', 30), ('近 90 天', 90)):
            self.range_box.addItem(text, days)
        self.range_box.currentIndexChanged.connect(self._filter)
        tools.addWidget(self.range_box)
        self.more_btn = QPushButton('更多')
        self.more_btn.setProperty('menuButton', True)
        menu = QMenu(self.more_btn)
        self._limit_actions = QActionGroup(menu)
        for limit in (20, 50, 100, 200):
            action = menu.addAction(f'读取最近 {limit} 次')
            action.setCheckable(True)
            action.setChecked(limit == 200)
            self._limit_actions.addAction(action)
            action.setData(limit)
            action.triggered.connect(lambda _checked=False, value=limit: self._set_limit(value))
        menu.addSeparator()
        menu.addAction('自定义读取次数…', self._custom_limit)
        self.more_btn.setMenu(menu)
        tools.addWidget(self.more_btn)
        self.refresh_btn = QPushButton('刷新')
        self.refresh_btn.setToolTip('重新读取本地记录')
        self.refresh_btn.clicked.connect(self.reload)
        tools.addWidget(self.refresh_btn)
        layout.addLayout(tools)

        self.status = QLabel('读取本地历史中')
        self.status.setWordWrap(True)
        self.status.setProperty('role', 'caption')
        self.status.setToolTip('账号：全部 QQ 群' if owner_id == 'all' else f'账号编号：{owner_id}')
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        layout.addWidget(self.progress)
        self.empty = QLabel('还没有本地历史，请先完成一次查询或等待定时记录')
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.empty)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        overview = QWidget()
        overview_layout = QVBoxLayout(overview)
        overview_layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QLabel('')
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        overview_layout.addWidget(self.summary)
        self.overview_table = self._make_table(
            ['群名', '最新人数', '最近记录'],
            {0: 120, 1: 100, 2: 112}, (0, 2))
        self.overview_table.installEventFilter(self)
        self.overview_table.verticalHeader().setDefaultSectionSize(52)
        self.overview_table.cellClicked.connect(self._open_overview_row)
        self.overview_table.activated.connect(lambda index: self._open_overview_row(index.row(), index.column()))
        self._overview_sorter = table_sort.install_callback(
            self.overview_table, self._overview_sort_changed, tri_state=True)
        overview_layout.addWidget(self.overview_table, 1)
        self.overview_footer = QHBoxLayout()
        self.overview_label = QLabel('')
        self.overview_footer.addWidget(self.overview_label)
        self.overview_footer.addStretch(1)
        overview_layout.addLayout(self.overview_footer)
        self.overview_pager = self._make_pager(overview_layout, overview=True)
        self.stack.addWidget(overview)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        preview = QFrame()
        preview.setProperty('variant', 'card')
        preview_row = QHBoxLayout(preview)
        preview_row.setContentsMargins(12, 10, 12, 10)
        preview_row.setSpacing(12)
        self.preview_avatar = QLabel('无头像')
        self.preview_avatar.setFixedSize(64, 64)
        self.preview_avatar.setAlignment(Qt.AlignCenter)
        self.preview_avatar.setProperty('role', 'caption')
        self.preview_avatar.setToolTip('本地群头像')
        self.preview_avatar.setStyleSheet(
            'border: 1px solid palette(mid); border-radius: 6px; '
            'background: palette(alternate-base);')
        preview_row.addWidget(self.preview_avatar, 0, Qt.AlignTop)
        preview_info = QVBoxLayout()
        preview_info.setSpacing(4)
        self.preview_title = QLabel('')
        self.preview_title.setProperty('role', 'sectionTitle')
        self.preview_title.setTextFormat(Qt.PlainText)
        self.preview_title.setWordWrap(True)
        self.preview_title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        preview_info.addWidget(self.preview_title)
        self.preview_meta = QLabel('')
        self.preview_meta.setTextFormat(Qt.PlainText)
        self.preview_meta.setWordWrap(True)
        self.preview_meta.setTextInteractionFlags(Qt.TextSelectableByMouse)
        preview_info.addWidget(self.preview_meta)
        preview_row.addLayout(preview_info, 1)
        self.preview_card = preview
        detail_layout.addWidget(self.preview_card)
        heading = QHBoxLayout()
        self.back_btn = QPushButton('返回概览')
        self.back_btn.clicked.connect(lambda: self.select_group(''))
        heading.addWidget(self.back_btn)
        self.detail_summary = QLabel('')
        self.detail_summary.setTextFormat(Qt.PlainText)
        self.detail_summary.setWordWrap(True)
        heading.addWidget(self.detail_summary, 1)
        detail_layout.addLayout(heading)
        self.table = self._make_table(
            ['采集时间', '人数', '上限', '进群条件', '当次群名'],
            {0: 140, 1: 90, 2: 60, 3: 100, 4: 100}, (0, 4))
        self._sorter = table_sort.install_callback(
            self.table, self._sort_changed, skip_columns=(), tri_state=True)
        detail_layout.addWidget(self.table, 2)
        footer = QHBoxLayout()
        self.page_label = QLabel('')
        footer.addWidget(self.page_label)
        footer.addStretch(1)
        detail_layout.addLayout(footer)
        self.pager = self._make_pager(detail_layout)
        self.stack.addWidget(detail)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText('关闭')
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self._ui_ready = True
        self.reload()

    def eventFilter(self, watched, event):
        if (watched is getattr(self, 'overview_table', None)
                and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)):
            self._open_overview_row(self.overview_table.currentRow())
            return True
        return super().eventFilter(watched, event)

    @staticmethod
    def _make_table(headers, minimums, stretch):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setSelectionMode(QTableWidget.SingleSelection)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        configure_table_columns(table, minimums=minimums, stretch=stretch, auto_fit=True)
        return table

    def _make_pager(self, layout, *, overview=False):
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        first, previous = QPushButton('首页'), QPushButton('上一页')
        following, last = QPushButton('下一页'), QPushButton('末页')
        box = QSpinBox()
        box.setRange(1, 1)
        box.setAccessibleName('群概览页码' if overview else '历史页码')
        box.setFocusPolicy(Qt.StrongFocus)
        first.clicked.connect(lambda: box.setValue(1))
        previous.clicked.connect(lambda: box.setValue(box.value() - 1))
        following.clicked.connect(lambda: box.setValue(box.value() + 1))
        last.clicked.connect(lambda: box.setValue(box.maximum()))
        box.valueChanged.connect(self._set_overview_page if overview else self._set_page)
        for widget in (first, previous, box, following, last):
            row.addWidget(widget)
        if overview:
            self._overview_paging = (first, previous, box, following, last)
        else:
            self.first_btn, self.prev_btn, self.page_box, self.next_btn, self.last_btn = (
                first, previous, box, following, last)
        layout.addWidget(holder)
        return holder

    def _custom_limit(self):
        limit, accepted = QInputDialog.getInt(self, '读取范围', '最近保存次数', self._read_limit, 1, 200)
        if accepted:
            self._set_limit(limit)

    def _set_limit(self, limit):
        self._read_limit = limit
        for action in self._limit_actions.actions():
            action.setChecked(action.data() == limit)
        self.reload()

    def reload(self):
        if not self.refresh_btn.isEnabled():
            return
        self._load_error = False
        self._preview_cache.clear()
        for control in (self.refresh_btn, self.group_box, self.more_btn):
            control.setEnabled(False)
        self.progress.show()
        self.status.setText('读取本地历史中')

        def done(result, error):
            from shiboken6 import isValid
            if not isValid(self):
                return
            for control in (self.refresh_btn, self.group_box, self.more_btn):
                control.setEnabled(True)
            self.progress.hide()
            self._load_error = bool(error)
            if error:
                self._records = []
                self._snapshot_count, self._truncated = 0, False
                self._filter()
                return
            self._records = result['records']
            self._snapshot_count = result['snapshot_count']
            self._truncated = result['truncated']
            self.group_box.blockSignals(True)
            self.group_box.clear()
            self.group_box.addItem('全部群', '')
            for group in result['groups']:
                self.group_box.addItem(group['name'] or group['group_id'], group['group_id'])
                self.group_box.setItemData(self.group_box.count() - 1, escape(group['group_id']), Qt.ToolTipRole)
            searchable = self.group_box.count() > 12
            self.group_box.setEditable(searchable)
            self.group_box.setInsertPolicy(QComboBox.NoInsert)
            if searchable:
                self.group_box.completer().setFilterMode(Qt.MatchContains)
                self.group_box.completer().setCaseSensitivity(Qt.CaseInsensitive)
            self.group_box.setCurrentIndex(max(0, self.group_box.findData(self._requested_group)))
            self.group_box.blockSignals(False)
            self._filter()

        try:
            run_bg(lambda: history.load_history(self._platform, self._owner_id, limit=self._read_limit),
                   done, owner=self.parentWidget())
        except Exception:
            done(None, '无法开始读取历史')

    def select_group(self, group_id):
        self._requested_group = group_id
        index = self.group_box.findData(group_id)
        if index >= 0:
            self.group_box.setCurrentIndex(index)

    def _group_changed(self, _index):
        self._requested_group = self.group_box.currentData() or ''
        self._filter()

    def _range_records(self):
        days = self.range_box.currentData()
        if not days:
            return self._records
        today = datetime.now().date()
        start = (today - timedelta(days=days - 1)).isoformat()
        end = today.isoformat()
        return [row for row in self._records if start <= row['fetched_at'][:10] <= end]

    def _filter(self, *_args):
        rows = self._range_records()
        group_id = self.group_box.currentData() or ''
        self._filtered = [row for row in rows if row['group_id'] == group_id]
        self._filtered = sorted(self._filtered, key=lambda row: row['fetched_at'], reverse=True)
        self._detail_records = list(self._filtered)
        grouped = {}
        for row in sorted(rows, key=lambda row: row['fetched_at'], reverse=True):
            grouped.setdefault(row['group_id'], []).append(row)
        self._overview = []
        for identity, records in grouped.items():
            recent = records[0]
            same_time = [row for row in records if row['fetched_at'] == recent['fetched_at']]
            row = dict(recent, ambiguous=len(same_time) > 1, records=records)
            if row['ambiguous']:
                row['member_count'] = row['change'] = None
            self._overview.append(row)
        self._sort_overview()
        column = self._sorter.col
        if column >= 0:
            self._filtered = table_sort.sort_records(
                self._filtered, lambda row: self._sort_key(row, self._FIELDS[column]),
                self._sorter.ascending)
        self._page = self._overview_page = 1
        self.stack.setCurrentIndex(1 if group_id else 0)
        self._update_status(rows)
        self._render_overview()
        self._render()
        self._update_preview()

    def _update_status(self, rows):
        if self._load_error:
            self.status.setText('读取历史失败')
            self.empty.setText('本地记录无法读取或超出范围。可在「更多」减少读取次数后刷新重试')
        elif not self._records:
            self.status.setText(f'已读取 {self._snapshot_count} 次本地记录')
            self.empty.setText('已保存的记录中没有群资料' if self._snapshot_count else
                               '还没有本地历史，请先完成一次查询或等待定时记录')
        else:
            oldest = min(row['fetched_at'] for row in self._records)
            newest = max(row['fetched_at'] for row in self._records)
            scope = f'仅最近 {self._snapshot_count} 次，较早记录未加载' if self._truncated else f'共 {self._snapshot_count} 次记录'
            self.status.setText(f'{oldest[:10]} 至 {newest[:16]} · {scope}'
                                + (' · 时间按本机日期筛选' if self.range_box.currentData() else ''))
            self.empty.setText('所选时间内没有记录，可切换「全部已保存」或刷新')
        visible = bool(rows) and not self._load_error
        self.empty.setVisible(not visible)
        self.stack.setVisible(visible)

    def _sort_overview(self):
        column = self._overview_sorter.col
        if column >= 0:
            field = self._OVERVIEW_FIELDS[column]
            self._overview = table_sort.sort_records(
                self._overview, lambda row: self._sort_key(row, field),
                self._overview_sorter.ascending)

    @staticmethod
    def _sort_key(row, field):
        return (2, row[field]) if field == 'fetched_at' else table_sort.sort_key(row.get(field))

    def _overview_sort_changed(self, _column, _ascending):
        self._filter()

    def _sort_changed(self, _column, _ascending):
        self._filter()

    def _set_page(self, page):
        self._page = page
        self._render()

    def _set_overview_page(self, page):
        self._overview_page = page
        self._render_overview()

    def _open_overview_row(self, row, _column=0):
        item = self.overview_table.item(row, 0)
        if item is not None:
            self.select_group(item.data(Qt.UserRole))

    def _paging(self, widgets, count, page):
        first, previous, box, following, last = widgets
        pages = max(1, (count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        page = min(max(1, page), pages)
        box.blockSignals(True)
        box.setRange(1, pages)
        box.setValue(page)
        box.blockSignals(False)
        first.setEnabled(page > 1)
        previous.setEnabled(page > 1)
        following.setEnabled(page < pages)
        last.setEnabled(page < pages)
        box.setEnabled(pages > 1)
        return page, pages

    def _render_overview(self):
        selected = self.overview_table.currentItem()
        selected_id = selected.data(Qt.UserRole) if selected is not None else None
        scroll = self.overview_table.verticalScrollBar().value()
        count = len(self._overview)
        growing = sum(row['change'] is not None and row['change'] > 0 for row in self._overview)
        falling = sum(row['change'] is not None and row['change'] < 0 for row in self._overview)
        self.summary.setText(f'{count} 个群 · {growing} 个增长 · {falling} 个减少')
        self._overview_page, pages = self._paging(self._overview_paging, count, self._overview_page)
        self.overview_pager.setVisible(pages > 1)
        self.overview_label.setText(f'点击群查看明细 · 第 {self._overview_page} / {pages} 页'
                                    if pages > 1 else '点击群查看明细')
        start = (self._overview_page - 1) * self.PAGE_SIZE
        rows = self._overview[start:start + self.PAGE_SIZE]
        self.overview_table.clearSelection()
        self.overview_table.setCurrentCell(-1, -1)
        self.overview_table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            count_text = ('不确定' if row['ambiguous']
                          else _count_text(row['member_count'], row['change']))
            texts = [row['name'] or row['group_id'], count_text, row['fetched_at'][5:16]]
            for column, text in enumerate(texts):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, row['group_id'])
                item.setToolTip(escape(row['fetched_at'] if column == 2 else text))
                if column == 1:
                    item.setTextAlignment(Qt.AlignCenter)
                    self._color_change(item, None if row['ambiguous'] else row['change'])
                self.overview_table.setItem(index, column, item)
            if row['group_id'] == selected_id:
                self.overview_table.setCurrentCell(index, 0)
        self.overview_table.verticalScrollBar().setValue(scroll)

    @staticmethod
    def _color_change(item, value):
        if value:
            item.setForeground(QColor(theme.color('success' if value > 0 else 'danger')))

    def _render(self):
        selected = self.table.currentItem()
        selected_id = selected.data(Qt.UserRole) if selected is not None else None
        scroll = self.table.verticalScrollBar().value()
        count = len(self._filtered)
        self._page, pages = self._paging(
            (self.first_btn, self.prev_btn, self.page_box, self.next_btn, self.last_btn), count, self._page)
        self.pager.setVisible(pages > 1)
        self.page_label.setText(f'共 {count:,} 条' if pages == 1 else f'第 {self._page} / {pages} 页 · 共 {count:,} 条')
        latest = self._detail_records[0] if self._detail_records else None
        if latest:
            name = latest['name'] or latest['group_id']
            short_name = name if len(name) <= 28 else name[:28] + '…'
            ambiguous = sum(row['fetched_at'] == latest['fetched_at'] for row in self._detail_records) > 1
            latest_text = ('同秒多条，人数待确认' if ambiguous
                           else _count_text(latest['member_count'], latest['change']))
            self.detail_summary.setText(f'{short_name} · 最新 {latest_text}')
            self.detail_summary.setToolTip(escape(name))
            self.setWindowTitle(self._title + ' · ' + short_name)
        else:
            self.detail_summary.setText('该群在所选时间内没有记录')
            self.detail_summary.setToolTip('')
            self.setWindowTitle(self._title)
        self.table.setColumnHidden(2, not any(row['member_limit'] is not None for row in self._filtered))
        self.table.setColumnHidden(3, not any(row['entry_limit'] for row in self._filtered))
        self.table.setColumnHidden(4, len({row['name'] for row in self._filtered}) < 2)
        start = (self._page - 1) * self.PAGE_SIZE
        rows = self._filtered[start:start + self.PAGE_SIZE]
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, field in enumerate(self._FIELDS):
                value = row.get(field)
                if field == 'member_count':
                    text = _count_text(value, row.get('change'))
                else:
                    text = '-' if value is None or value == '' else str(value)
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, id(row))
                item.setToolTip(escape(text))
                if column in (1, 2):
                    item.setTextAlignment(Qt.AlignCenter)
                if field == 'member_count':
                    self._color_change(item, row.get('change'))
                self.table.setItem(index, column, item)
            if id(row) == selected_id:
                self.table.setCurrentCell(index, 0)
        self.table.verticalScrollBar().setValue(scroll)

    @staticmethod
    def _short_text(value, limit=120):
        text = ' '.join(str(value or '').split())
        return text if len(text) <= limit else text[:limit - 1] + '…'

    def _set_preview_avatar(self, data):
        self.preview_avatar.clear()
        self.preview_avatar.setText('无头像')
        if not isinstance(data, (bytes, bytearray)) or not data:
            return
        try:
            raster = image_raster(bytes(data), side=64)
            image = qimage_from_raster(raster)
            pixmap = QPixmap.fromImage(image)
            if pixmap.isNull():
                return
            self.preview_avatar.setText('')
            self.preview_avatar.setPixmap(pixmap.scaled(
                self.preview_avatar.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except Exception:
            self.preview_avatar.clear()
            self.preview_avatar.setText('无头像')

    def _update_preview(self):
        group_id = self.group_box.currentData() or ''
        self.preview_card.setVisible(bool(group_id))
        if not group_id:
            return
        record = self._detail_records[0] if self._detail_records else {}
        if group_id in self._preview_cache:
            preview = self._preview_cache[group_id]
        else:
            try:
                preview = history.load_group_preview(self._platform, self._owner_id, group_id)
            except Exception:
                preview = None
            self._preview_cache[group_id] = preview
        preview = preview if isinstance(preview, dict) else {}

        name = str(preview.get('name') or record.get('name') or group_id)
        self.preview_title.setText(name)
        self.preview_title.setToolTip(escape(name))
        first_line = f'群ID：{group_id}'
        group_no = str(preview.get('group_no') or '')
        if group_no and group_no != group_id:
            first_line += f'    群号：{group_no}'
        lines = [first_line]

        count = record.get('member_count')
        if count is None:
            count = preview.get('member_count')
        limit = record.get('member_limit')
        if limit is None:
            limit = preview.get('member_limit')
        entry = record.get('entry_limit') or preview.get('entry_limit') or ''
        info = [f"人数：{_count_text(count, record.get('change'))}"]
        if limit is not None:
            info.append(f'人数上限：{limit}')
        if entry:
            info.append(f'进群条件：{self._short_text(entry, 48)}')
        lines.append('    '.join(info))

        extra = []
        if preview.get('owner_uid'):
            extra.append(f"群主UID：{self._short_text(preview['owner_uid'], 60)}")
        if preview.get('tags'):
            extra.append(f"标签：{self._short_text(preview['tags'], 80)}")
        if extra:
            lines.append('    '.join(extra))
        notice = str(preview.get('notice') or '')
        if notice:
            lines.append(f'公告/简介：{self._short_text(notice, 140)}')
        self.preview_meta.setText('\n'.join(lines))
        self.preview_meta.setToolTip(escape(notice) if notice else '')
        self._set_preview_avatar(preview.get('avatar_bytes'))

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange)
                and getattr(self, '_ui_ready', False)):
            self._render_overview()
            self._render()

    def showEvent(self, event):
        super().showEvent(event)
        if self._positioned:
            return
        self._positioned = True
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(min(self.width(), available.width() - 32), min(self.height(), available.height() - 32))
            parent = self.parentWidget()
            center = parent.window().frameGeometry().center() if parent is not None else available.center()
            frame = self.frameGeometry()
            frame.moveCenter(center)
            frame.moveLeft(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)))
            frame.moveTop(max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))
            self.move(frame.topLeft())

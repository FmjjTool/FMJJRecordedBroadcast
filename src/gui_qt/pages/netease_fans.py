# -*- coding: utf-8 -*-
"""乐迷团统计页：采集工具 → 第 5 个页签。

输入网易云歌手 ID 或主页链接，读取乐迷团公开统计与今日听歌人数并保存快照
（统一导出目录 账号追踪/网易云乐迷团/<歌手名>_<歌手ID>/）。
页面只调用 L3 用例，不直接访问平台或存储；定时快照统一在「任务」页设置，
本页不内嵌定时配置。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from gui_qt import table_columns, table_sort, theme
from gui_qt.common import run_bg
from gui_qt.pages.base import BasePage
from toolbox import netease_fans_service as service

_COLUMNS = ["歌手", "乐迷团", "今日听歌", "今日笔记", "成员数", "活跃成员", "本周新增", "抓取时间"]
_PAGE_SIZE = 200
_DELTA_ROLE = int(Qt.UserRole) + 121
_METRICS = (
    ("played_song_uv", "今日听歌人数"),
    ("total_members", "乐迷团成员"),
    ("fans_note_uv", "今日发布笔记"),
    ("active_members", "活跃成员"),
    ("new_members_week", "本周新增"),
    ("fetched_at", "抓取时间"),
)


def _fmt_count(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "-"


class NeteaseFansPage(BasePage):
    """网易云乐迷团统计：抓取、保存与查看本地快照。"""

    def __init__(self, app):
        super().__init__(app)
        self._snapshots: list[dict] = []
        self._fetching = False
        self._refreshing = False
        self._pending_refresh: str | None = None
        self._current_artist = ""
        self._current_snapshot: dict | None = None
        self._page = 1

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._build_source_card())
        layout.addWidget(self._build_summary_card())
        layout.addWidget(self._build_table_card(), 1)

    # ---------- 构建 ----------

    @staticmethod
    def _caption(text: str) -> QLabel:
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setProperty("role", "caption")
        return label

    @staticmethod
    def _card() -> QFrame:
        card = QFrame()
        card.setProperty("variant", "card")
        return card

    def _build_source_card(self) -> QFrame:
        card = self._card()
        column = QVBoxLayout(card)
        column.setContentsMargins(12, 12, 12, 12)
        column.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.input = QLineEdit()
        self.input.setClearButtonEnabled(True)
        self.input.setPlaceholderText("歌手 ID、歌手名或主页链接，默认封茗囧菌")
        self.input.setText(service.DEFAULT_ARTIST)
        self.input.returnPressed.connect(self._fetch)
        row.addWidget(self.input, 1)
        open_btn = QPushButton("打开目录")
        open_btn.setToolTip("打开统一导出目录下的网易云乐迷团快照文件夹")
        open_btn.clicked.connect(self._open_dir)
        row.addWidget(open_btn)
        self.fetch_btn = QPushButton("抓取统计")
        self.fetch_btn.setProperty("variant", "primary")
        self.fetch_btn.clicked.connect(self._fetch)
        row.addWidget(self.fetch_btn)
        column.addLayout(row)
        column.addWidget(self._caption(
            "输入网易云歌手 ID、歌手名或歌手主页链接（默认填入封茗囧菌），读取乐迷团公开成员统计与今日听歌、"
            "今日发布笔记人数，并保存本地快照。今日两项为每日 0 点重置的计数器，"
            "未登录网易云时可能为 0。定时快照请在「任务」页设置。"))
        return card

    def _build_summary_card(self) -> QFrame:
        card = self._card()
        column = QVBoxLayout(card)
        column.setContentsMargins(12, 12, 12, 12)
        column.setSpacing(8)
        self.title_lbl = QLabel("尚未选择快照")
        self.title_lbl.setTextFormat(Qt.PlainText)
        column.addWidget(self.title_lbl)
        self.meta_lbl = self._caption("")
        column.addWidget(self.meta_lbl)
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        self._values: dict[str, QLabel] = {}
        for index, (key, label_text) in enumerate(_METRICS):
            row = index // 2
            column_index = (index % 2) * 2
            label = self._caption(label_text + "：")
            value = QLabel("-")
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(label, row, column_index)
            grid.addWidget(value, row, column_index + 1)
            self._values[key] = value
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        column.addLayout(grid)
        self.login_warn = self._caption("")
        self.login_warn.hide()
        column.addWidget(self.login_warn)
        return card

    def _build_table_card(self) -> QFrame:
        card = self._card()
        column = QVBoxLayout(card)
        column.setContentsMargins(12, 12, 12, 12)
        column.setSpacing(8)
        head = QHBoxLayout()
        self.count_lbl = self._caption("本地历史 0 条")
        self.count_lbl.setToolTip("读取最近 1000 条有效快照；更早记录可通过「打开目录」查看")
        head.addWidget(self.count_lbl)
        head.addStretch(1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(lambda: self.refresh_snapshots())
        head.addWidget(self.refresh_btn)
        column.addLayout(head)
        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setMinimumHeight(160)
        table_columns.configure_table_columns(
            self.table, stretch=(0, 1), minimums={i: 64 for i in range(2, 8)},
            auto_fit=True, allow_horizontal_scroll=False)
        self._sorter = table_sort.install_callback(
            self.table, self._on_sort, skip_columns=(), tri_state=True)
        self.table.itemSelectionChanged.connect(self._on_selection)
        column.addWidget(self.table)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addStretch(1)
        self.first_btn = QPushButton("首页")
        self.prev_btn = QPushButton("上一页")
        self.page_lbl = self._caption("第 1 / 1 页 · 共 0 条")
        self.next_btn = QPushButton("下一页")
        self.last_btn = QPushButton("末页")
        self.first_btn.clicked.connect(lambda: self._change_page(1))
        self.prev_btn.clicked.connect(lambda: self._change_page(self._page - 1))
        self.next_btn.clicked.connect(lambda: self._change_page(self._page + 1))
        self.last_btn.clicked.connect(lambda: self._change_page(self._page_count()))
        for widget in (self.first_btn, self.prev_btn, self.page_lbl,
                       self.next_btn, self.last_btn):
            footer.addWidget(widget)
        column.addLayout(footer)
        self._update_pager()
        return card

    # ---------- 生命周期 ----------

    def on_show(self):
        self.refresh_snapshots()

    def on_theme_changed(self):
        for row in range(self.table.rowCount()):
            for column in range(2, 7):
                item = self.table.item(row, column)
                if item is not None:
                    self._apply_delta_color(item)

    @staticmethod
    def _apply_delta_color(item):
        delta = item.data(_DELTA_ROLE)
        if delta:
            item.setForeground(QColor(theme.color("success" if delta > 0 else "danger")))

    # ---------- 快照列表 ----------

    def refresh_snapshots(self, select_artist: str = ""):
        if self._refreshing:
            if select_artist or self._pending_refresh is None:
                self._pending_refresh = select_artist
            return
        self._refreshing = True
        self.refresh_btn.setEnabled(False)

        def work():
            return service.list_snapshots()

        def done(rows, err):
            self._refreshing = False
            pending = self._pending_refresh
            self._pending_refresh = None
            if pending is not None:
                self.refresh_snapshots(pending)
                return
            self.refresh_btn.setEnabled(True)
            if err:
                self.app.toast("读取本地乐迷团快照失败，请重试", "error")
                return
            self._snapshots = rows or []
            self._render_table(select_artist)

        try:
            run_bg(work, done)
        except Exception:  # noqa: BLE001 - 线程启动失败也恢复刷新入口
            done(None, True)

    @staticmethod
    def _column_value(snapshot, column):
        artist, group, stats = snapshot["artist"], snapshot["group"], snapshot["stats"]
        return (artist["name"], group["name"], stats["played_song_uv"],
                stats["fans_note_uv"], stats["total_members"],
                stats["active_members"], stats["new_members_week"],
                snapshot["meta"]["fetched_at"])[column]

    def _page_count(self):
        return max(1, (len(self._snapshots) + _PAGE_SIZE - 1) // _PAGE_SIZE)

    def _update_pager(self):
        pages = self._page_count()
        self.page_lbl.setText(f"第 {self._page} / {pages} 页 · 共 {len(self._snapshots):,} 条")
        self.first_btn.setEnabled(self._page > 1)
        self.prev_btn.setEnabled(self._page > 1)
        self.next_btn.setEnabled(self._page < pages)
        self.last_btn.setEnabled(self._page < pages)

    def _change_page(self, page):
        self._page = max(1, min(page, self._page_count()))
        self._render_table(locate_selection=False)

    def _on_sort(self, _column, _ascending):
        self._page = 1
        self._render_table(locate_selection=False)

    def _render_table(self, select_artist: str = "", *, locate_selection=True):
        rows = self._snapshots
        changes = {id(snapshot): change for snapshot, change in
                   zip(rows, service.snapshot_deltas(rows))}
        if self._sorter.col >= 0:
            rows = table_sort.sort_records(
                rows, lambda data: table_sort.sort_key(
                    self._column_value(data, self._sorter.col)), self._sorter.ascending)
        current = self._current_snapshot
        if select_artist and (current is None or current["meta"]["artist_id"] != select_artist):
            current = next((data for data in self._snapshots
                            if data["meta"]["artist_id"] == select_artist), None)
        if locate_selection and current in rows:
            self._page = rows.index(current) // _PAGE_SIZE + 1
        self._page = max(1, min(self._page, self._page_count()))
        start = (self._page - 1) * _PAGE_SIZE
        page_rows = rows[start:start + _PAGE_SIZE]
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(page_rows))
        target_row = -1
        for index, snapshot in enumerate(page_rows):
            meta = snapshot["meta"]
            artist = snapshot["artist"]
            group = snapshot["group"]
            stats = snapshot["stats"]
            change = changes[id(snapshot)]
            name_item = QTableWidgetItem(artist["name"])
            name_item.setData(Qt.UserRole, snapshot)
            self.table.setItem(index, 0, name_item)
            self.table.setItem(index, 1, QTableWidgetItem(group["name"]))
            for column, key in ((2, "played_song_uv"), (3, "fans_note_uv"),
                                (4, "total_members"), (5, "active_members"),
                                (6, "new_members_week")):
                delta = change["deltas"].get(key, 0)
                text = _fmt_count(stats[key])
                if delta:
                    text += f" {'↑' if delta > 0 else '↓'}{abs(delta):,}"
                item = QTableWidgetItem(text)
                item.setData(table_sort.SORT_KEY_ROLE, stats[key])
                item.setData(_DELTA_ROLE, delta)
                if delta:
                    item.setToolTip(f"与前次抓取 {change['previous_at']} 比较")
                    self._apply_delta_color(item)
                self.table.setItem(index, column, item)
            self.table.setItem(index, 7, QTableWidgetItem(meta["fetched_at"]))
            if target_row < 0 and snapshot == current:
                target_row = index
        if target_row < 0 and page_rows:
            target_row = 0
        if target_row >= 0:
            self.table.selectRow(target_row)
        self.table.blockSignals(False)
        self.count_lbl.setText(f"本地历史 {len(self._snapshots)} 条")
        self._update_pager()
        if target_row >= 0:
            self._current_snapshot = page_rows[target_row]
            self._show_data(self._current_snapshot)
            self._current_artist = self._current_snapshot["meta"]["artist_id"]
        else:
            self._current_artist = ""
            self._current_snapshot = None
            self._show_data(None)

    def _on_selection(self):
        row = self.table.currentRow()
        if not 0 <= row < self.table.rowCount():
            return
        item = self.table.item(row, 0)
        if item is None:
            return
        snapshot = item.data(Qt.UserRole)
        if isinstance(snapshot, dict):
            self._current_snapshot = snapshot
            self._current_artist = snapshot["meta"]["artist_id"]
            self._show_data(snapshot)

    def _show_data(self, snapshot):
        if snapshot is None:
            self.title_lbl.setText("尚未选择快照")
            self.meta_lbl.setText("")
            for label in self._values.values():
                label.setText("-")
            self.login_warn.hide()
            return
        meta, artist, group, stats = (snapshot["meta"], snapshot["artist"],
                                      snapshot["group"], snapshot["stats"])
        self.title_lbl.setText(f"{artist['name']} · {group['name']}")
        self.meta_lbl.setText(
            f"歌手 ID {meta['artist_id']} · 乐迷团 ID {meta['group_id']} · "
            f"统计日期 {meta['date']}")
        for key, _label in _METRICS:
            value = meta["fetched_at"] if key == "fetched_at" else stats[key]
            self._values[key].setText(value if key == "fetched_at" else _fmt_count(value))
        if meta["logged_in"]:
            self.login_warn.hide()
        else:
            self.login_warn.setText(service.LOGIN_EXPIRED_WARNING)
            self.login_warn.show()

    # ---------- 操作 ----------

    def _fetch(self):
        if self._fetching:
            return
        text = self.input.text().strip()
        if not text:
            self.app.toast("请输入网易云歌手 ID 或主页链接", "warning")
            return
        self._fetching = True
        self.fetch_btn.setEnabled(False)
        self.fetch_btn.setText("抓取中…")

        def work():
            return service.fetch_and_save(text)

        def done(result, err):
            self._fetching = False
            self.fetch_btn.setEnabled(True)
            self.fetch_btn.setText("抓取统计")
            if err:
                self.app.toast(f"抓取失败：{err}", "error")
                return
            data = result["data"]
            self._current_artist = data["meta"]["artist_id"]
            self._current_snapshot = data
            self._show_data(data)
            self.app.toast(f"已保存：{data['artist']['name']} 乐迷团统计", "success")
            self.refresh_snapshots(self._current_artist)

        run_bg(work, done)

    def _open_dir(self):
        try:
            from toolbox.config_manager import get_export_subdir
            path = get_export_subdir("netease_fans")
        except Exception:  # noqa: BLE001
            self.app.toast("导出目录不可用，请检查全局设置中的路径与权限", "error")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

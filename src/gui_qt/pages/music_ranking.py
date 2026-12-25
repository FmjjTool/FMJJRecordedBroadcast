"""歌曲榜单独立页面；只负责输入、任务状态与榜单 DTO 展示。"""
from __future__ import annotations

import threading
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from gui_qt.common import run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.toolbox_common import ToolSectionCard
from toolbox.music_ranking import (
    MusicRankingError, default_search_keyword, query_rankings, search_songs,
)


def _label(text: str, *, role: str = "") -> QLabel:
    label = QLabel(str(text))
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    if role:
        label.setProperty("role", role)
    return label


class MusicRankingPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._busy = False
        self._cancel = threading.Event()
        self._keyword = ""
        self._page = 1
        self._has_more = False
        self._retry = None
        self._icons = []
        self._platform_cards = []
        self._expanded = None
        self._default_keyword = default_search_keyword()
        self._keyword_edited = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        toolbar = QFrame()
        toolbar.setProperty("variant", "toolbar")
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(12, 12, 12, 12)
        toolbar_layout.setSpacing(8)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(_label("歌曲 *"))
        self.input_edit = QLineEdit()
        self.input_edit.setMaxLength(120)
        self.input_edit.setPlaceholderText(self._default_keyword)
        self.input_edit.setText(self._default_keyword)
        self.input_edit.textEdited.connect(self._on_keyword_edited)
        self.input_edit.returnPressed.connect(self._search)
        row.addWidget(self.input_edit, 1)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.clicked.connect(self._stop)
        self.stop_btn.setEnabled(False)
        self.search_btn = QPushButton("搜索歌曲")
        self.search_btn.setProperty("variant", "primary")
        self.search_btn.clicked.connect(self._search)
        row.addWidget(self.stop_btn)
        row.addWidget(self.search_btn)
        toolbar_layout.addLayout(row)
        self.input_error = _label("* 为必填", role="caption")
        toolbar_layout.addWidget(self.input_error)
        layout.addWidget(toolbar)
        self._icons.extend([(self.search_btn, "search", QPalette.HighlightedText),
                            (self.stop_btn, "stop", QPalette.ButtonText)])

        status_row = QHBoxLayout()
        self.status_label = _label("输入歌名或歌手，搜索后选择要查看的歌曲版本。", role="muted")
        self.retry_btn = QPushButton("重试")
        self.retry_btn.clicked.connect(self._retry_last)
        self.retry_btn.hide()
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.retry_btn)
        layout.addLayout(status_row)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)

        self.results_card = ToolSectionCard("搜索结果", icon="music")
        self.results_card.layout().setContentsMargins(12, 12, 12, 12)
        self.results_card.content_layout.setSpacing(8)
        self.results_list = QListWidget()
        self.results_list.setMinimumHeight(112)
        self.results_list.setMaximumHeight(192)
        self.results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results_list.setTextElideMode(Qt.ElideRight)
        self.results_list.itemSelectionChanged.connect(self._sync_buttons)
        self.results_list.itemDoubleClicked.connect(lambda _item: self._query_selected())
        self.results_card.content_layout.addWidget(self.results_list)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.page_label = _label("", role="caption")
        self.prev_btn = QPushButton("上一页")
        self.next_btn = QPushButton("下一页")
        self.query_btn = QPushButton("查看榜单")
        self.query_btn.setProperty("variant", "primary")
        self.prev_btn.clicked.connect(lambda: self._search_page(self._page - 1))
        self.next_btn.clicked.connect(lambda: self._search_page(self._page + 1))
        self.query_btn.clicked.connect(self._query_selected)
        footer.addWidget(self.page_label, 1)
        footer.addWidget(self.prev_btn)
        footer.addWidget(self.next_btn)
        footer.addWidget(self.query_btn)
        self.results_card.content_layout.addLayout(footer)
        layout.addWidget(self.results_card)
        self.results_card.hide()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.details_widget = QWidget()
        self.details_layout = QVBoxLayout(self.details_widget)
        self.details_layout.setContentsMargins(0, 0, 0, 0)
        self.details_layout.setSpacing(12)
        scroll.setWidget(self.details_widget)
        self.details_scroll = scroll
        layout.addWidget(scroll, 1)
        self._show_detail_message("选择歌曲后，这里显示各平台的榜单成就。")
        self._sync_buttons()
        self.on_theme_changed()

    def has_active_tasks(self):
        return self._busy

    def shutdown(self):
        self._cancel.set()
        super().shutdown()

    def _sync_buttons(self):
        self.input_edit.setEnabled(not self._busy)
        self.search_btn.setEnabled(not self._busy)
        self.stop_btn.setEnabled(self._busy and not self._cancel.is_set())
        self.results_list.setEnabled(not self._busy)
        self.prev_btn.setEnabled(not self._busy and self._page > 1)
        self.next_btn.setEnabled(not self._busy and self._has_more)
        self.query_btn.setEnabled(not self._busy and self.results_list.currentItem() is not None)
        self.retry_btn.setEnabled(not self._busy)

    def _start(self, work, complete, retry, message):
        if self._busy:
            return
        self._busy = True
        self._cancel = threading.Event()
        cancel = self._cancel
        self._retry = retry
        self.retry_btn.hide()
        self.status_label.setText(message)
        self.progress.show()
        self._sync_buttons()

        def execute():
            try:
                return {"value": work(cancel), "error": None}
            except MusicRankingError as exc:
                return {"value": None, "error": (exc.code, str(exc))}

        def done(result, err):
            self._busy = False
            self.progress.hide()
            self._sync_buttons()
            if cancel.is_set():
                self.status_label.setText("已取消，已显示的结果保留。")
                self.retry_btn.show()
            elif err or not isinstance(result, dict):
                self.status_label.setText("查询失败：查询服务暂时不可用，请重试。")
                self.retry_btn.show()
            elif result["error"]:
                self.status_label.setText(result["error"][1])
                self.retry_btn.show()
            else:
                complete(result["value"])

        try:
            run_bg(execute, done, owner=self)
        except Exception:
            self._busy = False
            self.progress.hide()
            self.status_label.setText("查询失败：无法开始查询，请重试。")
            self.retry_btn.show()
            self._sync_buttons()

    def _stop(self):
        self._cancel.set()
        self.status_label.setText("正在停止查询，已显示的结果保留。")
        self._sync_buttons()

    def _retry_last(self):
        if not self._busy and self._retry:
            self._retry()

    def on_show(self):
        self._refresh_default_keyword()

    def _on_keyword_edited(self, _text):
        self._keyword_edited = True

    def _refresh_default_keyword(self):
        keyword = default_search_keyword()
        previous = self._default_keyword
        self._default_keyword = keyword
        self.input_edit.setPlaceholderText(keyword)
        if not self._keyword_edited and self.input_edit.text() in ("", previous):
            self.input_edit.setText(keyword)

    def _search(self):
        if self._busy:
            return
        keyword = self.input_edit.text().strip() or self._default_keyword
        if keyword:
            self.input_edit.setText(keyword)
        if not keyword:
            self.input_error.setText("请填写歌曲名称或歌手。")
            self.input_edit.setFocus()
            return
        self.input_error.setText("* 为必填")
        self._search_page(1, keyword)

    def _search_page(self, page, keyword=None):
        if self._busy:
            return
        query = self._keyword if keyword is None else keyword
        if not query or page < 1:
            return
        self._start(lambda cancel: search_songs(query, page, cancel=cancel),
                    lambda data: self._render_search(data, query),
                    lambda: self._search_page(page, query), "抓取中：搜索歌曲版本。")

    def _render_search(self, data, keyword):
        self._keyword = keyword
        self._page = data["page"]
        self._has_more = data["has_more"]
        self._show_detail_message("选择歌曲后，这里显示各平台的榜单成就。")
        self.results_list.clear()
        for song in data["songs"]:
            main = f"{song['name']} · {song['artist'] or '未提供歌手'}"
            album = song["album"] or "未提供专辑"
            duration = song.get("duration", 0)
            try:
                seconds = int(duration or 0)
            except (TypeError, ValueError):
                seconds = 0
            length = f" · {seconds // 60:02d}:{seconds % 60:02d}" if seconds > 0 else ""
            item = QListWidgetItem(f"{main}\n{album}{length}")
            item.setToolTip(f"<qt>{escape(main)}<br>{escape(album + length)}</qt>")
            item.setData(Qt.UserRole, dict(song))
            self.results_list.addItem(item)
        self.results_card.setVisible(bool(data["songs"]) or self._page > 1)
        self.page_label.setText(f"第 {self._page} 页 · 共 {data['total']} 首")
        self.status_label.setText(
            "已完成，选择对应版本后点击「查看榜单」。" if data["songs"]
            else "没有找到可查询的歌曲版本，请调整歌名或歌手后重试。")
        if self.results_list.count():
            self.results_list.setCurrentRow(0)
        self._sync_buttons()

    def _query_selected(self):
        item = self.results_list.currentItem()
        if item is None or self._busy:
            return
        self._query_song(dict(item.data(Qt.UserRole)))

    def _query_song(self, song):
        self._start(lambda cancel: query_rankings(song["album_audio_id"], cancel=cancel),
                    lambda data: self._render_rankings(data, song),
                    lambda: self._query_song(song), "抓取中：查询榜单成就。")

    def _clear_details(self):
        self._platform_cards.clear()
        self._expanded = None
        while self.details_layout.count():
            item = self.details_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _show_detail_message(self, message):
        self._clear_details()
        self.details_layout.addWidget(_label(message, role="muted"))
        self.details_layout.addStretch(1)
        self.details_scroll.verticalScrollBar().setValue(0)

    def _render_rankings(self, data, song):
        self._clear_details()
        self.details_layout.addWidget(_label(
            f"{song['name']} · {song['artist'] or '未提供歌手'}", role="sectionTitle"))
        if data.get("summary"):
            self.details_layout.addWidget(_label(data["summary"], role="muted"))
        details_status = data.get("details_status", "complete")
        details_error = data.get("details_error")
        if details_error:
            self.details_layout.addWidget(_label(
                "榜单明细未完整读取，已保留上榜概览和已读记录。" if details_status == "partial"
                else "上榜概览已获取，榜单明细暂不可用。", role="muted"))
            self.details_layout.addWidget(_label(details_error["message"], role="muted"))
            self.retry_btn.show()
        if not data["platforms"] and details_status == "complete":
            self.details_layout.addWidget(_label("该歌曲暂无榜单成就记录，可以选择其他版本查看。", role="muted"))
        for platform in data["platforms"]:
            self._add_platform(platform, details_status=details_status,
                               details_error=details_error)
        if data.get("truncated") and not details_error:
            self.details_layout.addWidget(_label("榜单记录较多，本次仅显示已返回的部分记录。", role="muted"))
        self.details_layout.addStretch(1)
        if data["platforms"]:
            self.results_card.hide()
        self.details_scroll.verticalScrollBar().setValue(0)
        if details_error:
            count = data.get("detail_count", 0)
            retained = f"上榜概览和 {count} 条明细" if count else "上榜概览"
            status = f"{details_error['message']}。已保留{retained}。"
        else:
            status = f"已完成，当前歌曲的 {len(data['platforms'])} 个平台成就显示在下方。"
            if data.get("used_standard_fallback"):
                status = "酷狗概念版登录已失效，已改用酷狗主版查询。" + status
        self.status_label.setText(status)
        self.on_theme_changed()

    def _add_platform(self, platform, *, details_status="complete", details_error=None):
        card = ToolSectionCard("平台榜单", icon="chart")
        card.title_label.setTextFormat(Qt.PlainText)
        card.title_label.setText(platform["name"])
        card.layout().setContentsMargins(12, 12, 12, 12)
        card.content_layout.setSpacing(8)
        toggle = QPushButton("展开")
        toggle.setCheckable(True)
        card.heading_layout.addWidget(toggle)
        stats = []
        if platform.get("times") is not None:
            stats.append(f"累计上榜 {platform['times']} 次")
        if platform.get("last_date"):
            stats.append(f"最近上榜 {platform['last_date']}")
        if stats:
            card.content_layout.addWidget(_label(" · ".join(stats), role="muted"))
        body = QWidget()
        rows = QVBoxLayout(body)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(8)
        for chart in platform["charts"]:
            block = QFrame()
            block.setProperty("variant", "subtle")
            inner = QVBoxLayout(block)
            inner.setContentsMargins(12, 10, 12, 10)
            inner.setSpacing(4)
            title_row = QHBoxLayout()
            title_row.addWidget(_label(chart["name"], role="sectionTitle"), 1)
            if chart.get("best_rank"):
                title_row.addWidget(_label(f"最高第 {chart['best_rank']} 名"))
            inner.addLayout(title_row)
            meta = []
            if chart.get("count") is not None:
                meta.append(f"累计上榜 {chart['count']} 次")
            if chart.get("area"):
                meta.append(str(chart["area"]))
            if meta:
                inner.addWidget(_label(" · ".join(meta), role="muted"))
            rows.addWidget(block)
        if not platform["charts"]:
            message = "平台已记录上榜，暂未提供具体榜单明细。"
            if details_status != "complete":
                message = (f"{details_error['message']}。上榜概览已保留。" if details_error
                           else "明细读取失败，上榜概览已保留，可重新查询。")
            rows.addWidget(_label(message, role="muted"))
        body.hide()
        card.content_layout.addWidget(body)
        toggle.toggled.connect(lambda checked: self._toggle_platform(card, checked))
        self._platform_cards.append((card, toggle, body))
        self.details_layout.addWidget(card)

    def _toggle_platform(self, selected, checked):
        for card, toggle, body in self._platform_cards:
            expanded = card is selected and checked
            toggle.blockSignals(True)
            toggle.setChecked(expanded)
            toggle.setText("收起" if expanded else "展开")
            toggle.blockSignals(False)
            body.setVisible(expanded)
        self._expanded = selected if checked else None

    def on_theme_changed(self):
        palette = self.palette()
        for button, name, role in self._icons:
            button.setIcon(line_icon(name, palette.color(role).name(), 16))
        self.results_card.set_icon("music")
        for card, _toggle, _body in self._platform_cards:
            card.set_icon("chart")

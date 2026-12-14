"""直播总结历史与续聊的桌面表现层；业务访问统一交给 L3。"""
from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from datetime import datetime

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QTabWidget,
    QVBoxLayout, QWidget,
)

from gui_qt import theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from toolbox.livestream_summary import conversations
from toolbox.livestream_summary.client import CancelledError

log = logging.getLogger(__name__)


class SummaryConversationPanel(QWidget):
    busyChanged = Signal(bool)
    transferRequested = Signal(str, str)   # 已保存的初次总结正文、来源名
    PAGE_SIZE = 200

    def __init__(self, owner, settings_provider: Callable, *, ready_provider: Callable):
        super().__init__(owner)
        self.owner = owner
        self._settings_provider = settings_provider
        self._ready_provider = ready_provider
        self._page = 1
        self._pages = 1
        self._query = ""
        self._selected_id = ""
        self._conversation = None
        self._drafts: dict[str, str] = {}
        self._listing = False
        self._reading = False
        self._sending = False
        self._external_busy = False
        self._list_serial = 0
        self._detail_serial = 0
        self._cancel: threading.Event | None = None
        self._icons = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 12, 0, 0)
        root.setSpacing(12)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        browser = QWidget()
        browser.setMinimumWidth(260)
        left = QVBoxLayout(browser)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(8)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("检索会话"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("日期、文件名或对话内容")
        self.search_edit.returnPressed.connect(self._search)
        search_row.addWidget(self.search_edit, 1)
        self.search_btn = self._button("检索", "search", self._search)
        search_row.addWidget(self.search_btn)
        self.refresh_btn = self._button("刷新", "refresh", self.refresh)
        search_row.addWidget(self.refresh_btn)
        left.addLayout(search_row)
        self.session_list = QListWidget()
        self.session_list.setWordWrap(False)
        self.session_list.setTextElideMode(Qt.ElideRight)
        self.session_list.currentItemChanged.connect(self._selection_changed)
        left.addWidget(self.session_list, 1)
        self.list_status = QLabel("还没有保存的会话，完成一次总结后可在这里查看并续聊。")
        self.list_status.setWordWrap(True)
        self.list_status.setProperty("role", "caption")
        left.addWidget(self.list_status)
        pager = QHBoxLayout()
        pager.addStretch(1)
        self.first_btn = self._button("首页", None, lambda: self._go_page(1))
        self.prev_btn = self._button("上一页", None, lambda: self._go_page(self._page - 1))
        self.page_label = QLabel("第 1 / 1 页 · 共 0 条")
        self.next_btn = self._button("下一页", None, lambda: self._go_page(self._page + 1))
        self.last_btn = self._button("末页", None, lambda: self._go_page(self._pages))
        for widget in (self.first_btn, self.prev_btn, self.page_label, self.next_btn, self.last_btn):
            pager.addWidget(widget)
        left.addLayout(pager)
        splitter.addWidget(browser)

        detail = QWidget()
        right = QVBoxLayout(detail)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(8)
        self.selection_label = QLabel("未选择会话")
        self.selection_label.setWordWrap(True)
        self.selection_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        right.addWidget(self.selection_label)
        self.content_tabs = QTabWidget()
        self.content_tabs.setObjectName("summaryConversationContent")
        self.content_tabs.setStyleSheet(
            "QTabWidget#summaryConversationContent::pane { border: 0; }"
            "QTabWidget#summaryConversationContent > QTabBar::tab {"
            "background: transparent; border: 0; border-bottom: 2px solid transparent; padding: 6px 12px; }"
            "QTabWidget#summaryConversationContent > QTabBar::tab:selected {"
            "color: palette(link); border-bottom-color: palette(highlight); }")
        self.chat_view = QPlainTextEdit()
        self.chat_view.setReadOnly(True)
        self.chat_view.setPlaceholderText("选择左侧会话，查看初次总结和后续问答。")
        self.source_view = QPlainTextEdit()
        self.source_view.setReadOnly(True)
        self.source_view.setPlaceholderText("会话保存的完整转录原文。")
        self.content_tabs.addTab(self.chat_view, "总结与问答")
        self.content_tabs.addTab(self.source_view, "完整原文")
        right.addWidget(self.content_tabs, 1)
        right.addWidget(QLabel("追问内容"))
        self.question_edit = QPlainTextEdit()
        self.question_edit.setPlaceholderText("例如：这场直播提到的新歌计划有哪些？")
        self.question_edit.setMinimumHeight(72)
        self.question_edit.setMaximumHeight(120)
        self.question_edit.textChanged.connect(self._update_controls)
        right.addWidget(self.question_edit)
        actions = QHBoxLayout()
        self.status_label = QLabel("选择会话后，可使用“生成总结”页中的模型设置继续提问。")
        self.status_label.setWordWrap(True)
        self.status_label.setProperty("role", "caption")
        actions.addWidget(self.status_label, 1)
        self.transfer_btn = self._button("转发腾讯文档…", "upload", self._transfer)
        self.transfer_btn.setToolTip("把该场保存的初次总结写入所选直播记录的 AI 摘要")
        actions.addWidget(self.transfer_btn)
        self.stop_btn = self._button("停止", "stop", self.stop)
        actions.addWidget(self.stop_btn)
        self.send_btn = self._button("发送追问", "message", self._send, primary=True)
        actions.addWidget(self.send_btn)
        right.addLayout(actions)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(16)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        right.addWidget(self.progress)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        self._update_controls()

    def _button(self, text, icon, callback, *, primary=False):
        button = QPushButton(text)
        button.setProperty("variant", "primary" if primary else "secondary")
        button.clicked.connect(callback)
        if icon:
            self._icons.append((button, icon, primary))
            self._apply_icon(button, icon, primary)
        return button

    @staticmethod
    def _timestamp(value):
        text = str(value or "")
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone().strftime(
                "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return text.replace("T", " ")[:19]

    @staticmethod
    def _apply_icon(button, name, primary):
        role = QPalette.HighlightedText if primary else QPalette.ButtonText
        button.setIcon(line_icon(name, theme.current_palette().color(role).name(), 16))
        button.setIconSize(QSize(16, 16))

    def on_theme_changed(self):
        for button, name, primary in self._icons:
            self._apply_icon(button, name, primary)

    @property
    def sending(self):
        return self._sending

    def set_external_busy(self, busy):
        self._external_busy = bool(busy)
        self._update_controls()

    def _update_controls(self):
        browsing = not self._sending and not self._listing
        for widget in (self.search_edit, self.search_btn, self.refresh_btn, self.session_list):
            widget.setEnabled(browsing)
        self.first_btn.setEnabled(browsing and self._page > 1)
        self.prev_btn.setEnabled(browsing and self._page > 1)
        self.next_btn.setEnabled(browsing and self._page < self._pages)
        self.last_btn.setEnabled(browsing and self._page < self._pages)
        self.question_edit.setReadOnly(self._sending)
        ready = False
        if self._conversation and not self._sending and not self._external_busy:
            try:
                ready = bool(self._ready_provider())
            except Exception:
                ready = False
        self.send_btn.setEnabled(bool(
            ready and self.question_edit.toPlainText().strip()
            and not self._reading and not self._listing))
        self.stop_btn.setEnabled(self._sending and self._cancel is not None and not self._cancel.is_set())
        summary = str((self._conversation or {}).get("summary") or "").strip()
        self.transfer_btn.setEnabled(bool(
            summary and not self._sending and not self._reading
            and not self._listing and not self._external_busy))

    def _search(self):
        if self._sending or self._listing:
            return
        self._query = self.search_edit.text().strip()
        self._page = 1
        self.refresh()

    def _go_page(self, page):
        if self._sending or self._listing:
            return
        self._page = max(1, min(self._pages, page))
        self.refresh()

    def refresh(self, *_args, select_id=None):
        if self._sending or self._listing:
            return
        self._listing = True
        self._list_serial += 1
        serial, page, query = self._list_serial, self._page, self._query
        wanted = select_id or self._selected_id
        self.list_status.setText("读取会话列表…")
        self._update_controls()

        def work():
            return conversations.list_conversations(query=query, page=page, page_size=self.PAGE_SIZE)

        def done(result, error):
            if serial != self._list_serial:
                return
            self._listing = False
            if error:
                self.list_status.setText(f"读取历史会话失败：{error}。可点“刷新”重试。")
                self._update_controls()
                return
            self._page = int(result.get("page", page))
            total = int(result.get("total", 0))
            self._pages = max(1, math.ceil(total / self.PAGE_SIZE))
            self.page_label.setText(f"第 {self._page} / {self._pages} 页 · 共 {total:,} 条".replace(",", " "))
            self.session_list.blockSignals(True)
            self.session_list.clear()
            chosen = None
            for data in result.get("items", []):
                identifier = str(data["id"])
                updated = self._timestamp(data.get("updated_at") or data.get("created_at"))
                title = data.get("title") or data.get("source_name") or identifier
                item = QListWidgetItem(f"{updated}  {title}")
                item.setData(Qt.UserRole, identifier)
                item.setToolTip(f"最近更新：{updated}\n{title}")
                self.session_list.addItem(item)
                if identifier == wanted:
                    chosen = item
            if chosen is None and self.session_list.count():
                chosen = self.session_list.item(0)
            self.session_list.setCurrentItem(chosen)
            self.session_list.blockSignals(False)
            self.list_status.setText(
                "按最近更新时间从新到旧排列。" if total else
                "当前检索无结果，可清空关键词后检索。" if query else
                "还没有保存的会话，完成一次总结后可在这里查看并续聊。")
            if chosen:
                self._selection_changed(chosen, None)
            else:
                self._clear_selection()
            self._update_controls()

        run_bg(work, done, owner=self.owner)

    def _clear_selection(self):
        if self._selected_id:
            self._drafts[self._selected_id] = self.question_edit.toPlainText()
        self._detail_serial += 1
        self._reading = False
        self._selected_id = ""
        self._conversation = None
        self.selection_label.setText("未选择会话")
        self.chat_view.clear()
        self.source_view.clear()
        self.question_edit.clear()

    def _selection_changed(self, current, _previous):
        if self._sending:
            return
        if current is None:
            self._clear_selection()
            self._update_controls()
            return
        identifier = str(current.data(Qt.UserRole))
        if self._selected_id:
            self._drafts[self._selected_id] = self.question_edit.toPlainText()
        self._selected_id = identifier
        self._conversation = None
        self.question_edit.setPlainText(self._drafts.get(identifier, ""))
        self._detail_serial += 1
        serial = self._detail_serial
        self._reading = True
        self.selection_label.setText("读取会话详情…")
        self.chat_view.clear()
        self.source_view.clear()
        self._update_controls()

        def done(result, error):
            if serial != self._detail_serial or identifier != self._selected_id:
                return
            self._reading = False
            if error:
                self.selection_label.setText(f"读取会话失败：{error}。可点“刷新”重试。")
            else:
                self._show_conversation(result)
            self._update_controls()

        run_bg(lambda: conversations.get_conversation(identifier), done, owner=self.owner)

    def _show_conversation(self, data):
        self._conversation = data
        created = self._timestamp(data.get("created_at"))
        title = data.get("title") or data.get("source_name") or self._selected_id
        model = data.get("model") or ("本地规则" if data.get("mode") == "rule" else "")
        self.selection_label.setText(f"当前会话：{title} · 创建于 {created}" + (f" · {model}" if model else ""))
        self.source_view.setPlainText(data.get("transcript", ""))
        lines = ["初次总结", data.get("summary", "")]
        for message in data.get("messages", [])[2:]:
            label = "我的追问" if message.get("role") == "user" else "模型回复"
            lines.extend(["", label, message.get("content", "")])
        self.chat_view.setPlainText("\n".join(lines))
        self.status_label.setText("已载入此场直播的完整原文、初次总结和问答。")

    def _transfer(self):
        """转发该会话保存的初次总结；追问内容不参与写入。"""
        data = self._conversation or {}
        text = str(data.get("summary") or "")
        if (not text.strip() or self._sending or self._reading
                or self._listing or self._external_busy):
            log.info("历史会话转发：条件不满足，未发起（总结=%s 发送=%s 读取=%s 列表=%s 外部忙=%s）",
                     bool(text.strip()), self._sending, self._reading,
                     self._listing, self._external_busy)
            return
        log.info("历史会话转发：请求转发会话 %s", self._selected_id)
        self.transferRequested.emit(
            text, str(data.get("source_name") or data.get("title") or ""))

    def _send(self):
        if (self._sending or self._external_busy or self._reading
                or self._listing or not self._conversation):
            return
        question = self.question_edit.toPlainText().strip()
        if not question:
            self.question_edit.setFocus()
            return
        settings = self._settings_provider()
        if settings is None:
            return
        identifier = self._selected_id
        revision = self._conversation.get("revision")
        self._drafts[identifier] = self.question_edit.toPlainText()
        self._sending = True
        self._cancel = threading.Event()
        cancel = self._cancel
        self.busyChanged.emit(True)
        self.progress.setRange(0, 0)
        self.status_label.setText("正在读取完整会话并请求模型…")
        self._update_controls()

        def progress(*args):
            if args:
                post_to_main(self._on_progress, cancel, str(args[-1]))

        def work():
            return conversations.continue_conversation(
                identifier, question, settings, expected_revision=revision,
                progress=progress, cancel=cancel)

        def done(result, error):
            self._sending = False
            self._cancel = None
            self.progress.setRange(0, 100)
            self.progress.setValue(0 if error else 100)
            self.busyChanged.emit(False)
            if error:
                self.status_label.setText(
                    "已取消，追问内容已保留。" if cancel.is_set() or isinstance(error, CancelledError) else
                    f"追问失败：{error}。内容已保留，可重试。")
            else:
                self.question_edit.clear()
                self._drafts[identifier] = ""
                self._show_conversation(result)
                self.status_label.setText("回复已保存到当前会话，下次打开仍可继续。")
                self.chat_view.verticalScrollBar().setValue(self.chat_view.verticalScrollBar().maximum())
            self._update_controls()

        run_bg(work, done, owner=self.owner)

    def _on_progress(self, cancel, message):
        if self._sending and self._cancel is cancel and not cancel.is_set():
            self.status_label.setText(message)

    def stop(self):
        if self._cancel is not None:
            self._cancel.set()
            self.status_label.setText("正在停止，追问内容将保留。")
            self._update_controls()

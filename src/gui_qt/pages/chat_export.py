# -*- coding: utf-8 -*-
"""聊天记录导出页面：顶部页签切换微博 / B站 / 淘宝 / 抖音。

页面只做 L2 展示与交互：导出、本地查看与删除均调用
``toolbox.chat_export``；登录态统一由账号与登录管理，不在本页展示或管理账号。
"""

from __future__ import annotations

import threading
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, QUrl, QSize
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.theme import color as theme_color
from toolbox import chat_export
from toolbox.chat_export_common import ChatExportError, MAX_MESSAGES_PER_CONV


def _icon_color(variant: str) -> str:
    if variant == "primary":
        return theme_color("on_accent")
    if variant == "danger":
        return theme_color("danger")
    return theme_color("text")


def _fmt_time(ts, with_day: bool = False) -> str:
    try:
        value = int(ts or 0) / 1000
        if value <= 0:
            return ""
        moment = datetime.fromtimestamp(value)
    except (OSError, OverflowError, ValueError):
        return ""
    now = datetime.now()
    if with_day:
        if moment.date() == now.date():
            return moment.strftime("%m-%d %H:%M")
        return moment.strftime("%Y-%m-%d %H:%M" if moment.year != now.year else "%m-%d %H:%M")
    return moment.strftime("%H:%M")


def _fmt_day(ts) -> str:
    try:
        value = int(ts or 0) / 1000
        if value <= 0:
            return ""
        moment = datetime.fromtimestamp(value)
    except (OSError, OverflowError, ValueError):
        return ""
    today = datetime.now().date()
    if moment.date() == today:
        return "今天"
    if (today - moment.date()).days == 1:
        return "昨天"
    return moment.strftime("%Y年%m月%d日" if moment.year != today.year else "%m月%d日")


class ChatPlatformPanel(QWidget):
    MSG_PAGE_SIZE = 120
    MAX_SEARCH_RESULTS = 200

    def __init__(self, page: "ChatExportPage", meta: dict):
        super().__init__()
        self._page = page
        self.platform = meta["key"]
        self.platform_name = meta["name"]
        self._busy = False
        self._cancel_event: threading.Event | None = None
        self._loaded_once = False
        self._loading = False
        self._payload: dict = {}
        self._conversations: list[dict] = []
        self._selected_uid = ""
        self._render_limit = self.MSG_PAGE_SIZE
        self._icon_buttons: list[tuple[QPushButton, str, str]] = []
        self._filling_list = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._render_current_messages)
        self._build_ui()

    # ---------- UI ----------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(10)

        # Export options card
        export_card = QFrame()
        export_card.setProperty("variant", "card")
        export_layout = QVBoxLayout(export_card)
        export_layout.setContentsMargins(12, 10, 12, 10)
        export_layout.setSpacing(8)

        options_row = QHBoxLayout()
        options_row.setSpacing(8)
        mode_caption = QLabel("导出方式")
        mode_caption.setProperty("role", "muted")
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("增量更新（保留历史）", "incremental")
        self.mode_combo.addItem("全量重新抓取", "full")
        self.mode_combo.setMinimumWidth(170)
        options_row.addWidget(mode_caption)
        options_row.addWidget(self.mode_combo)
        self._config_controls: list[QWidget] = [self.mode_combo]

        self.only_uid_edit: QLineEdit | None = None
        self.max_dm_spin: QSpinBox | None = None
        self.max_group_spin: QSpinBox | None = None
        self.urls_edit: QLineEdit | None = None
        self.only_edit: QLineEdit | None = None
        self.max_messages_spin: QSpinBox | None = None

        if self.platform in ("weibo", "bilibili"):
            only_caption = QLabel("单会话 UID")
            only_caption.setProperty("role", "muted")
            self.only_uid_edit = QLineEdit()
            self.only_uid_edit.setPlaceholderText("留空导出全部")
            self.only_uid_edit.setFixedWidth(130)
            self.only_uid_edit.setMaxLength(32)
            options_row.addWidget(only_caption)
            options_row.addWidget(self.only_uid_edit)
            self._config_controls.append(self.only_uid_edit)

            dm_caption = QLabel("私信上限")
            dm_caption.setProperty("role", "muted")
            self.max_dm_spin = QSpinBox()
            self.max_dm_spin.setRange(1, MAX_MESSAGES_PER_CONV)
            self.max_dm_spin.setValue(100000 if self.platform == "weibo" else 50000)
            self.max_dm_spin.setFixedWidth(92)
            options_row.addWidget(dm_caption)
            options_row.addWidget(self.max_dm_spin)
            self._config_controls.append(self.max_dm_spin)

            group_caption = QLabel("群聊上限")
            group_caption.setProperty("role", "muted")
            self.max_group_spin = QSpinBox()
            self.max_group_spin.setRange(1, MAX_MESSAGES_PER_CONV)
            self.max_group_spin.setValue(3000)
            self.max_group_spin.setFixedWidth(92)
            options_row.addWidget(group_caption)
            options_row.addWidget(self.max_group_spin)
            self._config_controls.append(self.max_group_spin)
        elif self.platform == "taobao":
            url_caption = QLabel("聊天链接")
            url_caption.setProperty("role", "muted")
            self.urls_edit = QLineEdit()
            self.urls_edit.setPlaceholderText("粘贴聊天链接，多条用空格分隔；留空自动读取会话列表")
            self.urls_edit.setMaxLength(8000)
            options_row.addWidget(url_caption)
            options_row.addWidget(self.urls_edit, 1)
            self._config_controls.append(self.urls_edit)

            only_caption = QLabel("仅处理会话")
            only_caption.setProperty("role", "muted")
            self.only_edit = QLineEdit()
            self.only_edit.setPlaceholderText("留空全部")
            self.only_edit.setFixedWidth(120)
            options_row.addWidget(only_caption)
            options_row.addWidget(self.only_edit)
            self._config_controls.append(self.only_edit)
        else:
            only_caption = QLabel("仅处理会话")
            only_caption.setProperty("role", "muted")
            self.only_edit = QLineEdit()
            self.only_edit.setPlaceholderText("会话昵称，多个用逗号分隔；留空全部")
            self.only_edit.setMaxLength(300)
            options_row.addWidget(only_caption)
            options_row.addWidget(self.only_edit, 1)
            self._config_controls.append(self.only_edit)

            limit_caption = QLabel("消息上限")
            limit_caption.setProperty("role", "muted")
            self.max_messages_spin = QSpinBox()
            self.max_messages_spin.setRange(1, MAX_MESSAGES_PER_CONV)
            self.max_messages_spin.setValue(50000)
            self.max_messages_spin.setFixedWidth(92)
            options_row.addWidget(limit_caption)
            options_row.addWidget(self.max_messages_spin)
            self._config_controls.append(self.max_messages_spin)
        options_row.addStretch(1)
        export_layout.addLayout(options_row)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)
        self.start_btn = self._button("开始导出", "download", "primary")
        self.stop_btn = self._button("停止", "stop", "danger")
        self.stop_btn.setEnabled(False)
        self.refresh_btn = self._button("刷新记录", "refresh", "secondary")
        self.open_dir_btn = self._button("打开导出目录", "folder", "secondary")
        self.delete_btn = self._button("删除选中记录", "trash", "danger")
        self.delete_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._start_export)
        self.stop_btn.clicked.connect(self._stop_export)
        self.refresh_btn.clicked.connect(lambda: self.refresh_local_data(force=True))
        self.open_dir_btn.clicked.connect(self._open_export_dir)
        self.delete_btn.clicked.connect(self._delete_selected)
        for button in (self.start_btn, self.stop_btn, self.refresh_btn, self.open_dir_btn, self.delete_btn):
            actions_row.addWidget(button)
        actions_row.addStretch(1)
        self.summary_label = QLabel("本机暂无导出记录")
        self.summary_label.setProperty("role", "muted")
        actions_row.addWidget(self.summary_label)
        export_layout.addLayout(actions_row)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        self.progress_label = QLabel("未开始")
        self.progress_label.setProperty("role", "muted")
        self.progress_label.setMinimumWidth(150)
        progress_row.addWidget(self.progress_bar, 1)
        progress_row.addWidget(self.progress_label)
        export_layout.addLayout(progress_row)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setPlaceholderText("导出过程日志")
        self.log_view.setFixedHeight(76)
        export_layout.addWidget(self.log_view)
        root.addWidget(export_card)

        # Viewer splitter
        splitter = QSplitter(Qt.Horizontal)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)
        self.conv_search = QLineEdit()
        self.conv_search.setPlaceholderText("搜索会话名称")
        self.conv_search.setClearButtonEnabled(True)
        self.conv_search.textChanged.connect(self._apply_conv_filter)
        self.conv_list = QListWidget()
        self.conv_list.setMinimumWidth(220)
        self.conv_list.currentItemChanged.connect(self._on_conv_selected)
        left_layout.addWidget(self.conv_search)
        left_layout.addWidget(self.conv_list, 1)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.conv_title = QLabel("选择一个会话")
        self.conv_title.setProperty("role", "sectionTitle")
        self.msg_search = QLineEdit()
        self.msg_search.setPlaceholderText("搜索当前会话消息")
        self.msg_search.setClearButtonEnabled(True)
        self.msg_search.setFixedWidth(190)
        self.msg_search.textChanged.connect(self._schedule_message_filter)
        header.addWidget(self.conv_title, 1)
        header.addWidget(self.msg_search)
        right_layout.addLayout(header)

        self.message_scroll = QScrollArea()
        self.message_scroll.setObjectName("chatMessageScroll")
        self.message_scroll.setWidgetResizable(True)
        self.message_scroll.setFrameShape(QFrame.NoFrame)
        self.message_scroll.setStyleSheet(
            "QScrollArea#chatMessageScroll {"
            " background-color: palette(base);"
            " border: 1px solid palette(mid);"
            " border-radius: 6px; }"
            "QScrollArea#chatMessageScroll QWidget#qt_scrollarea_viewport {"
            " background: transparent; }"
        )
        self.message_container = QWidget()
        self.message_layout = QVBoxLayout(self.message_container)
        self.message_layout.setContentsMargins(8, 8, 12, 12)
        self.message_layout.setSpacing(10)
        self.message_layout.setAlignment(Qt.AlignTop)
        self.message_scroll.setWidget(self.message_container)
        right_layout.addWidget(self.message_scroll, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 760])
        root.addWidget(splitter, 1)

        self._show_empty("暂无本机记录，点击「开始导出」生成")

    def _button(self, text: str, icon_name: str, variant: str) -> QPushButton:
        button = QPushButton(text)
        button.setProperty("variant", variant)
        button.setCursor(Qt.PointingHandCursor)
        button.setIconSize(QSize(16, 16))
        self._icon_buttons.append((button, icon_name, variant))
        self._update_icon(button, icon_name, variant)
        return button

    @staticmethod
    def _update_icon(button: QPushButton, icon_name: str, variant: str) -> None:
        button.setIcon(line_icon(icon_name, _icon_color(variant), 16))

    def on_theme_changed(self) -> None:
        for button, icon_name, variant in self._icon_buttons:
            self._update_icon(button, icon_name, variant)
        if self._selected_uid:
            self._render_current_messages()

    # ---------- Data ----------
    def refresh_local_data(self, force: bool = False) -> None:
        if self._loading or (self._loaded_once and not force):
            return
        self._loading = True
        self.refresh_btn.setEnabled(False)
        run_bg(
            lambda: chat_export.panel_data(self.platform),
            lambda result, err: self._page._panel_data_done(self.platform, result, err),
            owner=self._page,
        )

    def _apply_panel_data(self, data: dict) -> None:
        self._loading = False
        self._loaded_once = True
        self.refresh_btn.setEnabled(not self._busy)
        data = data if isinstance(data, dict) else {}
        summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        self._payload = payload
        conversations = payload.get("convs") if isinstance(payload.get("convs"), list) else []
        self._conversations = [item for item in conversations if isinstance(item, dict)]
        if summary.get("has_export"):
            when = str(summary.get("exported_at") or "")[:16].replace("T", " ")
            self.summary_label.setText(
                f"本机记录：{summary.get('conversations', 0)} 个会话 · "
                f"{summary.get('messages', 0)} 条消息" + (f" · {when}" if when else "")
            )
        else:
            self.summary_label.setText("本机暂无导出记录")
        self._apply_conv_filter()
        if not self._conversations:
            self._selected_uid = ""
            self._show_empty("暂无本机记录，点击「开始导出」生成")
        elif self._selected_uid and any(str(c.get("uid")) == self._selected_uid for c in self._conversations):
            self._select_uid(self._selected_uid)
        else:
            self._selected_uid = ""
            self._select_uid(str(self._conversations[0].get("uid") or ""))

    def _apply_conv_filter(self) -> None:
        query = self.conv_search.text().strip().lower()
        self._filling_list = True
        try:
            self.conv_list.clear()
            for conv in self._conversations:
                name = str(conv.get("name") or conv.get("uid") or "未命名")
                if query and query not in name.lower() and query not in str(conv.get("uid") or "").lower():
                    continue
                count = len(conv.get("messages") or [])
                group = "（群）" if conv.get("isGroup") else ""
                item = QListWidgetItem(f"{name}{group} · {count}")
                item.setData(Qt.UserRole, str(conv.get("uid") or ""))
                item.setToolTip(name)
                self.conv_list.addItem(item)
                if str(conv.get("uid") or "") == self._selected_uid:
                    self.conv_list.setCurrentItem(item)
        finally:
            self._filling_list = False
        self.delete_btn.setEnabled(bool(self._selected_uid) and not self._busy)

    def _on_conv_selected(self, current: QListWidgetItem | None, _previous=None) -> None:
        if self._filling_list or current is None:
            return
        uid = str(current.data(Qt.UserRole) or "")
        if uid and uid != self._selected_uid:
            self._select_uid(uid)

    def _select_uid(self, uid: str) -> None:
        self._selected_uid = uid
        for row in range(self.conv_list.count()):
            item = self.conv_list.item(row)
            if str(item.data(Qt.UserRole) or "") == uid:
                self._filling_list = True
                try:
                    self.conv_list.setCurrentItem(item)
                finally:
                    self._filling_list = False
                break
        self._render_limit = self.MSG_PAGE_SIZE
        self.msg_search.blockSignals(True)
        self.msg_search.clear()
        self.msg_search.blockSignals(False)
        self.delete_btn.setEnabled(bool(uid) and not self._busy)
        self._render_current_messages()

    def _current_conv(self) -> dict | None:
        for conv in self._conversations:
            if str(conv.get("uid") or "") == self._selected_uid:
                return conv
        return None

    # ---------- Viewer ----------
    def _clear_messages(self) -> None:
        while self.message_layout.count():
            item = self.message_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _show_empty(self, text: str) -> None:
        self._clear_messages()
        label = QLabel(text)
        label.setProperty("role", "muted")
        label.setAlignment(Qt.AlignCenter)
        label.setMinimumHeight(160)
        self.message_layout.addWidget(label)

    def _render_current_messages(self) -> None:
        conv = self._current_conv()
        if not conv:
            self.conv_title.setText("选择一个会话")
            if self._conversations:
                self._show_empty("从左侧选择一个会话查看聊天记录")
            else:
                self._show_empty("暂无本机记录，点击「开始导出」生成")
            return
        messages = [m for m in (conv.get("messages") or []) if isinstance(m, dict)]
        name = str(conv.get("name") or conv.get("uid") or "未命名")
        self.conv_title.setText(f"{name} · {len(messages)} 条")
        self._clear_messages()
        if not messages:
            self._show_empty("这个会话没有可导出的消息")
            return
        query = self.msg_search.text().strip()
        if query:
            lowered = query.lower()
            filtered = [m for m in messages
                        if lowered in str(m.get("text") or "").lower()
                        or lowered in str(m.get("fromName") or "").lower()]
            if not filtered:
                self._show_empty("没有找到匹配的消息")
                return
            if len(filtered) > self.MAX_SEARCH_RESULTS:
                self._add_info(f"匹配到 {len(filtered)} 条，仅显示前 {self.MAX_SEARCH_RESULTS} 条，请细化关键词")
            shown = filtered[:self.MAX_SEARCH_RESULTS]
        else:
            if len(messages) > self._render_limit:
                remaining = len(messages) - self._render_limit
                more = QPushButton(f"加载更早消息（剩余 {remaining} 条）")
                more.setProperty("variant", "secondary")
                more.clicked.connect(self._load_earlier)
                holder = QHBoxLayout()
                holder.addStretch(1)
                holder.addWidget(more)
                holder.addStretch(1)
                wrap = QWidget()
                wrap.setLayout(holder)
                self.message_layout.addWidget(wrap)
            shown = messages[-self._render_limit:]
        me_uid = str((self._payload.get("me") or {}).get("uid") or "")
        prev_day = ""
        for message in shown:
            day = _fmt_day(message.get("ts"))
            if day and day != prev_day:
                day_label = QLabel(day)
                day_label.setProperty("role", "caption")
                day_label.setAlignment(Qt.AlignCenter)
                self.message_layout.addWidget(day_label)
                prev_day = day
            self._add_message_row(message, me_uid)
        QTimer.singleShot(0, lambda: self.message_scroll.verticalScrollBar().setValue(
            self.message_scroll.verticalScrollBar().maximum()))

    def _add_info(self, text: str) -> None:
        label = QLabel(text)
        label.setProperty("role", "muted")
        label.setAlignment(Qt.AlignCenter)
        self.message_layout.addWidget(label)

    def _load_earlier(self) -> None:
        self._render_limit += self.MSG_PAGE_SIZE
        self._render_current_messages()

    def _is_self(self, message: dict, me_uid: str) -> bool:
        direction = message.get("direction")
        if direction == "outgoing":
            return True
        if direction == "incoming":
            return False
        return bool(me_uid and str(message.get("from") or "") == me_uid)

    def _add_message_row(self, message: dict, me_uid: str) -> None:
        mine = self._is_self(message, me_uid)
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(0)
        col_widget = QWidget()
        col_widget.setMaximumWidth(580)
        col_widget.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        col = QVBoxLayout(col_widget)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        sender = str(message.get("fromName") or "")
        recall = bool(message.get("recall"))
        pics = [p for p in (message.get("pics") or []) if isinstance(p, str) and p]
        audio = str(message.get("audio") or "")
        video = str(message.get("video") or "")
        text = str(message.get("text") or "")
        if recall:
            text = "该消息已被撤回" + (f"：{text}" if text else "")
        if not text and not pics and not audio and not video:
            text = "[非文本消息]"
        if sender and not mine:
            sender_label = QLabel(sender)
            sender_label.setProperty("role", "caption")
            sender_label.setAlignment(Qt.AlignLeft)
            col.addWidget(sender_label)
        bubble = QLabel(text or "[媒体消息]")
        bubble.setWordWrap(True)
        bubble.setTextFormat(Qt.PlainText)
        bubble.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bubble.setCursor(Qt.IBeamCursor)
        bubble.setStyleSheet(
            "QLabel {"
            f" background-color: {'palette(highlight)' if mine else 'palette(alternate-base)'};"
            f" color: {'palette(highlighted-text)' if mine else 'palette(window-text)'};"
            " border-radius: 8px; padding: 8px 11px; }"
        )
        bubble.setMaximumWidth(560)
        col.addWidget(bubble)

        media_buttons: list[QPushButton] = []
        for index, pic in enumerate(pics[:6], 1):
            media_buttons.append(self._media_button(f"查看图片 {index}", pic))
        if len(pics) > 6:
            caption = QLabel(f"另有 {len(pics) - 6} 张图片，详见导出文件")
            caption.setProperty("role", "caption")
            col.addWidget(caption)
        if audio:
            media_buttons.append(self._media_button("打开语音", audio))
        if video:
            media_buttons.append(self._media_button("打开视频", video))
        if media_buttons:
            media_row = QHBoxLayout()
            media_row.setSpacing(6)
            for button in media_buttons:
                media_row.addWidget(button)
            media_row.addStretch(1)
            col.addLayout(media_row)

        stamp = _fmt_time(message.get("ts"))
        if stamp:
            time_label = QLabel(stamp)
            time_label.setProperty("role", "caption")
            time_label.setAlignment(Qt.AlignRight if mine else Qt.AlignLeft)
            col.addWidget(time_label)

        if mine:
            row_layout.addStretch(1)
            row_layout.addWidget(col_widget)
        else:
            row_layout.addWidget(col_widget)
            row_layout.addStretch(1)
        self.message_layout.addWidget(row)

    def _media_button(self, text: str, value: str) -> QPushButton:
        button = QPushButton(text)
        button.setProperty("variant", "secondary")
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda _checked=False, v=value: self._open_media(v))
        return button

    def _open_media(self, value: str) -> None:
        value = str(value or "").strip()
        if not value:
            return
        if value.startswith(("https://", "http://")):
            QDesktopServices.openUrl(QUrl(value))
            return
        try:
            base = chat_export.export_dir(self.platform, create=False).resolve()
            target = (base / value).resolve()
            if base not in target.parents or not target.is_file():
                raise ValueError("missing")
        except Exception:
            self._append_log("附件文件不存在或路径无效，无法打开")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _schedule_message_filter(self) -> None:
        self._search_timer.start(180)

    # ---------- Actions ----------
    def _start_export(self) -> None:
        if self._busy:
            return
        mode = str(self.mode_combo.currentData() or "incremental")
        only_uid = self.only_uid_edit.text().strip() if self.only_uid_edit else ""
        if self.only_uid_edit and only_uid and (not only_uid.isdigit() or len(only_uid) > 32):
            self._append_log("单会话 UID 只能填写数字，或留空导出全部")
            self._page.app.toast("单会话 UID 只能填写数字", "warning")
            return
        urls: list[str] = []
        only = ""
        if self.platform == "taobao":
            if self.urls_edit:
                urls = [part for part in self.urls_edit.text().replace("\n", " ").split() if part]
            if self.only_edit:
                only = self.only_edit.text().strip()
        elif self.platform == "douyin":
            if self.only_edit:
                only = self.only_edit.text().strip()
        if mode == "full":
            answer = QMessageBox.question(
                self, "全量重新抓取",
                "全量重新抓取会替换该平台的旧消息基线，确定继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        max_dm = self.max_dm_spin.value() if self.max_dm_spin else 100000
        max_group = self.max_group_spin.value() if self.max_group_spin else 3000
        max_messages = self.max_messages_spin.value() if self.max_messages_spin else 50000
        params = {
            "mode": mode, "only_uid": only_uid, "urls": urls, "only": only,
            "max_dm": max_dm, "max_group": max_group, "max_messages": max_messages,
        }
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self._append_log(f"开始导出 {self.platform_name} 聊天记录（{'全量' if mode == 'full' else '增量'}）")
        run_bg(
            lambda: chat_export.run_export(
                self.platform,
                mode=params["mode"], only_uid=params["only_uid"], urls=params["urls"],
                only=params["only"], max_dm=params["max_dm"], max_group=params["max_group"],
                max_messages=params["max_messages"],
                log=lambda line: post_to_main(self._page._log_from_worker, self.platform, line),
                progress=lambda done, total, label: post_to_main(
                    self._page._progress_from_worker, self.platform, done, total, label),
                cancel_event=cancel_event,
            ),
            lambda result, err: self._page._export_done(self.platform, result, err),
            owner=self._page,
        )

    def _stop_export(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.stop_btn.setEnabled(False)
            self.progress_label.setText("进行中：正在停止")
            self._append_log("正在停止导出…")

    def _open_export_dir(self) -> None:
        try:
            directory = chat_export.export_dir(self.platform, create=True)
        except ChatExportError as exc:
            self._append_log(f"打开导出目录失败：{exc.public_message()}")
            self._page.app.toast("导出目录不可用", "error")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            self._append_log("无法打开导出目录")

    def _delete_selected(self) -> None:
        if self._busy or not self._selected_uid:
            return
        conv = self._current_conv()
        if not conv:
            return
        name = str(conv.get("name") or conv.get("uid") or "该会话")
        answer = QMessageBox.question(
            self, "删除本机会话",
            f"确定从本机记录中删除「{name}」吗？此操作不会影响平台上的聊天。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        uid = self._selected_uid
        self._set_busy(True, cancellable=False)
        self.progress_label.setText("进行中：正在删除本机会话")
        run_bg(
            lambda: chat_export.delete_conversation(self.platform, uid),
            lambda result, err: self._page._delete_done(self.platform, result, err),
            owner=self._page,
        )

    def _set_busy(self, busy: bool, *, cancellable: bool = False) -> None:
        self._busy = busy
        self.start_btn.setEnabled(not busy)
        self.stop_btn.setEnabled(busy and cancellable)
        self.refresh_btn.setEnabled(not busy)
        for control in self._config_controls:
            control.setEnabled(not busy)
        self.delete_btn.setEnabled(not busy and bool(self._selected_uid))
        if busy:
            self.progress_bar.setRange(0, 0)
        else:
            self._cancel_event = None
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 1)
                self.progress_bar.setValue(0)

    def _append_log(self, line: str) -> None:
        text = str(line or "").strip()
        if not text:
            return
        self.log_view.appendPlainText(text)
        scrollbar = self.log_view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _on_progress(self, done: int, total: int, label: str) -> None:
        if not self._busy:
            return
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(max(0, min(done, total)))
            self.progress_label.setText(f"进行中：{label or '处理中'} {done}/{total}")
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText(f"进行中：{label or '处理中'}")

    def _finish_export(self, result, err) -> None:
        self._set_busy(False)
        if err:
            if isinstance(err, ChatExportError):
                if err.code == "cancelled":
                    self.progress_label.setText("已取消")
                    self._append_log("导出已取消")
                    self._page.app.toast("导出已取消", "warning")
                    return
                message = err.public_message()
            else:
                message = str(err) or "导出失败"
            if "已取消" in message:
                self.progress_label.setText("已取消")
            else:
                self.progress_label.setText(f"失败：{message}")
            self._append_log(f"导出失败：{message}")
            self._page.app.toast(f"导出失败：{message}", "error")
            return
        result = result if isinstance(result, dict) else {}
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.progress_label.setText("已完成")
        self._append_log(
            f"导出完成：{result.get('conversations', 0)} 个会话，共 {result.get('messages', 0)} 条消息"
        )
        self._page.app.toast("聊天记录导出完成", "success")
        self.refresh_local_data(force=True)

    def _finish_delete(self, result, err) -> None:
        self._set_busy(False)
        if err:
            message = err.public_message() if isinstance(err, ChatExportError) else "删除失败"
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"删除失败：{message}")
            self._page.app.toast(f"删除失败：{message}", "error")
            return
        self.progress_label.setText("已完成")
        self._append_log("已删除选中的本机会话记录")
        self._page.app.toast("已删除本机会话记录", "success")
        self.refresh_local_data(force=True)

    def has_active_tasks(self) -> bool:
        return bool(self._busy or self._loading)


class ChatExportPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("chatExportPlatformTabs")
        self.tabs.setStyleSheet(
            "QTabWidget#chatExportPlatformTabs::pane { border: 0; }"
            "QTabWidget#chatExportPlatformTabs > QTabBar { border: 0; background: transparent; }"
            "QTabWidget#chatExportPlatformTabs > QTabBar::tab {"
            " background: transparent; border: 0;"
            " padding: 6px 12px; margin-right: 4px; color: palette(placeholder-text); }"
            "QTabWidget#chatExportPlatformTabs > QTabBar::tab:hover {"
            " background: transparent; color: palette(link); }"
            "QTabWidget#chatExportPlatformTabs > QTabBar::tab:selected {"
            " color: palette(link); font-weight: bold; }")
        self.tabs.tabBar().setDrawBase(False)
        layout.addWidget(self.tabs, 1)
        self._panels: dict[str, ChatPlatformPanel] = {}
        for meta in chat_export.platforms():
            panel = ChatPlatformPanel(self, meta)
            self._panels[meta["key"]] = panel
            self.tabs.addTab(panel, meta["name"])
        self.tabs.currentChanged.connect(self._on_tab_changed)

    def _current_panel(self) -> ChatPlatformPanel | None:
        index = self.tabs.currentIndex()
        if index < 0:
            return None
        widget = self.tabs.widget(index)
        return widget if isinstance(widget, ChatPlatformPanel) else None

    def _on_tab_changed(self, _index: int) -> None:
        panel = self._current_panel()
        if panel is None:
            return
        if not panel._loaded_once:
            panel.refresh_local_data()

    def on_show(self):
        panel = self._current_panel()
        if panel is not None:
            panel.refresh_local_data()

    def has_active_tasks(self) -> bool:
        return any(panel.has_active_tasks() for panel in self._panels.values())

    def shutdown(self):
        for panel in self._panels.values():
            if panel._cancel_event is not None:
                panel._cancel_event.set()

    def on_theme_changed(self) -> None:
        for panel in self._panels.values():
            panel.on_theme_changed()

    # Worker-thread callbacks routed through BasePage-bound methods.
    def _log_from_worker(self, platform: str, line: str) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._append_log(line)

    def _progress_from_worker(self, platform: str, done: int, total: int, label: str) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._on_progress(done, total, label)

    def _panel_data_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is None:
            return
        if err:
            panel._loading = False
            panel.refresh_btn.setEnabled(not panel._busy)
            message = err.public_message() if isinstance(err, ChatExportError) else "本地记录读取失败"
            panel._append_log(message)
            return
        panel._apply_panel_data(result if isinstance(result, dict) else {})

    def _export_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_export(result, err)

    def _delete_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_delete(result, err)
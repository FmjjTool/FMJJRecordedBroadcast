# -*- coding: utf-8 -*-
"""聊天记录导出页面：顶部页签切换微博 / B站 / 淘宝 / 抖音。

页面只做 L2 展示与交互：导出、本地查看与删除均调用
``toolbox.chat_export``；登录态统一由账号与登录管理，不在本页展示或管理账号。
"""

from __future__ import annotations

import math
import threading
from bisect import bisect_right
from datetime import datetime

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl, QSize, QRectF
from PySide6.QtGui import (
    QDesktopServices, QFont, QIcon, QImage, QPainter, QPainterPath, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QStyle, QStyledItemDelegate,
    QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui_qt.chat_document_dialog import ChatDocumentDialog
from gui_qt.chat_transcript_pdf import render_transcript_pdf
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.table_columns import configure_table_columns
from gui_qt.theme import color as theme_color, current_palette
from gui_qt.toolbox_common import ElidedLabel
from toolbox import chat_export
from toolbox.chat_export_common import (
    ChatExportError, MAX_MESSAGES_PER_CONV, normalize_avatar_rel, resolve_conversation_avatar,
)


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


def _fmt_latest_date(ts) -> str:
    try:
        value = int(ts or 0) if not isinstance(ts, bool) else 0
        date = datetime.fromtimestamp(value / 1000).date().isoformat() if value > 0 else "—"
    except (TypeError, OSError, OverflowError, ValueError):
        date = "—"
    return f"最新日期：{date}"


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


class ConversationPickerDialog(QDialog):
    """Select fetched conversations with native checkable table items."""

    def __init__(self, parent, platform_name: str, conversations: list[dict],
                 selected_ids: list[str] | None = None):
        super().__init__(parent)
        self.platform_name = platform_name
        self._conversations = [item for item in conversations if isinstance(item, dict) and item.get("id")]
        self._checked = set(str(item or "") for item in (selected_ids or []))
        self._populating = False
        self.setWindowTitle(f"选择{platform_name}会话")
        self.setProperty("windowSurface", True)
        self.resize(760, 540)
        self.setMinimumSize(520, 360)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索会话名称或会话 ID")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._reload_rows)
        self.count_label = QLabel()
        self.count_label.setProperty("role", "muted")
        top_row.addWidget(self.search_edit, 1)
        top_row.addWidget(self.count_label)
        layout.addLayout(top_row)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["", "名称", "类型", "会话 ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setFocusPolicy(Qt.StrongFocus)
        configure_table_columns(
            self.table, fixed={0: 36}, minimums={1: 140, 2: 70, 3: 160}, stretch=[1],
        )
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table, 1)

        buttons = QDialogButtonBox()
        self.clear_btn = buttons.addButton("清空选择", QDialogButtonBox.ButtonRole.ResetRole)
        self.clear_btn.setProperty("variant", "secondary")
        self.cancel_btn = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self.cancel_btn.setProperty("variant", "secondary")
        self.accept_btn = buttons.addButton("使用选中会话", QDialogButtonBox.ButtonRole.AcceptRole)
        self.accept_btn.setProperty("variant", "primary")
        self.accept_btn.setDefault(True)
        self.clear_btn.clicked.connect(self._clear_checked)
        self.cancel_btn.clicked.connect(self.reject)
        self.accept_btn.clicked.connect(self._accept_selection)
        layout.addWidget(buttons)

        self._checked.intersection_update({str(item["id"]) for item in self._conversations})
        self._reload_rows()
        self._update_count()

    def _filtered(self) -> list[dict]:
        query = self.search_edit.text().strip().lower()
        if not query:
            return self._conversations
        return [
            item for item in self._conversations
            if query in str(item.get("name") or "").lower()
            or query in str(item.get("id") or "").lower()
        ]

    def _reload_rows(self) -> None:
        rows = self._filtered()
        self._populating = True
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            for row, item in enumerate(rows):
                conv_id = str(item.get("id") or "")
                self.table.insertRow(row)
                check_item = QTableWidgetItem()
                check_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                check_item.setData(Qt.UserRole, conv_id)
                check_item.setCheckState(Qt.Checked if conv_id in self._checked else Qt.Unchecked)
                self.table.setItem(row, 0, check_item)
                name_item = QTableWidgetItem(str(item.get("name") or conv_id))
                name_item.setToolTip(str(item.get("name") or conv_id))
                self.table.setItem(row, 1, name_item)
                type_item = QTableWidgetItem("群聊" if item.get("is_group") else "单聊")
                self.table.setItem(row, 2, type_item)
                id_item = QTableWidgetItem(conv_id)
                id_item.setToolTip(conv_id)
                self.table.setItem(row, 3, id_item)
        finally:
            self.table.setUpdatesEnabled(True)
            self._populating = False
        self.count_label.setText(f"显示 {len(rows)} 个 / 共 {len(self._conversations)} 个会话")

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating or item.column() != 0:
            return
        conv_id = str(item.data(Qt.UserRole) or "")
        if not conv_id:
            return
        if item.checkState() == Qt.Checked:
            self._checked.add(conv_id)
        else:
            self._checked.discard(conv_id)
        self._update_count()

    def _clear_checked(self) -> None:
        self._checked.clear()
        self._populating = True
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is not None and item.checkState() != Qt.Unchecked:
                    item.setCheckState(Qt.Unchecked)
        finally:
            self._populating = False
        self._update_count()

    def _update_count(self) -> None:
        count = len(self._checked)
        self.accept_btn.setEnabled(count > 0)
        self.clear_btn.setEnabled(count > 0)
        self.accept_btn.setText(f"使用选中会话（{count}）" if count else "使用选中会话")

    def _accept_selection(self) -> None:
        if self._checked:
            self.accept()

    def selected_ids(self) -> list[str]:
        return [str(item["id"]) for item in self._conversations
                if str(item["id"]) in self._checked]


class _ConversationCardDelegate(QStyledItemDelegate):
    """Paint each conversation as an independent card with avatar and meta."""

    CARD_HEIGHT = 86

    def __init__(self, panel: "ChatPlatformPanel"):
        super().__init__(panel)
        self._panel = panel

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, self.CARD_HEIGHT)

    def paint(self, painter: QPainter, option, index) -> None:
        data = index.data(Qt.UserRole + 1)
        if not isinstance(data, dict):
            return
        pal = current_palette()
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        rect = QRectF(option.rect).adjusted(4.0, 3.0, -4.0, -3.0)
        if rect.width() <= 12 or rect.height() <= 12:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        if selected:
            bg = pal.color(QPalette.Midlight)
            border = pal.color(QPalette.Highlight)
        elif hovered:
            bg = pal.color(QPalette.AlternateBase)
            border = pal.color(QPalette.Mid)
        else:
            bg = pal.color(QPalette.Base)
            border = pal.color(QPalette.Shadow)
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 10.0, 10.0)

        avatar_size = 40
        avatar_x = rect.left() + 10
        avatar_y = rect.center().y() - avatar_size / 2
        avatar = self._panel._avatar_pixmap(
            str(data.get("avatar") or ""), str(data.get("name") or ""), avatar_size
        )
        painter.drawPixmap(int(round(avatar_x)), int(round(avatar_y)), avatar)

        text_x = avatar_x + avatar_size + 10
        text_width = max(10, int(rect.right() - 10 - text_x))
        name_font = QFont(painter.font())
        name_font.setBold(True)
        painter.setFont(name_font)
        painter.setPen(pal.color(QPalette.WindowText))
        name_fm = painter.fontMetrics()
        name_rect = QRectF(text_x, rect.top() + 8, text_width, name_fm.height())
        name = str(data.get("name") or "未命名")
        painter.drawText(
            name_rect, Qt.AlignLeft | Qt.AlignVCenter,
            name_fm.elidedText(name, Qt.ElideRight, text_width),
        )
        sub_font = QFont(name_font)
        sub_font.setBold(False)
        sub_font.setPointSize(9)
        painter.setFont(sub_font)
        painter.setPen(pal.color(QPalette.Link) if selected else pal.color(QPalette.PlaceholderText))
        sub_fm = painter.fontMetrics()
        sub_rect = QRectF(text_x, name_rect.bottom() + 3, text_width, sub_fm.height())
        count = int(data.get("count") or 0)
        subtitle = ("群聊" if data.get("is_group") else "私聊") + f" · {count} 条"
        if data.get("pinned"):
            subtitle = "置顶 · " + subtitle
        painter.drawText(
            sub_rect, Qt.AlignLeft | Qt.AlignVCenter,
            sub_fm.elidedText(subtitle, Qt.ElideRight, text_width),
        )
        painter.drawText(
            sub_rect.translated(0, sub_fm.height() + 2), Qt.AlignLeft | Qt.AlignVCenter,
            data["latest_date"],
        )
        painter.restore()


class ChatPlatformPanel(QWidget):
    MSG_PAGE_SIZE = 120
    MAX_SEARCH_RESULTS = 200
    VIRTUAL_MARGIN_X = 8
    VIRTUAL_MARGIN_RIGHT = 12
    VIRTUAL_MARGIN_Y = 8
    VIRTUAL_MARGIN_BOTTOM = 12
    VIRTUAL_SPACING = 10
    VIRTUAL_OVERSCAN = 320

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
        self._messages: list[dict] = []
        self._msg_total = 0
        self._msg_matched = 0
        self._msg_truncated = False
        self._msg_oldest_seq: int | None = None
        self._msg_remaining = 0
        self._msg_loading = False
        self._msg_error = ""
        self._msg_token = 0
        self._msg_cancel_event: threading.Event | None = None
        self._older_loading = False
        self._older_token = 0
        self._virtual_items: list[dict] = []
        self._virtual_heights: list[int] = []
        self._virtual_offsets: list[int] = []
        self._virtual_total_height = 0
        self._virtual_widgets: dict[int, QWidget] = {}
        self._virtual_height_cache: dict[str, int] = {}
        self._msg_item_indices: dict[int, int] = {}
        self._virtual_width = 0
        self._visible_range = (0, -1)
        self._pending_bottom = False
        self._bottom_ticks = 0
        self._laying_out = False
        self._more_button: QPushButton | None = None
        self._icon_buttons: list[tuple[QPushButton, str, str]] = []
        self._deleting_name = ""
        self._filling_list = False
        self._avatar_files: set[str] = set()
        self._avatar_pixmap_cache: dict[tuple[str, str, int], QPixmap] = {}
        self._sticker_icons: dict[str, QIcon] = {}
        self._sticker_loading = False
        self._sticker_timer = QTimer(self)
        self._sticker_timer.setSingleShot(True)
        self._sticker_timer.timeout.connect(self._load_sticker_preview)
        self._sender_avatars: dict[str, str] = {}
        self._sender_avatar_names: dict[str, str] = {}
        self._voice_player = None
        self._voice_output = None
        self._voice_button: QPushButton | None = None
        self._voice_target = ""
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._request_current_messages)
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
        self.only_edit = QLineEdit()
        self.max_messages_spin: QSpinBox | None = None

        if self.platform in ("weibo", "bilibili"):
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
        else:
            limit_caption = QLabel("消息上限（0=无上限）")
            limit_caption.setProperty("role", "muted")
            self.max_messages_spin = QSpinBox()
            self.max_messages_spin.setRange(0, MAX_MESSAGES_PER_CONV)
            self.max_messages_spin.setValue(50000)
            self.max_messages_spin.setToolTip("填 0 表示不限制消息数量，会一直获取到没有更多历史或遇到本机已有记录")
            self.max_messages_spin.setFixedWidth(92)
            options_row.addWidget(limit_caption)
            options_row.addWidget(self.max_messages_spin)
            self._config_controls.append(self.max_messages_spin)
        options_row.addStretch(1)
        export_layout.addLayout(options_row)

        only_row = QHBoxLayout()
        only_row.setSpacing(8)
        only_caption = QLabel("仅处理会话")
        only_caption.setProperty("role", "muted")
        self.only_edit.setPlaceholderText("会话 ID，多个用逗号分隔；留空导出全部，可点击右侧「抓取会话」选择")
        self.only_edit.setMaxLength(16000)
        self.fetch_btn = self._button("抓取会话", "download", "secondary")
        self.fetch_btn.clicked.connect(self._start_fetch)
        only_row.addWidget(only_caption)
        only_row.addWidget(self.only_edit, 1)
        only_row.addWidget(self.fetch_btn)
        self._config_controls.append(self.only_edit)
        self._config_controls.append(self.fetch_btn)
        export_layout.addLayout(only_row)

        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)
        self.start_btn = self._button("开始导出", "download", "primary")
        self.stop_btn = self._button("停止", "stop", "danger")
        self.stop_btn.setEnabled(False)
        self.refresh_btn = self._button("刷新记录", "refresh", "secondary")
        self.voice_btn: QPushButton | None = None
        if self.platform == "douyin":
            self.voice_btn = self._button("导出语音", "download", "secondary")
            self.voice_btn.setToolTip("把本机记录中仍为在线链接的语音保存到本地 voice 文件夹")
            self.voice_btn.setEnabled(False)
            self.voice_btn.clicked.connect(self._start_localize_voices)
        self.open_dir_btn = self._button("打开导出目录", "folder", "secondary")
        self.start_btn.clicked.connect(self._start_export)
        self.stop_btn.clicked.connect(self._stop_export)
        self.refresh_btn.clicked.connect(lambda: self.refresh_local_data(force=True))
        self.open_dir_btn.clicked.connect(self._open_export_dir)
        buttons = [self.start_btn, self.stop_btn, self.refresh_btn]
        if self.voice_btn is not None:
            buttons.append(self.voice_btn)
        buttons.append(self.open_dir_btn)
        for button in buttons:
            actions_row.addWidget(button)
        actions_row.addStretch(1)
        self.summary_label = QLabel("本机暂无导出记录")
        self.summary_label.setProperty("role", "muted")
        export_layout.addLayout(actions_row)
        export_layout.addWidget(self.summary_label)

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

        # Viewer splitter (shown above the export console)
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
        self.conv_list.setObjectName("chatConvList")
        self.conv_list.setMinimumWidth(240)
        self.conv_list.setStyleSheet(
            "QListWidget#chatConvList {"
            " background-color: palette(window);"
            " border: 1px solid palette(mid);"
            " border-radius: 6px;"
            " padding: 4px;"
            "}"
            "QListWidget#chatConvList::item {"
            " background: transparent;"
            " border: none;"
            " padding: 0;"
            "}"
        )
        self.conv_list.setItemDelegate(_ConversationCardDelegate(self))
        self.conv_list.setUniformItemSizes(True)
        self.conv_list.setMouseTracking(True)
        self.conv_list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.conv_list.currentItemChanged.connect(self._on_conv_selected)
        self.conv_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.conv_list.customContextMenuRequested.connect(self._show_conv_menu)
        conv_tools = QHBoxLayout()
        conv_tools.setSpacing(8)
        self.pin_conv_btn = self._button("置顶会话", "pin", "secondary")
        self.pin_conv_btn.setEnabled(False)
        self.pin_conv_btn.clicked.connect(self._start_pin_selected)
        conv_tools.addWidget(self.conv_search, 1)
        conv_tools.addWidget(self.pin_conv_btn)
        left_layout.addLayout(conv_tools)
        left_layout.addWidget(self.conv_list, 1)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        self.conv_tools = QFrame()
        self.conv_tools.setProperty("variant", "toolbar")
        self.conv_tools.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        header = QHBoxLayout(self.conv_tools)
        header.setContentsMargins(8, 6, 8, 6)
        header.setSpacing(8)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.conv_title = ElidedLabel("选择一个会话")
        self.conv_title.setProperty("role", "sectionTitle")
        self.conv_latest = QLabel()
        self.conv_latest.setProperty("role", "muted")
        title_row.addWidget(self.conv_title, 1)
        title_row.addWidget(self.conv_latest)
        self.update_conv_btn = self._button("更新此会话", "refresh", "secondary")
        self.update_conv_btn.setToolTip("仅增量更新当前选中的会话，其他会话保持不变")
        self.update_conv_btn.setEnabled(False)
        self.update_conv_btn.clicked.connect(self._start_update_selected)
        self.document_btn = self._button("导出此会话", "document", "secondary")
        self.document_btn.setToolTip("将选中的本机会话导出为 PDF、TXT 或 CSV")
        self.document_btn.clicked.connect(self._start_document)
        self.delete_btn = self._button("删除此会话", "trash", "danger")
        self.delete_btn.setToolTip("仅从本机导出记录中删除当前选中的会话，不影响平台聊天")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._delete_selected)
        self.more_actions = QPushButton("更多")
        self.more_actions.setProperty("variant", "secondary")
        self.more_actions.setProperty("menuButton", True)
        self.more_actions.setMinimumWidth(80)
        actions = QMenu(self.more_actions)
        actions.addAction("更新此会话", self._start_update_selected)
        actions.addSeparator()
        actions.addAction("删除此会话…", self._delete_selected)
        self.more_actions.setMenu(actions)
        self.more_actions.hide()
        self.msg_search = QLineEdit()
        self.msg_search.setPlaceholderText("搜索当前会话消息")
        self.msg_search.setClearButtonEnabled(True)
        self.msg_search.setMinimumWidth(100)
        self.msg_search.setMaximumWidth(190)
        self.msg_search.textChanged.connect(self._schedule_message_filter)
        right_layout.addLayout(title_row)
        header.addWidget(self.msg_search, 1)
        header.addStretch()
        header.addWidget(self.update_conv_btn)
        header.addWidget(self.document_btn)
        header.addWidget(self.more_actions)
        header.addWidget(self.delete_btn)
        right_layout.addWidget(self.conv_tools)
        right.setMinimumWidth(332)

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
        self.message_scroll.setWidget(self.message_container)
        self.message_scroll.verticalScrollBar().valueChanged.connect(
            self._on_message_scroll)
        self.message_scroll.verticalScrollBar().rangeChanged.connect(
            self._on_scroll_range_changed)
        self.message_scroll.viewport().installEventFilter(self)
        self.conv_tools.installEventFilter(self)
        right_layout.addWidget(self.message_scroll, 1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 760])
        root.addWidget(splitter, 1)
        root.addWidget(export_card)

        self._show_empty("暂无本机记录，点击「开始导出」生成")
        self._update_selection_actions()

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
        self._avatar_pixmap_cache.clear()
        self.conv_list.viewport().update()
        if self._selected_uid:
            self._render_current_messages(scroll_mode="keep")

    # ---------- Data ----------
    def refresh_local_data(self, force: bool = False) -> None:
        if self._loading or (self._loaded_once and not force):
            return
        self._loading = True
        self.refresh_btn.setEnabled(False)
        self._update_selection_actions()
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
        self._avatar_files = chat_export.avatar_catalog(self.platform)
        self._avatar_pixmap_cache.clear()
        self._sticker_icons.clear()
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
            self._cancel_message_read()
            self._selected_uid = ""
            self._messages = []
            self._msg_total = 0
            self._msg_loading = False
            self._msg_oldest_seq = None
            self._msg_remaining = 0
            self._older_loading = False
            self._older_token += 1
            self._msg_token += 1
            self._update_selection_actions()
            self._render_current_messages(scroll_mode="top")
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
                raw_count = conv.get("count")
                count = int(raw_count) if raw_count is not None else len(conv.get("messages") or [])
                is_group = bool(conv.get("isGroup"))
                group = "（群）" if is_group else ""
                label = f"{name}{group} · {count}"
                if conv.get("pinned"):
                    label = "置顶 · " + label
                latest_date = _fmt_latest_date(conv.get("last_ts"))
                item = QListWidgetItem(f"{label} · {latest_date}")
                item.setData(Qt.UserRole, str(conv.get("uid") or ""))
                item.setData(Qt.UserRole + 1, {
                    "name": name,
                    "is_group": is_group,
                    "count": count,
                    "latest_date": latest_date,
                    "pinned": bool(conv.get("pinned")),
                    "avatar": resolve_conversation_avatar(self._avatar_files, self.platform, conv),
                })
                item.setSizeHint(QSize(0, _ConversationCardDelegate.CARD_HEIGHT))
                item.setToolTip(f"{label}\n{latest_date}")
                self.conv_list.addItem(item)
                if str(conv.get("uid") or "") == self._selected_uid:
                    self.conv_list.setCurrentItem(item)
        finally:
            self._filling_list = False
        self._update_selection_actions()

    def _update_selection_actions(self) -> None:
        enabled = bool(self._selected_uid) and not self._busy
        self.update_conv_btn.setEnabled(enabled)
        self.more_actions.setEnabled(enabled)
        self.document_btn.setEnabled(enabled and not self._loading
                                     and bool((self._current_conv() or {}).get("count")))
        self.delete_btn.setEnabled(enabled)
        pinned = bool((self._current_conv() or {}).get("pinned"))
        action = "取消置顶" if pinned else "置顶会话"
        self.pin_conv_btn.setText(action)
        self.pin_conv_btn.setAccessibleName(action)
        self.pin_conv_btn.setToolTip(
            "取消当前会话在本机列表中的置顶" if pinned else
            "将当前会话固定在本机列表顶部，重启后保留"
        )
        self.pin_conv_btn.setEnabled(enabled and not self._loading)
        if self.voice_btn is not None:
            self.voice_btn.setEnabled(
                bool(self._conversations) and not self._busy and not self._loading)

    def _show_conv_menu(self, pos) -> None:
        item = self.conv_list.itemAt(pos)
        if item is None:
            return
        uid = str(item.data(Qt.UserRole) or "")
        if not uid:
            return
        if uid != self._selected_uid:
            self.conv_list.setCurrentItem(item)
        menu = QMenu(self)
        pin_action = menu.addAction(self.pin_conv_btn.icon(), self.pin_conv_btn.text())
        pin_action.setEnabled(self.pin_conv_btn.isEnabled())
        menu.addSeparator()
        update_action = menu.addAction("更新此会话")
        document_action = menu.addAction(self.document_btn.icon(), "导出此会话…")
        document_action.setEnabled(self.document_btn.isEnabled())
        menu.addSeparator()
        delete_action = menu.addAction("删除此会话")
        update_action.setEnabled(not self._busy)
        delete_action.setEnabled(not self._busy and bool(self._selected_uid))
        chosen = menu.exec(self.conv_list.viewport().mapToGlobal(pos))
        if chosen is pin_action:
            self._start_pin_selected()
        elif chosen is update_action:
            self._start_update_selected()
        elif chosen is document_action:
            self._start_document()
        elif chosen is delete_action:
            self._delete_selected()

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
        self._search_timer.stop()
        self.msg_search.blockSignals(True)
        self.msg_search.clear()
        self.msg_search.blockSignals(False)
        self._update_selection_actions()
        self._messages = []
        self._sender_avatars = {}
        self._sender_avatar_names = {}
        self._msg_oldest_seq = None
        self._msg_remaining = 0
        self._older_loading = False
        self._older_token += 1
        self._virtual_height_cache.clear()
        self._msg_total = int((self._current_conv() or {}).get("count") or 0)
        self._msg_matched = self._msg_total
        self._msg_truncated = False
        self._msg_error = ""
        self._request_current_messages()

    def _current_conv(self) -> dict | None:
        for conv in self._conversations:
            if str(conv.get("uid") or "") == self._selected_uid:
                return conv
        return None

    # ---------- Viewer ----------
    def _content_width(self) -> int:
        viewport = self.message_scroll.viewport().width()
        if viewport < 100:
            viewport = 660
        return max(160, viewport - self.VIRTUAL_MARGIN_X - self.VIRTUAL_MARGIN_RIGHT)

    def _clear_virtual_widgets(self) -> None:
        self._stop_voice()
        self._more_button = None
        for widget in self._virtual_widgets.values():
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        self._virtual_widgets.clear()
        self._visible_range = (0, -1)

    def _show_empty(self, text: str) -> None:
        self._set_virtual_items(
            [{"kind": "info", "text": text, "key": f"info:{text}", "min_height": 160}],
            scroll_mode="top",
        )

    def _request_current_messages(self) -> None:
        self._cancel_message_read()
        self._msg_token += 1
        token = self._msg_token
        self._older_token += 1
        self._older_loading = False
        uid = self._selected_uid
        if not uid:
            self._msg_loading = False
            self._messages = []
            self._render_current_messages(scroll_mode="top")
            return
        query = self.msg_search.text().strip()
        limit = self.MAX_SEARCH_RESULTS if query else self.MSG_PAGE_SIZE
        cancel_event = self._msg_cancel_event = threading.Event()
        self._msg_loading = True
        self._msg_error = ""
        self._render_current_messages(scroll_mode="top")
        run_bg(
            lambda: chat_export.load_conversation_messages(
                self.platform, uid, limit=limit, search=query,
                max_results=self.MAX_SEARCH_RESULTS,
                cancel_event=cancel_event,
            ),
            lambda result, err: self._page._messages_done(
                self.platform, token, uid, query, result, err),
            owner=self._page,
        )

    def _cancel_message_read(self) -> None:
        if self._msg_cancel_event is not None:
            self._msg_cancel_event.set()
            self._msg_cancel_event = None

    @staticmethod
    def _safe_int(value, default: int = 0) -> int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return default

    def _apply_messages(self, token: int, uid: str, query: str,
                        result, err) -> None:
        if token != self._msg_token or uid != self._selected_uid:
            return
        if query != self.msg_search.text().strip():
            return
        self._msg_loading = False
        self._older_loading = False
        self._older_token += 1
        if err:
            self._msg_error = err.public_message() if isinstance(err, ChatExportError) else "本地消息读取失败"
            self._messages = []
            self._msg_oldest_seq = None
            self._msg_remaining = 0
            self._render_current_messages(scroll_mode="top")
            return
        data = result if isinstance(result, dict) else {}
        messages = data.get("messages") if isinstance(data.get("messages"), list) else []
        self._messages = [m for m in messages if isinstance(m, dict)]
        self._replace_sender_avatar_index(data.get("avatarIndex"))
        self._msg_total = self._safe_int(data.get("total"), 0)
        self._msg_matched = self._safe_int(data.get("matched"), 0)
        self._msg_truncated = bool(data.get("truncated"))
        raw_oldest = data.get("oldest_seq")
        self._msg_oldest_seq = raw_oldest if isinstance(raw_oldest, int) and not isinstance(raw_oldest, bool) else None
        if query:
            self._msg_remaining = 0
        else:
            raw_remaining = data.get("remaining")
            if isinstance(raw_remaining, int) and not isinstance(raw_remaining, bool) and raw_remaining >= 0:
                self._msg_remaining = raw_remaining
            else:
                self._msg_remaining = max(0, self._msg_total - len(self._messages))
        self._msg_error = ""
        self._render_current_messages(scroll_mode="top" if query else "bottom")

    def _apply_older_messages(self, token: int, uid: str, before_seq: int,
                              result, err) -> None:
        if (token != self._older_token or uid != self._selected_uid
                or not self._older_loading):
            return
        if self.msg_search.text().strip():
            self._older_loading = False
            return
        self._older_loading = False
        if err:
            message = err.public_message() if isinstance(err, ChatExportError) else "本地消息读取失败"
            self._append_log(f"加载更早消息失败：{message}")
            self._render_current_messages(scroll_mode="keep")
            return
        data = result if isinstance(result, dict) else {}
        messages = data.get("messages") if isinstance(data.get("messages"), list) else []
        older = [m for m in messages if isinstance(m, dict)]
        if not older:
            self._msg_remaining = 0
            self._render_current_messages(scroll_mode="keep")
            return
        anchor = self._capture_anchor()
        added = len(older)
        self._messages = older + self._messages
        self._merge_sender_avatar_index(data.get("avatarIndex"))
        self._index_sender_avatars(older)
        raw_oldest = data.get("oldest_seq")
        if isinstance(raw_oldest, int) and not isinstance(raw_oldest, bool):
            self._msg_oldest_seq = raw_oldest
        raw_total = data.get("total")
        if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total > 0:
            self._msg_total = raw_total
        raw_remaining = data.get("remaining")
        if isinstance(raw_remaining, int) and not isinstance(raw_remaining, bool) and raw_remaining >= 0:
            self._msg_remaining = raw_remaining
        else:
            self._msg_remaining = max(0, self._msg_total - len(self._messages))
        if anchor is not None:
            anchor = (anchor[0] + added, anchor[1])
        self._render_current_messages(scroll_mode="anchor", anchor=anchor)

    def _replace_sender_avatar_index(self, raw_index) -> None:
        self._sender_avatars = {}
        self._sender_avatar_names = {}
        self._merge_sender_avatar_index(raw_index)
        self._index_sender_avatars(self._messages)

    def _merge_sender_avatar_index(self, raw_index) -> None:
        index = raw_index if isinstance(raw_index, dict) else {}
        for key, target in (("byFrom", self._sender_avatars), ("byName", self._sender_avatar_names)):
            mapping = index.get(key)
            if not isinstance(mapping, dict):
                continue
            for sender, value in mapping.items():
                rel = normalize_avatar_rel(value)
                if rel and rel in self._avatar_files:
                    target.setdefault(str(sender), rel)

    def _index_sender_avatars(self, messages: list[dict]) -> None:
        for message in messages:
            if not isinstance(message, dict) or message.get("direction") == "outgoing":
                continue
            rel = normalize_avatar_rel(message.get("avatar"))
            if not rel or rel not in self._avatar_files:
                continue
            sender = str(message.get("from") or "")
            if sender and sender not in self._sender_avatars:
                self._sender_avatars[sender] = rel
            sender_name = str(message.get("fromName") or "")
            if sender_name and sender_name not in self._sender_avatar_names:
                self._sender_avatar_names[sender_name] = rel

    def _message_avatar_rel(self, message: dict, mine: bool, conv: dict | None) -> str:
        def local(value) -> str:
            rel = normalize_avatar_rel(value)
            return rel if rel and rel in self._avatar_files else ""

        rel = local(message.get("avatar"))
        if rel:
            return rel
        if mine:
            me = self._payload.get("me") if isinstance(self._payload.get("me"), dict) else {}
            return local(me.get("avatar"))
        sender = str(message.get("from") or "")
        if sender and sender in self._sender_avatars:
            return self._sender_avatars[sender]
        sender_name = str(message.get("fromName") or "")
        if sender_name and sender_name in self._sender_avatar_names:
            return self._sender_avatar_names[sender_name]
        if conv is not None and not conv.get("isGroup"):
            rel = local(conv.get("avatar"))
            if rel:
                return rel
        return ""

    def _avatar_pixmap(self, rel: str, name: str, size: int) -> QPixmap:
        key = (rel, str(name or "")[:1], size)
        cached = self._avatar_pixmap_cache.get(key)
        if cached is not None:
            return cached
        pixmap: QPixmap | None = None
        local_rel = normalize_avatar_rel(rel)
        if local_rel and local_rel in self._avatar_files:
            try:
                base = chat_export.export_dir(self.platform, create=False).resolve()
                target = (base / local_rel).resolve()
                if base in target.parents and target.is_file():
                    raw = QPixmap(str(target))
                    if not raw.isNull():
                        pixmap = self._round_avatar(raw, size)
            except Exception:
                pixmap = None
        if pixmap is None:
            pixmap = self._monogram_avatar(name, size)
        self._avatar_pixmap_cache[key] = pixmap
        return pixmap

    @staticmethod
    def _round_avatar(raw: QPixmap, size: int) -> QPixmap:
        scaled = raw.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        if scaled.width() != size or scaled.height() != size:
            x = max(0, (scaled.width() - size) // 2)
            y = max(0, (scaled.height() - size) // 2)
            scaled = scaled.copy(x, y, size, size)
        result = QPixmap(size, size)
        result.fill(Qt.transparent)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.Antialiasing, True)
        clip = QPainterPath()
        clip.addEllipse(0.5, 0.5, size - 1, size - 1)
        painter.setClipPath(clip)
        painter.drawPixmap(0, 0, scaled)
        painter.setClipping(False)
        pal = current_palette()
        painter.setPen(QPen(pal.color(QPalette.Shadow), 1.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(0.5, 0.5, size - 1, size - 1)
        painter.end()
        return result

    @staticmethod
    def _monogram_avatar(name: str, size: int) -> QPixmap:
        result = QPixmap(size, size)
        result.fill(Qt.transparent)
        painter = QPainter(result)
        painter.setRenderHint(QPainter.Antialiasing, True)
        pal = current_palette()
        painter.setPen(QPen(pal.color(QPalette.Shadow), 1.0))
        painter.setBrush(pal.color(QPalette.AlternateBase))
        painter.drawEllipse(0.5, 0.5, size - 1, size - 1)
        text = str(name or "").strip()
        initial = text[0] if text else "?"
        font = QFont()
        font.setBold(True)
        font.setPointSize(max(9, int(size * 0.30)))
        painter.setFont(font)
        painter.setPen(pal.color(QPalette.WindowText))
        painter.drawText(result.rect(), Qt.AlignCenter, initial)
        painter.end()
        return result

    def _render_current_messages(self, scroll_mode: str = "keep",
                                 anchor: tuple[int, float] | None = None) -> None:
        conv = self._current_conv()
        if not conv:
            self.conv_title.setText("选择一个会话")
            self.conv_latest.clear()
            if self._conversations:
                self._show_empty("从左侧选择一个会话查看聊天记录")
            else:
                self._show_empty("暂无本机记录，点击「开始导出」生成")
            return
        name = str(conv.get("name") or conv.get("uid") or "未命名")
        total = self._msg_total
        if not total:
            raw_count = conv.get("count")
            total = int(raw_count) if raw_count is not None else len(conv.get("messages") or [])
        self.conv_title.setText(f"{name} · {total} 条")
        self.conv_latest.setText(_fmt_latest_date(conv.get("last_ts")))
        messages = self._messages
        query = self.msg_search.text().strip()
        items: list[dict] = []
        show_messages = False
        if self._msg_loading:
            items.append({"kind": "info", "text": "正在加载消息…", "key": "info:loading"})
        elif self._msg_error:
            items.append({"kind": "info", "text": self._msg_error, "key": "info:error"})
        elif not total:
            items.append({"kind": "info", "text": "这个会话没有可导出的消息", "key": "info:empty"})
        elif query:
            if not messages:
                items.append({"kind": "info", "text": "没有找到匹配的消息", "key": "info:nomatch"})
            else:
                if self._msg_truncated or self._msg_matched > len(messages):
                    items.append({
                        "kind": "info",
                        "text": f"匹配到 {self._msg_matched} 条，仅显示前 {len(messages)} 条，请细化关键词",
                        "key": "info:search-truncated",
                    })
                show_messages = True
        else:
            remaining = self._msg_remaining
            if self._msg_oldest_seq is None and remaining <= 0:
                remaining = max(0, total - len(messages))
            if remaining > 0 and self._msg_oldest_seq is not None:
                items.append({
                    "kind": "more",
                    "key": "more",
                    "remaining": remaining,
                    "loading": self._older_loading,
                })
            show_messages = True
        self._msg_item_indices = {}
        if show_messages:
            prev_day = ""
            for index, message in enumerate(messages):
                day = _fmt_day(message.get("ts"))
                if day and day != prev_day:
                    items.append({"kind": "day", "text": day, "key": f"day:{day}"})
                    prev_day = day
                items.append({
                    "kind": "msg",
                    "idx": index,
                    "key": "m:" + self._message_key(message),
                })
                self._msg_item_indices[index] = len(items) - 1
        self._set_virtual_items(items, scroll_mode=scroll_mode, anchor=anchor)

    @staticmethod
    def _message_key(message: dict) -> str:
        msg_id = message.get("id")
        if msg_id is not None and str(msg_id):
            return f"id:{msg_id}"
        return f"{message.get('ts')}|{message.get('from')}|{str(message.get('text') or '')[:60]}"

    def _set_virtual_items(self, items: list[dict], *, scroll_mode: str = "keep",
                           anchor: tuple[int, float] | None = None) -> None:
        if scroll_mode == "keep" and anchor is None and not self._pending_bottom:
            anchor = self._capture_anchor()
        self._pending_bottom = False
        self._clear_virtual_widgets()
        self._virtual_items = list(items)
        self._virtual_width = self._content_width()
        width = self._virtual_width
        self._virtual_heights = [self._item_height(item, width) for item in self._virtual_items]
        self._recompute_virtual_offsets()
        self._apply_container_height()
        if not self._virtual_items:
            return
        sb = self.message_scroll.verticalScrollBar()
        if scroll_mode == "bottom":
            self._pending_bottom = True
            self._bottom_ticks = 8
            sb.setValue(sb.maximum())
            QTimer.singleShot(0, self._scroll_bottom_step)
        elif scroll_mode == "top":
            sb.setValue(0)
            QTimer.singleShot(0, lambda: self._restore_scroll_value(0))
        elif anchor is not None:
            QTimer.singleShot(0, lambda a=anchor: self._restore_anchor(a))
        else:
            QTimer.singleShot(0, self._refresh_visible_items)

    def _restore_scroll_value(self, value: int) -> None:
        if self._pending_bottom:
            return
        self.message_scroll.verticalScrollBar().setValue(max(0, int(value)))
        self._refresh_visible_items()

    def _restore_anchor(self, anchor: tuple[int, float]) -> None:
        if self._pending_bottom or anchor is None:
            return
        msg_idx, delta = anchor
        item_idx = self._msg_item_indices.get(int(msg_idx))
        if item_idx is not None and 0 <= item_idx < len(self._virtual_offsets):
            value = self._virtual_offsets[item_idx] + delta
            self.message_scroll.verticalScrollBar().setValue(max(0, int(value)))
        self._refresh_visible_items()

    def _scroll_bottom_step(self) -> None:
        if not self._pending_bottom or not self._virtual_items:
            self._pending_bottom = False
            return
        sb = self.message_scroll.verticalScrollBar()
        self._refresh_visible_items()
        sb.setValue(sb.maximum())
        self._refresh_visible_items()
        self._bottom_ticks -= 1
        if self._bottom_ticks > 0:
            QTimer.singleShot(0, self._scroll_bottom_step)
        else:
            self._pending_bottom = False
            self._refresh_visible_items()

    def _capture_anchor(self) -> tuple[int, float] | None:
        if not self._virtual_items or not self._virtual_offsets:
            return None
        top = self.message_scroll.verticalScrollBar().value()
        index = bisect_right(self._virtual_offsets, top) - 1
        index = max(0, min(index, len(self._virtual_items) - 1))
        for item_index in range(index, len(self._virtual_items)):
            item = self._virtual_items[item_index]
            if item.get("kind") == "msg":
                return (int(item.get("idx") or 0),
                        float(top - self._virtual_offsets[item_index]))
        return None

    def _item_height(self, item: dict, width: int) -> int:
        if item.get("kind") == "msg":
            cached = self._virtual_height_cache.get(str(item.get("key") or ""))
            if cached:
                return cached
        return self._estimate_item_height(item, width)

    def _estimate_item_height(self, item: dict, width: int) -> int:
        kind = item.get("kind")
        min_height = int(item.get("min_height") or 0)
        if kind == "info":
            return max(min_height, 44)
        if kind == "more":
            return max(min_height, 40)
        if kind == "day":
            return max(min_height, 24)
        if kind != "msg":
            return max(min_height, 32)
        index = int(item.get("idx") or 0)
        if index < 0 or index >= len(self._messages):
            return max(min_height, 64)
        message = self._messages[index]
        me_uid = str((self._payload.get("me") or {}).get("uid") or "")
        mine = self._is_self(message, me_uid)
        text = str(message.get("text") or "")
        read_status = str(message.get("readStatus") or "").strip()
        if message.get("recall"):
            text = "该消息已被撤回" + (f"：{text}" if text else "")
            read_status = ""
        pics = [p for p in (message.get("pics") or []) if isinstance(p, str) and p]
        audio = str(message.get("audio") or "")
        video = str(message.get("video") or "")
        if not text and not pics and not audio and not video and not read_status:
            text = "[非文本消息]"
        sender = str(message.get("fromName") or "")
        max_chars = max(8, min(540, max(120, width - 68)) // 14)
        lines = 0
        for paragraph in (text or " ").split("\n"):
            lines += max(1, math.ceil(len(paragraph) / max_chars))
        height = max(52, 16 + lines * 19)
        if sender and not mine:
            height += 20
        if _fmt_time(message.get("ts")):
            height += 20
        if pics or audio or video:
            height += 32
            if self.platform == "douyin" and any(p.startswith("stickers/") for p in pics):
                height += 80
            if len(pics) > 6:
                height += 18
        return max(min_height, min(560, int(height)))

    def _recompute_virtual_offsets(self) -> None:
        offsets: list[int] = []
        y = self.VIRTUAL_MARGIN_Y
        count = len(self._virtual_heights)
        for index, height in enumerate(self._virtual_heights):
            offsets.append(y)
            y += height
            if index < count - 1:
                y += self.VIRTUAL_SPACING
        self._virtual_offsets = offsets
        if self._virtual_heights:
            self._virtual_total_height = (
                offsets[-1] + self._virtual_heights[-1] + self.VIRTUAL_MARGIN_BOTTOM
            )
        else:
            self._virtual_total_height = 0

    def _apply_container_height(self) -> None:
        self.message_container.setMinimumHeight(max(0, int(self._virtual_total_height)))
        self.message_container.updateGeometry()

    def _on_message_scroll(self, _value: int) -> None:
        if self._laying_out or self._pending_bottom:
            return
        self._refresh_visible_items()

    def _on_scroll_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._pending_bottom and not self._laying_out:
            self.message_scroll.verticalScrollBar().setValue(maximum)
            QTimer.singleShot(0, self._refresh_visible_items)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.conv_tools and event.type() in (QEvent.Resize, QEvent.Show):
            buttons = (self.update_conv_btn, self.document_btn, self.delete_btn)
            compact = obj.width() < sum(b.sizeHint().width() for b in buttons) + 160
            self.msg_search.setPlaceholderText("搜索消息" if compact else "搜索当前会话消息")
            self.update_conv_btn.setVisible(not compact)
            self.delete_btn.setVisible(not compact)
            self.more_actions.setVisible(compact)
        if (obj is self.message_scroll.viewport()
                and event.type() in (QEvent.Resize, QEvent.Show)):
            QTimer.singleShot(0, self._on_viewport_resized)
        return super().eventFilter(obj, event)

    def _on_viewport_resized(self) -> None:
        if not self._virtual_items:
            return
        width = self._content_width()
        if abs(width - self._virtual_width) < 1:
            QTimer.singleShot(0, self._refresh_visible_items)
            return
        anchor = None if self._pending_bottom else self._capture_anchor()
        self._virtual_width = width
        self._virtual_height_cache.clear()
        self._clear_virtual_widgets()
        self._virtual_heights = [
            self._estimate_item_height(item, width) for item in self._virtual_items
        ]
        self._recompute_virtual_offsets()
        self._apply_container_height()
        if self._pending_bottom:
            self._bottom_ticks = max(self._bottom_ticks, 3)
            QTimer.singleShot(0, self._scroll_bottom_step)
        elif anchor is not None:
            self._restore_anchor(anchor)
        else:
            QTimer.singleShot(0, self._refresh_visible_items)

    def _refresh_visible_items(self) -> None:
        if self._laying_out or not self._virtual_items:
            return
        self._laying_out = True
        try:
            for _ in range(4):
                if not self._layout_visible_pass():
                    break
        finally:
            self._laying_out = False

    def _layout_visible_pass(self) -> bool:
        offsets = self._virtual_offsets
        if not offsets:
            return False
        sb = self.message_scroll.verticalScrollBar()
        viewport_height = max(120, self.message_scroll.viewport().height())
        top = sb.maximum() if self._pending_bottom else sb.value()
        view_bottom = top + viewport_height
        scan_top = max(0, top - self.VIRTUAL_OVERSCAN)
        scan_bottom = view_bottom + self.VIRTUAL_OVERSCAN
        start = max(0, bisect_right(offsets, scan_top) - 1)
        end = bisect_right(offsets, scan_bottom)
        if end <= start:
            end = min(len(offsets), start + 1)
        for index in list(self._virtual_widgets):
            if index < start or index >= end:
                widget = self._virtual_widgets.pop(index)
                if self._voice_button is not None:
                    try:
                        if widget is self._voice_button or widget.isAncestorOf(self._voice_button):
                            self._stop_voice()
                    except RuntimeError:
                        self._stop_voice()
                if self._virtual_items[index].get("kind") == "more":
                    self._more_button = None
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        anchor_index = max(0, min(bisect_right(offsets, top) - 1, len(offsets) - 1))
        anchor_delta = top - offsets[anchor_index]
        changed = False
        width = self._virtual_width
        for index in range(start, end):
            item = self._virtual_items[index]
            widget = self._virtual_widgets.get(index)
            if widget is None:
                widget = self._build_item_widget(item)
                widget.setParent(self.message_container)
                self._virtual_widgets[index] = widget
                widget.show()
            widget.setFixedWidth(width)
            height = self._measure_item_widget(widget, width, item)
            if height != self._virtual_heights[index]:
                self._virtual_heights[index] = height
                if item.get("kind") == "msg":
                    self._virtual_height_cache[str(item.get("key") or "")] = height
                changed = True
            widget.setGeometry(self.VIRTUAL_MARGIN_X, offsets[index], width, height)
        self._visible_range = (start, end)
        if changed:
            self._recompute_virtual_offsets()
            self._apply_container_height()
            if self._pending_bottom:
                sb.setValue(sb.maximum())
            elif anchor_index < len(self._virtual_offsets):
                sb.setValue(max(0, int(self._virtual_offsets[anchor_index] + anchor_delta)))
            return True
        return False

    def _measure_item_widget(self, widget: QWidget, width: int, item: dict) -> int:
        widget.setFixedWidth(width)
        min_height = int(item.get("min_height") or 0)
        height = 0
        if widget.hasHeightForWidth():
            height = int(widget.heightForWidth(width))
        if height <= 0:
            height = int(widget.sizeHint().height())
        if height <= 0:
            height = self._estimate_item_height(item, width)
        return max(min_height, height)

    def _build_item_widget(self, item: dict) -> QWidget:
        kind = item.get("kind")
        if kind == "info":
            label = QLabel(str(item.get("text") or ""))
            label.setProperty("role", "muted")
            label.setAlignment(Qt.AlignCenter)
            label.setWordWrap(True)
            min_height = int(item.get("min_height") or 0)
            if min_height:
                label.setMinimumHeight(min_height)
            return label
        if kind == "day":
            label = QLabel(str(item.get("text") or ""))
            label.setProperty("role", "caption")
            label.setAlignment(Qt.AlignCenter)
            return label
        if kind == "more":
            wrap = QWidget()
            holder = QHBoxLayout(wrap)
            holder.setContentsMargins(0, 0, 0, 0)
            holder.setSpacing(0)
            more = QPushButton(
                f"加载更早消息（剩余 {int(item.get('remaining') or 0)} 条）"
            )
            more.setProperty("variant", "secondary")
            more.setCursor(Qt.PointingHandCursor)
            if item.get("loading") or self._older_loading:
                more.setText("正在加载更早消息…")
                more.setEnabled(False)
            else:
                more.clicked.connect(self._load_earlier)
            self._more_button = more
            holder.addStretch(1)
            holder.addWidget(more)
            holder.addStretch(1)
            return wrap
        index = int(item.get("idx") or 0)
        if 0 <= index < len(self._messages):
            me_uid = str((self._payload.get("me") or {}).get("uid") or "")
            return self._build_message_row(self._messages[index], me_uid)
        label = QLabel("消息不可用")
        label.setProperty("role", "muted")
        label.setAlignment(Qt.AlignCenter)
        return label

    def _load_earlier(self) -> None:
        if (self.msg_search.text().strip() or self._older_loading
                or self._msg_loading):
            return
        uid = self._selected_uid
        if not uid or self._msg_oldest_seq is None or self._msg_remaining <= 0:
            return
        self._older_loading = True
        self._older_token += 1
        token = self._older_token
        before_seq = self._msg_oldest_seq
        self._cancel_message_read()
        cancel_event = self._msg_cancel_event = threading.Event()
        if self._more_button is not None:
            self._more_button.setEnabled(False)
            self._more_button.setText("正在加载更早消息…")
        run_bg(
            lambda: chat_export.load_conversation_messages(
                self.platform, uid, limit=self.MSG_PAGE_SIZE, before_seq=before_seq,
                cancel_event=cancel_event,
            ),
            lambda result, err: self._page._older_messages_done(
                self.platform, token, uid, before_seq, result, err),
            owner=self._page,
        )

    def _is_self(self, message: dict, me_uid: str) -> bool:
        direction = message.get("direction")
        if direction == "outgoing":
            return True
        if direction == "incoming":
            return False
        return bool(me_uid and str(message.get("from") or "") == me_uid)

    def _build_message_row(self, message: dict, me_uid: str) -> QWidget:
        mine = self._is_self(message, me_uid)
        conv = self._current_conv()
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 2, 0, 0)
        row_layout.setSpacing(8)
        col_widget = QWidget()
        available_width = self._virtual_width if self._virtual_width > 100 else 760
        col_widget.setMaximumWidth(max(220, min(580, available_width - 52)))
        col_widget.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        col = QVBoxLayout(col_widget)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)
        avatar_label = QLabel()
        avatar_label.setFixedSize(36, 36)
        avatar_label.setAlignment(Qt.AlignCenter)
        avatar_label.setStyleSheet("background: transparent; border: none;")
        avatar_name = "我" if mine else str(
            message.get("fromName") or ((conv or {}).get("name") if conv else "") or "消息"
        )
        avatar_rel = self._message_avatar_rel(message, mine, conv)
        avatar_label.setPixmap(self._avatar_pixmap(avatar_rel, avatar_name, 36))

        sender = str(message.get("fromName") or "")
        recall = bool(message.get("recall"))
        pics = [p for p in (message.get("pics") or []) if isinstance(p, str) and p]
        audio = str(message.get("audio") or "")
        video = str(message.get("video") or "")
        text = str(message.get("text") or "")
        read_status = str(message.get("readStatus") or "").strip()
        if recall:
            text = "该消息已被撤回" + (f"：{text}" if text else "")
            read_status = ""
        if not text and not pics and not audio and not video and not read_status:
            text = "[非文本消息]"
        if sender and not mine:
            sender_label = QLabel(sender)
            sender_label.setProperty("role", "caption")
            sender_label.setAlignment(Qt.AlignLeft)
            col.addWidget(sender_label)

        bubble: QLabel | None = None
        if text or pics or audio or video:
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
            bubble.setMaximumWidth(540 if read_status else 560)
        status_label: QLabel | None = None
        if read_status:
            status_label = QLabel(read_status)
            status_label.setProperty("role", "caption")
            status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if bubble is not None or status_label is not None:
            bubble_row = QHBoxLayout()
            bubble_row.setContentsMargins(0, 0, 0, 0)
            bubble_row.setSpacing(6)
            if mine:
                if status_label is not None:
                    bubble_row.addWidget(status_label, 0, Qt.AlignBottom)
                if bubble is not None:
                    bubble_row.addWidget(bubble)
            else:
                if bubble is not None:
                    bubble_row.addWidget(bubble)
                if status_label is not None:
                    bubble_row.addWidget(status_label, 0, Qt.AlignBottom)
            col.addLayout(bubble_row)

        media_buttons: list[QPushButton] = []
        for index, pic in enumerate(pics[:6], 1):
            if self.platform == "douyin" and pic.startswith("stickers/"):
                media_buttons.append(self._sticker_button(pic))
            else:
                media_buttons.append(self._media_button(f"查看图片 {index}", pic))
        if len(pics) > 6:
            caption = QLabel(f"另有 {len(pics) - 6} 张图片，详见导出文件")
            caption.setProperty("role", "caption")
            col.addWidget(caption)
        if audio:
            if audio.startswith(("https://", "http://")):
                media_buttons.append(self._media_button("打开语音", audio))
            else:
                play_btn = QPushButton("播放语音")
                play_btn.setProperty("variant", "secondary")
                play_btn.setCursor(Qt.PointingHandCursor)
                play_btn.setToolTip("在页面内直接播放这段本地语音")
                play_btn.clicked.connect(
                    lambda _checked=False, v=audio, b=play_btn: self._toggle_voice(v, b)
                )
                media_buttons.append(play_btn)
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
            row_layout.addWidget(col_widget, 0, Qt.AlignTop)
            row_layout.addWidget(avatar_label, 0, Qt.AlignTop)
        else:
            row_layout.addWidget(avatar_label, 0, Qt.AlignTop)
            row_layout.addWidget(col_widget, 0, Qt.AlignTop)
            row_layout.addStretch(1)
        return row

    def _sticker_button(self, value: str) -> QPushButton:
        button = self._media_button("加载中…", value)
        button.setObjectName("chatSticker")
        button.setProperty("stickerPath", value)
        button.setAccessibleName("查看表情包")
        button.setFixedSize(116, 112)
        button.setIconSize(QSize(96, 96))
        button.setStyleSheet("QPushButton#chatSticker { padding: 4px; border: 1px solid palette(mid);"
                             " border-radius: 8px; background: palette(base); }"
                             "QPushButton#chatSticker:hover { border-color: palette(highlight); }")
        button.setEnabled(False)
        if value in self._sticker_icons:
            self._set_sticker_icon(button, self._sticker_icons[value])
        elif not self._sticker_loading:
            self._sticker_timer.start(30)
        return button

    @staticmethod
    def _set_sticker_icon(button: QPushButton, icon: QIcon) -> None:
        button.setText("预览不可用" if icon.isNull() else "")
        button.setToolTip("表情文件不存在或无法读取" if icon.isNull() else "查看表情包原图")
        button.setIcon(icon)
        button.setEnabled(not icon.isNull())

    def _load_sticker_preview(self) -> None:
        # Serialize decoding and pick from the live viewport on every pass.
        # Scrolling away discards queued work without retaining deleted rows.
        if self._sticker_loading or not self.isVisible():
            return
        buttons = self.message_container.findChildren(QPushButton, "chatSticker")
        pending = [b for b in buttons if b.property("stickerPath") not in self._sticker_icons]
        if not pending:
            return
        value = next((b for b in pending if not b.visibleRegion().isEmpty()), pending[0]).property("stickerPath")
        self._sticker_loading = True

        def loaded(raster, error):
            self._sticker_loading = False
            icon = QIcon()
            if raster and not error:
                image = QImage(raster["data"], raster["width"], raster["height"], raster["stride"],
                               QImage.Format_RGBA8888).copy()
                icon = QIcon(QPixmap.fromImage(image))
            if len(self._sticker_icons) >= 96:
                self._sticker_icons.pop(next(iter(self._sticker_icons)))
            self._sticker_icons[value] = icon
            for button in self.message_container.findChildren(QPushButton, "chatSticker"):
                if button.property("stickerPath") == value:
                    self._set_sticker_icon(button, icon)
            self._sticker_timer.start(0)

        run_bg(lambda: chat_export.sticker_preview(value), loaded, owner=self._page)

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

    def _ensure_voice_player(self):
        if self._voice_player is not None:
            return self._voice_player
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        except Exception:
            self._append_log("语音播放失败：当前环境不支持内置音频播放")
            return None
        player = QMediaPlayer(self)
        output = QAudioOutput(self)
        player.setAudioOutput(output)
        player.errorOccurred.connect(self._on_voice_error)
        player.mediaStatusChanged.connect(self._on_voice_status)
        self._voice_player = player
        self._voice_output = output
        return player

    def _toggle_voice(self, value: str, button: QPushButton) -> None:
        if self._voice_button is button and self._voice_target:
            self._stop_voice()
            return
        self._stop_voice()
        value = str(value or "").strip()
        if not value:
            return
        try:
            base = chat_export.export_dir(self.platform, create=False).resolve()
            target = (base / value).resolve()
            if base not in target.parents or not target.is_file():
                raise ValueError("missing")
        except Exception:
            self._append_log("语音文件不存在或路径无效，无法播放")
            return
        player = self._ensure_voice_player()
        if player is None:
            return
        self._voice_target = str(target)
        self._voice_button = button
        button.setText("停止播放")
        player.setSource(QUrl.fromLocalFile(str(target)))
        player.play()

    def _stop_voice(self) -> None:
        player = self._voice_player
        if player is not None:
            try:
                player.stop()
                player.setSource(QUrl())
            except RuntimeError:
                pass
        button = self._voice_button
        self._voice_button = None
        self._voice_target = ""
        if button is not None:
            try:
                button.setText("播放语音")
            except RuntimeError:
                pass

    def _release_voice_player(self) -> None:
        self._stop_voice()
        player = self._voice_player
        output = self._voice_output
        self._voice_player = None
        self._voice_output = None
        for obj in (player, output):
            if obj is not None:
                try:
                    obj.deleteLater()
                except RuntimeError:
                    pass

    def _on_voice_error(self, error, _error_string) -> None:
        if self._voice_button is None:
            return
        try:
            from PySide6.QtMultimedia import QMediaPlayer
            if error == QMediaPlayer.NoError:
                return
        except Exception:
            pass
        self._append_log("语音播放失败：当前环境无法播放该音频")
        self._stop_voice()

    def _on_voice_status(self, status) -> None:
        if self._voice_button is None:
            return
        try:
            from PySide6.QtMultimedia import QMediaPlayer
        except Exception:
            return
        if status == QMediaPlayer.EndOfMedia:
            self._stop_voice()
        elif status == QMediaPlayer.InvalidMedia:
            self._append_log("语音播放失败：当前环境无法播放该音频")
            self._stop_voice()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self.platform == "douyin":
            self._sticker_timer.start(30)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._sticker_timer.stop()
        self._stop_voice()
        super().hideEvent(event)

    def _schedule_message_filter(self) -> None:
        self._search_timer.start(180)

    # ---------- Actions ----------
    def _start_export(self) -> None:
        if self._busy:
            return
        mode = str(self.mode_combo.currentData() or "incremental")
        try:
            only_ids = chat_export.parse_only_ids_text(self.only_edit.text())
        except ChatExportError as exc:
            message = exc.public_message()
            self._append_log(f"导出失败：{message}")
            self._page.app.toast(message, "warning")
            return
        urls: list[str] = []
        if self.platform == "taobao" and self.urls_edit:
            urls = [part for part in self.urls_edit.text().replace("\n", " ").split() if part]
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
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self._append_log(f"开始导出 {self.platform_name} 聊天记录（{'全量' if mode == 'full' else '增量'}）")
        run_bg(
            lambda: chat_export.run_export(
                self.platform,
                mode=mode, urls=urls, only_ids=only_ids,
                max_dm=max_dm, max_group=max_group, max_messages=max_messages,
                log=lambda line: post_to_main(self._page._log_from_worker, self.platform, line),
                progress=lambda done, total, label: post_to_main(
                    self._page._progress_from_worker, self.platform, done, total, label),
                cancel_event=cancel_event,
            ),
            lambda result, err: self._page._export_done(self.platform, result, err),
            owner=self._page,
        )

    def _start_update_selected(self) -> None:
        if self._busy or not self._selected_uid:
            return
        conv = self._current_conv()
        if not conv:
            return
        uid = self._selected_uid
        name = str(conv.get("name") or uid)
        max_dm = self.max_dm_spin.value() if self.max_dm_spin else 100000
        max_group = self.max_group_spin.value() if self.max_group_spin else 3000
        max_messages = self.max_messages_spin.value() if self.max_messages_spin else 50000
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self._append_log(f"开始更新「{name}」聊天记录（仅此会话，增量）")
        run_bg(
            lambda: chat_export.update_conversation(
                self.platform, uid,
                max_dm=max_dm, max_group=max_group, max_messages=max_messages,
                log=lambda line: post_to_main(self._page._log_from_worker, self.platform, line),
                progress=lambda done, total, label: post_to_main(
                    self._page._progress_from_worker, self.platform, done, total, label),
                cancel_event=cancel_event,
            ),
            lambda result, err: self._page._update_done(self.platform, result, err),
            owner=self._page,
        )

    def _start_document(self) -> None:
        conv = self._current_conv()
        if self._busy or self._loading or not conv or not conv.get("count"):
            return
        uid = self._selected_uid
        dialog = ChatDocumentDialog(self, self.platform_name, conv)
        try:
            if dialog.exec() != QDialog.Accepted or self._busy or uid != self._selected_uid:
                return
            options = dialog.options()
        finally:
            dialog.deleteLater()
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self.progress_label.setText("进行中：读取本机会话")
        self._append_log(f"开始导出本机会话为 {options['file_format'].upper()}")
        platform = self.platform

        def worker():
            try:
                return chat_export.export_conversation_document(
                    platform, uid, **options, pdf_renderer=render_transcript_pdf,
                    progress=lambda done, total, label: post_to_main(
                        self._page._progress_from_worker, platform, done, total, label),
                    cancel_event=cancel_event,
                )
            except ChatExportError as exc:
                # run_bg converts uncaught exceptions to strings. Preserve the
                # cancellation code and only pass the public text to the UI.
                return {"error": exc.public_message(), "cancelled": exc.code == "cancelled"}

        run_bg(worker, self._finish_document, owner=self._page)

    def _finish_document(self, result, err) -> None:
        self._set_busy(False)
        if err or not result or result.get("error"):
            cancelled = bool(result and result.get("cancelled"))
            reason = (result or {}).get("error") or "请刷新记录后重试"
            self.progress_label.setText("已取消" if cancelled else "会话导出失败")
            self._append_log(reason)
            if not cancelled:
                self._page.app.toast("会话导出失败，请查看日志", "error")
            return
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.progress_label.setText(f"已完成：导出 {result['total']:,} 条消息")
        self._append_log(f"已将「{result['filename']}」保存到当前平台的导出目录")
        if "with_avatar" in result:
            count = result["with_avatar"]
            self._append_log(f"{count:,} 条消息已嵌入头像，{result['total'] - count:,} 条使用首字标记")
        if result["embedded"] or result["skipped"]:
            self._append_log(f"已嵌入 {result['embedded']:,} 张图片，{result['skipped']:,} 张仅保留文字标记")
        self._page.app.toast("会话已导出，点击「打开导出目录」查看", "success")

    def _start_localize_voices(self) -> None:
        if self._busy:
            return
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self._append_log("开始导出本机记录中的语音到本地")
        run_bg(
            lambda: chat_export.localize_voices(
                self.platform,
                log=lambda line: post_to_main(self._page._log_from_worker, self.platform, line),
                progress=lambda done, total, label: post_to_main(
                    self._page._progress_from_worker, self.platform, done, total, label),
                cancel_event=cancel_event,
            ),
            lambda result, err: self._finish_localize_voices(result, err),
            owner=self._page,
        )

    def _finish_localize_voices(self, result, err) -> None:
        self._set_busy(False)
        if err:
            if isinstance(err, ChatExportError):
                if err.code == "cancelled":
                    self.progress_label.setText("已取消")
                    self._append_log("导出语音已取消")
                    self._page.app.toast("导出语音已取消", "warning")
                    return
                message = err.public_message()
            else:
                message = str(err) or "导出语音失败"
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"导出语音失败：{message}")
            self._page.app.toast(f"导出语音失败：{message}", "error")
            return
        result = result if isinstance(result, dict) else {}
        total = int(result.get("total") or 0)
        downloaded = int(result.get("downloaded") or 0)
        failed = int(result.get("failed") or 0)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        if total == 0:
            self.progress_label.setText("已完成：语音均已保存在本地")
            self._append_log("本机记录中的语音均已保存在本地 voice 文件夹")
            self._page.app.toast("语音均已保存在本地", "success")
            return
        if failed:
            self.progress_label.setText(f"已完成：{downloaded} 条已保存，{failed} 条失败")
            self._append_log(
                f"语音导出完成：{downloaded} 条已保存到本地 voice 文件夹，"
                f"{failed} 条下载失败并保留在线链接")
            self._page.app.toast(
                f"语音导出完成：{downloaded} 条已保存，{failed} 条失败", "warning")
        else:
            self.progress_label.setText(f"已完成：{downloaded} 条语音已保存")
            self._append_log(f"语音导出完成：{downloaded} 条已保存到本地 voice 文件夹")
            self._page.app.toast(f"{downloaded} 条语音已保存到本地", "success")
        self.refresh_local_data(force=True)

    def _fetch_worker(self, cancel_event: threading.Event) -> dict:
        try:
            items = chat_export.fetch_conversations(
                self.platform,
                log=lambda line: post_to_main(self._page._log_from_worker, self.platform, line),
                progress=lambda done, total, label: post_to_main(
                    self._page._progress_from_worker, self.platform, done, total, label),
                cancel_event=cancel_event,
            )
            return {"ok": True, "items": items}
        except ChatExportError as exc:
            return {"ok": False, "code": exc.code, "message": exc.public_message()}
        except Exception:
            return {"ok": False, "code": "parse", "message": "读取会话列表失败，请稍后重试"}

    def _start_fetch(self) -> None:
        if self._busy:
            return
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._set_busy(True, cancellable=True)
        self.log_view.clear()
        self._append_log(f"开始抓取 {self.platform_name} 会话列表")
        self.progress_label.setText("进行中：读取会话列表")
        run_bg(
            lambda: self._fetch_worker(cancel_event),
            lambda result, err: self._page._conversations_fetched(self.platform, result, err),
            owner=self._page,
        )

    def _stop_export(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.stop_btn.setEnabled(False)
            self.progress_label.setText("进行中：正在停止")
            self._append_log("正在停止当前任务…")

    def _open_export_dir(self) -> None:
        try:
            directory = chat_export.export_dir(self.platform, create=True)
        except ChatExportError as exc:
            self._append_log(f"打开导出目录失败：{exc.public_message()}")
            self._page.app.toast("导出目录不可用", "error")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            self._append_log("无法打开导出目录")

    def _start_pin_selected(self) -> None:
        if self._busy or self._loading:
            return
        conv = self._current_conv()
        if not conv:
            return
        uid = self._selected_uid
        pinned = not bool(conv.get("pinned"))
        name = str(conv.get("name") or uid)
        self._set_busy(True, cancellable=False)
        self.progress_label.setText("进行中：保存会话置顶")
        run_bg(
            lambda: chat_export.set_conversation_pinned(self.platform, uid, pinned),
            lambda result, err: self._page._pin_done(
                self.platform, name, pinned, result, err),
            owner=self._page,
        )

    def _finish_pin(self, name: str, pinned: bool, result, err) -> None:
        self._set_busy(False)
        if err:
            if isinstance(err, ChatExportError):
                message = err.public_message()
            else:
                message = err if type(err) is str and err else "保存置顶失败，请重试"
            self.progress_label.setText(f"失败：{message}")
            self._page.app.toast(message, "error")
            return
        payload = result.get("payload") if isinstance(result, dict) else None
        if not isinstance(payload, dict) or not isinstance(payload.get("convs"), list):
            self.progress_label.setText("失败：置顶结果读取失败，请刷新记录后重试")
            self._page.app.toast("置顶结果读取失败，请刷新记录后重试", "error")
            return
        avatars = {str(conv.get("uid") or ""): conv.get("avatar")
                   for conv in self._conversations if conv.get("avatar")}
        self._conversations = [
            {**conv, "avatar": conv.get("avatar") or avatars.get(str(conv.get("uid") or ""), "")}
            for conv in payload["convs"] if isinstance(conv, dict)
        ]
        self._payload = {**payload, "convs": self._conversations}
        self._apply_conv_filter()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.progress_label.setText("已完成")
        action = "已置顶" if pinned else "已取消置顶"
        self._page.app.toast(f"{action}「{name}」", "success")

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
        self._deleting_name = name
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
        self._update_selection_actions()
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
            count = f" {done}" if done > 0 else ""
            self.progress_label.setText(f"进行中：{label or '处理中'}{count}")

    def _finish_fetch(self, result, err) -> None:
        self._set_busy(False)
        if err:
            message = err.public_message() if isinstance(err, ChatExportError) else (str(err) or "读取会话列表失败")
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"抓取会话失败：{message}")
            self._page.app.toast(f"抓取会话失败：{message}", "error")
            return
        result = result if isinstance(result, dict) else {}
        if not result.get("ok"):
            code = str(result.get("code") or "")
            message = str(result.get("message") or "读取会话列表失败")
            if code == "cancelled":
                self.progress_label.setText("已取消")
                self._append_log("抓取会话已取消")
                self._page.app.toast("抓取会话已取消", "warning")
            else:
                self.progress_label.setText(f"失败：{message}")
                self._append_log(f"抓取会话失败：{message}")
                self._page.app.toast(f"抓取会话失败：{message}", "error")
            return
        items = result.get("items") if isinstance(result.get("items"), list) else []
        if not items:
            message = "当前账号没有可选择的会话"
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"抓取会话失败：{message}")
            self._page.app.toast(f"抓取会话失败：{message}", "error")
            return
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.progress_label.setText("已完成")
        self._append_log(f"抓取完成：共 {len(items)} 个会话")
        selected_ids: list[str] = []
        try:
            selected_ids = chat_export.parse_only_ids_text(self.only_edit.text())
        except ChatExportError:
            selected_ids = []
        dialog = ConversationPickerDialog(self, self.platform_name, items, selected_ids)
        if dialog.exec() == QDialog.Accepted:
            chosen = dialog.selected_ids()
            self.only_edit.setText(", ".join(chosen))
            self._append_log(f"已回填 {len(chosen)} 个会话 ID")
            self.progress_label.setText(f"已完成：已选择 {len(chosen)} 个会话")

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

    def _finish_update(self, result, err) -> None:
        self._set_busy(False)
        if err:
            if isinstance(err, ChatExportError):
                if err.code == "cancelled":
                    self.progress_label.setText("已取消")
                    self._append_log("更新已取消")
                    self._page.app.toast("更新已取消", "warning")
                    return
                message = err.public_message()
            else:
                message = str(err) or "更新失败"
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"更新失败：{message}")
            self._page.app.toast(f"更新失败：{message}", "error")
            return
        result = result if isinstance(result, dict) else {}
        name = str(result.get("name") or "该会话")
        added = int(result.get("added") or 0)
        repaired = int(result.get("repaired") or 0)
        unresolved = int(result.get("unresolved") or 0)
        stickers_saved = int(result.get("stickers_saved") or 0)
        stickers_missing = int(result.get("stickers_missing") or 0)
        after = int(result.get("after") or 0)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        if added or repaired or unresolved or stickers_saved or stickers_missing:
            incomplete = unresolved or stickers_missing
            detail = "，".join(part for part in (
                f"新增 {added} 条" if added else "",
                f"补全 {repaired} 条历史消息" if repaired else "",
                f"补齐 {stickers_saved} 条表情图片" if stickers_saved else "",
                f"{stickers_missing} 条表情仍缺图" if stickers_missing else "",
                f"仍有 {unresolved} 条仅显示占位" if unresolved else "",
            ) if part)
            self.progress_label.setText("已完成" if incomplete else f"已完成：{detail}")
            self._append_log(f"「{name}」更新完成：{detail}，共 {after} 条")
            self._page.app.toast(f"「{name}」已更新，{detail}", "warning" if incomplete else "success")
        else:
            self.progress_label.setText("已完成：无新消息")
            self._append_log(f"「{name}」已是最新，共 {after} 条")
            self._page.app.toast(f"「{name}」已是最新", "success")
        self.refresh_local_data(force=True)

    def _finish_delete(self, result, err) -> None:
        name = self._deleting_name or "该会话"
        self._deleting_name = ""
        self._set_busy(False)
        if err:
            message = err.public_message() if isinstance(err, ChatExportError) else "删除失败"
            self.progress_label.setText(f"失败：{message}")
            self._append_log(f"删除失败：{message}")
            self._page.app.toast(f"删除失败：{message}", "error")
            return
        self.progress_label.setText("已完成")
        self._append_log(f"已从本机记录删除「{name}」")
        self._page.app.toast(f"已删除「{name}」的本机记录", "success")
        self.refresh_local_data(force=True)

    def has_active_tasks(self) -> bool:
        return bool(self._busy or self._loading or self._msg_loading or self._older_loading)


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

    def on_hide(self):
        for panel in self._panels.values():
            panel._stop_voice()

    def shutdown(self):
        for panel in self._panels.values():
            panel._cancel_message_read()
            if panel._cancel_event is not None:
                panel._cancel_event.set()
            panel._release_voice_player()

    def on_unload(self):
        for panel in self._panels.values():
            panel._cancel_message_read()
            panel._release_voice_player()
        super().on_unload()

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
            panel._update_selection_actions()
            message = err.public_message() if isinstance(err, ChatExportError) else "本地记录读取失败"
            panel._append_log(message)
            return
        panel._apply_panel_data(result if isinstance(result, dict) else {})

    def _messages_done(self, platform: str, token: int, uid: str, query: str,
                       result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._apply_messages(token, uid, query, result, err)

    def _older_messages_done(self, platform: str, token: int, uid: str,
                             before_seq: int, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._apply_older_messages(token, uid, before_seq, result, err)

    def _export_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_export(result, err)

    def _update_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_update(result, err)

    def _conversations_fetched(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_fetch(result, err)

    def _delete_done(self, platform: str, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_delete(result, err)

    def _pin_done(self, platform: str, name: str, pinned: bool, result, err) -> None:
        panel = self._panels.get(platform)
        if panel is not None:
            panel._finish_pin(name, pinned, result, err)

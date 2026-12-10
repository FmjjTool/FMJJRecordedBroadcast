# -*- coding: utf-8 -*-
"""直播总结页（模型接口 / 可选本地模型 / 本地规则）。

把直播转录 TXT / SRT 交给所选推理方式，按内置「封茗囧菌直播总结」规则
全文提取信息、生成终稿并做格式校验。

- 规则只读复用 `src/skills/fengming-livestream-summary/`，不在页面里另写一套；
- API Key 单独加密保存在 `config/livestream_summary.json`，与登录态存储隔离；
- 纯规则保底仍可用命令行 `toolbox.livestream_summary_rule`。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLayout, QLineEdit, QInputDialog, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QTabWidget,
    QVBoxLayout, QWidget,
)

from gui_qt import theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.local_llm_panel import LocalLlmOptionsWidget
from gui_qt.summary_conversation_panel import SummaryConversationPanel
from gui_qt.pages.base import BasePage
from gui_qt.toolbox_common import ToolSectionCard
from toolbox.config_manager import get_export_subdir
from toolbox.livestream_summary import config as ls_config
from toolbox.livestream_summary import conversations, pipeline, sources as transcript_sources
from toolbox.livestream_summary.client import CancelledError, is_local_base_url
from toolbox.livestream_summary.session import PreflightGate, client_session, fetch_models


class _ModelSettingsForm(QWidget):
    """Keep endpoint/model fields readable without rebuilding their editors."""

    def __init__(self, fields, parent=None):
        super().__init__(parent)
        self._fields = [(QLabel(label), editor) for label, editor in fields]
        self._wide = None
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(8)
        self._grid.setSizeConstraint(QLayout.SetMinimumSize)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        for label, editor in self._fields:
            label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            label.setBuddy(editor.focusProxy() or editor)
        self._reflow(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._reflow(event.size().width())

    def _reflow(self, width):
        wide = width >= 760
        if wide == self._wide:
            return
        self._wide = wide
        for label, editor in self._fields:
            self._grid.removeWidget(label)
            self._grid.removeWidget(editor)
        for column in range(4):
            self._grid.setColumnStretch(column, 0)
        for index, (label, editor) in enumerate(self._fields):
            row, column = (index // 2, (index % 2) * 2) if wide else (index, 0)
            self._grid.addWidget(label, row, column)
            self._grid.addWidget(editor, row, column + 1)
        self._grid.setColumnStretch(1, 1)
        if wide:
            self._grid.setColumnStretch(3, 2)
        self.updateGeometry()


class LivestreamSummaryPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._running = False
        self._history_running = False
        self._fetching_models = False
        self._models_cancel: threading.Event | None = None
        self._cancel: threading.Event | None = None
        self._local_refreshing = False
        self._preflight = PreflightGate()
        self._preflight_events = {}
        self._preflight_active = False
        self._source: Path | None = None
        self._source_group = None
        self._sources_loading = False
        self._sources_cancel: threading.Event | None = None
        self._sources_serial = 0
        self._sources_work_dir = ""
        self._source_scope = "scan"
        self._result_text = ""
        self._result_source: Path | None = None
        self._result_problems = []
        self._transfer_windows = []
        self._icons: list[tuple[QWidget, str, str]] = []
        self._task_id = 0
        self._task_started: float | None = None
        self._task_elapsed: float | None = None
        self._progress_action = ""
        self._last_percent = 0
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setObjectName("summaryElapsedTimer")
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_elapsed_status)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("livestreamSummarySections")
        self.tabs.setStyleSheet(
            "QTabWidget#livestreamSummarySections::pane { border: 0; }"
            "QTabWidget#livestreamSummarySections > QTabBar::tab {"
            "background: transparent; border: 0; border-bottom: 2px solid transparent; padding: 6px 12px; }"
            "QTabWidget#livestreamSummarySections > QTabBar::tab:selected {"
            "color: palette(link); border-bottom-color: palette(highlight); }")
        generation = QWidget()
        generation_layout = QVBoxLayout(generation)
        generation_layout.setContentsMargins(0, 12, 0, 0)
        generation_layout.setSpacing(12)
        # Scroll a short window instead of squeezing the form below its text height.
        generation_layout.setSizeConstraint(QLayout.SetMinimumSize)
        generation_layout.addWidget(self._build_toolbar())
        generation_layout.addLayout(self._build_body(), 1)
        self.generation_scroll = QScrollArea()
        self.generation_scroll.setWidgetResizable(True)
        self.generation_scroll.setFrameShape(QFrame.NoFrame)
        self.generation_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.generation_scroll.setWidget(generation)
        self.tabs.addTab(self.generation_scroll, "生成总结")
        self.history_panel = SummaryConversationPanel(
            self, self._history_settings, preflight=self._preflight,
            ready_provider=self._preflight_ready)
        self.history_panel.busyChanged.connect(self._history_busy_changed)
        self.tabs.addTab(self.history_panel, "历史会话")
        self.tabs.currentChanged.connect(self._tab_changed)
        root.addWidget(self.tabs, 1)
        self._load_settings()
        for signal in (self.base_url_edit.textChanged,
                       self.api_format_combo.currentIndexChanged,
                       self.model_combo.currentTextChanged,
                       self.api_key_edit.textChanged,
                       self.mode_combo.currentIndexChanged,
                       self.local_options.changed):
            signal.connect(self._invalidate_preflight)
        self._refresh_native_status()
        self._refresh_files()

    # ==================== 图标 ====================

    def _register_icon(self, widget, name: str, role: str = "button"):
        self._icons.append((widget, name, role))
        self._apply_icon(widget, name, role)

    def _apply_icon(self, widget, name: str, role: str):
        color = self._icon_color(role)
        if isinstance(widget, ToolSectionCard):
            widget.set_icon(name, color)
            return
        widget.setIcon(line_icon(name, color, 16))
        widget.setIconSize(QSize(16, 16))

    @staticmethod
    def _icon_color(role: str) -> str:
        pal = theme.current_palette()
        if role == "primary":
            return pal.color(QPalette.HighlightedText).name()
        if role == "danger":
            return pal.color(QPalette.BrightText).name()
        if role == "title":
            return pal.color(QPalette.Link).name()
        return pal.color(QPalette.ButtonText).name()

    def _refresh_icons(self):
        for widget, name, role in self._icons:
            self._apply_icon(widget, name, role)
        self._refresh_mode_icons()

    def _refresh_mode_icons(self):
        color = theme.current_palette().color(QPalette.Link).name()
        for index, name in ((0, "robot"), (1, "document"), (2, "chip")):
            self.mode_combo.setItemIcon(index, line_icon(name, color, 16))

    def on_theme_changed(self):
        self._refresh_icons()
        self.history_panel.on_theme_changed()

    def _tab_changed(self, index):
        if index == 1:
            self.history_panel.refresh()

    def _history_busy_changed(self, busy):
        self._history_running = bool(busy)
        self._sync_mode(refresh_key=False)

    def _history_settings(self):
        if self._running or self._fetching_models or self._sources_loading:
            self.app.toast("请等待当前总结或模型操作结束后再追问", "info")
            return None
        if not self._save_settings(quiet=True):
            return None
        settings = self._collect_settings()
        if settings.mode == "rule":
            self.app.toast(
                "本地规则模式不能追问，请在“生成总结”中选择模型接口或本地模型", "info")
            return None
        if not self._model_settings_ready(settings) or not self._require_preflight(settings):
            return None
        return settings

    @property
    def model_edit(self):
        # Qt may replace the editable combo's child while styles are repolished.
        # Resolve its current editor instead of retaining a deleted C++ child.
        return self.model_combo.lineEdit()

    # ==================== 界面搭建 ====================

    def _build_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setProperty("variant", "toolbar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        file_row = QHBoxLayout()
        file_row.setSpacing(6)
        self.file_combo = QComboBox()
        self.file_combo.setMinimumContentsLength(12)
        self.file_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.file_combo.currentIndexChanged.connect(self._on_file_selected)
        file_row.addWidget(self.file_combo, 1)
        scan_btn = self.scan_btn = QPushButton("刷新")
        scan_btn.setProperty("variant", "secondary")
        scan_btn.setToolTip("重新扫描工作文件夹，按日期合并转录；本批交接后刷新将切回扫描列表")
        scan_btn.clicked.connect(self._refresh_files)
        self._register_icon(scan_btn, "refresh")
        file_row.addWidget(scan_btn)
        self.date_label = QLabel("直播日期：未选择文件")
        self.date_label.setProperty("role", "caption")
        self.date_label.setMinimumWidth(190)
        file_row.addWidget(self.date_label)
        layout.addLayout(file_row)
        self.sources_view = QPlainTextEdit()
        self.sources_view.setReadOnly(True)
        self.sources_view.setFixedHeight(80)
        self.sources_view.setPlaceholderText("选择日期后显示按顺序参与总结的转录来源")
        self.sources_view.setVisible(False)
        layout.addWidget(self.sources_view)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.start_btn = QPushButton("开始总结")
        self.start_btn.setProperty("variant", "primary")
        self.start_btn.setToolTip("按当前模型设置读取完整转录，提取信息并生成终稿")
        self.start_btn.clicked.connect(self._start)
        self._register_icon(self.start_btn, "play", "primary")
        action_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setProperty("variant", "secondary")
        self.stop_btn.setToolTip("停止当前任务（已生成的中间结果不保存）")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop)
        self._register_icon(self.stop_btn, "stop")
        action_row.addWidget(self.stop_btn)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        self.progress.setFixedHeight(16)
        action_row.addWidget(self.progress, 1)

        self.status_label = QLabel("空闲")
        self.status_label.setProperty("role", "caption")
        self.status_label.setMinimumWidth(240)
        action_row.addWidget(self.status_label)
        layout.addLayout(action_row)
        return bar

    def _build_body(self) -> QVBoxLayout:
        body = QVBoxLayout()
        body.setSpacing(12)
        body.setContentsMargins(0, 0, 0, 0)

        settings_row = QVBoxLayout()
        settings_row.setSpacing(12)
        settings_row.addWidget(self._build_model_card())
        self.local_card = self._build_local_card()
        settings_row.addWidget(self.local_card)
        body.addLayout(settings_row)

        workspace = QHBoxLayout()
        workspace.setSpacing(12)
        workspace.addWidget(self._build_result_card(), 2)
        diagnostics = QVBoxLayout()
        diagnostics.setSpacing(12)
        diagnostics.addWidget(self._build_preflight_card(), 2)
        diagnostics.addWidget(self._build_log_card(), 1)
        workspace.addLayout(diagnostics, 1)
        body.addLayout(workspace, 1)
        return body

    def _build_local_card(self) -> ToolSectionCard:
        card = ToolSectionCard(
            "本地模型配置", "CPU / GPU 模块与模型请在全局设置的「运行环境与组件」中准备。", icon="chip")
        self._register_icon(card, "chip", "title")
        self.local_status = QLabel("未检测本地总结组件")
        self.local_status.setWordWrap(True)
        card.content_layout.addWidget(self.local_status)
        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        status_row.addStretch(1)
        self.local_detect_btn = QPushButton("刷新模型")
        self.local_detect_btn.setProperty("variant", "secondary")
        self.local_detect_btn.clicked.connect(self._refresh_native_status)
        self._register_icon(self.local_detect_btn, "refresh")
        status_row.addWidget(self.local_detect_btn)
        card.content_layout.addLayout(status_row)
        self.local_options = LocalLlmOptionsWidget()
        card.content_layout.addWidget(self.local_options)
        note = QLabel("线程数设为自动时由引擎选择；GPU 卸载层数只在 GPU 模块生效。模型准备完成后，在此选择并保存。")
        note.setWordWrap(True)
        note.setProperty("role", "caption")
        card.content_layout.addWidget(note)
        return card

    def _build_model_card(self) -> ToolSectionCard:
        card = ToolSectionCard(
            "总结方式", "选择模型接口、本地模型或本地规则保底；推理组件完全可选。", icon="compass")
        self._register_icon(card, "compass", "title")
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("大模型总结（兼容接口）", "ai")
        self.mode_combo.addItem("本地规则保底（不联网、不用 Key）", "rule")
        self.mode_combo.addItem("本地模型（CPU / GPU）", "local")
        self.mode_combo.setMinimumContentsLength(8)
        self.mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mode_combo.setMinimumWidth(280)
        self.mode_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.mode_combo.setFocusPolicy(Qt.StrongFocus)
        self.mode_combo.currentIndexChanged.connect(self._sync_mode)
        self._refresh_mode_icons()
        self.model_box = QWidget()
        box = QVBoxLayout(self.model_box)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        self.model_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

        self.base_url_edit = QLineEdit()
        self.base_url_edit.setPlaceholderText(ls_config.DEFAULT_BASE_URL)
        self.base_url_edit.textEdited.connect(self._clear_model_choices)

        self.api_format_combo = QComboBox()
        for value, label in ls_config.API_FORMATS.items():
            self.api_format_combo.addItem(label, value)
        self.api_format_combo.setMinimumContentsLength(8)
        self.api_format_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.api_format_combo.setMinimumWidth(160)
        self.api_format_combo.setFocusPolicy(Qt.StrongFocus)
        self.api_format_combo.currentIndexChanged.connect(self._sync_api_format)

        key_field = QWidget()
        key_row = QHBoxLayout(key_field)
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.setSpacing(8)
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        key_row.addWidget(self.api_key_edit, 1)
        self.clear_key_btn = QPushButton("清除")
        self.clear_key_btn.setProperty("variant", "ghost")
        self.clear_key_btn.setToolTip("删除本机保存的 API Key")
        self.clear_key_btn.clicked.connect(self._clear_api_key)
        key_row.addWidget(self.clear_key_btn)
        key_field.setFocusProxy(self.api_key_edit)

        self.model_combo = QComboBox()
        self.model_combo.setObjectName("summaryModelCombo")
        self.model_combo.setEditable(True)
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.model_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.model_combo.setStyleSheet(
            "QComboBox#summaryModelCombo QLineEdit {"
            " border: 0; padding: 0; background: transparent; }")
        self.model_combo.setInsertPolicy(QComboBox.NoInsert)
        self.model_combo.setMaxVisibleItems(15)
        self.model_combo.setMinimumContentsLength(12)
        self.model_combo.setToolTip("获取后可下拉选择；也可输入关键词筛选或手动填写")
        completer = self.model_combo.completer()
        completer.setFilterMode(Qt.MatchContains)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.model_edit.setPlaceholderText("服务商或已运行的本地服务提供的模型名称")
        model_field = QWidget()
        model_row = QHBoxLayout(model_field)
        model_row.setContentsMargins(0, 0, 0, 0)
        model_row.setSpacing(8)
        model_row.addWidget(self.model_combo, 1)
        self.fetch_models_btn = QPushButton("获取模型")
        self.fetch_models_btn.setProperty("variant", "secondary")
        self.fetch_models_btn.setToolTip("读取当前接口提供的模型列表")
        self.fetch_models_btn.clicked.connect(self._fetch_model_list)
        model_row.addWidget(self.fetch_models_btn)
        model_field.setFocusProxy(self.model_combo)
        self.model_form = _ModelSettingsForm([
            ("接口格式", self.api_format_combo),
            ("接口地址", self.base_url_edit),
            ("API Key", key_field),
            ("模型名称", model_field),
        ])
        box.addWidget(self.model_form)
        self.model_list_status = QLabel("点击“获取模型”查看可用模型，也可手动输入。")
        self.model_list_status.setProperty("role", "caption")
        self.model_list_status.setWordWrap(True)
        box.addWidget(self.model_list_status)

        local_hint = QLabel("也可连接 OpenAI 兼容接口或本地 Ollama / LM Studio；本机地址可以不填 Key。")
        local_hint.setProperty("role", "caption")
        local_hint.setWordWrap(True)
        self.key_status = QLabel("")
        self.key_status.setProperty("role", "caption")
        self.key_status.setWordWrap(True)
        notes = QHBoxLayout()
        notes.setSpacing(12)
        notes.addWidget(local_hint, 1)
        notes.addWidget(self.key_status, 1)
        box.addLayout(notes)
        card.content_layout.addWidget(self.model_box)

        options_row = QHBoxLayout()
        options_row.setSpacing(8)
        options_row.addWidget(self.mode_combo, 1)
        self.test_btn = QPushButton("测试连接")
        self.test_btn.setProperty("variant", "secondary")
        self.test_btn.setToolTip("本地模式将加载所选模型并执行一次短测试")
        self.test_btn.clicked.connect(self._test_connection)
        self._register_icon(self.test_btn, "pulse")
        options_row.addWidget(self.test_btn)
        self.preflight_btn = QPushButton("逐层预检")
        self.preflight_btn.setProperty("variant", "secondary")
        self.preflight_btn.setToolTip("使用合成消息逐层验证；全部通过后才能总结或追问，会产生模型请求")
        self.preflight_btn.clicked.connect(self._run_preflight)
        self._register_icon(self.preflight_btn, "check")
        options_row.addWidget(self.preflight_btn)
        self.save_btn = QPushButton("保存设置")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.clicked.connect(self._save_settings)
        self._register_icon(self.save_btn, "save", "primary")
        options_row.addWidget(self.save_btn)
        card.content_layout.addLayout(options_row)
        return card

    def _build_result_card(self) -> ToolSectionCard:
        card = ToolSectionCard(
            "总结结果", "纯文本；校验未通过时会在日志里列出具体问题。", icon="edit")
        self._register_icon(card, "edit", "title")
        self.result_view = QPlainTextEdit()
        self.result_view.setMinimumHeight(108)
        self.result_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.result_view.setReadOnly(True)
        self.result_view.setPlaceholderText("生成的总结会显示在这里")
        card.content_layout.addWidget(self.result_view, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.copy_btn = QPushButton("复制结果")
        self.copy_btn.setProperty("variant", "secondary")
        self.copy_btn.setToolTip("把完整总结复制到剪贴板")
        self.copy_btn.clicked.connect(self._copy_result)
        self._register_icon(self.copy_btn, "copy")
        row.addWidget(self.copy_btn)

        self.export_btn = QPushButton("另存为")
        self.export_btn.setProperty("variant", "secondary")
        self.export_btn.setToolTip("把总结另存为 TXT")
        self.export_btn.clicked.connect(self._export_result)
        self._register_icon(self.export_btn, "download")
        row.addWidget(self.export_btn)
        self.transfer_btn = QPushButton("转发腾讯文档…")
        self.transfer_btn.setProperty("variant", "secondary")
        self.transfer_btn.setToolTip("选择直播记录，预览并确认写入 AI 摘要")
        self.transfer_btn.setEnabled(False)
        self.transfer_btn.clicked.connect(self._transfer_result)
        self._register_icon(self.transfer_btn, "upload")
        row.addWidget(self.transfer_btn)
        row.addStretch(1)
        self.result_stats = QLabel("")
        self.result_stats.setProperty("role", "caption")
        row.addWidget(self.result_stats)
        card.content_layout.addLayout(row)
        return card

    def _build_preflight_card(self) -> ToolSectionCard:
        card = ToolSectionCard("测试消息", "", icon="pulse")
        self._register_icon(card, "pulse", "title")
        self.preflight_status = QLabel("未开始：请先完成逐层预检，再使用模型总结或追问。")
        self.preflight_status.setWordWrap(True)
        card.content_layout.addWidget(self.preflight_status)
        self.preflight_view = QPlainTextEdit()
        self.preflight_view.setObjectName("summaryPreflightMessages")
        self.preflight_view.setReadOnly(True)
        self.preflight_view.setMinimumHeight(144)
        self.preflight_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.preflight_view.setPlaceholderText("点击“逐层预检”后显示各阶段测试消息；无需选择转录。")
        self.preflight_view.setMaximumBlockCount(80)
        card.content_layout.addWidget(self.preflight_view, 1)
        sample_label = QLabel("测试样例（合成内容，不保存）")
        sample_label.setProperty("role", "caption")
        card.content_layout.addWidget(sample_label)
        self.preflight_sample = QPlainTextEdit()
        self.preflight_sample.setReadOnly(True)
        self.preflight_sample.setMinimumHeight(108)
        self.preflight_sample.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.preflight_sample.setPlaceholderText("全部测试通过后，仅在这里显示一个样例，不混入正式总结。")
        card.content_layout.addWidget(self.preflight_sample, 1)
        return card

    def _build_log_card(self) -> ToolSectionCard:
        card = ToolSectionCard(
            "运行日志", "记录全文提取、资料核对、校验与保存结果。", icon="clipboard")
        self._register_icon(card, "clipboard", "title")
        self.log_view = QPlainTextEdit()
        self.log_view.setMinimumHeight(108)
        self.log_view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setPlaceholderText("开始总结后，这里会显示全文提取与校验过程")
        self.log_view.setStyleSheet(
            'QPlainTextEdit { font-family: Consolas, "Cascadia Mono", monospace;'
            " font-size: 11px; background: palette(base); color: palette(text);"
            " border: 1px solid palette(shadow); border-radius: 8px; padding: 6px; }")
        card.content_layout.addWidget(self.log_view, 1)
        return card

    # ==================== 本地模型状态（只读） ====================

    def _refresh_native_status(self):
        if self._local_refreshing or self._running:
            return
        self._local_refreshing = True
        self.local_detect_btn.setEnabled(False)

        def work():
            from toolbox.livestream_summary import optional_runtime
            return optional_runtime.status()

        def done(snapshot, error):
            self._local_refreshing = False
            self.local_detect_btn.setEnabled(not self._running and not self._history_running)
            if error:
                self.local_status.setText("检测本地总结组件失败，请刷新后重试。")
                return
            snapshot = snapshot or {}
            self.local_options.set_status(snapshot)
            installed = [str(item.get("label") or item["id"])
                         for item in snapshot.get("runtimes", ()) if item.get("installed")]
            if not snapshot.get("supported"):
                message = str(snapshot.get("note") or "本地推理模块仅支持 Windows x64。")
            else:
                message = ("已安装模块：" + " / ".join(installed) if installed
                           else "尚未安装推理模块，请在全局设置准备 CPU 或 GPU 模块。")
                message += f" · {len(snapshot.get('models', ()))} 个模型"
            self.local_status.setText(message)

        run_bg(work, done, owner=self)

    # ==================== 设置 ====================

    def _load_settings(self):
        settings = ls_config.load_settings()
        self.base_url_edit.setText(settings.base_url)
        self._api_format = settings.api_format
        format_index = self.api_format_combo.findData(settings.api_format)
        self.api_format_combo.blockSignals(True)
        self.api_format_combo.setCurrentIndex(max(0, format_index))
        self.api_format_combo.blockSignals(False)
        self._sync_api_format(update_default=False)
        self.model_edit.setText(settings.model)
        self.local_options.set_values(settings.local)
        index = self.mode_combo.findData(settings.mode)
        self.mode_combo.setCurrentIndex(max(0, index))
        self._refresh_key_status()
        self._sync_mode()

    def _sync_api_format(self, *_args, update_default: bool = True):
        api_format = self.api_format_combo.currentData() or \
            ls_config.API_FORMAT_CHAT_COMPLETIONS
        previous_default = ls_config.DEFAULT_BASE_URLS.get(
            getattr(self, "_api_format", api_format), ls_config.DEFAULT_BASE_URL)
        next_default = ls_config.DEFAULT_BASE_URLS.get(
            api_format, ls_config.DEFAULT_BASE_URL)
        current_base = self.base_url_edit.text().strip().rstrip("/")
        current_base_root = current_base.lower()
        if current_base_root.endswith("/chat/completions"):
            current_base_root = current_base_root[:-len("/chat/completions")]
        elif current_base_root.endswith("/responses"):
            current_base_root = current_base_root[:-len("/responses")]
        elif current_base_root.endswith("/v1/messages"):
            current_base_root = current_base_root[:-len("/v1/messages")]
        elif current_base_root.endswith("/messages"):
            current_base_root = current_base_root[:-len("/messages")]
        default_roots = {
            default.rstrip("/").lower(): default
            for default in ls_config.DEFAULT_BASE_URLS.values()}
        is_default_endpoint = (
            current_base_root in default_roots and
            current_base_root == previous_default.rstrip("/").lower())
        if update_default and (
                current_base == previous_default.rstrip("/") or is_default_endpoint):
            self.base_url_edit.setText(next_default)
        self.base_url_edit.setPlaceholderText(next_default)
        self.api_format_combo.setToolTip(
            ls_config.API_FORMATS.get(api_format, "模型接口格式"))
        self._api_format = api_format
        if update_default:
            self._clear_model_choices()

    def _clear_model_choices(self, *_args):
        if not hasattr(self, "model_combo"):
            return
        current = self.model_edit.text()
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        self.model_edit.setText(current)
        self.model_combo.blockSignals(False)
        self.model_list_status.setText("接口地址或格式已更改，请重新获取模型列表。")

    def _fetch_model_list(self):
        if self._fetching_models:
            self._cancel_model_fetch()
            return
        if self._running or self._history_running or self._sources_loading:
            return
        settings = self._collect_settings()
        if settings.mode != "ai":
            return
        typed_key = self.api_key_edit.text().strip()
        if (not typed_key and not ls_config.has_api_key()
                and not is_local_base_url(settings.base_url)):
            self.app.toast("请先填写或保存模型接口的 API Key", "warning")
            return
        self._fetching_models = True
        cancel_event = threading.Event()
        self._models_cancel = cancel_event
        self.model_list_status.setText("正在获取模型列表…")
        self._sync_mode(refresh_key=False)

        def work():
            return fetch_models(
                settings.base_url, settings.api_format, typed_key,
                cancel=cancel_event)

        def done(result, err):
            self._fetching_models = False
            self._models_cancel = None
            self._sync_mode(refresh_key=False)
            if cancel_event.is_set() or isinstance(err, CancelledError):
                self.model_list_status.setText("已取消获取模型列表。")
                return
            if err:
                self.model_list_status.setText(f"获取失败：{str(err)[:180]}")
                return
            current = self.model_edit.text()
            models = list(result.get("models") or [])
            self.model_combo.blockSignals(True)
            self.model_combo.clear()
            for model in models:
                self.model_combo.addItem(model, model)
            self.model_edit.setText(current)
            self.model_combo.blockSignals(False)
            if not models:
                self.model_list_status.setText(
                    "接口未返回模型 ID；仍可手动输入模型名称。")
            else:
                suffix = "（当前列表可能不完整）" if result.get("truncated") else ""
                self.model_list_status.setText(
                    f"已获取 {len(models)} 个模型，可下拉选择或输入关键词筛选。{suffix}")

        run_bg(work, done, owner=self)

    def _cancel_model_fetch(self):
        cancel_event = self._models_cancel
        if cancel_event is None or cancel_event.is_set():
            return
        cancel_event.set()
        self.fetch_models_btn.setText("正在取消…")
        self.fetch_models_btn.setEnabled(False)
        self.model_list_status.setText("正在取消模型列表获取…")

    def _sync_mode(self, *_args, refresh_key: bool = True):
        mode = self.mode_combo.currentData()
        busy = self._running or self._history_running or self._sources_loading
        self.file_combo.setEnabled(not busy and not self._sources_loading)
        self.scan_btn.setEnabled(not busy and not self._sources_loading)
        self.transfer_btn.setEnabled(
            bool(self._result_text) and not self._result_problems and not busy)
        ai = mode == "ai"
        self.model_box.setVisible(ai)
        self.model_box.setEnabled(ai and not busy)
        model_inputs_enabled = ai and not busy and not self._fetching_models
        for widget in (
                self.base_url_edit, self.api_format_combo, self.api_key_edit,
                self.clear_key_btn, self.model_combo):
            widget.setEnabled(model_inputs_enabled)
        canceling_models = bool(
            self._models_cancel is not None and self._models_cancel.is_set())
        self.fetch_models_btn.setText(
            "正在取消…" if canceling_models else
            "取消获取" if self._fetching_models else "获取模型")
        self.fetch_models_btn.setEnabled(ai and not busy and not canceling_models)
        if ai and refresh_key:
            self._refresh_key_status()
        if hasattr(self, "local_card"):
            self.local_card.setVisible(mode == "local")
            self.local_options.setEnabled(mode == "local" and not busy)
        self.mode_combo.setEnabled(not busy and not self._fetching_models)
        self.save_btn.setEnabled(not busy and not self._fetching_models)
        self.test_btn.setEnabled(
            mode != "rule" and not busy and not self._fetching_models)
        self.preflight_btn.setEnabled(
            mode != "rule" and not busy and not self._fetching_models)
        ready = mode == "rule" or self._preflight_ready()
        self.start_btn.setEnabled(
            self._source_group is not None and not self._sources_loading
            and not busy and not self._fetching_models and ready)
        self.start_btn.setToolTip(
            "按当前模型设置读取完整转录，提取信息并生成终稿" if ready else
            "当前模型配置尚未通过逐层预检，请先点击“逐层预检”")
        if self._sources_loading:
            self.stop_btn.setEnabled(
                self._sources_cancel is not None and not self._sources_cancel.is_set())
        elif not self._running:
            self.stop_btn.setEnabled(False)
        if hasattr(self, "local_detect_btn"):
            self.local_detect_btn.setEnabled(not busy and not self._local_refreshing)
        if hasattr(self, "history_panel"):
            self.history_panel.set_external_busy(
                self._running or self._fetching_models or self._sources_loading)

    def _refresh_key_status(self):
        if self.mode_combo.currentData() != "ai":
            return
        if ls_config.has_api_key():
            self.api_key_edit.setPlaceholderText("已保存；留空表示不修改")
            self.key_status.setText("API Key：已保存（本机加密，与登录态存储隔离）")
        elif is_local_base_url(self.base_url_edit.text()):
            self.api_key_edit.setPlaceholderText("本机模型可不填")
            self.key_status.setText("API Key：本机地址可不填")
        else:
            self.api_key_edit.setPlaceholderText("粘贴 API Key")
            self.key_status.setText("API Key：未保存")

    @staticmethod
    def _default_output_dir() -> str:
        """输出固定跟随全局统一导出目录。"""
        return str(get_export_subdir("livestream_summary"))

    def _collect_settings(self) -> ls_config.Settings:
        current = ls_config.load_settings()
        mode = self.mode_combo.currentData() or "ai"
        return ls_config.Settings(
            base_url=(self.base_url_edit.text().strip() or ls_config.DEFAULT_BASE_URL)
            if mode == "ai" else current.base_url,
            api_format=self.api_format_combo.currentData() if mode == "ai"
            else current.api_format,
            model=self.model_edit.text().strip() if mode == "ai" else current.model,
            chunk_chars=current.chunk_chars, output_dir="", mode=mode,
            local=self.local_options.values() if mode == "local" else current.local,
        )

    def _save_settings(self, quiet: bool = False) -> bool:
        try:
            settings = self._collect_settings()
        except ValueError as error:
            self.app.toast(str(error), "warning")
            return False
        typed_key = self.api_key_edit.text().strip() if settings.mode == "ai" else ""
        if typed_key:
            try:
                ls_config.save_api_key(typed_key)
            except (OSError, ls_config.EncryptionError):
                message = "设置保存失败：加密或写入不可用，请检查后重试"
                self._append_log(message)
                self.app.toast(message, "error")
                return False
        try:
            ls_config.save_settings(settings)
        except Exception:
            # Key and ordinary settings are separate stores. Do not roll back a
            # successfully saved key, or discard the user's input on partial failure.
            message = "设置保存失败：普通设置未确认保存，请检查后重试"
            if typed_key:
                message += "；API Key 已保存，输入仍保留"
            self._append_log(message)
            self.app.toast(message, "error")
            return False
        if typed_key:
            self.api_key_edit.clear()
        self._refresh_key_status()
        if not quiet:
            self.app.toast("直播总结设置已保存", "success")
        return True

    def _clear_api_key(self):
        if QMessageBox.question(
                self, "清除 API Key",
                "删除本机保存的直播总结 API Key？\n\n"
                "只删除该功能的 Key，不影响其他登录信息。"
        ) != QMessageBox.Yes:
            return
        try:
            ls_config.save_api_key("")
        except OSError:
            self.app.toast(
                "清除失败：存储不可用或已有数据异常，请检查后重试", "error")
            return
        self._refresh_key_status()
        self.app.toast("已清除 API Key", "info")

    # ==================== 测试消息与使用门禁 ====================

    def _invalidate_preflight(self, *_args):
        self._preflight.invalidate()
        self.preflight_sample.clear()
        if self._preflight_active and self._cancel is not None:
            self._cancel.set()
            self.preflight_status.setText("模型配置已变化，正在停止预检；请按新配置重新测试。")
        else:
            self.preflight_status.setText("模型配置已变化：请重新完成逐层预检后使用。")
        self._sync_mode(refresh_key=False)

    def _preflight_ready(self) -> bool:
        # Never grant for an unsaved replacement key, even if the old key passed.
        if self.mode_combo.currentData() == "ai" and self.api_key_edit.text().strip():
            return False
        try:
            settings = self._collect_settings()
            return settings.mode != "rule" and self._preflight.is_ready(settings)
        except Exception:
            self._preflight.invalidate()
            return False

    def _require_preflight(self, settings) -> bool:
        if settings.mode == "rule":
            return True
        try:
            self._preflight.require(settings)
        except pipeline.PreflightError as error:
            self.preflight_sample.clear()
            self.preflight_status.setText(str(error))
            self.app.toast(str(error), "warning")
            self._sync_mode(refresh_key=False)
            return False
        return True

    def _render_preflight_events(self):
        states = {"running": "进行中", "passed": "已完成",
                  "failed": "失败", "cancelled": "已取消"}
        lines = []
        for index, (stage, title) in enumerate(pipeline.PREFLIGHT_STAGES, 1):
            event = self._preflight_events.get(stage)
            state = states[event.status] if event else "未开始"
            message = " · " + event.message if event else ""
            lines.append(f"{index}. {title} · {state}{message}")
        self.preflight_view.setPlainText("\n".join(lines))

    def _on_preflight_event(self, event, task_id):
        if (task_id != self._task_id or not self._running
                or not self._preflight_active):
            return
        if self._cancel is not None and self._cancel.is_set() and event.status != "cancelled":
            return
        self._preflight_events[event.stage] = event
        self._render_preflight_events()
        completed = sum(item.status == "passed" for item in self._preflight_events.values())
        # Discrete completed stages only; model token progress remains unknown.
        self._last_percent = min(99, completed * 100 // len(pipeline.PREFLIGHT_STAGES))
        self.progress.setRange(0, 100)
        self.progress.setValue(self._last_percent)
        self.progress.setTextVisible(True)
        self._set_task_status("逐层预检 · " + event.title)
        self.preflight_status.setText(
            f"逐层预检进行中 · 已完成 {completed}/{len(pipeline.PREFLIGHT_STAGES)}")

    def _run_preflight(self):
        if (self._running or self._history_running or self._fetching_models
                or self._sources_loading):
            return
        if not self._save_settings(quiet=True):
            return
        settings = self._collect_settings()
        if settings.mode == "rule" or not self._model_settings_ready(settings):
            return
        self._preflight.invalidate()
        self._preflight_events.clear()
        self.preflight_sample.clear()
        self._render_preflight_events()
        self._preflight_active = True
        task_id, cancel = self._begin_task("逐层预检 · 模型连接")
        self.preflight_status.setText("逐层预检进行中：仅使用合成材料，不读取用户转录。")
        self._append_log("开始逐层预检：合成消息，不保存历史会话或导出；会产生模型请求")

        def work():
            return self._preflight.run(
                settings, cancel=cancel,
                progress=lambda event: post_to_main(self._on_preflight_event, event, task_id))

        def done(result, error):
            if task_id != self._task_id or not self._running:
                return
            cancelled = cancel.is_set() or isinstance(error, CancelledError)
            ready = not error and not cancelled and self._preflight_ready()
            if ready:
                self._preflight_events = {event.stage: event for event in result.events}
                self.preflight_sample.setPlainText(result.sample)
                self._last_percent = 100
                message = (f"已完成：全部 {len(pipeline.PREFLIGHT_STAGES)} 个阶段通过"
                           f" · {result.requests} 次请求 · 已解锁当前模型配置")
            else:
                self._preflight.invalidate()
                self.preflight_sample.clear()
                message = ("已取消，尚未放行正式使用" if cancelled else
                           str(error) if isinstance(error, pipeline.PreflightError) else
                           "预检未完成，请检查模型配置后重新预检")
                active = next((stage for stage, _title in reversed(pipeline.PREFLIGHT_STAGES)
                               if stage in self._preflight_events), "connection")
                self._preflight_events[active] = pipeline.PreflightEvent(
                    active, dict(pipeline.PREFLIGHT_STAGES)[active],
                    "cancelled" if cancelled else "failed", message)
                completed = sum(item.status == "passed" for item in self._preflight_events.values())
                message += f"（完成 {completed}/{len(pipeline.PREFLIGHT_STAGES)}）"
            self._render_preflight_events()
            self._preflight_active = False
            self.preflight_status.setText(message)
            self._end_task(task_id)
            self._set_task_status("逐层预检已完成" if ready else "逐层预检已取消" if cancelled else "逐层预检失败")
            self._append_log(message)
            self.app.toast(
                "逐层预检已完成，可以开始总结或追问" if ready else message,
                "success" if ready else "info" if cancelled else "error")

        run_bg(work, done, owner=self)

    # ==================== 文件 ====================

    def open_transcripts(self, paths, auto_start: bool = True) -> bool:
        """精确交接本批路径；同日合并，跨日期由用户选择一组。"""
        if self._running or self._history_running or self._fetching_models:
            self.app.toast("直播总结正在进行中，请结束当前任务后再交接", "warning")
            return False
        work = str(getattr(self.app, "work_dir", "") or "").strip()
        if not work:
            self.app.toast("未设置工作文件夹，无法交接转录", "warning")
            return False
        self._load_source_groups(work, paths=tuple(paths), auto_start=auto_start)
        return True

    def _refresh_files(self, *_args, preserve_handoff: bool = False):
        """后台读取共享 L3 的日期组，不在页面实现分组与去重。"""
        if self._running or self._history_running or self._fetching_models:
            return
        root_text = getattr(self.app, "work_dir", "") or ""
        if (preserve_handoff and self._source_scope == "handoff"
                and self._sources_work_dir == root_text):
            return
        if self._sources_loading:
            return
        self._load_source_groups(root_text)

    def _load_source_groups(self, work: str, *, paths=None, auto_start=False):
        if self._sources_cancel is not None:
            self._sources_cancel.set()
        cancel = threading.Event()
        self._sources_cancel = cancel
        self._sources_serial += 1
        serial = self._sources_serial
        previous = self._source_group.key if self._source_group else ""
        self._sources_loading = True
        self._sync_mode(refresh_key=False)
        self.date_label.setText("直播日期：读取来源中…")

        def load():
            if not work:
                return []
            if paths is not None:
                return transcript_sources.group_sources(work, paths, cancel=cancel)
            return transcript_sources.discover_groups(work, cancel=cancel)

        def done(groups, error):
            if serial != self._sources_serial:
                return
            self._sources_loading = False
            self._sources_cancel = None
            if cancel.is_set() or isinstance(error, CancelledError):
                self.date_label.setText("直播日期：已取消来源读取")
                self._append_log("已取消来源读取，未开始总结")
                self._sync_mode(refresh_key=False)
                return
            if work != (getattr(self.app, "work_dir", "") or ""):
                self._replace_source_groups([], "工作文件夹已变化，请刷新转录列表")
                return
            self._sources_work_dir = work
            self._source_scope = "handoff" if paths is not None else "scan"
            if error:
                self._replace_source_groups([], "转录来源不可用，请核对文件后刷新")
                self._append_log(f"读取转录来源失败：{error}")
                self.app.toast(f"读取转录来源失败：{error}", "warning")
                return
            groups = list(groups or [])
            self._replace_source_groups(
                groups, ("未设置工作文件夹，请到全局设置里选择录播目录" if not work
                         else "工作文件夹内没有可用的转录（TXT / SRT）"), previous)
            if paths is None or not groups:
                return
            self.tabs.setCurrentIndex(0)
            if len(groups) > 1:
                labels = [group.label for group in groups]
                label, accepted = QInputDialog.getItem(
                    self, "选择直播日期",
                    "本批包含多个日期或未识别日期的转录，选择一组；同日文件将完整合并：",
                    labels, 0, False)
                if (serial != self._sources_serial
                        or work != (getattr(self.app, "work_dir", "") or "")):
                    return
                if not accepted:
                    self._append_log("已取消自动总结；本批日期组保留，可在下拉列表选择")
                    return
                self.file_combo.setCurrentIndex(labels.index(label))
            if auto_start:
                if self.mode_combo.currentData() == "rule":
                    self.app.toast("转录已交接，请选择模型接口或本地模型后开始总结", "warning")
                else:
                    self._start()

        run_bg(load, done, owner=self)

    def _replace_source_groups(self, groups, empty_message: str, previous: str = ""):
        self.file_combo.blockSignals(True)
        self.file_combo.clear()
        if not groups:
            self.file_combo.addItem(empty_message, None)
        else:
            for group in groups:
                self.file_combo.addItem(group.label, group)
        index = next((index for index, group in enumerate(groups)
                      if group.key == previous), 0)
        self.file_combo.setCurrentIndex(index)
        self.file_combo.blockSignals(False)
        self._on_file_selected()
        self._sync_mode(refresh_key=False)

    def _on_file_selected(self, *_args):
        group = self.file_combo.currentData()
        changed = group != self._source_group
        self._source_group = group
        self._source = group.paths[0] if group else None
        if changed:
            self._result_text = ""
            self._result_source = None
            self._result_problems = []
            self.transfer_btn.setEnabled(False)
            self.result_view.clear()
            self.result_stats.clear()
        self._sync_mode(refresh_key=False)
        self.sources_view.setVisible(group is not None)
        if group is None:
            self.file_combo.setToolTip(self.file_combo.currentText())
            self.sources_view.clear()
            self.date_label.setText("直播日期：未选择转录")
            return
        scope = "本批交接" if self._source_scope == "handoff" else "工作文件夹扫描"
        self.file_combo.setToolTip(f"{scope} · {group.label}")
        self.sources_view.setPlainText(
            f"{scope} · 合并 {len(group.rels)} 份完整转录（按下列顺序）\n"
            + "\n".join(group.rels)
            + ("\n已排除重复或空格式：\n" + "\n".join(
                f"{item['rel']} · {item['reason']}" for item in group.excluded)
               if group.excluded else ""))
        self.date_label.setText("直播日期：读取中…")
        self._inspect_source(group)

    def _inspect_source(self, group):
        def work():
            return transcript_sources.read_group(group)

        def done(result, err):
            if group is not self._source_group:
                return
            if err:
                self.date_label.setText("直播日期：读取失败")
                self._append_log(f"读取转录失败：{err}")
                return
            if group.date:
                self.date_label.setText(
                    f"直播日期：{group.date} · {len(group.rels)} 份转录")
            else:
                self.date_label.setText("直播日期：未识别（按「暂未公开」）")
            self._append_log(
                f"已读取 {len(group.rels)} 份完整转录：{len(result.text)} 字 · {group.source_name}")

        run_bg(work, done, owner=self)

    # ==================== 执行 ====================

    def _model_settings_ready(self, settings) -> bool:
        if settings.mode == "local":
            if not settings.local["model"]:
                self.app.toast("请选择已准备的本地模型", "warning")
                return False
        elif settings.mode == "ai":
            if not settings.model:
                self.app.toast("请填写模型名称后再继续", "warning")
                return False
            if not is_local_base_url(settings.base_url) and not ls_config.has_api_key():
                self.app.toast("请先填写并保存模型接口的 API Key", "warning")
                return False
        return True

    def _start(self):
        if self._fetching_models:
            return
        if self._running or self._history_running:
            self.app.toast("总结正在进行中", "info")
            return
        if self._sources_loading:
            return
        if self._source_group is None:
            self.app.toast("工作文件夹内没有可用的转录文件（TXT / SRT）", "info")
            return
        if self._sources_work_dir != (getattr(self.app, "work_dir", "") or ""):
            self.app.toast("工作文件夹已变化，请刷新转录列表后重试", "warning")
            return
        if not self._save_settings(quiet=True):
            return
        settings = self._collect_settings()
        if not self._model_settings_ready(settings) or not self._require_preflight(settings):
            return

        group = self._source_group
        source = Path(group.source_name)
        task_id, cancel = self._begin_task("读取完整转录")
        self._result_text = ""
        self._result_source = None
        self._result_problems = []
        self.transfer_btn.setEnabled(False)
        self.result_view.clear()
        self.result_stats.setText("")
        if settings.mode == "rule":
            self._append_log(f"开始总结（本地规则，不联网）：{group.label}")
        else:
            self._append_log(
                f"开始总结：{group.label} · 模型 {settings.local['model'] if settings.mode == 'local' else settings.model} · "
                "完整转录模式")
        for rel in group.rels:
            self._append_log(f"本次来源：{rel}")

        def work():
            original = transcript_sources.read_group(group, cancel=cancel)
            text = original.text
            folder = group.date or ""
            if settings.mode == "rule":
                result = pipeline.run_rule(text, source.name, folder=folder)
            else:
                with client_session(settings, cancel=cancel,
                                    progress=lambda percent, message: post_to_main(
                                        self._on_progress, "load", None, message, task_id)) as client:
                    extra = ({"max_tokens": settings.local["max_tokens"]}
                             if settings.mode == "local" else {})
                    result = pipeline.run(
                        text, source.name, client,
                        progress=lambda stage, percent, message: post_to_main(
                            self._on_progress, stage, percent, message, task_id),
                        cancel=cancel, folder=folder, **extra)
            result.stats.update(original.stats)
            post_to_main(self._on_progress, "save", None, "保存历史会话与总结", task_id)
            try:
                saved = conversations.save_summary(
                    result, source, text, settings, cancel=cancel)
                return result, saved, ""
            except CancelledError:
                raise
            except Exception as error:
                return result, None, str(error)

        def done(result, err):
            if task_id != self._task_id or not self._running:
                return
            saved_before_cancel = bool(
                not err and isinstance(result, tuple) and len(result) == 3 and result[1])
            if isinstance(err, CancelledError) or (cancel.is_set() and not saved_before_cancel):
                self._end_task(task_id)
                self._set_task_status("已取消")
                self._append_log("任务已取消")
                return
            if err:
                self._end_task(task_id)
                if "已停止" in str(err) or "已取消" in str(err):
                    self._set_task_status("已取消")
                    self._append_log("任务已取消")
                else:
                    self._set_task_status("总结失败")
                    self._append_log(f"总结失败：{err}")
                    self.app.toast(f"总结失败：{err}", "error")
                return
            try:
                generated, saved, save_error = result
                self._on_finished(generated, source, saved, save_error)
            finally:
                self._end_task(task_id)

        run_bg(work, done, owner=self)

    def _on_finished(self, result: pipeline.PipelineResult, source: Path,
                     saved=None, save_error: str = ""):
        self._result_text = result.text
        self._result_source = source
        self._result_problems = list(result.problems)
        self.result_view.setPlainText(result.text)
        self.transfer_btn.setEnabled(bool(result.text) and not result.problems)
        stats = result.stats
        if result.mode == "rule":
            summary = f"本地规则 · {stats.get('chars', 0)} 字"
        else:
            summary = (f"全文 {stats.get('chars', 0)} 字 · "
                       f"{stats.get('requests', 0)} 次请求")
        self.result_stats.setText(
            f"{stats.get('source_count', 1)} 份转录 · {stats.get('chars', 0)} 字 · 日期 {stats.get('date') or '未识别'}"
            f"（{stats.get('date_source', '-')}）")
        self._append_log(f"已生成：{summary} · 校验问题 {len(result.problems)} 处")
        for problem in result.problems:
            self._append_log(f"校验未通过：{problem}")

        if save_error or not saved:
            self._set_task_status("总结已生成 · 会话保存失败")
            self._append_log(f"保存历史会话失败：{save_error or '未获得保存结果'}")
            self.app.toast(
                "总结已生成，但历史会话保存失败；正文已保留，可先导出后重试", "error")
            return
        self.history_panel.refresh(select_id=saved["id"])
        self._append_log(f"已保存历史会话：{saved.get('title') or source.name}")
        self._last_percent = 100
        export_error = saved.get("export_error", "")
        if export_error:
            self._set_task_status("总结与会话已保存 · TXT 导出失败")
            self._append_log(f"TXT 导出失败：{export_error}")
            self.app.toast(
                "历史会话已保存，TXT 导出失败；可在结果区重新导出", "warning")
            return
        self._append_log(f"已导出：{saved.get('export_name', '')}")

        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.progress.setTextVisible(True)
        self._set_task_status("已完成：" + summary + " · 可在历史会话中续聊")

        if result.problems:
            self.app.toast(
                f"总结已生成，但有 {len(result.problems)} 处格式问题，请查看日志", "warning")
        else:
            self.app.toast("直播总结完成", "success")

    def _stop(self):
        if self._sources_cancel is not None:
            self._sources_cancel.set()
            self.date_label.setText("直播日期：正在取消来源读取…")
            self.stop_btn.setEnabled(False)
        if self._cancel is not None:
            self._cancel.set()
            self.progress.setRange(0, 100)
            self.progress.setValue(self._last_percent)
            self.progress.setTextVisible(self._last_percent > 0)
            self._set_task_status("正在停止")
            self.stop_btn.setEnabled(False)

    def _test_connection(self):
        if (self._running or self._history_running or self._sources_loading
                or not self._save_settings(quiet=True)):
            return
        settings = self._collect_settings()
        if settings.mode == "rule":
            return
        if not self._model_settings_ready(settings):
            return
        task_id, cancel = self._begin_task("测试模型连接")
        self._append_log("开始本地模型测试" if settings.mode == "local" else "开始模型接口测试")

        def work():
            with client_session(settings, cancel=cancel,
                                progress=lambda percent, message: post_to_main(
                                    self._on_progress, "load", None, message, task_id)) as client:
                return client.test_connection(cancel=cancel)

        def done(result, err):
            if task_id != self._task_id or not self._running:
                return
            if cancel.is_set() or isinstance(err, CancelledError):
                self._end_task(task_id)
                self._set_task_status("已取消")
                self._append_log("模型测试已取消")
                return
            if err:
                self._end_task(task_id)
                self._set_task_status("连接失败")
                self._append_log(f"连接失败：{err}")
                self.app.toast(f"连接失败：{err}", "error")
                return
            self._last_percent = 100
            self._end_task(task_id)
            self._set_task_status("连接正常")
            self._append_log(f"连接正常，模型回复：{str(result)[:60]}")
            self.app.toast("模型连接正常", "success")

        run_bg(work, done, owner=self)

    # ==================== 结果操作 ====================

    def _transfer_result(self):
        if (self._running or self._history_running or not self._result_text
                or not self.transfer_btn.isEnabled()):
            return
        from gui_qt.summary_tcdoc_dialog import SummaryTcdocDialog
        window = SummaryTcdocDialog(
            self.app, self._result_text,
            self._result_source.name if self._result_source else "", self)
        self._transfer_windows.append(window)
        window.finished.connect(lambda _result: self._transfer_windows.remove(window)
                                if window in self._transfer_windows else None)
        window.show()

    def _copy_result(self):
        if not self._result_text:
            self.app.toast("还没有可复制的总结", "info")
            return
        QApplication.clipboard().setText(self._result_text)
        self.app.toast("已复制总结到剪贴板", "success")

    def _export_result(self):
        if not self._result_text:
            self.app.toast("还没有可保存的总结", "info")
            return
        try:
            default_dir = self._default_output_dir()
        except OSError:
            self.app.toast("导出失败：默认目录不可用，请检查全局导出目录后重试", "error")
            return
        default = str(Path(default_dir) / pipeline.output_filename(self._result_text))
        chosen, _ = QFileDialog.getSaveFileName(
            self, "另存总结", default, "文本文件 (*.txt)")
        if not chosen:
            return
        try:
            target = conversations.export_text(self._result_text, chosen)
        except (OSError, conversations.ConversationError) as exc:
            self.app.toast(f"保存失败：{exc}", "error")
            return
        self._append_log(f"已另存：{target}")
        self.app.toast("总结已保存", "success")

    # ==================== 日志与进度 ====================

    def _append_log(self, message: str):
        self.log_view.appendPlainText(str(message))

    def _begin_task(self, message: str) -> tuple[int, threading.Event]:
        self._task_id += 1
        self._running = True
        self._cancel = threading.Event()
        self._task_started = time.monotonic()
        self._task_elapsed = None
        self._last_percent = 0
        self.progress.setRange(0, 0)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._sync_mode()
        self._set_task_status(message)
        self._elapsed_timer.start()
        return self._task_id, self._cancel

    def _end_task(self, task_id: int):
        if task_id != self._task_id or not self._running:
            return
        self._task_elapsed = max(0.0, time.monotonic() - self._task_started)
        self._elapsed_timer.stop()
        self._running = False
        self._cancel = None
        self.progress.setRange(0, 100)
        self.progress.setValue(self._last_percent)
        self.progress.setTextVisible(self._last_percent > 0)
        self.start_btn.setEnabled(self._source is not None)
        self.stop_btn.setEnabled(False)
        self._sync_mode()
        self._update_elapsed_status()

    def _set_task_status(self, message: str):
        self._progress_action = message
        self._update_elapsed_status()

    def _update_elapsed_status(self):
        if self._task_started is None:
            self.status_label.setText(self._progress_action)
            return
        elapsed = self._task_elapsed
        if elapsed is None:
            elapsed = max(0.0, time.monotonic() - self._task_started)
        minutes, seconds = divmod(int(elapsed), 60)
        self.status_label.setText(
            f"{self._progress_action} · 已用 {minutes:02d}:{seconds:02d}")

    def _on_progress(self, stage: str, percent: int | None, message: str,
                     task_id: int | None = None):
        if (not self._running or (task_id is not None and task_id != self._task_id)
                or (self._cancel is not None and self._cancel.is_set())):
            return
        if percent is None or stage == "load":
            self.progress.setRange(0, 0)
            self.progress.setTextVisible(False)
        else:
            self._last_percent = max(self._last_percent, max(0, min(99, int(percent))))
            self.progress.setRange(0, 100)
            self.progress.setValue(self._last_percent)
            self.progress.setTextVisible(True)
        self._set_task_status(message)
        if stage in ("read", "rules", "extract", "references", "final",
                     "validate", "repair", "ready"):
            self._append_log(message)

    # ==================== 生命周期 ====================

    def on_show(self):
        """切回本页时重新扫描工作文件夹，新转录的文件自动出现在下拉里。"""
        self._refresh_files(preserve_handoff=True)
        self._refresh_native_status()
        if self.tabs.currentIndex() == 1:
            self.history_panel.refresh()

    def has_active_tasks(self) -> bool:
        return (self._running or self._history_running
                or self._sources_loading
                or any(window._busy for window in self._transfer_windows))

    def shutdown(self):
        if self._sources_cancel is not None:
            self._sources_cancel.set()
        self._sources_serial += 1
        self._sources_loading = False
        self._stop()
        self.history_panel.stop()
        super().shutdown()

"""腾讯文档校对层：业务来源、字段规则和交接前逐行核对。"""

from __future__ import annotations

from collections import Counter
import copy
import json
import threading
import time

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QFormLayout, QGridLayout, QInputDialog, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QSplitter, QStyle, QStyleOptionButton, QTableWidget,
    QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt import table_columns, table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.tcdoc_grid_editor import GridCellEditor, binding_caption
from gui_qt.pages.tcdoc_proofread_navigation import ProofreadHierarchy
from toolbox.tcdoc.proofreading import business, service


def _text(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return "" if value is None else str(value)


_DEFAULT_PLAN_LABEL = "原有自动获取默认方案"


class _ProofreadMatchFilterButton(QPushButton):
    """按当前主题与字体的最长筛选文案占位，切换时不推动页签。"""

    def sizeHint(self):
        self.ensurePolished()
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = "筛选 未匹配"
        text_size = self.fontMetrics().size(Qt.TextShowMnemonic, option.text)
        return self.style().sizeFromContents(QStyle.CT_PushButton, option, text_size, self)


class _ProofreadOptionsScroll(QScrollArea):
    """配置按当前文字高度展开；高度不足时才在本区滚动。"""

    def sizeHint(self):
        hint = super().sizeHint()
        widget = self.widget()
        if widget is not None:
            height = widget.sizeHint().height()
            if widget.hasHeightForWidth():
                height = max(height, widget.heightForWidth(max(1, self.viewport().width())))
            hint.setHeight(height + 2 * self.frameWidth())
        return hint

    def eventFilter(self, watched, event):
        if watched is self.widget() and event.type() == QEvent.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()


class _ProofreadMappingEditor(QFrame):
    """换行保留完整高度，同时允许参考框在既定范围内收缩。"""

    def heightForWidth(self, width):
        # QScrollArea 把 heightForWidth 当成最小高度；不能在这里锁住
        # 三值框的首选高度，否则即使最小布局放得下也会出现滚动。
        margins = self.contentsMargins()
        return (self.layout().minimumHeightForWidth(
            max(1, width - margins.left() - margins.right()))
            + margins.top() + margins.bottom())


class _ProofreadMappingSplitter(QSplitter):
    """表单先用足所需空间，剩余高度留给测试表。"""

    def __init__(self, editor, listing, content):
        super().__init__(Qt.Vertical)
        self.setChildrenCollapsible(False)
        self._manual_split = False
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self._fit_editor)
        self.addWidget(editor)
        self.addWidget(listing)
        self.setStretchFactor(0, 0)
        self.setStretchFactor(1, 1)
        editor.installEventFilter(self)
        content.installEventFilter(self)
        self.splitterMoved.connect(self._remember_manual_split)

    def _remember_manual_split(self, *_args):
        self._manual_split = True

    def _schedule_fit(self):
        if not self._fit_timer.isActive():
            self._fit_timer.start(0)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.LayoutRequest, QEvent.Show):
            self._schedule_fit()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size() != event.oldSize():
            self._manual_split = False
            self._schedule_fit()

    def _fit_editor(self):
        if self._manual_split or not self.isVisible():
            return
        editor, listing = self.widget(0), self.widget(1)
        editor.layout().activate()
        desired = max(editor.sizeHint().height(),
                      editor.layout().totalHeightForWidth(editor.width()))
        sizes = self.sizes()
        available = sum(sizes)
        lower_minimum = max(listing.minimumHeight(), listing.minimumSizeHint().height())
        upper_minimum = max(editor.minimumHeight(), editor.minimumSizeHint().height())
        height = max(upper_minimum, min(desired, available - lower_minimum))
        if height != sizes[0]:
            self.setSizes([height, max(lower_minimum, available - height)])


class TcDocProofreadWindow(QDialog):
    """复用校对面板的非模态工作窗口；关闭隐藏，保留本次会话。"""

    def __init__(self, page):
        super().__init__(page, Qt.Window | Qt.WindowMinMaxButtonsHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle("腾讯文档校对")
        self.setWindowModality(Qt.NonModal)
        self.setProperty("windowSurface", True)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._presented = False
        self.panel = TcDocProofreadPanel(page)
        self.panel.layout().setContentsMargins(0, 0, 0, 0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self.panel, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.hide)
        self.panel.close_buttons = buttons
        self.panel._sync_test_actions()
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)
        self.resize(1240, 820)
        self.setMinimumSize(880, 560)

    def present(self):
        if not self._presented:
            parent = self.parentWidget().window()
            screen = parent.screen() or self.screen()
            if screen is not None:
                area = screen.availableGeometry()
                width, height = max(420, area.width() - 32), max(300, area.height() - 64)
                self.setMinimumSize(min(880, width), min(560, height))
                self.resize(min(1240, width), min(820, height))
                center = parent.frameGeometry().center() if parent.isVisible() else area.center()
                x = max(area.left() + 16, min(center.x() - self.width() // 2,
                                            area.right() - self.width() - 16))
                y = max(area.top() + 16, min(center.y() - self.height() // 2,
                                           area.bottom() - self.height() - 48))
                self.move(x, y)
            self._presented = True
            self.showMaximized()
        elif self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()


class TcDocProofreadPanel(QWidget):
    """读取来源和本地目标快照；仅冻结业务请求可确认交给中间层执行。"""

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self._closed = self._busy = self._loading = False
        self._confirming_match = False
        self._revision = 0
        self._cancel = threading.Event()
        self._datasets: list[dict] = []
        self._export_batches: list[dict] = []
        self._fields: list[dict] = []
        self._targets: list[dict] = []
        self._plans: list[dict] = []
        self._bindings: dict[str, dict] = {}
        self._trial_bindings: dict[str, dict] = {}
        self._catalog: list[dict] = []
        self._local_file = None
        self._new_local_data = None
        self._account_filter = {}
        self._filtered_dataset = None
        self._sample_limit = 3
        self._sample_offset = 0
        self._sample_reload_state = None
        self._session_drafts = {}
        self._loaded_selection = None
        self._source_field_key = ""
        self._target_field_id = ""
        self._grid_active = False
        self._grid_pending = False
        self._grid_focus_request = None
        self._editor_state = None
        self._editing_pair = False
        self._pending_target_field = None
        self._manual_target_field = None
        self._preview: dict | None = None
        self._rule_test: dict | None = None
        self._test_message = "还没有测试结果\n将字段加入临时测试组，再点击「测试临时组」"
        self._pending_plan: dict | None = None
        self._default_state: dict | None = None
        self._document_context: dict = {}
        self._context_target: dict | None = None
        self._context_dataset: dict | None = None
        self._business_request: dict | None = None
        self._page_size = 200
        self._match_filter = "all"
        self._binding_page = self._result_page = self._action_page = 1
        self._widgets: list[QWidget | QAction] = []
        self._reference_revision = 0
        self._reference_running = False
        self._reference_pending = None
        self._reference_timer = QTimer(self)
        self._reference_timer.setSingleShot(True)
        self._reference_timer.timeout.connect(self._load_pair_reference)
        self._build_ui()

    @staticmethod
    def _combo() -> QComboBox:
        combo = QComboBox()
        combo.setMinimumWidth(140)
        combo.setMinimumContentsLength(10)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.NoInsert)
        return combo

    def _table(self, labels, callback, *, skip=()):
        table = QTableWidget(0, len(labels))
        table.setHorizontalHeaderLabels(labels)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.ElideRight)
        table.verticalHeader().setVisible(False)
        table_sort.install_callback(table, callback, skip_columns=skip, tri_state=True)
        table_columns.configure_table_columns(
            table, fixed={0: 36 if skip else 48}, stretch=tuple(range(1, len(labels))),
            minimums={col: 70 for col in range(1, len(labels))},
            auto_fit=True, allow_horizontal_scroll=False)
        return table

    def _pager(self, key, callback):
        bar = QHBoxLayout()
        previous, following = QPushButton("上一页"), QPushButton("下一页")
        label = QLabel("第 1 / 1 页 · 共 0 条")
        label.setProperty("role", "caption")
        previous.clicked.connect(lambda: self._turn_page(key, -1, callback))
        following.clicked.connect(lambda: self._turn_page(key, 1, callback))
        previous.hide()
        following.hide()
        bar.addWidget(label, 1)
        bar.addWidget(previous)
        bar.addWidget(following)
        setattr(self, f"_{key}_pager", (previous, following, label))
        return bar

    def _options_button(self, title, actions):
        button = QPushButton(title)
        menu = QMenu(button)
        for action in actions:
            if action is None:
                menu.addSeparator()
            else:
                menu.addAction(action)
        button.setMenu(menu)
        return button

    def _edit_plan_name(self):
        if self._busy or self._business_request is not None:
            return
        name, accepted = QInputDialog.getText(
            self, "方案名称", "方案名称", text=self.plan_name.text())
        if accepted:
            self.plan_name.setText(name.strip())

    def _sync_source_details(self):
        fixed = self._business_request is not None
        expanded = self.source_details_action.isChecked()
        self.source_path.setVisible(expanded)
        self.account_row.setVisible(expanded and not fixed)
        self.account_info.setVisible(not fixed)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        toolbar = QFrame()
        toolbar.setProperty("variant", "toolbar")
        bar = QVBoxLayout(toolbar)
        bar.setContentsMargins(10, 8, 10, 8)
        bar.setSpacing(8)
        plans = QHBoxLayout()
        plans.addWidget(QLabel("校对方案"))
        self.plan_combo = self._combo()
        self.plan_combo.currentIndexChanged.connect(self._choose_plan)
        plans.addWidget(self.plan_combo, 1)
        self.plan_name = QLineEdit(toolbar)
        self.plan_name.setPlaceholderText("方案名称")
        self.plan_name.hide()
        self.save_btn = QAction("保存方案", self)
        self.save_btn.triggered.connect(self._save_plan)
        self.plan_name_action = QAction("修改方案名称…", self)
        self.plan_name_action.triggered.connect(self._edit_plan_name)
        self.delete_btn = QAction("删除方案", self)
        self.delete_btn.triggered.connect(self._delete_plan)
        self.upload_plan_action = QAction('上传方案关联…', self)
        self.upload_plan_action.triggered.connect(self._manage_upload_binding)
        self.plan_options_btn = self._options_button(
            "方案管理", (self.save_btn, self.plan_name_action, self.upload_plan_action, None, self.delete_btn))
        plans.addWidget(self.plan_options_btn)
        bar.addLayout(plans)
        # 下拉只保留为原状态机的载体，用户在两侧层级导航中选择。
        self.source_combo = self._combo()
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        self.dataset_combo = self._combo()
        self.dataset_combo.currentIndexChanged.connect(self._dataset_changed)
        self.reload_btn = QAction("重读参考", self)
        self.reload_btn.triggered.connect(self._reload_reference)
        self.file_btn = QAction("选择导出文件…", self)
        self.file_btn.triggered.connect(self._pick_source_file)
        self.defaults_btn = QAction("恢复原有默认", self)
        self.defaults_btn.setToolTip("沿用原自动获取与字段对应作为当前默认；可调整后再保存方案")
        self.defaults_btn.triggered.connect(self._restore_defaults)
        self.source_path = QLabel("来源位置：尚未读取")
        self.source_path.setWordWrap(True)
        self.source_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.target_combo = self._combo()
        self.target_combo.currentIndexChanged.connect(self._target_changed)
        self.target_check = QCheckBox("确认此表")
        self.target_check.toggled.connect(lambda *_: self._invalidate("目标表确认已变化，请重新校对"))
        self.cloud_btn = QAction("查看录入页面", self)
        self.cloud_btn.setToolTip("查看主页面的云端数据；实际录入在该页面选择并确认")
        self.cloud_btn.triggered.connect(self.page.open_tcdoc_cloud)
        self.refresh_btn = QAction("刷新目录", self)
        self.refresh_btn.triggered.connect(self.refresh)
        self.target_info = QLabel("目标表名、表ID和文档ID会在此显示")
        self.target_info.setWordWrap(True)
        self.target_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        for combo in (self.source_combo, self.dataset_combo, self.target_combo):
            combo.setParent(self)
            combo.hide()
        rows = QFormLayout()
        self.row_name_combo = self._combo()
        self.row_name_combo.currentIndexChanged.connect(
            lambda *_: self._invalidate("行名称来源已变化，请重新校对"))
        rows.addRow("行名称来源", self.row_name_combo)
        self.match_combo = self._combo()
        self.match_combo.setToolTip("沿用已加入的字段对应匹配已有记录，可调整；空值或重复值会阻止匹配")
        self.match_combo.currentIndexChanged.connect(
            lambda *_: self._invalidate("行对应关系已变化，请重新校对"))
        rows.addRow("对应匹配字段", self.match_combo)
        policies = QFormLayout()
        self.matched_action_combo = QComboBox()
        self.matched_action_combo.setMinimumWidth(140)
        self.matched_action_combo.setFocusPolicy(Qt.StrongFocus)
        self.matched_action_combo.setToolTip("唯一匹配已有行时，只更新有差异的映射字段或跳过；内容相同始终不写入")
        policies.addRow("已匹配行", self.matched_action_combo)
        self.unmatched_action_combo = QComboBox()
        self.unmatched_action_combo.setMinimumWidth(140)
        self.unmatched_action_combo.setFocusPolicy(Qt.StrongFocus)
        self.unmatched_action_combo.setToolTip("唯一标识有效且目标中没有对应行时，新增或跳过；空值及重复标识仍报错")
        self.unmatched_action_combo.addItem("新增", "add")
        self.unmatched_action_combo.addItem("跳过", "skip")
        policies.addRow("未匹配行", self.unmatched_action_combo)
        self._fill_row_policy()
        for combo in (self.matched_action_combo, self.unmatched_action_combo):
            combo.currentIndexChanged.connect(self._row_policy_changed)
        self.attachment_row = QWidget()
        attachments = QHBoxLayout(self.attachment_row)
        attachments.setContentsMargins(0, 0, 0, 0)
        attachments.addWidget(QLabel("封面图目标"))
        self.cover_combo = self._combo()
        attachments.addWidget(self.cover_combo, 1)
        attachments.addWidget(QLabel("评论区图片目标"))
        self.comment_combo = self._combo()
        attachments.addWidget(self.comment_combo, 1)
        self.attachment_info = QLabel()
        self.attachment_info.setWordWrap(True)
        bar.addWidget(self.attachment_row)
        bar.addWidget(self.attachment_info)
        self.attachment_row.hide()
        self.attachment_info.hide()
        for combo in (self.cover_combo, self.comment_combo):
            combo.currentIndexChanged.connect(self._attachment_changed)
        self.options_scroll = _ProofreadOptionsScroll()
        self.options_scroll.setWidgetResizable(True)
        self.options_scroll.setFrameShape(QFrame.NoFrame)
        self.options_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.options_scroll.setSizeAdjustPolicy(QScrollArea.AdjustToContents)
        self.options_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self.options_scroll.setMinimumHeight(64)
        self.options_scroll.setWidget(toolbar)
        root.addWidget(self.options_scroll)
        self.detail_tabs = QTabWidget()
        self.detail_tabs.setObjectName("tcdocProofreadDetails")
        self.detail_tabs.setStyleSheet(
            "QTabWidget#tcdocProofreadDetails::pane { border: 0; }"
            "QTabWidget#tcdocProofreadDetails::tab-bar { alignment: center; }"
            "QTabWidget#tcdocProofreadDetails QTabBar::tab { border: 0;"
            " border-bottom: 2px solid transparent; border-radius: 0; }"
            "QTabWidget#tcdocProofreadDetails QTabBar::tab:selected {"
            " border-bottom-color: palette(highlight); }")
        self.binding_table = self._table(
            ("A 来源字段", "处理规则", "B 腾讯目标列"),
            lambda *_: self._sort_table("binding", self._render_bindings))
        table_columns.configure_table_columns(
            self.binding_table, stretch=(0, 1, 2), minimums={0: 80, 1: 70, 2: 80},
            auto_fit=True, allow_horizontal_scroll=False)
        self.binding_table.itemSelectionChanged.connect(self._binding_row_selected)
        self.binding_table.cellClicked.connect(self._mapping_row_clicked)
        self.binding_table.cellDoubleClicked.connect(self._binding_double_clicked)
        self.trial_table = self._table(
            ("来源字段", "测试规则", "目标列"),
            lambda *_: self._sort_table("trial", self._render_trials))
        table_columns.configure_table_columns(
            self.trial_table, stretch=(0, 1, 2), minimums={0: 80, 1: 70, 2: 80},
            auto_fit=True, allow_horizontal_scroll=False)
        self._trial_page = 1
        self.trial_table.itemSelectionChanged.connect(self._trial_row_selected)
        self.trial_table.cellClicked.connect(self._mapping_row_clicked)
        self.trial_table.cellDoubleClicked.connect(self._trial_double_clicked)
        self.result_table = self._table(
            ("行号", "行名称", "A来源值", "最终字段数据", "校对结果"),
            lambda *_: self._sort_table("result", self._render_results))
        self.action_table = self._table(
            ("行号", "录入操作", "对应匹配值", "差异说明"),
            lambda *_: self._sort_table("action", self._render_actions))
        self.match_setup = QFrame()
        self.match_setup.setProperty("variant", "subtle")
        match_box = QVBoxLayout(self.match_setup)
        match_box.setContentsMargins(10, 10, 10, 10)
        match_box.setSpacing(8)
        match_title = self.match_title = QLabel("行匹配设置")
        match_title.setProperty("role", "sectionTitle")
        match_box.addWidget(match_title)
        match_hint = QLabel("先完成字段规则测试，再设置行名称和唯一匹配字段")
        match_hint.setWordWrap(True)
        match_hint.setProperty("role", "muted")
        match_hint.setTextFormat(Qt.PlainText)
        self.match_hint = match_hint
        match_box.addWidget(match_hint)
        self.record_options = QWidget()
        options = QVBoxLayout(self.record_options)
        options.setContentsMargins(0, 0, 0, 0)
        options.addLayout(rows)
        options.addLayout(policies)
        match_box.addWidget(self.record_options)
        match_actions = QHBoxLayout()
        self.match_btn = QPushButton("开始行匹配")
        self.match_btn.setProperty("variant", "primary")
        self.match_btn.clicked.connect(self._start_matching)
        match_actions.addWidget(self.target_check)
        match_actions.addStretch(1)
        match_actions.addWidget(self.match_btn)
        self.match_target = QLabel()
        self.match_target.setTextFormat(Qt.PlainText)
        self.match_target.setWordWrap(True)
        self.match_target.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.match_target.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.match_target.setProperty("variant", "subtle")
        self.match_target.setMargin(8)
        self.match_options_scroll = _ProofreadOptionsScroll()
        self.match_options_scroll.setWidgetResizable(True)
        self.match_options_scroll.setFrameShape(QFrame.NoFrame)
        self.match_options_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.match_options_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self.match_options_scroll.setMinimumHeight(100)
        self.match_options_scroll.setWidget(self.match_setup)
        for title, table, key, callback in (
                ("临时测试组", self.trial_table, "trial", self._render_trials),
                ("测试结果", self.result_table, "result", self._render_results),
                ("行匹配 / 差异", self.action_table, "action", self._render_actions)):
            table.setMinimumHeight(72 if key == "trial" else 120)
            widget = QWidget()
            box = QVBoxLayout(widget)
            box.setContentsMargins(0, 8, 0, 0)
            if key == "trial":
                box.addWidget(self._build_mapping_editor(table, key, callback), 1)
            else:
                if key == "action":
                    box.addWidget(self.match_options_scroll)
                    box.addWidget(self.match_target)
                    box.addLayout(match_actions)
                empty = QLabel("还没有测试结果\n将字段加入临时测试组，再点击「测试临时组」")
                empty.setTextFormat(Qt.PlainText)
                empty.setWordWrap(True)
                empty.setAlignment(Qt.AlignCenter)
                empty.setProperty("role", "muted")
                empty.setProperty("variant", "subtle")
                empty.setMargin(12)
                empty.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                setattr(self, f"_{key}_empty", empty)
                box.addWidget(empty, 1)
                box.addWidget(table, 1)
                table.hide()
                box.addLayout(self._pager(key, callback))
            self.detail_tabs.addTab(widget, title)
        self.detail_tabs.addTab(self._build_history(), "已绑定 / 历史")
        self.match_filter_btn = _ProofreadMatchFilterButton("筛选 全部")
        self.match_filter_btn.clicked.connect(self._cycle_match_filter)
        self.detail_tabs.setCornerWidget(self.match_filter_btn, Qt.TopRightCorner)
        self.detail_tabs.currentChanged.connect(self._update_buttons)
        self.workspace = QSplitter(Qt.Horizontal)
        self.workspace.setChildrenCollapsible(False)
        self.source_browser = ProofreadHierarchy("A 来源功能 / 数据集 / 字段")
        self.target_browser = ProofreadHierarchy("B 腾讯文档 / 子表 / 列", mirrored=True)
        self.source_browser.selected.connect(self._source_node_selected)
        self.target_browser.selected.connect(self._target_node_selected)
        self.target_browser.tree.itemClicked.connect(self._focus_selected_grid_row)
        self.target_browser.tree.itemActivated.connect(self._focus_selected_grid_row)
        for browser, info in ((self.source_browser, self.source_path),
                              (self.target_browser, self.target_info)):
            info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            browser.layout().addWidget(info)
        self.account_field = self._combo()
        self.account_field.setEditable(False)
        self.account_field.setToolTip("选择来源中的账号、作者或群编号字段；只筛选业务记录")
        self.account_field.currentIndexChanged.connect(self._account_field_changed)
        self.account_row = QWidget()
        account_layout = QHBoxLayout(self.account_row)
        account_layout.setContentsMargins(0, 0, 0, 0)
        account_layout.addWidget(QLabel("账号字段"))
        account_layout.addWidget(self.account_field, 1)
        self.source_browser.layout().addWidget(self.account_row)
        self.accounts_btn = QAction("筛选来源账号…", self)
        self.accounts_btn.triggered.connect(self._choose_accounts)
        self.account_info = QLabel("来源账号：全部记录（可选筛选）")
        self.account_info.setTextFormat(Qt.PlainText)
        self.account_info.setWordWrap(True)
        self.source_browser.layout().insertWidget(1, self.account_info)
        self.source_details_action = QAction("来源详情与账号字段", self)
        self.source_details_action.setCheckable(True)
        self.source_details_action.toggled.connect(self._sync_source_details)
        self.source_options_btn = self._options_button(
            "来源选项", (self.file_btn, self.reload_btn, None, self.accounts_btn,
                         self.source_details_action, None, self.defaults_btn))
        self.source_browser.layout().insertWidget(1, self.source_options_btn)
        self.target_details_action = QAction("目标详情", self)
        self.target_details_action.setCheckable(True)
        self.target_details_action.toggled.connect(self.target_info.setVisible)
        self.target_info.hide()
        self.target_options_btn = self._options_button(
            "目标选项", (self.cloud_btn, self.refresh_btn, None, self.target_details_action))
        self.target_browser.layout().insertWidget(1, self.target_options_btn)
        self._sync_source_details()
        self.workspace.addWidget(self.source_browser)
        self.workspace.addWidget(self.detail_tabs)
        self.workspace.addWidget(self.target_browser)
        self.workspace.setStretchFactor(0, 2)
        self.workspace.setStretchFactor(1, 5)
        self.workspace.setStretchFactor(2, 2)
        self.workspace.setSizes([260, 640, 260])
        self.detail_tabs.setMinimumWidth(330)
        self.workspace_scroll = QScrollArea()
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setFrameShape(QFrame.NoFrame)
        self.workspace_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.workspace_scroll.setMinimumHeight(160)
        self.workspace_scroll.setWidget(self.workspace)
        root.addWidget(self.workspace_scroll, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(14)
        self.progress.setTextVisible(True)
        self.progress.setFormat("进行中…")
        self.progress.hide()
        root.addWidget(self.progress)
        self.workflow_state = QLabel("步骤 1/3：先加入字段并测试规则")
        self.workflow_state.setTextFormat(Qt.PlainText)
        self.workflow_state.setWordWrap(True)
        self.workflow_state.setProperty("role", "sectionTitle")
        self.workflow_state.setProperty("variant", "subtle")
        self.workflow_state.setMargin(8)
        workflow = QHBoxLayout()
        workflow.addWidget(self.workflow_state, 1)
        self.match_setup_btn = QPushButton("设置行匹配")
        self.match_setup_btn.clicked.connect(self._open_match_setup)
        workflow.addWidget(self.match_setup_btn)
        root.addLayout(workflow)
        self.status = QLabel("正在准备来源目录")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        footer = self.action_row = QHBoxLayout()
        self.proof_check = QCheckBox("已核对待录入数据")
        self.proof_check.toggled.connect(self._update_buttons)
        footer.addWidget(self.proof_check, 1)
        self.cancel_btn = QPushButton("取消任务")
        self.cancel_btn.clicked.connect(self._cancel.set)
        self.cancel_btn.hide()
        footer.addWidget(self.cancel_btn)
        self.preview_btn = QPushButton("测试临时组")
        self.preview_btn.clicked.connect(self._run_preview)
        footer.addWidget(self.preview_btn)
        self.handoff_btn = QPushButton("确认绑定…")
        self.handoff_btn.setProperty("variant", "primary")
        self.handoff_btn.clicked.connect(self._confirm_trial_bindings)
        footer.addWidget(self.handoff_btn)
        self.return_btn = QPushButton("确认并返回录入")
        self.return_btn.clicked.connect(self._handoff)
        footer.addWidget(self.return_btn)
        root.addLayout(footer)
        self._widgets = [self.plan_combo, self.plan_name, self.save_btn, self.delete_btn,
                         self.plan_name_action, self.plan_options_btn, self.source_options_btn,
                         self.source_details_action, self.target_options_btn, self.target_details_action,
                         self.binding_options_btn, self.sample_options_btn,
                         self.source_combo, self.dataset_combo, self.reload_btn,
                         self.defaults_btn, self.file_btn, self.account_field, self.accounts_btn,
                         self.target_combo, self.target_check, self.cloud_btn,
                         self.refresh_btn, self.row_name_combo, self.match_combo,
                         self.matched_action_combo, self.unmatched_action_combo,
                         self.cover_combo, self.comment_combo,
                         self.source_browser, self.target_browser, self.mapping_editor,
                         self.binding_table, self.trial_table, self.history_combo, self.history_load_btn,
                         self.proof_check, self.preview_btn, self.match_btn, self.match_setup_btn]
        self._update_buttons()

    def _build_history(self):
        widget = QWidget()
        box = QVBoxLayout(widget)
        self.binding_heading = QLabel("当前方案已绑定的对应")
        box.addWidget(self.binding_heading)
        box.addWidget(self.binding_table, 1)
        box.addLayout(self._pager("binding", self._render_bindings))
        row = QHBoxLayout()
        row.addWidget(QLabel("历史对应"))
        self.history_combo = QComboBox()
        self.history_combo.addItem("选择已保存方案查看对应", None)
        self.history_combo.currentIndexChanged.connect(self._render_history_rows)
        row.addWidget(self.history_combo, 1)
        self.history_load_btn = QPushButton("载入所看方案")
        self.history_load_btn.clicked.connect(self._load_history)
        self.history_load_btn.setEnabled(False)
        row.addWidget(self.history_load_btn)
        box.addLayout(row)
        self.history_table = self._table(
            ("来源字段", "处理规则", "目标列ID"),
            lambda *_: self._sort_table("history", self._render_history_rows))
        table_columns.configure_table_columns(
            self.history_table, stretch=(0, 1, 2), minimums={0: 80, 1: 70, 2: 80},
            auto_fit=True, allow_horizontal_scroll=False)
        self._history_page = 1
        box.addWidget(self.history_table, 1)
        box.addLayout(self._pager("history", self._render_history_rows))
        self.history_info = QLabel("还没有保存的方案；确认绑定并保存后可在这里查看")
        self.history_info.setWordWrap(True)
        box.addWidget(self.history_info)
        return widget

    def _render_history(self):
        selected = (self.history_combo.currentData() or {}).get("id")
        self.history_combo.blockSignals(True)
        self.history_combo.clear()
        self.history_combo.addItem("选择已保存方案查看对应", None)
        for plan in self._plans:
            target = plan.get("target") or {}
            self.history_combo.addItem(
                f"{plan.get('name') or '未命名'} · {target.get('tab_name') or target.get('tab_id')}"
                + (" · 未测试草稿" if plan.get("draft") else ""), plan)
        self.history_combo.setCurrentIndex(next(
            (i for i in range(1, self.history_combo.count())
             if (self.history_combo.itemData(i) or {}).get("id") == selected), 0))
        self.history_combo.blockSignals(False)
        self._history_page = 1
        self._render_history_rows()

    def _render_history_rows(self, *_args):
        plan = self.history_combo.currentData() or {}
        target = plan.get("target") or {}
        fields = next((item.get("columns") or [] for item in self._targets
                       if all(item.get(k) == target.get(k) for k in ("doc_key", "tab_id"))), [])
        names = {f.get("fieldID"): f.get("fieldTitle") for f in fields}
        history_source_id = plan.get("source_id") or ""
        def values(b):
            return [service.automatic_source_label(b.get("source"), history_source_id),
                    service.RULES.get(b.get("rule"), b.get("rule") or "保留原值")
                    + (f" · {b['argument']}" if b.get("argument") else "")
                    + (f" → {b['replacement']}" if b.get("replacement") else ""),
                    binding_caption(b) if target.get("kind") == "grid" else
                    f"{names.get(b.get('target')) or '目标列'} [{b.get('target')}]"]
        records = self._slice(self._ordered(plan.get("bindings") or [], self.history_table,
                                           lambda b, c: values(b)[c]), "history")
        self.history_table.setRowCount(len(records))
        for row, binding in enumerate(records):
            self._fill_values(self.history_table, row, values(binding))
        self.history_load_btn.setEnabled(bool(plan) and not self._busy and self._business_request is None)
        source_name = next((item.get("label") for item in self._catalog
                            if item.get("id") == plan.get("source_id")), "来源数据")
        self.history_info.setText(
            f"{source_name} → {target.get('tab_name') or target.get('tab_id')} · "
            + ("未测试草稿 · " if plan.get("draft") else "")
            + f"保存时间：{plan.get('updated_at') or '未记录'}；当前仅查看，载入后才应用" if plan else
            "选择已保存方案即可查看历史对应；查看不会修改当前配置")
        table_columns.fit_table_columns(self.history_table)

    def _load_history(self):
        plan = self.history_combo.currentData() or {}
        index = next((i for i in range(self.plan_combo.count())
                      if (self.plan_combo.itemData(i) or {}).get("id") == plan.get("id")), -1)
        if index > 0:
            if self.plan_combo.currentIndex() == index:
                self._choose_plan()
            else:
                self.plan_combo.setCurrentIndex(index)

    def _render_trials(self):
        targets = {str(f.get("fieldID") or f.get("id")): f
                   for f in (self.target_combo.currentData() or {}).get("columns") or []}
        source_id = (self.dataset_combo.currentData() or {}).get("source_id") or ""
        def values(b):
            key = b["source"]
            field = next((item for item in self._fields if item.get("key") == key), {})
            return [field.get("label") or service.automatic_source_label(key, source_id),
                    service.RULES.get(b.get("rule"), b.get("rule") or "")
                    + (f" · {b['argument']}" if b.get("argument") else "")
                    + (f" → {b['replacement']}" if b.get("replacement") else ""),
                    binding_caption(b) if self._grid_active else
                    (targets.get(b["target"]) or {}).get("fieldTitle") or b["target"]]
        records = self._slice(self._ordered(list(self._trial_bindings.values()), self.trial_table,
                                           lambda b, c: values(b)[c]), "trial")
        self.trial_table.blockSignals(True)
        self.trial_table.setRowCount(len(records))
        for row, b in enumerate(records):
            self._fill_values(self.trial_table, row, values(b))
            self.trial_table.item(row, 0).setData(Qt.UserRole, b["source"])
        self.trial_table.blockSignals(False)
        table_columns.fit_table_columns(self.trial_table)

    def _trial_row_selected(self):
        if not self._loading and not self._busy:
            item = self.trial_table.item(self.trial_table.currentRow(), 0)
            if item is not None:
                self._select_source_field(item.data(Qt.UserRole), prefer_target=False)

    def _focus_mapping_editor(self):
        self.detail_tabs.setCurrentIndex(0)
        self.mapping_scroll.verticalScrollBar().setValue(0)
        self.workspace_scroll.ensureWidgetVisible(self.mapping_editor, 0, 12)
        self.rule_combo.setFocus()

    def _trial_double_clicked(self, row, _column=0):
        if self._loading or self._busy:
            return
        item = self.trial_table.item(row, 0)
        if item is not None:
            self._select_source_field(item.data(Qt.UserRole), prefer_target=False)
            self._focus_mapping_editor()

    def _mapping_row_clicked(self, *_args):
        # Selection changes already restore the pair. Clicking the same row
        # again must also discard a later target/rule edit, without restoring twice.
        if self._manual_target_field or self._has_mapping_draft():
            if self.sender() is self.trial_table:
                self._trial_row_selected()
            elif self.sender() is self.binding_table:
                self._binding_row_selected()

    def _build_mapping_editor(self, table, key, callback):
        self.mapping_editor = _ProofreadMappingEditor()
        self.mapping_editor.setProperty("variant", "card")
        self.mapping_editor.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        editor = QVBoxLayout(self.mapping_editor)
        editor.setContentsMargins(12, 12, 12, 12)
        editor.setSpacing(8)
        editor.setAlignment(Qt.AlignTop)
        names = QHBoxLayout()
        self.mapping_source = QLineEdit()
        self.mapping_target = QLineEdit()
        for label, control in (("A 来源字段", self.mapping_source),
                               ("B 腾讯目标列", self.mapping_target)):
            column = QVBoxLayout()
            column.setSpacing(4)
            heading = QLabel(label)
            heading.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            if control is self.mapping_target:
                self.target_heading = heading
                target_layout = column
                heading.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            column.addWidget(heading)
            control.setReadOnly(True)
            control.setPlaceholderText("从左侧选择" if control is self.mapping_source else "从右侧选择")
            column.addWidget(control)
            names.addLayout(column, 1)
        editor.addLayout(names)
        value_group = QWidget()
        value_group.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        values = QGridLayout(value_group)
        values.setContentsMargins(0, 0, 0, 0)
        values.setHorizontalSpacing(8)
        values.setVerticalSpacing(6)
        self.source_value_label = QLabel("已抓取原值（完整）")
        self.final_value_label = QLabel("待录入值（规则参考）")
        self.existing_value_label = QLabel("目标表已有值")
        self.existing_value_label.setToolTip("选择右侧目标列即可查看最多 3 条本地快照样例；唯一匹配后显示匹配行已有值")
        self.source_value = QPlainTextEdit()
        self.final_value = QPlainTextEdit()
        self.existing_value = QPlainTextEdit()
        self.existing_value.document().setDocumentMargin(0)
        for column, (label, control) in enumerate((
                (self.source_value_label, self.source_value),
                (self.final_value_label, self.final_value),
                (self.existing_value_label, self.existing_value))):
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            values.addWidget(label, 0, column)
            control.setReadOnly(True)
            control.setMinimumHeight(72)
            control.setMaximumHeight(104)
            control.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            values.addWidget(control, 1, column)
            values.setColumnStretch(column, 1)
        editor.addWidget(value_group)
        self.reference_info = QLabel("选择右侧目标列即可查看已有值；选择来源字段后再核对原值与规则值")
        self.reference_info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.reference_info.setTextFormat(Qt.PlainText)
        self.reference_info.setWordWrap(True)
        self.reference_info.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.reference_info.setProperty("role", "caption")
        self.reference_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        editor.addWidget(self.reference_info)
        rules = QHBoxLayout()
        rules.addWidget(QLabel("处理规则"))
        self.rule_combo = self._combo()
        self.rule_combo.setMinimumWidth(100)
        self.rule_combo.setEditable(False)
        for value, label in service.RULES.items():
            self.rule_combo.addItem(label, value)
        self.rule_combo.currentIndexChanged.connect(self._mapping_draft_changed)
        rules.addWidget(self.rule_combo, 1)
        self.rule_argument = QLineEdit()
        self.rule_argument.setPlaceholderText("规则参数（可留空）")
        self.rule_argument.setToolTip("数组分隔符、日期格式或空值默认值；完整结果以测试对应为准")
        self.rule_argument.textChanged.connect(self._mapping_draft_changed)
        rules.addWidget(self.rule_argument, 1)
        editor.addLayout(rules)
        self.replacement_row = QWidget()
        replacement_layout = QHBoxLayout(self.replacement_row)
        replacement_layout.setContentsMargins(0, 0, 0, 0)
        replacement_layout.addWidget(QLabel("替换为"))
        self.rule_replacement = QLineEdit()
        self.rule_replacement.setMaxLength(4096)
        self.rule_replacement.setPlaceholderText(r"替换文本；可用 \1 或 \g<分组名>，留空表示删除")
        self.rule_replacement.textChanged.connect(self._mapping_draft_changed)
        replacement_layout.addWidget(self.rule_replacement, 1)
        editor.addWidget(self.replacement_row)
        self.replacement_row.hide()
        actions = self.mapping_action_row = QHBoxLayout()
        self.remove_binding_btn = QAction("取消对应", self)
        self.remove_binding_btn.triggered.connect(self._unbind_selected)
        self.discard_binding_btn = QAction("撤销选择", self)
        self.discard_binding_btn.triggered.connect(self._discard_mapping_draft)
        self.discard_binding_btn.setVisible(False)
        self.grid_editor = GridCellEditor()
        self.grid_editor.changed.connect(self._coordinate_changed)
        target_layout.addWidget(self.grid_editor)
        self.binding_options_btn = self._options_button(
            "对应选项", (self.grid_editor.by_source_action, None, self.remove_binding_btn, self.discard_binding_btn))
        self.apply_binding_btn = QPushButton("加入测试组")
        self.apply_binding_btn.clicked.connect(self._bind_selected)
        self.value_row = QSpinBox()
        self.value_row.setButtonSymbols(QAbstractSpinBox.PlusMinus)
        self.value_row.setPrefix("第 ")
        self.value_row.setSuffix(" 行")
        self.value_row.setRange(1, 1)
        self.value_row.setToolTip("切换来源记录，同时查看完整原值、当前规则值与目标快照；不改变已核对状态")
        self.value_row.setFocusPolicy(Qt.StrongFocus)
        self.value_row.valueChanged.connect(self._reference_row_changed)
        self.value_row.hide()
        reference_row = QHBoxLayout()
        reference_row.addWidget(QLabel("参考记录"))
        reference_row.addWidget(self.value_row)
        reference_row.addStretch(1)
        editor.insertLayout(1, reference_row)
        self.sample_controls = QWidget()
        sample_row = QHBoxLayout(self.sample_controls)
        sample_row.setContentsMargins(0, 0, 0, 0)
        self.sample_info = QLabel("默认读取 3 条参考")
        self.sample_info.setProperty("role", "caption")
        self.sample_info.setWordWrap(True)
        self.sample_info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sample_row.addWidget(self.sample_info, 1)
        self.sample_more_btn = QAction("补至 5 条", self)
        self.sample_more_btn.triggered.connect(lambda: self._reload_reference(limit=5))
        self.sample_previous_btn = QAction("上一组", self)
        self.sample_previous_btn.triggered.connect(
            lambda: self._reload_reference(offset=max(0, self._sample_offset - self._sample_limit)))
        self.sample_next_btn = QAction("换一组", self)
        self.sample_next_btn.triggered.connect(
            lambda: self._reload_reference(offset=self._sample_offset + self._sample_limit))
        self.sample_options_btn = self._options_button(
            "更多样本", (self.sample_more_btn, self.sample_previous_btn, self.sample_next_btn))
        sample_row.addWidget(self.sample_options_btn)
        editor.insertWidget(2, self.sample_controls)
        actions.addStretch(1)
        actions.addWidget(self.binding_options_btn)
        actions.addWidget(self.apply_binding_btn)
        self.pair_status = QLabel("选择来源字段和目标列，加入临时测试组；测试通过后再确认绑定")
        self.pair_status.setWordWrap(True)
        self.pair_status.setAlignment(Qt.AlignCenter)
        editor_scroll = self.mapping_scroll = _ProofreadOptionsScroll()
        editor_scroll.setFrameShape(QFrame.NoFrame)
        editor_scroll.setWidgetResizable(True)
        editor_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        editor_scroll.setMinimumHeight(80)
        editor_scroll.setWidget(self.mapping_editor)
        editor_shell = QWidget()
        editor_box = QVBoxLayout(editor_shell)
        editor_box.setContentsMargins(0, 0, 0, 0)
        editor_box.addWidget(editor_scroll, 1)
        editor_box.addWidget(self.pair_status)
        editor_box.addLayout(actions)
        listing = QWidget()
        box = QVBoxLayout(listing)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        box.addWidget(QLabel("临时测试组 · 测试通过后再确认绑定"))
        box.addWidget(table, 1)
        box.addLayout(self._pager(key, callback))
        return _ProofreadMappingSplitter(editor_shell, listing, self.mapping_editor)

    @staticmethod
    def _node_id(*parts):
        return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _field_sample_caption(field):
        state = field.get("sample_state")
        if state == "missing" or not field.get("present"):
            return "本组未提供"
        if state == "empty" or field.get("sample") in (None, ""):
            return "实际为空"
        return _text(field.get("sample"))

    @staticmethod
    def _field_type_caption(field):
        declared = {
            "string": "文本", "integer": "整数", "number": "数字",
            "boolean": "布尔", "array": "数组", "object": "对象",
            "datetime": "日期时间", "date": "日期",
        }.get(field.get("type"), field.get("type"))
        label = (declared if field.get("origin") == "template" else field.get("kind")) or declared or "类型待识别"
        return str(label) + (f" · {field['unit']}" if field.get("unit") else "")

    @staticmethod
    def _dataset_caption(data):
        name = data.get("display_name") or data.get("name") or data.get("id") or "未命名数据集"
        status = data.get("status")
        if status == "deferred":
            return f"{name} · 点击读取参考"
        count = len(data.get("rows") or [])
        state = {
            "empty": "无数据", "missing": "待采集", "error": "读取失败",
            "skipped": "已跳过", "unsupported": "待接入",
            "missing_dependency": "缺少读取组件", "metadata": "仅属性",
        }.get(status)
        if state:
            return f"{name} · {state}"
        return f"{name} · {count} {'条参考' if data.get('reference_only') else '行'}"

    @staticmethod
    def _dataset_aliases(data):
        return {str(value) for value in (data.get("id"), data.get("legacy_dataset_id"),
                *(data.get("legacy_dataset_ids") or [])) if value}

    def _sync_sample_controls(self):
        dataset = self.dataset_combo.currentData() or {}
        enabled = (self._business_request is None and bool(dataset.get("reference_only"))
                   and dataset.get("status") != "deferred")
        self.sample_controls.setVisible(enabled)
        count = len(dataset.get("rows") or [])
        offset = dataset.get("sample_offset", self._sample_offset)
        self.sample_info.setText(
            f"参考 {count} / {self._sample_limit} 条"
            + (f" · 从第 {offset + 1} 条开始" if offset else "")
            + ("；无样例可保存草稿" if not count else ""))
        self.sample_info.setToolTip("参考数量只影响本窗口配置与测试；正式录入仍使用实际选择的完整记录")
        self.sample_more_btn.setEnabled(enabled and not self._busy and self._sample_limit == 3)
        self.sample_previous_btn.setEnabled(enabled and not self._busy and self._sample_offset > 0)
        has_more = (dataset.get("sample") or {}).get("has_more", count >= self._sample_limit)
        self.sample_next_btn.setEnabled(enabled and not self._busy and bool(has_more))

    def _render_navigation(self):
        source_id = self.source_combo.currentData() or ""
        dataset = self.dataset_combo.currentData() or {}
        dataset_id = dataset.get("id") or ""
        catalog = list(self._catalog)
        if self._business_request is not None:
            catalog = []
        if source_id and not any(item.get("id") == source_id for item in catalog):
            catalog.append({"id": source_id,
                            "label": dataset.get("source_name") or self.source_combo.currentText(),
                            "function_path": dataset.get("function_path") or "当前会话"})
        roots, groups = [], {}
        for entry in catalog:
            sid = entry["id"]
            path = [part.strip() for part in str(entry.get("function_path") or "业务来源").split("→")
                    if part.strip()]
            children = roots
            for depth, part in enumerate(path[:-1]):
                group_id = self._node_id("function", *path[:depth + 1])
                if group_id not in groups:
                    group = {"id": group_id, "text": part, "payload": {}, "children": []}
                    children.append(group)
                    groups[group_id] = group
                children = groups[group_id]["children"]
            availability = {"available": "有数据", "empty": "无数据",
                            "metadata": "仅属性", "unchecked": "待检查",
                            "error": "读取失败"}.get(entry.get("availability"), "待检查")
            source = {"id": self._node_id("source", sid),
                      "text": f"{path[-1] if path else entry.get('label') or sid} · {availability}",
                      "detail": f"{entry.get('label') or sid}\n{entry.get('function_path') or ''}"
                                f"\n{availability} · {entry.get('message') or '选择后读取字段与参考样例'}",
                      "payload": {"kind": "source", "source_id": sid}, "children": []}
            children.append(source)
            if sid != source_id:
                continue
            for data in self._datasets:
                did = data.get("id") or ""
                dataset_parent = source["children"]
                for depth, part in enumerate(data.get("navigation_path") or []):
                    branch_id = self._node_id("source-folder", sid, *data["navigation_path"][:depth + 1])
                    if branch_id not in groups:
                        branch = {"id": branch_id, "text": part, "payload": {}, "children": []}
                        dataset_parent.append(branch)
                        groups[branch_id] = branch
                    dataset_parent = groups[branch_id]["children"]
                node = {"id": self._node_id("dataset", sid, did),
                        "text": self._dataset_caption(data),
                        "detail": f"{data.get('name') or did}\n{data.get('format') or ''} · {data.get('message') or ''}",
                        "payload": {"kind": "dataset", "source_id": sid, "dataset_id": did},
                        "children": []}
                dataset_parent.append(node)
                if did != dataset_id:
                    continue
                field_nodes = {}
                for field in self._fields:
                    key = field["key"]
                    label = field.get("label") or key
                    field_type = self._field_type_caption(field)
                    sample = self._field_sample_caption(field)
                    origin = "固定字段" if field.get("origin") == "template" else "样例发现字段"
                    field_nodes[key] = {"id": self._node_id("source-field", sid, did, key),
                        "text": f"{label.split(' / ')[-1]} [{field_type}] · {sample}",
                        "detail": f"{label} [{key}]\n类型：{field_type} · {origin}"
                                  f" · 本组提供 {field.get('present', 0)}/{field.get('total', 0)}"
                                  f"\n参考：{sample}"
                                  + (f"\n模板版本：{field['template_version']}" if field.get("template_version") else "")
                                  + (f"\n{field['semantic_note']}" if field.get("semantic_note") else ""),
                        "payload": {"kind": "source-field", "key": key}, "children": []}
                for key, field_node in field_nodes.items():
                    parent_key = key.rsplit("/", 1)[0]
                    parent = field_nodes.get(parent_key, node)
                    parent["children"].append(field_node)
        selected_source = (self._node_id("source-field", source_id, dataset_id, self._source_field_key)
                           if self._source_field_key else
                           self._node_id("dataset", source_id, dataset_id) if dataset_id else
                           self._node_id("source", source_id))
        self.source_browser.set_nodes(roots, selected_id=selected_source)
        documents, document_nodes = [], {}
        current = self.target_combo.currentData() or {}
        for target in self._targets:
            doc_key, tab_id = target.get("doc_key") or "", target.get("tab_id") or ""
            if doc_key not in document_nodes:
                doc = {"id": self._node_id("document", doc_key),
                       "text": target.get("doc_name") or doc_key, "detail": f"文档 ID：{doc_key}",
                       "payload": {}, "children": []}
                document_nodes[doc_key] = doc
                documents.append(doc)
            scope = self._scope_caption(target)
            table = {"id": self._node_id("target", doc_key, tab_id),
                     "text": f"{target.get('tab_name') or '未命名表'} · {scope}",
                     "detail": f"{target.get('tab_name') or '未命名表'}\n表 ID：{tab_id}\n{scope} · 使用本地快照",
                     "payload": {"kind": "target", "doc_key": doc_key, "tab_id": tab_id}, "children": []}
            document_nodes[doc_key]["children"].append(table)
            for field in target.get("columns") or []:
                fid = str(field.get("fieldID") or field.get("id") or "")
                image = self._business_request is not None and int(field.get("fieldType") or 0) == 5
                title = field.get("fieldTitle") or field.get("name") or fid
                table["children"].append({"id": self._node_id("target-field", doc_key, tab_id, fid),
                    "text": f"{title}（附件专用）" if image else str(title),
                    "detail": f"{title}\n列 ID：{fid}\n表 ID：{tab_id}",
                    "payload": {"kind": "target-field", "doc_key": doc_key,
                                "tab_id": tab_id, "field_id": fid, "attachment": image}})
        selected_target = self._node_id("target", current.get("doc_key") or "", current.get("tab_id") or "")
        if self._target_field_id:
            selected_target = self._node_id("target-field", current.get("doc_key") or "",
                                            current.get("tab_id") or "", self._target_field_id)
        self.target_browser.set_nodes(documents, selected_id=selected_target)

    def _source_node_selected(self, node):
        if self._busy or self._loading or self._closed:
            return
        kind = node.get("kind")
        if kind == "source-field":
            self._select_source_field(node.get("key") or "")
            return
        if self._business_request is not None:
            return
        if kind == "source":
            index = self.source_combo.findData(node.get("source_id"))
            if index >= 0 and index != self.source_combo.currentIndex():
                if not self._allow_mapping_navigation():
                    return
                self.source_combo.setCurrentIndex(index)
        elif kind == "dataset" and node.get("source_id") == self.source_combo.currentData():
            index = next((i for i, data in enumerate(self._datasets)
                          if data.get("id") == node.get("dataset_id")), -1)
            if index >= 0 and index != self.dataset_combo.currentIndex():
                if not self._allow_mapping_navigation():
                    return
                self.dataset_combo.setCurrentIndex(index)

    def _target_node_selected(self, node):
        if self._busy or self._loading or self._closed or node.get("kind") not in {"target", "target-field"}:
            return
        current = self.target_combo.currentData() or {}
        identity = (node.get("doc_key"), node.get("tab_id"))
        if identity != (current.get("doc_key"), current.get("tab_id")):
            if self._business_request is not None:
                return
            if not self._allow_mapping_navigation():
                return
            index = next((i for i, target in enumerate(self._targets)
                          if (target.get("doc_key"), target.get("tab_id")) == identity), -1)
            if index < 0:
                return
            self.target_combo.setCurrentIndex(index)
        if node.get("kind") == "target-field":
            if node.get("attachment"):
                self.status.setText("图片请在上方封面图或评论区图片目标中选择，标量字段不使用附件列")
                return
            self._manual_target_field = (*identity, str(node.get("field_id") or ""))
            self._pending_target_field = self._manual_target_field
            if self._grid_active and self._busy and QApplication.mouseButtons() & Qt.LeftButton:
                # 跨表会重建右树，等来源载入后再聚焦本次点击的行号框。
                self._grid_focus_request = self._manual_target_field
            if not self._busy:
                self._sync_mapping_editor()
                if self._grid_active and self._has_mapping_draft() and self._preview:
                    self._invalidate("目标单元格已变化，请更新测试项并重新核对")

    def _focus_selected_grid_row(self, *_args):
        # 同一列再次点击时没有 currentItemChanged，仍应能直接覆盖行号。
        if self._closed or not self._grid_active:
            return
        node = self.target_browser.current_payload()
        if node.get("kind") == "target-field":
            self._grid_focus_request = (node.get("doc_key"), node.get("tab_id"), node.get("field_id"))
            if not self._busy:
                self._finish_grid_focus()

    def _finish_grid_focus(self):
        requested, self._grid_focus_request = self._grid_focus_request, None
        if not requested or self._closed or self._busy or not self._grid_active:
            return
        target = self.target_combo.currentData() or {}
        if requested != (target.get("doc_key"), target.get("tab_id"), self.grid_editor.selected_column()):
            return
        self.detail_tabs.setCurrentIndex(0)
        self.mapping_scroll.verticalScrollBar().setValue(0)
        self.workspace_scroll.ensureWidgetVisible(self.grid_editor, 0, 12)
        self.grid_editor.focus_row()

    def _select_source_field(self, key, *, prefer_target=True):
        if key not in {field["key"] for field in self._fields} and key not in self._bindings:
            return
        if not prefer_target:
            self._grid_pending = False
            self._manual_target_field = self._pending_target_field = None
            self._editor_state = None
        if key != self._source_field_key:
            self._allow_mapping_navigation()
            if key in self._trial_bindings or key in self._bindings:
                self._grid_pending = False
        # Only an explicit right-side choice carries into another field.
        # A completed pair must not become the next field's draft.
        if self._manual_target_field:
            self._pending_target_field = self._manual_target_field
            self._manual_target_field = None
        self.value_row.blockSignals(True)
        self.value_row.setMaximum(max(1, len(self._active_dataset().get("rows") or [])))
        self.value_row.setValue(min(self.value_row.value(), self.value_row.maximum()))
        self.value_row.blockSignals(False)
        self._source_field_key = key
        self._sync_mapping_editor()
        self.source_browser.select_node(self._node_id("source-field", self.source_combo.currentData() or "",
            (self.dataset_combo.currentData() or {}).get("id") or "", key))
        self.detail_tabs.setCurrentIndex(0)
        self.binding_table.blockSignals(True)
        self.binding_table.clearSelection()
        for row in range(self.binding_table.rowCount()):
            item = self.binding_table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == key:
                self.binding_table.selectRow(row)
                break
        self.binding_table.blockSignals(False)

    def _allow_mapping_navigation(self):
        if self._has_mapping_draft():
            self._editor_state = None
            self.status.setText("已切换浏览位置；上一字段未应用的选择未保存，已建立的对应关系保留")
        return True

    def _discard_mapping_draft(self):
        if self._busy:
            return
        self._grid_pending = False
        self._manual_target_field = self._pending_target_field = None
        self._editor_state = None
        self._sync_mapping_editor()
        self._render_navigation()
        self.status.setText("已撤销当前未应用的选择，已建立的对应关系保持原值")

    def _sync_grid_mode(self, target):
        active = target.get("kind") == "grid" and self._business_request is None
        if self._grid_active != active:
            self._grid_active = active
            self._grid_pending = False
            self.grid_editor.set_active(active)
            self.mapping_target.setVisible(not active)
            self.target_heading.setText("B 目标单元格" if active else "B 腾讯目标列")
            self.binding_options_btn.setToolTip("批量核对可选择「按来源列定位」" if active else "")
            self.record_options.setVisible(not active)
            self.match_title.setText("单元格核对" if active else "行匹配设置")
            self.match_options_scroll.setMinimumHeight(64 if active else 100)
            self.detail_tabs.setTabText(2, "单元格差异" if active else "行匹配 / 差异")
            self.match_btn.setText("核对单元格" if active else "开始行匹配")
            self.match_setup_btn.setText("查看差异" if active else "设置行匹配")
            self.existing_value_label.setToolTip("按原表坐标读取本地快照中的单元格" if active else
                "选择右侧目标列即可查看最多 3 条本地快照样例；唯一匹配后显示匹配行已有值")
            self.result_table.setHorizontalHeaderLabels(
                ("来源行", "单元格", "来源值", "拟改值", "校对结果") if active else
                ("行号", "行名称", "A来源值", "最终字段数据", "校对结果"))
            self.action_table.setHorizontalHeaderLabels(
                ("来源行", "预览结果", "单元格", "原值 → 拟改值") if active else
                ("行号", "录入操作", "对应匹配值", "差异说明"))
            self.trial_table.horizontalHeaderItem(2).setText("目标单元格" if active else "目标列")
            self.binding_table.horizontalHeaderItem(2).setText("目标单元格" if active else "B 腾讯目标列")
            if not active:
                self.value_row.setToolTip("切换来源记录，同时查看完整原值、当前规则值与目标快照；不改变已核对状态")
        if active:
            self.grid_editor.configure(target, self._fields)

    def _reference_row_changed(self):
        if self._grid_active and not self.grid_editor.dynamic and not self._loading:
            self._coordinate_changed()
        else:
            self._refresh_pair_values()

    def _coordinate_changed(self):
        if not self._grid_active or self._editing_pair or self._loading:
            return
        self._grid_pending = True
        self._manual_target_field = self._pending_target_field = None
        self._target_field_id = self.grid_editor.selected_column()
        target = self.target_combo.currentData() or {}
        self._select_target_node(target)
        if self._preview is not None or self._rule_test is not None:
            self._invalidate("单元格定位已变化，请更新测试项并重新核对")
        self._mapping_draft_changed()

    def _destination(self):
        return (self.grid_editor.selection(self.value_row.value()) if self._grid_active else
                {"target": self._target_field_id})

    def _select_target_node(self, target):
        identity = (target.get("doc_key") or "", target.get("tab_id") or "")
        if self._target_field_id:
            self.target_browser.select_node(self._node_id("target-field", *identity, self._target_field_id))
        elif self._grid_active:
            self.target_browser.select_node(self._node_id("target", *identity))

    def _sync_mapping_editor(self):
        key = self._source_field_key
        field = next((field for field in self._fields if field["key"] == key), {})
        binding = self._trial_bindings.get(key) or self._bindings.get(key) or {}
        target = self.target_combo.currentData() or {}
        state = (self.source_combo.currentData(), (self.dataset_combo.currentData() or {}).get("id"),
                 target.get("doc_key"), target.get("tab_id"), key, _text(binding))
        self._editing_pair = True
        if state != self._editor_state:
            self._editor_state = state
            self._target_field_id = str(binding.get("target") or "")
            if self._grid_active and not self._grid_pending:
                self.grid_editor.restore(binding)
                if "source_row" in binding:
                    self.value_row.blockSignals(True)
                    self.value_row.setMaximum(max(1, len(self._active_dataset().get("rows") or [])))
                    self.value_row.setValue(binding["source_row"])
                    self.value_row.blockSignals(False)
            self.rule_combo.setCurrentIndex(max(0, self.rule_combo.findData(binding.get("rule") or "original")))
            self.rule_argument.setText(str(binding.get("argument") or ""))
            self.rule_replacement.setText(str(binding.get("replacement") or ""))
        # Rendering may select the first source automatically. Keep a manual
        # target until the user chooses a source or explicitly ends the draft.
        columns = target.get("columns") or []
        pending = self._manual_target_field or self._pending_target_field
        if (pending and pending[:2] == (target.get("doc_key"), target.get("tab_id"))
                and any(str(column.get("fieldID") or column.get("id")) == pending[2]
                        for column in columns)):
            self._target_field_id = pending[2]
            if self._grid_active:
                self.grid_editor.choose_column(pending[2])
            self._pending_target_field = None
        elif self._manual_target_field:
            self._manual_target_field = self._pending_target_field = None
        if self._grid_active:
            self._target_field_id = self.grid_editor.selected_column()
        column = next((column for column in target.get("columns") or []
                       if str(column.get("fieldID") or column.get("id")) == self._target_field_id), {})
        self.mapping_source.setText(field.get("label") or key)
        source_tip = field.get("label") or service.automatic_source_label(
            key, (self.dataset_combo.currentData() or {}).get("source_id"))
        if not str(key).startswith("/原自动获取/"):
            source_tip += f" [{key}]"
        self.mapping_source.setToolTip(
            f"{source_tip}\n{self._field_type_caption(field)}"
            + (f"\n{field['semantic_note']}" if field.get("semantic_note") else ""))
        title = column.get("fieldTitle") or column.get("name") or self._target_field_id
        self.mapping_target.setText(str(title))
        self.mapping_target.setToolTip(f"{title} [{self._target_field_id}]")
        self._select_target_node(target)
        self._editing_pair = False
        self._mapping_draft_changed()

    def _has_mapping_draft(self):
        if not self._source_field_key or not (self._target_field_id or self._grid_active):
            return False
        binding = self._trial_bindings.get(self._source_field_key) or self._bindings.get(self._source_field_key) or {}
        destination = self._destination()
        if self._grid_active and not binding and not destination["target"]:
            return False
        return (any(binding.get(k) != v for k, v in destination.items())
                or (binding.get("rule") or "original") != self.rule_combo.currentData()
                or str(binding.get("argument") or "") != self.rule_argument.text()
                or (self.rule_combo.currentData() == "regex_replace"
                    and str(binding.get("replacement") or "") != self.rule_replacement.text()))

    def _mapping_draft_changed(self, *_args):
        rule = self.rule_combo.currentData()
        self.replacement_row.setVisible(rule == "regex_replace")
        self.rule_argument.setMaxLength(1024 if rule in {"regex_extract", "regex_replace"} else 32767)
        self.rule_argument.setPlaceholderText(
            r"正则表达式，例如 (\d{4}-\d{2}-\d{2})" if rule in {"regex_extract", "regex_replace"}
            else "规则参数（可留空）")
        self.rule_argument.setToolTip(
            r"支持 |、+、*、\d 和分组；提取首次匹配的第一捕获组，无捕获组则取完整匹配。可用 (?im) 设置忽略大小写和多行。"
            if rule in {"regex_extract", "regex_replace"} else
            "数组分隔符、日期格式或空值默认值；完整结果以测试对应为准")
        if self._editing_pair:
            return
        binding = self._trial_bindings.get(self._source_field_key) or self._bindings.get(self._source_field_key)
        dirty = self._has_mapping_draft()
        if (dirty and self.sender() in (self.rule_combo, self.rule_argument, self.rule_replacement)
                and (self._preview is not None or self._rule_test is not None)):
            self._invalidate("规则已编辑，请先更新测试项，再重新测试")
        self.pair_status.setText(
            "当前选择尚未加入测试组；加入后可继续添加其它字段，再统一测试" if dirty else
            "测试项已保存；点击「测试临时组」查看结果，完整匹配通过后再绑定" if self._source_field_key in self._trial_bindings else
            "当前字段已绑定；调整后需重新加入测试组并测试，可在「已绑定 / 历史」查看" if binding else
            "选择来源字段和目标列，加入临时测试组")
        if self._grid_active:
            self.pair_status.setText(self.grid_editor.problem() or (
                "选择左侧提供拟改值的来源字段" if not self._source_field_key else
                "每条来源记录定位一个单元格，重复坐标需先处理" if self.grid_editor.dynamic else
                "只使用当前参考记录，切换后需重新核对"))
            self.value_row.setToolTip("切换参考记录查看对应坐标" if self.grid_editor.dynamic else
                                      "指定单元格只取本条记录，切换后需更新测试项")
        self.apply_binding_btn.setText("更新测试项" if self._source_field_key in self._trial_bindings else "加入测试组")
        self.apply_binding_btn.setToolTip("保存当前字段和规则到临时组；点击旁边「测试临时组」执行测试")
        self.apply_binding_btn.setEnabled(not self._busy and dirty)
        self.remove_binding_btn.setText("移出测试组" if self._source_field_key in self._trial_bindings else "取消绑定")
        self.remove_binding_btn.setEnabled(not self._busy and bool(binding))
        self.discard_binding_btn.setVisible(dirty)
        self._refresh_pair_values()
        self._update_buttons()

    def _refresh_pair_values(self, *_args):
        self._reference_revision += 1
        self._reference_timer.stop()
        self._reference_pending = None
        dataset = self._active_dataset()
        records = (self._preview or {}).get("details") or []
        count = len(dataset.get("rows") or [])
        self.value_row.blockSignals(True)
        self.value_row.setMaximum(max(1, count))
        self.value_row.setVisible(bool(count))
        self.value_row.blockSignals(False)
        binding = self._trial_bindings.get(self._source_field_key) or self._bindings.get(self._source_field_key) or {}
        target = self.target_combo.currentData() or {}
        column = next((column for column in target.get("columns") or []
                       if str(column.get("fieldID") or column.get("id")) == str(binding.get("target"))), {})
        title = column.get("fieldTitle") or column.get("name") or ""
        generated = bool(not self._grid_active and records and binding and not self._has_mapping_draft())
        self.source_value_label.setText("已抓取原值（完整）")
        self.final_value_label.setText("待录入值（已生成）" if generated else "待录入值（规则参考）")
        if generated:
            record = records[min(self.value_row.value() - 1, len(records) - 1)]
            self.source_value.setPlainText(_text((record.get("source") or {}).get(title)))
            final = record.get("final") or {}
            self.final_value.setPlainText(_text(final[title]) if title in final else
                "此行未生成该列的最终值，请查看逐行结果中的错误")
        else:
            self.source_value.setPlainText("正在读取当前行完整原值…" if count else "尚未读取来源记录")
            self.final_value.setPlainText("正在计算当前规则参考值…" if count else "先读取来源并选择字段")
        self.existing_value_label.setText("目标表已有值")
        self.existing_value.setPlainText("正在核对目标快照…" if self._target_field_id else
                                         "先从右侧选择目标列，即可查看已有值")
        self.reference_info.setText("正在读取字段参考…" if count else "尚无来源记录，请先读取来源")
        destination = self._destination()
        if self._grid_active:
            self.final_value_label.setText("拟改值（规则参考）")
            self.existing_value_label.setText("单元格原值")
            problem = self.grid_editor.problem()
            if problem:
                self.source_value.clear()
                self.final_value.clear()
                self.existing_value.setPlainText("尚未定位")
                self.reference_info.setText("本地快照：" + str(target.get("fetched_at") or "时间未记录"))
                return
            self.existing_value.setPlainText("正在核对目标快照…")
        if not count or not self._source_field_key:
            self.source_value.setPlainText("先从左侧选择来源字段" if count else "本组未提供参考记录")
            self.final_value.setPlainText("选择字段与目标列后显示规则参考值")
            self.reference_info.setText(f"已读取 {count} 行，请选择来源字段与目标列" if count else
                "账号筛选范围内没有记录，请重新选择来源账号" if self._account_filter else
                "固定字段已列出；可配置并保存草稿，补充真实样例后再测试绑定" if self._fields else
                "尚无来源记录，请先读取来源")
            if self._grid_active and self.grid_editor.dynamic:
                self.existing_value.setPlainText("需要来源记录才能定位单元格")
            elif destination["target"]:
                self._reference_pending = (self._reference_revision, dataset, None, target,
                                           "", self.value_row.value(), False, destination["target"])
                self._reference_timer.start(120)
            return
        plan = self._plan(include_trials=True)
        if not generated:
            draft = {"source": self._source_field_key, **destination,
                     "rule": self.rule_combo.currentData() or "original",
                     "argument": self.rule_argument.text(), "replacement": self.rule_replacement.text()}
            plan["bindings"] = [b for b in plan["bindings"] if b["source"] != self._source_field_key] + [draft]
        self._reference_pending = (self._reference_revision, dataset, plan, target,
                                   self._source_field_key, self.value_row.value(), generated, self._target_field_id)
        self._reference_timer.start(120)

    def _render_target_reference(self, result):
        matched = result["target_state"] == "matched"
        self.existing_value_label.setText("匹配行已有值" if matched else "目标列样例（非匹配行）")
        if self._grid_active:
            address = result.get("address") or ""
            self.existing_value_label.setText(f"{address} 原值" if matched else "单元格原值")
            if not matched:
                self.existing_value.setPlainText("尚未定位")
                return result.get("target_message") or "请检查当前记录的列标与行号"
        values = result.get("target_values") or []
        self.existing_value.setPlainText("\n".join(
            ("" if matched else f"样例 {i}：") + (_text(value) or "（空值）")
            for i, value in enumerate(values, 1)) if values else "本地快照中该列没有可用参考值")
        snapshot = result.get("snapshot_at") or "时间未记录"
        if self._grid_active:
            return f"本地快照：{snapshot}"
        return f"{result['target_message']} · 本地快照：{snapshot}"

    def _load_pair_reference(self):
        if self._closed or self._reference_running or self._reference_pending is None:
            return
        revision, dataset, plan, target, source, row_no, generated, field_id = self._reference_pending
        self._reference_pending = None
        self._reference_running = True

        def done(result, error):
            self._reference_running = False
            if self._closed:
                return
            if revision == self._reference_revision:
                if error:
                    if plan is not None and not generated:
                        self.source_value.clear()
                        self.final_value.setPlainText("参考值读取失败，请重读来源后重试")
                    self.existing_value.setPlainText("目标参考值未确认")
                    self.reference_info.setToolTip("")
                    self.reference_info.setText("目标参考读取失败，请重选目标列或刷新本地快照" if plan is None else
                                                "字段参考读取失败，请重读来源后重试")
                elif plan is None:
                    self.reference_info.setToolTip("")
                    self.reference_info.setText(self._render_target_reference(result))
                else:
                    raw = result.get("source")
                    source_state = result.get("source_state")
                    self.source_value.setToolTip("实际来源字段：" + str(result.get("source_path") or source))
                    self.source_value.setPlainText(
                        "（本条记录未提供此字段）" if source_state == "missing" else
                        "（实际为空）" if source_state == "empty" or raw is None or raw == "" else _text(raw))
                    if not generated:
                        self.final_value.setPlainText(result.get("error") or
                            (_text(result["final"]) if result.get("final") is not None and result["final"] != ""
                             else "（空值；不会清空目标已有值）"))
                    target_message = self._render_target_reference(result)
                    name = result.get('row_name') or '未设置行名称'
                    self.reference_info.setToolTip(name)
                    name = name[:80] + ("…" if len(name) > 80 else "")
                    message = (f"第 {row_no} / {result['row_count']} 行 · {name}\n"
                               f"{target_message}")
                    if self._grid_active:
                        message = f"来源第 {row_no} / {result['row_count']} 条 · {target_message}"
                    if result.get("deferred"):
                        message += "\n目标选项不完整，待录入页面实时校验"
                    self.reference_info.setText(message)
            if self._reference_pending is not None:
                self._reference_timer.start(0)

        work = (lambda: service.target_reference(target, field_id)) if plan is None else (
            lambda: service.field_reference(dataset, plan, target, source, row_no=row_no))
        if run_bg(work,
                  done, owner=self.page) is None:
            done(None, RuntimeError("参考任务未启动"))

    def _bind_selected(self):
        if self._busy or not self._has_mapping_draft():
            return
        key, destination = self._source_field_key, self._destination()
        fid = destination["target"]
        if key not in {field["key"] for field in self._fields}:
            self.status.setText("来源字段已失效，请重读来源后选择")
            return
        columns = (self.target_combo.currentData() or {}).get("columns") or []
        column = next((column for column in columns
                       if str(column.get("fieldID") or column.get("id")) == fid), None)
        if self._grid_active:
            problem = self.grid_editor.problem()
            if problem:
                self.status.setText(problem)
                return
            # 多个列标来源有可能解析到同一地址，统一在完整预览时逐格核验。
            self._grid_pending = False
        elif column is None or (self._business_request is not None and int(column.get("fieldType") or 0) == 5):
            self.status.setText("请选择有效的腾讯目标列；图片使用单独的附件对应")
            return
        elif any(str(binding.get("target")) == fid and source != key
               for source, binding in self._bindings.items()):
            self.status.setText("此目标列已有其它来源绑定，请在「已绑定 / 历史」取消原绑定后再测试")
            return
        elif any(str(b.get("target")) == fid and source != key for source, b in self._trial_bindings.items()):
            self.status.setText("此目标列已在临时测试组中，请先移出原测试项")
            return
        self._trial_bindings[key] = {"source": key, **destination,
                               "rule": self.rule_combo.currentData() or "original",
                               "argument": self.rule_argument.text(), "replacement": self.rule_replacement.text()}
        field = next(field for field in self._fields if field["key"] == key)
        self._trial_bindings[key].update({name: field[name] for name in
            ("canonical_key", "template_id", "template_version") if field.get(name)})
        self._manual_target_field = self._pending_target_field = None
        self._complete_matching_from_bindings()
        self._invalidate("测试项已保存；点击「测试临时组」查看结果，或继续添加字段")
        self._render_bindings()

    def _unbind_selected(self):
        if self._busy:
            return
        self._grid_pending = False
        if self._source_field_key in self._trial_bindings:
            self._trial_bindings.pop(self._source_field_key)
            message = "已移出临时测试组，原有绑定保留"
        elif self._source_field_key in self._bindings:
            self._bindings.pop(self._source_field_key)
            message = "字段绑定已取消"
        else:
            return
        self._manual_target_field = self._pending_target_field = None
        self._invalidate(message)
        self._render_bindings()

    def _confirm_trial_bindings(self):
        if (self._busy or self._has_mapping_draft() or not self._preview or not self._trial_bindings
                or self._preview.get("errors")):
            return
        preview, revision, plan = self._preview, self._revision, self._plan(include_trials=True)
        dataset, target = self.dataset_combo.currentData(), self.target_combo.currentData()
        request = copy.deepcopy(self._business_request)
        def work():
            if request is not None:
                business.validate_handoff(preview, cancel=self._cancel.is_set)
                if preview.get("plan") != service._clean(plan):
                    raise service.ProofreadError("测试后的对应已变化，请重新测试")
                return plan["bindings"]
            return service.confirm_bindings(preview, dataset=dataset, plan=plan, target=target,
                                            cancel=self._cancel.is_set)
        def done(bindings):
            if revision != self._revision:
                return
            count = len(self._trial_bindings)
            self._bindings = {b["source"]: dict(b) for b in bindings}
            self._trial_bindings = {}
            self._manual_target_field = self._pending_target_field = None
            self._editor_state = None
            self._render_bindings()
            self._update_buttons()
            self.detail_tabs.setCurrentIndex(3)
            session_only = self.source_combo.currentData() == "bridge-context"
            self.status.setText(f"已确认 {count} 项绑定；可继续配置或关闭校对" if request or session_only
                                else f"已确认 {count} 项绑定；可继续配置，或保存并退出")
            choice = QMessageBox(self)
            choice.setWindowTitle("绑定已确认")
            choice.setText(f"已确认 {count} 项绑定，接下来？")
            keep = choice.addButton("继续配置", QMessageBox.AcceptRole)
            leave = choice.addButton(
                "返回录入" if request else "完成并关闭" if session_only else "保存并退出",
                QMessageBox.ActionRole)
            choice.setDefaultButton(keep)
            choice.setEscapeButton(keep)
            choice.exec()
            if choice.clickedButton() is leave:
                if request:
                    self.proof_check.setChecked(True)
                    self._handoff()
                elif session_only:
                    self.window().hide()
                else:
                    self._save_plan(close_after=True)
        self._run(work, done, "正在核验临时测试结果并确认绑定…")

    def _run(self, work, done, message, *, failed=None):
        if self._busy or self._closed:
            return False
        self._cancel.clear()
        scope_generation = getattr(self, "_scope_generation", 0)
        self._set_busy(True)
        self.status.setText(message)
        self.workflow_state.setText("进行中：" + message.rstrip(".…"))
        self.progress.setToolTip(message)

        def report_failure(reason):
            if failed is not None:
                failed(reason)
            else:
                self.status.setText(reason)
            self.workflow_state.setText("未完成：" + reason)

        def finished(result, error):
            if self._closed:
                return
            self._set_busy(False)
            if scope_generation != getattr(self, "_scope_generation", 0):
                report_failure("子表授权已变化，旧测试结果已失效，请重新测试")
                return
            if self._cancel.is_set():
                self._pending_target_field = None
                report_failure("任务已取消")
                return
            if error:
                self._pending_target_field = None
                report_failure(f"任务未完成：{error}")
                return
            try:
                done(result)
            except Exception as exc:  # noqa: BLE001 - 保留已读内容及重试入口
                report_failure(f"任务未完成：{exc}")

        if run_bg(work, finished, owner=self.page) is None:
            self._set_busy(False)
            report_failure("任务未启动，请重试")
            return False
        return True

    def _set_busy(self, busy):
        self._busy = busy
        for widget in self._widgets:
            widget.setEnabled(not busy)
        self._sync_mode_controls()
        self.progress.setVisible(busy)
        self.cancel_btn.setVisible(busy)
        self._update_buttons()

    def _sync_mode_controls(self):
        fixed = self._business_request is not None
        self.reload_btn.setText("重读来源" if self.source_combo.currentData() in {"local-file", "bridge-context"}
                                else "重读参考")
        self.matched_action_combo.setEnabled(not self._busy and not fixed)
        for widget in (self.plan_combo, self.plan_name, self.save_btn, self.delete_btn,
                       self.plan_name_action, self.plan_options_btn,
                       self.source_combo, self.dataset_combo, self.reload_btn,
                       self.target_combo, self.refresh_btn, self.file_btn,
                       self.account_field, self.accounts_btn):
            widget.setEnabled(not self._busy and not fixed)
        self.accounts_btn.setVisible(not fixed)
        self._sync_source_details()
        self.defaults_btn.setText("恢复本次默认" if fixed else "恢复原有默认")
        self.defaults_btn.setToolTip(
            "恢复本次业务请求已冻结的字段与附件对应" if fixed else
            "沿用原自动获取与字段对应作为当前默认；可调整后再保存方案")

    def _sync_test_actions(self):
        mapping_tab = self.detail_tabs.currentIndex() == 0
        destination = self.mapping_action_row if mapping_tab else self.action_row
        controls = (self.preview_btn, getattr(self, "close_buttons", None))
        if not mapping_tab:
            controls = controls[::-1]
        for index, control in enumerate(controls):
            if control is None or destination.indexOf(control) >= 0:
                continue
            self.mapping_action_row.removeWidget(control)
            self.action_row.removeWidget(control)
            if mapping_tab:
                destination.addWidget(control)
            else:
                destination.insertWidget(2 + index, control)
            control.show()

    def _update_buttons(self, *_args):
        self._sync_test_actions()
        self._sync_match_filter()
        self._sync_sample_controls()
        draft = self._has_mapping_draft()
        has_samples = bool(self._active_dataset().get("rows"))
        tested = (not self._busy and not draft and bool(self._preview)
                  and not bool((self._preview or {}).get("errors")))
        matching_tab = self.detail_tabs.currentIndex() == 2
        self.handoff_btn.setVisible(bool(self._preview) and bool(self._trial_bindings))
        self.handoff_btn.setEnabled(tested and bool(self._trial_bindings))
        returning = self._business_request is not None
        self.return_btn.setVisible(returning)
        self.proof_check.setVisible(returning)
        self.return_btn.setEnabled(
            returning and not self._busy and not draft and bool(self._preview)
            and bool((self.target_combo.currentData() or {}).get("writable"))
            and not self._trial_bindings and not bool((self._preview or {}).get("reference_only"))
            and not bool((self._preview or {}).get("errors"))
            and self.target_check.isChecked() and self.proof_check.isChecked())
        self.proof_check.setEnabled(not self._busy and not draft and self._preview is not None)
        self.preview_btn.setEnabled(not self._busy and not draft and has_samples)
        self.preview_btn.setVisible(not matching_tab)
        self.preview_btn.setText("测试临时组" if self._trial_bindings else "测试当前对应")
        self.preview_btn.setToolTip(
            "缺少真实样例，可先保存草稿；补充样例后再测试" if not has_samples else
            "请先将当前选择加入测试组" if draft else
            "核对目标单元格的原值和拟改值，仅使用本地快照" if self._grid_active else
            "缺少行匹配设置时先查看最多5条规则参考；点击「设置行匹配」补齐后开始匹配")
        self.match_setup_btn.setEnabled(not self._busy)
        self.match_setup_btn.setVisible(
            not matching_tab and bool(self._rule_test or self._preview))
        self.match_setup_btn.setToolTip("打开单元格差异" if self._grid_active else "打开「行匹配 / 差异」并定位第一个待补设置")
        self.match_btn.setEnabled(not self._busy and not draft and has_samples)
        self.match_btn.setToolTip(
            "请先将当前选择加入测试组" if draft else
            "缺少真实样例，可先保存草稿；补充样例后再匹配" if not has_samples else
            "按列标和原表行号核对单元格，仅使用本地快照" if self._grid_active else
            "按当前行名称、匹配字段和处理策略执行完整匹配；仅比对本地快照")
        missing = self._matching_requirements()
        self.match_target.setText("当前目标：" + self._matching_target_name())
        if missing and not draft and has_samples:
            self.match_btn.setToolTip(missing[0][0])
        self.match_hint.setText(
            "当前字段有未加入的修改，请先回到「临时测试组」更新测试项" if draft else
            "待补设置：\n" + "\n".join("• " + text for text, _ in missing)
            if missing else "按原表坐标核对本地快照，确认绑定只保存规则，不修改线上单元格。"
            if self._grid_active else "设置已齐全，点击「开始行匹配」查看记录差异")
        check_name = "单元格核对" if self._grid_active else "行匹配"
        if self._busy:
            reason = "任务进行中，请等待结束后确认绑定"
        elif draft:
            reason = "当前字段有未加入的修改，请先更新测试项并重新测试"
        elif not self._trial_bindings:
            reason = "当前没有待确认的测试项"
        elif not self._preview:
            reason = (f"{check_name}尚未开始：" + missing[0][0] if missing else
                      f"请点击「{self.match_btn.text()}」，通过后再确认绑定")
        elif self._preview.get("errors"):
            reason = f"{check_name}未通过，请修正结果中的错误后重新测试"
        else:
            reason = "确认本次通过测试的字段对应；成功后显示已绑定关系"
        self.handoff_btn.setToolTip(reason)
        problem = self.grid_editor.problem() if self._grid_active else ""
        if not self._busy:
            if self._grid_active and (draft or not (self._trial_bindings or self._bindings)):
                if problem or not self._source_field_key:
                    step = "步骤 1/3：选择拟改值来源和目标单元格"
                else:
                    step = f"步骤 1/3：核对原值和拟改值后，点击「{self.apply_binding_btn.text()}」"
            elif draft:
                step = "步骤 1/3：字段有未加入的修改，请先更新测试项"
            elif tested and self._trial_bindings:
                step = f"步骤 3/3：{check_name}已通过，可确认 {len(self._trial_bindings)} 项绑定"
            elif tested and self._bindings:
                step = f"已确认 {len(self._bindings)} 项绑定，可查看已绑定关系或继续配置"
            elif self._preview and self._preview.get("errors"):
                step = f"步骤 2/3：{check_name}未通过，请查看差异并调整"
            elif self._grid_active:
                step = (f"步骤 2/3：点击「{self.preview_btn.text()}」核对单元格原值和拟改值" if has_samples else
                        "暂无来源记录，可先保存草稿，补充样例后再核对单元格")
            elif self._rule_test and self._rule_test.get("errors"):
                step = "步骤 1/3：字段规则未通过，请查看错误并重新测试"
            elif self._rule_test:
                step = "步骤 2/3：字段规则已通过，请设置并开始行匹配"
            elif has_samples and (self._trial_bindings or self._bindings):
                step = ("行匹配待完成：" + missing[0][0] if missing else
                        "行匹配尚未执行，点击「开始行匹配」测试当前对应")
            else:
                step = "步骤 1/3：先加入字段并测试规则"
            self.workflow_state.setText(step)
        self.apply_binding_btn.setEnabled(not self._busy and draft and not problem)
        if problem:
            self.apply_binding_btn.setToolTip(problem)
        has_binding = (self._source_field_key in self._bindings
                       or self._source_field_key in self._trial_bindings)
        self.remove_binding_btn.setEnabled(not self._busy and has_binding)
        self.binding_options_btn.setVisible(self._grid_active or draft or has_binding)
        self.binding_options_btn.setEnabled(not self._busy)
        self.grid_editor.by_source_action.setEnabled(self._grid_active and not self._busy)
        saving_draft = bool(self._trial_bindings) or not self._preview or bool(self._preview.get("errors"))
        self.save_btn.setText("保存草稿" if saving_draft else "保存方案")
        self.save_btn.setToolTip("保存当前规则供下次继续；草稿需测试并确认绑定后才能用于录入"
                                 if saving_draft else "保存已确认的字段对应；下次载入仍需核对实际数据")
        self.save_btn.setEnabled(not self._busy and not draft
                                 and self._business_request is None
                                 and self._loaded_selection is not None)
        self.upload_plan_action.setEnabled(not self._busy and self._business_request is None
                                           and bool(self.target_combo.currentData()) and not self._grid_active)
        self.history_load_btn.setEnabled(not self._busy and bool(self.history_combo.currentData())
                                         and self._business_request is None)
        self.defaults_btn.setEnabled(not self._busy)
        self.discard_binding_btn.setEnabled(not self._busy and draft)
        for widget in (self.plan_combo, self.plan_name, self.plan_name_action, self.plan_options_btn,
                       self.delete_btn, self.reload_btn, self.refresh_btn,
                       self.file_btn, self.account_field, self.accounts_btn):
            widget.setEnabled(not self._busy and self._business_request is None)
        for widget in (self.source_options_btn, self.target_options_btn, self.sample_options_btn,
                       self.source_details_action, self.target_details_action):
            widget.setEnabled(not self._busy)
        primary = (self.apply_binding_btn if draft else
                   self.handoff_btn if self.handoff_btn.isEnabled() else
                   self.match_btn if matching_tab else
                   self.match_setup_btn if self.match_setup_btn.isVisibleTo(self) else
                   self.preview_btn)
        for button in (self.apply_binding_btn, self.preview_btn, self.match_setup_btn,
                       self.match_btn, self.handoff_btn):
            variant = "primary" if button is primary else ""
            if button.property("variant") != variant:
                button.setProperty("variant", variant)
                button.style().unpolish(button)
                button.style().polish(button)
                button.update()

    def _invalidate(self, message="来源或规则已变化，请重新校对"):
        if self._loading:
            return
        self._revision += 1
        self._preview = None
        self._rule_test = None
        self._test_message = "尚未测试\n" + message
        self._match_filter = "all"
        self._refresh_pair_values()
        self.proof_check.setChecked(False)
        self._result_page = self._action_page = 1
        self._render_results()
        self._render_actions()
        self.status.setText(message)
        request_id = (self._business_request or {}).get("request_id")
        if request_id:
            self.page.invalidate_proofread_handoff(request_id)
        else:
            self.page.invalidate_proofread_handoff()
        self._update_buttons()

    def refresh(self):
        if self._business_request is not None:
            return
        if self._busy:
            return
        current_source = self.source_combo.currentData()
        current_target = self.target_combo.currentData() or {}
        current_dataset = self.dataset_combo.currentData() or {}
        same_selection = bool(self._loaded_selection and current_dataset
            and self._selection_key(current_dataset, current_target) == (
                self._loaded_selection["source_id"], self._loaded_selection["dataset_id"],
                self._loaded_selection["target"].get("doc_key") or "",
                self._loaded_selection["target"].get("tab_id") or ""))
        resume_plan = copy.deepcopy(self._plan()) if same_selection else None
        resume_editor = self._editor_snapshot() if same_selection else None
        if resume_editor is not None:
            resume_editor["selection_key"] = self._selection_key(current_dataset, current_target)
        self._remember_session()
        self._invalidate("正在刷新来源与腾讯目标表目录")
        revision = self._revision
        progress_time = [float("-inf")]

        def report_progress(text, *_args):
            now = time.monotonic()
            if self._cancel.is_set() or now - progress_time[0] < 0.2:
                return
            progress_time[0] = now
            message = str(text)

            def show_progress():
                if (not self._closed and self._busy and not self._cancel.is_set()
                        and revision == self._revision):
                    self.status.setText(message)

            post_to_main(show_progress)

        def done(result):
            discovery, targets, plans = result
            catalog, issues = discovery["sources"], discovery["issues"]
            available = sum(item.get("availability") == "available" for item in catalog)
            summary = (f"已列出 {len(catalog)} 类业务来源，{available} 类有数据；选择后默认读取 3 条参考" if catalog else
                       "来源目录尚不可用，请刷新重试")
            if issues:
                summary += f"；{len(issues)} 个来源未能检查，原因见提示，处理后可刷新重试"
            details = "\n".join([summary] + [
                f"{item['label']}：{item['message']}" for item in issues])
            self.status.setToolTip(details)
            self.source_browser.setToolTip(details)
            doc_key = self._document_context.get("doc_key")
            if doc_key:
                targets = [target for target in targets if target.get("doc_key") == doc_key]
                plans = [plan for plan in plans
                         if (plan.get("target") or {}).get("doc_key") == doc_key]
            if self._local_file:
                catalog = [*catalog, {"id": "local-file", "label": "本地导出文件",
                                      "function_path": "手动选择导出文件"}]
            self._catalog = list(catalog)
            self._targets, self._plans = targets, plans
            self._loading = True
            self.source_combo.clear()
            for item in catalog:
                self.source_combo.addItem(
                    f"{item.get('label') or item['id']} · {item.get('function_path') or ''}", item["id"])
            if self._context_dataset is not None:
                self.source_combo.addItem("当前待录入数据", "bridge-context")
            index = self.source_combo.findData(current_source)
            self.source_combo.setCurrentIndex(index)
            if index < 0:
                self._pending_plan = None
            self.target_combo.clear()
            for target in targets:
                scope = self._scope_caption(target)
                self.target_combo.addItem(
                    f"{target.get('doc_name') or target.get('doc_key')} · "
                    f"{target.get('tab_name') or '未命名表'} [{target.get('tab_id')}] · {scope}", target)
            desired = (current_target if not doc_key or current_target.get("doc_key") == doc_key else {})
            desired = desired or self._context_target or self._document_context
            self._select_target(desired)
            self._fill_plans()
            self.dataset_combo.clear()
            self.row_name_combo.clear()
            self._loading = False
            self._datasets, self._fields, self._bindings = [], [], {}
            self._trial_bindings = {}
            self._export_batches = []
            self._target_changed()
            if targets and desired.get("tab_id") and self.target_combo.currentIndex() < 0:
                self.target_info.setText(
                    f"文档：{self._document_context.get('doc_name') or desired.get('doc_name') or doc_key}"
                    f" [{doc_key or desired.get('doc_key')}]\n指定子表 [{desired['tab_id']}] 没有本地快照；"
                    "请先同步该表，未自动选择其它子表")
            elif not targets:
                self.target_info.setText(
                    f"当前文档《{self._document_context.get('doc_name') or doc_key}》[{doc_key}]暂无腾讯表快照；"
                    "请先在主页面同步此文档的表格，再返回刷新目录" if doc_key else
                    "暂无腾讯表快照；请先到“表格同步”抓取目标表，再返回刷新目录")
            if self.source_combo.currentIndex() >= 0:
                if resume_plan is not None:
                    self._pending_plan = resume_plan
                    self._sample_reload_state = resume_editor
                self._load_source()
            else:
                self.source_path.setText(
                    "尚未选择 A 来源\n左侧列出全部业务类型，选择后查看固定字段与参考" if catalog
                    or self._context_dataset is not None else
                    "尚未发现可校对的数据成果\n请先在来源功能保存数据，再点“刷新目录”")
                self.status.setText(summary)

        self._run(lambda: (service.discover_sources(cancel=self._cancel.is_set,
                                                   progress=report_progress),
                           service.targets(cancel=self._cancel.is_set),
                           service.list_plans()),
                  done, "正在检查已保存数据、腾讯本地表快照与校对方案，可取消…")

    def _fill_plans(self, selected="", *, default=False):
        doc_key = self._document_context.get("doc_key")
        if doc_key:
            self._plans = [plan for plan in self._plans
                           if (plan.get("target") or {}).get("doc_key") == doc_key]
        self.plan_combo.blockSignals(True)
        self.plan_combo.clear()
        self.plan_combo.addItem("新建校对方案", None)
        self.plan_combo.addItem(
            _DEFAULT_PLAN_LABEL,
            {"id": "", "name": _DEFAULT_PLAN_LABEL, "__default__": True})
        for plan in self._plans:
            label = plan.get("name") or plan.get("id") or "未命名方案"
            self.plan_combo.addItem(label + (" · 未测试草稿" if plan.get("draft") else ""), plan)
        index = next((i + 2 for i, p in enumerate(self._plans) if p.get("id") == selected), 0)
        if default and not selected:
            index = 1
        self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)
        self._render_history()

    def _source_changed(self, *_args):
        if not self._loading:
            self._remember_session()
            self._pending_plan = None
            self._sample_limit, self._sample_offset = 3, 0
            self._sample_reload_state = None
            self._load_source()

    @staticmethod
    def _selection_key(dataset, target):
        return (dataset.get("source_id") or "", dataset.get("id") or "",
                target.get("doc_key") or "", target.get("tab_id") or "")

    def _editor_snapshot(self):
        return {"trials": copy.deepcopy(self._trial_bindings),
                "coordinate": self._destination() if self._grid_active else None,
                "field": self._source_field_key, "target": self._target_field_id,
                "row": self.value_row.value(), "rule": self.rule_combo.currentData(),
                "argument": self.rule_argument.text(), "replacement": self.rule_replacement.text()}

    def _remember_session(self):
        selected = self._loaded_selection
        if selected is None or self._business_request is not None:
            return
        plan = self._plan()
        plan.update(source_id=selected["source_id"], dataset_id=selected["dataset_id"],
                    target=copy.deepcopy(selected["target"]),
                    id=selected["plan_id"], revision=selected["plan_revision"])
        key = (plan["source_id"], plan["dataset_id"],
               plan["target"].get("doc_key") or "", plan["target"].get("tab_id") or "")
        self._session_drafts[key] = {**self._editor_snapshot(), "plan": copy.deepcopy(plan)}
        self._loaded_selection = None
        self._grid_pending = False

    def _mark_loaded_selection(self):
        dataset, target = self.dataset_combo.currentData() or {}, self.target_combo.currentData() or {}
        current = self.plan_combo.currentData() or {}
        self._loaded_selection = {
            "source_id": dataset.get("source_id") or self.source_combo.currentData() or "",
            "dataset_id": dataset.get("id") or "",
            "target": self._plan_target(target),
            "plan_id": current.get("id") or "", "plan_revision": current.get("revision"),
        }
        self._update_buttons()

    def _reload_reference(self, _checked=False, *, limit=None, offset=None):
        if self._busy or self._business_request is not None or not self.source_combo.currentData():
            return
        dataset = self.dataset_combo.currentData() or {}
        if dataset:
            cached = (self._session_drafts.get(self._selection_key(
                dataset, self.target_combo.currentData() or {})) if self._loaded_selection is None else None)
            self._pending_plan = copy.deepcopy(cached["plan"] if cached else self._plan())
            self._sample_reload_state = copy.deepcopy(cached) if cached else self._editor_snapshot()
            self._sample_reload_state["selection_key"] = self._selection_key(
                dataset, self.target_combo.currentData() or {})
        if limit is not None:
            self._sample_limit = limit
        if offset is not None:
            self._sample_offset = offset
        self._load_source()

    def _pick_source_file(self):
        if self._busy or self._business_request is not None or not self._allow_mapping_navigation():
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择要匹配的导出文件", "",
            "数据导出 (*.json *.jsonl *.ndjson *.xlsx *.xlsm *.xltx *.xltm *.txt *.csv *.tsv);;"
            "文档导出 (*.md *.markdown *.html *.htm *.docx *.pdf *.xml *.bcc *.srt *.vtt)")
        if not path:
            return
        mode = "auto"
        if path.lower().endswith(".txt"):
            choices = ["整份正文 / 自动识别逐行 JSON", "逐行文本（一行一条）", "分隔表格（首行表头）"]
            selected, ok = QInputDialog.getItem(self, "TXT 读取方式", "按文件内容选择读取方式", choices, 0, False)
            if not ok:
                return
            mode = {choices[0]: "auto", choices[1]: "lines", choices[2]: "table"}[selected]

        def done(datasets):
            self._pending_plan = None
            self._local_file, self._new_local_data = (path, mode), datasets
            if not any(item["id"] == "local-file" for item in self._catalog):
                self._catalog.append({"id": "local-file", "label": "本地导出文件",
                                      "function_path": "手动选择导出文件"})
            self.source_combo.blockSignals(True)
            index = self.source_combo.findData("local-file")
            if index < 0:
                self.source_combo.addItem("本地导出文件", "local-file")
                index = self.source_combo.count() - 1
            self.source_combo.setCurrentIndex(index)
            self.source_combo.blockSignals(False)
            self._load_source()

        self._run(lambda: service.load_file(path, text_mode=mode, cancel=self._cancel.is_set),
                  done, "正在只读解析导出文件、检查字段及来源摘要…")

    def _active_dataset(self):
        return (self._filtered_dataset if self._filtered_dataset is not None else
                self.dataset_combo.currentData() or {})

    def _account_caption(self):
        total = len((self.dataset_combo.currentData() or {}).get("rows") or [])
        count = len(self._active_dataset().get("rows") or [])
        selected = self._account_filter
        labels = service.account_labels(selected)
        caption = "、".join(labels[:2])[:64] + ("等" if len(labels) > 2 else "")
        self.account_info.setText(
            f"来源账号：{caption or '未选择'}（{len(labels)} 项） · {count} / {total} 条"
            if selected else f"来源账号：全部 · {total} 条")
        self.account_info.setToolTip(
            f"筛选字段：{selected['field']}\n" + "、".join(labels)
            + "\n只有筛选后的记录参与参考、匹配与交接"
            if selected else "全部来源记录参与参考、匹配与交接")

    def _account_field_changed(self, *_args):
        if self._loading or self._busy or self._business_request is not None:
            return
        if self._account_filter:
            self._account_filter, self._filtered_dataset = {}, None
            self._account_caption()
            self._invalidate("账号字段已变化，已恢复全部记录；请选择需要录入的来源账号")

    def _choose_accounts(self):
        if self._busy or self._business_request is not None or not self._allow_mapping_navigation():
            return
        dataset, pointer = self.dataset_combo.currentData() or {}, self.account_field.currentData()
        if not pointer or not dataset.get("rows"):
            self.status.setText("请先读取来源，并选择来源数据中的账号名称或编号字段")
            return

        def done(choices):
            dialog = QDialog(self)
            dialog.setWindowTitle("选择要录入的来源账号")
            dialog.resize(540, 440)
            layout = QVBoxLayout(dialog)
            label = QLabel(f"账号字段：{self.account_field.currentText()}\n可多选；每项显示来源记录数")
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            layout.addWidget(label)
            listing = QListWidget()
            listing.setSelectionMode(QAbstractItemView.MultiSelection)
            selected = (set(self._account_filter.get("values") or [])
                        if self._account_filter.get("field") == pointer else None)
            for choice in choices:
                title = choice["label"]
                item = QListWidgetItem(f"{title[:160]} · {choice['count']} 条")
                item.setToolTip(title)
                item.setData(Qt.UserRole, choice["key"])
                listing.addItem(item)
                item.setSelected(selected is None or choice["key"] in selected)
            layout.addWidget(listing, 1)
            actions = QHBoxLayout()
            for title, callback in (("全选", listing.selectAll), ("全不选", listing.clearSelection)):
                button = QPushButton(title)
                button.clicked.connect(callback)
                actions.addWidget(button)
            actions.addStretch()
            buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            buttons.button(QDialogButtonBox.Ok).setText("应用筛选")
            buttons.button(QDialogButtonBox.Cancel).setText("取消")
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            actions.addWidget(buttons)
            layout.addLayout(actions)
            if dialog.exec() != QDialog.Accepted:
                return
            values = [item.data(Qt.UserRole) for item in listing.selectedItems()]
            selection = {} if len(values) == len(choices) else {"field": pointer, "values": values}

            target = copy.deepcopy(self.target_combo.currentData() or {})

            def applied(result):
                filtered, fields = result
                self._account_filter, self._filtered_dataset = selection, filtered
                self._set_field_references(fields, len(filtered.get("rows") or []))
                self._account_caption()
                self.value_row.setValue(1)
                self._invalidate("来源账号范围已更新，请重新测试对应")
                self._render_bindings()

            def work():
                filtered = service.filter_dataset(dataset, selection, cancel=self._cancel.is_set)
                fields = service.fields(filtered, target=target, cancel=self._cancel.is_set)
                return filtered, fields

            self._run(work, applied, "正在筛选所选来源账号的记录…")

        self._run(lambda: service.account_choices(dataset, pointer, cancel=self._cancel.is_set),
                  done, "正在统计来源账号及记录数…")

    def _load_source(self):
        if self._business_request is not None:
            return
        source_id = self.source_combo.currentData()
        if not source_id or self._busy:
            return
        self._remember_session()
        self._invalidate("正在读取业务来源")
        self._account_filter, self._filtered_dataset = {}, None
        self._bindings, self._fields, self._datasets = {}, [], []
        self._trial_bindings = {}
        self._export_batches = []
        self._source_field_key = self._target_field_id = ""
        self._pending_target_field = None
        self._default_state = None
        self.dataset_combo.blockSignals(True)
        self.dataset_combo.clear()
        self.dataset_combo.blockSignals(False)
        self.row_name_combo.blockSignals(True)
        self.row_name_combo.clear()
        self.row_name_combo.blockSignals(False)
        self.source_path.setText(f"当前来源：{self.source_combo.currentText()}\n正在读取数据集与字段")
        self._render_bindings()
        revision = self._revision
        source_caption = self.source_combo.currentText()
        progress_time = [float("-inf")]

        def report_progress(text):
            now = time.monotonic()
            if self._cancel.is_set() or now - progress_time[0] < 0.2:
                return
            progress_time[0] = now
            message = str(text)

            def show_progress():
                if (not self._closed and self._busy and not self._cancel.is_set()
                        and revision == self._revision):
                    self.status.setText(message)
                    self.source_path.setText(f"当前来源：{source_caption}\n{message}")

            post_to_main(show_progress)
        if source_id == "bridge-context":
            desired = {**(self._context_target or {}), **(self.target_combo.currentData() or {})}
            snapshot = next((target for target in self._targets
                             if target.get("doc_key") == desired.get("doc_key")
                             and target.get("tab_id") == desired.get("tab_id")), {})
            self._context_target = {**desired, **snapshot}

        def work():
            if source_id == "local-file":
                if self._new_local_data is not None:
                    datasets, self._new_local_data = self._new_local_data, None
                    return datasets, None
                if not self._local_file:
                    raise service.ProofreadError("请先选择原导出文件，再载入文件校对方案")
                path, mode = self._local_file
                return service.load_file(path, text_mode=mode, cancel=self._cancel.is_set,
                                         progress=report_progress), None
            if source_id == "bridge-context":
                legacy = service.legacy_plan(self._context_target, self._context_dataset.get("rows") or [])
                legacy["dataset"]["evidence"] = copy.deepcopy(
                    self._context_dataset.get("evidence") or [])
                for key in ("source_name", "function_path"):
                    if self._context_dataset.get(key):
                        legacy["dataset"][key] = self._context_dataset[key]
                return [legacy["dataset"]], legacy["plan"]
            datasets = service.load_source(
                source_id, cancel=self._cancel.is_set,
                progress=report_progress, lazy=source_id in {"collected_exports", "download_files"},
                reference=True, sample_limit=self._sample_limit, sample_offset=self._sample_offset,
                locate=((self._pending_plan or {}).get("dataset_id")
                                        if source_id == "download_files" else None))
            return datasets, None

        def done(result):
            datasets, legacy_plan = result
            if legacy_plan and (self._pending_plan or {}).get('source_id') != 'bridge_context':
                legacy_plan['row_policy'] = {'matched': 'skip', 'unmatched': 'add'}
                self._pending_plan = legacy_plan
                self.plan_name.setText(legacy_plan.get("name") or "沿用原有字段对应")
            self._datasets = list(datasets or [])
            self._export_batches = [data for data in self._datasets if data.get("status") == "deferred"]
            self.dataset_combo.blockSignals(True)
            self.dataset_combo.clear()
            for dataset in self._datasets:
                self.dataset_combo.addItem(self._dataset_caption(dataset), dataset)
            if self._export_batches:
                self.dataset_combo.setCurrentIndex(-1)
            if self._pending_plan:
                wanted = self._pending_plan.get("dataset_id")
                index = next((i for i, d in enumerate(self._datasets) if wanted in self._dataset_aliases(d)
                              or d.get("status") == "deferred"
                              and str(wanted).rsplit("/", 1)[0] == d.get("id")), -1)
                if index < 0:
                    self.status.setText("方案来源数据集已不存在，请重新选择数据集")
                    if not self._export_batches:
                        self._pending_plan = None
                else:
                    self.dataset_combo.setCurrentIndex(index)
            self.dataset_combo.blockSignals(False)
            self._dataset_changed()
            if self._export_batches and self.dataset_combo.currentIndex() < 0:
                summary = (f"已发现 {len(self._export_batches)} 个来源分组；"
                           f"选择后读取 {self._sample_limit} 条参考，字段取自固定模板")
                if self._pending_plan:
                    summary += "；请选择原方案对应的分组"
                self.source_path.setText(f"左侧功能位置：{source_caption}\n" + summary)
                self.status.setText(summary)

        self._run(work, done, "正在后台读取来源，可取消…")

    def _dataset_changed(self, *_args):
        if self._loading or self._business_request is not None:
            return
        self._remember_session()
        dataset = self.dataset_combo.currentData() or {}
        self._invalidate()
        self._fields, self._bindings = [], {}
        self._trial_bindings = {}
        self._account_filter, self._filtered_dataset = {}, None
        self.account_info.setText("来源账号：全部记录")
        self._default_state = None
        self.row_name_combo.blockSignals(True)
        self.row_name_combo.clear()
        self.row_name_combo.blockSignals(False)
        self._render_bindings()
        self.source_path.setText(
            f"左侧功能位置：{dataset.get('function_path') or '未定位'}"
            f"\n数据集：{dataset.get('name') or '无数据集'} · {dataset.get('format') or ''}"
            f" · {dataset.get('message') or ''}")
        self.source_path.setToolTip(
            f"来源证据 {len(dataset.get('evidence') or [])} 项；来源变化后须重新校对")
        if not dataset:
            self._render_bindings()
            self.status.setText("此来源没有可读取数据，请确认来源已有业务数据")
            return
        if dataset.get("status") == "deferred":
            self._load_export_batch(dataset)
            return

        pending = copy.deepcopy(self._pending_plan)
        target = copy.deepcopy(self.target_combo.currentData() or {})
        cached = None if pending else copy.deepcopy(self._session_drafts.get(self._selection_key(dataset, target)))
        if cached:
            pending = cached["plan"]
        elif not pending:
            matching = [plan for plan in self._plans
                        if plan.get("source_id") == dataset.get("source_id")
                        and plan.get("dataset_id") in self._dataset_aliases(dataset)
                        and all((plan.get("target") or {}).get(key) == target.get(key)
                                for key in ("doc_key", "tab_id"))]
            pending = copy.deepcopy(max(matching, key=lambda plan: plan.get("updated_at") or "")) if matching else None
        missing_plan_target = False
        incompatible_plan = False
        if pending:
            desired = pending.get("target") or {}
            target = copy.deepcopy(next((item for item in self._targets
                if item.get("doc_key") == desired.get("doc_key")
                and item.get("tab_id") == desired.get("tab_id")), {}))
            if not target:
                missing_plan_target = True
                self._pending_plan = pending = None
            elif (desired.get("kind") == "grid") != (target.get("kind") == "grid"):
                incompatible_plan = True
                self._pending_plan = pending = cached = None
                self._sample_reload_state = None

        def work():
            fields = service.fields(dataset, target=target, cancel=self._cancel.is_set)
            defaults = None if pending or not target else service.default_plan(
                dataset, target, cancel=self._cancel.is_set)
            filtered = service.filter_dataset(dataset, (pending or defaults or {}).get("account_filter"),
                                              cancel=self._cancel.is_set)
            references = (service.fields(filtered, target=target, cancel=self._cancel.is_set)
                          if (pending or defaults or {}).get("account_filter") else fields)
            return fields, defaults, filtered, references

        def done(result):
            fields, defaults, filtered, references = result
            self._loading = True
            if missing_plan_target or incompatible_plan:
                self._select_target(desired)
            self._fill_source_fields(fields)
            self._set_field_references(references, len(filtered.get("rows") or []))
            plan = pending
            if plan:
                self._select_target(plan.get("target") or {})
                self._apply_rule_plan(plan, filtered=filtered)
                self._pending_plan = None
                self._fill_plans(plan.get("id") or "")
                self.plan_name.setText(plan.get("name") or "")
            elif defaults is not None:
                # 第一次先指定地址再读取来源时，保留同一工作表上手选的坐标。
                keep_address = self._grid_pending and not self.grid_editor.dynamic and not incompatible_plan
                self._apply_rule_plan(defaults, is_default=True, filtered=filtered)
                self._grid_pending = keep_address
                self._fill_plans(default=True)
                self.plan_name.clear()
            else:
                self._fill_plans()
                self.plan_name.clear()
            restored = self._sample_reload_state or cached
            self._sample_reload_state = None
            if (restored and restored.get("selection_key")
                    and restored["selection_key"] != self._selection_key(dataset, target)):
                restored = None
            if restored:
                self._trial_bindings = restored["trials"]
                self._source_field_key = restored["field"]
                self._pending_target_field = (target.get("doc_key"), target.get("tab_id"), restored["target"])
                self.value_row.setValue(restored["row"])
            self._loading = False
            self._binding_page = 1
            self._render_bindings()
            if restored:
                self._editing_pair = True
                if self._grid_active and restored.get("coordinate") and not self._manual_target_field:
                    self.grid_editor.restore(restored["coordinate"])
                    self._target_field_id = self.grid_editor.selected_column()
                    self._select_target_node(target)
                    self.value_row.setValue(restored["row"])
                    self._grid_pending = self._has_mapping_draft()
                self.rule_combo.setCurrentIndex(max(0, self.rule_combo.findData(restored["rule"])))
                self.rule_argument.setText(restored["argument"])
                self.rule_replacement.setText(restored["replacement"])
                self._editing_pair = False
                self._mapping_draft_changed()
            self._mark_loaded_selection()
            self._finish_grid_focus()
            fixed_fields = sum(field.get("origin") == "template" for field in fields)
            template = dataset.get("template") or {}
            coverage = ("仅附件属性，未解析正文" if template.get("coverage") == "metadata" else
                        f"固定核心字段 {fixed_fields} 项，样例补充 {len(fields) - fixed_fields} 项" if fixed_fields else
                        "尚无已核对固定模板，仅显示本组样例字段")
            self.source_path.setText(self.source_path.text() + "\n" + coverage)
            self.source_path.setToolTip(self.source_path.toolTip() + "\n"
                + (template.get("message") or "样例未覆盖的动态字段不代表不存在"))
            row_count = len(dataset.get("rows") or [])
            source_status = dataset.get("status")
            state = {"empty": "来源无记录", "missing": "来源未采集",
                     "error": "来源读取失败", "skipped": "来源已跳过",
                     "unsupported": "来源格式暂不支持",
                     "missing_dependency": "缺少来源读取组件"}.get(source_status)
            if state or not row_count:
                self.status.setText(
                    f"{state or '来源无可读记录'}：{dataset.get('message') or '本组未提供参考记录'}"
                    + (f"；已列出 {len(fields)} 个字段，可配置并保存草稿" if fields else "；可重读来源重试"))
            elif missing_plan_target:
                self.status.setText("方案目标表没有本地快照，未载入字段对应；请先同步原目标表")
            elif incompatible_plan:
                self.status.setText("旧方案与当前表格的定位方式不符，未载入旧对应。请重新指定坐标或匹配字段。")
            else:
                self.status.setText(
                    (f"参考样本已读取：{row_count} 条，{len(fields)} 个字段；仅用于配置和测试对应"
                     if dataset.get("reference_only") else
                     f"本批数据集已读取：{row_count} 行，{len(fields)} 个字段；其它批次尚未载入"
                     if dataset.get("source_batch_id") else
                     f"已读取 {row_count} 行，{len(fields)} 个字段" if self._grid_active else
                     f"来源已读取：{row_count} 行，{len(fields)} 个字段；请选择目标并校对规则"))
                if defaults and not self._grid_active:
                    self.status.setText(self.status.text() + "\n" + self._default_message(defaults))
            if restored:
                self.status.setText(self.status.text() + "\n已保留字段对应和临时测试组；参考数据已重读，请重新测试")
            elif plan:
                self.status.setText(self.status.text() + "\n已载入历史对应；需重新测试当前数据")

        self._run(work, done, "正在整理来源字段与原有默认对应…")

    def _load_export_batch(self, descriptor):
        """Only the selected batch holds records; all other batches remain selectable metadata."""
        revision, progress_time = self._revision, [float("-inf")]

        def report_progress(message):
            now = time.monotonic()
            if self._cancel.is_set() or now - progress_time[0] < 0.2:
                return
            progress_time[0] = now

            def show_progress():
                if not self._closed and self._busy and revision == self._revision:
                    self.status.setText(str(message))

            post_to_main(show_progress)

        def work():
            return service.load_source(
                descriptor["source_id"], batch=copy.deepcopy(descriptor["batch"]),
                reference=True, sample_limit=self._sample_limit, sample_offset=self._sample_offset,
                cancel=self._cancel.is_set, progress=report_progress)

        def done(datasets):
            directory = "folder" in descriptor.get("batch", {})
            if directory:
                self._export_batches = [item for item in self._export_batches if item["id"] != descriptor["id"]]
                existing = {item["id"] for item in self._export_batches}
                self._export_batches.extend(item for item in datasets if item["id"] not in existing)
            self._datasets = []
            for item in self._export_batches:
                self._datasets.extend(datasets if not directory and item["id"] == descriptor["id"] else [item])
            wanted = (self._pending_plan or {}).get("dataset_id")
            selected = next((data for data in datasets if wanted and wanted in self._dataset_aliases(data)), None)
            if self._pending_plan and selected is None and not directory:
                self._pending_plan = None
            elif self._pending_plan and selected is not None:
                self._pending_plan["dataset_id"] = selected["id"]
            selected = selected or (datasets[0] if datasets and not directory else {})
            self.dataset_combo.blockSignals(True)
            self.dataset_combo.clear()
            for data in self._datasets:
                self.dataset_combo.addItem(data.get("name") or data.get("id"), data)
            index = next((i for i, data in enumerate(self._datasets)
                          if data.get("id") == selected.get("id")), -1)
            self.dataset_combo.setCurrentIndex(index)
            self.dataset_combo.blockSignals(False)
            self._dataset_changed()
            if directory:
                self.status.setText("目录已展开，请选择子目录或参考数据分组；尚未自动读取文件内容")

        self._run(work, done, f"正在读取{descriptor.get('name') or '所选批次'}，可取消…")

    def _rule_state(self):
        state = {"bindings": sorted((dict(b) for b in self._bindings.values()),
                                   key=lambda b: str(b.get("source") or "")),
                "trial_bindings": sorted((dict(b) for b in self._trial_bindings.values()),
                                         key=lambda b: str(b.get("source") or "")),
                "match_field": self.match_combo.currentData() or "",
                "row_name_source": self.row_name_combo.currentData() or "",
                "row_policy": self._row_policy(), "account_filter": copy.deepcopy(self._account_filter)}
        if self._business_request is not None:
            state["attachment_targets"] = self._attachment_targets()
        return state

    def _fill_source_fields(self, fields):
        self._fields = fields
        previous = self.account_field.currentData()
        self.account_field.blockSignals(True)
        self.account_field.clear()
        self.account_field.addItem("来源账号字段（请选择）", "")
        preferred = []
        for field in service.account_fields(fields):
            self.account_field.addItem(field.get("label") or field["key"], field["key"])
            if field["account_candidate"]:
                preferred.append(field["key"])
        selected = (self._account_filter.get("field") or
                    (previous if self.account_field.findData(previous) > 0 else "") or
                    next(iter(preferred), ""))
        self.account_field.setCurrentIndex(max(0, self.account_field.findData(selected)))
        self.account_field.blockSignals(False)
        self.row_name_combo.clear()
        for field in fields:
            self.row_name_combo.addItem(
                f"{field.get('label') or field['key']} [{field['key']}]", field["key"])
        self.row_name_combo.setCurrentIndex(-1)

    def _set_field_references(self, references, count):
        # Keep the complete parameter catalogue available, including when an
        # account has no value for a parameter. Samples follow the active rows.
        by_key = {field["key"]: field for field in references}
        updated = []
        for field in self._fields:
            sample = by_key.get(field["key"], {})
            updated.append({**field, "total": count, "sample": sample.get("sample", ""),
                            "sample_row": sample.get("sample_row", 0),
                            "sample_state": sample.get("sample_state", "missing"),
                            "present": sample.get("present", 0)})
        self._fields = updated

    @staticmethod
    def _default_message(plan):
        origin = {"legacy_config": "原字段配置", "automatic": "原自动取值",
                  "same_name": "同名或已确认别名建议", "empty": "尚无对应建议"}.get(plan.get("default_origin"))
        return (f"对应来源：{origin}。" if origin else "") + (plan.get("message") or (
            "已生成字段对应默认，可调整" if plan.get("bindings")
            else "未找到可沿用的字段对应，请选择来源字段与腾讯目标字段"))

    def _apply_rule_plan(self, plan, *, is_default=False, filtered=None):
        self._trial_bindings = {}
        self._grid_pending = False
        self._account_filter = copy.deepcopy(plan.get("account_filter") or {})
        self._filtered_dataset = (filtered if filtered is not None else
            service.filter_dataset(self.dataset_combo.currentData() or {}, self._account_filter))
        if self._account_filter:
            self.account_field.blockSignals(True)
            self.account_field.setCurrentIndex(self.account_field.findData(self._account_filter["field"]))
            self.account_field.blockSignals(False)
        self._account_caption()
        self._editor_state = None
        self._bindings = {b["source"]: dict(b) for b in plan.get("bindings") or []}
        if plan.get("draft") or (is_default and self._business_request is None
                                  and self.source_combo.currentData() != "bridge-context"):
            self._trial_bindings, self._bindings = self._bindings, {}
        self._fill_match_fields(plan.get("match_field") or "")
        self._fill_row_policy(plan.get("row_policy"))
        self.row_name_combo.setCurrentIndex(
            self.row_name_combo.findData(plan.get("row_name_source")))
        self._complete_matching_from_bindings()
        self._default_state = self._rule_state() if is_default else None

    def _load_defaults(self, *, reset_accounts=False):
        if self._business_request is not None:
            return
        dataset, target = self.dataset_combo.currentData(), self.target_combo.currentData()
        if self._busy or not dataset or not target:
            return
        self._invalidate("正在读取原有默认对应")
        revision = self._revision
        selection = {} if reset_accounts else copy.deepcopy(self._account_filter)

        def work():
            fields = service.fields(dataset, target=target, cancel=self._cancel.is_set)
            plan = service.default_plan(dataset, target, cancel=self._cancel.is_set)
            plan["account_filter"] = selection
            filtered = service.filter_dataset(dataset, selection, cancel=self._cancel.is_set)
            references = (service.fields(filtered, target=target, cancel=self._cancel.is_set)
                          if selection else fields)
            return fields, plan, filtered, references

        def done(result):
            fields, plan, filtered, references = result
            if revision != self._revision:
                return
            self._loading = True
            self._fill_source_fields(fields)
            self._set_field_references(references, len(filtered.get("rows") or []))
            self._apply_rule_plan(plan, is_default=True, filtered=filtered)
            self._fill_plans(default=True)
            self.plan_name.clear()
            self._loading = False
            self._binding_page = 1
            self._mark_loaded_selection()
            self._render_bindings()
            self.status.setText(self._default_message(plan))

        self._run(work, done, "正在读取原有自动获取与字段对应…")

    def _restore_defaults(self):
        if self._busy:
            return
        current = self._rule_state()
        has_rules = bool(current["bindings"] or current["trial_bindings"]
                         or current["match_field"] or current["row_name_source"])
        if has_rules and current != self._default_state:
            content = ("将替换当前字段规则、行对应关系和附件目标，未保存的调整会丢失。继续吗？"
                       if self._business_request is not None else
                       "将替换当前字段规则和行对应关系，未保存的调整会丢失。继续吗？")
            answer = QMessageBox.question(
                self, self.defaults_btn.text(), content,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        self._manual_target_field = self._pending_target_field = None
        if self._business_request is not None:
            if not self._fields:
                self.set_business_context(self._business_request)
                return
            self._loading = True
            self._fill_attachment_fields(self._business_request["attachment_targets"])
            self._apply_rule_plan(self._business_request["plan"], is_default=True)
            self._loading = False
            self._render_bindings()
            self._invalidate("已恢复本次业务请求的默认对应，请重新校对")
            return
        self._load_defaults(reset_accounts=True)

    def _select_target(self, desired):
        index = next((i for i, target in enumerate(self._targets)
                      if target.get("doc_key") == desired.get("doc_key")
                      and target.get("tab_id") == desired.get("tab_id")), -1)
        if index != self.target_combo.currentIndex():
            self.target_check.setChecked(False)
        self.target_combo.setCurrentIndex(index)
        self._target_caption()
        return index >= 0

    @staticmethod
    def _scope_caption(target):
        if target.get("kind") == "grid":
            return "普通表格 · 本地校对"
        return "已授权写入" if target.get("writable") else "未授权写入"

    def _target_caption(self):
        target = self.target_combo.currentData() or {}
        if not target:
            document = self._document_context
            self.target_info.setText(
                f"文档：{document.get('doc_name') or '尚未选择'} [{document.get('doc_key') or '—'}]"
                "\n尚未选择目标子表；请在右侧展开该文档并选择子表，再加入临时测试组")
            return
        scope = ("按单元格坐标校对本地快照" if target.get("kind") == "grid" else
                 "已授权写入，交接前仍需核验" if target.get("writable") else
                 "未授权写入，可继续本地校对")
        self.target_info.setText(
            f"文档：{target.get('doc_name') or '无本地快照'} [{target.get('doc_key') or '—'}]"
            f"\n表名：{target.get('tab_name') or '—'} · 表ID：{target.get('tab_id') or '—'}"
            f" · {scope}")

    def table_scope_changed(self, doc_key, selection):
        """Refresh labels in place and invalidate work tied to an older choice."""
        if self._closed:
            return
        self._manual_target_field = self._pending_target_field = None
        from toolbox.tcdoc import table_scope
        settings = {"tcdoc_sync_tabs": {doc_key: selection["value"]}}
        self._scope_generation = getattr(self, "_scope_generation", 0) + 1
        self._cancel.set()
        for target in self._targets:
            if target.get("doc_key") == doc_key:
                target["writable"] = target.get("kind") != "grid" and table_scope.write_access(
                    doc_key, target.get("tab_id"), settings=settings)
        for index in range(self.target_combo.count()):
            target = self.target_combo.itemData(index) or {}
            if target.get("doc_key") != doc_key:
                continue
            target["writable"] = target.get("kind") != "grid" and table_scope.write_access(
                doc_key, target.get("tab_id"), settings=settings)
            self.target_combo.setItemData(index, target)
            scope = self._scope_caption(target)
            self.target_combo.setItemText(index,
                f"{target.get('doc_name') or doc_key} · "
                f"{target.get('tab_name') or '未命名表'} [{target.get('tab_id')}] · {scope}")
        self._invalidate("子表授权已变化，请重新测试；上传时仍会实时核验")
        self._target_caption()
        self._render_navigation()

    def _target_changed(self, *_args):
        if self._loading or self._business_request is not None:
            return
        self._remember_session()
        self._sample_reload_state = None
        self.target_check.setChecked(False)
        self._bindings = {}
        self._trial_bindings = {}
        self._target_field_id = ""
        self._grid_pending = False
        self._grid_focus_request = None
        self._manual_target_field = None
        self._pending_target_field = None
        self._default_state = None
        self._target_caption()
        self._fill_match_fields()
        self._invalidate("目标表已变化，请勾选确认并校对字段与行对应关系")
        self._render_bindings()
        if self.dataset_combo.currentData() and self._pending_plan is None:
            self._dataset_changed()

    def _fill_match_fields(self, selected=""):
        self.match_combo.blockSignals(True)
        self.match_combo.clear()
        for field in (self.target_combo.currentData() or {}).get("columns") or []:
            if self._business_request is not None and int(field.get("fieldType") or 0) == 5:
                continue
            self.match_combo.addItem(
                f"{field.get('fieldTitle') or field.get('name') or field.get('fieldID')}"
                f" [{field.get('fieldID') or field.get('id')}]", field.get("fieldID") or field.get("id"))
        self.match_combo.setCurrentIndex(self.match_combo.findData(selected))
        self.match_combo.blockSignals(False)

    @staticmethod
    def _ordered(records, table, getter):
        sorter = table._table_sorter
        if sorter.col < 0:
            return list(records)
        from toolbox.table_sort_keys import sort_key, sort_records
        return sort_records(records, lambda record: sort_key(getter(record, sorter.col)),
                            ascending=sorter.ascending)

    def _slice(self, records, key):
        pages = max(1, (len(records) + self._page_size - 1) // self._page_size)
        page = max(1, min(getattr(self, f"_{key}_page"), pages))
        setattr(self, f"_{key}_page", page)
        previous, following, label = getattr(self, f"_{key}_pager")
        previous.setVisible(pages > 1)
        following.setVisible(pages > 1)
        previous.setEnabled(page > 1 and not self._busy)
        following.setEnabled(page < pages and not self._busy)
        label.setText(f"第 {page} / {pages} 页 · 共 {len(records)} 条")
        if (key in {"result", "action"} and self._preview is not None
                and self._match_filter != "all" and not records):
            label.setText(label.text() + "\n当前筛选无结果，可切回“全部”")
        return records[(page - 1) * self._page_size:page * self._page_size]

    def _turn_page(self, key, delta, callback):
        setattr(self, f"_{key}_page", getattr(self, f"_{key}_page") + delta)
        callback()

    def _sort_table(self, key, callback):
        setattr(self, f"_{key}_page", 1)
        callback()

    def _render_default_bindings(self, selected):
        table = self.binding_table
        dataset = self.dataset_combo.currentData() or {}
        pending = list((self._bindings | self._trial_bindings).values())
        if dataset and selected and pending:
            self.binding_heading.setText(
                "原有自动获取默认方案 · 待测试对应（测试并确认后才成为已绑定；双击行修改）")
            targets = {str(field.get("fieldID") or field.get("id")): field
                       for field in selected.get("columns") or []}
            fields = {field["key"]: field for field in self._fields}

            def values(binding):
                key = binding.get("source") or ""
                field = fields.get(key) or {}
                target = targets.get(str(binding.get("target"))) or {}
                return [field.get("label") or service.automatic_source_label(
                    key, dataset.get("source_id")),
                        service.RULES.get(binding.get("rule"), binding.get("rule") or "")
                        + (f" · {binding['argument']}" if binding.get("argument") else "")
                        + (f" → {binding['replacement']}" if binding.get("replacement") else ""),
                        target.get("fieldTitle") or target.get("name")
                        or f"目标列失效 [{binding.get('target') or '未选择'}]"]

            records = self._slice(self._ordered(pending, table, lambda b, c: values(b)[c]), "binding")
            self._loading = True
            table.blockSignals(True)
            table.setRowCount(0)
            table.setRowCount(len(records))
            for row, binding in enumerate(records):
                self._fill_values(table, row, values(binding))
                key = binding.get("source") or ""
                table.item(row, 0).setData(Qt.UserRole, key)
                table.item(row, 0).setToolTip(values(binding)[0])
            table.blockSignals(False)
            self._loading = False
            table_columns.fit_table_columns(table)
            return
        if dataset and selected:
            self.binding_heading.setText("原有自动获取默认方案 · 当前来源与目标表暂无可自动生成的对应")
            self._slice([], "binding")
            self._loading = True
            table.blockSignals(True)
            table.setRowCount(0)
            table.blockSignals(False)
            self._loading = False
            return
        self.binding_heading.setText(
            "原有自动获取默认方案 · 内置自动写入字段预览（只读；先选择来源和目标表，"
            "生成待测试对应后可双击行修改）")
        records = self._slice(service.automatic_default_catalog(), "binding")
        self._loading = True
        table.blockSignals(True)
        table.setRowCount(0)
        table.setRowCount(len(records))
        for row, item in enumerate(records):
            target = f"{item['table']} · {item['name']}" + (
                "（目标表无此列时跳过）" if item.get("optional") else "")
            self._fill_values(table, row, [item["origin"], "保留原值", target])
        table.blockSignals(False)
        self._loading = False
        table_columns.fit_table_columns(table)

    def _render_bindings(self):
        table = self.binding_table
        selected = self.target_combo.currentData() or {}
        self._sync_grid_mode(selected)
        if (self.plan_combo.currentData() or {}).get("__default__"):
            self._render_default_bindings(selected)
            self._sync_mapping_editor()
            self._render_navigation()
            self._render_trials()
            self._render_history_rows()
            return
        self.binding_heading.setText("当前方案已绑定的对应")
        targets = {str(field.get("fieldID") or field.get("id")): field
                   for field in selected.get("columns") or []}
        source_id = (self.dataset_combo.currentData() or {}).get("source_id") or ""
        fields = {field["key"]: field for field in self._fields}

        def values(binding):
            key = binding.get("source") or ""
            field = fields.get(key) or {}
            target = targets.get(str(binding.get("target"))) or {}
            return [field.get("label") or service.automatic_source_label(key, source_id),
                    service.RULES.get(binding.get("rule"), binding.get("rule") or "")
                    + (f" · {binding['argument']}" if binding.get("argument") else "")
                    + (f" → {binding['replacement']}" if binding.get("replacement") else ""),
                    binding_caption(binding) if self._grid_active else target.get("fieldTitle") or target.get("name")
                    or f"目标列失效 [{binding.get('target') or '未选择'}]"]

        records = self._ordered(list(self._bindings.values()), table, lambda b, c: values(b)[c])
        records = self._slice(records, "binding")
        if self._source_field_key not in fields and self._source_field_key not in self._bindings:
            bound = (self._bindings | self._trial_bindings) if self._grid_active else self._bindings
            self._source_field_key = next((key for key in bound if key in fields),
                                          next(iter(fields), ""))
        self._loading = True
        table.blockSignals(True)
        table.setRowCount(0)
        table.setRowCount(len(records))
        for row, binding in enumerate(records):
            self._fill_values(table, row, values(binding))
            key = binding.get("source") or ""
            table.item(row, 0).setData(Qt.UserRole, key)
            table.item(row, 0).setToolTip(values(binding)[0])
            if key == self._source_field_key:
                table.selectRow(row)
        table.blockSignals(False)
        self._loading = False
        table_columns.fit_table_columns(table)
        self._sync_mapping_editor()
        self._render_navigation()
        self._render_trials()
        self._render_history_rows()

    def _binding_row_selected(self):
        if self._loading or self._busy:
            return
        item = self.binding_table.item(self.binding_table.currentRow(), 0)
        if item is not None:
            self._select_source_field(item.data(Qt.UserRole), prefer_target=False)

    def _binding_double_clicked(self, row, _column=0):
        if self._loading or self._busy:
            return
        item = self.binding_table.item(row, 0)
        key = item.data(Qt.UserRole) if item is not None else None
        if not key:
            self.status.setText(
                "内置字段预览只读：请先在左侧选择来源数据集、右侧选择目标表，"
                "再双击待测试或已绑定行进入临时测试组修改规则")
            return
        self._select_source_field(key, prefer_target=False)
        self._focus_mapping_editor()


    @staticmethod
    def _plan_target(target):
        identity = {key: target.get(key) or "" for key in ("doc_key", "doc_name", "tab_id", "tab_name")}
        if target.get("kind") == "grid":
            identity["kind"] = "grid"
        return identity

    def _plan(self, *, include_trials=False):
        current = self.plan_combo.currentData() or {}
        target = self.target_combo.currentData() or {}
        dataset = self.dataset_combo.currentData() or {}
        template = dataset.get("template") or next(
            (field for field in self._fields if field.get("template_id")), {})
        return {"id": current.get("id") or "", "revision": current.get("revision"),
                "name": self.plan_name.text().strip(),
                "source_id": dataset.get("source_id") or self.source_combo.currentData() or "",
                "dataset_id": dataset.get("id") or "",
                **{key: str(template.get(key) or "") for key in ("template_id", "template_version")
                   if template.get(key)},
                "target": self._plan_target(target),
                "bindings": [dict(b) for b in (self._bindings | (self._trial_bindings if include_trials else {})).values()],
                "match_field": "" if self._grid_active else self.match_combo.currentData() or "",
                "row_name_source": "" if self._grid_active else self.row_name_combo.currentData() or "",
                "row_policy": self._row_policy(), "account_filter": copy.deepcopy(self._account_filter)}

    def _row_policy(self):
        return {"matched": self.matched_action_combo.currentData(),
                "unmatched": self.unmatched_action_combo.currentData()}

    def _fill_row_policy(self, value=None):
        policy = service.normalize_row_policy(value, add_only=self._business_request is not None)
        self.matched_action_combo.blockSignals(True)
        self.unmatched_action_combo.blockSignals(True)
        self.matched_action_combo.clear()
        if self._business_request is None:
            self.matched_action_combo.addItem("更新", "update")
        self.matched_action_combo.addItem("跳过", "skip")
        self.matched_action_combo.setCurrentIndex(
            self.matched_action_combo.findData(policy["matched"]))
        self.unmatched_action_combo.setCurrentIndex(
            self.unmatched_action_combo.findData(policy["unmatched"]))
        self.matched_action_combo.setToolTip(
            "业务上传仅新增记录，已匹配行保持跳过" if self._business_request is not None else
            "唯一匹配已有行时，只更新有差异的映射字段或跳过；内容相同始终不写入")
        self.matched_action_combo.blockSignals(False)
        self.unmatched_action_combo.blockSignals(False)

    def _row_policy_changed(self, *_args):
        if not self._loading:
            self._invalidate("行处理策略已变化，请重新测试对应并确认")

    def _complete_matching_from_bindings(self):
        if (self.target_combo.currentData() or {}).get("kind") == "grid":
            return False
        bindings = list((self._bindings | self._trial_bindings).values())
        target_counts = Counter(binding.get("target") for binding in bindings)
        candidates = [binding for binding in bindings
                      if self.row_name_combo.findData(binding.get("source")) >= 0
                      and self.match_combo.findData(binding.get("target")) >= 0
                      and target_counts[binding.get("target")] == 1]
        match = self.match_combo.currentData()
        selected = next((binding for binding in candidates
                         if binding.get("target") == match), None) if match else (
            next((binding for binding in candidates
                  if binding.get("source") == self._source_field_key), None)
            or (candidates[0] if len(candidates) == 1 else None))
        if selected is None:
            return False
        changed = False
        for combo, value in ((self.match_combo, selected["target"]),
                             (self.row_name_combo, selected["source"])):
            if not combo.currentData():
                combo.blockSignals(True)
                combo.setCurrentIndex(combo.findData(value))
                combo.blockSignals(False)
                changed = True
        return changed

    def _matching_target_name(self):
        target = self.target_combo.currentData() or {}
        return (f"{target.get('tab_name') or '未选择表格'}"
                f" [{target.get('tab_id') or '无表ID'}]")

    def _matching_requirements(self, plan=None):
        plan = self._plan(include_trials=True) if plan is None else plan
        missing = []
        if not self.target_check.isChecked():
            missing.append((f"核对当前目标「{self._matching_target_name()}」：勾选「确认此表」或开始时弹窗确认",
                            self.target_check))
        if self._grid_active:
            if not plan["bindings"]:
                missing.append(("在临时测试组选择来源字段并指定目标单元格", self.apply_binding_btn))
            return missing
        if not plan["row_name_source"]:
            missing.append(("选择行名称来源", self.row_name_combo))
        if not plan["match_field"]:
            missing.append(("选择对应匹配字段，并为该列添加唯一一条来源对应", self.match_combo))
        elif sum(str(b.get("target") or "") == plan["match_field"]
                 for b in plan["bindings"]) != 1:
            missing.append(("为对应匹配字段添加唯一一条来源对应（在临时测试组中添加）", self.match_combo))
        return missing

    def _report_match_blocked(self, reasons):
        if self._grid_active:
            self.status.setText("未核对单元格。" + "、".join(reasons))
            return
        if self._rule_test is not None:
            evidence = "现有字段规则参考保留；补齐设置后将重新测试规则和行匹配。"
        elif self._preview is not None:
            evidence = "上次行匹配结果保留；处理当前设置后点击「开始行匹配」重新测试。"
        else:
            evidence = "当前没有有效测试结果；补齐设置后点击「开始行匹配」重新测试规则和行匹配。"
        message = "行匹配尚未开始：\n" + "\n".join("• " + reason for reason in reasons) + "\n" + evidence
        self.match_hint.setText(message)
        self.status.setText(message)
        self.workflow_state.setText("行匹配待完成：" + reasons[0])
        self._render_actions()
        self._action_empty.setText(message)

    def _open_match_setup(self):
        if self._busy or self._closed:
            return
        if self._grid_active:
            self.detail_tabs.setCurrentIndex(2)
            self._update_buttons()
            return
        if self._complete_matching_from_bindings():
            self._invalidate("已沿用现有字段对应补齐行匹配设置，可直接开始匹配")
        self.detail_tabs.setCurrentIndex(2)
        missing = self._matching_requirements()
        self.match_hint.setText("待补设置：\n" + "\n".join("• " + text for text, _ in missing)
                                if missing else "设置已齐全，点击「开始行匹配」查看记录差异")
        control = missing[0][1] if missing else self.match_btn
        if self._has_mapping_draft():
            self._report_match_blocked(["请先回到「临时测试组」更新测试项，再开始行匹配"])
        elif missing:
            self._report_match_blocked([text for text, _ in missing])
        if self.match_setup.isAncestorOf(control):
            self.match_options_scroll.ensureWidgetVisible(control)
        control.setFocus(Qt.OtherFocusReason)
        self.workspace_scroll.ensureWidgetVisible(control, 0, 16)

    def _confirm_matching_target(self):
        current = self.target_combo.currentData() or {}
        target = {key: current.get(key) for key in ("doc_key", "doc_name", "tab_id", "tab_name")}
        dataset = self.dataset_combo.currentData() or {}
        selection = self._selection_key(dataset, target)
        revision = self._revision
        choice = QMessageBox(self)
        choice.setWindowTitle("确认匹配目标")
        choice.setTextFormat(Qt.PlainText)
        criteria = ("按列标和原表行号核对单元格，仅预览本地差异。" if self._grid_active else
                    f"行名称来源：{self.row_name_combo.currentText()}\n匹配字段：{self.match_combo.currentText()}")
        choice.setText(
            f"文档：{target.get('doc_name') or target.get('doc_key') or '未选择文档'}"
            f" [{target.get('doc_key') or '无文档ID'}]\n"
            f"目标表：{self._matching_target_name()}\n{criteria}")
        choice.setInformativeText("将使用已读取的参考数据和字段对应进行本地比对。")
        confirm = choice.addButton("确认并核对" if self._grid_active else "确认并开始匹配", QMessageBox.AcceptRole)
        confirm.setProperty("variant", "primary")
        cancel = choice.addButton("取消", QMessageBox.RejectRole)
        choice.setDefaultButton(confirm)
        choice.setEscapeButton(cancel)
        self._confirming_match = True
        try:
            choice.exec()
        finally:
            self._confirming_match = False
        if (self._closed or self._busy or revision != self._revision
                or selection != self._selection_key(
                    self.dataset_combo.currentData() or {}, self.target_combo.currentData() or {})):
            if not self._closed:
                self._report_match_blocked(["确认期间来源或目标已变化，请核对后重新开始"])
            return False
        if choice.clickedButton() is not confirm:
            self._report_match_blocked(["已取消目标确认，可重新测试" if self._grid_active else
                                        "已取消目标确认；再次点击「开始行匹配」可继续"])
            return False
        self.target_check.setChecked(True)
        return True

    def _start_matching(self):
        if self._busy or self._closed or self._confirming_match:
            return
        self._open_match_setup()
        if self._has_mapping_draft():
            self._report_match_blocked(["请先回到「临时测试组」更新测试项，再开始行匹配"])
            return
        if any(control is not self.target_check for _, control in self._matching_requirements()):
            return
        if not self.target_check.isChecked() and not self._confirm_matching_target():
            return
        self._run_preview(show_match=True)

    def _run_preview(self, _checked=False, *, show_match=False):
        if self._busy or self._closed or self._confirming_match:
            return
        if self._has_mapping_draft():
            self._invalidate("请先点击「加入测试组」或「更新测试项」，再测试")
            self.detail_tabs.setCurrentIndex(1)
            return
        dataset, target = self.dataset_combo.currentData(), self.target_combo.currentData()
        if not dataset or not target:
            self._invalidate("请先读取A来源并选择腾讯目标表")
            self.detail_tabs.setCurrentIndex(1)
            return
        plan = self._plan(include_trials=True)
        if not plan["bindings"]:
            self._invalidate("请先选择拟改值来源并指定单元格，加入临时测试组" if self._grid_active else
                             "请先选择来源字段和目标列，加入临时测试组")
            self.detail_tabs.setCurrentIndex(0 if self._grid_active else 1)
            return
        if self._grid_active:
            if not self.target_check.isChecked() and not self._confirm_matching_target():
                return
            show_match = True
        missing = [text for text, _ in self._matching_requirements(plan)]
        self._invalidate("正在测试临时组与已有对应")
        self._test_message = "正在测试字段规则…"
        self._render_results()
        self._render_actions()
        self.detail_tabs.setCurrentIndex(2 if show_match else 1)
        revision = self._revision
        request = copy.deepcopy(self._business_request)
        attachment_targets = self._attachment_targets()

        def done(preview):
            if self._closed or revision != self._revision:
                return
            if missing:
                self._rule_test = preview
            else:
                self._preview = preview
            errors = preview.get("errors") or []
            if missing:
                message = (f"已显示 {len(preview.get('details') or [])} 条字段规则参考；尚未执行行匹配\n"
                           + ("规则存在错误，请查看结果并调整" if errors else
                              "点击「设置行匹配」补齐设置，再开始行匹配并确认绑定"))
            else:
                message = (f"有 {len(errors)} 项错误，请查看单元格差异。{errors[0]}" if errors and self._grid_active else
                    "校对未通过：" + "；".join(map(str, errors)) if errors else
                    f"已核对 {len(preview['actions'])} 个单元格，确认绑定后可保存方案" if self._grid_active else
                    f"已测试 {len(preview.get('details') or [])} 条记录；请查看结果和差异，再确认绑定")
            self._test_message = message
            self._refresh_pair_values()
            self._render_results()
            self._render_actions()
            self.status.setText(message)
            if preview.get("warnings"):
                self.status.setText(self.status.text() + "\n" + "；".join(map(str, preview["warnings"])))
            self.detail_tabs.setCurrentIndex(2 if show_match else 1)
            self._update_buttons()
            if show_match and self.handoff_btn.isEnabled() and self.window().isActiveWindow():
                self.handoff_btn.setFocus(Qt.OtherFocusReason)

        def progress(message):
            def update():
                if not self._closed and revision == self._revision and self._busy:
                    self.status.setText(str(message))
            post_to_main(update)

        def failed(message):
            if self._closed or revision != self._revision:
                return
            self._preview = self._rule_test = None
            self.status.setText(message)
            self._test_message = "测试未完成\n" + message + "\n本次没有可确认的测试结果，请调整后重试"
            self._render_results()
            self._render_actions()
            self._update_buttons()

        def work():
            if missing:
                return service.rule_reference(dataset, plan, target, missing=missing,
                    cancel=self._cancel.is_set, progress=progress)
            if request is not None:
                return business.local_preview(
                    request, plan, attachment_targets=attachment_targets, cancel=self._cancel.is_set)
            return service.preview(
                dataset, plan, target, cancel=self._cancel.is_set,
                progress=progress)

        self._run(work,
            done, "正在转换字段并生成测试结果…", failed=failed)

    def _sync_match_filter(self, *_args):
        labels = {"all": "全部", "matched": "已匹配", "unmatched": "未匹配"}
        following = {"all": "matched", "matched": "unmatched", "unmatched": "all"}
        self.match_filter_btn.setText(f"筛选 {labels[self._match_filter]}")
        self.match_filter_btn.setToolTip(
            f"当前显示{labels[self._match_filter]}行；点击显示{labels[following[self._match_filter]]}行\n"
            "同时筛选逐行结果和差异清单，只改变显示，不改变交接范围\n"
            "错误或待云端比对行仅在“全部”中显示"
            if self._preview is not None else
            "请先测试对应，再按“已匹配 → 未匹配 → 全部”循环筛选")
        self.match_filter_btn.setEnabled(not self._busy and self._preview is not None)
        self.match_filter_btn.setVisible(
            not self._grid_active and self._preview is not None and self.detail_tabs.currentIndex() in {1, 2})

    def _cycle_match_filter(self):
        if self._busy or self._preview is None:
            return
        self._match_filter = {"all": "matched", "matched": "unmatched",
                              "unmatched": "all"}[self._match_filter]
        self._result_page = self._action_page = 1
        self._render_results()
        self._render_actions()
        self._sync_match_filter()
        if self.detail_tabs.currentIndex() == 0:
            self.detail_tabs.setCurrentIndex(1)

    def _filter_match_rows(self, records):
        if self._match_filter == "all":
            return records
        row_nos = set()
        for action in (self._preview or {}).get("actions") or []:
            op = action.get("op")
            if op in {"更新", "不变"}:
                state = "matched"
            elif op == "新增":
                state = "unmatched"
            elif op == "跳过":
                state = "matched" if action.get("record_id") else "unmatched"
            else:
                # 错误和待比对并不代表云端没有匹配，只在全部中展示。
                continue
            if state == self._match_filter:
                row_nos.add(action.get("row_no"))
        return [record for record in records if record.get("row_no") in row_nos]

    def _render_results(self):
        records = (self._preview or self._rule_test or {}).get("details") or []
        self._result_empty.setText(self._test_message)
        self._result_empty.setVisible(not records)
        self.result_table.setVisible(bool(records))
        for widget in self._result_pager:
            widget.setVisible(bool(records))
        records = self._filter_match_rows(records)
        records = self._ordered(records, self.result_table, lambda r, c: _text(self._result_values(r)[c]))
        records = self._slice(records, "result")
        self.result_table.setRowCount(len(records))
        for row, record in enumerate(records):
            self._fill_values(self.result_table, row, self._result_values(record))
        table_columns.fit_table_columns(self.result_table)

    def _result_values(self, record):
        if self._grid_active:
            address = record.get("address") or record.get("row_name") or ""
            return [record.get("row_no"), address, (record.get("source") or {}).get(address),
                    (record.get("final") or {}).get(address), "；".join(record.get("errors") or []) or "通过"]
        final = _text(record.get("final"))
        for role, label in (("cover", "封面图"), ("comment", "评论区图片")):
            attachment = (record.get("attachments") or {}).get(role)
            if attachment is None:
                continue
            fid = attachment.get("target") or ""
            names = "、".join(str(item.get("name") or "未命名图片")
                              for item in attachment.get("files") or [])
            destination = f"[{fid}] · {attachment.get('selected', 0)} 张" if fid else "不写入"
            final += f"\n{label}：{destination}" + (f" · {names}" if names else "")
        result = "；".join(map(str, record.get("errors") or []))
        if record.get("rule_only"):
            result = (result or "规则通过") + "；未完成行匹配"
            if record.get("deferred"):
                result += "；目标选项待实时核验"
            if record.get("notes"):
                result += "；" + "；".join(record["notes"])
        return [record.get("row_no"), record.get("row_name"), record.get("source"), final, result or "通过"]

    def _render_actions(self):
        if self._rule_test is not None:
            self._action_empty.setText("字段规则已测试，尚未执行行匹配。\n"
                "请补齐上方目标确认、行名称与匹配字段，点击「开始行匹配」。")
        else:
            self._action_empty.setText(self._test_message)
        self._action_empty.setVisible(self._preview is None)
        self.action_table.setVisible(self._preview is not None)
        for widget in self._action_pager:
            widget.setVisible(self._preview is not None)
        records = (self._preview or {}).get("actions") or []
        records = self._filter_match_rows(records)
        keys = ("row_no", "op", "key", "message")
        records = self._ordered(records, self.action_table, lambda r, c: r.get(keys[c]))
        records = self._slice(records, "action")
        self.action_table.setRowCount(len(records))
        for row, record in enumerate(records):
            values = [record.get(key) for key in keys]
            if self._grid_active and values[1] == "更新":
                values[1] = "拟修改"
            self._fill_values(self.action_table, row, values)
            self.action_table.item(row, 3).setToolTip(_text(record.get("changes") or record.get("message") or ""))
        table_columns.fit_table_columns(self.action_table)

    @staticmethod
    def _fill_values(table, row, values):
        for col, value in enumerate(values):
            text = _text(value)
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            table.setItem(row, col, item)

    def _handoff(self):
        if self._business_request is None:
            self.status.setText("普通校对可查看、测试和保存字段方案；请从业务上传入口编辑并确认上传。")
            return
        if (self._has_mapping_draft() or self._trial_bindings or not self._preview
                or not self.proof_check.isChecked() or not self.target_check.isChecked()):
            return
        preview, revision = self._preview, self._revision

        def done(payload):
            if revision != self._revision:
                self.status.setText("来源或规则已变化，请重新测试对应")
                return
            if self.page.accept_proofread(payload):
                self.status.setText("已返回录入页面，请在那里对比云端并选择要录入的行")
                self.window().hide()

        self._run(lambda: business.handoff(preview, cancel=self._cancel.is_set),
                  done, "正在核验来源并返回录入页面…")

    def _choose_plan(self, *_args):
        if self._loading or self._busy or self._business_request is not None:
            return
        self._remember_session()
        plan = self.plan_combo.currentData()
        default_choice = bool(plan and plan.get("__default__"))
        if plan and not default_choice and not any(
                (target.get("doc_key"), target.get("tab_id")) ==
                ((plan.get("target") or {}).get("doc_key"),
                 (plan.get("target") or {}).get("tab_id")) for target in self._targets):
            self.plan_combo.blockSignals(True)
            self.plan_combo.setCurrentIndex(0)
            self.plan_combo.blockSignals(False)
            self.status.setText("方案目标表不在当前文档快照中，未载入；请回到原文档并同步该表")
            return
        self._manual_target_field = self._pending_target_field = None
        self._invalidate("校对方案已变化，请重新校对")
        if not plan:
            self.plan_name.clear()
            self._pending_plan = None
            self._render_bindings()
            return
        if default_choice:
            self.plan_name.clear()
            self._pending_plan = None
            self._sample_limit, self._sample_offset = 3, 0
            self._sample_reload_state = None
            if (self.dataset_combo.currentData() and self.target_combo.currentData()
                    and self.source_combo.currentData() != "bridge-context"):
                self._load_defaults()
            else:
                self.status.setText(
                    "已显示内置自动写入字段预览；选择左侧来源数据集与右侧目标表后按当前表生成对应")
                self._render_bindings()
            return
        self.plan_name.setText(plan.get("name") or "")
        self._sample_limit, self._sample_offset = 3, 0
        self._sample_reload_state = None
        self._pending_plan = copy.deepcopy(plan)
        self.source_combo.blockSignals(True)
        source_id = plan.get('source_id')
        index = self.source_combo.findData('bridge-context' if source_id == 'bridge_context' else source_id)
        if index < 0:
            entry = next((item for item in service.catalog()
                          if item["id"] == plan.get("source_id")), None)
            if entry is not None:
                self._catalog.append(entry)
                self.source_combo.addItem(
                    f"{entry['label']} · {entry['function_path']}（方案来源，待读取）", entry["id"])
                index = self.source_combo.count() - 1
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        if index < 0:
            self._pending_plan = None
            self._datasets = []
            self.dataset_combo.blockSignals(True)
            self.dataset_combo.clear()
            self.dataset_combo.blockSignals(False)
            self._dataset_changed()
            self.status.setText("请先选择同结构的导出文件，再载入此方案" if plan.get("source_id") == "local-file"
                                else "请在中间层用当前候选打开校对，再载入上传方案" if source_id == 'bridge_context'
                                 else "方案来源当前不可用，请重新选择A来源")
            return
        self._load_source()

    def _save_plan(self, _checked=False, *, close_after=False):
        if self._busy or self._business_request is not None:
            return
        saving_draft = (bool(self._trial_bindings) or not bool(self._active_dataset().get("rows"))
                        or not self._preview or bool(self._preview.get("errors")))
        if self._has_mapping_draft():
            self.status.setText("请先将当前字段选择加入测试组，再保存草稿")
            return
        plan = self._plan(include_trials=saving_draft)
        plan["draft"] = saving_draft
        plan["validation_state"] = ("confirmed" if not saving_draft and self._preview
                                     and not self._preview.get("errors") else "untested")
        if not plan["name"]:
            name, accepted = QInputDialog.getText(self, "保存方案", "方案名称")
            if not accepted or not name.strip():
                self.status.setText("当前配置已保留在窗口；填写方案名称后可保存")
                return
            plan["name"] = name.strip()
            self.plan_name.setText(plan["name"])

        def work():
            saved = service.save_plan(plan)
            return saved, service.list_plans()

        def done(result):
            saved, self._plans = result
            self._fill_plans(saved.get("id") or "")
            self._mark_loaded_selection()
            self.status.setText(
                "未测试草稿已保存；补充真实样例后需测试并确认绑定" if saving_draft else
                "校对方案已保存；只保存规则，不保存来源数据或登录信息")
            if close_after:
                self.window().hide()

        self._run(work, done, "正在保存校对方案…")

    def _manage_upload_binding(self):
        if self._busy or self._business_request is not None:
            return
        target = self._plan_target(self.target_combo.currentData() or {})
        saved = self.plan_combo.currentData() or {}
        choices = {'中间层（桌面和网页）': 'bridge'}
        if target.get('tab_id') == 'ss_h2uh2s':
            choices.update({'作品直传': 'direct', '命令行导入': 'cli'})
        label, ok = QInputDialog.getItem(self, '上传方案关联', '选择使用此方案的入口', list(choices), 0, False)
        if not ok:
            return
        origin = choices[label]

        def show(link):
            if target != self._plan_target(self.target_combo.currentData() or {}):
                return
            before = link.get('name') or '内置规则'
            if link.get('expired'):
                before += '（已变化，需重测）'
            options = []
            if saved.get('id') and not saved.get('draft') and saved.get('source_id') == 'bridge_context':
                options.append('关联已保存的「' + saved['name'] + '」')
            if link:
                options.append('解除关联，恢复内置规则')
            note = f"{target.get('tab_name') or target['tab_id']} · {label}\n当前使用 {before}"
            if not options:
                QMessageBox.information(self, '上传方案关联', note +
                    '\n请用中间层当前候选测试并保存方案，匹配已有行时选择跳过。')
                return
            action, ok = QInputDialog.getItem(self, '上传方案关联', note, options, 0, False)
            if not ok:
                return
            plan = saved if action.startswith('关联') else None
            self._run(lambda: service.set_upload_binding(target, origin, plan, link),
                      lambda _result: self.status.setText(f"{label} · {action}，下次校对时生效"),
                      '正在保存上传方案关联…')

        self._run(lambda: service.upload_binding(target, origin), show, '正在读取上传方案关联…')

    def _delete_plan(self):
        if self._busy or self._business_request is not None:
            return
        plan = self.plan_combo.currentData() or {}
        if not plan.get("id"):
            return
        if QMessageBox.question(self, "删除校对方案", f"删除“{plan.get('name') or plan['id']}”的校对规则？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return

        def work():
            service.delete_plan(plan["id"])
            return service.list_plans()

        def done(plans):
            self._plans = plans
            self._fill_plans()
            self.plan_name.clear()
            self._invalidate("校对方案已删除")

        self._run(work, done, "正在删除校对方案…")

    def _attachment_targets(self):
        return {"cover": self.cover_combo.currentData() or "",
                "comment": self.comment_combo.currentData() or ""}

    def _fill_attachment_fields(self, selected):
        for role, combo in (("cover", self.cover_combo), ("comment", self.comment_combo)):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("不写入", "")
            for field in (self.target_combo.currentData() or {}).get("columns") or []:
                if int(field.get("fieldType") or 0) == 5:
                    fid = field.get("fieldID") or field.get("id")
                    combo.addItem(f"{field.get('fieldTitle') or field.get('name') or fid} [{fid}]", fid)
            wanted = str((selected or {}).get(role) or "")
            index = combo.findData(wanted)
            if wanted and index < 0:
                combo.addItem(f"原字段已失效 [{wanted}]", wanted)
                index = combo.count() - 1
            combo.setCurrentIndex(max(0, index))
            combo.blockSignals(False)
        self._refresh_attachment_summary()

    def _refresh_attachment_summary(self):
        summaries = []
        for role, label, combo in (("cover", "封面图", self.cover_combo),
                                   ("comment", "评论区图片", self.comment_combo)):
            files = [image for record in (self._business_request or {}).get("records") or []
                     for image in (record.get("attachments") or {}).get(role) or []]
            names = [str(item.get("name") or "未命名图片") for item in files]
            selected = bool(combo.currentData())
            summaries.append(f"{label}：来源 {len(files)} 张 / 本次写入 {len(files) if selected else 0} 张")
            combo.setToolTip(f"{combo.currentText()}\n{label}共 {len(files)} 张"
                             + ("\n" + "\n".join(names) if names else ""))
        self.attachment_info.setText("；".join(summaries))
        self.attachment_info.setToolTip("\n\n".join(
            combo.toolTip() for combo in (self.cover_combo, self.comment_combo)))

    def _attachment_changed(self, *_args):
        if self._loading:
            return
        self._refresh_attachment_summary()
        self._invalidate("附件对应已变化，请重新校对")

    def clear_business_context(self):
        """返回普通校对入口时，恢复目录与来源控件。"""
        if self._business_request is None:
            return True
        if self._busy:
            self.status.setText("已有校对任务，请先取消或等待任务完成后切换来源")
            return False
        if not self._allow_mapping_navigation():
            return False
        self.page.invalidate_proofread_handoff(self._business_request["request_id"])
        self._business_request = None
        self._loaded_selection = None
        self._sample_reload_state = None
        self._fill_row_policy()
        self._manual_target_field = None
        self._pending_target_field = None
        self._context_target = self._context_dataset = self._pending_plan = None
        self._targets, self._datasets, self._fields, self._bindings = [], [], [], {}
        self._trial_bindings = {}
        self._default_state = None
        self._loading = True
        for combo in (self.source_combo, self.dataset_combo, self.target_combo,
                      self.row_name_combo, self.match_combo):
            combo.clear()
        self._fill_plans()
        self.plan_name.clear()
        self.target_check.setChecked(False)
        self._loading = False
        self.attachment_row.hide()
        self.attachment_info.hide()
        self._sync_mode_controls()
        self._invalidate("已返回普通校对来源")
        self._render_bindings()
        return True

    def set_business_context(self, request):
        """接收已冻结的业务上传请求，不重新生成旧字段对应。"""
        if self._busy or self._closed:
            self.status.setText("已有校对任务，请先取消或等待任务完成后重新进入")
            return False
        if (not isinstance(request, dict) or request.get("kind") != business.KIND
                or not request.get("request_id") or not isinstance(request.get("dataset"), dict)
                or not isinstance(request.get("plan"), dict) or not isinstance(request.get("target"), dict)):
            self.status.setText("业务校对请求不完整，请从原功能重新进入")
            return False
        if not self._allow_mapping_navigation():
            return False
        if self._business_request is not None:
            self.page.invalidate_proofread_handoff(self._business_request["request_id"])
        self._remember_session()
        self._business_request = frozen = copy.deepcopy(request)
        self._manual_target_field = None
        self._pending_target_field = None
        dataset, plan = frozen["dataset"], frozen["plan"]
        # Permission is display state, never part of the frozen upload request.
        target = copy.deepcopy(frozen["target"])
        target["writable"] = False
        self._context_target = self._context_dataset = self._pending_plan = None
        self._datasets, self._targets, self._fields, self._bindings = [dataset], [target], [], {}
        self._trial_bindings = {}
        self._default_state = None
        self._loading = True
        self.plan_combo.clear()
        self.plan_combo.addItem("本次业务校对", None)
        self.plan_name.setText(plan.get("name") or "本次业务校对")
        self.source_combo.clear()
        self.source_combo.addItem(dataset.get("source_name") or frozen.get("source") or "本次业务来源",
                                  dataset.get("source_id") or "business_upload")
        self.dataset_combo.clear()
        self.dataset_combo.addItem(
            f"{dataset.get('name') or '本次业务记录'} · {len(dataset.get('rows') or [])} 行", dataset)
        self.target_combo.clear()
        self.target_combo.addItem(
            f"{target.get('doc_name') or target.get('doc_key')} · "
            f"{target.get('tab_name') or '未命名表'} [{target.get('tab_id')}]", target)
        self.target_check.setChecked(False)
        self.row_name_combo.clear()
        self._fill_match_fields()
        self._target_caption()
        self._fill_attachment_fields(frozen.get("attachment_targets") or {})
        self.source_path.setText(
            f"左侧功能位置：{dataset.get('function_path') or '业务上传入口'}"
            f"\n来源：{dataset.get('source_name') or frozen.get('source') or '本次业务来源'}"
            f" · {len(dataset.get('rows') or [])} 行 · 本次记录和目标表已固定")
        self.source_path.setToolTip("字段与规则可调整；如需重选业务记录，请回到来源功能重新准备")
        self._loading = False
        self.attachment_row.show()
        self.attachment_info.show()
        self._sync_mode_controls()
        self._invalidate("正在整理本次业务来源字段")
        self._render_bindings()

        def done(result):
            fields, writable = result
            target["writable"] = writable
            self.target_combo.setItemData(0, target)
            self._loading = True
            self._fill_source_fields(fields)
            self._apply_rule_plan(plan, is_default=True)
            self._loading = False
            self._binding_page = 1
            self._render_bindings()
            self._target_caption()
            self.status.setText(
                f"本次业务已读取：{len(dataset.get('rows') or [])} 行，{len(fields)} 个字段；"
                "请确认目标表并校对字段、行对应及附件计划")
            self._update_buttons()

        def work():
            from toolbox.tcdoc import table_scope
            fields = service.fields(dataset, cancel=self._cancel.is_set)
            return fields, table_scope.write_access(target.get("doc_key"), target.get("tab_id"))

        return self._run(work, done, "正在整理冻结来源字段，不重新读取旧对应…")

    def set_document_context(self, doc, tab_id=""):
        """普通入口沿用主页面文档；不把目录首项当作用户选择。"""
        doc = doc or {}
        key = str(doc.get("key") or doc.get("doc_key") or "")
        if not key:
            self.status.setText("主页面尚未选择腾讯文档，请先选择需要校对的文档")
            return False
        tab_id = str(tab_id or "")
        same_document = self._document_context.get("doc_key") == key
        current = self.target_combo.currentData() or {}
        ordinary = self._business_request is None and self._context_dataset is None
        if (same_document and ordinary and self._catalog
                and (not tab_id or current.get("tab_id") == tab_id)):
            return True
        if self._busy:
            self.status.setText("已有校对任务，请先取消或等待完成后再切换目标文档")
            return False
        if self._business_request is None and not self._allow_mapping_navigation():
            return False
        if not self.clear_business_context():
            return False
        self._document_context = {"doc_key": key,
                                  "doc_name": str(doc.get("name") or doc.get("doc_name") or key),
                                  "tab_id": tab_id}
        self._manual_target_field = self._pending_target_field = None
        self._context_target = self._context_dataset = self._pending_plan = None
        self.plan_combo.blockSignals(True)
        self.plan_combo.setCurrentIndex(0)
        self.plan_combo.blockSignals(False)
        self.plan_name.clear()
        # Only an explicit, current-page tab may preselect a child table.
        self._loading = True
        self.target_combo.setCurrentIndex(-1)
        self._loading = False
        self.refresh()
        return True

    def set_context(self, target, rows, evidence=None):
        """接受中间层内存候选行，不要求用户导出再选择文件。"""
        if self._busy:
            self.status.setText("已有读取任务，请先取消或等待读取完成后重新进入校对")
            return False
        if self._business_request is None and not self._allow_mapping_navigation():
            return False
        if not self.clear_business_context():
            return False
        self._context_target = dict(target or {})
        self._manual_target_field = self._pending_target_field = None
        self._document_context = {key: self._context_target.get(key) or ""
                                  for key in ("doc_key", "doc_name", "tab_id")}
        self.plan_combo.blockSignals(True)
        self.plan_combo.setCurrentIndex(0)
        self.plan_combo.blockSignals(False)
        self._context_dataset = {
            "id": "bridge-context", "name": "当前待录入数据",
            "source_id": "bridge-context",
            "source_name": self._context_target.get("source_name") or "腾讯文档待录入数据",
            "function_path": self._context_target.get("function_path") or "腾讯文档 → 数据录入",
            "format": "memory",
            "status": "会话数据", "message": "使用当前候选行",
            "rows": copy.deepcopy(rows or []), "evidence": copy.deepcopy(evidence or []),
        }
        self.source_combo.blockSignals(True)
        index = self.source_combo.findData("bridge-context")
        if index < 0:
            self.source_combo.addItem("当前待录入数据", "bridge-context")
            index = self.source_combo.count() - 1
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        self._loading = True
        self.target_check.setChecked(False)
        self._select_target(self._context_target)
        self._loading = False
        self._pending_plan = None
        if (not self._targets or any(item.get("doc_key") != self._document_context["doc_key"]
                                     for item in self._targets)
                or not any((item.get("doc_key"), item.get("tab_id")) ==
                           (self._context_target.get("doc_key"), self._context_target.get("tab_id"))
                           for item in self._targets)):
            self.refresh()
        else:
            self._load_source()
        return True

    def shutdown(self):
        self._closed = True
        self._reference_timer.stop()
        self._reference_pending = None
        self._cancel.set()

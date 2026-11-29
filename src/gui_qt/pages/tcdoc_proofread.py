"""腾讯文档校对层：业务来源、字段规则和交接前逐行核对。"""

from __future__ import annotations

import copy
import json
import threading

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QTableWidget,
    QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt import table_columns, table_sort
from gui_qt.common import post_to_main, run_bg
from toolbox.tcdoc.proofreading import business, service


def _text(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return "" if value is None else str(value)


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
        self.panel.action_row.insertWidget(2, buttons)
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
    """只读取来源和本地目标快照；确认后交给已有中间层执行。"""

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self._closed = self._busy = self._loading = False
        self._revision = 0
        self._cancel = threading.Event()
        self._datasets: list[dict] = []
        self._fields: list[dict] = []
        self._targets: list[dict] = []
        self._plans: list[dict] = []
        self._bindings: dict[str, dict] = {}
        self._preview: dict | None = None
        self._pending_plan: dict | None = None
        self._default_state: dict | None = None
        self._context_target: dict | None = None
        self._context_dataset: dict | None = None
        self._business_request: dict | None = None
        self._page_size = 200
        self._binding_page = self._result_page = self._action_page = 1
        self._widgets: list[QWidget] = []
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
        bar.addWidget(label, 1)
        bar.addWidget(previous)
        bar.addWidget(following)
        setattr(self, f"_{key}_pager", (previous, following, label))
        return bar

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
        self.plan_name = QLineEdit()
        self.plan_name.setPlaceholderText("方案名称")
        plans.addWidget(self.plan_name, 1)
        self.save_btn = QPushButton("保存方案")
        self.save_btn.clicked.connect(self._save_plan)
        plans.addWidget(self.save_btn)
        self.delete_btn = QPushButton("删除方案")
        self.delete_btn.setProperty("variant", "danger")
        self.delete_btn.clicked.connect(self._delete_plan)
        plans.addWidget(self.delete_btn)
        bar.addLayout(plans)
        source = QHBoxLayout()
        source.addWidget(QLabel("A来源"))
        self.source_combo = self._combo()
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        source.addWidget(self.source_combo, 2)
        source.addWidget(QLabel("数据集"))
        self.dataset_combo = self._combo()
        self.dataset_combo.currentIndexChanged.connect(self._dataset_changed)
        source.addWidget(self.dataset_combo, 2)
        self.reload_btn = QPushButton("重读来源")
        self.reload_btn.clicked.connect(self._load_source)
        source.addWidget(self.reload_btn)
        self.defaults_btn = QPushButton("恢复原有默认")
        self.defaults_btn.setToolTip("沿用原自动获取与字段对应作为当前默认；可调整后再保存方案")
        self.defaults_btn.clicked.connect(self._restore_defaults)
        source.addWidget(self.defaults_btn)
        bar.addLayout(source)
        self.source_path = QLabel("来源位置：尚未读取")
        self.source_path.setWordWrap(True)
        self.source_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bar.addWidget(self.source_path)
        target = QHBoxLayout()
        target.addWidget(QLabel("腾讯目标表"))
        self.target_combo = self._combo()
        self.target_combo.currentIndexChanged.connect(self._target_changed)
        target.addWidget(self.target_combo, 1)
        self.target_check = QCheckBox("确认此表")
        self.target_check.toggled.connect(lambda *_: self._invalidate("目标表确认已变化，请重新校对"))
        target.addWidget(self.target_check)
        self.cloud_btn = QPushButton("云端编辑")
        self.cloud_btn.setToolTip("打开既有云端数据编辑；仍需连接和确认回写")
        self.cloud_btn.clicked.connect(self.page.open_tcdoc_cloud)
        target.addWidget(self.cloud_btn)
        self.refresh_btn = QPushButton("刷新目录")
        self.refresh_btn.clicked.connect(self.refresh)
        target.addWidget(self.refresh_btn)
        bar.addLayout(target)
        self.target_info = QLabel("目标表名、表ID和文档ID会在此显示")
        self.target_info.setWordWrap(True)
        self.target_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bar.addWidget(self.target_info)
        rows = QHBoxLayout()
        rows.addWidget(QLabel("行名称来源"))
        self.row_name_combo = self._combo()
        self.row_name_combo.currentIndexChanged.connect(
            lambda *_: self._invalidate("行名称来源已变化，请重新校对"))
        rows.addWidget(self.row_name_combo, 1)
        rows.addWidget(QLabel("对应匹配字段"))
        self.match_combo = self._combo()
        self.match_combo.setToolTip("以目标字段匹配已有记录；应选择唯一编号或链接")
        self.match_combo.currentIndexChanged.connect(
            lambda *_: self._invalidate("行对应关系已变化，请重新校对"))
        rows.addWidget(self.match_combo, 1)
        bar.addLayout(rows)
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
        self.options_scroll.setMinimumHeight(100)
        self.options_scroll.setWidget(toolbar)
        root.addWidget(self.options_scroll)
        self.detail_tabs = QTabWidget()
        self.detail_tabs.setObjectName("tcdocProofreadDetails")
        self.detail_tabs.setStyleSheet(
            "QTabWidget#tcdocProofreadDetails::pane { border: 0; }"
            "QTabWidget#tcdocProofreadDetails QTabBar::tab { border: 0;"
            " border-bottom: 2px solid transparent; border-radius: 0; }"
            "QTabWidget#tcdocProofreadDetails QTabBar::tab:selected {"
            " border-bottom-color: palette(highlight); }")
        self.binding_table = self._table(
            ("使用", "来源字段与值", "处理规则", "规则参数", "腾讯目标字段"),
            lambda *_: self._sort_table("binding", self._render_bindings), skip=(0,))
        self.binding_table.itemChanged.connect(self._binding_checked)
        self.result_table = self._table(
            ("行号", "行名称", "A来源值", "最终字段数据", "校对结果"),
            lambda *_: self._sort_table("result", self._render_results))
        self.action_table = self._table(
            ("行号", "中间层操作", "对应匹配值", "差异说明"),
            lambda *_: self._sort_table("action", self._render_actions))
        for title, table, key, callback in (
                ("字段与规则", self.binding_table, "binding", self._render_bindings),
                ("逐行结果", self.result_table, "result", self._render_results),
                ("差异清单", self.action_table, "action", self._render_actions)):
            table.setMinimumHeight(160)
            widget = QWidget()
            box = QVBoxLayout(widget)
            box.setContentsMargins(0, 8, 0, 0)
            box.addWidget(table, 1)
            box.addLayout(self._pager(key, callback))
            self.detail_tabs.addTab(widget, title)
        root.addWidget(self.detail_tabs, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(6)
        self.progress.setTextVisible(False)
        self.progress.hide()
        root.addWidget(self.progress)
        self.status = QLabel("正在准备来源目录")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        footer = self.action_row = QHBoxLayout()
        self.proof_check = QCheckBox("已核对字段、行名称和对应关系")
        self.proof_check.toggled.connect(self._update_buttons)
        footer.addWidget(self.proof_check, 1)
        self.cancel_btn = QPushButton("取消任务")
        self.cancel_btn.clicked.connect(self._cancel.set)
        self.cancel_btn.hide()
        footer.addWidget(self.cancel_btn)
        self.preview_btn = QPushButton("生成校对结果")
        self.preview_btn.clicked.connect(self._run_preview)
        footer.addWidget(self.preview_btn)
        self.handoff_btn = QPushButton("交给中间层")
        self.handoff_btn.setProperty("variant", "primary")
        self.handoff_btn.clicked.connect(self._handoff)
        footer.addWidget(self.handoff_btn)
        root.addLayout(footer)
        self._widgets = [self.plan_combo, self.plan_name, self.save_btn, self.delete_btn,
                         self.source_combo, self.dataset_combo, self.reload_btn,
                         self.defaults_btn,
                         self.target_combo, self.target_check, self.cloud_btn,
                         self.refresh_btn, self.row_name_combo, self.match_combo,
                         self.cover_combo, self.comment_combo,
                         self.binding_table, self.proof_check, self.preview_btn]
        self._update_buttons()

    def _run(self, work, done, message):
        if self._busy or self._closed:
            return False
        self._cancel.clear()
        self._set_busy(True)
        self.status.setText(message)

        def finished(result, error):
            if self._closed:
                return
            self._set_busy(False)
            if self._cancel.is_set():
                self.status.setText("任务已取消")
                return
            if error:
                self.status.setText(f"任务未完成：{error}")
                return
            try:
                done(result)
            except Exception as exc:  # noqa: BLE001 - 保留已读内容及重试入口
                self.status.setText(f"任务未完成：{exc}")

        if run_bg(work, finished, owner=self.page) is None:
            self._set_busy(False)
            self.status.setText("任务未启动，请重试")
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
        for widget in (self.plan_combo, self.plan_name, self.save_btn, self.delete_btn,
                       self.source_combo, self.dataset_combo, self.reload_btn,
                       self.target_combo, self.refresh_btn):
            widget.setEnabled(not self._busy and not fixed)
        self.defaults_btn.setText("恢复本次默认" if fixed else "恢复原有默认")
        self.defaults_btn.setToolTip(
            "恢复本次业务请求已冻结的字段与附件对应" if fixed else
            "沿用原自动获取与字段对应作为当前默认；可调整后再保存方案")

    def _update_buttons(self, *_args):
        self.handoff_btn.setEnabled(
            not self._busy and bool(self._preview)
            and not bool((self._preview or {}).get("errors"))
            and (self._business_request is not None
                 or bool((self.target_combo.currentData() or {}).get("writable")))
            and self.target_check.isChecked() and self.proof_check.isChecked())
        self.proof_check.setEnabled(not self._busy and self._preview is not None)

    def _invalidate(self, message="来源或规则已变化，请重新校对"):
        if self._loading:
            return
        self._revision += 1
        self._preview = None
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
        self._invalidate("正在刷新来源与腾讯目标表目录")
        current_source = self.source_combo.currentData()
        current_target = self.target_combo.currentData() or {}

        def done(result):
            catalog, targets, plans = result
            self._targets, self._plans = targets, plans
            self._loading = True
            self.source_combo.clear()
            for item in catalog:
                self.source_combo.addItem(
                    f"{item.get('label') or item['id']} · {item.get('function_path') or ''}", item["id"])
            if self._context_dataset is not None:
                self.source_combo.addItem("当前中间层候选行", "bridge-context")
            index = self.source_combo.findData(current_source)
            self.source_combo.setCurrentIndex(max(0, index))
            self.target_combo.clear()
            for target in targets:
                scope = "可交接" if target.get("writable") else "只读"
                self.target_combo.addItem(
                    f"{target.get('doc_name') or target.get('doc_key')} · "
                    f"{target.get('tab_name') or '未命名表'} [{target.get('tab_id')}] · {scope}", target)
            self._select_target(self._context_target or current_target)
            self._fill_plans()
            self._loading = False
            self._datasets, self._fields, self._bindings = [], [], {}
            self._target_changed()
            if not targets:
                self.target_info.setText("暂无腾讯表快照；请先到“表格同步”抓取目标表，再返回刷新目录")
            self._load_source()

        self._run(lambda: (service.catalog(), service.targets(cancel=self._cancel.is_set),
                           service.list_plans()),
                  done, "正在读取业务来源、腾讯本地表快照与校对方案…")

    def _fill_plans(self, selected=""):
        self.plan_combo.blockSignals(True)
        self.plan_combo.clear()
        self.plan_combo.addItem("新建校对方案", None)
        for plan in self._plans:
            self.plan_combo.addItem(plan.get("name") or plan.get("id") or "未命名方案", plan)
        index = next((i + 1 for i, p in enumerate(self._plans) if p.get("id") == selected), 0)
        self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)

    def _source_changed(self, *_args):
        if not self._loading:
            self._pending_plan = None
            self._load_source()

    def _load_source(self):
        if self._business_request is not None:
            return
        source_id = self.source_combo.currentData()
        if not source_id or self._busy:
            return
        self._invalidate("正在读取业务来源")
        self._bindings, self._fields, self._datasets = {}, [], []
        self._default_state = None
        self.dataset_combo.blockSignals(True)
        self.dataset_combo.clear()
        self.dataset_combo.blockSignals(False)
        self.row_name_combo.blockSignals(True)
        self.row_name_combo.clear()
        self.row_name_combo.blockSignals(False)
        self.source_path.setText(f"当前来源：{self.source_combo.currentText()}\n正在读取数据集与字段")
        self._render_bindings()
        if source_id == "bridge-context":
            desired = self._context_target or {}
            snapshot = next((target for target in self._targets
                             if target.get("doc_key") == desired.get("doc_key")
                             and target.get("tab_id") == desired.get("tab_id")), {})
            self._context_target = {**desired, **snapshot}

        def work():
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
                progress=lambda text: post_to_main(self.status.setText, str(text)))
            return datasets, None

        def done(result):
            datasets, legacy_plan = result
            if legacy_plan:
                self._pending_plan = legacy_plan
                self.plan_name.setText(legacy_plan.get("name") or "沿用原有字段对应")
            self._datasets = list(datasets or [])
            self.dataset_combo.blockSignals(True)
            self.dataset_combo.clear()
            for dataset in self._datasets:
                status = {"ready": "已读取", "metadata": "元数据", "empty": "无记录",
                          "missing": "未采集", "error": "读取失败", "skipped": "已跳过",
                          "unsupported": "格式暂不支持",
                          "missing_dependency": "缺少读取组件"}.get(
                              dataset.get("status"), dataset.get("status") or "已读取")
                self.dataset_combo.addItem(
                    f"{dataset.get('name') or dataset.get('id')} · "
                    f"{len(dataset.get('rows') or [])} 行 · {status}", dataset)
            if self._pending_plan:
                wanted = self._pending_plan.get("dataset_id")
                index = next((i for i, d in enumerate(self._datasets) if d.get("id") == wanted), -1)
                if index < 0:
                    self.status.setText("方案来源数据集已不存在，请重新选择数据集")
                    self._pending_plan = None
                else:
                    self.dataset_combo.setCurrentIndex(index)
            self.dataset_combo.blockSignals(False)
            self._dataset_changed()

        self._run(work, done, "正在后台读取来源，可取消…")

    def _dataset_changed(self, *_args):
        if self._loading or self._business_request is not None:
            return
        dataset = self.dataset_combo.currentData() or {}
        self._invalidate()
        self._fields, self._bindings = [], {}
        self._default_state = None
        self.row_name_combo.blockSignals(True)
        self.row_name_combo.clear()
        self.row_name_combo.blockSignals(False)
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

        pending = copy.deepcopy(self._pending_plan)
        target = copy.deepcopy(self.target_combo.currentData() or {})
        if pending:
            desired = pending.get("target") or {}
            target = copy.deepcopy(next((item for item in self._targets
                if item.get("doc_key") == desired.get("doc_key")
                and item.get("tab_id") == desired.get("tab_id")), target))

        def work():
            fields = service.fields(dataset, target=target, cancel=self._cancel.is_set)
            defaults = None if pending else service.default_plan(
                dataset, target, cancel=self._cancel.is_set)
            return fields, defaults

        def done(result):
            fields, defaults = result
            self._loading = True
            self._fill_source_fields(fields)
            plan = self._pending_plan
            if plan:
                self._select_target(plan.get("target") or {})
                self._apply_rule_plan(plan)
                self._pending_plan = None
            elif defaults is not None:
                self._apply_rule_plan(defaults, is_default=True)
            self._loading = False
            self._binding_page = 1
            self._render_bindings()
            row_count = len(dataset.get("rows") or [])
            source_status = dataset.get("status")
            state = {"empty": "来源无记录", "missing": "来源未采集",
                     "error": "来源读取失败", "skipped": "来源已跳过",
                     "unsupported": "来源格式暂不支持",
                     "missing_dependency": "缺少来源读取组件"}.get(source_status)
            if state or not row_count:
                self.status.setText(
                    f"{state or '来源无可读记录'}：{dataset.get('message') or '暂无可映射数据'}")
            else:
                self.status.setText(
                    f"来源已读取：{row_count} 行，{len(fields)} 个字段；请选择目标并校对规则")
                if defaults:
                    self.status.setText(self.status.text() + "\n" + self._default_message(defaults))

        self._run(work, done, "正在整理来源字段与原有默认对应…")

    def _rule_state(self):
        state = {"bindings": sorted((dict(b) for b in self._bindings.values()),
                                   key=lambda b: str(b.get("source") or "")),
                "match_field": self.match_combo.currentData() or "",
                "row_name_source": self.row_name_combo.currentData() or ""}
        if self._business_request is not None:
            state["attachment_targets"] = self._attachment_targets()
        return state

    def _fill_source_fields(self, fields):
        self._fields = fields
        self.row_name_combo.clear()
        for field in fields:
            self.row_name_combo.addItem(
                f"{field.get('label') or field['key']} [{field['key']}]", field["key"])
        self.row_name_combo.setCurrentIndex(-1)

    @staticmethod
    def _default_message(plan):
        return plan.get("message") or (
            "已生成字段对应默认，可调整" if plan.get("bindings")
            else "未找到可沿用的字段对应，请选择来源字段与腾讯目标字段")

    def _apply_rule_plan(self, plan, *, is_default=False):
        self._bindings = {b["source"]: dict(b) for b in plan.get("bindings") or []}
        self._fill_match_fields(plan.get("match_field") or "")
        self.row_name_combo.setCurrentIndex(
            self.row_name_combo.findData(plan.get("row_name_source")))
        self._default_state = self._rule_state() if is_default else None

    def _load_defaults(self):
        if self._business_request is not None:
            return
        dataset, target = self.dataset_combo.currentData(), self.target_combo.currentData()
        if self._busy or not dataset or not target or not dataset.get("rows"):
            return
        self._invalidate("正在读取原有默认对应")
        revision = self._revision

        def work():
            fields = service.fields(dataset, target=target, cancel=self._cancel.is_set)
            return fields, service.default_plan(dataset, target, cancel=self._cancel.is_set)

        def done(result):
            fields, plan = result
            if revision != self._revision:
                return
            self._loading = True
            self._fill_source_fields(fields)
            self._apply_rule_plan(plan, is_default=True)
            self._loading = False
            self._render_bindings()
            self.status.setText(self._default_message(plan))

        self._run(work, done, "正在读取原有自动获取与字段对应…")

    def _restore_defaults(self):
        current = self._rule_state()
        has_rules = bool(current["bindings"] or current["match_field"] or current["row_name_source"])
        if has_rules and current != self._default_state:
            content = ("将替换当前字段规则、行对应关系和附件目标，未保存的调整会丢失。继续吗？"
                       if self._business_request is not None else
                       "将替换当前字段规则和行对应关系，未保存的调整会丢失。继续吗？")
            answer = QMessageBox.question(
                self, self.defaults_btn.text(), content,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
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
        self._load_defaults()

    def _select_target(self, desired):
        index = next((i for i, target in enumerate(self._targets)
                      if target.get("doc_key") == desired.get("doc_key")
                      and target.get("tab_id") == desired.get("tab_id")), -1)
        self.target_combo.setCurrentIndex(index if index >= 0 else (0 if self._targets else -1))
        self._target_caption()

    def _target_caption(self):
        target = self.target_combo.currentData() or {}
        scope = ("本次业务目标，交接前核验" if self._business_request is not None else
                 "允许交接" if target.get("writable") else "只读预览，不允许交接写回")
        self.target_info.setText(
            f"文档：{target.get('doc_name') or '无本地快照'} [{target.get('doc_key') or '—'}]"
            f"\n表名：{target.get('tab_name') or '—'} · 表ID：{target.get('tab_id') or '—'}"
            f" · {scope}")

    def _target_changed(self, *_args):
        if self._loading or self._business_request is not None:
            return
        self.target_check.setChecked(False)
        self._bindings = {}
        self._default_state = None
        self._target_caption()
        self._fill_match_fields()
        self._invalidate("目标表已变化，请勾选确认并校对字段与行对应关系")
        self._render_bindings()
        if self._fields and self._pending_plan is None:
            self._load_defaults()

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
        previous.setEnabled(page > 1 and not self._busy)
        following.setEnabled(page < pages and not self._busy)
        label.setText(f"第 {page} / {pages} 页 · 共 {len(records)} 条")
        return records[(page - 1) * self._page_size:page * self._page_size]

    def _turn_page(self, key, delta, callback):
        setattr(self, f"_{key}_page", getattr(self, f"_{key}_page") + delta)
        callback()

    def _sort_table(self, key, callback):
        setattr(self, f"_{key}_page", 1)
        callback()

    def _render_bindings(self):
        table = self.binding_table
        targets = {str(field.get("fieldID") or field.get("id")): field
                   for field in (self.target_combo.currentData() or {}).get("columns") or []}

        def value(field, column):
            binding = self._bindings.get(field["key"]) or {}
            if column == 1:
                return field.get("label") or field["key"]
            if column == 2:
                return service.RULES.get(binding.get("rule"), "")
            if column == 3:
                return binding.get("argument") or ""
            target = targets.get(str(binding.get("target"))) or {}
            return target.get("fieldTitle") or target.get("name") or ""

        fields = self._ordered(self._fields, table, value)
        fields = self._slice(fields, "binding")
        self._loading = True
        table.setRowCount(0)
        table.setRowCount(len(fields))
        for row, field in enumerate(fields):
            key = field["key"]
            binding = self._bindings.get(key) or {}
            check = QTableWidgetItem()
            check.setData(Qt.UserRole, key)
            check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            check.setCheckState(Qt.Checked if binding else Qt.Unchecked)
            table.setItem(row, 0, check)
            caption = f"{field.get('label') or key} [{key}] · {_text(field.get('sample'))}"
            item = QTableWidgetItem(caption)
            item.setToolTip(
                f"字段：{key}\n类型：{field.get('kind') or ''}\n"
                f"有值：{field.get('present', 0)}/{field.get('total', 0)}\n数据示例：{_text(field.get('sample'))}")
            table.setItem(row, 1, item)
            rule = self._combo()
            rule.setMinimumWidth(80)
            rule.setEditable(False)
            for value, label in service.RULES.items():
                rule.addItem(label, value)
            rule.setCurrentIndex(max(0, rule.findData(binding.get("rule") or "original")))
            rule.setToolTip("参数用于列表分隔符、日期格式或默认值；请以逐行最终值为准")
            rule.currentIndexChanged.connect(
                lambda _i, k=key, w=rule: self._binding_value(k, "rule", w.currentData()))
            table.setCellWidget(row, 2, rule)
            argument = QLineEdit(str(binding.get("argument") or ""))
            argument.setPlaceholderText("可留空")
            argument.textChanged.connect(lambda value, k=key: self._binding_value(k, "argument", value))
            table.setCellWidget(row, 3, argument)
            target_combo = self._combo()
            target_combo.setMinimumWidth(100)
            target_combo.addItem("选择目标字段", "")
            for target in (self.target_combo.currentData() or {}).get("columns") or []:
                if self._business_request is not None and int(target.get("fieldType") or 0) == 5:
                    continue
                fid = target.get("fieldID") or target.get("id")
                title = target.get("fieldTitle") or target.get("name") or fid
                target_combo.addItem(f"{title} [{fid}]", fid)
            target_combo.setCurrentIndex(max(0, target_combo.findData(binding.get("target") or "")))
            target_combo.setToolTip(target_combo.currentText())
            target_combo.currentIndexChanged.connect(
                lambda _i, k=key, w=target_combo: self._binding_value(k, "target", w.currentData()))
            table.setCellWidget(row, 4, target_combo)
        self._loading = False
        table_columns.fit_table_columns(table)

    def _binding_checked(self, item):
        if self._loading or item.column() != 0:
            return
        key = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            row = item.row()
            self._bindings[key] = {"source": key,
                "rule": self.binding_table.cellWidget(row, 2).currentData(),
                "argument": self.binding_table.cellWidget(row, 3).text(),
                "target": self.binding_table.cellWidget(row, 4).currentData() or ""}
        else:
            self._bindings.pop(key, None)
        self._invalidate()

    def _binding_value(self, key, name, value):
        if self._loading:
            return
        binding = self._bindings.setdefault(
            key, {"source": key, "target": "", "rule": "original", "argument": ""})
        binding[name] = value or ""
        self._loading = True
        for row in range(self.binding_table.rowCount()):
            item = self.binding_table.item(row, 0)
            if item.data(Qt.UserRole) == key:
                item.setCheckState(Qt.Checked)
                break
        self._loading = False
        self._invalidate()

    def _plan(self):
        current = self.plan_combo.currentData() or {}
        target = self.target_combo.currentData() or {}
        dataset = self.dataset_combo.currentData() or {}
        return {"id": current.get("id") or "", "revision": current.get("revision"),
                "name": self.plan_name.text().strip(),
                "source_id": dataset.get("source_id") or self.source_combo.currentData() or "",
                "dataset_id": dataset.get("id") or "",
                "target": {key: target.get(key) or "" for key in
                           ("doc_key", "doc_name", "tab_id", "tab_name")},
                "bindings": [dict(b) for b in self._bindings.values()],
                "match_field": self.match_combo.currentData() or "",
                "row_name_source": self.row_name_combo.currentData() or ""}

    def _run_preview(self):
        dataset, target = self.dataset_combo.currentData(), self.target_combo.currentData()
        if not dataset or not target:
            self.status.setText("请先读取A来源并选择腾讯目标表")
            return
        if not self.target_check.isChecked():
            self.status.setText("请先核对表名、表ID，再勾选“确认此表”")
            return
        if not self.row_name_combo.currentData() or not self.match_combo.currentData():
            self.status.setText("请选择行名称来源和对应匹配字段，再生成校对结果")
            return
        self._invalidate("正在生成校对结果")
        revision, plan = self._revision, self._plan()
        request = copy.deepcopy(self._business_request)
        attachment_targets = self._attachment_targets()

        def done(preview):
            if revision != self._revision:
                return
            self._preview = preview
            self._render_results()
            self._render_actions()
            errors = preview.get("errors") or []
            self.status.setText(
                "校对未通过：" + "；".join(map(str, errors)) if errors else
                f"已生成 {len(preview.get('details') or [])} 行最终字段值；请逐行核对后确认交接")
            if preview.get("warnings"):
                self.status.setText(self.status.text() + "\n" + "；".join(map(str, preview["warnings"])))
            self.detail_tabs.setCurrentIndex(1)
            self._update_buttons()

        def work():
            if request is not None:
                return business.local_preview(
                    request, plan, attachment_targets=attachment_targets, cancel=self._cancel.is_set)
            return service.preview(
                dataset, plan, target, cancel=self._cancel.is_set,
                progress=lambda text: post_to_main(self.status.setText, str(text)))

        self._run(work,
            done, "正在转换字段并生成逐行差异…")

    def _render_results(self):
        records = (self._preview or {}).get("details") or []
        records = self._ordered(records, self.result_table, lambda r, c: _text(self._result_values(r)[c]))
        records = self._slice(records, "result")
        self.result_table.setRowCount(len(records))
        for row, record in enumerate(records):
            self._fill_values(self.result_table, row, self._result_values(record))
        table_columns.fit_table_columns(self.result_table)

    def _result_values(self, record):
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
        return [record.get("row_no"), record.get("row_name"), record.get("source"), final,
                "；".join(map(str, record.get("errors") or [])) or "通过"]

    def _render_actions(self):
        records = (self._preview or {}).get("actions") or []
        keys = ("row_no", "op", "key", "message")
        records = self._ordered(records, self.action_table, lambda r, c: r.get(keys[c]))
        records = self._slice(records, "action")
        self.action_table.setRowCount(len(records))
        for row, record in enumerate(records):
            self._fill_values(self.action_table, row, [record.get(key) for key in keys])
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
        if not self._preview or not self.proof_check.isChecked() or not self.target_check.isChecked():
            return
        preview, revision = self._preview, self._revision

        def done(payload):
            if revision != self._revision:
                self.status.setText("来源或规则已变化，请重新生成校对结果")
                return
            if self.page.accept_proofread(payload):
                self.status.setText("已交给中间层；请在那里重新对比云端并明确勾选写入行")

        handoff = business.handoff if self._business_request is not None else service.handoff
        self._run(lambda: handoff(preview, cancel=self._cancel.is_set),
                  done, "正在核验来源并交接中间层…")

    def _choose_plan(self, *_args):
        if self._loading or self._busy or self._business_request is not None:
            return
        plan = self.plan_combo.currentData()
        self._invalidate("校对方案已变化，请重新校对")
        if not plan:
            self.plan_name.clear()
            self._pending_plan = None
            return
        self.plan_name.setText(plan.get("name") or "")
        self._pending_plan = copy.deepcopy(plan)
        self.source_combo.blockSignals(True)
        index = self.source_combo.findData(plan.get("source_id"))
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        if index < 0:
            self._pending_plan = None
            self.status.setText("方案来源当前不可用，请重新选择A来源")
            return
        self._load_source()

    def _save_plan(self):
        if self._business_request is not None:
            return
        plan = self._plan()
        if not plan["name"]:
            self.status.setText("请填写方案名称")
            return
        if self.source_combo.currentData() == "bridge-context":
            self.status.setText("当前候选行只在本次会话有效；请选可自动定位的业务来源后保存方案")
            return

        def work():
            saved = service.save_plan(plan)
            return saved, service.list_plans()

        def done(result):
            saved, self._plans = result
            self._fill_plans(saved.get("id") or "")
            self.status.setText("校对方案已保存；只保存规则，不保存来源数据或登录信息")

        self._run(work, done, "正在保存校对方案…")

    def _delete_plan(self):
        if self._business_request is not None:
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
        self.page.invalidate_proofread_handoff(self._business_request["request_id"])
        self._business_request = None
        self._context_target = self._context_dataset = self._pending_plan = None
        self._targets, self._datasets, self._fields, self._bindings = [], [], [], {}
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
        if self._business_request is not None:
            self.page.invalidate_proofread_handoff(self._business_request["request_id"])
        self._business_request = frozen = copy.deepcopy(request)
        dataset, target, plan = frozen["dataset"], frozen["target"], frozen["plan"]
        self._context_target = self._context_dataset = self._pending_plan = None
        self._datasets, self._targets, self._fields, self._bindings = [dataset], [target], [], {}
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

        def done(fields):
            self._loading = True
            self._fill_source_fields(fields)
            self._apply_rule_plan(plan, is_default=True)
            self._loading = False
            self._binding_page = 1
            self._render_bindings()
            self.status.setText(
                f"本次业务已读取：{len(dataset.get('rows') or [])} 行，{len(fields)} 个字段；"
                "请确认目标表并校对字段、行对应及附件计划")
            self._update_buttons()

        return self._run(lambda: service.fields(dataset, cancel=self._cancel.is_set),
                         done, "正在整理冻结来源字段，不重新读取旧对应…")

    def set_context(self, target, rows, evidence=None):
        """接受中间层内存候选行，不要求用户导出再选择文件。"""
        if self._busy:
            self.status.setText("已有读取任务，请先取消或等待读取完成后重新进入校对")
            return False
        if not self.clear_business_context():
            return False
        self._context_target = dict(target or {})
        self.plan_combo.blockSignals(True)
        self.plan_combo.setCurrentIndex(0)
        self.plan_combo.blockSignals(False)
        self._context_dataset = {
            "id": "bridge-context", "name": "当前中间层候选行",
            "source_id": "bridge-context",
            "source_name": self._context_target.get("source_name") or "腾讯文档中间层",
            "function_path": self._context_target.get("function_path") or "腾讯文档 → 中间层同步",
            "format": "memory",
            "status": "会话数据", "message": "使用当前候选行",
            "rows": copy.deepcopy(rows or []), "evidence": copy.deepcopy(evidence or []),
        }
        self.source_combo.blockSignals(True)
        index = self.source_combo.findData("bridge-context")
        if index < 0:
            self.source_combo.addItem("当前中间层候选行", "bridge-context")
            index = self.source_combo.count() - 1
        self.source_combo.setCurrentIndex(index)
        self.source_combo.blockSignals(False)
        self._loading = True
        self.target_check.setChecked(False)
        self._select_target(self._context_target)
        self._loading = False
        self._pending_plan = None
        if not self._targets:
            self.refresh()
        else:
            self._load_source()
        return True

    def shutdown(self):
        self._closed = True
        self._cancel.set()

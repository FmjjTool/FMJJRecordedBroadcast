"""封面批量补全窗口：只维护交互状态，文件扫描与生成统一调用应用服务。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from threading import Event

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox,
    QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QComboBox,
    QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from gui_qt import table_columns, table_sort
from gui_qt.common import post_to_main, run_bg
from toolbox.cover_automation import generate_missing, scan_videos, validate_row_metadata


_PAGE_SIZE = 200
_STATUS_TEXT = {
    "ready": "待生成", "exists": "已跳过", "invalid": "已跳过",
    "conflict": "已跳过", "generated": "已完成", "skipped": "已跳过",
    "failed": "失败", "cancelled": "已取消",
}


class CoverAutomationDialog(QDialog):
    """使用封面页当前样式，在视频旁补充缺失的同名封面。"""

    covers_generated = Signal(object)

    def __init__(self, template: dict, parent=None, *, preset: dict | None = None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("批量补封面")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setProperty("windowSurface", True)
        self.setMinimumSize(720, 480)
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        self.resize(min(1040, available.width() - 32) if available else 1040,
                    min(720, available.height() - 64) if available else 720)
        self._template = deepcopy(template)
        self._root: Path | None = None
        self._range_locked = False
        self._scope_label = ""
        self._rows: list[dict] = []
        self._selected: set[str] = set()
        self._page = 0
        self._busy = ""
        self._cancel = Event()
        self._fill_position = 0
        self._page_rows: list[dict] = []
        self._backfill_targets: list[dict] = []
        self._backfill_target_loading = False
        self._backfill_loading_cloud = False
        self._pending_cloud_refresh = False
        self._centered = False
        self._fill_timer = QTimer(self)
        self._fill_timer.setInterval(0)
        self._fill_timer.timeout.connect(self._fill_next_rows)
        self._build_ui()
        self._refresh_controls()
        self._load_backfill_targets()
        if isinstance(preset, dict):
            self._apply_preset(preset)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        bar = QFrame(self)
        bar.setProperty("variant", "toolbar")
        controls = QHBoxLayout(bar)
        controls.setContentsMargins(12, 10, 12, 10)
        controls.setSpacing(8)
        controls.addWidget(QLabel("视频目录", bar))
        self.directory_edit = QLineEdit(bar)
        self.directory_edit.setReadOnly(True)
        self.directory_edit.setPlaceholderText("先选择需要补封面的视频目录")
        self.directory_edit.setMinimumWidth(80)
        controls.addWidget(self.directory_edit, 1)
        self.browse_button = QPushButton("浏览", bar)
        self.browse_button.setProperty("variant", "secondary")
        self.browse_button.clicked.connect(self._choose_directory)
        controls.addWidget(self.browse_button)
        root.addWidget(bar)

        options = QHBoxLayout()
        options.setSpacing(8)
        self.recursive_checkbox = QCheckBox("包含子目录", self)
        self.recursive_checkbox.setChecked(True)
        self.recursive_checkbox.toggled.connect(self._invalidate_scan)
        options.addWidget(self.recursive_checkbox)
        self.template_label = QLabel(self)
        self.template_label.setProperty("role", "caption")
        bg = Path(str(self._template.get("bg") or ""))
        self.template_label.setText("使用当前样式与底图" if str(self._template.get("bg") or "")
                                    else "尚未选择底图")
        self.template_label.setToolTip(
            f"底图：{bg.name or '未选择'}\n标题和日期从文件名识别，备注沿用当前内容；已有封面跳过")
        options.addWidget(self.template_label, 1)
        self.scan_button = QPushButton("扫描", self)
        self.scan_button.setProperty("variant", "secondary")
        self.scan_button.clicked.connect(self._scan)
        options.addWidget(self.scan_button)
        root.addLayout(options)

        target_bar = QFrame(self)
        target_bar.setProperty("variant", "toolbar")
        target_layout = QHBoxLayout(target_bar)
        target_layout.setContentsMargins(12, 8, 12, 8)
        target_layout.setSpacing(8)
        target_layout.addWidget(QLabel("腾讯文档表格", target_bar))
        self.target_combo = QComboBox(target_bar)
        self.target_combo.setMinimumWidth(260)
        self.target_combo.setPlaceholderText("读取可回填的表格…")
        self.target_combo.currentIndexChanged.connect(self._on_backfill_target_changed)
        target_layout.addWidget(self.target_combo, 1)
        self.target_refresh_button = QPushButton("刷新表格", target_bar)
        self.target_refresh_button.setProperty("variant", "secondary")
        self.target_refresh_button.setToolTip("从云端重新读取腾讯文档表格快照后再选择目标表")
        self.target_refresh_button.clicked.connect(
            lambda _checked=False: self._load_backfill_targets(refresh_cloud=True))
        target_layout.addWidget(self.target_refresh_button)
        root.addWidget(target_bar)

        card = QFrame(self)
        card.setProperty("variant", "card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(12, 10, 12, 12)
        cv.setSpacing(8)
        self.empty_label = QLabel("尚未扫描，选择视频目录后点「扫描」", card)
        self.empty_label.setProperty("role", "caption")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        cv.addWidget(self.empty_label, 1)
        self.table = QTableWidget(0, 6, card)
        self.table.setHorizontalHeaderLabels(["", "视频文件", "标题", "日期", "状态", "原因"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked
                                   | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.table.setToolTip("双击标题或日期可修正识别结果；已有封面与重名冲突条目不可生成")
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.verticalHeader().hide()
        self.table.setColumnWidth(0, 36)
        for col, width in enumerate((36, 230, 200, 110, 84, 200)):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.hide()
        self._sorter = table_sort.install_callback(self.table, self._on_sort, skip_columns=(0,), tri_state=True)
        cv.addWidget(self.table, 1)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.select_checkbox = QCheckBox("全选待生成", card)
        self.select_checkbox.toggled.connect(self._select_ready)
        footer.addWidget(self.select_checkbox)
        footer.addStretch(1)
        self.previous_button = QPushButton("上一页", card)
        self.previous_button.clicked.connect(lambda: self._change_page(-1))
        footer.addWidget(self.previous_button)
        self.page_label = QLabel("第 0 / 0 页", card)
        self.page_label.setProperty("role", "caption")
        footer.addWidget(self.page_label)
        self.next_button = QPushButton("下一页", card)
        self.next_button.clicked.connect(lambda: self._change_page(1))
        footer.addWidget(self.next_button)
        cv.addLayout(footer)
        table_columns.install()
        root.addWidget(card, 1)

        self.status_label = QLabel("标题与日期识别后可先复核，再生成缺失封面", self)
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)
        self.progress = QProgressBar(self)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.hide()
        root.addWidget(self.progress)
        self.buttons = QDialogButtonBox(self)
        self.buttons.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.close_button = self.buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        self.cancel_button = self.buttons.addButton("停止", QDialogButtonBox.ButtonRole.ActionRole)
        self.cancel_button.clicked.connect(self._request_cancel)
        self.start_button = self.buttons.addButton("生成封面", QDialogButtonBox.ButtonRole.AcceptRole)
        self.start_button.setProperty("variant", "primary")
        self.start_button.clicked.connect(self._start)
        self.buttons.rejected.connect(self.reject)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(self.buttons)
        root.addLayout(button_row)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            parent = self.parentWidget()
            if parent is not None:
                frame = self.frameGeometry()
                frame.moveCenter(parent.window().frameGeometry().center())
                screen = self.screen() or QApplication.primaryScreen()
                available = screen.availableGeometry() if screen else None
                point = frame.topLeft()
                if available is not None:
                    point.setX(max(available.left(), min(point.x(), available.right() - frame.width())))
                    point.setY(max(available.top(), min(point.y(), available.bottom() - frame.height())))
                self.move(point)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            self.update()

    def _choose_directory(self):
        path = QFileDialog.getExistingDirectory(self, "选择视频目录", str(self._root or ""))
        if path:
            self._root = Path(path)
            self.directory_edit.setText(path)
            self.directory_edit.setCursorPosition(len(path))
            self.directory_edit.setToolTip(path)
            self._invalidate_scan()

    def _invalidate_scan(self, *_args):
        self._fill_timer.stop()
        self._rows = []
        self._selected.clear()
        self._page = 0
        self.table.setRowCount(0)
        self.table.hide()
        self.empty_label.setText("目录或范围已改变，点「扫描」识别视频标题与日期")
        self.empty_label.show()
        self.status_label.setText("尚未扫描，已有封面将自动跳过")
        self.progress.hide()
        self._refresh_controls()

    def _load_backfill_targets(self, refresh_cloud: bool = False):
        if self._busy:
            return
        if self._backfill_target_loading:
            # 初始读取本地表格期间点击刷新表格：排队，读取完成后自动从云端刷新。
            if refresh_cloud and not self._backfill_loading_cloud:
                self._pending_cloud_refresh = True
                self.status_label.setText("正在读取本地表格，读取完成后将自动从云端刷新…")
            return
        from shiboken6 import isValid
        from toolbox.tcdoc import cover_backfill

        selected = self._selected_backfill_target() if refresh_cloud else None
        self._pending_cloud_refresh = False
        self._backfill_target_loading = True
        self._backfill_loading_cloud = refresh_cloud
        self.target_combo.setEnabled(False)
        self.target_refresh_button.setEnabled(not refresh_cloud)
        self.target_combo.clear()
        self.target_combo.addItem("正在从云端刷新表格…" if refresh_cloud
                                  else "读取可回填的腾讯文档表格…")
        if refresh_cloud:
            self.status_label.setText("正在从云端刷新腾讯文档表格…")

        def progress(text):
            if isValid(self):
                self.status_label.setText(str(text))

        def work():
            refresh_error = ""
            if refresh_cloud:
                try:
                    cover_backfill.refresh_targets(
                        (selected or {}).get("doc_key", ""),
                        (selected or {}).get("tab_id", ""),
                        on_status=lambda text: post_to_main(progress, text))
                except Exception as exc:  # noqa: BLE001 - 刷新失败保留本地清单并提示原因
                    refresh_error = str(exc) or "云端刷新失败"
            return {"targets": cover_backfill.list_targets(),
                    "refresh_error": refresh_error}

        def done(payload, error):
            if not isValid(self):
                return
            self._backfill_target_loading = False
            self._backfill_loading_cloud = False
            self.target_refresh_button.setEnabled(not bool(self._busy))
            self.target_combo.clear()
            if error:
                self.target_combo.addItem("读取失败，请点击刷新表格重试")
                self.target_combo.setEnabled(False)
                self.target_combo.setToolTip(str(error))
                self.status_label.setText("腾讯文档表格读取失败：请刷新表格重试；仍可先生成本地封面")
                self._refresh_controls()
                self._resume_pending_backfill()
                return
            payload = payload if isinstance(payload, dict) else {}
            refresh_error = str(payload.get("refresh_error") or "").strip()
            self._backfill_targets = [dict(item) for item in (payload.get("targets") or [])]
            for target in self._backfill_targets:
                label = (f"{target.get('doc_name') or '腾讯文档'} · "
                         f"{target.get('tab_name') or target.get('tab_id')} · "
                         f"写入「{target.get('field') or '图片字段'}」")
                self.target_combo.addItem(label, target)
            if self._backfill_targets:
                self.target_combo.setCurrentIndex(0)
                self.target_combo.setEnabled(not bool(self._busy))
                if refresh_error:
                    self.target_combo.setToolTip("云端刷新失败，当前显示本地已同步的表格")
                    self.status_label.setText(
                        f"从云端刷新表格失败：{refresh_error[:180]}；当前显示本地已同步的表格")
                elif refresh_cloud:
                    current = self._selected_backfill_target() or self._backfill_targets[0]
                    self.target_combo.setToolTip("选择封面生成后要追加图片的腾讯文档表格")
                    self.status_label.setText(
                        f"已从云端刷新「{current.get('tab_name') or '腾讯文档表格'}」；"
                        f"封面生成后将匹配并追加「{current.get('field') or '图片字段'}」")
                else:
                    self.target_combo.setToolTip("选择封面生成后要追加图片的腾讯文档表格")
            else:
                self.target_combo.addItem("没有可回填的授权图片字段")
                self.target_combo.setEnabled(False)
                if refresh_error:
                    self.target_combo.setToolTip("云端刷新失败")
                    self.status_label.setText(f"从云端刷新表格失败：{refresh_error[:180]}")
                else:
                    self.target_combo.setToolTip(
                        "仅显示已同步且具备授权图片字段的表格；点「刷新表格」从云端读取")
                    self.status_label.setText(
                        "没有可回填的腾讯文档表格；点「刷新表格」从云端读取，或先生成本地封面")
            self._refresh_controls()
            self._resume_pending_backfill()

        run_bg(work, done, owner=self.parentWidget())

    def _resume_pending_backfill(self):
        """初始读取本地表格期间点过刷新表格时，读取完成后自动从云端刷新。"""
        if (self._pending_cloud_refresh and not self._busy
                and not self._backfill_target_loading):
            self._pending_cloud_refresh = False
            self._load_backfill_targets(refresh_cloud=True)

    def _on_backfill_target_changed(self, *_args):
        target = self.target_combo.currentData()
        if isinstance(target, dict):
            self.status_label.setText(
                f"封面生成后将匹配「{target.get('tab_name') or target.get('tab_id')}」"
                f"并追加「{target.get('field') or '图片字段'}」")
        self._refresh_controls()

    def _selected_backfill_target(self) -> dict | None:
        target = self.target_combo.currentData()
        return dict(target) if isinstance(target, dict) else None

    def _apply_preset(self, preset: dict):
        """外部页面传入固定视频范围（如资源归档勾选作品），锁定目录切换与重扫。"""
        root, rows = preset.get("root"), preset.get("rows")
        if root is None or not isinstance(rows, list):
            return
        self._root = Path(root)
        self._range_locked = True
        label = str(preset.get("label") or self._root.name)
        self._scope_label = label
        self.directory_edit.setText(label)
        self.directory_edit.setCursorPosition(len(label))
        self.directory_edit.setToolTip(str(self._root))
        self._scan_done([dict(row) for row in rows], None)
        self.status_label.setText(
            f"已载入{label}；待生成 {len(self._selected)} 条，双击标题或日期可修正后生成封面")

    def _scan(self):
        if self._busy or self._root is None:
            return
        root, recursive = self._root, self.recursive_checkbox.isChecked()
        self._busy = "scan"
        self._cancel.clear()
        self._fill_timer.stop()
        self.table.hide()
        self.empty_label.setText("扫描中，正在识别视频标题、日期和已有封面")
        self.empty_label.show()
        self.status_label.setText("扫描中")
        self.progress.show()
        self.progress.setRange(0, 0)
        self._refresh_controls()
        def scan_finished(rows, error):
            self._scan_done(rows, error)
            self._resume_pending_backfill()

        run_bg(lambda: scan_videos(root, recursive=recursive, is_cancelled=self._cancel.is_set), scan_finished,
               owner=self.parentWidget())

    def _scan_done(self, rows, error):
        self._busy = ""
        self.progress.hide()
        if self._cancel.is_set():
            self._rows = []
            self._selected.clear()
            self.empty_label.setText("扫描已取消，点「扫描」重新识别完整目录")
            self.status_label.setText("已取消，本轮扫描结果未用于生成")
            self._refresh_controls()
            return
        if error:
            self.empty_label.setText("扫描失败，请检查目录是否可访问后点「扫描」重试")
            self.status_label.setText(self._error_message("扫描失败", error))
            self._rows = []
            self._selected.clear()
            self._refresh_controls()
            return
        self._rows = [dict(row) for row in rows or []]
        # 待生成排前面，需修正 / 冲突次之，已有封面（已跳过）放最后；同级保持扫描顺序。
        priority = {"ready": 0, "invalid": 1, "conflict": 2, "exists": 3}
        self._rows.sort(key=lambda row: priority.get(str(row.get("status") or ""), 9))
        for index, row in enumerate(self._rows):
            row["_scan_order"] = index
            row["_requires_date"] = (row.get("status") == "invalid"
                                     and "日期" in str(row.get("reason", "")))
        self._selected = {row["video"] for row in self._rows if row.get("status") == "ready"}
        self._page = 0
        self.status_label.setText("扫描已完成，双击标题或日期可修正，勾选后生成封面")
        self._sorter.col = -1
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self._render_page()

    def _render_page(self):
        self._fill_timer.stop()
        self.table.blockSignals(True)
        start = self._page * _PAGE_SIZE
        self._page_rows = self._rows[start:start + _PAGE_SIZE]
        self._fill_position = 0
        self.table.setRowCount(len(self._page_rows))
        self.table.blockSignals(False)
        has_rows = bool(self._rows)
        self.empty_label.setVisible(not has_rows)
        if not has_rows:
            self.empty_label.setText("没有找到视频，请选择其他目录或勾选「包含子目录」后重新扫描")
        self.table.setVisible(has_rows)
        if self._page_rows:
            self._fill_timer.start()
        self._refresh_controls()

    def _fill_next_rows(self):
        self.table.blockSignals(True)
        end = min(self._fill_position + 20, len(self._page_rows))
        for row_index in range(self._fill_position, end):
            row = self._page_rows[row_index]
            check = QTableWidgetItem()
            check.setData(Qt.ItemDataRole.UserRole, row["video"])
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if row.get("status") == "ready":
                flags |= Qt.ItemFlag.ItemIsUserCheckable
                check.setCheckState(Qt.CheckState.Checked if row["video"] in self._selected
                                    else Qt.CheckState.Unchecked)
            check.setFlags(flags)
            self.table.setItem(row_index, 0, check)
            values = (row.get("video"), row.get("title"), row.get("date"),
                      _STATUS_TEXT.get(row.get("status"), "已跳过"), row.get("reason"))
            for col, value in enumerate(values, 1):
                editable = col in (2, 3) and row.get("status") in {"ready", "invalid", "failed"}
                text = str(value or ("" if editable else "—"))
                item = QTableWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, row["video"])
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                              | (Qt.ItemFlag.ItemIsEditable if editable else Qt.ItemFlag.NoItemFlags))
                item.setToolTip(text)
                if col == 1 and row.get("cover"):
                    item.setToolTip(f"视频：{text}\n封面：{row['cover']}")
                self.table.setItem(row_index, col, item)
        self._fill_position = end
        self.table.blockSignals(False)
        if end >= len(self._page_rows):
            self._fill_timer.stop()
            table_columns.fit_table_columns(self.table)
        self._refresh_controls()

    def _on_sort(self, col, ascending):
        keys = {1: "video", 2: "title", 3: "date", 4: "status", 5: "reason"}
        key = keys.get(col)
        if self._busy:
            return
        if col < 0:
            self._rows.sort(key=lambda row: row.get("_scan_order", 0))
        elif key is not None:
            self._rows = table_sort.sort_records(
                self._rows, lambda row: table_sort.sort_key(
                    _STATUS_TEXT.get(row.get(key), row.get(key)) if key == "status" else row.get(key)),
                ascending=ascending)
        else:
            return
        self._page = 0
        self._render_page()

    def _on_item_changed(self, item):
        if self._busy:
            return
        video = item.data(Qt.ItemDataRole.UserRole)
        if item.column() == 0:
            if item.checkState() == Qt.CheckState.Checked:
                self._selected.add(video)
            else:
                self._selected.discard(video)
        elif item.column() in (2, 3):
            row = next((row for row in self._rows if row["video"] == video), None)
            if row is None or row.get("status") in {"exists", "conflict", "generated", "skipped"}:
                return
            row["title" if item.column() == 2 else "date"] = item.text().strip()
            try:
                metadata = validate_row_metadata(row)
                if row.get("_requires_date") and not metadata["date"]:
                    raise ValueError("文件日期需要复核，请填写有效日期后再生成")
                row.update(metadata)
                row.update(status="ready", reason="" if metadata["date"] else "未识别日期，日期将留空（可填写）")
                self._selected.add(video)
            except ValueError as exc:
                row.update(status="invalid", reason=str(exc))
                self._selected.discard(video)
            self.table.blockSignals(True)
            check = self.table.item(item.row(), 0)
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if row["status"] == "ready":
                flags |= Qt.ItemFlag.ItemIsUserCheckable
            check.setFlags(flags)
            check.setCheckState(Qt.CheckState.Checked if video in self._selected else Qt.CheckState.Unchecked)
            for col, value in ((4, _STATUS_TEXT[row["status"]]), (5, row["reason"] or "—")):
                cell = self.table.item(item.row(), col)
                cell.setText(value)
                cell.setToolTip(value)
            item.setToolTip(item.text())
            self.table.blockSignals(False)
            self.status_label.setText("识别结果已修改，请复核标题和日期后生成")
        else:
            return
        self._refresh_controls()

    def _select_ready(self, checked):
        if self._busy:
            return
        self._selected = ({row["video"] for row in self._rows if row.get("status") == "ready"}
                          if checked else set())
        self._render_page()

    def _change_page(self, delta):
        if self._busy or self._fill_timer.isActive():
            return
        self._page += delta
        self._render_page()

    def _refresh_controls(self):
        busy = bool(self._busy)
        filling = self._fill_timer.isActive()
        pages = (len(self._rows) + _PAGE_SIZE - 1) // _PAGE_SIZE
        self.page_label.setText(f"第 {self._page + 1 if pages else 0} / {pages} 页 · 共 {len(self._rows):,} 条")
        self.browse_button.setEnabled(not busy and not self._range_locked)
        self.recursive_checkbox.setEnabled(not busy and not self._range_locked)
        self.scan_button.setEnabled(not busy and self._root is not None and not self._range_locked)
        self.table.setEnabled(not busy and not filling)
        self.previous_button.setEnabled(not busy and not filling and self._page > 0)
        self.next_button.setEnabled(not busy and not filling and self._page + 1 < pages)
        ready = {row["video"] for row in self._rows if row.get("status") == "ready"}
        self.select_checkbox.blockSignals(True)
        self.select_checkbox.setChecked(bool(ready) and ready <= self._selected)
        self.select_checkbox.blockSignals(False)
        self.select_checkbox.setEnabled(not busy and bool(ready))
        self.start_button.setText(f"生成封面 {len(self._selected)}" if self._selected else "生成封面")
        self.start_button.setEnabled(not busy and not filling and bool(self._selected)
                                     and bool(self._template.get("bg")))
        self.start_button.setToolTip("按当前样式补生成勾选视频的同名 JPG 封面"
                                     if self._template.get("bg") else "请先在封面制作页选择底图，再重新打开此窗口")
        self.cancel_button.setVisible(self._busy in {"scan", "generate"})
        self.cancel_button.setEnabled(not self._cancel.is_set())
        self.target_combo.setEnabled(bool(self._backfill_targets) and
                                     not busy and not self._backfill_target_loading)
        self.target_refresh_button.setEnabled(not busy and not self._backfill_loading_cloud)
        self.close_button.setToolTip("关闭窗口后任务继续在后台执行" if busy else "关闭窗口")

    def _start(self):
        if self._busy or self._root is None:
            return
        rows = [dict(row) for row in self._rows
                if row.get("status") == "ready" and row["video"] in self._selected]
        if not rows:
            return
        confirm = QMessageBox(self)
        confirm.setWindowTitle("生成封面")
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setText(f"为「{self._scope_label or self._root.name}」中勾选的 {len(rows)} 条视频生成封面？")
        confirm.setInformativeText("封面按识别到的标题和日期套用当前样式，保存到视频旁；已有封面跳过。")
        cancel = confirm.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        confirm.addButton("生成封面", QMessageBox.ButtonRole.AcceptRole)
        confirm.setDefaultButton(cancel)
        confirm.setEscapeButton(cancel)
        confirm.exec()
        clicked = confirm.clickedButton()
        if clicked is None or confirm.buttonRole(clicked) != QMessageBox.ButtonRole.AcceptRole:
            return
        self._cancel.clear()
        self._busy = "generate"
        self.progress.setRange(0, len(rows))
        self.progress.setValue(0)
        self.progress.show()
        self.status_label.setText(f"生成中 · 0 / {len(rows)} 条")
        self._refresh_controls()
        root, template = self._root, deepcopy(self._template)
        def progress(done, total, message):
            post_to_main(self._generation_progress, done, total, message)
        run_bg(lambda: generate_missing(root, rows, template,
                                       is_cancelled=self._cancel.is_set,
                                       on_progress=progress), self._generation_done,
               owner=self.parentWidget())

    def _generation_progress(self, done, total, message):
        self.progress.setRange(0, max(1, int(total)))
        self.progress.setValue(int(done))
        self.status_label.setText(f"生成中 · {done} / {total} 条 · {message}")

    def _generation_done(self, result, error):
        if error:
            self._busy = ""
            self.status_label.setText(self._error_message("生成失败", error))
            self._refresh_controls()
            return
        result = result or {}
        updates = {item.get("video"): item for item in result.get("items", [])}
        completed = {}
        for row in self._rows:
            item = updates.get(row["video"])
            if item is None:
                continue
            row.update({key: item[key] for key in ("status", "reason", "cover") if key in item})
            if item.get("status") == "generated" and self._root is not None:
                video = self._root / row["video"]
                cover = self._root / (item.get("cover") or "")
                if cover == video.with_suffix(".jpg"):
                    completed[video] = cover
            if row.get("status") != "ready":
                self._selected.discard(row["video"])
        if completed:
            self.covers_generated.emit(completed)
        label = "已取消" if result.get("cancelled") else "已完成"
        self.status_label.setText(
            f"{label} · 生成 {result.get('generated', 0)} 张 · "
            f"跳过 {result.get('skipped', 0)} 条 · 失败 {result.get('failed', 0)} 条；"
            "封面已保存到各视频旁")
        self._render_page()
        generated = [{"video": row["video"], "title": row.get("title", ""),
                      "date": row.get("date", ""), "cover": row.get("cover", "")}
                     for row in self._rows if row.get("status") == "generated"]
        if generated and not result.get("cancelled") and self._selected_backfill_target():
            self._start_backfill_preview(generated)
        else:
            self._busy = ""
            if generated and not result.get("cancelled"):
                self.status_label.setText("封面已生成；未选择可回填的腾讯文档表格")
            self._refresh_controls()

    def _start_backfill_preview(self, rows):
        from toolbox.tcdoc import cover_backfill

        if self._root is None:
            self._busy = ""
            return
        target = self._selected_backfill_target()
        if not target:
            self._busy = ""
            self.status_label.setText("封面已生成；未选择可回填的腾讯文档表格")
            self._refresh_controls()
            return
        self._busy = "backfill_preview"
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status_label.setText(
            f"封面已生成，正在匹配腾讯文档「{target.get('tab_name') or target.get('tab_id')}」…")
        self._refresh_controls()
        root = self._root
        run_bg(lambda: cover_backfill.preview(root, rows,
                                              doc_key=target["doc_key"],
                                              tab_id=target["tab_id"]),
               self._backfill_preview_done,
               owner=self.parentWidget())

    def _backfill_preview_done(self, result, error):
        if error:
            self._busy = ""
            self.progress.hide()
            self.status_label.setText(
                "封面已生成；腾讯文档匹配失败：" + self._error_message("", error).lstrip("："))
            self._refresh_controls()
            return
        self.progress.hide()
        data = result or {}
        counts = data.get("counts") or {}
        ready = int(data.get("ready") or 0)
        if ready <= 0:
            self._busy = ""
            self.status_label.setText(
                "封面已生成；没有找到可唯一回填的腾讯文档记录，"
                f"未匹配 {counts.get('unmatched', 0)} 条，多条匹配 {counts.get('ambiguous', 0)} 条，"
                f"阻止 {counts.get('blocked', 0)} 条")
            self._refresh_controls()
            return
        confirm = QMessageBox(self)
        confirm.setWindowTitle("回填腾讯文档")
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setText(f"已生成 {len(data.get('items') or [])} 张封面，其中 {ready} 条可唯一匹配腾讯文档。")
        confirm.setInformativeText(
            f"将追加到《封茗囧菌数据汇总库》→「{data.get('tab_name') or '目标表'}」→「{data.get('field') or '图片字段'}」，保留已有图片；"
            f"未匹配 {counts.get('unmatched', 0)} 条、多条匹配 {counts.get('ambiguous', 0)} 条将跳过。"
            "写入前仍需通过同步前刷新门禁。")
        confirm.setDetailedText('\n'.join(
            f"{r['date']} · {r['title']} · {r['record_id']} · 原有 {r['existing_images']} 张 · {r['cover']}"
            for r in data['items'] if r.get('status') == 'matched'))
        cancel = confirm.addButton("仅保留本地封面", QMessageBox.ButtonRole.RejectRole)
        go = confirm.addButton("回填腾讯文档", QMessageBox.ButtonRole.AcceptRole)
        confirm.setDefaultButton(cancel)
        confirm.setEscapeButton(cancel)
        confirm.exec()
        if confirm.clickedButton() is not go or self._root is None:
            self._busy = ""
            self.status_label.setText("封面已生成，未回填腾讯文档")
            self._refresh_controls()
            return
        self._start_backfill_apply(data.get("items") or [], data)

    def _start_backfill_apply(self, rows, target_data=None):
        from toolbox.tcdoc import cover_backfill

        if self._root is None:
            self._busy = ""
            return
        self._busy = "backfill_apply"
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status_label.setText("正在回填腾讯文档封面图，写入后逐条读回核对…")
        self._refresh_controls()
        root = self._root
        selected = [{"video": row.get("video"), "title": row.get("title"),
                     "date": row.get("date"), "cover": row.get("cover")}
                    for row in rows]
        data = target_data or {}
        run_bg(lambda: cover_backfill.apply(
            root, selected, doc_key=data.get("doc_key") or cover_backfill.DOC_KEY,
            tab_id=data.get("tab_id") or cover_backfill.TAB_ID, preview_id=data.get("preview_id"), confirmed=True),
               self._backfill_apply_done, owner=self.parentWidget())

    def _backfill_apply_done(self, result, error):
        self._busy = ""
        self.progress.hide()
        if error:
            self.status_label.setText(
                "封面已生成；腾讯文档回填失败：" + self._error_message("", error).lstrip("："))
            self._refresh_controls()
            return
        data = result or {}
        self.status_label.setText(
            f"封面已生成；腾讯文档已回填 {data.get('updated', 0)} 条，"
            f"跳过 {data.get('skipped', 0)} 条，失败 {data.get('failed', 0)} 条；已有图片已保留")
        self._refresh_controls()

    def _request_cancel(self):
        self._cancel.set()
        self.cancel_button.setEnabled(False)
        self.status_label.setText("停止扫描中，本轮结果将丢弃" if self._busy == "scan"
                                  else "停止中，将保留已生成的封面")

    def _error_message(self, action, error):
        text = str(error)
        for path in (self._root, self._template.get("bg")):
            if path:
                text = text.replace(str(path), "所选文件")
        return f"{action}：{text[:220]}；请检查文件后重新扫描"

    def reject(self):
        self.close()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
            self.hide()
            return
        self._fill_timer.stop()
        super().closeEvent(event)

"""腾讯文档页 · 云端回写面板（官方 OpenAPI）。

读取已授权子表的云端记录，直接编辑字段草稿，再选择记录预览并回写。
草稿可整批撤销；本会话最近一次回写的旧值仅在内存保留，确认后恢复。
凭据由统一管理入口维护，本面板只读取，不保存凭据。
"""

from __future__ import annotations

from copy import deepcopy
import json
import threading
from datetime import datetime
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame,
    QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QInputDialog,
    QLineEdit, QProgressBar, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem,
    QStackedWidget, QVBoxLayout, QWidget, QSizePolicy,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.tcdoc_table_view import configure_sheet_columns
from toolbox.tcdoc import mapping_workflow as workflow, openapi

FIELD_TYPES = openapi.FIELD_TYPES

_MISSING_CREDENTIALS = "需要登录，无法连接文档；请登录后重试"


class TcDocMappingPanel(QWidget):
    def __init__(self, page, get_doc: Callable[[], dict | None], *, embedded=False):
        super().__init__(page)
        self._embedded = embedded
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.page = page
        self.get_doc = get_doc
        self.doc: dict | None = None
        self.client: openapi.TdClient | None = None
        self.file_id = ""
        self._cred_snapshot: tuple[str, str, str] | None = None
        self.sheets: list[dict] = []
        self.fields: list[dict] = []
        self.field_by_id: dict[str, dict] = {}
        self._cloud_records: list[dict] = []
        self._cloud_loaded = False
        self._cloud_needs_refresh = False
        self._cloud_sheet_id = ""
        self._cloud_page = 1
        self._cloud_page_size = 200
        self._cloud_query = ""
        self._cloud_visible_fields: list[str] = []
        self._cloud_columns: list[tuple[str, str]] = []
        self._cloud_selected: set[str] = set()
        self._cloud_drafts: dict[str, dict[str, str]] = {}
        self._cloud_undo = workflow.CloudUndoState()
        self._rendering_cloud = False
        self._revision = 0
        self._cancel = threading.Event()
        self._busy = False
        self._closed = False
        self._buttons: list[QPushButton] = []
        self._controls: list[QWidget] = []
        self._build_ui()
        self._update_doc_label()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        margin = 0 if self._embedded else 16
        layout.setContentsMargins(margin, margin, margin, margin)
        layout.setSpacing(12)

        toolbar = QFrame()
        self.header_widget = toolbar
        if self._embedded:
            target_bar = QHBoxLayout(toolbar)
            target_bar.setContentsMargins(0, 0, 0, 0)
        else:
            toolbar.setProperty("variant", "toolbar")
            bar = QHBoxLayout(toolbar)
            bar.setContentsMargins(10, 8, 10, 8)
            bar.setSpacing(8)
            self.doc_label = QLabel()
            self.doc_label.setProperty("role", "caption")
            bar.addWidget(self.doc_label, 1)
            target_bar = QHBoxLayout()
        layout.addWidget(toolbar)
        target_bar.setSpacing(8)
        target_bar.addWidget(QLabel("目标子表"))
        self.sheet_combo = QComboBox()
        self.sheet_combo.setMinimumWidth(128 if self._embedded else 140)
        self.sheet_combo.setMinimumContentsLength(10)
        self.sheet_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sheet_combo.currentIndexChanged.connect(self.on_sheet_changed)
        target_bar.addWidget(self.sheet_combo, 1)
        self.connect_btn = QPushButton("连接当前文档")
        self.connect_btn.setToolTip("读取当前文档中允许回写的子表")
        self.connect_btn.clicked.connect(self.on_connect)
        self.refresh_btn = QPushButton("刷新字段")
        self.refresh_btn.setToolTip("重新读取字段与云端记录")
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.clicked.connect(self.load_fields)
        self.conn_status = QLabel()
        self.conn_status.setProperty("role", "caption")
        if self._embedded:
            target_bar.addWidget(self.connect_btn)
            self.conn_status.setWordWrap(True)
        else:
            bar.addWidget(self.connect_btn)
            bar.addWidget(self.refresh_btn)
            bar.addWidget(self.conn_status)
            layout.addLayout(target_bar)
        self.log_btn = QPushButton("任务日志")
        target_bar.addWidget(self.log_btn)

        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setFixedHeight(6)
        self.busy_bar.setVisible(False)
        layout.addWidget(self.busy_bar)
        self.cancel_btn = QPushButton("取消任务")
        self.cancel_btn.clicked.connect(self._cancel.set)
        self.cancel_btn.setVisible(False)
        layout.addWidget(self.cancel_btn, alignment=Qt.AlignRight)

        self.content_stack = QStackedWidget()
        self.cloud_page = self._build_cloud_page()
        self.content_stack.addWidget(self.cloud_page)
        log_page = QWidget()
        log_layout = QVBoxLayout(log_page)
        log_layout.setContentsMargins(0, 0, 0, 0)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(3000)
        log_layout.addWidget(self.log_view)
        clear_btn = QPushButton("清空日志")
        clear_btn.clicked.connect(self.log_view.clear)
        log_layout.addWidget(clear_btn, alignment=Qt.AlignRight)
        self.content_stack.addWidget(log_page)
        self.log_btn.clicked.connect(lambda: self.content_stack.setCurrentIndex(
            1 - self.content_stack.currentIndex()))
        self.content_stack.currentChanged.connect(
            lambda index: self.log_btn.setText("返回表格" if index else "任务日志"))
        layout.addWidget(self.content_stack, 1)

        self._buttons.extend([
            self.connect_btn, self.refresh_btn, self.cloud_columns_btn,
            self.cloud_reload_btn, self.cloud_prev_btn, self.cloud_next_btn,
            self.cloud_clear_selection_btn, self.cloud_undo_drafts_btn,
            self.cloud_undo_write_btn, self.cloud_apply_btn,
        ])
        self._controls.extend([self.sheet_combo, self.cloud_table, self.cloud_search])

    def _build_cloud_page(self) -> QWidget:
        card = QFrame()
        card.setProperty("variant", "card")
        box = QVBoxLayout(card)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(8)
        bar = QHBoxLayout()
        self.cloud_info = QLabel("连接文档并选择目标子表后加载云端数据")
        self.cloud_info.setProperty("role", "caption")
        self.cloud_info.setWordWrap(True)
        if self._embedded:
            status = QVBoxLayout()
            status.setSpacing(0)
            status.addWidget(self.conn_status)
            status.addWidget(self.cloud_info)
            bar.addLayout(status, 1)
        else:
            bar.addWidget(self.cloud_info, 1)
        self.cloud_search = QLineEdit()
        self.cloud_search.setPlaceholderText("搜索云端记录")
        self.cloud_search.setClearButtonEnabled(True)
        self.cloud_search.setMinimumWidth(140 if self._embedded else 180)
        self.cloud_search.textChanged.connect(self._cloud_search_changed)
        bar.addWidget(self.cloud_search)
        self.cloud_columns_btn = QPushButton("选择显示列")
        self.cloud_columns_btn.clicked.connect(self._choose_cloud_columns)
        bar.addWidget(self.cloud_columns_btn)
        if self._embedded:
            bar.addWidget(self.refresh_btn)
        self.cloud_reload_btn = QPushButton("刷新云端")
        self.cloud_reload_btn.clicked.connect(self.reload_cloud)
        bar.addWidget(self.cloud_reload_btn)
        box.addLayout(bar)
        self.cloud_table = self._make_table()
        self.cloud_table.setToolTip("按住 Shift 滚动滚轮可横向浏览，双击可写字段编辑草稿。")
        self.cloud_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._cloud_sorter = table_sort.install_callback(
            self.cloud_table, self._sort_cloud, skip_columns=(0,), tri_state=True)
        self.cloud_table.itemChanged.connect(self._cloud_item_changed)
        self.cloud_table.cellDoubleClicked.connect(self._edit_cloud_cell)
        box.addWidget(self.cloud_table, 1)
        footer = QHBoxLayout()
        self.cloud_page_label = QLabel("第 1 / 1 页 · 共 0 条")
        self.cloud_prev_btn = QPushButton("上一页")
        self.cloud_next_btn = QPushButton("下一页")
        self.cloud_prev_btn.clicked.connect(lambda: self._move_cloud(-1))
        self.cloud_next_btn.clicked.connect(lambda: self._move_cloud(1))
        footer.addWidget(self.cloud_page_label, 1)
        footer.addWidget(self.cloud_prev_btn)
        footer.addWidget(self.cloud_next_btn)
        box.addLayout(footer)
        actions = QHBoxLayout()
        self.cloud_selection_label = QLabel("已选择 0 条")
        self.cloud_selection_label.setWordWrap(True)
        box.addWidget(self.cloud_selection_label)
        self.cloud_clear_selection_btn = QPushButton("清除选择")
        self.cloud_clear_selection_btn.clicked.connect(self._clear_cloud_selection)
        actions.addWidget(self.cloud_clear_selection_btn)
        self.cloud_undo_drafts_btn = QPushButton("撤销草稿")
        self.cloud_undo_drafts_btn.clicked.connect(self._undo_cloud_drafts)
        actions.addWidget(self.cloud_undo_drafts_btn)
        self.cloud_undo_write_btn = QPushButton("撤销回写")
        self.cloud_undo_write_btn.clicked.connect(self._preview_cloud_undo)
        actions.addWidget(self.cloud_undo_write_btn)
        actions.addStretch(1)
        self.cloud_apply_btn = QPushButton("预览并回写")
        self.cloud_apply_btn.setProperty("variant", "primary")
        self.cloud_apply_btn.clicked.connect(self._preview_cloud_updates)
        actions.addWidget(self.cloud_apply_btn)
        box.addLayout(actions)
        return card

    def _cloud_search_changed(self, text: str) -> None:
        self._cloud_query = str(text or "").strip().casefold()
        self._cloud_page = 1
        self._render_cloud_table()

    def _cloud_filtered_records(self) -> list[dict]:
        if not self._cloud_query:
            return list(self._cloud_records)
        fields = self.field_by_id
        query = self._cloud_query
        result = []
        for record in self._cloud_records:
            values = record.get("values") or {}
            haystack = " ".join(
                openapi.display_value(field, values.get(field.get("fieldTitle"),
                    values.get(fid))) for fid, field in fields.items())
            if query in (str(record.get("recordID") or "") + " " + haystack).casefold():
                result.append(record)
        return result

    def _cloud_field_ids(self) -> list[str]:
        valid = [str(fid) for fid, field in self.field_by_id.items()
                 if field.get("fieldTitle")]
        # 空选列配置表示显示全部，刷新字段后新增列也应直接可见。
        selected = set(self._cloud_visible_fields)
        return [fid for fid in valid if fid in selected] or valid

    def _choose_cloud_columns(self) -> None:
        if not self.fields:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("选择云端显示列")
        dialog.resize(460, 540)
        layout = QVBoxLayout(dialog)
        hint = QLabel("勾选需要显示的字段；双击记录单元格可暂存修改。")
        hint.setProperty("role", "caption")
        layout.addWidget(hint)
        checks = []
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(260)
        scroll_content = QWidget()
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setContentsMargins(6, 6, 6, 6)
        visible = set(self._cloud_field_ids())
        for fid, field in self.field_by_id.items():
            title = str(field.get("fieldTitle") or "")
            if not title:
                continue
            check = QCheckBox(f"{title} · {FIELD_TYPES.get(int(field.get('fieldType') or 0), '其他')}")
            check.setChecked(fid in visible)
            check.setProperty("field_id", fid)
            checks.append(check)
            scroll_layout.addWidget(check)
        scroll_layout.addStretch(1)
        scroll.setWidget(scroll_content)
        layout.addWidget(scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        selected = [str(check.property("field_id")) for check in checks if check.isChecked()]
        if not selected:
            QMessageBox.information(self, "需要显示字段", "至少选择一个云端字段")
            return
        self._cloud_visible_fields = selected if len(selected) < len(checks) else []
        self._render_cloud_table()

    def _sort_cloud(self, *_args) -> None:
        self._cloud_page = 1
        self._render_cloud_table()

    def _move_cloud(self, offset: int) -> None:
        self._cloud_page += offset
        self._render_cloud_table()

    def _clear_cloud_selection(self) -> None:
        if self._busy or self._closed:
            return
        self._cloud_selected.clear()
        self._revision += 1
        self._render_cloud_table()

    def _undo_cloud_drafts(self) -> None:
        if self._busy or self._closed or not self._cloud_drafts:
            return
        revision = self._revision
        count = sum(len(values) for values in self._cloud_drafts.values())
        box = QMessageBox(self)
        box.setWindowTitle("撤销草稿")
        box.setText(f"撤销当前子表全部 {count} 项未回写草稿？")
        box.setInformativeText("包含未勾选或当前未显示的记录，字段将恢复为本次读取的云端值。")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        discard = box.addButton("撤销草稿", QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if (box.clickedButton() is not discard or revision != self._revision
                or self._busy or self._closed):
            return
        self._cloud_drafts.clear()
        self._revision += 1
        self._render_cloud_table()
        self.log(f"已撤销 {count} 项未回写草稿")

    def _reset_cloud_state(self, clear_search: bool = True) -> None:
        self._cloud_records = []
        self._cloud_loaded = False
        self._cloud_needs_refresh = False
        self._cloud_sheet_id = ""
        self._cloud_page = 1
        self._cloud_selected.clear()
        self._cloud_drafts.clear()
        self._cloud_undo.clear()
        self._cloud_visible_fields = []
        if clear_search and hasattr(self, "cloud_search"):
            self.cloud_search.blockSignals(True)
            self.cloud_search.clear()
            self.cloud_search.blockSignals(False)
        self._cloud_query = ""
        if hasattr(self, "cloud_table"):
            self._render_cloud_table()

    def _cloud_item_changed(self, item: QTableWidgetItem) -> None:
        if self._rendering_cloud:
            return
        if item.column() == 0:
            rid = str(item.data(Qt.UserRole + 2) or "")
            if rid:
                if item.checkState() == Qt.Checked:
                    self._cloud_selected.add(rid)
                else:
                    self._cloud_selected.discard(rid)
                self._revision += 1
                self._update_cloud_selection()
            return
        rid = str(item.data(Qt.UserRole + 2) or "")
        fid = str(item.data(Qt.UserRole + 1) or "")
        field = self.field_by_id.get(fid)
        if not rid or field is None:
            return
        if self._cloud_needs_refresh:
            return
        original = str(item.data(Qt.UserRole) or "")
        current = item.text()
        draft = self._cloud_drafts.setdefault(rid, {})
        if current == original:
            draft.pop(fid, None)
        else:
            draft[fid] = current
        if not draft:
            self._cloud_drafts.pop(rid, None)
        self._revision += 1
        self._update_cloud_selection()

    def _edit_cloud_cell(self, row: int, column: int) -> None:
        if self._closed or self._busy:
            return
        if column <= 0 or column > len(self._cloud_field_ids()):
            return
        fid = self._cloud_field_ids()[column - 1]
        field = self.field_by_id.get(fid)
        if self._cloud_needs_refresh:
            QMessageBox.information(self, "请先刷新", "回写状态需要先刷新云端记录，再继续编辑")
            return
        if not field or int(field.get("fieldType") or 0) not in workflow.CLOUD_EDITABLE_TYPES:
            QMessageBox.information(self, "字段只读", "该字段类型暂不支持直接编辑")
            return
        item = self.cloud_table.item(row, column)
        if item is None:
            return
        options = field.get("_options") or []
        extra = ""
        if int(field.get("fieldType") or 0) in (9, 17):
            extra = "\n可选值：" + "、".join(str(option.get("text") or "") for option in options)
        elif int(field.get("fieldType") or 0) == 3:
            extra = "\n输入：是 或 否"
        value, accepted = QInputDialog.getText(
            self, "编辑云端字段", f"{field.get('fieldTitle')} · {FIELD_TYPES.get(int(field.get('fieldType') or 0), '')}{extra}",
            text=item.text())
        if not accepted:
            return
        item.setText(value)

    def _render_cloud_table(self) -> None:
        self._rendering_cloud = True
        self.cloud_table.blockSignals(True)
        try:
            if not self.fields or not self._cloud_loaded:
                self.cloud_table.setRowCount(0)
                self.cloud_table.setColumnCount(0)
                self._cloud_columns = []
                self._cloud_sorter.col = -1
                self.cloud_table.horizontalHeader().setSortIndicatorShown(False)
                self.cloud_info.setText("连接文档并选择目标子表后加载云端数据")
                self.cloud_page_label.setText("第 1 / 1 页 · 共 0 条")
                self.cloud_prev_btn.setEnabled(False)
                self.cloud_next_btn.setEnabled(False)
                self._update_cloud_selection()
                return
            ids = self._cloud_field_ids()
            fields = [self.field_by_id[fid] for fid in ids]
            titles = [str(field.get("fieldTitle") or "") for field in fields]
            columns = list(zip(ids, titles))
            if columns != self._cloud_columns:
                # 选列后仍按原字段排序，避免同一列号落到另一个字段。
                sorter = self._cloud_sorter
                if 0 < sorter.col <= len(self._cloud_columns):
                    fid = self._cloud_columns[sorter.col - 1][0]
                    sorter.col = ids.index(fid) + 1 if fid in ids else -1
                self._cloud_columns = columns
                self.cloud_table.setColumnCount(1 + len(titles))
                self.cloud_table.setHorizontalHeaderLabels(["选择"] + titles)
                sorter._update_indicator()
                configure_sheet_columns(self.cloud_table, fixed={0: 56})
                self.cloud_table.horizontalScrollBar().setValue(0)
            records = self._cloud_filtered_records()
            records = self._ordered(records, self._cloud_sorter, lambda rec, col:
                str(rec.get("recordID") or "") if col == 0 else
                openapi.display_value(fields[col - 1], (rec.get("values") or {}).get(
                    fields[col - 1].get("fieldTitle"), (rec.get("values") or {}).get(
                    str(fields[col - 1].get("fieldID"))))))
            pages = max(1, (len(records) + self._cloud_page_size - 1) // self._cloud_page_size)
            self._cloud_page = max(1, min(self._cloud_page, pages))
            page_rows = records[(self._cloud_page - 1) * self._cloud_page_size:
                                self._cloud_page * self._cloud_page_size]
            self.cloud_table.setRowCount(len(page_rows))
            for row_no, record in enumerate(page_rows):
                rid = str(record.get("recordID") or "")
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                check.setCheckState(Qt.Checked if rid in self._cloud_selected else Qt.Unchecked)
                check.setData(Qt.UserRole + 2, rid)
                self.cloud_table.setItem(row_no, 0, check)
                values = record.get("values") or {}
                drafts = self._cloud_drafts.get(rid, {})
                for col_no, (fid, field) in enumerate(zip(ids, fields), 1):
                    original = openapi.display_value(field, values.get(
                        field.get("fieldTitle"), values.get(fid)))
                    shown = drafts.get(fid, original)
                    cell = QTableWidgetItem(shown)
                    cell.setData(Qt.UserRole, original)
                    cell.setData(Qt.UserRole + 1, fid)
                    cell.setData(Qt.UserRole + 2, rid)
                    cell.setToolTip(original if shown == original else f"云端：{original}\n草稿：{shown}")
                    if int(field.get("fieldType") or 0) not in workflow.CLOUD_EDITABLE_TYPES:
                        cell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                        cell.setToolTip(f"此字段只读\n{original}" if original else "此字段只读")
                    self.cloud_table.setItem(row_no, col_no, cell)
            self.cloud_page_label.setText(
                f"第 {self._cloud_page} / {pages} 页 · 共 {len(records)} 条")
            self.cloud_prev_btn.setEnabled(self._cloud_page > 1 and not self._busy)
            self.cloud_next_btn.setEnabled(self._cloud_page < pages and not self._busy)
            title = self.sheet_combo.currentText().split("  (")[0] if self.sheet_combo.count() else ""
            suffix = " · 需刷新云端" if self._cloud_needs_refresh else ""
            self.cloud_info.setText(
                f"{title} · 云端 {len(self._cloud_records)} 条 · 显示 {len(records)} 条{suffix}")
            self._update_cloud_selection()
        finally:
            self.cloud_table.blockSignals(False)
            self._rendering_cloud = False

    def _update_cloud_selection(self) -> None:
        count = len(self._cloud_selected)
        draft_count = sum(len(values) for values in self._cloud_drafts.values())
        selected_drafts = any(rid in self._cloud_selected and values
                              for rid, values in self._cloud_drafts.items())
        suffix = " · 请先刷新" if self._cloud_needs_refresh else ""
        self.cloud_selection_label.setText(
            f"已选择 {count} 条 · 未回写草稿 {draft_count} 项{suffix}")
        self.cloud_apply_btn.setText(f"预览并回写（{count} 条）")
        self.cloud_apply_btn.setEnabled(
            bool(count) and selected_drafts and not self._busy
            and not self._closed and not self._cloud_needs_refresh)
        self.cloud_clear_selection_btn.setEnabled(bool(count) and not self._busy and not self._closed)
        self.cloud_undo_drafts_btn.setEnabled(bool(draft_count) and not self._busy and not self._closed)
        self.cloud_undo_drafts_btn.setToolTip("撤销当前子表全部未回写草稿，包含未勾选的记录")
        undo_available = self._cloud_undo.available
        self.cloud_undo_write_btn.setEnabled(
            undo_available and not self._busy and not self._closed
            and not self._cloud_needs_refresh and not draft_count)
        if self._cloud_needs_refresh:
            undo_hint = "请先刷新云端记录，再预览恢复旧值"
        elif draft_count:
            undo_hint = "请先回写或撤销尚未回写的草稿"
        elif undo_available:
            undo_hint = (f"预览恢复最近一次回写的 {self._cloud_undo.record_count} 条记录、"
                         f"{self._cloud_undo.field_count} 个字段；确认后写入旧值")
        else:
            undo_hint = "当前会话没有可恢复的回写；旧值仅保留到重连、切表或关闭"
        self.cloud_undo_write_btn.setToolTip(undo_hint)

    def reload_cloud(self, *, discard_drafts: bool | None = None) -> None:
        if not (self.client and self.file_id and self.fields and self.sheet_combo.currentData()):
            return
        if discard_drafts is None:
            discard_drafts = bool(self._cloud_drafts)
        if discard_drafts and self._cloud_drafts:
            answer = QMessageBox.question(
                self, "刷新云端数据", "刷新会丢弃尚未回写的编辑草稿，继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        client, file_id, sheet_id = self.client, self.file_id, self.sheet_combo.currentData()

        def work():
            return client.get_records(file_id, sheet_id, lambda text: post_to_main(self.log, text))

        def done(records):
            if (self.client is not client or self.file_id != file_id
                    or self.sheet_combo.currentData() != sheet_id):
                return
            self._cloud_records = records
            self._cloud_loaded = True
            self._cloud_needs_refresh = False
            self._cloud_sheet_id = sheet_id
            if discard_drafts:
                self._cloud_drafts.clear()
            self._cloud_selected.intersection_update(
                str(record.get("recordID") or "") for record in records)
            self._cloud_page = 1
            self._render_cloud_table()
            self.log(f"云端数据已刷新：{len(records)} 条")

        self._run(work, done, "正在读取云端记录…", "读取云端数据")

    def _preview_cloud_updates(self) -> None:
        if self._busy or self._closed:
            return
        if self._cloud_needs_refresh:
            QMessageBox.information(self, "请先刷新", "云端状态已变化，请刷新记录后再预览回写")
            return
        if not self._validate_cloud_ready():
            return
        updates = [{"record_id": rid, "values": dict(values)}
                   for rid, values in self._cloud_drafts.items()
                   if rid in self._cloud_selected and values]
        try:
            plans = workflow.prepare_cloud_updates(
                self.field_by_id, self._cloud_records, updates,
                file_id=self.file_id, sheet_id=self.sheet_combo.currentData())
        except workflow.MappingError as exc:
            QMessageBox.warning(self, "无法预览修改", str(exc))
            return
        self._confirm_cloud_updates(plans)

    def _preview_cloud_undo(self) -> None:
        if self._busy or self._closed or not self._cloud_undo.available:
            return
        if self._cloud_drafts:
            QMessageBox.information(self, "请先处理草稿", "请先回写或撤销未回写草稿，再撤销回写")
            return
        if self._cloud_needs_refresh:
            QMessageBox.information(self, "请先刷新", "云端状态已变化，请刷新记录后再预览恢复旧值")
            return
        if not self._validate_cloud_ready():
            return
        client, file_id, sheet_id = self.client, self.file_id, self.sheet_combo.currentData()
        revision, credentials = self._revision, self._cred_snapshot

        def work():
            if (self._revision != revision or self._credentials() != credentials
                    or self.client is not client or self.file_id != file_id):
                raise workflow.MappingError("当前文档或登录状态已变化，请重新连接并刷新云端记录")
            return workflow.prepare_cloud_undo(
                client, file_id, sheet_id, self._cloud_undo,
                lambda text: post_to_main(self.log, text), self._cancel.is_set)

        def done(plans):
            if (self._revision != revision or self.client is not client
                    or self.file_id != file_id or self.sheet_combo.currentData() != sheet_id):
                return
            self._confirm_cloud_updates(plans, restoring=True)

        self._run(work, done, "正在核对最近一次回写与旧值…", "预览撤销回写")

    def _confirm_cloud_updates(self, plans: list[dict], *, restoring: bool = False) -> None:
        if self._busy or self._closed:
            return
        changes = [change for plan in plans for change in plan["changes"]]
        details = []
        for plan in plans:
            details.append("记录 ID：" + plan["record_id"])
            details.extend(f"{change['field']}：{change['remote'] or '（空）'} → {change['local'] or '（空）'}"
                           for change in plan["changes"])
            details.append("")
        box = QDialog(self)
        box.setWindowTitle("撤销回写" if restoring else "确认回写云端修改")
        box.resize(720, 520)
        box.setMinimumSize(420, 300)
        layout = QVBoxLayout(box)
        label = QLabel(
            f"《封茗囧菌数据汇总库》· {self.sheet_combo.currentText()}\n"
            + (f"将恢复最近一次回写的 {len(plans)} 条记录、{len(changes)} 个字段到旧值。"
             if restoring else f"将修改 {len(plans)} 条记录的 {len(changes)} 个字段。"))
        label.setWordWrap(True)
        layout.addWidget(label)
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        detail.setPlainText("\n".join(details))
        layout.addWidget(detail, 1)
        note = QLabel(
            "将再次写入云端；字段若在回写后被修改会停止。仍需同步前刷新，写后逐条读回验证。"
            if restoring else "提交前会再次核对记录 ID、字段定义和原值；写后逐条读回验证。")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消", QDialogButtonBox.RejectRole)
        confirm = buttons.addButton("恢复旧值" if restoring else "确认回写", QDialogButtonBox.AcceptRole)
        confirm.setProperty("variant", "primary")
        confirm.setAutoDefault(False)
        confirm.setDefault(False)
        cancel.setDefault(True)
        buttons.accepted.connect(box.accept)
        buttons.rejected.connect(box.reject)
        layout.addWidget(buttons)
        revision = self._revision
        if (box.exec() != QDialog.Accepted or revision != self._revision
                or self._busy or self._closed):
            return
        client, file_id, sheet_id = self.client, self.file_id, self.sheet_combo.currentData()
        credentials = self._cred_snapshot
        history_doc = dict(self.doc or {})
        history_sheet = dict(next((item for item in self.sheets
                                   if item.get("sheetID") == sheet_id), {}))

        def work():
            if (self._revision != revision or self._credentials() != credentials
                    or self.client is not client or self.file_id != file_id):
                raise workflow.MappingError("当前文档或登录状态已变化，请重新连接并刷新云端记录")
            execute = workflow.execute_cloud_undo if restoring else workflow.execute_cloud_updates
            return execute(
                client, file_id, sheet_id, plans,
                lambda text: post_to_main(self.log, text), self._cancel.is_set,
                undo_state=self._cloud_undo)

        def done(result):
            label = "恢复" if restoring else "更新"
            self.log(f"云端编辑已完成：{label} {len(result.get('record_ids') or [])} 条并读回核对")
            self._cloud_receipt(result, sheet_id, doc=history_doc,
                                sheet=history_sheet, restoring=restoring)

        action = "撤销回写" if restoring else "云端回写"
        self._run(work, done, f"正在{action} {len(plans)} 条云端记录…", action,
                  receipt_callback=lambda result: self._cloud_receipt(
                      result, sheet_id, doc=history_doc, sheet=history_sheet, restoring=restoring),
                  stale_receipt_callback=lambda result: self._record_history(
                      result, sheet_id, doc=history_doc, sheet=history_sheet, restoring=restoring))

    def _cloud_receipt(self, result: dict, sheet_id: str, *,
                       doc: dict, sheet: dict, restoring: bool = False) -> None:
        self._record_history(result, sheet_id, doc=doc, sheet=sheet, restoring=restoring)
        succeeded = {str(rid) for rid in (result.get("record_ids") or [])}
        self._cloud_needs_refresh = True
        if not restoring:
            for rid in succeeded:
                self._cloud_drafts.pop(rid, None)
                self._cloud_selected.discard(rid)
        if result.get("unknown_record_outcome"):
            self._update_cloud_selection()
            self.cloud_info.setText("回写结果不明；请先人工核对，再刷新云端记录")
            return
        if succeeded:
            self.reload_cloud()
        else:
            self._update_cloud_selection()
            self.cloud_info.setText("回写已停止；请刷新云端记录后再继续")

    def _validate_cloud_ready(self) -> bool:
        if not (self.client and self.file_id and self.sheet_combo.currentData()):
            QMessageBox.warning(self, "尚未连接", "请先连接当前文档并选择目标子表")
            return False
        try:
            credentials = self._credentials()
            sheet_id = self.sheet_combo.currentData()
            openapi.validate_write_scope((self.doc or {}).get("key", ""), sheet_id)
            self.client.validate_write_target(self.file_id, sheet_id)
        except (RuntimeError, openapi.ApiError) as exc:
            self._cloud_undo.clear()
            self._update_cloud_selection()
            QMessageBox.warning(self, "连接不可用", str(exc))
            return False
        if credentials != self._cred_snapshot:
            self._cloud_undo.clear()
            self._update_cloud_selection()
            QMessageBox.warning(self, "登录已变更", "当前登录已变更，请重新连接后再修改")
            return False
        if not self._cloud_loaded:
            QMessageBox.warning(self, "尚无云端数据", "请先刷新云端记录")
            return False
        return True

    def _make_table(self) -> QTableWidget:
        table = QTableWidget()
        table.verticalHeader().setVisible(False)
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setToolTip("点击表头排序（升序 → 降序 → 默认）")
        return table

    @staticmethod
    def _ordered(records, sorter, getter):
        if sorter.col < 0:
            return list(records)
        from toolbox.table_sort_keys import sort_key, sort_records
        return sort_records(records, lambda item: sort_key(getter(item, sorter.col)),
                            ascending=sorter.ascending)

    def set_doc(self, doc: dict | None) -> bool:
        if doc and self.doc and doc.get("key") == self.doc.get("key"):
            self.doc = doc
            self._update_doc_label()
            return True
        if self._cloud_drafts:
            answer = QMessageBox.question(
                self, "切换文档", "还有未回写的云端修改草稿。切换后会清除这些草稿，继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return False
        self.doc = doc
        self.client = None
        self.file_id = ""
        self._cred_snapshot = None
        self.sheets = []
        self.fields = []
        self.field_by_id = {}
        self._revision += 1
        self._reset_cloud_state()
        self.sheet_combo.blockSignals(True)
        self.sheet_combo.clear()
        self.sheet_combo.blockSignals(False)
        self.refresh_btn.setEnabled(False)
        self.conn_status.setText("")
        self._update_doc_label()
        return True

    def refresh(self) -> None:
        self._update_doc_label()

    def table_scope_changed(self, doc_key) -> None:
        if (self.doc or {}).get("key") != doc_key:
            return
        self._scope_generation = getattr(self, "_scope_generation", 0) + 1
        self._cancel.set()
        self._revision += 1
        self.client = None
        self.file_id = ""
        self._cred_snapshot = None
        self.sheets = []
        self.fields = []
        self.field_by_id = {}
        self._reset_cloud_state()
        self.sheet_combo.clear()
        self.refresh_btn.setEnabled(False)
        self.conn_status.setText("子表授权已变化，请重新连接")

    def _update_doc_label(self) -> None:
        doc = self.doc
        self.connect_btn.setEnabled(bool(doc) and not self._busy)
        if self._embedded:
            return  # 页面顶部已经提供文档选择。
        self.doc_label.setText(
            f"当前文档：{doc.get('name') or doc.get('key')}（{doc.get('kind') or '?'}）"
            if doc else "当前文档：未选择（先在页面顶部选择文档）")

    def log(self, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{stamp}] {text}")
        self.log_view.verticalScrollBar().setValue(
            self.log_view.verticalScrollBar().maximum())

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.busy_bar.setVisible(busy)
        self.cancel_btn.setVisible(busy)
        for widget in (*self._buttons, *self._controls):
            widget.setEnabled(not busy)
        if not busy:
            self.connect_btn.setEnabled(self.doc is not None)
            self.refresh_btn.setEnabled(bool(self.client and self.file_id))
            self._render_cloud_table()

    def _run(self, fn, on_done, label: str, action: str, receipt_callback=None,
             stale_receipt_callback=None) -> None:
        if self._busy or self._closed:
            return
        self._cancel.clear()
        scope_generation = getattr(self, "_scope_generation", 0)
        self._set_busy(True)
        self.log(label)
        captured_receipt = [None]

        def checked_work():
            if self._cancel.is_set():
                raise workflow.MappingError("任务已取消")
            try:
                return fn()
            except workflow.MappingError as exc:
                # run_bg intentionally sends a sanitized error string to Qt.
                # Retain only the trusted public write receipt for this task.
                receipt = getattr(exc, "receipt", None)
                if isinstance(receipt, dict):
                    captured_receipt[0] = deepcopy(receipt)
                raise

        def done(result, err):
            if self._closed:
                return
            self._set_busy(False)
            if scope_generation != getattr(self, "_scope_generation", 0):
                receipt = captured_receipt[0] if err else result
                if isinstance(receipt, dict) and stale_receipt_callback is not None:
                    if err:
                        receipt = {**receipt, "error": str(err)}
                    stale_receipt_callback(receipt)
                self.log("子表授权已变化，已丢弃旧任务的界面结果；请重新连接核对云端")
                return
            if self._cancel.is_set() and receipt_callback is None:
                self.log("任务已取消")
                self.cloud_info.setText("已取消，可重新刷新云端")
                return
            if err:
                self.log(f"[错误] {err}")
                receipt = captured_receipt[0]
                if receipt and receipt_callback:
                    receipt_callback({**receipt, "error": str(err)})
                QMessageBox.warning(
                    self, "任务已停止",
                    f"{action}未完成：{err}\n\n请核对当前状态后重试。")
                return
            try:
                on_done(result)
            except Exception as exc:  # noqa: BLE001 - 失败后保留重试入口
                self.log(f"[错误] {exc}")
                QMessageBox.warning(
                    self, "操作失败",
                    f"{action}失败：{exc}\n\n请检查网络与登录状态后重试。")

        thread = run_bg(checked_work, done, owner=self.page)
        if thread is None:
            self._set_busy(False)
            self.log("任务未启动，请重试")

    def shutdown(self) -> None:
        self._closed = True
        self._cancel.set()
        self._cloud_undo.clear()

    def _credentials(self) -> tuple[str, str, str]:
        import auth as auth_module
        raw = auth_module.get_cookie(openapi.CRED_KEY)
        if not raw:
            raise RuntimeError(_MISSING_CREDENTIALS)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            raise RuntimeError("当前登录不可用，请登录后重试") from None
        values = tuple(str(data.get(key) or "").strip()
                       for key in ("client_id", "access_token", "open_id"))
        if not all(values):
            raise RuntimeError("当前登录不完整，请登录后重试")
        return values  # type: ignore[return-value]

    def on_connect(self, _checked=False) -> None:
        doc = self.get_doc()
        if not doc:
            QMessageBox.warning(self, "没有文档", "请先在页面顶部选择腾讯文档")
            return
        if not self.set_doc(doc):
            return
        self._cloud_undo.clear()
        self._revision += 1
        if doc.get("key") != openapi.WRITABLE_DOC_KEY:
            QMessageBox.warning(self, "禁止回写此文档",
                                "云端回写仅允许封茗囧菌数据汇总库中已授权的子表")
            return
        kind = (doc.get("kind") or "").lower()
        if kind not in ("sheet", "smartsheet"):
            QMessageBox.warning(self, "文档类型不支持",
                                "官方 OpenAPI 只支持表格 / 智能表格，当前文档不是表格类型")
            return
        key = doc["key"]
        name = doc.get("name") or key

        def work():
            creds = self._credentials()
            client = openapi.TdClient(*creds)
            post_to_main(self.log, f"连接文档：{name}")
            file_id = client.convert_file_id(key)
            post_to_main(self.log, f"fileID = {file_id}")
            from toolbox.tcdoc import table_scope
            sheets = [sheet for sheet in client.list_sheets(file_id)
                      if table_scope.write_access(key, sheet.get("sheetID"))]
            return client, file_id, sheets, creds

        def done(result):
            client, file_id, sheets, creds = result
            if (self.doc or {}).get("key") != key:
                return
            self.client = client
            self.file_id = file_id
            self.sheets = sheets
            self._cred_snapshot = creds
            self.sheet_combo.blockSignals(True)
            self.sheet_combo.clear()
            for sheet in self.sheets:
                self.sheet_combo.addItem(
                    f"{sheet.get('title') or sheet.get('sheetID')}"
                    f"  ({sheet.get('sheetID')})", sheet.get("sheetID"))
            self.sheet_combo.blockSignals(False)
            self.conn_status.setText(f"已连接 · {len(self.sheets)} 个可写子表")
            self.refresh_btn.setEnabled(True)
            self.content_stack.setCurrentIndex(0)
            if not self.sheets or self.sheet_combo.currentIndex() < 0:
                self.log("文档里没有允许回写的子表")
                return
            self.load_fields()

        self._run(work, done, f"正在连接：{name}", "连接文档")

    def on_sheet_changed(self, _index: int) -> None:
        if self.client and self.file_id:
            new_sheet_id = self.sheet_combo.currentData()
            if (self._cloud_drafts and self._cloud_sheet_id
                    and new_sheet_id != self._cloud_sheet_id):
                answer = QMessageBox.question(
                    self, "切换子表", "还有未回写的云端修改草稿。切换后会清除这些草稿，继续吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    self.sheet_combo.blockSignals(True)
                    old_index = self.sheet_combo.findData(self._cloud_sheet_id)
                    if old_index >= 0:
                        self.sheet_combo.setCurrentIndex(old_index)
                    self.sheet_combo.blockSignals(False)
                    return
            self.fields = []
            self.field_by_id = {}
            self._reset_cloud_state()
            self._revision += 1
            self.load_fields()

    def load_fields(self) -> None:
        if not (self.client and self.file_id and self.sheet_combo.currentData()):
            return
        discard_drafts = bool(self._cloud_drafts)
        if discard_drafts:
            answer = QMessageBox.question(
                self, "刷新字段", "刷新会丢弃尚未回写的云端修改草稿，继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        client = self.client
        file_id = self.file_id
        sheet_id = self.sheet_combo.currentData()
        self._revision += 1

        def work():
            fields = client.get_fields(file_id, sheet_id)
            records = client.get_records(
                file_id, sheet_id, lambda text: post_to_main(self.log, text))
            return fields, records

        def done(result):
            if (self.client is not client or self.file_id != file_id
                    or self.sheet_combo.currentData() != sheet_id):
                return
            fields, records = result
            self.fields = fields
            self.field_by_id = {f["fieldID"]: f for f in fields}
            self._cloud_records = records
            self._cloud_loaded = True
            self._cloud_needs_refresh = False
            self._cloud_sheet_id = sheet_id
            if discard_drafts:
                self._cloud_drafts.clear()
            self._cloud_selected.intersection_update(
                str(record.get("recordID") or "") for record in records)
            self._render_cloud_table()
            self.log(f"字段 {len(fields)} 个 · 记录 {len(records)} 条")

        self._run(work, done, "正在读取字段与云端记录…", "读取字段")

    def _record_history(self, result: dict, sheet_id: str, *, doc=None, sheet=None,
                        restoring: bool = False) -> None:
        if not (result.get("added") or result.get("updated")
                or result.get("unknown_record_outcome")):
            return
        try:
            from toolbox.tcdoc import push_history
        except Exception:  # noqa: BLE001 - 历史不可用不影响写入结果
            return
        if sheet is None:
            sheet = next((item for item in self.sheets
                          if item.get("sheetID") == sheet_id), {})
        if doc is None:
            doc = self.doc or {}
        status = ("需核对" if not result.get("verified") else
                  "已取消" if result.get("cancelled") else
                  "部分完成" if result.get("error") else "成功")
        push_history.record(
            tab_name=str(sheet.get("title") or ""), tab_id=str(sheet_id or ""),
            doc_key=str(doc.get("key") or ""), profile="mapping",
            source="撤销回写" if restoring else "云端回写", status=status,
            added=int(result.get("added") or 0),
            record_ids=result.get("record_ids") or [],
            failed=int(bool(result.get("error") and not result.get("cancelled"))),
            note=("恢复" if restoring else "更新")
                 + f" {int(result.get('updated') or 0)} 条；"
                 f"已核对 {len(result.get('record_ids') or [])} 行；"
                 f"{result.get('error') or ''}")

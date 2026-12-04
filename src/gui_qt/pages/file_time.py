"""实用工具 · 文件时间修改页：批量改 创建/修改/访问 时间。

支持指定时间、偏移量和按文件名提取时间。
本地 NTFS 文件经共享用例有界扫描、身份核查和原生持柄写入。
"""

import os
import threading
from datetime import datetime

from PySide6.QtWidgets import (
    QAbstractItemView, QDateTimeEdit, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QRadioButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import run_bg
from gui_qt.pages.base import BasePage
from toolbox import webui_file_time as time_service


class FileTimePage(BasePage):
    def restore_session_data(self):
        if self._busy:
            return
        self.files = [p for p in self.files if os.path.isfile(p)]
        self._render()

    def __init__(self, app):
        super().__init__(app)
        self.files: list[str] = []
        self._busy = False
        self._generation = 0
        self._verification_required = False
        self._cancel_event = threading.Event()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)

        # 文件选择
        top = QHBoxLayout()
        add_files = QPushButton("添加文件")
        add_files.clicked.connect(lambda: self._pick_files(False))
        add_dir = QPushButton("添加文件夹")
        add_dir.clicked.connect(lambda: self._pick_files(True))
        clear = QPushButton("清空")
        clear.clicked.connect(self._clear)
        self.cnt = QLabel("0 个文件（可直接拖入）")
        self.cnt.setProperty("role", "muted")
        self.cnt.setToolTip("在表格中选中行（可多选）后，预览/应用只作用于选中的文件；"
                            "不选中则为全部文件")
        top.addWidget(add_files)
        top.addWidget(add_dir)
        top.addWidget(clear)
        top.addWidget(self.cnt, 1)
        layout.addLayout(top)
        self.setAcceptDrops(True)

        # 文件表
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["文件", "修改时间", "创建时间", "新修改时间", "新创建时间", "状态"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # 行号 == self.files 下标：_scope() 用选中行反查文件，排序时必须同步重排列表
        self._sorter = table_sort.install(self.table, skip_columns=())
        layout.addWidget(self.table, 1)

        # 模式区
        mode = QHBoxLayout()
        mode.addWidget(QLabel("修改方式："))
        self.rb_set = QRadioButton("指定时间")
        self.rb_offset = QRadioButton("偏移量")
        self.rb_name = QRadioButton("按文件名时间")
        self.rb_set.setChecked(True)
        self.rb_set.toggled.connect(self._update_mode)
        mode.addWidget(self.rb_set)
        mode.addWidget(self.rb_offset)
        mode.addWidget(self.rb_name)
        mode.addStretch(1)
        layout.addLayout(mode)

        # 参数区
        pr = QHBoxLayout()
        self.time_dt = QDateTimeEdit(datetime.now())
        self.time_dt.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.time_dt.setCalendarPopup(True)
        pr.addWidget(self.time_dt)
        self.offset_entry = QLineEdit()
        self.offset_entry.setPlaceholderText("偏移量，如 -210m / +2d / +90m / -30s")
        self.offset_entry.setText("+0h")
        self.offset_entry.setEnabled(False)
        pr.addWidget(self.offset_entry)
        preview = QPushButton("预览")
        preview.clicked.connect(self._preview)
        apply_btn = QPushButton("应用")
        apply_btn.setProperty("variant", "primary")
        apply_btn.clicked.connect(self._apply)
        pr.addWidget(preview)
        pr.addWidget(apply_btn)
        self.status = QLabel("")
        self.status.setProperty("role", "muted")
        pr.addWidget(self.status, 1)
        layout.addLayout(pr)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self._cancel)
        self.cancel_btn.hide()
        progress_row = QHBoxLayout()
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.cancel_btn)
        layout.addLayout(progress_row)
        self._controls = [add_files, add_dir, clear, self.table, self.rb_set,
                          self.rb_offset, self.rb_name, self.time_dt,
                          self.offset_entry, preview, apply_btn]

    # ---------- 文件 ----------
    def _pick_files(self, from_dir: bool):
        if self._busy:
            return
        if from_dir:
            d = QFileDialog.getExistingDirectory(self, "选择文件夹")
            if not d:
                return
            new = [d]
        else:
            new, _ = QFileDialog.getOpenFileNames(self, "选择文件")
        self._add_inputs(new)

    def _add_inputs(self, new):
        if self._busy or not new:
            return
        selected = list(self.files) + list(new)
        def done(files):
            self.files = files
            self._render()
            self.status.setText(f"已添加 {len(files)} 个文件")
        self._start(lambda cancel: time_service.collect_files(selected, cancel=cancel),
                    done, "扫描中")

    def _clear(self):
        if self._busy:
            return
        self.files.clear()
        self._render()

    def _render(self):
        self.cnt.setText(f"{len(self.files)} 个文件")
        self.table.setRowCount(0)
        shown = self.files[:1000]        # 表格只显示前 1000 个文件
        for i, f in enumerate(shown):
            self.table.insertRow(i)
            self.table.setItem(i, 0, QTableWidgetItem(os.path.basename(f)))
            try:
                st = os.stat(f)
                self.table.setItem(i, 1, QTableWidgetItem(datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")))
                self.table.setItem(i, 2, QTableWidgetItem(datetime.fromtimestamp(st.st_ctime).strftime("%Y-%m-%d %H:%M:%S")))
                self.table.setItem(i, 5, QTableWidgetItem(""))
            except (OSError, ValueError):
                self.table.setItem(i, 5, QTableWidgetItem("文件不可访问"))
        # 只重排显示段：排序后把这一段写回 self.files，选中行反查仍然对得上
        self._sorter.attach(shown).apply()
        self.files[:len(shown)] = shown

    def dragEnterEvent(self, e):
        if not self._busy and e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        if not self._busy:
            self._add_inputs([u.toLocalFile() for u in e.mimeData().urls()])

    # ---------- 计算 ----------
    def _update_mode(self):
        self.time_dt.setEnabled(not self._busy and self.rb_set.isChecked())
        self.offset_entry.setEnabled(not self._busy and self.rb_offset.isChecked())

    def _scope(self) -> list[tuple[int, str]]:
        """操作范围：表格有选中行 → 仅选中文件；否则全部文件。"""
        sel = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if sel:
            return [(i, self.files[i]) for i in sel if i < len(self.files)]
        return list(enumerate(self.files))

    def _options(self):
        return {"mode": "set" if self.rb_set.isChecked() else
                "offset" if self.rb_offset.isChecked() else "name",
                "value": self.time_dt.dateTime().toString("yyyy-MM-dd HH:mm:ss"),
                "offset": self.offset_entry.text()}

    def _start(self, operation, on_done, label, *, writing=False):
        if self._busy or self._disposed:
            return
        self._busy = True
        self._generation += 1
        generation = self._generation
        cancel = threading.Event()
        self._cancel_event = cancel
        for control in self._controls:
            control.setEnabled(False)
        self.setAcceptDrops(False)
        self.progress.show()
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.status.setText(label)

        def done(result, error):
            if generation != self._generation or self._disposed:
                return
            self._busy = False
            for control in self._controls:
                control.setEnabled(True)
            self._update_mode()
            self.setAcceptDrops(True)
            self.progress.hide()
            self.cancel_btn.hide()
            if error:
                if writing:
                    self._verification_required = True
                self.status.setText("已取消，请核对文件时间；已完成项不会自动还原" if cancel.is_set() else
                    "执行结果未能核查，请先核对文件时间" if writing else
                    "操作失败：文件变化、被占用或范围不受支持，请检查选区后重试")
                self.app.toast("文件时间操作已取消" if cancel.is_set() else
                               "执行结果未能核查，请先核对文件时间" if writing else
                               "文件时间操作失败，请检查选区后重试", "warning")
                return
            on_done(result)

        try:
            run_bg(lambda: operation(cancel.is_set), done, owner=self)
        except Exception:
            done(None, "任务未能启动")

    def _cancel(self):
        if self._busy:
            self._cancel_event.set()
            self.cancel_btn.setEnabled(False)
            self.status.setText("正在停止，请等待当前步骤结束")

    def has_active_tasks(self):
        return self._busy

    def on_unload(self):
        self._cancel_event.set()
        self._generation += 1
        super().on_unload()

    def _preview(self):
        if self._busy:
            return
        scope = self._scope()
        if not scope:
            self.app.toast("请先添加文件", "warning")
            return
        options = self._options()
        files = [file for _, file in scope]
        def done(result):
            ok = 0
            for row in result["rows"]:
                index = scope[row["index"]][0]
                value = row["result"]
                if index >= self.table.rowCount():
                    continue
                if isinstance(value, str):
                    self.table.setItem(index, 3, QTableWidgetItem(value))
                    self.table.setItem(index, 4, QTableWidgetItem(""))
                    self.table.setItem(index, 5, QTableWidgetItem("已跳过"))
                else:
                    self.table.setItem(index, 3, QTableWidgetItem(datetime.fromtimestamp(value[1]).strftime("%Y-%m-%d %H:%M:%S")))
                    self.table.setItem(index, 4, QTableWidgetItem(datetime.fromtimestamp(value[2]).strftime("%Y-%m-%d %H:%M:%S") if value[2] is not None else "（不变）"))
                    self.table.setItem(index, 5, QTableWidgetItem("待应用"))
                    ok += 1
            self.status.setText(f"预览：{ok}/{len(scope)} 可应用")
        self._start(lambda cancel: time_service.preview_selected_files(files, options, cancel=cancel),
                    done, "预览中")

    def _apply(self):
        if self._busy:
            return
        if not self.files:
            self.app.toast("请先添加文件", "warning")
            return
        if self._verification_required:
            if QMessageBox.question(self, "核对文件时间",
                    "上次结果未能完整核查，部分文件可能已修改。\n请先人工核对当前文件时间，避免重复偏移。\n\n已完成核对并重新预览？",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
                self._verification_required = False
                self._preview()
            return
        scope = self._scope()
        options = self._options()
        if QMessageBox.question(self, "修改文件时间",
                f"修改选区中 {len(scope)} 个文件的时间？\n将改写创建、修改和访问时间，不改文件名与内容。已完成的修改不会自动撤销。",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        files = [file for _, file in scope]
        def done(result):
            if result.get("uncertain"):
                self._verification_required = True
            for row in result["rows"]:
                index = scope[row["index"]][0]
                if index < self.table.rowCount():
                    self.table.setItem(index, 5, QTableWidgetItem(row["status"]))
            status = "已取消" if result["stopped"] else "已完成" if result["ok"] else "部分失败"
            self.status.setText(f"{status}（已修改 {result['applied']}/{result['total']}）")
            if self._verification_required:
                self.status.setText("部分文件可能已修改，请先人工核对文件时间；再次应用前必须重新预览")
            self.app.toast(f"文件时间{status} {result['applied']}/{result['total']}",
                           "success" if result["ok"] else "warning")
        self._start(lambda cancel: time_service.apply_selected_files(
                    files, options, confirmed=True, cancel=cancel), done, "修改中", writing=True)

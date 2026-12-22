"""Local audio analysis and new-copy export, presented without file IO."""
from __future__ import annotations

import math
from pathlib import PureWindowsPath
import threading

from PySide6.QtCore import QEvent, QItemSelectionModel, QLineF, QRectF, Qt, Signal
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QProgressBar, QPushButton, QStackedWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from gui_qt import table_columns, table_sort, theme
from gui_qt.common import post_to_main, run_bg
from toolbox.music_audio_tools import AudioToolsError, LocalAudioSession


def _filename(path):
    return PureWindowsPath(str(path)).name


class _Waveform(QWidget):
    """Read-only media canvas; the service owns decoding and peak limits."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._peaks = ()
        self._duration = 0.0
        self.setMinimumHeight(180)
        self.setAccessibleName("音频波形")

    def set_data(self, result=None):
        result = result or {}
        self._peaks = tuple(result.get("peaks") or ())
        self._duration = float(result.get("sample_seconds") or 0)
        self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.StyleChange):
            self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        palette = theme.current_palette()
        painter.fillRect(self.rect(), palette.base())
        plot = QRectF(self.rect()).adjusted(12, 12, -12, -30)
        painter.setPen(QPen(palette.mid().color(), 1))
        painter.drawRect(plot)
        painter.drawLine(QLineF(plot.left(), plot.center().y(), plot.right(), plot.center().y()))
        if not self._peaks:
            painter.setPen(palette.text().color())
            painter.drawText(plot, Qt.AlignCenter, "选择文件后点「生成波形」")
            return
        painter.setPen(QPen(palette.highlight().color(), 1))
        height = plot.height() / 2 - 2
        count = len(self._peaks)
        # A peak pair is a vertical envelope, never an interactive control.
        for index, pair in enumerate(self._peaks):
            low, high = pair
            if not (math.isfinite(low) and math.isfinite(high)):
                continue
            x = plot.left() + (index + 0.5) * plot.width() / count
            y1 = plot.center().y() - max(-1, min(1, high)) * height
            y2 = plot.center().y() - max(-1, min(1, low)) * height
            painter.drawLine(int(x), int(y1), int(x), int(y2))
        painter.setPen(palette.text().color())
        painter.drawText(QRectF(plot.left(), plot.bottom() + 6, plot.width(), 20),
                         Qt.AlignLeft, "0:00")
        seconds = max(0, int(self._duration))
        painter.drawText(QRectF(plot.left(), plot.bottom() + 6, plot.width(), 20),
                         Qt.AlignRight, f"{seconds // 60}:{seconds % 60:02d}")


class MusicAudioDialog(QDialog):
    applied = Signal(int)

    def __init__(self, page, rows):
        super().__init__(page)
        self.setWindowTitle("本地音频处理")
        self.setProperty("windowSurface", True)
        self.setWindowFlag(Qt.Window, True)
        self.setModal(False)
        self.resize(1040, 720)
        self.setMinimumSize(640, 480)
        self.page = page
        self.targets = tuple(rows)
        self._session = LocalAudioSession()
        self._closed = self._running = False
        self._released = False
        self._cancel = threading.Event()
        self._bpm_preview = self._bpm_before = None
        self._bpm_records = []
        self._normalize_records = []
        self._mode_status = {}
        self._active_mode = None
        self._inputs = []
        self.finished.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        selector = QHBoxLayout()
        selector.setSpacing(8)
        selector.addWidget(QLabel("功能"))
        self.mode = self._combo()
        self.mode.addItems(["BPM 检测", "波形图", "响度标准化"])
        selector.addWidget(self.mode)
        selector.addStretch()
        selector.addWidget(QLabel(f"本次 {len(rows)} 个文件"))
        layout.addLayout(selector)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._bpm_panel())
        self.stack.addWidget(self._wave_panel())
        self.stack.addWidget(self._normalize_panel())
        self.mode.currentIndexChanged.connect(self._mode_changed)
        layout.addWidget(self.stack, 1)
        self.progress = QProgressBar()
        self.progress.hide()
        layout.addWidget(self.progress)
        self.info = QLabel("选择功能后开始；检测和波形只读取音频，标准化另存新副本。")
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.PlainText)
        layout.addWidget(self.info)
        buttons = QHBoxLayout()
        buttons.addStretch()
        box = QDialogButtonBox()
        self.close_btn = box.addButton("关闭", QDialogButtonBox.ActionRole)
        self.close_btn.clicked.connect(self._cancel_or_close)
        buttons.addWidget(box)
        layout.addLayout(buttons)
        self._inputs.insert(0, self.mode)
        self._mode_changed(0)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        screen = self.screen().availableGeometry()
        self.resize(min(self.width(), screen.width()), min(self.height(), screen.height()))
        center = page.mapToGlobal(page.rect().center())
        self.move(max(screen.left(), min(center.x() - self.width() // 2, screen.right() - self.width() + 1)),
                  max(screen.top(), min(center.y() - self.height() // 2, screen.bottom() - self.height() + 1)))

    @staticmethod
    def _combo():
        combo = QComboBox()
        combo.setMinimumWidth(160)
        combo.setMinimumContentsLength(8)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setFocusPolicy(Qt.StrongFocus)
        return combo

    def _table(self, layout, headers, records, minimums):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        sorter = table_sort.install(table, rows=records, skip_columns=())
        table_columns.configure_table_columns(table, minimums=minimums,
                                              stretch=tuple(range(len(headers))))
        layout.addWidget(table, 1)
        footer = QHBoxLayout()
        footer.addStretch()
        layout.addLayout(footer)
        self._inputs.append(table)
        return table, sorter, footer

    def _bpm_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        options = QHBoxLayout()
        self.quick = QCheckBox("快速检测（前 120 秒）")
        self.quick.setChecked(True)
        self.quick.toggled.connect(self._invalidate_bpm)
        options.addWidget(self.quick)
        options.addStretch()
        self.detect_btn = QPushButton("检测 BPM")
        self.detect_btn.setProperty("variant", "primary")
        self.detect_btn.clicked.connect(self._detect_bpm)
        options.addWidget(self.detect_btn)
        layout.addLayout(options)
        self.bpm_table, self._bpm_sorter, footer = self._table(
            layout, ["音频文件", "原 BPM", "检测 BPM", "状态"],
            self._bpm_records, {0: 160, 1: 80, 2: 90, 3: 140})
        self.bpm_table.itemSelectionChanged.connect(self._update_apply)
        self.empty_btn = QPushButton("选择空值")
        self.empty_btn.clicked.connect(self._select_empty)
        footer.insertWidget(0, self.empty_btn)
        self.apply_btn = QPushButton("填入 BPM 草稿")
        self.apply_btn.setProperty("variant", "primary")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply_bpm)
        footer.addWidget(self.apply_btn)
        note = QLabel("默认选择原 BPM 为空的成功结果；选中已有值的行才会替换。仅填入草稿，仍需保存标签。\n关闭快速检测后最多读取前 20 分钟；BPM 为估计值，请核对。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self._inputs.extend((self.quick, self.detect_btn, self.empty_btn))
        return panel

    def _wave_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        options = QHBoxLayout()
        options.setSpacing(8)
        options.addWidget(QLabel("音频文件"))
        self.wave_file = self._combo()
        for row in self.targets:
            self.wave_file.addItem(_filename(row["path"]), str(id(row)))
            self.wave_file.setItemData(self.wave_file.count() - 1, row["path"], Qt.ToolTipRole)
        if len(self.targets) > 12:
            self.wave_file.setEditable(True)
            self.wave_file.setInsertPolicy(QComboBox.NoInsert)
            self.wave_file.completer().setFilterMode(Qt.MatchContains)
        self.wave_file.currentIndexChanged.connect(self._invalidate_wave)
        self.wave_file.editTextChanged.connect(self._invalidate_wave)
        options.addWidget(self.wave_file, 1)
        self.wave_btn = QPushButton("生成波形")
        self.wave_btn.setProperty("variant", "primary")
        self.wave_btn.clicked.connect(self._waveform)
        options.addWidget(self.wave_btn)
        layout.addLayout(options)
        self.wave = _Waveform()
        layout.addWidget(self.wave, 1)
        self.wave_info = QLabel("波形只供查看，不播放或修改音频。")
        self.wave_info.setWordWrap(True)
        self.wave_info.setTextFormat(Qt.PlainText)
        layout.addWidget(self.wave_info)
        self._inputs.extend((self.wave_file, self.wave_btn))
        return panel

    def _normalize_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setHorizontalSpacing(8)
        self.target_lufs = QDoubleSpinBox()
        self.target_lufs.setRange(-30, -5)
        self.target_lufs.setDecimals(1)
        self.target_lufs.setSingleStep(0.5)
        self.target_lufs.setValue(-16)
        self.target_lufs.setSuffix(" LUFS")
        self.target_lufs.setFocusPolicy(Qt.StrongFocus)
        form.addRow("目标响度", self.target_lufs)
        folder = QHBoxLayout()
        folder.setSpacing(8)
        self.output_dir = QLineEdit()
        self.output_dir.setReadOnly(True)
        self.output_dir.setPlaceholderText("选择新副本的保存文件夹")
        folder.addWidget(self.output_dir, 1)
        self.output_btn = QPushButton("选择目录")
        self.output_btn.clicked.connect(self._pick_output)
        folder.addWidget(self.output_btn)
        form.addRow("输出目录", folder)
        layout.addLayout(form)
        self.normalize_table, self._normalize_sorter, footer = self._table(
            layout, ["音频文件", "输入 LUFS", "输出 LUFS", "结果"],
            self._normalize_records, {0: 160, 1: 90, 2: 90, 3: 170})
        self.normalize_btn = QPushButton("导出音频副本")
        self.normalize_btn.setProperty("variant", "primary")
        self.normalize_btn.clicked.connect(self._normalize)
        footer.addWidget(self.normalize_btn)
        note = QLabel("输出 FLAC · 24 位 · 48 kHz · 立体声新副本；已有目标会跳过，取消保留已完成的副本。\n副本不带原标签、歌词或封面；真峰值约束可能使实际 LUFS 偏离目标。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self._inputs.extend((self.target_lufs, self.output_dir, self.output_btn, self.normalize_btn))
        return panel

    def _mode_changed(self, index):
        self.stack.setCurrentIndex(index)
        if hasattr(self, "info"):
            if self._active_mode is not None:
                self._mode_status[self._active_mode] = self.info.text()
            default = ("先检测 BPM，再选中结果填入草稿。",
                       "选择一个文件生成只读波形。",
                       "选择输出目录后导出新副本，源文件保留。")[index]
            self.info.setText(self._mode_status.get(index, default))
        self._active_mode = index
        for button in (self.detect_btn, self.wave_btn, self.normalize_btn, self.apply_btn):
            button.setDefault(False)
        (self.detect_btn, self.wave_btn, self.normalize_btn)[index].setDefault(True)

    def _capture(self):
        live = {id(row): row for row in self.page._rows}
        if any(live.get(id(row)) is not row for row in self.targets):
            raise AudioToolsError("changed")
        return [{"id": str(id(row)), "path": row["path"],
                 "bpm": str(row["tags"].get("bpm", ""))} for row in self.targets]

    @staticmethod
    def _signature(targets):
        return tuple(sorted((row["id"], row["path"], row["bpm"]) for row in targets))

    def _invalidate_bpm(self, *_args):
        self._bpm_preview = self._bpm_before = None
        self._bpm_records.clear()
        if hasattr(self, "bpm_table"):
            self.bpm_table.setRowCount(0)
            self.apply_btn.setEnabled(False)

    def _invalidate_wave(self, *_args):
        if hasattr(self, "wave"):
            self.wave.set_data()
            self.wave_info.setText("文件选择已变化，请重新生成波形。")
        combo = self.wave_file
        valid = combo.currentIndex() >= 0 and combo.currentText() == combo.itemText(combo.currentIndex())
        self.wave_btn.setEnabled(bool(valid and not self._running))
        combo.setToolTip(combo.currentData(Qt.ToolTipRole) or "")

    def _busy(self, busy):
        self._running = busy
        for widget in self._inputs:
            widget.setEnabled(not busy)
        self.close_btn.setEnabled(True)
        self.close_btn.setText("取消操作" if busy else "关闭")
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0)
            self.apply_btn.setEnabled(False)
        else:
            self._update_apply()
            self._invalidate_wave_button()

    def _invalidate_wave_button(self):
        combo = self.wave_file
        valid = combo.currentIndex() >= 0 and combo.currentText() == combo.itemText(combo.currentIndex())
        self.wave_btn.setEnabled(bool(valid and not self._running))

    def _start(self, work, done):
        if self._running or self._closed:
            return
        self._cancel = threading.Event()
        cancel = self._cancel
        self._busy(True)
        def check():
            if cancel.is_set():
                raise InterruptedError()
        def progress(value, total):
            def update():
                if not self._closed and self._cancel is cancel and not cancel.is_set():
                    self.progress.setRange(0, total if total > 0 else 0)
                    if total > 0:
                        self.progress.setValue(value)
            post_to_main(update)
        def job():
            try:
                return work(check, progress), ""
            except InterruptedError:
                return None, "cancelled"
            except AudioToolsError as exc:
                return None, exc.reason
            except Exception:
                return None, "unavailable"
            finally:
                if self._closed:
                    self._session.close()
        def completed(result, error):
            self._running = False
            if self._closed:
                self._release()
                return
            self._busy(False)
            value, reason = result if not error and result else (None, "unavailable")
            if reason:
                self._error(reason)
                return
            try:
                done(value, cancel.is_set())
            except AudioToolsError as exc:
                self._error(exc.reason)
        try:
            started = run_bg(job, completed, owner=self.page)
        except Exception:
            started = None
        if started is None:
            cancel.set()
            self._busy(False)
            self.info.setText("任务无法开始，请重试或重新打开窗口。")

    def _error(self, reason):
        self._bpm_preview = self._bpm_before = None
        self._update_apply()
        messages = {
            "cancelled": "已取消；草稿未回填。已导出的副本请查看结果。",
            "changed": "文件或 BPM 草稿已变化，请重新检测。",
            "limit": "文件数量、时长或大小超限，请缩小范围。",
            "timeout": "处理超时，请缩小范围后重试。",
            "input": "请选择支持的本机普通音频文件和输出目录。",
            "dependency": "所需音频组件不可用，请在全局设置中检查依赖。",
            "cleanup": "音频组件未完成收尾，当前程序已停止音频处理；请先核对已导出的副本。",
            "decode": "无法读取此音频，请检查文件是否完整。",
            "unsupported": "此音频格式暂不支持。",
            "unavailable": "无法完成音频处理，请检查文件及音频组件后重试。",
        }
        self.info.setText(messages.get(reason, messages["unavailable"]))

    @staticmethod
    def _reason(reason):
        return {
            "input": "文件或目录不可用", "changed": "文件已变化",
            "limit": "文件、时长或批量大小超限", "timeout": "处理超时",
            "dependency": "音频组件不可用", "decode": "音频读取失败",
            "unsupported": "暂不支持此格式", "cleanup": "组件收尾未完成",
            "exists": "目标文件已存在", "silent": "静音或响度无法测量",
            "no_rhythm": "未检测到稳定节拍", "cancelled": "已取消",
            "unavailable": "音频处理不可用",
        }.get(reason, "")

    def _detect_bpm(self):
        if self._running:
            return
        self._invalidate_bpm()
        try:
            targets = self._capture()
        except AudioToolsError as exc:
            self._error(exc.reason)
            return
        before, quick = self._signature(targets), self.quick.isChecked()
        self.info.setText("正在检测本地 BPM…")
        def work(check, progress):
            return self._session.detect_bpm(targets, quick=quick, check=check, progress=progress)
        def done(result, cancelled):
            if cancelled:
                self._error("cancelled")
                return
            if self._signature(self._capture()) != before:
                raise AudioToolsError("changed")
            self._bpm_before, self._bpm_preview = before, result["preview"]
            originals = {row["id"]: row["bpm"] for row in targets}
            self._bpm_records[:] = [dict(row, original=originals[row["id"]]) for row in result["rows"]]
            self._render_bpm()
            self._select_empty()
            self.info.setText("检测完成；默认跳过已有 BPM，选中结果后填入草稿。")
        self._start(work, done)

    @staticmethod
    def _put(table, index, values, identifier, tooltip=""):
        for column, value in enumerate(values):
            item = QTableWidgetItem(str(value))
            item.setData(Qt.UserRole, identifier)
            item.setToolTip(tooltip if column == len(values) - 1 and tooltip else str(value))
            table.setItem(index, column, item)

    def _render_bpm(self):
        self.bpm_table.blockSignals(True)
        self.bpm_table.setRowCount(len(self._bpm_records))
        labels = {"ok": "检测成功", "unknown": "无法估计", "failed": "检测失败"}
        for index, row in enumerate(self._bpm_records):
            seconds = float(row.get("sample_seconds") or 0)
            status = labels.get(row["status"], "检测失败")
            reason = self._reason(row.get("reason"))
            tooltip = f"{status}；分析 {seconds:g} 秒" + (f"；{reason}" if reason else "")
            self._put(self.bpm_table, index, (row["filename"], row["original"], row["bpm"], status),
                      row["id"], tooltip)
        self._bpm_sorter.reapply()
        self.bpm_table.blockSignals(False)

    def _selected_ids(self):
        success = {row["id"] for row in self._bpm_records if row["status"] == "ok"}
        return [self.bpm_table.item(index.row(), 0).data(Qt.UserRole)
                for index in self.bpm_table.selectionModel().selectedRows()
                if self.bpm_table.item(index.row(), 0).data(Qt.UserRole) in success]

    def _select_empty(self):
        self.bpm_table.clearSelection()
        eligible = {row["id"] for row in self._bpm_records
                    if row["status"] == "ok" and not row["original"].strip()}
        selection = self.bpm_table.selectionModel()
        for index in range(self.bpm_table.rowCount()):
            if self.bpm_table.item(index, 0).data(Qt.UserRole) in eligible:
                selection.select(self.bpm_table.model().index(index, 0),
                                 QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self._update_apply()

    def _update_apply(self):
        if not hasattr(self, "apply_btn"):
            return
        count = len(self._selected_ids())
        self.apply_btn.setText(f"填入 BPM 草稿（{count}）" if count else "填入 BPM 草稿")
        self.apply_btn.setEnabled(bool(count and self._bpm_preview and not self._running))

    def _apply_bpm(self):
        ids = self._selected_ids()
        if self._running or not self._bpm_preview or not ids:
            return
        try:
            targets = self._capture()
            if self._signature(targets) != self._bpm_before:
                raise AudioToolsError("changed")
        except AudioToolsError as exc:
            self._error(exc.reason)
            return
        before, preview = self._bpm_before, self._bpm_preview
        self.info.setText("正在核对 BPM 结果…")
        def work(check, _progress):
            return self._session.bpm_updates(preview, ids=ids, targets=targets, check=check)
        def done(result, cancelled):
            if cancelled:
                self._error("cancelled")
                return
            if self._signature(self._capture()) != before:
                raise AudioToolsError("changed")
            live = {str(id(row)): row for row in self.targets}
            staged = [(live[update["id"]], dict(live[update["id"]]["tags"], bpm=update["bpm"]))
                      for update in result["updates"]]
            for row, tags in staged:
                row["tags"] = tags
                row["dirty"] = True
            self._bpm_preview = self._bpm_before = None
            self._update_apply()
            self.info.setText(f"已填入 {len(staged)} 个文件的 BPM 草稿，仍需保存标签。")
            self.applied.emit(len(staged))
        self._start(work, done)

    def _waveform(self):
        combo = self.wave_file
        if self._running or combo.currentIndex() < 0 or combo.currentText() != combo.itemText(combo.currentIndex()):
            return
        try:
            targets = self._capture()
            target = next(row for row in targets if row["id"] == combo.currentData())
        except (AudioToolsError, StopIteration):
            self._error("changed")
            return
        self.wave.set_data()
        self.info.setText("正在读取波形…")
        def work(check, progress):
            return self._session.waveform(target, check=check, progress=progress)
        def done(result, cancelled):
            if cancelled:
                self._error("cancelled")
                return
            if not any(row["id"] == target["id"] and row["path"] == target["path"] for row in self._capture()):
                raise AudioToolsError("changed")
            self.wave.set_data(result)
            duration = float(result.get("duration") or 0)
            sample = float(result.get("sample_seconds") or 0)
            scope = f"仅显示前 {sample:g} 秒" if result.get("truncated") else "完整波形"
            self.wave_info.setText(f"{_filename(target['path'])} · 总时长 {duration:g} 秒 · {scope}；只读预览。")
            self.info.setText("波形已生成。")
        self._start(work, done)

    def _pick_output(self):
        folder = QFileDialog.getExistingDirectory(self, "选择音频副本输出目录", self.output_dir.text())
        if folder:
            self.output_dir.setText(folder)
            self.output_dir.setToolTip(folder)
            self.output_dir.setCursorPosition(len(folder))

    def _normalize(self):
        if self._running:
            return
        folder = self.output_dir.text().strip()
        if not folder:
            self.info.setText("请先选择输出目录。")
            return
        try:
            targets = self._capture()
        except AudioToolsError as exc:
            self._error(exc.reason)
            return
        target_lufs = self.target_lufs.value()
        self._normalize_records.clear()
        self.normalize_table.setRowCount(0)
        self.info.setText("正在导出响度标准化副本；取消会保留已完成的副本。")
        def work(check, progress):
            return self._session.normalize(targets, output_dir=folder, target_lufs=target_lufs, check=check, progress=progress)
        def done(result, cancelled):
            self._normalize_records[:] = result["rows"]
            self.normalize_table.setRowCount(len(self._normalize_records))
            labels = {"ok": "已导出", "skipped": "已跳过", "failed": "导出失败"}
            for index, row in enumerate(self._normalize_records):
                status = labels.get(row["status"], "未完成")
                if row.get("output") and row["status"] != "ok":
                    status = "已生成 · 收尾异常"
                reason = self._reason(row.get("reason"))
                if reason:
                    status += f" · {reason}"
                self._put(self.normalize_table, index, (row["filename"],
                    self._lufs(row.get("input_lufs")), self._lufs(row.get("output_lufs")), status),
                    row["id"], (row["output"] + "\n" + status) if row.get("output") else status)
            self._normalize_sorter.reapply()
            exported = sum(bool(row.get("output")) for row in self._normalize_records)
            failed = sum(row["status"] == "failed" for row in self._normalize_records)
            skipped = sum(row["status"] == "skipped" for row in self._normalize_records)
            pending = max(0, len(targets) - len(self._normalize_records))
            abnormal = sum(bool(row.get("output")) and row["status"] != "ok"
                           for row in self._normalize_records)
            stopped = result.get("stopped_reason")
            prefix = ("处理已停止" if stopped else ("已取消" if cancelled or result.get("cancelled")
                      else ("处理已停止" if pending else "处理完成")))
            message = f"{prefix}：导出 {exported}，跳过 {skipped}，失败 {failed}，未处理 {pending}；已完成副本保留，源文件未改。"
            if stopped:
                message += f" 停止原因：{self._reason(stopped) or self._reason('unavailable')}。"
            if abnormal:
                message += f" 其中 {abnormal} 个副本已生成但收尾异常，请先核对；当前程序已停止音频处理。"
            self.info.setText(message)
        self._start(work, done)

    @staticmethod
    def _lufs(value):
        if value is None:
            return "—"
        try:
            return f"{float(value):.1f}"
        except (TypeError, ValueError):
            return "—"

    def _cancel_or_close(self):
        if self._running:
            self._cancel.set()
            self.close_btn.setEnabled(False)
            self.info.setText("正在取消；已完成的音频副本会保留。")
        else:
            self.reject()

    def _finish(self, *_args):
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        if not self._running:
            self._release()

    def _release(self):
        if self._released:
            return
        self._released = True
        self._session.close()
        self.targets = ()
        self._bpm_records.clear()
        self._normalize_records.clear()
        self._bpm_preview = self._bpm_before = None
        if getattr(self.page, "_audio_tools_dialog", None) is self:
            self.page._audio_tools_dialog = None
        self.deleteLater()

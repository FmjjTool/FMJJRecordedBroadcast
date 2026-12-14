# -*- coding: utf-8 -*-
"""视频弹幕合成的非模态入口；媒体处理复用既有引擎。"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QSpinBox,
    QVBoxLayout, QWidget,
)


class DanmakuRenderDialog(QDialog):
    progress_changed = Signal(int, int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("视频弹幕渲染")
        self.setProperty("windowSurface", True)
        self.setModal(False)
        self.resize(720, 560)
        self.setMinimumSize(420, 300)
        self._thread = None
        self._cancel = threading.Event()
        self._result = None
        self._serial = 0
        self._close_when_done = False
        self._pairs = []
        self._auto_output = ""
        self._scanning = False
        self.progress_changed.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._poll = QTimer(self)
        self._poll.setInterval(100)
        self._poll.timeout.connect(self._check_done)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(8)
        self._inputs = []
        self.folder = self._folder_row(form, "来源文件夹", "选文件夹即可自动匹配视频与弹幕")
        self.video = self._file_row(form, "视频文件 *", "选择 TS、FLV 或 MP4 视频", self._pick_video)
        self.danmaku = self._file_row(form, "弹幕文件 *", "选择 JSONL、JSON 或回放 ZIP", self._pick_danmaku)
        self.pair = QComboBox()
        self.pair.setToolTip("从文件夹里找到的视频（← 后面是自动匹配到的弹幕文件）")
        self.pair.currentIndexChanged.connect(self._on_pair_changed)
        self.pair_row = QWidget()
        pair_layout = QHBoxLayout(self.pair_row)
        pair_layout.setContentsMargins(0, 0, 0, 0)
        pair_layout.addWidget(self.pair, 1)
        form.addRow("匹配结果", self.pair_row)
        self.pair_row.setVisible(False)
        self.output = self._file_row(form, "输出文件 *", "选择新 MP4 文件，不覆盖已有文件", self._pick_output)
        self.mode = QComboBox()
        self.mode.addItems(["自动选择弹幕密集片段", "从指定时间开始"])
        self.mode.currentIndexChanged.connect(self._sync_mode)
        form.addRow("选段方式", self.mode)
        self.start = QSpinBox()
        self.start.setRange(0, 604800)
        self.start.setSuffix(" 秒")
        self.start.setEnabled(False)
        form.addRow("开始位置", self.start)
        self.duration = QSpinBox()
        self.duration.setRange(1, 7200)
        self.duration.setValue(60)
        self.duration.setSuffix(" 秒")
        form.addRow("片段时长", self.duration)
        layout.addLayout(form)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status = QLabel("选一个文件夹即可自动匹配视频与弹幕；默认自动选择 60 秒片段。")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        layout.addStretch(1)
        buttons = QDialogButtonBox()
        buttons.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        close = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_cancel = buttons.addButton("取消渲染", QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_cancel.setEnabled(False)
        self.btn_run = buttons.addButton("开始渲染", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_run.setProperty("variant", "primary")
        close.clicked.connect(self.reject)
        self.btn_cancel.clicked.connect(self._request_cancel)
        self.btn_run.clicked.connect(self._run)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(buttons)
        layout.addLayout(button_row)
        screen = self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            self.resize(min(760, area.width()), min(560, area.height()))

    def _file_row(self, form, label, placeholder, slot):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText(placeholder)
        button = QPushButton("选择文件")
        button.clicked.connect(slot)
        layout.addWidget(edit, 1)
        layout.addWidget(button)
        form.addRow(label, row)
        self._inputs.append(button)
        return edit

    def _folder_row(self, form, label, placeholder):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText(placeholder)
        button = QPushButton("选择文件夹")
        button.setToolTip("选定录制所在文件夹后自动匹配视频与弹幕文件")
        button.clicked.connect(self._pick_folder)
        layout.addWidget(edit, 1)
        layout.addWidget(button)
        form.addRow(label, row)
        self._inputs.append(button)
        return edit

    @staticmethod
    def _set_path(edit, value):
        if value:
            edit.setText(value)
            edit.setToolTip(value)

    @staticmethod
    def _danmaku_dirs():
        """本软件自己的弹幕导出目录（回放包 / 实时记录），用于跨目录匹配。"""
        from toolbox.config_manager import get_export_subdir_path
        try:
            base = get_export_subdir_path("danmaku")
        except Exception:
            return []
        return [base, base / "实时记录"]

    def _pick_folder(self):
        if self._scanning:
            return
        folder = QFileDialog.getExistingDirectory(self, "选择录制文件夹", "")
        if not folder:
            return
        self._set_path(self.folder, folder)
        self._scanning = True
        self.status.setText("正在扫描文件夹并匹配弹幕…")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            from toolbox.danmaku_render import match_folder
            pairs = match_folder(folder, extra_dirs=self._danmaku_dirs())
        except Exception:
            pairs = []
        finally:
            QApplication.restoreOverrideCursor()
            self._scanning = False
        if not pairs:
            self.pair_row.setVisible(False)
            self._pairs = []
            self.status.setText(
                "这个文件夹里没有找到录制视频（.ts / .flv / .mp4），请换一个文件夹或手动选择文件。")
            return
        self._apply_pairs(pairs, folder)

    def _apply_pairs(self, pairs, folder):
        self._pairs = [p for p in pairs if isinstance(p, dict) and p.get("video")]
        if not self._pairs:
            self.pair_row.setVisible(False)
            return
        self.pair.blockSignals(True)
        self.pair.clear()
        for item in self._pairs:
            self.pair.addItem(item.get("label") or os.path.basename(item["video"]))
        self.pair.setCurrentIndex(0)
        self.pair.blockSignals(False)
        self.pair_row.setVisible(len(self._pairs) > 1)
        self._apply_pair(self._pairs[0])
        missing = sum(1 for p in self._pairs if not p.get("danmaku"))
        text = f"已从文件夹匹配 {len(self._pairs)} 个视频"
        if missing == len(self._pairs):
            text += "，但没有找到对应的弹幕文件，请手动选择弹幕。"
        elif missing:
            text += f"，其中 {missing} 个没匹配到弹幕，可在上方「匹配结果」里切换或手动选择。"
        else:
            text += "，已自动填好弹幕文件。"
        self.status.setText(text)

    def _on_pair_changed(self, index):
        if 0 <= index < len(self._pairs):
            self._apply_pair(self._pairs[index])

    def _apply_pair(self, item):
        self._set_path(self.video, item.get("video") or "")
        self._set_path(self.danmaku, item.get("danmaku") or "")
        if not item.get("danmaku"):
            self.danmaku.clear()
            self.danmaku.setToolTip("")
        self._fill_output(self.video.text())

    def _fill_output(self, video):
        """视频变化时给出默认输出名；用户自己改过的输出名不覆盖。"""
        current = self.output.text().strip()
        if current and os.path.normcase(current) != os.path.normcase(self._auto_output):
            return
        if not video:
            return
        auto = str(Path(video).with_name(Path(video).stem + "_弹幕.mp4"))
        self._auto_output = auto
        self._set_path(self.output, auto)

    def _pick_video(self):
        value, _ = QFileDialog.getOpenFileName(self, "选择视频", "", "视频 (*.ts *.flv *.mp4)")
        if not value:
            return
        self._set_path(self.video, value)
        self.pair_row.setVisible(False)
        self._fill_output(value)

    def _pick_danmaku(self):
        start_dir = os.path.dirname(self.video.text().strip()) or ""
        value, _ = QFileDialog.getOpenFileName(
            self, "选择弹幕", start_dir, "弹幕 (*.jsonl *.json *.zip *.txt)")
        self._set_path(self.danmaku, value)

    def _pick_output(self):
        value, _ = QFileDialog.getSaveFileName(
            self, "选择新输出文件", self.output.text(), "MP4 视频 (*.mp4)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if value:
            self._auto_output = ""
            self._set_path(self.output, value)

    def _sync_mode(self):
        self.start.setEnabled(self._thread is None and self.mode.currentIndex() == 1)

    def _set_busy(self, busy):
        for button in self._inputs:
            button.setEnabled(not busy)
        self.pair.setEnabled(not busy)
        self.mode.setEnabled(not busy)
        self.duration.setEnabled(not busy)
        self.start.setEnabled(not busy and self.mode.currentIndex() == 1)
        self.btn_run.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy and not self._cancel.is_set())

    def _run(self):
        if self._thread is not None:
            return
        video, danmaku, output = (edit.text().strip() for edit in (self.video, self.danmaku, self.output))
        if not all((video, danmaku, output)):
            self.status.setText("请先选择视频、弹幕和输出文件。")
            return
        start = None if self.mode.currentIndex() == 0 else self.start.value() * 1000
        duration = self.duration.value() * 1000
        self._serial += 1
        serial = self._serial
        self._cancel.clear()
        self._result = None
        self._close_when_done = False
        self.progress.setRange(0, 0)
        self.status.setText("正在准备头像与弹幕数据，随后开始渲染。")

        def work():
            try:
                from toolbox.danmaku_render import prefetch_avatars, render
                # 榜单头像在渲染前预取到本地缓存；渲染阶段只读本地文件
                prefetch_avatars(danmaku, cancel=self._cancel)
                result = render(video, danmaku, output, start_ms=start, duration_ms=duration,
                                on_progress=lambda current, total: self.progress_changed.emit(serial, current, total),
                                cancel=self._cancel)
                self._result = (isinstance(result, dict) and result.get("ok") is True
                                and isinstance(result.get("out"), str)
                                and os.path.normcase(os.path.abspath(result["out"]))
                                == os.path.normcase(os.path.abspath(output)))
            except Exception:
                self._result = False

        self._thread = threading.Thread(target=work, name="danmaku-render", daemon=True)
        self._set_busy(True)
        try:
            self._thread.start()
        except Exception:
            self._thread = None
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self._set_busy(False)
            self.status.setText("未能启动渲染，请稍后重试。")
            return
        self._poll.start()

    def _on_progress(self, serial, current, total):
        if serial != self._serial or self._thread is None or self._cancel.is_set():
            return
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(99, max(0, current * 100 // total)))
            self.status.setText("正在渲染视频弹幕。")

    def _check_done(self):
        if self._thread is None or self._thread.is_alive():
            return
        self._thread.join()
        self._thread = None
        self._poll.stop()
        success = self._result is True
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if success else 0)
        self._set_busy(False)
        if success:
            self.status.setText("已完成，成片保存至：\n" + self.output.text())
        elif self._cancel.is_set():
            self.status.setText("渲染已结束，未确认生成成片。可调整选项后重试。")
        else:
            self.status.setText("渲染未完成，请检查输入文件、输出位置与 FFmpeg 后重试。")
        if self._close_when_done:
            super().reject()

    def _request_cancel(self):
        if self._thread is not None:
            self._cancel.set()
            self.btn_cancel.setEnabled(False)
            self.status.setText("正在取消，等待渲染结束后释放窗口。")

    def reject(self):
        if self._thread is not None:
            self._close_when_done = True
            self._request_cancel()
            return
        super().reject()

    def prepare_shutdown(self):
        """关闭宿主前先撤销，保留窗口直到工作线程实际结束。"""
        if self._thread is not None:
            self._request_cancel()
            return False
        return True

    def closeEvent(self, event):
        if self._thread is not None:
            self.reject()
            event.ignore()
            return
        super().closeEvent(event)

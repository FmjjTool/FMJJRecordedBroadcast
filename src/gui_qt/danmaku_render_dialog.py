# -*- coding: utf-8 -*-
"""视频弹幕合成的非模态入口；媒体处理复用既有引擎。"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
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
        self.resize(720, 520)
        self.setMinimumSize(420, 300)
        self._thread = None
        self._cancel = threading.Event()
        self._result = None
        self._serial = 0
        self._close_when_done = False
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
        self.video = self._file_row(form, "视频文件 *", "选择 TS、FLV 或 MP4 视频", self._pick_video)
        self.danmaku = self._file_row(form, "弹幕文件 *", "选择 JSONL、JSON 或回放 ZIP", self._pick_danmaku)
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
        self.status = QLabel("选择视频、弹幕和输出位置后开始；默认自动选择 60 秒片段。")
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
            self.resize(min(720, area.width()), min(520, area.height()))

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

    @staticmethod
    def _set_path(edit, value):
        if value:
            edit.setText(value)
            edit.setToolTip(value)

    def _pick_video(self):
        value, _ = QFileDialog.getOpenFileName(self, "选择视频", "", "视频 (*.ts *.flv *.mp4)")
        self._set_path(self.video, value)
        if value and not self.output.text():
            self._set_path(self.output, str(Path(value).with_name(Path(value).stem + "_弹幕.mp4")))

    def _pick_danmaku(self):
        value, _ = QFileDialog.getOpenFileName(self, "选择弹幕", "", "弹幕 (*.jsonl *.json *.zip *.txt)")
        self._set_path(self.danmaku, value)

    def _pick_output(self):
        value, _ = QFileDialog.getSaveFileName(
            self, "选择新输出文件", self.output.text(), "MP4 视频 (*.mp4)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        self._set_path(self.output, value)

    def _sync_mode(self):
        self.start.setEnabled(self._thread is None and self.mode.currentIndex() == 1)

    def _set_busy(self, busy):
        for button in self._inputs:
            button.setEnabled(not busy)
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
        self.status.setText("正在读取视频和弹幕，准备渲染。")

        def work():
            try:
                from toolbox.danmaku_render import render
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

"""L2 share export task: selection is supplied by the page, work stays in L3."""
from __future__ import annotations

from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from gui_qt.common import run_bg


class ItemShareJob(QObject):
    progress_changed = Signal(int, object)

    def __init__(self, owner, layout, set_busy):
        super().__init__(owner)
        self.owner = owner
        self.set_busy = set_busy
        self.running = False
        self._choosing = False
        self._serial = 0
        self._cancel = Event()
        self._requests = ()
        self._directory = ""
        self.last_receipt = None
        self.panel = QWidget(owner)
        body = QVBoxLayout(self.panel)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        row = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        row.addWidget(self.status, 1)
        self.open_btn = QPushButton("打开分享目录")
        self.open_btn.clicked.connect(self._open_directory)
        self.open_btn.setEnabled(False)
        row.addWidget(self.open_btn)
        self.retry_btn = QPushButton("重试")
        self.retry_btn.clicked.connect(lambda: self.start(self._requests))
        self.retry_btn.hide()
        row.addWidget(self.retry_btn)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.clicked.connect(self.cancel)
        self.stop_btn.hide()
        row.addWidget(self.stop_btn)
        body.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        body.addWidget(self.progress)
        layout.addWidget(self.panel)
        self.panel.hide()
        self.progress_changed.connect(self._progress, Qt.QueuedConnection)

    def _alive(self):
        return isValid(self.owner) and not self.owner._disposed

    def start(self, requests):
        if self.running or self._choosing or not requests or not self._alive():
            return
        from toolbox.item_share import ShareError, prepare_share_requests
        try:
            requests = prepare_share_requests(requests)
        except ShareError as exc:
            self.owner.app.toast(str(exc), "warning")
            return
        # The directory picker is the only modal step; rendering runs in the
        # normal background lease and never opens a blocking progress dialog.
        self._choosing = True
        try:
            directory = QFileDialog.getExistingDirectory(
                self.owner, "选择分享图保存目录", self._directory)
        finally:
            self._choosing = False
        if not directory or not self._alive():
            return
        self._requests = tuple(requests)
        self._directory = directory
        self.running = True
        self._cancel = Event()
        cancel = self._cancel
        self._serial += 1
        serial = self._serial
        self.last_receipt = None
        self.panel.show()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.status.setText("生成分享图：仅使用已取得的资料与本地图")
        self.stop_btn.show()
        self.stop_btn.setEnabled(True)
        self.open_btn.setEnabled(False)
        self.retry_btn.hide()
        self.set_busy(True)
        requests = self._requests

        def work():
            from toolbox.item_share import export_share_cards
            return export_share_cards(requests, directory,
                is_cancelled=cancel.is_set,
                on_progress=lambda value: self.progress_changed.emit(serial, value))

        def done(receipt, error):
            self.running = False
            self.stop_btn.hide()
            self.set_busy(False)
            self.progress.setRange(0, max(1, len(requests)))
            self.progress.setValue(receipt.completed if receipt is not None else 0)
            if error or receipt is None:
                self.status.setText("分享图未能生成：运行环境未通过检查，请检查后重试")
                self.retry_btn.show()
                return
            self.last_receipt = receipt
            self.progress.setMaximum(max(1, receipt.requested))
            self.open_btn.setEnabled(bool(receipt.paths))
            self.open_btn.setToolTip(directory)
            state = "已取消" if receipt.cancelled else "分享图生成失败" if receipt.error else "已完成"
            message = f"{state}（完成 {receipt.completed}/{receipt.requested} 件 · {len(receipt.paths)} 张）"
            if receipt.error:
                message += "；" + receipt.error
            if receipt.requires_check:
                message += "；请先核对保存目录中的已生成文件，不自动重试"
            if receipt.warnings:
                message += f"；{len(receipt.warnings)} 件使用缺图占位"
            if receipt.paths:
                message += "；保存到「" + Path(directory).name + "」，可打开分享目录"
            self.status.setText(message)
            self.retry_btn.setVisible(bool(receipt.error) and not receipt.requires_check)

        try:
            run_bg(work, done, owner=self.owner)
        except Exception:
            done(None, True)

    def _progress(self, serial, value):
        if not self._alive() or not self.running or serial != self._serial:
            return
        completed, total = value.get("completed", 0), value.get("total", 1)
        if completed:
            self.progress.setRange(0, max(1, total))
            self.progress.setValue(completed)
        self.status.setText(value.get("message", "生成分享图"))

    def cancel(self):
        if self.running:
            self._cancel.set()
            self.stop_btn.setEnabled(False)
            self.status.setText("停止分享：等待当前安全步骤结束，已生成图片保留")

    def _open_directory(self):
        if self._directory and self.last_receipt and self.last_receipt.paths:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._directory))

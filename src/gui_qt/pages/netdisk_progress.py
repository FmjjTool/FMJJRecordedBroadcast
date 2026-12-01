"""网络库双层传输进度；只渲染用例事件，不持有传输业务状态。"""

from __future__ import annotations

import time

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QGridLayout, QLabel, QProgressBar, QSizePolicy, QWidget,
)

from gui_qt.toolbox_common import ElidedLabel
from toolbox.quark.download import human_size


class NetdiskProgress(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(6)
        layout.setColumnStretch(1, 1)
        self.total_bar = QProgressBar()
        self.file_bar = QProgressBar()
        for row, (title, bar) in enumerate((("总文件", self.total_bar),
                                           ("单文件", self.file_bar))):
            label = QLabel(title)
            label.setProperty("role", "caption")
            layout.addWidget(label, row, 0)
            bar.setRange(0, 100)
            bar.setFixedHeight(24)
            bar.setMinimumWidth(100)
            bar.setTextVisible(True)
            layout.addWidget(bar, row, 1, 1, 2 if row == 0 else 1)
        self.total_bar.setToolTip("整批已处理文件 / 总文件数（含已跳过和失败的文件）")
        self.file_bar.setToolTip("当前文件已传输字节 / 文件大小")
        self.metrics = QLabel()
        self.metrics.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.metrics.setProperty("role", "caption")
        layout.addWidget(self.metrics, 1, 2)
        self.status = ElidedLabel("空闲", role="caption")
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.status, 2, 0, 1, 3)
        self.total_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._last_update = 0.0
        self._bytes_text = ""
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._refresh_speed)
        self.reset(active=False)

    def reset(self, active=True):
        self.total_bar.setRange(0, 0 if active else 100)
        self.total_bar.setValue(0)
        self.total_bar.setFormat("等待文件清单" if active else "0 / 0")
        self.file_bar.setRange(0, 100)
        self.file_bar.setValue(0)
        self.file_bar.setFormat("%p%")
        self._bytes_text = "0 B / —"
        self.metrics.setText(self._bytes_text + " · 0 B/s")
        self.status.setText("准备中…" if active else "空闲")
        self._last_update = time.monotonic()
        if active:
            self._timer.start()
        else:
            self._timer.stop()

    def set_total(self, processed: int, total: int):
        total = max(0, int(total))
        processed = max(0, min(total, int(processed)))
        self.total_bar.setRange(0, 100)
        self.total_bar.setValue(int(processed * 100 / total) if total else 0)
        self.total_bar.setFormat(f"{processed} / {total} · %p%" if total else "0 / 0")

    def set_file(self, done: int, total: int, speed: float = 0.0):
        done, total = max(0, int(done)), max(0, int(total))
        self.file_bar.setRange(0, 100 if total else 0)
        self.file_bar.setValue(min(100, int(done * 100 / total)) if total else 0)
        self.file_bar.setFormat("%p%")
        self._bytes_text = f"{human_size(done)} / {human_size(total) if total else '未知'}"
        self.metrics.setText(f"{self._bytes_text} · {human_size(max(0.0, speed))}/s")
        self._last_update = time.monotonic()

    def set_stage(self, text: str, *, busy=True):
        self.status.setText(text)
        self.file_bar.setRange(0, 0 if busy else 100)
        self.file_bar.setValue(0)
        self._bytes_text = "—"
        self.metrics.setText("— · 0 B/s")

    def settle_file(self, text: str):
        if self.file_bar.maximum() == 0:
            self.file_bar.setRange(0, 100)
            self.file_bar.setValue(0)
        self.metrics.setText(self._bytes_text + " · 0 B/s")
        self.status.setText(text)

    def finish(self, text: str):
        self._timer.stop()
        if self.total_bar.maximum() == 0:
            self.total_bar.setRange(0, 100)
            self.total_bar.setValue(0)
        self.settle_file(text)

    def _refresh_speed(self):
        if time.monotonic() - self._last_update >= 2.5:
            self.metrics.setText(self._bytes_text + " · 0 B/s")

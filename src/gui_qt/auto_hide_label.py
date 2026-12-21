"""自动隐藏空文本的 QLabel，避免空状态行在卡片或表格下方占位。"""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel


class AutoHideLabel(QLabel):
    """文本为空时自动隐藏，有内容时恢复显示；供状态/结果提示行复用。"""

    visibilityChanged = Signal(bool)

    def __init__(self, text: str = "", parent=None):
        super().__init__("", parent)
        self._auto_visible = False
        if text:
            super().setText(text)
            self._auto_visible = True
            super().setVisible(True)
        else:
            super().setVisible(False)

    def setText(self, text):  # noqa: N802 - 与 Qt 接口保持一致
        text = "" if text is None else str(text)
        super().setText(text)
        self._sync_visibility(bool(text))

    def clear(self):  # noqa: N802 - 与 Qt 接口保持一致
        super().clear()
        self._sync_visibility(False)

    def _sync_visibility(self, visible: bool) -> None:
        if visible == self._auto_visible:
            return
        self._auto_visible = visible
        self.setVisible(visible)
        self.visibilityChanged.emit(visible)
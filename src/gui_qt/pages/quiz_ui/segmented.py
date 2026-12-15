"""分段选择器：一排可切换的胶囊按钮（底层仍用 QComboBox 保存值以兼容旧逻辑）"""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QWidget, QHBoxLayout, QPushButton, QButtonGroup,
                             QSizePolicy)


class SegmentedControl(QWidget):
    changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Segmented")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(3, 3, 3, 3)
        self._layout.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons = {}

    def add_option(self, text: str, tooltip: str = None):
        btn = QPushButton(text)
        btn.setCheckable(True)
        btn.setProperty("segment", True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        btn.setMinimumHeight(30)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(lambda _checked=False, t=text: self._on_clicked(t))
        self._group.addButton(btn)
        self._layout.addWidget(btn, 1)
        self._buttons[text] = btn
        return btn

    def set_current_text(self, text: str):
        """只同步选中态，不发出 changed 信号（避免与 QComboBox 互相触发）"""
        btn = self._buttons.get(text)
        if btn is None:
            return
        if not btn.isChecked():
            btn.setChecked(True)

    def current_text(self) -> str:
        for text, btn in self._buttons.items():
            if btn.isChecked():
                return text
        return ""

    def _on_clicked(self, text: str):
        if self.current_text() != text:
            self.set_current_text(text)
        self.changed.emit(text)

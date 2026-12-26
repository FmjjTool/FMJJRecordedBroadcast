"""拼接前的单图裁剪。只在缩略图上编辑，四边的裁去量始终使用原图像素。"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSpinBox, QVBoxLayout,
)

from gui_qt.navigation import line_icon
from gui_qt.theme import current_palette


class _TrimPreview(QFrame):
    edgeMoved = Signal(int, int)

    def __init__(self, pixmap, width, height):
        super().__init__()
        self.setProperty("variant", "subtle")
        self.setAccessibleName("裁剪预览")
        self.setMouseTracking(True)
        self._pixmap = pixmap
        self._width, self._height = width, height
        self.margins = (0, 0, 0, 0)
        self._drag = None

    def _geometry(self):
        scale = min(max(1, self.width() - 32) / self._width,
                    max(1, self.height() - 32) / self._height)
        image = QRectF(0, 0, self._width * scale, self._height * scale)
        image.moveCenter(QRectF(self.rect()).center())
        left, top, right, bottom = self.margins
        kept = image.adjusted(left * scale, top * scale, -right * scale, -bottom * scale)
        return image, kept, scale

    def paintEvent(self, event):
        super().paintEvent(event)
        palette = current_palette()
        image, kept, _ = self._geometry()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(image, self._pixmap, QRectF(self._pixmap.rect()))
            shade = QPainterPath()
            shade.addRect(image)
            shade.addRect(kept)
            mask = palette.window().color()
            mask.setAlpha(172)
            painter.fillPath(shade, mask)
            painter.setPen(QPen(palette.highlight(), 1))
            painter.drawRect(kept)
            painter.setBrush(palette.highlightedText())
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            for x in (kept.left(), kept.center().x(), kept.right()):
                for y in (kept.top(), kept.center().y(), kept.bottom()):
                    if QPointF(x, y) != kept.center():
                        painter.drawRoundedRect(QRectF(x - 4, y - 4, 8, 8), 2, 2)

    def _hit(self, point):
        _, kept, _ = self._geometry()
        if not kept.adjusted(-8, -8, 8, 8).contains(point):
            return ()
        # 每轴仅抓最近一边，极窄保留区也能从两侧分别往外拉开。
        distances = (abs(point.x() - kept.left()), abs(point.y() - kept.top()),
                     abs(point.x() - kept.right()), abs(point.y() - kept.bottom()))
        nearest = (0 if distances[0] <= distances[2] else 2,
                   1 if distances[1] <= distances[3] else 3)
        return tuple(edge for edge in nearest if distances[edge] <= 8)

    def mousePressEvent(self, event):
        edges = self._hit(event.position())
        if event.button() == Qt.MouseButton.LeftButton and edges:
            self._drag = edges, event.position(), self.margins, self._geometry()[2]
        else:
            super().mousePressEvent(event)

    def _drag_to(self, point):
        edges, start, initial, scale = self._drag
        delta = point - start
        for edge in edges:
            distance = delta.x() if edge in (0, 2) else delta.y()
            change = round(distance / scale)
            value = initial[edge] + (change if edge < 2 else -change)
            if value != self.margins[edge]:
                self.edgeMoved.emit(edge, value)

    def mouseMoveEvent(self, event):
        if self._drag and event.buttons() & Qt.MouseButton.LeftButton:
            self._drag_to(event.position())
            return
        edges = self._hit(event.position())
        if len(edges) == 2:
            cursor = Qt.SizeFDiagCursor if edges in ((0, 1), (2, 3)) else Qt.SizeBDiagCursor
        elif edges:
            cursor = Qt.SizeHorCursor if edges[0] in (0, 2) else Qt.SizeVerCursor
        else:
            cursor = Qt.ArrowCursor
        self.setCursor(cursor)

    def mouseReleaseEvent(self, event):
        if self._drag and event.button() == Qt.MouseButton.LeftButton:
            self._drag_to(event.position())
            self._drag = None
        else:
            super().mouseReleaseEvent(event)

    def on_theme_changed(self):
        self.update()


class TrimDialog(QDialog):
    def __init__(self, pixmap: QPixmap, width: int, height: int, trim, parent=None):
        super().__init__(parent)
        self.setWindowTitle("调整裁剪")
        self.setMinimumSize(420, 360)
        bounds = self.screen().availableSize() - QSize(32, 64)
        if parent is not None:
            bounds = bounds.boundedTo(parent.window().size())
        self.resize(QSize(720, 520).boundedTo(bounds))
        self._width, self._height = width, height
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        body = QHBoxLayout()
        body.setSpacing(12)
        layout.addLayout(body, 1)
        self.preview = _TrimPreview(pixmap, width, height)
        body.addWidget(self.preview, 1)

        card = QFrame()
        card.setProperty("variant", "card")
        body.addWidget(card)
        grid = QGridLayout(card)
        grid.setContentsMargins(12, 12, 12, 12)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(8)
        heading = QLabel("裁去边距")
        heading.setProperty("role", "sectionTitle")
        grid.addWidget(heading, 0, 0, 1, 2)
        self._spins = []
        for i, name in enumerate(("左侧", "上方", "右侧", "下方")):
            spin = QSpinBox()
            spin.setAccessibleName(f"裁去{name}")
            spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            spin.setButtonSymbols(QSpinBox.ButtonSymbols.PlusMinus)
            spin.setSuffix(" px")
            spin.setMinimumWidth(100)
            spin.setRange(0, (width if i % 2 == 0 else height) - 1)
            label = QLabel(name)
            label.setBuddy(spin)
            grid.addWidget(label, i + 1, 0, Qt.AlignmentFlag.AlignRight)
            grid.addWidget(spin, i + 1, 1)
            self._spins.append(spin)
        self.reset_button = QPushButton("重置")
        self.reset_button.setAutoDefault(False)
        self.reset_button.clicked.connect(self._reset)
        grid.addWidget(self.reset_button, 5, 0, 1, 2)
        grid.setRowStretch(6, 1)
        hint = QLabel("拖动边框或输入像素值")
        hint.setProperty("role", "caption")
        grid.addWidget(hint, 7, 0, 1, 2)

        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        layout.addWidget(footer)
        row = QHBoxLayout(footer)
        row.setContentsMargins(12, 10, 12, 10)
        self._size = QLabel()
        row.addWidget(self._size, 1)
        buttons = QDialogButtonBox()
        buttons.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self._cancel = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._apply = buttons.addButton("确定裁剪", QDialogButtonBox.ButtonRole.AcceptRole)
        self._cancel.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self._apply.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self._apply.setProperty("variant", "primary")
        self._apply.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        row.addWidget(buttons)

        for spin, value in zip(self._spins, trim):
            spin.valueChanged.connect(self._refresh)
            spin.setValue(value)
        self.preview.edgeMoved.connect(lambda i, value: self._spins[i].setValue(value))
        self._refresh()
        self.on_theme_changed()

    def trim(self) -> tuple[int, int, int, int]:
        return tuple(spin.value() for spin in self._spins)

    def _refresh(self):
        left, top, right, bottom = self.trim()
        w, h = self._width, self._height
        for spin, limit in zip(self._spins, (w - right, h - bottom, w - left, h - top)):
            spin.setMaximum(limit - 1)
        self.preview.margins = (left, top, right, bottom)
        self.preview.update()
        self._size.setText(f"保留 {w - left - right} × {h - top - bottom} px")
        self.reset_button.setEnabled(any(self.preview.margins))

    def _reset(self):
        for spin in self._spins:
            spin.setValue(0)

    def on_theme_changed(self):
        palette = current_palette()
        for button, icon in ((self.reset_button, "undo"), (self._cancel, "close"), (self._apply, "check")):
            color = palette.highlightedText() if button is self._apply else palette.buttonText()
            button.setIcon(line_icon(icon, color.color().name(), 16))
            button.setIconSize(QSize(16, 16))
        self.preview.on_theme_changed()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and hasattr(self, "_apply"):
            self.on_theme_changed()

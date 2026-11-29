"""Read-only, in-memory image comparison for the media sorting page (L2).

The owner supplies already decoded pixmaps. This window never reads media files
or persists state; retaining a reference also retains its decoded snapshot.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QPainter, QPalette, QPixmap, QShortcut, QTransform
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QGraphicsPixmapItem, QGraphicsScene, QGraphicsView,
    QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from gui_qt.navigation import line_icon
from gui_qt.theme import current_palette


class _ImageNameLabel(QLabel):
    """Keep the original name in the tooltip without widening a narrow pane."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._name = ""
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def set_image_path(self, path: Optional[Path]):
        self.set_full_text(
            path.name if path is not None else "未选择图片",
            str(path) if path is not None else "",
        )

    def set_full_text(self, text: str, tooltip: str = ""):
        self._name = text
        self.setToolTip(tooltip)
        self._refresh_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_text()

    def _refresh_text(self):
        self.setText(self.fontMetrics().elidedText(
            self._name, Qt.TextElideMode.ElideMiddle, max(0, self.width()),
        ))


class ImageCompareView(QGraphicsView):
    """A pixel-based image view with zoom, hand panning and a normalized center."""

    view_changed = Signal(float, object)
    viewport_resized = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image_rect = QRectF()
        self._changing_view = False
        self._fit_mode = True
        self._last_view_state = (1.0, (0.5, 0.5))
        self._last_viewport_size = self.viewport().size()
        self.setObjectName("imageCompareView")
        self.setMinimumSize(0, 0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setProperty("wheelOk", True)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._image_item = QGraphicsPixmapItem()
        self._scene.addItem(self._image_item)
        self._empty_label = QLabel(self.viewport())
        self._empty_label.setObjectName("imageCompareEmpty")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        self._empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._empty_label.setProperty("role", "muted")
        self.set_empty_message("请选择图片进行比较")

    @property
    def has_image(self) -> bool:
        return not self._image_rect.isEmpty()

    def set_image(self, pixmap: Optional[QPixmap]):
        """Retain a snapshot without accessing the corresponding file."""
        snapshot = QPixmap(pixmap) if pixmap is not None else QPixmap()
        snapshot.setDevicePixelRatio(1.0)
        self._image_item.setPixmap(snapshot)
        self._image_rect = self._image_item.boundingRect()
        self._empty_label.setVisible(snapshot.isNull())
        self._fit_mode = True
        if self.has_image:
            self.fit_image()
        else:
            self.resetTransform()
            self.setSceneRect(QRectF())
            self._last_view_state = (1.0, (0.5, 0.5))
            self.viewport().update()

    def set_empty_message(self, message: str):
        self._empty_label.setText(message)

    def view_state(self) -> tuple[float, tuple[float, float]]:
        """Return absolute pixel scale and the center relative to image bounds."""
        scale = self.transform().m11()
        if not self.has_image:
            return scale, (0.5, 0.5)
        center = self.mapToScene(self.viewport().rect().center())
        return scale, (
            min(1.0, max(0.0, center.x() / self._image_rect.width())),
            min(1.0, max(0.0, center.y() / self._image_rect.height())),
        )

    def set_view_state(self, scale: float, normalized_center):
        """Apply a state without emitting another synchronization event."""
        if not self.has_image:
            return
        try:
            scale = float(scale)
            nx, ny = (float(value) for value in normalized_center)
        except (TypeError, ValueError):
            return
        if not all(math.isfinite(value) for value in (scale, nx, ny)) or scale <= 0:
            return
        scale = min(64.0, max(0.0001, scale))
        nx, ny = min(1.0, max(0.0, nx)), min(1.0, max(0.0, ny))
        self._changing_view = True
        try:
            self._fit_mode = False
            self.setTransform(QTransform.fromScale(scale, scale))
            # Padding lets both panes center the same relative feature even
            # when their image dimensions or aspect ratios differ.
            padding_x = max(self._image_rect.width(), self.viewport().width() / scale)
            padding_y = max(self._image_rect.height(), self.viewport().height() / scale)
            self.setSceneRect(self._image_rect.adjusted(
                -padding_x, -padding_y, padding_x, padding_y,
            ))
            self.centerOn(
                self._image_rect.width() * nx, self._image_rect.height() * ny,
            )
        finally:
            self._changing_view = False
        self._last_view_state = self.view_state()
        self._last_viewport_size = self.viewport().size()
        self.viewport().update()

    def fit_scale(self) -> float:
        if not self.has_image:
            return 1.0
        return min(
            max(1, self.viewport().width() - 16) / self._image_rect.width(),
            max(1, self.viewport().height() - 16) / self._image_rect.height(),
        )

    def fit_image(self):
        if not self.has_image:
            return
        self.set_view_state(self.fit_scale(), (0.5, 0.5))
        self._fit_mode = True
        self._emit_view_changed()

    def actual_size(self):
        if not self.has_image:
            return
        self.set_view_state(1.0, self.view_state()[1])
        self._emit_view_changed()

    def wheelEvent(self, event):
        if not self.has_image:
            event.accept()
            return
        delta = event.angleDelta().y()
        if not delta:
            delta = event.pixelDelta().y()
        if delta:
            scale, center = self.view_state()
            self.set_view_state(scale * math.pow(1.2, delta / 120.0), center)
            self._emit_view_changed()
        event.accept()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        if (not self._changing_view and self.has_image
                and self.viewport().size() == self._last_viewport_size):
            self._fit_mode = False
            self._emit_view_changed()

    def resizeEvent(self, event):
        # Qt has already resized the viewport when this callback starts. Its
        # new midpoint must not be mistaken for the center before the resize.
        state = self._last_view_state
        fitting = self._fit_mode
        self._changing_view = True
        try:
            super().resizeEvent(event)
        finally:
            self._changing_view = False
        if hasattr(self, "_empty_label"):
            self._empty_label.setGeometry(self.viewport().rect().adjusted(12, 12, -12, -12))
        if self.has_image:
            if fitting:
                self.set_view_state(self.fit_scale(), (0.5, 0.5))
                self._fit_mode = True
            else:
                self.set_view_state(*state)
        self.viewport_resized.emit()

    def drawBackground(self, painter, rect):
        painter.fillRect(rect, current_palette().color(QPalette.ColorRole.Base))

    def _emit_view_changed(self):
        if not self._changing_view and self.has_image:
            scale, center = self.view_state()
            scene_center = self.mapToScene(self.viewport().rect().center())
            if not self._image_rect.contains(scene_center):
                self.set_view_state(scale, center)
            self._last_view_state = self.view_state()
            self.view_changed.emit(scale, center)


class ImageCompareWindow(QWidget):
    """Non-modal comparison; all navigation and source selection stay with the owner."""

    previous_requested = Signal()
    next_requested = Signal()
    reference_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("图片比较")
        self.setObjectName("imageCompareWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("windowSurface", True)
        self.setMinimumSize(420, 300)
        self._reference_path: Optional[Path] = None
        self._candidate_path: Optional[Path] = None
        self._reference_pixmap = QPixmap()
        self._candidate_pixmap = QPixmap()
        self._syncing = False
        self._fit_mode = True
        self._placed = False
        self._icon_buttons = []
        self._build_ui()
        self._build_shortcuts()
        self.on_theme_changed()
        self.set_navigation(False, False)

    @property
    def reference_path(self) -> Optional[Path]:
        return self._reference_path

    @property
    def candidate_path(self) -> Optional[Path]:
        return self._candidate_path

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.sync_checkbox = QCheckBox("同步视图", self)
        self.sync_checkbox.setChecked(True)
        self.sync_checkbox.setToolTip("两幅图片使用相同的像素缩放比例与相对位置")
        toolbar.addWidget(self.sync_checkbox)
        toolbar.addStretch(1)
        self.fit_button = self._button("适应窗口", "expand")
        self.fit_button.setToolTip("完整显示两幅图片")
        self.actual_size_button = self._button("100%", "target")
        self.actual_size_button.setToolTip("按原图像素显示，便于比较细节")
        toolbar.addWidget(self.fit_button)
        toolbar.addWidget(self.actual_size_button)
        root.addLayout(toolbar)

        panes = QHBoxLayout()
        panes.setSpacing(12)
        reference_card, self.reference_view, self._reference_name, self._reference_info = (
            self._build_pane("参考图片")
        )
        candidate_card, self.candidate_view, self._candidate_name, self._candidate_info = (
            self._build_pane("候选图片")
        )
        panes.addWidget(reference_card, 1)
        panes.addWidget(candidate_card, 1)
        root.addLayout(panes, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.previous_button = self._button("上一张", "skip_prev")
        self.previous_button.setToolTip("查看上一张候选图片（左方向键）")
        self.next_button = self._button("下一张", "skip_next")
        self.next_button.setToolTip("查看下一张候选图片（右方向键）")
        self.pin_button = self._button("设为参考", "pin")
        self.pin_button.setToolTip("将右侧图片固定到左侧，继续与其他图片比较")
        self.close_button = self._button("关闭", "close")
        self.close_button.setToolTip("关闭比较（Esc）")
        for button in (self.previous_button, self.next_button, self.pin_button, self.close_button):
            actions.addWidget(button)
        root.addLayout(actions)
        self.pin_button.setEnabled(False)
        self._reference_name.set_image_path(None)
        self._candidate_name.set_image_path(None)
        self.reference_view.set_empty_message("在媒体筛选中选择一张图片作为参考")
        self.candidate_view.set_empty_message("选择另一张图片进行比较")
        self.fit_button.clicked.connect(self._fit_images)
        self.actual_size_button.clicked.connect(self._actual_size_images)
        self.previous_button.clicked.connect(self._request_previous)
        self.next_button.clicked.connect(self._request_next)
        self.pin_button.clicked.connect(self._pin_candidate)
        self.close_button.clicked.connect(self.close)
        self.sync_checkbox.toggled.connect(self._on_sync_toggled)
        self.reference_view.view_changed.connect(
            lambda scale, center: self._on_view_changed(self.reference_view, scale, center),
        )
        self.candidate_view.view_changed.connect(
            lambda scale, center: self._on_view_changed(self.candidate_view, scale, center),
        )
        self.reference_view.viewport_resized.connect(self._on_pane_resized)
        self.candidate_view.viewport_resized.connect(self._on_pane_resized)
        self.setStyleSheet(
            "QWidget#imageCompareWindow { background: palette(window); }"
            "QFrame#imageComparePane { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 12px; }"
            "QGraphicsView#imageCompareView { background: palette(base); border: none; }"
            "QLabel#imageCompareEmpty { color: palette(placeholder-text); "
            "font-size: 11px; background: transparent; }"
        )

    def _build_pane(self, title):
        card = QFrame(self)
        card.setObjectName("imageComparePane")
        card.setMinimumWidth(0)
        card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(6)
        title_label = QLabel(title, card)
        title_label.setProperty("role", "sectionTitle")
        name = _ImageNameLabel(card)
        view = ImageCompareView(card)
        info = _ImageNameLabel(card)
        info.setProperty("role", "muted")
        info.setMinimumWidth(0)
        info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout.addWidget(title_label)
        layout.addWidget(name)
        layout.addWidget(view, 1)
        layout.addWidget(info)
        return card, view, name, info

    def _button(self, text, icon_name):
        button = QPushButton(text, self)
        button.setProperty("variant", "secondary")
        button.setIconSize(QSize(16, 16))
        self._icon_buttons.append((button, icon_name))
        return button

    def _build_shortcuts(self):
        self._shortcuts = []
        for key, callback in (("Left", self._request_previous), ("Right", self._request_next),
                              ("Esc", self.close)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def set_reference(self, path: Path, pixmap: QPixmap):
        self._reference_path = Path(path)
        self._reference_pixmap = QPixmap(pixmap)
        self._syncing = True
        try:
            self.reference_view.set_image(self._reference_pixmap)
        finally:
            self._syncing = False
        self._reference_name.set_image_path(self._reference_path)
        self._fit_images()

    def set_candidate(
        self, path: Optional[Path], pixmap: Optional[QPixmap], message: str = "",
    ):
        valid = path is not None and pixmap is not None and not pixmap.isNull()
        self._candidate_path = Path(path) if valid else None
        self._candidate_pixmap = QPixmap(pixmap) if valid else QPixmap()
        self._syncing = True
        try:
            self.candidate_view.set_image(self._candidate_pixmap)
            if (valid and not self._fit_mode and self.sync_checkbox.isChecked()
                    and self.reference_view.has_image):
                self.candidate_view.set_view_state(*self.reference_view.view_state())
        finally:
            self._syncing = False
        self.candidate_view.set_empty_message(message or "没有其他可比较的图片，可在媒体筛选中选择图片")
        self._candidate_name.set_image_path(self._candidate_path)
        self.pin_button.setEnabled(valid)
        if self._fit_mode:
            self._fit_images()
        else:
            self._refresh_info()

    def set_navigation(self, can_previous: bool, can_next: bool):
        self.previous_button.setEnabled(can_previous)
        self.next_button.setEnabled(can_next)

    def clear_images(self):
        self._syncing = True
        try:
            self._reference_path = self._candidate_path = None
            self._fit_mode = True
            self._reference_pixmap = QPixmap()
            self._candidate_pixmap = QPixmap()
            self.reference_view.set_image(None)
            self.candidate_view.set_image(None)
            self._reference_name.set_image_path(None)
            self._candidate_name.set_image_path(None)
            self.pin_button.setEnabled(False)
            self.set_navigation(False, False)
            self._refresh_info()
        finally:
            self._syncing = False

    def _fit_images(self):
        self._fit_mode = True
        self._syncing = True
        try:
            if self.sync_checkbox.isChecked():
                views = [view for view in (self.reference_view, self.candidate_view)
                         if view.has_image]
                scale = min((view.fit_scale() for view in views), default=1.0)
                for view in views:
                    view.set_view_state(scale, (0.5, 0.5))
            else:
                self.reference_view.fit_image()
                self.candidate_view.fit_image()
        finally:
            self._syncing = False
        self._refresh_info()

    def _actual_size_images(self):
        self._fit_mode = False
        self._syncing = True
        try:
            self.reference_view.actual_size()
            self.candidate_view.actual_size()
            if self.sync_checkbox.isChecked():
                self._sync_from_reference()
        finally:
            self._syncing = False
        self._refresh_info()

    def _on_sync_toggled(self, checked):
        if self._fit_mode:
            self._fit_images()
        elif checked:
            self._sync_from_reference()
        self._refresh_info()

    def _on_pane_resized(self):
        if self._fit_mode and not self._syncing:
            self._fit_images()

    def _sync_from_reference(self):
        if self.reference_view.has_image and self.candidate_view.has_image:
            self.candidate_view.set_view_state(*self.reference_view.view_state())

    def _on_view_changed(self, source, scale, center):
        if self._syncing:
            return
        self._fit_mode = False
        if self.sync_checkbox.isChecked():
            self._syncing = True
            try:
                target = self.candidate_view if source is self.reference_view else self.reference_view
                target.set_view_state(scale, center)
            finally:
                self._syncing = False
        self._refresh_info()

    def _pin_candidate(self):
        if self._candidate_path is None or self._candidate_pixmap.isNull():
            return
        state = self.candidate_view.view_state()
        self.set_reference(self._candidate_path, self._candidate_pixmap)
        self._fit_mode = False
        self.reference_view.set_view_state(*state)
        if self.sync_checkbox.isChecked():
            self._sync_from_reference()
        self._refresh_info()
        self.reference_changed.emit()

    def _request_previous(self):
        if self.previous_button.isEnabled():
            self.previous_requested.emit()

    def _request_next(self):
        if self.next_button.isEnabled():
            self.next_requested.emit()

    def _refresh_info(self):
        for pixmap, view, label in (
            (self._reference_pixmap, self.reference_view, self._reference_info),
            (self._candidate_pixmap, self.candidate_view, self._candidate_info),
        ):
            text = (f"{pixmap.width()} × {pixmap.height()} · {view.view_state()[0] * 100:.0f}%"
                    if not pixmap.isNull() else "")
            label.set_full_text(text, text)

    def on_theme_changed(self):
        color = current_palette().color(QPalette.ColorRole.ButtonText).name()
        for button, name in self._icon_buttons:
            button.setIcon(line_icon(name, color, 16))
        self.reference_view.viewport().update()
        self.candidate_view.viewport().update()
        self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange)
                and hasattr(self, "reference_view")):
            self.on_theme_changed()

    def showEvent(self, event):
        if not self._placed:
            self._place_initially()
            self._placed = True
        super().showEvent(event)

    def _place_initially(self):
        parent = self.parentWidget()
        screen = parent.screen() if parent is not None else self.screen()
        available = screen.availableGeometry()
        anchor = parent.window().frameGeometry() if parent is not None else available
        width = min(1040, available.width() - 32, anchor.width())
        height = min(720, available.height() - 48, anchor.height())
        self.resize(max(420, width), max(300, height))
        frame = self.frameGeometry()
        frame.moveCenter(anchor.center())
        x = min(max(frame.x(), available.left()), available.right() - frame.width() + 1)
        y = min(max(frame.y(), available.top()), available.bottom() - frame.height() + 1)
        self.move(x, y)

    def closeEvent(self, event):
        self.clear_images()
        self._placed = False
        super().closeEvent(event)

"""Keep Qt's native navigation hover dispatch stable at fractional DPI."""

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QPushButton, QWidget


class NavigationHoverGuard(QObject):
    """Correct subpixel boundary roundoff before Qt picks the receiver."""

    _EPSILON = 1e-6

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._forwarding = False
        self._handle = None
        self.attach()

    def attach(self):
        """Bind after show, and rebind if Qt replaces the native window."""
        handle = self._window.windowHandle()
        if handle is self._handle:
            return
        if self._handle is not None:
            try:
                self._handle.removeEventFilter(self)
            except RuntimeError:
                pass  # Qt already destroyed the previous native window.
        self._handle = handle
        if handle is not None:
            handle.installEventFilter(self)

    def eventFilter(self, watched, event):
        if (watched is not self._handle or self._forwarding
                or event.type() != QEvent.MouseMove
                or event.buttons() != Qt.NoButton
                or QWidget.mouseGrabber() is not None
                or QApplication.activePopupWidget() is not None
                or QApplication.activeModalWidget() is not None):
            return False
        target = self._window.childAt(event.position().toPoint())
        if (not isinstance(target, QPushButton)
                or target.objectName() != 'workbenchNavButton'
                or not target.isEnabled()):
            return False
        local = target.mapFromGlobal(event.globalPosition())
        offset = QPointF()
        epsilon = self._EPSILON
        # Qt 6.11 can map an exact top/left edge to a tiny negative coordinate,
        # skip Enter, then remember the receiver and never retry inside it.
        # Preserve native Enter/Hover/cursor handling; do not emulate hover.
        if abs(local.x()) <= epsilon:
            offset.setX(epsilon - local.x())
        elif abs(local.x() - target.width()) <= epsilon:
            offset.setX(target.width() - epsilon - local.x())
        if abs(local.y()) <= epsilon:
            offset.setY(epsilon - local.y())
        elif abs(local.y() - target.height()) <= epsilon:
            offset.setY(target.height() - epsilon - local.y())
        if (offset.isNull()
                or QApplication.widgetAt(event.globalPosition().toPoint()) is not target):
            return False
        corrected = QMouseEvent(
            event.type(), event.position() + offset, event.scenePosition() + offset,
            event.globalPosition() + offset, event.button(), event.buttons(),
            event.modifiers(), event.source(), event.pointingDevice())
        corrected.setTimestamp(event.timestamp())
        self._forwarding = True
        try:
            QCoreApplication.sendEvent(watched, corrected)
            event.setAccepted(corrected.isAccepted())
        finally:
            self._forwarding = False
        return True

"""Shared image loading and rendering for the desktop page background."""

from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from gui_qt.safe_image import ImageSafetyError, image_qimage

MAX_BACKGROUND_BYTES = 20 * 1024 * 1024
MAX_BACKGROUND_PIXELS = 24_000_000
MAX_BACKGROUND_DIMENSION = 12_000
ALLOWED_BACKGROUND_FORMATS = {"png", "jpg", "jpeg", "webp", "bmp"}


def load_background_image(path):
    """Return ``(canonical_path, pixmap)`` or raise ``ValueError``."""
    try:
        # Keep the original path chain for the pinned reader to reject links.
        image_path = Path(path).expanduser().absolute()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError("无法读取背景图片，请选择有效的本地图片") from None
    if image_path.suffix.lower().lstrip(".") not in ALLOWED_BACKGROUND_FORMATS:
        raise ValueError("仅支持 PNG、JPG、JPEG、WEBP 和 BMP 图片")
    try:
        image = image_qimage(
            image_path, max_bytes=MAX_BACKGROUND_BYTES,
            max_pixels=MAX_BACKGROUND_PIXELS, max_side=MAX_BACKGROUND_DIMENSION,
            max_frames=128, max_total_pixels=80_000_000, side=8192,
            allowed_formats=("JPEG", "PNG", "WEBP", "BMP"),
            auto_orient=True, timeout=10.0,
        )
    except ImageSafetyError as exc:
        if exc.reason == "size":
            message = "图片文件为空或超过 20 MB，请选择其它图片"
        elif exc.reason in {"dimensions", "pixels"}:
            message = "图片尺寸或累计像素过大，最长边不能超过 12000 像素且单帧不能超过 2400 万像素"
        elif exc.reason == "timeout":
            message = "背景图片读取超时，请选择其它图片后重试"
        else:
            message = "无法读取背景图片，请选择有效的本地 PNG、JPG、JPEG、WEBP 或 BMP 图片"
        raise ValueError(message) from None
    pixmap = QPixmap.fromImage(image)
    if pixmap.isNull():
        raise ValueError("背景图片无法显示，请选择其它图片后重试")
    return str(image_path), pixmap


class BackgroundSurface(QWidget):
    """Main-window canvas that paints a subdued image behind shell surfaces."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._background_pixmap = QPixmap()
        self._background_enabled = False
        self.setAttribute(Qt.WA_StyledBackground, True)

    def set_background(self, pixmap, enabled):
        self._background_pixmap = pixmap if isinstance(pixmap, QPixmap) else QPixmap()
        self._background_enabled = bool(enabled and not self._background_pixmap.isNull())
        self.update()

    def refresh_background(self):
        self.update()

    def has_background(self):
        return self._background_enabled and not self._background_pixmap.isNull()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().window().color())
        pixmap = self._background_pixmap
        if self._background_enabled and not pixmap.isNull() and self.width() > 0 and self.height() > 0:
            source_width = pixmap.width()
            source_height = pixmap.height()
            scale = max(self.width() / source_width, self.height() / source_height)
            crop_width = min(source_width, self.width() / scale)
            crop_height = min(source_height, self.height() / scale)
            source = QRectF(
                (source_width - crop_width) / 2,
                (source_height - crop_height) / 2,
                crop_width,
                crop_height,
            )
            painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.setOpacity(0.20)
            painter.drawPixmap(QRectF(self.rect()), pixmap, source)
        painter.end()

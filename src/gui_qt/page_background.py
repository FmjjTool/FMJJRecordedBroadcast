"""Shared image loading and rendering for the desktop page background."""

from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

MAX_BACKGROUND_BYTES = 20 * 1024 * 1024
MAX_BACKGROUND_PIXELS = 24_000_000
MAX_BACKGROUND_DIMENSION = 12_000
ALLOWED_BACKGROUND_FORMATS = {"png", "jpg", "jpeg", "webp", "bmp"}


def load_background_image(path):
    """Return ``(canonical_path, pixmap)`` or raise ``ValueError``."""
    try:
        image_path = Path(path).expanduser().resolve(strict=True)
        if not image_path.is_file():
            raise ValueError("所选路径不是文件")
        if image_path.suffix.lower().lstrip(".") not in ALLOWED_BACKGROUND_FORMATS:
            raise ValueError("仅支持 PNG、JPG、JPEG、WEBP 和 BMP 图片")
        if image_path.stat().st_size > MAX_BACKGROUND_BYTES:
            raise ValueError("图片文件不能超过 20 MB")
    except OSError as exc:
        raise ValueError(f"无法访问图片文件：{exc}") from exc

    reader = QImageReader(str(image_path))
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or size.width() <= 0 or size.height() <= 0:
        raise ValueError(reader.errorString() or "无法读取图片尺寸")
    if (size.width() > MAX_BACKGROUND_DIMENSION
            or size.height() > MAX_BACKGROUND_DIMENSION
            or size.width() * size.height() > MAX_BACKGROUND_PIXELS):
        raise ValueError("图片尺寸过大，最长边不能超过 12000 像素且总像素不能超过 2400 万")

    image = reader.read()
    if image.isNull():
        raise ValueError(reader.errorString() or "图片无法解码")
    return str(image_path), QPixmap.fromImage(image)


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

"""Qt display of already decoded, strictly bounded RGBA pixels only."""
from PySide6.QtGui import QImage, QTextDocument
from PySide6.QtWidgets import QTextBrowser
from shiboken6 import delete, isValid

from toolbox.tcdoc.image_probe import validate_raster
from toolbox.tcdoc.preview_images import RasterPixels


def qimage_from_pixels(pixels):
    if type(pixels) is not RasterPixels:
        raise ValueError("图片预览不可用")
    value = validate_raster(pixels.value)
    image = QImage(value["data"], value["width"], value["height"],
                   value["stride"], QImage.Format_RGBA8888).copy()
    if (image.isNull() or image.width() != value["width"]
            or image.height() != value["height"] or image.bytesPerLine() != value["stride"]):
        raise ValueError("图片预览不可用")
    return image


class RasterTextBrowser(QTextBrowser):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._pixel_owners = []
        owners = self._pixel_owners
        self.document().destroyed.connect(lambda *_: owners.clear())
        self._pixel_state = {"batch": None}
        state = self._pixel_state
        self.destroyed.connect(lambda *_: state["batch"].cancel()
                               if state["batch"] is not None else None)

    def loadResource(self, kind, url):
        # File, network, data and arbitrary custom schemes never reach Qt codecs.
        # A valid empty image also prevents QTextDocument's data: fallback;
        # None means an invalid QVariant and permits its built-in loader.
        return QImage()

    def clear(self):
        batch = self._pixel_state["batch"]
        if batch is not None:
            batch.cancel()
        self._pixel_state["batch"] = None
        # QTextDocument may retain resource caches after clear(). Retire the
        # complete owned document before releasing the pixel budget owners.
        old = self.document()
        document = QTextDocument(self)
        owners = []
        document.destroyed.connect(lambda *_: owners.clear())
        self.setDocument(document)
        if isValid(old):
            delete(old)
        self._pixel_owners = owners

    def begin_pixels(self, batch):
        self.clear()
        self._pixel_state["batch"] = batch

    def add_pixels(self, url, pixels):
        from PySide6.QtCore import QUrl
        if not str(url).startswith("tcdoc-preview:/"):
            raise ValueError("图片预览不可用")
        image = qimage_from_pixels(pixels)
        self._pixel_owners.append(pixels)
        self.document().addResource(QTextDocument.ImageResource, QUrl(url), image)
        return {"url": str(url), "width": image.width(), "height": image.height()}

    def closeEvent(self, event):
        self.clear()
        super().closeEvent(event)

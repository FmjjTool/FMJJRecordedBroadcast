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


def close_raster_preview(parent):
    """Release this owner's extra Qt pixel copy before replacing its view."""
    from PySide6.QtWidgets import QApplication
    owner = parent if parent is not None else QApplication.instance()
    dialog = getattr(owner, "_tcdoc_raster_dialog", None)
    if owner is not None and getattr(owner, "_tcdoc_raster_dialog", None) is dialog:
        owner._tcdoc_raster_dialog = None
    if dialog is not None and isValid(dialog):
        view = getattr(dialog, "_tcdoc_raster_view", None)
        if view is not None and isValid(view):
            view.clear()
        dialog.close()
        if isValid(dialog):
            delete(dialog)


def show_raster_preview(parent, pixels):
    """Open a modeless view of the already decoded, bounded raster."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLayout, QVBoxLayout
    from toolbox.tcdoc.preview_images import PreviewBatch
    if type(pixels) is not RasterPixels:
        raise ValueError("图片预览不可用")
    validate_raster(pixels.value)
    owner = parent if parent is not None else QApplication.instance()
    close_raster_preview(parent)
    dialog = QDialog(parent)
    dialog.setWindowTitle("图片预览")
    dialog.setAttribute(Qt.WA_DeleteOnClose)
    dialog.setProperty("windowSurface", True)
    screen = parent.screen() if parent is not None else dialog.screen()
    available = screen.availableGeometry()
    dialog.setMinimumSize(min(420, available.width()), min(300, available.height()))
    dialog.resize(min(900, available.width()), min(640, available.height()))
    layout = QVBoxLayout(dialog)
    layout.setSizeConstraint(QLayout.SetNoConstraint)
    view = RasterTextBrowser(dialog)
    view.setMinimumSize(0, 0)
    dialog._tcdoc_raster_view = view
    batch = PreviewBatch()
    view.begin_pixels(batch)
    resource = view.add_pixels(f"tcdoc-preview:/{batch.identity}/0/0", pixels)
    width = min(resource["width"], max(80, dialog.width() - 60))
    height = max(1, round(resource["height"] * width / resource["width"]))
    view.setHtml(f'<img src="{resource["url"]}" width="{width}" height="{height}">')
    layout.addWidget(view)
    buttons = QDialogButtonBox(QDialogButtonBox.Close, dialog)
    buttons.rejected.connect(dialog.close)
    dialog.finished.connect(lambda *_: view.clear() if isValid(view) else None)
    layout.addWidget(buttons)
    if owner is not None:
        owner._tcdoc_raster_dialog = dialog
        def release_owner(*_):
            if getattr(owner, "_tcdoc_raster_dialog", None) is dialog:
                owner._tcdoc_raster_dialog = None
        dialog.destroyed.connect(release_owner)
    dialog.show()
    # Include native titlebar/borders in the screen limit, even on a tiny screen.
    frame = dialog.frameGeometry()
    extra_width = frame.width() - dialog.width()
    extra_height = frame.height() - dialog.height()
    width = max(1, available.width() - extra_width)
    height = max(1, available.height() - extra_height)
    dialog.setMinimumSize(min(420, width), min(300, height))
    dialog.resize(min(dialog.width(), width), min(dialog.height(), height))
    frame = dialog.frameGeometry()
    centre = (parent.mapToGlobal(parent.rect().center()) if parent is not None
              else available.center())
    x = max(available.left(), min(centre.x() - frame.width() // 2,
                                 available.right() - frame.width() + 1))
    y = max(available.top(), min(centre.y() - frame.height() // 2,
                                available.bottom() - frame.height() + 1))
    dialog.move(x, y)
    return dialog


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
        # Reflow can rebuild the owned document from already decoded pixels.
        # Retire its resources without cancelling that same live batch.
        if self._pixel_state["batch"] is batch:
            self._pixel_state["batch"] = None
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

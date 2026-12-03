"""Qt images from checked raw RGBA only; external codecs stay in the worker."""
from PySide6.QtGui import QImage, QPixmap

from toolbox.image_safety import ImageSafetyError, image_raster
from toolbox.tcdoc.image_probe import validate_raster


def qimage_from_raster(raster):
    value = validate_raster(raster, extended=True)
    image = QImage(value["data"], value["width"], value["height"],
                   value["stride"], QImage.Format_RGBA8888).copy()
    if (image.isNull() or image.width() != value["width"]
            or image.height() != value["height"] or image.bytesPerLine() != value["stride"]):
        raise ImageSafetyError("resources")
    return image


def image_qimage(source, **policy):
    return qimage_from_raster(image_raster(source, **policy))


def image_qpixmap(source, **policy):
    pixmap = QPixmap.fromImage(image_qimage(source, **policy))
    if pixmap.isNull():
        raise ImageSafetyError("resources")
    return pixmap

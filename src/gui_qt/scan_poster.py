"""Qt 图片适配。批量分析只交出受限像素与原片身份，回放逐片读取、分条渲染。"""
from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

from PySide6.QtCore import QPointF, QSize, Qt
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPolygonF, QTransform

from toolbox.scan_stitch.records import Poster, Source, identity


def _rgb(image):
    import numpy as np

    if image.hasAlphaChannel():
        rgba = image.convertToFormat(QImage.Format_RGBA8888)
        if rgba.isNull() or np.frombuffer(rgba.constBits(), np.uint8)[3::4].min() != 255:
            raise ValueError("透明扫描保留单图")
    result = image.convertToFormat(QImage.Format_RGB32)
    if result.isNull():
        raise ValueError("海报原图转换失败")
    return result


def _thumbnail(image):
    from PIL import Image

    thumb = image.scaled(1280, 1280, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    data = thumb.convertToFormat(QImage.Format_RGBA8888)
    return Image.frombytes("RGBA", data.size().toTuple(), bytes(data.constBits())).convert("RGB")


def inspect_scan(slot, read):
    path = os.fspath(slot.path)
    stamp = identity(path)
    if stamp[:2] != slot.stamp:
        raise ValueError("原片已变化")
    image = _rgb(read(slot))
    if image.size() != slot.source_size or identity(path) != stamp:
        raise ValueError("原片尺寸或状态已变化")
    digest = hashlib.sha256(image.constBits()).digest()
    return _thumbnail(image), Source(path, image.size().toTuple(), stamp, digest)


def _read_source(source, read):
    source.verify()
    slot = SimpleNamespace(path=source.path, source_size=QSize(*source.size),
                           product=True, stamp=source.stamp[:2])
    image = _rgb(read(slot))
    if image.size() != slot.source_size or hashlib.sha256(image.constBits()).digest() != source.digest:
        raise ValueError("海报原片内容已变化，请重新导入")
    source.verify()
    return image


def analyze_scan(source, read):
    import numpy as np

    image = _read_source(source, read)
    mono = image.convertToFormat(QImage.Format_Grayscale8)
    rows = np.frombuffer(mono.constBits(), np.uint8).reshape(mono.height(), mono.bytesPerLine())
    return rows[:, :mono.width()].copy(), _thumbnail(image)


def preview_image(image):
    data = image.convert("RGBA").tobytes()
    return QImage(data, *image.size, QImage.Format_RGBA8888).copy()


def _pixels(image):
    import numpy as np

    return np.frombuffer(image.bits(), np.uint8).reshape(image.height(), image.width(), 4)


def _draw_layer(canvas, image, layer, check):
    import numpy as np
    from toolbox.scan_stitch.seams import blend_strip, project

    matrix = np.asarray(layer.matrix).reshape(3, 3)
    quad = np.array(layer.quad)
    polygon = project(matrix, quad)
    left, top = np.maximum(0, np.floor(polygon.min(0) - 1).astype(int)).tolist()
    right, bottom = np.minimum(canvas.size().toTuple(), np.ceil(polygon.max(0) + 2).astype(int)).tolist()
    if left >= right or top >= bottom:
        raise ValueError("海报渲染区域为空")
    # 配准在像素中心坐标系中进行，Qt 用像素外沿。只在此处做半个像素的转换。
    quad += .5 + np.sign(quad - quad.mean(0)) * .5
    clip = QPainterPath()
    clip.addPolygon(QPolygonF([QPointF(x, y) for x, y in quad]))
    clip.closeSubpath()
    matrix = matrix @ np.array([[1., 0., -.5], [0., 1., -.5], [0., 0., 1.]])
    pixels = _pixels(canvas)
    step = max(32, min(512, 1_200_000 // (right-left)))
    for y in range(top, bottom, step):
        check()
        stop = min(bottom, y + step)
        strip = QImage(right-left, stop-y, QImage.Format_RGBA8888)
        if strip.isNull():
            raise MemoryError("海报渲染内存不足")
        strip.fill(0)
        transform = np.array([[1., 0., .5-left], [0., 1., .5-y], [0., 0., 1.]]) @ matrix
        painter = QPainter(strip)
        try:
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.setTransform(QTransform(*transform.T.ravel().tolist()))
            painter.setClipPath(clip)
            painter.drawImage(0, 0, image)
        finally:
            painter.end()
        blend_strip(pixels[y:stop, left:right], _pixels(strip), layer, y, left, canvas.size().toTuple())


def render_poster(poster, anchor, read, check=lambda: None):
    if type(poster) is not Poster:
        raise ValueError("海报记录无效")
    poster.verify(anchor)
    check()
    canvas = QImage(*poster.size, QImage.Format_RGBA8888)
    if canvas.isNull():
        raise MemoryError("海报画布内存不足")
    canvas.fill(0)
    for layer in poster.layers:
        check()
        _draw_layer(canvas, _read_source(layer.source, read), layer, check)
    poster.verify(anchor)
    check()
    if poster.turn:
        canvas = canvas.transformed(QTransform().rotate(poster.turn), Qt.FastTransformation)
    if canvas.isNull():
        raise ValueError("海报转正失败")
    return canvas

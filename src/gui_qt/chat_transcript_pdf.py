"""A4 transcript painting for the desktop chat export service.

All paint objects are private to the calling worker. No widget, HTML engine,
network resource, path or database is used here. The service owns the fd.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from math import ceil

from PySide6.QtCore import QFile, QMarginsF, QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QGuiApplication, QImage, QPageLayout, QPageSize,
    QPainter, QPainterPath, QPdfWriter, QTextLayout, QTextLine, QTextOption,
)

from gui_qt.theme import color
from toolbox.chat_export import ChatExportError


def _font(size, bold=False):
    font = QFont("Microsoft YaHei")
    font.setPixelSize(size)
    font.setBold(bold)
    return font


def _image(width, height, stride, data):
    return QImage(data, width, height, stride, QImage.Format_RGBA8888).copy()


def _portrait(width, height, stride, data):
    """Center-crop the checked pixels once, before embedding them in the PDF."""
    size = min(width, height)
    source = QRectF((width - size) / 2, (height - size) / 2, size, size)
    result = QImage(96, 96, QImage.Format_ARGB32_Premultiplied)
    result.fill(Qt.transparent)
    bounds = QRectF(result.rect())
    clip = QPainterPath()
    clip.addEllipse(bounds)
    with QPainter(result) as painter:
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        painter.setClipPath(clip)
        painter.drawImage(bounds, _image(width, height, stride, data), source)
    return result


@dataclass(slots=True)
class _Block:
    """One unsplittable line of text or strip of thumbnails."""

    width: int
    height: int
    line: QTextLine | None = None
    images: tuple[tuple[QImage, QSizeF], ...] = ()


class _Pages:
    """Coordinates are 1/144 inch. Wrap only one message at a time."""

    _TOP = 106
    _BAND = 48
    _AVATAR = 48
    _INSET = _AVATAR + 14
    _META = 30
    _PAD_X, _PAD_Y = 19, 11
    _GAP = 10

    def __init__(self, writer, painter, info, check):
        self.writer, self.p, self.info, self.check = writer, painter, info, check
        self.width, self.bottom = writer.width(), writer.height() - 64
        self.max_text = int(self.width * 0.66)
        self.page, self.y, self.day = 0, 0, ""
        self.image = lru_cache(maxsize=128)(_image)
        self.portrait = lru_cache(maxsize=2000)(_portrait)
        self.ink, self.muted, self.blue, self.line, self.incoming, self.outgoing, self.accent, self.on_accent = (
            QColor(color(role, dark=False)) for role in (
                "text", "muted", "link", "border", "surface_alt", "accent_soft", "accent", "on_accent"))
        self.title, self.initial = _font(32, True), _font(21, True)
        self.body, self.name = _font(22), _font(19, True)
        self.name_metrics = QFontMetricsF(self.name, writer)
        self.small, self.strong = _font(16), _font(18, True)
        self.wrap = QTextOption()
        self.wrap.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.wrap.setAlignment(Qt.AlignLeft | Qt.AlignAbsolute)
        self.wrap.setTabStopDistance(48)

    def _label(self, x, baseline, text, font, ink, *, right=False):
        if right:
            x -= QFontMetricsF(font, self.writer).horizontalAdvance(text)
        self.p.setFont(font)
        self.p.setPen(ink)
        self.p.drawText(QPointF(x, baseline), text)

    def _page(self):
        self.check()
        if self.page >= 50000:
            raise ChatExportError("limit", detail="PDF 页数过多，请缩小日期范围后重试")
        if self.page and not self.writer.newPage():
            raise ChatExportError("storage", detail="PDF 分页失败，请检查剩余空间后重试")
        self.page += 1
        self.day, self.y = "", self._TOP
        title = QFontMetricsF(self.title, self.writer).elidedText(
            self.info.title, Qt.ElideRight, self.width - 220)
        self._label(0, 38, title, self.title, self.ink)
        self._label(self.width, 36, f"{self.info.platform} · 聊天记录", self.strong, self.blue, right=True)
        self._label(0, 76, f"{self.info.scope}   ·   共 {self.info.total:,} 条", self.small, self.muted)
        self.p.setPen(self.line)
        self.p.drawLine(0, 98, self.width, 98)
        self.p.drawLine(0, self.bottom + 12, self.width, self.bottom + 12)
        self._label(0, self.bottom + 46,
                    f"消息时间按本机时区显示   ·   导出于 {self.info.created}   ·   v{self.info.version}",
                    self.small, self.muted)
        self._label(self.width, self.bottom + 46, f"第 {self.page} 页", self.strong, self.ink, right=True)

    def _section(self, day, needed):
        heading = self._BAND if day != self.day else 0
        if not self.page or self.y + heading + needed > self.bottom:
            self._page()
        if day != self.day:
            self.day = day
            width = QFontMetricsF(self.strong, self.writer).horizontalAdvance(day)
            x = (self.width - width) / 2
            self._label(x, self.y + 29, day, self.strong, self.muted)
            self.p.setPen(self.line)
            for start in (x - 66, x + width + 16):
                self.p.drawLine(QPointF(start, self.y + 22), QPointF(start + 50, self.y + 22))
            self.y += self._BAND

    def _layout(self, text, font, step):
        if not text:
            return None, []
        layout = QTextLayout(text.replace("\n", "\u2028"), font, self.writer)
        layout.setTextOption(self.wrap)
        layout.beginLayout()
        blocks = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(self.max_text)
            blocks.append(_Block(ceil(line.naturalTextWidth()), max(step, ceil(line.height())), line))
        layout.endLayout()
        return layout, blocks

    def _pictures(self, images):
        if not images:
            return
        # Keep pairs together and give four photos two balanced rows. Use a
        # common height per strip without cropping portrait screenshots.
        columns = 2 if len(images) == 4 else min(3, len(images))
        max_height = 336 if len(images) < 3 else 224
        max_width = 396 if len(images) == 1 else self.max_text
        for i in range(0, len(images), columns):
            strip = [self.image(**pixels) for pixels in images[i:i + columns]]
            gaps = (len(strip) - 1) * self._GAP
            ratio = sum(image.width() / image.height() for image in strip)
            height = min(max_height, (max_width - gaps) / ratio)
            scaled = tuple((im, QSizeF(height * im.width() / im.height(), height)) for im in strip)
            yield _Block(ceil(height * ratio) + gaps, max(34, ceil(height) + self._GAP), images=scaled)

    def _identity(self, row, sender, stamp, continued):
        x = self.width - self._AVATAR if row.mine else 0
        y = self.y + self._META + 4
        avatar = QRectF(x, y, self._AVATAR, self._AVATAR)
        if row.avatar:
            self.p.drawImage(avatar, self.portrait(**row.avatar))
        else:
            self.p.setPen(Qt.NoPen)
            self.p.setBrush(self.accent if row.mine else self.muted)
            self.p.drawEllipse(avatar)
            self.p.setPen(self.on_accent)
            self.p.setFont(self.initial)
            self.p.drawText(avatar, Qt.AlignCenter, row.sender[:1])
        meta = "   ·   ".join(filter(None, (stamp or "时间未知", row.status, "接上页" if continued else "")))
        if row.mine:
            if row.avatar:
                meta += "   我"
            self._label(self.width - self._INSET, self.y + 19, meta, self.small, self.muted, right=True)
        else:
            x = self._INSET
            if sender:
                self._label(x, self.y + 19, sender, self.name, self.ink)
                x += self.name_metrics.horizontalAdvance(sender) + 14
            self._label(x, self.y + 19, meta, self.small, self.muted)

    def _bubble(self, mine, blocks, height):
        width = max(20, max(b.width for b in blocks)) + 2 * self._PAD_X
        x = self.width - self._INSET - width if mine else self._INSET
        y = self.y + self._META
        self.p.setPen(Qt.NoPen)
        self.p.setBrush(self.outgoing if mine else self.incoming)
        self.p.drawRoundedRect(QRectF(x, y, width, height + 2 * self._PAD_Y), 17, 17)
        self.p.setPen(self.ink)
        x += self._PAD_X
        y += self._PAD_Y
        for block in blocks:
            if block.line is not None:
                block.line.draw(self.p, QPointF(x, y + (block.height - block.line.height()) / 2))
            else:
                left = x + (width - 2 * self._PAD_X - block.width if mine else 0)
                for image, size in block.images:
                    top = y + (block.height - size.height()) / 2
                    self.p.drawImage(QRectF(QPointF(left, top), size), image)
                    left += size.width() + self._GAP
            y += block.height
        self.y = y + self._PAD_Y + 16

    def draw(self, row):
        if max(len(row.text), len(row.sender)) > 131072:
            raise ChatExportError("limit", detail="单条消息过长，请改用 TXT 或 CSV 导出")
        day, _, stamp = row.when.partition(" ")
        day = day or "日期未知"
        # Keep each layout alive while painting its QTextLine handles.
        _body_layout, blocks = self._layout(row.text, self.body, 34)
        sender = row.sender
        if not row.mine and self.name_metrics.horizontalAdvance(sender) > self.max_text:
            # Preserve long names in full above the body, including the part
            # that distinguishes members with a common prefix.
            _name_layout, names = self._layout(sender, self.name, 28)
            blocks[:0] = names
            sender = ""
        blocks.extend(self._pictures(row.images))
        frame = self._META + 2 * self._PAD_Y
        capacity = self.bottom - self._TOP - self._BAND - frame
        remaining = sum(b.height for b in blocks)
        start = 0
        while start < len(blocks):
            # Keep ordinary messages whole, and make room for a few lines
            # before starting a message too long for a single sheet.
            needed = remaining if remaining <= capacity else sum(b.height for b in blocks[start:start + 3])
            self._section(day, frame + needed)
            end, height = start, 0
            while end < len(blocks) and self.y + frame + height + blocks[end].height <= self.bottom:
                height += blocks[end].height
                end += 1
            if end == start:
                raise ChatExportError("limit", detail="消息无法排入页面，请改用 TXT 或 CSV 导出")
            self._identity(row, sender, stamp, start > 0)
            self._bubble(row.mine, blocks[start:end], height)
            if not sender and end < len(blocks):
                sender = self.name_metrics.elidedText(row.sender, Qt.ElideMiddle, self.max_text)
            start = end
            remaining -= height


def render_transcript_pdf(fd, info, rows, check):
    """Paint directly into the temporary file without buffering the whole PDF."""
    if not isinstance(QGuiApplication.instance(), QGuiApplication) or not QFontMetricsF(_font(21)).inFont("中"):
        raise ChatExportError("unsupported", detail="无法使用中文字体，请检查系统字体或改用 TXT 导出")
    device = QFile()
    if not device.open(fd, QFile.WriteOnly, QFile.DontCloseHandle):
        raise ChatExportError("storage", detail="无法写入 PDF，请检查导出目录权限")
    painter = QPainter()
    try:
        writer = QPdfWriter(device)
        writer.setTitle(info.title + " · 聊天记录")
        writer.setCreator("聊天记录导出")
        writer.setPageSize(QPageSize(QPageSize.A4))
        writer.setPageMargins(QMarginsF(14, 12, 14, 12), QPageLayout.Millimeter)
        writer.setResolution(144)
        if not painter.begin(writer):
            raise ChatExportError("storage", detail="无法创建 PDF，请检查导出目录权限")
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        pages = _Pages(writer, painter, info, check)
        for row in rows:
            pages.draw(row)
        if not painter.end() or not device.flush() or device.error() != QFile.NoError:
            raise ChatExportError("storage", detail="PDF 写入失败，请检查剩余空间后重试")
    finally:
        if painter.isActive():
            painter.end()
        device.close()

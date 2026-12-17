"""弹幕专用行内排版；只读本地表情缓存，共用字体加载器。"""
from __future__ import annotations

import io
import math
import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw

from . import avatar_cache, image_render
from .recording_sidecar_output import locked_recording_directory


def checked_pieces(value):
    if type(value) is not list or len(value) > 256:
        return []
    result, remaining = [], 600
    for piece in value:
        if type(piece) is not dict:
            continue
        text = piece.get('text')
        text = text[:remaining] if type(text) is str else ''
        remaining -= len(text)
        url = avatar_cache.recordable_url(piece.get('url'))
        if text or url:
            result.append({'text': text, 'url': url})
    return result


def metrics(size):
    size = max(10, int(size))
    main, bold = image_render.font(size), image_render.font(size, True)
    ascent, descent = zip(*(face.getmetrics() for face in (main, bold)))
    line_h = max(math.ceil(size * 1.45), max(ascent) + max(descent))
    box = main.getbbox('国')
    content_h = max(1, box[3] - box[1])
    return line_h, content_h, max(ascent), max(descent)


def _clusters(text):
    """不拆开组合符、肤色、ZWJ 家庭、旗帜和键帽。"""
    current = ''
    for char in text:
        code = ord(char)
        extend = (unicodedata.combining(char) or code in (0xFE0E, 0xFE0F, 0x20E3)
                  or 0x1F3FB <= code <= 0x1F3FF or code == 0x200D
                  or current.endswith(chr(0x200D))
                  or (len(current) == 1 and 0x1F1E6 <= ord(current) <= 0x1F1FF
                      and 0x1F1E6 <= code <= 0x1F1FF))
        if current and not extend:
            yield current
            current = ''
        current += char
    if current:
        yield current


def _emoji(cluster):
    return any(image_render._is_emoji(ch) for ch in cluster)


def _fit(source, height, width):
    box = source.getbbox()
    if box is None:
        return None
    cropped = source.crop(box)
    try:
        ratio = min(height / cropped.height, width / cropped.width)
        return cropped.resize((max(1, round(cropped.width * ratio)),
                               max(1, round(cropped.height * ratio))), Image.Resampling.LANCZOS)
    finally:
        cropped.close()


def _sticker(url, height, width):
    path = avatar_cache.lookup(url)
    if not path:
        return None
    try:
        path = Path(path)
        with locked_recording_directory(path.parent) as folder, folder.file(path.name) as pinned:
            if not 0 < pinned.size <= 512 * 1024:
                return None
            with path.open('rb') as stream:
                raw = stream.read(pinned.size + 1)
            if len(raw) != pinned.size:
                return None
        from archive_safety import decode_image
        # 共用校验器返回 RGB；对同一份已验证字节保留原透明通道，
        # 否则透明留白会变成黑底，会员表情看起来仍比文字小。
        with decode_image(raw, max_bytes=512 * 1024, max_pixels=4 * 1024 * 1024) as checked, \
                Image.open(io.BytesIO(raw)) as opened:
            if opened.size != checked.size:
                return None
            opened.seek(0)
            with opened.convert('RGBA') as source:
                return _fit(source, height, width)
    except Exception:
        return None


def _emoji_image(text, size, height, width):
    face = image_render.font(size, emoji=True)
    box = face.getbbox(text)
    w, h = box[2] - box[0], box[3] - box[1]
    if not 0 < w <= size * 16 or not 0 < h <= size * 4 or w * h > 1024 * 1024:
        return None
    with Image.new('RGBA', (w + 2, h + 2)) as source:
        ImageDraw.Draw(source).text((1 - box[0], 1 - box[1]), text,
                                   font=face, fill='white', embedded_color=True)
        return _fit(source, height, width)


def compose(nick, body, pieces, lay, head_color, body_color, *, reserve=None,
            max_pixels=1024 * 1024):
    """文字共用基线；emoji 与图片表情按中文可视字高等比缩放。"""
    size = max(10, int(lay.font))
    main, bold = image_render.font(size), image_render.font(size, True)
    line_h, content_h, ascent, descent = metrics(size)
    width = max(1, min(lay.sidebar_w - 2, int(lay.sidebar_w - 24 * lay.scale)))
    height_limit = min(int(lay.chat_h), max_pixels // (width + 2))
    if height_limit < line_h + 2:
        raise ValueError('弹幕字号超出可用区域')
    max_lines = (height_limit - 2) // line_h
    images, lines, current, x = {}, [], [], 0.0

    def tokens(text, face, color):
        for cluster in _clusters(text):
            picture = None
            if _emoji(cluster):
                key = ('emoji', cluster)
                if key not in images:
                    images[key] = _emoji_image(cluster, size, content_h, width)
                picture = images[key]
            yield (picture, cluster, face, color,
                   picture.width if picture is not None else face.getlength(cluster))

    def runs():
        yield from tokens(str(nick)[:80] + '：', bold, head_color)
        selected = checked_pieces(pieces)
        if not selected:
            yield from tokens(str(body)[:600], main, body_color)
        for part in selected:
            picture = None
            if part['url']:
                key = ('sticker', part['url'])
                if key not in images:
                    images[key] = _sticker(part['url'], content_h, width)
                picture = images[key]
            if picture is not None:
                yield (picture, '', main, body_color, picture.width)
            else:
                label = ('[' + (part['text'] or '表情') + ']'
                         if part['url'] else part['text'])
                yield from tokens(label, main, body_color)

    try:
        truncated = False
        for token in runs():
            if token[1] in (chr(10), chr(13), chr(13) + chr(10)):
                lines.append((current, x)); current, x = [], 0.0
            elif current and x + token[4] > width:
                lines.append((current, x)); current, x = [token], token[4]
            else:
                current.append(token); x += token[4]
            if len(lines) >= max_lines:
                truncated = True
                break
        if not truncated and current:
            lines.append((current, x))
        if not lines:
            lines = [([], 0)]
        if truncated:
            row, used = lines[-1]
            ellipsis = (None, '…', main, body_color, main.getlength('…'))
            while row and used + ellipsis[4] > width:
                used -= row.pop()[4]
            row.append(ellipsis)
            lines[-1] = (row, used + ellipsis[4])
        canvas_w = min(width + 2, max(1, math.ceil(max(used for _, used in lines)) + 2))
        canvas_h = line_h * len(lines) + 2
        if reserve:
            reserve(canvas_w * canvas_h * 4)
        canvas = Image.new('RGBA', (canvas_w, canvas_h))
        draw = ImageDraw.Draw(canvas)
        try:
            for index, (row, _) in enumerate(lines):
                x, top = 1.0, 1 + index * line_h
                baseline = top + (line_h - ascent - descent) // 2 + ascent
                for picture, text, face, color, advance in row:
                    if picture is not None:
                        canvas.paste(picture, (round(x), top + (line_h - picture.height) // 2), picture)
                    else:
                        draw.text((x, baseline), text, font=face, fill=color, anchor='ls')
                    x += advance
            return canvas, line_h
        except BaseException:
            canvas.close()
            raise
    finally:
        for picture in images.values():
            if picture is not None:
                picture.close()

"""资产预览拼贴图（L3）：Pillow + 共享 image_render，不依赖 Qt。"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import warnings
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from toolbox import image_render as render
from toolbox import subprocess_guard
from toolbox.media_runtime import media_process_environment
from toolbox.utils import platform_cn

_FFMPEG_CACHE = [""]
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_DETAIL_FRAME_BYTES = 8 * 1024 * 1024
_MAX_VIDEO_BYTES = 8 * 1024 ** 3
_MAX_IMAGE_PIXELS = 20_000_000
_MAX_PREVIEW_HEIGHT = 20_000
_SAFE_PREVIEW_FORMATS = ("JPEG", "PNG", "BMP", "GIF", "WEBP")
_PREVIEW_IMAGE_MIME = {
    "JPEG": "image/jpeg", "PNG": "image/png",
    "BMP": "image/bmp", "GIF": "image/gif",
    "WEBP": "image/webp",
}
_MAX_IMAGE_FRAMES = 120
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _file_identity(info) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _checked_local_file(path, max_bytes: int, too_large_message: str):
    try:
        raw = os.fspath(path)
    except (TypeError, ValueError, OSError):
        raise OSError("媒体图片路径不可用") from None
    if isinstance(raw, bytes):
        raise OSError("媒体图片路径不可用")
    normalized = str(raw).replace("/", "\\").casefold()
    local_long_path = (len(normalized) >= 7 and normalized.startswith("\\\\?\\")
                       and normalized[4].isalpha() and normalized[5:7] == ":\\")
    if ((normalized.startswith("\\\\") and not local_long_path)
            or normalized.startswith(("\\device\\", "\\??\\"))):
        raise OSError("不支持网络或设备媒体路径")
    try:
        info = os.lstat(raw)
    except (OSError, ValueError):
        raise OSError("媒体图片不可用") from None
    attributes = getattr(info, "st_file_attributes", 0)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or attributes & _REPARSE_POINT):
        raise OSError("媒体图片类型不安全")
    if info.st_size <= 0 or info.st_size > max_bytes:
        raise OSError(too_large_message)
    return raw, _file_identity(info)


def _checked_media_file(path):
    return _checked_local_file(path, _MAX_IMAGE_BYTES, "媒体图片超过安全大小限制")


def local_media_identity(path, *, is_video: bool, max_bytes: int | None = None):
    """Validate one local media file and return its stable stat identity."""
    if type(is_video) is not bool:
        raise OSError("媒体文件类型无效")
    hard_limit = _MAX_VIDEO_BYTES if is_video else _MAX_IMAGE_BYTES
    limit = hard_limit if max_bytes is None else max_bytes
    if type(limit) is not int or not 0 < limit <= hard_limit:
        raise OSError("媒体文件大小限制无效")
    message = "媒体视频超过安全大小限制" if is_video else "媒体图片超过安全大小限制"
    return _checked_local_file(path, limit, message)[1]


def read_local_preview_image(path, max_bytes: int = _MAX_IMAGE_BYTES):
    """Read bounded original image bytes after identity and decoder checks."""
    if type(max_bytes) is not int or not 0 < max_bytes <= _MAX_IMAGE_BYTES:
        return None
    try:
        source, expected = _checked_local_file(
            path, max_bytes, "媒体图片超过安全大小限制")
        source = os.path.abspath(source)
        with open(source, "rb") as stream:
            if _file_identity(os.fstat(stream.fileno())) != expected:
                return None
            data = stream.read(max_bytes + 1)
            if len(data) > max_bytes:
                return None
            if (_file_identity(os.fstat(stream.fileno())) != expected
                    or _checked_local_file(source, max_bytes,
                                           "媒体图片超过安全大小限制")[1] != expected):
                return None
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=_SAFE_PREVIEW_FORMATS) as opened:
                width, height = opened.size
                frame_count = getattr(opened, "n_frames", 1)
                if (width <= 0 or height <= 0 or type(frame_count) is not int
                        or frame_count <= 0 or frame_count > _MAX_IMAGE_FRAMES
                        or width * height * frame_count > _MAX_IMAGE_PIXELS):
                    return None
                mime = _PREVIEW_IMAGE_MIME.get(opened.format)
                if mime is None:
                    return None
                for frame in range(frame_count):
                    opened.seek(frame)
                    opened.load()
        if _checked_local_file(source, max_bytes,
                               "媒体图片超过安全大小限制")[1] != expected:
            return None
        return data, mime
    except Exception:
        return None


def _cell_dimensions(cell) -> tuple[int, int]:
    if isinstance(cell, (tuple, list)):
        width, height = int(cell[0]), int(cell[1])
    else:
        width = height = int(cell)
    if width <= 0 or height <= 0 or width > 4096 or height > 4096:
        raise ValueError("媒体预览尺寸无效")
    return width, height


def _decode_preview_image(source, cell) -> Image.Image:
    target_w, target_h = _cell_dimensions(cell)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(source, formats=_SAFE_PREVIEW_FORMATS) as opened:
            width, height = opened.size
            if (width <= 0 or height <= 0
                    or width * height > _MAX_IMAGE_PIXELS):
                raise ValueError("媒体图片超过安全像素限制")
            opened.load()
            rgb = opened.convert("RGB")
            try:
                return ImageOps.fit(rgb, (target_w, target_h), Image.LANCZOS,
                                    centering=(0.5, 0.5))
            finally:
                rgb.close()


def _load_local_preview(path, cell) -> Image.Image:
    raw, expected = _checked_media_file(path)
    try:
        with open(raw, "rb") as source:
            if _file_identity(os.fstat(source.fileno())) != expected:
                raise OSError("媒体图片在读取前发生变化")
            preview = _decode_preview_image(source, cell)
            if (_file_identity(os.fstat(source.fileno())) != expected
                    or _checked_media_file(raw)[1] != expected):
                preview.close()
                raise OSError("媒体图片在读取期间发生变化")
            return preview
    except (OSError, ValueError):
        raise OSError("媒体图片无法安全解码") from None


def _video_cover(path: str, cell) -> Image.Image | None:
    """用 ffmpeg 抽视频第 1 秒帧；失败返回 None。"""
    cell_w, cell_h = _cell_dimensions(cell)
    try:
        source, expected = _checked_local_file(
            path, _MAX_VIDEO_BYTES, "媒体视频超过安全大小限制")
        source = os.path.abspath(source)
        if (_checked_local_file(source, _MAX_VIDEO_BYTES,
                                "媒体视频超过安全大小限制")[1] != expected):
            return None
    except OSError:
        return None
    try:
        from toolbox.utils import find_ffmpeg_exe
        exe = find_ffmpeg_exe(strict=True)
        if not exe:
            return None
        exe = str(Path(exe).resolve(strict=True))
        if _FFMPEG_CACHE[0] and os.path.normcase(_FFMPEG_CACHE[0]) == os.path.normcase(exe):
            exe = _FFMPEG_CACHE[0]
        else:
            _FFMPEG_CACHE[0] = exe
    except Exception:
        return None
    try:
        if _checked_local_file(source, _MAX_VIDEO_BYTES, "媒体视频超过安全大小限制")[1] != expected:
            return None
    except OSError:
        return None
    args_base = ["-hide_banner", "-loglevel", "error", "-nostdin",
                 "-y", "-ss", "1", "-protocol_whitelist",
                 "file,pipe,fd", "-i", source, "-frames:v", "1",
                 "-vf", f"scale={cell_w}:{cell_h}:force_original_aspect_ratio=increase,"
                        f"crop={cell_w}:{cell_h}",
                 "-f", "image2", "-c:v", "mjpeg", "-"]
    try:
        result = subprocess_guard.run(
            [exe] + args_base, cwd=Path(exe).parent, timeout=20,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=False,
            max_output_bytes=_MAX_IMAGE_BYTES, check=False,
            env=media_process_environment())
        if result.returncode != 0 or not result.stdout:
            return None
        if _checked_local_file(source, _MAX_VIDEO_BYTES, "媒体视频超过安全大小限制")[1] != expected:
            return None
        return _decode_preview_image(BytesIO(result.stdout), cell)
    except Exception:
        return None


def extract_video_preview_frame(path: str) -> bytes | None:
    """Return a bounded local-video frame for the asset detail view."""
    try:
        source, expected = _checked_local_file(
            path, _MAX_VIDEO_BYTES, "媒体视频超过安全大小限制")
        source = os.path.abspath(source)
        if (_checked_local_file(source, _MAX_VIDEO_BYTES,
                                "媒体视频超过安全大小限制")[1] != expected):
            return None
        from toolbox.utils import find_ffmpeg_exe
        exe = find_ffmpeg_exe(strict=True)
        if not exe:
            return None
        exe = str(Path(exe).resolve(strict=True))
    except Exception:
        return None

    for timestamp in ("0.5", "0"):
        try:
            if (_checked_local_file(source, _MAX_VIDEO_BYTES,
                                    "媒体视频超过安全大小限制")[1] != expected):
                return None
            result = subprocess_guard.run(
                [exe, "-hide_banner", "-loglevel", "error", "-ss", timestamp,
                 "-protocol_whitelist", "file,pipe,fd", "-i", source,
                 "-vframes", "1", "-f", "image2", "pipe:1"],
                cwd=Path(exe).parent, timeout=20, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=False,
                max_output_bytes=_MAX_DETAIL_FRAME_BYTES, check=False,
                env=media_process_environment())
            if result.returncode == 0 and len(result.stdout) > 100:
                if (_checked_local_file(source, _MAX_VIDEO_BYTES,
                                        "媒体视频超过安全大小限制")[1] != expected):
                    return None
                return _normalize_detail_frame(result.stdout)
        except Exception:
            return None
    return None


def _normalize_detail_frame(data: bytes) -> bytes | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=_SAFE_PREVIEW_FORMATS) as opened:
                width, height = opened.size
                if (width <= 0 or height <= 0
                        or width * height > _MAX_IMAGE_PIXELS):
                    return None
                opened.load()
                rgb = opened.convert("RGB")
        try:
            rgb.thumbnail((760, 420), Image.LANCZOS)
            output = BytesIO()
            rgb.save(output, format="PNG")
            normalized = output.getvalue()
            return normalized if len(normalized) <= _MAX_DETAIL_FRAME_BYTES else None
        finally:
            rgb.close()
    except Exception:
        return None


def extract_image_preview_frame(path: str) -> bytes | None:
    """Return a bounded local-image frame for the asset detail view."""
    try:
        source, expected = _checked_media_file(path)
        source = os.path.abspath(source)
        if _checked_media_file(source)[1] != expected:
            return None
        with open(source, "rb") as stream:
            if _file_identity(os.fstat(stream.fileno())) != expected:
                return None
            data = stream.read(_MAX_IMAGE_BYTES + 1)
            if len(data) > _MAX_IMAGE_BYTES:
                return None
            if (_file_identity(os.fstat(stream.fileno())) != expected
                    or _checked_media_file(source)[1] != expected):
                return None
        return _normalize_detail_frame(data)
    except Exception:
        return None


def _placeholder(cell, palette: dict) -> Image.Image:
    cell_w, cell_h = _cell_dimensions(cell)
    image = Image.new("RGB", (cell_w, cell_h), palette["surface_alt"])
    draw = ImageDraw.Draw(image)
    font = render.font(15)
    text = "视频"
    width = render.rich_text_width(text, font)
    draw.text(((cell_w - width) / 2, cell_h / 2 - 10), text, font=font,
              fill=palette["muted"])
    return image


def _media_count_label(images: int, videos: int) -> str:
    if images and videos:
        return f"媒体文件（{images} 图 · {videos} 视频）"
    if videos:
        return f"媒体文件（{videos} 视频）"
    return f"媒体文件（{images} 图）"


def _draw_card_title(draw: ImageDraw.ImageDraw, x: int, y: int, text: str,
                     palette: dict, font_size: int = 22) -> int:
    title_font = render.font(font_size, bold=True)
    emoji_font = render.font(font_size, emoji=True)
    render.draw_rich_text(draw, x, y + render._ascent(title_font), text,
                          title_font, palette["text"], emoji_font)
    return y + int(font_size * 1.45)


def _draw_stats_card(draw: ImageDraw.ImageDraw, item: dict, top: int,
                     palette: dict, theme: str) -> int:
    x = render.MARGIN
    width = render.WIDTH - 2 * render.MARGIN
    height = 190
    render.draw_card(draw, (x, top, x + width, top + height), theme)
    inner_x = x + render.CARD_PADDING
    inner_w = width - 2 * render.CARD_PADDING
    y = top + render.CARD_PADDING

    platform = platform_cn(item.get("platform") or "")
    plat_en = {"douyin": "Douyin", "weibo": "Weibo", "bilibili": "bilibili"}.get(
        item.get("platform"), (item.get("platform") or "").title())
    y = _draw_card_title(draw, inner_x, y, platform or "未知平台", palette)

    tag_font = render.font(13)
    tag_w = render.rich_text_width(plat_en, tag_font) + 24
    draw.rounded_rectangle(
        (x + width - render.CARD_PADDING - tag_w, top + 22,
         x + width - render.CARD_PADDING, top + 46),
        radius=10, fill=palette["accent"])
    draw.text((x + width - render.CARD_PADDING - tag_w + 12, top + 27),
              plat_en, font=tag_font, fill="#ffffff")

    draw.line([(inner_x, y + 4), (inner_x + inner_w, y + 4)],
              fill=palette["border"], width=1)
    y += 20

    stats = [
        ("播放", render.format_count(item.get("play_count", 0))),
        ("点赞", render.format_count(item.get("like_count", 0))),
        ("评论", render.format_count(item.get("comment_count", 0))),
    ]
    label_font = render.font(13)
    value_font = render.font(28, bold=True)
    column_w = inner_w // len(stats)
    for index, (label, value) in enumerate(stats):
        column_x = inner_x + index * column_w
        draw.text((column_x, y), label, font=label_font, fill=palette["muted"])
        draw.text((column_x, y + 24), value, font=value_font, fill=palette["text"])

    time_font = render.font(13)
    time_text = (f"发布：{item.get('publish_time') or '—'}"
                 f"  ·  采集：{item.get('fetched_at') or '—'}")
    draw.text((inner_x, top + height - 32), time_text,
              font=time_font, fill=palette["muted"])
    return top + height


def _media_row_counts(count: int) -> list[int]:
    """每行最多 3 项；多行时避免末尾只剩 1 项，保证每行都能铺满卡片宽度。"""
    rows: list[int] = []
    remaining = max(0, int(count))
    while remaining > 0:
        if remaining == 1:
            rows.append(1)
            remaining = 0
        elif remaining == 2:
            rows.append(2)
            remaining = 0
        elif remaining == 4:
            rows.extend((2, 2))
            remaining = 0
        else:
            rows.append(3)
            remaining -= 3
    return rows


def _media_row_size(count: int, inner_w: int, gap: int) -> tuple[int, int]:
    """单行槽位尺寸：多图用方形铺满整行，单图用 16:9 通栏。"""
    width = (inner_w - gap * (count - 1)) // count
    height = int(round(width * 9 / 16)) if count == 1 else width
    return width, height


def _media_card(item: dict, palette: dict) -> Image.Image | None:
    media_files = item.get("media_files") or []
    if not isinstance(media_files, (list, tuple)):
        return None
    media = [m for m in media_files if isinstance(m, dict)
             and m.get("type") in ("image", "video")]
    if not media:
        return None
    inner_w = render.WIDTH - 2 * render.MARGIN - 2 * render.CARD_PADDING
    gap = 12
    row_counts = _media_row_counts(len(media))
    row_sizes = [_media_row_size(count, inner_w, gap) for count in row_counts]
    title_h = 44
    cells_h = (sum(height for _width, height in row_sizes)
               + gap * (len(row_sizes) - 1))
    height = render.CARD_PADDING * 2 + title_h + cells_h
    if height > _MAX_PREVIEW_HEIGHT - 1_000:
        raise ValueError("媒体数量过多，未生成预览图")
    card = Image.new("RGB", (render.WIDTH - 2 * render.MARGIN, height), palette["card"])
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, card.width - 1, card.height - 1),
                           radius=render.CARD_RADIUS, fill=palette["card"],
                           outline=palette["border"], width=1)
    inner_x = render.CARD_PADDING
    images = sum(1 for m in media if m.get("type") == "image")
    videos = sum(1 for m in media if m.get("type") == "video")
    _draw_card_title(draw, inner_x, render.CARD_PADDING - 6,
                     _media_count_label(images, videos), palette)
    item_index = 0
    row_y = render.CARD_PADDING + title_h
    for count, (cell_w, cell_h) in zip(row_counts, row_sizes):
        cell = (cell_w, cell_h)
        row_w = count * cell_w + gap * (count - 1)
        start_x = render.CARD_PADDING + (inner_w - row_w) // 2
        for column in range(count):
            item_media = media[item_index]
            item_index += 1
            image = None
            try:
                if item_media.get("type") == "video":
                    image = _video_cover(item_media.get("path", ""), cell) or _placeholder(cell, palette)
                else:
                    image = _load_local_preview(item_media.get("path", ""), cell)
                mask = Image.new("L", image.size, 0)
                try:
                    ImageDraw.Draw(mask).rounded_rectangle(
                        (0, 0, image.size[0], image.size[1]), radius=12, fill=255)
                    x = start_x + column * (cell_w + gap)
                    card.paste(image, (x, row_y), mask)
                finally:
                    mask.close()
            except Exception:
                x = start_x + column * (cell_w + gap)
                fallback = _placeholder(cell, palette)
                try:
                    card.paste(fallback, (x, row_y))
                finally:
                    fallback.close()
            finally:
                if image is not None:
                    image.close()
        row_y += cell_h + gap
    return card


def _draw_desc_card(draw: ImageDraw.ImageDraw, description: str, top: int,
                    palette: dict, theme: str) -> int:
    x = render.MARGIN
    width = render.WIDTH - 2 * render.MARGIN
    inner_w = width - 2 * render.CARD_PADDING
    body_font = render.font(16)
    body_emoji = render.font(16, emoji=True)
    lines = render.wrap_rich_text(description, body_font, body_emoji, inner_w)
    line_h = int(16 * 1.5)
    height = render.CARD_PADDING * 2 + 34 + max(1, len(lines)) * line_h
    render.draw_card(draw, (x, top, x + width, top + height), theme)
    inner_x = x + render.CARD_PADDING
    y = _draw_card_title(draw, inner_x, top + render.CARD_PADDING - 6, "正文", palette)
    y += 6
    for line in lines:
        render.draw_rich_text(draw, inner_x, y + render._ascent(body_font),
                              line, body_font, palette["text"], body_emoji)
        y += line_h
    return top + height


def render_asset_preview(item: dict, out_path=None, theme: str = "light") -> str:
    """渲染单条资产预览图；out_path 为空时写入统一的导出图片分类。"""
    from toolbox.output_privacy import clean_text

    codes = render.load_share_codes()
    item = dict(item)
    for key in ("title", "author", "description", "publish_time", "fetched_at"):
        value = item.get(key) or ""
        if type(value) is not str or len(value) > 16384:
            raise ValueError("资产分享图字段超过安全限制")
        item[key] = clean_text(value)
    palette = render.tokens(theme)
    title = re.sub(r"[\r\n]+", " ", item.get("title") or "(无标题)")[:60]
    author = item.get("author") or "-"
    subtitle = (f"{platform_cn(item.get('platform') or '')} · @{author}"
                f" · 发布 {item.get('publish_time') or '—'}"
                f" · 采集 {item.get('fetched_at') or '—'}")
    stats_h = 190
    media_image = _media_card(item, palette)
    desc = (item.get("description") or "").strip()[:300]
    desc_lines = []
    if desc:
        body_font = render.font(16)
        body_emoji = render.font(16, emoji=True)
        desc_lines = render.wrap_rich_text(
            desc, body_font, body_emoji,
            render.WIDTH - 2 * render.MARGIN - 2 * render.CARD_PADDING)
    height = (render.HEADER_H + stats_h + render.FOOTER_H
              + render.BOTTOM_GAP + render.SHARE_CODES_H)
    if media_image is not None:
        height += render.SECTION_GAP + media_image.height
    if desc_lines:
        height += render.SECTION_GAP + (
            render.CARD_PADDING * 2 + 34 + len(desc_lines) * int(16 * 1.5))
    if height > _MAX_PREVIEW_HEIGHT:
        if media_image is not None:
            media_image.close()
        raise ValueError("预览图超过安全高度限制，未生成图片")
    image = Image.new("RGB", (render.WIDTH, height), palette["bg"])
    draw = ImageDraw.Draw(image)
    render.draw_header(draw, title, subtitle, theme)
    y = render.HEADER_H
    y = _draw_stats_card(draw, item, y, palette, theme) + render.SECTION_GAP
    if media_image is not None:
        image.paste(media_image, (render.MARGIN, y))
        y += media_image.height + render.SECTION_GAP
    if desc_lines:
        y = _draw_desc_card(draw, desc, y, palette, theme)
    try:
        render.draw_footer(
            draw, height - render.FOOTER_H - render.BOTTOM_GAP - render.SHARE_CODES_H,
            "资产数据 · 本地媒体", theme)
        render.draw_share_codes(image, height - render.SHARE_CODES_H, theme, codes=codes)
        if out_path is None:
            from datetime import datetime
            from toolbox.config_manager import export_output_dir
            out_dir = export_output_dir("images", datetime.now().strftime("%Y-%m"))
            object_name = f"{item.get('date_part', '')}_{author}_{title}"
            out_path = render.build_output_path(out_dir, "asset", object_name)
        return render.save_share_png(image, out_path)
    finally:
        image.close()
        if media_image is not None:
            media_image.close()

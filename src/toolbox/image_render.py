"""导出图片共享渲染（Pillow + 标准库）。

规范见 `src/skills/ui-visual-spec/references/generated-images.md`：
- 1080 px 基准宽度、固定页头/页脚、卡片/表格 token；
- 只依赖 Pillow 与标准库，不导入 PySide6；
- 页面/业务模块只传数据，不新写第二套色板、字号与页脚。
"""

from __future__ import annotations

import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Iterable, Mapping, Sequence

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1080
MARGIN = 32
CARD_PADDING = 24
SECTION_GAP = 24
CARD_RADIUS = 16
TABLE_HEADER_H = 48
TABLE_ROW_H = 56
HEADER_H = 168
FOOTER_H = 56
BOTTOM_GAP = 16
MAX_HEIGHT = 20000
DPI = 144
APP_NAME = "封茗囧菌数据汇总库"

THEMES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#f3f5f9",
        "card": "#ffffff",
        "surface_alt": "#f0f3f8",
        "text": "#263449",
        "muted": "#5f7089",
        "border": "#dce3ed",
        "accent": "#356bd6",
        "success": "#18754e",
        "danger": "#b93842",
        "warning": "#99600c",
        "flat": "#5f7089",
    },
    "dark": {
        "bg": "#151c29",
        "card": "#1d2737",
        "surface_alt": "#243044",
        "text": "#dce5f3",
        "muted": "#9caec5",
        "border": "#303e52",
        "accent": "#3f76c9",
        "success": "#7cd6af",
        "danger": "#ff969f",
        "warning": "#edc478",
        "flat": "#9caec5",
    },
}

_FONT_CANDIDATES = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
)
_FONT_BOLD_CANDIDATES = (
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsunb.ttf",
)
_EMOJI_FONT_CANDIDATES = (
    "C:/Windows/Fonts/seguiemj.ttf",
    "C:/Windows/Fonts/segui.ttf",
    "C:/Windows/Fonts/seguisym.ttf",
)

_EMOJI_RE = re.compile(
    r"[\U0001F000-\U0001FAFF"
    r"\U00002190-\U000021FF"
    r"\U00002300-\U000023FF"
    r"\U000025A0-\U000025FF"
    r"\U00002600-\U000027BF"
    r"\U00002B00-\U00002BFF"
    r"\U0000FE0E\U0000FE0F"
    r"\U0000200D\U000020E3]"
)

_font_cache: dict[tuple[int, bool, bool], ImageFont.ImageFont] = {}


def tokens(theme: str = "light") -> dict[str, str]:
    """取导出图颜色 token；未知主题回退 brand-light。"""
    return dict(THEMES.get(theme, THEMES["light"]))


def font(size: int, bold: bool = False, emoji: bool = False) -> ImageFont.ImageFont:
    """按 (字号, 字重, emoji) 缓存字体；加载失败回退系统默认字体。"""
    key = (max(1, int(size)), bool(bold), bool(emoji))
    cached = _font_cache.get(key)
    if cached is not None:
        return cached
    candidates = (_EMOJI_FONT_CANDIDATES if emoji else
                  _FONT_BOLD_CANDIDATES if bold else _FONT_CANDIDATES)
    loaded = None
    for path in candidates:
        try:
            loaded = ImageFont.truetype(path, key[0])
            break
        except Exception:
            continue
    if loaded is None:
        try:
            loaded = ImageFont.load_default(size=key[0])
        except Exception:
            loaded = ImageFont.load_default()
    _font_cache[key] = loaded
    return loaded


def _font_length(font_obj: ImageFont.ImageFont, text: str) -> float:
    try:
        return float(font_obj.getlength(text))
    except Exception:
        try:
            return float(font_obj.getbbox(text)[2])
        except Exception:
            return len(text) * 8.0


def _is_emoji(ch: str) -> bool:
    return bool(_EMOJI_RE.match(ch))


def rich_text_width(text: str, main: ImageFont.ImageFont,
                    emoji_font: ImageFont.ImageFont | None = None) -> float:
    """含 emoji 字符串的排版宽度。"""
    if not text:
        return 0.0
    total = 0.0
    segment = ""
    current_emoji = None
    for ch in text:
        use_emoji = _is_emoji(ch) and emoji_font is not None
        if current_emoji is None:
            current_emoji = use_emoji
        if use_emoji == current_emoji:
            segment += ch
        else:
            total += _font_length(emoji_font if current_emoji else main, segment)
            segment, current_emoji = ch, use_emoji
    if segment:
        total += _font_length(emoji_font if current_emoji else main, segment)
    return total


def draw_rich_text(draw: ImageDraw.ImageDraw, x: float, baseline: float, text: str,
                   main: ImageFont.ImageFont, fill: str,
                   emoji_font: ImageFont.ImageFont | None = None) -> float:
    """按基线绘制混排文本，返回结束 x。"""
    if not text:
        return x
    kwargs = {}
    if isinstance(main, ImageFont.FreeTypeFont):
        kwargs["anchor"] = "ls"
    cx = x
    segment = ""
    current_emoji = None
    for ch in text:
        use_emoji = _is_emoji(ch) and emoji_font is not None
        if current_emoji is None:
            current_emoji = use_emoji
        if use_emoji == current_emoji:
            segment += ch
        else:
            current_font = emoji_font if current_emoji else main
            draw.text((cx, baseline), segment, font=current_font, fill=fill, **kwargs)
            cx += _font_length(current_font, segment)
            segment, current_emoji = ch, use_emoji
    if segment:
        current_font = emoji_font if current_emoji else main
        draw.text((cx, baseline), segment, font=current_font, fill=fill, **kwargs)
        cx += _font_length(current_font, segment)
    return cx


def _line_height(font_obj: ImageFont.ImageFont) -> int:
    try:
        ascent, descent = font_obj.getmetrics()
        return int(ascent + descent)
    except Exception:
        return 16


def _ascent(font_obj: ImageFont.ImageFont) -> int:
    try:
        return int(font_obj.getmetrics()[0])
    except Exception:
        return 0


def wrap_rich_text(text: str, main: ImageFont.ImageFont,
                   emoji_font: ImageFont.ImageFont | None, max_width: float) -> list[str]:
    """按排版宽度换行，保留显式 \\n；每行不裁半个字。"""
    if not text:
        return []
    lines: list[str] = []
    current, current_w = "", 0.0
    for ch in str(text).replace("\r", ""):
        if ch == "\n":
            lines.append(current)
            current, current_w = "", 0.0
            continue
        use_emoji = _is_emoji(ch) and emoji_font is not None
        width = _font_length(emoji_font if use_emoji else main, ch)
        if current and current_w + width > max_width:
            lines.append(current)
            current, current_w = ch, width
        else:
            current += ch
            current_w += width
    if current:
        lines.append(current)
    return lines


def ellipsize_rich(text: str, main: ImageFont.ImageFont,
                   emoji_font: ImageFont.ImageFont | None, max_width: float) -> str:
    """超宽时截断并加省略号；不改变换行文本。"""
    if not text or rich_text_width(text, main, emoji_font) <= max_width:
        return text
    suffix = "…"
    suffix_w = rich_text_width(suffix, main, emoji_font)
    kept = ""
    width = 0.0
    for ch in str(text):
        use_emoji = _is_emoji(ch) and emoji_font is not None
        ch_w = _font_length(emoji_font if use_emoji else main, ch)
        if width + ch_w + suffix_w > max_width:
            break
        kept += ch
        width += ch_w
    return kept + suffix


def format_count(value) -> str:
    """数字格式：千分位；万/亿用一位小数。缺失返回 —。"""
    if value is None or value == "":
        return "—"
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return str(value)
    absolute = abs(number)
    if absolute >= 100_000_000:
        return f"{number / 100_000_000:.1f}亿"
    if absolute >= 10_000:
        return f"{number / 10_000:.1f}万"
    return f"{number:,}"


def format_delta(delta) -> tuple[str, str]:
    """返回 (变化文本, token 名)：上涨/下跌/持平均有文字与符号。"""
    if delta is None:
        return "—", "flat"
    try:
        number = int(delta)
    except (TypeError, ValueError):
        return "—", "flat"
    if number > 0:
        return f"↑ +{format_count(number)}", "success"
    if number < 0:
        return f"↓ -{format_count(abs(number))}", "danger"
    return "—", "flat"


def safe_filename_part(text, limit: int = 60) -> str:
    """文件名清洗：去掉非法字符与控制字符，限制长度。"""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(text or ""))
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
    return (cleaned[:limit].strip(" ._") or "未命名")


def build_output_path(output_dir, module: str, object_name: str,
                      suffix: str = ".png", when: datetime | None = None) -> Path:
    """`{module}_{object}_{YYYYMMDD_HHMMSS}.ext`，重名追加 `_2`。"""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now()).strftime("%Y%m%d_%H%M%S")
    stem = f"{safe_filename_part(module, 24)}_{safe_filename_part(object_name, 72)}_{stamp}"
    stem = stem[:116]
    path = out_dir / f"{stem}{suffix}"
    index = 2
    while path.exists():
        path = out_dir / f"{stem}_{index}{suffix}"
        index += 1
    return path


def save_png(image: Image.Image, path, *, write_budget=None, output=None) -> str:
    """sRGB、不透明、144 DPI；先写临时文件再原子替换。"""
    path = Path(path)
    if output is not None:
        import secrets
        temporary = path.with_name(".image_render_" + secrets.token_hex(12) + ".png")
        try:
            with output.open(temporary, max_bytes=32 * 1024 * 1024) as raw:
                sink = write_budget.stream(raw) if write_budget is not None else raw
                with image.convert("RGB") as converted:
                    converted.save(sink, "PNG", dpi=(DPI, DPI), optimize=True)
                sink.flush()
            if write_budget is not None:
                write_budget.check()
            output.replace(temporary, path, overwrite=False)
        finally:
            output.remove_owned(temporary)
        return str(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        prefix=".image_render_", suffix=".png", dir=path.parent, delete=False)
    tmp = Path(handle.name)
    try:
        with handle:
            sink = write_budget.stream(handle) if write_budget is not None else handle
            with image.convert("RGB") as converted:
                converted.save(sink, "PNG", dpi=(DPI, DPI), optimize=True)
            sink.flush()
        if write_budget is not None:
            write_budget.check()
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return str(path)


def footer_text(source: str, page: int | None = None,
                total: int | None = None, when: datetime | None = None) -> str:
    stamp = (when or datetime.now()).strftime("%Y-%m-%d %H:%M")
    text = f"由 {APP_NAME} 生成 · {stamp} · 数据来源：{source or '本地采集记录'}"
    if page is not None and total is not None:
        text += f" · 第 {page} / {total} 页"
    return text


def draw_header(draw: ImageDraw.ImageDraw, title: str, subtitle: str = "",
                theme: str = "light", brand: str = APP_NAME) -> int:
    """固定高度页头；返回内容起始 y（HEADER_H）。"""
    palette = tokens(theme)
    brand_font = font(13)
    draw.text((MARGIN, 24), brand, font=brand_font, fill=palette["muted"])
    title_font = font(32, bold=True)
    title_emoji = font(32, emoji=True)
    title_lines = wrap_rich_text(
        ellipsize_rich(title or "未命名", title_font, title_emoji, WIDTH - 2 * MARGIN),
        title_font, title_emoji, WIDTH - 2 * MARGIN)[:2] or ["未命名"]
    y = 50
    for line in title_lines:
        draw_rich_text(draw, MARGIN, y + _ascent(title_font), line,
                       title_font, palette["text"], title_emoji)
        y += int(32 * 1.45)
    if subtitle:
        sub_font = font(13)
        sub_emoji = font(13, emoji=True)
        sub = ellipsize_rich(subtitle, sub_font, sub_emoji, WIDTH - 2 * MARGIN)
        draw_rich_text(draw, MARGIN, 148, sub, sub_font, palette["muted"], sub_emoji)
    return HEADER_H


def draw_footer(draw: ImageDraw.ImageDraw, y: int, source: str,
                theme: str = "light", page: int | None = None,
                total: int | None = None,
                when: datetime | None = None) -> int:
    palette = tokens(theme)
    draw.line([(MARGIN, y), (WIDTH - MARGIN, y)], fill=palette["border"], width=1)
    text = footer_text(source, page=page, total=total, when=when)
    footer_font = font(13)
    width = _font_length(footer_font, text)
    draw.text(((WIDTH - width) / 2, y + 20), text, font=footer_font, fill=palette["muted"])
    return y + FOOTER_H


def draw_card(draw: ImageDraw.ImageDraw, box: Sequence[float], theme: str = "light",
              radius: int = CARD_RADIUS) -> None:
    palette = tokens(theme)
    draw.rounded_rectangle(tuple(box), radius=radius, fill=palette["card"],
                           outline=palette["border"], width=1)


def _cell(value, palette: Mapping[str, str]):
    if isinstance(value, tuple):
        text = str(value[0]) if value else ""
        color = str(value[1]) if len(value) > 1 and value[1] else palette["text"]
        bold = bool(value[2]) if len(value) > 2 else False
    else:
        text, color, bold = str(value), palette["text"], False
    return text, color, bold


def draw_metric_table(draw: ImageDraw.ImageDraw, x: int, y: int, width: int,
                      headers: Sequence[str], rows: Sequence[Sequence],
                      theme: str = "light",
                      weights: Sequence[float] = (0.4, 0.2, 0.2, 0.2)) -> int:
    """表头 48 px、行高 56 px；首列左对齐，其余右对齐。"""
    palette = tokens(theme)
    weights = list(weights or ())
    if len(weights) != len(headers):
        weights = [1 / len(headers)] * len(headers)
    total_weight = sum(weights) or 1
    edges = [x]
    for weight in weights:
        edges.append(edges[-1] + int(width * weight / total_weight))
    edges[-1] = x + width

    header_font = font(15, bold=True)
    header_emoji = font(15, emoji=True)
    draw.rectangle([x, y, x + width, y + TABLE_HEADER_H], fill=palette["surface_alt"])
    for index, header in enumerate(headers):
        text = str(header)
        text_w = rich_text_width(text, header_font, header_emoji)
        tx = (edges[index] + 16 if index == 0
              else edges[index + 1] - 16 - text_w)
        draw_rich_text(draw, tx, y + (TABLE_HEADER_H - _line_height(header_font)) // 2
                       + _ascent(header_font), text, header_font,
                       palette["muted"], header_emoji)

    cell_font = font(16)
    cell_bold = font(16, bold=True)
    cell_emoji = font(16, emoji=True)
    row_y = y + TABLE_HEADER_H
    for row_index, row in enumerate(rows):
        if row_index % 2 == 0:
            draw.rectangle([x, row_y, x + width, row_y + TABLE_ROW_H],
                           fill=palette["surface_alt"])
        line_y = row_y + (TABLE_ROW_H - _line_height(cell_font)) // 2
        for column, value in enumerate(row[:len(headers)]):
            text, color, bold = _cell(value, palette)
            text_font = cell_bold if bold else cell_font
            text_w = rich_text_width(text, text_font, cell_emoji)
            tx = (edges[column] + 16 if column == 0
                  else edges[column + 1] - 16 - text_w)
            draw_rich_text(draw, tx, line_y + _ascent(text_font), text,
                           text_font, color, cell_emoji)
        row_y += TABLE_ROW_H
    return row_y


def _section_height(section: Mapping) -> int:
    title = str(section.get("title") or "")
    subtitle = str(section.get("subtitle") or "")
    rows = list(section.get("rows") or [])
    notes = list(section.get("notes") or [])
    height = CARD_PADDING * 2
    if title:
        height += 32 + 4
    if subtitle:
        height += 20 + 4
    height += TABLE_HEADER_H + TABLE_ROW_H * max(1, len(rows))
    if not rows:
        height += 0
    height += len(notes) * 22
    return height


def _split_section(section: Mapping, max_rows: int) -> list[dict]:
    rows = list(section.get("rows") or [])
    if len(rows) <= max_rows:
        return [dict(section)]
    chunks = []
    title = str(section.get("title") or "")
    for start in range(0, len(rows), max_rows):
        part = dict(section)
        part["rows"] = rows[start:start + max_rows]
        part["title"] = f"{title}（续）" if start else title
        chunks.append(part)
    return chunks


def _paginate(sections: Sequence[Mapping]) -> list[list[dict]]:
    usable = MAX_HEIGHT - HEADER_H - FOOTER_H - BOTTOM_GAP - MARGIN
    overhead = _section_height({"rows": []})
    max_rows = max(1, (usable - overhead - TABLE_HEADER_H) // TABLE_ROW_H)
    chunks = []
    for section in sections:
        chunks.extend(_split_section(section, max_rows))
    pages: list[list[dict]] = []
    current: list[dict] = []
    current_h = 0
    for chunk in chunks:
        chunk_h = _section_height(chunk)
        extra = chunk_h + (SECTION_GAP if current else 0)
        if current and current_h + extra > usable:
            pages.append(current)
            current, current_h = [chunk], chunk_h
        else:
            current.append(chunk)
            current_h += extra
    if current:
        pages.append(current)
    return pages or [[]]


def _draw_section(draw: ImageDraw.ImageDraw, section: Mapping, top: int,
                  theme: str) -> int:
    palette = tokens(theme)
    card_w = WIDTH - 2 * MARGIN
    card_h = _section_height(section)
    draw_card(draw, (MARGIN, top, MARGIN + card_w, top + card_h), theme)
    x = MARGIN + CARD_PADDING
    inner_w = card_w - 2 * CARD_PADDING
    y = top + CARD_PADDING
    title_font = font(22, bold=True)
    title_emoji = font(22, emoji=True)
    if section.get("title"):
        title = ellipsize_rich(str(section["title"]), title_font, title_emoji, inner_w)
        draw_rich_text(draw, x, y + _ascent(title_font), title,
                       title_font, palette["text"], title_emoji)
        y += 36
    if section.get("subtitle"):
        sub_font = font(13)
        sub_emoji = font(13, emoji=True)
        subtitle = ellipsize_rich(str(section["subtitle"]), sub_font, sub_emoji, inner_w)
        draw_rich_text(draw, x, y + _ascent(sub_font), subtitle,
                       sub_font, palette["muted"], sub_emoji)
        y += 24
    rows = list(section.get("rows") or [])
    if rows:
        y = draw_metric_table(draw, x, y, inner_w,
                              section.get("headers") or ("指标", "上次", "当前", "变化"),
                              rows, theme, section.get("weights") or (0.4, 0.2, 0.2, 0.2))
    else:
        draw_rich_text(draw, x, y + 24, "暂无数据", font(16), palette["muted"],
                       font(16, emoji=True))
        y += TABLE_HEADER_H
    notes = list(section.get("notes") or [])
    if notes:
        note_font = font(13)
        note_emoji = font(13, emoji=True)
        y += 4
        for note in notes:
            text = ellipsize_rich(str(note), note_font, note_emoji, inner_w)
            draw_rich_text(draw, x, y + _ascent(note_font), text,
                           note_font, palette["muted"], note_emoji)
            y += 22
    return top + card_h


def render_report(title: str, subtitle: str, sections: Sequence[Mapping],
                  output_path, theme: str = "light", source: str = "本地采集记录") -> str:
    """通用报表图：页头 → 若干卡片（标题/表格/备注）→ 页脚；超长自动分页。"""
    pages = _paginate(list(sections))
    total = len(pages)
    first_path = Path(output_path)
    for page_index, page_sections in enumerate(pages, 1):
        content_h = sum(_section_height(s) for s in page_sections)
        content_h += SECTION_GAP * max(0, len(page_sections) - 1)
        height = HEADER_H + content_h + FOOTER_H + BOTTOM_GAP
        image = Image.new("RGB", (WIDTH, height), tokens(theme)["bg"])
        draw = ImageDraw.Draw(image)
        draw_header(draw, title, subtitle, theme)
        y = HEADER_H
        for section in page_sections:
            y = _draw_section(draw, section, y, theme)
            y += SECTION_GAP
        draw_footer(draw, height - FOOTER_H - BOTTOM_GAP, source, theme,
                    page=page_index if total > 1 else None,
                    total=total if total > 1 else None)
        path = first_path
        if page_index > 1:
            path = first_path.with_name(
                f"{first_path.stem}_{page_index}{first_path.suffix}")
        save_png(image, path)
    return str(first_path)


# ==================== 评论区长图 ====================

COMMENT_AVATAR = 56
COMMENT_IMAGE_GAP = 8
COMMENT_IMAGE_MAX_H = 640
COMMENT_PAD = 24
COMMENT_MAX_ITEMS = 1000
COMMENT_MAX_IMAGES = 256
COMMENT_MAX_IMAGE_PIXELS = 16_777_216
COMMENT_MAX_INPUT_PIXELS = 40_000_000
COMMENT_MAX_TEXT_BYTES = 2 * 1024 * 1024
COMMENT_MAX_PAGES = 16
COMMENT_MAX_CANVAS_PIXELS = 128_000_000
COMMENT_MAX_PNG_BYTES = 32 * 1024 * 1024
COMMENT_MAX_OUTPUT_BYTES = 128 * 1024 * 1024
COMMENT_RENDER_SECONDS = 30


class CommentRenderError(ValueError):
    """A public-safe failure; never include input text or filesystem details."""


def _comment_reject():
    raise CommentRenderError("评论图片导出格式或资源限制校验失败") from None


def _comment_checkpoint(deadline):
    if monotonic() >= deadline:
        _comment_reject()


class _CommentPngBudget:
    """One sticky encoded-byte budget for every page of a comment export."""
    def __init__(self, deadline):
        self.deadline = deadline
        self.bytes = 0
        self.failed = False

    def reject(self):
        self.failed = True
        _comment_reject()

    def check(self):
        if self.failed:
            _comment_reject()
        if monotonic() >= self.deadline:
            self.reject()

    def stream(self, raw):
        self.check()
        return _CommentPngStream(self, raw)


class _CommentPngStream:
    # No fileno(): Pillow must not bypass the metered Python write interface.
    def __init__(self, budget, raw):
        self.budget, self.raw, self.bytes = budget, raw, 0

    def write(self, data):
        budget = self.budget
        budget.check()
        if (type(data) not in (bytes, bytearray)
                or len(data) > COMMENT_MAX_PNG_BYTES - self.bytes
                or len(data) > COMMENT_MAX_OUTPUT_BYTES - budget.bytes):
            budget.reject()
        self.bytes += len(data)
        budget.bytes += len(data)  # Failed/partial writes never refund quota.
        offset = 0
        try:
            while offset < len(data):
                budget.check()
                written = self.raw.write(data[offset:])
                if type(written) is not int or not 0 < written <= len(data) - offset:
                    budget.reject()
                offset += written
            budget.check()
            return offset
        except Exception:
            budget.reject()

    def flush(self):
        self.budget.check()
        try:
            self.raw.flush()
        except Exception:
            self.budget.reject()
        self.budget.check()


def _comment_input(title, subtitle, comments, source, deadline):
    """Bound data before layout/conversion; keep caller-owned images unchanged."""
    from toolbox.output_privacy import clean_text

    text_bytes = image_count = input_pixels = 0

    def text(value, limit):
        nonlocal text_bytes
        if value is None:
            value = ""
        if type(value) is not str or len(value) > limit:
            _comment_reject()
        size = len(value.encode("utf-8"))
        text_bytes += size
        if size > limit or text_bytes > COMMENT_MAX_TEXT_BYTES:
            _comment_reject()
        # The renderer removes CR; inspect the exact normalized text too.
        # URL percent-encoding can grow a short input, so charge final UTF-8.
        cleaned = clean_text(value.replace("\r", ""))
        cleaned_size = len(cleaned.encode("utf-8"))
        if cleaned_size > limit:
            _comment_reject()
        text_bytes += max(0, cleaned_size - size)
        if text_bytes > COMMENT_MAX_TEXT_BYTES:
            _comment_reject()
        return cleaned

    def image(value):
        nonlocal image_count, input_pixels
        if value is None:
            return
        if type(value) is not Image.Image:
            _comment_reject()
        width, height = value.size
        if type(width) is not int or type(height) is not int or min(width, height) <= 0:
            _comment_reject()
        pixels = width * height
        image_count += 1
        input_pixels += pixels
        if (pixels > COMMENT_MAX_IMAGE_PIXELS or input_pixels > COMMENT_MAX_INPUT_PIXELS
                or image_count > COMMENT_MAX_IMAGES):
            _comment_reject()

    if type(comments) not in (list, tuple) or len(comments) > COMMENT_MAX_ITEMS:
        _comment_reject()
    title, subtitle, source = (text(title, 4096), text(subtitle, 16384), text(source, 4096))
    items = []
    for item in comments:
        _comment_checkpoint(deadline)
        if type(item) is not dict:
            _comment_reject()
        images = item.get("images")
        if images is None:
            images = []
        if type(images) not in (list, tuple) or len(images) > 9:
            _comment_reject()
        avatar = item.get("avatar")
        image(avatar)
        for value in images:
            image(value)
        likes = item.get("likes")
        if likes is not None and type(likes) not in (str, int, float):
            _comment_reject()
        if type(likes) is int and likes.bit_length() > 64:
            _comment_reject()
        if type(likes) is float and not -1e18 <= likes <= 1e18:
            _comment_reject()
        if type(likes) is str:
            likes = text(likes, 64)
        items.append({"avatar": avatar, "images": list(images), "likes": likes,
                      "user": text(item.get("user"), 1024),
                      "text": text(item.get("text"), 16384),
                      "extra": text(item.get("extra"), 4096)})
    _comment_checkpoint(deadline)
    return title, subtitle, items, source


def _fit_image(image, max_w: int, max_h: int):
    """等比缩放到框内，不放大；坏图返回 None。"""
    if image is None:
        return None
    converted = None
    try:
        converted = image.convert("RGB")
        iw, ih = converted.size
        if iw <= 0 or ih <= 0:
            converted.close()
            return None
        scale = min(max_w / iw, max_h / ih, 1.0)
        if scale < 1.0:
            fitted = converted.resize(
                (max(1, int(iw * scale)), max(1, int(ih * scale))), Image.LANCZOS)
            converted.close()
            return fitted
        return converted
    except Exception:
        if converted is not None:
            converted.close()
        return None


def _avatar_image(image, size: int):
    """头像居中裁成正方形再缩放；失败返回 None。"""
    if image is None:
        return None
    try:
        with image.convert("RGB") as converted:
            w, h = converted.size
            side = min(w, h)
            left, top = (w - side) // 2, (h - side) // 2
            with converted.crop((left, top, left + side, top + side)) as cropped:
                return cropped.resize((size, size), Image.LANCZOS)
    except Exception:
        return None


def _comment_layout(item: Mapping, text_w: int) -> dict:
    from toolbox.output_privacy import clean_text

    text = str(item.get("text") or "")
    extra = str(item.get("extra") or "")
    user = str(item.get("user") or "")
    text_font = font(16)
    text_emoji = font(16, emoji=True)
    lines = wrap_rich_text(text, text_font, text_emoji, text_w)
    text_h = len(lines) * 24
    extra_h = 20 if extra else 0
    body_h = 24 + 6 + text_h + extra_h
    body_h = max(COMMENT_AVATAR, body_h)

    image_columns: list[list[Image.Image]] = []
    images_h = 0
    raw_images = [im for im in list(item.get("images") or [])[:9] if im is not None]
    if len(raw_images) == 1:
        fitted = _fit_image(raw_images[0], text_w, COMMENT_IMAGE_MAX_H)
        if fitted is not None:
            image_columns = [[fitted]]
            images_h = fitted.size[1]
    elif raw_images:
        col_w = max(1, (text_w - COMMENT_IMAGE_GAP) // 2)
        fitted = [_fit_image(im, col_w, COMMENT_IMAGE_MAX_H) for im in raw_images]
        fitted = [im for im in fitted if im is not None]

        columns: list[list[Image.Image]] = [[], []]
        heights = [0, 0]
        for image in fitted:
            column = 0 if heights[0] <= heights[1] else 1
            columns[column].append(image)
            heights[column] += image.size[1] + COMMENT_IMAGE_GAP
        image_columns = [col for col in columns if col]
        if image_columns:
            images_h = max(heights) - COMMENT_IMAGE_GAP

    row_h = COMMENT_PAD * 2 + body_h + (images_h + 10 if images_h else 0)
    likes = item.get("likes")
    like_text = (clean_text(f"赞 {format_count(likes)}")
                 if likes not in (None, "", 0, "0") else "")
    return {
        "user": user,
        "like_text": like_text,
        "lines": lines,
        "extra": extra,
        "images": image_columns,
        "images_h": images_h,
        "row_h": row_h,
    }


def _draw_comment_row(draw: ImageDraw.ImageDraw, image: Image.Image,
                      item: Mapping, layout: Mapping, x: int, y: int,
                      content_w: int, theme: str) -> None:
    from toolbox.output_privacy import clean_text

    palette = tokens(theme)
    avatar = _avatar_image(item.get("avatar"), COMMENT_AVATAR)
    if avatar is not None:
        try:
            with Image.new("L", (COMMENT_AVATAR, COMMENT_AVATAR), 0) as mask:
                ImageDraw.Draw(mask).ellipse((0, 0, COMMENT_AVATAR, COMMENT_AVATAR), fill=255)
                image.paste(avatar, (x, y + COMMENT_PAD), mask)
        finally:
            avatar.close()
    else:
        box = (x, y + COMMENT_PAD, x + COMMENT_AVATAR, y + COMMENT_PAD + COMMENT_AVATAR)
        draw.ellipse(box, fill=palette["surface_alt"], outline=palette["border"], width=1)
        initial = (layout["user"] or "?")[:1]
        initial_font = font(20, bold=True)
        initial_w = _font_length(initial_font, initial)
        draw.text((x + (COMMENT_AVATAR - initial_w) / 2,
                   y + COMMENT_PAD + (COMMENT_AVATAR - 20) / 2),
                  initial, font=initial_font, fill=palette["muted"])

    text_x = x + COMMENT_AVATAR + 16
    text_w = content_w - COMMENT_AVATAR - 16
    user_font = font(16, bold=True)
    user_emoji = font(16, emoji=True)
    like_font = font(14)
    like_w = _font_length(like_font, layout["like_text"]) if layout["like_text"] else 0
    user_max = text_w - (like_w + 8 if like_w else 0)
    user_text = clean_text(ellipsize_rich(layout["user"], user_font, user_emoji, user_max))
    draw_rich_text(draw, text_x, y + COMMENT_PAD + _ascent(user_font),
                   user_text, user_font, palette["text"], user_emoji)
    if layout["like_text"]:
        draw.text((x + content_w - like_w, y + COMMENT_PAD + 2),
                  layout["like_text"], font=like_font, fill=palette["accent"])

    text_font = font(16)
    text_emoji = font(16, emoji=True)
    ty = y + COMMENT_PAD + 30
    for line in layout["lines"]:
        draw_rich_text(draw, text_x, ty + _ascent(text_font), line,
                       text_font, palette["text"], text_emoji)
        ty += 24
    if layout["extra"]:
        extra_font = font(13)
        draw_rich_text(draw, text_x, ty + _ascent(extra_font), layout["extra"],
                       extra_font, palette["muted"])
        ty += 20
    if layout["images"]:
        ty += 10
        for column_index, column in enumerate(layout["images"]):
            image_y = ty
            image_x = text_x + column_index * (
                max(1, (text_w - COMMENT_IMAGE_GAP) // 2) + COMMENT_IMAGE_GAP)
            for im in column:
                image.paste(im, (image_x, image_y))
                image_y += im.size[1] + COMMENT_IMAGE_GAP


def _comment_pages(layouts: Sequence[Mapping]) -> list[list[Mapping]]:
    if type(layouts) not in (list, tuple) or len(layouts) > COMMENT_MAX_ITEMS:
        _comment_reject()
    available = MAX_HEIGHT - HEADER_H - FOOTER_H - BOTTOM_GAP
    pages: list[list[Mapping]] = []
    current: list[Mapping] = []
    current_h = 16
    for layout in layouts:
        needed = layout["row_h"]
        if type(needed) is not int or needed <= 0 or needed + 32 > available:
            _comment_reject()
        if current and current_h + needed + 16 > available:
            pages.append(current)
            current, current_h = [layout], 16 + needed
        else:
            current.append(layout)
            current_h += needed
    if current:
        pages.append(current)
    pages = pages or [[]]
    if len(pages) > COMMENT_MAX_PAGES:
        _comment_reject()
    total_pixels = sum(WIDTH * (HEADER_H + FOOTER_H + BOTTOM_GAP +
                               (32 + sum(row["row_h"] for row in page) if page else 120))
                       for page in pages)
    if total_pixels > COMMENT_MAX_CANVAS_PIXELS:
        _comment_reject()
    return pages


def _comment_text_preflight(title, subtitle, layouts, source, total, stamp, text_w):
    """Charge final layout text, including generated labels and repeated headers."""
    from toolbox.output_privacy import clean_text

    count = 0

    def charge(value):
        nonlocal count
        count += len(value.encode("utf-8"))
        if count > COMMENT_MAX_TEXT_BYTES:
            _comment_reject()

    # draw_header performs these transformations. Refuse a secret produced by
    # truncation before the shared painter receives any canvas.
    title_font, title_emoji = font(32, bold=True), font(32, emoji=True)
    title_lines = wrap_rich_text(
        ellipsize_rich(title or "未命名", title_font, title_emoji, WIDTH - 2 * MARGIN),
        title_font, title_emoji, WIDTH - 2 * MARGIN)[:2] or ["未命名"]
    header = [APP_NAME, *title_lines]
    if subtitle:
        header.append(ellipsize_rich(subtitle, font(13), font(13, emoji=True),
                                     WIDTH - 2 * MARGIN))
    for value in header:
        if clean_text(value) != value:
            _comment_reject()
    for index in range(1, total + 1):
        for value in header:
            charge(value)
        footer = footer_text(source, index if total > 1 else None,
                             total if total > 1 else None, stamp)
        if clean_text(footer) != footer:
            _comment_reject()
        charge(footer)
    if not layouts:
        charge("暂无评论")
    for layout in layouts:
        # get() also permits preflight-only layout test doubles; production
        # layouts always contain these exact bounded strings.
        like_text = layout.get("like_text", "")
        user = layout.get("user", "")
        like_w = _font_length(font(14), like_text) if like_text else 0
        user = clean_text(ellipsize_rich(
            user, font(16, bold=True), font(16, emoji=True),
            text_w - (like_w + 8 if like_w else 0)))
        for value in [user, like_text, layout.get("extra", ""),
                      *layout.get("lines", [])]:
            charge(value)


def render_comment_feed(title: str, subtitle: str, comments: Sequence[Mapping],
                        output_path, theme: str = "light",
                        source: str = "评论区采集", output=None) -> str:
    """评论区长图：页头 → 评论卡片（头像/昵称/点赞/正文/图片）→ 页脚。

    comments 只传数据：avatar / user / likes / text / extra / images；
    图片已由调用方下载好，渲染阶段不发网络请求。超出 20000 px 自动分页。
    """
    layouts = []
    try:
        deadline = monotonic() + COMMENT_RENDER_SECONDS
        if type(theme) is not str:
            _comment_reject()
        title, subtitle, source_items, source_text = _comment_input(
            title, subtitle, comments, source, deadline)
        source_text = source_text or "评论区采集"
        card_w = WIDTH - 2 * MARGIN
        content_w = card_w - 2 * COMMENT_PAD
        text_w = content_w - COMMENT_AVATAR - 16
        for item in source_items:
            _comment_checkpoint(deadline)
            layouts.append(_comment_layout(item, text_w))
        _comment_checkpoint(deadline)
        pages = _comment_pages(layouts)
        total = len(pages)
        first_path = Path(output_path)
        stamp = datetime.now()
        item_cursor = 0
        _comment_text_preflight(title, subtitle, layouts, source_text, total, stamp, text_w)
        write_budget = _CommentPngBudget(deadline)

        for page_index, page_layouts in enumerate(pages, 1):
            _comment_checkpoint(deadline)
            page_items = source_items[item_cursor:item_cursor + len(page_layouts)]
            item_cursor += len(page_layouts)
            content_h = 32 + sum(layout["row_h"] for layout in page_layouts)
            if not page_layouts:
                content_h = 120
            height = HEADER_H + content_h + FOOTER_H + BOTTOM_GAP
            with Image.new("RGB", (WIDTH, height), tokens(theme)["bg"]) as image:
                draw = ImageDraw.Draw(image)
                draw_header(draw, title, subtitle, theme)
                draw_card(draw, (MARGIN, HEADER_H, WIDTH - MARGIN, HEADER_H + content_h), theme)
                if not page_layouts:
                    empty_font = font(16)
                    empty = "暂无评论"
                    draw.text(((WIDTH - _font_length(empty_font, empty)) / 2,
                               HEADER_H + 46), empty, font=empty_font,
                              fill=tokens(theme)["muted"])
                else:
                    y = HEADER_H + 16
                    for index, (item, layout) in enumerate(zip(page_items, page_layouts)):
                        _comment_checkpoint(deadline)
                        _draw_comment_row(draw, image, item, layout,
                                          MARGIN + COMMENT_PAD, y, content_w, theme)
                        y += layout["row_h"]
                        if index < len(page_layouts) - 1:
                            draw.line([(MARGIN + COMMENT_PAD, y),
                                       (WIDTH - MARGIN - COMMENT_PAD, y)],
                                      fill=tokens(theme)["border"], width=1)
                draw_footer(draw, height - FOOTER_H - BOTTOM_GAP, source_text, theme,
                            page=page_index if total > 1 else None,
                            total=total if total > 1 else None, when=stamp)
                path = first_path
                if page_index > 1:
                    path = first_path.with_name(
                        f"{first_path.stem}_{page_index}{first_path.suffix}")
                _comment_checkpoint(deadline)
                save_png(image, path, write_budget=write_budget, output=output)
                _comment_checkpoint(deadline)
        return str(first_path)
    except Exception:
        _comment_reject()
    finally:
        for layout in layouts:
            for column in layout.get("images", []):
                for image in column:
                    try:
                        image.close()
                    except Exception:
                        pass


# ==================== 账号追踪仪表盘 ====================
# 参考样式：深色底 + 双列平台卡片 + 平台色左边条 + 合计卡。
# 平台色只用于平台身份识别，不参与涨跌语义；涨跌仍用 success/danger。

PLATFORM_ACCENTS: dict[str, str] = {
    "bilibili": "#fb7299",
    "douyin": "#fe2c55",
    "weibo": "#ff8200",
    "kuaishou": "#ff5000",
    "xiaohongshu": "#ff2442",
    "netease": "#e23a3a",
    "qq": "#31c27c",
    "kugou": "#2ea7ff",
    "kuwo": "#ffb020",
    "fivesing": "#ff7a45",
}
ACCENT_FALLBACK = "#3f76c9"

DASH_HEADER_H = 150
DASH_CARD_H = 196
DASH_WIDE_H = 224
DASH_CARD_GAP = 20
DASH_TOTAL_H = 132


def platform_accent(platform_key: str) -> str:
    """平台英文标识 → 固定身份色；未知平台用中性强调色。"""
    return PLATFORM_ACCENTS.get(str(platform_key or "").lower(), ACCENT_FALLBACK)


def _center_text(draw: ImageDraw.ImageDraw, y: int, text: str,
                 font_obj: ImageFont.ImageFont, fill: str,
                 emoji_font: ImageFont.ImageFont | None = None) -> None:
    width = rich_text_width(text, font_obj, emoji_font)
    draw_rich_text(draw, (WIDTH - width) / 2, y + _ascent(font_obj), text,
                   font_obj, fill, emoji_font)


def _draw_dash_card(draw: ImageDraw.ImageDraw, box: Sequence[float],
                    card: Mapping, theme: str, wide: bool = False) -> None:
    palette = tokens(theme)
    x1, y1, x2, y2 = box
    draw_card(draw, box, theme)
    accent = str(card.get("accent") or ACCENT_FALLBACK)
    draw.rounded_rectangle((x1, y1, x1 + 6, y2), radius=3, fill=accent)
    inner_w = (x2 - x1) - 2 * CARD_PADDING
    title = f"{card.get('platform') or '未知'} · {card.get('account') or '账号'}"
    title_font = font(18, bold=True)
    title_emoji = font(18, emoji=True)
    title = ellipsize_rich(title, title_font, title_emoji, inner_w)
    draw_rich_text(draw, x1 + CARD_PADDING, y1 + 24 + _ascent(title_font),
                   title, title_font, accent, title_emoji)
    metrics = list(card.get("metrics") or [])
    if wide and metrics:
        # 单账号：指标横向分栏，避免半宽卡片旁边大块留白。
        count = len(metrics)
        gap = 24
        col_w = (inner_w - gap * (count - 1)) / count
        for index, metric in enumerate(metrics):
            label, value, delta_text, direction = metric
            cx = x1 + CARD_PADDING + index * (col_w + gap)
            label_font = font(13)
            value_font = font(30, bold=True)
            delta_font = font(14, bold=True)
            draw_rich_text(draw, cx, y1 + 78, str(label), label_font,
                           palette["muted"])
            draw_rich_text(draw, cx, y1 + 104 + _ascent(value_font),
                           str(value), value_font, palette["text"])
            if delta_text:
                draw_rich_text(draw, cx, y1 + 154 + _ascent(delta_font),
                               str(delta_text), delta_font,
                               palette.get(str(direction or "flat"),
                                           palette["flat"]))
    else:
        y = y1 + 58
        for index, metric in enumerate(metrics):
            label, value, delta_text, direction = metric
            label_font = font(13)
            value_font = font(22 if index == 0 else 17, bold=True)
            delta_font = font(13, bold=True)
            draw_rich_text(draw, x1 + CARD_PADDING, y + _ascent(label_font),
                           str(label), label_font, palette["muted"])
            draw_rich_text(draw, x1 + CARD_PADDING + 96, y + _ascent(value_font),
                           str(value), value_font, palette["text"])
            if delta_text:
                delta_w = _font_length(delta_font, str(delta_text))
                draw_rich_text(draw, x2 - CARD_PADDING - delta_w,
                               y + _ascent(value_font), str(delta_text),
                               delta_font,
                               palette.get(str(direction or "flat"),
                                           palette["flat"]))
            y += 36
    note = str(card.get("note") or "")
    if note:
        note_font = font(11)
        note = ellipsize_rich(note, note_font, None, inner_w)
        draw_rich_text(draw, x1 + CARD_PADDING, y2 - 22,
                       note, note_font, palette["muted"])


def render_account_dashboard(title: str, subtitle: str, cards: Sequence[Mapping],
                             output_path, theme: str = "dark",
                             total: Mapping | None = None,
                             source: str = "本地采集记录") -> str:
    """账号追踪仪表盘：深色双列平台卡片 + 合计卡 + 固定页脚。

    cards: [{
        "platform": "B站", "account": "账号名", "accent": "#fb7299",
        "metrics": [("粉丝量", "1.2万", "↑ +345", "success"), ...],
        "note": "上次 2026-11-16 → 本次 2026-11-17",
    }]
    total: {"label": "粉丝量合计（8 平台）", "value": "1857.76万",
            "delta": "↓ -1,093", "direction": "danger"}
    """
    palette = tokens(theme)
    cards = list(cards or [])
    if not cards:
        raise ValueError("没有可导出的账号数据")
    single = len(cards) == 1
    card_w = WIDTH - 2 * MARGIN if single else \
        (WIDTH - 2 * MARGIN - DASH_CARD_GAP) // 2
    card_h = DASH_WIDE_H if single else DASH_CARD_H
    columns = 1 if single else 2
    rows = (len(cards) + columns - 1) // columns
    content_h = rows * card_h + max(0, rows - 1) * DASH_CARD_GAP
    if total:
        content_h += DASH_CARD_GAP + DASH_TOTAL_H
    height = DASH_HEADER_H + content_h + FOOTER_H + BOTTOM_GAP
    image = Image.new("RGB", (WIDTH, height), palette["bg"])
    draw = ImageDraw.Draw(image)

    brand_font = font(12)
    _center_text(draw, 22, APP_NAME, brand_font, palette["muted"])
    title_font = font(32, bold=True)
    title_emoji = font(32, emoji=True)
    title_text = ellipsize_rich(title or "账号数据", title_font, title_emoji,
                                WIDTH - 2 * MARGIN)
    _center_text(draw, 52, title_text, title_font, palette["text"], title_emoji)
    if subtitle:
        sub_font = font(13)
        sub_emoji = font(13, emoji=True)
        sub_text = ellipsize_rich(subtitle, sub_font, sub_emoji, WIDTH - 2 * MARGIN)
        _center_text(draw, 108, sub_text, sub_font, palette["muted"], sub_emoji)

    y = DASH_HEADER_H
    for index, card in enumerate(cards):
        column = index % columns
        row = index // columns
        x = MARGIN + column * (card_w + DASH_CARD_GAP)
        top = y + row * (card_h + DASH_CARD_GAP)
        _draw_dash_card(draw, (x, top, x + card_w, top + card_h), card, theme,
                        wide=single)
    y += content_h

    if total:
        top = DASH_HEADER_H + rows * card_h + (rows - 1) * DASH_CARD_GAP \
            + DASH_CARD_GAP
        draw_card(draw, (MARGIN, top, WIDTH - MARGIN, top + DASH_TOTAL_H), theme)
        label_font = font(15, bold=True)
        label = str(total.get("label") or "粉丝量合计")
        label = ellipsize_rich(label, label_font, font(15, emoji=True),
                               WIDTH - 2 * MARGIN - 2 * CARD_PADDING)
        _center_text(draw, top + 18, label, label_font, palette["warning"])
        value_font = font(40, bold=True)
        value = str(total.get("value") or "—")
        delta = str(total.get("delta") or "")
        delta_font = font(16, bold=True)
        value_w = _font_length(value_font, value)
        delta_w = _font_length(delta_font, delta) if delta else 0
        gap = 14 if delta else 0
        start = (WIDTH - value_w - gap - delta_w) / 2
        baseline = top + 52 + _ascent(value_font)
        draw_rich_text(draw, start, baseline, value, value_font, palette["text"])
        if delta:
            draw_rich_text(draw, start + value_w + gap, baseline, delta,
                           delta_font,
                           palette.get(str(total.get("direction") or "flat"),
                                       palette["flat"]))

    draw_footer(draw, height - FOOTER_H - BOTTOM_GAP, source, theme)
    save_png(image, output_path)
    return str(output_path)


def shift_color(delta: int, theme: str = "light") -> str:
    """涨跌颜色 token，供业务模块组装单元格时使用。"""
    palette = tokens(theme)
    if delta > 0:
        return palette["success"]
    if delta < 0:
        return palette["danger"]
    return palette["flat"]

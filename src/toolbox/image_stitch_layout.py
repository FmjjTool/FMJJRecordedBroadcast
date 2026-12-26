"""长图拼接的纯像素布局。源裁切框和目标矩形均按列表顺序返回，供预览和导出共用。"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import accumulate
from math import ceil

from .image_crop_bounds import valid_size

WHITE_RGB = (255, 255, 255)
MAX_IMAGES = 64
MAX_GAP = MAX_MARGIN = MAX_RADIUS = 200
MAX_COUNT = 6
MAX_OUTPUT_PIXELS = 64_000_000
MAX_OUTPUT_SIDE = 100_000
RATIOS = ("1:1", "9:16", "16:9", "3:4", "4:3", "3:2", "2:3")


class StitchError(RuntimeError):
    """可以直接显示的拼接错误，不包含路径或底层异常。"""


@dataclass(frozen=True)
class StitchItem:
    path: str
    width: int
    height: int
    preview: bytes = field(repr=False)
    digest: bytes = field(repr=False)
    trim: tuple[int, int, int, int] = (0, 0, 0, 0)


@dataclass(frozen=True)
class StitchOptions:
    horizontal: bool = False
    sizing: str = "largest"
    gap: int = 0
    transparent: bool = False
    mode: str = "strip"
    count: int = 3
    column_first: bool = False
    ratio: str = "1:1"
    band: int = 20
    skip_bottom: int = 0
    margin: int = 0
    radius: int = 0
    background: tuple[int, int, int] = WHITE_RGB


@dataclass(frozen=True)
class StitchLayout:
    width: int
    height: int
    rects: tuple[tuple[int, int, int, int], ...]  # x, y, width, height
    boxes: tuple[tuple[int, int, int, int], ...] = ()  # left, top, right, bottom，右下不含


def _integers(values, count, limit):
    return (type(values) is tuple and len(values) == count
            and all(type(n) is int and 0 <= n <= limit for n in values))


def _validate(o):
    if (not isinstance(o, StitchOptions)
            or any(type(v) is not bool for v in (o.horizontal, o.transparent, o.column_first))
            or type(o.sizing) is not str or o.sizing not in ("largest", "smallest", "original")
            or type(o.mode) is not str
            or o.mode not in ("strip", "columns", "rows", "template", "subtitle")
            or type(o.ratio) is not str or o.ratio not in RATIOS):
        raise StitchError("请检查拼接模式、方向、尺寸和画布比例")
    minimum = 2 if o.mode in ("columns", "rows") else 1
    if type(o.count) is not int or not minimum <= o.count <= MAX_COUNT:
        raise StitchError(f"行数或列数须为 {minimum}–{MAX_COUNT}")
    if (not _integers((o.gap, o.margin, o.radius), 3, MAX_GAP)
            or not _integers(o.background, 3, 255)):
        raise StitchError("请检查图片间距、外边距、圆角和背景设置")
    if not _integers((o.band, o.skip_bottom), 2, 100) or o.band == 0 or o.band + o.skip_bottom > 100:
        raise StitchError("台词高度须大于零，与底部留空比例之和不能超过 100%")


def _box(item, index, o):
    if (not isinstance(item, StitchItem) or not valid_size(item.width, item.height)
            or not _integers(item.trim, 4, max(item.width, item.height))):
        raise StitchError(f"第 {index + 1} 张图片尺寸或裁切值无效")
    left, top, right, bottom = item.trim
    right, bottom = item.width - right, item.height - bottom
    if left >= right or top >= bottom:
        raise StitchError(f"第 {index + 1} 张图片裁切后至少要保留 1 像素宽和高")
    if o.mode == "subtitle" and index:
        height = bottom - top
        bottom -= min(height - 1, (height * o.skip_bottom + 50) // 100)
        top = max(top, bottom - max(1, (height * o.band + 50) // 100))
    return left, top, right, bottom


def _scale(value, target, source):
    return max(1, (value * target + source // 2) // source)


def _strip(sizes, o):
    if o.horizontal:
        sizes = [(h, w) for w, h in sizes]
    choose = min if o.sizing == "smallest" else max
    span = choose(width for width, _ in sizes)
    rects = []
    offset = 0
    for width, height in sizes:
        if o.sizing != "original":
            height = _scale(height, span, width)
            width = span
        left = (span - width) // 2
        rects.append((offset, left, height, width) if o.horizontal else (left, offset, width, height))
        offset += height + o.gap
    return rects


def _columns(sizes, o, columns, width):
    # 各列独立向下堆叠，不为对齐横线裁掉不同比例的图片。
    heights = [0] * columns
    per_column, extra = divmod(len(sizes), columns)
    order = ([col for col in range(columns) for _ in range(per_column + (col < extra))]
             if o.column_first else [i % columns for i in range(len(sizes))])
    rects = []
    for col, (w, h) in zip(order, sizes):
        height = _scale(h, width, w)
        rects.append((col * (width + o.gap), heights[col], width, height))
        heights[col] += height + o.gap
    return rects


def _row_groups(aspects, count, column_first):
    n = len(aspects)
    if column_first:
        return [range(i, n, count) for i in range(count)]
    # 行优先保留连续片段，以累积宽高比等分，尽量避免相邻行高度悬殊。
    sums = list(accumulate(aspects, initial=0))
    cuts = [0]
    for i in range(1, count):
        target = sums[-1] * i / count
        cuts.append(min(range(cuts[-1] + 1, n - count + i + 1), key=lambda j: abs(sums[j] - target)))
    return [range(start, end) for start, end in zip(cuts, cuts[1:] + [n])]


def _rows(aspects, groups, gap, width):
    rects = [None] * len(aspects)
    y = 0
    for row in groups:
        available = width - gap * (len(row) - 1)
        unit = available / sum(aspects[i] for i in row)
        height = max(1, round(unit))
        # 对累计宽度取整，最后一个边界固定在整行右侧，避免舍入造成白缝。
        edge = used = 0
        for j, i in enumerate(row):
            edge += unit * aspects[i]
            end = min(available - (len(row) - j - 1), max(used + 1, round(edge)))
            rects[i] = (used + gap * j, y, end - used, height)
            used = end
        y += height + gap
    return rects


def _center_crop(box, width, height):
    left, top, right, bottom = box
    w, h = right - left, bottom - top
    cw, ch = min(w, _scale(h, width, height)), min(h, _scale(w, height, width))
    x, y = left + (w - cw) // 2, top + (h - ch) // 2
    return x, y, x + cw, y + ch


def _template(n, o, columns, rows, width, height):
    # 末行不足指定列数时由剩余图片均分，整图不留空槽。
    rects = []
    usable_h = height - o.gap * (rows - 1)
    for r in range(rows):
        cells = min(columns, n - r * columns)
        usable_w = width - o.gap * (cells - 1)
        y = usable_h * r // rows
        h = usable_h * (r + 1) // rows - y
        for c in range(cells):
            x = usable_w * c // cells
            w = usable_w * (c + 1) // cells - x
            rects.append((x + c * o.gap, y + r * o.gap, w, h))
    if o.column_first:
        rects = [rect for c in range(columns) for rect in rects[c::columns]]
    return rects


def _layout(sizes, o):
    """返回生成目标矩形的函数和可调尺寸区间。条带模式严格保留用户指定尺寸。"""
    count = min(o.count, len(sizes))
    widest = max(w for w, _ in sizes)
    if o.mode == "strip":
        return lambda _: _strip(sizes, o), 1, 1
    if o.mode in ("columns", "subtitle"):
        columns = count if o.mode == "columns" else 1
        width = widest if o.mode == "columns" else sizes[0][0]
        return lambda w: _columns(sizes, o, columns, w), 1, width
    if o.mode == "rows":
        aspects = [w / h for w, h in sizes]
        groups = _row_groups(aspects, count, o.column_first)
        width = max(sum(sizes[i][0] for i in row) + o.gap * (len(row) - 1) for row in groups)
        minimum = max(map(len, groups)) * (1 + o.gap) - o.gap
        return lambda w: _rows(aspects, groups, o.gap, w), minimum, width

    rows = ceil(len(sizes) / count)
    p, q = map(int, o.ratio.split(":"))
    margin = o.margin * 2
    minimum = max(ceil((margin + (count - 1) * o.gap + count) / p),
                  ceil((margin + (rows - 1) * o.gap + rows) / q))
    desired = ceil((margin + (count - 1) * o.gap + widest * count) / p)

    def template(scale):
        return _template(len(sizes), o, count, rows, p * scale - margin, q * scale - margin)

    return template, minimum, max(desired, minimum)


def plan_layout(items, options: StitchOptions) -> StitchLayout:
    """用裁切后的尺寸排版。自动布局超限时只缩小图片，保留边距和间距。"""
    if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_IMAGES:
        raise StitchError(f"请选择 1–{MAX_IMAGES} 张有效图片")
    _validate(options)
    boxes = tuple(_box(item, i, options) for i, item in enumerate(items))
    sizes = [(right - left, bottom - top) for left, top, right, bottom in boxes]
    build, low, high = _layout(sizes, options)
    size = high
    margin = options.margin
    best = None
    while low <= high:
        rects = build(size)
        width = max(x + w for x, _, w, _ in rects) + 2 * margin
        height = max(y + h for _, y, _, h in rects) + 2 * margin
        if max(width, height) > MAX_OUTPUT_SIDE or width * height > MAX_OUTPUT_PIXELS:
            high = size - 1
        else:
            best = (width, height, rects)
            low = size + 1
        size = (low + high) // 2
    if best is None:
        raise StitchError("长图不能超过 6400 万像素或单边 100000 像素，请缩小尺寸或减少图片")
    width, height, rects = best
    if options.mode == "template":
        boxes = tuple(_center_crop(box, w, h) for box, (_, _, w, h) in zip(boxes, rects))
    placed = tuple((x + margin, y + margin, w, h) for x, y, w, h in rects)
    return StitchLayout(width, height, placed, boxes)

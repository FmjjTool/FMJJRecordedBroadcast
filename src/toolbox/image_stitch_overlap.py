"""识别连续截图的顺序和原图裁边。无法确定的接缝保留两侧。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PureWindowsPath
import re

from PIL import Image, ImageChops

from .image_crop_bounds import valid_size
from .image_stitch import MAX_IMAGES, StitchError, StitchItem, _check, _read


@dataclass(frozen=True)
class StitchDetection:
    order: tuple[int, ...]  # 在原列表中的索引。裁边和接缝按结果顺序排列。
    trims: tuple[tuple[int, int, int, int], ...]
    short_seams: tuple[int, ...]  # 只对齐到卡片边缘的接缝，第一处为 1。


@dataclass(frozen=True)
class _Join:
    before: int
    after: int
    viewport: tuple[int, int] | None = None
    short: bool = False


# 压缩只作用在垂直于滚动的方向，接缝坐标仍精确到原图像素。
def _strip(item, horizontal, cancel):
    if not valid_size(item.width, item.height):
        raise StitchError("原图尺寸无效，请重新添加图片")
    if not isinstance(item.digest, bytes) or len(item.digest) != 32:
        raise StitchError("缺少原图校验信息，请重新添加图片")
    source, _ = _read(item.path, item.digest)
    with source:
        _check(cancel)
        if source.size != (item.width, item.height):
            raise StitchError("原图尺寸已变化，请重新添加图片")
        if horizontal:
            small = source.resize((source.width, min(source.height, 96)), Image.Resampling.BOX)
            return small.transpose(Image.Transpose.TRANSPOSE)
        return source.resize((min(source.width, 96), source.height), Image.Resampling.BOX)


def _anchors(strip, coarse):
    """相邻两行的特征须在同张图中唯一。量化亮度的第二轮允许轻微压缩差异。"""
    if coarse:
        data = strip.convert("L").resize((8, strip.height), Image.Resampling.BOX).tobytes()
        data = data.translate(bytes(i // 16 for i in range(256)))
        stride = 8
    else:
        data = strip.tobytes()
        stride = strip.width * 4
    positions = {}
    for y in range(strip.height - 1):
        key = hash(data[y * stride:(y + 2) * stride])
        positions[key] = -1 if key in positions else y
    return positions


def _matching_rows(first, second):
    """同时检查整行误差和局部峰值，避免白底列表中的个别数字被平均掉。"""
    diff = ImageChops.difference(first, second)
    error = ImageChops.lighter(diff.convert("L"), diff.getchannel("A"))
    means = error.resize((1, error.height), Image.Resampling.BOX).tobytes()
    data, stride = error.tobytes(), error.width
    return bytes(mean <= 4 and max(data[y * stride:(y + 1) * stride]) <= 24
                 for y, mean in enumerate(means))


def _gesture_bar(a, b):
    """底部手势条覆盖在可滚动内容上，只有居中的短横线固定不动。"""
    if a.width < 80 or a.height < 4:
        return False

    def marks(image):
        left, right = image.width * 2 // 5, image.width * 3 // 5
        pixels = image.convert("L").tobytes()
        for y in range(image.height):
            line = pixels[y * image.width:(y + 1) * image.width]
            center = line[left:right]
            sides = line[5:left // 2] + line[-(left // 2):-5]
            outside = sum(sides) / len(sides)
            yield (1 if max(center) < 35 and outside > 90 else
                   2 if min(center) > 220 and outside < 165 else 0)

    same = bytes(x if x == y else 0 for x, y in zip(marks(a), marks(b)))
    return re.search(rb"\x01{3,}|\x02{3,}", same[:a.height // 2 + 3]) is not None


def _fixed_edge(first, second, size, *, end):
    if not size:
        return True
    if size > min(first.height, second.height) // 3:
        return False

    def edge(strip):
        y = strip.height - size if end else 0
        return strip.crop((0, y, strip.width, y + size))

    a, b = edge(first), edge(second)
    if sum(_matching_rows(a, b)) >= size * 0.85:
        return True
    height = min(first.height, second.height)
    if end:
        return size <= height // 24 and _gesture_bar(a, b)
    # 顶部状态栏中，时间和电量的少量数字会变化。正文仍按逐行峰值校验。
    if height < 600 or size < 32 or size > height // 5:
        return False
    diff = ImageChops.difference(a, b)
    error = ImageChops.lighter(diff.convert("L"), diff.getchannel("A"))
    clock = error.crop((0, 0, a.width, min(size, height // 16)))
    changed = sum(error.histogram()[25:])
    return changed <= size * a.width * 0.012 and sum(clock.histogram()[25:]) >= changed * 0.9


def _votes(first, second, minimum, cancel):
    height = min(first.height, second.height)
    votes = defaultdict(set)
    for coarse in (False, True):
        _check(cancel)
        a, b = _anchors(first, coarse), _anchors(second, coarse)
        for key, y in b.items():
            if y < 0:
                continue
            shift = a.get(key, -1) - y
            overlap = first.height - shift
            if minimum <= overlap < height:
                votes[shift].add(y)
    return votes


def _seam(first, second, cancel):
    """候选位移投票，再逐行验证。仅允许两端存在位置不动的工具栏。"""
    height = min(first.height, second.height)
    minimum = max(20, min(96, height // 16))
    votes = _votes(first, second, minimum, cancel)
    # 纹理重复或滚动方向不确定时，宁可留给用户手调。
    candidates = [shift for shift, rows in votes.items() if len(rows) >= 6]
    if not candidates or len(candidates) > 4:
        return None
    result = None
    for shift in candidates:
        _check(cancel)
        overlap = first.height - shift
        rows = _matching_rows(first.crop((0, shift, first.width, first.height)),
                              second.crop((0, 0, second.width, overlap)))
        match = max(re.finditer(rb"\x01+", rows), key=lambda m: len(m[0]), default=None)
        if not match or len(match[0]) < minimum:
            continue
        start, stop = match.span()
        evidence = [y for y in votes[shift] if start <= y < stop - 1]
        if len(evidence) < 6 or max(evidence) - min(evidence) < minimum // 2:
            continue
        if not (_fixed_edge(first, second, start, end=False)
                and _fixed_edge(first, second, overlap - stop, end=True)):
            continue
        if result is not None:
            return None
        cut = (start + stop) // 2
        result = _Join(overlap - cut, cut)
    return result


def _error(first, second):
    red, green, blue, alpha = ImageChops.difference(first, second).split()
    return ImageChops.lighter(ImageChops.lighter(red, green), ImageChops.lighter(blue, alpha))


def _viewport(first, second):
    """同一窗口内滚动的列表。按原位置的变化找正文范围，排除时钟、手势条和固定侧框。"""
    height = first.height
    start, stop = height // 16, height - height // 32
    changed = _error(first, second).point(lambda v: 255 if v > 3 else 0)
    density = changed.resize((1, height), Image.Resampling.BOX).tobytes()
    runs = list(re.finditer(rb"[\x08-\xff]{3,}", density[start:stop]))
    if not runs:
        return None
    top, bottom = start + runs[0].start(), start + runs[-1].end()
    if (top == start or bottom == stop or bottom - top < height // 2
            or not _fixed_edge(first, second, top, end=False)
            or not _fixed_edge(first, second, height - bottom, end=True)):
        return None
    left, _, right, _ = changed.crop((0, top, first.width, bottom)).getbbox()
    if right - left < first.width * 0.7:
        return None
    # 侧框与卡片交界处的缩略像素可能混入静止的阴影。最多收进约 6%。
    pad = first.width // 16
    return min(left + 2, pad), top, max(right - 2, first.width - pad), bottom


def _aligned_rows(a, b):
    """固定的渐变底色会让间隙整行变亮或变暗，但不应容许局部文字、数字不同。"""
    error = _error(a, b)
    if error.getextrema()[1] > 32:
        return None
    means = error.resize((1, a.height), Image.Resampling.BOX).tobytes()
    data, stride = error.tobytes(), error.width
    for y, mean in enumerate(means):
        if max(data[y * stride:(y + 1) * stride]) > mean + 14:
            return None
    return means


def _cross_edges(image, left, right, start, stop):
    """查找横跨卡片的明显横边，返回每条边之后第一行在原图上的坐标。"""
    delta = _error(image.crop((left, start - 1, right, stop - 1)), image.crop((left, start, right, stop)))
    strength = delta.resize((1, stop - start), Image.Resampling.BOX).tobytes()
    return [start + i for i, value in enumerate(strength) if value >= 36]


def _short_edge(first, second, box, cancel):
    # 最后一屏可能只有下一张卡片的上沿。相同底纹会使几行相邻像素看起来静止，
    # 仅围绕两侧都存在的横边核对，要求它后面至少还有六行能对齐。
    left, top, right, bottom = box
    depth = min(64, (bottom - top) // 12)
    ends = _cross_edges(first, left, right, bottom - depth, bottom + 1)
    starts = _cross_edges(second, left, right, top + 2, top + depth)
    if max(len(starts), len(ends)) > 8:
        return None
    result = None
    for end in ends:
        _check(cancel)
        for start in starts:
            shift = end - start
            length = bottom - top - shift
            if not max(12, first.height // 128) <= length <= depth:
                continue
            last = max(bottom, end + 6)
            tail = first.crop((left, top + shift, right, last))
            head = second.crop((left, top, right, last - shift))
            means = _aligned_rows(tail, head)
            if not means or max(means[-4:]) > 3:
                continue
            match = _Join(first.height - last + 2, last - shift - 2, (top, bottom), short=True)
            if result and result != match:
                return None
            result = match
    return result


def _scroll_seam(first, second, cancel):
    """全屏匹配失败后再尝试固定边框内的卡片列表。所有裁边坐标仍相对原图。"""
    box = _viewport(first, second)
    if box is None:
        return None
    _, top, _, bottom = box
    a, b = first.crop(box), second.crop(box)
    viewport = top, bottom
    minimum = max(36, min(96, a.height // 14))
    result = None
    candidates = [shift for shift, rows in _votes(a, b, minimum, cancel).items()
                  if len(rows) >= 8 and max(rows) - min(rows) >= minimum // 2]
    if len(candidates) > 8:
        return None
    for shift in candidates:
        _check(cancel)
        length = a.height - shift
        means = _aligned_rows(a.crop((0, shift, a.width, a.height)), b.crop((0, 0, b.width, length)))
        if not means or sum(v <= 4 for v in means) < length * 0.65:
            continue
        if result is not None:
            return None
        # 接缝落在两张图颜色最接近的连续区域，避开卡片上下方不同的底纹。
        mid = length // 2
        cut = min(range(length // 4, length - length // 4),
                  key=lambda y: (sum(means[y - 3:y + 3]), abs(y - mid)))
        result = _Join(first.height - bottom + length - cut, top + cut, viewport)
    return result or _short_edge(first, second, box, cancel)


def _match(first, second, span, horizontal, cancel):
    seam = _seam(first, second, cancel)
    if seam or horizontal or span < 400 or min(first.height, second.height) < 600:
        return seam
    # 手机滚动条会随滚动移动。仅在全宽匹配失败后忽略最右侧约 2% 再比对。
    seam = _seam(first.crop((0, 0, first.width - 2, first.height)),
                 second.crop((0, 0, second.width - 2, second.height)), cancel)
    if seam or first.size != second.size:
        return seam
    return _scroll_seam(first, second, cancel)


def _numbered_order(items):
    """仅同目录、同尺寸且文件名只有一组连续编号变化时，才有备用顺序。"""
    if len(items) < 3 or any(not isinstance(i.path, str) for i in items):
        return None
    paths = [PureWindowsPath(item.path) for item in items]
    if len({p.parent for p in paths}) != 1 or len({(i.width, i.height) for i in items}) != 1:
        return None
    parts = [re.split(r"([0-9]+)", p.name.casefold()) for p in paths]
    if any(len(p) != len(parts[0]) for p in parts):
        return None
    varying = [k for k, values in enumerate(zip(*parts)) if len(set(values)) > 1]
    if len(varying) != 1 or not varying[0] % 2:
        return None
    pos = varying[0]
    if any(len(p[pos]) > 18 for p in parts):
        return None
    numbers = [int(p[pos]) for p in parts]
    if sorted(numbers) == list(range(min(numbers), min(numbers) + len(numbers))):
        return tuple(sorted(range(len(items)), key=numbers.__getitem__))
    return None


def _supported_edge(joins, pos, height):
    """短边须与两处可靠匹配组成连续的滚动序列，不能借用其他组截图的证据。"""
    viewport = joins[pos].viewport
    count = 0
    for step in (-1, 1):
        index = pos + step
        while 0 <= index < len(joins):
            peer = joins[index]
            if not peer or peer.short or not peer.viewport:
                break
            if max(abs(a - b) for a, b in zip(peer.viewport, viewport)) > height // 32:
                break
            count += 1
            if count == 2:
                return True
            index += step
    return False


def _analyze(items, order, horizontal, cancel, progress, cache, offset, total):
    axis = 0 if horizontal else 1
    previous = None
    joins = []
    for pos, index in enumerate(order):
        _check(cancel)
        item = items[index]
        try:
            current = _strip(item, horizontal, cancel)
        except StitchError as exc:
            raise StitchError(f"第 {index + 1} 张{exc}") from None
        if pos:
            pair = order[pos - 1], index
            before = items[pair[0]]
            span = item.height if horizontal else item.width
            if pair not in cache:
                same_span = span == (before.height if horizontal else before.width)
                cache[pair] = _match(previous, current, span, horizontal, cancel) if same_span else None
            joins.append(cache[pair])
        previous = current
        progress(offset + pos + 1, total)
        _check(cancel)

    trims = [[0, 0, 0, 0] for _ in items]
    short = []
    for pos, seam in enumerate(joins, 1):
        if not seam:
            continue
        before = items[order[pos - 1]]
        if seam.short and not _supported_edge(joins, pos - 1, before.height):
            continue
        if trims[pos - 1][axis] + seam.before >= (before.width if horizontal else before.height):
            continue
        trims[pos - 1][axis + 2], trims[pos][axis] = seam.before, seam.after
        if seam.short:
            short.append(pos)
    return StitchDetection(order, tuple(tuple(t) for t in trims), tuple(short))


def detect_sequence(items, horizontal: bool, *, cancel, progress, allow_reorder=True) -> StitchDetection:
    """优先保留列表顺序。原序不完整且连续编号能由画面完整验证时，才修正顺序。"""
    _check(cancel)
    if (type(horizontal) is not bool or type(allow_reorder) is not bool or not isinstance(items, (tuple, list))
            or not 2 <= len(items) <= MAX_IMAGES or any(not isinstance(i, StitchItem) for i in items)):
        raise StitchError(f"请选择 2–{MAX_IMAGES} 张连续截图并检查拼接方向")
    items = tuple(items)
    order = tuple(range(len(items)))
    candidate = _numbered_order(items) if allow_reorder and not horizontal else None
    check_order = candidate is not None and candidate != order
    total = len(items) * (2 if check_order else 1)
    cache = {}
    result = _analyze(items, order, horizontal, cancel, progress, cache, 0, total)
    if not check_order:
        return result
    if all(t[1] for t in result.trims[1:]):
        progress(total, total)
        _check(cancel)
        return result
    alternate = _analyze(items, candidate, horizontal, cancel, progress, cache, len(items), total)
    return alternate if all(t[1] for t in alternate.trims[1:]) else result


def detect_trims(items, horizontal: bool, *, cancel, progress) -> tuple[tuple[int, int, int, int], ...]:
    """保持传入顺序，每张依次返回左、上、右、下裁去的原图像素。"""
    return detect_sequence(items, horizontal, cancel=cancel, progress=progress, allow_reorder=False).trims

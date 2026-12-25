"""网图自动对齐。只接收内存中的预乘 RGBA 像素，不读取文件或扫描件状态。"""

try:
    import numpy as _np
except (ImportError, OSError):
    _np = None


MAX_PIXELS = 20_000_000
MAX_DIMENSION = 40_000
# 逐行、逐列定位，不跳过边界。只限制沿线采样数，超长图分块计算。
_SAMPLES = 256
_BLOCK_LINES = 256


def valid_size(width: int, height: int) -> bool:
    return (type(width) is int and type(height) is int
            and 0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION
            and width * height <= MAX_PIXELS)


def _weight(r, g, b):
    # 整数近似 0.299R + 0.587G + 0.114B，最大 65280，不溢出 uint16。
    light = 77 * r + 150 * g + 29 * b
    bright = light >= 21 * 256
    color = (light > 10 * 256) & ((r >= 40) | (g >= 40) | (b >= 40))
    # 暗色只有在连续覆盖足够宽时才构成边界，避免黑边压缩串色多留 1–2 行。
    return bright * 16 + color


def _profile(data, offset, lines, length, line_stride, pixel_stride):
    """沿任一轴统计每条线的画面覆盖分数。"""
    step = (length + _SAMPLES - 1) // _SAMPLES
    offset += (step // 2) * pixel_stride
    samples = len(range(step // 2, length, step))
    pitch = step * pixel_stride
    if _np is None:
        result = []
        for start in range(offset, offset + lines * line_stride, line_stride):
            result.append(sum(_weight(data[i], data[i + 1], data[i + 2])
                              for i in range(start, start + samples * pitch, pitch)))
        return result

    view = _np.ndarray((lines, samples, 3), dtype=_np.uint8, buffer=data,
                       offset=offset, strides=(line_stride, pitch, 1))
    result = []
    for start in range(0, lines, _BLOCK_LINES):
        r, g, b = view[start:start + _BLOCK_LINES].astype(_np.uint16).transpose(2, 0, 1)
        result.extend(_weight(r, g, b).sum(axis=1).tolist())
    return result


def _span(counts):
    """用黑色间隔分段，合并所有主要画面，保留画面内部的暗区。"""
    peak = max(counts, default=0)
    if not peak:
        return None
    # 行或列只需达到峰值的 1%，保留与主体相连的暗角。
    minimum = max(1, (peak + 99) // 100)
    bands = []
    mass = 0
    for i, count in enumerate(counts + [0]):
        if count >= minimum:
            if not mass:
                start = i
            mass += count
        elif mass:
            bands.append((start, i, mass))
            mass = 0
    # 按整段的累计分数比较。忽略与主体分离、分数不足最大段 3% 的页码等小标记。
    largest = max(area for _, _, area in bands)
    kept = [(a, b) for a, b, area in bands if area >= largest * 0.03]
    return kept[0][0], kept[-1][1]


def network_crop_bounds(rgba: memoryview, width: int, height: int,
                        stride: int) -> tuple[int, int, int, int] | None:
    """返回上、下、左、右（下、右独占）；空图或无有效内容时返回 None。"""
    if (not valid_size(width, height) or type(stride) is not int or stride < width * 4
            or not isinstance(rgba, memoryview) or rgba.format != "B"
            or rgba.ndim != 1 or not rgba.c_contiguous or len(rgba) < height * stride):
        return None
    rows = _span(_profile(rgba, 0, height, width, stride, 4))
    # 极窄的竖图可能恰好落在两条采样列之间，先换方向验证再判空。
    top, bottom = rows or (0, height)
    cols = _span(_profile(rgba, top * stride, width, bottom - top, 4, stride))
    if not cols:
        return None
    left, right = cols
    # 左右黑边上的标记也可能和照片在垂直方向重叠，收掉侧边后复核上下沿。
    if not rows or left or right < width:
        rows = _span(_profile(rgba, left * 4, height, right - left, stride, 4))
        if not rows:
            return None
        top, bottom = rows
    return top, bottom, left, right

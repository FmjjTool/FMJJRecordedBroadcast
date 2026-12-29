"""归档 MP4 的只读比对。仅在受保护的本地句柄内解析普通 MP4，不解码或跟随外部引用。"""

from __future__ import annotations

import hashlib
import struct

_MAX_TABLE = 4 * 1024 * 1024
_MAX_SAMPLES = 150_000
_MAX_PAYLOAD = 2 * 1024**3


def _boxes(stream, start, length):
    stop = start + length
    boxes = {}
    while start < stop:
        if stop - start < 8 or len(boxes) >= 64:
            raise ValueError("MP4 容器结构异常")
        stream.seek(start)
        size, tag = struct.unpack(">I4s", stream.read(8))
        if size == 1:
            size, = struct.unpack(">Q", stream.read(8))
        elif size == 0:
            size = stop - start
        start += size
        if start < stream.tell() or start > stop:
            raise ValueError("MP4 区间越界")
        # trak 可以有音频与视频两个。其它重复字段不能作为唯一的表使用。
        if tag in boxes and tag != b"trak" and tag != b"free":
            raise ValueError("MP4 字段重复")
        items = boxes.setdefault(tag, [])
        if len(items) >= 8:
            raise ValueError("MP4 字段过多")
        items.append((stream.tell(), start - stream.tell()))
    return boxes


def _layout(stream, size):
    if not 0 < size <= _MAX_PAYLOAD:
        raise ValueError("视频大小超限")
    boxes = _boxes(stream, 0, size)
    if (next(iter(boxes), None) != b"ftyp" or b"moof" in boxes
            or not boxes[b"mdat"][0][1] or not boxes[b"moov"][0][1]):
        raise ValueError("不支持的 MP4 布局")
    return boxes


def media_span(stream, size):
    """只认普通单 mdat MP4。分片、截断和未知布局保持原样。"""
    try:
        return _layout(stream, size)[b"mdat"][0]
    except (KeyError, ValueError, struct.error):
        return None


def _read_table(stream, box):
    start, length = box
    if not 0 < length <= _MAX_TABLE:
        raise ValueError("MP4 样本表超限")
    stream.seek(start)
    raw = stream.read(length)
    if len(raw) != length:
        raise ValueError("MP4 样本表读取不完整")
    return raw


def _duration(stream, box):
    """mvhd / mdhd 使用相同的时间字段，v1 的创建时间、修改时间和时长为 64 位。"""
    raw = _read_table(stream, box)
    if raw[:1] == b"\0":
        scale, ticks = struct.unpack_from(">II", raw, 12)
    elif raw[:1] == b"\1":
        scale, ticks = struct.unpack_from(">IQ", raw, 20)
    else:
        raise ValueError("未知的时间字段")
    if not scale or ticks == (1 << (64 if raw[0] else 32)) - 1:
        raise ValueError("视频时长无效")
    ms = (ticks * 1000 + scale // 2) // scale
    if not 0 < ms <= 24 * 3600 * 1000:
        raise ValueError("视频时长超限")
    return ms


def _movie(stream, boxes):
    moov = boxes[b"moov"][0]
    if moov[1] > _MAX_TABLE:
        raise ValueError("MP4 索引超限")
    movie = _boxes(stream, *moov)
    if b"mvex" in movie or not 1 <= len(movie[b"trak"]) <= 2:
        raise ValueError("不支持的 MP4 轨道布局")
    return movie[b"trak"], _duration(stream, movie[b"mvhd"][0])


def movie_duration(stream, size):
    """仅供旧文件跨日关联时排除时长冲突，不用时长证明内容相同。"""
    try:
        return _movie(stream, _layout(stream, size))[1]
    except (KeyError, ValueError, struct.error):
        return None


def compatible_duration(a, b):
    # 重封装会在音视频尾部补齐几帧或对时间基取整。短视频再限制相对误差。
    return bool(a and b and abs(a - b) <= 125 and abs(a - b) * 100 <= min(a, b))


def _table(stream, box, columns):
    raw = _read_table(stream, box)
    flags, count = struct.unpack_from(">II", raw)
    if flags or not 0 < count <= _MAX_SAMPLES or len(raw) != 8 + 4 * count * columns:
        raise ValueError("MP4 样本数量不符")
    return list(struct.iter_unpack(">" + "I" * columns, raw[8:]))


def _chunks(stream, track):
    fields = _boxes(stream, *track)
    tkhd = _read_table(stream, fields[b"tkhd"][0])
    if (tkhd[0], len(tkhd)) not in ((0, 84), (1, 96)):
        raise ValueError("MP4 轨道头无效")
    mdia = _boxes(stream, *fields[b"mdia"][0])
    duration = _duration(stream, mdia[b"mdhd"][0])
    kind = _read_table(stream, mdia[b"hdlr"][0])[8:12]
    minf = _boxes(stream, *mdia[b"minf"][0])
    table = _boxes(stream, *minf[b"stbl"][0])
    desc = _read_table(stream, table[b"stsd"][0])
    if (kind not in (b"vide", b"soun") or len(desc) < 24 or b"co64" in table
            or desc[22:24] != b"\0\1" or b"stz2" in table
            or struct.unpack_from(">III", desc) != (0, 1, len(desc) - 8)):
        raise ValueError("MP4 轨道类型不支持")
    raw = _read_table(stream, table[b"stsz"][0])
    flags, fixed, count = struct.unpack_from(">III", raw)
    if flags or fixed or not 0 < count <= _MAX_SAMPLES or len(raw) != 12 + count * 4:
        raise ValueError("MP4 样本信息异常")
    lengths = struct.unpack_from(f">{count}I", raw, 12)
    offsets = _table(stream, table[b"stco"][0], 1)
    runs = _table(stream, table[b"stsc"][0], 3)
    if not all(lengths) or runs[0][0] != 1:
        raise ValueError("MP4 缺失样本")
    cursor = 0
    chunks = []
    runs.append((len(offsets) + 1, 0, 0))
    for (first, samples, index), (stop, _, _) in zip(runs, runs[1:]):
        if not 1 <= first < stop <= len(offsets) + 1 or index != 1 or not samples:
            raise ValueError("MP4 样本索引无效")
        for (offset,) in offsets[first - 1:stop - 1]:
            if cursor + samples > count or (chunks and offset <= chunks[-1][0]):
                raise ValueError("MP4 样本区间无效")
            chunks.append((offset, sum(lengths[cursor:cursor + samples]), kind))
            cursor += samples
    if cursor != count:
        raise ValueError("MP4 样本数量不足")
    # 轨道的变换矩阵与显示尺寸位于 tkhd 最后 44 字节，转向或裁切不能只凭载荷折叠。
    return kind, duration, hashlib.sha256(kind + desc[12:16] + tkhd[-44:] + raw), chunks


def track_digest(stream, size, *, on_progress=None):
    """按文件顺序只读一次载荷，分别核对一条视频与可选音轨的样本边界和完整数据。"""
    try:
        boxes = _layout(stream, size)
        start, length = boxes[b"mdat"][0]
        tracks, duration = _movie(stream, boxes)
        digests, times, chunks = {}, {}, []
        for track in tracks:
            kind, ms, digest, parts = _chunks(stream, track)
            if kind in digests:
                return None
            digests[kind] = digest
            times[kind] = ms
            chunks.extend(parts)
        if b"vide" not in digests:
            return None
        stream.seek(start)
        consumed = last_report = 0
        if on_progress:
            on_progress(0, length)
        for offset, n, kind in sorted(chunks):
            if offset != stream.tell() or offset + n > start + length:
                return None  # 不允许空洞、重叠、越界和未归属的字节。
            while n:
                data = stream.read(min(n, 1024 * 1024))
                if not data:
                    return None
                digests[kind].update(data)
                n -= len(data)
                consumed += len(data)
                if on_progress and (consumed - last_report >= 1024 * 1024 or consumed == length):
                    on_progress(consumed, length)
                    last_report = consumed
        if stream.tell() != start + length:
            return None
        payload = digests[b"vide"].digest()
        if b"soun" in digests:
            payload += digests[b"soun"].digest()
        return [hashlib.sha256(payload).hexdigest(), duration, times[b"vide"], times.get(b"soun", 0)]
    except (KeyError, ValueError, struct.error):
        return None

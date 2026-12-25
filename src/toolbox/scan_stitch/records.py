"""多源回放只接受进程内产生的不可变记录，尺寸、来源、几何和融合参数均有界。"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
import stat


MAX_SIDE = 20_000
MAX_PIXELS = 120_000_000
MAX_FILES = 8
PREVIEW = 1600


def check_size(size):
    if (type(size) is not tuple or len(size) != 2
            or any(type(x) is not int or not 1 <= x <= MAX_SIDE for x in size)
            or size[0] * size[1] > MAX_PIXELS):
        raise ValueError("海报尺寸超出安全限制")


def _numbers(row, count, limit):
    return (type(row) is tuple and len(row) == count
            and all(type(x) in (int, float) and -limit <= x <= limit for x in row))


def _local_path(path):
    if (type(path) is not str or not path or len(path) > 32767 or not os.path.isabs(path)
            or path.startswith(("\\\\", "//")) or "\x00" in path
            or any(x in (".", "..") for x in path.replace("\\", "/").split("/"))
            or os.path.splitext(path)[1].lower() not in {".jpg", ".jpeg", ".webp", ".bmp", ".png"}
            or (os.name == "nt" and (len(os.path.splitdrive(path)[0]) != 2
                                     or ":" in path[2:] or os.path.isreserved(path)))):
        raise ValueError("海报需要已导入的本地图片")
    return os.path.normcase(os.path.normpath(path))


def identity(path):
    normalized = _local_path(path)
    try:
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not 0 < info.st_size <= 256 * 1024 * 1024
                or os.path.normcase(os.path.realpath(path, strict=True)) != normalized):
            raise ValueError("合并来源不是普通本地图片")
    except OSError as exc:
        raise ValueError("海报原片不可用，请重新导入") from exc
    return info.st_mtime_ns, info.st_size, info.st_dev, info.st_ino, info.st_ctime_ns


@dataclass(frozen=True)
class Source:
    path: str
    size: tuple[int, int]
    stamp: tuple[int, ...]
    digest: bytes

    def verify(self):
        if identity(self.path) != self.stamp:
            raise ValueError("海报原片已变化，请重新导入")


@dataclass(frozen=True)
class Layer:
    source: Source
    matrix: tuple[float, ...]
    quad: tuple[tuple[float, float], ...]
    offset: tuple[int, int, int]
    axis: int
    sign: int
    seam: tuple[int, ...]


@dataclass(frozen=True)
class Poster:
    size: tuple[int, int]
    layers: tuple[Layer, ...]
    turn: int

    def validate(self, anchor):
        check_size(self.size)
        if (type(self.layers) is not tuple or not 2 <= len(self.layers) <= MAX_FILES
                or type(self.turn) is not int or self.turn not in (0, 90, 180, 270)):
            raise ValueError("海报记录无效")
        paths = set()
        for index, layer in enumerate(self.layers):
            if type(layer) is not Layer or type(layer.source) is not Source:
                raise ValueError("海报来源无效")
            source = layer.source
            path = _local_path(source.path)
            if (path in paths or type(source.stamp) is not tuple or len(source.stamp) != 5
                    or any(type(x) is not int for x in source.stamp)
                    or type(source.digest) is not bytes or len(source.digest) != 32):
                raise ValueError("海报来源记录无效")
            paths.add(path)
            check_size(source.size)
            w, h = source.size
            if (type(layer.quad) is not tuple or len(layer.quad) != 4
                    or not all(_numbers(p, 2, MAX_SIDE) and 0 <= p[0] < w and 0 <= p[1] < h
                               for p in layer.quad) or not _numbers(layer.matrix, 9, MAX_SIDE * 2)):
                raise ValueError("海报轮廓无效")
            a, b, tx, c, d, ty, u, v, z = layer.matrix
            if (z != 1 or abs(u) * w + abs(v) * h > .04 or not .94 < a*d - b*c < 1.06
                    or abs(math.hypot(a, c) - 1) > .04 or abs(math.hypot(b, d) - 1) > .04
                    or abs(a*b + c*d) > .04):
                raise ValueError("海报几何变换无效")
            points = layer.quad
            for i, (x, y) in enumerate(points):
                x1, y1 = points[i - 1]
                x2, y2 = points[(i + 1) % 4]
                div = u*x + v*y + 1
                ox, oy = (a*x + b*y + tx) / div, (c*x + d*y + ty) / div
                if ((x - x1)*(y2 - y) - (y - y1)*(x2 - x) <= 0
                        or not -w*.1 <= ox <= self.size[0] + w*.1
                        or not -h*.1 <= oy <= self.size[1] + h*.1):
                    raise ValueError("海报轮廓越界")
            if (not _numbers(layer.offset, 3, 12) or any(type(x) is not int for x in layer.offset)
                    or type(layer.axis) is not int or layer.axis not in (0, 1)
                    or type(layer.sign) is not int or layer.sign not in (-1, 1)
                    or type(layer.seam) is not tuple
                    or len(layer.seam) != (min(PREVIEW, self.size[1-layer.axis]) if index else 0)
                    or any(type(x) is not int or not 0 <= x <= self.size[layer.axis] for x in layer.seam)):
                raise ValueError("海报接缝记录无效")
        if _local_path(anchor) not in paths:
            raise ValueError("海报与导入项不符")

    def verify(self, anchor):
        self.validate(anchor)
        for layer in self.layers:
            layer.source.verify()

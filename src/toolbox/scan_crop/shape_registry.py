"""L3 与 L6 共用的形状契约。处理器由应用静态提供，建表后只读。"""
from __future__ import annotations

import math
from types import MappingProxyType
from typing import Callable, Mapping

from .contracts import MAX_GEOMETRY_COORD as _MAX_COORD


_ARITY = MappingProxyType({
    "full": 1, "paper_bg": 1, "garment_bg": 1, "white_border": 1,
    "ellipse": 1, "contour": 1, "rounded": 3, "rounded4": 5,
    "sheet": 7, "paper_obj": 9, "paper_cut": 9,
})


def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and -1e12 <= value <= 1e12 and math.isfinite(value))


def _vector(value, size: int) -> bool:
    return (isinstance(value, (tuple, list)) and len(value) == size
            and all(_finite(v) for v in value))


def _coordinates(value, size: int) -> bool:
    return _vector(value, size) and all(abs(v) <= _MAX_COORD for v in value)


def valid_quad(quad) -> bool:
    """原图和纸面模型的四角点都允许略微越出图像边界。"""
    return (isinstance(quad, (tuple, list)) and len(quad) == 4
            and all(_coordinates(pt, 2) for pt in quad))


def valid_shape(shape) -> bool:
    """同时接受内存元组及会话反序列化得到的列表，拒绝未知或不完整的形状。"""
    if not isinstance(shape, (tuple, list)) or not shape or type(shape[0]) is not str:
        return False
    kind = shape[0]
    if _ARITY.get(kind) != len(shape):
        return False
    if len(shape) == 1:
        return True
    if kind in ("rounded", "rounded4"):
        return all(_finite(v) and 0 <= v <= _MAX_COORD for v in shape[1:])
    _, width, height, x, y, threshold, coefficients, *_ = shape
    if not (all(type(v) is int for v in (width, height, x, y))
            and 0 <= x < width <= _MAX_COORD and 0 <= y < height <= _MAX_COORD
            and _finite(threshold) and threshold > 0
            and isinstance(coefficients, (tuple, list)) and len(coefficients) == 6
            and all(_vector(row, 3) for row in coefficients)):
        return False
    if kind == "sheet":
        return True
    if kind == "paper_obj":
        quad, strip_left = shape[7:]
        return (_finite(strip_left) and abs(strip_left) <= _MAX_COORD
                and (quad is None or valid_quad(quad)))
    strip, blanks = shape[7:]
    return ((strip is None or (_coordinates(strip, 5) and strip[4] >= 0))
            and isinstance(blanks, (tuple, list)) and len(blanks) <= 512
            and all(_coordinates(box, 4) for box in blanks))


class ShapeRegistry:
    """固定的形状名到渲染函数的映射，与按优先级运行的层扩展分离。"""

    def __init__(self, renderers: Mapping[str, Callable]):
        table = dict(renderers)
        if table.keys() != _ARITY.keys() or not all(callable(fn) for fn in table.values()):
            raise ValueError("形状处理器必须完整覆盖内置形状且均可调用")
        self._renderers = MappingProxyType(table)

    @staticmethod
    def validate(shape) -> None:
        if not valid_shape(shape):
            raise ValueError("裁切形状或参数无效，请重新自动对齐")

    def apply(self, image, shape):
        self.validate(shape)
        return self._renderers[shape[0]](image, shape)

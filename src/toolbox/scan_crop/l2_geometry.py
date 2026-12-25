"""L2 单件几何定框层。

handler 签名：``(context, pieces) -> LayerResult | list``。
内建 ``builtin.geometry`` 逐组定框并输出原色工作图。后置扩展可精修
``work / work_box / quad / angle`` 等字段，须保留供后续层使用的内部策略。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L2_GEOMETRY
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_geometry_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)

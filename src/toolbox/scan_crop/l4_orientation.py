"""L4 朝向后处理层。

handler 签名：``(context, pieces) -> LayerResult | list``。
外部 handler 可检查或改写 ``quarter_turn / fine_tilt / work``；
内建朝向判断目前在 ``builtin.page_script`` 复合实现内。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L4_ORIENTATION
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_orientation_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
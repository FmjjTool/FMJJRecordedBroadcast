"""L2 单件几何定框层。

handler 签名：``(context, pieces) -> LayerResult | list``。
内建 ``builtin.page_script`` 复合实现已覆盖基础几何；此处注册的外部 handler
在 L1 基线之后运行，用于替换/精修 piece 的 ``work / work_box / quad / angle``
等几何字段，不负责模型推理。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L2_GEOMETRY
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_geometry_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
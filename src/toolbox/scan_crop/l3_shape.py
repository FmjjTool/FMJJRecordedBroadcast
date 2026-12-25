"""L3 形状判定与透明化层。

handler 签名：``(context, pieces) -> LayerResult | list``。
内建 ``builtin.shape_alpha`` 选择形状、聚焦并收紧透明边。扩展可更新
``shape`` 与透明 ``work``；形状必须满足与 L6 共用的静态注册表契约。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L3_SHAPE_ALPHA
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_shape_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)

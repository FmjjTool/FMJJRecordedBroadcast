"""L3 形状判定与透明化层。

handler 签名：``(context, pieces) -> LayerResult | list``。
外部 handler 可在此检查或替换 piece 的 ``shape`` 与透明 ``work``；
对应 ``read_working_image`` 回放需要同步认识新 shape，否则回放校验会拒绝。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L3_SHAPE_ALPHA
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_shape_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
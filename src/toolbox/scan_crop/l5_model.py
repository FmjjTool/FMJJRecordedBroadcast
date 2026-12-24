"""L5 模型精裁层。

handler 签名：``(context, pieces) -> LayerResult | list``。
内建 ``builtin.model_refine`` 在 ``context.use_models`` 为真时按脚本形状门禁
执行 BiRefNet / SAM；失败保留脚本结果。外部 handler 应自行遵守可失败回退原则。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L5_MODEL_REFINE
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_model_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
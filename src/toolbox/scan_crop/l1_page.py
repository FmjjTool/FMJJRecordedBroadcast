"""L1 页级分类 / 拆件层。

handler 签名：``(context: PipelineContext, pieces: list) -> LayerResult | list``。
内建 ``builtin.page_classify`` 输出原图和按优先级排列的候选区域，不生成透明图。
扩展可补充元数据；``LayerResult(handled=True)`` 只接管本层剩余的处理器。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L1_PAGE_CLASSIFY
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_page_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)

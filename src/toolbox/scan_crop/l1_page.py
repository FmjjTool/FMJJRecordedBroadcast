"""L1 页级分类 / 拆件层。

handler 签名：``(context: PipelineContext, pieces: list) -> LayerResult | list``。
输入 pieces 通常为空；返回整页拆出的 piece 列表；``LayerResult(handled=True)``
表示接管本层后续 handler。内建 ``builtin.page_script`` 当前作为 L1–L4 复合实现
注册在本层，迁移算法时再逐层拆出。
"""
from __future__ import annotations

from .contracts import CropLayer, LAYER_SPECS
from .registry import register_external_handler

LAYER = CropLayer.L1_PAGE_CLASSIFY
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)


def register_page_handler(name: str, run, *, priority: int = 100, description: str = "") -> None:
    register_external_handler(LAYER, name, run, priority=priority, description=description)
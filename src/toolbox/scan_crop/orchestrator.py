"""扫描精裁分层编排器：按 L1 → L5 顺序执行（无 Qt 依赖）。

L6（回放/导出）是独立服务边界，不参与自动对齐主流程；通过
``toolbox.scan_crop.replay_working_image`` 单独调用。
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .contracts import (CropLayer, LAYER_ORDER, PipelineContext, ScanCropRequest,
                        TraceEvent)
from .registry import GLOBAL_REGISTRY, LayerRegistry, LayerOutputError, validate_pieces


def run_auto_crop(
    request: ScanCropRequest,
    *,
    registry: Optional[LayerRegistry] = None,
    on_error: Optional[Callable[[str, Exception], None]] = None,
) -> tuple[list, list[TraceEvent]]:
    if not isinstance(request, ScanCropRequest):
        raise TypeError("request 必须是 ScanCropRequest")
    target = registry if registry is not None else GLOBAL_REGISTRY
    context = PipelineContext(image=request.image, use_models=bool(request.use_models))
    pieces: list = []
    trace: list[TraceEvent] = []
    covered_by: dict[CropLayer, str] = {}
    for layer in LAYER_ORDER:
        handlers = target.handlers(layer)
        if layer in covered_by and not handlers:
            trace.append(TraceEvent(
                layer=layer, handler=covered_by[layer], status="covered",
                note="由复合实现覆盖，当前层无独立 handler"))
            continue
        started = time.perf_counter()
        pieces, covered = target.run_layer(
            layer, context, pieces, trace=trace, on_error=on_error)
        if not validate_pieces(pieces):
            raise LayerOutputError(f"{layer.value} 输出 pieces 非法")
        covered_by.update(covered)
    return pieces, trace
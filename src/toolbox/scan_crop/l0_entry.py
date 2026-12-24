"""L0 任务入口：构造请求、调用分层编排器。"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from .contracts import CropLayer, ScanCropRequest, TraceEvent
from .orchestrator import run_auto_crop


def run_page_crop(
    image: Any,
    *,
    use_models: bool = False,
    on_error: Optional[Callable[[str, Exception], None]] = None,
    trace: Optional[list] = None,
) -> list:
    started = time.perf_counter()
    request = ScanCropRequest(image=image, use_models=bool(use_models))
    pieces, events = run_auto_crop(request, on_error=on_error)
    if trace is not None:
        trace.append(TraceEvent(
            layer=CropLayer.L0_ENTRY, handler="entry.run_page_crop", status="ok",
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
        trace.extend(events)
    return pieces
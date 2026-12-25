"""扫描精裁 L0–L6 分层架构公共入口。

外部受信任模块按层注册 handler：
``register_page_handler`` / ``register_geometry_handler`` /
``register_shape_handler`` / ``register_orientation_handler`` /
``register_model_handler``，回放使用 ``register_replay_provider``。
"""
from __future__ import annotations

from .contracts import (CropLayer, LAYER_ORDER, LAYER_SPECS, LayerHandler,
                        LayerResult, LayerSpec, PipelineContext, ScanCropRequest,
                        TraceEvent)
from .registry import (GLOBAL_REGISTRY, HandlerRegistrationError, LayerOutputError,
                       LayerRegistry, register_builtin_handler,
                       register_external_handler, validate_pieces)
from .l0_entry import run_page_crop
from .l1_page import register_page_handler
from .l2_geometry import register_geometry_handler
from .l3_shape import register_shape_handler
from .l4_orientation import register_orientation_handler
from .l5_model import register_model_handler
from .l6_replay import (ReplayHandler, ReplayRegistrationError, replay_working_image,
                        register_builtin_replay_provider, register_replay_provider)
from .orchestrator import run_auto_crop
from .shape_registry import ShapeRegistry

__all__ = [
    "CropLayer", "LAYER_ORDER", "LAYER_SPECS", "LayerHandler", "LayerResult",
    "LayerSpec", "PipelineContext", "ScanCropRequest", "TraceEvent",
    "GLOBAL_REGISTRY", "HandlerRegistrationError", "LayerOutputError",
    "LayerRegistry", "register_builtin_handler", "register_external_handler",
    "validate_pieces", "run_page_crop", "register_page_handler",
    "register_geometry_handler", "register_shape_handler",
    "register_orientation_handler", "register_model_handler",
    "ReplayHandler", "ReplayRegistrationError", "replay_working_image",
    "register_builtin_replay_provider", "register_replay_provider",
    "run_auto_crop", "ShapeRegistry",
]

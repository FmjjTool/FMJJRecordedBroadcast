"""扫描精裁分层架构：L0–L6 数据契约与层定义（无 Qt 依赖）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional


# 原图单边上限 20000，给旋转后的画布和图外参照点留出余量。
MAX_GEOMETRY_COORD = 40000


def valid_print_transform(value) -> bool:
    """纸稿 L2 预旋转、逆时针微调与纸色，均在裁切和 L4 之前应用。"""
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return False
    turn, tilt, fill = value
    return (type(turn) is int and turn in (0, 90, 180, 270)
            and type(tilt) in (float, int) and -4 <= tilt <= 4
            and isinstance(fill, (tuple, list)) and len(fill) == 3
            and all(type(c) is int and 0 <= c <= 255 for c in fill))


class CropLayer(str, Enum):
    L0_ENTRY = "L0"
    L1_PAGE_CLASSIFY = "L1"
    L2_GEOMETRY = "L2"
    L3_SHAPE_ALPHA = "L3"
    L4_ORIENTATION = "L4"
    L5_MODEL_REFINE = "L5"
    L6_REPLAY_EXPORT = "L6"


@dataclass(frozen=True)
class LayerSpec:
    layer: CropLayer
    title: str
    responsibility: str
    boundary: str


LAYER_SPECS: tuple[LayerSpec, ...] = (
    LayerSpec(
        CropLayer.L0_ENTRY, "任务入口",
        "接收图片与 use_models，构造请求并交给分层编排器。",
        "不包含分类、几何或模型算法。",
    ),
    LayerSpec(
        CropLayer.L1_PAGE_CLASSIFY, "页级分类 / 拆件",
        "整页判断、区域拆分、分支路由，输出有序候选区域。",
        "不做单件定框、透明化或模型推理。",
    ),
    LayerSpec(
        CropLayer.L2_GEOMETRY, "单件几何定框",
        "粗框、四角检测与守卫、全分辨率四边精修、透视 warp、旋转裁切。",
        "不决定最终透明形状，不调用模型。",
    ),
    LayerSpec(
        CropLayer.L3_SHAPE_ALPHA, "形状判定与透明化",
        "确定 shape 并应用对应 alpha，保留所有透明化分支。",
        "不做朝向判断和模型精裁。",
    ),
    LayerSpec(
        CropLayer.L4_ORIENTATION, "朝向后处理",
        "OCR / 人脸判向、90° 转正、细倾角与残边后处理。",
        "不认识具体模型的下载与权重。",
    ),
    LayerSpec(
        CropLayer.L5_MODEL_REFINE, "模型精裁",
        "按 shape 门禁与上下文送入 BiRefNet / SAM，失败保留脚本结果。",
        "不负责页级拆件与透明形状的基础判定。",
    ),
    LayerSpec(
        CropLayer.L6_REPLAY_EXPORT, "存储 / 回放 / 导出",
        "保存 ImageSlot 字段，按记录重建工作图；导出由独立保存函数完成。",
        "不修改自动对齐阶段产生的字段语义。",
    ),
)

LAYER_ORDER: tuple[CropLayer, ...] = (
    CropLayer.L1_PAGE_CLASSIFY,
    CropLayer.L2_GEOMETRY,
    CropLayer.L3_SHAPE_ALPHA,
    CropLayer.L4_ORIENTATION,
    CropLayer.L5_MODEL_REFINE,
)


@dataclass(frozen=True)
class ScanCropRequest:
    image: Any
    use_models: bool = False


@dataclass(frozen=True)
class PipelineContext:
    image: Any
    use_models: bool = False
    use_builtin_base: bool = True


@dataclass(frozen=True)
class LayerResult:
    pieces: list = field(default_factory=list)
    handled: bool = False
    metadata: Optional[dict] = None


@dataclass(frozen=True)
class TraceEvent:
    layer: CropLayer
    handler: str
    status: str
    elapsed_ms: float = 0.0
    error_type: str = ""
    note: str = ""


@dataclass(frozen=True)
class LayerHandler:
    name: str
    layer: CropLayer
    run: Callable[[PipelineContext, list], Any]
    priority: int = 100
    description: str = ""
    builtin: bool = False
    covers: tuple[CropLayer, ...] = ()

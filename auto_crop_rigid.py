#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""刚性纠偏裁切批量脚本：多物体分割 + 四直边 RANSAC 拟合 + 仅旋转/矩形裁切。

严格约束：
- 仅允许刚性变换（旋转 + 矩形裁切），缩放恒为 1.0，禁止透视/拉伸/扭曲/内容修改；
- 裁切边界落在纸面内容与白底/阴影的真实交界线，四直边拟合排除圆角圆弧区域；
- 默认输出到 ``D:\\扫描\\详细版处理``，命名与双方案规则见需求说明书；
- 过程标注核验图仅在显式指定 ``--annotate-dir`` 时输出，且不得位于成品目录内。

用法::

    python auto_crop_rigid.py <图片或目录>... [-o 输出目录] [--annotate-dir 目录]
    python auto_crop_rigid.py D:\\扫描件 -o D:\\扫描\\详细版处理 --annotate-dir D:\\扫描\\标注核验

依赖：仅 numpy 与 Pillow（不依赖项目内 Qt 模块，可独立交付）。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

DEFAULT_OUT_DIR = r"D:\扫描\详细版处理"
SUPPORTED_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp")

# ---- 算法参数 ----
SEG_MAX_SIDE = 1100            # 多物体分割分析图最长边
EDGE_ANALYZE_SIDE = 1000       # 单物体边界分析图最长边
SEG_MIN_AREA_RATIO = 0.0020    # 连通域最小面积占整图比例
SEG_MIN_AREA_PX = 180
RANSAC_ITER = 220
RANSAC_TOL = 1.35             # 分析尺度像素
MIN_EDGE_SPAN_RATIO = 0.35     # 有效边长度至少占对象对应尺寸比例
CONTRAST_MIN = 14.0            # 边界两侧平均颜色差（0~255，最大通道）
OUT_BG_MIN = 0.45              # 边界外侧背景像素最低比例
CONFIDENCE_MIN = 0.35          # 边界置信度低于此值降级为长边矩形版单方案
SINGLE_SCHEME_RESIDUAL = 18.0  # 四边残余偏差阈值（原图像素），<= 单方案
CROP_INSET_SINGLE = 2          # 综合拟合版安全内缩（像素）
CROP_MARGIN_LONG = 4           # 长边矩形版外扩安全余量（像素）
CANVAS_PAD = 8                 # 旋转画布留白

_ANNOT_COLORS = {
    "edge": (0, 190, 0),       # 绿线：最终拟合直边
    "inlier": (235, 205, 30),  # 黄点：边界采样内点
    "clip": (0, 190, 220),     # 青线：画布截断边
    "single": (255, 140, 0),   # 橙框：综合拟合版裁切框
    "long": (40, 90, 255),     # 蓝框：长边矩形版裁切框
}


# ============================================================================
# 数据结构
# ============================================================================
@dataclass
class EdgeLine:
    side: str                       # top / bottom / left / right
    slope: float = 0.0              # y=ax+b（top/bottom）或 x=ay+b（left/right）
    intercept: float = 0.0
    residual: float = 0.0           # 拟合 RMS 残差（原图像素）
    inliers: int = 0                # 内点数量
    effective_length: float = 0.0   # 有效边长度（原图像素）
    contrast: float = 0.0           # 两侧平均颜色差（0~255）
    out_bg: float = 0.0             # 外侧背景比例
    confidence: float = 0.0
    valid: bool = False
    clipped: bool = False           # 是否为画布截断边
    refine_shift: float = 0.0
    inlier_points: np.ndarray = field(default_factory=lambda: np.zeros((0, 2), dtype=np.float64))

    def point_dir_full(self, roi_w: float, roi_h: float) -> Tuple[np.ndarray, np.ndarray]:
        """返回原图 ROI 像素坐标下的 (线上一点, 单位方向向量)。"""
        if self.side in ("top", "bottom"):
            return (np.array([0.0, self.intercept]), np.array([1.0, self.slope]))
        return (np.array([self.intercept, 0.0]), np.array([self.slope, 1.0]))

    def y_at(self, x):
        return self.slope * x + self.intercept

    def x_at(self, y):
        return self.slope * y + self.intercept


@dataclass
class ObjectRegion:
    index: int
    box_full: Tuple[int, int, int, int]        # 原图对象 bbox (x0,y0,x1,y1)，右下不含
    roi_full: Tuple[int, int, int, int]        # 原图对象 ROI（含边距）
    clipped: Dict[str, bool]                   # 四边是否触及画布边界
    analysis_area: int = 0


@dataclass
class ObjectResult:
    source: str
    index: int
    label: str = ""
    scheme: str = "single"                     # single / dual / degraded / fallback
    angle_deg: float = 0.0
    uniform_angle_deg: float = 0.0
    long_angle_deg: Optional[float] = None
    residual_px: float = 0.0
    confidence: float = 0.0
    edges: Dict[str, EdgeLine] = field(default_factory=dict)
    corners: Optional[np.ndarray] = None      # 4x2 ROI 原图坐标 TL,TR,BR,BL
    single_box: Optional[Tuple[int, int, int, int]] = None
    long_box: Optional[Tuple[int, int, int, int]] = None
    outputs: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    annotate_path: Optional[str] = None


# ============================================================================
# 基础工具
# ============================================================================
def _smoothstep(x: float, edge0: float, edge1: float) -> float:
    if edge1 <= edge0:
        return 1.0 if x >= edge1 else 0.0
    t = min(1.0, max(0.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _ui_font(size: int = 15):
    for path in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc"):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _load_rgb(path: str) -> Image.Image:
    image = Image.open(path)
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or ("transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.split()[-1])
        return canvas
    return image.convert("RGB")


def _estimate_bg_color(arr: np.ndarray) -> np.ndarray:
    """取四边窄带像素逐通道中位数作为背景估计色。"""
    h, w = arr.shape[:2]
    bw = max(2, min(24, w // 120))
    bh = max(2, min(24, h // 120))
    strips = [
        arr[:bh, :, :].reshape(-1, 3),
        arr[-bh:, :, :].reshape(-1, 3),
        arr[:, :bw, :].reshape(-1, 3),
        arr[:, -bw:, :].reshape(-1, 3),
    ]
    pixels = np.concatenate(strips, axis=0)
    return np.median(pixels, axis=0).astype(np.float32)


def _background_like_mask(arr: np.ndarray, bg: np.ndarray) -> np.ndarray:
    """判定与背景同色或其柔和阴影/暗部：亮度等比例缩放的色比一致性。"""
    bg_safe = np.maximum(bg.astype(np.float32), 1.0)
    ratio = arr.astype(np.float32) / bg_safe[None, None, :]
    spread = ratio.max(axis=2) - ratio.min(axis=2)
    mean_ratio = ratio.mean(axis=2)
    raw = np.abs(arr.astype(np.float32) - bg[None, None, :]).max(axis=2)
    colored_bg = float(bg.max() - bg.min()) > 30.0
    if colored_bg:
        return (raw < 52.0) | ((spread < 0.16) & (mean_ratio > 0.42) & (mean_ratio < 1.12))
    return (raw < 36.0) | ((spread < 0.12) & (mean_ratio > 0.30) & (mean_ratio < 1.15))


@dataclass
class _RunComponent:
    area: int
    x0: int
    y0: int
    x1: int  # inclusive
    y1: int  # inclusive
    runs: List[Tuple[int, int, int]]  # (y, start, end) end exclusive
    border: bool


def _connected_components_runs(mask: np.ndarray) -> List[_RunComponent]:
    """基于行程编码 + 并查集的 4 邻域连通域分析，返回各连通域统计。"""
    h, w = mask.shape
    parent: List[int] = []

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    run_records: List[Tuple[int, int, int, int]] = []  # (y, s, e, rid)
    prev_runs: List[Tuple[int, int, int]] = []  # (s, e, rid)
    for y in range(h):
        row = mask[y]
        if not row.any():
            prev_runs = []
            continue
        padded = np.empty(w + 2, dtype=np.int8)
        padded[0] = 0
        padded[-1] = 0
        padded[1:-1] = row.view(np.int8)
        diff = np.diff(padded)
        starts = np.flatnonzero(diff == 1).tolist()
        ends = np.flatnonzero(diff == -1).tolist()
        cur_runs: List[Tuple[int, int, int]] = []
        j = 0
        for s, e in zip(starts, ends):
            rid = len(parent)
            parent.append(rid)
            run_records.append((y, s, e, rid))
            while j < len(prev_runs) and prev_runs[j][1] <= s:
                j += 1
            k = j
            while k < len(prev_runs) and prev_runs[k][0] < e:
                union(rid, prev_runs[k][2])
                k += 1
            cur_runs.append((s, e, rid))
        prev_runs = cur_runs

    stats: Dict[int, _RunComponent] = {}
    for y, s, e, rid in run_records:
        root = find(rid)
        comp = stats.get(root)
        if comp is None:
            comp = _RunComponent(area=0, x0=s, y0=y, x1=e - 1, y1=y,
                                 runs=[], border=False)
            stats[root] = comp
        comp.area += e - s
        comp.x0 = min(comp.x0, s)
        comp.x1 = max(comp.x1, e - 1)
        comp.y0 = min(comp.y0, y)
        comp.y1 = max(comp.y1, y)
        comp.runs.append((y, s, e))
        if y == 0 or y == h - 1 or s == 0 or e == w:
            comp.border = True
    return list(stats.values())


def _paint_runs(components: Sequence[_RunComponent], shape: Tuple[int, int]) -> np.ndarray:
    out = np.zeros(shape, dtype=bool)
    for comp in components:
        for y, s, e in comp.runs:
            out[y, s:e] = True
    return out


def _foreground_mask_from_bg(arr: np.ndarray, bg: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回 (前景掩码, 背景特征掩码, 与边界连通的背景区域)。

    除与边界连通的白色/背景色区域外，还识别大面积亮青蓝垫板作为承托背景（垫上物体仍为前景）。
    """
    h, w = arr.shape[:2]
    bg_like = _background_like_mask(arr, bg)
    comps = _connected_components_runs(bg_like)
    outside = _paint_runs([c for c in comps if c.border], bg_like.shape)
    # 亮青蓝垫板（多图扫描常见承托面）：只把成片大面积垫板当作背景，避免误伤卡面蓝色花纹
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / np.maximum(mx, 1.0)
    mat_like = (b - r > 35) & (g - r > 80) & (b - g < 70) & (b > 170) & (sat > 0.30) & ~outside
    mat_big = np.zeros((h, w), dtype=bool)
    if mat_like.any():
        mat_min = max(800, int(h * w * 0.05))
        mat_comps = _connected_components_runs(mat_like)
        mat_big = _paint_runs([c for c in mat_comps if c.area >= mat_min], (h, w))
    fg = ~(outside | mat_big)
    return fg, bg_like, outside


# ============================================================================
# 多物体分割
# ============================================================================
def segment_objects(image: Image.Image, bg: np.ndarray) -> Tuple[List[ObjectRegion], Image.Image, Tuple[int, int], float]:
    """在缩小的分析图上分割独立物体并映射回原图 ROI。"""
    full_w, full_h = image.size
    scale = min(1.0, SEG_MAX_SIDE / float(max(full_w, full_h)))
    sw = max(2, int(round(full_w * scale)))
    sh = max(2, int(round(full_h * scale)))
    small = image.resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    fg, _bg_like, _outside = _foreground_mask_from_bg(arr, bg)
    comps = _connected_components_runs(fg)
    total = float(sw * sh)
    min_area = max(SEG_MIN_AREA_PX, total * SEG_MIN_AREA_RATIO)
    kept: List[_RunComponent] = []
    for comp in comps:
        if comp.area < min_area:
            continue
        bw = comp.x1 - comp.x0 + 1
        bh = comp.y1 - comp.y0 + 1
        fill = comp.area / float(max(1, bw * bh))
        # 文字笔画/碎图块等低实心度连通域不作为独立物体（白底字/印刷稿走整图兜底）
        if fill < 0.35:
            continue
        # 贴边的细长扫描仪边条不算商品
        if ((comp.x0 <= 1 or comp.x1 >= sw - 2) and bw < sw * 0.03):
            continue
        if ((comp.y0 <= 1 or comp.y1 >= sh - 2) and bh < sh * 0.03):
            continue
        kept.append(comp)
    kept.sort(key=lambda c: c.area, reverse=True)
    if kept:
        largest = kept[0].area
        kept = [c for c in kept if c.area >= largest * 0.03]
    kept.sort(key=lambda c: (c.y0, c.x0))
    kept_area = sum(c.area for c in kept)
    if not kept or (len(kept) > 1 and kept_area < total * 0.10):
        # 前景过碎/占比过小（同色白底白纸、满版插画等），按整图单对象兜底
        kept = []

    regions: List[ObjectRegion] = []
    sx = full_w / float(sw)
    sy = full_h / float(sh)
    for idx, comp in enumerate(kept):
        cx0, cy0 = int(round(comp.x0 * sx)), int(round(comp.y0 * sy))
        cx1, cy1 = int(round((comp.x1 + 1) * sx)), int(round((comp.y1 + 1) * sy))
        cx0, cy0 = max(0, cx0), max(0, cy0)
        cx1, cy1 = min(full_w, cx1), min(full_h, cy1)
        if cx1 - cx0 < 16 or cy1 - cy0 < 16:
            continue
        clipped = {
            "left": comp.x0 <= 1 or cx0 <= 0,
            "right": comp.x1 >= sw - 2 or cx1 >= full_w,
            "top": comp.y0 <= 1 or cy0 <= 0,
            "bottom": comp.y1 >= sh - 2 or cy1 >= full_h,
        }
        margin = max(8, int(round(max(cx1 - cx0, cy1 - cy0) * 0.035)))
        rx0 = max(0, cx0 - margin)
        ry0 = max(0, cy0 - margin)
        rx1 = min(full_w, cx1 + margin)
        ry1 = min(full_h, cy1 + margin)
        regions.append(ObjectRegion(
            index=idx,
            box_full=(cx0, cy0, cx1, cy1),
            roi_full=(rx0, ry0, rx1, ry1),
            clipped=clipped,
            analysis_area=int(comp.area),
        ))
    # 无有效物体（白纸满幅/同色背景）时按整图单对象兜底
    if not regions:
        regions.append(ObjectRegion(
            index=0,
            box_full=(0, 0, full_w, full_h),
            roi_full=(0, 0, full_w, full_h),
            clipped={"left": True, "right": True, "top": True, "bottom": True},
            analysis_area=int(sw * sh),
        ))
    return regions, small, (sw, sh), scale


# ============================================================================
# 直线拟合与校验
# ============================================================================
def _fit_line_least_squares(u: np.ndarray, v: np.ndarray) -> Tuple[float, float]:
    """拟合 v = a*u + b（最小二乘）。"""
    um = float(u.mean())
    vm = float(v.mean())
    du = u - um
    denom = float(np.dot(du, du))
    if denom <= 1e-9:
        return 0.0, vm
    a = float(np.dot(du, v - vm) / denom)
    b = vm - a * um
    return a, b


def _ransac_line(points: np.ndarray, vertical: bool, rng: np.random.Generator) -> Optional[Tuple[float, float, np.ndarray, float]]:
    """对候选边界点做 RANSAC 直线拟合，返回 (a, b, inlier_mask, residual_rms)，模型 v = a*u + b。"""
    if len(points) < 8:
        return None
    if vertical:
        u = points[:, 1].astype(np.float64)   # y 自变量
        v = points[:, 0].astype(np.float64)   # x 因变量
    else:
        u = points[:, 0].astype(np.float64)   # x
        v = points[:, 1].astype(np.float64)   # y
    span_u = float(u.max() - u.min())
    if span_u <= 2.0:
        return None
    n = len(points)
    tol = max(RANSAC_TOL, span_u * 0.002)
    best_score = -1.0
    best_model: Optional[Tuple[float, float]] = None
    for _ in range(RANSAC_ITER):
        i, j = int(rng.integers(0, n)), int(rng.integers(0, n))
        if i == j:
            continue
        if abs(u[i] - u[j]) < span_u * 0.08:
            continue
        a = (v[j] - v[i]) / (u[j] - u[i])
        if abs(a) > 0.60:  # 约 31° 以上不像是纸张/卡片直边
            continue
        b = v[i] - a * u[i]
        res = np.abs(v - (a * u + b))
        inliers = res <= tol
        cnt = int(inliers.sum())
        if cnt < 4:
            continue
        rms = float(np.sqrt(np.mean(res[inliers] ** 2)))
        score = cnt - rms * 0.5
        if score > best_score:
            best_score = score
            best_model = (a, b)
    if best_model is None:
        return None
    a, b = best_model
    for _ in range(3):
        res = np.abs(v - (a * u + b))
        inliers = res <= tol * 1.6
        if int(inliers.sum()) < 4:
            break
        a2, b2 = _fit_line_least_squares(u[inliers], v[inliers])
        if abs(a2 - a) > 0.05:
            break
        a, b = a2, b2
    res = np.abs(v - (a * u + b))
    inliers = res <= tol * 1.6
    if int(inliers.sum()) < 4:
        return None
    a, b = _fit_line_least_squares(u[inliers], v[inliers])
    res_in = np.abs(v[inliers] - (a * u[inliers] + b))
    rms = float(np.sqrt(np.mean(res_in ** 2)))
    return a, b, inliers, rms


def _collect_side_points(fg: np.ndarray, side: str) -> np.ndarray:
    """从前景掩码提取某边中段的候选边界点 (x,y)，分析尺度坐标。"""
    h, w = fg.shape
    ys, xs = np.where(fg)
    if len(xs) < 30:
        return np.zeros((0, 2), dtype=np.float64)
    x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    pts: List[Tuple[float, float]] = []
    if side in ("top", "bottom"):
        ca = int(round(x0 + bw * 0.10))
        cb = int(round(x1 - bw * 0.10))
        ca, cb = max(0, ca), min(w - 1, cb)
        for x in range(ca, cb + 1):
            col = fg[:, x]
            nz = np.flatnonzero(col)
            if len(nz) == 0:
                continue
            y = int(nz[0] if side == "top" else nz[-1])
            pts.append((float(x), float(y)))
    else:
        ra = int(round(y0 + bh * 0.10))
        rb = int(round(y1 - bh * 0.10))
        ra, rb = max(0, ra), min(h - 1, rb)
        for y in range(ra, rb + 1):
            row = fg[y]
            nz = np.flatnonzero(row)
            if len(nz) == 0:
                continue
            x = int(nz[0] if side == "left" else nz[-1])
            pts.append((float(x), float(y)))
    if not pts:
        return np.zeros((0, 2), dtype=np.float64)
    return np.asarray(pts, dtype=np.float64)


def _bilinear_sample(arr: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """对 HxWxC 数组做双线性采样，返回 (..., C)；越界坐标夹取到边界。"""
    h, w = arr.shape[:2]
    xs = np.clip(xs, 0.0, w - 1.0)
    ys = np.clip(ys, 0.0, h - 1.0)
    x0 = np.floor(xs).astype(np.int32)
    y0 = np.floor(ys).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    wx = (xs - x0)[..., None]
    wy = (ys - y0)[..., None]
    v00 = arr[y0, x0]
    v10 = arr[y0, x1]
    v01 = arr[y1, x0]
    v11 = arr[y1, x1]
    return (v00 * (1 - wx) + v10 * wx) * (1 - wy) + (v01 * (1 - wx) + v11 * wx) * wy


def _refine_edge_subpixel(arr: np.ndarray, line: EdgeLine, inlier_pts_analysis: np.ndarray,
                         scale_x: float, scale_y: float) -> Tuple[float, float, float]:
    """在分析尺度沿法线对颜色剖面梯度峰值做抛物线插值，返回全分辨率下的 (a, b, shift_px)。"""
    vertical = line.side in ("left", "right")
    a = line.slope
    b = line.intercept
    if vertical:
        # 全分辨率 x = a*y + b → 分析尺度 x_a = a_an*y_a + b_an
        a_an = a * (scale_x / scale_y)
        b_an = b * scale_x
        u_all = inlier_pts_analysis[:, 1]
        v_all = inlier_pts_analysis[:, 0]
    else:
        # 全分辨率 y = a*x + b → 分析尺度 y_a = a_an*x_a + b_an
        a_an = a * (scale_y / scale_x)
        b_an = b * scale_y
        u_all = inlier_pts_analysis[:, 0]
        v_all = inlier_pts_analysis[:, 1]
    if len(u_all) < 12:
        return a, b, 0.0
    u_lo, u_hi = float(np.min(u_all)), float(np.max(u_all))
    span = u_hi - u_lo
    if span < 8:
        return a, b, 0.0
    u_samples = np.linspace(u_lo + span * 0.06, u_hi - span * 0.06, 96)
    h, w = arr.shape[:2]
    if vertical:
        base_x = a_an * u_samples + b_an
        base_y = u_samples
        norm = math.hypot(1.0, a_an)
        nx, ny = 1.0 / norm, -a_an / norm
        inward = 1.0 if line.side == "left" else -1.0
    else:
        base_x = u_samples
        base_y = a_an * u_samples + b_an
        norm = math.hypot(1.0, a_an)
        nx, ny = -a_an / norm, 1.0 / norm
        inward = 1.0 if line.side == "top" else -1.0
    nx *= inward
    ny *= inward
    sample_ts = np.linspace(4.0, 8.0, 5)
    # 内外侧平均颜色向量
    sx_in = base_x[:, None] + sample_ts[None, :] * nx
    sy_in = base_y[:, None] + sample_ts[None, :] * ny
    sx_out = base_x[:, None] - sample_ts[None, :] * nx
    sy_out = base_y[:, None] - sample_ts[None, :] * ny
    mean_in = _bilinear_sample(arr, sx_in, sy_in).mean(axis=1)
    mean_out = _bilinear_sample(arr, sx_out, sy_out).mean(axis=1)
    direction = (mean_in - mean_out).mean(axis=0)
    dnorm = float(np.linalg.norm(direction))
    if dnorm < 8.0:
        return a, b, 0.0
    direction = direction / dnorm
    ts = np.linspace(-3.2, 3.2, 33)
    sx = base_x[:, None] + ts[None, :] * nx
    sy = base_y[:, None] + ts[None, :] * ny
    rgb = _bilinear_sample(arr, sx, sy)            # (K,T,3)
    prof = rgb @ direction.astype(np.float32)      # (K,T)
    grad = np.abs(np.diff(prof, axis=1))
    idx = grad.argmax(axis=1)
    step = float(ts[1] - ts[0])
    offsets = np.zeros(len(u_samples), dtype=np.float64)
    ok = np.zeros(len(u_samples), dtype=bool)
    for k in range(len(u_samples)):
        c = int(idx[k])
        if c <= 0 or c >= grad.shape[1] - 1:
            continue
        gl, g0, gr = float(grad[k, c - 1]), float(grad[k, c]), float(grad[k, c + 1])
        denom = gl - 2.0 * g0 + gr
        delta = 0.5 * (gl - gr) / denom if abs(denom) > 1e-6 else 0.0
        delta = max(-0.5, min(0.5, delta))
        t_center = float(ts[c]) + delta * step
        offsets[k] = t_center
        ok[k] = abs(t_center) <= 2.6
    if int(ok.sum()) < max(12, len(u_samples) // 3):
        return a, b, 0.0
    # 用梯度过弱位置剔除
    strength = grad[np.arange(len(u_samples)), idx]
    thr = max(1.0, float(np.median(strength)) * 0.35)
    ok &= strength >= thr
    if int(ok.sum()) < 12:
        return a, b, 0.0
    px = base_x[ok] + offsets[ok] * nx
    py = base_y[ok] + offsets[ok] * ny
    if vertical:
        a2, b2 = _fit_line_least_squares(py, px)
        if abs(a2 - a_an) > 0.025:
            return a, b, 0.0
        # 转换回全分辨率：x = a2*y + b2（分析尺度）→ x_f = (a2*sy/sx) y_f + b2/sx
        a_full = a2 * (scale_y / scale_x)
        b_full = b2 / scale_x
    else:
        a2, b2 = _fit_line_least_squares(px, py)
        if abs(a2 - a_an) > 0.025:
            return a, b, 0.0
        a_full = a2 * (scale_x / scale_y)
        b_full = b2 / scale_y
    shift_full = float(np.mean(np.abs(offsets[ok]))) / ((scale_x + scale_y) * 0.5)
    if shift_full > 4.0:
        return a, b, 0.0
    return a_full, b_full, shift_full


def _validate_edge(arr: np.ndarray, bg_like: np.ndarray, line: EdgeLine,
                   sx: float, sy: float) -> None:
    """两侧均值差、外侧背景占比、纹理能量校验，写入 line.contrast/out_bg/confidence/valid。"""
    vertical = line.side in ("left", "right")
    sample_rng = np.random.default_rng({"top": 11, "bottom": 17, "left": 23, "right": 29}.get(line.side, 7))
    if vertical:
        a_an = line.slope * (sx / sy)
        b_an = line.intercept * sx
        h, w = arr.shape[:2]
        ys = np.sort(sample_rng.uniform(h * 0.12, h * 0.88, 72))
        xs = a_an * ys + b_an
        base_x, base_y = xs, ys
        norm = math.hypot(1.0, a_an)
        nx, ny = 1.0 / norm, -a_an / norm
        inward = 1.0 if line.side == "left" else -1.0
    else:
        a_an = line.slope * (sy / sx)
        b_an = line.intercept * sy
        h, w = arr.shape[:2]
        xs = np.sort(sample_rng.uniform(w * 0.12, w * 0.88, 72))
        ys = a_an * xs + b_an
        base_x, base_y = xs, ys
        norm = math.hypot(1.0, a_an)
        nx, ny = -a_an / norm, 1.0 / norm
        inward = 1.0 if line.side == "top" else -1.0
    nx *= inward
    ny *= inward
    offs = np.array([5.0, 6.5, 8.0, 9.5], dtype=np.float64)
    in_x = base_x[:, None] + offs[None, :] * nx
    in_y = base_y[:, None] + offs[None, :] * ny
    out_x = base_x[:, None] - offs[None, :] * nx
    out_y = base_y[:, None] - offs[None, :] * ny
    rgb_in = _bilinear_sample(arr, in_x, in_y)
    rgb_out = _bilinear_sample(arr, out_x, out_y)
    diff = np.abs(rgb_in.mean(axis=1) - rgb_out.mean(axis=1))
    line.contrast = float(diff.max(axis=1).mean())
    # 外侧背景占比（按最近点采样，避免越界偏置）
    ox = base_x - 5.5 * nx
    oy = base_y - 5.5 * ny
    ix = np.clip(np.round(ox).astype(np.int32), 0, w - 1)
    iy = np.clip(np.round(oy).astype(np.int32), 0, h - 1)
    line.out_bg = float(bg_like[iy, ix].mean())
    # 纹理能量：沿边方向的局部起伏（外侧背景应比物体内部更平滑；法线方向明暗梯度不算纹理）
    lum_in = rgb_in.mean(axis=2)
    lum_out = rgb_out.mean(axis=2)
    tex_in = float(np.mean(np.abs(np.diff(lum_in, axis=0))))
    tex_out = float(np.mean(np.abs(np.diff(lum_out, axis=0))))
    texture_ok = tex_out <= max(4.0, tex_in * 2.0 + 2.0)
    ratio = 1.0
    if line.effective_length > 0:
        # 有效长度相对对象尺寸的检查在外层完成；此处置信度按对比度/背景/纹理
        ratio = min(1.0, line.contrast / 42.0)
    line.valid = (line.contrast >= CONTRAST_MIN
                  and line.out_bg >= OUT_BG_MIN
                  and texture_ok)
    line.confidence = 0.55 * ratio + 0.30 * min(1.0, line.out_bg / 0.8) + (0.15 if texture_ok else 0.0)
    if not line.valid:
        line.confidence = min(line.confidence, 0.30)


def detect_edges(roi_image: Image.Image, bg: np.ndarray, clipped: Dict[str, bool]) -> Dict[str, EdgeLine]:
    """识别 ROI 内单个物体的四条直边并完成 RANSAC、亚像素精修与二次校验。"""
    roi_w, roi_h = roi_image.size
    scale = min(1.0, EDGE_ANALYZE_SIDE / float(max(roi_w, roi_h)))
    sw = max(8, int(round(roi_w * scale)))
    sh = max(8, int(round(roi_h * scale)))
    small = roi_image.resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    fg, _bg_like, _outside = _foreground_mask_from_bg(arr, bg)
    # 只保留主物体连通域，排除 ROI 边缘混入的相邻物体碎片，避免边界点串到邻物
    fg_comps = _connected_components_runs(fg)
    if fg_comps:
        main_comp = max(fg_comps, key=lambda c: c.area)
        fg = _paint_runs([main_comp], fg.shape)
    bg_ref = ~fg
    scale_x = sw / float(roi_w)
    scale_y = sh / float(roi_h)
    rng = np.random.default_rng(20261221)

    edges: Dict[str, EdgeLine] = {}
    for side in ("top", "bottom", "left", "right"):
        vertical = side in ("left", "right")
        if clipped.get(side):
            edge = EdgeLine(side=side, clipped=True, valid=True, confidence=1.0)
            if side == "left":
                edge.slope, edge.intercept = 0.0, 0.0
            elif side == "right":
                edge.slope, edge.intercept = 0.0, float(roi_w)
            elif side == "top":
                edge.slope, edge.intercept = 0.0, 0.0
            else:
                edge.slope, edge.intercept = 0.0, float(roi_h)
            edge.effective_length = float(roi_h if vertical else roi_w)
            edges[side] = edge
            continue
        pts = _collect_side_points(fg, side)
        if len(pts) < 10:
            edges[side] = EdgeLine(side=side, valid=False, confidence=0.0)
            continue
        fitted = _ransac_line(pts, vertical, rng)
        if fitted is None:
            edges[side] = EdgeLine(side=side, valid=False, confidence=0.0)
            continue
        a_an, b_an, in_mask, rms_an = fitted
        inlier_pts_an = pts[in_mask]
        if len(inlier_pts_an) < 10:
            edges[side] = EdgeLine(side=side, valid=False, confidence=0.0)
            continue
        # 分析尺度 → 全分辨率 ROI 坐标
        if vertical:
            a_full = a_an * (scale_y / scale_x)
            b_full = b_an / scale_x
            eff_an = float(inlier_pts_an[:, 1].max() - inlier_pts_an[:, 1].min())
            eff_full = eff_an / scale_y
            span_full = sh / scale_y
            full_pts = inlier_pts_an / np.array([scale_x, scale_y])
        else:
            a_full = a_an * (scale_x / scale_y)
            b_full = b_an / scale_y
            eff_an = float(inlier_pts_an[:, 0].max() - inlier_pts_an[:, 0].min())
            eff_full = eff_an / scale_x
            span_full = sw / scale_x
            full_pts = inlier_pts_an / np.array([scale_x, scale_y])
        edge = EdgeLine(side=side, slope=a_full, intercept=b_full,
                        residual=float(rms_an / ((scale_x + scale_y) * 0.5)),
                        inliers=int(len(inlier_pts_an)), effective_length=eff_full,
                        inlier_points=full_pts)
        if eff_an < span_full * scale * MIN_EDGE_SPAN_RATIO:
            edge.valid = False
            edge.confidence = 0.0
            edges[side] = edge
            continue
        _validate_edge(arr, bg_ref, edge, scale_x, scale_y)
        if edge.valid:
            a_ref, b_ref, shift_full = _refine_edge_subpixel(
                arr, edge, inlier_pts_an, scale_x, scale_y)
            if shift_full > 0.0:
                edge.slope, edge.intercept = a_ref, b_ref
                edge.refine_shift = shift_full
                # 重新校验精修后的边界
                _validate_edge(arr, bg_ref, edge, scale_x, scale_y)
        edges[side] = edge
    return edges


# ============================================================================
# 几何计算与双方案
# ============================================================================
def _line_from_edge(edge: EdgeLine) -> Tuple[np.ndarray, np.ndarray]:
    if edge.side in ("top", "bottom"):
        return np.array([0.0, edge.intercept]), np.array([1.0, edge.slope])
    return np.array([edge.intercept, 0.0]), np.array([edge.slope, 1.0])


def _intersect_lines(p1: np.ndarray, d1: np.ndarray, p2: np.ndarray, d2: np.ndarray) -> Optional[np.ndarray]:
    denom = float(d1[0] * d2[1] - d1[1] * d2[0])
    if abs(denom) < 1e-9:
        return None
    diff = p2 - p1
    t = float(diff[0] * d2[1] - diff[1] * d2[0]) / denom
    return p1 + t * d1


def _compute_corners(edges: Dict[str, EdgeLine]) -> Optional[np.ndarray]:
    lines = {}
    for side in ("top", "bottom", "left", "right"):
        edge = edges.get(side)
        if edge is None:
            return None
        lines[side] = _line_from_edge(edge)
    tl = _intersect_lines(*lines["top"], *lines["left"])
    tr = _intersect_lines(*lines["top"], *lines["right"])
    br = _intersect_lines(*lines["bottom"], *lines["right"])
    bl = _intersect_lines(*lines["bottom"], *lines["left"])
    if any(p is None for p in (tl, tr, br, bl)):
        return None
    return np.stack([tl, tr, br, bl], axis=0)


def _weighted_angle(edges: Dict[str, EdgeLine], only_sides: Optional[Sequence[str]] = None) -> float:
    """按边长加权求统一刚性旋转角（弧度，正值表示逆时针旋转图像内容）。"""
    sides = only_sides or ("top", "bottom", "left", "right")
    num = 0.0
    den = 0.0
    for side in sides:
        edge = edges.get(side)
        if edge is None or edge.clipped:
            continue
        if side in ("top", "bottom"):
            ang = math.atan(edge.slope)
        else:
            ang = -math.atan(edge.slope)
        weight = max(1.0, edge.effective_length)
        num += ang * weight
        den += weight
    if den <= 0:
        return 0.0
    return num / den


def _rotate_point(x: float, y: float, angle_rad: float) -> Tuple[float, float]:
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    return c * x + s * y, -s * x + c * y


def _rotation_residual(corners: np.ndarray, angle_rad: float) -> Tuple[float, np.ndarray]:
    """将角点旋转到水平/竖直方向后，计算距标准矩形的最大偏差（像素）。"""
    center = corners.mean(axis=0)
    rot = np.zeros_like(corners)
    for i, (x, y) in enumerate(corners):
        rx, ry = _rotate_point(x - center[0], y - center[1], angle_rad)
        rot[i] = (rx, ry)
    tl, tr, br, bl = rot
    dw = abs((tr[0] - tl[0]) - (br[0] - bl[0])) * 0.5
    dh = abs((bl[1] - tl[1]) - (br[1] - tr[1])) * 0.5
    residual = max(
        abs(tl[0] - bl[0]), abs(tr[0] - br[0]),
        abs(tl[1] - tr[1]), abs(bl[1] - br[1]),
        dw, dh,
    )
    return float(residual), rot


def _rotated_canvas(roi_image: Image.Image, angle_rad: float) -> Tuple[Image.Image, float, float, float, float]:
    """刚体旋转 ROI（BICUBIC，填充白色，缩放 1.0），返回 (旋转图, 中心x, 中心y, cos, sin)。"""
    w, h = roi_image.size
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    cw = int(math.ceil(abs(c) * w + abs(s) * h)) + CANVAS_PAD * 2
    ch = int(math.ceil(abs(s) * w + abs(c) * h)) + CANVAS_PAD * 2
    coeffs = (
        c, -s, w / 2.0 - c * cw / 2.0 + s * ch / 2.0,
        s, c, h / 2.0 - s * cw / 2.0 - c * ch / 2.0,
    )
    rotated = roi_image.transform((cw, ch), Image.Transform.AFFINE, coeffs,
                                  resample=Image.Resampling.BICUBIC,
                                  fillcolor=(255, 255, 255))
    return rotated, cw / 2.0, ch / 2.0, c, s


def _canvas_to_roi(points_c: np.ndarray, w: int, h: int, cw: float, ch: float,
                   c: float, s: float) -> np.ndarray:
    """旋转画布坐标反变换回 ROI 原坐标。"""
    pts = np.asarray(points_c, dtype=np.float64)
    dxp = pts[:, 0] - cw
    dyp = pts[:, 1] - ch
    dx = c * dxp - s * dyp
    dy = s * dxp + c * dyp
    return np.stack([w / 2.0 + dx, h / 2.0 + dy], axis=1)


def _to_canvas(points: np.ndarray, w: int, h: int, cw: float, ch: float,
               c: float, s: float) -> np.ndarray:
    pts = np.asarray(points, dtype=np.float64)
    dx = pts[:, 0] - w / 2.0
    dy = pts[:, 1] - h / 2.0
    x = cw + c * dx + s * dy
    y = ch - s * dx + c * dy
    return np.stack([x, y], axis=0).T


def _trim_blue_edge(image: Image.Image) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    """裁掉四边 1~24px 极窄蓝/青垫板残条（外侧高蓝占比、紧邻内侧为亮中性纸面）。"""
    w, h = image.size
    if w < 64 or h < 64:
        return image, (0, 0, 0, 0)
    max_trim = min(24, max(6, int(round(min(w, h) * 0.01))))
    band = min(max_trim + 4, w, h)

    def classify(strip: np.ndarray):
        arr = strip.astype(np.float32)
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        sat = (mx - mn) / np.maximum(mx, 1.0)
        lum = arr.mean(axis=2)
        cyan = (b - r > 35) & (g - r > 80) & (b - g < 70) & (b > 170) & (sat > 0.30)
        teal = (b - r > 40) & (g - r > 45) & (b > 90) & (b < 170) & (g > 60) & (sat > 0.45)
        blue = cyan | teal
        neutral = (lum > 185) & (sat < 0.16)
        return blue, neutral

    def side_trim(blue_frac: np.ndarray, neutral_frac: np.ndarray) -> int:
        k = 0
        while k < max_trim and k < len(blue_frac) and float(blue_frac[k]) >= 0.01:
            k += 1
        if k <= 0:
            return 0
        end = min(len(neutral_frac), k + 3)
        check = neutral_frac[k:end]
        if check.size == 0 or float(check.mean()) < 0.55:
            return 0
        return k

    rgb = image.convert("RGB")
    top = np.asarray(rgb.crop((0, 0, w, band)), dtype=np.float32)
    bottom = np.asarray(rgb.crop((0, h - band, w, h)), dtype=np.float32)[::-1]
    left = np.asarray(rgb.crop((0, 0, band, h)), dtype=np.float32)
    right = np.asarray(rgb.crop((w - band, 0, w, h)), dtype=np.float32)[:, ::-1]
    t_b, t_n = classify(top)
    b_b, b_n = classify(bottom)
    l_b, l_n = classify(left)
    r_b, r_n = classify(right)
    et = side_trim(t_b.mean(axis=1), t_n.mean(axis=1))
    eb = side_trim(b_b.mean(axis=1), b_n.mean(axis=1))
    el = side_trim(l_b.mean(axis=0), l_n.mean(axis=0))
    er = side_trim(r_b.mean(axis=0), r_n.mean(axis=0))
    if not (et or eb or el or er):
        return image, (0, 0, 0, 0)
    l, t, r, b = el, et, w - er, h - eb
    if r - l < 32 or b - t < 32:
        return image, (0, 0, 0, 0)
    return image.crop((l, t, r, b)), (el, et, er, eb)


def _whiten_outside_quad(image: Image.Image, corners_crop: np.ndarray) -> Image.Image:
    """把长边矩形版裁切框内、四边拟合线之外的区域补为纯白（阴影/背景残片清零，不拉伸内容）。"""
    mask = Image.new("L", image.size, 0)
    pts = [(float(x), float(y)) for x, y in corners_crop]
    if len(pts) >= 3:
        ImageDraw.Draw(mask).polygon(pts, fill=255)
    white = Image.new("RGB", image.size, (255, 255, 255))
    return Image.composite(image, white, mask)


def _crop_from_single(corners_c: np.ndarray, canvas_size: Tuple[int, int],
                      clipped: Dict[str, bool]) -> Tuple[int, int, int, int]:
    tl, tr, br, bl = corners_c
    left = max(tl[0], bl[0])
    right = min(tr[0], br[0])
    top = max(tl[1], tr[1])
    bottom = min(bl[1], br[1])
    l = int(math.ceil(left - 1e-6)) + (0 if clipped.get("left") else CROP_INSET_SINGLE)
    t = int(math.ceil(top - 1e-6)) + (0 if clipped.get("top") else CROP_INSET_SINGLE)
    r = int(math.floor(right + 1e-6)) - (0 if clipped.get("right") else CROP_INSET_SINGLE)
    b = int(math.floor(bottom + 1e-6)) - (0 if clipped.get("bottom") else CROP_INSET_SINGLE)
    cw, ch = canvas_size
    l, t = max(0, l), max(0, t)
    r, b = min(cw, r), min(ch, b)
    if r - l < 2:
        r = min(cw, l + 2)
    if b - t < 2:
        b = min(ch, t + 2)
    return (l, t, r, b)


def _crop_from_long(corners_c: np.ndarray, canvas_size: Tuple[int, int]) -> Tuple[int, int, int, int]:
    xs, ys = corners_c[:, 0], corners_c[:, 1]
    cw, ch = canvas_size
    l = max(0, int(math.floor(float(xs.min()))) - CROP_MARGIN_LONG)
    t = max(0, int(math.floor(float(ys.min()))) - CROP_MARGIN_LONG)
    r = min(cw, int(math.ceil(float(xs.max()))) + CROP_MARGIN_LONG)
    b = min(ch, int(math.ceil(float(ys.max()))) + CROP_MARGIN_LONG)
    return (l, t, r, b)


# ============================================================================
# 标注核验图
# ============================================================================
def _draw_annotation(canvas_img: Image.Image, corners_c: np.ndarray, edges: Dict[str, EdgeLine],
                     clipped: Dict[str, bool], roi_w: int, roi_h: int, cw: float, ch: float,
                     c: float, s: float, single_box: Optional[Tuple[int, int, int, int]],
                     long_box: Optional[Tuple[int, int, int, int]],
                     long_polygon: Optional[np.ndarray], title: str) -> Image.Image:
    img = canvas_img.convert("RGB").copy()
    max_side = 1600
    scale = min(1.0, max_side / float(max(img.size)))
    if scale < 1.0:
        img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                         Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(img)
    sw, sh = img.size

    def map_pt(p) -> Tuple[float, float]:
        return float(p[0] * scale), float(p[1] * scale)

    def map_box(box):
        l, t, r, b = box
        return [map_pt((l, t)), map_pt((r, b))]

    # 最终拟合直边（绿线）：相邻角点连线
    order = [(0, 1, "top"), (1, 2, "right"), (2, 3, "bottom"), (3, 0, "left")]
    for i, j, side in order:
        edge = edges.get(side)
        if edge is None:
            continue
        color = _ANNOT_COLORS["clip"] if edge.clipped else _ANNOT_COLORS["edge"]
        draw.line([map_pt(corners_c[i]), map_pt(corners_c[j])], fill=color, width=2)
    # 采样内点（黄点）
    for side, edge in edges.items():
        if edge.clipped or edge.inlier_points is None or len(edge.inlier_points) == 0:
            continue
        step = max(1, len(edge.inlier_points) // 40)
        pts_c = _to_canvas(edge.inlier_points[::step], roi_w, roi_h, cw, ch, c, s)
        for p in pts_c:
            x, y = map_pt(p)
            draw.ellipse([x - 1.5, y - 1.5, x + 1.5, y + 1.5], fill=_ANNOT_COLORS["inlier"])
    # 画布截断边（青线）：原图边界在当前旋转画布中的映射
    canvas_lines = {
        "left": ([0.0, 0.0], [0.0, float(roi_h)]),
        "right": ([float(roi_w), 0.0], [float(roi_w), float(roi_h)]),
        "top": ([0.0, 0.0], [float(roi_w), 0.0]),
        "bottom": ([0.0, float(roi_h)], [float(roi_w), float(roi_h)]),
    }
    for side, flag in clipped.items():
        if not flag:
            continue
        (x1, y1), (x2, y2) = canvas_lines[side]
        p1, p2 = _to_canvas(np.array([[x1, y1], [x2, y2]]), roi_w, roi_h, cw, ch, c, s)
        draw.line([map_pt(p1), map_pt(p2)], fill=_ANNOT_COLORS["clip"], width=2)
    # 裁切框
    if single_box is not None:
        l, t, r, b = single_box
        draw.rectangle([map_pt((l, t)), map_pt((r, b))], outline=_ANNOT_COLORS["single"], width=2)
    if long_polygon is not None and len(long_polygon) >= 4:
        pts = [map_pt(p) for p in long_polygon[:4]]
        draw.line(pts + [pts[0]], fill=_ANNOT_COLORS["long"], width=2)
    elif long_box is not None:
        l, t, r, b = long_box
        draw.rectangle([map_pt((l, t)), map_pt((r, b))], outline=_ANNOT_COLORS["long"], width=2)
    # 标题说明
    try:
        draw.text((8, 6), title, fill=(20, 20, 20), font=_ui_font(15))
    except Exception:
        pass
    return img


# ============================================================================
# 主处理流程
# ============================================================================
def _unique_label(label: str, used: Dict[str, int]) -> str:
    count = used.get(label, 0) + 1
    used[label] = count
    return label if count == 1 else f"{label}{count}"


def _position_label(cx_frac: float, cy_frac: float) -> str:
    if cy_frac < 0.36:
        row = "上"
    elif cy_frac > 0.64:
        row = "下"
    else:
        row = ""
    if cx_frac < 0.36:
        col = "左"
    elif cx_frac > 0.64:
        col = "右"
    else:
        col = ""
    if row == "上":
        return {"左": "左上", "右": "右上", "": "上方"}[col]
    if row == "下":
        return {"左": "左下", "右": "右下", "": "下方"}[col]
    return {"左": "左侧", "右": "右侧", "": "中间"}[col]


def _atomic_save_png(image: Image.Image, path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".tmp_{uuid.uuid4().hex}.png")
    try:
        image.save(tmp, format="PNG")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _fallback_foreground_bbox(roi_image: Image.Image, bg: np.ndarray) -> Tuple[int, int, int, int]:
    """缩略尺度前景外接框，映射回 ROI 全分辨率坐标。"""
    roi_w, roi_h = roi_image.size
    scale = min(1.0, 420.0 / float(max(roi_w, roi_h)))
    sw = max(2, int(round(roi_w * scale)))
    sh = max(2, int(round(roi_h * scale)))
    small = roi_image.resize((sw, sh), Image.Resampling.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    fg, _bg_like, _outside = _foreground_mask_from_bg(arr, bg)
    ys, xs = np.where(fg)
    if len(xs) == 0:
        return (0, 0, roi_w, roi_h)
    sx, sy = roi_w / float(sw), roi_h / float(sh)
    return (int(xs.min() * sx), int(ys.min() * sy),
            int((xs.max() + 1) * sx), int((ys.max() + 1) * sy))


def _fallback_min_rect(roi_image: Image.Image, fg_bbox: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    x0, y0, x1, y1 = fg_bbox
    w, h = roi_image.size
    l = max(0, x0 - 1)
    t = max(0, y0 - 1)
    r = min(w, x1 + 2)
    b = min(h, y1 + 2)
    if r - l < 2 or b - t < 2:
        return (0, 0, w, h)
    return (l, t, r, b)


def process_image(image_path: str, out_dir: str, annotate_dir: Optional[str] = None,
                  overwrite: bool = True) -> List[ObjectResult]:
    """处理单张图片，输出 PNG 成品并返回各对象结果。"""
    image = _load_rgb(image_path)
    full_w, full_h = image.size
    full_arr = np.asarray(image)
    bg = _estimate_bg_color(full_arr)
    regions, _small, _small_size, _scale = segment_objects(image, bg)
    multi = len(regions) > 1
    stem = os.path.splitext(os.path.basename(image_path))[0]
    results: List[ObjectResult] = []
    used_labels: Dict[str, int] = {}

    for region in regions:
        rx0, ry0, rx1, ry1 = region.roi_full
        roi_image = image.crop((rx0, ry0, rx1, ry1))
        roi_w, roi_h = roi_image.size
        res = ObjectResult(source=image_path, index=region.index)
        cx = 0.5 * (region.box_full[0] + region.box_full[2]) / float(full_w)
        cy = 0.5 * (region.box_full[1] + region.box_full[3]) / float(full_h)
        label = _position_label(cx, cy) if multi else ""
        res.label = _unique_label(label, used_labels) if multi else ""

        edges = detect_edges(roi_image, bg, region.clipped)
        res.edges = edges
        valid_edges = [e for e in edges.values() if e.valid and not e.clipped]
        any_invalid = any(not e.valid for e in edges.values())
        mean_conf = float(np.mean([e.confidence for e in edges.values()])) if edges else 0.0
        res.confidence = mean_conf
        corners = _compute_corners(edges)

        # 有效性与规整性评估
        fallback = any_invalid or corners is None
        if not fallback:
            # 退化/不自洽检查：边长与非退化面积
            tl, tr, br, bl = corners
            width_est = 0.5 * (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl))
            height_est = 0.5 * (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr))
            if width_est < 8 or height_est < 8:
                fallback = True
            else:
                # 内角检查：接近 90° 才算矩形状物体（圆弧/异形会明显偏离）
                vecs = [tr - tl, br - tr, bl - br, tl - bl]
                dirs = []
                for k in range(4):
                    nxt = vecs[(k + 1) % 4]
                    cur = vecs[k]
                    cosv = float(np.dot(cur, nxt) / max(1e-9, np.linalg.norm(cur) * np.linalg.norm(nxt)))
                    dirs.append(abs(math.degrees(math.acos(max(-1.0, min(1.0, cosv)))) - 90.0))
                if max(dirs) > 25.0:
                    fallback = True
        if fallback:
            res.scheme = "fallback"
            bbox = _fallback_foreground_bbox(roi_image, bg)
            box = _fallback_min_rect(roi_image, bbox)
            crop_img = roi_image.crop(box)
            res.single_box = box
            res.notes.append("未识别到完整有效的四条直边，降级为外接最小矩形裁切")
            name = _output_name(stem, res.label, multi, "normal")
            out_path = os.path.join(out_dir, name)
            if overwrite or not os.path.exists(out_path):
                _atomic_save_png(crop_img, out_path)
            res.outputs.append(out_path)
            if annotate_dir:
                res.annotate_path = _save_fallback_annotation(roi_image, box, os.path.join(
                    annotate_dir, _annotation_name(name)), res.notes[0])
            results.append(res)
            continue

        tl, tr, br, bl = corners
        # 统一旋转角：按各有效边长度加权
        uniform_rad = _weighted_angle(edges)
        residual_px, _rot_corners = _rotation_residual(corners, uniform_rad)
        res.residual_px = residual_px
        res.uniform_angle_deg = math.degrees(uniform_rad)
        res.corners = corners

        # 两条长边角度（长边矩形版）
        len_h = 0.5 * (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl))
        len_v = 0.5 * (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr))
        if len_h >= len_v:
            long_rad = _weighted_angle(edges, ("top", "bottom"))
        else:
            long_rad = _weighted_angle(edges, ("left", "right"))
        if long_rad == 0.0 and uniform_rad != 0.0:
            long_rad = uniform_rad
        res.long_angle_deg = math.degrees(long_rad)

        # 低置信度：自动降级为长边矩形版单方案
        degraded = mean_conf < CONFIDENCE_MIN
        dual = (not degraded) and residual_px > SINGLE_SCHEME_RESIDUAL
        if degraded:
            res.scheme = "degraded"
            res.notes.append(f"边界置信度偏低 ({mean_conf:.2f})，降级为长边矩形版单方案")
        elif dual:
            res.scheme = "dual"
        else:
            res.scheme = "single"

        # 旋转并生成裁切
        rot_uni, cwu, chu, cu, su = _rotated_canvas(roi_image, uniform_rad)
        single_corners = _to_canvas(corners, roi_w, roi_h, cwu, chu, cu, su)
        single_box = _crop_from_single(single_corners, rot_uni.size, region.clipped)
        single_img = rot_uni.crop(single_box)
        single_img, (el, et, er, eb) = _trim_blue_edge(single_img)
        if el or et or er or eb:
            single_box = (single_box[0] + el, single_box[1] + et,
                          single_box[2] - er, single_box[3] - eb)

        long_box = None
        long_img = None
        if dual or degraded:
            if abs(long_rad - uniform_rad) < 1e-7:
                rot_long, corners_long, cwl, chl, cl, sl = rot_uni, single_corners, cwu, chu, cu, su
            else:
                rot_long, cwl, chl, cl, sl = _rotated_canvas(roi_image, long_rad)
                corners_long = _to_canvas(corners, roi_w, roi_h, cwl, chl, cl, sl)
            long_box = _crop_from_long(corners_long, rot_long.size)
            corners_in_crop = corners_long - np.array([long_box[0], long_box[1]], dtype=np.float64)
            long_img = _whiten_outside_quad(rot_long.crop(long_box), corners_in_crop)
            long_img, (l_el, l_et, l_er, l_eb) = _trim_blue_edge(long_img)
            if l_el or l_et or l_er or l_eb:
                long_box = (long_box[0] + l_el, long_box[1] + l_et,
                            long_box[2] - l_er, long_box[3] - l_eb)

        # 保存输出
        if res.scheme == "single":
            name = _output_name(stem, res.label, multi, "normal")
            out_path = os.path.join(out_dir, name)
            if overwrite or not os.path.exists(out_path):
                _atomic_save_png(single_img, out_path)
            res.outputs.append(out_path)
            res.single_box = single_box
            res.angle_deg = float(res.uniform_angle_deg)
        elif res.scheme == "dual":
            name = _output_name(stem, res.label, multi, "normal")
            out_path = os.path.join(out_dir, name)
            if overwrite or not os.path.exists(out_path):
                _atomic_save_png(single_img, out_path)
            res.outputs.append(out_path)
            res.single_box = single_box
            name_long = _output_name(stem, res.label, multi, "long")
            out_path_long = os.path.join(out_dir, name_long)
            if overwrite or not os.path.exists(out_path_long):
                _atomic_save_png(long_img, out_path_long)
            res.outputs.append(out_path_long)
            res.long_box = long_box
            res.angle_deg = float(res.uniform_angle_deg)
        else:  # degraded: only long-edge version
            name_long = _output_name(stem, res.label, multi, "long")
            out_path_long = os.path.join(out_dir, name_long)
            if overwrite or not os.path.exists(out_path_long):
                _atomic_save_png(long_img, out_path_long)
            res.outputs.append(out_path_long)
            res.long_box = long_box
            res.angle_deg = float(res.long_angle_deg or 0.0)

        if annotate_dir:
            title = (f"{stem} {res.label} | {res.scheme} | residual={residual_px:.1f}px "
                     f"| angle={res.angle_deg:.2f}°")
            long_poly = None
            if long_box is not None:
                l, t, r, b = long_box
                lc = np.array([[l, t], [r, t], [r, b], [l, b]], dtype=np.float64)
                if abs(long_rad - uniform_rad) >= 1e-7:
                    roi_pts = _canvas_to_roi(lc, roi_w, roi_h, cwl, chl, cl, sl)
                    long_poly = _to_canvas(roi_pts, roi_w, roi_h, cwu, chu, cu, su)
                else:
                    long_poly = lc
            annot = _draw_annotation(rot_uni, single_corners, edges, region.clipped,
                                     roi_w, roi_h, cwu, chu, cu, su,
                                     single_box if res.scheme in ("single", "dual") else None,
                                     None if long_poly is not None else long_box,
                                     long_poly, title)
            annot_path = os.path.join(annotate_dir,
                                      _annotation_name(_output_name(stem, res.label, multi, "normal")))
            os.makedirs(annotate_dir, exist_ok=True)
            annot.save(annot_path, format="PNG")
            res.annotate_path = annot_path
        results.append(res)
    return results


def _save_fallback_annotation(roi_image: Image.Image, box: Tuple[int, int, int, int],
                              path: str, note: str) -> str:
    img = roi_image.copy()
    draw = ImageDraw.Draw(img)
    draw.rectangle([box[0], box[1], box[2], box[3]], outline=_ANNOT_COLORS["single"], width=3)
    try:
        draw.text((10, 10), note, fill=(200, 30, 30), font=_ui_font(18))
    except Exception:
        pass
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    img.save(path, format="PNG")
    return path


def _output_name(stem: str, label: str, multi: bool, variant: str) -> str:
    parts = [stem]
    if multi and label:
        parts.append(label)
    parts.append("纠偏裁切")
    if variant == "long":
        parts.append("长边矩形版")
    return "_".join(parts) + ".png"


def _annotation_name(output_name: str) -> str:
    base, _ext = os.path.splitext(output_name)
    return base + "_标注.png"


# ============================================================================
# CLI
# ============================================================================
def collect_inputs(paths: Sequence[str], recursive: bool = False) -> List[str]:
    files: List[str] = []
    seen = set()

    def add(path: str) -> None:
        abs_path = os.path.abspath(path)
        if abs_path not in seen:
            seen.add(abs_path)
            files.append(abs_path)

    for raw in paths:
        if os.path.isfile(raw):
            add(raw)
        elif os.path.isdir(raw):
            iterator = os.walk(raw) if recursive else [next(os.walk(raw), (raw, [], []))]
            if recursive:
                for root, _dirs, names in iterator:
                    for name in sorted(names):
                        if os.path.splitext(name)[1].lower() in SUPPORTED_EXTS:
                            add(os.path.join(root, name))
            else:
                _root, _dirs, names = iterator[0]
                for name in sorted(names):
                    if os.path.splitext(name)[1].lower() in SUPPORTED_EXTS:
                        add(os.path.join(raw, name))
        else:
            print(f"[跳过] 路径不存在: {raw}", file=sys.stderr)
    return files


def _ensure_annotate_dir(annotate_dir: Optional[str], out_dir: str) -> Optional[str]:
    if not annotate_dir:
        return None
    out_abs = os.path.abspath(out_dir)
    ann_abs = os.path.abspath(annotate_dir)
    try:
        common = os.path.commonpath([out_abs, ann_abs])
    except ValueError:
        common = ""
    if common == out_abs:
        raise ValueError("标注核验图目录不能位于成品输出目录内（标注图不落盘到成品目录）")
    return ann_abs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="图像刚性纠偏裁切批量脚本：多物体分割 + 四直边拟合 + 只旋转/矩形裁切（无透视）")
    parser.add_argument("inputs", nargs="+", help="图片文件或目录路径")
    parser.add_argument("-o", "--out", default=DEFAULT_OUT_DIR,
                        help=f"成品输出目录（默认 {DEFAULT_OUT_DIR}）")
    parser.add_argument("--annotate-dir", default=None,
                        help="可选：标注核验图输出目录（不得位于成品输出目录内）")
    parser.add_argument("--recursive", action="store_true", help="递归扫描子目录中的图片")
    parser.add_argument("--no-overwrite", action="store_true", help="成品已存在时跳过覆盖")
    parser.add_argument("--report", default=None, help="可选：输出 JSON 处理报告路径")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        annotate_dir = _ensure_annotate_dir(args.annotate_dir, args.out)
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2
    files = collect_inputs(args.inputs, args.recursive)
    if not files:
        print("[错误] 未找到可处理的图片文件", file=sys.stderr)
        return 2
    os.makedirs(args.out, exist_ok=True)
    all_results: List[ObjectResult] = []
    ok_files = 0
    failed = 0
    started = time.time()
    for path in files:
        try:
            results = process_image(path, args.out, annotate_dir, overwrite=not args.no_overwrite)
            ok_files += 1
            all_results.extend(results)
            desc = []
            for r in results:
                tag = f"{r.label}:" if r.label else ""
                dims = [f"{os.path.basename(p)}" for p in r.outputs]
                desc.append(f"{tag}{r.scheme} residual={r.residual_px:.1f}px angle={r.angle_deg:+.2f}° -> {', '.join(dims)}")
            print(f"[完成] {os.path.basename(path)} | {len(results)} 个物体 | " + " ; ".join(desc))
            for r in results:
                for note in r.notes:
                    print(f"       [说明] {note}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[失败] {path}: {exc}", file=sys.stderr)
    if args.report:
        payload = []
        for r in all_results:
            payload.append({
                "source": r.source,
                "index": r.index,
                "label": r.label,
                "scheme": r.scheme,
                "angle_deg": round(r.angle_deg, 4),
                "uniform_angle_deg": round(r.uniform_angle_deg, 4),
                "long_angle_deg": None if r.long_angle_deg is None else round(r.long_angle_deg, 4),
                "residual_px": round(r.residual_px, 3),
                "confidence": round(r.confidence, 3),
                "single_box": r.single_box,
                "long_box": r.long_box,
                "outputs": r.outputs,
                "annotate": r.annotate_path,
                "notes": r.notes,
                "edges": {
                    side: {
                        "clipped": e.clipped,
                        "valid": e.valid,
                        "slope": round(e.slope, 6),
                        "intercept": round(e.intercept, 3),
                        "residual": round(e.residual, 3),
                        "inliers": e.inliers,
                        "effective_length": round(e.effective_length, 1),
                        "contrast": round(e.contrast, 2),
                        "out_bg": round(e.out_bg, 3),
                        "confidence": round(e.confidence, 3),
                        "refine_shift": round(e.refine_shift, 3),
                    }
                    for side, e in r.edges.items()
                },
            })
        report_path = os.path.abspath(args.report)
        os.makedirs(os.path.dirname(report_path), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"[报告] {report_path}")
    elapsed = time.time() - started
    print(f"[汇总] 成功 {ok_files} 张 / 失败 {failed} 张 / 物体 {len(all_results)} 个 / 用时 {elapsed:.1f}s")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

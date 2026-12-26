"""本地工具 · 图片操作。网图与周边使用四边裁切画布，扫描优化和长图拼接各用独立面板。

与 imgcut Web/桌面版功能对等：四条参考线拖动、精细模式（鼠标 20px → 参考线 1px）、
Shift 加速、边界吸附（预计算行/列边缘画像，后台线程分析）、自动识别内容边界、
像素放大镜（跟随拖动中的参考线）、撤销/重做（每张图独立历史）、精确像素输入、
多图槽位列表、单张与批量导出（保持原格式，PNG 无损，批量存统一的图片裁切目录）。

坐标一律存原始图片像素空间（display_crop 拖动中为浮点，释放时取整提交）；
渲染与命中检测用 scale+offset 换算，scale 不设 1.0 上限（图片撑满画布，
横图左右贴边、竖图上下贴边，适合带黑边的录播截图）。
"""

import math
import os
import threading
from dataclasses import dataclass, field, replace
from typing import Optional

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QPointF, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QIcon, QImage, QImageReader, QKeySequence, QPainter, QPainterPath, QPalette, QPen,
    QPixmap, QPolygonF, QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QCheckBox, QDialog, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QMessageBox, QPlainTextEdit, QProgressDialog, QPushButton, QSizePolicy, QSpinBox,
    QSplitter, QStackedWidget, QTabBar, QTextEdit, QToolTip, QVBoxLayout, QWidget,
)

from gui_qt.common import icon_button, post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.theme import current_palette
from toolbox import image_crop_bounds, image_crop_files
from toolbox.memory_cache import ByteLRU
from gui_qt.image_export import save_qimage
from toolbox.image_crop_output import (
    CropBatchOutput, CropDestination, CropExportCancelled, CropOutputError, crop_date_parts,
)
from toolbox.scan_crop import ShapeRegistry
from toolbox.scan_crop.contracts import valid_print_transform
from toolbox.scan_stitch.records import Poster

try:
    import numpy as _np
except Exception:
    _np = None

# ==================== 常量（镜像 imgcut 功能规格） ====================
MIN_CROP_SIZE = 1                 # 裁切区域单边最小像素
GUIDE_HIT_TOLERANCE = 8           # 参考线命中容差（屏幕像素）
INITIAL_INSET_RATIO = 0.2         # 初始四边内缩比例
FINE_MODE_RATIO = 20              # 精细模式：鼠标移动 20px → 参考线移动 1px
SHIFT_SPEED_MULTIPLIER = 5        # 按住 Shift 拖动的加速倍率
SNAP_RANGE = 5                    # 吸附搜索窗口 ±5 像素
EDGE_THRESHOLD = 60               # 吸附判定的逐像素亮度对比阈值
MAGNIFIER_SIZE = 240              # 放大镜边长(px)
MAGNIFIER_ZOOM_DEFAULT = 10
MAGNIFIER_ZOOM_MIN = 2
MAGNIFIER_ZOOM_MAX = 64
EXPORT_QUALITY = 92               # JPEG/WebP 导出质量（PNG 无损）
CROP_MODE_NETWORK = "network"
CROP_MODE_PRODUCT = "product"
CROP_MODE_LABELS = {CROP_MODE_NETWORK: "网图", CROP_MODE_PRODUCT: "周边"}
IMAGE_MODULES = {**CROP_MODE_LABELS, "scan": "扫描优化", "stitch": "长图拼接"}
VALID_EXTS = image_crop_files.PRODUCT_EXTS
NETWORK_VALID_EXTS = image_crop_files.NETWORK_EXTS
FMT_BY_EXT = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP",
              ".bmp": "BMP"}
_IMAGE_MAX_BYTES = 32 * 1024 * 1024
_IMAGE_MAX_PIXELS = image_crop_bounds.MAX_PIXELS
_IMAGE_MAX_DIMENSION = image_crop_bounds.MAX_DIMENSION
_PRODUCT_MAX_BYTES = image_crop_files.MAX_IMAGE_BYTES
_PRODUCT_MAX_PIXELS = 120_000_000
_PRODUCT_MAX_DIMENSION = 20_000
_IMAGE_FORMATS = {"jpeg", "jpg", "png", "webp", "bmp"}
_PRODUCT_ANALYZE_WIDTH = 700      # 周边识别分析宽度（原图按比例缩小检测）
_PRODUCT_BG_DIFF = 24             # 周边识别：背景中位色差阈值
_PRODUCT_ROW_RATIO = 0.004        # 周边识别：行列有效内容比例
_PRODUCT_PADDING = 2              # 周边识别：四周保留像素
_PRODUCT_INSET_RATIO = 0.022      # 周边识别：最终每边按对应维度内缩比例（去阴影/白边）
_PRODUCT_RADIUS_RATIO = 0.057     # 周边识别：普通背景圆角半径经验上限（保持既有样本稳定）
_PRODUCT_RADIUS_RATIO_MAT = 0.12  # 蓝垫上批量卡片的圆角半径上限（需要保留较大圆角）
_PRODUCT_MULTI_MIN_RATIO = 0.18   # 周边识别：多图切分单段最小高度比例

C_CANVAS_BG = QColor(30, 30, 35)        # 画布深底（深浅色主题下均固定）
C_MASK = QColor(0, 0, 0, 140)           # 裁切区外遮罩
C_GUIDE = QColor("#d9dde3")             # 参考线默认
C_GUIDE_ACTIVE = QColor("#f2c14e")      # 拖动中的参考线高亮
C_MAG_BG = QColor("#1a1a1a")
C_MAG_GRID = QColor(255, 255, 255, 30)
C_MAG_CROSS = QColor("#f2c14e")


# ==================== 数据结构 ====================
@dataclass
class CropRect:
    top: int
    bottom: int      # 独占边界（含 top 不含 bottom）
    left: int
    right: int

    def copy(self) -> "CropRect":
        return CropRect(self.top, self.bottom, self.left, self.right)

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


@dataclass
class ImageSlot:
    sid: int
    path: str
    name: str
    ext: str
    image: QImage                    # 仅列表缩略图，原始像素尺寸单独保存
    crop: CropRect
    display_crop: CropRect
    history: list = field(default_factory=list)
    history_index: int = 0
    profiles: Optional[tuple] = None       # (row_sum, row_cnt, col_sum, col_cnt)
    profile_pending: bool = False
    source_size: Optional[QSize] = None
    stamp: Optional[tuple] = None
    product: bool = False                  # 周边模式导入，使用扫描件尺寸限额
    angle: float = 0.0                     # 周边自动拉直角度（顺时针，度）
    work_box: Optional["CropRect"] = None  # 拉直后工作图在旋转画布中的裁切框
    work_size: Optional[QSize] = None      # 拉直后工作图尺寸
    alpha_shape: Optional[tuple] = None    # ("rounded", rx, ry) / ("ellipse",) / ("full",)
    parts: Optional[list] = None           # 多图切片（相对工作图坐标）
    source_box: Optional["CropRect"] = None  # 多对象页中该对象的原始区域
    quad: Optional[tuple] = None           # 透视纠正四角点（相对 source_box 的原图坐标）
    auto_part: bool = False                # 自动拆分出的子图，导出不再追加 _cropped
    warp_size: Optional[QSize] = None      # 朝向/精细拉直前的工作图尺寸（quad 重建用）
    halo_inset: Optional[tuple] = None     # 自动去除的亮色残边 (left, top, right, bottom)
    model_alpha: Optional[tuple] = None    # 模型精裁蒙版 (w, h, zlib_bytes, digest)
    quarter_turn: int = 0                  # 自动转正角度（顺时针 0/90/180/270）
    fine_tilt: float = 0.0                 # 转正后按文字行做的细微拉直（逆时针，度）
    print_transform: Optional[tuple] = None  # L2 纸稿预旋转、微调、填充色
    opaque_rgb: bool = False               # 不透明 ARGB 扫描统一走 RGB 插值路径
    poster: Optional[Poster] = None        # 已验证的多源拼接回放记录

    @property
    def width(self):
        if self.work_size is not None:
            return self.work_size.width()
        return self.source_size.width() if self.source_size is not None else self.image.width()

    @property
    def height(self):
        if self.work_size is not None:
            return self.work_size.height()
        return self.source_size.height() if self.source_size is not None else self.image.height()


class _ImageCropListWidget(QListWidget):
    importRequested = Signal(QPoint)

    def mouseDoubleClickEvent(self, event):
        super().mouseDoubleClickEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.importRequested.emit(event.position().toPoint())


_image_stamp = image_crop_files.image_stamp


def _read_bounded_image(path, target_size=None, limits=None, *, directory=None):
    """Read a stable local image with byte, format and pixel limits.

    The decoder receives an in-memory bounded payload so a malformed or replaced
    path cannot make QImageReader fall back to an unbounded full-file read.
    Returns ``(image, source_size)`` where ``source_size`` is the metadata size
    before optional thumbnail scaling.
    """
    max_bytes, max_pixels, max_dimension = limits or (
        _IMAGE_MAX_BYTES, _IMAGE_MAX_PIXELS, _IMAGE_MAX_DIMENSION)
    data = image_crop_files.read_image_bytes(path, max_bytes, directory=directory)

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    if not buffer.open(QIODevice.ReadOnly):
        raise RuntimeError("图片读取失败")
    reader = QImageReader(buffer)
    try:
        reader.setAutoTransform(True)
        reader.setDecideFormatFromContent(True)
        image_format = bytes(reader.format()).decode("ascii", "ignore").lower()
        source_size = reader.size()
        if (image_format not in _IMAGE_FORMATS or not source_size.isValid()
                or source_size.width() <= 0 or source_size.height() <= 0
                or source_size.width() > max_dimension
                or source_size.height() > max_dimension
                or source_size.width() * source_size.height() > max_pixels):
            raise RuntimeError("图片尺寸或格式超过安全限制")
        if target_size is not None and (source_size.width() > target_size.width()
                                        or source_size.height() > target_size.height()):
            scaled = source_size.scaled(target_size, Qt.KeepAspectRatio)
            reader.setScaledSize(QSize(max(1, scaled.width()), max(1, scaled.height())))
        image = reader.read()
    finally:
        buffer.close()
    if (image.isNull() or image.width() <= 0 or image.height() <= 0
            or image.width() * image.height() > max_pixels):
        raise RuntimeError("图片解码失败或尺寸超过安全限制")
    return image, source_size


def _limits_for(product: bool):
    return ((_PRODUCT_MAX_BYTES, _PRODUCT_MAX_PIXELS, _PRODUCT_MAX_DIMENSION)
            if product else (_IMAGE_MAX_BYTES, _IMAGE_MAX_PIXELS, _IMAGE_MAX_DIMENSION))


def read_image_slot(path, sid=0, product=False, *, directory=None):
    """只读尺寸与小缩略图；导入一批图片时不保留本批所有原图。"""
    stamp = _image_stamp(path, directory=directory)
    limits = _limits_for(product)
    thumbnail, size = _read_bounded_image(
        path, QSize(160, 160), limits=limits, directory=directory)
    if _image_stamp(path, directory=directory) != stamp:
        raise RuntimeError("图片已发生变化，请重新导入")
    crop = make_initial_crop(size.width(), size.height())
    return ImageSlot(sid=sid, path=path, name=os.path.basename(path),
                     ext=os.path.splitext(path)[1].lower(), image=thumbnail,
                     crop=crop, display_crop=crop.copy(), history=[crop.copy()],
                     source_size=size, stamp=stamp, product=product)


def read_original(slot):
    """原图只在当前编辑/逐张导出时读取，禁止把旧坐标套到已变化的文件上。"""
    if slot.stamp is not None and _image_stamp(slot.path) != slot.stamp:
        raise RuntimeError("原图已发生变化，请重新导入后再裁切")
    image, source_size = _read_bounded_image(
        slot.path, limits=_limits_for(slot.product))
    if slot.source_size is not None and source_size != slot.source_size:
        raise RuntimeError("原图尺寸已发生变化，请重新导入后再裁切")
    if slot.stamp is not None and _image_stamp(slot.path) != slot.stamp:
        raise RuntimeError("原图已发生变化，请重新导入后再裁切")
    return image


# ==================== 纯函数（无 Qt 界面依赖，便于离线自测） ====================
def make_initial_crop(img_w: int, img_h: int) -> CropRect:
    w, h = max(1, img_w), max(1, img_h)
    return CropRect(
        round(h * INITIAL_INSET_RATIO), round(h * (1 - INITIAL_INSET_RATIO)),
        round(w * INITIAL_INSET_RATIO), round(w * (1 - INITIAL_INSET_RATIO)),
    )


def clamp_crop(crop: CropRect, img_w: int, img_h: int) -> CropRect:
    w, h = max(1, img_w), max(1, img_h)
    top = max(0, min(crop.top, h))
    bottom = max(0, min(crop.bottom, h))
    left = max(0, min(crop.left, w))
    right = max(0, min(crop.right, w))
    top = min(top, bottom - MIN_CROP_SIZE)
    bottom = max(bottom, top + MIN_CROP_SIZE)
    left = min(left, right - MIN_CROP_SIZE)
    right = max(right, left + MIN_CROP_SIZE)
    return CropRect(top, bottom, left, right)


def clamp_line(edge: str, raw: float, other: CropRect, img_w: int, img_h: int) -> float:
    """拖动单边的夹取规则：对边坐标保持不变。"""
    w, h = max(1, img_w), max(1, img_h)
    if edge == "top":
        return max(0, min(other.bottom - MIN_CROP_SIZE, raw))
    if edge == "bottom":
        return max(other.top + MIN_CROP_SIZE, min(h, raw))
    if edge == "left":
        return max(0, min(other.right - MIN_CROP_SIZE, raw))
    return max(other.left + MIN_CROP_SIZE, min(w, raw))


def compute_edge_profiles(gray: QImage):
    """预计算行/列边缘画像（吸附查表）。

    row_sum/cnt[y]：|lum(y+1,x) - lum(y-1,x)| 中超过 EDGE_THRESHOLD 的
    求和/计数（只统计强边缘像素，口径与 imgcut Web 版一致）；
    col_sum/cnt[x] 同理为左右相邻列差。返回 (row_sum, row_cnt, col_sum, col_cnt)。
    """
    w, h = gray.width(), gray.height()
    if w < 3 or h < 3:
        return [0.0] * h, [0] * h, [0.0] * w, [0] * w
    stride = gray.bytesPerLine()
    buf = gray.constBits()

    if _np is not None:
        arr = _np.frombuffer(buf, dtype=_np.uint8).reshape(h, stride)[:, :w]
        row_sum, row_cnt = [0.0] * h, [0] * h
        col_sum = _np.zeros(w - 2, dtype=_np.int64)
        col_cnt = _np.zeros(w - 2, dtype=_np.int64)
        # 与原算法逐像素一致；临时 int16/掩码仅占 128 行，不复制整幅灰度图。
        for start in range(1, h - 1, 128):
            end = min(h - 1, start + 128)
            dv = _np.abs(arr[start + 1:end + 1].astype(_np.int16) - arr[start - 1:end - 1])
            mask = dv > EDGE_THRESHOLD
            row_cnt[start:end] = mask.sum(axis=1).tolist()
            dv *= mask
            row_sum[start:end] = dv.sum(axis=1).tolist()
        for start in range(0, h, 128):
            block = arr[start:start + 128]
            dh = _np.abs(block[:, 2:].astype(_np.int16) - block[:, :-2])
            mask = dh > EDGE_THRESHOLD
            col_cnt += mask.sum(axis=0)
            dh *= mask
            col_sum += dh.sum(axis=0)
        return row_sum, row_cnt, [0.0] + col_sum.tolist() + [0.0], [0] + col_cnt.tolist() + [0]

    step = 2 if w * h <= 4_000_000 else 4
    row_sum = [0.0] * h
    row_cnt = [0] * h
    for y in range(1, h - 1):
        below = (y + 1) * stride
        above = (y - 1) * stride
        s = 0.0
        c = 0
        for x in range(0, w, step):
            d = buf[below + x] - buf[above + x]
            if d < 0:
                d = -d
            if d > EDGE_THRESHOLD:
                s += d
                c += 1
        row_sum[y] = s
        row_cnt[y] = c
    col_sum = [0.0] * w
    col_cnt = [0] * w
    for x in range(1, w - 1):
        s = 0.0
        c = 0
        for y in range(0, h, step):
            base = y * stride
            d = buf[base + x + 1] - buf[base + x - 1]
            if d < 0:
                d = -d
            if d > EDGE_THRESHOLD:
                s += d
                c += 1
        col_sum[x] = s
        col_cnt[x] = c
    return row_sum, row_cnt, col_sum, col_cnt


def find_snap_edge(profiles, raw: float, edge: str, img_w: int, img_h: int) -> Optional[int]:
    """在 raw±SNAP_RANGE 内找最强亮度边缘并吸附（仅内容边缘）。"""
    if profiles is None:
        return None
    row_sum, row_cnt, col_sum, col_cnt = profiles
    is_horizontal = edge in ("top", "bottom")
    dim = img_h if is_horizontal else img_w
    s_sum, s_cnt = (row_sum, row_cnt) if is_horizontal else (col_sum, col_cnt)
    pos = int(round(raw))
    start = max(0, pos - SNAP_RANGE)
    end = min(dim - 1, pos + SNAP_RANGE)
    best = None
    best_strength = 0.0
    best_count = 0
    for p in range(start, end + 1):
        cnt = s_cnt[p]
        if cnt <= 0:
            continue
        strength = s_sum[p] / cnt
        if strength > best_strength or (strength == best_strength and cnt > best_count):
            best, best_strength, best_count = p, strength, cnt
    if best is not None and abs(best - pos) <= SNAP_RANGE:
        return best
    return None


def find_content_bounds(img: QImage) -> Optional[CropRect]:
    """网图自动对齐：在原始像素坐标上定位黑边内的画面。"""
    w, h = img.width(), img.height()
    if not image_crop_bounds.valid_size(w, h):
        return None
    rgba = img.convertToFormat(QImage.Format_RGBA8888_Premultiplied)
    if rgba.isNull():
        return None
    bounds = image_crop_bounds.network_crop_bounds(rgba.constBits(), w, h, rgba.bytesPerLine())
    return CropRect(*bounds) if bounds is not None else None


# ==================== 周边扫描件自动裁出与拉直 ====================
def _rgb_array(image: QImage):
    """QImage → RGB int16 数组（仅分析小图，避免复制整幅原图）。"""
    rgba = image.convertToFormat(QImage.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    stride = rgba.bytesPerLine()
    data = rgba.constBits()
    arr = _np.frombuffer(data, dtype=_np.uint8, count=stride * h)
    return arr.reshape(h, stride)[:, :w * 4].reshape(h, w, 4)[:, :, :3].astype(_np.int16)


def _product_mask(image: QImage):
    """按逐行/逐列边缘中位色估计背景，返回缩放后的商品掩码与缩放比。"""
    if _np is None:
        return None, 1.0
    w, h = image.width(), image.height()
    scale = min(1.0, _PRODUCT_ANALYZE_WIDTH / max(1, w))
    sw = max(2, int(w * scale))
    sh = max(2, int(h * scale))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small)
    edge_w = max(2, sw // 80)
    edge_h = max(2, sh // 80)
    left = _np.median(arr[:, :edge_w], axis=1)
    right = _np.median(arr[:, -edge_w:], axis=1)
    row_bg = (left + right) / 2
    top = _np.median(arr[:edge_h, :], axis=0)
    bottom = _np.median(arr[-edge_h:, :], axis=0)
    col_bg = (top + bottom) / 2
    diff = _np.minimum(_np.abs(arr - row_bg[:, None, :]).max(axis=2),
                       _np.abs(arr - col_bg[None, :, :]).max(axis=2))
    mask = diff > _PRODUCT_BG_DIFF
    # 5×5 邻域支持度过滤：去掉孤立的几个杂点像素，避免它们把外接框拉向空白处；
    # 保留连续的商品边缘（边缘处的 5×5 窗口仍有约一半属于商品本体）。
    if mask.size:
        padded = _np.pad(mask.astype(_np.int16), 2, mode="constant")
        integral = padded.cumsum(axis=0).cumsum(axis=1)
        integral = _np.pad(integral, ((1, 0), (1, 0)), mode="constant")
        hh, ww = mask.shape
        support = (integral[5:5 + hh, 5:5 + ww] - integral[:hh, 5:5 + ww]
                   - integral[5:5 + hh, :ww] + integral[:hh, :ww])
        mask = mask & (support >= 8)
    row_ratio = mask.mean(axis=1)
    col_ratio = mask.mean(axis=0)
    rows = _np.where(row_ratio > _PRODUCT_ROW_RATIO)[0]
    cols = _np.where(col_ratio > _PRODUCT_ROW_RATIO)[0]
    if not len(rows) or not len(cols):
        return None, scale
    trimmed = _np.zeros_like(mask)
    trimmed[rows.min():rows.max() + 1, cols.min():cols.max() + 1] = \
        mask[rows.min():rows.max() + 1, cols.min():cols.max() + 1]
    return trimmed, scale


# ---- 颜色突变边界线定位（紧贴卡片边缘，排除白边与阴影） ----
_EDGE_ANALYZE_WIDTH = 800         # 边界分析缩放宽度
_EDGE_SLOPE_RANGE = 0.06          # 首轮直线斜率搜索范围
_EDGE_WIDE_SLOPE_RANGE = 0.13     # 默认范围找不到完整四边时的放宽范围（大角度拍摄约 6°~7°）
_EDGE_RESIDUAL_RANGE = 0.016      # 拉直后残余斜率搜索范围
_EDGE_SLOPE_STEP = 0.005          # 斜率步长
_EDGE_MIN_SCORE = 1.2             # 沿线梯度累加最低得分
_EDGE_MIN_SUPPORT = 0.30          # 同号梯度点最低支撑比例
_EDGE_VERIFY_GAP = 4              # 两侧色差检测的取样间距（分析尺度像素）
_EDGE_VERIFY_DIFF = 16.0          # 两侧色差阈值
_EDGE_VERIFY_PASS = 0.55          # 两侧色差检测最低通过比例
_EDGE_CLUSTER = 16                # 同一物理边候选簇的间距（分析尺度像素）
_EDGE_OUTER_RATIO = 0.30          # 优先取最外侧有效边的相对强度门槛（避免金框/花纹内沿压过外沿）
_EDGE_OUTER_SHIFT = 0.15          # 外侧候选允许偏离最强边的最远比例
_EDGE_FULL_GUARD = 0.96           # 检测框接近满幅时视为满版扫描，交给原掩码逻辑


def _edge_small_array(image: QImage):
    """缩到分析宽度，返回 (RGB float32 数组, 缩放比)。"""
    w, h = image.width(), image.height()
    scale = min(1.0, _EDGE_ANALYZE_WIDTH / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return _rgb_array(small).astype(_np.float32), scale


def _signed_gradients(arr):
    """各通道带符号中心差分梯度。"""
    gx = _np.zeros_like(arr)
    gy = _np.zeros_like(arr)
    gx[:, 1:-1] = (arr[:, 2:] - arr[:, :-2]) * 0.5
    gy[1:-1, :] = (arr[2:, :] - arr[:-2, :]) * 0.5
    return gx, gy


def _line_score_table(gx, gy, vertical, slopes):
    """对每个斜率，沿线累加带符号梯度（颜色突变点位同向叠加），返回 [(a, score, support)]。

    竖直线 x = a*(y-h/2)+b；水平线 y = a*(x-w/2)+b；score[b] = max_c |Σ 梯度| / 有效行数。
    """
    h, w = gx.shape[:2]
    tables = []
    rows = _np.arange(h, dtype=_np.int32)
    cols = _np.arange(w, dtype=_np.int32)
    for a in slopes:
        if vertical:
            offsets = _np.round(a * (rows - h / 2.0)).astype(_np.int32)
            idx = cols[None, :] + offsets[:, None]           # (h, w)
            valid = (idx >= 0) & (idx < w)
            vals = gx[rows[:, None], _np.clip(idx, 0, w - 1)]  # (h, w, 3)
            vals = _np.where(valid[:, :, None], vals, 0.0)
            sums = vals.sum(axis=0)                          # (w, 3)
            cnt = _np.maximum(valid.sum(axis=0), 1)
            abs_sums = _np.abs(sums)
            ch = abs_sums.argmax(axis=1)                     # (w,)
            score = abs_sums[cols, ch] / cnt
            sign = _np.sign(sums[cols, ch])
            picked = vals[rows[:, None], cols[None, :], ch[None, :]]
            sup = ((_np.sign(picked) == sign[None, :])
                   & (_np.abs(picked) > 0.8)).sum(axis=0) / cnt
        else:
            offsets = _np.round(a * (cols - w / 2.0)).astype(_np.int32)
            idx = rows[None, :] + offsets[:, None]           # (w, h)
            valid = (idx >= 0) & (idx < h)
            vals = gy[_np.clip(idx, 0, h - 1), cols[:, None]]  # (w, h, 3)
            vals = _np.where(valid[:, :, None], vals, 0.0)
            sums = vals.sum(axis=0)                          # (h, 3)
            cnt = _np.maximum(valid.sum(axis=0), 1)
            abs_sums = _np.abs(sums)
            ch = abs_sums.argmax(axis=1)                     # (h,)
            score = abs_sums[rows, ch] / cnt
            sign = _np.sign(sums[rows, ch])
            picked = vals[cols[:, None], rows[None, :], ch[None, :]]
            sup = ((_np.sign(picked) == sign[None, :])
                   & (_np.abs(picked) > 0.8)).sum(axis=0) / cnt
        tables.append((float(a), score, sup))
    return tables


def _verify_edge_line(arr, a, b, vertical):
    """沿候选直线均匀取样，比较线两侧像素颜色差是否足够大。"""
    h, w = arr.shape[:2]
    gap = _EDGE_VERIFY_GAP
    n = 200
    if vertical:
        ys = _np.linspace(h * 0.06, h * 0.94, n)
        xs = _np.round(a * (ys - h / 2.0) + b).astype(_np.int32)
        yi = _np.round(ys).astype(_np.int32)
        ok = ((xs >= gap + 1) & (xs < w - gap - 1)
              & (yi >= gap + 1) & (yi < h - gap - 1))
        if int(ok.sum()) < 40:
            return 0.0
        yi, xs = yi[ok], xs[ok]
        diff = _np.abs(arr[yi, xs - gap] - arr[yi, xs + gap]).max(axis=1)
    else:
        xs = _np.linspace(w * 0.06, w * 0.94, n)
        ys = _np.round(a * (xs - w / 2.0) + b).astype(_np.int32)
        xi = _np.round(xs).astype(_np.int32)
        ok = ((ys >= gap + 1) & (ys < h - gap - 1)
              & (xi >= gap + 1) & (xi < w - gap - 1))
        if int(ok.sum()) < 40:
            return 0.0
        xi, ys = xi[ok], ys[ok]
        diff = _np.abs(arr[ys - gap, xi] - arr[ys + gap, xi]).max(axis=1)
    return float((diff > _EDGE_VERIFY_DIFF).mean())


def _refine_line(gx, gy, vertical, a0, b0):
    """在粗搜索得到的 (a0, b0) 附近做细步长局部搜索，返回更精确的 (a, b, score)。

    只接受与原方向同号（同一通道、同一侧明暗变化）的候选，避免跨过暗线后梯度反号。
    """
    h, w = gx.shape[:2]
    if vertical:
        axis = _np.arange(h, dtype=_np.float32)
        line_idx = _np.arange(h, dtype=_np.int32)
        grad = gx
        limit = w
    else:
        axis = _np.arange(w, dtype=_np.float32)
        line_idx = _np.arange(w, dtype=_np.int32)
        grad = gy
        limit = h
    mid = (h if vertical else w) / 2.0

    def sample(a, b):
        idx = _np.round(a * (axis - mid) + b).astype(_np.int32)
        ok = (idx >= 0) & (idx < limit)
        cnt = int(ok.sum())
        if cnt < 20:
            return None
        vals = grad[line_idx[ok], idx[ok]] if vertical else grad[idx[ok], line_idx[ok]]
        return vals.sum(axis=0), cnt

    base = sample(a0, b0)
    if base is None:
        return a0, b0, 0.0
    sums0, cnt0 = base
    channel = int(_np.abs(sums0).argmax())
    sign0 = float(_np.sign(sums0[channel])) or 1.0
    best_a, best_b, best_score = a0, b0, float(abs(sums0[channel]) / cnt0)
    for da in _np.arange(-0.004, 0.0041, 0.0005):
        a = a0 + da
        for db in (-1.0, -0.5, 0.0, 0.5, 1.0):
            res = sample(a, b0 + db)
            if res is None:
                continue
            sums, cnt = res
            if float(_np.sign(sums[channel])) != sign0:
                continue
            score = float(abs(sums[channel]) / cnt)
            if score > best_score:
                best_a, best_b, best_score = float(a), float(b0 + db), score
    return best_a, best_b, best_score


def _line_band_is_shadow(arr, a, b, vertical, side, inward=True):
    """沿直线取样，判断内侧/外侧窄带是否呈阴影特征（暗且低饱和）。"""
    h, w = arr.shape[:2]
    n = 120
    offs = _np.array([2, 4, 6, 8, 10], dtype=_np.int32)
    if vertical:
        ys = _np.linspace(h * 0.12, h * 0.88, n)
        xs = a * (ys - h / 2.0) + b
        yi = _np.round(ys).astype(_np.int32)
        xi = _np.round(xs).astype(_np.int32)
        ok = (xi >= 30) & (xi < w - 30) & (yi >= 2) & (yi < h - 2)
        if int(ok.sum()) < 20:
            return False
        yi, xi = yi[ok], xi[ok]
        direction = 1 if ((side == 'left') == inward) else -1
        xs_s = xi[:, None] + offs[None, :] * direction
        ys_s = _np.repeat(yi[:, None], len(offs), axis=1)
        px = arr[ys_s, _np.clip(xs_s, 0, w - 1)]
    else:
        xs = _np.linspace(w * 0.12, w * 0.88, n)
        ys = a * (xs - w / 2.0) + b
        xi = _np.round(xs).astype(_np.int32)
        yi = _np.round(ys).astype(_np.int32)
        ok = (yi >= 30) & (yi < h - 30) & (xi >= 2) & (xi < w - 2)
        if int(ok.sum()) < 20:
            return False
        xi, yi = xi[ok], yi[ok]
        direction = 1 if ((side == 'top') == inward) else -1
        ys_s = yi[:, None] + offs[None, :] * direction
        xs_s = _np.repeat(xi[:, None], len(offs), axis=1)
        px = arr[_np.clip(ys_s, 0, h - 1), xs_s]
    mx = px.max(axis=2)
    mn = px.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    shadow_like = (mx < 155) & (sat < 0.20)
    return float(shadow_like.mean()) >= 0.55


def _shadow_inner_offset(arr, a, b, vertical, side, reach):
    """从外沿沿法线向内步进，返回阴影带结束（卡片真实边缘）处的偏移量；无阴影返回 None。"""
    h, w = arr.shape[:2]
    n = 120
    if vertical:
        ys = _np.linspace(h * 0.12, h * 0.88, n)
        xs = a * (ys - h / 2.0) + b
        yi = _np.round(ys).astype(_np.int32)
        xi = _np.round(xs).astype(_np.int32)
    else:
        xs = _np.linspace(w * 0.12, w * 0.88, n)
        ys = a * (xs - w / 2.0) + b
        xi = _np.round(xs).astype(_np.int32)
        yi = _np.round(ys).astype(_np.int32)
    inward = 1 if side in ('left', 'top') else -1
    steps = _np.arange(2, 9, dtype=_np.int32)

    def shadow_frac(d):
        if vertical:
            xx = xi[:, None] + inward * (d + steps)[None, :]
            ok = (xx >= 0) & (xx < w)
            rows_ok = ok.all(axis=1)
            if int(rows_ok.sum()) < 20:
                return 0.0
            px = arr[yi[rows_ok][:, None], _np.clip(xx[rows_ok], 0, w - 1)]
        else:
            yy = yi[:, None] + inward * (d + steps)[None, :]
            ok = (yy >= 0) & (yy < h)
            rows_ok = ok.all(axis=1)
            if int(rows_ok.sum()) < 20:
                return 0.0
            px = arr[_np.clip(yy[rows_ok], 0, h - 1), xi[rows_ok][:, None]]
        mx = px.max(axis=2)
        mn = px.min(axis=2)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        lum = px.mean(axis=2)
        return float(((lum < 170) & (sat < 0.19)).mean())

    if shadow_frac(0) < 0.5:
        return None
    for d in range(1, reach):
        if shadow_frac(d) < 0.35:
            return d
    return None


def _detect_edge_lines(image: QImage, slopes):
    """颜色突变点位 → 线段累加 → 每边取最大边界并校验，返回 (sides, angle, scale)。"""
    arr, scale = _edge_small_array(image)
    h, w = arr.shape[:2]
    gx, gy = _signed_gradients(arr)
    sides = {'left': None, 'right': None, 'top': None, 'bottom': None}
    for vertical in (True, False):
        tables = _line_score_table(gx, gy, vertical, slopes)
        limit = w if vertical else h
        cands = []
        for a, score, sup in tables:
            for i in range(4, limit - 4):
                if score[i] < score[i - 1] or score[i] < score[i + 1]:
                    continue
                if sup[i] < _EDGE_MIN_SUPPORT or score[i] < _EDGE_MIN_SCORE:
                    continue
                if i < limit * 0.02 or i > limit * 0.98:
                    continue
                passed = _verify_edge_line(arr, a, i, vertical)
                if passed < _EDGE_VERIFY_PASS:
                    continue
                cands.append((i, float(score[i]), float(sup[i]), float(a), passed))
        for name in (('left', 'right') if vertical else ('top', 'bottom')):
            is_low = name in ('left', 'top')
            sub = [c for c in cands if (c[0] < limit * 0.5) == is_low]
            if not sub:
                continue
            sub.sort(key=lambda t: -t[1])
            best = sub[0]
            cluster = [c for c in sub if c[1] >= best[1] * 0.5
                       and abs(c[0] - best[0]) < _EDGE_CLUSTER]
            pick = (min(cluster, key=lambda t: t[0]) if is_low
                    else max(cluster, key=lambda t: t[0]))
            # 金框/花纹/深色卡的外沿可能比内部强线（金框内沿/白色边框）弱且超出原邻域：
            # 仅当原选边之外隔开一段距离仍有较强候选，且满足以下之一才向外扩到最外侧强边：
            #   1) 候选与原选边之间是彩色边框带（金框花纹等）；
            #   2) 候选线外侧紧贴蓝/青色垫板背景（卡片真实外轮廓压在垫板上）；
            #   3) 候选与原选边之间是亮中性卡片白边（白底上对比弱的外沿）。
            max_shift = max(_EDGE_CLUSTER * 2, int(limit * _EDGE_OUTER_SHIFT))

            def band_colored(pos_a, pos_b):
                lo, hi = min(pos_a, pos_b), max(pos_a, pos_b)
                if hi - lo < 3:
                    return False
                mid = 0.5 * (lo + hi)
                slope = best[3]
                vals = []
                if vertical:
                    ys = _np.linspace(h * 0.2, h * 0.8, 9)
                    xs = _np.round(slope * (ys - h / 2.0) + mid).astype(int)
                    for yy, xx in zip(ys.astype(int), xs):
                        if 0 <= yy < h and 0 <= xx < w:
                            p = arr[yy, xx]
                            vals.append(float((p.max() - p.min()) / max(p.max(), 1.0)))
                else:
                    xs = _np.linspace(w * 0.2, w * 0.8, 9)
                    ys = _np.round(slope * (xs - w / 2.0) + mid).astype(int)
                    for yy, xx in zip(ys, xs.astype(int)):
                        if 0 <= yy < h and 0 <= xx < w:
                            p = arr[yy, xx]
                            vals.append(float((p.max() - p.min()) / max(p.max(), 1.0)))
                return bool(vals) and float(_np.mean(vals)) > 0.20

            def band_light_neutral(pos_a, pos_b):
                """两候选线之间是亮中性卡片白边时，允许扩到白底上对比度较弱的外沿。"""
                lo, hi = min(pos_a, pos_b), max(pos_a, pos_b)
                if hi - lo < 3:
                    return False
                mid = 0.5 * (lo + hi)
                slope = best[3]
                lums, sats = [], []
                if vertical:
                    ys = _np.linspace(h * 0.2, h * 0.8, 9)
                    xs = _np.round(slope * (ys - h / 2.0) + mid).astype(int)
                    pairs = zip(ys.astype(int), xs)
                else:
                    xs = _np.linspace(w * 0.2, w * 0.8, 9)
                    ys = _np.round(slope * (xs - w / 2.0) + mid).astype(int)
                    pairs = zip(ys, xs.astype(int))
                for yy, xx in pairs:
                    if 0 <= yy < h and 0 <= xx < w:
                        p = arr[yy, xx]
                        lums.append(float(p.mean()))
                        sats.append(float((p.max() - p.min()) / max(p.max(), 1.0)))
                return (bool(lums) and float(_np.mean(lums)) > 190.0
                        and float(_np.mean(sats)) < 0.18)

            def outer_is_mat(cand):
                """候选线外侧（靠图像边缘一侧）紧贴像素是否为蓝/青色垫板。"""
                pos = cand[0] + (-4 if is_low else 4)
                slope = cand[3]
                hits = []
                if vertical:
                    ys = _np.linspace(h * 0.2, h * 0.8, 11)
                    xs = _np.round(slope * (ys - h / 2.0) + pos).astype(int)
                    pairs = zip(ys.astype(int), xs)
                else:
                    xs = _np.linspace(w * 0.2, w * 0.8, 11)
                    ys = _np.round(slope * (xs - w / 2.0) + pos).astype(int)
                    pairs = zip(ys, xs.astype(int))
                for yy, xx in pairs:
                    if 0 <= yy < h and 0 <= xx < w:
                        p = arr[yy, xx]
                        sat = float((p.max() - p.min()) / max(p.max(), 1.0))
                        hits.append(bool(p[2] - p[0] > 35 and p[1] - p[0] > 25 and sat > 0.30))
                return bool(hits) and float(_np.mean(hits)) >= 0.6

            beyond = [c for c in sub
                      if c[1] >= best[1] * _EDGE_OUTER_RATIO
                      and abs(c[0] - best[0]) <= max_shift
                      and ((pick[0] - c[0] >= _EDGE_CLUSTER) if is_low
                           else (c[0] - pick[0] >= _EDGE_CLUSTER))]
            beyond = [c for c in beyond
                      if band_colored(c[0], pick[0]) or outer_is_mat(c)
                      or band_light_neutral(c[0], pick[0])]
            if beyond:
                pick = (min(beyond, key=lambda t: t[0]) if is_low
                        else max(beyond, key=lambda t: t[0]))
            # 阴影修正：若外沿内侧紧贴暗而低饱和的阴影带，沿法线向内步进到阴影结束处（卡片真实边缘）
            reach = max(8, int(round(0.045 * min(w, h))))
            if _line_band_is_shadow(arr, pick[3], pick[0], vertical, name, inward=True):
                off = _shadow_inner_offset(arr, pick[3], pick[0], vertical, name, reach)
                if off is not None:
                    pick = ((pick[0] + off) if is_low else (pick[0] - off),
                            pick[1], pick[2], pick[3], pick[4])
            # 斜率/截距细步长局部精修，消除粗网格量化误差（否则拉直后仍残留零点几度）
            ra, rb, rscore = _refine_line(gx, gy, vertical, pick[3], pick[0])
            pick = (rb, max(rscore, 1e-3), pick[2], ra, pick[4])
            sides[name] = pick
    angle = 0.0
    angles = []
    for name, pick in sides.items():
        if pick is None:
            continue
        a = pick[3]
        deg = math.degrees(math.atan(a))
        angles.append((deg if name in ('left', 'right') else -deg, pick[1]))
    if angles:
        # 得分平方加权：强边（卡片外沿）主导角度，弱边/内部图案不拉偏
        total = sum(weight * weight for _, weight in angles)
        if total:
            angle = sum(deg * weight * weight for deg, weight in angles) / total
        if abs(angle) < 0.15:
            angle = 0.0
    return sides, angle, scale


def _line_intersection(v, h, width, height):
    """竖直线 x=a*(y-h/2)+b 与水平线 y=a*(x-w/2)+b 的交点（分析尺度坐标）。"""
    av, bv = v[3], v[0]
    ah, bh = h[3], h[0]
    denom = 1.0 - av * ah
    if abs(denom) < 1e-6:
        denom = 1e-6 if denom >= 0 else -1e-6
    x = (bv + av * bh - av * height / 2.0 - av * ah * width / 2.0) / denom
    y = ah * (x - width / 2.0) + bh
    return x, y


def _level_transform(angle, w, h):
    """与 rotate_to_level 等价的坐标变换：原图点 → 旋转画布点。"""
    mapped = QTransform().rotate(angle).mapRect(QRectF(0, 0, w, h))
    t = QTransform()
    t.translate(-mapped.left(), -mapped.top())
    t.translate(w / 2.0, h / 2.0)
    t.rotate(angle)
    t.translate(-w / 2.0, -h / 2.0)
    return t


def _warp_quad_to_rect(image: QImage, quad, width: int, height: int) -> Optional[QImage]:
    """把四角点 (左上、右上、右下、左下，源图坐标) 透视纠正为 width×height 的矩形图。"""
    tl, tr, br, bl = quad
    src_poly = QPolygonF([QPointF(tl[0], tl[1]), QPointF(tr[0], tr[1]),
                          QPointF(br[0], br[1]), QPointF(bl[0], bl[1])])
    dst_poly = QPolygonF([QPointF(0, 0), QPointF(width, 0),
                          QPointF(width, height), QPointF(0, height)])
    transform = QTransform.quadToQuad(src_poly, dst_poly)
    if transform is None:
        return None
    mapped = transform.mapRect(QRectF(0, 0, image.width(), image.height()))
    out = image.transformed(transform, Qt.SmoothTransformation)
    ox = int(round(-mapped.left()))
    oy = int(round(-mapped.top()))
    if out.isNull() or ox < 0 or oy < 0 or ox + width > out.width() or oy + height > out.height():
        return None
    return out.copy(ox, oy, width, height)


def _detect_edge_bounds(image: QImage, full_guard: float = None):
    """紧贴卡片边缘的边界定位：返回 (旋转后边界框, 角度, 原图四角点)；不完整时返回 (None, 0.0, None)。

    四角点按 左上、右上、右下、左下 顺序，坐标相对传入图片。
    """
    if _np is None:
        return None, 0.0, None
    guard = _EDGE_FULL_GUARD if full_guard is None else full_guard
    fallback_angle = 0.0
    for slope_range in (_EDGE_SLOPE_RANGE, _EDGE_WIDE_SLOPE_RANGE):
        sides, angle, scale = _detect_edge_lines(
            image, _np.arange(-slope_range, slope_range + 1e-9, _EDGE_SLOPE_STEP))
        rotated = image
        final, scale_final = sides, scale
        max_spread = 1.8
        if abs(angle) >= 0.15:
            rotated = rotate_to_level(image, angle)
            final, _residual, scale_final = _detect_edge_lines(
                rotated, _np.arange(-_EDGE_RESIDUAL_RANGE, _EDGE_RESIDUAL_RANGE + 1e-9,
                                    _EDGE_SLOPE_STEP))
            max_spread = 2.6
        if not all(final.get(k) is not None for k in ('left', 'right', 'top', 'bottom')):
            # 异形/阶梯形商品（如展开盒、异形卡）可能只检出部分直边；保留至少两条有效直边算出的倾角
            if not fallback_angle and abs(angle) >= 0.15:
                found = sum(1 for k in ('left', 'right', 'top', 'bottom') if sides.get(k) is not None)
                if found >= 2:
                    fallback_angle = angle
            continue
        # 规整性二次检查：四边斜率应指向同一个旋转角，偏差过大说明拼出的不是同一个规整外框
        degs = []
        for name in ('left', 'right'):
            if final.get(name) is not None:
                degs.append(math.degrees(math.atan(final[name][3])))
        for name in ('top', 'bottom'):
            if final.get(name) is not None:
                degs.append(-math.degrees(math.atan(final[name][3])))
        if degs and max(degs) - min(degs) > max_spread:
            continue
        inv = 1.0 / scale_final
        box = CropRect(int(round(final['top'][0] * inv)), int(round(final['bottom'][0] * inv)),
                       int(round(final['left'][0] * inv)), int(round(final['right'][0] * inv)))
        box = clamp_crop(box, rotated.width(), rotated.height())
        if box.width < 32 or box.height < 32:
            continue
        if (box.width >= rotated.width() * guard
                and box.height >= rotated.height() * guard):
            return None, 0.0, None
        # 四边交点（旋转后图坐标）→ 换算回传入图片坐标，供透视纠正使用
        sw = rotated.width() * scale_final
        sh = rotated.height() * scale_final
        corners_small = [
            _line_intersection(final['left'], final['top'], sw, sh),
            _line_intersection(final['right'], final['top'], sw, sh),
            _line_intersection(final['right'], final['bottom'], sw, sh),
            _line_intersection(final['left'], final['bottom'], sw, sh),
        ]
        corners_rot = [(x * inv, y * inv) for x, y in corners_small]
        if rotated is image:
            quad = tuple((round(x, 2), round(y, 2)) for x, y in corners_rot)
        else:
            t_inv, ok = _level_transform(angle, image.width(), image.height()).inverted()
            if not ok:
                continue
            pts = [t_inv.map(QPointF(x, y)) for x, y in corners_rot]
            quad = tuple((round(p.x(), 2), round(p.y(), 2)) for p in pts)
        return box, (angle if abs(angle) >= 0.15 else 0.0), quad
    return None, fallback_angle, None


_EDGE_REFINE_BAND_RATIO = 0.015   # 全分辨率边线精修搜索半宽比例
_EDGE_REFINE_BAND_MIN = 10.0
_EDGE_REFINE_BAND_MAX = 36.0
_EDGE_REFINE_SAMPLES = 360


def _fit_edge_line_fullres(arr, p0, p1, band):
    """在原始分辨率上沿粗边线法向搜索最强颜色突变点，鲁棒拟合精确直线。

    返回 ((a, b), 内点数) 或 (None, 0)。水平边拟合 y=a*x+b，竖直边拟合 x=a*y+b。
    """
    h, w = arr.shape[:2]
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dx, dy = x1 - x0, y1 - y0
    horizontal = abs(dx) >= abs(dy)
    pts = []
    if horizontal:
        if abs(dx) < 16.0:
            return None, 0
        slope = dy / dx
        inter = y0 - slope * x0
        for u in _np.linspace(0.08, 0.92, _EDGE_REFINE_SAMPLES):
            x = int(round(x0 + dx * float(u)))
            if x < 4 or x >= w - 4:
                continue
            yc = slope * x + inter
            lo = max(2, int(math.floor(yc - band)))
            hi = min(h - 3, int(math.ceil(yc + band)))
            if hi - lo < 6:
                continue
            strip = arr[lo - 1:hi + 2, x - 2:x + 3].mean(axis=1)
            grad = _np.abs(strip[2:] - strip[:-2]).max(axis=1)
            k = int(grad.argmax())
            if float(grad[k]) < 4.0:
                continue
            sub = 0.0
            if 0 < k < len(grad) - 1:
                g0, g1, g2 = float(grad[k - 1]), float(grad[k]), float(grad[k + 1])
                den = g0 - 2.0 * g1 + g2
                if abs(den) > 1e-6:
                    sub = max(-0.5, min(0.5, 0.5 * (g0 - g2) / den))
            pts.append((float(x), float(lo + k) + sub))
    else:
        if abs(dy) < 16.0:
            return None, 0
        slope = dx / dy
        inter = x0 - slope * y0
        for u in _np.linspace(0.08, 0.92, _EDGE_REFINE_SAMPLES):
            y = int(round(y0 + dy * float(u)))
            if y < 4 or y >= h - 4:
                continue
            xc = slope * y + inter
            lo = max(2, int(math.floor(xc - band)))
            hi = min(w - 3, int(math.ceil(xc + band)))
            if hi - lo < 6:
                continue
            strip = arr[y - 2:y + 3, lo - 1:hi + 2].mean(axis=0)
            grad = _np.abs(strip[2:] - strip[:-2]).max(axis=1)
            k = int(grad.argmax())
            if float(grad[k]) < 4.0:
                continue
            sub = 0.0
            if 0 < k < len(grad) - 1:
                g0, g1, g2 = float(grad[k - 1]), float(grad[k]), float(grad[k + 1])
                den = g0 - 2.0 * g1 + g2
                if abs(den) > 1e-6:
                    sub = max(-0.5, min(0.5, 0.5 * (g0 - g2) / den))
            pts.append((float(y), float(lo + k) + sub))
    pts = _np.asarray(pts, dtype=float)
    if len(pts) < 24:
        return None, 0
    design = _np.column_stack([pts[:, 0], _np.ones(len(pts), dtype=float)])
    keep = _np.ones(len(pts), dtype=bool)
    sol = None
    for _ in range(4):
        if int(keep.sum()) < 24:
            return None, 0
        sol, *_ = _np.linalg.lstsq(design[keep], pts[keep, 1], rcond=None)
        resid = _np.abs(pts[:, 1] - design @ sol)
        med = float(_np.median(resid[keep]))
        mad = float(_np.median(_np.abs(resid[keep] - med))) + 1e-6
        next_keep = resid <= max(1.2, med + 3.0 * mad)
        if int(next_keep.sum()) < 24:
            break
        keep = next_keep
    inliers = int(keep.sum())
    if sol is None or inliers < max(24, int(len(pts) * 0.25)):
        return None, inliers
    return (float(sol[0]), float(sol[1])), inliers


def _refine_quad_edges(image: QImage, quad):
    """按原始分辨率重新拟合四条外轮廓直线并求交点，精修透视裁剪四角。

    粗边线是在 800px 缩略图上按 0.005 斜率网格搜索得到的，斜边两端与底部
    阴影/圆角处会有几像素到十几像素误差；直接 warp 会残留约 0.2°~0.4° 的
    轻微梯形/倾斜。这里对每条粗边在 ±band 内逐点取全分辨率最强颜色边缘，
    剔除圆角/局部花纹离群点后用最小二乘拟合直线，四线交点即精确四角。
    """
    if _np is None or not quad or len(quad) != 4:
        return quad
    w, h = image.width(), image.height()
    if w < 64 or h < 64:
        return quad
    try:
        xs = [float(p[0]) for p in quad]
        ys = [float(p[1]) for p in quad]
    except (TypeError, ValueError, IndexError):
        return quad
    band = max(_EDGE_REFINE_BAND_MIN,
               min(_EDGE_REFINE_BAND_MAX, max(w, h) * _EDGE_REFINE_BAND_RATIO))
    pad = int(math.ceil(band * 2.0 + 16.0))
    x0 = max(0, int(math.floor(min(xs) - pad)))
    y0 = max(0, int(math.floor(min(ys) - pad)))
    x1 = min(w, int(math.ceil(max(xs) + pad)))
    y1 = min(h, int(math.ceil(max(ys) + pad)))
    if x1 - x0 < 64 or y1 - y0 < 64:
        return quad
    crop = image.copy(x0, y0, x1 - x0, y1 - y0)
    try:
        arr = _rgb_array(crop).astype(_np.float32)
    except Exception:
        return quad
    if arr.ndim != 3 or arr.shape[0] != crop.height() or arr.shape[1] != crop.width():
        return quad
    q = [(px - x0, py - y0) for px, py in zip(xs, ys)]
    tl, tr, br, bl = q
    top, nt = _fit_edge_line_fullres(arr, tl, tr, band)
    bottom, nb = _fit_edge_line_fullres(arr, bl, br, band)
    left, nl = _fit_edge_line_fullres(arr, tl, bl, band)
    right, nr = _fit_edge_line_fullres(arr, tr, br, band)
    if top is None or bottom is None or left is None or right is None:
        return quad
    if min(nt, nb, nl, nr) < 24:
        return quad

    def intersect(v_line, h_line):
        av, bv = v_line
        ah, bh = h_line
        den = 1.0 - av * ah
        if abs(den) < 1e-6:
            return None
        x = (av * bh + bv) / den
        return x, ah * x + bh

    ntl = intersect(left, top)
    ntr = intersect(right, top)
    nbr = intersect(right, bottom)
    nbl = intersect(left, bottom)
    if ntl is None or ntr is None or nbr is None or nbl is None:
        return quad
    new_q = (ntl, ntr, nbr, nbl)
    old_w = 0.5 * (math.hypot(tr[0] - tl[0], tr[1] - tl[1])
                   + math.hypot(br[0] - bl[0], br[1] - bl[1]))
    old_h = 0.5 * (math.hypot(bl[0] - tl[0], bl[1] - tl[1])
                   + math.hypot(br[0] - tr[0], br[1] - tr[1]))
    new_w = 0.5 * (math.hypot(ntr[0] - ntl[0], ntr[1] - ntl[1])
                   + math.hypot(nbr[0] - nbl[0], nbr[1] - nbl[1]))
    new_h = 0.5 * (math.hypot(nbl[0] - ntl[0], nbl[1] - ntl[1])
                   + math.hypot(nbr[0] - ntr[0], nbr[1] - ntr[1]))
    if min(new_w, new_h) < 32.0 or old_w < 32.0 or old_h < 32.0:
        return quad
    if (abs(new_w - old_w) > max(12.0, old_w * 0.08)
            or abs(new_h - old_h) > max(12.0, old_h * 0.08)):
        return quad
    max_shift = max(20.0, 0.06 * min(w, h))
    for old_pt, new_pt in zip((tl, tr, br, bl), new_q):
        if math.hypot(new_pt[0] - old_pt[0], new_pt[1] - old_pt[1]) > max_shift:
            return quad
    return tuple((round(px + x0, 2), round(py + y0, 2)) for px, py in new_q)


def _edge_box_clips_foreground(image: QImage, edge_box: Optional[CropRect], angle: float) -> bool:
    """直边定位框是否切掉了商品主体轮廓的明显部分（如两侧锯齿票根被框到内部花纹）。

    白底商品前景掩码若在 edge_box 外仍有超过 3% 的实体像素，说明直边只框到
    内部直线边框/花纹而非商品外轮廓，应放弃透视内框、改用完整轮廓透明裁切。
    """
    if _np is None or edge_box is None:
        return False
    rot = rotate_to_level(image, angle) if abs(angle) >= 0.01 else image
    arr, scale = _edge_small_array(rot)
    mask, step = _foreground_mask_small(arr)
    if mask is None:
        return False
    ys, xs = _np.nonzero(mask)
    if len(xs) < 200:
        return False
    inv = step / max(scale, 1e-6)
    fx = (xs.astype(_np.float64) + 0.5) * inv
    fy = (ys.astype(_np.float64) + 0.5) * inv
    pad = max(4.0, min(rot.width(), rot.height()) * 0.01)
    outside = ((fx < edge_box.left - pad) | (fx > edge_box.right + pad)
               | (fy < edge_box.top - pad) | (fy > edge_box.bottom + pad))
    if float(outside.mean()) <= 0.03:
        return False
    # 圆角卡片四周常有中性灰阴影/白边落在直边框外，不能仅凭“框外有前景”就判成
    # 被切掉轮廓；真正的齿边/花边票根框外是连续的彩色实体（黄/粉等有饱和度），
    # 只有框外前景中以有色像素为主时才放弃直边框。
    # 海报/印品常贴在深色垫板上：暗色边框/桌面不是商品彩色花边，不能算作被切轮廓。
    rgb = arr[ys[outside] * step, xs[outside] * step].astype(_np.float64)
    mx = rgb.max(axis=1)
    mn = rgb.min(axis=1)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    colored = (sat > 0.08) & (mx >= 80.0)
    if not bool(colored.any()):
        return False
    return float(colored.mean()) > 0.45


def find_product_bounds(img: QImage) -> Optional[CropRect]:
    """识别浅色背景上的周边商品外边界；无有效商品区域返回 None。"""
    mask, scale = _product_mask(img)
    if mask is None:
        return None
    ys, xs = _np.where(mask)
    if len(xs) < 100:
        return None
    inv = 1.0 / scale
    return clamp_crop(CropRect(
        max(0, int(ys.min() * inv)), min(img.height(), int((ys.max() + 1) * inv)),
        max(0, int(xs.min() * inv)), min(img.width(), int((xs.max() + 1) * inv))),
        img.width(), img.height())


def _product_hull(points):
    pts = sorted(set(map(tuple, points)))
    if len(pts) <= 2:
        return _np.array(pts, dtype=float)

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return _np.array(lower[:-1] + upper[:-1], dtype=float)


def find_product_angle(img: QImage, bounds: Optional[CropRect] = None) -> float:
    """返回周边商品的最小外接矩形倾角（顺时针，度）；圆形/不规则商品返回 0。"""
    if _np is None:
        return 0.0
    work = img
    if bounds is not None and bounds.width > 0 and bounds.height > 0:
        work = img.copy(QRect(bounds.left, bounds.top, bounds.width, bounds.height))
    mask, _scale = _product_mask(work)
    if mask is None:
        return 0.0
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return 0.0
    bw = xs.max() - xs.min() + 1
    bh = ys.max() - ys.min() + 1
    fill = len(xs) / max(1, bw * bh)
    # 圆形吧唧/包装等不规则物品不旋转，避免把完整商品转歪
    if fill < 0.86 and 0.75 <= bw / max(1, bh) <= 1.33:
        return 0.0
    step = max(1, len(xs) // 5000)
    hull = _product_hull(_np.column_stack([xs[::step], ys[::step]]).astype(float))
    best_area, best_deg = None, 0.0
    for deg in _np.arange(-8, 8.001, 0.2):
        t = math.radians(float(deg))
        c, s = math.cos(t), math.sin(t)
        x = hull[:, 0] * c - hull[:, 1] * s
        y = hull[:, 0] * s + hull[:, 1] * c
        area = float((x.max() - x.min()) * (y.max() - y.min()))
        if best_area is None or area < best_area:
            best_area, best_deg = area, float(deg)
    return best_deg


def _border_fill_color(img: QImage) -> QColor:
    """取四边像素中位色作为旋转画布底色，避免纯白画布与纸面之间形成假边界。"""
    if _np is None:
        return QColor(Qt.white)
    small = img.scaled(64, 64, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    rgb = _rgb_array(small)
    edges = _np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]], axis=0)
    med = _np.median(edges, axis=0)
    return QColor(int(round(float(med[0]))), int(round(float(med[1]))), int(round(float(med[2]))))


def rotate_to_level(img: QImage, angle: float) -> QImage:
    """围绕中心旋转并用纸面底色扩展画布；角度小于 0.01° 时不复制。"""
    if abs(angle) < 0.01:
        return img
    w, h = img.width(), img.height()
    mapped = QTransform().rotate(angle).mapRect(QRectF(0, 0, w, h))
    canvas = QImage(max(1, math.ceil(mapped.width())), max(1, math.ceil(mapped.height())),
                    QImage.Format_RGB32)
    canvas.fill(_border_fill_color(img))
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.translate(-mapped.left(), -mapped.top())
        painter.translate(w / 2, h / 2)
        painter.rotate(angle)
        painter.translate(-w / 2, -h / 2)
        painter.drawImage(0, 0, img)
    finally:
        painter.end()
    return canvas


def _largest_mask_component(mask):
    """只保留最大 4 邻接连通块，去掉零散反光/杂点。"""
    hh, ww = mask.shape
    seen = _np.zeros_like(mask, dtype=bool)
    best = []
    for y in range(hh):
        row = mask[y]
        for x in range(ww):
            if not row[x] or seen[y, x]:
                continue
            stack = [(y, x)]
            seen[y, x] = True
            pixels = []
            while stack:
                cy, cx = stack.pop()
                pixels.append((cy, cx))
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < hh and 0 <= nx < ww and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            if len(pixels) > len(best):
                best = pixels
    out = _np.zeros_like(mask, dtype=bool)
    if best:
        ys, xs = zip(*best)
        out[_np.array(ys), _np.array(xs)] = True
    return out


def _print_largest_component(mask):
    """返回最大 4 邻接连通块掩码（用于分离满版印刷纸面与边缘彩色条纹）。"""
    from collections import deque
    hh, ww = mask.shape
    seen = _np.zeros_like(mask, dtype=bool)
    best = None
    best_area = 0
    ys, xs = _np.where(mask)
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if seen[y0, x0]:
            continue
        q = deque([(y0, x0)])
        seen[y0, x0] = True
        pixels = []
        while q:
            cy, cx = q.popleft()
            pixels.append((cy, cx))
            if cy > 0 and mask[cy - 1, cx] and not seen[cy - 1, cx]:
                seen[cy - 1, cx] = True
                q.append((cy - 1, cx))
            if cy + 1 < hh and mask[cy + 1, cx] and not seen[cy + 1, cx]:
                seen[cy + 1, cx] = True
                q.append((cy + 1, cx))
            if cx > 0 and mask[cy, cx - 1] and not seen[cy, cx - 1]:
                seen[cy, cx - 1] = True
                q.append((cy, cx - 1))
            if cx + 1 < ww and mask[cy, cx + 1] and not seen[cy, cx + 1]:
                seen[cy, cx + 1] = True
                q.append((cy, cx + 1))
        if len(pixels) > best_area:
            best_area = len(pixels)
            best = pixels
    out = _np.zeros_like(mask, dtype=bool)
    if best:
        py, px = zip(*best)
        out[_np.array(py), _np.array(px)] = True
    return out, best_area


def _rotate_canvas_fill(image: QImage, angle_qt: float, fill) -> QImage:
    """按指定角度旋转并扩大画布，空角用 fill 填充（Qt 正角度为顺时针）。"""
    w, h = image.width(), image.height()
    mapped = QTransform().rotate(angle_qt).mapRect(QRectF(0, 0, w, h))
    cw = max(1, int(math.ceil(mapped.width())))
    ch = max(1, int(math.ceil(mapped.height())))
    canvas = QImage(cw, ch, QImage.Format_RGB32)
    canvas.fill(QColor(int(fill[0]), int(fill[1]), int(fill[2])))
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.translate(-mapped.left(), -mapped.top())
        painter.translate(w / 2.0, h / 2.0)
        painter.rotate(angle_qt)
        painter.translate(-w / 2.0, -h / 2.0)
        painter.drawImage(0, 0, image)
    finally:
        painter.end()
    return canvas


def _estimate_print_tilt_ccw(image: QImage) -> Optional[float]:
    """用彩色墨迹投影锐度估计印刷边线的逆时针拉直角度（度）。"""
    if _np is None:
        return None
    from PIL import Image as PILImage
    small = image.scaled(700, 700, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    ink = (sat > 0.28) & (lum > 85) & (lum < 248)
    mask = PILImage.fromarray((ink.astype(_np.uint8) * 255))
    best_score, best_angle = -1.0, 0.0
    scores = {}
    for i in range(-60, 61):
        angle = i * 0.1
        rotated = mask.rotate(angle, resample=PILImage.Resampling.BILINEAR, expand=True)
        ra = _np.asarray(rotated, dtype=_np.float32)
        cols = ra.mean(axis=0)
        rows = ra.mean(axis=1)
        score = float(((cols[:-2] - cols[2:]) ** 2).mean()
                      + ((rows[:-2] - rows[2:]) ** 2).mean())
        scores[round(angle, 1)] = score
        if score > best_score:
            best_score, best_angle = score, angle
    y0 = scores.get(round(best_angle - 0.1, 1), best_score)
    y2 = scores.get(round(best_angle + 0.1, 1), best_score)
    den = y0 - 2.0 * best_score + y2
    delta = 0.5 * (y0 - y2) / den if abs(den) > 1e-9 else 0.0
    delta = max(-0.1, min(0.1, delta))
    return round(best_angle + delta * 0.1, 3)


def _print_skin_quarter_turn(image: QImage) -> Optional[int]:
    """按人物肤色重心判断满版印刷稿的 90° 朝向；置信不足返回 None。"""
    if _np is None:
        return None
    from PIL import Image as PILImage
    small = image.scaled(240, 240, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    base = PILImage.fromarray(_rgb_array(small).astype(_np.uint8))
    candidates = []
    for cw in (0, 90, 180, 270):
        arr = _np.asarray(base.rotate(-cw, expand=True)).astype(_np.float32)
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        lum = arr.mean(axis=2)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        skin = ((r > 175) & (g > 120) & (b > 100) & (r - g > 20) & (r - b > 28)
                & (r - g < 95) & (sat > 0.10) & (sat < 0.42) & (lum > 130))
        frac = float(skin.mean())
        if frac < 0.015:
            continue
        ys, xs = _np.where(skin)
        hh, ww = skin.shape
        score = (0.5 - float(ys.mean()) / max(1, hh)) - 0.35 * abs(
            float(xs.mean()) / max(1, ww) - 0.5)
        candidates.append((score, cw))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    best = candidates[0]
    second = candidates[1][0] if len(candidates) > 1 else -1.0
    if best[0] > 0.035 and best[0] - second > 0.02:
        return int(best[1])
    return None


def _rectify_full_print_paper(image: QImage):
    """满版印刷海报/纸稿：肤色定朝向、墨迹投影拉直、最大连通纸面去灰底后按印刷边界裁切。"""
    if _np is None:
        return None
    cw = _print_skin_quarter_turn(image)
    if cw is None:
        return None
    up = _rotate_quarter_turn(image, cw)
    tilt = _estimate_print_tilt_ccw(up)
    if tilt is None or abs(tilt) > 4.0:
        return None
    # 纸色取转正后高亮低饱和像素中位数
    probe = up.scaled(400, 400, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    pa = _rgb_array(probe).astype(_np.float32)
    pl = pa.mean(axis=2)
    pmx = pa.max(axis=2)
    pmn = pa.min(axis=2)
    psat = (pmx - pmn) / _np.maximum(pmx, 1.0)
    bright = pa[(pl > 205) & (psat < 0.12)]
    if len(bright) < 50:
        return None
    fill = tuple(int(v) for v in _np.median(bright, axis=0))
    # 品红底旋转掩码，分离纸面+墨迹与边缘彩色扫描条纹
    marked = _rotate_canvas_fill(up, -tilt, (255, 0, 255))
    mw, mh = marked.width(), marked.height()
    sw = 1000
    sh = max(2, int(round(mh * sw / max(1, mw))))
    preview = marked.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(preview).astype(_np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    marker = (r > 170) & (b > 170) & (g < 110) & (r - g > 80) & (b - g > 80)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    minc = arr.min(axis=2)
    white = (~marker) & (minc > 202) & (sat < 0.14)
    ink = (~marker) & (sat > 0.28) & (lum > 85) & (lum < 248)
    comp, area = _print_largest_component(white | ink)
    if area < 0.25 * sw * sh:
        return None
    ys, xs = _np.where(comp)
    x0c, x1c = int(xs.min()), int(xs.max())
    y0c, y1c = int(ys.min()), int(ys.max())
    if (x1c - x0c + 1) < sw * 0.55 or (y1c - y0c + 1) < sh * 0.55:
        return None
    sub = ink[y0c:y1c + 1, x0c:x1c + 1]
    col_frac = sub.mean(axis=0)
    row_frac = sub.mean(axis=1)
    ci = _np.where(col_frac > 0.008)[0]
    ri = _np.where(row_frac > 0.008)[0]
    if len(ci) < 4 or len(ri) < 4:
        return None
    bx0 = x0c + int(ci.min())
    bx1 = x0c + int(ci.max()) + 1
    by0 = y0c + int(ri.min())
    by1 = y0c + int(ri.max()) + 1
    sx, sy = mw / float(sw), mh / float(sh)
    box = (int(math.floor(bx0 * sx)), int(math.floor(by0 * sy)),
           int(math.ceil(bx1 * sx)), int(math.ceil(by1 * sy)))
    box = clamp_crop(CropRect(box[1], box[3], box[0], box[2]), mw, mh)
    if box.width < mw * 0.5 or box.height < mh * 0.5:
        return None
    final_rot = _rotate_canvas_fill(up, -tilt, fill)
    result = final_rot.copy(QRect(box.left, box.top, box.width, box.height))
    if result.width() < 64 or result.height() < 64:
        return None
    return result, box, (cw, tilt, fill)


def _adaptive_product_crop(rotated: QImage, box: CropRect) -> CropRect:
    """矩形印刷品按实际边线裁切：只去掉中性灰阴影边，贴边印刷保留不内缩。"""
    try:
        raw = rotated.copy(QRect(box.left, box.top, box.width, box.height))
        w, h = raw.width(), raw.height()
        arr = _rgb_array(raw).astype(_np.float32)
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        lum = arr.mean(axis=2)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        neutral = (sat < 0.10) & (lum < 190)
        ink = sat > 0.16
        max_trim = max(4, int(round(min(w, h) * 0.035)))
        cy0, cy1 = int(h * 0.15), int(h * 0.85)
        cx0, cx1 = int(w * 0.15), int(w * 0.85)

        def side_trim(profiles):
            last = -1
            for i in range(min(max_trim, len(profiles))):
                if profiles[i] > 0.10:
                    last = i
            return min(max_trim, last + 3) if last >= 0 else 0

        left_frac = neutral[cy0:cy1, :max_trim].mean(axis=0)
        right_frac = neutral[cy0:cy1, w - max_trim:][:, ::-1].mean(axis=0)
        top_frac = neutral[:max_trim, cx0:cx1].mean(axis=1)
        bottom_frac = neutral[h - max_trim:, cx0:cx1][::-1].mean(axis=1)
        tl = side_trim(left_frac)
        tr = side_trim(right_frac)
        tt = side_trim(top_frac)
        tb = side_trim(bottom_frac)
        if w - tl - tr < 32 or h - tt - tb < 32:
            tl = tr = tt = tb = 0
        core_arr = ink[tt:h - tb, tl:w - tr]
        ch, cw = core_arr.shape[:2]
        band = max(3, min(int(round(min(ch, cw) * 0.018)), 90))
        if ch >= band * 2 and cw >= band * 2:
            sides = (
                float(core_arr[:band].mean(axis=1).max()) if band else 0.0,
                float(core_arr[-band:].mean(axis=1).max()) if band else 0.0,
                float(core_arr[:, :band].mean(axis=0).max()) if band else 0.0,
                float(core_arr[:, -band:].mean(axis=0).max()) if band else 0.0,
            )
            printed_edges = sum(1 for v in sides if v > 0.05)
            inset = max(2, int(round(min(cw, ch) * 0.002))) if printed_edges >= 3 else max(
                int(round(box.width * _PRODUCT_INSET_RATIO)),
                int(round(box.height * _PRODUCT_INSET_RATIO)))
        else:
            inset = max(int(round(box.width * _PRODUCT_INSET_RATIO)),
                        int(round(box.height * _PRODUCT_INSET_RATIO)))
        return CropRect(box.top + tt + inset, box.bottom - tb - inset,
                        box.left + tl + inset, box.right - tr - inset)
    except Exception:
        inset_x = max(0, int(round(box.width * _PRODUCT_INSET_RATIO)))
        inset_y = max(0, int(round(box.height * _PRODUCT_INSET_RATIO)))
        return CropRect(box.top + inset_y, box.bottom - inset_y,
                        box.left + inset_x, box.right - inset_x)


def _circle_focus_box_core(work: QImage) -> Optional[CropRect]:
    """检查是否为圆形商品（深色/彩色主体、四角留空），返回相对工作图的圆形框。"""
    if _np is None:
        return None
    w, h = work.width(), work.height()
    scale = min(1.0, 400 / max(1, w))
    sw, sh = max(2, int(w * scale)), max(2, int(h * scale))
    small = work.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    r = arr[:, :, 0]
    b = arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    lum = arr.mean(axis=2)
    # 徽章本体的深色/米色/金色图案：外圈透明塑料袋与浅灰阴影更亮更灰；米色/金色彩格也属本体
    mask = ((lum < 120) | ((r - b > 18) & (sat > 0.16))) & (lum < 235)
    mask = _largest_mask_component(mask)
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return None
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    aspect = bw / max(1, bh)
    fill = len(xs) / max(1, bw * bh)
    # 圆形本体填充率约 π/4≈0.78；方形贴纸上的零散图案填充率低，不能判成圆形
    if not (0.90 <= aspect <= 1.10 and fill >= 0.60
            and bw >= sw * 0.30 and bh >= sh * 0.30):
        return None
    # 四角检查：圆形商品的外接矩形四角应基本为空；方形卡片四角有内容，不能判成圆形
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()) + 1, int(xs.min()), int(xs.max()) + 1
    cw, ch = max(1, int(bw * 0.14)), max(1, int(bh * 0.14))
    corners = (mask[y0:y0 + ch, x0:x0 + cw].mean() + mask[y0:y0 + ch, x1 - cw:x1].mean()
               + mask[y1 - ch:y1, x0:x0 + cw].mean() + mask[y1 - ch:y1, x1 - cw:x1].mean()) / 4
    if corners > 0.12:
        return None
    # 圆形本体拟合圆外接框（对底部袋边等凸出杂点稳健），取拟合圆而非掩码外框
    bx0, by0, bx1, by1 = float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1)
    pts = []
    for yi in range(int(ys.min()), int(ys.max()) + 1):
        row = mask[yi]
        if row.any():
            ix = _np.flatnonzero(row)
            pts.append((float(ix[0]), float(yi)))
            pts.append((float(ix[-1]), float(yi)))
    if len(pts) >= 8:
        pts = _np.array(pts, dtype=float)
        keep = _np.ones(len(pts), dtype=bool)
        ca = cb = cr = None
        for _ in range(3):
            q = pts[keep]
            if len(q) < 8:
                break
            mat = _np.column_stack([2 * q[:, 0], 2 * q[:, 1], _np.ones(len(q))])
            rhs = q[:, 0] ** 2 + q[:, 1] ** 2
            sol, *_ = _np.linalg.lstsq(mat, rhs, rcond=None)
            ca, cb = float(sol[0]), float(sol[1])
            cr = math.sqrt(max(0.0, float(sol[2]) + ca * ca + cb * cb))
            dist = _np.sqrt((pts[:, 0] - ca) ** 2 + (pts[:, 1] - cb) ** 2)
            res = _np.abs(dist - cr)
            thr = max(1.5, float(_np.median(res)) * 2.5)
            nk = res <= thr
            if int(nk.sum()) == int(keep.sum()):
                break
            keep = nk
        if (ca is not None and cr is not None
                and min(bw, bh) * 0.35 <= 2 * cr <= max(bw, bh) * 1.25):
            bx0, by0, bx1, by1 = ca - cr, cb - cr, ca + cr, cb + cr
    pad = max(1, int(round(max(bw, bh) * 0.004)))
    x0 = max(0, int(round((bx0 - pad) / scale)))
    y0 = max(0, int(round((by0 - pad) / scale)))
    x1 = min(w, int(round((bx1 + pad) / scale)))
    y1 = min(h, int(round((by1 + pad) / scale)))
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        return None
    return CropRect(y0, y1, x0, x1)


def _bright_bg_circle_box(work: QImage) -> Optional[CropRect]:
    """白底上银色/浅灰外圈圆形商品：按与纸面背景的颜色差拟合完整外圆，避免只框到深色内芯。"""
    if _np is None:
        return None
    w, h = work.width(), work.height()
    if w <= 0 or h <= 0:
        return None
    scale = min(1.0, 400.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    arr = _rgb_array(work.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)).astype(_np.float32)
    if arr.size == 0:
        return None
    border = _np.concatenate([arr[0], arr[-1], arr[:, 0], arr[:, -1]], axis=0)
    bg = _np.median(border, axis=0)
    bg_mx, bg_mn = float(bg.max()), float(bg.min())
    if bg_mx < 200.0 or (bg_mx - bg_mn) / max(bg_mx, 1.0) > 0.12:
        return None
    diff = _np.linalg.norm(arr - bg[None, None, :], axis=2)
    mask = _largest_mask_component(diff > 55.0)
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return None
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    if bw < sw * 0.35 or bh < sh * 0.35:
        return None
    aspect = bw / max(1.0, float(bh))
    fill = len(xs) / max(1.0, float(bw * bh))
    if not (0.90 <= aspect <= 1.10 and 0.58 <= fill <= 0.86):
        return None
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()) + 1, int(xs.min()), int(xs.max()) + 1
    cw, ch = max(1, int(bw * 0.14)), max(1, int(bh * 0.14))
    corners = (mask[y0:y0 + ch, x0:x0 + cw].mean() + mask[y0:y0 + ch, x1 - cw:x1].mean()
               + mask[y1 - ch:y1, x0:x0 + cw].mean() + mask[y1 - ch:y1, x1 - cw:x1].mean()) / 4.0
    if corners > 0.12:
        return None
    pts = []
    for yi in range(y0, y1):
        row = mask[yi]
        if row.any():
            ix = _np.flatnonzero(row)
            pts.append((float(ix[0]), float(yi)))
            pts.append((float(ix[-1]), float(yi)))
    if len(pts) < 8:
        return None
    pts = _np.array(pts, dtype=float)
    keep = _np.ones(len(pts), dtype=bool)
    ca = cb = cr = None
    for _ in range(4):
        q = pts[keep]
        if len(q) < 8:
            break
        mat = _np.column_stack([2 * q[:, 0], 2 * q[:, 1], _np.ones(len(q))])
        rhs = q[:, 0] ** 2 + q[:, 1] ** 2
        sol, *_ = _np.linalg.lstsq(mat, rhs, rcond=None)
        ca, cb = float(sol[0]), float(sol[1])
        cr = math.sqrt(max(0.0, float(sol[2]) + ca * ca + cb * cb))
        dist = _np.sqrt((pts[:, 0] - ca) ** 2 + (pts[:, 1] - cb) ** 2)
        res = _np.abs(dist - cr)
        thr = max(1.2, float(_np.median(res)) * 2.2)
        nk = res <= thr
        if int(nk.sum()) == int(keep.sum()):
            break
        keep = nk
    if ca is None or cr is None:
        return None
    if not (min(bw, bh) * 0.35 <= 2 * cr <= max(bw, bh) * 1.2):
        return None
    inv = 1.0 / max(scale, 1e-6)
    px, py, pr = ca * inv, cb * inv, (cr + 0.5) * inv
    fx0 = max(0, int(round(px - pr)))
    fy0 = max(0, int(round(py - pr)))
    fx1 = min(w, int(round(px + pr)))
    fy1 = min(h, int(round(py + pr)))
    if fx1 - fx0 < 32 or fy1 - fy0 < 32:
        return None
    return CropRect(fy0, fy1, fx0, fx1)


def _circle_focus_box(work: QImage) -> Optional[CropRect]:
    box = _circle_focus_box_core(work)
    if box is None:
        return None
    outer = _bright_bg_circle_box(work)
    if outer is not None and min(box.width, box.height) < min(outer.width, outer.height) * 0.80:
        return outer
    return box


def _disk_focus_box(work: QImage) -> Optional[CropRect]:
    """白底上的圆形光盘/圆片：按与白底的颜色差提取外轮廓并拟合圆，返回圆外接框。"""
    if _np is None:
        return None
    arr, scale = _edge_small_array(work)
    hh, ww = arr.shape[:2]
    if hh < 20 or ww < 20:
        return None
    border = _np.concatenate([arr[0], arr[-1], arr[:, 0], arr[:, -1]], axis=0)
    bg = _np.median(border, axis=0)
    bg_mx, bg_mn = float(bg.max()), float(bg.min())
    if bg_mx < 200.0 or (bg_mx - bg_mn) / max(bg_mx, 1.0) > 0.12:
        return None
    diff = _np.linalg.norm(arr - bg[None, None, :], axis=2)
    mask = _largest_mask_component(diff > 18.0)
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return None
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    if bw < ww * 0.25 or bh < hh * 0.25:
        return None
    aspect = bw / max(1.0, float(bh))
    fill = len(xs) / max(1.0, float(bw * bh))
    # 圆形盘片填充率约 π/4；方形/圆角卡片填充率接近 1，异形贴纸填充率过低
    if not (0.90 <= aspect <= 1.10 and 0.65 <= fill <= 0.86):
        return None
    y0, y1, x0, x1 = int(ys.min()), int(ys.max()) + 1, int(xs.min()), int(xs.max()) + 1
    cw, ch = max(1, int(bw * 0.14)), max(1, int(bh * 0.14))
    corners = (mask[y0:y0 + ch, x0:x0 + cw].mean() + mask[y0:y0 + ch, x1 - cw:x1].mean()
               + mask[y1 - ch:y1, x0:x0 + cw].mean() + mask[y1 - ch:y1, x1 - cw:x1].mean()) / 4.0
    if corners > 0.12:
        return None
    pts = []
    for yi in range(y0, y1):
        row = mask[yi]
        if row.any():
            ix = _np.flatnonzero(row)
            pts.append((float(ix[0]), float(yi)))
            pts.append((float(ix[-1]), float(yi)))
    if len(pts) < 8:
        return None
    pts = _np.array(pts, dtype=float)
    keep = _np.ones(len(pts), dtype=bool)
    ca = cb = cr = None
    for _ in range(4):
        q = pts[keep]
        if len(q) < 8:
            break
        mat = _np.column_stack([2 * q[:, 0], 2 * q[:, 1], _np.ones(len(q))])
        rhs = q[:, 0] ** 2 + q[:, 1] ** 2
        sol, *_ = _np.linalg.lstsq(mat, rhs, rcond=None)
        ca, cb = float(sol[0]), float(sol[1])
        cr = math.sqrt(max(0.0, float(sol[2]) + ca * ca + cb * cb))
        dist = _np.sqrt((pts[:, 0] - ca) ** 2 + (pts[:, 1] - cb) ** 2)
        res = _np.abs(dist - cr)
        thr = max(1.2, float(_np.median(res)) * 2.2)
        nk = res <= thr
        if int(nk.sum()) == int(keep.sum()):
            break
        keep = nk
    if ca is None or cr is None:
        return None
    if not (min(bw, bh) * 0.35 <= 2 * cr <= max(bw, bh) * 1.15):
        return None
    inv = 1.0 / max(scale, 1e-6)
    px = ca * inv
    py = cb * inv
    pr = (cr + 0.5) * inv
    fx0 = max(0, int(round(px - pr)))
    fy0 = max(0, int(round(py - pr)))
    fx1 = min(work.width(), int(round(px + pr)))
    fy1 = min(work.height(), int(round(py + pr)))
    if fx1 - fx0 < 32 or fy1 - fy0 < 32:
        return None
    return CropRect(fy0, fy1, fx0, fx1)


def _estimate_corner_radii(work: QImage, legacy: bool = False):
    """用卡片前景掩码沿四角对角线分别测圆角半径，返回 [左上, 右上, 右下, 左下]（原图像素）。

    四角精确角点像素均为前景时说明画面满幅直角（无弯角），返回 0 供调用方跳过圆角裁切；
    仅测不准的个别角用其余角的中位数兜底，不把单个圆角测值套到所有角。
    legacy=True 时沿用历史校准系数（0.82）与中位数单值，保证既有普通背景样本结果不变。
    """
    if _np is None:
        return None
    w, h = work.width(), work.height()
    arr, scale = _edge_small_array(work)
    mask, step = _foreground_mask_small(arr)
    hh, ww = mask.shape
    max_t = int(min(ww, hh) * 0.16)
    if max_t < 8:
        return None
    radii = []
    est = []
    occupied = 0
    exact_filled = 0
    for sx, sy in ((1, 1), (-1, 1), (-1, -1), (1, -1)):
        cx = 0 if sx > 0 else ww - 1
        cy = 0 if sy > 0 else hh - 1
        if mask[cy, cx]:
            exact_filled += 1
        # 角点附近已是前景（直角卡片/阴影或裁切偏移）的角不参与圆角估计
        if any(mask[cy + sy * t, cx + sx * t] for t in range(1, 5)):
            occupied += 1
            radii.append(None)
            continue
        t0 = None
        for t in range(4, max_t - 2):
            if (mask[cy + sy * t, cx + sx * t]
                    and mask[cy + sy * (t + 1), cx + sx * (t + 1)]
                    and mask[cy + sy * (t + 2), cx + sx * (t + 2)]):
                t0 = t
                break
        if t0 is not None:
            calibration = 0.82 if legacy else 1.03
            value = t0 * step / 0.2929 / scale * calibration
            est.append(value)
            radii.append(value)
        else:
            radii.append(None)
    # 只有四角精确角点都是前景（整幅满版画面/无圆角矩形）才判直角；
    # 仅靠近角点有前景但角点像素为空（方形布垫/卡片圆角）仍按圆角或跳过处理。
    if occupied == 4 and exact_filled == 4 and not est:
        return 0
    if len(est) < 2:
        return None
    if legacy:
        radius = int(round(float(_np.median(est))))
        if radius < min(w, h) * 0.01:
            return None
        return [radius, radius, radius, radius]
    fallback = float(_np.median(est))
    if fallback < min(w, h) * 0.01:
        return None
    limit = int(min(w, h) * 0.15)
    return [min(limit, max(2, int(round(fallback if value is None else value))))
            for value in radii]


def _mask_rectangular(work: QImage) -> bool:
    """最大前景区域外接框四角占满且四边内缩 → 矩形直角轮廓（白边可属卡片自身），不做圆角裁切。"""
    if _np is None:
        return False
    arr, _scale = _edge_small_array(work)
    hh, ww = arr.shape[:2]
    step = 2 if max(hh, ww) > 480 else 1
    if step > 1:
        arr = arr[::step, ::step]
        hh, ww = arr.shape[:2]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    lum = arr.mean(axis=2)
    mat_like = (b - r > 35) & (g - r > 25) & (sat > 0.30)
    band = max(1, min(hh, ww) // 50)
    for paper_like in ((mx > 232) & (sat < 0.07),
                       (mx > 205) & (sat < 0.17) & (lum > 190)):
        # 从画幅外圈窄带（而非仅最外一行）开始洪泛纸面：边缘抗锯齿轻微偏色时不至于让整圈白边被当空洞
        seen = _np.zeros_like(paper_like, dtype=bool)
        stack = []
        yy, xx = _np.where(paper_like)
        for y, x in zip(yy.tolist(), xx.tolist()):
            if y < band or y >= hh - band or x < band or x >= ww - band:
                if not seen[y, x]:
                    seen[y, x] = True
                    stack.append((y, x))
        while stack:
            cy, cx = stack.pop()
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < hh and 0 <= nx < ww and paper_like[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        fg = ~(mat_like | paper_like) | (paper_like & ~seen)
        fg = _largest_mask_component(fg)
        ys, xs = _np.where(fg)
        if len(xs) < 200:
            continue
        x0, x1 = int(xs.min()), int(xs.max())
        y0, y1 = int(ys.min()), int(ys.max())
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bw < ww * 0.30 or bh < hh * 0.30:
            continue
        if x0 <= 2 or y0 <= 2 or x1 >= ww - 3 or y1 >= hh - 3:
            continue
        rad = max(1, min(3, int(round(min(bw, bh) * 0.015))))
        occupied = 0
        for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1),
                               (x1, y1, -1, -1), (x0, y1, 1, -1)):
            rx = _np.clip(_np.array([cx + sx * t for t in range(rad + 1)]), 0, ww - 1)
            ry = _np.clip(_np.array([cy + sy * t for t in range(rad + 1)]), 0, hh - 1)
            if float(fg[_np.ix_(ry, rx)].mean()) >= 0.25:
                occupied += 1
        if occupied >= 3:
            return True
    return False


def _foreground_mask_small(arr):
    """分析尺度前景掩码：白纸/蓝垫背景为 False，物体为 True（内部空洞已填充、仅保留最大块）。

    裁片四边含蓝垫时（垫上放置的扫描件），白纸本身也是物体（如垫上的白卡/白纸），
    只把蓝垫当背景。大图按 2 倍步长降采样计算，返回 (mask, step)。
    """
    hh, ww = arr.shape[:2]
    step = 2 if max(hh, ww) > 480 else 1
    if step > 1:
        arr = arr[::step, ::step]
        hh, ww = arr.shape[:2]
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    mat_like = (b - r > 35) & (g - r > 25) & (sat > 0.30)
    paper_like = (mx > 232) & (sat < 0.07)
    border_mat = _np.concatenate([mat_like[0], mat_like[-1], mat_like[:, 0], mat_like[:, -1]])
    border_paper = _np.concatenate([paper_like[0], paper_like[-1], paper_like[:, 0], paper_like[:, -1]])
    mat_border_frac = float(border_mat.mean())
    paper_border_frac = float(border_paper.mean())
    # 只有当画幅边缘确实以蓝垫为主时才按蓝垫背景处理；白底上蓝色商品贴边
    # （如圆形 CD 的青色边缘）也会在边缘出现少量蓝像素，不能据此整幅按蓝垫反选。
    if mat_border_frac >= 0.05 and mat_border_frac >= paper_border_frac:
        fg = ~mat_like
    else:
        # 蓝垫与白底混用时只排除从画幅边界连通的蓝垫面：白底上蓝色商品/盘面
        # 内部同色区域不与边界连通，应保留在前景里，不能被全局 mat_like 挖空。
        mat_bg = _np.zeros_like(mat_like, dtype=bool)
        if bool(mat_like.any()):
            stack = []
            for x in range(ww):
                for y in (0, hh - 1):
                    if mat_like[y, x] and not mat_bg[y, x]:
                        mat_bg[y, x] = True
                        stack.append((y, x))
            for y in range(hh):
                for x in (0, ww - 1):
                    if mat_like[y, x] and not mat_bg[y, x]:
                        mat_bg[y, x] = True
                        stack.append((y, x))
            while stack:
                cy, cx = stack.pop()
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < hh and 0 <= nx < ww and mat_like[ny, nx] and not mat_bg[ny, nx]:
                        mat_bg[ny, nx] = True
                        stack.append((ny, nx))
        fg = ~(paper_like | mat_bg)
        # 从画幅外圈窄带（而非仅最外一行/列）开始洪泛纸面：扫描仪黑边/暗边残条可能贴边成框，
        # 只取最外一行种子会被整圈暗边挡住，把整片白纸误当前景；暗边残条是独立细块，
        # 后面只保留最大连通域时自然剔除，不再按整列均值忽略（会误吞贴着画幅边缘的深色商品）
        band = max(1, int(round(min(hh, ww) * 0.03)))
        seeds = _np.zeros_like(paper_like, dtype=bool)
        seeds[:band] = paper_like[:band]
        seeds[hh - band:] |= paper_like[hh - band:]
        seeds[:, :band] |= paper_like[:, :band]
        seeds[:, ww - band:] |= paper_like[:, ww - band:]
        # 与边界连通的纸面是背景；被物体/蓝垫隔开的纸面（物体内的白边/白图案）算前景
        seen = _np.zeros_like(paper_like, dtype=bool)
        stack = []
        ys, xs = _np.where(seeds)
        for y, x in zip(ys.tolist(), xs.tolist()):
            seen[y, x] = True
            stack.append((y, x))
        while stack:
            cy, cx = stack.pop()
            for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                if 0 <= ny < hh and 0 <= nx < ww and paper_like[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        fg |= paper_like & ~seen
    # 填洞：从边界对背景洪泛，未到达的背景即内部空洞
    bg = ~fg
    reach = _np.zeros_like(bg, dtype=bool)
    stack = []
    for x in range(ww):
        for y in (0, hh - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    for y in range(hh):
        for x in (0, ww - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < hh and 0 <= nx < ww and bg[ny, nx] and not reach[ny, nx]:
                reach[ny, nx] = True
                stack.append((ny, nx))
    mask = fg | (bg & ~reach)
    # 只保留最大连通域，去掉零星噪点
    seen2 = _np.zeros_like(mask, dtype=bool)
    best = None
    best_area = 0
    for y in range(hh):
        for x in range(ww):
            if not mask[y, x] or seen2[y, x]:
                continue
            queue = [(y, x)]
            seen2[y, x] = True
            pixels = []
            while queue:
                cy, cx = queue.pop()
                pixels.append((cy, cx))
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < hh and 0 <= nx < ww and mask[ny, nx] and not seen2[ny, nx]:
                        seen2[ny, nx] = True
                        queue.append((ny, nx))
            if len(pixels) > best_area:
                best_area = len(pixels)
                best = pixels
    out = _np.zeros_like(mask, dtype=bool)
    if best:
        ys, xs = zip(*best)
        out[_np.array(ys), _np.array(xs)] = True
    return out, step


def _contour_shape(work: QImage):
    """异形检测：前景掩码明显不是圆角矩形（椭圆花边、波浪边等）时返回 (("contour",), 聚焦框)。"""
    if _np is None:
        return None, None
    arr, scale = _edge_small_array(work)
    mask, step = _foreground_mask_small(arr)
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return None, None
    hh, ww = mask.shape
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    # 掩码要占裁片足够大面积，避免把卡片内部一小块图案当成轮廓
    if bw < ww * 0.30 or bh < hh * 0.30 or len(xs) < ww * hh * 0.15:
        return None, None
    fill = len(xs) / float(max(1, bw * bh))
    # 矩形照片/卡片填充率 ≥ 0.95；椭圆花边/波浪边等异形明显更低（实测 0.37~0.80）
    if fill >= 0.90:
        return None, None
    # 四角空心率：异形四角基本是背景（≤0.42），带白边的矩形照片/卡片四角仍有内容（≥0.6）
    cw = max(1, int(bw * 0.18))
    ch = max(1, int(bh * 0.18))
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    corners = (mask[y0:y0 + ch, x0:x0 + cw].mean() + mask[y0:y0 + ch, x1 - cw:x1].mean()
               + mask[y1 - ch:y1, x0:x0 + cw].mean() + mask[y1 - ch:y1, x1 - cw:x1].mean()) / 4.0
    if corners >= 0.50:
        return None, None
    # 聚焦框：按轮廓外接框收紧，去掉四周大片透明留白
    inv = step / scale
    pad = max(2, int(round(max(bw, bh) * 0.012)))
    fx0 = max(0, int(round((xs.min() - pad) * inv)))
    fy0 = max(0, int(round((ys.min() - pad) * inv)))
    fx1 = min(work.width(), int(round((xs.max() + 1 + pad) * inv)))
    fy1 = min(work.height(), int(round((ys.max() + 1 + pad) * inv)))
    if fx1 - fx0 <= 0 or fy1 - fy0 <= 0:
        return None, None
    return ("contour",), CropRect(fy0, fy1, fx0, fx1)


def _contour_alpha_image(image: QImage) -> Optional[QImage]:
    """按前景轮廓生成与原图同尺寸的 ARGB 蒙版（轮廓内 alpha=255，外=0，边缘平滑）。

    粗掩码只用于定位轮廓带；带内的透明度按原分辨率像素判定：亮而低饱和的纸面/白边
    判为透明，暗或彩色像素保持实心，避免粗掩码放大后的台阶状白边残留。
    """
    if _np is None:
        return None
    arr, scale = _edge_small_array(image)
    mask, step = _foreground_mask_small(arr)
    hh, ww = mask.shape
    rgba = _np.zeros((hh, ww, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = _np.where(mask, 255, 0).astype(_np.uint8)
    small = QImage(rgba.data, ww, hh, ww * 4, QImage.Format_RGBA8888).copy()
    w, h = image.width(), image.height()
    guide_img = small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    guide_img = guide_img.convertToFormat(QImage.Format_RGBA8888)
    gstride = guide_img.bytesPerLine()
    gbuf = _np.frombuffer(guide_img.constBits(), dtype=_np.uint8, count=gstride * h)
    guide = gbuf.reshape(h, gstride)[:, :w * 4].reshape(h, w, 4)[:, :, 3]
    guide = guide.astype(_np.int16)
    # 轮廓带：粗掩码边界两侧各约 1 个分析格，覆盖粗掩码放大后的过覆盖/欠覆盖区
    p = _np.pad(mask, 1, constant_values=False)
    dil = mask | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    ero = mask & p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:]
    near = dil & ~ero
    nrgba = _np.zeros((hh, ww, 4), dtype=_np.uint8)
    nrgba[:, :, :3] = 255
    nrgba[:, :, 3] = near.astype(_np.uint8) * 255
    near_img = QImage(nrgba.data, ww, hh, ww * 4, QImage.Format_RGBA8888).copy()
    near_img = near_img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.FastTransformation)
    near_img = near_img.convertToFormat(QImage.Format_RGBA8888)
    nstride = near_img.bytesPerLine()
    nbuf = _np.frombuffer(near_img.constBits(), dtype=_np.uint8, count=nstride * h)
    band = nbuf.reshape(h, nstride)[:, :w * 4].reshape(h, w, 4)[:, :, 3] > 0
    if band.any():
        full = image.convertToFormat(QImage.Format_RGBA8888)
        fstride = full.bytesPerLine()
        fbuf = _np.frombuffer(full.constBits(), dtype=_np.uint8, count=fstride * h)
        pix = fbuf.reshape(h, fstride)[:, :w * 4].reshape(h, w, 4)[:, :, :3]
        sub = pix[band].astype(_np.int16)
        mn = sub.min(axis=1).astype(_np.float32)
        mx = sub.max(axis=1).astype(_np.float32)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        white = _np.clip((mn - 140.0) / 70.0, 0.0, 1.0)
        neutral = _np.clip((0.16 - sat) / 0.08, 0.0, 1.0)
        guide[band] = _np.round(255.0 * (1.0 - white * neutral)).astype(_np.int16)
    out = _np.zeros((h, w, 4), dtype=_np.uint8)
    out[:, :, :3] = 255
    out[:, :, 3] = guide.astype(_np.uint8)
    return QImage(out.data, w, h, w * 4, QImage.Format_RGBA8888).copy()


def _thin_edge_trim(work: QImage):
    """全分辨率检测四边极窄的蓝/青垫板或边缘过渡残条（1~8px），返回 (left, top, right, bottom)。

    仅当残条外侧蓝色像素占比高、且紧邻内侧是亮中性纸面时裁掉，避免切到蓝色卡片本体或深色画面。
    """
    if _np is None:
        return 0, 0, 0, 0
    w, h = work.width(), work.height()
    if w < 64 or h < 64:
        return 0, 0, 0, 0
    max_trim = min(24, max(6, int(round(min(w, h) * 0.01))))
    band = max_trim + 4
    band = min(band, w, h)

    def is_blue(arr):
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        # 严格区分青蓝垫板/暗蓝过渡与普通浅灰蓝/冷色卡面，避免误裁冷色调商品边缘
        cyan = (b - r > 35) & (g - r > 80) & (b - g < 70) & (b > 170) & (sat > 0.30)
        teal = (b - r > 40) & (g - r > 45) & (b > 90) & (b < 170) & (g > 60) & (sat > 0.45)
        return cyan | teal

    def bright_neutral(arr):
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        lum = arr.mean(axis=2)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        return (lum > 185) & (sat < 0.16)

    def side_trim(fractions, inner_frac, step):
        k = 0
        while k < max_trim and k < len(fractions) and fractions[k] >= 0.01:
            k += 1
        if k <= 0:
            return 0
        # 紧邻内侧必须是亮中性纸面（过渡混色也算残条）；否则是卡片本体蓝色边缘，不裁
        end = min(len(inner_frac), k + 3 * step, k + 10)
        check = inner_frac[k:end]
        if check.size == 0 or float(check.mean()) < 0.55:
            return 0
        return k

    top = _rgb_array(work.copy(0, 0, w, band)).astype(_np.float32)
    bottom = _rgb_array(work.copy(0, h - band, w, band)).astype(_np.float32)[::-1]
    left = _rgb_array(work.copy(0, 0, band, h)).astype(_np.float32)
    right = _rgb_array(work.copy(w - band, 0, band, h)).astype(_np.float32)[:, ::-1]

    top_b, top_bn = is_blue(top), bright_neutral(top)
    bottom_b, bottom_bn = is_blue(bottom), bright_neutral(bottom)
    left_b, left_bn = is_blue(left), bright_neutral(left)
    right_b, right_bn = is_blue(right), bright_neutral(right)

    et = side_trim(top_b.mean(axis=1), top_bn.mean(axis=1), 1)
    eb = side_trim(bottom_b.mean(axis=1), bottom_bn.mean(axis=1), 1)
    el = side_trim(left_b.mean(axis=0), left_bn.mean(axis=0), 1)
    er = side_trim(right_b.mean(axis=0), right_bn.mean(axis=0), 1)
    return el, et, er, eb


def _mat_trim_box(work: QImage, relaxed_mat: bool = False):
    """检测四边残留的垫边/阴影条并返回 (left, top, width, height)。

    1) 亮青蓝垫板边条（每边最多 2.5%）；
    2) 暗而低饱和、且内侧明显变亮的阴影条（每边最多 3%）。
    """
    w, h = work.width(), work.height()
    if _np is None or w < 8 or h < 8:
        return 0, 0, w, h
    orig_w, orig_h = w, h
    el0, et0, er0, eb0 = _thin_edge_trim(work)
    if el0 or et0 or er0 or eb0:
        work = work.copy(el0, et0, w - el0 - er0, h - et0 - eb0)
        w, h = work.width(), work.height()
    sw = min(400, w)
    sh = max(2, int(round(h * sw / max(1, w))))
    small = work.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    lum = arr.mean(axis=2)
    # 1) 亮青蓝垫板边条（避免把卡片自带的深蓝/蓝色画面当垫边裁掉）；
    # 蓝垫分区裁片的暗色卡边缘常带抗锯齿/压暗的青蓝垫边，按同色系放宽判定
    if relaxed_mat:
        mat = (b - r > 35) & (g - r > 25) & (sat > 0.30)
    else:
        mat = (b - r > 35) & (g - r > 80) & (b - g < 70) & (b > 170) & (sat > 0.30)
    limit_y = max(1, int(sh * 0.025))
    limit_x = max(1, int(sw * 0.025))
    top = 0
    while top < limit_y and float(mat[top].mean()) >= 0.5:
        top += 1
    bottom = 0
    while bottom < limit_y and float(mat[sh - 1 - bottom].mean()) >= 0.5:
        bottom += 1
    left = 0
    while left < limit_x and float(mat[top:sh - bottom, left].mean()) >= 0.5:
        left += 1
    right = 0
    while right < limit_x and float(mat[top:sh - bottom, sw - 1 - right].mean()) >= 0.5:
        right += 1
    mat_trimmed = bool(top or bottom or left or right)
    # 2) 阴影条：暗而低饱和的窄条，内侧亮度明显抬升才算阴影（避免裁到深色卡面）
    x0, x1 = left, sw - right
    y0, y1 = top, sh - bottom
    if x1 - x0 > 20 and y1 - y0 > 20:
        ry0, ry1 = y0 + (y1 - y0) // 10, y1 - (y1 - y0) // 10
        cx0, cx1 = x0 + (x1 - x0) // 10, x1 - (x1 - x0) // 10
        col_lum = lum[ry0:ry1, x0:x1].mean(axis=0)
        col_sat = sat[ry0:ry1, x0:x1].mean(axis=0)
        row_lum = lum[y0:y1, cx0:cx1].mean(axis=1)
        row_sat = sat[y0:y1, cx0:cx1].mean(axis=1)

        def strip_len(vals_lum, vals_sat, limit, reverse=False):
            """从边缘向内量暗低饱和阴影条宽度（小图像素），不是阴影返回 0。

            允许最外侧最多 2 列浅色混合过渡（残边 / 抗锯齿混合），再进入连续暗带；
            要求暗带内侧第一列即明显变亮、且内侧整体亮度大幅抬升，
            避免把深色卡面或卡面内部暗色图案当阴影裁掉。
            """
            if reverse:
                vals_lum = vals_lum[::-1]
                vals_sat = vals_sat[::-1]
            n = len(vals_lum)
            limit = min(limit, n - 6)
            if limit < 2:
                return 0

            def is_dark(i):
                return vals_lum[i] < 125 and vals_sat[i] < 0.22

            lead = 0
            while lead < 2 and lead < limit and not is_dark(lead):
                lv, sv = float(vals_lum[lead]), float(vals_sat[lead])
                if 100 <= lv <= 200 and sv < 0.34:
                    lead += 1
                else:
                    break
            k = lead
            while k < limit and is_dark(k):
                k += 1
            if k - lead < 2 or k >= n - 2:
                return 0
            inner_end = min(n, k + max(3, limit // 2))
            inner = float(vals_lum[k:inner_end].mean())
            strip = float(vals_lum[:k].mean())
            if inner - strip <= 30 or inner <= strip * 1.5:
                return 0
            if float(vals_lum[k]) - strip <= 20:
                return 0
            return k

        def bright_strip_len(vals_lum, vals_sat, limit, reverse=False, max_k=1):
            """外侧薄亮低饱和残条（≤约18px）：内侧明显转入彩色或深色主体才算。

            若亮带宽度超过薄残条上限仍在延续，说明是卡片自身的白色边框，不裁。
            """
            if reverse:
                vals_lum = vals_lum[::-1]
                vals_sat = vals_sat[::-1]
            n = len(vals_lum)
            limit = min(limit, n - 6)
            if limit < 2:
                return 0
            k_lim = max(1, min(limit, int(max_k)))
            k = 0
            while k < k_lim and vals_lum[k] > 150 and vals_sat[k] < 0.16:
                k += 1
            if k >= k_lim and k < n and vals_lum[k] > 150 and vals_sat[k] < 0.16:
                return 0
            if k < 1 or k >= n - 2:
                return 0
            inner_slice = slice(k, min(n, k + max(3, limit // 2)))
            inner_sat = float(vals_sat[inner_slice].mean())
            inner_lum = float(vals_lum[inner_slice].mean())
            strip_lum = float(vals_lum[:k].mean())
            if inner_sat <= 0.28 and inner_lum >= strip_lum - 45:
                return 0
            # 过渡混色列一并裁掉，直到接近主体亮度
            while k < k_lim and k < n - 2 and vals_lum[k] > inner_lum + 20 and vals_sat[k] < 0.30:
                k += 1
            return k

        lx_lim = max(2, int(sw * 0.03))
        ly_lim = max(2, int(sh * 0.03))
        bright_max_k = max(1, int(round(18.0 * sw / max(1, w))))
        left += strip_len(col_lum, col_sat, lx_lim, reverse=False)
        right += strip_len(col_lum, col_sat, lx_lim, reverse=True)
        top += strip_len(row_lum, row_sat, ly_lim, reverse=False)
        bottom += strip_len(row_lum, row_sat, ly_lim, reverse=True)
        left += bright_strip_len(col_lum, col_sat, lx_lim, reverse=False, max_k=bright_max_k)
        right += bright_strip_len(col_lum, col_sat, lx_lim, reverse=True, max_k=bright_max_k)
        top += bright_strip_len(row_lum, row_sat, ly_lim, reverse=False, max_k=bright_max_k)
        bottom += bright_strip_len(row_lum, row_sat, ly_lim, reverse=True, max_k=bright_max_k)
    inv = w / float(sw)
    l = el0 + int(round(left * inv))
    t = et0 + int(round(top * inv))
    rgt = er0 + int(round(right * inv))
    bm = eb0 + int(round(bottom * inv))
    if relaxed_mat and mat_trimmed:
        # 抗锯齿青蓝残留常比整行/整列判定多出 1~2px，统一多收 2px 清掉细描边
        l, t, rgt, bm = l + 2, t + 2, rgt + 2, bm + 2
    if not (l or t or rgt or bm):
        return 0, 0, orig_w, orig_h
    nw, nh = orig_w - l - rgt, orig_h - t - bm
    if nw < 32 or nh < 32:
        return 0, 0, orig_w, orig_h
    return l, t, nw, nh


def _shrink_quad(quad, width, height, left, top, new_w, new_h):
    """把“四角点→矩形(width,height)”的映射里 [left,top,new_w,new_h] 区域反算回源图四角点。"""
    tl, tr, br, bl = quad
    src_poly = QPolygonF([QPointF(tl[0], tl[1]), QPointF(tr[0], tr[1]),
                          QPointF(br[0], br[1]), QPointF(bl[0], bl[1])])
    dst_poly = QPolygonF([QPointF(0, 0), QPointF(width, 0),
                          QPointF(width, height), QPointF(0, height)])
    transform = QTransform.quadToQuad(src_poly, dst_poly)
    if transform is None:
        return None
    inv, ok = transform.inverted()
    if not ok:
        return None
    pts = [inv.map(QPointF(left, top)), inv.map(QPointF(left + new_w, top)),
           inv.map(QPointF(left + new_w, top + new_h)), inv.map(QPointF(left, top + new_h))]
    return tuple((round(p.x(), 2), round(p.y(), 2)) for p in pts)


def _flood_border_mask(mask):
    """从图像四边在掩码内洪泛，返回连通区域（4 邻接）。"""
    hh, ww = mask.shape
    seen = _np.zeros_like(mask, dtype=bool)
    stack = []
    for x in range(ww):
        for y in (0, hh - 1):
            if mask[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    for y in range(hh):
        for x in (0, ww - 1):
            if mask[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < hh and 0 <= nx < ww and mask[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                stack.append((ny, nx))
    return seen


def _paper_dark_mask(arr, margin=18):
    """纸稿暗边/阴影掩码：低于纸面亮度（或偏蓝光晕）的像素；返回 (mask, 纸面亮度估计)。"""
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    bright = lum[(lum > 190) & (sat < 0.12)]
    paper = float(_np.median(bright)) if bright.size >= 100 else 233.0
    r = arr[:, :, 0]
    b = arr[:, :, 2]
    dark = (((lum < paper - margin) & (sat < 0.25))
            | ((b - r > 30) & (lum < paper - 5)))
    return dark, paper


def _paper_sheet_quad(image: QImage):
    """满版白底纸稿：洪泛暗/蓝阴影得到纸面区域，取四个极值角点做四边拉直。

    返回 (四角点 quad, 目标宽, 目标高) 或 None。
    """
    if _np is None:
        return None
    arr, scale = _edge_small_array(image)
    if arr.size == 0:
        return None
    dark, _paper = _paper_dark_mask(arr)
    sheet = ~_flood_border_mask(dark)
    if float(sheet.mean()) < 0.40:
        return None
    ys, xs = _np.where(sheet)
    if len(xs) < 200:
        return None
    s = xs + ys
    d = xs - ys
    k = max(3, min(12, len(xs) // 2000))

    def corner(order):
        ix = order[:k]
        return (float(xs[ix].mean()), float(ys[ix].mean()))

    TL = corner(_np.argsort(s))
    BR = corner(_np.argsort(s)[::-1])
    TR = corner(_np.argsort(d)[::-1])
    BL = corner(_np.argsort(d))
    quad = tuple((round(x / scale, 2), round(y / scale, 2))
                 for x, y in (TL, TR, BR, BL))
    wt = math.hypot(quad[1][0] - quad[0][0], quad[1][1] - quad[0][1])
    wb = math.hypot(quad[2][0] - quad[3][0], quad[2][1] - quad[3][1])
    hl = math.hypot(quad[3][0] - quad[0][0], quad[3][1] - quad[0][1])
    hr = math.hypot(quad[2][0] - quad[1][0], quad[2][1] - quad[1][1])
    tw = int(round((wt + wb) / 2.0))
    th = int(round((hl + hr) / 2.0))
    if tw < 64 or th < 64:
        return None
    return quad, tw, th


def _paper_clean_crop(warped: QImage):
    """拉直纸稿后：只清理周边 10% 带内的暗/蓝残留，返回最大纸面块的裁剪 (l, t, w, h) 或 None。"""
    if _np is None:
        return None
    w, h = warped.width(), warped.height()
    arr, scale = _edge_small_array(warped)
    hh, ww = arr.shape[:2]
    dark, _paper = _paper_dark_mask(arr, margin=14)
    bh = int(max(4, min(hh, ww) * 0.10))
    band = _np.zeros((hh, ww), dtype=bool)
    band[:bh, :] = True
    band[-bh:, :] = True
    band[:, :bh] = True
    band[:, -bh:] = True
    bg = _flood_border_mask(dark & band)
    sheet = _largest_mask_component(~bg)
    ys, xs = _np.where(sheet)
    if len(xs) < 100:
        return None
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    sx, sy = w / float(ww), h / float(hh)
    l, t = int(round(x0 * sx)), int(round(y0 * sy))
    cw, ch = int(round((x1 - x0) * sx)), int(round((y1 - y0) * sy))
    if cw < 64 or ch < 64 or l + cw > w or t + ch > h:
        return None
    if (l, t, cw, ch) == (0, 0, w, h):
        return None
    return l, t, cw, ch


def _paper_border_mask(work: QImage):
    """白底纸稿四边暗边/阴影掩码（分析尺度）：从图像边界连通的暗低饱和像素。"""
    arr, scale = _edge_small_array(work)
    hh, ww = arr.shape[:2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    # 暗边/阴影：暗低饱和，或偏蓝的扫描光晕；相连的彩色印刷内容不受影响
    dark = ((lum < 175) & (sat < 0.22)) | ((arr[:, :, 2] - arr[:, :, 0] > 30) & (lum < 215))
    seen = _np.zeros_like(dark, dtype=bool)
    stack = []
    for x in range(ww):
        for y in (0, hh - 1):
            if dark[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    for y in range(hh):
        for x in (0, ww - 1):
            if dark[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < hh and 0 <= nx < ww and dark[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                stack.append((ny, nx))
    return seen, scale


def _is_paper_scan(work: QImage) -> bool:
    """满版白底纸稿：主体大面积亮低饱和纸面（印刷稿扫描件，四边暗边由纸稿清理处理）。"""
    if _np is None:
        return False
    arr, _scale = _edge_small_array(work)
    if arr.size == 0:
        return False
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    bright = (lum > 185) & (sat < 0.16)
    return float(bright.mean()) >= 0.45


def _mat_border_fraction(work: QImage) -> float:
    """四边分析尺度像素中蓝/青色垫板特征的占比（用于判断分区裁片是否放在垫板上）。"""
    if _np is None:
        return 0.0
    arr, _scale = _edge_small_array(work)
    if arr.size == 0:
        return 0.0
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    mat = (b - r > 35) & (g - r > 25) & (sat > 0.30)
    border = _np.concatenate([mat[0], mat[-1], mat[:, 0], mat[:, -1]])
    return float(border.mean())


def _clean_paper_scan(image: QImage) -> QImage:
    """把与四边连通的暗边/阴影设为透明，保留纸面印刷内容。"""
    if _np is None:
        return image
    border, _scale = _paper_border_mask(image)
    keep = (_np.where(border, 0, 255)).astype(_np.uint8)
    hh, ww = keep.shape
    rgba = _np.zeros((hh, ww, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = keep
    small = QImage(rgba.data, ww, hh, ww * 4, QImage.Format_RGBA8888).copy()
    alpha_img = small.scaled(image.width(), image.height(), Qt.IgnoreAspectRatio,
                             Qt.SmoothTransformation)
    result = image.convertToFormat(QImage.Format_ARGB32)
    painter = QPainter(result)
    try:
        painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        painter.drawImage(0, 0, alpha_img)
    finally:
        painter.end()
    return result


def _fit_border_line(axis, positions):
    """对白边/画面交界坐标做去异常值线性拟合，返回 (slope, intercept, 样本数, 残差std)。"""
    if len(axis) < 12:
        return None
    x = _np.asarray(axis, dtype=_np.float64)
    y = _np.asarray(positions, dtype=_np.float64)
    keep = _np.ones(len(x), dtype=bool)
    coef = None
    for _ in range(6):
        if int(keep.sum()) < 8:
            return None
        coef = _np.polyfit(x[keep], y[keep], 1)
        residual = y - _np.polyval(coef, x)
        sigma = float(_np.median(_np.abs(residual[keep]))) * 1.4826
        new_keep = _np.abs(residual) <= max(1.5, 3.0 * sigma)
        if int(new_keep.sum()) == int(keep.sum()):
            break
        keep = new_keep
    if coef is None or int(keep.sum()) < max(8, int(len(x) * 0.20)):
        return None
    residual = (y - _np.polyval(coef, x))[keep]
    return float(coef[0]), float(coef[1]), int(keep.sum()), float(_np.std(residual))


def _full_bleed_paper_frame(img: QImage):
    """满版海报贴白纸扫描（仅部分边留白纸边、其余贴画幅）：返回 (微调角度, 旋转画布内框)；否则 None。"""
    if _np is None:
        return None
    w, h = img.width(), img.height()
    if w < 120 or h < 120:
        return None
    scale = min(1.0, 1600.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    if sw < 120 or sh < 120:
        return None
    small = img.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    paper = (lum > 230.0) & (sat < 0.08)
    min_run = max(3, int(round(min(sw, sh) * 0.002)))
    max_run_x = max(min_run + 2, int(sw * 0.28))
    max_run_y = max(min_run + 2, int(sh * 0.20))
    step = max(1, int(round(min(sw, sh) / 700.0)))
    max_std = max(2.0, min(sw, sh) * 0.002)

    def scan_side(side):
        axis, pos = [], []
        total = 0
        if side in ("right", "left"):
            for y in range(int(sh * 0.03), int(sh * 0.97), step):
                total += 1
                row = paper[y]
                if side == "right":
                    j = sw - 1
                    k = 0
                    while j >= 0 and row[j]:
                        k += 1
                        j -= 1
                    if min_run <= k <= max_run_x and j >= 3 and not bool(row[j - 3]):
                        axis.append(y)
                        pos.append(j)
                else:
                    j = 0
                    k = 0
                    while j < sw and row[j]:
                        k += 1
                        j += 1
                    if min_run <= k <= max_run_x and j < sw - 3 and not bool(row[j + 3]):
                        axis.append(y)
                        pos.append(j)
        else:
            for x in range(int(sw * 0.03), int(sw * 0.97), step):
                total += 1
                col = paper[:, x]
                if side == "bottom":
                    i = sh - 1
                    k = 0
                    while i >= 0 and col[i]:
                        k += 1
                        i -= 1
                    if min_run <= k <= max_run_y and i >= 8:
                        inner = arr[max(0, i - 25):max(1, i - 5), x]
                        if (inner.size > 0
                                and float((inner.mean(axis=1) < 200.0).mean()) >= 0.5):
                            axis.append(x)
                            pos.append(i)
                else:
                    i = 0
                    k = 0
                    while i < sh and col[i]:
                        k += 1
                        i += 1
                    if min_run <= k <= max_run_y and i < sh - 3:
                        inner = arr[min(sh - 1, i + 5):min(sh, i + 25), x]
                        if (inner.size > 0
                                and float((inner.mean(axis=1) < 200.0).mean()) >= 0.5):
                            axis.append(x)
                            pos.append(i)
        if total <= 0 or len(axis) < max(20, int(total * 0.18)):
            return None
        fit = _fit_border_line(axis, pos)
        if fit is None:
            return None
        a, b, count, std = fit
        if std > max_std or abs(a) > 0.12:
            return None
        return a, b, count, side

    sides = []
    for side in ("left", "right", "top", "bottom"):
        found = scan_side(side)
        if found is not None:
            sides.append(found)
    if not sides:
        return None
    angles, weights = [], []
    for a, _b, count, side in sides:
        deg = math.degrees(math.atan(a))
        if side in ("top", "bottom"):
            deg = -deg
        angles.append(deg)
        weights.append(float(count))
    if max(angles) - min(angles) > 1.0:
        return None
    angle = sum(deg * wt for deg, wt in zip(angles, weights)) / sum(weights)
    if abs(angle) > 5.0:
        return None
    if abs(angle) < 0.01:
        angle = 0.0

    t = _level_transform(angle, w, h)
    t_inv, ok = t.inverted()
    if not ok:
        return None
    mapped = QTransform().rotate(angle).mapRect(QRectF(0, 0, w, h))
    cw = max(1, int(math.ceil(mapped.width())))
    ch = max(1, int(math.ceil(mapped.height())))
    o00 = t_inv.map(QPointF(0, 0))
    ox1 = t_inv.map(QPointF(1, 0))
    oy1 = t_inv.map(QPointF(0, 1))
    a1, b1 = ox1.x() - o00.x(), oy1.x() - o00.x()
    a2, b2 = ox1.y() - o00.y(), oy1.y() - o00.y()
    c1, c2 = o00.x(), o00.y()
    constraints = []

    def add_constraint(ax, ay, limit):
        # ax*orig_x + ay*orig_y <= limit 转为旋转画布内 x/y 的线性约束
        A = ax * a1 + ay * a2
        B = ax * b1 + ay * b2
        C = limit - (ax * c1 + ay * c2)
        constraints.append((A, B, C))

    # 必须落在原图画幅内（旋转扩展出的底色不进入裁切）
    add_constraint(1.0, 0.0, float(w))
    add_constraint(-1.0, 0.0, 0.0)
    add_constraint(0.0, 1.0, float(h))
    add_constraint(0.0, -1.0, 0.0)
    pad = 1.0
    for a, b, _count, side in sides:
        b_src = b / scale
        if side == "right":
            add_constraint(1.0, -a, b_src - pad)
        elif side == "left":
            add_constraint(-1.0, a, -b_src - pad)
        elif side == "bottom":
            add_constraint(-a, 1.0, b_src - pad)
        else:
            add_constraint(a, -1.0, -b_src - pad)

    left, right, top, bottom = 0.0, float(cw), 0.0, float(ch)
    for _ in range(64):
        changed = False
        for A, B, C in constraints:
            xw = right if A > 0 else left
            yw = bottom if B > 0 else top
            excess = A * xw + B * yw - C
            if excess > 1e-6:
                if abs(A) >= abs(B):
                    if A > 0:
                        right -= excess / A
                    else:
                        left -= excess / A
                else:
                    if B > 0:
                        bottom -= excess / B
                    else:
                        top -= excess / B
                changed = True
        if not changed:
            break
    il = int(math.ceil(left + 1e-6))
    it = int(math.ceil(top + 1e-6))
    ir = int(math.floor(right - 1e-6))
    ib = int(math.floor(bottom - 1e-6))
    il, it = max(0, il), max(0, it)
    ir, ib = min(cw, ir), min(ch, ib)
    if ir - il < 32 or ib - it < 32:
        return None
    if (ir - il) < w * 0.5 or (ib - it) < h * 0.5:
        return None
    return angle, CropRect(it, ib, il, ir)


def _product_shape(work: QImage, full_bleed: bool,
                   radius_limit_ratio: float = _PRODUCT_RADIUS_RATIO):
    """返回 (形状描述, 需要聚焦裁切的圆形框)。"""
    if full_bleed:
        if _is_paper_scan(work):
            return ("paper_bg",), None
        return ("full",), None
    focus = _circle_focus_box(work)
    if focus is not None:
        return ("ellipse",), focus
    contour, contour_focus = _contour_shape(work)
    if contour is not None:
        return contour, contour_focus
    limit = max(2, int(round(min(work.width(), work.height()) * radius_limit_ratio)))
    if _mask_rectangular(work):
        # 前景外接框四角占满：外轮廓为矩形直角（如白底印刷卡/白边黑卡），不做弯角处理
        return ("full",), None
    radii = _estimate_corner_radii(
        work, legacy=(radius_limit_ratio <= _PRODUCT_RADIUS_RATIO))
    if radii == 0:
        # 多个角点已被前景占满：直角卡片，不做弯角/圆角裁切
        return ("full",), None
    if radii is None:
        # 四角都测不出（满幅布垫/浅色背景）：只给小圆角，避免把直角布垫切出大弧
        fallback = max(2, int(round(min(work.width(), work.height()) * 0.025)))
        radii = [fallback, fallback, fallback, fallback]
    # 实测半径只允许比经验上限更小（更方的角收得更紧），超过上限按上限，避免切到卡面
    radii = [min(int(round(value)), limit) for value in radii]
    if radius_limit_ratio <= _PRODUCT_RADIUS_RATIO:
        return ("rounded", radii[0], radii[0]), None
    return ("rounded4", radii[0], radii[1], radii[2], radii[3]), None


def _composite_alpha(image: QImage, alpha: Optional[QImage]) -> QImage:
    if alpha is None:
        return image
    result = image.convertToFormat(QImage.Format_ARGB32)
    painter = QPainter(result)
    try:
        painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        painter.drawImage(0, 0, alpha)
    finally:
        painter.end()
    return result


def _contour_alpha(work: QImage, shape) -> QImage:
    mask = _contour_alpha_image(work)
    if mask is None:
        radius = max(2, int(round(min(work.width(), work.height()) * 0.03)))
        return _draw_shape_alpha(work, ("rounded", radius, radius))
    return _composite_alpha(work, mask)


def _draw_shape_alpha(image: QImage, shape) -> QImage:
    w, h = image.width(), image.height()
    alpha = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
    alpha.fill(Qt.transparent)
    painter = QPainter(alpha)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(Qt.white)
        if shape[0] == "ellipse":
            painter.drawEllipse(QRectF(0, 0, w, h))
        elif shape[0] == "rounded4":
            rtl, rtr, rbr, rbl = (float(v) for v in shape[1:5])
            if max(rtl, rtr, rbr, rbl) - min(rtl, rtr, rbr, rbl) < 1.0:
                # 四角大小一致时沿用旧圆角矩形画法，保持已验收样本结果不变
                painter.drawRoundedRect(QRectF(-1, -1, w + 2, h + 2), rtl, rtr)
            else:
                path = QPainterPath()
                path.moveTo(rtl, 0)
                path.lineTo(w - rtr, 0)
                if rtr > 0:
                    path.arcTo(QRectF(w - 2 * rtr, 0, 2 * rtr, 2 * rtr), 90, -90)
                path.lineTo(w, h - rbr)
                if rbr > 0:
                    path.arcTo(QRectF(w - 2 * rbr, h - 2 * rbr, 2 * rbr, 2 * rbr), 0, -90)
                path.lineTo(rbl, h)
                if rbl > 0:
                    path.arcTo(QRectF(0, h - 2 * rbl, 2 * rbl, 2 * rbl), 270, -90)
                path.lineTo(0, rtl)
                if rtl > 0:
                    path.arcTo(QRectF(0, 0, 2 * rtl, 2 * rtl), 180, -90)
                path.closeSubpath()
                painter.drawPath(path)
        else:
            painter.drawRoundedRect(QRectF(-1, -1, w + 2, h + 2), float(shape[1]), float(shape[2]))
    finally:
        painter.end()
    return _composite_alpha(image, alpha)


# 在导入时固定分派表。自动对齐的 L3 与旧槽位回放的 L6 使用同一个入口。
_SHAPE_RENDERERS = ShapeRegistry({
    "full": lambda image, shape: image,
    "paper_bg": lambda image, shape: _clean_paper_scan(image),
    "garment_bg": lambda image, shape: _composite_alpha(image, _garment_alpha_image(image)),
    "white_border": lambda image, shape: _composite_alpha(image, _white_border_alpha_image(image)),
    "paper_obj": lambda image, shape: _composite_alpha(image, _paper_object_alpha_image(image, shape)),
    "sheet": lambda image, shape: _composite_alpha(image, _sheet_alpha_image(image, shape)),
    "paper_cut": lambda image, shape: _composite_alpha(image, _paper_cut_alpha_image(image, shape)),
    "contour": _contour_alpha,
    "ellipse": _draw_shape_alpha,
    "rounded": _draw_shape_alpha,
    "rounded4": _draw_shape_alpha,
})


def _apply_product_alpha(image: QImage, shape) -> QImage:
    """旧槽位没有记录形状时保留原图；有记录时只接受已注册形状。"""
    return image if shape is None else _SHAPE_RENDERERS.apply(image, shape)


def _alpha_nonzero_bounds(image: QImage):
    """返回 ARGB 图中 alpha>0 像素的外接框 (x0, y0, x1, y1)（右下开区间）；无有效像素返回 None。"""
    if _np is None or image is None or image.isNull():
        return None
    rgba = image.convertToFormat(QImage.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    if w <= 0 or h <= 0:
        return None
    stride = rgba.bytesPerLine()
    buf = _np.frombuffer(rgba.constBits(), dtype=_np.uint8, count=stride * h)
    alpha = buf.reshape(h, stride)[:, :w * 4].reshape(h, w, 4)[:, :, 3]
    cols = _np.flatnonzero(alpha.any(axis=0))
    rows = _np.flatnonzero(alpha.any(axis=1))
    if cols.size == 0 or rows.size == 0:
        return None
    return int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1


def _tighten_contour_work(work: QImage, core: CropRect, shape):
    """异形轮廓输出裁掉四周纯透明留白，并在新画幅内重算 alpha，保证显示与重读一致。"""
    if not shape or shape[0] != "contour" or work is None or core is None:
        return _apply_product_alpha(work, shape), core
    for _ in range(5):
        alpha_work = _apply_product_alpha(work, shape)
        bounds = _alpha_nonzero_bounds(alpha_work)
        if bounds is None:
            return alpha_work, core
        x0, y0, x1, y1 = bounds
        if x0 == 0 and y0 == 0 and x1 == work.width() and y1 == work.height():
            return alpha_work, core
        work = work.copy(x0, y0, x1 - x0, y1 - y0)
        core = CropRect(core.top + y0, core.top + y1, core.left + x0, core.left + x1)
    return _apply_product_alpha(work, shape), core




def _paper_background_model(image: QImage):
    """对浅灰/白纸背景拟合二次曲面，返回背景模型；不是纸面背景或拟合失败返回 None。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    if w < 120 or h < 120:
        return None
    scale = min(1.0, _PRODUCT_ANALYZE_WIDTH / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    if arr.size == 0:
        return None
    m0 = max(2, int(round(min(sh, sw) * 0.018)))
    m1 = min(min(sw, sh) // 3, max(m0 + 6, int(round(min(sh, sw) * 0.085))))
    if m1 <= m0 + 2:
        return None
    outer = _np.zeros((sh, sw), dtype=bool)
    outer[m0:sh - m0, m0:sw - m0] = True
    inner = _np.zeros((sh, sw), dtype=bool)
    inner[m1:sh - m1, m1:sw - m1] = True
    band = outer & ~inner
    yy, xx = _np.where(band)
    if len(xx) < 120:
        return None
    stride = max(1, len(xx) // 50000)
    xx, yy = xx[::stride], yy[::stride]
    if len(xx) < 80:
        return None
    xs = xx.astype(_np.float64) / sw
    ys = yy.astype(_np.float64) / sh
    cols = arr[yy, xx].astype(_np.float64)
    # 纸面应为浅色低饱和；深色/彩色背景不做该分支
    lum = cols.mean(axis=1)
    sat = (cols.max(axis=1) - cols.min(axis=1)) / _np.maximum(cols.max(axis=1), 1.0)
    if float(_np.median(lum)) < 105.0 or float(_np.median(sat)) > 0.16:
        return None
    X = _np.column_stack([_np.ones_like(xs), xs, ys, xs * ys, xs * xs, ys * ys])
    for _ in range(3):
        if len(X) < 80:
            return None
        coef, *_ = _np.linalg.lstsq(X, cols, rcond=None)
        resid = _np.linalg.norm(cols - X @ coef, axis=1)
        thr = float(_np.percentile(resid, 85))
        keep = resid <= max(thr, 0.5)
        if bool(keep.all()):
            break
        X, cols = X[keep], cols[keep]
    if len(X) < 80:
        return None
    coef, *_ = _np.linalg.lstsq(X, cols, rcond=None)
    resid = _np.linalg.norm(cols - X @ coef, axis=1)
    if float(_np.median(resid)) > 35.0:
        return None
    gx, gy = _np.meshgrid(_np.arange(sw, dtype=_np.float64) / sw,
                          _np.arange(sh, dtype=_np.float64) / sh)
    G = _np.column_stack([_np.ones(gx.size), gx.ravel(), gy.ravel(),
                          (gx * gy).ravel(), (gx * gx).ravel(), (gy * gy).ravel()])
    pred = (G @ coef).reshape(sh, sw, 3).astype(_np.float32)
    return {"arr": arr, "coef": coef, "sw": sw, "sh": sh, "scale": scale, "bg": pred}


def _paper_fg_postprocess(fg):
    from PIL import Image as PILImage, ImageFilter as PILImageFilter
    pil = PILImage.fromarray((fg * 255).astype(_np.uint8))
    pil = pil.filter(PILImageFilter.MinFilter(5)).filter(PILImageFilter.MaxFilter(7))
    fg = _np.asarray(pil) > 128
    # 从边界洪泛背景，闭合物体内部空洞
    bh, bw = fg.shape
    bg = ~fg
    reach = _np.zeros_like(bg, dtype=bool)
    stack = []
    for x in range(bw):
        for y in (0, bh - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    for y in range(bh):
        for x in (0, bw - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < bh and 0 <= nx < bw and bg[ny, nx] and not reach[ny, nx]:
                reach[ny, nx] = True
                stack.append((ny, nx))
    return fg | (bg & ~reach)


def _paper_object_regions(image: QImage) -> list:
    """浅灰/白纸背景上的物体区域：用二次背景模型差提取轮廓（适合纸张渐变阴影上的单件/多件）。"""
    model = _paper_background_model(image)
    if model is None:
        return []
    diff = _np.linalg.norm(model["arr"] - model["bg"], axis=2)
    fg = _paper_fg_postprocess(diff > 22.0)
    sw, sh = model["sw"], model["sh"]
    total = sw * sh
    seen = _np.zeros_like(fg, dtype=bool)
    boxes = []
    for y in range(sh):
        for x in range(sw):
            if not fg[y, x] or seen[y, x]:
                continue
            queue = [(y, x)]
            seen[y, x] = True
            min_x = max_x = x
            min_y = max_y = y
            area = 0
            while queue:
                cy, cx = queue.pop()
                area += 1
                min_x = min(min_x, cx)
                max_x = max(max_x, cx)
                min_y = min(min_y, cy)
                max_y = max(max_y, cy)
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < sh and 0 <= nx < sw and fg[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        queue.append((ny, nx))
            if area < total * 0.008:
                continue
            bw, bh = max_x - min_x + 1, max_y - min_y + 1
            touches = min_x <= 1 or min_y <= 1 or max_x >= sw - 2 or max_y >= sh - 2
            # 扫描暗边/阴影残条：贴边且稀疏或细窄，不算物体
            if touches and (area < total * 0.03 or area < bw * bh * 0.20
                            or bw < sw * 0.05 or bh < sh * 0.05):
                continue
            boxes.append([min_x, min_y, max_x + 1, max_y + 1, area])
    if not boxes:
        return []
    inv = 1.0 / model["scale"]
    return [clamp_crop(CropRect(
        max(0, int(b[1] * inv)), min(image.height(), int(b[3] * inv)),
        max(0, int(b[0] * inv)), min(image.width(), int(b[2] * inv))),
        image.width(), image.height()) for b in boxes]


def _paper_object_fg_small(image: QImage, rw: int, rh: int, ox: int, oy: int,
                           thresh: float, coef, max_w: int = 700):
    """按二次背景模型给小图前景 mask；坐标映射回旋正后的整幅 rw×rh（当前图左上角在 ox,oy）。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0 or rw <= 0 or rh <= 0:
        return None
    scale = min(1.0, max_w / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    if arr.size == 0:
        return None
    gx = (ox + _np.arange(sw, dtype=_np.float64) * (w / float(sw))) / rw
    gy = (oy + _np.arange(sh, dtype=_np.float64) * (h / float(sh))) / rh
    X, Y = _np.meshgrid(gx, gy)
    G = _np.column_stack([_np.ones(X.size), X.ravel(), Y.ravel(),
                          (X * Y).ravel(), (X * X).ravel(), (Y * Y).ravel()])
    bg = (G @ coef).reshape(sh, sw, 3).astype(_np.float32)
    diff = _np.linalg.norm(arr - bg, axis=2)
    fg = _largest_mask_component(_paper_fg_postprocess(diff > float(thresh)))
    lum = arr.mean(axis=2)
    return fg, sw, sh, lum


def _paper_object_alpha_image(image: QImage, shape) -> Optional[QImage]:
    """按存储的页框 + 背景模型重算物体轮廓 alpha（页边平滑，右侧线圈保留，裁切后结果一致）。"""
    if _np is None:
        return None
    try:
        _, rw, rh, ox, oy, thresh, coef_t, quad_rot, strip_left = shape
        coef = _np.asarray(coef_t, dtype=_np.float64)
    except Exception:
        return None
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0 or rw <= 0 or rh <= 0:
        return None
    # 页框（旋正坐标）栅格化为平滑主体 mask
    page = QImage(w, h, QImage.Format_Grayscale8)
    page.fill(0)
    if quad_rot:
        painter = QPainter(page)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255))
            poly = QPolygonF([QPointF(float(px) - ox, float(py) - oy) for px, py in quad_rot])
            painter.drawPolygon(poly)
        finally:
            painter.end()
    page_arr = _np.frombuffer(page.constBits(), dtype=_np.uint8).reshape(
        h, page.bytesPerLine())[:, :w].copy()
    alpha = page_arr
    # 右侧线圈等突出部由背景模型补回
    res = _paper_object_fg_small(image, rw, rh, ox, oy, thresh, coef, max_w=1000)
    if res is not None:
        fg, sw, sh, lum = res
        if not quad_rot:
            # 无直边框的柔性物体（布套、枕套等）：直接采用背景模型前景轮廓，
            # 不能依赖页框多边形（否则整图会被判为全不透明）。
            gray = QImage(_np.ascontiguousarray(fg.astype(_np.uint8) * 255).tobytes(),
                          sw, sh, sw, QImage.Format_Grayscale8).copy()
            gray = gray.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            g = gray.convertToFormat(QImage.Format_Grayscale8)
            alpha = _np.frombuffer(g.constBits(), dtype=_np.uint8).reshape(
                h, g.bytesPerLine())[:, :w].copy()
        else:
            gx = ox + _np.arange(sw, dtype=_np.float64) * (w / float(sw))
            gy = oy + _np.arange(sh, dtype=_np.float64) * (h / float(sh))
            X, Y = _np.meshgrid(gx, gy)
            # 纸面外只保留高亮金属线圈，排除线圈投影在桌面的灰影
            extra = fg & (X >= float(strip_left)) & (lum > 168.0)
            if bool(extra.any()):
                from PIL import Image as PILImage, ImageFilter as PILImageFilter
                ex = PILImage.fromarray((extra * 255).astype(_np.uint8)).filter(PILImageFilter.MaxFilter(3))
                extra = _np.asarray(ex) > 128
                coil = _np.zeros((sh, sw, 4), dtype=_np.uint8)
                coil[:, :, :3] = 255
                coil[:, :, 3] = _np.where(extra, 255, 0).astype(_np.uint8)
                coil_img = QImage(coil.data, sw, sh, sw * 4, QImage.Format_RGBA8888).copy()
                coil_full = coil_img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                cf = coil_full.convertToFormat(QImage.Format_RGBA8888)
                raw = _np.frombuffer(cf.constBits(), dtype=_np.uint8).reshape(
                    h, cf.bytesPerLine())[:, :w * 4].reshape(h, w, 4)
                alpha = _np.maximum(page_arr, raw[:, :, 3].copy())
    if int(alpha.max()) == 0:
        return None
    rgba = _np.zeros((h, w, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = alpha
    return QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888).copy()


def _paper_cut_alpha_image(image: QImage, shape) -> Optional[QImage]:
    """纸面多区域重叠时的独立轮廓 alpha：用存储的背景模型重算最大前景并补齐直条主体。"""
    if _np is None:
        return None
    try:
        _, rw, rh, ox, oy, thresh, coef_t, strip, blanks = shape
        coef = _np.asarray(coef_t, dtype=_np.float64)
    except Exception:
        return None
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0 or rw <= 0 or rh <= 0:
        return None
    probe = image
    if blanks:
        probe = image.copy()
        painter = QPainter(probe)
        try:
            for bx0, by0, bx1, by1 in blanks:
                local = QRect(int(round(bx0 - ox)), int(round(by0 - oy)),
                              max(1, int(round(bx1 - bx0))),
                              max(1, int(round(by1 - by0))))
                local = local.intersected(QRect(0, 0, probe.width(), probe.height()))
                if local.width() > 0 and local.height() > 0:
                    painter.fillRect(local, QColor(244, 245, 248))
        finally:
            painter.end()
    res = _paper_object_fg_small(probe, rw, rh, ox, oy, float(thresh), coef, max_w=1000)
    if res is None:
        return None
    fg, sw, sh, _lum = res
    alpha = (fg.astype(_np.uint8) * 255)
    if strip:
        try:
            sx0, sy0, sx1, sy1, srad = (float(v) for v in strip)
            from PIL import Image as PILImage, ImageDraw
            kx = sw / float(w)
            ky = sh / float(h)
            x0 = int(round((sx0 - float(ox)) * kx))
            y0 = int(round((sy0 - float(oy)) * ky))
            x1 = int(round((sx1 - float(ox)) * kx))
            y1 = int(round((sy1 - float(oy)) * ky))
            rad = max(2, int(round(srad * (kx + ky) * 0.5)))
            if x1 - x0 >= 4 and y1 - y0 >= 4:
                pil = PILImage.fromarray(alpha)
                draw = ImageDraw.Draw(pil)
                draw.rounded_rectangle((x0, y0, x1 - 1, y1 - 1), radius=rad, fill=255)
                alpha = _np.asarray(pil).copy()
        except Exception:
            pass
    if int(alpha.max()) == 0:
        return None
    rgba = _np.zeros((sh, sw, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = alpha
    small = QImage(rgba.data, sw, sh, sw * 4, QImage.Format_RGBA8888).copy()
    return small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def _map_point_rot(x: float, y: float, w: int, h: int, angle: float):
    """与 rotate_to_level 相同的变换：返回原图点旋转后在新画布中的坐标。"""
    mapped = QTransform().rotate(angle).mapRect(QRectF(0, 0, w, h))
    cx, cy = w / 2.0, h / 2.0
    rad = math.radians(angle)
    dx, dy = x - cx, y - cy
    nx = dx * math.cos(rad) - dy * math.sin(rad) + cx - mapped.left()
    ny = dx * math.sin(rad) + dy * math.cos(rad) + cy - mapped.top()
    return nx, ny


def _circle_fit_points(pts, iterations: int, min_thr: float, thr_k: float):
    """迭代最小二乘拟合圆，返回 (cx, cy, r, 保留掩码) 或 (None, None, None, None)。"""
    keep = _np.ones(len(pts), dtype=bool)
    ca = cb = cr = None
    for _ in range(iterations):
        q = pts[keep]
        if len(q) < 8:
            break
        mat = _np.column_stack([2 * q[:, 0], 2 * q[:, 1], _np.ones(len(q))])
        rhs = q[:, 0] ** 2 + q[:, 1] ** 2
        sol, *_ = _np.linalg.lstsq(mat, rhs, rcond=None)
        ca, cb = float(sol[0]), float(sol[1])
        cr = math.sqrt(max(0.0, float(sol[2]) + ca * ca + cb * cb))
        dist = _np.sqrt((pts[:, 0] - ca) ** 2 + (pts[:, 1] - cb) ** 2)
        res = _np.abs(dist - cr)
        thr = max(float(min_thr), float(_np.median(res)) * float(thr_k))
        nk = res <= thr
        if int(nk.sum()) == int(keep.sum()):
            break
        keep = nk
    if ca is None or cr is None or cr <= 0:
        return None, None, None, None
    return ca, cb, cr, keep


def _fit_circle_mask_box(mask, out_w: int, out_h: int,
                         lum=None) -> Optional[CropRect]:
    """拟合小尺寸前景掩码的外圆并换算回输出图坐标。

    背景掩码阈值较低时会连同徽章投影一起纳入，投影通常偏在物体一侧，
    按掩码行边缘拟合会让圆心偏移甚至把裁切框推到画布外。提供亮度图时，
    优先沿包围框中心向外找最外层强梯度边界（实体外缘），排除软投影影响；
    找不到足够强边缘时再回退到原掩码边缘拟合。
    """
    if _np is None or mask is None:
        return None
    ys, xs = _np.where(mask)
    if len(xs) < 200:
        return None
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    sw, sh = mask.shape[1], mask.shape[0]
    if sw <= 0 or sh <= 0:
        return None
    bw, bh = x1 - x0, y1 - y0
    sx, sy = out_w / float(sw), out_h / float(sh)
    ca = cb = cr = None
    if lum is not None and lum.shape == mask.shape:
        dx = _np.zeros_like(lum)
        dy = _np.zeros_like(lum)
        dx[:, 1:-1] = _np.abs(lum[:, 2:] - lum[:, :-2])
        dy[1:-1, :] = _np.abs(lum[2:, :] - lum[:-2, :])
        grad = _np.hypot(dx, dy)
        bcx, bcy = (x0 + x1 - 1) * 0.5, (y0 + y1 - 1) * 0.5
        edge_pts = []
        max_t = 0.5 * max(bw, bh) + 2.0
        for ang in _np.linspace(0.0, 2.0 * math.pi, 360, endpoint=False):
            ox, oy = math.cos(float(ang)), math.sin(float(ang))
            last = None
            t = 2.0
            while t <= max_t:
                x = int(round(bcx + ox * t))
                y = int(round(bcy + oy * t))
                if x < 0 or y < 0 or x >= sw or y >= sh or not mask[y, x]:
                    break
                if grad[y, x] > 18.0:
                    last = (bcx + ox * t, bcy + oy * t)
                t += 0.5
            if last is not None:
                edge_pts.append(last)
        if len(edge_pts) >= 36:
            eca, ecb, ecr, _keep = _circle_fit_points(
                _np.asarray(edge_pts, dtype=float), 6, 1.5, 2.0)
            if (eca is not None and ecr is not None
                    and math.hypot(eca - bcx, ecb - bcy) <= max(bw, bh) * 0.10
                    and 0.80 * min(bw, bh) <= 2.0 * ecr <= 1.15 * max(bw, bh)
                    and bool(mask[int(round(ecb)), int(round(eca))])):
                ca, cb, cr = eca, ecb, ecr
    if ca is None:
        pts = []
        for yi in range(y0, y1):
            row = mask[yi]
            if row.any():
                ix = _np.flatnonzero(row)
                pts.append((float(ix[0]), float(yi)))
                pts.append((float(ix[-1]), float(yi)))
        if len(pts) < 8:
            return None
        ca, cb, cr, _keep = _circle_fit_points(
            _np.asarray(pts, dtype=float), 4, 1.3, 2.4)
        if ca is None or cr is None or cr <= 0:
            return None
    if not (min(bw, bh) * 0.35 <= 2 * cr <= max(bw, bh) * 1.25):
        return None
    pad = max(1.0, cr * 0.006)
    px, py = ca * sx, cb * sy
    pr = (cr + pad) * (sx + sy) * 0.5
    bx0 = max(0, int(round(px - pr)))
    by0 = max(0, int(round(py - pr)))
    bx1 = min(out_w, int(round(px + pr)))
    by1 = min(out_h, int(round(py + pr)))
    if bx1 - bx0 < 32 or by1 - by0 < 32:
        return None
    return CropRect(by0, by1, bx0, bx1)


@dataclass(frozen=True)
class _PageRoute:
    """L1 的一组候选区域。组内薄片、纸面件必须全部定框成功。"""
    kind: str
    regions: tuple = ()
    check_opacity: bool = False


@dataclass(frozen=True)
class _ShapePlan:
    """几何测量结果，仅供 L3 使用。shape 槽位元组由 L3 最终生成。"""
    mode: str
    params: tuple = ()
    focus: Optional[CropRect] = None
    full_bleed: bool = False
    radius_limit: float = _PRODUCT_RADIUS_RATIO


def _geometry(work, box, plan, *, angle=0.0, source_box=None, quad=None, orient="collect"):
    return dict(work=work, angle=angle, work_box=box, source_box=source_box,
                quad=quad, _shape_plan=plan, _orient=orient)


def _circle_geometry(image: QImage, circle: CropRect, angle=0.0, source_box=None,
                     orient="collect"):
    # 只传递测得的外圆，L3 再按局部坐标裁出并生成透明角。
    return _geometry(image, CropRect(0, image.height(), 0, image.width()),
                     _ShapePlan("circle", focus=circle), angle=angle,
                     source_box=source_box, orient=orient)


def _paper_object_geometry(image: QImage, region: CropRect):
    """用纸面背景模型测量外框，以及页框以外的线圈等突出部。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    margin = max(6, int(round(max(region.width, region.height) * 0.02)))
    box = clamp_crop(CropRect(region.top - margin, region.bottom + margin,
                              region.left - margin, region.right + margin), w, h)
    region_image = image.copy(QRect(box.left, box.top, box.width, box.height))
    # 圆形徽章优先走脚本椭圆裁剪，避免落入纸面单件分支后留下灰方底。
    circle = _circle_focus_box(region_image)
    if circle is not None and circle.width >= 32 and circle.height >= 32:
        return _circle_geometry(region_image, circle, source_box=box, orient="circle")
    _edge_box, edge_angle, quad = _detect_edge_bounds(region_image, 1.02)
    angle = edge_angle if abs(edge_angle) >= 0.15 else 0.0
    rot = rotate_to_level(region_image, angle) if abs(angle) >= 0.01 else region_image
    model = _paper_background_model(rot)
    if model is None:
        return None
    res = _paper_object_fg_small(rot, rot.width(), rot.height(), 0, 0, 22.0, model["coef"], max_w=700)
    if res is None:
        return None
    fg, sw, sh, lum_rot = res
    ys, xs = _np.where(fg)
    if len(xs) < 100:
        return None
    # 圆形徽章：纸面背景模型已得到完整圆形前景时直接拟合外圆走脚本椭圆裁剪，
    # 避免后续按页框保持成方形纸面件。
    bw_s, bh_s = int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)
    aspect_s = bw_s / max(1.0, float(bh_s))
    fill_s = len(xs) / max(1.0, float(bw_s * bh_s))
    fx0, fx1 = int(xs.min()), int(xs.max()) + 1
    fy0, fy1 = int(ys.min()), int(ys.max()) + 1
    corner_w, corner_h = max(1, int(bw_s * 0.14)), max(1, int(bh_s * 0.14))
    corners_s = (fg[fy0:fy0 + corner_h, fx0:fx0 + corner_w].mean()
                 + fg[fy0:fy0 + corner_h, fx1 - corner_w:fx1].mean()
                 + fg[fy1 - corner_h:fy1, fx0:fx0 + corner_w].mean()
                 + fg[fy1 - corner_h:fy1, fx1 - corner_w:fx1].mean()) / 4.0
    if (0.90 <= aspect_s <= 1.10 and 0.64 <= fill_s <= 0.86 and corners_s <= 0.12):
        circle = _fit_circle_mask_box(fg, rot.width(), rot.height(), lum_rot)
        if circle is not None:
            return _circle_geometry(rot, circle, angle, box, orient="circle")
    sx = rot.width() / float(sw)
    sy = rot.height() / float(sh)
    min_x = float(xs.min() * sx)
    max_x = float((xs.max() + 1) * sx)
    min_y = float(ys.min() * sy)
    max_y = float((ys.max() + 1) * sy)
    quad_rot = None
    strip_left = max_x
    if quad:
        quad_rot = tuple((float(px), float(py)) for px, py in
                         ((_map_point_rot(qx, qy, region_image.width(), region_image.height(), angle)
                           if abs(angle) >= 0.01 else (qx, qy)) for qx, qy in quad))
        qxs = [p[0] for p in quad_rot]
        qys = [p[1] for p in quad_rot]
        page_w = max(qxs) - min(qxs)
        strip_left = max(qxs) - max(40.0, page_w * 0.035)
        # 页框作为主体边界；只有右侧高亮金属线圈参与外接框（排除桌面投影）
        gx_small = _np.arange(sw, dtype=_np.float64) * sx
        extra_mask = fg & (gx_small[None, :] >= strip_left) & (lum_rot > 168.0)
        min_x, max_x = min(qxs), max(qxs)
        min_y, max_y = min(qys), max(qys)
        if bool(extra_mask.any()):
            ey, ex = _np.where(extra_mask)
            max_x = max(max_x, float((ex.max() + 1) * sx))
            min_y = min(min_y, float(ey.min() * sy))
            max_y = max(max_y, float((ey.max() + 1) * sy))
    x0 = max(0, int(round(min_x)))
    y0 = max(0, int(round(min_y)))
    x1 = min(rot.width(), int(round(max_x)))
    y1 = min(rot.height(), int(round(max_y)))
    if x1 - x0 < 32 or y1 - y0 < 32:
        return None
    work = rot.copy(x0, y0, x1 - x0, y1 - y0)
    coef_t = tuple(tuple(float(v) for v in row) for row in model["coef"])
    model_data = (rot.width(), rot.height(), 22.0, coef_t, quad_rot, strip_left)
    return _geometry(work, CropRect(y0, y1, x0, x1), _ShapePlan("paper_obj", model_data),
                     angle=angle, source_box=box, orient="content")


def _convex_hull_of_mask(mask):
    """二值掩码的凸包顶点：每列/每行只取上下/左右端点，避免对几十万像素排序。"""
    if _np is None or mask is None or not bool(mask.any()):
        return _np.zeros((0, 2), dtype=float)
    hh, ww = mask.shape
    pts = []
    for x in range(ww):
        col = mask[:, x]
        if col.any():
            ys = _np.flatnonzero(col)
            pts.append((x, int(ys[0])))
            pts.append((x, int(ys[-1])))
    for y in range(hh):
        row = mask[y, :]
        if row.any():
            xs = _np.flatnonzero(row)
            pts.append((int(xs[0]), y))
            pts.append((int(xs[-1]), y))
    if len(pts) < 3:
        return _np.zeros((0, 2), dtype=float)
    return _product_hull(pts)


def _sheet_fg_mask(image: QImage, rw: int, rh: int, ox: int, oy: int,
                   thresh: float, coef, max_w: int = 800):
    """薄片前景掩码：优先用饱和度高的彩色片区（避免把白纸阴影/背卡边当主体），
    彩色区域不足时回退到背景模型差（浅色纸卡/点阵薄片）。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0 or rw <= 0 or rh <= 0:
        return None
    scale = min(1.0, max_w / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    gx = (ox + _np.arange(sw, dtype=_np.float64) * (w / float(sw))) / rw
    gy = (oy + _np.arange(sh, dtype=_np.float64) * (h / float(sh))) / rh
    X, Y = _np.meshgrid(gx, gy)
    G = _np.column_stack([_np.ones(X.size), X.ravel(), Y.ravel(),
                          (X * Y).ravel(), (X * X).ravel(), (Y * Y).ravel()])
    bg = (G @ coef).reshape(sh, sw, 3).astype(_np.float32)
    diff = _np.linalg.norm(arr - bg, axis=2)
    paper_fg = _largest_mask_component(_paper_fg_postprocess(diff > float(thresh)))
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    chroma_raw = (sat > 0.10) & (diff > float(thresh))
    if int(chroma_raw.sum()) >= int(paper_fg.sum()) * 0.30:
        chroma_fg = _largest_mask_component(_paper_fg_postprocess(chroma_raw))
        if (int(chroma_fg.sum()) >= int(paper_fg.sum()) * 0.45
                and int(chroma_fg.sum()) >= sw * sh * 0.05):
            return chroma_fg, sw, sh
    return paper_fg, sw, sh


def _sheet_alpha_image(image: QImage, shape) -> Optional[QImage]:
    """薄片贴纸/背卡（sheet）：按背景模型差生成整张片外轮廓的平滑透明蒙版。"""
    if _np is None:
        return None
    try:
        _, rw, rh, ox, oy, thresh, coef_t = shape
        coef = _np.asarray(coef_t, dtype=_np.float64)
    except Exception:
        return None
    res = _sheet_fg_mask(image, rw, rh, ox, oy, float(thresh), coef, max_w=800)
    if res is None:
        return None
    fg, sw, sh = res
    if not bool(fg.any()):
        return None
    # 薄片（纸卡/贴纸背卡）外轮廓是凸的（矩形或圆角矩形）；用前景凸包填平阈值在
    # 白色/浅色边缘造成的缺口，避免透明边出现锯齿状咬边。四角都基本有前景的是
    # 直角矩形纸卡，直接用前景外接矩形做 alpha，避免凸包缺角造成斜边/透明三角。
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0:
        return None
    sx = w / float(sw)
    sy = h / float(sh)
    alpha = QImage(w, h, QImage.Format_RGBA8888)
    alpha.fill(QColor(0, 0, 0, 0))
    ys, xs = _np.nonzero(fg)
    bx0, bx1 = int(xs.min()), int(xs.max())
    by0, by1 = int(ys.min()), int(ys.max())
    bw, bh = bx1 - bx0 + 1, by1 - by0 + 1
    k = max(2, int(round(min(bw, bh) * 0.03)))
    corner_occ = (
        fg[by0:by0 + k, bx0:bx0 + k].mean()
        + fg[by0:by0 + k, bx1 - k + 1:bx1 + 1].mean()
        + fg[by1 - k + 1:by1 + 1, bx0:bx0 + k].mean()
        + fg[by1 - k + 1:by1 + 1, bx1 - k + 1:bx1 + 1].mean()
    ) / 4.0
    painter = QPainter(alpha)
    try:
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, 255))
        if float(corner_occ) >= 0.40:
            painter.drawRect(QRectF(float(bx0) * sx, float(by0) * sy,
                                    float(bw) * sx, float(bh) * sy))
        else:
            hull = _convex_hull_of_mask(fg)
            if len(hull) < 3:
                return None
            poly = QPolygonF([QPointF(float(x) * sx, float(y) * sy) for x, y in hull])
            painter.drawPolygon(poly)
    finally:
        painter.end()
    return alpha


_SHEET_DIFF_THRESHOLD = 6.0


def _paper_sheet_regions(image: QImage, model=None) -> list:
    """白纸/浅灰渐变背景上的整张薄片（贴纸背卡、纸卡等）：用较低背景差阈值找整片区域。"""
    if _np is None:
        return []
    if model is None:
        model = _paper_background_model(image)
    if model is None:
        return []
    diff = _np.linalg.norm(model["arr"] - model["bg"], axis=2)
    fg = _paper_fg_postprocess(diff > _SHEET_DIFF_THRESHOLD)
    sw, sh = model["sw"], model["sh"]
    total = sw * sh
    seen = _np.zeros_like(fg, dtype=bool)
    boxes = []
    for y in range(sh):
        for x in range(sw):
            if not fg[y, x] or seen[y, x]:
                continue
            queue = [(y, x)]
            seen[y, x] = True
            min_x = max_x = x
            min_y = max_y = y
            area = 0
            while queue:
                cy, cx = queue.pop()
                area += 1
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < sh and 0 <= nx < sw and fg[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        queue.append((ny, nx))
            bw, bh = max_x - min_x + 1, max_y - min_y + 1
            # 白色背卡/贴纸底纸对比很低，四角/边缘在背景差掩码里常缺一小块；
            # 填充率放宽到 0.75，仍要求整片近矩形并占页面足够面积。
            if area < total * 0.08 or area < bw * bh * 0.75:
                continue
            touches = min_x <= 1 or min_y <= 1 or max_x >= sw - 2 or max_y >= sh - 2
            if touches:
                continue
            boxes.append([min_y, max_y + 1, min_x, max_x + 1, area])
    if len(boxes) < 2:
        return []
    boxes.sort(key=lambda b: b[0])
    inv = 1.0 / model["scale"]
    return [clamp_crop(CropRect(
        max(0, int(b[0] * inv)), min(image.height(), int(b[1] * inv)),
        max(0, int(b[2] * inv)), min(image.width(), int(b[3] * inv))),
        image.width(), image.height()) for b in boxes]


def _regions_fragment_sheets(regions, sheet_regions) -> bool:
    """标准区域是否把大薄片切碎/漏检：标准框都落在薄片内，但至少一张薄片覆盖严重不足。"""
    if not regions or len(sheet_regions) < 2:
        return False

    def area(r):
        return max(0, r.width) * max(0, r.height)

    def overlap(a, b):
        x0 = max(a.left, b.left)
        x1 = min(a.right, b.right)
        y0 = max(a.top, b.top)
        y1 = min(a.bottom, b.bottom)
        return max(0, x1 - x0) * max(0, y1 - y0)

    for r in regions:
        if not any(overlap(r, s) >= area(r) * 0.60 for s in sheet_regions):
            return False
    for s in sheet_regions:
        sa = max(1, area(s))
        covered = sum(overlap(s, r) for r in regions) / float(sa)
        if covered < 0.55:
            return True
        # 同一张背卡上印了多个分离图案时，标准区域会按图案拆成多块；
        # 一张薄片内落入两个以上标准区域即说明被切碎，应按整张背卡输出。
        inside = sum(1 for r in regions if overlap(s, r) >= area(r) * 0.60)
        if inside >= 2:
            return True
    return False


def _flat_sheet_geometry(image: QImage, region: CropRect):
    """多张薄片逐张测倾角，在旋正坐标下保留完整前景框及背景模型。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    margin = max(12, int(round(max(region.width, region.height) * 0.08)))
    box = clamp_crop(CropRect(region.top - margin, region.bottom + margin,
                              region.left - margin, region.right + margin), w, h)
    region_image = image.copy(QRect(box.left, box.top, box.width, box.height))
    model = _paper_background_model(region_image)
    if model is None:
        return None
    res = _sheet_fg_mask(
        region_image, region_image.width(), region_image.height(), 0, 0,
        _SHEET_DIFF_THRESHOLD, model["coef"], max_w=600)
    if res is None:
        return None
    fg, sw, sh = res
    hull = _convex_hull_of_mask(fg)
    if len(hull) < 3:
        return None
    best_area, best_deg = None, 0.0
    for deg in _np.arange(-5.0, 5.0001, 0.05):
        t = math.radians(float(deg))
        c, s = math.cos(t), math.sin(t)
        hx = hull[:, 0] * c - hull[:, 1] * s
        hy = hull[:, 0] * s + hull[:, 1] * c
        a = float((hx.max() - hx.min()) * (hy.max() - hy.min()))
        if best_area is None or a < best_area:
            best_area, best_deg = a, float(deg)
    angle = best_deg if abs(best_deg) >= 0.05 else 0.0
    rot = rotate_to_level(region_image, angle) if abs(angle) >= 0.01 else region_image
    model2 = _paper_background_model(rot)
    if model2 is None:
        return None
    res2 = _sheet_fg_mask(
        rot, rot.width(), rot.height(), 0, 0,
        _SHEET_DIFF_THRESHOLD, model2["coef"], max_w=800)
    if res2 is None:
        return None
    fg2, sw2, sh2 = res2
    ys2, xs2 = _np.where(fg2)
    if len(xs2) < 100:
        return None
    sx = rot.width() / float(sw2)
    sy = rot.height() / float(sh2)
    x0 = max(0, int(math.floor(float(xs2.min()) * sx)) - 2)
    y0 = max(0, int(math.floor(float(ys2.min()) * sy)) - 2)
    x1 = min(rot.width(), int(math.ceil(float(xs2.max() + 1) * sx)) + 2)
    y1 = min(rot.height(), int(math.ceil(float(ys2.max() + 1) * sy)) + 2)
    if x1 - x0 < 32 or y1 - y0 < 32:
        return None
    coef_t = tuple(tuple(float(v) for v in row) for row in model2["coef"])
    work = rot.copy(x0, y0, x1 - x0, y1 - y0)
    model_data = (rot.width(), rot.height(), _SHEET_DIFF_THRESHOLD, coef_t)
    return _geometry(work, CropRect(y0, y1, x0, x1), _ShapePlan("sheet", model_data),
                     angle=angle, source_box=box, orient="content")


def find_object_regions(image: QImage) -> list:
    """找出纯色/双色背景（白纸、蓝垫）上相互分离的多个对象，返回原图坐标区域。"""
    if _np is None:
        return []
    from PIL import Image as PILImage, ImageFilter as PILImageFilter
    w, h = image.width(), image.height()
    scale = min(1.0, _PRODUCT_ANALYZE_WIDTH / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    small = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    arr = _rgb_array(small).astype(_np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    # 蓝垫：高饱和蓝色；白纸：高亮低饱和。二者都可能是背景
    mat_like = (b - r > 35) & (g - r > 25) & (sat > 0.30)
    paper_like = (mx > 232) & (sat < 0.07)
    # 与图像边界连通的纸面 = 外围扫描台；被蓝垫/物体隔开的纸面（垫上的白纸/白卡）算前景
    fg = ~(mat_like | paper_like)
    seen = _np.zeros_like(paper_like, dtype=bool)
    stack = []
    for x in range(sw):
        for y in (0, sh - 1):
            if paper_like[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    for y in range(sh):
        for x in (0, sw - 1):
            if paper_like[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < sh and 0 <= nx < sw and paper_like[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                stack.append((ny, nx))
    fg |= paper_like & ~seen
    # 开运算去噪
    pil = PILImage.fromarray((fg * 255).astype(_np.uint8))
    pil = pil.filter(PILImageFilter.MinFilter(3)).filter(PILImageFilter.MaxFilter(3))
    fg = _np.asarray(pil) > 128
    # 填洞：从边界对背景洪泛，未到达的背景即物体内部空洞
    bg = ~fg
    reach = _np.zeros_like(bg, dtype=bool)
    stack = []
    for x in range(sw):
        for y in (0, sh - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    for y in range(sh):
        for x in (0, sw - 1):
            if bg[y, x] and not reach[y, x]:
                reach[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < sh and 0 <= nx < sw and bg[ny, nx] and not reach[ny, nx]:
                reach[ny, nx] = True
                stack.append((ny, nx))
    fg = fg | (bg & ~reach)
    # 连通域
    total = sw * sh
    seen2 = _np.zeros_like(fg, dtype=bool)
    boxes = []
    for y in range(sh):
        row = fg[y]
        for x in range(sw):
            if not row[x] or seen2[y, x]:
                continue
            queue = [(y, x)]
            seen2[y, x] = True
            min_x = max_x = x
            min_y = max_y = y
            area = 0
            while queue:
                cy, cx = queue.pop()
                area += 1
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < sh and 0 <= nx < sw and fg[ny, nx] and not seen2[ny, nx]:
                        seen2[ny, nx] = True
                        queue.append((ny, nx))
            if area < total * 0.004:
                continue
            # 贴着扫描边、又细又长的扫描仪边条不算商品
            if ((min_x <= 1 or max_x >= sw - 2) and (max_x - min_x + 1) < sw * 0.03) or \
                    ((min_y <= 1 or max_y >= sh - 2) and (max_y - min_y + 1) < sh * 0.03):
                continue
            boxes.append([min_x, min_y, max_x + 1, max_y + 1, area])
    if not boxes:
        return []
    # 合并 bbox 重叠或紧邻的碎片（同一张纸被图案切碎的情况）
    gap = min(sw, sh) * 0.004
    merged = True
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                # 两个体量相当的独立物体即使靠得近也不能合并（蓝垫上并排的卡片之间本来就有窄缝）
                if min(a[4], b[4]) > max(a[4], b[4]) * 0.30:
                    continue
                if (a[0] - gap <= b[2] and b[0] - gap <= a[2]
                        and a[1] - gap <= b[3] and b[1] - gap <= a[3]):
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]),
                                max(a[2], b[2]), max(a[3], b[3]), a[4] + b[4]]
                    boxes.pop(j)
                    merged = True
                    break
            if merged:
                break
    # 被更大组件 bbox 完全包住的小块（物体内部的花纹/文字）不算独立商品
    boxes.sort(key=lambda box: box[4], reverse=True)
    kept = []
    for box in boxes:
        if any(box[0] >= k[0] and box[1] >= k[1] and box[2] <= k[2] and box[3] <= k[3]
               for k in kept):
            continue
        kept.append(box)
    boxes = [box for box in kept if box[4] >= total * 0.008]
    if len(boxes) >= 2:
        # 单张满幅照片被亮天空/白底切出的小碎片：最大区域已覆盖画面主体、其余仅为小碎片时不拆
        big = boxes[0]
        others = boxes[1:]
        big_w = big[2] - big[0]
        big_h = big[3] - big[1]
        big_bbox = big_w * big_h
        other_bbox = sum((b[2] - b[0]) * (b[3] - b[1]) for b in others)
        if (big_bbox >= total * 0.62 and other_bbox <= big_bbox * 0.25
                and big_w >= sw * 0.80 and big_h >= sh * 0.80):
            boxes = [big]
    if not boxes:
        return []
    inv = 1.0 / scale
    return [clamp_crop(CropRect(
        max(0, int(box[1] * inv)), min(image.height(), int(box[3] * inv)),
        max(0, int(box[0] * inv)), min(image.width(), int(box[2] * inv))),
        image.width(), image.height()) for box in boxes]


def _is_dark_full_bleed(image: QImage) -> bool:
    """满幅深色织物/黑色画面：周边没有白纸可裁时保持整幅，只清角上白色扫描背景。"""
    if _np is None:
        return False
    w, h = image.width(), image.height()
    scale = min(1.0, 400.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    arr = _rgb_array(image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
    lum = arr.astype(_np.float32).mean(axis=2)
    return float(_np.median(lum)) < 125.0 and float((lum < 90.0).mean()) >= 0.55


def _white_border_alpha_image(image: QImage) -> Optional[QImage]:
    """把下缘/侧下缘连通的浅灰/白色扫描背景设为透明（黑色满幅衣物角落露出的扫描台/标签）。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    scale = min(1.0, 800.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    arr = _rgb_array(image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)).astype(_np.float32)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    # 黑布旁的扫描白底会被衣物遮成灰白（亮度可低至 90 左右），不能只认接近纯白的 228+。
    white = (lum > 85.0) & (sat < 0.18)
    seen = _np.zeros_like(white, dtype=bool)
    stack = []
    for x in range(sw):
        if white[sh - 1, x] and not seen[sh - 1, x]:
            seen[sh - 1, x] = True
            stack.append((sh - 1, x))
    y_start = int(sh * 0.55)
    for y in range(y_start, sh):
        for x in (0, sw - 1):
            if white[y, x] and not seen[y, x]:
                seen[y, x] = True
                stack.append((y, x))
    while stack:
        cy, cx = stack.pop()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < sh and 0 <= nx < sw and white[ny, nx] and not seen[ny, nx]:
                seen[ny, nx] = True
                stack.append((ny, nx))
    frac = float(seen.mean())
    if frac < 0.0002 or frac > 0.20:
        return None
    rgba = _np.zeros((sh, sw, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = _np.where(seen, 0, 255).astype(_np.uint8)
    small = QImage(rgba.data, sw, sh, sw * 4, QImage.Format_RGBA8888).copy()
    return small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def _garment_alpha_image(image: QImage) -> Optional[QImage]:
    """满幅浅色织物扫描（白 T 恤等）：按底部灰色扫描台渐变带逐列求边界，边界以下透明。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    if w <= 0 or h <= 0:
        return None
    scale = min(1.0, 800.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    arr = _rgb_array(image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)).astype(_np.float32)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    bg = (lum < 238.0) & (sat < 0.12)
    y_floor = int(sh * 0.80)
    yb = _np.full(sw, sh, dtype=_np.int32)
    for x in range(sw):
        y = sh - 1
        while y >= y_floor and bg[y, x]:
            y -= 1
        if y < sh - 1:
            yb[x] = y + 1
    # yb==sh 表示该列底部直接被织物占满（没有灰带），保留完整；
    # 低于 0.84h 的边界通常是左侧扫描阴影，并不能代表下摆位置，用中位数修复。
    good = yb >= int(sh * 0.84)
    med = int(_np.median(yb[good])) if bool(good.any()) else sh
    fixed = yb.copy()
    fixed[~good] = med
    k = max(1, int(round(sw * 0.015)))
    smooth = fixed.astype(_np.float32)
    for x in range(sw):
        smooth[x] = float(_np.median(fixed[max(0, x - k):min(sw, x + k + 1)]))
    yy = _np.arange(sh)[:, None]
    alpha = _np.where(yy < smooth[None, :], 255, 0).astype(_np.uint8)
    rgba = _np.zeros((sh, sw, 4), dtype=_np.uint8)
    rgba[:, :, :3] = 255
    rgba[:, :, 3] = alpha
    small = QImage(rgba.data, sw, sh, sw * 4, QImage.Format_RGBA8888).copy()
    return small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def _is_white_garment_scan(image: QImage, regions) -> bool:
    """白/浅色织物满幅扫描：大面积白底低饱和，下缘有横贯全幅的灰色扫描台带，且标准区域把印花切碎。"""
    if _np is None or not _is_paper_scan(image):
        return False
    if not regions or len(regions) < 3:
        return False
    w, h = image.width(), image.height()
    if any(r.width * r.height > w * h * 0.60 for r in regions):
        return False
    scale = min(1.0, 400.0 / max(1, w))
    sw = max(2, int(round(w * scale)))
    sh = max(2, int(round(h * scale)))
    arr = _rgb_array(image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)).astype(_np.float32)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    lum = arr.mean(axis=2)
    sat = (mx - mn) / _np.maximum(mx, 1.0)
    row_lum = _np.median(lum, axis=1)
    row_sat = _np.median(sat, axis=1)
    mid = slice(int(sh * 0.35), int(sh * 0.70))
    if float(_np.median(row_lum[mid])) < 240.0 or float(_np.median(row_sat[mid])) > 0.06:
        return False
    bottom = row_lum[int(sh * 0.95):]
    if not (160.0 <= float(_np.median(bottom)) <= 232.0):
        return False
    if float(_np.median(row_sat[int(sh * 0.95):])) > 0.08:
        return False
    gray_rows = float((row_lum[int(sh * 0.70):] < 238.0).mean())
    return gray_rows >= 0.08


def _garment_shape(image: QImage):
    """满幅白色衣物：整体保留为一件，仅把下缘灰色扫描台设为透明并裁掉透明外沿。"""
    masked = _apply_product_alpha(image, ("garment_bg",))
    bounds = _alpha_nonzero_bounds(masked)
    if bounds is None:
        return None
    x0, y0, x1, y1 = bounds
    if (x1 - x0) < image.width() * 0.8 or (y1 - y0) < image.height() * 0.55:
        return None
    return masked.copy(x0, y0, x1 - x0, y1 - y0), CropRect(y0, y1, x0, x1)


def _colored_sheet_geometry(image: QImage):
    """白纸上占大面积的彩色/米色矩形纸张（海报、色纸）：按色彩主体测倾角并紧裁整张。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    if w < 120 or h < 120:
        return None

    def color_mask(arr):
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        lum = arr.mean(axis=2)
        return ((mx - mn) > 10.0) & (lum > 120.0)

    sc = min(1.0, 1200.0 / w)
    sw = max(2, int(round(w * sc)))
    sh = max(2, int(round(h * sc)))
    arr = _rgb_array(image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)).astype(_np.float32)
    fg = _largest_mask_component(_paper_fg_postprocess(color_mask(arr)))
    frac = float(fg.mean())
    if frac < 0.25 or frac > 0.93:
        return None
    ys, xs = _np.where(fg)
    if len(xs) < 100:
        return None
    bw = int(xs.max() - xs.min() + 1)
    bh = int(ys.max() - ys.min() + 1)
    # 要求近实心矩形（填充率 ≥90%），避免把白底上的方形布贴/画片误当整页彩色纸张；
    # 既有 img236 / img237 必须继续走普通圆角商品流程。
    if bw < sw * 0.45 or bh < sh * 0.45 or frac < float(bw * bh) / float(sw * sh) * 0.90:
        return None
    hull = _convex_hull_of_mask(fg)
    if len(hull) < 3:
        return None
    ox = hull[:, 0] * (w / float(sw))
    oy = hull[:, 1] * (h / float(sh))
    best = None
    for deg in _np.arange(-10.0, 10.0001, 0.05):
        t = math.radians(float(deg))
        c, s = math.cos(t), math.sin(t)
        hx = ox * c - oy * s
        hy = ox * s + oy * c
        area = float((hx.max() - hx.min()) * (hy.max() - hy.min()))
        if best is None or area < best[0]:
            best = (area, float(deg))
    if best is None:
        return None
    angle = best[1]
    if abs(angle) < 0.05:
        angle = 0.0
    rot = rotate_to_level(image, angle) if abs(angle) >= 0.01 else image
    rs = rot.scaledToWidth(1200, Qt.SmoothTransformation)
    rw, rh = rs.width(), rs.height()
    rarr = _rgb_array(rs).astype(_np.float32)
    rfg = _largest_mask_component(_paper_fg_postprocess(color_mask(rarr)))
    rys, rxs = _np.where(rfg)
    if len(rxs) < 100:
        return None
    sx = rot.width() / float(rw)
    sy = rot.height() / float(rh)
    trim = 2
    x0 = max(0, int(math.floor(float(rxs.min()) * sx)) + trim)
    y0 = max(0, int(math.floor(float(rys.min()) * sy)) + trim)
    x1 = min(rot.width(), int(math.ceil(float(rxs.max() + 1) * sx)) - trim)
    y1 = min(rot.height(), int(math.ceil(float(rys.max() + 1) * sy)) - trim)
    if x1 - x0 < 32 or y1 - y0 < 32:
        return None
    work = rot.copy(x0, y0, x1 - x0, y1 - y0)
    return _geometry(work, CropRect(y0, y1, x0, x1), _ShapePlan("plain"),
                     angle=angle, orient="skip")


def _low_contrast_strip_geometry(image: QImage):
    """白纸上低对比细长纸带（手环/书签等）：用背景模型低阈值提取整条并透视拉正。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    model = _paper_background_model(image)
    if model is None:
        return None
    diff = _np.linalg.norm(model["arr"] - model["bg"], axis=2)
    fg = _largest_mask_component(diff > 2.5)
    sw, sh = model["sw"], model["sh"]
    frac = float(fg.mean())
    if frac < 0.025 or frac > 0.35:
        return None
    ys, xs = _np.where(fg)
    if len(xs) < 100:
        return None
    if (xs.min() <= 2 or ys.min() <= 2 or xs.max() >= sw - 3 or ys.max() >= sh - 3):
        return None
    if (xs.max() - xs.min() + 1) < sw * 0.30 or (ys.max() - ys.min() + 1) < sh * 0.30:
        return None
    hull = _convex_hull_of_mask(fg)
    if len(hull) < 3:
        return None
    ox = hull[:, 0] * (w / float(sw))
    oy = hull[:, 1] * (h / float(sh))

    def bounds_at(deg):
        t = math.radians(float(deg))
        c, s = math.cos(t), math.sin(t)
        hx = ox * c - oy * s
        hy = ox * s + oy * c
        return float(hx.min()), float(hx.max()), float(hy.min()), float(hy.max())

    best = None
    for deg in _np.arange(-85.0, 85.0001, 1.0):
        u0, u1, v0, v1 = bounds_at(deg)
        area = (u1 - u0) * (v1 - v0)
        if best is None or area < best[0]:
            best = (area, float(deg))
    if best is None:
        return None
    coarse = best[1]
    for deg in _np.arange(coarse - 1.0, coarse + 1.0001, 0.05):
        u0, u1, v0, v1 = bounds_at(deg)
        area = (u1 - u0) * (v1 - v0)
        if area < best[0]:
            best = (area, float(deg))
    deg = best[1]
    umin, umax, vmin, vmax = bounds_at(deg)
    if (umax - umin) > (vmax - vmin):
        deg += 90.0
        umin, umax, vmin, vmax = bounds_at(deg)
    short = min(umax - umin, vmax - vmin)
    long = max(umax - umin, vmax - vmin)
    if short < 32.0 or long < 120.0 or long / short < 3.0:
        return None
    sx_model = sw / float(w)
    sy_model = sh / float(h)
    rect_model_area = (umax - umin) * sx_model * (vmax - vmin) * sy_model
    if rect_model_area <= 1.0 or frac * sw * sh < rect_model_area * 0.45:
        return None
    t = math.radians(deg)
    c, s = math.cos(t), math.sin(t)
    inv = lambda u, v: (u * c + v * s, -u * s + v * c)
    quad = [inv(umin, vmin), inv(umax, vmin), inv(umax, vmax), inv(umin, vmax)]
    tw = max(1, int(round(umax - umin)))
    th = max(1, int(round(vmax - vmin)))
    warped = _warp_quad_to_rect(image, quad, tw, th)
    if warped is None:
        return None
    return _geometry(warped, CropRect(0, th, 0, tw), _ShapePlan("plain"),
                     quad=quad, orient="skip")


def _regions_overlap(a: CropRect, b: CropRect) -> bool:
    return a.left < b.right and b.left < a.right and a.top < b.bottom and b.top < a.bottom


def _longest_true_run(mask) -> tuple:
    best_start, best_end = 0, 0
    start = None
    n = len(mask)
    for i, val in enumerate(mask):
        if val and start is None:
            start = i
        if (not val or i == n - 1) and start is not None:
            end = i if not val else i + 1
            if end - start > best_end - best_start:
                best_start, best_end = start, end
            start = None
    return best_start, best_end


def _tall_overlap_geometry(image: QImage, region: CropRect, all_regions):
    """细长透明尺等：多区域外框重叠时，用局部背景模型隔离本件并补齐直条主体，避免夹带邻件。"""
    if _np is None:
        return None
    w, h = image.width(), image.height()
    margin = max(8, int(round(max(region.width, region.height) * 0.04)))
    box = clamp_crop(CropRect(region.top - margin, region.bottom + margin,
                              region.left - margin, region.right + margin), w, h)
    crop = image.copy(QRect(box.left, box.top, box.width, box.height))
    blanks = []
    painter = QPainter(crop)
    try:
        for other in all_regions:
            if other is region or (other.left == region.left and other.top == region.top
                                   and other.right == region.right and other.bottom == region.bottom):
                continue
            if not _regions_overlap(region, other):
                continue
            local = QRect(other.left - box.left, other.top - box.top,
                          other.width, other.height).intersected(QRect(0, 0, crop.width(), crop.height()))
            if local.width() > 0 and local.height() > 0:
                painter.fillRect(local, QColor(244, 245, 248))
                blanks.append((float(other.left - box.left), float(other.top - box.top),
                               float(other.right - box.left), float(other.bottom - box.top)))
    finally:
        painter.end()
    model = _paper_background_model(crop)
    if model is None:
        return None
    diff = _np.linalg.norm(model["arr"] - model["bg"], axis=2)
    fg = _paper_fg_postprocess(diff > 20.0)
    sh, sw = fg.shape
    seen = _np.zeros_like(fg, dtype=bool)
    candidates = []
    for y in range(sh):
        for x in range(sw):
            if not fg[y, x] or seen[y, x]:
                continue
            stack = [(y, x)]
            seen[y, x] = True
            pts = []
            min_x = max_x = x
            min_y = max_y = y
            while stack:
                cy, cx = stack.pop()
                pts.append((cy, cx))
                min_x = min(min_x, cx)
                max_x = max(max_x, cx)
                min_y = min(min_y, cy)
                max_y = max(max_y, cy)
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < sh and 0 <= nx < sw and fg[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            bw = max_x - min_x + 1
            bh = max_y - min_y + 1
            if len(pts) > sw * sh * 0.025 and bh > bw * 1.5:
                candidates.append((len(pts), min_x, min_y, max_x, max_y, pts))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    _area, min_x, min_y, max_x, max_y, pts = candidates[0]
    mask = _np.zeros((sh, sw), dtype=_np.uint8)
    ys = _np.array([p[0] for p in pts], dtype=_np.int32)
    xs = _np.array([p[1] for p in pts], dtype=_np.int32)
    mask[ys, xs] = 255
    from PIL import Image as PILImage, ImageDraw, ImageFilter
    col = _np.median(diff[int(sh * 0.25):int(sh * 0.85)], axis=0)
    xl, xr = _longest_true_run(col > 12.0)
    strip_small = None
    if xr - xl >= sw * 0.20 and xr - xl <= sw * 0.80:
        row = _np.median(diff[:, xl + 10:xr - 10], axis=1)
        yt, yb = _longest_true_run(row > 12.0)
        if yb - yt >= sh * 0.40 and yb - yt > (xr - xl) * 1.5:
            rad = max(4, int(round((xr - xl) * 0.05)))
            pil = PILImage.fromarray(mask)
            draw = ImageDraw.Draw(pil)
            draw.rounded_rectangle((xl, yt, xr - 1, yb - 1), radius=rad, fill=255)
            mask = _np.asarray(pil).copy()
            strip_small = (xl, yt, xr, yb, rad)
    if int(mask.max()) == 0:
        return None
    alpha_pil = PILImage.fromarray(mask).resize((crop.width(), crop.height()), PILImage.Resampling.BICUBIC)
    alpha = _np.asarray(alpha_pil.filter(ImageFilter.GaussianBlur(1.0)))
    ys2, xs2 = _np.where(alpha > 8)
    if len(xs2) == 0:
        return None
    x0, x1 = int(xs2.min()), int(xs2.max()) + 1
    y0, y1 = int(ys2.min()), int(ys2.max()) + 1
    inv = 1.0 / max(float(model["scale"]), 1e-6)
    coef_t = tuple(tuple(float(v) for v in row_) for row_ in model["coef"])
    strip = None
    if strip_small is not None:
        sx0, sy0, sx1, sy1, srad = strip_small
        strip = (float(sx0 * inv), float(sy0 * inv), float(sx1 * inv), float(sy1 * inv),
                 float(srad * inv))
    model_data = (crop.width(), crop.height(), 20.0, coef_t, strip, tuple(blanks))
    work = image.copy(box.left + x0, box.top + y0, x1 - x0, y1 - y0)
    return _geometry(work, CropRect(y0, y1, x0, x1), _ShapePlan("paper_cut", model_data),
                     source_box=box)


def _jpeg_sample_bytes(image: QImage) -> bytes:
    buf = QBuffer()
    if not buf.open(QIODevice.WriteOnly):
        return b""
    try:
        ok = image.save(buf, "JPEG", 88)
        return bytes(buf.data()) if ok else b""
    finally:
        buf.close()


def _orientation_samples(work: QImage, max_side: int = 900, *, full_text=False):
    """生成 4 个顺时针旋转角度的全图缩略与中心区域，供系统 OCR/人脸探测。"""
    if work.width() < 8 or work.height() < 8:
        return None
    base = work.scaled(max_side, max_side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    if base.isNull() or base.width() < 16 or base.height() < 16:
        return None
    samples = {}
    for cw in (0, 90, 180, 270):
        rot = (base.transformed(QTransform().rotate(cw), Qt.SmoothTransformation)
               if cw else base)
        rw, rh = rot.width(), rot.height()
        mx, my = int(rw * 0.14), int(rh * 0.14)
        cw_w, cw_h = rw - 2 * mx, rh - 2 * my
        if cw_w < 16 or cw_h < 16:
            return None
        center = rot.copy(mx, my, cw_w, cw_h)
        full_bytes = _jpeg_sample_bytes(rot)
        center_bytes = full_bytes if full_text else _jpeg_sample_bytes(center)
        if not full_bytes or not center_bytes:
            return None
        samples[cw] = {"full": full_bytes, "center": center_bytes}
    return samples


def _tapered_fabric_turn(work: QImage):
    """窄长布件：只有平整的素色开口与同色收尖端同时可见时才按开口朝上。"""
    if (_np is None or not work.hasAlphaChannel() or min(work.width(), work.height()) < 180
            or not 1.9 < max(work.width(), work.height()) / min(work.width(), work.height()) < 3.8):
        return None
    small = work.scaled(400, 400, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    rgba = small.convertToFormat(QImage.Format_RGBA8888)
    pixels = _np.frombuffer(rgba.constBits(), dtype=_np.uint8).reshape(rgba.height(), rgba.width(), 4)
    turn = 0
    if rgba.width() > rgba.height():
        pixels, turn = _np.rot90(pixels, -1), 90
    mask = pixels[:, :, 3] >= 128
    if not 0.64 < mask.mean() < 0.97:
        return None
    ends = []
    for part, visible in ((pixels, mask), (pixels[::-1], mask[::-1])):
        color = part[:40, :, :3][visible[:40]]
        if len(color) < 400:
            return None
        ends.append((visible[:10].mean(), visible[50:80].mean(),
                     _np.median(color, axis=0), color.std(axis=0).mean()))
    if _np.max(_np.abs(ends[0][2] - ends[1][2])) > 20:
        return None
    for side, (opening, body, color, spread) in enumerate(ends):
        tip, lower, _, other_spread = ends[1 - side]
        if (opening > 0.66 and body - opening < 0.2 and tip < 0.55 and lower - tip > 0.31
                and opening - tip > 0.2 and 4 < spread < 23 and other_spread > spread * 1.3
                and color.max() - color.min() > 10):
            return turn + 180 * side
    return None


def _contrast_direction(work):
    """把透明底合成到白纸上，增强低对比印刷后，以全幅复核小字和主体。"""
    try:
        from PIL import Image, ImageOps
        from gui_qt.scan_poster import preview_image
        from toolbox.image_orientation import detect_orientations
        from toolbox.scan_crop.l4_orientation import consistent_direction, text_evidence

        small = work.scaled(1350, 1350, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        rgba = small.convertToFormat(QImage.Format_RGBA8888)
        source = Image.frombytes("RGBA", rgba.size().toTuple(), bytes(rgba.constBits()))
        paper = Image.new("RGB", source.size, "white")
        paper.paste(source, mask=source.getchannel("A"))
        high = preview_image(ImageOps.autocontrast(paper.convert("L"), cutoff=1))
        samples = []
        for side in (730, 1250):
            encoded = _orientation_samples(high, side, full_text=True)
            result = detect_orientations(encoded) if encoded else None
            if not result or not any(r.get("faces") or text_evidence(r.get("text"))
                                     for r in result.values()):
                return None, False
            size = high.size().scaled(side, side, Qt.KeepAspectRatio)
            samples.append((size.width(), size.height(), result))
        return consistent_direction(samples)
    except (ImportError, OSError, ValueError, AttributeError, TypeError, RuntimeError):
        return None, False


def _orientation_evidence(work, kind):
    """按真实旋转尺寸归一化人脸。小脸、低置信和贴纸另用全画面复核。"""
    from toolbox.scan_crop.l4_orientation import choose_direction, face_evidence, text_evidence
    w, h = work.width(), work.height()
    if min(w, h) < 48 or max(w, h) < 240:
        return None, False, set()
    established = (kind in ("ellipse", "contour", "paper_bg")
                   or (kind in ("full", "rounded", "rounded4") and w > 1.12 * h))
    observations = []
    supported = set()
    sizes = (900, 540, 720) if kind == "ellipse" else (900, 540)
    for i, side in enumerate(sizes):
        samples = _orientation_samples(work, side, full_text=i > 0)
        if samples is None:
            break
        try:
            from toolbox.image_orientation import detect_orientations
            result = detect_orientations(samples)
        except Exception:
            result = None
        if not result:
            break  # 平台不可用或调用失败，不重复启动进程。
        text, faces = {}, {}
        size = work.size().scaled(side, side, Qt.KeepAspectRatio)
        for cw in (0, 90, 180, 270):
            entry = result.get(cw, {})
            rw, rh = size.toTuple()
            if cw in (90, 270):
                rw, rh = rh, rw
            text[cw] = text_evidence(entry.get("text", ""))
            faces[cw] = face_evidence(entry.get("faces", []), rw, rh)
            if faces[cw] >= 0.002:
                supported.add(cw)
        observations.append((text, faces))
        angle, by_text = choose_direction(observations, allow_single_face=established, sheet=kind == "sheet")
        if angle is not None and (i or kind != "sheet"):
            if i or not by_text or text[angle] >= 11 or max(faces.values()) < .006 or faces[angle] > .006:
                break
        if (not any(text.values()) and not supported and kind not in ("ellipse", "sheet", "poster")
                and min(w, h) < 1200 and max(w, h) < 2400):
            break
    angle, by_text = choose_direction(observations, allow_single_face=established, sheet=kind == "sheet")
    # 印刷文字可能属于道具。仅在两次独立复核都找到同一张主脸时才推翻文字判向。
    conflict = by_text and supported and angle not in supported
    if observations and (angle is None or conflict or (kind == "sheet" and not by_text)):
        verified, text_confirmed = _contrast_direction(work)
        if verified is not None:
            if angle is None or (kind == "sheet" and not by_text):
                return verified, text_confirmed, {verified}
            if conflict and not text_confirmed and verified in supported:
                return verified, False, {verified}
    return angle, by_text, supported


def _sheet_turns(pieces):
    """同页同规格贴纸：有方向冲突时仅在另一张有文字且本张也有该方向人脸时采信。"""
    measured = {}
    for i, piece in enumerate(pieces):
        if piece.get("_orient") == "content" and piece["shape"][0] == "sheet":
            work = piece["work"]
            measured[i] = (*_orientation_evidence(work, "sheet"), work.width(), work.height())
    turns = {}
    for i, (turn, has_text, supported, w, h) in measured.items():
        if not has_text and len(supported) > 1:
            turn = None
        if turn is None and supported:
            peers = {a for a, text, _, pw, ph in measured.values()
                     if text and a is not None and abs(pw - w) <= 0.1 * w and abs(ph - h) <= 0.1 * h}
            if len(peers) == 1 and peers <= supported:
                turn = next(iter(peers))
        turns[i] = turn or 0
    return turns


def _detect_piece_orientation(work: QImage, shape):
    """四向判定，保留可回放的顺时针角度与逆时针细调。"""
    kind = shape[0] if shape else ""
    if kind not in ("paper_bg", "full", "rounded", "rounded4", "ellipse", "contour",
                    "paper_obj", "sheet", "garment_bg", "white_border", "poster"):
        return 0, 0.0
    if kind in ("paper_obj", "contour"):
        fabric = _tapered_fabric_turn(work)
        if fabric is not None:
            return fabric, 0.0
    angle, by_text, _ = _orientation_evidence(work, kind)
    tilt = 0.0
    if by_text and (kind == "paper_bg" or (kind in ("full", "rounded", "rounded4", "contour")
                                          and work.width() > work.height() * 1.12)):
        tilt = _detect_text_tilt_ccw(_rotate_quarter_turn(work, angle))
    return angle or 0, float(tilt)


def _detect_text_tilt_ccw(work: QImage) -> float:
    """对文字行做小角度水平投影锐度搜索，返回需要逆时针旋转的角度（度）。"""
    if _np is None or work.width() < 64 or work.height() < 64:
        return 0.0
    try:
        from PIL import Image as PILImage
    except Exception:
        return 0.0
    try:
        sw = min(480, work.width())
        sh = max(2, int(round(work.height() * sw / max(1, work.width()))))
        small = work.scaled(sw, sh, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        arr = _rgb_array(small).astype(_np.float32)
        gray = arr.mean(axis=2)
        gy = _np.abs(gray[2:, :] - gray[:-2, :])
        gy = _np.pad(gy, ((1, 1), (0, 0)), mode="constant")
        grad_img = PILImage.fromarray(_np.clip(gy * 3.0, 0, 255).astype(_np.uint8))
        best_score = -1.0
        best_angle = 0.0
        zero_score = 0.0
        for i in range(-16, 17):
            angle = i * 0.25
            rotated = grad_img.rotate(angle, resample=PILImage.Resampling.BILINEAR, expand=True)
            ra = _np.asarray(rotated, dtype=_np.float32)
            prof = ra.mean(axis=1)
            score = float(((prof[:-1] - prof[1:]) ** 2).mean())
            if abs(angle) < 1e-6:
                zero_score = score
            if score > best_score:
                best_score, best_angle = score, angle
        if abs(best_angle) < 0.25:
            return 0.0
        if zero_score > 0 and best_score < zero_score * 1.15:
            return 0.0
        return float(best_angle)
    except Exception:
        return 0.0


def _rotate_quarter_turn(work: QImage, clock_degrees: int) -> QImage:
    turn = int(clock_degrees) % 360
    if turn not in (0, 90, 180, 270) or turn == 0:
        return work
    out = work.transformed(QTransform().rotate(turn), Qt.SmoothTransformation)
    return out if not out.isNull() else work


def _rotate_and_crop_inscribed(work: QImage, angle_qt: float) -> QImage:
    """按 Qt 角度绕中心旋转后裁掉四角空边，保留旋转矩形内接区域。"""
    if abs(angle_qt) < 0.05:
        return work
    w, h = work.width(), work.height()
    mapped = QTransform().rotate(angle_qt).mapRect(QRectF(0, 0, w, h))
    cw_canvas = max(1, math.ceil(mapped.width()))
    ch_canvas = max(1, math.ceil(mapped.height()))
    rotated = QImage(cw_canvas, ch_canvas, QImage.Format_ARGB32_Premultiplied)
    rotated.fill(_border_fill_color(work))
    painter = QPainter(rotated)
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.translate(cw_canvas / 2.0, ch_canvas / 2.0)
        painter.rotate(angle_qt)
        painter.translate(-w / 2.0, -h / 2.0)
        painter.drawImage(0, 0, work)
    finally:
        painter.end()
    theta = math.radians(abs(angle_qt))
    cw = int(math.floor(w * math.cos(theta) - h * math.sin(theta))) - 4
    ch = int(math.floor(h * math.cos(theta) - w * math.sin(theta))) - 4
    if cw < 32 or ch < 32 or cw > rotated.width() or ch > rotated.height():
        return work
    x = (rotated.width() - cw) // 2
    y = (rotated.height() - ch) // 2
    return rotated.copy(x, y, cw, ch)


def _detect_halo_inset(work: QImage):
    """检测四边浅色抗锯齿残边并返回需要裁掉的 (left, top, right, bottom)。"""
    if _np is None or work.width() < 64 or work.height() < 64:
        return (0, 0, 0, 0)
    w, h = work.width(), work.height()
    limit = min(24, max(4, int(round(min(w, h) * 0.012))))
    ref_n = max(12, limit)
    sample = limit + ref_n
    if sample > min(w, h) // 3:
        return (0, 0, 0, 0)

    def side_inset(strip_arr):
        # strip_arr: (inward, along, 3)
        arr = strip_arr.astype(_np.float32)
        if arr.shape[0] < sample or arr.shape[1] < 8:
            return 0, 255.0, 1.0
        along = arr[:, int(arr.shape[1] * 0.10):int(arr.shape[1] * 0.90)]
        lum = along.mean(axis=2).mean(axis=1)
        mx = along.max(axis=2).mean(axis=1)
        mn = along.min(axis=2).mean(axis=1)
        sat = (mx - mn) / _np.maximum(mx, 1.0)
        outer_lum, outer_sat = float(lum[0]), float(sat[0])
        inner = arr[limit:limit + ref_n]
        target_lum = float(inner.mean())
        inner_mx = inner.max(axis=2)
        inner_mn = inner.min(axis=2)
        target_sat = float(((inner_mx - inner_mn) / _np.maximum(inner_mx, 1.0)).mean())
        if outer_sat > 0.12 or outer_lum >= 245.0 or outer_lum < 185.0:
            return 0, outer_lum, outer_sat
        if target_lum > 215.0 and target_sat < 0.05:
            return 0, outer_lum, outer_sat
        if (outer_lum - target_lum < 5.0
                and target_sat - outer_sat < 0.04):
            return 0, outer_lum, outer_sat
        k = 0
        while k < limit:
            lv, sv = float(lum[k]), float(sat[k])
            if abs(lv - target_lum) <= 8.0 and abs(sv - target_sat) <= 0.035:
                break
            if sv > max(0.24, target_sat + 0.08):
                break
            k += 1
        return k, outer_lum, outer_sat

    try:
        y0, hh = int(h * 0.15), max(2, int(h * 0.70))
        x0, ww = int(w * 0.15), max(2, int(w * 0.70))

        def strip_vertical(x, flip):
            crop = work.copy(x, y0, sample, hh)
            arr = _rgb_array(crop).transpose(1, 0, 2)
            return arr[::-1] if flip else arr

        def strip_horizontal(y, flip):
            crop = work.copy(x0, y, ww, sample)
            arr = _rgb_array(crop)
            return arr[::-1] if flip else arr

        left, l_lum, l_sat = side_inset(strip_vertical(0, False))
        right, r_lum, r_sat = side_inset(strip_vertical(w - sample, True))
        top, t_lum, t_sat = side_inset(strip_horizontal(0, False))
        bottom, b_lum, b_sat = side_inset(strip_horizontal(h - sample, True))
        # 任一边本身是极亮中性白（如带完整白卡边的印刷品）时，说明亮边属于卡片自身，
        # 不对其余边做残边裁切，避免把卡片白边裁出不均匀缺口。
        if any(lum >= 245.0 and sat <= 0.05 for lum, sat in (
                (l_lum, l_sat), (r_lum, r_sat), (t_lum, t_sat), (b_lum, b_sat))):
            return (0, 0, 0, 0)
    except Exception:
        return (0, 0, 0, 0)
    if w - left - right < 32 or h - top - bottom < 32:
        return (0, 0, 0, 0)
    return (int(left), int(top), int(right), int(bottom))


def _apply_piece_postprocess(work: QImage, halo_inset=None, quarter_turn: int = 0,
                             fine_tilt: float = 0.0) -> QImage:
    out = _rotate_quarter_turn(work, quarter_turn)
    if abs(fine_tilt) >= 0.25:
        # Qt 正角度为顺时针；fine_tilt 为逆时针角度。
        out = _rotate_and_crop_inscribed(out, -float(fine_tilt))
    if halo_inset:
        left, top, right, bottom = (int(v) for v in halo_inset)
        if left or top or right or bottom:
            nw = out.width() - left - right
            nh = out.height() - top - bottom
            if nw >= 32 and nh >= 32:
                out = out.copy(left, top, nw, nh)
    return out


def _extend_region_light_print(image: QImage, rect, limits):
    """多件拆分时把区域边界向外补到浅色/彩色印刷边缘，避免票根花边/书法被阈值切掉。"""
    if _np is None:
        return rect
    try:
        w, h = image.width(), image.height()
        scale = min(1.0, 1200.0 / max(1, max(w, h)))
        sw = max(2, int(round(w * scale)))
        sh = max(2, int(round(h * scale)))
        small = (image if scale >= 1.0
                 else image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
        arr = _rgb_array(small).astype(_np.float32)
        mx = arr.max(axis=2)
        mn = arr.min(axis=2)
        mask = ((mx - mn) / _np.maximum(mx, 1.0)) > 0.055
        x0 = max(0, min(sw - 1, int(round(rect.left * scale))))
        x1 = max(x0 + 1, min(sw, int(round(rect.right * scale))))
        y0 = max(0, min(sh - 1, int(round(rect.top * scale))))
        y1 = max(y0 + 1, min(sh, int(round(rect.bottom * scale))))
        pad = max(4, int(round(max(rect.width, rect.height) * 0.08 * scale)))
        gap = 6
        lim_top, lim_bottom, lim_left, lim_right = limits
        lim_l = max(0, int(round(lim_left * scale)))
        lim_r = min(sw - 1, int(round(lim_right * scale)))
        lim_t = max(0, int(round(lim_top * scale)))
        lim_b = min(sh - 1, int(round(lim_bottom * scale)))

        def scan_cols(start, stop, step):
            last = None
            blank = 0
            for x in range(start, stop + step, step):
                if x < 0 or x >= sw:
                    break
                if float(mask[y0:y1, x].mean()) > 0.006:
                    last = x
                    blank = 0
                else:
                    blank += 1
                    if blank > gap:
                        break
            return last

        right_last = scan_cols(x1, min(lim_r, x1 + pad), 1)
        left_last = scan_cols(x0 - 1, max(lim_l, x0 - pad), -1)
        nx0 = x0 if left_last is None else max(lim_l, left_last - 1)
        nx1 = x1 if right_last is None else min(lim_r + 1, right_last + 2)

        def scan_rows(start, stop, step):
            last = None
            blank = 0
            for y in range(start, stop + step, step):
                if y < 0 or y >= sh:
                    break
                if float(mask[y, nx0:nx1].mean()) > 0.006:
                    last = y
                    blank = 0
                else:
                    blank += 1
                    if blank > gap:
                        break
            return last

        bottom_last = scan_rows(y1, min(lim_b, y1 + pad), 1)
        top_last = scan_rows(y0 - 1, max(lim_t, y0 - pad), -1)
        ny0 = y0 if top_last is None else max(lim_t, top_last - 1)
        ny1 = y1 if bottom_last is None else min(lim_b + 1, bottom_last + 2)
        inv = 1.0 / scale
        return clamp_crop(CropRect(
            max(0, int(round(ny0 * inv))),
            min(h, int(round(ny1 * inv))),
            max(0, int(round(nx0 * inv))),
            min(w, int(round(nx1 * inv)))), w, h)
    except Exception:
        return rect


def _apply_model_alpha(work: QImage, packed) -> QImage:
    """Apply a precomputed model matte in final upright coordinates."""
    if _np is None or not packed:
        return work
    try:
        from toolbox.scan_crop_models import unpack_alpha
        w, h, raw = unpack_alpha(packed)
        if w <= 0 or h <= 0 or work.width() <= 0 or work.height() <= 0:
            return work
        alpha = _np.frombuffer(raw, dtype=_np.uint8).reshape(h, w)
        rgba = _np.empty((h, w, 4), dtype=_np.uint8)
        rgba[:, :, 0:3] = 255
        rgba[:, :, 3] = alpha
        mask = QImage(rgba.tobytes(), w, h, w * 4, QImage.Format_ARGB32).copy()
        if mask.size() != work.size():
            mask = mask.scaled(work.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        out = work.convertToFormat(QImage.Format_ARGB32)
        painter = QPainter(out)
        painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        painter.drawImage(0, 0, mask)
        painter.end()
        return out
    except Exception:
        return work


def _model_context_input(image: QImage, piece: dict):
    """返回带真实纸面留白的模型输入及映射方式，避免把紧裁件直接交给模型。"""
    if image is None or image.isNull():
        return None
    source = piece.get("source_box")
    if source is None:
        return None
    try:
        sw, sh = int(source.width), int(source.height)
        if sw <= 0 or sh <= 0:
            return None
        region = image.copy(QRect(int(source.left), int(source.top), sw, sh))
        if region.isNull():
            return None
        quad = piece.get("quad")
        if quad is not None:
            warp = piece.get("warp_size")
            if isinstance(warp, QSize) and warp.width() > 0 and warp.height() > 0:
                return {"image": region, "mode": "quad", "quad": quad,
                        "warp": (warp.width(), warp.height())}
            return None
        wb = piece.get("work_box")
        if wb is None:
            return None
        angle = float(piece.get("angle") or 0.0)
        rot = rotate_to_level(region, angle) if abs(angle) >= 0.01 else region
        width, height = int(wb.width), int(wb.height)
        if width <= 0 or height <= 0:
            return None
        margin = max(24, int(round(max(width, height) * 0.025)))
        x0 = max(0, int(wb.left) - margin)
        y0 = max(0, int(wb.top) - margin)
        x1 = min(rot.width(), int(wb.right) + margin)
        y1 = min(rot.height(), int(wb.bottom) + margin)
        ix, iy = int(wb.left) - x0, int(wb.top) - y0
        if ix < 0 or iy < 0 or ix + width > x1 - x0 or iy + height > y1 - y0:
            return None
        tile = rot.copy(QRect(x0, y0, x1 - x0, y1 - y0))
        if tile.isNull():
            return None
        return {"image": tile, "mode": "crop", "crop": (ix, iy, width, height)}
    except Exception:
        return None


def _model_refine_piece(piece: dict, image: QImage = None):
    """Replace non-circular piece alpha with model matte; keep script on failure."""
    shape = piece.get("shape") or ()
    work = piece.get("work")
    if not shape or work is None or work.isNull() or _np is None:
        return
    kind = shape[0]
    if kind not in ("rounded", "rounded4", "contour", "paper_obj"):
        return
    try:
        from toolbox import scan_crop_models
        if not scan_crop_models.available():
            return
        context = _model_context_input(image, piece) if image is not None else None
        if context is not None:
            model_q = context["image"]
            rgb = model_q.convertToFormat(QImage.Format_RGB888)
            bpl = rgb.bytesPerLine()
            arr = _np.frombuffer(rgb.constBits(), dtype=_np.uint8).reshape(
                rgb.height(), bpl)[:, :rgb.width() * 3].reshape(
                rgb.height(), rgb.width(), 3).copy()
            refined = scan_crop_models.refine_alpha(arr, kind)
            if refined is None:
                return
            alpha, _name = refined
            if alpha.shape[:2] != (model_q.height(), model_q.width()):
                return
            if context["mode"] == "quad":
                rgba = _np.empty((model_q.height(), model_q.width(), 4), dtype=_np.uint8)
                rgba[:, :, :3] = 255
                rgba[:, :, 3] = alpha
                mask_src = QImage(rgba.tobytes(), model_q.width(), model_q.height(),
                                  model_q.width() * 4, QImage.Format_RGBA8888).copy()
                ww, wh = context["warp"]
                mask_img = _warp_quad_to_rect(mask_src, context["quad"], ww, wh)
                if mask_img is None:
                    return
            else:
                ix, iy, iw, ih = context["crop"]
                alpha = alpha[iy:iy + ih, ix:ix + iw]
                rgba = _np.empty((ih, iw, 4), dtype=_np.uint8)
                rgba[:, :, :3] = 255
                rgba[:, :, 3] = alpha
                mask_img = QImage(rgba.tobytes(), iw, ih, iw * 4,
                                  QImage.Format_RGBA8888).copy()
            mask_img = _apply_piece_postprocess(
                mask_img, piece.get("halo_inset"),
                int(piece.get("quarter_turn") or 0),
                float(piece.get("fine_tilt") or 0.0))
            if (mask_img.width() != work.width()
                    or mask_img.height() != work.height()):
                return
            mask_img = mask_img.convertToFormat(QImage.Format_RGBA8888)
            mpl = mask_img.bytesPerLine()
            mbuf = _np.frombuffer(mask_img.constBits(), dtype=_np.uint8).reshape(
                mask_img.height(), mpl)[:, :mask_img.width() * 4].reshape(
                mask_img.height(), mask_img.width(), 4)
            packed = scan_crop_models.pack_alpha(mbuf[:, :, 3].copy())
        else:
            rgb = work.convertToFormat(QImage.Format_RGB888)
            bpl = rgb.bytesPerLine()
            arr = _np.frombuffer(rgb.constBits(), dtype=_np.uint8).reshape(
                rgb.height(), bpl)[:, :rgb.width() * 3].reshape(
                rgb.height(), rgb.width(), 3).copy()
            refined = scan_crop_models.refine_alpha(arr, kind)
            if refined is None:
                return
            alpha, _name = refined
            packed = scan_crop_models.pack_alpha(alpha)
        piece["work"] = _apply_model_alpha(work, packed)
        piece["model_alpha"] = packed
        piece["model_name"] = _name
        # 异形件在模型清理前常因纸底干扰判断不出朝向；清掉透明区残留纸色后再判一次。
        if (kind == "contour" and not piece.get("halo_inset")
                and int(piece.get("quarter_turn") or 0) == 0
                and abs(float(piece.get("fine_tilt") or 0.0)) < 0.25):
            cleaned = piece["work"].convertToFormat(QImage.Format_RGBA8888)
            pl = cleaned.bytesPerLine()
            pbuf = _np.frombuffer(cleaned.constBits(), dtype=_np.uint8).reshape(
                cleaned.height(), pl)[:, :cleaned.width() * 4].reshape(
                cleaned.height(), cleaned.width(), 4).copy()
            pbuf[pbuf[:, :, 3] == 0, :3] = 0
            probe = QImage(pbuf.tobytes(), cleaned.width(), cleaned.height(),
                           cleaned.width() * 4, QImage.Format_RGBA8888).copy()
            probe = probe.convertToFormat(QImage.Format_ARGB32)
            turn, tilt = _detect_piece_orientation(probe, shape)
            if turn or abs(tilt) >= 0.25:
                turned = _apply_piece_postprocess(cleaned, None, turn, tilt)
                ww, hh, raw = scan_crop_models.unpack_alpha(packed)
                alpha = _np.frombuffer(raw, dtype=_np.uint8).reshape(hh, ww)
                rgba = _np.empty((hh, ww, 4), dtype=_np.uint8)
                rgba[:, :, :3] = 255
                rgba[:, :, 3] = alpha
                mask_img = QImage(rgba.tobytes(), ww, hh, ww * 4,
                                  QImage.Format_RGBA8888).copy()
                mask_img = _apply_piece_postprocess(mask_img, None, turn, tilt)
                mask_img = mask_img.convertToFormat(QImage.Format_RGBA8888)
                mpl = mask_img.bytesPerLine()
                mbuf = _np.frombuffer(mask_img.constBits(), dtype=_np.uint8).reshape(
                    mask_img.height(), mpl)[:, :mask_img.width() * 4].reshape(
                    mask_img.height(), mask_img.width(), 4)
                piece["work"] = turned
                piece["model_alpha"] = scan_crop_models.pack_alpha(mbuf[:, :, 3].copy())
                piece["quarter_turn"] = int(turn)
                piece["fine_tilt"] = float(tilt)
    except Exception:
        return


def _alpha_visible_bbox(image: QImage) -> Optional[CropRect]:
    """按行列归约，避免为满幅织物的每个可见像素生成两份坐标。"""
    bounds = _alpha_nonzero_bounds(image)
    if bounds is None:
        return None
    x0, y0, x1, y1 = bounds
    return CropRect(y0, y1, x0, x1)


def _alpha_opaque_fraction(image: QImage) -> float:
    """粗略统计可见主体占比（alpha > 128），用于校验背景模型轮廓是否漏掉大半件。"""
    if _np is None or image is None or image.isNull():
        return 0.0
    q = image.convertToFormat(QImage.Format_RGBA8888)
    buf = _np.frombuffer(q.constBits(), dtype=_np.uint8).reshape(
        q.height(), q.bytesPerLine())[:, :q.width() * 4].reshape(
        q.height(), q.width(), 4)
    if buf.size == 0:
        return 0.0
    return float((buf[:, :, 3] > 128).mean())


def _paper_region_is_tall_soft_sheet(region: CropRect, w: int, h: int) -> bool:
    """窄长且占幅较大的纸面单件（布套、枕套等柔性织物）走背景轮廓裁剪。"""
    if w <= 0 or h <= 0:
        return False
    area = region.width * region.height / float(w * h)
    aspect = max(region.width, region.height) / max(1.0, float(min(region.width, region.height)))
    return area >= 0.30 and aspect >= 2.1


def _rough_touches_page_edge(rough: CropRect, w: int, h: int) -> bool:
    """粗检框贴住至少两条页面边缘，视为铺满整页的连续薄片/织物。"""
    mx = max(2, int(round(w * 0.015)))
    my = max(2, int(round(h * 0.015)))
    touches = ((rough.left <= mx) + (rough.top <= my)
               + (rough.right >= w - mx) + (rough.bottom >= h - my))
    return touches >= 2


def _textile_shape(work: QImage, box: CropRect, *, dark: bool):
    """整页织物在原始内容上探测白边，按裁紧的新框重新生成最终透明度。"""
    probe = _apply_product_alpha(work, ("white_border",))
    vis = _alpha_visible_bbox(probe)
    if vis is not None and vis.width >= 32 and vis.height >= 32:
        base_area = box.width * box.height
        if dark or 0.75 * base_area <= vis.width * vis.height < 0.98 * base_area:
            work, box = _focus_crop(work, box, vis)
            return work, box, ("white_border",)
    return work, box, ("white_border",) if dark else ("full",)


def _page_routes(image: QImage) -> list[_PageRoute]:
    """L1 按原优先级提出整页或分件方案。几何失败时由 L2 选择下一组。"""
    regions = find_object_regions(image)
    if not regions:
        return []
    w, h = image.width(), image.height()
    paper_scan = _is_paper_scan(image)
    routes = []
    if len(regions) >= 2 and _is_white_garment_scan(image, regions):
        # 白色 T 恤等满幅浅色织物：印花只是衣身的一部分，不能当独立小商品拆开。
        routes.append(_PageRoute("garment"))
    if len(regions) >= 2:
        # 多张浅色薄片（贴纸背卡等）常被单色阈值切碎或漏检；若背景模型能识别出
        # 更大且完整的薄片区域，且标准区域只覆盖其中一部分，则改按整张薄片输出。
        sheet_regions = _paper_sheet_regions(image)
        if sheet_regions and _regions_fragment_sheets(regions, sheet_regions):
            routes.append(_PageRoute("sheets", tuple(sheet_regions)))
    single_small = (len(regions) == 1
                    and (regions[0].width * regions[0].height < w * h * 0.60
                         or regions[0].width < w * 0.55
                         or regions[0].height < h * 0.55))
    paper_regions = _paper_object_regions(image) if paper_scan else []
    if paper_scan and len(regions) == 1:
        r0 = regions[0]
        if not (r0.width >= w * 0.95 and r0.height >= h * 0.95):
            routes.append(_PageRoute("colored"))
        if single_small:
            routes.append(_PageRoute("strip"))
        # 浅灰/白纸渐变背景上的单件物体：标准流程把整页当单个对象时，
        # 用背景模型提取真实物体轮廓（保留螺旋环等突出部），避免整页不裁切。
        r0_full = r0.width >= w * 0.97 and r0.height >= h * 0.97
        if paper_regions and len(paper_regions) == 1 and any(
                r.width * r.height < w * h * 0.80 for r in paper_regions):
            if r0_full or _paper_region_is_tall_soft_sheet(paper_regions[0], w, h):
                routes.append(_PageRoute("paper_object", tuple(paper_regions), check_opacity=not r0_full))
        elif len(paper_regions) > 1 and r0_full:
            # 满页织物/毛巾：印花会被背景模型拆成若干碎片，不能当多件商品拆分。
            rough = find_product_bounds(image)
            if rough is not None and _rough_touches_page_edge(rough, w, h):
                routes.append(_PageRoute("textile", (rough,)))

    if paper_regions:
        paper_regions = sorted(paper_regions, key=lambda r: (r.top, r.left))
        if _prefer_paper_regions(regions, paper_regions):
            routes.append(_PageRoute("paper_regions", tuple(paper_regions)))

    if len(regions) == 1:
        # 小件只取该区域；接近满幅的扫描保留整图以定位边线与透视四角。
        routes.append(_PageRoute("products", tuple(regions) if single_small else ()))
    else:
        routes.append(_PageRoute("products", tuple(_expand_product_regions(image, regions))))
    return routes


def _prefer_paper_regions(regions, paper_regions) -> bool:
    if len(paper_regions) > len(regions):
        return True
    if len(paper_regions) != len(regions) or len(regions) < 2:
        return False
    # 浅色外缘或透明边被标准阈值截断时选用更完整的纸面框。
    for r in regions:
        rc_x, rc_y = (r.left + r.right) * 0.5, (r.top + r.bottom) * 0.5
        p = min(paper_regions, key=lambda q: abs((q.left + q.right) * 0.5 - rc_x)
                + abs((q.top + q.bottom) * 0.5 - rc_y))
        if (p.width * p.height > r.width * r.height * 1.15
                or p.width > r.width * 1.10 or p.height > r.height * 1.10):
            return True
    return False


def _expand_product_regions(image, regions):
    w, h = image.width(), image.height()
    for idx, region in enumerate(regions):
        lim_left, lim_top, lim_right, lim_bottom = 0, 0, w, h
        for j, other in enumerate(regions):
            if j == idx:
                continue
            if other.right <= region.left:
                lim_left = max(lim_left, int((other.right + region.left) / 2))
            elif other.left >= region.right:
                lim_right = min(lim_right, int((other.left + region.right) / 2))
            if other.bottom <= region.top:
                lim_top = max(lim_top, int((other.bottom + region.top) / 2))
            elif other.top >= region.bottom:
                lim_bottom = min(lim_bottom, int((other.top + region.bottom) / 2))
        yield _extend_region_light_print(
            image, region, (lim_top, lim_bottom, lim_left, lim_right))


def _opaque_scan(image: QImage) -> QImage:
    """Qt 对有无 alpha 的缩放、透视插值不同。只规范化确实完全不透明的扫描。"""
    if (_np is not None and image.format() in (QImage.Format_ARGB32, QImage.Format_ARGB32_Premultiplied)
            and not image.isNull()):
        data = _np.frombuffer(image.constBits(), dtype=_np.uint32)
        rows = data.reshape(image.height(), image.bytesPerLine() // 4)[:, :image.width()]
        if rows.min() >= 0xff000000:
            return image.convertToFormat(QImage.Format_RGB32)
    return image


def _scan_layer_page(context, pieces):
    if context.image is None or context.image.isNull():
        return []
    image = _opaque_scan(context.image)
    routes = _page_routes(image)
    return [dict(work=image, _routes=tuple(routes))] if routes else []


def _region_geometry(image, region, *, paper_regions=()):
    if paper_regions and region.height > 1.5 * region.width and any(
            other is not region and _regions_overlap(region, other) for other in paper_regions):
        custom = _tall_overlap_geometry(image, region, paper_regions)
        if custom is not None:
            return custom
    minimum, ratio = (8, 0.04) if paper_regions else (6, 0.02)
    margin = max(minimum, int(round(max(region.width, region.height) * ratio)))
    box = clamp_crop(CropRect(region.top - margin, region.bottom + margin,
                              region.left - margin, region.right + margin),
                     image.width(), image.height())
    region_image = image.copy(QRect(box.left, box.top, box.width, box.height))
    piece = _product_geometry(region_image, allow_full_bleed=False)
    if piece is not None:
        piece["source_box"] = box
    return piece


def _route_geometry(image, route: _PageRoute) -> list:
    kind, regions = route.kind, route.regions
    if kind == "garment":
        box = CropRect(0, image.height(), 0, image.width())
        piece = _geometry(image, box, _ShapePlan("garment"), orient="content")
    elif kind == "textile":
        box = clamp_crop(regions[0], image.width(), image.height())
        if box.width < 32 or box.height < 32:
            return []
        work = image.copy(QRect(box.left, box.top, box.width, box.height))
        piece = _geometry(work, box, _ShapePlan("textile"), orient="textile")
    elif kind == "colored":
        piece = _colored_sheet_geometry(image)
    elif kind == "strip":
        piece = _low_contrast_strip_geometry(image)
    elif kind == "paper_object":
        piece = _paper_object_geometry(image, regions[0])
    elif kind == "products" and not regions:
        piece = _product_geometry(image)
    elif kind in ("sheets", "paper_regions", "products"):
        group = []
        for region in regions:
            if kind == "sheets":
                piece = _flat_sheet_geometry(image, region)
            else:
                piece = _region_geometry(image, region,
                                         paper_regions=regions if kind == "paper_regions" else ())
            if piece is not None:
                group.append(piece)
            elif kind != "products":
                return []  # 整组失败，不能把部分结果混入下一组。
        return group
    else:
        raise ValueError("未知的扫描区域类型")
    return [] if piece is None else [piece]


def _scan_layer_geometry(context, jobs):
    """L2 只生成原色工作图。两种依赖透明度的路线同时保留备用几何，供 L3 取舍。"""
    output = []
    for job in jobs:
        if "_routes" not in job:
            output.append(job)  # 前置扩展可直接提供已经定框的 piece。
            continue
        metadata = {k: v for k, v in job.items() if k not in ("_routes", "work")}
        pending = None
        for route in job["_routes"]:
            group = _route_geometry(job["work"], route)
            if not group:
                continue
            group = [metadata | item for item in group]
            if pending is not None:
                pending["_alternatives"] = group
                break
            output.extend(group)
            if route.kind != "garment" and not route.check_opacity:
                break
            pending = group[0]
            pending["_alternatives"] = []
    return output


def _focus_crop(work, box, focus):
    cropped = work.copy(QRect(focus.left, focus.top, focus.width, focus.height))
    shifted = CropRect(box.top + focus.top, box.top + focus.bottom,
                       box.left + focus.left, box.left + focus.right)
    return cropped, shifted


def _paper_shape(work, box, plan):
    """每次收紧都按新的原图偏移重算蒙版，不在已透明化的像素上重复套蒙版。"""
    rw, rh, *model = plan.params
    for attempt in range(4):
        shape = (plan.mode, rw, rh, box.left, box.top, *model)
        masked = _apply_product_alpha(work, shape)
        if plan.mode == "paper_cut" or attempt == 3:
            break
        bounds = _alpha_nonzero_bounds(masked)
        if bounds is None or bounds == (0, 0, work.width(), work.height()):
            break
        x0, y0, x1, y1 = bounds
        work, box = _focus_crop(work, box, CropRect(y0, y1, x0, x1))
    return masked, box, shape


def _shape_geometry(piece):
    """L3 选择最终形状和焦点框，再生成 L6 可重放的透明图和形状参数。"""
    piece = piece.copy()
    plan = piece.pop("_shape_plan")
    work, box = piece["work"], piece["work_box"]
    focus = None
    if plan.mode in ("sheet", "paper_obj", "paper_cut"):
        work, box, shape = _paper_shape(work, box, plan)
        return dict(piece, work=work, work_box=box, shape=shape)
    if plan.mode == "garment":
        result = _garment_shape(work)
        if result is None:
            return None
        work, box = result
        return dict(piece, work=work, work_box=box, shape=("garment_bg",))
    if plan.mode in ("textile", "dark"):
        work, box, shape = _textile_shape(work, box, dark=plan.mode == "dark")
    elif plan.mode == "circle":
        shape, focus = ("ellipse",), plan.focus
    elif plan.mode == "silhouette":
        shape = ("contour",)
    elif plan.mode == "plain":
        shape = ("full",)
    elif plan.mode == "auto":
        # 透视结果若仍需圆形或异形聚焦，使用 L2 的旋转框，避免错误拉伸轮廓。
        backup = piece.pop("_rotation_backup", None)
        probe = piece.pop("_contour_probe", None)
        if probe is not None:
            shape, focus = _contour_shape(probe)
        if focus is not None:
            work, box = probe, CropRect(0, probe.height(), 0, probe.width())
        else:
            shape, focus = _product_shape(work, plan.full_bleed, plan.radius_limit)
            if backup is not None and focus is not None:
                return _shape_geometry(dict(piece | backup, source_box=piece["source_box"]))
    else:
        raise ValueError("未知的扫描形状策略")
    if focus is not None:
        work, box = _focus_crop(work, box, focus)
        piece["quad"] = None
    if shape[0] == "contour":
        work, box = _tighten_contour_work(work, box, shape)
    else:
        work = _apply_product_alpha(work, shape)
    return dict(piece, work=work, work_box=box, shape=shape)


def _scan_layer_shape(context, pieces):
    output = []
    for raw in pieces:
        if "_shape_plan" not in raw:
            output.append(raw)
            continue
        piece = _shape_geometry(raw)
        if "_alternatives" in raw:
            if piece is None or (raw["_shape_plan"].mode != "garment"
                                 and _alpha_opaque_fraction(piece["work"]) < 0.72):
                # L2 后置扩展只见到首选件。切到备用组时继承其标记，几何仍以备用件为准。
                metadata = {k: v for k, v in raw.items()
                            if k not in ("work", "angle", "work_box", "source_box", "quad",
                                         "_shape_plan", "_orient", "_alternatives")}
                for item in raw["_alternatives"]:
                    output.append(_shape_geometry(item | metadata))
                continue
            piece.pop("_alternatives")
        if piece is not None:
            output.append(piece)
    return output


def _scan_layer_orientation(context, pieces):
    """L4 判向并记录后处理。已分件的普通卡片在转正后去残边。"""
    sheets = _sheet_turns(pieces)
    output = []
    for index, raw in enumerate(pieces):
        piece = raw.copy()
        mode = piece.pop("_orient", "skip")
        if mode == "skip":
            output.append(piece)
            continue
        work, shape = piece["work"], piece["shape"]
        if mode == "textile":
            # 白边探针只影响透明化。整页织物按满幅内容判向。
            shape = ("full",)
        elif mode not in ("collect", "circle", "content"):
            raise ValueError("未知的扫描判向策略")
        turn, tilt = (sheets[index], 0.0) if index in sheets else _detect_piece_orientation(work, shape)
        if mode == "content" and not turn and not tilt:
            output.append(piece)
            continue
        piece["warp_size"] = work.size()
        upright = _apply_piece_postprocess(work, None, turn, tilt)
        if mode == "collect":
            halo = None
            if piece["source_box"] is not None and shape[0] in ("full", "rounded", "rounded4"):
                inset = _detect_halo_inset(upright)
                if any(inset):
                    halo = inset
                    upright = _apply_piece_postprocess(upright, halo, 0, 0.0)
            piece["halo_inset"] = halo
        piece.update(work=upright, quarter_turn=turn, fine_tilt=tilt)
        output.append(piece)
    return output


def _scan_layer_model_refine(context, pieces):
    if context.use_models and pieces:
        image = _opaque_scan(context.image)
        for piece in pieces:
            _model_refine_piece(piece, image)
    return pieces


def _scan_replay_working_image_impl(slot):
    return _read_working_image_impl(slot)


def _register_builtin_scan_architecture():
    from toolbox.scan_crop import (CropLayer, LayerHandler, register_builtin_handler,
                                   register_builtin_replay_provider)
    for name, layer, handler in (
        ("builtin.page_classify", CropLayer.L1_PAGE_CLASSIFY, _scan_layer_page),
        ("builtin.geometry", CropLayer.L2_GEOMETRY, _scan_layer_geometry),
        ("builtin.shape_alpha", CropLayer.L3_SHAPE_ALPHA, _scan_layer_shape),
        ("builtin.orientation", CropLayer.L4_ORIENTATION, _scan_layer_orientation),
        ("builtin.model_refine", CropLayer.L5_MODEL_REFINE, _scan_layer_model_refine),
    ):
        register_builtin_handler(LayerHandler(name, layer, handler, builtin=True))
    register_builtin_replay_provider(
        "builtin.legacy_replay", _scan_replay_working_image_impl, priority=1000)


def rectify_page(image: QImage, *, use_models: bool = False) -> list:
    """周边页级识别；按 L0–L5 分层架构经 toolbox.scan_crop 编排执行。"""
    from toolbox.scan_crop import run_page_crop
    return run_page_crop(image, use_models=use_models)


_register_builtin_scan_architecture()


def _full_paper_geometry(img):
    """满版纸稿的粗校正和墨迹定位共同确定几何框。"""
    printed = _rectify_full_print_paper(img)
    if printed is not None:
        work, box, transform = printed
        return dict(_geometry(work, box, _ShapePlan("plain")), print_transform=transform)
    sheet = _paper_sheet_quad(img)
    if sheet is None:
        return None
    pq, ptw, pth = sheet
    warped = _warp_quad_to_rect(img, pq, ptw, pth)
    if warped is None:
        return None
    final_q, fw, fh, final_img = tuple(pq), ptw, pth, warped
    cc = _paper_clean_crop(warped)
    if cc is not None:
        cl, ct, cw, ch = cc
        shrunk = _shrink_quad(pq, ptw, pth, cl, ct, cw, ch)
        rewarped = (_warp_quad_to_rect(img, shrunk, cw, ch)
                    if shrunk is not None and cw >= 64 and ch >= 64 else None)
        if rewarped is not None:
            final_q, fw, fh, final_img = tuple(shrunk), cw, ch, rewarped
        else:
            final_img = warped.copy(cl, ct, cw, ch)
            fw, fh = cw, ch
    return _geometry(final_img, CropRect(0, fh, 0, fw),
                     _ShapePlan("auto", full_bleed=True), quad=final_q)


def _full_frame_geometry(img, full_scan, dark_full_bleed):
    # 满版海报贴在白纸上：只按可见白纸边轻微拉直并裁掉白边，不做四面均匀内缩
    frame = _full_bleed_paper_frame(img) if full_scan else None
    if frame is not None:
        frame_angle, frame_box = frame
        rotated_frame = rotate_to_level(img, frame_angle)
        if (frame_box.left >= 0 and frame_box.top >= 0
                and frame_box.right <= rotated_frame.width()
                and frame_box.bottom <= rotated_frame.height()):
            work = rotated_frame.copy(QRect(frame_box.left, frame_box.top,
                                            frame_box.width, frame_box.height))
            return _geometry(work, frame_box, _ShapePlan("plain"), angle=frame_angle)
    elif dark_full_bleed:
        # 黑底衣物不均匀内缩。L3 只去掉与下边缘连通的扫描台。
        return _geometry(img, CropRect(0, img.height(), 0, img.width()), _ShapePlan("dark"))
    return None


def _warp_product_geometry(img, quad, edge_angle, mat_region, radius_limit):
    # 透视纠正：四边交点围成的四边形（含轻微梯形畸变）映射成矩形；
    # 先用原始分辨率沿四边精修直线与角点，避免缩略图粗直线残留零点几度倾斜。
    quad = _refine_quad_edges(img, quad)
    tl, tr, br, bl = quad
    width_top = math.hypot(tr[0] - tl[0], tr[1] - tl[1])
    width_bottom = math.hypot(br[0] - bl[0], br[1] - bl[1])
    height_left = math.hypot(bl[0] - tl[0], bl[1] - tl[1])
    height_right = math.hypot(br[0] - tr[0], br[1] - tr[1])
    target_w = int(round((width_top + width_bottom) / 2.0))
    target_h = int(round((height_left + height_right) / 2.0))
    if target_w >= 32 and target_h >= 32:
        warped = _warp_quad_to_rect(img, quad, target_w, target_h)
        if warped is not None:
            l, t, tw, th = _mat_trim_box(warped, relaxed_mat=mat_region)
            out_q = tuple(quad)
            if (l, t, tw, th) != (0, 0, target_w, target_h):
                shrunk = _shrink_quad(quad, target_w, target_h, l, t, tw, th)
                rewarped = (_warp_quad_to_rect(img, shrunk, tw, th)
                            if shrunk is not None and tw >= 32 and th >= 32 else None)
                if rewarped is not None:
                    warped, target_w, target_h, out_q = rewarped, tw, th, shrunk
                else:
                    warped = None
            if warped is not None:
                return _geometry(warped, CropRect(0, target_h, 0, target_w),
                                 _ShapePlan("auto", radius_limit=radius_limit),
                                 angle=edge_angle, quad=out_q)
    return None


def _rotated_product_geometry(img, rough, edge_box, edge_angle, silhouette_clipped,
                              allow_full_bleed, mat_region, radius_limit):
    probe = None
    if edge_box is not None:
        rotated = rotate_to_level(img, edge_angle) if abs(edge_angle) >= 0.01 else img
        box = core = edge_box
        angle = edge_angle
    else:
        bounds = rough
        if bounds is None:
            return None
        angle = edge_angle if abs(edge_angle) >= 0.15 else find_product_angle(img, bounds)
        if (abs(angle) >= 0.15 and rough is not None
                and rough.width >= img.width() * 0.55
                and rough.height >= img.height() * 0.55
                and not (0.90 <= rough.width / max(1.0, rough.height) <= 1.10)):
            refined = _estimate_print_tilt_ccw(img)
            if (refined is not None and abs(refined) <= 3.5
                    and abs(-refined - angle) <= 1.5):
                angle = -refined
        if abs(angle) < 0.15:
            angle = 0.0
        rotated = rotate_to_level(img, angle)
        if silhouette_clipped:
            # 锯齿/花边票根：直边定位只框到内框，按旋转后完整前景外接框裁切，
            # 再由 contour 透明处理保留外轮廓锯齿。
            sbox = find_product_bounds(rotated) if abs(angle) >= 0.01 else bounds
            if sbox is None:
                sbox = CropRect(0, rotated.height(), 0, rotated.width())
            pad = max(4, int(round(max(sbox.width, sbox.height) * 0.006)))
            core = clamp_crop(CropRect(sbox.top - pad, sbox.bottom + pad,
                                       sbox.left - pad, sbox.right + pad),
                              rotated.width(), rotated.height())
            work = rotated.copy(QRect(core.left, core.top, core.width, core.height))
            return _geometry(work, core, _ShapePlan("silhouette"), angle=angle)
        # 只有部分直边时，L3 优先检查整幅旋转图的凸出部分，不能先裁掉侧翼。
        if abs(edge_angle) >= 0.15:
            probe = rotated
        box = find_product_bounds(rotated) if angle else bounds
        if box is None:
            box = CropRect(0, rotated.height(), 0, rotated.width())
        core = None
    full_bleed = (allow_full_bleed and box.width >= rotated.width() * 0.98
                  and box.height >= rotated.height() * 0.98)
    if core is None:
        core = (box if full_bleed and _is_paper_scan(rotated)
                else _adaptive_product_crop(rotated, box))
    if core.width <= 0 or core.height <= 0:
        return None
    work = rotated.copy(QRect(core.left, core.top, core.width, core.height))
    if not (full_bleed and _is_paper_scan(work)):
        l, t, tw, th = _mat_trim_box(work, relaxed_mat=mat_region)
        if (l, t, tw, th) != (0, 0, core.width, core.height):
            core = CropRect(core.top + t, core.top + t + th,
                            core.left + l, core.left + l + tw)
            work = work.copy(l, t, tw, th)
    plan = _ShapePlan("auto", full_bleed=full_bleed, radius_limit=radius_limit)
    piece = _geometry(work, core, plan, angle=angle)
    if probe is not None:
        piece["_contour_probe"] = probe
    return piece


def _product_geometry(img: QImage, *, allow_full_bleed: bool = True):
    """L2 测量并拉直商品；保留可选几何框给 L3，绝不在这里透明化。"""
    if img is None or img.isNull():
        return None
    rough = find_product_bounds(img)
    if not allow_full_bleed:
        # 白底圆形盘片（如 CD）：现有徽章圆检只抓深色/暖色本体，蓝青盘面会漏检；
        # 按与白底颜色差拟合完整圆外接框并用平滑椭圆透明裁切，保留盘体完整直径。
        disk = _disk_focus_box(img)
        if disk is not None and _circle_focus_box(img) is None:
            return _circle_geometry(img, disk)
    edge_box, edge_angle, quad = None, 0.0, None
    # 粗检外框已接近满幅（满版扫描/纯图稿）时不走紧边定位，保持整幅不透明输出；
    # 蓝垫上的分区裁片（多图拆分）即使粗检近满幅也要走紧边定位做透视拉直
    full_scan = (rough is not None
                 and rough.width >= img.width() * _EDGE_FULL_GUARD
                 and rough.height >= img.height() * _EDGE_FULL_GUARD
                 and (allow_full_bleed or _mat_border_fraction(img) < 0.5))
    if not full_scan:
        edge_box, edge_angle, quad = _detect_edge_bounds(
            img, _EDGE_FULL_GUARD if allow_full_bleed else 1.02)
        if edge_box is not None and rough is not None and (
                edge_box.width * edge_box.height < rough.width * rough.height * 0.55
                or edge_box.width < rough.width * 0.6
                or edge_box.height < rough.height * 0.6):
            # 边界框需覆盖粗检外框的大部分，避免只框到内部某一小块图案；
            # 被拒框的角度同样不可信，回退到颜色角（保留 0324 那种仅部分直边的 fallback 角）。
            edge_box, quad, edge_angle = None, None, 0.0
    silhouette_clipped = False
    if edge_box is not None and quad is not None and _edge_box_clips_foreground(
            img, edge_box, edge_angle):
        # 直边只框到票根/异形卡内部直线框，外侧锯齿/花边仍在：保留角度用于拉直，
        # 但放弃内框 warp，改走完整轮廓透明裁切。
        edge_box, quad = None, None
        silhouette_clipped = True
    paper = _is_paper_scan(img)
    if full_scan and allow_full_bleed and paper:
        printed = _full_paper_geometry(img)
        if printed is not None:
            return printed
    near_full = (rough is not None
                 and rough.width >= img.width() * 0.90
                 and rough.height >= img.height() * 0.90)
    frame = None
    if allow_full_bleed and not paper:
        dark = _is_dark_full_bleed(img)
        if full_scan or (near_full and dark):
            frame = _full_frame_geometry(img, full_scan, dark)
    mat_region = not allow_full_bleed and _mat_border_fraction(img) >= 0.30
    radius_limit = _PRODUCT_RADIUS_RATIO_MAT if mat_region else _PRODUCT_RADIUS_RATIO
    warped = None
    if edge_box is not None and quad is not None:
        warped = _warp_product_geometry(img, quad, edge_angle, mat_region, radius_limit)
    rotated = frame or _rotated_product_geometry(
        img, rough, edge_box, edge_angle, silhouette_clipped,
        allow_full_bleed, mat_region, radius_limit)
    if warped is None:
        return rotated
    if rotated is not None:
        warped["_rotation_backup"] = rotated
    return warped


def rectify_product(img: QImage, *, allow_full_bleed: bool = True):
    """单件兼容入口。与页级流程共用 L2、L3，保留原来的六元组。"""
    raw = _product_geometry(img, allow_full_bleed=allow_full_bleed)
    if raw is None:
        return None
    piece = _shape_geometry(raw)
    work = piece["work"]
    parts = [CropRect(0, work.height(), 0, work.width())]
    return work, piece["angle"], piece["work_box"], parts, piece["shape"], piece["quad"]


def _coerce_qsize(value) -> Optional[QSize]:
    if isinstance(value, QSize):
        return value
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            return QSize(int(value[0]), int(value[1]))
        except (TypeError, ValueError):
            return None
    if isinstance(value, dict):
        try:
            return QSize(int(value.get("width", 0)), int(value.get("height", 0)))
        except (TypeError, ValueError):
            return None
    return None


def _poster_direction(image, check):
    from gui_qt.scan_poster import preview_image
    from toolbox.image_orientation import detect_orientations
    from toolbox.scan_stitch.direction import choose_poster

    def detect(view, side):
        samples = _orientation_samples(preview_image(view), side, full_text=True)
        return detect_orientations(samples) if samples else None

    return choose_poster(image, detect, check)


def _poster_piece(slot, poster, check):
    from gui_qt.scan_poster import render_poster
    work = render_poster(poster, slot.path, read_original, check)
    return dict(work=work, work_box=CropRect(0, work.height(), 0, work.width()),
                angle=0., shape=("full",), source_box=None, poster=poster,
                quarter_turn=poster.turn)


def _compact_piece(piece):
    """批量对齐仅暂存工作尺寸和缩略图，按需回放当前项。"""
    result = piece.copy()
    work = result.pop("work")
    result["work_size"] = work.size()
    result["thumb"] = work.scaled(160, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return result


def rectify_product_batch(slots, *, use_models=False, compact=False, cancelled=lambda: False,
                          progress=lambda _n, _label: None):
    """合并只针对本轮选中的独立扫描图。旧合并项重新回放，不递归匹配或拆分。"""
    from gui_qt.scan_poster import analyze_scan, inspect_scan
    from toolbox.scan_stitch.service import process

    def single(slot, check):
        if slot.poster is not None:
            return [_poster_piece(slot, slot.poster, check)]
        return rectify_page(read_original(slot), use_models=use_models)

    slots = tuple(slots)
    if any(not s.product for s in slots):
        raise ValueError("周边自动对齐仅接收周边扫描件")
    return process(slots, inspect=lambda s: inspect_scan(s, read_original),
                   analyze=lambda s: analyze_scan(s, read_original), orient=_poster_direction,
                   merge=_poster_piece, single=single,
                   compact=_compact_piece if compact else lambda p: p,
                   cancelled=cancelled, progress=progress)


def _validated_poster(slot):
    poster = getattr(slot, "poster", None)
    if poster is None:
        return None
    if type(poster) is not Poster or not slot.product:
        raise ValueError("海报记录无效，请重新导入")
    poster.validate(slot.path)
    source = next((layer.source for layer in poster.layers if layer.source.path == slot.path), None)
    size = poster.size[::-1] if poster.turn % 180 else poster.size
    if (source is None or slot.stamp != source.stamp[:2] or slot.source_size != QSize(*source.size)
            or slot.work_size != QSize(*size) or slot.quarter_turn != poster.turn
            or slot.work_box != CropRect(0, size[1], 0, size[0]) or slot.angle or slot.fine_tilt
            or slot.source_box is not None or slot.quad is not None or slot.print_transform is not None
            or slot.model_alpha is not None or slot.halo_inset is not None or slot.auto_part
            or slot.alpha_shape != ("full",)):
        raise ValueError("海报回放参数不一致，请重新导入")
    return poster


def _checked_slot_shape(slot: ImageSlot):
    """只有 None 表示旧槽位无形状。缓存命中与重建前执行同一校验。"""
    shape = slot.alpha_shape
    if shape is not None:
        _SHAPE_RENDERERS.validate(shape)
    transform = getattr(slot, "print_transform", None)
    if transform is not None and (not valid_print_transform(transform) or slot.quad is not None
                                  or slot.angle or slot.work_box is None or not shape or shape[0] != "full"):
        raise ValueError("纸稿变换记录无效，请重新自动对齐")
    if type(getattr(slot, "opaque_rgb", False)) is not bool:
        raise ValueError("扫描像素格式无效，请重新自动对齐")
    return shape


def _read_working_image_impl(slot: ImageSlot) -> QImage:
    """读取槽位用于编辑/导出的工作图：有周边拉直记录时重新生成同样结果。"""
    shape = _checked_slot_shape(slot)
    poster = _validated_poster(slot)
    if poster is not None:
        from gui_qt.scan_poster import render_poster
        return render_poster(poster, slot.path, read_original)
    image = read_original(slot)
    if getattr(slot, "opaque_rgb", False):
        image = _opaque_scan(image)
    if slot.source_box is not None:
        source = slot.source_box
        if source.width <= 0 or source.height <= 0:
            return image
        image = image.copy(QRect(source.left, source.top, source.width, source.height))
    if slot.quad is not None and slot.work_size is not None:
        target_size = slot.warp_size or slot.work_size
        w, h = target_size.width(), target_size.height()
        if w <= 0 or h <= 0:
            return image
        work = _warp_quad_to_rect(image, slot.quad, w, h)
        if work is None:
            raise RuntimeError("透视纠正结果无效，请重新自动对齐")
        work = _apply_product_alpha(work, shape)
        work = _apply_piece_postprocess(work, slot.halo_inset,
                                        slot.quarter_turn, slot.fine_tilt)
        if slot.model_alpha:
            work = _apply_model_alpha(work, slot.model_alpha)
        if work.size() != slot.work_size:
            raise RuntimeError("拉直结果与自动对齐记录不一致，请重新自动对齐")
        return work
    if slot.work_box is None:
        return image
    if getattr(slot, "print_transform", None) is not None:
        turn, tilt, fill = slot.print_transform
        rotated = _rotate_canvas_fill(_rotate_quarter_turn(image, turn), -tilt, fill)
        box = slot.work_box
        if not (0 <= box.left < box.right <= rotated.width() and 0 <= box.top < box.bottom <= rotated.height()):
            raise RuntimeError("纸稿裁切框越界，请重新自动对齐")
    else:
        rotated = rotate_to_level(image, slot.angle)
    if shape and shape[0] == "garment_bg":
        # 下摆透明边界按整幅原尺寸的底部渐变检测，必须先算 alpha 再按 work_box 收紧；
        # 先裁切再算会因高度变化改变灰带阈值，导致重读结果与自动对齐不一致。
        rotated = _apply_product_alpha(rotated, shape)
    box = slot.work_box
    if box.width <= 0 or box.height <= 0:
        return rotated
    work = rotated.copy(QRect(box.left, box.top, box.width, box.height))
    if shape and shape[0] != "garment_bg":
        work = _apply_product_alpha(work, shape)
    work = _apply_piece_postprocess(work, slot.halo_inset,
                                    slot.quarter_turn, slot.fine_tilt)
    if slot.model_alpha:
        work = _apply_model_alpha(work, slot.model_alpha)
    if slot.work_size is not None and work.size() != slot.work_size:
        raise RuntimeError("拉直结果与自动对齐记录不一致，请重新自动对齐")
    return work


def read_working_image(slot: ImageSlot) -> QImage:
    """网图直接读取原图，周边由 L6 回放已记录的处理。"""
    if not slot.product and slot.work_box is None and getattr(slot, "poster", None) is None:
        return read_original(slot)
    from toolbox.scan_crop import replay_working_image
    return replay_working_image(slot)


def _cache_tuple(value):
    """旧会话的形状、背景模型和四角点可能是嵌套列表，缓存键统一使用元组。"""
    if isinstance(value, (tuple, list)):
        return tuple(_cache_tuple(item) for item in value)
    return value


def working_cache_key(slot: ImageSlot):
    box = slot.work_box
    source = slot.source_box
    shape = _cache_tuple(_checked_slot_shape(slot))
    poster = _validated_poster(slot)
    if poster is not None:
        return (slot.path, slot.stamp, poster)
    if box is None:
        return (slot.path, slot.stamp, None)
    parts = tuple((p.top, p.bottom, p.left, p.right) for p in slot.parts) if slot.parts else None
    source_key = ((source.top, source.bottom, source.left, source.right)
                  if source is not None else None)
    quad_key = _cache_tuple(slot.quad) if slot.quad else None
    warp_key = ((slot.warp_size.width(), slot.warp_size.height())
                if slot.warp_size is not None else None)
    return (slot.path, slot.stamp, round(float(slot.angle), 4),
            box.top, box.bottom, box.left, box.right, shape, parts, source_key, quad_key,
            warp_key, _cache_tuple(slot.halo_inset), int(slot.quarter_turn), round(float(slot.fine_tilt), 4),
            slot.model_alpha[3] if slot.model_alpha else None,
            _cache_tuple(getattr(slot, "print_transform", None)), getattr(slot, "opaque_rgb", False))


def save_cropped(image: QImage, crop: CropRect, out_path: str, *,
                 cancel=None, destination=None) -> Optional[str]:
    """按裁切区域保存图片，保持格式（PNG 无损 / JPEG、WebP 质量 92）。

    编码到受控临时文件后发布；未明确确认覆盖时另取新名。
    非 PNG 编码失败时可改存新名 PNG；发布失败不转换格式。
    """
    w, h = max(0, crop.width), max(0, crop.height)
    if w <= 0 or h <= 0:
        return None
    img = image.copy(QRect(crop.left, crop.top, w, h))
    ext = os.path.splitext(out_path)[1].lower()
    fmt = FMT_BY_EXT.get(ext, "PNG")
    if fmt == "JPEG" and img.hasAlphaChannel():
        img = img.convertToFormat(QImage.Format_RGB888)
    quality = -1 if fmt == "PNG" else EXPORT_QUALITY
    if destination is not None:
        return save_qimage(img, destination, fmt, quality)
    with CropDestination(out_path, cancel=cancel) as output:
        return save_qimage(img, output, fmt, quality)


# ==================== 放大镜 ====================
class _Magnifier(QWidget):
    """像素放大镜：最近邻放大显示参考线附近区域 + 像素网格 + 中心高亮。"""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedSize(MAGNIFIER_SIZE, MAGNIFIER_SIZE)
        self._image: Optional[QImage] = None
        self._src = QRectF()
        self._zoom = MAGNIFIER_ZOOM_DEFAULT
        self._horizontal = True
        self.hide()

    def show_region(self, image: QImage, src: QRectF, zoom: int, horizontal: bool):
        self._image = image
        self._src = src
        self._zoom = zoom
        self._horizontal = horizontal
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(0, 0, MAGNIFIER_SIZE, MAGNIFIER_SIZE, C_MAG_BG)
        if self._image is not None:
            p.setRenderHint(QPainter.SmoothPixmapTransform, False)
            p.drawImage(QRectF(0, 0, MAGNIFIER_SIZE, MAGNIFIER_SIZE), self._image, self._src)
        px = float(self._zoom)
        if px >= 3:
            p.setPen(QPen(C_MAG_GRID, 1))
            x = px
            while x < MAGNIFIER_SIZE:
                p.drawLine(QPoint(int(x), 0), QPoint(int(x), MAGNIFIER_SIZE))
                x += px
            y = px
            while y < MAGNIFIER_SIZE:
                p.drawLine(QPoint(0, int(y)), QPoint(MAGNIFIER_SIZE, int(y)))
                y += px
        cx = math.floor(MAGNIFIER_SIZE / 2 / px) * px
        cy = math.floor(MAGNIFIER_SIZE / 2 / px) * px
        p.setPen(QPen(C_MAG_CROSS, 1.5))
        p.drawRect(QRectF(cx + 0.5, cy + 0.5, px - 1, px - 1))
        p.setPen(QPen(C_MAG_CROSS, 1))
        mid = MAGNIFIER_SIZE / 2
        if self._horizontal:
            p.drawLine(QPoint(0, int(mid)), QPoint(MAGNIFIER_SIZE, int(mid)))
        else:
            p.drawLine(QPoint(int(mid), 0), QPoint(int(mid), MAGNIFIER_SIZE))
        p.setPen(QPen(C_GUIDE, 2))
        p.drawRect(QRectF(1, 1, MAGNIFIER_SIZE - 2, MAGNIFIER_SIZE - 2))
        label = f"{self._zoom}x"
        f = QFont("Consolas")
        f.setPointSize(9)
        p.setFont(f)
        tw = p.fontMetrics().horizontalAdvance(label)
        p.fillRect(QRect(MAGNIFIER_SIZE - tw - 14, MAGNIFIER_SIZE - 20, tw + 10, 16),
                   QColor(0, 0, 0, 150))
        p.setPen(QColor("#ffffff"))
        p.drawText(QPoint(MAGNIFIER_SIZE - tw - 9, MAGNIFIER_SIZE - 8), label)


# ==================== 单行省略标签 ====================
class _ElidedLabel(QLabel):
    """按可用宽度中间省略的单行标签：完整内容进 tooltip，避免长文件名撑宽布局。"""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._full_text = str(text or "")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTip(self._full_text)

    def setText(self, text: str):
        self._full_text = str(text or "")
        self.setToolTip(self._full_text)
        self.update()

    def text(self) -> str:
        return self._full_text

    def paintEvent(self, _event):
        p = QPainter(self)
        shown = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle, max(16, self.width()))
        role = (QPalette.ColorRole.PlaceholderText
                if self.property("role") == "caption" else QPalette.ColorRole.WindowText)
        p.setPen(self.palette().color(role))
        p.drawText(self.rect(), int(self.alignment()), shown)
        p.end()


# ==================== 裁切画布 ====================
class CropCanvas(QWidget):
    """居中渲染 + 四条参考线交互画布。所有重交互（拖动/吸附/放大镜）在这里。"""

    crop_committed = Signal()

    def __init__(self, page: "ImageCropPage"):
        super().__init__()
        self.page = page
        self.setMouseTracking(True)
        self.setMinimumSize(200, 150)
        self._dragging: Optional[str] = None
        self._accum_x = 0.0
        self._accum_y = 0.0
        self._fine_x = 0.0
        self._fine_y = 0.0
        self._prev_img_x = 0.0
        self._prev_img_y = 0.0
        self._pix_cache = (None, None)
        self._magnifier = _Magnifier(self)

    # ---- 布局换算 ----
    def _layout(self):
        slot = self.page.active_slot()
        if slot is None:
            return None
        cw, ch = self.width(), self.height()
        if cw <= 1 or ch <= 1:
            return None
        img_w, img_h = max(1, slot.width), max(1, slot.height)
        scale = min(cw / img_w, ch / img_h)   # 不设 1.0 上限：图片撑满画布
        dw = max(1, round(img_w * scale))
        dh = max(1, round(img_h * scale))
        return {
            "scale": scale,
            "ox": (cw - dw) / 2,
            "oy": (ch - dh) / 2,
            "dw": dw, "dh": dh,
            "img_w": img_w, "img_h": img_h,
        }

    def _to_image(self, lay, cx: float, cy: float):
        return (cx - lay["ox"]) / lay["scale"], (cy - lay["oy"]) / lay["scale"]

    def _detect_edge(self, lay, cx: float, cy: float) -> Optional[str]:
        slot = self.page.active_slot()
        if slot is None:
            return None
        dc = slot.display_crop
        s = lay["scale"]
        dist = {
            "top": abs(cy - (lay["oy"] + dc.top * s)),
            "bottom": abs(cy - (lay["oy"] + dc.bottom * s)),
            "left": abs(cx - (lay["ox"] + dc.left * s)),
            "right": abs(cx - (lay["ox"] + dc.right * s)),
        }
        for edge in ("top", "bottom", "left", "right"):
            if dist[edge] <= GUIDE_HIT_TOLERANCE:
                return edge
        return None

    # ---- 渲染 ----
    def _scaled_pixmap(self, slot, lay) -> QPixmap:
        image = self.page._active_preview
        image = image if image is not None else slot.image
        key = (slot.sid, image.cacheKey(), lay["dw"], lay["dh"])
        if self._pix_cache[0] != key:
            pm = QPixmap.fromImage(image.scaled(
                lay["dw"], lay["dh"], Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
            self._pix_cache = (key, pm)
        return self._pix_cache[1]

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), C_CANVAS_BG)
        slot = self.page.active_slot()
        if slot is None:
            p.setPen(QColor("#9aa0ac"))
            f = self.font()
            f.setPointSize(11)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter,
                       "将图片拖入窗口，或双击左侧列表导入图片/文件夹\n\n"
                       "支持 PNG / JPG / JPEG / WebP，可多选批量导入")
            return
        lay = self._layout()
        if lay is None:
            return
        p.drawPixmap(QPoint(round(lay["ox"]), round(lay["oy"])),
                     self._scaled_pixmap(slot, lay))

        dc = slot.display_crop
        s = lay["scale"]
        ox, oy = lay["ox"], lay["oy"]
        sx = ox + dc.left * s
        sy = oy + dc.top * s
        sw = max(0.0, (dc.right - dc.left) * s)
        sh = max(0.0, (dc.bottom - dc.top) * s)
        dw, dh = lay["dw"], lay["dh"]

        p.fillRect(QRectF(ox, oy, dw, max(0.0, sy - oy)), C_MASK)
        p.fillRect(QRectF(ox, sy + sh, dw, max(0.0, oy + dh - (sy + sh))), C_MASK)
        p.fillRect(QRectF(ox, sy, max(0.0, sx - ox), sh), C_MASK)
        p.fillRect(QRectF(sx + sw, sy, max(0.0, ox + dw - (sx + sw)), sh), C_MASK)

        pen = QPen(C_GUIDE, 2)
        pen.setDashPattern([3.0, 1.5])
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(sx, sy, sw, sh))

        handle = 10.0

        def guide(edge: str, x1: float, y1: float, x2: float, y2: float):
            color = C_GUIDE_ACTIVE if self._dragging == edge else C_GUIDE
            p.setPen(QPen(color, 2))
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
            hx = (x1 + x2) / 2
            hy = (y1 + y2) / 2
            p.setBrush(color)
            p.drawRect(QRectF(hx - handle / 2, hy - handle / 2, handle, handle))

        guide("top", sx, sy, sx + sw, sy)
        guide("bottom", sx, sy + sh, sx + sw, sy + sh)
        guide("left", sx, sy, sx, sy + sh)
        guide("right", sx + sw, sy, sx + sw, sy + sh)

    # ---- 鼠标交互 ----
    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        slot = self.page.active_slot()
        lay = self._layout()
        if slot is None or lay is None:
            return
        original = self.page._active_original
        if original is None:
            self._hide_magnifier()
            return
        pos = e.position()
        edge = self._detect_edge(lay, pos.x(), pos.y())
        if edge is None:
            return
        self._dragging = edge
        dc = slot.display_crop
        self._accum_x = float(dc.right if edge == "right" else dc.left)
        self._accum_y = float(dc.bottom if edge == "bottom" else dc.top)
        self._fine_x = 0.0
        self._fine_y = 0.0
        self._prev_img_x, self._prev_img_y = self._to_image(lay, pos.x(), pos.y())
        self._update_magnifier(edge)
        self.update()

    def mouseMoveEvent(self, e):
        lay = self._layout()
        slot = self.page.active_slot()
        pos = e.position()
        if self._dragging is None or slot is None or lay is None:
            if slot is not None and lay is not None:
                edge = self._detect_edge(lay, pos.x(), pos.y())
                if edge in ("top", "bottom"):
                    self.setCursor(Qt.SizeVerCursor)
                elif edge in ("left", "right"):
                    self.setCursor(Qt.SizeHorCursor)
                else:
                    self.setCursor(Qt.ArrowCursor)
                # 悬停参考线附近即显示放大镜预览（对齐 imgcut 原版），离开则隐藏
                if edge is not None:
                    self._update_magnifier(edge)
                else:
                    self._hide_magnifier()
            return

        img_x, img_y = self._to_image(lay, pos.x(), pos.y())
        dx = img_x - self._prev_img_x
        dy = img_y - self._prev_img_y
        self._prev_img_x, self._prev_img_y = img_x, img_y
        if e.modifiers() & Qt.ShiftModifier:
            dx *= SHIFT_SPEED_MULTIPLIER
            dy *= SHIFT_SPEED_MULTIPLIER

        if self.page.fine_mode:
            self._fine_x += dx
            self._fine_y += dy
            # 与 JS Math.trunc 同语义：拆整数步与余数，负数不会反向累积漂移
            step_x = math.trunc(self._fine_x / FINE_MODE_RATIO)
            step_y = math.trunc(self._fine_y / FINE_MODE_RATIO)
            self._accum_x += step_x
            self._accum_y += step_y
            self._fine_x -= step_x * FINE_MODE_RATIO
            self._fine_y -= step_y * FINE_MODE_RATIO
        else:
            self._accum_x += dx
            self._accum_y += dy

        raw_x, raw_y = self._accum_x, self._accum_y
        edge = self._dragging
        img_w, img_h = lay["img_w"], lay["img_h"]
        if self.page.snap_mode and slot.profiles is not None:
            if edge in ("left", "right"):
                snapped = find_snap_edge(slot.profiles, raw_x, edge, img_w, img_h)
                if snapped is not None:
                    raw_x = snapped
            else:
                snapped = find_snap_edge(slot.profiles, raw_y, edge, img_w, img_h)
                if snapped is not None:
                    raw_y = snapped

        dc = slot.display_crop
        if edge == "top":
            dc.top = clamp_line("top", raw_y, dc, img_w, img_h)
        elif edge == "bottom":
            dc.bottom = clamp_line("bottom", raw_y, dc, img_w, img_h)
        elif edge == "left":
            dc.left = clamp_line("left", raw_x, dc, img_w, img_h)
        else:
            dc.right = clamp_line("right", raw_x, dc, img_w, img_h)

        axis = "Y" if edge in ("top", "bottom") else "X"
        value = round(dc.top if edge == "top" else dc.bottom if edge == "bottom"
                      else dc.left if edge == "left" else dc.right)
        QToolTip.showText(e.globalPosition().toPoint() + QPoint(16, -36),
                          f"{axis}: {value} px", self)
        self._update_magnifier(edge)
        self.page.on_live_crop_changed()
        self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self._dragging is None:
            return
        slot = self.page.active_slot()
        if slot is not None:
            dc = slot.display_crop
            rounded = CropRect(round(dc.top), round(dc.bottom), round(dc.left), round(dc.right))
            self.page.commit_crop(slot, rounded)
        self._dragging = None
        self._hide_magnifier()
        QToolTip.hideText()
        self.setCursor(Qt.ArrowCursor)
        self.update()

    def leaveEvent(self, _e):
        if self._dragging is not None:
            slot = self.page.active_slot()
            if slot is not None:
                dc = slot.display_crop
                rounded = CropRect(round(dc.top), round(dc.bottom), round(dc.left), round(dc.right))
                self.page.commit_crop(slot, rounded)
            self._dragging = None
            QToolTip.hideText()
        self._hide_magnifier()

    def reset_interaction(self):
        self._dragging = None
        self._hide_magnifier()
        QToolTip.hideText()
        self.setCursor(Qt.ArrowCursor)
        self._pix_cache = (None, None)
        self.update()

    # ---- 放大镜 ----
    def _update_magnifier(self, edge: str):
        slot = self.page.active_slot()
        lay = self._layout()
        if slot is None or lay is None:
            return
        original = self.page._active_original
        if original is None:
            self._hide_magnifier()
            return
        dc = slot.display_crop
        img_w, img_h = lay["img_w"], lay["img_h"]
        zoom = self.page.magnifier_zoom
        src_size = MAGNIFIER_SIZE / zoom
        is_horizontal = edge in ("top", "bottom")
        if is_horizontal:
            line_x, line_y = img_w / 2, dc.top if edge == "top" else dc.bottom
        else:
            line_x, line_y = dc.left if edge == "left" else dc.right, img_h / 2
        # 源窗口始终以参考线为中心、不夹取图片边界：
        # 线拖到图片边缘时越界部分显示深色底，可直观看到已经到边、无法再移动
        self._magnifier.show_region(
            original,
            QRectF(line_x - src_size / 2, line_y - src_size / 2, src_size, src_size),
            zoom, is_horizontal)

        s = lay["scale"]
        mx = lay["ox"] + line_x * s
        my = lay["oy"] + line_y * s
        cx0, cx1 = lay["ox"] + dc.left * s, lay["ox"] + dc.right * s
        cy0, cy1 = lay["oy"] + dc.top * s, lay["oy"] + dc.bottom * s
        sz, margin = MAGNIFIER_SIZE, 24
        cw, ch = self.width(), self.height()

        def clamp_canvas(v, limit):
            return min(max(v, 4.0), max(4.0, limit - sz - 4))

        if cx1 - cx0 >= sz and cy1 - cy0 >= sz:
            # 放得下：窗口放裁切区内侧（拖动线前进方向 24px），遮罩与画布黑边不被盖住
            if edge == "left":
                x = min(mx + margin, cx1 - sz)
            elif edge == "right":
                x = max(mx - sz - margin, cx0)
            else:
                x = min(max(mx - sz / 2, cx0), cx1 - sz)
            if edge == "top":
                y = min(my + margin, cy1 - sz)
            elif edge == "bottom":
                y = max(my - sz - margin, cy0)
            else:
                y = min(max(my - sz / 2, cy0), cy1 - sz)
        else:
            # 放不下（窄/扁选区）：沿拖动轴整体移到裁切区外（拖动线外侧优先、
            # 其次对侧），保证选区本身可见；另一轴以线为中心夹画布
            def outside(near, far, limit):
                for c in (near, far):
                    if 4 <= c <= limit - sz - 4:
                        return c
                return clamp_canvas(near, limit)

            if is_horizontal:
                y = outside(cy0 - sz - margin if edge == "top" else cy1 + margin,
                            cy1 + margin if edge == "top" else cy0 - sz - margin, ch)
                x = clamp_canvas(mx - sz / 2, cw)
            else:
                x = outside(cx0 - sz - margin if edge == "left" else cx1 + margin,
                            cx1 + margin if edge == "left" else cx0 - sz - margin, cw)
                y = clamp_canvas(my - sz / 2, ch)
        x = clamp_canvas(x, cw)
        y = clamp_canvas(y, ch)
        self._magnifier.setGeometry(int(x), int(y), sz, sz)
        self._magnifier.raise_()
        self._magnifier.show()

    def _hide_magnifier(self):
        self._magnifier.hide()
        self._magnifier._image = None


# ==================== 精确裁切尺寸输入对话框 ====================
class CropInputDialog(QDialog):
    def __init__(self, parent, img_w: int, img_h: int, crop: CropRect):
        super().__init__(parent)
        self.setWindowTitle("精确裁切尺寸")
        self.setModal(True)
        self.img_w = img_w
        self.img_h = img_h
        grid = QGridLayout(self)
        self.spins = {}
        specs = [("top", "上边距 (Y 起)", img_h), ("bottom", "下边距 (Y 止)", img_h),
                 ("left", "左边距 (X 起)", img_w), ("right", "右边距 (X 止)", img_w)]
        for row, (key, label, limit) in enumerate(specs):
            grid.addWidget(QLabel(label), row, 0)
            sp = QSpinBox()
            sp.setRange(0, limit)
            sp.setValue(max(0, min(limit, round(getattr(crop, key)))))
            grid.addWidget(sp, row, 1)
            self.spins[key] = sp
        self.info = QLabel()
        grid.addWidget(self.info, 4, 0, 1, 2)
        btns = QHBoxLayout()
        btn_apply = QPushButton("应用")
        btn_cancel = QPushButton("取消")
        btns.addStretch(1)
        btns.addWidget(btn_apply)
        btns.addWidget(btn_cancel)
        grid.addLayout(btns, 5, 0, 1, 2)
        for sp in self.spins.values():
            sp.valueChanged.connect(self._refresh)
        btn_apply.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        self._refresh()

    def _refresh(self):
        w = max(0, self.spins["right"].value() - self.spins["left"].value())
        h = max(0, self.spins["bottom"].value() - self.spins["top"].value())
        self.info.setText(f"宽: {w}px · 高: {h}px")

    def value(self) -> CropRect:
        return CropRect(self.spins["top"].value(), self.spins["bottom"].value(),
                        self.spins["left"].value(), self.spins["right"].value())


# ==================== 页面 ====================
@dataclass
class _CropWorkspace:
    """标签切换时只保留槽位与选择。原图、预览和边缘采样始终按需重建。"""
    slots: list[ImageSlot] = field(default_factory=list)
    active: int = -1
    selected: list[int] = field(default_factory=list)

    def records(self):
        selected = set(self.selected)
        return [dict(sid=s.sid, path=s.path, crop=s.crop.copy(),
                     display_crop=s.display_crop.copy(), history=s.history,
                     history_index=s.history_index, stamp=s.stamp,
                     product=s.product, angle=s.angle,
                     work_box=s.work_box.copy() if s.work_box else None,
                     work_size=QSize(s.work_size) if s.work_size else None,
                     alpha_shape=s.alpha_shape,
                     parts=[p.copy() for p in s.parts] if s.parts else None,
                     source_box=s.source_box.copy() if s.source_box else None,
                     quad=s.quad, auto_part=s.auto_part,
                     warp_size=QSize(s.warp_size) if s.warp_size else None,
                     halo_inset=s.halo_inset, quarter_turn=s.quarter_turn,
                     model_alpha=s.model_alpha,
                     fine_tilt=s.fine_tilt, print_transform=s.print_transform,
                     opaque_rgb=s.opaque_rgb, poster=s.poster,
                     selected=i in selected, current=i == self.active,
                     name=s.name)
                for i, s in enumerate(self.slots)]


def _restore_crop_slot(r):
    """兼容共用列表的旧会话。已生成周边几何的旧记录也归入周边。"""
    if not isinstance(r, dict) or type(r.get("sid")) is not int or not isinstance(r.get("path"), str):
        raise ValueError("无效图片记录")
    poster = r.get("poster")
    if poster is not None:
        if type(poster) is not Poster:
            raise ValueError("无效海报记录")
        poster.verify(r["path"])
    product = bool(r.get("product") or r.get("auto_part") or r.get("work_box") is not None
                   or poster is not None)
    slot = read_image_slot(r["path"], r["sid"], product=product)
    if r.get("stamp") is not None and r["stamp"] != slot.stamp:
        raise ValueError("原图已变化")
    slot.crop, slot.display_crop = r["crop"], r["display_crop"]
    slot.history, slot.history_index = r["history"], r["history_index"]
    slot.angle = float(r.get("angle") or 0.0)
    slot.work_box = r.get("work_box")
    slot.work_size = _coerce_qsize(r.get("work_size"))
    slot.alpha_shape = r.get("alpha_shape")
    slot.parts = r.get("parts")
    slot.source_box = r.get("source_box")
    slot.quad = r.get("quad")
    slot.auto_part = bool(r.get("auto_part"))
    slot.warp_size = _coerce_qsize(r.get("warp_size"))
    slot.halo_inset = r.get("halo_inset")
    slot.model_alpha = r.get("model_alpha")
    slot.quarter_turn = int(r.get("quarter_turn") or 0)
    slot.fine_tilt = float(r.get("fine_tilt") or 0.0)
    slot.print_transform = r.get("print_transform")
    slot.opaque_rgb = r.get("opaque_rgb", False)
    slot.poster = r.get("poster")
    if slot.poster is not None:
        _validated_poster(slot)
        slot.name = os.path.splitext(slot.name)[0] + "_合并.png"
    elif slot.auto_part:
        name = r.get("name")
        if (isinstance(name, str) and os.path.basename(name) == name and name.endswith(slot.ext)
                and name.startswith(os.path.splitext(slot.name)[0] + "_")
                and os.path.splitext(name)[0].rsplit("_", 1)[-1].isdecimal()):
            slot.name = name
    if (not isinstance(slot.crop, CropRect) or not isinstance(slot.display_crop, CropRect)
            or not isinstance(slot.history, list) or not all(isinstance(p, CropRect) for p in slot.history)
            or type(slot.history_index) is not int or not 0 <= slot.history_index < len(slot.history)
            or not 0 <= slot.crop.left < slot.crop.right <= slot.width
            or not 0 <= slot.crop.top < slot.crop.bottom <= slot.height):
        raise ValueError("裁切记录无效")
    working_cache_key(slot)
    return slot


class ImageCropPage(BasePage):
    SESSION_FIELDS = ("_session_slots", "_active", "_slot_seq", "_crop_mode",
                      "_active_module", "_scan_session", "_stitch_session")

    def _current_workspace(self):
        return _CropWorkspace(self._slots, self._active, self._selected_rows())

    def _open_workspace(self, mode):
        state = self._parked.pop(mode, _CropWorkspace())
        self._slots, self._active = state.slots, state.active
        self._load_error = None
        self._rebuild_list()
        if self._slots:
            row = max(0, min(self._active, len(self._slots) - 1))
            self._select_slot(row, load_source=False)
            self._set_selected_rows(state.selected, current_row=row, include_current=False)

    def prepare_session_state(self):
        if self._scan_panel is not None:
            self._scan_session = self._scan_panel.export_session()
        if self._stitch_panel is not None:
            self._stitch_session = self._stitch_panel.export_session()
        self._session_slots = self._current_workspace().records()
        for state in self._parked.values():
            self._session_slots.extend(state.records())

    def restore_session_data(self):
        records = getattr(self, "_session_slots", [])
        active = self._active
        mode = getattr(self, "_crop_mode", CROP_MODE_NETWORK)
        if mode not in CROP_MODE_LABELS:
            mode = CROP_MODE_NETWORK
        module = getattr(self, "_active_module", mode)
        if module not in IMAGE_MODULES:
            module = mode
        self._release_crop_view()
        self._slots, self._active = [], -1
        self._parked.clear()
        self._crop_mode = mode
        self._import_running = bool(records)
        if self._scan_panel is not None and self._scan_session:
            self._scan_panel.import_session(self._scan_session)
        if self._stitch_panel is not None:
            self._stitch_panel.import_session(self._stitch_session)
        self._set_module(module, restoring=True)

        def work():
            restored = {key: _CropWorkspace() for key in CROP_MODE_LABELS}
            legacy = not any(isinstance(r, dict) and "current" in r for r in records)
            seen = set()
            for index, r in enumerate(records):
                try:
                    slot = _restore_crop_slot(r)
                except (OSError, RuntimeError, TypeError, ValueError, AttributeError, KeyError, OverflowError):
                    continue
                if slot.sid in seen:
                    continue
                seen.add(slot.sid)
                state = restored[CROP_MODE_PRODUCT if slot.product else CROP_MODE_NETWORK]
                if r.get("current") or (legacy and index == active):
                    state.active = len(state.slots)
                if r.get("selected"):
                    state.selected.append(len(state.slots))
                state.slots.append(slot)
            for state in restored.values():
                if state.slots and state.active < 0:
                    state.active = state.selected[0] if state.selected else 0
                if state.slots and not state.selected and legacy:
                    state.selected.append(state.active)
            return restored, seen

        def done(result, err):
            self._import_running = False
            if err:
                self.app.toast("恢复图片列表失败，请重新导入", "warning")
            else:
                self._parked, seen = result
                self._slot_seq = max(self._slot_seq, max(seen, default=0))
                if len(seen) != len(records):
                    self.app.toast("部分原图不可用或已变化，请重新导入后再裁切", "warning")
                if self._active_module in CROP_MODE_LABELS:
                    self._open_workspace(self._crop_mode)
                    self._start_source_load()
            self._sync_ui()

        if records:
            run_bg(work, done)

    def __init__(self, app):
        super().__init__(app)
        self._slots: list[ImageSlot] = []
        self._active = -1
        self._slot_seq = 0
        self._crop_mode = CROP_MODE_NETWORK
        self._active_module = CROP_MODE_NETWORK
        self._parked: dict[str, _CropWorkspace] = {}
        self._scan_panel = None
        self._scan_session = {}
        self._stitch_panel = None
        self._stitch_session = {}
        self._import_running = False
        self.fine_mode = True
        self.snap_mode = True
        self.magnifier_zoom = MAGNIFIER_ZOOM_DEFAULT
        self._batch_running = False
        self._auto_running = False
        self._auto_dialog = None
        self._import_dialog = self._batch_dialog = None
        self._building_list = False
        self._icons: list = []
        self._originals = ByteLRU(128 * 1024 * 1024,
                                  size_of=lambda img: img.sizeInBytes(), max_items=2)
        self._active_original = self._active_preview = None
        self._source_loading = False
        self._view_visible = True
        self._page_visible = True
        self._load_error = None

        self._build_ui()
        self._bind_shortcuts()
        self._sync_mode_button()
        self._apply_mode_ui()
        self._sync_ui()

    # ---------- UI ----------
    @staticmethod
    def _caption(text: str) -> QLabel:
        label = QLabel(text)
        label.setProperty("role", "caption")
        return label

    @staticmethod
    def _separator(vertical: bool = False) -> QFrame:
        line = QFrame()
        line.setStyleSheet("background: palette(shadow); border: none;")
        if vertical:
            line.setFixedWidth(1)
        else:
            line.setFixedHeight(1)
        return line

    def _register_icon(self, widget: QWidget, name: str, role: str = "button"):
        self._icons.append((widget, name, role))
        self._apply_icon(widget, name, role)

    def _apply_icon(self, widget: QWidget, name: str, role: str):
        widget.setIcon(line_icon(name, self._icon_color(role), 16))
        widget.setIconSize(QSize(16, 16))

    @staticmethod
    def _icon_color(role: str) -> str:
        pal = current_palette()
        if role == "primary":
            return pal.color(QPalette.ColorRole.HighlightedText).name()
        return pal.color(QPalette.ColorRole.ButtonText).name()

    def on_theme_changed(self):
        for widget, name, role in self._icons:
            self._apply_icon(widget, name, role)
        self.canvas.update()
        if self._scan_panel is not None:
            self._scan_panel.on_theme_changed()
        if self._stitch_panel is not None:
            self._stitch_panel.on_theme_changed()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        self.module_tabs = QTabBar(self)
        self.module_tabs.setObjectName("imageCropModules")
        self.module_tabs.setExpanding(False)
        self.module_tabs.setDrawBase(False)
        self.module_tabs.setAccessibleName("图片操作")
        for name in IMAGE_MODULES.values():
            self.module_tabs.addTab(name)
        self.module_tabs.currentChanged.connect(self._on_module_changed)
        root.addWidget(self.module_tabs)
        self.setStyleSheet("""
            QTabBar#imageCropModules { border-bottom: 1px solid palette(shadow); }
            QTabBar#imageCropModules::tab { background: transparent; border: none;
                border-bottom: 2px solid transparent; padding: 6px 12px;
                color: palette(text); }
            QTabBar#imageCropModules::tab:selected { color: palette(link);
                border-bottom-color: palette(highlight); }
        """)
        self.module_stack = QStackedWidget(self)
        root.addWidget(self.module_stack, 1)
        self._crop_workspace = QWidget(self.module_stack)
        crop_layout = QVBoxLayout(self._crop_workspace)
        crop_layout.setContentsMargins(0, 0, 0, 0)
        crop_layout.setSpacing(12)
        self.module_stack.addWidget(self._crop_workspace)
        crop_layout.addWidget(self._build_toolbar())

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_list_panel())
        self.splitter.addWidget(self._build_canvas_panel())
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([270, 840])
        crop_layout.addWidget(self.splitter, 1)

    def _build_toolbar(self) -> QFrame:
        bar = QFrame(self)
        bar.setProperty("variant", "toolbar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 10, 12, 10)
        h.setSpacing(8)

        self.btn_undo = icon_button("", "撤销 (Ctrl+Z)", (30, 26), emoji=False,
                                    on_click=self.undo)
        self.btn_redo = icon_button("", "重做 (Ctrl+Y / Ctrl+Shift+Z)", (30, 26), emoji=False,
                                    on_click=self.redo)
        self._register_icon(self.btn_undo, "undo")
        self._register_icon(self.btn_redo, "redo")
        h.addWidget(self.btn_undo)
        h.addWidget(self.btn_redo)

        h.addWidget(self._separator(vertical=True))
        h.addWidget(self._caption("放大镜"))
        self.btn_zoom_out = icon_button("−", "缩小放大镜", (26, 24), emoji=False,
                                        on_click=lambda: self._set_zoom(self.magnifier_zoom - 1))
        self.zoom_label = QLabel(f"{self.magnifier_zoom}x")
        self.zoom_label.setAlignment(Qt.AlignCenter)
        self.zoom_label.setMinimumWidth(36)
        f = QFont("Consolas")
        f.setPointSize(9)
        self.zoom_label.setFont(f)
        self.btn_zoom_in = icon_button("+", "放大放大镜", (26, 24), emoji=False,
                                       on_click=lambda: self._set_zoom(self.magnifier_zoom + 1))
        h.addWidget(self.btn_zoom_out)
        h.addWidget(self.zoom_label)
        h.addWidget(self.btn_zoom_in)

        h.addWidget(self._separator(vertical=True))
        self.btn_auto = QPushButton("自动对齐", bar)
        self.btn_auto.setProperty("variant", "secondary")
        self.btn_auto.setToolTip("自动识别内容边界并裁掉黑边")
        self.btn_auto.clicked.connect(self._auto_align)
        self._register_icon(self.btn_auto, "expand")
        h.addWidget(self.btn_auto)
        h.addWidget(self._separator(vertical=True))
        self.cb_fine = QCheckBox("精细模式", bar)
        self.cb_fine.setToolTip("精细模式：鼠标移动 20px → 参考线移动 1px")
        self.cb_fine.setChecked(True)
        self.cb_fine.toggled.connect(self._on_fine_toggled)
        h.addWidget(self.cb_fine)
        self.cb_snap = QCheckBox("边界吸附", bar)
        self.cb_snap.setToolTip("边界吸附：参考线靠近颜色边缘时自动对齐")
        self.cb_snap.setChecked(True)
        self.cb_snap.toggled.connect(self._on_snap_toggled)
        h.addWidget(self.cb_snap)

        h.addStretch(1)
        self.btn_clear = QPushButton("清空", bar)
        self.btn_clear.setProperty("variant", "secondary")
        self.btn_clear.setToolTip("清空全部图片（各自调整过的裁切区域将丢失）")
        self.btn_clear.clicked.connect(self._clear_all)
        self._register_icon(self.btn_clear, "trash")
        h.addWidget(self.btn_clear)
        return bar

    def _build_list_panel(self) -> QFrame:
        card = QFrame(self.splitter)
        card.setProperty("variant", "card")
        card.setMinimumWidth(240)
        card.setMaximumWidth(340)
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("图片列表", card)
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        self.list_count_label = self._caption("0 张")
        head.addWidget(self.list_count_label)
        self.btn_select_all = QPushButton("全选", card)
        self.btn_select_all.setProperty("variant", "secondary")
        self.btn_select_all.setToolTip("全选 / 取消全选（Ctrl+A）")
        self.btn_select_all.clicked.connect(self._toggle_select_all)
        head.addWidget(self.btn_select_all)
        v.addLayout(head)

        self.list_widget = _ImageCropListWidget(card)
        self.list_widget.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list_widget.setIconSize(QSize(40, 40))
        self.list_widget.setUniformItemSizes(True)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self._list_menu)
        self.list_widget.importRequested.connect(self._show_list_import_menu)
        self.list_widget.currentRowChanged.connect(self._on_list_row_changed)
        self.list_widget.itemSelectionChanged.connect(self._on_selection_changed)
        v.addWidget(self.list_widget, 1)

        hint = self._caption("拖入图片/文件夹，双击导入图片/文件夹")
        hint.setWordWrap(True)
        self.hint_label = hint
        v.addWidget(hint)
        return card

    def _build_canvas_panel(self) -> QWidget:
        right = QWidget(self.splitter)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(12)

        card = QFrame(right)
        card.setProperty("variant", "card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(12, 10, 12, 12)
        cv.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.status_label = _ElidedLabel(
            "将图片拖入窗口，或双击左侧图片列表导入图片或文件夹", card)
        self.status_label.setProperty("role", "caption")
        head.addWidget(self.status_label, 1)
        self.file_label = _ElidedLabel("", card)
        self.file_label.setProperty("role", "caption")
        self.file_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.file_label.setMaximumWidth(280)
        head.addWidget(self.file_label, 1)
        cv.addLayout(head)
        self.canvas = CropCanvas(self)
        self.canvas.setToolTip("拖动参考线裁切；Ctrl+Z 撤销，Ctrl+Y 重做，Shift 加速")
        cv.addWidget(self.canvas, 1)
        rv.addWidget(card, 1)

        bar = QFrame(right)
        bar.setProperty("variant", "toolbar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 8, 12, 8)
        h.setSpacing(8)
        h.addWidget(self._caption("裁切尺寸"))
        self.btn_size = QPushButton("— × — px", bar)
        self.btn_size.setProperty("variant", "secondary")
        self.btn_size.setMinimumWidth(112)
        self.btn_size.setToolTip("点击输入精确裁切尺寸")
        self.btn_size.clicked.connect(self._open_precise_input)
        h.addWidget(self.btn_size)
        h.addStretch(1)

        self.btn_copy = QPushButton("复制", bar)
        self.btn_copy.setProperty("variant", "secondary")
        self.btn_copy.setToolTip("把当前裁切结果复制到剪贴板，可直接粘到 PS / PR / 微信")
        self.btn_copy.clicked.connect(self._copy_current)
        self._register_icon(self.btn_copy, "copy")
        h.addWidget(self.btn_copy)
        self.btn_export = QPushButton("导出", bar)
        self.btn_export.setProperty("variant", "secondary")
        self.btn_export.setToolTip("把当前裁切结果另存为图片")
        self.btn_export.clicked.connect(self._export_current)
        self._register_icon(self.btn_export, "download")
        h.addWidget(self.btn_export)
        self.btn_batch = QPushButton("批量导出", bar)
        self.btn_batch.setProperty("variant", "primary")
        self.btn_batch.setToolTip("全部图片按各自裁切区域导出；周边模式统一导出 PNG")
        self.btn_batch.clicked.connect(self._batch_export)
        self._register_icon(self.btn_batch, "download", "primary")
        h.addWidget(self.btn_batch)
        rv.addWidget(bar)
        return right

    def _bind_shortcuts(self):
        for seq, fn in ((QKeySequence.Undo, self.undo), (QKeySequence.Redo, self.redo),
                        (QKeySequence("Ctrl+Shift+Z"), self.redo)):
            sc = QShortcut(seq, self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
        sc_del = QShortcut(QKeySequence.Delete, self.list_widget)
        sc_del.activated.connect(self._delete_selected)
        sc_all = QShortcut(QKeySequence.SelectAll, self.list_widget)
        sc_all.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc_all.activated.connect(self._select_all)

    # ---------- 槽位 ----------
    def active_slot(self) -> Optional[ImageSlot]:
        if 0 <= self._active < len(self._slots):
            return self._slots[self._active]
        return None

    def _pick_files(self):
        product = self._crop_mode == CROP_MODE_PRODUCT
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择图片", "",
            "图片 (*.png *.jpg *.jpeg *.webp *.bmp);;所有文件 (*.*)" if product else
            "图片 (*.png *.jpg *.jpeg *.webp);;所有文件 (*.*)")
        if paths:
            self._load_paths(list(paths))

    def _pick_folder(self):
        path = QFileDialog.getExistingDirectory(self, "选择图片文件夹")
        if path:
            self.add_dropped_folder(path, auto_align=False)

    def _show_list_import_menu(self, position: QPoint):
        menu = QMenu(self.list_widget)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.addAction("导入图片…", self._pick_files)
        menu.addAction("导入文件夹…", self._pick_folder)
        menu.popup(self.list_widget.viewport().mapToGlobal(position))

    def add_dropped_files(self, files: list):
        """一次拖放可能同时包含多个目录和单张图片。"""
        if self._active_module not in CROP_MODE_LABELS:
            self.module_stack.currentWidget().add_paths(files)
            return
        self._load_paths(files, auto_align=self._crop_mode == CROP_MODE_PRODUCT)

    def add_dropped_folder(self, path: str, *, auto_align: Optional[bool] = None):
        if self._active_module not in CROP_MODE_LABELS:
            self.add_dropped_files([path])
            return
        product = self._crop_mode == CROP_MODE_PRODUCT
        self._load_paths([path], auto_align=product and (auto_align is None or bool(auto_align)))

    _path_key = staticmethod(image_crop_files.path_key)

    def _imported_paths(self):
        return {self._path_key(path) for slot in self._slots for path in (
            [layer.source.path for layer in slot.poster.layers] if slot.poster else [slot.path])}

    def _load_paths(self, paths: list, *, auto_align: bool = False):
        if self._active_module != self._crop_mode:
            return
        if self._import_running or self._auto_running or self._batch_running:
            self.app.toast("请等待当前图片任务完成", "info")
            return
        mode = self._crop_mode
        product = mode == CROP_MODE_PRODUCT
        existing = self._imported_paths()
        sources = tuple(paths)
        cancel = threading.Event()
        dlg = QProgressDialog("正在查找图片和子文件夹…", "取消", 0, 0, self)
        dlg.setWindowTitle("导入图片")
        dlg.setMinimumDuration(500)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(cancel.set)
        dlg.setValue(0)
        self._import_running = True
        self._import_dialog = dlg
        self._sync_ui()

        def progress(count, total):
            if self._import_dialog is not dlg or cancel.is_set():
                return
            dlg.setRange(0, total)
            dlg.setLabelText(f"正在导入图片（{count} / {total}）")
            dlg.setValue(count)

        def job():
            return image_crop_files.import_images(
                sources, product=product, existing=existing, cancel=cancel,
                read_slot=read_image_slot, progress=lambda i, n: post_to_main(progress, i, n))

        def done(res, err):
            cancelled = cancel.is_set()
            self._import_dialog = None
            self._import_running = False
            dlg.hide()
            dlg.deleteLater()
            if err or self._active_module != mode:
                if err:
                    self.app.toast("图片导入失败，请检查文件和目录权限后重试", "error")
                self._sync_ui()
                return
            inputs, loaded = res
            slots = []
            existing = self._imported_paths()
            for slot in loaded:
                key = self._path_key(slot.path)
                if key in existing or slot.product != product:
                    continue
                existing.add(key)
                self._slot_seq += 1
                slot.sid = self._slot_seq
                slots.append(slot)
            self._show_import_result(inputs, len(slots), cancelled)
            if not slots:
                self._sync_ui()
                return
            self._slots.extend(slots)
            self._rebuild_list()
            active_row = len(self._slots) - 1
            run_auto = auto_align and product and not cancelled
            self._select_slot(active_row, load_source=not run_auto)
            if run_auto:
                rows = list(range(len(self._slots) - len(slots), len(self._slots)))
                self._set_selected_rows(rows, current_row=active_row)
                self._auto_align()

        run_bg(job, done)

    def _show_import_result(self, inputs, count, cancelled):
        if cancelled:
            self.app.toast(f"已取消，已导入 {count} 张图片", "info")
        elif inputs.limited or inputs.skipped:
            msg = f"已导入 {count} 张图片"
            if inputs.skipped:
                msg += f"，已跳过 {inputs.skipped} 个无法读取的文件或目录，请检查图片、权限和链接"
            if inputs.limited:
                msg += "。已达单次导入上限，请分批导入"
            self.app.toast(msg, "warning")
        elif count > 1:
            self.app.toast(f"已导入 {count} 张图片", "success")
        elif not count:
            if inputs.duplicates:
                self.app.toast("这些图片已在列表中", "info")
            else:
                formats = " / ".join(ext[1:].upper() for ext in self._valid_exts())
                self.app.toast(f"未找到支持的图片，请选择 {formats} 图片或包含它们的文件夹", "warning")

    def _rebuild_list(self):
        self._building_list = True
        self.list_widget.clear()
        for slot in self._slots:
            item = QListWidgetItem(slot.name)
            self._apply_item_text(item, slot)
            icon_pm = QPixmap.fromImage(slot.image).scaled(
                40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            item.setIcon(QIcon(icon_pm))
            item.setData(Qt.UserRole, slot.sid)
            self.list_widget.addItem(item)
        self._building_list = False

    def _apply_item_text(self, item: QListWidgetItem, slot: ImageSlot):
        avail = max(90, self.list_widget.viewport().width() - 52)
        metrics = self.list_widget.fontMetrics()
        name = metrics.elidedText(slot.name, Qt.TextElideMode.ElideMiddle, avail)
        date = "/".join(crop_date_parts(slot.path))
        details = f"{slot.crop.width}×{slot.crop.height}"
        if date:
            details = f"{date} · {details}"
            if metrics.horizontalAdvance(details) > avail:
                details = metrics.elidedText(date, Qt.TextElideMode.ElideRight, avail)
        item.setText(f"{name}\n{details}")
        item.setToolTip(f"{date}/{slot.name}" if date else slot.name)

    def _selected_rows(self):
        if self._building_list:
            return []
        rows = []
        for item in self.list_widget.selectedItems():
            row = self.list_widget.row(item)
            if 0 <= row < len(self._slots):
                rows.append(row)
        return sorted(set(rows))

    def _selection_slots(self):
        rows = self._selected_rows()
        if not rows and 0 <= self._active < len(self._slots):
            rows = [self._active]
        return [(row, self._slots[row]) for row in rows
                if 0 <= row < len(self._slots)]

    def _selected_slots(self):
        return [slot for _, slot in self._selection_slots()]

    def _set_selected_rows(self, rows, current_row=None, *, include_current=True):
        valid = sorted({row for row in rows if 0 <= row < len(self._slots)})
        self._building_list = True
        try:
            if current_row is not None and 0 <= current_row < len(self._slots):
                item = self.list_widget.item(current_row)
                if item is not None:
                    self.list_widget.setCurrentItem(item)
            self.list_widget.clearSelection()
            for row in valid:
                item = self.list_widget.item(row)
                if item is not None:
                    item.setSelected(True)
            if current_row is not None and 0 <= current_row < len(self._slots):
                item = self.list_widget.item(current_row)
                if include_current and item is not None and not item.isSelected():
                    item.setSelected(True)
        finally:
            self._building_list = False
        self._on_selection_changed()

    def _select_all(self):
        if not self._slots or self._auto_running or self._batch_running:
            return
        self.list_widget.selectAll()
        self._on_selection_changed()

    def _select_active_only(self):
        if not self._slots:
            return
        row = self._active if 0 <= self._active < len(self._slots) else 0
        self._set_selected_rows([row], current_row=row)

    def _toggle_select_all(self):
        if not self._slots or self._auto_running or self._batch_running:
            return
        rows = self._selected_rows()
        if len(rows) == len(self._slots) and len(self._slots) > 1:
            self._select_active_only()
        else:
            self._select_all()

    def _on_selection_changed(self):
        if self._building_list:
            return
        self._sync_ui()

    def _on_list_row_changed(self, row: int):
        if self._building_list or row < 0 or row >= len(self._slots):
            return
        self._select_slot(row)

    def _list_menu(self, pos):
        if self._import_running or self._batch_running:
            return
        item = self.list_widget.itemAt(pos)
        row = self.list_widget.row(item)
        if row < 0:
            return
        if not item.isSelected():
            self._set_selected_rows([row], current_row=row)
            self._select_slot(row)
        count = len(self._selected_rows())
        menu = QMenu(self.list_widget)
        act_auto = menu.addAction("自动对齐所选" if count > 1 else "自动对齐当前")
        act_export = menu.addAction(f"导出所选 ({count})…" if count > 1 else "导出当前…")
        menu.addSeparator()
        menu.addAction("全选", self._select_all)
        if count > 1:
            menu.addAction("仅保留当前选择", self._select_active_only)
        menu.addSeparator()
        act_del = menu.addAction(f"删除所选 ({count})" if count > 1 else "删除该图")
        chosen = menu.exec(self.list_widget.mapToGlobal(pos))
        if chosen == act_auto:
            self._auto_align()
        elif chosen == act_export:
            if count > 1:
                self._batch_export_selected()
            else:
                self._export_current()
        elif chosen == act_del:
            self._delete_selected()

    def _delete_selected(self):
        rows = self._selected_rows()
        if not rows and self.list_widget.currentRow() >= 0:
            rows = [self.list_widget.currentRow()]
        if not rows:
            return
        if len(rows) > 1:
            ret = QMessageBox.question(
                self, "删除所选图片",
                f"确定从列表移除所选 {len(rows)} 张图片？（不会删除原文件）",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret != QMessageBox.Yes:
                return
        self._delete_rows(rows)


    def _delete_rows(self, rows):
        valid = sorted({row for row in rows if 0 <= row < len(self._slots)}, reverse=True)
        if not valid:
            return
        active_slot = self.active_slot()
        removed_names = [self._slots[row].name for row in valid]
        for row in valid:
            self._slots.pop(row)
        self._originals.clear()
        if not self._slots:
            self._active = -1
            self._active_original = self._active_preview = None
            self._rebuild_list()
            self.canvas.reset_interaction()
            self._sync_ui()
        else:
            target = next((i for i, slot in enumerate(self._slots)
                           if slot is active_slot), None)
            if target is None:
                target = min(valid[-1], len(self._slots) - 1)
            self._active = target
            self._rebuild_list()
            self._set_selected_rows([target], current_row=target)
            self._select_slot(target)
        if len(removed_names) == 1:
            self.app.toast(f"已删除：{removed_names[0]}", "info")
        else:
            self.app.toast(f"已删除所选 {len(removed_names)} 张图片", "info")

    def _clear_all(self):
        if not self._slots:
            return
        ret = QMessageBox.question(
            self, "清空全部图片",
            f"确定清空全部 {len(self._slots)} 张图片？（各自调整过的裁切区域将丢失）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ret != QMessageBox.Yes:
            return
        self._slots.clear()
        self._originals.clear()
        self._active_original = self._active_preview = None
        self._active = -1
        self._rebuild_list()
        self.canvas.reset_interaction()
        self._sync_ui()
        self.app.toast("已清空全部图片", "info")

    def _select_slot(self, index: int, *, load_source: bool = True):
        if not (0 <= index < len(self._slots)):
            return
        self._active = index
        self._active_original = self._active_preview = None
        self._load_error = None
        self.canvas.reset_interaction()
        if self.list_widget.currentRow() != index:
            self._building_list = True
            self.list_widget.setCurrentRow(index)
            self._building_list = False
        slot = self._slots[index]
        for other in self._slots:
            if other is not slot:
                other.profiles = None
        if load_source:
            self._start_source_load()
        self._sync_ui()

    def _start_source_load(self):
        slot = self.active_slot()
        if (slot is None or self._source_loading or not self._view_visible
                or self._auto_running):
            return
        self._source_loading = True
        want_profiles = self.snap_mode and slot.profiles is None

        def job():
            if slot.stamp is not None and _image_stamp(slot.path) != slot.stamp:
                raise RuntimeError("原图已发生变化，请重新导入后再裁切")
            key = working_cache_key(slot)
            # 海报的任何一张来源均可能改变，避免缓存命中跳过来源验证。
            image = None if slot.poster is not None else self._originals.get(key)
            if image is None:
                image = read_working_image(slot)
            preview = (image.scaled(QSize(1600, 1600), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                       if image.width() > 1600 or image.height() > 1600 else image)
            profiles = compute_edge_profiles(image.convertToFormat(QImage.Format_Grayscale8)) if want_profiles else None
            return key, image, preview, profiles

        def done(result, err):
            self._source_loading = False
            current = self.active_slot()
            if not self._view_visible:
                self._sync_ui()
                return
            if current is not slot:
                self._start_source_load()
                self._sync_ui()
                return
            if err:
                self._load_error = str(err)
                self.app.toast(str(err), "error")
            else:
                key, image, preview, profiles = result
                if key != working_cache_key(slot):
                    # 载入期间槽位已被自动对齐/裁切更新，丢弃旧结果并按新状态重读。
                    self._sync_ui()
                    self._start_source_load()
                    return
                if slot.poster is None:
                    self._originals[key] = image
                else:
                    slot.image = preview.scaled(160, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self._active_original, self._active_preview = image, preview
                if profiles is not None:
                    slot.profiles = profiles
                self.canvas.reset_interaction()
            self._sync_ui()
            if not err and self.snap_mode and slot.profiles is None:
                self._start_source_load()

        run_bg(job, done)

    def has_active_tasks(self):
        return (self._batch_running or self._auto_running or self._source_loading
                or self._import_running
                or (self._scan_panel is not None and self._scan_panel.is_busy())
                or (self._stitch_panel is not None and self._stitch_panel.is_busy()))

    def release_idle_memory(self):
        # 原图、预览和吸附 profiles 均可从 slot.path 重建；裁切/撤销历史不动。
        if self._view_visible or self.has_active_tasks():
            return False
        changed = bool(self._originals) or self._active_original is not None or self._active_preview is not None
        changed = changed or any(slot.profiles is not None for slot in self._slots)
        self._active_original = self._active_preview = None
        self._originals.clear()
        for slot in self._slots:
            slot.profiles = None
        return changed

    def on_hide(self):
        self._page_visible = False
        if self._active_module not in CROP_MODE_LABELS:
            self.module_stack.currentWidget().on_panel_hidden()
        self._release_crop_view()

    def _release_crop_view(self):
        self._view_visible = False
        self.canvas.reset_interaction()
        self._active_original = self._active_preview = None
        self._originals.clear()
        for slot in self._slots:
            slot.profiles = None
        self._sync_ui()

    def on_show(self):
        self._page_visible = True
        if self._active_module not in CROP_MODE_LABELS:
            self._view_visible = False
            self.module_stack.currentWidget().on_panel_shown()
            return
        self._view_visible = True
        self._load_error = None
        if self._active_original is None:
            self._start_source_load()
        self._sync_ui()

    # ---------- 裁切提交 / 历史 ----------
    def commit_crop(self, slot: ImageSlot, crop: CropRect):
        img_w, img_h = slot.width, slot.height
        crop = clamp_crop(crop, img_w, img_h)
        slot.crop = crop
        slot.display_crop = crop.copy()
        trimmed = slot.history[:slot.history_index + 1]
        trimmed.append(crop.copy())
        slot.history = trimmed
        slot.history_index = len(trimmed) - 1
        self._sync_ui()
        self.canvas.update()
        self.canvas.crop_committed.emit()

    def on_live_crop_changed(self):
        slot = self.active_slot()
        if slot is None:
            return
        dc = slot.display_crop
        w = max(0, round(dc.right) - round(dc.left))
        h = max(0, round(dc.bottom) - round(dc.top))
        self.btn_size.setText(f"{w} × {h} px")

    def _focus_in_text_input(self) -> bool:
        fw = QApplication.focusWidget()
        return isinstance(fw, (QLineEdit, QAbstractSpinBox, QTextEdit, QPlainTextEdit))

    def undo(self):
        if self._active_module == "stitch" and not self._focus_in_text_input():
            self._stitch_panel.undo()
            return
        if self._active_module not in CROP_MODE_LABELS:
            return
        slot = self.active_slot()
        if slot is None or slot.history_index <= 0 or self._focus_in_text_input():
            return
        slot.history_index -= 1
        c = slot.history[slot.history_index]
        slot.crop = c.copy()
        slot.display_crop = c.copy()
        self._sync_ui()
        self.canvas.update()

    def redo(self):
        if self._active_module == "stitch" and not self._focus_in_text_input():
            self._stitch_panel.redo()
            return
        if self._active_module not in CROP_MODE_LABELS:
            return
        slot = self.active_slot()
        if slot is None or slot.history_index >= len(slot.history) - 1 \
                or self._focus_in_text_input():
            return
        slot.history_index += 1
        c = slot.history[slot.history_index]
        slot.crop = c.copy()
        slot.display_crop = c.copy()
        self._sync_ui()
        self.canvas.update()

    # ---------- 周边 / 网图模式 ----------
    def _sync_mode_button(self):
        module = getattr(self, "_active_module", self._crop_mode)
        if module not in IMAGE_MODULES:
            module = self._crop_mode
        index = tuple(IMAGE_MODULES).index(module)
        blocked = self.module_tabs.blockSignals(True)
        self.module_tabs.setCurrentIndex(index)
        self.module_tabs.blockSignals(blocked)

    def _ensure_scan_panel(self):
        if self._scan_panel is None:
            from gui_qt.pages.image_scan_optimize import ScanOptimizePanel
            self._scan_panel = ScanOptimizePanel(self.app, self.module_stack)
            self.module_stack.addWidget(self._scan_panel)
            self._scan_panel.busyChanged.connect(lambda _busy: self._sync_ui())
            if self._scan_session:
                self._scan_panel.import_session(self._scan_session)
        return self._scan_panel

    def _ensure_stitch_panel(self):
        if self._stitch_panel is None:
            from gui_qt.pages.image_stitch import StitchPanel
            self._stitch_panel = StitchPanel(self, self.module_stack)
            self.module_stack.addWidget(self._stitch_panel)
            self._stitch_panel.busyChanged.connect(lambda _busy: self._sync_ui())
            if self._stitch_session:
                self._stitch_panel.import_session(self._stitch_session)
        return self._stitch_panel

    def _on_module_changed(self, index):
        if 0 <= index < len(IMAGE_MODULES):
            self._set_module(tuple(IMAGE_MODULES)[index])

    def _set_module(self, module, *, restoring=False):
        if module not in IMAGE_MODULES:
            return
        if not restoring and self.has_active_tasks():
            self._sync_mode_button()
            return
        switching = module != self._active_module
        if switching and self._active_module in CROP_MODE_LABELS and not restoring:
            self._parked[self._crop_mode] = self._current_workspace()
            self._release_crop_view()
            self._slots, self._active = [], -1
            self._load_error = None
        elif switching and self._active_module not in CROP_MODE_LABELS:
            self.module_stack.currentWidget().on_panel_hidden()
        if module not in CROP_MODE_LABELS:
            self._active_module = module
            self._view_visible = False
            self._rebuild_list()
            panel = self._ensure_scan_panel() if module == "scan" else self._ensure_stitch_panel()
            self.module_stack.setCurrentWidget(panel)
            if self._page_visible:
                panel.on_panel_shown()
        else:
            self._active_module = self._crop_mode = module
            self.module_stack.setCurrentWidget(self._crop_workspace)
            self._view_visible = self._page_visible
            if switching or restoring:
                self._open_workspace(module)
            self._apply_mode_ui()
            if self._view_visible and self._active_original is None:
                self._start_source_load()
        self._sync_mode_button()
        self._sync_ui()
        self.canvas.update()

    def _toggle_mode(self):
        mode = CROP_MODE_NETWORK if self._crop_mode == CROP_MODE_PRODUCT else CROP_MODE_PRODUCT
        self._set_module(mode)

    def _valid_exts(self):
        return VALID_EXTS if self._crop_mode == CROP_MODE_PRODUCT else NETWORK_VALID_EXTS

    def _apply_mode_ui(self):
        product = self._crop_mode == CROP_MODE_PRODUCT
        self.btn_auto.setToolTip(
            "识别周边商品边界并自动拉直（保持原始像素尺寸，导出 PNG）" if product
            else "自动识别内容边界并裁掉黑边")
        if self.hint_label is not None:
            self.hint_label.setText(
                "拖入扫描件或文件夹自动对齐，含子文件夹。双击仅导入。支持 PNG / JPG / JPEG / WebP / BMP"
                if product else
                "拖入或双击导入图片和文件夹，含子文件夹。支持 PNG / JPG / JPEG / WebP")
        if not self._slots:
            self.status_label.setText(
                "将周边扫描件拖入窗口，自动匹配扫描规则并处理；或双击左侧图片列表导入图片或文件夹"
                "（BMP 导入后导出 PNG）" if product else
                "将图片拖入窗口，或双击左侧图片列表导入图片或文件夹")
            self.status_label.setToolTip(self.status_label.text())

    # ---------- 模式开关 ----------
    def _on_fine_toggled(self, checked: bool):
        self.fine_mode = checked

    def _on_snap_toggled(self, checked: bool):
        self.snap_mode = checked
        if checked:
            slot = self.active_slot()
            if slot is not None:
                self._ensure_profiles(slot)

    def _ensure_profiles(self, slot: ImageSlot):
        if slot.profiles is not None or slot.profile_pending:
            return
        self._start_source_load()

    # ---------- 放大镜倍率 ----------
    def _set_zoom(self, zoom: int):
        zoom = max(MAGNIFIER_ZOOM_MIN, min(MAGNIFIER_ZOOM_MAX, zoom))
        if zoom != self.magnifier_zoom:
            self.magnifier_zoom = zoom
            self.zoom_label.setText(f"{zoom}x")

    # ---------- 自动对齐 / 精确输入 ----------
    def _apply_product_piece(self, target: ImageSlot, piece: dict):
        target.angle = piece["angle"]
        target.work_box = piece["work_box"]
        work = piece.get("work")
        target.work_size = work.size() if work is not None else piece["work_size"]
        target.alpha_shape = piece["shape"]
        target.source_box = piece["source_box"]
        target.quad = piece.get("quad")
        target.warp_size = piece.get("warp_size")
        target.halo_inset = piece.get("halo_inset")
        target.model_alpha = piece.get("model_alpha")
        target.quarter_turn = int(piece.get("quarter_turn") or 0)
        target.fine_tilt = float(piece.get("fine_tilt") or 0.0)
        target.print_transform = piece.get("print_transform")
        target.opaque_rgb = True
        target.poster = piece.get("poster")
        if target.poster is not None:
            _validated_poster(target)
            target.name = os.path.splitext(os.path.basename(target.path))[0] + "_合并.png"
        target.parts = None
        target.profiles = None
        target.profile_pending = False
        crop = CropRect(0, target.height, 0, target.width)
        target.crop = crop
        target.display_crop = crop.copy()
        target.history = [crop.copy()]
        target.history_index = 0
        if work is None:
            target.image = piece["thumb"]
            return None, None
        if target.poster is not None:
            target.image = work.scaled(160, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        preview = (work.scaled(QSize(1600, 1600), Qt.KeepAspectRatio,
                               Qt.SmoothTransformation)
                   if work.width() > 1600 or work.height() > 1600 else work)
        return work, preview

    def _make_product_split_slot(self, source: ImageSlot, piece: dict,
                                 index: int) -> ImageSlot:
        work = piece.get("work")
        size = work.size() if work is not None else piece["work_size"]
        thumb = (work.scaled(160, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                 if work is not None else piece["thumb"])
        crop = CropRect(0, size.height(), 0, size.width())
        base = os.path.splitext(source.name)[0] or "image"
        self._slot_seq += 1
        return ImageSlot(
            sid=self._slot_seq, path=source.path,
            name=f"{base}_{index}{source.ext}", ext=source.ext, image=thumb,
            crop=crop, display_crop=crop.copy(), history=[crop.copy()],
            source_size=source.source_size, stamp=source.stamp, product=True,
            angle=piece["angle"], work_box=piece["work_box"],
            work_size=size, alpha_shape=piece["shape"],
            source_box=piece["source_box"], quad=piece.get("quad"),
            warp_size=piece.get("warp_size"), halo_inset=piece.get("halo_inset"),
            model_alpha=piece.get("model_alpha"),
            quarter_turn=int(piece.get("quarter_turn") or 0),
            fine_tilt=float(piece.get("fine_tilt") or 0.0),
            print_transform=piece.get("print_transform"), opaque_rgb=True,
            auto_part=True)

    def _finish_network_auto_align(self, results, targets, cancelled):
        total = len(targets)
        success = 0
        failed = 0
        first_error = None
        for slot, res, err in results:
            if err or res is None:
                failed += 1
                if err and first_error is None:
                    first_error = err
                continue
            self.commit_crop(slot, res)
            success += 1
        self._sync_ui()
        self.canvas.update()
        if total == 1 and not cancelled:
            slot, res, err = results[0] if results else (targets[0], None, None)
            if err:
                self.app.toast(f"自动识别失败：{err}", "error")
            elif res is None:
                self.app.toast("未检测到有效内容区域", "warning")
            else:
                self.app.toast("已自动对齐内容边界", "success")
            return
        processed = len(results)
        if cancelled:
            msg = f"已取消：处理 {processed}/{total} 张，成功 {success} 张"
            if failed:
                msg += f"，失败 {failed} 张"
        else:
            msg = f"自动对齐完成：成功 {success}/{total} 张"
            if failed:
                msg += f"，失败 {failed} 张"
            if first_error:
                msg += f"（{first_error}）"
        level = "warning" if failed else ("info" if cancelled else "success")
        self.app.toast(msg, level)

    def _finish_product_auto_align(self, results, targets, cancelled):
        total = len(targets)
        active_slot = self.active_slot()
        active_id = id(active_slot) if active_slot is not None else None
        processed_ids = {id(slot) for slot, _, _ in results}
        replacements = {}
        selected_sids = {slot.sid for slot in targets}
        success = 0
        failed = 0
        first_error = None
        piece_count = 0
        active_single = None
        active_target = active_slot
        merged = 0
        for slot, pieces, err in results:
            if err or not pieces:
                failed += 1
                if err and first_error is None:
                    first_error = err
                continue
            success += 1
            if len(pieces) == 1:
                poster = pieces[0].get("poster")
                if poster is not None and slot.poster is None:
                    # 只消费本轮已验证、未拆件的来源。选区之外的列表项不受影响。
                    paths = {layer.source.path for layer in poster.layers}
                    members = [s for s in targets if s.path in paths and not s.auto_part and s.poster is None]
                    if len(members) != len(paths) or {s.path for s in members} != paths:
                        failed += 1
                        success -= 1
                        continue
                    for member in members:
                        if member is slot:
                            continue
                        replacements[id(member)] = []
                        processed_ids.add(id(member))
                        selected_sids.discard(member.sid)
                        success += 1
                        if member is active_slot:
                            active_target = slot
                    merged += 1
                work, preview = self._apply_product_piece(slot, pieces[0])
                piece_count += 1
                if work is not None and id(slot) == active_id:
                    active_single = (work, preview)
            else:
                new_slots = [self._make_product_split_slot(slot, piece, index)
                             for index, piece in enumerate(pieces, 1)]
                for new_slot in new_slots:
                    selected_sids.add(new_slot.sid)
                selected_sids.discard(slot.sid)
                replacements[id(slot)] = new_slots
                piece_count += len(new_slots)

        new_list = []
        for slot in self._slots:
            if id(slot) in replacements:
                replacement = replacements[id(slot)]
                if active_id == id(slot) and replacement:
                    active_target = replacement[0]
                new_list.extend(replacement)
            else:
                new_list.append(slot)
        self._slots = new_list
        self._originals.clear()
        if self._slots:
            if active_target is None or not any(s is active_target for s in self._slots):
                active_target = next((s for s in self._slots if s.sid in selected_sids),
                                     self._slots[0])
            active_row = next(i for i, s in enumerate(self._slots) if s is active_target)
        else:
            active_row = -1
        selected_rows = [i for i, s in enumerate(self._slots) if s.sid in selected_sids]
        self._active = active_row
        self._rebuild_list()
        if active_row >= 0:
            self._set_selected_rows(selected_rows or [active_row], current_row=active_row)
            if active_single is not None and active_target is active_slot:
                self._active_original, self._active_preview = active_single
                self.canvas.reset_interaction()
                self._sync_ui()
                self.canvas.update()
            elif active_id is not None and active_id in processed_ids:
                self._select_slot(active_row)
            else:
                self._sync_ui()
                self.canvas.update()
        else:
            self._active_original = self._active_preview = None
            self.canvas.reset_interaction()
            self._sync_ui()

        if total == 1 and not cancelled:
            slot, pieces, err = results[0] if results else (targets[0], None, None)
            if err:
                self.app.toast(f"自动识别失败：{err}", "error")
                return
            if not pieces:
                self.app.toast("未检测到有效商品区域，请确认背景为浅色且商品完整", "warning")
                return
            suffix = f"，检测到 {len(pieces)} 张" if len(pieces) > 1 else ""
            self.app.toast(f"已裁出周边{suffix}", "success")
            return
        processed = success + failed
        if cancelled:
            msg = f"已取消：处理 {processed}/{total} 张，成功 {success} 张"
            if failed:
                msg += f"，失败 {failed} 张"
        else:
            msg = f"自动对齐完成：成功 {success}/{total} 张"
            if merged:
                msg += f"，合并 {merged} 组海报"
            if piece_count != success:
                msg += f"，共 {piece_count} 件"
            if failed:
                msg += f"，失败 {failed} 张"
            if first_error:
                msg += f"（{first_error}）"
        level = "warning" if failed else ("info" if cancelled else "success")
        self.app.toast(msg, level)

    def _auto_align(self):
        if (self._auto_running or self._batch_running or self._import_running
                or self._active_module != self._crop_mode):
            return
        targets = self._selected_slots()
        if not targets:
            return
        product = self._crop_mode == CROP_MODE_PRODUCT
        if any(s.product != product for s in targets):
            self.app.toast("所选图片与当前模块不符，请重新导入", "warning")
            return
        total = len(targets)
        use_models = False
        if product:
            try:
                from toolbox.config_manager import load_convert_config
                from toolbox import scan_crop_models
                use_models = (bool(load_convert_config().get("scan_crop_model_enabled", True))
                              and scan_crop_models.available())
            except Exception:
                use_models = False
        self._auto_running = True
        self._sync_ui()
        # 自动识别耗时较长：显示忙碌/进度与阶段文案，结束/异常时关闭
        dlg = QProgressDialog(self)
        dlg.setWindowTitle("自动对齐")
        if product and use_models:
            label_text = (f"正在批量模型精裁 {total} 张图片…（单件约 1–3 分钟）"
                          if total > 1 else "正在模型精裁并拉直…（单件约 1–3 分钟）")
        else:
            label_text = (
                (f"正在批量识别 {total} 张图片的商品边界并拉直…" if total > 1
                 else "正在识别商品边界并拉直…") if product
                else (f"正在批量识别 {total} 张图片的内容边界…" if total > 1
                      else "正在识别内容边界…"))
        dlg.setLabelText(label_text)
        if total > 1:
            dlg.setRange(0, total)
            dlg.setValue(0)
            dlg.setCancelButtonText("取消")
        else:
            dlg.setCancelButton(None)
            dlg.setRange(0, 0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setMinimumDuration(0)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.show()
        self._auto_dialog = dlg
        cancel = threading.Event()
        if total > 1:
            dlg.canceled.connect(cancel.set)
        target_snapshot = tuple(targets)

        def update_progress(n, label):
            if self._auto_dialog is dlg and not cancel.is_set():
                dlg.setLabelText(label)
                dlg.setValue(n)

        def progress(n, label):
            if total > 1:
                post_to_main(update_progress, n, label)

        def job():
            if product:
                results = rectify_product_batch(target_snapshot, use_models=use_models, compact=total > 1,
                                                cancelled=cancel.is_set, progress=progress)
                return results, cancel.is_set()
            results = []
            for i, slot in enumerate(target_snapshot):
                if cancel.is_set():
                    break
                progress(i, f"{i + 1}/{total} · {slot.name}")
                try:
                    res = find_content_bounds(read_working_image(slot))
                    results.append((slot, res, None))
                except Exception as exc:  # noqa: BLE001
                    results.append((slot, None, str(exc)))
            if total > 1 and not cancel.is_set():
                progress(total, "自动对齐完成")
            return results, cancel.is_set()

        def close_busy():
            self._auto_dialog = None
            dlg.close()
            dlg.deleteLater()

        def done(res, err):
            self._auto_running = False
            close_busy()
            if err:
                self._sync_ui()
                self.app.toast(f"自动识别失败：{err}", "error")
                return
            results, cancelled = res
            if product:
                self._finish_product_auto_align(results, target_snapshot, cancelled)
            else:
                self._finish_network_auto_align(results, target_snapshot, cancelled)

        run_bg(job, done)

    def _open_precise_input(self):
        slot = self.active_slot()
        if slot is None:
            return
        dlg = CropInputDialog(self, slot.width, slot.height,
                              slot.display_crop)
        if dlg.exec() == QDialog.Accepted:
            self.commit_crop(slot, dlg.value())
            self.app.toast("裁切区域已更新", "success")
        dlg.deleteLater()

    # ---------- 导出 ----------
    def _export_current(self):
        slot = self.active_slot()
        if slot is None:
            return
        parts = slot.parts if slot.parts and len(slot.parts) > 1 else None
        crop = slot.crop
        if not parts and (crop.width <= 0 or crop.height <= 0):
            self.app.toast("裁切区域无效", "warning")
            return
        image = self._active_original
        if image is None:
            return
        base = os.path.splitext(slot.name)[0] or "image"
        to_png = slot.product or slot.ext == ".bmp"
        out_ext = ".png" if to_png else slot.ext
        filename = f"{base}_1{out_ext}" if parts else f"{base}_cropped{out_ext}"
        default = os.path.join(os.path.dirname(slot.path), filename)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出裁切图片", default,
            "PNG (*.png)" if to_png else "PNG (*.png);;JPEG (*.jpg);;WebP (*.webp)",
            options=QFileDialog.DontConfirmOverwrite)
        if not path:
            return
        if slot.poster is not None:
            try:
                _validated_poster(slot).verify(slot.path)
            except (ValueError, OSError) as exc:
                self.app.toast(str(exc), "error")
                return
        if to_png and os.path.splitext(path)[1].lower() != ".png":
            path = os.path.splitext(path)[0] + ".png"
        if parts:
            out_dir = os.path.dirname(path)
            saved_list = []
            try:
                for index, part in enumerate(parts, 1):
                    out_path = os.path.join(out_dir, f"{base}_{index}{out_ext}")
                    with CropDestination(out_path, unique=True) as output:
                        saved = save_cropped(image, part, out_path, destination=output)
                    if saved:
                        saved_list.append(saved)
            except CropOutputError as exc:
                self.app.toast(str(exc), "error")
                return
            if saved_list:
                self.app.toast(
                    f"导出成功：{len(saved_list)} 张 → {out_dir}", "success")
            else:
                self.app.toast("导出失败：图片保存出错", "error")
            return
        try:
            with CropDestination(path, unique=False) as output:
                if output.has_existing_target:
                    confirm = QMessageBox(self)
                    confirm.setWindowTitle("覆盖图片")
                    confirm.setText(f"覆盖「{os.path.basename(path)}」？")
                    confirm.setInformativeText("将替换此文件的现有内容。导出失败时保留原内容，必要时以恢复副本留在目标目录。")
                    cancel_button = confirm.addButton("取消", QMessageBox.RejectRole)
                    replace_button = confirm.addButton("覆盖导出", QMessageBox.DestructiveRole)
                    confirm.setDefaultButton(cancel_button)
                    confirm.setEscapeButton(cancel_button)
                    confirm.exec()
                    if confirm.clickedButton() is not replace_button:
                        return
                    output.confirm_replace()
                saved = save_cropped(image, crop, path, destination=output)
        except CropOutputError as exc:
            self.app.toast(str(exc), "error")
            return
        if saved:
            self.app.toast(f"导出成功：{saved}", "success")
        else:
            self.app.toast("导出失败：图片保存出错", "error")

    def _copy_current(self):
        """把当前槽位的裁切结果以无损形式复制到剪贴板（不写文件）。"""
        slot = self.active_slot()
        if slot is None:
            self.app.toast("请先导入图片", "warning")
            return
        crop = slot.parts[0] if slot.parts and len(slot.parts) > 1 else slot.crop
        if crop.width <= 0 or crop.height <= 0:
            self.app.toast("裁切区域无效", "warning")
            return
        if self._active_original is None:
            return
        img = self._active_original.copy(QRect(crop.left, crop.top, crop.width, crop.height))
        if img.isNull():
            self.app.toast("复制失败：裁切结果为空", "error")
            return
        QApplication.clipboard().setImage(img)
        note = "（多图第 1 张）" if slot.parts and len(slot.parts) > 1 else ""
        self.app.toast(f"已复制到剪贴板（{img.width()}×{img.height()}）{note}", "success")

    def _batch_export(self):
        if self._batch_running or self._auto_running:
            return
        if not self._slots:
            self.app.toast("请先导入图片", "warning")
            return
        rows = self._selected_rows()
        if len(rows) > 1:
            slots = [self._slots[row] for row in rows]
            scope = "全部" if len(rows) == len(self._slots) else "所选"
        else:
            slots = list(self._slots)
            scope = "全部"
        self._start_batch_export(slots, scope)

    def _batch_export_selected(self):
        if self._batch_running or self._auto_running:
            return
        slots = self._selected_slots()
        if not slots:
            self.app.toast("请先选择要导出的图片", "warning")
            return
        scope = "全部" if len(slots) == len(self._slots) and len(slots) > 1 else "所选"
        self._start_batch_export(slots, scope)

    def _start_batch_export(self, slots, scope="全部"):
        if self._batch_running or self._auto_running:
            return
        if not slots:
            self.app.toast("请先选择要导出的图片", "warning")
            return
        if (self._active_module != self._crop_mode or self._import_running
                or any(s.product != (self._crop_mode == CROP_MODE_PRODUCT) for s in slots)):
            return
        try:
            output = CropBatchOutput()
        except OSError as exc:
            self.app.toast(str(exc), "error")
            return
        work_slots = tuple(
            replace(s, crop=s.crop.copy(), history=[], profiles=None) for s in slots)
        total = len(work_slots)
        cancel = threading.Event()
        title = "导出所选" if scope == "所选" else "批量导出"
        dlg = QProgressDialog(f"正在导出（{total} 张）...", "取消", 0, total, self)
        dlg.setWindowTitle(title)
        dlg.setMinimumDuration(0)
        dlg.canceled.connect(cancel.set)
        dlg.show()
        self._batch_running = True
        self._batch_dialog = dlg
        self._sync_ui()

        def progress(i, name):
            if self._batch_dialog is dlg and not cancel.is_set():
                dlg.setLabelText(f"{i + 1}/{total} · {name}")
                dlg.setValue(i)

        def job():
            ok = 0
            fails = []
            for i, slot in enumerate(work_slots):
                if cancel.is_set():
                    break
                post_to_main(progress, i, slot.name)
                parts = slot.parts if slot.parts and len(slot.parts) > 1 else [slot.crop]
                if any(part.width <= 0 or part.height <= 0 for part in parts):
                    fails.append(slot.name)
                    continue
                base = os.path.splitext(slot.name)[0] or f"image_{i + 1}"
                out_ext = ".png" if slot.product or slot.ext == ".bmp" else slot.ext
                try:
                    image = read_working_image(slot)
                    if cancel.is_set():
                        del image
                        break
                    for index, part in enumerate(parts, 1):
                        if cancel.is_set():
                            break
                        name = (f"{base}_{index}{out_ext}" if len(parts) > 1
                                else f"{base}_cropped{out_ext}")
                        out = output.path_for(slot.path, name)
                        saved = save_cropped(image, part, out, cancel=cancel)
                        if not saved:
                            fails.append(slot.name)
                            break
                        ok += 1
                    del image
                except CropExportCancelled:
                    break
                except CropOutputError as exc:
                    return ok, fails, False, str(exc)
                except Exception:  # noqa: BLE001
                    fails.append(slot.name)
            return ok, fails, cancel.is_set(), ""

        def done(res, err):
            self._batch_dialog = None
            self._batch_running = False
            dlg.hide()
            self._sync_ui()
            dlg.deleteLater()
            if err:
                self.app.toast(f"{title}失败：{err}", "error")
                return
            ok, fails, cancelled, error = res
            if error:
                self.app.toast(f"{title}已停止，已导出 {ok} 张。{error}", "error")
                return
            msg = f"已取消，已导出 {ok} 张" if cancelled else f"{title}已完成，已导出 {ok} 张"
            if fails:
                msg += f"，失败 {len(fails)} 张，请检查原图和裁切区域"
            if ok:
                msg += f" → {output.root}"
            self.app.toast(msg, "warning" if fails else ("info" if cancelled else "success"))

        run_bg(job, done)

    # ---------- 状态刷新 ----------
    def _sync_ui(self):
        slot = self.active_slot()
        has = slot is not None
        ready = has and self._active_original is not None
        busy = self._auto_running or self._batch_running or self._import_running
        self.module_tabs.setEnabled(not self.has_active_tasks())
        total = len(self._slots)
        selected_count = len(self._selected_rows())
        if selected_count <= 1 and 0 <= self._active < total:
            selected_count = 1
        self.btn_undo.setEnabled(has and slot.history_index > 0)
        self.btn_redo.setEnabled(has and slot.history_index < len(slot.history) - 1)
        self.btn_auto.setEnabled(bool(self._slots) and not busy)
        self.btn_export.setEnabled(ready and not busy)
        self.btn_copy.setEnabled(ready and not busy)
        self.btn_clear.setEnabled(bool(self._slots) and not busy)
        self.btn_batch.setEnabled(bool(self._slots) and not busy)
        self.btn_select_all.setEnabled(bool(self._slots) and not busy)
        product = self._crop_mode == CROP_MODE_PRODUCT
        if self._auto_running:
            self.btn_auto.setText("自动对齐中…")
        elif selected_count > 1:
            self.btn_auto.setText(f"对齐所选 ({selected_count})")
            self.btn_batch.setText(
                f"导出所选 ({selected_count})" if selected_count < total
                else f"批量导出 ({total})")
        else:
            self.btn_auto.setText("自动对齐")
            self.btn_batch.setText("批量导出")
        if selected_count > 1:
            self.btn_auto.setToolTip(
                (f"对所选 {selected_count} 张周边扫描件批量识别边界并拉直" if product
                 else f"对所选 {selected_count} 张图片批量识别内容边界"))
            if selected_count < total:
                self.btn_batch.setToolTip(
                    f"仅导出所选 {selected_count} 张图片；周边模式统一导出 PNG"
                    if product else f"仅导出所选 {selected_count} 张图片")
            else:
                self.btn_batch.setToolTip(
                    f"导出全部 {total} 张图片；周边模式统一导出 PNG" if product
                    else f"导出全部 {total} 张图片")
        else:
            self.btn_auto.setToolTip(
                "识别周边商品边界并自动拉直（保持原始像素尺寸，导出 PNG）" if product
                else "自动识别内容边界并裁掉黑边")
            self.btn_batch.setToolTip(
                "全部周边按各自裁切区域导出 PNG" if product else "全部网图按各自裁切区域导出")
        if total == 0:
            self.list_count_label.setText("0 张")
        elif selected_count > 1:
            self.list_count_label.setText(f"已选 {selected_count} / {total} 张")
        else:
            self.list_count_label.setText(f"{total} 张")
        self.btn_select_all.setText(
            "取消全选" if total > 1 and selected_count == total else "全选")
        if has:
            self.btn_size.setText(f"{slot.crop.width} × {slot.crop.height} px")
            self.file_label.setText(slot.name)
            self.file_label.setToolTip(slot.path)
            angle = f" · 拉直 {slot.angle:+.1f}°" if slot.work_box is not None else ""
            multi = f" · 多图 {len(slot.parts)} 张" if slot.parts else ""
            self.status_label.setText(
                self._load_error or (f"原图 {slot.width}×{slot.height} · "
                f"裁切 {slot.crop.width}×{slot.crop.height}{angle}{multi}" +
                (" · 正在读取原图…" if not ready else "")))
            self.status_label.setToolTip("拖动参考线裁切；Ctrl+Z 撤销，Ctrl+Y 重做，Shift 加速")
            for i in range(self.list_widget.count()):
                if self.list_widget.item(i).data(Qt.UserRole) == slot.sid:
                    self._apply_item_text(self.list_widget.item(i), slot)
        else:
            self.btn_size.setText("— × — px")
            self.file_label.setText("")
            self.file_label.setToolTip("")
            self.status_label.setText(
                ("将周边扫描件拖入窗口，自动匹配扫描规则并处理；或双击左侧图片列表导入图片或文件夹"
                 "（BMP 导入后导出 PNG）" if self._crop_mode == CROP_MODE_PRODUCT else
                 "将图片拖入窗口，或双击左侧图片列表导入图片或文件夹") if not self._slots else
                "选择左侧图片开始裁切")
            self.status_label.setToolTip(self.status_label.text())

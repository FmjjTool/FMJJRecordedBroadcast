"""实用工具 · 套版封面制作页：底图 + 标题/日期/备注三段文字的封面生成器。

核心设计：
- 渲染：QPainter + QImage（Antialiasing + TextAntialiasing），系统级字体渲染
- 预览/导出分离：预览固定 960x540 小画布轻量重绘，导出按所选分辨率完整重渲染
- 实时渲染：参数变更走 10ms 节流（活跃期间不重启防饿死），文字/滑条/拖动即时跟手不卡顿
- 全参数比例化：字号 = px/1080、位置 x_ratio/y_ratio 按画布比例存储，
  1080p/2K/4K 分辨率切换布局不乱
- 文字自动换行（不超过 70% 画布宽）+ 溢出自动缩小字号（最小阈值）
- 模板：JSON 存三字段样式与位置比例 + 记忆当时所用底图路径（不保存文字内容）
- 底图选择：方块平铺缩略图浏览全部扫描图片，指定哪张作为底图（蒙版）
- 交互规范：下拉/滑条/数字框均不响应滚轮改值（滚轮专用于滚动页面）；
  字体下拉可直接输入字体名识别（无效字体名自动回退）；颜色选择用内置
  主题色板（预设色 + 十六进制 / RGB 输入），不弹系统原生黑窗
- 导出：PNG / JPG（质量 60~100）
"""

import json
import os
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from toolbox.memory_cache import ByteLRU

from PySide6.QtCore import QDate, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QIcon, QImage, QImageReader,
    QPainter, QPainterPath, QPalette, QPen, QPixmap, QTextCharFormat, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QCalendarWidget, QCheckBox, QComboBox, QDateEdit, QDialog, QDoubleSpinBox,
    QFileDialog, QFontComboBox, QFrame, QGridLayout, QGroupBox, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QListView,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSlider, QSpinBox,
    QSplitter, QTextEdit, QVBoxLayout, QWidget,
)

from toolbox import image_render
from gui_qt.image_export import save_qimage
from toolbox.config_manager import export_output_dir, get_config_dir
from toolbox.image_crop_output import CropDestination, CropOutputError

from gui_qt.common import icon_btn_style, post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.safe_image import ImageSafetyError, image_qimage
from gui_qt.theme import current_palette, is_dark
from gui_qt.toolbox_common import ElidedLabel

# ==================== 常量 ====================

# 默认模板取导出图 token；底图/用户自定义颜色仍以用户选择为准。
_CANVAS_TOKENS = image_render.tokens("dark")
DEFAULT_TEXT_COLOR = _CANVAS_TOKENS["text"]
CANVAS_BG_FALLBACK = _CANVAS_TOKENS["bg"]   # 无底图/留白时的画布底色
FIELD_KEYS = ("title", "date", "remark")
FIELD_LABELS = {"title": "标题", "date": "日期", "remark": "备注"}
FIELD_PLACEHOLDERS = {
    "title": "封面标题",
    "date": "日期，如 2026-09-05",
    "remark": "备注（可换行，留空不显示）",
}

DEFAULT_FONT_FAMILY = "Microsoft YaHei"
CANVAS_REF_H = 1080          # 字号比例基准高度（font_size_ratio = px / 1080）
PREVIEW_W, PREVIEW_H = 960, 540
TEXT_MAX_WIDTH_RATIO = 0.7    # 文字块最大宽度占画布比例
TEXT_MAX_HEIGHT_RATIO = 0.88 # 触发自动缩小字号的高度阈值
MIN_FONT_PX = 12
FONT_SIZE_MIN, FONT_SIZE_MAX = 20, 300   # 滑条范围（1080p 基准 px）

FIT_CROP = "crop"            # 裁剪填充（KeepAspectRatioByExpanding）
FIT_CONTAIN = "contain"      # 完整包含（KeepAspectRatio 留白）
FIT_ITEMS = [("裁剪填充(默认)", FIT_CROP), ("完整包含(留白)", FIT_CONTAIN)]
ALIGN_ITEMS = [("居中", "center"), ("左对齐", "left"), ("右对齐", "right")]

EXPORT_RESOLUTIONS = ["1920x1080", "2560x1440", "3840x2160", "1280x720"]
JPG_QUALITY_MIN, JPG_QUALITY_MAX, JPG_QUALITY_DEFAULT = 60, 100, 95
_SAFE_BACKGROUND_EXTS = {
    "jpg", "jpeg", "jpe", "jfif", "png", "gif", "webp", "bmp",
    "avif", "tif", "tiff", "heif", "heic", "ico",
}
_SAFE_BACKGROUND_FORMATS = (
    "JPEG", "PNG", "GIF", "WEBP", "BMP", "AVIF", "TIFF", "HEIF", "ICO",
)

# 滚轮拦截/弹窗主题控件（见 NoWheelMixin / force_combo_popup_theme）
COMBO_POPUP_BG = {"light": "#ffffff", "dark": "#23262f"}
COMBO_POPUP_FG = {"light": "#2f3440", "dark": "#c6cbd6"}
COMBO_POPUP_SEL = {"light": "#2a6a9c", "dark": "#2a5a8c"}

TEMPLATE_VERSION = 1
_CONFIG_SECTION = "cover_maker"



# ==================== 数据模型 ====================

@dataclass
class FieldState:
    """单个文字字段的完整状态（全部参数比例化存储）。"""

    text: str = ""
    font_family: str = DEFAULT_FONT_FAMILY
    font_size_ratio: float = 48.0 / CANVAS_REF_H   # 字号 = 画布高度 x 比例
    color: str = DEFAULT_TEXT_COLOR
    bold: bool = False
    italic: bool = False
    alignment: str = "center"   # left/center/right
    x_ratio: float = 0.5        # 文字块水平锚点（对齐方式决定锚点含义）
    y_ratio: float = 0.5        # 文字块垂直中心

    def to_dict(self, include_text: bool = True) -> Dict[str, Any]:
        d = {
            "font_family": self.font_family,
            "font_size_ratio": round(float(self.font_size_ratio), 6),
            "color": self.color,
            "bold": bool(self.bold),
            "italic": bool(self.italic),
            "alignment": self.alignment,
            "x_ratio": round(float(self.x_ratio), 6),
            "y_ratio": round(float(self.y_ratio), 6),
        }
        if include_text:
            d["text"] = self.text
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any], base: Optional["FieldState"] = None) -> "FieldState":
        st = base if base is not None else cls()
        st.font_family = str(data.get("font_family") or st.font_family)
        try:
            st.font_size_ratio = float(data.get("font_size_ratio", st.font_size_ratio))
        except (TypeError, ValueError):
            pass
        color = str(data.get("color") or st.color)
        st.color = color if QColor(color).isValid() else st.color
        st.bold = bool(data.get("bold", st.bold))
        st.italic = bool(data.get("italic", st.italic))
        alignment = str(data.get("alignment") or st.alignment)
        st.alignment = alignment if alignment in ("left", "center", "right") else st.alignment
        for key in ("x_ratio", "y_ratio"):
            try:
                setattr(st, key, float(data.get(key, getattr(st, key))))
            except (TypeError, ValueError):
                pass
        if "text" in data:
            st.text = str(data.get("text") or "")
        return st


def default_states() -> Dict[str, FieldState]:
    """默认三字段布局：三行垂直居中。"""
    return {
        "title": FieldState(font_size_ratio=88.0 / CANVAS_REF_H, y_ratio=0.38),
        "date": FieldState(font_size_ratio=44.0 / CANVAS_REF_H, y_ratio=0.55),
        "remark": FieldState(font_size_ratio=32.0 / CANVAS_REF_H, y_ratio=0.68),
    }


# ==================== 渲染引擎 ====================

def _supported_image_exts() -> set:
    exts = set()
    for fmt in QImageReader.supportedImageFormats():
        try:
            exts.add(bytes(fmt).decode("utf-8").lower())
        except Exception:
            continue
    exts.update({"jpg", "jpeg"})
    return exts & _SAFE_BACKGROUND_EXTS


def _resolve_font_family(family: str) -> str:
    """字体不存在时回退默认字体（模板加载/配置恢复用）。"""
    text = str(family or "").strip()
    if not text:
        return DEFAULT_FONT_FAMILY
    try:
        families = set(QFontDatabase.families())
    except Exception:
        return text
    if text in families:
        return text
    return DEFAULT_FONT_FAMILY


def _font_family_exists(family: str) -> bool:
    """字体下拉输入校验：字体名是否真实存在。

    环境无法枚举字体（如离屏平台字体库为空）时按存在处理，保持输入可用。
    """
    try:
        families = QFontDatabase.families()
    except Exception:
        return True
    if not families:
        return True
    return family in families


def _build_font(state: FieldState, canvas_h: int) -> QFont:
    px = max(MIN_FONT_PX, int(round(state.font_size_ratio * canvas_h)))
    font = QFont(state.font_family)
    font.setPixelSize(px)
    font.setBold(state.bold)
    font.setItalic(state.italic)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def _measure_block(text: str, font: QFont, max_w: float
                   ) -> Tuple[QTextLayout, List, float, float]:
    """按最大宽度自动换行排版，返回 (layout, 行列表, 块宽, 块高)。"""
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.setCacheEnabled(True)
    lines: List = []
    layout.beginLayout()
    while True:
        line = layout.createLine()
        if not line.isValid():
            break
        line.setLineWidth(max_w)
        lines.append(line)
    layout.endLayout()
    block_w = 0.0
    total_h = 0.0
    for line in lines:
        block_w = max(block_w, line.naturalTextWidth())
        total_h += line.height()
    return layout, lines, block_w, total_h


def render_cover(width: int, height: int, bg: Optional[QImage], fit_mode: str,
                 states: Dict[str, FieldState],
                 y_shift_ratio: float = 0.0) -> Tuple[QImage, Dict[str, QRectF]]:
    """渲染封面画布，返回 (图像, 各字段文字块几何区域)。

    bg 为已按画布尺寸缓存缩放的底图（或原始图，内部二次等比缩放为幂等操作）。
    geoms 用于预览区拖动命中测试（画布坐标系）。
    """
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(CANVAS_BG_FALLBACK))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    # 1. 底图
    if bg is not None and not bg.isNull():
        aspect = (Qt.AspectRatioMode.KeepAspectRatioByExpanding if fit_mode == FIT_CROP
                  else Qt.AspectRatioMode.KeepAspectRatio)
        if bg.width() == width and bg.height() == height:
            painter.drawImage(0, 0, bg)
        else:
            scaled = bg.scaled(width, height, aspect,
                               Qt.TransformationMode.SmoothTransformation)
            painter.drawImage((width - scaled.width()) // 2,
                              (height - scaled.height()) // 2, scaled)

    # 2. 三段文字
    geoms: Dict[str, QRectF] = {}
    max_w = float(int(width * TEXT_MAX_WIDTH_RATIO))
    for key in FIELD_KEYS:
        state = states.get(key)
        if state is None or not (state.text or "").strip():
            continue
        font = _build_font(state, height)
        layout, lines, block_w, total_h = _measure_block(state.text, font, max_w)
        # 溢出自动缩小字号（最小阈值兜底）
        tries = 0
        while (total_h > height * TEXT_MAX_HEIGHT_RATIO
               and font.pixelSize() > MIN_FONT_PX and tries < 24):
            font.setPixelSize(max(MIN_FONT_PX, int(font.pixelSize() * 0.9)))
            layout, lines, block_w, total_h = _measure_block(state.text, font, max_w)
            tries += 1

        # 位置锚点：x_ratio 为水平锚（左对齐=左边线 / 居中=中心 / 右对齐=右边线），
        # y_ratio 为块垂直中心；再叠加整体 Y 轴微调
        ax = state.x_ratio * width
        ay = (state.y_ratio + y_shift_ratio) * height
        if state.alignment == "left":
            x0 = ax
        elif state.alignment == "right":
            x0 = ax - block_w
        else:
            x0 = ax - block_w / 2.0
        y0 = ay - total_h / 2.0
        # 边界钳制：文字块保持在画布内
        if block_w <= width:
            x0 = min(max(x0, 4.0), width - block_w - 4.0)
        else:
            x0 = (width - block_w) / 2.0
        if total_h <= height:
            y0 = min(max(y0, 4.0), height - total_h - 4.0)
        else:
            y0 = (height - total_h) / 2.0

        # 逐行设置位置实现块内对齐，随后整体平移绘制
        cum = 0.0
        for line in lines:
            lw = line.naturalTextWidth()
            if state.alignment == "left":
                dx = 0.0
            elif state.alignment == "right":
                dx = block_w - lw
            else:
                dx = (block_w - lw) / 2.0
            line.setPosition(QPointF(dx, cum))
            cum += line.height()

        painter.setPen(QColor(state.color))
        layout.draw(painter, QPointF(x0, y0))
        geoms[key] = QRectF(x0, y0, block_w, total_h)

    painter.end()
    return image, geoms


# ==================== 配置 / 模板持久化 ====================

def _config_json_path() -> Path:
    return get_config_dir() / "config.json"


def _read_cover_config() -> Dict[str, Any]:
    try:
        with open(_config_json_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        section = data.get(_CONFIG_SECTION)
        return dict(section) if isinstance(section, dict) else {}
    except Exception:
        return {}


def _write_cover_config(section: Dict[str, Any]) -> None:
    data: Dict[str, Any] = {}
    try:
        with open(_config_json_path(), "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        pass
    data[_CONFIG_SECTION] = section
    try:
        with open(_config_json_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _templates_dir() -> Path:
    d = get_config_dir() / "cover_templates"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sanitize_template_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", str(name).strip())
    cleaned = cleaned.strip("._")
    return cleaned[:60] or "模板"


def template_dict_from_states(states: Dict[str, FieldState]) -> Dict[str, Dict[str, Any]]:
    """模板负载：三字段样式与位置比例（不含底图与文字内容）。"""
    return {k: states[k].to_dict(include_text=False) for k in FIELD_KEYS if k in states}


def apply_template_to_states(states: Dict[str, FieldState],
                             data: Dict[str, Any]) -> List[str]:
    """把模板负载应用到 states（保留当前文字内容），返回警告列表。"""
    warnings: List[str] = []
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        return ["模板数据损坏：缺少 fields 字段"]
    for key in FIELD_KEYS:
        item = fields.get(key)
        if not isinstance(item, dict):
            warnings.append(f"{FIELD_LABELS.get(key, key)} 缺失，保留原样式")
            continue
        states[key] = FieldState.from_dict(item, base=states[key])
        family = _resolve_font_family(states[key].font_family)
        if family != states[key].font_family:
            warnings.append(f"{FIELD_LABELS.get(key, key)} 字体「{states[key].font_family}」"
                           f"不存在，回退 {family}")
            states[key].font_family = family
    return warnings


def _restore_states(data: Any) -> Dict[str, FieldState]:
    states = default_states()
    if isinstance(data, dict):
        for key in FIELD_KEYS:
            if isinstance(data.get(key), dict):
                states[key] = FieldState.from_dict(data[key], base=states[key])
                states[key].font_family = _resolve_font_family(states[key].font_family)
    return states


# ==================== 底图引擎 ====================

class BackgroundProvider:
    """底图文件夹递归扫描 + 随机抽取 + 按目标尺寸缩放缓存。"""

    def __init__(self, folder: Optional[Path]):
        self.folder = Path(folder) if folder else None
        self.files: List[Path] = []
        self._scaled_cache = ByteLRU(64 * 1024 * 1024,
                                     size_of=lambda img: img.sizeInBytes(), max_items=8)
        self._original: Optional[QImage] = None
        self._original_path: Optional[str] = None
        self._last_pick: Optional[Path] = None
        self.scan()

    def scan(self) -> int:
        from toolbox.asset_scan import iter_media_paths
        exts = {"." + ext for ext in _supported_image_exts()}
        files = []
        if self.folder:
            try:
                files = [Path(path) for path in iter_media_paths(self.folder, exts, use_index=False)]
            except (OSError, ValueError):
                # 拒绝读取不安全或变化中的目录，不能继续展示上一次扫描的内容。
                files = []
        self.files = files
        self.clear_memory()
        return len(files)

    def clear_memory(self):
        self._scaled_cache.clear()
        self._original = None
        self._original_path = None

    def set_folder(self, folder: Path) -> int:
        self.folder = Path(folder)
        self._last_pick = None
        return self.scan()

    def random_path(self) -> Optional[Path]:
        if not self.files:
            return None
        pool = [f for f in self.files if f != self._last_pick] or self.files
        pick = random.choice(pool)
        self._last_pick = pick
        return pick

    def _load_original(self, path: Path) -> Optional[QImage]:
        key = str(path)
        if self._original_path == key and self._original is not None:
            return self._original
        try:
            img = image_qimage(
                path,
                max_bytes=20 * 1024 * 1024,
                max_pixels=40_000_000,
                max_side=8192,
                max_frames=128,
                max_total_pixels=80_000_000,
                side=8192,
                allowed_formats=_SAFE_BACKGROUND_FORMATS,
            )
        except ImageSafetyError:
            return None
        except Exception:
            return None
        if img.isNull() or img.width() <= 0 or img.height() <= 0:
            self._original = None
            self._original_path = None
            return None
        if img.sizeInBytes() <= 64 * 1024 * 1024:
            self._original = img
            self._original_path = key
        else:
            self._original = self._original_path = None
        return img

    def scaled_background(self, path: Path, w: int, h: int, mode: str) -> Optional[QImage]:
        """按目标尺寸与适配模式返回缩放缓存底图（找不到/解码失败返回 None）。"""
        key = (str(path), w, h, mode)
        cached = self._scaled_cache.get(key)
        if cached is not None:
            return cached
        original = self._load_original(path)
        if original is None:
            return None
        aspect = (Qt.AspectRatioMode.KeepAspectRatioByExpanding if mode == FIT_CROP
                  else Qt.AspectRatioMode.KeepAspectRatio)
        scaled = original.scaled(w, h, aspect, Qt.TransformationMode.SmoothTransformation)
        self._scaled_cache[key] = scaled
        return scaled


def cover_template_snapshot(page=None) -> Dict[str, Any]:
    """封面制作页当前样式快照；页面未构造时按已保存配置与底图文件夹重建。"""
    if page is not None:
        try:
            from shiboken6 import isValid
            if isValid(page) and hasattr(page, "current_template_snapshot"):
                snapshot = page.current_template_snapshot()
                if isinstance(snapshot, dict):
                    return snapshot
        except Exception:  # noqa: BLE001 - 页面状态不可用时回退已保存配置
            pass
    section = _read_cover_config()
    states = _restore_states(section.get("fields"))
    try:
        y_shift = max(-0.3, min(0.3, float(section.get("y_shift") or 0.0)))
    except (TypeError, ValueError):
        y_shift = 0.0
    fit_mode = str(section.get("fit_mode") or FIT_CROP)
    if fit_mode not in (FIT_CROP, FIT_CONTAIN):
        fit_mode = FIT_CROP
    export_resolution = str(section.get("export_resolution") or EXPORT_RESOLUTIONS[0])
    if export_resolution not in EXPORT_RESOLUTIONS:
        export_resolution = EXPORT_RESOLUTIONS[0]
    try:
        jpg_quality = max(JPG_QUALITY_MIN, min(
            JPG_QUALITY_MAX, int(section.get("jpg_quality") or JPG_QUALITY_DEFAULT)))
    except (TypeError, ValueError):
        jpg_quality = JPG_QUALITY_DEFAULT
    bg_path = str(section.get("bg_path") or "")
    if not bg_path or not Path(bg_path).is_file():
        stored_folder = str(section.get("bg_folder") or "")
        if stored_folder and Path(stored_folder).is_dir():
            folder = Path(stored_folder)
        else:
            try:
                folder = export_output_dir("cover_source", create=False)
            except OSError:
                folder = None
        picked = BackgroundProvider(folder).random_path()
        bg_path = str(picked) if picked is not None else ""
    return {
        "version": TEMPLATE_VERSION,
        "bg": bg_path,
        "fields": {key: states[key].to_dict(include_text=True) for key in FIELD_KEYS},
        "fit_mode": fit_mode,
        "y_shift": round(float(y_shift), 4),
        "export_resolution": export_resolution,
        "jpg_quality": jpg_quality,
        "remark": states["remark"].text,
    }


# ==================== 滚轮拦截 / 弹窗主题控件 ====================

def _combo_popup_colors():
    side = "dark" if is_dark() else "light"
    return COMBO_POPUP_BG[side], COMBO_POPUP_FG[side], COMBO_POPUP_SEL[side]


def _style_popup_view(view) -> None:
    """把下拉/补全列表视图按当前主题着色（autoFill + 调色板 + 内联 QSS 双保险）。"""
    bg, fg, sel = _combo_popup_colors()
    view.setAutoFillBackground(True)
    pal = view.palette()
    pal.setColor(view.backgroundRole(), QColor(bg))
    pal.setColor(QPalette.ColorRole.Text, QColor(fg))
    pal.setColor(QPalette.ColorRole.Base, QColor(bg))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(sel))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    view.setPalette(pal)
    view.setStyleSheet(
        f"QAbstractItemView {{ background: {bg}; color: {fg}; "
        f"selection-background-color: {sel}; selection-color: #ffffff; }}")


def force_combo_popup_theme(combo) -> None:
    """强制组合框下拉弹窗跟随应用主题。

    Windows 深色系统下 QSS 对弹窗容器可能只应用文字色不填充背景 →
    弹出黑窗面。这里每次打开前显式设置视图与容器的 autoFillBackground、
    调色板与内联样式，确保按当前主题绘制（所选用色值不在主题重映射
    表内，auto_remap 不会二次改写；每次 showPopup 重套，主题切换自愈）。
    """
    view = combo.view()
    _style_popup_view(view)
    container = view.parentWidget()
    if container is not None:
        container.setAutoFillBackground(True)
        cpal = container.palette()
        cpal.setColor(container.backgroundRole(), QColor(_combo_popup_colors()[0]))
        container.setPalette(cpal)


class NoWheelMixin:
    """滚轮不改变值：忽略滚轮事件让它冒泡给外层 QScrollArea 滚动页面。"""

    def wheelEvent(self, event):
        event.ignore()


class NoWheelComboBox(NoWheelMixin, QComboBox):
    def showPopup(self):
        force_combo_popup_theme(self)
        super().showPopup()


class NoWheelFontComboBox(NoWheelMixin, QFontComboBox):
    """字体下拉：滚轮不改值；可编辑（输入字体名回车即识别，无效名回退）；
    下拉弹窗与输入补全列表均强制跟随应用主题（补全列表不是 QComboBox
    子控件，全局 QSS 的 QComboBox QAbstractItemView 选择器匹配不到它，
    必须显式套色，否则深色系统下输入时弹黑窗）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self._comp_popup: Optional[QListView] = None
        comp = self.completer()
        if comp is not None:
            self._comp_popup = QListView()
            _style_popup_view(self._comp_popup)
            comp.setPopup(self._comp_popup)
        line = self.lineEdit()
        if line is not None:
            line.textEdited.connect(self._restyle_completer)

    def _restyle_completer(self, _text: str = ""):
        if self._comp_popup is not None:
            _style_popup_view(self._comp_popup)

    def showPopup(self):
        force_combo_popup_theme(self)
        self._restyle_completer()
        super().showPopup()


class NoWheelSpinBox(NoWheelMixin, QSpinBox):
    pass


class NoWheelDoubleSpinBox(NoWheelMixin, QDoubleSpinBox):
    pass


class NoWheelSlider(NoWheelMixin, QSlider):
    pass


# ==================== 底图选择对话框 ====================

class BackgroundPickerDialog(QDialog):
    """底图选择：统一方块平铺浏览扫描到的全部图片，指定哪张作为底图（蒙版）。

    每张图片占据固定尺寸的方块格（图标区内等比缩放居中），网格整齐不随
    图片宽高比参差；缩略图在后台线程逐张生成（受控图片 worker 按目标尺寸
    解码，避免整图解码大图），当前底图优先加载并预选中；支持按文件名
    实时筛选。
    """

    TILE = 168          # 方块图标区边长（逻辑像素）
    GRID_W = 184        # 格宽 = 图标 + 间距
    GRID_H = 216        # 格高 = 图标 + 两行文件名 + 间距

    def __init__(self, files: List[Path], current_path: Optional[Path],
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._files = list(files)
        self._dpr = max(1.0, float(self.devicePixelRatioF()))
        self.setWindowTitle(f"选择底图（共 {len(self._files)} 张）")
        self.resize(1000, 640)

        v = QVBoxLayout(self)
        top = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("按文件名筛选（实时）")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        top.addWidget(self.filter_edit, 1)
        self.count_label = QLabel(f"{len(self._files)} 张")
        top.addWidget(self.count_label)
        v.addLayout(top)

        self.listw = QListWidget()
        self.listw.setViewMode(QListWidget.ViewMode.IconMode)
        self.listw.setIconSize(QSize(self.TILE, self.TILE))
        self.listw.setGridSize(QSize(self.GRID_W, self.GRID_H))
        self.listw.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.listw.setMovement(QListWidget.Movement.Static)
        self.listw.setSpacing(8)
        self.listw.setWordWrap(True)
        self.listw.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.listw.itemDoubleClicked.connect(lambda _item: self.accept())
        v.addWidget(self.listw, 1)

        hint = QLabel("双击或选中后点「使用此图」；缩略图后台生成")
        hint.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        v.addWidget(hint)

        btns = QHBoxLayout()
        use_btn = QPushButton("使用此图")
        use_btn.setDefault(True)
        use_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(use_btn)
        btns.addStretch(1)
        btns.addWidget(cancel_btn)
        v.addLayout(btns)

        current_row = -1
        cell = QSize(self.GRID_W, self.GRID_H)
        for i, path in enumerate(self._files):
            item = QListWidgetItem(path.name)
            # 显式占满整格：不依赖图标异步到达后的动态尺寸（图标未到时 item
            # 只有文字高度，曾把整格压成细条），选中框也完整覆盖方块
            item.setSizeHint(cell)
            item.setData(int(Qt.ItemDataRole.UserRole), str(path))
            self.listw.addItem(item)
            if current_path is not None and path == Path(current_path):
                current_row = i
        if current_row >= 0:
            self.listw.setCurrentRow(current_row)
        elif self._files:
            self.listw.setCurrentRow(0)
        self._start_thumbnails(current_row)

    # ---------- 缩略图后台生成 ----------

    def _start_thumbnails(self, priority_row: int):
        order = list(range(len(self._files)))
        if priority_row >= 0 and priority_row < len(order):
            order.remove(priority_row)
            order.insert(0, priority_row)

        def job():
            for i in order:
                post_to_main(self._set_icon, i, self._decode_thumb(self._files[i]))

        run_bg(job, lambda _r, _e: None)

    def _decode_thumb(self, path: Path) -> Optional[QImage]:
        """解码为方块缩略图：整图等比缩放后居中合成到 TILE×TILE 方形画布。

        每张缩略图都是统一正方形（与图标区同尺寸），网格因此完全整齐；
        按屏幕 DPR 放大解码保证高分屏清晰；解码失败返回 None。
        """
        try:
            side = min(2048, max(1, int(round(self.TILE * self._dpr))))
            img = image_qimage(
                path,
                max_bytes=20 * 1024 * 1024,
                max_pixels=40_000_000,
                max_side=8192,
                max_frames=128,
                max_total_pixels=80_000_000,
                side=side,
                allowed_formats=("JPEG", "PNG", "GIF", "WEBP", "BMP"),
            )
            if img.isNull():
                return None
            canvas = QImage(side, side, QImage.Format.Format_ARGB32)
            canvas.fill(Qt.GlobalColor.transparent)
            painter = QPainter(canvas)
            x = (side - img.width()) // 2
            y = (side - img.height()) // 2
            painter.drawImage(x, y, img)
            painter.end()
            canvas.setDevicePixelRatio(self._dpr)
            return canvas
        except ImageSafetyError:
            return None
        except Exception:
            return None

    def _set_icon(self, index: int, img: Optional[QImage]):
        if img is None:
            return
        try:
            item = self.listw.item(index)
            if item is not None:
                item.setIcon(QIcon(QPixmap.fromImage(img)))
        except RuntimeError:
            pass  # 对话框已关闭（C++ 对象已销毁）

    # ---------- 筛选与选择 ----------

    def _apply_filter(self, text: str):
        needle = str(text).strip().lower()
        visible = 0
        for row in range(self.listw.count()):
            item = self.listw.item(row)
            match = not needle or needle in item.text().lower()
            item.setHidden(not match)
            if match:
                visible += 1
        self.count_label.setText(f"{visible}/{len(self._files)} 张")

    def selected_path(self) -> Optional[Path]:
        item = self.listw.currentItem()
        if item is None:
            return None
        return Path(str(item.data(int(Qt.ItemDataRole.UserRole))))


# ==================== 主题化颜色选择 ====================

# 48 预设色：灰阶 8 级 + 8 色相 × 5 明度档（深→浅）
PRESET_COLORS = [
    "#000000", "#262626", "#4d4d4d", "#737373", "#999999", "#bfbfbf", "#e6e6e6", "#ffffff",
    "#b71c1c", "#bf360c", "#f9a825", "#1b5e20", "#006064", "#0d47a1", "#4a148c", "#880e4f",
    "#d32f2f", "#e65100", "#fbc02d", "#2e7d32", "#00838f", "#1565c0", "#6a1b9a", "#ad1457",
    "#ef5350", "#ff9800", "#fdd835", "#4caf50", "#26c6da", "#42a5f5", "#ab47bc", "#f06292",
    "#ef9a9a", "#ffb74d", "#fff176", "#a5d6a7", "#80deea", "#90caf9", "#ce93d8", "#f48fb1",
    "#ffcdd2", "#ffe0b2", "#fff9c4", "#c8e6c9", "#b2ebf2", "#bbdefb", "#e1bee7", "#f8bbd0",
]


class _ColorSwatch(QWidget):
    """颜色小方块：paintEvent 自绘（不经 QSS，避免主题色值重映射改写显示颜色）。

    单击选中；双击选中并直接确定。
    """

    clicked = Signal(str)
    double_clicked = Signal(str)

    def __init__(self, color: str, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._color = QColor(color)
        self._hover = False
        self.setFixedSize(30, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(self._color.name())

    def set_color(self, hex_color: str):
        color = QColor(hex_color)
        if color.isValid():
            self._color = color
            self.setToolTip(color.name())
            self.update()

    def color(self) -> QColor:
        return QColor(self._color)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(self._color)
        painter.setPen(QPen(QColor("#7a828f") if self._hover else QColor("#b8bfca"),
                           2 if self._hover else 1))
        painter.drawRoundedRect(QRectF(1, 1, self.width() - 2, self.height() - 2), 4, 4)
        painter.end()

    def enterEvent(self, _event):
        self._hover = True
        self.update()

    def leaveEvent(self, _event):
        self._hover = False
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._color.name())

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit(self._color.name())


class ColorPickerDialog(QDialog):
    """主题化文字颜色选择器：预设色板 + 十六进制 / RGB 输入识别。

    取代原生 QColorDialog（Windows 深色系统下弹黑窗）：整个对话框由全局
    明暗主题 QSS 渲染；色块自绘不参与主题重映射，显示颜色始终准确；
    RGB 数字框不响应滚轮（滚轮不改变值），输入即可识别。
    """

    def __init__(self, current: str = DEFAULT_TEXT_COLOR,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("选择文字颜色")
        self.setMinimumWidth(380)
        self._updating = False
        color = QColor(current)
        self._color = color if color.isValid() else QColor(DEFAULT_TEXT_COLOR)

        v = QVBoxLayout(self)

        preset_box = QGroupBox("预设颜色（双击直接应用）")
        grid = QGridLayout(preset_box)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setSpacing(4)
        for i, hexc in enumerate(PRESET_COLORS):
            sw = _ColorSwatch(hexc)
            sw.clicked.connect(self._apply_hex)
            sw.double_clicked.connect(self._accept_hex)
            grid.addWidget(sw, i // 8, i % 8)
        v.addWidget(preset_box)

        custom_box = QGroupBox("自定义颜色（十六进制或 RGB 输入即时识别）")
        cv = QGridLayout(custom_box)
        cv.setContentsMargins(8, 8, 8, 8)
        cv.setHorizontalSpacing(8)
        cv.setVerticalSpacing(6)

        self.preview_sw = _ColorSwatch(self._color.name())
        self.preview_sw.setFixedSize(64, 40)
        self.preview_sw.setCursor(Qt.CursorShape.ArrowCursor)
        self.preview_sw.setToolTip("当前颜色")
        cv.addWidget(self.preview_sw, 0, 0, 3, 1)

        cv.addWidget(QLabel("十六进制"), 0, 1)
        self.hex_edit = QLineEdit(self._color.name())
        self.hex_edit.setPlaceholderText("#RRGGBB，如 #ff5500")
        self.hex_edit.setFixedWidth(120)
        self.hex_edit.textChanged.connect(self._on_hex_changed)
        cv.addWidget(self.hex_edit, 0, 2)

        self._spins: Dict[int, NoWheelSpinBox] = {}
        for row, (name, ch) in enumerate((("R", 0), ("G", 1), ("B", 2)), start=1):
            spin = NoWheelSpinBox()
            spin.setRange(0, 255)
            spin.setValue(self._color.getRgb()[ch])
            spin.setFixedWidth(80)
            spin.valueChanged.connect(lambda _v, c=ch: self._on_spin_changed(c))
            self._spins[ch] = spin
            cv.addWidget(QLabel(name), row, 1)
            cv.addWidget(spin, row, 2)
        v.addWidget(custom_box)

        btns = QHBoxLayout()
        ok_btn = QPushButton("使用此颜色")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(ok_btn)
        btns.addStretch(1)
        btns.addWidget(cancel_btn)
        v.addLayout(btns)

    def selected_color(self) -> QColor:
        return QColor(self._color)

    # ---------- 内部同步 ----------

    def _set_color(self, color: QColor, source: str):
        if self._updating or not color.isValid():
            return
        self._updating = True
        try:
            self._color = QColor(color)
            self.preview_sw.set_color(self._color.name())
            if source != "hex":
                self.hex_edit.setText(self._color.name())
            if source != "spin":
                r, g, b, _a = self._color.getRgb()
                self._spins[0].setValue(r)
                self._spins[1].setValue(g)
                self._spins[2].setValue(b)
        finally:
            self._updating = False

    def _on_hex_changed(self, text: str):
        if self._updating:
            return
        m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(text).strip())
        if not m:
            return
        self._set_color(QColor(f"#{m.group(1)}"), "hex")

    def _on_spin_changed(self, _channel: int):
        if self._updating:
            return
        r, g, b = (self._spins[c].value() for c in (0, 1, 2))
        self._set_color(QColor(r, g, b), "spin")

    def _apply_hex(self, hexc: str):
        self._set_color(QColor(hexc), "swatch")

    def _accept_hex(self, hexc: str):
        self._set_color(QColor(hexc), "swatch")
        self.accept()


class CoverCalendarWidget(QCalendarWidget):
    def __init__(self, date_edit: "CoverDateEdit"):
        super().__init__(date_edit)
        self._date_edit = date_edit
        self.setObjectName("coverDateCalendar")
        self.setGridVisible(False)
        self.setVerticalHeaderFormat(
            QCalendarWidget.VerticalHeaderFormat.NoVerticalHeader)
        weekend_format = QTextCharFormat()
        weekend_format.setForeground(current_palette().color(QPalette.ColorRole.Text))
        for weekday in (Qt.DayOfWeek.Saturday, Qt.DayOfWeek.Sunday):
            self.setWeekdayTextFormat(weekday, weekend_format)
        self.setStyleSheet("""
            QCalendarWidget#coverDateCalendar {
                background: palette(base);
                color: palette(text);
            }
            QCalendarWidget#coverDateCalendar QWidget#qt_calendar_navigationbar {
                background: palette(alternate-base);
            }
            QCalendarWidget#coverDateCalendar QToolButton {
                color: palette(text);
                background: transparent;
                border: none;
                border-radius: 4px;
                padding: 2px;
            }
            QCalendarWidget#coverDateCalendar QToolButton:hover {
                background: palette(midlight);
                color: palette(link);
            }
            QCalendarWidget#coverDateCalendar QAbstractItemView {
                background: palette(base);
                color: palette(text);
                selection-background-color: palette(highlight);
                selection-color: palette(highlighted-text);
            }
        """)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._date_edit.text():
            today = QDate.currentDate()
            self.setCurrentPage(today.year(), today.month())


class CoverDateEdit(QDateEdit):
    """封面日期选择框，使用空日期哨兵保持可选填语义。"""

    EMPTY = QDate(1900, 1, 1)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("coverDateEdit")
        self.setStyleSheet("""
            QDateEdit#coverDateEdit {
                background: palette(base);
                color: palette(text);
                border: 1px solid palette(mid);
                border-radius: 6px;
                padding: 6px;
                selection-background-color: palette(highlight);
                selection-color: palette(highlighted-text);
            }
            QDateEdit#coverDateEdit:hover {
                border-color: palette(dark);
            }
            QDateEdit#coverDateEdit:focus {
                border-color: palette(highlight);
            }
            QDateEdit#coverDateEdit:disabled {
                background: palette(alternate-base);
                color: palette(placeholder-text);
                border-color: palette(shadow);
            }
        """)
        self.setCalendarPopup(True)
        self.setDisplayFormat("yyyy-MM-dd")
        self.setDateRange(self.EMPTY, QDate(2100, 12, 31))
        # Qt treats an empty special-value string as disabled, so keep a space
        # for the visual blank while text() returns the actual empty value.
        self.setSpecialValueText(" ")
        self.setDate(self.EMPTY)
        self.setToolTip("点击日历按钮选择日期，也可直接输入 yyyy-MM-dd")
        self._refresh_calendar()
        app = QApplication.instance()
        if app is not None:
            app.paletteChanged.connect(self._refresh_calendar)

    def _refresh_calendar(self, *_args):
        calendar = CoverCalendarWidget(self)
        current = self.date() if self.text() else QDate.currentDate()
        calendar.setCurrentPage(current.year(), current.month())
        if self.text():
            calendar.setSelectedDate(current)
        self.setCalendarWidget(calendar)

    def text(self) -> str:
        current = self.date()
        return "" if current == self.EMPTY else current.toString("yyyy-MM-dd")

    def setText(self, value: str) -> None:  # noqa: N802 - 兼容 QLineEdit 用法
        raw = str(value or "").strip()
        parsed = QDate.fromString(raw, "yyyy-MM-dd") if raw else QDate()
        valid = (parsed.isValid() and parsed != self.EMPTY
                 and self.minimumDate() <= parsed <= self.maximumDate())
        self.setDate(parsed if valid else self.EMPTY)

    def wheelEvent(self, event):
        event.ignore()


# ==================== 字段控制面板 ====================

class FieldPanel(QWidget):
    """单个文字字段控件组（文本/字体/字号/颜色/粗斜体/对齐），直接写入 FieldState。

    紧凑三行：字段名 + 对齐 / 文本输入 / 字体 + 字号 + 颜色 + B + I。
    """

    def __init__(self, key: str, label: str, multiline: bool, placeholder: str,
                 on_change: Callable[[], None],
                 on_attr_change: Optional[Callable[[Any, str], None]] = None,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.key = key
        self.multiline = multiline
        self._applying = False
        self.state: Optional[FieldState] = None
        self._on_change = on_change
        self._on_attr = on_attr_change

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        # 字段名 + 对齐
        head = QHBoxLayout()
        head.setSpacing(6)
        name = QLabel(label, self)
        name.setProperty("role", "sectionTitle")
        head.addWidget(name)
        head.addStretch(1)
        self.align_combo = NoWheelComboBox(self)
        self.align_combo.setToolTip("对齐方式（决定文字块水平锚点含义）")
        for text, _key in ALIGN_ITEMS:
            self.align_combo.addItem(text)
        self.align_combo.setFixedWidth(76)
        head.addWidget(self.align_combo)
        v.addLayout(head)

        # 文本
        self.date_clear_button: Optional[QPushButton] = None
        if multiline:
            self.text_edit = QTextEdit(self)
            self.text_edit.setPlaceholderText(placeholder)
            self.text_edit.setFixedHeight(58)
            self.text_edit.textChanged.connect(self._on_text_changed)
            v.addWidget(self.text_edit)
        elif key == "date":
            self.text_edit = CoverDateEdit(self)
            self.text_edit.dateChanged.connect(self._on_text_changed)
            date_row = QHBoxLayout()
            date_row.setSpacing(6)
            date_row.addWidget(self.text_edit, 1)
            self.date_clear_button = QPushButton("清空", self)
            self.date_clear_button.setProperty("variant", "secondary")
            self.date_clear_button.setFixedSize(52, 30)
            self.date_clear_button.setToolTip("清空日期")
            self.date_clear_button.clicked.connect(self._clear_date)
            date_row.addWidget(self.date_clear_button)
            v.addLayout(date_row)
        else:
            self.text_edit = QLineEdit(self)
            self.text_edit.setPlaceholderText(placeholder)
            self.text_edit.setClearButtonEnabled(True)
            self.text_edit.textChanged.connect(self._on_text_changed)
            v.addWidget(self.text_edit)

        # 字体 + 字号 + 颜色 + 粗斜体（一行排完，滚轮不改值）
        row = QHBoxLayout()
        row.setSpacing(6)
        self.font_combo = NoWheelFontComboBox(self)
        self.font_combo.setToolTip(
            "文字字体（下拉选择，或直接输入字体名回车识别；滚轮不改变字体）")
        self.font_combo.setMinimumWidth(80)
        self.font_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.font_combo.setMinimumContentsLength(6)
        self.font_combo.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Fixed)
        row.addWidget(self.font_combo, 1)
        self.size_spin = NoWheelSpinBox(self)
        self.size_spin.setRange(FONT_SIZE_MIN, FONT_SIZE_MAX)
        self.size_spin.setSingleStep(2)
        self.size_spin.setValue(48)
        self.size_spin.setFixedWidth(72)
        self.size_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.size_spin.setToolTip("1080p 基准字号（其他分辨率按画布高度等比缩放）")
        row.addWidget(self.size_spin)
        self.color_btn = QPushButton(self)
        self.color_btn.setFixedSize(30, 28)
        self.color_btn.setStyleSheet(icon_btn_style(
            emoji=False, extra="padding: 0; border: 1px solid palette(mid);"
                              " border-radius: 4px;"))
        self.color_btn.setToolTip("选择文字颜色")
        self.color_btn.clicked.connect(self._pick_color)
        row.addWidget(self.color_btn)
        self.bold_btn = QPushButton("B", self)
        self.bold_btn.setFixedSize(28, 28)
        self.bold_btn.setCheckable(True)
        self.bold_btn.setStyleSheet(icon_btn_style(
            emoji=False, extra="padding: 0; font-weight: bold;"))
        self.bold_btn.setToolTip("加粗")
        self.bold_btn.toggled.connect(self._on_bold)
        row.addWidget(self.bold_btn)
        self.italic_btn = QPushButton("I", self)
        self.italic_btn.setFixedSize(28, 28)
        self.italic_btn.setCheckable(True)
        self.italic_btn.setStyleSheet(icon_btn_style(
            emoji=False, extra="padding: 0; font-style: italic;"))
        self.italic_btn.setToolTip("斜体")
        self.italic_btn.toggled.connect(self._on_italic)
        row.addWidget(self.italic_btn)
        v.addLayout(row)

        self.font_combo.currentFontChanged.connect(self._on_font_changed)
        self.size_spin.valueChanged.connect(self._on_size_changed)
        self.align_combo.currentIndexChanged.connect(self._on_align_changed)

    # ---------- 状态同步 ----------

    def set_state(self, state: FieldState):
        self.state = state
        self._applying = True
        try:
            if self.multiline:
                self.text_edit.setPlainText(state.text)
            else:
                self.text_edit.setText(state.text)
                if self.key == "date":
                    state.text = self.text_edit.text()
            self.font_combo.setCurrentFont(QFont(state.font_family))
            size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX,
                                          round(state.font_size_ratio * CANVAS_REF_H)))
            self.size_spin.setValue(size)
            align_keys = [k for _t, k in ALIGN_ITEMS]
            index = align_keys.index(state.alignment) if state.alignment in align_keys else 0
            self.align_combo.setCurrentIndex(index)
            self.bold_btn.setChecked(state.bold)
            self.italic_btn.setChecked(state.italic)
            self._refresh_color_icon()
        finally:
            self._applying = False

    def _refresh_color_icon(self):
        color = QColor(self.state.color if self.state else DEFAULT_TEXT_COLOR)
        pm = QPixmap(16, 12)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QColor(current_palette().color(QPalette.ColorRole.Mid)))
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(0.5, 0.5, 15, 11), 2, 2)
        painter.end()
        self.color_btn.setIcon(QIcon(pm))
        self.color_btn.setIconSize(QSize(16, 12))
        self.color_btn.setToolTip(f"文字颜色 {color.name().upper()}")

    # ---------- 控件事件（写入 state） ----------

    def _notify(self):
        if self._on_change:
            self._on_change()

    def _notify_attr(self, attr: str):
        if self._on_attr:
            self._on_attr(self, attr)
        else:
            self._notify()

    def _on_text_changed(self):
        if self._applying or self.state is None:
            return
        self.state.text = (self.text_edit.toPlainText() if self.multiline
                            else self.text_edit.text())
        self._notify()

    def _clear_date(self):
        if self.key == "date" and isinstance(self.text_edit, CoverDateEdit):
            self.text_edit.setText("")

    def _on_font_changed(self, font: QFont):
        if self._applying or self.state is None:
            return
        family = font.family()
        if not family or family == self.state.font_family:
            return
        if not _font_family_exists(family):
            # 输入的不是有效字体名（如只打了前缀）：回滚下拉显示并保持原字体
            self._applying = True
            try:
                self.font_combo.setCurrentFont(QFont(self.state.font_family))
            finally:
                self._applying = False
            return
        self.state.font_family = family
        self._notify_attr("font")

    def _on_size_changed(self, value: int):
        if self._applying or self.state is None:
            return
        self.state.font_size_ratio = value / float(CANVAS_REF_H)
        self._notify_attr("size")

    def _on_align_changed(self, index: int):
        if self._applying or self.state is None:
            return
        keys = [k for _t, k in ALIGN_ITEMS]
        if 0 <= index < len(keys):
            self.state.alignment = keys[index]
        self._notify()

    def _on_bold(self, checked: bool):
        if self._applying or self.state is None:
            return
        self.state.bold = checked
        self._notify()

    def _on_italic(self, checked: bool):
        if self._applying or self.state is None:
            return
        self.state.italic = checked
        self._notify()

    def _pick_color(self):
        if self.state is None:
            return
        dlg = ColorPickerDialog(self.state.color, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        color = dlg.selected_color()
        if not color.isValid():
            return
        self.state.color = color.name()
        self._refresh_color_icon()
        self._notify_attr("color")

    # ---------- 同步样式（外部写入，不回调） ----------

    def apply_font_family(self, family: str):
        if self.state is None or self.state.font_family == family:
            return
        self.state.font_family = family
        self._applying = True
        try:
            self.font_combo.setCurrentFont(QFont(family))
        finally:
            self._applying = False

    def apply_color(self, color_hex: str):
        if self.state is None or self.state.color == color_hex:
            return
        self.state.color = color_hex
        self._refresh_color_icon()

    def apply_size_ratio(self, ratio: float):
        if self.state is None:
            return
        size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, round(ratio * CANVAS_REF_H)))
        if abs(self.state.font_size_ratio - ratio) < 1e-9:
            return
        self.state.font_size_ratio = size / float(CANVAS_REF_H)
        self._applying = True
        try:
            self.size_spin.setValue(size)
        finally:
            self._applying = False


# ==================== 预览画布（拖动定位） ====================

class CoverPreview(QWidget):
    """封面预览：等比缩放绘制 960x540 画布，支持鼠标拖动文字块更新位置比例。"""

    def __init__(self, on_drag: Optional[Callable[[str, float, float], None]] = None,
                 parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(480, 270)
        self.setToolTip("预览区可直接拖动文字调整位置")
        self._image = QImage()
        self._geoms: Dict[str, QRectF] = {}
        self._anchors: Dict[str, Tuple[float, float]] = {}
        self._drag_key: Optional[str] = None
        self._grab = QPointF()
        self._on_drag = on_drag
        self._empty = True

    def set_canvas(self, image: QImage, geoms: Dict[str, QRectF],
                   anchors: Dict[str, Tuple[float, float]], empty: bool = True):
        self._image = image
        self._geoms = geoms
        self._anchors = anchors
        self._empty = empty
        self.update()

    def _scale_offset(self) -> Tuple[float, QPointF]:
        if self._image.isNull():
            return 1.0, QPointF(0, 0)
        s = min(self.width() / float(self._image.width()),
                self.height() / float(self._image.height()))
        dx = (self.width() - self._image.width() * s) / 2.0
        dy = (self.height() - self._image.height() * s) / 2.0
        return s, QPointF(dx, dy)

    def _map_to_canvas(self, pos: QPointF) -> QPointF:
        s, off = self._scale_offset()
        return QPointF((pos.x() - off.x()) / s, (pos.y() - off.y()) / s)

    def _hit_test(self, canvas_pt: QPointF) -> Optional[str]:
        if self._image.isNull():
            return None
        for key, rect in self._geoms.items():
            expanded = rect.adjusted(-10, -10, 10, 10)
            if expanded.contains(canvas_pt):
                return key
        return None

    def paintEvent(self, _event):
        pal = current_palette()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.fillRect(self.rect(), pal.color(QPalette.ColorRole.AlternateBase))
        if self._image.isNull():
            painter.end()
            return

        s, off = self._scale_offset()
        target = QRectF(off.x(), off.y(),
                        self._image.width() * s, self._image.height() * s)
        clip = QPainterPath()
        clip.addRoundedRect(target, 8, 8)
        painter.save()
        painter.setClipPath(clip)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(target, self._image)
        painter.restore()
        painter.setPen(QPen(pal.color(QPalette.ColorRole.Shadow), 1))
        painter.drawRoundedRect(target.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)

        if self._empty:
            self._paint_empty_hint(painter, target, pal)

        if self._drag_key and self._drag_key in self._geoms:
            rect = self._geoms[self._drag_key]
            shown = QRectF(off.x() + rect.x() * s, off.y() + rect.y() * s,
                           rect.width() * s, rect.height() * s)
            painter.setPen(QPen(QColor(pal.color(QPalette.ColorRole.Link)), 1,
                                Qt.PenStyle.DashLine))
            painter.drawRect(shown)
        painter.end()

    def _paint_empty_hint(self, painter: QPainter, target: QRectF, pal: QPalette):
        """无底图时的画布内引导（只画在预览层，不进导出图）。"""
        pen = QPen(QColor(pal.color(QPalette.ColorRole.Mid)), 1,
                   Qt.PenStyle.DashLine)
        painter.setPen(pen)
        inner = target.adjusted(12, 12, -12, -12)
        painter.drawRoundedRect(inner, 6, 6)

        center = inner.center()
        if self._geoms:
            # 已有文字时只在顶部留一行提示，避免压住文字
            rect = QRectF(inner.x(), inner.y() + 8, inner.width(), 20)
            font = QFont()
            font.setPixelSize(12)
            painter.setFont(font)
            painter.setPen(QColor(pal.color(QPalette.ColorRole.PlaceholderText)))
            painter.drawText(rect, Qt.AlignmentFlag.AlignHCenter, "当前无底图")
            return

        font = QFont()
        font.setPixelSize(15)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(pal.color(QPalette.ColorRole.WindowText)))
        painter.drawText(QRectF(inner.x(), center.y() - 26, inner.width(), 22),
                         Qt.AlignmentFlag.AlignCenter, "暂无底图")
        font.setPixelSize(12)
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QColor(pal.color(QPalette.ColorRole.PlaceholderText)))
        painter.drawText(
            QRectF(inner.x() + 16, center.y() - 2, inner.width() - 32, 40),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            "用右上角「随机底图 / 选择底图 / 上传图片」添加底图")

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._image.isNull():
            return
        canvas_pt = self._map_to_canvas(event.position())
        key = self._hit_test(canvas_pt)
        if not key or key not in self._anchors:
            return
        self._drag_key = key
        xr, yr = self._anchors[key]
        anchor = QPointF(xr * self._image.width(), yr * self._image.height())
        self._grab = canvas_pt - anchor
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.update()

    def mouseMoveEvent(self, event):
        if self._image.isNull():
            return
        canvas_pt = self._map_to_canvas(event.position())
        if self._drag_key and self._drag_key in self._anchors:
            anchor = canvas_pt - self._grab
            xr = anchor.x() / float(self._image.width())
            yr = anchor.y() / float(self._image.height())
            if self._on_drag:
                self._on_drag(self._drag_key, xr, yr)
        else:
            hovered = self._hit_test(canvas_pt) is not None
            self.setCursor(Qt.CursorShape.SizeAllCursor if hovered
                           else Qt.CursorShape.ArrowCursor)

    def mouseReleaseEvent(self, _event):
        if self._drag_key:
            self._drag_key = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()


# ==================== 页面 ====================

class CoverMakerPage(BasePage):
    """实用工具 · 套版封面制作页。"""

    def __init__(self, app, bg_folder=None):
        super().__init__(app)
        section = _read_cover_config()

        self.states = _restore_states(section.get("fields"))
        self.y_shift = 0.0
        try:
            self.y_shift = max(-0.3, min(0.3, float(section.get("y_shift") or 0.0)))
        except (TypeError, ValueError):
            self.y_shift = 0.0
        self.fit_mode = str(section.get("fit_mode") or FIT_CROP)
        if self.fit_mode not in (FIT_CROP, FIT_CONTAIN):
            self.fit_mode = FIT_CROP
        self._export_resolution = str(section.get("export_resolution") or EXPORT_RESOLUTIONS[0])
        self._jpg_quality = JPG_QUALITY_DEFAULT
        try:
            self._jpg_quality = max(JPG_QUALITY_MIN,
                                    min(JPG_QUALITY_MAX, int(section.get("jpg_quality") or JPG_QUALITY_DEFAULT)))
        except (TypeError, ValueError):
            self._jpg_quality = JPG_QUALITY_DEFAULT
        sync = section.get("sync") if isinstance(section.get("sync"), dict) else {}
        self._sync = {
            "font": bool(sync.get("font", True)),
            "color": bool(sync.get("color", False)),
            "size": bool(sync.get("size", False)),
        }

        # 底图文件夹：显式参数 > 持久化 > 统一底图分类
        stored_folder = str(section.get("bg_folder") or "")
        if bg_folder:
            folder = Path(bg_folder)
        elif stored_folder and Path(stored_folder).is_dir():
            folder = Path(stored_folder)
        else:
            try:
                folder = export_output_dir("cover_source", create=False)
            except OSError:
                folder = None  # 路径异常时仍允许从界面选择其它底图文件夹
        self._custom_bg_folder = bool(bg_folder or (stored_folder and folder == Path(stored_folder)))
        self.provider = BackgroundProvider(folder)
        self._bg_path: Optional[Path] = None
        self.cached_export_image: Optional[QImage] = None
        self._icons: List[Tuple[QWidget, str, str]] = []

        # 预览节流定时器必须在构建控件前就绪：_restore_widgets 恢复滑条/数值框
        # 会触发 valueChanged -> _schedule_preview。
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(10)
        self._debounce.timeout.connect(self._render_preview)

        self._build_ui()
        self._restore_widgets(section)

        # 初始底图：上次使用（文件仍在）> 随机抽取
        stored_bg = str(section.get("bg_path") or "")
        if stored_bg and Path(stored_bg).is_file():
            self._bg_path = Path(stored_bg)
        else:
            initial = self.provider.random_path()
            if initial is not None:
                self._bg_path = initial
        self._render_preview()

    # ---------- UI ----------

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
        if role == "title":
            return pal.color(QPalette.ColorRole.Link).name()
        return pal.color(QPalette.ColorRole.ButtonText).name()

    def on_theme_changed(self):
        for widget, name, role in self._icons:
            self._apply_icon(widget, name, role)
        for panel in self.panels.values():
            panel._refresh_color_icon()
        self.preview.update()

    def on_hide(self):
        self._debounce.stop()
        self._discard_preview()

    def release_idle_memory(self):
        # 预载过但尚未展示的页面没有收到 on_hide。
        if self.isVisible() or self._debounce.isActive() or getattr(self, "_preview_released", False):
            return False
        self._discard_preview()
        return True

    def _discard_preview(self):
        self.provider.clear_memory()
        self.cached_export_image = None
        self.preview.set_canvas(QImage(), {}, {})
        self._preview_released = True

    def on_show(self):
        if getattr(self, "_preview_released", False):
            self._preview_released = False
            self._render_preview()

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

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        root.addWidget(self._build_toolbar())

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_left_panel())
        self.splitter.addWidget(self._build_right_panel())
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([366, 780])
        root.addWidget(self.splitter, 1)

    def _build_toolbar(self) -> QFrame:
        bar = QFrame(self)
        bar.setProperty("variant", "toolbar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 10, 12, 10)
        h.setSpacing(8)

        # 左段：底图文件夹（原左栏「底图」卡片并入这里）
        self.folder_label = ElidedLabel("")
        self.folder_label.setMinimumWidth(120)
        h.addWidget(self.folder_label, 1)

        self.bg_count_label = self._caption("0 张")
        self.bg_count_label.setMinimumWidth(36)
        self.bg_count_label.setToolTip("底图文件夹内可随机抽取的图片数量")
        h.addWidget(self.bg_count_label)

        self.folder_btn = QPushButton("更换文件夹", bar)
        self.folder_btn.setProperty("variant", "secondary")
        self.folder_btn.setToolTip("选择底图文件夹（递归扫描内部全部图片）")
        self.folder_btn.clicked.connect(self._on_change_bg_folder)
        self._register_icon(self.folder_btn, "folder")
        h.addWidget(self.folder_btn)

        self.rescan_btn = QPushButton("重新扫描", bar)
        self.rescan_btn.setProperty("variant", "secondary")
        self.rescan_btn.setToolTip("重新扫描当前底图文件夹，新增图片会立即参与随机抽取")
        self.rescan_btn.clicked.connect(self._on_rescan)
        self._register_icon(self.rescan_btn, "pulse")
        h.addWidget(self.rescan_btn)

        h.addSpacing(4)
        h.addWidget(self._caption("底图适配"))
        self.fit_combo = NoWheelComboBox(bar)
        self.fit_combo.setToolTip(
            "裁剪填充：底图等比放大铺满画布并居中裁切；完整包含：整图可见，留白填充")
        for text, _key in FIT_ITEMS:
            self.fit_combo.addItem(text)
        self.fit_combo.setMinimumWidth(122)
        self.fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        h.addWidget(self.fit_combo)

        self.random_bg_btn = QPushButton("随机底图", bar)
        self.random_bg_btn.setProperty("variant", "secondary")
        self.random_bg_btn.setToolTip("从底图文件夹递归扫描的图片里随机抽取一张")
        self.random_bg_btn.clicked.connect(self._on_random_bg)
        self._register_icon(self.random_bg_btn, "dice")
        h.addWidget(self.random_bg_btn)

        self.pick_bg_btn = QPushButton("选择底图", bar)
        self.pick_bg_btn.setProperty("variant", "secondary")
        self.pick_bg_btn.setToolTip("浏览底图文件夹缩略图，指定哪张图片作为当前底图（蒙版）")
        self.pick_bg_btn.clicked.connect(self._on_pick_bg)
        self._register_icon(self.pick_bg_btn, "image")
        h.addWidget(self.pick_bg_btn)

        self.upload_btn = QPushButton("上传图片", bar)
        self.upload_btn.setProperty("variant", "secondary")
        self.upload_btn.setToolTip("选择本地图片临时替换当前底图（不写入底图文件夹）")
        self.upload_btn.clicked.connect(self._on_upload_bg)
        self._register_icon(self.upload_btn, "upload")
        h.addWidget(self.upload_btn)
        return bar

    def _build_left_panel(self) -> QWidget:
        scroll = QScrollArea(self.splitter)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(320)
        scroll.setMaximumWidth(430)
        body = QWidget(scroll)
        # 必须用带选择器的样式表：无选择器样式表会传播给全部后代，包括以本栏
        # 控件为父的对话框（ColorPickerDialog），background: transparent 会覆盖
        # 应用级 QSS 把整个弹窗变成未初始化黑底（深浅主题均黑）
        body.setObjectName("coverMakerLeftBody")
        body.setStyleSheet("QWidget#coverMakerLeftBody { background: transparent; }")
        lv = QVBoxLayout(body)
        lv.setContentsMargins(0, 0, 6, 0)
        lv.setSpacing(12)

        lv.addWidget(self._build_style_card())

        trow = QHBoxLayout()
        trow.setSpacing(8)
        self.save_tpl_btn = QPushButton("保存模板")
        self.save_tpl_btn.setProperty("variant", "secondary")
        self.save_tpl_btn.setToolTip("把三字段样式、位置比例与当前底图存为模板（不含文字内容）")
        self.save_tpl_btn.clicked.connect(self._on_save_template)
        self._register_icon(self.save_tpl_btn, "save")
        trow.addWidget(self.save_tpl_btn, 1)
        self.load_tpl_btn = QPushButton("加载模板")
        self.load_tpl_btn.setProperty("variant", "secondary")
        self.load_tpl_btn.setToolTip("加载已保存的模板样式与位置（不覆盖当前文字内容）")
        self.load_tpl_btn.clicked.connect(self._on_load_template)
        self._register_icon(self.load_tpl_btn, "folder")
        trow.addWidget(self.load_tpl_btn, 1)
        lv.addLayout(trow)

        self.automation_btn = QPushButton("批量补封面")
        self.automation_btn.setProperty("variant", "secondary")
        self.automation_btn.setToolTip("识别本地视频标题与日期，按当前样式生成同名封面，已有封面跳过")
        self.automation_btn.clicked.connect(self._on_batch_cover)
        self._register_icon(self.automation_btn, "robot")
        lv.addWidget(self.automation_btn)

        lv.addStretch(1)
        scroll.setWidget(body)
        return scroll

    def _build_style_card(self) -> QFrame:
        card = QFrame()
        card.setProperty("variant", "card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("文字样式")
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self._caption("同步"))
        self.sync_font_cb = QCheckBox("字体")
        self.sync_font_cb.setToolTip("改任一字段字体时，同步到其余两个字段")
        self.sync_color_cb = QCheckBox("颜色")
        self.sync_color_cb.setToolTip("改任一字段颜色时，同步到其余两个字段")
        self.sync_size_cb = QCheckBox("字号")
        self.sync_size_cb.setToolTip("改任一字段字号时，同步到其余两个字段")
        for cb in (self.sync_font_cb, self.sync_color_cb, self.sync_size_cb):
            head.addWidget(cb)
        v.addLayout(head)

        self.panels: Dict[str, FieldPanel] = {}
        for index, key in enumerate(FIELD_KEYS):
            if index:
                v.addWidget(self._separator())
            panel = FieldPanel(key, FIELD_LABELS[key], multiline=(key == "remark"),
                               placeholder=FIELD_PLACEHOLDERS[key],
                               on_change=self._on_panel_changed,
                               on_attr_change=self._on_panel_attr)
            panel.set_state(self.states[key])
            self.panels[key] = panel
            v.addWidget(panel)

        v.addWidget(self._separator())
        foot = QHBoxLayout()
        foot.setSpacing(6)
        ylab = self._caption("整体 Y 轴")
        ylab.setToolTip("全部文字整体上下平移，正值下移")
        foot.addWidget(ylab)
        self.y_spin = NoWheelDoubleSpinBox()
        self.y_spin.setRange(-30.0, 30.0)
        self.y_spin.setSingleStep(0.5)
        self.y_spin.setDecimals(1)
        self.y_spin.setSuffix(" %")
        self.y_spin.setFixedWidth(88)
        self.y_spin.setToolTip("按画布高度百分比整体平移；滚轮不改变值")
        self.y_spin.valueChanged.connect(self._on_y_changed)
        foot.addWidget(self.y_spin)
        foot.addStretch(1)
        self.reset_pos_btn = QPushButton("重置位置")
        self.reset_pos_btn.setProperty("variant", "secondary")
        self.reset_pos_btn.setToolTip("恢复默认布局：三行垂直居中")
        self.reset_pos_btn.clicked.connect(self._on_reset_positions)
        self._register_icon(self.reset_pos_btn, "target")
        foot.addWidget(self.reset_pos_btn)
        v.addLayout(foot)
        return card

    def _build_right_panel(self) -> QWidget:
        right = QWidget(self.splitter)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(12)

        card = QFrame(right)
        card.setProperty("variant", "card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(10, 8, 10, 10)
        cv.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.status_label = ElidedLabel("当前底图：未选择", role="caption")
        head.addWidget(self.status_label, 1)
        cv.addLayout(head)
        self.preview = CoverPreview(on_drag=self._on_drag_update, parent=card)
        cv.addWidget(self.preview, 1)
        rv.addWidget(card, 1)

        bar = QFrame(right)
        bar.setProperty("variant", "toolbar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 8, 12, 8)
        h.setSpacing(8)
        self.res_combo = NoWheelComboBox(bar)
        self.res_combo.addItems(EXPORT_RESOLUTIONS)
        self.res_combo.setFixedWidth(118)
        self.res_combo.setToolTip("导出分辨率：成品宽高（预览始终按 960x540 等比显示）")
        self.res_combo.currentTextChanged.connect(lambda _t: self._update_status())
        h.addWidget(self.res_combo)
        h.addWidget(self._separator(vertical=True))

        h.addWidget(self._caption("JPG 质量"))
        self.quality_slider = NoWheelSlider(Qt.Orientation.Horizontal, bar)
        self.quality_slider.setRange(JPG_QUALITY_MIN, JPG_QUALITY_MAX)
        self.quality_slider.setValue(JPG_QUALITY_DEFAULT)
        self.quality_slider.setMinimumWidth(80)
        self.quality_slider.setMaximumWidth(130)
        self.quality_slider.setToolTip("滚轮不改变值，拖动或键盘调整")
        self.quality_label = QLabel(str(JPG_QUALITY_DEFAULT), bar)
        self.quality_label.setMinimumWidth(26)
        self.quality_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.quality_slider.valueChanged.connect(self._on_quality_changed)
        h.addWidget(self.quality_slider)
        h.addWidget(self.quality_label)
        h.addStretch(1)

        self.copy_btn = QPushButton("复制", bar)
        self.copy_btn.setProperty("variant", "secondary")
        self.copy_btn.setToolTip("按当前分辨率渲染成品并复制到剪贴板，可直接粘到 PS / PR / 微信")
        self.copy_btn.clicked.connect(self._copy_image)
        self._register_icon(self.copy_btn, "copy")
        h.addWidget(self.copy_btn)
        self.export_png_btn = QPushButton("导出 PNG", bar)
        self.export_png_btn.setProperty("variant", "secondary")
        self.export_png_btn.setToolTip("按当前分辨率导出无损 PNG 到统一的套版封面目录")
        self.export_png_btn.clicked.connect(lambda: self._export_image("PNG"))
        self._register_icon(self.export_png_btn, "download")
        h.addWidget(self.export_png_btn)
        self.export_jpg_btn = QPushButton("导出 JPG", bar)
        self.export_jpg_btn.setProperty("variant", "primary")
        self.export_jpg_btn.setToolTip("按当前分辨率与 JPG 质量导出到统一的套版封面目录")
        self.export_jpg_btn.clicked.connect(lambda: self._export_image("JPEG"))
        self._register_icon(self.export_jpg_btn, "download", "primary")
        h.addWidget(self.export_jpg_btn)
        rv.addWidget(bar)
        return right

    def _restore_widgets(self, section: Dict[str, Any]):
        self.fit_combo.setCurrentIndex(0 if self.fit_mode == FIT_CROP else 1)
        if self._export_resolution in EXPORT_RESOLUTIONS:
            self.res_combo.setCurrentText(self._export_resolution)
        self.quality_slider.setValue(self._jpg_quality)
        self.quality_label.setText(str(self._jpg_quality))
        self.y_spin.setValue(self.y_shift * 100.0)
        self.sync_font_cb.setChecked(self._sync["font"])
        self.sync_color_cb.setChecked(self._sync["color"])
        self.sync_size_cb.setChecked(self._sync["size"])

    # ---------- 提示 ----------

    def _toast(self, message: str, kind: str = "info"):
        if self.app is not None and hasattr(self.app, "toast"):
            try:
                self.app.toast(message, kind)
                return
            except Exception:
                pass
        try:
            from gui_qt.toast import show_toast
            show_toast(self.window() or self, message, kind)
        except Exception:
            pass

    # ---------- 预览渲染 ----------

    def _current_bg(self, w: int, h: int) -> Optional[QImage]:
        if self._bg_path is None:
            return None
        return self.provider.scaled_background(self._bg_path, w, h, self.fit_mode)

    def _schedule_preview(self):
        """10ms 节流请求重绘：定时器活跃期间不重启（连续输入/拖动不会把渲染
        一次次往后推导致"饿死"），触发时读取最新状态渲染，且渲染频率被压住防卡顿。"""
        if not self._debounce.isActive():
            self._debounce.start()

    def _render_preview(self):
        self._preview_released = False
        bg = self._current_bg(PREVIEW_W, PREVIEW_H)
        image, geoms = render_cover(PREVIEW_W, PREVIEW_H, bg, self.fit_mode,
                                     self.states, self.y_shift)
        anchors = {k: (self.states[k].x_ratio, self.states[k].y_ratio + self.y_shift)
                   for k in FIELD_KEYS}
        self.preview.set_canvas(image, geoms, anchors, empty=bg is None)
        self._update_status()

    def _update_status(self):
        count = len(self.provider.files)
        current = self._bg_path.name if self._bg_path else "未选择"
        self.status_label.setText(f"当前底图：{current}")
        self.status_label.setToolTip(
            f"当前底图：{self._bg_path if self._bg_path else '未选择'}\n"
            f"预览 {PREVIEW_W}x{PREVIEW_H} · 导出 {self.res_combo.currentText()} · "
            "预览区可直接拖动文字调整位置")
        folder = self.provider.folder
        self.folder_label.setText(str(folder or "未选择底图文件夹"))
        self.folder_label.setToolTip(f"底图文件夹：{folder or '未选择'}")
        self.bg_count_label.setText(f"{count} 张")

    # ---------- 事件处理 ----------

    def _on_panel_changed(self):
        self._schedule_preview()

    def _on_panel_attr(self, panel: FieldPanel, attr: str):
        if attr == "font" and self.sync_font_cb.isChecked():
            family = panel.state.font_family
            for other in self.panels.values():
                if other is not panel:
                    other.apply_font_family(family)
        elif attr == "color" and self.sync_color_cb.isChecked():
            color = panel.state.color
            for other in self.panels.values():
                if other is not panel:
                    other.apply_color(color)
        elif attr == "size" and self.sync_size_cb.isChecked():
            ratio = panel.state.font_size_ratio
            for other in self.panels.values():
                if other is not panel:
                    other.apply_size_ratio(ratio)
        self._schedule_preview()

    def _on_fit_changed(self, index: int):
        self.fit_mode = FIT_ITEMS[index][1] if 0 <= index < len(FIT_ITEMS) else FIT_CROP
        self._render_preview()

    def _on_y_changed(self, value: float):
        self.y_shift = value / 100.0
        self._schedule_preview()

    def _on_quality_changed(self, value: int):
        self._jpg_quality = value
        self.quality_label.setText(str(value))

    def _on_drag_update(self, key: str, x_ratio: float, y_ratio: float):
        state = self.states.get(key)
        if state is None:
            return
        state.x_ratio = min(1.0, max(0.0, x_ratio))
        state.y_ratio = min(1.0, max(0.0, y_ratio - self.y_shift))
        self._schedule_preview()

    def _on_reset_positions(self):
        defaults = default_states()
        for key in FIELD_KEYS:
            self.states[key].x_ratio = defaults[key].x_ratio
            self.states[key].y_ratio = defaults[key].y_ratio
        self.y_spin.setValue(0.0)
        self._render_preview()
        self._toast("已重置文字位置（三行垂直居中）", "success")

    # ---------- 底图操作 ----------

    def _set_bg_path(self, path: Optional[Path], success_msg: str = "") -> bool:
        """切换当前底图（先校验可解码，同时预热缩放缓存），成功后重绘预览。"""
        if path is not None:
            if self.provider.scaled_background(path, PREVIEW_W, PREVIEW_H,
                                               self.fit_mode) is None:
                self._toast(f"底图无法解码：{path.name}", "error")
                return False
        self._bg_path = path
        self._render_preview()
        if success_msg:
            self._toast(success_msg, "success")
        return True

    def _on_random_bg(self):
        path = self.provider.random_path()
        if path is None:
            self._toast(f"底图文件夹内没有图片：{self.provider.folder}", "warning")
            return
        self._set_bg_path(path)

    def _on_pick_bg(self):
        if not self.provider.files:
            self._toast(f"底图文件夹内没有图片：{self.provider.folder}", "warning")
            return
        dlg = BackgroundPickerDialog(self.provider.files, self._bg_path, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        path = dlg.selected_path()
        if path is None or path == self._bg_path:
            return
        if self._set_bg_path(path, f"已选择底图：{path.name}"):
            self._persist_state()

    def _on_upload_bg(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择底图图片", "",
            "图片文件 (*.png *.jpg *.jpeg *.bmp *.webp *.gif *.tif *.tiff);;所有文件 (*)")
        if not path:
            return
        self._set_bg_path(Path(path), "已临时替换底图（不写入底图文件夹）")

    def _on_change_bg_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择底图文件夹（递归扫描内部全部图片）",
            str(self.provider.folder) if self.provider.folder else "")
        if not folder:
            return
        count = self.provider.set_folder(Path(folder))
        self._custom_bg_folder = True
        self._bg_path = None
        pick = self.provider.random_path()
        if pick is not None:
            self._bg_path = pick
        self._render_preview()
        self._persist_state()
        self._toast(f"底图文件夹已切换，扫描到 {count} 张图片", "success" if count else "warning")

    def _on_rescan(self):
        count = self.provider.scan()
        self._render_preview()
        self._toast(f"重新扫描完成，共 {count} 张图片", "success" if count else "warning")

    # ---------- 导出 ----------

    def _export_size(self) -> Tuple[int, int]:
        try:
            w, h = self.res_combo.currentText().lower().split("x")
            return int(w), int(h)
        except ValueError:
            return 1920, 1080

    def _render_export(self) -> QImage:
        w, h = self._export_size()
        bg = self._current_bg(w, h)
        image, _geoms = render_cover(w, h, bg, self.fit_mode, self.states,
                                     self.y_shift)
        return image

    def _export_image(self, fmt: str) -> Optional[Path]:
        image = self._render_export()
        ext = "png" if fmt == "PNG" else "jpg"
        quality = self._jpg_quality if fmt == "JPEG" else -1
        try:
            out_dir = export_output_dir("cover_output")
            requested = out_dir / f"封面_{time.strftime('%Y%m%d_%H%M%S')}.{ext}"
            with CropDestination(requested) as output:
                saved = save_qimage(image, output, fmt, quality)
            if not saved:
                raise CropOutputError("封面编码失败，请检查图片和格式")
            path = Path(saved)
        except (OSError, CropOutputError) as exc:
            self._toast(str(exc), "error")
            return None
        self._persist_state()
        self._toast(f"已导出 {path.suffix[1:].upper()}：{path}", "success")
        return path

    def _copy_image(self) -> bool:
        """把当前分辨率下的成品复制到剪贴板（不落盘，PNG 质量无损）。"""
        try:
            image = self._render_export()
        except Exception as exc:  # noqa: BLE001
            self._toast(f"复制失败：{exc}", "error")
            return False
        if image is None or image.isNull():
            self._toast("复制失败：没有可用的画面", "error")
            return False
        try:
            QApplication.clipboard().setImage(image)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"复制失败：{exc}", "error")
            return False
        self._toast(f"已复制封面到剪贴板（{image.width()}×{image.height()}）", "success")
        return True

    # ---------- 模板 ----------

    def _template_snapshot(self, include_text: bool = False) -> Dict[str, Any]:
        """把当前画布参数交给模板与无界面批量用例，不传递 Qt 页面状态。"""
        return {
            "version": TEMPLATE_VERSION,
            "bg": str(self._bg_path) if self._bg_path else "",
            "fields": {key: state.to_dict(include_text=include_text)
                       for key, state in self.states.items()},
            "fit_mode": self.fit_mode,
            "y_shift": round(float(self.y_shift), 4),
            "export_resolution": self.res_combo.currentText(),
            "jpg_quality": self.quality_slider.value(),
            "remark": self.states["remark"].text if include_text else "",
        }

    def current_template_snapshot(self) -> Dict[str, Any]:
        """供资源归档等外部入口使用的当前样式、底图与备注快照。"""
        return self._template_snapshot(include_text=True)

    def _on_batch_cover(self):
        from shiboken6 import isValid
        from gui_qt.cover_automation_dialog import CoverAutomationDialog

        existing = getattr(self, "_automation_dialog", None)
        if existing is not None and isValid(existing):
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        if self._bg_path is None:
            self._toast("请先选择底图，再批量补封面", "warning")
            return
        self._automation_dialog = CoverAutomationDialog(self._template_snapshot(include_text=True), self)
        self._automation_dialog.show()

    def _on_save_template(self):
        name, ok = QInputDialog.getText(self, "保存模板", "模板名称：",
                                        text="我的封面样式")
        if not ok or not str(name).strip():
            return
        name = name.strip()
        path = _templates_dir() / f"{_sanitize_template_name(name)}.json"
        if path.exists():
            answer = QMessageBox.question(
                self, "覆盖确认", f"模板「{name}」已存在，覆盖保存？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        payload = self._template_snapshot()
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            self._toast(f"模板保存失败：{exc}", "error")
            return
        bg_note = f"（底图：{self._bg_path.name}）" if self._bg_path else ""
        self._toast(f"模板「{name}」已保存{bg_note}", "success")

    def _load_template_from_path(self, path: Path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            self._toast(f"模板文件损坏：{exc}", "error")
            return
        warnings = apply_template_to_states(self.states, data)
        # 模板记忆的底图（蒙版）：文件仍存在则切换过去，否则保留当前底图
        bg_ref = str(data.get("bg") or "") if isinstance(data, dict) else ""
        if bg_ref:
            bg_file = Path(bg_ref)
            if bg_file.is_file():
                self._bg_path = bg_file
            else:
                warnings.append(f"模板底图已不存在：{bg_file.name}，保留当前底图")
        if isinstance(data, dict):
            fit = data.get("fit_mode")
            if fit in (FIT_CROP, FIT_CONTAIN):
                self.fit_combo.setCurrentIndex(0 if fit == FIT_CROP else 1)
            resolution = data.get("export_resolution")
            if resolution in EXPORT_RESOLUTIONS:
                self.res_combo.setCurrentText(resolution)
            if "y_shift" in data:
                try:
                    self.y_spin.setValue(max(-0.3, min(0.3, float(data["y_shift"]))) * 100.0)
                except (TypeError, ValueError):
                    warnings.append("模板整体位置无效，保留当前位置")
            if "jpg_quality" in data:
                try:
                    self.quality_slider.setValue(max(JPG_QUALITY_MIN, min(JPG_QUALITY_MAX,
                                                                          int(data["jpg_quality"]))))
                except (TypeError, ValueError):
                    warnings.append("模板 JPG 质量无效，保留当前质量")
        for key in FIELD_KEYS:
            self.panels[key].set_state(self.states[key])
        self._render_preview()
        for w in warnings:
            self._toast(w, "warning")
        if not warnings:
            self._toast(f"已加载模板「{path.stem}」", "success")

    def _on_load_template(self):
        tdir = _templates_dir()
        files = sorted(tdir.glob("*.json"))
        if not files:
            self._toast("暂无模板，请先「保存模板」", "warning")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("加载封面模板")
        dlg.resize(420, 380)
        v = QVBoxLayout(dlg)
        listw = QListWidget()
        for f in files:
            try:
                mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(f.stat().st_mtime))
            except OSError:
                mtime = ""
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    tpl = json.load(fh)
                bg_name = Path(str(tpl.get("bg") or "")).name or "未记录"
            except Exception:
                bg_name = "未记录"
            QListWidgetItem(f"{f.stem}    底图: {bg_name}    {mtime}", listw)
        listw.setCurrentRow(0)
        listw.itemDoubleClicked.connect(lambda _i: dlg.accept())
        v.addWidget(listw, 1)
        hint = QLabel("模板保存样式与位置比例，并记忆所用底图；不保存文字内容")
        hint.setWordWrap(True)
        hint.setStyleSheet("font-size: 11px; color: palette(placeholder-text);")
        v.addWidget(hint)
        btns = QHBoxLayout()
        load_btn = QPushButton("加载")
        load_btn.setDefault(True)
        load_btn.clicked.connect(dlg.accept)
        del_btn = QPushButton("删除")
        del_btn.clicked.connect(lambda: self._delete_template(files, listw, dlg))
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(dlg.reject)
        btns.addWidget(load_btn)
        btns.addWidget(del_btn)
        btns.addStretch(1)
        btns.addWidget(cancel_btn)
        v.addLayout(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        row = listw.currentRow()
        if row < 0 or row >= len(files):
            return
        self._load_template_from_path(files[row])

    def _delete_template(self, files: List[Path], listw: QListWidget, dlg: QDialog):
        row = listw.currentRow()
        if row < 0 or row >= len(files):
            return
        path = files[row]
        answer = QMessageBox.question(
            dlg, "删除模板", f"确定删除模板「{path.stem}」？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            path.unlink()
        except OSError as exc:
            self._toast(f"删除失败：{exc}", "error")
            return
        files.pop(row)
        listw.takeItem(row)
        if not files:
            dlg.reject()
            self._toast("模板已全部删除", "info")
        else:
            listw.setCurrentRow(min(row, len(files) - 1))
            self._toast(f"已删除模板「{path.stem}」", "info")

    # ---------- 持久化 ----------

    def _persist_state(self):
        section = {
            "bg_folder": str(self.provider.folder) if self._custom_bg_folder else "",
            "bg_path": str(self._bg_path) if self._bg_path else "",
            "fit_mode": self.fit_mode,
            "export_resolution": self.res_combo.currentText(),
            "jpg_quality": self.quality_slider.value(),
            "y_shift": round(float(self.y_spin.value()) / 100.0, 4),
            "sync": {
                "font": self.sync_font_cb.isChecked(),
                "color": self.sync_color_cb.isChecked(),
                "size": self.sync_size_cb.isChecked(),
            },
            "fields": {k: self.states[k].to_dict() for k in FIELD_KEYS},
        }
        _write_cover_config(section)

    def shutdown(self):
        try:
            self._persist_state()
        except Exception:
            pass
        super().shutdown()


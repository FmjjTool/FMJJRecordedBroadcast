"""资产管理页（PySide6 版）：已获取资源、数据库浏览与本地资源。

- 资源归档：支持平台、作者、类型、整理状态和关键词筛选、时间排序与分页，
  点击行打开作品详情，按缺项补全资源或重新下载。
- 本地资源：选文件夹 → 扫描图片/视频/音频 → 缩略图（图片）+ 摘要（视频/音频）懒加载预览，
  支持扫描上限（0=全部）、分批间隔（限流）、增量模式（扫描结果增量写入索引文件）
- 详情窗：完整信息 + 正文 + 媒体文件网格（5 列）+ 导出预览图（紫色渐变拼贴）
"""

import base64
import html as html_lib
import io
import json
import math
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import CancelledError
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import (QEvent, QItemSelectionModel, QMimeData, QObject, QPoint, QPointF,
                            QRectF, Qt, QTimer, QUrl, Signal)
from PySide6.QtGui import (QBrush, QColor, QDesktopServices, QFont, QImage, QLinearGradient,
                           QPainter, QPalette, QPen, QPixmap, QPolygonF, QTextCursor, QTextFormat)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QBoxLayout, QCheckBox, QComboBox, QCompleter, QDialog,
    QDialogButtonBox, QPlainTextEdit,
    QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QProgressBar, QProgressDialog,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget, QTabWidget,
    QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

from gui_qt import common, table_sort, theme
from gui_qt.common import FlowLayout as _FlowLayout, _fmt, icon_button, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.row_widgets import ElidedLabel
from toolbox import asset_archive, asset_index, asset_review, offline_events
from toolbox.asset_related import comment_source_stem
from toolbox.asset_content import (
    docx_to_html, files_summary_html, fmt_size as _fmt_size,
    html_to_content, md_to_html, read_text_file, text_preview_html,
)
from toolbox.asset_bilibili import (
    av_bvid, download_video, dynamic_type, quality_to_qn,
)
from toolbox.asset_bili_archive import (
    attach_unmatched_videos, backfill_covers, missing_covers, scan_archive_covers,
)
from toolbox.asset_changes import ArchiveChanges
from toolbox.asset_files import collect_asset_files, entry_after_file_deletion, merge_asset_media
from toolbox.asset_images import pic_urls_from_data
from toolbox.asset_media import download_item_images, download_item_media
from toolbox.asset_records import (
    export_rows_json, norm_dy_source_link as _norm_dy_source_link,
)
from toolbox.asset_video import resolve_video_source
from toolbox.asset_query import CollectedRecordReader
from toolbox.asset_scan import append_scan_cache, scan_assets
from toolbox.asset_data_views import profile_for_category as _data_preview_profile
from toolbox.asset_data_views import is_database_preview as _is_database_preview
from toolbox.config_manager import load_convert_config, save_convert_config
from toolbox.utils import platform_cn

_ASSET_IMAGE_MAX_BYTES = 20 * 1024 * 1024
_ASSET_IMAGE_MAX_PIXELS = 40_000_000
_ASSET_IMAGE_FORMATS = {"jpeg", "png", "webp", "gif", "bmp"}


def _load_asset_image(source):
    """Read a bounded local/remote image and return a detached RGB frame."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        data = bytes(source)
    else:
        from toolbox.image_safety import ImageSafetyError, read_image_bytes
        try:
            data = read_image_bytes(source, max_bytes=_ASSET_IMAGE_MAX_BYTES)
        except ImageSafetyError as exc:
            raise ValueError("图片文件不可用或超过预览限制") from exc
    if not 0 < len(data) <= _ASSET_IMAGE_MAX_BYTES:
        raise ValueError("图片内容超过预览限制")
    from PIL import Image, ImageOps
    import warnings
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                actual_format = str(getattr(image, "format", "") or "").lower()
                if actual_format not in _ASSET_IMAGE_FORMATS:
                    raise ValueError("图片格式不受支持")
                if image.width <= 0 or image.height <= 0 or image.width * image.height > _ASSET_IMAGE_MAX_PIXELS:
                    raise ValueError("图片像素超过预览限制")
                image.load()
                corrected = ImageOps.exif_transpose(image)
                try:
                    return corrected.convert("RGB")
                finally:
                    if corrected is not image:
                        corrected.close()
    except ValueError:
        raise
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("图片损坏或像素超过预览限制") from exc


def _asset_thumbnail_bytes(source, width, height):
    from PIL import Image
    if (isinstance(width, bool) or isinstance(height, bool)
            or not isinstance(width, int) or not isinstance(height, int)
            or not 1 <= width <= 4096 or not 1 <= height <= 4096):
        raise ValueError("图片预览尺寸无效")
    image = _load_asset_image(source)
    try:
        image.thumbnail((width, height), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.save(output, format="PNG")
        data = output.getvalue()
        if len(data) > _ASSET_IMAGE_MAX_BYTES:
            raise ValueError("图片输出超过预览限制")
        return data
    finally:
        image.close()


def _asset_png_bytes(source):
    image = _load_asset_image(source)
    try:
        output = io.BytesIO()
        image.save(output, format="PNG")
        data = output.getvalue()
        if len(data) > _ASSET_IMAGE_MAX_BYTES:
            raise ValueError("图片输出超过预览限制")
        return data
    finally:
        image.close()


def _fetch_asset_bytes(url, headers):
    from toolbox.image_fetch import fetch_image
    normalized = "https:" + url if str(url).startswith("//") else url
    return fetch_image(normalized, user_agent=headers.get("User-Agent", "Mozilla/5.0"),
                       referer=headers.get("Referer", ""), timeout=8,
                       max_bytes=8 * 1024 * 1024)

# 支持的资源扩展名

BATCH = 20  # 懒加载：每批渲染数量

# 平台筛选下拉显示中文名 -> 英文标识（筛选用英文键）

# 资源归档「文件夹」下拉的分组顺序：同前缀目录归到同一分类组
_FOLDER_GROUP_ORDER = (
    "图片", "媒体", "直播", "账号追踪", "购物", "采集资料", "音乐", "本地工具", "网盘",
)
# 无分类前缀的独立导出目录（排在分类组之后）
_FOLDER_STANDALONE_ORDER = (
    "性能诊断", "本地资料站", "站点监控数据", "腾讯文档数据",
)
_FOLDER_GROUP_PREFIX = "\x00folder-group:"
_FOLDER_INDENT = "\u3000"
_GRID_GAP = 12
_GRID_MIN_CARD = 200


def _folder_profile(cat: str) -> tuple[str, str, str]:
    """当前归档目录的展示方案：(布局 grid/list, 空封面图标, 内容类型)。"""
    cat = str(cat or "")
    if cat in ("购物/淘宝商品", "购物/闲鱼商品", "购物/抖音商品", "购物/B站小店"):
        return "grid", "package", "product"
    if cat == "购物/票务演出":
        return "grid", "ticket", "ticket"
    if cat == "直播/录制":
        return "grid", "video", "media"
    if cat.startswith("图片/"):
        return "grid", "image", "media"
    if cat.startswith("媒体/"):
        return "grid", "video", "media"
    if cat in ("采集资料/公众号文章", "直播/总结", "腾讯文档数据"):
        return "list", "document", "article"
    if cat == "采集资料/评论区":
        return "list", "message", "data"
    if cat == "采集资料/作品弹幕":
        return "list", "message", "data"
    if cat.startswith("账号追踪/"):
        icon = "chart" if any(k in cat for k in ("抖音指数", "网易云乐迷团", "微博超话")) else "users"
        return "list", icon, "data"
    if cat == "音乐/音乐信息":
        return "list", "music", "music"
    if cat.startswith("音乐/"):
        return "list", "music", "article"
    if cat in ("站点监控数据", "性能诊断"):
        return "list", "chart", "data"
    if cat == "本地资料站":
        return "list", "folder", "site"
    return "list", "folder", "generic"


def _asset_styles() -> str:
    """页面自己的视觉角色；颜色切换不重建资源行或再次加载缩略图。"""
    return """
    QFrame#assetToolbar { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
    QFrame#assetToolbar QLabel, QFrame#assetToolbar QCheckBox { background: transparent; border: none; }
    QLabel#assetHeading { color: palette(window-text); font-size: 22px; font-weight: bold; background: transparent; }
    QLabel#assetSubtitle, QLabel#assetMeta { color: palette(placeholder-text); background: transparent; border: none; font-size: 12px; }
    QLabel#assetSectionTitle { color: palette(window-text); font-size: 15px; font-weight: bold; background: transparent; }
    QWidget#assetRow { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
    QWidget#assetRow:hover { border-color: palette(highlight); }
    QWidget#assetRow QLabel, QWidget#assetRow QCheckBox { background: transparent; border: none; }
    QLabel#assetRowTitle { color: palette(window-text); font-size: 14px; font-weight: bold; }
    QLabel#assetRowSummary { color: palette(link); font-size: 11px; }
    QLabel#assetIconTile { background: palette(alternate-base); border: none; border-radius: 8px; }
    QLabel#assetViewSummary { color: palette(placeholder-text); font-size: 11px; background: transparent; padding: 0 2px; }
    QFrame#assetEmptyState { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
    QFrame#assetEmptyState QLabel { background: transparent; border: none; }
    QFrame#assetDataPanel { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
    QLabel#assetDataTitle { color: palette(window-text); font-size: 15px; font-weight: bold; }
    QLabel#assetDataMeta { color: palette(placeholder-text); font-size: 11px; }
    QLabel#assetDataAccountValue, QLabel#assetDataPlatformValue { color: palette(window-text); font-size: 12px; font-weight: bold; }
    QFrame#assetDataKpi { background: palette(alternate-base); border: none; border-radius: 10px; }
    QLabel#assetDataKpiLabel { color: palette(placeholder-text); font-size: 11px; background: transparent; }
    QLabel#assetDataKpiValue { color: palette(window-text); font-size: 22px; font-weight: bold; background: transparent; font-family: "Segoe UI", "Microsoft YaHei"; }
    QLabel#assetDataKpiValue[compact="true"] { font-size: 14px; }
    QFrame#assetDataChartTabs, QFrame#assetDataModeTabs { background: palette(alternate-base); border: none; border-radius: 6px; }
    QFrame#assetDataChartTabs QPushButton, QFrame#assetDataModeTabs QPushButton { background: transparent; border: none; border-radius: 4px; padding: 4px 10px; color: palette(placeholder-text); font-size: 12px; }
    QFrame#assetDataChartTabs QPushButton:hover, QFrame#assetDataModeTabs QPushButton:hover { color: palette(window-text); }
    QFrame#assetDataChartTabs QPushButton:checked, QFrame#assetDataModeTabs QPushButton:checked { background: palette(base); border: 1px solid palette(shadow); color: palette(window-text); font-weight: bold; }
    QLabel#assetDataEmpty { color: palette(placeholder-text); font-size: 12px; padding: 16px; }
    QFrame#assetDataTimeline { background: palette(alternate-base); border: none; border-radius: 10px; }
    QLabel#assetTimelineTitle { color: palette(window-text); font-size: 12px; font-weight: bold; }
    QLabel#assetTimelineTime { color: palette(placeholder-text); font-size: 11px; font-family: Consolas, "Cascadia Mono", monospace; }
    QLabel#assetTimelineAction { color: palette(link); font-size: 11px; font-weight: bold; }
    QLabel#assetTimelineAccount { color: palette(placeholder-text); font-size: 11px; }
    QLabel#assetTimelineDetail { color: palette(window-text); font-size: 11px; }
    QLabel#assetBadge, QWidget#assetRow QLabel#assetBadge { color: palette(link); background: palette(alternate-base); border: none; border-radius: 5px; padding: 3px 7px; font-size: 11px; }
    QWidget#assetRow QLabel#assetBadge[reviewTone] { border: 1px solid palette(shadow); border-radius: 6px; padding: 1px 6px; }
    QWidget#assetRow QLabel#assetBadge[reviewTone="ok"] { color: theme(success); }
    QWidget#assetRow QLabel#assetBadge[reviewTone="gap"] { color: theme(warning); }
    QWidget#assetRow QLabel#assetBadge[reviewTone="conflict"] { color: theme(danger); background: theme(danger_soft); }
    QWidget#assetRow QLabel#assetBadge[reviewTone="plain"] { color: palette(placeholder-text); }
    QLabel#assetThumbnail, QWidget#assetRow QLabel#assetThumbnail { background: palette(alternate-base); color: palette(placeholder-text); border: none; border-radius: 8px; font-size: 12px; }
    QPushButton#assetPrimary { background: palette(highlight); color: palette(highlighted-text); border: 1px solid palette(highlight); padding: 6px 12px; border-radius: 7px; }
    QPushButton#assetPrimary:hover { background: palette(link); }
    QPushButton#assetPrimary:disabled { background: palette(alternate-base); color: palette(placeholder-text); border-color: palette(shadow); }
    QPushButton#assetAction { background: transparent; color: palette(link); border: 1px solid palette(mid); border-radius: 7px; padding: 4px 9px; }
    QWidget#assetBatchBar QPushButton#assetAction { padding: 6px 9px; }
    QPushButton#assetAction:hover { background: palette(midlight); border-color: palette(highlight); }
    QPushButton#assetAction:disabled { color: palette(placeholder-text); border-color: palette(shadow); }
    QWidget[assetTone="danger"], QLabel#assetMeta[assetTone="danger"] { color: theme(danger); }
    QWidget[assetTone="accent"] { color: palette(link); }
    QPushButton[assetTone="danger"] { background: transparent; border: 1px solid palette(shadow); border-radius: 7px; padding: 4px 9px; }
    QPushButton[assetTone="danger"]:hover { border-color: theme(danger); background: palette(alternate-base); }
    QWidget[assetTone="danger"]:disabled { color: palette(placeholder-text); }
    QTableWidget#assetTable { border: 1px solid palette(shadow); border-radius: 10px; gridline-color: palette(shadow); }
    QTableWidget#assetTable::item { padding: 7px 6px; }
    """


def _asset_label(text, name="assetMeta", *, wrap=False, elide=False):
    if elide:
        label = ElidedLabel(" ".join(str(text).split()))
        label.setToolTip(str(text))
    else:
        label = QLabel(str(text))
    label.setObjectName(name)
    label.setProperty("role", {"assetHeading": "title", "assetSubtitle": "subtitle",
                               "assetSectionTitle": "sectionTitle", "assetRowTitle": "sectionTitle"}.get(name, "muted"))
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(wrap)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Ignored if wrap or elide else QSizePolicy.Preferred,
                        QSizePolicy.Preferred)
    return label


def _asset_toolbar(layout):
    panel = QFrame()
    panel.setObjectName("assetToolbar")
    panel.setProperty("variant", "toolbar")
    box = QVBoxLayout(panel)
    box.setContentsMargins(12, 11, 12, 11)
    box.setSpacing(9)
    layout.addWidget(panel)
    return box


def _asset_action(text, callback, *, primary=False, danger=False, tip=""):
    button = QPushButton(text)
    button.setObjectName("assetDanger" if danger else "assetPrimary" if primary else "assetAction")
    button.setProperty("variant", "danger" if danger else "primary" if primary else "secondary")
    if danger:
        button.setProperty("assetTone", "danger")
    button.setCursor(Qt.PointingHandCursor)
    button.setMinimumHeight(30)
    button.setToolTip(tip)
    button.clicked.connect(callback)
    return button


class _AssetBatchBar(QWidget):
    """筛选与勾选操作按组换行，窄窗口也保留下载和上传入口。"""

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.box = QHBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(12)
        self.filters = QHBoxLayout()
        self.actions = QHBoxLayout()
        for group in (self.filters, self.actions):
            group.setSpacing(8)
            self.box.addLayout(group)

    def resizeEvent(self, event):
        self.reflow()
        super().resizeEvent(event)

    def reflow(self):
        required = self.filters.minimumSize().width() + self.actions.minimumSize().width() + 12
        self.box.setDirection(QBoxLayout.TopToBottom if self.width() < required else QBoxLayout.LeftToRight)


def _upload_error(error):
    """只显示面向用户的操作提示，网络或本地异常不直接回显。"""
    text = str(error or "")
    if text.startswith(("请一次选择", "本批记录", "数据防护已阻止写入：本批记录数", "另一个上传任务",
                        "同步前刷新", "刷新状态", "信息获取失败", "网媒账号追踪失败", "拉取腾讯文档失败",
                        "本批新增下拉选项", "新增选项不在", "字段映射已变化", "无法唯一核对作品链接",
                        "读回时原帖链接", "新增记录未查回", "读回不一致", "免校对状态", "下拉选项未唯一匹配",
                        "官方动态记录或链接列异常", "上传任务未启动", "核验任务未启动", "已停止，")):
        return text
    if "原帖链接查回" in text or "写入结果" in text:
        return "写入结果未知，已停止。"
    if "ret=400002" in text:
        return "腾讯文档服务端请求超时（ret=400002），已自动重试仍失败，请稍后重新核验。"
    if "ret=608657" in text:
        return "腾讯文档服务返回内部异常（ret=608657），已自动重试仍失败，请稍后重新核验。"
    if any(code in text for code in ("ret=37019", "ret=10302", "ret=10303", "ret=10313")):
        return ("腾讯文档 OpenAPI 授权或凭据失效，请在账号管理更新 "
                "Client-Id / Access-Token / Open-Id 后重新核验。")
    if any(code in text for code in ("ret=10007", "ret=10011")):
        return "当前腾讯文档 OpenAPI 应用没有该文档或子表的访问权限，请核对授权范围。"
    if "字段" in text or "发布时间" in text:
        return "请检查作品的发布时间、必填内容和官方动态表的字段映射。"
    return "请检查腾讯文档服务状态和官方动态表的访问权限。"


class _UploadReviewDialog(QDialog):
    def __init__(self, parent, review):
        super().__init__(parent)
        self._review = review
        self._upload_btn = None
        self.setWindowTitle("确认上传选中作品" if review.count else "作品核验结果")
        self.setMinimumSize(420, 300)
        area = self.screen().availableGeometry()
        self.resize(min(900, area.width() - 48, parent.window().width()),
                    min(640, area.height() - 80, parent.window().height()))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(_asset_label("《封茗囧菌数据汇总库》 · 官方动态", "assetSectionTitle"))
        counts = Counter(row["status"] for row in review.rows)
        summary = "    ".join(f"{name} {counts[name]} 条" for name in
                            ("待上传", "未查到", "已上传", "本批重复", "无法核验", "无法上传") if counts[name])
        layout.addWidget(_asset_label(summary, "assetRowTitle", wrap=True))
        listing = QListWidget()
        self._listing = listing
        listing.setWordWrap(True)
        listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        listing.setSpacing(4)
        for number, row in enumerate(review.rows, 1):
            title = " ".join(row["title"].split())[:120]
            identity = "ID " + row["key"].rsplit(":", 1)[-1] if row["key"] else ""
            label = "  ·  ".join(filter(None, (platform_cn(row["platform"]), identity, row["detail"])))
            item = QListWidgetItem(f"{number}.  {row['status']}    {title}\n      {label}")
            item.setData(Qt.UserRole, number - 1)
            if row["status"] == "待上传" and review.count:
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                item.setCheckState(Qt.Checked)
            else:
                item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
            listing.addItem(item)
        layout.addWidget(listing, 1)
        self.allow_options = None
        if review.new_options:
            values = QPlainTextEdit()
            values.setReadOnly(True)
            values.setMaximumHeight(100)
            values.setPlainText("\n".join(f"{title}    {'、'.join(names)}"
                                           for title, names in review.new_options.items()))
            layout.addWidget(values)
            self.allow_options = QCheckBox("允许新建以上下拉选项（仅本次）")
            layout.addWidget(self.allow_options)
        note = ("仅新增勾选且标为「待上传」的作品，已有记录保持不变。" if review.count else
                "按平台和作品 ID 核验。未查到表示云端没有匹配的记录，本次未上传作品。")
        if review.bypass:
            note += "本次使用已有快照，请核对云端记录。"
        layout.addWidget(_asset_label(note, wrap=True))
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消" if review.count else "关闭", QDialogButtonBox.ActionRole)
        cancel.clicked.connect(self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        if review.count:
            self._upload_btn = buttons.addButton(f"上传 {review.count} 条",
                                                 QDialogButtonBox.ActionRole)
            self._upload_btn.setProperty("variant", "primary")
            self._upload_btn.setAutoDefault(False)
            self._upload_btn.clicked.connect(self.accept)
            if self.allow_options is not None:
                self.allow_options.toggled.connect(self._update_upload_button)
            listing.itemChanged.connect(self._update_upload_button)
            self._update_upload_button()
        layout.addWidget(buttons)

    def selected_row_indexes(self) -> list[int]:
        selected = []
        for index in range(self._listing.count()):
            item = self._listing.item(index)
            if item.checkState() == Qt.Checked and item.flags() & Qt.ItemIsUserCheckable:
                selected.append(int(item.data(Qt.UserRole)))
        return selected

    def _update_upload_button(self, _item=None) -> None:
        if self._upload_btn is None:
            return
        count = len(self.selected_row_indexes())
        options_ok = self.allow_options is None or self.allow_options.isChecked()
        self._upload_btn.setText(f"上传 {count} 条" if count else "请选择待上传作品")
        self._upload_btn.setEnabled(count > 0 and options_ok)

    def accept(self):
        try:
            self._review.set_selection(self.selected_row_indexes())
        except ValueError as exc:
            QMessageBox.information(self, "请选择作品", str(exc))
            return
        super().accept()


def _no_dl_store_path() -> Path:
    """「不可下载」标记的持久化文件（config/no_download_keys.json）。"""
    from toolbox.config_manager import get_config_dir
    return get_config_dir() / "no_download_keys.json"


def _load_no_dl() -> dict:
    """载入不可下载标记：auto=纯文本自动标记 manual=用户手动标记 allow=用户解除后豁免。"""
    try:
        data = json.loads(_no_dl_store_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "auto": set(data.get("auto") or []),
                "manual": set(data.get("manual") or []),
                "allow": set(data.get("allow") or []),
            }
    except Exception:
        pass
    return {"auto": set(), "manual": set(), "allow": set()}


def _save_no_dl(store):
    try:
        _no_dl_store_path().write_text(json.dumps(
            {k: sorted(v) for k, v in store.items()}, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except Exception:
        pass


class _ProgressBridge(QObject):
    """工作线程 → GUI 线程的进度信号桥（queued connection 保证线程安全）。"""
    updated = Signal(int, int, str)

    def emit_progress(self, done: int, total: int, name: str):
        self.updated.emit(done, total, name)

    def emit_bytes(self, done: int, total: int):
        """大文件字节级进度（走同一信号，GUI 按 total 量级区分为字节模式）。"""
        self.updated.emit(done, total, "")


def _make_progress_dlg(parent, title: str, total: int, cancel_event: threading.Event):
    """构造下载进度对话框：实时显示 N/M + 当前文件名，可取消。"""
    dlg = QProgressDialog("准备下载...", "取消", 0, max(total, 1), parent)
    dlg.setWindowTitle(title)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    dlg.setMinimumDuration(0)
    dlg.setMinimumWidth(420)
    dlg.canceled.connect(cancel_event.set)
    dlg.show()
    return dlg




def _parse_duration_text(text) -> int:
    """json「时长」字段 → 秒。兼容 'M:SS' / 'H:MM:SS' / 纯数字秒。"""
    s = str(text or "").strip()
    if not s:
        return 0
    if re.fullmatch(r"\d+", s):
        return int(s)
    parts = s.split(":")
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        return 0
    vals = [int(p) for p in parts]
    if len(vals) == 3:
        return vals[0] * 3600 + vals[1] * 60 + vals[2]
    if len(vals) == 2:
        return vals[0] * 60 + vals[1]
    return vals[0]


def _fmt_duration_cn(sec) -> str:
    """秒 → 中文时长，各段两位数：05秒 / 01分19秒 / 01时02分03秒。"""
    sec = int(sec or 0)
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}时{m:02d}分{s:02d}秒"
    if m:
        return f"{m:02d}分{s:02d}秒"
    return f"{s:02d}秒"


_DURATION_CACHE: dict = {}
_DURATION_CACHE_MAX = 2048
_ASSET_FFPROBE_OUTPUT_BYTES = 64 * 1024
_ASSET_THUMB_OUTPUT_BYTES = 8 * 1024 * 1024


def _probe_video_duration(path: str) -> int:
    """ffprobe 读本地视频时长（秒，取整）。带缓存；ffmpeg 缺失/失败返回 0。"""
    if not path:
        return 0
    mtime = os.path.getmtime(path) if os.path.exists(path) else 0
    key = (path, mtime)
    if key in _DURATION_CACHE:
        return _DURATION_CACHE[key]
    dur = 0
    try:
        from toolbox.live_video import find_ffmpeg
        from toolbox.media_process import run_media
        ff = find_ffmpeg()
        if ff:
            probe = str(Path(ff)).replace("ffmpeg.exe", "ffprobe.exe")
            if os.path.exists(probe):
                r = run_media(
                    [probe, "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", path],
                    probe=True, capture_output=True, timeout=15,
                    encoding="utf-8", errors="replace",
                    max_output_bytes=_ASSET_FFPROBE_OUTPUT_BYTES)
                if r.returncode == 0 and r.stdout.strip():
                    dur = int(float(r.stdout.strip()))
    except Exception:
        dur = 0
    while len(_DURATION_CACHE) >= _DURATION_CACHE_MAX:
        _DURATION_CACHE.pop(next(iter(_DURATION_CACHE)))
    _DURATION_CACHE[key] = dur
    return dur


_WRAP_CHARS = ("/", "\\", "?", "&", "=", "_", "-", ".", "%", ";", ",")


def _wrappable(text: str) -> str:
    """在分隔符后插入零宽空格，让 QLabel 能在长 URL/路径内断行。

    QLabel wordWrap 的换行与 minimumSizeHint 都取「最长单词」：连续长串
    （CDN 直链、本地路径）无断点时既换不了行、最小宽度还等于整行宽度，
    会把详情窗内容体撑出横向滚动条。插零宽空格后视觉不变但处处可断。
    """
    for ch in _WRAP_CHARS:
        if ch in text:
            text = text.replace(ch, ch + "\u200b")
    return text


def _fit_preview_size(width: int, height: int,
                      max_w: int = 760, max_h: int = 420) -> tuple:
    """预览图等比收缩到最大框内；小图不放大，避免糊化。"""
    width = max(1, int(width))
    height = max(1, int(height))
    scale = min(max_w / width, max_h / height, 1.0)
    return max(1, int(width * scale)), max(1, int(height * scale))


class _ContentBrowser(QTextBrowser):
    """内容预览：支持公众号 HTML 导出里的 base64 data URI 图片。"""

    _TEXT_ROLE = QTextFormat.UserProperty + 81
    _BACKGROUND_ROLE = QTextFormat.UserProperty + 82

    def setHtml(self, text):
        super().setHtml(text)
        self._asset_theme_signature = None
        self.refresh_theme()

    def refresh_theme(self):
        """只改已加载文本格式，保留图片资源、正文、选择及滚动位置。"""
        signature = tuple(theme.color(role) for role in ("text", "muted", "surface", "link", "danger"))
        if getattr(self, "_asset_theme_signature", None) == signature:
            return
        text_roles = {
            "#000000": "text",
            "#222222": "text", "#333333": "text", "#555555": "text",
            "#666666": "muted", "#888888": "muted", "#999999": "muted",
            "#6b7280": "muted", "#c62828": "danger",
        }
        formats = []
        block_formats = []
        block = self.document().begin()
        while block.isValid():
            block_format = block.blockFormat()
            if self._theme_background(block_format):
                block_formats.append((block.position(), block_format))
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                fmt = fragment.charFormat()
                if fragment.isValid() and not fmt.isImageFormat():
                    role = ("link" if fmt.isAnchor() else fmt.property(self._TEXT_ROLE)
                            or text_roles.get(fmt.foreground().color().name()))
                    background = fmt.property(self._BACKGROUND_ROLE)
                    if not background and fmt.background().style() != Qt.NoBrush \
                            and fmt.background().color().name() in ("#ffffff", "#f3f4f6", "#eef1f5"):
                        background = "surface"
                    if role or background:
                        if role:
                            fmt.setProperty(self._TEXT_ROLE, role)
                            fmt.setForeground(QColor(theme.color(role)))
                        if background:
                            fmt.setProperty(self._BACKGROUND_ROLE, background)
                            fmt.setBackground(QColor(theme.color(background)))
                        formats.append((fragment.position(), fragment.length(), fmt))
                iterator += 1
            block = block.next()
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        for start, length, fmt in formats:
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.KeepAnchor)
            cursor.setCharFormat(fmt)
        for start, fmt in block_formats:
            cursor.setPosition(start)
            cursor.setBlockFormat(fmt)
        cursor.endEditBlock()
        frames = [self.document().rootFrame()]
        while frames:
            frame = frames.pop()
            frames.extend(frame.childFrames())
            fmt = frame.frameFormat()
            if self._theme_background(fmt):
                frame.setFrameFormat(fmt)
        self._asset_theme_signature = signature

    def _theme_background(self, fmt):
        role = fmt.property(self._BACKGROUND_ROLE)
        if not role and fmt.background().style() != Qt.NoBrush \
                and fmt.background().color().name() in ("#ffffff", "#f3f4f6", "#eef1f5"):
            role = "surface"
        if role:
            fmt.setProperty(self._BACKGROUND_ROLE, role)
            fmt.setBackground(QColor(theme.color(role)))
            return True
        return False

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange):
            self.refresh_theme()

    def loadResource(self, rtype, url):
        try:
            if url.scheme() == "data":
                header, _, payload = url.toString().partition(",")
                if "base64" in header:
                    img = QImage.fromData(base64.b64decode(payload))
                    if not img.isNull():
                        return img
        except Exception:
            pass
        return super().loadResource(rtype, url)
















def _stat_number(raw):
    """弹幕统计单元格 → 数值；空值或无法解析返回 None（"1万+" 按近似值处理）。"""
    t = str(raw or "").strip().replace(",", "").replace("，", "").replace(" ", "")
    if not t:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(万|亿)\+?", t)
    if m:
        try:
            return float(m.group(1)) * (1e8 if m.group(2) == "亿" else 1e4)
        except ValueError:
            return None
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        try:
            return float(t)
        except ValueError:
            return None
    return None


def _fmt_stat_axis(value, span=0.0):
    v = float(value)
    span = abs(float(span or 0.0))
    if abs(v) >= 1e8:
        digits = 2 if span and span < abs(v) * 0.02 else 1
        return f"{v / 1e8:.{digits}f}".rstrip("0").rstrip(".") + "亿"
    if abs(v) >= 1e6:
        digits = 2 if span and span < abs(v) * 0.02 else 1
        return f"{v / 1e4:.{digits}f}".rstrip("0").rstrip(".") + "万"
    if abs(v) < 100 and abs(v - round(v)) > 1e-9:
        return f"{v:.1f}"
    return f"{int(round(v)):,}"


def _fmt_stat_value_text(raw):
    """最新值/固定值文本：数字加千分位，保留 "1万+" 等平台缩写。"""
    t = str(raw or "").strip()
    if re.fullmatch(r"\d{4,}", t):
        try:
            return f"{int(t):,}"
        except ValueError:
            pass
    return t


def _build_chart_spec(times, columns, rows, total, *, unit="条记录",
                      title="数据图表预览", truncated=False, empty_text=None):
    """把时间序列行数据整理为图表 spec：变化指标画图，恒定/空指标写说明。"""
    metrics, notes = [], []
    colors = ("link", "success", "warning", "accent", "danger")
    width = min(len(columns), 7)
    for ci in range(1, width):
        name = columns[ci] or f"指标{ci}"
        raws = [r[ci] if ci < len(r) else "" for r in rows]
        values = [_stat_number(v) for v in raws]
        valid = [(i, v) for i, v in enumerate(values) if v is not None]
        latest = next((v for v in reversed(raws) if v), "")
        if not valid:
            notes.append(f"{name}：未记录")
            continue
        if len({round(v, 6) for _, v in valid}) <= 1:
            shown = _fmt_stat_value_text(latest) or _fmt_stat_axis(valid[-1][1])
            notes.append(f"{name}：{shown}（无变化）")
            continue
        metrics.append({
            "name": name,
            "points": valid,
            "latest": _fmt_stat_value_text(latest) or _fmt_stat_axis(valid[-1][1]),
            "color": colors[(ci - 1) % len(colors)],
        })
    return {
        "title": title,
        "unit": unit,
        "total": int(total or len(rows)),
        "truncated": bool(truncated),
        "times": [r[0] if r else "" for r in rows],
        "metrics": metrics,
        "notes": notes,
        "empty_text": empty_text or "该条目暂无可绘制的数值趋势\n指标为空或全程无变化",
    }


def _danmaku_chart_spec(stats):
    rows = list(stats.get("rows") or [])
    columns = list(stats.get("columns") or [])
    return _build_chart_spec(
        [r[0] if r else "" for r in rows], columns, rows,
        int(stats.get("total") or len(rows)),
        unit="条记录", title="数据图表预览",
        truncated=bool(stats.get("truncated")),
        empty_text="该文件暂无可绘制的数值趋势\n在线人数 / 点赞数 / 粉丝数 / 累计观看为空或全程无变化")


def _read_json_snapshot(path, max_bytes=8_000_000):
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    if len(data) > max_bytes:
        return None
    try:
        obj = json.loads(data.decode("utf-8-sig"))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


_SITE_EXT_LABELS = {
    ".py": "Python", ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".jsx": "JavaScript", ".vue": "Vue",
    ".wxml": "WXML", ".wxss": "WXSS", ".json": "JSON", ".md": "Markdown",
    ".html": "HTML", ".css": "CSS", ".scss": "SCSS", ".less": "LESS",
    ".txt": "文本", ".yml": "YAML", ".yaml": "YAML", ".toml": "TOML", ".sh": "Shell",
    ".png": "图片", ".jpg": "图片", ".jpeg": "图片", ".gif": "图片", ".svg": "图片",
    ".webp": "图片", ".ico": "图片", ".bmp": "图片",
}

_EMPTY_DIR_TEXT = {
    "性能诊断": ("暂无性能诊断数据", "运行性能诊断并导出后，报告会自动归档到 {path}。"),
    "本地资料站": ("暂无本地资料站项目", "将网站或小程序项目目录放入 {path} 后点击刷新即可按项目浏览。"),
    "采集资料/作品弹幕": ("暂无作品弹幕", "采集作品弹幕后会按平台和作品 ID 归档到 {path}。"),
    "采集资料/评论区": ("暂无评论区数据", "采集评论区后会按平台和作品 ID 归档到 {path}。"),
    "音乐/音乐信息": ("暂无音乐信息", "采集音乐信息后会按歌曲名归档到 {path}。"),
}


def _fmt_music_duration(raw) -> str:
    try:
        total = int(round(float(raw)))
    except (TypeError, ValueError):
        return "-"
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _read_text_snapshot(path, max_bytes=128 * 1024) -> str:
    try:
        if os.path.getsize(path) > max_bytes:
            return ""
        with open(path, "rb") as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            return ""
    except OSError:
        return ""
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _site_readme_summary(text: str) -> tuple[str, str]:
    heading, desc = "", ""
    in_code = False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line:
            continue
        match = re.match(r"^#{1,6}\s+(.+)$", line)
        if match:
            if not heading:
                heading = match.group(1).strip()
            continue
        if line.startswith(("|", "-", "*", ">", "!", "[", "<")):
            continue
        cleaned = re.sub(r"[*_`]", "", line)
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
        cleaned = " ".join(cleaned.split())
        if cleaned:
            desc = cleaned[:240]
            break
    return heading, desc


def _json_chart_spec(files):
    """识别抖音指数 / 网易云乐迷团 JSON 快照并生成图表 spec；不匹配返回 None。"""
    by_name = {f.get("name") or "": f for f in files if isinstance(f, dict)}
    cand = by_name.get("latest.json")
    if cand is None:
        idxs = sorted((f for n, f in by_name.items()
                       if n.startswith("抖音指数_") and n.endswith(".json")),
                      key=lambda f: f.get("name") or "", reverse=True)
        if idxs:
            cand = idxs[0]
    if cand is not None:
        data = _read_json_snapshot(cand.get("path") or "")
        if data and (data.get("meta") or {}).get("platform") == "douyin_index":
            core = data.get("core_metrics") or {}
            series = [
                ("likelistday", "新增点赞"), ("fanslistday", "净增粉丝"),
                ("sharelistday", "新增分享"), ("commentlistday", "新增评论"),
                ("itemlistday", "新增作品"),
            ]
            by_date = {}
            for key, _label in series:
                for it in core.get(key) or []:
                    if not isinstance(it, dict):
                        continue
                    d = str(it.get("date") or "")
                    if len(d) != 8 or not d.isdigit():
                        continue
                    label = f"{d[:4]}-{d[4:6]}-{d[6:]}"
                    val = it.get("count")
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        by_date.setdefault(label, {})[key] = str(val)
                    elif isinstance(val, str) and val.strip():
                        by_date.setdefault(label, {})[key] = val.strip()
            dates = sorted(by_date)
            if dates:
                columns = ["日期"] + [label for _, label in series]
                rows = [[d] + [by_date[d].get(key, "") for key, _ in series]
                        for d in dates]
                author = (data.get("author") or {}).get("user_name") or ""
                title = "抖音指数 · 每日趋势" + (f"（{author}）" if author else "")
                return _build_chart_spec(
                    dates, columns, rows, len(dates), unit="天", title=title,
                    empty_text="该快照暂无可绘制的每日趋势\n接口未返回每日点赞 / 粉丝 / 分享 / 评论 / 作品变化")
    fans_files = [f for n, f in by_name.items()
                  if n == "latest.json"
                  or (n.startswith("乐迷团统计_") and n.endswith(".json"))]
    if fans_files:
        snaps = {}
        for f in fans_files:
            data = _read_json_snapshot(f.get("path") or "", max_bytes=1_000_000)
            if not data:
                continue
            meta = data.get("meta") or {}
            stats = data.get("stats") or {}
            if meta.get("platform") != "netease_fans" or not isinstance(stats, dict):
                continue
            when = str(meta.get("fetched_at") or "")
            if len(when) < 16:
                continue
            snaps[when] = (when[5:16], stats)
            if len(snaps) >= 200:
                break
        if snaps:
            keys = sorted(snaps)
            fields = [
                ("total_members", "成员总数"), ("active_members", "活跃成员"),
                ("new_members_week", "本周新增"), ("played_song_uv", "今日听歌"),
                ("fans_note_uv", "今日笔记"),
            ]
            times = [snaps[k][0] for k in keys]
            columns = ["时间"] + [label for _, label in fields]
            rows = []
            for k in keys:
                stats = snaps[k][1]
                row = [snaps[k][0]]
                for key, _ in fields:
                    v = stats.get(key)
                    row.append(str(v) if isinstance(v, (int, float))
                               and not isinstance(v, bool) else "")
                rows.append(row)
            return _build_chart_spec(
                times, columns, rows, len(keys), unit="次快照",
                title="网易云乐迷团 · 历史快照",
                empty_text="暂无可用历史快照\n快照记录为空或所有指标全程无变化")
    return None


_MAX_PREVIEW_POINTS = 800
_MAX_PREVIEW_METRICS = 5


def _downsample_preview_points(points, limit=_MAX_PREVIEW_POINTS):
    """折线绘制前按桶保留首尾与极值点；保留原始横轴索引，不改变时间跨度。"""
    points = list(points or [])
    if len(points) <= limit:
        return points
    ordered = sorted(points, key=lambda item: item[0])
    bucket_count = max(1, (limit - 2) // 2)
    n = len(ordered)
    picked = {}
    for bucket in range(bucket_count):
        start = bucket * n // bucket_count
        end = (bucket + 1) * n // bucket_count
        chunk = ordered[start:end]
        if not chunk:
            continue
        low = min(chunk, key=lambda item: (item[1], item[0]))
        high = max(chunk, key=lambda item: (item[1], item[0]))
        picked[low[0]] = low
        picked[high[0]] = high
    picked[ordered[0][0]] = ordered[0]
    picked[ordered[-1][0]] = ordered[-1]
    result = [picked[idx] for idx in sorted(picked)]
    if len(result) > limit:
        step = (len(result) - 1) / max(1, limit - 1)
        indexes = sorted({round(i * step) for i in range(limit)} | {0, len(result) - 1})
        result = [result[i] for i in indexes][:limit]
    return result


class _DanmakuStatsPreview(QWidget):
    """运营数据时间序列的快捷图表预览（每次绘制读取当前主题色板）。"""

    def __init__(self, spec, parent=None):
        super().__init__(parent)
        spec = spec or {}
        self._title = str(spec.get("title") or "数据图表预览")
        self._unit = str(spec.get("unit") or "条记录")
        self._total = int(spec.get("total") or 0)
        self._truncated = bool(spec.get("truncated"))
        self._times = [str(t or "") for t in (spec.get("times") or [])]
        raw_metrics = list(spec.get("metrics") or [])
        self._notes = list(spec.get("notes") or [])
        if len(raw_metrics) > _MAX_PREVIEW_METRICS:
            self._notes.append(
                f"仅显示前 {_MAX_PREVIEW_METRICS} 项指标（共 {len(raw_metrics)} 项）")
            raw_metrics = raw_metrics[:_MAX_PREVIEW_METRICS]
        processed = []
        for metric in raw_metrics:
            item = dict(metric) if isinstance(metric, dict) else {}
            points = list(item.get("points") or [])
            item["points"] = _downsample_preview_points(points, _MAX_PREVIEW_POINTS)
            processed.append(item)
        self._metrics = processed
        self._empty_text = str(spec.get("empty_text")
                               or "该条目暂无可绘制的数值趋势\n指标为空或全程无变化")
        self._cols = 2 if len(self._metrics) >= 2 else 1
        rows_n = max(1, (len(self._metrics) + self._cols - 1) // self._cols)
        self._empty = not self._metrics
        self._header_h = 30
        self._notes_h = 22 if self._notes else 0
        height = self._header_h + self._notes_h + (110 if self._empty else rows_n * 176 + 8)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip("\n".join(self._notes))

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        palette = theme.current_palette()
        text_color = palette.color(QPalette.WindowText)
        muted = palette.color(QPalette.PlaceholderText)
        base = palette.color(QPalette.Base)
        border = palette.color(QPalette.Shadow)
        w = self.width()
        margin = 4
        font = QFont(p.font())
        font.setPointSize(10)
        font.setBold(True)
        p.setFont(font)
        p.setPen(text_color)
        start = self._times[0] if self._times else ""
        end = self._times[-1] if self._times else ""
        span = start if start == end else f"{start} – {end}"
        head = f"{self._title} · 共 {self._total} {self._unit}"
        if span:
            head += f" · {span}"
        if self._truncated:
            head += f"（已解析前 {len(self._times)} 条）"
        p.drawText(QRectF(margin, 2, w - margin * 2, 24),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   p.fontMetrics().elidedText(head, Qt.ElideRight, max(10, w - margin * 2)))
        y = self._header_h
        if self._notes:
            note_font = QFont(p.font())
            note_font.setPointSizeF(8.5)
            note_font.setBold(False)
            p.setFont(note_font)
            p.setPen(muted)
            note = ("未绘制指标：" if not self._empty else "") + " · ".join(self._notes)
            p.drawText(QRectF(margin, y - 2, w - margin * 2, 20),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       p.fontMetrics().elidedText(note, Qt.ElideRight, max(10, w - margin * 2)))
            y += self._notes_h
        if self._empty:
            rect = QRectF(margin, y, w - margin * 2, 92)
            p.setPen(QPen(border, 1))
            p.setBrush(base)
            p.drawRoundedRect(rect, 10, 10)
            empty_font = QFont(p.font())
            empty_font.setPointSize(10)
            empty_font.setBold(False)
            p.setFont(empty_font)
            p.setPen(muted)
            p.drawText(rect, Qt.AlignCenter, self._empty_text)
            return
        gap = 12
        card_w = (w - margin * 2 - gap * (self._cols - 1)) / self._cols
        card_h = 176
        for idx, metric in enumerate(self._metrics):
            row, col = divmod(idx, self._cols)
            rect = QRectF(margin + col * (card_w + gap), y + row * card_h,
                          card_w, card_h - 8)
            self._paint_card(p, rect, metric, palette)

    def _paint_card(self, p, rect, metric, palette):
        text_color = palette.color(QPalette.WindowText)
        muted = palette.color(QPalette.PlaceholderText)
        base = palette.color(QPalette.Base)
        border = palette.color(QPalette.Shadow)
        grid = palette.color(QPalette.Shadow)
        line_color = QColor(theme.color(metric["color"]))
        p.setPen(QPen(border, 1))
        p.setBrush(base)
        p.drawRoundedRect(rect, 10, 10)
        pad = 12
        inner = rect.adjusted(pad, pad - 2, -pad, -pad + 2)
        title_font = QFont(p.font())
        title_font.setPointSize(10)
        title_font.setBold(True)
        p.setFont(title_font)
        p.setPen(text_color)
        p.drawText(QRectF(inner.left(), inner.top(), inner.width() * 0.5, 20),
                   Qt.AlignLeft | Qt.AlignVCenter, metric["name"])
        p.setPen(line_color)
        p.drawText(QRectF(inner.left() + inner.width() * 0.5, inner.top(),
                          inner.width() * 0.5, 20),
                   Qt.AlignRight | Qt.AlignVCenter,
                   f"{metric.get('latest_label') or '最新'} {metric['latest']}")
        left = inner.left() + 52
        right = inner.right() - 6
        top = inner.top() + 28
        bottom = inner.bottom() - 20
        pw = max(10.0, right - left)
        ph = max(10.0, bottom - top)
        vals = [v for _, v in metric["points"]]
        vmin, vmax = min(vals), max(vals)
        span = vmax - vmin
        if span <= 0:
            span = abs(vmax) or 1.0
        low = vmin - span * 0.18
        if vmin >= 0:
            low = max(0.0, low)
        high = vmax + span * 0.18
        if high <= low:
            high = low + 1.0
        if (all(float(v).is_integer() for _, v in metric["points"])
                and high - low >= 1):
            # 整数计数保持整数刻度，避免 4.5 / 37.4 这类小数轴标。
            low = math.floor(low)
            high = math.ceil(high)
            if int(high - low) % 2:
                high += 1
        axis_font = QFont(p.font())
        axis_font.setPointSizeF(8.0)
        axis_font.setBold(False)
        p.setFont(axis_font)
        for i in range(3):
            gy = top + ph * i / 2
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(left, gy), QPointF(right, gy))
            tick_val = high - (high - low) * i / 2
            p.setPen(muted)
            p.drawText(QRectF(inner.left(), gy - 9, left - inner.left() - 4, 18),
                       Qt.AlignRight | Qt.AlignVCenter,
                       _fmt_stat_axis(tick_val, high - low))
        n = max(1, len(self._times))
        pts = []
        for row_i, val in metric["points"]:
            x = left + (pw * row_i / (n - 1) if n > 1 else pw / 2)
            py = bottom - (val - low) / (high - low) * ph
            pts.append(QPointF(x, py))
        if pts:
            area = QPolygonF([QPointF(pts[0].x(), bottom)] + pts
                             + [QPointF(pts[-1].x(), bottom)])
            grad = QLinearGradient(0, top, 0, bottom)
            grad.setColorAt(0, QColor(line_color.red(), line_color.green(),
                                      line_color.blue(), 72))
            grad.setColorAt(1, QColor(line_color.red(), line_color.green(),
                                      line_color.blue(), 6))
            p.setPen(Qt.NoPen)
            p.setBrush(grad)
            p.drawPolygon(area)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(line_color, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            for a, b in zip(pts, pts[1:]):
                p.drawLine(a, b)
            if len(pts) <= 40:
                p.setPen(Qt.NoPen)
                p.setBrush(line_color)
                for pt in pts:
                    p.drawEllipse(pt, 2.6, 2.6)
        p.setFont(axis_font)
        p.setPen(muted)
        if self._times:
            t_start, t_end = self._times[0], self._times[-1]
            p.drawText(QRectF(left, bottom + 3, 84, 16),
                       Qt.AlignLeft | Qt.AlignVCenter, t_start)
            if t_end != t_start:
                p.drawText(QRectF(right - 84, bottom + 3, 84, 16),
                           Qt.AlignRight | Qt.AlignVCenter, t_end)
                if pw > 210 and len(self._times) >= 3:
                    mid = self._times[len(self._times) // 2]
                    p.drawText(QRectF(left + pw / 2 - 48, bottom + 3, 96, 16),
                               Qt.AlignCenter, mid)


def _json_stem(path: str) -> str:
    """文件名去扩展名（路径字符串版，避免为 6500+ 个文件构造 Path 对象）。"""
    name = os.path.basename(path)
    return name[:-5] if name.lower().endswith(".json") else os.path.splitext(name)[0]




class _ArchiveTitle(ElidedLabel):
    """短标题让状态紧随其后，长标题先省略，窗口变宽时仍按完整标题计算。"""

    def __init__(self, title):
        super().__init__(" ".join(title.split()))
        self.setObjectName("assetRowTitle")
        self.setProperty("role", "sectionTitle")
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.setMinimumWidth(1)

    def sizeHint(self):
        size = super().sizeHint()
        size.setWidth(self.fontMetrics().horizontalAdvance(self.full_text()) + 2)
        return size


class _RowWidget(QWidget):
    """可点击行：点击任意位置触发 clicked 回调（对应原版整行 <Button-1>）；右键弹菜单。

    on_double 不为空时，双击行任意位置也触发（聚合条目行用它打开二级目录）。
    """

    def __init__(self, on_click, on_context=None, parent=None, on_double=None):
        super().__init__(parent)
        self.setObjectName("assetRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self._on_click = on_click
        self._on_context = on_context
        self._on_double = on_double

    def mousePressEvent(self, event):
        # 列表刷新时行已被 deleteLater，但点击事件仍在派发队列中——直接忽略
        try:
            if event.button() == Qt.LeftButton and self._on_click:
                self._on_click()
            super().mousePressEvent(event)
        except RuntimeError:
            pass

    def mouseDoubleClickEvent(self, event):
        try:
            if event.button() == Qt.LeftButton and self._on_double:
                self._on_double()
                event.accept()
                return
            super().mouseDoubleClickEvent(event)
        except RuntimeError:
            pass

    def contextMenuEvent(self, event):
        try:
            if self._on_context:
                gp = event.globalPos()   # PySide6 返回 QPoint（个别绑定是 QPointF）
                self._on_context(gp if isinstance(gp, QPoint) else gp.toPoint())
            super().contextMenuEvent(event)
        except RuntimeError:
            pass


class _ThumbLabel(QLabel):
    """缩略图：吞掉单击（不触发行点击/详情窗），双击播放本地视频。"""

    def __init__(self, on_dblclick, parent=None):
        super().__init__(parent)
        self._on_dblclick = on_dblclick

    def mousePressEvent(self, event):
        event.accept()  # 阻止冒泡到 _RowWidget（单击缩略图不弹详情窗）

    def mouseDoubleClickEvent(self, event):
        try:
            if event.button() == Qt.LeftButton and self._on_dblclick:
                self._on_dblclick()
        except RuntimeError:
            pass


class _IndexRun:
    """每轮一个进度快照。工作线程不接触控件，界面按帧取最新值。"""

    def __init__(self, title):
        self.title = title
        self.cancelled = threading.Event()
        self.saving = False
        self.latest = ("读取清单", 0, 0, "")

    def progress(self, stage, done=0, total=0, unit=""):
        if self.cancelled.is_set():
            raise CancelledError
        self.latest = (stage, done, total, unit)

    def status(self):
        stage, done, total, unit = self.latest
        if total:
            counts = (f"{_fmt_size(done)} / {_fmt_size(total)}" if unit == "bytes"
                      else f"{done:,} / {total:,}")
            stage += f"  {counts}  ({done * 100 // total}%)"
        elif done:
            stage += f"  {done:,} 个文件"
        return stage, done, total

    def cancel(self):
        if not self.saving:
            self.cancelled.set()


class AssetPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self.setObjectName("assetPage")
        self.setStyleSheet(_asset_styles())
        self._all_files = []            # 本地扫描结果全量
        self._shown = 0                 # 已渲染数量
        self._folder = ""
        self._local_dir = ""            # 本地资源「文件夹」筛选（相对路径，"" = 全部）
        self._cur_group = None          # 本地列表当前分组标题（懒加载跨批次延续）
        self._dir_locked = False        # 本地资源目录是否锁定（只读 + 持久化恢复）
        self._local_scanning = False    # 本地资源扫描进行中（自动扫描去重用）
        self._scanned_folder = ""       # 最近一次扫描完成的目录（切页回来不重复扫）
        self._disk_items = []           # 磁盘已下载数据全量
        self._cover_cancel = None
        self._cover_paused = False
        self._cover_scanning = False
        self._collected_all_items = []  # 当前平台筛选后的列表
        self._collected_page = 1        # 当前页码（分页渲染）
        self._collected_rendering = False   # 整页渲染重入保护（分页条失焦会触发跳页）
        self._collected_pager_spin = None   # 当前分页条「跳至」数字框（重建前屏蔽信号）
        self._dl_state = {}             # 条目下载状态：'downloading' / 'done'
        self._archive_reserved = set()   # 批次已选中但尚未轮到的作品
        self._cover_busy = set()
        self._no_dl = _load_no_dl()     # 不可下载标记（auto/manual/allow，持久化）
        self._search_var = ""           # 搜索关键词
        self._checked_keys = set()      # 只对当前筛选范围执行勾选操作
        self._archive_reviews = {}
        self._archive_scope_filters = {}
        self._tcdoc_preparing = False
        self._reload_gen = 0            # 骨架加载代数守卫（中途刷新作废旧轮）
        self._index_run = None
        self._collected_loading = False
        self._collected_request_scope = None
        self._collected_pending = None
        self._receipt_save_pending = False
        self._receipt_save_running = False
        self._receipt_save_timer = QTimer(self)
        self._receipt_save_timer.setSingleShot(True)
        self._receipt_save_timer.setInterval(300)
        self._receipt_save_timer.timeout.connect(self._flush_collected_view)
        self._archive_busy_keys = set()
        self._archive_busy_deferred = set()
        self._archive_visible = False
        self._archive_recent_pending = False
        self._archive_changes = None
        self._archive_receipts = set()
        self._archive_gap = False
        self._archive_sync_timer = QTimer(self)
        self._archive_sync_timer.setInterval(250)
        self._archive_sync_timer.timeout.connect(self._sync_new_assets)
        self._view_mode = "entries"     # entries=已获取条目 / files=下载目录文件清单
        self._plain_groups = []         # files 视图的数据源（按一次导出的产物聚合）
        self._plain_dir = ""            # files 视图对应的 download 子目录名
        self._collected_view_error = ""  # 最近一次清单读取失败原因（仅用于空态区分，不展示原始路径）
        self._data_preview_ui = None
        self._data_preview_cat = ""
        self._data_preview_show_files = False
        self._data_preview_state = {}
        self._data_preview_payloads = {}
        self._loaded_view_scope = None
        self._loaded_view_items = []
        self._loaded_view_metadata = {}
        self._db_page = 1               # 数据库浏览当前页码
        self._db_total = 0              # 数据库浏览总条数
        self._db_rows = []              # 当前页原始行（含 dedup_key）
        self._db_filling = False        # 数据库表填充中（抑制勾选计数刷新）
        self._db_sort_col = -1           # 数据库浏览当前排序列（-1 = 默认按入库倒序）
        self._db_sort_asc = True        # 数据库浏览当前排序方向
        self._ov_events = []            # 线下活动清单
        self._ov_event_map = {}         # key -> OfflineEvent
        self._ov_events_loaded = False
        self._ov_events_loading = False
        self._ov_events_request = None
        self._ov_events_running = None
        self._ov_page_visible = False
        self._ov_populating = False
        self._ov_rows = []              # 当前活动搜索结果
        self._ov_searching = False
        self._ov_cancel = None
        self._ov_sorter = None
        self._ov_manual_resize = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 顺序：资源归档 | 采集记录 | 本地文件 | 活动视频
        self.tabs = QTabWidget()
        self.tabs.setObjectName("assetTabs")
        layout.addWidget(self.tabs)
        self.tabs.addTab(self._build_collected_tab(), "资源归档")
        self.tabs.addTab(self._build_db_tab(), "采集记录")
        self.tabs.addTab(self._build_local_tab(), "本地文件")
        self.tabs.addTab(self._build_offline_video_tab(), "活动视频")
        # 切到数据库浏览 Tab 时刷新（采集后无需切页面，直接切 Tab 即可见新数据）
        self.tabs.currentChanged.connect(self._on_tab_changed)

    def on_theme_changed(self):
        """刷新已有控件的颜色，不扫描磁盘、不重建资源行或重新加载图片。"""
        self.setStyleSheet(_asset_styles())
        if hasattr(self, "db_table"):
            accent = QBrush(QColor(theme.color("link")))
            for row in range(self.db_table.rowCount()):
                item = self.db_table.item(row, 4)
                if item is not None:
                    item.setForeground(accent)
        for browser in self.findChildren(_ContentBrowser):
            browser.refresh_theme()
        self._refresh_folder_group_style()
        for label in self.findChildren(QLabel):
            icon_name = label.property("assetGroupIcon")
            if icon_name:
                size = max(22, min(28, label.width() // 2))
                try:
                    label.setPixmap(line_icon(str(icon_name), theme.color("muted"), size).pixmap(size, size))
                except RuntimeError:
                    pass
        for button in self.findChildren(QPushButton):
            if button.property("assetPreviewPlayIcon"):
                button.setIcon(line_icon("play", theme.color("text"), 16))
        for preview in self.findChildren(_DanmakuStatsPreview):
            preview.update()

    def _on_tab_changed(self, idx: int):
        name = self.tabs.tabText(idx) if 0 <= idx < self.tabs.count() else ""
        if name == "资源归档":
            self._resume_archive_sync()
        if name != "活动视频":
            self._ov_cancel_event_load()
        if name == "采集记录":
            self._db_reload_tables()
        elif name == "本地文件":
            self._auto_scan_local()
        elif name == "活动视频":
            self._ov_ensure_events()

    # ==================== 本地资源 ====================

    def _build_local_tab(self) -> QWidget:
        f = QWidget()
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        toolbar = _asset_toolbar(v)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.dir_entry = QLineEdit()
        self.dir_entry.setMinimumWidth(100)
        self.dir_entry.setPlaceholderText("选择要浏览的媒体文件夹")
        self.dir_entry.setToolTip(
            "选定目录会记住并锁定；点击锁定按钮切换只读状态，避免误改扫描目录")
        self.dir_entry.editingFinished.connect(self._on_dir_edited)
        row.addWidget(self.dir_entry, 1)
        self.pick_btn = _asset_action("选择文件夹", self._pick_folder)
        row.addWidget(self.pick_btn)
        self.dir_lock_btn = icon_button(
            "", "锁定当前目录（只读并在下次启动恢复）",
            (36, 32), False, "font-size: 15px;", self._toggle_dir_lock)
        self.dir_lock_btn.setIcon(line_icon("unlock", theme.color("text"), 16))
        row.addWidget(self.dir_lock_btn)
        toolbar.addLayout(row)

        cfg = QHBoxLayout()
        cfg.setSpacing(8)
        cfg.addWidget(_asset_label("上限"))
        self.limit_entry = QLineEdit("0")
        self.limit_entry.setFixedWidth(48)
        self.limit_entry.setToolTip("扫描文件数量上限，0 表示全部")
        cfg.addWidget(self.limit_entry)
        cfg.addWidget(_asset_label("0 = 全部"))
        cfg.addSpacing(4)
        cfg.addWidget(_asset_label("间隔 / 秒"))
        self.batch_entry = QLineEdit("0")
        self.batch_entry.setFixedWidth(44)
        self.batch_entry.setToolTip("每批文件之间等待的秒数，0 表示不等待")
        cfg.addWidget(self.batch_entry)
        self.inc_var = QCheckBox("增量模式")
        self.inc_var.setToolTip("扫描结果增量写入索引，下次启动保留此设置")
        try:
            self.inc_var.setChecked(bool(load_convert_config().get("local_inc_enabled", False)))
        except Exception:
            pass
        self.inc_var.toggled.connect(self._save_inc_var)
        cfg.addWidget(self.inc_var)
        cfg.addStretch(1)
        cfg.addWidget(_asset_action("扫描资源", self._scan, primary=True))
        toolbar.addLayout(cfg)

        frow = QHBoxLayout()
        frow.setSpacing(8)
        frow.addWidget(_asset_label("文件夹"))
        self.local_dir_sel = QComboBox()
        self.local_dir_sel.addItem("全部文件夹", "")
        self.local_dir_sel.setMinimumWidth(120)
        self.local_dir_sel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.local_dir_sel.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.local_dir_sel.setMinimumContentsLength(8)
        self.local_dir_sel.setToolTip("筛选当前目录及其全部子目录；扫描结果按文件夹分组")
        self.local_dir_sel.currentIndexChanged.connect(self._on_local_dir_changed)
        frow.addWidget(self.local_dir_sel, 1)
        self.pin_dir_btn = icon_button(
            "", "把此子目录锁定为扫描根目录并重新扫描",
            (36, 32), False, "font-size: 15px;", self._pin_local_dir)
        self.pin_dir_btn.setIcon(line_icon("pin", theme.color("text"), 16))
        frow.addWidget(self.pin_dir_btn)
        toolbar.addLayout(frow)
        self.local_status = _asset_label("", wrap=True)
        v.addWidget(self.local_status)
        self.local_scroll, _, self.local_layout = self._make_scroll()
        v.addWidget(self.local_scroll, 1)
        self._restore_dir_var()
        return f

    def _save_inc_var(self, checked):
        """本地资源「增量模式(写入索引)」勾选状态写入 config。"""
        try:
            cfg = load_convert_config()
            cfg["local_inc_enabled"] = bool(checked)
            save_convert_config(cfg)
        except Exception:
            pass

    # ---------- 目录锁定（记住并固定扫描根目录） ----------

    def _save_dir_var(self, folder=None):
        """目录写入配置：下次启动/切页自动恢复（「锁定目录」的持久化部分）。"""
        try:
            cfg = load_convert_config()
            cfg["local_folder"] = str(
                folder if folder is not None else (self._folder or ""))
            cfg["local_folder_locked"] = bool(getattr(self, "_dir_locked", False))
            save_convert_config(cfg)
        except Exception:
            pass

    def _restore_dir_var(self):
        """启动时恢复上次的锁定目录；目录已不存在则清空并说明，不静默沿用。"""
        try:
            cfg = load_convert_config()
            folder = str(cfg.get("local_folder") or "")
            locked = bool(cfg.get("local_folder_locked", False))
        except Exception:
            folder, locked = "", False
        if folder:
            if os.path.isdir(folder):
                self._folder = folder
                self.dir_entry.setText(folder)
            else:
                locked = False
                self.local_status.setText(f"（上次锁定的目录已不存在：{folder}）")
        self._set_dir_locked(locked)

    def _set_dir_locked(self, locked: bool):
        """切换锁定外观：锁定后路径只读、选择按钮禁用（防误改扫错目录）。"""
        self._dir_locked = bool(locked)
        self.dir_entry.setReadOnly(self._dir_locked)
        self.pick_btn.setEnabled(not self._dir_locked)
        self.dir_lock_btn.setIcon(line_icon(
            "lock" if self._dir_locked else "unlock", theme.color("text"), 16))
        self.dir_lock_btn.setToolTip(
            "已锁定：路径只读、选择按钮禁用，下次启动自动恢复该目录（点此解锁）"
            if self._dir_locked else
            "锁定当前目录（锁定后路径只读，下次启动自动恢复该目录）")

    def _toggle_dir_lock(self):
        self._set_dir_locked(not getattr(self, "_dir_locked", False))
        self._save_dir_var()
        self.app.toast("已锁定当前目录" if self._dir_locked else "已解锁，可重新选择目录",
                       "info")

    def _on_dir_edited(self):
        """手输/粘贴路径后回车：校验目录有效才保存（无效则还原上次的目录）。"""
        if getattr(self, "_dir_locked", False):
            return
        path = self.dir_entry.text().strip()
        if not path:
            return
        if os.path.isdir(path):
            self._folder = path
            self._save_dir_var(path)
        else:
            self.app.toast("目录不存在", "warning")
            self.dir_entry.setText(self._folder or "")

    def _pin_local_dir(self):
        """把「文件夹」下拉里下钻到的子目录锁定为扫描根目录，并立即重扫。"""
        rel = self._local_dir or ""
        if not rel:
            self.app.toast("请先在「文件夹」下拉里选一个子文件夹", "warning")
            return
        root = self._folder or self.dir_entry.text().strip()
        if not root or not os.path.isdir(root):
            self.app.toast("请先选择有效文件夹", "warning")
            return
        target = os.path.join(root, *rel.split("/"))
        if not os.path.isdir(target):
            self.app.toast("该子文件夹已不存在，请重新扫描", "error")
            return
        self.dir_entry.setText(target)
        self._folder = target
        self._set_dir_locked(True)
        self._save_dir_var(target)
        self._scan()

    def _on_local_dir_changed(self, _idx=0):
        """「文件夹」下拉切换：按所选目录（含子层级）重新渲染本地资源列表。"""
        self._local_dir = self.local_dir_sel.currentData() or ""
        self._shown = 0
        self._cur_group = None
        self._render_local_batch()
        self._update_local_status()

    def _local_view(self) -> list:
        """当前「文件夹」筛选后的可见文件列表（选父目录含其下所有层级）。"""
        d = self._local_dir
        if not d:
            return self._all_files
        pre = d + "/"
        return [f for f in self._all_files
                if (f.get("rel_dir") or "") == d
                or (f.get("rel_dir") or "").startswith(pre)]

    def _make_scroll(self):
        """构造滚动区：QScrollArea + QWidget 容器 + 垂直布局。"""
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        container = QWidget()
        lay = QVBoxLayout(container)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        lay.addStretch(1)
        scroll.setWidget(container)
        return scroll, container, lay

    def _pick_folder(self):
        """选目录 → 立即记忆并扫描（选完还要再点一次扫描的旧流程已去掉）。"""
        path = QFileDialog.getExistingDirectory(
            self, "选择资源文件夹",
            self.dir_entry.text().strip() or self._folder or "")
        if not path:
            return
        self._folder = path
        self.dir_entry.setText(path)
        self._save_dir_var(path)
        self._scan()

    def _scan(self):
        folder = self.dir_entry.text().strip() or self._folder
        if not folder or not os.path.isdir(folder):
            self.app.toast("请先选择有效文件夹", "warning")
            return
        try:
            limit = int(self.limit_entry.text().strip() or "0")
        except ValueError:
            limit = 0
        try:
            interval = float(self.batch_entry.text().strip() or "0")
        except ValueError:
            interval = 0
        self._folder = folder
        self._save_dir_var(folder)      # 扫过的目录即记忆（下次启动自动恢复）
        inc = self.inc_var.isChecked()
        self._local_scanning = True
        self.local_status.setText("正在扫描（含子文件夹）…")

        def work():
            import time
            # 深度固定「全部层级」：本地资源就是要逐级读到子文件夹
            files = scan_assets(folder, limit=limit, depth=-1)
            # 分批限流：每 BATCH 个暂停 interval 秒（模拟/控制扫描节奏）
            if interval > 0 and len(files) > BATCH:
                for i in range(BATCH, len(files), BATCH):
                    time.sleep(interval)
            if inc and files:
                append_scan_cache(files)
            return files, folder

        def done(result, err):
            self._local_scanning = False
            if err:
                self._scanned_folder = ""
                self.app.toast(str(err), "error")
                return
            files, folder = result
            self._scanned_folder = folder
            self._all_files = files
            self._shown = 0
            self._cur_group = None
            self._rebuild_local_dirs(files)   # 重建「文件夹」下拉（默认全部）
            self._render_local_batch()
            self._update_local_status()

        run_bg(work, done)

    def _auto_scan_local(self):
        """切到本地资源页时自动扫描锁定的目录（不必每次手点「扫描」）。

        已扫过同一目录则不重复扫；有正在进行的扫描直接跳过。
        """
        if getattr(self, "_local_scanning", False):
            return
        folder = self.dir_entry.text().strip() or self._folder
        if not folder or not os.path.isdir(folder):
            return
        if self._all_files and getattr(self, "_scanned_folder", "") == folder:
            return
        self._folder = folder
        self._scan()

    def _rebuild_local_dirs(self, files):
        """按扫描结果重建「文件夹」下拉：含各级父目录，树序排列 + 层级缩进。"""
        dirs = set()
        for f in files:
            rel = f.get("rel_dir") or ""
            if not rel:
                continue
            parts = rel.split("/")
            for i in range(1, len(parts) + 1):
                dirs.add("/".join(parts[:i]))
        ordered = sorted(dirs, key=lambda p: [s.lower() for s in p.split("/")])
        sel = self.local_dir_sel
        sel.blockSignals(True)
        sel.clear()
        sel.addItem("全部文件夹", "")
        for p in ordered:
            sel.addItem("　" * p.count("/") + p.split("/")[-1], p)
            sel.setItemData(sel.count() - 1, p, Qt.ToolTipRole)
        sel.setCurrentIndex(0)
        sel.blockSignals(False)
        self._local_dir = ""

    def _update_local_status(self):
        """状态行：锁定标记 / 资源总数 / 分类计数 / 涉及文件夹数 / 当前筛选范围。"""
        files = self._all_files
        lock = "已锁定 · " if getattr(self, "_dir_locked", False) else ""
        if not files:
            self.local_status.setText(f"{lock}尚未扫描到资源，请检查目录与扫描上限（含子文件夹）")
            return
        imgs = sum(1 for x in files if x["type"] == "image")
        vids = sum(1 for x in files if x["type"] == "video")
        auds = sum(1 for x in files if x["type"] == "audio")
        dirs_n = len({f.get("rel_dir") or "" for f in files})
        view = self._local_view()
        scope = ""
        if self._local_dir:
            scope = f" · 当前筛选「{self._local_dir}」{len(view)} 个"
        self.local_status.setText(
            f"{lock}共 {len(files)} 个资源（图片 {imgs} / 视频 {vids} / 音频 {auds}）"
            + (f"，分布在 {dirs_n} 个文件夹" if dirs_n > 1 else "")
            + scope
            + ("，已增量写入索引" if self.inc_var.isChecked() else ""))

    def _clear_layout(self, lay):
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w:
                # deleteLater 要等事件循环收尾才销毁；先隐藏，快速刷新时旧卡片
                # 不会留在原坐标覆盖新列表或分页条。
                w.hide()
                w.deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())

    def _render_local_batch(self):
        """懒加载：每次渲染 BATCH 个，最后挂「加载更多」按钮。

        列表用 self._local_view()（受「文件夹」下拉筛选）而不是全量，
        目录变化处插一条文件夹小标题 —— 逐级扫描后一眼能看出文件在哪一层。
        """
        lay = self.local_layout
        view = self._local_view()
        if not view:
            self._clear_layout(lay)
            tip = QLabel("（该文件夹下没有可预览的图片/视频/音频）"
                         if self._all_files else "（尚未扫描，选好文件夹后点 扫描）")
            tip.setStyleSheet("color: palette(placeholder-text); padding: 8px;")
            lay.addWidget(tip)
            lay.addStretch(1)
            return
        if self._shown == 0:
            self._clear_layout(lay)
            lay.addStretch(1)
            self._cur_group = None
        # 移除末尾 stretch 以便按顺序插入
        lay.takeAt(lay.count() - 1)
        end = min(self._shown + BATCH, len(view))
        for item in view[self._shown:end]:
            self._add_local_group_header(lay, item)
            self._render_local_item(item)
        self._shown = end
        if self._shown < len(view):
            more = QPushButton(f"加载更多（{len(view) - self._shown} 个）")
            more.setStyleSheet(
                "background: transparent; border: 1px solid palette(mid); color: palette(placeholder-text); padding: 4px;")
            more.clicked.connect(self._render_local_batch)
            lay.addWidget(more)
        lay.addStretch(1)

    def _add_local_group_header(self, lay, item):
        """目录变化时插入文件夹小标题（根目录 / 子目录相对路径）。"""
        rel = item.get("rel_dir") or ""
        if rel == getattr(self, "_cur_group", None):
            return
        self._cur_group = rel
        lbl = QLabel(rel or "(根目录)")
        lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px; padding: 5px 2px 1px 2px;")
        lbl.setToolTip(item.get("path", ""))
        lay.addWidget(lbl)

    def _render_local_item(self, item):
        row = _RowWidget(lambda item=item: self._show_local_detail(item))
        row.setToolTip("单击查看预览")
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 12, 12, 12)
        h.setSpacing(12)
        kind = item["type"]
        if kind == "image":
            thumb = self._load_local_thumb(item["path"], 90, 60)
        else:
            thumb = QLabel("")
            thumb.setFixedSize(90, 60)
            thumb.setAlignment(Qt.AlignCenter)
        thumb.setObjectName("assetThumbnail")
        h.addWidget(thumb)
        info = QVBoxLayout()
        info.setSpacing(5)
        title = _asset_label(_wrappable(item["name"]), "assetRowTitle", wrap=True)
        title.setToolTip(item["name"])
        info.addWidget(title)
        kind_name = {"image": "图片", "video": "视频", "audio": "音频"}.get(kind, kind)
        info.addWidget(_asset_label(f"{kind_name}  ·  {_fmt_size(item['size'])}  ·  {item['mtime']}", wrap=True))
        h.addLayout(info, 1)
        h.addWidget(_asset_action("预览", lambda _=False, it=item: self._show_local_detail(it),
                                  tip="查看预览（二级弹窗）"))
        self.local_layout.addWidget(row)

    def _fit_dialog_to_screen(self, win, width, height, min_width=0, min_height=0):
        """把弹窗尺寸限制在当前屏幕可用区以内，避免超出屏幕被裁切。"""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            max_w = max(320, area.width() - 48)
            max_h = max(240, area.height() - 80)
            width = min(width, max_w)
            height = min(height, max_h)
            if min_width:
                min_width = min(min_width, max_w)
            if min_height:
                min_height = min(min_height, max_h)
        if min_width > 0 or min_height > 0:
            win.setMinimumSize(max(1, min_width), max(1, min_height))
        win.resize(max(1, width), max(1, height))

    def _show_local_detail(self, item):
        """本地资源 → 二级预览弹窗（图片大图 / 视频首帧 + 文件信息）。"""
        kind = item.get("type")
        win = QDialog(self)
        win.setWindowTitle(f"预览 · {(item.get('name') or '')[:40]}")
        self._fit_dialog_to_screen(win, 880, 700, 560, 520)

        outer = QVBoxLayout(win)
        outer.setContentsMargins(10, 10, 10, 10)
        name = item.get("name") or ""
        title_lbl = QLabel(name if len(name) <= 40 else name[:37] + "…")
        title_lbl.setStyleSheet("font-size: 13px; font-weight: bold;")
        title_lbl.setWordWrap(False)
        title_lbl.setToolTip(name)
        title_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        outer.addWidget(title_lbl)

        preview = QLabel("预览加载中…")
        preview.setAlignment(Qt.AlignCenter)
        preview.setFixedSize(420, 260)
        preview.setStyleSheet(
            "background: palette(alternate-base); border-radius: 6px;"
            " color: palette(placeholder-text); font-size: 14px;")
        outer.addWidget(preview, 0, Qt.AlignHCenter)

        icon = {"video": "视频", "audio": "音频"}.get(kind, "")

        def work():
            if kind == "image":
                from toolbox.asset_preview import extract_image_preview_frame
                return extract_image_preview_frame(item["path"])
            if kind == "video":
                from toolbox.asset_preview import extract_video_preview_frame
                return extract_video_preview_frame(item["path"])
            return None

        def done(data, err):
            try:
                if not data:
                    preview.setText(icon)
                    return
                qimg = QImage.fromData(data)
                if qimg.isNull():
                    preview.setText(icon)
                    return
                preview.setText("")
                # 预览框按图片比例收缩，避免竖图两侧留下大块空白
                target_w, target_h = _fit_preview_size(qimg.width(), qimg.height())
                preview.setFixedSize(target_w, target_h)
                preview.setPixmap(QPixmap.fromImage(qimg).scaled(
                    target_w, target_h, Qt.KeepAspectRatio,
                    Qt.SmoothTransformation))
                self._fit_dialog_to_screen(
                    win,
                    min(880, max(560, target_w + 40)),
                    min(760, max(520, target_h + 210)),
                    560, 520)
            except RuntimeError:
                pass  # 弹窗已关闭

        run_bg(work, done)

        info_box = QVBoxLayout()
        info_box.setSpacing(2)
        dur_lbl = None
        rows = [
            ("类型", {"image": "图片", "video": "视频", "audio": "音频"}.get(kind, kind or "-")),
            ("大小", _fmt_size(item.get("size", 0))),
            ("修改时间", item.get("mtime") or "-"),
            ("所在目录", item.get("rel_dir") or "(根目录)"),
            ("完整路径", item.get("path") or "-"),
        ]
        if kind == "video":
            rows.insert(2, ("时长", "探测中…"))
        for k, val in rows:
            row_f = QHBoxLayout()
            kl = QLabel(f"{k}:")
            kl.setFixedWidth(72)
            kl.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
            row_f.addWidget(kl)
            wl = QLabel(_wrappable(str(val)))
            wl.setWordWrap(True)
            wl.setTextFormat(Qt.PlainText)
            wl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            wl.setMinimumSize(1, 1)
            wl.setStyleSheet("font-size: 12px;")
            row_f.addWidget(wl, 1)
            if k in ("完整路径", "所在目录"):
                self._attach_copy_menu(wl, str(val), k)
            if k == "时长":
                dur_lbl = wl
            info_box.addLayout(row_f)
        outer.addLayout(info_box)

        if kind == "video" and dur_lbl is not None:
            def probe_done(sec, err):
                try:
                    dur_lbl.setText(_fmt_duration_cn(sec) if sec else "-")
                except RuntimeError:
                    pass

            run_bg(lambda: _probe_video_duration(item["path"]), probe_done)

        bottom = QHBoxLayout()
        tip = QLabel("按 ESC 关闭")
        tip.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        bottom.addWidget(tip)
        bottom.addStretch(1)
        open_btn = QPushButton("播放" if kind in ("video", "audio") else "打开")
        if kind in ("video", "audio"):
            open_btn.setProperty("assetPreviewPlayIcon", True)
            open_btn.setIcon(line_icon("play", theme.color("text"), 16))
        open_btn.clicked.connect(lambda: self._open_media(item["path"]))
        bottom.addWidget(open_btn)
        reveal_btn = QPushButton("打开所在位置")
        reveal_btn.clicked.connect(lambda: self._reveal_media(item["path"]))
        bottom.addWidget(reveal_btn)
        copy_btn = QPushButton("复制路径")
        copy_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(item.get("path") or ""))
        bottom.addWidget(copy_btn)
        outer.addLayout(bottom)
        win.exec()

    def _load_local_thumb(self, path, w, h):
        """后台加载本地图片缩略图，回主线程设置 pixmap。"""
        lbl = QLabel("")
        lbl.setFixedSize(w, h)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet("background: palette(alternate-base); border-radius: 4px;")
        lbl.setToolTip(path)

        def load():
            try:
                from toolbox.asset_preview import extract_image_preview_frame
                return extract_image_preview_frame(path)
            except Exception:
                return None

        def done(data, err):
            if data:
                qimg = QImage.fromData(data)
                if not qimg.isNull():
                    lbl.setPixmap(QPixmap.fromImage(qimg).scaled(
                        w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation))

        run_bg(load, done)
        return lbl

    # ==================== 已获取资源（磁盘扫描） ====================

    # ==================== 线下现场视频 ====================

    def _build_offline_video_tab(self) -> QWidget:
        f = QWidget()
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        toolbar = _asset_toolbar(v)

        filters = QHBoxLayout()
        filters.setSpacing(8)
        filters.addWidget(_asset_label("年份"))
        self.ov_year_sel = QComboBox()
        self.ov_year_sel.setMinimumWidth(96)
        self.ov_year_sel.setMaximumWidth(120)
        self.ov_year_sel.setEnabled(False)
        self.ov_year_sel.currentIndexChanged.connect(lambda _: self._ov_populate_events())
        filters.addWidget(self.ov_year_sel)

        filters.addWidget(_asset_label("活动"))
        self.ov_event_sel = QComboBox()
        self.ov_event_sel.setEditable(True)
        self.ov_event_sel.setInsertPolicy(QComboBox.NoInsert)
        self.ov_event_sel.setMinimumWidth(240)
        self.ov_event_sel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.ov_event_sel.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.ov_event_sel.setMinimumContentsLength(14)
        self.ov_event_sel.lineEdit().setPlaceholderText("输入日期、活动名或城市筛选")
        self.ov_event_sel.setEnabled(False)
        self.ov_event_sel.currentIndexChanged.connect(self._ov_event_changed)
        self.ov_event_sel.lineEdit().returnPressed.connect(self._ov_resolve_typed_event)
        filters.addWidget(self.ov_event_sel, 1)

        filters.addWidget(_asset_label("平台"))
        self.ov_platform_sel = QComboBox()
        self.ov_platform_sel.addItems(["全部平台", "B站", "抖音（本地归档）"])
        self.ov_platform_sel.setMinimumWidth(118)
        self.ov_platform_sel.setMaximumWidth(150)
        self.ov_platform_sel.setEnabled(False)
        filters.addWidget(self.ov_platform_sel)
        toolbar.addLayout(filters)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.ov_refresh_btn = _asset_action(
            "刷新", self._ov_reload_events, tip="重新读取腾讯文档线下活动快照")
        actions.addWidget(self.ov_refresh_btn)
        self.ov_stop_btn = _asset_action("停止", self._ov_stop_search, tip="停止当前搜索，保留已完成结果")
        self.ov_stop_btn.setEnabled(False)
        actions.addWidget(self.ov_stop_btn)
        self.ov_export_btn = _asset_action("导出", self._ov_export, tip="导出当前结果为 Excel")
        self.ov_export_btn.setEnabled(False)
        actions.addWidget(self.ov_export_btn)
        self.ov_search_btn = _asset_action(
            "搜索", self._ov_start_search, primary=True,
            tip="搜索所选活动的现场视频（B站实时 + 抖音本地归档）")
        self.ov_search_btn.setEnabled(False)
        actions.addWidget(self.ov_search_btn)
        toolbar.addLayout(actions)

        self.ov_progress = QProgressBar()
        self.ov_progress.setTextVisible(False)
        self.ov_progress.setFixedHeight(8)
        self.ov_progress.setVisible(False)
        toolbar.addWidget(self.ov_progress)

        self.ov_summary_lbl = _asset_label("正在读取线下活动清单…", wrap=True)
        v.addWidget(self.ov_summary_lbl)

        self.ov_stack = QStackedWidget()
        hint_page = QWidget()
        hl = QVBoxLayout(hint_page)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addStretch(1)
        self.ov_hint = _asset_label("正在读取线下活动清单…", wrap=True)
        self.ov_hint.setAlignment(Qt.AlignCenter)
        self.ov_hint.setMinimumHeight(120)
        hl.addWidget(self.ov_hint)
        hl.addStretch(1)
        self.ov_stack.addWidget(hint_page)

        self._OV_HEADERS = ["来源", "标题", "作者", "时长", "发布", "说明", "链接"]
        self.ov_table = QTableWidget(0, len(self._OV_HEADERS))
        self.ov_table.setObjectName("assetTable")
        self.ov_table.setHorizontalHeaderLabels(self._OV_HEADERS)
        self.ov_table.verticalHeader().setVisible(False)
        self.ov_table.verticalHeader().setDefaultSectionSize(38)
        self.ov_table.setAlternatingRowColors(True)
        self.ov_table.setShowGrid(False)
        self.ov_table.setWordWrap(False)
        self.ov_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.ov_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.ov_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.ov_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ov_table.customContextMenuRequested.connect(self._ov_context_menu)
        self.ov_table.doubleClicked.connect(self._ov_open_index)
        hdr = self.ov_table.horizontalHeader()
        hdr.setMinimumSectionSize(34)
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setStretchLastSection(False)
        hdr.sectionResized.connect(self._ov_on_section_resized)
        for col, width in ((0, 145), (1, 400), (2, 90), (3, 56), (4, 96), (5, 100), (6, 48)):
            self.ov_table.setColumnWidth(col, width)
        self.ov_table.installEventFilter(self)
        self._ov_sorter = table_sort.install(
            self.ov_table, rows=self._ov_rows, skip_columns={6})
        self.ov_stack.addWidget(self.ov_table)
        v.addWidget(self.ov_stack, 1)

        self.ov_status_lbl = _asset_label("未开始", wrap=True)
        v.addWidget(self.ov_status_lbl)
        return f

    def _ov_clean_text(self, text: str) -> str:
        text = str(text or "")
        text = text.replace("「Cookie 管理」", "「账号与登录」").replace("Cookie 管理", "账号与登录")
        text = re.sub(r"(?i)cookie", "登录态", text)
        return text

    def _ov_on_section_resized(self, *_):
        if QApplication.mouseButtons() & Qt.LeftButton:
            self._ov_manual_resize = True

    def _ov_fit_title_column(self):
        if not hasattr(self, "ov_table") or self._ov_manual_resize:
            return
        vp = self.ov_table.viewport().width()
        if vp <= 0:
            return
        other = sum(self.ov_table.columnWidth(i)
                    for i in range(self.ov_table.columnCount()) if i != 1)
        self.ov_table.setColumnWidth(1, max(60, vp - other - 2))

    def eventFilter(self, obj, event):
        if obj is getattr(self, "ov_table", None) and event.type() == QEvent.Resize:
            if not getattr(self, "_ov_manual_resize", False):
                QTimer.singleShot(0, self._ov_fit_title_column)
        elif event.type() == QEvent.Resize:
            scroll = getattr(self, "collected_scroll", None)
            if scroll is not None and obj is scroll.viewport():
                timer = getattr(self, "_grid_resize_timer", None)
                if timer is not None:
                    timer.start()
        return super().eventFilter(obj, event)

    def _ov_reload_events(self):
        if self._ov_searching:
            self.app.toast("搜索进行中，请先停止再刷新活动清单", "warning")
            return
        if self._ov_events_loading:
            return
        self._ov_events_loaded = False
        self._ov_events_loading = False
        self._ov_events = []
        self._ov_event_map = {}
        self._ov_rows.clear()
        self.ov_table.setRowCount(0)
        self.ov_export_btn.setEnabled(False)
        self.ov_year_sel.clear()
        self.ov_event_sel.clear()
        for w in (self.ov_year_sel, self.ov_event_sel,
                  self.ov_platform_sel, self.ov_search_btn):
            w.setEnabled(False)
        self.ov_summary_lbl.setText("正在读取线下活动清单…")
        self._ov_set_hint("正在读取线下活动清单…")
        self.ov_status_lbl.setText("读取活动清单…")
        self._ov_ensure_events()

    def _ov_ensure_events(self):
        if (self._ov_events_loaded or self._ov_events_loading
                or not self._ov_event_view_active()):
            return
        request = {"cancel": threading.Event()}
        self._ov_events_request = request
        self._ov_events_loading = True
        self._ov_set_hint("正在读取线下活动清单…")
        self.ov_status_lbl.setText("读取活动清单…")
        self.ov_progress.setRange(0, 0)
        self.ov_progress.setVisible(True)
        self.ov_stop_btn.setEnabled(True)
        self.ov_refresh_btn.setEnabled(False)
        for widget in (self.ov_year_sel, self.ov_event_sel,
                       self.ov_platform_sel, self.ov_search_btn):
            widget.setEnabled(False)
        if self._ov_events_running is None:
            self._ov_start_event_load(request)

    def _ov_event_view_active(self):
        return (not self._disposed and self._ov_page_visible
                and 0 <= self.tabs.currentIndex() < self.tabs.count()
                and self.tabs.tabText(self.tabs.currentIndex()) == "活动视频")

    def _ov_start_event_load(self, request):
        self._ov_events_running = request
        thread, settled, poll_lease = [None], [False], [False]

        def check():
            if request["cancel"].is_set():
                raise RuntimeError("活动清单读取已取消")

        def work():
            return offline_events.load_events(check=check)

        def done(events, err):
            if settled[0]:
                return
            # Queued completion may arrive before the owning thread exits.
            if thread[0] is not None and thread[0].is_alive():
                if not poll_lease[0]:
                    common.TASKS.acquire((self,))
                    poll_lease[0] = True
                QTimer.singleShot(10, lambda: done(events, err))
                return
            settled[0] = True
            try:
                self._ov_events_running = None
                latest = self._ov_events_request
                if latest is not request:
                    if latest is not None and self._ov_event_view_active():
                        self._ov_start_event_load(latest)
                    return
                self._ov_events_request = None
                self._ov_events_loading = False
                if request["cancel"].is_set() or not self._ov_event_view_active():
                    return
                self.ov_progress.setVisible(False)
                self.ov_progress.setRange(0, 100)
                self.ov_stop_btn.setEnabled(False)
                self.ov_refresh_btn.setEnabled(True)
                if err:
                    msg = self._ov_clean_text(err)
                    self._ov_set_hint(f"读取活动清单失败：{msg}；可点刷新重试")
                    self.ov_status_lbl.setText("失败")
                    return
                self._ov_events = list(events or [])
                self._ov_events_loaded = True
                if not self._ov_events:
                    self._ov_set_hint("线下活动表为空；请先在「腾讯文档」页同步表格后重试")
                    self.ov_status_lbl.setText("未开始")
                    return
                self._ov_build_year_options()
                for widget in (self.ov_year_sel, self.ov_event_sel,
                               self.ov_platform_sel, self.ov_search_btn):
                    widget.setEnabled(True)
                self.ov_status_lbl.setText("未开始")
            finally:
                if poll_lease[0]:
                    common.TASKS.release((self,))

        try:
            thread[0] = run_bg(work, done, owner=self)
            if thread[0] is None:
                done(None, "页面已关闭")
        except Exception:
            done(None, "无法开始读取活动清单")

    def _ov_cancel_event_load(self):
        for request in (self._ov_events_request, self._ov_events_running):
            if request is not None:
                request["cancel"].set()
        self._ov_events_request = None
        self._ov_events_loading = False
        if not self._disposed and hasattr(self, "ov_progress") and not self._ov_searching:
            self.ov_progress.setVisible(False)
            self.ov_progress.setRange(0, 100)
            self.ov_stop_btn.setEnabled(False)
            self.ov_refresh_btn.setEnabled(True)

    def _pause_cover_backfill(self):
        self._cover_paused = True
        if self._cover_cancel is not None:
            self._cover_cancel.set()

    def on_hide(self):
        self._archive_visible = False
        self._archive_recent_pending = False
        self._pause_cover_backfill()
        self._ov_page_visible = False
        self._ov_cancel_event_load()
        super().on_hide()

    def hideEvent(self, event):
        self._ov_page_visible = False
        self._ov_cancel_event_load()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._archive_visible:
            self._resume_archive_sync()

    def closeEvent(self, event):
        self._flush_collected_view()
        self._stop_archive_index()
        self._pause_cover_backfill()
        self._ov_page_visible = False
        self._ov_cancel_event_load()
        super().closeEvent(event)

    def on_unload(self):
        self._flush_collected_view()
        self._stop_archive_index()
        self._pause_cover_backfill()
        self._ov_page_visible = False
        self._ov_cancel_event_load()
        super().on_unload()

    def shutdown(self):
        self._flush_collected_view()
        self._stop_archive_index()
        super().shutdown()

    def _ov_build_year_options(self):
        years = sorted({e.year for e in self._ov_events if e.year}, reverse=True)
        self.ov_year_sel.blockSignals(True)
        self.ov_year_sel.clear()
        self.ov_year_sel.addItem("全部", "all")
        if {"2024", "2025", "2026"} & set(years):
            self.ov_year_sel.addItem("2024–2026", "range2024")
        for y in years:
            self.ov_year_sel.addItem(y, y)
        target = next((i for i in range(self.ov_year_sel.count())
                       if self.ov_year_sel.itemData(i) == "range2024"), 0)
        self.ov_year_sel.setCurrentIndex(target)
        self.ov_year_sel.blockSignals(False)
        self._ov_populate_events()

    def _ov_filtered_events(self):
        value = self.ov_year_sel.currentData()
        if value == "range2024":
            return [e for e in self._ov_events if e.year in {"2024", "2025", "2026"}]
        if value and value != "all":
            return [e for e in self._ov_events if e.year == value]
        return list(self._ov_events)

    def _ov_populate_events(self):
        if not self._ov_events_loaded:
            return
        prev = self._ov_current_event()
        prev_key = prev.key if prev else ""
        events = self._ov_filtered_events()
        self._ov_populating = True
        self.ov_event_sel.blockSignals(True)
        self.ov_event_sel.clear()
        self._ov_event_map = {}
        for ev in events:
            display = ev.display
            self.ov_event_sel.addItem(display, ev.key)
            self._ov_event_map[ev.key] = ev
            idx = self.ov_event_sel.count() - 1
            detail = "｜".join(x for x in (ev.city, ev.kind, ev.status) if x)
            self.ov_event_sel.setItemData(
                idx, f"{display}\n{detail}" if detail else display, Qt.ToolTipRole)
        self.ov_event_sel.blockSignals(False)
        self._ov_populating = False
        texts = [self.ov_event_sel.itemText(i) for i in range(self.ov_event_sel.count())]
        comp = QCompleter(texts, self.ov_event_sel)
        comp.setCaseSensitivity(Qt.CaseInsensitive)
        comp.setFilterMode(Qt.MatchContains)
        comp.setCompletionMode(QCompleter.PopupCompletion)
        comp.activated[str].connect(self._ov_on_completer_activated)
        self.ov_event_sel.setCompleter(comp)
        idx = next((i for i in range(self.ov_event_sel.count())
                    if self.ov_event_sel.itemData(i) == prev_key), 0)
        self.ov_search_btn.setEnabled(bool(events))
        self.ov_event_sel.blockSignals(True)
        if events:
            self.ov_event_sel.setCurrentIndex(idx)
        self.ov_event_sel.blockSignals(False)
        if not events:
            self._ov_set_hint("当前年份没有线下活动，可切换年份")
        self._ov_event_changed()

    def _ov_current_event(self):
        idx = self.ov_event_sel.currentIndex()
        if idx >= 0:
            key = self.ov_event_sel.itemData(idx)
            ev = self._ov_event_map.get(key)
            if ev is not None:
                return ev
        return self._ov_resolve_typed_event(silent=True)

    def _ov_resolve_typed_event(self, silent: bool = False):
        text = self.ov_event_sel.currentText().strip()
        if not text:
            return None
        target = next((i for i in range(self.ov_event_sel.count())
                       if self.ov_event_sel.itemText(i) == text), None)
        if target is None:
            target = next((i for i in range(self.ov_event_sel.count())
                           if text in self.ov_event_sel.itemText(i)), None)
        if target is not None:
            self.ov_event_sel.blockSignals(True)
            self.ov_event_sel.setCurrentIndex(target)
            self.ov_event_sel.blockSignals(False)
            ev = self._ov_event_map.get(self.ov_event_sel.itemData(target))
            if not silent:
                self._ov_event_changed()
            return ev
        if not silent:
            self.app.toast("没有找到匹配的线下活动", "warning")
        return None

    def _ov_on_completer_activated(self, text: str):
        for i in range(self.ov_event_sel.count()):
            if self.ov_event_sel.itemText(i) == text:
                self.ov_event_sel.setCurrentIndex(i)
                return
        self._ov_resolve_typed_event()

    def _ov_event_changed(self):
        if self._ov_populating or self._ov_searching:
            return
        ev = self._ov_current_event()
        if ev is None:
            return
        detail = "｜".join(x for x in (ev.city, ev.kind, ev.status) if x)
        self.ov_summary_lbl.setText(f"{ev.display}｜{detail}" if detail else ev.display)
        self._ov_rows.clear()
        self.ov_table.setRowCount(0)
        self.ov_export_btn.setEnabled(False)
        self.ov_status_lbl.setText("未开始")
        self._ov_set_hint("点「搜索」开始检索现场视频")

    def _ov_set_hint(self, text: str):
        self.ov_hint.setText(self._ov_clean_text(text))
        self.ov_stack.setCurrentIndex(0)

    def _ov_platforms(self):
        text = self.ov_platform_sel.currentText()
        if text == "B站":
            return ("bilibili",)
        if text.startswith("抖音"):
            return ("douyin_archive",)
        return ("bilibili", "douyin_archive")

    def _ov_set_running(self, running: bool):
        self._ov_searching = running
        for w in (self.ov_year_sel, self.ov_event_sel,
                  self.ov_platform_sel, self.ov_search_btn, self.ov_refresh_btn):
            w.setEnabled(not running)
        self.ov_stop_btn.setEnabled(running)
        self.ov_export_btn.setEnabled(bool(self._ov_rows) and not running)

    def _ov_start_search(self):
        if self._ov_searching:
            return
        ev = self._ov_current_event()
        if ev is None:
            self.app.toast("请先选择一个线下活动", "warning")
            return
        if ev.status in {"已延期", "已取消"}:
            self.app.toast(f"该活动{ev.status}，没有现场视频", "info")
            return
        self._ov_rows.clear()
        self.ov_table.setRowCount(0)
        self.ov_export_btn.setEnabled(False)
        self._ov_set_hint("正在搜索，请稍候…")
        self.ov_status_lbl.setText("进行中：准备搜索…")
        self.ov_progress.setRange(0, 0)
        self.ov_progress.setVisible(True)
        self._ov_set_running(True)
        self._ov_cancel = threading.Event()
        platforms = self._ov_platforms()

        def progress_cb(done, total, text):
            common.post_to_main(self._ov_on_progress, done, total, text)

        def work():
            return offline_events.search_event_videos(
                ev, platforms=platforms, progress=progress_cb, cancel=self._ov_cancel)

        def done(outcome, err):
            self.ov_progress.setVisible(False)
            self.ov_progress.setRange(0, 1)
            self._ov_set_running(False)
            if err:
                msg = self._ov_clean_text(err)
                self._ov_set_hint(f"搜索失败：{msg}；可点「搜索」重试")
                self.ov_status_lbl.setText(f"失败：{msg}")
                self.app.toast(f"搜索失败：{msg}", "error")
                return
            results = list(getattr(outcome, "results", []) or [])
            cancelled = bool(getattr(outcome, "cancelled", False))
            errors = [self._ov_clean_text(e) for e in (getattr(outcome, "errors", []) or [])]
            if results:
                self._ov_rows[:] = results
                self._ov_fill_table()
                self.ov_export_btn.setEnabled(True)
            else:
                self._ov_set_hint("没有找到达到阈值的现场视频；可切换平台或稍后重试")
            status = ("已取消" if cancelled else "已完成") + f"：{len(results)} 条"
            if errors:
                status += "；部分请求失败：" + "；".join(errors[:2])
            self.ov_status_lbl.setText(self._ov_clean_text(status))

        run_bg(work, done)

    def _ov_on_progress(self, done: int, total: int, text: str):
        if not self._ov_searching:
            return
        total = max(int(total or 1), 1)
        self.ov_progress.setRange(0, total)
        self.ov_progress.setValue(min(max(int(done or 0), 0), total))
        self.ov_status_lbl.setText(self._ov_clean_text(f"进行中：{text}（{done}/{total}）"))

    def _ov_stop_search(self):
        if self._ov_events_loading:
            self._ov_cancel_event_load()
            self._ov_set_hint("活动清单读取已取消，可点刷新重试")
            self.ov_status_lbl.setText("已取消")
            return
        if self._ov_searching and self._ov_cancel is not None:
            self._ov_cancel.set()
            self.ov_stop_btn.setEnabled(False)
            self.ov_status_lbl.setText("正在停止…")

    def _ov_fill_table(self):
        rows = self._ov_rows
        self.ov_table.setUpdatesEnabled(False)
        self.ov_table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            platform_text = "抖音归档" if r.source == "douyin_archive" else r.platform
            kind_text = ("推荐·" + r.kind) if r.recommended else r.kind
            detail = "；".join(r.reasons)
            if r.note:
                detail = (detail + "；" if detail else "") + r.note
            values = [
                f"{platform_text}｜{kind_text}",
                r.title,
                r.author,
                r.duration_text,
                (r.publish_time or "")[:10],
                detail,
                "打开",
            ]
            for col, text in enumerate(values):
                item = QTableWidgetItem(str(text or ""))
                item.setToolTip(str(text or ""))
                if col == 0:
                    item.setToolTip(f"{r.platform}｜{kind_text}")
                if col == 1:
                    item.setToolTip(f"{r.title}\n{r.url}" if r.url else r.title)
                if col == 3:
                    item.setData(table_sort.SORT_KEY_ROLE, int(r.duration or 0))
                if col == 6:
                    item.setToolTip(r.url)
                self.ov_table.setItem(i, col, item)
        self.ov_table.setUpdatesEnabled(True)
        self._ov_sorter.reapply()
        self.ov_stack.setCurrentIndex(1)
        self._ov_manual_resize = False
        self._ov_fit_title_column()
        QTimer.singleShot(0, self._ov_fit_title_column)

    def _ov_open_row(self, row: int):
        if not (0 <= row < len(self._ov_rows)):
            return
        url = self._ov_rows[row].url
        qurl = QUrl(url)
        if qurl.scheme().lower() not in ("http", "https"):
            self.app.toast("链接格式不支持", "warning")
            return
        if not QDesktopServices.openUrl(qurl):
            self.app.toast("打开链接失败，可右键复制后手动打开", "error")

    def _ov_open_index(self, index):
        self._ov_open_row(index.row())

    def _ov_context_menu(self, pos):
        idx = self.ov_table.indexAt(pos)
        if not idx.isValid():
            return
        row = idx.row()
        if not (0 <= row < len(self._ov_rows)):
            return
        r = self._ov_rows[row]
        menu = QMenu(self)
        menu.addAction("打开链接", lambda: self._ov_open_row(row))
        menu.addAction("复制链接", lambda: QApplication.clipboard().setText(r.url))
        menu.addAction("复制标题", lambda: QApplication.clipboard().setText(r.title))
        menu.exec(self.ov_table.viewport().mapToGlobal(pos))

    def _ov_export(self):
        ev = self._ov_current_event()
        if ev is None or not self._ov_rows:
            self.app.toast("当前没有可导出的结果", "info")
            return
        self.ov_export_btn.setEnabled(False)
        self.ov_status_lbl.setText("正在导出…")
        rows = list(self._ov_rows)

        def work():
            return offline_events.export_results_xlsx(ev, rows)

        def done(path, err):
            self.ov_export_btn.setEnabled(bool(self._ov_rows))
            if err:
                msg = self._ov_clean_text(err)
                self.ov_status_lbl.setText(f"导出失败：{msg}")
                self.app.toast(f"导出失败：{msg}", "error")
                return
            name = Path(path).name
            self.ov_status_lbl.setText(f"已导出 {len(rows)} 条 → {name}")
            self.app.toast(f"已导出 {len(rows)} 条 → {name}", "success")

        run_bg(work, done)

    def _build_collected_tab(self) -> QWidget:
        f = QWidget()
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        toolbar = _asset_toolbar(v)

        # 过滤与操作分两行，在最小窗口下仍给文件夹与关键词留出空间。
        filters = QHBoxLayout()
        filters.setSpacing(8)
        filters.addWidget(_asset_label("文件夹"))
        self.folder_sel = QComboBox()
        self.folder_sel.addItem("已获取数据", "")
        self.folder_sel.setMinimumWidth(110)
        self.folder_sel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.folder_sel.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.folder_sel.setMinimumContentsLength(7)
        self.folder_sel.setToolTip(
            "默认「已获取数据」；按归档分类分组展示 download/ 分类目录，"
            "选中分类目录后按一次导出产物聚合显示")
        self.folder_sel.currentIndexChanged.connect(self._on_folder_changed)
        filters.addWidget(self.folder_sel, 1)
        self.folder_reset_btn = _asset_action(
            "回到默认", self._reset_folder_default,
            tip="快速切回默认资源目录：已获取数据")
        filters.addWidget(self.folder_reset_btn)
        self.plat_sel = QComboBox()
        self.author_sel = QComboBox()
        for combo, name, width in ((self.plat_sel, "全部平台", 112), (self.author_sel, "全部作者", 136)):
            combo.addItem(name, "")
            combo.setAccessibleName(name[2:])
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(5)
            combo.setFixedWidth(width)
            filters.addWidget(combo)
        self.plat_sel.currentIndexChanged.connect(self._on_archive_platform)
        self.author_sel.currentIndexChanged.connect(lambda _: self._refresh_collected(refresh_disk=False))
        self.search_entry = QLineEdit()
        self.search_entry.setPlaceholderText("搜索标题、作者、ID 或文件名")
        self.search_entry.setClearButtonEnabled(True)
        self.search_entry.setMinimumWidth(130)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(self._apply_search)
        self.search_entry.textChanged.connect(self._on_search_key)
        self.search_entry.returnPressed.connect(self._apply_search)
        filters.addWidget(self.search_entry, 2)
        toolbar.addLayout(filters)

        batch_bar = _AssetBatchBar()
        batch_bar.setObjectName("assetBatchBar")
        actions = batch_bar.filters
        self.status_sel = QComboBox()
        self.status_sel.addItems(asset_review.STATUSES)
        self.status_sel.setAccessibleName("整理状态")
        self.status_sel.setToolTip("每条作品只有一个主状态。「待整理」包含缺件、归属存疑和有副本的条目。")
        self.status_sel.setMinimumWidth(126)
        self.status_sel.currentTextChanged.connect(lambda _: self._refresh_collected(refresh_disk=False))
        actions.addWidget(self.status_sel)
        self.type_sel = QComboBox()
        self.type_sel.setAccessibleName("资源类型")
        self.type_sel.addItems(asset_review.WORK_TYPES)
        self.type_sel.setMinimumWidth(106)
        self.type_sel.currentIndexChanged.connect(lambda _: self._refresh_collected(refresh_disk=False))
        actions.addWidget(self.type_sel)
        self._time_desc = True
        self.sort_btn = _asset_action(
            "时间倒序", self._toggle_time_sort,
            tip="当前按发布时间从新到旧，点击切换为从旧到新")
        actions.addWidget(self.sort_btn)
        self.archive_refresh_btn = _asset_action("刷新", self._refresh_collected, tip="选择刷新最新、刷新变动或整库重建")
        self.archive_refresh_btn.clicked.disconnect()
        refresh_menu = QMenu(self.archive_refresh_btn)
        recent_action = refresh_menu.addAction(
            "刷新最新（24小时内）", lambda: self._refresh_collected(keep_page=True, recent=True))
        recent_action.setToolTip("先比较库内外最新文件时间，只拉入近24小时的新候选及关联内容，不按作品发布时间筛选")
        refresh_action = refresh_menu.addAction("刷新变动", lambda: self._refresh_collected(keep_page=True))
        refresh_action.setToolTip("核对全库文件戳，补查新增、修改、改名和删除，只重算有变化的作品")
        rebuild_action = refresh_menu.addAction("整库重建", lambda: self._refresh_collected(rebuild=True))
        rebuild_action.setToolTip("重新扫描全部记录和媒体，重建归档关系，耗时最长")
        separator = refresh_menu.addSeparator()
        directory_action = refresh_menu.addAction("更新目录…", self._update_archive_directory)
        self._archive_refresh_actions = refresh_action, recent_action, rebuild_action, separator, directory_action
        self.archive_refresh_btn.setMenu(refresh_menu)
        actions.addWidget(self.archive_refresh_btn)
        self.image_search_btn = _asset_action(
            "图识别", self._open_image_search, tip="在已获取数据中查找最接近的图片与作品")
        actions.addWidget(self.image_search_btn)
        actions.addStretch(1)
        actions = batch_bar.actions
        actions.addStretch(1)
        self.select_all_cb = QCheckBox("全选")
        self.select_all_cb.stateChanged.connect(self._toggle_select_all)
        actions.addWidget(self.select_all_cb)
        self.archive_thread_label = _asset_label("线程")
        actions.addWidget(self.archive_thread_label)
        self.batch_thread_sel = QComboBox()
        self.batch_thread_sel.addItems(common.THREAD_OPTIONS)
        self.batch_thread_sel.setCurrentText(str(common.CURRENT_THREADS))
        self.batch_thread_sel.setFixedWidth(64)
        self.batch_thread_sel.setToolTip("批量下载同时进行的条目数")
        actions.addWidget(self.batch_thread_sel)
        self.batch_check_btn = _asset_action(
            "核验选中", lambda: self._batch_tcdoc_checked(check_only=True),
            tip="只读核对官方动态表，查看勾选作品是否已上传")
        self.batch_upload_btn = _asset_action(
            "上传选中", self._batch_tcdoc_checked,
            tip="核验当前筛选下的勾选作品，确认后只新增尚未上传的作品")
        self.batch_cover_btn = _asset_action(
            "补封面", self._batch_cover_checked,
            tip="为勾选作品对应的本地视频补缺失的同名封面（沿用封面制作页当前样式）")
        self.batch_dl_btn = _asset_action("下载所选", self._batch_download_checked, primary=True)
        for button in (self.batch_check_btn, self.batch_upload_btn,
                       self.batch_cover_btn, self.batch_dl_btn):
            actions.addWidget(button)
        self._archive_batch_bar = batch_bar
        toolbar.addWidget(batch_bar)
        summary = QHBoxLayout()
        summary.setSpacing(8)
        self.archive_summary = _asset_label("正在核对归档…", "assetViewSummary", elide=True)
        summary.addWidget(self.archive_summary, 1)
        self.index_stage = _asset_label("", "assetViewSummary")
        self.index_progress = QProgressBar()
        self.index_progress.setTextVisible(False)
        self.index_progress.setFixedHeight(10)
        self.index_progress.setMinimumWidth(54)
        self.index_cancel_btn = _asset_action("取消", self._cancel_index, tip="停止本轮核对，保留上次完整结果")
        for control in (self.index_stage, self.index_progress, self.index_cancel_btn):
            control.hide()
            summary.addWidget(control, int(control is self.index_progress))
        self._index_timer = QTimer(self)
        self._index_timer.setInterval(80)
        self._index_timer.timeout.connect(self._show_index_progress)
        self.review_btn = _asset_action("待整理", self._toggle_review, tip="在当前平台、作者、类型和搜索结果中查看待整理项")
        summary.addWidget(self.review_btn)
        self.reset_filters_btn = _asset_action("清空筛选", self._clear_archive_filters)
        summary.addWidget(self.reset_filters_btn)
        toolbar.addLayout(summary)

        self.collected_scroll, _, self.collected_layout = self._make_scroll()
        self.collected_scroll.viewport().installEventFilter(self)
        self._grid_resize_timer = QTimer(self)
        self._grid_resize_timer.setSingleShot(True)
        self._grid_resize_timer.setInterval(120)
        self._grid_resize_timer.timeout.connect(self._relayout_files_grid)
        self._grid_layout_key = None
        v.addWidget(self.collected_scroll, 1)
        self._set_archive_mode(False)
        return f

    def _toggle_time_sort(self):
        """时间排序只有正序 / 倒序两态，直接用单按钮切换。"""
        self._time_desc = not self._time_desc
        self.sort_btn.setText("时间倒序" if self._time_desc else "时间正序")
        self.sort_btn.setToolTip(
            "当前按发布时间从新到旧，点击切换为从旧到新"
            if self._time_desc else
            "当前按发布时间从旧到新，点击切换为从新到旧")
        self._refresh_collected(refresh_disk=False)

    def _on_search_key(self):
        """搜索框输入防抖：300ms 内无新输入才触发过滤。"""
        self._search_timer.start()

    def _apply_search(self):
        self._search_timer.stop()
        text = self.search_entry.text().strip()
        if text == self._search_var:
            return
        self._search_var = text
        self._refresh_collected(refresh_disk=False)

    def _open_image_search(self):
        """以图搜图弹窗：复用当前已获取资源清单，为空时在后台重新读取。"""
        from gui_qt.pages.asset_image_search import ImageSearchDialog
        entries = list(getattr(self, "_disk_items", []) or [])
        provider = None if entries else self._load_disk_items
        dialog = ImageSearchDialog(self, entries=entries, entries_provider=provider,
                                   open_detail=self._show_detail, owner=self)
        dialog.exec()

    _MEDIA_EXTS = asset_archive.MEDIA_EXTENSIONS
    _IMG_EXTS = asset_archive.IMAGE_EXTENSIONS
    # 目录聚合视图的「一篇/一条」文档扩展名（公众号导出产物）
    _ARTICLE_DOC_EXTS = {".md", ".html", ".htm", ".docx", ".doc", ".pdf"}
    _RENDER_DOC_EXTS = {".md", ".html", ".htm", ".docx"}
    _TEXT_PREVIEW_EXTS = {".txt", ".csv", ".json", ".log", ".srt", ".ass", ".xml"}

    # 目录聚合规则与实现见 toolbox.asset_groups（L3），页面只调用服务。

    def _load_disk_items(self, download_root=None, *, progress=None) -> list:
        """扫描采集记录和媒体，按平台及作品归属组装清单。

        性能：json 解析结果按 (路径, mtime, size) 缓存在 config/asset_index.db
        （toolbox.asset_index），未改动直接命中缓存、只有新增/改动才重新解析；
        「预期图片数」等派生字段随缓存一起走，不再二次读 *_raw.json。
        """
        from toolbox.asset_query import AssetQueryService
        from toolbox.config_manager import export_category_path, get_export_dir_readonly
        download_root = Path(get_export_dir_readonly() if download_root is None else download_root)
        video_dir = export_category_path("video_data", download_root)

        # 只扫已获取数据和 B站资源的实际旧 / 新叶分类，不扫整个品类父目录。
        # 购物、票务等无关媒体仍不进入采集条目；读取不创建缺失分类。
        report = progress or (lambda *_: None)
        report("扫描媒体")
        media_map = AssetQueryService().collected_media_groups(
            download_root, self._MEDIA_EXTS, self._IMG_EXTS,
            on_progress=lambda n: report("扫描媒体", n))

        # 2. 扫 json（根目录旧平铺 + 所有平台一级子目录，新旧目录名均兼容）
        report("查找采集文件")
        files = self._list_json_files(video_dir, on_progress=lambda n: report("查找采集文件", n))
        json_paths = sorted((p for p in files
                              if not os.path.basename(p).startswith(".")
                              and not _json_stem(p).endswith("_raw")
                              and not comment_source_stem(_json_stem(p))),
                            key=os.path.basename, reverse=True)

        report("读取本地索引")
        cache = asset_index.fetch_all()
        results, fresh = self._load_entries(json_paths, files, cache=cache, progress=report)
        report("更新记录索引")
        if fresh:
            asset_index.upsert_many(fresh)
        asset_index.prune(json_paths, cached=cache)

        report("核对作品归属")
        results = asset_archive.dedupe_entries(results)
        asset_archive.match_media(results, media_map, on_progress=lambda n, total: report("匹配媒体目录", n, total))
        attach_unmatched_videos(results, media_map, video_dir, on_progress=report)

        # 没有可靠归属的文件保留独立入口，不能静默消失或分给多位作者。
        results.extend(asset_archive.unassigned_entry(files) for files in media_map.values() if files)
        # 3.1 来源文件夹（相对 已获取数据/ 的目录）：主归属取 json 所在目录，
        # json 缺失时回退媒体目录；仅用于行内 标注（筛选走「平台」下拉与分类目录）
        for index, entry in enumerate(results):
            if index % 128 == 0:
                report("整理作品", index, len(results))
            primary = self._rel_src_dir(
                entry.get("file_path"), video_dir, download_root)
            if not primary:
                for m in entry.get("media_files") or []:
                    d = self._rel_src_dir(m.get("path"), video_dir, download_root)
                    if d:
                        primary = d
                        break
            entry["src_dir"] = primary

        return asset_review.date_order(results, True)

    @staticmethod
    def _rel_src_dir(path, *bases):
        """文件路径 → 相对基准目录（已获取数据/ 优先，其次 download/）的父目录。

        返回 posix 风格相对路径（"" 表示就在基准目录根下），取不到返回 ""。
        已获取数据/ 内的 {平台}_文件、{平台}_媒体/作者 会原样保留；B站资源包
        位于 download/B站资源/类别/包/，回落到 download/ 基准得到
        「B站资源/类别/包」。

        用纯字符串前缀判断代替 os.path.relpath：列表每次刷新要为 6600+ 条目
        及其全部媒体文件算一遍（上万次调用），relpath 的 abspath/normcase
        开销实测能把刷新拖慢 10%+。
        """
        if not path:
            return ""
        low = path.lower()
        for base in bases:
            b = str(base).rstrip("\\/")
            if not b:
                continue
            if low == b.lower():
                return ""
            bl = b.lower()
            if low.startswith(bl + os.sep) or low.startswith(bl + "/"):
                rel = path[len(b) + 1:]
                d = os.path.dirname(rel)
                return "" if d in ("", ".") else d.replace(os.sep, "/").replace("\\", "/")
        return ""

    def _add_folder_group_header(self, sel, text):
        """插入不可选中的分组标题行：加粗 + 次级字色，键盘导航自动跳过。"""
        sel.addItem(text, f"{_FOLDER_GROUP_PREFIX}{text}")
        idx = sel.count() - 1
        model = sel.model()
        item = model.item(idx) if hasattr(model, "item") else None
        if item is None:
            return
        item.setEnabled(False)
        item.setSelectable(False)
        font = QFont(sel.font())
        font.setBold(True)
        item.setData(font, Qt.FontRole)
        item.setData(QBrush(QColor(theme.color("muted"))), Qt.ForegroundRole)

    def _refresh_folder_group_style(self):
        """主题切换后刷新分组标题字色；不重建选项、不改选中项。"""
        sel = getattr(self, "folder_sel", None)
        if sel is None:
            return
        model = sel.model()
        if not hasattr(model, "item"):
            return
        brush = QBrush(QColor(theme.color("muted")))
        for i in range(sel.count()):
            if str(sel.itemData(i) or "").startswith(_FOLDER_GROUP_PREFIX):
                item = model.item(i)
                if item is not None:
                    item.setData(brush, Qt.ForegroundRole)

    def _rebuild_folder_options(self, items, cur=None) -> str:
        """重建「文件夹」下拉：默认「已获取数据」+ 按归档分类分组的目录。

        同前缀目录归到同一分类组（图片 / 媒体 / 直播 …），组标题为不可选行，
        子目录缩进显示；无前缀独立目录归入「独立目录」。选中值仍是完整分类
        目录名，选中后走聚合条目视图；「已获取数据」不再展开子级，平台/作者
        维度已有独立的「平台」下拉。
        """
        from toolbox.asset_query import AssetQueryService
        sel = self.folder_sel
        if cur is None:
            cur = sel.currentData() or ""
        sel.blockSignals(True)
        sel.clear()
        sel.addItem("已获取数据", "")
        try:
            folders = AssetQueryService().folder_names()
        except Exception:
            folders = []
        grouped, standalone = {}, []
        for name in folders:
            if name == "已获取数据":
                continue
            group, sep, leaf = name.partition("/")
            if sep and leaf:
                grouped.setdefault(group, []).append((name, leaf))
            else:
                standalone.append(name)
        ordered = [g for g in _FOLDER_GROUP_ORDER if g in grouped]
        ordered += sorted((g for g in grouped if g not in _FOLDER_GROUP_ORDER),
                          key=str.lower)
        sections = []
        for group in ordered:
            children = sorted(grouped[group], key=lambda pair: pair[0].lower())
            sections.append((group, [
                (f"{_FOLDER_INDENT}{leaf}", f"dir:{name}", f"download/{name}")
                for name, leaf in children]))
        if standalone:
            standalone.sort(key=lambda name: (
                _FOLDER_STANDALONE_ORDER.index(name)
                if name in _FOLDER_STANDALONE_ORDER else len(_FOLDER_STANDALONE_ORDER),
                name.lower()))
            sections.append(("独立目录", [
                (f"{_FOLDER_INDENT}{name}", f"dir:{name}", f"download/{name}")
                for name in standalone]))
        for title, entries in sections:
            if not entries:
                continue
            self._add_folder_group_header(sel, title)
            for text, data, tip in entries:
                sel.addItem(text, data)
                sel.setItemData(sel.count() - 1, tip, Qt.ToolTipRole)
        idx = 0
        if cur:
            for i in range(sel.count()):
                if sel.itemData(i) == cur:
                    idx = i
                    break
        sel.setCurrentIndex(idx)
        sel.blockSignals(False)
        return sel.currentData() or ""

    def _reset_folder_default(self):
        """快速回到默认资源目录（已获取数据）。"""
        if (self.folder_sel.currentData() or "") == "":
            return
        self.folder_sel.setCurrentIndex(0)

    def _on_folder_changed(self, _idx=0):
        """记住各目录自己的搜索与类型，不让已隐藏的筛选条件影响新目录。"""
        previous = getattr(self, "_archive_directory", "")
        self._archive_scope_filters[previous] = self.search_entry.text(), self.type_sel.currentText()
        current = self._archive_directory = self.folder_sel.currentData() or ""
        files = bool(current)
        self._search_timer.stop()
        text, kind = self._archive_scope_filters.get(current, ("", "全部类型"))
        self.search_entry.blockSignals(True)
        self.search_entry.setText(text)
        self._search_var = text.strip()
        self.search_entry.setPlaceholderText("搜索名称、文件名或路径" if files else "搜索标题、作者、ID 或文件名")
        self.search_entry.blockSignals(False)
        self.type_sel.blockSignals(True)
        self.type_sel.clear()
        self.type_sel.addItems(list(asset_review.FILE_TYPES) if files else asset_review.WORK_TYPES)
        self.type_sel.setCurrentText(kind)
        self.type_sel.blockSignals(False)
        self._checked_keys.clear()
        self._set_archive_mode(files)
        self._refresh_collected(refresh_disk=False)

    def _set_archive_mode(self, files):
        refresh, *entry_actions = self._archive_refresh_actions
        refresh.setText("刷新当前目录" if files else "刷新变动")
        for action in entry_actions:
            action.setVisible(not files)
        for control in (self.plat_sel, self.author_sel, self.status_sel, self.image_search_btn,
                        self.review_btn, self.select_all_cb, self.archive_thread_label, self.batch_thread_sel,
                        self.batch_dl_btn, self.batch_cover_btn, self.batch_check_btn, self.batch_upload_btn):
            control.setVisible(not files)
        self.folder_reset_btn.setVisible(files)
        self._archive_batch_bar.reflow()

    @staticmethod
    def _set_archive_options(combo, label, options, *, keep_missing=True):
        current = combo.currentData()
        selected = combo.currentText()
        blocked = combo.blockSignals(True)
        combo.clear()
        combo.addItem(label, "")
        for key, text in options:
            combo.addItem(text, key)
        if keep_missing and current and combo.findData(current) < 0:
            # 最后一条移除后保留筛选空态，不能悄悄扩大到其它平台或作者。
            combo.addItem(selected, current)
        combo.setCurrentIndex(max(0, combo.findData(current)))
        combo.blockSignals(blocked)

    def _on_archive_platform(self, *_):
        self._rebuild_archive_authors(keep_missing=False)
        self._refresh_collected(refresh_disk=False)

    def _rebuild_archive_authors(self, *, keep_missing=True):
        platform = self.plat_sel.currentData()
        authors = {it.get("author") or "" for it in self._disk_items
                   if not platform or it.get("platform") == platform}
        self._set_archive_options(self.author_sel, "全部作者",
                                  [(a, a) for a in sorted(authors, key=str.casefold) if a],
                                  keep_missing=keep_missing)

    def _toggle_review(self):
        self.status_sel.setCurrentText("全部状态" if self.status_sel.currentText() == "待整理" else "待整理")

    def _clear_archive_filters(self):
        self._search_timer.stop()
        blocked = self.search_entry.blockSignals(True)
        self.search_entry.clear()
        self.search_entry.blockSignals(blocked)
        self._search_var = ""
        controls = ((self.type_sel,) if self._view_mode == "files"
                    else (self.plat_sel, self.author_sel, self.type_sel, self.status_sel))
        for combo in controls:
            combo.blockSignals(True)
            combo.setCurrentIndex(0)
            combo.blockSignals(False)
        if self._view_mode == "entries":
            self._rebuild_archive_authors()
        self._refresh_collected(refresh_disk=False)

    @staticmethod
    def _split_folder_value(val):
        """「文件夹」下拉值 → (下载目录名, 已获取数据内目录, 自定义根, 分类提示)。"""
        val = val or ""
        if val.startswith("dir:"):
            return val[4:], "", "", ""
        if val.startswith("sub:"):
            return "", val[4:], "", ""
        if val.startswith("path:"):
            cat, _, root = val[5:].partition("|")
            return "", "", root, cat
        return "", "", "", ""

    def _load_dir_groups(self, root, limit_files: int = 0, cat: str = "", *, on_progress=None) -> tuple[list, bool]:
        """目录分组聚合委托 toolbox.asset_groups，页面再补展示所需的商品/票务摘要。"""
        from toolbox.asset_groups import load_dir_groups
        groups, truncated = load_dir_groups(
            root, limit_files=limit_files, cat=cat, on_progress=on_progress)
        self._attach_group_meta(groups, cat)
        return groups, truncated

    @staticmethod
    def _group_meta_source(g, kind):
        files = g.get("files") or []
        if kind == "ticket":
            names = ("event.json",)
        else:
            names = ("item.json", "小店信息.json")
        candidates = []
        for f in files:
            name = f.get("name") or ""
            if name in names or (kind == "product" and name.startswith("商品信息_") and name.endswith(".json")):
                path = f.get("path") or ""
                if path and not any(part.startswith(".") or part == "_backups"
                                    for part in Path(path).parts):
                    candidates.append((f.get("rel_dir") or "", path))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: (0 if "资料" in pair[0] else 1, pair[1]))
        return candidates[0][1]

    def _attach_group_meta(self, groups, cat: str) -> None:
        """给商品/票务/音乐/项目聚合条目补摘要字段，供卡片与详情页直接展示。"""
        _, _, kind = _folder_profile(cat)
        if kind == "music":
            for g in groups:
                try:
                    self._attach_music_meta(g)
                except Exception:
                    continue
            return
        if kind == "site":
            for g in groups:
                try:
                    self._attach_site_meta(g)
                except Exception:
                    continue
            # 虚拟环境不是项目源码：排到项目之后，避免第一眼全是 .venv。
            groups.sort(key=lambda g: 1 if g.get("site_is_venv") else 0)
            return
        if kind not in ("product", "ticket"):
            return
        for g in groups:
            try:
                path = self._group_meta_source(g, kind)
                if not path:
                    continue
                raw = _read_json_snapshot(path, max_bytes=512 * 1024)
                if not raw:
                    continue
                data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                if kind == "ticket":
                    fields = []
                    for key in ("平台", "时间", "城市", "场馆", "票价", "状态", "地址"):
                        value = str(data.get(key) or "").strip()
                        if value:
                            fields.append((key, value))
                    desc = data.get("演出介绍") or data.get("副标题") or ""
                    g["detail_fields"] = fields[:8]
                    g["summary"] = [str(v) for _, v in fields[:3]]
                    if not g.get("date"):
                        day = re.search(r"(20\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})",
                                        str(data.get("时间") or ""))
                        if day:
                            g["date"] = f"{day.group(1)}{int(day.group(2)):02d}{int(day.group(3)):02d}"
                    if isinstance(desc, str) and desc.strip():
                        g["description"] = desc.strip()[:1200]
                else:
                    title = str(data.get("标题") or data.get("title") or "").strip()
                    price = data.get("价格") or data.get("price") or data.get("price_text") or ""
                    if isinstance(price, (int, float)) and not isinstance(price, bool):
                        price = f"{price:g}"
                    price = str(price or "").strip()
                    if price and not price.startswith("¥"):
                        price = "¥" + price
                    shop = str(data.get("店铺") or data.get("seller") or data.get("shop_name")
                               or data.get("shop") or "").strip()
                    status = str(data.get("状态") or data.get("status") or "").strip()
                    sales = data.get("销量") or data.get("sales") or ""
                    if isinstance(sales, dict):
                        sales = sales.get("text") or sales.get("value") or ""
                    fields = []
                    if price:
                        fields.append(("价格", price))
                    if shop:
                        fields.append(("店铺/卖家", shop))
                    if status:
                        fields.append(("状态", status))
                    if sales not in (None, "", []):
                        fields.append(("销量", str(sales)))
                    g["detail_fields"] = fields[:8]
                    g["summary"] = [val for _, val in fields[:3]]
                    if title:
                        g["meta_title"] = title
                    if not g.get("date"):
                        fetched = str(data.get("获取时间") or data.get("saved_at") or "")
                        day = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", fetched)
                        if day:
                            g["date"] = f"{day.group(1)}{int(day.group(2)):02d}{int(day.group(3)):02d}"
                    desc = (data.get("描述") or data.get("description")
                            or data.get("商品描述") or "")
                    if isinstance(desc, list):
                        desc = " ".join(str(v) for v in desc[:20] if isinstance(v, (str, int, float)))
                    if isinstance(desc, str) and desc.strip():
                        g["description"] = desc.strip()[:1200]
            except Exception:
                continue

    def _attach_music_meta(self, g) -> None:
        files = g.get("files") or []
        if self._music_song_meta(g, files):
            return
        self._music_playlist_meta(g, files)

    @staticmethod
    def _music_song_meta(g, files) -> bool:
        """歌曲信息目录：解析 all_platforms_summary.json 生成歌曲摘要与结构化歌曲表。"""
        summary_path = ""
        for f in files:
            if (f.get("name") or "") != "all_platforms_summary.json":
                continue
            path = f.get("path") or ""
            rel_dir = (f.get("rel_dir") or "").replace("\\", "/")
            if not path:
                continue
            if "translated" in rel_dir or not summary_path:
                summary_path = path
        if not summary_path:
            return False
        data = _read_json_snapshot(summary_path, max_bytes=4_000_000)
        if not isinstance(data, dict):
            return False
        songs_raw = data.get("所有歌曲") if isinstance(data.get("所有歌曲"), list) else []
        stats = data.get("各平台统计") if isinstance(data.get("各平台统计"), dict) else {}

        def _count(raw):
            try:
                return int(raw)
            except (TypeError, ValueError):
                return 0

        songs = []
        singers = []
        lyric_count = 0
        for raw in songs_raw[:300]:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("歌曲名") or raw.get("完整标题") or "").strip()
            if not name:
                continue
            has_lyrics = bool(str(raw.get("歌词") or "").strip())
            if has_lyrics:
                lyric_count += 1
            singer = str(raw.get("歌手") or "").strip()
            if singer and singer not in singers:
                singers.append(singer)
            songs.append({
                "name": name,
                "singer": singer,
                "platform": str(raw.get("平台") or "").strip() or "-",
                "duration": _fmt_music_duration(raw.get("时长(秒)")),
                "album": str(raw.get("专辑名") or "").strip() or "-",
                "has_lyrics": has_lyrics,
                "url": str(raw.get("URL链接") or "").strip(),
            })
        total_songs = max(_count(data.get("总歌曲数")), len(songs))
        if total_songs <= 0 and songs:
            total_songs = len(songs)
        platform_text = " · ".join(
            f"{name} {_count(value)}"
            for name, value in sorted(stats.items(),
                                      key=lambda kv: (-_count(kv[1]), str(kv[0]))))
        captured = str(data.get("采集时间") or "").strip()
        if captured and not g.get("date"):
            day = captured[:10].replace("-", "")
            if len(day) == 8 and day.isdigit():
                g["date"] = day
        g["counts_text"] = (f"歌曲 {total_songs} 首"
                            + (f" · 平台 {len(stats)} 个" if stats else ""))
        summary_lines = []
        if singers:
            summary_lines.append(f"{' / '.join(singers[:2])} · {total_songs} 首")
        if platform_text:
            summary_lines.append(platform_text)
        g["summary"] = summary_lines[:2]
        fields = []
        if captured:
            fields.append(("采集时间", captured))
        fields.append(("歌曲条目", f"{total_songs} 首"))
        if platform_text:
            fields.append(("平台分布", platform_text))
        if songs:
            fields.append(("歌词覆盖", f"{lyric_count} / {len(songs)} 首"))
        g["detail_fields"] = fields[:8]
        if songs:
            g["songs"] = songs
            g["song_total"] = total_songs
        return True

    @staticmethod
    def _music_playlist_meta(g, files) -> bool:
        """歌曲合集目录：汇总最新歌单预览与执行结果，不再展示原始 JSON。"""
        def _latest(prefix):
            candidates = []
            for f in files:
                name = f.get("name") or ""
                path = f.get("path") or ""
                if name.startswith(prefix) and name.endswith(".json") and path:
                    candidates.append((name, path))
            candidates.sort(key=lambda pair: pair[0])
            return candidates[-1] if candidates else None

        preview = _latest("preview_")
        result = _latest("result_")
        if not preview and not result:
            return False
        plans = []
        source = ""
        created = ""
        if preview:
            data = _read_json_snapshot(preview[1], max_bytes=4_000_000)
            if isinstance(data, dict):
                created = str(data.get("created_at") or "").strip()
                source = str(data.get("source") or "").strip()
                for plan in (data.get("plans") or [])[:50]:
                    if not isinstance(plan, dict):
                        continue
                    counts = plan.get("counts") if isinstance(plan.get("counts"), dict) else {}

                    def _count(key, bucket=counts):
                        try:
                            return int(bucket.get(key) or 0)
                        except (TypeError, ValueError):
                            return 0

                    plans.append({
                        "platform": str(plan.get("platform_name") or plan.get("platform")
                                        or "").strip() or "-",
                        "matched": _count("matched"),
                        "uncertain": _count("uncertain"),
                        "missing": _count("missing"),
                        "duplicate": _count("duplicate"),
                        "playlist_name": str(plan.get("playlist_name") or "").strip(),
                    })
        result_created = ""
        result_source = ""
        result_fields = []
        result_summary = ""
        if result:
            rdata = _read_json_snapshot(result[1], max_bytes=4_000_000)
            if isinstance(rdata, dict):
                result_created = str(rdata.get("created_at") or "").strip()
                result_source = str(rdata.get("source") or "").strip()
                source = source or result_source
                total_added = total_skipped = total_failed = 0
                per_platform = []
                for item in (rdata.get("results") or [])[:50]:
                    if not isinstance(item, dict):
                        continue
                    added = len(item.get("added") or [])
                    skipped = len(item.get("skipped") or [])
                    failed = len(item.get("failed") or [])
                    total_added += added
                    total_skipped += skipped
                    total_failed += failed
                    platform_name = str(item.get("platform_name") or item.get("platform")
                                        or "").strip() or "-"
                    line = f"{platform_name} +{added}"
                    if skipped:
                        line += f" 跳过 {skipped}"
                    if failed:
                        line += f" 失败 {failed}"
                    per_platform.append(line)
                result_summary = (f"新增 {total_added} · 跳过 {total_skipped} · 失败 {total_failed}")
                if result_created:
                    result_summary = f"{result_created[:16]} · " + result_summary
                if per_platform:
                    result_fields.append(("最近执行", " · ".join(per_platform[:4])))
                writeback = rdata.get("writeback") if isinstance(rdata.get("writeback"), dict) else {}
                if writeback.get("ok") is True:
                    event = str(writeback.get("event") or "").strip()
                    result_fields.append(("回填结果", f"已回填 {event}".strip()))
        if plans:
            total_matched = sum(p["matched"] for p in plans)
            total_uncertain = sum(p["uncertain"] for p in plans)
            total_missing = sum(p["missing"] for p in plans)
            total_duplicate = sum(p["duplicate"] for p in plans)
            g["plans"] = plans
            g["counts_text"] = f"歌单方案 {len(plans)} 个 · 匹配 {total_matched} 首"
            if not g.get("date") and created:
                day = created[:10].replace("-", "")
                if len(day) == 8 and day.isdigit():
                    g["date"] = day
            fields = []
            if created:
                fields.append(("最近预览", created))
            if source:
                fields.append(("来源", source))
            fields.append(("方案统计",
                           f"匹配 {total_matched} · 待确认 {total_uncertain} · "
                           f"缺失 {total_missing} · 重复 {total_duplicate}"))
            if result_summary:
                fields.append(("执行统计", result_summary))
            fields.extend(result_fields)
            g["detail_fields"] = fields[:8]
            summary_lines = []
            if source:
                summary_lines.append(source if len(source) <= 48 else source[:47] + "…")
            if created:
                summary_lines.append(f"最近生成 {created[:16]}")
            g["summary"] = summary_lines
            return True
        if result_summary:
            g["counts_text"] = "歌单任务记录"
            if not g.get("date") and result_created:
                day = result_created[:10].replace("-", "")
                if len(day) == 8 and day.isdigit():
                    g["date"] = day
            fields = []
            if source:
                fields.append(("来源", source))
            fields.append(("最近执行", result_summary))
            fields.extend(result_fields)
            g["detail_fields"] = fields[:8]
            g["summary"] = [source[:48] if source else result_summary]
            return True
        return False

    @staticmethod
    def _attach_site_meta(g) -> None:
        """本地资料站：区分 Python 虚拟环境与真实项目，提炼 README 摘要与文件构成。"""
        files = g.get("files") or []
        root_dir = g.get("root_dir") or ""
        top_names = {f.get("name") or "" for f in files
                     if root_dir and os.path.dirname(f.get("path") or "") == root_dir}
        total = len(files)
        if "pyvenv.cfg" in top_names:
            g["site_is_venv"] = True
            g["counts_text"] = f"Python 虚拟环境 · {total:,} 个文件"
            g["summary"] = ["不是项目源码，由虚拟环境工具生成，可重建"]
            g["detail_fields"] = [
                ("类型", "Python 虚拟环境（不是项目源码）"),
                ("文件数", f"{total:,} 个"),
                ("说明", "由虚拟环境工具生成，用于隔离依赖；可忽略或删除后重建，不属于项目源码"),
            ]
            return
        readme_path = ""
        for f in files:
            if root_dir and os.path.dirname(f.get("path") or "") != root_dir:
                continue
            if (f.get("name") or "").lower() in ("readme.md", "readme.txt", "readme"):
                readme_path = f.get("path") or ""
                break
        heading, readme_desc = ("", "")
        if readme_path:
            heading, readme_desc = _site_readme_summary(_read_text_snapshot(readme_path))
        req_text = ""
        if "requirements.txt" in top_names:
            for f in files:
                if ((f.get("name") or "") == "requirements.txt"
                        and os.path.dirname(f.get("path") or "") == root_dir):
                    req_text = _read_text_snapshot(f.get("path") or "", 64 * 1024).lower()
                    break
        pkg_text = ""
        if "package.json" in top_names:
            for f in files:
                if ((f.get("name") or "") == "package.json"
                        and os.path.dirname(f.get("path") or "") == root_dir):
                    pkg_text = _read_text_snapshot(f.get("path") or "", 64 * 1024).lower()
                    break
        has_wxml = any((f.get("name") or "").lower().endswith((".wxml", ".wxss"))
                       for f in files)
        heading_low = heading.lower()
        if "app.json" in top_names and has_wxml:
            project_type = "微信小程序前端"
        elif "package.json" in top_names:
            project_type = ("网站前端（Vue）" if ("vue" in pkg_text or "vue" in heading_low)
                            else "前端项目")
        elif "requirements.txt" in top_names or "pyproject.toml" in top_names:
            if "fastapi" in req_text or "fastapi" in heading_low or "fastapi" in readme_desc.lower():
                project_type = ("小程序后端（FastAPI）"
                                if ("小程序" in heading or "小程序" in readme_desc)
                                else "后端服务（FastAPI）")
            else:
                project_type = "Python 项目"
        else:
            project_type = "项目目录"
        labels = {}
        for f in files:
            ext = os.path.splitext(f.get("name") or "")[1].lower()
            label = _SITE_EXT_LABELS.get(ext, (ext[1:].upper() or "其他") if ext else "无扩展名")
            labels[label] = labels.get(label, 0) + 1
        stats_text = " · ".join(
            f"{label} {count:,}"
            for label, count in sorted(labels.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ) or "-"
        g["counts_text"] = f"{project_type} · {total:,} 个文件"
        g["summary"] = [readme_desc or heading or f"主要文件：{stats_text}"]
        fields = [
            ("项目类型", project_type),
            ("文件数", f"{total:,} 个"),
            ("文件构成", stats_text),
        ]
        if heading:
            fields.append(("README", heading))
        g["detail_fields"] = fields[:8]
        if readme_desc:
            g["description"] = readme_desc

    def _list_json_files(self, video_dir, *, on_progress=None):
        """保留根目录 + 平台一级范围，扫描防护由资产用例统一执行。"""
        from toolbox.asset_query import AssetQueryService
        return AssetQueryService().collected_json_files(video_dir, on_progress=on_progress)

    def _load_entries(self, json_paths, files, *, cache=None, progress=None):
        """解析（或命中索引缓存取回）全部 json → (条目列表, 待回写缓存行)。"""
        if cache is None:
            cache = asset_index.fetch_all()
        results, pending = [], []
        for index, path in enumerate(json_paths):
            if progress:
                progress("核对采集记录", index, len(json_paths))
            sig = files.get(path)
            if not sig:
                continue
            raw_sig = files.get(path[:-5] + "_raw.json")
            rm, rs = raw_sig if raw_sig else (None, None)
            hit = cache.get(os.path.normcase(path))
            if (hit and hit[0] == sig[0] and hit[1] == sig[1]
                    and hit[2] == rm and hit[3] == rs):
                try:
                    entry = json.loads(hit[4])
                except Exception:
                    entry = None
                if (isinstance(entry, dict) and entry.get("_v") == asset_index.VER
                        and (entry.get("_record_schema") == asset_archive.RECORD_SCHEMA
                             or ("_record_schema" not in entry
                                 and entry.get("_archive_schema") in (2, 3)))):
                    entry["file_path"] = path
                    entry["raw_data"] = {}      # 原始数据不进缓存，用到时 _ensure_raw 现读
                    entry["media_files"] = []
                    results.append(entry)
                    continue
            pending.append((path, sig[0], sig[1], rm, rs))

        if progress:
            progress("核对采集记录", len(json_paths), len(json_paths))
        if not pending:
            return results, []
        reader = CollectedRecordReader()
        signatures = {path: sig for path, *sig in pending}
        fresh = []
        if progress:
            progress("解析采集记录", 0, len(pending))
        for index, (path, data, raw) in enumerate(reader.archive_records(signatures), 1):
            mt, sz, rm, rs = signatures[path]
            entry = self._build_entry(path, data, raw, has_raw=rm is not None) if data is not None else None
            if not entry:
                # 异常文件不写解析缓存，下次刷新可重新核对。
                entry = asset_archive.unreadable_entry(path)
            elif not entry.get("archive_metadata_issue"):
                fresh.append((path, mt, sz, rm, rs, json.dumps(entry, ensure_ascii=False)))
            results.append(entry)
            if progress:
                progress("解析采集记录", index, len(pending))
        # 恢复 json_paths 顺序（缓存命中的先追加、新解析的后追加，不恢复的话
        # 同一天的条目会全排在更新过的条目之前）
        order = {p: i for i, p in enumerate(json_paths)}
        results.sort(key=lambda e: order.get(e.get("file_path", ""), -1))
        return results, fresh

    def _build_entry(self, path, data, raw, *, has_raw):
        from toolbox.asset_catalog_records import build_entry
        return build_entry(path, data, raw, has_raw=has_raw)

    @staticmethod
    def _raw_has_video(raw):
        from toolbox.asset_catalog_records import raw_has_video
        return raw_has_video(raw)

    def _collected_scope(self):
        """在 GUI 线程固定本次来源，防后台读取时切换工作目录或筛选。"""
        from toolbox.asset_query import AssetQueryService
        from toolbox.config_manager import get_export_dir_readonly
        dir_name, _sub, custom_root, cat = self._split_folder_value(
            self.folder_sel.currentData() or "")
        if dir_name == "已获取数据":
            dir_name = ""
        if custom_root:
            root = Path(custom_root)
        elif dir_name:
            root = AssetQueryService().folder_root(dir_name)
            cat = dir_name
        else:
            root = get_export_dir_readonly()
        is_files = bool(dir_name or custom_root)
        kind = f"files:{cat or root.name}:bounded-v2" if is_files else f"entries:{asset_index.VER}"
        return os.path.normcase(os.path.abspath(root)), kind

    def _apply_collected_view(self, scope, items, metadata, keep_page, refresh_options=True, *,
                              reuse_rows=False, changed_keys=(), refresh_folders=True):
        """按当前条件显示清单；搜索/排序不扫描磁盘，也不保存筛选后的子集。"""
        if reuse_rows:
            # 卡片的详情、右键和按钮都绑定原条目，保留行时也要保留同一个对象。
            previous = {self._selection_key(it): it for it in self._disk_items}
            changed = set(changed_keys)
            for index, item in enumerate(items):
                old = previous.get(self._selection_key(item))
                if old == item:
                    items[index] = old
                else:
                    changed.add(self._dl_key(item))
        self._loaded_view_scope = scope
        self._loaded_view_items = items
        self._loaded_view_metadata = metadata
        is_files = scope[1].startswith("files:")
        self._view_mode = "files" if is_files else "entries"
        self._set_archive_mode(is_files)
        self._set_batch_enabled(not is_files and not getattr(self, "_collected_loading", False))
        kw = (self._search_var or "").strip().casefold()
        desc = self._time_desc
        if is_files:
            self._plain_dir = scope[0]
            self._dir_group_truncated = bool(metadata.get("truncated"))
            self._collected_all_items = []
            self._plain_groups = asset_review.filter_groups(items, self.type_sel.currentText(), kw, desc)
            text = f"当前 {len(self._plain_groups)} / {len(items)} 个条目"
            if self._dir_group_truncated:
                text += "  ·  达到扫描上限，结果仅覆盖已读取的文件"
            self.archive_summary.setText(text)
            self.archive_summary.setToolTip(text)
        else:
            self._plain_groups = []
            self._disk_items = items
            if refresh_options:
                if reuse_rows:
                    self._archive_reviews = {id(it): self._archive_reviews[id(it)] for it in items
                                             if id(it) in self._archive_reviews}
                else:
                    self._archive_reviews.clear()
                if refresh_folders:
                    self._rebuild_folder_options(items)
                platforms = sorted({it["platform"] for it in items}, key=asset_archive.platform_label)
                self._set_archive_options(self.plat_sel, "全部平台",
                                          [(p, asset_archive.platform_label(p)) for p in platforms])
                self._rebuild_archive_authors()
                self._checked_keys.intersection_update(self._selection_key(it) for it in items)
            self._collected_all_items = self._apply_item_filters(
                items, self.plat_sel.currentData(), self.status_sel.currentText(), desc, kw)
        if not keep_page:
            self._collected_page = 1
        if reuse_rows:
            self._sync_collected_rows(changed_keys=changed)
        elif keep_page:
            self._render_collected_batch_keep_scroll()
        else:
            self._render_collected_batch()
            self.collected_scroll.verticalScrollBar().setValue(0)

    def _stop_archive_index(self):
        self._archive_visible = False
        self._collected_pending = None
        self._reload_gen += 1
        self._cancel_index()
        self._index_timer.stop()
        self._close_archive_changes()

    def _close_archive_changes(self):
        self._archive_sync_timer.stop()
        source, self._archive_changes = self._archive_changes, None
        if source is not None:
            self._archive_gap = True
            try:
                source.close()
            except Exception:
                # ExitStack 已依次关闭每个句柄，目录失效也不能阻断切换或退出。
                import logging
                logging.getLogger(__name__).warning("归档目录通知结束时出现异常")

    def _watch_archive(self, scope, *, drain=False, settled=False):
        """在扫描前订阅，不能在显示清单之后才开始接收本轮写入。"""
        if scope[1].startswith("files:"):
            return ()
        try:
            source = self._archive_changes
            changes = (source.begin_scan(settled=settled, limit=128 if settled else None)
                       if source is not None and drain else ())
            carry = (source.begin_scan() if source is not None and source.reopen
                     and source.root == Path(scope[0]) else ())
            uncertain = source.uncertain if source is not None else ()
            if source is not None and source.root != Path(scope[0]):
                changes, uncertain = (), ()
            if source is None or source.reopen or source.root != Path(scope[0]):
                self._close_archive_changes()
                self._archive_changes = ArchiveChanges(scope[0], self._MEDIA_EXTS)
                self.destroyed.connect(self._archive_changes.close)
                self._archive_changes.enqueue(carry)
                if uncertain or self._archive_gap:
                    self.app.toast("目录通知存在间断，可在刷新菜单中选择刷新变动补查", "warning")
                self._archive_gap = False
            self._archive_sync_timer.start()
            if self._archive_receipts:
                receipts = {p for p in self._archive_receipts if p.is_relative_to(Path(scope[0]))}
                self._archive_changes.enqueue(receipts)
                self._archive_receipts.difference_update(receipts)
                if drain:
                    changes = set(changes) | self._archive_changes.begin_scan(
                        settled=settled, limit=max(0, 128 - len(changes)) if settled else None)
            return changes
        except Exception:
            self._archive_sync_unavailable()
            return ()

    def _changed_cover_keys(self, paths):
        # 同名替换不会改变清单。仅用通知标识匹配现有卡片，图片仍从复核后的记录读取。
        changed = set()
        if paths:
            for index in range(self.collected_layout.count()):
                row = self.collected_layout.itemAt(index).widget()
                cover = getattr(row, "_asset_cover", None)
                if cover and any(Path(cover) == p or Path(cover).is_relative_to(p) for p in paths):
                    changed.add(row._asset_key)
        return changed

    def _archive_sync_unavailable(self):
        self._close_archive_changes()
        if self._archive_visible:
            self.app.toast("无法接收目录变化，请在刷新菜单中手动刷新变动", "warning")

    def _update_archive_directory(self):
        scope = self._collected_scope()
        if scope[1].startswith("files:"):
            self._refresh_collected()
            return
        folder = QFileDialog.getExistingDirectory(self, "更新归档目录", scope[0])
        if folder:
            self._refresh_collected(keep_page=True, directories=(folder,))

    def _resume_archive_sync(self):
        if (self._archive_visible and self.tabs.currentIndex() == 0
                and self._archive_changes is not None):
            self._archive_sync_timer.start()
            self._sync_new_assets(immediate=True)

    def _refresh_latest_on_enter(self):
        """每次进入只检查一次；已有清单先显示，等待读取/回执保存自然收尾。"""
        if (not self._archive_recent_pending or not self._archive_visible or self._disposed
                or self._collected_loading or self._receipt_save_running or self._receipt_save_pending):
            return
        if self._collected_view_error:
            self._archive_recent_pending = False
            return
        scope = self._collected_scope()
        if scope[1].startswith("files:") or scope != self._loaded_view_scope:
            return
        self._archive_recent_pending = False
        self._refresh_collected(keep_page=True, show_loading=False, recent=True, automatic=True)

    def _sync_new_assets(self, *, immediate=False):
        # 只查询已订阅的事件，没有变化时不读取配置、访问文件或重建列表。
        source = self._archive_changes
        if source is None or self._disposed:
            return
        try:
            busy_keys = self._cover_busy | self._archive_reserved | {
                key for key, state in self._dl_state.items() if state == "downloading"}
            if busy_keys != self._archive_busy_keys:
                self._archive_busy_keys = busy_keys
                source.enqueue(p for p in self._archive_busy_deferred if p.is_relative_to(source.root))
                self._archive_busy_deferred.clear()
            ready = source.ready(immediate=immediate)
        except Exception:
            self._archive_sync_unavailable()
            return
        # 隐藏时只收取内核通知，避免批量采集撑满系统缓冲；返回后再读文件和渲染。
        if not self._archive_visible or self.tabs.currentIndex() != 0 or self._view_mode != "entries":
            return
        if not ready or self._collected_loading or self._receipt_save_running:
            return
        self._refresh_collected(keep_page=True, show_loading=False, sync=True)

    def _busy_archive_entries(self):
        busy = self._cover_busy | self._archive_reserved | {
            key for key, state in self._dl_state.items() if state == "downloading"}
        return [it for it in self._disk_items if self._dl_key(it) in busy] if busy else []

    def _acknowledge_archive_files(self, paths):
        # 回执已更新卡片，仍保留精确路径给特征失效和归属复核，不吞同名替换。
        paths = {Path(p) for p in paths if p}
        self._archive_receipts.update(paths)
        if self._archive_changes is not None:
            try:
                scoped = {p for p in paths if p.is_relative_to(self._archive_changes.root)}
                self._archive_changes.enqueue(scoped)
                self._archive_receipts.difference_update(scoped)
            except Exception:
                self._archive_sync_unavailable()

    def _cancel_index(self):
        if self._index_run is not None:
            self._index_run.cancel()
            self._show_index_progress()

    def _show_index_progress(self):
        run = self._index_run
        if run is None:
            return
        stage, completed, total = run.status()
        stopped = run.cancelled.is_set()
        text = "正在取消…" if stopped else f"{run.title} · {stage}"
        if self.index_stage.text() != text:
            self.index_stage.setText(text)
            self.index_progress.setAccessibleName(text)
        self.index_progress.setRange(0, total)
        self.index_progress.setValue(completed if total else 0)
        self.index_cancel_btn.setEnabled(not (stopped or run.saving))

    def _set_index_run(self, run):
        self._index_run = run
        active = run is not None
        self.archive_refresh_btn.setEnabled(not active)
        self.archive_summary.setVisible(not active)
        for control in (self.index_stage, self.index_progress, self.index_cancel_btn):
            control.setVisible(active)
        if active:
            self._show_index_progress()
            self._index_timer.start()
        else:
            self._index_timer.stop()
            self.index_progress.setRange(0, 1)

    def _refresh_collected(self, keep_page=False, show_loading=True, refresh_disk=True, *, sync=False,
                           rebuild=False, directories=(), entry_path=None, recent=False, automatic=False):
        """读 SQL；手动分最新、变动、重建三档，通知/选定目录局部核对。"""
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._search_var = self.search_entry.text().strip()
        scope = self._collected_scope()
        if (refresh_disk and not sync and not scope[1].startswith("files:")
                and (recent or rebuild or (not directories and entry_path is None))):
            self._archive_recent_pending = False
        if scope != self._loaded_view_scope and self._receipt_save_pending:
            self._flush_collected_view()  # 切换来源前先提交上一来源尚未保存的回执。
        if self._cover_cancel is not None and scope != self._loaded_view_scope:
            self._cover_cancel.set()
        # 筛选只使用当前完整清单，后台核对结束也会读取最新筛选条件。
        if (not refresh_disk and scope == self._loaded_view_scope
                and (not getattr(self, "_collected_loading", False) or scope == self._collected_request_scope)
                and not getattr(self, "_collected_pending", None)):
            if not scope[1].startswith("files:") and self._archive_changes is None:
                self._watch_archive(scope)
            self._apply_collected_view(scope, self._loaded_view_items,
                                       self._loaded_view_metadata, keep_page, refresh_options=False)
            return
        if self._collected_loading or self._receipt_save_running:
            if (not refresh_disk and scope == self._collected_request_scope
                    and self._collected_pending is None):
                if not keep_page:
                    self._collected_page = 1
                return
            self._reload_gen += 1
            self._cancel_index()
            # A → B → A：B 尚未显示时 A 的旧清单还在内存，但已经停止了 A 的通知。
            # 恢复来源时重新订阅通知，已有清单仍可复用。
            self._collected_pending = (keep_page, show_loading, refresh_disk, rebuild, directories, entry_path, recent, automatic)
            return
        # 最新刷新不取走窗口外的待处理通知，自动同步仍按原队列逐批完成。
        notified = self._watch_archive(scope, drain=refresh_disk and entry_path is None and not recent, settled=sync)
        changed_files = (set(notified) | set(map(Path, directories))) if entry_path is None else set()
        busy_entries = self._busy_archive_entries() if scope == self._loaded_view_scope else []
        if sync:
            from toolbox.asset_delta import partition_changes
            try:
                changed_files, held = partition_changes(scope[0], changed_files, busy_entries)
            except ValueError:
                if self._archive_changes is not None:
                    self._archive_changes.defer(changed_files)
                return
            if held and self._archive_changes is not None:
                self._archive_changes.hold(held)
            if not changed_files:
                return
        self._collected_loading = True
        self._set_batch_enabled(False)
        self._collected_request_scope = scope
        self._collected_pending = None
        previous_error = self._collected_view_error
        self._collected_view_error = ""
        self._reload_gen += 1
        gen = self._reload_gen
        same_view = scope == self._loaded_view_scope
        previous_rows = {self._selection_key(it): it for it in self._loaded_view_items} if same_view else {}
        # 当前来源已有完整快照时直接复用，不能每批目录通知再反序列化整库。
        current = list(self._loaded_view_items) if same_view and not previous_error else None
        current_metadata = dict(self._loaded_view_metadata) if current is not None else None
        delta = None
        run = _IndexRun("刷新此条" if entry_path is not None else
                        "同步资源" if sync else "刷新最新（24小时内）" if recent else
                        "整库重建" if rebuild else "更新目录" if directories else
                        "刷新变动" if refresh_disk else "读取索引")
        self._set_index_run(run)
        if not keep_page:
            self._collected_page = 1
        self._view_mode = "files" if scope[1].startswith("files:") else "entries"
        if not same_view:
            self._collected_all_items = []
            self._plain_groups = []
            self.archive_summary.setText("正在核对归档…")
        if show_loading and not same_view:
            self._render_skeleton(8)

        def load():
            nonlocal delta
            if not scope[1].startswith("files:") and not rebuild:
                cached = ({"items": current, "metadata": current_metadata} if current is not None
                          else asset_index.fetch_view(*scope))
                restored = None if cached is None else asset_archive.restore_cached_entries(
                    scope[0], cached["items"], cached["metadata"])
                if restored is None:
                    raise RuntimeError("asset_index_missing")
                items, metadata = restored
                discover = refresh_disk and not recent and not sync and not directories and entry_path is None
                if not refresh_disk or (not changed_files and not discover and not recent and entry_path is None):
                    if metadata != cached["metadata"]:
                        run.progress("更新缓存格式")
                        run.saving = True
                        if not asset_index.save_view(scope[0], items, scope[1], metadata):
                            raise RuntimeError("asset_index_save_failed")
                    return items, metadata, True
                from toolbox.asset_delta import update_catalog
                delta, metadata = update_catalog(
                    scope[0], scope[1], items, changed_files, metadata, progress=run.progress,
                    cancel=run.cancelled.is_set, saving=lambda: setattr(run, 'saving', True),
                    discover=discover, recent=recent, entry_path=entry_path, busy_entries=busy_entries)
                return delta.items, metadata, False
            if not refresh_disk:
                cached = asset_index.fetch_view(*scope)
                restored = None if cached is None else (
                    (cached["items"], cached["metadata"]) if scope[1].startswith("files:") else
                    asset_archive.restore_cached_entries(scope[0], cached["items"], cached["metadata"]))
                if restored is not None:
                    items, metadata = restored
                    for item in items:
                        if not scope[1].startswith("files:"):
                            item["raw_data"] = {}
                    if metadata != cached["metadata"]:
                        run.progress("更新缓存格式")
                        run.saving = True
                        if not asset_index.save_view(scope[0], items, scope[1], metadata):
                            raise RuntimeError("asset_index_save_failed")
                    return items, metadata, True
                run.title = "建立索引"
            if scope[1].startswith("files:"):
                cat = scope[1][len("files:"):].rsplit(":", 1)[0]
                items, truncated = self._load_dir_groups(
                    scope[0], cat=cat, on_progress=lambda n: run.progress("扫描目录", n))
                metadata = {"truncated": truncated}
            else:
                items = self._load_disk_items(scope[0], progress=run.progress)
                metadata = {"archive_schema": asset_archive.SCHEMA,
                            "archive_match_schema": asset_archive.MATCH_SCHEMA}
            # 失败不替换旧清单；原始文件仍是事实来源，数据库仅保存展示索引。
            run.saving = True
            run.progress("保存索引")
            if not asset_index.save_view(scope[0], items, scope[1], metadata):
                raise RuntimeError("asset_index_save_failed")
            return items, metadata, False

        def work():
            try:
                try:
                    return load()
                except ValueError as exc:
                    if str(exc) != "asset_scan_directory_modified":
                        raise
                    # 文件可能刚创建、还没关闭。只在并发写入时等一次，目录身份异常不重试。
                    run.progress("等待文件写入")
                    if not run.cancelled.wait(0.65):
                        return load()
            except CancelledError:
                return None

        def done(result, err):
            try:
                if gen != self._reload_gen or scope != self._collected_scope():
                    return
                if run.cancelled.is_set():
                    self._collected_view_error = previous_error if same_view else "cancelled"
                    if not same_view:
                        self._apply_collected_view(scope, [], {}, keep_page)
                        self._loaded_view_scope = None
                    self.archive_summary.setText(f"已取消（{run.status()[0]}），点击刷新重新核对")
                    return
                if err:
                    if str(err) == "asset_delta_busy":
                        self._collected_view_error = previous_error
                        if not sync:
                            self.app.toast("相关作品仍在下载或补图，本次刷新未保存，完成后可重试", "info")
                        return  # 关联作品仍在写入，回执或任务状态变化后再核对。
                    self._collected_view_error = (previous_error if entry_path is not None and same_view
                                                  else str(err or "unknown"))
                    if not same_view:
                        self._apply_collected_view(scope, [], {}, keep_page)
                    if str(err) == "asset_scan_directory_modified":
                        self.app.toast("归档目录仍在写入，请等文件保存后点击刷新", "info")
                    elif err == "asset_index_save_failed":
                        self.app.toast("索引保存失败，请检查磁盘空间和目录权限后刷新", "error")
                    elif err == "asset_index_missing":
                        self.app.toast("尚无可用归档索引，请在刷新菜单中选择整库重建", "info")
                    elif str(err) == "asset_delta_recent_limit":
                        self.app.toast("近24小时变动超过单批上限，本次未保存，请选择刷新变动", "warning")
                    elif str(err) == "asset_delta_entry_missing":
                        self.app.toast("此条已不在当前索引，请刷新变动后重新选择", "info")
                    elif str(err).startswith("asset_delta_"):
                        self.app.toast("局部核对未完成，请选择归档内的较小目录重试", "warning")
                    else:
                        self.app.toast("资产清单更新失败，请点击刷新重试", "error")
                    return
                items, metadata, from_cache = result
                self._collected_view_error = ""
                changed_covers = self._changed_cover_keys(changed_files | (
                    set(map(Path, delta.changed_images)) if delta is not None else set()))
                # 复核期间可能已切换筛选、勾选或滚动。内容不变时沿用现有行，
                # 只更新可能独立变化的文件夹选项，保留下载时按需读取的原文。
                if (same_view and keep_page and not from_cache and not previous_error and not changed_covers
                        and scope == self._loaded_view_scope
                        and metadata == self._loaded_view_metadata
                        and items == self._loaded_view_items):
                    if self._view_mode == "entries":
                        if not sync and not recent:
                            self._rebuild_folder_options(items)
                        if not recent:
                            self._sync_select_all()
                    elif self._data_preview_ui and self._data_preview_ui.get("recheck"):
                        # 数据库可能已更新，文件清单仍然相同。只复核预览，不重建列表。
                        self._data_preview_ui["recheck"]()
                else:
                    self._apply_collected_view(scope, items, metadata, keep_page, changed_keys=changed_covers,
                                               reuse_rows=same_view and self._view_mode == "entries" and not rebuild,
                                               refresh_folders=not sync)
                self._collected_refreshed_at = time.monotonic()
                if entry_path is not None:
                    self.app.toast("此条已刷新并保存索引", "success")
                elif refresh_disk and not sync and not automatic and not directories and self._view_mode == "entries":
                    self.app.toast(f"{run.title}完成，资产库清单已更新", "success")
                if (self._view_mode == "entries" and self._ever_shown and not from_cache
                        and entry_path is None):
                    changed_items = None if rebuild else [it for it in items
                        if it != previous_rows.get(self._selection_key(it))]
                    if changed_items is None or changed_items:
                        self._backfill_bili_covers(changed_items)
            finally:
                if (changed_files and (err or run.cancelled.is_set() or gen != self._reload_gen)
                        and self._archive_changes is not None
                        and self._archive_changes.root == Path(scope[0])):
                    retry = (changed_files - set(map(Path, directories))
                             if str(err) == 'asset_delta_path_invalid' else changed_files)
                    if str(err) == 'asset_delta_busy':
                        self._archive_busy_deferred.update(retry)
                    self._archive_changes.defer(retry)
                self._collected_loading = False
                self._set_index_run(None)
                pending = self._collected_pending
                self._collected_pending = None
                if pending is not None and not self._disposed:
                    self._refresh_collected(*pending[:3], rebuild=pending[3], directories=pending[4],
                                            entry_path=pending[5], recent=pending[6], automatic=pending[7])
                elif not self._disposed:
                    self._set_batch_enabled(self._view_mode == "entries" and not self._collected_view_error)
                if self._receipt_save_pending:
                    self._flush_collected_view()
                self._refresh_latest_on_enter()

        try:
            run_bg(work, done)
        except RuntimeError:
            done(None, "asset_index_start_failed")

    def _review(self, item):
        """复用本次扫描的归档判断。回执或手动标记只需失效对应行。"""
        key = id(item)
        if key not in self._archive_reviews:
            self._archive_reviews[key] = asset_review.assess(
                item, manual=self._dl_key(item) in self._no_dl["manual"])
        return self._archive_reviews[key]

    def _apply_item_filters(self, items, plat, status, desc, kw) -> list:
        author, kind = self.author_sel.currentData(), self.type_sel.currentText()
        selected = [it for it in items
                    if (not plat or it["platform"] == plat)
                    and (not author or it.get("author") == author)
                    and (kind == "全部类型" or self._review(it).kind == kind)
                    and self._review(it).matches(status) and asset_review.matches_text(it, kw)]
        return asset_review.date_order(selected, desc)

    def _archive_summary_text(self, items):
        count = len(items)
        pending = sum(self._review(it).needs_review for it in items)
        copies = sum(self._review(it).copies for it in items)
        selected = sum(self._selection_key(it) in self._checked_keys for it in items)
        loose = sum(not it.get("archive_package") and not str(it.get("file_path") or "").lower().endswith(".json")
                    for it in items)
        parts = [f"当前 {count} / {len(self._disk_items)} 条", f"待整理 {pending} 条"]
        if loose:
            parts.append(f"无记录媒体 {loose} 组")
        if copies:
            parts.append(f"已收起 {copies} 份副本")
        parts.append(f"已选 {selected} 条")
        return "  ·  ".join(parts)

    def _backfill_bili_covers(self, entries=None):
        """只对当前作品清单补图，完成时按视频路径更新仍在列表中的卡片。"""
        if (self._view_mode != "entries" or self._cover_paused
                or self._collected_view_error or self._cover_cancel is not None):
            return
        candidates = [it for it in (self._collected_all_items if entries is None else entries) if self._review(it).missing_covers
                      and self._dl_key(it) not in self._archive_reserved
                      and self._dl_state.get(self._dl_key(it)) != "downloading"]
        requests = missing_covers(candidates)
        if not requests:
            return
        cancel = self._cover_cancel = threading.Event()
        targets = {r.video for r in requests}
        self._cover_busy = {self._dl_key(it) for it in candidates
                            if any(Path(m["path"]) in targets for m in it["media_files"])}

        def done(completed, err):
            self._cover_busy.clear()
            self._cover_cancel = None
            if completed:
                self._apply_video_covers(completed)
            if cancel.is_set() and not getattr(self, "_collected_loading", False):
                keys = {self._selection_key(it) for it in candidates}
                self._backfill_bili_covers([it for it in self._disk_items if self._selection_key(it) in keys])

        run_bg(lambda: backfill_covers(requests, cancelled=cancel.is_set), done)

    def _apply_video_covers(self, completed):
        """自动补图与手动生成共用回执，避免把改前的行号用于新筛选结果。"""
        if self._view_mode != "entries":
            return
        self._acknowledge_archive_files(completed.values())
        for item in self._disk_items:
            covers = [completed[video] for m in item.get("media_files") or []
                      if m.get("type") == "video" and (video := Path(m["path"])) in completed]
            if covers:
                item["media_files"] = merge_asset_media(item, [(str(p), "封面") for p in covers])
                self._refresh_item_row(item)
        if completed:
            self._persist_collected_view()

    def _render_skeleton(self, n):
        """扫描期间渲染 n 条骨架占位行（与真实行同构的灰色块）。"""
        self._data_preview_ui = None
        lay = self.collected_layout
        self._clear_layout(lay)
        for _ in range(n):
            lay.addWidget(self._make_skeleton_row())
        tip = QLabel("正在读取目录文件..." if getattr(self, "_view_mode", "entries") == "files"
                     else "正在加载资源清单…")
        tip.setStyleSheet("color: palette(placeholder-text);")
        tip.setContentsMargins(8, 10, 8, 10)
        lay.addWidget(tip)
        lay.addStretch(1)

    def _make_skeleton_row(self) -> QWidget:
        """与资源卡片等宽的轻量占位，不固定文本栏宽度。"""
        row = QFrame()
        row.setObjectName("assetRow")
        row.setFixedHeight(112)
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 12, 12, 12)
        h.setSpacing(12)
        cb = QCheckBox()
        cb.setEnabled(False)
        h.addWidget(cb)
        thumb = QLabel()
        thumb.setFixedSize(96, 64)
        thumb.setObjectName("assetThumbnail")
        h.addWidget(thumb)
        bars = QVBoxLayout()
        bars.setSpacing(9)
        for width in (260, 210, 160):
            bar = QLabel()
            bar.setFixedHeight(9)
            bar.setMaximumWidth(width)
            bar.setMinimumWidth(20)
            bar.setStyleSheet("background: palette(alternate-base); border-radius: 4px;")
            bars.addWidget(bar)
        h.addLayout(bars, 1)
        action = QLabel()
        action.setFixedSize(72, 30)
        action.setStyleSheet("background: palette(alternate-base); border-radius: 7px;")
        h.addWidget(action)
        return row

    def _current_view_items(self):
        """当前视图的数据源：entry 视图 = 条目列表；files 视图 = 聚合后的目录条目。"""
        if getattr(self, "_view_mode", "entries") == "files":
            return self._plain_groups
        return self._collected_all_items

    def _render_collected_batch(self):
        """分页渲染：每页 BATCH 条，底部页码导航（首页/上一页/跳页/下一页/末页）。

        两种视图共用分页条：entry（已获取条目）/ files（download 分类目录的文件清单）。
        """
        if getattr(self, "_collected_rendering", False):
            # 重建时旧分页条被隐藏会让「跳至」数字框发出 editingFinished，
            # 再次请求整页渲染；嵌套重入会覆盖当前重建，直接忽略。
            return
        self._collected_rendering = True
        try:
            self._render_collected_batch_body()
        finally:
            self._collected_rendering = False

    def _render_collected_batch_body(self):
        # 即将移除预览控件，旧目录的异步结果不得再更新这些控件。
        self._data_preview_ui = None
        # 旧分页条即将被隐藏：先屏蔽「跳至」数字框，避免失焦的
        # editingFinished 把页码改回旧值（重建时嵌套请求已被上一级忽略）。
        old_spin = self._collected_pager_spin
        if old_spin is not None:
            try:
                old_spin.blockSignals(True)
            except RuntimeError:
                pass
            self._collected_pager_spin = None
        lay = self.collected_layout
        self._clear_layout(lay)
        if getattr(self, "_view_mode", "entries") == "files":
            return self._render_files_batch(lay)
        items = self._collected_all_items
        self._sync_select_all()
        if not items:
            if self._collected_view_error == "asset_index_missing":
                tip = "尚无可用归档索引，请在上方刷新菜单中选择「完整重建索引」"
            elif self._collected_view_error == "cancelled":
                tip = "已取消建立索引，点击上方刷新重新核对"
            elif self._collected_view_error:
                tip = "归档读取失败，请点击上方刷新重试"
            elif not self._disk_items:
                tip = "（download/已获取数据/ 目录为空）"
            else:
                tip = f"没有匹配的作品，可点击「清空筛选」查看全部 {len(self._disk_items)} 条"
            lbl = QLabel(tip)
            lbl.setStyleSheet("color: palette(placeholder-text);")
            lbl.setContentsMargins(8, 10, 8, 10)
            lay.addWidget(lbl)
            lay.addStretch(1)
            return
        total_pages = (len(items) + BATCH - 1) // BATCH
        page = min(max(1, self._collected_page), total_pages)
        self._collected_page = page
        start = (page - 1) * BATCH
        for i in range(start, min(start + BATCH, len(items))):
            self._render_collected_row(items[i], i + 1)
        lay.addWidget(self._make_pager(len(items), page, total_pages))
        lay.addStretch(1)

    def _render_collected_batch_keep_scroll(self):
        """整页重渲染并恢复滚动位置：_clear_layout 会让 QScrollArea 跳到最大值。"""
        bar = self.collected_scroll.verticalScrollBar()
        pos = bar.value()
        self._render_collected_batch()
        QTimer.singleShot(0, lambda: self._restore_scroll_pos(pos))

    def _restore_scroll_pos(self, pos, tries=3):
        """等布局/删除事件处理完再恢复滚动；期间范围短暂归零时重试。"""
        if self._disposed:
            return
        bar = self.collected_scroll.verticalScrollBar()
        if bar.maximum() <= 0 and tries > 0:
            QTimer.singleShot(0, lambda: self._restore_scroll_pos(pos, tries - 1))
            return
        bar.setValue(min(pos, bar.maximum()))

    def _current_folder_category(self) -> str:
        scope = self._loaded_view_scope or ()
        kind = scope[1] if len(scope) > 1 else ""
        if isinstance(kind, str) and kind.startswith("files:"):
            return kind[len("files:"):].rsplit(":", 1)[0]
        return ""

    def _on_data_preview_files_toggled(self, checked):
        self._data_preview_show_files = bool(checked)
        if getattr(self, "_view_mode", "entries") == "files" and self._loaded_view_scope:
            self._render_collected_batch_keep_scroll()

    def _render_data_preview(self, lay, cat: str, groups):
        """账号追踪类数据目录：账号切换 + 多指标图表快捷切换的只读工作台。"""
        from toolbox.asset_data_views import load_preview_account as _load_account
        from toolbox.asset_data_views import load_preview_index as _load_index

        panel = QFrame()
        panel.setObjectName("assetDataPanel")
        panel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        v = QVBoxLayout(panel)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        title_lbl = QLabel("数据预览")
        title_lbl.setObjectName("assetDataTitle")
        header.addWidget(title_lbl)
        meta_lbl = QLabel("")
        meta_lbl.setObjectName("assetDataMeta")
        meta_lbl.setMinimumWidth(0)
        meta_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        meta_lbl.setWordWrap(True)
        header.addWidget(meta_lbl, 1)
        files_cb = QCheckBox("原始文件")
        files_cb.setChecked(bool(getattr(self, "_data_preview_show_files", False)))
        files_cb.setToolTip(f"展开 {len(groups)} 个原始文件条目")
        files_cb.toggled.connect(self._on_data_preview_files_toggled)
        header.addWidget(files_cb)
        open_btn = _asset_action("打开目录", lambda: self._open_media(self._plain_dir),
                                 tip="在资源管理器中打开当前数据目录")
        header.addWidget(open_btn)
        v.addLayout(header)

        tab_frame = QFrame()
        tab_frame.setObjectName("assetDataModeTabs")
        tab_outer = QVBoxLayout(tab_frame)
        tab_outer.setContentsMargins(4, 4, 4, 4)
        tab_outer.setSpacing(0)
        tab_inner = QWidget()
        _FlowLayout(tab_inner, spacing=4)
        tab_outer.addWidget(tab_inner)
        tab_frame.hide()
        v.addWidget(tab_frame)

        account_row = QHBoxLayout()
        account_row.setSpacing(6)
        platform_caption = _asset_label("平台", "assetDataMeta")
        platform_caption.hide()
        account_row.addWidget(platform_caption)
        platform_combo = QComboBox()
        platform_combo.setObjectName("assetDataPlatformCombo")
        platform_combo.setMinimumWidth(120)
        platform_combo.setMinimumContentsLength(4)
        platform_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        platform_combo.setFocusPolicy(Qt.StrongFocus)
        platform_combo.setToolTip("按平台筛选作品")
        platform_combo.hide()
        account_row.addWidget(platform_combo)
        platform_value = QLabel("")
        platform_value.setObjectName("assetDataPlatformValue")
        platform_value.setTextFormat(Qt.PlainText)
        platform_value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        platform_value.hide()
        account_row.addWidget(platform_value)
        account_row.addSpacing(10)
        account_caption = _asset_label("账号", "assetDataMeta")
        account_row.addWidget(account_caption)
        combo = QComboBox()
        combo.setObjectName("assetDataAccountCombo")
        combo.setMinimumWidth(220)
        combo.setMinimumContentsLength(8)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setFocusPolicy(Qt.StrongFocus)
        combo.hide()
        account_row.addWidget(combo)
        account_value = QLabel("")
        account_value.setObjectName("assetDataAccountValue")
        account_value.setTextFormat(Qt.PlainText)
        account_value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        account_row.addWidget(account_value)
        account_row.addSpacing(10)
        session_caption = _asset_label("场次", "assetDataMeta")
        session_caption.hide()
        account_row.addWidget(session_caption)
        session_combo = QComboBox()
        session_combo.setObjectName("assetDataSessionCombo")
        session_combo.setMinimumWidth(150)
        session_combo.setMinimumContentsLength(8)
        session_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        session_combo.setFocusPolicy(Qt.StrongFocus)
        session_combo.hide()
        account_row.addWidget(session_combo)
        account_row.addStretch(1)
        v.addLayout(account_row)

        account_meta = QLabel("")
        account_meta.setObjectName("assetDataMeta")
        account_meta.setMinimumWidth(0)
        account_meta.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        account_meta.setWordWrap(True)
        v.addWidget(account_meta)

        content = QWidget()
        content_lay = QVBoxLayout(content)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(10)
        v.addWidget(content)

        ui = {
            "cat": cat, "host": panel, "v": v, "title": title_lbl, "meta": meta_lbl,
            "combo": combo, "account_caption": account_caption, "account_value": account_value,
            "platform_caption": platform_caption, "platform_combo": platform_combo,
            "platform_value": platform_value, "platforms": [], "platform": "",
            "session_caption": session_caption, "session_combo": session_combo,
            "account_meta": account_meta, "content_lay": content_lay, "content": content,
            "index": None, "accounts": {}, "account_id": "", "payload": None,
            "account_token": 0, "charts": [], "chart_buttons": {}, "chart_lay": None,
            "meta_text": "", "tab_frame": tab_frame, "tab_layout": tab_inner,
            "tab_buttons": {}, "tab": "",
        }
        self._data_preview_ui = ui
        lay.addWidget(panel)

        def alive():
            return (not getattr(self, "_disposed", False)
                    and getattr(self, "_data_preview_ui", None) is ui)

        def err_text(err):
            text = str(err or "").strip()
            if (not text or re.search(r"[A-Za-z]:[\\/]", text)
                    or "Errno" in text or "Traceback" in text):
                return "数据文件不可读或格式无效，请检查文件是否完整"
            return text[:160]

        def clear_content():
            self._clear_layout(content_lay)

        def loading(text="加载中…"):
            ui["payload"] = None
            clear_content()
            label = QLabel(text)
            label.setObjectName("assetDataEmpty")
            label.setAlignment(Qt.AlignCenter)
            content_lay.addWidget(label)

        def show_error(err, retry):
            ui["payload"] = None
            clear_content()
            label = QLabel(f"数据读取失败：{err_text(err)}")
            label.setObjectName("assetDataEmpty")
            label.setAlignment(Qt.AlignCenter)
            label.setWordWrap(True)
            content_lay.addWidget(label)
            button = _asset_action("重试", retry, tip="重新读取当前账号的数据")
            content_lay.addWidget(button, 0, Qt.AlignHCenter)

        def select_chart(chart_id, persist=True):
            charts = ui.get("charts") or []
            if not charts:
                return
            chart = next((item for item in charts if item.get("id") == chart_id), charts[0])
            ui["selected_chart"] = chart.get("id")
            for cid, button in (ui.get("chart_buttons") or {}).items():
                try:
                    button.setChecked(cid == chart.get("id"))
                except RuntimeError:
                    pass
            chart_lay = ui.get("chart_lay")
            if chart_lay is None:
                return
            self._clear_layout(chart_lay)
            preview = _DanmakuStatsPreview(chart.get("spec") or {})
            chart_lay.addWidget(preview)
            if persist:
                state = self._data_preview_state.setdefault(cat, {})
                state.setdefault("charts", {})[ui.get("account_id") or ""] = chart.get("id")
            ui["meta_text"] = ui.get("account_meta_text") or ""

        def render_timeline(timeline):
            if not isinstance(timeline, dict):
                return
            items = timeline.get("items") or []
            if not items:
                return
            total = int(timeline.get("total") or len(items))
            frame = QFrame()
            frame.setObjectName("assetDataTimeline")
            box = QVBoxLayout(frame)
            box.setContentsMargins(12, 10, 12, 10)
            box.setSpacing(6)
            timeline_title = str(timeline.get("title") or "录制事件")
            title = QLabel(f"{timeline_title}（最近 {len(items)} / 共 {total} 条）"
                           if total > len(items) else f"{timeline_title}（共 {total} 条）")
            title.setObjectName("assetTimelineTitle")
            box.addWidget(title)
            for item in items[:12]:
                row = QHBoxLayout()
                row.setSpacing(8)
                time_lbl = _asset_label(str(item.get("time") or ""), "assetTimelineTime", elide=True)
                time_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
                time_lbl.setFixedWidth(136)
                row.addWidget(time_lbl)
                action_lbl = QLabel(str(item.get("action") or "事件"))
                action_lbl.setObjectName("assetTimelineAction")
                action_lbl.setTextFormat(Qt.PlainText)
                action_lbl.setFixedWidth(72)
                row.addWidget(action_lbl)
                account_lbl = _asset_label(str(item.get("account") or ""),
                                           "assetTimelineAccount", elide=True)
                account_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
                account_lbl.setFixedWidth(120)
                row.addWidget(account_lbl)
                detail = _asset_label(str(item.get("detail") or "—"),
                                      "assetTimelineDetail", elide=True)
                row.addWidget(detail, 1)
                box.addLayout(row)
            content_lay.addWidget(frame)

        def render_payload(payload):
            clear_content()
            ui["payload"] = payload
            account = payload.get("account") or {}
            sessions = payload.get("sessions") or []
            selected_session = str(payload.get("selected_session") or
                                   (sessions[0].get("id") if sessions else "") or "")
            state = self._data_preview_state.setdefault(cat, {})
            if sessions:
                state.setdefault("sessions", {})[ui.get("account_id") or ""] = selected_session
            if len(sessions) > 1:
                session_combo.blockSignals(True)
                session_combo.clear()
                for session in sessions:
                    sid = str(session.get("id") or "")
                    session_combo.addItem(str(session.get("name") or sid), sid)
                    meta = str(session.get("meta") or "")
                    if meta:
                        session_combo.setItemData(session_combo.count() - 1, meta, Qt.ToolTipRole)
                target = session_combo.findData(selected_session)
                session_combo.setCurrentIndex(target if target >= 0 else 0)
                session_combo.blockSignals(False)
                session_combo.show()
                session_caption.show()
            else:
                session_combo.blockSignals(True)
                session_combo.clear()
                session_combo.blockSignals(False)
                session_combo.hide()
                session_caption.hide()
            acc_meta = str(account.get("meta") or ui.get("account_index_meta") or "")
            payload_meta = str(payload.get("meta") or "")
            combined_meta = " · ".join(part for part in (acc_meta, payload_meta) if part)
            ui["account_meta_text"] = combined_meta
            account_meta.setText(combined_meta)
            account_meta.setToolTip(combined_meta)
            summary = payload.get("summary") or []
            if summary:
                holder = QWidget()
                flow = _FlowLayout(holder, spacing=8)
                for item in summary[:8]:
                    card = QFrame()
                    card.setObjectName("assetDataKpi")
                    card.setFixedWidth(158)
                    card.setFixedHeight(68)
                    box = QVBoxLayout(card)
                    box.setContentsMargins(10, 8, 10, 8)
                    box.setSpacing(2)
                    key = QLabel(str(item.get("label") or ""))
                    key.setObjectName("assetDataKpiLabel")
                    val_text = str(item.get("value") or "-")
                    val = QLabel(val_text)
                    val.setObjectName("assetDataKpiValue")
                    val.setTextFormat(Qt.PlainText)
                    if len(val_text) > 9:
                        val.setProperty("compact", True)
                    val.setToolTip(val_text)
                    box.addWidget(key)
                    box.addWidget(val)
                    flow.addWidget(card)
                content_lay.addWidget(holder)
            charts = payload.get("charts") or []
            ui["charts"] = charts
            ui["chart_buttons"] = {}
            if not charts:
                empty = QLabel(payload.get("empty_text") or "暂无可绘制的数据")
                empty.setObjectName("assetDataEmpty")
                empty.setAlignment(Qt.AlignCenter)
                empty.setWordWrap(True)
                content_lay.addWidget(empty)
                render_timeline(payload.get("timeline"))
                return
            if len(charts) > 1:
                tab_frame = QFrame()
                tab_frame.setObjectName("assetDataChartTabs")
                tab_outer = QVBoxLayout(tab_frame)
                tab_outer.setContentsMargins(4, 4, 4, 4)
                tab_outer.setSpacing(0)
                tab_inner = QWidget()
                tab_flow = _FlowLayout(tab_inner, spacing=4)
                tab_outer.addWidget(tab_inner)
                for chart in charts:
                    button = QPushButton(str(chart.get("name") or ""))
                    button.setCheckable(True)
                    button.setAutoExclusive(True)
                    button.setCursor(Qt.PointingHandCursor)
                    button.setFocusPolicy(Qt.TabFocus)
                    button.clicked.connect(
                        lambda _checked=False, cid=chart.get("id"): select_chart(cid))
                    tab_flow.addWidget(button)
                    ui["chart_buttons"][chart.get("id")] = button
                content_lay.addWidget(tab_frame)
            chart_area = QWidget()
            chart_lay = QVBoxLayout(chart_area)
            chart_lay.setContentsMargins(0, 0, 0, 0)
            chart_lay.setSpacing(0)
            content_lay.addWidget(chart_area)
            ui["chart_lay"] = chart_lay
            saved = (state.get("charts") or {}).get(ui.get("account_id") or "")
            ids = [chart.get("id") for chart in charts]
            select_chart(saved if saved in ids else ids[0], persist=False)
            render_timeline(payload.get("timeline"))

        def load_account(account_id, session_id=None):
            ui["account_id"] = account_id
            ui["account_token"] = int(ui.get("account_token") or 0) + 1
            token = ui["account_token"]
            session_id = str(session_id or "").strip() or None
            if session_id is None and ui.get("tab"):
                session_id = str(ui["tab"])
            acc = (ui.get("accounts") or {}).get(account_id) or {}
            ui["account_index_meta"] = str(acc.get("meta") or "")
            payload_cache = getattr(self, "_data_preview_payloads", None)
            if payload_cache is None:
                payload_cache = self._data_preview_payloads = {}
            cache_key = (cat, account_id, session_id or "")
            cached = payload_cache.get(cache_key)
            if cached is not None and ui.get("payload") is not cached:
                # 先展示上次结果，同时后台重新读取；源数据变化时再重绘。
                account_meta.setText(str((cached.get("account") or {}).get("meta")
                                         or ui["account_index_meta"]))
                render_payload(cached)
            elif cached is None:
                loading()
                account_meta.setText(ui["account_index_meta"])

            def work():
                return _load_account(cat, account_id, session_id=session_id)

            def done(payload, err):
                if not alive() or ui.get("account_token") != token:
                    return
                if err:
                    if _is_database_preview(cat):
                        payload_cache.pop(cache_key, None)
                        account_meta.setText("")
                        show_error("本次数据未能更新，请稍后重试", lambda: load_account(account_id, session_id))
                    elif cached is None:
                        show_error(err, lambda a=account_id, s=session_id: load_account(a, s))
                    return
                payload = dict(payload or {})
                account = payload.get("account") or {}
                if ui.get("account_index_meta"):
                    account = dict(account)
                    account.setdefault("meta", ui["account_index_meta"])
                payload["account"] = account
                if cached is not None and payload == cached:
                    return
                payload_cache[cache_key] = payload
                actual_session = str(payload.get("selected_session") or "")
                if actual_session and actual_session != (session_id or ""):
                    payload_cache[(cat, account_id, actual_session)] = payload
                while len(payload_cache) > 24:
                    payload_cache.pop(next(iter(payload_cache)))
                render_payload(payload)

            run_bg(work, done)

        def on_session_changed(index):
            if index < 0:
                return
            session_id = session_combo.itemData(index)
            if not session_id:
                return
            account_id = ui.get("account_id") or ""
            if not account_id:
                return
            state = self._data_preview_state.setdefault(cat, {})
            state.setdefault("sessions", {})[account_id] = str(session_id)
            load_account(account_id, str(session_id))

        def _account_text(acc):
            name = str(acc.get("name") or acc.get("id") or "")
            platform_label = str(acc.get("platform_label") or "")
            if platform_label and not ui.get("platforms"):
                return f"{platform_label} · {name}"
            return name

        def _apply_account_options(account_list, selected, state):
            """按当前平台刷新作品下拉 / 只读文本，并加载选中的作品。"""
            if len(account_list) > 1:
                combo.blockSignals(True)
                combo.clear()
                for acc in account_list:
                    combo.addItem(_account_text(acc), acc.get("id"))
                    idx = combo.count() - 1
                    meta = str(acc.get("meta") or "")
                    if meta:
                        combo.setItemData(idx, meta, Qt.ToolTipRole)
                target = combo.findData(selected)
                combo.setCurrentIndex(target if target >= 0 else 0)
                combo.blockSignals(False)
                combo.show()
                account_value.hide()
                chosen = str(combo.currentData() or "")
                acc = (ui.get("accounts") or {}).get(chosen) or {}
                combo.setToolTip(str(acc.get("meta") or ""))
                state["account"] = chosen
                if ui.get("platforms") and ui.get("platform"):
                    state.setdefault("platform_accounts", {})[ui["platform"]] = chosen
                saved_session = (state.get("sessions") or {}).get(chosen)
                if chosen:
                    load_account(chosen, saved_session)
            else:
                combo.blockSignals(True)
                combo.clear()
                combo.blockSignals(False)
                combo.hide()
                acc = (ui.get("accounts") or {}).get(selected) or (
                    account_list[0] if account_list else {})
                acc = acc or {}
                account_value.setText(_account_text(acc))
                account_value.setToolTip(str(acc.get("meta") or ""))
                account_value.show()
                chosen = str(acc.get("id") or selected or "")
                state["account"] = chosen
                if ui.get("platforms") and ui.get("platform"):
                    state.setdefault("platform_accounts", {})[ui["platform"]] = chosen
                ui["account_index_meta"] = str(acc.get("meta") or "")
                if chosen:
                    saved_session = (state.get("sessions") or {}).get(chosen)
                    load_account(chosen, saved_session)

        def on_account_changed(index):
            if index < 0:
                return
            account_id = combo.itemData(index)
            if not account_id:
                return
            state = self._data_preview_state.setdefault(cat, {})
            state["account"] = account_id
            if ui.get("platforms") and ui.get("platform"):
                state.setdefault("platform_accounts", {})[ui["platform"]] = account_id
            acc = (ui.get("accounts") or {}).get(account_id) or {}
            combo.setToolTip(str(acc.get("meta") or ""))
            saved_session = (state.get("sessions") or {}).get(account_id)
            load_account(account_id, saved_session)

        def on_platform_changed(index):
            if index < 0:
                return
            platform_id = str(platform_combo.itemData(index) or "")
            if not platform_id or platform_id == ui.get("platform"):
                return
            ui["platform"] = platform_id
            state = self._data_preview_state.setdefault(cat, {})
            state["platform"] = platform_id
            all_accounts = (ui.get("index") or {}).get("accounts") or []
            filtered = [acc for acc in all_accounts
                        if str(acc.get("platform") or "") == platform_id]
            saved_map = state.setdefault("platform_accounts", {})
            selected = str(saved_map.get(platform_id) or "")
            ids = [str(acc.get("id") or "") for acc in filtered]
            if selected not in ids:
                selected = ids[0] if ids else ""
            _apply_account_options(filtered, selected, state)

        combo.currentIndexChanged.connect(on_account_changed)
        platform_combo.currentIndexChanged.connect(on_platform_changed)
        session_combo.currentIndexChanged.connect(on_session_changed)

        def done_index(payload, err):
            if not alive():
                return
            if err:
                show_error(err, start)
                return
            payload = dict(payload or {})
            ui["index"] = payload
            title_lbl.setText(str(payload.get("title") or "数据预览"))
            meta_lbl.setText(str(payload.get("subtitle") or ""))
            account_caption.setText(str(payload.get("selector_label") or "账号"))
            accounts = payload.get("accounts") or []
            ui["accounts"] = {str(acc.get("id")): acc for acc in accounts if acc.get("id")}
            state = self._data_preview_state.setdefault(cat, {})
            tabs = [tab for tab in (payload.get("tabs") or [])
                    if isinstance(tab, dict) and tab.get("id")]
            tab_ids = [str(tab.get("id")) for tab in tabs]
            if tabs:
                saved_tab = str(state.get("tab") or "")
                active_tab = saved_tab if saved_tab in tab_ids else str(payload.get("default_tab") or "")
                if active_tab not in tab_ids:
                    active_tab = tab_ids[0]
                ui["tab"] = active_tab
                ui["tab_buttons"] = {}
                if tab_inner.layout() is not None:
                    self._clear_layout(tab_inner.layout())

                def on_tab_changed(tab_id):
                    if not tab_id or tab_id == ui.get("tab"):
                        return
                    ui["tab"] = tab_id
                    self._data_preview_state.setdefault(cat, {})["tab"] = tab_id
                    for tid, button in (ui.get("tab_buttons") or {}).items():
                        try:
                            button.setChecked(tid == tab_id)
                        except RuntimeError:
                            pass
                    account_id = ui.get("account_id") or ""
                    if account_id:
                        load_account(account_id, tab_id)

                for tab in tabs:
                    tid = str(tab.get("id"))
                    button = QPushButton(str(tab.get("name") or tid))
                    button.setCheckable(True)
                    button.setAutoExclusive(True)
                    button.setCursor(Qt.PointingHandCursor)
                    button.setFocusPolicy(Qt.TabFocus)
                    button.setChecked(tid == active_tab)
                    button.clicked.connect(
                        lambda _checked=False, tab_id=tid: on_tab_changed(tab_id))
                    ui["tab_buttons"][tid] = button
                    if tab_inner.layout() is not None:
                        tab_inner.layout().addWidget(button)
                if tab_inner.layout() is not None:
                    tab_inner.layout().invalidate()
                tab_frame.show()
            else:
                ui["tab"] = ""
                ui["tab_buttons"] = {}
                tab_frame.hide()
            platforms = [item for item in (payload.get("platforms") or [])
                         if isinstance(item, dict) and item.get("id")]
            ui["platforms"] = platforms
            if platforms:
                platform_ids = [str(item.get("id")) for item in platforms]
                saved_platform = str(state.get("platform") or "")
                saved_account = str(state.get("account") or "")
                if saved_platform not in platform_ids:
                    saved_platform = ""
                    if saved_account in ui["accounts"]:
                        saved_platform = str(ui["accounts"][saved_account].get("platform") or "")
                chosen_platform = (saved_platform if saved_platform in platform_ids
                                   else platform_ids[0])
                ui["platform"] = chosen_platform
                state["platform"] = chosen_platform
                if len(platforms) > 1:
                    platform_combo.blockSignals(True)
                    platform_combo.clear()
                    for item in platforms:
                        pid = str(item.get("id"))
                        platform_combo.addItem(str(item.get("name") or pid), pid)
                    target = platform_combo.findData(chosen_platform)
                    platform_combo.setCurrentIndex(target if target >= 0 else 0)
                    platform_combo.blockSignals(False)
                    platform_combo.show()
                    platform_value.hide()
                else:
                    platform_combo.blockSignals(True)
                    platform_combo.clear()
                    platform_combo.blockSignals(False)
                    platform_combo.hide()
                    first = platforms[0]
                    platform_value.setText(str(first.get("name") or first.get("id")))
                    platform_value.show()
                platform_caption.show()
                filtered = [acc for acc in accounts
                            if str(acc.get("platform") or "") == chosen_platform]
                ids = [str(acc.get("id") or "") for acc in filtered]
                saved_map = state.setdefault("platform_accounts", {})
                selected = str(saved_map.get(chosen_platform) or "")
                if not selected and str(state.get("account") or "") in ids:
                    selected = str(state.get("account"))
                if selected not in ids:
                    default_acc = str(payload.get("default_account") or "")
                    selected = default_acc if default_acc in ids else (ids[0] if ids else "")
                _apply_account_options(filtered, selected, state)
            else:
                ui["platform"] = ""
                platform_caption.hide()
                platform_combo.blockSignals(True)
                platform_combo.clear()
                platform_combo.blockSignals(False)
                platform_combo.hide()
                platform_value.hide()
                saved = str(state.get("account") or "")
                ids = list(ui["accounts"].keys())
                selected = saved if saved in ui["accounts"] else (
                    str(payload.get("default_account") or "") if payload.get("default_account") in ui["accounts"]
                    else (ids[0] if ids else ""))
                _apply_account_options(accounts, selected, state)

        def start():
            loading("正在读取数据…")
            ui["account_value"].hide()
            ui["combo"].hide()
            ui["platform_caption"].hide()
            ui["platform_combo"].hide()
            ui["platform_value"].hide()
            ui["platforms"] = []
            ui["platform"] = ""
            ui["session_caption"].hide()
            ui["session_combo"].hide()
            ui["tab"] = ""
            ui["tab_frame"].hide()
            title_lbl.setText("数据预览")
            meta_lbl.setText("")
            account_meta.setText("")
            run_bg(lambda: _load_index(cat), done_index)

        if _is_database_preview(cat):
            def recheck():
                if alive() and ui.get("index") is not None and not ui.get("checking"):
                    ui["checking"] = True
                    run_bg(lambda: _load_index(cat), checked)

            def checked(payload, err):
                ui["checking"] = False
                if not alive():
                    return
                if err:
                    ui["account_token"] += 1
                    account_meta.setText("")
                    show_error("本次数据未能更新，请稍后重试", start)
                elif payload == ui["index"] and ui.get("account_id"):
                    load_account(ui["account_id"], ui.get("tab"))
                else:
                    done_index(payload, None)

            ui["recheck"] = recheck
        start()

    def _render_files_batch(self, lay):
        """download 分类目录：数据目录用可切换预览，其它按目录类型呈现聚合条目。"""
        groups = self._plain_groups
        cat = self._current_folder_category()
        where = self._plain_dir
        where_disp = where if os.path.isabs(where) else f"download/{where}/"
        if not groups:
            box = QFrame()
            box.setObjectName("assetEmptyState")
            box_v = QVBoxLayout(box)
            box_v.setContentsMargins(16, 14, 16, 14)
            box_v.setSpacing(4)
            if self._collected_view_error == "cancelled":
                title = QLabel("已取消建立索引")
                hint = QLabel("点击上方「刷新」重新核对目录。")
            elif self._collected_view_error:
                title = QLabel("目录读取失败")
                title.setStyleSheet(
                    f"color: {theme.color('danger')}; font-size: 14px; font-weight: bold;")
                hint = QLabel("请点击上方「刷新」重试；若仍失败，请检查目录权限或文件是否被占用。")
            elif self._loaded_view_items:
                title = QLabel("没有匹配的条目")
                hint = QLabel("试试其它文件类型或关键词，或点击「清空筛选」。")
            else:
                empty_title, empty_hint = _EMPTY_DIR_TEXT.get(
                    cat, ("该目录暂无归档文件", "当前目录：{path}\n采集或导出后点击刷新即可显示。"))
                title = QLabel(empty_title)
                title.setStyleSheet(
                    "color: palette(window-text); font-size: 14px; font-weight: bold;")
                hint = QLabel(empty_hint.replace("{path}", where_disp))
            hint.setStyleSheet("color: palette(placeholder-text);")
            hint.setWordWrap(True)
            box_v.addWidget(title)
            box_v.addWidget(hint)
            lay.addWidget(box)
            lay.addStretch(1)
            return
        data_preview = _data_preview_profile(cat)
        if data_preview:
            if self._data_preview_cat != cat:
                self._data_preview_cat = cat
                self._data_preview_show_files = False
            self._render_data_preview(lay, cat, groups)
            if not self._data_preview_show_files:
                lay.addStretch(1)
                return
        profile = _folder_profile(cat)
        layout_kind, _icon_name, kind = profile
        total_files = sum(len(g.get("files") or []) for g in groups)
        total_size = sum(int(g.get("size") or 0) for g in groups)
        kind_label = {"product": "按商品聚合", "ticket": "按演出场次聚合",
                      "media": "按导出产物聚合", "article": "按文章/条目聚合",
                      "data": "按数据快照聚合", "music": "按歌曲信息聚合",
                      "site": "按项目目录聚合"}.get(kind, "按导出产物聚合")
        head_text = f"{kind_label} · 共 {len(groups)} 个条目 · {total_files} 个文件 · {_fmt_size(total_size)}"
        if data_preview:
            head_text = "原始文件 · " + head_text
        head = QLabel(head_text)
        head.setObjectName("assetViewSummary")
        head.setToolTip(f"当前目录：{cat or self._plain_dir or 'download'}")
        lay.addWidget(head)
        total_pages = (len(groups) + BATCH - 1) // BATCH
        page = min(max(1, self._collected_page), total_pages)
        self._collected_page = page
        start = (page - 1) * BATCH
        visible = groups[start:min(start + BATCH, len(groups))]
        if layout_kind == "grid":
            avail = self._grid_available_width()
            cols, card_w = self._grid_metrics(avail)
            self._grid_layout_key = (cols, card_w)
            holder = QWidget()
            grid = QVBoxLayout(holder)
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(_GRID_GAP)
            for row_start in range(0, len(visible), cols):
                row_items = visible[row_start:row_start + cols]
                row = QHBoxLayout()
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(_GRID_GAP)
                partial = len(row_items) < cols
                if partial:
                    row.addStretch(1)
                for offset, group in enumerate(row_items):
                    index = start + row_start + offset + 1
                    row.addWidget(self._make_group_card(group, index, profile, card_w))
                if partial:
                    row.addStretch(1)
                grid.addLayout(row)
            lay.addWidget(holder)
        else:
            self._grid_layout_key = None
            for offset, group in enumerate(visible):
                lay.addWidget(self._make_group_row(group, start + offset + 1, profile))
        lay.addWidget(self._make_pager(len(groups), page, total_pages))
        lay.addStretch(1)

    def _grid_available_width(self) -> int:
        """资源卡片网格可用宽度：优先取滚动视口宽度，未显示时按页面宽度估算。"""
        scroll = getattr(self, "collected_scroll", None)
        width = scroll.viewport().width() if scroll is not None else 0
        if width <= 80:
            width = max(240, self.width() - 48)
        return int(width)

    @staticmethod
    def _grid_metrics(avail_width: int) -> tuple[int, int]:
        """按可用宽度计算网格列数与卡片宽度，卡片均匀铺满整行不留右侧大块空白。"""
        avail = max(1, int(avail_width or 0))
        cols = max(1, (avail + _GRID_GAP) // (_GRID_MIN_CARD + _GRID_GAP))
        card_w = max(120, (avail - _GRID_GAP * (cols - 1)) // cols)
        return cols, card_w

    def _relayout_files_grid(self):
        """视口宽度变化后按新列数/卡片宽度重排网格卡片（保留滚动位置）。"""
        if getattr(self, "_disposed", False):
            return
        if getattr(self, "_view_mode", "entries") != "files" or not self._loaded_view_scope:
            return
        if getattr(self, "_collected_rendering", False):
            return
        cat = self._current_folder_category()
        if _data_preview_profile(cat) and not getattr(self, "_data_preview_show_files", False):
            return
        layout_kind, _icon, _kind = _folder_profile(cat)
        if layout_kind != "grid":
            return
        if self._grid_available_width() <= 80:
            return
        scroll = getattr(self, "collected_scroll", None)
        if scroll is None or scroll.viewport().width() <= 80:
            return
        key = self._grid_metrics(scroll.viewport().width())
        if key == getattr(self, "_grid_layout_key", None):
            return
        self._render_collected_batch_keep_scroll()

    def _group_icon_tile(self, icon_name: str, width: int, height: int) -> QLabel:
        tile = QLabel()
        tile.setObjectName("assetIconTile")
        tile.setAlignment(Qt.AlignCenter)
        tile.setFixedSize(width, height)
        tile.setProperty("assetGroupIcon", icon_name)
        icon_size = max(22, min(28, min(width, height) // 2))
        tile.setPixmap(line_icon(icon_name, theme.color("muted"), icon_size).pixmap(icon_size, icon_size))
        return tile

    @staticmethod
    def _group_counts_text(g) -> str:
        parts = [f"{label} {g[key]}" for key, label in
                 (("n_doc", "文档"), ("n_img", "图片"), ("n_vid", "视频"), ("n_aud", "音频"))
                 if g.get(key)]
        return " · ".join(parts) or f"{len(g.get('files') or [])} 个文件"

    def _make_group_card(self, g, index, profile, card_width=236) -> QWidget:
        """网格卡片：适合图片、视频、商品与演出等以视觉浏览为主的目录。"""
        layout_kind, icon_name, kind = profile
        files = g.get("files") or []
        root_dir = g.get("root_dir") or ""
        card_w = max(180, int(card_width or 236))
        thumb_w = max(120, card_w - 24)
        thumb_h = max(68, round(thumb_w * 126 / 212))
        card_h = 288 + (thumb_h - 126)
        card = _RowWidget(lambda g=g: self._show_group_detail(g),
                          lambda pos, g=g: self._group_menu(g, pos),
                          on_double=lambda g=g: self._open_group(g))
        card.setFixedSize(card_w, card_h)
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(8)
        thumb = _ThumbLabel(lambda g=g: self._open_group(g))
        thumb.setObjectName("assetThumbnail")
        thumb.setFixedSize(thumb_w, thumb_h)
        thumb.setAlignment(Qt.AlignCenter)
        thumb.setToolTip(f"双击打开目录（{len(files)} 个文件）")
        if g.get("cover"):
            self._fill_group_cover(thumb, g["cover"], thumb_w, thumb_h)
        else:
            tile = icon_name
            if kind in ("product", "ticket") and g.get("meta_title"):
                tile = icon_name
            thumb.setProperty("assetGroupIcon", tile)
            tile_icon = line_icon(tile, theme.color("muted"), 30).pixmap(30, 30)
            thumb.setPixmap(tile_icon)
            thumb.setToolTip("双击打开目录")
        v.addWidget(thumb)
        title = str(g.get("title") or "(未命名)")
        title_disp = title if len(title) <= 30 else title[:29] + "…"
        title_label = QLabel(_wrappable(title_disp))
        title_label.setObjectName("assetRowTitle")
        title_label.setProperty("role", "sectionTitle")
        title_label.setTextFormat(Qt.PlainText)
        title_label.setWordWrap(True)
        title_label.setFixedHeight(38)
        title_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        title_label.setToolTip(f"{title}\n\n{root_dir}\n单击查看内容 · 双击缩略图打开目录")
        v.addWidget(title_label)
        summary = (" · ".join(g.get("summary") or [])
                   or str(g.get("counts_text") or "") or self._group_counts_text(g))
        sum_lbl = _asset_label(summary, "assetRowSummary" if g.get("summary") else "assetMeta", elide=True)
        sum_lbl.setToolTip(summary)
        v.addWidget(sum_lbl)
        meta_text = (f"#{index} · {g.get('date') or '-'} · {_fmt_size(g.get('size', 0))}"
                     f" · {len(files)} 个文件")
        meta_lbl = _asset_label(meta_text, "assetMeta", elide=True)
        meta_lbl.setToolTip(meta_text)
        v.addWidget(meta_lbl)
        actions = QHBoxLayout()
        actions.setSpacing(4)
        actions.addWidget(_asset_action("查看", lambda _=False, g=g: self._show_group_detail(g),
                                        tip="查看内容（二级弹窗）"))
        actions.addWidget(_asset_action("打开", lambda _=False, g=g: self._open_group(g),
                                        tip="打开目录"))
        first = files[0]["path"] if files else root_dir
        actions.addWidget(_asset_action("定位", lambda _=False, p=first: self._reveal_media(p),
                                        tip="在资源管理器中显示"))
        actions.addStretch(1)
        v.addLayout(actions)
        return card

    def _make_group_row(self, g, index, profile=None) -> QWidget:
        """列表条目：适合文章、数据与说明类目录，按内容类型显示图标或封面。"""
        layout_kind, icon_name, kind = profile or _folder_profile(self._current_folder_category())
        files = g.get("files") or []
        root_dir = g.get("root_dir") or ""
        row = _RowWidget(lambda g=g: self._show_group_detail(g),
                         lambda pos, g=g: self._group_menu(g, pos),
                         on_double=lambda g=g: self._open_group(g))
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 12, 12, 12)
        h.setSpacing(12)
        if g.get("cover") and kind != "site":
            thumb = _ThumbLabel(lambda g=g: self._open_group(g))
            thumb.setFixedSize(96, 64)
            thumb.setAlignment(Qt.AlignCenter)
            thumb.setObjectName("assetThumbnail")
            thumb.setToolTip(f"双击打开（{len(files)} 个文件）")
            self._fill_group_cover(thumb, g["cover"], 96, 64)
            h.addWidget(thumb, 0, Qt.AlignVCenter)
        else:
            tile = self._group_icon_tile(icon_name, 48, 48)
            tile.setToolTip(str(g.get("title") or ""))
            h.addWidget(tile, 0, Qt.AlignVCenter)
        info = QVBoxLayout()
        info.setSpacing(5)
        title = g.get("title") or "(未命名)"
        title_label = _asset_label(title, "assetRowTitle", elide=True)
        title_label.setToolTip(f"{title}\n\n{root_dir}\n单击查看内容 · 双击打开目录")
        info.addWidget(title_label)
        counts = str(g.get("counts_text") or self._group_counts_text(g))
        stats = (f"#{index}  ·  {counts}  ·  日期 {g.get('date') or '-'}"
                 f"  ·  {_fmt_size(g.get('size', 0))}")
        stats_label = _asset_label(stats, "assetMeta", elide=True)
        stats_label.setToolTip(f"{stats}\n更新 {g.get('mtime') or '-'}")
        info.addWidget(stats_label)
        summary = " · ".join(g.get("summary") or [])
        dirs = g.get("dirs") or []
        directory = ""
        if dirs and dirs[0]:
            directory = dirs[0] if len(dirs[0]) <= 48 else "…" + dirs[0][-47:]
            if len(dirs) > 1:
                directory += f" +{len(dirs) - 1}"
        second = summary or directory
        if second:
            second_label = _asset_label(
                second, "assetRowSummary" if summary else "assetMeta", elide=True)
            second_label.setToolTip(f"{second}\n更新 {g.get('mtime') or '-'}")
            info.addWidget(second_label)
        h.addLayout(info, 1)
        actions = QVBoxLayout()
        actions.setSpacing(5)
        actions.addWidget(_asset_action("查看内容", lambda _=False, g=g: self._show_group_detail(g)))
        actions.addWidget(_asset_action("打开目录", lambda _=False, g=g: self._open_group(g)))
        first = files[0]["path"] if files else root_dir
        actions.addWidget(_asset_action("定位文件", lambda _=False, p=first: self._reveal_media(p),
                                        tip="在资源管理器中显示"))
        h.addLayout(actions)
        return row

    def _open_group(self, g):
        """打开聚合条目的代表位置：产物目录优先，否则首个文件。"""
        root_dir = g.get("root_dir") or ""
        if root_dir and os.path.isdir(root_dir):
            self._open_media(root_dir)
            return
        files = g.get("files") or []
        if files:
            self._open_media(files[0]["path"])

    def _group_menu(self, g, global_pos):
        """聚合条目右键菜单：打开目录 / 首个文件 / 复制路径。"""
        m = QMenu(self)
        root_dir = g.get("root_dir") or ""
        files = g.get("files") or []
        m.addAction("查看内容（二级弹窗）", lambda: self._show_group_detail(g))
        m.addSeparator()
        if root_dir and os.path.isdir(root_dir):
            m.addAction("打开目录", lambda: self._open_media(root_dir))
            m.addAction("复制目录路径", lambda: QApplication.clipboard().setText(root_dir))
        if files:
            m.addAction("打开首个文件", lambda: self._open_media(files[0]["path"]))
            m.addAction("定位首个文件", lambda: self._reveal_media(files[0]["path"]))
            m.addAction("复制首个文件路径",
                        lambda: QApplication.clipboard().setText(files[0]["path"]))
        m.addSeparator()
        m.addAction(f"共 {len(g.get('files') or [])} 个文件 · {_fmt_size(g.get('size', 0))}",
                    lambda: None).setEnabled(False)
        m.exec(global_pos)

    # ==================== 目录聚合条目·内容二级弹窗 ====================

    def _group_articles(self, g) -> list:
        """聚合目录里的文件 → 文章/条目列表（公众号按篇，其他目录按产物）。

        新导出结构：公众号名/日期_公众号_标题/ 一篇文章一个目录，
        html/docx/pdf/md 与 图片/ 都在目录内；旧的单层账号目录
        （账号/日期_账号_标题.{html,docx,pdf} + 同名前缀 MD 目录）仍按主干拆篇。
        只有纯媒体子目录（图片/desc/main/sku）且没有正文文档时，整条退回单条「附件」视图。
        """
        files = g.get("files") or []
        root_dir = g.get("root_dir") or ""

        def rel_of(f):
            path = f.get("path") or ""
            if root_dir and path:
                try:
                    rel = os.path.relpath(os.path.dirname(path), root_dir)
                    if not rel.startswith(".."):
                        return "" if rel == "." else rel.replace(os.sep, "/")
                except ValueError:
                    pass
            return (f.get("rel_dir") or "").strip()

        # 第一遍：确定「文章」键——根目录文档主干 + 含文档的子目录名
        root_stems, candidates, ordered = {}, set(), []
        for f in files:
            rel = rel_of(f)
            ext = os.path.splitext(f.get("name") or "")[1].lower()
            if rel:
                first = rel.split("/")[0]
                if ext in self._ARTICLE_DOC_EXTS and first not in candidates:
                    candidates.add(first)
                    ordered.append(first)
            elif ext in self._ARTICLE_DOC_EXTS:
                stem = os.path.splitext(f.get("name") or "")[0]
                key = stem.lower()
                if key not in root_stems:
                    root_stems[key] = stem
                    ordered.append(stem)
        known = [root_stems[k] for k in root_stems] + [
            c for c in candidates
            if c.lower() not in root_stems]
        known_low = {k.lower() for k in known}

        arts, order = {}, []

        def add(key):
            ent = arts.get(key)
            if ent is None:
                ent = arts[key] = {"key": key, "files": [], "docs": []}
                order.append(key)
            return ent

        # 第二遍：归属文件（子目录名与根文档同名 → 同一篇；纯媒体目录归入唯一文章）
        for f in files:
            rel = rel_of(f)
            name = f.get("name") or ""
            ext = os.path.splitext(name)[1].lower()
            if not rel:
                if ext not in self._ARTICLE_DOC_EXTS:
                    continue
                key = root_stems.get(os.path.splitext(name)[0].lower())
                if not key:
                    continue
            else:
                first = rel.split("/")[0]
                if first.lower() in root_stems:
                    key = root_stems[first.lower()]
                elif first in candidates:
                    key = first
                elif len(known_low) == 1:
                    key = known[0]  # 唯一文章的配图/子目录
                else:
                    continue
            ent = add(key)
            ent["files"].append(f)
            if ext in self._RENDER_DOC_EXTS:
                ent["docs"].append(f)

        if not order:
            ent = add(g.get("title") or "files")
            ent["files"] = list(files)
            ent["docs"] = [f for f in files
                           if os.path.splitext(f.get("name") or "")[1].lower()
                           in self._TEXT_PREVIEW_EXTS]
        return [arts[k] for k in order]

    @staticmethod
    def _pretty_article_title(key: str, prefix: str = "") -> str:
        """文件名主干 → 列表显示标题（去掉日期前缀/公众号名前缀）。"""
        t = key or ""
        m = re.match(r"^\d{8}[_\- ]+(.+)$", t)
        if m:
            t = m.group(1)
        if prefix and t.startswith(prefix + "_"):
            t = t[len(prefix) + 1:]
        return (t or key).replace("_", " ") or key

    def _article_content(self, art):
        """一篇内容 → (标题, HTML)，在后台线程执行。"""
        docs = sorted(art.get("docs") or [],
                      key=lambda f: {".md": 0, ".html": 1, ".htm": 1, ".docx": 2,
                                     ".txt": 3, ".json": 9}.get(
                          os.path.splitext(f.get("name") or "")[1].lower(), 5))
        if not docs:
            pdfs = [f for f in art.get("files") or []
                    if os.path.splitext(f.get("name") or "")[1].lower() == ".pdf"]
            if pdfs:
                names = "、".join(html_lib.escape(f["name"]) for f in pdfs[:3])
                return "", (f"<p>该篇只有 PDF 文件：{names}</p>"
                            f"<p style='color:{theme.color('muted')};'>点底部「打开首个文件」用系统阅读器查看。</p>")
            return "", files_summary_html(art.get("files") or [])
        doc = docs[0]
        path = doc.get("path") or ""
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == ".md":
                text = read_text_file(path)
                title = next((ln[2:].strip() for ln in text.splitlines()
                              if ln.startswith("# ")), "")
                body = md_to_html(text, os.path.dirname(path))
            elif ext in (".html", ".htm"):
                title, body = html_to_content(read_text_file(path))
                if title:
                    body = f"<h2>{html_lib.escape(title)}</h2>" + body
            elif ext == ".docx":
                title, body = "", docx_to_html(path)
            else:
                title, body = "", text_preview_html(read_text_file(path))
        except Exception as e:
            return "", (f"<p style='color:{theme.color('danger')};'>"
                        f"读取失败：{html_lib.escape(str(e))}</p>")
        wrapper = (f'<div style="font-family:\'Microsoft YaHei\',sans-serif;'
                   f'font-size:15px; line-height:1.75; color:{theme.color("text")};">'
                   + body + "</div>")
        return title, wrapper

    def _add_music_detail_sections(self, layout, g):
        """歌曲信息/歌曲合集详情：结构化歌曲与歌单方案表，替代原始 Markdown 表格。"""
        songs = g.get("songs") or []
        if songs:
            total_songs = int(g.get("song_total") or len(songs))
            header = QLabel(f"歌曲（{total_songs}）" if total_songs != len(songs)
                            else f"歌曲（{len(songs)}）")
            header.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
            layout.addWidget(header)
            shown = songs[:200]
            table = QTableWidget(len(shown), 6)
            table.setHorizontalHeaderLabels(["歌曲名", "歌手", "平台", "时长", "专辑", "歌词"])
            table.setWordWrap(False)
            table.setTextElideMode(Qt.ElideMiddle)
            table.verticalHeader().setVisible(False)
            table.verticalHeader().setDefaultSectionSize(32)
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectRows)
            table.setSelectionMode(QAbstractItemView.SingleSelection)
            hdr = table.horizontalHeader()
            hdr.setSectionResizeMode(0, QHeaderView.Stretch)
            for col, width in ((1, 110), (2, 84), (3, 60), (4, 170), (5, 48)):
                table.setColumnWidth(col, width)
            for row, song in enumerate(shown):
                values = (song.get("name") or "", song.get("singer") or "",
                          song.get("platform") or "", song.get("duration") or "",
                          song.get("album") or "", "有" if song.get("has_lyrics") else "无")
                for col, text in enumerate(values):
                    item = QTableWidgetItem(str(text))
                    tip = f"{text}\n{song.get('url') or ''}".strip()
                    item.setToolTip(tip)
                    table.setItem(row, col, item)
            table.setFixedHeight(min(300, max(96, 40 + len(shown) * 32)))
            table_sort.install(table, skip_columns=())
            layout.addWidget(table)
            if len(shown) < total_songs:
                note = QLabel(f"共 {total_songs} 首，仅列出前 {len(shown)} 首")
                note.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
                layout.addWidget(note)
        plans = g.get("plans") or []
        if plans:
            header = QLabel(f"歌单方案（{len(plans)}）")
            header.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
            layout.addWidget(header)
            shown_plans = plans[:50]
            table = QTableWidget(len(shown_plans), 6)
            table.setHorizontalHeaderLabels(["平台", "匹配", "待确认", "缺失", "重复", "歌单名"])
            table.setWordWrap(False)
            table.setTextElideMode(Qt.ElideMiddle)
            table.verticalHeader().setVisible(False)
            table.verticalHeader().setDefaultSectionSize(32)
            table.setEditTriggers(QTableWidget.NoEditTriggers)
            table.setSelectionBehavior(QAbstractItemView.SelectRows)
            table.setSelectionMode(QAbstractItemView.SingleSelection)
            hdr = table.horizontalHeader()
            hdr.setSectionResizeMode(5, QHeaderView.Stretch)
            for col, width in ((0, 110), (1, 56), (2, 64), (3, 56), (4, 56)):
                table.setColumnWidth(col, width)
            for row, plan in enumerate(shown_plans):
                values = (plan.get("platform") or "-", plan.get("matched", 0),
                          plan.get("uncertain", 0), plan.get("missing", 0),
                          plan.get("duplicate", 0), plan.get("playlist_name") or "-")
                for col, text in enumerate(values):
                    item = QTableWidgetItem(str(text))
                    item.setToolTip(str(text))
                    table.setItem(row, col, item)
            table.setFixedHeight(min(300, max(96, 40 + len(shown_plans) * 32)))
            table_sort.install(table, skip_columns=())
            layout.addWidget(table)

    def _show_group_detail(self, g):
        """目录聚合条目 → 二级内容弹窗（按目录类型展示摘要、正文、画廊与文件）。"""
        files = g.get("files") or []
        if not files:
            self.app.toast("该条目没有文件", "warning")
            return
        cat = self._current_folder_category()
        _, _, kind = _folder_profile(cat)
        has_docs = any(os.path.splitext(f.get("name") or "")[1].lower() in self._ARTICLE_DOC_EXTS
                       for f in files)
        data_profile = _data_preview_profile(cat)
        if data_profile:
            # 数据目录在资源视图中已有账号/图表预览，单文件详情不再回退展示原始 JSON/CSV。
            if data_profile in ("work_danmaku", "comments_data", "performance_reports"):
                doc_like = False
            else:
                doc_like = has_docs or any(
                    os.path.splitext(f.get("name") or "")[1].lower() in (".log", ".txt")
                    for f in files)
        else:
            doc_like = (
                has_docs
                or (kind in ("article", "data")
                    and any(os.path.splitext(f.get("name") or "")[1].lower() in self._TEXT_PREVIEW_EXTS
                            for f in files))
            )
            if kind in ("product", "ticket", "media", "music", "site"):
                doc_like = False
        articles = self._group_articles(g) if doc_like else []
        win = QDialog(self)
        win.setWindowTitle(f"详情 · {(g.get('title') or '')[:30]}")
        self._fit_dialog_to_screen(win, 1120, 760, 720, 480)

        outer = QVBoxLayout(win)
        outer.setContentsMargins(10, 10, 10, 6)
        outer.setSpacing(6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(8)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        title_lbl = QLabel(g.get("title") or "(未命名)")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold;")
        title_lbl.setWordWrap(True)
        v.addWidget(title_lbl)
        meta_text = (f"{g.get('date') or '-'} · {_fmt_size(g.get('size', 0))}"
                     f" · {len(files)} 个文件"
                     f" · 文档 {g.get('n_doc', 0)} 图片 {g.get('n_img', 0)} 视频 {g.get('n_vid', 0)}")
        if doc_like:
            meta_text = (f"{g.get('date') or '-'} · {_fmt_size(g.get('size', 0))}"
                         f" · {len(articles)} 篇 / {len(files)} 个文件"
                         f" · 文档 {g.get('n_doc', 0)} 图片 {g.get('n_img', 0)} 视频 {g.get('n_vid', 0)}")
        elif g.get("counts_text"):
            meta_text = (f"{g.get('date') or '-'} · {_fmt_size(g.get('size', 0))}"
                         f" · {len(files)} 个文件 · {g.get('counts_text')}")
        meta = QLabel(meta_text)
        meta.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
        meta.setWordWrap(True)
        v.addWidget(meta)
        root_lbl = QLabel(_wrappable(g.get("root_dir") or ""))
        root_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        root_lbl.setWordWrap(True)
        v.addWidget(root_lbl)

        detail_fields = g.get("detail_fields") or []
        if detail_fields:
            card = QFrame()
            card.setObjectName("assetDetailSummary")
            card.setStyleSheet(
                "QFrame#assetDetailSummary { background: palette(alternate-base);"
                " border: 1px solid palette(shadow); border-radius: 8px; }")
            grid = QGridLayout(card)
            grid.setContentsMargins(12, 10, 12, 10)
            grid.setHorizontalSpacing(16)
            grid.setVerticalSpacing(6)
            shown_fields = list(detail_fields[:8])
            for idx, (key, value) in enumerate(shown_fields):
                row_i, col_i = divmod(idx, 2)
                box = QVBoxLayout()
                box.setSpacing(2)
                key_lbl = QLabel(str(key))
                key_lbl.setStyleSheet(
                    "color: palette(placeholder-text); font-size: 11px;"
                    " background: transparent; border: none;")
                val_text = str(value)
                val_lbl = QLabel(_wrappable(val_text) if len(val_text) > 48 else val_text)
                val_lbl.setStyleSheet(
                    "color: palette(window-text); font-size: 12px;"
                    " background: transparent; border: none;")
                val_lbl.setWordWrap(True)
                val_lbl.setTextFormat(Qt.PlainText)
                val_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
                val_lbl.setMinimumSize(1, 1)
                self._attach_copy_menu(val_lbl, str(value), str(key))
                box.addWidget(key_lbl)
                box.addWidget(val_lbl)
                if idx == len(shown_fields) - 1 and len(shown_fields) % 2 == 1:
                    grid.addLayout(box, row_i, 0, 1, 2)
                else:
                    grid.addLayout(box, row_i, col_i)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            v.addWidget(card)
        desc_text = str(g.get("description") or "").strip()
        if desc_text:
            desc_lbl = QLabel(_wrappable(desc_text))
            desc_lbl.setStyleSheet(
                "color: palette(window-text); font-size: 12px;"
                " background: palette(base); border: 1px solid palette(shadow);"
                " border-radius: 8px; padding: 10px;")
            desc_lbl.setWordWrap(True)
            desc_lbl.setTextFormat(Qt.PlainText)
            desc_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            desc_lbl.setMinimumSize(1, 1)
            self._attach_copy_menu(desc_lbl, desc_text, "简介")
            v.addWidget(desc_lbl)

        if kind == "music":
            self._add_music_detail_sections(v, g)

        chart_spec = None
        for f in files:
            if os.path.splitext(f.get("name") or "")[1].lower() != ".csv":
                continue
            try:
                from toolbox.asset_content import load_danmaku_stats
                stats = load_danmaku_stats(f.get("path") or "")
            except Exception:
                stats = None
            if stats is not None:
                chart_spec = _danmaku_chart_spec(stats)
                break
        if chart_spec is None:
            try:
                chart_spec = _json_chart_spec(files)
            except Exception:
                chart_spec = None
        art_list = None
        content = None
        sync_content_height = lambda *a: None
        if chart_spec is not None:
            v.addWidget(_DanmakuStatsPreview(chart_spec))
        elif doc_like:
            if len(articles) > 1:
                art_list = QListWidget()
                art_list.setFixedWidth(240)
                art_list.setStyleSheet("QListWidget { font-size: 12px; }")
                for art in articles:
                    it = QListWidgetItem(
                        self._pretty_article_title(art["key"], g.get("title")))
                    it.setToolTip(art["key"])
                    art_list.addItem(it)

            content = _ContentBrowser()
            content.setOpenExternalLinks(True)
            content.setMinimumWidth(0)
            content.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            content.setStyleSheet(
                "QTextBrowser { background: palette(base); border: 1px solid palette(shadow);"
                " color: palette(text); }")
            content.document().setDefaultStyleSheet(
                f"body {{ font-family:'Microsoft YaHei'; font-size:15px;"
                f" color:{theme.color('text')}; }}"
                f"blockquote {{ color:{theme.color('muted')}; }}"
                f"code {{ background:{theme.color('surface_alt')}; }}")

            def sync_content_height(*_args):
                """按文档实际高度收缩内容框，短内容不留大片空白；长文在框内滚动。"""
                try:
                    doc_h = content.document().size().height()
                    target = int(max(110, min(560, doc_h + 26)))
                    if content.height() != target:
                        content.setFixedHeight(target)
                    if art_list is not None:
                        list_h = max(180, target)
                        if art_list.height() != list_h:
                            art_list.setFixedHeight(list_h)
                except RuntimeError:
                    pass

            content.document().documentLayout().documentSizeChanged.connect(
                sync_content_height)
            row = QHBoxLayout()
            row.setSpacing(8)
            if art_list is not None:
                row.addWidget(art_list, 0, Qt.AlignTop)
            row.addWidget(content, 1, Qt.AlignTop)
            v.addLayout(row)
            sync_content_height()

        media_files = [f for f in files
                       if f.get("type") in ("image", "video", "audio")]
        if media_files and kind != "site":
            mh = QLabel(f"媒体（{len(media_files)}）")
            mh.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
            v.addWidget(mh)
            holder = QWidget()
            flow = _FlowLayout(holder, spacing=10)
            cell_size = 260 if len(media_files) == 1 and kind in ("media", "product", "ticket") else 160
            for mf in media_files[:80]:
                if mf.get("type") == "audio":
                    cell = QLabel()
                    cell.setFixedSize(160, 160)
                    cell.setAlignment(Qt.AlignCenter)
                    cell.setStyleSheet(
                        "background: palette(alternate-base); border-radius: 8px;")
                    cell.setPixmap(line_icon("music", theme.color("muted"), 36).pixmap(36, 36))
                    cell.setToolTip(mf["path"])
                else:
                    cell = self._load_local_thumb_cell(
                        mf["path"], cell_size, is_video=mf.get("type") == "video")
                flow.addWidget(cell)
            if len(media_files) > 80:
                more_lbl = QLabel(f"… 其余 {len(media_files) - 80} 个见下方文件列表")
                more_lbl.setStyleSheet("color: palette(placeholder-text); padding: 8px;")
                flow.addWidget(more_lbl)
            v.addWidget(holder)

        fh = QLabel(f"文件（{len(files)}）")
        fh.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
        v.addWidget(fh)
        if kind == "site" and len(files) > 200:
            shown_files = files[:200]
            note = QLabel(f"共 {len(files):,} 个文件，仅列出前 {len(shown_files)} 个；"
                          "虚拟环境与依赖目录文件较多，可按「打开目录」查看全部")
            note.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            note.setWordWrap(True)
            v.addWidget(note)
        else:
            shown_files = files
        fw = QTableWidget(len(shown_files), 4)
        fw.setHorizontalHeaderLabels(["名称", "类型", "大小", "所在目录"])
        fw.setWordWrap(False)
        fw.setTextElideMode(Qt.ElideMiddle)
        fw.verticalHeader().setVisible(False)
        fw.verticalHeader().setDefaultSectionSize(32)
        fw.setEditTriggers(QTableWidget.NoEditTriggers)
        fw.setSelectionBehavior(QAbstractItemView.SelectRows)
        fw.setSelectionMode(QAbstractItemView.SingleSelection)
        hdr = fw.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        for col, w in ((1, 96), (2, 90)):
            fw.setColumnWidth(col, w)
        type_cn = {"image": "图片", "video": "视频", "audio": "音频"}

        def _type_label(f):
            if kind == "site":
                ext = os.path.splitext(f.get("name") or "")[1].lower()
                return _SITE_EXT_LABELS.get(ext, (ext[1:].upper() or "文件") if ext else "文件")
            return type_cn.get(f.get("type"), "文档")

        for r, f in enumerate(shown_files):
            rel_dir = f.get("rel_dir") or "(根目录)"
            for c, text in enumerate((f.get("name") or "",
                                      _type_label(f),
                                      _fmt_size(f.get("size", 0)), rel_dir)):
                it = QTableWidgetItem(str(text))
                it.setToolTip(f.get("path") or "")
                fw.setItem(r, c, it)
        fw.setFixedHeight(min(300, max(96, 40 + len(shown_files) * 32)))
        fw.doubleClicked.connect(
            lambda idx, fl=shown_files: self._open_media(fl[idx.row()]["path"]))
        # 表头点击排序：行号与 shown_files 一一对应，走记录模式
        table_sort.install(fw, rows=shown_files)
        v.addWidget(fw)
        v.addStretch(1)

        bottom = QHBoxLayout()
        tip = QLabel("单击左侧文章切换内容 · 按 ESC 关闭" if art_list is not None
                     else "按 ESC 关闭")
        tip.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        bottom.addWidget(tip)
        bottom.addStretch(1)
        root_dir = g.get("root_dir") or ""
        open_dir_btn = QPushButton("打开目录")
        open_dir_btn.clicked.connect(
            lambda: self._open_media(root_dir if os.path.isdir(root_dir)
                                     else os.path.dirname(files[0]["path"])))
        bottom.addWidget(open_dir_btn)
        open_first_btn = QPushButton("打开首个文件")
        open_first_btn.clicked.connect(lambda: self._open_media(files[0]["path"]))
        bottom.addWidget(open_first_btn)
        copy_btn = QPushButton("复制路径")
        copy_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(root_dir or files[0]["path"]))
        bottom.addWidget(copy_btn)
        outer.addLayout(bottom)

        seq = {"n": 0}

        def show_article(art):
            if content is None:
                return
            seq["n"] += 1
            token = seq["n"]
            content.setHtml(
                f'<p style="color:{theme.color("muted")};">正在读取内容…</p>')

            def work():
                return self._article_content(art)

            def done(result, err):
                if seq["n"] != token:
                    return  # 已切换文章，旧结果作废
                try:
                    if err:
                        content.setHtml(
                            f'<p style="color:{theme.color("danger")};">'
                            f"读取失败：{html_lib.escape(err)}</p>")
                        sync_content_height()
                        return
                    _title, html = result
                    content.setHtml(
                        html or f"<p style='color:{theme.color('muted')};'>"
                        "（没有可预览的内容）</p>")
                    content.moveCursor(QTextCursor.Start)
                    sync_content_height()
                except RuntimeError:
                    pass  # 弹窗已关闭

            run_bg(work, done)

        if chart_spec is None and doc_like:
            if art_list is not None:
                art_list.currentRowChanged.connect(
                    lambda r: show_article(articles[r])
                    if 0 <= r < len(articles) else None)
                art_list.setCurrentRow(0)
            else:
                show_article(articles[0])
        win.exec()

    def _set_batch_enabled(self, enabled: bool):
        """核对中的清单和普通目录不允许发起作品批处理。"""
        enabled = (enabled and self._view_mode == "entries" and not self._collected_view_error
                   and not getattr(self, "_collected_loading", False))
        for w in (getattr(self, "select_all_cb", None),
                  getattr(self, "batch_thread_sel", None),
                  getattr(self, "batch_cover_btn", None),
                  getattr(self, "batch_dl_btn", None)):
            if w is not None:
                w.setEnabled(enabled)
        for button in (self.batch_check_btn, self.batch_upload_btn):
            button.setEnabled(enabled and not self._tcdoc_preparing)
        if not enabled and getattr(self, "select_all_cb", None) is not None:
            self.select_all_cb.setToolTip("请等清单核对完成后再勾选")
        elif getattr(self, "select_all_cb", None) is not None:
            self.select_all_cb.setToolTip("选择当前筛选结果中的所有分页")

    def _make_pager(self, total, page, total_pages):
        """页码导航条（浏览器式）：⏮ ◀ 第N/M页(跳页输入) ▶ ⏭ + 总数。"""
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(8, 6, 8, 2)
        h.setSpacing(4)

        def nav_btn(text, tip, target):
            b = QPushButton(text)
            b.setFixedSize(34, 26)
            b.setToolTip(tip)
            b.setEnabled(1 <= target <= total_pages and target != page)
            b.setStyleSheet(
                "QPushButton { background: transparent; border: 1px solid palette(mid);"
                " color: palette(window-text); }"
                "QPushButton:disabled { color: palette(placeholder-text); border-color: palette(shadow); }")
            b.clicked.connect(lambda _=False, t=target: self._goto_collected_page(t))
            return b

        h.addWidget(nav_btn("«", "第一页", 1))
        h.addWidget(nav_btn("‹", "上一页", page - 1))
        info = QLabel(f"第 {page} / {total_pages} 页 · 共 {total} 条")
        info.setStyleSheet("color: palette(placeholder-text);")
        h.addWidget(info)
        h.addWidget(nav_btn("›", "下一页", page + 1))
        h.addWidget(nav_btn("»", "最后一页", total_pages))
        h.addSpacing(8)
        h.addWidget(QLabel("跳至"))
        spin = QSpinBox()
        spin.setRange(1, total_pages)
        spin.setValue(page)
        spin.setFixedWidth(64)
        spin.setStyleSheet("QSpinBox { padding: 1px 4px; }")
        spin.editingFinished.connect(lambda s=spin: self._goto_collected_page(s.value()))
        self._collected_pager_spin = spin
        h.addWidget(spin)
        h.addWidget(QLabel("页"))
        h.addStretch(1)
        return bar

    def _goto_collected_page(self, page):
        total = len(self._current_view_items())
        total_pages = (total + BATCH - 1) // BATCH if total else 1
        new_page = min(max(1, page), total_pages)
        if new_page == self._collected_page:
            return
        self._collected_page = new_page
        self._render_collected_batch()

    def _render_collected_row(self, it, index):
        """点击正文打开作品详情，双击缩略图播放本地视频。"""
        self.collected_layout.addWidget(self._make_collected_row(it, index))

    def _make_collected_row(self, it, index) -> "QWidget":
        """构建资源卡片；行级刷新仍只替换这一行，主题更新不触发加载。"""
        row = _RowWidget(lambda it=it: self._show_detail(it),
                         lambda pos, it=it: self._row_context_menu(it, pos))
        row.setFixedHeight(112)
        h = QHBoxLayout(row)
        h.setContentsMargins(12, 12, 12, 12)
        h.setSpacing(12)
        key = self._dl_key(it)
        row._asset_key = key
        review = self._review(it)
        cb = QCheckBox()
        row._asset_check = cb
        selection = row._selection_key = self._selection_key(it)
        cb.setChecked(selection in self._checked_keys)
        cb.toggled.connect(lambda checked: self._set_checked(selection, checked))
        cb.setToolTip("勾选后可核验、上传或下载")
        h.addWidget(cb)
        thumb = _ThumbLabel(lambda it=it: self._open_media_video(it))
        thumb.setFixedSize(96, 64)
        thumb.setAlignment(Qt.AlignCenter)
        thumb.setObjectName("assetThumbnail")
        thumb.setToolTip("双击播放视频")
        # 卡片与状态共用最近一次核对的快照。媒体实际打开时仍通过各自的安全读取入口。
        existing_media = it.get("media_files") or []
        local_imgs = [m["path"] for m in existing_media if m["type"] == "image"]
        local_img = next(
            (path for path in local_imgs
             if os.path.splitext(os.path.basename(path))[0].endswith("_封面")),
            None)
        if local_img is None and local_imgs:
            local_img = local_imgs[0]
        if local_img:
            row._asset_cover = Path(local_img)
            self._fill_local_thumb(thumb, local_img, 96, 64)
        elif it["cover_url"] and not review.blocked:
            self._fill_net_thumb(thumb, it["cover_url"], 96, 64)
        else:
            thumb.setText("无封面")
        h.addWidget(thumb)

        info = QVBoxLayout()
        info.setSpacing(4)
        full_title = it["title"] or "-"
        title_label = _ArchiveTitle(full_title)
        src_dir = (it.get("src_dir") or "").strip()
        title_label.setToolTip(f"{full_title}\n\n{src_dir or '(根目录)'}\n{os.path.basename(it['file_path'])}")
        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(title_label)
        badge = _asset_label(review.status, "assetBadge")
        tone = ("ok" if review.status == "已完整" else "conflict" if review.blocked else
                "gap" if review.needs_review else "plain")
        badge.setProperty("reviewTone", tone)
        badge.setToolTip(review.reason or review.kind)
        badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        header.addWidget(badge, 0, Qt.AlignVCenter)
        header.addStretch(1)
        info.addLayout(header)
        plat = asset_archive.platform_label(it["platform"])
        if it["platform"] == "bilibili" and "is_dynamic" in it:
            plat += " · 动态" if it["is_dynamic"] else " · 视频"
        author = (it.get("author") or "").strip() or "-"
        row._asset_index_suffix = f"  ·  {plat}  ·  @{author}"
        if it.get("video_id"):
            row._asset_index_suffix += f"  ·  {it['video_id']}"
        elif it.get("archive_conflict"):
            row._asset_index_suffix += "  ·  独立媒体组"
        row._asset_index_label = _asset_label(f"#{index}" + row._asset_index_suffix, elide=True)
        info.addWidget(row._asset_index_label)
        imgs = sum(1 for media in existing_media if media["type"] == "image")
        vids = sum(1 for media in existing_media if media["type"] == "video")
        media_parts = []
        if imgs or review.missing_covers:
            media_parts.append(f"图片 {imgs}")
        if vids or review.status == "缺少视频":
            media_parts.append(f"视频 {vids}")
        if review.status == "图片不完整":
            media_parts = [review.reason]
        facts = (review.reason or review.kind) if review.blocked else (
            f"播放 {_fmt(it['play_count'])}  ·  获赞 {_fmt(it['like_count'])}")
        if media_parts:
            facts += "  ·  " + " / ".join(media_parts)
        info.addWidget(_asset_label(facts, elide=True))
        day = it.get("date_part") or ""
        date = f"{day[:4]}-{day[4:6]}-{day[6:]}" if day else "日期未知"
        paths = {m["path"] for m in existing_media}
        paths.update(m["path"] for m in it.get("archive_copies") or ())
        paths.update(it.get("archive_records") or ())
        if it.get("file_path"):
            paths.add(it["file_path"])
        dirs = len({Path(path).parent for path in paths})
        location = f"{date}  ·  {dirs} 个目录 / {len(paths)} 个文件"
        if review.copies:
            location += f"（含 {review.copies} 份副本）"
        location += f"  ·  {src_dir or '根目录'}"
        location_label = _asset_label(location, elide=True)
        location_label.setToolTip(f"{location}\n单击查看作品详情，右键查看文件操作")
        info.addWidget(location_label)
        h.addLayout(info, 1)
        h.addLayout(self._archive_row_actions(it, review))
        return row

    def _archive_row_actions(self, it, review):
        """第一排只放当前下载动作，第二排始终保留上传和删除的位置。"""
        actions = QVBoxLayout()
        actions.setSpacing(6)
        repair = review.repair_label
        has_media = bool(it.get("media_files"))
        if review.missing_covers:
            download = _asset_action(repair, lambda: self._open_cover_review(it),
                                     tip="复核并生成这条作品缺失的封面，保留本地视频")
        else:
            force = not repair and (has_media or review.status == "纯文本")
            label = repair or ("重新下载" if has_media else "下载资源")
            tip = ("下载缺失的视频" if repair == "补视频" else
                   "补齐缺少的图片或实况视频，跳过已有文件" if repair else
                   "重新下载该作品的资源" if has_media else "下载这条作品的图片或视频")
            download = _asset_action(label, lambda: self._download_for_item(it, force=force), tip=tip)
            if self._download_blocked(it):
                download.setEnabled(False)
                download.setToolTip(review.reason or "当前作品没有可下载的资源")
        actions.addWidget(download)
        secondary_actions = QHBoxLayout()
        secondary_actions.setSpacing(12)
        upload = _asset_action("上传腾讯文档", lambda: self._upload_item_to_tcdoc(it),
                               tip="核验官方动态，确认后上传并读回校验")
        delete = _asset_action("删除", lambda: self._delete_item(it), danger=True,
                               tip="选择要删除的关联文件")
        if not asset_review.action_for(it, review, "上传"):
            upload.setEnabled(False)
            upload.setToolTip("当前平台不支持上传腾讯文档")
        if review.blocked:
            for button in (download, upload, delete):
                button.setEnabled(False)
                button.setToolTip(review.reason or "资源包仅供浏览")
        secondary_actions.addWidget(upload)
        secondary_actions.addWidget(delete)
        actions.addLayout(secondary_actions)
        return actions

    def _add_archive_redownload(self, menu, it):
        if self._review(it).repair_label and not self._download_blocked(it):
            menu.addAction("重新下载").triggered.connect(lambda: self._download_for_item(it, force=True))

    def _row_context_menu(self, it, global_pos):
        """行右键菜单：复制媒体/链接、打开本地数据文件（MD）/ 打开本地媒体文件——存在哪项才显示哪项。"""
        menu = QMenu(self)
        stem = os.path.splitext(it["file_path"])[0] if it.get("file_path") else ""
        md_path = (stem + ".md") if stem else ""
        media = [m for m in it.get("media_files", [])
                 if m.get("path") and os.path.exists(m["path"])]
        shown = False
        # 复制视频/媒体文件（本地存在才显示）
        if media:
            vids = [m["path"] for m in media if m.get("type") == "video"]
            if vids:
                menu.addAction("复制视频").triggered.connect(
                    lambda _=False, ps=vids: self._copy_files_to_clipboard(ps))
            elif len(media) == 1:
                menu.addAction("复制媒体文件").triggered.connect(
                    lambda _=False, p=media[0]["path"]: self._copy_files_to_clipboard([p]))
            else:
                sub = menu.addMenu(f"复制媒体文件（{len(media)} 个）")
                for m in media:
                    icon = {"image": "", "video": ""}.get(m.get("type"), "")
                    sub.addAction(icon + os.path.basename(m["path"])).triggered.connect(
                        lambda _=False, p=m["path"]: self._copy_files_to_clipboard([p]))
                sub.addSeparator()
                sub.addAction("复制全部").triggered.connect(
                    lambda _=False: self._copy_files_to_clipboard([m["path"] for m in media]))
            shown = True
        url = (it.get("video_url") or "").strip()
        if url:
            menu.addAction("复制视频链接").triggered.connect(
                lambda _=False: (QApplication.clipboard().setText(url),
                                 self.app.toast("已复制视频链接", "success")))
            menu.addAction("打开链接").triggered.connect(
                lambda _=False: QDesktopServices.openUrl(QUrl(url)))
            shown = True
        elif (it.get("raw_url") or "").strip():
            raw = it.get("raw_url").strip()
            menu.addAction("打开链接").triggered.connect(
                lambda _=False: QDesktopServices.openUrl(QUrl(raw)))
            shown = True
        if shown:
            menu.addSeparator()
        if md_path and os.path.exists(md_path):
            menu.addAction("打开数据文件（MD）").triggered.connect(
                lambda _=False, p=md_path: os.startfile(p))  # noqa: PTH110
            shown = True
        if media:
            if len(media) == 1:
                menu.addAction("打开媒体文件").triggered.connect(
                    lambda _=False, p=media[0]["path"]: os.startfile(p))  # noqa: PTH110
            else:
                sub = menu.addMenu(f"打开媒体文件（{len(media)} 个）")
                for m in media:
                    icon = {"image": "", "video": ""}.get(m.get("type"), "")
                    name = os.path.basename(m["path"])
                    sub.addAction(icon + name).triggered.connect(
                        lambda _=False, p=m["path"]: os.startfile(p))  # noqa: PTH110
                sub.addSeparator()
                sub.addAction("打开媒体所在文件夹").triggered.connect(
                    lambda _=False: os.startfile(os.path.dirname(media[0]["path"])))  # noqa: PTH110
            shown = True
        if not shown:
            menu.addAction("（该条目没有本地 MD / 媒体文件）").setEnabled(False)
        menu.addSeparator()
        menu.addAction("作品详情…").triggered.connect(lambda: self._show_detail(it))
        refresh = menu.addAction("刷新此条")
        refresh.setToolTip("重新核对本条记录、媒体和归属并保存索引，不下载资源")
        key = self._dl_key(it)
        refresh.setEnabled(not (self._collected_loading or self._collected_pending
                                or key in self._archive_reserved or key in self._cover_busy
                                or self._dl_state.get(key) == "downloading" or self._cover_scanning))
        refresh.triggered.connect(lambda: self._refresh_archive_entry(it))
        if self._review(it).blocked:
            menu.exec(global_pos)
            return
        self._add_archive_redownload(menu, it)
        if asset_review.action_for(it, self._review(it), "上传"):
            menu.addAction("上传到腾讯文档（官方动态）").triggered.connect(
                lambda _=False, e=it: self._upload_item_to_tcdoc(e))
        menu.addSeparator()
        key = self._dl_key(it)
        if self._download_blocked(it):
            menu.addAction("解除下载限制（允许下载）").triggered.connect(
                lambda _=False, k=key: self._unset_no_dl(k))
        else:
            menu.addAction("标记为不可下载").triggered.connect(
                lambda _=False, k=key: self._set_no_dl_manual(k))
        menu.exec(global_pos)

    def _refresh_archive_entry(self, item):
        if not self._archive_ready():
            return
        key = self._dl_key(item)
        if (key in self._archive_reserved or key in self._cover_busy or self._cover_scanning
                or self._dl_state.get(key) == "downloading"):
            self.app.toast("此条仍在下载或补图，完成后可刷新", "info")
            return
        self._refresh_collected(keep_page=True, entry_path=item["file_path"])

    def _archive_ready(self):
        if self._search_timer.isActive():
            self._search_timer.stop()
            self._apply_search()
        ready = (self._view_mode == "entries" and not self._collected_view_error
                 and not getattr(self, "_collected_loading", False)
                 and not getattr(self, "_collected_pending", None)
                 and self._loaded_view_scope == self._collected_scope())
        if not ready:
            self.app.toast("请等当前目录核对完成后再操作", "info")
        return ready

    def _archive_plan(self, operation, single=None):
        if not self._archive_ready():
            return [], []
        items = [it for it in self._collected_all_items
                 if (it is single if single is not None else self._selection_key(it) in self._checked_keys)]
        if not items:
            self.app.toast("请先勾选当前筛选结果中的作品", "info")
            return [], []
        busy = {k for k, v in self._dl_state.items() if v == "downloading"}
        busy.update(self._archive_reserved)
        return asset_review.selection_plan(items, operation, self._review, busy, self._cover_busy)

    def _archive_targets(self, operation, single=None):
        todo, skipped = self._archive_plan(operation, single)
        if skipped:
            reasons = Counter(reason for _, reason in skipped)
            summary = "，".join(f"{k} {v} 条" for k, v in reasons.most_common(3))
            self.app.toast(f"可{operation} {len(todo)} 条，跳过 {len(skipped)} 条（{summary}）", "info")
        return [it for it, _ in todo]

    def _upload_item_to_tcdoc(self, it):
        items = self._archive_targets("上传", it)
        if items:
            self._review_tcdoc(items, single=True)

    def _batch_tcdoc_checked(self, *, check_only=False):
        items = self._archive_targets("核验" if check_only else "上传")
        if items:
            self._review_tcdoc(items, check_only=check_only)

    def _batch_cover_checked(self):
        self._open_cover_review()

    def _open_cover_review(self, single=None):
        """单条与批量共用复核窗口。点击卡片只处理当前作品，不改动批量勾选。"""
        if self._view_mode != "entries" or self._cover_scanning:
            return
        items = self._archive_targets("补封面", single)
        if not items:
            return
        existing = getattr(self, "_cover_dialog", None)
        if existing is not None:
            from shiboken6 import isValid
            if isValid(existing):
                self.app.toast("已有补封面清单，切换作品前请先关闭该窗口", "info")
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return
        from gui_qt.pages.cover_maker import cover_template_snapshot
        pages = getattr(self.app, "pages", None)
        page = pages.get("cover_maker") if isinstance(pages, dict) else None
        template = cover_template_snapshot(page)
        if not str(template.get("bg") or ""):
            self.app.toast("请先在封面制作页选择底图，再补封面", "warning")
            return
        snapshot = [dict(it, media_files=list(it.get("media_files") or [])) for it in items]
        template_copy = dict(template)
        self._cover_scanning = True

        def done(result, error):
            self._cover_scanning = False
            if error:
                self.app.toast("补封面扫描失败，请检查导出目录后重试", "error")
                return
            root, rows, discovered = result
            if discovered:
                self._apply_video_covers(discovered)
            if not rows:
                self.app.toast("所选作品没有可用的本地视频文件", "info")
                return
            label = (f"当前作品 · {len(rows)} 个视频" if single is not None else
                     f"资源归档勾选 · {len(items)} 个作品 / {len(rows)} 个视频")
            from gui_qt.cover_automation_dialog import CoverAutomationDialog
            dialog = CoverAutomationDialog(
                template_copy, self,
                preset={"root": root, "rows": rows, "label": label})
            dialog.covers_generated.connect(self._apply_video_covers)
            self._cover_dialog = dialog
            dialog.show()

        run_bg(lambda: scan_archive_covers(snapshot), done)

    def _review_tcdoc(self, items, *, check_only=False, single=False):
        from toolbox.tcdoc import single_upload
        if self._tcdoc_preparing:
            self.app.toast("正在核验或上传，请等待本次任务结束", "info")
            return
        if self._view_mode != "entries":
            return
        if len(items) > single_upload.MAX_SELECTION:
            self.app.toast(f"请分批勾选，每次最多核验 {single_upload.MAX_SELECTION} 条作品", "info")
            return
        # 固定点击时的筛选结果与媒体清单，后续切页、刷新或重新勾选都不扩大提交范围。
        entries = [dict(it) for it in items]
        for entry in entries:
            entry.pop("archive_copies", None)
            entry.pop("archive_records", None)
            if isinstance(entry.get("media_files"), list):
                entry["media_files"] = [dict(m) if isinstance(m, dict) else m for m in entry["media_files"]]
        self._tcdoc_preparing = True
        self._set_batch_enabled(True)
        stop = threading.Event()
        dialog = QProgressDialog("正在核验官方动态…", "停止", 0, 0, self)
        dialog.setWindowTitle("核验选中" if check_only else "上传到腾讯文档")
        dialog.setMinimumWidth(420)
        dialog.setMinimumDuration(0)
        dialog.canceled.connect(stop.set)
        dialog.show()
        verified = 0
        finished = False

        def finish():
            nonlocal finished
            finished = True
            dialog.hide()
            dialog.deleteLater()
            self._tcdoc_preparing = False
            self._set_batch_enabled(self._view_mode == "entries")

        def update(text):
            if not finished and not stop.is_set():
                dialog.setLabelText(text)

        def emit(event):
            nonlocal verified
            phase = event.get("phase")
            if phase == "readback" and event.get("verified"):
                verified += 1
            messages = {"refresh": "正在执行同步前刷新…", "checking": "正在核验官方动态…",
                        "preview": "正在复核云端记录…", "image_uploaded": "正在上传图片…",
                        "record_created": "已写入，正在读回核验…", "readback": f"已核验新增 {verified} 条"}
            if phase == "refresh" and event.get("step"):
                messages[phase] = f"同步前刷新 · {event['step']}…"
            if phase == "preparing":
                messages[phase] = f"正在检查作品和图片 {event['current']} / {event['total']}…"
            if phase in messages:
                common.post_to_main(update, messages[phase])

        def prepare():
            return single_upload.review_entries(entries, check_only=check_only, single=single,
                                                cancel=stop.is_set, emit=emit)

        def done(receipt, err):
            finish()
            if err or not receipt:
                title = "已停止上传" if stop.is_set() else "上传未完成"
                QMessageBox.warning(self, title, f"已读回核验 {verified} 条。{_upload_error(err)}\n"
                                    "请先核验选中作品，确认云端结果后再操作。")
                return
            added = receipt["added"]
            if any(not item.get("verified") for item in added):
                QMessageBox.warning(self, "读回未通过", "请先核对官方动态表，再决定是否重新上传。")
                return
            summary = f"新增并核验 {len(added)} 条，跳过 {len(entries) - len(added)} 条"
            if receipt.get("created_options"):
                summary += f"，新增 {sum(map(len, receipt['created_options'].values()))} 个下拉选项"
            if receipt.get("comment_image_failures"):
                summary += f"，{receipt['comment_image_failures']} 张评论区图片未上传"
            if receipt.get("bypass"):
                summary += "。本次使用已有快照，请核对云端记录"
            self.app.toast(summary, "success" if added else "info")

        def prepared(review, err):
            if err or not review or stop.is_set():
                finish()
                if stop.is_set():
                    self.app.toast("已停止核验，未上传作品", "info")
                else:
                    QMessageBox.warning(self, "核验未完成", _upload_error(err) + "\n本次未上传作品。")
                return
            dialog.hide()
            window = _UploadReviewDialog(self, review)
            if not review.count:
                finish()
                window.setAttribute(Qt.WA_DeleteOnClose)
                window.show()
                return
            accepted = window.exec() == QDialog.Accepted
            approved = window.allow_options is not None and window.allow_options.isChecked()
            window.deleteLater()
            if not accepted:
                finish()
                return
            dialog.setLabelText("正在复核并上传，停止后会先核验当前记录…")
            dialog.show()

            def work():
                return review.submit(confirmed=True, allow_new_options=approved, emit=emit)

            if run_bg(work, done, owner=self) is None:
                done(None, "上传任务未启动，请重试")

        if run_bg(prepare, prepared, owner=self) is None:
            prepared(None, "核验任务未启动，请重试")

    def _set_no_dl_manual(self, key):
        """用户手动标记某条目不可下载（持久化 + 行级刷新）。"""
        self._no_dl["manual"].add(key)
        self._no_dl["auto"].discard(key)
        self._no_dl["allow"].discard(key)
        _save_no_dl(self._no_dl)
        self.app.toast("已标记为不可下载（右键行可解除限制）", "info")
        self._refresh_flagged_rows(key)

    def _unset_no_dl(self, key):
        """解除不可下载限制：移除标记并写入 allow 豁免（之后扫描不再自动加回）。"""
        self._no_dl["auto"].discard(key)
        self._no_dl["manual"].discard(key)
        self._no_dl["allow"].add(key)
        _save_no_dl(self._no_dl)
        self.app.toast("已解除下载限制，该条目可重新下载", "success")
        self._refresh_flagged_rows(key)

    def _refresh_flagged_rows(self, key):
        """只更新标记变化条目；筛选归属变化时复用其余卡片补位。"""
        for it in self._disk_items:
            if self._dl_key(it) == key:
                self._refresh_item_row(it)
                break

    def _open_media_video(self, it):
        """双击缩略图：优先播放本地视频文件，无则打开链接。"""
        try:
            vid_path = next((m["path"] for m in it.get("media_files", [])
                             if m["type"] == "video"), None)
            if vid_path and os.path.exists(vid_path):
                os.startfile(vid_path)  # noqa: PTH110 — Windows 系统播放器
                return
            url = it.get("video_url") or it.get("raw_url") or ""
            if url:
                QDesktopServices.openUrl(QUrl(url))
            else:
                self.app.toast("该条目无本地视频，也没有可打开的链接", "info")
        except Exception as e:
            self.app.toast(f"打开失败: {e}", "error")

    def _dl_key(self, it):
        """条目的下载状态键（唯一标识一个资产）。"""
        return it.get("file_path") or it.get("video_id") or it.get("title", "")

    @staticmethod
    def _item_has_video(it) -> bool:
        """非抖音/B站条目是否有视频源（决定路由到视频下载还是图片下载）。

        微博视频条目的 video_url 常是 m.weibo.cn/detail 网页链接，
        真直链藏在 raw_data（page_info.media_info 或 fid playinfo 顶层），
        需静态检查 raw_data 判断；小红书/快手等平台 video_url 已是直链。
        例外：小红书账号获取条目的「链接」是笔记页链接（视频流在页内，
        非直链、raw_data 为空），也按视频条目处理 → 视频下载路径里
        下载前重新解析笔记页拿新鲜直链（同抖音时效直链模式）。
        """
        from media_downloader import _is_direct_media_url
        if _is_direct_media_url(it.get("video_url") or ""):
            return True
        if it.get("platform") == "xiaohongshu":
            if "xiaohongshu.com" in (it.get("video_url") or "") \
                    or "xiaohongshu.com" in (it.get("raw_url") or ""):
                return True
        raw = it.get("raw_data")
        if isinstance(raw, dict) and raw:
            return AssetPage._raw_has_video(raw)
        # 列表条目 raw_data 未随缓存加载（「原始数据」占 json 体积 95% 不进索引），
        # 用建索引时算好的 _raw_video 标记，判定口径与 _raw_has_video 完全一致
        if "_raw_video" in it:
            return bool(it.get("_raw_video"))
        return False

    @staticmethod
    def _item_known_video(it) -> bool:
        """确知条目有视频源（直链或 raw 里带视频流），用于完整度判定。

        与 _item_has_video 的区别：小红书笔记页链接可能是图文也可能是视频，
        仅凭链接不能断言「必须有本地视频」，否则图集已下全仍被判不完整。
        """
        from media_downloader import _is_direct_media_url
        if _is_direct_media_url(it.get("video_url") or ""):
            return True
        raw = it.get("raw_data")
        if isinstance(raw, dict) and raw:
            return AssetPage._raw_has_video(raw)
        return bool(it.get("_raw_video"))

    def _ensure_raw(self, it) -> dict:
        """按需加载条目的「原始数据」（索引缓存不存它，下载/详情才需要）。"""
        raw = it.get("raw_data")
        if isinstance(raw, dict) and raw:
            return raw
        # 列表、分页与下载会共享条目对象，不将下载用的整份原始响应写回列表。
        try:
            raw = CollectedRecordReader().read(it["file_path"]).get("原始数据")
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _item_is_text_only(self, it) -> bool:
        """纯文本条目：无任何可下载媒体源（无视频源、无图片/live、本地无媒体文件）。

        微博生日/活动自动帖的封面是 pc.us.sinaimg.cn 下的卡片占位图，
        不能算作可下载媒体；这类条目按纯文本处理，避免列表里出现
        「下载资源」按钮、点下去才提示无图可下。
        """
        if it.get("media_files"):
            return False
        vid = str(it.get("video_id") or "")
        plat = it.get("platform", "")
        if plat == "douyin" and vid:
            return False
        if plat == "bilibili" and ((vid and not it.get("is_dynamic")) or it.get("_archive_av")):
            return False
        if self._item_has_video(it):
            return False
        cover = (it.get("cover_url") or "").strip()
        placeholder = plat == "weibo" and "pc.us.sinaimg.cn" in cover
        if cover and not placeholder:
            return False
        # 索引缓存里已有预期图片/live 数（建索引时读 *_raw.json 算好）→ 直接用
        if "_pic_n" in it or "_live_n" in it:
            return not it.get("_pic_n") and not it.get("_live_n")
        try:
            pics, lives = self._extract_pic_urls(it)
        except Exception:
            pics, lives = [], []
        return not pics and not lives

    def _download_blocked(self, item):
        review = self._review(item)
        return (review.blocked or review.status == "手动不可下载"
                or item.get("platform") not in asset_review.MEDIA_PLATFORM_NAMES
                or (review.status == "纯文本" and self._dl_key(item) not in self._no_dl["allow"]))

    def _dl_threads(self, quiet: bool) -> int:
        """单条下载的线程数：批量模式条目间已并发（每条内部单流防请求风暴）；
        单条点击取「线程」下拉的值（图片并行下 / 大视频 IDM 分段）。"""
        if quiet:
            return 1
        try:
            return max(1, int(self.batch_thread_sel.currentText()))
        except (ValueError, RuntimeError, AttributeError):
            return 4

    def _download_for_item(self, it, force=False, on_finished=None, quiet=False,
                           sub_bridge=None, cancel_ev=None):
        """按平台下载（防重复点击：下载中/已完成分别提示；force=True 强制重下）。

        quiet=True（批量）：sub_bridge 上报当前文件进度给总进度条，cancel_ev 联动取消。
        """
        key = self._dl_key(it)
        if self._download_blocked(it) or ((force or not quiet) and (not self._archive_ready()
                or not any(row is it for row in self._collected_all_items))):
            self.app.toast("当前作品没有可用的下载任务", "warning")
            if on_finished:
                on_finished()
            return
        state = self._dl_state.get(key)
        if state == "downloading" or key in self._archive_reserved or key in self._cover_busy:
            self.app.toast("该作品正在排队、下载或补封面，请稍后再试", "warning")
            if on_finished:
                on_finished()
            return
        # 旧的完成标记只说明下载过。缺图不重下视频，也不改变单条「重新下载」。
        if not force and self._review(it).missing_covers:
            files = [m for m in it.get("media_files") or [] if os.path.isfile(m["path"])]
            requests = missing_covers([{**it, "media_files": files}])
            if requests:
                self._dl_state[key] = "downloading"

                def covers_done(completed, err):
                    ok = not err and len(completed or {}) == len(requests)
                    self._dl_state[key] = "done" if ok else None
                    if completed:
                        self._apply_video_covers(completed)
                    if on_finished:
                        on_finished()

                cancelled = cancel_ev.is_set if cancel_ev is not None else None
                run_bg(lambda: backfill_covers(requests, cancelled=cancelled), covers_done)
                return
            # 视频已移动或封面来源失效时，绝不把只补图的任务切换为下载视频。
            self._dl_state[key] = None
            if on_finished:
                on_finished()
            return
        if not force and not asset_review.action_for(it, self._review(it), "下载"):
            if on_finished:
                on_finished()
            return
        self._dl_state[key] = "downloading"
        plat = it.get("platform", "")
        # 已知图集缺项时沿用原图与实况清单，避免按平台或笔记链接误入视频下载。
        if not force and self._review(it).status == "图片不完整":
            self._download_images_for_item(it, on_finished=on_finished, quiet=quiet, force=False,
                                           sub_bridge=sub_bridge, cancel_ev=cancel_ev)
        elif plat == "bilibili":
            self._download_bilibili_item(it, on_finished=on_finished, quiet=quiet, force=force,
                                         sub_bridge=sub_bridge, cancel_ev=cancel_ev)
        elif plat == "douyin" or (plat not in ("bilibili",) and self._item_has_video(it)):
            # 视频条目统一走视频下载（微博视频/小红书/快手等直链平台）；
            # 微博视频曾误入图片分支（download_videos=False）→ 只下封面不下视频
            self._download_video_item(it, on_finished=on_finished, quiet=quiet,
                                      sub_bridge=sub_bridge, cancel_ev=cancel_ev)
        else:
            self._download_images_for_item(it, on_finished=on_finished, quiet=quiet, force=force,
                                           sub_bridge=sub_bridge, cancel_ev=cancel_ev)

    def _refresh_rows_for(self, items, new_paths=None):
        """下载回执只更新对应条目，空产出也不回退到全盘扫描。"""
        if getattr(self, "_view_mode", "entries") != "entries":
            return
        if new_paths:
            self._acknowledge_archive_files(path for path, _ in new_paths)
        by_key = {self._dl_key(it): it for it in self._disk_items}
        for item in items:
            target = by_key.get(self._dl_key(item))
            if target is None:
                continue  # 已换来源或条目已删除，不刷新无关页面。
            target["media_files"] = merge_asset_media(target, new_paths)
            self._refresh_item_row(target)
        self._persist_collected_view()

    def _persist_collected_view(self):
        """回执立即显示，短时间多次变动合并为一次后台保存。"""
        self._receipt_save_pending = True
        if not self._receipt_save_timer.isActive():
            self._receipt_save_timer.start()

    def _flush_collected_view(self):
        if not self._receipt_save_pending or self._receipt_save_running:
            return
        if self._collected_loading:
            return  # 核对任务收尾后保存，避免旧快照覆盖新清单。
        scope = self._loaded_view_scope
        if self._collected_view_error or not scope or not scope[1].startswith("entries:"):
            return
        from copy import deepcopy
        self._receipt_save_timer.stop()
        self._receipt_save_pending = False
        self._receipt_save_running = True
        self._loaded_view_items = self._disk_items
        items = [deepcopy({k: v for k, v in it.items() if k != "raw_data"}) for it in self._disk_items]
        metadata = deepcopy(self._loaded_view_metadata)

        def done(saved, err):
            self._receipt_save_running = False
            if err or not saved:
                self.app.toast("索引保存失败，本次变更尚未保存，请点击刷新重试", "error")
            pending, self._collected_pending = self._collected_pending, None
            if pending is not None and not self._disposed:
                self._refresh_collected(*pending[:3], rebuild=pending[3], directories=pending[4],
                                        entry_path=pending[5], recent=pending[6], automatic=pending[7])
            if self._receipt_save_pending:
                self._flush_collected_view()
            self._refresh_latest_on_enter()

        try:
            run_bg(lambda: asset_index.save_view(scope[0], items, scope[1], metadata), done)
        except RuntimeError:
            done(False, "asset_index_start_failed")

    def _refresh_item_row(self, it) -> bool:
        """单条下载完成后的行级刷新：只换这一张卡片，不整页重渲染（滚动不跳底）。

        条目 dict 已就地补全 media_files；按当前筛选判断它是否仍在列表：
        仍在 → 原位换行；被筛掉（如「未下载」下刚下完）→ 移出并保滚动位置重排。
        返回 False 表示条目不在当前数据源，不改动当前页面。
        """
        if getattr(self, "_view_mode", "entries") != "entries":
            return False
        if not any(x is it for x in self._disk_items):
            return False
        self._archive_reviews.pop(id(it), None)
        plat = self.plat_sel.currentData()
        status = self.status_sel.currentText()
        desc = self._time_desc
        kw = (self._search_var or "").strip().casefold()
        matches = bool(self._apply_item_filters([it], plat, status, desc, kw))
        idx = next((i for i, x in enumerate(self._collected_all_items) if x is it), None)
        if idx is None:
            if not matches:
                return True
            # 下载或补图后首次符合筛选，重算清单并保留滚动位置。
            self._collected_all_items = self._apply_item_filters(
                self._disk_items, plat, status, desc, kw)
            self._sync_collected_rows(changed_keys={self._dl_key(it)})
            return True
        if matches:
            self._sync_select_all()
            self._replace_collected_row(idx, it)
            return True
        del self._collected_all_items[idx]
        self._refresh_after_row_removed(idx)
        return True

    def _refresh_after_row_removed(self, idx):
        """移出后按稳定键复用其余卡片，只新增补位行。"""
        self._sync_collected_rows()

    def _sync_collected_rows(self, changed_keys=()):
        """重排当前页已有卡片；未变化条目不重建、不重复加载缩略图。"""
        if getattr(self, "_collected_rendering", False):
            return
        lay = self.collected_layout
        total = len(self._collected_all_items)
        if not total:
            self._collected_page = 1
            self._render_collected_batch()
            self.collected_scroll.verticalScrollBar().setValue(0)
            return
        total_pages = (total + BATCH - 1) // BATCH
        page = min(max(1, self._collected_page), total_pages)
        self._collected_page = page
        start = (page - 1) * BATCH
        self._sync_select_all()
        desired = self._collected_all_items[start:start + BATCH]
        keys = {self._selection_key(it) for it in desired}
        changed_keys = set(changed_keys)
        bar = self.collected_scroll.verticalScrollBar()
        bar_pos = bar.value()
        old_spin = self._collected_pager_spin
        if old_spin is not None:
            try:
                old_spin.blockSignals(True)
            except RuntimeError:
                pass
            self._collected_pager_spin = None
        reusable = {}
        self._collected_rendering = True
        try:
            while lay.count():
                layout_item = lay.takeAt(0)
                widget = layout_item.widget()
                if widget is None:
                    continue
                key = getattr(widget, "_selection_key", None)
                if (isinstance(widget, _RowWidget) and key in keys
                        and widget._asset_key not in changed_keys):
                    reusable[key] = widget
                else:
                    widget.hide()
                    widget.setParent(None)
                    widget.deleteLater()
            for index, it in enumerate(desired, start + 1):
                widget = reusable.get(self._selection_key(it))
                if widget is None:
                    widget = self._make_collected_row(it, index)
                else:
                    widget._asset_index_label.setText(f"#{index}" + widget._asset_index_suffix)
                lay.addWidget(widget)
            lay.addWidget(self._make_pager(total, page, total_pages))
            lay.addStretch(1)
        finally:
            self._collected_rendering = False
        QTimer.singleShot(0, lambda: self._restore_scroll_pos(bar_pos))

    def _replace_collected_row(self, idx, it):
        """把列表第 idx 条对应的已渲染卡片原地替换（页码与滚动位置不变）。"""
        lay = self.collected_layout
        total = len(self._collected_all_items)
        total_pages = (total + BATCH - 1) // BATCH if total else 1
        self._collected_page = min(max(1, self._collected_page), total_pages)
        pos = idx - (self._collected_page - 1) * BATCH
        if pos < 0 or pos >= BATCH or pos >= lay.count():
            return
        old = lay.itemAt(pos).widget()
        if not isinstance(old, _RowWidget):
            return
        bar_pos = self.collected_scroll.verticalScrollBar().value()
        lay.insertWidget(pos, self._make_collected_row(it, idx + 1))
        old.hide()
        old.setParent(None)
        old.deleteLater()
        QTimer.singleShot(0, lambda: self._restore_scroll_pos(bar_pos))

    @staticmethod
    def _selection_key(it):
        # 无本地路径时也不能让不同平台的同名作品或相同数字 ID 互相勾选。
        return it.get("file_path") or (it.get("platform"), it.get("video_id"),
                                       it.get("raw_url") or it.get("video_url"),
                                       it.get("publish_time"), it.get("title"))

    def _sync_select_all(self):
        items = self._collected_all_items
        if self._view_mode == "entries":
            text = self._archive_summary_text(items)
            self.archive_summary.setText(text)
            self.archive_summary.setToolTip(text)
            self.review_btn.setText("全部状态" if self.status_sel.currentText() == "待整理" else "待整理")
        checked = (bool(items) and len(self._checked_keys) >= len(items)
                   and all(self._selection_key(it) in self._checked_keys for it in items))
        blocked = self.select_all_cb.blockSignals(True)
        self.select_all_cb.setChecked(checked)
        self.select_all_cb.blockSignals(blocked)

    def _set_checked(self, key, checked):
        if checked:
            self._checked_keys.add(key)
        else:
            self._checked_keys.discard(key)
        self._sync_select_all()

    def _toggle_select_all(self, state):
        """全选/取消：对所有筛选后的条目生效（含懒加载未渲染的）。"""
        if not self._archive_ready():
            self._sync_select_all()
            return
        keys = {self._selection_key(it) for it in self._collected_all_items}
        if bool(state):
            self._checked_keys.update(keys)
        else:
            self._checked_keys.difference_update(keys)
        self._sync_select_all()
        for index in range(self.collected_layout.count()):
            row = self.collected_layout.itemAt(index).widget()
            check = getattr(row, "_asset_check", None)
            if check is not None:
                blocked = check.blockSignals(True)
                check.setChecked(row._selection_key in self._checked_keys)
                check.blockSignals(blocked)

    def _batch_download_checked(self):
        """并发批量下载所有勾选条目（线程数下拉）：仅初次下载（本地无媒体）或
        媒体不完整的才下载；已完整的直接跳过；部分图片缺失时下载内部会自动
        跳过已存在文件只补缺。进度走全局下载浮窗（每条目一个进度槽）。"""
        todo = self._archive_targets("下载")
        n = len(todo)
        if not n:
            return
        try:
            threads = max(1, min(int(self.batch_thread_sel.currentText()), n))
        except (ValueError, RuntimeError):
            threads = max(1, min(4, n))

        cancel_ev = threading.Event()
        from gui_qt.download_float import get_float
        card = get_float().add_batch("资产管理", total=n, threads=threads,
                                     cancel_cb=cancel_ev.set)

        # 调度器（全部在主线程跑：_launch 由按钮触发，_one_done 由 run_bg 的
        # done 回调触发，_download_for_item 的同步短路路径也在主线程）
        self._archive_reserved.update(self._dl_key(it) for it in todo)
        st = {"active": 0, "done": 0, "next": 0, "finished": False, "ok": 0}
        bridges = {}  # name -> _ProgressBridge（防 GC + 完成后释放）

        def _launch():
            if st["finished"]:
                return
            if cancel_ev.is_set() and not st["active"]:
                _all_done()
                return
            while (not cancel_ev.is_set() and st["active"] < threads
                   and st["next"] < n):
                it = todo[st["next"]]
                i = st["next"] + 1
                st["next"] += 1
                key = self._dl_key(it)
                self._archive_reserved.discard(key)
                title = (it.get("title") or it.get("date_part") or "")[:32]
                name = f"{i}. {title}" if title else f"条目 {i}"
                bridge = _ProgressBridge()
                bridges[name] = bridge

                def on_sub(done_b, total_b, _fname, nm=name):
                    # 字节进度（视频流 MB）与文件计数（图片张数）都映射到该槽位进度条
                    card.handle_event("bytes", nm, done_b, total_b)

                bridge.updated.connect(on_sub)

                def _one_done(nm=name, k=key):
                    bridges.pop(nm, None)
                    st["active"] -= 1
                    st["done"] += 1
                    # 下载链 done() 在回调前已写 _dl_state：done=成功，None=失败/取消
                    ok = self._dl_state.get(k) == "done"
                    st["ok"] += int(ok)
                    card.handle_event("done", nm, ok)
                    if cancel_ev.is_set() or st["done"] >= n:
                        if not st["active"]:
                            _all_done()
                    elif not st.get("starting"):
                        # 同步回调由外层循环继续，避免连续跳过时递归。
                        _launch()

                st["active"] += 1
                card.handle_event("start", name)
                st["starting"] = True
                try:
                    self._download_for_item(it, force=False, on_finished=_one_done,
                                            quiet=True, sub_bridge=bridge,
                                            cancel_ev=cancel_ev)
                except Exception:
                    if name in bridges:
                        self._dl_state[key] = None
                        _one_done()
                    else:
                        raise
                finally:
                    st["starting"] = False

        def _all_done():
            if st["finished"]:
                return  # 取消时每个在途条目都会走到这：只汇总一次，防重复 toast/刷新
            st["finished"] = True
            self._archive_reserved.difference_update(self._dl_key(it) for it in todo[st["next"]:])
            if cancel_ev.is_set():
                message = f"已取消，成功 {st['ok']} / {n} 条"
            else:
                message = f"批量下载成功 {st['ok']} 条，未完成 {n - st['ok']} 条"
            card.finish(message)
            self.app.toast(message, "success" if st["ok"] == n else "warning")
        _launch()

    def _download_bilibili_item(self, it, on_finished=None, quiet=False, force=False,
                                sub_bridge=None, cancel_ev=None):
        """B站分发：图文动态→图片；视频动态(AV)/BV号→视频。

        quiet=True（批量）：视频流字节进度上报 sub_bridge（总进度条显示），cancel_ev 联动取消。
        """
        vid = it.get("video_id", "")
        dtype = self._bili_dynamic_type(it)

        # 图文动态：下载图片（不能套视频下载模式）
        if dtype == "draw":
            self._download_images_for_item(it, on_finished=on_finished, quiet=quiet, force=force,
                                           sub_bridge=sub_bridge, cancel_ev=cancel_ev)
            return
        # 视频动态：从 archive.bvid 取真实 BV 号
        if dtype == "av":
            bvid = av_bvid(it)
            if bvid:
                vid = bvid
        # 仍是 dyn_ 且拿不到 BV 号 → 退化为图片（封面兜底）
        if not vid or vid.startswith("dyn_"):
            self._download_images_for_item(it, on_finished=on_finished, quiet=quiet, force=force,
                                           sub_bridge=sub_bridge, cancel_ev=cancel_ev)
            return

        cancel_ev = cancel_ev or threading.Event()
        bridge = _ProgressBridge()
        card = None
        if not quiet:
            th = self._dl_threads(quiet)
            from gui_qt.download_float import get_float
            card = get_float().add_batch(
                f"资产 · {(it.get('title') or 'B站视频')[:24]}", threads=th,
                cancel_cb=cancel_ev.set)
            # 手动声明 segments 模式：B站链路是视频流+音频流（自带 IDM 分段），
            # 不走 download_media 的 plan 事件，浮窗按分段条 + N 线程显示
            card.handle_event("plan", "segments", 1, th)
            card.handle_event("start", (it.get("title") or vid)[:40])

            def on_prog(done_n, total_n, name):
                card.handle_event("bytes", name or "视频流", int(done_n), int(total_n))

            bridge.updated.connect(on_prog)
        elif sub_bridge is not None:
            bridge = sub_bridge  # 批量模式：进度上报给总进度条

        def work():
            from auth import get_cookie
            from toolbox.config_manager import get_export_subdir
            out_dir = str(get_export_subdir("video_data"))
            return download_video(
                it, qn=quality_to_qn(common.CURRENT_QUALITY),
                cookie=get_cookie("bilibili") or "", out_dir=out_dir,
                threads=self._dl_threads(quiet),
                progress_cb=lambda d, t: bridge.emit_progress(int(d), int(t), "视频流"),
                seg_progress_cb=(lambda i, d, t: card.handle_event("seg", int(i), int(d), int(t)))
                if card is not None else None,
            )

        def done(result, err):
            ok = (err is None) and bool(result) and os.path.exists(result)
            if card is not None:
                card.handle_event("done", (it.get("title") or vid)[:40], ok)
                card.finish("B站视频已下载" if ok else "B站视频下载失败/取消")
            paths = []
            if err:
                self._dl_state[self._dl_key(it)] = None  # 失败可重试
                self.app.toast(f"下载失败: {str(err)[:60]}", "error")
            elif result:
                self._dl_state[self._dl_key(it)] = "done"
                stem = os.path.splitext(result)[0]
                cover_ok = False
                for e in (".jpg", ".jpeg", ".png", ".webp"):
                    if os.path.exists(stem + e):
                        cover_ok = True
                        paths.append((stem + e, "封面"))
                        break
                if os.path.exists(result):
                    paths.append((result, "视频"))
                self.app.toast("已下载 B站视频" + ("（含封面）" if cover_ok else ""),
                               "success")
            self._refresh_rows_for([it], new_paths=paths)
            if on_finished:
                on_finished()

        self.app.toast("开始下载 B站视频...", "info")
        run_bg(work, done)

    def _bili_dynamic_type(self, it) -> str:
        return dynamic_type(it)

    def _download_video_item(self, it, on_finished=None, quiet=False, sub_bridge=None, cancel_ev=None):
        """抖音：直链有时效性（过期 403），下载前用 video_id 重新解析拿新直链。

        quiet=True 时不弹单条进度框，字节进度上报 sub_bridge（批量总进度条显示），
        cancel_ev 联动批量取消；完成后回调 on_finished 续下一条。
        """
        vurl = it.get("video_url", "")
        vid = it.get("video_id", "")
        if not vurl and not vid:
            self.app.toast("此条目无视频链接", "warning")
            if on_finished:
                on_finished()
            return

        cancel_ev = cancel_ev or threading.Event()
        bridge = _ProgressBridge()
        card = None
        if not quiet:
            th = self._dl_threads(quiet)
            from gui_qt.download_float import get_float
            # 不传 total：模式由 download_media 自己的 plan 事件声明——
            # 图文 note=parallel 多槽、单视频=segments（IDM 分段条），浮窗
            # 统一显示分段条/槽位/速度/N 线程（此前弹模态框看不到线程数）
            card = get_float().add_batch(
                f"资产 · {(it.get('title') or '视频')[:24]}", threads=th,
                cancel_cb=cancel_ev.set)
        elif sub_bridge is not None:
            bridge = sub_bridge  # 批量模式：进度上报给总进度条

        def work():
            from toolbox.config_manager import get_export_subdir
            raw_data = self._ensure_raw(it)   # 索引缓存不存原始数据，下载前按需读
            resolved = resolve_video_source(
                it, video_url=vurl, video_id=vid, raw_data=raw_data,
                quality=common.CURRENT_QUALITY)
            return download_item_media(
                it, resolved, base_dir=str(get_export_subdir("video_data")),
                threads=self._dl_threads(quiet),
                progress_callback=bridge.emit_progress,
                byte_progress_callback=bridge.emit_bytes,
                cancel_event=cancel_ev,
                on_task_event=(card.handle_event if card is not None else None),
            )

        def done(result, err):
            stats = result or {}
            ok_img = stats.get("images", 0)
            ok_vid = stats.get("videos", 0) or stats.get("skipped", 0)
            if card is not None:
                if err:
                    card.handle_event("done", "视频", False)
                    card.finish("下载失败")
                elif ok_img:
                    card.finish(f"图片 {ok_img} 张"
                                + (f" + 封面 {stats.get('covers', 0)} 张"
                                   if stats.get("covers") else ""))
                elif ok_vid:
                    card.finish("视频 1 个"
                                + (f" + 封面 {stats.get('covers', 0)} 张"
                                   if stats.get("covers") else ""))
                else:
                    card.finish("下载取消/失败")
            if err:
                self._dl_state[self._dl_key(it)] = None  # 失败可重试
                self.app.toast(f"下载失败: {str(err)[:60]}", "error")
            else:
                n_img = stats.get("images", 0)
                n_vid = stats.get("videos", 0)
                n_skip = stats.get("skipped", 0)
                n_cov = stats.get("covers", 0)
                f = stats.get("failed", 0)
                cancelled = stats.get("cancelled", False)
                if n_img:
                    self._dl_state[self._dl_key(it)] = "done" if not cancelled else None
                    self.app.toast(f"已下载图片 {n_img} 张" + ("（已取消）" if cancelled else ""),
                                   "success" if not cancelled else "warning")
                elif n_vid:
                    self._dl_state[self._dl_key(it)] = "done"
                    msg = f"已下载视频 {n_vid} 个"
                    if n_cov:
                        msg += f" + 封面 {n_cov} 张"
                    self.app.toast(msg, "success")
                elif n_skip and not cancelled:
                    # 视频本体已下载过自动跳过（skip_existing），封面可能补齐
                    self._dl_state[self._dl_key(it)] = "done"
                    self.app.toast("视频已下载过，自动跳过"
                                   + (f"（补齐封面 {n_cov} 张）" if n_cov else ""), "success")
                else:
                    self._dl_state[self._dl_key(it)] = None  # 失败可重试
                    if cancelled:
                        self.app.toast("下载已取消（半截文件下次续传）", "warning")
                    elif f:
                        # 拿到直链但下载失败（CDN 链接过期 403 等）
                        self.app.toast(f"视频下载失败（{f} 个），直链可能已过期，可重试", "error")
                    else:
                        # 0 失败 0 成功 = 一个任务都没建出来：重新解析没拿到
                        # 直链（风控/作品失效）且存量链接不是直链，压根没尝试
                        self.app.toast("视频未下载：未获取到可用直链（解析被拦或作品失效），可重试", "error")
            self._refresh_rows_for([it], new_paths=stats.get("paths") or [])
            if on_finished:
                on_finished()

        run_bg(work, done)

    def _remove_asset_record(self, it):
        """关联文件都不存在时，移除仅剩的列表记录（不触碰任何真实文件）。"""
        self._checked_keys.discard(self._selection_key(it))
        self._disk_items = [item for item in self._disk_items if item is not it]
        scope = self._loaded_view_scope
        if scope and scope[1].startswith("entries:"):
            asset_index.save_view(scope[0], self._disk_items, scope[1],
                                  self._loaded_view_metadata or {})
            self._loaded_view_items = self._disk_items
            self._apply_collected_view(scope, self._disk_items,
                                       self._loaded_view_metadata or {}, True,
                                       refresh_options=True)
        self.app.toast("已从资产列表移除记录（关联文件不存在）", "success")

    def _delete_item(self, it):
        """删除当前资产：按类别选择（图片/视频/文本/全部）。"""
        if (not self._archive_ready() or not any(row is it for row in self._collected_all_items)
                or self._review(it).blocked):
            return
        files = collect_asset_files(it)
        doc_files = files["docs"]
        img_files = files["images"]
        vid_files = files["videos"]
        total = len(doc_files) + len(img_files) + len(vid_files)
        if total == 0:
            if QMessageBox.question(
                    self, "移除记录",
                    "该条目关联的文件都已不存在，是否从资产列表移除这条记录？",
                    QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes:
                self._remove_asset_record(it)
            return

        # 四类选择对话框（各列数量，无该类时禁用）
        win = QDialog(self)
        win.setWindowTitle("删除文件")
        win.setModal(True)
        win.resize(440, 340)
        v = QVBoxLayout(win)
        v.setSpacing(10)
        v.addWidget(QLabel(f"「{(it.get('title') or '')[:40]}」关联文件："))

        def _mk_row(label, files):
            cb = QCheckBox(f"{label}（{len(files)} 个）")
            cb.setProperty("assetTone", "accent")
            cb.setStyleSheet("font-weight: bold;")
            cb.setEnabled(bool(files))
            if not files:
                cb.setStyleSheet("color: palette(placeholder-text);")
            v.addWidget(cb)
            return cb, files

        cb_img, _ = _mk_row("图片文件", img_files)
        cb_vid, _ = _mk_row("视频文件", vid_files)
        cb_doc, _ = _mk_row("文本文件（json/md/xlsx/raw/评论）", doc_files)
        cb_all = QCheckBox("全部删除（含文本，条目将消失）")
        cb_all.setProperty("assetTone", "danger")
        cb_all.setStyleSheet("font-weight: bold;")
        v.addWidget(cb_all)

        def _sync_all(checked):
            # 勾「全部」= 三类全选；取消「全部」不动单项（可单独调整）
            if checked:
                cb_img.setChecked(True)
                cb_vid.setChecked(True)
                cb_doc.setChecked(True)

        cb_all.stateChanged.connect(_sync_all)
        hint = QLabel("勾选要删除的文件类别，未勾选的保留")
        hint.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        v.addWidget(hint)

        # 独立媒体条目（无 json 数据文件）实时警告：这种条目本身就是那几个
        # 媒体文件，勾选删光全部媒体 = 条目从列表消失，必须在点确定前看见
        vanish_lbl = QLabel("")
        vanish_lbl.setWordWrap(True)
        vanish_lbl.setProperty("assetTone", "danger")
        vanish_lbl.setStyleSheet("font-size: 11px; font-weight: bold;")
        v.addWidget(vanish_lbl)

        def _sync_vanish(*_):
            remaining = (len(img_files) if not cb_img.isChecked() else 0) \
                + (len(vid_files) if not cb_vid.isChecked() else 0)
            if not doc_files and (img_files or vid_files) and remaining == 0:
                vanish_lbl.setText(
                    "该条目无数据文件（json），当前勾选会删除全部媒体文件，删除后此行将从列表消失。")
            elif not doc_files and (img_files or vid_files):
                vanish_lbl.setText("该条目为独立媒体条目（无 json），删光媒体文件会导致条目消失")
            else:
                vanish_lbl.setText("")

        for _cb in (cb_img, cb_vid, cb_doc, cb_all):
            _cb.stateChanged.connect(_sync_vanish)
        _sync_vanish()

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setFixedWidth(72)
        cancel.clicked.connect(win.reject)
        ok = QPushButton("删除")
        ok.setFixedWidth(72)
        ok.setProperty("variant", "danger")
        ok.clicked.connect(win.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        v.addLayout(btns)

        if win.exec() != QDialog.Accepted:
            return
        targets = []
        if cb_img.isChecked():
            targets += img_files
        if cb_vid.isChecked():
            targets += vid_files
        if cb_doc.isChecked():
            targets += doc_files
        if not targets:
            self.app.toast("未选择任何类别", "info")
            return
        # 保留的媒体（未勾选删除的类别）；独立媒体条目无数据文件，
        # 删光全部媒体后条目将从列表消失且无法补下
        remaining = (len(img_files) if not cb_img.isChecked() else 0) \
            + (len(vid_files) if not cb_vid.isChecked() else 0)
        vanish_warn = ("\n\n该条目无数据文件（json），删除全部媒体后条目将从列表消失！"
                       if not doc_files and remaining == 0 and (img_files or vid_files) else "")
        if QMessageBox.question(
                self, "确认删除",
                f"将删除 {len(targets)} 个文件：\n\n"
                + "\n".join(os.path.basename(f) for f in targets[:10])
                + ("\n…等" if len(targets) > 10 else "")
                + vanish_warn,
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        deleted = 0
        deleted_paths = set()
        for f in targets:
            try:
                os.remove(f)
                deleted += 1
                deleted_paths.add(os.path.normcase(os.path.abspath(f)))
            except Exception:
                pass
        # 文本全删 = 条目本身消失，清下载状态允许重新采集
        if cb_doc.isChecked():
            self._dl_state.pop(self._dl_key(it), None)
        self.app.toast(f"已删除 {deleted} 个文件", "success")
        self._refresh_deleted_asset_files(deleted_paths)

    def _refresh_deleted_asset_files(self, deleted_paths):
        """按删除回执修补关联条目和当前页，不重新扫描导出目录。"""
        if not deleted_paths:
            return
        self._acknowledge_archive_files(deleted_paths)
        removed = set()
        changed = set()
        for item in self._disk_items:
            paths = [item.get("file_path")] + [m.get("path") for m in item.get("media_files") or []]
            if not any(path and os.path.normcase(os.path.abspath(path)) in deleted_paths
                       for path in paths):
                continue
            old_key = self._dl_key(item)
            old_selection = self._selection_key(item)
            updated = entry_after_file_deletion(item, deleted_paths)
            if updated is None:
                removed.add(id(item))
                self._checked_keys.discard(old_selection)
                self._dl_state.pop(old_key, None)
            else:
                item.clear()
                item.update(updated)
                key = self._dl_key(item)
                changed.add(key)
                if old_selection in self._checked_keys:
                    self._checked_keys.discard(old_selection)
                    self._checked_keys.add(self._selection_key(item))
                if old_key != key:
                    self._dl_state.pop(old_key, None)
        if removed:
            self._disk_items = [it for it in self._disk_items if id(it) not in removed]
        if self._loaded_view_scope and self._loaded_view_scope[1].startswith("entries:"):
            self._loaded_view_items = self._disk_items
            self._persist_collected_view()
        if getattr(self, "_view_mode", "entries") != "entries":
            return
        self._archive_reviews.clear()
        self._rebuild_archive_authors()
        self._collected_all_items = self._apply_item_filters(
            self._disk_items, self.plat_sel.currentData(), self.status_sel.currentText(),
            self._time_desc, (self._search_var or "").strip().casefold())
        self._sync_collected_rows(changed_keys=changed)

    def _extract_pic_urls(self, it) -> tuple:
        try:
            raw = CollectedRecordReader().read(it["file_path"][:-5] + "_raw.json")
        except FileNotFoundError:
            raw = self._ensure_raw(it)
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            return [], []
        return pic_urls_from_data(raw)

    def _download_images_for_item(self, it, on_finished=None, quiet=False, force=False,
                                  sub_bridge=None, cancel_ev=None):
        """下载单条条目所有图片与 live 图视频（优先 raw json 的 pics/pic_ids）。

        quiet=True 时不弹单条进度框，进度上报 sub_bridge（批量总进度条显示），
        cancel_ev 联动批量取消，完成后回调 on_finished 续下一条。
        force=True 强制重下（跳过已下载的原图也要重新下载）。
        """
        # 优先从 raw json 提取所有原图 + live 视频，封面图也加入（B站动态封面 i0.hdslb.com 等）
        pics, lives = self._extract_pic_urls(it)
        cover = it.get("cover_url", "")
        if cover and cover not in pics:
            # 微博封面=首图的缩略图变体（parser 里 cover_url=images[0]），pics 存在时跳过防重复
            if it["platform"] != "weibo" or not pics:
                pics.insert(0, cover)  # 封面优先下载（列表里预览的就是它）
        if not pics and not lives:
            self._dl_state[self._dl_key(it)] = None
            if not quiet:
                self.app.toast("此条目无可下载图片（raw json 无 pics 且无封面）", "warning")
            if on_finished:
                on_finished()
            return

        cancel_ev = cancel_ev or threading.Event()
        bridge = _ProgressBridge()
        card = None
        if not quiet:
            th = self._dl_threads(quiet)
            from gui_qt.download_float import get_float
            # 不传 total：模式由 download_media 的 plan 事件声明（多图 parallel
            # → 浮窗 N 槽位并行 + N 线程，替代原先只显示 X/Y 的模态进度框）
            card = get_float().add_batch(
                f"资产 · {(it.get('title') or '图片')[:24]}", threads=th,
                cancel_cb=cancel_ev.set)
        elif sub_bridge is not None:
            bridge = sub_bridge  # 批量模式：进度上报给总进度条

        def work():
            from toolbox.config_manager import get_export_subdir
            return download_item_images(
                it, pics=pics, lives=lives, cover=cover,
                base_dir=str(get_export_subdir("video_data")),
                threads=self._dl_threads(quiet),
                progress_callback=bridge.emit_progress,
                byte_progress_callback=bridge.emit_bytes,
                cancel_event=cancel_ev, skip_existing=not force,
                on_task_event=(card.handle_event if card is not None else None),
            )

        def done(result, err):
            stats = result or {}
            if card is not None:
                n_ok = stats.get("images", 0) + stats.get("covers", 0) + stats.get("live", 0)
                n_skip = stats.get("skipped", 0)
                if err:
                    card.handle_event("done", "图片", False)
                    card.finish("下载失败")
                elif stats.get("cancelled"):
                    card.finish("已取消")
                elif n_ok or n_skip:
                    parts = []
                    if n_ok:
                        parts.append(f"{n_ok} 个文件")
                    if n_skip:
                        parts.append(f"跳过 {n_skip} 个已下载")
                    card.finish(" · ".join(parts))
                else:
                    card.finish("下载失败")
            if err:
                self._dl_state[self._dl_key(it)] = None  # 失败可重试
                self.app.toast(f"下载失败: {str(err)[:60]}", "error")
            else:
                n = stats.get("images", 0)
                n_cov = stats.get("covers", 0)
                n_live = stats.get("live", 0)
                n_skip = stats.get("skipped", 0)
                cancelled = stats.get("cancelled", False)
                self._dl_state[self._dl_key(it)] = "done" if not cancelled else None
                if not n and not n_live and not n_cov and n_skip:
                    msg = f"{n_skip} 个文件已下载过，自动跳过"
                else:
                    msg = f"已下载图片 {n} 张"
                    if n_cov:
                        msg += f" + 封面 {n_cov} 张"
                    if n_live:
                        msg += f" + Live图视频 {n_live} 个"
                    if n_skip:
                        msg += f"（跳过已下载 {n_skip} 个）"
                if cancelled:
                    msg += "（已取消）"
                self.app.toast(msg, "success" if not cancelled else "warning")
            self._refresh_rows_for([it], new_paths=stats.get("paths") or [])
            if on_finished:
                on_finished()

        run_bg(work, done)

    def _fill_group_cover(self, lbl, path, w, h):
        """聚合条目封面：居中裁剪铺满卡片，避免竖图两侧大片留白。"""
        lbl.setText("加载中…")
        lbl.setToolTip(path)

        def load():
            try:
                return _asset_thumbnail_bytes(path, max(w * 2, w), max(h * 2, h))
            except Exception:
                return None

        def done(data, err):
            try:
                lbl.setText("")
                if not data:
                    lbl.setText("无封面")
                    return
                qimg = QImage.fromData(data)
                if qimg.isNull():
                    lbl.setText("无封面")
                    return
                pix = QPixmap.fromImage(qimg)
                scale = max(w / max(1, pix.width()), h / max(1, pix.height()))
                scaled = pix.scaled(max(w, round(pix.width() * scale)),
                                    max(h, round(pix.height() * scale)),
                                    Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                x = max(0, (scaled.width() - w) // 2)
                y = max(0, (scaled.height() - h) // 2)
                lbl.setPixmap(scaled.copy(x, y, w, h))
            except RuntimeError:
                pass  # 列表刷新后 label 已销毁

        run_bg(load, done)

    def _fill_local_thumb(self, lbl, path, w, h):
        """后台加载本地图片到已有缩略图 label。"""
        lbl.setText("加载中…")
        lbl.setToolTip(path)

        def load():
            try:
                return _asset_thumbnail_bytes(path, w, h)
            except Exception:
                return None

        def done(data, err):
            try:
                lbl.setText("无封面")
                if data:
                    qimg = QImage.fromData(data)
                    if not qimg.isNull():
                        lbl.setPixmap(QPixmap.fromImage(qimg).scaled(
                            w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            except RuntimeError:
                pass  # 列表刷新后 label 已销毁

        run_bg(load, done)

    def _fill_net_thumb(self, lbl, url, w, h):
        """后台加载网络封面到已有缩略图 label。

        下载与 PIL 解码缩放都在后台线程完成，主线程只 setPixmap——
        大封面（几 MB 原图）若在主线程 QImage 解码，整页 20 行齐刷
        刷新时主线程连解码数秒 → 窗口「未响应」。
        """
        lbl.setText("加载中…")

        def load():
            try:
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}
                # 图床防盗链：微博 sinaimg 无 Referer 必 403；B站/xhs 顺手带上
                if "hdslb" in url or "bilibili" in url:
                    headers["Referer"] = "https://www.bilibili.com/"
                elif "sinaimg" in url or "weibo" in url:
                    headers["Referer"] = "https://weibo.com/"
                elif "xhscdn" in url or "xiaohongshu" in url:
                    headers["Referer"] = "https://www.xiaohongshu.com/"
                if url.startswith("//"):
                    url2 = "https:" + url
                else:
                    url2 = url
                return _asset_thumbnail_bytes(_fetch_asset_bytes(url2, headers), w, h)
            except Exception:
                return None

        def done(data, err):
            try:
                lbl.setText("无封面")
                if data:
                    qimg = QImage.fromData(data)
                    if not qimg.isNull():
                        lbl.setPixmap(QPixmap.fromImage(qimg).scaled(
                            w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            except RuntimeError:
                pass

        run_bg(load, done)

    def on_show(self):
        self._cover_paused = False
        if not self._archive_visible:
            self._archive_recent_pending = True
        self._archive_visible = True
        self._ov_page_visible = True
        if self._ov_event_view_active():
            self._ov_ensure_events()
        if not getattr(self, "_collected_loading", False):
            if self._loaded_view_scope != self._collected_scope():
                self._refresh_collected(keep_page=True,
                                        show_loading=not hasattr(self, "_collected_refreshed_at"),
                                        refresh_disk=False)
            else:
                if self._view_mode == "entries" and self._archive_changes is None:
                    self._watch_archive(self._loaded_view_scope)
        self._refresh_latest_on_enter()
        self._resume_archive_sync()
        # 首次显示归档时优先核对清单。切入采集记录本来就会刷新，
        # 仅在该页可见时才需要额外处理离开资产库后再返回的情况。
        if (self.tabs.tabText(self.tabs.currentIndex()) == "采集记录"
                and not getattr(self, "_db_loading", False)
                and time.monotonic() - getattr(self, "_db_refreshed_at", 0) > 30):
            self._db_reload_tables()
        if 0 <= self.tabs.currentIndex() < self.tabs.count() \
                and self.tabs.tabText(self.tabs.currentIndex()) == "本地文件":
            self._auto_scan_local()

    def preload_tasks(self):
        return (self._preload_collected, self._db_reload_tables)

    def preload_is_pending(self):
        return bool(getattr(self, "_collected_loading", False) or getattr(self, "_db_loading", False))

    def _preload_collected(self):
        if not getattr(self, "_collected_loading", False) and not hasattr(self, "_collected_refreshed_at"):
            self._refresh_collected(refresh_disk=False)

    # ==================== 数据库浏览（增量采集库） ====================

    _DB_PAGE_SIZE = 200
    _DB_HEADERS = ["", "获取时间", "类型", "标题", "作者", "发布时间", "播放/阅览",
                   "点赞", "评论", "链接"]
    # 表头列 → 数据库列（排序在 SQL 里做，翻页后顺序仍正确）
    _DB_SORT_FIELDS = {1: "fetched_at", 2: "kind", 3: "title", 4: "author",
                       5: "publish_time", 6: "play_count", 7: "like_count",
                       8: "comment_count", 9: "video_url"}

    def _build_db_tab(self) -> QWidget:
        f = QWidget()
        v = QVBoxLayout(f)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        toolbar = _asset_toolbar(v)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(_asset_label("平台表"))
        self.db_plat_sel = QComboBox()
        self.db_plat_sel.setMinimumWidth(102)
        self.db_plat_sel.setMaximumWidth(146)
        self.db_plat_sel.currentIndexChanged.connect(lambda _: self._db_on_platform_changed())
        bar.addWidget(self.db_plat_sel)
        bar.addWidget(_asset_label("作者"))
        self.db_author_sel = QComboBox()
        self.db_author_sel.setMinimumWidth(105)
        self.db_author_sel.setMaximumWidth(165)
        self.db_author_sel.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.db_author_sel.setMinimumContentsLength(7)
        self.db_author_sel.currentIndexChanged.connect(lambda _: self._db_filter_changed())
        bar.addWidget(self.db_author_sel, 1)
        self.db_search = QLineEdit()
        self.db_search.setMinimumWidth(100)
        self.db_search.setPlaceholderText("搜索标题、作者、正文或 ID")
        self.db_search.setClearButtonEnabled(True)
        self._db_search_timer = QTimer(self)
        self._db_search_timer.setSingleShot(True)
        self._db_search_timer.setInterval(300)
        self._db_search_timer.timeout.connect(self._db_filter_changed)
        self.db_search.textChanged.connect(self._db_search_timer.start)
        bar.addWidget(self.db_search, 2)
        bar.addWidget(_asset_action("刷新", self._db_reload_tables, tip="刷新数据库表"))
        toolbar.addLayout(bar)

        selbar = QHBoxLayout()
        selbar.setSpacing(6)
        self.db_sel_all_btn = _asset_action("全选", lambda: self._db_set_all_checks(True))
        self.db_sel_inv_btn = _asset_action("反选", self._db_invert_checks)
        self.db_sel_clr_btn = _asset_action("清除", lambda: self._db_set_all_checks(False))
        self.db_detail_btn = _asset_action("查看详情", self._db_show_selected_detail)
        self.db_exp_btn = _asset_action("导出所选", self._db_export_checked)
        self.db_del_btn = _asset_action("删除所选", self._db_delete_checked, danger=True)
        self.db_check_lbl = _asset_label("已勾选 0 条")
        for w in (self.db_sel_all_btn, self.db_sel_inv_btn, self.db_sel_clr_btn,
                  self.db_detail_btn, self.db_exp_btn, self.db_del_btn):
            selbar.addWidget(w)
        selbar.addStretch(1)
        selbar.addWidget(self.db_check_lbl)
        toolbar.addLayout(selbar)

        self.db_table = QTableWidget(0, len(self._DB_HEADERS))
        self.db_table.setObjectName("assetTable")
        self.db_table.setHorizontalHeaderLabels(self._DB_HEADERS)
        self.db_table.verticalHeader().setVisible(False)
        self.db_table.verticalHeader().setDefaultSectionSize(38)
        self.db_table.setAlternatingRowColors(True)
        self.db_table.setShowGrid(False)
        self.db_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.db_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.db_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.db_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.db_table.customContextMenuRequested.connect(self._db_context_menu)
        self.db_table.doubleClicked.connect(self._db_show_detail_by_index)
        self.db_table.cellClicked.connect(self._db_on_cell_clicked)
        self.db_table.itemChanged.connect(self._on_db_item_changed)
        hdr = self.db_table.horizontalHeader()
        hdr.setSectionResizeMode(3, QHeaderView.Interactive)
        self.db_table.setColumnWidth(3, 240)
        hdr.setMinimumSectionSize(34)
        self.db_table.setColumnWidth(0, 34)
        for col, width in ((1, 130), (2, 56), (4, 110), (5, 130), (6, 80), (7, 56), (8, 56)):
            self.db_table.setColumnWidth(col, width)
        # 表头点击排序（SQL 层排序，跨页生效）
        self._db_sorter = table_sort.install_callback(
            self.db_table, self._db_on_sort, skip_columns={0})
        v.addWidget(self.db_table, 1)
        pager = QHBoxLayout()
        pager.setSpacing(8)
        pager.addWidget(_asset_action("上一页", lambda: self._db_turn(-1)))
        pager.addWidget(_asset_action("下一页", lambda: self._db_turn(1)))
        self.db_page_lbl = _asset_label("0 条", wrap=True)
        pager.addWidget(self.db_page_lbl, 1)
        v.addLayout(pager)
        return f

    def _db_on_sort(self, col: int, ascending: bool):
        """点击表头 → 换排序字段/方向，回到第一页重新查询。"""
        self._db_sort_col, self._db_sort_asc = col, ascending
        self._db_page = 1
        self._db_reload()

    def _db_turn(self, delta: int):
        pages = max(1, -(-self._db_total // self._DB_PAGE_SIZE))
        nxt = min(max(1, self._db_page + delta), pages)
        if nxt != self._db_page:
            self._db_page = nxt
            self._db_reload()

    def _db_reload_tables(self, *, preserve_page: bool = False):
        """刷新平台表下拉（含行数），保持当前选择。"""
        self._db_authors_seq = getattr(self, "_db_authors_seq", 0) + 1
        if getattr(self, "_db_loading", False):
            self._db_refresh_pending = True
            self._db_preserve_pending = (preserve_page or
                                         getattr(self, "_db_preserve_pending", False))
            return
        self._db_loading = True
        def work():
            from toolbox import increment_db
            return increment_db.list_tables()

        def done(tables, err):
            self._db_loading = False
            if getattr(self, "_db_refresh_pending", False):
                preserve = self._db_preserve_pending
                self._db_refresh_pending = self._db_preserve_pending = False
                self._db_reload_tables(preserve_page=preserve)
                return
            if err:
                return
            self._db_refreshed_at = time.monotonic()
            tables = tables or []
            prev = self._db_platform()
            self.db_plat_sel.blockSignals(True)
            self.db_plat_sel.clear()
            names = [f"{n}（{c}）" for n, c in tables] or ["（空）"]
            self.db_plat_sel.addItems(names)
            idx = next((i for i, (name, _count) in enumerate(tables)
                        if name == prev), 0)
            self.db_plat_sel.setCurrentIndex(max(0, idx))
            self.db_plat_sel.blockSignals(False)
            if not tables:
                self.db_table.setRowCount(0)
                self._db_rows = []
                self._db_total = 0
                self._db_page = 1
                self._db_update_check_count()
                self.db_author_sel.blockSignals(True)
                self.db_author_sel.clear()
                self.db_author_sel.addItems(["全部作者"])
                self.db_author_sel.blockSignals(False)
                self.db_page_lbl.setText(
                    "暂无数据 · 请在「采集任务」页开启「增量模式」并点「获取最新」")
                return
            self._db_reload_authors(
                preserve_page=preserve_page and self._db_platform() == prev)

        run_bg(work, done)

    def _db_platform(self) -> str:
        text = self.db_plat_sel.currentText() or ""
        return "" if text.startswith("（") else text.split("（")[0].strip()

    def _db_filter_changed(self):
        self._db_page = 1
        self._db_reload()

    def _db_reload(self, *, preserve_view: bool = False):
        plat = self._db_platform()
        author = self._db_author_filter()
        kw = self.db_search.text().strip()
        page = self._db_page
        order_by = self._DB_SORT_FIELDS.get(self._db_sort_col, "")
        ascending = self._db_sort_asc
        self._db_query_seq = getattr(self, "_db_query_seq", 0) + 1
        query_seq = self._db_query_seq
        checked = {self._db_rows[r][0] for r in self._db_checked_rows()} if preserve_view else set()
        selected = ({self._db_rows[index.row()][0]
                     for index in self.db_table.selectionModel().selectedRows()
                     if index.row() < len(self._db_rows)} if preserve_view else set())
        current_row = self.db_table.currentRow()
        scroll_y = self.db_table.verticalScrollBar().value()
        scroll_x = self.db_table.horizontalScrollBar().value()

        def work():
            from toolbox import increment_db
            rows, total = increment_db.query_rows(
                plat, kw, author, self._DB_PAGE_SIZE, (page - 1) * self._DB_PAGE_SIZE,
                order_by=order_by, ascending=ascending)
            valid_page = min(page, max(1, -(-total // self._DB_PAGE_SIZE)))
            if valid_page != page:
                rows, total = increment_db.query_rows(
                    plat, kw, author, self._DB_PAGE_SIZE,
                    (valid_page - 1) * self._DB_PAGE_SIZE,
                    order_by=order_by, ascending=ascending)
            return rows, total, valid_page

        def done(result, err):
            if (query_seq != self._db_query_seq or plat != self._db_platform()
                    or author != self._db_author_filter()
                    or kw != self.db_search.text().strip()):
                return
            if err:
                self.db_page_lbl.setText("加载失败")
                return
            rows, total, valid_page = result
            self._db_page = valid_page
            self._db_rows = rows or []
            self._db_total = total
            self._db_filling = True
            self.db_table.setRowCount(len(self._db_rows))
            self.db_table.clearSelection()
            for r, row in enumerate(self._db_rows):
                # (dedup_key, fetched_at, kind, video_id, title, author, publish_time,
                #  play, like, comment, share, fav, dm, coin, duration, desc,
                #  cover, video_url, tags, category, music, raw_json, content_key)
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                              | Qt.ItemIsSelectable)
                chk.setCheckState(Qt.Checked if row[0] in checked else Qt.Unchecked)
                self.db_table.setItem(r, 0, chk)
                vals = [row[1], {"dynamic": "动态", "image": "图文"}.get(row[2], "视频"),
                        row[4], row[5], row[6], _fmt(row[7]), _fmt(row[8]), _fmt(row[9]),
                        _norm_dy_source_link(plat, str(row[3] or ""), row[17] or "")]
                for c, text in enumerate(vals):
                    item = QTableWidgetItem(str(text or ""))
                    if c == 2:
                        item.setToolTip(str(row[15] or "")[:400])
                    elif c == 3:  # 作者列：点击即筛选
                        item.setToolTip("点击按该作者筛选")
                        item.setForeground(QBrush(QColor(theme.color("link"))))
                        item.setData(Qt.UserRole, "author")
                    self.db_table.setItem(r, c + 1, item)
                if row[0] in selected:
                    self.db_table.selectionModel().select(
                        self.db_table.model().index(r, 0),
                        QItemSelectionModel.Select | QItemSelectionModel.Rows)
            self._db_filling = False
            if preserve_view:
                if selected and not self.db_table.selectionModel().hasSelection() and self._db_rows:
                    self.db_table.selectRow(min(max(0, current_row), len(self._db_rows) - 1))
                self.db_table.verticalScrollBar().setValue(scroll_y)
                self.db_table.horizontalScrollBar().setValue(scroll_x)
            self._db_update_check_count()
            pages = max(1, -(-total // self._DB_PAGE_SIZE))
            label = plat if not author else f"{plat} · 作者「{author}」"
            self.db_page_lbl.setText(
                f"{label} · 共 {total} 条 · 第 {self._db_page}/{pages} 页 · "
                f"点击表头排序，点击作者筛选，双击查看详情，右键更多")

        run_bg(work, done)

    # ==================== 数据库浏览·作者快速筛选 ====================

    def _db_author_filter(self) -> str:
        text = self.db_author_sel.currentText() or ""
        return "" if text.startswith("全部") else text.split("（")[0].strip()

    def _db_on_platform_changed(self):
        """平台表切换 → 刷新作者下拉后重载（保持作者选择）。"""
        self._db_reload_authors()

    def _db_reload_authors(self, *, preserve_page: bool = False):
        plat = self._db_platform()
        self._db_authors_seq = getattr(self, "_db_authors_seq", 0) + 1
        authors_seq = self._db_authors_seq

        def work():
            from toolbox import increment_db
            return increment_db.list_authors(plat)

        def done(authors, err):
            if (err or authors_seq != self._db_authors_seq
                    or plat != self._db_platform()):
                return
            prev = self.db_author_sel.currentText()
            prev_author = "" if prev.startswith("全部") else prev.split("（")[0].strip()
            self.db_author_sel.blockSignals(True)
            self.db_author_sel.clear()
            names = ["全部作者"] + [f"{a}（{c}）" for a, c in (authors or [])]
            if preserve_page and prev_author and not any(
                    a == prev_author for a, _count in (authors or [])):
                names.append(f"{prev_author}（0）")
            self.db_author_sel.addItems(names)
            idx = next((i for i, s in enumerate(names) if s.split("（")[0].strip() == prev_author), 0) \
                if prev_author else 0
            self.db_author_sel.setCurrentIndex(idx)
            self.db_author_sel.blockSignals(False)
            if not preserve_page:
                self._db_page = 1
            self._db_reload(preserve_view=preserve_page)

        run_bg(work, done)

    def _db_on_cell_clicked(self, row: int, col: int):
        """点击作者列 → 快速按该作者筛选（再次点击同作者 → 清除筛选）。"""
        if col != 4:
            return
        it = self.db_table.item(row, col)
        if it is None:
            return
        author = it.text().strip()
        if not author:
            return
        cur = self._db_author_filter()
        target = "" if cur == author else author
        self._db_set_author_filter(target)

    def _db_set_author_filter(self, author: str):
        """按作者名选中下拉项（不在列表中则临时插入）。"""
        if not author:
            self.db_author_sel.blockSignals(True)
            self.db_author_sel.setCurrentIndex(0)
            self.db_author_sel.blockSignals(False)
            self._db_page = 1
            self._db_reload()
            return
        names = [self.db_author_sel.itemText(i) for i in range(self.db_author_sel.count())]
        idx = next((i for i, s in enumerate(names)
                    if s.split("（")[0].strip() == author), None)
        self.db_author_sel.blockSignals(True)
        if idx is None:
            self.db_author_sel.insertItem(0, author)
            idx = 0
        self.db_author_sel.setCurrentIndex(idx)
        self.db_author_sel.blockSignals(False)
        self._db_page = 1
        self._db_reload()

    # ==================== 数据库浏览·勾选（购物/票务页同款） ====================

    def _on_db_item_changed(self, item):
        if not self._db_filling and item.column() == 0:
            self._db_update_check_count()

    def _db_row_checked(self, row: int) -> bool:
        it = self.db_table.item(row, 0)
        return bool(it and it.checkState() == Qt.Checked)

    def _db_checked_rows(self) -> list:
        return [r for r in range(self.db_table.rowCount()) if self._db_row_checked(r)]

    def _db_set_all_checks(self, checked: bool):
        self._db_filling = True
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.db_table.rowCount()):
            it = self.db_table.item(r, 0)
            if it:
                it.setCheckState(state)
        self._db_filling = False
        self._db_update_check_count()

    def _db_invert_checks(self):
        self._db_filling = True
        for r in range(self.db_table.rowCount()):
            it = self.db_table.item(r, 0)
            if it:
                it.setCheckState(Qt.Unchecked if it.checkState() == Qt.Checked
                                 else Qt.Checked)
        self._db_filling = False
        self._db_update_check_count()

    def _db_update_check_count(self):
        n = len(self._db_checked_rows())
        self.db_check_lbl.setText(f"已勾选 {n} 条")

    def _db_delete_checked(self):
        rows = self._db_checked_rows()
        if not rows:
            self.app.toast("请先勾选要删除的记录（表格第一列复选框）", "warning")
            return
        plat = self._db_platform()
        if not plat:
            return
        if QMessageBox.question(
                self, "删除", f"确定删除 {plat} 表中勾选的 {len(rows)} 条记录？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        sel = [self._db_rows[r] for r in rows if 0 <= r < len(self._db_rows)]

        def work():
            from toolbox import increment_db
            return sum(1 for row in sel if increment_db.delete_row(plat, row[0]))

        def done(n, err):
            if err:
                self.app.toast("删除失败", "error")
                return
            self.app.toast(f"已删除 {n} 条", "success")
            self._db_reload_tables(preserve_page=True)

        run_bg(work, done)

    def _db_export_checked(self):
        """导出勾选记录为 JSON（含 raw_json 全字段）到 download/已获取数据/。"""
        rows = self._db_checked_rows()
        if not rows:
            self.app.toast("请先勾选要导出的记录（表格第一列复选框，支持全选）", "warning")
            return
        plat = self._db_platform() or "database"
        sel = [self._db_rows[r] for r in rows if 0 <= r < len(self._db_rows)]

        def work():
            from toolbox.config_manager import get_export_subdir
            return export_rows_json(sel, plat, get_export_subdir("video_data"))

        def done(path, err):
            if err or not path:
                self.app.toast(f"导出失败: {str(err)[:60]}", "error")
                return
            self.app.toast(f"已导出 {len(sel)} 条 → {path}", "success")

        run_bg(work, done)

    def _db_selected_row(self):
        rows = sorted({i.row() for i in self.db_table.selectedIndexes()})
        return [self._db_rows[r] for r in rows if 0 <= r < len(self._db_rows)]

    def _db_show_selected_detail(self):
        rows = self._db_selected_row()
        if not rows:
            self.app.toast("请先选中一行（点击表格行）", "warning")
            return
        self._show_db_detail(rows[0])

    def _db_link(self, row) -> str:
        """db 行的展示用链接：抖音旧数据「链接」列是时效 CDN 直链，规范化为作品页。"""
        return _norm_dy_source_link(self._db_platform(),
                                    str(row[3] or ""), row[17] or "")


    def _db_show_detail_by_index(self, index):
        """双击表格行 → 内容详情二级弹窗（作者列双击仍是快速筛选）。"""
        if index.column() == 4:
            return
        if 0 <= index.row() < len(self._db_rows):
            self._show_db_detail(self._db_rows[index.row()])

    def _show_db_detail(self, row):
        """数据库行 → 完整内容弹窗（封面/统计/正文/标签/链接）。"""
        plat = self._db_platform()
        kind_cn = {"dynamic": "动态", "image": "图文"}.get(row[2], "视频")
        win = QDialog(self)
        win.setWindowTitle(f"详情 · {(row[4] or '')[:30]}")
        self._fit_dialog_to_screen(win, 980, 740, 640, 420)

        outer = QVBoxLayout(win)
        outer.setContentsMargins(10, 10, 10, 6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(4)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        title_lbl = QLabel(row[4] or "(无标题)")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold;")
        title_lbl.setWordWrap(True)
        title_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        v.addWidget(title_lbl)
        self._attach_copy_menu(title_lbl, row[4] or "", "标题")
        self._add_detail_cover(v, {"cover_url": row[16] or "", "media_files": []})

        link = self._db_link(row)
        dur = _fmt_duration_cn(_parse_duration_text(row[14]))
        info_lines = [
            ("平台", plat or "-", "", None, False),
            ("类型", kind_cn, "", None, False),
            ("作者", "@" + (row[5] or "-"), row[5] or "", "发布者", False),
            ("获取时间", row[1] or "-", row[1] or "", "获取时间", True),
            ("发布时间", row[6] or "-", row[6] or "", "发布时间", True),
        ]
        if dur:
            info_lines.append(("时长", dur, dur, "时长", False))
        info_lines.extend([
            ("播放/阅览", _fmt(row[7] or 0), str(row[7] or 0), "播放/阅览", False),
            ("点赞", _fmt(row[8] or 0), str(row[8] or 0), "点赞", False),
            ("评论", _fmt(row[9] or 0), str(row[9] or 0), "评论", False),
            ("分享", _fmt(row[10] or 0), str(row[10] or 0), "分享", False),
            ("收藏", _fmt(row[11] or 0), str(row[11] or 0), "收藏", False),
            ("弹幕", _fmt(row[12] or 0), str(row[12] or 0), "弹幕", False),
            ("投币", _fmt(row[13] or 0), str(row[13] or 0), "投币", False),
            ("标签", row[18] or "-", row[18] or "", "标签", False),
            ("分类", row[19] or "-", row[19] or "", "分类", False),
            ("音乐", row[20] or "-", row[20] or "", "音乐", False),
            ("链接", link or "-", link or "", "链接", False),
        ])
        for k, val, raw, copy_title, is_time in info_lines:
            row_f = QHBoxLayout()
            kl = QLabel(f"{k}:")
            kl.setFixedWidth(84)
            kl.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
            row_f.addWidget(kl)
            wl = QLabel(_wrappable(str(val)))
            wl.setWordWrap(True)
            wl.setTextFormat(Qt.PlainText)
            wl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            wl.setMinimumSize(1, 1)
            wl.setStyleSheet("font-size: 12px;")
            row_f.addWidget(wl, 1)
            if copy_title:
                self._attach_copy_menu(wl, raw, copy_title, is_time)
            v.addLayout(row_f)

        desc = row[15] or ""
        dh = QLabel("正文")
        dh.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
        v.addWidget(dh)
        desc_view = _ContentBrowser()
        desc_view.setFixedHeight(260)
        desc_view.setOpenExternalLinks(True)
        desc_view.setStyleSheet(
            "QTextBrowser { background: palette(base); border: 1px solid palette(shadow);"
            " color: palette(text); }")
        if desc:
            desc_view.setHtml(
                f"<div style='font-size:13px; line-height:1.7;"
                f" color:{theme.color('text')};'>"
                + html_lib.escape(desc).replace("\n", "<br>") + "</div>")
        else:
            desc_view.setHtml(
                f"<p style='color:{theme.color('muted')};'>（无正文）</p>")
        v.addWidget(desc_view)
        v.addStretch(1)

        bottom = QHBoxLayout()
        tip = QLabel("按 ESC 关闭")
        tip.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        bottom.addWidget(tip)
        bottom.addStretch(1)
        open_btn = QPushButton("打开链接")
        open_btn.setEnabled(bool(link))
        open_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(link)))
        bottom.addWidget(open_btn)
        copy_title_btn = QPushButton("复制标题")
        copy_title_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(row[4] or ""))
        bottom.addWidget(copy_title_btn)
        copy_desc_btn = QPushButton("复制正文")
        copy_desc_btn.setEnabled(bool(desc))
        copy_desc_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(desc))
        bottom.addWidget(copy_desc_btn)
        outer.addLayout(bottom)
        win.exec()

    def _db_context_menu(self, pos):
        sel = self._db_selected_row()
        if not sel:
            return
        menu = QMenu(self)
        act_detail = menu.addAction("查看内容详情")
        menu.addSeparator()
        act_open = menu.addAction("打开链接")
        act_copy = menu.addAction("复制链接")
        menu.addSeparator()
        author = (sel[0][5] or "").strip()
        if author:
            act_author = menu.addAction(f"筛选作者「{author}」")
        else:
            act_author = None
        menu.addSeparator()
        act_del = menu.addAction(f"删除选中（{len(sel)} 条）")
        act = menu.exec(self.db_table.viewport().mapToGlobal(pos))
        if act == act_detail:
            self._show_db_detail(sel[0])
        elif act == act_open:
            for row in sel:
                link = self._db_link(row)
                if link:
                    QDesktopServices.openUrl(QUrl(link))
        elif act == act_copy:
            QApplication.clipboard().setText(
                "\n".join(l for l in (self._db_link(r) for r in sel) if l))
            self.app.toast("已复制链接", "success")
        elif act_author is not None and act == act_author:
            self._db_set_author_filter(author)
        elif act == act_del:
            if QMessageBox.question(
                    self, "删除", f"确定删除 {len(sel)} 条记录？",
                    QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
                return
            plat = self._db_platform()

            def work():
                from toolbox import increment_db
                return sum(1 for row in sel if increment_db.delete_row(plat, row[0]))

            def done(n, err):
                if err:
                    self.app.toast("删除失败", "error")
                    return
                self.app.toast(f"已删除 {n} 条", "success")
                self._db_reload_tables(preserve_page=True)

            run_bg(work, done)

    # ==================== 详情窗 ====================

    def _show_detail(self, item):
        """弹二级窗口展示完整内容（ESC 关闭）。"""
        win = QDialog(self)
        win.setWindowTitle(f"详情 · {(item.get('title') or '')[:30]}")
        self._fit_dialog_to_screen(win, 1080, 720, 640, 400)

        outer = QVBoxLayout(win)
        outer.setContentsMargins(10, 10, 10, 6)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(4)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        plat_cn = platform_cn(item["platform"])
        title_lbl = QLabel(item.get("title", "") or "(无标题)")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold;")
        title_lbl.setWordWrap(True)
        v.addWidget(title_lbl)
        self._attach_copy_menu(title_lbl, item.get("title") or "", "标题")
        # 封面预览（右键：复制图片/复制链接/定位文件），无封面源则跳过
        self._add_detail_cover(v, item)
        # (行名, 显示值, 复制原文, 复制菜单名 None=不提供复制, 是否时间字段)
        dur = _fmt_duration_cn(item.get("duration"))
        # 时长缺失但本地有视频：显示「探测中…」占位，点击详情时才后台
        # ffprobe（此前扫描期逐视频探测，20 次子进程 ≈ 4s/轮，每次下载
        # 完成/切页都触发 → 进程风暴 + GIL 竞争 = 界面未响应）
        probe_path = ""
        if not dur:
            probe_path = next(
                (m["path"] for m in item.get("media_files", [])
                 if m["type"] == "video" and os.path.exists(m["path"])), "")
            if probe_path:
                dur = "探测中…"
        info_lines = [
            ("平台", plat_cn, plat_cn, "平台", False),
            ("作者", "@" + (item.get("author") or "-"),
             item.get("author") or "", "发布者", False),
        ]
        if dur:
            info_lines.append(("时长", dur, dur, "时长", False))
        info_lines.extend([
            ("播放/阅览", _fmt(item.get("play_count", 0)),
             str(item.get("play_count") or 0), "播放/阅览", False),
            ("点赞", _fmt(item.get("like_count", 0)),
             str(item.get("like_count") or 0), "点赞", False),
            ("评论", _fmt(item.get("comment_count", 0)),
             str(item.get("comment_count") or 0), "评论", False),
            ("发布时间", item.get("publish_time") or "-",
             item.get("publish_time") or "", "时间", True),
            ("采集时间", item.get("fetched_at") or "-",
             item.get("fetched_at") or "", "时间", True),
            ("源文件", item.get("file_path") or "-",
             item.get("file_path") or "", "文件路径", False),
            ("视频链接", item.get("video_url") or "-",
             item.get("video_url") or "", "作品链接", False),
            ("原始URL", item.get("raw_url") or "-",
             item.get("raw_url") or "", "原始链接", False),
        ])
        dur_lbl = None
        for k, val, raw, copy_title, is_time in info_lines:
            row_f = QHBoxLayout()
            kl = QLabel(f"{k}:")
            kl.setFixedWidth(84)
            kl.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
            row_f.addWidget(kl)
            wl = QLabel(_wrappable(str(val)))
            wl.setWordWrap(True)
            wl.setTextFormat(Qt.PlainText)
            wl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            # 显式最小尺寸：零宽空格后最长词仍可能比窄窗宽，
            # 最小尺寸强制为 1 才能彻底摆脱 QLabel minimumSizeHint 撑宽布局
            wl.setMinimumSize(1, 1)
            wl.setStyleSheet("font-size: 12px;")
            row_f.addWidget(wl, 1)
            if copy_title:
                self._attach_copy_menu(wl, raw, copy_title, is_time)
            if k == "时长" and probe_path:
                dur_lbl = wl
            v.addLayout(row_f)
        if probe_path and dur_lbl is not None:
            def _probe_work():
                return _probe_video_duration(probe_path)

            def _probe_done(sec, err):
                if sec:
                    item["duration"] = sec  # 回填条目，同条目再开详情不再探测
                    try:
                        dur_lbl.setText(_fmt_duration_cn(sec))
                    except RuntimeError:
                        pass  # 详情窗已关闭

            run_bg(_probe_work, _probe_done)
        desc = item.get("description") or ""
        if desc:
            dh = QLabel("正文")
            dh.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
            v.addWidget(dh)
            dl = QLabel(desc)
            dl.setWordWrap(True)
            # \n 在富文本模式下不生效，转 <br>；零宽空格须在转义前插入
            # （先转义再插会拆坏 &amp; 实体），长 URL 才能断行
            dl.setTextFormat(Qt.RichText)
            dl.setText(_wrappable(desc).replace("&", "&amp;")
                       .replace("<", "&lt;").replace(">", "&gt;")
                       .replace("\n", "<br>"))
            dl.setMinimumSize(1, 1)
            dl.setStyleSheet("font-size: 12px;")
            v.addWidget(dl)
            self._attach_copy_menu(dl, desc, "正文")
        # 媒体文件（实际下载的图片/视频，双击图片看大图、双击视频缩略图播放）
        # 缓存里可能残留下载前的旧路径；详情只展示真实存在的文件。
        mfs = [m for m in (item.get("media_files") or [])
               if isinstance(m, dict) and m.get("path") and os.path.isfile(m["path"])]
        if mfs:
            imgs = [m for m in mfs if m["type"] == "image"]
            vids = [m for m in mfs if m["type"] == "video"]
            mh = QLabel(f"媒体文件（{len(imgs)} 图 / {len(vids)} 视频）")
            mh.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
            v.addWidget(mh)
            if imgs or vids:
                # 流式布局：缩略图按窗口宽度自动换行（窄窗多行，不出横向滚动条）
                cells = [self._load_local_thumb_cell(im["path"], 128, is_video=False)
                         for im in imgs]
                cells += [self._load_local_thumb_cell(vd["path"], 128, is_video=True)
                          for vd in vids]
                grid_holder = QWidget()
                flow = _FlowLayout(grid_holder, spacing=4)
                for c in cells:
                    flow.addWidget(c)
                v.addWidget(grid_holder)
        v.addStretch(1)
        self._add_related_collections(v, item)

        # 底部操作栏
        bottom = QHBoxLayout()
        tip = QLabel("按 ESC 退出（拖动窗口边缘可调整大小）")
        tip.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        bottom.addWidget(tip)
        bottom.addStretch(1)
        exp_btn = QPushButton("导出预览图")
        exp_btn.setProperty("variant", "primary")
        exp_btn.clicked.connect(lambda: self._export_preview_image(item))
        bottom.addWidget(exp_btn)
        outer.addLayout(bottom)
        win.exec()

    def _add_related_collections(self, v, item):
        """详情窗集中显示同一作品的评论、弹幕归档产物。"""
        try:
            from toolbox.asset_related import comments_for, danmaku_for
            comments = comments_for(item.get("platform"), item.get("video_id"),
                                    entry_path=item.get("file_path") or "")
            if not comments.get("files"):
                comments = comments_for(item.get("platform"), item.get("video_id"))
            groups = [
                ("评论", comments),
                ("弹幕", danmaku_for(item.get("platform"), item.get("video_id"))),
            ]
        except Exception:
            return
        groups = [(label, data) for label, data in groups if data.get("files")]
        if not groups:
            return
        head = QLabel("关联采集资料")
        head.setStyleSheet("color: palette(placeholder-text); font-weight: bold;")
        v.addWidget(head)
        for label, data in groups:
            row = QHBoxLayout()
            names = "、".join(f["name"] for f in data["files"][:4])
            if len(data["files"]) > 4:
                names += f" 等 {len(data['files'])} 个文件"
            text = QLabel(f"{label}：{names}")
            text.setWordWrap(True)
            text.setTextFormat(Qt.PlainText)
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            text.setMinimumSize(1, 1)
            text.setStyleSheet("font-size: 12px;")
            text.setToolTip(data.get("dir") or "")
            row.addWidget(text, 1)
            btn = QPushButton(f"打开{label}目录")
            btn.clicked.connect(
                lambda _=False, p=data.get("dir"): (
                    os.startfile(p) if p and os.path.isdir(p) else None))
            row.addWidget(btn)
            v.addLayout(row)

    def _add_detail_cover(self, v, item):
        """详情窗封面预览：本地文件优先（视频同名官方封面/首图），网络封面兜底。

        右键菜单：复制图片（进剪贴板）/ 复制封面链接 / 打开媒体位置。
        无任何封面源时不占位。
        """
        mfs = item.get("media_files") or []
        vids = [m for m in mfs if m.get("type") == "video"]
        imgs = [m for m in mfs if m.get("type") == "image"]
        cu = (item.get("cover_url") or "").strip()
        local = ""
        if vids:  # 与视频同名的图片 = 官方封面（B站下载时同步保存）
            vstems = {Path(v["path"]).stem for v in vids}
            for im in imgs:
                stem = Path(im["path"]).stem
                if stem in vstems and stem.endswith("_封面"):
                    local = im["path"]
                    break
            if not local:
                for im in imgs:
                    if Path(im["path"]).stem in vstems:
                        local = im["path"]
                        break
        if not local and cu and not cu.startswith(("http://", "https://", "//")) \
                and os.path.exists(cu):
            local = cu
        if not local and imgs:  # 图文帖：首图即封面
            local = imgs[0]["path"]
        url = cu if cu.startswith(("http://", "https://", "//")) else ""
        if not local and not url:
            return

        state = {"img": None}
        lbl = QLabel("封面加载中...")
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setFixedSize(320, 200)
        lbl.setStyleSheet(
            "background: palette(alternate-base); border-radius: 6px; color: palette(placeholder-text);")
        v.addWidget(lbl)

        def load():
            try:
                if local and os.path.exists(local):
                    full = _asset_png_bytes(local)
                else:
                    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                                       "Chrome/126.0.0.0 Safari/537.36"}
                    # 图床防盗链：与列表缩略图同源的 Referer 规则
                    if "hdslb" in url or "bilibili" in url:
                        headers["Referer"] = "https://www.bilibili.com/"
                    elif "sinaimg" in url or "weibo" in url:
                        headers["Referer"] = "https://weibo.com/"
                    elif "xhscdn" in url or "xiaohongshu" in url:
                        headers["Referer"] = "https://www.xiaohongshu.com/"
                    full = _fetch_asset_bytes(url, headers)
                # 显示用小图在后台缩好（大封面主线程解码会卡 UI）；原图字节
                # 存 state 供「复制图片」时再解码（用户单次操作，无卡顿感）
                return full, _asset_thumbnail_bytes(full, 320, 200)
            except Exception:
                return None

        def done(data, err):
            try:
                if not data:
                    lbl.setText("封面不可用")
                    return
                full, small = data
                qimg = QImage.fromData(small)
                if qimg.isNull():
                    lbl.setText("封面不可用")
                    return
                state["data"] = full
                lbl.setPixmap(QPixmap.fromImage(qimg).scaled(
                    320, 200, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            except RuntimeError:
                pass  # 详情窗已关闭

        def menu(pos):
            m = QMenu(lbl)
            act_img = m.addAction("复制图片")
            act_img.setEnabled(state.get("data") is not None)
            act_url = m.addAction("复制封面链接")
            act_url.setEnabled(bool(url))
            act_open = m.addAction("打开媒体位置")
            act_open.setEnabled(bool(local) and os.path.exists(local))
            act = m.exec(lbl.mapToGlobal(pos))
            if act is act_img and state.get("data") is not None:
                img = QImage.fromData(state["data"])
                if not img.isNull():
                    QApplication.clipboard().setImage(img)
                    self.app.toast("已复制封面图片", "success")
            elif act is act_url and url:
                QApplication.clipboard().setText(
                    ("https:" + url) if url.startswith("//") else url)
                self.app.toast("已复制封面链接", "success")
            elif act is act_open and local and os.path.exists(local):
                self._reveal_media(local)

        lbl.setContextMenuPolicy(Qt.CustomContextMenu)
        lbl.customContextMenuRequested.connect(menu)
        run_bg(load, done)

    def _load_local_thumb_cell(self, path, size, is_video=False):
        """媒体网格单格：双击图片用系统看图器开大图 / 双击视频缩略图播放。

        视频先用 ffmpeg 抽首帧做封面（live 图 .mov 的静态帧），失败回退 占位。
        """
        if is_video:
            lbl = _ThumbLabel(lambda p=path: self._open_media(p))
            lbl.setText("")
        else:
            lbl = _ThumbLabel(lambda p=path: self._open_media(p))
            lbl.setText("")
        lbl.setFixedSize(size, size)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setStyleSheet("background: palette(alternate-base); border-radius: 4px;")
        lbl.setToolTip(path)

        # 右键缩略图 → 复制文件（可粘贴到文件夹/聊天软件）/ 打开媒体位置
        def _thumb_menu(pos):
            menu = QMenu(lbl)
            act_copy = menu.addAction("复制视频" if is_video else "复制图片文件")
            act = menu.addAction("打开媒体位置")
            chosen = menu.exec(lbl.mapToGlobal(pos))
            if chosen is act_copy:
                self._copy_files_to_clipboard([path])
            elif chosen is act:
                self._reveal_media(path)

        lbl.setContextMenuPolicy(Qt.CustomContextMenu)
        lbl.customContextMenuRequested.connect(_thumb_menu)

        def load():
            try:
                if is_video:
                    from toolbox.live_video import find_ffmpeg
                    from toolbox.media_process import run_media
                    exe = find_ffmpeg()
                    if not exe:
                        return None
                    r = run_media(
                        [exe, "-hide_banner", "-loglevel", "error", "-ss", "0.5",
                         "-i", path, "-vframes", "1", "-f", "image2", "pipe:1"],
                        capture_output=True, timeout=15,
                        max_output_bytes=_ASSET_THUMB_OUTPUT_BYTES)
                    data = r.stdout if r.returncode == 0 and len(r.stdout) > 100 else b""
                    if not data:  # 首帧 0.5s 失败（短视频/0.5s 处黑帧），重试第 0 秒
                        r = run_media(
                            [exe, "-hide_banner", "-loglevel", "error", "-ss", "0",
                             "-i", path, "-vframes", "1", "-f", "image2", "pipe:1"],
                            capture_output=True, timeout=15,
                            max_output_bytes=_ASSET_THUMB_OUTPUT_BYTES)
                        data = r.stdout if r.returncode == 0 else b""
                    return data or None
                return _asset_thumbnail_bytes(path, size, size)
            except Exception:
                return None

        def done(data, err):
            try:
                if data:
                    qimg = QImage.fromData(data)
                    if qimg.isNull():
                        return  # 损坏/非图片数据：保持占位，避免 null pixmap 警告刷屏
                    pix = QPixmap.fromImage(qimg).scaled(
                        size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    if is_video:
                        # 居中叠 ▶ 播放角标
                        canvas = QPixmap(size, size)
                        canvas.fill(Qt.transparent)
                        cp = QPainter(canvas)
                        cp.drawPixmap((size - pix.width()) // 2,
                                      (size - pix.height()) // 2, pix)
                        cp.setPen(QPen(QColor(0, 0, 0, 130), 1))
                        cp.setBrush(QColor(0, 0, 0, 110))
                        cp.drawEllipse(size // 2 - 17, size // 2 - 17, 34, 34)
                        cp.setPen(QPen(QColor("white"), 2))
                        tri = QPolygonF([QPointF(size / 2 - 6, size / 2 - 9),
                                         QPointF(size / 2 - 6, size / 2 + 9),
                                         QPointF(size / 2 + 10, size / 2)])
                        cp.setBrush(QColor("white"))
                        cp.drawPolygon(tri)
                        cp.end()
                        lbl.setPixmap(canvas)
                    else:
                        lbl.setPixmap(pix)
            except RuntimeError:
                pass  # 详情窗已关闭

        run_bg(load, done)
        return lbl

    def _fmt_time_val(self, raw, with_seconds: bool) -> str:
        """时间文本按带/不带秒重排（发布时间无秒、采集时间有秒）。"""
        s = str(raw or "").strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?", s)
        if not m:
            return s
        date, hh, mm, ss = m.groups()
        base = f"{date} {int(hh):02d}:{mm}"
        return f"{base}:{ss or '00'}" if with_seconds else base

    def _attach_copy_menu(self, w, raw, title, is_time=False):
        """详情窗字段右键「复制」菜单：按右键所在字段决定复制内容。

        时间字段两项（不带秒在前、带秒在后）；字段无内容时菜单置灰。
        """

        def show_menu(pos):
            raw_val = str(raw or "")
            menu = QMenu(w)
            if is_time:
                act_no = menu.addAction("复制时间（不带秒）")
                act_yes = menu.addAction("复制时间（带秒）")
            else:
                act_no = menu.addAction(f"复制{title}")
                act_yes = None
            if not raw_val.strip():
                for a in (act_no, act_yes):
                    if a:
                        a.setEnabled(False)
            act = menu.exec(w.mapToGlobal(pos))
            if act is None:
                return
            if is_time:
                text = self._fmt_time_val(raw_val, act is act_yes)
                QApplication.clipboard().setText(text)
                self.app.toast(f"已复制 {text}", "success")
            else:
                QApplication.clipboard().setText(raw_val)
                self.app.toast(f"已复制{title}", "success")

        w.setContextMenuPolicy(Qt.CustomContextMenu)
        w.customContextMenuRequested.connect(show_menu)

    def _reveal_media(self, path):
        """资源管理器中定位媒体文件（打开所在文件夹并选中）。"""
        if not os.path.exists(path):
            self.app.toast("媒体文件不存在或已被移动", "error")
            return
        import subprocess
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        except Exception as e:
            self.app.toast(f"打开媒体位置失败: {e}", "error")

    def _open_media(self, path):
        """用系统默认程序打开媒体文件（图片/视频）。"""
        try:
            os.startfile(path)
        except Exception as e:
            self.app.toast(f"打开失败: {e}", "error")

    def _copy_files_to_clipboard(self, paths):
        """媒体文件复制到剪贴板（Windows 文件复制，可粘贴到文件夹/聊天软件发送）。"""
        paths = [p for p in (paths or []) if p and os.path.exists(p)]
        if not paths:
            self.app.toast("媒体文件不存在或已被移动", "error")
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(os.path.normpath(p)) for p in paths])
        QApplication.clipboard().setMimeData(mime)
        if len(paths) == 1:
            self.app.toast(f"已复制 {os.path.basename(paths[0])}，可直接粘贴", "success")
        else:
            self.app.toast(f"已复制 {len(paths)} 个文件，可直接粘贴", "success")

    # ==================== 导出预览图 ====================

    def _export_preview_image(self, item):
        """导出单个条目的预览拼贴图（共享渲染服务）。"""
        def work():
            from toolbox.asset_preview import render_asset_preview
            return render_asset_preview(item)

        def done(result, err):
            if err:
                self.app.toast(f"导出预览图失败: {str(err)[:60]}", "error")
            else:
                self.app.toast("预览图已导出", "success")
                try:
                    os.startfile(result)
                except Exception:
                    pass

        self.app.toast("正在生成预览图...", "info")
        run_bg(work, done)

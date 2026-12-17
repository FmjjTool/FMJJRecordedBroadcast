"""重命名页（PySide6 版）：交互式重命名 — 三栏：文件夹 | 账户+类型 | 视频预览。

对应原版 gui/toolbox_pages.py RenamePage，功能一一对应：
- Tab「命名投稿」：
  * 栏1 两级列表：日期文件夹 + 文件夹内视频文件（点击跳转、当前项高亮）
  * 栏2 直播账户（单选）+ 直播类型（多选，按点击顺序编号 [N]，数字键 1-9 快捷切换）
  * 栏3 视频信息（ffprobe）+ 版本（无/有弹幕）+ 平台（配置单选）+ 标题三模式
    （自动提取/手动输入/不保留）+ 首中尾三帧预览 + 新文件名预览 + 确认/跳过 + 版权开关
  * Enter=确认（已标准命名则跳过）；Esc=跳过；标准命名文件提示「重新命名」
  * 重命名后用 ffmpeg 写入版权元数据
- Tab「参数设置」：账户/类型/平台卡片（上移/下移/删除/添加）、视频后缀、
  匹配阈值、附加信息、写入版权开关、横竖屏与抽帧默认参数、保存设置
"""

import errno
import os
import re
from pathlib import Path
import threading
import time

from PySide6.QtCore import QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QRadioButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QStyle, QStyleOptionButton,
    QStylePainter, QTabWidget, QTextEdit,
    QVBoxLayout, QWidget,
)

from toolbox.config_manager import get_rename_config, save_rename_config
from toolbox.date_folders import (
    date_folder_range, date_folder_value, format_date_range, scan_date_folders,
)
from toolbox.rename_engine import (
    extract_file_title, extract_time_str, is_standard_recording_name,
    rebase_companions, rebase_timeline_paths,
)
from toolbox.utils import (
    clean_special_chars, extract_date_range_from_filename,
    extract_start_datetime, is_video_file, video_end_date,
)

from toolbox.rename_preview import (
    RenamePreviewDefaults, default_choice, default_live_type, inspect_rename_video,
    load_rename_frames, preview_defaults, save_rename_parameters,
)
from gui_qt.common import FlowLayout, post_to_main, run_bg
from gui_qt import theme
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from toolbox import bili_upload as BU
from toolbox.image_safety import ImageSafetyError
from gui_qt.safe_image import qimage_from_raster


# Windows：ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION
_SHARING_WINERRORS = frozenset({32, 33})


def _is_sharing_violation(error):
    """文件正被占用（预览/播放器/杀软/同步盘）导致的改名失败。"""
    if getattr(error, "winerror", None) in _SHARING_WINERRORS:
        return True
    return getattr(error, "errno", None) in (errno.EACCES, errno.EBUSY, 32)


def _rename_with_retry(src, dst, attempts=6, delay=0.3):
    """改名；短暂占用时稍等重试（调用前已让本软件内的预览松手）。"""
    from toolbox.organize_engine import _locked_reader
    for attempt in range(attempts):
        try:
            with _locked_reader(src):
                os.rename(src, dst)
            return
        except OSError as error:
            if attempt + 1 >= attempts or not _is_sharing_violation(error):
                raise
            time.sleep(delay)


def _rename_dir_with_retry(src, dst, attempts=3, delay=0.2):
    """文件夹改名；被预览/同步盘短暂占用时重试，不打开目录句柄。"""
    for attempt in range(attempts):
        try:
            os.rename(src, dst)
            return
        except OSError as error:
            if attempt + 1 >= attempts or not _is_sharing_violation(error):
                raise
            time.sleep(delay)


class _LiveTypeCheckBox(QCheckBox):
    """在固定的勾选指示区显示顺序数字，保持类型名称及布局宽度稳定。"""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._selection_number = 0

    def set_selection_number(self, number):
        self._selection_number = number
        self.setAccessibleDescription(f"选择顺序：{number}" if number else "")
        self.update()

    def paintEvent(self, event):
        if not self.isChecked() or not self._selection_number:
            super().paintEvent(event)
            return

        option = QStyleOptionButton()
        self.initStyleOption(option)
        # 保留原生文字、焦点和悬停绘制，勾号由下面的顺序数字替代。
        option.state &= ~QStyle.State_On
        option.state |= QStyle.State_Off
        painter = QStylePainter(self)
        painter.drawControl(QStyle.CE_CheckBox, option)
        indicator = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        palette = theme.current_palette()
        fill = palette.color(QPalette.Highlight if self.isEnabled() else QPalette.Mid)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setBrush(fill)
        painter.setPen(QPen(fill, 1))
        painter.drawRoundedRect(QRectF(indicator).adjusted(0.5, 0.5, -0.5, -0.5), 3, 3)
        number_font = self.font()
        number_font.setPointSizeF(8.25)  # 96 DPI 下对应 11px。
        number_font.setBold(True)
        painter.setFont(number_font)
        painter.setPen(palette.color(QPalette.HighlightedText))
        painter.drawText(indicator, Qt.AlignCenter, str(self._selection_number))

    def on_theme_changed(self):
        self.update()


class _PreviewFrame(QLabel):
    """单个预览位的布局由父级决定，图片缩放不反过来挤占相邻预览位。"""

    def __init__(self, position):
        super().__init__(position)
        self.position = position
        self.source = None
        self.setAccessibleName(position + "预览")
        self.setAlignment(Qt.AlignCenter)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.setStyleSheet("background: palette(alternate-base); border-radius: 6px;"
                           " color: palette(placeholder-text);")

    def reset(self, message=""):
        self.source = None
        self.setText(message or self.position)
        self.setToolTip("")

    def show_frame(self, timestamp, raster):
        try:
            pixmap = QPixmap.fromImage(qimage_from_raster(raster)) if raster is not None else QPixmap()
        except ImageSafetyError:
            pixmap = QPixmap()
        if pixmap.isNull():
            self.reset("截图失败")
            return
        self.source = pixmap
        minutes, seconds = divmod(timestamp / 1000, 60)
        hours, minutes = divmod(int(minutes), 60)
        self.setToolTip(f"{self.position}  {hours:02d}:{minutes:02d}:{seconds:06.3f}")
        self._scale()

    def _scale(self):
        if self.source is not None and not self.size().isEmpty():
            ratio = self.devicePixelRatioF()
            pixmap = self.source.scaled(self.size() * ratio, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pixmap.setDevicePixelRatio(ratio)
            self.setPixmap(pixmap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._scale()


class RenamePage(BasePage):
    post_progress = Signal(str)

    def __init__(self, app):
        super().__init__(app)
        self._params_ready = False
        self.type_checks = {}
        self.folders = []
        self.current_folder = None
        self.current_videos = []
        self.current_video_idx = 0
        self.rename_config = get_rename_config()
        self.type_order = []      # 按点击顺序记录选中的类型
        self.title_mode = "none"  # none / auto / manual
        self.auto_title = ""
        self._load_token = None   # 防止过期截图/信息覆盖新文件
        self._preview_path = None
        self._inspected = None
        self._types_edited = False
        self._busy = False
        self._loaded_root = None
        self._params_loaded = False
        self._metadata_failed = set()
        self._posted_batches = set()
        self._post_cancel = threading.Event()
        self.card_count_labels = {}
        self._default_headers = []
        self._compact_params = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        self.sub_tabs = QTabWidget()
        layout.addWidget(self.sub_tabs, 1)
        self.sub_tabs.addTab(self._build_rename_tab(), "命名投稿")
        # 参数设置控件较重：先占位，预载任务或首次打开时再构建。
        self._params_placeholder = QWidget()
        self.sub_tabs.addTab(self._params_placeholder, "参数设置")

        self._rebuild_account_radios()
        self._set_title_mode("none")

        # 懒加载：先渲染框架，再加载内容（避免切换页面时卡顿）
        self.post_progress.connect(self._log)

    def _preload_params_tab(self):
        if self._params_ready or self._disposed:
            return
        self._params_ready = True
        tab = self._build_params_tab()
        index = self.sub_tabs.indexOf(self._params_placeholder)
        self.sub_tabs.removeTab(index)
        self._params_placeholder.deleteLater()
        self._params_placeholder = None
        self.sub_tabs.insertTab(1, tab, "参数设置")
        self._rebuild_type_checkboxes()
        self._rebuild_platform_radios()
        self._set_title_mode(self.title_mode)

    def _lazy_load(self):
        self._preload_params_tab()
        if self._params_loaded:
            return
        self._load_params_to_ui()
        self._params_loaded = True

    def ensure_ready(self):
        self._preload_params_tab()

    def preload_tasks(self):
        return (self._preload_params_tab, self._lazy_load)

    def has_active_tasks(self):
        return self._busy

    # ==================== 命名投稿 Tab（三栏） ====================

    def _build_rename_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(5)

        # 顶栏：刷新 + 文件夹计数 + 自动投稿 + 投稿入口（压成一行，给主体留高度）
        top = QHBoxLayout()
        refresh_btn = QPushButton("刷新")
        refresh_btn.setFixedWidth(72)
        refresh_btn.clicked.connect(self._refresh)
        top.addWidget(refresh_btn)
        self.folder_count_label = QLabel("")
        top.addWidget(self.folder_count_label)
        self.auto_upload = QCheckBox("本文件夹全部重命名完成后自动投稿")
        self.auto_upload.setChecked(bool(BU.load_settings().get("auto_upload", False)))
        self.auto_upload.toggled.connect(self._save_post_switch)
        self.auto_upload.setToolTip("本文件夹全部视频重命名完成后，自动打开投稿流程")
        top.addWidget(self.auto_upload)
        top.addStretch(1)
        self.progress_label = QLabel("")
        self.progress_label.setStyleSheet("color: palette(link);")
        top.addWidget(self.progress_label)
        self.post_btn = QPushButton("投稿已重命名视频")
        self.post_btn.setToolTip("打开投稿窗口；没有视频时也可配置并保存投稿模板")
        self.post_btn.clicked.connect(self._open_upload)
        top.addWidget(self.post_btn)
        v.addLayout(top)

        # 三栏主体
        split = QSplitter(Qt.Horizontal)
        v.addWidget(split, 1)

        # === 栏1: 文件夹 + 文件两级列表 ===
        col1 = QWidget()
        c1 = QVBoxLayout(col1)
        c1.setContentsMargins(0, 0, 0, 0)
        c1.setSpacing(3)
        c1.addWidget(self._section_label("日期文件夹"))
        self.folder_list = QListWidget()
        self.folder_list.setAlternatingRowColors(True)
        self.folder_list.itemClicked.connect(lambda _it: self._on_folder_click())
        c1.addWidget(self.folder_list, 3)
        c1.addWidget(self._section_label("文件列表"))
        self.file_list = QListWidget()
        self.file_list.setAlternatingRowColors(True)
        self.file_list.itemClicked.connect(self._on_file_click)
        c1.addWidget(self.file_list, 4)
        split.addWidget(col1)

        # === 栏2: 账户 + 类型 ===
        col2 = QWidget()
        c2 = QVBoxLayout(col2)
        c2.setContentsMargins(0, 0, 0, 0)
        c2.setSpacing(4)
        c2.addWidget(self._section_label("直播账户"))
        self.account_list = QListWidget()
        self.account_list.setAlternatingRowColors(True)
        self.account_list.itemSelectionChanged.connect(self._update_preview)
        c2.addWidget(self.account_list, 2)
        type_head = QHBoxLayout()
        type_head.setSpacing(6)
        type_head.addWidget(self._section_label("直播类型（多选）"))
        type_head.addStretch(1)
        type_hint = QLabel("按勾选顺序参与命名")
        type_hint.setStyleSheet("color: palette(placeholder-text); font-size: 10px;")
        type_head.addWidget(type_hint)
        c2.addLayout(type_head)
        self.type_box = QFrame()
        self.type_box.setObjectName("renameTypeBox")
        self.type_box.setStyleSheet(
            "QFrame#renameTypeBox { background: palette(base);"
            " border: 1px solid palette(mid); border-radius: 6px; }")
        self.type_grid = FlowLayout(self.type_box, spacing=8, center_items=True)
        self.type_grid.setContentsMargins(10, 8, 10, 8)
        self.type_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        c2.addWidget(self.type_box)
        self.type_checks = {}
        clear_btn = QPushButton("清除所有选择")
        clear_btn.clicked.connect(self._clear_all_types)
        c2.addWidget(clear_btn)
        split.addWidget(col2)

        # === 栏3: 视频信息 + 预览（操作按钮固定在下方，不随内容被裁） ===
        col3 = QWidget()
        c3 = QVBoxLayout(col3)
        c3.setContentsMargins(0, 0, 0, 0)
        c3.setSpacing(6)

        info_card = QFrame()
        info_card.setObjectName("renameInfoCard")
        info_card.setStyleSheet(
            "QFrame#renameInfoCard { background: palette(base);"
            " border: 1px solid palette(mid); border-radius: 6px; }")
        ic = QVBoxLayout(info_card)
        ic.setContentsMargins(10, 8, 10, 10)
        ic.setSpacing(6)
        ic.addWidget(self._section_label("视频信息"))
        self.video_info_label = QLabel("请选择左侧文件夹")
        self.video_info_label.setTextFormat(Qt.PlainText)
        self.video_info_label.setWordWrap(True)
        self.video_info_label.setStyleSheet("font-size: 12px;")
        self.video_info_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        ic.addWidget(self.video_info_label)

        # 版本
        ver_row = QHBoxLayout()
        ver_row.setSpacing(10)
        ver_row.addWidget(QLabel("版本"))
        self.version_group = QButtonGroup(self)
        self.ver_none_radio = QRadioButton("无弹幕")
        self.ver_none_radio.setChecked(True)
        self.ver_none_radio.clicked.connect(self._update_preview)
        self.ver_danmu_radio = QRadioButton("有弹幕")
        self.ver_danmu_radio.clicked.connect(self._update_preview)
        self.version_group.addButton(self.ver_none_radio)
        self.version_group.addButton(self.ver_danmu_radio)
        ver_row.addWidget(self.ver_none_radio)
        ver_row.addWidget(self.ver_danmu_radio)
        ver_row.addStretch(1)
        ic.addLayout(ver_row)

        # 平台
        plat_row = QHBoxLayout()
        plat_row.setSpacing(10)
        plat_row.addWidget(QLabel("平台"))
        self.platform_group = QButtonGroup(self)
        self.platform_box = QWidget()
        self.platform_layout = QHBoxLayout(self.platform_box)
        self.platform_layout.setContentsMargins(0, 0, 0, 0)
        self.platform_layout.setSpacing(12)
        plat_row.addWidget(self.platform_box, 1)
        ic.addLayout(plat_row)

        # 标题三模式：标签与按钮同一行，输入框单占一行
        trow = QHBoxLayout()
        trow.setSpacing(6)
        trow.addWidget(QLabel("标题"))
        self.title_auto_btn = QPushButton("自动提取")
        self.title_auto_btn.setCheckable(True)
        self.title_auto_btn.clicked.connect(lambda: self._set_title_mode("auto"))
        trow.addWidget(self.title_auto_btn)
        self.title_manual_btn = QPushButton("手动输入")
        self.title_manual_btn.setCheckable(True)
        self.title_manual_btn.clicked.connect(lambda: self._set_title_mode("manual"))
        trow.addWidget(self.title_manual_btn)
        self.title_none_btn = QPushButton("不保留")
        self.title_none_btn.setCheckable(True)
        self.title_none_btn.clicked.connect(lambda: self._set_title_mode("none"))
        trow.addWidget(self.title_none_btn)
        trow.addStretch(1)
        ic.addLayout(trow)
        self.title_entry = QLineEdit()
        self.title_entry.setPlaceholderText("手动输入标题...")
        self.title_entry.setReadOnly(True)
        self.title_entry.textChanged.connect(lambda _t: self._update_preview())
        ic.addWidget(self.title_entry)
        c3.addWidget(info_card)

        # 预览截图（占满剩余高度）
        c3.addWidget(self._section_label("预览截图"))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.preview_frames = [_PreviewFrame(name) for name in ("开头", "中间", "结尾")]
        for frame in self.preview_frames:
            row.addWidget(frame, 1)
        c3.addLayout(row, 1)

        # 新文件名预览
        c3.addWidget(self._section_label("新文件名"))
        self.new_name_label = QLabel("")
        self.new_name_label.setWordWrap(True)
        self.new_name_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.new_name_label.setStyleSheet(
            "background: palette(alternate-base); color: palette(link-visited);"
            " border-radius: 6px; padding: 6px 8px; font-size: 12px;")
        c3.addWidget(self.new_name_label)

        split.addWidget(col3)
        split.setSizes([250, 280, 520])

        # 固定操作栏：版权开关 + 跳过 / 确认，永远可见
        footer = QFrame()
        footer.setObjectName("renameFooter")
        footer.setStyleSheet(
            "QFrame#renameFooter { background: palette(alternate-base);"
            " border-radius: 8px; }")
        fv = QHBoxLayout(footer)
        fv.setContentsMargins(10, 6, 10, 6)
        fv.setSpacing(10)
        self.rename_extra_check = QCheckBox("写入版权属性")
        self.rename_extra_check.setToolTip(
            "写入标准版权标签（cprt）；MP4 在资源管理器里不显示「版权」，"
            "会同时写一份到「备注」，属性 → 详细信息 → 备注 可看到")
        self.rename_extra_check.setChecked(self.rename_config.append_extra_info)
        self.rename_extra_check.toggled.connect(self._on_extra_toggle)
        fv.addWidget(self.rename_extra_check)
        self.extra_preview_label = QLabel("")
        self.extra_preview_label.setStyleSheet(
            "color: palette(placeholder-text); font-size: 10px;")
        fv.addWidget(self.extra_preview_label, 1)
        self.skip_btn = QPushButton("跳过")
        self.skip_btn.setEnabled(False)
        self.skip_btn.clicked.connect(self._skip_video)
        fv.addWidget(self.skip_btn)
        self.confirm_btn = QPushButton("确认重命名 (Enter)")
        self.confirm_btn.setProperty("variant", "primary")
        self.confirm_btn.setEnabled(False)
        self.confirm_btn.clicked.connect(self._do_rename)
        fv.addWidget(self.confirm_btn)
        v.addWidget(footer)

        # 日志
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFixedHeight(64)
        v.addWidget(self.log_text)

        self._update_extra_preview()
        return w

    # ==================== 账户/类型 UI ====================

    @staticmethod
    def _section_label(text):
        """分区标题：比正文略重，不抢按钮焦点。"""
        lbl = QLabel(text)
        lbl.setStyleSheet("font-weight: 600; color: palette(text);")
        return lbl

    def _rebuild_account_radios(self):
        cfg = get_rename_config()
        current = self._current_account()
        if current not in cfg.account_list:
            current = default_choice(cfg.account_list, cfg.default_account)
        self.account_list.clear()
        self.account_list.addItems(cfg.account_list)
        if current:
            self.account_list.setCurrentRow(cfg.account_list.index(current))

    def _rebuild_type_checkboxes(self):
        """直播类型按可用宽度换行，勾选顺序仍决定命名顺序。"""
        while self.type_grid.count():
            item = self.type_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.type_checks = {}
        for t in get_rename_config().live_types:
            box = _LiveTypeCheckBox(t)
            box._toast_bound = True  # 直播类型是命名选项，不是开关功能。
            box.toggled.connect(lambda checked, name=t: self._on_type_toggled(name, checked))
            self.type_grid.addWidget(box)
            self.type_checks[t] = box
        self.type_grid.invalidate()
        self.type_box.updateGeometry()
        if self._types_edited:
            self._set_type_selection(self.type_order)
        else:
            self._apply_default_type()

    def _rebuild_platform_radios(self):
        cfg = get_rename_config()
        current = self._current_platform()
        # 清除旧按钮
        while self.platform_layout.count():
            item = self.platform_layout.takeAt(0)
            wgt = item.widget()
            if wgt:
                if isinstance(wgt, QRadioButton):
                    self.platform_group.removeButton(wgt)
                wgt.deleteLater()
        platforms = cfg.platform_list or ["抖音"]
        if current not in platforms:
            current = default_choice(platforms, cfg.default_platform)
        for p in platforms:
            rb = QRadioButton(p)
            rb.setChecked(p == current)
            rb.clicked.connect(self._update_preview)
            self.platform_group.addButton(rb)
            self.platform_layout.addWidget(rb)
        self.platform_layout.addStretch(1)
        self._update_preview()

    def _refresh_type_labels(self):
        """只更新固定指示区的顺序数字，勾选时不改变类型文字宽度。"""
        positions = {name: index + 1 for index, name in enumerate(self.type_order)}
        for name, box in getattr(self, "type_checks", {}).items():
            box.set_selection_number(positions.get(name, 0))

    def _on_type_toggled(self, name, checked):
        self._types_edited = True
        if checked and name not in self.type_order:
            self.type_order.append(name)
        elif not checked and name in self.type_order:
            self.type_order.remove(name)
        self._refresh_type_labels()
        self._update_preview()

    def _on_type_click(self, tname):
        """数字键 / 外部调用的统一切换入口。"""
        box = getattr(self, "type_checks", {}).get(tname)
        if box is not None:
            box.setChecked(not box.isChecked())
        else:
            self._on_type_toggled(tname, tname not in self.type_order)

    def _key_toggle_type(self, idx):
        types = get_rename_config().live_types
        if 0 <= idx < len(types):
            self._on_type_click(types[idx])

    def _set_type_selection(self, names):
        self.type_order = [name for name in names if name in self.type_checks]
        for name, box in self.type_checks.items():
            blocked = box.blockSignals(True)
            box.setChecked(name in self.type_order)
            box.blockSignals(blocked)
        self._refresh_type_labels()
        self._update_preview()

    def _apply_default_type(self):
        if self._types_edited:
            return
        orientation = self._inspected[0]["orientation"] if self._inspected else ""
        name = default_live_type(orientation, preview_defaults())
        self._set_type_selection([name] if name else [])

    def _clear_all_types(self):
        self._types_edited = True
        self._set_type_selection([])

    # ==================== 按键处理 ====================

    def keyPressEvent(self, event):
        # 参数设置里的数字键留给原生控件。
        if self.isVisible() and self.sub_tabs.currentIndex() == 0:
            ch = event.text()
            if ch.isdigit() and "1" <= ch <= "9":
                self._key_toggle_type(int(ch) - 1)
                return
        super().keyPressEvent(event)

    def on_return_press(self):
        """命名页回车确认或跳过，参数页由当前控件处理。"""
        if self.sub_tabs.currentIndex() != 0:
            return False
        if not self.current_videos:
            return
        if not (0 <= self.current_video_idx < len(self.current_videos)):
            return
        filename = os.path.basename(self.current_videos[self.current_video_idx])
        path = self.current_videos[self.current_video_idx]
        if self._is_standard_named(filename) and path not in self._metadata_failed:
            self._skip_video()
        else:
            self._do_rename()

    def on_escape_press(self):
        if self.sub_tabs.currentIndex() == 0:
            self._skip_video()

    # ==================== 文件夹 / 视频加载 ====================

    def on_dir_changed(self, path):
        self._refresh()

    def _refresh(self):
        if self._busy:
            return
        self._loaded_root = self.app.work_dir
        self.current_folder = None
        self.current_videos = []
        self.current_video_idx = 0
        self._clear_preview()
        self.confirm_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.folders = scan_date_folders(self.app.work_dir)
        self.folder_list.clear()
        if not self.folders:
            self.folder_list.addItem("（未找到日期文件夹）")
            self.folder_count_label.setText("无日期文件夹")
        else:
            for fn, _dt in reversed(self.folders):
                self.folder_list.addItem(f"{fn}")
            self.folder_count_label.setText(f"共 {len(self.folders)} 个文件夹")
        # 清空文件列表
        self.file_list.clear()
        self.file_list.addItem("（请选择文件夹）")
        self._log(f"扫描到 {len(self.folders)} 个日期文件夹")
        # 自动选中第一个文件夹
        if self.folders and self.isVisible():
            self._auto_select_first()

    def _on_folder_click(self):
        """点击文件夹，列出其中视频文件"""
        if self._busy:
            return
        item = self.folder_list.currentItem()
        if item is None:
            return
        line = item.text().strip()
        if not line or "未找到" in line:
            return
        folder_name = line.strip()
        folder_path = os.path.join(self.app.work_dir, folder_name)
        if not os.path.isdir(folder_path):
            return

        self.current_folder = folder_path
        self.confirm_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        # 列出视频文件到下方列表
        self.current_videos = []
        for f in sorted(os.listdir(folder_path)):
            fp = os.path.join(folder_path, f)
            if os.path.isfile(fp) and is_video_file(fp) and \
                    f.lower().endswith(self.rename_config.video_suffix):
                self.current_videos.append(fp)

        self.file_list.clear()
        if not self.current_videos:
            self._clear_preview()
            self.file_list.addItem("（无匹配视频）")
            return
        for fp in self.current_videos:
            self.file_list.addItem(f"{os.path.basename(fp)}")

        self.current_video_idx = 0
        self._load_current()

    def _on_file_click(self, item):
        """点击文件列表中某一项，跳转到该视频"""
        if self._busy:
            return
        idx = self.file_list.row(item)
        if 0 <= idx < len(self.current_videos):
            self.current_video_idx = idx
            self._load_current()

    def _auto_select_first(self):
        """自动选中第一个文件夹并加载"""
        if not self.folders or self.folder_list.count() == 0:
            return
        self.folder_list.setCurrentRow(0)
        self._on_folder_click()

    def _load_current(self):
        """加载当前索引的视频（唯一加载入口）"""
        if not self.current_videos or self.current_video_idx >= len(self.current_videos):
            total = len(self.current_videos)
            folder_name = os.path.basename(self.current_folder) if self.current_folder else ""
            self._log(f"文件夹处理完毕: {folder_name}（共 {total} 个）")
            self._clear_preview()
            self.video_info_label.setText(f"全部完成！（{total}/{total}）")
            self.confirm_btn.setEnabled(False)
            self.skip_btn.setEnabled(False)
            self.progress_label.setText(f"完成 {total} 个")
            if total and self.auto_upload.isChecked():
                self._post_completed_folder()
            return
        path = self.current_videos[self.current_video_idx]
        if not os.path.exists(path):
            self._log(f"文件不存在，自动跳过: {os.path.basename(path)}")
            self.current_video_idx += 1
            self._load_current()
            return
        self._load_video(path)

    def _is_standard_named(self, filename: str) -> bool:
        """检测是否已经是标准命名格式（YYYY-MM-DD[~YYYY-MM-DD]_HH-MM-SS_...）"""
        return is_standard_recording_name(filename)

    def _load_video(self, video_path):
        """加载单个视频的详细信息 + 截图（后台线程执行，避免卡 UI）"""
        filename = os.path.basename(video_path)
        folder_name = os.path.basename(self.current_folder)
        folder_date = date_folder_value(folder_name) or folder_name[:8]
        name_start, name_end = extract_date_range_from_filename(filename)
        date_str = name_start or folder_date
        self._ctx_start_compact = date_str
        self._ctx_end_compact = name_end if name_end and name_end > date_str else None
        self._ctx_start_dt = extract_start_datetime(filename, date_str)

        time_str = extract_time_str(filename)
        self.auto_title = extract_file_title(filename)

        self._ctx_date = format_date_range(
            date_str, self._ctx_end_compact or date_str, dashed=True)
        self._ctx_time = time_str
        if self._preview_path != video_path:
            self._types_edited = False
            self._set_type_selection([])
        self._preview_path = video_path
        self._inspected = None
        self._set_title_mode("none")  # 默认不保留

        total = len(self.current_videos)
        self.progress_label.setText(f"{self.current_video_idx + 1} / {total}")

        # 高亮当前文件
        for i in range(self.file_list.count()):
            it = self.file_list.item(i)
            it.setData(Qt.BackgroundRole, None)
            it.setData(Qt.ForegroundRole, None)
        self.file_list.setCurrentRow(self.current_video_idx)
        self.file_list.scrollToItem(
            self.file_list.item(self.current_video_idx) if self.current_video_idx < self.file_list.count() else None)

        # 先释放探测文件句柄并完成跨天目录扩展，再用同一视频的新路径抽帧。
        token = self._load_token = object()
        root = self._loaded_root
        for frame in self.preview_frames:
            frame.reset("加载中…")
        self.video_info_label.setText(f"{filename}\n加载中…")

        def cancelled():
            return self._load_token is not token

        def done(inspected, error):
            if cancelled():
                return
            self._inspected = inspected
            info = inspected[0] if inspected else None
            if info:
                text = (f"{filename}\n时间: {time_str}\n"
                        f"{info['resolution']} | {info['orientation']}\n"
                        f"{info['duration_str']} | {info['fps']} fps\n"
                        f"{info['file_size_str']} | {info['audio_codec']}")
            else:
                text = f"{filename}\n时间: {time_str}\n无法获取视频信息"
            self.video_info_label.setText(text)
            self._apply_video_date_range(video_path, info["duration"] if info else 0)
            self._preview_path = self.current_videos[self.current_video_idx]
            self._apply_default_type()
            self._update_preview()
            self._load_frames()

        run_bg(lambda: inspect_rename_video(root, video_path, cancel=cancelled), done, owner=self)

        # 检测是否已标准命名
        if self._is_standard_named(filename):
            self.confirm_btn.setText("重新命名（点击）")
            self.confirm_btn.setEnabled(True)
            self.skip_btn.setEnabled(True)
            self.skip_btn.setFocus()
            self._log(f"已是标准命名: {filename}")
        else:
            self.confirm_btn.setText("确认重命名 (Enter)")
            self.confirm_btn.setEnabled(True)
            self.skip_btn.setText("跳过")
            self.skip_btn.setEnabled(True)

    def _apply_video_date_range(self, video_path, duration=None):
        """按开始时间和视频时长补全结束日期，并把当前日期文件夹扩展成跨天范围。"""
        start = getattr(self, "_ctx_start_compact", "")
        if not start:
            return
        end = getattr(self, "_ctx_end_compact", None) or start
        name_start, name_end = extract_date_range_from_filename(
            os.path.basename(video_path))
        if name_start:
            end = max(end, name_end or start)
        if duration is None:
            computed = video_end_date(video_path, fallback_date=start)
        elif duration > 0:
            computed = video_end_date(
                video_path, duration=duration, fallback_date=start)
        else:
            computed = ""
        if computed:
            end = max(end, computed)
        self._ctx_end_compact = end
        self._ctx_date = format_date_range(start, end, dashed=True)
        if end > start:
            self._extend_folder_range(end)

    def _extend_folder_range(self, end_compact):
        """日期文件夹从 20261124 扩展为 20261124~20261126；同名目标存在时不覆盖。"""
        if not self.current_folder or not end_compact:
            return
        folder_name = os.path.basename(self.current_folder.rstrip("\\/"))
        start, current_end = date_folder_range(folder_name)
        if not start or not current_end or end_compact <= current_end:
            return
        suffix = re.sub(r"^~20\d{6}", "", folder_name[8:])
        new_name = f"{start}~{end_compact}{suffix}"
        new_path = os.path.join(os.path.dirname(self.current_folder), new_name)
        if os.path.exists(new_path):
            self._log(f"日期文件夹已存在，未扩展：{new_name}")
            return
        for path in list(self.current_videos):
            self._release_media_holders(path)
        old_path = self.current_folder
        old_key = os.path.normcase(os.path.abspath(old_path))
        try:
            _rename_dir_with_retry(old_path, new_path)
        except OSError as error:
            self._log(f"日期文件夹改名失败：{folder_name} → {new_name}（{error}）")
            return

        def rebase(path):
            if os.path.normcase(os.path.dirname(os.path.abspath(path))) != old_key:
                return path
            return os.path.join(new_path, os.path.basename(path))

        old_videos = list(self.current_videos)
        self.current_folder = new_path
        self.current_videos = [rebase(path) for path in self.current_videos]
        for old_video, new_video in zip(old_videos, self.current_videos):
            try:
                rebase_timeline_paths(old_video, new_video)
            except OSError as error:
                self._log(f"时间轴路径未更新：{os.path.basename(new_video)}（{error}）")
        self._metadata_failed = {rebase(path) for path in self._metadata_failed}
        self._posted_batches = {
            tuple((rebase(path), size, mtime) for path, size, mtime in signature)
            for signature in self._posted_batches}
        for index in range(self.folder_list.count()):
            item = self.folder_list.item(index)
            if item and item.text() == folder_name:
                item.setText(new_name)
                break
        self.folders = [(new_name if name == folder_name else name, label)
                        for name, label in self.folders]
        self._log(f"日期文件夹改为：{new_name}")

    def _ensure_end_date(self):
        """确认重命名前补算结束日期；后台信息未到时同步读取一次视频时长。"""
        if getattr(self, "_ctx_end_compact", None):
            return
        if not (0 <= self.current_video_idx < len(self.current_videos)):
            return
        self._apply_video_date_range(self.current_videos[self.current_video_idx])

    def _write_copyright_metadata(self, filepath, enabled, info):
        """同步写入元数据，完成后才允许投稿；失败保留已重命名的原视频。"""
        if not enabled or not info:
            return True, ""
        from toolbox import video_meta
        return video_meta.write_copyright(filepath, info)

    def _skip_video(self):
        """跳过当前视频，加载下一个；未标准命名的跳过项不会被自动投稿。"""
        if self._busy:
            return
        self.current_video_idx += 1
        self._load_current()

    def _on_extra_toggle(self, checked):
        """版权开关切换"""
        self.rename_config.append_extra_info = checked
        self.append_extra_check.setChecked(checked)
        save_rename_config(self.rename_config)
        self._update_extra_preview()

    def _update_extra_preview(self):
        if self.rename_extra_check.isChecked() and self.rename_config.extra_info:
            preview = self.rename_config.extra_info[:40] + (
                "..." if len(self.rename_config.extra_info) > 40 else "")
            self.extra_preview_label.setText(f"→ {preview}")
        else:
            self.extra_preview_label.setText("")

    # ==================== 标题模式 ====================

    def _set_title_mode(self, mode):
        self.title_mode = mode
        self.title_auto_btn.setChecked(mode == "auto")
        self.title_manual_btn.setChecked(mode == "manual")
        self.title_none_btn.setChecked(mode == "none")
        if mode == "manual":
            self.title_entry.setReadOnly(False)
            self.title_entry.setFocus()
        else:
            self.title_entry.setReadOnly(True)
            self.title_entry.clear()
        self._update_preview()

    # ==================== 文件名构建 ====================

    def _current_account(self):
        item = self.account_list.currentItem()
        return item.text() if item else ""

    def _current_platform(self):
        btn = self.platform_group.checkedButton()
        return btn.text() if btn else ""

    def _build_filename(self):
        account = self._current_account()
        # 按点击顺序排列类型
        type_str = "+".join(self.type_order) if self.type_order else ""
        version = "有弹幕" if self.ver_danmu_radio.isChecked() else "无弹幕"
        platform = self._current_platform()
        title = ""
        if self.title_mode == "auto":
            title = self.auto_title
        elif self.title_mode == "manual":
            title = self.title_entry.text().strip()
        date = getattr(self, "_ctx_date", "0000-00-00")
        time_str = getattr(self, "_ctx_time", "00-00-00")
        parts = [date, time_str]
        if account:
            parts.append(account)
        if type_str:
            parts.append(type_str)
        if version:
            parts.append(version)
        if platform:
            parts.append(platform)
        if title:
            t = clean_special_chars(title)
            if t:
                parts.append(t)
        suffix = self.rename_config.video_suffix
        if 0 <= self.current_video_idx < len(self.current_videos):
            suffix = Path(self.current_videos[self.current_video_idx]).suffix.lower() or suffix
        return "_".join(parts) + suffix

    def _update_preview(self):
        if not self._params_ready:
            return
        self.new_name_label.setText(self._build_filename())

    def _clear_preview(self):
        self._load_token = object()
        self._preview_path = self._inspected = None
        self._types_edited = False
        self._set_type_selection([])
        self.progress_label.clear()
        self.video_info_label.setText("请选择视频")
        self.new_name_label.clear()
        for frame in self.preview_frames:
            frame.reset()

    def _load_frames(self):
        inspected = self._inspected
        if not inspected or inspected[0]["duration"] <= 0:
            for frame in self.preview_frames:
                frame.reset("无法截图")
            return
        token = self._load_token = object()
        root, video, defaults = self._loaded_root, self._preview_path, preview_defaults()
        for frame in self.preview_frames:
            frame.reset("加载中…")

        def cancelled():
            return self._load_token is not token

        def display(index, timestamp, raster):
            if not cancelled():
                self.preview_frames[index].show_frame(timestamp, raster)

        def work():
            load_rename_frames(root, video, inspected, defaults, cancel=cancelled,
                               on_frame=lambda *args: post_to_main(display, *args))

        def done(result, error):
            if not cancelled():
                for frame in self.preview_frames:
                    if frame.source is None:
                        frame.reset("无法截图")

        run_bg(work, done, owner=self)

    # ==================== 重命名执行 ====================

    def _set_busy(self, busy):
        self._busy = busy
        for widget in (self.folder_list, self.file_list, self.account_list, self.type_box,
                       self.auto_upload, self.post_btn, self.sub_tabs,
                       self.rename_extra_check):
            widget.setEnabled(not busy)
        self.confirm_btn.setEnabled(not busy and self.current_video_idx < len(self.current_videos))
        self.skip_btn.setEnabled(not busy and self.current_video_idx < len(self.current_videos))

    def _release_media_holders(self, path):
        """本软件内其它页面（如视频操作预览）正占用该视频时，先让它松开文件句柄。"""
        for page in list(getattr(self.app, "pages", {}).values()):
            release = getattr(page, "release_media_file", None)
            if callable(release):
                try:
                    release(path)
                except Exception:  # 释放失败不阻断改名，重试会再兜一次
                    continue

    def _do_rename(self):
        if self._busy or not (0 <= self.current_video_idx < len(self.current_videos)):
            return
        if not self._current_account():
            self._log("请选择直播账户")
            return
        if not self.type_order:
            self._log("请至少选择一种直播类型")
            return
        self._ensure_end_date()
        if not (0 <= self.current_video_idx < len(self.current_videos)):
            return
        index = self.current_video_idx
        src = self.current_videos[index]
        new_name = self._build_filename()
        if Path(new_name).name != new_name or any(character in new_name for character in '<>:"/\\|?*'):
            self._log("新文件名包含非法字符，请检查账户/类型/标题")
            return
        dst = os.path.join(os.path.dirname(src), new_name)
        if src != dst and os.path.exists(dst):
            self._log(f"目标已存在: {new_name}")
            return
        enabled = self.rename_extra_check.isChecked()
        info = self.rename_config.extra_info.strip()
        root = self._loaded_root
        self._release_media_holders(src)
        self._set_busy(True)
        self._load_token = object()
        self._log("正在重命名并完成所选元数据处理…")
        def work():
            if src != dst:
                try:
                    _rename_with_retry(src, dst)
                except OSError as error:
                    if _is_sharing_violation(error):
                        raise OSError(
                            f"视频仍被占用，改名未执行：{os.path.basename(src)}"
                            "（可能有程序正在预览/播放或同步该文件，关闭后重试）"
                        ) from error
                    raise
            sidecars, sidecar_skipped = (
                rebase_companions(src, dst) if src != dst else ([], []))
            metadata_ok, message = self._write_copyright_metadata(dst, enabled, info)
            return metadata_ok, message, sidecars, sidecar_skipped
        def done(result, error):
            self._set_busy(False)
            if error:
                self._log(f"重命名失败: {error}")
                return
            metadata_ok, message, sidecars, sidecar_skipped = result
            self.current_videos[index] = dst
            self._preview_path = dst
            item = self.file_list.item(index)
            if item:
                item.setText(f"{new_name}")
            self._log(f"{os.path.basename(src)} → {new_name}")
            if sidecars:
                names = "、".join(os.path.basename(path) for path in sidecars[:4])
                more = "…" if len(sidecars) > 4 else ""
                self._log(f"同步重命名附属文件 {len(sidecars)} 个：{names}{more}")
            for reason in sidecar_skipped[:3]:
                self._log(f"附属文件跳过：{reason}")
            if message:
                self._log(message)
            if metadata_ok:
                self._metadata_failed.discard(src)
                self._metadata_failed.discard(dst)
            else:
                self._metadata_failed.add(dst)
                self._log("自动投稿已暂停。可按 Enter 重试；如不需要版权处理，取消勾选后再确认。")
            if root != self.app.work_dir:
                self._refresh()
                return
            if not metadata_ok:
                self._load_current()
                return
            self.current_video_idx = index + 1
            self._load_current()
        run_bg(work, done, owner=self)

    # ==================== 重命名完成后投稿 ====================
    def _save_post_switch(self, checked):
        settings = BU.load_settings()
        settings["auto_upload"] = bool(checked)
        try:
            BU.save_settings(settings)
        except OSError:
            self._log("投稿开关保存失败，请检查目录权限")

    def _open_upload(self):
        if self._busy:
            return
        ready = [path for path in self.current_videos
                 if self._is_standard_named(Path(path).name) and path not in self._metadata_failed]
        from gui_qt.bili_upload_dialog import open_upload_window
        open_upload_window(self, ready, blocked_paths=self._metadata_failed)

    def _post_completed_folder(self):
        if self._busy or not self.current_videos or self._loaded_root != self.app.work_dir:
            return
        paths = list(self.current_videos)
        if any(path in self._metadata_failed for path in paths):
            self._log("自动投稿暂停：元数据处理失败，请先完成处理")
            return
        config = {**BU.DEFAULTS, **BU.load_settings().get("upload", {}), "date": ""}
        try:
            actual = {str(path) for path in Path(self.current_folder).iterdir()
                      if path.is_file() and is_video_file(str(path))
                      and path.name.lower().endswith(self.rename_config.video_suffix)}
            if actual != set(paths):
                raise ValueError("文件夹的视频已变化，请重新选择文件夹完成重命名")
            BU.validate_renamed_videos(paths)
            metadata = BU.build_metadata(paths, config)
            signature = tuple((path, Path(path).stat().st_size, Path(path).stat().st_mtime_ns) for path in paths)
        except (ValueError, OSError) as error:
            self._log(f"自动投稿暂停：{error}")
            return
        if signature in self._posted_batches:
            return
        self._posted_batches.add(signature)
        self._set_busy(True)
        self._post_cancel.clear()
        count_text = f"{len(paths)} P" if len(paths) > 1 else "1 个视频"
        self._log(f"全部重命名及元数据处理完成，开始上传：{metadata['title']} · {count_text}")
        def work():
            uploader = BU.BiliUploader(cancel=self._post_cancel, on_progress=lambda current, total, text:
                self.post_progress.emit(f"{int(current * 100 / max(1, total))}% · {text}"))
            try:
                return uploader.run(paths, config)
            finally:
                uploader.close()
        def done(result, error):
            self._set_busy(False)
            if error:
                self._log(f"上传停止：{error}；本地视频保留，可在投稿窗口的历史里核对")
            else:
                state = "已投稿，等待审核" if result["state"] == "published" else "已上传未投稿"
                self._log(f"{state}：{result.get('bvid') or result.get('aid') or result['task']}")
            if self._loaded_root != self.app.work_dir:
                self._refresh()
                return
            self.confirm_btn.setEnabled(False)
            self.skip_btn.setEnabled(False)
        run_bg(work, done, owner=self)

    # ==================== 参数设置 Tab ====================

    def _build_params_tab(self):
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        # 上：账户列表 + 直播类型 + 直播平台 三列（均竖向卡片，占满剩余高度）
        cols = QHBoxLayout()
        cols.setSpacing(14)
        self.default_account = self._default_combo("默认直播账户", 108)
        self.default_platform = self._default_combo("默认直播平台", 100)
        self.portrait_type = self._default_combo("竖屏默认直播类型", 84)
        self.landscape_type = self._default_combo("横屏默认直播类型", 84)
        cols.addWidget(self._build_card_column("账户列表", "account", self.default_account), 31)
        cols.addWidget(self._build_card_column("直播类型", "type", self.portrait_type, self.landscape_type), 38)
        cols.addWidget(self._build_card_column("直播平台", "platform", self.default_platform), 31)
        outer.addLayout(cols, 1)

        # 下：设置收进一张卡片，参数与保存同一视觉块
        footer = QFrame()
        footer.setObjectName("renameParamsFooter")
        footer.setStyleSheet(
            "QFrame#renameParamsFooter { background: palette(alternate-base);"
            " border-radius: 8px; }")
        fv = QVBoxLayout(footer)
        fv.setContentsMargins(12, 8, 12, 10)
        fv.setSpacing(8)
        # 后缀、阈值、抽帧与操作按钮共用一行，窄窗口只将抽帧整组换行。
        first = QWidget()
        first.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._param_grid = QGridLayout(first)
        self._param_grid.setContentsMargins(0, 0, 0, 0)
        self._param_grid.setSpacing(10)
        self._param_grid.setColumnStretch(1, 1)
        inputs = QHBoxLayout()
        inputs.setSpacing(8)
        inputs.addWidget(QLabel("视频后缀"))
        self.suffix_entry = QLineEdit(self.rename_config.video_suffix)
        self.suffix_entry.setFixedWidth(76)
        inputs.addWidget(self.suffix_entry)
        inputs.addSpacing(4)
        inputs.addWidget(QLabel("匹配阈值"))
        self.threshold_entry = QLineEdit(str(self.rename_config.subtitle_match_threshold))
        self.threshold_entry.setFixedWidth(58)
        self.threshold_entry.setToolTip("字幕与视频名的相似度阈值（0–1，越大越严格）")
        inputs.addWidget(self.threshold_entry)
        self._param_grid.addLayout(inputs, 0, 0)
        self._offsets = self._build_offsets()
        actions = QHBoxLayout()
        actions.setSpacing(8)
        restore_btn = QPushButton("恢复默认")
        restore_btn.setToolTip("恢复默认账户、类型、平台和抽帧范围，点击保存设置后生效")
        restore_btn.setAutoDefault(True)
        restore_btn.clicked.connect(self._restore_defaults)
        actions.addWidget(restore_btn)
        save_btn = QPushButton("保存设置")
        save_btn.setAutoDefault(True)
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save_params)
        actions.addWidget(save_btn)
        self._param_grid.addLayout(actions, 0, 2)
        fv.addWidget(first)

        second = QHBoxLayout()
        second.setSpacing(8)
        second.addWidget(QLabel("附加信息"))
        self.extra_info_entry = QLineEdit()
        self.extra_info_entry.setPlaceholderText("写入版权/备注的附加信息，可留空")
        second.addWidget(self.extra_info_entry, 1)
        self.append_extra_check = QCheckBox("写入版权属性")
        self.append_extra_check.setToolTip(
            "写入标准版权标签（cprt）；MP4 在资源管理器里不显示「版权」，"
            "会同时写一份到「备注」，属性 → 详细信息 → 备注 可看到")
        second.addWidget(self.append_extra_check)
        fv.addLayout(second)
        outer.addWidget(footer)
        self._arrange_params(self.width())
        return w

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange_params(event.size().width())

    def _arrange_params(self, width):
        if not self._params_ready:
            return
        compact = width < 1000
        if self._compact_params == compact:
            return
        self._compact_params = compact
        for grid, choices in self._default_headers:
            grid.removeWidget(choices)
            if compact:
                grid.addWidget(choices, 1, 0, 1, 3, Qt.AlignLeft)
            else:
                grid.addWidget(choices, 0, 1)
        self._param_grid.removeWidget(self._offsets)
        if compact:
            self._param_grid.addWidget(self._offsets, 1, 0, 1, 3, Qt.AlignLeft)
        else:
            self._param_grid.addWidget(self._offsets, 0, 1, Qt.AlignCenter)

    def _build_offsets(self):
        offsets = QWidget()
        bounds = QHBoxLayout(offsets)
        bounds.setContentsMargins(0, 0, 0, 0)
        bounds.setSpacing(6)
        self.edge_min, self.edge_max, self.center_range = QSpinBox(), QSpinBox(), QSpinBox()
        self.center_range.setPrefix("± ")
        for name, spin in (("首尾最小偏移", self.edge_min), ("首尾最大偏移", self.edge_max),
                           ("中点前后范围", self.center_range)):
            spin.setAccessibleName(name)
            spin.setRange(0, RenamePreviewDefaults.MAX_SECONDS)
            spin.setSuffix(" 秒")
            spin.ensurePolished()
            text_width = spin.fontMetrics().horizontalAdvance(f"{spin.prefix()}{spin.maximum()}{spin.suffix()}")
            spin.setFixedWidth(max(118 if spin.prefix() else 100, text_width + 38))
        offsets.setToolTip("开头向后、结尾向前分别随机抽帧，中间在中点前后随机抽帧。短视频自动缩小范围。")
        bounds.addWidget(QLabel("首尾偏移"))
        bounds.addWidget(self.edge_min)
        bounds.addWidget(QLabel("至"))
        bounds.addWidget(self.edge_max)
        bounds.addSpacing(4)
        bounds.addWidget(QLabel("中点偏移"))
        bounds.addWidget(self.center_range)
        return offsets

    @staticmethod
    def _default_combo(label, width):
        combo = QComboBox()
        combo.setAccessibleName(label)
        combo.setFixedWidth(width)
        combo.setStyleSheet("QComboBox { padding: 4px 2px; }")
        combo.currentTextChanged.connect(lambda text: combo.setToolTip(f"{label} · {text}"))
        return combo

    def _refresh_default_choices(self, card_type):
        # 重新排序或增删时按名称保留尚未保存的选择。
        _, names, _ = self._get_cfg_list(card_type)
        fields = {
            "account": ((self.default_account, ""),),
            "type": ((self.portrait_type, "竖屏 "), (self.landscape_type, "横屏 ")),
            "platform": ((self.default_platform, ""),),
        }
        for combo, prefix in fields[card_type]:
            selected = combo.currentData()
            with QSignalBlocker(combo):
                combo.clear()
                if prefix:
                    combo.addItem(prefix + "不选", "")
                for name in names:
                    combo.addItem(prefix + name, name)
                    combo.setItemData(combo.count() - 1, prefix + name, Qt.ToolTipRole)
                view = combo.view()
                view.setMinimumWidth(min(320, view.sizeHintForColumn(0) + 30))
                combo.setCurrentIndex(max(0, combo.findData(selected)))
                combo.setEnabled(bool(names))
            combo.setToolTip(f"{combo.accessibleName()} · {combo.currentText()}")

    def _restore_defaults(self):
        self._set_defaults("", "抖音", RenamePreviewDefaults())

    def _set_defaults(self, account, platform, defaults):
        for combo, name in ((self.default_account, account), (self.default_platform, platform),
                            (self.portrait_type, defaults.portrait), (self.landscape_type, defaults.landscape)):
            combo.setCurrentIndex(max(0, combo.findData(name)))
        self.edge_min.setValue(defaults.edge_min)
        self.edge_max.setValue(defaults.edge_max)
        self.center_range.setValue(defaults.center_range)

    def _build_card_column(self, title, card_type, *combos):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        header = QWidget()
        header.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        grid = QGridLayout(header)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(4)
        grid.setColumnStretch(0, 1)
        head = QHBoxLayout()
        head.setSpacing(4)
        lbl = QLabel(title)
        lbl.setStyleSheet("font-weight: 600; font-size: 13px;")
        head.addWidget(lbl)
        count_lbl = QLabel("")
        count_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        head.addWidget(count_lbl)
        head.addStretch(1)
        grid.addLayout(head, 0, 0)
        choices = QWidget()
        defaults = QHBoxLayout(choices)
        defaults.setContentsMargins(0, 0, 0, 0)
        defaults.setSpacing(4)
        defaults.addWidget(QLabel("默认"))
        for combo in combos:
            defaults.addWidget(combo)
        self._default_headers.append((grid, choices))
        add_btn = QPushButton("添加")
        add_btn.setToolTip(f"新增一个{title[:-2] if title.endswith('列表') else title}")
        add_btn.clicked.connect(
            lambda: self._add_card_item(card_type))
        grid.addWidget(add_btn, 0, 2)
        v.addWidget(header)
        self.card_count_labels[card_type] = count_lbl

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet(
            "QScrollArea { background: palette(base);"
            " border: 1px solid palette(mid); border-radius: 6px; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }")
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(2, 2, 2, 2)
        box.setSpacing(4)
        scroll.setWidget(container)
        v.addWidget(scroll, 1)

        if card_type == "account":
            self.account_cards_layout = box
        elif card_type == "type":
            self.type_cards_layout = box
        elif card_type == "platform":
            self.plat_cards_layout = box
        return w

    def _mini_btn(self, text, slot, danger=False, tip="", icon=None):
        """小图标按钮：仅图标（无文字），带可选 tooltip（悬停提示）。

        箭头类按钮统一使用 ↑/↓ 文字符号（Unicode 单色，符合整套 UI 风格）；
        删除按钮显式使用线形图标；尺寸保持 36×30；
        tip 不为空时挂 setToolTip。
        """
        b = QPushButton(text)
        if icon:
            b.setProperty("explicitLineIconName", icon)
            b.setIcon(line_icon(
                icon, theme.current_palette().color(QPalette.ButtonText).name(), 16))
            b.setIconSize(QSize(16, 16))
        b.setFixedSize(36, 30)
        b.setCursor(Qt.PointingHandCursor)
        # 保留上下移文字符号在 36×30 框内的字号与居中方式
        b.setStyleSheet(
            "QPushButton { font-size: 16px; padding: 0px;"
            " border: 1px solid palette(mid); border-radius: 4px;"
            " background: palette(base); color: palette(window-text); }"
            "QPushButton:hover { background: palette(alternate-base);"
            " border-color: palette(link); }")
        if tip:
            b.setToolTip(tip)
        if danger:
            b.setStyleSheet(
                "QPushButton { font-size: 18px; padding: 0px;"
                " border: 1px solid palette(mid); border-radius: 4px;"
                " background: palette(light); color: palette(bright-text);"
                " font-weight: bold; }"
                "QPushButton:hover { background: palette(midlight); }")
        b.clicked.connect(slot)
        return b

    def _build_card_list(self, layout, items, card_type):
        """在 layout 中重建卡片列表"""
        while layout.count():
            item = layout.takeAt(0)
            wgt = item.widget()
            if wgt:
                wgt.deleteLater()
        count_lbl = getattr(self, "card_count_labels", {}).get(card_type)
        if count_lbl is not None:
            count_lbl.setText(f"{len(items)} 项")
        for i, name in enumerate(items):
            card = QFrame()
            card.setStyleSheet(
                "QFrame { background: palette(alternate-base); border-radius: 6px; }")
            h = QHBoxLayout(card)
            h.setContentsMargins(8, 3, 4, 3)
            h.setSpacing(2)
            drag_lbl = QLabel("⋮⋮")
            drag_lbl.setStyleSheet(
                "color: palette(placeholder-text); border: none; background: transparent;")
            drag_lbl.setFixedWidth(20)
            h.addWidget(drag_lbl)
            name_lbl = QLabel(name)
            name_lbl.setStyleSheet("border: none; background: transparent;")
            h.addWidget(name_lbl, 1)
            # 上移/下移用箭头文字，并加悬停提示；其他箭头位也保持一致
            h.addWidget(self._mini_btn(
                "↑", lambda _=False, idx=i: self._move_item(card_type, idx, -1),
                tip="上移"))
            h.addWidget(self._mini_btn(
                "↓", lambda _=False, idx=i: self._move_item(card_type, idx, 1),
                tip="下移"))
            h.addWidget(self._mini_btn(
                "", lambda _=False, nm=name: self._delete_card_item(card_type, nm),
                danger=True, tip="删除", icon="close"))
            layout.addWidget(card)
        layout.addStretch(1)

    def _get_card_layout(self, card_type):
        if card_type == "account":
            return self.account_cards_layout
        if card_type == "type":
            return self.type_cards_layout
        return self.plat_cards_layout

    def _get_cfg_list(self, card_type):
        cfg = get_rename_config()
        if card_type == "account":
            return cfg, cfg.account_list, "账户"
        if card_type == "type":
            return cfg, cfg.live_types, "类型"
        return cfg, cfg.platform_list, "平台"

    def _move_item(self, card_type, idx, direction):
        cfg, lst, _ = self._get_cfg_list(card_type)
        new_idx = idx + direction
        if 0 <= new_idx < len(lst):
            lst.insert(new_idx, lst.pop(idx))
            save_rename_config(cfg)
            # 只重建当前组卡片，不刷新全部
            self._build_card_list(self._get_card_layout(card_type), lst, card_type)
            self._rebuild_rename_radios(card_type)

    def _delete_card_item(self, card_type, name):
        cfg, lst, item_type = self._get_cfg_list(card_type)
        if name in lst:
            ret = QMessageBox.question(
                self, "确认", f"确定删除{item_type}「{name}」？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ret == QMessageBox.Yes:
                lst.remove(name)
                save_rename_config(cfg)
                self._build_card_list(self._get_card_layout(card_type), lst, card_type)
                self._rebuild_rename_radios(card_type)

    def _rebuild_rename_radios(self, card_type):
        self._refresh_default_choices(card_type)
        if card_type == "account":
            self._rebuild_account_radios()
        elif card_type == "type":
            self._rebuild_type_checkboxes()
        else:
            self._rebuild_platform_radios()

    def _add_card_item(self, card_type):
        titles = {
            "account": ("添加账户", "输入新账户名:"),
            "type": ("添加类型", "输入新类型名:"),
            "platform": ("添加平台", "输入新平台名:"),
        }
        title, prompt = titles[card_type]
        name, ok = QInputDialog.getText(self, title, prompt)
        if ok and name.strip():
            self._do_add(card_type, name.strip())

    def _do_add(self, card_type, name):
        cfg, lst, _ = self._get_cfg_list(card_type)
        if name not in lst:
            lst.append(name)
            save_rename_config(cfg)
            self._build_card_list(self._get_card_layout(card_type), lst, card_type)
            self._rebuild_rename_radios(card_type)

    def _load_params_to_ui(self):
        self.rename_config = get_rename_config()
        self._build_card_list(
            self.account_cards_layout, self.rename_config.account_list, "account")
        self._build_card_list(
            self.type_cards_layout, self.rename_config.live_types, "type")
        self._build_card_list(
            self.plat_cards_layout, self.rename_config.platform_list, "platform")
        self.suffix_entry.setText(self.rename_config.video_suffix)
        self.threshold_entry.setText(str(self.rename_config.subtitle_match_threshold))
        self.extra_info_entry.setText(self.rename_config.extra_info)
        self.append_extra_check.setChecked(self.rename_config.append_extra_info)
        for kind in ("account", "type", "platform"):
            self._refresh_default_choices(kind)
        self._set_defaults(self.rename_config.default_account, self.rename_config.default_platform,
                           preview_defaults())
        self._sync_extra_preview()

    def _sync_extra_preview(self):
        # 同步到命名页时不触发版权开关自己的保存逻辑。
        with QSignalBlocker(self.rename_extra_check):
            self.rename_extra_check.setChecked(self.rename_config.append_extra_info)
        self._update_extra_preview()

    def _save_params(self):
        if self.edge_min.value() > self.edge_max.value():
            self.app.toast("首尾偏移的起始值不能大于结束值", "warning")
            self.edge_min.setFocus()
            return
        suffix = self.suffix_entry.text().strip() or get_rename_config().video_suffix
        if not suffix.startswith("."):
            suffix = "." + suffix
        if not re.fullmatch(r"\.[a-zA-Z0-9]{1,12}", suffix):
            self.app.toast("请输入有效的视频后缀，例如 .mp4", "warning")
            self.suffix_entry.setFocus()
            return
        try:
            threshold = float(self.threshold_entry.text().strip())
            if not 0 <= threshold <= 1:
                raise ValueError
        except ValueError:
            self.app.toast("匹配阈值须为 0 到 1 之间的数字", "warning")
            self.threshold_entry.setFocus()
            return
        previous = preview_defaults()
        previous_account = default_choice(self.rename_config.account_list, self.rename_config.default_account)
        previous_platform = default_choice(self.rename_config.platform_list, self.rename_config.default_platform)
        try:
            defaults = RenamePreviewDefaults(
                portrait=self.portrait_type.currentData(), landscape=self.landscape_type.currentData(),
                edge_min=self.edge_min.value(), edge_max=self.edge_max.value(),
                center_range=self.center_range.value(),
            )
            self.rename_config = save_rename_parameters(
                defaults, default_account=self.default_account.currentData() or "",
                default_platform=self.default_platform.currentData() or "",
                video_suffix=suffix, subtitle_match_threshold=threshold,
                extra_info=self.extra_info_entry.text().strip(),
                append_extra_info=self.append_extra_check.isChecked(),
            )
        except ValueError:
            self.app.toast("请检查各列默认选项和附加信息后重试", "warning")
            return
        except (OSError, RuntimeError):
            self.app.toast("参数未保存，请检查配置文件是否可写后重试", "error")
            return
        self.suffix_entry.setText(self.rename_config.video_suffix)
        self._sync_extra_preview()
        if previous_account != self.rename_config.default_account:
            matches = self.account_list.findItems(self.rename_config.default_account, Qt.MatchExactly)
            if matches:
                self.account_list.setCurrentItem(matches[0])
        if previous_platform != self.rename_config.default_platform:
            for button in self.platform_group.buttons():
                if button.text() == self.rename_config.default_platform:
                    button.setChecked(True)
                    break
            self._update_preview()
        if self._inspected and not self._busy:
            self._apply_default_type()
            if (previous.edge_min, previous.edge_max, previous.center_range) != (
                    defaults.edge_min, defaults.edge_max, defaults.center_range):
                self._load_frames()
        self.app.toast("参数已保存", "success")

    # ==================== 日志 ====================

    def _log(self, msg):
        self.log_text.append(str(msg))

    def on_show(self):
        if not self._params_loaded:
            self._lazy_load()
        if self._loaded_root != self.app.work_dir or not self.folders:
            self._refresh()

    def on_theme_changed(self):
        self._refresh_type_labels()
        for box in self.type_checks.values():
            box.on_theme_changed()
        color = theme.current_palette().color(QPalette.ButtonText).name()
        for button in self.findChildren(QPushButton):
            name = button.property("explicitLineIconName")
            if name:
                button.setIcon(line_icon(name, color, 16))

    def shutdown(self):
        self._post_cancel.set()
        self._load_token = object()
        for frame in self.preview_frames:
            frame.reset()

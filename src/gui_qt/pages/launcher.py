"""快捷跳转页（PySide6 版）：外部软件 / 网站收藏夹启动器。

- 功能 tab：右侧独立窄栏以圆形按钮切换「网站 / 软件」，不遮挡内容
  · 网站：多层收藏夹网格（类似苹果 Safari 个人收藏：文件夹进入 / 返回 / 面包屑 /
    全层级搜索 / 编辑改名移动删除 / 新建文件夹 / 添加网站 / 清空 / 导入浏览器收藏夹 HTML）；
    旧版设置页遗留的 http/https 链接会自动迁入收藏夹根层
  · 程序：保留原 4×3 分页面板（每页 12 项）——‹ › 按钮/页码指示/滚轮滑动翻页，
    点击启动；支持 150px 图标
- 设置 tab：只配置软件（程序）：名称/路径 输入（实时同步）+ 图标预览 + 上移/下移/删除
  + 每项独立「跟随进程树」勾选 + 添加软件 / 保存并刷新面板
- 启动：文件 → os.startfile（不存在则警告）；收藏夹链接 → 浏览器
- 跟随进程树：按每项勾选决定；勾选项启动后纳入 Job Object，本工具退出时整棵进程树一并关闭
"""

import copy
import os
import threading
import time
import webbrowser
from collections import OrderedDict
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QIcon, QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QStackedWidget, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from toolbox import launcher_bookmarks as bookmark_data
from toolbox.config_manager import load_convert_config, save_convert_config

from gui_qt import common, theme
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from toolbox.process_tree import (
    assign_job, close_job, create_kill_job, create_suspended_process,
    is_fully_qualified_windows_path, resume_suspended_process,
    terminate_job_preserving_handle,
)

CARD_SOFT_QSS = (
    "QToolButton { background: palette(alternate-base);"
    " border: 1px solid palette(shadow);"
    " border-radius: 12px; font-size: 12px; color: palette(text); padding: 6px; }"
    "QToolButton:hover { background: palette(midlight); border-color: palette(highlight); }")

# 页面级样式：只使用 objectName / 属性限定，不写裸控件选择器
LAUNCHER_PAGE_QSS = """
QFrame#launcherTreeBar { background: palette(base); border: 1px solid palette(shadow); border-radius: 10px; }
QPushButton#railDot { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 14px; padding: 0; }
QPushButton#railDot:hover { background: palette(midlight); border-color: palette(highlight); }
QPushButton#railDot:checked { background: palette(highlight); border-color: palette(highlight); }
QPushButton#railDot:focus { border-color: palette(highlight); }
QLabel#railLabel { background: transparent; border: none; color: palette(window-text); font-size: 12px; }
QFrame#sitesToolbar { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
QFrame#sitesGridHost { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
QToolButton#siteTile { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px;
    font-size: 12px; color: palette(text); padding: 6px; }
QToolButton#siteTile:hover { background: palette(alternate-base); border-color: palette(link); color: palette(link); }
QToolButton#siteTile[kind="folder"] { background: palette(alternate-base); }
QToolButton#siteTile[kind="folder"]:hover { background: palette(midlight); border-color: palette(link); color: palette(link); }
QLabel#siteTitle { background: transparent; border: none; color: palette(window-text); font-size: 15px; font-weight: bold; }
QLabel#siteCount { background: transparent; border: none; color: palette(placeholder-text); font-size: 11px; }
QLabel#sitePath { background: transparent; border: none; color: palette(placeholder-text); font-size: 11px; }
QLabel#siteCrumbSep { background: transparent; border: none; color: palette(placeholder-text); font-size: 12px; }
QLabel#siteCrumbCurrent { background: transparent; border: none; color: palette(window-text); font-size: 12px; font-weight: bold; }
QPushButton#siteCrumbButton { background: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 6px;
    padding: 2px 6px; font-size: 12px; color: palette(link); }
QPushButton#siteCrumbButton:hover { background: palette(midlight); border-color: palette(highlight); }
QLabel#siteEmpty, QLabel#panelEmpty { background: transparent; border: none; color: palette(placeholder-text); font-size: 11px; }
QPushButton#siteEditBtn:checked { background: palette(base); border: 1px solid palette(highlight); color: palette(link); font-weight: bold; }
QFrame#configListHost { background: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
QLabel#configEmpty { background: transparent; border: none; color: palette(placeholder-text); font-size: 11px; }
"""

# 程序卡片图标浮动缩放区间：下限保证小窗口也清晰可见，上限防止大窗口溢出卡片
ICON_MIN, ICON_MAX = 88, 168
# 网站收藏夹固定高度与图标尺寸；列宽均分可用空间，不留整条余量
SITE_ICON_MIN, SITE_ICON_MAX = 48, 48
SITE_TILE_WIDTH = 144
SITE_TILE_HEIGHT = 118
SITE_ICON_CACHE_LIMIT = 512
SITE_ICON_FAIL_LIMIT = 512
SITE_ICON_SCROLL_DELAY = 90
_LINKED_BLOCKED = threading.Event()
_RETAINED_LINKED = []


@dataclass
class _LinkedProcess:
    job: object
    proc: object
    assigned: bool
    terminated: bool = False
    job_close_attempted: bool = False
    job_close_ok: bool = False
    cleanup_failed: bool = False
    job_pending: bool = False
    creation_pending: bool = False
    assignment_pending: bool = False


def _retain_linked_cleanup(record):
    """Keep uncertain native ownership reachable without retrying its number."""
    record.cleanup_failed = True
    _LINKED_BLOCKED.set()
    if not any(item is record for item in _RETAINED_LINKED):
        _RETAINED_LINKED.append(record)


class _CardButton(QToolButton):
    """启动器卡片：图标在上文字在下，图标尺寸随卡片大小浮动缩放（固定下限/上限）。

    QToolButton 默认水平 size policy 是 Fixed，卡片会被锁死在 sizeHint 宽度
    （无图标时塌缩到几十像素），必须显式 Expanding 才能撑满网格格子。
    """

    def __init__(self, parent=None, *, min_width=150, min_height=150,
                 icon_min=ICON_MIN, icon_max=ICON_MAX):
        super().__init__(parent)
        self._pix = None
        self._scaled_side = 0
        self._scaled_pix = None
        self._icon_min = icon_min
        self._icon_max = icon_max
        self.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(min_height)
        self.setMinimumWidth(min_width)

    def set_icon_pixmap(self, pix: QPixmap):
        self._pix = pix
        self._scaled_side = 0
        self._scaled_pix = None
        self._apply_icon_size()

    def _apply_icon_size(self):
        if self._pix is None or self._pix.isNull():
            return
        side = max(self._icon_min, min(self._icon_max, min(self.width(), self.height()) - 64))
        if side == self._scaled_side and self._scaled_pix is not None:
            return
        if max(self._pix.width(), self._pix.height()) == side:
            scaled = self._pix
        else:
            scaled = self._pix.scaled(side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._scaled_side = side
        self._scaled_pix = scaled
        self.setIcon(QIcon(scaled))
        self.setIconSize(QSize(side, side))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_icon_size()


def _is_link_item(item) -> bool:
    """旧版链接快捷项判断（与数据层保持一致）。"""
    return bookmark_data.is_link_item(item)


def _item_display_name(item, index) -> str:
    name = str(item.get("name", "") or "").strip()
    if name:
        return name
    path = str(item.get("path", "") or "").strip()
    if path:
        return path
    return f"未命名{index + 1}"


class _BookmarkEditDialog(QDialog):
    """收藏夹条目编辑：改名、改网址（链接）、移动到其它文件夹；新建网站复用同一表单。"""

    def __init__(self, parent, *, node, choices, current_parent, is_new=False):
        super().__init__(parent)
        self.node = node
        self.choices = choices
        self.is_new = bool(is_new)
        self.action = ""
        is_folder = node.get("kind") == "folder"
        if self.is_new:
            self.setWindowTitle("添加网站")
        else:
            self.setWindowTitle("编辑文件夹" if is_folder else "编辑网站")
        self.setModal(True)
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)
        self.name_edit = QLineEdit(str(node.get("name", "")))
        self.name_edit.setPlaceholderText("名称")
        self.name_edit.setMaxLength(bookmark_data.MAX_NAME_LENGTH)
        form.addRow("名称", self.name_edit)
        self.url_edit = None
        if not is_folder:
            self.url_edit = QLineEdit(str(node.get("url", "")))
            self.url_edit.setPlaceholderText("https://example.com")
            self.url_edit.setMaxLength(bookmark_data.MAX_URL_LENGTH)
            form.addRow("网址", self.url_edit)
        self.position_combo = QComboBox()
        self.position_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.position_combo.setMinimumContentsLength(8)
        self.position_combo.setMinimumWidth(240)
        current_index = 0
        for index, (label, children) in enumerate(choices):
            self.position_combo.addItem(label)
            self.position_combo.setItemData(index, label, Qt.ToolTipRole)
            if children is current_parent:
                current_index = index
        self.position_combo.setCurrentIndex(max(0, current_index))
        form.addRow("所在位置", self.position_combo)
        layout.addLayout(form)

        self.error_lbl = QLabel("")
        self.error_lbl.setObjectName("bookmarkEditError")
        self.error_lbl.setProperty("role", "caption")
        self.error_lbl.setStyleSheet(
            "QLabel#bookmarkEditError { color: palette(bright-text); font-size: 11px;"
            " background: transparent; border: none; }")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.hide()
        layout.addWidget(self.error_lbl)

        buttons = QDialogButtonBox()
        self.delete_btn = QPushButton("删除")
        self.delete_btn.setProperty("variant", "danger")
        cancel_btn = QPushButton("取消")
        cancel_btn.setProperty("variant", "secondary")
        self.save_btn = QPushButton("添加" if self.is_new else "保存")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.setDefault(True)
        if not self.is_new:
            buttons.addButton(self.delete_btn, QDialogButtonBox.DestructiveRole)
        buttons.addButton(cancel_btn, QDialogButtonBox.RejectRole)
        buttons.addButton(self.save_btn, QDialogButtonBox.AcceptRole)
        buttons.rejected.connect(self.reject)
        self.delete_btn.clicked.connect(self._on_delete)
        self.save_btn.clicked.connect(self._on_save)
        layout.addWidget(buttons)

    def _show_error(self, message, widget):
        self.error_lbl.setText(message)
        self.error_lbl.show()
        widget.setFocus()

    def _on_save(self):
        url = None
        if self.url_edit is not None:
            try:
                url = bookmark_data.validate_http_link(self.url_edit.text())
            except ValueError as error:
                self._show_error(str(error), self.url_edit)
                return
            try:
                name = bookmark_data.validate_link_name(self.name_edit.text(), url)
            except ValueError as error:
                self._show_error(str(error), self.name_edit)
                return
        else:
            try:
                name = bookmark_data.validate_node_name(self.name_edit.text())
            except ValueError as error:
                self._show_error(str(error), self.name_edit)
                return
        self.name_edit.setText(name)
        if self.url_edit is not None:
            self.url_edit.setText(url)
        self.action = "save"
        self.accept()

    def _on_delete(self):
        self.action = "delete"
        self.accept()


class LauncherPage(BasePage):
    PAGE_SIZE = 12  # 每页 4×3

    def __init__(self, app):
        super().__init__(app)
        self.items = load_convert_config().get("launcher_items", [])
        self._bookmark_state, self._bookmark_revision = self._load_initial_bookmarks()
        self._migrate_legacy_launcher_links()
        # Job handle 与 leader 的所有权记录；不确定收尾项保持可达。
        self._linked = []
        self._page = 0  # 当前程序面板页码（0 起）
        self._apps_rows = 0
        self._icon_events = {}
        self._mode = "sites"
        self._site_path = []  # 当前所在文件夹的索引路径（从根层 children 开始）
        self._site_editing = False
        self._site_cols = 5
        self._site_rows = 0
        self._site_cells = []
        self._site_empty_label = None
        self._site_theme_icons = []  # [(card, icon_name, side)] 默认线形图标，切主题时重生成
        self._program_theme_icons = []
        self._site_icon_cache = OrderedDict()  # 已解码站点图标缓存（source -> QPixmap）
        self._site_icon_failed = set()  # 解码失败的图标源不再重复触发子进程
        self._site_icon_targets = []  # [(cell, card, source)] 当前视图的待加载卡片
        self._default_icon_cache = {}  # (name, color, side) -> QPixmap
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._refresh_sites_view)
        self._site_resize_timer = QTimer(self)
        self._site_resize_timer.setSingleShot(True)
        self._site_resize_timer.setInterval(120)
        self._site_resize_timer.timeout.connect(self._relayout_site_grid)
        self._site_scroll_timer = QTimer(self)
        self._site_scroll_timer.setSingleShot(True)
        self._site_scroll_timer.setInterval(SITE_ICON_SCROLL_DELAY)
        self._site_scroll_timer.timeout.connect(self._load_visible_site_icons)

        self.setObjectName("launcherPage")
        self.setStyleSheet(LAUNCHER_PAGE_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # 进程树控制行（跟随与否改为每项单独勾选）
        tree_bar = QFrame()
        tree_bar.setObjectName("launcherTreeBar")
        tree_row = QHBoxLayout(tree_bar)
        tree_row.setContentsMargins(12, 8, 12, 8)
        tree_row.setSpacing(8)
        hint = QLabel("跟随进程树：在「设置」页勾选启动项，退出工具时一并关闭其进程树")
        hint.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")
        hint.setWordWrap(True)
        tree_row.addWidget(hint, 1)
        self.stop_all_btn = QPushButton("停止已链接软件")
        self.stop_all_btn.setProperty("variant", "danger")
        self.stop_all_btn.clicked.connect(self._stop_all_linked)
        tree_row.addWidget(self.stop_all_btn)
        self.linked_lbl = QLabel(
            "", styleSheet="color: palette(placeholder-text); font-size: 11px;")
        tree_row.addWidget(self.linked_lbl)
        layout.addWidget(tree_bar)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.tabs.addTab(self._build_panel(), "功能")
        self.tabs.addTab(self._build_config(), "设置")
        self._refresh_panel()
        self._refresh_linked_lbl()

    @staticmethod
    def _load_initial_bookmarks():
        try:
            return bookmark_data.load_bookmark_state()
        except Exception:
            try:
                return bookmark_data.normalize_state(bookmark_data.empty_state())
            except Exception:
                return bookmark_data.empty_state(), ""

    def _migrate_legacy_launcher_links(self):
        """把旧版 launcher_items 里的 http/https 链接一次性迁入收藏夹根层。

        复用同一份锁定文档事务同时保存两个键；读取失败或版本冲突时保持原样，
        页面仍按旧版方式显示这些链接，不丢数据、不中断页面加载。
        """
        try:
            if not isinstance(self.items, list):
                self.items = []
            if not any(bookmark_data.is_link_item(item) for item in self.items):
                return
            from toolbox.config_manager import (
                load_launcher_items_with_revision,
                migrate_launcher_links_settings,
            )
            items, items_revision = load_launcher_items_with_revision()
            new_state, new_items, moved = bookmark_data.migrate_legacy_links(
                self._bookmark_state, items)
            if not moved:
                return
            state, state_revision, saved_items, _ = migrate_launcher_links_settings(
                new_state, self._bookmark_revision, new_items, items_revision)
            self._bookmark_state = state
            self._bookmark_revision = state_revision
            self.items = saved_items
        except Exception:
            pass

    # ==================== 功能 tab（网站收藏夹 / 程序 4×3 面板） ====================

    def _build_panel(self):
        w = QWidget()
        self._panel_host = w
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 8, 0, 0)
        h.setSpacing(0)

        self.view_stack = QStackedWidget()
        self.view_stack.addWidget(self._build_sites_view())
        self.view_stack.addWidget(self._build_apps_view())
        h.addWidget(self.view_stack, 1)

        # 独立布局列给切换按钮留位，避免覆盖卡片和原生滚动条。
        rail = QWidget(w)
        rail.setObjectName("railDots")
        rail.setFixedWidth(32)
        self.rail_widget = rail
        dots = QVBoxLayout(rail)
        dots.setContentsMargins(0, 0, 0, 0)
        dots.setSpacing(0)
        self.rail_sites_lbl = QLabel("网站")
        self.rail_sites_lbl.setObjectName("railLabel")
        self.rail_sites_lbl.setAlignment(Qt.AlignCenter)
        self.rail_sites_lbl.setFixedWidth(32)
        self.rail_sites_lbl.setToolTip("网站收藏夹")
        dots.addWidget(self.rail_sites_lbl, 0, Qt.AlignHCenter)
        dots.addSpacing(3)
        self.rail_sites_btn = QPushButton("")
        self.rail_sites_btn.setObjectName("railDot")
        self.rail_sites_btn.setFixedSize(28, 28)
        self.rail_sites_btn.setCheckable(True)
        self.rail_sites_btn.setAutoExclusive(True)
        self.rail_sites_btn.setCursor(Qt.PointingHandCursor)
        self.rail_sites_btn.setToolTip("显示网站收藏夹")
        self.rail_sites_btn.setAccessibleName("网站")
        self.rail_sites_btn.clicked.connect(lambda: self._set_mode("sites"))
        dots.addWidget(self.rail_sites_btn, 0, Qt.AlignHCenter)
        dots.addSpacing(12)
        self.rail_apps_lbl = QLabel("软件")
        self.rail_apps_lbl.setObjectName("railLabel")
        self.rail_apps_lbl.setAlignment(Qt.AlignCenter)
        self.rail_apps_lbl.setFixedWidth(32)
        self.rail_apps_lbl.setToolTip("软件快捷项")
        dots.addWidget(self.rail_apps_lbl, 0, Qt.AlignHCenter)
        dots.addSpacing(3)
        self.rail_apps_btn = QPushButton("")
        self.rail_apps_btn.setObjectName("railDot")
        self.rail_apps_btn.setFixedSize(28, 28)
        self.rail_apps_btn.setCheckable(True)
        self.rail_apps_btn.setAutoExclusive(True)
        self.rail_apps_btn.setCursor(Qt.PointingHandCursor)
        self.rail_apps_btn.setToolTip("显示软件快捷项")
        self.rail_apps_btn.setAccessibleName("软件")
        self.rail_apps_btn.clicked.connect(lambda: self._set_mode("apps"))
        dots.addWidget(self.rail_apps_btn, 0, Qt.AlignHCenter)
        self.rail_sites_btn.setChecked(True)
        h.setSpacing(8)
        h.addWidget(rail, 0, Qt.AlignVCenter)
        return w

    def _build_sites_view(self):
        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)

        toolbar = QFrame()
        toolbar.setObjectName("sitesToolbar")
        tv = QVBoxLayout(toolbar)
        tv.setContentsMargins(12, 10, 12, 10)
        tv.setSpacing(8)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.site_back_btn = QPushButton("返回")
        self.site_back_btn.setIconSize(QSize(16, 16))
        self.site_back_btn.setFixedHeight(30)
        self.site_back_btn.clicked.connect(self._on_site_back)
        row.addWidget(self.site_back_btn)
        self.site_title_lbl = QLabel(self._bookmark_state.get(
            "root_name", bookmark_data.DEFAULT_ROOT_NAME))
        self.site_title_lbl.setObjectName("siteTitle")
        row.addWidget(self.site_title_lbl)
        self.site_count_lbl = QLabel("")
        self.site_count_lbl.setObjectName("siteCount")
        row.addWidget(self.site_count_lbl)
        row.addStretch(1)
        self.site_edit_btn = QPushButton("编辑")
        self.site_edit_btn.setObjectName("siteEditBtn")
        self.site_edit_btn.setCheckable(True)
        self.site_edit_btn.setFixedHeight(30)
        self.site_edit_btn.toggled.connect(self._on_edit_toggled)
        row.addWidget(self.site_edit_btn)
        self.site_new_folder_btn = QPushButton("新建文件夹")
        self.site_new_folder_btn.setFixedHeight(30)
        self.site_new_folder_btn.clicked.connect(self._on_new_folder)
        self.site_new_folder_btn.hide()
        row.addWidget(self.site_new_folder_btn)
        self.site_new_link_btn = QPushButton("添加网站")
        self.site_new_link_btn.setFixedHeight(30)
        self.site_new_link_btn.clicked.connect(self._on_new_link)
        self.site_new_link_btn.hide()
        row.addWidget(self.site_new_link_btn)
        self.site_clear_btn = QPushButton("清空收藏夹")
        self.site_clear_btn.setProperty("variant", "danger")
        self.site_clear_btn.setFixedHeight(30)
        self.site_clear_btn.clicked.connect(self._clear_bookmarks)
        self.site_clear_btn.hide()
        row.addWidget(self.site_clear_btn)
        self.site_import_btn = QPushButton("导入收藏夹")
        self.site_import_btn.setProperty("variant", "primary")
        self.site_import_btn.setFixedHeight(30)
        self.site_import_btn.clicked.connect(self._import_bookmarks)
        row.addWidget(self.site_import_btn)
        tv.addLayout(row)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.site_search_edit = QLineEdit()
        self.site_search_edit.setPlaceholderText("搜索收藏夹")
        self.site_search_edit.setClearButtonEnabled(True)
        self.site_search_edit.setFixedWidth(300)
        self.site_search_edit.setFixedHeight(30)
        self.site_search_edit.textChanged.connect(self._on_site_search_changed)
        search_row.addWidget(self.site_search_edit)
        search_row.addStretch(1)
        tv.addLayout(search_row)

        self.site_crumb_widget = QWidget()
        self.site_crumb_layout = QHBoxLayout(self.site_crumb_widget)
        self.site_crumb_layout.setContentsMargins(0, 0, 0, 0)
        self.site_crumb_layout.setSpacing(4)
        self.site_crumb_widget.hide()
        tv.addWidget(self.site_crumb_widget)
        v.addWidget(toolbar)

        grid_host = QFrame()
        grid_host.setObjectName("sitesGridHost")
        gv = QVBoxLayout(grid_host)
        gv.setContentsMargins(10, 10, 10, 10)
        gv.setSpacing(0)
        self.sites_scroll = QScrollArea()
        self.sites_scroll.setWidgetResizable(True)
        self.sites_scroll.setFrameShape(QFrame.NoFrame)
        self.sites_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sites_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.sites_scroll.viewport().installEventFilter(self)
        self.sites_scroll.verticalScrollBar().valueChanged.connect(
            self._on_sites_scrolled)
        self.sites_content = QWidget()
        self.sites_content.setObjectName("sitesContent")
        self.sites_grid = QGridLayout(self.sites_content)
        self.sites_grid.setContentsMargins(2, 2, 2, 2)
        self.sites_grid.setHorizontalSpacing(8)
        self.sites_grid.setVerticalSpacing(8)
        self.sites_grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.sites_scroll.setWidget(self.sites_content)
        gv.addWidget(self.sites_scroll)
        v.addWidget(grid_host, 1)
        return host

    def _build_apps_view(self):
        w = QWidget()
        # 程序面板接滚轮：下滑=下一页，上滑=上一页（单页时无效）
        self._apps_host = w
        w.installEventFilter(self)
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)

        # 分页导航行（单页时整体隐藏）
        self.page_nav = QFrame()
        self.page_nav.setProperty("variant", "toolbar")
        nav = QHBoxLayout(self.page_nav)
        nav.setContentsMargins(10, 6, 10, 6)
        nav.setSpacing(6)
        self.prev_btn = QPushButton("上一页")
        self.prev_btn.setIconSize(QSize(16, 16))
        self._refresh_nav_icons()
        self.prev_btn.setFixedHeight(26)
        self.prev_btn.clicked.connect(lambda: self._goto_page(self._page - 1))
        nav.addWidget(self.prev_btn)
        nav.addStretch(1)
        self.page_lbl = QLabel("")
        self.page_lbl.setProperty("role", "caption")
        nav.addWidget(self.page_lbl)
        nav.addStretch(1)
        self.next_btn = QPushButton("下一页 ›")
        self.next_btn.setFixedHeight(26)
        self.next_btn.clicked.connect(lambda: self._goto_page(self._page + 1))
        nav.addWidget(self.next_btn)
        v.addWidget(self.page_nav)

        apps_host = QFrame()
        apps_host.setProperty("variant", "card")
        av = QVBoxLayout(apps_host)
        av.setContentsMargins(12, 12, 12, 12)
        av.setSpacing(0)
        self.panel_grid = QGridLayout()
        self.panel_grid.setSpacing(8)
        av.addLayout(self.panel_grid)
        v.addWidget(apps_host, 1)
        return w

    def _refresh_nav_icons(self):
        color = theme.current_palette().color(QPalette.ButtonText).name()
        if getattr(self, "prev_btn", None) is not None:
            self.prev_btn.setIcon(line_icon("arrow_left", color, 16))
        if getattr(self, "site_back_btn", None) is not None:
            self.site_back_btn.setIcon(line_icon("arrow_left", color, 16))

    def _default_icon_pixmap(self, name, side):
        key = (name, theme.color("link"), side)
        cached = self._default_icon_cache.get(key)
        if cached is None:
            cached = line_icon(name, theme.color("link"), side).pixmap(side, side)
            self._default_icon_cache[key] = cached
        return cached

    def on_theme_changed(self):
        self._refresh_nav_icons()
        self._default_icon_cache.clear()
        from shiboken6 import isValid
        for registry in (getattr(self, "_site_theme_icons", []),
                         getattr(self, "_program_theme_icons", [])):
            for card, name, side in registry:
                try:
                    if isValid(card):
                        card.set_icon_pixmap(self._default_icon_pixmap(name, side))
                except Exception:
                    continue

    def _set_mode(self, mode):
        if mode not in ("sites", "apps"):
            return
        self._mode = mode
        self.rail_sites_btn.setChecked(mode == "sites")
        self.rail_apps_btn.setChecked(mode == "apps")
        self.view_stack.setCurrentIndex(0 if mode == "sites" else 1)
        if mode == "sites":
            self._refresh_sites_view()
        else:
            self._site_scroll_timer.stop()
            active = self._icon_events.pop("sites", None)
            if active is not None:
                active.set()
            self._refresh_apps_grid()

    # ---------- 网站收藏夹视图 ----------

    def _site_folder_nodes(self):
        nodes = []
        children = self._bookmark_state.get("items", [])
        for index in self._site_path:
            if not (0 <= index < len(children)):
                break
            node = children[index]
            if not isinstance(node, dict) or node.get("kind") != "folder":
                break
            nodes.append(node)
            children = node.get("children", [])
        return nodes

    def _site_current_children(self):
        nodes = self._site_folder_nodes()
        if len(nodes) != len(self._site_path):
            return None
        return nodes[-1]["children"] if nodes else self._bookmark_state.get("items", [])

    def _prune_site_path(self):
        self._site_path = self._site_path[:len(self._site_folder_nodes())]

    def _site_columns(self) -> int:
        vw = self.sites_scroll.viewport().width() if getattr(self, "sites_scroll", None) else 0
        margins = self.sites_grid.contentsMargins()
        spacing = self.sites_grid.horizontalSpacing()
        available = vw - margins.left() - margins.right()
        return max(1, (available + spacing) // (SITE_TILE_WIDTH + spacing))

    def _clear_site_grid_widgets(self):
        while self.sites_grid.count():
            item = self.sites_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _apply_default_icon(self, card, name, side, registry):
        card.set_icon_pixmap(self._default_icon_pixmap(name, side))
        registry.append((card, name, side))

    def _remember_site_icon(self, source, pixmap):
        self._site_icon_cache[source] = pixmap
        self._site_icon_cache.move_to_end(source)
        while len(self._site_icon_cache) > SITE_ICON_CACHE_LIMIT:
            self._site_icon_cache.popitem(last=False)

    def _remember_site_icon_failure(self, source):
        if len(self._site_icon_failed) >= SITE_ICON_FAIL_LIMIT:
            self._site_icon_failed.clear()
        self._site_icon_failed.add(source)

    def _apply_site_custom_icon(self, card, cell, source):
        cached = self._site_icon_cache.get(source)
        if cached is not None:
            card.set_icon_pixmap(cached)
        elif source in self._site_icon_failed:
            self._apply_default_icon(card, "link", SITE_ICON_MAX, self._site_theme_icons)
        else:
            card.set_icon_pixmap(self._default_icon_pixmap("link", SITE_ICON_MAX))
            self._site_icon_targets.append((cell, card, source))

    def _refresh_sites_view(self, keep_scroll=False):
        if not hasattr(self, "sites_grid"):
            return
        self._prune_site_path()
        self._site_theme_icons = []
        self._site_cells = []
        self._site_empty_label = None
        self._site_icon_targets = []
        self._site_scroll_timer.stop()
        self._load_icons([], "sites", SITE_ICON_MAX)
        query = self.site_search_edit.text().strip()
        searching = bool(query)
        children = self._site_current_children()
        if children is None:
            self._site_path = []
            children = self._bookmark_state.get("items", [])
        entries = []
        if searching:
            results, total = bookmark_data.search_bookmarks(
                self._bookmark_state.get("items", []), query,
                limit=bookmark_data.MAX_SEARCH_RESULTS)
            title = "搜索结果"
            if total == 0:
                count_text = "没有匹配项"
            elif total > len(results):
                count_text = f"找到 {total} 项 · 显示前 {len(results)} 项"
            else:
                count_text = f"找到 {total} 项"
            for result in results:
                node = result["node"]
                kind = node.get("kind")
                if kind not in ("folder", "link"):
                    continue
                entries.append({"kind": kind, "node": node, "index": None,
                                "path": result["path"], "searching": True, "idx": None})
        else:
            folder_nodes = self._site_folder_nodes()
            if folder_nodes:
                title = str(folder_nodes[-1].get("name", "")) or "未命名文件夹"
            else:
                title = str(self._bookmark_state.get(
                    "root_name", bookmark_data.DEFAULT_ROOT_NAME))
            folders, links = bookmark_data.count_items(children)
            parts = []
            if folders:
                parts.append(f"{folders} 个文件夹")
            if links:
                parts.append(f"{links} 个网站")
            for index, node in enumerate(children):
                if isinstance(node, dict) and node.get("kind") in ("folder", "link"):
                    entries.append({"kind": node["kind"], "node": node, "index": index,
                                    "path": (), "searching": False, "idx": None})
            if not self._site_path:
                legacy = [(idx, item) for idx, item in enumerate(self.items)
                          if _is_link_item(item)]
                if legacy:
                    parts.append(f"{len(legacy)} 个快捷链接")
                for abs_idx, item in legacy:
                    entries.append({"kind": "legacy", "node": None, "index": None,
                                    "path": (), "searching": False, "idx": abs_idx,
                                    "item": item})
            count_text = " · ".join(parts)

        self.site_title_lbl.setText(title)
        self.site_title_lbl.setToolTip(title)
        self.site_count_lbl.setText(count_text)
        can_back = searching or bool(self._site_path)
        self.site_back_btn.setEnabled(can_back)
        if searching:
            self.site_back_btn.setToolTip("退出搜索并返回当前文件夹")
        elif self._site_path:
            self.site_back_btn.setToolTip("返回上一级文件夹")
        else:
            self.site_back_btn.setToolTip("已在收藏夹顶层")
        self.site_edit_btn.setEnabled(not searching)
        if searching:
            self.site_edit_btn.setToolTip("搜索时不能编辑，清空搜索后再试")
        elif self._site_editing:
            self.site_edit_btn.setToolTip("完成编辑")
        else:
            self.site_edit_btn.setToolTip("编辑收藏夹：点击条目改名、移动或删除")
        self.site_new_folder_btn.setVisible(self._site_editing and not searching)
        self.site_new_link_btn.setVisible(self._site_editing and not searching)
        self.site_clear_btn.setVisible(self._site_editing and not searching)
        has_bookmarks = bool(self._bookmark_state.get("items"))
        self.site_clear_btn.setEnabled(has_bookmarks)
        self.site_clear_btn.setToolTip(
            "移除全部收藏夹内容" if has_bookmarks else "收藏夹为空，无需清空")
        self._rebuild_site_crumbs(searching)

        self._clear_site_grid_widgets()
        capacity = self._site_columns()
        cols = capacity
        self._site_cols = cols

        if not entries:
            if searching:
                empty_text = f"没有找到与「{query}」匹配的文件夹或网站，换一个关键词试试。"
            elif self._site_path:
                empty_text = "这个文件夹还没有内容。开启「编辑」后可以新建文件夹，或把其它条目移动到这里。"
            else:
                empty_text = (
                    "还没有导入收藏夹。点右上角「导入收藏夹」选择浏览器导出的书签 HTML 文件；"
                    "开启「编辑」后也可以新建文件夹或添加网站。")
            lbl = QLabel(empty_text)
            lbl.setObjectName("siteEmpty")
            lbl.setWordWrap(True)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            self._apply_site_grid_stretch(cols, 0)
            self.sites_grid.setAlignment(Qt.AlignCenter)
            self.sites_grid.addWidget(lbl, 0, 0, 3, cols)
            self._site_empty_label = lbl
            self._load_icons([], "sites", SITE_ICON_MAX)
            if not keep_scroll:
                self.sites_scroll.verticalScrollBar().setValue(0)
            return

        rows = -(-len(entries) // cols)
        self._apply_site_grid_stretch(cols, rows)
        self.sites_grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        root_name = str(self._bookmark_state.get(
            "root_name", bookmark_data.DEFAULT_ROOT_NAME))
        for pos, entry in enumerate(entries):
            kind = entry["kind"]
            node = entry["node"]
            cell = QWidget(self.sites_content)
            cell.setFixedSize(SITE_TILE_WIDTH, SITE_TILE_HEIGHT + (18 if searching else 0))
            cv = QVBoxLayout(cell)
            cv.setContentsMargins(0, 0, 0, 0)
            cv.setSpacing(2)
            card = _CardButton(cell, min_width=SITE_TILE_WIDTH, min_height=SITE_TILE_HEIGHT,
                               icon_min=SITE_ICON_MIN, icon_max=SITE_ICON_MAX)
            card.setObjectName("siteTile")
            card.setProperty("kind", "folder" if kind == "folder" else "link")
            card.setFixedSize(SITE_TILE_WIDTH, SITE_TILE_HEIGHT)
            card.setCursor(Qt.PointingHandCursor)
            if kind == "folder":
                name = str(node.get("name", "")) or "未命名文件夹"
                self._apply_default_icon(card, "folder", SITE_ICON_MAX, self._site_theme_icons)
                tip = f"文件夹：{name}"
            elif kind == "legacy":
                item = entry["item"]
                name = _item_display_name(item, entry["idx"])
                icon_path = str(item.get("icon", "") or "")
                if icon_path:
                    self._apply_site_custom_icon(card, cell, icon_path)
                else:
                    self._apply_default_icon(card, "link", SITE_ICON_MAX, self._site_theme_icons)
                tip = f"{name}\n{str(item.get('path', ''))}\n旧版快捷链接（未能自动迁入收藏夹）"
            else:
                url = str(node.get("url", ""))
                name = str(node.get("name", "")) or bookmark_data.display_host(url)
                icon_uri = str(node.get("icon", "") or "")
                if icon_uri:
                    self._apply_site_custom_icon(card, cell, icon_uri)
                else:
                    self._apply_default_icon(card, "link", SITE_ICON_MAX, self._site_theme_icons)
                tip = f"{name}\n{url}"
            card.ensurePolished()
            card.setText(card.fontMetrics().elidedText(name, Qt.ElideRight, SITE_TILE_WIDTH - 16))
            card.setAccessibleName(name)
            card.setToolTip(tip)
            card.clicked.connect(lambda _c=False, e=entry: self._on_site_tile_clicked(e))
            cv.addWidget(card, 1)
            if searching:
                path_parts = [root_name]
                path_parts.extend(str(part) for part in entry["path"])
                path_text = " / ".join(path_parts)
                sub = QLabel(cell)
                sub.setObjectName("sitePath")
                sub.setAlignment(Qt.AlignCenter)
                sub.setToolTip(path_text)
                sub.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                sub.setFixedHeight(16)
                sub.ensurePolished()
                sub.setText(sub.fontMetrics().elidedText(path_text, Qt.ElideMiddle, SITE_TILE_WIDTH))
                cv.addWidget(sub)
            row, col = divmod(pos, cols)
            self.sites_grid.addWidget(cell, row, col)
            self._site_cells.append(cell)
        self._resize_site_cells()
        if self._site_icon_targets:
            self._site_scroll_timer.start()
        if not keep_scroll:
            self.sites_scroll.verticalScrollBar().setValue(0)

    def _on_sites_scrolled(self, _value=0):
        if self._mode != "sites" or not self._site_icon_targets:
            return
        active = self._icon_events.pop("sites", None)
        if active is not None:
            active.set()
        self._site_scroll_timer.start()

    def _apply_decoded_site_icon(self, source, target, raster, cancelled):
        if cancelled.is_set():
            return
        from gui_qt.safe_image import qimage_from_raster
        from shiboken6 import isValid
        try:
            pixmap = QPixmap.fromImage(qimage_from_raster(raster))
        except Exception:
            self._remember_site_icon_failure(source)
            return
        self._remember_site_icon(source, pixmap)
        if isValid(target):
            target.set_icon_pixmap(pixmap)

    def _load_visible_site_icons(self):
        """只解码视口附近卡片的自定义图标，滚动停下后再请求，避免长列表批量解码卡住界面。"""
        if self._mode != "sites" or not getattr(self, "_site_icon_targets", None):
            return
        top = self.sites_scroll.verticalScrollBar().value()
        bottom = top + self.sites_scroll.viewport().height()
        pending = []
        for cell, card, source in self._site_icon_targets:
            if source in self._site_icon_cache or source in self._site_icon_failed:
                continue
            try:
                y = cell.y()
                height = cell.height()
            except RuntimeError:
                continue
            if y + height >= top - SITE_TILE_HEIGHT and y <= bottom + SITE_TILE_HEIGHT:
                pending.append((source, card))
                if len(pending) >= 48:
                    break
        if pending:
            self._load_icons(pending, "sites", SITE_ICON_MAX)

    def _rebuild_site_crumbs(self, searching):
        while self.site_crumb_layout.count():
            item = self.site_crumb_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        folder_nodes = self._site_folder_nodes()
        if searching or not folder_nodes:
            self.site_crumb_widget.hide()
            return
        root_name = str(self._bookmark_state.get(
            "root_name", bookmark_data.DEFAULT_ROOT_NAME))
        root_btn = QPushButton(root_name)
        root_btn.setObjectName("siteCrumbButton")
        root_btn.setCursor(Qt.PointingHandCursor)
        root_btn.setToolTip("回到收藏夹顶层")
        root_btn.clicked.connect(lambda: self._on_crumb_clicked(0))
        self.site_crumb_layout.addWidget(root_btn)
        for depth in range(1, len(folder_nodes)):
            sep = QLabel("›")
            sep.setObjectName("siteCrumbSep")
            self.site_crumb_layout.addWidget(sep)
            folder_name = str(folder_nodes[depth - 1].get("name", "")) or "未命名文件夹"
            btn = QPushButton(folder_name)
            btn.setObjectName("siteCrumbButton")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(f"回到「{folder_name}」")
            btn.clicked.connect(lambda _c=False, d=depth: self._on_crumb_clicked(d))
            self.site_crumb_layout.addWidget(btn)
        sep = QLabel("›")
        sep.setObjectName("siteCrumbSep")
        self.site_crumb_layout.addWidget(sep)
        current_name = str(folder_nodes[-1].get("name", "")) or "未命名文件夹"
        current = QLabel(current_name)
        current.setObjectName("siteCrumbCurrent")
        current.setToolTip(current_name)
        self.site_crumb_layout.addWidget(current)
        self.site_crumb_layout.addStretch(1)
        self.site_crumb_widget.show()

    def _apply_site_grid_stretch(self, cols: int, rows: int):
        """固定行高，把横向余量均分到各列，剩余像素从左到右分配。"""
        margins = self.sites_grid.contentsMargins()
        available = self.sites_scroll.viewport().width() - margins.left() - margins.right()
        content_width = max(cols * SITE_TILE_WIDTH,
                            available - (cols - 1) * self.sites_grid.horizontalSpacing())
        width, remainder = divmod(content_width, cols)
        self._site_col_widths = [width + (c < remainder) for c in range(cols)]
        for c in range(max(self.sites_grid.columnCount(), cols)):
            self.sites_grid.setColumnStretch(c, 0)
            self.sites_grid.setColumnMinimumWidth(c, self._site_col_widths[c] if c < cols else 0)
        for r in range(max(self._site_rows, rows)):
            self.sites_grid.setRowStretch(r, 0)
        self._site_rows = rows
        self.sites_content.updateGeometry()

    def _resize_site_cells(self):
        for pos, cell in enumerate(self._site_cells):
            width = self._site_col_widths[pos % self._site_cols]
            cell.setFixedWidth(width)
            card = cell.layout().itemAt(0).widget()
            card.setFixedWidth(width)
            card.setText(card.fontMetrics().elidedText(card.accessibleName(), Qt.ElideRight, width - 16))
            if cell.layout().count() > 1:
                sub = cell.layout().itemAt(1).widget()
                sub.setText(sub.fontMetrics().elidedText(sub.toolTip(), Qt.ElideMiddle, width))

    def _relayout_site_grid(self):
        if not hasattr(self, "sites_grid"):
            return
        cols_capacity = self._site_columns()
        cols = cols_capacity
        if cols == self._site_cols:
            self._apply_site_grid_stretch(cols, self._site_rows)
            self._resize_site_cells()
            if self._mode == "sites" and self._site_icon_targets:
                self._site_scroll_timer.start()
            return
        self._site_cols = cols
        rows = -(-len(self._site_cells) // cols) if self._site_cells else 0
        self._apply_site_grid_stretch(cols, rows)
        while self.sites_grid.count():
            self.sites_grid.takeAt(0)
        if self._site_cells:
            for pos, cell in enumerate(self._site_cells):
                row, col = divmod(pos, cols)
                self.sites_grid.addWidget(cell, row, col)
        elif self._site_empty_label is not None:
            self.sites_grid.addWidget(self._site_empty_label, 0, 0, 3, cols)
        self._resize_site_cells()
        if self._mode == "sites" and self._site_icon_targets:
            self._site_scroll_timer.start()

    def _on_site_search_changed(self, _text):
        self._search_timer.start()

    def _on_site_back(self):
        if self.site_search_edit.text().strip():
            self._search_timer.stop()
            self.site_search_edit.blockSignals(True)
            self.site_search_edit.clear()
            self.site_search_edit.blockSignals(False)
            self._refresh_sites_view()
            return
        if self._site_path:
            self._site_path.pop()
            self._refresh_sites_view()

    def _on_crumb_clicked(self, depth):
        self._site_path = self._site_path[:depth]
        self._refresh_sites_view()

    def _on_edit_toggled(self, checked):
        self._set_site_editing(checked)

    def _set_site_editing(self, editing):
        editing = bool(editing)
        self._site_editing = editing
        self.site_edit_btn.blockSignals(True)
        self.site_edit_btn.setChecked(editing)
        self.site_edit_btn.blockSignals(False)
        self.site_edit_btn.setText("完成" if editing else "编辑")
        self._refresh_sites_view()

    def _on_site_tile_clicked(self, entry):
        kind = entry["kind"]
        if kind == "legacy":
            if self._site_editing:
                self.app.toast("旧版链接未能自动迁入收藏夹，请重新打开本页后再试", "info")
            else:
                self._launch_item(entry["idx"])
            return
        node = entry["node"]
        if self._site_editing:
            self._edit_bookmark_node(node)
            return
        if kind == "folder":
            if entry["searching"]:
                # 搜索结果中的文件夹：清空搜索并直接进入该文件夹
                self._search_timer.stop()
                self.site_search_edit.blockSignals(True)
                self.site_search_edit.clear()
                self.site_search_edit.blockSignals(False)
                index_path = self._find_folder_index_path(node)
                if index_path is not None:
                    self._site_path = index_path
                self._refresh_sites_view()
                return
            self._site_path.append(entry["index"])
            self._refresh_sites_view()
        else:
            self._open_bookmark_url(str(node.get("url", "")))

    def _find_folder_index_path(self, target):
        """定位文件夹在收藏夹树中的索引路径（含自身）；找不到返回 None。"""
        def walk(children, prefix):
            for idx, child in enumerate(children):
                if not isinstance(child, dict):
                    continue
                if child is target and child.get("kind") == "folder":
                    return prefix + [idx]
                if child.get("kind") == "folder":
                    found = walk(child.get("children", []), prefix + [idx])
                    if found is not None:
                        return found
            return None
        return walk(self._bookmark_state.get("items", []), [])

    def _open_bookmark_url(self, url):
        if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
            self.app.toast("无法打开链接：仅支持 http:// 或 https:// 网址", "error")
            return
        try:
            webbrowser.open(url)
        except Exception as error:
            self.app.toast(f"打开链接失败：{str(error)[:60]}", "error")

    # ---------- 程序 4×3 面板 ----------

    def _page_count(self) -> int:
        programs = [i for i, item in enumerate(self.items) if not _is_link_item(item)]
        return max(1, -(-len(programs) // self.PAGE_SIZE))

    def _goto_page(self, page: int):
        """翻页（clamp 到有效范围），页码变化时刷新程序面板。"""
        p = max(0, min(page, self._page_count() - 1))
        if p != self._page:
            self._page = p
            self._refresh_apps_grid()

    def eventFilter(self, watched, event):
        # 程序面板滚轮滑动翻页（wheel 事件从卡片逐级冒泡到面板本体；网站模式不拦截用于滚动）
        if watched is getattr(self, "_apps_host", None) and event.type() == QEvent.Wheel:
            if self._mode != "apps":
                return False
            dy = event.angleDelta().y()
            if dy < 0:
                self._goto_page(self._page + 1)
            elif dy > 0:
                self._goto_page(self._page - 1)
            return True
        if (getattr(self, "sites_scroll", None) is not None
                and watched is self.sites_scroll.viewport()
                and event.type() == QEvent.Resize):
            self._site_resize_timer.start()
            return False
        return super().eventFilter(watched, event)

    def _refresh_panel(self):
        self._refresh_sites_view()
        self._refresh_apps_grid()

    def _refresh_apps_grid(self):
        self._program_theme_icons = []
        while self.panel_grid.count():
            item = self.panel_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        programs = [i for i, item in enumerate(self.items) if not _is_link_item(item)]
        pages = max(1, -(-len(programs) // self.PAGE_SIZE))
        self._page = max(0, min(self._page, pages - 1))
        start = self._page * self.PAGE_SIZE
        shown = min(len(programs) - start, self.PAGE_SIZE)
        icons = []
        if shown <= 0:
            empty = QLabel(
                "还没有程序快捷项。切到「设置」页点「添加软件」并保存后，这里会显示可以启动的程序。")
            empty.setObjectName("panelEmpty")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
            self._apply_program_grid_stretch(False)
            self.panel_grid.setAlignment(Qt.AlignCenter)
            self.panel_grid.addWidget(empty, 0, 0, 3, 4)
        else:
            # 程序面板保持固定 4 列 × 3 行槽位，不按条目数量合并行列或放大卡片
            self._apply_program_grid_stretch(True)
            self.panel_grid.setAlignment(Qt.AlignTop)
            for i in range(shown):
                abs_idx = programs[start + i]  # 绝对索引（跨页点击仍指向正确条目）
                item = self.items[abs_idx]
                row, col = divmod(i, 4)
                name = item.get("name", "") or f"软件{abs_idx + 1}"
                icon = item.get("icon", "")

                cell = QFrame()
                cell.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
                cv = QVBoxLayout(cell)
                cv.setContentsMargins(0, 0, 0, 0)
                cv.setSpacing(2)

                # 卡片：图标在上文字在下、撑满所在 4×3 格子，图标尺寸随卡片浮动（固定 88~168px 区间）
                card = _CardButton()
                card.setCursor(Qt.PointingHandCursor)
                card.setStyleSheet(CARD_SOFT_QSS)
                self._apply_default_icon(card, "package", ICON_MIN, self._program_theme_icons)
                if icon:
                    icons.append((icon, card))
                card.setText(name)
                card.clicked.connect(lambda _c=False, idx=abs_idx: self._launch_item(idx))
                cv.addWidget(card, 1)

                self.panel_grid.addWidget(cell, row, col)
            # 补满固定 4×3 的空槽位，保持网格均匀
            for i in range(shown, self.PAGE_SIZE):
                row, col = divmod(i, 4)
                self.panel_grid.addWidget(QWidget(), row, col)
        self._load_icons(icons, 'panel', ICON_MAX)
        # 分页导航：单页隐藏；多页显示页码并按边界禁用
        if pages > 1:
            self.page_nav.setVisible(True)
            self.page_lbl.setText(f"第 {self._page + 1} / {pages} 页 · 共 {len(programs)} 项")
            self.prev_btn.setEnabled(self._page > 0)
            self.next_btn.setEnabled(self._page < pages - 1)
        else:
            self.page_nav.setVisible(False)

    def _apply_program_grid_stretch(self, filled: bool = True):
        """程序面板固定 4 列 × 3 行均分；非空时保持 12 个等大槽位，空格子不合并放大。"""
        for c in range(4):
            self.panel_grid.setColumnStretch(c, 1 if filled else 0)
        for r in range(max(self._apps_rows, 3)):
            self.panel_grid.setRowStretch(r, 1 if filled and r < 3 else 0)
        self._apps_rows = 3 if filled else 0

    def _set_item_linked(self, idx, state):
        if 0 <= idx < len(self.items):
            # stateChanged 载荷可能是 int 或 CheckState 枚举（PySide6 版本差异），统一取值
            val = getattr(state, "value", state)
            self.items[idx]["linked"] = bool(val)
            self._persist_items()

    def _persist_items(self):
        cfg = load_convert_config()
        cfg["launcher_items"] = self.items
        save_convert_config(cfg)

    def _launch_item(self, idx):
        if not (0 <= idx < len(self.items)):
            return
        item = self.items[idx]
        path = item.get("path", "")
        if not isinstance(path, str) or not path:
            self.app.toast("程序路径无效", "error")
            return
        linked = bool(item.get("linked", True))
        # 链接模式：http/https 链接直接跳浏览器（无进程树概念）
        if path.lower().startswith(("http://", "https://")):
            try:
                webbrowser.open(path)
            except Exception as e:
                self.app.toast(f"打开失败: {str(e)[:60]}", "error")
            return
        extension = os.path.splitext(path)[1].lower()
        if extension in (".bat", ".cmd"):
            self.app.toast("不支持启动批处理文件", "error")
            return
        if not is_fully_qualified_windows_path(path):
            self.app.toast("程序路径必须是绝对路径", "error")
            return
        if not os.path.isfile(path):
            self.app.toast(f"文件不存在: {path}", "error")
            return
        if linked:
            self._launch_linked(path)
        else:
            try:
                os.startfile(path)  # noqa: S606 (Windows) 用户显式选择独立启动
            except Exception:
                self.app.toast("启动失败，系统未能打开所选文件", "error")

    def _launch_linked(self, path):
        """先挂入 KILL_ON_JOB_CLOSE Job，再恢复新建的暂停进程。"""
        if (not isinstance(path, str) or not path
                or os.path.splitext(path)[1].lower() not in (".exe", ".com")
                or not is_fully_qualified_windows_path(path)):
            self.app.toast("跟随进程树仅支持绝对路径 EXE / COM 文件", "error")
            return
        if not os.path.isfile(path):
            self.app.toast("所选程序文件不存在", "error")
            return

        if _LINKED_BLOCKED.is_set():
            self.app.toast("进程树收尾尚未确认，已拒绝继续启动", "error")
            return

        record = _LinkedProcess(None, None, False)
        self._linked.append(record)
        stage = "tree"
        try:
            record.job_pending = True
            record.job = create_kill_job()
            record.job_pending = False
            if not record.job:
                raise OSError("job creation was refused")
            stage = "start"
            record.creation_pending = True
            record.proc = create_suspended_process(path)
            record.creation_pending = False
            if record.proc is None:
                raise OSError("suspended process creation was refused")
            stage = "assign"
            record.assignment_pending = True
            assigned = assign_job(record.job, record.proc)
            record.assignment_pending = False
            if not assigned:
                raise OSError("job assignment was refused")
            record.assigned = True
            stage = "resume"
            if not resume_suspended_process(record.proc):
                raise OSError("process resume was refused")
        except BaseException as error:
            if record.job_pending or record.creation_pending or record.assignment_pending:
                _retain_linked_cleanup(record)
            cleaned = self._finish_linked_record(record)
            if cleaned:
                self._linked = [item for item in self._linked if item is not record]
            self._refresh_linked_lbl()
            if stage == "tree":
                message = "无法建立进程树保护，已拒绝启动"
            elif stage == "start":
                message = "启动失败，系统未能创建所选程序"
            elif stage == "assign":
                message = ("进程树绑定失败，启动已拒绝；收尾未确认，所有权已保留"
                           if not cleaned else "进程树绑定失败，启动已拒绝")
            else:
                message = ("无法安全恢复所选程序；收尾未确认，所有权已保留"
                           if not cleaned else "无法安全恢复所选程序，已拒绝启动")
            self.app.toast(message, "error")
            if not isinstance(error, Exception):
                raise
            return
        self.app.toast(f"已启动（跟随进程树）: {os.path.basename(path)}", "success")
        self._refresh_linked_lbl()

    @staticmethod
    def _proc_exited(proc):
        try:
            return proc.poll() is not None
        except BaseException:
            return False

    @staticmethod
    def _release_exited_proc_handles(proc):
        """Retain ownership if native process handles could not be closed."""
        release = getattr(proc, "release_exited_handles", None)
        if not callable(release):
            return True
        try:
            return bool(release())
        except BaseException:
            return False

    @staticmethod
    def _proc_has_open_handles(proc):
        has_open_handles = getattr(proc, "has_open_handles", None)
        if not callable(has_open_handles):
            return False
        try:
            return bool(has_open_handles())
        except BaseException:
            return True

    @staticmethod
    def _stop_unassigned_process(proc):
        """Stop a suspended child that never entered a Job or was resumed."""
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
            return proc.poll() is not None
        except BaseException:
            return False

    @staticmethod
    def _close_linked_job(record):
        if record.job is None:
            return True
        if record.job_close_attempted:
            return record.job_close_ok
        record.job_close_attempted = True
        try:
            record.job_close_ok = bool(close_job(record.job))
        except BaseException:
            record.job_close_ok = False
        if record.job_close_ok:
            record.job = None
            return True
        _retain_linked_cleanup(record)
        return False

    def _finish_linked_record(self, record):
        """Release ownership only after tree termination and leader exit confirm."""
        try:
            ok = True
            if (record.assigned or record.assignment_pending) and record.job is not None:
                if not record.job_close_attempted:
                    if not record.terminated:
                        try:
                            record.terminated = bool(terminate_job_preserving_handle(record.job))
                        except BaseException:
                            record.terminated = False
                        if not record.terminated:
                            _retain_linked_cleanup(record)
                            ok = False
                    if not self._close_linked_job(record):
                        ok = False
                elif not record.job_close_ok:
                    ok = False
                if record.job is None:
                    record.assigned = False
                    record.assignment_pending = False
            if record.proc is not None:
                if (not self._proc_exited(record.proc)
                        and not self._stop_unassigned_process(record.proc)):
                    ok = False
                elif self._release_exited_proc_handles(record.proc):
                    record.proc = None
                else:
                    ok = False
            if record.job is not None and not (record.assigned or record.assignment_pending):
                if not self._close_linked_job(record):
                    ok = False
            if not ok:
                _retain_linked_cleanup(record)
            return (ok and not record.cleanup_failed and not record.job_pending
                    and not record.creation_pending and not record.assignment_pending
                    and record.job is None and record.proc is None)
        except BaseException:
            _retain_linked_cleanup(record)
            return False

    def _refresh_linked_lbl(self):
        # Keep every Job handle: the leader may exit while descendants remain.
        # Records without a Job can be dropped only after the leader is confirmed
        # exited; poll failures remain owned and visible.
        self._linked = [record for record in self._linked
                        if record.job is not None or record.proc is None
                        or not self._proc_exited(record.proc)
                        or self._proc_has_open_handles(record.proc)]
        n = len(self._linked)
        self.linked_lbl.setText(f"已跟踪 {n} 个进程树/待清理项" if n else "")
        self.stop_all_btn.setEnabled(n > 0)

    def _stop_all_linked(self):
        """手动停止：终止全部已链接进程树。"""
        self._stop_all_linked_silent()
        self._refresh_linked_lbl()
        if self._linked:
            self.app.toast(f"仍有 {len(self._linked)} 项未确认清理；所有权已保留", "error")
        else:
            self.app.toast("已确认停止全部已链接进程树", "success")

    def shutdown(self):
        """软件退出：取消图标任务并跟随进程树关闭已链接软件。"""
        self.on_unload()
        self._stop_all_linked_silent()
        super().shutdown()

    def has_active_tasks(self):
        # Keep the owner alive while any Job handle or uncertain process remains.
        return bool(self._linked)

    def _stop_all_linked_silent(self):
        remaining = []
        for record in self._linked:
            if not self._finish_linked_record(record):
                remaining.append(record)
        self._linked = remaining

    def on_show(self):
        # 切回页面时同步已链接进程状态（软件可能已被用户手动关闭）
        self._refresh_linked_lbl()

    # ==================== 设置 tab（配置管理） ====================

    def _build_config(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        v.setSpacing(10)

        list_host = QFrame()
        list_host.setObjectName("configListHost")
        lv = QVBoxLayout(list_host)
        lv.setContentsMargins(10, 10, 10, 10)
        lv.setSpacing(0)
        self.cfg_scroll = QScrollArea()
        self.cfg_scroll.setWidgetResizable(True)
        self.cfg_scroll.setFrameShape(QFrame.NoFrame)
        self.cfg_widget = QWidget()
        self.cfg_layout = QVBoxLayout(self.cfg_widget)
        self.cfg_layout.setContentsMargins(0, 0, 0, 0)
        self.cfg_layout.setAlignment(Qt.AlignTop)
        self.cfg_layout.setSpacing(6)
        self.cfg_scroll.setWidget(self.cfg_widget)
        lv.addWidget(self.cfg_scroll)
        v.addWidget(list_host, 1)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        add_btn = QPushButton("添加软件")
        add_btn.clicked.connect(self._add_item)
        bar.addWidget(add_btn)
        save_btn = QPushButton("保存并刷新面板")
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save_and_refresh)
        bar.addWidget(save_btn)
        bar.addStretch(1)
        v.addLayout(bar)
        self._refresh_config_cards()
        return w

    # ---------- 收藏夹导入与编辑 ----------

    def _confirm_destructive(self, title, text, informative, confirm_text):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle(title)
        box.setText(text)
        box.setInformativeText(informative)
        cancel_btn = box.addButton("取消", QMessageBox.RejectRole)
        confirm_btn = box.addButton(confirm_text, QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        return box.clickedButton() is confirm_btn

    def _show_error(self, title, message):
        QMessageBox.warning(self, title, message)

    def _commit_bookmark_change(self, old_state, old_revision, success_message):
        """保存收藏夹改动：失败还原内存快照并弹窗说明，成功后刷新两个页签。"""
        try:
            saved, revision = bookmark_data.save_bookmark_state(
                self._bookmark_state, old_revision)
        except ValueError as error:
            self._bookmark_state = old_state
            reason = str(error)
            if reason == "launcher_bookmarks_changed":
                message = "收藏夹已在其他窗口被修改，请重新打开本页后再试"
            elif reason == "invalid_launcher_bookmarks":
                message = "收藏夹内容不符合格式要求，请检查名称或网址后重试"
            else:
                message = "收藏夹数据未能通过校验，请检查后重试"
            self._show_error("保存收藏夹失败", message)
            self._refresh_sites_view()
            return False
        except Exception:
            self._bookmark_state = old_state
            self._show_error("保存收藏夹失败", "配置文件暂时无法写入，请稍后重试")
            self._refresh_sites_view()
            return False
        self._bookmark_state = saved
        self._bookmark_revision = revision
        self._refresh_sites_view()
        if success_message:
            self.app.toast(success_message, "success")
        return True

    def _import_bookmarks(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入收藏夹", "", "收藏夹 HTML (*.html *.htm);;所有文件 (*.*)")
        if not path:
            return
        app = QApplication.instance()
        if app is not None:
            app.setOverrideCursor(Qt.WaitCursor)
        parsed = None
        error_text = ""
        try:
            parsed = bookmark_data.parse_bookmark_file(path)
        except bookmark_data.BookmarkImportError as error:
            error_text = str(error)
        except Exception:
            error_text = "收藏夹文件无法读取或解析"
        finally:
            if app is not None:
                app.restoreOverrideCursor()
        if parsed is None:
            self._show_error("导入收藏夹失败", error_text or "收藏夹文件无法读取或解析")
            return
        folders, links = bookmark_data.count_state(parsed)
        source_name = str(parsed.get("source", "") or "所选文件")
        current_folders, current_links = bookmark_data.count_state(self._bookmark_state)
        if current_folders or current_links:
            confirmed = self._confirm_destructive(
                "导入收藏夹",
                f"用「{source_name}」替换当前收藏夹？",
                (f"将导入 {folders} 个文件夹、{links} 个网站；当前收藏夹的 "
                 f"{current_folders} 个文件夹、{current_links} 个网站将被替换，原有编辑不会保留。"),
                "导入")
            if not confirmed:
                return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        self._bookmark_state = parsed
        if self._commit_bookmark_change(old_state, old_revision, ""):
            self._site_path = []
            self._search_timer.stop()
            self.site_search_edit.blockSignals(True)
            self.site_search_edit.clear()
            self.site_search_edit.blockSignals(False)
            self._site_editing = False
            self.site_edit_btn.blockSignals(True)
            self.site_edit_btn.setChecked(False)
            self.site_edit_btn.blockSignals(False)
            self.site_edit_btn.setText("编辑")
            self._set_mode("sites")
            self.app.toast(f"已导入收藏夹：{folders} 个文件夹、{links} 个网站", "success")

    def _clear_bookmarks(self):
        folders, links = bookmark_data.count_state(self._bookmark_state)
        if not (folders or links):
            return
        confirmed = self._confirm_destructive(
            "清空收藏夹",
            "清空当前收藏夹？",
            (f"将移除全部 {folders} 个文件夹、{links} 个网站，收藏夹将变空；"
             "此操作不可恢复。"),
            "清空")
        if not confirmed:
            return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        self._bookmark_state = bookmark_data.empty_state()
        if self._commit_bookmark_change(old_state, old_revision, "已清空收藏夹"):
            self._site_path = []
            self._search_timer.stop()
            self.site_search_edit.blockSignals(True)
            self.site_search_edit.clear()
            self.site_search_edit.blockSignals(False)
            self._site_editing = False
            self.site_edit_btn.blockSignals(True)
            self.site_edit_btn.setChecked(False)
            self.site_edit_btn.blockSignals(False)
            self.site_edit_btn.setText("编辑")
            self._refresh_sites_view()

    def _on_new_folder(self):
        children = self._site_current_children()
        if children is None:
            self._site_path = []
            self._refresh_sites_view()
            return
        name, accepted = QInputDialog.getText(self, "新建文件夹", "文件夹名称：", text="")
        if not accepted:
            return
        try:
            folder = bookmark_data.new_folder(name)
        except ValueError as error:
            self._show_error("新建文件夹失败", str(error))
            return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        children.append(folder)
        self._commit_bookmark_change(
            old_state, old_revision, f"已新建文件夹「{folder['name']}」")

    def _on_new_link(self):
        children = self._site_current_children()
        if children is None:
            self._site_path = []
            self._refresh_sites_view()
            return
        try:
            choices = bookmark_data.folder_choices(self._bookmark_state)
        except Exception:
            self._show_error("无法添加网站", "收藏夹结构异常，请重新导入收藏夹后再试")
            return
        dialog = _BookmarkEditDialog(
            self, node={"kind": "link", "name": "", "url": ""}, choices=choices,
            current_parent=children, is_new=True)
        if dialog.exec() != QDialog.Accepted or dialog.action != "save":
            return
        index = dialog.position_combo.currentIndex()
        if not (0 <= index < len(choices)):
            return
        target_children = choices[index][1]
        try:
            url = bookmark_data.validate_http_link(dialog.url_edit.text())
            name = bookmark_data.validate_link_name(dialog.name_edit.text(), url)
            link = bookmark_data.new_link(name, url)
        except ValueError as error:
            self._show_error("添加网站失败", str(error))
            return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        target_children.append(link)
        self._commit_bookmark_change(
            old_state, old_revision, f"已添加网站「{link['name']}」")

    def _edit_bookmark_node(self, node):
        if not isinstance(node, dict):
            return
        parent = bookmark_data.find_parent_list(self._bookmark_state.get("items", []), node)
        if parent is None:
            return
        exclude = node if node.get("kind") == "folder" else None
        try:
            choices = bookmark_data.folder_choices(self._bookmark_state, exclude=exclude)
        except Exception:
            self._show_error("无法编辑收藏夹", "收藏夹结构异常，请重新导入收藏夹后再试")
            return
        dialog = _BookmarkEditDialog(self, node=node, choices=choices, current_parent=parent)
        if dialog.exec() != QDialog.Accepted:
            return
        if dialog.action == "delete":
            self._delete_bookmark_node(node)
            return
        if dialog.action != "save":
            return
        index = dialog.position_combo.currentIndex()
        if not (0 <= index < len(choices)):
            return
        target_children = choices[index][1]
        url = None
        try:
            if node.get("kind") == "link":
                url = bookmark_data.validate_http_link(dialog.url_edit.text())
                name = bookmark_data.validate_link_name(dialog.name_edit.text(), url)
            else:
                name = bookmark_data.validate_node_name(dialog.name_edit.text())
        except ValueError as error:
            self._show_error("保存收藏夹失败", str(error))
            return
        changed = name != node.get("name", "")
        if node.get("kind") == "link" and url != node.get("url", ""):
            changed = True
        if target_children is not parent:
            changed = True
        if not changed:
            return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        node["name"] = name
        if node.get("kind") == "link":
            node["url"] = url
        if target_children is not parent:
            bookmark_data.remove_node(self._bookmark_state.get("items", []), node)
            target_children.append(node)
        self._commit_bookmark_change(old_state, old_revision, f"已保存「{name}」")

    def _delete_bookmark_node(self, node):
        if not isinstance(node, dict):
            return
        name = str(node.get("name", "")) or ("未命名文件夹" if node.get("kind") == "folder" else "未命名网站")
        if node.get("kind") == "folder":
            sub_folders, sub_links = bookmark_data.count_descendants(node)
            title = "删除文件夹"
            text = f"删除文件夹「{name}」？"
            if sub_folders or sub_links:
                informative = (f"将同时删除其中的 {sub_folders} 个文件夹和 {sub_links} 个网站，"
                               "不可恢复。")
            else:
                informative = "该文件夹当前为空，删除后不可恢复。"
        else:
            title = "删除网站"
            text = f"删除网站「{name}」？"
            informative = "删除后无法恢复；如需找回，可重新导入收藏夹。"
        if not self._confirm_destructive(title, text, informative, "删除"):
            return
        old_state = copy.deepcopy(self._bookmark_state)
        old_revision = self._bookmark_revision
        if not bookmark_data.remove_node(self._bookmark_state.get("items", []), node):
            self._bookmark_state = old_state
            self._show_error("删除收藏夹条目失败", "该条目已不在当前收藏夹中，请刷新后重试")
            return
        self._commit_bookmark_change(old_state, old_revision, f"已删除「{name}」")

    def _mini_btn(self, text, tip, slot, danger=False):
        b = QPushButton(text)
        b.setToolTip(tip)
        # 加大尺寸：原 34×26 在 1100 宽左右会挤成一团；
        # 这里保留原风格（白底圆角），但保证最小可视尺寸，文字更清晰
        b.setFixedSize(60, 28)
        b.setCursor(Qt.PointingHandCursor)
        if danger:
            b.setStyleSheet(
                common.icon_btn_style(True, "background: palette(light);"
                    " color: palette(bright-text); border: 1px solid palette(mid);"
                    " border-radius: 4px; font-weight: bold;")
                + "QPushButton:hover { background: palette(midlight); }")
        else:
            b.setStyleSheet(
                common.icon_btn_style(True, "background: palette(base);"
                    " color: palette(window-text); border: 1px solid palette(mid);"
                    " border-radius: 4px; font-size: 12px;")
                + "QPushButton:hover { background: palette(alternate-base);"
                " border-color: palette(link); }")
        b.clicked.connect(slot)
        return b

    def _program_indices(self):
        return [idx for idx, item in enumerate(self.items)
                if isinstance(item, dict) and not _is_link_item(item)]

    def _refresh_config_cards(self):
        """设置 Tab 只展示并配置软件（程序）：名称 → 图标预览 → 路径 →
        浏览 → 跟随进程树 → 清空 → 上移 → 下移 → 删除。"""
        while self.cfg_layout.count():
            item = self.cfg_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._icon_refs = []
        icons = []
        programs = self._program_indices()
        if not programs:
            empty = QLabel("还没有配置软件。点击下方「添加软件」新增条目，保存后显示在「功能」页「程序」中。")
            empty.setObjectName("configEmpty")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            self.cfg_layout.addWidget(empty)
            return
        for i in programs:
            item = self.items[i]
            card = QFrame()
            card.setObjectName("softCard")
            card.setStyleSheet(
                "QFrame#softCard { background: palette(alternate-base);"
                " border-radius: 6px; }")
            h = QHBoxLayout(card)
            h.setContentsMargins(10, 6, 8, 6)
            h.setSpacing(6)

            drag_lbl = QLabel("⋮⋮")
            drag_lbl.setStyleSheet(
                "color: palette(placeholder-text); background: transparent; border: none;")
            drag_lbl.setFixedWidth(18)
            h.addWidget(drag_lbl)

            # 名称输入（实时同步）
            name_entry = QLineEdit(item.get("name", ""))
            name_entry.setFixedWidth(110)
            name_entry.setPlaceholderText("名称")
            name_entry.textChanged.connect(
                lambda t, idx=i: self._on_item_change(idx, "name", t))
            h.addWidget(name_entry)

            # 图标预览（小）
            icon_path = item.get("icon", "")
            icon_lbl = QLabel("")
            icon_lbl.setFixedSize(28, 24)
            icon_lbl.setAlignment(Qt.AlignCenter)
            icon_lbl.setStyleSheet("background: transparent; border: none;")
            if icon_path:
                icons.append((icon_path, icon_lbl))
            h.addWidget(icon_lbl)

            # 路径输入（实时同步）
            path_entry = QLineEdit(item.get("path", ""))
            path_entry.setPlaceholderText("程序路径")
            path_entry.textChanged.connect(
                lambda t, idx=i: self._on_item_change(idx, "path", t))
            h.addWidget(path_entry, 1)

            # 浏览（路径右侧；放在操作按钮的最左，方便"对准路径"操作）
            h.addWidget(self._mini_btn(
                "浏览", "选择程序文件",
                lambda _c=False, e=path_entry, idx=i: self._browse_file(e, idx)))
            # 第二位起依次：跟随进程树 → 清空 → 上移 → 下移 → 删除
            cb = QCheckBox("跟随进程树")
            cb.setToolTip("跟随进程树：本工具退出时该项启动的软件整树一并关闭")
            cb.setChecked(item.get("linked", True))
            cb.stateChanged.connect(
                lambda st, idx=i: self._set_item_linked(idx, st))
            h.addWidget(cb)
            h.addWidget(self._mini_btn(
                "清空", "清空该项的名称 / 路径 / 图标等配置",
                lambda _c=False, idx=i: self._clear_item(idx)))
            h.addWidget(self._mini_btn(
                "上移", "与上一项软件交换位置",
                lambda _c=False, idx=i: self._move_launcher_item(idx, -1)))
            h.addWidget(self._mini_btn(
                "下移", "与下一项软件交换位置",
                lambda _c=False, idx=i: self._move_launcher_item(idx, 1)))
            h.addWidget(self._mini_btn(
                "删除", "删除该项",
                lambda _c=False, idx=i: self._delete_launcher_item(idx), danger=True))

            self.cfg_layout.addWidget(card)
        self._load_icons(icons, 'config', 22)

    def _load_icons(self, entries, kind, side):
        """Decode bounded icon batches outside Qt; late results cannot replace a refresh."""
        previous = self._icon_events.pop(kind, None)
        if previous is not None:
            previous.set()
        if not entries:
            return
        cancelled = threading.Event()
        self._icon_events[kind] = cancelled
        deadline = time.monotonic() + 15.0
        entries = tuple(entries[:48 if kind == "sites" else 128])

        def check():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise ValueError('图标读取已取消或超过时间预算')

        def work():
            from toolbox.image_safety import image_raster, read_image_bytes
            results = []
            failed = []
            remaining = 64 * 1024 * 1024

            def raster_one(source, data):
                for attempt in range(5):
                    check()
                    try:
                        return image_raster(data, side=side,
                            allowed_formats=('PNG', 'JPEG', 'WEBP', 'BMP', 'GIF', 'ICO', 'TIFF'),
                            timeout=max(0.000001, min(10.0, deadline - time.monotonic())), check=check)
                    except Exception as error:
                        check()
                        reason = getattr(error, "reason", "")
                        if reason != "busy" or attempt == 4:
                            failed.append(source)
                            return None
                    time.sleep(0.04)
                return None

            try:
                for index, (source, _target) in enumerate(entries):
                    check()
                    if remaining <= 0:
                        break
                    try:
                        if isinstance(source, str) and source.startswith("data:"):
                            data = bookmark_data.decode_icon_data_uri(
                                source, max_bytes=min(512 * 1024, remaining))
                        else:
                            data = read_image_bytes(
                                source, min(20 * 1024 * 1024, remaining), check)
                    except Exception:
                        check()
                        failed.append(source)
                        continue
                    remaining -= len(data)
                    raster = raster_one(source, data)
                    if raster is None:
                        continue
                    check()
                    results.append((index, raster))
                    if kind == "sites":
                        source, target = entries[index]
                        common.post_to_main(
                            self._apply_decoded_site_icon, source, target, raster, cancelled)
                check()
            except ValueError:
                # 视图切换 / 刷新触发的取消或超时属于正常收尾，静默返回已解码部分
                pass
            if kind == "sites":
                return results, failed
            return results

        def done(results, error):
            if cancelled.is_set() or self._icon_events.get(kind) is not cancelled:
                return
            self._icon_events.pop(kind, None)
            if error or results is None:
                return
            if kind == "sites":
                _decoded, failed = results
                for source in failed:
                    self._remember_site_icon_failure(source)
                QTimer.singleShot(0, self._load_visible_site_icons)
                return
            from gui_qt.safe_image import qimage_from_raster
            from shiboken6 import isValid
            for index, raster in results:
                _source, target = entries[index]
                try:
                    pixmap = QPixmap.fromImage(qimage_from_raster(raster))
                except Exception:
                    continue
                if not isValid(target):
                    continue
                if kind == 'panel':
                    target.set_icon_pixmap(pixmap)
                else:
                    target.setPixmap(pixmap)
                    self._icon_refs.append(pixmap)

        common.run_bg(work, done, owner=self)

    def on_unload(self):
        self._search_timer.stop()
        self._site_resize_timer.stop()
        self._site_scroll_timer.stop()
        for cancelled in self._icon_events.values():
            cancelled.set()
        self._icon_events.clear()
        super().on_unload()

    def _on_item_change(self, idx, key, value):
        if 0 <= idx < len(self.items):
            self.items[idx][key] = value

    def _browse_file(self, entry, idx):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择程序", "", "可执行文件 (*.exe);;所有文件 (*.*)")
        if path and 0 <= idx < len(self.items):
            entry.setText(path)
            self.items[idx]["path"] = path

    def _clear_item(self, idx):
        """清空按钮：清空该项的 name/path/icon，linked 保留默认 True。

        不弹二次确认（外已有 删除按钮做危险操作，避免两个高危动作堆叠）。
        清空后点「保存并刷新面板」立即生效。
        """
        if not (0 <= idx < len(self.items)):
            return
        self.items[idx]["name"] = ""
        self.items[idx]["path"] = ""
        self.items[idx]["icon"] = ""
        self._refresh_config_cards()
        self.app.toast("已清空该项配置（未保存，点底部「保存并刷新面板」生效）", "info")

    def _add_item(self):
        self.items.append({"name": "", "path": "", "icon": "", "linked": True})
        self._refresh_config_cards()

    def _move_launcher_item(self, idx, direction):
        programs = self._program_indices()
        if idx not in programs:
            return
        pos = programs.index(idx)
        new_pos = pos + direction
        if 0 <= new_pos < len(programs):
            other = programs[new_pos]
            self.items[idx], self.items[other] = self.items[other], self.items[idx]
            self._refresh_config_cards()

    def _delete_launcher_item(self, idx):
        if 0 <= idx < len(self.items) and not _is_link_item(self.items[idx]):
            self.items.pop(idx)
            self._refresh_config_cards()

    def _save_and_refresh(self):
        self._persist_items()
        self._refresh_config_cards()
        self._refresh_panel()
        self.app.toast("软件面板已更新", "success")

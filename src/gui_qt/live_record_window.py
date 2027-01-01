# -*- coding: utf-8 -*-
"""直播录制 · 二级界面（抖音 / B站 / 快手 / 微博 / 小红书 / 网易云 / CCTV / 自定义直播源）。

界面结构对齐参考项目「江湖录播」（D:/PythonApps/Python版全量/ui/main_window.py）：
  两行工具栏（添加主播 / 批量导入 / 批量修改 / 开启监控录制 / 一键停止 /
            立即检测 / 录制设置 / 推送设置 / FLV・TS 修复 / 写时间码 / 目录 / 状态）
  + 顶部详情条 + 主播表格（状态着色、勾选列、双击切换监控/录制）
  + 下方运行日志（QSplitter 可拖）+ 状态栏
  + 右键菜单（检测、重新录制、独立设置、备注、复制与删除）
  + 底部「抖音直播 / B站直播」切换（同源 UI，两套列表互不影响）

录制特性参考 BililiveRecorder 2.20.0：
  断线续传 / 按时间·按大小分段 / 断流重连 / 弹幕录制（六平台 JSONL，B站另存 XML）/
  封面保存 / 标题过滤 / 文件按主播分目录 / FLV 修复 / 写时间码（tmcd 轨）。
"""

from __future__ import annotations

import os
import time
from datetime import datetime

from PySide6.QtCore import (QAbstractTableModel, QDateTime, QEvent, QModelIndex, QObject,
                            QRect, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import QAction, QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateTimeEdit, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QProgressDialog, QPushButton, QSpinBox, QSplitter,
    QSizePolicy, QStackedWidget, QStatusBar, QStyledItemDelegate, QStyle,
    QStyleOptionViewItem, QTableView, QVBoxLayout, QWidget,
)

from toolbox import live_record as LR
from gui_qt import theme
from gui_qt.auto_hide_label import AutoHideLabel
from gui_qt.navigation import line_icon
from gui_qt.table_columns import configure_table_columns
from gui_qt.table_sort import install_callback, sort_key, sort_records

A = Qt.AlignmentFlag

# 状态栏平台标识：每个平台保留一个识别字，避免一行太长。
STATUS_TAGS = {
    "douyin": "抖",
    "bili": "b",
    "kuaishou": "快",
    "weibo": "微",
    "xiaohongshu": "红",
    "netease": "网",
    "cctv": "C",
    "custom": "自",
}

# 列：(key, 标题, 宽, 对齐)
COLUMNS = [
    ("selected", "选择", 36, A.AlignCenter),
    ("idx", "序号", 44, A.AlignCenter),
    ("name", "主播名称", 150, A.AlignLeft | A.AlignVCenter),
    ("live", "直播状态", 80, A.AlignCenter),
    ("checked", "监控时间", 84, A.AlignCenter),
    ("elapsed", "已录时间", 84, A.AlignCenter),
    ("stop", "录满停止", 88, A.AlignCenter),
    ("content", "录制内容", 62, A.AlignCenter),
    ("monitoring", "监控状态", 62, A.AlignCenter),
    ("want_record", "是否录制", 58, A.AlignCenter),
    ("quality", "录制质量", 118, A.AlignCenter),
    ("segment", "分段录制", 76, A.AlignCenter),
    ("online", "在线人数", 78, A.AlignCenter),
    ("title", "直播标题", 180, A.AlignLeft | A.AlignVCenter),
]
COL_INDEX = {c[0]: i for i, c in enumerate(COLUMNS)}
VOLATILE = ("live", "checked", "elapsed", "monitoring",
            "want_record", "online", "stop", "content", "quality")

# 清晰度档位（手动可选，不必等「识别」返回）
QUALITY_PRESETS = {
    "douyin": [("自动（最高可用）", ""), ("最高质量优选", "best_verified"),
               ("原画", "_origin"), ("蓝光", "_md"),
               ("1080P", "FULL_HD1"), ("720P", "HD1"), ("540P", "SD1"),
               ("360P", "SD2")],
    "bili": [("自动（最高可用）", ""), ("原画", "10000"), ("蓝光", "400"),
             ("超清", "250"), ("高清", "150"), ("流畅", "80"),
             ("4K", "20000"), ("HDR", "25000"), ("杜比", "30000")],
    "kuaishou": [("自动（最高可用）", "")],
    "weibo": [("自动（最高可用）", "")],
    "xiaohongshu": [("自动（最高可用）", "")],
    "netease": [("自动（最高可用）", "")],
    "cctv": [("自动（最高可用）", "")],
    "custom": [("自动（最高可用）", "")],
}


def fmt_num(v):
    try:
        return "{:,}".format(int(v))
    except (TypeError, ValueError):
        return str(v or "-")


def _parse_room(platform, text):
    """从输入里提取房间号（房间号 / 直播间链接）。"""
    from toolbox.live_room_resolver import parse_room_input
    return parse_room_input(platform, text)


def _open_dir(path):
    os.makedirs(path, exist_ok=True)
    try:
        os.startfile(path)  # noqa: S606
    except Exception:
        pass


def _fmt_bytes(value):
    """字节数 → 录制流量显示（B/KB/MB/GB）。"""
    number = float(value or 0)
    if number <= 0:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return ("%.0f %s" if unit == "B" else "%.1f %s") % (number, unit)
        number /= 1024.0
    return "0 B"


_MEDIA_URL_SUFFIXES = (".m3u8", ".flv", ".ts")


def _is_media_url(url):
    """地址路径是否为直接媒体流（.m3u8/.flv/.ts）。"""
    try:
        from urllib.parse import urlsplit
        path = (urlsplit(str(url or "").strip()).path or "").lower()
    except ValueError:
        return False
    return path.endswith(_MEDIA_URL_SUFFIXES)


def _helper_source_url(anchor):
    """辅助窗口应打开的页面地址：直播流地址失效时回退保存的原始页面。"""
    room = str(getattr(anchor, "room", "") or "").strip()
    page = str(getattr(anchor, "page_url", "") or "").strip()
    if page and (not room or _is_media_url(room)):
        return page
    return room


# 四川卫视普通频道页与同频道 4K 超高清 SDR 页（更高码率/分辨率）。
SCTV_SD_PAGE = "https://www.sctv.com/channelLive/1016553"
SCTV_4K_PAGE = "https://www.sctv.com/channelLive/1970689144638746626"


def _sctv_4k_source(anchor):
    """四川卫视普通频道主播 → 4K 超高清 SDR 频道页；不匹配返回空。"""
    page = str(getattr(anchor, "page_url", "") or "").strip()
    room = str(getattr(anchor, "room", "") or "").strip()
    if not page and not _is_media_url(room):
        page = room
    if page.startswith(SCTV_SD_PAGE):
        return SCTV_4K_PAGE
    # 兼容旧配置没有保存 page_url、但主播名与流域名能确认是四川卫视的情况。
    name = str(getattr(anchor, "name", "") or "")
    if ("四川卫视" in name and "4K" not in name.upper()
            and ("scgczm.com" in room or "sctv.com" in page)):
        return SCTV_4K_PAGE
    return ""


class _AnchorItemDelegate(QStyledItemDelegate):
    """原生 delegate 绘制，只把勾选列的原生勾选框居中并去掉单元格焦点态。

    带勾选指示器的焦点项交给基础样式绘制时，会在勾选框右侧文本区单独画
    一块渐变焦点框；勾选框也固定贴在单元格左侧。清除焦点状态并用同一
    原生勾选绘制居中到单元格，勾选命中与绘制共用同一居中矩形。
    """

    _CHECK_SIDE = 16

    @classmethod
    def _check_rect(cls, cell_rect):
        out = QRect(0, 0, cls._CHECK_SIDE, cls._CHECK_SIDE)
        out.moveCenter(cell_rect.center())
        return out

    @staticmethod
    def _is_checked(index):
        value = index.data(Qt.ItemDataRole.CheckStateRole)
        if value is None:
            return None
        return value in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.column() == COL_INDEX["selected"]:
            # 先不让默认布局在左侧画勾选框，稍后按居中矩形画同一原生指示器。
            option.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator

    def paint(self, painter, option, index):
        if option.state & QStyle.StateFlag.State_HasFocus:
            option = QStyleOptionViewItem(option)
            option.state &= ~QStyle.StateFlag.State_HasFocus
        super().paint(painter, option, index)
        if index.column() != COL_INDEX["selected"]:
            return
        checked = self._is_checked(index)
        if checked is None:
            return
        check_opt = QStyleOptionViewItem(option)
        check_opt.rect = self._check_rect(option.rect)
        check_opt.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        if checked:
            check_opt.state |= QStyle.StateFlag.State_On
        else:
            check_opt.state &= ~QStyle.StateFlag.State_On
        check_opt.state &= ~QStyle.StateFlag.State_NoChange
        widget = option.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
                            check_opt, painter, widget)

    def editorEvent(self, event, model, option, index):
        if (index.column() == COL_INDEX["selected"]
                and event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton):
            if not self._check_rect(option.rect).contains(event.position().toPoint()):
                return False
            checked = self._is_checked(index)
            if checked is None:
                return False
            new_state = (Qt.CheckState.Unchecked.value if checked
                         else Qt.CheckState.Checked.value)
            return model.setData(index, new_state, Qt.ItemDataRole.CheckStateRole)
        return super().editorEvent(event, model, option, index)


class AnchorModel(QAbstractTableModel):
    """主播表格模型（只发 dataChanged，刷新不丢选中与滚动位置）。"""

    def __init__(self, manager, parent=None):
        super().__init__(parent)
        self.manager = manager
        self._sort_column = -1
        self._sort_ascending = True
        self._rows = list(manager.anchors)

    @property
    def anchors(self):
        return self._rows

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.anchors)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal:
            if role == Qt.ItemDataRole.DisplayRole:
                return COLUMNS[section][1]
            if role == Qt.ItemDataRole.ToolTipRole:
                key, title, *_ = COLUMNS[section]
                if key == "monitoring":
                    return ("监控状态：未监控 / 等待开播 / 下播检测。\n"
                            "录制中会继续按间隔检测是否下播，检测到关播就停止录制。")
                if key == "stop":
                    return "录制多少分钟后停止录制；不限表示持续录制到下播或手动停止。"
                return title
        return None

    def flags(self, index):
        base = super().flags(index)
        if index.isValid() and COLUMNS[index.column()][0] == "selected":
            return base | Qt.ItemFlag.ItemIsUserCheckable
        return base

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if index.isValid() and role == Qt.ItemDataRole.CheckStateRole \
                and COLUMNS[index.column()][0] == "selected":
            a = self.anchors[index.row()]
            a.selected = value in (Qt.CheckState.Checked.value, Qt.CheckState.Checked)
            self.dataChanged.emit(index, index, [role])
            return True
        return False

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.anchors)):
            return None
        a = self.anchors[index.row()]
        key = COLUMNS[index.column()][0]

        if role == Qt.ItemDataRole.CheckStateRole and key == "selected":
            return Qt.CheckState.Checked if a.selected else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.DisplayRole:
            return self._text(a, index.row(), key)
        if role == Qt.ItemDataRole.BackgroundRole:
            if a.recording:
                return QBrush(QColor(theme.color("accent_soft")))
            if a.live:
                return QBrush(QColor(theme.color("surface_alt")))
            return None
        if role == Qt.ItemDataRole.ForegroundRole:
            if a.error:
                return QBrush(QColor(theme.color("danger")))
            if key in ("monitoring", "want_record") and not self._flag(a, key):
                return QBrush(QColor(theme.color("muted")))
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(COLUMNS[index.column()][3])
        if role == Qt.ItemDataRole.FontRole and a.recording:
            f = QFont()
            f.setBold(True)
            return f
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip(a)
        return None

    @staticmethod
    def _flag(a, key):
        return a.monitoring if key == "monitoring" else getattr(a, "_want_record", False)

    def _text(self, a, row, key):
        if key == "selected":
            return ""
        if key == "idx":
            return str(self.manager.anchors.index(a) + 1)
        if key == "name":
            return a.name or a.room or "-"
        if key == "live":
            if a.error:
                return "取流失败"
            return "已开播" if a.live else "等待开播"
        if key == "checked":
            return (a.last_check or "")[11:19] or "-"
        if key == "elapsed":
            return LR.fmt_duration(self.manager.elapsed(a))
        if key == "stop":
            n = a.stop_minutes or int(self.manager.settings.get("stop_minutes") or 0)
            return "%d 分钟" % n if n else "不限"
        if key == "content":
            return "音频" if int(getattr(a, "content", 0) or 0) == 1 else "视频"
        if key == "monitoring":
            # 录制中监控不会停：只是为了检测是否下播，所以显示「下播检测」
            if not a.monitoring:
                return "未监控"
            return "下播检测" if (a.live and a.recording) else "等待开播"
        if key == "want_record":
            return "是" if getattr(a, "_want_record", False) else "否"
        if key == "quality":
            return a.quality_label or a.quality or "自动"
        if key == "segment":
            if a.segment:
                if a.segment_mb:
                    return "%d MB/段" % a.segment_mb
                return "%d 分钟/段" % (a.segment_minutes or 30)
            mode = self.manager.settings.get("segment_mode") or "关闭"
            if mode == "按时间":
                return "全局%d分钟" % int(self.manager.settings.get("segment_minutes") or 0)
            if mode == "按大小":
                return "全局%s MB" % self.manager.settings.get("segment_mb")
            return "否"
        if key == "online":
            return fmt_num(a.online) if a.online not in (None, "") else "-"
        if key == "title":
            return a.title or ""
        return ""

    def _tooltip(self, a):
        lines = [f"房间号：{a.room or '待开播（按账号主页自动获取）'}",
                 f"主播：{a.name or '-'}",
                 f"状态：{'已开播' if a.live else '等待开播'}",
                 f"最后检测：{a.last_check or '-'}",
                 f"录制质量：{a.quality_label or a.quality or '自动'}",
                 f"录制内容：{'音频' if int(getattr(a, 'content', 0) or 0) == 1 else '视频'}",
                 f"录满停止：{'%d 分钟' % a.stop_minutes if a.stop_minutes else '不限'}"]
        details = self.manager.quality_details(a)
        if details:
            lines.extend(details.split("　|　"))
        if a.error:
            lines.append("失败原因：" + a.error)
        note = getattr(a, "_note", "")
        if note:
            lines.append("提示：" + note)
        if a.segment:
            lines.append("分段：" + ("%d MB/段" % a.segment_mb if a.segment_mb
                                    else "%d 分钟/段" % (a.segment_minutes or 30)))
        if a.remark:
            lines.append("备注：" + a.remark)
        if a.recording:
            lines.append("正在录制")
        if a.error:
            lines.append("错误：" + a.error)
        if a.title:
            lines.append("标题：" + a.title)
        return "\n".join(lines)

    def refresh_all(self):
        self.beginResetModel()
        self._rows = self._ordered_rows()
        self.endResetModel()

    def _ordered_rows(self):
        rows = list(self.manager.anchors)
        if self._sort_column < 0:
            return rows
        key = COLUMNS[self._sort_column][0]

        def value(anchor):
            if key == "elapsed":
                return sort_key(self.manager.elapsed(anchor))
            return sort_key(self._text(anchor, 0, key))

        return sort_records(rows, value, ascending=self._sort_ascending)

    def set_display_sort(self, column, ascending):
        """只重排显示行，管理层顺序、勾选与当前选中跟随同一个主播。"""
        previous = list(self._rows)
        self.layoutAboutToBeChanged.emit()
        indexes = self.persistentIndexList()
        self._sort_column, self._sort_ascending = column, ascending
        self._rows = self._ordered_rows()
        positions = {id(anchor): row for row, anchor in enumerate(self._rows)}
        remapped = [self.index(positions[id(previous[index.row()])], index.column())
                    for index in indexes]
        self.changePersistentIndexList(indexes, remapped)
        self.layoutChanged.emit()

    def refresh_volatile(self):
        if not self.anchors:
            return
        cols = [COL_INDEX[k] for k in VOLATILE]
        roles = [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.BackgroundRole,
                 Qt.ItemDataRole.ForegroundRole]
        for c in cols:
            self.dataChanged.emit(self.index(0, c),
                                  self.index(len(self.anchors) - 1, c), roles)


class Bridge(QObject):
    """监控线程 → GUI 线程。"""
    logged = Signal(str, str)
    changed = Signal()
    record_state = Signal(object, bool)
    danmaku = Signal(str, str, str, object)
    preview_event = Signal(object, str, str)
    helper_requested = Signal(object, str)


class PlatformPane(QWidget):
    """一个平台的录制面板（表格 + 日志 + 工具栏 + 右键菜单）。"""

    autoUpload = Signal(object)

    def __init__(self, win, platform, parent=None):
        super().__init__(parent)
        self.win = win
        self.platform = platform
        self.pinfo = LR.PLATFORMS[platform]
        self.bridge = Bridge()
        self.bridge.logged.connect(self._on_log, Qt.ConnectionType.QueuedConnection)
        self.bridge.changed.connect(self._on_changed, Qt.ConnectionType.QueuedConnection)
        self.bridge.record_state.connect(self._on_record_state, Qt.ConnectionType.QueuedConnection)
        self.bridge.danmaku.connect(self._on_danmaku, Qt.ConnectionType.QueuedConnection)
        self.bridge.preview_event.connect(self._on_preview_event, Qt.ConnectionType.QueuedConnection)
        self.bridge.helper_requested.connect(
            self._on_helper_requested, Qt.ConnectionType.QueuedConnection)
        from toolbox.live_preview import LivePreview
        self.preview = LivePreview(on_event=self.bridge.preview_event.emit)
        self.overlays = {}
        self._helper_active = False
        self._login_state = None
        self._login_checked = 0.0
        self._speed_samples = {}
        self._rec_metrics = {}

        state = (win.state.get("platforms") or {}).get(platform) or {}
        self.manager = LR.RecordManager(platform, state.get("settings"),
                                        on_event=self.bridge.logged.emit,
                                        on_change=self.bridge.changed.emit,
                                        on_record_state=self.bridge.record_state.emit,
                                        on_danmaku=self.bridge.danmaku.emit,
                                        on_capture_error=self.bridge.helper_requested.emit)
        self.manager.load_dict(state)
        self.autoUpload.connect(self._on_auto_upload, Qt.ConnectionType.QueuedConnection)
        self.manager.set_session_complete(self.autoUpload.emit)

        lay = QVBoxLayout(self)
        if getattr(win, "embedded", False):
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(12)
        else:
            lay.setContentsMargins(8, 6, 8, 6)
            lay.setSpacing(4)

        toolbars = QWidget()
        toolbars.setObjectName("recordingToolbars")
        toolbars.setAttribute(Qt.WA_StyledBackground, True)
        toolbars.setStyleSheet(
            "QWidget#recordingToolbars { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 8px; }")
        toolbar_layout = QVBoxLayout(toolbars)
        toolbar_layout.setContentsMargins(8, 8, 8, 8)
        toolbar_layout.setSpacing(8)
        self._build_toolbars(toolbar_layout)
        lay.addWidget(toolbars)

        # ---- 顶部详情条 ----
        self.info = QLabel("共 0 个主播")
        self.info.setObjectName("recordingSummary")
        self.info.setStyleSheet(
            "QLabel#recordingSummary { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 6px; "
            "padding: 4px 8px; color: palette(text); }")
        self.info.setMinimumHeight(24)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setWordWrap(True)
        self.info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.info)

        # ---- 表格 + 日志 ----
        split = QSplitter(Qt.Orientation.Vertical)
        self.model = AnchorModel(self.manager, self)
        self.table = QTableView()
        self.table.setObjectName("recordingAnchors")
        self.table.setStyleSheet(
            "QTableView#recordingAnchors { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 6px; }")
        self.table.setModel(self.model)
        self.table.setItemDelegate(_AnchorItemDelegate(self.table))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        hh = self.table.horizontalHeader()
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        hh.setHighlightSections(False)
        hh.setTextElideMode(Qt.TextElideMode.ElideRight)
        hh.setFixedHeight(max(32, hh.fontMetrics().height() + 12))
        for i, (_k, _t, w, _a) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, w)
        hh.setStretchLastSection(True)
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        configure_table_columns(
            self.table,
            minimums={2: 100, 3: 64, 4: 76, 5: 76, 6: 64, 7: 40,
                      8: 56, 9: 40, 10: 48, 11: 40, 12: 60, 13: 120},
            fixed={0: 36, 1: 44}, stretch=[2, 13], auto_fit=True)
        install_callback(self.table, self.model.set_display_sort,
                         skip_columns=(0,), tri_state=True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_menu)
        self.table.doubleClicked.connect(self._on_double)
        # 勾选由原生 delegate 经 CheckStateRole 处理，clicked 中再次反转会抵消点击。

        logbox = QWidget()
        logbox.setObjectName("recordingLogPanel")
        logbox.setAttribute(Qt.WA_StyledBackground, True)
        logbox.setStyleSheet(
            "QWidget#recordingLogPanel { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 8px; }")
        lv = QVBoxLayout(logbox)
        lv.setContentsMargins(8, 8, 8, 8)
        lv.setSpacing(6)
        cap = QLabel("运行日志")
        cap.setObjectName("recordingLogCaption")
        cap.setStyleSheet(
            "QLabel#recordingLogCaption { background: transparent; "
            "color: palette(text); border: none; font-weight: bold; }")
        lv.addWidget(cap)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setFont(QFont("Consolas", 9))
        self.log.setObjectName("recordingLog")
        self.log.setStyleSheet(
            "QPlainTextEdit#recordingLog { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 4px; }")
        lv.addWidget(self.log)

        split.addWidget(self.table)
        split.addWidget(logbox)
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 1)
        split.setSizes([520, 180])
        lay.addWidget(split, 1)

        try:
            directory = self.manager.out_dir(create=False)
            self._log(f"{self.pinfo['name']}录制面板就绪（保存目录：{directory}）", "info")
        except OSError as exc:
            self._log(str(exc), "warn")

    def _build_toolbars(self, lay):
        if getattr(self.win, "embedded", False):
            self._build_embedded_toolbars(lay)
            return
        self._build_standalone_toolbars(lay)

    def _monitor_button_tip(self):
        if self.platform == "custom":
            return "单独控制自定义直播源：按间隔检测开播，开播即自动录制"
        return "统一控制所有平台（自定义直播源除外）：按间隔检测开播，开播即自动录制"

    def _build_standalone_toolbars(self, lay):
        # 独立窗口沿用主分支的两行工具栏结构。
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self._tbtn(bar, "添加主播", self.on_add, "添加一个直播间（房间号 / 直播间链接）", icon="plus")
        self._tbtn(bar, "批量导入", self.on_batch, "每行一个房间号或直播间链接")
        self.btn_batch = self._tbtn(bar, "批量修改 ▾", None, "对勾选的主播批量设置")
        self.btn_batch.clicked.connect(self._on_batch_menu)
        bar.addSpacing(10)
        self.btn_mon = self._tbtn(bar, "开启监控录制", self.on_toggle_monitor,
                                  self._monitor_button_tip(), icon="play")
        self._tbtn(bar, "一键停止录制", self.on_stop_all, "停止本平台全部录制任务")
        self._tbtn(bar, "⟳ 立即检测", self.on_check_now, "立刻检测所有监控中的主播")
        bar.addStretch(1)
        self._tbtn(bar, "全选", lambda: self._check_all(True))
        self._tbtn(bar, "取消", lambda: self._check_all(False))
        lay.addLayout(bar)

        bar2 = QHBoxLayout()
        bar2.setSpacing(6)
        self._tbtn(bar2, "录制设置", self.on_settings)
        self._tbtn(bar2, "推送设置", self.on_push_settings)
        if self.platform == "custom":
            self._tbtn(bar2, "4K(1080p)", self.on_helper_capture_4k,
                       "四川卫视「4K超高清SDR」频道（源站实际1920×1080/50fps约5.5Mbps，不是真4K；需辅助窗口登录抓流）")
        self._tbtn(bar2, "FLV / TS 修复", self.on_repair_flv,
                   "修复 FLV 标签与时间戳，或重封装 TS 跳过损坏数据包；保留原文件")
        self._tbtn(bar2, "写时间码", self.on_timecode,
                   "录制完成后给文件写容器时间码（ts/flv → mp4 + tmcd 轨，画质不变）")
        self._tbtn(bar2, "视频弹幕渲染", self.win._open_video_danmaku_render,
                   "选择视频和弹幕文件，合成带弹幕的 MP4 片段", icon="video")
        bar2.addStretch(1)
        lay.addLayout(bar2)
        bar3 = QHBoxLayout()
        bar3.setSpacing(6)
        self._tbtn(bar3, "打开录制目录", self.on_open_output_dir)
        self._tbtn(bar3, "清除状态", self.on_clear_states,
                   "清空本页运行状态与日志（直播/录制/监控/已录时间/在线人数），"
                   "主播列表、备注和录制设置保留；正在录制会先停止并打包")
        self._add_rec_status_block(bar3)
        bar3.addStretch(1)
        bt_dm = self._tbtn(bar3, "弹幕姬", self.win._open_danmaku_window,
                           "打开弹幕姬窗口：实时弹幕、回放包、转弹幕机 TXT")
        bt_dm.setProperty("variant", "primary")
        lay.addLayout(bar3)

    def _build_embedded_toolbars(self, lay):
        self._build_direct_toolbars(lay, spacing=8)

    def _build_direct_toolbars(self, lay, spacing):
        # 直接展示常用操作；后处理与目录操作并作一行，弹幕姬固定在最右。
        bar = QHBoxLayout()
        bar.setSpacing(spacing)
        self._tbtn(bar, "添加主播", self.on_add, "添加一个直播间（房间号 / 直播间链接）", icon="plus")
        self._tbtn(bar, "批量导入", self.on_batch, "每行一个房间号或直播间链接")
        self.btn_batch = self._tbtn(bar, "批量修改 ▾", None, "对勾选的主播批量设置")
        self.btn_batch.clicked.connect(self._on_batch_menu)
        self._tbtn(bar, "一键停止录制", self.on_stop_all, "停止本平台全部录制任务")
        bar.addStretch(1)
        self.btn_mon = self._tbtn(bar, "开启监控录制", self.on_toggle_monitor,
                                  self._monitor_button_tip(), icon="play")
        lay.addLayout(bar)

        bar2 = QHBoxLayout()
        bar2.setSpacing(spacing)
        self._tbtn(bar2, "⟳ 立即检测", self.on_check_now, "立刻检测所有监控中的主播")
        self._tbtn(bar2, "全选", lambda: self._check_all(True))
        self._tbtn(bar2, "取消", lambda: self._check_all(False))
        self._tbtn(bar2, "录制设置", self.on_settings)
        self._tbtn(bar2, "推送设置", self.on_push_settings)
        if self.platform == "custom":
            self._tbtn(bar2, "4K(1080p)", self.on_helper_capture_4k,
                       "四川卫视「4K超高清SDR」频道（源站实际1920×1080/50fps约5.5Mbps，不是真4K；需辅助窗口登录抓流）")
        lay.addLayout(bar2)

        bar3 = QHBoxLayout()
        bar3.setSpacing(spacing)
        self._tbtn(bar3, "FLV / TS 修复", self.on_repair_flv,
                   "修复 FLV 标签与时间戳，或重封装 TS 跳过损坏数据包；保留原文件")
        self._tbtn(bar3, "写时间码", self.on_timecode,
                   "录制完成后给文件写容器时间码（ts/flv → mp4 + tmcd 轨，画质不变）")
        self._tbtn(bar3, "视频弹幕渲染", self.win._open_video_danmaku_render,
                   "选择视频和弹幕文件，合成带弹幕的 MP4 片段", icon="video")
        self._tbtn(bar3, "打开录制目录", self.on_open_output_dir)
        self._tbtn(bar3, "清除状态", self.on_clear_states,
                   "清空本页运行状态与日志（直播/录制/监控/已录时间/在线人数），"
                   "主播列表、备注和录制设置保留；正在录制会先停止并打包")
        self._add_rec_status_block(bar3)
        bar3.addStretch(1)
        bt_dm = self._tbtn(bar3, "弹幕姬", self.win._open_danmaku_window,
                           "打开弹幕姬窗口：实时弹幕、回放包、转弹幕机 TXT")
        bt_dm.setProperty("variant", "primary")
        lay.addLayout(bar3)

    # ---------- 小工具 ----------
    def _add_rec_status_block(self, layout):
        self.rec_status = QLabel("录制：无")
        self.rec_status.setObjectName("recordingStatus")
        self.rec_status.setStyleSheet(
            "QLabel#recordingStatus { background: transparent; border: none; "
            "color: palette(placeholder-text); font-size: 11px; }")
        self.rec_status.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.rec_status)

    def _tbtn(self, layout, text, slot, tip="", *, icon=""):
        b = QPushButton(text)
        if icon:
            self._set_toolbar_icon(b, icon)
        b.setStyleSheet("padding:5px 10px;")
        if tip:
            b.setToolTip(tip)
        if slot is not None:
            b.clicked.connect(slot)
        layout.addWidget(b)
        return b

    @staticmethod
    def _set_toolbar_icon(button, name):
        button.setProperty("recordingToolbarIcon", name)
        button.setIcon(line_icon(name, theme.color("text"), 16))
        button.setIconSize(QSize(16, 16))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange:
            for button in self.findChildren(QPushButton):
                name = button.property("recordingToolbarIcon")
                if name:
                    self._set_toolbar_icon(button, name)

    def login_state(self):
        """当前平台的登录态文案（统一管理层只读判断，不展示凭据内容）。

        结果缓存 10 秒，既跟随统一管理的关闭/清除状态，又不每秒解密凭据。
        """
        now = time.time()
        if self._login_state is None or now - self._login_checked >= 10:
            if not LR.needs_login(self.platform):
                self._login_state = "无需登录"
            else:
                try:
                    self._login_state = ("已登录" if LR.has_login(self.platform)
                                         else "游客态")
                except Exception:  # noqa: BLE001 - 状态读取失败不影响录制
                    self._login_state = "游客态"
            self._login_checked = now
        return self._login_state

    def _log(self, text, level="debug"):
        color = {"ok": "#0A7A0A", "warn": "#B06000",
                 "error": "#C00000", "info": "#0A5AA0"}.get(level, "#777777")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        safe = (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
        self.log.appendHtml('<span style="color:#9A9A9A">[%s]</span> '
                            '<span style="color:%s">%s</span>' % (ts, color, safe))
        sb = self.log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_auto_upload(self, event):
        """整场录制结束后自动命名并上传；手动停止先确认。"""
        if self.win.shutdown_pending or self.win.shutdown_complete:
            return
        from gui_qt.common import run_bg
        from toolbox import live_auto_upload
        if event.get('manual'):
            answer = QMessageBox.question(
                self, '自动上传', '本场为手动停止，是否自动上传网盘和 B站？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self.bridge.logged.emit('info', '已跳过本场自动上传')
                return
        files = list(event.get('files') or [])
        platform = str(event.get('platform') or '')
        if not files:
            return
        self.bridge.logged.emit('info', '本场录制结束，开始自动命名与上传')

        def work():
            return live_auto_upload.process_session(
                files, platform, manual=bool(event.get('manual')),
                on_progress=lambda text: self.bridge.logged.emit('info', str(text)),
                name=str(event.get('name') or ''))

        def done(result, error):
            if error:
                self.bridge.logged.emit('warn', '自动上传失败：%s' % error)
                return
            state = (result or {}).get('state')
            message = (result or {}).get('message') or ''
            if state == 'done':
                self.bridge.logged.emit(
                    'ok', '自动上传完成：%s' % ((result or {}).get('title') or ''))
            elif state == 'skipped':
                self.bridge.logged.emit('info', '自动上传跳过：%s' % message)
            else:
                self.bridge.logged.emit('warn', '自动上传结果待核对：%s' % message)

        run_bg(work, done, owner=self)

    def _on_log(self, level, text):
        self._log(text, level)

    def _on_changed(self):
        if self.win.shutdown_pending or self.win.shutdown_complete:
            return
        self._login_state = None  # 账号可能在统一管理里切换，下次刷新重新判定
        self.model.refresh_volatile()
        self.refresh_recording_status()
        self.win.refresh_monitor_buttons()
        self.win.refresh_status()
        self.win.schedule_save()

    def _sample_rec_metrics(self):
        """采样本页所有录制任务的累计字节与 5 秒滚动流入速率。"""
        now = time.monotonic()
        metrics = {}
        for anchor in self.manager.anchors:
            if not anchor.recording:
                self._speed_samples.pop(anchor.key, None)
                continue
            size = self.manager.bytes_written(anchor)
            samples = list(self._speed_samples.get(anchor.key) or [])
            samples.append((now, size))
            cutoff = now - 5.0
            samples = [item for item in samples if item[0] >= cutoff]
            if len(samples) < 2:
                speed = 0.0
            else:
                first_at, first_size = samples[0]
                elapsed = samples[-1][0] - first_at
                speed = max(0.0, (samples[-1][1] - first_size) / elapsed
                            ) if elapsed > 0 else 0.0
            self._speed_samples[anchor.key] = samples
            metrics[anchor.key] = (size, speed)
        alive = {anchor.key for anchor in self.manager.anchors if anchor.recording}
        for key in list(self._speed_samples):
            if key not in alive:
                self._speed_samples.pop(key, None)
        self._rec_metrics = metrics
        return metrics

    def recording_metrics(self, anchor):
        """选中主播的 (已写入字节, 流入速度)。"""
        if not anchor.recording:
            return 0, 0.0
        if not self._rec_metrics:
            self._sample_rec_metrics()
        return self._rec_metrics.get(anchor.key, (0, 0.0))

    def refresh_recording_status(self):
        metrics = self._sample_rec_metrics()
        parts = []
        for anchor in self.manager.anchors:
            if not anchor.recording:
                continue
            size, speed = metrics.get(anchor.key, (0, 0.0))
            parts.append("%s %s %s/s" % (
                anchor.name or anchor.room, _fmt_bytes(size), _fmt_bytes(speed)))
        text = "录制：" + (" | ".join(parts) if parts else "无")
        label = getattr(self, "rec_status", None)
        if label is not None:
            label.setText(text)
            label.setToolTip(text)

    def _on_record_state(self, anchor, active):
        # 渲染窗口由弹幕姬中的手动入口打开，录制状态只负责收尾。
        if not active and anchor.key in self.overlays:
            self.overlays[anchor.key].set_active(False)
            self.overlays[anchor.key].hide()

    def _on_danmaku(self, key, name, text, message):
        overlay = self.overlays.get(key)
        if overlay:
            overlay.add_message(name, text, message)

    def _selected(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        return [self.model.anchors[r] for r in rows
                if 0 <= r < len(self.model.anchors)]

    def _checked(self):
        return [a for a in self.manager.anchors if a.selected]

    def _check_all(self, value):
        for a in self.manager.anchors:
            a.selected = value
        self.model.refresh_all()

    # ---------- 表格交互 ----------
    def _on_double(self, index):
        key = COLUMNS[index.column()][0]
        if key == "monitoring":
            self._toggle_field("monitoring")
        elif key == "want_record":
            self._toggle_field("_want_record")
        elif key == "selected":
            return
        else:
            self.on_anchor_settings()

    def _toggle_field(self, field):
        items = self._selected() or self._checked()
        if not items:
            self.win.toast("请先选择主播", "warning")
            return
        new = not all(bool(getattr(a, field, False)) for a in items)
        for a in items:
            if field == "monitoring":
                if self.manager.set_monitoring(a, new) is not True:
                    self.win.toast("录制状态尚未确认，监控设置未更改", "warning")
                    continue
            else:
                setattr(a, field, new)
            if field == "_want_record" and new:
                self.manager.request_start(a)
            if field == "_want_record" and not new:
                self.manager.stop_record(a, reason="退出录制")
        self.model.refresh_volatile()
        self.save()

    # ---------- 右键菜单（对应参考项目原版全项） ----------
    def _on_menu(self, pos):
        idx = self.table.indexAt(pos)
        if idx.isValid():
            self.table.selectRow(idx.row())
        self._build_context_menu().exec(self.table.viewport().mapToGlobal(pos))

    def _build_context_menu(self):
        """构造右键菜单（独立出来便于测试/复用）。"""
        has = bool(self._selected())
        menu = QMenu(self)
        ad = menu.addAction

        ad(self._act("当前主播_立即检测开播", self.on_check_selected))
        ad(self._act("当前主播_已录时间归零重新录制",
                     lambda: self.on_reset_elapsed(True)))
        menu.addSeparator()
        ad(self._act("当前主播_独立设置功能", self.on_anchor_settings))
        ad(self._act("当前主播_修改备注信息", self.on_edit_remark))
        if self.platform == "custom":
            ad(self._act("当前主播_辅助窗口抓流", self.on_helper_capture))
            selected = self._selected()
            if len(selected) == 1 and _sctv_4k_source(selected[0]):
                ad(self._act("当前主播_抓取四川卫视4K频道",
                             self.on_helper_capture_4k))
        menu.addSeparator()
        ad(self._act("当前主播_复制直播源", self.on_copy_stream))
        ad(self._act("当前主播_复制直播网址", self.on_copy_url))
        ad(self._act("当前主播_复制主播整体数据", self.on_copy_data))
        menu.addSeparator()
        ad(self._act("当前主播_删除当前选择", self.on_delete))
        for a in menu.actions():
            if a.isSeparator():
                continue
            a.setEnabled(has)
        return menu

    def _act(self, text, slot):
        a = QAction(text, self)
        a.triggered.connect(lambda _c=False: slot())
        return a

    # ---------- 批量修改菜单（对应原版 MS_BatchModify） ----------
    def _on_batch_menu(self):
        self._build_batch_menu().exec(
            self.btn_batch.mapToGlobal(self.btn_batch.rect().bottomLeft()))

    def _build_batch_menu(self):
        menu = QMenu(self)
        ad = menu.addAction
        ad(self._act("列表勾选_加入监控", lambda: self._set_flag("monitoring", True)))
        ad(self._act("列表勾选_退出监控", lambda: self._set_flag("monitoring", False)))
        ad(self._act("列表勾选_加入录制", lambda: self._set_flag("_want_record", True)))
        ad(self._act("列表勾选_退出录制", lambda: self._set_flag("_want_record", False)))
        menu.addSeparator()
        ad(self._act("列表勾选_修改录制多少分钟停止录制",
                     lambda: self._set_stop_minutes(None)))
        quick = menu.addMenu("列表勾选_修改录制多少分钟停止录制快捷值")
        for mins in (0, 5, 10, 30, 60, 120, 180):
            label = "不限制" if mins == 0 else "%d 分钟" % mins
            quick.addAction(self._act(label, lambda _c=False, m=mins: self._set_stop_minutes(m)))
        ad(self._act("列表勾选_分段录制每段几分钟设置", self.on_batch_segment))
        ad(self._act("列表勾选_录制清晰度与优先顺序", self.on_batch_quality))
        ad(self._act("列表勾选_录制视频(有视频有声)", lambda: self.on_set_content(0)))
        ad(self._act("列表勾选_录制音频(无视频有声)", lambda: self.on_set_content(1)))
        menu.addSeparator()
        ad(self._act("列表勾选_已录时间归零", lambda: self.on_reset_elapsed(False)))
        ad(self._act("列表勾选_已录时间归零重新录制", lambda: self.on_reset_elapsed(True)))
        ad(self._act("列表勾选_修改备注", self.on_edit_remark))
        menu.addSeparator()
        ad(self._act("列表勾选_提醒与记录设置", self.on_remind_setting))
        ad(self._act("列表勾选_删除主播(不删除录制数据)", self.on_delete))
        return menu

    def _targets(self, batch=False):
        got = self._checked() if batch else self._selected()
        if not got:
            self.win.toast("请先勾选/选择主播", "warning")
        return got

    def _set_flag(self, field, value):
        items = self._selected() or self._checked()
        if not items:
            return
        for a in items:
            if field == "monitoring":
                if self.manager.set_monitoring(a, value) is not True:
                    self.win.toast("录制状态尚未确认，监控设置未更改", "warning")
                    continue
            else:
                setattr(a, field, value)
            if field == "_want_record" and value:
                self.manager.request_start(a)
            if field == "_want_record" and not value:
                self.manager.stop_record(a, reason="退出录制")
        self.model.refresh_volatile()
        self.save()

    def _set_stop_minutes(self, minutes):
        items = self._selected() or self._checked()
        if not items:
            return
        if minutes is None:
            minutes, ok = QInputDialog.getInt(
                self, "修改录制多少分钟停止录制",
                "录制多少分钟后自动停止（0=不限制）：",
                int(items[0].stop_minutes or 0), 0, 1440, 5)
            if not ok:
                return
        for a in items:
            a.stop_minutes = int(minutes)
        self.model.refresh_volatile()
        self.save()
        self._log("已设置 %d 个主播：录满 %s 停止"
                  % (len(items), "%d 分钟" % minutes if minutes else "不限制"), "ok")

    def on_set_content(self, content):
        items = self._selected() or self._checked()
        if not items:
            return
        for a in items:
            a.content = int(content)
        self.model.refresh_volatile()
        self.save()
        self._log("已设置 %d 个主播录制内容为 %s"
                  % (len(items), "音频" if content else "视频"), "ok")

    def on_batch_segment(self):
        items = self._targets(True)
        if not items:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("分段录制设置（%d 个主播）" % len(items))
        lay = QVBoxLayout(dlg)
        cb = QCheckBox("启用分段录制")
        cb.setChecked(bool(items[0].segment))
        lay.addWidget(cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("每段"))
        sp_min = QSpinBox()
        sp_min.setRange(1, 720)
        sp_min.setSuffix(" 分钟")
        sp_min.setValue(int(items[0].segment_minutes or 30))
        row.addWidget(sp_min)
        sp_mb = QSpinBox()
        sp_mb.setRange(0, 65536)
        sp_mb.setSuffix(" MB（0=按时间）")
        sp_mb.setValue(int(items[0].segment_mb or 0))
        row.addWidget(sp_mb)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for a in items:
            a.segment = cb.isChecked()
            a.segment_minutes = sp_min.value()
            a.segment_mb = sp_mb.value()
        self.model.refresh_volatile()
        self.save()
        self._log("已设置 %d 个主播分段录制" % len(items), "ok")

    def on_batch_quality(self):
        items = self._targets(True)
        if not items:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("录制清晰度（%d 个主播）" % len(items))
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("录制清晰度（取不到时回退到最高可用）："))
        cb = QComboBox()
        for label, key in QUALITY_PRESETS[self.platform]:
            cb.addItem(label, key)
        i = cb.findData(items[0].quality or "")
        if i >= 0:
            cb.setCurrentIndex(i)
        lay.addWidget(cb)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for a in items:
            a.quality = str(cb.currentData() or "")
            a.quality_label = cb.currentText() if cb.currentData() else ""
        self.model.refresh_volatile()
        self.save()
        self._log("已设置 %d 个主播清晰度：%s" % (len(items), cb.currentText()), "ok")

    def on_remind_setting(self):
        items = self._targets(True)
        if not items:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("提醒与记录设置（%d 个主播）" % len(items))
        lay = QVBoxLayout(dlg)
        fields = [("notify_live", "开播提醒"), ("notify_offline", "关播提醒"),
                  ("notify_rec_start", "开始录制提醒"),
                  ("notify_rec_stop", "停止录制提醒"),
                  ("notify_online", "在线人数提醒")]
        boxes = []
        for attr, label in fields:
            cb = QCheckBox(label)
            cb.setChecked(bool(getattr(items[0], attr, False)))
            lay.addWidget(cb)
            boxes.append((attr, cb))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for attr, cb in boxes:
            for a in items:
                setattr(a, attr, cb.isChecked())
        self.model.refresh_volatile()
        self.save()
        self._log("已设置 %d 个主播的提醒开关" % len(items), "ok")

    # ---------- 动作 ----------
    def on_add(self):
        dlg = AddAnchorDialog(self, self.platform, self.manager)
        a = dlg.exec_get()
        if not a:
            return
        if any(x.room == a.room for x in self.manager.anchors):
            self.win.toast("该房间已在列表中", "info")
            return
        self.manager.anchors.append(a)
        self.model.refresh_all()
        self.save()
        self._log("已添加：%s（%s）" % (a.name or a.room, a.room), "ok")

    def on_batch(self):
        prompt = ("每行一个直播源链接或网页地址：" if self.platform == "custom"
                  else "每行一个房间号或直播间链接：")
        text, ok = QInputDialog.getMultiLineText(
            self, "批量导入", prompt, "")
        if not ok or not text.strip():
            return
        added = 0
        for line in text.splitlines():
            room = _parse_room(self.platform, line)
            if not room or any(x.room == room for x in self.manager.anchors):
                continue
            name = ""
            if self.platform == "custom":
                from urllib.parse import urlsplit
                name = (urlsplit(room).hostname or "自定义源").lower()
            a = LR.Anchor(platform=self.platform, room=room, name=name, monitoring=True)
            a._want_record = False
            self.manager.anchors.append(a)
            added += 1
        self.model.refresh_all()
        self.save()
        self._log("批量导入：新增 %d 个房间" % added, "ok")

    def on_toggle_monitor(self):
        self.win.toggle_monitor(self.platform)

    def on_stop_all(self):
        n = self.manager.active_count()
        if not n:
            self.manager.stop_all()
            self.model.refresh_volatile()
            self.win.toast("当前没有正在录制的任务", "info")
            return
        if QMessageBox.question(
                self, "确认", "停止全部 %d 个录制任务？" % n,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        # ffmpeg/下载线程的收尾等待放到后台，避免停止按钮把界面卡死。
        self._log("正在停止 %d 个录制任务…" % n, "info")
        self._run_bg(lambda: self.manager.stop_all())
        self.model.refresh_volatile()

    def on_clear_states(self):
        """清空本平台运行状态；正在录制时先停止并打包（主播与设置保留）。"""
        m = self.manager
        recording = [a for a in m.anchors if a.recording]
        if m.running or recording:
            first = ("将先停止 %d 个录制任务，等文件写完并完成分段合并打包；"
                     % len(recording)) if recording else "将先停止监控；"
            if QMessageBox.question(
                    self, "清除状态",
                    first + "\n随后清空本页的直播状态、监控时间、已录时间、"
                    "在线人数、勾选与运行日志。\n"
                    "主播列表、备注、录制质量/内容/分段等设置都会保留。\n\n确定继续？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return
            outputs = [m.output_of(a) for a in recording]
            outputs = [p for p in outputs if p]
            m.stop_monitor()
            stopped = True
            for anchor in recording:
                try:
                    if m.stop_record(anchor, reason="清除状态") is not True:
                        stopped = False
                except Exception:
                    stopped = False
            self.model.refresh_all()
            if not stopped or m.has_stop_failures():
                self.win.toast("录制收尾未确认，未清除状态或打包", "warning")
                return
            if outputs:
                self._package_after_clear(outputs)
        if m.reset_states() is not True:
            self.win.toast("录制收尾未确认，未清除状态", "warning")
            return
        self.log.clear()
        self._log("状态已清除：%d 个主播与全部设置保留，监控/录制均未启动"
                  % len(m.anchors), "ok")
        self.model.refresh_all()
        self._on_changed()
        self.win.toast("已清除本页运行状态（主播与设置保留）", "success")

    def _package_after_clear(self, outputs):
        """清除状态前给正在录制的文件收尾：分段合并 + 封装 mp4，带进度。"""
        from toolbox import live_shutdown

        dlg = QProgressDialog("正在停止录制并打包…", "", 0, max(1, len(outputs)), self)
        dlg.setWindowTitle("清除状态 · 收尾打包")
        dlg.setCancelButton(None)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.show()
        QApplication.processEvents()

        def progress(done, count, text):
            dlg.setMaximum(max(1, count))
            dlg.setValue(max(0, done - 1))
            dlg.setLabelText(text)
            QApplication.processEvents()

        results = live_shutdown.package_many(outputs, progress=progress)
        dlg.setValue(dlg.maximum())
        dlg.close()
        failed = [item for item in results if not item.get("ok")]
        if failed:
            detail = "\n".join(
                f"{os.path.basename(item.get('source', ''))}：{item.get('message', '')}"
                for item in failed[:4])
            QMessageBox.warning(self, "打包未全部完成",
                                f"以下文件没打包成功，原始录制文件已保留：\n{detail}")
        elif results:
            self.win.toast(f"已停止录制并打包 {len(results)} 个文件", "info")

    def on_check_now(self):
        items = [a for a in self.manager.anchors if a.monitoring] or list(self.manager.anchors)
        if not items:
            self.win.toast("请先添加主播", "info")
            return
        self.on_check_selected(items)

    def on_check_selected(self, items=None):
        items = items or self._selected()
        if not items:
            self.win.toast("请先选择主播", "warning")
            return
        self._log("开始检测 %d 个主播…" % len(items), "info")

        requests = [(a, self.manager.record_intent(a)) for a in items]

        def work():
            for a, intent in requests:
                if intent is None:
                    continue
                try:
                    self.manager.check_one(a, intent=intent)
                except Exception as e:  # noqa: BLE001
                    self.bridge.logged.emit("error", "「%s」检测异常：%s"
                                            % (a.name or a.room, e))
            self.bridge.logged.emit("ok", "检测完成")

        self._run_bg(work)


    def _on_preview_event(self, token, level, text):
        if self.preview.is_current(token):
            self._log(text, level)



    def on_reset_elapsed(self, restart=True):
        items = self._selected() or self._checked()
        if not items:
            self.win.toast("请先选择主播", "warning")
            return
        for a in items:
            was = a.recording
            stopped = self.manager.stop_record(a, reason="已录时间归零", keep_intent=True)
            if was and stopped is not True:
                self.win.toast("录制收尾未确认，未归零或重启", "warning")
                continue
            a.elapsed = 0
            if was and restart and a.live:
                intent = self.manager.request_start(a)
                if intent is not None:
                    self._run_bg(lambda a=a, intent=intent: self.manager.start_record(a, intent=intent))
        self.model.refresh_volatile()
        self.save()
        self._log("已录时间归零（%d 个）" % len(items), "ok")


    def on_edit_remark(self):
        items = self._selected() or self._checked()
        if not items:
            return
        text, ok = QInputDialog.getText(
            self, "修改备注信息",
            "为 %d 个主播设置备注：" % len(items) if len(items) > 1
            else "「%s」的备注：" % (items[0].name or items[0].room),
            text=items[0].remark or "")
        if not ok:
            return
        for a in items:
            a.remark = text
        self.model.refresh_volatile()
        self.save()

    def on_copy_url(self):
        items = self._selected()
        if not items:
            return
        QApplication.clipboard().setText("\n".join(a.live_url for a in items))
        self._log("已复制 %d 条直播间地址" % len(items), "ok")

    def on_copy_stream(self):
        items = self._selected()
        if not items:
            return
        a = items[0]

        def work():
            info = LR.fetch_info(a.platform, a.room, a.quality, getattr(a, "referer", ""))
            url = info.get("stream") or ""
            if url:
                QApplication.clipboard().setText(url)
                if a.platform == "custom":
                    from urllib.parse import urlsplit
                    host = (urlsplit(url).hostname or "自定义源").lower()
                    self.bridge.logged.emit("ok", "已复制直播源（%s）" % host)
                else:
                    self.bridge.logged.emit("ok", "已复制直播源：%s" % url[:80])
            else:
                self.bridge.logged.emit("warn", "未取到直播源（未开播或被限制）")

        self._run_bg(work)

    def _on_helper_requested(self, anchor, error):
        """监控/检测发现自定义源需要登录或防盗链时，自动打开辅助窗口一次。"""
        if self.win.shutdown_pending or self.win.shutdown_complete:
            return
        if self.platform != "custom" or anchor is None or self._helper_active:
            return
        if not any(item is anchor for item in self.manager.anchors):
            return
        source = _helper_source_url(anchor)
        if not source or _is_media_url(source):
            return
        if getattr(anchor, "_helper_auto_tried", "") == source:
            return
        anchor._helper_auto_tried = source
        self._helper_active = True
        try:
            name = anchor.name or source
            self._log("「%s」检测到需要登录或防盗链验证，正在打开辅助窗口…" % name, "info")
            result, error = _run_capture_helper(self, source)
            if error:
                self._log("「%s」辅助窗口抓流未完成：%s；可右键「当前主播_辅助窗口抓流」重试"
                          % (name, error), "warn")
                return
            self._apply_helper_result(anchor, source, result)
        finally:
            self._helper_active = False

    def _apply_helper_result(self, anchor, source, result):
        """把辅助窗口抓到的直播流地址与 Referer 写回主播并立即重新检测。"""
        url = str((result or {}).get("url") or "")
        if not url:
            self._log("辅助窗口未捕获到直播流地址", "warn")
            return False
        if anchor.recording:
            # 切换直播源必须先结束旧任务，避免两个码流同时写文件或续写到旧文件。
            self._log("切换直播源前停止当前录制…", "info")
            if self.manager.stop_record(
                    anchor, reason="切换直播源", keep_intent=True) is not True:
                self._log("当前录制收尾未确认，已取消切换直播源", "warn")
                return False
            self.model.refresh_all()
        old_room = str(anchor.room or "").strip()
        if old_room and not _is_media_url(old_room):
            anchor.page_url = old_room
        elif source and not _is_media_url(source):
            anchor.page_url = source
        anchor.room = url
        anchor.referer = str((result or {}).get("referer") or "")
        anchor.error = ""
        anchor._helper_auto_tried = source
        self.save()
        self.model.refresh_all()
        from urllib.parse import urlsplit
        host = (urlsplit(url).hostname or "自定义源").lower()
        self._log("已抓取直播流（%s），正在重新检测…" % host, "ok")
        self.on_check_selected([anchor])
        resume = bool(getattr(anchor, "_helper_resume_record", False))
        anchor._helper_resume_record = False
        if resume and not anchor.monitoring:
            # 手动开始录制触发的辅助抓流：抓完直接继续开录，不用再点一次。
            intent = self.manager.request_start(anchor)
            if intent is not None:
                self._run_bg(lambda a=anchor, i=intent: self.manager.start_record(a, intent=i))
        return True

    def on_helper_capture(self):
        items = self._selected()
        if len(items) != 1 or items[0].platform != "custom":
            self.win.toast("请只选择一个自定义直播源主播", "warning")
            return
        a = items[0]
        source = _helper_source_url(a)
        if not source:
            self.win.toast("该主播没有可打开的页面地址", "warning")
            return
        a._helper_auto_tried = source
        result, error = _run_capture_helper(self, source)
        if error:
            self._log("辅助窗口抓流失败：%s" % error, "warn")
            return
        self._apply_helper_result(a, source, result)

    def on_helper_capture_4k(self):
        """四川卫视普通频道 → 同频道 4K 超高清 SDR 源。"""
        items = self._selected()
        if len(items) != 1 or items[0].platform != "custom":
            self.win.toast("请只选择一个自定义直播源主播", "warning")
            return
        a = items[0]
        source = _sctv_4k_source(a)
        if not source:
            self.win.toast("该主播没有可用的四川卫视4K频道页", "warning")
            return
        a._helper_auto_tried = source
        self._log("正在打开四川卫视「4K超高清SDR」频道（源站实际1080p50高码率，不是真4K），请登录并点击播放…", "info")
        result, error = _run_capture_helper(self, source)
        if error:
            self._log("四川卫视4K频道抓流失败：%s" % error, "warn")
            return
        self._apply_helper_result(a, source, result)

    def on_copy_data(self):
        items = self._selected()
        if not items:
            return
        lines = []
        for a in items:
            lines.append("\t".join(str(x) for x in [
                a.name, "已开播" if a.live else "等待开播", a.online, a.room,
                a.quality_label or a.quality, a.rec_state, a.title, a.live_url]))
        QApplication.clipboard().setText("\n".join(lines))
        self._log("已复制 %d 个主播的数据" % len(items), "ok")

    def on_delete(self):
        items = self._selected() or self._checked()
        if not items:
            return
        if QMessageBox.question(
                self, "确认", "删除选中的 %d 个主播？\n（录制文件不会被删除）" % len(items),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return
        removed = 0
        for a in items:
            if self.manager.remove_anchor(a) is not True:
                self.win.toast("录制收尾未确认，主播已保留", "warning")
                continue
            removed += 1
            overlay = self.overlays.pop(a.key, None)
            if overlay is not None:
                overlay.set_active(False)
                overlay.close()
                overlay.deleteLater()
        self.model.refresh_all()
        self.save()
        self._log("已删除 %d 个主播" % removed, "warn")

    def on_open_output_dir(self):
        try:
            _open_dir(self.manager.out_dir())
        except OSError as exc:
            self._log(str(exc), "warn")



    def on_settings(self):
        dlg = RecordSettingsDialog(self, self.manager)
        if dlg.exec_get():
            self.model.refresh_all()
            self.save()
            self._log("录制设置已保存", "ok")

    def on_push_settings(self):
        dlg = PushSettingsDialog(self, self.manager)
        if dlg.exec_get():
            self.save()
            self._log("推送设置已保存", "ok")

    def on_repair_flv(self):
        dialog = getattr(self, "_repair_dialog", None)
        if dialog is None:
            dialog = RecordingRepairDialog(self, self.manager)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.destroyed.connect(lambda: setattr(self, "_repair_dialog", None))
            self._repair_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def on_timecode(self):
        TimecodeDialog(self).exec()

    def on_anchor_settings(self):
        items = self._selected()
        if not items:
            self.win.toast("请先选择主播", "warning")
            return
        dlg = AnchorSettingsDialog(self, items[0], self.manager)
        if dlg.exec_get():
            self.model.refresh_volatile()
            self.save()
            self._log("「%s」独立设置已保存" % (items[0].name or items[0].room), "ok")

    # ---------- 线程 ----------
    def _run_bg(self, work):
        import threading
        threading.Thread(target=work, daemon=True).start()

    # ---------- 保存 ----------
    def to_state(self):
        d = self.manager.to_dict()
        for a, src in zip(d["anchors"], self.manager.anchors):
            a["want_record"] = bool(getattr(src, "_want_record", False))
        return d

    def save(self):
        self.win.save_state()


# ==================== 对话框 ====================

def _show_capture_toast(parent, text):
    """在宿主窗口右下角提示抓流状态。"""
    candidates = [parent]
    win = getattr(parent, "win", None)
    if win is not None:
        candidates.append(win)
    try:
        par = parent.parent()
    except Exception:  # noqa: BLE001
        par = None
    if par is not None:
        candidates.extend([par, getattr(par, "win", None)])
    for target in candidates:
        if target is None:
            continue
        fn = getattr(target, "toast", None)
        if callable(fn):
            try:
                fn(text, "info")
                return
            except Exception:  # noqa: BLE001
                continue


def _run_capture_helper(parent, url):
    """打开可见辅助窗口；捕获到流或用户关闭窗口后返回 (result, error)。"""
    import threading
    from toolbox import custom_capture
    cancel = threading.Event()
    box = {}
    shown = False

    def notify_capture():
        nonlocal shown
        if shown:
            return
        shown = True
        _show_capture_toast(parent, "正在抓流…")

    def work():
        try:
            box["result"] = custom_capture.capture_stream(
                url, cancel=cancel,
                on_status=lambda value: box.__setitem__("status", value))
        except Exception as exc:  # noqa: BLE001 - 固定错误文案返回界面
            box["error"] = str(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    dlg = QProgressDialog(
        "辅助窗口已打开：请登录并点击播放，捕获到直播流后会自动关闭并开始抓流…",
        "取消", 0, 0, parent)
    dlg.setWindowTitle("辅助窗口抓流")
    dlg.setWindowModality(Qt.WindowModality.WindowModal)
    dlg.setMinimumDuration(0)
    dlg.setCancelButtonText("取消")
    dlg.show()
    while thread.is_alive():
        QApplication.processEvents()
        if box.get("status") == "closing" and not shown:
            dlg.setLabelText("已捕获直播流，正在抓流…")
            notify_capture()
        if dlg.wasCanceled():
            cancel.set()
            break
        time.sleep(0.05)
    thread.join(timeout=15)
    dlg.close()
    dlg.deleteLater()
    if cancel.is_set():
        return None, "已取消辅助窗口抓流"
    if box.get("error"):
        return None, str(box["error"])
    result = box.get("result")
    if not result or not result.get("url"):
        return None, "未捕获到直播流地址"
    notify_capture()
    return result, ""


class AddAnchorDialog(QDialog):
    """添加主播：输入 → （可选）识别 → 确认。不识别也能直接添加。"""

    resolved = Signal(object)

    def __init__(self, parent, platform, manager):
        super().__init__(parent)
        self.platform = platform
        self.manager = manager
        self.anchor = None
        self._captured_url = ""
        self._captured_referer = ""
        self._captured_page = ""
        self._auto_helper_room = ""
        self.resolved.connect(self._after, Qt.ConnectionType.QueuedConnection)
        self.setWindowTitle("添加主播 · " + LR.PLATFORMS[platform]["name"])
        self.setMinimumWidth(640)

        lay = QVBoxLayout(self)
        source_panel = QFrame()
        source_panel.setProperty("variant", "card")
        source_layout = QVBoxLayout(source_panel)
        source_layout.setContentsMargins(12, 12, 12, 12)
        source_layout.setSpacing(8)
        source_layout.addWidget(QLabel("直播源链接或网页地址：" if platform == "custom"
                                      else "房间号或直播间链接："))
        row = QHBoxLayout()
        self.edit = QLineEdit()
        if platform == "bili":
            hint = "如 544820 / https://live.bilibili.com/544820"
        elif platform == "douyin":
            hint = ("11~13 位直播间号 / 19 位房间 ID / 直播间链接"
                    "（如 582775732015、7710257134692633395、https://live.douyin.com/582775732015）")
        else:
            from toolbox import live_stream
            hint = live_stream.room_hint(platform)
        self.edit.setPlaceholderText(hint)
        self.edit.returnPressed.connect(self._resolve)
        row.addWidget(self.edit, 1)
        self.btn_pick = QPushButton("已存账号")
        self.btn_pick.setToolTip("从信息获取 / 直播录制列表 / 房间缓存里选")
        self.btn_pick.clicked.connect(self._pick_saved)
        row.addWidget(self.btn_pick)
        self.btn_ok = QPushButton("识别")
        self.btn_ok.clicked.connect(self._resolve)
        row.addWidget(self.btn_ok)
        self.btn_helper = None
        if platform == "custom":
            self.btn_helper = QPushButton("辅助窗口抓流")
            self.btn_helper.setToolTip("打开辅助浏览器窗口，登录/播放后关闭窗口自动抓取直播流")
            self.btn_helper.clicked.connect(self._open_helper)
            row.addWidget(self.btn_helper)
        source_layout.addLayout(row)
        self.ed_name = None
        if platform == "custom":
            source_layout.addWidget(QLabel("名称（可选，用于文件名和列表显示）："))
            self.ed_name = QLineEdit()
            self.ed_name.setPlaceholderText("如 四川卫视（留空取域名）")
            source_layout.addWidget(self.ed_name)
        lay.addWidget(source_panel)

        info_panel = QFrame()
        info_panel.setProperty("variant", "subtle")
        info_layout = QVBoxLayout(info_panel)
        info_layout.setContentsMargins(10, 10, 10, 10)
        self.info = QPlainTextEdit()
        self.info.setReadOnly(True)
        self.info.setMinimumHeight(140)
        self.info.setPlainText("点「识别」补全主播名称/直播状态（不识别也能直接添加，"
                               "清晰度可在下方手动选）")
        info_layout.addWidget(self.info)
        lay.addWidget(info_panel)

        box = QGroupBox("添加后默认")
        bl = QVBoxLayout(box)
        r1 = QHBoxLayout()
        self.ck_mon = QCheckBox("加入监控（检测开播）")
        self.ck_mon.setChecked(True)
        self.ck_rec = QCheckBox("加入录制（开播即录）")
        r1.addWidget(self.ck_mon)
        r1.addWidget(self.ck_rec)
        r1.addStretch(1)
        bl.addLayout(r1)
        r2 = QHBoxLayout()
        r2.addWidget(QLabel("录制质量"))
        self.cb_q = QComboBox()
        for label, key in QUALITY_PRESETS[platform]:
            self.cb_q.addItem(label, key)
        r2.addWidget(self.cb_q)
        r2.addWidget(QLabel("录满"))
        self.sp_stop = QSpinBox()
        self.sp_stop.setRange(0, 1440)
        self.sp_stop.setSuffix(" 分钟（0=不限）")
        r2.addWidget(self.sp_stop)
        r2.addStretch(1)
        bl.addLayout(r2)
        lay.addWidget(box)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("添加")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns)
        lay.addWidget(footer)

    def _pick_saved(self):
        """从本机已存账号里选一个直播间（同平台的直接填，跨平台的提示切换）。"""
        try:
            from gui_qt.room_picker import RoomPickerDialog
        except Exception as e:  # noqa: BLE001
            self.info.setPlainText("账号选择器加载失败：%s" % e)
            return
        e = RoomPickerDialog(self, platform=self.platform).exec_get()
        if not e:
            return
        if e.platform != self.platform:
            other = LR.PLATFORMS.get(e.platform, {}).get("name") or e.platform
            here = LR.PLATFORMS.get(self.platform, {}).get("name") or self.platform
            self.info.setPlainText("该账号属于%s，请切到%s面板添加" % (other, here))
            return
        self.edit.setText(e.room)
        self._resolve()

    def _resolve(self):
        room = _parse_room(self.platform, self.edit.text())
        if not room:
            if self.platform == "custom":
                self.info.setPlainText("无法识别直播源链接：请输入 http/https 网页地址或 HLS/FLV/TS 直链")
            else:
                self.info.setPlainText("无法识别房间号：请粘贴直播间链接或直接填数字房间号")
            return
        self.edit.setText(room)
        self.btn_ok.setEnabled(False)
        self.info.setPlainText("识别中…")
        referer = (self._captured_referer
                   if self.platform == "custom" and room == self._captured_url else "")

        def work():
            info = LR.fetch_info(self.platform, room, referer=referer)
            self.resolved.emit((room, info))

        import threading
        threading.Thread(target=work, daemon=True).start()

    def _after(self, payload):
        room, info = payload
        self.btn_ok.setEnabled(True)
        self.cb_q.blockSignals(True)
        cur = self.cb_q.currentData()
        self.cb_q.clear()
        for label, key in QUALITY_PRESETS[self.platform]:
            self.cb_q.addItem(label, key)
        for label, key in (info.get("qualities") or {}).items():
            if self.cb_q.findData(str(key)) < 0:
                self.cb_q.addItem(str(label), str(key))
        i = self.cb_q.findData(cur)
        if i >= 0:
            self.cb_q.setCurrentIndex(i)
        self.cb_q.blockSignals(False)
        if self.platform == "custom" and self.ed_name is not None and not self.ed_name.text().strip():
            self.ed_name.setText(str(info.get("name") or ""))
        self.info.setPlainText(
            "识别成功：\n"
            f"  {'地址' if self.platform == 'custom' else '房间号'}：{room}\n"
            f"  主播：{info.get('name') or '-'}\n"
            f"  状态：{'直播中' if info.get('live') else '未开播'}"
            f"{'　在线 ' + str(info.get('online')) if info.get('online') else ''}\n"
            f"  标题：{info.get('title') or '-'}\n"
            f"  可用清晰度：{' / '.join((info.get('qualities') or {}).keys()) or '未知'}\n"
            f"  取流：{'已获取' if info.get('stream') else (info.get('error') or '未开播')}")
        err = str(info.get("error") or "")
        if (self.platform == "custom" and not info.get("stream") and info.get("status") is None
                and room != self._captured_url and self._auto_helper_room != room
                and any(k in err for k in ("网页", "登录", "403", "拒绝访问"))):
            self._auto_helper_room = room
            QTimer.singleShot(0, self._open_helper)

    def _open_helper(self):
        if self.platform != "custom":
            return
        room = _parse_room("custom", self.edit.text())
        if not room:
            self.info.setPlainText("请先粘贴要打开的页面或直播源地址（http/https 公网地址）")
            return
        self.btn_ok.setEnabled(False)
        if self.btn_helper is not None:
            self.btn_helper.setEnabled(False)
        self.info.setPlainText("辅助窗口已打开：请登录并点击播放，完成后关闭辅助窗口即可开始抓流…")
        result, error = _run_capture_helper(self, room)
        self.btn_ok.setEnabled(True)
        if self.btn_helper is not None:
            self.btn_helper.setEnabled(True)
        if error:
            self.info.setPlainText("辅助窗口抓流失败：%s" % error)
            return
        url = str(result.get("url") or "")
        self.edit.setText(url)
        self._captured_url = url
        self._captured_referer = str(result.get("referer") or "")
        self._captured_page = room if not _is_media_url(room) else ""
        self.info.setPlainText("已抓取到直播流地址，正在识别…")
        self._resolve()

    def _ok(self):
        room = _parse_room(self.platform, self.edit.text())
        if not room:
            self.info.setPlainText("请先填写直播源链接或网页地址" if self.platform == "custom"
                                   else "请先填写房间号/链接")
            return
        name = ""
        if self.platform == "custom":
            from urllib.parse import urlsplit
            name = (self.ed_name.text().strip() if self.ed_name is not None else "")
            if not name:
                name = (urlsplit(room).hostname or "自定义源").lower()
        if self.anchor is None or self.anchor.room != room:
            self.anchor = LR.Anchor(platform=self.platform, room=room, name=name)
        elif self.platform == "custom" and name:
            self.anchor.name = name
        if self.platform == "custom":
            captured = room == self._captured_url
            self.anchor.referer = self._captured_referer if captured else ""
            self.anchor.page_url = self._captured_page if captured else ""
        self.anchor.monitoring = self.ck_mon.isChecked()
        self.anchor._want_record = self.ck_rec.isChecked()
        self.anchor.quality = str(self.cb_q.currentData() or "")
        self.anchor.quality_label = self.cb_q.currentText() if self.cb_q.currentData() else ""
        self.anchor.stop_minutes = self.sp_stop.value()
        self.accept()

    def exec_get(self):
        return self.anchor if self.exec() == QDialog.DialogCode.Accepted else None


class RecordSettingsDialog(QDialog):
    """录制设置（江湖「录制设置」+ 录播姬 CuttingMode / TimingStreamRetry / 弹幕录制）。"""

    def __init__(self, parent, manager):
        super().__init__(parent)
        self.manager = manager
        s = manager.settings
        self.setWindowTitle("录制设置")
        self.setMinimumWidth(640)
        lay = QVBoxLayout(self)

        g1 = QGroupBox("录制")
        f1 = QFormLayout(g1)
        self.cb_fmt = QComboBox()
        self.cb_fmt.addItems(list(LR.OUTPUT_FORMATS))
        self.cb_fmt.setCurrentText(s.get("output_format") or LR.OUTPUT_FORMAT_AUTO)
        self.cb_fmt.setToolTip(
            "自动：抖音/快手等写 TS（断流拼接不花屏），B站写 FLV；"
            "新增 HLS 平台需 ffmpeg 转封装")
        f1.addRow("输出格式", self.cb_fmt)

        self.cb_mode = QComboBox()
        self.cb_mode.addItems(["下载流", "录制流"])
        self.cb_mode.setCurrentText(s.get("mode") or "下载流")
        self.cb_mode.setToolTip("下载流：直接下载 FLV，断流自动缝接（B站推荐）；"
                                "录制流：ffmpeg -c copy，兼容 HLS/音频/TS")
        f1.addRow("录制方式", self.cb_mode)

        seg = QWidget()
        sl = QHBoxLayout(seg)
        sl.setContentsMargins(0, 0, 0, 0)
        self.cb_seg = QComboBox()
        self.cb_seg.addItems(["关闭", "按时间", "按大小"])
        self.cb_seg.setCurrentText(s.get("segment_mode") or "关闭")
        sl.addWidget(self.cb_seg)
        self.sp_seg_min = QSpinBox()
        self.sp_seg_min.setRange(1, 720)
        self.sp_seg_min.setSuffix(" 分钟/段")
        self.sp_seg_min.setValue(int(s.get("segment_minutes") or 30))
        sl.addWidget(self.sp_seg_min)
        self.sp_seg_mb = QSpinBox()
        self.sp_seg_mb.setRange(50, 65536)
        self.sp_seg_mb.setSuffix(" MB/段")
        self.sp_seg_mb.setValue(int(s.get("segment_mb") or 1024))
        sl.addWidget(self.sp_seg_mb)
        sl.addStretch(1)
        f1.addRow("自动分段", seg)
        self.cb_seg.currentTextChanged.connect(self._sync_seg)
        self._sync_seg(self.cb_seg.currentText())

        stop = QWidget()
        stl = QHBoxLayout(stop)
        stl.setContentsMargins(0, 0, 0, 0)
        stl.addWidget(QLabel("录满"))
        self.sp_stop = QSpinBox()
        self.sp_stop.setRange(0, 1440)
        self.sp_stop.setValue(int(s.get("stop_minutes") or 0))
        stl.addWidget(self.sp_stop)
        stl.addWidget(QLabel("分钟后自动停止（0 = 不限）"))
        stl.addStretch(1)
        f1.addRow("", stop)
        lay.addWidget(g1)

        g2 = QGroupBox("目录与重连")
        f2 = QFormLayout(g2)
        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        self.ed_dir = QLineEdit(s.get("outdir") or "")
        if not self.ed_dir.text():
            try:
                self.ed_dir.setPlaceholderText(manager.out_dir(create=False))
            except OSError as exc:
                self.ed_dir.setPlaceholderText(str(exc))
        rl.addWidget(self.ed_dir, 1)
        b1 = QPushButton("选择…")
        b1.clicked.connect(self._pick_dir)
        rl.addWidget(b1)
        b2 = QPushButton("打开")
        b2.clicked.connect(self._show_output_dir)
        rl.addWidget(b2)
        f2.addRow("保存目录", row)
        hint = QLabel("录制文件：<保存目录>/<主播名>/<YYYYMMDD>/<主播名>_<日期时间>.ts（抖音）/ .flv（B站）\n"
                      "同一天的弹幕、封面、时间轴都在该日期文件夹里；关闭日期文件夹时去掉 YYYYMMDD 一层")
        hint.setStyleSheet("color:#888;")
        f2.addRow("", hint)
        self.ck_date = QCheckBox("按日期建 YYYYMMDD 子文件夹（与自动整理一致）")
        self.ck_date.setChecked(bool(s.get("date_folder", True)))
        self.ck_date.setToolTip("开启后保存到 <主播名>/<YYYYMMDD>/；关闭后直接放在主播目录")
        f2.addRow("日期文件夹", self.ck_date)
        self.sp_interval = QSpinBox()
        self.sp_interval.setRange(5, 3600)
        self.sp_interval.setSuffix(" 秒")
        self.sp_interval.setValue(int(s.get("interval") or 30))
        f2.addRow("开播检测间隔", self.sp_interval)
        self.sp_retry = QSpinBox()
        self.sp_retry.setRange(1, 600)
        self.sp_retry.setSuffix(" 秒")
        self.sp_retry.setValue(int(s.get("retry_delay") or 6))
        f2.addRow("断流重连间隔", self.sp_retry)
        self.sp_max_retry = QSpinBox()
        self.sp_max_retry.setRange(0, 999)
        self.sp_max_retry.setSuffix(" 次（0=不限）")
        self.sp_max_retry.setValue(int(s.get("max_retry") or 30))
        f2.addRow("单场重试上限", self.sp_max_retry)
        self.ed_title_filter = QLineEdit(s.get("title_filter") or "")
        self.ed_title_filter.setPlaceholderText("如 广告;录播;回放（正则，多个用 ; 分隔）")
        f2.addRow("标题过滤", self.ed_title_filter)
        lay.addWidget(g2)

        g3 = QGroupBox("附带内容（录播姬特性）")
        gl = QVBoxLayout(g3)
        self.ck_danmaku = QCheckBox("同时录制弹幕（B站 XML / 抖音 JSONL，与视频同名）")
        self.ck_danmaku.setChecked(bool(s.get("save_danmaku")))
        gl.addWidget(self.ck_danmaku)
        self.ck_cover = QCheckBox("保存直播封面（录制开始时存到该主播目录）")
        self.ck_cover.setChecked(bool(s.get("save_cover", True)))
        gl.addWidget(self.ck_cover)
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("在线人数提醒阈值"))
        self.sp_online = QSpinBox()
        self.sp_online.setRange(0, 10_000_000)
        self.sp_online.setSingleStep(1000)
        self.sp_online.setValue(int(s.get("online_threshold") or 0))
        row3.addWidget(self.sp_online)
        row3.addWidget(QLabel("（0=不提醒）"))
        row3.addStretch(1)
        gl.addLayout(row3)
        lay.addWidget(g3)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("保存")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns)
        lay.addWidget(footer)

    def _sync_seg(self, mode):
        self.sp_seg_min.setEnabled(mode == "按时间")
        self.sp_seg_mb.setEnabled(mode == "按大小")

    def _show_output_dir(self):
        try:
            _open_dir(self.ed_dir.text().strip() or self.manager.out_dir())
        except OSError:
            QMessageBox.warning(self, "录制目录", "打开失败，请检查保存目录和权限")

    def _pick_dir(self):
        p = QFileDialog.getExistingDirectory(self, "选择录制保存目录",
                                             self.ed_dir.text().strip())
        if p:
            self.ed_dir.setText(p)

    def _ok(self):
        self.manager.settings.update({
            "mode": self.cb_mode.currentText(),
            "output_format": self.cb_fmt.currentText(),
            "segment_mode": self.cb_seg.currentText(),
            "segment_minutes": self.sp_seg_min.value(),
            "segment_mb": self.sp_seg_mb.value(),
            "stop_minutes": self.sp_stop.value(),
            "outdir": self.ed_dir.text().strip(),
            "date_folder": self.ck_date.isChecked(),
            "interval": self.sp_interval.value(),
            "retry_delay": self.sp_retry.value(),
            "max_retry": self.sp_max_retry.value(),
            "title_filter": self.ed_title_filter.text().strip(),
            "save_danmaku": self.ck_danmaku.isChecked(),
            "save_cover": self.ck_cover.isChecked(),
            "online_threshold": self.sp_online.value(),
        })
        self.accept()

    def exec_get(self):
        return self.exec() == QDialog.DialogCode.Accepted


class AnchorSettingsDialog(QDialog):
    """独立设置：录制内容 / 清晰度 / 分段 / 录满 / 备注 / 提醒（全部可手动填）。"""

    def __init__(self, parent, anchor, manager):
        super().__init__(parent)
        self.anchor = anchor
        self.manager = manager
        self.setWindowTitle("独立设置 · %s（%s）" % (
            anchor.name or anchor.room, anchor.room))
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)

        g1 = QGroupBox("录制")
        f1 = QFormLayout(g1)
        self.cb_content = QComboBox()
        self.cb_content.addItems(["视频（有视频有声）", "音频（无视频有声）"])
        self.cb_content.setCurrentIndex(1 if int(anchor.content or 0) == 1 else 0)
        f1.addRow("录制内容", self.cb_content)

        self.cb_q = QComboBox()
        for label, key in QUALITY_PRESETS[manager.platform]:
            self.cb_q.addItem(label, key)
        if anchor.quality:
            i = self.cb_q.findData(str(anchor.quality))
            if i < 0:
                self.cb_q.addItem(anchor.quality_label or str(anchor.quality),
                                  str(anchor.quality))
                i = self.cb_q.count() - 1
            self.cb_q.setCurrentIndex(i)
        f1.addRow("录制质量", self.cb_q)

        seg = QWidget()
        sl = QHBoxLayout(seg)
        sl.setContentsMargins(0, 0, 0, 0)
        self.ck_seg = QCheckBox("分段录制")
        self.ck_seg.setChecked(anchor.segment)
        sl.addWidget(self.ck_seg)
        self.sp_min = QSpinBox()
        self.sp_min.setRange(1, 720)
        self.sp_min.setSuffix(" 分钟/段")
        self.sp_min.setValue(anchor.segment_minutes or 30)
        sl.addWidget(self.sp_min)
        self.sp_mb = QSpinBox()
        self.sp_mb.setRange(0, 65536)
        self.sp_mb.setSuffix(" MB/段（0=按时间）")
        self.sp_mb.setValue(anchor.segment_mb or 0)
        sl.addWidget(self.sp_mb)
        sl.addStretch(1)
        # 两个数值框始终可编辑；一改数值就自动勾上「分段录制」
        self.sp_min.valueChanged.connect(lambda _v: self.ck_seg.setChecked(True))
        self.sp_mb.valueChanged.connect(
            lambda v: self.ck_seg.setChecked(True) if v else None)
        f1.addRow("分段", seg)

        self.sp_stop = QSpinBox()
        self.sp_stop.setRange(0, 1440)
        self.sp_stop.setSuffix(" 分钟（0=不限）")
        self.sp_stop.setValue(anchor.stop_minutes or 0)
        f1.addRow("录满停止", self.sp_stop)
        lay.addWidget(g1)

        g2 = QGroupBox("提醒（WebHook 推送，按事件）")
        gl = QVBoxLayout(g2)
        self.notify_boxes = {}
        row = None
        for i, (attr, label) in enumerate([
                ("notify_live", "开播提醒"), ("notify_offline", "关播提醒"),
                ("notify_rec_start", "开始录制提醒"),
                ("notify_rec_stop", "停止录制提醒"),
                ("notify_online", "在线人数提醒")]):
            if i % 3 == 0:
                row = QHBoxLayout()
                gl.addLayout(row)
            cb = QCheckBox(label)
            cb.setChecked(bool(getattr(anchor, attr, False)))
            row.addWidget(cb)
            self.notify_boxes[attr] = cb
        row.addStretch(1)
        lay.addWidget(g2)

        g3 = QGroupBox("备注")
        f3 = QFormLayout(g3)
        self.ed_note = QLineEdit(anchor.remark or "")
        f3.addRow("", self.ed_note)
        lay.addWidget(g3)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("保存")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns)
        lay.addWidget(footer)

    def _ok(self):
        a = self.anchor
        a.content = self.cb_content.currentIndex()
        a.quality = str(self.cb_q.currentData() or "")
        a.quality_label = self.cb_q.currentText() if self.cb_q.currentData() else ""
        a.segment = self.ck_seg.isChecked()
        a.segment_minutes = self.sp_min.value()
        a.segment_mb = self.sp_mb.value()
        a.stop_minutes = self.sp_stop.value()
        for attr, cb in self.notify_boxes.items():
            setattr(a, attr, cb.isChecked())
        a.remark = self.ed_note.text().strip()
        self.accept()

    def exec_get(self):
        return self.exec() == QDialog.DialogCode.Accepted


class PushSettingsDialog(QDialog):
    """WebHook 推送设置（企业微信 / 钉钉 / 飞书 / 自定义）。"""

    def __init__(self, parent, manager):
        super().__init__(parent)
        self.manager = manager
        from toolbox.webhook import DEFAULT_EVENTS, PLATFORMS
        conf = dict(manager.settings.get("push") or {})
        events = {**DEFAULT_EVENTS, **(conf.get("events") or {})}
        self.setWindowTitle("推送设置")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)

        g = QGroupBox("WebHook")
        f = QFormLayout(g)
        self.ck_enabled = QCheckBox("启用推送")
        self.ck_enabled.setChecked(bool(conf.get("enabled")))
        f.addRow("", self.ck_enabled)
        self.cb_platform = QComboBox()
        self.cb_platform.addItems(PLATFORMS)
        self.cb_platform.setCurrentText(conf.get("platform") or PLATFORMS[0])
        f.addRow("平台", self.cb_platform)
        self.ed_url = QLineEdit(conf.get("url") or "")
        self.ed_url.setPlaceholderText("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…")
        f.addRow("Webhook 地址", self.ed_url)
        self.ed_prefix = QLineEdit(conf.get("prefix") or "")
        self.ed_prefix.setPlaceholderText("可选，如：封茗囧菌直播间")
        f.addRow("标题前缀", self.ed_prefix)
        lay.addWidget(g)

        g2 = QGroupBox("推送事件")
        gl = QVBoxLayout(g2)
        self.event_boxes = {}
        row = None
        for i, name in enumerate(["开播", "关播", "开始录制", "停止录制", "在线人数"]):
            if i % 3 == 0:
                row = QHBoxLayout()
                gl.addLayout(row)
            cb = QCheckBox(name)
            cb.setChecked(bool(events.get(name)))
            row.addWidget(cb)
            self.event_boxes[name] = cb
        row.addStretch(1)
        gl.addWidget(QLabel("注：还要在该主播的「独立设置 → 提醒」里打开对应开关"))
        lay.addWidget(g2)

        row2 = QHBoxLayout()
        test = QPushButton("发送测试消息")
        test.clicked.connect(self._test)
        row2.addWidget(test)
        row2.addStretch(1)
        test_panel = QFrame()
        test_panel.setProperty("variant", "subtle")
        test_layout = QVBoxLayout(test_panel)
        test_layout.setContentsMargins(10, 8, 10, 8)
        test_layout.addLayout(row2)
        self.test_label = AutoHideLabel("")
        self.test_label.setStyleSheet("color:#666;")
        test_layout.addWidget(self.test_label)
        lay.addWidget(test_panel)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("保存")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self._ok)
        btns.rejected.connect(self.reject)
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns)
        lay.addWidget(footer)

    def _current(self):
        return {"enabled": self.ck_enabled.isChecked(),
                "platform": self.cb_platform.currentText(),
                "url": self.ed_url.text().strip(),
                "prefix": self.ed_prefix.text().strip(),
                "events": {k: cb.isChecked() for k, cb in self.event_boxes.items()}}

    def _test(self):
        from toolbox.webhook import Pusher
        ok, msg = Pusher(self._current()).test()
        self.test_label.setText(("已发送：" if ok else "失败：") + str(msg)[:200])
        self.test_label.setStyleSheet("color:%s;" % ("#0A7A0A" if ok else "#C00000"))

    def _ok(self):
        self.manager.settings["push"] = self._current()
        self.accept()

    def exec_get(self):
        return self.exec() == QDialog.DialogCode.Accepted


class RecordingRepairDialog(QDialog):
    """已结束录制的 FLV / TS 修复；工作线程只发送信号更新界面。"""

    job_progress = Signal(float)
    job_done = Signal(object)

    def __init__(self, parent, manager):
        super().__init__(parent)
        import threading

        self.manager = manager
        self._cancel = threading.Event()
        self._working = False
        self._close_when_done = False
        self.job_progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self.job_done.connect(self._on_done, Qt.ConnectionType.QueuedConnection)
        self.setWindowTitle("FLV / TS 修复")
        self.resize(720, 520)
        self.setMinimumSize(420, 300)
        lay = QVBoxLayout(self)

        source_panel = QFrame()
        source_panel.setProperty("variant", "card")
        source_layout = QVBoxLayout(source_panel)
        source_layout.setContentsMargins(10, 10, 10, 10)
        source_layout.setSpacing(8)
        row = QHBoxLayout()
        row.addWidget(QLabel("录制文件"))
        self.ed_file = QLineEdit()
        self.ed_file.setReadOnly(True)
        self.ed_file.setPlaceholderText("选择已停止录制的 .flv / .ts 文件")
        row.addWidget(self.ed_file, 1)
        self.btn_file = QPushButton("选择文件…")
        self.btn_file.clicked.connect(self._pick_file)
        row.addWidget(self.btn_file)
        source_layout.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("输出目录"))
        self.ed_out = QLineEdit()
        self.ed_out.setReadOnly(True)
        self.ed_out.setPlaceholderText("留空 = 与源文件同目录（文件名加 _修复）")
        row2.addWidget(self.ed_out, 1)
        self.btn_out = QPushButton("选择…")
        self.btn_out.clicked.connect(self._pick_dir)
        row2.addWidget(self.btn_out)
        source_layout.addLayout(row2)
        lay.addWidget(source_panel)

        progress_panel = QFrame()
        progress_panel.setProperty("variant", "subtle")
        progress_layout = QVBoxLayout(progress_panel)
        progress_layout.setContentsMargins(10, 10, 10, 10)
        progress_layout.setSpacing(8)
        tip = QLabel("FLV：修复截断标签与时间戳；TS：跳过损坏数据包并无损重封装。"
                     "只处理已停止录制的文件，保留原文件且不覆盖已有结果；"
                     "已丢失的画面或声音无法恢复。")
        tip.setWordWrap(True)
        tip.setProperty("role", "muted")
        progress_layout.addWidget(tip)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        progress_layout.addWidget(self.progress)
        lay.addWidget(progress_panel)

        log_panel = QFrame()
        log_panel.setProperty("variant", "card")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(10, 10, 10, 10)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        log_layout.addWidget(self.log)
        lay.addWidget(log_panel, 1)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        btns.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.btn_cancel = btns.addButton("取消修复", QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._request_cancel)
        self.btn_run = btns.addButton("开始修复", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_run.setProperty("variant", "primary")
        self.btn_run.clicked.connect(self._run)
        btns.rejected.connect(self.reject)
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns, 0, Qt.AlignmentFlag.AlignRight)
        lay.addWidget(footer)

    def _pick_file(self):
        p, _ = QFileDialog.getOpenFileName(
            self, "选择录制文件", "", "录制文件 (*.flv *.ts);;FLV 视频 (*.flv);;TS 视频 (*.ts)")
        if p:
            self.ed_file.setText(p)
            self.ed_file.setToolTip(p)

    def _pick_dir(self):
        p = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if p:
            self.ed_out.setText(p)
            self.ed_out.setToolTip(p)

    def _log(self, text):
        self.log.appendPlainText(text)
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def _run(self):
        if self._working:
            return
        src = self.ed_file.text().strip()
        suffix = os.path.splitext(src)[1].lower()
        if not src or not os.path.isfile(src) or suffix not in (".flv", ".ts"):
            self._log("请选择有效的 FLV 或 TS 文件后重试")
            return
        managers = [self.manager]
        win = getattr(self.parentWidget(), "win", None)
        if win is not None:
            managers = [pane.manager for pane in getattr(win, "panes", {}).values()] or managers
        if any(os.path.abspath(info.get("out") or "") == os.path.abspath(src)
               for manager in managers for info in manager._task_info.values()):
            self._log("该文件仍在录制，请停止录制后重试")
            return
        outdir = self.ed_out.text().strip() or os.path.dirname(src)
        dst = os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + "_修复" + suffix)
        self._working = True
        self._cancel.clear()
        self.btn_run.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.btn_file.setEnabled(False)
        self.btn_out.setEnabled(False)
        self.progress.setRange(0, 0)
        self._log("开始修复：" + os.path.basename(src))

        def work():
            try:
                from toolbox.recording_repair import repair_recording
                result = repair_recording(src, dst, on_progress=self.job_progress.emit,
                                          cancel=self._cancel)
            except Exception:
                result = {"ok": False, "error": "修复失败，请检查录制文件后重试"}
            self.job_done.emit(result)

        import threading
        threading.Thread(target=work, daemon=True).start()

    def _on_progress(self, value):
        if value > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(round(value * 100))

    def _on_done(self, result):
        self._working = False
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if result.get("ok") else 0)
        self.btn_run.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.btn_file.setEnabled(True)
        self.btn_out.setEnabled(True)
        if result.get("ok"):
            if result.get("format") == "flv":
                self._log("已完成：%d 个标签，丢弃 %d 个，时间戳修正 %d 处，重复段去重 %d 块（%d 个标签），接缝丢弃 %d 个，关键帧索引 %d 条" % (
                    result.get("tags", 0), result.get("dropped", 0), result.get("ts_fixed", 0),
                    result.get("dedup_chunks", 0), result.get("dedup_dropped", 0),
                    result.get("seam_dropped", 0), result.get("keyframes", 0)))
            else:
                self._log("已完成：TS 已重新封装，原文件保留")
            self._log("输出：" + str(result["out"]))
        else:
            self._log("已取消" if result.get("cancelled") else "修复失败：" + result.get("error", "请重试"))
        if self._close_when_done:
            super().reject()

    def _request_cancel(self):
        self._cancel.set()
        self.btn_cancel.setEnabled(False)
        self._log("正在取消修复")

    def reject(self):
        if self._working:
            self._close_when_done = True
            self._request_cancel()
            return
        super().reject()

    def closeEvent(self, event):
        if self._working:
            self.reject()
            event.ignore()
            return
        super().closeEvent(event)


class TimecodeDialog(QDialog):
    """写时间码：录制完成后把 .ts/.flv 重封装成 mp4 并加 tmcd 轨（不改画质）。"""

    log_line = Signal(str)
    job_ok = Signal(object)
    job_failed = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("写时间码（录制文件 → mp4 + tmcd 轨）")
        self.resize(780, 560)
        lay = QVBoxLayout(self)

        content_panel = QFrame()
        content_panel.setProperty("variant", "card")
        content_layout = QVBoxLayout(content_panel)
        content_layout.setContentsMargins(12, 12, 12, 12)
        content_layout.setSpacing(8)
        tip = QLabel("只重封装、不重编码，画质不变；时间码写入 mp4 的 tmcd 轨。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#555;")
        content_layout.addWidget(tip)

        row = QHBoxLayout()
        self.ed_file = QLineEdit()
        self.ed_file.setPlaceholderText("选择录制文件（.ts / .flv / .mp4）")
        row.addWidget(self.ed_file, 1)
        b = QPushButton("选择文件…")
        b.clicked.connect(self._pick_file)
        row.addWidget(b)
        content_layout.addLayout(row)

        form = QFormLayout()
        self.ed_start = QDateTimeEdit(QDateTime.currentDateTime())
        self.ed_start.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        self.ed_start.setCalendarPopup(True)
        form.addRow("录制起始时间", self.ed_start)
        hint = QLabel("默认取文件名时间；分段文件请填该段起始时间。")
        hint.setStyleSheet("color:#777;")
        hint.setWordWrap(True)
        form.addRow("", hint)

        row2 = QHBoxLayout()
        self.ed_out = QLineEdit()
        self.ed_out.setPlaceholderText("留空 = 同目录，文件名加 _时间码.mp4")
        row2.addWidget(self.ed_out, 1)
        b2 = QPushButton("选择…")
        b2.clicked.connect(self._pick_out)
        row2.addWidget(b2)
        form.addRow("输出文件", row2)
        self.ck_overwrite = QCheckBox("输出文件已存在时覆盖")
        form.addRow("", self.ck_overwrite)
        content_layout.addLayout(form)

        row3 = QHBoxLayout()
        self.btn_run = QPushButton("开始写入")
        self.btn_run.setStyleSheet("background:#2e7d32;color:white;padding:5px 16px;")
        self.btn_run.clicked.connect(self._run)
        row3.addWidget(self.btn_run)
        self.status = QLabel("等待选择文件")
        self.status.setStyleSheet("color:#666;")
        row3.addWidget(self.status, 1)
        content_layout.addLayout(row3)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        content_layout.addWidget(self.log, 1)
        lay.addWidget(content_panel, 1)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        btns.clicked.connect(lambda _b: self.reject())
        footer = QFrame()
        footer.setProperty("variant", "toolbar")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(10, 8, 10, 8)
        footer_layout.addWidget(btns)
        lay.addWidget(footer)

        self.log_line.connect(self._log)
        self.job_ok.connect(self._done)
        self.job_failed.connect(self._fail)

    # ---------- 选文件 ----------
    def _pick_file(self):
        p, _ = QFileDialog.getOpenFileName(
            self, "选择录制文件", "", "录制文件 (*.ts *.flv *.mp4 *.mkv);;所有文件 (*.*)")
        if p:
            self.ed_file.setText(p)
            self._fill_from_file(p)

    def _fill_from_file(self, path):
        from toolbox import timecode as TC
        from toolbox import timeline as TL
        tl = TL.load(path)
        start = TL.start_datetime(tl, path) if tl else None
        if start is not None:
            self._log("已读到录制时间轴（首帧锚点）：%s"
                      % start.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            start = TC.parse_start_time(path)
            if start is None:
                start = datetime.fromtimestamp(os.path.getmtime(path))
                self._log("文件名里没有时间，起始时间按文件修改时间填入，请自行确认")
        self.ed_start.setDateTime(QDateTime(start.year, start.month, start.day,
                                            start.hour, start.minute, start.second))
        self.ed_out.setText(TC.default_output(path))
        try:
            info = TC.probe(path)
            self.status.setText("%.2f fps · %.1f 秒" % (info["fps"], info["duration"]))
        except Exception as exc:  # noqa: BLE001
            self.status.setText("待写入")
            self._log("读取失败：%s" % exc)

    def _pick_out(self):
        p, _ = QFileDialog.getSaveFileName(self, "选择输出文件", self.ed_out.text(), "MP4 (*.mp4)")
        if p:
            self.ed_out.setText(p)

    # ---------- 执行 ----------
    def _log(self, text):
        self.log.appendPlainText(text)
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def _run(self):
        src = self.ed_file.text().strip()
        if not src or not os.path.isfile(src):
            self._log("请先选择有效的录制文件")
            return
        dst = self.ed_out.text().strip() or None
        start = self.ed_start.dateTime().toPython()
        overwrite = self.ck_overwrite.isChecked()
        self.btn_run.setEnabled(False)
        self.status.setText("处理中…")
        self._log("开始：%s" % src)

        def work():
            from toolbox import timecode as TC
            try:
                st = TC.write_timecode(src, dst, start, overwrite=overwrite,
                                       on_log=self.log_line.emit)
                self.job_ok.emit(st)
            except Exception as exc:  # noqa: BLE001
                self.job_failed.emit(str(exc))

        import threading
        threading.Thread(target=work, daemon=True).start()

    def _done(self, st):
        self.btn_run.setEnabled(True)
        self.status.setText("完成 · 时间码 %s" % st.get("timecode", ""))
        self._log("输出：%s" % st.get("out", ""))

    def _fail(self, message):
        self.btn_run.setEnabled(True)
        self.status.setText("失败")
        self._log("失败：%s" % message)


# ==================== 主窗口 ====================

def collect_activity(panes) -> dict:
    """汇总各平台的录制 / 监控状态。

    panes: {平台 key: pane}，pane 需要 .manager（running / anchors / is_recording /
    output_of）与 .pinfo。抽成纯函数，关闭流程与测试共用。
    """
    recording, monitoring = [], []
    for key, pane in (panes or {}).items():
        manager = getattr(pane, "manager", None)
        if manager is None:
            continue
        name = (getattr(pane, "pinfo", None) or {}).get("name") or key
        if getattr(manager, "running", False):
            monitoring.append({"platform": key, "name": name})
        try:
            anchors = list(manager.anchors)
        except Exception:
            anchors = []
        for anchor in anchors:
            try:
                active = bool(anchor.recording) and manager.is_recording(anchor)
            except Exception:
                active = False
            if not active:
                continue
            try:
                output = manager.output_of(anchor)
            except Exception:
                output = ""
            recording.append({
                "platform": key,
                "name": anchor.name or anchor.room,
                "output": output,
            })
    return {"recording": recording, "monitoring": monitoring}


class LiveRecordWindow(QMainWindow):
    """直播录制二级界面：底部切换八个平台，各平台列表互不影响。"""

    def __init__(self, app=None, platform="douyin", room="", embedded=False):
        super().__init__()
        menu_bar = self.menuBar()
        menu_bar.clear()
        menu_bar.hide()
        self.app = app
        self.embedded = bool(embedded)
        self.shutdown_pending = False
        self.shutdown_complete = False
        self.package_failed = False
        if self.embedded:
            # 内嵌到主界面页面栈：当普通子控件使用
            self.setWindowFlags(Qt.Widget)
        self.state = LR.load_state() or {}
        # 记下启动时是否真读到配置：读空时不允许把空主播列表写回磁盘（见 save_state）
        self._state_from_disk = bool(self.state)
        self.setWindowTitle("直播录制 · 多平台（抖音 / B站 / 快手 / 微博 / 小红书 / 网易云 / CCTV / 自定义源）")
        size = self.state.get("window") or [1360, 760]
        self.resize(int(size[0]), int(size[1]))
        if self.embedded:
            self.setMinimumSize(0, 520)
        else:
            self.setMinimumSize(1080, 600)

        self.panes = {}
        self.current = "douyin"
        self.stack = QStackedWidget()
        for key in LR.PLATFORMS:
            pane = PlatformPane(self, key)
            self.panes[key] = pane
            self.stack.addWidget(pane)

        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12 if self.embedded else 0)
        v.addWidget(self.stack, 1)

        # ---- 底部平台切换 ----
        bottom = QWidget()
        bottom.setObjectName("liveRecordPlatforms")
        bottom.setAttribute(Qt.WA_StyledBackground, True)
        bottom.setStyleSheet(
            "QWidget#liveRecordPlatforms { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 8px; }"
            "QPushButton#liveRecordPlatform { padding: 6px 14px; "
            "border: 1px solid palette(mid); border-radius: 4px; }"
            "QPushButton#liveRecordPlatform:checked { background: palette(highlight); "
            "color: palette(highlighted-text); border-color: palette(highlight); "
            "font-weight: bold; }")
        if self.embedded:
            bottom_layout = QVBoxLayout(bottom)
            bottom_layout.setContentsMargins(8, 8, 8, 8)
            bottom_layout.setSpacing(12)
            bh = QHBoxLayout()
            bh.setSpacing(8)
            bottom_layout.addLayout(bh)
        else:
            bh = QHBoxLayout(bottom)
            bh.setContentsMargins(10, 5, 10, 5)
        self.plat_btns = {}
        for key in LR.PLATFORMS:
            b = QPushButton(LR.PLATFORMS[key]["name"])
            b.setObjectName("liveRecordPlatform")
            b.setCheckable(True)
            b.clicked.connect(lambda _c=False, k=key: self.switch_platform(k))
            self.plat_btns[key] = b
            bh.addWidget(b)
        bh.addStretch(1)
        self.plat_hint = QLabel("各平台录制任务独立，切换不中断录制")
        self.plat_hint.setObjectName("liveRecordPlatformHint")
        self.plat_hint.setStyleSheet(
            "QLabel#liveRecordPlatformHint { background: transparent; border: none; "
            "color: palette(placeholder-text); font-size: 11px; }")
        if self.embedded:
            self.plat_hint.setWordWrap(True)
            self.plat_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            bottom_layout.addWidget(self.plat_hint)
        else:
            bh.addWidget(self.plat_hint)
        v.addWidget(bottom)
        self.setCentralWidget(central)

        self.status_label = QLabel("就绪")
        if self.embedded:
            # 底部状态栏固定单行显示，不做自动换行；平台计数用紧凑标识。
            self.status_label.setWordWrap(False)
            self.status_label.setProperty("role", "caption")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sb = QStatusBar()
        sb.setObjectName("liveRecordStatus")
        sb.setStyleSheet(
            "QStatusBar#liveRecordStatus { background: palette(base); "
            "border: 1px solid palette(shadow); }"
            "QStatusBar#liveRecordStatus::item { border: none; }")
        sb.addWidget(self.status_label, 1)
        self.setStatusBar(sb)

        self._install_shortcuts()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(1000)

        self.switch_platform(platform)
        # 启动恢复：主播列表与录制设置保留，「是否录制 / 监控状态」按上次
        # 保存的意图恢复；直播/在线/录制中这类运行态归零。有关主播仍在
        # 监控里就续跑监控线程，重启后不用再手动点一次。
        self.reset_all_states(initial=True)
        if room:
            pane = self.panes.get(platform)
            if pane and not any(a.room == room for a in pane.manager.anchors):
                a = LR.Anchor(platform=platform, room=room, monitoring=True)
                a._want_record = False
                pane.manager.anchors.append(a)
                pane.model.refresh_all()
                pane._log("已从弹幕姬带入房间 %s" % room, "info")
        for pane in self.panes.values():
            # 自定义源不随页面打开自动启动监控：网页/辅助窗口取流较重，
            # 必须等用户点「开启监控录制」或「开始录制」后再开始。
            if pane.platform == "custom":
                if any(a.monitoring for a in pane.manager.anchors):
                    pane._log("自定义直播源未自动启动监控，点击「开启监控录制」后开始", "info")
                continue
            if any(a.monitoring for a in pane.manager.anchors):
                pane.manager.start_monitor()
        self.refresh_monitor_buttons()

    # ---------- 快捷键 ----------
    def _act(self, text, slot, shortcut=None, tip=None):
        a = QAction(text, self)
        a.triggered.connect(lambda _c=False: slot())
        if shortcut:
            a.setShortcut(shortcut)
        if tip:
            a.setStatusTip(tip)
        return a

    def _install_shortcuts(self):
        """顶部菜单移除后，保留原有常用键盘操作。"""
        close = self.app.close if self.embedded and self.app is not None else self.close
        shortcuts = (
            ("添加主播", "Ctrl+N", lambda: self.pane.on_add()),
            ("批量导入", "Ctrl+I", lambda: self.pane.on_batch()),
            ("退出", "Ctrl+Q", close),
            ("立即检测开播", "F6", lambda: self.pane.on_check_now()),
            ("一键停止全部录制", "F9", lambda: self.pane.on_stop_all()),
            ("删除选中", "Del", lambda: self.pane.on_delete()),
        )
        for text, shortcut, slot in shortcuts:
            action = self._act(text, slot, shortcut)
            action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
            self.addAction(action)

    def _open_danmaku_window(self):
        """打开弹幕姬窗口（抖音 / B站两个页签）。"""
        try:
            from gui_qt.danmaku_window import open_danmaku_window
            open_danmaku_window(self.app)
        except Exception as e:  # 弹幕窗口加载失败不应连带录制页崩掉
            QMessageBox.warning(self, "弹幕姬", f"打开失败：{e}")

    def _open_video_danmaku_render(self):
        dialog = getattr(self, "_video_danmaku_dialog", None)
        if dialog is None:
            try:
                from gui_qt.danmaku_render_dialog import DanmakuRenderDialog
                dialog = DanmakuRenderDialog(self)
            except Exception:
                self.toast("无法打开视频弹幕渲染，请稍后重试", "warning")
                return
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.destroyed.connect(lambda: setattr(self, "_video_danmaku_dialog", None))
            self._video_danmaku_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    # ---------- 平台切换 ----------
    def switch_platform(self, key):
        if key not in self.panes:
            return
        self.current = key
        self.stack.setCurrentWidget(self.panes[key])
        for k, b in self.plat_btns.items():
            b.setChecked(k == key)
        self.plat_hint.setText(
            "%s · 录制任务独立，切换不中断录制" % LR.PLATFORMS[key]["name"])
        self.refresh_status()

    @property
    def pane(self):
        return self.panes[self.current]

    # ---------- 右上角监控开关 ----------
    def monitor_scope_keys(self, platform=None):
        """右上角监控开关覆盖的平台：普通平台统一控制，自定义直播源单独控制。"""
        key = platform if platform in self.panes else self.current
        if key == "custom":
            return ("custom",)
        return tuple(k for k in self.panes if k != "custom")

    def monitor_running(self, platform=None):
        return any(self.panes[k].manager.running
                   for k in self.monitor_scope_keys(platform))

    def refresh_monitor_buttons(self):
        for key, pane in self.panes.items():
            running = self.monitor_running(key)
            pane.btn_mon.setText("停止监控录制" if running else "开启监控录制")
            pane._set_toolbar_icon(pane.btn_mon, "stop" if running else "play")

    def toggle_monitor(self, platform=None):
        """右上角监控开关：普通平台统一启停，自定义直播源只控制本平台。"""
        if self.shutdown_incomplete:
            self.toast("上次退出尚未完成，请先核对录制状态并重新退出", "warning")
            return
        key = platform if platform in self.panes else self.current
        pane = self.panes[key]
        running = [p for p in self.panes.values()
                   if p.platform in self.monitor_scope_keys(key) and p.manager.running]
        if running:
            # 空闲平台不发停止：stop_monitor 会推进代次，令排队中的开录请求失效。
            for item in running:
                item.manager.stop_monitor()
        elif key == "custom":
            self._start_platform_monitor(pane)
        else:
            self._start_standard_monitors(pane)
        pane._on_changed()

    def _start_platform_monitor(self, pane):
        """单平台开启监控：没有监控中的主播时沿用旧行为把本平台主播加入监控。"""
        m = pane.manager
        if not m.anchors:
            self.toast("请先添加主播", "warning")
            return False
        if not any(a.monitoring for a in m.anchors):
            for anchor in m.anchors:
                anchor.monitoring = True
            pane.model.refresh_all()
            pane._log("已把 %d 个主播加入监控；如需自动录制，"
                      "请打开「是否录制」或使用「批量修改」" % len(m.anchors), "info")
        if not m.start_monitor():
            self.toast("请先给主播打开「监控状态」", "warning")
            return False
        return True

    def _start_standard_monitors(self, source_pane):
        """普通平台统一开启监控：启动所有已有监控主播的平台，不替空闲平台改状态。"""
        panes = [p for p in self.panes.values() if p.platform != "custom"]
        with_anchors = [p for p in panes if p.manager.anchors]
        if not with_anchors:
            self.toast("请先添加主播", "warning")
            return False
        if not any(a.monitoring for p in panes for a in p.manager.anchors):
            # 首次启动或清除状态后没有监控意图：沿用旧行为先加入监控再启动。
            for p in with_anchors:
                for anchor in p.manager.anchors:
                    anchor.monitoring = True
                p.model.refresh_all()
            total = sum(len(p.manager.anchors) for p in with_anchors)
            source_pane._log("已把 %d 个平台的 %d 个主播加入监控；如需自动录制，"
                             "请打开「是否录制」或使用「批量修改」"
                             % (len(with_anchors), total), "info")
        started = 0
        for p in panes:
            if p.manager.running or not any(a.monitoring for a in p.manager.anchors):
                continue
            if p.manager.start_monitor():
                started += 1
        if not started and not any(p.manager.running for p in panes):
            self.toast("请先给主播打开「监控状态」", "warning")
            return False
        return True

    def reset_all_states(self, initial=False):
        """把所有平台的运行状态归零；initial=True 时用于启动初始化（不写盘）。"""
        stopped = True
        for pane in self.panes.values():
            if pane.manager.reset_states(notify=not initial, keep_intent=initial) is not True:
                stopped = False
            pane.model.refresh_all()
        if not stopped:
            self.toast("录制收尾未确认，部分状态已保留", "warning")
            return False
        if not initial:
            self.schedule_save()
        self.refresh_status()
        self._update_info()
        return True

    def refresh_status(self):
        panes = getattr(self, "panes", {})
        if len(panes) < 2:
            return
        parts = []
        for key, pane in self.panes.items():
            m = pane.manager
            parts.append("%s：%d/%d" % (
                STATUS_TAGS.get(key, LR.PLATFORMS[key]["name"][:1]),
                len(m.anchors), m.active_count()))
        cur = self.pane.manager
        push_on = bool((cur.settings.get("push") or {}).get("enabled"))
        self.status_label.setText(
            "监控：%s | %s | 轮次%d | 检测 %s | 推送：%s | ffmpeg：%s" % (
                "运行中" if self.monitor_running() else "已停止",
                " | ".join(parts), cur.cycles, cur.last_run or "-",
                "开" if push_on else "关",
                "就绪" if LR.find_ffmpeg() else "未找到"))

    def _tick(self):
        for pane in self.panes.values():
            pane.manager.sync_tasks()
            pane.model.refresh_volatile()
            pane.refresh_recording_status()
        self.refresh_status()
        self._update_info()

    def _update_info(self):
        pane = self.pane
        m = pane.manager
        sel = pane._selected()
        if not sel:
            pane.info.setText(
                "共 %d 个主播　|　监控 %d　|　录制中 %d　|　勾选 %d　|　账号：%s" % (
                    len(m.anchors), sum(1 for a in m.anchors if a.monitoring),
                    m.active_count(), len(pane._checked()), pane.login_state()))
            return
        a = sel[0]
        text = ("【%s】　房间 %s　|　%s　|　在线 %s　|　检测 %s　|　已录 %s　|　%s　|　%s"
                % (a.name or a.room, a.room,
                   "已开播" if a.live else "等待开播",
                   a.online or "-", (a.last_check or "-")[11:19] or "-",
                   LR.fmt_duration(m.elapsed(a)), a.rec_state or "未录制",
                   a.title or ""))
        if a.recording:
            size, speed = pane.recording_metrics(a)
            text += "　|　流大小 %s　|　流入 %s/s" % (
                _fmt_bytes(size), _fmt_bytes(speed))
        text += "　|　账号：" + pane.login_state()
        if int(getattr(a, "content", 0) or 0) == 1:
            text += "　|　音频"
        if a.remark:
            text += "　|　备注：" + a.remark
        details = m.quality_details(a)
        if details:
            text += "\n" + details
        pane.info.setText(text)

    # ---------- 状态保存 / 关闭 ----------
    def schedule_save(self):
        if not hasattr(self, "_save_timer"):
            self._save_timer = QTimer(self)
            self._save_timer.setSingleShot(True)
            self._save_timer.timeout.connect(self.save_state)
        if not self._save_timer.isActive():
            self._save_timer.start(500)

    def save_state(self, notify=True) -> bool:
        platforms = {k: p.to_state() for k, p in self.panes.items()}
        if not self._state_from_disk and not any(
                (v or {}).get("anchors") for v in platforms.values()):
            # 启动时没读到配置（文件缺失/损坏/被占用），本轮也没有主播：
            # 不能把空列表写回磁盘，否则会误清用户已设定的主播
            return False
        self.state["platforms"] = platforms
        if not self.embedded:
            # 内嵌页面不记录窗口尺寸（内嵌尺寸由主窗口布局决定）
            self.state["window"] = [self.width(), self.height()]
        if not LR.save_state(self.state):
            if notify:
                self.toast("录制配置保存失败，请检查目录写入权限", "error")
            return False
        # 已成功写过一次：之后删掉最后一条主播也允许把空列表落盘
        self._state_from_disk = True
        return True

    def toast(self, msg, kind="info"):
        if self.app is not None and hasattr(self.app, "toast"):
            try:
                self.app.toast(msg, kind)
                return
            except Exception:
                pass
        self.statusBar().showMessage(msg, 4000)

    def closeEvent(self, event):
        if self.shutdown_complete:
            if self.app is not None and getattr(self.app, "live_record_win", None) is self:
                self.app.live_record_win = None
            super().closeEvent(event)
            return
        event.ignore()
        if self.shutdown_pending:
            return
        choice = "quit"
        if self.package_failed:
            choice = self.choose_package_retry(self)
        elif not self.confirm_shutdown(self):
            return
        if choice != "cancel":
            self.begin_shutdown(self._finish_window_close, keep_originals_only=choice == "keep")

    def _finish_window_close(self, error):
        if error:
            self.toast(error, "warning")
        else:
            self.close()

    @property
    def shutdown_incomplete(self):
        """失败恢复窗口后，未交还的资源仍归本次退出，不能开启新任务。"""
        return not self.shutdown_complete and any(p.manager.closing for p in self.panes.values())

    def _live_owners(self):
        return tuple((key, pane.manager, pane.preview) for key, pane in self.panes.items())

    def choose_package_retry(self, parent):
        """上一次已确认停录，但打包失败。仅在用户再次要求退出时询问。"""
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("录制打包未完成")
        box.setText("部分录制尚未打包，原文件已保留。")
        box.setInformativeText("可以重试未完成的打包，或只保留这些原文件并退出。")
        box.addButton("重试打包并退出", QMessageBox.AcceptRole)
        box.addButton("保留原文件并退出", QMessageBox.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is not None:
            if box.buttonRole(clicked) == QMessageBox.ButtonRole.AcceptRole:
                return "quit"
            if box.buttonRole(clicked) == QMessageBox.ButtonRole.DestructiveRole:
                return "keep"
        return "cancel"

    def begin_shutdown(self, finished, *, keep_originals_only=False):
        """确认后立即收起窗口，Qt 事件循环保留到录制、预览、渲染和打包都结束。"""
        if self.shutdown_complete:
            QTimer.singleShot(0, lambda: finished(""))
            return
        if self.shutdown_pending:
            return
        self.shutdown_pending = True
        self._render_was_visible = False

        def done(result, error):
            if error or getattr(result, "ok", None) is not True:
                issue = getattr(result, "issue", "")
                if issue == "package":
                    self.package_failed = True
                name = LR.PLATFORMS.get(getattr(result, "platform", ""), {}).get("name", "直播")
                message = {
                    "monitor": f"{name}的开播检测仍未结束，请稍后重试退出",
                    "preview": f"{name}的预览尚未关闭，请检查预览后重试退出",
                    "report": f"{name}的录制记录尚未写完，请检查保存目录后重试退出",
                    "package": "录制打包失败，原文件已保留。再次退出时可选择重试或保留原文件",
                }.get(issue, f"{name}录制收尾未确认，请核对录制状态后再退出")
                self._finish_shutdown(finished, message)
                return
            if not keep_originals_only:
                self.package_failed = False
            self._wait_for_render(finished, time.monotonic() + 60)

        def work():
            from toolbox.live_shutdown import shutdown_live
            return shutdown_live(owners, keep_originals_only=keep)

        failure = "无法启动直播收尾，请稍后重试退出"
        try:
            from gui_qt.common import run_bg

            self._timer.stop()
            if hasattr(self, "_save_timer"):
                self._save_timer.stop()
            if not self.embedded:
                self.hide()
            dialog = getattr(self, "_video_danmaku_dialog", None)
            if dialog is not None:
                self._render_was_visible = not dialog.isHidden()
                dialog.hide()
                failure = "无法停止视频弹幕渲染，请检查渲染窗口后重试退出"
                dialog.prepare_shutdown()
                failure = "无法启动直播收尾，请稍后重试退出"
            owners = self._live_owners()
            for _, manager, _ in owners:
                manager.request_shutdown()
            keep = self.package_failed and keep_originals_only
            worker = run_bg(work, done)
            if worker is not None:
                return
        except Exception:
            pass
        self._finish_shutdown(finished, failure)

    def _wait_for_render(self, finished, deadline):
        dialog = getattr(self, "_video_danmaku_dialog", None)
        try:
            ready = dialog is None or dialog.prepare_shutdown() is True
            if not ready and time.monotonic() < deadline:
                QTimer.singleShot(100, self, lambda: self._wait_for_render(finished, deadline))
                return
        except Exception:
            ready = False
        self._finish_shutdown(finished, "" if ready else "视频弹幕渲染尚未停止，请检查渲染窗口后再退出")

    def _save_before_close(self):
        # 首次打开、未读到配置且没有主播时，沿用禁止写回空列表的保护。
        try:
            if not self._state_from_disk and not any(p.manager.anchors for p in self.panes.values()):
                return True
            return self.save_state(notify=False) is True
        except Exception:
            return False

    def _finish_shutdown(self, finished, error):
        media_finished = not error
        if not error and not self._save_before_close():
            error = "录制配置保存失败，请检查目录写入权限后重试退出"
        self.shutdown_pending = False
        self.shutdown_complete = not error
        try:
            if error:
                if media_finished and not self.package_failed:
                    for pane in self.panes.values():
                        pane.manager.resume_after_shutdown()
                self._timer.start()
                if not self.embedded:
                    self.show()
                dialog = getattr(self, "_video_danmaku_dialog", None)
                if self._render_was_visible and dialog is not None:
                    dialog.show()
                for pane in self.panes.values():
                    pane.model.refresh_all()
                self.refresh_monitor_buttons()
                self.refresh_status()
        finally:
            # 即使刷新页面失败，也不能让主窗口和托盘永久隐藏。
            finished(error)

    def has_pending_work(self):
        """正在收尾、正在渲染或平台仍持有资源时不能按空闲页面回收。"""
        return (self.shutdown_pending or getattr(self, "_video_danmaku_dialog", None) is not None
                or any(p.manager.has_pending_work() or p.preview.has_pending_work()
                       for p in self.panes.values()))

    def shutdown(self):
        """页面回收只处理空闲实例，主窗口已完成的退出不能再次收尾。"""
        if self.shutdown_complete:
            return True
        if self.has_pending_work():
            return False
        from toolbox.live_shutdown import shutdown_live
        if shutdown_live(self._live_owners()).ok is not True:
            return False
        self._timer.stop()
        if not self._save_before_close():
            self.toast("录制配置保存失败，请检查目录写入权限", "warning")
        self.shutdown_complete = True
        return True

    # ---------- 账号配置「用于直播录制」 ----------
    def upsert_account_anchor(self, account_id, account_platform, room,
                              name="", url=""):
        """账号配置勾选「用于直播录制」：同平台同房间号复用，否则新增一条主播。

        room 为空时允许先记成「待开播」主播（抖音/B站/快手能从账号主页反推
        房间号），监控线程开播后自动补号再开录。
        """
        from toolbox import live_room_resolver
        plat = LR.record_platform(account_platform)
        pane = self.panes.get(plat)
        if pane is None:
            return False, "该平台不支持直播录制"
        room = str(room or "").strip()
        if not room and not live_room_resolver.can_resolve_room(account_platform, url):
            return False, "请先填直播间号"
        anchors = pane.manager.anchors
        target = next((a for a in anchors if room and a.room == room), None)
        if target is None:
            target = next((a for a in anchors if a.account_id == account_id), None)
        if target is not None:
            if room and room != target.room:
                had_owner = pane.manager.has_record_owner(target)
                stopped = pane.manager.stop_record(target, reason='更换房间')
                if (had_owner and stopped is not True) or pane.manager.has_stop_failures():
                    return False, '录制收尾未确认，绑定未更改'
            duplicates = [a for a in anchors if a is not target and a.account_id == account_id]
            for duplicate in duplicates:
                if pane.manager.remove_anchor(duplicate) is not True:
                    return False, '录制收尾未确认，主播已保留'
            target.account_id = account_id
            if room:
                target.room = room
            if name:
                target.name = name
            if url:
                target.url = url
            # 一个账号只对应一个主播：房间号换了就把旧的占位主播清掉
            pane.model.refresh_all()
            # 账号配置勾选后会立刻重读配置，这里必须同步落盘，
            # 否则复选框会先弹回未勾选，要再点一次才生效
            if not self.save_state(notify=False):
                return False, "直播录制配置保存失败，请检查目录写入权限"
            return True, ("已绑定到已有主播" if room else "已在直播录制中（待开播）")
        pane.manager.anchors.append(LR.Anchor(
            platform=plat, room=room, name=name, account_id=account_id, url=url))
        pane.model.refresh_all()
        if not self.save_state(notify=False):
            return False, "直播录制配置保存失败，请检查目录写入权限"
        if not room:
            return True, "已加入直播录制（未开播，开播后自动补房间号）"
        return True, "已加入直播录制"

    def remove_account_anchor(self, account_id):
        """取消「用于直播录制」：只移除该账号绑定的主播，不删录制文件。"""
        changed = False
        complete = True
        for pane in self.panes.values():
            for a in list(pane.manager.anchors):
                if a.account_id == account_id:
                    if pane.manager.remove_anchor(a) is not True:
                        complete = False
                        continue
                    changed = True
            pane.model.refresh_all()
        if changed:
            # 与新增一致：账号配置取消勾选后立刻重读配置，不能等延迟保存
            if self.save_state() is not True:
                complete = False
        return changed and complete

    def activity(self) -> dict:
        """当前录制 / 监控状态，供关闭窗口与退出软件时判断。"""
        return collect_activity(self.panes)

    def confirm_shutdown(self, parent=None, *, activity=None, exiting=False) -> bool:
        """主窗口与独立录制窗口共用确认框，取消不影响录制。"""
        act = self.activity() if activity is None else activity
        if not act["recording"] and not act["monitoring"]:
            return True
        action = "退出" if exiting else "关闭"
        box = QMessageBox(parent or self)
        box.setWindowTitle(f"确认{action}")
        box.setIcon(QMessageBox.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        if act["recording"]:
            names = "、".join(item["name"] for item in act["recording"][:5])
            more = " 等" if len(act["recording"]) > 5 else ""
            box.setText(f"正在录制 {len(act['recording'])} 场：{names}{more}")
            box.setInformativeText(
                "确认后窗口立即收起。后台会停止录制，等待文件写完，合并分段并打包。")
            box.addButton(f"停止并打包后{action}", QMessageBox.AcceptRole)
        else:
            names = "、".join(item["name"] for item in act["monitoring"][:6])
            box.setText(f"监控正在运行：{names}")
            box.setInformativeText(f"窗口会立即收起，后台停止检测后自动{action}。")
            box.addButton(f"停止监控并{action}", QMessageBox.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        # 按钮包装对象不保证同一个实例，按角色判断「确认 / 取消」。
        return clicked is not None and box.buttonRole(clicked) == QMessageBox.ButtonRole.AcceptRole


def open_live_record_window(app, platform="douyin", room=""):
    """打开（或切到）直播录制：内嵌页面时切页，独立窗口时显示窗口。"""
    win = getattr(app, "live_record_win", None)
    if (getattr(app, "_quitting", False) or getattr(app, "_confirming_exit", False)
            or (win is not None and (win.shutdown_pending or win.shutdown_complete
                                     or win.shutdown_incomplete))):
        raise RuntimeError("直播录制窗口正在关闭")
    if win is None and hasattr(app, "_ensure_page"):
        # 控制桥先于侧栏打开时也复用同一组管理器，避免退出时遗漏独立窗口的任务。
        win = app._ensure_page("live_record").window
    if win is None:
        win = LiveRecordWindow(app, platform=platform, room=room)
        if app is not None:
            app.live_record_win = win
    else:
        if room and not any(a.room == room for a in win.panes[platform].manager.anchors):
            a = LR.Anchor(platform=platform, room=room, monitoring=True)
            a._want_record = False
            win.panes[platform].manager.anchors.append(a)
            win.panes[platform].model.refresh_all()
        win.switch_platform(platform)
    if getattr(win, "embedded", False):
        # 已内嵌在主界面页面栈：切到该页即可，不另开顶层窗口
        if app is not None and hasattr(app, "show_page"):
            app.show_page("live_record")
        return win
    win.show()
    win.raise_()
    win.activateWindow()
    return win

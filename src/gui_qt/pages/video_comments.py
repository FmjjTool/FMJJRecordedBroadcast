"""视频评论区下载页：抖音 / B站 / 微博 / AcFun / 快手 / 小红书 六平台统一。

- 平台切换：顶部下拉选择，链接/ID 自动按平台解析（短链自动跳转）
- 库内链接：从资产库已采集作品选择链接，最新在前，支持搜索与平台筛选
- 输入：视频链接/ID；抖音额外支持 作者模式（主页链接/sec_uid 抓最新 N 个视频）
- 筛选：关键词（评论文本）/ 昵称 / 带图 / 最低点赞 / 排序（默认·点赞·时间）
- 导出： 评论区长图（PIL 绘制，含头像与评论图片）/  原始数据（json+txt+图片）
- 弹幕：B站 / AcFun 公开作品弹幕；抓取中对应按钮变为停止
- 输出：评论与弹幕共用本页输出模块，按「评论」「弹幕」两个区块展示命名与目录标准
"""

import os
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QProgressBar, QPushButton, QSizePolicy, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.theme import current_palette
from toolbox import bili_comments as bc
from toolbox import douyin_comments as dc
from toolbox import weibo_comments as wc
from toolbox import acfun_comments as ac
from toolbox import kuaishou_comments as kc
from toolbox import xiaohongshu_comments as xc
from toolbox import video_danmaku as vd

_PLATFORMS = [
    ("douyin", "抖音"),
    ("bili", "B站"),
    ("weibo", "微博"),
    ("acfun", "AcFun"),
    ("kuaishou", "快手"),
    ("xiaohongshu", "小红书"),
]
_PLATFORM_NAMES = dict(_PLATFORMS)
# 导出目录的平台分层名（评论区/{平台}/{视频ID}/）
_PLATFORM_DIRS = {"douyin": "抖音", "bili": "B站", "weibo": "微博",
                  "acfun": "AcFun", "kuaishou": "快手", "xiaohongshu": "小红书"}
_BACKENDS = {"douyin": dc, "bili": bc, "weibo": wc, "acfun": ac,
             "kuaishou": kc, "xiaohongshu": xc}
# 平台是否支持作者模式（输入作者主页链接抓最新 N 个视频）
_AUTHOR_OK = {"douyin": True, "bili": False, "weibo": False,
              "acfun": False, "kuaishou": False, "xiaohongshu": False}

_IMAGE_MODES = [("all", "全部"), ("has", "仅带图"), ("text", "仅纯文字")]
_SORT_MODES = [("default", "默认"), ("likes", "点赞"), ("time", "时间")]
_IMAGE_NAMES = dict(_IMAGE_MODES)
_SORT_NAMES = dict(_SORT_MODES)

_PLACEHOLDERS = {
    ("douyin", False): "抖音视频链接 / aweme_id",
    ("douyin", True): "作者主页链接 / sec_uid（抓最新 N 个视频的评论）",
    ("bili", False): "B站视频链接 / BV号 / av号 / 动态链接（t.bilibili.com、opus）",
    ("weibo", False): "微博视频链接（tv/show） / 普通微博链接 / 视频号 1034:xxx",
    ("acfun", False): "AcFun 视频链接 / ac号 / 纯数字作品 ID",
    ("kuaishou", False): "快手视频链接 / short-video ID（需登录）",
    ("xiaohongshu", False): "小红书笔记链接（建议带 xsec_token 的分享链接） / 24 位笔记 ID",
}

# 资产库平台名 → 评论页平台键
_ASSET_PLATFORM_KEYS = {
    "bili": "bili", "bilibili": "bili",
    "douyin": "douyin", "weibo": "weibo", "acfun": "acfun",
    "kuaishou": "kuaishou", "xiaohongshu": "xiaohongshu",
}


def _library_candidates(rows) -> list:
    """把资产库条目转换为库内链接候选项，按发布时间/日期最新在前。"""
    page_hosts = {
        "bili": ("bilibili.com", "b23.tv"),
        "douyin": ("douyin.com",),
        "weibo": ("weibo.com", "weibo.cn", "t.cn"),
        "acfun": ("acfun.cn",),
        "kuaishou": ("kuaishou.com",),
        "xiaohongshu": ("xiaohongshu.com",),
    }

    def page_link(key, video_id, raw_url, url):
        for value in (raw_url, url):
            text = str(value or "").strip()
            lower = text.lower()
            if text.startswith(("http://", "https://")) and any(
                    host in lower for host in page_hosts.get(key, ())):
                return text
        if not video_id:
            return ""
        if key == "bili":
            if str(video_id).startswith("dyn_"):
                return f"https://t.bilibili.com/{str(video_id)[4:]}"
            return f"https://www.bilibili.com/video/{video_id}"
        if key == "douyin":
            return f"https://www.douyin.com/video/{video_id}"
        if key == "weibo":
            if ":" in str(video_id):
                return f"https://weibo.com/tv/show/{video_id}"
            return f"https://m.weibo.cn/detail/{video_id}"
        if key == "acfun":
            return (f"https://www.acfun.cn/v/{video_id}"
                    if video_id.lower().startswith("ac")
                    else f"https://www.acfun.cn/v/ac{video_id}")
        if key == "kuaishou":
            return f"https://www.kuaishou.com/short-video/{video_id}"
        if key == "xiaohongshu":
            return f"https://www.xiaohongshu.com/explore/{video_id}"
        return ""

    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        video_id = str(row.get("video_id") or "").strip()
        platform = str(row.get("platform") or "").lower()
        key = _ASSET_PLATFORM_KEYS.get(platform, platform)
        url = page_link(key, video_id, row.get("raw_url") or "",
                        row.get("url") or row.get("video_url") or "")
        if not url:
            continue
        publish = str(row.get("publish_time") or row.get("date_part")
                      or row.get("fetched_at") or "")
        out.append({
            "platform": key,
            "platform_name": _PLATFORM_NAMES.get(key, row.get("platform") or "?"),
            "title": str(row.get("title") or "-"),
            "author": str(row.get("author") or "-"),
            "publish_time": publish,
            "video_id": video_id,
            "url": url,
        })
    out.sort(key=lambda item: (item["publish_time"], item["video_id"]),
             reverse=True)
    return out


class _ElidedLabel(QLabel):
    """按可用宽度中间省略的单行标签：完整内容进 tooltip，避免长提示撑宽布局。"""

    def __init__(self, text: str = "", parent=None):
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


class _LibraryPickerDialog(QDialog):
    """从资产库已采集作品中选择链接：最新在前，支持搜索与平台筛选。"""

    _DISPLAY_LIMIT = 300

    def __init__(self, parent, platform_key: str):
        super().__init__(parent)
        self.setWindowTitle("从库内选择作品")
        self.resize(1000, 640)
        self.setMinimumSize(680, 420)
        self.selected = None
        self.auto_start = False
        self._rows = []
        self._view_rows = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 8)
        top = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("搜索标题 / 作者 / 作品 ID / 链接")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._render)
        top.addWidget(self.search_edit, 1)
        self.platform_combo = QComboBox(self)
        self.platform_combo.addItem("全部平台", "")
        for key, name in _PLATFORMS:
            self.platform_combo.addItem(name, key)
        index = self.platform_combo.findData(platform_key)
        self.platform_combo.setCurrentIndex(index if index >= 0 else 0)
        self.platform_combo.currentIndexChanged.connect(self._render)
        top.addWidget(self.platform_combo)
        outer.addLayout(top)

        self.status_label = QLabel("正在读取库内作品…", self)
        self.status_label.setProperty("role", "caption")
        outer.addWidget(self.status_label)

        self.table = QTableWidget(0, 5, self)
        self.table.setHorizontalHeaderLabels(["平台", "标题", "作者", "发布时间", "链接"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.resizeSection(3, 130)
        header.resizeSection(4, 320)
        header.setHighlightSections(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setWordWrap(False)
        self._sorter = table_sort.install(self.table, rows=self._view_rows,
                                          skip_columns=(0, 2, 3, 4))
        self.table.doubleClicked.connect(self._double_clicked)
        outer.addWidget(self.table, 1)

        hint = QLabel("双击条目：自动抓取评论与弹幕（B站 / AcFun 支持弹幕）", self)
        hint.setProperty("role", "caption")
        outer.addWidget(hint)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("取消", self)
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        choose = QPushButton("选择", self)
        choose.setProperty("variant", "primary")
        choose.clicked.connect(self._accept_current)
        buttons.addWidget(choose)
        outer.addLayout(buttons)
        run_bg(self._load, self._loaded)

    def _load(self):
        from toolbox.asset_query import AssetQueryService
        return _library_candidates(AssetQueryService().entry_rows())

    def _loaded(self, rows, err):
        try:
            if err:
                self.status_label.setText(f"库内作品读取失败：{err}")
                return
            self._rows = rows or []
            self._render()
        except RuntimeError:
            pass

    def _filtered(self) -> list:
        keyword = self.search_edit.text().strip().lower()
        platform = self.platform_combo.currentData() or ""
        result = []
        for item in self._rows:
            if platform and item["platform"] != platform:
                continue
            if keyword:
                haystack = "\n".join((
                    item["title"], item["author"], item["video_id"], item["url"]))
                if keyword not in haystack.lower():
                    continue
            result.append(item)
        return result

    def _render(self, *_):
        rows = self._filtered()
        view = rows[:self._DISPLAY_LIMIT]
        self._view_rows[:] = view
        self.table.setRowCount(0)
        self.table.setRowCount(len(view))
        for row, item in enumerate(view):
            values = (item["platform_name"], item["title"], item["author"],
                      item["publish_time"], item["url"])
            for col, text in enumerate(values):
                cell = QTableWidgetItem(str(text))
                cell.setToolTip(str(text))
                if col in (0, 3):
                    cell.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, col, cell)
        self._sorter.reapply()
        self.table.resizeRowsToContents()
        if not self._rows:
            self.status_label.setText("库内暂无已采集作品")
        else:
            suffix = (f"，显示最新 {len(view)} 条，输入搜索缩小范围"
                      if len(rows) > len(view) else "")
            self.status_label.setText(f"共 {len(rows)} 条{suffix}")

    def _accept_current(self):
        row = self.table.currentRow()
        if 0 <= row < len(self._view_rows):
            self.selected = self._view_rows[row]
            self.accept()

    def _double_clicked(self, _index=None):
        """双击条目：接受选择并由评论页自动启动评论 + 弹幕抓取。"""
        self.auto_start = True
        self._accept_current()


class VideoCommentsPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self.videos = []          # [{id, desc, comments}]
        self.current_index = -1
        self._stop = False
        self._busy = False
        self._active = ""
        # 勾选状态按视频 ID 保存对象身份，筛选/排序/切换视频后仍保留
        self._checked: dict[str, set[int]] = {}
        self._syncing = False
        self._auto_danmaku_pending = False
        self._icons: list = []
        self.setStyleSheet(
            "QPushButton#videoCommentsMode:checked { background: palette(midlight); "
            "color: palette(link); border-color: palette(highlight); }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._build_fetch_card())
        layout.addWidget(self._build_filter_bar())
        layout.addWidget(self._build_output_card(), 1)

    # ===================== 布局片段 =====================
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

    @staticmethod
    def _icon_color(role: str = "button") -> str:
        pal = current_palette()
        if role == "primary":
            return pal.color(QPalette.ColorRole.HighlightedText).name()
        if role == "link":
            return pal.color(QPalette.ColorRole.Link).name()
        return pal.color(QPalette.ColorRole.ButtonText).name()

    def _icon_button(self, text: str, icon_name: str, variant: str = "secondary") -> QPushButton:
        btn = QPushButton(text)
        btn.setProperty("variant", variant)
        role = "primary" if variant == "primary" else "button"
        btn.setIcon(line_icon(icon_name, self._icon_color(role), 16))
        btn.setIconSize(QSize(16, 16))
        self._icons.append((btn, icon_name, role))
        return btn

    def on_theme_changed(self):
        for btn, name, role in self._icons:
            if btn is self.mode_btn and self.mode_btn.isChecked():
                role = "link"
            if btn is self.fetch_btn and self._active == "comments":
                name = "stop"
            elif btn is self.danmaku_btn and self._active == "danmaku":
                name = "stop"
            btn.setIcon(line_icon(name, self._icon_color(role), 16))

    def _build_fetch_card(self) -> QFrame:
        card = QFrame(self)
        card.setProperty("variant", "card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("抓取", card)
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        self.status_label = _ElidedLabel("选择平台，输入作品链接开始", card)
        self.status_label.setProperty("role", "caption")
        self.status_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        head.addWidget(self.status_label, 1)
        v.addLayout(head)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.platform_combo = QComboBox(card)
        for key, name in _PLATFORMS:
            self.platform_combo.addItem(name, key)
        self.platform_combo.setFixedWidth(92)
        self.platform_combo.setToolTip("评论来源平台")
        self.platform_combo.currentIndexChanged.connect(self._platform_changed)
        row1.addWidget(self.platform_combo)

        self.mode_btn = self._icon_button("视频", "swap")
        self.mode_btn.setObjectName("videoCommentsMode")
        self.mode_btn.setCheckable(True)
        self.mode_btn.setFixedWidth(80)
        self.mode_btn.toggled.connect(self._mode_changed)
        row1.addWidget(self.mode_btn)

        self.input_edit = QLineEdit(card)
        self.input_edit.setPlaceholderText(_PLACEHOLDERS[("douyin", False)])
        self.input_edit.setClearButtonEnabled(True)
        self.input_edit.returnPressed.connect(self.start_fetch)
        row1.addWidget(self.input_edit, 1)

        self.library_btn = self._icon_button("库内链接", "folder")
        self.library_btn.setToolTip("从已采集作品中选择链接（最新在前，支持搜索）")
        self.library_btn.clicked.connect(self.open_library_picker)
        row1.addWidget(self.library_btn)

        self.export_btn = self._icon_button("导出长图", "image")
        self.export_btn.setToolTip("勾选的评论导出为 PNG 长图（含头像与评论图片）")
        self.export_btn.clicked.connect(self.export_png)
        row1.addWidget(self.export_btn)
        self.save_btn = self._icon_button("保存原始数据", "save")
        self.save_btn.setToolTip("勾选的评论归档为 comments.json / comments.txt / 图片原图")
        self.save_btn.clicked.connect(self.save_raw)
        row1.addWidget(self.save_btn)
        self.danmaku_btn = self._icon_button("抓取弹幕", "download")
        self.danmaku_btn.setToolTip("抓取当前作品的公开弹幕（B站 / AcFun），保存到作品弹幕目录")
        self.danmaku_btn.clicked.connect(self._toggle_fetch_danmaku)
        self.danmaku_btn.setMinimumWidth(92)
        row1.addWidget(self.danmaku_btn)

        row1.addSpacing(4)
        self.fetch_btn = self._icon_button("抓取评论", "download", "primary")
        self.fetch_btn.setToolTip("抓取顶层评论及楼中楼回复（回车同效；抓取中点击停止）")
        self.fetch_btn.clicked.connect(self._toggle_fetch_comments)
        self.fetch_btn.setMinimumWidth(96)
        row1.addWidget(self.fetch_btn)
        v.addLayout(row1)

        self.author_row = QWidget(card)
        row2 = QHBoxLayout(self.author_row)
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)
        row2.addWidget(self._caption("视频"))
        self.video_combo = QComboBox(card)
        self.video_combo.setMinimumWidth(160)
        self.video_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.video_combo.setMinimumContentsLength(8)
        self.video_combo.setToolTip("已抓取的视频；切换即刷新下方评论")
        self.video_combo.currentIndexChanged.connect(self._video_switched)
        row2.addWidget(self.video_combo, 1)
        row2.addWidget(self._caption("视频数"))
        self.video_count_spin = QSpinBox(self.author_row)
        self.video_count_spin.setRange(1, 10)
        self.video_count_spin.setValue(3)
        self.video_count_spin.setFixedWidth(64)
        self.video_count_spin.setToolTip("抓取作者最新几个视频的评论")
        row2.addWidget(self.video_count_spin)
        row2.addWidget(self._caption("页数"))
        self.pages_spin = QSpinBox(self.author_row)
        self.pages_spin.setRange(1, 50)
        self.pages_spin.setValue(5)
        self.pages_spin.setFixedWidth(64)
        self.pages_spin.setToolTip("每个视频的顶层评论及每条评论的楼中楼分别最多抓取的页数")
        row2.addWidget(self.pages_spin)
        v.addWidget(self.author_row)
        self._mode_changed(False)
        self.fetch_progress = QProgressBar(card)
        self.fetch_progress.setRange(0, 0)
        self.fetch_progress.setTextVisible(False)
        self.fetch_progress.setAccessibleName("评论任务进度")
        self.fetch_progress.hide()
        v.addWidget(self.fetch_progress)
        return card

    def _build_filter_bar(self) -> QFrame:
        bar = QFrame(self)
        bar.setProperty("variant", "toolbar")
        h = QHBoxLayout(bar)
        h.setContentsMargins(12, 8, 12, 8)
        h.setSpacing(8)

        h.addWidget(self._caption("搜索"))
        self.kw_edit = QLineEdit(bar)
        self.kw_edit.setPlaceholderText("评论文本关键词")
        self.kw_edit.setClearButtonEnabled(True)
        self.kw_edit.setFixedWidth(180)
        self.kw_edit.textChanged.connect(self.apply_filter)
        h.addWidget(self.kw_edit)

        self.user_edit = QLineEdit(bar)
        self.user_edit.setPlaceholderText("昵称")
        self.user_edit.setClearButtonEnabled(True)
        self.user_edit.setFixedWidth(130)
        self.user_edit.textChanged.connect(self.apply_filter)
        h.addWidget(self.user_edit)

        self.image_combo = QComboBox(bar)
        for v, name in _IMAGE_MODES:
            self.image_combo.addItem(name, v)
        self.image_combo.setFixedWidth(96)
        self.image_combo.setToolTip("按评论是否带图筛选")
        self.image_combo.currentIndexChanged.connect(self.apply_filter)
        h.addWidget(self.image_combo)

        h.addWidget(self._caption("点赞 ≥"))
        self.likes_spin = QSpinBox(bar)
        self.likes_spin.setRange(0, 999999)
        self.likes_spin.setFixedWidth(96)
        self.likes_spin.setToolTip("只显示点赞数不低于该值的评论")
        self.likes_spin.valueChanged.connect(self.apply_filter)
        h.addWidget(self.likes_spin)

        h.addWidget(self._caption("排序"))
        self.sort_combo = QComboBox(bar)
        for v, name in _SORT_MODES:
            self.sort_combo.addItem(name, v)
        self.sort_combo.setFixedWidth(92)
        self.sort_combo.setToolTip("默认顺序 / 按点赞 / 按时间，表头点击也可排序")
        self.sort_combo.currentIndexChanged.connect(self.apply_filter)
        h.addWidget(self.sort_combo)

        reset_btn = self._icon_button("重置", "refresh")
        reset_btn.setToolTip("清空关键词、昵称、图片、点赞与排序条件")
        reset_btn.clicked.connect(self.reset_filter)
        h.addWidget(reset_btn)
        h.addStretch(1)
        return bar

    def _build_output_card(self) -> QFrame:
        card = QFrame(self)
        card.setProperty("variant", "card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(10)

        # 区块一：评论
        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("评论", card)
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        self.select_all_box = QCheckBox("全选当前列表", card)
        self.select_all_box.setToolTip("勾选或取消勾选当前视频筛选后的全部评论")
        self.select_all_box.clicked.connect(self._toggle_select_all)
        head.addWidget(self.select_all_box)
        head.addStretch(1)
        self.sel_label = self._caption("已选 0 条")
        head.addWidget(self.sel_label)
        self.count_label = self._caption("0 条")
        head.addWidget(self.count_label)
        v.addLayout(head)

        comment_rule = QLabel(
            "命名与输出：保存到「评论区/<平台>/<作品ID>/」，"
            "命中资产条目时归档到条目目录；"
            "原始数据为 <基础名>.json / .txt 与 _images/ 原图，长图为 <基础名>.png。"
            "基础名默认 comments，命中资产条目时为 <条目名>_comments，重名自动加序号。",
            card)
        comment_rule.setProperty("role", "caption")
        comment_rule.setWordWrap(True)
        comment_rule.setTextFormat(Qt.PlainText)
        v.addWidget(comment_rule)

        self.table = QTableWidget(0, 6, card)
        self.table.setHorizontalHeaderLabels(["选择", "用户", "评论内容", "点赞", "图", "时间"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.resizeSection(0, 46)
        for col in (3, 4):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.resizeSection(5, 110)
        header.setHighlightSections(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setWordWrap(True)
        # 表头点击排序（选择、图片数量列不参与，点赞/时间按数值解析）
        self._sorter = table_sort.install(self.table, skip_columns=(0, 4))
        # 排序会重建行（行高回到默认），排完按换行内容重算行高
        self.table.horizontalHeader().sectionClicked.connect(
            lambda _col: self.table.resizeRowsToContents())
        self.table.itemChanged.connect(self._item_changed)
        v.addWidget(self.table, 1)

        # 区块二：弹幕（与评论共用本页输出模块，单独成块）
        danmaku_head = QHBoxLayout()
        danmaku_head.setSpacing(6)
        danmaku_title = QLabel("弹幕", card)
        danmaku_title.setProperty("role", "sectionTitle")
        danmaku_head.addWidget(danmaku_title)
        danmaku_head.addWidget(self._caption("B站 / AcFun 公开作品弹幕"))
        danmaku_head.addStretch(1)
        self.danmaku_status = self._caption("尚未抓取当前作品弹幕")
        danmaku_head.addWidget(self.danmaku_status)
        self.danmaku_open_btn = self._icon_button("打开弹幕目录", "folder")
        self.danmaku_open_btn.setToolTip(
            "打开「作品弹幕」根目录，按平台 / 作品 ID 查看已抓取文件")
        self.danmaku_open_btn.clicked.connect(self._open_danmaku_dir)
        danmaku_head.addWidget(self.danmaku_open_btn)
        v.addLayout(danmaku_head)

        danmaku_rule = QLabel(
            "命名与输出：保存到「作品弹幕/<平台>/<作品ID>/」，文件为 "
            "弹幕_<作品ID>.json（平台、作品 ID、条数与原始记录）和 "
            "弹幕_<作品ID>.txt（每条一行 [时:分:秒.毫秒] 弹幕文本）；"
            "同一作品已有弹幕时提示已存在，不覆盖旧文件。",
            card)
        danmaku_rule.setProperty("role", "caption")
        danmaku_rule.setWordWrap(True)
        danmaku_rule.setTextFormat(Qt.PlainText)
        v.addWidget(danmaku_rule)
        return card

    # ===================== 平台 / 模式 / 状态 =====================

    def _platform(self) -> str:
        return self.platform_combo.currentData() or "douyin"

    def _be(self):
        return _BACKENDS[self._platform()]

    def _platform_changed(self, *_):
        self._mode_changed(self.mode_btn.isChecked())

    def _is_author(self) -> bool:
        return self.mode_btn.isChecked() and _AUTHOR_OK[self._platform()]

    def _mode_changed(self, checked):
        supported = _AUTHOR_OK[self._platform()]
        is_author = bool(checked) and supported
        self.mode_btn.setChecked(is_author)
        self.mode_btn.setText("作者" if is_author else "视频")
        self.mode_btn.setIcon(line_icon(
            "swap", self._icon_color("link" if is_author else "button"), 16))
        self.mode_btn.setToolTip(
            ("当前为作者模式，点击切换为视频模式" if is_author
             else "当前为视频模式，点击切换为作者模式") if supported
            else "当前平台仅支持视频模式")
        self.mode_btn.setEnabled(supported and not self._busy)
        self.author_row.setVisible(is_author)
        self.input_edit.setPlaceholderText(
            _PLACEHOLDERS[(self._platform(), is_author)])

    def _do_stop(self):
        self._stop = True
        if self._active == "comments":
            self.fetch_btn.setText("停止中…")
        elif self._active == "danmaku":
            self.danmaku_btn.setText("停止中…")

    def _set_busy(self, busy: bool, text: str = "", active: str = ""):
        self._busy = busy
        self._active = active if busy else ""
        self.fetch_progress.setVisible(busy)
        self.platform_combo.setEnabled(not busy)
        self.mode_btn.setEnabled(not busy and _AUTHOR_OK[self._platform()])
        self.video_combo.setEnabled(not busy)
        self.video_count_spin.setEnabled(not busy)
        self.pages_spin.setEnabled(not busy)
        comments_active = self._active == "comments"
        danmaku_active = self._active == "danmaku"
        self.fetch_btn.setEnabled(not busy or comments_active)
        self.fetch_btn.setText("停止" if comments_active else "抓取评论")
        self.fetch_btn.setIcon(line_icon(
            "stop" if comments_active else "download",
            self._icon_color("primary"), 16))
        self.danmaku_btn.setEnabled(not busy or danmaku_active)
        self.danmaku_btn.setText("停止" if danmaku_active else "抓取弹幕")
        self.danmaku_btn.setIcon(line_icon(
            "stop" if danmaku_active else "download",
            self._icon_color("button"), 16))
        self.export_btn.setEnabled(not busy)
        self.save_btn.setEnabled(not busy)
        self.library_btn.setEnabled(not busy)
        self.select_all_box.setEnabled(not busy)
        if text:
            self.status_label.setText(text)

    def _say(self, text: str):
        post_to_main(self.status_label.setText, text)

    # ===================== 库内链接 =====================

    def open_library_picker(self):
        """从资产库已采集作品选择链接；最新在前，支持搜索。"""
        if self._busy:
            return
        dialog = _LibraryPickerDialog(self, self._platform())
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.selected:
            return
        item = dialog.selected
        key = _ASSET_PLATFORM_KEYS.get(item["platform"], item["platform"])
        index = self.platform_combo.findData(key)
        if index >= 0:
            self.platform_combo.setCurrentIndex(index)
        self.input_edit.setText(item["url"] or item["video_id"])
        self.status_label.setText(f"已选择：{item['title']}（{item['platform_name']}）")
        if getattr(dialog, "auto_start", False):
            self._start_auto_pipeline()

    def _start_auto_pipeline(self):
        """库内双击：先抓评论，成功后自动抓 B站/AcFun 弹幕。"""
        self._auto_danmaku_pending = self._platform() in ("bili", "acfun")
        self.start_fetch()
        if not self._busy and self._auto_danmaku_pending:
            self._auto_danmaku_pending = False

    # ===================== 抓取 =====================

    def _toggle_fetch_comments(self):
        if self._busy:
            if self._active == "comments":
                self._do_stop()
            return
        self.start_fetch()

    def _toggle_fetch_danmaku(self):
        if self._busy:
            if self._active == "danmaku":
                self._do_stop()
            return
        self.fetch_danmaku()

    def fetch_danmaku(self):
        """抓取当前输入作品的公开弹幕（B站 / AcFun），其余平台明确提示。"""
        if self._busy:
            return
        raw = self.input_edit.text().strip()
        if not raw:
            self.status_label.setText("请先输入作品链接")
            return
        kind, vid = self._be().parse_input(raw)
        if not kind or not vid:
            self.status_label.setText("无法识别输入（需单个作品链接/ID）")
            return
        if self._is_author():
            self.status_label.setText("弹幕抓取仅支持单个作品，请切换为视频模式")
            return
        if not vd.supported(self._platform()):
            self.status_label.setText("该平台暂未提供作品弹幕接口")
            return
        self._stop = False
        self._set_busy(True, "抓取弹幕中...", active="danmaku")

        def progress(msg, cur=0, total=0):
            self._say(str(msg))

        def work():
            return vd.fetch_for(self._platform(), vid,
                                pages=self.pages_spin.value(),
                                progress=progress,
                                should_stop=lambda: self._stop)

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"弹幕抓取失败：{err}")
                return
            if not result or not result.get("supported"):
                self.status_label.setText(
                    (result or {}).get("reason") or "该平台暂未提供作品弹幕接口")
                return
            count = int(result.get("count") or 0)
            self.status_label.setText(
                f"弹幕已保存 {count} 条：{result.get('dir') or ''}")
            self.danmaku_status.setText(f"已抓取 {count} 条")
            self.app.toast(f"弹幕已保存 {count} 条", "success")
            try:
                os.startfile(str(result.get("dir") or ""))
            except Exception:
                pass

        run_bg(work, done)

    def start_fetch(self):
        if self._busy:
            return
        be = self._be()
        content_name = "微博" if self._platform() == "weibo" else "视频"
        raw = self.input_edit.text().strip()
        if not raw:
            self.status_label.setText("请先输入作品链接或作者主页链接")
            return
        kind, vid = be.parse_input(raw)
        if not kind:
            self.status_label.setText("无法识别输入（需作品链接/ID）")
            return

        is_author = self._is_author()
        if kind == "sec_uid" and not is_author:
            self.status_label.setText("作者主页链接请切换为作者模式后抓取")
            return
        if is_author and kind != "sec_uid":
            self.status_label.setText("作者模式请输入作者主页链接或 sec_uid")
            return
        self._stop = False
        self._set_busy(True, "抓取中...", active="comments")
        self.videos = []
        self.current_index = -1
        self.video_combo.clear()
        self.table.setRowCount(0)
        pages = self.pages_spin.value() if is_author else 5
        count = self.video_count_spin.value() if is_author else 1
        source_url = raw if self._platform() == "xiaohongshu" else ""

        def progress(msg, cur=0, total=0):
            self._say(f"{msg}")

        def video_info(ident):
            if self._platform() == "xiaohongshu":
                return be.fetch_video_info(ident, source_url=source_url)
            return be.fetch_video_info(ident)

        def work():
            # plan 元素: (fetch_id, desc, ctype)。ctype=None 用各后端默认
            # （视频路径）；仅 B 站 fetch_comments 支持 ctype（动态评论坐标）
            active_kind, active_vid = kind, vid
            if kind in ("short", "vshort"):
                self._say("解析短链...")
                active_vid = be.resolve_short(vid)
                active_kind = "photo" if self._platform() == "kuaishou" else "note"
            if active_kind == "sec_uid":
                self._say("获取作者视频列表...")
                targets = be.fetch_author_videos(active_vid, count)
                if not targets:
                    raise RuntimeError("未获取到作者视频列表（链接无效或被风控拦截）")
                plan = [(vid2, desc, None) for vid2, desc in targets]
            elif active_kind == "dynamic":
                # B站动态（t.bilibili.com/{id} / opus/{id}）：详情预检拿权威
                # 评论坐标——图文/转发动态的评论挂相簿（type=1/11）或源动态下，
                # 只有纯文字动态才是 type=17 + 动态 ID 本身
                self._say("校验动态...")
                vinfo = be.fetch_dynamic_info(active_vid)
                if not vinfo.get("exists") and not vinfo.get("unknown"):
                    raise RuntimeError(f"动态不存在（ID {active_vid}），请检查链接是否完整")
                if vinfo.get("unknown"):
                    self._say("动态预检被风控跳过，直接尝试抓取评论...")
                plan = [(vinfo.get("comment_id") or active_vid,
                         vinfo.get("desc") or "",
                         vinfo.get("comment_type") or 17)]
            else:
                # 预检视频存在性（风控误判时不阻断，直接尝试抓评论）
                self._say(f"校验{content_name}...")
                vinfo = video_info(active_vid)
                if not vinfo.get("exists") and not vinfo.get("unknown"):
                    raise RuntimeError(f"{content_name}不存在（ID {active_vid}），请检查链接是否完整")
                if vinfo.get("unknown"):
                    self._say(f"{content_name}详情暂不可确认，继续尝试抓取评论...")
                plan = [(active_vid, vinfo.get("desc") or "", None)]
            results = []
            for i, (fetch_id, desc, ctype) in enumerate(plan):
                if self._stop:
                    break
                self._say(f"{content_name} {i + 1}/{len(plan)}：{desc or fetch_id}")
                kwargs = {"pages": pages, "progress": progress,
                          "should_stop": lambda: self._stop}
                if ctype is not None:
                    kwargs["ctype"] = ctype
                if self._platform() == "xiaohongshu":
                    kwargs["source_url"] = source_url
                comments = be.fetch_comments(fetch_id, **kwargs)
                # 展示/导出目录用用户输入的动态 ID（fetch_id 可能是相簿 ID）
                display_id = active_vid if active_kind == "dynamic" else fetch_id
                results.append({"id": str(display_id), "desc": desc,
                               "comments": comments})
            return results

        def done(result, err):
            auto_danmaku = self._auto_danmaku_pending
            self._auto_danmaku_pending = False
            self._set_busy(False)
            if err:
                self.status_label.setText(f"{err}")
                if auto_danmaku:
                    self.fetch_danmaku()
                return
            self.videos = result or []
            if not self.videos:
                self.status_label.setText(
                    "已取消（已保留 0 条评论）" if self._stop
                    else "未抓取到评论，请检查作品链接或稍后重试")
                if auto_danmaku:
                    self.fetch_danmaku()
                return
            # 新抓取结果默认全选，保留旧版“导出全部”的顺手操作；可逐条取消
            self._checked = {str(v["id"]): {id(c) for c in v["comments"]}
                             for v in self.videos}
            self.video_combo.blockSignals(True)
            self.video_combo.clear()
            for v in self.videos:
                self.video_combo.addItem(
                    f"{v['desc'] or v['id']}（{len(v['comments'])} 条）")
            self.video_combo.blockSignals(False)
            self.video_combo.setCurrentIndex(0)
            self.current_index = 0
            self.apply_filter()
            total = sum(len(v["comments"]) for v in self.videos)
            n_img = sum(len(be.image_urls(c))
                        for v in self.videos for c in v["comments"])
            replies = sum(bool(c.get("is_reply"))
                          for v in self.videos for c in v["comments"])
            warnings = list(dict.fromkeys(
                message for v in self.videos
                for message in getattr(v["comments"], "warnings", ())))
            cancelled = self._stop or any(
                getattr(v["comments"], "cancelled", False) for v in self.videos)
            plat = _PLATFORM_NAMES[self._platform()]
            counts = (f"{plat} · {len(self.videos)} 个作品 / {total} 条评论"
                      f"（楼中楼 {replies} 条）/ {n_img} 张图片")
            if cancelled:
                status = f"已取消（已保留 {total} 条评论，楼中楼 {replies} 条）"
            elif warnings:
                status = f"部分结果 · {counts}"
            elif total == 0:
                status = f"0 条评论：该{content_name}暂无可见评论"
            else:
                status = f"已完成 · {counts}"
            if warnings:
                status += " · " + "；".join(warnings)
            self.status_label.setText(status)
            if auto_danmaku:
                self.fetch_danmaku()

        run_bg(work, done)

    # ===================== 表格渲染 / 筛选 =====================

    def _current_video(self) -> dict | None:
        if 0 <= self.current_index < len(self.videos):
            return self.videos[self.current_index]
        return None

    def _filtered_comments(self, v: dict) -> list:
        return self._be().filter_comments(
            v["comments"],
            keyword=self.kw_edit.text(),
            user=self.user_edit.text(),
            image_mode=self.image_combo.currentData(),
            min_likes=self.likes_spin.value(),
            sort_by=self.sort_combo.currentData(),
        )

    def _video_switched(self, index):
        self.current_index = index
        self.apply_filter()

    def _item_changed(self, item):
        """表格复选框变化 → 更新当前视频的选择集。"""
        if self._syncing or item is None or item.column() != 0:
            return
        v = self._current_video()
        if not v:
            return
        comment_id = item.data(Qt.UserRole)
        if comment_id is None:
            return
        selected = self._checked.setdefault(str(v["id"]), set())
        if item.checkState() == Qt.Checked:
            selected.add(int(comment_id))
        else:
            selected.discard(int(comment_id))
        self._sync_selection_ui()

    def _toggle_select_all(self, _checked=False):
        """全选/取消全选当前筛选结果（保留其它筛选下已勾选的条目）。"""
        v = self._current_video()
        if not v:
            return
        comments = self._filtered_comments(v)
        selected = self._checked.setdefault(str(v["id"]), set())
        mark = len([c for c in comments if id(c) in selected]) < len(comments)
        self._syncing = True
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is None:
                    continue
                item.setCheckState(Qt.Checked if mark else Qt.Unchecked)
                comment_id = item.data(Qt.UserRole)
                if comment_id is not None:
                    if mark:
                        selected.add(int(comment_id))
                    else:
                        selected.discard(int(comment_id))
        finally:
            self._syncing = False
        self._sync_selection_ui()

    def _sync_selection_ui(self):
        v = self._current_video()
        total = len(v["comments"]) if v else 0
        selected = len(self._checked.get(str(v["id"]), set())) if v else 0
        self.sel_label.setText(
            f"已选 {selected}/{total} 条" if total else "已选 0 条")
        rows = self.table.rowCount()
        checked_rows = sum(
            1 for row in range(rows)
            if (self.table.item(row, 0) is not None
                and self.table.item(row, 0).checkState() == Qt.Checked))
        self.select_all_box.blockSignals(True)
        self.select_all_box.setChecked(bool(rows) and checked_rows == rows)
        self.select_all_box.blockSignals(False)

    def _selected_comments(self, v: dict) -> list:
        """当前视频所有已勾选评论（跨筛选保留，按原始顺序导出）。"""
        selected = self._checked.get(str(v["id"]), set())
        return [c for c in v["comments"] if id(c) in selected]

    def apply_filter(self, *_):
        v = self._current_video()
        if not v:
            self.table.setRowCount(0)
            self.count_label.setText("0 条")
            self.sel_label.setText("已选 0 条")
            self.select_all_box.setChecked(False)
            return
        be = self._be()
        comments = self._filtered_comments(v)
        selected = self._checked.get(str(v["id"]), set())
        self._syncing = True
        try:
            self.table.setRowCount(len(comments))
            for i, c in enumerate(comments):
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                               | Qt.ItemIsSelectable)
                check.setCheckState(
                    Qt.Checked if id(c) in selected else Qt.Unchecked)
                check.setData(Qt.UserRole, id(c))
                check.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(i, 0, check)
                n_img = len(be.image_urls(c))
                likes = be.comment_likes(c)
                items = [
                    be.comment_user(c),
                    be.comment_text(c).replace("\n", ""),
                    str(likes) if likes else "",
                    str(n_img) if n_img else "",
                    be.comment_time(c),
                ]
                for col, text in enumerate(items, start=1):
                    it = QTableWidgetItem(text)
                    if col in (3, 4):
                        it.setTextAlignment(Qt.AlignCenter)
                    self.table.setItem(i, col, it)
        finally:
            self._syncing = False
        self._sorter.apply()
        self.table.resizeRowsToContents()
        if v["comments"]:
            self.count_label.setText(
                f"筛选后 {len(comments)}/{len(v['comments'])} 条")
        self._sync_selection_ui()

    def reset_filter(self):
        self.kw_edit.clear()
        self.user_edit.clear()
        self.image_combo.setCurrentIndex(0)
        self.likes_spin.setValue(0)
        self.sort_combo.setCurrentIndex(0)

    # ===================== 导出 =====================

    def _export_dir(self):
        from toolbox.config_manager import get_export_subdir
        return get_export_subdir("video_comments")

    def _danmaku_root_dir(self) -> Path:
        """作品弹幕导出根目录；只解析，不创建。"""
        from toolbox.config_manager import export_category_path, get_export_dir_readonly
        return export_category_path("video_danmaku", get_export_dir_readonly())

    def _open_danmaku_dir(self):
        root = self._danmaku_root_dir()
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.status_label.setText(f"打开弹幕目录失败：{exc}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(root))):
            self.status_label.setText(f"打开弹幕目录失败：{root}")

    def _layered_dir(self, video_id: str):
        """无资产条目时的兼容目录：评论区/{平台}/{视频ID}。"""
        plat = _PLATFORM_DIRS.get(self._platform(), self._platform())
        return self._export_dir() / plat / str(video_id)

    def _output_target(self, v: dict):
        """优先归档到资产库对应数据条目目录；找不到条目才用兼容目录。"""
        try:
            from toolbox.asset_query import AssetQueryService
            entry = AssetQueryService().entry_for(self._platform(), v["id"])
        except Exception:
            entry = None
        if entry:
            return Path(entry["dir"]), f"{entry['stem']}_comments"
        return self._layered_dir(v["id"]), "comments"

    _MAX_BATCH_ITEMS = 200
    _MAX_BATCH_IMAGES = 200
    _MAX_BATCH_TEXT = 1_200_000

    def _scope_text(self, v: dict, comments: list) -> str:
        total = len(v["comments"])
        visible = len(self._filtered_comments(v))
        text = (f"全部 {total} 条" if len(comments) == total
                else f"已勾选 {len(comments)}/{total} 条")
        if visible != len(comments):
            text += f"，当前筛选显示 {visible} 条"
        return text

    def _comment_batches(self, comments: list) -> list:
        """按图片数 / 文本量分批，保持评论原顺序，避免单次导出超限。"""
        be = self._be()
        batches, current = [], []
        images = chars = 0
        for comment in comments:
            try:
                urls = be.image_urls(comment) or []
                avatar = be.avatar_url(comment) or ""
            except Exception:
                urls, avatar = [], ""
            image_cost = len(urls) + (1 if avatar else 0)
            try:
                char_cost = sum(
                    len(str(value).encode("utf-8")) for value in
                    (be.comment_user(comment), be.comment_text(comment),
                     be.comment_extra(comment))) + 64
            except Exception:
                char_cost = 64
            if current and (len(current) >= self._MAX_BATCH_ITEMS
                            or images + image_cost > self._MAX_BATCH_IMAGES
                            or chars + char_cost > self._MAX_BATCH_TEXT):
                batches.append(current)
                current, images, chars = [], 0, 0
            current.append(comment)
            images += image_cost
            chars += char_cost
        if current:
            batches.append(current)
        return batches

    def _unique_comment_base(self, out_dir: Path, base: str) -> str:
        def available(name: str) -> bool:
            return (not any((out_dir / f"{name}{ext}").exists()
                            for ext in (".json", ".txt", ".png"))
                    and not (out_dir / f"{name}_images").exists())

        if available(base):
            return base
        for index in range(2, 1000):
            candidate = f"{base}_{index}"
            if available(candidate):
                return candidate
        return f"{base}_{os.getpid()}"

    def export_png(self):
        v = self._current_video()
        if not v:
            self.status_label.setText("请先抓取评论")
            return
        comments = self._selected_comments(v)
        if not comments:
            self.status_label.setText("请先勾选要导出的评论")
            return
        scope = self._scope_text(v, comments)
        desc_parts = []
        if self.kw_edit.text().strip():
            desc_parts.append(f"关键词「{self.kw_edit.text().strip()}」")
        if self.user_edit.text().strip():
            desc_parts.append(f"昵称「{self.user_edit.text().strip()}」")
        if self.image_combo.currentData() != "all":
            desc_parts.append(_IMAGE_NAMES[self.image_combo.currentData()])
        if self.likes_spin.value():
            desc_parts.append(f"点赞≥{self.likes_spin.value()}")
        if self.sort_combo.currentData() != "default":
            desc_parts.append(f"按{_SORT_NAMES[self.sort_combo.currentData()]}排序")
        filter_desc = "、".join(desc_parts) if desc_parts else "未筛选"
        meta = {
            "platform": _PLATFORM_NAMES[self._platform()],
            "video_desc": v["desc"] or v["id"],
            "filter_desc": f"{filter_desc}；导出范围：{scope}；按原顺序",
            "stats": {"total": len(comments)},
        }
        out_dir, basename = self._output_target(v)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.status_label.setText("导出失败：无法创建评论归档目录")
            return
        batches = self._comment_batches(comments)
        self._set_busy(
            True, f"导出长图中：{scope}，共 {len(batches)} 个批次（按原顺序）...")

        def progress(msg, cur=0, total=0):
            self._say(f"{msg}")

        def work():
            paths, errors, done_count = [], [], 0
            for index, batch in enumerate(batches, 1):
                batch_base = basename if len(batches) == 1 else f"{basename}_{index}"
                batch_base = self._unique_comment_base(out_dir, batch_base)
                meta_i = dict(meta)
                if len(batches) > 1:
                    meta_i["filter_desc"] = (
                        f"{meta['filter_desc']}；批次 {index}/{len(batches)}")
                try:
                    path = self._be().export_comments_png(
                        batch, meta_i, out_dir / f"{batch_base}.png",
                        progress=progress)
                except Exception as exc:
                    errors.append(f"第 {index} 批：{exc}")
                    break
                paths.append(str(path))
                done_count += len(batch)
            return {"paths": paths, "errors": errors,
                    "done": done_count, "batches": len(batches)}

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"导出失败：{err}")
                return
            result = result or {}
            paths = result.get("paths") or []
            errors = result.get("errors") or []
            done_count = int(result.get("done") or 0)
            if errors:
                self.status_label.setText(
                    f"导出未完成：成功 {done_count}/{len(comments)} 条，"
                    f"共 {len(paths)} 张；{errors[0]}")
                self.app.toast(f"评论区长图部分失败：{errors[0]}", "warning")
                return
            self.status_label.setText(
                f"已导出 {len(comments)} 条评论（{scope}），共 {len(paths)} 张，"
                "按原顺序保存")
            self.app.toast(
                f"评论区长图已导出：{len(comments)} 条 / {len(paths)} 张（{scope}）",
                "success")
            try:
                os.startfile(str(paths[0]) if len(paths) == 1 else str(out_dir))
            except Exception:
                pass

        run_bg(work, done)

    def save_raw(self):
        v = self._current_video()
        if not v:
            self.status_label.setText("请先抓取评论")
            return
        comments = self._selected_comments(v)
        if not comments:
            self.status_label.setText("请先勾选要归档的评论")
            return
        scope = self._scope_text(v, comments)
        out, basename = self._output_target(v)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.status_label.setText("保存失败：无法创建评论归档目录")
            return
        batches = self._comment_batches(comments)
        self._set_busy(
            True, f"保存原始数据中：{scope}，共 {len(batches)} 个批次（按原顺序）...")
        # 下载浮窗（主线程创建；评论图片 4 线程并发下载）
        from gui_qt.download_float import get_float
        card = get_float().add_batch("评论区图片")

        def progress(msg, cur=0, total=0):
            self._say(f"{msg}")

        def work():
            total = images = downloaded = 0
            errors = []
            for index, batch in enumerate(batches, 1):
                batch_base = basename if len(batches) == 1 else f"{basename}_{index}"
                batch_base = self._unique_comment_base(out, batch_base)
                try:
                    stats = self._be().save_raw(
                        batch, out, progress=progress,
                        task_event=card.handle_event, threads=4,
                        basename=batch_base)
                except Exception as exc:
                    errors.append(f"第 {index} 批：{exc}")
                    break
                total += int(stats.get("comments") or 0)
                images += int(stats.get("images") or 0)
                downloaded += int(stats.get("downloaded") or 0)
            return {"comments": total, "images": images,
                    "downloaded": downloaded, "errors": errors,
                    "batches": len(batches)}

        def done(stats, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"保存失败：{err}")
                card.finish(f"保存失败: {str(err)[:50]}")
                return
            stats = stats or {}
            errors = stats.get("errors") or []
            total = int(stats.get("comments") or 0)
            if errors:
                self.status_label.setText(
                    f"保存未完成：成功 {total}/{len(comments)} 条；{errors[0]}")
                card.finish(f"部分失败: {str(errors[0])[:50]}")
                self.app.toast(f"评论原始数据部分失败：{errors[0]}", "warning")
                return
            self.status_label.setText(
                f"已保存 {total} 条评论 / {stats.get('downloaded', 0)}/"
                f"{stats.get('images', 0)} 张图片（{scope}，共 {len(batches)} 个批次，"
                "按原顺序）")
            card.finish(f"图片 {stats.get('downloaded', 0)}/{stats.get('images', 0)}")
            self.app.toast(
                f"评论区原始数据已保存：{total} 条 / 图片 "
                f"{stats.get('downloaded', 0)}/{stats.get('images', 0)}（{scope}）",
                "success")
            try:
                os.startfile(str(out))
            except Exception:
                pass

        run_bg(work, done)

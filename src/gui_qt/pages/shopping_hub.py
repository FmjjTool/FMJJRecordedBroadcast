"""购物解析合并页：一个输入框，在勾选平台内自动识别并解析。

- 全页只有一份输入框，平台范围外置多选，默认全部勾选。
- 识别规则：
    淘宝      taobao.com / tmall.com / tb.cn / 淘口令
    抖音商城  v.douyin.com / haohuo.jinritemai.com / douyin.com / 【抖音商城】分享文案
    B站小店   b23.tv / mall.bilibili.com / space.bilibili.com / 纯数字 UID
    闲鱼      goofish.com 商品链接或关键词；由「获取」自动判断
- 识别后只切换数据来源，共用同一张结果表、详情、预览和操作组；
  原页面只作为不可见的既有行为桥，落盘目录与导出格式不变：
    download/淘宝商品/ · download/抖音商品/ · download/B站小店/ · download/闲鱼商品/
- 一次只解析一个平台：混合粘贴时按「首个勾选且识别出的平台」解析，其余条数在提示里说明；
  抖音本身就支持一行一条批量解析。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QVBoxLayout,
)

from gui_qt.pages.base import BasePage
from gui_qt.pages.bili_shop_page import BiliShopPage
from gui_qt.pages.douyin_shop_page import DouyinShopPage
from gui_qt.pages.shopping_page import ShoppingPage
from gui_qt.pages.shopping_results_view import ShoppingResultsView
from gui_qt.pages.xianyu_shop_page import XianyuShopPage
from toolbox.shopping_parse import (
    PLATFORM_LABELS, SHOPPING_PLATFORM_OPTIONS, group_shopping_input,
    plan_shopping_parse,
)


class ShoppingHubPage(BasePage):
    """购物解析合并页：单输入框、自动识别、唯一共享结果视图。"""

    def __init__(self, app):
        super().__init__(app)
        self._panels = {}
        self.platform_checks = {}
        self._syncing_controls = False
        self._active_key = "taobao"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        top = QFrame()
        top.setProperty("variant", "toolbar")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 12, 12, 12)
        tv.setSpacing(8)

        self.input_edit = QPlainTextEdit()
        self.input_edit.setPlaceholderText(
            "粘贴店铺 / 商品链接或分享文案，自动识别已勾选平台（抖音一行一条）\n"
            "B站小店支持 UP主 UID；搜索闲鱼可直接输入周边关键词")
        self.input_edit.setFixedHeight(60)
        self.input_edit.setTabChangesFocus(True)
        self.input_edit.installEventFilter(self)
        self.input_edit.textChanged.connect(self._update_hint)
        tv.addWidget(self.input_edit)

        platforms_row = QHBoxLayout()
        platforms_row.setSpacing(8)
        platforms_row.addWidget(QLabel("平台范围"))
        for key, label in SHOPPING_PLATFORM_OPTIONS:
            check = QCheckBox(label)
            check.setChecked(True)
            check.setObjectName(f"shoppingPlatform_{key}")
            check.setToolTip(f"仅解析已勾选平台的链接；取消后不请求{label}")
            check.toggled.connect(self._platforms_changed)
            self.platform_checks[key] = check
            platforms_row.addWidget(check)
        platforms_row.addStretch(1)
        tv.addLayout(platforms_row)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.default_label = QLabel("留空获取")
        self.default_box = QComboBox()
        self.default_box.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.default_box.setAccessibleName("留空时获取的内容")
        self.default_box.currentIndexChanged.connect(self._default_changed)
        row.addWidget(self.default_label)
        row.addWidget(self.default_box)
        self.parse_btn = QPushButton("获取")
        self.parse_btn.setProperty("variant", "primary")
        self.parse_btn.clicked.connect(self._search_or_parse)

        self.hint_label = QLabel()
        self.hint_label.setTextFormat(Qt.PlainText)
        self.hint_label.setWordWrap(True)
        row.addWidget(self.hint_label, 1)
        row.addWidget(self.parse_btn)
        tv.addLayout(row)
        layout.addWidget(top)

        # 原页面不再加入可见布局，仅复用既有交互回调和来源模型。
        self.taobao_page = ShoppingPage(app)
        self.douyin_page = DouyinShopPage(app)
        self.bili_page = BiliShopPage(app)
        self.xianyu_page = XianyuShopPage(app)
        for key, page in (("taobao", self.taobao_page),
                          ("douyin", self.douyin_page),
                          ("bili", self.bili_page),
                          ("xianyu", self.xianyu_page)):
            page.embed_input()
            page.setParent(self)
            page.hide()
            self._panels[key] = page
            # 各子页在解析、详情和导出期间均禁用自己的解析按钮。
            # 监听显式禁用状态即可同步外置筛选，不增加第二套任务状态。
            page.parse_btn.installEventFilter(self)
        from tracker.config import BILIBILI_MID
        self._defaults = {
            "taobao": ("淘宝 · 默认店铺", self.taobao_page.DEFAULT_SHOP_URL),
            "bili": (f"B站小店 · {BILIBILI_MID}", BILIBILI_MID),
            "xianyu": ("闲鱼 · 封茗囧菌 周边", "封茗囧菌 周边"),
        }
        self.douyin_page.default_links_changed.connect(self._douyin_default)
        self.sort_label = QLabel("来源排序")
        self.source_sort = QComboBox()
        self.source_sort.setMinimumWidth(100)
        for index in range(self.bili_page.sort_box.count()):
            self.source_sort.addItem(self.bili_page.sort_box.itemText(index),
                                     self.bili_page.sort_box.itemData(index))
        self.source_sort.currentIndexChanged.connect(self.bili_page.sort_box.setCurrentIndex)
        self.source_sort.setToolTip("B站小店请求排序；其他平台沿用来源顺序")
        platforms_row.addWidget(self.sort_label)
        platforms_row.addWidget(self.source_sort)
        self.results = ShoppingResultsView(self._panels, PLATFORM_LABELS, self)
        row.addWidget(self.results.save_btn)
        row.addWidget(self.results.share_btn)
        for button in (self.parse_btn, self.results.save_btn, self.results.share_btn):
            button.setMinimumSize(84, self.parse_btn.sizeHint().height())
        self.table = self.results.table
        layout.addWidget(self.results, 1)
        from gui_qt.item_share_job import ItemShareJob
        self._share_job = ItemShareJob(self, self.results.share_layout, self._set_share_busy)
        self.results.share_requested.connect(self._share_products)
        self._platforms_changed()

    def _plan(self):
        """预览和提交共用同一份输入，空白时才使用当前勾选范围内的默认值。"""
        selected = self._selected_platforms()
        if not selected:
            raise ValueError("请至少勾选一个平台")
        text = self.input_edit.toPlainText().strip()
        if not text:
            key = self.default_box.currentData()
            if key not in selected or key not in self._defaults:
                raise ValueError("请粘贴抖音商城商品链接或分享文案")
            text = self._defaults[key][1]
        if ("xianyu" in selected and "://" not in text
                and not any(group_shopping_input(text, selected)["groups"].values())):
            if len(text) > 100 or "\n" in text:
                raise ValueError("请输入一行不超过 100 字的闲鱼关键词")
            return {"platform": "xianyu", "text": text, "search": True, "summary": "闲鱼关键词搜索"}
        return plan_shopping_parse(text, selected)

    def _search_or_parse(self):
        if any(self._panel_busy(page) for page in self._panels.values()):
            return
        try:
            plan = self._plan()
        except ValueError as exc:
            self._set_hint(str(exc), warn=True)
            return
        self._activate(plan["platform"])
        if plan.get("search"):
            self.xianyu_page.submit_search(plan["text"])
        else:
            self._panels[plan["platform"]].submit_text(plan["text"])
        self._sync_platform_controls()

    def _update_hint(self):
        blank = not self.input_edit.toPlainText().strip()
        defaults = blank and self.default_box.count() > 0
        self.default_label.setVisible(defaults)
        self.default_box.setVisible(defaults)
        try:
            plan = self._plan()
        except ValueError as exc:
            self._set_hint(str(exc), warn=True)
            key = None
        else:
            key = plan["platform"]
            self._set_hint("" if blank else plan["summary"])
        self.source_sort.setVisible(key == "bili")
        self.sort_label.setVisible(key == "bili")

    def _selected_platforms(self):
        return [key for key, check in self.platform_checks.items() if check.isChecked()]

    def _activate(self, key):
        """切换来源数据，结果控件与操作组始终为同一份。"""
        self._share_job.panel.hide()
        self._active_key = key
        self.results.bind(key)

    def _panel_busy(self, page):
        job = getattr(self, "_share_job", None)
        return bool(job and job.running) or page.parse_btn.testAttribute(Qt.WA_ForceDisabled)

    def _set_share_busy(self, busy):
        self.results.set_share_busy(busy)
        self._sync_platform_controls()

    def _share_products(self):
        if not self.results.selection_available():
            return
        from toolbox.item_share import ShareRequest
        page = self._panels[self._active_key]
        key = self._active_key
        if key == "taobao":
            shop = page._shop.shop_name if page._shop else ""
            if page._detail is not None:
                requests = [ShareRequest(key, page._detail)]
            else:
                requests = [ShareRequest(key, product, page._detail_cache.get(product.item_id), shop)
                            for product in page.selected_products()]
        elif key == "xianyu":
            requests = [ShareRequest(key, record) for record in page.selected_products()]
        else:
            shop = page._shop.name if key == "bili" and page._shop else ""
            requests = [ShareRequest(key, product, shop_name=shop) for product in page.selected_products()]
        self._share_job.start(requests)

    def _douyin_default(self, links):
        # 仅复用本页成功的商品分享链接，不持久化原文或展示链接参数。
        if links:
            self._defaults["douyin"] = ("抖音商城 · 上次商品", links)
        else:
            self._defaults.pop("douyin", None)
        self._platforms_changed()
        if links:
            self.default_box.setCurrentIndex(self.default_box.findData("douyin"))

    def _default_changed(self):
        key = self.default_box.currentData()
        if key and not self.input_edit.toPlainText().strip() and key != self._active_key:
            self._activate(key)
        self._update_hint()

    def _platforms_changed(self):
        current = self.default_box.currentData()
        with QSignalBlocker(self.default_box):
            self.default_box.clear()
            for key in self._selected_platforms():
                if key in self._defaults:
                    label, value = self._defaults[key]
                    self.default_box.addItem(label, key)
                    if key == "taobao":
                        self.default_box.setItemData(self.default_box.count() - 1, value, Qt.ToolTipRole)
            self.default_box.setCurrentIndex(max(0, self.default_box.findData(current)))
        self._sync_platform_controls()
        self._default_changed()

    def _sync_platform_controls(self):
        if self._syncing_controls:
            return
        self._syncing_controls = True
        try:
            selected = self._selected_platforms()
            busy = any(self._panel_busy(page) for page in self._panels.values())
            self.parse_btn.setEnabled(not busy and bool(selected))
            self.input_edit.setReadOnly(busy)
            for check in self.platform_checks.values():
                check.setEnabled(not busy)
            for key, page in self._panels.items():
                page.setEnabled(key in selected)
            if hasattr(self, "results"):
                self.results.set_platforms(selected)
                self.source_sort.setEnabled(not busy and "bili" in selected)
                self.default_box.setEnabled(not busy)
        finally:
            self._syncing_controls = False

    def eventFilter(self, watched, event):
        if (watched is self.input_edit and event.type() == QEvent.KeyPress
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)
                and (event.modifiers() & Qt.ControlModifier or
                     (not self.input_edit.toPlainText().strip() and not event.modifiers()))):
            self.parse_btn.click()
            return True
        if event.type() == QEvent.EnabledChange and any(
                watched is page.parse_btn for page in self._panels.values()):
            self._sync_platform_controls()
        return super().eventFilter(watched, event)

    def _set_hint(self, text: str, warn: bool = False):
        self.hint_label.setText(text)
        self.hint_label.setStyleSheet(
            "color: palette(placeholder-text);" if not warn else "color: palette(text);")

    # ==================== 生命周期转发 ====================

    def on_show(self):
        page = self._panels.get(self._current_key())
        if page is not None:
            page.on_show()

    def on_hide(self):
        for page in self._panels.values():
            page.on_hide()

    def release_view_resources(self):
        for page in self._panels.values():
            page.release_view_resources()

    def has_active_tasks(self):
        return any(self._panel_busy(page) or page.has_active_tasks() for page in self._panels.values())

    def shutdown(self):
        self._share_job.cancel()
        for page in self._panels.values():
            page.shutdown()

    def on_dir_changed(self, work_dir):
        for page in self._panels.values():
            fn = getattr(page, "on_dir_changed", None)
            if fn is not None:
                fn(work_dir)

    def on_theme_changed(self):
        for page in self._panels.values():
            fn = getattr(page, "on_theme_changed", None)
            if fn is not None:
                fn()
        self.results.on_theme_changed()

    def _current_key(self) -> str:
        return self._active_key

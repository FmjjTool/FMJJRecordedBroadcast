"""购物解析合并页：一个输入框，在勾选平台内自动识别并解析。

- 全页只有一份输入框，平台范围外置多选，默认全部勾选。
- 识别规则：
    淘宝      taobao.com / tmall.com / tb.cn / 淘口令
    抖音商城  v.douyin.com / haohuo.jinritemai.com / douyin.com / 【抖音商城】分享文案
    B站小店   b23.tv / mall.bilibili.com / space.bilibili.com / 纯数字 UID
    闲鱼      goofish.com 商品链接或关键词；由「搜索并解析」自动判断
- 识别后只切换数据来源，共用同一张结果表、详情、预览和操作组；
  原页面只作为不可见的既有行为桥，落盘目录与导出格式不变：
    download/淘宝商品/ · download/抖音商品/ · download/B站小店/ · download/闲鱼商品/
- 一次只解析一个平台：混合粘贴时按「首个勾选且识别出的平台」解析，其余条数在提示里说明；
  抖音本身就支持一行一条批量解析。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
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
    PLATFORM_LABELS, SHOPPING_PLATFORM_OPTIONS, detect_platform,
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
        self.parse_btn = QPushButton("搜索并解析")
        self.parse_btn.setProperty("variant", "primary")
        self.parse_btn.clicked.connect(self._search_or_parse)

        self.hint_label = QLabel("仅在勾选的平台内自动识别链接")
        self.hint_label.setStyleSheet("color: palette(placeholder-text);")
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
        # 平台能力参数也固定在共用输入区；不适用时保留控件并禁用。
        options = QHBoxLayout()
        options.setSpacing(8)
        options.addWidget(QLabel("来源排序"))
        self.source_sort = QComboBox()
        self.source_sort.setMinimumWidth(100)
        for index in range(self.bili_page.sort_box.count()):
            self.source_sort.addItem(self.bili_page.sort_box.itemText(index),
                                     self.bili_page.sort_box.itemData(index))
        self.source_sort.currentIndexChanged.connect(self.bili_page.sort_box.setCurrentIndex)
        self.source_sort.setToolTip("B站小店请求排序；其他平台沿用来源顺序")
        options.addWidget(self.source_sort)
        self.autosave_check = QCheckBox("解析后归档")
        self.autosave_check.setChecked(self.douyin_page.autosave_cb.isChecked())
        self.autosave_check.setToolTip("控制抖音商城解析后的自动归档；其他平台沿用既有保存规则")
        self.autosave_check.toggled.connect(self.douyin_page.autosave_cb.setChecked)
        options.addWidget(self.autosave_check)
        options.addStretch(1)
        tv.insertLayout(2, options)
        self.results = ShoppingResultsView(self._panels, PLATFORM_LABELS, self)
        self.table = self.results.table
        layout.addWidget(self.results, 1)
        from gui_qt.item_share_job import ItemShareJob
        self._share_job = ItemShareJob(self, self.results.share_layout, self._set_share_busy)
        self.results.share_requested.connect(self._share_products)
        self._sync_platform_controls()
        self._update_hint()

    # ==================== 入口 ====================

    def _search_or_parse(self):
        """闲鱼关键词走搜索，官方商品链接走详情解析；其他平台仍按链接解析。"""
        if any(self._panel_busy(page) for page in self._panels.values()):
            return
        text = self.input_edit.toPlainText().strip()
        if "xianyu" in self._selected_platforms() and not detect_platform(text):
            self._search_xianyu(text)
            return
        self._parse()

    def _search_xianyu(self, keyword=None):
        if ("xianyu" not in self._selected_platforms()
                or any(self._panel_busy(page) for page in self._panels.values())):
            return
        keyword = self.input_edit.toPlainText().strip() if keyword is None else keyword.strip()
        if not keyword or len(keyword) > 100 or "://" in keyword:
            self._set_hint("请输入 1–100 字的闲鱼关键词，或粘贴完整商品链接", warn=True)
            return
        self._activate("xianyu")
        self._set_hint("搜索闲鱼商品，可翻页浏览并跨页勾选入库下载")
        self.xianyu_page.submit_search(keyword)
        self._sync_platform_controls()

    def _parse(self):
        if any(self._panel_busy(page) for page in self._panels.values()):
            return
        text = self.input_edit.toPlainText().strip()
        try:
            plan = plan_shopping_parse(text, self._selected_platforms())
        except ValueError as exc:
            self._set_hint(str(exc), warn=True)
            return
        self._activate(plan["platform"])
        self._set_hint(plan["summary"])
        self._panels[plan["platform"]].submit_text(plan["text"])
        self._sync_platform_controls()

    def _update_hint(self):
        text = self.input_edit.toPlainText().strip()
        selected = self._selected_platforms()
        if not selected:
            self._set_hint("请至少勾选一个平台", warn=True)
            return
        if not text:
            labels = " / ".join(PLATFORM_LABELS[key] for key in selected)
            self._set_hint(f"仅在勾选的平台内自动识别：{labels}")
            return
        try:
            plan = plan_shopping_parse(text, selected)
            self._set_hint(plan["summary"])
        except ValueError as exc:
            if "xianyu" in selected and "://" not in text and len(text) <= 100:
                self._set_hint("可点「搜索并解析」按关键词查找周边")
            else:
                self._set_hint(str(exc), warn=True)

    def _selected_platforms(self):
        return [key for key, check in self.platform_checks.items() if check.isChecked()]

    def _activate(self, key):
        """切换来源数据，结果控件与操作组始终为同一份。"""
        self._active_key = key
        self.results.bind(key)

    def _panel_busy(self, page):
        job = getattr(self, "_share_job", None)
        return bool(job and job.running) or page.parse_btn.testAttribute(Qt.WA_ForceDisabled)

    def _set_share_busy(self, busy):
        self.results.set_share_busy(busy)
        self._sync_platform_controls()

    def _share_products(self, checked=False):
        if not self.results._share_available(checked=checked):
            return
        from toolbox.item_share import ShareRequest
        page = self._panels[self._active_key]
        key = self._active_key
        if key == "taobao":
            shop = page._shop.shop_name if page._shop else ""
            if page._detail is not None:
                requests = [ShareRequest(key, page._detail)]
            else:
                rows = page._checked_rows() if checked else [
                    row.row() for row in page.table.selectionModel().selectedRows()]
                requests = [ShareRequest(key, product, page._detail_cache.get(product.item_id), shop)
                            for product in (page._products[row] for row in rows
                                            if 0 <= row < len(page._products))]
        elif key == "xianyu":
            records = [row for row in page._known_rows() if row.get("item_id") in page._checks
                       ] if checked else [page._current()]
            requests = [ShareRequest(key, record) for record in records if record]
        else:
            product = page._selected()
            shop = page._shop.name if key == "bili" and page._shop else ""
            requests = [ShareRequest(key, product, shop_name=shop)] if product else []
        self._share_job.start(requests)

    def _platforms_changed(self):
        self._sync_platform_controls()
        self._update_hint()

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
                self.autosave_check.setEnabled(not busy and "douyin" in selected)
        finally:
            self._syncing_controls = False

    def eventFilter(self, watched, event):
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
        return self._share_job.running or any(page.has_active_tasks() for page in self._panels.values())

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

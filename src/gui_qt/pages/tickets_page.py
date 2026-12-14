"""票务页（PySide6 版）：大麦 / 秀动 / B站会员购 演出解析。

- 输入票务链接（艺人页/演出页/搜索页）或关键词 → 演出列表
- 左列表选中演出 → 右侧详情（含场次、票档、购票须知）
- 「获取详情」对选中演出拉完整场次票档（大麦详情/秀动事件/B站项目）
- 勾选演出（全选/反选/清除）后「导出列表」为全量 JSON（未拉详情的自动逐场拉取）
"""

import json
import re
import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QSplitter, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout,
)

from gui_qt import theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.table_columns import configure_table_columns
from gui_qt.table_sort import install as install_table_sort
from gui_qt.toolbox_common import ToolSectionCard

import tickets as tickets_mod


_TIME_PREFIX = re.compile(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})")


def _event_time_key(event):
    """演出时间排序键：取日期前缀，兼容 2026/09/25、2026.10.31、2026-08-02。"""
    text = (getattr(event, "show_time", "") or "").strip()
    match = _TIME_PREFIX.match(text)
    if match is None:
        return (0, 0, 0, 0)
    return (1, int(match.group(1)), int(match.group(2)), int(match.group(3)))

COLS = ["选", "标题", "平台", "城市", "时间", "票价", "状态"]


class TicketsPage(BasePage):
    # 输入框留空直接回车时默认搜索的关键词
    DEFAULT_KEYWORD = "封茗囧菌"

    def __init__(self, app):
        super().__init__(app)
        self._events = []          # 当前演出列表（ShowEvent）
        self._events_original = [] # 解析时的原始顺序（排序三态回退用）
        self._detail_cache = {}    # event key → ShowEvent（保留正式领域字段）
        self._filling = False      # 表格填充中（抑制勾选计数刷新）
        self._busy = False
        self._cancel_event = threading.Event()   # 解析中的「停止」信号
        self.platform_checks = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        row = QHBoxLayout()
        self.url_entry = QLineEdit()
        self.url_entry.setPlaceholderText(
            "留空直接回车 = 搜索「封茗囧菌」· 或输入 damai/showstart/bilibili 链接或任意关键词")
        self.url_entry.returnPressed.connect(self._parse)
        row.addWidget(self.url_entry, 1)
        self.scope_sel = QComboBox()
        self.scope_sel.addItem("近期（在售）", "recent")
        self.scope_sel.addItem("所有（含历史）", "all")
        self.scope_sel.setCurrentIndex(1)   # 默认含历史，保持原有结果范围
        self.scope_sel.setMinimumWidth(150)
        self.scope_sel.setToolTip(
            "查询范围：近期=今天及以后（B站会过滤已结束项目）；"
            "所有=包含历史演出（关键词查询会额外走大麦/秀动艺人页通道）")
        row.addWidget(self.scope_sel)
        self.parse_btn = QPushButton("解析")
        self.parse_btn.setProperty("variant", "primary")
        self.parse_btn.clicked.connect(self._parse)
        row.addWidget(self.parse_btn)
        self.cancel_btn = QPushButton("停止")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setToolTip("停止本次解析：已完成的通道结果不再用于列表，界面立即恢复可操作")
        self.cancel_btn.clicked.connect(self._cancel_parse)
        row.addWidget(self.cancel_btn)
        self.detail_btn = QPushButton("获取选中演出详情")
        self.detail_btn.setEnabled(False)
        self.detail_btn.setToolTip(
            "勾选了演出→逐场拉取详情+下载图片（封面/海报/宣传图/座位图/嘉宾头像/"
            "场馆图，存 download/票务演出/）；未勾选→仅当前选中行")
        self.detail_btn.clicked.connect(self._fetch_detail)
        row.addWidget(self.detail_btn)
        self.export_btn = QPushButton("导出")
        self.export_btn.setEnabled(False)
        self.export_btn.setProperty("menuButton", True)
        export_menu = QMenu(self.export_btn)
        self.json_action = export_menu.addAction("导出演出 JSON…", self._export)
        self.json_action.setToolTip("原全量 JSON 导出，按既有流程补取详情与图片")
        self.share_checked_action = export_menu.addAction(
            "分享勾选演出…", lambda: self._share_events(checked=True))
        self.share_checked_action.setToolTip("仅分享已取得的资料，不联网补取；每次最多 30 场")
        self.export_btn.setMenu(export_menu)
        row.addWidget(self.export_btn)

        platform_row = QHBoxLayout()
        platform_row.setSpacing(8)
        platform_row.addWidget(QLabel("平台范围"))
        for key, label in tickets_mod.TICKET_PLATFORM_OPTIONS:
            check = QCheckBox(label)
            check.setChecked(True)
            check.setToolTip("仅在勾选的平台内解析、抓取详情与导出")
            check.toggled.connect(self._on_platforms_changed)
            self.platform_checks[key] = check
            platform_row.addWidget(check)
        platform_row.addStretch(1)

        # 勾选工具行：全选 / 反选 / 清除 + 已勾选计数（多选导出用）
        sel_row = QHBoxLayout()
        self.sel_all_btn = QPushButton("全选")
        self.sel_all_btn.setToolTip("勾选全部演出")
        self.sel_all_btn.clicked.connect(lambda: self._set_all_checks(True))
        sel_row.addWidget(self.sel_all_btn)
        self.sel_invert_btn = QPushButton("反选")
        self.sel_invert_btn.setIcon(line_icon("swap", theme.color("text"), 16))
        self.sel_invert_btn.setToolTip("反转每行勾选状态")
        self.sel_invert_btn.clicked.connect(self._invert_checks)
        sel_row.addWidget(self.sel_invert_btn)
        self.sel_clear_btn = QPushButton("清除")
        self.sel_clear_btn.setToolTip("清除全部勾选")
        self.sel_clear_btn.clicked.connect(lambda: self._set_all_checks(False))
        sel_row.addWidget(self.sel_clear_btn)
        self.check_count_label = QLabel("已勾选 0 场")
        self.check_count_label.setStyleSheet("color: palette(placeholder-text);")
        sel_row.addWidget(self.check_count_label)
        sel_row.addStretch(1)

        top = QFrame()
        top.setProperty("variant", "toolbar")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 10, 12, 10)
        tv.setSpacing(6)
        tv.addLayout(row)
        tv.addLayout(platform_row)
        tv.addLayout(sel_row)
        layout.addWidget(top)

        # 左：演出列表 / 右：详情
        splitter = QSplitter(Qt.Horizontal)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setColumnWidth(0, 36)   # 勾选列
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.itemSelectionChanged.connect(self._on_select)
        self._sorter = install_table_sort(self.table, rows=self._events)
        configure_table_columns(
            self.table, fixed={0: 36}, minimums={1: 100, 2: 64, 3: 48,
                                              4: 64, 5: 48, 6: 48},
            stretch=(1,), auto_fit=True)
        # 比较与重排复用共享排序器；本页仅补第三次点击还原及选择状态恢复。
        self.table.horizontalHeader().sectionClicked.disconnect(
            self._sorter._on_header_clicked)
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        left_card = ToolSectionCard("演出列表", "勾选演出后可批量获取详情与导出")
        left_card.layout().setContentsMargins(12, 12, 12, 12)
        left_card.content_layout.addWidget(self.table)
        splitter.addWidget(left_card)

        right_card = ToolSectionCard("演出详情")
        right_card.layout().setContentsMargins(12, 12, 12, 12)
        rv = right_card.content_layout
        rv.setSpacing(6)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setPlaceholderText("选中左侧演出查看详情；点「获取选中演出详情」拉场次/票档")
        rv.addWidget(self.detail_text, 1)
        self.link_btn = QPushButton("打开演出页面")
        self.link_btn.setEnabled(False)
        self.link_btn.clicked.connect(self._open_link)
        self.share_btn = QPushButton("分享当前演出")
        self.share_btn.setEnabled(False)
        self.share_btn.setToolTip("选中演出即可分享，无需勾选；仅使用已取得的资料与本地图")
        self.share_btn.clicked.connect(lambda: self._share_events())
        links = QHBoxLayout()
        links.addWidget(self.link_btn)
        links.addWidget(self.share_btn)
        rv.addLayout(links)
        from gui_qt.item_share_job import ItemShareJob
        self._share_job = ItemShareJob(self, rv, self._set_busy)
        splitter.addWidget(right_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.status_label)

    # ==================== 解析列表 ====================

    def on_theme_changed(self):
        self.sel_invert_btn.setIcon(line_icon("swap", theme.color("text"), 16))

    def _selected_platforms(self):
        return tuple(key for key, check in self.platform_checks.items()
                     if check.isChecked())

    def _request_platforms(self):
        try:
            return tickets_mod.normalize_ticket_platforms(self._selected_platforms())
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return None

    def _on_platforms_changed(self):
        self._update_action_buttons()
        selected = self._selected_platforms()
        labels = dict(tickets_mod.TICKET_PLATFORM_OPTIONS)
        self.status_label.setText(
            "已选择平台：" + " / ".join(labels[key] for key in selected)
            if selected else "请至少勾选一个平台")

    def _allowed_rows(self, rows, platforms):
        return [row for row in rows if 0 <= row < len(self._events)
                and tickets_mod.ticket_platform_key(self._events[row].platform)
                in platforms]

    def _update_action_buttons(self):
        selected = self._selected_platforms()
        rows = [item.row() for item in self.table.selectionModel().selectedRows()]
        allowed = self._allowed_rows(rows, selected)
        checked = self._allowed_rows(self._checked_rows(), selected)
        self.detail_btn.setEnabled(not self._busy and bool(checked or allowed))
        self.export_btn.setEnabled(
            not self._busy and bool(self._allowed_rows(range(len(self._events)), selected)))
        self.link_btn.setEnabled(
            not self._busy and bool(allowed) and bool(self._events[allowed[0]].url))
        self.share_btn.setEnabled(not self._busy and bool(allowed))
        self.json_action.setEnabled(self.export_btn.isEnabled())
        self.share_checked_action.setEnabled(not self._busy and bool(checked))

    def _share_events(self, *, checked=False):
        if self._busy:
            return
        from toolbox.item_share import ShareRequest
        rows = self._checked_rows() if checked else [
            row.row() for row in self.table.selectionModel().selectedRows()]
        rows = self._allowed_rows(rows, self._selected_platforms())
        requests = [ShareRequest(ev.platform, ev,
                    self._detail_cache.get(f"{ev.platform}:{ev.event_id}"))
                    for ev in (self._events[row] for row in rows)]
        if requests:
            self._share_job.start(requests)

    def has_active_tasks(self):
        return self._busy or self._share_job.running

    def shutdown(self):
        self._share_job.cancel()
        super().shutdown()

    def _set_busy(self, busy):
        self._busy = busy
        self.parse_btn.setEnabled(not busy)
        self.scope_sel.setEnabled(not busy)
        self.table.horizontalHeader().setEnabled(not busy)
        self.table.setEnabled(not busy)
        for button in (self.sel_all_btn, self.sel_invert_btn, self.sel_clear_btn):
            button.setEnabled(not busy)
        for check in self.platform_checks.values():
            check.setEnabled(not busy)
        self._update_action_buttons()

    def _cancel_parse(self):
        if not self._busy:
            return
        self._cancel_event.set()
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("正在停止…")

    def _report_progress(self, text):
        """后台线程的通道进度 → 主线程状态文本。"""
        post_to_main(self._apply_progress, text)

    def _apply_progress(self, text):
        if self._busy and text:
            self.status_label.setText(text)

    def _parse(self):
        if self._busy:
            return
        platforms = self._request_platforms()
        if platforms is None:
            return
        url = self.url_entry.text().strip()
        if not url:
            # 留空直接回车 → 默认关键词
            self.url_entry.setText(self.DEFAULT_KEYWORD)
            url = self.DEFAULT_KEYWORD
        # 长链接在单行框里只显示尾部，悬停可确认完整内容（避免误以为被截断）。
        self.url_entry.setToolTip(url)
        scope = self.scope_sel.currentData() or "all"
        self._cancel_event.clear()
        self._set_busy(True)
        self.cancel_btn.setEnabled(True)
        self.status_label.setText("解析中...")

        def resolve():
            # URL 优先；识别不出但像纯关键词 → 三平台关键词搜索
            # （B站 API + 大麦 Playwright 游客搜索 + 秀动 Web 客户端接口）
            kind, _ = tickets_mod.detect_ticket_platform(url)
            if kind:
                return tickets_mod.parse_ticket_url(url, scope=scope, platforms=platforms)
            # 纯关键词（不包含协议/path/数字 ID 之类）
            looks_like_url = ("://" in url or "/" in url or any(c.isdigit() for c in url[:5]))
            if looks_like_url:
                # 但 detect 没识别，给个友好提示
                raise ValueError("无法识别的票务链接（支持大麦艺人/演出、秀动艺人/事件、B站会员购搜索/项目）")
            events, diag = tickets_mod.search_tickets_by_keyword(
                url, scope=scope, platforms=platforms,
                cancelled=self._cancel_event.is_set,
                progress=self._report_progress)
            return events, diag

        def work():
            try:
                result = resolve()
            except tickets_mod.httpx.TicketCancelled:
                return ([], {"_cancelled": True}), None
            if getattr(self, "_disposed", False):
                return result, None
            events = result[0] if isinstance(result, tuple) else result
            cache_error = None
            try:
                tickets_mod.save_latest_events(events)
            except Exception as exc:  # 缓存失败不影响页面展示
                cache_error = str(exc)[:60]
            return result, cache_error

        def done(payload, err):
            self._set_busy(False)
            self.cancel_btn.setEnabled(False)
            if err:
                self.status_label.setText("")
                self.app.toast(f"解析失败: {str(err)[:80]}", "error")
                return
            result, cache_error = payload
            # 兼容两种返回：list 或 (list, diag)
            if isinstance(result, tuple):
                self._events, diag = result
            else:
                self._events, diag = result, {}
            if diag.get("_cancelled"):
                self._events = []
                self._events_original = []
                self._detail_cache.clear()
                self._fill_table()
                self._update_action_buttons()
                self.status_label.setText("已停止解析")
                return
            # 默认按演出时间从新到旧；表头仍可手动改序，「取消排序」回到这个顺序。
            self._events = sorted(self._events, key=_event_time_key, reverse=True)
            self._events_original = list(self._events)
            self._sorter.col = -1
            self._sorter.ascending = True
            self.table.horizontalHeader().setSortIndicatorShown(False)
            self._detail_cache.clear()
            if cache_error is not None:
                self._log(f"中间层缓存保存失败：{cache_error}")
            self._fill_table()
            tip = ""
            if diag:
                nice = []
                for p, v in diag.items():
                    if isinstance(v, int) and v > 0:
                        nice.append(f"{p}={v}")
                    elif isinstance(v, str):
                        nice.append(f"{p}: {v}")
                if nice:
                    tip = "｜" + " ".join(nice)
            scope_cn = "近期" if scope == "recent" else "所有"
            empty_tip = ""
            if not self._events:
                if scope == "recent":
                    empty_tip = "；近期无在售场次，可切换到「所有（含历史）」"
                else:
                    empty_tip = "；可切换范围或更换关键词/链接"
            self.status_label.setText(
                f"解析到 {len(self._events)} 场演出（{scope_cn}）{tip}{empty_tip}")
            self._update_action_buttons()

        run_bg(work, done)

    def _fill_table(self):
        self._filling = True
        self.table.setRowCount(0)
        for ev in self._events:
            row = self.table.rowCount()
            self.table.insertRow(row)
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                         | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Unchecked)
            self.table.setItem(row, 0, chk)
            self.table.setItem(row, 1, QTableWidgetItem(ev.title or "-"))
            self.table.setItem(row, 2, QTableWidgetItem(ev.platform_cn or ev.platform))
            self.table.setItem(row, 3, QTableWidgetItem(ev.city or ""))
            self.table.setItem(row, 4, QTableWidgetItem(ev.show_time or ""))
            self.table.setItem(row, 5, QTableWidgetItem(ev.price_range or ""))
            self.table.setItem(row, 6, QTableWidgetItem(ev.status or ""))
        self._filling = False
        self._sorter.attach(self._events)
        self._update_check_count()

    # ==================== 勾选（多选导出） ====================

    def _on_item_changed(self, item):
        """勾选状态变化 → 更新计数（填充表格时忽略）。"""
        if not self._filling and item.column() == 0:
            self._update_check_count()

    def _row_checked(self, row: int) -> bool:
        it = self.table.item(row, 0)
        return bool(it and it.checkState() == Qt.Checked)

    def _checked_rows(self) -> list:
        return [r for r in range(self.table.rowCount()) if self._row_checked(r)]

    def _set_all_checks(self, checked: bool):
        self._filling = True
        state = Qt.Checked if checked else Qt.Unchecked
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it:
                it.setCheckState(state)
        self._filling = False
        self._update_check_count()

    def _invert_checks(self):
        self._filling = True
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it:
                it.setCheckState(Qt.Unchecked if it.checkState() == Qt.Checked
                                 else Qt.Checked)
        self._filling = False
        self._update_check_count()

    def _update_check_count(self):
        n = len(self._checked_rows())
        self.check_count_label.setText(f"已勾选 {n} 场")
        self._update_action_buttons()

    # ==================== 表头排序（A-Z / Z-A / 原顺序） ====================

    @staticmethod
    def _event_key(ev):
        return (ev.platform, ev.event_id)

    def _on_header_clicked(self, col):
        """点击表头循环切换：A-Z → Z-A → 原顺序；勾选与选中行保留。"""
        if col == 0 or not self._events or self._busy:
            return
        # 先按当前顺序记录勾选/选中的 key（随后 _events 顺序改变，行号会错位）
        checked = {self._event_key(self._events[r]) for r in self._checked_rows()}
        sel_rows = self.table.selectionModel().selectedRows()
        sel_key = (self._event_key(self._events[sel_rows[0].row()])
                   if sel_rows and sel_rows[0].row() < len(self._events) else None)
        blocked = self.table.blockSignals(True)
        selection = self.table.selectionModel()
        selection_blocked = selection.blockSignals(True)
        try:
            if self._sorter.col == col and not self._sorter.ascending:
                self._events = list(self._events_original)
                self._sorter.col = -1
                self._sorter.ascending = True
                self.table.horizontalHeader().setSortIndicatorShown(False)
                self._refill_preserving(checked, sel_key)
            else:
                self._sorter._on_header_clicked(col)
                if sel_key:
                    for row, event in enumerate(self._events):
                        if self._event_key(event) == sel_key:
                            self.table.selectRow(row)
                            break
        finally:
            selection.blockSignals(selection_blocked)
            self.table.blockSignals(blocked)
        self._update_check_count()
        self._on_select()

    def _refill_preserving(self, checked, sel_key):
        """按当前 self._events 重填表格，恢复勾选状态与选中行（key 在排序前采集）。"""
        self._fill_table()
        if checked:
            self._filling = True
            for r, ev in enumerate(self._events):
                if self._event_key(ev) in checked:
                    self.table.item(r, 0).setCheckState(Qt.Checked)
            self._filling = False
            self._update_check_count()
        if sel_key:
            for r, ev in enumerate(self._events):
                if self._event_key(ev) == sel_key:
                    self.table.selectRow(r)
                    break

    # ==================== 详情 ====================

    def _on_select(self):
        if self._filling:
            return
        rows = self.table.selectionModel().selectedRows()
        self._update_action_buttons()
        if not rows or not 0 <= rows[0].row() < len(self._events):
            return
        ev = self._events[rows[0].row()]
        cached = self._detail_cache.get(f"{ev.platform}:{ev.event_id}")
        self.detail_text.setPlainText(self._format_detail(
            ev, cached.to_dict() if cached is not None else None))

    @staticmethod
    def _parse_one(ev, platforms=None):
        """单场演出 → ShowEvent 详情对象（按平台分发）。"""
        selected = tickets_mod.normalize_ticket_platforms(platforms)
        if tickets_mod.ticket_platform_key(ev.platform) not in selected:
            raise ValueError("该演出所属平台未勾选，请勾选后重试")
        if ev.platform == "damai":
            return tickets_mod.parse_damai_item(ev.event_id)
        if ev.platform == "showstart":
            return tickets_mod.parse_showstart_event(ev.event_id)
        if ev.platform == "bilibili_show":
            return tickets_mod.parse_bilibili_project(ev.event_id)
        raise RuntimeError(f"平台 {ev.platform_cn} 暂不支持详情获取")

    def _fetch_detail(self):
        """「获取选中演出详情」：勾选了演出→逐场拉详情+下载图片；
        未勾选→仅当前选中行。已拉过的（缓存）自动跳过。"""
        if not self._events or self._busy:
            return
        platforms = self._request_platforms()
        if platforms is None:
            return
        checked = self._checked_rows()
        if checked:
            rows = sorted(set(checked))
        else:
            rows = [r.row() for r in self.table.selectionModel().selectedRows()]
        rows = self._allowed_rows(rows, platforms)
        if not rows:
            self.status_label.setText("所选演出所属平台未勾选，请调整平台后重试")
            return
        todo = [self._events[r] for r in rows
                if f"{self._events[r].platform}:{self._events[r].event_id}"
                not in self._detail_cache]
        if not todo:
            self._show_cached_or(rows)
            return
        total = len(todo)
        self._set_busy(True)
        self.status_label.setText(f"获取 {total} 场演出详情（含图片下载）...")

        def work():
            import time
            from toolbox.config_manager import get_export_dir
            base = get_export_dir() / "票务演出"
            done_items, failed = [], []
            for n, ev in enumerate(todo, 1):
                self._log(f"详情进度 {n}/{total}：{ev.title[:26]}")
                if n > 1:
                    time.sleep(1.5)   # 件间隔，降低风控概率
                for attempt in (1, 2):
                    try:
                        obj = self._parse_one(ev, platforms=platforms)
                        tickets_mod.download_event_images(obj, base, log=self._log)
                        done_items.append(obj)
                        break
                    except Exception as e:
                        if attempt == 1:
                            self._log(f"  {ev.title[:16]} 失败，5 秒后重试...")
                            time.sleep(5)
                        else:
                            failed.append((ev.title, str(e)[:60]))
            return done_items, failed

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText("")
                self.app.toast(f"详情获取失败: {str(err)[:80]}", "error")
                return
            done_items, failed = result
            for obj in done_items:
                self._detail_cache[f"{obj.platform}:{obj.event_id}"] = obj
            self._show_cached_or([r for r in rows])
            tip = f"，{len(failed)} 场失败" if failed else ""
            self.status_label.setText(
                f"已获取 {len(done_items)} 场详情并下载图片{tip}"
                f"（download/票务演出/，每场一个目录）")

        run_bg(work, done)

    def _show_cached_or(self, rows):
        """显示当前选中行（无选中则 rows 首行）的已缓存详情。"""
        show = None
        ev = None
        sel = self.table.selectionModel().selectedRows()
        if sel and 0 <= sel[0].row() < len(self._events):
            ev = self._events[sel[0].row()]
        if ev is None and rows and 0 <= rows[0] < len(self._events):
            ev = self._events[rows[0]]
        if ev:
            show = self._detail_cache.get(f"{ev.platform}:{ev.event_id}")
        if show is not None:
            self.detail_text.setPlainText(self._format_detail(ev, show.to_dict()))

    def _format_detail(self, ev, detail: dict) -> str:
        """演出 → 可读文本（detail 为获取详情后的完整 dict）。"""
        d = detail or ev.to_dict()
        lines = []
        order = ["平台", "标题", "副标题", "艺人", "城市", "场馆", "地址", "经纬度",
                 "时间", "演出时长", "开售时间", "票价", "状态", "想看", "想看人数",
                 "分类", "限购", "实名制", "演出时长", "主办方", "联系方式", "退票政策",
                 "销售标签", "项目标签", "关键词"]
        for k in order:
            if d.get(k):
                lines.append(f"{k}：{d[k]}")
        # 海报 / 场馆图
        for k in ("海报", "场馆图", "本地图片目录"):
            if d.get(k):
                lines.append(f"{k}：{d[k]}")
        # 演出介绍
        desc_text = d.get("演出介绍") or ""
        if desc_text:
            lines.append("")
            lines.append("═══ 演出介绍 ═══")
            text = desc_text[:1500] + ("…" if len(desc_text) > 1500 else "")
            lines.append(text)
        # 宣传图列表
        images = d.get("宣传图") or []
        if images:
            lines.append("")
            lines.append(f"═══ 宣传图（{len(images)} 张）═══")
            for i, u in enumerate(images[:10], 1):
                lines.append(f"  [{i}] {u}")
        # 座位图
        seat_images = d.get("座位图") or []
        if seat_images:
            lines.append("")
            lines.append(f"═══ 座位图（{len(seat_images)} 张）═══")
            for i, u in enumerate(seat_images[:5], 1):
                lines.append(f"  [{i}] {u}")
        # 购票须知（明细）
        notice_items = d.get("购票须知") or []
        if notice_items:
            lines.append("")
            lines.append(f"═══ 购票须知（{len(notice_items)} 条）═══")
            for n in notice_items:
                if isinstance(n, dict):
                    lines.append(f"【{n.get('标题','')}】")
                    lines.append(n.get("内容", "")[:300])
                    lines.append("")
                else:
                    lines.append(f"• {n}")
        # 常见问题
        faqs = d.get("常见问题") or []
        if faqs:
            lines.append("")
            lines.append(f"═══ 常见问题（{len(faqs)} 条）═══")
            for i, q in enumerate(faqs[:20], 1):
                lines.append(f"  Q{i}. {q}")
        # 标签
        tags = d.get("标签") or []
        if tags:
            lines.append("")
            lines.append(f"═══ 标签 ═══")
            lines.append(" / ".join(tags[:15]))
        # 嘉宾明细（头像+简介）
        guests = d.get("嘉宾明细") or []
        if guests:
            lines.append("")
            lines.append(f"═══ 嘉宾（{len(guests)} 位）═══")
            for g in guests[:30]:
                parts = [g.get("名字") or ""]
                if g.get("标签"):
                    parts.append(g.get("标签"))
                line = " / ".join(x for x in parts if x)
                if g.get("简介"):
                    intro = g["简介"]
                    line += f"：{intro[:60]}{'…' if len(intro) > 60 else ''}"
                lines.append(f"  · {line}")
            if len(guests) > 30:
                lines.append(f"  （还有 {len(guests) - 30} 位…）")
        # 场次明细
        sessions = d.get("场次明细") or []
        if sessions:
            lines.append("")
            lines.append("═══ 场次与票档 ═══")
            for i, s in enumerate(sessions, 1):
                name = s.get("场次") or f"场次{i}"
                st = s.get("开始时间") or ""
                lines.append(f"【{name}】{st}")
                tiers = s.get("票档") or []
                if not tiers:
                    hint = str(s.get("票价") or d.get("票价") or "").strip()
                    if hint:
                        lines.append(f"  · 票价：{hint}（平台未公开分档明细，以购票页为准）")
                    else:
                        lines.append("  （未取得票档数据）")
                for t in tiers:
                    parts = [t.get("名称") or "", t.get("价格") or ""]
                    if t.get("状态"):
                        parts.append(t["状态"])
                    if t.get("说明"):
                        parts.append(t["说明"])
                    lines.append("  · " + " | ".join(x for x in parts if x))
        # 其余 extra 字段
        known = set(order) | {"场次明细", "演出介绍", "演出介绍HTML", "宣传图",
                              "座位图", "购票须知", "常见问题", "标签", "嘉宾明细",
                              "海报", "场馆图", "本地图片目录",
                              "演出ID", "链接", "封面", "获取时间"}
        extras = []
        for k, v in d.items():
            if k not in known and v and k not in ("演出介绍HTML",):
                extras.append((k, v))
        if extras:
            lines.append("")
            lines.append("═══ 其他信息 ═══")
            for k, v in extras:
                v_str = str(v)
                if len(v_str) > 200:
                    v_str = v_str[:200] + "…"
                lines.append(f"{k}：{v_str}")
        if d.get("链接"):
            lines.append("")
            lines.append(f"链接：{d['链接']}")
        return "\n".join(lines)

    # ==================== 导出 / 打开 ====================

    def _open_link(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        allowed = self._allowed_rows([rows[0].row()], self._selected_platforms())
        if not allowed:
            return
        ev = self._events[allowed[0]]
        cached = self._detail_cache.get(f"{ev.platform}:{ev.event_id}")
        detail = cached.to_dict() if cached is not None else {}
        url = detail.get("链接") or ev.url
        if not url:
            return
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl as QU
        QDesktopServices.openUrl(QU(url))

    def _export(self):
        """多选导出 JSON：勾选的演出逐场拉全量详情，一次导出。"""
        if not self._events or self._busy:
            return
        platforms = self._request_platforms()
        if platforms is None:
            return
        checked = self._allowed_rows(self._checked_rows(), platforms)
        if not checked:
            self.app.toast("请先勾选要导出的演出（表格第一列复选框），或点「全选」",
                           "warning")
            return
        total = len(checked)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出演出 JSON（全量）",
            f"票务演出_已选{total}场.json", "JSON (*.json)")
        if not path:
            return
        events = [self._events[row] for row in checked]
        self._set_busy(True)

        def work():
            import time
            from toolbox.config_manager import get_export_dir
            base = get_export_dir() / "票务演出"
            data, failed = [], []
            for n, ev in enumerate(events, 1):
                self._log(f"导出进度 {n}/{total}：{ev.title[:26]}")
                if n > 1:
                    time.sleep(1.5)   # 件间隔，降低风控概率
                d = ev.to_dict()
                key = f"{ev.platform}:{ev.event_id}"
                cached = self._detail_cache.get(key)
                detail = cached.to_dict() if cached is not None else None
                if detail is None:
                    for attempt in (1, 2):
                        try:
                            obj = self._parse_one(ev, platforms=platforms)
                            tickets_mod.download_event_images(
                                obj, base, log=self._log)
                            detail = obj.to_dict()
                            self._detail_cache[key] = obj
                            break
                        except Exception as e:
                            detail = None
                            err = str(e)[:60]
                            if attempt == 1:
                                self._log(f"  {ev.title[:16]} 失败，5 秒后重试...")
                                time.sleep(5)
                            else:
                                failed.append(f"{ev.title[:20]}：{err}")
                if detail:
                    d.update({k: v for k, v in detail.items()
                              if k not in ("获取时间",) and v})
                data.append(d)
            return data, failed

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText("")
                self.app.toast(f"导出失败: {str(err)[:80]}", "error")
                return
            data, failed = result
            n_export = len(data) if isinstance(data, list) else len(data.get("演出", []))
            if failed:
                data = {"演出": data, "导出告警": failed}
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            except Exception as e:
                self.app.toast(f"导出失败: {str(e)[:80]}", "error")
                return
            tip = f"，{len(failed)} 场详情获取失败" if failed else ""
            self.status_label.setText(
                f"已导出 {n_export} 场演出全量 JSON{tip}到 {path}")

        run_bg(work, done)

    def _log(self, msg):
        def apply():
            self.status_label.setText(f"{msg}")
        try:
            post_to_main(apply)
        except Exception:
            pass

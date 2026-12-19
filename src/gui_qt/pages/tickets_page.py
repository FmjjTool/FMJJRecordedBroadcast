"""票务页：获取演出，按勾选或当前行入库、分享。"""

import re
import threading

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMenu, QPushButton, QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout,
)

from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.safe_image import ImageSafetyError, image_qimage
from gui_qt.table_columns import configure_table_columns
from gui_qt.table_sort import install as install_table_sort
from gui_qt.toolbox_common import ToolSectionCard

import tickets as tickets_mod
from toolbox import ticket_desktop
from toolbox.image_fetch import fetch_image


_TIME_PREFIX = re.compile(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})")


def _event_time_key(event):
    """演出时间排序键：取日期前缀，兼容 2026/09/25、2026.10.31、2026-08-02。"""
    text = (getattr(event, "show_time", "") or "").strip()
    match = _TIME_PREFIX.match(text)
    if match is None:
        return (0, 0, 0, 0)
    return (1, int(match.group(1)), int(match.group(2)), int(match.group(3)))

COLS = ["选", "标题", "平台", "城市", "时间", "票价", "状态"]

_PREVIEW_REFERERS = (
    ("hdslb.com", "https://show.bilibili.com/"),
    ("damai.cn", "https://m.damai.cn/"),
    ("alicdn.com", "https://m.damai.cn/"),
    ("showstart.com", "https://www.showstart.com/"),
)


def _preview_url(value):
    """主图地址归一化：补全协议相对地址，非文本按无图处理。"""
    url = value.strip() if isinstance(value, str) else ""
    if url.startswith("//"):
        url = "https:" + url
    return url


def _preview_referer(url):
    for host, referer in _PREVIEW_REFERERS:
        if host in url:
            return referer
    return ""


class _StatusLabel(QLabel):
    """底部状态提示：空文本时隐藏，避免留下空白占位；有内容才显示并撑高。"""

    def setText(self, text):
        super().setText(text)
        self.setVisible(bool(text))


class TicketsPage(BasePage):
    # 输入框留空时的默认关键词
    DEFAULT_KEYWORD = "封茗囧菌"
    # 固定查询范围：包含历史演出，保持原有结果范围
    QUERY_SCOPE = "all"

    def __init__(self, app):
        super().__init__(app)
        self._events = []          # 当前演出列表（ShowEvent）
        self._events_original = [] # 默认排序（排序三态回退用）
        self._detail_cache = {}    # (platform, event_id) → 已入库的 ShowEvent
        self._filling = False      # 表格填充中（抑制勾选计数刷新）
        self._busy = False
        self._cancel_event = threading.Event()
        self._preview_key = None
        self._preview_seq = 0
        self._preview_pixmap = QPixmap()
        self.platform_checks = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        row = QHBoxLayout()
        self.url_entry = QLineEdit()
        self.url_entry.setPlaceholderText(
            f"粘贴票务链接或输入关键词，留空搜索「{self.DEFAULT_KEYWORD}」")
        self.url_entry.setAccessibleName("票务链接或关键词")
        self.url_entry.returnPressed.connect(self._parse)
        self.url_entry.textChanged.connect(self.url_entry.setToolTip)
        row.addWidget(self.url_entry, 1)

        platform_row = QHBoxLayout()
        platform_row.setSpacing(8)
        platform_row.addWidget(QLabel("平台范围"))
        for key, label in tickets_mod.TICKET_PLATFORM_OPTIONS:
            check = QCheckBox(label)
            check.setChecked(True)
            check.setToolTip("只获取、入库或分享已勾选平台的演出")
            check.toggled.connect(self._on_platforms_changed)
            self.platform_checks[key] = check
            platform_row.addWidget(check)
        platform_row.addStretch(1)

        self.parse_btn = QPushButton("获取")
        self.parse_btn.setProperty("variant", "primary")
        self.parse_btn.clicked.connect(self._parse)
        self.cancel_btn = QPushButton("停止")
        self.cancel_btn.setToolTip("停止任务，已开始保存的场次会先完成写入")
        self.cancel_btn.clicked.connect(self._cancel)
        self.cancel_btn.hide()
        self.save_btn = QPushButton("入库")
        self.save_btn.setToolTip("补齐详情和图片，保存勾选的演出。未勾选时保存当前场次")
        self.save_btn.clicked.connect(self._archive)
        self.share_btn = QPushButton("分享")
        self.share_btn.setToolTip("为勾选的演出生成分享图，未勾选时分享当前场次。每次最多 30 场")
        self.share_btn.clicked.connect(self._share_events)
        for button in (self.parse_btn, self.cancel_btn, self.save_btn, self.share_btn):
            button.setMinimumSize(84, self.parse_btn.sizeHint().height())
            platform_row.addWidget(button)

        top = QFrame()
        top.setProperty("variant", "toolbar")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 12, 12, 12)
        tv.setSpacing(8)
        tv.addLayout(row)
        tv.addLayout(platform_row)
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
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_menu)
        self.table.setToolTip("右键可批量勾选、打开演出页面或导出 JSON")
        self._sorter = install_table_sort(self.table, rows=self._events)
        configure_table_columns(
            self.table, fixed={0: 36}, minimums={1: 100, 2: 64, 3: 48,
                                              4: 64, 5: 48, 6: 48},
            stretch=(1,), auto_fit=True)
        # 比较与重排复用共享排序器；本页仅补第三次点击还原及选择状态恢复。
        self.table.horizontalHeader().sectionClicked.disconnect(
            self._sorter._on_header_clicked)
        self.table.horizontalHeader().sectionClicked.connect(self._on_header_clicked)
        left_card = ToolSectionCard("演出列表")
        self.check_count_label = QLabel()
        self.check_count_label.setProperty("role", "muted")
        left_card.heading_layout.addWidget(self.check_count_label)
        left_card.layout().setContentsMargins(12, 12, 12, 12)
        left_card.content_layout.addWidget(self.table)
        splitter.addWidget(left_card)

        right_card = ToolSectionCard("演出详情")
        right_card.layout().setContentsMargins(12, 12, 12, 12)
        rv = right_card.content_layout
        rv.setSpacing(10)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setPlaceholderText("选中演出查看详情，入库时补齐场次和票档")
        rv.addWidget(self.detail_text, 1)
        self.preview = QLabel("选中演出后显示主图预览")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setMinimumHeight(180)
        self.preview.setMaximumHeight(240)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.preview.setStyleSheet(
            "QLabel { background: palette(alternate-base); border: 1px solid palette(shadow); "
            "border-radius: 6px; color: palette(placeholder-text); }")
        rv.addWidget(self.preview)
        from gui_qt.item_share_job import ItemShareJob
        self._share_job = ItemShareJob(self, rv, self._set_busy)
        splitter.addWidget(right_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self.status_label = _StatusLabel()
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)
        self._update_check_count()

    # ==================== 平台与操作对象 ====================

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
        self._update_check_count()
        self._share_job.panel.hide()
        selected = self._selected_platforms()
        labels = dict(tickets_mod.TICKET_PLATFORM_OPTIONS)
        self.status_label.setText(
            "已选择平台：" + " / ".join(labels[key] for key in selected)
            if selected else "请至少勾选一个平台")

    def _allowed_rows(self, rows, platforms):
        return [row for row in rows if 0 <= row < len(self._events)
                and tickets_mod.ticket_platform_key(self._events[row].platform)
                in platforms]

    def _target_rows(self):
        # 先确定用户的选择，再过滤平台。若勾选项全被排除，不能改用另一场。
        rows = self._checked_rows() or [r.row() for r in self.table.selectionModel().selectedRows()]
        return self._allowed_rows(rows, self._selected_platforms())

    def _update_action_buttons(self):
        self.parse_btn.setEnabled(not self._busy and bool(self._selected_platforms()))
        enabled = not self._busy and bool(self._target_rows())
        self.save_btn.setEnabled(enabled)
        self.share_btn.setEnabled(enabled)

    def _share_events(self):
        if self._busy:
            return
        from toolbox.item_share import ShareRequest
        requests = [ShareRequest(ev.platform, ev, self._detail_cache.get(self._event_key(ev)))
                    for ev in (self._events[row] for row in self._target_rows())]
        if requests:
            self._share_job.start(requests)

    def _show_menu(self, pos):
        if self._busy or not self._events:
            return
        row = self.table.rowAt(pos.y())
        if row >= 0:
            self.table.selectRow(row)
        menu = QMenu(self)
        menu.addAction("全选", lambda: self._set_all_checks(True))
        menu.addAction("反选", self._invert_checks)
        if self._checked_rows():
            menu.addAction("清除勾选", lambda: self._set_all_checks(False))
        menu.addSeparator()
        if self._current_url():
            menu.addAction("打开演出页面", self._open_link)
        if self._target_rows():
            menu.addAction("导出演出 JSON…", self._export)
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def has_active_tasks(self):
        return self._busy or self._share_job.running

    def shutdown(self):
        self._cancel_event.set()
        self._preview_seq += 1
        self._share_job.cancel()
        super().shutdown()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "preview"):
            self._fit_preview()

    def _set_busy(self, busy, *, stoppable=False):
        self._busy = busy
        if stoppable:
            self._share_job.panel.hide()
        self.parse_btn.setVisible(not stoppable)
        self.cancel_btn.setVisible(stoppable)
        self.cancel_btn.setEnabled(stoppable)
        self.url_entry.setEnabled(not busy)
        self.table.horizontalHeader().setEnabled(not busy)
        self.table.setEnabled(not busy)
        for check in self.platform_checks.values():
            check.setEnabled(not busy)
        self._update_action_buttons()

    def _cancel(self):
        if self._busy and self.cancel_btn.isEnabled():
            self._cancel_event.set()
            self.cancel_btn.setEnabled(False)
            self.status_label.setText("正在停止，已保存的文件会保留")

    def _report_progress(self, text):
        """后台线程的通道进度 → 主线程状态文本。"""
        post_to_main(self._apply_progress, text)

    def _apply_progress(self, text):
        if self._busy and not self._cancel_event.is_set() and text:
            self.status_label.setText(text)

    def _parse(self):
        if self._busy:
            return
        platforms = self._request_platforms()
        if platforms is None:
            return
        url = self.url_entry.text().strip() or self.DEFAULT_KEYWORD
        kind, _ = tickets_mod.detect_ticket_platform(url)
        platform = tickets_mod.ticket_platform_key((kind or "").split("_", 1)[0])
        if platform and platform not in platforms:
            name = dict(tickets_mod.TICKET_PLATFORM_OPTIONS)[platform]
            self.status_label.setText(f"获取失败，链接所属平台「{name}」未勾选")
            return
        scope = self.QUERY_SCOPE
        self._cancel_event.clear()
        self._set_busy(True, stoppable=True)
        self.status_label.setText(f"正在搜索「{self.DEFAULT_KEYWORD}」…" if url == self.DEFAULT_KEYWORD else "正在获取演出…")

        def work():
            return ticket_desktop.fetch_events(url, scope=scope, platforms=platforms,
                                               cancelled=self._cancel_event.is_set,
                                               progress=self._report_progress)

        def done(payload, err):
            self._set_busy(False)
            if self._cancel_event.is_set():
                self.status_label.setText("已停止获取")
                return
            if err:
                self.status_label.setText("获取失败，请检查票务链接和所选平台")
                return
            self._events, diag, cache_error = payload
            # 默认按演出时间从新到旧；表头仍可手动改序，「取消排序」回到这个顺序。
            self._events = sorted(self._events, key=_event_time_key, reverse=True)
            self._events_original = list(self._events)
            self._sorter.col = -1
            self._sorter.ascending = True
            self.table.horizontalHeader().setSortIndicatorShown(False)
            self._detail_cache.clear()
            self.detail_text.clear()
            self._fill_table()
            if self._events:
                self.table.selectRow(0)
            else:
                self._update_preview()
            tip = "｜" + "，".join(diag) if diag else ""
            scope_cn = "所有"
            empty_tip = ""
            if not self._events and not diag:
                empty_tip = "；可更换关键词/链接"
            self.status_label.setText(
                f"已获取 {len(self._events)} 场演出（{scope_cn}）{tip}{empty_tip}"
                + ("，列表缓存未保存" if cache_error else ""))
            self._update_action_buttons()

        run_bg(work, done, owner=self)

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
        checked = self._checked_rows()
        count = len(self._events)
        text = f"共 {count} 场"
        if checked:
            allowed = len(self._allowed_rows(checked, self._selected_platforms()))
            text += f" · 已勾选 {len(checked)} 场"
            if allowed != len(checked):
                text += f"（范围内 {allowed} 场）"
        self.check_count_label.setText(text if count else "")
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
            self.detail_text.clear()
            self._update_preview()
            return
        ev = self._events[rows[0].row()]
        cached = self._detail_cache.get(self._event_key(ev))
        self.detail_text.setPlainText(self._format_detail(
            ev, cached.to_dict() if cached is not None else None))
        self._update_preview()

    def _event_preview(self, ev):
        """主图来源：优先本地已入库图片，其次封面、海报与首张宣传图。"""
        if ev is None:
            return False, ""
        detail = self._detail_cache.get(self._event_key(ev))
        for source in (detail, ev):
            if source is None:
                continue
            for attr in ("local_cover", "local_poster", "local_images"):
                paths = getattr(source, attr, None) or []
                if paths and isinstance(paths[0], str) and paths[0]:
                    return True, paths[0]
            for attr in ("cover", "poster"):
                url = _preview_url(getattr(source, attr, ""))
                if url:
                    return False, url
            for value in (getattr(source, "images", None) or []):
                url = _preview_url(value)
                if url:
                    return False, url
        return False, ""

    def _update_preview(self):
        if not hasattr(self, "preview"):
            return
        rows = self.table.selectionModel().selectedRows()
        ev = (self._events[rows[0].row()]
              if rows and 0 <= rows[0].row() < len(self._events) else None)
        if ev is None:
            self._preview_key = None
            self._preview_seq += 1
            self._preview_pixmap = QPixmap()
            self.preview.setPixmap(QPixmap())
            self.preview.setText("选中演出后显示主图预览")
            return
        local, source = self._event_preview(ev)
        key = (self._event_key(ev), local, source)
        if key == self._preview_key:
            return
        self._preview_key = key
        self._preview_seq += 1
        seq = self._preview_seq
        self._preview_pixmap = QPixmap()
        self.preview.setPixmap(QPixmap())
        if not source:
            self.preview.setText("当前演出没有封面图")
            return
        self.preview.setText("主图加载中...")

        def work():
            data = source if local else fetch_image(
                source, referer=_preview_referer(source), timeout=15)
            if not data:
                return None
            try:
                return image_qimage(data, max_side=32768)
            except ImageSafetyError:
                return QImage()

        def done(image, err):
            if seq != self._preview_seq or self._disposed:
                return
            pixmap = QPixmap.fromImage(image) if not err and image is not None else QPixmap()
            if pixmap.isNull():
                self.preview.setText("主图加载失败，可重新选择演出重试")
                self._preview_key = None
                return
            self._preview_pixmap = pixmap
            self._fit_preview()

        run_bg(work, done, owner=self)

    def _fit_preview(self):
        if self._preview_pixmap.isNull():
            return
        size = self.preview.size()
        self.preview.setPixmap(self._preview_pixmap.scaled(
            max(1, size.width() - 8), max(1, size.height() - 8),
            Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _archive(self, *, json_path=None):
        if self._busy:
            return
        rows = self._target_rows()
        if not rows:
            return
        events = [self._events[row] for row in rows]
        platforms = self._selected_platforms()
        cache = self._detail_cache.copy()
        self._cancel_event.clear()
        self._set_busy(True, stoppable=True)
        self.status_label.setText("正在导出…" if json_path else "正在入库…")

        def work():
            return ticket_desktop.archive_events(events, cache, platforms=platforms,
                                                  cancelled=self._cancel_event.is_set,
                                                  progress=self._report_progress, json_path=json_path)

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText("导出未完成，请选择可写目录中的新 JSON 文件" if json_path
                                          else "入库未完成，请检查所选演出和保存目录")
                return
            self._detail_cache.update(result.saved)
            self._on_select()
            parts = []
            if result.stopped:
                parts.append("已停止")
            if result.saved:
                parts.append(f"已入库 {len(result.saved)} 场，保存在「票务演出」")
            if result.cached:
                parts.append(f"{result.cached} 场已入库，未重复保存")
            if result.failed:
                parts.append(f"{result.failed} 场入库失败")
            if result.missing:
                parts.append(f"{result.missing} 张图片未保存")
            if result.requires_check:
                parts.append("部分文件保存结果未核实，请先检查目录")
            if result.exported:
                parts.append(f"已导出 JSON 到 {json_path}")
            self.status_label.setText("，".join(parts))

        run_bg(work, done, owner=self)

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

    def _current_url(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows or not self._allowed_rows([rows[0].row()], self._selected_platforms()):
            return ""
        ev = self._events[rows[0].row()]
        detail = self._detail_cache.get(self._event_key(ev))
        return (detail and ticket_desktop.event_url(detail)) or ticket_desktop.event_url(ev)

    def _open_link(self):
        url = self._current_url()
        if url and not self._busy:
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl(url))

    def _export(self):
        total = len(self._target_rows())
        if self._busy or not total:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出演出 JSON（请选择新文件）",
            f"票务演出_已选{total}场.json", "JSON (*.json)")
        if path:
            self._archive(json_path=path)

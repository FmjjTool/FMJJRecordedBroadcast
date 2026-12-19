"""购物页中的闲鱼结果面板；网络、落盘与去重全部交给 L3。"""
from __future__ import annotations

import math
import threading

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImage, QPixmap

from gui_qt.safe_image import ImageSafetyError, image_qimage
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QSizePolicy, QSplitter, QStackedWidget, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.table_columns import configure_table_columns
from toolbox import xianyu_shopping


class XianyuShopPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._rows = []
        self._checks = set()
        self._busy = False
        self._task_seq = 0
        self._drawing = False
        self._cancel = threading.Event()
        self._search_keyword = ""
        self._search_page = 0
        self._search_pages = {}
        self._retry_action = None
        self._detail_snapshot = None
        self._preview_key = None
        self._preview_seq = 0
        self._preview_pixmap = QPixmap()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("闲鱼关键词或完整商品链接")
        self.parse_btn = QPushButton("获取")
        self.parse_btn.clicked.connect(lambda: self.submit_auto(self.input_edit.text()))
        layout.addWidget(self.input_edit)
        layout.addWidget(self.parse_btn)

        card = QFrame()
        card.setProperty("variant", "card")
        body = QVBoxLayout(card)
        body.setContentsMargins(12, 12, 12, 12)
        body.setSpacing(8)
        self.empty_label = QLabel("输入周边关键词或粘贴商品链接后点「获取」")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setProperty("role", "muted")
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["选", "商品标题", "价格", "卖家", "地区", "资料状态"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._checked)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self._open_item())
        self._sorter = table_sort.install_callback(self.table, self._sort_changed,
                                                   skip_columns=(0,), tri_state=True)
        self._columns = configure_table_columns(self.table, fixed={0: 36}, minimums={1: 140},
                                                stretch=(1,), auto_fit=True)
        self.result_stack = QStackedWidget()
        self.result_stack.addWidget(self.empty_label)
        self.result_stack.addWidget(self.table)
        body.addWidget(self.result_stack, 1)

        actions = QHBoxLayout()
        self.all_btn = QPushButton("本页全选")
        self.all_btn.clicked.connect(lambda: self._set_checks(True))
        self.clear_btn = QPushButton("清除勾选")
        self.clear_btn.clicked.connect(lambda: self._set_checks(False))
        self.local_btn = QPushButton("本地资料")
        self.local_btn.clicked.connect(lambda: self._start(xianyu_shopping.list_saved))
        self.open_btn = QPushButton("打开商品")
        self.open_btn.clicked.connect(self._open_item)
        self.save_btn = QPushButton("入库并下载")
        self.save_btn.setProperty("variant", "primary")
        self.save_btn.clicked.connect(self.save_selection)
        for button in (self.all_btn, self.clear_btn):
            actions.addWidget(button)
        self.selection_label = QLabel()
        actions.addWidget(self.selection_label)
        actions.addStretch(1)
        body.addLayout(actions)
        self.pagination = QFrame()
        paging = QHBoxLayout(self.pagination)
        paging.setContentsMargins(0, 0, 0, 0)
        paging.setSpacing(8)
        paging.addStretch(1)
        self.first_btn = QPushButton("首页")
        self.first_btn.clicked.connect(lambda: self._go_page(1))
        self.previous_btn = QPushButton("上一页")
        self.previous_btn.clicked.connect(lambda: self._go_page(self._search_page - 1))
        self.page_label = QLabel()
        self.next_btn = QPushButton("下一页")
        self.next_btn.clicked.connect(lambda: self._go_page(self._search_page + 1))
        for widget in (self.first_btn, self.previous_btn, self.page_label, self.next_btn):
            paging.addWidget(widget)
        body.addWidget(self.pagination)
        output_actions = QHBoxLayout()
        output_actions.addWidget(self.local_btn)
        output_actions.addStretch(1)
        output_actions.addWidget(self.save_btn)
        body.addLayout(output_actions)
        # 与其他购物页保持一致：左侧列表，右侧显示当前商品资料。
        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("xianyuResultsSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(card)

        detail_card = QFrame()
        detail_card.setProperty("variant", "card")
        detail_layout = QVBoxLayout(detail_card)
        detail_layout.setContentsMargins(12, 12, 12, 12)
        detail_layout.setSpacing(8)
        self.detail_caption = QLabel("商品详情")
        self.detail_caption.setProperty("role", "sectionTitle")
        detail_layout.addWidget(self.detail_caption)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setPlaceholderText("选中左侧商品查看资料与图片")
        detail_layout.addWidget(self.detail_text, 1)
        self.pic_label = QLabel("选中商品后显示主图预览")
        self.pic_label.setAlignment(Qt.AlignCenter)
        self.pic_label.setWordWrap(True)
        self.pic_label.setMinimumHeight(180)
        self.pic_label.setMaximumHeight(260)
        self.pic_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.pic_label.setStyleSheet(
            "QLabel { background: palette(alternate-base); border: 1px solid palette(shadow); "
            "border-radius: 6px; color: palette(placeholder-text); }")
        detail_layout.addWidget(self.pic_label)
        detail_actions = QHBoxLayout()
        detail_actions.addStretch(1)
        detail_actions.addWidget(self.open_btn)
        detail_layout.addLayout(detail_actions)
        splitter.addWidget(detail_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([620, 420])
        splitter.splitterMoved.connect(lambda *_: self._fit_preview())
        layout.addWidget(splitter, 1)

        feedback = QHBoxLayout()
        self.status_label = QLabel("输入闲鱼关键词或商品链接后点「获取」")
        self.status_label.setWordWrap(True)
        feedback.addWidget(self.status_label, 1)
        self.retry_btn = QPushButton("重试")
        self.retry_btn.clicked.connect(self._retry)
        feedback.addWidget(self.retry_btn)
        self.cancel_btn = QPushButton("停止")
        self.cancel_btn.clicked.connect(self._stop)
        feedback.addWidget(self.cancel_btn)
        layout.addLayout(feedback)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.progress.hide()
        self._sync_actions()

    def embed_input(self):
        self.input_edit.hide()
        self.parse_btn.hide()

    def submit_text(self, text):
        self._start(lambda: xianyu_shopping.fetch_detail(
            text, on_log=self._task_log, is_cancelled=self._cancel.is_set))

    def submit_auto(self, text):
        """统一入口：商品链接解析，普通文本搜索。"""
        if not xianyu_shopping.is_item_reference(text):
            return self.submit_search(text)
        return self.submit_text(text)

    def submit_search(self, text):
        text = str(text or "").strip()
        self._start(lambda: xianyu_shopping.search(text, on_log=self._task_log,
                                                 is_cancelled=self._cancel.is_set, page=1),
                    search=(text, 1, True))

    def _go_page(self, page):
        if self._busy or not self._search_page or page < 1:
            return
        if page in self._search_pages:
            self._show_search_page(page)
            return
        current = self._search_pages[self._search_page]
        if page != self._search_page + 1 or not current.get("has_more"):
            return
        keyword = self._search_keyword
        self._start(lambda: xianyu_shopping.search(keyword, on_log=self._task_log,
                                                 is_cancelled=self._cancel.is_set, page=page),
                    search=(keyword, page, False))

    def _show_search_page(self, page):
        result = self._search_pages[page]
        self._search_page = page
        self._rows = result["items"]
        self.status_label.setText(result.get("summary", "已读取缓存商品"))
        self._retry_action = None
        self._draw()

    def _retry(self):
        if not self._busy and self._retry_action:
            self._retry_action()

    def _start(self, operation, *, saving=False, search=None):
        if self._busy:
            return
        self._cancel.clear()
        self._retry_action = None
        self._busy = True
        self._task_seq += 1
        task_seq = self._task_seq
        # L3 持有本次任务的回调，排队中的旧反馈不能借用新任务的状态。
        self._task_log = lambda message: self._log(message, task_seq)
        self._task_progress = lambda event: self._on_progress(event, task_seq)
        self.parse_btn.setEnabled(False)  # 合并页监听此状态，锁定平台与输入操作。
        self.progress.setRange(0, 0)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setTextVisible(False)
        self.progress.show()
        self.status_label.setText(
            "正在保存闲鱼商品资料与图片" if saving else
            (f"正在抓取闲鱼第 {search[1]} 页商品" if search else "正在抓取闲鱼商品资料"))
        self._sync_actions()

        def done(result, error):
            if self._disposed or task_seq != self._task_seq or not self._busy:
                return
            self._busy = False
            self.parse_btn.setEnabled(True)
            cancelled = self._cancel.is_set() or bool((result or {}).get("cancelled"))
            partial = bool((result or {}).get("failures"))
            if cancelled or error or partial:
                state = "已取消" if cancelled else ("未完整保存" if partial else "失败")
                if self.progress.maximum() == 0:
                    self.progress.setRange(0, 1)
                    self.progress.setValue(0)
                    self.progress.setFormat(state)
                else:
                    self.progress.setFormat(f"%p% · {state}")
                self.progress.setTextVisible(True)
            else:
                self.progress.hide()
            self._sync_actions()
            if error:
                self.status_label.setText("已停止闲鱼任务" if cancelled else "闲鱼任务未完成，请稍后重试")
                self._retry_action = lambda: self._start(operation, saving=saving, search=search)
                self._sync_actions()
                return
            self.status_label.setText(result.get("summary", "已完成"))
            if saving:
                updates = {row["item_id"]: row for row in result.get("items", [])}
                for row in self._known_rows():
                    if update := updates.get(row["item_id"]):
                        row.update(update)
                errors = result.get("failures", [])
                if errors:
                    self.status_label.setText(result["summary"] + "；" + errors[0]["error"])
                self._draw()
            elif search is not None:
                keyword, page, reset = search
                if reset:
                    self._search_pages.clear()
                    self._checks.clear()
                self._search_keyword = keyword
                self._search_pages[page] = dict(result, items=list(result.get("items", [])))
                self._show_search_page(page)
            else:
                self._search_keyword = ""
                self._search_page = 0
                self._search_pages.clear()
                self._rows = list(result.get("items", []))
                self._checks.clear()
                self._draw()

        run_bg(operation, done, owner=self)

    def _feedback_current(self, task_seq):
        return (not self._disposed and self._busy and task_seq == self._task_seq
                and not self._cancel.is_set())

    def _log(self, message, task_seq):
        message = str(message)

        def apply():
            if self._feedback_current(task_seq):
                self.status_label.setText(message)

        post_to_main(apply)

    def _on_progress(self, event, task_seq):
        if not isinstance(event, dict):
            return
        # 只复制展示字段；不在 UI 计算商品、图片或字节的业务进度。
        message = str(event.get("message") or "")
        progress = event.get("progress")
        if (isinstance(progress, bool) or not isinstance(progress, (int, float))
                or not math.isfinite(progress)):
            progress = None
        elif progress is not None:
            progress = max(0.0, min(1.0, progress))

        def apply():
            if not self._feedback_current(task_seq):
                return
            if message:
                self.status_label.setText(message)
            if progress is None:
                self.progress.setRange(0, 0)
                self.progress.setTextVisible(False)
            else:
                self.progress.setRange(0, 1000)
                self.progress.setValue(round(progress * 1000))
                self.progress.setTextVisible(True)

        post_to_main(apply)

    def _stop(self):
        self._cancel.set()
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("已请求停止，将保留已保存的商品资料")

    def _current(self):
        selected = self.table.selectionModel().selectedRows()
        item = self.table.item(selected[0].row(), 1) if selected else None
        return item.data(Qt.UserRole) if item else None

    def _selection_changed(self):
        if self._drawing:
            return
        self._update_detail_panel()
        self._sync_actions()

    def _update_detail_panel(self):
        row = self._current()
        snapshot = dict(row) if row else None
        if snapshot == self._detail_snapshot:
            return
        self._detail_snapshot = snapshot
        if not row:
            self.detail_text.clear()
            self._preview_image(None)
            return
        lines = [
            f"标题：{row.get('title') or '—'}",
            f"价格：{row.get('price') or '—'}",
            f"卖家：{row.get('seller') or '—'}",
            f"地区：{row.get('location') or '—'}",
            f"商品 ID：{row.get('item_id') or '—'}",
            f"资料状态：{'已入库' if row.get('saved') else '待入库'}",
        ]
        if row.get("sales"):
            lines.append(f"销量：{row['sales']}")
        if row.get("status"):
            lines.append(f"商品状态：{row['status']}")
        image_scope = row.get("image_scope")
        image_label = {"search": "搜索封面", "detail": "详情图片"}.get(image_scope, "当前预览")
        lines.append(f"{image_label}：{row.get('image_count') or 0} 张")
        if image_scope == "search":
            lines.append("完整图片数量将在入库时获取")
        if row.get("description"):
            lines.extend(("", "商品描述", str(row["description"])))
        if row.get("url"):
            lines.extend(("", f"链接：{row['url']}"))
        self.detail_text.setPlainText("\n".join(lines))
        self._preview_image(row)

    def _preview_image(self, row):
        images = (row.get("images") or []) if row else []
        image = images[0] if images else ""
        key = (row.get("item_id"), image, bool(row.get("saved"))) if row else None
        if key == self._preview_key:
            return
        self._preview_key = key
        self._preview_seq += 1
        seq = self._preview_seq
        self._preview_pixmap = QPixmap()
        self.pic_label.clear()
        if not row or not image:
            self.pic_label.setText("当前商品没有主图" if row else "选中商品后显示主图预览")
            return
        self.pic_label.setText("正在加载主图")

        def work():
            data = xianyu_shopping.preview_image(
                row["item_id"], image,
                is_cancelled=lambda: self._disposed or seq != self._preview_seq)
            if not data:
                return None
            try:
                return image_qimage(data, max_side=32768)
            except ImageSafetyError:
                return QImage()

        def done(data, error):
            if seq != self._preview_seq or self._disposed:
                return
            pixmap = QPixmap.fromImage(data) if not error and data is not None else QPixmap()
            if pixmap.isNull():
                self.pic_label.setText("主图预览失败，可重新选择商品重试")
                self._preview_key = None
                return
            self._preview_pixmap = pixmap
            self._fit_preview()

        run_bg(work, done, owner=self)

    def _fit_preview(self):
        if not self._preview_pixmap.isNull():
            size = self.pic_label.size()
            self.pic_label.setPixmap(self._preview_pixmap.scaled(
                max(1, size.width() - 8), max(1, size.height() - 8),
                Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "pic_label"):
            self._fit_preview()

    def _open_item(self):
        if row := self._current():
            # URL 仅来自 L3 规范化的官方商品链接。
            QDesktopServices.openUrl(QUrl(row["url"]))

    def _checked(self, item):
        if self._drawing or item.column() != 0:
            return
        row = item.data(Qt.UserRole)
        if row:
            if item.checkState() == Qt.Checked:
                if row["item_id"] not in self._checks and len(self._checks) >= 30:
                    self._drawing = True
                    try:
                        item.setCheckState(Qt.Unchecked)
                    finally:
                        self._drawing = False
                    self.status_label.setText("每次最多勾选 30 件，可右键清除勾选后继续")
                else:
                    self._checks.add(row["item_id"])
            else:
                self._checks.discard(row["item_id"])
        self._sync_actions()

    def _set_checks(self, checked):
        if checked:
            ids = [row["item_id"] for row in self._rows if row["item_id"] not in self._checks]
            available = max(0, 30 - len(self._checks))
            self._checks.update(ids[:available])
            if len(ids) > available:
                self.status_label.setText("每次最多勾选 30 件，可右键清除勾选后继续")
        else:
            self._checks.clear()
        self._draw()

    def _known_rows(self):
        """当前搜索的全部已访问页；只用于展示状态和跨页勾选。"""
        if self._search_page:
            return [row for result in self._search_pages.values() for row in result["items"]]
        return self._rows

    def _sort_changed(self, *_):
        self._draw()

    def _draw(self):
        current = self._current()
        current_id = current.get("item_id") if current else ""
        rows = list(self._rows)
        keys = {1: "title", 2: "price", 3: "seller", 4: "location", 5: "saved"}
        if self._sorter.col in keys:
            key = keys[self._sorter.col]
            rows = table_sort.sort_records(rows, lambda row: table_sort.sort_key(row.get(key)),
                                            self._sorter.ascending)
        self._drawing = True
        try:
            self.table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
                check.setData(Qt.UserRole, row)
                check.setCheckState(Qt.Checked if row["item_id"] in self._checks else Qt.Unchecked)
                self.table.setItem(index, 0, check)
                values = (row.get("title"), row.get("price"), row.get("seller"),
                          row.get("location"), "已入库" if row.get("saved") else "待入库")
                for col, value in enumerate(values, 1):
                    cell = QTableWidgetItem(str(value or "—"))
                    cell.setToolTip(str(value or "") + ("\n" + row["url"] if col == 1 else ""))
                    cell.setData(Qt.UserRole, row)
                    self.table.setItem(index, col, cell)
            if rows:
                selected = next((index for index, row in enumerate(rows)
                                 if row["item_id"] == current_id), 0)
                self.table.setCurrentCell(selected, 1)
                self.table.selectRow(selected)
        finally:
            self._drawing = False
        self.result_stack.setCurrentWidget(self.table if rows else self.empty_label)
        if not rows:
            self.empty_label.setText("当前没有商品，可更换关键词重试，或点「本地资料」查看已保存商品")
        self._selection_changed()

    def _sync_actions(self):
        self.save_btn.setEnabled(not self._busy and bool(self._checks or self._current()))
        self.save_btn.setText(f"入库并下载 {len(self._checks)} 件" if self._checks else "入库并下载")
        self.selection_label.setText(f"已勾选 {len(self._checks)} 件" if self._checks else "")
        self.all_btn.setEnabled(not self._busy and bool(self._rows))
        self.clear_btn.setEnabled(not self._busy and bool(self._checks))
        self.input_edit.setEnabled(not self._busy)
        self.local_btn.setEnabled(not self._busy)
        self.open_btn.setEnabled(not self._busy and bool(self._current()))
        self.cancel_btn.setEnabled(self._busy and not self._cancel.is_set())
        self.retry_btn.setVisible(bool(self._retry_action))
        self.retry_btn.setEnabled(not self._busy)
        self.pagination.setVisible(bool(self._search_page))
        self.first_btn.setEnabled(not self._busy and self._search_page > 1)
        self.previous_btn.setEnabled(not self._busy and self._search_page > 1)
        current = self._search_pages.get(self._search_page, {})
        self.next_btn.setEnabled(not self._busy and bool(current.get("has_more")))
        self.page_label.setText(f"第 {self._search_page} 页 · 本页 {len(self._rows)} 件")

    def selected_products(self):
        if self._checks:
            return list({row["item_id"]: row for row in self._known_rows()
                         if row["item_id"] in self._checks}.values())
        row = self._current()
        return [row] if row else []

    def save_selection(self):
        rows = self.selected_products()
        items = [{"item_id": row["item_id"]} for row in rows]
        if self._busy or not items:
            return
        confirm = QMessageBox(self)
        confirm.setWindowTitle("商品入库")
        confirm.setText(f"将 {len(items)} 件闲鱼商品保存到本地资料库？")
        confirm.setInformativeText("将读取商品详情并下载图片到「闲鱼商品」目录；已完整保存的商品会跳过。")
        cancel = confirm.addButton("取消", QMessageBox.RejectRole)
        confirm.addButton("入库", QMessageBox.AcceptRole)
        confirm.setDefaultButton(cancel)
        confirm.setEscapeButton(cancel)
        confirm.exec()
        clicked = confirm.clickedButton()
        if clicked is not None and confirm.buttonRole(clicked) == QMessageBox.ButtonRole.AcceptRole:
            if not self._search_page and len(rows) == 1 and not rows[0].get("saved"):
                save, data = xianyu_shopping.save_detail, rows[0]
            else:
                save, data = xianyu_shopping.save_items, items
            self._start(lambda: save(data, on_log=self._task_log, on_progress=self._task_progress,
                                     is_cancelled=self._cancel.is_set), saving=True)

    def has_active_tasks(self):
        return self._busy

    def on_theme_changed(self):
        # 主题切换会改变表格边框占用，沿用统一列宽控制器重新适配视口。
        self._columns.resume()
        self._columns.timer.start(0)

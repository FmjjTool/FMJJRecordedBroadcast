"""腾讯文档采集版本的只读窗口；文件访问统一经 version_service。"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QFont, QTextCharFormat, QTextCursor, QTextImageFormat
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QProgressBar, QPushButton, QSplitter, QStackedWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from gui_qt import table_columns, table_sort
from gui_qt.common import run_bg
from toolbox.tcdoc import version_service
from toolbox.tcdoc.preview_images import PreviewBatch, version_resources
from gui_qt.tcdoc_image_resources import RasterTextBrowser

PAGE_SIZE = 200
BODY_CHUNK_SIZE = 65536
BODY_DISPLAY_CHARS = 8 * 1024 * 1024
BODY_DISPLAY_BYTES = 32 * 1024 * 1024
_READ_FAILURES = frozenset(("resources", "timeout", "changed", "busy", "unavailable", "cancelled"))


class _PreviewError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _checkpoint(cancelled, deadline=None):
    # The worker only captures an Event and a clock, never a Qt object.
    def check():
        if cancelled.is_set():
            raise _PreviewError("cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise _PreviewError("timeout")
    return check


def _failure(action, error):
    reason = getattr(error, "reason", "")
    messages = {
        "resources": "超过显示或读取资源上限，请选择较小的工作表或正文后重试",
        "timeout": "超过读取时间上限，请刷新后重试",
        "changed": "采集版本发生变化，请刷新后重试",
        "busy": "采集版本正在更新，请稍后重试",
        "unavailable": "受控读取暂不可用，请稍后重试",
        "cancelled": "读取已取消，请重新选择",
    }
    return f"{action}失败：{messages.get(reason, '文件可能损坏或已移走，请刷新后重试')}"


def _run_preview(work, done):
    # common.run_bg transports failures as text. Preserve only known categories,
    # without exposing native messages, file paths or arbitrary exception text.
    def guarded():
        try:
            return work()
        except Exception as error:
            reason = getattr(error, "reason", "")
            raise _PreviewError(reason if type(reason) is str and reason in _READ_FAILURES
                                else "operation") from None

    def delivered(value, error):
        if error:
            reason = error if type(error) is str and error in _READ_FAILURES else "operation"
            error = _PreviewError(reason)
        done(value, error)
    return run_bg(guarded, delivered)


def _display(value):
    return "" if value is None else str(value)


class _VersionText(RasterTextBrowser):
    """只显示纯文字和已校验的内置资源，不加载 URL 或本地文件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("tcdocVersionText")
        self.setStyleSheet(
            "QTextBrowser#tcdocVersionText { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 6px; padding: 8px; }")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self._sizes = {}

    def begin_content(self, title, batch=None):
        if batch is None:
            self.clear()
        else:
            self.begin_pixels(batch)
        self._sizes = {}
        cursor = self.textCursor()
        heading = QTextCharFormat()
        heading.setFontWeight(QFont.Bold)
        cursor.insertText(str(title or ""), heading)
        cursor.insertBlock()
        cursor.setCharFormat(QTextCharFormat())
        self.setTextCursor(cursor)

    def append_text(self, text):
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(str(text or ""), QTextCharFormat())

    def append_images(self, images, batch):
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        for index, (name, pixels) in enumerate(images):
            cursor.insertBlock()
            cursor.insertText(str(name or "图片"))
            cursor.insertBlock()
            try:
                url = QUrl(f"tcdoc-preview:/{batch.identity}/{index}/0")
                item = self.add_pixels(url.toString(), pixels)
            except (ValueError, RuntimeError, AttributeError):
                cursor.insertText("该图片未保存在此版本中")
                continue
            self._sizes[url.toString()] = (item["width"], item["height"])
            fmt = QTextImageFormat()
            fmt.setName(url.toString())
            width = min(item["width"], max(120, self.viewport().width() - 32))
            fmt.setWidth(width)
            fmt.setHeight(width * item["height"] / max(1, item["width"]))
            cursor.insertImage(fmt)
        self.moveCursor(QTextCursor.Start)

    def show_content(self, title, text, images, batch=None):
        self.begin_content(title, batch)
        self.append_text(text)
        self.append_images(images, batch)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self._sizes:
            return
        selection = self.textCursor()
        scroll = self.verticalScrollBar().value()
        block = self.document().firstBlock()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid() and fragment.charFormat().isImageFormat():
                    fmt = fragment.charFormat().toImageFormat()
                    size = self._sizes.get(fmt.name())
                    if size:
                        width = min(size[0], max(120, self.viewport().width() - 32))
                        fmt.setWidth(width)
                        fmt.setHeight(width * size[1] / max(1, size[0]))
                        cursor = QTextCursor(self.document())
                        cursor.setPosition(fragment.position())
                        cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                        cursor.setCharFormat(fmt)
                iterator += 1
            block = block.next()
        self.setTextCursor(selection)
        self.verticalScrollBar().setValue(scroll)


def _combo():
    box = QComboBox()
    box.setEditable(True)
    box.setInsertPolicy(QComboBox.NoInsert)
    box.setMinimumWidth(160)
    box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(8)
    box.setFocusPolicy(Qt.StrongFocus)
    box.completer().setFilterMode(Qt.MatchContains)
    box.completer().setCaseSensitivity(Qt.CaseInsensitive)
    box.completer().setCompletionMode(QCompleter.PopupCompletion)
    box.currentTextChanged.connect(box.setToolTip)
    return box


def _combo_data(box):
    index, text = box.currentIndex(), box.currentText()
    if index >= 0 and box.itemText(index) == text:
        return box.itemData(index)
    matches = [i for i in range(box.count()) if box.itemText(i) == text]
    return box.itemData(matches[0]) if len(matches) == 1 else None


class TcDocVersionsDialog(QDialog):
    """一个文档的独立历史预览，关闭后继续使用主页面的最新数据。"""

    def __init__(self, doc: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("采集版本")
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setProperty("windowSurface", True)
        self.setMinimumSize(720, 520)
        self.resize(1040, 720)
        self._doc = dict(doc)
        self._closed = False
        self._loading = False
        self._request = 0
        self._request_cancel = threading.Event()
        self._view_request = 0
        self._view_cancel = threading.Event()
        self._asset_request = 0
        self._version = ""
        self._package_stamp = ""
        self._content = {}
        self._shown_rows = []
        self._sort_column, self._descending = "", False
        self._history_status = ""
        self._page = self._pages = 1
        self._render = 0
        self._positioned = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        controls = QFrame()
        controls.setObjectName("tcdocVersionControls")
        controls.setProperty("variant", "card")
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(12, 12, 12, 12)
        controls_layout.setSpacing(8)
        identity = QLabel(str(doc.get("name") or "腾讯文档"))
        identity.setTextFormat(Qt.PlainText)
        identity.setWordWrap(True)
        controls_layout.addWidget(identity)
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(QLabel("采集版本"))
        self.version_combo = _combo()
        self.version_combo.lineEdit().setPlaceholderText("按采集时间或版本号搜索")
        self.version_combo.currentTextChanged.connect(self._selection_changed)
        self.version_combo.lineEdit().returnPressed.connect(self.open_selected)
        bar.addWidget(self.version_combo, 1)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(self.refresh_btn)
        self.open_btn = QPushButton("打开版本")
        self.open_btn.setProperty("variant", "primary")
        self.open_btn.clicked.connect(self.open_selected)
        bar.addWidget(self.open_btn)
        controls_layout.addLayout(bar)
        layout.addWidget(controls)

        status_panel = QFrame()
        status_panel.setObjectName("tcdocVersionStatus")
        status_panel.setProperty("variant", "card")
        status_layout = QVBoxLayout(status_panel)
        status_layout.setContentsMargins(12, 10, 12, 10)
        status_layout.setSpacing(8)
        self.status = QLabel("正在读取采集版本…")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        status_layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(6)
        status_layout.addWidget(self.progress)
        layout.addWidget(status_panel)

        self.stack = QStackedWidget()
        self.empty = QLabel("正在读取采集版本…")
        self.empty.setObjectName("tcdocVersionsEmpty")
        self.empty.setStyleSheet(
            "QLabel#tcdocVersionsEmpty { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 8px; padding: 12px; }")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setProperty("role", "muted")
        self.stack.addWidget(self.empty)
        self.table_panel = self._build_table()
        self.stack.addWidget(self.table_panel)
        self.body_panel = QWidget()
        bv = QVBoxLayout(self.body_panel)
        bv.setContentsMargins(0, 0, 0, 0)
        bv.setSpacing(8)
        page_controls = QFrame()
        page_controls.setObjectName("tcdocVersionPageControls")
        page_controls.setProperty("variant", "card")
        page_bar = QHBoxLayout(page_controls)
        page_bar.setContentsMargins(12, 10, 12, 10)
        page_bar.setSpacing(8)
        page_bar.addWidget(QLabel("页面"))
        self.page_combo = _combo()
        self.page_combo.activated.connect(self._show_body)
        self.page_combo.lineEdit().returnPressed.connect(self._show_body)
        page_bar.addWidget(self.page_combo, 1)
        bv.addWidget(page_controls)
        self.body_view = _VersionText()
        bv.addWidget(self.body_view, 1)
        self.stack.addWidget(self.body_panel)
        layout.addWidget(self.stack, 1)
        footer_panel = QFrame()
        footer_panel.setObjectName("tcdocVersionsFooter")
        footer_panel.setProperty("variant", "card")
        footer_layout = QHBoxLayout(footer_panel)
        footer_layout.setContentsMargins(12, 10, 12, 10)
        footer = QDialogButtonBox()
        back = footer.addButton("返回最新", QDialogButtonBox.RejectRole)
        back.setToolTip("关闭历史预览，返回主页面查看最新数据")
        footer.rejected.connect(self.close)
        footer_layout.addWidget(footer)
        layout.addWidget(footer_panel)
        QTimer.singleShot(0, self.refresh)

    def _build_table(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        sheet_controls = QFrame()
        sheet_controls.setObjectName("tcdocVersionSheetControls")
        sheet_controls.setProperty("variant", "card")
        bar = QHBoxLayout(sheet_controls)
        bar.setContentsMargins(12, 10, 12, 10)
        bar.setSpacing(8)
        bar.addWidget(QLabel("工作表"))
        self.sheet_combo = _combo()
        self.sheet_combo.activated.connect(self._show_sheet)
        self.sheet_combo.lineEdit().returnPressed.connect(self._show_sheet)
        bar.addWidget(self.sheet_combo, 1)
        layout.addWidget(sheet_controls)
        split = QSplitter(Qt.Vertical)
        split.setChildrenCollapsible(False)
        host = QWidget()
        table_layout = QVBoxLayout(host)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(8)
        self.table = QTableWidget()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.cellDoubleClicked.connect(self._show_row)
        self.table.setToolTip("双击一行查看完整字段及该行已保存的图片")
        self.sorter = table_sort.install_callback(
            self.table, self._sort_changed, skip_columns=(), tri_state=True)
        table_layout.addWidget(self.table, 1)
        paging_panel = QFrame()
        paging_panel.setObjectName("tcdocVersionPaging")
        paging_panel.setProperty("variant", "card")
        paging = QHBoxLayout(paging_panel)
        paging.setContentsMargins(12, 10, 12, 10)
        paging.setSpacing(8)
        self.page_label = QLabel("")
        paging.addWidget(self.page_label)
        paging.addStretch(1)
        self.first_btn = QPushButton("首页")
        self.prev_btn = QPushButton("上一页")
        self.next_btn = QPushButton("下一页")
        self.last_btn = QPushButton("末页")
        for button, delta in ((self.first_btn, "first"), (self.prev_btn, "previous"),
                              (self.next_btn, "next"), (self.last_btn, "last")):
            button.clicked.connect(lambda _checked=False, action=delta: self._turn_page(action))
            paging.addWidget(button)
        table_layout.addWidget(paging_panel)
        split.addWidget(host)
        self.detail = _VersionText()
        self.detail.setPlaceholderText("双击一行查看完整字段及历史图片")
        split.addWidget(self.detail)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        split.setSizes([330, 130])
        layout.addWidget(split, 1)
        return panel

    def _alive(self, request):
        return not self._closed and isValid(self) and request == self._request

    def _selected_id(self):
        return _combo_data(self.version_combo) or ""

    def _selection_changed(self, *_args):
        self.open_btn.setEnabled(bool(self._selected_id()) and not self._loading)

    def _busy(self, value):
        self._loading = bool(value)
        self.progress.setVisible(value)
        self.refresh_btn.setEnabled(not value)
        self.version_combo.setEnabled(not value)
        self.open_btn.setEnabled(not value and bool(self._selected_id()))

    def _show_empty(self, message):
        self.empty.setText(message)
        self.stack.setCurrentWidget(self.empty)

    def _cancel_view(self):
        self._view_cancel.set()
        self._view_cancel = threading.Event()
        self._view_request += 1
        self._render += 1
        self._asset_request += 1
        previous = getattr(self, "_asset_batch", None)
        if previous is not None:
            previous.cancel()
        self._asset_batch = None
        self._shown_rows = []
        self.table.clearContents()
        self.table.setRowCount(0)
        self.table.horizontalHeader().setVisible(False)
        self.detail.clear()
        self.body_view.clear()
        self.page_label.clear()
        for button in (self.first_btn, self.prev_btn, self.next_btn, self.last_btn):
            button.setEnabled(False)

    def _begin_request(self, message):
        self._request_cancel.set()
        self._request_cancel = threading.Event()
        self._request += 1
        self._cancel_view()
        self._version = self._package_stamp = ""
        self._content = {}
        self.sheet_combo.clear()
        self.page_combo.clear()
        self._show_empty(message)
        return self._request, _checkpoint(self._request_cancel, time.monotonic() + 60)

    def _view_alive(self, request, view_request):
        return self._alive(request) and view_request == self._view_request

    def refresh(self):
        keep = self._selected_id()
        request, check = self._begin_request("正在读取采集版本…")
        doc_key = self._doc["key"]
        self.version_combo.clear()
        self._busy(True)
        self.status.setText("正在读取采集版本…")

        def work():
            rows, seen = [], set()
            offset, stamp, signature = 0, "", None
            while True:
                check()
                data = version_service.read_local_index(doc_key, offset=offset,
                    limit=PAGE_SIZE, expected_index=stamp, check=check)["result"]
                check()
                current = (data["index_stamp"], data["total"], data["invalid_count"])
                if signature is None:
                    signature = current
                if (current != signature or data["offset"] != offset
                        or data["total"] > 20000):
                    raise _PreviewError("changed")
                for row in data["rows"]:
                    if row["version_id"] in seen:
                        raise _PreviewError("changed")
                    seen.add(row["version_id"])
                    rows.append(row)
                next_offset = data["next_offset"]
                if next_offset == -1:
                    if len(rows) != data["total"]:
                        raise _PreviewError("changed")
                    return rows
                if next_offset != len(rows) or next_offset <= offset:
                    raise _PreviewError("changed")
                offset, stamp = next_offset, data["index_stamp"]

        def done(rows, error):
            if not self._alive(request):
                return
            self._busy(False)
            if error:
                message = _failure("读取采集版本", error)
                self.status.setText(message)
                self._show_empty(message)
                return
            self.version_combo.blockSignals(True)
            self.version_combo.clear()
            for row in rows or []:
                source = "表格" if row.get("source") == "tables" else "正文"
                note = " · 部分采集" if row.get("complete") is False else ""
                self.version_combo.addItem(f"{row.get('label') or row['version_id']} · {source}{note}", row["version_id"])
            index = self.version_combo.findData(keep)
            self.version_combo.setCurrentIndex(index if index >= 0 else (0 if rows else -1))
            self.version_combo.blockSignals(False)
            self._selection_changed()
            if rows:
                self.status.setText(f"共 {len(rows)} 个采集版本，选择后点「打开版本」")
                self._show_empty(f"已找到 {len(rows)} 个采集版本，请从上方选择后点「打开版本」查看")
            else:
                self._show_empty("还没有采集版本，请先同步表格或抓取正文，再点「刷新」")
                self.status.setText("当前文档还没有采集版本，完成一次采集后可在此打开")

        _run_preview(work, done)

    def open_selected(self):
        version = self._selected_id()
        if not version:
            self.status.setText("请从列表选择采集版本后再打开")
            return
        request, check = self._begin_request("正在打开采集版本…")
        doc_key = self._doc["key"]
        self._busy(True)
        self.status.setText("正在打开采集版本…")

        def done(content, error):
            if not self._alive(request):
                return
            self._busy(False)
            if error:
                message = _failure("打开采集版本", error)
                self.status.setText(message)
                self._show_empty(message)
                return
            self._version = version
            self._content = content
            self._package_stamp = content["package_stamp"]
            meta = content.get("meta") or {}
            state = "部分采集，可能含此前保留内容" if meta.get("complete") is False else "采集已完成"
            missing = int(meta.get("missing_images") or 0)
            self._history_status = (f"历史只读 · {meta.get('label') or version} · {state}"
                                    + (f" · 缺图 {missing} 张" if missing else ""))
            self.status.setText(self._history_status)
            self.sheet_combo.clear()
            self.page_combo.clear()
            for index, sheet in enumerate(content.get("sheets") or []):
                if not sheet.get("skipped"):
                    self.sheet_combo.addItem(str(sheet.get("tab_name") or "工作表"), index)
            for index, page in enumerate(content.get("pages") or []):
                self.page_combo.addItem(str(page.get("title") or f"第 {index + 1} 篇"), index)
            if self.sheet_combo.count():
                self.stack.setCurrentWidget(self.table_panel)
                self._show_sheet()
            elif self.page_combo.count():
                self.stack.setCurrentWidget(self.body_panel)
                self._show_body()
            else:
                self._show_empty("该次采集没有可预览的表格或正文，请选择其他版本")

        def work():
            check()
            data = version_service.read_local_version(doc_key, version, check=check)["result"]
            check()
            return data
        _run_preview(work, done)

    def _sheet(self):
        number = _combo_data(self.sheet_combo)
        sheets = self._content.get("sheets") or []
        return sheets[number] if isinstance(number, int) and 0 <= number < len(sheets) else {}

    def _show_sheet(self, *_args):
        self.sorter.col, self.sorter.ascending = -1, True
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self._sort_changed(-1, True)

    def _sort_changed(self, column, ascending):
        self._sort_column = str(column) if 0 <= column <= len(self._sheet().get("columns") or []) else ""
        self._descending = not ascending
        self._page = 1
        self._fill_table()

    def _turn_page(self, action):
        self._page = {"first": 1, "previous": max(1, self._page - 1),
                      "next": min(self._pages, self._page + 1), "last": self._pages}[action]
        self._fill_table()

    def _fill_table(self):
        self._cancel_view()
        sheet = self._sheet()
        if not sheet or not self._version:
            self.progress.setVisible(False)
            self.status.setText("请从列表选择历史工作表后重试")
            return
        request, view_request = self._request, self._view_request
        doc_key, version, stamp = self._doc["key"], self._version, self._package_stamp
        tab_id, page = sheet["tab_id"], self._page
        sort_column, descending = self._sort_column, self._descending
        check = _checkpoint(self._view_cancel, time.monotonic() + 60)
        self.progress.setVisible(True)
        self.status.setText("正在读取历史工作表…")

        def work():
            check()
            data = version_service.read_local_table_page(doc_key, version, tab_id,
                expected_stamp=stamp, page=page, page_size=PAGE_SIZE,
                sort_column=sort_column, descending=descending, check=check)["result"]
            check()
            if data["package_stamp"] != stamp or data["sheet"] != sheet:
                raise _PreviewError("changed")
            return data

        def done(data, error):
            if not self._view_alive(request, view_request):
                return
            self.progress.setVisible(False)
            if error:
                self.status.setText(_failure("读取历史工作表", error))
                return
            self._page, self._pages = data["page"], data["pages"]
            self._shown_rows = data["rows"]
            self.status.setText(self._history_status)
            self._render_table(data["sheet"], data["total"])
        _run_preview(work, done)

    def _render_table(self, sheet, total):
        serial = self._render
        columns = sheet.get("columns") or []
        names = [str(c.get("name") or "") if isinstance(c, dict) else str(c) for c in columns]
        self.table.setColumnCount(len(names) + 1)
        self.table.setHorizontalHeaderLabels(["行号"] + names)
        self.table.clearContents()
        self.table.setRowCount(len(self._shown_rows))
        self.table.horizontalHeader().setVisible(bool(self._shown_rows))
        self.page_label.setText(f"第 {self._page} / {self._pages} 页 · 共 {total:,} 条".replace(",", " "))
        for button in (self.first_btn, self.prev_btn):
            button.setEnabled(self._page > 1)
        for button in (self.next_btn, self.last_btn):
            button.setEnabled(self._page < self._pages)
        table_columns.configure_table_columns(
            self.table, fixed={0: 48},
            minimums={i: 120 for i in range(1, len(names) + 1)},
            stretch=range(1, len(names) + 1), auto_fit=True, allow_horizontal_scroll=True)

        def render(start=0):
            if self._closed or serial != self._render:
                return
            for row_index in range(start, min(start + 20, len(self._shown_rows))):
                row = self._shown_rows[row_index]
                values = [_display(row.get("row_no"))] + [_display((row.get("values") or {}).get(name, "")) for name in names]
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value.replace("\n", " / "))
                    item.setToolTip(value)
                    self.table.setItem(row_index, column, item)
            if start + 20 < len(self._shown_rows):
                QTimer.singleShot(0, lambda: render(start + 20))
        render()

    def _show_row(self, row, _column):
        if not 0 <= row < len(self._shown_rows):
            return
        record = self._shown_rows[row]
        text = "\n\n".join(f"{key}\n{value}" for key, value in (record.get("values") or {}).items())
        self._load_images(self.detail, f"第 {record.get('row_no') or row + 1} 行", text, record.get("images") or [])

    def _show_body(self, *_args):
        number = _combo_data(self.page_combo)
        pages = self._content.get("pages") or []
        self._cancel_view()
        if not isinstance(number, int) or not 0 <= number < len(pages):
            self.progress.setVisible(False)
            self.status.setText("请从列表选择正文页面后重试")
            return
        page = pages[number]
        total = page["total_chars"]
        if total > BODY_DISPLAY_CHARS:
            self.progress.setVisible(False)
            self.status.setText(_failure("读取历史正文", _PreviewError("resources")))
            return
        request, view_request = self._request, self._view_request
        doc_key, version, stamp = self._doc["key"], self._version, self._package_stamp
        page_id = page["id"]
        check = _checkpoint(self._view_cancel, time.monotonic() + 60)
        self.body_view.begin_content(page.get("title"))
        self.progress.setVisible(True)
        self.status.setText("正在读取历史正文 · 0 字…")
        used_bytes = 0

        def read_chunk(offset):
            def work():
                check()
                data = version_service.read_local_body_chunk(doc_key, version, page_id,
                    expected_stamp=stamp, offset=offset, limit=BODY_CHUNK_SIZE, check=check)["result"]
                check()
                if (data["package_stamp"] != stamp or data["page"] != page
                        or data["offset"] != offset or data["total_chars"] != total
                        or data["next_offset"] != offset + len(data["text"])
                        or data["complete"] != (data["next_offset"] == total)
                        or not data["complete"] and data["next_offset"] <= offset):
                    raise _PreviewError("changed")
                return data, len(data["text"].encode("utf-8"))

            def done(value, error):
                nonlocal used_bytes
                if not self._view_alive(request, view_request):
                    return
                try:
                    check()
                    if error:
                        raise error
                    data, size = value
                    if (size > BODY_DISPLAY_BYTES - used_bytes
                            or data["next_offset"] > BODY_DISPLAY_CHARS):
                        raise _PreviewError("resources")
                    used_bytes += size
                except Exception as exc:
                    self._view_cancel.set()
                    self.body_view.clear()
                    self.progress.setVisible(False)
                    self.status.setText(_failure("读取历史正文", exc))
                    return
                self.body_view.append_text(data["text"])
                if data["complete"]:
                    self.progress.setVisible(False)
                    self.status.setText(self._history_status)
                    self.body_view.moveCursor(QTextCursor.Start)
                    self._load_images(self.body_view, page.get("title"), "",
                                      page.get("images") or [], append_only=True)
                else:
                    self.status.setText(f"正在读取历史正文 · {data['next_offset']:,} / {total:,} 字…".replace(",", " "))
                    read_chunk(data["next_offset"])
            _run_preview(work, done)
        read_chunk(0)

    def _load_images(self, view, title, text, entries, *, append_only=False):
        previous = getattr(self, "_asset_batch", None)
        if previous is not None:
            previous.cancel()
        # Start the image deadline after text collection. This dialog owns and
        # cancels the batch on every replacement and close, including append mode.
        batch = self._asset_batch = PreviewBatch()
        if not append_only:
            view.show_content(title, text, [], batch)
        self._asset_request += 1
        request, version, stamp = self._asset_request, self._version, self._package_stamp
        doc_key = self._doc["key"]
        if not entries:
            return

        def work():
            return version_resources(doc_key, version, entries, batch, expected_stamp=stamp)

        def done(images, error):
            if (self._closed or not isValid(self) or request != self._asset_request
                    or version != self._version or stamp != self._package_stamp):
                return
            if error:
                images = [("图片读取失败，请重新打开此版本", None)]
            view.append_images(images, batch)
        _run_preview(work, done)

    def _retire(self):
        if self._closed:
            return
        self._closed = True
        self._request_cancel.set()
        self._view_cancel.set()
        previous = getattr(self, "_asset_batch", None)
        if previous is not None:
            previous.cancel()
        self._request += 1
        self._asset_request += 1
        self._render += 1
        # 全局列宽组件有最长 400ms 的显示回调；先停本窗口渲染，等回调收尾再释放。
        QTimer.singleShot(500, lambda: self.deleteLater() if isValid(self) else None)

    def reject(self):
        self._retire()
        super().reject()

    def closeEvent(self, event):
        self._retire()
        super().closeEvent(event)

    def showEvent(self, event):
        if not self._positioned:
            self._positioned = True
            available = self.screen().availableGeometry()
            self.resize(min(self.width(), available.width() - 32),
                        min(self.height(), available.height() - 32))
            parent = self.parentWidget()
            center = parent.window().frameGeometry().center() if parent else available.center()
            frame = self.frameGeometry()
            frame.moveCenter(center)
            frame.moveLeft(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)))
            frame.moveTop(max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))
            self.move(frame.topLeft())
        super().showEvent(event)

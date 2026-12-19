"""购物页唯一的可见结果视图。

旧平台页面仅保留既有交互回调和展示模型；这里把它们映射到同一张表、
同一份详情和固定操作组，不接触平台请求、认证或归档实现。
"""
from __future__ import annotations

from PySide6.QtCore import QAbstractProxyModel, QEvent, QModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QMenu,
    QProgressBar, QPushButton, QSizePolicy, QSplitter, QTableView, QTextEdit,
    QVBoxLayout, QWidget,
)

from gui_qt.pages.shopping_list import ShoppingListPage
from gui_qt.table_columns import configure_table_columns
from gui_qt.toolbox_common import ToolSectionCard


class _ResultLabel(QLabel):
    """为既有页面的文字和图片更新提供事件，避免轮询隐藏控件。"""
    changed = Signal()

    def setText(self, text):
        super().setText(text)
        self.changed.emit()

    def setPixmap(self, pixmap):
        super().setPixmap(pixmap)
        self.changed.emit()

    def clear(self):
        super().clear()
        self.changed.emit()


class _ProductModel(QAbstractProxyModel):
    """仅映射展示列；勾选和原始数据仍由来源模型持有。"""
    HEADERS = ("选", "商品 / 规格", "价格", "销量 / 库存", "店铺 / 卖家", "状态")
    ALIASES = (("选",), ("商品标题", "SKU 选项"), ("价格", "价格区间"),
               ("销量", "库存"), ("卖家", "店铺ID", "来源"), ("资料状态",))

    def __init__(self, parent):
        super().__init__(parent)
        self.columns = [None] * len(self.HEADERS)
        self.sku = False

    def bind(self, table):
        self.beginResetModel()
        if self.sourceModel() is not table.model():
            self.setSourceModel(table.model())
        headers = [table.horizontalHeaderItem(i).text() if table.horizontalHeaderItem(i) else ""
                   for i in range(table.columnCount())]
        self.columns = [next((headers.index(name) for name in names if name in headers), None)
                        for names in self.ALIASES]
        self.sku = "SKU 选项" in headers
        self.endResetModel()

    def index(self, row, column, parent=QModelIndex()):
        if parent.isValid() or not (0 <= row < self.rowCount() and 0 <= column < self.columnCount()):
            return QModelIndex()
        return self.createIndex(row, column)

    def parent(self, _index):
        return QModelIndex()

    def rowCount(self, parent=QModelIndex()):
        source = self.sourceModel()
        return 0 if parent.isValid() or source is None else source.rowCount()

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def mapToSource(self, index):
        if not index.isValid() or self.sourceModel() is None:
            return QModelIndex()
        column = self.columns[index.column()]
        return self.sourceModel().index(index.row(), column) if column is not None else QModelIndex()

    def mapFromSource(self, index):
        if not index.isValid() or index.column() not in self.columns:
            return QModelIndex()
        return self.index(index.row(), self.columns.index(index.column()))

    def data(self, index, role=Qt.DisplayRole):
        source = self.mapToSource(index)
        if source.isValid():
            value = source.data(role)
            if role == Qt.ToolTipRole and not value:
                return source.data(Qt.DisplayRole)
            return value
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            if index.column() == 0:
                return ""
            return "商品规格" if self.sku and index.column() == 5 else "—"
        return None

    def setData(self, index, value, role=Qt.EditRole):
        source = self.mapToSource(index)
        return bool(source.isValid() and self.sourceModel().setData(source, value, role))

    def flags(self, index):
        source = self.mapToSource(index)
        if source.isValid():
            return self.sourceModel().flags(source) & ~Qt.ItemIsEditable
        return Qt.ItemIsEnabled | Qt.ItemIsSelectable

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and 0 <= section < len(self.HEADERS):
            if role == Qt.DisplayRole:
                return self.HEADERS[section]
            if role == Qt.ToolTipRole:
                return ("同一结果表展示各平台商品；单品规格以“商品规格”标识"
                        if section == 1 else self.HEADERS[section])
        return super().headerData(section, orientation, role)


class ShoppingResultsView(QWidget):
    """固定控件和布局，平台只提供来源模型、内容与已有操作能力。"""
    share_requested = Signal()

    def __init__(self, pages, labels, parent=None):
        super().__init__(parent)
        self.pages = pages
        self.labels = labels
        self.key = next(iter(pages))
        self._syncing = False
        self._model_dirty = True
        self._enabled_platforms = set(pages)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._refresh)
        self._watched = []
        self._pixmap = QPixmap()
        self._share_busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setObjectName("shoppingResultsSplitter")
        splitter.setChildrenCollapsible(False)
        left = ToolSectionCard("商品列表")
        left.layout().setContentsMargins(12, 12, 12, 12)
        body = left.content_layout
        body.setSpacing(10)
        self.summary = QLabel()
        self.summary.setProperty("role", "muted")
        self.summary.setWordWrap(True)
        left.heading_layout.addWidget(self.summary)
        self.empty_label = QLabel("点击「获取」查看商品")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setProperty("role", "muted")
        body.addWidget(self.empty_label, 1)
        self.table = QTableView()
        self.table.setObjectName("shoppingSharedTable")
        self.table.setStyleSheet(
            "QTableView#shoppingSharedTable::item:selected {"
            "color: palette(highlighted-text); background: palette(highlight); }")
        self.model = _ProductModel(self)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionsClickable(True)
        self.table.horizontalHeader().sectionClicked.connect(self._sort)
        self.table.selectionModel().selectionChanged.connect(self._select)
        self.table.doubleClicked.connect(self._double_click)
        for widget in (self.table, self.empty_label):
            widget.setContextMenuPolicy(Qt.CustomContextMenu)
            widget.customContextMenuRequested.connect(self._show_menu)
        self.table.setToolTip("右键可查看商品操作、批量选择和导出选项")
        self._columns = configure_table_columns(
            self.table, fixed={0: 36}, minimums={1: 100}, stretch=(1,), auto_fit=True)
        body.addWidget(self.table, 1)

        self.pagination = QWidget()
        pagination = QHBoxLayout(self.pagination)
        pagination.setContentsMargins(0, 0, 0, 0)
        pagination.setSpacing(8)
        pagination.addStretch(1)
        self.first_btn = self._button("首页", "first")
        self.previous_btn = self._button("上一页", "previous")
        self.page_label = QLabel()
        self.next_btn = self._button("下一页", "next")
        for widget in (self.first_btn, self.previous_btn, self.page_label, self.next_btn):
            pagination.addWidget(widget)
        body.addWidget(self.pagination)
        splitter.addWidget(left)

        right = QFrame()
        right.setProperty("variant", "card")
        detail = QVBoxLayout(right)
        detail.setContentsMargins(12, 12, 12, 12)
        detail.setSpacing(10)
        identity = QHBoxLayout()
        identity.setSpacing(8)
        self.avatar = QLabel()
        self.avatar.setFixedSize(40, 40)
        identity.addWidget(self.avatar)
        caption = QLabel("商品详情")
        caption.setProperty("role", "sectionTitle")
        identity.addWidget(caption, 1)
        detail.addLayout(identity)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setPlaceholderText("选中左侧商品查看完整资料；商品规格行可切换规格图")
        detail.addWidget(self.detail_text, 1)
        self.preview = QLabel("选中商品后显示主图预览")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setMinimumHeight(160)
        self.preview.setMaximumHeight(240)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.preview.setStyleSheet(
            "QLabel { background: palette(alternate-base); border: 1px solid palette(shadow); "
            "border-radius: 6px; color: palette(placeholder-text); }")
        self.preview.installEventFilter(self)
        detail.addWidget(self.preview)
        # 三个主操作由合并页按操作顺序排在一起。
        self.save_btn = QPushButton("入库")
        self.save_btn.clicked.connect(lambda: self._invoke("save"))
        self.share_btn = QPushButton("分享")
        self.share_btn.clicked.connect(self.share_requested.emit)
        self.save_btn.setToolTip("将勾选的商品保存到本地，未勾选时保存当前商品")
        self.share_btn.setToolTip("为勾选的商品生成分享图，未勾选时分享当前商品，每次最多 30 件")
        self.share_layout = detail
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.splitterMoved.connect(lambda *_: self._fit_preview())
        layout.addWidget(splitter, 1)
        feedback = QHBoxLayout()
        feedback.setSpacing(8)
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        feedback.addWidget(self.status_label, 1)
        self.retry_btn = self._button("重试", "retry")
        self.cancel_btn = self._button("停止", "cancel")
        feedback.addWidget(self.retry_btn)
        feedback.addWidget(self.cancel_btn)
        layout.addLayout(feedback)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)
        for key, page in pages.items():
            self._watch_page(key, page)
        self.bind(self.key)

    def _button(self, text, action):
        button = QPushButton(text)
        button.clicked.connect(lambda: self._invoke(action))
        button.setProperty("shoppingAction", action)
        return button

    def _watch_page(self, key, page):
        for name in ("status_label", "preview", "pic_label", "check_count_label",
                     "selection_label", "page_label", "shop_info", "avatar_label"):
            old = getattr(page, name, None)
            if not isinstance(old, QLabel):
                continue
            label = _ResultLabel(old.text(), old.parentWidget())
            label.setAlignment(old.alignment())
            label.setWordWrap(old.wordWrap())
            label.setTextFormat(old.textFormat())
            label.setMinimumSize(old.minimumSize())
            label.setMaximumSize(old.maximumSize())
            label.resize(old.size())
            label.setStyleSheet(old.styleSheet())
            pixmap = old.pixmap()
            if pixmap is not None and not pixmap.isNull():
                label.setPixmap(pixmap)
            page.layout().replaceWidget(old, label)
            old.hide()
            old.deleteLater()
            setattr(page, name, label)
            label.changed.connect(lambda key=key: self._queue(key))
        detail = getattr(page, "detail_text", None) or getattr(page, "detail", None)
        if detail is not None:
            detail.textChanged.connect(lambda key=key: self._queue(key))
        model = page.table.model()
        for signal in (model.dataChanged, model.modelReset, model.rowsInserted,
                       model.rowsRemoved, model.columnsInserted, model.columnsRemoved,
                       model.headerDataChanged, model.layoutChanged):
            signal.connect(lambda *_, key=key: self._queue(key, model=True))
        page.table.itemSelectionChanged.connect(lambda key=key: self._queue(key))
        page.table.horizontalHeader().sortIndicatorChanged.connect(lambda *_, key=key: self._queue(key))
        progress = getattr(page, "progress", None)
        if progress is not None:
            progress.valueChanged.connect(lambda *_, key=key: self._queue(key))
        for widget in page.findChildren(QWidget):
            if not isinstance(widget, (QPushButton, QProgressBar)):
                continue
            widget.installEventFilter(self)
            self._watched.append((widget, key))

    def eventFilter(self, watched, event):
        if watched is getattr(self, "preview", None) and event.type() == QEvent.Resize:
            self._sync_preview_sizes()
            self._fit_preview()
        if event.type() in (QEvent.EnabledChange, QEvent.Show, QEvent.Hide):
            for widget, key in self._watched:
                if watched is widget:
                    self._queue(key)
                    break
        return super().eventFilter(watched, event)

    def _queue(self, key, *, model=False):
        if key == self.key:
            self._model_dirty |= model
            if not self._refresh_timer.isActive():
                self._refresh_timer.start(0)

    def bind(self, key):
        self.key = key
        self._model_dirty = True
        self._refresh()

    def set_platforms(self, enabled):
        self._enabled_platforms = set(enabled)
        self._queue(self.key)

    def _source(self, *names):
        page = self.pages[self.key]
        return next((getattr(page, name) for name in names if getattr(page, name, None) is not None), None)

    def _actions(self):
        page = self.pages[self.key]
        taobao = hasattr(page, "export_xlsx_btn")
        actions = {
            "all": self._source("sel_all_btn", "all_btn"),
            "invert": self._source("sel_invert_btn"),
            "checks": self._source("sel_clear_btn", "clear_btn") if hasattr(page, "_checks") or taobao else None,
            "save": page.save_selection,
            "excel": self._source("export_xlsx_btn") if taobao else self._source("export_btn"),
            "json": self._source("export_btn") if taobao else None,
            "open": self._source("link_btn", "open_btn"), "copy": self._source("copy_btn"),
            "folder": self._source("folder_btn"), "local": self._source("local_btn"),
            "directory": self._source("dir_btn") or getattr(page, "_open_dir", None),
            "clear": getattr(page, "_clear", None),
            "first": self._source("first_btn"), "previous": self._source("previous_btn"),
            "next": self._source("next_btn"), "retry": self._source("retry_btn"),
            "cancel": self._source("cancel_btn"),
        }

        if isinstance(page, ShoppingListPage) and page.table.rowCount():
            actions["all"] = lambda: page.set_checks(True)
            if page.checked_rows():
                actions["checks"] = lambda: page.set_checks(False)
        return actions

    def _show_menu(self, pos):
        menu = QMenu(self)
        actions = self._actions()
        groups = (
            (("all", "全选"), ("invert", "反选"), ("checks", "清除勾选")),
            (("copy", "复制"), ("open", "打开商品"), ("folder", "打开商品目录")),
            (("excel", "导出 Excel"), ("json", "导出 JSON")),
            (("local", "本地资料"), ("directory", "打开保存目录"), ("clear", "清空结果")),
        )
        for group in groups:
            entries = [(key, text) for key, text in group if self._allowed(key, actions[key])]
            if entries and not menu.isEmpty():
                menu.addSeparator()
            for key, text in entries:
                menu.addAction(text, lambda _checked=False, key=key: self._invoke(key))
        if not menu.isEmpty():
            anchor = self.table.viewport() if self.sender() is self.table else self.empty_label
            menu.exec(anchor.mapToGlobal(pos))
        menu.deleteLater()

    def set_share_busy(self, busy):
        self._share_busy = busy
        self._queue(self.key)

    def selection_available(self):
        page = self.pages[self.key]
        if (self._share_busy or self.key not in self._enabled_platforms
                or any(p.parse_btn.testAttribute(Qt.WA_ForceDisabled) for p in self.pages.values())):
            return False
        return (self.key == "taobao" and page._detail is not None) or bool(page.selected_products())

    def _allowed(self, action, target):
        if self._share_busy or self.key not in self._enabled_platforms or target is None:
            return False
        if action == "clear" and not self.pages[self.key].table.rowCount():
            return False
        if action == "save":
            return self.selection_available()
        if action == "retry" and target.isHidden():
            return False
        busy = any(page.parse_btn.testAttribute(Qt.WA_ForceDisabled) for page in self.pages.values())
        if action != "cancel" and busy:
            return False
        return target.isEnabled() if isinstance(target, QPushButton) else callable(target)

    def _invoke(self, action):
        target = self._actions().get(action)
        if not self._allowed(action, target):
            return
        if isinstance(target, QPushButton):
            target.click()
        else:
            target()
        self._queue(self.key, model=True)

    def _select(self, *_):
        if self._syncing:
            return
        current = self.table.currentIndex()
        if current.isValid():
            source = self.pages[self.key].table
            if source.currentRow() != current.row() or not source.selectionModel().selectedRows():
                source.selectRow(current.row())
        self._queue(self.key)

    def _double_click(self, index):
        source_column = self.model.columns[index.column()]
        if source_column is not None:
            self.pages[self.key].table.cellDoubleClicked.emit(index.row(), source_column)

    def _sort(self, column):
        source_column = self.model.columns[column]
        if column == 0 or source_column is None:
            return
        source = self.pages[self.key].table
        current = source.currentRow()
        def row_text(row):
            return tuple(source.item(row, col).text() if source.item(row, col) else ""
                         for col in range(source.columnCount()))
        selected = row_text(current) if current >= 0 else None
        source.horizontalHeader().sectionClicked.emit(source_column)
        # 来源排序器负责顺序；共用视图只恢复同一条已选记录。
        if selected is not None:
            for row in range(source.rowCount()):
                if row_text(row) == selected:
                    source.selectRow(row)
                    break
        self._queue(self.key, model=True)

    def _refresh(self):
        page = self.pages[self.key]
        source = page.table
        self._sync_preview_sizes()
        self._syncing = True
        try:
            scroll = self.table.verticalScrollBar().value()
            if self._model_dirty:
                self.model.bind(source)
                self._model_dirty = False
            row = source.currentRow()
            if row >= 0 and source.selectionModel().selectedRows():
                self.table.selectRow(row)
            else:
                self.table.clearSelection()
            self.table.verticalScrollBar().setValue(scroll)
            self.table.setVisible(source.rowCount() > 0)
            self.empty_label.setVisible(source.rowCount() == 0)
            count = self._source("check_count_label", "selection_label")
            if source.rowCount():
                summary = f"{self.labels[self.key]} · {source.rowCount()} 行"
                if self.model.sku:
                    summary += " · 商品规格"
                elif isinstance(page, ShoppingListPage) and (checked := page.checked_rows()):
                    summary += f" · 已勾选 {len(checked)} 件"
                elif count and (page._checks if self.key == "xianyu" else page._checked_rows()):
                    summary += f" · {count.text()}"
            else:
                summary = ""
            self.empty_label.setText("该商品没有可展示的规格" if self.model.sku else "点击「获取」查看商品")
            self.summary.setText(summary)
            self.table.setColumnHidden(0, self.model.columns[0] is None)
            detail = self._source("detail_text", "detail")
            text = detail.toPlainText() if detail is not None else ""
            shop = getattr(page, "shop_info", None)
            if shop is not None and shop.text():
                # 店铺资料仍可达，不为一个平台增加另一块专属布局。
                from PySide6.QtGui import QTextDocument
                document = QTextDocument()
                document.setHtml(shop.text())
                text = document.toPlainText() + "\n\n" + text
            if self.detail_text.toPlainText() != text:
                self.detail_text.setPlainText(text)
            avatar = self._source("avatar_label")
            avatar_pixmap = avatar.pixmap() if avatar is not None else None
            self.avatar.setVisible(avatar_pixmap is not None and not avatar_pixmap.isNull())
            self.avatar.setPixmap(avatar_pixmap.scaled(
                self.avatar.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                if avatar_pixmap is not None and not avatar_pixmap.isNull() else QPixmap())
            preview = self._source("pic_label", "preview")
            pixmap = preview.pixmap() if preview is not None else None
            original = getattr(page, "_preview_pixmap", None)
            if isinstance(original, QPixmap) and not original.isNull():
                pixmap = original
            self._pixmap = QPixmap(pixmap) if pixmap is not None else QPixmap()
            if self._pixmap.isNull():
                self.preview.setPixmap(QPixmap())
                self.preview.setText(preview.text() if preview is not None else "选中商品后显示主图预览")
            else:
                self._fit_preview()
            status = self._source("status_label")
            self.status_label.setText(status.text() if status is not None else "")
            self.status_label.setVisible(bool(self.status_label.text()))
            number = self._source("page_label")
            self.page_label.setText(number.text() if number is not None else "")
            page_index = getattr(page, "_search_page", 0)
            self.pagination.setVisible(page_index > 1 or bool(
                page_index and page._search_pages.get(page_index, {}).get("has_more")))
            actions = self._actions()
            for button in (self.first_btn, self.previous_btn, self.next_btn, self.retry_btn, self.cancel_btn):
                action = button.property("shoppingAction")
                button.setEnabled(self._allowed(action, actions[action]))
            for button in (self.retry_btn, self.cancel_btn):
                button.setVisible(button.isEnabled())
            self.save_btn.setEnabled(self._allowed("save", actions["save"]))
            self.share_btn.setEnabled(self.save_btn.isEnabled())
            self._sync_indicator(source)
            progress = getattr(page, "progress", None)
            busy = page.parse_btn.testAttribute(Qt.WA_ForceDisabled)
            showing_progress = progress is not None and not progress.isHidden()
            self.progress.setVisible(busy or showing_progress)
            if showing_progress:
                self.progress.setRange(progress.minimum(), progress.maximum())
                self.progress.setValue(progress.value())
                self.progress.setFormat(progress.format())
                self.progress.setTextVisible(progress.isTextVisible())
            elif busy:
                self.progress.setRange(0, 0)
                self.progress.setTextVisible(False)
            self.table.setEnabled(self.key in self._enabled_platforms and not busy and not self._share_busy)
        finally:
            self._syncing = False

    def _sync_indicator(self, source):
        header = source.horizontalHeader()
        column = header.sortIndicatorSection()
        visible = header.isSortIndicatorShown() and column in self.model.columns
        self.table.horizontalHeader().setSortIndicatorShown(visible)
        if visible:
            self.table.horizontalHeader().setSortIndicator(
                self.model.columns.index(column), header.sortIndicatorOrder())

    def _fit_preview(self):
        if not self._pixmap.isNull():
            size = self.preview.size()
            self.preview.setPixmap(self._pixmap.scaled(
                max(1, size.width() - 8), max(1, size.height() - 8),
                Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _sync_preview_sizes(self):
        # 隐藏来源页没有可见布局，不能让其按默认100px宽先缩小主图。
        for page in self.pages.values():
            preview = getattr(page, "pic_label", None)
            if preview is not None:
                preview.resize(max(preview.width(), self.preview.width()),
                               max(preview.height(), self.preview.height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_preview()

    def on_theme_changed(self):
        self._columns.resume()
        self._columns.timer.start(0)
        self._queue(self.key)

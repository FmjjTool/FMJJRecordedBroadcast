"""图片操作中的长图拼接。原生列表的行序即预览、导出和会话恢复顺序。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import threading

from PySide6.QtCore import QModelIndex, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor, QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPixmap, QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QFrame, QGraphicsItem, QGraphicsScene,
    QGraphicsView, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox,
    QProgressBar, QPushButton, QSizePolicy, QSplitter, QStackedWidget,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.image_stitch_settings import StitchSettings
from gui_qt.pages.image_stitch_trim import TrimDialog
from gui_qt.theme import current_palette
from toolbox import image_stitch as service
from toolbox.image_stitch_overlap import detect_sequence


class _SourceRow(QListWidgetItem):
    def __init__(self, source, preview):
        super().__init__()
        self.name = Path(source.path).name
        self.setToolTip(self.name)
        self.source = source
        self.pixmap = QPixmap.fromImage(preview)
        self.setIcon(QIcon(self.pixmap))
        self.setFlags(self.flags() & ~Qt.ItemFlag.ItemIsDropEnabled)

    def show_size(self, index, trim):
        left, top, right, bottom = trim
        w = self.source.width - left - right
        h = self.source.height - top - bottom
        suffix = "  ·  已裁剪" if any(trim) else ""
        self.setText(f"{index + 1}.  {self.name}\n{w} × {h} px{suffix}")


class _Tile(QGraphicsItem):
    """直接从完整缩略图绘制原图裁剪框，无需再复制或拉伸整张预览。"""

    def __init__(self, row, rect, box, radius, index):
        super().__init__()
        self.index = index
        self.pixmap = row.pixmap
        x, y, w, h = rect
        self.setPos(x, y)
        self.bounds = QRectF(0, 0, w, h)
        self.radius = min(radius, w // 2, h // 2)
        sx = self.pixmap.width() / row.source.width
        sy = self.pixmap.height() / row.source.height
        left, top, right, bottom = box
        self.source = QRectF(left * sx, top * sy, (right - left) * sx, (bottom - top) * sy)
        self.setToolTip(f"第 {index + 1} 张 · 双击调整裁剪")

    def boundingRect(self):
        return self.bounds

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self.radius:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            path = QPainterPath()
            path.addRoundedRect(self.bounds, self.radius, self.radius)
            painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
        painter.drawPixmap(self.bounds, self.pixmap, self.source)


class _Preview(QGraphicsView):
    """按实际输出坐标排放缩略图，避免为滚动预览分配原尺寸长画布。"""

    editRequested = Signal(int)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setObjectName("stitchPreview")
        self.setAccessibleName("拼接预览")
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setAcceptDrops(False)
        self.setMinimumSize(120, 100)
        self.options = service.StitchOptions()
        self.detail = False

    def display(self, rows, layout, options):
        self.options = options
        self.scene().clear()
        self.setSceneRect(0, 0, layout.width, layout.height)
        for i, (row, rect, box) in enumerate(zip(rows, layout.rects, layout.boxes, strict=True)):
            self.scene().addItem(_Tile(row, rect, box, options.radius, i))
        self.fit()

    def mouseDoubleClickEvent(self, event):
        tile = self.itemAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and isinstance(tile, _Tile):
            self.editRequested.emit(tile.index)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def drawBackground(self, painter, rect):
        palette = current_palette()
        painter.fillRect(rect, palette.alternateBase())
        canvas = self.sceneRect().intersected(rect)
        if not self.options.transparent:
            painter.fillRect(canvas, QColor(*self.options.background))
            return
        # 透明底用屏幕坐标的棋盘纹理标识，纹理不进入导出图。
        painter.save()
        painter.setClipRect(canvas)
        painter.resetTransform()
        tile = QPixmap(20, 20)
        tile.fill(palette.base().color())
        with QPainter(tile) as brush:
            brush.fillRect(0, 0, 10, 10, palette.mid())
            brush.fillRect(10, 10, 10, 10, palette.mid())
        painter.drawTiledPixmap(self.viewport().rect(), tile)
        painter.restore()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def fit(self):
        rect = self.sceneRect()
        if rect.isEmpty():
            return
        bounds = self.maximumViewportSize()
        sx = max(1, bounds.width() - 16) / rect.width()
        sy = max(1, bounds.height() - 16) / rect.height()
        scale = (sy if self.options.horizontal else sx) if self.detail else min(sx, sy)
        self.setTransform(QTransform.fromScale(scale, scale))


class StitchPanel(QWidget):
    busyChanged = Signal(bool)

    def __init__(self, page, parent):
        super().__init__(parent)
        self.page = page
        self._cancel = None
        self._plan = None
        self._seams = {}
        self._short_seams = set()
        self._review_rows = []
        self._ordering = False
        self._manual_order = False
        self._undo = []
        self._redo = []
        self._build_ui()
        self._refresh()

    def _button(self, text, callback, icon=None, variant="secondary"):
        button = QPushButton(text)
        button.setProperty("variant", variant)
        button.clicked.connect(callback)
        if icon:
            self.page._register_icon(button, icon, variant)
        return button

    @staticmethod
    def _card(toolbar=False):
        card = QFrame()
        card.setProperty("variant", "toolbar" if toolbar else "card")
        layout = QHBoxLayout(card) if toolbar else QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 10 if toolbar else 12)
        layout.setSpacing(8)
        return card, layout

    def _build_ui(self):
        self.setStyleSheet("""
            QGraphicsView#stitchPreview, QFrame#stitchEmpty {
                background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 6px;
            }
            QListWidget#stitchList::item { padding: 6px; }
            QListWidget#stitchList::item:selected:hover { color: palette(text); }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        self.settings = StitchSettings()
        self.settings.auto_button.clicked.connect(self._auto_stitch)
        self.settings.changed.connect(self._refresh)
        outer.addWidget(self.settings)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(12)
        outer.addWidget(split, 1)
        self.sources, left = self._card()
        split.addWidget(self.sources)
        self.sources.setMinimumWidth(236)
        self.sources.setMaximumWidth(380)
        head = QHBoxLayout()
        title = QLabel("拼接顺序")
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        self.count = QLabel()
        self.count.setProperty("role", "caption")
        head.addWidget(self.count)
        head.addStretch()
        self.clear_button = self._button("清空", self._clear, "trash", "danger")
        head.addWidget(self.clear_button)
        left.addLayout(head)
        add = QHBoxLayout()
        add.addWidget(self._button("添加图片", self._pick_files, "plus"))
        add.addWidget(self._button("添加目录", self._pick_folder, "folder"))
        left.addLayout(add)
        self.files = QListWidget()
        self.files.setObjectName("stitchList")
        self.files.setAccessibleName("拼接顺序")
        self.files.setIconSize(QSize(44, 44))
        self.files.setUniformItemSizes(True)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.files.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.files.setDragDropOverwriteMode(False)
        self.files.model().rowsMoved.connect(self._on_rows_moved)
        self.files.currentRowChanged.connect(self._selection_changed)
        self.files.itemDoubleClicked.connect(lambda item: self._edit(self.files.row(item)))
        QShortcut(QKeySequence.StandardKey.Delete, self.files, self._remove,
                  context=Qt.ShortcutContext.WidgetShortcut)
        left.addWidget(self.files, 1)
        moves = QHBoxLayout()
        self.up = self._button("上移", lambda: self._move(-1))
        self.down = self._button("下移", lambda: self._move(1))
        self.remove_button = self._button("移除", self._remove)
        self.remove_button.setToolTip("从列表移除当前图片，保留原文件（Delete）")
        for button in (self.up, self.down, self.remove_button):
            moves.addWidget(button)
        left.addLayout(moves)
        edits = QHBoxLayout()
        self.trim_button = self._button("调整裁剪", lambda: self._edit(self.files.currentRow()), "scissors")
        self.reset_button = self._button("重置裁剪", self._reset_trims)
        self.reset_button.setToolTip("恢复所有图片的完整边缘，可撤销")
        edits.addWidget(self.trim_button)
        edits.addWidget(self.reset_button)
        left.addLayout(edits)

        preview_card, right = self._card()
        split.addWidget(preview_card)
        split.setStretchFactor(1, 1)
        split.setSizes([270, 700])
        header = QHBoxLayout()
        title = QLabel("拼接预览")
        title.setProperty("role", "sectionTitle")
        header.addWidget(title)
        header.addStretch()
        self.undo_button = self._button("", self.undo, "undo")
        self.redo_button = self._button("", self.redo, "redo")
        for button, tip in ((self.undo_button, "撤销裁剪或自动拼接 (Ctrl+Z)"),
                            (self.redo_button, "重做裁剪或自动拼接 (Ctrl+Y)")):
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            header.addWidget(button)
        self.zoom = self._button("适应宽度", self._toggle_detail, "expand")
        header.addWidget(self.zoom)
        right.addLayout(header)
        self.preview = _Preview()
        self.preview.editRequested.connect(self._edit)
        self.placeholder = QFrame()
        self.placeholder.setObjectName("stitchEmpty")
        empty_box = QVBoxLayout(self.placeholder)
        empty_box.addStretch()
        self.choose = self._button("添加图片", self._pick_files, "image", "primary")
        empty_box.addWidget(self.choose, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty = QLabel()
        self.empty.setProperty("role", "caption")
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_box.addWidget(self.empty)
        empty_box.addStretch()
        self.stack = QStackedWidget()
        self.stack.addWidget(self.placeholder)
        self.stack.addWidget(self.preview)
        right.addWidget(self.stack, 1)

        footer, actions = self._card(toolbar=True)
        outer.addWidget(footer)
        self.status = QLabel()
        self.status.setProperty("role", "caption")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setWordWrap(True)
        actions.addWidget(self.status, 1)
        self.review = self._button("检查接缝", self._review_seam)
        self.review.setToolTip("放大并定位重叠较少的接缝，再点可切换到下一处")
        actions.addWidget(self.review)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(160)
        self.progress.setTextVisible(False)
        actions.addWidget(self.progress)
        self.cancel_button = self._button("取消", self._cancel_job)
        actions.addWidget(self.cancel_button)
        self.export_button = self._button("导出长图", self._export, "download", "primary")
        actions.addWidget(self.export_button)

    def _rows(self):
        return [self.files.item(i) for i in range(self.files.count())]

    def _list_changed(self):
        self._undo.clear()
        self._redo.clear()
        paths = {row.source.path for row in self._rows()}
        self._seams = {key: seam for key, seam in self._seams.items() if key[0] in paths and key[1] in paths}
        self._short_seams.intersection_update(self._seams)
        if len(paths) < 2:
            self._manual_order = False

    def _on_rows_moved(self):
        if not self._ordering:
            self._manual_order = True
            # 后续撤销裁剪时仍以手动调整后的顺序为准。
            self._undo = [(snapshot, False) for snapshot, _ in self._undo]
            self._redo.clear()
            self._refresh()

    def _apply_order(self, paths):
        # 通过原生行移动保留选中项和缩略图，整批移完再刷新预览。
        rows = {row.source.path: row for row in self._rows()}
        self._ordering = True
        try:
            for index, path in enumerate(paths):
                current = self.files.row(rows[path])
                if current > index:
                    self.files.model().moveRow(QModelIndex(), current, QModelIndex(), index)
        finally:
            self._ordering = False

    def _items(self):
        # 自动裁边只属于一对相邻截图。换序、移除或改模式时，不能把接缝套到新邻居上。
        items = [row.source for row in self._rows()]
        options = self.settings.options()
        if self._seams and options.mode == "strip":
            axis = 0 if options.horizontal else 1
            for i in range(1, len(items)):
                seam = self._seams.get((items[i - 1].path, items[i].path, axis))
                if seam:
                    for j, edge, amount in ((i - 1, axis + 2, seam[0]), (i, axis, seam[1])):
                        if amount is None:
                            continue
                        trim = list(items[j].trim)
                        trim[edge] = amount
                        items[j] = replace(items[j], trim=tuple(trim))
        return tuple(items)

    def _snapshot(self):
        return ({r.source.path: r.source.trim for r in self._rows()},
                self._seams.copy(), self._short_seams.copy())

    def _remember(self, reordered=False):
        self._undo.append((self._snapshot(), reordered))
        del self._undo[:-30]
        self._redo.clear()

    def _restore_trims(self, snapshot, reordered=False):
        trims, self._seams, self._short_seams = snapshot
        if reordered:
            self._apply_order(trims)
        for row in self._rows():
            row.source = replace(row.source, trim=trims.get(row.source.path, (0, 0, 0, 0)))
        self._refresh()

    def undo(self):
        if self._undo and not self.is_busy():
            snapshot, reordered = self._undo.pop()
            self._redo.append((self._snapshot(), reordered))
            self._restore_trims(snapshot, reordered)

    def redo(self):
        if self._redo and not self.is_busy():
            snapshot, reordered = self._redo.pop()
            self._undo.append((self._snapshot(), reordered))
            self._restore_trims(snapshot, reordered)

    def _reset_trims(self):
        self._remember()
        self._restore_trims(({}, {}, set()))

    def _edit(self, index):
        if self.is_busy() or not 0 <= index < self.files.count():
            return
        self.files.setCurrentRow(index)
        row = self.files.item(index)
        item = self._items()[index]
        try:
            service.plan_layout([item], service.StitchOptions())
            trim = item.trim
        except service.StitchError:
            trim = row.source.trim
        dialog = TrimDialog(row.pixmap, item.width, item.height, trim, self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.trim() == item.trim:
                return
            self._remember()
            # 仅固定手调过的边，其他自动裁边仍跟随各自的相邻图片。
            manual = list(row.source.trim)
            changed = {edge for edge, value in enumerate(dialog.trim()) if value != item.trim[edge]}
            for edge in changed:
                manual[edge] = dialog.trim()[edge]
            row.source = replace(row.source, trim=tuple(manual))
            for key, (before, after) in self._seams.copy().items():
                if item.path == key[0] and key[2] + 2 in changed:
                    self._seams[key] = (None, after)
                    self._short_seams.discard(key)
                elif item.path == key[1] and key[2] in changed:
                    self._seams[key] = (before, None)
                    self._short_seams.discard(key)
                if self._seams[key] == (None, None):
                    del self._seams[key]
            self._refresh()
        finally:
            dialog.deleteLater()

    def _auto_stitch(self):
        items = tuple(r.source for r in self._rows())
        options = self.settings.options()
        if self.is_busy() or options.mode != "strip" or len(items) < 2:
            return
        axis = 0 if options.horizontal else 1
        allow_reorder = not self._manual_order

        def detect(cancel, progress):
            return detect_sequence(items, options.horizontal, cancel=cancel, progress=progress,
                                   allow_reorder=allow_reorder)

        def apply(result, cancelled):
            if cancelled:
                return
            ordered = [items[i] for i in result.order]
            trims = result.trims
            matches = {}
            short = set()
            for i in range(1, len(items)):
                seam = trims[i - 1][axis + 2], trims[i][axis]
                if any(seam):
                    key = ordered[i - 1].path, ordered[i].path, axis
                    matches[key] = seam
                    if i in result.short_seams:
                        short.add(key)
            if not matches:
                self.page.app.toast("未识别到连续画面，请检查截图顺序和重叠区域，或双击图片调整裁剪", "info")
                return
            reordered = result.order != tuple(range(len(items)))
            self._remember(reordered)
            if reordered:
                self._apply_order(item.path for item in ordered)
            self._seams.update(matches)
            self._short_seams.difference_update(matches)
            self._short_seams.update(short)
            remaining = len(items) - 1 - len(matches)
            tip = "已按连续编号调整顺序，" if reordered else ""
            tip += f"已拼接 {len(matches)} 处"
            if remaining:
                tip += f"，另有 {remaining} 处未识别，请检查顺序或手动调整"
            if short:
                tip += f"，请检查第 {result.short_seams[0]} 处接缝"
            self.page.app.toast(tip, "warning" if remaining or short else "success")

        self._start_job("识别重叠区域", detect, apply)

    def _refresh(self):
        rows = self._rows()
        options = self.settings.options()
        items = self._items()
        for index, item in enumerate(items):
            rows[index].show_size(index, item.trim)
        self._plan = None
        self._review_rows = []
        self.count.setText(f"{len(rows)} 张")
        self.clear_button.setEnabled(bool(rows))
        message = "可多选照片和截图，也可拖入图片或文件夹"
        if rows:
            try:
                self._plan = service.plan_layout(items, options)
            except service.StitchError as exc:
                message = str(exc)
        if self._plan:
            self.stack.setCurrentWidget(self.preview)
            self.preview.display(rows, self._plan, options)
            size = f"{self._plan.width} × {self._plan.height} px"
            text = f"输出尺寸  {size}    ·    PNG" if len(rows) >= 2 else f"{size}    ·    再添加一张即可拼接"
            if self._short_seams and options.mode == "strip":
                axis = 0 if options.horizontal else 1
                self._review_rows = [i for i in range(1, len(items))
                                     if (items[i - 1].path, items[i].path, axis) in self._short_seams]
                if len(self._review_rows) == 1:
                    text += f"    ·    第 {self._review_rows[0]} 处重叠较少"
                elif self._review_rows:
                    text += f"    ·    有 {len(self._review_rows)} 处重叠较少"
            self.status.setText(text)
        else:
            self.preview.scene().clear()
            self.empty.setText(message)
            self.choose.setVisible(not rows)
            self.stack.setCurrentWidget(self.placeholder)
            self.status.setText("至少添加 2 张图片" if not rows else "请调整拼接尺寸或图片数量")
        self.zoom.setEnabled(bool(self._plan))
        self._sync_zoom()
        self._selection_changed()
        self._sync_busy()

    def _sync_zoom(self):
        fit = "适应高度" if self.settings.options().horizontal else "适应宽度"
        self.zoom.setText("查看全图" if self.preview.detail else fit)

    def _selection_changed(self):
        index = self.files.currentRow()
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < self.files.count() - 1)
        self.remove_button.setEnabled(index >= 0)
        self.trim_button.setEnabled(index >= 0)
        if self.preview.detail and self._plan and 0 <= index < len(self._plan.rects):
            rect = QRectF(*self._plan.rects[index])
            self.preview.centerOn(rect.center())

    def _toggle_detail(self):
        self.preview.detail = not self.preview.detail
        self.preview.fit()
        self._sync_zoom()
        self._selection_changed()

    def _review_seam(self):
        if not self._review_rows or not self._plan or self.is_busy():
            return
        index = self._review_rows[0]
        self._review_rows = self._review_rows[1:] + [index]
        self.files.setCurrentRow(index)
        self.preview.detail = True
        self.preview.fit()
        self._sync_zoom()
        rect = QRectF(*self._plan.rects[index])
        self.preview.centerOn(rect.center().x(), rect.top() - self.preview.options.gap / 2)

    def _move(self, step):
        index = self.files.currentRow()
        dest = index + step
        if 0 <= index < self.files.count() and 0 <= dest < self.files.count():
            self.files.model().moveRow(QModelIndex(), index, QModelIndex(), dest + int(step > 0))
            self.files.scrollToItem(self.files.currentItem())

    def _remove(self):
        index = self.files.currentRow()
        if index >= 0 and not self.is_busy():
            self.files.takeItem(index)
            self._list_changed()
            self._refresh()

    def _clear(self):
        box = QMessageBox(QMessageBox.Icon.Question, "清空拼接列表",
                          f"清空列表中的 {self.files.count()} 张图片？原文件会保留。", parent=self)
        clear = box.addButton("清空", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() == clear:
            self.files.clear()
            self._list_changed()
            self._refresh()

    def _pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "添加图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        self.add_paths(paths)

    def _pick_folder(self):
        path = QFileDialog.getExistingDirectory(self, "添加图片目录")
        if path:
            self.add_paths([path])

    def add_paths(self, paths, *, expected=None, current=None, edits=None):
        if not paths:
            return
        if self.is_busy():
            self.page.app.toast("请等待当前拼接任务结束后再添加图片", "info")
            return
        sources = tuple(paths)
        existing = tuple(row.source for row in self._rows())

        def load(cancel, progress):
            inputs, items = service.import_images(sources, existing, cancel=cancel,
                                                  progress=progress, expected=expected)
            # 逐张释放压缩数据，避免整批 PNG、QImage 和 QPixmap 同时常驻。
            previews = []
            while items:
                item = items.pop()
                previews.append((replace(item, preview=b""), QImage.fromData(item.preview, "PNG")))
            return inputs, previews

        def loaded(result, cancelled):
            inputs, previews = result
            added = 0
            while previews:
                source, preview = previews.pop()
                if preview.isNull():
                    inputs.skipped += 1
                    continue
                if edits:
                    source = replace(source, trim=edits[0].get(source.path, source.trim))
                row = _SourceRow(source, preview)
                self.files.addItem(row)
                if source.path == current:
                    self.files.setCurrentItem(row)
                added += 1
            if added:
                if edits:
                    self._seams = edits[1].copy()
                    self._short_seams = edits[2].copy() if len(edits) > 2 else set()
                self._list_changed()
            if self.files.currentRow() < 0 and self.files.count():
                self.files.setCurrentRow(0)
            details = []
            if inputs.duplicates:
                details.append(f"重复 {inputs.duplicates} 张")
            if inputs.skipped:
                details.append(f"已跳过 {inputs.skipped} 项")
            if inputs.limited:
                details.append(f"已达导入上限，列表最多 {service.MAX_IMAGES} 张，请分批添加")
            elif inputs.skipped:
                details.append("请检查原图、格式和大小后重新添加")
            if cancelled or details:
                action = "已取消，" if cancelled else ""
                self.page.app.toast("，".join([f"{action}已添加 {added} 张", *details]),
                                    "warning" if inputs.skipped or inputs.limited else "info")
            elif not added:
                self.page.app.toast("未找到支持的图片，请添加 PNG、JPEG、WebP 或 BMP 文件", "warning")

        self._start_job("导入", load, loaded)

    def _export(self):
        items = self._items()
        if self.is_busy() or not self._plan or len(items) < 2:
            return
        options = self.settings.options()
        default = Path(items[0].path).with_name(service.DEFAULT_NAME)
        path, _ = QFileDialog.getSaveFileName(self, "导出长图", str(default), "PNG (*.png)",
                                              options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return

        def save(cancel, progress):
            return service.export_png(items, options, path, cancel=cancel, progress=progress)

        def saved(result, _cancelled):
            self.page.app.toast(f"长图已导出到所选目录，文件名为 {Path(result).name}", "success")

        self._start_job("导出", save, saved)

    def is_busy(self):
        return self._cancel is not None

    def _sync_busy(self):
        busy = self.is_busy()
        self.sources.setEnabled(not busy)
        self.settings.setEnabled(not busy)
        self.choose.setEnabled(not busy)
        self.settings.auto_button.setEnabled(self.files.count() >= 2)
        self.undo_button.setEnabled(bool(self._undo) and not busy)
        self.redo_button.setEnabled(bool(self._redo) and not busy)
        self.reset_button.setEnabled(bool(self._seams) or any(any(row.source.trim) for row in self._rows()))
        self.cancel_button.setVisible(busy)
        self.review.setVisible(bool(self._review_rows) and not busy)
        self.progress.setVisible(busy)
        ready = self._plan is not None and self.files.count() >= 2
        self.export_button.setEnabled(ready and not busy)
        self.export_button.setToolTip("导出 PNG，同名自动编号" if ready else "请添加至少两张图片并检查输出尺寸")

    def _cancel_job(self):
        if self._cancel:
            self._cancel.set()
            self.cancel_button.setEnabled(False)
            self.status.setText("取消进行中，等待当前图片读写结束")

    def _start_job(self, title, work, done):
        if self.is_busy():
            return
        self._cancel = cancel = threading.Event()
        self.cancel_button.setEnabled(True)
        self.progress.setRange(0, 0)
        self.status.setText(f"{title}进行中")
        self._sync_busy()
        self.busyChanged.emit(True)

        def update(value, total):
            if isValid(self) and cancel is self._cancel and not cancel.is_set():
                self.progress.setRange(0, total)
                self.progress.setValue(value)
                self.status.setText(f"{title}进行中  {value} / {total}")

        def job():
            try:
                return work(cancel, lambda n, total: post_to_main(update, n, total)), None
            except service.CropExportCancelled:
                return None, f"已取消{title}"
            except service.StitchError as exc:
                return None, str(exc)

        def finish(result, error):
            if not isValid(self) or cancel is not self._cancel:
                return
            self._cancel = None
            try:
                value, message = result if not error else (None, f"{title}失败，请检查图片和目录后重试")
                if message:
                    self.page.app.toast(message, "info" if cancel.is_set() else "error")
                else:
                    done(value, cancel.is_set())
            finally:
                self._refresh()
                self.busyChanged.emit(False)

        try:
            run_bg(job, finish, owner=self.page)
        except RuntimeError:
            finish(None, True)

    def on_theme_changed(self):
        self.preview.viewport().update()

    def on_panel_hidden(self):
        self.preview.scene().clear()

    def on_panel_shown(self):
        if self._plan:
            self.preview.display(self._rows(), self._plan, self.settings.options())
            self._selection_changed()

    def export_session(self):
        row = self.files.currentItem()
        return {"files": {r.source.path: r.source.digest for r in self._rows()},
                "current": row.source.path if row else None, "options": self.settings.options(),
                "manual_order": self._manual_order,
                "detail": self.preview.detail, "edits": self._snapshot()}

    def import_session(self, state):
        if self.is_busy() or not isinstance(state, dict):
            return
        self.files.clear()
        self._list_changed()
        options = state.get("options")
        if isinstance(options, service.StitchOptions):
            self.settings.restore(options)
        self.preview.detail = bool(state.get("detail"))
        self._manual_order = bool(state.get("manual_order"))
        self._refresh()
        expected = state.get("files")
        if isinstance(expected, dict) and expected:
            self.add_paths(list(expected), expected=expected, current=state.get("current"), edits=state.get("edits"))

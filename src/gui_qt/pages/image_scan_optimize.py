"""Native L2 scan optimization panel; all image work belongs to the L3 service."""
from __future__ import annotations

import threading

from PySide6.QtCore import QEvent, QItemSelectionModel, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColorSpace, QIcon, QImage, QPalette, QPixmap, QTransform
from PySide6.QtWidgets import (QAbstractItemView, QBoxLayout, QComboBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGraphicsScene, QGraphicsView, QGridLayout,
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
    QStackedWidget, QVBoxLayout, QWidget)
from shiboken6 import isValid

from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from toolbox import scan_optimize_service as service


class _PixelView(QGraphicsView):
    """A native media view. Scroll bars and hand drag keep one coordinate space."""
    moved = Signal(float, float)
    resized = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumSize(120, 160)
        self.setObjectName("scanPixelView")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAccessibleName("扫描图片像素预览")

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        point = self.mapToScene(self.viewport().rect().center())
        self.moved.emit(point.x(), point.y())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resized.emit()

    def show_png(self, payload):
        image = QImage.fromData(payload, "PNG")
        if image.isNull():
            raise ValueError("预览图片无法显示，请重新生成")
        if image.colorSpace().isValid():
            image = image.convertedToColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgb))
        self.scene().clear()
        self.scene().addPixmap(QPixmap.fromImage(image))
        rect = QRectF(0, 0, image.width(), image.height())
        self.scene().setSceneRect(rect)
        self.setSceneRect(rect)

    def release(self):
        self.scene().clear()
        # A null scene rect asks Qt to reuse the scene's historical bounds.
        # An explicit empty placeholder also removes stale scroll bars.
        self.scene().setSceneRect(QRectF(0, 0, 1, 1))
        self.setSceneRect(QRectF(0, 0, 1, 1))
        self.resetTransform()


class ScanOptimizePanel(QWidget):
    """Independent file list, controls and disposable pixel preview."""
    busyChanged = Signal(bool)

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self._items = []
        self._rois = {}
        self._busy = False
        self._job_kind = ""
        self._job_seq = 0
        self._cancel = None
        self._visible = True
        self._changing = False
        self._syncing_views = False
        self._preview_valid = False
        self._preview_size = None
        self._suggested = None
        self._restore = None
        self._icons = []
        self._compact_layout = None
        self._build_ui()
        self._preset_changed()
        self._sync_ui()

    def _button(self, text, icon, callback, primary=False):
        button = QPushButton(text)
        if primary:
            button.setProperty("variant", "primary")
        button.clicked.connect(callback)
        self._icons.append((button, icon, primary))
        return button

    def _card(self, name, title=None, variant="card"):
        card = QFrame()
        card.setObjectName(name)
        card.setProperty("variant", variant)
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)
        if title:
            heading = QLabel(title)
            heading.setProperty("role", "sectionTitle")
            layout.addWidget(heading)
        return card, layout

    def _build_ui(self):
        self.setObjectName("scanOptimizePanel")
        self.setStyleSheet("""
            QListWidget#scanFiles { border: 1px solid palette(mid); padding: 0; background: palette(base); }
            QPlainTextEdit#scanEvidence { border: none; padding: 0; background: transparent; }
            QGraphicsView#scanPixelView { background: palette(alternate-base); border: none; }
            QLabel#scanPreviewEmpty { background: palette(alternate-base); border-radius: 6px;
                color: palette(placeholder-text); font-size: 11px; padding: 12px; }
            QLabel#scanListEmpty { background: palette(base); border: 1px solid palette(mid); border-radius: 6px;
                color: palette(placeholder-text); font-size: 11px; padding: 12px; }
            QSplitter#scanWorkspace::handle { background: transparent; width: 12px; }
            QScrollArea#scanDetailScroll { border: none; background: transparent; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setObjectName("scanWorkspace")
        split.setChildrenCollapsible(False)
        split.setHandleWidth(12)
        outer.addWidget(split, 1)
        left, ll = self._card("scanSourceCard", "扫描图片")
        left.setMinimumWidth(208)
        imports = QHBoxLayout()
        imports.setSpacing(8)
        self.add_button = self._button("添加图片…", "plus", self._choose_images)
        self.folder_button = self._button("添加目录…", "folder", self._choose_folder)
        imports.addWidget(self.add_button)
        imports.addWidget(self.folder_button)
        ll.addLayout(imports)
        self.files = QListWidget()
        self.files.setObjectName("scanFiles")
        self.files.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.setIconSize(QSize(48, 48))
        self.files.setMinimumWidth(0)
        self.files.setAccessibleName("扫描优化图片列表，可多选")
        self.files.currentRowChanged.connect(self._current_changed)
        self.files.itemSelectionChanged.connect(self._sync_ui)
        self.list_stack = QStackedWidget()
        self.list_stack.addWidget(self.files)
        list_empty = QLabel("还没有图片\n点击上方按钮添加图片或目录")
        list_empty.setObjectName("scanListEmpty")
        list_empty.setWordWrap(True)
        list_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.list_stack.addWidget(list_empty)
        ll.addWidget(self.list_stack, 1)
        self.list_status = QLabel("还没有图片，点「添加图片」开始")
        self.list_status.setWordWrap(True)
        self.list_status.setProperty("role", "caption")
        ll.addWidget(self.list_status)
        self.remove_button = self._button("移出列表", "minus", self._remove_selected)
        self.remove_button.setToolTip("仅移出本页列表，原图文件保留")
        ll.addWidget(self.remove_button)
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(12)
        settings = QHBoxLayout()
        self._settings_layout = settings
        settings.setSpacing(12)
        params, params_layout = self._card("scanParametersCard", "优化参数")
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setVerticalSpacing(6)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        params_layout.addLayout(form)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(6)
        self.preset = QComboBox()
        self.preset.setMinimumWidth(120)
        self.preset.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.preset.setMinimumContentsLength(8)
        for key in ("B1", "B2", "B3"):
            self.preset.addItem(service.PRESET_LABELS.get(key, key), key)
        self.preset.addItem("自定义", "custom")
        form.addRow("预设", self.preset)
        self.radius = QSpinBox()
        self.radius.setRange(1, 8)
        self.radius.setSuffix(" px")
        self.spatial = QDoubleSpinBox()
        self.spatial.setRange(0.1, 12.0)
        self.spatial.setDecimals(2)
        self.spatial.setSingleStep(0.1)
        self.spatial.setSuffix(" px")
        self.color = QDoubleSpinBox()
        self.color.setRange(1.0, 80.0)
        self.color.setDecimals(1)
        self.color.setSingleStep(1.0)
        form.addRow("半径", self.radius)
        form.addRow("空间强度", self.spatial)
        form.addRow("颜色强度", self.color)
        settings.addWidget(params, 1)
        roi_box, roi_layout = self._card("scanRegionCard", "原图预览区域")
        roi_form = QFormLayout()
        roi_form.setContentsMargins(0, 0, 0, 0)
        roi_form.setHorizontalSpacing(6)
        roi_form.setVerticalSpacing(6)
        roi_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        roi_layout.addLayout(roi_form)
        roi_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.roi_x = QSpinBox()
        self.roi_y = QSpinBox()
        self.roi_w = QSpinBox()
        self.roi_h = QSpinBox()
        for control in (self.roi_x, self.roi_y):
            control.setRange(0, service.MAX_DIMENSION)
            control.setSuffix(" px")
        for control in (self.roi_w, self.roi_h):
            control.setRange(1, 768)
            control.setValue(384)
            control.setSuffix(" px")
        roi_form.addRow("左侧 X", self.roi_x)
        roi_form.addRow("顶部 Y", self.roi_y)
        roi_form.addRow("宽度", self.roi_w)
        roi_form.addRow("高度", self.roi_h)
        settings.addWidget(roi_box, 1)
        rl.addLayout(settings)
        evidence_card, evidence_layout = self._card("scanEvidenceCard")
        tools = QGridLayout()
        self._tools_layout = tools
        tools.setHorizontalSpacing(8)
        tools.setVerticalSpacing(8)
        evidence_heading = QLabel("测量证据")
        self._evidence_heading = evidence_heading
        evidence_heading.setProperty("role", "sectionTitle")
        self.analyze_button = self._button("测量周期纹理", "search", self._analyze)
        self.apply_button = self._button("应用测量建议", "check", self._apply_suggestion)
        self.preview_button = self._button("生成对比预览", "image", self._preview, True)
        evidence_layout.addLayout(tools)
        self.evidence = QPlainTextEdit()
        self.evidence.setObjectName("scanEvidence")
        self.evidence.setReadOnly(True)
        self.evidence.setAccessibleName("本地周期纹理测量证据")
        self.evidence_stack = QStackedWidget()
        evidence_empty = QLabel("尚未测量。选择图片后点击「测量周期纹理」，建议需手动应用。")
        evidence_empty.setProperty("role", "caption")
        evidence_empty.setWordWrap(True)
        self.evidence_stack.addWidget(evidence_empty)
        self.evidence_stack.addWidget(self.evidence)
        self.evidence.textChanged.connect(self._sync_evidence)
        self._sync_evidence()
        evidence_layout.addWidget(self.evidence_stack)
        rl.addWidget(evidence_card)
        preview_workspace, preview_layout = self._card("scanPreviewWorkspace")
        preview_top = QHBoxLayout()
        preview_top.setSpacing(8)
        self.preview_status = QLabel("待导入：添加图片后生成对比预览")
        self.preview_status.setProperty("role", "caption")
        self.preview_status.setWordWrap(True)
        preview_top.addWidget(self.preview_status, 1)
        self.zoom = QComboBox()
        self.zoom.addItem("100% 原始像素", "actual")
        self.zoom.addItem("适应视口", "fit")
        self.zoom.setMinimumWidth(120)
        self.zoom.currentIndexChanged.connect(self._set_zoom)
        preview_top.addWidget(self.zoom)
        preview_layout.addLayout(preview_top)
        previews = QHBoxLayout()
        previews.setSpacing(12)
        self.before = _PixelView()
        self.after = _PixelView()
        self._preview_stacks = []
        for label, view in (("原图区域", self.before), ("优化结果", self.after)):
            card, column = self._card("scanBeforeCard" if view is self.before else "scanAfterCard", label, "subtle")
            card.setMinimumWidth(0)
            card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            stack = QStackedWidget()
            empty = QLabel("导入图片后\n生成对比预览查看" + label)
            empty.setObjectName("scanPreviewEmpty")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setWordWrap(True)
            empty.setMinimumSize(120, 120)
            stack.addWidget(empty)
            stack.addWidget(view)
            self._preview_stacks.append(stack)
            column.addWidget(stack, 1)
            previews.addWidget(card, 1)
        self.before.moved.connect(lambda x, y: self._sync_pan(self.after, x, y))
        self.after.moved.connect(lambda x, y: self._sync_pan(self.before, x, y))
        self.before.resized.connect(self._set_zoom)
        self.after.resized.connect(self._set_zoom)
        preview_layout.addLayout(previews, 1)
        rl.addWidget(preview_workspace, 1)
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setObjectName("scanDetailScroll")
        self.detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.detail_scroll.setWidget(right)
        self.detail_scroll.viewport().installEventFilter(self)
        split.addWidget(self.detail_scroll)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([240, 880])
        split.splitterMoved.connect(lambda *_args: self._adapt_layout())
        export_card, export_layout = self._card("scanExportCard", variant="toolbar")
        exports = QHBoxLayout()
        exports.setSpacing(8)
        self.export_note = QLabel("按当前参数导出完整原图；PNG 自动避开同名文件，原图保留。")
        self.export_note.setWordWrap(True)
        self.export_note.setProperty("role", "caption")
        exports.addWidget(self.export_note, 1)
        self.export_current = self._button("导出当前…", "download", lambda: self._export("current"))
        self.export_selected = self._button("导出所选…", "download", lambda: self._export("selected"))
        self.export_all = self._button("导出全部…", "download", lambda: self._export("all"))
        for button in (self.export_current, self.export_selected, self.export_all):
            exports.addWidget(button)
        export_layout.addLayout(exports)
        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)
        self.status = QLabel("未开始")
        self.status.setWordWrap(True)
        progress_row.addWidget(self.status, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setMinimumWidth(120)
        self.progress.setMaximumWidth(240)
        progress_row.addWidget(self.progress)
        self.cancel_button = self._button("取消", "close", self._cancel_job)
        progress_row.addWidget(self.cancel_button)
        export_layout.addLayout(progress_row)
        outer.addWidget(export_card)
        self.preset.currentIndexChanged.connect(self._preset_changed)
        for control in (self.radius, self.spatial, self.color):
            control.valueChanged.connect(self._parameters_changed)
        for control in (self.roi_x, self.roi_y, self.roi_w, self.roi_h):
            control.valueChanged.connect(self._roi_changed)
        self.on_theme_changed()
        self._adapt_layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._adapt_layout()

    def eventFilter(self, watched, event):
        if hasattr(self, "detail_scroll") and watched is self.detail_scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._adapt_layout()
        return super().eventFilter(watched, event)

    def _adapt_layout(self):
        if not hasattr(self, "detail_scroll"):
            return
        compact = self.detail_scroll.viewport().width() < 480
        if compact == self._compact_layout:
            return
        self._compact_layout = compact
        self._settings_layout.setDirection(QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight)
        tools = self._tools_layout
        for widget in (self._evidence_heading, self.analyze_button, self.apply_button, self.preview_button):
            tools.removeWidget(widget)
        for column in range(4):
            tools.setColumnStretch(column, 0)
        if compact:
            tools.addWidget(self._evidence_heading, 0, 0)
            tools.addWidget(self.preview_button, 0, 1)
            tools.addWidget(self.analyze_button, 1, 0)
            tools.addWidget(self.apply_button, 1, 1)
            tools.setColumnStretch(0, 1)
            tools.setColumnStretch(1, 1)
        else:
            tools.addWidget(self._evidence_heading, 0, 0)
            tools.addWidget(self.analyze_button, 0, 1)
            tools.addWidget(self.apply_button, 0, 2)
            tools.addWidget(self.preview_button, 0, 3)
            tools.setColumnStretch(0, 1)

    def is_busy(self):
        return self._busy

    def _sync_evidence(self):
        populated = bool(self.evidence.toPlainText())
        self.evidence_stack.setCurrentIndex(1 if populated else 0)
        self.evidence_stack.setFixedHeight(86 if populated else 34)

    def _current(self):
        row = self.files.currentRow()
        return self._items[row] if 0 <= row < len(self._items) else None

    def _parameters(self):
        key = self.preset.currentData()
        if key != "custom":
            return key
        return {"radius_px": self.radius.value(), "sigma_spatial_px": self.spatial.value(),
                "sigma_color": self.color.value()}

    def _roi(self):
        return (self.roi_x.value(), self.roi_y.value(), self.roi_w.value(), self.roi_h.value())

    def _invalidate(self, reason):
        self._preview_valid = False
        self._preview_size = None
        self.before.release()
        self.after.release()
        for stack in self._preview_stacks:
            stack.setCurrentIndex(0)
        if self._current() is None:
            self.preview_status.setText("待导入：添加图片后生成对比预览")
        else:
            self.preview_status.setText("预览未生成：" + reason + "，请生成对比预览")

    def _preset_changed(self, *_args):
        if self._changing:
            return
        values = service.PRESETS.get(self.preset.currentData())
        if values:
            self._changing = True
            self.radius.setValue(values["radius_px"])
            self.spatial.setValue(values["sigma_spatial_px"])
            self.color.setValue(values["sigma_color"])
            self._changing = False
        self._invalidate("参数已改变")
        self._sync_ui()

    def _parameters_changed(self, *_args):
        if not self._changing:
            self._invalidate("参数已改变")

    def _roi_changed(self, *_args):
        if self._changing:
            return
        item = self._current()
        if item:
            self._normalize_roi(item)
            self._rois[item["id"]] = self._roi()
        self._invalidate("预览区域已改变")

    def _normalize_roi(self, item, roi=None):
        self._changing = True
        width, height = item["width"], item["height"]
        values = roi or self._roi()
        w, h = max(1, min(int(values[2]), 768, width)), max(1, min(int(values[3]), 768, height))
        x, y = max(0, min(int(values[0]), width-w)), max(0, min(int(values[1]), height-h))
        self.roi_w.setMaximum(min(768, width))
        self.roi_h.setMaximum(min(768, height))
        self.roi_w.setValue(w)
        self.roi_h.setValue(h)
        self.roi_x.setMaximum(width-w)
        self.roi_y.setMaximum(height-h)
        self.roi_x.setValue(x)
        self.roi_y.setValue(y)
        self._changing = False

    def _current_changed(self, *_args):
        if self._changing:
            return
        self._suggested = None
        self.evidence.clear()
        item = self._current()
        if item:
            w, h = min(384, item["width"]), min(384, item["height"])
            roi = self._rois.get(item["id"], ((item["width"]-w)//2, (item["height"]-h)//2, w, h))
            self._normalize_roi(item, roi)
            self._rois[item["id"]] = self._roi()
        self._invalidate("当前图片已改变")
        self._sync_ui()

    def _sync_ui(self, *_args):
        current = self._current() is not None
        enabled = not self._busy
        for control in (self.files, self.add_button, self.folder_button, self.preset):
            control.setEnabled(enabled)
        custom = self.preset.currentData() == "custom"
        for control in (self.radius, self.spatial, self.color):
            control.setEnabled(enabled and custom)
        for control in (self.roi_x, self.roi_y, self.roi_w, self.roi_h, self.preview_button, self.analyze_button, self.export_current):
            control.setEnabled(enabled and current)
        selected = bool(self.files.selectedItems())
        self.remove_button.setEnabled(enabled and selected)
        self.export_selected.setEnabled(enabled and selected)
        self.export_all.setEnabled(enabled and bool(self._items))
        self.apply_button.setEnabled(enabled and self._suggested in service.PRESETS)
        self.cancel_button.setEnabled(self._busy and self._cancel is not None and not self._cancel.is_set())
        self.list_status.setText(f"共 {len(self._items)} 张 · 已选 {len(self.files.selectedItems())} 张" if self._items else "还没有图片，点「添加图片」开始")
        self.list_stack.setCurrentIndex(0 if self._items else 1)

    def on_theme_changed(self):
        palette = self.palette()
        for button, name, primary in self._icons:
            role = QPalette.ColorRole.HighlightedText if primary else QPalette.ColorRole.ButtonText
            button.setIcon(line_icon(name, palette.color(role).name(), 16))
            button.setIconSize(QSize(16, 16))
        self.before.viewport().update()
        self.after.viewport().update()
        for view in (self.before, self.after):
            view.setBackgroundBrush(palette.brush(QPalette.ColorRole.AlternateBase))

    def on_panel_hidden(self):
        self._visible = False
        self._invalidate("已释放隐藏页预览")
        if self._job_kind in ("preview", "analyze") and self._cancel:
            self._cancel.set()

    def on_panel_shown(self):
        self._visible = True
        self._sync_ui()

    def _sync_pan(self, target, x, y):
        if self._syncing_views or not self._preview_size:
            return
        self._syncing_views = True
        target.centerOn(x, y)
        self._syncing_views = False

    def _set_zoom(self, *_args):
        if not self._preview_size:
            return
        w, h = self._preview_size
        # 100% means one image pixel per physical screen pixel, including high DPI.
        scale = 1.0 / self.before.viewport().devicePixelRatioF()
        if self.zoom.currentData() == "fit":
            scale = min(min(v.viewport().width()/w, v.viewport().height()/h) for v in (self.before, self.after))
        self._syncing_views = True
        for view in (self.before, self.after):
            view.setTransform(QTransform.fromScale(scale, scale))
            view.centerOn(w/2, h/2)
        self._syncing_views = False

    def export_session(self):
        return {"paths": [item["path"] for item in self._items], "parameters": self._parameters(),
                "identities": {item["path"]: {"stamp": list(item["stamp"]), "sha256": item["sha256"]} for item in self._items},
                "custom": {"radius_px": self.radius.value(), "sigma_spatial_px": self.spatial.value(), "sigma_color": self.color.value()},
                "rois": {item["path"]: list(self._rois[item["id"]]) for item in self._items if item["id"] in self._rois},
                "selected": [self._items[self.files.row(row)]["path"] for row in self.files.selectedItems()],
                "current": self._current()["path"] if self._current() else None}

    def import_session(self, state):
        if self._busy or not isinstance(state, dict):
            return
        self._restore = state
        self._items.clear()
        self._rois.clear()
        self.files.clear()
        self._restore_parameters(state)
        paths = state.get("paths", [])
        if isinstance(paths, list) and paths:
            self.add_paths(paths)
        else:
            self._restore = None

    def _restore_parameters(self, state):
        value = state.get("parameters", "B1")
        custom = value if isinstance(value, dict) else state.get("custom", {})
        if isinstance(custom, dict):
            try:
                self._changing = True
                self.radius.setValue(int(custom.get("radius_px", 1)))
                self.spatial.setValue(float(custom.get("sigma_spatial_px", 1)))
                self.color.setValue(float(custom.get("sigma_color", 10)))
            except (TypeError, ValueError, OverflowError):
                pass
            finally:
                self._changing = False
        index = self.preset.findData("custom" if isinstance(value, dict) else value)
        self.preset.setCurrentIndex(max(0, index))
        self._preset_changed()

    # Every action below calls the Qt-free service through the shared thread bridge.
    def _choose_images(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "添加扫描图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if paths:
            self.add_paths(paths)

    def _choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "添加扫描图片目录")
        if path:
            self.add_paths([path])

    def add_paths(self, paths):
        if self._busy or not isinstance(paths, (list, tuple)) or not paths:
            return False
        self._start_job("import", "导入进行中", lambda cancel, progress: service.import_sources(list(paths), cancel=cancel, progress=progress), self._import_done)
        return True

    def _remove_selected(self):
        if self._busy:
            return
        rows = sorted((self.files.row(item) for item in self.files.selectedItems()), reverse=True)
        self._changing = True
        for row in rows:
            item = self._items.pop(row)
            self._rois.pop(item["id"], None)
            self.files.takeItem(row)
        self._changing = False
        self._current_changed()

    def _start_job(self, kind, message, work, done):
        if self._busy:
            return
        self._job_seq += 1
        seq = self._job_seq
        cancel = threading.Event()
        self._cancel = cancel
        self._job_kind = kind
        self._busy = True
        self.status.setText(message)
        self.progress.setRange(0, 0)
        self._sync_ui()
        self.busyChanged.emit(True)

        def report(value, total, text):
            post_to_main(self._job_progress, seq, value, total, text)

        def finished(result, error):
            if not isValid(self) or seq != self._job_seq:
                return
            self._busy = False
            self._job_kind = ""
            self._cancel = None
            self.progress.setRange(0, 100)
            self.progress.setValue(0 if error or cancel.is_set() else 100)
            try:
                if error and kind == "import":
                    self._restore = None
                if error and cancel.is_set():
                    self.status.setText("已取消：当前任务已停止，已完成的导出文件保留")
                elif error:
                    self.status.setText("操作失败：" + str(error) + "；请检查图片与目标目录后重试")
                else:
                    done(result, cancel.is_set())
            finally:
                self._sync_ui()
                self.busyChanged.emit(False)

        run_bg(lambda: work(cancel, report), finished, owner=self)

    def _job_progress(self, seq, value, total, message):
        if not isValid(self) or not self._busy or seq != self._job_seq:
            return
        if total > 0:
            self.progress.setRange(0, 1000)
            self.progress.setValue(max(0, min(1000, int(value*1000/total))))
        self.status.setText(str(message))

    def _cancel_job(self):
        if self._cancel:
            self._cancel.set()
            self.status.setText("取消进行中，已完成的导出文件保留")
            self._sync_ui()

    def _import_done(self, result, cancelled):
        result = result or {}
        by_path = {item["path"].casefold(): index for index, item in enumerate(self._items)}
        identities = self._restore.get("identities", {}) if self._restore else {}
        identities = identities if isinstance(identities, dict) else {}
        changed, overflow = 0, 0
        for raw in result.get("items", []):
            expected = identities.get(raw["path"])
            previous_stamp = expected.get("stamp", ()) if isinstance(expected, dict) else ()
            if isinstance(expected, dict) and (expected.get("sha256") != raw["sha256"] or not isinstance(previous_stamp, (list, tuple)) or tuple(previous_stamp) != tuple(raw["stamp"])):
                changed += 1
                continue
            path_key = raw["path"].casefold()
            existing = by_path.get(path_key)
            if existing is not None:
                old = self._items[existing]
                if old["id"] == raw["id"] and tuple(old["stamp"]) == tuple(raw["stamp"]):
                    continue
            if existing is None and len(self._items) >= service.MAX_ITEMS:
                overflow += 1
                continue
            item = {key: value for key, value in raw.items() if key != "thumbnail_png"}
            if existing is None:
                by_path[path_key] = len(self._items)
                self._items.append(item)
                row = QListWidgetItem()
                self.files.addItem(row)
            else:
                self._rois.pop(self._items[existing]["id"], None)
                self._items[existing] = item
                row = self.files.item(existing)
            row.setText(f"{item['name']}\n{item['width']} × {item['height']} · {item['format']}")
            thumbnail = QImage.fromData(raw.get("thumbnail_png", b""), "PNG")
            if not thumbnail.isNull():
                if thumbnail.colorSpace().isValid():
                    thumbnail = thumbnail.convertedToColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgb))
                row.setIcon(QIcon(QPixmap.fromImage(thumbnail)))
            row.setToolTip(item["name"])
        if self._restore:
            state, self._restore = self._restore, None
            rois = state.get("rois", {})
            selected = state.get("selected", [])
            for index, item in enumerate(self._items):
                value = rois.get(item["path"]) if isinstance(rois, dict) else None
                if isinstance(value, (list, tuple)) and len(value) == 4 and all(type(v) is int for v in value):
                    self._rois[item["id"]] = tuple(value)
                self.files.item(index).setSelected(item["path"] in selected)
                if item["path"] == state.get("current"):
                    self.files.setCurrentRow(index, QItemSelectionModel.SelectionFlag.NoUpdate)
        if self.files.currentRow() < 0 and self._items:
            self.files.setCurrentRow(0)
        self._current_changed()
        errors = result.get("errors", [])
        label = "已取消" if cancelled or result.get("cancelled") else "已完成"
        self.status.setText(f"{label}：列表共 {len(self._items)} 张" + (f"，{len(errors)} 张未导入" if errors else ""))
        if changed:
            self.status.setText(self.status.text() + f"，{changed} 张原图已变化，已剔除，请重新导入")
        if overflow:
            self.status.setText(self.status.text() + f"，超过 1000 张上限的 {overflow} 张未加入")
        self._show_errors(errors)

    def _preview(self):
        item = self._current()
        if not item or self._busy:
            return
        params, roi = self._parameters(), self._roi()
        self._invalidate("正在生成当前参数预览")
        self._start_job("preview", "预览进行中", lambda cancel, progress: service.preview(item, params, roi, cancel=cancel, progress=progress), self._preview_done)

    def _preview_done(self, result, cancelled):
        if cancelled or not self._visible:
            self.status.setText("已取消：预览未保留")
            return
        try:
            self.before.show_png(result["before_png"])
            self.after.show_png(result["after_png"])
        except (ValueError, KeyError, TypeError):
            self._invalidate("图片无法显示")
            self.status.setText("预览失败：图片无法显示，请重新生成")
            return
        x, y, w, h = result["roi"]
        self._preview_size = (w, h)
        self._preview_valid = True
        for stack in self._preview_stacks:
            stack.setCurrentIndex(1)
        self._set_zoom()
        self.preview_status.setText(f"预览有效 · 原图区域 ({x}, {y}) · {w} × {h} px · 两侧同步拖动")
        self.status.setText("已完成：请在 100% 下检查文字、轮廓与材质，导出使用当前参数处理完整原图")

    def _analyze(self):
        item = self._current()
        if not item or self._busy:
            return
        self._suggested = None
        self.evidence.clear()
        self._start_job("analyze", "周期纹理测量进行中", lambda cancel, progress: service.analyze(item, cancel=cancel, progress=progress), self._analyze_done)

    def _analyze_done(self, result, cancelled):
        if cancelled:
            self.status.setText("已取消：测量建议未应用")
            return
        lines = [str(result.get("summary", "测量已完成"))]
        for peak in result.get("repeated_peaks", []):
            lines.append(f"跨区域证据：周期 {peak.get('period_px', 0):.2f} px，频率方向 {peak.get('frequency_direction_deg', 0):.1f}°，{peak.get('support_rois', 0)} 个区域一致")
        for number, roi in enumerate(result.get("rois", []), 1):
            peaks = roi.get("peaks", [])
            peak = peaks[0] if peaks else {}
            if peak:
                lines.append(f"区域 {number}：周期 {peak.get('period_px', 0):.2f} px，频率方向 {peak.get('frequency_direction_deg', 0):.1f}°，突出度 {peak.get('prominence_db', 0):.1f} dB")
            else:
                lines.append(f"区域 {number}：{roi.get('reason', '没有可靠的周期峰值')}")
        warning = result.get("warning")
        if warning:
            lines.append(str(warning))
        suggestion = result.get("suggested_preset")
        self._suggested = suggestion if suggestion in service.PRESETS else None
        lines.append("建议：" + service.PRESET_LABELS[self._suggested] + "；点击「应用测量建议」后再生成预览。" if self._suggested else "未给出自动预设建议，请以轻参数进行原始像素对比。")
        self.evidence.setPlainText("\n".join(lines))
        self.status.setText("已完成：周期纹理证据已显示，当前优化参数未改变")

    def _apply_suggestion(self):
        if self._busy or self._suggested not in service.PRESETS:
            return
        self.preset.setCurrentIndex(self.preset.findData(self._suggested))
        self._preset_changed()
        self.status.setText("已应用测量建议，请重新生成预览并人工验收")

    def _export(self, scope):
        if self._busy:
            return
        if scope == "current":
            sources = [self._current()] if self._current() else []
        elif scope == "selected":
            sources = [self._items[self.files.row(row)] for row in self.files.selectedItems()]
        else:
            sources = list(self._items)
        if not sources:
            return
        path = QFileDialog.getExistingDirectory(self, f"选择 {len(sources)} 张优化图片的导出目录")
        if not path:
            return
        params = self._parameters()
        self._start_job("export", f"导出进行中：共 {len(sources)} 张，使用当前参数", lambda cancel, progress: service.export_batch(sources, path, params, cancel=cancel, progress=progress), self._export_done)

    def _export_done(self, result, cancelled):
        result = result or {}
        completed, errors = result.get("completed", []), result.get("errors", [])
        label = ("已停止" if result.get("stopped") else
                 "已取消" if cancelled or result.get("cancelled") else "已完成")
        self.status.setText(f"{label}：已导出 {len(completed)} 张 PNG 到所选目录" + (f"，{len(errors)} 张失败" if errors else ""))
        self._show_errors(errors)

    def _show_errors(self, errors):
        if errors:
            self.evidence.setPlainText("\n".join(f"{item.get('name', '图片')}：{item.get('error', '无法完成，请重试')}" for item in errors[:20]) + ("\n其余失败项请逐张重试。" if len(errors)>20 else ""))

"""长图拼接工具栏。按所选排版显示参数，边框和底色共用。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QColorDialog, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSpinBox, QVBoxLayout,
)

from gui_qt.common import bind_checkbox_toasts
from toolbox import image_stitch as service


def _spin(maximum, suffix=" px", minimum=0, value=0):
    spin = QSpinBox()
    spin.setButtonSymbols(QSpinBox.ButtonSymbols.PlusMinus)
    spin.setRange(minimum, maximum)
    spin.setValue(value)
    spin.setSuffix(suffix)
    spin.setMinimumWidth(84 if suffix else 58)
    return spin


def _field(layout, name, field):
    field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    field.setAccessibleName(name)
    label = QLabel(name)
    label.setBuddy(field)
    layout.addWidget(label)
    layout.addWidget(field)
    return label


class StitchSettings(QFrame):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setProperty("variant", "toolbar")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        bar = QHBoxLayout()
        edges = QHBoxLayout()
        for line in (bar, edges):
            line.setSpacing(8)
            layout.addLayout(line)

        self.mode = QComboBox()
        for label, key in (("竖向拼接", "strip"), ("横向拼接", "horizontal"),
                           ("多列拼接", "columns"), ("多行拼接", "rows"),
                           ("模板拼图", "template"), ("台词拼接", "subtitle")):
            self.mode.addItem(label, key)
        self.mode.setMinimumWidth(116)
        _field(bar, "模式", self.mode)
        self.sizing = QComboBox()
        for key in ("largest", "smallest", "original"):
            self.sizing.addItem("", key)
        self.sizing.setMinimumWidth(120)
        self.size_label = _field(bar, "尺寸", self.sizing)
        self.count = _spin(service.MAX_COUNT, "", 2, 3)
        self.count_label = _field(bar, "列数", self.count)
        self.ratio = QComboBox()
        self.ratio.addItems(service.RATIOS)
        self.ratio.setMinimumWidth(86)
        self.ratio.setToolTip("整张图的宽高比。每格会居中裁剪，铺满画布。")
        self.ratio_label = _field(bar, "比例", self.ratio)
        self.column_first = QCheckBox("列优先")
        self.column_first.setToolTip("先从上到下排满一列，再排下一列")
        bar.addWidget(self.column_first)
        self.band = _spin(100, "%", 1, 20)
        self.skip_bottom = _spin(80, "%")
        self.band_label = _field(bar, "台词高度", self.band)
        self.skip_label = _field(bar, "距底部", self.skip_bottom)
        self.band.setToolTip("保留首图，后续每张只取指定高度的台词区域")
        self.skip_bottom.setToolTip("越大，截取的台词区域越靠上")
        bar.addStretch()
        self.auto_button = QPushButton("长截图自动拼接")
        self.auto_button.setProperty("variant", "secondary")
        self.auto_button.setToolTip("竖向需同宽，横向需同高。竖向截图乱序时会尝试按连续编号对齐，手动排序优先。")
        bar.addWidget(self.auto_button)

        self.gap = _spin(service.MAX_GAP)
        self.margin = _spin(service.MAX_MARGIN)
        self.radius = _spin(service.MAX_RADIUS)
        _field(edges, "间距", self.gap)
        _field(edges, "外边距", self.margin)
        _field(edges, "圆角", self.radius)
        edges.addStretch()
        self.color_button = QPushButton("底色")
        self.color_button.setProperty("variant", "secondary")
        self.color_button.clicked.connect(self._pick_color)
        self._set_background(service.WHITE_RGB)
        edges.addWidget(self.color_button)
        self.transparent = QCheckBox("透明背景")
        self.transparent.setToolTip("保留图片透明区域，间距、圆角和留白也会透明")
        edges.addWidget(self.transparent)
        bind_checkbox_toasts(self)

        self.mode.currentIndexChanged.connect(self._mode_changed)
        for combo in (self.sizing, self.ratio):
            combo.currentIndexChanged.connect(self.changed)
        for spin in (self.gap, self.margin, self.radius, self.count):
            spin.valueChanged.connect(self.changed)
        self.band.valueChanged.connect(self._band_changed)
        self.skip_bottom.valueChanged.connect(self._band_changed)
        self.transparent.toggled.connect(self.color_button.setDisabled)
        self.transparent.toggled.connect(self.changed)
        self.column_first.toggled.connect(self.changed)
        self._mode_changed()

    def _mode_changed(self):
        key = self.mode.currentData()
        strip = key in ("strip", "horizontal")
        for control in (self.size_label, self.sizing, self.auto_button):
            control.setVisible(strip)
        labels = ("以最高为准", "以最矮为准") if key == "horizontal" else ("以最宽为准", "以最窄为准")
        for index, label in enumerate((*labels, "原尺寸居中")):
            self.sizing.setItemText(index, label)
        for control in (self.count_label, self.count, self.column_first):
            control.setVisible(key in ("columns", "rows", "template"))
        self.count_label.setText("行数" if key == "rows" else "列数")
        self.count.setAccessibleName(self.count_label.text())
        self.count.setMinimum(1 if key == "template" else 2)
        for control in (self.ratio_label, self.ratio):
            control.setVisible(key == "template")
        for control in (self.band_label, self.band, self.skip_label, self.skip_bottom):
            control.setVisible(key == "subtitle")
        self.changed.emit()

    def _band_changed(self):
        self.skip_bottom.setMaximum(100 - self.band.value())
        self.band.setMaximum(100 - self.skip_bottom.value())
        self.changed.emit()

    def _set_background(self, rgb):
        self._background = rgb
        color = QColor(*rgb)
        swatch = QPixmap(16, 16)
        swatch.fill(self.palette().mid().color())
        with QPainter(swatch) as painter:
            painter.fillRect(1, 1, 14, 14, color)
        self.color_button.setIcon(QIcon(swatch))
        self.color_button.setToolTip(f"更改留白和透明区域的底色，当前为 {color.name().upper()}")

    def _pick_color(self):
        color = QColorDialog.getColor(QColor(*self._background), self, "选择底色",
                                      QColorDialog.ColorDialogOption.DontUseNativeDialog)
        if color.isValid():
            self._set_background(color.getRgb()[:3])
            self.changed.emit()

    def options(self):
        key = self.mode.currentData()
        return service.StitchOptions(
            mode="strip" if key == "horizontal" else key, horizontal=key == "horizontal",
            sizing=self.sizing.currentData(), gap=self.gap.value(), margin=self.margin.value(),
            radius=self.radius.value(), transparent=self.transparent.isChecked(), background=self._background,
            count=self.count.value(), column_first=self.column_first.isChecked(), ratio=self.ratio.currentText(),
            band=self.band.value(), skip_bottom=self.skip_bottom.value(),
        )

    def restore(self, options):
        self.mode.setCurrentIndex(self.mode.findData("horizontal" if options.horizontal else options.mode))
        self.sizing.setCurrentIndex(self.sizing.findData(options.sizing))
        self.count.setValue(options.count)
        self.ratio.setCurrentText(options.ratio)
        self.column_first.setChecked(options.column_first)
        self.skip_bottom.setValue(0)
        self.band.setValue(options.band)
        self.skip_bottom.setValue(options.skip_bottom)
        self.gap.setValue(options.gap)
        self.margin.setValue(options.margin)
        self.radius.setValue(options.radius)
        self.transparent.setChecked(options.transparent)
        self._set_background(options.background)

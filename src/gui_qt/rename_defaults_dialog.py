"""命名投稿的横竖屏预选与三帧抽取参数。"""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGroupBox,
    QHBoxLayout, QLabel, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from toolbox.rename_preview import (
    RenamePreviewDefaults, preview_defaults, preview_live_types, save_preview_defaults,
)


class RenameDefaultsDialog(QDialog):
    saved = Signal(object, bool)

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("默认参数")
        self.setProperty("handlesPageReturn", True)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setMinimumSize(420, 300)
        self.resize(parent.window().size().boundedTo(self.screen().availableGeometry().size())
                    .boundedTo(QSize(720, 520)))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(12)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        group = QGroupBox("默认直播类型")
        form = QFormLayout(group)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        types = preview_live_types()
        self.portrait, self.landscape = QComboBox(), QComboBox()
        for label, combo in (("竖屏", self.portrait), ("横屏", self.landscape)):
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.addItem("不预选", "")
            for name in types:
                combo.addItem(name, name)
            form.addRow(label, combo)
        content.addWidget(group)

        group = QGroupBox("预览抽帧")
        form = QFormLayout(group)
        self.edge_min, self.edge_max, self.center_range = QSpinBox(), QSpinBox(), QSpinBox()
        for label, spin in (("首尾最小偏移", self.edge_min), ("首尾最大偏移", self.edge_max),
                            ("中点前后范围", self.center_range)):
            spin.setRange(0, RenamePreviewDefaults.MAX_SECONDS)
            spin.setSuffix(" 秒")
            spin.setAccessibleName(label)
        edges = QHBoxLayout()
        edges.addWidget(self.edge_min)
        edges.addWidget(QLabel("至"))
        edges.addWidget(self.edge_max)
        edges.addStretch()
        form.addRow("首尾偏移", edges)
        self.center_range.setPrefix("± ")
        self.center_range.setMaximumWidth(self.center_range.sizeHint().width())
        form.addRow("中点偏移", self.center_range)
        hint = QLabel("开头向后、结尾向前各随机取一帧，中间在视频中点前后随机取一帧。短视频会自动缩小范围。")
        hint.setWordWrap(True)
        form.addRow(hint)
        content.addWidget(group)
        content.addStretch(1)
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        buttons = QDialogButtonBox()
        restore = buttons.addButton("恢复默认", QDialogButtonBox.ResetRole)
        restore.clicked.connect(lambda: self._populate(RenamePreviewDefaults()))
        buttons.addButton("取消", QDialogButtonBox.RejectRole)
        buttons.rejected.connect(self.reject)
        save = buttons.addButton("保存", QDialogButtonBox.ApplyRole)
        save.setDefault(True)
        save.setProperty("variant", "primary")
        save.clicked.connect(self._save)
        layout.addWidget(buttons)
        self._populate(preview_defaults())

    def _populate(self, values):
        for combo, name in ((self.portrait, values.portrait), (self.landscape, values.landscape)):
            combo.setCurrentIndex(max(0, combo.findData(name)))
        self.edge_min.setValue(values.edge_min)
        self.edge_max.setValue(values.edge_max)
        self.center_range.setValue(values.center_range)
        self.feedback.clear()

    def _save(self):
        if self.edge_min.value() > self.edge_max.value():
            self.feedback.setText("首尾偏移的起始值不能大于结束值。")
            self.edge_min.setFocus()
            return
        previous = preview_defaults()
        try:
            values = RenamePreviewDefaults(
                portrait=self.portrait.currentData(), landscape=self.landscape.currentData(),
                edge_min=self.edge_min.value(), edge_max=self.edge_max.value(),
                center_range=self.center_range.value(),
            )
            config = save_preview_defaults(values)
        except ValueError:
            self.feedback.setText("直播类型或抽帧范围无效，请重新打开默认参数后选择。")
            return
        except (OSError, RuntimeError):
            self.feedback.setText("未能保存默认参数，请检查配置文件是否可写后重试。")
            return
        resample = (previous.edge_min, previous.edge_max, previous.center_range) != (
            values.edge_min, values.edge_max, values.center_range)
        self.saved.emit(config, resample)
        self.accept()

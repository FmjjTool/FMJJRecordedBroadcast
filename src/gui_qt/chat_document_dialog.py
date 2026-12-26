"""One-shot local export options for the selected desktop conversation."""

from PySide6.QtCore import QDate, QDateTime, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFormLayout,
    QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget,
)

from gui_qt.toolbox_common import ElidedLabel


class ChatDocumentDialog(QDialog):
    def __init__(self, parent, platform_name, conversation):
        super().__init__(parent)
        self.setWindowTitle("导出此会话")
        self.setProperty("windowSurface", True)
        self.setMinimumSize(420, 300)
        available = self.screen().availableGeometry().size().boundedTo(parent.window().size())
        self.resize(min(720, available.width()), min(520, available.height()))
        self.setStyleSheet("""
            QDateEdit#chatDocumentDate { background: palette(base); color: palette(text);
                border: 1px solid palette(mid); border-radius: 6px; padding: 6px; }
            QDateEdit#chatDocumentDate:focus { border-color: palette(highlight); }
            QDateEdit#chatDocumentDate:disabled { background: palette(alternate-base);
                color: palette(placeholder-text); }
            QLabel#chatDateError { color: theme(danger); font-size: 11px; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        content = QWidget()
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        summary = QFrame()
        summary.setProperty("variant", "card")
        top = QVBoxLayout(summary)
        top.setContentsMargins(16, 12, 16, 12)
        top.setSpacing(6)
        title = ElidedLabel(str(conversation.get("name") or "未命名会话"))
        title.setProperty("role", "sectionTitle")
        title.setMinimumHeight(24)
        top.addWidget(title)
        count = int(conversation.get("count") or 0)
        source = QLabel(f"{platform_name}  ·  本机共 {count:,} 条消息")
        source.setProperty("role", "muted")
        top.addWidget(source)
        layout.addWidget(summary)

        card = QFrame()
        card.setProperty("variant", "card")
        form = QFormLayout(card)
        form.setContentsMargins(16, 16, 16, 16)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(12)
        self.file_format = QComboBox()
        self.file_format.addItem("PDF 文档（A4，可搜索）", "pdf")
        self.file_format.addItem("TXT 纯文本", "txt")
        self.file_format.addItem("CSV 表格（Excel / WPS）", "csv")
        self.scope = QComboBox()
        self.scope.addItem("全部本机消息", "all")
        self.scope.addItem("指定日期范围", "dates")
        for caption, combo in (("文件格式", self.file_format), ("导出范围", self.scope)):
            combo.setMinimumWidth(140)
            combo.setMinimumContentsLength(8)
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setFocusPolicy(Qt.StrongFocus)
            combo.setAccessibleName(caption)
            form.addRow(caption, combo)
        last_ts = int(conversation.get("last_ts") or 0)
        last = QDateTime.fromMSecsSinceEpoch(last_ts).date() if last_ts > 0 else QDate.currentDate()
        self.start_date = QDateEdit(last.addDays(-29))
        self.end_date = QDateEdit(last)
        dates = QHBoxLayout()
        dates.setSpacing(8)
        for caption, editor in (("开始日期", self.start_date), ("结束日期", self.end_date)):
            editor.setObjectName("chatDocumentDate")
            editor.setCalendarPopup(True)
            editor.setDisplayFormat("yyyy-MM-dd")
            editor.setDateRange(QDate(1970, 1, 1), QDate(9998, 12, 31))
            editor.setAccessibleName(caption)
            if editor is self.end_date:
                dates.addWidget(QLabel("至"))
            dates.addWidget(editor, 1)
        form.addRow("起止日期", dates)
        self.error = QLabel("结束日期不能早于开始日期")
        self.error.setObjectName("chatDateError")
        form.addRow(self.error)
        self.images = QCheckBox("嵌入本地头像、图片和表情缩略图")
        self.images.setChecked(True)
        form.addRow("PDF 图片", self.images)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setProperty("role", "muted")
        form.addRow(self.hint)
        layout.addWidget(card)

        destination = QFrame()
        destination.setProperty("variant", "subtle")
        note = QVBoxLayout(destination)
        note.setContentsMargins(16, 12, 16, 12)
        details = QLabel(f"文件保存在{platform_name}的导出目录。只读取本机会话，不受搜索或已加载条数限制。")
        details.setWordWrap(True)
        note.addWidget(details)
        layout.addWidget(destination)
        layout.addStretch(1)

        buttons = QDialogButtonBox(self)
        cancel = buttons.addButton("取消", QDialogButtonBox.ActionRole)
        cancel.setProperty("variant", "secondary")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self.export_btn = buttons.addButton("导出", QDialogButtonBox.ActionRole)
        self.export_btn.setProperty("variant", "primary")
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self.accept)
        outer.addWidget(buttons)
        self.file_format.currentIndexChanged.connect(self._sync)
        self.scope.currentIndexChanged.connect(self._sync)
        self.start_date.dateChanged.connect(self._sync)
        self.end_date.dateChanged.connect(self._sync)
        self.images.toggled.connect(self._sync)
        self._sync()
        self.file_format.setFocus()

    def _sync(self):
        pdf = self.file_format.currentData() == "pdf"
        by_date = self.scope.currentData() == "dates"
        invalid = by_date and self.start_date.date() > self.end_date.date()
        self.start_date.setEnabled(by_date)
        self.end_date.setEnabled(by_date)
        self.error.setVisible(invalid)
        self.export_btn.setEnabled(not invalid)
        self.images.setEnabled(pdf)
        if pdf and self.images.isChecked():
            self.hint.setText("缺少本地头像时显示昵称首字。动图只取首帧，在线图片和音视频保留文字标记。")
        elif pdf:
            self.hint.setText("头像显示昵称首字，图片、表情、语音和视频保留文字标记。")
        else:
            self.hint.setText("图片、表情、语音和视频保留文字标记。")

    def options(self) -> dict:
        by_date = self.scope.currentData() == "dates"
        return {"file_format": self.file_format.currentData(),
                "start": self.start_date.date().toPython() if by_date else None,
                "end": self.end_date.date().toPython() if by_date else None,
                "include_images": self.images.isEnabled() and self.images.isChecked()}

"""腾讯文档数据防护调整窗口；配置读写仅经共享 L3 服务。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QLabel, QMessageBox, QPlainTextEdit, QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from gui_qt.common import run_bg
from toolbox.tcdoc import data_protection


class TcDocDataProtectionDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("数据防护")
        self.setModal(False)
        self.setProperty("windowSurface", True)
        self.setMinimumSize(420, 300)
        self.resize(720, 640)
        self._busy = False
        self._positioned = False
        self._controls = {}
        self._description = data_protection.describe()
        self._baseline = self._description["rules"]
        self._revision = self._description["revision"]
        self.setStyleSheet(
            "QGroupBox#tcdocProtectionRules, QGroupBox#tcdocProtectionLocked { "
            "background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }"
            "QLabel#tcdocProtectionNote, QLabel#tcdocProtectionStatus { "
            "background: palette(base); border: 1px solid palette(shadow); "
            "border-radius: 8px; padding: 10px 12px; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setObjectName("tcdocProtectionScroll")
        scroll.setStyleSheet(
            "QScrollArea#tcdocProtectionScroll { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 8px; }")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(12)
        group = QGroupBox("可调整规则")
        group.setObjectName("tcdocProtectionRules")
        form = QFormLayout(group)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setSpacing(12)
        for field in self._description["fields"]:
            name, kind = field["name"], field["type"]
            if kind == "int":
                control = QSpinBox()
                control.setRange(field["min"], field["max"])
                control.setSuffix(field.get("suffix", ""))
                control.setValue(self._baseline[name])
                control.setFocusPolicy(Qt.StrongFocus)
            elif kind == "bool":
                control = QCheckBox("启用")
                control.setChecked(self._baseline[name])
            elif kind == "strlist":
                control = QPlainTextEdit()
                control.setPlaceholderText("每行填写一个腾讯表字段名；留空不增加必填限制")
                control.setPlainText("\n".join(self._baseline[name]))
                control.setMinimumHeight(72)
                control.setMaximumHeight(100)
            else:
                raise ValueError("数据防护字段格式不受支持")
            control.setObjectName("protection_" + name)
            self._controls[name] = (kind, control)
            form.addRow(field["label"], control)
        content.addWidget(group)
        note = QLabel("新增记录校验全部必填字段；局部修改仅校验被改动的必填项。")
        note.setObjectName("tcdocProtectionNote")
        note.setWordWrap(True)
        content.addWidget(note)
        locked = QGroupBox("固定保护（不可调整）")
        locked.setObjectName("tcdocProtectionLocked")
        locked_layout = QVBoxLayout(locked)
        locked_layout.setSpacing(8)
        for text in self._description["locked_rules"]:
            label = QLabel("• " + text)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            locked_layout.addWidget(label)
        content.addWidget(locked)
        content.addStretch(1)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.status = QLabel("保存后，后续写入按新规则校验。")
        self.status.setObjectName("tcdocProtectionStatus")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        footer_panel = QFrame()
        footer_panel.setObjectName("tcdocProtectionFooter")
        footer_panel.setProperty("variant", "card")
        footer_layout = QHBoxLayout(footer_panel)
        footer_layout.setContentsMargins(12, 10, 12, 10)
        self.buttons = QDialogButtonBox()
        self.buttons.setLayoutDirection(Qt.RightToLeft)
        self.buttons.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.close_button = self.buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        self.save_button = self.buttons.addButton("保存", QDialogButtonBox.AcceptRole)
        self.close_button.setLayoutDirection(Qt.LeftToRight)
        self.save_button.setLayoutDirection(Qt.LeftToRight)
        self.save_button.setProperty("variant", "primary")
        self.save_button.setDefault(True)
        self.buttons.rejected.connect(self.reject)
        self.buttons.accepted.connect(self._save)
        footer_layout.addWidget(self.buttons, 0, Qt.AlignRight | Qt.AlignAbsolute)
        layout.addWidget(footer_panel)

    def _values(self):
        values = {}
        for name, (kind, control) in self._controls.items():
            if kind == "int":
                values[name] = control.value()
            elif kind == "bool":
                values[name] = control.isChecked()
            else:
                values[name] = [line.strip() for line in control.toPlainText().splitlines()
                                if line.strip()]
        return values

    def _save(self):
        if self._busy:
            return
        values, revision = self._values(), self._revision
        self._busy = True
        self.buttons.setEnabled(False)
        for _, control in self._controls.values():
            control.setEnabled(False)
        self.status.setText("保存中…")

        def done(result, error):
            self._busy = False
            self.buttons.setEnabled(True)
            for _, control in self._controls.values():
                control.setEnabled(True)
            if error:
                self.status.setText("保存数据防护失败：" + error)
                return
            self._baseline = result["rules"]
            self._revision = result["revision"]
            for name, (kind, control) in self._controls.items():
                value = self._baseline[name]
                if kind == "int":
                    control.setValue(value)
                elif kind == "bool":
                    control.setChecked(value)
                else:
                    control.setPlainText("\n".join(value))
            self.status.setText("已保存，后续写入按新规则检查。")

        run_bg(lambda: data_protection.save_rules(values, expected_revision=revision), done)

    def _can_close(self):
        if self._busy:
            self.status.setText("正在保存，请在保存结束后关闭。")
            return False
        if self._values() == self._baseline:
            return True
        box = QMessageBox(self)
        box.setWindowTitle("放弃修改")
        box.setText("放弃未保存的数据防护修改？")
        box.setInformativeText("已保存的规则仍然生效。")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        discard = box.addButton("放弃修改", QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is discard

    def reject(self):
        if self._can_close():
            super().reject()

    def closeEvent(self, event):
        if self._can_close():
            event.accept()
        else:
            event.ignore()

    def showEvent(self, event):
        super().showEvent(event)
        if self._positioned:
            return
        self._positioned = True
        screen = self.screen().availableGeometry()
        self.resize(min(self.width(), screen.width()), min(self.height(), screen.height()))
        parent = self.parentWidget()
        center = parent.window().frameGeometry().center() if parent else screen.center()
        frame = self.frameGeometry()
        frame.moveCenter(center)
        frame.moveLeft(max(screen.left(), min(frame.left(), screen.right() - frame.width() + 1)))
        frame.moveTop(max(screen.top(), min(frame.top(), screen.bottom() - frame.height() + 1)))
        self.move(frame.topLeft())

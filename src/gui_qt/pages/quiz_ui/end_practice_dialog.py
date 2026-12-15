"""结束任务面板（ESC 弹出 / Enter 确认结束）

- 显示当前进度统计（已答/总题数、正确率）
- 默认焦点在「确认结束」：Enter 直接结束，ESC / 取消 关闭返回答题
- 纯 UI，结束动作由调用方（MainWindow）在 accepted 时执行
"""
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QPushButton, QFrame)
from PySide6.QtCore import Qt
from .style import apply_style


class EndPracticeDialog(QDialog):
    def __init__(self, parent, answered: int, total: int,
                 correct: int, accuracy: float, bank_name: str = ""):
        super().__init__(parent)
        apply_style(self)
        self.setWindowTitle("结束任务")
        self.setModal(True)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)

        title = QLabel("结束练习？")
        title.setProperty("role", "dialogTitle")
        layout.addWidget(title)

        info = QLabel(
            f"题库：{bank_name}\n"
            f"已答：{answered} / {total}\n"
            f"正确：{correct}　正确率：{accuracy:.1f}%")
        info.setWordWrap(True)
        layout.addWidget(info)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(line)

        btn_row = QHBoxLayout()
        self.cancel_btn = QPushButton("取消")
        self.confirm_btn = QPushButton("确认结束")
        self.confirm_btn.setDefault(True)        # Enter 默认触发「确认结束」
        self.confirm_btn.setProperty("variant", "danger")
        self.cancel_btn.setProperty("variant", "ghost")
        self.confirm_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addStretch()
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.confirm_btn)
        layout.addLayout(btn_row)

    def keyPressEvent(self, event):
        # Enter → 确认结束；ESC → 关闭返回答题（Qt 默认 reject）
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.accept()
            event.accept()
        else:
            super().keyPressEvent(event)

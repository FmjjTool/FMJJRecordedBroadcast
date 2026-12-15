"""考试信息填写对话框（考试模式开始前填写）"""
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                             QLineEdit, QPushButton, QMessageBox, QFormLayout)
from PySide6.QtCore import Qt
from .style import apply_style


class ExamInfoDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        apply_style(self)
        self.setWindowTitle("考试信息")
        self.setModal(True)
        self.resize(420, 340)
        
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        title = QLabel("<h2>填写考试信息</h2>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        
        form = QFormLayout()
        
        self.student_edit = QLineEdit("默认考试人")
        self.student_edit.setPlaceholderText("必填")
        form.addRow("考试人 *:", self.student_edit)
        
        self.class_edit = QLineEdit()
        self.class_edit.setPlaceholderText("选填")
        form.addRow("班级:", self.class_edit)
        
        self.grade_edit = QLineEdit()
        self.grade_edit.setPlaceholderText("选填")
        form.addRow("年级:", self.grade_edit)
        
        self.school_edit = QLineEdit()
        self.school_edit.setPlaceholderText("选填")
        form.addRow("学校:", self.school_edit)
        
        layout.addLayout(form)
        
        hint = QLabel("* 为必填项，其余选填")
        hint.setProperty("role", "muted")
        layout.addWidget(hint)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        ok_btn = QPushButton("开始考试")
        ok_btn.setProperty("variant", "primary")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self._on_confirm)
        btn_layout.addWidget(ok_btn)
        
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)
        layout.addLayout(btn_layout)
    
    def _on_confirm(self):
        if not self.student_edit.text().strip():
            QMessageBox.warning(self, "提示", "考试人为必填项，请填写！")
            return
        self.accept()
    
    def get_exam_info(self):
        """返回考试信息字典"""
        return {
            'student': self.student_edit.text().strip(),
            'class': self.class_edit.text().strip(),
            'grade': self.grade_edit.text().strip(),
            'school': self.school_edit.text().strip(),
        }

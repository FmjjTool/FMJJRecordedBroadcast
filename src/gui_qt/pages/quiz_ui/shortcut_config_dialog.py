from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, 
                             QPushButton, QLineEdit, QGroupBox, QMessageBox,
                             QKeySequenceEdit)
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence
from toolbox.quiz.shortcut_defaults import DEFAULT_SHORTCUTS
from toolbox import quiz
from .style import apply_style


class ShortcutConfigDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        apply_style(self)
        self.setWindowTitle("快捷键配置")
        self.setModal(True)
        self.resize(500, 600)
        
        try:
            self.shortcuts = quiz.shortcuts()
        except quiz.ERRORS:
            self.shortcuts = dict(DEFAULT_SHORTCUTS)
        
        self.init_ui()
    
    def init_ui(self):
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        title = QLabel("<h2>自定义快捷键</h2>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        
        # 导航快捷键组
        nav_group = QGroupBox("导航快捷键")
        nav_layout = QVBoxLayout()
        nav_group.setLayout(nav_layout)
        
        self.prev_edit = self.create_shortcut_row("上一题:", "prev_question", nav_layout)
        self.next_edit = self.create_shortcut_row("下一题:", "next_question", nav_layout)
        self.submit_edit = self.create_shortcut_row("提交答案:", "submit_answer", nav_layout)
        self.finish_edit = self.create_shortcut_row("结束练习:", "finish_practice", nav_layout)
        
        layout.addWidget(nav_group)
        
        # 选项快捷键组
        option_group = QGroupBox("选项快捷键")
        option_layout = QVBoxLayout()
        option_group.setLayout(option_layout)
        
        self.option_a_edit = self.create_shortcut_row("选项A:", "option_a", option_layout)
        self.option_b_edit = self.create_shortcut_row("选项B:", "option_b", option_layout)
        self.option_c_edit = self.create_shortcut_row("选项C:", "option_c", option_layout)
        self.option_d_edit = self.create_shortcut_row("选项D:", "option_d", option_layout)
        self.option_e_edit = self.create_shortcut_row("选项E:", "option_e", option_layout)
        self.option_f_edit = self.create_shortcut_row("选项F:", "option_f", option_layout)
        self.option_g_edit = self.create_shortcut_row("选项G:", "option_g", option_layout)
        self.option_h_edit = self.create_shortcut_row("选项H:", "option_h", option_layout)
        
        layout.addWidget(option_group)
        
        # 判断题快捷键组
        tf_group = QGroupBox("判断题快捷键")
        tf_layout = QVBoxLayout()
        tf_group.setLayout(tf_layout)
        
        self.true_edit = self.create_shortcut_row("选择【对】:", "true_option", tf_layout)
        self.false_edit = self.create_shortcut_row("选择【错】:", "false_option", tf_layout)
        
        layout.addWidget(tf_group)
        
        # 按钮区
        button_layout = QHBoxLayout()
        
        default_btn = QPushButton("恢复默认")
        default_btn.clicked.connect(self.restore_defaults)
        button_layout.addWidget(default_btn)
        
        save_btn = QPushButton("保存")
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self.save_shortcuts)
        button_layout.addWidget(save_btn)
        
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        button_layout.addWidget(cancel_btn)
        
        layout.addLayout(button_layout)
    
    def create_shortcut_row(self, label_text, key, parent_layout):
        row_layout = QHBoxLayout()
        
        label = QLabel(label_text)
        label.setMinimumWidth(100)
        row_layout.addWidget(label)
        
        edit = QKeySequenceEdit()
        if key in self.shortcuts:
            edit.setKeySequence(QKeySequence(self.shortcuts[key]))
        row_layout.addWidget(edit)
        
        parent_layout.addLayout(row_layout)
        return edit
    
    def get_default_shortcuts(self):
        return dict(DEFAULT_SHORTCUTS)
    
    def save_shortcuts(self):
        self.shortcuts = {
            "prev_question": self.prev_edit.keySequence().toString(),
            "next_question": self.next_edit.keySequence().toString(),
            "submit_answer": self.submit_edit.keySequence().toString(),
            "finish_practice": self.finish_edit.keySequence().toString(),
            "option_a": self.option_a_edit.keySequence().toString(),
            "option_b": self.option_b_edit.keySequence().toString(),
            "option_c": self.option_c_edit.keySequence().toString(),
            "option_d": self.option_d_edit.keySequence().toString(),
            "option_e": self.option_e_edit.keySequence().toString(),
            "option_f": self.option_f_edit.keySequence().toString(),
            "option_g": self.option_g_edit.keySequence().toString(),
            "option_h": self.option_h_edit.keySequence().toString(),
            "true_option": self.true_edit.keySequence().toString(),
            "false_option": self.false_edit.keySequence().toString()
        }
        
        try:
            quiz.shortcuts(self.shortcuts)
            QMessageBox.information(self, "成功", "快捷键配置已保存！")
            self.accept()
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存失败：{str(e)}")
    
    def restore_defaults(self):
        reply = QMessageBox.question(self, "确认", 
                                      "确定要恢复默认快捷键设置吗？",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        
        if reply == QMessageBox.StandardButton.Yes:
            defaults = self.get_default_shortcuts()
            
            self.prev_edit.setKeySequence(QKeySequence(defaults["prev_question"]))
            self.next_edit.setKeySequence(QKeySequence(defaults["next_question"]))
            self.submit_edit.setKeySequence(QKeySequence(defaults["submit_answer"]))
            self.finish_edit.setKeySequence(QKeySequence(defaults["finish_practice"]))
            self.option_a_edit.setKeySequence(QKeySequence(defaults["option_a"]))
            self.option_b_edit.setKeySequence(QKeySequence(defaults["option_b"]))
            self.option_c_edit.setKeySequence(QKeySequence(defaults["option_c"]))
            self.option_d_edit.setKeySequence(QKeySequence(defaults["option_d"]))
            self.option_e_edit.setKeySequence(QKeySequence(defaults["option_e"]))
            self.option_f_edit.setKeySequence(QKeySequence(defaults["option_f"]))
            self.option_g_edit.setKeySequence(QKeySequence(defaults["option_g"]))
            self.option_h_edit.setKeySequence(QKeySequence(defaults["option_h"]))
            self.true_edit.setKeySequence(QKeySequence(defaults["true_option"]))
            self.false_edit.setKeySequence(QKeySequence(defaults["false_option"]))
            
            # 直接保存并应用
            self.save_shortcuts()

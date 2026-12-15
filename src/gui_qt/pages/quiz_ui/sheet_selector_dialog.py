"""工作表选择对话框（Excel 多表导入时使用）"""
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QPushButton,
                             QLabel, QListWidget, QListWidgetItem)
from PySide6.QtCore import Qt
from .style import apply_style


class SheetSelectorDialog(QDialog):
    def __init__(self, sheets: list, parent=None):
        super().__init__(parent)
        apply_style(self)
        self.setWindowTitle("选择工作表")
        self.setModal(True)
        self.resize(400, 300)
        
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        label = QLabel("检测到多个工作表，请选择要导入的表：")
        layout.addWidget(label)
        
        self.sheet_list = QListWidget()
        self.sheet_list.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        
        for sheet in sheets:
            item = QListWidgetItem(f"{sheet.name} ({sheet.row_count} 题)")
            item.setData(Qt.ItemDataRole.UserRole, sheet.name)
            self.sheet_list.addItem(item)
        
        layout.addWidget(self.sheet_list)
        
        button_layout = QHBoxLayout()
        
        select_all_btn = QPushButton("全选")
        select_all_btn.clicked.connect(self.select_all)
        button_layout.addWidget(select_all_btn)
        
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self.clear_selection)
        button_layout.addWidget(clear_btn)
        
        layout.addLayout(button_layout)
        
        confirm_layout = QHBoxLayout()
        ok_btn = QPushButton("确定")
        ok_btn.clicked.connect(self.accept)
        confirm_layout.addWidget(ok_btn)
        
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        confirm_layout.addWidget(cancel_btn)
        
        layout.addLayout(confirm_layout)
    
    def select_all(self):
        for i in range(self.sheet_list.count()):
            self.sheet_list.item(i).setSelected(True)
    
    def clear_selection(self):
        self.sheet_list.clearSelection()
    
    def get_selected_sheets(self):
        selected = []
        for item in self.sheet_list.selectedItems():
            selected.append(item.data(Qt.ItemDataRole.UserRole))
        return selected

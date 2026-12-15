from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QListWidget, 
                             QPushButton, QLabel, QListWidgetItem, QCheckBox)
from PySide6.QtCore import Qt
from .style import apply_style


class QuestionSelectorDialog(QDialog):
    """题目选择对话框"""
    
    def __init__(self, questions, parent=None, selected_ids=()):
        super().__init__(parent)
        apply_style(self)
        self.questions = questions
        self.selected_ids = []
        self.init_ui()
        wanted = set(selected_ids)
        for i in range(self.question_list.count()):
            item = self.question_list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) in wanted:
                item.setSelected(True)
        self.update_stats()
    
    def init_ui(self):
        self.setWindowTitle("选择题目")
        self.setMinimumSize(600, 500)
        
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        # 说明
        info_label = QLabel("请选择要练习的题目（可多选）：")
        info_label.setProperty("role", "muted")
        layout.addWidget(info_label)
        
        # 题目列表
        self.question_list = QListWidget()
        self.question_list.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        
        for question in self.questions:
            # 显示题目ID、类型和内容
            type_str = {
                'SINGLE_CHOICE': '单选',
                'MULTIPLE_CHOICE': '多选',
                'TRUE_FALSE': '判断',
                'FILL_BLANK': '填空'
            }.get(question.question_type.name, '未知')
            
            item_text = f"[{type_str}] {question.id}. {question.content[:60]}..."
            item = QListWidgetItem(item_text)
            item.setData(Qt.ItemDataRole.UserRole, question.id)
            self.question_list.addItem(item)
        
        layout.addWidget(self.question_list)
        
        # 统计信息
        self.stats_label = QLabel(f"共 {len(self.questions)} 道题目，已选择 0 道")
        layout.addWidget(self.stats_label)
        
        # 按钮区域
        button_layout = QHBoxLayout()
        
        select_all_btn = QPushButton("全选")
        select_all_btn.clicked.connect(self.select_all)
        button_layout.addWidget(select_all_btn)
        
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self.clear_selection)
        button_layout.addWidget(clear_btn)
        
        button_layout.addStretch()
        
        ok_btn = QPushButton("确定")
        ok_btn.clicked.connect(self.accept)
        ok_btn.setProperty("variant", "primary")
        button_layout.addWidget(ok_btn)
        
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        button_layout.addWidget(cancel_btn)
        
        layout.addLayout(button_layout)
        
        # 连接信号
        self.question_list.itemSelectionChanged.connect(self.update_stats)
    
    def select_all(self):
        """全选"""
        for i in range(self.question_list.count()):
            self.question_list.item(i).setSelected(True)
    
    def clear_selection(self):
        """清空选择"""
        self.question_list.clearSelection()
    
    def update_stats(self):
        """更新统计信息"""
        selected_count = len(self.question_list.selectedItems())
        total_count = len(self.questions)
        self.stats_label.setText(f"共 {total_count} 道题目，已选择 {selected_count} 道")
    
    def get_selected_question_ids(self):
        """获取选中的题目ID列表"""
        selected_ids = []
        for item in self.question_list.selectedItems():
            question_id = item.data(Qt.ItemDataRole.UserRole)
            selected_ids.append(question_id)
        return selected_ids

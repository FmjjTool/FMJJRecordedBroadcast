from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QCheckBox, 
                             QPushButton, QLabel, QMessageBox, QGroupBox)
from PySide6.QtCore import Qt
from toolbox.quiz.template_generator import TemplateGenerator
import os
from .style import apply_style


class TemplateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        apply_style(self)
        self.setWindowTitle("生成题库模板")
        self.setModal(True)
        self.resize(400, 350)
        self.generated_files = []  # 记录生成文件的完整路径
        
        self.init_ui()
    
    def init_ui(self):
        layout = QVBoxLayout()
        self.setLayout(layout)
        
        title = QLabel("<h2>选择要生成的模板</h2>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        
        info = QLabel("模板将生成到导出目录的「刷题工具/templates」")
        info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        info.setProperty("role", "muted")
        layout.addWidget(info)
        
        # Excel模板组
        excel_group = QGroupBox("Excel模板")
        excel_layout = QVBoxLayout()
        excel_group.setLayout(excel_layout)
        
        self.xlsx_single = QCheckBox("Excel单表模板 (推荐)")
        self.xlsx_single.setChecked(True)
        excel_layout.addWidget(self.xlsx_single)
        
        self.xlsx_multi = QCheckBox("Excel多表模板")
        excel_layout.addWidget(self.xlsx_multi)
        
        layout.addWidget(excel_group)
        
        # CSV模板组
        csv_group = QGroupBox("CSV模板")
        csv_layout = QVBoxLayout()
        csv_group.setLayout(csv_layout)
        
        self.csv_single = QCheckBox("CSV单表模板")
        csv_layout.addWidget(self.csv_single)
        
        self.csv_multi = QCheckBox("CSV多表模板")
        csv_layout.addWidget(self.csv_multi)
        
        layout.addWidget(csv_group)
        
        # 按钮区
        button_layout = QHBoxLayout()
        
        select_all_btn = QPushButton("全选")
        select_all_btn.clicked.connect(self.select_all)
        button_layout.addWidget(select_all_btn)
        
        deselect_all_btn = QPushButton("取消全选")
        deselect_all_btn.clicked.connect(self.deselect_all)
        button_layout.addWidget(deselect_all_btn)
        
        layout.addLayout(button_layout)
        
        button_layout2 = QHBoxLayout()
        
        generate_btn = QPushButton("生成模板")
        generate_btn.clicked.connect(self.generate_templates)
        generate_btn.setProperty("variant", "primary")
        button_layout2.addWidget(generate_btn)
        
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        button_layout2.addWidget(cancel_btn)
        
        layout.addLayout(button_layout2)
    
    def select_all(self):
        self.xlsx_single.setChecked(True)
        self.xlsx_multi.setChecked(True)
        self.csv_single.setChecked(True)
        self.csv_multi.setChecked(True)
    
    def deselect_all(self):
        self.xlsx_single.setChecked(False)
        self.xlsx_multi.setChecked(False)
        self.csv_single.setChecked(False)
        self.csv_multi.setChecked(False)
    
    def generate_templates(self):
        if not any([self.xlsx_single.isChecked(), self.xlsx_multi.isChecked(),
                    self.csv_single.isChecked(), self.csv_multi.isChecked()]):
            QMessageBox.warning(self, "警告", "请至少选择一个模板类型！")
            return
        
        try:
            output_dir = TemplateGenerator.directory()
            generated_files = []
            self.generated_files = []
            
            if self.xlsx_single.isChecked():
                file_path = TemplateGenerator.generate_xlsx_single(output_dir)
                generated_files.append(os.path.basename(file_path))
                self.generated_files.append(file_path)
            
            if self.xlsx_multi.isChecked():
                file_path = TemplateGenerator.generate_xlsx_multi(output_dir)
                generated_files.append(os.path.basename(file_path))
                self.generated_files.append(file_path)
            
            if self.csv_single.isChecked():
                file_path = TemplateGenerator.generate_csv_single(output_dir)
                generated_files.append(os.path.basename(file_path))
                self.generated_files.append(file_path)
            
            if self.csv_multi.isChecked():
                files = TemplateGenerator.generate_csv_multi(output_dir)
                for file_path in files:
                    generated_files.append(os.path.basename(file_path))
                    self.generated_files.append(file_path)
            
            msg = f"模板生成成功！\n\n共生成 {len(generated_files)} 个文件：\n"
            msg += "\n".join(f"• {f}" for f in generated_files[:10])
            if len(generated_files) > 10:
                msg += f"\n... 还有 {len(generated_files) - 10} 个文件"
            
            QMessageBox.information(self, "成功", msg)
            self.accept()
            
        except Exception as e:
            QMessageBox.critical(self, "错误", f"生成模板失败：{str(e)}")

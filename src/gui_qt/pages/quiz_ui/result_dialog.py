from PySide6.QtWidgets import (QDialog, QWidget, QVBoxLayout, QHBoxLayout, QTableWidget, 
                             QTableWidgetItem, QPushButton, QLabel, QHeaderView,
                             QFileDialog, QMessageBox, QFrame, QSizePolicy)
from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QFont, QFontDatabase, QColor, QPainter, QPixmap, QPen
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
import os
from datetime import datetime
from toolbox.quiz.result_export import export_result
from toolbox.quiz.exchange import output_file, suggested_path
from .style import apply_style, BrandMark, color


class ResultDialog(QDialog):
    embedded_closed = Signal()

    def __init__(self, session, parent=None, exam_info=None, start_time=None, end_time=None, embedded=False):
        super().__init__(parent)
        apply_style(self)
        self._embedded = embedded
        self.session = session
        self.parent_window = parent
        self.exam_info = exam_info
        self.start_time = start_time
        self.end_time = end_time
        if embedded:
            # 作为主窗口内的页面显示，不再是独立二级窗口
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        else:
            self.setWindowTitle("练习结果")
            self.setModal(True)
            # 比父窗口小15%
            if parent:
                parent_size = parent.size()
                self.resize(int(parent_size.width() * 0.85), int(parent_size.height() * 0.85))
            else:
                self.resize(850, 595)
        
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        self.setLayout(layout)
        
        # 统计信息
        stats = session.get_statistics()
        earned = stats.get('earned_score', 0)
        full = stats.get('total_score', 0)
        rate = stats.get('score_rate', 0.0)
        wrong_count = stats['answered'] - stats['correct']

        head_row = QHBoxLayout()
        head_row.setSpacing(12)
        head_row.addWidget(BrandMark(42))
        head_col = QVBoxLayout()
        head_col.setSpacing(2)
        title_label = QLabel("练习完成")
        title_label.setProperty("role", "dialogTitle")
        head_col.addWidget(title_label)
        sub_label = QLabel(f"共 {stats['total']} 题 · 已答 {stats['answered']} 题")
        sub_label.setProperty("role", "muted")
        head_col.addWidget(sub_label)
        head_row.addLayout(head_col, 1)
        layout.addLayout(head_row)

        def _card(kind, caption, value_html):
            card = QFrame()
            card.setObjectName(kind)
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(16, 12, 16, 12)
            card_layout.setSpacing(4)
            cap = QLabel(caption)
            cap.setProperty("role", "muted")
            card_layout.addWidget(cap)
            val = QLabel(value_html)
            card_layout.addWidget(val)
            return card

        cards_row = QHBoxLayout()
        cards_row.setSpacing(10)
        cards_row.addWidget(_card(
            "ScoreCard", "得分",
            f"<span style='font-size:18pt; font-weight:700; color:{color('link')};'>{earned}</span>"
            f"<span style='font-size:10pt; color:{color('muted')};'> / {full} 分（{rate:.1f}%）</span>"), 2)
        acc_color = color("success") if stats["accuracy"] >= 60 else color("danger")
        cards_row.addWidget(_card(
            "StatCard", "正确率",
            f"<span style='font-size:15pt; font-weight:700; color:{acc_color};'>"
            f"{stats['accuracy']:.1f}%</span>"), 1)
        cards_row.addWidget(_card(
            "StatCard", "正确",
            f"<span style='font-size:15pt; font-weight:700; color:{color('success')};'>"
            f"{stats['correct']}</span>"), 1)
        cards_row.addWidget(_card(
            "StatCard", "错误",
            f"<span style='font-size:15pt; font-weight:700; color:{color('danger')};'>"
            f"{wrong_count}</span>"), 1)
        layout.addLayout(cards_row)
        
        # 详细结果表格
        detail_label = QLabel("详细结果")
        detail_label.setProperty("role", "sectionTitle")
        layout.addWidget(detail_label)
        
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setHorizontalHeaderLabels(
            ["题号", "题型", "题目", "你的答案", "正确答案", "结果", "得分/分值"])
        
        # 设置列宽
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        
        self.table.setColumnWidth(0, 60)
        self.table.setColumnWidth(1, 80)
        self.table.setColumnWidth(5, 80)
        self.table.setColumnWidth(6, 90)
        
        # 填充数据
        self.populate_table()
        
        layout.addWidget(self.table)
        
        # 按钮区域
        button_layout = QHBoxLayout()
        button_layout.addStretch(1)
        
        export_btn = QPushButton("导出为 Excel")
        export_btn.clicked.connect(self.export_to_excel)
        export_btn.setProperty("variant", "primary")
        button_layout.addWidget(export_btn)
        
        # 考试模式下提供成绩表图片保存
        if self.exam_info:
            score_img_btn = QPushButton("保存成绩表图片")
            score_img_btn.clicked.connect(self.save_score_image)
            button_layout.addWidget(score_img_btn)
        
        close_btn = QPushButton("返回" if embedded else "关闭")
        if embedded:
            close_btn.clicked.connect(self.embedded_closed.emit)
        else:
            close_btn.clicked.connect(self.accept)
        button_layout.addWidget(close_btn)
        
        layout.addLayout(button_layout)
    
    def populate_table(self):
        questions = self.session.questions
        self.table.setRowCount(len(questions))
        
        for idx, question in enumerate(questions):
            # 题号
            item = QTableWidgetItem(str(idx + 1))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(idx, 0, item)
            
            # 题型
            item = QTableWidgetItem(question.question_type.value)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(idx, 1, item)
            
            # 题目（截断显示）
            content = question.content
            if len(content) > 50:
                content = content[:50] + "..."
            item = QTableWidgetItem(content)
            self.table.setItem(idx, 2, item)
            
            # 你的答案
            user_answer = self.session.get_user_answer(question.id)
            if user_answer:
                item = QTableWidgetItem(user_answer)
            else:
                item = QTableWidgetItem("未作答")
                item.setForeground(QColor(color("muted")))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(idx, 3, item)
            
            # 正确答案
            item = QTableWidgetItem(question.answer)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(idx, 4, item)
            
            # 结果
            if user_answer:
                is_correct = self.session.get_answer_result(question.id)
                if is_correct:
                    item = QTableWidgetItem("✓ 正确")
                    item.setForeground(QColor(color("success")))
                else:
                    item = QTableWidgetItem("✗ 错误")
                    item.setForeground(QColor(color("danger")))
            else:
                item = QTableWidgetItem("未答")
                item.setForeground(QColor(color("muted")))
            
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            bold_font = item.font()
            bold_font.setBold(True)
            item.setFont(bold_font)
            self.table.setItem(idx, 5, item)
            
            # 得分/分值
            q_score = self.session.get_question_score(question.id)
            got = q_score if self.session.get_answer_result(question.id) else 0
            item = QTableWidgetItem(f"{got} / {q_score}")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if got > 0:
                item.setForeground(QColor(color("success")))
            elif user_answer:
                item.setForeground(QColor(color("danger")))
            else:
                item.setForeground(QColor(color("muted")))
            self.table.setItem(idx, 6, item)
        
        self.table.resizeRowsToContents()
    
    def export_to_excel(self):
        file_path, _ = QFileDialog.getSaveFileName(
            self, "导出结果",
            suggested_path(f"练习结果_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"),
            "Excel文件 (*.xlsx)")
        if not file_path:
            return
        try:
            export_result(self.session, file_path)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"导出失败：{e}")
            return
        QMessageBox.information(self, "成功", f"结果已导出到：\n{file_path}")

    @staticmethod
    def _fmt_time(dt):
        if dt:
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        return ""
    
    def save_score_image(self):
        """保存成绩表图片"""
        file_path, _ = QFileDialog.getSaveFileName(
            self, "保存成绩表",
            suggested_path(f"成绩表_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"),
            "PNG图片 (*.png)")
        if not file_path:
            return
        try:
            with output_file(file_path, ('.png',)) as temp:
                self._render_score_image(str(temp))
            QMessageBox.information(self, "成功", f"成绩表已保存到：\n{file_path}")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存成绩表失败：{e}")
    
    def _render_score_image(self, file_path):
        """用 QPainter 绘制成绩表图片（分数突出显示）"""
        # 选择一个支持中文的字体，跨平台兼容
        families = QFontDatabase().families()
        candidates = ['Microsoft YaHei', '微软雅黑', 'PingFang SC', 'SimHei', '黑体',
                      'SimSun', '宋体', 'Noto Sans CJK SC', 'WenQuanYi Micro Hei',
                      'Arial Unicode MS']
        family = next((f for f in candidates if f in families), families[0] if families else '')
        
        def _font(size, bold=False):
            f = QFont(family, size)
            if bold:
                f.setWeight(QFont.Weight.Bold)
            return f
        
        stats = self.session.get_statistics()
        correct = stats['correct']
        total = stats['total']
        answered = stats['answered']
        wrong = answered - correct
        accuracy = stats['accuracy']
        score = stats.get('earned_score', 0)
        total_score = stats.get('total_score', 0)
        
        W, H = 800, 1000
        pixmap = QPixmap(W, H)
        pixmap.fill(QColor("white"))
        
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        
        # 标题
        painter.setPen(QColor("#333333"))
        painter.setFont(_font(34, True))
        painter.drawText(QRectF(0, 40, W, 60), Qt.AlignmentFlag.AlignCenter, "考 试 成 绩 表")
        
        # 分隔线
        painter.setPen(QPen(QColor("#CCCCCC"), 2))
        painter.drawLine(60, 130, W - 60, 130)
        
        # 信息区
        info = self.exam_info or {}
        painter.setFont(_font(16))
        
        lines = [("考试人", info.get('student', ''))]
        if info.get('school'):
            lines.append(("学校", info['school']))
        if info.get('grade'):
            lines.append(("年级", info['grade']))
        if info.get('class'):
            lines.append(("班级", info['class']))
        lines.append(("开始时间", self._fmt_time(self.start_time)))
        lines.append(("结束时间", self._fmt_time(self.end_time)))
        
        y = 180
        for label, value in lines:
            painter.setPen(QColor("#888888"))
            painter.drawText(QRectF(80, y, 200, 38), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            painter.setPen(QColor("#333333"))
            painter.drawText(QRectF(300, y, 420, 38), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)
            y += 48
        
        # 分数区（突出显示）
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#E8F5E9"))
        painter.drawRoundedRect(QRectF(60, y + 10, W - 120, 190), 16, 16)
        
        painter.setPen(QColor("#2E7D32"))
        painter.setFont(_font(66, True))
        painter.drawText(QRectF(60, y + 20, W - 120, 95), Qt.AlignmentFlag.AlignCenter, f"{score} 分")
        
        painter.setPen(QColor("#666666"))
        painter.setFont(_font(18))
        painter.drawText(QRectF(60, y + 118, W - 120, 44), Qt.AlignmentFlag.AlignCenter, f"满分 {total_score} 分")
        
        y += 220
        
        # 统计区
        painter.setFont(_font(16))
        stat_items = [
            ("总题数", f"{total} 题", "#333333"),
            ("已答题数", f"{answered} 题", "#333333"),
            ("正确题数", f"{correct} 题", "#2E7D32"),
            ("错误题数", f"{wrong} 题", "#C62828"),
            ("正确率", f"{accuracy:.1f}%", "#333333"),
        ]
        for label, value, color in stat_items:
            painter.setPen(QColor("#888888"))
            painter.drawText(QRectF(80, y, 200, 40), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            painter.setPen(QColor(color))
            painter.drawText(QRectF(300, y, 420, 40), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)
            y += 48
        
        # 底部水印
        painter.setPen(QColor("#BBBBBB"))
        painter.setFont(_font(11))
        painter.drawText(QRectF(0, H - 60, W, 40), Qt.AlignmentFlag.AlignCenter, "智能刷题系统 v2.0 生成")
        
        painter.end()
        pixmap.save(file_path, "PNG")

"""练习历史：查看、恢复未完成记录与删除记录（本机共享存储，无账户筛选）。"""
from datetime import datetime
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from toolbox.quiz.progress import PracticeRecord, STATUS_LABEL
from .style import apply_style


def _parse_dt(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


class PracticeHistoryDialog(QDialog):
    def __init__(self, parent, progress, resume_callback):
        super().__init__(parent)
        apply_style(self)
        self.progress = progress
        self.resume_callback = resume_callback

        self.setWindowTitle("练习历史")
        self.resize(880, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)

        title = QLabel("练习历史")
        title.setProperty("role", "dialogTitle")
        layout.addWidget(title)

        filter_box = QGroupBox("筛选")
        f_layout = QHBoxLayout(filter_box)

        f_layout.addWidget(QLabel("题库:"))
        self.bank_combo = QComboBox()
        f_layout.addWidget(self.bank_combo)

        f_layout.addWidget(QLabel("时间:"))
        self.time_combo = QComboBox()
        self.time_combo.addItems(["全部", "最近 7 天", "最近 30 天"])
        f_layout.addWidget(self.time_combo)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setProperty("compact", True)
        self.refresh_btn.clicked.connect(self._reload)
        f_layout.addWidget(self.refresh_btn)

        f_layout.addStretch()
        layout.addWidget(filter_box)

        self.bank_combo.currentIndexChanged.connect(self._apply_filters)
        self.time_combo.currentIndexChanged.connect(self._apply_filters)

        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["开始时间", "题库", "模式", "状态", "进度", "正确率", "操作"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, 1)

        self.hint_label = QLabel("")
        self.hint_label.setProperty("role", "muted")
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

        close_btn = QPushButton("关闭")
        close_btn.setProperty("compact", True)
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn, alignment=Qt.AlignmentFlag.AlignRight)

        self._rows = []
        self._reload()

    def _reload(self):
        try:
            rows = self.progress.list_records()
        except Exception as exc:
            rows = []
            self.hint_label.setText(str(exc))
        self._rows = rows

        banks = []
        seen = set()
        for rec in rows:
            name = rec.bank_name
            if name and name not in seen:
                seen.add(name)
                banks.append(name)
        prev_bank = self.bank_combo.currentData()
        self.bank_combo.blockSignals(True)
        self.bank_combo.clear()
        self.bank_combo.addItem("全部题库", "__all__")
        for name in banks:
            self.bank_combo.addItem(name, name)
        idx = self.bank_combo.findData(prev_bank)
        if idx >= 0:
            self.bank_combo.setCurrentIndex(idx)
        self.bank_combo.blockSignals(False)

        self._apply_filters()

    def _apply_filters(self):
        bank_filter = self.bank_combo.currentData()
        time_filter = self.time_combo.currentText()
        now = datetime.now()
        shown = []
        for rec in self._rows:
            if bank_filter and bank_filter != "__all__" and rec.bank_name != bank_filter:
                continue
            if time_filter == "最近 7 天":
                dt = _parse_dt(rec.started_at)
                if dt is None or (now - dt).days > 7:
                    continue
            elif time_filter == "最近 30 天":
                dt = _parse_dt(rec.started_at)
                if dt is None or (now - dt).days > 30:
                    continue
            shown.append(rec)
        shown.sort(key=lambda r: r.started_at, reverse=True)
        self._render(shown)

    def _render(self, rows):
        self.table.setRowCount(len(rows))
        for r, rec in enumerate(rows):
            started = (rec.started_at or "").replace("T", " ").split(".")[0]
            values = [
                started,
                rec.bank_name or "-",
                rec.study_mode or "-",
                STATUS_LABEL.get(rec.status, rec.status),
                f"{rec.answered}/{rec.total}" if rec.total else "-",
                f"{rec.accuracy:.1f}%" if rec.answered else "-",
            ]
            for c, v in enumerate(values):
                item = QTableWidgetItem(str(v))
                if c != 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(r, c, item)

            op = QWidget()
            op_layout = QHBoxLayout(op)
            op_layout.setContentsMargins(2, 2, 2, 2)
            op_layout.setSpacing(4)
            can_resume = rec.status != "completed" and not self.progress.is_running
            resume_btn = QPushButton("恢复" if can_resume else "不可恢复")
            resume_btn.setProperty("variant", "primary")
            resume_btn.setProperty("compact", True)
            resume_btn.setEnabled(can_resume)
            resume_btn.clicked.connect(lambda _checked=False, rec=rec: self._on_resume(rec))
            op_layout.addWidget(resume_btn)
            del_btn = QPushButton("删除")
            del_btn.setProperty("variant", "danger")
            del_btn.setProperty("compact", True)
            del_btn.clicked.connect(lambda _checked=False, rec=rec: self._on_delete(rec))
            op_layout.addWidget(del_btn)
            self.table.setCellWidget(r, 6, op)

        if not rows:
            self.hint_label.setText("暂无符合条件的练习记录。")
        else:
            total = len(rows)
            completed = sum(1 for rec in rows if rec.status == "completed")
            self.hint_label.setText(f"共 {total} 条记录（已完成 {completed} 条）。")

    def _on_resume(self, record: PracticeRecord):
        reply = QMessageBox.question(
            self, "恢复进度",
            f"确定恢复这条练习进度吗？\n\n题库：{record.bank_name or ''}\n"
            f"开始时间：{(record.started_at or '').replace('T', ' ')}\n"
            f"进度：{record.answered}/{record.total}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.resume_callback(record)
        self.accept()

    def _on_delete(self, record: PracticeRecord):
        reply = QMessageBox.question(
            self, "删除记录",
            f"确定删除这条练习记录吗？\n\n题库：{record.bank_name or ''}\n"
            f"开始时间：{(record.started_at or '').replace('T', ' ')}\n\n删除后不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            self.progress.delete(record)
        except Exception as exc:
            QMessageBox.warning(self, "失败", f"删除失败：{exc}")
            return
        self._reload()

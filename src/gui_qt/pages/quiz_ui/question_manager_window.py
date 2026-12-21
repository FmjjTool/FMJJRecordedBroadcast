"""题目管理二级页面

统一的题目增删改管理页：
- 表格列出全部题目（编号 / 题型 / 内容 / 答案 / 已做 / 正确率）
- 双击行 = 编辑该题；工具栏可新增 / 编辑 / 删除
- 搜索 + 题型筛选
- **所有修改实时回写 json**（QuestionBank.save_to_file）
- **回写 xlsx / csv 源文件**：需用户显式确认 + 自动备份（整表覆写，会丢样式）
"""
import os
import logging
from datetime import datetime

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QTableWidget,
                             QTableWidgetItem, QPushButton, QLabel, QLineEdit,
                             QComboBox, QMessageBox, QHeaderView, QAbstractItemView,
                             QCheckBox, QSpinBox, QGridLayout, QGroupBox)
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut

from gui_qt.auto_hide_label import AutoHideLabel
from toolbox.quiz.models import Question, QuestionType
from .question_editor_dialog import QuestionEditorDialog
from toolbox import quiz
from .style import apply_style

logger = logging.getLogger("quiz.question_manager")

TYPE_LABEL = {
    QuestionType.SINGLE_CHOICE: "单选",
    QuestionType.MULTIPLE_CHOICE: "多选",
    QuestionType.TRUE_FALSE: "判断",
    QuestionType.FILL_BLANK: "填空",
}

COLUMNS = ["编号", "题型", "题目内容", "答案", "分值", "已做", "正确率"]

# 批量设分值对话框里的题型顺序
BATCH_TYPES = [
    (QuestionType.SINGLE_CHOICE, "单选题"),
    (QuestionType.MULTIPLE_CHOICE, "多选题"),
    (QuestionType.TRUE_FALSE, "判断题"),
    (QuestionType.FILL_BLANK, "填空题"),
]


class BatchScoreDialog(QDialog):
    """按题型批量设置分值。

    每种题型一行：勾选框（是否修改该题型）+ 分值输入。
    分值 0 表示恢复「自动平分」。只有勾选的题型会被写入。
    """

    def __init__(self, parent=None, counts=None):
        super().__init__(parent)
        apply_style(self)
        self.counts = counts or {}
        self.setWindowTitle("按题型批量设置分值")
        self.setModal(True)
        self.resize(420, 260)
        self._rows = {}
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)

        tip = QLabel("勾选题型并填写分值；0 表示恢复「自动平分剩余分数」。")
        tip.setWordWrap(True)
        tip.setProperty("role", "muted")
        layout.addWidget(tip)

        group = QGroupBox("题型分值")
        grid = QGridLayout(group)
        for r, (qtype, label) in enumerate(BATCH_TYPES):
            n = self.counts.get(qtype, 0)
            cb = QCheckBox(f"{label}（{n} 题）")
            cb.setEnabled(n > 0)
            spin = QSpinBox()
            spin.setRange(0, 99999)
            spin.setValue(0)
            spin.setSpecialValueText("自动（平分）")
            spin.setEnabled(False)
            cb.stateChanged.connect(
                lambda state, s=spin: s.setEnabled(bool(state)))
            grid.addWidget(cb, r, 0)
            grid.addWidget(spin, r, 1)
            self._rows[qtype] = (cb, spin)
        layout.addWidget(group)

        btns = QHBoxLayout()
        btns.addStretch()
        self.ok_btn = QPushButton("应用")
        self.cancel_btn = QPushButton("取消")
        self.ok_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn.setProperty("variant", "primary")
        btns.addWidget(self.ok_btn)
        btns.addWidget(self.cancel_btn)
        layout.addLayout(btns)

    def get_result(self):
        """返回 {QuestionType: score}，只含勾选的题型。"""
        out = {}
        for qtype, (cb, spin) in self._rows.items():
            if cb.isChecked():
                out[qtype] = int(spin.value())
        return out


class QuestionManagerWindow(QDialog):
    """非模态的题目管理二级页面。parent 需持有引用防止被 GC。"""

    def __init__(self, parent=None, bank=None, on_changed=None):
        super().__init__(parent)
        apply_style(self)
        self.bank = bank
        self.on_changed = on_changed or (lambda: None)
        self.setWindowTitle(f"题目管理 - {bank.name if bank else ''}")
        self.resize(900, 620)
        self.setWindowModality(Qt.NonModal)
        self.init_ui()
        self.refresh_table()

    # ---------------- UI ----------------

    def init_ui(self):
        layout = QVBoxLayout(self)

        # 顶部：搜索 + 题型筛选
        filter_bar = QHBoxLayout()
        filter_bar.addWidget(QLabel("搜索:"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("题目内容 / 答案 / 标签")
        self.search_edit.textChanged.connect(self.refresh_table)
        filter_bar.addWidget(self.search_edit, stretch=1)

        filter_bar.addWidget(QLabel("题型:"))
        self.type_combo = QComboBox()
        self.type_combo.addItem("全部")
        for label in TYPE_LABEL.values():
            self.type_combo.addItem(label)
        self.type_combo.currentIndexChanged.connect(self.refresh_table)
        filter_bar.addWidget(self.type_combo)
        layout.addLayout(filter_bar)

        # 表格
        self.table = QTableWidget()
        self.table.setColumnCount(len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 60)
        self.table.setColumnWidth(1, 60)
        self.table.setColumnWidth(3, 90)
        self.table.setColumnWidth(4, 70)
        self.table.setColumnWidth(5, 60)
        self.table.setColumnWidth(6, 70)
        self.table.doubleClicked.connect(self.edit_question)
        layout.addWidget(self.table, stretch=1)

        # 工具栏
        bar = QHBoxLayout()
        self.add_btn = QPushButton("新增 (Ins)")
        self.edit_btn = QPushButton("编辑 (Enter)")
        self.delete_btn = QPushButton("删除 (Del)")
        self.batch_score_btn = QPushButton("按题型设分值")
        self.write_back_btn = QPushButton("回写源文件")
        self.close_btn = QPushButton("关闭")

        self.add_btn.clicked.connect(self.add_question)
        self.edit_btn.clicked.connect(self.edit_question)
        self.delete_btn.clicked.connect(self.delete_question)
        self.batch_score_btn.clicked.connect(self.batch_set_score)
        self.write_back_btn.clicked.connect(self.write_back_source)
        self.close_btn.clicked.connect(self.close)

        self.delete_btn.setProperty("variant", "danger")
        self.batch_score_btn.setToolTip("按题型统一设置分值（0 = 恢复自动平分）")

        bar.addWidget(self.add_btn)
        bar.addWidget(self.edit_btn)
        bar.addWidget(self.delete_btn)
        bar.addWidget(self.batch_score_btn)
        bar.addStretch()
        bar.addWidget(self.write_back_btn)
        bar.addWidget(self.close_btn)
        layout.addLayout(bar)

        # 快捷键（用字符串构造，QKeySequence.Insert 在部分 PySide6 版本不存在）
        QShortcut(QKeySequence("Ins"), self, activated=self.add_question)
        QShortcut(QKeySequence("Return"), self, activated=self.edit_question)
        QShortcut(QKeySequence("Enter"), self, activated=self.edit_question)
        QShortcut(QKeySequence("Del"), self, activated=self.delete_question)

        # 状态栏
        self.status_label = AutoHideLabel()
        self.status_label.setProperty("role", "muted")
        layout.addWidget(self.status_label)

        self._sync_write_back_btn()

    # ---------------- 数据 ----------------

    def _filtered_questions(self):
        if not self.bank:
            return []
        keyword = self.search_edit.text().strip().lower()
        type_label = self.type_combo.currentText()
        result = []
        for q in self.bank.questions:
            if type_label != "全部" and TYPE_LABEL.get(q.question_type) != type_label:
                continue
            if keyword:
                hay = " ".join([
                    q.content or "",
                    q.answer or "",
                    " ".join(q.options or []),
                    " ".join(q.tags or []),
                ]).lower()
                if keyword not in hay:
                    continue
            result.append(q)
        return result

    def refresh_table(self):
        """重建表格（保持当前选中行的题目 id）"""
        if not self.bank:
            return
        keep_id = self.current_question_id()

        rows = self._filtered_questions()
        self.table.setRowCount(len(rows))
        for r, q in enumerate(rows):
            acc = q.get_accuracy()
            q_score = int(getattr(q, 'score', 0) or 0)
            values = [
                str(q.id),
                TYPE_LABEL.get(q.question_type, str(q.question_type)),
                (q.content or "").replace("\n", " "),
                q.answer or "",
                str(q_score) if q_score > 0 else "自动",
                str(q.attempt_count),
                f"{acc:.0f}%" if q.attempt_count else "-",
            ]
            for c, v in enumerate(values):
                item = QTableWidgetItem(v)
                item.setData(Qt.UserRole, q.id)
                if c in (0, 1, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(r, c, item)

        # 恢复选中
        if keep_id is not None:
            for r, q in enumerate(rows):
                if q.id == keep_id:
                    self.table.selectRow(r)
                    break
        self._update_status(len(rows))

    def _update_status(self, shown=None):
        total = len(self.bank.questions) if self.bank else 0
        src = getattr(self.bank, 'source_file', None)
        src_name = os.path.basename(src) if src else "（无记录）"
        txt = f"共 {total} 题"
        if shown is not None and shown != total:
            txt += f"，筛出 {shown} 题"
        txt += f"　|　源文件: {src_name}"
        self.status_label.setText(txt)

    def current_question_id(self):
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def _next_id(self):
        ids = [q.id for q in self.bank.questions]
        return max(self.bank.next_id, max(ids, default=0) + 1)

    def _persist(self, action=""):
        """实时保存到本机题库"""
        if self.bank is None:
            return
        try:
            quiz.save_bank(self.bank)
            ts = datetime.now().strftime("%H:%M:%S")
            self.status_label.setText(f"{action}已保存 {ts}")
            logger.info("%s -> 已保存到题库: %s", action or "变更", self.bank.key)
        except Exception as e:
            logger.exception("保存到题库失败")
            quiz.reload_bank(self.bank)
            self.refresh_table()
            QMessageBox.critical(self, "错误", f"保存失败：{e}")
            return
        self._update_status(len(self._filtered_questions()))
        try:
            self.on_changed()
        except Exception:
            logger.exception("on_changed 回调失败")

    def _sync_write_back_btn(self):
        src = getattr(self.bank, 'source_file', None)
        has_src = quiz.source_available(self.bank)
        self.write_back_btn.setEnabled(has_src)
        tip = "把当前题目整表覆写回导入时的源文件（会先备份）"
        if has_src:
            tip += f"\n{src}"
        else:
            tip += "\n（该题库未记录可用的导入源文件）"
        self.write_back_btn.setToolTip(tip)

    # ---------------- 增删改 ----------------

    def add_question(self):
        if not self.bank:
            return
        dlg = QuestionEditorDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        data = dlg.get_question_data()
        if not data:
            return
        q = Question(
            id=self._next_id(),
            question_type=data['question_type'],
            content=data['content'],
            options=data['options'],
            answer=data['answer'],
            explanation=data['explanation'],
            tags=data['tags'],
            match_mode=data.get('match_mode', 'exact'),
            fuzzy_threshold=float(data.get('fuzzy_threshold', 0.8)),
            score=int(data.get('score', 0) or 0),
        )
        self.bank.add_question(q)
        self.refresh_table()
        self.table.selectRow(len(self._filtered_questions()) - 1)
        self._persist("新增题目")

    def edit_question(self):
        if not self.bank:
            return
        qid = self.current_question_id()
        if qid is None:
            QMessageBox.information(self, "提示", "请先选中要编辑的题目")
            return
        q = self.bank.get_question_by_id(qid)
        if not q:
            return
        dlg = QuestionEditorDialog(self, q)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        data = dlg.get_question_data()
        if not data:
            return
        q.question_type = data['question_type']
        q.content = data['content']
        q.options = data['options']
        q.answer = data['answer']
        q.explanation = data['explanation']
        q.tags = data['tags']
        q.match_mode = data.get('match_mode', 'exact')
        q.fuzzy_threshold = float(data.get('fuzzy_threshold', 0.8))
        q.score = int(data.get('score', 0) or 0)
        self.refresh_table()
        self._persist("编辑题目")

    def batch_set_score(self):
        """按题型批量设置分值（写入各题 score，0 = 恢复自动平分）。"""
        if not self.bank or not self.bank.questions:
            QMessageBox.information(self, "提示", "当前题库没有题目")
            return
        counts = {}
        for q in self.bank.questions:
            counts[q.question_type] = counts.get(q.question_type, 0) + 1

        dlg = BatchScoreDialog(self, counts)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        mapping = dlg.get_result()
        if not mapping:
            QMessageBox.information(self, "提示", "未勾选任何题型，没有改动。")
            return

        changed = 0
        for q in self.bank.questions:
            if q.question_type in mapping:
                new_score = int(mapping[q.question_type])
                if int(getattr(q, 'score', 0) or 0) != new_score:
                    q.score = new_score
                    changed += 1
        self.refresh_table()
        if changed:
            self._persist(f"批量设分值（{changed} 题）")
        else:
            QMessageBox.information(self, "提示", "分值与原来相同，未做改动。")

    def delete_question(self):
        if not self.bank:
            return
        qid = self.current_question_id()
        if qid is None:
            QMessageBox.information(self, "提示", "请先选中要删除的题目")
            return
        q = self.bank.get_question_by_id(qid)
        if not q:
            return
        preview = (q.content or "").replace("\n", " ")[:60]
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除第 {qid} 题吗？\n\n{preview}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.bank.remove_question(qid)
        self.refresh_table()
        self._persist("删除题目")

    # ---------------- 回写源文件 ----------------

    def write_back_source(self):
        if not self.bank:
            return
        src = getattr(self.bank, 'source_file', None)
        if not src:
            QMessageBox.information(self, "提示", "该题库没有记录导入来源，无法回写源文件。")
            return
        ext = os.path.splitext(src)[1].lower()
        warn = ""
        if ext in ('.xlsx', '.xlsm'):
            warn = ("xlsx 只能整表覆写，原文件的单元格样式、合并单元格、公式、"
                    "批注等都会丢失。\n")
        reply = QMessageBox.question(
            self, "回写源文件",
            f"把当前 {len(self.bank.questions)} 题覆写回：\n{src}\n\n"
            f"{warn}原文件会自动备份为 <原名>.bak。确认继续？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        ok, msg = quiz.write_back(self.bank)
        if ok:
            QMessageBox.information(self, "成功", msg)
            self._update_status(len(self._filtered_questions()))
        else:
            QMessageBox.critical(self, "失败", msg)

    # ---------------- 生命周期 ----------------

    def closeEvent(self, event):
        logger.info("题目管理页关闭")
        super().closeEvent(event)

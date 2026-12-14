"""直播总结转发：实时选场次、预览单列差异、确认与读回。"""

from __future__ import annotations

import logging
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout,
)
from shiboken6 import isValid

from gui_qt.common import run_bg
from toolbox.livestream_summary import tcdoc

log = logging.getLogger(__name__)
_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")


class SummaryTcdocDialog(QDialog):
    def __init__(self, app, text: str, source_name: str = "", parent=None):
        super().__init__(parent)
        self.app = app
        self._text = text
        self._source_name = source_name
        self._preview = None
        self._busy = False
        self._writing = False
        self._backgrounded = False
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("转发直播摘要")
        self.setWindowModality(Qt.NonModal)
        self.resize(900, 640)
        self.setMinimumSize(420, 300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        target = QLabel("封茗囧菌数据汇总库 / 直播记录 / AI 摘要")
        target.setWordWrap(True)
        layout.addWidget(target)
        search = QHBoxLayout()
        search.setSpacing(8)
        search.addWidget(QLabel("查找场次"))
        self.query_edit = QLineEdit()
        self.query_edit.setMaxLength(200)
        self.query_edit.setPlaceholderText("日期、直播标题、账户或平台")
        self.query_edit.returnPressed.connect(self._refresh)
        search.addWidget(self.query_edit, 1)
        self.refresh_btn = QPushButton("读取场次")
        self.refresh_btn.setProperty("variant", "secondary")
        self.refresh_btn.clicked.connect(self._refresh)
        search.addWidget(self.refresh_btn)
        layout.addLayout(search)
        selection = QHBoxLayout()
        selection.setSpacing(8)
        selection.addWidget(QLabel("直播记录"))
        self.record_combo = QComboBox()
        self.record_combo.setEditable(True)
        self.record_combo.setInsertPolicy(QComboBox.NoInsert)
        self.record_combo.setMinimumContentsLength(12)
        self.record_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.record_combo.setFocusPolicy(Qt.StrongFocus)
        self.record_combo.setPlaceholderText("选择要写入的直播记录，或输入日期后回车匹配")
        self.record_combo.setToolTip("从下拉选择一场；也可输入日期或完整标题后按回车匹配")
        self.record_combo.completer().setFilterMode(Qt.MatchContains)
        self.record_combo.currentIndexChanged.connect(self._selection_changed)
        self.record_combo.editTextChanged.connect(self._selection_changed)
        self.record_combo.lineEdit().returnPressed.connect(self._match_typed)
        selection.addWidget(self.record_combo, 1)
        layout.addLayout(selection)
        columns = QHBoxLayout()
        columns.setSpacing(12)
        self.old_view = QPlainTextEdit()
        self.new_view = QPlainTextEdit()
        self.new_view.setPlainText(text)
        for title, widget in (("云端原摘要", self.old_view),
                              ("本次总结", self.new_view)):
            column = QVBoxLayout()
            column.setSpacing(8)
            column.addWidget(QLabel(title))
            widget.setReadOnly(True)
            column.addWidget(widget, 1)
            columns.addLayout(column, 1)
        layout.addLayout(columns, 1)
        self.status_label = QLabel("读取云端记录后，选择一场并核对摘要")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        buttons = QDialogButtonBox()
        self.close_btn = buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        self.close_btn.setProperty("variant", "secondary")
        self.close_btn.setToolTip("任务进行中关闭窗口会转入后台，完成后显示回执")
        self.close_btn.clicked.connect(self.reject)
        self.close_btn.setAutoDefault(False)
        self.apply_btn = buttons.addButton("确认写入…", QDialogButtonBox.ApplyRole)
        self.apply_btn.setProperty("variant", "primary")
        self.apply_btn.setAutoDefault(False)
        self.apply_btn.setToolTip("先在「直播记录」下拉中选择一场，再确认写入")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply)
        layout.addWidget(buttons)
        self._refresh()

    def _selected(self):
        row = self.record_combo.currentData()
        text = self.record_combo.currentText()
        if isinstance(row, dict) and text == row.get("label", ""):
            return row
        # 输入或补全后 currentIndex 可能仍是 -1：按完整标签文本精确回查。
        rows = (self._preview or {}).get("rows") or []
        return next((item for item in rows
                     if isinstance(item, dict) and item.get("label") == text), None)

    @staticmethod
    def _auto_pick(result) -> int:
        """默认选中项：来源日期当天最新一场；没有当天匹配时取最近一场。"""
        rows = result.get("rows") or []
        preferred = str(result.get("preferred_date") or "")
        if preferred:
            for index, row in enumerate(rows):
                if str((row or {}).get("date") or "")[:10] == preferred:
                    return index
        return 0

    def _match_typed(self):
        """回车匹配：完整标签直接选中；日期唯一或同日多场时选中最新一场，可改选。"""
        if self._busy or not self._preview:
            return
        text = self.record_combo.currentText().strip()
        if not text:
            return
        rows = self._preview.get("rows") or []
        index = self.record_combo.findText(text)
        if index >= 0:
            self.record_combo.setCurrentIndex(index)
            self.status_label.setText("已选中该场；核对原摘要与本次总结后确认写入")
            return
        match = _DATE_RE.search(text)
        if match is None:
            self._restore_selection_text()
            self.status_label.setText(
                "没有与该文字完全一致的场次；请从「直播记录」下拉中选择一场")
            log.info("摘要转发：回车文字未匹配任何标签")
            return
        day = (f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-"
               f"{int(match.group(3)):02d}")
        hits = [i for i, item in enumerate(rows)
                if str((item or {}).get("date") or "")[:10] == day]
        if len(hits) == 1:
            self.record_combo.setCurrentIndex(hits[0])
            self.status_label.setText(f"已匹配 {day} 这一场；核对原摘要后确认写入")
            log.info("摘要转发：按日期 %s 匹配到 1 场并选中", day)
        elif hits:
            self.record_combo.setCurrentIndex(hits[0])
            self.status_label.setText(
                f"{day} 有 {len(hits)} 场，已选中最新一场；可从下拉改选")
            log.info("摘要转发：按日期 %s 匹配到 %d 场，已选中最新一场", day, len(hits))
        else:
            self._restore_selection_text()
            self.status_label.setText(f"没有 {day} 的直播记录，请调整查找条件后重新读取")
            log.info("摘要转发：按日期 %s 未匹配到记录", day)

    def _restore_selection_text(self):
        """输入未匹配时把下拉文本恢复成已选中场次，避免看起来像丢了选择。"""
        row = self.record_combo.currentData()
        if isinstance(row, dict) and row.get("label"):
            self.record_combo.setEditText(str(row["label"]))

    def _selection_changed(self, *_args):
        row = self._selected()
        self.old_view.setPlainText(str(row.get("old_value") or "") if row else "")
        self.record_combo.setToolTip(str(row.get("label") or "") if row else "")
        # 有预览即可点：未选行时由 _apply 明确提示，避免点灰按钮毫无反馈。
        self.apply_btn.setEnabled(bool(self._preview and not self._busy))

    def _set_busy(self, value: bool):
        self._busy = value
        self.close_btn.setToolTip(
            "写入已提交；关闭会转入后台，完成后显示回执"
            if value and self._writing else "关闭并取消本次预览")
        self.refresh_btn.setEnabled(not value)
        self.query_edit.setEnabled(not value)
        self.record_combo.setEnabled(not value)
        self.progress.setRange(0, 0 if value else 100)
        self.progress.setVisible(value)
        self._selection_changed()

    def _refresh(self):
        if self._busy:
            return
        self._preview = None
        self._writing = False
        self.record_combo.clear()
        self.old_view.clear()
        self._set_busy(True)
        self.status_label.setText("正在读取直播记录与原摘要…")
        query = self.query_edit.text().strip()

        def done(result, error):
            if not isValid(self):
                return
            self._set_busy(False)
            self._show_receipt()
            if error:
                log.warning("摘要转发：读取直播记录失败 error=%s", error)
                self.status_label.setText(f"读取直播记录失败：{error}。可重新读取场次")
                return
            self._preview = result
            self.record_combo.blockSignals(True)
            for row in result.get("rows", []):
                self.record_combo.addItem(row["label"], row)
            self.record_combo.setCurrentIndex(-1)
            self.record_combo.setEditText("")
            self.record_combo.blockSignals(False)
            count = len(result.get("rows") or [])
            log.info("摘要转发：读取 %d 场候选", count)
            if not count:
                message = "没有匹配的直播记录，请调整查找条件后重新读取"
            else:
                index = self._auto_pick(result)
                self.record_combo.setCurrentIndex(index)
                row = (result.get("rows") or [])[index]
                preferred = str(result.get("preferred_date") or "")
                same_day = bool(preferred) and str(row.get("date") or "")[:10] == preferred
                message = (
                    f"已读取 {count} 场，自动选中{'当天' if same_day else '最近'}这一场；"
                    "核对原摘要后可改选，再点「确认写入…」")
                log.info("摘要转发：自动选中 record_id=%s 同日匹配=%s",
                         row.get("record_id"), same_day)
            self.status_label.setText(message)
            self._selection_changed()

        run_bg(lambda: tcdoc.prepare(self._text, self._source_name, query), done, owner=self.parent())

    def _apply(self):
        if self._busy:
            return
        row = self._selected()
        if not self._preview:
            self.status_label.setText("请先点「读取场次」读取云端记录，再选择一场写入")
            log.info("摘要转发：没有可用预览，已提示重新读取")
            return
        if not row:
            self.status_label.setText("请先在「直播记录」下拉中选择一场，再点「确认写入…」")
            self.record_combo.setFocus()
            log.info("摘要转发：未选择直播记录，已提示选行")
            return
        question = QMessageBox(self)
        question.setWindowTitle("写入直播摘要")
        question.setIcon(QMessageBox.Question)
        question.setText("将本次总结写入所选直播记录的 AI 摘要？")
        question.setInformativeText(
            row["label"] + "\n\n将替换该场原摘要，只修改 AI 摘要一列。")
        cancel = question.addButton("取消", QMessageBox.RejectRole)
        submit = question.addButton("写入摘要", QMessageBox.AcceptRole)
        question.setDefaultButton(cancel)
        question.setEscapeButton(cancel)
        confirmed = {"ok": False}
        # 不比较 clickedButton() 的对象身份：真实窗口里按钮包装对象可能不同，
        # 一旦判不相等就会静默返回，表现正是"点了写入毫无反应"。
        submit.clicked.connect(lambda: confirmed.__setitem__("ok", True))
        question.exec()
        if not confirmed["ok"]:
            log.info("摘要转发：确认框未确认（取消 / 关闭），放弃本次写入")
            self.status_label.setText("已取消写入；需要写入时再点「确认写入…」")
            return
        preview_id = self._preview["preview_id"]
        record_id = row["record_id"]
        self._preview = None
        self._writing = True
        self._set_busy(True)
        self.status_label.setText("正在写入 AI 摘要并读回核对…")
        log.info("摘要转发：已确认写入 record_id=%s", record_id)

        def done(result, error):
            if not isValid(self):
                return
            self._set_busy(False)
            self._show_receipt()
            if error:
                log.warning("摘要转发：写入失败 record_id=%s error=%s", record_id, error)
                self.status_label.setText(f"写入直播摘要未完成：{error}")
                self.app.toast(f"写入直播摘要未完成：{error}", "error")
                return
            verified = bool(result.get("verified"))
            log.info("摘要转发：写入结果 record_id=%s verified=%s updated=%s",
                     record_id, verified, result.get("updated"))
            self.status_label.setText(str(result.get("summary") or "已完成读回核对"))
            if verified:
                self.old_view.setPlainText(self._text)
                self.app.toast("直播记录 AI 摘要已写入并读回一致", "success")
            elif result.get("unknown_record_outcome"):
                self.app.toast("写入结果未确认，请到腾讯文档核对该行", "warning")

        run_bg(lambda: tcdoc.apply(preview_id, record_id, confirmed=True), done, owner=self.parent())

    def _show_receipt(self):
        if self._backgrounded:
            self._backgrounded = False
            self.show()
            self.raise_()

    def _hide_pending(self):
        self._backgrounded = True
        self.hide()

    def reject(self):
        self._hide_pending() if self._busy and self._writing else super().reject()

    def closeEvent(self, event):
        if self._busy and self._writing:
            event.ignore()
            self._hide_pending()
        else:
            super().closeEvent(event)

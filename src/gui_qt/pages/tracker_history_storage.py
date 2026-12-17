"""History-storage status and migration dialog shared by both tracker pages.

The dialog only presents the read-only report returned by the L3 service and
runs the explicit confirmed migration. It never touches workbooks or the
database directly.
"""
from __future__ import annotations


from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout,
)

from gui_qt.common import run_bg


def _report_text(status):
    effective = {'db': '数据库', 'xlsx': '旧版 XLSX', 'auto': '自动'}.get(
        status.get('effective'), str(status.get('effective') or '未知'))
    lines = [f"当前历史存储：{effective}",
             f"数据库：{'已存在' if status.get('db_exists') else '尚未创建'}"]
    legacy = status.get('legacy') or []
    if legacy:
        lines.append(f"旧版工作簿：{len(legacy)} 个账号，"
                     f"{status.get('total_records', 0)} 条指标记录、"
                     f"{status.get('total_live', 0)} 条直播记录")
        lines.append("")
        for item in legacy[:50]:
            lines.append(f"  {item['file']}：{item['records']} 条指标，{item['live']} 条直播")
        if len(legacy) > 50:
            lines.append(f"  …其余 {len(legacy) - 50} 个文件")
    else:
        lines.append("旧版工作簿：未发现")
    errors = status.get('errors') or []
    if errors:
        lines.append("")
        lines.append("无法读取的旧文件（迁移会停止）：")
        for item in errors[:10]:
            lines.append(f"  {item['file']}：{item['error']}")
    lines.append("")
    lines.append("迁移会先在数据目录的「迁移快照」中保存原文件和清单，"
                 "旧 XLSX 保持原样；迁移后新采集写入数据库。")
    return "\n".join(lines)


class HistoryStorageDialog(QDialog):
    def __init__(self, parent, status_loader, migrate_callable, on_done=None):
        super().__init__(parent)
        self.status_loader = status_loader
        self.migrate_callable = migrate_callable
        self.on_done = on_done
        self.status = None
        self._busy = False
        self.setWindowTitle("历史存储")
        self.resize(720, 520)
        self.setMinimumSize(420, 300)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 12, 10, 10)
        layout.setSpacing(8)
        self.summary = QLabel("正在读取历史存储状态…")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setPlainText("")
        layout.addWidget(self.report, 1)
        self.buttons = QDialogButtonBox()
        self.refresh_btn = self.buttons.addButton("刷新报告", QDialogButtonBox.ResetRole)
        self.migrate_btn = self.buttons.addButton("迁移到数据库", QDialogButtonBox.ActionRole)
        self.migrate_btn.setProperty("variant", "primary")
        self.close_btn = self.buttons.addButton("关闭", QDialogButtonBox.RejectRole)
        layout.addWidget(self.buttons)
        self.refresh_btn.clicked.connect(self.load_status)
        self.migrate_btn.clicked.connect(self._migrate)
        self.close_btn.clicked.connect(self.reject)
        self.load_status()

    def _set_busy(self, busy, text=""):
        self._busy = busy
        self.refresh_btn.setEnabled(not busy)
        self.migrate_btn.setEnabled(not busy and bool(
            self.status and self.status.get('legacy') and not self.status.get('errors')))
        if text:
            self.summary.setText(text)

    def load_status(self):
        if self._busy:
            return
        self._set_busy(True, "正在读取历史存储状态…")
        run_bg(self.status_loader, self._status_done, owner=self)

    def _status_done(self, status, error):
        self._busy = False
        if error:
            self.status = None
            self.summary.setText(f"读取失败：{error}")
            self.report.setPlainText("")
            self._set_busy(False)
            return
        self.status = status or {}
        self.summary.setText("确认迁移范围和影响后再执行。")
        self.report.setPlainText(_report_text(self.status))
        self._set_busy(False)

    def _migrate(self):
        if self._busy or not self.status:
            return
        if self.status.get('errors'):
            QMessageBox.warning(self, "无法迁移", "存在无法读取的旧历史文件，请先核对后再试。")
            return
        if not self.status.get('legacy'):
            QMessageBox.information(self, "无需迁移", "没有发现需要迁移的旧版工作簿。")
            return
        confirm = QMessageBox(self)
        confirm.setWindowTitle("迁移历史")
        confirm.setText("将旧版历史迁移到数据库？")
        confirm.setInformativeText(
            "迁移前会在数据目录的「迁移快照」中保存原文件、归一化数据和校验清单。"
            "旧 XLSX 保持原样，可用于回退；迁移后新采集写入数据库。")
        cancel_btn = confirm.addButton("取消", QMessageBox.RejectRole)
        start_btn = confirm.addButton("开始迁移", QMessageBox.AcceptRole)
        confirm.setDefaultButton(cancel_btn)
        confirm.setEscapeButton(cancel_btn)
        confirm.exec()
        if confirm.clickedButton() is not start_btn:
            return
        self._set_busy(True, "正在迁移历史，请稍候…")
        run_bg(self.migrate_callable, self._migrate_done, owner=self)

    def _migrate_done(self, result, error):
        self._busy = False
        if error:
            self.summary.setText(f"迁移失败：{error}")
            self._set_busy(False)
            return
        if (result or {}).get('status') == 'empty':
            self.summary.setText("没有发现需要迁移的旧版工作簿。")
        else:
            self.summary.setText(
                f"迁移完成：{result.get('accounts', 0)} 个账号，"
                f"{result.get('records', 0)} 条指标，{result.get('live', 0)} 条直播。")
            if self.on_done:
                try:
                    self.on_done()
                except Exception:
                    pass
        self.load_status()


def open_history_storage_dialog(parent, status_loader, migrate_callable, on_done=None):
    dialog = HistoryStorageDialog(parent, status_loader, migrate_callable, on_done)
    dialog.exec()
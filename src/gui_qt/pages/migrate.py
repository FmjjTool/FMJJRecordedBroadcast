"""文件迁移页（PySide6 版）：录播工作流最后一步。

对应原版 gui/toolbox_pages.py MigratePage：
- 源目录 = 全局工作目录；目标目录选择后持久化
- 剪切 / 复制两种模式（单选）
- 扫描待迁移：日期文件夹（YYYYMMDD）勾选列表（全选/反选/清除，默认勾选当天）
- 开始迁移：确认后后台执行；目标已存在同名文件夹 → 文件级合并，同名文件记录重复
- 轻量只读比对：后台逐对限时 20 秒，大文件最多抽样读取每端 2 MiB
- 重复项报告保留原有处理方式，比对结果不触发自动覆盖或删除
"""

import os
import shutil
import threading
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QListWidget, QListWidgetItem, QMessageBox, QProgressBar, QPushButton,
    QRadioButton, QScrollArea, QTextEdit,
    QVBoxLayout, QWidget,
)

from toolbox.config_manager import load_convert_config, save_convert_config
from toolbox.date_folders import date_folder_value, today_str
from toolbox.migrate_compare import compare_files
from toolbox.migrate_inspection import scan_folders, compare_folders

from gui_qt.common import post_to_main, run_bg, start_page_thread
from gui_qt.pages.base import BasePage


def _format_folder_date(name: str) -> str:
    """YYYYMMDD → '2026-09-01 (今天)' / '(昨天)' / '(N天前)' / 原始回退。"""
    value = date_folder_value(name)
    if not value:
        return name
    try:
        d = datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return name
    today = datetime.now().date()
    delta = (today - d).days
    label = f"{d.year}-{d.month:02d}-{d.day:02d}"
    if delta == 0:
        return f"{label} (今天)"
    if delta == 1:
        return f"{label} (昨天)"
    if 0 < delta < 7:
        return f"{label} ({delta}天前)"
    if delta < 0:
        return f"{label} ({abs(delta)}天后)"
    return label


def _format_size(n: int) -> str:
    """字节 → 人类可读（B / KB / MB / GB）。"""
    if n < 1024:
        return f"{n} B"
    units = ["KB", "MB", "GB", "TB"]
    f = n / 1024.0
    for u in units:
        if f < 1024:
            return f"{f:.1f} {u}"
        f /= 1024.0
    return f"{f:.1f} TB"


_COMPARISON_LABELS = {
    "size_different": "大小不同",
    "sample_different": "内容不同",
    "sample_equal": "抽样一致（未全量校验）",
    "equal": "全文一致",
    "timeout": "比对超时（未确认）",
    "unavailable": "无法比对（未确认）",
    "cancelled": "已取消（未确认）",
}


def _comparison_text(result):
    return _COMPARISON_LABELS.get((result or {}).get("status"), "未比对")


class MigratePage(BasePage):
    SESSION_FIELDS = ("pending", "duplicates", "target_dir", "checked_names")

    def prepare_session_state(self):
        self.checked_names = self._checked_folders()

    def restore_session_data(self):
        if self.pending:
            self._scan(restore_checks=set(self.checked_names))

    def __init__(self, app):
        super().__init__(app)
        self.pending = []       # 待迁移的日期文件夹名列表
        self.duplicates = []    # 重复项：[{name, src, dst}]
        self.comparisons = []
        self.checked_names = []
        self._busy = False
        self._job_cancel = threading.Event()
        self._job_serial = 0
        self._stopping = False
        self._comparison_window = None
        self._duplicate_window = None
        self._duplicate_pending = False
        self._report_pending = False
        self._latest_progress = None
        self._progress_lock = threading.Lock()
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(100)
        self._progress_timer.timeout.connect(self._flush_progress)
        self._dup_rows = {}     # 报告窗口行引用 id(item) -> row
        cfg = load_convert_config()
        self.target_dir = cfg.get("migrate_target_dir", "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(5)

        # 上半部分统一包一个白底圆角边框容器，与下方勾选列表视觉一致
        # （原代码散开放置，在某些主题下与下方白色列表对比断裂）
        top_frame = QFrame()
        top_frame.setObjectName("migrateTop")
        top_frame.setStyleSheet(
            "QFrame#migrateTop { background: palette(base); "
            "border: 1px solid palette(mid); border-radius: 6px; }")
        top_v = QVBoxLayout(top_frame)
        top_v.setContentsMargins(10, 8, 10, 8)
        top_v.setSpacing(6)

        # 目标目录
        tgt_row = QHBoxLayout()
        tgt_row.addWidget(QLabel("目标:"))
        self.tgt_label = QLabel(self.target_dir or "（未设置，点击右侧选择）")
        if not self.target_dir:
            self.tgt_label.setStyleSheet("color: palette(placeholder-text);")
        tgt_row.addWidget(self.tgt_label, 1)
        choose_btn = QPushButton("选择目标")
        choose_btn.clicked.connect(self._choose_target)
        self.choose_btn = choose_btn
        tgt_row.addWidget(choose_btn)
        top_v.addLayout(tgt_row)

        # 操作模式
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("模式:"))
        self.move_radio = QRadioButton("剪切（移动）")
        self.move_radio.setChecked(True)
        mode_row.addWidget(self.move_radio)
        self.copy_radio = QRadioButton("复制（保留源）")
        mode_row.addWidget(self.copy_radio)
        mode_row.addStretch(1)
        top_v.addLayout(mode_row)

        # 控制按钮
        ctrl = QHBoxLayout()
        scan_btn = QPushButton("扫描待迁移")
        scan_btn.clicked.connect(self._scan)
        self.scan_btn = scan_btn
        ctrl.addWidget(scan_btn)
        all_btn = QPushButton("全选")
        all_btn.clicked.connect(lambda: self._set_all_checks(True))
        ctrl.addWidget(all_btn)
        invert_btn = QPushButton("反选")
        invert_btn.clicked.connect(self._invert_checks)
        ctrl.addWidget(invert_btn)
        clear_btn = QPushButton("清除")
        clear_btn.clicked.connect(lambda: self._set_all_checks(False))
        ctrl.addWidget(clear_btn)
        self._selection_buttons = (all_btn, invert_btn, clear_btn)
        ctrl.addStretch(1)
        self.checked_lbl = QLabel("")
        self.checked_lbl.setProperty("role", "muted")
        ctrl.addWidget(self.checked_lbl)
        self.compare_btn = QPushButton("比对同名文件")
        self.compare_btn.clicked.connect(self._compare_selected)
        ctrl.addWidget(self.compare_btn)
        self.result_btn = QPushButton("查看比对结果")
        self.result_btn.clicked.connect(self._show_comparison_report)
        self.result_btn.hide()
        ctrl.addWidget(self.result_btn)
        self.migrate_btn = QPushButton("开始迁移")
        self.migrate_btn.setProperty("variant", "primary")
        self.migrate_btn.clicked.connect(self._migrate)
        ctrl.addWidget(self.migrate_btn)
        top_v.addLayout(ctrl)

        progress_row = QHBoxLayout()
        self.status_lbl = QLabel("")
        self.status_lbl.setTextFormat(Qt.PlainText)
        progress_row.addWidget(self.status_lbl)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        progress_row.addWidget(self.progress_bar, 1)
        self.cancel_btn = QPushButton("取消比对")
        self.cancel_btn.clicked.connect(self._cancel_job)
        progress_row.addWidget(self.cancel_btn)
        top_v.addLayout(progress_row)
        self.progress_bar.hide()
        self.cancel_btn.hide()
        # 空闲时不保留空白状态行，任务开始或结束有状态文本时再显示。
        self.status_lbl.hide()

        layout.addWidget(top_frame)

        # 勾选列表 + 日志：白底带边框卡片（内部容器透明，避免全局灰底盖住白底）
        self.list_scroll = QListWidget()
        self.list_scroll.setUniformItemSizes(True)
        self.list_scroll.setWordWrap(False)
        self.list_scroll.itemChanged.connect(self._refresh_checked_lbl)
        layout.addWidget(self.list_scroll, 1)
        self.folder_checks = {}  # 文件夹名 -> 原生可勾选列表项
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFixedHeight(120)
        self.log_text.document().setMaximumBlockCount(1000)
        layout.addWidget(self.log_text)

    # ==================== 模式 ====================

    def _mode(self):
        return "copy" if self.copy_radio.isChecked() else "move"

    def _choose_target(self):
        path = QFileDialog.getExistingDirectory(self, "选择迁移目标目录")
        if not path:
            return
        self.target_dir = path
        cfg = load_convert_config()
        cfg["migrate_target_dir"] = path
        save_convert_config(cfg)
        self.tgt_label.setText(path)
        self.tgt_label.setStyleSheet("")
        self._insert_log(f"目标路径已保存: {path}")

    # ==================== 扫描/迁移 ====================

    def _begin_job(self, title, *, cancellable=True):
        if self._busy or self._stopping:
            return None
        self._busy = True
        self._job_serial += 1
        self._job_cancel = threading.Event()
        self._set_controls(False)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self.cancel_btn.setText("取消" + title)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setVisible(cancellable)
        self.status_lbl.setText(title + "中")
        self.status_lbl.show()
        self._progress_timer.start()
        return self._job_serial

    def _set_controls(self, enabled):
        for widget in (self.scan_btn, self.compare_btn, self.migrate_btn,
                       self.result_btn,
                       self.choose_btn, self.move_radio, self.copy_radio,
                       self.list_scroll, *self._selection_buttons):
            widget.setEnabled(enabled)

    def _end_job(self, serial, status):
        if serial != self._job_serial or self._stopping:
            return False
        self._progress_timer.stop()
        with self._progress_lock:
            self._latest_progress = None
        self._busy = False
        self._set_controls(True)
        self.progress_bar.hide()
        self.cancel_btn.hide()
        self.status_lbl.setText(status)
        self.status_lbl.setVisible(bool(status))
        if self._duplicate_pending and self.isVisible():
            self._duplicate_pending = False
            QTimer.singleShot(0, self._show_duplicate_report)
        return True

    def _cancel_job(self):
        if self._busy:
            self._job_cancel.set()
            self.cancel_btn.setEnabled(False)
            self.status_lbl.setText("取消中，保留已完成结果")

    def _receive_progress(self, serial, event):
        # A single coalesced slot keeps a large directory from flooding Qt.
        with self._progress_lock:
            if serial == self._job_serial:
                self._latest_progress = (serial, dict(event))

    def _flush_progress(self):
        with self._progress_lock:
            pending, self._latest_progress = self._latest_progress, None
        if not pending or not self._busy or self._job_cancel.is_set():
            return
        serial, event = pending
        if serial != self._job_serial:
            return
        current, total = event.get("current", 0), event.get("total", 0)
        if total:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(current)
        else:
            self.progress_bar.setRange(0, 0)
        stage = {"compare": "比对", "migrate": "迁移"}.get(event.get("stage"), "扫描")
        self.status_lbl.setText(f"{stage}中 {current}/{total}" if total else stage + "中")

    def _scan(self, _clicked=False, *, restore_checks=None):
        src = self.app.work_dir
        checks = restore_checks
        if checks is None and self.folder_checks:
            checks = set(self._checked_folders())
        serial = self._begin_job("扫描")
        if serial is None:
            return
        cancel = self._job_cancel

        def completed(rows, error):
            if serial != self._job_serial or self._stopping:
                return
            if src != self.app.work_dir:
                self._end_job(serial, "工作目录已变化，请重新扫描")
            elif error or cancel.is_set():
                self._end_job(serial, "已取消扫描" if cancel.is_set() else
                              "扫描失败：目录不可读或不受支持，请检查后重试")
            else:
                self._render_folders(rows, checks, serial)

        try:
            run_bg(lambda: scan_folders(src, cancel=cancel.is_set,
                       progress=lambda event: self._receive_progress(serial, event)),
                   completed, owner=self)
        except Exception:
            self._end_job(serial, "扫描未能开始，请重试")

    def _render_folders(self, rows, checks, serial):
        if serial != self._job_serial or self._stopping:
            return
        self.list_scroll.clear()
        self.folder_checks = {}
        self.pending = [row["name"] for row in rows]
        today = today_str()

        def append_batch(offset=0):
            if serial != self._job_serial or self._stopping:
                return
            if self._job_cancel.is_set():
                self.pending = list(self.folder_checks)
                self._end_job(serial, "已取消扫描")
                self._refresh_checked_lbl()
                return
            self.list_scroll.blockSignals(True)
            try:
                for row in rows[offset:offset + 20]:
                    name, mtime = row["name"], row["mtime"]
                    stamp = datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M") if mtime else "--"
                    item = QListWidgetItem(
                        f"{_format_folder_date(name)}   {name}   {row['count']} 项   "
                        f"{_format_size(row['total'])}   {stamp}")
                    if row.get("excluded"):
                        item.setText(item.text() + f"   未统计 {row['excluded']} 项")
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    selected = name in checks if checks is not None else name[:8] == today
                    item.setCheckState(Qt.Checked if selected else Qt.Unchecked)
                    self.list_scroll.addItem(item)
                    self.folder_checks[name] = item
            finally:
                self.list_scroll.blockSignals(False)
            self._refresh_checked_lbl()
            if offset + 20 < len(rows):
                QTimer.singleShot(0, lambda: append_batch(offset + 20))
            else:
                if not rows:
                    self._list_placeholder("未找到日期文件夹（YYYYMMDD），请检查工作目录")
                self._end_job(serial, f"扫描已完成，共 {len(rows)} 个日期文件夹")

        append_batch()

    def _list_placeholder(self, text):
        item = QListWidgetItem(text)
        item.setFlags(Qt.NoItemFlags)
        self.list_scroll.addItem(item)
        self._refresh_checked_lbl()

    def _checked_folders(self):
        return [name for name in self.pending
                if name in self.folder_checks
                and self.folder_checks[name].checkState() == Qt.Checked]

    def _set_all_checks(self, checked):
        self.list_scroll.blockSignals(True)
        for item in self.folder_checks.values():
            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self.list_scroll.blockSignals(False)
        self._refresh_checked_lbl()

    def _invert_checks(self):
        self.list_scroll.blockSignals(True)
        for item in self.folder_checks.values():
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)
        self.list_scroll.blockSignals(False)
        self._refresh_checked_lbl()

    def _refresh_checked_lbl(self, *_args):
        n = len(self._checked_folders())
        total = len(self.folder_checks)
        self.checked_lbl.setText(f"已勾选 {n}/{total}" if total else "")

    def _compare_selected(self):
        if self._busy or self._stopping:
            return
        folders = self._checked_folders()
        if not folders:
            self.app.toast("请先扫描并勾选要比对的日期文件夹", "warning")
            return
        source, target = self.app.work_dir, self.target_dir
        if not target:
            self.app.toast("请先选择目标目录", "warning")
            return
        serial = self._begin_job("比对")
        if serial is None:
            return
        cancel = self._job_cancel
        self.comparisons = []
        self.result_btn.hide()
        if self._comparison_window is not None:
            self._comparison_window.close()

        def completed(result, error):
            if serial != self._job_serial or self._stopping:
                return
            if source != self.app.work_dir or target != self.target_dir:
                self._end_job(serial, "目录已变化，请重新比对")
                return
            if error:
                self._end_job(serial, "已取消比对" if cancel.is_set() else
                              "比对失败：目录不可读或不受支持，请检查后重试")
                return
            self.comparisons = result["items"]
            self.result_btn.setVisible(bool(self.comparisons))
            cancelled = result.get("cancelled", False) or cancel.is_set()
            state = "已取消比对" if cancelled else "比对已完成"
            self._end_job(serial, f"{state}，{len(self.comparisons)} 对同名文件")
            if result.get("excluded"):
                self._insert_log(f"{result['excluded']} 项不可读或不支持，未纳入比对；请单独核对")
            self._report_pending = bool(self.comparisons)
            if self.isVisible() and self._report_pending:
                self._show_comparison_report()
            elif not self.comparisons:
                self._insert_log(state + "：未找到可比对的同路径同名文件")

        try:
            run_bg(lambda: compare_folders(source, target, folders, cancel=cancel.is_set,
                        progress=lambda event: self._receive_progress(serial, event)),
                   completed, owner=self)
        except Exception:
            self._end_job(serial, "比对未能开始，请重试")

    def _show_comparison_report(self):
        if not self.comparisons or self._stopping or self._busy:
            return
        if not self.isVisible():
            self._report_pending = True
            return
        self._report_pending = False
        if self._comparison_window is not None:
            self._comparison_window.close()
        win = QDialog(self)
        self._comparison_window = win
        win.setAttribute(Qt.WA_DeleteOnClose)
        win.setWindowTitle("同名文件比对")
        win.setMinimumSize(420, 300)
        win.resize(900, 640)
        win.setModal(False)
        layout = QVBoxLayout(win)
        summary = QLabel(f"共 {len(self.comparisons)} 对同名文件；每对最多 20 秒")
        layout.addWidget(summary)
        hint = QLabel("大文件仅作分段抽样。抽样一致不代表全文一致；比对不会删除或覆盖文件。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        listing = QListWidget()
        listing.setUniformItemSizes(True)
        layout.addWidget(listing, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(win.close)
        layout.addWidget(buttons)
        rows = tuple(self.comparisons)

        def append_batch(offset=0):
            if self._comparison_window is not win or not win.isVisible():
                return
            for row in rows[offset:offset + 20]:
                result = row["comparison"]
                sizes = ""
                if result.get("source_size") is not None and result.get("target_size") is not None:
                    sizes = (f"   源 {_format_size(result['source_size'])} / "
                             f"目标 {_format_size(result['target_size'])}")
                item = QListWidgetItem(
                    f"{row['folder']}/{row['name']}   {_comparison_text(result)}{sizes}")
                item.setToolTip(item.text())
                listing.addItem(item)
            if offset + 20 < len(rows):
                QTimer.singleShot(0, lambda: append_batch(offset + 20))

        def closed():
            if self._comparison_window is win:
                self._comparison_window = None

        win.finished.connect(closed)
        win.show()
        append_batch()

    def on_show(self):
        if self._report_pending and not self._busy:
            QTimer.singleShot(0, self._show_comparison_report)
        if self._duplicate_pending and not self._busy:
            self._duplicate_pending = False
            QTimer.singleShot(0, self._show_duplicate_report)

    def on_hide(self):
        if self._comparison_window is not None:
            self._report_pending = bool(self.comparisons)
            self._comparison_window.close()
        if self._duplicate_window is not None:
            self._duplicate_pending = bool(self.duplicates)
            self._duplicate_window.close()

    def has_active_tasks(self):
        return self._busy

    def shutdown(self):
        self._stopping = True
        self._job_cancel.set()
        self._progress_timer.stop()
        if self._comparison_window is not None:
            self._comparison_window.close()
        if self._duplicate_window is not None:
            self._duplicate_window.close()

    def _migrate(self):
        if self._busy or self._stopping:
            return
        if not self.pending:
            self.app.toast("请先扫描待迁移文件夹", "warning")
            return
        checked = self._checked_folders()
        if not checked:
            self.app.toast("请先勾选要迁移的日期文件夹（全选/反选/清除）", "warning")
            return
        if not self.target_dir or not os.path.isdir(self.target_dir):
            self.app.toast("请先选择有效的目标目录", "warning")
            return
        if self._paths_nested(self.app.work_dir, self.target_dir):
            self.app.toast("目标目录不能是源目录的父目录/子目录（会递归迁移）", "error")
            return
        mode = self._mode()
        mode_text = "复制（保留源）" if mode == "copy" else "剪切（移动）"
        if QMessageBox.question(
                self, "确认迁移",
                f"操作模式: {mode_text}\n"
                f"将迁移 {len(checked)} 个日期文件夹到:\n{self.target_dir}\n\n确认？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return

        self._migration_serial = self._begin_job("迁移", cancellable=False)
        self.log_text.clear()
        if self._duplicate_window is not None:
            self._duplicate_window.close()
        self._duplicate_pending = False
        self.duplicates = []
        # 后台线程执行迁移，避免大文件操作阻塞 UI
        try:
            start_page_thread(self, self._migrate_worker,
                              (mode, checked, self.app.work_dir, self.target_dir))
        except Exception:
            self._end_job(self._migration_serial, "迁移未能开始，请重试")

    def _migrate_worker(self, mode, folders, source_dir=None, target_dir=None):
        """后台线程：执行迁移（文件操作不阻塞界面）。"""
        source_dir = source_dir or self.app.work_dir
        target_dir = target_dir or self.target_dir
        success = fail = 0
        for index, name in enumerate(folders):
            if self._stopping:
                break
            self._receive_progress(self._migration_serial,
                                   {"stage": "migrate", "current": index, "total": len(folders)})
            src_dir = os.path.join(source_dir, name)
            dst_dir = os.path.join(target_dir, name)
            if not os.path.isdir(src_dir):
                self._log(f"跳过（源不存在）: {name}")
                fail += 1
                continue
            # 目标文件夹不存在 → 整体迁移
            if not os.path.exists(dst_dir):
                try:
                    if mode == "copy":
                        shutil.copytree(src_dir, dst_dir)
                    else:
                        shutil.move(src_dir, dst_dir)
                    self._log(f"成功: {name}")
                    success += 1
                except Exception as e:
                    self._log(f"失败: {name} → {e}")
                    fail += 1
                continue
            # 目标文件夹已存在 → 文件级合并（逐文件比对文件名）
            moved, dup_count, has_error = self._merge_folder(src_dir, dst_dir, name, mode)
            if has_error:
                fail += 1
            elif moved > 0 or dup_count == 0:
                success += 1
        self._log(f"\n迁移完成: 成功 {success} 个文件夹 / 失败 {fail} 个文件夹 / "
                  f"重复 {len(self.duplicates)} 个文件")
        post_to_main(self._migrate_done)

    def _migrate_done(self):
        """迁移结束（主线程）：恢复按钮，重扫，弹重复项报告。"""
        if not self._end_job(self._migration_serial, "迁移已完成"):
            return
        self._scan()
        if self.duplicates:
            self._duplicate_pending = True

    def _log(self, text):
        """线程安全的日志：后台线程经 post_to_main 回主线程。"""
        post_to_main(self._insert_log, text)

    def _insert_log(self, text):
        self.log_text.append(text)
        self.log_text.ensureCursorVisible()

    def _paths_nested(self, a, b):
        """判断两个路径是否互为父子关系（避免迁移递归）。"""
        a = os.path.abspath(a)
        b = os.path.abspath(b)
        try:
            common = os.path.commonpath([a, b])
        except ValueError:
            return False  # 不同盘符，无共同路径
        return common == a or common == b

    def _merge_folder(self, src_dir, dst_dir, folder_name, mode):
        """文件级合并：逐文件比对文件名，同名跳过记录重复，不同名迁移。

        返回 (moved, dup_count, has_error)。
        """
        moved = 0
        dup_count = 0
        has_error = False
        for root, dirs, files in os.walk(src_dir):
            rel_root = os.path.relpath(root, src_dir)
            dst_root = dst_dir if rel_root == "." else os.path.join(dst_dir, rel_root)
            for f in files:
                src_file = os.path.join(root, f)
                dst_file = os.path.join(dst_root, f)
                if os.path.exists(dst_file):
                    # 同名文件已存在 → 记录重复，跳过
                    relative = folder_name + "/" + os.path.relpath(src_file, src_dir).replace("\\", "/")
                    comparison = compare_files(os.path.dirname(src_dir), os.path.dirname(dst_dir),
                                               relative, timeout=20.0, cancel=self._job_cancel.is_set)
                    self.duplicates.append({
                        "folder": folder_name,
                        "name": os.path.relpath(src_file, src_dir),
                        "src": src_file,
                        "dst": dst_file,
                        "comparison": comparison,
                    })
                    dup_count += 1
                    continue
                try:
                    os.makedirs(dst_root, exist_ok=True)
                    if mode == "copy":
                        shutil.copy2(src_file, dst_file)
                    else:
                        shutil.move(src_file, dst_file)
                    moved += 1
                except Exception as e:
                    self._log(f"迁移失败: {os.path.relpath(src_file, src_dir)} → {e}")
                    has_error = True
        # 剪切模式：迁移后清理源中已迁走的空目录（重复文件所在的目录保留）
        if mode == "move":
            for root, dirs, files in os.walk(src_dir, topdown=False):
                try:
                    os.rmdir(root)
                except OSError:
                    pass
        self._log(f"合并 {folder_name}: 迁移 {moved} 文件, 重复 {dup_count} 文件")
        return moved, dup_count, has_error

    # ==================== 重复项报告 ====================

    def _do_resolve(self, item, action):
        """执行单个重复文件项的处理，返回 (ok, msg)。action: overwrite / delete_local。"""
        name, src, dst = item["name"], item["src"], item["dst"]
        try:
            if action == "overwrite":
                # 覆盖目标：删除目标同名文件，再把源文件复制/移动过去
                if os.path.exists(dst):
                    if os.path.isdir(dst):
                        shutil.rmtree(dst)
                    else:
                        os.remove(dst)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if self._mode() == "copy":
                    shutil.copy2(src, dst)
                else:
                    shutil.move(src, dst)
                return True, f"覆盖目标: {name}"
            elif action == "delete_local":
                # 删除本地：目标已有一份，本地这份是重复的
                if os.path.isdir(src):
                    shutil.rmtree(src)
                else:
                    os.remove(src)
                return True, f"已删除本地: {name}"
        except Exception as e:
            return False, f"处理失败: {name} → {e}"
        return False, f"未知操作: {name}"

    def _show_duplicate_report(self):
        """弹出重复项报告窗口，用户对每个重复项选择处理方式（处理一个移除一行，不重建窗口）。"""
        if not self.duplicates or self._stopping:
            return
        if self._busy or not self.isVisible():
            self._duplicate_pending = True
            return
        self._duplicate_pending = False
        if self._duplicate_window is not None:
            self._duplicate_window.close()
        win = QDialog(self)
        self._duplicate_window = win
        win.setAttribute(Qt.WA_DeleteOnClose)
        win.setModal(False)
        win.setWindowTitle("重复项报告")
        win.setMinimumSize(420, 300)
        win.resize(760, 540)
        v = QVBoxLayout(win)
        v.setContentsMargins(12, 14, 12, 10)
        self._dup_title_label = QLabel(f"检测到 {len(self.duplicates)} 个重复文件")
        self._dup_title_label.setStyleSheet("font-size: 15px; font-weight: bold;")
        v.addWidget(self._dup_title_label)
        hint = QLabel("同名不代表内容相同，抽样一致未作全量校验。请核对两份文件后再覆盖或删除。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        v.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        self._dup_layout = QVBoxLayout(container)
        self._dup_layout.setContentsMargins(2, 2, 2, 2)
        self._dup_layout.setSpacing(2)
        self._dup_layout.addStretch(1)
        scroll.setWidget(container)
        v.addWidget(scroll, 1)

        self._dup_rows = {}
        report_items = tuple(self.duplicates)

        def append_batch(offset=0):
            if self._duplicate_window is not win or not win.isVisible():
                return
            for it in report_items[offset:offset + 20]:
                self._dup_add_row(it, win)
            if offset + 20 < len(report_items):
                QTimer.singleShot(0, lambda: append_batch(offset + 20))

        # 底部批量操作
        bottom = QHBoxLayout()
        all_over_btn = QPushButton("全部覆盖目标")
        all_over_btn.setProperty("variant", "danger")
        all_over_btn.clicked.connect(lambda: self._resolve_all("overwrite", win))
        bottom.addWidget(all_over_btn)
        all_del_btn = QPushButton("全部删除本地")
        all_del_btn.setStyleSheet(
            "background: theme(warning); color: palette(window);")
        all_del_btn.clicked.connect(lambda: self._resolve_all("delete_local", win))
        bottom.addWidget(all_del_btn)
        bottom.addStretch(1)
        skip_btn = QPushButton("跳过全部")
        skip_btn.setStyleSheet(
            "background: transparent; border: 1px solid palette(mid);")
        skip_btn.clicked.connect(win.accept)
        bottom.addWidget(skip_btn)
        v.addLayout(bottom)
        def closed():
            if self._duplicate_window is win:
                self._duplicate_window = None

        win.finished.connect(closed)
        win.show()
        append_batch()

    def _dup_add_row(self, it, win):
        from PySide6.QtWidgets import QFrame
        display = f"{it['folder']}/{it['name']}" if it.get("folder") else it["name"]
        row = QFrame()
        row.setStyleSheet("QFrame { background: palette(base); border-radius: 6px; }")
        h = QHBoxLayout(row)
        h.setContentsMargins(8, 6, 8, 6)
        lbl = QLabel(f"{display}  ·  {_comparison_text(it.get('comparison'))}")
        lbl.setTextFormat(Qt.PlainText)
        h.addWidget(lbl, 1)
        over_btn = QPushButton("覆盖目标")
        over_btn.setFixedSize(90, 28)
        over_btn.setProperty("variant", "danger")
        over_btn.clicked.connect(lambda _=False, i=it: self._resolve_one(i, "overwrite", win))
        h.addWidget(over_btn)
        del_btn = QPushButton("删除本地")
        del_btn.setFixedSize(90, 28)
        del_btn.setStyleSheet(
            "background: theme(warning); color: palette(window);")
        del_btn.clicked.connect(lambda _=False, i=it: self._resolve_one(i, "delete_local", win))
        h.addWidget(del_btn)
        self._dup_layout.takeAt(self._dup_layout.count() - 1)
        self._dup_layout.addWidget(row)
        self._dup_layout.addStretch(1)
        self._dup_rows[id(it)] = row

    def _resolve_one(self, item, action, win):
        """处理单个重复项：成功后从窗口移除该行（不重建窗口）。"""
        if self._busy or self._stopping:
            self.app.toast("请等待当前扫描或比对结束后再处理文件", "warning")
            return
        ok, msg = self._do_resolve(item, action)
        self._insert_log(msg)
        if ok:
            self.duplicates = [d for d in self.duplicates if d is not item]
            row = self._dup_rows.pop(id(item), None)
            if row:
                row.deleteLater()
            try:
                self._dup_title_label.setText(f"检测到 {len(self.duplicates)} 个重复文件")
            except Exception:
                pass
        if not self.duplicates:
            try:
                win.accept()
            except Exception:
                pass
            self._scan()

    def _resolve_all(self, action, win):
        """批量处理所有重复项，失败的保留在清单里。"""
        if self._busy or self._stopping:
            self.app.toast("请等待当前扫描或比对结束后再处理文件", "warning")
            return
        if action == "delete_local" and QMessageBox.question(
                self, "确认删除",
                f"将删除 {len(self.duplicates)} 个本地文件（源），不可恢复，确认？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        failed = []
        for it in list(self.duplicates):
            ok, msg = self._do_resolve(it, action)
            self._insert_log(msg)
            if not ok:
                failed.append(it)
        self.duplicates = failed
        try:
            win.accept()
        except Exception:
            pass
        if self.duplicates:
            self._insert_log(f"{len(self.duplicates)} 个处理失败，请重试")
            self._show_duplicate_report()  # 只显示失败的项
        else:
            self._scan()

"""本地工具 · 刷题工具。移植自刷题工具 ui-workbench 支线界面，免登录、本机数据。"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QInputDialog, QLabel,
    QMessageBox, QPushButton, QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt.pages.base import BasePage
from toolbox import quiz
from toolbox.quiz.models import QuestionType
from toolbox.quiz.practice_session import (
    PracticeMode, PracticeSession, SortMode, StudyMode, allocate_scores,
)
from toolbox.quiz.progress import ProgressService
from toolbox.quiz.shortcut_defaults import DEFAULT_SHORTCUTS
from .quiz_ui.bank_panel import BankPanel
from .quiz_ui.end_practice_dialog import EndPracticeDialog
from .quiz_ui.exam_info_dialog import ExamInfoDialog
from .quiz_ui.history_resume_dialog import HistoryResumeDialog
from .quiz_ui.icons import line_icon
from .quiz_ui.practice_history_dialog import PracticeHistoryDialog
from .quiz_ui.practice_panel import PracticePanel
from .quiz_ui.question_manager_window import QuestionManagerWindow
from .quiz_ui.question_selector_dialog import QuestionSelectorDialog
from .quiz_ui.result_dialog import ResultDialog
from .quiz_ui.settings_panel import SettingsPanel
from .quiz_ui.sheet_selector_dialog import SheetSelectorDialog
from .quiz_ui.shortcut_config_dialog import ShortcutConfigDialog
from .quiz_ui.style import apply_style, refresh_icons
from .quiz_ui.template_dialog import TemplateDialog

logger = logging.getLogger("quiz.page")


class QuizPage(BasePage):
    SESSION_FIELDS = ()

    def __init__(self, app):
        super().__init__(app)
        self.question_bank = None
        self.practice_session = None
        self.source_bank = None
        self.current_subset = None
        self.exam_info = None
        self.exam_start_time = None
        self.exam_end_time = None
        self.timer_seconds = 0
        self.auto_save_countdown = 10
        self.result_view = None
        self._question_manager = None
        self._settings_dialog = None
        self._visible = False
        self._pending_result = None
        self._pending_show_result = False
        self._save_failed = False
        self._shortcuts_enabled = True

        # 业务层：题库、子集与练习记录共用本机 config/quiz/quiz.db（免登录共享）。
        self.bank_service = quiz.BankService()
        self.subsets = quiz.SubsetManager()
        self.progress_service = ProgressService()

        self.countdown_timer = QTimer(self)
        self.countdown_timer.setInterval(1000)
        self.countdown_timer.timeout.connect(self.update_timer)
        self.auto_save_timer = QTimer(self)
        self.auto_save_timer.setInterval(10000)
        self.auto_save_timer.timeout.connect(self.auto_save_progress)
        self.auto_save_display_timer = QTimer(self)
        self.auto_save_display_timer.setInterval(1000)
        self.auto_save_display_timer.timeout.connect(self.update_auto_save_display)

        apply_style(self)
        self._build_ui()
        self._connect_signals()
        self.update_ui_state()
        self.update_mode_display()

    # ---------------- 界面 ----------------

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)

        # 右上角紧凑操作：刷题设置（快捷键 / 练习历史）
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addStretch(1)
        self.settings_btn = QPushButton()
        self.settings_btn.setObjectName("CardButton")
        self.settings_btn.setFixedSize(30, 26)
        self.settings_btn.setIcon(line_icon("sliders", "muted", 16))
        self.settings_btn.setProperty("icon_name", "sliders")
        self.settings_btn.setProperty("icon_role", "muted")
        self.settings_btn.setProperty("icon_size", 16)
        self.settings_btn.setToolTip("刷题设置：快捷键 / 练习历史")
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.clicked.connect(self.open_settings_dialog)
        top.addWidget(self.settings_btn)
        root.addLayout(top)

        self.bank_panel = BankPanel(self.bank_service, self)
        self.practice_panel = PracticePanel(self)
        self.home_page = self._build_home_page()

        # 刷题页：左题库卡片 + 右二级页签（练习 / 题目子集 / 答题 / 练习结果）
        self.quiz_page = QWidget()
        ql = QHBoxLayout(self.quiz_page)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.setSpacing(12)

        self.bank_card = QFrame()
        self.bank_card.setObjectName("Card")
        self.bank_card.setFixedWidth(280)
        bl = QVBoxLayout(self.bank_card)
        bl.setContentsMargins(14, 14, 14, 14)
        bl.setSpacing(0)
        bl.addWidget(self.bank_panel)
        ql.addWidget(self.bank_card)

        self.subset_page = QWidget()
        sl = QVBoxLayout(self.subset_page)
        sl.setContentsMargins(12, 12, 12, 12)
        sl.setSpacing(0)
        sl.addWidget(self.settings_panel.subset_card, 1)

        self.content_stack = QTabWidget()
        self.content_stack.setObjectName("mainTabs")
        self.content_stack.addTab(self.home_page, "练习")
        self.content_stack.addTab(self.subset_page, "题目子集")
        self.content_stack.addTab(self.practice_panel, "答题")
        ql.addWidget(self.content_stack, 1)
        root.addWidget(self.quiz_page, 1)

    def _build_home_page(self) -> QWidget:
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(12, 12, 12, 12)
        page_layout.setSpacing(0)

        self.home_stack = QStackedWidget()
        page_layout.addWidget(self.home_stack)

        # ---- 空状态：还没有选择题库 ----
        from .quiz_ui.style import BrandMark

        empty = QWidget()
        el = QVBoxLayout(empty)
        el.setContentsMargins(16, 16, 16, 16)
        el.setSpacing(10)
        el.addStretch(1)
        icon_row = QHBoxLayout()
        icon_row.addStretch(1)
        icon_row.addWidget(BrandMark(60))
        icon_row.addStretch(1)
        el.addLayout(icon_row)
        empty_title = QLabel("开始刷题")
        empty_title.setProperty("role", "pageTitle")
        empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        el.addWidget(empty_title)
        empty_desc = QLabel("从左侧选择题库，或先导入一个题库文件（支持 Excel / CSV / Word）")
        empty_desc.setProperty("role", "subtitle")
        empty_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_desc.setWordWrap(True)
        el.addWidget(empty_desc)
        el.addSpacing(10)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch(1)
        empty_import_btn = QPushButton("＋ 导入题库")
        empty_import_btn.setProperty("variant", "primary")
        empty_import_btn.setMinimumHeight(40)
        empty_import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        empty_import_btn.clicked.connect(self.import_file)
        btn_row.addWidget(empty_import_btn)
        empty_template_btn = QPushButton("生成模板")
        empty_template_btn.setMinimumHeight(40)
        empty_template_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        empty_template_btn.setToolTip("生成可导入的题库模板文件")
        empty_template_btn.clicked.connect(self.show_template_dialog)
        btn_row.addWidget(empty_template_btn)
        btn_row.addStretch(1)
        el.addLayout(btn_row)
        el.addStretch(2)
        self.home_stack.addWidget(empty)          # index 0

        # ---- 准备页：题库信息 + 练习设置（左卡片 / 子集右卡片） ----
        self.settings_panel = SettingsPanel(self.subsets, self)
        prepare = QWidget()
        pl = QVBoxLayout(prepare)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(12)
        pl.addWidget(self.bank_panel.bank_info_widget)
        pl.addWidget(self.settings_panel, 1)
        self.home_stack.addWidget(prepare)        # index 1
        return page

    def _build_settings_dialog(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("刷题设置")
        dlg.setModal(True)
        dlg.setMinimumWidth(420)
        apply_style(dlg)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        title = QLabel("答题快捷键")
        title.setProperty("role", "sectionTitle")
        layout.addWidget(title)
        self.enable_shortcuts_checkbox = QCheckBox("启用选项快捷键（A–H 选择选项）")
        self.enable_shortcuts_checkbox.setChecked(self._shortcuts_enabled)
        self.enable_shortcuts_checkbox.toggled.connect(self._on_shortcuts_toggled)
        layout.addWidget(self.enable_shortcuts_checkbox)
        sc_info = QLabel("A–H：选择对应选项 · Y / N：判断对错\n"
                         "Ctrl+← / →：上一题 / 下一题 · Ctrl+S：提交 · Ctrl+E：结束 · Esc：结束练习")
        sc_info.setProperty("role", "muted")
        sc_info.setWordWrap(True)
        layout.addWidget(sc_info)
        sc_btn = QPushButton("配置快捷键…")
        sc_btn.clicked.connect(self.show_shortcut_config)
        layout.addWidget(sc_btn)

        layout.addSpacing(6)
        t3 = QLabel("工具与维护")
        t3.setProperty("role", "sectionTitle")
        layout.addWidget(t3)
        hist_btn = QPushButton("练习历史")
        hist_btn.setToolTip("查看练习历史，恢复未完成记录或删除记录")
        hist_btn.clicked.connect(self.show_practice_history_dialog)
        layout.addWidget(hist_btn)

        layout.addSpacing(8)
        done_row = QHBoxLayout()
        done_row.addStretch(1)
        done_btn = QPushButton("完成")
        done_btn.setProperty("variant", "primary")
        done_btn.clicked.connect(dlg.accept)
        done_row.addWidget(done_btn)
        layout.addLayout(done_row)
        return dlg

    def open_settings_dialog(self):
        if self._settings_dialog is None:
            self._settings_dialog = self._build_settings_dialog()
        apply_style(self._settings_dialog)
        if hasattr(self, "enable_shortcuts_checkbox"):
            self.enable_shortcuts_checkbox.setChecked(self._shortcuts_enabled)
        self._settings_dialog.exec()

    def _on_shortcuts_toggled(self, checked):
        self._shortcuts_enabled = bool(checked)

    def _connect_signals(self):
        p = self.bank_panel
        p.bank_selected.connect(self._on_bank_selected)
        p.bank_activated.connect(self._on_bank_activated)
        p.import_requested.connect(self.import_file)
        p.template_requested.connect(self.show_template_dialog)
        p.export_requested.connect(self.export_bank)
        p.manage_questions_requested.connect(self.open_question_manager)
        p.bank_renamed.connect(self._on_bank_renamed)
        p.bank_deleted.connect(self._on_bank_deleted)
        p.status_message.connect(lambda msg: self._notify(msg, "info"))

        s = self.settings_panel
        s.practice_requested.connect(self.start_practice)
        s.subset_practice_requested.connect(self.start_subset_practice)
        s.pick_questions_requested.connect(self.select_questions_practice)
        s.subset_edit_requested.connect(self.edit_subset)
        s.history_requested.connect(self.show_progress_history)
        s.save_requested.connect(self.manual_save_progress)
        s.mode_changed.connect(self._on_settings_changed)
        s.clear_wrong_requested.connect(self.clear_wrong_book)

        pp = self.practice_panel
        pp.answer_submitted.connect(self._on_answer_submitted)
        pp.question_changed.connect(lambda _i: self._on_question_changed())
        pp.finish_requested.connect(self.finish_practice)
        pp.progress_save_requested.connect(lambda: self.save_progress(notify=False))

    # ---------------- 宿主页生命周期 ----------------

    def on_show(self):
        self._visible = True
        apply_style(self)
        refresh_icons(self)
        if not self.practice_session:
            self.bank_panel.refresh_bank_list()
            if self.question_bank is None:
                if self.bank_panel.bank_list.count():
                    self.bank_panel.bank_list.setCurrentRow(0)
                    self.bank_panel._on_item_clicked(self.bank_panel.bank_list.item(0))
            elif self.bank_panel.selected_path() != self.question_bank.key:
                self.bank_panel._select_path(self.question_bank.key)
                if self.bank_panel.selected_path() != self.question_bank.key:
                    self._clear_bank_selection()
            self.refresh_wrong_book_info()
        else:
            self.auto_save_timer.start()
            self.auto_save_display_timer.start()
        if self._pending_result is not None:
            result, self._pending_result = self._pending_result, None
            QTimer.singleShot(0, lambda: self._show_result_page(*result))
        elif self._pending_show_result:
            self._pending_show_result = False
            self._close_result_page()

    def on_hide(self):
        self._visible = False
        if self.practice_session:
            self.save_progress(notify=False)
        self.auto_save_timer.stop()
        self.auto_save_display_timer.stop()
        self.practice_panel.set_auto_save_text("", False)

    def shutdown(self):
        if self.practice_session:
            self.save_progress(notify=False)
        self.countdown_timer.stop()
        self.auto_save_timer.stop()
        self.auto_save_display_timer.stop()
        for dialog in (self._question_manager, self._settings_dialog):
            if dialog is not None:
                try:
                    dialog.close()
                except RuntimeError:
                    pass

    def has_active_tasks(self):
        return bool(self.practice_session)

    def session_restored(self):
        if not self.practice_session:
            self.bank_panel.refresh_bank_list()
            self.refresh_wrong_book_info()

    def on_theme_changed(self):
        apply_style(self)
        refresh_icons(self)
        for dialog in (self._question_manager, self._settings_dialog, self.result_view):
            if dialog is not None:
                try:
                    apply_style(dialog)
                    refresh_icons(dialog)
                except RuntimeError:
                    pass

    def _notify(self, message, kind="info"):
        try:
            self.app.toast(message, kind)
        except Exception:
            logger.info("%s", message)

    # ---------------- 页面状态 ----------------

    def _sync_page(self):
        """按是否在练习中切换二级页签（练习 / 答题 / 练习结果）"""
        in_practice = self.practice_session is not None
        tabs = self.content_stack
        if in_practice:
            if self.result_view is not None:
                self._close_result_page()
            tabs.setTabEnabled(0, False)
            tabs.setTabEnabled(1, False)
            tabs.setCurrentIndex(2)
        else:
            tabs.setTabEnabled(0, True)
            tabs.setTabEnabled(1, True)
            if self.result_view is None or tabs.currentWidget() is not self.result_view:
                if tabs.currentIndex() == 2:
                    tabs.setCurrentIndex(0)
        self.bank_card.setVisible(not in_practice and self.result_view is None)
        self.home_stack.setCurrentIndex(1 if self.question_bank is not None else 0)

    def _close_result_page(self):
        rv = self.result_view
        if rv is None:
            return False
        self.result_view = None
        idx = self.content_stack.indexOf(rv)
        if idx >= 0:
            self.content_stack.removeTab(idx)
        rv.deleteLater()
        self.content_stack.setCurrentIndex(0)
        self.content_stack.setTabEnabled(0, True)
        self.content_stack.setTabEnabled(1, True)
        if self.practice_session is None:
            self.bank_card.setVisible(True)
        return True

    def _show_result_page(self, session, exam_info, start_time, end_time):
        self._close_result_page()
        rv = ResultDialog(session, self, exam_info=exam_info,
                          start_time=start_time, end_time=end_time, embedded=True)
        apply_style(rv)
        rv.embedded_closed.connect(self._close_result_page)
        self.result_view = rv
        idx = self.content_stack.addTab(rv, "练习结果")
        self.content_stack.setTabEnabled(idx, True)
        self.content_stack.setCurrentIndex(idx)
        self.bank_card.setVisible(False)

    def update_ui_state(self):
        if not hasattr(self, "practice_panel") or not hasattr(self, "settings_panel"):
            return
        has_bank = self.question_bank is not None and len(self.question_bank) > 0
        in_practice = self.practice_session is not None

        self._sync_page()

        bp = self.bank_panel
        bp.bank_list.setEnabled(not in_practice)
        bp.manage_questions_btn.setEnabled(has_bank)
        bp.update_import_enabled(not in_practice)
        bp.generate_template_btn.setEnabled(not in_practice)

        sp = self.settings_panel
        sp.set_practice_running(in_practice)
        sp.start_practice_btn.setEnabled(has_bank and not in_practice and sp.types_valid())
        sp.history_btn.setEnabled(has_bank and not in_practice)

        pp = self.practice_panel
        for widget in (pp.prev_btn, pp.submit_btn, pp.next_btn, pp.finish_btn):
            widget.setEnabled(in_practice)
        self.settings_btn.setEnabled(not in_practice or self._visible)

    # ---------------- 题库事件 ----------------

    def _apply_bank(self, bank):
        self.question_bank = bank
        self.source_bank = None
        self.current_subset = None
        self.subsets.bank = bank
        self.bank_panel.question_bank = bank
        self.bank_panel.update_bank_info(bank)
        self.settings_panel.refresh_subsets(bank.key if bank else None)
        self.practice_panel.question_bank = bank
        if self.practice_session is None:
            self.practice_panel.set_session(None)
        self.update_ui_state()
        self.refresh_wrong_book_info()
        self.update_mode_display()

    def _clear_bank_selection(self):
        self.subsets.bank = None
        self._apply_bank(None)

    def _on_bank_selected(self, bank):
        if bank is None or self.practice_session:
            return
        self._apply_bank(bank)

    def _on_bank_activated(self, bank):
        if bank is None:
            return
        if not self.question_bank or self.question_bank.key != bank.key:
            self._on_bank_selected(bank)
        if self.question_bank and len(self.question_bank) > 0 and not self.practice_session:
            self.start_practice()

    def _on_bank_renamed(self, old_path, new_path):
        if self.question_bank:
            self.settings_panel.refresh_subsets(self.question_bank.key)
            self.bank_panel.update_bank_info(self.question_bank)

    def _on_bank_deleted(self, key):
        if self.question_bank and self.question_bank.key == key:
            self._clear_bank_selection()
        else:
            self.settings_panel.refresh_subsets(
                self.question_bank.key if self.question_bank else None)
            self.update_ui_state()

    # ---------------- 错题本 ----------------

    def refresh_wrong_book_info(self):
        sp = getattr(self, "settings_panel", None)
        if sp is None:
            return
        bank = self.question_bank or self.source_bank
        if bank is None:
            sp.set_wrong_book_info(None)
            return
        try:
            count = len(quiz.wrong_ids(bank))
        except quiz.ERRORS:
            count = 0
        sp.set_wrong_book_info(count, getattr(bank, "name", ""))

    def clear_wrong_book(self):
        bank = self.question_bank or self.source_bank
        if bank is None:
            self._notify("请先选择题库", "warning")
            return
        try:
            count = len(quiz.wrong_ids(bank))
        except quiz.ERRORS:
            count = 0
        if count <= 0:
            self._notify("当前题库没有错题记录", "info")
            return
        reply = QMessageBox.question(
            self, "确认清空",
            f"确定要清空错题本吗？\n\n题库：{getattr(bank, 'name', '')}\n"
            f"错题数：{count} 题\n\n清空后不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            quiz.clear_wrong(bank)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        self.refresh_wrong_book_info()
        self._notify(f"已清空 {count} 道错题", "success")

    # ---------------- 导入 / 导出 ----------------

    def _suggest_bank_name(self, base):
        names = {row["name"].casefold() for row in quiz.store.catalog()}
        candidate = f"{base} (2)"
        index = 3
        while candidate.casefold() in names:
            candidate = f"{base} ({index})"
            index += 1
        return candidate

    def _import_path(self, path, sheets=None):
        name = None
        while True:
            try:
                names, bank = quiz.import_bank(path, sheets=sheets, name=name)
            except quiz.StoreError as exc:
                if "已存在" not in str(exc):
                    self._notify(str(exc), "error")
                    return None, None
                suggestion = self._suggest_bank_name(Path(path).stem)
                name, ok = QInputDialog.getText(
                    self, "导入题库", "题库名称已存在，请输入新的题库名称：", text=suggestion)
                if not ok:
                    return None, None
                name = name.strip() or suggestion
                continue
            except quiz.ERRORS as exc:
                self._notify(str(exc), "error")
                return None, None
            if names:
                return names, None
            return [], bank

    def import_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择题库文件", "", "题库文件 (*.xlsx *.csv *.docx *.json)")
        if not path:
            return
        names, bank = self._import_path(path)
        if names:
            dialog = SheetSelectorDialog(names, self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            selected = dialog.get_selected_sheets()
            if not selected:
                self._notify("请至少选择一张工作表", "warning")
                return
            _, bank = self._import_path(path, selected)
        if bank is None:
            return
        self._apply_bank(bank)
        self.bank_panel.refresh_bank_list()
        self.bank_panel._promote_path(bank.key)
        self._notify(f"已导入 {len(bank)} 道题到「{bank.name}」", "success")

    def export_bank(self, bank=None):
        bank = bank or self.question_bank
        if not bank or len(bank) == 0:
            self._notify("请先在列表中选择要导出的题库", "warning")
            return
        suggested = quiz.exchange.suggested_path(f"{bank.name}.xlsx")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出题库", suggested, "Excel文件 (*.xlsx);;CSV文件 (*.csv)")
        if not path:
            return
        try:
            quiz.export_bank(bank, path)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        self._notify(f"题库已导出到 {path}", "success")

    def show_template_dialog(self):
        TemplateDialog(self).exec()

    # ---------------- 题目管理 ----------------

    def open_question_manager(self, bank=None):
        bank = bank or self.question_bank
        if not bank:
            self._notify("请先选择或导入题库", "warning")
            return
        win = self._question_manager
        if win is not None:
            try:
                if win.bank is bank:
                    win.refresh_table()
                    win.show()
                    win.raise_()
                    win.activateWindow()
                    return
                win.close()
            except RuntimeError:
                win = None
        self._question_manager = QuestionManagerWindow(
            self, bank=bank, on_changed=self._on_questions_changed)
        self._question_manager.show()

    def _on_questions_changed(self):
        bank = self.question_bank
        if not bank:
            return
        try:
            self.subsets.bank = bank
            self.subsets.prune_missing({q.id for q in bank.questions})
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
        self.settings_panel.refresh_subsets(bank.key)
        self.bank_panel.update_bank_info(bank)
        self.refresh_wrong_book_info()
        self.update_ui_state()
        if self.practice_session:
            self.practice_panel.display_question()
            self.practice_panel.update_answer_card()

    # ---------------- 题目子集 ----------------

    def select_questions_practice(self):
        bank = self.question_bank
        if not bank or len(bank) == 0:
            self._notify("请先导入或选择题库", "warning")
            return
        dialog = QuestionSelectorDialog(bank.questions, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_ids = dialog.get_selected_question_ids()
        if not selected_ids:
            QMessageBox.warning(self, "提示", "请至少选择一道题目！")
            return
        default_name = f"子集{len(self.subsets.list_for_bank(bank.key)) + 1}"
        name, ok = QInputDialog.getText(self, "保存为题目子集", "请输入子集名称：", text=default_name)
        if not ok:
            return
        self.subsets.bank = bank
        try:
            subset = self.subsets.create(name, bank.key, selected_ids)
        except quiz.ERRORS as exc:
            QMessageBox.warning(self, "提示", str(exc))
            return
        if subset is None:
            QMessageBox.warning(self, "提示", f"子集名 '{name}' 已存在或无效！")
            return
        self.settings_panel.refresh_subsets(bank.key)
        self._notify(f"已保存子集「{subset.name}」，双击即可开始练习", "success")

    def edit_subset(self, subset):
        bank = self.question_bank
        if not bank:
            self._notify("请先选择题库", "warning")
            return
        dialog = QuestionSelectorDialog(bank.questions, self, selected_ids=subset.question_ids)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        ids = dialog.get_selected_question_ids()
        if not ids:
            QMessageBox.warning(self, "提示", "请至少保留一道题目！")
            return
        self.subsets.bank = bank
        try:
            self.subsets.update_questions(subset.id, ids)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        self.settings_panel.refresh_subsets(bank.key)
        self._notify(f"子集「{subset.name}」已更新为 {len(ids)} 题", "success")

    def start_subset_practice(self, subset):
        bank = self.question_bank
        if bank is None or subset is None or subset.bank_key != bank.key:
            self._notify("子集所属题库不存在，请重新选择题库", "warning")
            return
        if self.practice_session:
            return
        valid_ids = {q.id for q in bank.questions}
        self.subsets.bank = bank
        try:
            missing = self.subsets.prune_missing(valid_ids)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        if missing:
            self.settings_panel.refresh_subsets(bank.key)
            self._notify(f"已清理 {missing} 条失效题目引用", "info")
        ids = [qid for qid in subset.question_ids if qid in valid_ids]
        if not ids:
            QMessageBox.warning(self, "提示", f"子集「{subset.name}」里的题目在原题库中已不存在！")
            return
        if subset.id not in {s.id for s in self.subsets.list_for_bank(bank.key)}:
            self.settings_panel.refresh_subsets(bank.key)
            self._notify("子集已变化，请重新选择", "warning")
            return
        try:
            self.subsets.touch_practiced(subset.id)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        self.start_practice(selected_question_ids=ids, subset=subset)

    # ---------------- 练习流程 ----------------

    def start_practice(self, selected_question_ids=None, subset=None):
        if self.practice_session:
            self._notify("请先结束当前练习", "warning")
            return
        bank = self.question_bank
        if not bank or len(bank) == 0:
            self._notify("请先导入或选择题库", "warning")
            return
        sp = self.settings_panel
        study_mode = self._study_mode_from_text(sp.get_study_mode_text())
        practice_mode = self._practice_mode_from_text(sp.get_practice_mode_text())
        sort_mode = self._sort_mode_from_text(sp.get_sort_mode_text())
        count = sp.get_count() if sp.get_practice_mode_text() in ("按数量练习", "错题本模式") else None
        wrong_only = practice_mode == PracticeMode.WRONG

        wrong_ids = None
        if wrong_only:
            try:
                wrong_ids = quiz.wrong_ids(bank)
            except quiz.ERRORS as exc:
                self._notify(str(exc), "error")
                return
            if not wrong_ids:
                QMessageBox.information(
                    self, "错题本为空",
                    "当前题库还没有错题记录。\n\n先做几次普通练习，答错的题会自动进入错题本。")
                return

        exam_info = None
        exam_start = None
        if study_mode == StudyMode.EXAM:
            dialog = ExamInfoDialog(self)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            exam_info = dialog.get_exam_info()
            exam_start = datetime.now()

        try:
            if selected_question_ids is not None:
                questions = [bank.get_question_by_id(qid) for qid in selected_question_ids]
                questions = [q for q in questions if q is not None]
                if not questions:
                    QMessageBox.warning(self, "警告", "未找到选中的题目！")
                    return
                score_cap = sp.get_total_score_cap()
                session = PracticeSession(
                    bank, practice_mode, study_mode, sort_mode, len(questions), [], wrong_only,
                    total_score_cap=score_cap, wrong_ids=wrong_ids)
                session.questions = questions
                session.question_scores = allocate_scores(session.questions, score_cap)
            else:
                types = sp.get_selected_types()
                if types is not None and not types:
                    QMessageBox.warning(self, "警告", "请至少选择一种题型！")
                    return
                session = PracticeSession(
                    bank, practice_mode, study_mode, sort_mode, count, types, wrong_only,
                    total_score_cap=sp.get_total_score_cap(), wrong_ids=wrong_ids)
        except (ValueError, TypeError) as exc:
            QMessageBox.critical(self, "错误", f"创建练习会话失败：{exc}")
            return

        if len(session.questions) == 0:
            QMessageBox.warning(self, "警告", "没有符合条件的题目！")
            return

        deadline = 0
        if study_mode == StudyMode.EXAM and sp.is_timer_enabled():
            self.timer_seconds = sp.get_timer_minutes() * 60
            deadline = int(time.time()) + self.timer_seconds
            self.countdown_timer.start(1000)
            self.practice_panel.set_timer_text(self._timer_text(), True)
        else:
            self.timer_seconds = 0
            self.countdown_timer.stop()
            self.practice_panel.set_timer_text("", False)

        try:
            self.progress_service.start_session(
                session, subset, exam_info, self.timer_seconds, deadline=deadline)
        except quiz.ERRORS as exc:
            self.countdown_timer.stop()
            self.practice_panel.set_timer_text("", False)
            self._notify(str(exc), "error")
            return

        self.practice_session = session
        self.source_bank = None
        self.current_subset = subset
        self.exam_info = exam_info
        self.exam_start_time = exam_start
        self.exam_end_time = None
        self._save_failed = False

        self.practice_panel.question_bank = bank
        self.practice_panel.set_session(session, bank)
        self.practice_panel.update_answer_card()

        self.auto_save_countdown = 10
        self.auto_save_timer.start()
        self.auto_save_display_timer.start()
        self.update_mode_display()
        self.update_ui_state()

    def _resume_from_record(self, record):
        if record is None:
            return
        if self.practice_session:
            self._notify("请先结束当前练习", "warning")
            return
        try:
            session, started, seconds, expired = self.progress_service.restore(record)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            return
        bank = session.question_bank
        self._apply_bank(bank)
        self.bank_panel.refresh_bank_list()
        self.bank_panel._promote_path(bank.key)

        sp = self.settings_panel
        with QSignalBlocker(sp.study_mode_combo), QSignalBlocker(sp.practice_mode_combo), \
                QSignalBlocker(sp.sort_mode_combo), QSignalBlocker(sp.total_score_spin):
            sp.study_mode_combo.setCurrentText(session.study_mode.value)
            sp.practice_mode_combo.setCurrentText(session.practice_mode.value)
            sp.sort_mode_combo.setCurrentText(session.sort_mode.value)
            sp.total_score_spin.setValue(max(sp.total_score_spin.minimum(),
                                             min(sp.total_score_spin.maximum(), session.total_score_cap)))
        for seg, combo in ((sp.study_seg, sp.study_mode_combo),
                           (sp.practice_seg, sp.practice_mode_combo),
                           (sp.sort_seg, sp.sort_mode_combo)):
            seg.set_current_text(combo.currentText())

        subset_id = self.progress_service.subset_id
        self.current_subset = self.subsets.get(subset_id) if subset_id else None
        self.exam_info = dict(self.progress_service.exam_info) if session.study_mode == StudyMode.EXAM else None
        self.exam_start_time = started if session.study_mode == StudyMode.EXAM else None
        self.exam_end_time = None
        self.timer_seconds = seconds
        self.practice_session = session
        self._save_failed = False

        if session.study_mode == StudyMode.EXAM and seconds > 0:
            self.practice_panel.set_timer_text(self._timer_text(), True)
            self.countdown_timer.start(1000)
        else:
            self.practice_panel.set_timer_text("", False)
            self.countdown_timer.stop()

        self.practice_panel.set_session(session, bank)
        self.practice_panel.update_answer_card()
        self.auto_save_countdown = 10
        self.auto_save_timer.start()
        self.auto_save_display_timer.start()
        self.update_mode_display()
        self.update_ui_state()
        self.refresh_wrong_book_info()

        if expired:
            self.finish_practice()
            self._notify("考试时间已到，已自动交卷", "info")
            return
        self._notify(
            f"已恢复进度：第 {session.current_index + 1} 题 / 共 {len(session.questions)} 题", "success")

    def show_progress_history(self):
        bank = self.question_bank
        if bank is None:
            self._notify("请先选择题库，再查看历史进度", "info")
            return
        if self.practice_session:
            self._notify("请先结束当前练习", "warning")
            return
        dialog = HistoryResumeDialog(self, self.progress_service, bank)
        apply_style(dialog)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.restart_requested:
            self.start_practice()
            return
        if dialog.selected_record is not None:
            self._resume_from_record(dialog.selected_record)

    def show_practice_history_dialog(self):
        dialog = PracticeHistoryDialog(self, self.progress_service, self._resume_from_record)
        dialog.exec()

    def _on_answer_submitted(self, _question, _answer):
        self.save_progress(notify=False)

    def _on_question_changed(self):
        self.save_progress(notify=False)

    def _timer_text(self):
        h, rem = divmod(max(0, self.timer_seconds), 3600)
        m, s = divmod(rem, 60)
        return f"剩余时间: {h:02d}:{m:02d}:{s:02d}"

    def update_timer(self):
        if self.timer_seconds <= 0:
            self.countdown_timer.stop()
            return
        self.timer_seconds -= 1
        self.practice_panel.set_timer_text(self._timer_text(), True)
        if self.timer_seconds <= 0:
            self.countdown_timer.stop()
            if self._visible:
                self._notify("考试时间已到，自动结束练习！", "info")
            self.finish_practice()

    def finish_practice(self):
        if not self.practice_session:
            return
        session = self.practice_session
        study_mode = session.study_mode
        if study_mode in (StudyMode.ANSWER, StudyMode.EXAM):
            question = session.get_current_question()
            if question and not session.is_answered(question.id):
                answer = self.practice_panel.get_user_input()
                if answer:
                    session.submit_answer(answer)

        self.countdown_timer.stop()
        self.auto_save_timer.stop()
        self.auto_save_display_timer.stop()
        self.practice_panel.set_auto_save_text("", False)

        try:
            self.progress_service.sync_session(session, timer_seconds=self.timer_seconds, finish=True)
        except quiz.ERRORS as exc:
            self._notify(str(exc), "error")
            if self._visible:
                self.auto_save_timer.start()
                self.auto_save_display_timer.start()
            return

        if study_mode == StudyMode.EXAM:
            self.exam_end_time = datetime.now()
        else:
            self.exam_end_time = None
        result = (session, self.exam_info, self.exam_start_time, self.exam_end_time)

        self.practice_session = None
        self.current_subset = None
        self.timer_seconds = 0
        self.practice_panel.set_session(None)
        self.update_ui_state()
        self.refresh_wrong_book_info()
        if self.question_bank:
            self.bank_panel.update_bank_info(self.question_bank)

        if self._visible:
            self._show_result_page(*result)
        else:
            self._pending_result = result

    def save_progress(self, notify=True):
        if not self.practice_session:
            return
        try:
            self.progress_service.sync_session(self.practice_session, timer_seconds=self.timer_seconds)
            self._save_failed = False
        except quiz.ERRORS as exc:
            if notify or not self._save_failed:
                self._notify(str(exc), "error")
            self._save_failed = True

    def auto_save_progress(self):
        if not self.practice_session:
            self.auto_save_timer.stop()
            self.auto_save_display_timer.stop()
            return
        self.save_progress(notify=False)
        self.auto_save_countdown = 10

    def update_auto_save_display(self):
        if not self.practice_session:
            return
        if self.auto_save_countdown > 0:
            self.auto_save_countdown -= 1
        self.practice_panel.set_auto_save_text(f"自动保存: {self.auto_save_countdown}秒", True)

    def manual_save_progress(self):
        if not self.practice_session:
            return
        self.save_progress(notify=True)
        if not self._save_failed:
            self._notify("进度已保存", "success")

    # ---------------- 快捷键与设置 ----------------

    def show_shortcut_config(self):
        dialog = ShortcutConfigDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._notify("快捷键配置已更新", "success")

    @staticmethod
    def _study_mode_from_text(text):
        return {"答题模式": StudyMode.ANSWER, "摸题模式": StudyMode.PRACTICE,
                "背题模式": StudyMode.MEMORIZE}.get(text, StudyMode.EXAM)

    @staticmethod
    def _practice_mode_from_text(text):
        return {"顺序练习": PracticeMode.SEQUENTIAL, "随机练习": PracticeMode.RANDOM,
                "错题本模式": PracticeMode.WRONG}.get(text, PracticeMode.BY_COUNT)

    @staticmethod
    def _sort_mode_from_text(text):
        return {"乱序": SortMode.SHUFFLE, "按题型": SortMode.BY_TYPE}.get(text, SortMode.ORIGINAL)

    def update_mode_display(self):
        if not hasattr(self, "practice_panel"):
            return
        sp = self.settings_panel
        study = sp.get_study_mode_text()
        practice = sp.get_practice_mode_text()
        sort = sp.get_sort_mode_text()
        practice_show = f"{practice}({sp.get_count()}题)" if practice == "按数量练习" else practice
        self.practice_panel.set_mode_text(f"{study} · {practice_show} · {sort}")

    def _on_settings_changed(self):
        if not hasattr(self, "practice_panel"):
            return
        self.update_mode_display()
        self.refresh_wrong_book_info()
        self.update_ui_state()

    @staticmethod
    def _match_shortcut(event, shortcut_str):
        if not shortcut_str:
            return False
        seq = QKeySequence(shortcut_str)
        if seq.isEmpty() or seq.count() == 0:
            return False
        code = int(seq[0].toCombined())
        current = int(event.key()) | int(event.modifiers().value)
        return current == code

    def keyPressEvent(self, event):
        if not self.practice_session:
            super().keyPressEvent(event)
            return

        if event.key() == Qt.Key.Key_Escape:
            self._open_end_panel()
            event.accept()
            return

        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            question = self.practice_session.get_current_question()
            answered = question is not None and (
                self.practice_session.is_answered(question.id)
                or self.practice_session.study_mode == StudyMode.MEMORIZE)
            if answered:
                if self.practice_session.current_index < len(self.practice_session.questions) - 1:
                    self.practice_panel.next_question()
                else:
                    self.practice_panel.show_end_hint()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        if not self._shortcuts_enabled:
            super().keyPressEvent(event)
            return

        try:
            shortcuts = quiz.shortcuts()
        except quiz.ERRORS:
            shortcuts = dict(DEFAULT_SHORTCUTS)
        session = self.practice_session
        question = session.get_current_question()

        if self._match_shortcut(event, shortcuts.get("prev_question")):
            self.practice_panel.previous_question()
            return
        if self._match_shortcut(event, shortcuts.get("next_question")):
            self.practice_panel.next_question()
            return
        if self._match_shortcut(event, shortcuts.get("submit_answer")):
            if self.practice_panel.submit_btn.isVisible() and self.practice_panel.submit_btn.isEnabled():
                self.practice_panel.submit_answer()
            return
        if self._match_shortcut(event, shortcuts.get("finish_practice")):
            self.finish_practice()
            return

        if question:
            if question.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE):
                for index, letter in enumerate("ABCDEFGH"):
                    if self._match_shortcut(event, shortcuts.get(f"option_{letter.lower()}")):
                        self.practice_panel.select_option(index)
                        return
            elif question.question_type == QuestionType.TRUE_FALSE:
                if self._match_shortcut(event, shortcuts.get("true_option")):
                    self.practice_panel.select_true()
                    return
                if self._match_shortcut(event, shortcuts.get("false_option")):
                    self.practice_panel.select_false()
                    return

        super().keyPressEvent(event)

    def _open_end_panel(self):
        session = self.practice_session
        if session is None:
            return
        answered, total = session.get_progress()
        stats = session.get_statistics()
        bank = self.question_bank or self.practice_panel.question_bank
        bank_name = bank.name if bank else ""
        dialog = EndPracticeDialog(
            self, session.answered_count, total, stats["correct"], stats["accuracy"], bank_name)
        apply_style(dialog)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.finish_practice()

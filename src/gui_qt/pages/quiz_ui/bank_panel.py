"""左侧栏：题库列表

职责：搜索 / 分组筛选 / 收藏筛选 + 题库列表 + 右键菜单（含分组二级菜单）
      + 导入与生成模板入口；另提供首页顶部的题库信息头部（bank_info_widget）。

对外的交互全部通过信号，不直接持有 MainWindow。
"""
import os
import logging

from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout,
                             QLabel, QPushButton, QLineEdit, QCheckBox,
                             QComboBox, QListWidget, QListWidgetItem, QMenu,
                             QMessageBox, QInputDialog)
from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtGui import QCursor

from toolbox.quiz.models import QuestionBank

logger = logging.getLogger("quiz.bank_panel")

USER_ROLE = Qt.ItemDataRole.UserRole


class BankPanel(QWidget):
    """题库操作面板"""

    # ---- 对外信号 ----
    bank_selected = Signal(object)              # QuestionBank
    bank_activated = Signal(object)             # 双击题库 -> 直接开练
    import_requested = Signal()                 # 导入题库
    template_requested = Signal()               # 生成模板
    manage_questions_requested = Signal(object)  # 打开题目管理二级页
    bank_renamed = Signal(str, str)             # old_path, new_path
    bank_deleted = Signal(str)                  # path
    export_requested = Signal(object)           # 导出当前题库
    status_message = Signal(str)

    def __init__(self, bank_service, parent=None):
        super().__init__(parent)
        self.svc = bank_service
        self.question_bank = None          # 当前选中的题库（由外部同步）
        self._refreshing = False
        self._group_action_map = {}
        self.init_ui()

    # ---------------- UI ----------------

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # 搜索
        cap = QLabel("我的题库")
        cap.setProperty("role", "caption")
        layout.addWidget(cap)

        self.bank_search_edit = QLineEdit()
        self.bank_search_edit.setPlaceholderText("搜索题库…")
        self.bank_search_edit.setClearButtonEnabled(True)
        self.bank_search_edit.textChanged.connect(self.refresh_bank_list)
        layout.addWidget(self.bank_search_edit)

        # 筛选行：分组 + 仅看收藏
        filter_layout = QHBoxLayout()
        filter_layout.setSpacing(8)
        self.group_combo = QComboBox()
        self.group_combo.setToolTip("按分组筛选")
        self.group_combo.currentTextChanged.connect(self.refresh_bank_list)
        filter_layout.addWidget(self.group_combo, 1)
        self.only_favorite_checkbox = QCheckBox("仅看收藏")
        self.only_favorite_checkbox.stateChanged.connect(self.refresh_bank_list)
        filter_layout.addWidget(self.only_favorite_checkbox)
        layout.addLayout(filter_layout)

        # 题库列表（导入/刷新/删除/题目管理统一走列表右键菜单）
        self.bank_list = QListWidget()
        self.bank_list.setToolTip("单击选择题库，双击直接开始练习；右键查看更多操作")
        self.bank_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.bank_list.itemClicked.connect(self._on_item_clicked)
        self.bank_list.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.bank_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.bank_list.customContextMenuRequested.connect(self.show_context_menu)
        layout.addWidget(self.bank_list, 1)

        # 底部主操作：导入题库 + 生成模板
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.import_btn = QPushButton("＋ 导入题库")
        self.import_btn.setProperty("variant", "primary")
        self.import_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.import_btn.setToolTip("导入 Excel / CSV / Word 题库文件")
        self.import_btn.clicked.connect(self.import_requested.emit)
        action_row.addWidget(self.import_btn, 1)

        self.generate_template_btn = QPushButton("生成模板")
        self.generate_template_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.generate_template_btn.setToolTip("生成可导入的 Excel / CSV 题库模板")
        self.generate_template_btn.clicked.connect(self.template_requested.emit)
        action_row.addWidget(self.generate_template_btn)
        layout.addLayout(action_row)

        # 首页顶部的题库信息头部（不放进侧边栏，由 MainWindow 放到首页）
        self.bank_info_widget = self._build_info_header()

        self._refresh_group_combo()
        self.refresh_bank_list()

    def _build_info_header(self) -> QWidget:
        """首页题库信息头部：题库名 + 题型统计 + 题目管理入口"""
        header = QWidget()
        h = QHBoxLayout(header)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(8)

        caption = QLabel("当前题库")
        caption.setProperty("role", "caption")
        text_col.addWidget(caption)

        self.bank_name_label = QLabel("未选择题库")
        self.bank_name_label.setProperty("role", "pageTitle")
        text_col.addWidget(self.bank_name_label)

        chips = QHBoxLayout()
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(8)
        self.total_questions_label = QLabel("共 0 题")
        self.single_choice_label = QLabel("单选 0")
        self.multiple_choice_label = QLabel("多选 0")
        self.true_false_label = QLabel("判断 0")
        self.fill_blank_label = QLabel("填空 0")
        for lab in (self.total_questions_label, self.single_choice_label,
                    self.multiple_choice_label, self.true_false_label,
                    self.fill_blank_label):
            lab.setProperty("role", "chip")
            chips.addWidget(lab)
        self.total_questions_label.setProperty("role", "chipPrimary")
        chips.addStretch()
        text_col.addLayout(chips)

        h.addLayout(text_col)
        h.addStretch()

        self.manage_questions_btn = QPushButton("题目管理")
        self.manage_questions_btn.setToolTip("查看、编辑、删除题目，或按题型批量设分值")
        self.manage_questions_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.manage_questions_btn.clicked.connect(
            lambda: self.manage_questions_requested.emit(self.question_bank))
        h.addWidget(self.manage_questions_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        return header

    # ---------------- 列表刷新 ----------------

    def refresh_bank_list(self):
        """刷新题库列表（防重入 + 刷新后恢复选中项）"""
        if self._refreshing:
            logger.debug("refresh_bank_list 重入，已忽略")
            return
        self._refreshing = True
        try:
            self._refresh_bank_list_impl()
        except Exception:
            logger.exception("刷新题库列表失败")
        finally:
            self._refreshing = False

    def _refresh_bank_list_impl(self):
        prev_path = self.selected_path()

        self.bank_list.blockSignals(True)
        try:
            self.bank_list.clear()
        finally:
            self.bank_list.blockSignals(False)

        rows = self.svc.scan(
            keyword=self.bank_search_edit.text(),
            only_favorite=self.only_favorite_checkbox.isChecked(),
            group=self.group_combo.currentText(),
        )
        fav = self.svc.favorite_banks
        recent = self.svc.recent
        groups = self.svc.bank_groups

        for name, file_path in rows:
            label = self.svc.display_label(
                name, file_path,
                is_fav=file_path in fav,
                is_recent=file_path in recent,
                group=groups.get(file_path),
            )
            item = QListWidgetItem(label)
            item.setData(USER_ROLE, file_path)
            self.bank_list.addItem(item)

        if prev_path:
            self._select_path(prev_path)
        logger.debug("题库列表已刷新，共 %d 项", self.bank_list.count())

    def _select_path(self, file_path):
        self.bank_list.blockSignals(True)
        try:
            for i in range(self.bank_list.count()):
                it = self.bank_list.item(i)
                if it is not None and it.data(USER_ROLE) == file_path:
                    self.bank_list.setCurrentItem(it)
                    break
        finally:
            self.bank_list.blockSignals(False)

    def _promote_path(self, file_path):
        """『提升节点』：置顶可见 + 选中"""
        self.bank_list.blockSignals(True)
        try:
            for i in range(self.bank_list.count()):
                it = self.bank_list.item(i)
                if it is not None and it.data(USER_ROLE) == file_path:
                    self.bank_list.setCurrentItem(it)
                    self.bank_list.scrollToItem(
                        it, QListWidget.ScrollHint.PositionAtCenter)
                    break
        finally:
            self.bank_list.blockSignals(False)

    def _refresh_group_combo(self):
        current = self.group_combo.currentText()
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItem("全部分组")
        self.group_combo.addItem("未分组")
        for g in self.svc.all_group_names():
            self.group_combo.addItem(g)
        idx = self.group_combo.findText(current)
        self.group_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.group_combo.blockSignals(False)

    def _after_group_change(self, file_path=None):
        """分组变更后：落盘 + 刷新下拉 + 回到全部分组 + 刷新列表"""
        self._refresh_group_combo()
        self.group_combo.blockSignals(True)
        self.group_combo.setCurrentIndex(0)
        self.group_combo.blockSignals(False)
        self.refresh_bank_list()
        if file_path:
            self._promote_path(file_path)
            self._on_item_clicked(self.bank_list.currentItem())

    # ---------------- 选中 ----------------

    def selected_path(self):
        it = self.bank_list.currentItem()
        return it.data(USER_ROLE) if it is not None else None

    def _current_bank_path(self, file_path=None):
        if not isinstance(file_path, str):
            file_path = self.selected_path()
        return file_path

    def _on_item_clicked(self, item):
        if item is None:
            return
        file_path = item.data(USER_ROLE)
        if not file_path:
            return
        try:
            bank = self.svc.load(file_path)
        except Exception as e:
            QMessageBox.critical(self, "错误", f"加载题库失败: {str(e)}")
            return
        self.question_bank = bank
        self.svc.mark_recent_bank(file_path)
        self.update_bank_info(bank)
        self.bank_selected.emit(bank)

    def _on_item_double_clicked(self, item):
        self._on_item_clicked(item)
        if self.question_bank and len(self.question_bank) > 0:
            self.bank_activated.emit(self.question_bank)

    # ---------------- 右键菜单 ----------------

    def _safe_menu(self, callback):
        try:
            callback()
        except Exception as e:
            logger.exception("右键菜单操作失败")
            QMessageBox.critical(self, "错误", f"操作失败: {e}")

    def show_context_menu(self, pos):
        """右键菜单（含分组二级菜单）。动作通过 triggered 触发，避免依赖菜单返回值。"""
        item = self.bank_list.itemAt(pos)
        file_path = item.data(USER_ROLE) if item is not None else None

        menu = QMenu(self)

        def add_action(target, label, callback, enabled=True):
            act = target.addAction(label)
            act.setEnabled(enabled)
            if enabled and callback is not None:
                act.triggered.connect(
                    lambda _checked=False, cb=callback: self._safe_menu(cb))
            return act

        add_action(menu, "导入题库", lambda: self.import_requested.emit())
        menu.addSeparator()

        if item is not None:
            self.bank_list.setCurrentItem(item)

            def open_bank():
                self._on_item_clicked(item)

            def open_location():
                QDesktopServices.openUrl(QUrl.fromLocalFile(self.svc.location(file_path)))

            def export_current():
                self._on_item_clicked(item)
                self.export_requested.emit(self.question_bank)

            add_action(menu, "打开题库", open_bank)
            add_action(menu, "打开文件位置", open_location)
            add_action(menu, "重命名题库", lambda: self.rename_bank(file_path))
            is_fav = file_path in self.svc.favorite_banks
            add_action(menu, "取消收藏" if is_fav else "收藏题库",
                       lambda: self.toggle_favorite(file_path))
            add_action(menu, "导出题库", export_current)
            add_action(menu, "题目管理",
                       lambda: self.manage_questions_requested.emit(self.question_bank))
            menu.addSeparator()
            add_action(menu, "删除题库", lambda: self.delete_bank(file_path))
            menu.addSeparator()

            group_menu = menu.addMenu("设置分组")
            cur_group = self.svc.group_of(file_path)
            if cur_group:
                cur_act = group_menu.addAction(f"当前：{cur_group}")
                cur_act.setEnabled(False)
                unassign_act = group_menu.addAction("取消分组")
                unassign_act.triggered.connect(
                    lambda _checked=False, act=unassign_act, path=file_path:
                        self._safe_menu(lambda: self._dispatch_group_top_action(act, path)))
                group_menu.addSeparator()
            new_act = group_menu.addAction("新建分组并移动到此")
            new_act.triggered.connect(
                lambda _checked=False, act=new_act, path=file_path:
                    self._safe_menu(lambda: self._dispatch_group_top_action(act, path)))
            group_menu.addSeparator()

            all_groups = self.svc.all_group_names()
            if all_groups:
                move_sub = group_menu.addMenu("移动到分组")
                for g in all_groups:
                    if g == cur_group:
                        continue
                    add_action(move_sub, g,
                               lambda group=g, path=file_path: self.assign_group(path, group))
                group_menu.addSeparator()
                rename_sub = group_menu.addMenu("重命名分组")
                for g in all_groups:
                    add_action(rename_sub, g,
                               lambda group=g: self.rename_group(group))
                delete_sub = group_menu.addMenu("删除分组")
                for g in all_groups:
                    add_action(delete_sub, g,
                               lambda group=g: self.delete_group(group))

        add_action(menu, "题库回收区…", self.open_recycle_bin)
        add_action(menu, "刷新列表", self.refresh_bank_list)
        menu.exec(self.bank_list.mapToGlobal(pos))

    def _dispatch_group_top_action(self, action, file_path):
        text = action.text()
        if text.startswith("当前："):
            return
        if text == "取消分组":
            ok, msg = self.svc.unassign_group(file_path)
            if ok:
                self._after_group_change(file_path)
                self.status_message.emit(f"已从分组「{msg}」移出")
            else:
                QMessageBox.information(self, "提示", "该题库没有分组")
        elif text == "新建分组并移动到此":
            name, ok = QInputDialog.getText(self, "新建分组", "请输入新分组名称：")
            if not ok:
                return
            ok, msg = self.svc.create_group_and_assign(file_path, name)
            if ok:
                self._after_group_change(file_path)
                self.status_message.emit(f"已新建分组「{msg}」")
            else:
                QMessageBox.warning(self, "提示", msg)

    # ---------------- 分组操作 ----------------

    def assign_group(self, file_path, group_name):
        ok, msg = self.svc.assign_group(file_path, group_name)
        if ok:
            self._after_group_change(file_path)
            self.status_message.emit(f"已移动到分组「{msg}」")
        else:
            QMessageBox.warning(self, "提示", msg)

    def rename_group(self, old_name):
        new_name, ok = QInputDialog.getText(
            self, "重命名分组", f"将分组 '{old_name}' 重命名为：", text=old_name)
        if not ok:
            return
        ok, msg, affected = self.svc.rename_group(old_name, new_name)
        if ok:
            self._after_group_change()
            QMessageBox.information(
                self, "成功", f"分组已重命名为 '{msg}'（共 {affected} 个题库）")
        else:
            QMessageBox.warning(self, "提示", msg)

    def delete_group(self, group_name):
        ok, msg, affected = self.svc.delete_group(group_name)
        if not ok:
            QMessageBox.information(self, "提示", msg)
            return
        reply = QMessageBox.question(
            self, "删除分组",
            f"删除分组 '{group_name}' 吗？\n该分组下的 {affected} 个题库将回到「未分组」。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._after_group_change()
        self.status_message.emit(f"已删除分组「{group_name}」")

    # ---------------- 收藏 / 重命名 / 删除 ----------------

    def toggle_favorite(self, file_path=None):
        file_path = self._current_bank_path(file_path)
        if not file_path:
            QMessageBox.warning(self, "提示", "请先在题库列表中选择要收藏的题库！")
            return
        now_fav = self.svc.toggle_favorite(file_path)
        self.refresh_bank_list()
        QMessageBox.information(self, "提示", "已收藏题库！" if now_fav else "已取消收藏！")

    def rename_bank(self, file_path=None):
        file_path = self._current_bank_path(file_path)
        if not file_path:
            QMessageBox.warning(self, "提示", "请先在题库列表中选择要重命名的题库！")
            return
        if self.question_bank is None or self.question_bank.key != file_path:
            self._on_item_clicked(self.bank_list.currentItem())
        if self.question_bank is None:
            return
        new_name, ok = QInputDialog.getText(
            self, "重命名题库", "请输入新的题库名称：", text=self.question_bank.name)
        if not ok or not new_name.strip():
            return
        old_path = file_path
        ok, msg, new_path = self.svc.rename_bank(self.question_bank, new_name)
        if ok:
            self.refresh_bank_list()
            self.update_bank_info(self.question_bank)
            if old_path != new_path:
                self.bank_renamed.emit(old_path, new_path)
            QMessageBox.information(self, "成功", f"题库已重命名为：{msg}")
        else:
            QMessageBox.warning(self, "警告", msg)

    def delete_bank(self, file_path=None):
        file_path = self._current_bank_path(file_path)
        if not file_path:
            QMessageBox.warning(self, "警告", "请先选择要删除的题库！")
            return
        name = self.svc.read_bank_name(file_path)
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除题库 '{name}' 吗？\n\n将移入题库回收区，可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        ok, msg, _ = self.svc.delete_bank(file_path)
        if not ok:
            QMessageBox.critical(self, "错误", msg)
            return
        self.refresh_bank_list()
        if self.question_bank and self.question_bank.key == file_path:
            self.question_bank = None
            self.update_bank_info(None)
        self.bank_deleted.emit(file_path)
        QMessageBox.information(self, "成功", "题库已移入题库回收区！")

    def delete_selected_bank(self):
        self.delete_bank(None)

    def open_recycle_bin(self):
        """从回收区选择并恢复已删除的题库（题目与历史保留）。"""
        try:
            rows = self.svc.archived()
        except Exception as exc:
            QMessageBox.warning(self, "提示", str(exc))
            return
        if not rows:
            QMessageBox.information(self, "题库回收区", "题库回收区为空。")
            return
        labels = [f"{name}（{key}）" for name, key in rows]
        label, ok = QInputDialog.getItem(
            self, "题库回收区", "选择要恢复的题库：", labels, 0, False)
        if not ok or not label:
            return
        name, key = rows[labels.index(label)]
        try:
            self.svc.restore(key)
        except Exception as exc:
            QMessageBox.warning(self, "恢复失败", str(exc))
            return
        self.refresh_bank_list()
        self._promote_path(key)
        if self.selected_path() == key:
            self._on_item_clicked(self.bank_list.currentItem())
        self.status_message.emit(f"已恢复题库「{name}」")

    # ---------------- 题库信息 ----------------

    def update_bank_info(self, bank):
        if not bank:
            self.bank_name_label.setText("未选择题库")
            self.total_questions_label.setText("共 0 题")
            self.single_choice_label.setText("单选 0")
            self.multiple_choice_label.setText("多选 0")
            self.true_false_label.setText("判断 0")
            self.fill_blank_label.setText("填空 0")
            return
        counts = {"单选题": 0, "多选题": 0, "判断题": 0, "填空题": 0}
        for q in bank.questions:
            key = q.question_type.value if hasattr(q.question_type, 'value') else str(q.question_type)
            if key in counts:
                counts[key] += 1

        self.bank_name_label.setText(bank.name)
        self.total_questions_label.setText(f"共 {len(bank)} 题")
        self.single_choice_label.setText(f"单选 {counts['单选题']}")
        self.multiple_choice_label.setText(f"多选 {counts['多选题']}")
        self.true_false_label.setText(f"判断 {counts['判断题']}")
        self.fill_blank_label.setText(f"填空 {counts['填空题']}")

    def update_import_enabled(self, enabled: bool):
        """练习中禁用导入，避免切换题库打断当前练习"""
        if hasattr(self, "import_btn"):
            self.import_btn.setEnabled(enabled)

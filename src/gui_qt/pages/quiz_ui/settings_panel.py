"""练习设置面板（首页主卡片）

布局：
- 左卡片：学习模式（分段选择 + 说明）、练习设置（方式 / 顺序 / 数量 / 限时 / 错题本）、
  计分与筛选、开始练习 / 历史进度
- 右卡片：题目子集（从当前题库勾选题目保存为子集，双击开练）

三组下拉框（study/practice/sort_mode_combo）仍保留为数据源与兼容接口，
界面上由分段选择器（SegmentedControl）呈现并双向同步。
只负责收集设置与发出信号，不直接操作 MainWindow。
"""
import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
                             QLabel, QPushButton, QComboBox, QSpinBox, QCheckBox,
                             QListWidget, QListWidgetItem, QMenu,
                             QMessageBox, QInputDialog, QFrame)
from PySide6.QtGui import QCursor

from toolbox.quiz.models import QuestionType
from toolbox.quiz.practice_session import (DEFAULT_TOTAL_SCORE_CAP, MIN_TOTAL_SCORE_CAP,
                                MAX_TOTAL_SCORE_CAP)
from .segmented import SegmentedControl

logger = logging.getLogger("quiz.settings_panel")

USER_ROLE = Qt.ItemDataRole.UserRole

STUDY_MODES = ["答题模式", "摸题模式", "背题模式", "考试模式"]
PRACTICE_MODES = ["顺序练习", "随机练习", "按数量练习", "错题本模式"]
SORT_MODES = ["原始顺序", "乱序", "按题型"]

STUDY_HINTS = {
    "答题模式": "做完整套题后统一查看结果，适合自测。",
    "摸题模式": "选择后立即判定对错，边做边学。",
    "背题模式": "直接显示答案与解析，快速记忆。",
    "考试模式": "限时模拟考试，交卷后生成成绩。",
}


class SettingsPanel(QWidget):
    """练习设置面板"""

    # ---- 对外信号 ----
    practice_requested = Signal()                 # 开始练习
    subset_practice_requested = Signal(object)    # 子集 -> 开练
    pick_questions_requested = Signal()           # 从当前题库勾选题目
    subset_edit_requested = Signal(object)        # 编辑子集的题目
    resume_requested = Signal()
    history_requested = Signal()
    save_requested = Signal()
    mode_changed = Signal()
    clear_wrong_requested = Signal()              # 清空当前题库错题本

    def __init__(self, subset_manager, parent=None):
        super().__init__(parent)
        self.subsets = subset_manager
        self.init_ui()

    # ---------------- UI ----------------

    @staticmethod
    def _field_label(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setProperty("role", "fieldLabel")
        lab.setFixedWidth(60)
        lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return lab

    @staticmethod
    def _divider() -> QFrame:
        line = QFrame()
        line.setObjectName("Divider")
        line.setFixedHeight(1)
        return line

    def _make_segment(self, combo: QComboBox, options, tooltips=None) -> SegmentedControl:
        seg = SegmentedControl()
        for i, text in enumerate(options):
            seg.add_option(text, tooltips[i] if tooltips else None)
        seg.set_current_text(combo.currentText())
        # 分段点击 -> 组合框；组合框程序变更 -> 分段选中态
        seg.changed.connect(combo.setCurrentText)
        combo.currentTextChanged.connect(seg.set_current_text)
        return seg

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        # ---- 数据源组合框（隐藏，界面用分段选择器展示） ----
        self.study_mode_combo = QComboBox(self)
        self.study_mode_combo.addItems(STUDY_MODES)
        self.study_mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self.study_mode_combo.hide()

        self.practice_mode_combo = QComboBox(self)
        self.practice_mode_combo.addItems(PRACTICE_MODES)
        self.practice_mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self.practice_mode_combo.hide()

        self.sort_mode_combo = QComboBox(self)
        self.sort_mode_combo.addItems(SORT_MODES)
        self.sort_mode_combo.currentTextChanged.connect(self._on_mode_changed)
        self.sort_mode_combo.hide()

        # ================= 左卡片：练习设置 =================
        left = QFrame()
        left.setObjectName("Card")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(16, 14, 16, 14)
        ll.setSpacing(0)

        # ---- 学习模式 ----
        sec1 = QLabel("学习模式")
        sec1.setProperty("role", "sectionTitle")
        ll.addWidget(sec1)
        ll.addSpacing(10)
        self.study_seg = self._make_segment(
            self.study_mode_combo, STUDY_MODES,
            [STUDY_HINTS[m] for m in STUDY_MODES])
        ll.addWidget(self.study_seg)
        ll.addSpacing(8)
        self.study_mode_hint = QLabel("")
        self.study_mode_hint.setProperty("role", "muted")
        self.study_mode_hint.setWordWrap(True)
        ll.addWidget(self.study_mode_hint)

        ll.addSpacing(12)
        ll.addWidget(self._divider())
        ll.addSpacing(10)

        # ---- 练习设置 ----
        sec2 = QLabel("练习设置")
        sec2.setProperty("role", "sectionTitle")
        ll.addWidget(sec2)
        ll.addSpacing(12)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        grid.addWidget(self._field_label("练习方式"), 0, 0)
        self.practice_seg = self._make_segment(
            self.practice_mode_combo, PRACTICE_MODES,
            ["按题库顺序练习", "随机打乱顺序练习", "只练习指定数量", "只练习错题本中的题目"])
        grid.addWidget(self.practice_seg, 0, 1)

        grid.addWidget(self._field_label("题目顺序"), 1, 0)
        self.sort_seg = self._make_segment(
            self.sort_mode_combo, SORT_MODES,
            ["保持题库原始顺序", "打乱题目顺序", "按题型归类排序"])
        grid.addWidget(self.sort_seg, 1, 1)

        # 题目数量（按数量练习 / 错题本模式）
        self.count_row = QWidget()
        cr = QHBoxLayout(self.count_row)
        cr.setContentsMargins(0, 0, 0, 0)
        cr.setSpacing(12)
        cr.addWidget(self._field_label("题目数量"))
        self.count_spin = QSpinBox()
        self.count_spin.setMinimum(1)
        self.count_spin.setMaximum(1000)
        self.count_spin.setValue(10)
        self.count_spin.setSuffix(" 题")
        self.count_spin.setFixedWidth(112)
        cr.addWidget(self.count_spin)
        cr.addStretch()
        grid.addWidget(self.count_row, 2, 0, 1, 2)

        # 考试限时（仅考试模式）
        self.timer_row = QWidget()
        tr = QHBoxLayout(self.timer_row)
        tr.setContentsMargins(0, 0, 0, 0)
        tr.setSpacing(10)
        tr.addWidget(self._field_label("考试限时"))
        self.enable_timer_checkbox = QCheckBox("启用倒计时")
        self.enable_timer_checkbox.setChecked(False)
        self.enable_timer_checkbox.stateChanged.connect(self._on_timer_toggled)
        tr.addWidget(self.enable_timer_checkbox)
        self.timer_spin = QSpinBox()
        self.timer_spin.setMinimum(20)
        self.timer_spin.setMaximum(900)
        self.timer_spin.setValue(60)
        self.timer_spin.setSuffix(" 分钟")
        self.timer_spin.setFixedWidth(118)
        self.timer_spin.setEnabled(False)
        tr.addWidget(self.timer_spin)
        tr.addStretch()
        grid.addWidget(self.timer_row, 3, 0, 1, 2)

        # 错题本信息（仅错题本模式可见）
        self.wrong_group = QFrame()
        self.wrong_group.setObjectName("WrongCard")
        wl = QHBoxLayout(self.wrong_group)
        wl.setContentsMargins(12, 9, 12, 9)
        wl.setSpacing(10)
        self.wrong_info_label = QLabel("错题：-- 题")
        wl.addWidget(self.wrong_info_label)
        wl.addStretch()
        self.clear_wrong_btn = QPushButton("清空错题本")
        self.clear_wrong_btn.setProperty("variant", "danger")
        self.clear_wrong_btn.setProperty("compact", True)
        self.clear_wrong_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.clear_wrong_btn.setToolTip("清空当前账户在该题库下的错题记录")
        self.clear_wrong_btn.clicked.connect(self.clear_wrong_requested.emit)
        wl.addWidget(self.clear_wrong_btn)
        self.wrong_group.setVisible(False)
        grid.addWidget(self.wrong_group, 4, 0, 1, 2)

        ll.addLayout(grid)

        ll.addSpacing(12)
        ll.addWidget(self._divider())
        ll.addSpacing(10)

        # ---- 计分与筛选 ----
        sec3 = QLabel("计分与筛选")
        sec3.setProperty("role", "sectionTitle")
        ll.addWidget(sec3)
        ll.addSpacing(12)

        grid2 = QGridLayout()
        grid2.setContentsMargins(0, 0, 0, 0)
        grid2.setHorizontalSpacing(12)
        grid2.setVerticalSpacing(8)
        grid2.setColumnStretch(1, 1)

        score_row = QWidget()
        sr = QHBoxLayout(score_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.setSpacing(12)
        sr.addWidget(self._field_label("总分上限"))
        self.total_score_spin = QSpinBox()
        self.total_score_spin.setMinimum(MIN_TOTAL_SCORE_CAP)
        self.total_score_spin.setMaximum(MAX_TOTAL_SCORE_CAP)
        self.total_score_spin.setValue(DEFAULT_TOTAL_SCORE_CAP)
        self.total_score_spin.setSuffix(" 分")
        self.total_score_spin.setFixedWidth(112)
        self.total_score_spin.setToolTip(
            "本次练习的满分。未单独设置分值的题目将平分剩余分数；\n"
            "若单题分值之和超过上限，会自动等比缩放防止溢出。")
        sr.addWidget(self.total_score_spin)
        score_hint = QLabel("未设分值的题目自动平分")
        score_hint.setProperty("role", "muted")
        sr.addWidget(score_hint)
        sr.addStretch()
        grid2.addWidget(score_row, 0, 0, 1, 2)

        self.type_filter_check = QCheckBox("按题型筛选")
        self.type_filter_check.setChecked(False)
        self.type_filter_check.setToolTip("不勾选则练习全部题型")
        self.type_filter_check.toggled.connect(self._on_type_filter_toggled)
        grid2.addWidget(self.type_filter_check, 1, 0, 1, 2)

        types_row = QWidget()
        tr2 = QHBoxLayout(types_row)
        tr2.setContentsMargins(0, 0, 0, 0)
        tr2.setSpacing(16)
        self.type_single = QCheckBox("单选题")
        self.type_multiple = QCheckBox("多选题")
        self.type_tf = QCheckBox("判断题")
        self.type_fill = QCheckBox("填空题")
        for cb in (self.type_single, self.type_multiple, self.type_tf, self.type_fill):
            cb.setChecked(True)
            cb.stateChanged.connect(self._on_type_changed)
            tr2.addWidget(cb)
        tr2.addStretch()
        grid2.addWidget(types_row, 2, 0, 1, 2)

        self.type_hint = QLabel("")
        self.type_hint.setProperty("role", "error")
        self.type_hint.setWordWrap(True)
        grid2.addWidget(self.type_hint, 3, 0, 1, 2)

        ll.addLayout(grid2)
        ll.addStretch(1)

        # ---- 操作按钮 ----
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.start_practice_btn = QPushButton("开始练习")
        self.start_practice_btn.setProperty("variant", "primary")
        self.start_practice_btn.setMinimumHeight(36)
        self.start_practice_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.start_practice_btn.setToolTip("使用当前设置开始练习（也可双击左侧题库直接开始）")
        self.start_practice_btn.clicked.connect(self.practice_requested.emit)
        actions.addWidget(self.start_practice_btn, 3)

        self.history_btn = QPushButton("历史进度")
        self.history_btn.setMinimumHeight(36)
        self.history_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.history_btn.setToolTip("查看该题库的练习记录，选择一条恢复")
        self.history_btn.clicked.connect(self.history_requested.emit)
        actions.addWidget(self.history_btn, 2)

        ll.addSpacing(12)
        ll.addLayout(actions)
        root.addWidget(left, 1)

        # ================= 右卡片：题目子集 =================
        right = QFrame()
        right.setObjectName("Card")
        self.subset_card = right
        rl = QVBoxLayout(right)
        rl.setContentsMargins(16, 14, 16, 14)
        rl.setSpacing(8)

        sub_title = QLabel("题目子集")
        sub_title.setProperty("role", "sectionTitle")
        rl.addWidget(sub_title)
        sub_desc = QLabel("从当前题库勾选部分题目，保存成一组随时练")
        sub_desc.setProperty("role", "muted")
        sub_desc.setWordWrap(True)
        rl.addWidget(sub_desc)

        self.pick_questions_btn = QPushButton("＋ 从当前题库选题")
        self.pick_questions_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.pick_questions_btn.setToolTip("勾选已有题目，保存为一个子集（不改动原题库）")
        self.pick_questions_btn.clicked.connect(self.pick_questions_requested.emit)
        rl.addWidget(self.pick_questions_btn)

        self.subset_list = QListWidget()
        self.subset_list.setToolTip("双击子集即可开始练习；右键可重命名 / 编辑题目 / 删除")
        self.subset_list.setMinimumHeight(140)
        self.subset_list.setWordWrap(False)
        self.subset_list.itemDoubleClicked.connect(self._on_subset_double_clicked)
        self.subset_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.subset_list.customContextMenuRequested.connect(self._show_subset_menu)
        rl.addWidget(self.subset_list, 1)

        hint = QLabel("子集只记录题目编号，与原题库共享进度；双击即可开练。")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        rl.addWidget(hint)

        # 初始可见性 / 题型显隐
        self._sync_visibility()
        self._on_type_filter_toggled(False)

    # ---------------- 回调 ----------------

    def _sync_visibility(self):
        study = self.study_mode_combo.currentText()
        practice = self.practice_mode_combo.currentText()
        self.study_mode_hint.setText(STUDY_HINTS.get(study, ""))
        self.wrong_group.setVisible(practice == "错题本模式")
        self.count_row.setVisible(practice in ("按数量练习", "错题本模式"))
        self.timer_row.setVisible(study == "考试模式")

    def _on_mode_changed(self, *_):
        self._sync_visibility()
        self.mode_changed.emit()

    def set_wrong_book_info(self, count, bank_name=""):
        """由 MainWindow 调用，刷新错题本数量显示。count=None 表示无题库。"""
        label = getattr(self, 'wrong_info_label', None)
        btn = getattr(self, 'clear_wrong_btn', None)
        if label is None:
            return
        if count is None:
            label.setText("错题：请先选择题库")
            if btn is not None:
                btn.setEnabled(False)
            return
        name = f"（{bank_name}）" if bank_name else ""
        label.setText(f"错题：<b>{count}</b> 题{name}")
        if btn is not None:
            btn.setEnabled(count > 0)

    def is_wrong_mode(self):
        return self.practice_mode_combo.currentText() == "错题本模式"

    def _on_type_filter_toggled(self, checked: bool):
        """「按题型筛选」开关：未勾选 = 全部题型，隐藏复选框"""
        for w in (self.type_single, self.type_multiple, self.type_tf, self.type_fill):
            w.setVisible(checked)
        if checked:
            self._on_type_changed()
        else:
            self.type_hint.setText("")
            self.type_hint.setVisible(False)
            btn = getattr(self, 'start_practice_btn', None)
            if btn is not None:   # init_ui 构造期按钮尚未创建
                btn.setEnabled(True)
        self.mode_changed.emit()

    def _types_checked(self) -> bool:
        return any(cb.isChecked() for cb in
                   (self.type_single, self.type_multiple, self.type_tf, self.type_fill))

    def _on_type_changed(self, *_):
        """题型至少选一：全不选时禁用开始按钮并提示"""
        if not getattr(self, 'type_filter_check', None) \
                or not self.type_filter_check.isChecked():
            return
        any_checked = self._types_checked()
        self.type_hint.setText("" if any_checked else "请至少选择一种题型再开始练习。")
        self.type_hint.setVisible(bool(self.type_hint.text()))
        btn = getattr(self, 'start_practice_btn', None)
        if btn is not None:
            btn.setEnabled(any_checked)
        self.mode_changed.emit()

    def _on_timer_toggled(self, state):
        self.timer_spin.setEnabled(bool(state))

    def types_valid(self) -> bool:
        """当前题型筛选是否有效（未开启筛选或至少勾选一种）"""
        return self.get_selected_types() != []

    # ---------------- 取值 ----------------

    def get_study_mode_text(self):
        return self.study_mode_combo.currentText()

    def get_practice_mode_text(self):
        return self.practice_mode_combo.currentText()

    def get_sort_mode_text(self):
        return self.sort_mode_combo.currentText()

    def get_count(self):
        return self.count_spin.value()

    def is_timer_enabled(self):
        return self.enable_timer_checkbox.isChecked()

    def get_timer_minutes(self):
        return self.timer_spin.value()

    def get_total_score_cap(self):
        """本次练习的总分上限。"""
        return self.total_score_spin.value()

    def get_selected_types(self):
        """未勾选「按题型筛选」时返回 None（= 全部题型）。"""
        if not self.type_filter_check.isChecked():
            return None
        types = []
        if self.type_single.isChecked():
            types.append(QuestionType.SINGLE_CHOICE)
        if self.type_multiple.isChecked():
            types.append(QuestionType.MULTIPLE_CHOICE)
        if self.type_tf.isChecked():
            types.append(QuestionType.TRUE_FALSE)
        if self.type_fill.isChecked():
            types.append(QuestionType.FILL_BLANK)
        return types

    # ---------------- 子集 ----------------

    def refresh_subsets(self, bank_path=None):
        """刷新子集列表"""
        self.subset_list.clear()
        for s in self.subsets.list_for_bank(bank_path):
            item = QListWidgetItem(f"{s.name}（{len(s.question_ids)} 题）")
            item.setData(USER_ROLE, s.id)
            item.setToolTip(f"创建于 {s.created_at[:19].replace('T', ' ')}"
                            + (f"\n最近练习 {s.last_practiced_at[:19].replace('T', ' ')}"
                               if s.last_practiced_at else ""))
            self.subset_list.addItem(item)

    def _subset_at(self, pos=None):
        item = (self.subset_list.itemAt(pos) if pos is not None
                else self.subset_list.currentItem())
        if item is None:
            return None, None
        return item, self.subsets.get(item.data(USER_ROLE))

    def _on_subset_double_clicked(self, item):
        subset = self.subsets.get(item.data(USER_ROLE)) if item is not None else None
        if subset is None:
            return
        self.subset_practice_requested.emit(subset)

    def _show_subset_menu(self, pos):
        item, subset = self._subset_at(pos)
        if subset is None:
            return
        self.subset_list.setCurrentItem(item)

        menu = QMenu(self)
        act_practice = menu.addAction("开始练习该子集")
        menu.addSeparator()
        act_edit = menu.addAction("编辑子集的题目…")
        act_rename = menu.addAction("重命名子集")
        menu.addSeparator()
        act_delete = menu.addAction("删除子集")

        action = menu.exec(self.subset_list.mapToGlobal(pos))
        if action is None:
            return

        try:
            if action == act_practice:
                self.subset_practice_requested.emit(subset)
            elif action == act_edit:
                self.subset_edit_requested.emit(subset)
            elif action == act_rename:
                self.rename_subset(subset)
            elif action == act_delete:
                self.delete_subset(subset)
        except Exception as e:
            logger.exception("子集右键菜单操作失败")
            QMessageBox.critical(self, "错误", f"操作失败: {e}")

    def rename_subset(self, subset):
        new_name, ok = QInputDialog.getText(
            self, "重命名子集", "请输入新的子集名称：", text=subset.name)
        if not ok:
            return
        if self.subsets.rename(subset.id, new_name):
            self.refresh_subsets(subset.bank_key)
        else:
            QMessageBox.warning(self, "提示", f"子集名 '{new_name}' 已存在或无效！")

    def delete_subset(self, subset):
        reply = QMessageBox.question(
            self, "确认删除",
            f"删除子集 '{subset.name}' 吗？\n\n只删除子集本身，原题库的题目不受影响。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.subsets.delete(subset.id)
        self.refresh_subsets(subset.bank_key)

    # ---------------- 状态 ----------------

    def set_practice_running(self, running: bool):
        """练习中禁用会打断练习的设置项（首页练习中已隐藏，保留接口）"""
        self.start_practice_btn.setEnabled(not running)

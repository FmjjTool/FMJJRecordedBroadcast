"""定时任务管理页：集中查看 / 设置 / 删除本软件注册的 Windows 计划任务。

- 列表：腾讯文档监控 / 网媒账号追踪 / 音乐账号追踪 / 网盘备份 / 站点访问统计 /
  粉丝群快照 / 作品增量 / 微博超话采集 / 抖音指数快照 / 网易云乐迷团统计
- 每行：计划（本页统一维护）、安装状态、下次运行（schtasks）、设置 / 删除
- 顶部：刷新 / 全部删除
计划的模式、时间与间隔统一在本页「设置」对话框修改并安装，功能页不再单独提供定时设置；
每天可配置多个时间点（可增删），并可与按间隔循环同时启用；时间使用 24 小时制原生时间输入。
"""

from collections import deque
from copy import deepcopy
from threading import Event
import time

from PySide6.QtCore import QEvent, QTime, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLayout, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox,
    QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout, QWidget)

from gui_qt import table_columns, table_sort, theme
from gui_qt.common import run_bg
from gui_qt.pages.base import BasePage

_COLS = ["任务", "用途", "计划", "状态", "下次运行", "上次采集", "操作"]
_TASK_CACHE = {"tasks": None, "refreshed_at": 0.0}
_RESULT_TEXT = {
    "success": "成功", "partial": "部分成功", "failed": "失败",
    "skipped": "跳过", "cancelled": "已取消", "busy": "未执行",
    "running": "执行中", "stale": "上次未完成",
}
_RESULT_COLOR = {
    "success": "success", "partial": "warning", "failed": "danger",
    "skipped": "muted", "cancelled": "warning", "busy": "warning",
    "running": "warning", "stale": "warning",
}


def _result_text(result) -> str:
    if not isinstance(result, dict):
        return "—"
    status = str(result.get("status") or "")
    text = _RESULT_TEXT.get(status, "未知")
    total = result.get("total")
    succeeded = result.get("succeeded")
    if status in ("success", "partial", "failed") and type(total) is int and total > 0:
        text += f" {succeeded if type(succeeded) is int else 0}/{total}"
    when = _short_datetime(result.get("finished_at") or result.get("started_at"))
    if when:
        text += "\n" + when
    return text


def _short_datetime(value) -> str:
    text = str(value or "")
    if len(text) >= 16 and text[4] in ("/", "-") and text[10] in (" ", "T"):
        return text[5:16]
    return text


def _result_tooltip(result) -> str:
    if not isinstance(result, dict):
        return "暂无采集结果"
    lines = [f"状态：{_RESULT_TEXT.get(str(result.get('status')), '未知')}",
             str(result.get("summary") or "无摘要")]
    failures = result.get("failures")
    if isinstance(failures, list) and failures:
        lines.append("失败原因：")
        for item in failures[:20]:
            if isinstance(item, dict):
                name = str(item.get("name") or "对象")
                reason = str(item.get("reason") or "执行失败")
                lines.append(f"· {name}：{reason}")
    started = result.get("started_at")
    finished = result.get("finished_at")
    if started:
        lines.append(f"开始：{started}")
    if finished:
        lines.append(f"结束：{finished}")
    return "\n".join(lines)


class _ScheduleDialog(QDialog):
    """统一修改某个任务的功能：每天定时（多时间点）与按间隔循环可同时启用。"""

    def __init__(self, parent, task, schedule=None):
        super().__init__(parent)
        from toolbox import task_center
        self._task_id = task["id"]
        self._schedule = (schedule if schedule is not None
                          else task_center.get_schedule(task["id"]))
        self._max_times = max(1, int(self._schedule.get("max_times") or 6))
        self.setWindowTitle(f"计划设置 · {task['label']}")
        self.setProperty("windowSurface", True)
        self.setMinimumSize(420, 320)
        self.setStyleSheet(
            "QLabel#scheduleCollectionError, QLabel#scheduleError "
            "{ color: palette(bright-text); font-size: 11px; }"
            "QTimeEdit#scheduleTimeEdit { background: palette(base); color: palette(text); "
            "border: 1px solid palette(mid); border-radius: 6px; padding: 3px 6px; }"
            "QTimeEdit#scheduleTimeEdit:hover { border-color: palette(dark); }"
            "QTimeEdit#scheduleTimeEdit:focus { border: 1px solid palette(highlight); "
            "background: palette(base); }"
            "QTimeEdit#scheduleTimeEdit:disabled { background: palette(alternate-base); "
            "color: palette(placeholder-text); border-color: palette(shadow); }"
            "QListWidget#scheduleTargets[invalid=\"true\"] { border: 1px solid palette(bright-text); }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget(self.scroll)
        form = QFormLayout(content)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll, 1)

        mode = str(self._schedule.get("mode") or "daily")
        times = [str(value or "").strip() for value in (self._schedule.get("times") or [])]
        if not times:
            times = [str(self._schedule.get("time") or "09:00").strip()]
            times.extend(str(value or "").strip()
                         for value in (self._schedule.get("extra_times") or []))
        times = [value for value in times if value][:self._max_times] or ["09:00"]

        self.daily_check = QCheckBox("每天定时", self)
        self.daily_check.setChecked(mode in ("daily", "both"))
        self.daily_check.setToolTip("按下方时间点每天定时执行；可与按间隔循环同时启用")

        self.time_rows: list[dict] = []
        self.times_holder = QWidget(self)
        self.times_layout = QVBoxLayout(self.times_holder)
        self.times_layout.setContentsMargins(0, 0, 0, 0)
        self.times_layout.setSpacing(6)
        self.add_time_btn = QPushButton("添加时间", self)
        self.add_time_btn.setToolTip(f"添加一个每天采集时间点（最多 {self._max_times} 个）")
        self.add_time_btn.clicked.connect(self._add_time_point)
        for value in times:
            self._add_time_row(value)
        times_holder = QWidget(self)
        times_column = QVBoxLayout(times_holder)
        times_column.setContentsMargins(0, 0, 0, 0)
        times_column.setSpacing(6)
        times_column.addWidget(self.times_holder)
        add_row = QHBoxLayout()
        add_row.setSpacing(6)
        add_row.addWidget(self.add_time_btn)
        add_row.addStretch(1)
        times_column.addLayout(add_row)

        self.interval_check = QCheckBox("按间隔循环", self)
        self.interval_check.setChecked(mode in ("interval", "both"))
        self.interval_check.setToolTip("按固定间隔循环执行；可与每天定时同时启用")
        self.interval_spin = QSpinBox(self)
        self.interval_spin.setFocusPolicy(Qt.StrongFocus)
        self.interval_spin.setRange(1, 1439)
        self.interval_spin.setSuffix(" 分钟")
        self.interval_spin.setValue(int(self._schedule.get("interval") or 30))
        self.interval_spin.setToolTip("1 ~ 1439 分钟；24 小时循环请改用每天定时")

        form.addRow("", self.daily_check)
        form.addRow("每天时间点", times_holder)
        form.addRow("", self.interval_check)
        form.addRow("循环间隔", self.interval_spin)
        self.schedule_error = QLabel(self)
        self.schedule_error.setObjectName("scheduleError")
        self.schedule_error.setWordWrap(True)
        self.schedule_error.hide()
        form.addRow("", self.schedule_error)

        self._collection_fields = {}
        self._collection_required = set()
        collection = self._schedule.get("collection") or {}
        collection_values = collection.get("values") or {}
        for definition in collection.get("fields") or []:
            self._add_collection_field(form, definition, collection_values)
        self.collection_error = QLabel(self)
        self.collection_error.setObjectName("scheduleCollectionError")
        self.collection_error.setWordWrap(True)
        self.collection_error.hide()
        if self._collection_fields:
            form.addRow("", self.collection_error)
            required_hint = QLabel("* 为必填；仅执行勾选的采集内容或对象。", self)
            required_hint.setProperty("role", "caption")
            required_hint.setWordWrap(True)
            form.addRow("", required_hint)
        if collection.get("hint"):
            collection_hint = QLabel(str(collection["hint"]), self)
            collection_hint.setWordWrap(True)
            form.addRow("", collection_hint)

        hint = QLabel("保存后立即注册 / 更新 Windows 计划任务；关闭软件也会按计划执行。", self)
        hint.setWordWrap(True)
        hint.setProperty("role", "caption")
        form.addRow(hint)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self)
        self.buttons.setLayoutDirection(Qt.RightToLeft)
        self.buttons.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.buttons.button(QDialogButtonBox.Ok).setText("保存并安装")
        self.buttons.button(QDialogButtonBox.Ok).setProperty("variant", "primary")
        self.buttons.button(QDialogButtonBox.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons, 0, Qt.AlignRight | Qt.AlignAbsolute)

        self.daily_check.toggled.connect(self._on_schedule_toggled)
        self.interval_check.toggled.connect(self._on_schedule_toggled)
        self._sync_mode()
        available = self.screen().availableGeometry()
        self.resize(min(720, available.width() - 32),
                    min(680 if self._collection_fields else 560,
                        available.height() - 32))
        self._initial_state = (self.values(), self.collection_values())

    def _add_collection_field(self, form, definition, values):
        """只渲染任务中心提供的字段表，不维护第二份默认值与采集规则。"""
        name = str(definition.get("name") or "")
        kind = definition.get("type")
        if not name or kind not in {"multiselect", "int", "select"}:
            return
        value = values.get(name, definition.get("default"))
        required = bool(definition.get("required", name == "targets"))
        label = str(definition.get("label") or name) + (" *" if required else "")
        if required:
            self._collection_required.add(name)
        if kind == "multiselect":
            control = QListWidget(self)
            control.setObjectName("scheduleTargets")
            control.setMinimumHeight(96)
            control.setMaximumHeight(176)
            control.setSelectionMode(QAbstractItemView.NoSelection)
            control.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            control.setTextElideMode(Qt.ElideRight)
            selected = {str(item) for item in value or []}
            choices = list(definition.get("choices") or [])
            known = {str(item.get("value")) for item in choices}
            choices.extend({"value": item, "label": f"{item}（已订阅）"}
                           for item in value or [] if str(item) not in known)
            for choice in choices:
                item_value = str(choice.get("value") or "")
                if not item_value:
                    continue
                text = str(choice.get("label") or item_value)
                item = QListWidgetItem(text, control)
                item.setData(Qt.UserRole, item_value)
                item.setToolTip(text)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked if item_value in selected else Qt.Unchecked)
            control.itemChanged.connect(self._clear_collection_error)
            if not control.count():
                empty = QLabel(str(definition.get("empty_hint") or
                                   "尚无可选对象，请先在对应采集页保存一次结果。"), self)
                empty.setWordWrap(True)
                empty.setProperty("role", "caption")
                holder = QWidget(self)
                column = QVBoxLayout(holder)
                column.setContentsMargins(0, 0, 0, 0)
                column.setSpacing(4)
                column.addWidget(control)
                column.addWidget(empty)
                form.addRow(label, holder)
            else:
                form.addRow(label, control)
        elif kind == "int":
            control = QSpinBox(self)
            control.setFocusPolicy(Qt.StrongFocus)
            control.setRange(int(definition["min"]), int(definition["max"]))
            if value is not None:
                control.setValue(int(value))
            if definition.get("suffix"):
                control.setSuffix(str(definition["suffix"]))
            form.addRow(label, control)
        else:
            control = QComboBox(self)
            control.setMinimumWidth(140)
            control.setFocusPolicy(Qt.StrongFocus)
            control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            control.setMinimumContentsLength(8)
            for choice in definition.get("choices") or []:
                control.addItem(str(choice.get("label") or choice.get("value")),
                                choice.get("value"))
            control.setCurrentIndex(max(0, control.findData(value)))
            form.addRow(label, control)
        control.setProperty("collectionLabel", str(definition.get("label") or "采集对象"))
        self._collection_fields[name] = (kind, control)

    def _clear_collection_error(self, *_args):
        self.collection_error.clear()
        self.collection_error.hide()
        for kind, control in self._collection_fields.values():
            if kind == "multiselect" and control.property("invalid"):
                control.setProperty("invalid", False)
                control.style().unpolish(control)
                control.style().polish(control)

    def collection_values(self):
        if not self._collection_fields:
            return None
        values = {}
        for name, (kind, control) in self._collection_fields.items():
            if kind == "multiselect":
                values[name] = [control.item(index).data(Qt.UserRole)
                                for index in range(control.count())
                                if control.item(index).checkState() == Qt.Checked]
            elif kind == "int":
                values[name] = control.value()
            else:
                values[name] = control.currentData()
        return values

    def _parse_time(self, value) -> QTime:
        parsed = QTime.fromString(str(value or "").strip(), "HH:mm")
        return parsed if parsed.isValid() else QTime(9, 0)

    def _add_time_row(self, value):
        row_widget = QWidget(self.times_holder)
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        edit = QTimeEdit(row_widget)
        edit.setObjectName("scheduleTimeEdit")
        edit.setDisplayFormat("HH:mm")
        edit.setFixedWidth(96)
        edit.setTime(self._parse_time(value))
        edit.timeChanged.connect(self._clear_schedule_error)
        remove = QPushButton("删除", row_widget)
        remove.setToolTip("删除这个每天时间点")
        remove.clicked.connect(lambda _=False, target=edit: self._remove_time_row(target))
        row.addWidget(edit)
        row.addWidget(remove)
        row.addStretch(1)
        self.times_layout.addWidget(row_widget)
        self.time_rows.append({"edit": edit, "remove": remove, "widget": row_widget})
        return edit

    def _remove_time_row(self, edit):
        if len(self.time_rows) <= 1:
            return
        entry = next((item for item in self.time_rows if item["edit"] is edit), None)
        if entry is None:
            return
        self.time_rows.remove(entry)
        self.times_layout.removeWidget(entry["widget"])
        entry["widget"].deleteLater()
        self._clear_schedule_error()
        self._sync_mode()

    def _add_time_point(self):
        if len(self.time_rows) >= self._max_times:
            return
        used = {entry["edit"].time().toString("HH:mm") for entry in self.time_rows}
        last = self.time_rows[-1]["edit"].time() if self.time_rows else QTime(9, 0)
        candidate = last
        for offset in range(1, 24):
            trial = last.addSecs(3600 * offset)
            if trial.toString("HH:mm") not in used:
                candidate = trial
                break
        edit = self._add_time_row(candidate.toString("HH:mm"))
        self._clear_schedule_error()
        self._sync_mode()
        edit.setFocus()

    def _clear_schedule_error(self, *_args):
        if hasattr(self, "schedule_error"):
            self.schedule_error.clear()
            self.schedule_error.hide()

    def _on_schedule_toggled(self, *_args):
        self._clear_schedule_error()
        self._sync_mode()

    def _sync_mode(self):
        daily = self.daily_check.isChecked()
        interval = self.interval_check.isChecked()
        self.add_time_btn.setEnabled(daily and len(self.time_rows) < self._max_times)
        for entry in self.time_rows:
            entry["edit"].setEnabled(daily)
            entry["remove"].setEnabled(daily and len(self.time_rows) > 1)
        self.interval_spin.setEnabled(interval)

    def _schedule_times(self) -> list[str]:
        return [entry["edit"].time().toString("HH:mm") for entry in self.time_rows]

    def values(self) -> tuple[str, str, int, list[str]]:
        daily = self.daily_check.isChecked()
        interval = self.interval_check.isChecked()
        if daily and interval:
            mode = "both"
        elif interval:
            mode = "interval"
        else:
            mode = "daily"
        times = sorted(dict.fromkeys(self._schedule_times())) or ["09:00"]
        return (mode, times[0], int(self.interval_spin.value()), times[1:])

    def accept(self):
        if not self.daily_check.isChecked() and not self.interval_check.isChecked():
            self.schedule_error.setText("请至少启用每天定时或按间隔循环。")
            self.schedule_error.show()
            self.scroll.ensureWidgetVisible(self.schedule_error)
            return
        raw_times = self._schedule_times()
        if len(set(raw_times)) != len(raw_times):
            self.schedule_error.setText("每天时间点存在重复，请调整后再保存。")
            self.schedule_error.show()
            self.scroll.ensureWidgetVisible(self.schedule_error)
            return
        values = self.collection_values() or {}
        for name in self._collection_required:
            if not values.get(name):
                _kind, control = self._collection_fields[name]
                label = control.property("collectionLabel") or "采集对象"
                self.collection_error.setText(f"还差 1 项必填：请至少勾选一项{label}。")
                self.collection_error.show()
                control.setProperty("invalid", True)
                control.style().unpolish(control)
                control.style().polish(control)
                control.setFocus()
                self.scroll.ensureWidgetVisible(control)
                return
        # 时间由原生 24 小时时间输入产生，格式天然合法
        super().accept()

    def reject(self):
        if (self._collection_fields and
                (self.values(), self.collection_values()) != self._initial_state):
            box = QMessageBox(self)
            box.setWindowTitle("放弃修改")
            box.setText("放弃尚未保存的计划与采集设置修改？")
            box.addButton("放弃修改", QMessageBox.DestructiveRole)
            keep = box.addButton("继续编辑", QMessageBox.RejectRole)
            box.setDefaultButton(keep)
            box.setEscapeButton(keep)
            box.exec()
            if box.buttonRole(box.clickedButton()) != QMessageBox.DestructiveRole:
                return
        super().reject()


class _TaskProgress(QFrame):
    """在表格外展示本次测试，刷新或排序不会替换进度控件。"""

    def __init__(self):
        super().__init__()
        self.setProperty("variant", "subtle")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.mode = QLabel()
        self.mode.setTextFormat(Qt.PlainText)
        self.mode.setProperty("role", "sectionTitle")
        self.stage = QLabel()
        self.stage.setTextFormat(Qt.PlainText)
        self.stage.setWordWrap(True)
        self.elapsed = QLabel()
        self.cancel_button = QPushButton("取消采集")
        self.cancel_button.setToolTip("当前操作结束后停止，保留已保存的结果")
        self.cancel_button.clicked.connect(self._cancel)
        row.addWidget(self.mode)
        row.addWidget(self.stage, 1)
        row.addWidget(self.elapsed)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        layout.addWidget(self.bar)
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.hide()

    def start(self, task, quick):
        name = task["label"]
        if task["id"] == "tcdoc":
            name = "腾讯文档 · 快速测试" if quick else "腾讯文档 · 完整测试"
        self.mode.setText(name)
        self.bar.setAccessibleName(f"{name}当前阶段进度")
        self.started = time.monotonic()
        self.cancelled = Event()
        backup = task["id"] == "quark"
        self.cancel_button.setText("取消备份" if backup else "取消采集")
        # 每轮独立保存最新一帧，后台线程不接触界面，结束后的迟到进度不会串到下轮。
        initial = "正在准备备份" if backup else "正在准备采集"
        pending = self.pending = deque([(initial, 0, 0)], maxlen=1)
        self._tick()
        self.show()
        self.timer.start()
        return lambda label, done, total: pending.append((label, done, total)), self.cancelled.is_set

    def _tick(self):
        minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
        self.elapsed.setText(f"已用 {minutes:02d}:{seconds:02d}")
        if self.pending and not self.cancelled.is_set():
            label, done, total = self.pending.pop()
            self.stage.setText(f"{label} {done}/{total}" if total else label)
            self.bar.setRange(0, total)
            if total:
                self.bar.setValue(done)

    def _cancel(self):
        self.cancelled.set()
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("取消中…")
        self.stage.setText("正在等待当前操作结束，已保存的结果将保留")

    def finish(self):
        self.timer.stop()
        self.hide()


class TasksPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        card = QFrame()
        card.setProperty("variant", "card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(8, 8, 8, 8)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        bar.addWidget(refresh_btn)
        del_all_btn = QPushButton("全部删除")
        del_all_btn.setProperty("variant", "danger")
        del_all_btn.setToolTip("删除本软件注册的全部 Windows 计划任务")
        del_all_btn.clicked.connect(self._uninstall_all)
        bar.addWidget(del_all_btn)
        bar.addStretch(1)
        cv.addLayout(bar)

        hint = QLabel("由 Windows 计划任务执行，关闭软件也会按时运行；"
                      "计划统一在本页「设置」修改。")
        hint.setProperty("role", "caption")
        hint.setWordWrap(True)
        cv.addWidget(hint)
        self._testing: dict[str, _TaskProgress] = {}
        self._progress_area = QScrollArea()
        self._progress_area.setFrameShape(QFrame.NoFrame)
        self._progress_area.setWidgetResizable(True)
        self._progress_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        rows = QWidget()
        self._progress_list = QVBoxLayout(rows)
        self._progress_list.setContentsMargins(0, 0, 0, 0)
        self._progress_list.setSpacing(6)
        self._progress_list.setSizeConstraint(QLayout.SetMinAndMaxSize)
        self._progress_area.setWidget(rows)
        rows.installEventFilter(self)
        self._progress_area.hide()
        cv.addWidget(self._progress_area)

        self.table = QTableWidget(0, len(_COLS))
        self.table.setHorizontalHeaderLabels(_COLS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.verticalHeader().setDefaultSectionSize(max(48, self.table.fontMetrics().lineSpacing() * 2 + 8))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(False)
        table_columns.configure_table_columns(
            self.table,
            minimums={0: 115, 1: 80, 2: 190, 3: 78, 4: 105, 5: 110},
            fixed={6: 280},
            auto_fit=True,
            allow_horizontal_scroll=False)
        # 排序后按任务 ID 重建按钮，避免复用已被 Qt 安排销毁的单元格控件。
        self._sorter = table_sort.install_callback(
            self.table, lambda *_: self._render(), skip_columns=(6,), tri_state=True)
        self.table.cellClicked.connect(self._on_cell_clicked)
        cv.addWidget(self.table)
        v.addWidget(card, 1)

        self._tasks: list[dict] = []
        self._test_buttons: dict[str, QPushButton] = {}
        self._quick_buttons: dict[str, QPushButton] = {}
        self._refreshed_at = 0.0
        self._watching = False
        self._schedule_refresh = QTimer(self)
        self._schedule_refresh.setSingleShot(True)
        self._schedule_refresh.setTimerType(Qt.PreciseTimer)
        self._schedule_refresh.timeout.connect(self._refresh_if_visible)
        cached = _TASK_CACHE.get("tasks")
        if cached:
            self._tasks = [dict(item) for item in cached]
            self._refreshed_at = float(_TASK_CACHE.get("refreshed_at") or 0.0)
            self._render()
        if not cached or time.monotonic() - self._refreshed_at > 8:
            self.refresh()

    def has_active_tasks(self):
        return bool(self._testing)

    def on_show(self):
        self._watching = True
        if time.monotonic() - getattr(self, "_refreshed_at", 0) > 8:
            self.refresh()
        else:
            self._watch_schedule()

    def on_hide(self):
        self._watching = False
        self._schedule_refresh.stop()

    def _refresh_if_visible(self):
        if self._watching and self.isVisible():
            self.refresh()

    def _watch_schedule(self):
        """Recheck at the next trigger and while a task runs. Never launch a job here."""
        self._schedule_refresh.stop()
        if not self._watching:
            return
        now = time.time()
        delays = []
        for task in self._tasks:
            if (task.get("last_result") or {}).get("status") == "running":
                delays.append(10)
                break
            if not task.get("installed") or not isinstance(task.get("next_run"), str):
                continue
            try:
                stamp = task["next_run"].strip().replace("/", "-")
                fmt = "%Y-%m-%d %H:%M" if stamp.count(":") == 1 else "%Y-%m-%d %H:%M:%S"
                when = time.mktime(time.strptime(stamp, fmt))
            except (KeyError, TypeError, ValueError, OSError, OverflowError):
                continue
            if when >= now - 60:
                delays.append(max(5, when - now + 3))
        if delays:
            self._schedule_refresh.start(int(min(86400, min(delays)) * 1000))

    def on_theme_changed(self):
        self._render()

    # ---------- 数据刷新 ----------
    def refresh(self):
        if getattr(self, "_refreshing", False):
            return
        self._refreshing = True
        def work():
            from toolbox.task_center import list_tasks
            return list_tasks()

        def done(tasks, err):
            self._refreshing = False
            if getattr(self, "_refresh_after_test", False):
                self._refresh_after_test = False
                self.refresh()
                return
            if err:
                self.app.toast(f"读取定时任务失败：{err}", "error")
                return
            self._tasks = tasks or []
            self._refreshed_at = time.monotonic()
            _TASK_CACHE["tasks"] = [dict(item) for item in self._tasks]
            _TASK_CACHE["refreshed_at"] = self._refreshed_at
            self._render()
            if self._watching and self.isVisible():
                self._watch_schedule()

        run_bg(work, done)

    def _render(self):
        rows = self._tasks
        col = self._sorter.col
        if col >= 0:
            def key(task):
                installed = task.get("installed")
                status = "已安装" if installed is True else "未安装" if installed is False else "未知"
                cells = (task["label"], task["usage"], task["schedule"], status,
                         task["next_run"], _result_text(task.get("last_result")))
                return table_sort.sort_key(cells[col])
            rows = table_sort.sort_records(rows, key, self._sorter.ascending)
        self._test_buttons.clear()
        self._quick_buttons.clear()
        self.table.setRowCount(len(rows))
        for i, t in enumerate(rows):
            name_item = QTableWidgetItem(t["label"])
            name_item.setData(Qt.UserRole, t["id"])
            name_item.setToolTip(f"Windows 任务名：{t['task_name']}")
            self.table.setItem(i, 0, name_item)
            usage_item = QTableWidgetItem(t["usage"])
            usage_item.setToolTip(t["usage"])
            self.table.setItem(i, 1, usage_item)
            schedule_item = QTableWidgetItem(t["schedule"])
            schedule_item.setToolTip(t["schedule"])
            self.table.setItem(i, 2, schedule_item)
            installed = t.get("installed")
            if installed is True:
                status_text, status_color = "● 已安装", "success"
            elif installed is False:
                status_text, status_color = "○ 未安装", "muted"
            else:
                status_text, status_color = "状态无法核实", "warning"
            status = QTableWidgetItem(status_text)
            status.setForeground(QColor(theme.color(status_color)))
            if installed is not True and installed is not False:
                status.setToolTip("系统计划任务状态无法核实，请刷新后重试；本次查询未更改任务。")
            self.table.setItem(i, 3, status)
            next_item = QTableWidgetItem(_short_datetime(t["next_run"]))
            next_item.setToolTip(t["next_run"])
            self.table.setItem(i, 4, next_item)
            result = t.get("last_result")
            result_item = QTableWidgetItem(_result_text(result))
            result_item.setToolTip(_result_tooltip(result))
            if isinstance(result, dict):
                result_color = _RESULT_COLOR.get(str(result.get("status")))
                if result_color:
                    result_item.setForeground(QColor(theme.color(result_color)))
            self.table.setItem(i, 5, result_item)
            self.table.setCellWidget(i, 6, self._ops_widget(t))

    def _ops_widget(self, t) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(2, 1, 2, 1)
        h.setSpacing(6)
        task_id = t["id"]
        testing = task_id in self._testing
        if task_id == "tcdoc":
            quick_btn = QPushButton("快速测试")
            quick_btn.setToolTip("只同步腾讯文档表格，跳过图片和采集版本")
            quick_btn.setEnabled(not testing)
            quick_btn.clicked.connect(lambda _=False, task=t: self._test_task(task, quick=True))
            self._quick_buttons[task_id] = quick_btn
            h.addWidget(quick_btn)
        test_btn = QPushButton(self._test_text(task_id) if testing else "测试")
        test_btn.setToolTip("使用当前设置真实执行一次该定时任务；执行期间请勿重复点击")
        test_btn.setEnabled(not testing)
        test_btn.clicked.connect(lambda _=False, task=t: self._test_task(task))
        self._test_buttons[task_id] = test_btn
        h.addWidget(test_btn)
        set_btn = QPushButton("设置")
        set_btn.setToolTip("修改该任务的每天时间点、循环间隔与采集选项，并注册 / 更新计划任务")
        set_btn.clicked.connect(lambda _=False, task=t: self._open_schedule(task))
        h.addWidget(set_btn)
        del_btn = QPushButton("删除")
        del_btn.setProperty("variant", "danger")
        installed = t.get("installed")
        del_btn.setEnabled(installed is True)
        if installed is True:
            del_btn.setToolTip("删除该 Windows 计划任务（删除后关闭软件不会自动采集）")
        elif installed is False:
            del_btn.setToolTip("该任务未安装")
        else:
            del_btn.setToolTip("系统计划任务状态无法核实，请刷新后重试")
        del_btn.clicked.connect(lambda _=False, task=t: self._uninstall_one(task))
        h.addWidget(del_btn)
        h.addStretch(1)
        return w

    def _on_cell_clicked(self, row, column):
        if column != 5:
            return
        name_item = self.table.item(row, 0)
        task_id = name_item.data(Qt.UserRole) if name_item is not None else None
        task = next((item for item in self._tasks if item.get("id") == task_id), None)
        result = task.get("last_result") if task else None
        if isinstance(result, dict):
            self._show_task_result(task, result)

    @staticmethod
    def _test_text(task_id):
        if task_id == "tcdoc":
            return "测试"
        return "备份中…" if task_id == "quark" else "采集中…"

    def eventFilter(self, obj, event):
        if (event.type() in (QEvent.Resize, QEvent.LayoutRequest)
                and obj is self._progress_area.widget() and self._testing):
            self._fit_progress()
        return super().eventFilter(obj, event)

    def _fit_progress(self):
        # 最新启动的任务在最上面。多于两项时只滚动进度区，列表仍可操作。
        count = min(2, self._progress_list.count())
        if not count:
            self._progress_area.hide()
            return
        self._progress_area.show()
        # 按实际可用宽度计算换行后的高度。进度文案、主题和窗口宽度都可能变化。
        width = self._progress_area.viewport().width()
        heights = []
        for index in range(self._progress_list.count()):
            panel = self._progress_list.itemAt(index).widget()
            h = max(panel.minimumSizeHint().height(), panel.heightForWidth(width))
            if panel.minimumHeight() != h or panel.maximumHeight() != h:
                panel.setFixedHeight(h)
            heights.append(h)
        height = sum(heights[:count]) + (count - 1) * self._progress_list.spacing()
        if self._progress_area.height() != height:
            self._progress_area.setFixedHeight(height)

    def _test_task(self, task, quick=False):
        task_id = task["id"]
        if task_id in self._testing:
            return
        if quick:
            message = (f"将执行一次「{task['label']}」快速测试：只同步表格，"
                       "跳过图片和采集版本。\n\n"
                       "不会改动已安装的 Windows 计划任务。是否继续？")
        else:
            message = (f"将使用当前设置真实执行一次「{task['label']}」，"
                       "可能访问对应平台或备份目录并写入本地结果。\n\n"
                       "执行与 Windows 计划任务使用同一入口，不改动现有计划。是否继续？")
        if QMessageBox.question(self, "快速测试定时任务" if quick else "测试定时任务",
                                message) != QMessageBox.Yes:
            return
        if task_id in self._testing:
            return
        panel = self._testing[task_id] = _TaskProgress()
        self._progress_list.insertWidget(0, panel)
        progress, cancelled = panel.start(task, quick)
        self._fit_progress()
        self._progress_area.verticalScrollBar().setValue(0)
        for button_map in (self._quick_buttons, self._test_buttons):
            button = button_map.get(task_id)
            if button is not None:
                button.setEnabled(False)
                if task_id != "tcdoc":
                    button.setText(self._test_text(task_id))

        def work():
            from toolbox.task_center import run_task, run_task_quick
            run = run_task_quick if quick else run_task
            return run(task_id, on_progress=progress, is_cancelled=cancelled)

        def done(result, err):
            self._testing.pop(task_id)
            panel.finish()
            self._progress_list.removeWidget(panel)
            panel.deleteLater()
            self._fit_progress()
            self._refresh_after_test = getattr(self, "_refreshing", False)
            quick_now = self._quick_buttons.get(task_id)
            if quick_now is not None:
                quick_now.setEnabled(True)
                quick_now.setText("快速测试")
            button_now = self._test_buttons.get(task_id)
            if button_now is not None:
                button_now.setEnabled(True)
                button_now.setText("测试")
            if err:
                self.app.toast(f"测试执行失败：{err}", "error")
                self.refresh()
                return
            self.refresh()
            if isinstance(result, dict):
                self._show_task_result(task, result)
            else:
                self.app.toast("测试已完成，但未取得执行结果", "warning")

        try:
            run_bg(work, done)
        except RuntimeError:
            done(None, "无法启动后台任务，请稍后重试")

    def _show_task_result(self, task, result):
        status = str(result.get("status") or "")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"采集结果 · {task.get('label') or '定时任务'}")
        dialog.setMinimumSize(520, 300)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        status_label = QLabel(_RESULT_TEXT.get(status, "未知"))
        status_color = _RESULT_COLOR.get(status)
        if status_color:
            status_label.setStyleSheet(f"color: {theme.color(status_color)}; font-weight: 600;")
        layout.addWidget(status_label)
        timing = [f"{label} {result[key]}" for key, label in
                  (("started_at", "开始"), ("finished_at", "结束")) if result.get(key)]
        if timing:
            times = QLabel("    ".join(timing))
            times.setTextFormat(Qt.PlainText)
            times.setProperty("role", "caption")
            layout.addWidget(times)
        summary = QLabel(str(result.get("summary") or "无摘要"))
        summary.setTextFormat(Qt.PlainText)
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(summary)
        failures = result.get("failures")
        if isinstance(failures, list) and failures:
            layout.addWidget(QLabel("失败原因："))
            detail = QPlainTextEdit()
            detail.setReadOnly(True)
            detail.setPlainText("\n".join(
                f"· {str(item.get('name') or '对象')}：{str(item.get('reason') or '执行失败')}"
                if isinstance(item, dict) else f"· {item}"
                for item in failures[:50]))
            detail.setMinimumHeight(120)
            layout.addWidget(detail, 1)
        else:
            layout.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok, parent=dialog)
        buttons.button(QDialogButtonBox.Ok).setText("知道了")
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons, 0, Qt.AlignRight | Qt.AlignAbsolute)
        dialog.exec()

    # ---------- 计划设置 ----------
    def _open_schedule(self, task):
        if getattr(self, "_loading_schedule", False):
            return
        self._loading_schedule = True

        def work():
            from toolbox import task_center
            return task_center.get_schedule(task["id"])

        def done(schedule, err):
            self._loading_schedule = False
            if err:
                self.app.toast("读取计划设置失败，请重试。", "error")
                return
            self._edit_schedule(task, schedule)

        run_bg(work, done)

    def _edit_schedule(self, task, schedule, error_text=""):
        dialog = _ScheduleDialog(self, task, schedule)
        if error_text and dialog.collection_values() is not None:
            dialog.collection_error.setText(error_text)
            dialog.collection_error.show()
            QTimer.singleShot(0, lambda: dialog.scroll.ensureWidgetVisible(
                dialog.collection_error))
        if dialog.exec() != QDialog.Accepted:
            return
        mode, time_text, interval, extra_times = dialog.values()
        collection = dialog.collection_values()
        task_id = task["id"]
        draft = None
        if collection is not None:
            draft = deepcopy(schedule)
            draft.update(mode=mode, time=time_text, interval=interval,
                         extra_times=extra_times)
            draft["collection"]["values"] = collection

        def work():
            from toolbox import task_center
            if collection is not None:
                return task_center.install(task_id, mode, time_text, interval,
                                           extra_times=extra_times, collection=collection)
            return task_center.install(task_id, mode, time_text, interval, extra_times)

        def done(result, err):
            if draft is not None and (err or not result or not result[0]):
                self._edit_schedule(
                    task, draft,
                    "保存计划失败，请确认采集设置有效且有系统计划任务权限后重试。"
                    "本次填写内容已保留。")
                return
            if err:
                self.app.toast(f"安装定时任务失败：{err}", "error")
                return
            ok, message = result
            if not ok:
                QMessageBox.warning(self, "安装定时任务", f"安装失败：{message}")
                return
            self.app.toast(f"已保存并安装：{message}", "success")
            self.refresh()

        run_bg(work, done)

    # ---------- 删除 ----------
    def _uninstall_one(self, task):
        installed = task.get("installed")
        if installed is not True:
            message = ("该任务未安装" if installed is False else
                       "系统计划任务状态无法核实，未执行删除，请刷新后重试")
            self.app.toast(message, "info" if installed is False else "warning")
            return
        if QMessageBox.question(
                self, "删除定时任务",
                f"删除「{task['label']}」的 Windows 计划任务？\n\n"
                "删除后关闭软件也不会再自动采集（可随时在对应页面重新注册）。"
        ) != QMessageBox.Yes:
            return
        self._uninstall_many([task])

    def _uninstall_all(self):
        if any(t.get("installed") is not True and t.get("installed") is not False
               for t in self._tasks):
            self.app.toast("部分系统计划任务状态无法核实，未执行删除，请刷新后重试", "warning")
            return
        targets = [t for t in self._tasks if t.get("installed") is True]
        if not targets:
            self.app.toast("当前没有已安装的定时任务", "info")
            return
        names = "\n".join(f"· {t['label']}" for t in targets)
        if QMessageBox.question(
                self, "删除全部定时任务",
                f"要删除以下 {len(targets)} 个定时任务吗？\n\n{names}\n\n"
                "删除后关闭软件不会再自动采集。"
        ) != QMessageBox.Yes:
            return
        self._uninstall_many(targets)

    def _uninstall_many(self, tasks):
        def work():
            from toolbox.task_center import uninstall
            return [(t["label"],) + uninstall(t["id"]) for t in tasks]

        def done(results, err):
            if err:
                self.app.toast(f"删除失败：{err}", "error")
                return
            failed = [f"{label}：{msg}" for label, ok, msg in results if not ok]
            if failed:
                QMessageBox.warning(self, "部分任务删除失败", "\n".join(failed))
            ok_n = len(results) - len(failed)
            if ok_n:
                self.app.toast(f"已删除 {ok_n} 个定时任务", "info")
            self.refresh()

        run_bg(work, done)

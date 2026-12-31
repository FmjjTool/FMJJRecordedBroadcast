"""普通表格坐标控件。地址解析与快照核验由校对服务负责。"""

from PySide6.QtCore import QRegularExpression, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction, QRegularExpressionValidator
from PySide6.QtWidgets import QComboBox, QCompleter, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QWidget

from toolbox.tcdoc.proofreading import grid


def binding_caption(binding):
    if binding.get("target") == grid.DYNAMIC:
        return f"列标 {binding.get('column_source', '')} · 行号 {binding.get('row_source', '')}"
    return f"{binding.get('target') or '未指定'} · 来源第 {binding.get('source_row', 1)} 条"


class GridCellEditor(QWidget):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.by_source_action = QAction("按来源列定位", self)
        self.by_source_action.setCheckable(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.column = QLabel()
        self.column.setTextFormat(Qt.PlainText)
        self.column.setToolTip("在右侧选择目标列")
        self.row = QLineEdit()
        self.row.setPlaceholderText("输入行号")
        self.row.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]*"), self.row))
        self.row.setInputMethodHints(Qt.ImhDigitsOnly)
        self.row.setToolTip("原表行号从 1 开始，空行也计入行号")
        self.column.setBuddy(self.row)
        layout.addWidget(self.column)
        layout.addWidget(self.row, 1)
        self.column_source = QComboBox()
        self.row_source = QComboBox()
        self._source_controls = []
        for name, title, control in (("列", "列标来源", self.column_source), ("行", "行号来源", self.row_source)):
            label = QLabel(name)
            label.setToolTip(title)
            label.setBuddy(control)
            self._source_controls.extend((label, control))
            layout.addWidget(label)
            control.setAccessibleName(title)
            control.setMinimumWidth(68)
            control.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            control.setFocusPolicy(Qt.StrongFocus)
            control.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            control.setMinimumContentsLength(2)
            control.setInsertPolicy(QComboBox.NoInsert)
            control.setPlaceholderText(title)
            control.currentTextChanged.connect(control.setToolTip)
            control.currentTextChanged.connect(self._source_changed)
            layout.addWidget(control, 1)
        self._context = None
        self._sources = ()
        self._columns = ()
        self._rows = ()
        self._set_column("")
        self._show_mode()
        self.set_active(False)
        self.by_source_action.toggled.connect(self._show_mode)
        self.by_source_action.triggered.connect(self.changed)
        self.row.textChanged.connect(self.changed)

    @property
    def dynamic(self):
        return self.by_source_action.isChecked()

    def set_active(self, active):
        self.setVisible(active)
        self.by_source_action.setVisible(active)
        if not active:
            self._context = None

    @staticmethod
    def _populate(combo, items):
        with QSignalBlocker(combo):
            combo.clear()
            for title, key in items:
                combo.addItem(title, key)
            combo.setEditable(len(items) > 12)
            if combo.isEditable():
                combo.lineEdit().setPlaceholderText(combo.placeholderText())
                combo.completer().setFilterMode(Qt.MatchContains)
                combo.completer().setCompletionMode(QCompleter.PopupCompletion)
            combo.setCurrentIndex(-1)

    def configure(self, target, fields):
        columns = tuple(col.get("fieldID") or col.get("id") for col in target.get("columns", []))
        # 未声明总行数时保留原行号，不能拿记录条数当末行号。
        count = target.get("n_rows")
        self._rows = (range(1, count + 1) if type(count) is int else
                      {r["row_no"] for r in target.get("records") or []
                       if isinstance(r, dict) and type(r.get("row_no")) is int})
        context = (target.get("doc_key"), target.get("tab_id"), columns, count)
        if context != self._context:
            self._context = context
            self._columns = columns
            self.restore({})
        sources = tuple((self._field_title(field), field["key"]) for field in fields)
        if sources != self._sources:
            self._sources = sources
            for combo in (self.column_source, self.row_source):
                self._populate(combo, sources)

    @staticmethod
    def _field_title(field):
        label, key = field.get("label"), field["key"]
        if not label or key == f"/{label}":
            return label or key
        return f"{label} [{key}]"

    def _show_mode(self):
        self.column.setVisible(not self.dynamic)
        self.row.setVisible(not self.dynamic)
        for widget in self._source_controls:
            widget.setVisible(self.dynamic)

    def _source_changed(self):
        if self.dynamic:
            self.changed.emit()

    def selected_column(self):
        return "" if self.dynamic else self._column

    def focus_row(self):
        self.row.setFocus(Qt.MouseFocusReason)
        self.row.selectAll()

    def _set_column(self, col):
        self._column = col.upper() if col.isascii() and col.isalpha() and col.upper() in self._columns else ""
        self.column.setText(f"{self._column} 列" if self._column else "请从右侧选列")
        self.row.setEnabled(bool(self._column))
        self.row.setAccessibleName(f"{self._column} 列行号" if self._column else "目标行号")

    def choose_column(self, col):
        self.by_source_action.setChecked(False)
        self._set_column(col)

    def restore(self, binding):
        target = binding.get("target") or ""
        with QSignalBlocker(self):
            self.by_source_action.setChecked(target == grid.DYNAMIC)
            # 会话草稿也可能只选了列，尚未填写行号。
            col = target.rstrip("0123456789")
            self._set_column(col)
            self.row.setText(target[len(col):] if self._column else "")
            for key, combo in (("column_source", self.column_source), ("row_source", self.row_source)):
                index = combo.findData(binding.get(key, ""))
                combo.setCurrentIndex(index)
                if combo.isEditable():
                    combo.setEditText(combo.itemText(index) if index >= 0 else "")

    @staticmethod
    def _source(combo):
        index = combo.findText(combo.currentText(), Qt.MatchExactly | Qt.MatchCaseSensitive)
        return combo.itemData(index) if index >= 0 else ""

    def _fixed_target(self):
        # 列只来自右树或已保存的对应。行框里的内容不能扩展列标。
        return self._column + self.row.text() if self._column and self.row.hasAcceptableInput() else self._column

    def selection(self, source_row):
        if self.dynamic:
            return {"target": grid.DYNAMIC, "column_source": self._source(self.column_source),
                    "row_source": self._source(self.row_source)}
        return {"target": self._fixed_target(), "source_row": source_row}

    def problem(self):
        if self.dynamic:
            col, row = self._source(self.column_source), self._source(self.row_source)
            if not col or not row:
                return "请选择提供列标和行号的两个来源字段"
            return "列标和行号需使用不同的来源字段" if col == row else ""
        if not self._column:
            return "请从右侧选择目标列"
        if not self.row.text():
            return "请输入原表行号，空行也计入行号"
        try:
            _, row = grid.parse_address(self._fixed_target())
        except ValueError:
            return f"行号须为 1 至 {grid.MAX_ROWS} 的整数，首位不能为 0"
        if row not in self._rows:
            return "行号超出当前快照范围，请核对原表行号"
        return ""

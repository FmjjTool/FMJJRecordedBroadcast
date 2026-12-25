"""Local one-time date countdowns."""

from datetime import date

from PySide6.QtCore import QDate, Qt, QSize
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QButtonGroup, QDateEdit, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from toolbox import day_counter
from gui_qt import theme
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage


class EventDialog(QDialog):
    def __init__(self, event=None, parent=None):
        super().__init__(parent)
        self._event = dict(event or {})
        self.event_data = None
        self.setWindowTitle("编辑倒数日" if event else "添加倒数日")
        self.setMinimumSize(480, 390)
        self.setProperty("windowSurface", True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        group = QFrame()
        group.setObjectName("dayCounterForm")
        group.setProperty("variant", "card")
        form_box = QVBoxLayout(group)
        form_box.setContentsMargins(12, 12, 12, 12)
        form_box.setSpacing(8)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)

        self.title_input = QLineEdit()
        self.title_input.setMaxLength(day_counter.MAX_TITLE_CHARS)
        self.title_input.setPlaceholderText("例如：演出、生日、旅行")
        self.title_input.setText(str(self._event.get("title") or ""))
        self.title_error = self._field_error()
        title_field = self._field_container(self.title_input, self.title_error)
        form.addRow("事件名称 *", title_field)

        self.date_input = QDateEdit()
        self.date_input.setCalendarPopup(True)
        self.date_input.setDisplayFormat("yyyy-MM-dd")
        if self._event.get("date"):
            self.date_input.setDate(QDate.fromString(self._event["date"], "yyyy-MM-dd"))
        else:
            self.date_input.setDate(QDate.currentDate())
        self.date_error = self._field_error()
        date_field = self._field_container(self.date_input, self.date_error)
        form.addRow("目标日期 *", date_field)

        self.note_input = QPlainTextEdit()
        self.note_input.setPlaceholderText("可填写地点或备注")
        self.note_input.setPlainText(str(self._event.get("note") or ""))
        self.note_input.setMinimumHeight(82)
        self.note_input.setMaximumHeight(120)
        self.note_input.textChanged.connect(self._update_note_count)
        self.note_error = self._field_error()
        note_field = self._field_container(self.note_input, self.note_error)
        form.addRow("备注", note_field)
        form_box.addLayout(form)

        required_hint = QLabel("* 为必填")
        required_hint.setObjectName("dayCounterRequiredHint")
        form_box.addWidget(required_hint)

        self.note_count = QLabel()
        self.note_count.setObjectName("dayCounterNoteCount")
        self.note_count.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form_box.addWidget(self.note_count)

        self.error_label = QLabel("")
        self.error_label.setObjectName("dayCounterFormError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        form_box.addWidget(self.error_label)
        layout.addWidget(group, 1)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.save_button = self.buttons.button(QDialogButtonBox.Save)
        self.save_button.setText("保存")
        self.save_button.setProperty("variant", "primary")
        self.cancel_button = self.buttons.button(QDialogButtonBox.Cancel)
        self.cancel_button.setText("取消")
        self.cancel_button.setProperty("variant", "secondary")
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.title_input.setFocus()
        self._update_note_count()
        self._apply_styles()

    def _update_note_count(self):
        count = len(self.note_input.toPlainText())
        self.note_count.setText(f"{count} / {day_counter.MAX_NOTE_CHARS}")

    @staticmethod
    def _field_error():
        label = QLabel("")
        label.setObjectName("dayCounterFieldError")
        label.setWordWrap(True)
        label.hide()
        return label

    @staticmethod
    def _field_container(widget, error_label):
        container = QWidget()
        box = QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        box.addWidget(widget)
        box.addWidget(error_label)
        return container

    @staticmethod
    def _mark_invalid(widget, invalid):
        widget.setProperty("invalid", bool(invalid))
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def _save(self):
        for label in (self.title_error, self.date_error, self.note_error):
            label.clear()
            label.hide()
        for field in (self.title_input, self.date_input, self.note_input):
            self._mark_invalid(field, False)
        try:
            self.event_data = day_counter.build_event(
                self.title_input.text(), self.date_input.date().toString("yyyy-MM-dd"),
                self.note_input.toPlainText(), bool(self._event.get("pinned", False)),
                self._event.get("id"))
        except day_counter.DayCounterInputError as exc:
            message = str(exc)
            if message.startswith("事件名称"):
                field, label = self.title_input, self.title_error
            elif message.startswith("目标日期"):
                field, label = self.date_input, self.date_error
            elif message.startswith("备注"):
                field, label = self.note_input, self.note_error
            else:
                field, label = self.title_input, self.error_label
                label.setText(message)
                label.show()
            if label is not self.error_label:
                label.setText(message)
                label.show()
            self._mark_invalid(field, True)
            field.setFocus()
            return
        self.accept()

    def _apply_styles(self):
        self.setStyleSheet("""
            QFrame#dayCounterForm { background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLabel#dayCounterNoteCount { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QLabel#dayCounterRequiredHint { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QLabel#dayCounterFieldError, QLabel#dayCounterFormError { color: theme(danger); font-size: 11px; background: transparent; }
            QLineEdit[invalid="true"], QDateEdit[invalid="true"], QPlainTextEdit[invalid="true"] { border: 1px solid theme(danger); }
        """)


class EventCard(QFrame):
    def __init__(self, event, on_edit, on_delete, on_pin, parent=None):
        super().__init__(parent)
        self.setObjectName("dayCounterEvent")
        self.setProperty("variant", "card")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        content = QVBoxLayout()
        content.setSpacing(6)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.title_label = QLabel(event["title"])
        self.title_label.setObjectName("dayCounterEventTitle")
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setWordWrap(True)
        title_row.addWidget(self.title_label, 1)
        if event["pinned"]:
            pin_badge = QLabel("置顶")
            pin_badge.setObjectName("dayCounterPinBadge")
            title_row.addWidget(pin_badge, 0, Qt.AlignTop)
        content.addLayout(title_row)

        self.date_label = QLabel(event["date"])
        self.date_label.setObjectName("dayCounterDate")
        content.addWidget(self.date_label)
        if event["note"]:
            self.note_label = QLabel(event["note"])
            self.note_label.setObjectName("dayCounterNote")
            self.note_label.setTextFormat(Qt.PlainText)
            self.note_label.setWordWrap(True)
            self.note_label.setMaximumHeight(42)
            content.addWidget(self.note_label)
        outer.addLayout(content, 1)

        countdown = QFrame()
        countdown.setObjectName("dayCounterCountdown")
        countdown.setMinimumWidth(144)
        countdown.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Expanding)
        countdown_box = QVBoxLayout(countdown)
        countdown_box.setContentsMargins(10, 8, 10, 8)
        countdown_box.setSpacing(0)
        self.countdown_label = QLabel(self._countdown_text(event["days_left"]))
        self.countdown_label.setObjectName("dayCounterCountdownValue")
        self.countdown_label.setAlignment(Qt.AlignCenter)
        self.countdown_label.setWordWrap(True)
        countdown_box.addWidget(self.countdown_label, 1)
        outer.addWidget(countdown)

        actions = QVBoxLayout()
        actions.setSpacing(4)
        self.pin_button = QPushButton("取消置顶" if event["pinned"] else "置顶")
        self.pin_button.setObjectName("dayCounterPinButton")
        self.pin_button.setCheckable(True)
        self.pin_button.setChecked(event["pinned"])
        self.pin_button.setToolTip("将事件固定在列表前部" if not event["pinned"] else "取消固定")
        self.pin_button.clicked.connect(lambda checked: on_pin(event["id"], checked))
        actions.addWidget(self.pin_button)

        self.edit_button = QPushButton()
        self.edit_button.setObjectName("dayCounterEditButton")
        self.edit_button.setFixedSize(30, 26)
        self.edit_button.setToolTip("编辑事件")
        self.edit_button.setIcon(line_icon("edit", self._icon_color(), 16))
        self.edit_button.setIconSize(QSize(16, 16))
        self.edit_button.clicked.connect(lambda: on_edit(event["id"]))
        actions.addWidget(self.edit_button)

        self.delete_button = QPushButton()
        self.delete_button.setObjectName("dayCounterDeleteButton")
        self.delete_button.setProperty("variant", "danger")
        self.delete_button.setFixedSize(30, 26)
        self.delete_button.setToolTip("删除事件")
        self.delete_button.setIcon(line_icon("trash", theme.current_palette().color(
            QPalette.BrightText).name(), 16))
        self.delete_button.setIconSize(QSize(16, 16))
        self.delete_button.clicked.connect(lambda: on_delete(event["id"]))
        actions.addWidget(self.delete_button)
        actions.addStretch(1)
        outer.addLayout(actions)
        self._apply_styles()

    @staticmethod
    def _countdown_text(days_left):
        if days_left == 0:
            return "今天"
        if days_left > 0:
            return f"还有 {days_left} 天"
        return f"已过 {-days_left} 天"

    @staticmethod
    def _icon_color():
        return theme.current_palette().color(QPalette.ButtonText).name()

    def refresh_icons(self):
        self.edit_button.setIcon(line_icon("edit", self._icon_color(), 16))
        self.delete_button.setIcon(line_icon("trash", theme.current_palette().color(
            QPalette.BrightText).name(), 16))

    def _apply_styles(self):
        self.setStyleSheet("""
            QFrame#dayCounterEvent { background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLabel#dayCounterEventTitle { color: palette(text); font-size: 15px; font-weight: bold; background: transparent; }
            QLabel#dayCounterDate { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QLabel#dayCounterNote { color: palette(text); font-size: 12px; background: transparent; }
            QLabel#dayCounterPinBadge { color: palette(link); background: palette(midlight); border: 1px solid palette(mid); border-radius: 4px; padding: 2px 6px; font-size: 11px; }
            QFrame#dayCounterCountdown { background: palette(alternate-base); border: 1px solid palette(mid); border-radius: 6px; }
            QLabel#dayCounterCountdownValue { color: palette(link); font-size: 22px; font-weight: bold; background: transparent; }
            QPushButton#dayCounterPinButton { padding: 3px 6px; font-size: 11px; }
            QPushButton#dayCounterEditButton { padding: 0; }
            QPushButton#dayCounterDeleteButton { padding: 0; }
        """)


class DayCounterPage(BasePage):
    FILTERS = ("全部", "即将", "已过")

    def __init__(self, app):
        super().__init__(app)
        self._events = []
        self._cards = []
        self._load_error = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        toolbar = QFrame()
        toolbar.setObjectName("dayCounterToolbar")
        toolbar.setProperty("variant", "toolbar")
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(12, 10, 12, 10)
        toolbar_layout.setSpacing(8)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.search_input = QLineEdit()
        self.search_input.setObjectName("dayCounterSearch")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText("搜索事件或备注")
        self.search_input.textChanged.connect(self._render_events)
        actions.addWidget(self.search_input, 1)
        self.refresh_button = QPushButton("刷新")
        self.refresh_button.setObjectName("dayCounterRefresh")
        self.refresh_button.setIcon(line_icon("refresh", self._toolbar_icon_color(), 16))
        self.refresh_button.setIconSize(QSize(16, 16))
        self.refresh_button.clicked.connect(self._reload)
        actions.addWidget(self.refresh_button)
        self.add_button = QPushButton("添加事件")
        self.add_button.setObjectName("dayCounterAdd")
        self.add_button.setProperty("variant", "primary")
        self.add_button.setIcon(line_icon("plus", theme.current_palette().color(
            QPalette.HighlightedText).name(), 16))
        self.add_button.setIconSize(QSize(16, 16))
        self.add_button.clicked.connect(self._add_event)
        actions.addWidget(self.add_button)
        toolbar_layout.addLayout(actions)

        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        self.filter_buttons = {}
        for index, name in enumerate(self.FILTERS):
            button = QPushButton(name)
            button.setObjectName("dayCounterFilter")
            button.setCheckable(True)
            button.setProperty("dayCounterFilter", True)
            button.clicked.connect(lambda _checked=False, value=name: self._set_filter(value))
            self.filter_group.addButton(button, index)
            filters.addWidget(button)
            self.filter_buttons[name] = button
        self.filter_buttons["全部"].setChecked(True)
        filters.addStretch(1)
        self.summary_label = QLabel("")
        self.summary_label.setObjectName("dayCounterSummary")
        self.summary_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        filters.addWidget(self.summary_label, 1)
        toolbar_layout.addLayout(filters)
        layout.addWidget(toolbar)

        list_frame = QFrame()
        list_frame.setObjectName("dayCounterListFrame")
        list_layout = QVBoxLayout(list_frame)
        list_layout.setContentsMargins(8, 8, 8, 8)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("dayCounterScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.list_widget = QWidget()
        self.list_widget.setObjectName("dayCounterList")
        self.list_layout = QVBoxLayout(self.list_widget)
        self.list_layout.setContentsMargins(2, 2, 2, 2)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        self.list_widget.updateGeometry()
        self.list_layout.activate()
        self.scroll.setWidget(self.list_widget)
        list_layout.addWidget(self.scroll)
        layout.addWidget(list_frame, 1)
        self._apply_styles()
        self._reload()

    @staticmethod
    def _toolbar_icon_color():
        return theme.current_palette().color(QPalette.ButtonText).name()

    def _set_filter(self, value):
        self._filter = value
        self._render_events()

    def _reload(self):
        try:
            self._events = day_counter.list_events()
            self._load_error = ""
        except day_counter.DayCounterError as exc:
            self._events = []
            self._load_error = str(exc)
        self._render_events()

    def _filtered_events(self):
        query = self.search_input.text().strip().casefold()
        mode = getattr(self, "_filter", "全部")
        result = []
        for event in self._events:
            days = event["days_left"]
            if mode == "即将" and days < 0 or mode == "已过" and days >= 0:
                continue
            if query and query not in event["title"].casefold() and query not in event["note"].casefold():
                continue
            result.append(event)
        return result

    def _render_events(self, *_args):
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._cards = []
        upcoming = sum(1 for event in self._events if event["days_left"] >= 0)
        past = len(self._events) - upcoming
        self.summary_label.setText(f"共 {len(self._events)} 个 · 即将 {upcoming} 个 · 已过 {past} 个")
        if self._load_error:
            empty = self._empty_state(self._load_error, "请点击刷新重试")
            self.list_layout.addWidget(empty)
            empty.show()
        else:
            events = self._filtered_events()
            if not events:
                if self._events:
                    message, action = "没有符合当前条件的事件", "可清除搜索内容或切换筛选"
                else:
                    message, action = "还没有倒数日", "添加一个目标日期，开始记录剩余天数"
                empty = self._empty_state(message, action)
                self.list_layout.addWidget(empty)
                empty.show()
            else:
                for event in events:
                    card = EventCard(event, self._edit_event, self._confirm_delete,
                                     self._set_pinned, self.list_widget)
                    self._cards.append(card)
                    self.list_layout.addWidget(card)
                    card.show()
        self.list_layout.addStretch(1)

    @staticmethod
    def _empty_state(message, action):
        frame = QFrame()
        frame.setObjectName("dayCounterEmpty")
        frame.setProperty("variant", "subtle")
        box = QVBoxLayout(frame)
        box.setContentsMargins(16, 20, 16, 20)
        box.setSpacing(6)
        title = QLabel(message)
        title.setObjectName("dayCounterEmptyTitle")
        title.setAlignment(Qt.AlignCenter)
        title.setWordWrap(True)
        hint = QLabel(action)
        hint.setObjectName("dayCounterEmptyHint")
        hint.setAlignment(Qt.AlignCenter)
        hint.setWordWrap(True)
        box.addWidget(title)
        box.addWidget(hint)
        return frame

    def _add_event(self):
        dialog = EventDialog(parent=self)
        if dialog.exec() == QDialog.Accepted:
            self._persist_event(dialog.event_data)

    def _edit_event(self, event_id):
        event = next((item for item in self._events if item["id"] == event_id), None)
        if event is None:
            self._reload()
            return
        dialog = EventDialog(event, self)
        if dialog.exec() == QDialog.Accepted:
            self._persist_event(dialog.event_data)

    def _persist_event(self, event):
        try:
            day_counter.save_event(**event)
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self.app.toast(str(exc), "error")
            self._reload()
            return
        self._reload()
        self.app.toast("倒数日已保存", "success")

    def _set_pinned(self, event_id, pinned):
        try:
            day_counter.set_pinned(event_id, bool(pinned))
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self.app.toast(str(exc), "error")
        self._reload()

    def _confirm_delete(self, event_id):
        event = next((item for item in self._events if item["id"] == event_id), None)
        if event is None:
            self._reload()
            return
        box = QMessageBox(self)
        box.setWindowTitle("删除倒数日")
        box.setIcon(QMessageBox.Warning)
        box.setTextFormat(Qt.PlainText)
        box.setText(f"删除「{event['title']}」？")
        box.setInformativeText("只会从本机倒数日清单移除此事件。")
        remove = box.addButton("删除", QMessageBox.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked is None or box.buttonRole(clicked) != QMessageBox.DestructiveRole:
            return
        try:
            day_counter.delete_event(event_id)
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self.app.toast(str(exc), "error")
            self._reload()
            return
        self._reload()
        self.app.toast("倒数日已删除", "success")

    def on_show(self):
        self._reload()

    def on_theme_changed(self):
        color = self._toolbar_icon_color()
        self.refresh_button.setIcon(line_icon("refresh", color, 16))
        self.add_button.setIcon(line_icon("plus", theme.current_palette().color(
            QPalette.HighlightedText).name(), 16))
        for card in self._cards:
            card.refresh_icons()

    def _apply_styles(self):
        self.setStyleSheet("""
            QFrame#dayCounterToolbar { background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }
            QFrame#dayCounterListFrame { background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLineEdit#dayCounterSearch { min-height: 28px; }
            QPushButton#dayCounterFilter { background: palette(alternate-base); color: palette(text); border: 1px solid palette(mid); border-radius: 6px; padding: 5px 12px; }
            QPushButton#dayCounterFilter:hover { border-color: palette(highlight); color: palette(link); }
            QPushButton#dayCounterFilter:checked { background: palette(midlight); color: palette(link); border-color: palette(highlight); }
            QLabel#dayCounterSummary { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QFrame#dayCounterEmpty { background: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLabel#dayCounterEmptyTitle { color: palette(text); font-size: 14px; font-weight: bold; background: transparent; }
            QLabel#dayCounterEmptyHint { color: palette(placeholder-text); font-size: 12px; background: transparent; }
        """)

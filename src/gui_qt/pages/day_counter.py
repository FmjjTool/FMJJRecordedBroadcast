"""Local one-time date countdowns."""

from html import escape

from PySide6.QtCore import QDate, QEvent, QSize, Qt
from PySide6.QtGui import QPalette, QTextCursor
from PySide6.QtWidgets import (
    QButtonGroup, QDateEdit, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from toolbox import day_counter
from gui_qt import theme
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.row_widgets import ElidedLabel


def _discard_changes(parent):
    box = QMessageBox(QMessageBox.Question, "放弃修改", "放弃尚未保存的内容？", parent=parent)
    discard = box.addButton("放弃修改", QMessageBox.DestructiveRole)
    cancel = box.addButton("继续编辑", QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() == discard


class EventDialog(QDialog):
    def __init__(self, event=None, parent=None):
        super().__init__(parent)
        self._event = dict(event or {})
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
        # Qt counts UTF-16 units. Validate the actual character count in the use case.
        self.title_input.setMaxLength(day_counter.MAX_TITLE_CHARS * 2)
        self.title_input.setPlaceholderText("例如：演出、生日、旅行")
        self.title_input.setText(str(self._event.get("title") or ""))
        self.title_error = self._field_error()
        title_field = self._field_container(self.title_input, self.title_error)
        form.addRow("事件名称 *", title_field)

        self.date_input = QDateEdit()
        self.date_input.setObjectName("dayCounterDateInput")
        self.date_input.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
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

        self.buttons = QDialogButtonBox()
        self.cancel_button = self.buttons.addButton("取消", QDialogButtonBox.ActionRole)
        self.cancel_button.setProperty("variant", "secondary")
        self.save_button = self.buttons.addButton("保存", QDialogButtonBox.ActionRole)
        self.save_button.setProperty("variant", "primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self._save)
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)
        self.title_input.setFocus()
        self._update_note_count()
        self._apply_styles()
        self._original = self._fields()

    def _fields(self):
        return (self.title_input.text(), self.date_input.date().toString("yyyy-MM-dd"),
                self.note_input.toPlainText())

    def reject(self):
        if self._fields() == self._original or _discard_changes(self):
            super().reject()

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
        if not self.save_button.isEnabled():
            return
        for label in (self.title_error, self.date_error, self.note_error, self.error_label):
            label.clear()
            label.hide()
        for field in (self.title_input, self.date_input, self.note_input):
            self._mark_invalid(field, False)
        self.save_button.setEnabled(False)
        self.save_button.setText("保存中…")
        try:
            title, target_date, note = self._fields()
            day_counter.save_event(title=title, target_date=target_date, note=note,
                                   pinned=self._event.get("pinned", False),
                                   event_id=self._event.get("id"))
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
            self._mark_invalid(field, True)
            field.setFocus()
        except day_counter.DayCounterError as exc:
            self.error_label.setText(str(exc))
            self.error_label.show()
        else:
            self.accept()
        finally:
            self.save_button.setEnabled(True)
            self.save_button.setText("保存")

    def _apply_styles(self):
        self.setStyleSheet("""
            QFrame#dayCounterForm { background: palette(base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLabel#dayCounterNoteCount { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QLabel#dayCounterRequiredHint { color: palette(placeholder-text); font-size: 11px; background: transparent; }
            QLabel#dayCounterFieldError, QLabel#dayCounterFormError { color: theme(danger); font-size: 11px; background: transparent; }
            QDateEdit#dayCounterDateInput { background: palette(base); border: 1px solid palette(mid); border-radius: 6px; padding: 6px; }
            QDateEdit#dayCounterDateInput:focus { border-color: palette(highlight); }
            QLineEdit[invalid="true"], QDateEdit[invalid="true"], QPlainTextEdit[invalid="true"] { border: 1px solid theme(danger); }
        """)


class BatchDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("批量录入倒数日")
        self.setProperty("windowSurface", True)
        self.setMinimumSize(460, 440)
        available = self.screen().availableGeometry().size()
        if parent:
            available = available.boundedTo(parent.window().size())
        self.resize(QSize(900, 640).boundedTo(available))
        self._preview_id = ""
        self.result_counts = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        form = QFrame()
        form.setObjectName("dayBatchForm")
        box = QVBoxLayout(form)
        box.setContentsMargins(12, 12, 12, 12)
        box.setSpacing(8)
        label = QLabel("事件清单 *")
        label.setObjectName("dayBatchHeading")
        box.addWidget(label)
        hint = QLabel("每行填名称、日期和可选备注。可从表格粘贴，或用 | 分隔。")
        box.addWidget(hint)
        self.source = QPlainTextEdit()
        self.source.setObjectName("dayBatchSource")
        self.source.setPlaceholderText("春日音乐会 | 2027-04-18 | 城市剧场\n出发旅行 | 2027-05-01")
        self.source.setAccessibleName("事件清单")
        self.source.setMinimumHeight(80)
        self.source.setTabStopDistance(100)
        label.setBuddy(self.source)
        box.addWidget(self.source, 2)
        self.error_label = EventDialog._field_error()
        self.error_label.setTextFormat(Qt.PlainText)
        box.addWidget(self.error_label)
        footer = QLabel("* 为必填。同名同日跳过，清单内重复时保留第一条。")
        footer.setObjectName("dayBatchHint")
        box.addWidget(footer)
        layout.addWidget(form, 2)

        preview = QFrame()
        preview.setObjectName("dayBatchPreview")
        preview_box = QVBoxLayout(preview)
        preview_box.setContentsMargins(12, 12, 12, 12)
        preview_box.setSpacing(8)
        self.summary = QLabel()
        self.summary.setObjectName("dayBatchHeading")
        preview_box.addWidget(self.summary)
        self.rows = QListWidget()
        self.rows.setMinimumHeight(46)
        self.rows.setObjectName("dayBatchRows")
        self.rows.setAccessibleName("录入预览，选择一行定位到原文")
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.rows.setTextElideMode(Qt.ElideRight)
        self.rows.setUniformItemSizes(True)
        self.rows.itemClicked.connect(self._locate)
        self.rows.itemActivated.connect(self._locate)
        preview_box.addWidget(self.rows, 1)
        layout.addWidget(preview, 3)

        buttons = QDialogButtonBox()
        self.preview_button = buttons.addButton("预览", QDialogButtonBox.ActionRole)
        self.cancel_button = buttons.addButton("取消", QDialogButtonBox.ActionRole)
        self.confirm_button = buttons.addButton("确认录入", QDialogButtonBox.ActionRole)
        self.confirm_button.setProperty("variant", "primary")
        self.confirm_button.setAutoDefault(False)
        self.preview_button.setDefault(True)
        self.preview_button.clicked.connect(self._preview)
        self.cancel_button.clicked.connect(self.reject)
        self.confirm_button.clicked.connect(self._confirm)
        layout.addWidget(buttons)
        self.setStyleSheet("""
            QFrame#dayBatchForm, QFrame#dayBatchPreview { background: palette(base); border: 1px solid palette(shadow); border-radius: 8px; }
            QLabel#dayBatchHeading { font-size: 14px; font-weight: bold; }
            QLabel#dayBatchHint { color: palette(placeholder-text); font-size: 12px; }
            QLabel#dayCounterFieldError { color: theme(danger); font-size: 11px; }
            QPlainTextEdit#dayBatchSource[invalid="true"] { border: 1px solid theme(danger); }
            QListWidget#dayBatchRows::item { padding: 6px; }
        """)
        self.source.textChanged.connect(self._invalidate)
        self._invalidate()
        self.source.setFocus()

    def reject(self):
        if not self.source.toPlainText().strip() or _discard_changes(self):
            super().reject()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange and hasattr(self, "rows"):
            color = theme.current_palette().color(QPalette.BrightText)
            for index in range(self.rows.count()):
                item = self.rows.item(index)
                if item.data(Qt.ForegroundRole) is not None:
                    item.setForeground(color)

    def _invalidate(self):
        self._preview_id = ""
        self.rows.clear()
        self.summary.setText("录入预览")
        self.rows.addItem("粘贴清单后点击「预览」，核对结果再确认录入。")
        self.confirm_button.setEnabled(False)
        self.confirm_button.setText("确认录入")
        self.preview_button.setEnabled(not self.source.document().isEmpty())
        self.error_label.hide()
        if self.source.property("invalid"):
            EventDialog._mark_invalid(self.source, False)

    def _show_error(self, message):
        self.error_label.setText(message)
        self.error_label.show()
        EventDialog._mark_invalid(self.source, True)
        self.source.setFocus()

    def _preview(self):
        self._invalidate()
        try:
            plan = day_counter.preview_batch(self.source.toPlainText())
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self._show_error(str(exc))
            return
        self.summary.setText(f"待新增 {plan['new']} 条 · 跳过 {plan['skipped']} 条 · 需修改 {plan['errors']} 条")
        self.rows.clear()
        first_error = None
        for row in plan["rows"]:
            text = f"第 {row['line']} 行    {row['message']}"
            if row["status"] != "error":
                text += f"    {row['date']}    {row['title']}"
                if row["note"]:
                    text += f"    ·    {row['note']}"
            item = QListWidgetItem(text, self.rows)
            item.setData(Qt.UserRole, row["line"])
            if row["status"] == "error":
                item.setForeground(theme.current_palette().color(QPalette.BrightText))
                if first_error is None:
                    first_error = item
        if plan["problem"]:
            self._show_error(plan["problem"])
            if first_error is not None:
                self.rows.scrollToItem(first_error)
                self._locate(first_error)
            return
        self._preview_id = plan["preview_id"]
        self.confirm_button.setText(f"确认录入 {plan['new']} 条")
        self.confirm_button.setEnabled(True)

    def _locate(self, item):
        line = item.data(Qt.UserRole)
        if line:
            cursor = QTextCursor(self.source.document().findBlockByNumber(line - 1))
            cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            self.source.setTextCursor(cursor)
            self.source.centerCursor()
            self.source.setFocus()

    def _confirm(self):
        if not self._preview_id or not self.confirm_button.isEnabled():
            return
        self.confirm_button.setEnabled(False)
        self.confirm_button.setText("录入中…")
        try:
            self.result_counts = day_counter.append_batch(
                self.source.toPlainText(), self._preview_id, confirmed=True)
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self._invalidate()
            self._show_error(str(exc))
            return
        self.accept()


class _EventButton(QPushButton):
    """Cancel a click if the row was recycled between mouse press and release."""

    _pressed_for = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed_for = self.parentWidget().event_id
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        # Dragging back into a pressed button can put it down again after the row changed.
        if event.button() == Qt.LeftButton and self._pressed_for != self.parentWidget().event_id:
            self.setDown(False)
        super().mouseReleaseEvent(event)


class EventCard(QFrame):
    HEIGHT = 64

    def __init__(self, on_edit, on_delete, on_pin, parent=None):
        super().__init__(parent)
        self.setObjectName("dayCounterEvent")
        self.setFixedHeight(self.HEIGHT)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(16, 10, 16, 10)
        outer.setSpacing(16)

        content = QVBoxLayout()
        content.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.pin_badge = QLabel("置顶")
        self.pin_badge.setObjectName("dayCounterPinBadge")
        title_row.addWidget(self.pin_badge)
        self.title_label = ElidedLabel()
        self.title_label.setObjectName("dayCounterEventTitle")
        title_row.addWidget(self.title_label, 1)
        content.addLayout(title_row)

        details = QHBoxLayout()
        details.setSpacing(8)
        self.date_label = QLabel()
        self.date_label.setObjectName("dayCounterDate")
        details.addWidget(self.date_label)
        self.note_label = ElidedLabel()
        self.note_label.setObjectName("dayCounterNote")
        details.addWidget(self.note_label, 1)
        content.addLayout(details)
        outer.addLayout(content, 1)

        self.countdown_label = QLabel()
        self.countdown_label.setObjectName("dayCounterCountdownValue")
        self.countdown_label.setTextFormat(Qt.RichText)
        self.countdown_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        outer.addWidget(self.countdown_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.pin_button = _EventButton(self)
        self.pin_button.setObjectName("dayCounterPinButton")
        self.pin_button.setCheckable(True)
        self.pin_button.setFixedSize(68, 26)
        self.pin_button.clicked.connect(lambda checked: on_pin(self.event_id, checked))
        actions.addWidget(self.pin_button)
        self.edit_button = _EventButton(self)
        self.edit_button.setObjectName("dayCounterEditButton")
        self.edit_button.setToolTip("编辑事件")
        self.edit_button.setAccessibleName("编辑事件")
        self.edit_button.clicked.connect(lambda: on_edit(self.event_id))
        self.delete_button = _EventButton(self)
        self.delete_button.setObjectName("dayCounterDeleteButton")
        self.delete_button.setProperty("variant", "danger")
        self.delete_button.setToolTip("删除事件")
        self.delete_button.setAccessibleName("删除事件")
        self.delete_button.clicked.connect(lambda: on_delete(self.event_id))
        for button in (self.edit_button, self.delete_button):
            button.setFixedSize(30, 26)
            button.setIconSize(QSize(16, 16))
            actions.addWidget(button)
        outer.addLayout(actions)
        self.buttons = (self.pin_button, self.edit_button, self.delete_button)
        self._event = None
        self.event_id = None
        self.refresh_icons()

    @staticmethod
    def _set_text(label, text):
        label.setText(" ".join(text.splitlines()))
        label.setAccessibleName(text)
        # Qt detects rich text in tooltips, including pasted event names and notes.
        label.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>" if text else "")

    def set_event(self, event):
        # Restore the stored state even if an attempted pin failed and the event is unchanged.
        pinned = event["pinned"]
        self.pin_button.setChecked(pinned)
        if self._event == event:
            return
        previous = self._event
        if previous and previous["id"] != event["id"]:
            # A wheel gesture can recycle the row between pressing and releasing a button.
            for button in self.buttons:
                button.setDown(False)
        self._event = event
        self.event_id = event["id"]
        self._set_text(self.title_label, event["title"])
        self.date_label.setText(event["date"] + ("  ·" if event["note"] else ""))
        self._set_text(self.note_label, event["note"])
        self.pin_badge.setVisible(pinned)
        action = "取消置顶" if pinned else "置顶"
        self.pin_button.setText(action)
        self.pin_button.setToolTip("取消固定" if pinned else "将事件固定在列表前部")

        days = event["days_left"]
        if previous and previous["days_left"] == days:
            return
        if days == 0:
            self.countdown_label.setStyleSheet("color: theme(success); font-size: 18px; font-weight: bold;")
            self.countdown_label.setText("今天")
            self.countdown_label.setAccessibleName("今天")
        else:
            label, color = ("还有", "link") if days > 0 else ("已过", "warning")
            if not previous or previous["days_left"] * days <= 0:
                self.countdown_label.setStyleSheet(f"color: theme({color}); font-size: 13px;")
            self.countdown_label.setText(f'{label} <b style="font-size: 22px">{abs(days)}</b> 天')
            self.countdown_label.setAccessibleName(f"{label} {abs(days)} 天")

    def refresh_icons(self):
        palette = theme.current_palette()
        self.edit_button.setIcon(line_icon("edit", palette.color(QPalette.ButtonText).name(), 16))
        self.delete_button.setIcon(line_icon("trash", palette.color(QPalette.BrightText).name(), 16))


class _EventList(QScrollArea):
    """Keep a full-length scrollbar and recycle native rows just outside the viewport."""

    def __init__(self, on_edit, on_delete, on_pin):
        super().__init__()
        self._actions = (on_edit, on_delete, on_pin)
        self._events = []
        self._first = 0
        self.cards = []
        self.setObjectName("dayCounterScroll")
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("dayCounterList")
        self.setWidget(content)

    def _release_focus(self, parent):
        # The scroll area's own focusWidget() can be stale while the user types in the search box.
        focus = self.window().focusWidget()
        if focus is not None and parent.isAncestorOf(focus):
            self.setFocus(Qt.OtherFocusReason)

    def set_events(self, events, *, keep_position):
        # Hiding a focused button makes Qt focus the next row and scroll it into view.
        self._release_focus(self.widget())
        self._events = events
        if not keep_position:
            self._first = 0
            self.verticalScrollBar().setValue(0)
        self._layout_rows()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_rows()

    def _layout_rows(self):
        height = EventCard.HEIGHT
        view = self.viewport()
        # Allow for a partial row and one buffer row on each side. Retain spare rows across searches.
        capacity = (view.height() + height - 1) // height + 3
        count = min(len(self._events), capacity)
        for card in self.cards[count:]:
            self._release_focus(card)
            card.hide()
        while len(self.cards) > capacity:
            self.cards.pop().deleteLater()
        while len(self.cards) < count:
            self.cards.append(EventCard(*self._actions, parent=self.widget()))
        total_height = len(self._events) * height
        if total_height < view.height():
            # Short lists need the normal background below the last row.
            self.widget().setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.widget().resize(view.width(), max(view.height(), total_height))
        self._sync_rows(self.verticalScrollBar().value(), refresh=True)

    def scrollContentsBy(self, dx, dy):
        # The theme can reset this flag. With full rows covering the viewport Qt can reuse
        # the existing pixels and repaint only the strip exposed by scrolling.
        bar = self.verticalScrollBar()
        self.widget().setAttribute(Qt.WA_OpaquePaintEvent, bool(self._events) and bar.maximum() > 0)
        super().scrollContentsBy(dx, dy)
        self._sync_rows(bar.value())

    def _sync_rows(self, value, *, refresh=False):
        height = EventCard.HEIGHT
        count = min(len(self._events), len(self.cards))
        first = min(max(0, value // height - 1), len(self._events) - count)
        shift = first - self._first
        if not refresh and not shift:
            return
        self._first = first
        offsets = range(count)
        if not refresh and count == len(self.cards) and abs(shift) < count:
            # Keep overlapping rows intact and move the departing buttons in Qt's Tab order too.
            self.cards = self.cards[shift:] + self.cards[:shift]
            offsets = range(count - shift, count) if shift > 0 else range(-shift)
            previous = self.cards[offsets.start - 1].delete_button if offsets.start else self
            for offset in offsets:
                for button in self.cards[offset].buttons:
                    QWidget.setTabOrder(previous, button)
                    previous = button

        for offset in offsets:
            index = first + offset
            event = self._events[index]
            card = self.cards[offset]
            if card.event_id != event["id"]:
                self._release_focus(card)
            card.set_event(event)
            card.setGeometry(0, index * height, self.widget().width(), height)
            card.show()


class DayCounterPage(BasePage):
    FILTERS = ("全部", "即将", "已过")

    def __init__(self, app):
        super().__init__(app)
        self._events = []
        self._empty = None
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
        self.batch_button = QPushButton("批量录入")
        self.batch_button.setObjectName("dayCounterBatch")
        self.batch_button.setIcon(line_icon("clipboard", self._toolbar_icon_color(), 16))
        self.batch_button.clicked.connect(self._open_batch)
        actions.addWidget(self.batch_button)
        self.add_button = QPushButton("添加事件")
        self.add_button.setObjectName("dayCounterAdd")
        self.add_button.setProperty("variant", "primary")
        self.add_button.setIcon(line_icon("plus", theme.current_palette().color(
            QPalette.HighlightedText).name(), 16))
        self.add_button.setIconSize(QSize(16, 16))
        self.add_button.clicked.connect(self._add_event)
        actions.addWidget(self.add_button)
        for widget in (self.search_input, self.refresh_button, self.batch_button, self.add_button):
            widget.setFixedHeight(34)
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
        list_layout.setContentsMargins(0, 4, 0, 4)
        self.scroll = _EventList(self._edit_event, self._confirm_delete, self._set_pinned)
        self.list_layout = QVBoxLayout(self.scroll.widget())
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(0)
        self.list_layout.addStretch(1)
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

    def _reload(self, *, keep_position=False):
        try:
            self._events = day_counter.list_events()
            self._load_error = ""
        except day_counter.DayCounterError as exc:
            self._events = []
            self._load_error = str(exc)
        self._render_events(keep_position=keep_position)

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

    def _render_events(self, *_args, keep_position=False):
        if self._empty is not None:
            self.list_layout.removeWidget(self._empty)
            self._empty.hide()
            self._empty.deleteLater()
            self._empty = None

        events = self._filtered_events()
        self.scroll.set_events(events, keep_position=keep_position)
        upcoming = sum(1 for event in self._events if event["days_left"] >= 0)
        past = len(self._events) - upcoming
        self.summary_label.setText(f"共 {len(self._events)} 个 · 即将 {upcoming} 个 · 已过 {past} 个")
        if not events:
            if self._load_error:
                message, action = self._load_error, "请点击刷新重试"
            elif self._events:
                message, action = "没有符合当前条件的事件", "可清除搜索内容或切换筛选"
            else:
                message, action = "还没有倒数日", "添加一个目标日期，开始记录剩余天数"
            self._empty = self._empty_state(message, action)
            self.list_layout.insertWidget(0, self._empty)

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
        self._open_editor()

    def _open_batch(self):
        dialog = BatchDialog(self)
        if dialog.exec() == QDialog.Accepted:
            counts = dialog.result_counts
            self._reload()
            self.app.toast(f"已新增 {counts['added']} 条，跳过 {counts['skipped']} 条重复事件", "success")
        dialog.deleteLater()

    def _edit_event(self, event_id):
        event = next((item for item in self._events if item["id"] == event_id), None)
        if event is None:
            self._reload()
            return
        self._open_editor(event)

    def _open_editor(self, event=None):
        dialog = EventDialog(event, self)
        if dialog.exec() == QDialog.Accepted:
            self._reload(keep_position=event is not None)
            self.app.toast("倒数日已保存", "success")
        dialog.deleteLater()

    def _set_pinned(self, event_id, pinned):
        try:
            day_counter.set_pinned(event_id, bool(pinned))
        except (day_counter.DayCounterError, day_counter.DayCounterInputError) as exc:
            self.app.toast(str(exc), "error")
        else:
            self.app.toast("已置顶" if pinned else "已取消置顶", "success")
        self._reload(keep_position=True)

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
            self._reload(keep_position=True)
            return
        self._reload(keep_position=True)
        self.app.toast("倒数日已删除", "success")

    def on_show(self):
        self._reload()

    def on_theme_changed(self):
        color = self._toolbar_icon_color()
        self.refresh_button.setIcon(line_icon("refresh", color, 16))
        self.batch_button.setIcon(line_icon("clipboard", color, 16))
        self.add_button.setIcon(line_icon("plus", theme.current_palette().color(
            QPalette.HighlightedText).name(), 16))
        for card in self.scroll.cards:
            card.refresh_icons()

    def _apply_styles(self):
        self.setStyleSheet("""
            QFrame#dayCounterToolbar { background: palette(base); border: 1px solid palette(shadow); border-radius: 10px; }
            QFrame#dayCounterListFrame { background: palette(base); border: 1px solid palette(mid); border-radius: 10px; }
            QPushButton#dayCounterFilter { background: palette(alternate-base); color: palette(text); border: 1px solid palette(mid); border-radius: 6px; padding: 4px 12px; }
            QPushButton#dayCounterFilter:hover { border-color: palette(highlight); color: palette(link); }
            QPushButton#dayCounterFilter:checked { background: palette(midlight); color: palette(link); border-color: palette(highlight); }
            QLabel#dayCounterSummary { color: palette(placeholder-text); font-size: 12px; }
            QFrame#dayCounterEvent { background: palette(base); border-bottom: 1px solid palette(shadow); }
            QFrame#dayCounterEvent:hover { background: palette(alternate-base); }
            QLabel#dayCounterEventTitle { color: palette(text); font-size: 15px; font-weight: bold; }
            QLabel#dayCounterDate, QLabel#dayCounterNote { color: palette(placeholder-text); font-size: 12px; }
            QLabel#dayCounterPinBadge { color: palette(link); background: palette(midlight); border: 1px solid palette(mid); border-radius: 4px; padding: 2px 6px; font-size: 11px; }
            QFrame#dayCounterEvent QPushButton { padding: 0; }
            QPushButton#dayCounterPinButton { font-size: 12px; }
            QPushButton#dayCounterPinButton:checked { background: palette(midlight); color: palette(link); border-color: palette(link); }
            QPushButton#dayCounterDeleteButton:hover { background: theme(danger_soft); border-color: theme(danger); }
            QFrame#dayCounterEmpty { background: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 6px; }
            QLabel#dayCounterEmptyTitle { color: palette(text); font-size: 14px; font-weight: bold; background: transparent; }
            QLabel#dayCounterEmptyHint { color: palette(placeholder-text); font-size: 12px; background: transparent; }
        """)

"""Independent sidecar folders: preview choices, then update music tag drafts."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from gui_qt import table_columns, table_sort
from gui_qt.common import post_to_main, run_bg
from music.tags_io import Pic
from toolbox.music_sidecar import SidecarError, SidecarSession


class MusicSidecarDialog(QDialog):
    def __init__(self, page, rows):
        super().__init__(page)
        self.setWindowTitle("歌词封面匹配")
        self.setProperty("windowSurface", True)
        self.resize(900, 640)
        self.setMinimumSize(640, 480)
        self.page = page
        self.targets = tuple(rows)
        self.applied = 0
        self._closed = self._running = False
        self._cancel = threading.Event()
        self._session = SidecarSession()
        self._preview = self._before = None
        self._records = []
        self._by_id = {}
        self._choices = {}
        self.finished.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self._inputs = []
        self.lyric_dir = self._folder_row(layout, "歌词目录")
        self.cover_dir = self._folder_row(layout, "封面目录")
        options = QHBoxLayout()
        self.recursive = QCheckBox("包含子文件夹")
        self.recursive.setChecked(True)
        self.recursive.toggled.connect(self._invalidate)
        self._inputs.append(self.recursive)
        options.addWidget(self.recursive)
        options.addStretch()
        self.preview_btn = QPushButton("预览匹配")
        self.preview_btn.clicked.connect(self._scan)
        self._inputs.append(self.preview_btn)
        options.addWidget(self.preview_btn)
        layout.addLayout(options)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["音频文件", "歌词", "封面"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.itemSelectionChanged.connect(self._show_choices)
        self._sorter = table_sort.install(self.table, rows=self._records, skip_columns=())
        table_columns.configure_table_columns(
            self.table, minimums={0: 180, 1: 180, 2: 180}, stretch=(0, 1, 2))
        layout.addWidget(self.table, 1)
        footer = QHBoxLayout()
        footer.addStretch()
        layout.addLayout(footer)
        choices = QFormLayout()
        choices.setHorizontalSpacing(8)
        choices.setVerticalSpacing(8)
        self.lyric_choice = self._combo("lyrics")
        self.cover_choice = self._combo("covers")
        choices.addRow("当前行歌词", self.lyric_choice)
        choices.addRow("当前行封面", self.cover_choice)
        layout.addLayout(choices)
        note = QLabel("选择表格行后可调整候选；已有歌词会替换，封面会追加。仅填入草稿，仍需保存标签。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.progress = QProgressBar()
        self.progress.hide()
        layout.addWidget(self.progress)
        self.info = QLabel(f"本次匹配 {len(rows)} 个文件；可只选择歌词或封面目录。")
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.PlainText)
        layout.addWidget(self.info)
        buttons = QHBoxLayout()
        buttons.addStretch()
        button_box = QDialogButtonBox()
        self.cancel_btn = button_box.addButton("关闭", QDialogButtonBox.ActionRole)
        self.cancel_btn.clicked.connect(self._cancel_or_close)
        # A single role preserves the cancel-before-apply insertion order.
        self.apply_btn = button_box.addButton("填入草稿", QDialogButtonBox.ActionRole)
        self.apply_btn.setProperty("variant", "primary")
        self.apply_btn.setDefault(True)
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._apply)
        buttons.addWidget(button_box)
        layout.addLayout(buttons)
        screen = self.screen().availableGeometry()
        self.resize(min(self.width(), screen.width()), min(self.height(), screen.height()))
        center = page.mapToGlobal(page.rect().center())
        self.move(max(screen.left(), min(center.x() - self.width() // 2, screen.right() - self.width() + 1)),
                  max(screen.top(), min(center.y() - self.height() // 2, screen.bottom() - self.height() + 1)))
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(button is self.apply_btn)
        self._show_choices()

    def _folder_row(self, layout, label):
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel(label))
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText("可选：选择独立文件夹")
        edit.textChanged.connect(self._invalidate)
        row.addWidget(edit, 1)
        browse = QPushButton("选择目录")
        def pick():
            folder = QFileDialog.getExistingDirectory(self, f"选择{label}", edit.text())
            if folder:
                edit.setText(folder)
                edit.setToolTip(folder)
                edit.setCursorPosition(len(folder))
        browse.clicked.connect(pick)
        row.addWidget(browse)
        clear = QPushButton("清除")
        clear.clicked.connect(edit.clear)
        row.addWidget(clear)
        self._inputs.extend((edit, browse, clear))
        layout.addLayout(row)
        return edit

    def _combo(self, kind):
        combo = QComboBox()
        combo.setMinimumWidth(160)
        combo.setMinimumContentsLength(8)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.setFocusPolicy(Qt.StrongFocus)
        combo.currentIndexChanged.connect(lambda _index: self._choose(kind))
        combo.editTextChanged.connect(lambda _text: self._choose(kind))
        return combo

    def _finish(self, *_args):
        if self._closed:
            return
        self._closed = True
        self._cancel.set()
        if not self._running:
            self._release()

    def _release(self):
        self._session.close()
        self.targets = ()
        self._preview = self._before = None
        self._records.clear()
        self._by_id.clear()
        self._choices.clear()
        if getattr(self.page, "_sidecar_dialog", None) is self:
            self.page._sidecar_dialog = None
        self.deleteLater()

    def _cancel_or_close(self):
        if self._running:
            self._cancel.set()
            self.cancel_btn.setEnabled(False)
            self.info.setText("正在取消，草稿保持不变")
        else:
            self.reject()

    def _invalidate(self, *_args):
        self._cancel.set()
        self._preview = self._before = None
        self._choices.clear()
        self._by_id.clear()
        self._records.clear()
        if hasattr(self, "apply_btn"):
            self.apply_btn.setEnabled(False)
            self.table.setRowCount(0)
            self._show_choices()
            self.info.setText("目录或范围已变化，请重新预览")

    def _capture(self):
        live = {id(row): row for row in self.page._rows}
        if any(live.get(id(row)) is not row for row in self.targets):
            raise SidecarError("changed")
        result = []
        for row in self.targets:
            tags = row["tags"]
            result.append({"id": str(id(row)), "path": row["path"],
                "title": str(tags.get("title") or ""),
                "artist": str(tags.get("artist") or ""),
                "lyrics": str(tags.get("lyrics") or ""),
                "pictures": [Pic(p.data, p.mime, p.type, p.desc)
                             for p in row.get("pictures") or ()]})
        return result

    @staticmethod
    def _signature(targets):
        return tuple(sorted((row["id"], row["path"], row["title"], row["artist"],
            row["lyrics"], tuple((p.data, p.mime, p.type, p.desc) for p in row["pictures"]))
            for row in targets))

    def _busy(self, busy):
        self._running = busy
        for widget in self._inputs:
            widget.setEnabled(not busy)
        self.table.setEnabled(not busy)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.setText("取消操作" if busy else "关闭")
        self.progress.setVisible(busy)
        if busy:
            self.progress.setRange(0, 0)
            self.apply_btn.setEnabled(False)
            self.lyric_choice.setEnabled(False)
            self.cover_choice.setEnabled(False)
        else:
            self._show_choices()
            self._update_count()

    def _start(self, work, done):
        self._cancel = threading.Event()
        cancel = self._cancel
        self._busy(True)
        def check():
            if cancel.is_set():
                raise InterruptedError()
        def progress(value, total):
            def update():
                if not self._closed and self._cancel is cancel and not cancel.is_set():
                    self.progress.setRange(0, total if total > 0 else 0)
                    if total > 0:
                        self.progress.setValue(value)
            post_to_main(update)
        def job():
            try:
                return work(check, progress), ""
            except InterruptedError:
                return None, "cancelled"
            except SidecarError as exc:
                return None, exc.reason
            except Exception:
                return None, "unavailable"
            finally:
                if self._closed:
                    self._session.close()
        def completed(result, error):
            self._running = False
            if self._closed:
                self._release()
                return
            self._busy(False)
            value, reason = result if not error and result else (None, "unavailable")
            if cancel.is_set() or reason:
                self._preview = self._before = None
                self.apply_btn.setEnabled(False)
                messages = {"cancelled": "已取消，草稿保持不变",
                    "changed": "文件或草稿已变化，请重新预览",
                    "limit": "文件数量或大小超限，请缩小范围后重试",
                    "timeout": "处理超时，请缩小目录范围后重试",
                    "input": "请使用本地普通目录及支持的歌词、图片文件",
                    "image": "封面校验失败，请更换图片后重试"}
                self.info.setText(messages.get("cancelled" if cancel.is_set() else reason,
                    "无法安全完成读取，请检查文件后重试"))
                return
            try:
                done(value)
            except SidecarError:
                self._preview = self._before = None
                self.apply_btn.setEnabled(False)
                self.info.setText("文件或草稿已变化，请重新预览")
        try:
            started = run_bg(job, completed, owner=self.page)
        except Exception:
            started = None
        if started is None:
            cancel.set()
            self._preview = self._before = None
            self._busy(False)
            self.info.setText("任务无法开始，请重新打开窗口")

    def _scan(self):
        if self._running:
            return
        self._invalidate()
        lyric, cover = self.lyric_dir.text().strip(), self.cover_dir.text().strip()
        if not lyric and not cover:
            self.info.setText("请至少选择一个歌词或封面目录")
            return
        try:
            targets = self._capture()
        except SidecarError:
            self.info.setText("目标文件已变化，请关闭后重新选择文件")
            return
        before = self._signature(targets)
        recursive = self.recursive.isChecked()
        self.info.setText("正在扫描并匹配目录，关闭窗口可取消")
        def work(check, progress):
            return self._session.preview(targets, lyric_dirs=[lyric] if lyric else [],
                cover_dirs=[cover] if cover else [], recursive=recursive,
                check=check, progress=progress)
        def done(result):
            if self._signature(self._capture()) != before:
                raise SidecarError("changed")
            self._before = before
            self._preview = result["preview"]
            self._records[:] = result["rows"]
            self._by_id = {row["id"]: row for row in self._records}
            existing = {row["id"]: row for row in targets}
            for row in self._records:
                self._choices[row["id"]] = {kind: (row[kind][0]["id"]
                    if len(row[kind]) == 1 and not existing[row["id"]][field] else "")
                    for kind, field in (("lyrics", "lyrics"), ("covers", "pictures"))}
            self._render()
            self.info.setText("预览已生成：重名候选和已有内容默认跳过，请逐行确认。")
        self._start(work, done)

    def _render(self):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._records))
        for index, record in enumerate(self._records):
            for column, text in enumerate((record["filename"],
                    self._choice_text(record, "lyrics"), self._choice_text(record, "covers"))):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, record["id"])
                item.setToolTip(text)
                self.table.setItem(index, column, item)
        self._sorter.reapply()
        self.table.blockSignals(False)
        if self.table.rowCount():
            self.table.selectRow(0)
        self._show_choices()
        self._update_count()

    def _choice_text(self, record, kind):
        selected = self._choices[record["id"]][kind]
        candidate = next((c for c in record[kind] if c["id"] == selected), None)
        return candidate["name"] if candidate else ("未匹配" if not record[kind]
            else f"跳过（{len(record[kind])} 个候选）")

    def _current(self):
        item = self.table.item(self.table.currentRow(), 0)
        return self._by_id.get(item.data(Qt.UserRole)) if item else None

    def _show_choices(self):
        record = self._current()
        for kind, combo in (("lyrics", self.lyric_choice), ("covers", self.cover_choice)):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("跳过，保留原内容", "")
            candidates = record[kind] if record else []
            for candidate in candidates:
                source = "同文件名" if candidate["match"] == "filename" else "同标题"
                text = f"{candidate['name']}（{source}）"
                combo.addItem(text, candidate["id"])
                combo.setItemData(combo.count() - 1, text, Qt.ToolTipRole)
            combo.setEditable(len(candidates) > 12)
            combo.setInsertPolicy(QComboBox.NoInsert)
            if combo.isEditable():
                combo.completer().setFilterMode(Qt.MatchContains)
            combo.setCurrentIndex(max(0, combo.findData(
                self._choices.get(record["id"], {}).get(kind, "") if record else "")))
            combo.setEnabled(bool(candidates) and not self._running)
            combo.setToolTip(combo.currentText())
            combo.blockSignals(False)

    def _choose(self, kind):
        record = self._current()
        if not record or self._running:
            return
        combo = self.lyric_choice if kind == "lyrics" else self.cover_choice
        valid = combo.currentIndex() >= 0 and combo.currentText() == combo.itemText(combo.currentIndex())
        self._choices[record["id"]][kind] = (combo.currentData() or "") if valid else ""
        combo.setToolTip(combo.currentText())
        column = 1 if kind == "lyrics" else 2
        item = self.table.item(self.table.currentRow(), column)
        item.setText(self._choice_text(record, kind))
        item.setToolTip(item.text())
        self._update_count()

    def _update_count(self):
        count = sum(bool(choice["lyrics"] or choice["covers"]) for choice in self._choices.values())
        valid = all(combo.currentIndex() >= 0 and combo.currentText() == combo.itemText(combo.currentIndex())
                    for combo in (self.lyric_choice, self.cover_choice))
        self.apply_btn.setText(f"填入草稿（{count}）" if count else "填入草稿")
        self.apply_btn.setEnabled(bool(count and valid and self._preview and not self._running))

    def _apply(self):
        if self._running or not self._preview:
            return
        if any(combo.currentIndex() < 0 or combo.currentText() != combo.itemText(combo.currentIndex())
               for combo in (self.lyric_choice, self.cover_choice)):
            self.info.setText("请从下拉候选中确认选择，或选择跳过")
            return
        try:
            targets = self._capture()
            if self._signature(targets) != self._before:
                raise SidecarError("changed")
        except SidecarError:
            self._invalidate()
            self.info.setText("目标文件或草稿已变化，请重新预览")
            return
        before, token = self._before, self._preview
        selections = [{"id": identifier, "lyric": choice["lyrics"], "cover": choice["covers"]}
                      for identifier, choice in self._choices.items()]
        self.info.setText("正在校验所选歌词和封面，完成后填入草稿")
        def work(check, progress):
            return self._session.materialize(token, selections=selections, targets=targets,
                check=check, progress=progress)
        def done(result):
            if self._signature(self._capture()) != before:
                raise SidecarError("changed")
            live = {str(id(row)): row for row in self.targets}
            staged = []
            for update in result["updates"]:
                row = live[update["id"]]
                tags = dict(row["tags"])
                pictures = list(row.get("pictures") or ())
                if "lyrics" in update:
                    tags["lyrics"] = update["lyrics"]
                if "picture" in update:
                    pictures.append(update["picture"])
                staged.append((row, tags, pictures, "picture" in update))
            for row, tags, pictures, changed_pictures in staged:
                row["tags"] = tags
                if changed_pictures:
                    row["pictures"] = pictures
                    row["pictures_dirty"] = True
                row["dirty"] = True
            self.applied = len(staged)
            self.accept()
        self._start(work, done)

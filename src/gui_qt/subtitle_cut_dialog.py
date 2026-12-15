"""视频操作页的非模态字幕选段窗口。"""
from __future__ import annotations

import threading
from html import escape
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QSize, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
    QHBoxLayout, QLabel, QLineEdit, QListView, QMessageBox, QProgressBar,
    QPushButton, QVBoxLayout,
)

from gui_qt.common import run_bg
from toolbox.video_subtitles import SUBTITLE_SUFFIXES, load_video_subtitles


def _clock(ms):
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, frac = divmod(rest, 1000)
    return (f"{hours:02d}:" if hours else "") + f"{minutes:02d}:{seconds:02d}.{frac:03d}"


class _CueModel(QAbstractListModel):
    """只为可视行生成文字，长录播无需创建数万件列表控件。"""
    cues = ()
    match = None

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.cues)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.cues):
            return None
        cue = self.cues[index.row()]
        if role == Qt.DisplayRole:
            return f"{_clock(cue.start)} → {_clock(cue.end)}    {cue.text}"
        if role == Qt.FontRole and index.row() == self.match:
            font = QFont()
            font.setBold(True)
            font.setUnderline(True)
            return font
        if role == Qt.ToolTipRole:
            return f"<p>{escape(cue.text)}</p>"
        return None

    def highlight(self, row):
        previous, self.match = self.match, row
        for n in (previous, row):
            if n is not None:
                index = self.index(n)
                self.dataChanged.emit(index, index, [Qt.FontRole])

    def replace(self, cues):
        self.beginResetModel()
        self.cues = cues
        self.match = None
        self.endResetModel()


class SubtitleCutDialog(QDialog):
    seekRequested = Signal(int)
    addRequested = Signal(object)
    exportRequested = Signal(object, object, bool)

    def __init__(self, parent, video, duration_ms, out_dir):
        super().__init__(parent)
        self.video = Path(video)
        self.duration_ms = duration_ms
        self.out_dir = out_dir
        self.track = None
        self._matches = None
        self._cancel = threading.Event()
        self.finished.connect(lambda _: self._cancel.set())
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setProperty("windowSurface", True)
        self.setWindowTitle("字幕选段")
        self.setMinimumSize(420, 300)
        bounds = parent.window().frameGeometry()
        self.resize(QSize(900, 640).boundedTo(bounds.size()).boundedTo(self.screen().availableSize()))
        self.move(bounds.center() - self.rect().center())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        source = QHBoxLayout()
        source.setSpacing(8)
        source.addWidget(QLabel("字幕文件"))
        self.filename = QLineEdit()
        self.filename.setReadOnly(True)
        self.filename.setAccessibleName("当前字幕文件")
        source.addWidget(self.filename, 1)
        self.browse = QPushButton("选择字幕")
        self.browse.clicked.connect(self._browse)
        source.addWidget(self.browse)
        self.retry = QPushButton("重试")
        self.retry.clicked.connect(lambda: self._load(self._requested))
        source.addWidget(self.retry)
        layout.addLayout(source)
        self.busy = QProgressBar()
        self.busy.setRange(0, 0)
        layout.addWidget(self.busy)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)

        search = QHBoxLayout()
        search.setSpacing(8)
        search.addWidget(QLabel("查找"))
        self.query = QLineEdit()
        self.query.setMaxLength(512)
        self.query.setClearButtonEnabled(True)
        self.query.setAccessibleName("查找字幕")
        self.query.setPlaceholderText("输入关键词，按回车查找")
        self.query.returnPressed.connect(self._find)
        self.query.textChanged.connect(self._reset_search)
        search.addWidget(self.query, 1)
        self.hits = QLabel()
        search.addWidget(self.hits)
        self.find_btn = QPushButton("下一个")
        self.find_btn.clicked.connect(self._find)
        search.addWidget(self.find_btn)
        layout.addLayout(search)

        self.model = _CueModel(self)
        self.list = QListView()
        self.list.setObjectName("subtitleCues")
        self.list.setAccessibleName("字幕时间与正文")
        self.list.setModel(self.model)
        self.list.setUniformItemSizes(True)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.selectionModel().selectionChanged.connect(self._update_selection)
        self.list.doubleClicked.connect(lambda idx: self.seekRequested.emit(self.model.cues[idx.row()].start))
        self.setStyleSheet(
            "QListView#subtitleCues { background: palette(base); border: 1px solid palette(mid);"
            " border-radius: 6px; selection-background-color: palette(highlight);"
            " selection-color: palette(highlighted-text); }"
            "QListView#subtitleCues::item { padding: 6px 8px; }"
            "QListView#subtitleCues::item:selected { background: palette(highlight);"
            " color: palette(highlighted-text); }"
        )
        layout.addWidget(self.list, 1)
        options = QHBoxLayout()
        self.separate = QCheckBox("每句单独成段")
        self.separate.toggled.connect(self._update_selection)
        options.addWidget(self.separate)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        options.addWidget(self.summary, 1)
        layout.addLayout(options)
        bar = QDialogButtonBox()
        bar.addButton("取消", QDialogButtonBox.RejectRole).clicked.connect(self.reject)
        self.add_btn = bar.addButton("添加到切割", QDialogButtonBox.ApplyRole)
        self.add_btn.setToolTip("保留已有标记，添加选中区间供调整或拼接")
        self.add_btn.clicked.connect(self._add)
        self.export_btn = bar.addButton("逐段导出", QDialogButtonBox.ApplyRole)
        self.export_btn.setProperty("variant", "primary")
        self.export_btn.setToolTip("仅将这次选中的字幕区间精确裁剪为独立 MP4")
        self.export_btn.clicked.connect(self._export)
        layout.addWidget(bar)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self._load(None)

    def _browse(self):
        filters = " ".join("*" + suffix for suffix in SUBTITLE_SUFFIXES)
        path, _ = QFileDialog.getOpenFileName(self, "选择字幕", str(self.video.parent),
                                              f"带时间码的字幕 ({filters})")
        if path and not self._cancel.is_set():
            self._load(Path(path))

    def _load(self, path):
        self._requested = path
        self.track = None
        self.model.replace(())
        self.query.clear()
        self.filename.clear()
        self.filename.setToolTip("")
        self.status.setText("读取字幕中…")
        self.browse.setEnabled(False)
        self.retry.hide()
        self.busy.show()
        self._update_selection()
        video, duration, cancelled = self.video, self.duration_ms, self._cancel.is_set

        def done(track, error):
            if cancelled():
                return
            self.busy.hide()
            self.browse.setEnabled(True)
            self.retry.setVisible(bool(error))
            if not track:
                self.status.setText(error or "未找到同名字幕，请点「选择字幕」载入本地文件。")
                return
            self.track = track
            self.model.replace(track.cues)
            self.filename.setText(track.name)
            self.filename.setToolTip(str(path or video.with_name(track.name)))
            note = f"共 {len(track.cues):,} 句"
            if track.skipped:
                note += f"，已跳过 {track.skipped} 句"
            if track.clipped:
                note += f"，{track.clipped} 句已截到片尾"
            self.status.setText(note + "。Shift 连选，Ctrl 多选，双击定位视频。连续字幕默认合为一段。")
            self._update_selection()

        run_bg(lambda: load_video_subtitles(video, duration, path, cancel=cancelled),
               done, owner=self.parentWidget())

    def _reset_search(self):
        self.hits.clear()
        self.model.highlight(None)
        self.find_btn.setEnabled(bool(self.track and self.query.text().strip()))
        self._matches = None

    def _find(self):
        word = self.query.text().strip().casefold()
        if not word or not self.track:
            return
        if self._matches is None:
            self._matches = [i for i, cue in enumerate(self.track.cues) if word in cue.text.casefold()]
            self._match = 0
        if not self._matches:
            self.hits.setText("无匹配")
            return
        index = self.model.index(self._matches[self._match])
        # 查找只标出命中行，保持原生 Shift 连选的起点。
        self.model.highlight(index.row())
        self.list.scrollTo(index, QAbstractItemView.PositionAtCenter)
        self.hits.setText(f"{self._match + 1}/{len(self._matches)}")
        self._match = (self._match + 1) % len(self._matches)

    def _update_selection(self):
        self.query.setEnabled(bool(self.track))
        self.find_btn.setEnabled(bool(self.track and self.query.text().strip()))
        self.rows = [i.row() for i in self.list.selectedIndexes()]
        try:
            self.parts = self.track.intervals(self.rows, separate=self.separate.isChecked()) if self.track else []
            duration = sum(end - start for start, end in self.parts)
            self.summary.setText(f"已选 {len(self.rows):,} 句 · {len(self.parts)} 段 · {_clock(duration)}")
        except ValueError as exc:
            self.parts = []
            self.summary.setText(str(exc))
        self.add_btn.setEnabled(bool(self.parts))
        self.export_btn.setEnabled(bool(self.parts))

    def _add(self):
        if self.parts:
            self.addRequested.emit(self.parts)
            self.accept()

    def _export(self):
        if not self.parts:
            return
        box = QMessageBox(self)
        box.setWindowTitle("逐段导出")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"将所选 {len(self.parts)} 段分别导出为 MP4？")
        box.setInformativeText(f"仅精确裁剪本次选区，保留原视频。\n输出目录  {self.out_dir}")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.addButton("逐段导出", QMessageBox.AcceptRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if self._cancel.is_set():
            return
        clicked = box.clickedButton()
        if clicked is not None and box.buttonRole(clicked) == QMessageBox.AcceptRole:
            self.exportRequested.emit(self.track, self.rows, self.separate.isChecked())
            self.accept()

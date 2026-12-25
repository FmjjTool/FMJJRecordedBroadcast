"""音乐服务 · 音乐标签页：原生标签编辑器（对齐 musictag）。

右侧文件列表 + 左侧标签表单：读取/编辑/保存音频标签（mutagen 多格式），
支持四平台网络匹配、批量自动匹配、封面/歌词搜索、XLSX 表格匹配、
批量改名、查找替换、乱码修复、多图管理与标签历史。
"""

from __future__ import annotations

import os
import re
import threading
import json
import copy

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QAction, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout,
    QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMenuBar,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy,
    QSpinBox, QSplitter, QStyle,
    QTableWidget, QTableWidgetItem, QToolBar, QVBoxLayout, QWidget,
)

from gui_qt import table_columns, table_sort
from gui_qt.auto_hide_label import AutoHideLabel
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.safe_image import ImageSafetyError, image_qpixmap
from gui_qt.pages.music_tag_dialogs import (
    AutoMatchDialog, BatchRenameDialog, CombinedSearchDialog, CoverSearchDialog,
    EncodingFixDialog, FindReplaceDialog, HistoryDialog, LyricSearchDialog,
    PicturesDialog, TagSettingsDialog, clean_lrc, adjust_lrc_offset,
)
from music import tag_history, tag_search, tags_io
from music.tag_match_rules import CREDIT_FIELDS, changed_fields, suggested_credits
from music.tag_settings import DEFAULTS as _TAG_DEFAULTS
from music.picture_import import PictureImportError, import_picture_files
from toolbox.music_tag_match import (
    XLSX_FIELD_LABELS, auto_map_field,
)

# 表格列：(字段键, 标题, 默认宽度)
COLUMNS = [
    ("filename", "文件名", 170), ("filedir", "目录", 120),
    ("tagtypes", "标签类型", 90), ("title", "标题", 150),
    ("artist", "艺术家", 130), ("album", "专辑", 130),
    ("albumartist", "专辑艺术家", 120), ("year", "发行日期", 112),
    ("trackstr", "音轨", 60), ("discstr", "碟号", 50),
    ("genre", "风格", 90), ("composer", "作曲家", 90),
    ("lyricist", "作词家", 90), ("comment", "注释", 110),
    ("haspicture", "封面", 50), ("lyrics", "歌词", 100),
    ("bitpersample", "位深", 50), ("channels", "声道", 50),
    ("samplerate", "采样率", 70), ("bitrate", "比特率", 70),
    ("durationinms", "时长", 80), ("updatetime", "修改时间", 130),
    ("bpm", "BPM", 60),
]

# 需要按数值（而不是文本）排序的列：音轨 3/12、采样率 44.1 kHz、时长 3:21 等
_NUMERIC_SORT_KEYS = {"year", "trackstr", "discstr", "bitpersample", "channels",
                      "samplerate", "bitrate", "durationinms", "bpm"}


def _numeric_sort_key(key: str, text: str):
    """数值型列 → 排序用数字；非数值列返回 None（交回通用文本/日期解析）。"""
    if key not in _NUMERIC_SORT_KEYS:
        return None
    s = str(text or "").strip()
    if not s or s in {"-", "—"}:
        return None
    if key == "year":
        date = tags_io.release_date(s)
        return int(date.replace("-", "").ljust(8, "0")) if date else None
    m = re.fullmatch(r"(\d+):(\d{2})(?::(\d{2}))?", s)
    if m:
        a, b, c = m.groups()
        return int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group()) if m else None


DEFAULT_SETTINGS = copy.deepcopy(_TAG_DEFAULTS)

EDIT_FIELDS = [
    ("title", "标题"), ("artist", "艺术家"), ("album", "专辑"),
    ("albumartist", "专辑艺术家"), ("year", "发行日期"),
]
EDIT_FIELDS_TAIL = [
    ("genre", "风格"), ("composer", "作曲家"), ("lyricist", "作词家"),
    ("comment", "注释"),
]


_CREDIT_INPUT_KEYS = ("title", "artist", "album", "track", "track_count", "lyrics")


def _credit_inputs(tags):
    return tuple(tags.get(key) for key in _CREDIT_INPUT_KEYS)


# ==================== 配置 ====================

# 加密音乐扩展名（交给 music_unlock 解密后再进入标签列表）
ENCRYPTED_EXTS = {
    ".ncm",
    ".qmc0", ".qmc2", ".qmc3", ".qmc4", ".qmc6", ".qmc8", ".qmcflac", ".qmcogg",
    ".mflac", ".mflac0", ".mgg", ".mgg0", ".mgg1",
    ".kgm", ".kgma", ".vpr", ".kwm", ".xm",
    ".tm0", ".tm2", ".tm3", ".tm6", ".x2m", ".x3m",
}


def _load_settings() -> dict:
    from toolbox.config_manager import music_tag_settings_readonly_session
    try:
        with music_tag_settings_readonly_session() as context:
            settings = dict(context["settings"], columns=context["columns"])
            settings["_revision"] = context["revision"]
            return settings
    except Exception:
        return dict(copy.deepcopy(DEFAULT_SETTINGS), _revision="")


def _save_settings(settings: dict):
    from toolbox.config_manager import save_music_tag_settings
    try:
        patch = {key: value for key, value in settings.items() if key in DEFAULT_SETTINGS}
        context = save_music_tag_settings(patch, settings.get("_revision", ""), columns=True)
        settings["_revision"] = context["revision"]
        return True
    except Exception:
        return False


# ==================== XLSX 导入匹配 ====================















class _XlsxDialog(QDialog):
    def __init__(self, parent, headers: list[str], rows: list[list[str]],
                 page_rows: list[dict]):
        super().__init__(parent)
        self.setWindowTitle("导入 XLSX 匹配歌曲")
        self.resize(960, 640)
        self.setMinimumSize(420, 300)
        self.headers = headers
        self.rows = rows
        self.page_rows = list(page_rows)
        self.applied = 0
        self._closed = self._running = self._pending = False
        self._cancel = threading.Event()
        self._snapshot = None
        self.finished.connect(self._finish)
        v = QVBoxLayout(self)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        v.addWidget(self.progress)

        lbl = QLabel("列映射（匹配字段：文件名 / 标题+艺术家；其余按需映射）：")
        lbl.setProperty("role", "muted")
        v.addWidget(lbl)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        self.map_cbs: list[QComboBox] = []
        for c, h in enumerate(headers):
            label = QLabel(f"{h or '列' + chr(65 + c)}：")
            cb = QComboBox()
            cb.addItem("（不使用）", "")
            for key, name in XLSX_FIELD_LABELS:
                cb.addItem(name, key)
            auto = auto_map_field(h)
            if auto:
                for k in range(cb.count()):
                    if cb.itemData(k) == auto:
                        cb.setCurrentIndex(k)
                        break
            cb.currentIndexChanged.connect(lambda _i: self._rematch())
            r, col = divmod(c, 3)
            grid.addWidget(label, r, col * 2)
            grid.addWidget(cb, r, col * 2 + 1)
            self.map_cbs.append(cb)
        wrap = QWidget()
        wrap.setLayout(grid)
        mapping_scroll = QScrollArea()
        mapping_scroll.setWidgetResizable(True)
        mapping_scroll.setMaximumHeight(180)
        mapping_scroll.setWidget(wrap)
        v.addWidget(mapping_scroll)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["音频文件", "匹配到", "匹配分", "状态"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # 行号 == self.page_rows 下标：排序时同步重排匹配记录，_apply 才能对上文件
        self._sorter = table_sort.install(self.table, rows=self.page_rows, skip_columns=())
        v.addWidget(self.table, 1)

        row2 = QHBoxLayout()
        self.info = QLabel("")
        self.info.setProperty("role", "muted")
        row2.addWidget(self.info, 1)
        apply_btn = QPushButton("填充匹配文件")
        apply_btn.setProperty("variant", "primary")
        self.apply_btn = apply_btn
        self.apply_btn.setEnabled(False)
        apply_btn.clicked.connect(self._apply)
        row2.addWidget(apply_btn)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        row2.addWidget(cancel)
        v.addLayout(row2)
        self._rematch()

    def _finish(self, *_args):
        self._closed = True
        self._cancel.set()

    def _payload(self):
        from toolbox.music_tag_operations import FIELDS
        return {"matrix": {"headers": self.headers, "rows": self.rows},
                "mapping": [cb.currentData() or "" for cb in self.map_cbs],
                "rows": [{"id": str(id(row)), "filename": os.path.basename(row["path"]),
                    "fields": {key: str((row.get("tags") or {}).get(key) or "") for key in FIELDS}}
                    for row in self.page_rows]}

    def _signature(self, payload):
        # A display sort may reorder rows; bind the original objects and values.
        value = dict(payload, rows=sorted(payload["rows"], key=lambda row: row["id"]))
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    def _rematch(self):
        if not hasattr(self, "apply_btn") or self._closed:
            return
        self._snapshot = None
        self.apply_btn.setEnabled(False)
        if self._running:
            self._pending = True
            self._cancel.set()
            return
        payload = self._payload()
        signature = self._signature(payload)
        self._running = True
        self.progress.show()
        self._pending = False
        self._cancel = threading.Event()
        cancel = self._cancel
        self.info.setText("正在匹配；仅生成草稿，关闭可取消")
        def job():
            from toolbox.music_tag_workflow import preview_matrix_owned
            return preview_matrix_owned(payload, is_cancelled=cancel.is_set)
        def done(result, error):
            self._running = False
            self.progress.hide()
            if self._closed:
                return
            if self._pending:
                self._rematch()
                return
            if error:
                self.info.setText("匹配失败：" + error)
                return
            if self._signature(self._payload()) != signature:
                self.info.setText("文件或映射已变化，请调整映射后重新预览")
                return
            matches = {entry["id"]: entry for entry in result["rows"]}
            self.table.setRowCount(0)
            for index, row in enumerate(self.page_rows):
                match = matches[str(id(row))]
                self.table.insertRow(index)
                values = (os.path.basename(row["path"]),
                    f"表格数据行 {match['source_row']-1}" if match["matched"] else "—",
                    f"{match['score']:.0f}" if match["matched"] else "",
                    "待填充" if match["matched"] else "未匹配")
                for column, value in enumerate(values):
                    self.table.setItem(index, column, QTableWidgetItem(value))
            self._sorter.attach(self.page_rows).reapply()
            self._snapshot = (signature, matches)
            count = sum(entry["matched"] for entry in result["rows"])
            self.info.setText(f"匹配 {count}/{len(self.page_rows)} 个文件 · 表格 {len(self.rows)} 行 · 仅填非空草稿")
            self.apply_btn.setEnabled(bool(count))
        run_bg(job, done, owner=self)

    def _apply(self):
        if self._running or self._snapshot is None:
            return
        signature, matches = self._snapshot
        if self._signature(self._payload()) != signature:
            self._snapshot = None
            self.apply_btn.setEnabled(False)
            self.info.setText("文件或映射已变化，请重新预览")
            return
        for row in self.page_rows:
            match = matches[str(id(row))]
            if match["matched"]:
                row["tags"].update(match["patch"])
                row["dirty"] = True
                self.applied += 1
        if self.applied:
            self.accept()


# ==================== 页面 ====================

class MusicTagPage(BasePage):
    SESSION_FIELDS = ("_rows", "_edit_targets", "_pending_encrypted")

    def restore_session_data(self):
        selected = {self._rows[i]["path"] for i in self._edit_targets
                    if 0 <= i < len(self._rows)}
        self._rebuild_table(selected)

    def __init__(self, app):
        super().__init__(app)
        self._rows: list[dict] = []
        self._saving = False
        self._edit_targets: list[int] = []
        self._settings = _load_settings()
        self._clipboard: tuple[dict, list[tags_io.Pic]] | None = None
        self._pending_encrypted: list[str] = []
        self._cover_import_cancel = None
        self.cover_buttons: list[QPushButton] = []

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        v.addWidget(self._build_menubar())
        self.decrypt_bar = self._build_decrypt_bar()
        v.addWidget(self.decrypt_bar)
        v.addWidget(self._build_toolbar())
        v.addWidget(self._build_body(), 1)
        v.addWidget(self._build_statusbar())
        self._fill_form(None)

    # ==================== 菜单 / 工具栏（对齐官方 musictag） ====================
    @staticmethod
    def _icon(name: str) -> QIcon:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "assets", "music_tag", name + ".png")
        return QIcon(path) if os.path.isfile(path) else QIcon()

    def _act(self, text: str, slot, *, icon: str = "", shortcut: str = "",
             tip: str = "") -> QAction:
        action = QAction(text, self)
        if icon:
            action.setIcon(self._icon(icon))
        if shortcut:
            action.setShortcut(shortcut)
            action.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        if tip:
            action.setToolTip(tip)
            action.setStatusTip(tip)
        action.triggered.connect(slot)
        return action

    def _build_menubar(self):
        bar = QMenuBar()
        bar.setNativeMenuBar(False)
        bar.setStyleSheet(
            "QMenuBar { background: transparent; border: none; padding: 0; }"
            "QMenuBar::item { padding: 3px 6px; background: transparent; }"
            "QMenuBar::item:selected { background: rgba(127,127,127,0.18); }")

        file_menu = bar.addMenu("文件(&F)")
        file_menu.addAction(self._act("添加文件...", self._add_files,
                                      shortcut="Ctrl+O", tip="选择音频文件加入列表"))
        file_menu.addAction(self._act("添加文件夹...", self._add_folder,
                                      shortcut="Ctrl+Shift+O", tip="递归扫描文件夹内全部音频"))
        file_menu.addSeparator()
        file_menu.addAction(self._act("重新读取标签", self._reload_selected,
                                      shortcut="Ctrl+R", tip="丢弃未保存修改，从磁盘重新读取"))
        file_menu.addAction(self._act("保存标签", self._save_selected,
                                      icon="save", shortcut="Ctrl+S", tip="把表单写入选中文件"))
        file_menu.addAction(self._act("全部保存", self._save_all,
                                      shortcut="Ctrl+Shift+S", tip="保存所有已修改文件"))
        file_menu.addSeparator()
        file_menu.addAction(self._act("清除标签", self._clear_tags, icon="remove_tags"))
        file_menu.addAction(self._act("标签历史", self._history, icon="history"))
        file_menu.addSeparator()
        file_menu.addAction(self._act("移除选中", self._remove_selected))
        file_menu.addAction(self._act("清空列表", self._clear_list))

        edit_menu = bar.addMenu("编辑(&E)")
        edit_menu.addAction(self._act("全选文件", self._select_all_files, shortcut="Ctrl+A"))
        edit_menu.addAction(self._act("取消选择", self._unselect_all_files))
        edit_menu.addAction(self._act("反选", self._invert_selection))
        edit_menu.addSeparator()
        edit_menu.addAction(self._act("复制标签", self._copy_tags, shortcut="Ctrl+Shift+C"))
        edit_menu.addAction(self._act("粘贴标签", self._paste_tags, shortcut="Ctrl+Shift+V"))
        edit_menu.addSeparator()
        edit_menu.addAction(self._act("查找替换...", self._find_replace, shortcut="Ctrl+F"))

        view_menu = bar.addMenu("视图(&V)")
        view_menu.addAction(self._act("刷新", self._reload_selected, icon="refresh",
                                      shortcut="F5", tip="重新读取选中文件标签"))
        view_menu.addAction(self._act("自定义列...", self._customize_columns, icon="manage_dirs"))
        view_menu.addAction(self._act("显示全部列", lambda: self._toggle_all_columns(True)))

        source_menu = bar.addMenu("标签源(&S)")
        source_menu.addAction(self._act("网络匹配...", self._net_match, icon="combined_source",
                                        tip="四平台搜索并手动选择候选"))
        source_menu.addAction(self._act("自动匹配标签...", self._auto_match, icon="auto_match",
                                        tip="四平台按相似度自动匹配"))
        source_menu.addSeparator()
        source_menu.addAction(self._act("封面搜索...", self._cover_search, icon="cover_source"))
        source_menu.addAction(self._act("歌词搜索...", self._lyric_search, icon="lyric_source"))

        batch_menu = bar.addMenu("批量(&B)")
        batch_menu.addAction(self._act("自动匹配标签...", self._auto_match, icon="auto_match"))
        xlsx_action = self._act("XLSX 表格匹配...", self._xlsx_import)
        xlsx_action.setIcon(self.style().standardIcon(QStyle.SP_FileDialogDetailedView))
        batch_menu.addAction(xlsx_action)
        batch_menu.addAction(self._act("歌词／封面目录匹配...", self._sidecar_match))
        batch_menu.addAction(self._act("本地音频处理...", self._audio_tools))
        batch_menu.addAction(self._act("按标签改名...", self._batch_rename, icon="filename_rel"))
        batch_menu.addAction(self._act("提取封面", self._extract_covers, icon="extract_cover"))
        batch_menu.addSeparator()
        lyric_menu = batch_menu.addMenu("歌词")
        lyric_menu.setIcon(self._icon("lyric_source"))
        lyric_menu.addAction(self._act("重新格式化时间标签", lambda: self._apply_lyric_op("reformat")))
        lyric_menu.addAction(self._act("去除时间标签", lambda: self._apply_lyric_op("remove_time")))
        lyric_menu.addAction(self._act("删除空行", lambda: self._apply_lyric_op("remove_blank")))
        lyric_menu.addAction(self._act("删除头部标签", lambda: self._apply_lyric_op("remove_header")))
        lyric_menu.addSeparator()
        lyric_menu.addAction(self._act("导入 LRC 文件...", self._import_lrc_selected))

        tools_menu = bar.addMenu("工具(&T)")
        tools_menu.addAction(self._act("编码修复...", self._encoding_fix, icon="charset"))
        tools_menu.addAction(self._act("标签历史", self._history, icon="history"))
        return bar

    def _build_toolbar(self):
        tb = QToolBar()
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(16, 16))
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)
        tb.setStyleSheet(
            "QToolBar { spacing: 1px; border: none; padding: 0; }"
            "QToolBar QToolButton { padding: 1px; margin: 0; border: none; border-radius: 3px; }"
            "QToolBar QToolButton:hover { background: rgba(127,127,127,0.18); }")

        def add(text, icon, slot, tip):
            action = self._act(text, slot, tip=tip)
            if icon:
                action.setIcon(self._icon(icon))
            tb.addAction(action)
            return action

        def std_icon(text, pixmap, slot, tip):
            action = self._act(text, slot, tip=tip)
            action.setIcon(self.style().standardIcon(pixmap))
            tb.addAction(action)
            return action

        std_icon("添加文件", QStyle.SP_FileIcon, self._add_files, "添加音频文件")
        add("添加文件夹", "add_filename", self._add_folder, "递归扫描文件夹内全部音频")
        tb.addSeparator()
        add("保存标签", "save", self._save_selected, "保存选中文件（Ctrl+S）")
        add("清除标签", "remove_tags", self._clear_tags, "清空选中文件的全部标签与封面")
        add("重新读取", "read_tags", self._reload_selected, "从磁盘重新读取选中文件标签")
        add("编码修复", "charset", self._encoding_fix, "把乱码标签按指定编码重新解码")
        add("标签历史", "history", self._history, "查看/恢复标签历史")
        tb.addSeparator()
        add("全选", "select_all", self._select_all_files, "全选文件")
        add("取消选择", "unselect_all", self._unselect_all_files, "取消选择")
        tb.addSeparator()
        add("刷新", "refresh", self._reload_selected, "刷新选中文件标签（F5）")
        tb.addSeparator()
        add("封面搜索", "cover_source", self._cover_search, "从网络搜索封面")
        add("歌词搜索", "lyric_source", self._lyric_search, "从网络搜索歌词")
        add("网络匹配", "combined_source", self._net_match, "四平台搜索并手动选择候选")
        tb.addSeparator()
        add("自动匹配", "auto_match", self._auto_match, "按相似度批量自动匹配标签")
        add("提取封面", "extract_cover", self._extract_covers, "把内嵌封面导出为同名图片")
        add("批量改名", "filename_rel", self._batch_rename, "按 @1~@8 标签占位符批量改名")
        tb.addSeparator()
        add("设置", "options", self._open_settings, "ID3v2 版本、连接符、自动匹配并发")
        return tb

    def _build_decrypt_bar(self):
        """拖入加密音乐时出现的顶部解密条。"""
        bar = QFrame()
        bar.setObjectName("decryptBar")
        bar.setStyleSheet(
            "QFrame#decryptBar { background: palette(alternate-base);"
            " border: 1px solid palette(mid); border-radius: 6px; }")
        row = QHBoxLayout(bar)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(8)
        self.decrypt_label = QLabel("")
        self.decrypt_label.setWordWrap(True)
        self.decrypt_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.decrypt_label, 1)
        self.decrypt_btn = QPushButton("音乐解密")
        self.decrypt_btn.setStyleSheet(
            "background: #2e7d32; color: white; padding: 4px 12px; border-radius: 4px;")
        self.decrypt_btn.setToolTip("解密拖入的加密音乐，完成后自动加入标签列表")
        self.decrypt_btn.clicked.connect(self._start_decrypt)
        row.addWidget(self.decrypt_btn)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear_pending)
        row.addWidget(clear_btn)
        bar.setVisible(False)
        return bar

    def _update_decrypt_bar(self):
        n = len(self._pending_encrypted)
        self.decrypt_bar.setVisible(n > 0)
        if not n:
            return
        names = "、".join(os.path.basename(p) for p in self._pending_encrypted[:3])
        more = "…" if n > 3 else ""
        self.decrypt_label.setText(f"检测到 {n} 个加密文件：{names}{more}")

    def _clear_pending(self):
        self._pending_encrypted.clear()
        self._update_decrypt_bar()

    def _start_decrypt(self):
        if not self._pending_encrypted:
            return
        files = list(self._pending_encrypted)
        self.decrypt_btn.setEnabled(False)
        self.decrypt_label.setText(f"正在解密 {len(files)} 个文件...")
        from toolbox.config_manager import get_music_download_dir
        out_dir = str(get_music_download_dir())

        def work():
            from music_unlock import decrypt_to
            results = []
            for p in files:
                try:
                    results.append((p, decrypt_to(p, out_dir), ""))
                except Exception as e:
                    results.append((p, "", str(e)))
            return results

        def done(results, err):
            self.decrypt_btn.setEnabled(True)
            if err:
                self.decrypt_label.setText(f"解密失败：{err}")
                return
            ok = [out for _p, out, e in results if out and not e]
            failed = [(p, e) for p, out, e in results if e]
            self._pending_encrypted = [p for p, _out, e in results if e]
            self._update_decrypt_bar()
            if ok:
                self._load_files(ok)
                self.status.setText(f"已解密 {len(ok)} 个文件，已加入标签列表")
            if failed:
                self.app.toast(f"解密完成：成功 {len(ok)}，失败 {len(failed)}", "warning")
            elif ok:
                self.app.toast(f"已解密 {len(ok)} 个文件并加入列表", "success")

    # ---- 菜单辅助功能 ----
    def _select_all_files(self):
        self.table.clearSelection()
        for i in range(self.table.rowCount()):
            if not self.table.isRowHidden(i):
                self.table.selectRow(i)

    def _unselect_all_files(self):
        self.table.clearSelection()

    def _invert_selection(self):
        selected = {i.row() for i in self.table.selectionModel().selectedRows()}
        self.table.clearSelection()
        for i in range(self.table.rowCount()):
            if not self.table.isRowHidden(i) and i not in selected:
                self.table.selectRow(i)

    def _customize_columns(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("自定义列")
        dlg.resize(360, 520)
        v = QVBoxLayout(dlg)
        checks: dict[str, QCheckBox] = {}
        visible = self._settings.get("columns") or {}
        for key, label, _width in COLUMNS:
            cb = QCheckBox(label)
            cb.setChecked(visible.get(key, True) is not False)
            checks[key] = cb
            v.addWidget(cb)
        bar = QHBoxLayout()
        bar.addWidget(QPushButton("全部显示", clicked=lambda: [c.setChecked(True) for c in checks.values()]))
        bar.addStretch(1)
        ok = QPushButton("确定")
        ok.setStyleSheet("background:#2e7d32;color:white;padding:4px 16px;")
        bar.addWidget(ok)
        bar.addWidget(QPushButton("取消", clicked=dlg.reject))
        v.addLayout(bar)

        def apply():
            cols = self._settings.setdefault("columns", {})
            for key, cb in checks.items():
                cols[key] = cb.isChecked()
            if not _save_settings(self._settings):
                self.app.toast("列设置未保存，请重新打开页面后核对", "warning")
            self._apply_column_visibility()
            dlg.accept()

        ok.clicked.connect(apply)
        dlg.exec()

    def _extract_covers(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要提取封面的文件行", "warning")
            return
        ok = 0
        for i in rows:
            r = self._rows[i]
            pics = r.get("pictures") or []
            front = next((p for p in pics if p.type == 3), pics[0] if pics else None)
            if not front:
                continue
            folder = os.path.dirname(r["path"])
            stem = os.path.splitext(os.path.basename(r["path"]))[0]
            ext = ".png" if "png" in (front.mime or "") else ".jpg"
            dst = os.path.join(folder, stem + ext)
            try:
                with open(dst, "wb") as f:
                    f.write(front.data)
                ok += 1
            except OSError:
                continue
        self.app.toast(f"已提取 {ok}/{len(rows)} 个封面", "success" if ok else "warning")

    def _apply_lyric_op(self, kind: str):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中文件行", "warning")
            return
        changed = 0
        for i in rows:
            tags = self._rows[i]["tags"]
            text = str(tags.get("lyrics") or "")
            if not text:
                continue
            if kind == "reformat":
                new = adjust_lrc_offset(text, 0)
            elif kind == "remove_time":
                new = clean_lrc(text, remove_time=True)
            elif kind == "remove_blank":
                new = clean_lrc(text, remove_blank=True)
            elif kind == "remove_header":
                new = clean_lrc(text, remove_header=True)
            else:
                new = text
            if new != text:
                tags["lyrics"] = new
                self._rows[i]["dirty"] = True
                changed += 1
                self._mark_row(i)
        if self._edit_targets:
            self._fill_form(self._rows[self._edit_targets[0]])
        self.app.toast(f"已处理 {changed} 个文件的歌词（记得保存）", "success" if changed else "info")

    def _import_lrc_selected(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中文件行", "warning")
            return
        f, _ = QFileDialog.getOpenFileName(self, "导入 LRC 歌词", "",
                                           "歌词 (*.lrc *.txt);;所有文件 (*.*)")
        if not f:
            return
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            self.app.toast(f"读取失败：{exc}", "error")
            return
        for i in rows:
            self._rows[i]["tags"]["lyrics"] = text
            self._rows[i]["dirty"] = True
            self._mark_row(i)
        if self._edit_targets:
            self._fill_form(self._rows[self._edit_targets[0]])
        self.app.toast(f"已导入歌词到 {len(rows)} 个文件（记得保存）", "success")

    def _build_body(self):
        sp = QSplitter(Qt.Horizontal)

        # ---- 左：标签表单 ----
        left = QFrame()
        left.setProperty("variant", "card")
        lv = QVBoxLayout(left)
        lv.setContentsMargins(12, 12, 12, 12)
        lv.setSpacing(8)
        self.form_title = QLabel("（未选择文件）")
        self.form_title.setProperty("role", "sectionTitle")
        lv.addWidget(self.form_title)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.edits: dict[str, QLineEdit] = {}
        self.suggestion_buttons: dict[str, QPushButton] = {}

        def add_field(key, label):
            e = QLineEdit()
            if key == "year":
                e.setPlaceholderText("YYYY、YYYY-MM 或 YYYY-MM-DD")
            e.textEdited.connect(lambda _t, k=key: self._on_edited(k))
            self.edits[key] = e
            if key not in CREDIT_FIELDS:
                form.addRow(label, e)
                return
            row = QHBoxLayout()
            row.addWidget(e, 1)
            button = QPushButton()
            button.setAccessibleName(f"采纳{label}建议")
            button.setToolTip("将所选文件各自的建议填入草稿，保存后写入文件")
            button.clicked.connect(lambda _checked=False, k=key: self._accept_credit(k))
            row.addWidget(button)
            self.suggestion_buttons[key] = button
            form.addRow(label, row)

        for key, label in EDIT_FIELDS:
            add_field(key, label)

        self.track_edit = QLineEdit()
        self.track_edit.setMaximumWidth(60)
        self.track_edit.textEdited.connect(lambda _t: self._on_edited("track"))
        self.track_count_edit = QLineEdit()
        self.track_count_edit.setMaximumWidth(60)
        self.track_count_edit.textEdited.connect(lambda _t: self._on_edited("track_count"))
        row_td = QHBoxLayout()
        row_td.addWidget(self.track_edit)
        row_td.addWidget(QLabel("/"))
        row_td.addWidget(self.track_count_edit)
        row_td.addSpacing(18)
        self.disc_edit = QLineEdit()
        self.disc_edit.setMaximumWidth(60)
        self.disc_edit.textEdited.connect(lambda _t: self._on_edited("disc"))
        self.disc_count_edit = QLineEdit()
        self.disc_count_edit.setMaximumWidth(60)
        self.disc_count_edit.textEdited.connect(lambda _t: self._on_edited("disc_count"))
        row_td.addWidget(QLabel("碟号"))
        row_td.addWidget(self.disc_edit)
        row_td.addWidget(QLabel("/"))
        row_td.addWidget(self.disc_count_edit)
        row_td.addStretch(1)
        form.addRow("音轨", row_td)

        for key, label in EDIT_FIELDS_TAIL:
            add_field(key, label)

        self.bpm_edit = QSpinBox()
        self.bpm_edit.setRange(0, 65535)
        self.bpm_edit.setSpecialValueText("未设置")
        self.bpm_edit.valueChanged.connect(lambda _value: self._on_edited("bpm"))
        form.addRow("BPM", self.bpm_edit)

        lyr_row = QHBoxLayout()
        lyr_row.setContentsMargins(0, 0, 0, 0)
        self.lyr_edit = QPlainTextEdit()
        self.lyr_edit.setMinimumHeight(120)
        self.lyr_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.lyr_edit.textChanged.connect(lambda: self._on_edited("lyrics"))
        lyr_row.addWidget(self.lyr_edit, 1)
        lyr_side = QVBoxLayout()
        lyr_side.setContentsMargins(0, 0, 0, 0)
        lyr_side.setSpacing(4)
        lyr_fetch = QPushButton("获取")
        lyr_fetch.setFixedWidth(52)
        lyr_fetch.setToolTip("优先读同目录同名 .lrc；没有则联网匹配，取到后存同名 .lrc 并写入文件")
        lyr_fetch.clicked.connect(self._fetch_lyric)
        lyr_side.addWidget(lyr_fetch)
        self.lyr_fetch = lyr_fetch
        lyr_btn = QPushButton("展开\n编辑")
        lyr_btn.setFixedWidth(52)
        lyr_btn.setToolTip("打开二级窗口查看/编辑完整歌词")
        lyr_btn.clicked.connect(self._edit_lyrics_dialog)
        lyr_side.addWidget(lyr_btn)
        self.lyr_btn = lyr_btn
        lyr_side.addStretch(1)
        lyr_row.addLayout(lyr_side)
        form.addRow("歌词", lyr_row)
        lv.addLayout(form, 1)

        # 封面
        cov_row = QHBoxLayout()
        self.cov_label = QLabel()
        self.cov_label.setFixedSize(140, 140)
        self.cov_label.setAlignment(Qt.AlignCenter)
        self.cov_label.setStyleSheet(
            "border: 1px solid palette(mid); background: palette(alternate-base);"
            " color: palette(placeholder-text); border-radius: 6px;")
        self.cov_label.setText("无封面")
        cov_row.addWidget(self.cov_label)
        cv = QVBoxLayout()
        self.cov_info = AutoHideLabel("")
        self.cov_info.setStyleSheet("color: palette(placeholder-text);")
        cv.addWidget(self.cov_info)
        for text, cb, tip in [
            ("更换封面", self._cover_set, "把选中图片设为前置封面"),
            ("图片管理", self._manage_pictures, "查看/添加/移除多张内嵌图片"),
            ("导出封面", self._cover_export, "导出当前前置封面"),
            ("移除封面", self._cover_del, "移除所有前置封面图片"),
        ]:
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(cb)
            cv.addWidget(b)
            self.cover_buttons.append(b)
        cv.addStretch(1)
        cov_row.addLayout(cv, 1)
        lv.addLayout(cov_row)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(left)
        scroll.setMinimumWidth(390)
        sp.addWidget(scroll)

        # ---- 右：文件表格 ----
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setSortingEnabled(False)
        self.table.setAlternatingRowColors(False)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.installEventFilter(self)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._row_menu)
        header = self.table.horizontalHeader()
        header.setContextMenuPolicy(Qt.CustomContextMenu)
        header.customContextMenuRequested.connect(self._column_menu)
        # 行号 == self._rows 下标：排序时同步重排记录列表，row() 反查仍正确
        self._sorter = table_sort.install(self.table, rows=self._rows, skip_columns=())
        header.sectionClicked.connect(
            lambda _c: self._apply_filter(self.filter_edit.text()))
        header.setSectionResizeMode(QHeaderView.Interactive)
        for i, (_key, _label, width) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, width)
        # 宽表按 MusicTag 保留固定默认可读列宽，窗口放不下时横向滚动，
        # 不随目录/文件名内容自动撑宽，也不被全局自适应压成几像素；
        # 需要按内容铺满时可点表头右键或下方操作行的「自适应」。
        table_columns.configure_table_columns(
            self.table,
            minimums={i: width for i, (_key, _label, width) in enumerate(COLUMNS)},
            stretch=[3],
            auto_fit=False,
            allow_horizontal_scroll=True)
        self._apply_column_visibility()
        # 右表格放独立容器，底部操作行承接全局「自适应 / 重置」按钮，不再以浮层覆盖表格
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(4)
        right_layout.addWidget(self.table, 1)
        table_footer = QHBoxLayout()
        table_footer.setContentsMargins(0, 0, 0, 0)
        table_footer.addStretch(1)
        right_layout.addLayout(table_footer)
        sp.addWidget(right)
        sp.setStretchFactor(0, 2)
        sp.setStretchFactor(1, 4)
        sp.setSizes([430, 900])
        return sp

    def _build_statusbar(self):
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.status = QLabel("添加音频文件开始编辑（FLAC/MP3/M4A/OGG/OPUS/WAV/APE/WV/WMA/AIFF/DSF 等）")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setStyleSheet("color: palette(placeholder-text);")
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.status, 1)
        self.cover_import_progress = QProgressBar()
        self.cover_import_progress.setMaximumWidth(120)
        self.cover_import_progress.hide()
        row.addWidget(self.cover_import_progress)
        self.cover_import_cancel_button = QPushButton("取消")
        self.cover_import_cancel_button.hide()
        self.cover_import_cancel_button.clicked.connect(self._cancel_cover_import)
        row.addWidget(self.cover_import_cancel_button)
        row.addWidget(QLabel("过滤："))
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("按文件名/标题/艺术家/专辑过滤")
        self.filter_edit.setFixedWidth(220)
        self.filter_edit.textChanged.connect(self._apply_filter)
        row.addWidget(self.filter_edit)
        return w

    # ==================== 列表 ====================
    def _add_files(self):
        audio_filter = " ".join("*" + e for e in sorted(tags_io.SUPPORTED_EXT))
        enc_filter = " ".join("*" + e for e in sorted(ENCRYPTED_EXTS))
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择音频或加密音乐文件", "",
            f"音频 / 加密音乐 ({audio_filter} {enc_filter});;"
            f"音频文件 ({audio_filter});;所有文件 (*.*)")
        self._accept_paths(files)

    def _add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if not d:
            return
        files = []
        for root, _dirs, names in os.walk(d):
            for name in names:
                ext = os.path.splitext(name)[1].lower()
                if ext in tags_io.SUPPORTED_EXT or ext in ENCRYPTED_EXTS:
                    files.append(os.path.join(root, name))
        if not files:
            self.app.toast("该文件夹内没有音频或加密音乐文件", "warning")
            return
        self._accept_paths(files)

    def add_dropped_files(self, files: list[str]):
        self._accept_paths(files)

    def add_dropped_folder(self, path: str):
        if not os.path.isdir(path):
            return
        files = []
        for root, _dirs, names in os.walk(path):
            for name in names:
                ext = os.path.splitext(name)[1].lower()
                if ext in tags_io.SUPPORTED_EXT or ext in ENCRYPTED_EXTS:
                    files.append(os.path.join(root, name))
        if not files:
            self.app.toast("该文件夹内没有音频或加密音乐文件", "warning")
            return
        self._accept_paths(files)

    def _accept_paths(self, paths: list[str]):
        """分离普通音频与加密音乐：音频直接入列，加密文件显示顶部解密按钮。"""
        audio = [p for p in paths
                 if os.path.splitext(p)[1].lower() in tags_io.SUPPORTED_EXT]
        encrypted = [p for p in paths
                     if os.path.splitext(p)[1].lower() in ENCRYPTED_EXTS]
        if audio:
            self._load_files(audio)
        if encrypted:
            for p in encrypted:
                if p not in self._pending_encrypted:
                    self._pending_encrypted.append(p)
            self._update_decrypt_bar()
        if not audio and not encrypted:
            self.app.toast("没有可处理的音频或加密音乐文件", "warning")

    @staticmethod
    def _read_tag_row(path, connector):
        tags = tags_io.load_tags(path, connector, include_bpm=True)
        return {
            "path": path, "info": tags_io.probe(path), "tags": tags,
            "pictures": tags_io.load_pictures_bounded(path),
            "pictures_dirty": False, "dirty": False, "clear_all": False,
            "bpm_original": tags.get("bpm", ""),
            "history_snapshot": tag_history.snapshot(tags),
            "suggestions": suggested_credits(tags, connector), "credit_inputs": _credit_inputs(tags),
        }

    def _load_files(self, files: list[str]):
        existing = {r["path"] for r in self._rows}
        files = [f for f in files if f not in existing]
        if not files:
            return
        self.status.setText(f"读取 {len(files)} 个文件的标签……")
        connector = self._settings.get("connector") or "/"

        def job():
            return [self._read_tag_row(path, connector) for path in files]

        def done(rows, err):
            if err:
                self.app.toast(f"读取失败：{err}", "error")
                return
            existing_paths = {r["path"] for r in self._rows}
            added_paths = []
            for r in rows:
                if r["path"] in existing_paths:
                    continue
                existing_paths.add(r["path"])
                self._rows.append(r)
                added_paths.append(r["path"])
                self._insert_table_row(len(self._rows) - 1)
            self._sorter.attach(self._rows).reapply()
            self._update_status()
            # 添加后自动选中首个新文件，左侧标签表单立即可编辑（与 MusicTag 一致）
            if added_paths and not self._edit_targets:
                self._select_path(added_paths[0])

        run_bg(job, done)

    def _select_path(self, path: str) -> bool:
        for index, row in enumerate(self._rows):
            if row["path"] == path:
                self.table.selectRow(index)
                item = self.table.item(index, 0)
                if item is not None:
                    self.table.scrollToItem(item)
                return True
        return False

    def _cell_value(self, r: dict, key: str) -> str:
        tags = r["tags"]
        info = r["info"]
        if key == "filename":
            return os.path.basename(r["path"])
        if key == "filedir":
            return os.path.dirname(r["path"])
        if key == "tagtypes":
            return info.get("tagtypes", "")
        if key == "trackstr":
            track = str(tags.get("track") or "")
            total = str(tags.get("track_count") or "")
            return f"{track}/{total}" if track and total else track
        if key == "discstr":
            disc = str(tags.get("disc") or "")
            total = str(tags.get("disc_count") or "")
            return f"{disc}/{total}" if disc and total else disc
        if key == "haspicture":
            return "√" if r.get("pictures") else ""
        if key == "lyrics":
            text = str(tags.get("lyrics") or "").replace("\n", " ")
            return text[:20]
        if key == "bitpersample":
            bits = int(info.get("bits") or 0)
            return f"{bits}bit" if bits else ""
        if key == "channels":
            return str(info.get("channels") or "")
        if key == "samplerate":
            sr = int(info.get("sr") or 0)
            return f"{sr}Hz" if sr else ""
        if key == "bitrate":
            br = int(info.get("bitrate") or 0)
            return f"{br // 1000}kbps" if br else ""
        if key == "durationinms":
            return tags_io.fmt_duration_ms(int(info.get("duration") or 0) * 1000)
        if key == "updatetime":
            try:
                return __import__("time").strftime(
                    "%Y-%m-%d %H:%M", __import__("time").localtime(os.path.getmtime(r["path"])))
            except OSError:
                return ""
        if key in r.get("suggestions", {}):
            return f"{r['suggestions'][key]}（建议）"
        return str(tags.get(key) or "")

    def _insert_table_row(self, i: int):
        self.table.insertRow(i)
        for c, (key, _label, _width) in enumerate(COLUMNS):
            text = self._cell_value(self._rows[i], key)
            if key == "filename" and self._rows[i].get("dirty"):
                text = "● " + text
            item = QTableWidgetItem(text)
            if key in ("filename", "filedir"):
                item.setToolTip(self._rows[i]["path"])
            value = _numeric_sort_key(key, text)
            if value is not None:
                item.setData(table_sort.SORT_KEY_ROLE, value)
            self.table.setItem(i, c, item)

    def _refresh_row_cells(self, i: int):
        if i < 0 or i >= len(self._rows):
            return
        r = self._rows[i]
        inputs = _credit_inputs(r["tags"])
        if inputs != r.get("credit_inputs"):
            r["suggestions"] = suggested_credits(r["tags"], self._settings.get("connector") or "/")
            r["credit_inputs"] = inputs
        for key in CREDIT_FIELDS:
            if r["tags"].get(key):
                r.get("suggestions", {}).pop(key, None)
        for c, (key, _label, _width) in enumerate(COLUMNS):
            text = self._cell_value(self._rows[i], key)
            if key == "filename" and self._rows[i].get("dirty"):
                text = "● " + text
            item = self.table.item(i, c)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(i, c, item)
            if item.text() != text:
                item.setText(text)
            value = _numeric_sort_key(key, text)
            item.setData(table_sort.SORT_KEY_ROLE, value)
        self._apply_filter(self.filter_edit.text())

    def _mark_row(self, i: int):
        self._refresh_row_cells(i)

    def _rebuild_table(self, selected_paths: set[str] | None = None):
        selected_paths = selected_paths or set()
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(0)
        for i in range(len(self._rows)):
            self._insert_table_row(i)
            if self._rows[i]["path"] in selected_paths:
                self.table.selectRow(i)
        self.table.setUpdatesEnabled(True)
        self._sorter.attach(self._rows).reapply()
        self._update_status()

    def _on_select(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        self._edit_targets = rows
        if rows:
            self._fill_form(self._rows[rows[0]])
        else:
            self._fill_form(None)
        self._update_status()

    def _form_controls(self) -> list:
        return [
            *self.edits.values(), self.track_edit, self.track_count_edit,
            self.disc_edit, self.disc_count_edit, self.bpm_edit, self.lyr_edit,
            self.lyr_fetch, self.lyr_btn, *self.cover_buttons,
        ]

    def _set_form_enabled(self, enabled: bool):
        for widget in self._form_controls():
            widget.setEnabled(enabled)

    def _fill_credits(self, row):
        for key, button in self.suggestion_buttons.items():
            suggestion = row.get("suggestions", {}).get(key, "") if row else ""
            value = row["tags"].get(key) if row else ""
            edit = self.edits[key]
            edit.setText(value or suggestion)
            source = "根据同名专辑和单一歌手推测" if key == "albumartist" else "来自歌词中的明确署名"
            edit.setToolTip(f"{source}，采纳后才会随标签保存" if suggestion else "")
            count = sum(key in self._rows[i].get("suggestions", {}) for i in self._edit_targets) if row else 0
            caption = "采纳推测" if key == "albumartist" else "采纳署名"
            button.setText(f"{caption}（{count}）" if len(self._edit_targets) > 1 else caption)
            button.setVisible(count > 0)

    def _accept_credit(self, key):
        for index in self._edit_targets:
            row = self._rows[index]
            value = row.get("suggestions", {}).get(key)
            if value and not row["tags"].get(key):
                row["tags"][key] = value
                row["dirty"] = True
                self._mark_row(index)
        if self._edit_targets:
            self._fill_credits(self._rows[self._edit_targets[0]])
        self._update_status()

    def _fill_form(self, r: dict | None):
        self._set_form_enabled(r is not None)
        self._fill_credits(r)
        if r is None:
            self.form_title.setText("（未选择文件，请先添加音频）")
            for e in self.edits.values():
                e.clear()
                e.setToolTip("")
            self.track_edit.clear()
            self.track_count_edit.clear()
            self.disc_edit.clear()
            self.disc_count_edit.clear()
            self.bpm_edit.blockSignals(True)
            self.bpm_edit.setValue(0)
            self.bpm_edit.blockSignals(False)
            self.bpm_edit.setToolTip("")
            self.lyr_edit.blockSignals(True)
            self.lyr_edit.clear()
            self.lyr_edit.blockSignals(False)
            self._show_cover(None)
            return
        self.form_title.setText(f"{os.path.basename(r['path'])}（{r['info'].get('fmt', '')}）")
        tags = r["tags"]
        for key, e in self.edits.items():
            if key not in CREDIT_FIELDS:
                e.setText(tags.get(key, ""))
        self.track_edit.setText(str(tags.get("track") or ""))
        self.track_count_edit.setText(str(tags.get("track_count") or ""))
        self.disc_edit.setText(str(tags.get("disc") or ""))
        self.disc_count_edit.setText(str(tags.get("disc_count") or ""))
        bpm = str(tags.get("bpm") or "").strip()
        self.bpm_edit.blockSignals(True)
        self.bpm_edit.setValue(int(bpm) if re.fullmatch(r"[0-9]{1,5}", bpm)
                               and 0 < int(bpm) <= 65535 else 0)
        self.bpm_edit.blockSignals(False)
        self.bpm_edit.setToolTip(
            "原文件 BPM 格式无法在此编辑；未修改时保存会保留原值。"
            if bpm and self.bpm_edit.value() == 0 else "0 表示清除 BPM")
        self.lyr_edit.blockSignals(True)
        self.lyr_edit.setPlainText(str(tags.get("lyrics") or ""))
        self.lyr_edit.blockSignals(False)
        self._show_cover(r)

    def _show_cover(self, r: dict | None):
        pics = (r or {}).get("pictures") or []
        front = next((p for p in pics if p.type == 3), pics[0] if pics else None)
        if not front:
            self.cov_label.setPixmap(QPixmap())
            self.cov_label.setText("无封面")
            self.cov_info.setText("")
            return
        data = front.data
        try:
            pm = image_qpixmap(data)
        except ImageSafetyError:
            pm = QPixmap()
        if pm.isNull():
            self.cov_label.setPixmap(QPixmap())
            self.cov_label.setText("封面无法安全显示")
            dimensions = "无法解码"
        else:
            self.cov_label.setText("")
            self.cov_label.setPixmap(
                pm.scaled(138, 138, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            dimensions = f"{pm.width()}×{pm.height()}（预览）"
        ext = "PNG" if "png" in (front.mime or "") else "JPEG"
        self.cov_info.setText(
            f"{ext}\n{dimensions}\n{len(data) / 1024:.1f} kB\n共 {len(pics)} 张")

    # ==================== 编辑 / 保存 ====================
    def _on_edited(self, key: str):
        if not self._edit_targets:
            return
        if key in ("title", "artist", "album", "albumartist", "year", "genre",
                   "composer", "lyricist", "comment"):
            value = self.edits[key].text().strip()
        elif key == "track":
            value = self.track_edit.text().strip()
        elif key == "track_count":
            value = self.track_count_edit.text().strip()
        elif key == "disc":
            value = self.disc_edit.text().strip()
        elif key == "disc_count":
            value = self.disc_count_edit.text().strip()
        elif key == "lyrics":
            value = self.lyr_edit.toPlainText()
        elif key == "bpm":
            value = str(self.bpm_edit.value()) if self.bpm_edit.value() else ""
        else:
            return
        if key in CREDIT_FIELDS:
            self.edits[key].setToolTip("")
            self.suggestion_buttons[key].hide()
        for i in self._edit_targets:
            self._rows[i]["tags"][key] = value
            if key in CREDIT_FIELDS:
                self._rows[i].get("suggestions", {}).pop(key, None)
            self._rows[i]["dirty"] = True
            self._mark_row(i)
        if key in _CREDIT_INPUT_KEYS:
            self._fill_credits(self._rows[self._edit_targets[0]])
        self._update_status()

    def _save_rows(self, idxs: list[int], note: str = "", *, lyrics_only=False):
        if self._local_batch_active():
            self.app.toast("请先完成或关闭本地批量窗口，再保存标签", "warning")
            return
        if self._saving:
            self.app.toast("正在保存标签，请稍后再试", "info")
            return
        rows = []
        for i in idxs:
            row = self._rows[i]
            if not row.get("dirty"):
                continue
            before = dict(row["history_snapshot"], bpm=row.get("bpm_original", ""))
            if lyrics_only:
                # The 获取 button writes lyrics immediately. Other drafts are
                # still waiting for a separate save, even on the same file.
                tags = dict(before, lyrics=row["tags"]["lyrics"])
                payload = changed_fields(before, tags)
                pictures = None
            else:
                tags = dict(row["tags"])
                payload = dict(tags) if row.get("clear_all") else changed_fields(before, tags)
                pictures = list(row["pictures"]) if row.get("pictures_dirty") else None
            rows.append((row, row["path"], before, tags, payload, pictures))
        if not rows:
            self.app.toast("没有已修改的文件", "info")
            return
        self._saving = True
        id3_version = int(self._settings.get("id3_version", 3) or 3)

        def job():
            saved, failed = [], []
            for row, path, before, tags, payload, pictures in rows:
                try:
                    tags_io.save_tags(path, payload, id3_version=id3_version, pictures=pictures)
                    after = dict(tags)
                    if "year" in payload:
                        after["year"] = tags_io.release_date(payload["year"])
                    if payload or pictures is not None:
                        tag_history.record(path, before, after)
                    saved.append((row, path, tags, after, pictures, tags_io.probe(path)))
                except Exception as exc:  # noqa: BLE001
                    invalid_date = payload.get("year") and not tags_io.release_date(payload["year"])
                    reason = "发行日期无效，请填写 YYYY、YYYY-MM 或 YYYY-MM-DD" if invalid_date else "无法写入标签"
                    failed.append(f"{os.path.basename(path)}: {reason}（{type(exc).__name__}）")
            return saved, failed

        def done(result, err):
            self._saving = False
            if err:
                self.app.toast(f"保存失败：{err}", "error")
                return
            saved, failed = result
            indices = {id(row): i for i, row in enumerate(self._rows)}
            for row, path, submitted, after, pictures, info in saved:
                i = indices.get(id(row))
                if i is None or row["path"] != path:
                    continue
                # A sort or another edit can happen while the file is being saved.
                row["history_snapshot"] = tag_history.snapshot(after)
                row["bpm_original"] = after.get("bpm", "")
                row["info"] = info
                if pictures is not None and row["pictures"] == pictures:
                    row["pictures_dirty"] = False
                if row["tags"].get("year") == submitted.get("year"):
                    row["tags"]["year"] = after["year"]
                    if self._current_row() == i and after["year"] != submitted["year"]:
                        self.edits["year"].setText(after["year"])
                row["dirty"] = row["tags"] != after or row["pictures_dirty"]
                if not row["dirty"]:
                    row.pop("clear_all", None)
                self._refresh_row_cells(i)
            ok = len(saved)
            if failed:
                self.status.setText(f"保存完成 {ok} 个，失败 {len(failed)} 个：" + "；".join(failed[:3]))
                self.app.toast(f"{ok} 成功 / {len(failed)} 失败", "warning")
            else:
                message = f"已保存 {ok} 个文件" + (f" · {note}" if note else "")
                self.status.setText(message)
                self.app.toast(message, "success")

        run_bg(job, done)

    def _save_selected(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要保存的文件行", "warning")
            return
        self._save_rows(rows)

    def _save_all(self):
        self._save_rows(list(range(len(self._rows))))

    def _reload_selected(self):
        if self._sidecar_mutation_blocked():
            return
        if self._saving:
            self.app.toast("请等待标签保存完成后再重新读取", "info")
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要重新读取的文件行", "warning")
            return
        if any(self._rows[i].get("dirty") for i in rows):
            if QMessageBox.question(
                    self, "重新读取",
                    "选中文件有未保存修改，重新读取会丢弃这些修改，继续？"
                    ) != QMessageBox.StandardButton.Yes:
                return
        connector = self._settings.get("connector") or "/"
        targets = [self._rows[i] for i in rows]
        snapshots = [(row, row["path"], dict(row["tags"]), list(row["pictures"])) for row in targets]

        def job():
            return [self._read_tag_row(path, connector) for _, path, _, _ in snapshots]

        def done(result, err):
            if err:
                self.app.toast(f"重新读取失败：{err}", "error")
                return
            indices = {id(row): i for i, row in enumerate(self._rows)}
            refreshed = set()
            for (row, path, tags, pics), fresh in zip(snapshots, result):
                i = indices.get(id(row))
                if (i is None or self._saving or row["path"] != path or row["tags"] != tags
                        or row["pictures"] != pics):
                    continue
                row.update(fresh)
                refreshed.add(i)
                self._refresh_row_cells(i)
            if self._current_row() in refreshed:
                self._fill_form(self._rows[self._edit_targets[0]])
            self._update_status()
            if len(refreshed) < len(result):
                self.app.toast(f"已重新读取 {len(refreshed)} 个文件，跳过已变化的文件", "warning")
            else:
                self.app.toast(f"已重新读取 {len(refreshed)} 个文件", "success")

        run_bg(job, done)

    def _remove_selected(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()}, reverse=True)
        for i in rows:
            if self._rows[i].get("dirty"):
                self.app.toast(f"{os.path.basename(self._rows[i]['path'])} 有未保存修改，请先保存或放弃",
                               "warning")
                return
        for i in rows:
            self.table.removeRow(i)
            self._rows.pop(i)
        self._edit_targets = []
        self._fill_form(None)
        self._update_status()

    def eventFilter(self, obj, ev):
        if obj is self.table and ev.type() == QEvent.KeyPress:
            if ev.key() in (Qt.Key_Delete, Qt.Key_Backspace) and \
                    self.table.selectionModel().selectedRows():
                self._remove_selected()
                return True
        return super().eventFilter(obj, ev)

    def _clear_tags(self):
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要清除标签的文件行", "warning")
            return
        if QMessageBox.question(
                self, "清除标签",
                f"将清空 {len(rows)} 个文件的全部标签与封面（保存后从文件中删除），继续？"
                ) != QMessageBox.StandardButton.Yes:
            return
        for i in rows:
            r = self._rows[i]
            r.pop("suggestions", None)
            r["clear_all"] = True
            for key in tags_io.FIELDS:
                r["tags"][key] = ""
            r["pictures"] = []
            r["pictures_dirty"] = True
            r["dirty"] = True
            self._mark_row(i)
        if self._edit_targets:
            self._fill_form(self._rows[self._edit_targets[0]])
        self._update_status()
        self.app.toast(f"已清空 {len(rows)} 个文件的标签（记得保存）", "success")

    def _clear_list(self):
        dirty = [r for r in self._rows if r.get("dirty")]
        if dirty:
            self.app.toast(f"有 {len(dirty)} 个文件未保存，请先全部保存", "warning")
            return
        self.table.setRowCount(0)
        self._rows = []
        self._edit_targets = []
        self._fill_form(None)
        self._update_status()

    # ==================== 封面 ====================
    def _current_row(self) -> int | None:
        return self._edit_targets[0] if self._edit_targets else None

    def _set_pictures(self, pictures: list[tags_io.Pic], row_index: int | None = None):
        targets = [row_index] if row_index is not None else list(self._edit_targets)
        if not targets:
            return
        for i in targets:
            self._rows[i]["pictures"] = [tags_io.Pic(p.data, p.mime, p.type, p.desc)
                                         for p in pictures]
            self._rows[i]["pictures_dirty"] = True
            self._rows[i]["dirty"] = True
            self._mark_row(i)
        self._show_cover(self._rows[targets[0]] if targets else None)
        self._update_status()

    def _cover_set(self):
        if self._sidecar_mutation_blocked():
            return
        if self._cover_import_cancel is not None:
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        f, _ = QFileDialog.getOpenFileName(self, "选择封面图片", "",
                                           "图片 (*.jpg *.jpeg *.png *.gif *.webp *.bmp)")
        if not f:
            return
        targets = tuple(dict.fromkeys(self._edit_targets))
        if (not targets or any(j < 0 or j >= len(self._rows) for j in targets)
                or i not in targets):
            self.status.setText("封面更换失败：所选文件已变化，请重新选择后重试")
            return
        rows = tuple(self._rows[j] for j in targets)
        original = tuple(tuple(row.get("pictures") or ()) for row in rows)
        groups = tuple(tuple(pic for pic in pictures if pic.type != 3)
                       for pictures in original)
        state = tuple(tuple((pic, pic.data, pic.mime, pic.type, pic.desc)
                            for pic in pictures) for pictures in original)
        cancel = threading.Event()
        self._cover_import_cancel = cancel
        self._set_cover_import_busy(True)
        self.status.setText("正在校验封面")

        def check():
            if cancel.is_set():
                raise PictureImportError("cancelled")

        def progress(done, total):
            def update():
                if self._cover_import_cancel is cancel and not cancel.is_set():
                    self.cover_import_progress.setRange(0, total)
                    self.cover_import_progress.setValue(done)
                    self.status.setText("正在校验封面")
            post_to_main(update)

        def work():
            try:
                pictures = import_picture_files(
                    [f], existing_groups=groups, check=check, progress=progress)
                return pictures, ""
            except PictureImportError as exc:
                return None, exc.reason
            except Exception:
                return None, "unavailable"

        def done(result, err):
            if self._cover_import_cancel is not cancel:
                return
            self._cover_import_cancel = None
            self._set_cover_import_busy(False)
            if cancel.is_set():
                self.status.setText("已取消更换封面，原图片保持不变")
                return
            additions, reason = result if not err and result else (None, "unavailable")
            if reason:
                messages = {
                    "count": "目标图片数量已达上限，请先移除图片后重试",
                    "size": "单张或目标图片总大小超限，请减少图片后重试",
                    "timeout": "校验超时，请更换较小的图片后重试",
                    "input": "无法安全读取所选图片，请选择本地普通图片后重试",
                    "dimensions": "图片尺寸过大，请缩小后重试",
                    "frames": "图片帧数过多，请改用静态图片后重试",
                    "pixels": "图片解码量过大，请更换较小的图片后重试",
                    "decode": "图片内容损坏，请更换后重试",
                    "format": "图片格式不支持，请更换后重试",
                }
                self.status.setText("封面更换失败：" + messages.get(
                    reason, "图片校验不可用，请稍后重试"))
                return
            unchanged = (tuple(self._edit_targets) == targets
                         and all(j < len(self._rows) and self._rows[j] is row
                                 for j, row in zip(targets, rows)))
            for row, pictures, before in zip(rows, original, state):
                current = tuple(row.get("pictures") or ())
                unchanged &= (len(current) == len(pictures)
                              and all(now is old and now.data is data
                                      and (now.mime, now.type, now.desc) == tuple(fields)
                                      for now, (old, data, *fields)
                                      in zip(current, before)))
            if not unchanged:
                self.status.setText("封面更换失败：所选文件或图片已变化，请重新选择后重试")
                return
            imported = additions[0]
            for j, row, retained in zip(targets, rows, groups):
                row["pictures"] = [tags_io.Pic(imported.data, imported.mime, 3, ""), *retained]
                row["pictures_dirty"] = True
                row["dirty"] = True
                self._mark_row(j)
            self._show_cover(rows[0])
            self._update_status()
            self.status.setText(f"封面已应用到 {len(targets)} 个文件，记得保存")

        try:
            worker = run_bg(work, done, owner=self)
            if worker is None:
                cancel.set()
                if self._cover_import_cancel is cancel:
                    self._cover_import_cancel = None
                    try:
                        self._set_cover_import_busy(False)
                        self.status.setText("封面更换失败：图片校验无法开始，请重试")
                    except RuntimeError:
                        # run_bg can reject a disposed Qt owner before it starts.
                        pass
        except Exception:
            cancel.set()
            self._cover_import_cancel = None
            self._set_cover_import_busy(False)
            self.status.setText("封面更换失败：图片校验无法开始，请重试")

    def _set_cover_import_busy(self, busy):
        self.cover_import_progress.setRange(0, 0)
        self.cover_import_progress.setVisible(busy)
        self.cover_import_cancel_button.setVisible(busy)
        self.cover_import_cancel_button.setEnabled(busy)

    def _cancel_cover_import(self):
        if self._cover_import_cancel is not None:
            self._cover_import_cancel.set()
            self.cover_import_cancel_button.setEnabled(False)
            self.status.setText("正在取消更换封面")

    def _cover_export(self):
        i = self._current_row()
        if i is None:
            return
        pics = self._rows[i].get("pictures") or []
        front = next((p for p in pics if p.type == 3), pics[0] if pics else None)
        if not front:
            self.app.toast("当前文件没有内嵌封面", "info")
            return
        ext = ".png" if "png" in (front.mime or "") else ".jpg"
        base = os.path.splitext(os.path.basename(self._rows[i]["path"]))[0]
        f, _ = QFileDialog.getSaveFileName(self, "导出封面", base + ext)
        if f:
            with open(f, "wb") as fp:
                fp.write(front.data)
            self.app.toast("封面已导出", "success")

    def _cover_del(self):
        if not self._edit_targets:
            return
        for j in self._edit_targets:
            self._rows[j]["pictures"] = [p for p in self._rows[j]["pictures"] if p.type != 3]
            self._rows[j]["pictures_dirty"] = True
            self._rows[j]["dirty"] = True
            self._mark_row(j)
        self._show_cover(self._rows[self._edit_targets[0]])
        self._update_status()

    def _manage_pictures(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = PicturesDialog(self, self._rows[i].get("pictures") or [],
                             os.path.basename(self._rows[i]["path"]))
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._set_pictures(dlg.result_pictures)

    # ==================== 网络匹配 ====================
    def _net_match(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = CombinedSearchDialog(self, self._rows[i])
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        data = getattr(dlg, "result_data", None) or {}
        r = self._rows[i]
        for key, value in (data.get("tags") or {}).items():
            r["tags"][key] = value
        if data.get("cover"):
            pics = [p for p in r["pictures"] if p.type != 3]
            pics.insert(0, tags_io.Pic(data["cover"], data.get("cover_mime") or "image/jpeg", 3, ""))
            r["pictures"] = pics
            r["pictures_dirty"] = True
        r["dirty"] = True
        self._refresh_row_cells(i)
        self._fill_form(r)
        self._update_status()
        self.app.toast(f"已填充「{data.get('title', '')}」的标签（记得保存）", "success")

    def _auto_match(self):
        if self._sidecar_mutation_blocked():
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要批量匹配的文件行", "warning")
            return
        dlg = AutoMatchDialog(self, [self._rows[i] for i in rows], self._settings)
        dlg.exec()
        self._settings.update(dlg.current_settings())
        if not _save_settings(self._settings):
            self.app.toast("匹配设置未保存，请重新打开页面后核对", "warning")
        for index, update in dlg.updated_rows:
            if index < 0 or index >= len(rows):
                continue
            i = rows[index]
            r = self._rows[i]
            r["tags"].update(update.get("tags") or {})
            if update.get("pictures_dirty"):
                r["pictures"] = update.get("pictures") or []
                r["pictures_dirty"] = True
            r["dirty"] = True
            self._refresh_row_cells(i)
        if dlg.updated_rows:
            if self._edit_targets:
                self._fill_form(self._rows[self._edit_targets[0]])
            self._update_status()
            self.app.toast(f"自动匹配完成 {len(dlg.updated_rows)} 个文件（记得保存）", "success")

    def _cover_search(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = CoverSearchDialog(self, self._rows[i])
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.cover:
            r = self._rows[i]
            pics = [p for p in r["pictures"] if p.type != 3]
            pics.insert(0, tags_io.Pic(dlg.cover, dlg.cover_mime or "image/jpeg", 3, ""))
            r["pictures"] = pics
            r["pictures_dirty"] = True
            r["dirty"] = True
            self._refresh_row_cells(i)
            self._show_cover(r)
            self._update_status()
            self.app.toast("封面已套用（记得保存）", "success")

    def _request_lyric(self, row: dict, on_result):
        """按当前标签后台匹配歌词，回主线程 on_result(lyric, source_label, err)。"""
        tags = row.get("tags") or {}
        title = str(tags.get("title") or "").strip()
        used_filename = not title
        if not title:
            title = os.path.splitext(os.path.basename(row.get("path") or ""))[0]
        artist = str(tags.get("artist") or "").strip()
        album = str(tags.get("album") or "").strip()

        def progress(message):
            text = str(message or "").strip()
            if text:
                post_to_main(self._set_lyric_progress, text)

        def job():
            return tag_search.auto_match(title, artist, album, tag_search.DEFAULT_SOURCES,
                                         used_filename=used_filename, need_cover=False,
                                         progress=progress)

        def done(result, err):
            if err:
                on_result("", "", f"搜索失败：{err}")
                return
            cand = getattr(result, "candidate", None)
            lyric = (cand.lyric if cand else "") or ""
            source = tag_search.SOURCE_NAMES.get(cand.lyric_source, cand.source_name) if cand else ""
            label = f"{source} · {cand.title} - {cand.artist}" if lyric else ""
            on_result(lyric, label, "")

        run_bg(job, done)

    def _set_lyric_progress(self, text: str):
        self.status.setText(f"{text}……")

    def _fetch_lyric(self):
        if self._saving:
            self.app.toast("请等待标签保存完成后再获取歌词", "info")
            return
        if self._local_batch_active():
            self.app.toast("请先完成或关闭本地批量窗口，再获取歌词", "warning")
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        targets = [j for j in self._edit_targets if 0 <= j < len(self._rows)] or [i]

        # 1) 本地同名 .lrc 优先
        local = self._local_lyric_path(self._rows[i]["path"])
        if local:
            try:
                with open(local, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                text = ""
            if text.strip():
                self._apply_fetched_lyric(text, targets, f"本地 {os.path.basename(local)}")
                return

        # 2) 联网匹配后落盘
        self.status.setText("正在获取歌词……")
        pending = [(self._rows[j], self._rows[j]["path"], _credit_inputs(self._rows[j]["tags"]))
                   for j in targets]

        def done(lyric, label, err):
            if err:
                self.status.setText("")
                self.app.toast(f"获取歌词失败：{err}", "error")
                return
            indices = {id(row): index for index, row in enumerate(self._rows)}
            if (self._saving or self._local_batch_active()
                    or any(id(row) not in indices or row["path"] != path or _credit_inputs(row["tags"]) != inputs
                           for row, path, inputs in pending)):
                self.status.setText("文件或标签已变化，本次歌词未写入，请重新获取")
                return
            current = [indices[id(row)] for row, _, _ in pending]
            if not lyric:
                self.status.setText("没有匹配到歌词，请手动选择来源")
                self.app.toast("没有匹配到歌词，请手动选择来源", "warning")
                if current == self._edit_targets:
                    self._lyric_search()
                return
            saved = sum(1 for _, path, _ in pending if self._write_lyric_sidecar(path, lyric))
            self._apply_fetched_lyric(lyric, current, label, saved)

        self._request_lyric(self._rows[i], done)

    def _local_lyric_path(self, path: str) -> str:
        stem = os.path.splitext(os.path.basename(path or ""))[0]
        folder = os.path.dirname(path or "")
        for name in (stem + ".lrc", stem + ".txt"):
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                return p
        return ""

    def _write_lyric_sidecar(self, path: str, text: str) -> bool:
        if not path:
            return False
        dst = os.path.splitext(path)[0] + ".lrc"
        tmp = dst + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            os.replace(tmp, dst)
            return True
        except OSError:
            return False

    def _apply_fetched_lyric(self, text: str, targets: list[int], label: str,
                             sidecar: int = 0):
        for j in targets:
            self._rows[j]["tags"]["lyrics"] = text
            self._rows[j]["dirty"] = True
            self._mark_row(j)
        if self._current_row() in targets:
            self._fill_form(self._rows[self._current_row()])
        self._update_status()
        extra = f"，同名 .lrc {sidecar} 个" if sidecar else ""
        note = f"歌词来自 {label}{extra}"
        self.status.setText(note + "，正在写入文件……")
        self._save_rows(targets, note=note, lyrics_only=True)

    def _lyric_search(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = LyricSearchDialog(self, self._rows[i])
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.lyric:
            for j in self._edit_targets:
                self._rows[j]["tags"]["lyrics"] = dlg.lyric
                self._rows[j]["dirty"] = True
                self._mark_row(j)
            self._fill_form(self._rows[i])
            self._update_status()
            self.app.toast("歌词已套用（记得保存）", "success")

    # ==================== 歌词编辑 ====================
    def _edit_lyrics_dialog(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle(f"歌词编辑 — {os.path.basename(self._rows[i]['path'])}")
        dlg.resize(820, 600)
        v = QVBoxLayout(dlg)
        row = QHBoxLayout()
        row.addWidget(QPushButton("导入 .lrc", clicked=lambda: self._import_lrc(edit)))
        self._lyric_dialog_info = QLabel("")
        self._lyric_dialog_info.setStyleSheet("color:#888;")
        row.addWidget(self._lyric_dialog_info, 1)
        v.addLayout(row)
        edit = QPlainTextEdit(str(self._rows[i]["tags"].get("lyrics") or ""))
        f = edit.font()
        f.setFamily("Consolas")
        edit.setFont(f)
        edit.textChanged.connect(lambda: self._lyric_dialog_info.setText(
            f"{len(edit.toPlainText())} 字符 · {edit.toPlainText().count(chr(10)) + 1} 行"))

        fetch_btn = QPushButton("读取本地 .lrc")
        fetch_btn.setToolTip("读取同目录同名 .lrc 填入")
        row.insertWidget(1, fetch_btn)

        def fetch_lyric():
            local = self._local_lyric_path(self._rows[i]["path"])
            if not local:
                self._lyric_dialog_info.setText(
                    "同目录没有同名 .lrc，可导入 .lrc 或到工具栏「歌词搜索」联网获取")
                return
            try:
                with open(local, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError as exc:
                self._lyric_dialog_info.setText(f"读取失败：{exc}")
                return
            edit.setPlainText(text)
            self._lyric_dialog_info.setText(f"已读取 {os.path.basename(local)}")

        fetch_btn.clicked.connect(fetch_lyric)
        v.addWidget(edit, 1)
        row2 = QHBoxLayout()
        row2.addStretch(1)
        ok = QPushButton("写回表单")
        ok.setStyleSheet("background:#2e7d32;color:white;padding:5px 18px;")
        ok.clicked.connect(dlg.accept)
        row2.addWidget(ok)
        row2.addWidget(QPushButton("取消", clicked=dlg.reject))
        v.addLayout(row2)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        text = edit.toPlainText()
        for j in self._edit_targets:
            self._rows[j]["tags"]["lyrics"] = text
            self._rows[j]["dirty"] = True
            self._mark_row(j)
        self._fill_form(self._rows[i])
        self._update_status()
        self.app.toast(f"歌词已写回 {len(self._edit_targets)} 个文件（记得保存）", "success")

    def _import_lrc(self, edit: QPlainTextEdit):
        f, _ = QFileDialog.getOpenFileName(self, "选择歌词文件", "",
                                           "歌词 (*.lrc *.txt);;所有文件 (*.*)")
        if not f:
            return
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            self.app.toast(f"读取失败：{exc}", "error")
            return
        edit.setPlainText(text)

    # ==================== 表格 / 搜索 / 修复 ====================
    def _sidecar_active(self):
        dialog = getattr(self, "_sidecar_dialog", None)
        return dialog is not None and (dialog.isVisible() or dialog._running)

    def _audio_tools_active(self):
        dialog = getattr(self, "_audio_tools_dialog", None)
        return dialog is not None and (dialog.isVisible() or dialog._running)

    def _local_batch_active(self):
        return self._sidecar_active() or self._audio_tools_active()

    def _sidecar_mutation_blocked(self):
        if self._local_batch_active():
            self.app.toast("请先完成或关闭本地批量窗口，再执行其它标签任务", "warning")
            return True
        return False

    def _close_batch_dialogs(self):
        for name in ("_sidecar_dialog", "_audio_tools_dialog"):
            dialog = getattr(self, name, None)
            if dialog is not None:
                dialog.reject()

    def on_unload(self):
        self._close_batch_dialogs()
        super().on_unload()

    def shutdown(self):
        self._close_batch_dialogs()
        super().shutdown()

    def _audio_tools(self):
        previous = getattr(self, "_audio_tools_dialog", None)
        if self._audio_tools_active():
            if previous.isVisible():
                previous.raise_()
                previous.activateWindow()
            else:
                self.app.toast("本地音频任务正在取消，请稍后重试", "info")
            return
        if self._sidecar_active():
            self.app.toast("请先完成或关闭目录匹配，再打开本地音频处理", "warning")
            return
        from gui_qt.common import TASKS
        if TASKS.has_owner(self):
            self.app.toast("请等待当前音乐标签任务完成，再打开本地音频处理", "warning")
            return
        if any(getattr(self, name, None) is not None and getattr(self, name).isVisible()
               for name in ("_xlsx_dialog", "_replace_dialog")):
            self.app.toast("请先关闭其它标签预览窗口，再打开本地音频处理", "warning")
            return
        selected = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        rows = [self._rows[index] for index in selected] if selected else list(self._rows)
        if not rows:
            self.app.toast("请先添加音频文件，再打开本地音频处理", "warning")
            return
        if len(rows) > 100:
            self.app.toast("每次最多处理 100 个文件，请先选择部分文件", "warning")
            return
        from gui_qt.pages.music_audio_dialog import MusicAudioDialog
        dialog = MusicAudioDialog(self, rows)
        self._audio_tools_dialog = dialog

        def filled(count):
            for index in range(len(self._rows)):
                self._mark_row(index)
            if self._edit_targets and self._edit_targets[0] < len(self._rows):
                self._fill_form(self._rows[self._edit_targets[0]])
            self._update_status()
            self.app.toast(f"已填入 {count} 个文件的 BPM 草稿（记得保存）", "success")

        dialog.applied.connect(filled)
        dialog.setWindowFlag(Qt.Window, True)
        dialog.setModal(False)
        dialog.show()

    def _sidecar_match(self):
        previous = getattr(self, "_sidecar_dialog", None)
        if self._sidecar_active():
            if previous.isVisible():
                previous.raise_()
                previous.activateWindow()
            else:
                self.app.toast("目录匹配正在取消，请稍后重试", "info")
            return
        if self._audio_tools_active():
            self.app.toast("请先完成或关闭本地音频处理，再打开目录匹配", "warning")
            return
        from gui_qt.common import TASKS
        if TASKS.has_owner(self):
            self.app.toast("请等待当前音乐标签任务完成，再打开目录匹配", "warning")
            return
        if any(getattr(self, name, None) is not None and getattr(self, name).isVisible()
               for name in ("_xlsx_dialog", "_replace_dialog")):
            self.app.toast("请先关闭其它标签预览窗口，再打开目录匹配", "warning")
            return
        selected = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        rows = [self._rows[index] for index in selected] if selected else list(self._rows)
        if not rows:
            self.app.toast("请先添加音频文件，再匹配歌词或封面目录", "warning")
            return
        if len(rows) > 100:
            self.app.toast("每次最多匹配 100 个文件，请先选择部分文件", "warning")
            return
        from gui_qt.pages.music_sidecar_dialog import MusicSidecarDialog
        dialog = MusicSidecarDialog(self, rows)
        self._sidecar_dialog = dialog
        def finished(code):
            if code != QDialog.DialogCode.Accepted or not dialog.applied:
                return
            for index in range(len(self._rows)):
                self._mark_row(index)
            if self._edit_targets and self._edit_targets[0] < len(self._rows):
                self._fill_form(self._rows[self._edit_targets[0]])
            self._update_status()
            self.app.toast(f"已填入 {dialog.applied} 个文件的标签草稿（记得保存）", "success")
        dialog.finished.connect(finished)
        dialog.setWindowFlag(Qt.Window, True)
        dialog.setModal(False)
        dialog.show()

    def _xlsx_import(self):
        if self._sidecar_mutation_blocked():
            return
        previous = getattr(self, "_xlsx_dialog", None)
        if previous is not None and previous.isVisible():
            previous.raise_()
            previous.activateWindow()
            return
        if not self._rows:
            self.app.toast("请先添加音频文件，再导入表格匹配", "warning")
            return
        f, _ = QFileDialog.getOpenFileName(self, "选择 XLSX 表格", "",
                                           "表格 (*.xlsx)")
        if not f:
            return

        def job():
            from toolbox.music_tag_workflow import read_xlsx_owned
            return read_xlsx_owned(f)

        def done(res, err):
            if err:
                self.app.toast(f"读取表格失败：{err}", "error")
                return
            headers, data = res
            dlg = _XlsxDialog(self, headers, data, self._rows)
            self._xlsx_dialog = dlg
            def finished(code):
                if code != QDialog.DialogCode.Accepted or not dlg.applied:
                    return
                for i in range(len(self._rows)):
                    self._mark_row(i)
                if self._edit_targets:
                    self._fill_form(self._rows[self._edit_targets[0]])
                self._update_status()
                self.app.toast(f"已按表格填充 {dlg.applied} 个文件（记得保存）", "success")
            dlg.finished.connect(finished)
            dlg.setWindowFlag(Qt.Window, True)
            dlg.setModal(False)
            dlg.show()

        run_bg(job, done)

    def _batch_rename(self):
        if self._local_batch_active():
            self.app.toast("请先完成或关闭本地批量窗口，再按标签改名", "warning")
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要改名的文件行", "warning")
            return
        dlg = BatchRenameDialog(self, [self._rows[i] for i in rows])
        dlg.exec()
        if not getattr(dlg, "renamed", None):
            return
        mapping = dict(dlg.renamed)
        for i in rows:
            old = self._rows[i]["path"]
            new = mapping.get(old)
            if new:
                self._rows[i]["path"] = new
                self._refresh_row_cells(i)
        self._fill_form(self._rows[rows[0]])
        self.app.toast(f"已改名 {len(dlg.renamed)} 个文件", "success")

    def _find_replace(self):
        if self._sidecar_mutation_blocked():
            return
        previous = getattr(self, "_replace_dialog", None)
        if previous is not None and previous.isVisible():
            previous.raise_()
            previous.activateWindow()
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要查找替换的文件行", "warning")
            return
        targets = [self._rows[i] for i in rows]
        dlg = FindReplaceDialog(self, targets)
        self._replace_dialog = dlg
        def finished(code):
            if code != QDialog.DialogCode.Accepted:
                return
            count = 0
            for local_i, tags in dlg.result_updates.items():
                target = targets[local_i]
                index = next((i for i, row in enumerate(self._rows) if row is target), None)
                if index is None:
                    continue
                target["tags"].update(tags)
                target["dirty"] = True
                self._refresh_row_cells(index)
                count += 1
            if self._edit_targets:
                self._fill_form(self._rows[self._edit_targets[0]])
            self.app.toast(f"已修改 {count} 个文件（记得保存）", "success")
        dlg.finished.connect(finished)
        dlg.setWindowFlag(Qt.Window, True)
        dlg.setModal(False)
        dlg.show()

    def _encoding_fix(self):
        if self._sidecar_mutation_blocked():
            return
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.app.toast("请先选中要修复编码的文件行", "warning")
            return
        dlg = EncodingFixDialog(self, [self._rows[i] for i in rows])
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for local_i, (key, value) in dlg.updates.items():
            i = rows[local_i]
            self._rows[i]["tags"][key] = value
            self._rows[i]["dirty"] = True
            self._refresh_row_cells(i)
        if self._edit_targets:
            self._fill_form(self._rows[self._edit_targets[0]])
        self.app.toast(f"已修复 {len(dlg.updates)} 个文件（记得保存）", "success")

    def _history(self):
        if self._sidecar_mutation_blocked():
            return
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        dlg = HistoryDialog(self, self._rows[i]["path"])
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.restored:
            return
        r = self._rows[i]
        for key, value in dlg.restored.items():
            if key in tags_io.FIELDS:
                r["tags"][key] = value
        r["dirty"] = True
        self._refresh_row_cells(i)
        self._fill_form(r)
        self._update_status()
        self.app.toast("已恢复历史标签（记得保存）", "success")

    def _copy_tags(self):
        i = self._current_row()
        if i is None:
            self.app.toast("请先选中一个文件", "warning")
            return
        r = self._rows[i]
        self._clipboard = ({k: str(v or "") for k, v in r["tags"].items()},
                           [tags_io.Pic(p.data, p.mime, p.type, p.desc) for p in r["pictures"]])
        self.app.toast("已复制标签与图片", "success")

    def _paste_tags(self):
        if not self._clipboard or not self._edit_targets:
            self.app.toast("剪贴板为空或未选中文件", "warning")
            return
        tags, pictures = self._clipboard
        for i in self._edit_targets:
            self._rows[i]["tags"].update(tags)
            self._rows[i]["pictures"] = [tags_io.Pic(p.data, p.mime, p.type, p.desc) for p in pictures]
            self._rows[i]["pictures_dirty"] = True
            self._rows[i]["dirty"] = True
            self._mark_row(i)
        self._fill_form(self._rows[self._edit_targets[0]])
        self._update_status()
        self.app.toast(f"已粘贴到 {len(self._edit_targets)} 个文件（记得保存）", "success")

    def _open_settings(self):
        dlg = TagSettingsDialog(self, dict(self._settings))
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._settings.update(dlg.settings)
            if _save_settings(self._settings):
                self.app.toast("设置已保存", "success")
            else:
                self.app.toast("设置未保存，请重新打开页面并核对后重试", "warning")

    # ==================== 列 / 排序 ====================
    def _row_menu(self, pos):
        if not self._edit_targets:
            return
        menu = QMenu(self)
        menu.addAction("网络匹配", self._net_match)
        menu.addAction("自动匹配", self._auto_match)
        menu.addAction("封面搜索", self._cover_search)
        menu.addAction("歌词搜索", self._lyric_search)
        menu.addSeparator()
        menu.addAction("复制标签", self._copy_tags)
        menu.addAction("粘贴标签", self._paste_tags)
        menu.addAction("标签历史", self._history)
        menu.addSeparator()
        menu.addAction("保存选中", self._save_selected)
        menu.addAction("移除选中", self._remove_selected)
        menu.addAction("清除标签", self._clear_tags)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _column_menu(self, pos):
        menu = QMenu(self)
        visible = self._settings.get("columns") or {}
        for i, (key, label, _width) in enumerate(COLUMNS):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(visible.get(key, True) is not False)
            action.triggered.connect(lambda checked, k=key: self._toggle_column(k, checked))
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction("显示全部列", lambda: self._toggle_all_columns(True))
        menu.exec(self.table.horizontalHeader().mapToGlobal(pos))

    def _toggle_column(self, key: str, visible: bool):
        cols = self._settings.setdefault("columns", {})
        cols[key] = bool(visible)
        if not _save_settings(self._settings):
            self.app.toast("列设置未保存，请重新打开页面后核对", "warning")
        self._apply_column_visibility()

    def _toggle_all_columns(self, visible: bool):
        cols = self._settings.setdefault("columns", {})
        for key, _label, _width in COLUMNS:
            cols[key] = bool(visible)
        if not _save_settings(self._settings):
            self.app.toast("列设置未保存，请重新打开页面后核对", "warning")
        self._apply_column_visibility()

    def _apply_column_visibility(self):
        cols = self._settings.get("columns") or {}
        for i, (key, _label, _width) in enumerate(COLUMNS):
            self.table.setColumnHidden(i, cols.get(key, True) is False)

    # ==================== 状态 ====================
    def _apply_filter(self, text):
        text = str(text or "").strip().lower()
        for i, r in enumerate(self._rows):
            hay = f"{os.path.basename(r['path'])} {r['tags'].get('title', '')} " \
                  f"{r['tags'].get('artist', '')} {r['tags'].get('album', '')}".lower()
            self.table.setRowHidden(i, bool(text) and text not in hay)

    def _update_status(self):
        n = len(self._rows)
        dirty = sum(1 for r in self._rows if r.get("dirty"))
        sel = self.table.selectionModel().selectedRows() if hasattr(self, "table") else []
        if sel:
            rows = [self._rows[i.row()] for i in sel if i.row() < len(self._rows)]
            dur = tags_io.fmt_duration(sum(int(r["info"].get("duration") or 0) for r in rows))
            size = 0
            for r in rows:
                try:
                    size += os.path.getsize(r["path"])
                except OSError:
                    pass
            tail = f"｜选中 {len(rows)}：{dur} · {size / 1048576:.1f} MB"
            count = sum(len(r.get("suggestions", {})) for r in rows)
            if count:
                tail += f"｜{count} 项建议，采纳后再保存"
        else:
            tail = ""
        self.status.setText(f"共 {n} 个文件，{dirty} 个已修改（●）{tail}")

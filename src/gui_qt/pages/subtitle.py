"""字幕格式转换页（PySide6 版）：批量导入 + 勾选转换。"""

import os
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QListWidgetItem,
    QPushButton, QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from toolbox.subtitle_engine import SubtitleConverter
from toolbox.date_folders import scan_date_folders, today_str
from toolbox.utils import format_size
from toolbox.config_manager import get_rename_config, load_convert_config, save_convert_config

from gui_qt.pages.base import BasePage
from gui_qt.common import run_bg
from gui_qt import theme
from gui_qt.navigation import line_icon
from gui_qt.row_widgets import RowCheckList
from gui_qt.toolbox_common import ToolSectionCard


class SubtitlePage(BasePage):
    SESSION_FIELDS = ("input_files",)

    def restore_session_data(self):
        self._refresh_list()

    EXTS = {'.bcc', '.json', '.ass', '.srt', '.txt'}
    FORMATS = [("纯文字TXT", "text"), ("带时间轴TXT", "timed_text"),
               ("LRC", "lrc"), ("ASS", "ass"), ("SRT", "srt")]

    def __init__(self, app):
        super().__init__(app)
        self.converter = SubtitleConverter()
        self.input_files = []
        self._enter_stage = 0  # 回车快捷：0=待扫描，1=待转换
        self._lyrics_ready = False
        self._date_scan_serial = 0
        self._date_scan_running = False
        self._date_scan_request = None

        # 持久化的格式选择 / 日期文件夹开关 / 原地址输出开关
        fmt_settings = load_convert_config().get("subtitle_formats", ["text", "timed_text", "lrc"])
        use_date_folder = load_convert_config().get("subtitle_use_date_folder", False)
        use_same_dir = load_convert_config().get("subtitle_use_same_dir", True)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # 文件按钮
        frow = QHBoxLayout()
        frow.addWidget(self._btn("选择文件", self._select_files))
        frow.addWidget(self._btn("选择文件夹", self._select_folder))
        # 日期文件夹：当天一键 / 指定日期 / 全部
        frow.addWidget(self._btn("当天", self._scan_today))
        self.date_combo = QComboBox()
        self.date_combo.setMinimumWidth(118)
        self.date_combo.setToolTip("工作目录下的日期文件夹（YYYYMMDD），选中后点「扫描」只处理这一天")
        frow.addWidget(self.date_combo)
        frow.addWidget(self._btn("扫描", self._scan_selected_date))
        frow.addWidget(self._btn("全部日期", self._scan_date_folders))
        self.file_count_label = QLabel("未选择文件")
        self.file_count_label.setProperty("role", "muted")
        frow.addWidget(self.file_count_label)
        frow.addStretch(1)
        scan_card = self._section("选择与扫描", "folder")
        scan_card.content_layout.addLayout(frow)
        layout.addWidget(scan_card)
        self._refresh_date_combo()

        # 输出格式（持久化）
        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel("输出格式:"))
        self.fmt_checks = {}
        for label, key in self.FORMATS:
            cb = QCheckBox(label)
            cb.setChecked(key in fmt_settings)
            cb.toggled.connect(lambda _c: self._save_fmt_settings())
            self.fmt_checks[key] = cb
            fmt_row.addWidget(cb)
        fmt_row.addStretch(1)
        fmt_card = self._section("输出格式", "document")
        fmt_card.content_layout.addLayout(fmt_row)
        layout.addWidget(fmt_card)

        # 文件列表（勾选）
        bar = QHBoxLayout()
        bar.addWidget(QLabel("已识别字幕文件:"))
        bar.addWidget(self._btn("全选", lambda: self._sel("all"), small=True))
        bar.addWidget(self._btn("反选", lambda: self._sel("invert"), small=True))
        self.clear_selection_btn = self._btn("清除", lambda: self._sel("none"), small=True)
        self.clear_selection_btn.setIconSize(QSize(16, 16))
        bar.addWidget(self.clear_selection_btn)
        bar.addWidget(self._btn("删除选中", self._delete_selected, small=True, danger=True))
        bar.addStretch(1)

        self.file_list = RowCheckList()
        self.file_list.setMaximumHeight(150)
        files_card = self._section("字幕文件", "list")
        files_card.content_layout.addLayout(bar)
        files_card.content_layout.addWidget(self.file_list)
        layout.addWidget(files_card)

        # 转换选项、操作与日志放在同一张卡片中
        opt_row = QHBoxLayout()
        self.same_dir = QCheckBox("转换后放到原地址")
        self.same_dir.setChecked(use_same_dir)
        self.same_dir.toggled.connect(lambda _c: self._save_sub_setting())
        opt_row.addWidget(self.same_dir)
        self.date_folder = QCheckBox("创建日期文件夹")
        self.date_folder.setChecked(use_date_folder)
        self.date_folder.toggled.connect(lambda _c: self._save_sub_setting())
        opt_row.addWidget(self.date_folder)
        opt_row.addStretch(1)

        action_row = QHBoxLayout()
        self.convert_btn = QPushButton("开始转换")
        self.convert_btn.setProperty("variant", "primary")
        self.convert_btn.clicked.connect(self._convert)
        action_row.addWidget(self.convert_btn)
        self.result_label = QLabel("")
        action_row.addWidget(self.result_label)
        action_row.addStretch(1)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        run_card = self._section("转换与日志", "play")
        run_card.content_layout.addLayout(opt_row)
        run_card.content_layout.addLayout(action_row)
        run_card.content_layout.addWidget(self.log_text, 1)
        layout.addWidget(run_card, 1)

        # 外层页签：字幕转换（原有界面）+ 歌词转换（原独立页并入）
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.addTab(container, "字幕转换")
        # 歌词工具控件较重：先占位，预载任务或首次打开时再构建。
        self._lyrics_placeholder = QWidget()
        self.tabs.addTab(self._lyrics_placeholder, "歌词转换")
        self.lyrics_page = None
        root.addWidget(self.tabs)
        self.on_theme_changed()

    def _preload_lyrics_page(self):
        if self._lyrics_ready or self._disposed:
            return
        from gui_qt.pages.lyrics_tool import LyricsToolPage
        page = LyricsToolPage(self.app)
        index = self.tabs.indexOf(self._lyrics_placeholder)
        self.tabs.removeTab(index)
        self._lyrics_placeholder.deleteLater()
        self._lyrics_placeholder = None
        self.tabs.insertTab(1, page, "歌词转换")
        self.lyrics_page = page
        self._lyrics_ready = True

    def ensure_ready(self):
        self._preload_lyrics_page()

    def preload_tasks(self):
        return (self._preload_lyrics_page,)

    def on_theme_changed(self):
        self.clear_selection_btn.setIcon(line_icon(
            "close", theme.current_palette().color(QPalette.ButtonText).name(), 16))
        if self.lyrics_page is not None:
            self.lyrics_page.on_theme_changed()

    def _section(self, title, icon):
        card = ToolSectionCard(title, icon=icon)
        card.layout().setContentsMargins(12, 12, 12, 12)
        card.content_layout.setSpacing(6)
        return card

    def on_show(self):
        """切回本页：工作目录可能变了 / 今天可能新建了日期文件夹 → 刷新日期下拉。"""
        self._refresh_date_combo()
        if self.tabs.currentWidget() is self.lyrics_page:
            fn = getattr(self.lyrics_page, "on_show", None)
            if fn:
                fn()

    def _btn(self, text, slot, small=False, danger=False):
        b = QPushButton(text)
        b.clicked.connect(slot)
        if danger:
            b.setProperty("variant", "danger")
        if small:
            b.setStyleSheet("padding: 2px 8px;")
        return b

    # ---- 回车快捷 / 设置持久化 ----
    def on_return_press(self):
        """第一次回车=扫描日期文件夹，第二次回车=按当前配置转换。"""
        if self.tabs.currentWidget() is self.lyrics_page:
            fn = getattr(self.lyrics_page, "on_return_press", None)
            if fn:
                fn()
            return
        if self._enter_stage == 0:
            self._enter_stage = 1
            self._scan_date_folders()
            self._log("再次按回车将按当前格式配置转换（或点「开始转换」）")
        else:
            self._enter_stage = 0
            self._convert()

    def _save_fmt_settings(self):
        """持久化字幕输出格式选择"""
        fmts = [key for key, cb in self.fmt_checks.items() if cb.isChecked()]
        s = load_convert_config()
        s["subtitle_formats"] = fmts
        save_convert_config(s)

    def _save_sub_setting(self):
        """保存字幕日期文件夹 / 原地址输出开关"""
        s = load_convert_config()
        s["subtitle_use_date_folder"] = self.date_folder.isChecked()
        s["subtitle_use_same_dir"] = self.same_dir.isChecked()
        save_convert_config(s)

    # ---- 拖放 ----
    def add_dropped_files(self, files):
        """拖放文件处理：按扩展名过滤后追加（去重）"""
        if self.tabs.currentWidget() is self.lyrics_page:
            self.lyrics_page.add_dropped_files(files)
            return
        added_names = []
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in self.EXTS and f not in self.input_files:
                self.input_files.append(f)
                added_names.append(os.path.basename(f))
        added = len(added_names)
        self.file_count_label.setText(f"已选择 {len(self.input_files)} 个文件（+{added}）")
        if added:
            self._log(f"拖放添加 {added} 个文件:")
            for name in added_names:
                self._log(f"  + {name}")
        else:
            self._log("拖放（无新文件）")
        self._refresh_list()

    def add_dropped_folder(self, folder):
        """拖放文件夹处理"""
        if self.tabs.currentWidget() is self.lyrics_page:
            self.lyrics_page.add_dropped_folder(folder)
            return
        self._add_folder_files(folder)
        self._log(f"拖放文件夹: {os.path.basename(folder)}")
        self._log_scanned()

    # ---- 文件选择 ----
    def _select_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择字幕文件", "", "字幕文件 (*.bcc *.json *.ass *.srt *.txt);;所有文件 (*.*)")
        if files:
            self.input_files = list(files)
            self._log_scanned()

    def _select_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if folder:
            self._add_folder_files(folder)
            self._log_scanned()

    def _add_folder_files(self, folder):
        self.input_files = []
        for root, _dirs, files in os.walk(folder):
            for f in files:
                if os.path.splitext(f)[1].lower() in self.EXTS:
                    self.input_files.append(os.path.join(root, f))
        self.file_count_label.setText(f"已选择 {len(self.input_files)} 个文件")

    def _scan_date_folders(self):
        self.input_files = []
        folders = scan_date_folders(self.app.work_dir)
        if not folders:
            self.log_text.setPlainText(f"工作目录下没有日期文件夹\n   当前目录: {self.app.work_dir}")
            self.file_count_label.setText("未找到日期文件夹")
            self._refresh_list()
            return
        for folder_name, _ in folders:
            folder_path = os.path.join(self.app.work_dir, folder_name)
            if not os.path.isdir(folder_path):
                continue
            for f in os.listdir(folder_path):
                fp = os.path.join(folder_path, f)
                if os.path.isfile(fp) and os.path.splitext(f)[1].lower() in self.EXTS:
                    self.input_files.append(fp)
        self.file_count_label.setText(f"已选择 {len(self.input_files)} 个文件")
        self._log_scanned()
        if not self.input_files:
            self._log(f"日期文件夹中未找到字幕文件\n   支持: {', '.join(sorted(self.EXTS))}")

    # ---- 日期筛选：当天 / 指定某一天（日期文件夹 = YYYYMMDD）----

    def _refresh_date_combo(self):
        """把工作目录下已有的日期文件夹填进下拉框（新的在前），默认选中今天。"""
        if self._disposed:
            return
        root = self.app.work_dir
        if self._date_scan_running and self._date_scan_request[1] == root:
            return
        self._date_scan_serial += 1
        self._date_scan_request = (self._date_scan_serial, root)
        if not self._date_scan_running:
            self._start_date_scan()

    def preload_is_pending(self):
        return not self._disposed and (self._date_scan_running or not self._lyrics_ready)

    def _start_date_scan(self):
        serial, root = self._date_scan_request
        try:
            skip_subfolders = tuple(get_rename_config().skip_subfolders)
        except Exception:
            skip_subfolders = ()
        self._date_scan_running = True

        def work():
            return [name for name, _ in scan_date_folders(root, skip_subfolders=skip_subfolders)]

        def done(folders, err):
            if self._disposed:
                return
            self._date_scan_running = False
            if serial != self._date_scan_request[0]:
                self._start_date_scan()
                return
            if root != self.app.work_dir:
                self._refresh_date_combo()
                return
            self._apply_date_combo([] if err else folders)

        try:
            run_bg(work, done, owner=self)
        except Exception:
            done(None, "无法开始读取日期文件夹")

    def _apply_date_combo(self, folders):
        today = today_str()
        cur = self.date_combo.currentData()
        self.date_combo.blockSignals(True)
        self.date_combo.clear()
        for name in sorted(folders, reverse=True):
            self.date_combo.addItem(name, name)
        # 默认选中今天；没有今天的文件夹则选最新一天
        idx = self.date_combo.findData(cur) if cur else -1
        if idx < 0:
            idx = self.date_combo.findData(today)
        if idx < 0 and self.date_combo.count():
            idx = 0
        if idx >= 0:
            self.date_combo.setCurrentIndex(idx)
        self.date_combo.blockSignals(False)

    def _scan_today(self):
        """只扫「当天」的日期文件夹（工作目录/YYYYMMDD）。"""
        today = today_str()
        idx = self.date_combo.findData(today)
        if idx >= 0:
            self.date_combo.setCurrentIndex(idx)
        if not os.path.isdir(os.path.join(self.app.work_dir, today)):
            self.input_files = []
            self._refresh_list()
            self.file_count_label.setText("当天无日期文件夹")
            self.log_text.setPlainText(
                f"工作目录下没有今天的日期文件夹：{today}\n"
                f"   当前目录: {self.app.work_dir}\n"
                "   可改用「全部日期」或下拉框选择其他日期")
            return
        self._scan_one_date(today)

    def _scan_selected_date(self):
        """按下拉框选中的日期扫描；未选中（空）时退回全部日期。"""
        name = self.date_combo.currentData()
        if not name:
            self._scan_date_folders()
            return
        self._scan_one_date(name)

    def _scan_one_date(self, folder_name):
        self.input_files = []
        folder_path = os.path.join(self.app.work_dir, folder_name)
        if os.path.isdir(folder_path):
            for f in sorted(os.listdir(folder_path)):
                fp = os.path.join(folder_path, f)
                if os.path.isfile(fp) and os.path.splitext(f)[1].lower() in self.EXTS:
                    self.input_files.append(fp)
        self.file_count_label.setText(
            f"{folder_name}：{len(self.input_files)} 个文件" if self.input_files
            else f"{folder_name}：无字幕文件")
        self._log_scanned()
        if not self.input_files:
            self._log(f"{folder_name} 中没有字幕文件\n"
                      f"   支持: {', '.join(sorted(self.EXTS))}")

    def _log_scanned(self):
        self.log_text.clear()
        self._refresh_list()
        if not self.input_files:
            return
        self._log(f"已选择 {len(self.input_files)} 个字幕文件:\n")
        for i, fp in enumerate(self.input_files, 1):
            self._log(f"  [{i}] {os.path.basename(fp)}  ({format_size(os.path.getsize(fp))})")
        self._log("\n勾选要转换的文件，选择输出格式后按「开始转换」\n")

    # ---- 列表 ----
    def _refresh_list(self):
        self.file_list.clear()
        for fp in self.input_files:
            item = QListWidgetItem(os.path.basename(fp))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            item.setData(Qt.UserRole, fp)
            self.file_list.addItem(item)

    def _sel(self, mode):
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if mode == "all":
                item.setCheckState(Qt.Checked)
            elif mode == "none":
                item.setCheckState(Qt.Unchecked)
            else:
                item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)

    def _checked_paths(self):
        paths = []
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if item.checkState() == Qt.Checked:
                paths.append(item.data(Qt.UserRole))
        return paths

    def _delete_selected(self):
        selected = self._checked_paths()
        if not selected:
            self._log("请先勾选要删除的字幕文件")
            return
        from toolbox.audio_engine import delete_files_safe
        ok, failed = delete_files_safe(selected)
        self._log(f"已删除 {ok} 个字幕文件（移入回收站）")
        for f in failed[:10]:
            self._log(f"  {f}")
        deleted = set(selected)
        self.input_files = [f for f in self.input_files if f not in deleted]
        self.file_count_label.setText(f"已选择 {len(self.input_files)} 个文件")
        self._refresh_list()

    # ---- 转换 ----
    def _convert(self):
        if not self.input_files:
            return
        to_convert = self._checked_paths()
        if not to_convert:
            self.app.toast("请先在列表中勾选要转换的字幕文件", "warning")
            return
        output_formats = [key for key, cb in self.fmt_checks.items() if cb.isChecked()]
        if not output_formats:
            self.app.toast("请至少选择一种输出格式", "warning")
            return

        self.log_text.clear()
        self._log(f"开始转换 {len(to_convert)} 个勾选文件...\n")

        use_same_dir = self.same_dir.isChecked()
        output_dir = None
        if not use_same_dir:
            from toolbox.config_manager import get_export_subdir
            output_dir = get_export_subdir("subtitle")
            if self.date_folder.isChecked():
                output_dir = output_dir / today_str()
            output_dir.mkdir(parents=True, exist_ok=True)
        else:
            self._log("输出到原文件地址\n")

        success_count = 0
        for filepath in to_convert:
            filename = os.path.basename(filepath)
            self._log(f"处理: {filename}")
            try:
                with open(filepath, 'rb') as f:
                    content = f.read()
                result = self.converter.convert_file(filename, content, output_formats)
                if result['success']:
                    for out_file in result['output_files']:
                        out_path = (Path(filepath).parent if use_same_dir else output_dir) / out_file['filename']
                        if isinstance(out_file['content'], str):
                            with open(out_path, 'w', encoding='utf-8') as f:
                                f.write(out_file['content'])
                        else:
                            with open(out_path, 'wb') as f:
                                f.write(out_file['content'])
                        self._log(f"  {out_file['filename']}")
                    success_count += 1
                else:
                    self._log(f"  {result['message']}")
            except Exception as e:
                self._log(f"  异常: {e}")

        self._log(f"\n转换完成: {success_count}/{len(to_convert)} 成功（每种格式单独输出）")
        self.result_label.setText(f"完成 {success_count}/{len(to_convert)}")

    def _log(self, msg):
        self.log_text.append(msg)

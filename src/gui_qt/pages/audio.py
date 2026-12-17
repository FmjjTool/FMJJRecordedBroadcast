"""音频提取页（PySide6 版）。

对应原版 gui/toolbox_pages.py AudioPage：
- 目录栏：工作目录 + 日期文件夹计数（随全局工作目录变化）
- 扫描视频/音频 → 复选框文件列表（默认勾选当天 = 北京 UTC+8，按 mtime 判断）
- 全选 / 全不选 / 仅当天；开始按钮随勾选数联动
- 开始提取 / 停止共用一个按钮，后台线程执行，进度条 + 日志
- 音频文件不需要再提取：直接作为转字幕输入（勾选「提取后自动转字幕」即可）
- 回车快捷：第一次回车=扫描，第二次回车=开始提取
- 删除日期内音频：弹复选框对话框（默认全选、全选/全不选/取消），后台移入回收站
- 外部拖入：拖入视频/音频文件/文件夹 → 追加到文件列表（标记「外部」，不限工作目录）
"""

import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QListWidgetItem,
    QProgressBar, QPushButton, QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)

from toolbox.asr_engine import (
    ASR_ENGINES, ENGINE_LABELS, ENGINE_LOCAL, ENGINE_WHISPER_API,
    AsrCancelled, local_model_ready, local_program_ready, transcribe_audio,
    validate_engine, write_subtitles,
)
from toolbox.audio_engine import (
    delete_files_safe, extract_audio_tracks, find_audio_videos,
    plan_audio_outputs, scan_audio_by_date,
)
from toolbox.config_manager import load_convert_config, save_convert_config
from toolbox.utils import format_size, is_audio_file, is_media_file

from gui_qt import theme
from gui_qt.asr_settings_dialog import AsrSettingsDialog, configured_local_model
from gui_qt.common import FlowLayout, post_to_main, run_bg
from gui_qt.gui_text import strip_emoji
from gui_qt.pages.base import BasePage
from gui_qt.row_widgets import RowCheckList
from gui_qt.toolbox_common import ToolSectionCard


class AudioPage(BasePage):
    SESSION_FIELDS = ("videos", "external_paths")
    _LOG_ROLE = QTextFormat.UserProperty + 101

    def restore_session_data(self):
        self._render_file_checks(self.videos)
        self._refresh_start_btn()

    def __init__(self, app):
        super().__init__(app)
        self.videos = []
        self.external_paths = []  # 拖入的外部视频（工作目录之外，扫描/重扫后保留）
        self.running = False
        self._batch_active = False
        self._enter_stage = 0  # 回车快捷：0=待扫描，1=待提取
        self._asr_state_serial = 0
        self._asr_state_running = False
        self._asr_state_pending = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        run_card = self._section("提取与字幕", "music")
        self.count_label = QLabel("")
        run_card.heading_layout.addWidget(self.count_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        run_card.content_layout.addWidget(self.progress)

        # 操作和识别参数共用一行，窄窗时标签与下拉、语音设置与状态各自成组换行。
        controls = FlowLayout(spacing=6, center_items=True)
        self.scan_btn = QPushButton("扫描视频/音频")
        self.scan_btn.clicked.connect(self._scan)
        controls.addWidget(self.scan_btn)
        self.start_btn = QPushButton("开始提取")
        self.start_btn.setProperty("variant", "primary")
        self.start_btn.setMinimumSize(self.start_btn.sizeHint())  # 切换为「停止」时保持原位
        self.start_btn.clicked.connect(self._toggle_extraction)
        self.start_btn.setEnabled(False)
        controls.addWidget(self.start_btn)

        def add_group(left, right):
            group = QWidget()
            row = QHBoxLayout(group)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(left)
            row.addWidget(right)
            group.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            controls.addWidget(group)

        def option_group(label, combo):
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(8)
            combo.setMinimumWidth(120)
            add_group(QLabel(label), combo)

        cfg = load_convert_config()
        self.engine_combo = QComboBox()
        for key, label in ASR_ENGINES:
            self.engine_combo.addItem(label, key)
        idx = self.engine_combo.findData(cfg.get("asr_engine", "bijian"))
        self.engine_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.engine_combo.currentIndexChanged.connect(self._on_asr_changed)
        option_group("引擎:", self.engine_combo)
        settings_btn = QPushButton("语音设置")
        settings_btn.clicked.connect(self._open_asr_settings)
        self.asr_status = QLabel("")
        self.asr_status.setStyleSheet("font-size: 11px;")
        add_group(settings_btn, self.asr_status)

        self.audio_mode_combo = QComboBox()
        self.audio_mode_combo.addItem("第一条音轨", "first")
        self.audio_mode_combo.addItem("全部音轨", "all")
        idx = self.audio_mode_combo.findData(cfg.get("audio_extract_mode", "first"))
        self.audio_mode_combo.setCurrentIndex(max(0, idx))
        self.audio_mode_combo.setToolTip("多音轨录制（如游戏+麦克风）可选「全部音轨」分别提取")
        self.audio_mode_combo.currentIndexChanged.connect(self._on_asr_changed)
        option_group("提取内容:", self.audio_mode_combo)
        run_card.content_layout.addLayout(controls)

        # 五个字幕选项另起一行，日期清理紧随其后。
        asr_options = FlowLayout(spacing=8, center_items=True)
        self.asr_check = QCheckBox("提取后自动转字幕")
        self.asr_check.setChecked(bool(cfg.get("asr_enabled", False)))
        self.asr_check.toggled.connect(self._on_asr_changed)
        asr_options.addWidget(self.asr_check)
        self.auto_summary_check = QCheckBox("转录后自动总结")
        self.auto_summary_check.setChecked(True)
        self.auto_summary_check.setToolTip(
            "本批转录结束后，将可用字幕交给直播总结；仅本次会话生效")
        asr_options.addWidget(self.auto_summary_check)
        self.skip_sub_check = QCheckBox("跳过已有字幕")
        self.skip_sub_check.setChecked(bool(cfg.get("asr_skip_existing", True)))
        self.skip_sub_check.toggled.connect(self._on_asr_changed)
        asr_options.addWidget(self.skip_sub_check)
        self.output_txt_check = QCheckBox("同时输出 TXT")
        self.output_txt_check.setChecked(bool(cfg.get("asr_output_txt", True)))
        self.output_txt_check.toggled.connect(self._on_asr_changed)
        asr_options.addWidget(self.output_txt_check)
        self.delete_audio_check = QCheckBox("转录后删除音频")
        self.delete_audio_check.setToolTip("字幕生成成功后，把提取出的 m4a 音频移入回收站")
        self.delete_audio_check.setChecked(bool(cfg.get("asr_delete_audio", False)))
        self.delete_audio_check.toggled.connect(self._on_asr_changed)
        asr_options.addWidget(self.delete_audio_check)
        del_btn = QPushButton("删除日期内音频")
        del_btn.setProperty("variant", "danger")
        del_btn.clicked.connect(self._delete_date_audio)
        asr_options.addWidget(del_btn)
        run_card.content_layout.addLayout(asr_options)
        layout.addWidget(run_card)
        self._refresh_asr_state()

        # 扫描后文件复选框列表（默认勾选当天 = 北京 UTC+8）
        head = QHBoxLayout()
        self.list_head_label = QLabel("（扫描后显示文件列表，默认勾选当天）")
        self.list_head_label.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")
        head.addWidget(self.list_head_label)
        head.addStretch(1)
        head.addWidget(self._mini_btn("全选", lambda: self._set_all_checks(True)))
        head.addWidget(self._mini_btn("全不选", lambda: self._set_all_checks(False)))
        head.addWidget(self._mini_btn("仅当天", self._check_today_only))
        self.file_list = RowCheckList()
        self.file_list.setMaximumHeight(180)
        self.file_list.itemChanged.connect(lambda _it: self._refresh_start_btn())
        files_card = self._section("待处理文件", "list")
        files_card.content_layout.addLayout(head)
        files_card.content_layout.addWidget(self.file_list)
        layout.addWidget(files_card)

        # 日志
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        log_card = self._section("运行日志", "document")
        log_card.content_layout.addWidget(self.log_text)
        layout.addWidget(log_card, 1)

    def _section(self, title, icon):
        card = ToolSectionCard(title, icon=icon)
        card.layout().setContentsMargins(12, 12, 12, 12)
        card.content_layout.setSpacing(6)
        return card

    def _mini_btn(self, text, slot):
        b = QPushButton(text)
        b.setFixedHeight(22)
        b.setStyleSheet("font-size: 10px; padding: 2px 8px;")
        b.clicked.connect(slot)
        return b

    # ==================== 回车快捷 ====================

    def on_return_press(self):
        if self._batch_active:
            return
        if self._enter_stage == 0:
            self._enter_stage = 1
            self._scan()
            self._log("再次按回车将开始提取（或点「开始提取」）")
        else:
            self._enter_stage = 0
            self._start()

    # ==================== 北京 UTC+8 当天判断 ====================

    @staticmethod
    def _today_bj_str():
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")

    @staticmethod
    def _is_today_bj(path):
        """文件 mtime 转为北京时区后，日期是否 == 北京今天。"""
        try:
            ts = Path(path).stat().st_mtime
            dt = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8)))
            return dt.strftime("%Y-%m-%d") == AudioPage._today_bj_str()
        except Exception:
            return False

    # ==================== 扫描 ====================

    def _rel(self, v):
        try:
            return v.relative_to(Path(self.app.work_dir))
        except ValueError:
            return v.name

    def _scan(self):
        if not self.app.work_dir or not os.path.isdir(self.app.work_dir):
            self._log("工作目录不存在，请先在全局设置指定", "warning")
            return
        root = Path(self.app.work_dir)
        self.videos = find_audio_videos(root)
        self.count_label.setText(f"共 {len(self.videos)} 个文件")
        self.start_btn.setEnabled(False)
        self.log_text.clear()
        if not self.videos:
            self._log("未找到视频或音频文件")
        else:
            self._log(f"扫描完成，共找到 {len(self.videos)} 个视频/音频文件:", "success")
            for i, v in enumerate(self.videos, 1):
                size = format_size(v.stat().st_size) if v.exists() else "?"
                self._log(f"  [{i}] {self._rel(v)}  ({size})")
            self._log("在下方勾选要提取的文件（默认勾选当天），按「开始提取」")
        self._render_file_checks(self.videos)
        self._refresh_start_btn()

    def _render_file_checks(self, videos):
        """渲染扫描结果的文件复选框列表。默认勾选当天（北京 UTC+8）文件。
        拖入的外部文件（不在本次扫描结果里）追加在列表尾部并保留勾选状态。"""
        self.file_list.blockSignals(True)
        self.file_list.clear()
        if not videos:
            self.list_head_label.setText("（扫描后显示文件列表，默认勾选当天）")
        else:
            self.list_head_label.setText(
                f"扫描到 {len(videos)} 个文件（默认勾选当天 = {self._today_bj_str()}）")
        scanned = {str(v) for v in videos}
        for v in videos:
            is_today = self._is_today_bj(v)
            try:
                size = format_size(v.stat().st_size) if v.exists() else "?"
            except Exception:
                size = "?"
            tag = " 当天" if is_today else ""
            item = QListWidgetItem(f"{self._rel(v)}  ({size}){tag}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if is_today else Qt.Unchecked)
            item.setData(Qt.UserRole, str(v))
            self.file_list.addItem(item)
        for f in self.external_paths:
            if f in scanned:
                continue
            self._append_external_item(f, Qt.Checked)
        self.file_list.blockSignals(False)

    def _append_external_item(self, path, check_state):
        """外部拖入文件加入列表（工作目录外显示完整路径 + 外部标记）。"""
        try:
            size = format_size(Path(path).stat().st_size) if Path(path).exists() else "?"
        except Exception:
            size = "?"
        under_work = self.app.work_dir and str(path).startswith(
            str(Path(self.app.work_dir).resolve()))
        display = self._rel(Path(path)) if under_work else str(path)
        tag = "" if under_work else " 外部"
        item = QListWidgetItem(f"{display}  ({size}){tag}")
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
        item.setCheckState(check_state)
        item.setData(Qt.UserRole, str(path))
        self.file_list.addItem(item)

    # ==================== 外部拖入 ====================

    def add_dropped_files(self, files):
        """拖入视频/音频文件 → 追加到列表（默认勾选，可提取或直接转字幕）。"""
        existing = {self.file_list.item(i).data(Qt.UserRole)
                    for i in range(self.file_list.count())}
        added = []
        for f in files:
            if not is_media_file(f) or f in self.external_paths or f in existing:
                continue
            self.external_paths.append(f)
            added.append(f)
        if added:
            self.file_list.blockSignals(True)
            for f in added:
                self._append_external_item(f, Qt.Checked)
            self.file_list.blockSignals(False)
            self._log(f"拖放添加 {len(added)} 个外部文件:", "success")
            for f in added:
                self._log(f"  + {os.path.basename(f)}")
        else:
            self._log("拖放：无新增文件（支持视频/音频文件，重复自动忽略）")
        self._refresh_start_btn()

    def add_dropped_folder(self, folder):
        """拖入文件夹 → 递归收集其中的视频/音频文件加入列表。"""
        found = []
        for root, _dirs, names in os.walk(folder):
            for n in names:
                fp = os.path.join(root, n)
                if is_media_file(fp):
                    found.append(fp)
        if found:
            self.add_dropped_files(found)
        else:
            self._log(f"拖放文件夹: {folder}（其中没有视频或音频文件）")

    def _set_all_checks(self, val):
        self.file_list.blockSignals(True)
        for i in range(self.file_list.count()):
            self.file_list.item(i).setCheckState(Qt.Checked if val else Qt.Unchecked)
        self.file_list.blockSignals(False)
        self._refresh_start_btn()

    def _check_today_only(self):
        self.file_list.blockSignals(True)
        for i in range(self.file_list.count()):
            it = self.file_list.item(i)
            it.setCheckState(Qt.Checked if self._is_today_bj(it.data(Qt.UserRole)) else Qt.Unchecked)
        self.file_list.blockSignals(False)
        self._refresh_start_btn()

    # ==================== 字幕设置 ====================

    def on_show(self):
        """切回本页时刷新本地组件和识别配置状态。"""
        self._refresh_asr_state()

    def _on_asr_changed(self, *_args):
        """保存本页的字幕选项与提取内容，刷新识别状态。"""
        cfg = load_convert_config()
        cfg["asr_enabled"] = self.asr_check.isChecked()
        cfg["asr_engine"] = self.engine_combo.currentData() or "bijian"
        cfg["asr_skip_existing"] = self.skip_sub_check.isChecked()
        cfg["asr_output_txt"] = self.output_txt_check.isChecked()
        cfg["asr_delete_audio"] = self.delete_audio_check.isChecked()
        cfg["audio_extract_mode"] = self.audio_mode_combo.currentData() or "first"
        save_convert_config(cfg)
        self._refresh_asr_state()

    def _refresh_asr_state(self):
        if self._disposed:
            return
        self._asr_state_serial += 1
        self._asr_state_pending = None
        engine = self.engine_combo.currentData()
        enabled = self.asr_check.isChecked()
        self.auto_summary_check.setEnabled(enabled)
        self.skip_sub_check.setEnabled(enabled)
        self.output_txt_check.setEnabled(enabled)
        self.delete_audio_check.setEnabled(enabled)

        if not enabled:
            text, color = "未启用", "palette(placeholder-text)"
        elif engine == ENGINE_LOCAL:
            model = configured_local_model(load_convert_config())
            self._set_asr_status("正在检测本地组件…", "palette(placeholder-text)")
            self._asr_state_pending = (self._asr_state_serial, engine, enabled, model)
            self._start_local_asr_state_check()
            return
        elif engine == ENGINE_WHISPER_API:
            cfg = load_convert_config()
            if (cfg.get("asr_whisper_key") or "").strip():
                text, color = "Whisper API 已配置", "palette(link-visited)"
            else:
                text, color = "未填 API Key（点 语音设置）", "palette(bright-text)"
        else:
            self.asr_status.clear()
            self.asr_status.hide()
            return
        self._set_asr_status(text, color)

    def _set_asr_status(self, text, color):
        self.asr_status.setText(text)
        self.asr_status.show()
        self.asr_status.setStyleSheet(f"font-size: 11px; color: {color};")

    def _start_local_asr_state_check(self):
        if self._disposed or self._asr_state_running or self._asr_state_pending is None:
            return
        request = self._asr_state_pending
        self._asr_state_pending = None
        self._asr_state_running = True
        _serial, _engine, _enabled, model = request

        def work():
            # 保留本地程序的完整性校验，只把状态读取移出界面线程。
            program_ready = local_program_ready()
            return program_ready, local_model_ready(model) if program_ready else False

        def done(result, err):
            self._asr_state_running = False
            if self._disposed:
                return
            latest = self._asr_state_pending or request
            # 相同状态的重复刷新复用本次结果，变化后的请求只保留最后一次。
            if latest[1:] == request[1:]:
                self._asr_state_pending = None
                if latest[0] == self._asr_state_serial:
                    if err:
                        text = "本地组件检测失败，请在语音设置检查后重试"
                        color = "palette(bright-text)"
                    elif not result[0]:
                        text, color = "本地程序未下载（点 语音设置）", "palette(bright-text)"
                    elif not result[1]:
                        text, color = f"模型 {model} 未下载（点 语音设置）", "palette(bright-text)"
                    else:
                        text, color = f"本地就绪 · {model}", "palette(link-visited)"
                    self._set_asr_status(text, color)
            self._start_local_asr_state_check()

        try:
            run_bg(work, done, owner=self)
        except Exception:
            done(None, "background_start_failed")

    def preload_is_pending(self):
        return not self._disposed and (self._asr_state_running or self._asr_state_pending is not None)

    def _open_asr_settings(self):
        dlg = AsrSettingsDialog(self)
        dlg.exec()
        self._refresh_asr_state()

    def _asr_options(self):
        """读取当前引擎参数（线程启动时快照）。"""
        cfg = load_convert_config()
        return {
            "engine": self.engine_combo.currentData() or "bijian",
            "local_model": configured_local_model(cfg),
            "language": cfg.get("asr_language", "zh"),
            "chunk_sec": int(float(cfg.get("asr_chunk_minutes", 10)) * 60),
            "concurrency": int(cfg.get("asr_concurrency", 3)),
            "whisper_api": {
                "base_url": cfg.get("asr_whisper_base", ""),
                "api_key": cfg.get("asr_whisper_key", ""),
                "model": cfg.get("asr_whisper_model", "whisper-1"),
            },
        }

    def _set_file_progress(self, idx, total, percent):
        overall = int((idx + percent / 100) / max(1, total) * 100)
        self.progress.setValue(max(0, min(100, overall)))

    def _transcribe_one(self, audio, idx, total, opts):
        """单个音频转字幕；成功/失败/取消分别返回 True/False/None。"""
        audio = Path(audio)
        with_txt = self.output_txt_check.isChecked()
        self._log_progress = -100
        post_to_main(self._log, f"  转字幕（{ENGINE_LABELS.get(opts['engine'], opts['engine'])}）...", "link")

        def on_progress(percent, message):
            post_to_main(self._set_file_progress, idx, total, 35 + int(percent * 0.65))
            if percent - self._log_progress >= 15:
                self._log_progress = percent
                post_to_main(self._log, f"     {message}",
                             "success" if percent >= 100 else "link")

        try:
            segments = transcribe_audio(
                audio, opts["engine"],
                local_model=opts["local_model"],
                whisper_api=opts["whisper_api"],
                language=opts["language"],
                chunk_sec=opts["chunk_sec"],
                concurrency=opts["concurrency"],
                progress=on_progress,
                cancel=lambda: not self.running,
            )
            files = write_subtitles(segments, audio, with_txt=with_txt)
            post_to_main(self._log, "  字幕: " + ", ".join(f.name for f in files), "success")
            self._remember_summary_transcript(files)
            return True
        except AsrCancelled:
            post_to_main(self._log, "  字幕识别已停止", "warning")
            return None
        except Exception as exc:  # noqa: BLE001
            post_to_main(self._log, f"  字幕失败: {str(exc)[:160]}", "danger")
        return False

    def _remember_summary_transcript(self, files):
        """仅收集本批可用字幕；同次输出优先 TXT，跳过项由调用方传 SRT。"""
        if not getattr(self, "_summary_after_transcription", False):
            return
        candidates = sorted((Path(path) for path in files),
                            key=lambda path: path.suffix.lower() != ".txt")
        for path in candidates:
            try:
                if not path.is_file() or path.stat().st_size == 0:
                    continue
            except OSError:
                continue
            if path not in self._summary_transcripts:
                self._summary_transcripts.append(path)
            break

    # ==================== 提取 ====================

    def _selected_videos(self):
        return [Path(self.file_list.item(i).data(Qt.UserRole))
                for i in range(self.file_list.count())
                if self.file_list.item(i).checkState() == Qt.Checked]

    def _refresh_start_btn(self):
        selected = self._selected_videos()
        if self._batch_active:
            text = "停止" if self.running else "停止中"
            variant, enabled = "danger", self.running
        else:
            text, variant, enabled = "开始提取", "primary", bool(selected)
        self.start_btn.setText(text)
        self.start_btn.setEnabled(enabled)
        if self.start_btn.property("variant") != variant:
            self.start_btn.setProperty("variant", variant)
            self.start_btn.style().unpolish(self.start_btn)
            self.start_btn.style().polish(self.start_btn)
            self.start_btn.update()
        self.scan_btn.setEnabled(not self._batch_active)
        total = self.file_list.count()
        if total or self.videos:
            self.count_label.setText(f"共 {total} 个文件，已勾选 {len(selected)}")

    def _toggle_extraction(self):
        if self._batch_active:
            # 请求停止后仍占用本批次，等工作线程结束再开放下一次提取。
            self.running = False
            self._refresh_start_btn()
        else:
            self._start()

    def _start(self):
        if self._batch_active:
            return
        to_process = self._selected_videos()
        if not to_process:
            self._log("未勾选任何文件")
            return
        asr_enabled = self.asr_check.isChecked()
        if not asr_enabled and all(is_audio_file(str(p)) for p in to_process):
            self._log("勾选的均为音频文件，未开启「提取后自动转字幕」，没有可执行的提取任务")
            return
        opts = self._asr_options() if asr_enabled else None
        if opts:
            problem = validate_engine(opts["engine"], opts["local_model"],
                                      opts["whisper_api"])
            if problem:
                self._log(f"{problem}", "warning")
                self.app.toast(problem, "warning")
                return
        self._batch_active = True
        self.running = True
        self._to_process = to_process
        self._asr_enabled = asr_enabled
        self._asr_opts = opts
        self._summary_after_transcription = (
            asr_enabled and self.auto_summary_check.isChecked())
        self._summary_transcripts = []
        self._refresh_start_btn()
        self.progress.setValue(0)
        self.log_text.clear()
        suffix = "（含字幕）" if asr_enabled else ""
        self._log(f"开始提取音频{suffix}（{len(to_process)} 个文件）...", "link")
        try:
            run_bg(self._extract_thread, self._finish, owner=self)
        except RuntimeError:
            self._finish(None, "线程启动失败")

    def _relocate_source(self, src):
        """扫描后文件被移动/改名时，按文件名在工作目录内找回（同名取最新修改的）。

        整批只建一次索引：文件被整理进日期文件夹时，避免每个文件都全盘遍历。
        """
        try:
            if src.exists():
                return src
        except OSError:
            pass
        root = Path(self.app.work_dir) if self.app.work_dir else None
        if root is None or not root.is_dir():
            return None
        if getattr(self, "_relocate_index", None) is None:
            index = {}
            try:
                for p in root.rglob("*"):
                    try:
                        if p.is_file():
                            index.setdefault(p.name.lower(), []).append(p)
                    except OSError:
                        continue
            except OSError:
                pass
            self._relocate_index = index
        matches = self._relocate_index.get(src.name.lower()) or []
        if not matches:
            return None
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]

    def _update_item_path(self, old, new):
        """把列表项里的旧路径替换成找回后的新路径（主线程执行）。"""
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if item.data(Qt.UserRole) == old:
                item.setData(Qt.UserRole, new)
                break

    def _extract_thread(self):
        to_process = self._to_process
        total = len(to_process)
        stats = {"success": 0, "failed": 0, "skipped": 0, "missing": 0,
                 "subtitle": 0, "subtitle_failed": 0, "subtitle_skipped": 0,
                 "source_audio": 0, "audio_deleted": 0, "audio_delete_failed": 0}
        opts = getattr(self, "_asr_opts", None)
        self._relocate_index = None
        for i, src in enumerate(to_process):
            if not self.running:
                break
            # 扫描后文件可能被整理/重命名/迁移到日期文件夹，先按文件名找回
            resolved = self._relocate_source(src)
            if resolved is None:
                stats["missing"] += 1
                post_to_main(self._log,
                             f"源视频不存在（可能已被移动或改名）: {self._rel(src)}", "danger")
                post_to_main(self._log, "   请重新点「扫描视频」后再开始", "warning")
                post_to_main(self._set_file_progress, i, total, 100)
                continue
            if resolved != src:
                post_to_main(self._log, f"已按文件名找回: {self._rel(resolved)}", "success")
                post_to_main(self._update_item_path, str(src), str(resolved))
                src = resolved
            audio = src.with_suffix(".m4a")
            audio_outputs = []
            all_tracks = self.audio_mode_combo.currentData() == "all"
            try:
                if is_audio_file(str(src)):
                    # 已经是音频：不再调用 ffmpeg 提取，直接作为转字幕输入。
                    # audio_outputs 保持为空，避免「转录后删除音频」删掉用户的原文件。
                    audio = src
                    stats["source_audio"] += 1
                    post_to_main(self._log, f"{self._rel(src)} -> 已是音频，跳过提取", "success")
                    post_to_main(self._set_file_progress, i, total, 35)
                else:
                    planned = plan_audio_outputs(src, all_tracks)
                    if planned and all(p.exists() and p.stat().st_size > 0 for p in planned):
                        audio = planned[0]
                        audio_outputs = planned
                        post_to_main(self._log, f"{self._rel(src)} -> 已存在，跳过提取", "success")
                        stats["skipped"] += 1
                    else:
                        post_to_main(self._log, f"{self._rel(src)}")
                        post_to_main(self._set_file_progress, i, total, 5)
                        audio_outputs = extract_audio_tracks(src, all_tracks)
                        audio = audio_outputs[0]
                        stats["success"] += 1
                        for produced in audio_outputs:
                            post_to_main(self._log, f"  完成 -> {produced.name}", "success")
            except Exception as e:
                stats["failed"] += 1
                post_to_main(self._log, f"  失败: {e}", "danger")

            if opts and self.running and audio.exists():
                srt = audio.with_suffix(".srt")
                if (self.skip_sub_check.isChecked() and srt.exists()
                        and srt.stat().st_size > 0):
                    stats["subtitle_skipped"] += 1
                    post_to_main(self._log, f"  已有字幕，跳过（{srt.name}）", "success")
                    self._remember_summary_transcript([srt])
                else:
                    transcribed = self._transcribe_one(audio, i, total, opts)
                    if transcribed:
                        stats["subtitle"] += 1
                        if self.delete_audio_check.isChecked() and audio_outputs:
                            deleted, failed = delete_files_safe(audio_outputs)
                            if deleted:
                                stats["audio_deleted"] += deleted
                                post_to_main(self._log,
                                             f"  已移入回收站 {deleted} 个音频", "success")
                            if failed:
                                stats["audio_delete_failed"] += len(failed)
                                post_to_main(self._log,
                                             f"  音频删除失败: {'; '.join(failed[:1])}", "danger")
                    elif transcribed is False:
                        # 用户主动停止不计为识别失败，只影响最终日志状态。
                        stats["subtitle_failed"] += 1
            post_to_main(self._set_file_progress, i, total, 100)

        state = "已完成" if self.running else "已停止"
        summary = (f"\n{state}: 音频成功{stats['success']}, 失败{stats['failed']}, "
                   f"跳过{stats['skipped']}")
        if stats["source_audio"]:
            summary += f"，音频输入{stats['source_audio']}"
        if stats["missing"]:
            summary += f"，源文件缺失{stats['missing']}"
        if opts:
            summary += (f"；字幕 {stats['subtitle']} 个，"
                        f"失败{stats['subtitle_failed']}，"
                        f"已有跳过{stats['subtitle_skipped']}")
            if stats["audio_deleted"]:
                summary += f"，已删音频{stats['audio_deleted']}"
            if stats["audio_delete_failed"]:
                summary += f"，音频删除失败{stats['audio_delete_failed']}"
        has_failures = any(stats[key] for key in (
            "failed", "subtitle_failed", "missing", "audio_delete_failed"))
        summary_role = ("danger" if has_failures else
                        "success" if self.running else "warning")
        post_to_main(self._log, summary, summary_role)

    def _finish(self, _result, error):
        if error:
            self._log("提取任务异常结束，请查看运行日志后重试", "danger")
        forward_summary = (not error and self.running
                           and getattr(self, "_summary_after_transcription", False))
        transcripts = list(getattr(self, "_summary_transcripts", []))
        self.running = False
        self._batch_active = False
        self._refresh_start_btn()
        if forward_summary and transcripts:
            self._open_summary(transcripts)

    def _open_summary(self, transcripts):
        try:
            self.app.show_page("livestream_summary")
            page = self.app.pages["livestream_summary"]
            accepted = page.open_transcripts(transcripts, auto_start=True)
        except Exception:  # noqa: BLE001
            self._log("交给直播总结失败，请在直播总结页选择本次字幕后重试", "danger")
            self.app.toast("交给直播总结失败，请在直播总结页重试", "error")
            return
        if accepted is False:
            self._log("本次字幕尚未交给直播总结，请查看直播总结页的提示", "warning")
        else:
            self._log(f"已将 {len(transcripts)} 个转录文件交给直播总结", "success")

    def _log(self, msg, role="text"):
        """按调用方的实际结果着色，不从“失败0”或文件名猜测状态。"""
        scroll = self.log_text.verticalScrollBar()
        follow_tail = scroll.value() >= scroll.maximum()
        document = self.log_text.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.End)
        fmt = QTextCharFormat()
        fmt.setProperty(self._LOG_ROLE, role)
        fmt.setForeground(QColor(theme.color(role)))
        cursor.beginEditBlock()
        if not document.isEmpty():
            cursor.insertBlock()
        # 直接插入纯文本，避免 append 的全局关键词着色和 HTML 自动识别。
        cursor.insertText(strip_emoji(str(msg)), fmt)
        cursor.endEditBlock()
        if follow_tail:
            scroll.setValue(scroll.maximum())

    def on_theme_changed(self):
        """原地刷新日志语义色，保留正文、选择和滚动位置。"""
        document = self.log_text.document()
        edits = []
        block = document.firstBlock()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                if fragment.isValid():
                    role = fragment.charFormat().property(self._LOG_ROLE)
                    if role:
                        edits.append((fragment.position(), fragment.length(), role))
                iterator += 1
            block = block.next()
        selection = self.log_text.textCursor()
        scroll_x = self.log_text.horizontalScrollBar().value()
        scroll_y = self.log_text.verticalScrollBar().value()
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for start, length, role in edits:
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.KeepAnchor)
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(theme.color(role)))
            cursor.mergeCharFormat(fmt)
        cursor.endEditBlock()
        self.log_text.setTextCursor(selection)
        self.log_text.horizontalScrollBar().setValue(scroll_x)
        self.log_text.verticalScrollBar().setValue(scroll_y)

    # ==================== 删除日期内音频（结果写入日志） ====================

    def _delete_date_audio(self):
        """弹复选框对话框，让用户确认要删除的音频（默认全选）。"""
        if not os.path.isdir(self.app.work_dir):
            self._log("工作目录不存在，无法删除", "danger")
            return
        groups = scan_audio_by_date(Path(self.app.work_dir))
        all_files = [p for paths in groups.values() for p in paths]
        if not all_files:
            self._log("日期文件夹内未找到音频文件，无需删除")
            return
        self._show_delete_audio_dialog(all_files)

    def _show_delete_audio_dialog(self, all_files):
        """弹带复选框的删除确认对话框，默认全选。"""
        dlg = QDialog(self)
        dlg.setWindowTitle("删除日期内音频")
        dlg.resize(600, 580)
        v = QVBoxLayout(dlg)
        v.addWidget(QLabel(
            f"共 {len(all_files)} 个音频文件（默认全选，取消勾选可保留）"))

        lst = RowCheckList()
        for p in all_files:
            try:
                size = format_size(p.stat().st_size) if p.exists() else "?"
            except Exception:
                size = "?"
            item = QListWidgetItem(f"{self._rel(p)}  ({size})")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            item.setData(Qt.UserRole, str(p))
            lst.addItem(item)
        v.addWidget(lst, 1)

        btn_frame = QHBoxLayout()
        all_btn = QPushButton("全选")
        all_btn.clicked.connect(lambda: self._dlg_set_checks(lst, True))
        btn_frame.addWidget(all_btn)
        none_btn = QPushButton("全不选")
        none_btn.clicked.connect(lambda: self._dlg_set_checks(lst, False))
        btn_frame.addWidget(none_btn)
        btn_frame.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(dlg.reject)
        btn_frame.addWidget(cancel_btn)
        ok_btn = QPushButton("确认删除选中")
        ok_btn.setProperty("variant", "danger")
        ok_btn.clicked.connect(lambda: self._do_delete_audio(dlg, lst))
        btn_frame.addWidget(ok_btn)
        v.addLayout(btn_frame)
        dlg.exec()

    def _dlg_set_checks(self, lst, val):
        for i in range(lst.count()):
            lst.item(i).setCheckState(Qt.Checked if val else Qt.Unchecked)

    def _do_delete_audio(self, dlg, lst):
        to_delete = [Path(lst.item(i).data(Qt.UserRole)) for i in range(lst.count())
                     if lst.item(i).checkState() == Qt.Checked]
        dlg.accept()
        if not to_delete:
            self._log("未勾选任何文件，未删除")
            return
        self._log(f"开始删除 {len(to_delete)} 个音频（移入回收站）...", "link")

        def work():
            return delete_files_safe(to_delete)

        def done(result, err):
            if err:
                self._log(f"删除失败: {err}", "danger")
                return
            ok, failed = result
            self._log(f"已删除 {ok} 个音频（移入回收站）",
                      "success" if ok else "warning")
            for f in failed[:20]:
                self._log(f"  {f}", "danger")
            if failed:
                self._log(f"  （共有 {len(failed)} 个失败）", "danger")

        run_bg(work, done)

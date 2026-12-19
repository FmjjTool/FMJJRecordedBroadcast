# -*- coding: utf-8 -*-
"""视频弹幕合成的非模态入口；媒体处理复用既有引擎。"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton, QSpinBox,
    QVBoxLayout, QWidget,
)

_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^，。；：、（）()\n]*")


def _error_text(error) -> str:
    """引擎错误 → 界面上一句话：去掉绝对路径，过长则交给默认提示。"""
    text = str(error or "").strip()
    if not text or len(text) > 200:
        return ""
    return _WIN_PATH_RE.sub("", text).strip().rstrip("：:，, ")


class DanmakuRenderDialog(QDialog):
    progress_changed = Signal(int, int, int)
    status_changed = Signal(int, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("视频弹幕渲染")
        self.setProperty("windowSurface", True)
        self.setModal(False)
        self.resize(720, 560)
        self.setMinimumSize(420, 300)
        self._thread = None
        self._cancel = threading.Event()
        self._result = None
        self._serial = 0
        self._close_when_done = False
        self._pairs = []
        self._auto_output = ""
        self._scanning = False
        self._full_mode = False
        self._stage = ""
        self._summary = ""
        self._failure = ""
        self._restoring = False
        self.progress_changed.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self.status_changed.connect(self._on_status_text, Qt.ConnectionType.QueuedConnection)
        self._poll = QTimer(self)
        self._poll.setInterval(100)
        self._poll.timeout.connect(self._check_done)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        form = self._form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(8)
        self._inputs = []
        self.folder, self._folder_btn, _ = self._folder_row(
            form, "来源文件夹", "选文件夹即可自动匹配视频与弹幕", self._pick_folder,
            "选定录制所在文件夹后自动匹配视频与弹幕文件")
        self.video = self._file_row(form, "视频文件 *", "选择 TS、FLV 或 MP4 视频", self._pick_video)
        self.danmaku = self._file_row(form, "弹幕文件 *", "选择 JSONL、JSON 或回放 ZIP", self._pick_danmaku)
        self.pair = QComboBox()
        self.pair.setToolTip("从文件夹里找到的视频（← 后面是自动匹配到的弹幕文件）")
        self.pair.currentIndexChanged.connect(self._on_pair_changed)
        self.pair_row = QWidget()
        pair_layout = QHBoxLayout(self.pair_row)
        pair_layout.setContentsMargins(0, 0, 0, 0)
        pair_layout.addWidget(self.pair, 1)
        form.addRow("匹配结果", self.pair_row)
        self.pair_row.setVisible(False)
        self.output = self._file_row(form, "输出文件 *", "选择新 MP4 文件，不覆盖已有文件", self._pick_output)
        self.mode = QComboBox()
        self.mode.addItems(["自动选择弹幕密集片段", "从指定时间开始", "渲染全片（分片缓存）"])
        self.mode.setToolTip(
            "渲染全片：按 3 分钟分片烧录到缓存目录，中断后可续载，完成后自动合成")
        self.mode.currentIndexChanged.connect(self._sync_mode)
        form.addRow("渲染范围", self.mode)
        self.start = QSpinBox()
        self.start.setRange(0, 604800)
        self.start.setSuffix(" 秒")
        self.start.setEnabled(False)
        form.addRow("开始位置", self.start)
        self.duration = QSpinBox()
        self.duration.setRange(1, 7200)
        self.duration.setValue(60)
        self.duration.setSuffix(" 秒")
        form.addRow("片段时长", self.duration)
        self.align_first = QCheckBox("首条弹幕对齐片头（整场弹幕会提前）")
        self.align_first.setToolTip(
            "以首条聊天或礼物为准，整场弹幕提前；视频、音轨与北京时间不变，未勾选按原时间显示")
        self.align_first.clicked.connect(self._refresh_cache_hint)
        self.video.textChanged.connect(lambda: self.align_first.setChecked(False))
        self.danmaku.textChanged.connect(lambda: self.align_first.setChecked(False))
        form.addRow("弹幕时间", self.align_first)
        self.cache_dir, self._cache_btn, self.cache_row = self._folder_row(
            form, "缓存位置 *", "选择存放分片缓存的文件夹（自动按录制日期建子文件夹）",
            self._pick_cache_dir, "分片缓存在该文件夹下的「录制日期」缓存文件夹里，中断后再开始可续载")
        layout.addLayout(form)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status = QLabel("选一个文件夹即可自动匹配视频与弹幕（默认 60 秒片段）。")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        layout.addStretch(1)
        buttons = QDialogButtonBox()
        buttons.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        close = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_cancel = buttons.addButton("取消渲染", QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_cancel.setEnabled(False)
        self.btn_run = buttons.addButton("开始渲染", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_run.setProperty("variant", "primary")
        close.clicked.connect(self.reject)
        self.btn_cancel.clicked.connect(self._request_cancel)
        self.btn_run.clicked.connect(self._run)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(buttons)
        layout.addLayout(button_row)
        self._sync_mode()
        self._restore_last_job()
        screen = self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            self.resize(min(760, area.width()), min(560, area.height()))

    def _file_row(self, form, label, placeholder, slot):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText(placeholder)
        button = QPushButton("选择文件")
        button.clicked.connect(slot)
        layout.addWidget(edit, 1)
        layout.addWidget(button)
        form.addRow(label, row)
        self._inputs.append(button)
        return edit

    def _folder_row(self, form, label, placeholder, slot, tooltip=""):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText(placeholder)
        button = QPushButton("选择文件夹")
        if tooltip:
            button.setToolTip(tooltip)
        button.clicked.connect(slot)
        layout.addWidget(edit, 1)
        layout.addWidget(button)
        form.addRow(label, row)
        self._inputs.append(button)
        return edit, button, row

    @staticmethod
    def _set_path(edit, value):
        if value:
            edit.setText(value)
            edit.setToolTip(value)

    @staticmethod
    def _danmaku_dirs():
        """本软件自己的弹幕导出目录（按平台/主播并入录制目录，兼容旧分类目录）。"""
        from toolbox.config_manager import get_export_subdir_path
        result = []
        for category in ("danmaku", "danmaku_bili"):
            try:
                base = get_export_subdir_path(category)
            except Exception:
                continue
            for folder in (base, base / "实时记录"):
                if folder.is_dir() and folder not in result:
                    result.append(folder)
        try:
            live = get_export_subdir_path("live_record")
        except Exception:
            live = None
        if live is not None and live.is_dir():
            try:
                platforms = sorted(live.iterdir(), key=lambda p: p.name)
            except OSError:
                platforms = []
            for platform in platforms:
                if not platform.is_dir():
                    continue
                try:
                    anchors = sorted(platform.iterdir(), key=lambda p: p.name)
                except OSError:
                    continue
                for anchor in anchors:
                    folder = anchor / "弹幕"
                    if folder.is_dir():
                        result.append(folder)
                        realtime = folder / "实时记录"
                        if realtime.is_dir():
                            result.append(realtime)
        return result

    def _pick_folder(self):
        if self._scanning:
            return
        folder = QFileDialog.getExistingDirectory(self, "选择录制文件夹", "")
        if not folder:
            return
        self._set_path(self.folder, folder)
        self._scanning = True
        self.status.setText("正在扫描文件夹并匹配弹幕…")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            from toolbox.danmaku_render import match_folder
            pairs = match_folder(folder, extra_dirs=self._danmaku_dirs())
        except Exception:
            pairs = []
        finally:
            QApplication.restoreOverrideCursor()
            self._scanning = False
        if not pairs:
            self.pair_row.setVisible(False)
            self._pairs = []
            self.status.setText(
                "这个文件夹里没有找到录制视频（.ts / .flv / .mp4），请换一个文件夹或手动选择文件。")
            return
        self._apply_pairs(pairs, folder)

    def _apply_pairs(self, pairs, folder):
        self._pairs = [p for p in pairs if isinstance(p, dict) and p.get("video")]
        if not self._pairs:
            self.pair_row.setVisible(False)
            return
        self.pair.blockSignals(True)
        self.pair.clear()
        for item in self._pairs:
            self.pair.addItem(item.get("label") or os.path.basename(item["video"]))
        self.pair.setCurrentIndex(0)
        self.pair.blockSignals(False)
        self.pair_row.setVisible(len(self._pairs) > 1)
        self._apply_pair(self._pairs[0])
        missing = sum(1 for p in self._pairs if not p.get("danmaku"))
        text = f"已从文件夹匹配 {len(self._pairs)} 个视频"
        if missing == len(self._pairs):
            text += "，但没有找到对应的弹幕文件，请手动选择弹幕。"
        elif missing:
            text += f"，其中 {missing} 个没匹配到弹幕，可在上方「匹配结果」里切换或手动选择。"
        else:
            text += "，已自动填好弹幕文件。"
        self.status.setText(text)

    def _on_pair_changed(self, index):
        if 0 <= index < len(self._pairs):
            self._apply_pair(self._pairs[index])

    def _apply_pair(self, item):
        self._set_path(self.video, item.get("video") or "")
        self._set_path(self.danmaku, item.get("danmaku") or "")
        if not item.get("danmaku"):
            self.danmaku.clear()
            self.danmaku.setToolTip("")
        self._fill_output(self.video.text())
        if self.mode.currentIndex() == 2:
            self._refresh_cache_hint()

    def _fill_output(self, video):
        """视频变化时给出默认输出名；用户自己改过的输出名不覆盖。"""
        current = self.output.text().strip()
        if current and os.path.normcase(current) != os.path.normcase(self._auto_output):
            return
        if not video:
            return
        auto = str(Path(video).with_name(Path(video).stem + "_弹幕.mp4"))
        self._auto_output = auto
        self._set_path(self.output, auto)
        if self.mode.currentIndex() == 2 and not self.cache_dir.text().strip():
            self._default_cache_dir()

    def _refresh_cache_hint(self):
        """全片模式：提示缓存位置里有没有可续载的分片。"""
        if self._restoring or self._thread is not None or self.mode.currentIndex() != 2:
            return
        video, danmaku, cache = (self.video.text().strip(), self.danmaku.text().strip(),
                                 self.cache_dir.text().strip())
        if not (video and danmaku and cache):
            return
        try:
            from toolbox.danmaku_render import RenderOptions, inspect_full_job
            info = inspect_full_job(video, danmaku, cache_root=cache,
                                    options=RenderOptions(align_first=self.align_first.isChecked()))
        except Exception:
            info = {}
        done, total = int(info.get("done", 0)), int(info.get("segments", 0))
        if total > 0 and 0 < done < total:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(99, done * 100 // total))
            self.status.setText(
                "发现未完成的分片缓存（已完成 %d/%d 片），开始渲染将从断点续载。" % (done, total))
        elif self.status.text().startswith(
                ("发现未完成的分片缓存", "已找回上次未完成", "渲染全片：", "选一个文件夹即可自动匹配")):
            self.progress.setValue(0)
            self.status.setText(
                "渲染全片：分片烧录到「缓存位置/录制日期」，完成后自动合成。")

    def _restore_last_job(self):
        """软件退出或重启后再打开本窗口：找回上次未完成的全片渲染现场。"""
        from toolbox.danmaku_render import (
            RenderOptions, clear_resume_state, inspect_full_job, load_resume_state)
        state = load_resume_state()
        if not state:
            return
        options = state["options"]
        if options != RenderOptions(align_first=options.align_first):
            return                          # 未在本窗口开放的渲染参数不接管
        video, danmaku, output = state["video"], state["danmaku"], state["out"]
        cache = state["cache_root"]
        if os.path.lexists(output):
            clear_resume_state()        # 上次已合成完成，只是没来得及清理现场
            return
        if not (os.path.isfile(video) and os.path.isfile(danmaku) and os.path.isdir(cache)):
            return
        info = inspect_full_job(video, danmaku, cache_root=cache,
                                segment_seconds=state["segment_seconds"],
                                options=state["options"])
        done, total = int(info.get("done", 0)), int(info.get("segments", 0))
        if not total or done <= 0 or info.get("complete"):
            return
        self._restoring = True
        try:
            self._set_path(self.video, video)
            self._set_path(self.danmaku, danmaku)
            self._set_path(self.output, output)
            self._set_path(self.cache_dir, cache)
            self.align_first.setChecked(options.align_first)
            self.mode.setCurrentIndex(2)
        finally:
            self._restoring = False
        self.progress.setRange(0, 100)
        self.progress.setValue(min(99, done * 100 // total))
        self.status.setText(
            "已找回上次未完成的全片渲染（完成 %d/%d 片），点击「开始渲染」将从断点续载。" % (done, total))

    def _pick_video(self):
        value, _ = QFileDialog.getOpenFileName(self, "选择视频", "", "视频 (*.ts *.flv *.mp4)")
        if not value:
            return
        self._set_path(self.video, value)
        self.pair_row.setVisible(False)
        self._fill_output(value)
        self._refresh_cache_hint()

    def _pick_danmaku(self):
        start_dir = os.path.dirname(self.video.text().strip()) or ""
        value, _ = QFileDialog.getOpenFileName(
            self, "选择弹幕", start_dir, "弹幕 (*.jsonl *.json *.zip *.txt)")
        self._set_path(self.danmaku, value)
        self._refresh_cache_hint()

    def _pick_output(self):
        value, _ = QFileDialog.getSaveFileName(
            self, "选择新输出文件", self.output.text(), "MP4 视频 (*.mp4)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if value:
            self._auto_output = ""
            self._set_path(self.output, value)

    def _pick_cache_dir(self):
        start = (self.cache_dir.text().strip()
                 or os.path.dirname(self.output.text().strip())
                 or os.path.dirname(self.video.text().strip()) or "")
        value = QFileDialog.getExistingDirectory(self, "选择缓存位置", start)
        if value:
            self._set_path(self.cache_dir, value)
            self._refresh_cache_hint()

    def _default_cache_dir(self):
        """全片模式的默认缓存位置：输出文件所在目录（用户可再改）。"""
        out = self.output.text().strip()
        base = os.path.dirname(out) if out else ""
        if not base:
            video = self.video.text().strip()
            base = os.path.dirname(video) if video else ""
        if base:
            self._set_path(self.cache_dir, base)

    def _sync_mode(self):
        idle = self._thread is None
        mode = self.mode.currentIndex()
        self.start.setEnabled(idle and mode == 1)
        self.duration.setEnabled(idle and mode != 2)
        self._cache_btn.setEnabled(idle and mode == 2)
        self.align_first.setEnabled(idle and mode == 2)
        self._form.setRowVisible(self.start, mode != 2)
        self._form.setRowVisible(self.duration, mode != 2)
        self._form.setRowVisible(self.align_first, mode == 2)
        self._form.setRowVisible(self.cache_row, mode == 2)
        if not idle or self._restoring:
            return
        if mode == 2:
            if self.status.text().startswith("选一个文件夹即可自动匹配"):
                self.status.setText("渲染全片：默认按录制时间显示；勾选对齐片头会将整场弹幕提前。")
            if not self.cache_dir.text().strip():
                self._default_cache_dir()
            self._refresh_cache_hint()
        elif self.status.text().startswith(("发现未完成的分片缓存", "渲染全片：")):
            self.status.setText("选一个文件夹即可自动匹配视频与弹幕（默认 60 秒片段）。")

    def _set_busy(self, busy):
        for button in self._inputs:
            button.setEnabled(not busy)
        self.pair.setEnabled(not busy)
        self.mode.setEnabled(not busy)
        self.btn_run.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy and not self._cancel.is_set())
        self._sync_mode()

    def _run(self):
        if self._thread is not None:
            return
        video, danmaku, output = (edit.text().strip() for edit in (self.video, self.danmaku, self.output))
        if not all((video, danmaku, output)):
            self.status.setText("请先选择视频、弹幕和输出文件。")
            return
        mode = self.mode.currentIndex()
        cache = self.cache_dir.text().strip()
        if mode == 2 and not cache:
            self.status.setText("请先选择缓存位置。")
            return
        start = None if mode == 0 else self.start.value() * 1000
        duration = self.duration.value() * 1000
        align_first = mode == 2 and self.align_first.isChecked()
        self._serial += 1
        serial = self._serial
        self._cancel.clear()
        self._result = None
        self._close_when_done = False
        self._full_mode = mode == 2
        self._stage = ""
        self._summary = ""
        self._failure = ""
        self.progress.setRange(0, 0)
        self.status.setText("正在准备头像与弹幕数据，随后开始渲染。")

        def work():
            try:
                from toolbox.danmaku_render import RenderOptions, prefetch_avatars, render, render_full
                # 榜单头像在渲染前预取到本地缓存；渲染阶段只读本地文件
                prefetch_avatars(danmaku, cancel=self._cancel)

                def report(current, total):
                    self.progress_changed.emit(serial, current, total)

                if mode == 2:
                    result = render_full(
                        video, danmaku, output, cache_root=cache,
                        options=RenderOptions(align_first=align_first), on_progress=report,
                        on_status=lambda text: self.status_changed.emit(serial, text),
                        cancel=self._cancel)
                    if isinstance(result, dict) and result.get("ok") is True:
                        summary = "全片 %s 片" % result.get("segments", 0)
                        if result.get("reused_segments"):
                            summary += "，续载 %s 片" % result["reused_segments"]
                        if result.get("advance_ms"):
                            summary += "，弹幕已提前 %.3f 秒" % (result["advance_ms"] / 1000)
                        elif result.get("first_event_ms", 0) >= 1000:
                            summary += "，首条弹幕在 %.3f 秒" % (result["first_event_ms"] / 1000)
                        if result.get("missing_avatars"):
                            summary += "，礼物记录缺少可用头像，榜单显示昵称首字"
                        self._summary = summary
                else:
                    result = render(video, danmaku, output, start_ms=start, duration_ms=duration,
                                    on_progress=report, cancel=self._cancel)
                self._result = (isinstance(result, dict) and result.get("ok") is True
                                and isinstance(result.get("out"), str)
                                and os.path.normcase(os.path.abspath(result["out"]))
                                == os.path.normcase(os.path.abspath(output)))
            except Exception as error:
                self._result = False
                self._failure = _error_text(error)

        self._thread = threading.Thread(target=work, name="danmaku-render", daemon=True)
        self._set_busy(True)
        try:
            self._thread.start()
        except Exception:
            self._thread = None
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self._set_busy(False)
            self.status.setText("未能启动渲染，请稍后重试。")
            return
        self._poll.start()

    def _on_progress(self, serial, current, total):
        if serial != self._serial or self._thread is None or self._cancel.is_set():
            return
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(99, max(0, current * 100 // total)))
            if not self._full_mode:
                self.status.setText("正在渲染视频弹幕。")

    def _on_status_text(self, serial, text):
        if serial != self._serial or self._thread is None or self._cancel.is_set():
            return
        self._stage = text
        self.status.setText(text)

    def _check_done(self):
        if self._thread is None or self._thread.is_alive():
            return
        self._thread.join()
        self._thread = None
        self._poll.stop()
        success = self._result is True
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if success else 0)
        self._set_busy(False)
        if success:
            if self._summary:
                self.status.setText("已完成（%s），成片保存至：\n%s" % (self._summary, self.output.text()))
            else:
                self.status.setText("已完成，成片保存至：\n" + self.output.text())
        elif self._cancel.is_set():
            if self._full_mode:
                stage = self._stage
                self.status.setText(
                    ("已取消（%s）" % stage if stage else "已取消")
                    + "，已完成的分片保留在缓存目录，再次开始会自动续载。")
            else:
                self.status.setText("渲染已结束，未确认生成成片。可调整选项后重试。")
        else:
            reason = self._failure or "请检查输入文件、输出位置与 FFmpeg 后重试。"
            self.status.setText("渲染未完成：" + reason)
        if self._close_when_done:
            super().reject()

    def _request_cancel(self):
        if self._thread is not None:
            self._cancel.set()
            self.btn_cancel.setEnabled(False)
            self.status.setText("正在取消，等待渲染结束后释放窗口。")

    def reject(self):
        if self._thread is not None:
            self._close_when_done = True
            self._request_cancel()
            return
        super().reject()

    def prepare_shutdown(self):
        """关闭宿主前先撤销，保留窗口直到工作线程实际结束。"""
        if self._thread is not None:
            self._request_cancel()
            return False
        return True

    def closeEvent(self, event):
        if self._thread is not None:
            self.reject()
            event.ignore()
            return
        super().closeEvent(event)

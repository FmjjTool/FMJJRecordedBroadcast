"""公众号文章解析页（PySide6）。

- 链接输入区：支持单个 / 批量（每行一个 mp.weixin.qq.com 链接，自动提取去重）
- 导出格式：HTML（自包含）/ PDF / Word / 图片文本(Markdown)，可多选
- 导出位置：默认位置（统一导出目录/公众号文章）与固定位置双选项（持久化），
  两者都按 公众号名/文章名 建两级文件夹，HTML/PDF/Word/MD 与图片统一存放在文章文件夹内
- 后台线程逐篇解析下载图片，进度按「第 N/M 篇 + 当前图片 K/L」显示；
  PDF 由 Qt 主线程渲染（QTextDocument → QPdfWriter）
- 取消按钮：打断当前文章（网络请求间检测），已完成的导出保留
"""
import os
import tempfile

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QPalette, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QPlainTextEdit, QProgressBar, QPushButton, QTextEdit, QVBoxLayout,
    QSizePolicy, QSplitter, QTabWidget, QWidget,
)

from toolbox.config_manager import load_convert_config, save_convert_config

from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.theme import current_palette

FORMATS = [
    ("html", "HTML"),
    ("pdf", "PDF"),
    ("docx", "Word"),
    ("md", "图片文本(MD)"),
]
FORMATS_DICT = {k: label for k, label in FORMATS}


class WechatArticlePage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self.running = False
        self._cancel = False
        self._download_batch = None
        self._pending_history = None
        self._pending_export = None
        self._history_closed = False
        self._icons: list = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("wechatSections")
        self.setStyleSheet("""
            QTabWidget#wechatSections::pane { border: 0; }
            QTabWidget#wechatSections > QTabBar::tab {
                background: transparent; border: 0;
                border-bottom: 2px solid transparent; padding: 6px 12px;
            }
            QTabWidget#wechatSections > QTabBar::tab:selected {
                color: palette(link); border-bottom-color: palette(highlight);
            }
        """)
        links = QWidget(self.tabs)
        link_layout = QVBoxLayout(links)
        link_layout.setContentsMargins(0, 12, 0, 0)
        link_layout.setSpacing(12)
        link_layout.addWidget(self._build_input_card())
        link_layout.addWidget(self._build_log_card(), 1)
        self.tabs.addTab(links, "链接导出")
        from gui_qt.pages.wechat_archive_panel import WechatArchivePanel
        self.library_panel = WechatArchivePanel(self)
        self.tabs.addTab(self.library_panel.accounts_page, "公众号资料")
        self.tabs.addTab(self.library_panel.articles_page, "文章归档")
        self.tabs.currentChanged.connect(self._tab_changed)
        article_area = QWidget(self)
        article_layout = QVBoxLayout(article_area)
        article_layout.setContentsMargins(0, 0, 0, 0)
        article_layout.setSpacing(12)
        article_layout.addWidget(self.tabs, 1)
        article_layout.addWidget(self._build_action_bar())
        article_area.setMinimumWidth(480)

        from gui_qt.wechat_capture_panel import WechatCapturePanel
        self.capture_panel = WechatCapturePanel(app, self)
        self.capture_panel.reading_state_changed.connect(self._history_capture_changed)
        self.capture_panel.session_ready.connect(self._resume_pending_history)
        self.capture_panel.reading_state_changed.connect(self._export_capture_changed)
        self.capture_panel.session_ready.connect(self._resume_pending_export)
        self.capture_panel.setMinimumWidth(360)
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setHandleWidth(8)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(article_area)
        self.splitter.addWidget(self.capture_panel)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([640, 400])
        layout.addWidget(self.splitter, 1)

        self._refresh_loc_label()

    # ===================== 布局片段 =====================
    @staticmethod
    def _caption(text: str) -> QLabel:
        label = QLabel(text)
        label.setProperty("role", "caption")
        return label

    @staticmethod
    def _icon_color(role: str = "button") -> str:
        pal = current_palette()
        if role == "primary":
            return pal.color(QPalette.ColorRole.HighlightedText).name()
        if role == "danger":
            return pal.color(QPalette.ColorRole.ButtonText).name()
        return pal.color(QPalette.ColorRole.ButtonText).name()

    def _icon_button(self, text: str, icon_name: str, variant: str = "secondary") -> QPushButton:
        btn = QPushButton(text)
        btn.setProperty("variant", variant)
        role = "primary" if variant == "primary" else "button"
        btn.setIcon(line_icon(icon_name, self._icon_color(role), 16))
        btn.setIconSize(QSize(16, 16))
        self._icons.append((btn, icon_name, role))
        return btn

    def on_theme_changed(self):
        for btn, name, role in self._icons:
            btn.setIcon(line_icon(name, self._icon_color(role), 16))
        self.capture_panel.on_theme_changed()

    def has_active_tasks(self):
        if self.running:
            return True
        try:
            return bool(self.capture_panel.has_active_tasks())
        except Exception:
            return True

    def shutdown(self):
        self._history_closed = True
        self._drop_pending_history()
        self._drop_pending_export()
        try:
            self.capture_panel.shutdown()
        except Exception:
            pass

    def on_unload(self):
        self._history_closed = True
        self._drop_pending_history()
        self._drop_pending_export()
        super().on_unload()

    def closeEvent(self, event):
        self._history_closed = True
        self._drop_pending_history()
        self._drop_pending_export()
        super().closeEvent(event)

    def event(self, event):
        if event.type() == QEvent.DeferredDelete:
            self._history_closed = True
            self._drop_pending_history()
            self._drop_pending_export()
        return super().event(event)

    def on_show(self):
        self._tab_changed(self.tabs.currentIndex())

    def _tab_changed(self, index):
        self.start_btn.setVisible(index == 0)
        if index > 0:
            self.library_panel.refresh(index)

    def _build_input_card(self) -> QFrame:
        card = QFrame(self)
        card.setProperty("variant", "card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("文章链接", card)
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self._caption("每行一个链接，可批量；自动去重"))
        v.addLayout(head)

        self.input_edit = QPlainTextEdit(card)
        self.input_edit.setPlaceholderText(
            "输入公众号文章链接，每行一个（支持单个和批量）：\n"
            "https://mp.weixin.qq.com/s/xxxxxxxx\n"
            "https://mp.weixin.qq.com/s?__biz=xxx&mid=xxx&idx=1&sn=xxx")
        self.input_edit.setMaximumHeight(110)
        self.input_edit.textChanged.connect(self.export_target_changed)
        v.addWidget(self.input_edit)

        fmt_row = QHBoxLayout()
        fmt_row.setSpacing(12)
        fmt_row.addWidget(self._caption("导出格式"))
        self.format_checks = {}
        for key, label in FORMATS:
            cb = QCheckBox(label, card)
            cb.setChecked(True)
            cb.toggled.connect(self.export_target_changed)
            self.format_checks[key] = cb
            fmt_row.addWidget(cb)
        fmt_row.addStretch(1)
        v.addLayout(fmt_row)

        loc_row = QHBoxLayout()
        loc_row.setSpacing(10)
        loc_row.addWidget(self._caption("导出到"))
        self.loc_combo = QComboBox(card)
        self.loc_combo.addItem("默认位置")
        self.loc_combo.addItem("固定位置")
        self.loc_combo.setFixedWidth(112)
        self.loc_combo.currentIndexChanged.connect(self._on_loc_changed)
        loc_row.addWidget(self.loc_combo)
        pick_btn = self._icon_button("", "folder")
        pick_btn.setFixedSize(30, 26)
        pick_btn.setToolTip("选择固定位置（文件夹）")
        pick_btn.clicked.connect(self._pick_custom_dir)
        loc_row.addWidget(pick_btn)
        self.loc_label = self._caption("")
        self.loc_label.setWordWrap(True)
        self.loc_label.setMinimumWidth(0)
        self.loc_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        loc_row.addWidget(self.loc_label, 1)
        v.addLayout(loc_row)
        return card

    def _build_log_card(self) -> QFrame:
        card = QFrame(self)
        card.setProperty("variant", "card")
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("日志", card)
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        v.addLayout(head)

        self.log_text = QTextEdit(card)
        self.log_text.setReadOnly(True)
        v.addWidget(self.log_text, 1)
        return card

    def _build_action_bar(self) -> QFrame:
        bar = QFrame(self)
        bar.setProperty("variant", "toolbar")
        v = QVBoxLayout(bar)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(8)
        progress_row = QHBoxLayout()
        progress_row.setSpacing(8)

        self.progress = QProgressBar(bar)
        self.progress.setRange(0, 100)
        self.progress.setMinimumWidth(100)
        self.progress.setMaximumWidth(220)
        progress_row.addWidget(self.progress, 1)
        self.status_label = self._caption("未开始")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        progress_row.addWidget(self.status_label, 1)
        v.addLayout(progress_row)
        h = QHBoxLayout()
        h.setSpacing(8)

        open_btn = self._icon_button("打开导出文件夹", "folder")
        open_btn.setToolTip("在资源管理器中打开当前导出位置")
        open_btn.clicked.connect(self._open_export_dir)
        h.addWidget(open_btn)
        self.details_btn = self._icon_button("查看任务详情", "list")
        self.details_btn.setToolTip("查看并复制正文、图片与文件导出的处理记录")
        self.details_btn.clicked.connect(self._show_job_details)
        h.addWidget(self.details_btn)
        h.addStretch(1)
        self.cancel_btn = self._icon_button("停止", "stop", "danger")
        self.cancel_btn.setToolTip("打断当前文章（请求间检测），已完成的导出保留")
        self.cancel_btn.clicked.connect(self._cancel_run)
        self.cancel_btn.setEnabled(False)
        h.addWidget(self.cancel_btn)
        self.start_btn = self._icon_button("解析并导出", "play", "primary")
        self.start_btn.setToolTip("解析全部链接并按勾选格式导出")
        self.start_btn.clicked.connect(self._start)
        h.addWidget(self.start_btn)
        v.addLayout(h)
        return bar

    # ===================== 导出位置（默认/固定 双选项） =====================

    def _cfg(self):
        return load_convert_config()

    def _on_loc_changed(self, index):
        cfg = self._cfg()
        cfg["wechat_use_custom_dir"] = index == 1
        save_convert_config(cfg)
        self._refresh_loc_label()

    def _pick_custom_dir(self):
        from PySide6.QtWidgets import QFileDialog
        cur = self._cfg().get("wechat_custom_dir", "") or os.path.expanduser("~")
        picked = QFileDialog.getExistingDirectory(self, "选择固定导出位置", cur)
        if not picked:
            return
        cfg = self._cfg()
        cfg["wechat_custom_dir"] = picked
        save_convert_config(cfg)
        self.loc_combo.setCurrentIndex(1)
        self._refresh_loc_label()
        self._log(f"固定导出位置: {picked}")

    def _current_out_dir(self):
        from toolbox import wechat_library
        return wechat_library.current_export_dir()

    def _refresh_loc_label(self):
        directory = self._current_out_dir()
        self.loc_label.setText("→ " + directory)
        self.loc_label.setToolTip(directory)
        self.export_target_changed()

    def _open_export_dir(self):
        d = self._current_out_dir()
        if os.path.isdir(d):
            os.startfile(d)
        else:
            self.app.toast("导出文件夹不存在", "warning")

    # ===================== 解析与导出 =====================

    def on_return_press(self):
        if not self.running and self.tabs.currentIndex() == 0:
            self._start()

    def _start(self):
        if self.running:
            return
        from toolbox import wechat_library
        urls = wechat_library.extract_urls(self.input_edit.toPlainText())
        if not urls:
            self.app.toast("未识别到公众号文章链接（需 mp.weixin.qq.com 链接）", "warning")
            return
        formats = [k for k, _ in FORMATS if self.format_checks[k].isChecked()]
        if not formats:
            self.app.toast("请至少勾选一种导出格式", "warning")
            return

        self.log_text.clear()
        self._log(f"开始解析 {len(urls)} 篇文章，导出格式: {'/'.join(FORMATS_DICT[f] for f in formats)}")
        out_dir = self._current_out_dir()
        text, formats = '\n'.join(urls), tuple(formats)
        self.request_article_export(
            lambda require_reading_session=False, **callbacks: wechat_library.export_links(
                text, formats, out_dir, require_reading_session=require_reading_session, **callbacks),
            source="links",
            download_title="公众号解析")

    def _cancel_run(self):
        if self._pending_export is not None:
            self._drop_pending_export("已取消等待文章导出；检测与视频下载继续")
            return
        if self._pending_history is not None:
            self._drop_pending_history("已取消等待历史同步；检测与视频下载继续")
            return
        self._cancel = True
        self.status_label.setText("正在停止（当前请求结束后保留已完成部分）")

    def _export_selection(self, source):
        if source == "links":
            target = self.input_edit.toPlainText()
        else:
            filters = tuple(sorted(self.library_panel._article_filters().items()))
            target = ((tuple(sorted(self.library_panel._checked)), filters)
                      if source == "selected" else filters)
        return target, tuple(self.selected_formats()), self.loc_label.text()

    def request_article_export(self, operation, *, source, download_title=""):
        """已有统一检测进行中时只暂存本次界面意图，不提前启动匿名导出。"""
        if self._history_closed:
            return
        if self.running:
            self.app.toast("已有任务进行中，请等待或停止后重试", "warning")
            return
        status = self.capture_panel.reading_status()
        if (status["shutting_down"] or status["cleanup_failed"]
                or status["recovery_required"]
                or (not status["busy"] and not status["cleanup_ok"])):
            self._set_status("检测还原尚未完成，请先完成还原后重试文章导出")
            return
        if status["proxy_enabled"] and status["busy"]:
            self._pending_export = {
                "operation": operation, "source": source, "download_title": download_title,
                "selection": self._export_selection(source),
                "round_number": status["round_number"], "finishing": False,
            }
            self.running = True
            self._cancel = False
            self.start_btn.setEnabled(False)
            self.cancel_btn.setEnabled(True)
            self.library_panel.set_busy(True)
            self.progress.setRange(0, 0)
            self._export_capture_changed(status)
            return
        require_reading = (status["proxy_enabled"] and status["state"] == "succeeded"
                           and status["session_ready"])
        self.run_library_job(
            lambda **callbacks: operation(require_reading_session=require_reading, **callbacks),
            download_title=download_title)

    def _drop_pending_export(self, message=None):
        if getattr(self, "_pending_export", None) is None:
            return
        self._pending_export = None
        self.running = False
        self._cancel = False
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.library_panel.set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        if message:
            self._set_status(message)

    def export_target_changed(self, *_args):
        pending = self._pending_export
        if (pending is not None
                and self._export_selection(pending["source"]) != pending["selection"]):
            self._drop_pending_export("导出内容或选项已变化，已取消等待；请重新选择导出操作")

    def _export_capture_changed(self, status):
        pending = self._pending_export
        if pending is None:
            return
        self.export_target_changed()
        if self._pending_export is None:
            return
        if (self._history_closed or status["shutting_down"]
                or status["round_number"] != pending["round_number"]
                or not status["proxy_enabled"]
                or status["cleanup_failed"] or status["recovery_required"]
                or status["state"] in ("error", "cancelled", "expired", "idle")):
            self._drop_pending_export("本轮检测未能完成，已取消等待文章导出；请查看检测状态后重试")
            return
        if not status["busy"]:
            if not status["cleanup_ok"] or not status["session_ready"]:
                self._drop_pending_export("本轮未取得阅读信息，已取消等待文章导出；请检查检测状态后重试")
            return
        if status["state"] == "restoring" or pending["finishing"]:
            self._set_status("正在结束本轮检测并还原，完成后导出本次选择；保留视频列表和下载任务")
            return
        if status["identified_requests"] < 1:
            self._set_status("等待本轮识别阅读请求后导出；请在电脑版微信重新打开目标公众号文章")
            return
        pending["finishing"] = True
        self._set_status("正在结束本轮检测并还原，完成后导出本次选择；保留视频列表和下载任务")
        if not self.capture_panel.finish_for_history(pending["round_number"]):
            self._drop_pending_export("本轮检测未能正常结束，已取消等待文章导出；请先检查还原状态")

    def _resume_pending_export(self):
        pending = self._pending_export
        if pending is None:
            return
        self.export_target_changed()
        if self._pending_export is None:
            return
        status = self.capture_panel.reading_status()
        if (self._history_closed or status["shutting_down"] or status["busy"]
                or status["round_number"] != pending["round_number"]
                or status["state"] != "succeeded" or not status["proxy_enabled"]
                or not status["session_ready"] or not status["cleanup_ok"]
                or status["cleanup_failed"] or status["recovery_required"]):
            return
        operation, title = pending["operation"], pending["download_title"]
        self._drop_pending_export()
        self.run_library_job(
            lambda **callbacks: operation(require_reading_session=True, **callbacks),
            download_title=title)

    def request_history_sync(self, biz, mode):
        """暂存用户本次选择，安全还原完成后再交给既有 L3 同步。"""
        if self._history_closed or self._pending_history is not None:
            return
        if self.running:
            self.app.toast("已有任务进行中，请等待或停止后重试", "warning")
            return
        status = self.capture_panel.reading_status()
        if (status["shutting_down"] or status["cleanup_failed"]
                or status["recovery_required"]
                or (not status["busy"] and not status["cleanup_ok"])):
            self.status_label.setText("检测还原尚未完成，请先完成还原后重试历史同步")
            return
        if status["proxy_enabled"] and status["busy"]:
            self._pending_history = {
                "biz": str(biz), "mode": mode,
                "round_number": status["round_number"], "finishing": False,
            }
            self.running = True
            self._cancel = False
            self.start_btn.setEnabled(False)
            self.cancel_btn.setEnabled(True)
            self.library_panel.set_busy(True)
            self.progress.setRange(0, 0)
            self._history_capture_changed(status)
            return
        self._run_history_sync(biz, mode)

    def _run_history_sync(self, biz, mode):
        from toolbox import wechat_library as library
        self.run_library_job(lambda **callbacks: library.sync_account(biz, mode=mode, **callbacks))

    def _drop_pending_history(self, message=None):
        if getattr(self, "_pending_history", None) is None:
            return
        self._pending_history = None
        self.running = False
        self._cancel = False
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.library_panel.set_busy(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        if message:
            self.status_label.setText(message)

    def history_target_changed(self, biz):
        pending = self._pending_history
        if pending is not None and str(biz) != pending["biz"]:
            self._drop_pending_history("所选公众号已变化，已取消等待；请重新选择同步操作")

    def _history_capture_changed(self, status):
        pending = self._pending_history
        if pending is None:
            return
        if (self._history_closed or status["shutting_down"]
                or status["round_number"] != pending["round_number"]
                or not status["proxy_enabled"]
                or status["cleanup_failed"] or status["recovery_required"]
                or status["state"] in ("error", "cancelled", "expired", "idle")):
            self._drop_pending_history("本轮检测未能完成，已取消等待历史同步；请查看检测状态后重试")
            return
        if not status["busy"]:
            if not status["cleanup_ok"] or not status["session_ready"]:
                self._drop_pending_history("本轮未取得阅读信息；请重新检测并在电脑版微信打开所选公众号文章")
            # 成功终态在 session_ready 信号中消费，避免状态先于就绪信号而丢失意图。
            return
        if status["state"] == "restoring" or pending["finishing"]:
            self.status_label.setText("正在结束本轮检测并还原，完成后读取历史；保留视频列表和下载任务")
            return
        if status["identified_requests"] < 1:
            self.status_label.setText("等待本轮识别阅读请求；请在电脑版微信重新打开所选公众号文章")
            return
        pending["finishing"] = True
        self.status_label.setText("正在结束本轮检测并还原，完成后读取历史；保留视频列表和下载任务")
        if not self.capture_panel.finish_for_history(pending["round_number"]):
            self._drop_pending_history("本轮检测未能正常结束，已取消等待历史同步；请先检查还原状态")

    def _resume_pending_history(self):
        pending = self._pending_history
        if pending is None:
            return
        status = self.capture_panel.reading_status()
        if (self._history_closed or status["shutting_down"] or status["busy"]
                or status["round_number"] != pending["round_number"]
                or status["state"] != "succeeded" or not status["proxy_enabled"]
                or not status["session_ready"] or not status["cleanup_ok"]
                or status["cleanup_failed"] or status["recovery_required"]):
            return
        selected = self.library_panel._account_record() or {}
        if str(selected.get("biz") or "") != pending["biz"]:
            self.history_target_changed(str(selected.get("biz") or ""))
            return
        biz, mode = pending["biz"], pending["mode"]
        self._drop_pending_history()
        self._run_history_sync(biz, mode)

    def selected_formats(self):
        return [key for key, _ in FORMATS if self.format_checks[key].isChecked()]

    def run_library_job(self, operation, download_title=""):
        """仅将 L3 的任务与进度桥接至界面，所有业务编排留在服务层。"""
        if self.running:
            self.app.toast("已有任务进行中，请等待或停止后重试", "warning")
            return
        self.running = True
        self._cancel = False
        self.start_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.library_panel.set_busy(True)
        self.progress.setRange(0, 0)
        self.status_label.setText("进行中")
        self.status_label.setToolTip("")
        if download_title:
            from gui_qt.download_float import get_float
            self._download_batch = get_float().add_batch(
                download_title, total=1, threads=1, cancel_cb=self._cancel_run)
            self._download_batch.handle_event("start", "文章导出")

        def worker():
            from toolbox import wechat_library
            try:
                return operation(
                    on_progress=lambda done, total, text: post_to_main(
                        self._job_progress, done, total, text),
                    on_log=lambda text: post_to_main(self._log, text),
                    is_cancelled=lambda: self._cancel)
            except Exception as exc:
                # 在 run_bg 将错误转成字符串前保留服务认可的安全提示。
                return {"_user_error": wechat_library.user_error(exc)}

        run_bg(worker, self._finish_library_job, owner=self)

    def _job_progress(self, done, total, text):
        if self._download_batch is not None and total:
            self._download_batch.handle_event("bytes", "文章导出", done, total)
        if total:
            self.progress.setRange(0, 100)
            self.progress.setValue(min(100, max(0, int(done / total * 100))))
        else:
            self.progress.setRange(0, 0)
        self.status_label.setText(str(text))
        self.status_label.setToolTip(str(text))

    def _finish_library_job(self, result, error):
        """主线程处理 Qt PDF；PDF 结果通过服务层登记。"""
        from toolbox import wechat_library
        result = result or {}
        pdf_failed = 0
        pdf_jobs = result.get("pdf_jobs") or []
        processed_pdf = 0
        if pdf_jobs and not self._cancel and not result.get("cancelled"):
            for index, job in enumerate(pdf_jobs, 1):
                if self._cancel:
                    break
                self.status_label.setText(f"生成 PDF {index}/{len(pdf_jobs)}")
                QApplication.processEvents()
                if self._cancel:
                    break
                try:
                    self._render_pdf_atomic(job["html"], job["path"])
                    self._save_pdf_result(job["id"], True)
                except Exception:
                    pdf_failed += 1
                    self._save_pdf_result(job["id"], False, "PDF 生成失败，请重试")
                    self._log("PDF 生成失败，请检查导出位置后重试")
                processed_pdf = index
        cancelled = self._cancel or bool(result.get("cancelled"))
        if cancelled:
            for job in pdf_jobs[processed_pdf:]:
                self._save_pdf_result(job["id"], False, "已取消，可重试")
        self.running = False
        self._cancel = False
        self.start_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.library_panel.set_busy(False)
        self.progress.setRange(0, 100)
        if error or result.get("_user_error"):
            tip = str(result.get("_user_error") or "任务失败，请检查输入与网络后重试")
            self._log(tip)
        elif cancelled:
            tip = f"已取消（成功 {result.get('ok', 0)} / 失败 {result.get('failed', 0)}）"
        else:
            if not result.get("stopped"):
                self.progress.setValue(100)
            tip = str(result.get("summary") or "已完成，结果已写入文章归档")
            if pdf_failed:
                tip += f" · PDF 失败 {pdf_failed} 篇"
        self.status_label.setText(tip)
        self.status_label.setToolTip(tip)
        if self._download_batch is not None:
            self._download_batch.handle_event("done", "文章导出", not error and not result.get("_user_error") and not cancelled and not result.get("stopped") and not pdf_failed and not result.get("failed"))
            self._download_batch.finish(tip)
            self._download_batch = None
        self.library_panel.refresh_all()

    @staticmethod
    def _render_pdf_atomic(html, path):
        """Qt 只写本次临时文件，校验通过后才替换已有导出。"""
        from gui_qt.pdf_render import render_pdf
        target = os.path.abspath(path)
        fd, temporary = tempfile.mkstemp(
            prefix=".wechat-pdf-", suffix=".pdf", dir=os.path.dirname(target))
        os.close(fd)
        try:
            render_pdf(html, temporary)
            with open(temporary, "rb") as stream:
                if stream.read(5) != b"%PDF-" or os.fstat(stream.fileno()).st_size <= 5:
                    raise OSError("PDF 渲染未生成有效文件")
            os.replace(temporary, target)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def _save_pdf_result(self, article_id, success, error=""):
        from toolbox import wechat_library
        try:
            wechat_library.finish_pdf(article_id, success, error)
        except Exception:
            self._log("PDF 状态保存失败，请刷新文章归档后重试")

    def _set_status(self, text):
        self.status_label.setText(text)
        self.status_label.setToolTip(text)

    def _show_job_details(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("公众号任务详情")
        layout = QVBoxLayout(dialog)
        details = QPlainTextEdit(dialog)
        details.setReadOnly(True)
        details.setPlainText(self.log_text.toPlainText() or self.status_label.text())
        details.moveCursor(QTextCursor.MoveOperation.End)
        layout.addWidget(details)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=dialog)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        dialog.resize(min(760, max(1, available.width() - 40)) if available else 760,
                      min(520, max(1, available.height() - 60)) if available else 520)
        self._job_details_view = details
        try:
            dialog.exec()
        finally:
            self._job_details_view = None
            dialog.deleteLater()

    def _log(self, msg):
        cursor = self.log_text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(str(msg) + "\n")
        self.log_text.setTextCursor(cursor)
        self.log_text.ensureCursorVisible()
        details = getattr(self, "_job_details_view", None)
        if details is not None:
            details.appendPlainText(str(msg))

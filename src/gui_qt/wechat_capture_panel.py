"""公众号页面内嵌的微信统一检测与视频下载区（纯 L2）。"""

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)


_WECHAT_DIAGNOSTIC_FIELDS = (
    "proxy_connections", "connect_requests", "wechat_connects",
    "upstream_tls", "client_tls", "http_requests",
    "observer_disabled", "valid_candidates",
)


def _wechat_detection_diagnostic_text(values, state=None):
    proxy = values["proxy_connections"]
    connects = values["connect_requests"]
    wechat = values["wechat_connects"]
    upstream_tls = values["upstream_tls"]
    client_tls = values["client_tls"]
    requests = values["http_requests"]
    observer_disabled = values["observer_disabled"]
    candidates = values["valid_candidates"]
    counts = (
        f"观察计数：本机连接 {proxy} · HTTPS 建连 {connects} · 公众号站点 {wechat} · "
        f"站点/微信握手 {upstream_tls}/{client_tls} · 文章请求 {requests} · "
        f"解析器停用 {observer_disabled} · 已识别请求 {candidates}"
    )
    if candidates:
        if state == "detecting":
            hint = "已识别阅读请求，视频捕获继续；结束检测后可用于历史读取。"
        elif state == "restoring":
            hint = "已识别阅读请求，正在完成系统设置还原。"
        else:
            hint = "已识别阅读请求，请查看本轮结果。"
    elif proxy == 0:
        hint = ("尚未观察到经过本机代理的连接；文章可能来自缓存，也可能微信未使用系统代理。"
                "请关闭文章后在电脑版微信重新打开。")
    elif wechat == 0:
        hint = "已观察到代理连接，但尚未观察到公众号站点连接；请在电脑版微信中重新打开目标文章。"
    elif upstream_tls == 0:
        hint = "公众号站点连接已到达，但站点安全握手尚未完成。"
    elif client_tls == 0:
        hint = "站点握手已完成，但微信客户端握手未完成，客户端可能未接受本次临时证书。"
    elif observer_disabled:
        hint = ("已收到公众号连接，但请求格式超出当前安全解析范围；请重开文章，"
                "并保留本页以便继续观察。")
    elif requests == 0:
        hint = "安全连接已建立，尚未观察到文章请求；请关闭文章后重新打开，避免读取缓存。"
    else:
        hint = "已观察到文章请求，但尚未识别到可用阅读信息；请关闭文章后重新打开并保持检测面板。"
    return counts + "\n" + hint


class WechatCapturePanel(QFrame):
    """公众号页右侧的统一检测与视频结果视图；系统操作交给既有 L3。"""

    session_ready = Signal()
    reading_state_changed = Signal(dict)

    def __init__(self, app=None, parent=None, *, detector=None, video_controller=None):
        super().__init__(parent)
        if detector is None:
            from toolbox.wechat_capture import get_controller
            detector = get_controller()
        self._detector = detector
        self._shutting_down = False
        self._start_pending = False
        self._stop_requested = False
        self._stop_failed = False
        self._watching_run = False
        self._success_emitted = False
        self._round_number = 0
        self._last_status = {
            "state": "idle", "busy": False, "cleanup_ok": True,
            "cleanup_failed": False, "recovery_required": False,
            "remaining_seconds": 0, "message": "尚未开始检测",
            "diagnostics": dict.fromkeys(_WECHAT_DIAGNOSTIC_FIELDS, 0),
            "proxy_enabled": False, "session_ready": False, "download_busy": False,
        }
        self.setObjectName("wechatUnifiedCapture")
        self.setProperty("variant", "card")
        self.setMinimumWidth(360)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        window_layout = QVBoxLayout(self)
        window_layout.setContentsMargins(12, 12, 12, 12)
        window_layout.setSpacing(12)
        self.content_scroll = QScrollArea(self)
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.NoFrame)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.content_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.content_scroll.setMaximumHeight(280)
        content = QWidget(self.content_scroll)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.content_scroll.setWidget(content)
        window_layout.addWidget(self.content_scroll)
        title = QLabel("微信统一检测", content)
        title.setProperty("role", "sectionTitle")
        layout.addWidget(title)
        self.proxy_check = QCheckBox("微信统一代理（公众号与视频号）")
        self.proxy_check.setChecked(False)
        self.proxy_check.toggled.connect(self._mode_changed)
        layout.addWidget(self.proxy_check)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.consent = QCheckBox("同意本次视频缓存监听")
        self.consent.toggled.connect(self._render_status)
        layout.addWidget(self.consent)
        self.instruction = QLabel()
        self.instruction.setWordWrap(True)
        self.instruction.setProperty("role", "caption")
        layout.addWidget(self.instruction)
        self._update_mode_copy()
        self.feedback = QLabel()
        self.feedback.setTextFormat(Qt.PlainText)
        self.feedback.setWordWrap(True)
        self.feedback.setMinimumHeight(self.feedback.fontMetrics().lineSpacing() * 2)
        layout.addWidget(self.feedback)
        self.diagnostics_label = QLabel()
        self.diagnostics_label.setTextFormat(Qt.PlainText)
        self.diagnostics_label.setWordWrap(True)
        self.diagnostics_label.setProperty("role", "caption")
        self.diagnostics_label.setVisible(False)
        layout.addWidget(self.diagnostics_label)
        self.progress = QProgressBar()
        self.progress.setRange(0, 120)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.countdown = QLabel()
        self.countdown.setProperty("role", "caption")
        self.countdown.setWordWrap(True)
        layout.addWidget(self.countdown)
        from gui_qt.pages.wechat_video_panel import WechatVideoPanel
        self.video_panel = WechatVideoPanel(
            app, self, controller=video_controller, embedded=True)
        window_layout.addWidget(self.video_panel, 1)
        self.primary = QPushButton("开始检测", self)
        self.primary.setProperty("variant", "primary")
        self.secondary = QPushButton("结束检测", self)
        self.secondary.setEnabled(False)
        self.primary.clicked.connect(self._start_or_restore)
        self.secondary.clicked.connect(self._finish_detection)
        button_row = QHBoxLayout()
        button_row.setSpacing(8)
        button_row.addStretch(1)
        button_row.addWidget(self.secondary)
        button_row.addWidget(self.primary)
        window_layout.addLayout(button_row)
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._poll)
        self._poll()
        self._timer.start()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange):
            panel = getattr(self, "video_panel", None)
            if panel is not None:
                panel.on_theme_changed()

    def _update_mode_copy(self):
        if self.proxy_check.isChecked():
            self.notice.setText(
                "同时检测公众号阅读与视频号信息，临时设置本机代理并信任短期证书。"
                "识别文章后仍可继续捕获视频；结束检测或达到时限后还原代理及证书。")
            self.consent.setText("同意本次监听及临时系统设置")
            self.instruction.setText(
                "开始后，在电脑版微信新打开目标公众号文章或播放视频号。"
                "每轮最长 120 秒；结束后可使用阅读信息，视频结果可直接在下方查看和下载。")
        else:
            self.notice.setText(
                "默认仅只读监听本机视频缓存，不修改系统代理或证书，不检测公众号阅读。")
            self.consent.setText("同意本次视频缓存监听")
            self.instruction.setText(
                "开始后，在电脑版微信打开并播放视频号。每轮最长 120 秒；"
                "视频结果可直接在下方查看和下载。")

    def _mode_changed(self, _checked=False):
        self.consent.setChecked(False)
        self._update_mode_copy()
        self._render_status()

    def _poll(self):
        was_busy = self._last_status["busy"]
        try:
            status = self._detector.status()
            state = str(status.get("state") or "idle")
            busy = bool(status.get("busy"))
            cleanup_failed = bool(status.get("cleanup_failed", False))
            recovery_required = bool(status.get("recovery_required", False))
            cleanup_ok = (bool(status.get("cleanup_ok", False))
                          and not cleanup_failed and not recovery_required)
            remaining = max(0, min(120, int(status.get("remaining_seconds") or 0)))
            message = str(status.get("message") or "")[:400]
            proxy_enabled = status.get("proxy_enabled", self.proxy_check.isChecked()) is True
            if self._stop_failed:
                if not busy and cleanup_ok:
                    self._stop_failed = False
                else:
                    state, cleanup_ok, cleanup_failed = "restoring", False, True
                    message = ("还原未能完成，请重试还原。" if proxy_enabled else
                               "视频缓存监听未能确认停止，请重试停止。")
            raw_diagnostics = status.get("diagnostics")
            diagnostics = dict.fromkeys(_WECHAT_DIAGNOSTIC_FIELDS, 0)
            if isinstance(raw_diagnostics, dict):
                for name in _WECHAT_DIAGNOSTIC_FIELDS:
                    value = raw_diagnostics.get(name)
                    if type(value) is int and 0 <= value <= 1_000_000:
                        diagnostics[name] = value
            if self._start_pending:
                if state == "idle" and not busy:
                    state, busy, message = "starting", True, "正在启动检测…"
                else:
                    self._start_pending = False
            self._last_status = {
                "state": state, "busy": busy, "cleanup_ok": cleanup_ok,
                "cleanup_failed": cleanup_failed,
                "recovery_required": recovery_required,
                "remaining_seconds": remaining, "message": message,
                "diagnostics": diagnostics,
                "proxy_enabled": proxy_enabled,
                "session_ready": proxy_enabled and status.get("session_ready") is True,
                "download_busy": status.get("download_busy") is True,
            }
        except Exception:
            self._start_pending = False
            proxy_enabled = self.proxy_check.isChecked()
            self._last_status = {
                "state": "error", "busy": False, "cleanup_ok": False,
                "cleanup_failed": True, "recovery_required": False, "remaining_seconds": 0,
                "message": ("暂时无法确认检测状态，请重试还原。" if proxy_enabled else
                            "暂时无法确认视频缓存监听状态，请重试停止。"),
                "diagnostics": dict.fromkeys(_WECHAT_DIAGNOSTIC_FIELDS, 0),
                "proxy_enabled": proxy_enabled, "session_ready": False,
                "download_busy": False,
            }
        status = self._last_status
        if status["busy"]:
            if not was_busy:
                self._round_number += 1
                self._success_emitted = False
            self._watching_run = True
        if (status["busy"] or status["recovery_required"]
                or status["cleanup_failed"] or not status["cleanup_ok"]):
            self.proxy_check.blockSignals(True)
            self.proxy_check.setChecked(status["proxy_enabled"])
            self.proxy_check.blockSignals(False)
            self._update_mode_copy()
        if not status["busy"]:
            self._stop_requested = False
            if was_busy:
                self.consent.setChecked(False)
        self._render_status()
        round_number = self._round_number
        self.reading_state_changed.emit(self.reading_status())
        if (status["state"] == "succeeded" and status["session_ready"] and not status["busy"]
                and status["cleanup_ok"] and self._watching_run
                and not self._success_emitted and not self._shutting_down
                and self._last_status is status and self._round_number == round_number):
            self._success_emitted = True
            self.session_ready.emit()

    def reading_status(self):
        """仅向宿主页提供时序状态，不暴露候选地址或阅读信息。"""
        status = self._last_status
        return {
            key: status[key] for key in (
                "state", "busy", "proxy_enabled", "cleanup_ok", "cleanup_failed",
                "recovery_required", "session_ready")
        } | {
            "identified_requests": status["diagnostics"]["valid_candidates"],
            "round_number": self._round_number, "shutting_down": self._shutting_down,
        }

    def finish_for_history(self, round_number):
        """显式历史同步只可正常结束同轮检测，沿用控制器还原与 EOF 门禁。"""
        status = self.reading_status()
        if (self._shutting_down or round_number != self._round_number
                or not status["proxy_enabled"] or not status["busy"]
                or status["cleanup_failed"] or status["recovery_required"]
                or status["identified_requests"] < 1):
            return False
        if status["state"] == "restoring" or self._stop_requested:
            return True
        return self._stop_detection(graceful=True)

    def _render_status(self, _checked=False):
        status = self._last_status
        busy = status["busy"]
        clean = status["cleanup_ok"]
        cleanup_failed = status["cleanup_failed"]
        recovery_required = status["recovery_required"] and not busy
        restoring = status["state"] == "restoring"
        proxy_enabled = status["proxy_enabled"]
        message = status["message"] or "尚未开始检测"
        if recovery_required:
            message = (("检测进程已失联，无法自动还原。请检查并还原 Windows 网络代理与当前用户证书，"
                        "完成后重新启动程序。\n本次证书名称以 FMJJ WeChat Capture 开头；"
                        "旧轮次可能以 FMJJ Reading Detection 或 FMJJ Video Capture 开头。")
                       if proxy_enabled else
                       "视频缓存监听已失联，无法确认停止。请检查后台监听状态；本次会话不能重新检测。")
        elif cleanup_failed or (not clean and not busy):
            message += ("\n系统设置尚未完全还原。请点击“重试还原”，完成前请保留本页。"
                        if proxy_enabled else
                        "\n视频缓存监听尚未确认停止。请点击“重试停止”，完成前请保留本页。")
        self.feedback.setText(message)
        show_diagnostics = (self._watching_run and status["state"] != "idle"
                            and proxy_enabled and not recovery_required)
        self.diagnostics_label.setVisible(show_diagnostics)
        if show_diagnostics:
            self.diagnostics_label.setText(
                _wechat_detection_diagnostic_text(status["diagnostics"], status["state"]))
        self.consent.setEnabled(not busy and clean and not recovery_required)
        self.proxy_check.setEnabled(not busy and clean and not recovery_required)
        self.primary.setToolTip("")
        self.secondary.setToolTip(
            "结束本轮统一检测，完成还原后使用已识别的阅读信息；保留视频列表和下载任务"
            if proxy_enabled else "结束本次视频缓存监听，保留已捕获列表和下载任务")
        if recovery_required:
            self.primary.setText("需手动还原" if proxy_enabled else "需检查监听")
            self.primary.setEnabled(False)
            self.secondary.setText("结束检测")
            self.secondary.setEnabled(False)
            self.progress.setRange(0, 120)
            self.progress.setValue(0)
            self.countdown.setText("新的自动检测已停用；请先完成系统设置还原" if proxy_enabled else
                                   "新的检测已停用；请先确认缓存监听停止")
        elif cleanup_failed or (not clean and not busy):
            self.primary.setText("重试还原" if proxy_enabled else "重试停止")
            self.primary.setEnabled(True)
            self.secondary.setText("等待还原" if proxy_enabled else "等待停止")
            self.secondary.setEnabled(False)
            self.progress.setRange(0, 120)
            self.progress.setValue(0)
            self.countdown.setText("完成还原后才能重新检测" if proxy_enabled else
                                   "确认监听停止后才能重新检测")
        elif busy:
            self.primary.setText(("正在还原" if proxy_enabled else "正在停止") if restoring else "检测中")
            self.primary.setEnabled(False)
            self.secondary.setText(("还原中" if proxy_enabled else "停止中") if restoring else "结束检测")
            self.secondary.setEnabled(not restoring and not self._stop_requested)
            if status["state"] == "detecting":
                self.progress.setRange(0, 120)
                self.progress.setValue(120 - status["remaining_seconds"])
                self.countdown.setText(f"最多还需等待 {status['remaining_seconds']} 秒")
            else:
                self.progress.setRange(0, 0)
                self.countdown.setText(("正在还原临时系统设置…" if proxy_enabled else
                                        "正在停止视频缓存监听…") if restoring else "正在准备检测…")
        else:
            self.primary.setText("开始检测" if status["state"] == "idle" else "重新检测")
            self.primary.setEnabled(self.consent.isChecked()
                                    and not status["download_busy"])
            self.primary.setToolTip("已有视频下载，请等待完成或取消下载后再开始"
                                    if status["download_busy"] else "")
            self.secondary.setText("结束检测")
            self.secondary.setEnabled(False)
            self.progress.setRange(0, 120)
            self.progress.setValue(120 if status["session_ready"] else 0)
            self.countdown.setText(
                "本次阅读信息仅在内存中短时可用" if status["session_ready"]
                else "勾选同意后开始检测")

    def _start_or_restore(self):
        if self._stop_failed:
            self._stop_detection()
            return
        self._poll()
        status = self._last_status
        if status["recovery_required"]:
            return
        if status["cleanup_failed"]:
            self._stop_detection()
            return
        if status["busy"]:
            return
        if not status["cleanup_ok"]:
            self._stop_detection()
            return
        if self._shutting_down or status["download_busy"] or not self.consent.isChecked():
            return
        self._start_pending = True
        proxy_enabled = self.proxy_check.isChecked()
        self.consent.setChecked(False)
        self.primary.setEnabled(False)
        try:
            self._detector.start(consent=True, proxy_enabled=proxy_enabled)
        except Exception:
            self._start_pending = False
            self._stop_detection()
        self._poll()

    def _finish_detection(self):
        self._stop_detection(graceful=True)

    def _stop_detection(self, *, graceful=False):
        self._start_pending = False
        self._stop_requested = True
        self.secondary.setEnabled(False)
        try:
            if graceful:
                self._detector.finish()
            else:
                self._detector.stop()
            self._stop_failed = False
        except Exception:
            # 不展示异常原文，也不把异常当作已完成还原。
            self._stop_failed = True
            proxy_enabled = self.proxy_check.isChecked()
            self._last_status = {
                "state": "error", "busy": False, "cleanup_ok": False,
                "cleanup_failed": True, "recovery_required": False, "remaining_seconds": 0,
                "message": ("还原未能完成，请重试还原。" if proxy_enabled else
                            "视频缓存监听未能确认停止，请重试停止。"),
                "diagnostics": dict.fromkeys(_WECHAT_DIAGNOSTIC_FIELDS, 0),
                "proxy_enabled": proxy_enabled, "session_ready": False,
                "download_busy": False,
            }
            self._render_status()
            self.reading_state_changed.emit(self.reading_status())
            return False
        self._poll()
        return True

    def on_theme_changed(self):
        self.video_panel.on_theme_changed()

    def pause_updates(self):
        """只暂停视图刷新，检测和下载由控制器继续持有。"""
        self._timer.stop()
        self.video_panel.pause_updates()

    def resume_updates(self):
        if self._shutting_down:
            return
        self._poll()
        self.video_panel._refresh()
        self._timer.start()
        self.video_panel._timer.start()

    def has_active_tasks(self):
        try:
            status = self._detector.status()
            if not isinstance(status, dict):
                return True
            if (status.get("busy") or status.get("download_busy")
                    or status.get("cleanup_failed") or status.get("recovery_required")
                    or status.get("cleanup_ok") is not True):
                return True
            return self.video_panel.has_active_tasks()
        except Exception:
            return True

    def shutdown(self):
        """仅供整个页面/应用结束时使用；切页与销毁视图不触发。"""
        self._shutting_down = True
        self.reading_state_changed.emit(self.reading_status())
        self.pause_updates()
        self.setEnabled(False)
        try:
            self._detector.stop()
        except Exception:
            self._stop_failed = True
        try:
            self.video_panel.controller.cancel_download()
        except Exception:
            self.feedback.setText("暂时无法确认下载停止，请检查下载状态")

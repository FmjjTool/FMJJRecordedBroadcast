"""网络代理页：内置 mihomo 内核 + 用户自备提供商，只让本程序请求走代理。

- 内核与端口由本页管理，停止/退出后不留进程（Job Object 兜底）
- 提供商由用户自己提供：本地 YAML 或订阅链接，程序不内置节点
- 生效范围仅本程序（进程环境变量），不改 Windows 系统代理、不启用 TUN
"""

from __future__ import annotations

from PySide6.QtCore import QSize, QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from gui_qt import theme
from gui_qt.common import run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.row_widgets import ToggleSwitch
from gui_qt.toolbox_common import ElidedLabel, ToolSectionCard
from toolbox.proxy import core as proxy_core
from toolbox.proxy import environ, provider, settings
from toolbox.proxy.configuration import ConfigurationError, commit_receipt
from toolbox.proxy.core import ProxyError, port_free


class ProxyPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._busy = False
        self._settings_error = ""
        self._configuration_blocked = ""
        self._apply_pending = ""
        self._loading_nodes = False
        self._icons: list[tuple[object, str, str]] = []
        self._build_ui()
        self._refresh_all()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(5000)

    # ==================== 界面 ====================

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        root.addWidget(scroll)
        body = QWidget()
        body.setObjectName("proxyBody")
        scroll.setWidget(body)
        v = QVBoxLayout(body)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        v.addWidget(self._build_core_card())
        v.addWidget(self._build_provider_card())
        v.addWidget(self._build_node_card())
        v.addWidget(self._build_program_card())
        v.addWidget(self._build_log_card())
        v.addStretch(1)

    def _card(self, title: str, description: str, icon: str) -> ToolSectionCard:
        card = ToolSectionCard(title, description, icon=icon)
        self._register_icon(card, icon, "title")
        return card

    def _build_core_card(self) -> ToolSectionCard:
        card = self._card(
            "代理内核",
            "程序自带 mihomo 内核的运行控制：内核只监听本机回环端口，"
            "停止后进程立即结束。",
            "chip")
        layout = card.content_layout

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.core_state = QLabel("未启动")
        self.core_state.setProperty("role", "subtitle")
        status_row.addWidget(self.core_state)
        status_row.addStretch(1)
        self.start_btn = QPushButton("启动内核")
        self.start_btn.setProperty("variant", "primary")
        self.start_btn.clicked.connect(lambda: self._start_core())
        status_row.addWidget(self.start_btn)
        self.stop_btn = QPushButton("停止内核")
        self.stop_btn.setProperty("variant", "secondary")
        self.stop_btn.clicked.connect(self._stop_core)
        status_row.addWidget(self.stop_btn)
        layout.addLayout(status_row)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self.core_path = ElidedLabel("", role="caption")
        path_row.addWidget(self.core_path, 1)
        pick_btn = QPushButton("选择内核")
        pick_btn.setToolTip("仅验证全局设置安装的固定版本，不执行其它自定义位置的内核")
        pick_btn.clicked.connect(self._pick_core)
        path_row.addWidget(pick_btn)
        refresh_btn = QPushButton("重新检测")
        refresh_btn.clicked.connect(self._refresh_all)
        path_row.addWidget(refresh_btn)
        layout.addLayout(path_row)

        port_row = QHBoxLayout()
        port_row.setSpacing(8)
        port_row.addWidget(QLabel("混合端口"))
        self.mixed_spin = QSpinBox()
        self.mixed_spin.setRange(1024, 65535)
        self.mixed_spin.setKeyboardTracking(False)
        self.mixed_spin.setFixedWidth(96)
        port_row.addWidget(self.mixed_spin)
        port_row.addSpacing(4)
        port_row.addWidget(QLabel("控制端口"))
        self.api_spin = QSpinBox()
        self.api_spin.setRange(1024, 65535)
        self.api_spin.setKeyboardTracking(False)
        self.api_spin.setFixedWidth(96)
        port_row.addWidget(self.api_spin)
        self.port_save_btn = QPushButton("保存端口")
        self.port_save_btn.clicked.connect(self._save_ports)
        port_row.addWidget(self.port_save_btn)
        port_row.addStretch(1)
        layout.addLayout(port_row)
        return card

    def _build_provider_card(self) -> ToolSectionCard:
        card = self._card(
            "提供商",
            "提供商由你自己提供：本地 YAML（Clash / Mihomo 配置）或订阅链接。"
            "程序不内置任何节点，也不会代替你申请服务。",
            "cloud")
        layout = card.content_layout

        file_row = QHBoxLayout()
        file_row.setSpacing(8)
        self.provider_path = ElidedLabel("未导入本地配置", role="caption")
        file_row.addWidget(self.provider_path, 1)
        self.import_btn = QPushButton("导入 YAML")
        self.import_btn.clicked.connect(self._import_yaml)
        file_row.addWidget(self.import_btn)
        layout.addLayout(file_row)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.sub_entry = QLineEdit()
        self.sub_entry.setEchoMode(QLineEdit.Password)
        self.sub_entry.setPlaceholderText("订阅链接（https://…），留空表示使用本地配置")
        url_row.addWidget(self.sub_entry, 1)
        self.sub_btn = QPushButton("导入订阅")
        self.sub_btn.clicked.connect(self._apply_subscription)
        url_row.addWidget(self.sub_btn)
        layout.addLayout(url_row)

        self.provider_state = QLabel("")
        self.provider_state.setProperty("role", "caption")
        self.provider_state.setWordWrap(True)
        layout.addWidget(self.provider_state)
        return card

    def _build_node_card(self) -> ToolSectionCard:
        card = self._card("节点与模式", "从内核读取提供商里的节点；测速与切换只影响本程序。",
                          "globe")
        layout = card.content_layout

        node_row = QHBoxLayout()
        node_row.setSpacing(8)
        self.node_combo = QComboBox()
        self.node_combo.setMinimumWidth(240)
        self.node_combo.setMinimumContentsLength(16)
        self.node_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.node_combo.currentIndexChanged.connect(self._select_node)
        node_row.addWidget(self.node_combo, 1)
        self.delay_btn = QPushButton("测延迟")
        self.delay_btn.clicked.connect(self._test_delay)
        node_row.addWidget(self.delay_btn)
        self.fast_btn = QPushButton("自动选最快")
        self.fast_btn.clicked.connect(self._auto_fastest)
        node_row.addWidget(self.fast_btn)
        layout.addLayout(node_row)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        mode_row.addWidget(QLabel("代理模式"))
        self.mode_combo = QComboBox()
        for key in settings.MODES:
            self.mode_combo.addItem(settings.MODE_LABELS[key], key)
        self.mode_combo.setMinimumWidth(140)
        self.mode_combo.currentIndexChanged.connect(self._change_mode)
        mode_row.addWidget(self.mode_combo)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)

        self.node_state = QLabel("")
        self.node_state.setProperty("role", "caption")
        layout.addWidget(self.node_state)
        return card

    def _build_program_card(self) -> ToolSectionCard:
        card = self._card(
            "程序代理",
            "打开后本程序的网络请求（接口、下载、Git 等）经内核发送；"
            "只影响本程序，不改 Windows 系统代理，退出程序自动恢复。",
            "antenna")
        layout = card.content_layout

        switch_row = QHBoxLayout()
        switch_row.setSpacing(6)
        self.proxy_switch = ToggleSwitch()
        self.proxy_switch.clicked.connect(self._toggle_proxy)
        switch_row.addWidget(self.proxy_switch)
        switch_row.addWidget(QLabel("让本程序请求走代理"))
        switch_row.addStretch(1)
        check_btn = QPushButton("检测出口")
        check_btn.setToolTip("经代理访问外网并显示出口地址")
        check_btn.clicked.connect(self._check_exit)
        switch_row.addWidget(check_btn)
        layout.addLayout(switch_row)

        self.proxy_state = QLabel(environ.describe())
        self.proxy_state.setProperty("role", "caption")
        layout.addWidget(self.proxy_state)
        return card

    def _build_log_card(self) -> ToolSectionCard:
        card = self._card("运行日志", "内核原始输出可能含订阅与节点信息，操作结果请查看本页状态。", "document")
        layout = card.content_layout
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(132)
        self.log_view.setPlaceholderText("不记录内核原始输出")
        self.log_view.setStyleSheet("font-family: Consolas, 'Cascadia Mono', monospace;"
                                    "font-size: 11px;")
        layout.addWidget(self.log_view)
        row = QHBoxLayout()
        row.addStretch(1)
        reload_btn = QPushButton("刷新日志")
        reload_btn.clicked.connect(self._refresh_log)
        row.addWidget(reload_btn)
        layout.addLayout(row)
        return card

    # ==================== 图标 / 主题 ====================

    def _register_icon(self, widget, name: str, role: str):
        self._icons.append((widget, name, role))
        self._apply_icon(widget, name, role)

    def _apply_icon(self, widget, name: str, role: str):
        color = self._icon_color(role)
        if isinstance(widget, ToolSectionCard):
            widget.set_icon(name, color)
            return
        widget.setIcon(line_icon(name, color, 16))
        widget.setIconSize(QSize(16, 16))

    @staticmethod
    def _icon_color(role: str) -> str:
        pal = theme.current_palette()
        if role == "primary":
            return pal.color(QPalette.HighlightedText).name()
        if role == "danger":
            return pal.color(QPalette.BrightText).name()
        if role == "title":
            return pal.color(QPalette.Link).name()
        return pal.color(QPalette.ButtonText).name()

    def on_theme_changed(self):
        for widget, name, role in self._icons:
            self._apply_icon(widget, name, role)

    # ==================== 状态刷新 ====================

    def on_show(self):
        self._refresh_all()

    def _hint(self, label: QLabel, text: str, tone: str = "muted"):
        role = {"danger": QPalette.BrightText,
                "success": QPalette.LinkVisited,
                "muted": QPalette.PlaceholderText}.get(tone, QPalette.PlaceholderText)
        label.setText(text)
        label.setForegroundRole(role)

    def _refresh_all(self):
        self._settings_error = self._configuration_blocked or self._apply_pending
        try:
            cfg = settings.load()
        except settings.storage.StorageError:
            self._settings_error = "代理设置无法读取，已暂停后续操作，请核对配置后刷新"
            cfg = settings.defaults()  # Display only; never persist over an unreadable store.
        self.mixed_spin.setValue(int(cfg["mixed_port"]))
        self.api_spin.setValue(int(cfg["api_port"]))
        index = self.mode_combo.findData(cfg["mode"])
        if index >= 0 and index != self.mode_combo.currentIndex():
            self.mode_combo.blockSignals(True)
            self.mode_combo.setCurrentIndex(index)
            self.mode_combo.blockSignals(False)
        self.sub_entry.setPlaceholderText(
            "订阅链接（https://…），留空表示使用本地配置"
            if cfg.get("provider_kind") != "url"
            else "当前使用订阅链接；清空并导入 YAML 可切回本地配置")
        status = self._refresh_status()
        self._refresh_provider()
        self._refresh_log()
        if status["running"] and not status.get("cleanup_incomplete"):
            self._load_nodes()
        else:
            self._loading_nodes = True
            self.node_combo.clear()
            self._loading_nodes = False
            self._hint(self.node_state, "内核未启动，暂无节点")

    def _refresh_status(self):
        try:
            status = proxy_core.status()
        except Exception:
            self._apply_pending = "代理运行状态未确认，已暂停后续操作，请先停止本程序代理"
            self._settings_error = self._configuration_blocked or self._apply_pending
            status = {"running": False, "pid": 0, "version": "", "core_path": "",
                      "cleanup_incomplete": True}
        try:
            route_enabled = environ.is_enabled()
        except Exception:
            route_enabled = None
            self._apply_pending = "程序代理环境状态未确认，已暂停后续操作，请先停止本程序代理"
            self._settings_error = self._configuration_blocked or self._apply_pending
            status = {**status, "cleanup_incomplete": True}
        running = bool(status["running"])
        cleanup_incomplete = bool(status.get("cleanup_incomplete"))
        self.core_state.setText(
            "代理进程树回收状态未确认，已阻止再次启动" if cleanup_incomplete else
            f"运行中 · {status['version'] or '版本未知'} · PID {status['pid']}"
            if running else "未启动")
        self.core_state.setForegroundRole(
            QPalette.BrightText if cleanup_incomplete else
            QPalette.LinkVisited if running else QPalette.PlaceholderText)
        self.core_path.setText(status["core_path"] or "未找到内核文件")
        self.start_btn.setEnabled(not running and not cleanup_incomplete and not self._busy
                                  and not self._settings_error)
        self.stop_btn.setEnabled((running or cleanup_incomplete or bool(self._apply_pending))
                                 and not self._busy)
        self.port_save_btn.setEnabled(not running and not self._busy and not self._settings_error)
        if route_enabled is None:
            self._hint(self.proxy_state, self._apply_pending, "danger")
        elif route_enabled and not running:
            self._hint(self.proxy_state, "代理开关已打开，但内核没有运行，请重新启动内核",
                       "danger")
        else:
            self._hint(self.proxy_state, environ.describe(),
                       "success" if route_enabled else "muted")
        if route_enabled is not None:
            self.proxy_switch.set_state(route_enabled)
        self.proxy_switch.setEnabled(not cleanup_incomplete and not self._busy and not self._settings_error)
        can_change = not cleanup_incomplete and not self._busy and not self._settings_error
        self.import_btn.setEnabled(can_change)
        self.sub_btn.setEnabled(can_change)
        self.sub_entry.setEnabled(can_change)
        self.delay_btn.setEnabled(running and can_change)
        self.fast_btn.setEnabled(running and can_change)
        self.node_combo.setEnabled(running and can_change)
        self.mode_combo.setEnabled(running and can_change)
        self._refresh_ports_enabled(running=running or cleanup_incomplete)
        return {**status, "route_state": "unknown" if route_enabled is None else
                "enabled" if route_enabled else "disabled"}

    def _refresh_ports_enabled(self, running=None):
        if running is None:
            try:
                running = proxy_core.is_running()
            except Exception:
                running = True
                self._apply_pending = "代理运行状态未确认，请先停止本程序代理"
                self._settings_error = self._configuration_blocked or self._apply_pending
        self.mixed_spin.setEnabled(not running and not self._busy and not self._settings_error)
        self.api_spin.setEnabled(not running and not self._busy and not self._settings_error)

    def _refresh_provider(self):
        info = provider.summary()
        if self._settings_error:
            self.provider_path.setText("代理设置不可用")
        elif info["kind"] == "url":
            self.provider_path.setText("当前使用订阅链接")
        else:
            self.provider_path.setText(info.get("path") or "未导入本地配置")
        self._hint(self.provider_state, info["text"],
                   "success" if info["ready"] else
                   "danger" if self._settings_error or info.get("path") else "muted")

    def _refresh_log(self):
        # Historical core logs may contain subscription/node secrets. Do not
        # read, migrate, rewrite or display them; new core output is discarded.
        self.log_view.setPlainText("为保护订阅与节点信息，不记录或显示内核原始输出；操作结果见本页状态。")
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _tick(self):
        """定时只做本地状态核对，不轮询内核接口。"""
        try:
            running = proxy_core.is_running()
        except Exception:
            self._refresh_status()
            return
        if self.start_btn.isEnabled() == running:
            self._refresh_status()

    def _load_nodes(self):
        def work():
            return proxy_core.group_info()

        def done(result, err):
            self._loading_nodes = True
            try:
                self.node_combo.clear()
                if err or not result:
                    self._hint(self.node_state, f"读取节点失败：{err or '内核未响应'}", "danger")
                    return
                nodes = result.get("all") or []
                self.node_combo.addItems(nodes)
                now = result.get("now") or ""
                if now in nodes:
                    self.node_combo.setCurrentIndex(nodes.index(now))
                group = result.get("name") or ""
                self._hint(self.node_state,
                           f"共 {len(nodes)} 个节点 · 当前：{now or '未选择'}"
                           + (f" · 策略组 {group}" if group else ""))
            finally:
                self._loading_nodes = False

        run_bg(work, done)

    # ==================== 动作 ====================

    def _set_busy(self, busy: bool):
        self._busy = busy
        self._refresh_status()

    def _start_core(self, then=None):
        if self._busy or self._settings_error:
            return
        self._set_busy(True)
        self._hint(self.core_state, "正在启动内核…", "muted")

        def work():
            return proxy_core.start()

        def done(result, err):
            self._set_busy(False)
            if err:
                self._hint(self.core_state, f"启动失败：{err}", "danger")
                self.app.toast(f"代理内核启动失败：{err}", "error")
                self._refresh_log()
                return
            status = self._refresh_status()
            self._refresh_log()
            if not status["running"] or status.get("cleanup_incomplete"):
                self.app.toast("代理内核启动状态待核对，请先停止本程序代理", "warning")
                return
            self.app.toast("代理内核已启动", "success")
            if then:
                then()

        run_bg(work, done)

    def _stop_core(self):
        if self._busy:
            return
        self._set_busy(True)

        def work():
            return proxy_core.stop()

        def done(_result, err):
            self._set_busy(False)
            if err:
                self.app.toast("停止内核失败：进程回收状态尚未确认，请先核对代理状态", "error")
            else:
                # A confirmed stop resolves an uncertain controller response,
                # but cannot resolve an uncertain disk commit or cleanup.
                confirmed = False
                try:
                    status = proxy_core.status()
                    if (status.get("running") is False
                            and status.get("cleanup_incomplete") is False):
                        self._apply_pending = ""
                        confirmed = True
                except Exception:
                    pass
                if confirmed:
                    self.app.toast("代理内核已停止", "info")
                else:
                    self.app.toast("代理内核停止状态待核对，请勿重复启动", "warning")
            self._refresh_all()

        run_bg(work, done)

    def _pick_core(self):
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择 mihomo 内核", "", "可执行文件 (*.exe)")
        if not path:
            return
        try:
            proxy_core._require_core(path)
        except ProxyError as exc:
            self.app.toast(str(exc), "error")
            return
        self._refresh_all()
        self.app.toast("已校验受控目录内的固定版本内核", "success")

    @staticmethod
    def _configuration_failure(exc):
        # Interpret the owner's receipt; never render an underlying exception,
        # source path, subscription URL or settings dictionary.
        if isinstance(exc, ConfigurationError):
            return {"commit_state": exc.commit_state,
                    "committed_revision": exc.committed_revision,
                    "apply_state": "not_requested",
                    "cleanup_state": "blocked_unknown" if exc.cleanup_incomplete else "known_complete"}
        if isinstance(exc, provider.ProviderError):
            return {"commit_state": "not_committed", "apply_state": "not_requested",
                    "cleanup_state": "blocked_unknown" if getattr(exc, "cleanup_incomplete", False) else "known_complete"}
        return {"commit_state": "unknown", "apply_state": "unknown",
                "cleanup_state": "blocked_unknown"}

    @staticmethod
    def _change_configuration(save, apply):
        """One save, then one request bound to its returned revision."""
        try:
            result = save()
        except Exception as exc:
            return ProxyPage._configuration_failure(exc)
        if (type(result) is not dict or result.get("commit_state") != "committed"
                or type(result.get("committed_revision")) is not str
                or len(result["committed_revision"]) != 32
                or any(c not in "0123456789abcdef" for c in result["committed_revision"])
                or result.get("cleanup_state") != "known_complete"):
            return ProxyPage._configuration_failure(None)
        result = dict(result)
        revision = result["committed_revision"]
        try:
            if not proxy_core.is_running():
                return result
            applied = apply(revision)
        except Exception:
            # A lost controller response is not a failed disk save. Do not
            # replay either operation. Only consume a status for this revision.
            applied = None
            try:
                status = proxy_core.status().get("configuration_apply")
                if type(status) is dict and status.get("committed_revision") == revision:
                    applied = status
            except Exception:
                pass
        if (type(applied) is not dict or applied.get("committed_revision") != revision
                or applied.get("apply_state") not in {"applied", "partial", "failed_before_send", "unknown"}
                or applied.get("cleanup_state") not in {"known_complete", "blocked_unknown"}
                or applied.get("apply_state") == "applied" and applied.get("applied_revision") != revision):
            result.update(apply_state="unknown", applied_revision=None)
            return result
        for key in ("apply_state", "applied_revision", "cleanup_state", "acceptance"):
            if key in applied:
                result[key] = applied[key]
        return result

    @staticmethod
    def _configuration_feedback(result, subject):
        if type(result) is not dict:
            result = {}
        state = result.get("commit_state")
        cleanup = result.get("cleanup_state")
        if state == "committed":
            if cleanup != "known_complete":
                return f"{subject}已保存，收尾状态待核对，已暂停后续操作", "warning"
            applied = result.get("apply_state")
            if applied == "applied":
                return f"{subject}已保存，当前内核已接收配置", "success"
            if applied == "partial":
                if result.get("acceptance") == "controller_mode_patch":
                    return f"{subject}已保存，当前内核已接收模式变更", "success"
                return f"{subject}已保存，当前内核已接收配置；端口将在下次启动时生效", "warning"
            if applied == "not_requested":
                return f"{subject}已保存，下次启动内核时验证并加载", "success"
            if applied == "failed_before_send":
                return f"{subject}已保存，本次尚未发送到内核，请先核对代理状态", "warning"
            return f"{subject}已保存，当前内核是否接收待核对，请勿重复提交", "warning"
        if state == "conflict" and cleanup == "known_complete":
            return f"{subject}未保存，配置已由另一操作更新，请刷新后重试", "warning"
        if state == "not_committed" and cleanup == "known_complete":
            return f"{subject}未保存，内容校验或保存未完成，请检查后重试", "error"
        return f"{subject}保存结果待核对，已暂停后续操作，请勿重复提交", "warning"

    def _finish_configuration_change(self, result, err, *, subject):
        if err:
            result = self._configuration_failure(err)
        message, tone = self._configuration_feedback(result, subject)
        if (type(result) is not dict or result.get("commit_state") == "unknown"
                or result.get("cleanup_state") != "known_complete"):
            self._configuration_blocked = message
            self._settings_error = message
        elif result.get("apply_state") == "unknown":
            self._apply_pending = message
            self._settings_error = message
        self._set_busy(False)
        return result, message, tone

    def _provider_change_done(self, result, err, *, subject):
        result, message, tone = self._finish_configuration_change(result, err, subject=subject)
        confirmed = type(result) is dict and result.get("commit_state") == "committed"
        if confirmed and not self._settings_error:
            self._refresh_provider()
            if result.get("apply_state") in {"not_requested", "applied", "partial"}:
                self.sub_entry.clear()
        self._hint(self.provider_state, message, "danger" if tone == "error" else tone)
        if confirmed and result.get("apply_state") in {"applied", "partial"} and not self._settings_error:
            QTimer.singleShot(1200, self._load_nodes)

    def _save_ports(self):
        if self._busy or self._settings_error:
            return
        mixed = int(self.mixed_spin.value())
        api = int(self.api_spin.value())
        if mixed == api:
            self.app.toast("混合端口与控制端口不能相同", "warning")
            return
        if not port_free(mixed) or not port_free(api):
            self.app.toast("端口已被占用，请换一组", "warning")
            return
        try:
            settings.update(mixed_port=mixed, api_port=api)
        except Exception as exc:
            _result, message, tone = self._finish_configuration_change(None, exc, subject="端口")
            self.app.toast(message, tone)
            return
        self._refresh_all()
        self.app.toast("端口已保存，下次启动内核时生效", "success")

    def _import_yaml(self):
        if self._busy or self._settings_error:
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择提供商配置", "", "配置文件 (*.yaml *.yml *.txt)")
        if not path:
            return
        self._set_busy(True)

        def work():
            return self._change_configuration(
                lambda: provider.import_local(path),
                lambda revision: proxy_core.reload(expected_revision=revision))

        def done(result, err):
            self._provider_change_done(result, err, subject="提供商")

        run_bg(work, done)

    def _apply_subscription(self):
        if self._busy or self._settings_error:
            return
        url = self.sub_entry.text().strip()
        if not url:
            self.app.toast("请先填写订阅链接", "warning")
            return
        self._set_busy(True)

        def work():
            return self._change_configuration(
                lambda: provider.set_subscription(url),
                lambda revision: proxy_core.reload(expected_revision=revision))

        def done(result, err):
            self._provider_change_done(result, err, subject="订阅")

        run_bg(work, done)

    def _select_node(self, index: int):
        if self._loading_nodes or index < 0 or self._busy or self._settings_error:
            return
        name = self.node_combo.itemText(index)
        if not name:
            return

        def work():
            proxy_core.select(name)
            return name

        def done(result, err):
            if err:
                self._hint(self.node_state, f"切换节点失败：{err}", "danger")
                return
            self._hint(self.node_state, f"已切换到：{result}", "success")

        run_bg(work, done)

    def _test_delay(self):
        if self._busy or self._settings_error or not proxy_core.is_running():
            return
        self._set_busy(True)
        self._hint(self.node_state, "正在测速…", "muted")

        def work():
            return proxy_core.delay_all()

        def done(result, err):
            self._set_busy(False)
            if err:
                self._hint(self.node_state, f"测速失败：{err}", "danger")
                return
            data = result or {}
            if not data:
                self._hint(self.node_state, "测速没有返回可用节点", "warning")
                return
            current = self.node_combo.currentText()
            fastest = min(data, key=lambda name: data[name] or 10 ** 6)
            parts = [f"已测 {len(data)} 个节点"]
            if current in data:
                parts.append(f"当前 {data[current]} ms")
            parts.append(f"最快 {fastest}（{data[fastest]} ms）")
            self._hint(self.node_state, " · ".join(parts), "success")

        run_bg(work, done)

    def _auto_fastest(self):
        if self._busy or self._settings_error or not proxy_core.is_running():
            return
        self._set_busy(True)
        self._hint(self.node_state, "正在测速并切换…", "muted")

        def work():
            data = proxy_core.delay_all()
            if not data:
                raise ProxyError("没有可用的节点")
            fastest = min(data, key=lambda name: data[name] or 10 ** 6)
            proxy_core.select(fastest)
            return fastest, data[fastest]

        def done(result, err):
            self._set_busy(False)
            if err:
                self._hint(self.node_state, f"自动选择失败：{err}", "danger")
                return
            name, delay = result
            self._load_nodes()
            self._hint(self.node_state, f"已选择最快节点：{name}（{delay} ms）", "success")

        run_bg(work, done)

    def _change_mode(self, _index: int):
        mode = self.mode_combo.currentData()
        if not mode or self._busy or self._settings_error:
            return
        self._set_busy(True)

        def apply(revision):
            # Bind the single PATCH to the saved revision and consume its own
            # receipt; a later status may already describe another operation.
            return proxy_core.set_mode(mode, expected_revision=revision)

        def work():
            return self._change_configuration(
                lambda: commit_receipt(settings.update(mode=mode)), apply)

        def done(result, err):
            _result, message, tone = self._finish_configuration_change(
                result, err, subject="代理模式")
            self._hint(self.node_state, message, "danger" if tone == "error" else tone)

        run_bg(work, done)

    @staticmethod
    def _service_change(wanted):
        from toolbox import proxy as proxy_service
        try:
            result = proxy_service.enable() if wanted else proxy_service.disable()
        except Exception as exc:
            receipt = getattr(exc, "service_receipt", None)
            if type(receipt) is not dict:
                receipt = ProxyPage._configuration_failure(exc)
            return {"operation_state": "failed", "service_receipt": dict(receipt)}
        if type(result) is not dict or type(result.get("service_receipt")) is not dict:
            return {"operation_state": "unknown",
                    "service_receipt": ProxyPage._configuration_failure(None)}
        return {"operation_state": "completed", "service_receipt": dict(result["service_receipt"])}

    def _toggle_proxy(self):
        if self._busy or self._settings_error:
            return
        wanted = self.proxy_switch.isChecked()
        self._set_busy(True)

        def work():
            return self._service_change(wanted)

        def done(result, err):
            self._busy = False
            if err or type(result) is not dict:
                result = {"operation_state": "unknown",
                          "service_receipt": self._configuration_failure(None)}
            receipt = result.get("service_receipt")
            if type(receipt) is not dict:
                receipt = self._configuration_failure(None)
            if (receipt.get("commit_state") == "unknown"
                    or receipt.get("cleanup_state") != "known_complete"):
                self._configuration_blocked = "程序代理保存或收尾状态待核对，已暂停后续操作，请勿重复提交"
                self._settings_error = self._configuration_blocked
            elif receipt.get("apply_state") == "unknown":
                self._apply_pending = "程序代理运行状态待核对，请先停止本程序代理"
                self._settings_error = self._apply_pending
            status = self._refresh_status()
            self._refresh_log()
            expected_route = "enabled" if wanted else "disabled"
            if (result.get("operation_state") == "completed"
                    and (status.get("route_state") != expected_route
                         or bool(status.get("running")) != wanted)):
                self._apply_pending = "程序代理完成回执与当前状态不一致，请先停止本程序代理"
                self._settings_error = self._configuration_blocked or self._apply_pending
                self._refresh_status()
            if (result.get("operation_state") != "completed" or self._settings_error
                    or bool(status.get("cleanup_incomplete"))):
                message = self._configuration_blocked or self._apply_pending
                if not message:
                    message = "程序代理操作未完成；当前开关按实际环境显示，保存状态请核对后重试"
                self._hint(self.proxy_state, message, "danger")
                self.app.toast(message, "warning")
                return
            if wanted:
                self.app.toast(f"本程序已走代理：{environ.url()}", "success")
                self._load_nodes()
            else:
                self.app.toast("已关闭程序代理，请求恢复直连", "info")

        run_bg(work, done)

    def _check_exit(self):
        if self._busy:
            return
        if not environ.is_enabled():
            self.app.toast("请先打开程序代理开关", "warning")
            return
        self._set_busy(True)
        self._hint(self.proxy_state, "正在检测出口…", "muted")

        def work():
            return proxy_core.check_exit()

        def done(result, err):
            self._set_busy(False)
            if err:
                self._hint(self.proxy_state, f"出口检测失败：{err}", "danger")
                return
            self._hint(self.proxy_state, f"代理可用，出口地址：{result}", "success")

        run_bg(work, done)

    # ==================== 生命周期 ====================

    def shutdown(self):
        self._timer.stop()
        try:
            from toolbox import proxy as proxy_service
            proxy_service.shutdown()
        except Exception:
            pass
        super().shutdown()

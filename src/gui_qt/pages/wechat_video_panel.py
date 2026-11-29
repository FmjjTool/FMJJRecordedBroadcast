"""视频号结果与下载视图，仅消费业务服务的公开状态。"""

import math
import re
from html import escape

from PySide6.QtCore import QItemSelectionModel, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from gui_qt.navigation import line_icon
from gui_qt.theme import current_palette


_DOWNLOAD_MONITORS = set()


class _DownloadBatchMonitor(QObject):
    """Finish the download batch independently of its temporary result view."""

    def __init__(self, controller, batch):
        super().__init__(QApplication.instance())
        self._controller, self._batch = controller, batch
        self._finished = False
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._poll)
        _DOWNLOAD_MONITORS.add(self)
        self._timer.start()
        self._poll()

    @staticmethod
    def finish_completed(controller):
        for monitor in tuple(_DOWNLOAD_MONITORS):
            if monitor._controller is controller:
                monitor._poll()

    def _poll(self):
        if self._finished:
            return
        try:
            status = self._controller.status()
            if not isinstance(status, dict) or status.get("download_busy") is not False:
                return
        except Exception:
            return  # A failed query cannot attest completion.
        self._finished = True
        self._timer.stop()
        try:
            self._batch.finish(WechatVideoPanel._display_text(status.get("download_message"))
                               or "下载任务已结束")
        finally:
            self._controller = self._batch = None
            _DOWNLOAD_MONITORS.discard(self)
            self.deleteLater()


class WechatVideoPanel(QWidget):
    """原生视频号结果区；网络、证书和文件操作均由 L3 控制器负责。"""

    def __init__(self, app, parent=None, controller=None, *, embedded=False):
        super().__init__(parent)
        self.app = app
        self._embedded = embedded
        if controller is None:
            from toolbox.wechat_video import get_controller
            controller = get_controller()
        self.controller = controller
        self._icons = []
        self._items_by_id = {}
        self._item_snapshot = None
        self._last_status = {}
        self._download_batch = None
        self._shutting_down = False
        self._poll_failed = False
        self.setMinimumWidth(320)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.capture_card = self._build_capture_card()
        if embedded:
            self.capture_card.hide()
        else:
            layout.addWidget(self.capture_card)
        layout.addWidget(self._build_list_card(), 1)
        layout.addWidget(self._build_download_card())

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._refresh)
        self._refresh()
        self._timer.start()

    @staticmethod
    def _label(text="", role=None, parent=None):
        label = QLabel(text, parent)
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        if role:
            label.setProperty("role", role)
        return label

    @staticmethod
    def _display_text(value, limit=320):
        # 公开 DTO 也按纯文本处理；界面和提示不呈现带签名的网络地址。
        text = " ".join(str(value or "").split())
        text = re.sub(r"https?://\S+", "链接已隐藏", text, flags=re.IGNORECASE)
        return text[:limit]

    @staticmethod
    def _icon_color(role):
        palette = current_palette()
        color_role = (QPalette.ColorRole.HighlightedText if role == "primary"
                      else QPalette.ColorRole.ButtonText)
        return palette.color(color_role).name()

    def _button(self, text, icon, variant="secondary"):
        button = QPushButton(text, self)
        button.setProperty("variant", variant)
        role = "primary" if variant == "primary" else "button"
        button.setIcon(line_icon(icon, self._icon_color(role), 16))
        button.setIconSize(QSize(16, 16))
        self._icons.append((button, icon, role))
        return button

    def _card(self):
        card = QFrame(self)
        layout = QVBoxLayout(card)
        if self._embedded:
            layout.setContentsMargins(0, 0, 0, 0)
        else:
            card.setProperty("variant", "card")
            layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)
        return card, layout

    def _build_capture_card(self):
        card, layout = self._card()
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._label("视频号捕获", "sectionTitle", card))
        head.addStretch(1)
        self.countdown_label = self._label("", "caption", card)
        self.countdown_label.setWordWrap(False)
        head.addWidget(self.countdown_label)
        layout.addLayout(head)

        self.capture_status_label = self._label("尚未开始检测", parent=card)
        layout.addWidget(self.capture_status_label)
        self.diagnostic_label = self._label("", "caption", card)
        self.diagnostic_label.hide()
        layout.addWidget(self.diagnostic_label)
        return card

    def _build_list_card(self):
        card, layout = self._card()
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._label("捕获列表", "sectionTitle", card))
        head.addStretch(1)
        self.count_label = self._label("0 条", "caption", card)
        self.count_label.setWordWrap(False)
        head.addWidget(self.count_label)
        layout.addLayout(head)

        if self._embedded:
            layout.addWidget(self.diagnostic_label)
        self.empty_label = self._label(
            "尚未捕获视频，检测运行后请在电脑微信打开并播放视频号。",
            "caption", card,
        )
        layout.addWidget(self.empty_label)
        self.video_list = QListWidget(card)
        self.video_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.video_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.video_list.setTextElideMode(Qt.ElideRight)
        self.video_list.setWordWrap(False)
        self.video_list.setUniformItemSizes(True)
        self.video_list.setMinimumHeight(100)
        self.video_list.setAccessibleName("捕获的视频号内容")
        self.video_list.itemSelectionChanged.connect(self._update_controls)
        layout.addWidget(self.video_list, 1)
        return card

    def _build_download_card(self):
        card, layout = self._card()
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.clear_btn = self._button("清空列表", "trash")
        self.clear_btn.clicked.connect(self._clear_items)
        actions.addWidget(self.clear_btn)
        actions.addStretch(1)
        self.open_btn = self._button("打开目录", "folder")
        self.open_btn.setToolTip("打开视频号下载目录")
        self.open_btn.clicked.connect(self._open_output_dir)
        actions.addWidget(self.open_btn)
        layout.addLayout(actions)

        self.progress = QProgressBar(card)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("等待下载")
        layout.addWidget(self.progress)
        self.download_status_label = self._label("选择列表中的内容后下载", "caption", card)
        layout.addWidget(self.download_status_label)
        self.notice_label = self._label("", parent=card)
        self.notice_label.hide()
        layout.addWidget(self.notice_label)

        downloads = QHBoxLayout()
        downloads.setSpacing(8)
        self.cancel_btn = self._button("取消下载", "close")
        self.cancel_btn.clicked.connect(self._cancel_download)
        downloads.addWidget(self.cancel_btn)
        downloads.addStretch(1)
        self.download_btn = self._button("下载所选", "download", "primary")
        self.download_btn.clicked.connect(self._download_selected)
        downloads.addWidget(self.download_btn)
        layout.addLayout(downloads)
        return card

    def _set_notice(self, text=""):
        self.notice_label.setText(text)
        self.notice_label.setVisible(bool(text))

    def _refresh(self):
        if self._shutting_down:
            return
        try:
            status = dict(self.controller.status())
            items = list(self.controller.items())
        except Exception:
            self._poll_failed = True
            self.capture_status_label.setText("暂时无法读取检测状态，请稍后重试")
            if self._embedded:
                self.diagnostic_label.setText("暂时无法读取视频状态，请稍后重试")
                self.diagnostic_label.show()
            self._update_controls()
            return

        self._poll_failed = False
        capture_busy = bool(status.get("busy"))
        self._last_status = status
        message = self._display_text(status.get("message"))
        recovery = bool(status.get("recovery_required") or status.get("cleanup_failed")
                        or (not capture_busy and status.get("cleanup_ok") is False))
        if recovery:
            if status.get("proxy_enabled") is not False:
                message = ("正在重试还原系统代理及本次临时证书，请等待" if capture_busy else
                           "网络设置未完全恢复。请检查系统代理及本次临时证书；"
                           "为避免覆盖原设置，当前会话不能重新捕获。\n"
                           "本次临时证书名称以 FMJJ WeChat Capture 开头。")
            else:
                message = ("正在清理视频缓存监听，请等待" if capture_busy else
                           "视频缓存监听尚未确认停止。请检查后台监听状态；当前会话不能重新捕获。")
        self.capture_status_label.setText(message or ("正在捕获" if capture_busy else "尚未开始检测"))
        self.capture_status_label.setToolTip(
            "本次临时证书名称以 FMJJ WeChat Capture 开头。"
            "旧轮次可能以 FMJJ Reading Detection 或 FMJJ Video Capture 开头。"
            if recovery and status.get("proxy_enabled") is not False else "")
        diagnostic = self._display_text(status.get("diagnostic_message")) if not recovery else ""
        self.diagnostic_label.setText(diagnostic)
        self.diagnostic_label.setVisible(bool(diagnostic))
        try:
            remaining = max(0, math.ceil(float(status.get("remaining_seconds") or 0)))
        except (TypeError, ValueError, OverflowError):
            remaining = 0
        self.countdown_label.setText(f"剩余 {remaining} 秒" if capture_busy and remaining else "")
        self._refresh_items(items)
        self._refresh_download(status)
        self._update_controls()

    @staticmethod
    def _size_text(value):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            size = float(value)
            if math.isfinite(size) and size > 0:
                for unit in ("B", "KB", "MB", "GB", "TB"):
                    if size < 1024 or unit == "TB":
                        return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
                    size /= 1024
            return "大小未知"
        return WechatVideoPanel._display_text(value, 32) or "大小未知"

    @staticmethod
    def _duration_text(value):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value) and value > 0:
                seconds = int(value)
                minutes, seconds = divmod(seconds, 60)
                hours, minutes = divmod(minutes, 60)
                return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
            return "时长未知"
        return WechatVideoPanel._display_text(value, 32) or "时长未知"

    def _refresh_items(self, rows):
        public = []
        for row in rows:
            if not isinstance(row, dict) or row.get("id") is None:
                continue
            key = str(row["id"])
            if not key:
                continue
            title = self._display_text(row.get("title"))
            author = self._display_text(row.get("author"), 80)
            # 兼容旧 DTO；缓存占位名不能显示为已获得页面信息。
            if title in ("视频号视频（缓存捕获）", "视频号视频", "未命名视频", "名称未获取"):
                title = ""
            if author in ("作者未知", "未知作者", "作者未获取"):
                author = ""
            metadata_status = row.get("metadata_status")
            metadata_waiting = (metadata_status in ("missing", "partial")
                                or not title or not author)
            source = row.get("metadata_source")
            source = ({"cache": "视频缓存", "bridge": "页面桥接",
                       "page": "微信页面", "network": "网络响应"}.get(source, "")
                      if isinstance(source, str) else "")
            public.append((key, row["id"], title or "名称未获取",
                           author or "作者未获取",
                           self._size_text(row.get("size")), self._duration_text(row.get("duration")),
                           bool(row.get("downloadable")), self._display_text(row.get("status"), 80),
                           metadata_waiting, source))
        snapshot = tuple(public)
        if snapshot == self._item_snapshot:
            return
        selected = {item.data(Qt.UserRole) for item in self.video_list.selectedItems()}
        scroll = self.video_list.verticalScrollBar().value()
        current = self.video_list.currentItem()
        current_key = current.data(Qt.UserRole) if current else None
        self.video_list.blockSignals(True)
        try:
            self.video_list.clear()
            self._items_by_id = {}
            states = {"ready": "可下载", "captured": "已捕获", "downloaded": "已下载",
                      "done": "已下载", "downloading": "下载中", "failed": "下载失败",
                      "cancelled": "已取消", "unavailable": "暂不可下载"}
            for (key, original_id, title, author, size, duration, downloadable, state,
                 metadata_waiting, source) in public:
                state = states.get(state, state) or ("可下载" if downloadable else "信息待补全")
                details = f"{author} · {size} · {duration} · {state}"
                if metadata_waiting:
                    details = "等待页面信息 · " + details
                item = QListWidgetItem(f"{title}\n{details}")
                item.setData(Qt.UserRole, key)
                source_hint = f"<br>信息来源：{source}" if source else ""
                item.setToolTip(f"<qt>{escape(title)}<br>{escape(details)}{source_hint}</qt>")
                self.video_list.addItem(item)
                self._items_by_id[key] = {"id": original_id, "downloadable": downloadable}
                if key == current_key:
                    self.video_list.setCurrentItem(item, QItemSelectionModel.NoUpdate)
                item.setSelected(key in selected)
            self.video_list.verticalScrollBar().setValue(scroll)
        finally:
            self.video_list.blockSignals(False)
        self._item_snapshot = snapshot
        self.empty_label.setVisible(not public)

    def _selected_ids(self):
        selected = []
        for item in self.video_list.selectedItems():
            row = self._items_by_id.get(item.data(Qt.UserRole), {})
            if row.get("downloadable"):
                selected.append(row["id"])
        return selected

    def _refresh_download(self, status):
        busy = bool(status.get("download_busy"))
        message = self._display_text(status.get("download_message"))
        value = status.get("download_progress")
        try:
            value = float(value)
            valid_progress = math.isfinite(value)
        except (TypeError, ValueError, OverflowError):
            valid_progress = False
        if busy and not valid_progress:
            self.progress.setRange(0, 0)
            self.progress.setFormat("下载中")
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, int(value))) if valid_progress else 0)
            self.progress.setFormat("%p%" if busy or valid_progress else "等待下载")
        self.download_status_label.setText(message or ("正在下载所选内容" if busy else "选择列表中的内容后下载"))
        if self._download_batch is not None and not busy:
            self._download_batch = None

    def _update_controls(self, *_):
        if not hasattr(self, "download_btn"):
            return
        status = self._last_status
        capture_busy = bool(status.get("busy"))
        download_busy = bool(status.get("download_busy"))
        recovery = bool(status.get("recovery_required") or status.get("cleanup_failed")
                        or (not capture_busy and status.get("cleanup_ok") is False))
        available = not self._shutting_down and not self._poll_failed
        capture_state = status.get("state")
        proxy_enabled = status.get("proxy_enabled") is not False
        idle = (available and not capture_busy and not download_busy and not recovery
                and capture_state not in ("starting", "restoring"))
        if proxy_enabled:
            blocked_reason = ("请检查系统代理及本次临时证书，当前会话无法重新捕获"
                              if recovery and not capture_busy else "正在重试还原，请等待"
                              if recovery else "请先结束当前任务并完成网络恢复")
        else:
            blocked_reason = ("缓存监听尚未确认停止，请检查后台监听状态"
                              if recovery and not capture_busy else "正在清理视频缓存监听，请等待"
                              if recovery else "请先结束当前任务并等待缓存监听停止")
        restoring_reason = ("正在还原网络设置，请等待" if proxy_enabled else
                            "正在清理视频缓存监听，请等待")
        self.clear_btn.setEnabled(idle and bool(self._items_by_id))
        self.clear_btn.setToolTip("仅清空捕获列表，已下载文件保留" if idle
                                  else blocked_reason)
        selected = self._selected_ids()
        download_ready = (available and not download_busy and not recovery
                          and capture_state not in ("starting", "restoring")
                          and (not capture_busy or capture_state == "detecting"))
        download_blocked_reason = ("正在准备捕获，请等待" if capture_state == "starting"
                                   else restoring_reason if capture_state == "restoring"
                                   else "当前下载尚未结束，请等待或取消下载" if download_busy
                                   else blocked_reason)
        self.download_btn.setEnabled(download_ready and bool(selected))
        self.download_btn.setToolTip("下载所选的可用内容" if download_ready and selected
                                     else "请先选择可下载的内容" if download_ready
                                     else download_blocked_reason)
        self.cancel_btn.setEnabled(available and download_busy)
        self.open_btn.setEnabled(not self._shutting_down)
        count = len(self._items_by_id)
        self.count_label.setText(f"{count} 条 · 已选 {len(selected)}" if selected else f"{count} 条")

    def _clear_items(self):
        if not self.clear_btn.isEnabled():
            return
        self._set_notice()
        try:
            self.controller.clear()
        except Exception:
            self._set_notice("暂时无法清空列表，请稍后重试")
        self._refresh()

    def _download_selected(self):
        ids = self._selected_ids()
        if not self.download_btn.isEnabled() or not ids:
            return
        self.download_btn.setEnabled(False)
        self._set_notice()
        try:
            _DownloadBatchMonitor.finish_completed(self.controller)
            from gui_qt.download_float import get_float
            batch = get_float().add_batch("视频号", total=len(ids), threads=1,
                                          cancel_cb=self.controller.cancel_download)
            self._download_batch = batch
            started = self.controller.download(ids, on_event=batch.handle_event)
            if not started:
                batch.finish("未开始下载")
                self._download_batch = None
                self._set_notice("未能开始下载，请查看状态后重试")
            else:
                _DownloadBatchMonitor(self.controller, batch)
        except Exception:
            if self._download_batch is not None:
                self._download_batch.finish("下载操作未完成")
                self._download_batch = None
            self._set_notice("下载操作未完成，请稍后重试")
        self._refresh()

    def _cancel_download(self):
        self.cancel_btn.setEnabled(False)
        try:
            self.controller.cancel_download()
            self._set_notice("已请求取消，正在等待当前操作结束")
        except Exception:
            self._set_notice("暂时无法取消下载，请稍后重试")
        self._refresh()

    def _open_output_dir(self):
        try:
            self.controller.open_output_dir()
        except Exception:
            self._set_notice("暂时无法打开下载目录，请确认目录可用后重试")

    def has_active_tasks(self):
        try:
            status = self.controller.status()
        except Exception:
            status = self._last_status
            if self._poll_failed:
                return True
        return bool(status.get("busy") or status.get("download_busy")
                    or status.get("recovery_required") or status.get("cleanup_failed")
                    or status.get("cleanup_ok") is False)

    def shutdown(self):
        self._shutting_down = True
        self.pause_updates()
        failed = False
        for operation in (self.controller.stop, self.controller.cancel_download):
            try:
                operation()
            except Exception:
                failed = True
        if failed:
            self._set_notice("操作尚未完全结束，请检查系统代理及证书是否已恢复"
                             if self._last_status.get("proxy_enabled") is not False else
                             "操作尚未完全结束，请检查后台缓存监听及下载状态")
        self._update_controls()

    def pause_updates(self):
        """Detach rendering without changing capture or download ownership."""
        self._timer.stop()

    def on_theme_changed(self):
        for button, name, role in self._icons:
            button.setIcon(line_icon(name, self._icon_color(role), 16))

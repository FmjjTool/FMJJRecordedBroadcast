"""Non-modal own-upload comment UI. All business I/O stays in the L3 service."""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QTimer, Signal, QEvent, QSize
from PySide6.QtGui import QPixmap, QDesktopServices
from shiboken6 import isValid
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSizePolicy, QSpinBox, QSplitter, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget)

from gui_qt import safe_image
from gui_qt.common import icon_button, run_bg
from gui_qt.navigation import line_icon
from gui_qt.table_columns import configure_table_columns
from gui_qt.table_sort import install_callback
from toolbox import bili_comment_service as BC


def _plain_label(value=""):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _preview(label, image):
    """Qt only receives bounded, already-decoded RGBA pixels from the worker."""
    if image is None:
        label.clear()
        label.setMinimumHeight(80)
        label.setToolTip("")
        label.setText("未选择图片 · 本次仅发送文字")
        return
    # Keep the previous draft preview if validation of a replacement fails.
    pixels = safe_image.qimage_from_raster(image.preview)
    pixmap = QPixmap.fromImage(pixels).scaled(
        200, 160, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    # The scroll area may compress QLabel below its pixmap size hint. Reserve
    # the complete logical image height; small windows scroll the form instead.
    label.setMinimumHeight(max(80, pixmap.deviceIndependentSize().toSize().height()))
    label.setPixmap(pixmap)
    label.setToolTip(f"评论图片 {image.width} × {image.height} · 已移除元数据")


class CommentConfirmation(QDialog):
    """One decision, safe default; lists never live inside a QMessageBox."""
    def __init__(self, parent, plan, image):
        super().__init__(parent)
        self.setWindowTitle("确认评论置顶")
        self.resize(620, 580)
        self.setMinimumSize(420, 300)
        self.setProperty("windowSurface", True)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        inner = QVBoxLayout(content)
        account = plan["account"]
        action = "仅核对并重试原评论置顶，不发送新评论" if plan["pin_only"] else "发送以下图文评论并置顶"
        inner.addWidget(_plain_label(
            f"账号：{account['name']}（UID {account['mid']}）\n"
            f"对勾选的 {plan['count']} 个作品{action}，间隔 {plan['interval']} 秒。"))
        listing = QListWidget()
        listing.addItems(plan["titles"])
        listing.setMinimumHeight(100)
        inner.addWidget(listing)
        message = QPlainTextEdit(plan["message"])
        message.setReadOnly(True)
        message.setMaximumHeight(100)
        inner.addWidget(message)
        preview = _plain_label()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _preview(preview, image)
        inner.addWidget(preview)
        inner.addWidget(_plain_label(
            "评论会公开发布，取消不能撤回已发送内容。已有不同置顶会跳过；"
            "结果不明会停止且不补发。当前账号回读不代表其他用户已可见。"))
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        send = buttons.addButton("确认仅重试置顶" if plan["pin_only"] else "确认发送并置顶",
                                 QDialogButtonBox.ButtonRole.AcceptRole)
        send.setAutoDefault(False)
        cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class BiliCommentDialog(QDialog):
    progress = Signal(int, int, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("B站投稿评论")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setModal(False)
        self.setProperty("windowSurface", True)
        self.resize(1040, 720)
        self.setMinimumSize(420, 300)
        self.service = BC.CommentService()
        self.cancel = threading.Event()
        self._life = {"disposed": False, "cancel": self.cancel}
        life = self._life
        def destroyed(*_):
            life["disposed"] = True
            life["cancel"].set()
        self.destroyed.connect(destroyed)
        self._operation = 0
        self._phase = ""
        self._confirmation = None
        self._fetch_state = "initial"
        self._fetch_error = ""
        self.busy = False
        self._loading = False
        self._loaded = False
        self._dirty = False
        self._catalog = None
        self._rows = []
        self._checks = set()
        self._statuses = {}
        self._image = None
        self._page = 1
        self._pages = 1
        self._render_generation = 0
        self._icons = []
        self._editable = []
        self._template_controls = []
        self._splitter_orientation = Qt.Orientation.Horizontal
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(self.splitter, 1)
        self._build_catalog()
        self._build_editor()
        self.splitter.setSizes([640, 300])
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        layout.addWidget(self.bar)
        self.status = _plain_label("点“抓取投稿”读取当前账号作品；未勾选时不会发送。")
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status)
        buttons = QDialogButtonBox()
        self.retry_btn = buttons.addButton("仅重试置顶", QDialogButtonBox.ButtonRole.ActionRole)
        self.retry_btn.setToolTip("只处理本机留有可核实编号的原评论，不发送新评论")
        self.retry_btn.clicked.connect(lambda: self.prepare_send(pin_only=True))
        self.send_btn = buttons.addButton("开始发送并置顶", QDialogButtonBox.ButtonRole.ActionRole)
        self.send_btn.clicked.connect(lambda: self.prepare_send())
        self.send_btn.setProperty("variant", "primary")
        self.close_btn = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        self.close_btn.clicked.connect(self.reject)
        for button in (self.send_btn, self.retry_btn, self.close_btn):
            button.setAutoDefault(False)
        layout.addWidget(buttons)
        self.progress.connect(self._progress, Qt.ConnectionType.QueuedConnection)
        self._render()
        self.on_theme_changed()

    def _icon(self, name, tip, callback):
        button = icon_button("", tip, on_click=callback)
        button.setAccessibleName(tip)
        button.setAutoDefault(False)
        self._icons.append((button, name))
        return button

    def _build_catalog(self):
        card = QGroupBox("我的投稿")
        box = QVBoxLayout(card)
        box.setContentsMargins(12, 12, 12, 12)
        box.setSpacing(8)
        row = QHBoxLayout()
        row.addWidget(QLabel("数量"))
        self.limit = QSpinBox()
        self.limit.setRange(1, 5000)
        self.limit.setValue(200)
        row.addWidget(self.limit)
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索标题或 BV 号")
        self.query.setMinimumWidth(40)
        self.query.textChanged.connect(self._filter)
        self._editable.append(self.query)
        row.addWidget(self.query, 1)
        self.fetch_btn = self._icon("download", "抓取当前账号投稿", self.fetch)
        row.addWidget(self.fetch_btn)
        box.addLayout(row)
        self.account = _plain_label("尚未抓取账号")
        self.account.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        box.addWidget(self.account)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["", "投稿标题", "BV号", "执行结果"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.itemChanged.connect(self._checked)
        self.table.cellDoubleClicked.connect(self._open_video)
        self.table.setMinimumSize(100, 100)
        self.table.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.sorter = install_callback(self.table, self._sort, tri_state=True)
        configure_table_columns(self.table, fixed={0: 36}, minimums={1: 100, 2: 90, 3: 100},
                                stretch=[1, 3], auto_fit=True)
        self.catalog_view = QWidget()
        catalog_box = QVBoxLayout(self.catalog_view)
        catalog_box.setContentsMargins(0, 0, 0, 0)
        catalog_box.setSpacing(8)
        self.empty = _plain_label()
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setProperty("role", "caption")
        self.empty.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        catalog_box.addWidget(self.empty, 1)
        catalog_box.addWidget(self.table, 1)
        box.addWidget(self.catalog_view, 1)
        # The shared table_columns controller attaches its controls to this row.
        selection = QHBoxLayout()
        self.selected = QLabel("已勾选 0 / 50")
        selection.addWidget(self.selected)
        selection.addStretch()
        self.select_btn = self._icon("select_all", "勾选当前页（最多 50 个）", self._select_page)
        self.clear_btn = self._icon("broom", "清除全部勾选", self._clear_checks)
        selection.addWidget(self.select_btn)
        selection.addWidget(self.clear_btn)
        catalog_box.addLayout(selection)
        pager = QHBoxLayout()
        pager.addStretch()
        self.pagers = []
        for name, tip, fn in (("skip_prev", "首页", lambda: self._turn(1)),
                              ("arrow_left", "上一页", lambda: self._turn(self._page - 1))):
            button = self._icon(name, tip, fn)
            self.pagers.append(button)
            pager.addWidget(button)
        self.page_label = QLabel("第 1 / 1 页 · 共 0 条")
        pager.addWidget(self.page_label)
        for name, tip, fn in (("arrow", "下一页", lambda: self._turn(self._page + 1)),
                              ("skip_next", "末页", lambda: self._turn(self._pages))):
            button = self._icon(name, tip, fn)
            self.pagers.append(button)
            pager.addWidget(button)
        catalog_box.addLayout(pager)
        self.splitter.addWidget(card)
        self._editable.extend([self.limit, self.fetch_btn, self.table, self.select_btn, self.clear_btn])

    def _build_editor(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(180)
        editor = QWidget()
        box = QVBoxLayout(editor)
        box.setContentsMargins(0, 0, 0, 0)
        card = QGroupBox("评论模板")
        form_box = QVBoxLayout(card)
        form_box.setSpacing(8)
        form_box.addWidget(QLabel("评论文案 *"))
        self.message = QPlainTextEdit(BC.DEFAULT_MESSAGE)
        self.message.setMinimumHeight(90)
        self.message.setMaximumHeight(160)
        self.message.textChanged.connect(self._modified)
        form_box.addWidget(self.message)
        self.preview = _plain_label()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(80)
        self.preview.setMaximumHeight(180)
        self.preview.setText("评论模板尚未读取，不能发送。")
        form_box.addWidget(self.preview)
        self.template_status = _plain_label("读取模板后才可编辑图文。")
        self.template_status.setProperty("role", "caption")
        form_box.addWidget(self.template_status)
        self.load_btn = self._icon("refresh", "重试读取评论模板", self._load_template)
        self.load_btn.hide()
        form_box.addWidget(self.load_btn, 0, Qt.AlignmentFlag.AlignRight)
        image_row = QHBoxLayout()
        image_row.addWidget(QLabel("评论图片"))
        image_row.addStretch()
        self.image_btn = self._icon("image", "选择或替换评论图片", self.choose_image)
        self.remove_btn = self._icon("minus", "移除评论图片（仅发送文字）", self.remove_image)
        self.save_btn = self._icon("save", "保存当前图文模板", self.save_template)
        for button in (self.image_btn, self.remove_btn, self.save_btn):
            image_row.addWidget(button)
        form_box.addLayout(image_row)
        form = QFormLayout()
        self.interval = QSpinBox()
        self.interval.setRange(5, 120)
        self.interval.setValue(8)
        self.interval.setSuffix(" 秒")
        form.addRow("发送间隔", self.interval)
        form_box.addLayout(form)
        box.addWidget(card)
        box.addStretch()
        scroll.setWidget(editor)
        self.splitter.addWidget(scroll)
        self._template_controls = [self.message, self.image_btn, self.remove_btn, self.save_btn, self.interval]

    def showEvent(self, event):
        super().showEvent(event)
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(min(self.width(), available.width()), min(self.height(), available.height()))
        if not self._loaded and not self._loading and not self.busy:
            QTimer.singleShot(0, self, self._load_template)

    def _error(self, error):
        if isinstance(error, BC.CommentStoreError):
            return str(error)
        if isinstance(error, BC.CommentError):
            # Only allow a bounded domain message, never arbitrary worker text.
            value = str(error)
            if (0 < len(value) <= 500 and not any(c in value for c in ("\\", "://", "SESSDATA", "bili_jct", "Cookie", "cookie"))
                    and not any(ord(c) < 32 and c not in "\n\t" for c in value)):
                return value
        return "评论操作失败：本地服务不可用，请保留记录后重试"

    def _alive(self):
        return not self._life["disposed"] and isValid(self)

    def _progress_callback(self):
        # Workers must not fail because a window was destroyed while a request
        # was completing. No QWidget access occurs in this callback.
        life, signal = self._life, self.progress
        def report(done, total, value):
            if not life["disposed"]:
                try:
                    signal.emit(done, total, value)
                except RuntimeError:
                    pass
        return report

    def _start(self, work, done, message, *, abandoned=None, phase="read"):
        if not self._alive() or self.busy:
            return False
        self.busy = True
        self._phase = phase
        self.cancel = threading.Event()
        self._life["cancel"] = self.cancel
        self._operation += 1
        operation = self._operation
        cancellation = self.cancel
        self.bar.setRange(0, 0)
        self.status.setText(message)
        self._sync_actions()
        def guarded():
            # The shared bridge serializes exceptions as str. Return typed safe
            # domain failures inside a result envelope instead of changing it.
            try:
                return work(), None
            except (BC.CommentError, BC.CommentStoreError) as error:
                return None, error
            except Exception:
                return None, "worker-failed"
        def complete(value, bridge_error):
            result, error = (None, "worker-failed") if bridge_error else value
            if not self._alive() or operation != self._operation:
                if abandoned is not None:
                    abandoned(result)
                return
            self.busy = False
            self._phase = ""
            self.bar.setRange(0, 100)
            self.bar.setValue(0)
            if error:
                self.status.setText(self._error(error))
            elif cancellation.is_set():
                self.status.setText("已取消；已完成内容和操作记录保留。")
            try:
                done(result, error)
            except Exception:
                self.status.setText("评论结果展示失败；请保留记录并核对，不能直接重发。")
            finally:
                if self._alive():
                    self._sync_actions()
        try:
            run_bg(guarded, complete, owner=self)
        except Exception:
            complete((None, "worker-failed"), None)
        return True

    def _load_template(self):
        if not self._alive() or self.busy or self._loaded:
            return
        self._loading = True
        self.template_status.setText("读取评论模板中；完成前不能发送。")
        def done(result, error):
            self._loading = False
            if error or self.cancel.is_set():
                self.template_status.setText(self._error(error) if error else "模板读取已取消；点重试重新读取。")
                self.load_btn.show()
                return
            # Validate the preview before replacing the draft or marking it ready.
            try:
                _preview(self.preview, result.image)
            except (ValueError, RuntimeError, TypeError, AttributeError):
                self.preview.setText("评论模板图片读取失败；未启用发送。")
                self.template_status.setText("模板读取失败：图片预览未通过检查，请重试读取。")
                self.load_btn.show()
                self.status.setText("模板读取失败；请重试，当前不会发送。")
                return
            self.message.setPlainText(result.message)
            self._image = result.image
            self._loaded = True
            self.load_btn.hide()
            self.template_status.setText("当前图文用于确认预览；保存模板不会发送。")
            self._dirty = False
            self.status.setText("模板已读取；选择投稿并确认后才会发送。")
        self._start(BC.template_load, done, "读取评论模板中")

    def fetch(self):
        if self.busy:
            return
        limit = self.limit.value()
        self._catalog, self._rows = None, []
        self._fetch_state, self._fetch_error = "loading", ""
        self._checks.clear()
        self._statuses.clear()
        self._render()
        def done(result, error):
            if error or self.cancel.is_set():
                self._fetch_state = "error" if error else "cancelled"
                self._fetch_error = self._error(error) if error else "抓取已取消；点抓取投稿重试。"
                self.account.setText("投稿尚未读取成功")
                self._render()
                return
            self._fetch_state = "loaded"
            self._catalog, self._rows = result["id"], result["rows"]
            account = result["account"]
            self.account.setText(f"{account['name']} · UID {account['mid']} · 读取 {len(self._rows)} / {result['total']} 条")
            self.account.setToolTip(self.account.text())
            self._page = 1
            self._render()
            self.status.setText("投稿已读取；请勾选需要评论的作品，最多 50 个。")
        progress, service = self._progress_callback(), self.service
        self._start(lambda: service.fetch(limit, cancel=self.cancel, progress=progress), done, "抓取投稿中")

    def choose_image(self):
        if self.busy or not self._loaded:
            return
        path, _ = QFileDialog.getOpenFileName(self, "选择评论图片", "", "图片 (*.png *.jpg *.jpeg *.webp)")
        if not path:
            return
        def done(result, error):
            if not error and not self.cancel.is_set():
                _preview(self.preview, result)
                self._image = result
                self._modified()
                self.status.setText("图片已替换；尚未保存，确认框将展示当前图片。")
        self._start(lambda: BC.prepare_image(path, check=lambda: BC.CommentService._cancel_check(self.cancel)),
                    done, "检查评论图片中")

    def remove_image(self):
        if not self.busy and self._loaded:
            self._image = None
            _preview(self.preview, None)
            self._modified()

    def save_template(self):
        if self.busy or not self._loaded:
            return
        message, image = self.message.toPlainText(), self._image
        def done(result, error):
            if not error:
                self._image = result.image
                self._dirty = False
                self.status.setText("图文模板已保存；没有发送评论。")
        self._start(lambda: BC.template_save(message, image), done, "保存评论模板中")

    def _modified(self):
        self._dirty = True

    def _confirm(self, plan):
        dialog = CommentConfirmation(self, plan, self._image)
        self._confirmation = dialog
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._confirmation = None
            if isValid(dialog):
                dialog.deleteLater()

    def prepare_send(self, *, pin_only=False):
        if self.busy or not self._loaded:
            return
        aids = [row["aid"] for row in self._rows if row["aid"] in self._checks]
        message, image, interval = self.message.toPlainText(), self._image, self.interval.value()
        catalog, service = self._catalog, self.service
        was_visible = self.isVisible()
        def abandon(plan):
            if type(plan) is dict:
                service.discard(plan.get("token"))
        def done(plan, error):
            if error:
                return
            # Cancellation or titlebar-hide while prepare was in flight must not
            # produce a late modal confirmation or create a follow-up task.
            if self.cancel.is_set() or was_visible and not self.isVisible():
                abandon(plan)
                self.status.setText("已取消确认；没有发送或置顶。")
                return
            self.busy = True
            self._phase = "confirm"
            self._sync_actions()
            accepted = False
            try:
                accepted = self._confirm(plan)
                accepted = accepted and self._alive() and not self.cancel.is_set()
                accepted = accepted and (not was_visible or self.isVisible())
            finally:
                self.busy = False
                self._phase = ""
                if self._alive():
                    self._sync_actions()
                if not accepted:
                    abandon(plan)
            if not accepted:
                if self._alive():
                    self.status.setText("已取消确认；没有发送或置顶。")
                return
            def finished(result, error):
                if error:
                    return
                completed = {row["aid"] for row in result["results"]}
                for row in result["results"]:
                    self._statuses[row["aid"]] = row["message"]
                for aid in aids:
                    if aid not in completed:
                        self._statuses[aid] = "未执行：任务已取消" if result["cancelled"] else "未执行：此前步骤已停止"
                self._render()
                count = len(result["results"])
                good = sum(row["state"] == "pinned" for row in result["results"])
                state = "已取消" if result["cancelled"] else "已停止" if result["stopped"] else "已完成"
                self.status.setText(f"{state}：核对 {count}/{result['total']}，回读置顶 {good} 条；"
                                    "逐条结果见列表，未自动重发。")
            progress = self._progress_callback()
            self._start(lambda: service.run(plan["token"], cancel=self.cancel, progress=progress),
                        finished, "核对并执行评论置顶中", phase="execute")
        self._start(lambda: service.prepare(catalog, aids, message, image, interval,
            pin_only=pin_only), done, "准备确认预览中", abandoned=abandon, phase="prepare")

    def _progress(self, done, total, value):
        if not self.busy:
            return
        self.bar.setRange(0, max(1, total))
        self.bar.setValue(done)
        if isinstance(value, dict):
            self._statuses[value["aid"]] = value["message"]
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item and item.data(Qt.ItemDataRole.UserRole) == value["aid"]:
                    self.table.item(row, 3).setText(value["message"])
                    self.table.item(row, 3).setToolTip(value["message"])
            self.status.setText(f"核对 {done}/{total} · {value['message']}")
        else:
            self.status.setText(f"{value} · {done}/{total}")

    def _sync_actions(self):
        for widget in self._editable:
            widget.setEnabled(not self.busy)
        ready = bool(self._checks) and self._catalog is not None and self._loaded and not self.busy
        self.send_btn.setEnabled(ready)
        self.retry_btn.setEnabled(ready)
        for widget in self._template_controls:
            widget.setEnabled(self._loaded and not self.busy)
        self.load_btn.setEnabled(not self.busy)
        self.selected.setText(f"已勾选 {len(self._checks)} / 50")
        self.close_btn.setText("取消任务" if self.busy else "关闭")
        self.close_btn.setEnabled(not self.busy or not self.cancel.is_set())
        for index, button in enumerate(self.pagers):
            button.setEnabled(not self.busy and (self._page > 1 if index < 2 else self._page < self._pages))

    def _checked(self, item):
        if item.column() != 0:
            return
        aid = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            if aid not in self._checks and len(self._checks) >= BC.MAX_BATCH:
                self.table.blockSignals(True)
                item.setCheckState(Qt.CheckState.Unchecked)
                self.table.blockSignals(False)
                self.status.setText("每批最多勾选 50 个作品，请分批操作。")
                return
            self._checks.add(aid)
        else:
            self._checks.discard(aid)
        self._sync_actions()

    def _select_page(self):
        if self.busy:
            return
        for index in range(self.table.rowCount()):
            item = self.table.item(index, 0)
            if item and len(self._checks) < BC.MAX_BATCH:
                item.setCheckState(Qt.CheckState.Checked)

    def _clear_checks(self):
        if not self.busy:
            self._checks.clear()
            self._render()

    def _filter(self, *_):
        self._page = 1
        self._render()

    def _sort(self, *_):
        self._page = 1
        self._render()

    def _turn(self, page):
        self._page = min(max(1, page), self._pages)
        self._render()

    def _render(self):
        data = BC.display_rows(self._rows, self._statuses, self.query.text(),
                               self.sorter.col, self.sorter.ascending, self._page)
        self._page, self._pages = data["page"], data["pages"]
        self.page_label.setText(f"第 {self._page} / {self._pages} 页 · 共 {data['count']} 条")
        self.table.setVisible(bool(data["rows"]))
        self.empty.setVisible(not data["rows"])
        if not data["rows"]:
            if self._fetch_state == "loading":
                note = "抓取投稿中；可取消，未勾选和确认不会发送。"
            elif self._fetch_state in {"error", "cancelled"}:
                note = self._fetch_error + "\n点右上角抓取按钮重试。"
            elif self._rows:
                note = f"当前筛选无结果（已读取 {len(self._rows)} 条），清空搜索可恢复列表。"
            elif self._catalog is not None:
                note = "当前账号未返回投稿；确认作品已投稿后，点抓取按钮重试。"
            else:
                note = "尚未读取投稿，点右上角“抓取投稿”开始。"
            self.empty.setText(note)
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.setRowCount(len(data["rows"]))
        self.table.blockSignals(False)
        self._render_generation += 1
        generation = self._render_generation
        def chunk(start=0):
            if not self._alive() or generation != self._render_generation:
                return
            self.table.blockSignals(True)
            for index in range(start, min(start + 20, len(data["rows"]))):
                row = data["rows"][index]
                checked = QTableWidgetItem()
                checked.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
                checked.setData(Qt.ItemDataRole.UserRole, row["aid"])
                checked.setCheckState(Qt.CheckState.Checked if row["aid"] in self._checks else Qt.CheckState.Unchecked)
                self.table.setItem(index, 0, checked)
                for column, key in ((1, "title"), (2, "bvid"), (3, "status")):
                    item = QTableWidgetItem(row[key])
                    item.setToolTip(row[key])
                    self.table.setItem(index, column, item)
            self.table.blockSignals(False)
            if start + 20 < len(data["rows"]):
                QTimer.singleShot(0, self, lambda: chunk(start + 20))
        chunk()
        self._sync_actions()

    def _open_video(self, row, column):
        if column == 0:
            return
        item = self.table.item(row, 2)
        if item:
            QDesktopServices.openUrl(QUrl("https://www.bilibili.com/video/" + item.text()))

    def on_theme_changed(self):
        for button, name in self._icons:
            button.setIcon(line_icon(name, self.palette().color(self.foregroundRole()).name(), 16))
            button.setIconSize(QSize(16, 16))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange) and hasattr(self, "_icons"):
            self.on_theme_changed()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "splitter"):
            return
        orientation = Qt.Orientation.Vertical if self.width() < 760 else Qt.Orientation.Horizontal
        if orientation == self._splitter_orientation:
            return
        self._splitter_orientation = orientation
        self.splitter.setOrientation(orientation)
        if orientation == Qt.Orientation.Vertical:
            self.splitter.setSizes([self.splitter.height() // 2, self.splitter.height() // 2])
        else:
            self.splitter.setSizes([self.splitter.width() * 2 // 3, self.splitter.width() // 3])

    def reject(self):
        if self.busy:
            self.cancel.set()
            self.status.setText("取消中：等待当前请求结束，已发送内容和记录会保留。")
            self.close_btn.setEnabled(False)
            return
        if self._dirty:
            box = QMessageBox(self)
            box.setWindowTitle("放弃模板修改")
            box.setText("当前图文尚未保存，关闭后将保留草稿；仍要关闭？")
            keep = box.addButton("继续编辑", QMessageBox.ButtonRole.RejectRole)
            close = box.addButton("关闭并保留草稿", QMessageBox.ButtonRole.AcceptRole)
            box.setDefaultButton(keep)
            box.setEscapeButton(keep)
            box.exec()
            if box.clickedButton() is not close:
                return
        super().reject()

    def closeEvent(self, event):
        if self.busy:
            # Closing only hides this independent window; the task remains owned
            # by the dialog and can be cancelled explicitly via the bottom button.
            self.hide()
            event.ignore()
            return
        self.reject()
        event.ignore()

    def hideEvent(self, event):
        super().hideEvent(event)
        if self.busy and self._phase in {"prepare", "confirm"}:
            # Only an unconfirmed operation is cancelled by hiding. Keep its
            # operation ID so the completion callback can release busy/loading.
            self.cancel.set()
            if self._confirmation is not None and isValid(self._confirmation):
                self._confirmation.reject()
            self.status.setText("已取消确认；没有发送或置顶。")
            self._sync_actions()
        elif self.busy and not self.cancel.is_set():
            self.status.setText("窗口已隐藏，任务仍在运行；重新打开可查看进度或取消。")


def open_comment_window(parent):
    from shiboken6 import isValid
    window = getattr(parent, "_bili_comment_window", None)
    if window is None or not isValid(window):
        window = BiliCommentDialog(parent)
        parent._bili_comment_window = window
    window.show()
    window.raise_()
    window.activateWindow()
    return window

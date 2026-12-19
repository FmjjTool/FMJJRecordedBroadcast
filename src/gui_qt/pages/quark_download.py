# -*- coding: utf-8 -*-
"""网盘下载页（夸克 / 百度 / 移动云盘 / 115）。

浏览四个网盘目录，把选中的文件或整个文件夹下载到本地：

- 单线程 + Range 断点续传：直链过期自动重新申请，网络中断后从 `.part` 接着下；
- 已存在的同名同大小文件自动跳过，不重复消耗流量；
- 可选下载完成后用内置 7-Zip 解压 rar / 7z / zip 等压缩包。

登录状态由软件统一管理，本页不保存任何凭据。
视觉全部使用主题语义角色（ui-visual-spec），不写死颜色。
"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from gui_qt import theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.pages.netdisk_progress import NetdiskProgress
from gui_qt.toolbox_common import ElidedLabel, ToolSectionCard
from toolbox import sevenzip
from toolbox.quark import backup as qbackup
from toolbox.quark import config as qconfig
from toolbox.quark import download as qdownload

# 各网盘根目录标识：夸克 / 115 用 fid "0"，百度 / 移动云盘用 "/"
ROOT_IDS = {"quark": "0", "baidu": "/", "yun139": "/", "115": "0"}


def _fmt_time(value) -> str:
    """更新时间可能是秒 / 毫秒时间戳，或移动云盘的 ISO 字符串。"""
    if isinstance(value, str) and "T" in value:
        try:
            return datetime.fromisoformat(
                value.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return value[:16].replace("T", " ")
    try:
        num = int(value)
    except (TypeError, ValueError):
        return str(value or "")
    if num > 10 ** 12:
        num //= 1000
    try:
        return datetime.fromtimestamp(num).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return str(value or "")


def _sort_time(value):
    """排序键：时间戳用数字、ISO 字符串用文本，首元素区分类型避免混比。"""
    if isinstance(value, str) and "T" in value:
        return (1, value)
    try:
        num = int(value)
    except (TypeError, ValueError):
        return (1, str(value or ""))
    if num > 10 ** 12:
        num //= 1000
    return (0, num)


def _display_error(message: str) -> str:
    """页面与日志里不出现凭据名词或登录管理入口。"""
    text = str(message or "").strip() or "未知原因"
    low = text.lower()
    if "cookie" in low or "未登录" in text or "登录已失效" in text:
        return "未登录或登录已失效，请重新登录后重试"
    return text


class ShareDialog(QDialog):
    """分享云端文件 / 文件夹：名称、有效期、是否带提取码。"""

    def __init__(self, parent=None, title: str = ""):
        super().__init__(parent)
        self.setWindowTitle("分享云端文件")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        layout.addWidget(QLabel("分享名称"))
        self.title_edit = QLineEdit(title)
        self.title_edit.setPlaceholderText("显示在夸克「我的分享」里的名称")
        layout.addWidget(self.title_edit)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel("有效期"))
        self.expire_combo = QComboBox()
        self.expire_combo.addItems(qconfig.SHARE_EXPIRES)
        row.addWidget(self.expire_combo)
        row.addSpacing(8)
        self.passcode_cb = QCheckBox("需要提取码（4 位随机）")
        row.addWidget(self.passcode_cb)
        row.addStretch(1)
        layout.addLayout(row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("创建分享")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def options(self) -> dict:
        return {"title": self.title_edit.text().strip() or "分享",
                "expire": self.expire_combo.currentText(),
                "passcode": qbackup.share_passcode() if self.passcode_cb.isChecked() else ""}


class QuarkDownloadPage(BasePage):
    COLS = ("", "名称", "大小", "修改时间")

    def __init__(self, app):
        super().__init__(app)
        self._crumbs: list[tuple[str, str]] = [("0", "根目录")]
        self._entries: list[dict] = []
        self._display: list[dict] = []      # 与表格行一一对应的展示顺序
        self._loaded = False
        self._loading = False
        self._load_token = 0
        self._load_stop: threading.Event | None = None
        self._running = False
        self._stop_event: threading.Event | None = None
        self._folder_icon = QIcon(line_icon("folder", theme.color("link"), 16))
        # 列头排序：文件夹恒在最前，组内按 名称 / 大小 / 修改时间
        self._sort_column = 1
        self._sort_desc = False

        root = QVBoxLayout(self)
        # 页签容器不叠加留白，内容页统一提供四边 16。
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        root.addWidget(self._build_toolbar())
        root.addLayout(self._build_body(), 1)

    # ==================== 界面 ====================

    def _build_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setProperty("variant", "toolbar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        # 第 1 行：在哪个网盘的哪一层
        path_row = QHBoxLayout()
        path_row.setSpacing(6)
        path_row.addWidget(QLabel("网盘"))
        self.provider_combo = QComboBox()
        for key, label in qconfig.PROVIDERS.items():
            self.provider_combo.addItem(label, key)
        self.provider_combo.setFixedWidth(112)
        self.provider_combo.setToolTip("切换要浏览的网盘")
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        path_row.addWidget(self.provider_combo)

        self.up_btn = QPushButton("上一级")
        self.up_btn.setProperty("variant", "secondary")
        self.up_btn.setToolTip("返回上一层云端目录")
        self.up_btn.clicked.connect(self._go_up)
        path_row.addWidget(self.up_btn)

        self.path_label = ElidedLabel("根目录")
        self.path_label.setMinimumWidth(120)
        path_row.addWidget(self.path_label, 1)

        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.setProperty("variant", "secondary")
        self.refresh_btn.setToolTip("重新读取当前云端目录")
        self.refresh_btn.clicked.connect(self._refresh)
        path_row.addWidget(self.refresh_btn)

        # 全选与当前目录计数并入路径导航行，左侧列表把空间留给文件。
        path_row.addStretch(1)
        self.select_all = QCheckBox("全选")
        self.select_all.setToolTip("勾选 / 取消当前目录的全部文件（文件夹不参与）")
        self.select_all.toggled.connect(self._toggle_all)
        path_row.addWidget(self.select_all)
        self.count_label = QLabel("0 项")
        self.count_label.setProperty("role", "caption")
        path_row.addWidget(self.count_label)
        layout.addLayout(path_row)

        # 第 2 行：下载到哪里 + 后处理选项
        local_row = QHBoxLayout()
        local_row.setSpacing(6)
        local_row.addWidget(QLabel("保存到"))
        self.local_edit = QLineEdit(self._default_local_dir())
        self.local_edit.setPlaceholderText("选择下载保存的本地文件夹")
        local_row.addWidget(self.local_edit, 1)
        browse = QPushButton("选择")
        browse.setProperty("variant", "secondary")
        browse.setToolTip("选择下载保存的本地文件夹")
        browse.clicked.connect(self._pick_local_dir)
        local_row.addWidget(browse)

        self.extract_cb = QCheckBox("下载后自动解压")
        self.extract_cb.setToolTip("用内置 7-Zip 解开 rar / 7z / zip 等，解到压缩包同名的文件夹；"
                                   "加密包会跳过，需手动解压")
        local_row.addWidget(self.extract_cb)
        layout.addLayout(local_row)

        # 第 3 行放下载 / 分享操作；进度与状态显示在右侧「下载进度」面板。
        action_row = QHBoxLayout()
        action_row.setSpacing(6)
        self.download_btn = QPushButton("下载选中")
        self.download_btn.setProperty("variant", "primary")
        self.download_btn.setToolTip("下载已勾选的文件；同名同大小文件会自动跳过")
        self.download_btn.clicked.connect(self._download_selected)
        action_row.addWidget(self.download_btn)

        self.folder_btn = QPushButton("下载本文件夹")
        self.folder_btn.setProperty("variant", "secondary")
        self.folder_btn.setToolTip("递归下载当前目录及其全部子目录")
        self.folder_btn.clicked.connect(self._download_current_folder)
        action_row.addWidget(self.folder_btn)

        self.share_btn = QPushButton("分享选中")
        self.share_btn.setProperty("variant", "secondary")
        self.share_btn.setToolTip("把勾选的文件（没勾选时用当前选中的文件夹）生成夸克分享链接")
        self.share_btn.clicked.connect(self._share_selected)
        action_row.addWidget(self.share_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setProperty("variant", "secondary")
        self.stop_btn.setToolTip("停止当前下载（已下载部分保留为 .part，下次自动续传）")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop)
        action_row.addWidget(self.stop_btn)

        action_row.addStretch(1)
        layout.addLayout(action_row)
        self.transfer_progress = NetdiskProgress()
        self.progress = self.transfer_progress.total_bar
        self.status_label = self.transfer_progress.status

        return bar

    def _build_body(self) -> QHBoxLayout:
        body = QHBoxLayout()
        body.setSpacing(12)

        left = ToolSectionCard("云端文件", "双击文件夹进入；勾选文件后点「下载选中」。")

        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(list(self.COLS))
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setIconSize(QSize(16, 16))
        self.table.verticalHeader().setDefaultSectionSize(34)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        header.resizeSection(0, 36)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Fixed)
        header.resizeSection(2, 96)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        header.resizeSection(3, 150)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setSortIndicator(1, Qt.AscendingOrder)
        header.setToolTip("点击「名称 / 大小 / 修改时间」列头排序，文件夹始终排在最前")
        header.sectionClicked.connect(self._on_header_clicked)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        left.content_layout.addWidget(self.table, 1)
        body.addWidget(left, 3)

        right = ToolSectionCard("下载进度", "中断后重新下载同一个文件会自动从 .part 续传。")
        right.content_layout.addWidget(self.transfer_progress)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setPlaceholderText("下载开始后，这里显示每个文件的结果")
        self.log_view.setStyleSheet(
            'QPlainTextEdit { font-family: Consolas, "Cascadia Mono", monospace;'
            " font-size: 11px; background: palette(base); color: palette(text);"
            " border: 1px solid palette(shadow); border-radius: 8px; padding: 6px; }")
        right.content_layout.addWidget(self.log_view, 1)
        body.addWidget(right, 2)
        return body

    # ==================== 生命周期 ====================

    def on_show(self):
        if not self._loaded:
            self._loaded = True
            self._refresh()

    def on_theme_changed(self):
        # 文件夹图标颜色烘进像素，主题切换后按新主题重画当前列表
        self._folder_icon = QIcon(line_icon("folder", theme.color("link"), 16))
        self._render_entries()

    def _default_local_dir(self) -> str:
        work = str(getattr(self.app, "work_dir", "") or "")
        if work and Path(work).is_dir():
            return work
        fallback = Path.home() / "Downloads"
        return str(fallback if fallback.is_dir() else Path.home())

    # ==================== 网盘切换 ====================

    def _current_provider(self) -> str:
        return str(self.provider_combo.currentData() or "quark")

    def _provider_root(self) -> str:
        return ROOT_IDS.get(self._current_provider(), "0")

    def _on_provider_changed(self, _index: int = 0):
        """切换网盘：目录栈回到该网盘的根，再重新列目录。"""
        self._crumbs = [(self._provider_root(), "根目录")]
        self._refresh()

    # ==================== 目录浏览 ====================

    def _refresh(self):
        """开始列目录；首分页到达即渲染，其余分页在后台继续追加。"""
        if self._running:
            return
        if self._load_stop is not None:
            self._load_stop.set()
        self._load_token += 1
        token = self._load_token
        stop_event = threading.Event()
        self._load_stop = stop_event
        self._loading = True
        self._entries = []
        self._display = []
        self.table.setRowCount(0)
        self.count_label.setText("0 项 · 加载中…")
        self.status_label.setText("加载中…")
        self.path_label.setText(" / ".join(name for _fid, name in self._crumbs))
        self.up_btn.setEnabled(len(self._crumbs) > 1)
        self.select_all.blockSignals(True)
        self.select_all.setChecked(False)
        self.select_all.blockSignals(False)
        fid = self._crumbs[-1][0]
        provider = self._current_provider()

        def work():
            try:
                client = qbackup.build_client(provider)
                for batch in client.iter_entries(fid):
                    if stop_event.is_set():
                        return
                    post_to_main(self._append_entries, token, batch)
            except Exception as exc:  # noqa: BLE001 - 列目录失败要回主线程提示
                post_to_main(self._load_failed, token, str(exc))
                return
            post_to_main(self._load_finished, token)

        run_bg(work, None, owner=self)

    def _append_entries(self, token: int, entries):
        """主线程追加一页结果：保持当前排序，与已显示行合并。"""
        if token != self._load_token or not entries:
            return
        self.table.setUpdatesEnabled(False)
        try:
            for entry in entries:
                self._entries.append(entry)
                row = self._insert_position(entry)
                self._display.insert(row, entry)
                self.table.insertRow(row)
                self._fill_row(row, entry)
        finally:
            self.table.setUpdatesEnabled(True)
        self.count_label.setText(f"{len(self._entries)} 项 · 加载中…")

    def _load_finished(self, token: int):
        if token != self._load_token:
            return
        self._loading = False
        self.count_label.setText(f"{len(self._entries)} 项")
        if not self._running:
            self.status_label.setText("空闲")

    def _load_failed(self, token: int, message: str):
        if token != self._load_token:
            return
        self._loading = False
        self.count_label.setText(f"{len(self._entries)} 项")
        self.status_label.setText("列目录失败")
        reason = _display_error(message)
        self._append_log(f"列目录失败：{reason}")
        self.app.toast(f"读取云端目录失败：{reason}", "error")

    def _fill_row(self, row: int, entry: dict):
        is_dir = bool(entry.get("dir"))
        check_item = QTableWidgetItem("")
        check_item.setFlags(Qt.ItemIsEnabled)
        if not is_dir:
            check_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            check_item.setCheckState(
                Qt.Checked if self.select_all.isChecked() else Qt.Unchecked)
        self.table.setItem(row, 0, check_item)

        name_item = QTableWidgetItem(str(entry.get("file_name") or ""))
        if is_dir:
            name_item.setIcon(self._folder_icon)
        name_item.setData(Qt.UserRole, entry)
        self.table.setItem(row, 1, name_item)

        size = int(entry.get("size") or 0)
        size_item = QTableWidgetItem(
            "" if is_dir else qdownload.human_size(size))
        size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.table.setItem(row, 2, size_item)

        time_item = QTableWidgetItem(_fmt_time(entry.get("updated_at")))
        self.table.setItem(row, 3, time_item)

    def _insert_position(self, entry: dict) -> int:
        """按当前列头排序把新条目放进已有展示顺序（文件夹恒在最前）。"""
        lo, hi = 0, len(self._display)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._entry_before(entry, self._display[mid]):
                hi = mid
            else:
                lo = mid + 1
        return lo

    def _entry_before(self, left: dict, right: dict) -> bool:
        left_dir = bool(left.get("dir"))
        right_dir = bool(right.get("dir"))
        if left_dir != right_dir:
            return left_dir
        left_key = self._entry_sort_key(left)
        right_key = self._entry_sort_key(right)
        if left_key == right_key:
            return False
        return left_key > right_key if self._sort_desc else left_key < right_key

    def _render_entries(self):
        entries = self._ordered_entries()
        self._display = list(entries)
        self.select_all.blockSignals(True)
        self.select_all.setChecked(False)
        self.select_all.blockSignals(False)
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            self.table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                self._fill_row(row, entry)
        finally:
            self.table.setUpdatesEnabled(True)
        self.count_label.setText(
            f"{len(entries)} 项" + (" · 加载中…" if self._loading else ""))
        self.path_label.setText(" / ".join(name for _fid, name in self._crumbs))
        self.up_btn.setEnabled(len(self._crumbs) > 1)

    def _on_header_clicked(self, section: int):
        """列头点击：第 0 列是勾选框，不参与排序。"""
        if section <= 0 or section >= len(self.COLS):
            return
        if section == self._sort_column:
            self._sort_desc = not self._sort_desc
        else:
            # 换列时默认正序；「修改时间」更常见的是最新在前
            self._sort_column, self._sort_desc = section, section == 3
        self.table.horizontalHeader().setSortIndicator(
            self._sort_column,
            Qt.DescendingOrder if self._sort_desc else Qt.AscendingOrder)
        self._render_entries()

    def _entry_sort_key(self, entry: dict):
        if self._sort_column == 2:
            return int(entry.get("size") or 0)
        if self._sort_column == 3:
            return _sort_time(entry.get("updated_at"))
        return str(entry.get("file_name") or "").casefold()

    def _ordered_entries(self) -> list[dict]:
        """文件夹恒在最前（正倒序都一样），组内按当前列排序。"""
        dirs = [entry for entry in self._entries if entry.get("dir")]
        files = [entry for entry in self._entries if not entry.get("dir")]
        for group in (dirs, files):
            group.sort(key=self._entry_sort_key, reverse=self._sort_desc)
        return dirs + files

    def _on_double_click(self, row: int, _column: int):
        item = self.table.item(row, 1)
        if item is None:
            return
        entry = item.data(Qt.UserRole) or {}
        if entry.get("dir"):
            self._enter_dir(str(entry.get("fid") or ""), str(entry.get("file_name") or ""))
            return
        check = self.table.item(row, 0)
        if check is not None and check.flags() & Qt.ItemIsUserCheckable:
            check.setCheckState(
                Qt.Unchecked if check.checkState() == Qt.Checked else Qt.Checked)

    def _enter_dir(self, fid: str, name: str):
        self._crumbs.append((fid, name))
        self._refresh()

    def _go_up(self):
        if len(self._crumbs) <= 1:
            return
        self._crumbs.pop()
        self._refresh()

    def _toggle_all(self, checked: bool):
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            if check is not None and check.flags() & Qt.ItemIsUserCheckable:
                check.setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def _checked_files(self) -> list[dict]:
        files = []
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            name_item = self.table.item(row, 1)
            if check is None or name_item is None:
                continue
            if not (check.flags() & Qt.ItemIsUserCheckable):
                continue
            if check.checkState() != Qt.Checked:
                continue
            entry = name_item.data(Qt.UserRole)
            if entry:
                files.append(entry)
        return files

    def _pick_local_dir(self):
        chosen = QFileDialog.getExistingDirectory(
            self, "选择下载保存的文件夹", self.local_edit.text().strip())
        if chosen:
            self.local_edit.setText(chosen)

    # ==================== 分享 ====================

    def _share_selected(self):
        if self._running:
            self.app.toast("正在下载，等下载结束后再分享", "info")
            return
        if self._current_provider() != "quark":
            self.app.toast("分享目前只支持夸克网盘", "info")
            return
        entries = self._checked_files()
        if not entries:
            row = self.table.currentRow()
            item = self.table.item(row, 1) if row >= 0 else None
            entry = item.data(Qt.UserRole) if item is not None else None
            entries = [entry] if entry else []
        if not entries:
            self.app.toast("请先勾选文件，或选中要分享的文件夹", "info")
            return
        fids = [str(entry.get("fid") or "") for entry in entries if entry.get("fid")]
        if not fids:
            self.app.toast("选中的项目没有文件标识，无法分享", "error")
            return
        default = (str(entries[0].get("file_name") or "") if len(entries) == 1
                   else f"分享 {len(entries)} 项")
        dialog = ShareDialog(self, default)
        if dialog.exec() != QDialog.Accepted:
            return
        options = dialog.options()
        self.share_btn.setEnabled(False)
        self._append_log(f"正在创建分享：{len(fids)} 项")

        def work():
            client = qbackup.build_client("quark")
            return client.create_share(fids, options["title"],
                                       expire=options["expire"], passcode=options["passcode"])

        def done(result, err):
            self.share_btn.setEnabled(True)
            if err:
                self._append_log(f"分享失败：{err}")
                self.app.toast(f"分享失败：{err}", "error")
                return
            url, code = result
            self._append_log(f"分享链接：{url}" + (f"  提取码：{code}" if code else ""))
            QGuiApplication.clipboard().setText(url)
            self.app.toast("分享链接已复制到剪贴板", "success")

        run_bg(work, done, owner=self)

    # ==================== 下载 ====================

    def _download_selected(self):
        entries = self._checked_files()
        if not entries:
            self.app.toast("请先勾选要下载的文件", "info")
            return
        items = [qdownload.DownloadItem(
            fid=str(entry.get("fid") or ""),
            name=str(entry.get("file_name") or ""),
            size=int(entry.get("size") or 0),
            updated=str(entry.get("updated_at") or ""),
            download_id=str(entry.get("download_id") or entry.get("fid") or ""),
        ) for entry in entries]
        self._start_download(lambda _downloader: items,
                             f"下载选中 {len(items)} 个文件")

    def _download_current_folder(self):
        fid, name = self._crumbs[-1]
        self._start_download(lambda downloader: downloader.walk(fid),
                             f"下载文件夹：{name}")

    def _start_download(self, items_provider, title: str):
        if self._running:
            self.app.toast("下载正在进行中", "info")
            return
        local = self.local_edit.text().strip()
        if not local:
            self.app.toast("请先选择保存到的本地文件夹", "info")
            return
        try:
            Path(local).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "保存目录不可用", str(exc))
            return

        self._running = True
        self._stop_event = threading.Event()
        self.download_btn.setEnabled(False)
        self.folder_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.provider_combo.setEnabled(False)
        self.transfer_progress.reset()
        self._append_log(f"开始{title}")
        auto_extract = self.extract_cb.isChecked()
        stop_event = self._stop_event
        provider = self._current_provider()

        def work():
            client = qbackup.build_client(provider)
            downloader = qdownload.Downloader(
                client, local,
                on_progress=lambda *args: post_to_main(self._on_progress, *args),
                on_batch_progress=lambda payload: post_to_main(self._on_batch_progress, payload),
                on_log=lambda message: post_to_main(self._append_log, message),
                stop_event=stop_event)
            items = items_provider(downloader)
            if not items:
                post_to_main(self.transfer_progress.set_total, 0, 0)
                post_to_main(self._append_log, "没有可下载的文件")
                return []
            results = downloader.run(items)
            if auto_extract and not stop_event.is_set():
                self._extract_results(results, stop_event)
            return results

        def done(results, err):
            self._running = False
            self.download_btn.setEnabled(True)
            self.folder_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
            self.provider_combo.setEnabled(True)
            if err:
                self.transfer_progress.finish("下载失败，请查看本次运行日志后重试")
                self._append_log(f"下载异常终止：{err}")
                self.app.toast(f"下载失败：{err}", "error")
                return
            results = results or []
            ok = [r for r in results if r.ok]
            failed = [r for r in results if not r.ok]
            total = sum(r.size for r in ok)
            stopped = stop_event.is_set()
            self.transfer_progress.finish(
                f"{'已取消' if stopped else '已完成'}：成功 {len(ok)} · 失败 {len(failed)}"
                f" · {qdownload.human_size(total)} · 保存到所选文件夹")
            if stopped:
                self.app.toast("下载已取消，已下载文件与续传进度保留", "info")
            elif failed:
                self.app.toast(f"下载完成，但有 {len(failed)} 个文件失败", "error")
            else:
                self.app.toast(f"下载完成：{len(ok)} 个文件，{qdownload.human_size(total)}",
                               "success")

        run_bg(work, done, owner=self)

    def _extract_results(self, results, stop_event: threading.Event):
        """下载完成后按需解压压缩包（在后台线程里执行）。"""
        if not sevenzip.available():
            post_to_main(self._append_log, "未找到 7-Zip，跳过自动解压")
            return
        for result in results:
            if stop_event.is_set():
                break
            if not result.ok or result.skipped:
                continue
            path = result.local_path
            if not path or not sevenzip.is_archive(path):
                continue
            post_to_main(self._append_log, f"解压：{result.name}")
            try:
                out_dir = sevenzip.default_extract_dir(path)
                sevenzip.extract(
                    path, out_dir, overwrite=True, stop_event=stop_event,
                    on_progress=lambda pct, _text, name=result.name:
                    post_to_main(self._on_extract_progress, name, pct))
                post_to_main(self._append_log, f"解压完成：{out_dir.name}")
            except sevenzip.SevenZipError as exc:
                post_to_main(self._append_log, f"解压失败：{result.name}：{exc}")

    def _on_progress(self, name: str, done: int, total: int, speed: float):
        self.transfer_progress.set_file(done, total, speed)
        # 相同文件名可来自不同子目录，使用批量事件中的完整相对路径。
        self.status_label.setText(f"下载中 · {getattr(self, '_current_file', name)}")
        if self._stop_event is not None and self._stop_event.is_set():
            self.status_label.setText("正在停止…")

    def _on_batch_progress(self, payload: dict):
        self.transfer_progress.set_total(payload.get("processed_files", 0),
                                         payload.get("total_files", 0))
        phase = payload.get("phase")
        if phase == "file_start":
            self._current_file = payload.get("name", "")
            self.transfer_progress.set_file(0, payload.get("size", 0), 0.0)
            self.status_label.setText(f"准备下载 · {self._current_file}")
        elif phase == "file_done":
            if payload.get("ok"):
                size = payload.get("size", 0)
                self.transfer_progress.set_file(size, size, 0.0)
                self.transfer_progress.file_bar.setRange(0, 100)
                self.transfer_progress.file_bar.setValue(100)
                label = "已跳过（已存在）" if payload.get("skipped") else "已下载"
            else:
                label = "已取消" if payload.get("cancelled") else "下载失败"
            self.transfer_progress.settle_file(f"{label} · {payload.get('name', '')}")

    def _on_extract_progress(self, name: str, percent: int):
        self.transfer_progress.set_stage(f"解压中：{name} · {int(percent)}%", busy=False)
        self.transfer_progress.file_bar.setValue(max(0, min(100, int(percent))))

    def _stop(self):
        if self._stop_event is not None:
            self._stop_event.set()
            self.status_label.setText("正在停止…")
            self.stop_btn.setEnabled(False)

    def _append_log(self, message: str):
        if not message:
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"{stamp}  {message}")

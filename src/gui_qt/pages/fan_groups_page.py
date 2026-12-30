"""粉丝群查询页（PySide6）：抖音 / 微博 / B站 三平台公开群 ID 与人数。

- 顶部选平台 + 选择订阅 → 获取更新；粘贴新主页链接/UID 也可直接获取并加入订阅
- 表格：头像 / 群名 / 群ID / 群号 / 人数 / 人数变化 / 进群条件
- 「获取头像」把群头像下载到 download/粉丝群/<平台>/<UID>/头像/，
  表格首列显示缩略图，双击行打开原图；头像变化时旧文件备份为原文件名bak.扩展名
- 每次查询自动存快照，并与上次快照对比人数
- 导出 Excel / 打开保存目录 / 右键复制单元格或整行文字

平台差异：
- 抖音：需要登录态；可列 UP 主全部公开粉丝群（含 VIP 群）与人数
- 微博：需要登录态；可列用户全部公开粉丝群（含群号/人数/上限）
- B站：需要登录态；网页端只返回当前账号已加入的应援团，无法列 UP 全部群
"""

from __future__ import annotations

import csv
import os
import time
from io import StringIO

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.pages.fan_group_sort import GroupTableSort
from gui_qt.table_columns import configure_table_columns
from gui_qt.safe_image import ImageSafetyError, qimage_from_raster
from platforms import fan_groups as fg
from toolbox.config_manager import load_convert_config, save_convert_config
from toolbox.image_safety import image_raster

_PLATFORMS = [
    ("douyin", "抖音"),
    ("weibo", "微博"),
    ("bilibili", "B站"),
    ("qqgroup", "QQ群"),
]

_HINTS = {
    "douyin": "需要抖音登录态。可查该账号全部公开粉丝群（含 VIP 群）与人数。",
    "weibo": "需要微博登录态。可查该账号全部公开粉丝群（群号 / 人数 / 上限）。",
    "bilibili": "需要 B站登录态。网页端只列出当前账号已加入的应援团，无法列出 UP 全部群；人数按应援团成员列表统计。",
    "qqgroup": "「获取更新」按下拉选择刷新已订阅群。添加订阅时，每个群需单独的完整资料分享链接（免登录）或群号（需登录）。",
}

_PLACEHOLDERS = {
    "douyin": "https://www.douyin.com/user/MS4wLjABAAAA...（或 sec_uid）",
    "weibo": "https://weibo.com/u/3056354293（或 UID）",
    "bilibili": "https://space.bilibili.com/1467772（或 UID）",
    "qqgroup": "完整群资料分享链接（免登录）或群号（需登录）",
}

_COLUMNS = ["头像", "群名", "群ID", "群号", "人数", "变化", "进群条件"]
_QQ_COLUMNS = ["头像", "群名", "群号", "人数", "变化", "状态", "来源"]

_AVATAR_SIZE = 40

_DEFAULT_OWNER = "封茗囧菌"
_PLATFORM_HOSTS = {
    "douyin": "douyin.com",
    "weibo": "weibo.com",
    "bilibili": "bilibili.com",
}


def _default_owner_url(platform: str) -> str:
    """当前平台的默认主页链接：取「账号获取」里名字含封茗囧菌的已保存账号。"""
    host = _PLATFORM_HOSTS.get(platform, "")
    if not host:
        return ""
    try:
        from accounts_manager import load_accounts
        for a in load_accounts():
            url = (getattr(a, "url", "") or "").strip()
            if host in url and _DEFAULT_OWNER in (getattr(a, "name", "") or ""):
                return url
    except Exception:
        pass
    return ""


def _center(text):
    it = QTableWidgetItem(str(text))
    it.setTextAlignment(Qt.AlignCenter)
    return it


class FanGroupsPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._platform = "douyin"
        self._owner_id = ""
        self._groups: list[fg.FanGroup] = []
        self._changes: dict[str, int | None] = {}
        self._prev_at = ""
        self._busy = False
        self._qq_dialog = None
        self._qq_configured: set[str] = set()
        self._qq_sources: dict[str, str] = {}
        self._history_dialogs = {}
        self._restored_last = False
        self._cache_serial = 0
        self._cache_loaded_at = 0.0
        self._saved_platform = ""
        self._saved_owners = {}
        self._avatar_cache: dict[tuple[str, int, int], QIcon | None] = {}
        self._avatar_pending: set[tuple[str, int, int]] = set()
        self._avatar_queue: list[tuple[tuple[str, int, int], str]] = []
        self._avatar_worker_active = False
        self._avatar_retries: dict[tuple[str, int, int], int] = {}
        self._load_view_prefs()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        top = QFrame()
        top.setObjectName("fanGroupsTop")
        top.setStyleSheet(
            "QFrame#fanGroupsTop { background: palette(base); "
            "border: 1px solid palette(shadow); border-radius: 8px; }")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(10, 8, 10, 8)
        tv.setSpacing(6)

        row = QHBoxLayout()
        self.platform_box = QComboBox()
        for key, label in _PLATFORMS:
            self.platform_box.addItem(label, key)
        self.platform_box.setFixedWidth(88)
        self.platform_box.currentIndexChanged.connect(self._on_platform_change)
        row.addWidget(self.platform_box)

        self.subscription_box = QComboBox()
        self.subscription_box.setMinimumWidth(170)
        self.subscription_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.subscription_box.currentIndexChanged.connect(self._on_subscription_change)
        row.addWidget(self.subscription_box)

        self.input_edit = QLineEdit()
        self.input_edit.returnPressed.connect(self._on_input_return)
        row.addWidget(self.input_edit, 1)

        self.add_qq_btn = QPushButton("添加订阅")
        self.add_qq_btn.setToolTip("仅使用输入框中的完整分享链接或群号添加订阅")
        self.add_qq_btn.clicked.connect(self._add_qq_target)
        row.addWidget(self.add_qq_btn)

        self.qq_btn = QPushButton("订阅列表")
        self.qq_btn.setToolTip(
            "打开 QQ群订阅列表，支持批量导入分享链接、用 SnowLuma 生成分享链接、删除订阅和导出")
        self.qq_btn.setVisible(False)
        self.qq_btn.clicked.connect(self._open_qq_groups)

        self.history_btn = QPushButton("查看历史")
        self.history_btn.setToolTip("查看输入账号的本地历史；未输入时查看当前结果，无需重新查询")
        self.history_btn.clicked.connect(self._open_history)
        row.addWidget(self.history_btn)

        self.query_btn = QPushButton("获取更新")
        self.query_btn.setProperty("variant", "primary")
        self.query_btn.setToolTip("按当前平台和订阅选择获取最新群资料与人数")
        self.query_btn.clicked.connect(self._do_query)
        row.addWidget(self.query_btn)
        tv.addLayout(row)

        row2 = QHBoxLayout()
        self.hint_label = QLabel(_HINTS["douyin"])
        self.hint_label.setStyleSheet("color: palette(placeholder-text);")
        self.hint_label.setWordWrap(True)

        self.export_btn = QPushButton("导出 Excel")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._do_export)
        row2.addWidget(self.export_btn)

        self.avatar_btn = QPushButton("获取头像")
        self.avatar_btn.setToolTip("更新当前列表的群头像；内容变化时旧头像备份为原文件名bak.扩展名")
        self.avatar_btn.setEnabled(False)
        self.avatar_btn.clicked.connect(self._do_refresh_avatars)
        row2.addWidget(self.avatar_btn)

        # QQ群模式专用：一键把已订阅群的群头像补下来（不藏进菜单）
        self.qq_avatar_btn = QPushButton("下载头像")
        self.qq_avatar_btn.setToolTip("下载全部已订阅 QQ 群的群头像（已有文件直接复用）")
        self.qq_avatar_btn.setVisible(False)
        self.qq_avatar_btn.clicked.connect(self._do_download_qq_avatars)
        row2.addWidget(self.qq_avatar_btn)

        self.dir_btn = QPushButton("打开保存目录")
        self.dir_btn.setEnabled(False)
        self.dir_btn.clicked.connect(self._open_dir)
        row2.addWidget(self.dir_btn)

        self.clear_btn = QPushButton("清空")
        self.clear_btn.clicked.connect(self._on_clear_clicked)
        row2.addWidget(self.clear_btn)
        self.profile_btn = QPushButton("查看资料")
        self.profile_btn.hide()
        self.profile_btn.clicked.connect(self._open_qq_profile)
        row2.addWidget(self.profile_btn)
        row2.addWidget(self.qq_btn)
        row2.addStretch(1)
        tv.addLayout(row2)
        tv.addWidget(self.hint_label)
        self.task_label = QLabel("")
        self.task_label.setProperty("role", "caption")
        self.task_label.setWordWrap(True)
        tv.addWidget(self.task_label)
        self._refresh_task_label()
        layout.addWidget(top)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setIconSize(QSize(_AVATAR_SIZE, _AVATAR_SIZE))
        self.table.verticalHeader().setDefaultSectionSize(_AVATAR_SIZE + 8)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, _AVATAR_SIZE + 14)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for i, w in enumerate((170, 85, 80, 55, 150), 2):
            self.table.horizontalHeader().setSectionResizeMode(i, QHeaderView.Interactive)
            self.table.setColumnWidth(i, w)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.cellDoubleClicked.connect(self._open_avatar)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_menu)
        # 表头点击排序（首列头像不参与）；行号与 self._groups 下标一致，走记录模式
        self._sorter = GroupTableSort(self.table, 2, skip_columns=(0,))
        layout.addWidget(self.table, 1)

        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("选中一行查看群详情（双击行打开群头像）")
        self.detail.setFixedHeight(150)
        layout.addWidget(self.detail)

        self.status_label = QLabel("选平台 → 粘贴主页链接 → 查询")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.status_label)
        if self._saved_platform:
            with QSignalBlocker(self.platform_box):
                self.platform_box.setCurrentIndex(self.platform_box.findData(self._saved_platform))
        self._apply_platform_controls()
        self._reload_subscription_box()

    # ---------- 状态 ----------
    def _refresh_task_label(self):
        try:
            from toolbox import fan_groups_task as fgt
            targets = fgt.load_targets()
        except Exception:
            self.task_label.setText("订阅名单暂时无法读取，请重新加载列表")
            return
        qq_count = sum(1 for t in targets if t.get("platform") == "qqgroup")
        account_count = len(targets) - qq_count
        parts, hints = [], []
        if account_count:
            parts.append(f"{account_count} 个账号")
            hints.append("账号名单在「账号与登录」勾选「粉丝群快照」管理")
        if qq_count:
            parts.append(f"{qq_count} 个 QQ 群")
            hints.append("QQ 群名单在「QQ群 → 订阅列表」管理")
        self.task_label.setText(
            f"定时快照：已订阅 {'、'.join(parts)}（{'；'.join(hints)}；"
            "时间到「任务 → 粉丝群快照」设置）"
            if parts else
            "定时快照：查询成功后账号自动加入订阅名单；QQ 群支持完整资料分享链接（免登录）或群号（需登录）")

    def _open_qq_groups(self):
        if self._qq_dialog is None:
            from gui_qt.pages.qq_groups_dialog import QQGroupsDialog
            self._qq_dialog = QQGroupsDialog(self)
        self._qq_dialog.show()
        self._qq_dialog.raise_()
        self._qq_dialog.activateWindow()

    def _open_qq_profile(self):
        group = self._selected()
        if not group or group.platform != 'qqgroup':
            self.status_label.setText('请先选择一个 QQ 群')
            return
        from gui_qt.pages.qq_groups_dialog import QQProfileDialog
        QQProfileDialog(self, group.group_id).show()

    def _apply_columns(self):
        if self._platform == "qqgroup":
            headers = _QQ_COLUMNS
            widths = ((2, 110), (3, 80), (4, 70), (5, 190), (6, 90))
        else:
            headers = _COLUMNS
            widths = ((2, 170), (3, 85), (4, 80), (5, 55), (6, 150))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, _AVATAR_SIZE + 14)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for index, width in widths:
            self.table.horizontalHeader().setSectionResizeMode(
                index, QHeaderView.Interactive)
            self.table.setColumnWidth(index, width)
        configure_table_columns(self.table, fixed={0: _AVATAR_SIZE + 14}, stretch=(1,),
                                minimums={1: 118, 2: 86, 3: 60, 4: 50, 5: 105, 6: 76}
                                if self._platform == 'qqgroup' else {1: 118, 2: 100, 6: 100})

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_controls()

    def _fit_controls(self):
        compact = self._platform == 'qqgroup' and self.width() < 820
        self.subscription_box.setMinimumWidth(118 if compact else 170)
        self.input_edit.setPlaceholderText('分享链接或群号' if compact else _PLACEHOLDERS[self._platform])
        self.detail.setFixedHeight(92 if self.height() < 600 else 150)

    def _load_qq_groups(self):
        selected = self._sorter.selected_number()
        try:
            from toolbox import qq_groups_service as qgs
            rows = qgs.catalog()
        except Exception as exc:  # noqa: BLE001 - 列表读取失败留在页面提示
            self.status_label.setText(f"读取 QQ 群订阅失败：{exc}")
            return
        self._qq_configured = {row.no for row in rows if row.share_url}
        self._qq_sources = {row.no: row.source for row in rows}
        self._reload_subscription_box(rows)
        self._owner_id = "all"
        self._prev_at = ""
        self._groups = []
        self._changes = {}
        for row in rows:
            self._groups.append(fg.FanGroup(
                platform="qqgroup", group_id=row.no, name=row.name,
                member_count=row.member_count, member_limit=row.member_limit, group_no=row.no,
                avatar=row.avatar, avatar_path=row.avatar_path,
                entry_limit=row.status))
            if row.is_new:
                self._changes[row.no] = None
            elif row.change is not None:
                self._changes[row.no] = row.change
        self._fill_qq_table()
        self._sorter.select_number(selected, fallback=True)
        self._on_select()
        self.export_btn.setEnabled(bool(self._groups))
        self.dir_btn.setEnabled(bool(self._groups))
        self.avatar_btn.setEnabled(bool(self._groups))
        self._restored_last = True
        self._cache_loaded_at = time.monotonic()
        self._save_view_prefs("qqgroup")
        self.status_label.setText(
            f"QQ群：共 {len(rows)} 个，已配置分享链接/群号 "
            f"{len(self._qq_configured)} 个；完整资料分享链接免登录，群号需登录")

    def _refresh_qq_view(self):
        if self._platform == "qqgroup" and not self._busy:
            self._load_qq_groups()

    # ---------- 上次查看的平台 / 账号 ----------
    def _load_view_prefs(self):
        try:
            cfg = load_convert_config()
        except Exception:  # noqa: BLE001 - 配置不可读时按默认平台启动
            cfg = {}
        platform = str(cfg.get("fan_groups_last_platform") or "")
        if platform in dict(_PLATFORMS):
            self._saved_platform = platform
        owners = cfg.get("fan_groups_last_owners")
        if isinstance(owners, dict):
            self._saved_owners = {
                key: value for key, value in owners.items()
                if key in dict(_PLATFORMS) and isinstance(value, str) and value
            }

    def _save_view_prefs(self, platform=None, owner_id=None):
        platform = platform or self._platform
        if platform not in dict(_PLATFORMS):
            return
        try:
            cfg = load_convert_config()
            cfg["fan_groups_last_platform"] = platform
            if owner_id:
                owners = dict(self._saved_owners)
                owners[platform] = owner_id
                self._saved_owners = owners
            cfg["fan_groups_last_owners"] = dict(self._saved_owners)
            save_convert_config(cfg)
        except Exception:  # noqa: BLE001 - 记录上次视图失败不影响查询
            pass

    # ---------- 进入页面自动恢复本地快照 ----------
    def session_restored(self):
        # 页面回收后，通用恢复器会屏蔽切换信号并可能带回旧版输入框的内容。
        platform = self.platform_box.currentData()
        if platform != self._platform:
            self._clear()
            self._apply_platform_controls()
            self._reload_subscription_box()
            self._restored_last = False
        if platform == "qqgroup":
            self.input_edit.clear()

    def on_show(self):
        if self._busy:
            return
        if not self._restored_last:
            self._load_cached(self._platform)
        elif time.monotonic() - self._cache_loaded_at > 30:
            self._load_cached(self._platform)

    def _load_cached(self, platform=None):
        """读取上次本地快照并直接展示，不联网、不重新查询。"""
        if self._busy:
            return
        platform = platform or self._platform
        if platform == "qqgroup":
            self._load_qq_groups()
            return
        self._cache_serial += 1
        serial = self._cache_serial

        def work():
            owner_id = self._saved_owners.get(platform, "")
            payload = fg.load_latest(platform, owner_id) if owner_id else None
            if not payload:
                payload = fg.load_recent(platform)
            if not payload:
                return None
            previous = None
            try:
                from toolbox import fan_groups_store as fgs
                history = fgs.read_history_snapshots(
                    payload.get("platform") or platform or "",
                    payload.get("owner_id") or "", limit=2)
                snapshots = history.get("snapshots") or []
                previous = snapshots[1] if len(snapshots) > 1 else None
            except Exception:  # noqa: BLE001 - 变化列读取失败不影响快照展示
                previous = None
            return {"payload": payload, "previous": previous}

        def done(result, err):
            if serial != self._cache_serial or platform != self._platform:
                return
            self._cache_loaded_at = time.monotonic()
            if err:
                if platform is not None:
                    self.status_label.setText(f"读取上次粉丝群数据失败：{err}")
                return
            if not result:
                if platform is not None:
                    self.status_label.setText("暂无上次数据；粘贴主页链接后点「获取更新」")
                return
            payload = result.get("payload") or {}
            got_platform = str(payload.get("platform") or "")
            if got_platform != platform:
                return
            self._apply_cached_payload(payload, previous=result.get("previous"))

        run_bg(work, done, owner=self)

    def _apply_cached_payload(self, payload, *, previous=None):
        platform = str(payload.get("platform") or self._platform)
        owner_id = str(payload.get("owner_id") or "")
        groups = []
        for row in payload.get("groups") or []:
            if not isinstance(row, dict) or not row.get("group_id"):
                continue
            values = {"platform": platform}
            for key in ("group_id", "name", "member_count", "member_limit",
                        "group_no", "owner_uid", "avatar", "avatar_path",
                        "entry_limit", "tags", "notice", "url"):
                if key in row:
                    values[key] = row.get(key)
            groups.append(fg.FanGroup(**values))
        self._owner_id = owner_id
        self._groups = groups
        self._changes = fg.diff_members(groups, previous)
        self._prev_at = (previous or {}).get("fetched_at") or ""
        self._fill_table()
        if groups:
            self.table.selectRow(0)
        self.input_edit.setText(owner_id)
        self.export_btn.setEnabled(bool(groups))
        self.dir_btn.setEnabled(bool(owner_id))
        self.avatar_btn.setEnabled(bool(groups))
        self._restored_last = True
        fetched_at = payload.get("fetched_at") or ""
        suffix = f"（快照 {fetched_at}）" if fetched_at else ""
        self.status_label.setText(
            f"{fg.PLATFORM_LABELS.get(platform, platform)} 已加载上次数据："
            f"{owner_id}，{len(groups)} 个群{suffix}")

    def _set_busy(self, busy: bool, text: str = ""):
        self._busy = busy
        self.platform_box.setEnabled(not busy)
        self.subscription_box.setEnabled(not busy)
        self.query_btn.setEnabled(not busy)
        self.qq_btn.setEnabled(not busy)
        self.add_qq_btn.setEnabled(not busy)
        self.input_edit.setEnabled(not busy)
        self.profile_btn.setEnabled(not busy and bool(self._selected()))
        self.clear_btn.setEnabled(not busy)
        self.history_btn.setEnabled(not busy)
        self.export_btn.setEnabled((not busy) and bool(self._groups))
        self.avatar_btn.setEnabled((not busy) and bool(self._groups))
        self.qq_avatar_btn.setEnabled((not busy) and bool(self._groups))
        if text:
            self.status_label.setText(text)

    def _selected(self) -> fg.FanGroup | None:
        rows = self.table.selectionModel().selectedRows()
        row = rows[0].row() if len(rows) == 1 else -1
        if 0 <= row < len(self._groups):
            return self._groups[row]
        return None

    def _subscription_targets(self):
        try:
            from toolbox import fan_groups_task
            return [item for item in fan_groups_task.load_targets()
                    if item.get("platform") == self._platform]
        except Exception:  # noqa: BLE001 - 订阅列表读取失败不阻断页面
            return []

    def _reload_subscription_box(self, qq_rows=None):
        current = self.subscription_box.currentData()
        if self._platform == 'qqgroup':
            if qq_rows is None:
                return  # 等目录完整读回后再替换选择项，不把加载失败误报为 0 个群。
            subscribed = [row for row in qq_rows if row.share_url]
            with QSignalBlocker(self.subscription_box):
                self.subscription_box.clear()
                self.subscription_box.addItem(f"全部群（{len(subscribed)}）", "")
                for row in subscribed:
                    self.subscription_box.addItem(row.name or row.no, row.no)
                self.subscription_box.setCurrentIndex(max(0, self.subscription_box.findData(current)))
            return
        self.subscription_box.blockSignals(True)
        self.subscription_box.clear()
        targets = self._subscription_targets()
        if not targets:
            self.subscription_box.addItem("暂无订阅", "")
        for item in targets:
            label = str(item.get("name") or item.get("input") or "")
            self.subscription_box.addItem(label, str(item.get("input") or ""))
        index = self.subscription_box.findData(current)
        self.subscription_box.setCurrentIndex(max(0, index))
        self.subscription_box.blockSignals(False)
        value = str(self.subscription_box.currentData() or "")
        if value:
            self.input_edit.setText(value)

    def _on_subscription_change(self, _index):
        value = str(self.subscription_box.currentData() or "")
        if self._platform != "qqgroup" and value:
            self.input_edit.setText(value)

    def _apply_platform_controls(self):
        """启动恢复与手动切换必须使用相同的输入框、按钮和表头。"""
        self._cache_serial += 1
        self._platform = self.platform_box.currentData() or "douyin"
        qq = self._platform == 'qqgroup'
        self._sorter.col, self._sorter.ascending = -1, True
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self._apply_columns()
        self.input_edit.clear()
        self.input_edit.setEchoMode(QLineEdit.Password if qq else QLineEdit.Normal)
        self.input_edit.setPlaceholderText(_PLACEHOLDERS[self._platform])
        self.input_edit.setClearButtonEnabled(qq)
        for button in (self.qq_btn, self.profile_btn, self.add_qq_btn):
            button.setVisible(qq)
        self.profile_btn.setEnabled(False)
        self.clear_btn.setText("重载列表" if qq else "清空")
        self.avatar_btn.setToolTip("更新当前列表的群头像；内容变化时旧头像备份为原文件名bak.扩展名")
        self.history_btn.setToolTip("按下拉选择查看本地人数历史" if qq else "查看输入账号的本地历史；未输入时查看当前结果，无需重新查询")
        if qq:
            with QSignalBlocker(self.subscription_box):
                self.subscription_box.clear()
                self.subscription_box.addItem("正在读取订阅…", "")
        else:
            self.input_edit.setText(_default_owner_url(self._platform))
        self.hint_label.setText(_HINTS[self._platform])
        self._fit_controls()

    def _on_platform_change(self):
        self._apply_platform_controls()
        self._reload_subscription_box()
        self._clear()
        self._save_view_prefs(self._platform)
        if self._platform == "qqgroup":
            self._load_qq_groups()
        else:
            self._load_cached(self._platform)

    def _on_clear_clicked(self):
        if self._platform == "qqgroup":
            if not self._busy:
                self._load_qq_groups()
                self._refresh_task_label()
        else:
            self._clear()

    # ---------- 查询 ----------
    def _on_input_return(self):
        if self._platform == "qqgroup" and self.input_edit.text().strip():
            self._add_qq_target()
        else:
            self._do_query()

    def _add_qq_target(self):
        if self._busy or self._platform != "qqgroup":
            return
        text = self.input_edit.text().strip()
        if not text:
            self.status_label.setText("请输入完整群资料分享链接或群号，再点「添加订阅」")
            self.input_edit.setFocus()
            return
        self._do_qq_query(text)

    def _do_query(self):
        if self._busy:
            return
        selected = str(self.subscription_box.currentData() or "")
        if self._platform == "qqgroup":
            if selected:
                self._do_qq_query(selected, subscribed=True)
                return
            self._do_refresh_qq_counts()
            return
        text = self.input_edit.text().strip()
        target = text if text and text != selected else (selected or text)
        if not target:
            targets = self._subscription_targets()
            if targets:
                target = str(targets[0].get("input") or "")
        if not target:
            self.status_label.setText("请先在订阅列表选择账号，或粘贴主页链接")
            return
        self._do_update_profile(target)

    def _do_update_profile(self, text: str):
        if self._busy:
            return
        platform = self._platform
        self._set_busy(True, "正在获取更新...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            owner_id, groups = fg.fetch_groups(platform, text, progress=prog)
            previous = fg.load_latest(platform, owner_id)
            changes = fg.diff_members(groups, previous)
            snap = fg.save_snapshot(platform, owner_id, groups)
            return (owner_id, groups, changes, (previous or {}).get("fetched_at", ""), snap)

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            owner_id, groups, changes, prev_at, snap = result
            self._owner_id = owner_id
            self._groups = groups
            self._changes = changes
            self._prev_at = prev_at
            self._restored_last = True
            self._cache_loaded_at = time.monotonic()
            self._save_view_prefs(platform, owner_id)
            self._fill_table()
            if groups:
                self.table.selectRow(0)
            self.export_btn.setEnabled(bool(groups))
            self.dir_btn.setEnabled(True)
            self.avatar_btn.setEnabled(bool(groups))
            subscribed, sub_msg = False, ""
            try:
                from toolbox import account_registry as registry
                subscribed, sub_msg = registry.subscribe_fan_groups(platform, owner_id)
            except Exception:  # noqa: BLE001 - 订阅名单写入失败不阻断更新
                pass
            self._refresh_task_label()
            self._reload_subscription_box()
            suffix = ""
            if subscribed:
                suffix = "，已加入定时快照名单"
            elif sub_msg and "已存在" in sub_msg:
                suffix = "，已在定时快照名单里"
            self.status_label.setText(
                f"{fg.PLATFORM_LABELS[platform]} {owner_id}：{len(groups)} 个群"
                f"，快照已保存（{os.path.basename(str(snap))}）" + suffix)
            self.app.toast(f"获取到 {len(groups)} 个群", "success")

        run_bg(work, done)

    def _do_qq_query(self, text: str, *, subscribed=False):
        from toolbox import qq_groups_service as qgs

        self._set_busy(True, "正在读取 QQ 群资料...")

        def done(row, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"刷新失败：{err}" if subscribed else f"添加失败：{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            if not subscribed:
                self.input_edit.clear()
            self._load_qq_groups()
            if row.is_new:
                self._changes[row.no] = None
            elif row.change is not None:
                self._changes[row.no] = row.change
            for index, group in enumerate(self._groups):
                if group.group_id == row.no:
                    self.table.selectRow(index)
                    break
            self._fill_qq_table()
            self._refresh_task_label()
            action = "已刷新" if subscribed else "已保存并订阅"
            self.status_label.setText(f"{action}：{row.name}（{row.member_text} 人）")
            self.app.toast(f"已更新 {row.name}", "success")

        run_bg(lambda: qgs.refresh_one(text) if subscribed else qgs.save_link(text), done, owner=self)

    @staticmethod
    def _avatar_key(path: str):
        if not path:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (os.path.abspath(path), st.st_mtime_ns, st.st_size)

    @staticmethod
    def _icon_from_raster(raster) -> QIcon:
        try:
            image = qimage_from_raster(raster)
            pm = QPixmap.fromImage(image)
            if pm.isNull():
                return QIcon()
            return QIcon(pm.scaled(_AVATAR_SIZE, _AVATAR_SIZE,
                                   Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except Exception:  # noqa: BLE001 - 单张头像失败不能影响表格
            return QIcon()

    def _avatar_state(self, path: str):
        """返回 (已缓存图标, 待加载项)；未命中缓存时不在主线程解码图片。"""
        key = self._avatar_key(path)
        if key is None:
            return QIcon(), None
        if key in self._avatar_cache:
            return (self._avatar_cache[key] or QIcon()), None
        return QIcon(), (key, path)

    def _queue_avatar_loads(self, items):
        added = False
        for key, path in items:
            if key in self._avatar_cache or key in self._avatar_pending:
                continue
            self._avatar_pending.add(key)
            self._avatar_queue.append((key, path))
            added = True
        if added:
            self._start_avatar_worker()

    def _start_avatar_worker(self):
        if self._avatar_worker_active or not self._avatar_queue:
            return
        batch = self._avatar_queue[:]
        self._avatar_queue.clear()
        self._avatar_worker_active = True

        def work():
            for key, path in batch:
                try:
                    raster = image_raster(path, side=_AVATAR_SIZE)
                    post_to_main(self._avatar_ready, key, path, raster, "")
                except ImageSafetyError as exc:
                    post_to_main(
                        self._avatar_ready, key, path, None,
                        getattr(exc, "reason", "decode"))
                except Exception:  # noqa: BLE001 - 解码失败只影响该头像
                    post_to_main(self._avatar_ready, key, path, None, "decode")

        def done(_result, err):
            self._avatar_worker_active = False
            if err:
                for key, _path in batch:
                    self._avatar_pending.discard(key)
            if self._avatar_queue:
                self._start_avatar_worker()

        run_bg(work, done, owner=self)

    def _avatar_ready(self, key, path, raster, reason):
        self._avatar_pending.discard(key)
        if raster is not None:
            icon = self._icon_from_raster(raster)
            self._avatar_cache[key] = icon if not icon.isNull() else None
            self._prune_avatar_cache()
            self._update_avatar_cells(key, icon)
            return
        if reason in ("busy", "timeout", "start"):
            retries = self._avatar_retries.get(key, 0)
            if retries < 3:
                self._avatar_retries[key] = retries + 1
                QTimer.singleShot(
                    300, self,
                    lambda k=key, p=path: self._queue_avatar_loads([(k, p)]))
            else:
                self._avatar_retries.pop(key, None)
            return
        self._avatar_retries.pop(key, None)
        self._avatar_cache[key] = None
        self._update_avatar_cells(key, QIcon())

    def _prune_avatar_cache(self):
        if len(self._avatar_cache) <= 512:
            return
        for stale in list(self._avatar_cache)[:len(self._avatar_cache) - 256]:
            self._avatar_cache.pop(stale, None)

    def _update_avatar_cells(self, key, icon: QIcon):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == key:
                item.setIcon(icon)

    def _fill_table(self):
        self._sorter.attach(self._groups)
        self.table.setRowCount(len(self._groups))
        pending_avatars = []
        for r, g in enumerate(self._groups):
            av = QTableWidgetItem()
            icon, pending = self._avatar_state(g.avatar_path)
            av.setIcon(icon)
            if pending is not None:
                av.setData(Qt.UserRole, pending[0])
                pending_avatars.append(pending)
            av.setToolTip(g.avatar or "无头像")
            self.table.setItem(r, 0, av)
            it = QTableWidgetItem(g.name)
            it.setToolTip(g.name)
            self.table.setItem(r, 1, it)
            self.table.setItem(r, 2, _center(g.group_id))
            self.table.setItem(r, 3, _center(g.group_no or "-"))
            self.table.setItem(r, 4, _center(g.member_text))
            self.table.setItem(r, 5, _center(self._delta_text(g)))
            self.table.setItem(r, 6, _center(g.entry_limit or "-"))
        self._sorter.apply()
        self._queue_avatar_loads(pending_avatars)
        self.export_btn.setEnabled(bool(self._groups))
        self.avatar_btn.setEnabled(bool(self._groups))

    def _fill_qq_table(self):
        self._sorter.attach(self._groups)
        self.table.setRowCount(len(self._groups))
        pending_avatars = []
        for r, g in enumerate(self._groups):
            av = QTableWidgetItem()
            icon, pending = self._avatar_state(g.avatar_path)
            av.setIcon(icon)
            if pending is not None:
                av.setData(Qt.UserRole, pending[0])
                pending_avatars.append(pending)
            av.setToolTip(g.avatar_path or g.avatar or "无头像")
            self.table.setItem(r, 0, av)
            name = QTableWidgetItem(g.name or "-")
            name.setToolTip(g.name or "")
            self.table.setItem(r, 1, name)
            self.table.setItem(r, 2, _center(g.group_no or g.group_id))
            member = _center(g.member_text)
            if g.member_count is not None:
                member.setData(table_sort.SORT_KEY_ROLE, g.member_count)
            self.table.setItem(r, 3, member)
            delta = _center(self._delta_text(g))
            if g.group_id in self._changes and self._changes[g.group_id] is not None:
                delta.setData(table_sort.SORT_KEY_ROLE, self._changes[g.group_id])
            self.table.setItem(r, 4, delta)
            status = _center(g.entry_limit or "-")
            status.setToolTip(g.entry_limit or "")
            self.table.setItem(r, 5, status)
            source = self._qq_sources.get(g.group_id, "")
            if source == "share":
                link_text = "分享链接"
                tip = "已保存完整群资料分享链接，刷新无需登录（不显示链接内容）"
            elif source == "login":
                link_text = "登录查询"
                tip = "已按群号订阅，刷新需要登录"
            else:
                link_text = "未配置"
                tip = "粘贴该群完整资料分享链接（免登录）或群号（需登录）"
            link = _center(link_text)
            link.setToolTip(tip)
            self.table.setItem(r, 6, link)
        self._sorter.apply()
        self._queue_avatar_loads(pending_avatars)
        self.export_btn.setEnabled(bool(self._groups))
        self.avatar_btn.setEnabled(bool(self._groups))

    def _delta_text(self, g: fg.FanGroup) -> str:
        if g.member_count is None:      # 平台未返回人数或本次读取失败
            return "-"
        if g.group_id not in self._changes:
            return "-"
        d = self._changes[g.group_id]
        if d is None:
            return "新"
        if d > 0:
            return f"+{d}"
        return str(d)

    # ---------- 详情 ----------
    def _open_history(self, _checked=False, *, from_selection=False):
        if self._busy:
            return
        from toolbox import fan_groups_history as history
        from gui_qt.pages.fan_groups_history_dialog import FanGroupHistoryDialog

        group = self._selected()
        text = self.input_edit.text().strip()
        default_group = group.group_id if from_selection and group is not None else ""
        if self._platform == "qqgroup":
            if from_selection and group is not None:
                owner_id = group.group_id
            else:
                owner_id = str(self.subscription_box.currentData() or "all")
                default_group = "" if owner_id == "all" else owner_id
        else:
            owner_id = self._owner_id
            if not from_selection and text:
                try:
                    input_owner = history.resolve_owner(self._platform, text)
                except ValueError:
                    self.status_label.setText("输入内容无法识别，请检查主页链接或编号后再查看历史")
                    return
                if input_owner != owner_id:
                    group = None
                owner_id = input_owner
            elif not owner_id:
                try:
                    owner_id = history.resolve_owner(self._platform, text)
                except ValueError:
                    self.status_label.setText("请先输入主页链接或 UID，再查看本地历史")
                    return
        key = (self._platform, owner_id)
        dialog = self._history_dialogs.get(key)
        if dialog is None:
            dialog = FanGroupHistoryDialog(
                self, self._platform, owner_id, default_group)
            self._history_dialogs[key] = dialog
            dialog.destroyed.connect(lambda _obj=None, target=key: self._history_dialogs.pop(target, None))
        else:
            dialog.select_group(default_group)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _on_select(self):
        g = self._selected()
        self.profile_btn.setEnabled(bool(g) and not self._busy)
        if not g:
            self.detail.clear()
            return
        lines = [
            f"平台：{fg.PLATFORM_LABELS.get(g.platform, g.platform)}",
            f"群名：{g.name or '-'}",
        ]
        if g.platform != "qqgroup":
            lines.append(f"群ID：{g.group_id or '-'}")
        if g.group_no:
            lines.append(f"群号：{g.group_no}")
        lines.append(f"人数：{g.member_text}")
        delta = self._delta_text(g)
        if delta != "-":
            cmp_at = f"（对比 {self._prev_at}）" if self._prev_at else ""
            lines.append(f"人数变化：{delta} {cmp_at}".strip())
        if g.entry_limit:
            label = "状态" if g.platform == "qqgroup" else "进群条件"
            lines.append(f"{label}：{g.entry_limit}")
        if g.tags:
            lines.append(f"标签：{g.tags}")
        if g.owner_uid:
            lines.append(f"群主UID：{g.owner_uid}")
        if g.avatar:
            local = g.avatar_path if g.avatar_path and os.path.exists(g.avatar_path) else ""
            lines.append(f"头像：{local or '未下载'}（双击行打开）")
            lines.append(f"头像链接：{g.avatar}")
        if g.notice:
            lines.append(f"公告/简介：{g.notice}")
        if g.url:
            lines.append(f"群链接：{g.url}")
        self.detail.setPlainText("\n".join(lines))

    def _open_avatar(self, row: int, _col: int):
        if not (0 <= row < len(self._groups)):
            return
        g = self._groups[row]
        if g.avatar_path and os.path.exists(g.avatar_path):
            try:
                os.startfile(g.avatar_path)
                return
            except Exception:
                pass
        if g.avatar:
            QDesktopServices.openUrl(QUrl(g.avatar))
        else:
            self.app.toast("该群没有头像", "info")

    # ---------- 头像 ----------
    def _do_refresh_avatars(self):
        if self._platform == "qqgroup":
            self._do_download_qq_avatars()
            return
        if not self._groups or self._busy:
            return
        platform, owner_id = self._platform, self._owner_id
        groups = list(self._groups)
        self._set_busy(True, "正在获取群头像...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            ok, total = fg.download_avatars(platform, owner_id, groups, progress=prog, force=False)
            return ok, total

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"头像下载失败：{err}")
                self.app.toast(f"头像下载失败：{err}", "warning")
                return
            ok, total = result
            self._fill_table()
            self.status_label.setText(f"群头像已更新：{ok}/{total}")
            self.app.toast(f"群头像 {ok}/{total}", "success")

        run_bg(work, done)

    def _do_download_qq_avatars(self):
        """QQ群模式：一键下载全部已订阅群的头像（已有文件复用，不覆盖）。"""
        if self._busy:
            return
        if not self._qq_configured:
            self.status_label.setText("还没有订阅的群；先在「QQ群 → 订阅列表」按群号订阅")
            return
        from toolbox import qq_groups_service as qgs

        self._set_busy(True, "正在下载群头像...")

        def progress(index, total, label):
            post_to_main(self.status_label.setText,
                         f"正在下载头像 {index}/{total}：{label}")

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"下载头像失败：{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            self._load_qq_groups()
            if result["errors"]:
                self.status_label.setText(
                    f"已下载 {result['ok']}/{result['total']} 个头像，"
                    f"失败 {len(result['errors'])} 个")
            else:
                self.status_label.setText(
                    f"已下载 {result['ok']}/{result['total']} 个群头像")
            self.app.toast("群头像已下载", "success")

        run_bg(lambda: qgs.refresh_avatars(force=False, progress=progress),
               done, owner=self)

    def _do_refresh_qq_counts(self):
        if not self._groups or self._busy:
            return
        if not self._qq_configured:
            self.status_label.setText(
                "还没有订阅的群，可粘贴完整资料分享链接（免登录）或群号（需登录）订阅。")
            return
        from toolbox import qq_groups_service as qgs

        self._set_busy(True, "正在刷新 QQ 群人数...")

        def progress(index, total, label):
            post_to_main(self.status_label.setText,
                         f"正在刷新 {index}/{total}：{label}")

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"刷新失败：{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            self._load_qq_groups()
            for row in result["results"]:
                self._changes[row.no] = None if row.is_new else row.change
            self._fill_qq_table()
            errors = result["errors"]
            if errors:
                self.status_label.setText(
                    f"已刷新 {result['ok']}/{result['total']} 个群，"
                    f"失败 {len(errors)} 个：{errors[0][1]}")
            else:
                self.status_label.setText(
                    f"QQ群人数已刷新：{result['ok']}/{result['total']}")
            self.app.toast(self.status_label.text(), "warning" if errors else "success")

        run_bg(lambda: qgs.refresh_all(progress=progress), done, owner=self)

    # ---------- 导出 / 复制 ----------
    def _do_export(self):
        if not self._groups or self._busy:
            return
        platform, owner_id = self._platform, self._owner_id
        groups = list(self._groups)
        changes = dict(self._changes)
        self._set_busy(True, "正在导出 Excel...")

        def work():
            return fg.export_xlsx(platform, owner_id, groups, changes)

        def done(path, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"导出失败：{err}")
                self.app.toast(f"导出失败：{err}", "warning")
                return
            self.status_label.setText(f"已导出：{path}")
            self.app.toast(f"已导出 {os.path.basename(str(path))}", "success")

        run_bg(work, done)

    def _open_dir(self):
        # QQ群是一群一目录：优先打开选中群的目录（历史快照、头像都在里面）
        if self._platform == "qqgroup":
            g = self._selected()
            if g is not None and g.group_id:
                path = fg.group_dir("qqgroup", g.group_id, create=False)
                if path.exists():
                    try:
                        os.startfile(str(path))
                        return
                    except OSError:
                        pass
            path = fg.group_dir("qqgroup", "all", create=False)
            if path.exists():
                os.startfile(str(path))
                self.app.toast("单个群的历史快照在 download/粉丝群/QQ群/<群号>/", "info")
            else:
                self.app.toast("还没有快照（先订阅并刷新一次人数）", "info")
            return
        if not self._owner_id:
            return
        try:
            os.startfile(str(fg.group_dir(self._platform, self._owner_id)))
        except Exception:
            self.app.toast("保存目录尚未创建（先完成一次查询）", "info")

    def _show_table_menu(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        row, column = index.row(), index.column()
        self.table.setCurrentCell(row, column)
        item = self.table.item(row, column)
        cell_text = item.text() if column != 0 and item is not None else ""
        # 只复制表格文字，不从头像提示或隐藏数据中取路径、链接等内容。
        row_values = [
            self.table.item(row, col).text()
            if self.table.item(row, col) is not None else ""
            for col in range(1, self.table.columnCount())
        ]
        menu = QMenu(self.table)
        copy_cell = menu.addAction("复制单元格")
        copy_cell.setEnabled(bool(cell_text))
        copy_row = menu.addAction("复制整行")
        copy_row.setEnabled(any(row_values))
        menu.addSeparator()
        view_history = menu.addAction("查看历史…")
        view_history.setEnabled(not self._busy)
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if action == view_history and view_history.isEnabled():
            self._open_history(from_selection=True)
            return
        if action == copy_cell and copy_cell.isEnabled():
            text, message = cell_text, "单元格已复制"
        elif action == copy_row and copy_row.isEnabled():
            output = StringIO()
            csv.writer(output, delimiter="\t").writerow(row_values)
            text, message = output.getvalue().removesuffix("\r\n"), "整行已复制"
        else:
            return
        QGuiApplication.clipboard().setText(text)
        self.app.toast(message, "success")

    def _clear(self):
        if self._busy:
            return
        self._owner_id = ""
        self._groups = []
        self._changes = {}
        self._prev_at = ""
        self._qq_configured = set()
        self._qq_sources = {}
        self.table.setRowCount(0)
        self.detail.clear()
        self.export_btn.setEnabled(False)
        self.avatar_btn.setEnabled(False)
        self.dir_btn.setEnabled(False)
        self.status_label.setText("选平台 → 粘贴主页链接 → 查询")

"""粉丝群查询页（PySide6）：抖音 / 微博 / B站 / QQ群 公开群资料与人数。

- 顶部选平台 + 输入框 + 查看历史 / 获取更新；所有平台共用同一布局和主表
- 表格首列为「启用」勾选框（原生 CheckStateRole），取消勾选后停止获取该群资料，
  历史保留；定时快照勾选平台在「任务 → 粉丝群快照」设置
- 表格列：启用 / 头像 / 群名 / 群ID / 群号 / 人数 / 人数变化 / 进群条件
- 「下载群头像」把群头像下载到 download/粉丝群/<平台>/<UID>/头像/，
  头像列显示缩略图，双击头像列打开原图，双击非头像列打开人数历史
  （QQ 群打开群资料与人数历史，抖音 / 微博 / B站打开本地人数历史）
- 每次查询自动存快照，并与上次快照对比人数
- 导出 Excel / 打开保存目录 / 右键复制单元格或整行文字

平台差异：
- 抖音：需要登录态；可列 UP 主全部公开粉丝群（含 VIP 群）与人数
- 微博：需要登录态；可列用户全部公开粉丝群（含群号/人数/上限）
- B站：需要登录态；网页端只返回当前账号已加入的应援团，无法列 UP 全部群
- QQ群：每个群需单独完整资料分享链接（免登录）或群号（需登录）；停用后不再请求该群
"""

from __future__ import annotations

import csv
import os
import threading
import time
from io import StringIO

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QMessageBox, QProgressBar, QPushButton, QSizePolicy, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout,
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

_PLACEHOLDERS = {
    "douyin": "主页链接或 sec_uid",
    "weibo": "主页链接或 UID",
    "bilibili": "主页链接或 UID",
    "qqgroup": "群资料分享链接或群号（留空刷新全部）",
}

_INPUT_TIPS = {
    "douyin": "粘贴抖音主页链接或 sec_uid，点「获取更新」读取公开粉丝群",
    "weibo": "粘贴微博主页链接或 UID，点「获取更新」读取公开粉丝群",
    "bilibili": "粘贴 B站主页链接或 UID，点「获取更新」读取已加入的应援团",
    "qqgroup": "粘贴完整群资料分享链接（免登录）或群号（需登录）添加或更新订阅；留空点「获取更新」刷新全部启用群",
}

_COLUMNS = ["启用", "头像", "群名", "群ID", "群号", "人数", "变化", "进群条件"]
_QQ_COLUMNS = ["启用", "头像", "群名", "群号", "人数", "变化", "状态", "来源"]
_CHECK_COLUMN = 0
_AVATAR_COLUMN = 1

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
        self._qq_cancel: threading.Event | None = None
        self._qq_configured: set[str] = set()
        self._qq_sources: dict[str, str] = {}
        self._qq_share_links: dict[str, str] = {}
        self._qq_rows: dict[str, object] = {}
        self._disabled_groups: set[str] = set()
        self._state_error = ""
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

        self.input_edit = QLineEdit()
        self.input_edit.setClearButtonEnabled(True)
        self.input_edit.returnPressed.connect(self._on_input_return)
        row.addWidget(self.input_edit, 1)

        self.history_btn = QPushButton("查看历史")
        self.history_btn.setToolTip("查看本地人数历史（右键群行可直达该群）")
        self.history_btn.clicked.connect(self._open_history)
        row.addWidget(self.history_btn)

        self.query_btn = QPushButton("获取更新")
        self.query_btn.setProperty("variant", "primary")
        self.query_btn.setToolTip("读取输入内容并获取更新；QQ 群留空刷新全部启用群")
        self.query_btn.clicked.connect(self._do_query)
        row.addWidget(self.query_btn)
        tv.addLayout(row)

        row2 = QHBoxLayout()
        self.export_btn = QPushButton("导出 Excel")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._do_export)
        row2.addWidget(self.export_btn)

        self.avatar_btn = QPushButton("下载群头像")
        self.avatar_btn.setToolTip("下载已启用群的群头像（已有文件复用；停用群跳过）")
        self.avatar_btn.setEnabled(False)
        self.avatar_btn.clicked.connect(self._do_refresh_avatars)
        row2.addWidget(self.avatar_btn)

        self.dir_btn = QPushButton("打开保存目录")
        self.dir_btn.setEnabled(False)
        self.dir_btn.clicked.connect(self._open_dir)
        row2.addWidget(self.dir_btn)

        self.clear_btn = QPushButton("清空")
        self.clear_btn.setToolTip("清空当前列表和详情，不删除本地记录")
        self.clear_btn.clicked.connect(self._on_clear_clicked)
        row2.addWidget(self.clear_btn)

        # QQ 群专属操作只在表格右键菜单提供，工具条四个平台保持一致。
        self.qq_menu = QMenu("QQ群操作", self)
        qq_menu = self.qq_menu
        self.qq_bulk_action = qq_menu.addAction("批量导入订阅…")
        self.qq_bulk_action.triggered.connect(self._qq_bulk_import)
        self.qq_copy_link_action = qq_menu.addAction("复制分享链接")
        self.qq_copy_link_action.triggered.connect(self._qq_copy_share_link)
        self.qq_refresh_one_action = qq_menu.addAction("刷新此群")
        self.qq_refresh_one_action.triggered.connect(self._qq_refresh_selected)
        self.qq_edit_action = qq_menu.addAction("编辑订阅来源…")
        self.qq_edit_action.triggered.connect(self._qq_edit_source)
        self.qq_unsubscribe_action = qq_menu.addAction("取消订阅…")
        self.qq_unsubscribe_action.triggered.connect(self._qq_unsubscribe)
        qq_menu.addSeparator()
        self.qq_login_all_action = qq_menu.addAction("按群号订阅全部（需登录）")
        self.qq_login_all_action.triggered.connect(self._qq_subscribe_catalog_by_login)
        self.qq_reavatar_action = qq_menu.addAction("重下群头像（覆盖已有）")
        self.qq_reavatar_action.triggered.connect(self._do_reavatar_qq_groups)
        qq_menu.aboutToShow.connect(self._update_qq_menu)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setVisible(False)
        self.stop_btn.clicked.connect(self._stop_qq_task)
        row2.addWidget(self.stop_btn)
        row2.addStretch(1)
        tv.addLayout(row2)
        self.task_label = QLabel("")
        self.task_label.setTextFormat(Qt.PlainText)
        self.task_label.setProperty("role", "caption")
        self.task_label.setWordWrap(False)
        self.task_label.setMinimumWidth(0)
        self.task_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        tv.addWidget(self.task_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(4)
        self.progress_bar.hide()
        tv.addWidget(self.progress_bar)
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
        self.table.horizontalHeader().setSectionResizeMode(_CHECK_COLUMN, QHeaderView.Fixed)
        self.table.setColumnWidth(_CHECK_COLUMN, 36)
        self.table.horizontalHeader().setSectionResizeMode(_AVATAR_COLUMN, QHeaderView.Fixed)
        self.table.setColumnWidth(_AVATAR_COLUMN, _AVATAR_SIZE + 14)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_menu)
        # 表头点击排序（启用勾选列与头像列不参与）；行号与 self._groups 下标一致，走记录模式
        self._sorter = GroupTableSort(self.table, 3, skip_columns=(0, 1))
        layout.addWidget(self.table, 1)

        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("选中一行查看详情；双击打开人数历史")
        self.detail.setFixedHeight(150)
        layout.addWidget(self.detail)

        self.status_label = QLabel("选择平台后获取更新")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.status_label)
        if self._saved_platform:
            with QSignalBlocker(self.platform_box):
                self.platform_box.setCurrentIndex(self.platform_box.findData(self._saved_platform))
        self._apply_platform_controls()

    # ---------- 状态 ----------
    def _refresh_task_label(self):
        try:
            from toolbox import fan_groups_task as fgt
            from toolbox import fan_groups_control as control
            from toolbox.task_center import get_fangroups_platforms
            targets = fgt.load_targets()
            platforms = get_fangroups_platforms()
            disabled = control.load_disabled_groups()
        except Exception as exc:
            self.task_label.setText("定时快照：状态读取失败")
            self.task_label.setToolTip(str(exc))
            return
        labels = [fg.PLATFORM_LABELS.get(key, key) for key in platforms]
        platform_text = " / ".join(labels)
        qq_count = sum(1 for t in targets if t.get("platform") == "qqgroup")
        account_count = len(targets) - qq_count
        qq_nos = set()
        for target in targets:
            if target.get("platform") == "qqgroup":
                try:
                    qq_nos.add(fg.extract_qq_group_no(target.get("input", "")))
                except ValueError:
                    pass
        qq_disabled = sum(1 for p, _o, gid in disabled
                          if p == "qqgroup" and gid in qq_nos)
        other_disabled = sum(1 for p, _o, _gid in disabled if p != "qqgroup")
        disabled_total = qq_disabled + other_disabled
        parts = []
        if account_count:
            parts.append(f"{account_count} 个账号")
        if qq_count:
            parts.append(f"{qq_count} 个 QQ 群")
        if parts:
            summary = " · ".join(parts)
            disabled_text = f" · 停用 {disabled_total}" if disabled_total else ""
            self.task_label.setText(f"定时快照：{platform_text}｜{summary}{disabled_text}")
            tips = [f"抓取平台：{'、'.join(labels)}", f"已订阅：{summary}"]
            if disabled_total:
                tips.append(f"已停用：{disabled_total} 个（不获取资料，历史保留）")
            tips.append("设置入口：任务 → 粉丝群快照；账号名单：账号与登录 → 粉丝群快照")
            tips.append("表格首列「启用」可停用或恢复单个群")
            self.task_label.setToolTip("\n".join(tips))
        else:
            self.task_label.setText(f"定时快照：{platform_text}｜暂无订阅")
            self.task_label.setToolTip(
                "设置入口：任务 → 粉丝群快照\n"
                "查询成功后账号自动加入订阅；QQ 群在页面粘贴分享链接或群号添加")

    def _open_qq_detail(self, group: fg.FanGroup):
        if group is None or group.platform != "qqgroup":
            return
        from gui_qt.pages.qq_groups_dialog import QQGroupDetailDialog
        dialog = QQGroupDetailDialog(self, group.group_id, name=group.name or group.group_id)
        dialog.finished.connect(lambda _result: self._refresh_qq_view())
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _on_row_double_clicked(self, row: int, column: int):
        if column == _CHECK_COLUMN or not (0 <= row < len(self._groups)):
            return
        if column == _AVATAR_COLUMN:
            self._open_avatar(row, column)
            return
        if self._platform == "qqgroup":
            self._open_qq_detail(self._groups[row])
            return
        self.table.selectRow(row)
        self._open_history(from_selection=True)

    def _apply_columns(self):
        if self._platform == "qqgroup":
            headers = _QQ_COLUMNS
            widths = ((3, 92), (4, 62), (5, 52), (6, 150), (7, 72))
        else:
            headers = _COLUMNS
            widths = ((3, 130), (4, 72), (5, 66), (6, 48), (7, 110))
        self.table.setHorizontalHeaderLabels(headers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(_CHECK_COLUMN, QHeaderView.Fixed)
        self.table.setColumnWidth(_CHECK_COLUMN, 36)
        header.setSectionResizeMode(_AVATAR_COLUMN, QHeaderView.Fixed)
        self.table.setColumnWidth(_AVATAR_COLUMN, _AVATAR_SIZE + 14)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        for index, width in widths:
            header.setSectionResizeMode(index, QHeaderView.Interactive)
            self.table.setColumnWidth(index, width)
        header_item = self.table.horizontalHeaderItem(_CHECK_COLUMN)
        if header_item is not None:
            header_item.setToolTip("启用：取消勾选后停止获取该群资料，历史保留")
        configure_table_columns(
            self.table,
            fixed={_CHECK_COLUMN: 36, _AVATAR_COLUMN: _AVATAR_SIZE + 14},
            stretch=(2,),
            minimums=({2: 118, 3: 84, 4: 56, 5: 46, 6: 92, 7: 64}
                      if self._platform == "qqgroup" else
                      {2: 118, 3: 92, 4: 56, 5: 50, 6: 44, 7: 88}))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_controls()

    def _fit_controls(self):
        self.input_edit.setPlaceholderText(_PLACEHOLDERS[self._platform])
        self.detail.setFixedHeight(92 if self.height() < 600 else 150)

    def _reload_disabled_state(self, platform: str, owner_id: str):
        """读取当前平台/账号的停用群集合；失败时保留错误提示并拒绝切换。"""
        from toolbox import fan_groups_control as control
        owner = "" if platform == "qqgroup" else str(owner_id or "")
        try:
            self._disabled_groups = control.disabled_group_ids(platform, owner)
            self._state_error = ""
        except Exception as exc:  # noqa: BLE001 - 状态损坏时在页面明确提示
            self._disabled_groups = set()
            self._state_error = str(exc) or "群启停状态读取失败"

    def _state_status_suffix(self, groups) -> str:
        if self._state_error:
            return f"；群启停状态读取失败：{self._state_error}"
        present = sum(1 for g in groups if g.group_id in self._disabled_groups)
        if not present:
            return "；全部启用"
        return f"；启用 {len(groups) - present} · 停用 {present}"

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
        self._qq_share_links = {row.no: row.share_url for row in rows if row.share_url}
        self._qq_rows = {row.no: row for row in rows}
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
        self._reload_disabled_state("qqgroup", "")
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
            f"QQ群：共 {len(rows)} 个 · 已订阅 {len(self._qq_configured)} 个"
            f"{self._state_status_suffix(self._groups)}")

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
        self._reload_disabled_state(platform, owner_id)
        self._fill_table()
        if groups:
            self.table.selectRow(0)
        self.input_edit.setText(owner_id)
        self.export_btn.setEnabled(bool(groups))
        self.dir_btn.setEnabled(bool(owner_id))
        self.avatar_btn.setEnabled(bool(groups))
        self._restored_last = True
        fetched_at = payload.get("fetched_at") or ""
        snap_text = f"快照 {fetched_at}" if fetched_at else "无快照时间"
        self.status_label.setText(
            f"{fg.PLATFORM_LABELS.get(platform, platform)}：{len(groups)} 个群 · "
            f"{snap_text}{self._state_status_suffix(groups)}")

    def _set_busy(self, busy: bool, text: str = ""):
        self._busy = busy
        self.status_label.setToolTip("")
        self.platform_box.setEnabled(not busy)
        self.query_btn.setEnabled(not busy)
        self.input_edit.setEnabled(not busy)
        self.clear_btn.setEnabled(not busy)
        self.history_btn.setEnabled(not busy)
        self.export_btn.setEnabled((not busy) and bool(self._groups))
        self.avatar_btn.setEnabled((not busy) and bool(self._groups))
        self.stop_btn.setVisible(busy and self._qq_cancel is not None)
        self.stop_btn.setEnabled(busy and self._qq_cancel is not None)
        self.progress_bar.setVisible(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
        if not busy:
            self._qq_cancel = None
        if text:
            self.status_label.setText(text)

    def _set_task_progress(self, index: int, total: int, label: str, prefix: str):
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(min(index, total))
        suffix = f"：{label}" if label else ""
        self.status_label.setText(f"{prefix} {index}/{total}{suffix}")

    def _selected(self) -> fg.FanGroup | None:
        rows = self.table.selectionModel().selectedRows()
        row = rows[0].row() if len(rows) == 1 else -1
        if 0 <= row < len(self._groups):
            return self._groups[row]
        return None

    def _apply_platform_controls(self):
        """启动恢复与手动切换必须使用相同的输入框、按钮和表头。"""
        self._cache_serial += 1
        self._platform = self.platform_box.currentData() or "douyin"
        qq = self._platform == 'qqgroup'
        self._sorter.col, self._sorter.ascending = -1, True
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self._apply_columns()
        self.input_edit.clear()
        self.input_edit.setEchoMode(QLineEdit.Normal)
        self.input_edit.setPlaceholderText(_PLACEHOLDERS[self._platform])
        self.input_edit.setToolTip(_INPUT_TIPS[self._platform])
        self.avatar_btn.setText("下载群头像")
        self.avatar_btn.setToolTip("下载已启用群的群头像（已有文件复用；停用群跳过）")
        self.history_btn.setToolTip(
            "查看全部 QQ 群人数历史（双击群行可直达该群）" if qq
            else "查看输入账号的本地历史（双击群行可直达该群）")
        self.query_btn.setToolTip(
            "输入框有群号或分享链接时添加/更新该群；留空刷新全部启用群" if qq
            else "读取输入框的主页链接或 UID 并获取群资料")
        self.detail.setPlaceholderText(
            "选中一行查看详情；双击打开群资料与人数历史" if qq
            else "选中一行查看详情；双击打开人数历史")
        if not qq:
            self.input_edit.setText(_default_owner_url(self._platform))
        self._fit_controls()

    def _on_platform_change(self):
        self._apply_platform_controls()
        self._clear()
        self._save_view_prefs(self._platform)
        if self._platform == "qqgroup":
            self._load_qq_groups()
        else:
            self._load_cached(self._platform)

    def _on_clear_clicked(self):
        self._clear()

    # ---------- 查询 ----------
    def _on_input_return(self):
        self._do_query()

    def _do_query(self):
        if self._busy:
            return
        text = self.input_edit.text().strip()
        if self._platform == "qqgroup":
            if text:
                self._do_qq_query(text)
            elif not self._groups:
                self._load_qq_groups()
                self._refresh_task_label()
            else:
                self._do_refresh_qq_counts()
            return
        if not text:
            self.status_label.setText("请粘贴主页链接或 UID")
            self.input_edit.setFocus()
            return
        self._do_update_profile(text)

    def _do_update_profile(self, text: str):
        if self._busy:
            return
        platform = self._platform
        self._set_busy(True, "正在获取更新...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            from toolbox import fan_groups_control as control
            owner_id, groups = fg.fetch_groups(platform, text, progress=prog)
            previous = fg.load_latest(platform, owner_id)
            groups, skipped_ids = control.merge_disabled_groups(
                platform, owner_id, groups, previous)
            changes = fg.diff_members(groups, previous)
            for group_id in skipped_ids:
                changes.pop(group_id, None)
            snap = fg.save_snapshot(platform, owner_id, groups)
            return (owner_id, groups, changes, (previous or {}).get("fetched_at", ""),
                    snap, skipped_ids)

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            owner_id, groups, changes, prev_at, snap, skipped_ids = result
            self._owner_id = owner_id
            self._groups = groups
            self._changes = changes
            self._prev_at = prev_at
            self._restored_last = True
            self._cache_loaded_at = time.monotonic()
            self._save_view_prefs(platform, owner_id)
            self._reload_disabled_state(platform, owner_id)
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
            suffix = ""
            if subscribed:
                suffix = " · 已加入定时快照"
            elif sub_msg and "已存在" in sub_msg:
                suffix = " · 已在定时快照"
            skipped_text = f" · 跳过停用 {len(skipped_ids)}" if skipped_ids else ""
            self.status_label.setText(
                f"{fg.PLATFORM_LABELS[platform]}：{owner_id} · {len(groups)} 群"
                f"{skipped_text}{suffix}")
            tip = f"快照已保存：{os.path.basename(str(snap))}"
            if skipped_ids:
                tip += f"\n跳过 {len(skipped_ids)} 个停用群（保留上次资料）"
            self.status_label.setToolTip(tip)
            self.app.toast(f"获取到 {len(groups)} 个群", "success")

        run_bg(work, done)

    def _do_qq_query(self, text: str, *, subscribed=False):
        from toolbox import qq_groups_service as qgs

        self._qq_cancel = None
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

    def _check_item(self, group: fg.FanGroup) -> QTableWidgetItem:
        item = QTableWidgetItem("")
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
        enabled = group.group_id not in self._disabled_groups
        item.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
        item.setTextAlignment(Qt.AlignCenter)
        item.setData(Qt.UserRole, group.group_id)
        if self._state_error:
            item.setToolTip(f"群启停状态读取失败：{self._state_error}")
        elif enabled:
            item.setToolTip("已启用：会获取该群资料；取消勾选后停止获取，历史保留")
        else:
            item.setToolTip("已停用：不获取该群资料，历史保留；勾选后恢复")
        return item

    def _set_check_state_quietly(self, item: QTableWidgetItem, enabled: bool):
        with QSignalBlocker(self.table):
            item.setCheckState(Qt.Checked if enabled else Qt.Unchecked)

    def _on_item_changed(self, item: QTableWidgetItem):
        if item is None or item.column() != _CHECK_COLUMN:
            return
        row = item.row()
        if not (0 <= row < len(self._groups)):
            return
        group = self._groups[row]
        if item.data(Qt.UserRole) != group.group_id:
            return
        enabled = item.checkState() == Qt.Checked
        should_enabled = group.group_id not in self._disabled_groups
        if self._busy:
            self._set_check_state_quietly(item, should_enabled)
            self.status_label.setText("当前正在处理，请完成后再修改群的启用状态")
            return
        if self._state_error:
            self._set_check_state_quietly(item, should_enabled)
            self.status_label.setText(f"群启停状态读取失败：{self._state_error}")
            return
        platform = self._platform
        owner_id = "" if platform == "qqgroup" else self._owner_id
        try:
            from toolbox import fan_groups_control as control
            control.set_group_enabled(platform, owner_id, group.group_id, enabled)
        except Exception as exc:  # noqa: BLE001 - 保存失败恢复原勾选状态
            self._set_check_state_quietly(item, should_enabled)
            self.status_label.setText(f"保存群启停状态失败：{exc}")
            self.app.toast(str(exc)[:80], "warning")
            return
        if enabled:
            self._disabled_groups.discard(group.group_id)
            message = f"已启用「{group.name or group.group_id}」：后续获取更新和定时快照会包含该群资料"
        else:
            self._disabled_groups.add(group.group_id)
            message = (f"已停用「{group.name or group.group_id}」：后续获取更新和定时快照"
                       "将跳过该群，历史保留")
        self._refresh_task_label()
        self.status_label.setText(message)
        self._on_select()

    def _fill_table(self):
        with QSignalBlocker(self.table):
            self._sorter.attach(self._groups)
            self.table.setRowCount(len(self._groups))
            pending_avatars = []
            for r, g in enumerate(self._groups):
                self.table.setItem(r, _CHECK_COLUMN, self._check_item(g))
                av = QTableWidgetItem()
                icon, pending = self._avatar_state(g.avatar_path)
                av.setIcon(icon)
                if pending is not None:
                    av.setData(Qt.UserRole, pending[0])
                    pending_avatars.append(pending)
                av.setToolTip(g.avatar or "无头像")
                self.table.setItem(r, _AVATAR_COLUMN, av)
                it = QTableWidgetItem(g.name)
                it.setToolTip(g.name)
                self.table.setItem(r, 2, it)
                self.table.setItem(r, 3, _center(g.group_id))
                self.table.setItem(r, 4, _center(g.group_no or "-"))
                self.table.setItem(r, 5, _center(g.member_text))
                self.table.setItem(r, 6, _center(self._delta_text(g)))
                self.table.setItem(r, 7, _center(g.entry_limit or "-"))
            self._sorter.apply()
        self._queue_avatar_loads(pending_avatars)
        self.export_btn.setEnabled(bool(self._groups))
        self.avatar_btn.setEnabled(bool(self._groups))

    def _fill_qq_table(self):
        with QSignalBlocker(self.table):
            self._sorter.attach(self._groups)
            self.table.setRowCount(len(self._groups))
            pending_avatars = []
            for r, g in enumerate(self._groups):
                self.table.setItem(r, _CHECK_COLUMN, self._check_item(g))
                av = QTableWidgetItem()
                icon, pending = self._avatar_state(g.avatar_path)
                av.setIcon(icon)
                if pending is not None:
                    av.setData(Qt.UserRole, pending[0])
                    pending_avatars.append(pending)
                av.setToolTip(g.avatar_path or g.avatar or "无头像")
                self.table.setItem(r, _AVATAR_COLUMN, av)
                name = QTableWidgetItem(g.name or "-")
                name.setToolTip(g.name or "")
                self.table.setItem(r, 2, name)
                self.table.setItem(r, 3, _center(g.group_no or g.group_id))
                member = _center(g.member_text)
                if g.member_count is not None:
                    member.setData(table_sort.SORT_KEY_ROLE, g.member_count)
                self.table.setItem(r, 4, member)
                delta = _center(self._delta_text(g))
                if g.group_id in self._changes and self._changes[g.group_id] is not None:
                    delta.setData(table_sort.SORT_KEY_ROLE, self._changes[g.group_id])
                self.table.setItem(r, 5, delta)
                status = _center(g.entry_limit or "-")
                status.setToolTip(g.entry_limit or "")
                self.table.setItem(r, 6, status)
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
                self.table.setItem(r, 7, link)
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
                owner_id = "all"
                default_group = ""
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
        if self._state_error:
            lines.append(f"群启停：状态读取失败（{self._state_error}）")
        elif g.group_id in self._disabled_groups:
            lines.append("群启停：已停用（不获取该群资料，历史保留）")
        else:
            lines.append("群启停：已启用")
        if g.tags:
            lines.append(f"标签：{g.tags}")
        if g.owner_uid:
            lines.append(f"群主UID：{g.owner_uid}")
        if g.avatar:
            local = g.avatar_path if g.avatar_path and os.path.exists(g.avatar_path) else ""
            open_tip = "双击头像打开"
            lines.append(f"头像：{local or '未下载'}（{open_tip}）")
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
        self._set_busy(True, "正在下载群头像...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            from toolbox import fan_groups_control as control
            disabled = control.disabled_group_ids(platform, owner_id)
            active = [g for g in groups if g.group_id not in disabled]
            skipped = len(groups) - len(active)
            if not active:
                return 0, 0, skipped
            ok, total = fg.download_avatars(platform, owner_id, active, progress=prog, force=False)
            return ok, total, skipped

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"群头像下载失败：{err}")
                self.app.toast(f"群头像下载失败：{err}", "warning")
                return
            ok, total, skipped = result
            if total == 0:
                message = (f"没有启用的群可下载头像（跳过停用 {skipped} 个）"
                           if skipped else "当前列表没有可下载的群头像")
                self.status_label.setText(message)
                return
            self._fill_table()
            skipped_text = f"，跳过停用 {skipped} 个" if skipped else ""
            self.status_label.setText(f"群头像已下载：{ok}/{total}{skipped_text}")
            if ok:
                self.app.toast(f"群头像已下载 {ok}/{total}", "success")
            else:
                self.app.toast("群头像下载失败", "warning")

        run_bg(work, done)

    def _do_download_qq_avatars(self):
        """QQ群模式：一键下载全部已订阅群的头像（已有文件复用，不覆盖）。"""
        if self._busy:
            return
        if not self._qq_configured:
            self.status_label.setText("还没有订阅的群；在输入框粘贴分享链接或群号后点「获取更新」")
            return
        from toolbox import qq_groups_service as qgs

        self._qq_cancel = None
        self._set_busy(True, "正在下载群头像...")

        def progress(index, total, label):
            post_to_main(self._set_task_progress, index, total, label, "正在下载群头像")

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"群头像下载失败：{err}")
                self.app.toast(str(err)[:80], "warning")
                return
            self._load_qq_groups()
            skipped = result.get("skipped", 0)
            skipped_text = f"，跳过停用 {skipped} 个" if skipped else ""
            if result["total"] == 0:
                self.status_label.setText(
                    f"没有启用的 QQ 群可下载群头像{skipped_text}（停用群不获取资料）")
                self.app.toast("停用群已跳过", "info")
                return
            if result["errors"]:
                self.status_label.setText(
                    f"群头像已下载：{result['ok']}/{result['total']}，"
                    f"失败 {len(result['errors'])} 个{skipped_text}")
            else:
                self.status_label.setText(
                    f"群头像已下载：{result['ok']}/{result['total']}{skipped_text}")
            self.app.toast("群头像已下载", "success")

        run_bg(lambda: qgs.refresh_avatars(force=False, progress=progress),
               done, owner=self)

    # ---------- QQ 群订阅管理（统一在主页面操作） ----------
    def _selected_qq_row(self):
        group = self._selected()
        if group is None or group.platform != "qqgroup":
            return None
        return self._qq_rows.get(group.group_id)

    def _stop_qq_task(self):
        if self._qq_cancel is not None:
            self._qq_cancel.set()
            self.stop_btn.setEnabled(False)
            self.status_label.setText("正在停止，当前请求完成后结束...")

    def _update_qq_menu(self):
        row = self._selected_qq_row()
        subscribed = row is not None and bool(row.share_url) and not self._busy
        self.qq_edit_action.setEnabled(subscribed)
        self.qq_refresh_one_action.setEnabled(subscribed)
        self.qq_unsubscribe_action.setEnabled(subscribed)
        self.qq_copy_link_action.setEnabled(
            subscribed and row.source == "share" and bool(row.share_url))
        self.qq_bulk_action.setEnabled(not self._busy)
        self.qq_login_all_action.setEnabled(not self._busy)
        self.qq_reavatar_action.setEnabled(not self._busy and bool(self._qq_configured))

    def _reload_qq_select(self, no: str):
        self._load_qq_groups()
        for index, group in enumerate(self._groups):
            if group.group_id == no:
                self.table.selectRow(index)
                item = self.table.item(index, 2)
                if item is not None:
                    self.table.scrollToItem(item)
                break

    def _qq_source_saved(self, result):
        no = result["no"]
        self._reload_qq_select(no)
        self.status_label.setText(
            f"已更换群 {no} 的订阅来源，核对时为 {result['members']} 人。")

    def _qq_edit_source(self):
        row = self._selected_qq_row()
        if self._busy or row is None or not row.share_url:
            return
        from gui_qt.pages.qq_groups_dialog import QQEditSourceDialog
        dialog = QQEditSourceDialog(
            self, row.no, edit_row=row, on_saved=self._qq_source_saved)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _qq_copy_share_link(self):
        row = self._selected_qq_row()
        link = self._qq_share_links.get(row.no) if row is not None else ""
        if row is None or row.source != "share" or not link:
            self.status_label.setText("请先选中一个已保存分享链接的群")
            return
        QGuiApplication.clipboard().setText(link)
        self.status_label.setText(
            f"已复制群 {row.name or row.no} 的完整分享链接")
        self.app.toast("分享链接已复制", "success")

    def _qq_refresh_selected(self):
        if self._busy:
            return
        row = self._selected_qq_row()
        if row is None or not row.share_url:
            self.status_label.setText("请先选中一个已订阅的群")
            return
        self._do_qq_query(row.no, subscribed=True)

    def _qq_unsubscribe(self):
        if self._busy:
            return
        row = self._selected_qq_row()
        if row is None or not row.share_url:
            self.status_label.setText("请先选中一个已订阅的群")
            return
        box = QMessageBox(self)
        box.setWindowTitle("取消订阅")
        box.setText(f"取消订阅「{row.name or row.no}」？")
        box.setInformativeText("将停止定时刷新人数，已有快照保留。")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        confirm = box.addButton("取消订阅", QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        from toolbox import qq_groups_service as qgs
        try:
            removed = qgs.remove(row.no)
        except Exception as exc:  # noqa: BLE001 - 失败原因显示在页面
            self.status_label.setText(f"取消失败：{exc}")
            return
        self._load_qq_groups()
        if removed:
            self.status_label.setText(f"已取消订阅：{row.name or row.no}（快照保留）")
            self.app.toast("已取消订阅", "success")
        else:
            self.status_label.setText("取消失败：这条订阅已不存在")

    def _qq_subscribe_catalog_by_login(self):
        if self._busy:
            return
        from toolbox import qq_groups_service as qgs
        try:
            total = len(qgs.catalog())
        except Exception as exc:  # noqa: BLE001 - 目录读取失败显示原因
            self.status_label.setText(f"读取 QQ 群订阅失败：{exc}")
            return
        self._qq_cancel = cancel = threading.Event()
        self._set_busy(True, "正在按群号订阅预置群...")

        def progress(index, count, label):
            post_to_main(self._set_task_progress, index, count, label, "正在按群号订阅")

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"按群号订阅失败：{err}")
                self.app.toast("按群号订阅失败", "warning")
                return
            self._load_qq_groups()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {result['ok']}/{result['total']} 个群）"
            elif errors and not result["ok"]:
                text = f"按群号订阅失败：{errors[0][1]}"
            elif errors:
                text = (f"已按群号订阅 {result['ok']}/{result['total']} 个群，"
                        f"失败 {len(errors)} 个：{errors[0][1]}")
            else:
                text = f"已按群号订阅 {result['ok']}/{result['total']} 个群"
            self.status_label.setText(text)
            self.app.toast(text, "warning" if errors else "success")

        run_bg(lambda: qgs.subscribe_catalog_by_login(
            progress=progress, cancel=cancel), done, owner=self)

    def _do_reavatar_qq_groups(self):
        if self._busy:
            return
        from toolbox import qq_groups_service as qgs
        if not self._qq_configured:
            self.status_label.setText("还没有订阅的群；在输入框粘贴分享链接或群号后点「获取更新」")
            return
        self._qq_cancel = None
        self._set_busy(True, "正在重新下载群头像...")

        def progress(index, total, label):
            post_to_main(self._set_task_progress, index, total, label, "正在重下头像")

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"群头像下载失败：{err}")
                self.app.toast("群头像下载失败", "warning")
                return
            self._load_qq_groups()
            errors = result.get("errors") or []
            if errors:
                text = f"已重下 {result['ok']}/{result['total']} 个头像，失败 {len(errors)} 个"
            else:
                text = f"已重下 {result['ok']}/{result['total']} 个群头像"
            self.status_label.setText(text)
            self.app.toast(text, "warning" if errors else "success")

        run_bg(lambda: qgs.refresh_avatars(force=True, progress=progress), done, owner=self)

    def _qq_bulk_import(self):
        if self._busy or self._platform != "qqgroup":
            return
        from gui_qt.pages.qq_groups_dialog import _BulkImportDialog
        from toolbox import qq_groups_service as qgs
        dialog = _BulkImportDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        urls = dialog.urls()
        if not urls:
            return
        total = len(urls)
        self._qq_cancel = cancel = threading.Event()
        self._set_busy(True, f"正在导入 {total} 条订阅...")

        def work():
            results, errors = [], []
            for index, url in enumerate(urls, 1):
                if cancel.is_set():
                    break
                post_to_main(self._set_task_progress, index, total, "", "正在导入")
                try:
                    results.append(qgs.save_link(url))
                except Exception as exc:  # noqa: BLE001 - 逐条返回错误
                    errors.append((index, str(exc)))
            return {"results": results, "errors": errors, "cancelled": cancel.is_set()}

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"批量导入失败：{err}")
                self.app.toast("批量导入失败", "warning")
                return
            self._load_qq_groups()
            errors = result["errors"]
            if result["cancelled"]:
                text = f"已取消（完成 {len(result['results'])}/{total} 条）"
            elif errors:
                text = (f"已导入 {len(result['results'])}/{total} 条，"
                        f"失败 {len(errors)} 条：{errors[0][1]}")
            else:
                text = f"已导入 {len(result['results'])} 条订阅"
            self.status_label.setText(text)
            self.app.toast(text, "warning" if errors else "success")

        run_bg(work, done, owner=self)

    def _do_refresh_qq_counts(self):
        if not self._groups or self._busy:
            return
        if not self._qq_configured:
            self.status_label.setText(
                "还没有订阅的群，可粘贴完整资料分享链接（免登录）或群号（需登录）订阅。")
            return
        from toolbox import qq_groups_service as qgs

        self._qq_cancel = cancel = threading.Event()
        self._set_busy(True, "正在刷新 QQ 群人数...")

        def progress(index, total, label):
            post_to_main(self._set_task_progress, index, total, label, "正在刷新")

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
            skipped = result.get("skipped", 0)
            skipped_text = f"，跳过 {skipped} 个停用群" if skipped else ""
            if result.get("cancelled"):
                message = f"已取消（完成 {result['ok']}/{result['total']} 个群{skipped_text}）"
                self.status_label.setText(message)
                self.app.toast(message, "info")
                return
            if result["total"] == 0:
                message = f"没有启用的 QQ 群可刷新{skipped_text}（停用群不获取资料）"
                self.status_label.setText(message)
                self.app.toast(message, "info")
                return
            if errors:
                message = (
                    f"已刷新 {result['ok']}/{result['total']} 个群，"
                    f"失败 {len(errors)} 个{skipped_text}：{errors[0][1]}")
            else:
                message = f"QQ群人数已刷新：{result['ok']}/{result['total']}{skipped_text}"
            self.status_label.setText(message)
            self.app.toast(message, "warning" if errors else "success")

        run_bg(lambda: qgs.refresh_all(progress=progress, cancel=cancel), done, owner=self)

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
        has_row = index.isValid()
        if not has_row and self._platform != "qqgroup":
            return
        row, column = (index.row(), index.column()) if has_row else (-1, -1)
        if has_row:
            self.table.setCurrentCell(row, column)
        item = self.table.item(row, column) if has_row else None
        cell_text = item.text() if has_row and column not in (_CHECK_COLUMN, _AVATAR_COLUMN) and item is not None else ""
        # 只复制表格文字，不从头像提示或隐藏数据中取路径、链接等内容。
        row_values = [
            self.table.item(row, col).text()
            if has_row and self.table.item(row, col) is not None else ""
            for col in range(2, self.table.columnCount())
        ]
        menu = QMenu(self.table)
        copy_cell = menu.addAction("复制单元格")
        copy_cell.setEnabled(bool(cell_text))
        copy_row = menu.addAction("复制整行")
        copy_row.setEnabled(any(row_values))
        copy_link = None
        if self._platform == "qqgroup" and 0 <= row < len(self._groups):
            group_no = self._groups[row].group_id
            if self._qq_sources.get(group_no) == "share" and self._qq_share_links.get(group_no):
                copy_link = menu.addAction("复制分享链接")
                copy_link.setEnabled(not self._busy)
        menu.addSeparator()
        detail_label = "查看资料与历史…" if self._platform == "qqgroup" else "查看历史…"
        view_history = menu.addAction(detail_label)
        view_history.setEnabled(not self._busy and has_row)
        if self._platform == "qqgroup":
            self._update_qq_menu()
            submenu = menu.addMenu("QQ群操作")
            submenu.addActions(self.qq_menu.actions())
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
        if action == copy_link and copy_link is not None and copy_link.isEnabled():
            group_no = self._groups[row].group_id
            QGuiApplication.clipboard().setText(self._qq_share_links[group_no])
            self.status_label.setText("已复制该群完整分享链接")
            self.app.toast("分享链接已复制", "success")
            return
        if action == view_history and view_history.isEnabled():
            if self._platform == "qqgroup":
                if 0 <= row < len(self._groups):
                    self._open_qq_detail(self._groups[row])
            else:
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
        self._qq_share_links = {}
        self._qq_rows = {}
        self._disabled_groups = set()
        self._state_error = ""
        self.table.setRowCount(0)
        self.detail.clear()
        self.export_btn.setEnabled(False)
        self.avatar_btn.setEnabled(False)
        self.dir_btn.setEnabled(False)
        self.status_label.setText("选择平台后获取更新")

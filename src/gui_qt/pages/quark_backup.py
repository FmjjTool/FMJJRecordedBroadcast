# -*- coding: utf-8 -*-
"""夸克网盘备份页。

把本地目录按「增量追加」备份到夸克网盘的指定文件夹（云端多余文件不删）：

- 映射列表：多组「本地目录 → 云端文件夹」，可逐条启用 / 编辑 / 重传 / 删除
- 立即备份：与定时任务同一条引擎（`toolbox.quark.backup`），带进度与日志
- 计划任务统一在「任务」页面配置，本页只执行立即备份

登录状态由软件统一管理，本页不保存任何凭据。
视觉全部使用主题语义角色与变体属性（ui-visual-spec），不写死颜色。
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from datetime import datetime

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QPalette
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFrame,
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
    QSpinBox, QVBoxLayout, QWidget,
)

from gui_qt import theme
from gui_qt.common import icon_button, post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from gui_qt.pages.netdisk_progress import NetdiskProgress
from gui_qt.toolbox_common import ElidedLabel, ToolSectionCard
from toolbox.quark import backup as qbackup
from toolbox.quark import config as qconfig
from toolbox.quark import state as qstate


class MappingDialog(QDialog):
    """新增 / 编辑一条「本地目录 → 云端文件夹」映射。"""

    def __init__(self, parent=None, mapping: qconfig.Mapping | None = None):
        super().__init__(parent)
        self.setWindowTitle("网盘备份 · 备份目录")
        self.setMinimumWidth(520)
        self._mapping = mapping or qconfig.Mapping()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        layout.addWidget(QLabel("备份到哪个网盘"))
        self.provider_combo = QComboBox()
        for key, label in qconfig.PROVIDERS.items():
            self.provider_combo.addItem(label, key)
        index = self.provider_combo.findData(self._mapping.provider or "quark")
        self.provider_combo.setCurrentIndex(max(0, index))
        self.provider_combo.setToolTip("同一份本地目录可以分别备份到不同网盘，各建一条映射")
        layout.addWidget(self.provider_combo)
        self.provider_hint = QLabel("")
        self.provider_hint.setProperty("role", "caption")
        self.provider_hint.setWordWrap(True)
        layout.addWidget(self.provider_hint)
        self.provider_combo.currentIndexChanged.connect(self._sync_provider)
        self._sync_provider()

        layout.addWidget(QLabel("本地目录"))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.local_edit = QLineEdit(self._mapping.local_dir)
        self.local_edit.setPlaceholderText("选择要备份的本地文件夹")
        row.addWidget(self.local_edit, 1)
        browse = QPushButton("选择")
        browse.setProperty("variant", "secondary")
        browse.setToolTip("选择本地要备份的文件夹")
        browse.clicked.connect(self._pick_dir)
        row.addWidget(browse)
        layout.addLayout(row)

        layout.addWidget(QLabel("云端文件夹"))
        self.remote_edit = QLineEdit(self._mapping.remote_dir)
        self.remote_edit.setPlaceholderText("例如：备份/录播素材（不存在会自动创建）")
        layout.addWidget(self.remote_edit)

        hint = QLabel("云端路径相对网盘根目录，可用 / 分层；留空表示根目录。")
        hint.setProperty("role", "caption")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        layout.addWidget(QLabel("排除规则"))
        self.exclude_edit = QLineEdit(self._mapping.exclude)
        self.exclude_edit.setPlaceholderText("分号分隔的 glob，例如：*.tmp; cache/*; 临时/*")
        layout.addWidget(self.exclude_edit)

        size_row = QHBoxLayout()
        size_row.setSpacing(6)
        size_row.addWidget(QLabel("单文件上限"))
        self.max_size = QSpinBox()
        self.max_size.setRange(0, 102400)
        self.max_size.setValue(int(self._mapping.max_file_mb or 0))
        self.max_size.setSuffix(" MB")
        self.max_size.setFixedWidth(120)
        self.max_size.setToolTip("超过该大小的文件跳过不传；0 表示不限")
        size_row.addWidget(self.max_size)
        size_row.addSpacing(8)
        self.enabled_cb = QCheckBox("启用这条备份")
        self.enabled_cb.setChecked(bool(self._mapping.enabled))
        size_row.addWidget(self.enabled_cb)
        size_row.addStretch(1)
        layout.addLayout(size_row)

        self.replace_cb = QCheckBox("文件内容变化时覆盖云端旧版本")
        self.replace_cb.setChecked(bool(self._mapping.replace_changed))
        self.replace_cb.setToolTip(
            "开启：本地文件改了，先删掉本工具上次上传的那一份再传新版本（只删自己传的文件）。\n"
            "关闭：只追加不上删，云端会保留旧版本并生成 a(1).txt 这类副本。")
        layout.addWidget(self.replace_cb)

        share_row = QHBoxLayout()
        share_row.setSpacing(6)
        self.share_cb = QCheckBox("备份后给本次上传的文件夹生成分享链接")
        self.share_cb.setChecked(bool(self._mapping.share))
        self.share_cb.setToolTip(
            "本次上传涉及多个子文件夹时，分享它们的共同目录（最外到上面的云端文件夹）。\n"
            "没有新文件上传时不会重复建分享。")
        share_row.addWidget(self.share_cb)
        share_row.addStretch(1)
        share_row.addWidget(QLabel("有效期"))
        self.share_expire = QComboBox()
        self.share_expire.addItems(qconfig.SHARE_EXPIRES)
        self.share_expire.setCurrentText(qconfig.normalize_share_expire(self._mapping.share_expire))
        share_row.addWidget(self.share_expire)
        self.share_passcode = QCheckBox("提取码")
        self.share_passcode.setChecked(bool(self._mapping.share_passcode))
        self.share_passcode.setToolTip("勾选后生成 4 位随机提取码，链接里带 ?pwd=")
        share_row.addWidget(self.share_passcode)
        layout.addLayout(share_row)
        self.share_cb.toggled.connect(self._sync_share)
        self._sync_share(self.share_cb.isChecked())

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._on_ok)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _sync_share(self, enabled: bool):
        self.share_expire.setEnabled(bool(enabled))
        self.share_passcode.setEnabled(bool(enabled))

    def _sync_provider(self, _index: int = 0):
        """115 走 OSS 直传，单文件有 5 GB 上限；选中时说清楚，其余网盘无附加限制。"""
        provider = str(self.provider_combo.currentData() or "quark")
        if provider == "115":
            self.provider_hint.setText(
                "115 网盘上传走阿里云 OSS 直传（先试秒传），单文件上限 5 GB。")
        else:
            self.provider_hint.setText("")

    def _pick_dir(self):
        start = self.local_edit.text().strip() or ""
        chosen = QFileDialog.getExistingDirectory(self, "选择要备份的本地文件夹", start)
        if chosen:
            self.local_edit.setText(chosen)

    def _on_ok(self):
        if not self.local_edit.text().strip():
            QMessageBox.warning(self, "缺少本地目录", "请先选择要备份的本地文件夹。")
            return
        self.accept()

    def result_mapping(self) -> qconfig.Mapping:
        mapping = self._mapping
        mapping.provider = self.provider_combo.currentData() or "quark"
        mapping.local_dir = self.local_edit.text().strip()
        mapping.remote_dir = qconfig.normalize_remote_dir(self.remote_edit.text())
        mapping.exclude = self.exclude_edit.text().strip()
        mapping.max_file_mb = int(self.max_size.value())
        mapping.replace_changed = self.replace_cb.isChecked()
        mapping.enabled = self.enabled_cb.isChecked()
        mapping.share = self.share_cb.isChecked()
        mapping.share_expire = self.share_expire.currentText()
        mapping.share_passcode = self.share_passcode.isChecked()
        return mapping


class QuarkBackupPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._mappings: list[qconfig.Mapping] = []
        self._running = False
        self._stop_event: threading.Event | None = None
        self._task_info: dict = {}
        self._icons: list[tuple[QWidget, str, str]] = []
        self._today = qbackup.today_str()
        self._selected_dates = {self._today}
        self._date_rows: list[dict] = []
        self._date_scan = 0
        self._date_scan_stop: threading.Event | None = None

        root = QVBoxLayout(self)
        # 页签容器不叠加留白，内容页统一提供四边 16。
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        root.addWidget(self._build_toolbar())
        root.addLayout(self._build_body(), 1)

        self.reload()
        self._date_timer = QTimer(self)
        self._date_timer.setInterval(60000)
        self._date_timer.timeout.connect(self._roll_today)
        self._date_timer.start()

    # ==================== 图标（主题切换后重生成） ====================

    def _register_icon(self, widget: QWidget, name: str, role: str = "button"):
        self._icons.append((widget, name, role))
        self._apply_icon(widget, name, role)

    def _apply_icon(self, widget: QWidget, name: str, role: str):
        widget.setIcon(line_icon(name, self._icon_color(role), 16))
        widget.setIconSize(QSize(16, 16))

    @staticmethod
    def _icon_color(role: str) -> str:
        pal = theme.current_palette()
        if role == "primary":
            return pal.color(QPalette.HighlightedText).name()
        if role == "danger":
            return pal.color(QPalette.BrightText).name()
        return pal.color(QPalette.ButtonText).name()

    def on_theme_changed(self):
        for widget, name, role in self._icons:
            self._apply_icon(widget, name, role)
        # 映射卡片里的编辑/重传/删除图标是建卡时烘进像素的，整表重建
        self._render_list()

    # ==================== 界面搭建 ====================

    def _build_toolbar(self) -> QFrame:
        bar = QFrame()
        bar.setProperty("variant", "toolbar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        lanes_label = QLabel("上传并发")
        lanes_label.setProperty("role", "caption")
        top.addWidget(lanes_label, 0, Qt.AlignVCenter)
        self.lanes_combo = QComboBox()
        for lanes in qconfig.UPLOAD_LANES:
            self.lanes_combo.addItem(f"{lanes} 路", lanes)
        index = self.lanes_combo.findData(qconfig.load_upload_lanes())
        self.lanes_combo.setCurrentIndex(max(0, index))
        self.lanes_combo.setFixedWidth(90)
        self.lanes_combo.setToolTip(
            "夸克 / 百度的分片上传路数，2-4 路；移动云盘顺序上传，115 单次直传。\n"
            "带宽低时建议选 2 路；修改后在下一次备份生效。")
        self.lanes_combo.currentIndexChanged.connect(self._save_lanes)
        top.addWidget(self.lanes_combo, 0, Qt.AlignVCenter)
        top.addStretch(1)

        self.run_btn = QPushButton("立即备份")
        self.run_btn.setProperty("variant", "primary")
        self.run_btn.setToolTip("按当前启用的映射执行一次增量备份（与定时任务同一条链路）")
        self.run_btn.clicked.connect(self._start_backup)
        self._register_icon(self.run_btn, "play", "primary")
        top.addWidget(self.run_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setProperty("variant", "secondary")
        self.stop_btn.setToolTip("停止当前正在进行的备份（已上传的文件保留）")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_backup)
        self._register_icon(self.stop_btn, "stop")
        top.addWidget(self.stop_btn)

        self.add_btn = QPushButton("新增备份目录")
        self.add_btn.setProperty("variant", "secondary")
        self.add_btn.setToolTip("添加一组「本地目录 → 云端文件夹」映射")
        self.add_btn.clicked.connect(self._add_mapping)
        self._register_icon(self.add_btn, "plus")
        top.addWidget(self.add_btn)

        # 主操作固定最右，窄窗口下日期筛选独占下一组。
        top.removeWidget(self.run_btn)
        top.addWidget(self.run_btn)
        outer.addLayout(top)
        outer.addWidget(self._build_date_filter())

        self.transfer_progress = NetdiskProgress()
        self.progress = self.transfer_progress.total_bar
        self.progress_label = self.transfer_progress.status
        outer.addWidget(self.transfer_progress)
        return bar

    def _build_date_filter(self) -> QWidget:
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.date_filter_cb = QCheckBox("仅上传勾选日期")
        self.date_filter_cb.setChecked(True)
        self.date_filter_cb.setToolTip("默认只选今天；关闭后上传全部日期，包含无日期文件")
        self.date_filter_cb.toggled.connect(self._sync_date_controls)
        row.addWidget(self.date_filter_cb)
        self.date_search = QLineEdit()
        self.date_search.setPlaceholderText("筛选日期")
        self.date_search.setMaximumWidth(140)
        self.date_search.setClearButtonEnabled(True)
        self.date_search.setToolTip("只过滤显示，不改变勾选的上传日期")
        self.date_search.textChanged.connect(self._filter_date_rows)
        row.addWidget(self.date_search)
        self.date_count = QLabel()
        self.date_count.setProperty("role", "caption")
        row.addWidget(self.date_count, 1)
        self._date_buttons = []
        for name, tip, callback in (
                ("calendar", "只勾选今天", self._select_today),
                ("select_all", "勾选全部已识别日期（不含无日期文件）", self._select_all_dates),
                ("broom", "清除日期勾选（空选不会上传）", self._clear_dates),
                ("refresh", "重新扫描已启用备份目录中的日期", self._refresh_dates)):
            button = icon_button("", tip, on_click=lambda _=False, fn=callback: fn())
            self._register_icon(button, name)
            self._date_buttons.append(button)
            row.addWidget(button)
        layout.addLayout(row)
        self.date_list = QListWidget()
        self.date_list.setFlow(QListView.LeftToRight)
        self.date_list.setWrapping(True)
        self.date_list.setResizeMode(QListView.Adjust)
        self.date_list.setMovement(QListView.Static)
        self.date_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.date_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.date_list.setSpacing(4)
        self.date_list.setFixedHeight(76)
        self.date_list.setToolTip("最近的日期文件夹优先；无日期文件夹时识别文件名，不使用修改时间")
        self.date_list.itemChanged.connect(self._date_item_changed)
        layout.addWidget(self.date_list)
        self._render_dates()
        return host

    def _render_dates(self):
        counts = {r["date"]: r["files"] for r in self._date_rows}
        for day in self._selected_dates | {self._today}:
            counts.setdefault(day, 0)
        self.date_list.blockSignals(True)
        self.date_list.clear()
        for day in sorted(counts, reverse=True):
            label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            item = QListWidgetItem(f"{label}{' 今天' if day == self._today else ''} · {counts[day]} 个")
            item.setData(Qt.UserRole, day)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if day in self._selected_dates else Qt.Unchecked)
            item.setSizeHint(QSize(212, 24))
            item.setToolTip(f"{label}：{counts[day]} 个候选文件；实际上传仍按增量和大小限制判断")
            self.date_list.addItem(item)
        self.date_list.blockSignals(False)
        self._filter_date_rows()
        self._sync_date_controls()

    def _date_item_changed(self, item):
        day = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            self._selected_dates.add(day)
        else:
            self._selected_dates.discard(day)
        self._sync_date_controls()

    def _filter_date_rows(self, _text=""):
        query = self.date_search.text().strip().replace("-", "")
        for index in range(self.date_list.count()):
            item = self.date_list.item(index)
            item.setHidden(query not in item.data(Qt.UserRole))

    def _sync_date_controls(self, _checked=None):
        filtering = self.date_filter_cb.isChecked()
        enabled = filtering and not self._running
        self.date_filter_cb.setEnabled(not self._running)
        self.date_search.setEnabled(enabled)
        self.date_list.setEnabled(enabled)
        for button in self._date_buttons:
            button.setEnabled(enabled)
        self.date_count.setText(f"已选 {len(self._selected_dates)} 天" if filtering else "全部日期 · 含无日期文件")

    def _select_today(self):
        self._today = qbackup.today_str()
        self._selected_dates = {self._today}
        self.date_search.clear()
        self._render_dates()

    def _select_all_dates(self):
        self._selected_dates = {self.date_list.item(i).data(Qt.UserRole)
                                for i in range(self.date_list.count())}
        self._render_dates()

    def _clear_dates(self):
        self._selected_dates.clear()
        self._render_dates()

    def _refresh_dates(self):
        if self._date_scan_stop is not None:
            self._date_scan_stop.set()
        self._date_scan += 1
        generation = self._date_scan
        stop = self._date_scan_stop = threading.Event()
        mappings = [replace(m) for m in self._mappings]
        self.date_count.setText("正在扫描日期…")

        def done(rows, err):
            if self._disposed or generation != self._date_scan:
                return
            if err:
                self.date_count.setText("日期扫描失败，请刷新")
                self.date_count.setToolTip("请检查本地目录和访问权限；不会扩大上传范围")
                return
            self._date_rows = rows or []
            self.date_count.setToolTip("")
            self._render_dates()

        run_bg(lambda: qbackup.available_dates(mappings, stop_event=stop), done)

    def _roll_today(self):
        today = qbackup.today_str()
        if self._running or today == self._today:
            return
        if self._selected_dates == {self._today}:
            self._selected_dates = {today}
        self._today = today
        self._render_dates()
        self._refresh_dates()

    def on_show(self):
        self._roll_today()

    def has_active_tasks(self):
        return self._running

    def on_unload(self):
        self._disposed = True
        self._date_scan += 1
        if self._date_scan_stop is not None:
            self._date_scan_stop.set()
        super().on_unload()

    def _save_lanes(self, _index: int = 0):
        qconfig.save_upload_lanes(self.lanes_combo.currentData())

    def _build_body(self) -> QHBoxLayout:
        body = QHBoxLayout()
        body.setSpacing(12)

        left = ToolSectionCard(
            "备份目录", "每一组映射单独判定增量，互不影响；定时备份在「任务」页设置。")
        self.count_label = QLabel("0 组")
        self.count_label.setProperty("role", "caption")
        left.heading_layout.addWidget(self.count_label)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_host = QWidget()
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        self.scroll.setWidget(self.list_host)
        left.content_layout.addWidget(self.scroll, 1)
        body.addWidget(left, 3)
        body.addWidget(self._build_log_card(), 2)
        return body

    def _build_log_card(self) -> ToolSectionCard:
        card = ToolSectionCard("本次运行日志", "运行记录同时写入 logs/tasks/quark_backup_task.log")
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setPlaceholderText("点「立即备份」后显示每个文件的处理结果")
        self.log_view.setStyleSheet(
            'QPlainTextEdit { font-family: Consolas, "Cascadia Mono", monospace;'
            " font-size: 11px; background: palette(base); color: palette(text);"
            " border: 1px solid palette(shadow); border-radius: 8px; padding: 6px; }")
        card.content_layout.addWidget(self.log_view, 1)
        return card

    # ==================== 数据 ====================

    def reload(self):
        self._mappings = qconfig.load_mappings()
        self._render_list()
        self._refresh_dates()

    def _render_list(self):
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # 先脱离父级再排队销毁：deleteLater 要等事件循环，期间旧卡片
                # 仍留在原位，会和重建后的空状态/新卡片叠在一起
                widget.setParent(None)
                widget.deleteLater()
        self.count_label.setText(f"{len(self._mappings)} 组")

        if not self._mappings:
            empty = QLabel("还没有备份目录。点上方「新增备份目录」添加一组："
                           "选好本地文件夹与云端目标文件夹即可。")
            empty.setProperty("role", "caption")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignTop)
            self.list_layout.addWidget(empty)
            self.list_layout.addStretch(1)
            return

        for mapping in self._mappings:
            self.list_layout.addWidget(self._mapping_card(mapping))
        self.list_layout.addStretch(1)

    def _mapping_card(self, mapping: qconfig.Mapping) -> QFrame:
        card = QFrame()
        card.setProperty("variant", "subtle")
        card.setProperty("role", "mappingCard")
        layout = QHBoxLayout(card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        toggle = QCheckBox()
        toggle.setChecked(bool(mapping.enabled))
        toggle.setToolTip("启用 / 暂停这条备份")
        toggle.toggled.connect(lambda checked, m=mapping: self._toggle_mapping(m, checked))
        layout.addWidget(toggle, 0, Qt.AlignTop)

        info = QVBoxLayout()
        info.setSpacing(2)

        # 第 1 行：存储后端标签 + 云端目标目录（中间省略，完整值进 tooltip）
        top = QHBoxLayout()
        top.setSpacing(6)
        badge = QLabel(mapping.provider_label())
        badge.setStyleSheet(
            "QLabel { font-size: 11px; color: palette(placeholder-text);"
            " border: 1px solid palette(shadow); border-radius: 4px; padding: 0 6px; }")
        badge.setToolTip("存储后端")
        top.addWidget(badge, 0, Qt.AlignVCenter)
        target = ElidedLabel(mapping.remote_dir or "（未设云端目录）")
        font = target.font()
        font.setBold(True)
        target.setFont(font)
        target.setMinimumWidth(120)
        top.addWidget(target, 1)
        info.addLayout(top)

        # 第 2 行：本地目录
        source = ElidedLabel(f"本地 {mapping.local_dir or '（未选本地目录）'}",
                             role="caption")
        info.addWidget(source)

        # 第 3 行：统计 / 上次结果 / 排除与上限，全部压成一条
        stats = qstate.mapping_stats(mapping.id)
        parts = [f"{stats['files']} 个文件", qbackup.human_size(stats['bytes'])]
        if mapping.last_run:
            parts.append(f"上次 {mapping.last_run}")
        if mapping.last_result:
            parts.append(mapping.last_result)
        if mapping.exclude:
            parts.append(f"排除 {mapping.exclude}")
        if mapping.max_file_mb:
            parts.append(f"单文件上限 {mapping.max_file_mb} MB")
        summary = ElidedLabel(" · ".join(parts),
                              role="danger" if "失败" in (mapping.last_result or "")
                              else "caption")
        info.addWidget(summary)

        if mapping.last_share_url:
            share_line = QHBoxLayout()
            share_line.setSpacing(6)
            link = QLabel("分享：" + mapping.last_share_url)
            link.setProperty("role", "caption")
            link.setWordWrap(True)
            link.setTextInteractionFlags(Qt.TextSelectableByMouse)
            share_line.addWidget(link, 1)
            copy_btn = QPushButton("复制")
            copy_btn.setProperty("variant", "secondary")
            copy_btn.setToolTip("复制最近一次生成的分享链接")
            copy_btn.clicked.connect(
                lambda _=False, url=mapping.last_share_url: self._copy_share(url))
            share_line.addWidget(copy_btn)
            info.addLayout(share_line)

        if not mapping.local_dir:
            warn = QLabel("本地目录未设置，这条映射不会执行")
            warn.setStyleSheet("color: theme(danger);")
            warn.setWordWrap(True)
            info.addWidget(warn)
        layout.addLayout(info, 1)

        icon_color = theme.color("text")
        edit_btn = icon_button("", "编辑这条备份目录", on_click=lambda _=False, m=mapping: self._edit_mapping(m))
        edit_btn.setIcon(line_icon("edit", icon_color, 16))
        layout.addWidget(edit_btn, 0, Qt.AlignTop)
        reset_btn = icon_button("", "清空同步记录，下次备份重新上传全部文件",
                                on_click=lambda _=False, m=mapping: self._reset_mapping(m))
        reset_btn.setIcon(line_icon("refresh", icon_color, 16))
        layout.addWidget(reset_btn, 0, Qt.AlignTop)
        del_btn = icon_button("", "删除这条备份目录（云端文件不受影响）",
                              on_click=lambda _=False, m=mapping: self._delete_mapping(m))
        del_btn.setIcon(line_icon("trash", icon_color, 16))
        layout.addWidget(del_btn, 0, Qt.AlignTop)
        return card

    # ==================== 映射增删改 ====================

    def _add_mapping(self):
        dialog = MappingDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        mapping = dialog.result_mapping()
        qconfig.update_mapping(mapping)
        self.reload()
        self.app.toast(f"已添加备份目录：{mapping.title()}", "success")

    def _edit_mapping(self, mapping: qconfig.Mapping):
        dialog = MappingDialog(self, mapping)
        if dialog.exec() != QDialog.Accepted:
            return
        qconfig.update_mapping(dialog.result_mapping())
        self.reload()

    def _delete_mapping(self, mapping: qconfig.Mapping):
        if QMessageBox.question(
                self, "删除备份目录",
                f"删除这条映射？\n\n{mapping.title()}\n\n"
                "只删除本地配置，云盘里已上传的文件不受影响。"
        ) != QMessageBox.Yes:
            return
        qconfig.delete_mapping(mapping.id)
        self.reload()
        self.app.toast("已删除备份目录", "info")

    def _reset_mapping(self, mapping: qconfig.Mapping):
        if QMessageBox.question(
                self, "清空同步记录",
                f"清空这条映射的同步记录？\n\n{mapping.title()}\n\n"
                "下次备份会把这些文件重新上传一遍（同名文件云端会生成副本）。"
        ) != QMessageBox.Yes:
            return
        removed = qstate.forget_mapping(mapping.id)
        # 同步记录清掉后，卡片上的「上次结果 / 上次时间 / 分享链接」也要一起清，
        # 否则状态文字会一直停在上一次的上传/失败统计上
        mapping.last_result = ""
        mapping.last_run = ""
        mapping.last_share_url = ""
        qconfig.update_mapping(mapping)
        self.reload()
        self.app.toast(f"已清空 {removed} 条同步记录与状态", "info")

    def _toggle_mapping(self, mapping: qconfig.Mapping, checked: bool):
        mapping.enabled = bool(checked)
        qconfig.update_mapping(mapping)

    # ==================== 立即备份 ====================

    def _start_backup(self):
        if self._running:
            self.app.toast("备份正在进行中", "info")
            return
        items = [m for m in self._mappings if m.enabled and m.local_dir]
        if not items:
            self.app.toast("没有启用的备份目录，请先新增或启用一条映射", "info")
            return

        self._roll_today()
        all_dates = not self.date_filter_cb.isChecked()
        selected_dates = None if all_dates else sorted(self._selected_dates)
        try:
            qbackup.normalize_selected_dates(selected_dates, all_dates=all_dates)
        except ValueError as exc:
            self.app.toast(str(exc), "info")
            return
        # 冻结本批映射与日期；后台运行期间界面变化不能扩大本次上传范围。
        items = [replace(m) for m in items]
        self._running = True
        self._stop_event = threading.Event()
        self.run_btn.setEnabled(False)
        self.add_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.list_host.setEnabled(False)
        self.lanes_combo.setEnabled(False)
        self._sync_date_controls()
        self.transfer_progress.reset()
        self._append_log(f"开始备份：{len(items)} 组映射")
        started = time.strftime("%Y-%m-%d %H:%M:%S")

        def work():
            return qbackup.run_all(
                items,
                progress=lambda payload: post_to_main(self._on_progress, payload),
                log=lambda message: post_to_main(self._append_log, message),
                stop_event=self._stop_event, selected_dates=selected_dates,
                all_dates=all_dates)

        def done(results, err):
            self._running = False
            self.run_btn.setEnabled(True)
            self.add_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
            self.list_host.setEnabled(True)
            self.lanes_combo.setEnabled(True)
            self._sync_date_controls()
            if err:
                self.transfer_progress.finish("备份失败，请查看本次运行日志后重试")
                self._append_log(f"备份异常终止：{err}")
                self.app.toast(f"备份失败：{err}", "error")
                return
            results = results or []
            failed = [r for r in results if not r.ok]
            uploaded = sum(r.uploaded for r in results)
            skipped = sum(r.skipped for r in results)
            total_bytes = sum(r.bytes for r in results)
            stopped = self._stop_event.is_set()
            outcome = "已取消" if stopped else "备份失败" if failed else "已完成"
            self.transfer_progress.finish(
                f"{outcome}：上传 {uploaded} · 跳过 {skipped}"
                f" · 失败 {sum(r.failed for r in results)}"
                f" · 未执行 {sum(r.not_run for r in results)} · {qbackup.human_size(total_bytes)}"
                + (f" · {len(failed)} 组失败" if failed else ""))
            for result in results:
                self._remember_result(result, started)
            shares = [r for r in results if r.share_url]
            for result in shares:
                self._append_log("分享：" + result.share_url +
                                 (f"  提取码：{result.share_passcode}" if result.share_passcode else ""))
            if shares:
                QGuiApplication.clipboard().setText(
                    "\n".join(r.share_url for r in shares))
                self.app.toast(f"已生成 {len(shares)} 条分享链接，已复制到剪贴板", "success")
            if stopped:
                self.app.toast("备份已取消，已上传文件与续传进度保留", "info")
            elif failed:
                self.app.toast(f"备份完成，但有 {len(failed)} 组失败：{failed[0].message}", "error")
            else:
                self.app.toast(
                    f"备份完成：上传 {uploaded} 个文件，{qbackup.human_size(total_bytes)}",
                    "success")
            self.reload()

        run_bg(work, done)

    def _remember_result(self, result, started: str):
        for mapping in self._mappings:
            if mapping.id != result.mapping_id:
                continue
            mapping.last_run = started
            mapping.last_result = f"上传 {result.uploaded} · 跳过 {result.skipped}" + (
                f" · 失败 {result.failed}" if result.failed else "") + (
                f" · 未执行 {result.not_run}" if result.not_run else "")
            if not result.ok and not result.failed:
                mapping.last_result += f" · {result.message}"
            if result.share_url:
                mapping.last_share_url = result.share_url
            qconfig.update_mapping(mapping)
            break

    def _copy_share(self, url: str):
        QGuiApplication.clipboard().setText(url or "")
        self.app.toast("分享链接已复制", "success")

    def _stop_backup(self):
        if self._stop_event is not None:
            self._stop_event.set()
            self.progress_label.setText("正在停止…")
            self.stop_btn.setEnabled(False)

    def _on_progress(self, payload: dict):
        if not isinstance(payload, dict):
            return
        phase = payload.get("phase")
        name = str(payload.get("name") or "")
        if "total_files" in payload:
            self.transfer_progress.set_total(payload.get("processed_files", 0),
                                             payload["total_files"])
        if phase == "mapping":
            index = int(payload.get("index") or 0)
            total = int(payload.get("total") or 0)
            self.transfer_progress.set_stage(f"第 {index + 1}/{total} 组：{name}")
        elif phase == "hash":
            self.transfer_progress.set_stage(f"校验中 · {name}")
        elif phase == "file":
            self.transfer_progress.set_file(payload.get("sent", 0),
                                            payload.get("size", 0),
                                            payload.get("speed", 0.0))
            self.progress_label.setText(f"上传中 · {name}")
        elif phase == "run":
            self.transfer_progress.set_stage(f"准备上传 · {name}")
        elif phase == "file_done":
            status = payload.get("status")
            if status in ("uploaded", "skipped"):
                size = payload.get("size", 0)
                self.transfer_progress.set_file(size, size, 0.0)
                self.transfer_progress.file_bar.setRange(0, 100)
                self.transfer_progress.file_bar.setValue(100)
            label = {"uploaded": "已上传", "skipped": "已跳过"}.get(status, "上传失败")
            self.transfer_progress.settle_file(f"{label} · {name}")
        elif phase == "mapping_failed":
            self.transfer_progress.set_stage(f"备份失败 · {name}", busy=False)
        elif phase == "done":
            self.progress_label.setText("收尾中…")
        if self._stop_event is not None and self._stop_event.is_set():
            self.progress_label.setText("正在停止…")

    def _append_log(self, message: str):
        if not message:
            return
        safe = qbackup.append_run_log(message)
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"{stamp}  {safe}")

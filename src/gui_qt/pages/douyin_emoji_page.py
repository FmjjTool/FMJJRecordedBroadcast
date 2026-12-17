# -*- coding: utf-8 -*-
"""抖音表情包页：采集工具 → 第 4 个页签。

按直播间 / 账号拉全「会员表情栏」，比对本地后勾选导出。

- 账号来源：顶部下拉只列「账号与登录 → 账号配置」里登记的抖音账号，
  使用其已配置的直播间；未配置的账号明确标记，也可直接填直播间号、
  19 位长号或 live.douyin.com 链接。
- 会员表情栏：房间进房接口 privilege/subscribe/info 的 emoji_list，开播中、
  已结束都能拉；主播 ID 由 douyin_emoji.fetch_vip_emojis 做三级兜底。
- 导出目录固定跟随全局统一导出目录（`抖音表情包` 子文件夹），保留原格式
  （webp/gif/png），内容相同跳过，同名不同内容加序号另存。

与弹幕姬完全独立：不读弹幕包、不跟随弹幕姬连接。
"""

from __future__ import annotations

import re
import threading
from collections import deque
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout,
)

from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from toolbox import douyin_emoji as DE
from toolbox import douyin_emoji_local as EL
from toolbox import douyin_emoji_accounts as EA
from toolbox.config_manager import get_export_subdir_path

# 直播间链接 → web_rid（短号/纯数字都取自 live.douyin.com 后一段）
_ROOM_LINK = re.compile(r"live\.douyin\.com/([A-Za-z0-9_\-]+)")

_ROOM_HINT = "选择账号配置中的抖音账号 / 填直播间号或链接"
_LOCAL_LABELS = {"new": "新增", "existing": "已存在",
                 "changed": "同名不同", "failed": "比对失败"}


# ==================== 缩略图（后台单线程，命中缓存直出） ====================

class _Thumbs(QObject):
    """按需下载缩略图：命中本地缓存直接返回，未命中排队后台下载。"""

    ready = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queue: deque[str] = deque()
        self._lock = threading.Lock()
        self._thread = None
        self.ready.connect(self._on_ready, Qt.ConnectionType.QueuedConnection)
        self._on_ready_cb = None

    def bind(self, cb):
        self._on_ready_cb = cb

    def request(self, url):
        from gui_qt.pages.douyin_danmaku import img_cache_lookup
        p = img_cache_lookup(url)
        if p:
            self.ready.emit(url, str(p))
            return
        with self._lock:
            if url in self._queue:
                return
            self._queue.append(url)
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._thread.start()

    def _work(self):
        from gui_qt.pages.douyin_danmaku import img_cache_download
        while True:
            with self._lock:
                if not self._queue:
                    self._thread = None
                    return
                url = self._queue.popleft()
            p = img_cache_download(url)
            if p:
                self.ready.emit(url, str(p))

    def _on_ready(self, url, path):
        if self._on_ready_cb:
            self._on_ready_cb(url, path)


# ==================== 页面 ====================

class DouyinEmojiPage(BasePage):
    """抖音表情包：会员表情栏拉全 + 勾选导出。"""

    def __init__(self, app):
        super().__init__(app)
        self.items = []            # [{url,key,name,nick,ts}]
        self._keys = set()
        self._row_of = {}          # key → QListWidgetItem
        self._busy = ""
        self._accounts_loading = False
        self._cancel_event = None
        self._comparison = {}
        self._compared_dir = None
        self._selection_buttons = []
        self._out_dir = Path(get_export_subdir_path("douyin_emoji"))

        self._thumbs = _Thumbs(self)
        self._thumbs.bind(self._apply_thumb)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self._build_source_card())
        layout.addWidget(self._build_grid_card(), 1)
        layout.addWidget(self._build_export_card())

        self._refresh_accounts()
        self._update_count()

    # ---------- 构建 ----------

    def _caption(self, text):
        label = QLabel(text)
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        label.setProperty("role", "caption")
        return label

    @staticmethod
    def _card():
        box = QFrame()
        box.setProperty("variant", "card")
        return box

    def _build_source_card(self):
        card = self._card()
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)
        row = QHBoxLayout()
        self.vip_room = QComboBox()
        self.vip_room.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.vip_room.setMinimumContentsLength(8)
        self.vip_room.setEditable(True)
        self.vip_room.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.vip_room.lineEdit().setPlaceholderText(_ROOM_HINT)
        row.addWidget(self.vip_room, 1)
        self.vip_btn = QPushButton("一键拉取全部")
        self.vip_btn.clicked.connect(self._fetch_vip)
        row.addWidget(self.vip_btn)
        v.addLayout(row)
        return card

    def _build_grid_card(self):
        card = self._card()
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)
        head = QHBoxLayout()
        self.count_lbl = QLabel("已收集 0 个")
        self.count_lbl.setWordWrap(True)
        head.addWidget(self.count_lbl, 1)
        self.compare_btn = QPushButton("比对本地")
        self.compare_btn.setToolTip("与当前导出目录的图片内容比对，不写入本地文件")
        self.compare_btn.clicked.connect(self._compare_local)
        head.addWidget(self.compare_btn)
        v.addLayout(head)
        self.compare_lbl = self._caption("尚未比对本地")
        v.addWidget(self.compare_lbl)
        actions = QHBoxLayout()
        actions.addStretch(1)
        for text, fn in (("全选", lambda: self._check_all(True)),
                         ("全不选", lambda: self._check_all(False)),
                         ("只选新增", lambda: self._select_local("new")),
                         ("只选变化", lambda: self._select_local("changed")),
                         ("清空列表", self._clear_items)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            self._selection_buttons.append(b)
            actions.addWidget(b)
        v.addLayout(actions)

        self.list = QListWidget()
        self.list.setViewMode(QListWidget.ViewMode.IconMode)
        self.list.setIconSize(QSize(56, 56))
        self.list.setGridSize(QSize(112, 124))
        self.list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.list.setMovement(QListWidget.Movement.Static)
        self.list.setWordWrap(True)
        self.list.setSpacing(4)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.list.itemChanged.connect(self._on_item_changed)
        v.addWidget(self.list, 1)
        return card

    def _build_export_card(self):
        card = self._card()
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(6)
        row = QHBoxLayout()
        row.addWidget(QLabel("导出到："))
        self.out_lbl = self._caption(str(self._out_dir))
        self.out_lbl.setToolTip(str(self._out_dir))
        row.addWidget(self.out_lbl, 1)
        open_btn = QPushButton("打开目录")
        open_btn.clicked.connect(self._open_out_dir)
        row.addWidget(open_btn)
        self.cancel_btn = QPushButton("停止")
        self.cancel_btn.clicked.connect(self._cancel_operation)
        self.cancel_btn.setVisible(False)
        row.addWidget(self.cancel_btn)
        self.export_btn = QPushButton("导出选中")
        self.export_btn.setProperty("variant", "primary")
        self.export_btn.clicked.connect(self._export)
        row.addWidget(self.export_btn)
        v.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        v.addWidget(self.progress)
        self.status = self._caption("")
        v.addWidget(self.status)
        return card

    # ---------- 账号列表 ----------

    def _refresh_accounts(self):
        """只读统一账号配置；后台读取不解析网络或维护另一份名单。"""
        if self._accounts_loading:
            return
        self._accounts_loading = True

        def done(result, err=None):
            self._accounts_loading = False
            combo = self.vip_room
            # 在回调时取当前值，保留读取期间用户新输入的内容。
            current = combo.currentText()
            selected = combo.currentIndex()
            account_id = (combo.itemData(selected, Qt.ItemDataRole.UserRole + 1)
                          if selected >= 0 and current == combo.itemText(selected) else None)
            complete = not err and result and result.get("complete") is True
            message = (result.get("error") if result and not err else "") or (
                "" if complete else "账号配置暂不可读，可直接填写直播间号或链接")
            combo.blockSignals(True)
            try:
                combo.clear()
                for entry in result.get("accounts", []) if complete else []:
                    room = entry["room"]
                    name = entry["name"] or room or entry["id"]
                    detail = room or entry.get("error") or "尚未配置直播间"
                    label = f"{name} · {detail}"
                    combo.addItem(label, room)
                    index = combo.count() - 1
                    combo.setItemData(index, entry["id"], Qt.ItemDataRole.UserRole + 1)
                    combo.setItemData(index, entry.get("error") or label, Qt.ItemDataRole.ToolTipRole)
                combo.setCurrentIndex(-1)
                if account_id:
                    index = combo.findData(account_id, Qt.ItemDataRole.UserRole + 1)
                    combo.setCurrentIndex(index)
                else:
                    combo.setEditText(current)
                combo.lineEdit().setPlaceholderText(message or _ROOM_HINT)
                combo.setToolTip(message or _ROOM_HINT)
            finally:
                combo.blockSignals(False)

        run_bg(EA.load_accounts, done)

    def on_show(self):
        # 账号可能刚在「账号配置」里改过 → 每次切回刷新（保留手填内容）
        if not self._busy:
            self._refresh_accounts()
            self._sync_out_dir()

    def has_active_tasks(self):
        return bool(self._busy or self._accounts_loading)

    # ---------- 数据 ----------

    def _vip_room_id(self):
        text = self.vip_room.currentText().strip()
        idx = self.vip_room.currentIndex()
        # 选中下拉项时文本是「名称 · 房间号」，真正的房间号存在 itemData；
        # 手填（文本与选中项不一致）则以输入框为准。
        if idx >= 0 and text == self.vip_room.itemText(idx):
            room = self.vip_room.itemData(idx)
            return str(room or "")
        if not text or text == _ROOM_HINT:
            return ""
        m = _ROOM_LINK.search(text)
        return m.group(1) if m else text

    def _add_item(self, it):
        if it["key"] in self._keys:
            for current in self.items:
                if current["key"] == it["key"]:
                    current.update(it)
                    self._comparison.pop(it["key"], None)
                    self._render_item(current)
                    self._thumbs.request(current["url"])
                    break
            return
        self._keys.add(it["key"])
        self.items.append(it)
        li = QListWidgetItem(it["name"])
        # 图标是异步补上的：先定死格子尺寸，避免首行按「纯文字」量高后整列变小
        li.setSizeHint(QSize(104, 112))
        li.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        li.setCheckState(Qt.CheckState.Checked)
        li.setData(Qt.ItemDataRole.UserRole, it["key"])
        self.list.addItem(li)
        self._row_of[it["key"]] = li
        self._render_item(it)
        self._thumbs.request(it["url"])
        self._update_count()

    def _apply_thumb(self, url, path):
        key = DE.url_key(url)
        li = self._row_of.get(key)
        if li is None:
            return
        pix = QPixmap(path)
        if not pix.isNull():
            li.setIcon(QIcon(pix))

    def _on_item_changed(self, _item):
        self._update_count()

    def _update_count(self):
        n = len(self.items)
        checked = sum(1 for i in range(self.list.count())
                      if self.list.item(i).checkState() == Qt.CheckState.Checked)
        self.count_lbl.setText(f"已收集 {n} 个 · 已选 {checked} 个")
        counts = {state: sum(r.get("status") == state
                             for r in self._comparison.values())
                  for state in _LOCAL_LABELS}
        if self._compared_dir is None:
            self.compare_lbl.setText("尚未比对本地，拉取后自动比对，也可点击「比对本地」")
        else:
            summary = " · ".join(f"{label} {counts[state]} 个"
                                  for state, label in _LOCAL_LABELS.items())
            pending = n - len(self._comparison)
            if pending:
                summary += f" · 未比对 {pending} 个"
            self.compare_lbl.setText(summary)
        idle = not self._busy
        self.compare_btn.setEnabled(idle and bool(n))
        self.export_btn.setEnabled(idle and bool(checked))
        for button in self._selection_buttons:
            button.setEnabled(idle and bool(n))
        self._selection_buttons[2].setEnabled(idle and bool(counts["new"]))
        self._selection_buttons[3].setEnabled(idle and bool(counts["changed"]))

    def _render_item(self, it):
        li = self._row_of[it["key"]]
        result = self._comparison.get(it["key"], {})
        state = _LOCAL_LABELS.get(result.get("status"), "未比对")
        # Keep long resource IDs on one line so the comparison state stays visible.
        name = str(it["name"])
        display_name = name if len(name) <= 10 else name[:9] + "…"
        li.setText(f"{display_name}\n{state}")
        tip = [name, state]
        if result.get("local_name"):
            tip.append(f"本地：{result['local_name']}")
        if result.get("status") == "changed":
            tip.append("同名本地文件的内容不同，导出时另存并保留旧图")
        if result.get("error"):
            tip.append(result["error"])
        if it.get("nick"):
            tip.append(f"来自：{it['nick']}")
        li.setToolTip("\n".join(tip))

    def _check_all(self, on):
        if self._busy:
            return
        state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
        self.list.blockSignals(True)
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(state)
        self.list.blockSignals(False)
        self._update_count()

    def _select_local(self, state):
        if self._busy:
            return
        self._sync_out_dir()
        self.list.blockSignals(True)
        for key, li in self._row_of.items():
            checked = self._comparison.get(key, {}).get("status") == state
            li.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.list.blockSignals(False)
        self._update_count()

    def _clear_items(self):
        if self._busy:
            return
        self.list.clear()
        self.items = []
        self._keys = set()
        self._row_of = {}
        self._comparison = {}
        self._compared_dir = None
        self.status.setText("已清空列表")
        self._update_count()

    # ---------- 会员表情栏 ----------

    def _fetch_vip(self):
        if self._busy:
            return
        room = self._vip_room_id()
        if not room:
            self.app.toast("请选择已配置直播间的账号，或填写直播间号 / 链接", "warning")
            return
        self._start_operation("fetch", 0)
        self.status.setText(f"正在拉取 {room} 的会员表情栏…")

        def work():
            return DE.fetch_vip_emojis(room)

        def done(res, err=None):
            self._finish_operation()
            if err:
                self.status.setText(f"拉取失败：{err}")
                return
            res = res or {}
            items = res.get("items") or []
            added = 0
            for it in items:
                before = len(self.items)
                self._add_item(it)
                if len(self.items) > before:
                    added += 1
            if not items:
                self.status.setText(res.get("error") or "接口没有返回表情")
                return
            tip = res.get("describe") or ""
            self.status.setText(f"会员表情栏：拉到 {len(items)} 个，列表新增 {added} 个"
                                + (f" · {tip}" if tip else ""))
            self._compare_local()

        run_bg(work, done)

    # ---------- 导出 ----------

    def _sync_out_dir(self):
        out = Path(get_export_subdir_path("douyin_emoji"))
        if out != self._out_dir:
            self._comparison = {}
            self._compared_dir = None
            for it in self.items:
                self._render_item(it)
        self._out_dir = out
        self.out_lbl.setText(str(out))
        self.out_lbl.setToolTip(str(out))
        self._update_count()
        return out

    def _start_operation(self, kind, total):
        self._busy = kind
        self._cancel_event = threading.Event()
        self.vip_btn.setEnabled(False)
        self.vip_room.setEnabled(False)
        self.list.setEnabled(False)
        self.cancel_btn.setVisible(kind != "fetch")
        self.cancel_btn.setEnabled(True)
        self.progress.setVisible(True)
        self.progress.setRange(0, total)
        self.progress.setValue(0)
        self._update_count()

    def _finish_operation(self):
        self._busy = ""
        self._cancel_event = None
        self.vip_btn.setEnabled(True)
        self.vip_room.setEnabled(True)
        self.list.setEnabled(True)
        self.cancel_btn.setVisible(False)
        self.progress.setVisible(False)
        self._update_count()

    def _cancel_operation(self):
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.cancel_btn.setEnabled(False)
            self.status.setText("正在停止，已完成的结果会保留")

    def _compare_local(self):
        if self._busy or not self.items:
            return
        out = self._sync_out_dir()
        snapshot = [dict(it) for it in self.items]
        self._comparison = {}
        self._compared_dir = None
        for it in self.items:
            self._render_item(it)
        self._start_operation("compare", len(snapshot))
        cancel = self._cancel_event
        self.status.setText("比对本地中：读取导出目录并核对图片内容")

        def prog(done, total, name, ok):
            post_to_main(self._on_compare_progress, done, total, name, ok)

        def work():
            return EL.compare_items(snapshot, out, on_progress=prog, stop=cancel.is_set)

        def done(res, err=None):
            self._finish_operation()
            if self._sync_out_dir() != out:
                self.status.setText("导出目录已更改，请重新比对本地")
                return
            if err:
                self.list.blockSignals(True)
                for it in self.items:
                    self._comparison[it["key"]] = {
                        "status": "failed", "error": "本次比对未完成，请重新比对"}
                    self._render_item(it)
                    self._row_of[it["key"]].setCheckState(Qt.CheckState.Unchecked)
                self.list.blockSignals(False)
                self._compared_dir = out
                self._update_count()
                self.status.setText("比对本地失败：目录或图片不可读，请检查后重新比对")
                return
            res = res or {}
            self._comparison = {r["key"]: r for r in res.get("items", [])
                                if r.get("key") in self._row_of}
            self._compared_dir = out
            self.list.blockSignals(True)
            for it in self.items:
                self._render_item(it)
                state = self._comparison.get(it["key"], {}).get("status")
                selected = state in {"new", "changed"}
                self._row_of[it["key"]].setCheckState(
                    Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
            self.list.blockSignals(False)
            self._update_count()
            prefix = "本地比对已取消" if res.get("cancelled") else "本地比对已完成"
            self.status.setText(prefix + "；" + self.compare_lbl.text())

        run_bg(work, done)

    def _on_compare_progress(self, done, total, name, ok):
        if self._busy != "compare":
            return
        self.progress.setRange(0, total)
        self.progress.setValue(done)
        self.status.setText(f"比对本地 {done}/{total}：{name}"
                            + ("" if ok else "（未完成比对）"))

    def _open_out_dir(self):
        out = self._out_dir if self._busy else self._sync_out_dir()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(out)))

    def _export(self):
        if self._busy:
            return
        out = self._sync_out_dir()
        picked = []
        for i in range(self.list.count()):
            li = self.list.item(i)
            if li.checkState() != Qt.CheckState.Checked:
                continue
            key = li.data(Qt.ItemDataRole.UserRole)
            picked.extend([it for it in self.items if it["key"] == key])
        if not picked:
            self.app.toast("没有勾选要导出的表情", "warning")
            return
        self._start_operation("export", len(picked))
        cancel = self._cancel_event

        def prog(done, total, name, ok):
            post_to_main(self._on_export_progress, done, total, name, ok)

        def work():
            return DE.download_items(picked, out, on_progress=prog, stop=cancel.is_set)

        def done(res, err=None):
            self._finish_operation()
            if err:
                self.status.setText("导出失败：目录或图片不可用，请检查后重试；已有文件保留")
                return
            res = res or {}
            ok = len(res.get("saved") or [])
            bad = len(res.get("failed") or [])
            skipped = len(res.get("skipped") or [])
            if self._sync_out_dir() != out:
                self.status.setText(f"已导出 {ok} 个到任务开始时的目录：{out}；当前目录已更改，请重新比对")
                return
            self.list.blockSignals(True)
            for result in res.get("results", []):
                key = result.get("key")
                if key in self._row_of and result.get("status") in {"saved", "skipped"}:
                    self._comparison[key] = dict(result, status="existing")
                    self._row_of[key].setCheckState(Qt.CheckState.Unchecked)
            for it in self.items:
                self._render_item(it)
            self.list.blockSignals(False)
            self._compared_dir = out
            self._update_count()
            prefix = "已取消" if res.get("cancelled") else "导出已完成"
            self.status.setText(f"{prefix}：导出 {ok} 个，已存在跳过 {skipped} 个，失败 {bad} 个；{out}")

        run_bg(work, done)

    def _on_export_progress(self, done, total, name, ok):
        if self._busy != "export":
            return
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        self.status.setText(f"导出中 {done}/{total}：{name}" + ("" if ok else "（失败）"))

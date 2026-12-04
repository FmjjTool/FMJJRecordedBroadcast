"""继续操作页（PySide6 版）：外部软件/链接启动器 4×3 分页面板 + 配置管理。

对应原版 gui/toolbox_pages.py LauncherPage：
- 功能 tab：4×3 面板（每页 12 项），超过 12 项自动分页——‹ › 按钮/页码指示/滚轮滑动翻页；
  点击启动；软件/链接区分底色；支持 150px 图标
- 设置 tab：每项 名称/路径 输入（实时同步）+ 图标预览与选择 + 上移/下移/删除
  + 每项独立「跟随进程树」勾选 + 添加软件 / 添加链接 / 保存并刷新面板
- 启动：http/https 链接 → 浏览器；文件 → os.startfile（不存在则警告）
- 跟随进程树：按每项勾选决定；勾选项启动后纳入 Job Object，本工具退出时整棵进程树一并关闭
"""

import os
import threading
import time
import webbrowser
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QIcon, QPalette, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QScrollArea, QSizePolicy,
    QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from toolbox.config_manager import load_convert_config, save_convert_config

from gui_qt import common, theme
from gui_qt.navigation import line_icon
from gui_qt.pages.base import BasePage
from toolbox.process_tree import (
    assign_job, close_job, create_kill_job, create_suspended_process,
    is_fully_qualified_windows_path, resume_suspended_process,
    terminate_job_preserving_handle,
)

CARD_SOFT_QSS = (
    "QToolButton { background: palette(alternate-base);"
    " border: 1px solid palette(shadow);"
    " border-radius: 16px; font-size: 12px; color: palette(text); padding: 6px; }"
    "QToolButton:hover { background: palette(midlight); }")
CARD_LINK_QSS = (
    "QToolButton { background: palette(midlight);"
    " border: 1px solid palette(shadow);"
    " border-radius: 16px; font-size: 12px; color: palette(link-visited); padding: 6px; }"
    "QToolButton:hover { background: palette(alternate-base);"
    " border-color: palette(link-visited); }")

# 图标浮动缩放区间：下限保证小窗口也清晰可见，上限防止大窗口溢出卡片
ICON_MIN, ICON_MAX = 88, 168
_LINKED_BLOCKED = threading.Event()
_RETAINED_LINKED = []


@dataclass
class _LinkedProcess:
    job: object
    proc: object
    assigned: bool
    terminated: bool = False
    job_close_attempted: bool = False
    job_close_ok: bool = False
    cleanup_failed: bool = False
    job_pending: bool = False
    creation_pending: bool = False
    assignment_pending: bool = False


def _retain_linked_cleanup(record):
    """Keep uncertain native ownership reachable without retrying its number."""
    record.cleanup_failed = True
    _LINKED_BLOCKED.set()
    if not any(item is record for item in _RETAINED_LINKED):
        _RETAINED_LINKED.append(record)


class _CardButton(QToolButton):
    """启动器卡片：图标在上文字在下，图标尺寸随卡片大小浮动缩放（固定下限/上限）。

    QToolButton 默认水平 size policy 是 Fixed，卡片会被锁死在 sizeHint 宽度
    （无图标时塌缩到几十像素），必须显式 Expanding 才能撑满网格格子。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pix = None
        self.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(150)
        self.setMinimumWidth(150)

    def set_icon_pixmap(self, pix: QPixmap):
        self._pix = pix
        self._apply_icon_size()

    def _apply_icon_size(self):
        if self._pix is None or self._pix.isNull():
            return
        side = max(ICON_MIN, min(ICON_MAX, min(self.width(), self.height()) - 64))
        self.setIcon(QIcon(self._pix.scaled(
            side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation)))
        self.setIconSize(QSize(side, side))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_icon_size()


class LauncherPage(BasePage):
    PAGE_SIZE = 12  # 每页 4×3

    def __init__(self, app):
        super().__init__(app)
        self.items = load_convert_config().get("launcher_items", [])
        # Job handle 与 leader 的所有权记录；不确定收尾项保持可达。
        self._linked = []
        self._page = 0  # 当前面板页码（0 起）
        self._icon_events = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)

        # 进程树控制行（跟随与否改为每项单独勾选）
        tree_row = QHBoxLayout()
        hint = QLabel("跟随进程树为每项单独设置：在「设置」页配置行勾选，"
                      "勾选项启动后纳入进程树，本工具退出时一并关闭")
        hint.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")
        hint.setWordWrap(True)
        tree_row.addWidget(hint, 1)
        self.stop_all_btn = QPushButton("停止已链接软件")
        self.stop_all_btn.setProperty("variant", "danger")
        self.stop_all_btn.clicked.connect(self._stop_all_linked)
        tree_row.addWidget(self.stop_all_btn)
        self.linked_lbl = QLabel(
            "", styleSheet="color: palette(placeholder-text); font-size: 11px;")
        tree_row.addWidget(self.linked_lbl)
        layout.addLayout(tree_row)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.tabs.addTab(self._build_panel(), "功能")
        self.tabs.addTab(self._build_config(), "设置")
        self._refresh_panel()
        self._refresh_linked_lbl()

    # ==================== 功能 tab（4×3 面板） ====================

    def _build_panel(self):
        w = QWidget()
        # 面板本体接滚轮：下滑=下一页，上滑=上一页（单页时无效）
        self._panel_host = w
        w.installEventFilter(self)
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)

        # 分页导航行（单页时整体隐藏）
        self.page_nav = QWidget()
        nav = QHBoxLayout(self.page_nav)
        nav.setContentsMargins(2, 0, 2, 0)
        self.prev_btn = QPushButton("上一页")
        self.prev_btn.setIconSize(QSize(16, 16))
        self.on_theme_changed()
        self.prev_btn.setFixedHeight(26)
        self.prev_btn.clicked.connect(lambda: self._goto_page(self._page - 1))
        nav.addWidget(self.prev_btn)
        nav.addStretch(1)
        self.page_lbl = QLabel("")
        self.page_lbl.setStyleSheet(
            "color: palette(placeholder-text); font-size: 12px;")
        nav.addWidget(self.page_lbl)
        nav.addStretch(1)
        self.next_btn = QPushButton("下一页 ›")
        self.next_btn.setFixedHeight(26)
        self.next_btn.clicked.connect(lambda: self._goto_page(self._page + 1))
        nav.addWidget(self.next_btn)
        v.addWidget(self.page_nav)

        self.panel_grid = QGridLayout()
        self.panel_grid.setSpacing(8)
        v.addLayout(self.panel_grid, 1)
        return w

    def on_theme_changed(self):
        self.prev_btn.setIcon(line_icon(
            "arrow_left", theme.current_palette().color(QPalette.ButtonText).name(), 16))

    def _page_count(self) -> int:
        return max(1, -(-len(self.items) // self.PAGE_SIZE))

    def _goto_page(self, page: int):
        """翻页（clamp 到有效范围），页码变化时刷新面板。"""
        p = max(0, min(page, self._page_count() - 1))
        if p != self._page:
            self._page = p
            self._refresh_panel()

    def eventFilter(self, watched, event):
        # 功能面板滚轮滑动翻页（wheel 事件从卡片逐级冒泡到面板本体）
        if watched is self._panel_host and event.type() == QEvent.Wheel:
            dy = event.angleDelta().y()
            if dy < 0:
                self._goto_page(self._page + 1)
            elif dy > 0:
                self._goto_page(self._page - 1)
            return True
        return super().eventFilter(watched, event)

    def _refresh_panel(self):
        icons = []
        while self.panel_grid.count():
            item = self.panel_grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        pages = self._page_count()
        self._page = max(0, min(self._page, pages - 1))
        start = self._page * self.PAGE_SIZE
        shown = min(len(self.items) - start, self.PAGE_SIZE)
        for i in range(shown):
            abs_idx = start + i  # 绝对索引（跨页点击仍指向正确条目）
            item = self.items[abs_idx]
            row, col = divmod(i, 4)
            name = item.get("name", f"软件{abs_idx + 1}")
            icon = item.get("icon", "")
            is_link = item.get("type") == "link"

            cell = QFrame()
            cv = QVBoxLayout(cell)
            cv.setContentsMargins(0, 0, 0, 0)
            cv.setSpacing(2)

            # 卡片：图标在上文字在下、撑满格子，图标尺寸随卡片浮动（固定 88~168px 区间）
            card = _CardButton()
            card.setCursor(Qt.PointingHandCursor)
            card.setStyleSheet(CARD_LINK_QSS if is_link else CARD_SOFT_QSS)
            pix = None
            if pix is None or pix.isNull():
                pix = line_icon("link" if is_link else "package",
                                theme.color("link"), ICON_MIN).pixmap(ICON_MIN, ICON_MIN)
            card.set_icon_pixmap(pix)
            if icon:
                icons.append((icon, card))
            card.setText(name)
            card.clicked.connect(lambda _c=False, idx=abs_idx: self._launch_item(idx))
            cv.addWidget(card, 1)

            self.panel_grid.addWidget(cell, row, col)
        self._load_icons(icons, 'panel', ICON_MAX)
        # 补满空格子保持网格均匀
        for i in range(shown, self.PAGE_SIZE):
            row, col = divmod(i, 4)
            self.panel_grid.addWidget(QWidget(), row, col)
        # 行列均分拉伸：卡片撑满整个面板（原挤在顶部留大片空白）
        for r in range(3):
            self.panel_grid.setRowStretch(r, 1)
        for c in range(4):
            self.panel_grid.setColumnStretch(c, 1)
        # 分页导航：单页隐藏；多页显示页码并按边界禁用
        if pages > 1:
            self.page_nav.setVisible(True)
            self.page_lbl.setText(f"第 {self._page + 1} / {pages} 页 · 共 {len(self.items)} 项")
            self.prev_btn.setEnabled(self._page > 0)
            self.next_btn.setEnabled(self._page < pages - 1)
        else:
            self.page_nav.setVisible(False)

    def _set_item_linked(self, idx, state):
        if 0 <= idx < len(self.items):
            # stateChanged 载荷可能是 int 或 CheckState 枚举（PySide6 版本差异），统一取值
            val = getattr(state, "value", state)
            self.items[idx]["linked"] = bool(val)
            self._persist_items()

    def _persist_items(self):
        cfg = load_convert_config()
        cfg["launcher_items"] = self.items
        save_convert_config(cfg)

    def _launch_item(self, idx):
        if not (0 <= idx < len(self.items)):
            return
        item = self.items[idx]
        path = item.get("path", "")
        if not isinstance(path, str) or not path:
            self.app.toast("程序路径无效", "error")
            return
        linked = bool(item.get("linked", True))
        # 链接模式：http/https 链接直接跳浏览器（无进程树概念）
        if path.lower().startswith(("http://", "https://")):
            try:
                webbrowser.open(path)
            except Exception as e:
                self.app.toast(f"打开失败: {str(e)[:60]}", "error")
            return
        extension = os.path.splitext(path)[1].lower()
        if extension in (".bat", ".cmd"):
            self.app.toast("不支持启动批处理文件", "error")
            return
        if not is_fully_qualified_windows_path(path):
            self.app.toast("程序路径必须是绝对路径", "error")
            return
        if not os.path.isfile(path):
            self.app.toast(f"文件不存在: {path}", "error")
            return
        if linked:
            self._launch_linked(path)
        else:
            try:
                os.startfile(path)  # noqa: S606 (Windows) 用户显式选择独立启动
            except Exception:
                self.app.toast("启动失败，系统未能打开所选文件", "error")

    def _launch_linked(self, path):
        """先挂入 KILL_ON_JOB_CLOSE Job，再恢复新建的暂停进程。"""
        if (not isinstance(path, str) or not path
                or os.path.splitext(path)[1].lower() not in (".exe", ".com")
                or not is_fully_qualified_windows_path(path)):
            self.app.toast("跟随进程树仅支持绝对路径 EXE / COM 文件", "error")
            return
        if not os.path.isfile(path):
            self.app.toast("所选程序文件不存在", "error")
            return

        if _LINKED_BLOCKED.is_set():
            self.app.toast("进程树收尾尚未确认，已拒绝继续启动", "error")
            return

        record = _LinkedProcess(None, None, False)
        self._linked.append(record)
        stage = "tree"
        try:
            record.job_pending = True
            record.job = create_kill_job()
            record.job_pending = False
            if not record.job:
                raise OSError("job creation was refused")
            stage = "start"
            record.creation_pending = True
            record.proc = create_suspended_process(path)
            record.creation_pending = False
            if record.proc is None:
                raise OSError("suspended process creation was refused")
            stage = "assign"
            record.assignment_pending = True
            assigned = assign_job(record.job, record.proc)
            record.assignment_pending = False
            if not assigned:
                raise OSError("job assignment was refused")
            record.assigned = True
            stage = "resume"
            if not resume_suspended_process(record.proc):
                raise OSError("process resume was refused")
        except BaseException as error:
            if record.job_pending or record.creation_pending or record.assignment_pending:
                _retain_linked_cleanup(record)
            cleaned = self._finish_linked_record(record)
            if cleaned:
                self._linked = [item for item in self._linked if item is not record]
            self._refresh_linked_lbl()
            if stage == "tree":
                message = "无法建立进程树保护，已拒绝启动"
            elif stage == "start":
                message = "启动失败，系统未能创建所选程序"
            elif stage == "assign":
                message = ("进程树绑定失败，启动已拒绝；收尾未确认，所有权已保留"
                           if not cleaned else "进程树绑定失败，启动已拒绝")
            else:
                message = ("无法安全恢复所选程序；收尾未确认，所有权已保留"
                           if not cleaned else "无法安全恢复所选程序，已拒绝启动")
            self.app.toast(message, "error")
            if not isinstance(error, Exception):
                raise
            return
        self.app.toast(f"已启动（跟随进程树）: {os.path.basename(path)}", "success")
        self._refresh_linked_lbl()

    @staticmethod
    def _proc_exited(proc):
        try:
            return proc.poll() is not None
        except BaseException:
            return False

    @staticmethod
    def _release_exited_proc_handles(proc):
        """Retain ownership if native process handles could not be closed."""
        release = getattr(proc, "release_exited_handles", None)
        if not callable(release):
            return True
        try:
            return bool(release())
        except BaseException:
            return False

    @staticmethod
    def _proc_has_open_handles(proc):
        has_open_handles = getattr(proc, "has_open_handles", None)
        if not callable(has_open_handles):
            return False
        try:
            return bool(has_open_handles())
        except BaseException:
            return True

    @staticmethod
    def _stop_unassigned_process(proc):
        """Stop a suspended child that never entered a Job or was resumed."""
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
            return proc.poll() is not None
        except BaseException:
            return False

    @staticmethod
    def _close_linked_job(record):
        if record.job is None:
            return True
        if record.job_close_attempted:
            return record.job_close_ok
        record.job_close_attempted = True
        try:
            record.job_close_ok = bool(close_job(record.job))
        except BaseException:
            record.job_close_ok = False
        if record.job_close_ok:
            record.job = None
            return True
        _retain_linked_cleanup(record)
        return False

    def _finish_linked_record(self, record):
        """Release ownership only after tree termination and leader exit confirm."""
        try:
            ok = True
            if (record.assigned or record.assignment_pending) and record.job is not None:
                if not record.job_close_attempted:
                    if not record.terminated:
                        try:
                            record.terminated = bool(terminate_job_preserving_handle(record.job))
                        except BaseException:
                            record.terminated = False
                        if not record.terminated:
                            _retain_linked_cleanup(record)
                            ok = False
                    if not self._close_linked_job(record):
                        ok = False
                elif not record.job_close_ok:
                    ok = False
                if record.job is None:
                    record.assigned = False
                    record.assignment_pending = False
            if record.proc is not None:
                if (not self._proc_exited(record.proc)
                        and not self._stop_unassigned_process(record.proc)):
                    ok = False
                elif self._release_exited_proc_handles(record.proc):
                    record.proc = None
                else:
                    ok = False
            if record.job is not None and not (record.assigned or record.assignment_pending):
                if not self._close_linked_job(record):
                    ok = False
            if not ok:
                _retain_linked_cleanup(record)
            return (ok and not record.cleanup_failed and not record.job_pending
                    and not record.creation_pending and not record.assignment_pending
                    and record.job is None and record.proc is None)
        except BaseException:
            _retain_linked_cleanup(record)
            return False

    def _refresh_linked_lbl(self):
        # Keep every Job handle: the leader may exit while descendants remain.
        # Records without a Job can be dropped only after the leader is confirmed
        # exited; poll failures remain owned and visible.
        self._linked = [record for record in self._linked
                        if record.job is not None or record.proc is None
                        or not self._proc_exited(record.proc)
                        or self._proc_has_open_handles(record.proc)]
        n = len(self._linked)
        self.linked_lbl.setText(f"已跟踪 {n} 个进程树/待清理项" if n else "")
        self.stop_all_btn.setEnabled(n > 0)

    def _stop_all_linked(self):
        """手动停止：终止全部已链接进程树。"""
        self._stop_all_linked_silent()
        self._refresh_linked_lbl()
        if self._linked:
            self.app.toast(f"仍有 {len(self._linked)} 项未确认清理；所有权已保留", "error")
        else:
            self.app.toast("已确认停止全部已链接进程树", "success")

    def shutdown(self):
        """软件退出：取消图标任务并跟随进程树关闭已链接软件。"""
        self.on_unload()
        self._stop_all_linked_silent()
        super().shutdown()

    def has_active_tasks(self):
        # Keep the owner alive while any Job handle or uncertain process remains.
        return bool(self._linked)

    def _stop_all_linked_silent(self):
        remaining = []
        for record in self._linked:
            if not self._finish_linked_record(record):
                remaining.append(record)
        self._linked = remaining

    def on_show(self):
        # 切回页面时同步已链接进程状态（软件可能已被用户手动关闭）
        self._refresh_linked_lbl()

    # ==================== 设置 tab（配置管理） ====================

    def _build_config(self):
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(6, 6, 6, 6)

        self.cfg_scroll = QScrollArea()
        self.cfg_scroll.setWidgetResizable(True)
        self.cfg_widget = QWidget()
        self.cfg_layout = QVBoxLayout(self.cfg_widget)
        self.cfg_layout.setAlignment(Qt.AlignTop)
        self.cfg_layout.setSpacing(4)
        self.cfg_scroll.setWidget(self.cfg_widget)
        v.addWidget(self.cfg_scroll, 1)

        bar = QHBoxLayout()
        add_btn = QPushButton("添加软件")
        add_btn.clicked.connect(self._add_item)
        bar.addWidget(add_btn)
        link_btn = QPushButton("添加链接")
        link_btn.setProperty("variant", "secondary")
        link_btn.clicked.connect(self._add_link)
        bar.addWidget(link_btn)
        save_btn = QPushButton("保存并刷新面板")
        save_btn.setProperty("variant", "primary")
        save_btn.clicked.connect(self._save_and_refresh)
        bar.addWidget(save_btn)
        bar.addStretch(1)
        v.addLayout(bar)
        self._refresh_config_cards()
        return w

    def _mini_btn(self, text, tip, slot, danger=False):
        b = QPushButton(text)
        b.setToolTip(tip)
        # 加大尺寸：原 34×26 在 1100 宽左右会挤成一团；
        # 这里保留原风格（白底圆角），但保证最小可视尺寸，文字更清晰
        b.setFixedSize(60, 28)
        b.setCursor(Qt.PointingHandCursor)
        if danger:
            b.setStyleSheet(
                common.icon_btn_style(True, "background: palette(light);"
                    " color: palette(bright-text); border: 1px solid palette(mid);"
                    " border-radius: 4px; font-weight: bold;")
                + "QPushButton:hover { background: palette(midlight); }")
        else:
            b.setStyleSheet(
                common.icon_btn_style(True, "background: palette(base);"
                    " color: palette(window-text); border: 1px solid palette(mid);"
                    " border-radius: 4px; font-size: 12px;")
                + "QPushButton:hover { background: palette(alternate-base);"
                " border-color: palette(link); }")
        b.clicked.connect(slot)
        return b

    def _refresh_config_cards(self):
        """设置 Tab 行：
        左侧 checkbox（跟随进程树） → 浏览 → （强标「高级」入口） →
        清空项配置 → 上移 → 下移 → 删除。
        按钮尺寸已放大，并给浏览按钮使用统一的文件夹图标。
        """
        while self.cfg_layout.count():
            item = self.cfg_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._icon_refs = []
        icons = []
        for i, item in enumerate(self.items):
            is_link = item.get("type") == "link"
            card = QFrame()
            card.setObjectName("linkCard" if is_link else "softCard")
            # 用 objectName 限定样式，避免 QWidget 选择器污染子控件
            card.setStyleSheet(
                "QFrame#linkCard { background: palette(midlight); border-radius: 6px; }"
                if is_link else
                "QFrame#softCard { background: palette(alternate-base);"
                " border-radius: 6px; }")
            h = QHBoxLayout(card)
            h.setContentsMargins(10, 6, 8, 6)
            h.setSpacing(6)

            drag_lbl = QLabel("⋮⋮")
            drag_lbl.setStyleSheet(
                "color: palette(placeholder-text); background: transparent; border: none;")
            drag_lbl.setFixedWidth(18)
            h.addWidget(drag_lbl)

            # 名称输入（实时同步）
            name_entry = QLineEdit(item.get("name", ""))
            name_entry.setFixedWidth(110)
            name_entry.setPlaceholderText("名称")
            name_entry.textChanged.connect(
                lambda t, idx=i: self._on_item_change(idx, "name", t))
            h.addWidget(name_entry)

            # 图标预览（小）
            icon_path = item.get("icon", "")
            icon_lbl = QLabel("")
            icon_lbl.setFixedSize(28, 24)
            icon_lbl.setAlignment(Qt.AlignCenter)
            icon_lbl.setStyleSheet("background: transparent; border: none;")
            if icon_path:
                icons.append((icon_path, icon_lbl))
            h.addWidget(icon_lbl)

            # 路径输入（实时同步）
            path_entry = QLineEdit(item.get("path", ""))
            path_entry.setPlaceholderText("http/https 链接" if is_link else "程序路径")
            path_entry.textChanged.connect(
                lambda t, idx=i: self._on_item_change(idx, "path", t))
            h.addWidget(path_entry, 1)

            # 浏览（路径右侧；放在操作按钮的最左，方便"对准路径"操作）
            if not is_link:
                h.addWidget(self._mini_btn(
                    "浏览", "选择程序文件",
                    lambda _c=False, e=path_entry, idx=i: self._browse_file(e, idx)))
            # 第二位起依次：跟随进程树 → 清空 → 上移 → 下移 → 删除
            if not is_link:
                cb = QCheckBox("跟随进程树")
                cb.setToolTip("跟随进程树：本工具退出时该项启动的软件整树一并关闭")
                cb.setChecked(item.get("linked", True))
                cb.stateChanged.connect(
                    lambda st, idx=i: self._set_item_linked(idx, st))
                h.addWidget(cb)
            h.addWidget(self._mini_btn(
                "清空", "清空该项的名称 / 路径 / 图标等配置",
                lambda _c=False, idx=i: self._clear_item(idx)))
            h.addWidget(self._mini_btn(
                "上移", "与上一项交换位置",
                lambda _c=False, idx=i: self._move_launcher_item(idx, -1)))
            h.addWidget(self._mini_btn(
                "下移", "与下一项交换位置",
                lambda _c=False, idx=i: self._move_launcher_item(idx, 1)))
            h.addWidget(self._mini_btn(
                "删除", "删除该项",
                lambda _c=False, idx=i: self._delete_launcher_item(idx), danger=True))

            self.cfg_layout.addWidget(card)
        self._load_icons(icons, 'config', 22)

    def _load_icons(self, entries, kind, side):
        """Decode bounded icon batches outside Qt; late results cannot replace a refresh."""
        previous = self._icon_events.pop(kind, None)
        if previous is not None:
            previous.set()
        if not entries:
            return
        cancelled = threading.Event()
        self._icon_events[kind] = cancelled
        deadline = time.monotonic() + 15.0
        entries = tuple(entries[:128])

        def check():
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise ValueError('图标读取已取消或超过时间预算')

        def work():
            from toolbox.image_safety import image_raster, read_image_bytes
            results = []
            remaining = 64 * 1024 * 1024
            for index, (path, _target) in enumerate(entries):
                check()
                if remaining <= 0:
                    break
                try:
                    data = read_image_bytes(path, min(20 * 1024 * 1024, remaining), check)
                    remaining -= len(data)
                    raster = image_raster(data, side=side,
                        allowed_formats=('PNG', 'JPEG', 'WEBP', 'BMP', 'GIF', 'ICO', 'TIFF'),
                        timeout=max(0.000001, min(10.0, deadline - time.monotonic())), check=check)
                except Exception:
                    check()
                    continue
                results.append((index, raster))
            check()
            return results

        def done(results, error):
            if cancelled.is_set() or self._icon_events.get(kind) is not cancelled:
                return
            self._icon_events.pop(kind, None)
            if error or results is None:
                return
            from gui_qt.safe_image import qimage_from_raster
            from shiboken6 import isValid
            for index, raster in results:
                target = entries[index][1]
                if not isValid(target):
                    continue
                pixmap = QPixmap.fromImage(qimage_from_raster(raster))
                if kind == 'panel':
                    target.set_icon_pixmap(pixmap)
                else:
                    target.setPixmap(pixmap)
                    self._icon_refs.append(pixmap)

        common.run_bg(work, done, owner=self)

    def on_unload(self):
        for cancelled in self._icon_events.values():
            cancelled.set()
        self._icon_events.clear()
        super().on_unload()

    def _on_item_change(self, idx, key, value):
        if 0 <= idx < len(self.items):
            self.items[idx][key] = value

    def _browse_file(self, entry, idx):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择程序", "", "可执行文件 (*.exe);;所有文件 (*.*)")
        if path and 0 <= idx < len(self.items):
            entry.setText(path)
            self.items[idx]["path"] = path

    def _clear_item(self, idx):
        """清空按钮：清空该项的 name/path/icon，linked 保留默认 True。

        不弹二次确认（外已有 删除按钮做危险操作，避免两个高危动作堆叠）。
        清空后点「保存并刷新面板」立即生效。
        """
        if not (0 <= idx < len(self.items)):
            return
        self.items[idx]["name"] = ""
        self.items[idx]["path"] = ""
        self.items[idx]["icon"] = ""
        self._refresh_config_cards()
        self.app.toast("已清空该项配置（未保存，点底部「保存并刷新面板」生效）", "info")

    def _add_item(self):
        self.items.append({"name": "", "path": "", "icon": "", "linked": True})
        self._refresh_config_cards()

    def _add_link(self):
        self.items.append({"name": "", "path": "", "icon": "", "type": "link"})
        self._refresh_config_cards()

    def _move_launcher_item(self, idx, direction):
        new_idx = idx + direction
        if 0 <= new_idx < len(self.items):
            self.items.insert(new_idx, self.items.pop(idx))
            self._refresh_config_cards()

    def _delete_launcher_item(self, idx):
        if 0 <= idx < len(self.items):
            self.items.pop(idx)
            self._refresh_config_cards()

    def _save_and_refresh(self):
        self._persist_items()
        self._refresh_config_cards()
        self._refresh_panel()
        self.app.toast("软件面板已更新", "success")

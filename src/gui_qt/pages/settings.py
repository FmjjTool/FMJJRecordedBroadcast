"""全局设置页（PySide6 版，对应原版 gui/global_settings.py）。

- 默认工作目录（set_work_dir + 全局广播 on_dir_changed）
- 统一导出目录（set_export_dir，目录不存在自动创建）
- FFmpeg 位置与依赖检测、缓存清理
- 关于（制作歆慕 / B站主页 / 官方网站）
"""

import os
import re
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTime, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QProgressBar, QPushButton, QScrollArea, QTimeEdit, QToolButton, QVBoxLayout,
    QWidget, QFrame, QSpinBox,
)
from PySide6.QtGui import QPixmap

from image_sorter.core.cache_manager import CacheManager
from toolbox.config_manager import (
    get_export_dir, load_convert_config,
    has_date_subfolders, save_convert_config, set_export_dir, set_ffmpeg_path,
    set_work_dir,
)
from toolbox.utils import (find_ffmpeg_exe, find_ffprobe_exe, format_size,
                           invalidate_ffmpeg_cache)
from toolbox import edition, startup_registration, updater
from version import APP_VERSION

from gui_qt.auto_hide_label import AutoHideLabel
from gui_qt.common import FlowLayout, post_to_main, run_bg
from gui_qt.local_llm_panel import LocalLlmComponentsPanel
from gui_qt.pages.backup_panel import BackupPanel
from gui_qt.pages.base import BasePage
from gui_qt.toolbox_common import ToolSectionCard


# FFmpeg 一键下载源：gyan.dev 是 ffmpeg.org 下载页指向的 Windows 官方构建站，
# 固定 9.1 essentials 包；实际下载与独立 SHA-256 校验由安装用例负责。
FFMPEG_DOWNLOAD_PAGE = "https://www.gyan.dev/ffmpeg/builds/"


def _extract_ffmpeg_binaries(zip_path, target):
    """兼容既有调用；执行边界始终校验固定包并原子发布。"""
    from toolbox.component_install import extract_ffmpeg
    return extract_ffmpeg(zip_path, target)


class _SettingsScrollArea(QScrollArea):
    """宽度跟随视口；换行标签的期望高度按实际宽度重算，窄窗口不压扁卡片裁字。"""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_content()
        callback = getattr(self, "on_width_changed", None)
        if callback is not None:
            callback(self.viewport().width())

    def sync_content(self):
        body = self.widget()
        if body is None or body.layout() is None:
            return
        width = max(1, self.viewport().width())
        need = body.layout().heightForWidth(width)
        if need <= 0:
            need = body.sizeHint().height()
        body.setMinimumHeight(max(need, self.viewport().height()))


class _ComponentsSectionCard(ToolSectionCard):
    """设置页组件区：整行标题切换展开状态，不影响其他页面的共享卡片。"""

    def __init__(self, title, icon):
        super().__init__(title, icon=icon)
        self.setAttribute(Qt.WA_Hover, True)
        self.setProperty("componentsCard", True)
        self.setStyleSheet(
            "QFrame#toolSectionCard[componentsCard=\"true\"]:hover {"
            " background: palette(alternate-base); }")
        layout = self.layout()
        layout.removeItem(self.heading_layout)
        layout.removeItem(self.content_layout)
        self.heading_layout.setParent(None)
        self.content_layout.setParent(None)

        self.toggle_button = QPushButton(self)
        self.toggle_button.setObjectName("settingsComponentsToggle")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setCursor(Qt.PointingHandCursor)
        self.toggle_button.setAccessibleName(title)
        self.toggle_button.setMinimumHeight(24)
        self.toggle_button.setStyleSheet(
            "QPushButton#settingsComponentsToggle,"
            "QPushButton#settingsComponentsToggle:hover {"
            " background: transparent; border: 1px solid transparent; padding: 0; }")
        header = QHBoxLayout(self.toggle_button)
        header.setContentsMargins(0, 0, 0, 0)
        header.addLayout(self.heading_layout, 1)
        for label in (self.icon_label, self.title_label):
            if label is not None:
                label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._arrow = QToolButton(self.toggle_button)
        self._arrow.setAutoRaise(True)
        self._arrow.setFocusPolicy(Qt.NoFocus)
        self._arrow.setAttribute(Qt.WA_TransparentForMouseEvents)
        header.addWidget(self._arrow)
        layout.addWidget(self.toggle_button)

        self.content_widget = QWidget(self)
        self.content_widget.setLayout(self.content_layout)
        layout.addWidget(self.content_widget)
        self.toggle_button.toggled.connect(self._set_expanded)
        self._set_expanded(False)

    def _set_expanded(self, expanded):
        self.content_widget.setVisible(expanded)
        self._arrow.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.toggle_button.setToolTip("收起组件" if expanded else "展开组件")
        self.updateGeometry()


class GlobalSettingsPage(BasePage):
    def __init__(self, app):
        super().__init__(app)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)

        # 可滚动内容
        scroll = _SettingsScrollArea()
        self.scroll = scroll
        scroll.setWidgetResizable(True)
        body = QWidget()
        v = QVBoxLayout(body)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        self._section_cards = []  # [(card, icon_name)] 供主题切换时重绘图标

        # ---- 目录设置 ----
        card = self._section_card("目录设置", "folder")
        workdir_title = QLabel("默认工作文件夹")
        workdir_title.setProperty("role", "sectionTitle")
        card.content_layout.addWidget(workdir_title)
        wd_row = QHBoxLayout()
        self.workdir_entry = QLineEdit()
        self.workdir_entry.setPlaceholderText("工作目录路径")
        wd_row.addWidget(self.workdir_entry, 1)
        wd_row.addWidget(self._btn("浏览...", self._browse))
        wd_row.addWidget(self._btn("保存", self._save))
        self.workdir_lock_cb = QCheckBox("锁定工作文件夹")
        self.workdir_lock_cb.setToolTip("锁定后拖入文件夹不会改变此目录，直到解锁")
        wd_row.addWidget(self.workdir_lock_cb)
        card.content_layout.addLayout(wd_row)
        self.workdir_status = QLabel("")
        self.workdir_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(self.workdir_status)

        exportdir_title = QLabel("统一导出目录（音乐/已获取/信息获取数据导出）")
        exportdir_title.setProperty("role", "sectionTitle")
        card.content_layout.addWidget(exportdir_title)
        ex_row = QHBoxLayout()
        self.exportdir_entry = QLineEdit()
        self.exportdir_entry.setPlaceholderText("导出目录路径（默认 download/）")
        ex_row.addWidget(self.exportdir_entry, 1)
        ex_row.addWidget(self._btn("浏览...", self._browse_export))
        ex_row.addWidget(self._btn("保存", self._save_export))
        self.exportdir_lock_cb = QCheckBox("锁定导出文件夹")
        self.exportdir_lock_cb.setToolTip("锁定后拖入文件夹不会改变此目录，直到解锁")
        ex_row.addWidget(self.exportdir_lock_cb)
        card.content_layout.addLayout(ex_row)
        self.exportdir_status = QLabel("")
        self.exportdir_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(self.exportdir_status)
        v.addWidget(card)
        # 文件夹锁定：改动即保存（拖入文件夹不改变，直到解锁）
        self.workdir_lock_cb.toggled.connect(self._on_workdir_lock_changed)
        self.exportdir_lock_cb.toggled.connect(self._on_exportdir_lock_changed)

        # ---- 主题自动切换（跟随系统 / 定时黑白） ----
        card = self._section_card("主题自动切换（跟随系统 / 定时黑白）", "palette")
        theme_options = FlowLayout(spacing=8, center_items=True)
        self.follow_sys_cb = QCheckBox("跟随系统深浅色")
        self.follow_sys_cb.setToolTip(
            "浅色/深色切换时自动跟随系统；与定时切换互斥，手动切换会关闭本功能")
        theme_options.addWidget(self.follow_sys_cb)
        self.sched_enable = QCheckBox("启用定时切换")
        self.sched_enable.setToolTip(
            "到点自动切换主题；启用期间手动切换会被拉回，关闭后恢复手动")
        theme_options.addWidget(self.sched_enable)
        self.sched_light = QTimeEdit()
        self.sched_light.setDisplayFormat("HH:mm")
        self.sched_light.setFixedWidth(96)
        self.sched_dark = QTimeEdit()
        self.sched_dark.setDisplayFormat("HH:mm")
        self.sched_dark.setFixedWidth(96)
        for label, editor in (("浅色时间:", self.sched_light),
                              ("深色时间:", self.sched_dark)):
            # 标签与时间输入作为一组换行，宽窗时紧邻开关排列。
            group = QWidget()
            row = QHBoxLayout(group)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(QLabel(label))
            row.addWidget(editor)
            theme_options.addWidget(group)
        theme_options.addWidget(self._btn("保存", self._save_theme_schedule_clicked))
        card.content_layout.addLayout(theme_options)
        self.sched_status = QLabel("")
        self.sched_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(self.sched_status)
        v.addWidget(card)

        # ---- 全局页面背景图片 ----
        card = self._section_card("页面背景图片", "image")
        self.background_image_cb = QCheckBox("启用自定义背景图片")
        self.background_image_cb.setToolTip("将所选图片以淡化效果铺在主窗口左侧栏、顶部栏和右侧页面后方。")
        card.content_layout.addWidget(self.background_image_cb)
        background_row = QHBoxLayout()
        self.background_image_entry = QLineEdit()
        self.background_image_entry.setReadOnly(True)
        self.background_image_entry.setPlaceholderText("尚未选择图片")
        background_row.addWidget(self.background_image_entry, 1)
        background_row.addWidget(self._btn("选择图片...", self._browse_page_background))
        background_row.addWidget(self._btn("清除背景", self._clear_page_background))
        card.content_layout.addLayout(background_row)
        self.background_image_status = QLabel("PNG / JPG / JPEG / WEBP / BMP，单张 ≤ 20 MB")
        self.background_image_status.setWordWrap(True)
        self.background_image_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(self.background_image_status)
        v.addWidget(card)
        self.background_image_cb.toggled.connect(self._on_page_background_toggled)

        # 改动即时生效：开关/时间一变就写入配置并立刻对齐主题（无需点保存）
        self.follow_sys_cb.toggled.connect(self._on_follow_system_changed)
        self.sched_enable.toggled.connect(self._on_schedule_changed)
        self.sched_light.timeChanged.connect(self._on_schedule_changed)
        self.sched_dark.timeChanged.connect(self._on_schedule_changed)

        # ---- 窗口过渡 ----
        card = self._section_card("窗口过渡", "expand")
        self.window_animations_cb = QCheckBox("使用 Windows 原生窗口动画")
        self.window_animations_cb.setToolTip(
            "窗口动效交给 Windows 管理，遵循系统设置；默认开启，切换即保存")
        self.window_animations_cb.toggled.connect(self._on_window_animations_changed)
        card.content_layout.addWidget(self.window_animations_cb)
        animation_note = QLabel(
            "打开、关闭、最大化、最小化和还原交给 Windows 管理，效果遵循系统动画设置。")
        animation_note.setWordWrap(True)
        animation_note.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(animation_note)
        v.addWidget(card)

        # ---- 内存软回收线（桌面进程内能力） ----
        card = self._section_card("内存与日志", "chip")
        memory_row = QHBoxLayout()
        memory_row.setSpacing(8)
        memory_label = QLabel("内存软上限:")
        self.memory_limit = QSpinBox()
        self.memory_limit.setRange(0, 131072)
        self.memory_limit.setSuffix(" MiB")
        self.memory_limit.setSpecialValueText("关闭自动回收")
        self.memory_limit.setMinimumWidth(180)
        self.memory_limit.setAccessibleName("桌面内存软上限")
        memory_label.setBuddy(self.memory_limit)
        memory_row.addWidget(memory_label)
        memory_row.addWidget(self.memory_limit)
        memory_row.addStretch(1)
        self.memory_save_btn = self._btn("保存", self._save_memory_limit)
        self.memory_save_btn.setProperty("variant", "primary")
        memory_row.addWidget(self.memory_save_btn)
        card.content_layout.addLayout(memory_row)
        unload_row = QHBoxLayout()
        unload_row.setSpacing(8)
        unload_label = QLabel("空闲页卸载:")
        self.page_unload_minutes = QSpinBox()
        self.page_unload_minutes.setRange(0, 1440)
        self.page_unload_minutes.setSuffix(" 分钟")
        self.page_unload_minutes.setSpecialValueText("不自动卸载")
        self.page_unload_minutes.setMinimumWidth(150)
        self.page_unload_minutes.setAccessibleName("离开页面后卸载空闲页")
        unload_label.setBuddy(self.page_unload_minutes)
        self.unload_on_pressure_cb = QCheckBox("达到软上限后卸载空闲页")
        self.unload_on_pressure_cb.setToolTip(
            "超限时每 5 秒最多卸载 3 个最久未用的空闲页；"
            "当前页、运行任务、常驻服务和受保护页不卸载。")
        unload_row.addWidget(unload_label)
        unload_row.addWidget(self.page_unload_minutes)
        unload_row.addWidget(self.unload_on_pressure_cb)
        unload_row.addStretch(1)
        card.content_layout.addLayout(unload_row)
        memory_note = QLabel(
            "离开页面超过设定分钟，或开启超限卸载后内存仍超限时卸载空闲页；"
            "重开恢复初始状态，未保存输入和文件列表会清空；0 为关闭，仅统计桌面进程工作集。")
        memory_note.setWordWrap(True)
        memory_note.setProperty("role", "muted")
        card.content_layout.addWidget(memory_note)
        self.memory_status = QLabel("")
        self.memory_status.setWordWrap(True)
        card.content_layout.addWidget(self.memory_status)
        log_note = QLabel("运行日志保存在软件根目录 logs/，报错详情脱敏后记录。")
        log_note.setWordWrap(True)
        log_note.setProperty("role", "muted")
        card.content_layout.addWidget(log_note)
        v.addWidget(card)
        self._load_memory_limit()

        # ---- 后台模式 ----
        card = self._section_card("后台模式", "pulse")
        self.close_to_tray_cb = QCheckBox("启用后台模式（关闭主窗口时隐藏到系统托盘）")
        self.close_to_tray_cb.setToolTip(
            "关闭窗口时隐藏到托盘，任务与录制继续；双击托盘恢复，右键可退出；取消勾选则直接退出")
        self.close_to_tray_cb.toggled.connect(self._on_close_to_tray_changed)
        card.content_layout.addWidget(self.close_to_tray_cb)
        v.addWidget(card)

        # ---- 开机自启（Windows 当前用户 Run 启动项） ----
        card = self._section_card("开机自启", "rocket")
        self.autostart_cb = QCheckBox("开机自动启动本软件（登录 Windows 后正常显示主窗口）")
        self.autostart_cb.setToolTip(
            "勾选后在当前用户的 Windows 启动项中登记本软件，登录 Windows 后自动打开主窗口；"
            "取消勾选即移除该启动项，不需要管理员权限")
        self.autostart_cb.toggled.connect(self._on_autostart_toggled)
        card.content_layout.addWidget(self.autostart_cb)
        self.autostart_status = QLabel("")
        self.autostart_status.setWordWrap(True)
        card.content_layout.addWidget(self.autostart_status)
        v.addWidget(card)

        # ---- WebUI 独立服务 ----
        card = self._section_card("WebUI 服务与访问", "globe")
        webui_row = QHBoxLayout()
        webui_row.addWidget(QLabel("端口:"))
        self.webui_port = QLineEdit()
        self.webui_port.setPlaceholderText("8765")
        self.webui_port.setFixedWidth(80)
        webui_row.addWidget(self.webui_port)
        self.webui_start_btn = self._btn("启动", self._start_webui)
        self.webui_stop_btn = self._btn("停止", self._stop_webui)
        self.webui_open_btn = self._btn("打开 WebUI", self._open_webui)
        self.webui_stop_btn.setEnabled(False)
        self.webui_open_btn.setEnabled(False)
        webui_row.addWidget(self.webui_start_btn)
        webui_row.addWidget(self.webui_stop_btn)
        webui_row.addWidget(self.webui_open_btn)
        webui_row.addStretch(1)
        card.content_layout.addLayout(webui_row)
        webui_lan_row = QHBoxLayout()
        self.webui_lan_cb = QCheckBox("允许局域网访问")
        self.webui_lan_cb.setToolTip(
            "需选 PEM 证书链与私钥并填写匹配的域名或 IPv4；手机须信任证书，首次可能需允许防火墙；"
            "启用局域网 HTTP 时免证书")
        self.webui_lan_cb.toggled.connect(self._on_webui_lan_changed)
        self.webui_qr_btn = self._btn("手机二维码", self._open_webui_qr)
        self.webui_qr_btn.setEnabled(False)
        webui_lan_row.addWidget(self.webui_lan_cb)
        webui_lan_row.addWidget(self.webui_qr_btn)
        webui_lan_row.addStretch(1)
        card.content_layout.addLayout(webui_lan_row)
        self.webui_lan_http_cb = QCheckBox("允许局域网 HTTP（不安全，仅内网调试）")
        self.webui_lan_http_cb.setToolTip(
            "令牌与操作数据会明文经过局域网，仅限可信内网；默认关闭，开启后仍需勾选「允许局域网访问」")
        self.webui_lan_http_cb.toggled.connect(self._on_webui_lan_http_changed)
        card.content_layout.addWidget(self.webui_lan_http_cb)
        self._add_webui_tls_controls(card)
        self.webui_auto_cb = QCheckBox("随软件启动 WebUI 服务")
        self.webui_auto_cb.setToolTip(
            "下次启动软件时自动在后台启动 WebUI，退出时停止；端口在点「启动」时保存")
        self.webui_auto_cb.toggled.connect(self._on_webui_auto_changed)
        card.content_layout.addWidget(self.webui_auto_cb)
        self.webui_status = QLabel("")
        self.webui_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.webui_status.setWordWrap(True)
        card.content_layout.addWidget(self.webui_status)

        tunnel_title = QLabel("公网隧道")
        tunnel_title.setProperty("role", "sectionTitle")
        card.content_layout.addWidget(tunnel_title)
        tunnel_row = QHBoxLayout()
        self.tunnel_mode = QComboBox()
        self.tunnel_mode.addItem("关闭", "none")
        self.tunnel_mode.addItem("Cloudflare 快速隧道", "cloudflare")
        self.tunnel_mode.addItem("Tailscale（私有网络）", "tailscale")
        self.tunnel_mode.addItem("frp（自建服务器）", "frp")
        self.tunnel_mode.setToolTip(
            "Cloudflare 快速隧道提供临时公网 HTTPS（无需账号）；"
            "Tailscale 需登录且开启局域网；frp 需 frpc 配置及服务器域名")
        self.tunnel_mode.currentIndexChanged.connect(
            self._on_tunnel_mode_changed)
        tunnel_row.addWidget(self.tunnel_mode)
        self.tunnel_start_btn = self._btn("启动隧道", self._start_tunnel)
        self.tunnel_stop_btn = self._btn("停止隧道", self._stop_tunnel)
        self.tunnel_stop_btn.setEnabled(False)
        tunnel_row.addWidget(self.tunnel_start_btn)
        tunnel_row.addWidget(self.tunnel_stop_btn)
        tunnel_row.addStretch(1)
        card.content_layout.addLayout(tunnel_row)
        self.tunnel_frp_row = QHBoxLayout()
        self.tunnel_frp_row.addWidget(QLabel("frpc 配置:"))
        self.tunnel_frp_config = QLineEdit()
        self.tunnel_frp_config.setPlaceholderText("选择 frpc.toml / frpc.ini")
        self.tunnel_frp_row.addWidget(self.tunnel_frp_config, 1)
        self.tunnel_frp_browse = self._btn("选择", self._pick_frp_config)
        self.tunnel_frp_row.addWidget(self.tunnel_frp_browse)
        card.content_layout.addLayout(self.tunnel_frp_row)
        self.tunnel_status = AutoHideLabel("")
        self.tunnel_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.tunnel_status.setWordWrap(True)
        self.tunnel_status.visibilityChanged.connect(
            lambda _visible: QTimer.singleShot(0, self.scroll.sync_content))
        card.content_layout.addWidget(self.tunnel_status)
        v.addWidget(card)

        # ---- 缓存清理 ----
        card = self._section_card("缓存清理", "broom")
        cache_card = card
        cache_row = QHBoxLayout()
        self.pycache_clean_btn = self._btn("清理 Python 缓存 (__pycache__)", self._clean_pycache)
        self.pycache_clean_btn.setToolTip("清理本程序源码缓存，工作数据与其它程序副本保留")
        cache_row.addWidget(self.pycache_clean_btn)
        self.media_cache_clean_btn = self._btn("清理媒体筛选缓存", self._clean_media_sorter_cache)
        cache_row.addWidget(self.media_cache_clean_btn)
        cache_row.addStretch(1)
        card.content_layout.addLayout(cache_row)
        self._pycache_cancel = None
        self._media_cache_cleaning = False
        cache_progress_row = QHBoxLayout()
        self.pycache_progress = QProgressBar()
        self.pycache_progress.setRange(0, 0)
        self.pycache_progress.setTextVisible(False)
        self.pycache_progress.hide()
        cache_progress_row.addWidget(self.pycache_progress, 1)
        self.pycache_cancel_btn = self._btn("取消清理", self._cancel_pycache_cleanup)
        self.pycache_cancel_btn.hide()
        cache_progress_row.addWidget(self.pycache_cancel_btn)
        card.content_layout.addLayout(cache_progress_row)
        self.clean_result_label = QLabel("")
        self.clean_result_label.setWordWrap(True)
        self.clean_result_label.setStyleSheet("color: palette(text); font-size: 11px;")
        # 仅作程序化焦点锚点，不进入 Tab 顺序：操作按钮禁用或隐藏时焦点留在卡片内
        self.clean_result_label.setFocusPolicy(Qt.ClickFocus)
        card.content_layout.addWidget(self.clean_result_label)
        self.clean_result_label.hide()  # 空闲时不占位，开始清理后显示进度与结果
        QWidget.setTabOrder(self.clean_result_label, self.pycache_cancel_btn)
        v.addWidget(card)

        # ---- 运行环境与组件（FFmpeg / 依赖 / 模型 / Skill）----
        card = _ComponentsSectionCard(
            "运行环境与组件（FFmpeg / 依赖 / 模型 / Skill）", "chip")
        self.components_card = card
        self._section_cards.append((card, "chip"))
        card.toggle_button.toggled.connect(
            lambda _expanded: QTimer.singleShot(0, self.scroll.sync_content))

        # FFmpeg 位置（可选；明确指定时优先使用，留空才检测系统 PATH）
        ff_row = QHBoxLayout()
        self.ffmpeg_entry = QLineEdit()
        self.ffmpeg_entry.setPlaceholderText(
            "留空检测系统 PATH，或填写本机 FFmpeg 目录 / ffmpeg.exe 完整路径")
        ff_row.addWidget(self.ffmpeg_entry, 1)
        self.ffmpeg_browse_btn = self._btn("浏览...", self._browse_ffmpeg)
        ff_row.addWidget(self.ffmpeg_browse_btn)
        self.ffmpeg_save_btn = self._btn("保存", self._save_ffmpeg)
        ff_row.addWidget(self.ffmpeg_save_btn)
        card.content_layout.addLayout(ff_row)
        self.ffmpeg_status = QLabel("")
        self.ffmpeg_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.ffmpeg_status.setWordWrap(True)
        card.content_layout.addWidget(self.ffmpeg_status)
        self._create_ffmpeg_progress(card.content_layout)

        # 检测依赖与其他强依赖：缺失项标红 + 快捷下载按钮
        dep_head = QHBoxLayout()
        dep_title = QLabel("依赖与可选组件")
        dep_title.setStyleSheet("font-weight: bold; font-size: 13px;")
        dep_head.addWidget(dep_title)
        dep_head.addStretch(1)
        self.recheck_btn = QPushButton("重新检测")
        self.recheck_btn.setCursor(Qt.PointingHandCursor)
        self.recheck_btn.clicked.connect(
            lambda _checked=False: self._refresh_dependencies(force=True))
        dep_head.addWidget(self.recheck_btn)
        card.content_layout.addLayout(dep_head)
        # 占位：_refresh_dependencies 重建 self.dependency_layout
        self.dependency_layout = QVBoxLayout()
        self.dependency_layout.setContentsMargins(0, 0, 0, 0)
        self.dependency_layout.setSpacing(3)
        card.content_layout.addLayout(self.dependency_layout)
        # 组件下载进度/结果（采集引擎、转写程序与模型、图识别模型）
        self.dep_status = AutoHideLabel("")
        self.dep_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.dep_status.setWordWrap(True)
        self.dep_status.visibilityChanged.connect(
            lambda _visible: QTimer.singleShot(0, self.scroll.sync_content))
        card.content_layout.addWidget(self.dep_status)
        self._pip_key = ""
        self._pip_cancel = None
        self._pip_retry = None
        self.dep_install_feedback = QWidget(self)
        install_layout = QVBoxLayout(self.dep_install_feedback)
        install_layout.setContentsMargins(0, 4, 0, 0)
        install_layout.setSpacing(4)
        self.dep_install_status = QLabel()
        self.dep_install_status.setWordWrap(True)
        install_layout.addWidget(self.dep_install_status)
        install_controls = QHBoxLayout()
        self.dep_install_progress = QProgressBar()
        self.dep_install_progress.setFixedHeight(16)
        self.dep_install_progress.setRange(0, 100)
        self.dep_install_progress.setValue(0)
        install_controls.addWidget(self.dep_install_progress, 1)
        self.dep_install_cancel = QPushButton("取消")
        self.dep_install_cancel.clicked.connect(self._cancel_pip_install)
        install_controls.addWidget(self.dep_install_cancel)
        self.dep_install_retry = QPushButton("重试")
        self.dep_install_retry.clicked.connect(self._retry_pip_install)
        install_controls.addWidget(self.dep_install_retry)
        install_layout.addLayout(install_controls)
        self.dep_install_feedback.hide()
        v.addWidget(card)
        # 骨架屏加载：检测在后台线程跑，页面打开即刻渲染灰色占位条（__init__ 末尾 on_show 已触发）
        self._dep_cache = None      # [(key, name, ok, version, extra)] 上次检测结果
        self._dep_last_refresh = 0.0
        self._workdir_status_generation = 0
        self._dep_loading = False
        self._dep_refresh_pending = False
        self._dependency_compact = self.scroll.viewport().width() < 760
        self.scroll.on_width_changed = self._on_dependencies_resized
        self._skel_bars = []
        self._skel_rows = []
        self._skel_phase = 0
        self._skel_timer = QTimer(self)
        self._skel_timer.setInterval(480)
        self._skel_timer.timeout.connect(self._pulse_dep_skeleton)
        self._ffmpeg_installing = False  # 一键下载进行中（防重复点击）
        self._ffmpeg_cancel = None
        self._ffmpeg_status_generation = 0
        self._dep_downloading = False    # 组件下载进行中（防重复点击）
        self.local_llm_panel = LocalLlmComponentsPanel(
            app,
            busy_check=lambda: self._dep_downloading or self._ffmpeg_installing,
            busy_changed=self._set_local_llm_busy,
            on_complete=lambda: self._refresh_dependencies(force=True),
            parent=self,
        )
        card.content_layout.addWidget(self.local_llm_panel)

        # ---- AI Skill 下载（内置 Skill 导出到本地，供 AI 助手使用） ----
        card = self._section_card("AI Skill（导出到本地）", "robot")
        card.heading_layout.addWidget(
            self._btn("下载 Skill…", self._open_skill_download))
        v.addWidget(card)

        # ---- 备份与恢复 ----
        card = self._section_card("备份与恢复", "package")
        backup_note = QLabel(
            "配置与资产备份都在本卡片完成；网盘备份与网盘下载在「网络库」页。")
        backup_note.setProperty("role", "caption")
        backup_note.setWordWrap(True)
        card.content_layout.addWidget(backup_note)
        self.backup_panel = BackupPanel(app, self)
        card.content_layout.addWidget(self.backup_panel)
        v.addWidget(card)

        # ---- 关于 ----
        card = self._section_card("关于", "question")
        self.update_version_lbl = QLabel(f"当前版本 v{APP_VERSION}")
        self.update_version_lbl.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.heading_layout.addWidget(self.update_version_lbl)
        maker_row = QHBoxLayout()
        maker_lbl = QLabel("制作：歆慕")
        maker_lbl.setStyleSheet("color: palette(link); font-weight: bold;")
        maker_row.addWidget(maker_lbl)
        maker_row.addStretch(1)
        maker_row.addWidget(self._btn(
            "B站主页",
            lambda: self._open_site("B站主页", "https://space.bilibili.com/622821754")))
        maker_row.addWidget(self._btn(
            "抖音主页",
            lambda: self._open_site(
                "抖音主页",
                "https://www.douyin.com/user/MS4wLjABAAAANr2f2DlSduMtGo3LtUm2MoxXu9cblLhTs2pJRDDZQHY")))
        maker_row.addWidget(self._btn(
            "微博主页",
            lambda: self._open_site("微博主页", "https://weibo.com/u/7262942477")))
        card.content_layout.addLayout(maker_row)

        # 四个站点直接做成按钮（3 个官方站点 + 数据库 Wiki）
        sites = [
            ("封茗囧菌数据汇总库", "https://docs.qq.com/sheet/DRnd3bkhkQUR1aEJr"),
            ("无料周边汇总", "https://docs.qq.com/smartsheet/DRkZIbkZtQ0taTHd4"),
            ("用户协议与编辑须知",
             "https://docs.qq.com/aio/p/scisutrcci3apy1?p=w5TSrLIyhtOn7j9KjoGXP3"),
            ("数据库 Wiki", "https://mandisa.cn"),
        ]
        for start in (0, 2):
            site_row = QHBoxLayout()
            for name, url in sites[start:start + 2]:
                b = self._btn(
                    f"{name}", lambda n=name, u=url: self._open_site(n, u))
                b.setToolTip(url)
                b.setCursor(Qt.PointingHandCursor)
                site_row.addWidget(b, 1)
            card.content_layout.addLayout(site_row)

        # 仓库 / 许可证与软件更新同排，避免下方多出一行并让更新检查紧贴仓库入口
        repo_row = QHBoxLayout()
        repo_row.addWidget(self._btn(
            "GitHub 仓库",
            lambda: self._open_site(
                "GitHub 仓库", "https://github.com/FmjjTool/FMJJRecordedBroadcast")))
        repo_row.addWidget(self._btn(
            "开源许可证（GPL-3.0）",
            lambda: self._open_site(
                "GPL-3.0 许可证",
                "https://github.com/FmjjTool/FMJJRecordedBroadcast/blob/main/LICENSE")))
        repo_row.addStretch(1)

        # ---- 软件更新（GitHub Releases） ----
        self.update_btn = self._btn("检查更新", self._check_update)
        self.update_btn.setCursor(Qt.PointingHandCursor)
        repo_row.addWidget(self.update_btn)
        self.update_cb = QCheckBox("启动时自动检查更新（每天最多一次）")
        self.update_cb.setToolTip(
            "启动约 15 秒后后台检查 GitHub Releases，发现新版本仅托盘提示一次，不会自动下载或安装")
        self.update_cb.toggled.connect(self._on_auto_update_changed)
        repo_row.addWidget(self.update_cb)
        card.content_layout.addLayout(repo_row)
        self.update_status = QLabel("")
        self.update_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.update_status.setWordWrap(True)
        self.update_status.setProperty("collapseWhenEmpty", True)
        self.update_status.hide()
        card.content_layout.addWidget(self.update_status)

        about = QLabel(
            "封茗囧菌数据汇总库 · 统一维护工具箱 · 制作歆慕\n"
            "开源协议：GPL-3.0（GNU General Public License v3.0）\n"
            "GitHub：https://github.com/FmjjTool/FMJJRecordedBroadcast\n"
            "依赖: ffmpeg, ffprobe, PySide6"
        )
        about.setWordWrap(True)
        about.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        card.content_layout.addWidget(about)
        about_card = card
        v.addWidget(card)

        # 将缓存清理卡移到关于之前，形成连续的维护区域。
        v.removeWidget(cache_card)
        v.insertWidget(v.indexOf(about_card), cache_card)

        v.addStretch(1)

        self.on_show()

    # ---- 小工具 ----
    def _section_card(self, title, icon):
        card = ToolSectionCard(title, icon=icon)
        self._section_cards.append((card, icon))
        return card

    def on_theme_changed(self):
        for card, icon in self._section_cards:
            card.set_icon(icon)
        self.local_llm_panel.on_theme_changed()
        self.scroll.sync_content()

    def _btn(self, text, slot):
        b = QPushButton(text)
        b.clicked.connect(slot)
        return b

    # 状态行统一配色：正常=次级灰、检测通过=绿、异常=红（两条状态行共用同一套规则）
    _STATUS_TONES = {"muted": "placeholder-text", "ok": "link-visited", "warn": "bright-text"}

    def _set_status(self, label, text, tone="muted"):
        label.setText(text)
        color = self._STATUS_TONES.get(tone, "placeholder-text")
        label.setStyleSheet(f"color: palette({color}); font-size: 11px;")
        if label.property("collapseWhenEmpty"):
            # 空状态行不占位，避免卡片底部被空白行撑开
            label.setVisible(bool(text))
            scroll = getattr(self, "scroll", None)
            if scroll is not None:
                scroll.sync_content()

    def _load_memory_limit(self):
        from toolbox.config_manager import get_memory_limit_mb, get_page_lifecycle_settings
        try:
            self.memory_limit.setValue(get_memory_limit_mb())
            minutes, unload = get_page_lifecycle_settings()
            self.page_unload_minutes.setValue(minutes)
            self.unload_on_pressure_cb.setChecked(unload)
            self._set_status(self.memory_status, "保存后立即生效；当前页、运行任务和未保存输入会跳过。")
        except Exception:
            self._set_status(self.memory_status, "读取内存设置失败：配置不可用，请检查后重试。", "warn")

    def _save_memory_limit(self):
        from toolbox.config_manager import save_page_lifecycle_settings
        self.memory_save_btn.setEnabled(False)
        try:
            value = self.memory_limit.value()
            minutes = self.page_unload_minutes.value()
            unload = self.unload_on_pressure_cb.isChecked()
            try:
                save_page_lifecycle_settings(value, minutes, unload)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("保存内存设置失败")
                self._set_status(self.memory_status, "保存内存设置失败：配置不可写或已变化，请检查后重试。", "warn")
                return
            lifecycle = getattr(self.app, "page_lifecycle", None)
            if lifecycle is None:
                self._set_status(self.memory_status,
                    "已保存：当前桌面回收器不可用，本会话未生效；下次启动时读取此设置。", "warn")
                return
            try:
                lifecycle.set_memory_limit(value)
                lifecycle.set_page_lifecycle_settings(minutes, unload)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("内存设置已保存，但应用到桌面会话失败")
                self._set_status(self.memory_status,
                    "已保存，但当前桌面会话未生效；请稍后重新保存，或在任务结束后自行重启软件。", "warn")
                return
            detail = "已保存并关闭内存软回收" if value == 0 else f"已保存：{value} MiB 软回收线"
            detail += f"，离开 {minutes} 分钟后卸载空闲页" if minutes else "，不按时间卸载"
            detail += "，超限卸载已开启" if unload else "，超限卸载已关闭"
            self._set_status(self.memory_status, detail + "，当前桌面会话已生效。", "ok")
        finally:
            self.memory_save_btn.setEnabled(True)

    # ---- 逻辑 ----
    def on_show(self):
        cfg = load_convert_config()
        # 工作目录
        self.workdir_entry.setText(cfg.get("work_dir", ""))
        # 文件夹锁定状态（屏蔽信号：程序 setChecked 不触发「改动即保存」）
        for cb, key in ((self.workdir_lock_cb, "work_dir_locked"),
                        (self.exportdir_lock_cb, "export_dir_locked")):
            cb.blockSignals(True)
            cb.setChecked(bool(cfg.get(key)))
            cb.blockSignals(False)
        self._refresh_workdir_status()
        # 导出目录
        exd = str(get_export_dir())
        self.exportdir_entry.setText(exd)
        self._refresh_exportdir_status()
        # 主题定时切换
        self._load_theme_schedule(cfg)
        self._load_page_background(cfg)
        # 窗口过渡（程序加载不触发保存）
        self.window_animations_cb.blockSignals(True)
        self.window_animations_cb.setChecked(bool(cfg.get("window_animations_enabled", True)))
        self.window_animations_cb.blockSignals(False)
        # 后台运行（关闭窗口隐藏到托盘）
        self.close_to_tray_cb.blockSignals(True)
        self.close_to_tray_cb.setChecked(bool(cfg.get("close_to_tray", True)))
        self.close_to_tray_cb.blockSignals(False)
        # 开机自启：每次回到本页按系统启动项真实状态刷新
        self._refresh_autostart_status()
        # 软件更新：自动检查开关 + 已发现的新版本提示
        self.update_cb.blockSignals(True)
        self.update_cb.setChecked(bool(cfg.get("auto_check_update", True)))
        self.update_cb.blockSignals(False)
        self._sync_update_status()
        # FFmpeg 位置
        self.ffmpeg_entry.setText(str(cfg.get("ffmpeg_path", "") or ""))
        self._update_ffmpeg_status()
        # 依赖检测（每次回到本页都重检一次，不依赖外部信号）
        self._refresh_dependencies()
        self.local_llm_panel.refresh()
        # WebUI 独立服务：端口、自动启动与运行状态
        self._load_webui()
        self._load_webui_tunnel()

    def on_hide(self):
        self._skel_timer.stop()

    def _load_page_background(self, cfg=None):
        if cfg is None:
            cfg = load_convert_config()
        path = str(cfg.get("background_image_path", "") or "")
        enabled = bool(cfg.get("background_image_enabled", False))
        self._background_image_path = path
        self.background_image_cb.blockSignals(True)
        self.background_image_cb.setChecked(enabled)
        self.background_image_cb.blockSignals(False)
        if path:
            self.background_image_entry.setText(Path(path).name or path)
            self.background_image_entry.setToolTip(path)
        else:
            self.background_image_entry.clear()
            self.background_image_entry.setToolTip("")
        if enabled and path and hasattr(self.app, "set_page_background"):
            ok, error = self.app.set_page_background(path, True)
            if ok:
                self._set_status(self.background_image_status, "已启用，背景图片会铺在主窗口左侧栏、顶部栏和右侧页面后方。")
            else:
                self._set_status(self.background_image_status, f"背景图片不可用：{error}", "warn")
        else:
            if hasattr(self.app, "set_page_background"):
                self.app.set_page_background(path, False)
            if enabled and not path:
                self._set_status(self.background_image_status, "请先选择一张图片。", "warn")
            elif path:
                self._set_status(self.background_image_status, "背景图片已选，可随时启用。")
            else:
                self._set_status(
                    self.background_image_status,
                    "支持 PNG、JPG、JPEG、WEBP、BMP；单张不超过 20 MB。")

    def _browse_page_background(self):
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择页面背景图片", self._background_image_path,
            "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp);;所有文件 (*.*)")
        if not path:
            return
        ok, error = self.app.set_page_background(path, True)
        if not ok:
            QMessageBox.warning(self, "无法使用此图片", error)
            return
        self._background_image_path = self.app._page_background_path
        self._save_page_background(True)
        self.background_image_cb.blockSignals(True)
        self.background_image_cb.setChecked(True)
        self.background_image_cb.blockSignals(False)
        self._refresh_page_background_status()

    def _on_page_background_toggled(self, enabled):
        path = str(getattr(self, "_background_image_path", "") or "")
        ok, error = self.app.set_page_background(path, bool(enabled))
        if not ok:
            QMessageBox.warning(self, "无法启用背景图片", error)
            self.background_image_cb.blockSignals(True)
            self.background_image_cb.setChecked(False)
            self.background_image_cb.blockSignals(False)
            return
        self._save_page_background(bool(enabled))
        self._refresh_page_background_status()

    def _clear_page_background(self):
        self._background_image_path = ""
        self.app.set_page_background("", False)
        self._save_page_background(False)
        self.background_image_cb.blockSignals(True)
        self.background_image_cb.setChecked(False)
        self.background_image_cb.blockSignals(False)
        self.background_image_entry.clear()
        self.background_image_entry.setToolTip("")
        self._refresh_page_background_status()

    def _save_page_background(self, enabled):
        cfg = load_convert_config()
        cfg["background_image_path"] = self._background_image_path
        cfg["background_image_enabled"] = bool(enabled)
        save_convert_config(cfg)

    def _refresh_page_background_status(self):
        path = self._background_image_path
        if path:
            self.background_image_entry.setText(Path(path).name or path)
            self.background_image_entry.setToolTip(path)
            message = ("已启用，图片会铺在主窗口左侧栏、顶部栏和右侧页面后方。"
                       if self.background_image_cb.isChecked() else "背景图片已选，可随时启用。")
        else:
            self.background_image_entry.clear()
            self.background_image_entry.setToolTip("")
            message = "尚未选择背景图片。"
        self._set_status(self.background_image_status, message)

    def shutdown(self):
        self.on_hide()
        self.local_llm_panel.cancel()
        self._cancel_pip_install()
        self._cancel_ffmpeg_install()

    def has_active_tasks(self):
        return self._ffmpeg_installing or self._dep_downloading or self.local_llm_panel.is_busy()

    def _set_local_llm_busy(self, busy):
        self._dep_downloading = bool(busy)
        self._sync_dependency_busy()

    def _on_dependencies_resized(self, width):
        compact = width < 760
        if compact != self._dependency_compact:
            self._dependency_compact = compact
            if self._dep_cache is not None and not self._dep_loading:
                self._fill_dep_rows(self._dep_cache)

    def _sync_dependency_busy(self):
        busy = self._dep_downloading or self._ffmpeg_installing
        for index in range(self.dependency_layout.count()):
            row = self.dependency_layout.itemAt(index).widget()
            if row is None:
                continue
            for button in row.findChildren(QPushButton):
                if button not in (self.dep_install_cancel, self.dep_install_retry):
                    button.setEnabled(not busy)
        self.local_llm_panel._sync_actions()

    # ---- WebUI 独立服务 ----
    def _webui(self):
        from toolbox.webui_launcher import get_launcher
        return get_launcher()

    def _add_webui_tls_controls(self, card):
        self._webui_controls_locked = False
        for key, title, button_text in (
                ("cert", "HTTPS 证书链", "选择证书"),
                ("key", "HTTPS 私钥", "选择私钥")):
            row = QHBoxLayout()
            row.addWidget(QLabel(title))
            field = QLineEdit()
            field.setReadOnly(True)
            field.setPlaceholderText("请选择本地 PEM 文件")
            setattr(self, "webui_tls_" + key, field)
            row.addWidget(field, 1)
            button = self._btn(button_text,
                lambda _checked=False, target=field: self._pick_webui_tls_file(target))
            setattr(self, "webui_tls_" + key + "_btn", button)
            row.addWidget(button)
            card.content_layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QLabel("证书访问名称"))
        self.webui_tls_name = QLineEdit()
        self.webui_tls_name.setPlaceholderText("证书匹配的域名或 IPv4，不含协议与端口")
        self.webui_tls_name.setToolTip(
            "HTTPS 使用此名称，证书须匹配且设备能解析到本机 IPv4；仅保存证书路径与名称")
        row.addWidget(self.webui_tls_name, 1)
        card.content_layout.addLayout(row)
        self._sync_webui_tls_controls()

    def _pick_webui_tls_file(self, field):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 WebUI HTTPS PEM 文件", "", "PEM 文件 (*.pem *.crt *.key);;所有文件 (*)")
        if path:
            field.setText(path)

    def _sync_webui_tls_controls(self):
        lan_checked = self.webui_lan_cb.isChecked()
        insecure = self.webui_lan_http_cb.isChecked()
        self.webui_lan_http_cb.setEnabled(not self._webui_controls_locked and lan_checked)
        enabled = not self._webui_controls_locked and lan_checked and not insecure
        for key in ("cert", "key", "name", "cert_btn", "key_btn"):
            getattr(self, "webui_tls_" + key).setEnabled(enabled)

    def _lock_webui_controls(self, locked):
        self._webui_controls_locked = bool(locked)
        self.webui_port.setEnabled(not locked)
        self.webui_lan_cb.setEnabled(not locked)
        self.webui_lan_http_cb.setEnabled(not locked and self.webui_lan_cb.isChecked())
        self._sync_webui_tls_controls()

    def _load_webui(self):
        cfg = self._webui().config()
        self.webui_port.setText(str(cfg["port"]))
        self.webui_auto_cb.blockSignals(True)
        self.webui_auto_cb.setChecked(bool(cfg["auto_start"]))
        self.webui_auto_cb.blockSignals(False)
        self.webui_lan_cb.blockSignals(True)
        self.webui_lan_cb.setChecked(bool(cfg["lan"]))
        self.webui_lan_cb.blockSignals(False)
        self.webui_lan_http_cb.blockSignals(True)
        self.webui_lan_http_cb.setChecked(bool(cfg.get("lan_insecure")))
        self.webui_lan_http_cb.blockSignals(False)
        for key in ("cert", "key", "name"):
            getattr(self, "webui_tls_" + key).setText(cfg.get("tls_" + key) or "")
        self._sync_webui_tls_controls()
        self._refresh_webui_async()

    def _refresh_webui_async(self):
        launcher = self._webui()
        self._set_status(self.webui_status, "正在检查 WebUI 状态…", "muted")
        run_bg(launcher.status,
               lambda status, err: self._apply_webui_status(status, err))

    def _apply_webui_status(self, status, err=None):
        if err is not None or not isinstance(status, dict):
            self._set_status(self.webui_status, "状态检查失败，请稍后重试", "warn")
            self.webui_start_btn.setEnabled(False)
            self.webui_stop_btn.setEnabled(True)
            self.webui_open_btn.setEnabled(False)
            self.webui_qr_btn.setEnabled(False)
            self._lock_webui_controls(True)
            return
        running = bool(status.get("running"))
        owned = bool(status.get("owned"))
        self._lock_webui_controls(running or owned)
        self.webui_start_btn.setEnabled(not (running or owned))
        self.webui_stop_btn.setEnabled(owned)
        self.webui_open_btn.setEnabled(running and bool(status.get("url")))
        self.webui_qr_btn.setEnabled(running and bool(status.get("lan_url")))
        if running:
            note = "" if owned else "（由其他方式启动）"
            address = (status.get("url") or "").partition("?")[0]
            text = f"运行中 · {address}{note}" if address else f"运行中{note} · 访问地址未验证"
            phone = (status.get("lan_url") or "").partition("?")[0]
            if phone and phone != address:
                text += f" · 手机 {phone}"
            self._set_status(self.webui_status, text, "ok")
        else:
            message = status.get("error") or ("正在启动，等待服务身份校验"
                                              if status.get("starting") else "未运行")
            self._set_status(self.webui_status, message,
                             "warn" if status.get("error") else "muted")

    def _webui_port_value(self):
        text = self.webui_port.text().strip()
        try:
            port = int(text or "8765")
        except ValueError:
            self._set_status(self.webui_status,
                             "端口必须是 1024-65535 之间的数字", "warn")
            return None
        if not 1024 <= port <= 65535:
            self._set_status(self.webui_status,
                             "端口必须是 1024-65535 之间的数字", "warn")
            return None
        return port

    def _start_webui(self):
        port = self._webui_port_value()
        if port is None:
            return
        lan = self.webui_lan_cb.isChecked()
        lan_insecure = bool(lan and self.webui_lan_http_cb.isChecked())
        tls = {"tls_" + key: getattr(self, "webui_tls_" + key).text()
               for key in ("cert", "key", "name")}
        self.webui_start_btn.setEnabled(False)
        self._lock_webui_controls(True)
        self._set_status(self.webui_status, "正在启动 WebUI…", "muted")
        launcher = self._webui()

        def work():
            status = launcher.start(port, lan=lan, lan_insecure=lan_insecure, **tls)
            try:
                launcher.save_config(port=port, lan=lan, lan_insecure=lan_insecure, **tls)
            except Exception:
                status = dict(status, settings_error=True)
            return status

        def done(status, err):
            if err is not None:
                self._set_status(self.webui_status, f"启动失败：{err}", "warn")
                self._refresh_webui_async()
                return
            self.app.toast("WebUI 已启动", "success")
            self._apply_webui_status(status, None)
            if status.get("settings_error"):
                self._set_status(self.webui_status, "服务已启动，但设置保存失败，请停止后重新保存", "warn")

        run_bg(work, done)

    def _stop_webui(self):
        self.webui_stop_btn.setEnabled(False)
        self._set_status(self.webui_status, "正在停止 WebUI…", "muted")
        launcher = self._webui()

        def done(result, err):
            if err is not None:
                self._set_status(self.webui_status, f"停止失败：{err}", "warn")
            elif result and result.get("stopped"):
                self.app.toast("WebUI 已停止", "info")
            else:
                self.app.toast((result or {}).get("message", "WebUI 未运行"),
                               "info")
            self._refresh_webui_async()

        run_bg(launcher.stop, done)

    def _open_webui(self):
        try:
            self._webui().open_browser()
        except Exception as exc:
            self._set_status(self.webui_status, str(exc), "warn")
            self._refresh_webui_async()

    def _open_webui_qr(self):
        launcher = self._webui()
        status = launcher.status()
        if not status.get("running"):
            self._set_status(self.webui_status, "WebUI 未运行，请先启动", "warn")
            return
        if not status.get("lan_url"):
            self._set_status(self.webui_status,
                             "当前未开启局域网访问，二维码不可用", "warn")
            return
        try:
            import io

            import qrcode

            image = qrcode.make(launcher.phone_url())
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
            pixmap = QPixmap()
            if not pixmap.loadFromData(buffer.getvalue(), "PNG"):
                raise ValueError("二维码图片无效")
        except Exception as exc:
            self._set_status(self.webui_status, f"二维码生成失败：{exc}", "warn")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("手机访问 WebUI")
        layout = QVBoxLayout(dialog)
        picture = QLabel()
        picture.setPixmap(pixmap.scaled(260, 260, Qt.KeepAspectRatio,
                                        Qt.SmoothTransformation))
        picture.setAlignment(Qt.AlignCenter)
        layout.addWidget(picture)
        note = QLabel(
            "手机需信任 HTTPS 证书，访问证书名称后扫码；二维码含访问令牌，请勿转发。\n"
            f"访问地址：{(status.get('lan_url') or '').partition('?')[0]}")
        note.setWordWrap(True)
        layout.addWidget(note)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(dialog.accept)
        layout.addWidget(close_btn)
        dialog.exec()

    def _on_webui_lan_changed(self, checked):
        self._sync_webui_tls_controls()
        try:
            self._webui().save_config(lan=bool(checked))
        except Exception as exc:
            self.app.toast(f"保存 WebUI 设置失败：{exc}", "error")
            return
        self._set_status(self.webui_status,
                         "局域网设置已保存；重启 WebUI 后生效", "muted")
        self._refresh_webui_async()

    def _on_webui_lan_http_changed(self, checked):
        if checked:
            answer = QMessageBox.warning(
                self, "确认启用不安全的局域网 HTTP",
                "开启后，WebUI 访问令牌和操作数据会以明文经过局域网。"
                "不要在公共 Wi-Fi、公司网络或不可信设备上使用。\n\n继续启用？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                self.webui_lan_http_cb.blockSignals(True)
                self.webui_lan_http_cb.setChecked(False)
                self.webui_lan_http_cb.blockSignals(False)
                self._sync_webui_tls_controls()
                return
        try:
            self._webui().save_config(lan_insecure=bool(checked))
        except Exception as exc:
            self.app.toast(f"保存 WebUI 设置失败：{exc}", "error")
            return
        self._sync_webui_tls_controls()
        self._set_status(self.webui_status,
                         "已保存局域网 HTTP 例外；重启 WebUI 后生效", "muted")

    def _on_webui_auto_changed(self, checked):
        try:
            self._webui().save_config(auto_start=bool(checked))
        except Exception as exc:
            self.app.toast(f"保存 WebUI 设置失败：{exc}", "error")

    # ---- WebUI 公网访问（隧道） ----
    def _tunnel(self):
        from toolbox.webui_tunnel import get_tunnel
        return get_tunnel()

    def _load_webui_tunnel(self):
        cfg = self._tunnel().config()
        index = self.tunnel_mode.findData(cfg["mode"])
        self.tunnel_mode.blockSignals(True)
        self.tunnel_mode.setCurrentIndex(max(0, index))
        self.tunnel_mode.blockSignals(False)
        self.tunnel_frp_config.setText(cfg.get("frp_config") or "")
        self._update_frp_row()
        self._refresh_tunnel_async()

    def _update_frp_row(self):
        frp = (self.tunnel_mode.currentData() or "") == "frp"
        for index in range(self.tunnel_frp_row.count()):
            widget = self.tunnel_frp_row.itemAt(index).widget()
            if widget is not None:
                widget.setVisible(frp)
        self.tunnel_frp_row.setEnabled(frp)

    def _pick_frp_config(self):
        path, _filter = QFileDialog.getOpenFileName(
            self, "选择 frpc 配置文件", "",
            "frp 配置 (*.toml *.ini *.yaml *.yml);;所有文件 (*)")
        if not path:
            return
        self.tunnel_frp_config.setText(path)
        try:
            self._tunnel().save_config(frp_config=path)
        except Exception as exc:
            self.app.toast(f"保存 frp 配置失败：{exc}", "error")

    def _refresh_tunnel_async(self):
        run_bg(self._tunnel().status,
               lambda status, err: self._apply_tunnel_status(status, err))

    def _apply_tunnel_status(self, status, err=None):
        if err is not None or not isinstance(status, dict):
            self._set_status(self.tunnel_status, f"隧道状态检查失败：{err}",
                             "warn")
            return
        running = bool(status.get("running"))
        self.tunnel_start_btn.setEnabled(not running)
        self.tunnel_stop_btn.setEnabled(running)
        clients = status.get("clients") or {}
        mode = status.get("mode") or (self.tunnel_mode.currentData() or "")
        exe_key = {"cloudflare": "cloudflare", "tailscale": "tailscale",
                   "frp": "frp"}.get(mode, "cloudflare")
        exe_ok = bool(clients.get(exe_key) or "")
        if running:
            url = status.get("public_url") or "等待公网地址…"
            self._set_status(self.tunnel_status, f"运行中 · {url}", "ok")
            return
        text = "未运行"
        if not exe_ok:
            text += (" · 未检测到 " + {"cloudflare": "cloudflared",
                                        "tailscale": "Tailscale",
                                        "frp": "frpc"}[exe_key]
                     + "，请先在「运行环境与组件」查看")
        error = status.get("error") or ""
        self._set_status(self.tunnel_status, error or text,
                         "warn" if (error or not exe_ok) else "muted")

    def _start_tunnel(self):
        mode = self.tunnel_mode.currentData() or "none"
        if mode == "none":
            self._set_status(self.tunnel_status, "请选择隧道类型", "warn")
            return
        webui = self._webui().status()
        if not webui.get("running"):
            self._set_status(self.tunnel_status, "请先启动 WebUI 服务", "warn")
            return
        frp_config = self.tunnel_frp_config.text().strip()
        if mode == "frp" and not frp_config:
            self._set_status(self.tunnel_status, "请先选择 frpc 配置文件",
                             "warn")
            return
        self.tunnel_start_btn.setEnabled(False)
        self._set_status(self.tunnel_status, "正在启动隧道…", "muted")
        tunnel = self._tunnel()

        def work():
            tunnel.save_config(mode=mode, frp_config=frp_config)
            return tunnel.start(mode, int(webui["port"]))

        def done(status, err):
            if err is not None:
                self._set_status(self.tunnel_status, f"启动失败：{err}", "warn")
                self._refresh_tunnel_async()
                return
            self.app.toast("隧道已启动", "success")
            self._apply_tunnel_status(status, None)

        run_bg(work, done)

    def _stop_tunnel(self):
        self.tunnel_stop_btn.setEnabled(False)
        self._set_status(self.tunnel_status, "正在停止隧道…", "muted")
        tunnel = self._tunnel()

        def done(result, err):
            if err is not None:
                self._set_status(self.tunnel_status, f"停止失败：{err}", "warn")
            elif result and result.get("stopped"):
                self.app.toast("隧道已停止", "info")
            self._refresh_tunnel_async()

        run_bg(tunnel.stop, done)

    def _on_tunnel_mode_changed(self, _index):
        mode = self.tunnel_mode.currentData() or "none"
        self._update_frp_row()
        try:
            self._tunnel().save_config(mode=mode)
        except Exception as exc:
            self.app.toast(f"保存隧道设置失败：{exc}", "error")

    # ---- 文件夹锁定（锁定后拖入文件夹不改变，直到解锁） ----
    def _refresh_workdir_status(self):
        """工作目录状态行：日期子文件夹检测 + 锁定标记（通过=绿 / 异常=红）。"""
        wd = self.workdir_entry.text().strip()
        if not wd:
            return
        lock = "已锁定 · " if self.workdir_lock_cb.isChecked() else ""
        if not os.path.isdir(wd):
            self._workdir_status_generation += 1
            self._set_status(self.workdir_status, f"{lock}目录不存在: {wd}", "warn")
            return
        self._workdir_status_generation += 1
        generation = self._workdir_status_generation
        self._set_status(
            self.workdir_status, f"{lock}正在检测日期子文件夹… · {wd}", "muted")

        def done(result, err):
            if generation != self._workdir_status_generation:
                return
            if self.workdir_entry.text().strip() != wd:
                return
            lock_now = "已锁定 · " if self.workdir_lock_cb.isChecked() else ""
            if err is not None:
                self._set_status(self.workdir_status,
                                 f"{lock_now}目录检测失败: {wd}", "warn")
                return
            ok = bool(result)
            hint = "已检测到日期子文件夹" if ok else "无日期子文件夹"
            self._set_status(self.workdir_status, f"{lock_now}{hint} · {wd}",
                             "ok" if ok else "warn")

        try:
            run_bg(lambda: has_date_subfolders(wd), done)
        except Exception:
            done(False, "检测任务未能启动")

    def _refresh_exportdir_status(self):
        """导出目录状态行：当前路径 + 锁定标记（目录可用=绿 / 不存在=红）。"""
        lock = "已锁定 · " if self.exportdir_lock_cb.isChecked() else ""
        exd = self.exportdir_entry.text().strip() or str(get_export_dir())
        if os.path.isdir(exd):
            self._set_status(self.exportdir_status, f"{lock}当前: {exd}", "ok")
        else:
            self._set_status(self.exportdir_status, f"{lock}目录不存在: {exd}", "warn")

    def _on_workdir_lock_changed(self, checked):
        cfg = load_convert_config()
        cfg["work_dir_locked"] = bool(checked)
        save_convert_config(cfg)
        self._refresh_workdir_status()

    def _on_exportdir_lock_changed(self, checked):
        cfg = load_convert_config()
        cfg["export_dir_locked"] = bool(checked)
        save_convert_config(cfg)
        self._refresh_exportdir_status()

    def sync_theme_schedule_from_config(self):
        """主窗口手动切换主题时调用：把当前主题定时面板同步到最新配置状态。

        处理流程：
        - 重新载入 cfg.theme_schedule_enabled 写入 UI
        - 调用 _update_sched_status 重画提示文字
        该方法对用户透明（不要弹 toast —— 主窗口已提示过手动切换结果）。
        """
        try:
            self._load_theme_schedule()
        except Exception:
            pass

    # ---- 主题自动切换（跟随系统 / 定时） ----
    def _load_theme_schedule(self, cfg=None):
        if cfg is None:
            cfg = load_convert_config()
        # 载入时屏蔽信号，避免触发「改动即保存」
        for w in (self.follow_sys_cb, self.sched_enable, self.sched_light, self.sched_dark):
            w.blockSignals(True)
        self.follow_sys_cb.setChecked(bool(cfg.get("theme_follow_system")))
        self.sched_enable.setChecked(bool(cfg.get("theme_schedule_enabled")))
        light = QTime.fromString(str(cfg.get("theme_light_time", "07:00")), "HH:mm")
        dark = QTime.fromString(str(cfg.get("theme_dark_time", "19:00")), "HH:mm")
        self.sched_light.setTime(light if light.isValid() else QTime(7, 0))
        self.sched_dark.setTime(dark if dark.isValid() else QTime(19, 0))
        for w in (self.follow_sys_cb, self.sched_enable, self.sched_light, self.sched_dark):
            w.blockSignals(False)
        self._update_sched_status()

    def _update_sched_status(self):
        from gui_qt import theme
        self.sched_status.setVisible(True)
        if self.follow_sys_cb.isChecked():
            sysd = "深色" if theme.system_theme() == "dark" else "浅色"
            cur = "深色" if theme.is_dark() else "浅色"
            self.sched_status.setText(
                f"已启用跟随系统：系统当前为 {sysd} · 主题已同步 {cur}（每 10 秒检测，系统切换即变）")
            self.sched_status.setStyleSheet("color: palette(link-visited); font-size: 11px;")
        elif self.sched_enable.isChecked():
            want = theme.scheduled_theme()
            if want:
                self.sched_status.setText(
                    f"已启用：当前为{'浅色' if want == 'light' else '深色'}时段 · "
                    f"{self.sched_light.time().toString('HH:mm')} 自动切浅色 / "
                    f"{self.sched_dark.time().toString('HH:mm')} 自动切深色（每 10 秒自动检测，到点即变）")
                self.sched_status.setStyleSheet("color: palette(link-visited); font-size: 11px;")
            else:
                self.sched_status.setText("两个时间点相同，定时无效，请修改")
                self.sched_status.setStyleSheet("color: palette(bright-text); font-size: 11px;")
        else:
            self.sched_status.setText("")
            self.sched_status.setVisible(False)
            self.sched_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")

    def _on_follow_system_changed(self):
        """跟随系统一变即保存并立即对齐；与定时切换互斥（程序改勾选需屏蔽信号）。"""
        if self.follow_sys_cb.isChecked():
            self.sched_enable.blockSignals(True)
            self.sched_enable.setChecked(False)
            self.sched_enable.blockSignals(False)
        self._save_theme_schedule(silent=True)

    def _on_schedule_changed(self):
        """开关/时间一变即保存并立即对齐主题（无需点保存）。"""
        if self.sched_enable.isChecked() and self.follow_sys_cb.isChecked():
            self.follow_sys_cb.blockSignals(True)
            self.follow_sys_cb.setChecked(False)
            self.follow_sys_cb.blockSignals(False)
        self._save_theme_schedule(silent=True)

    def _save_theme_schedule_clicked(self):
        self._save_theme_schedule(silent=False)

    def _save_theme_schedule(self, silent: bool):
        cfg = load_convert_config()
        cfg["theme_follow_system"] = self.follow_sys_cb.isChecked()
        cfg["theme_schedule_enabled"] = self.sched_enable.isChecked()
        cfg["theme_light_time"] = self.sched_light.time().toString("HH:mm")
        cfg["theme_dark_time"] = self.sched_dark.time().toString("HH:mm")
        save_convert_config(cfg)
        # 立即生效：让主窗口立刻对齐（启用/修改后无需等下一个检查点）
        if hasattr(self.app, "_check_theme_schedule"):
            from gui_qt.common import post_to_main
            post_to_main(self.app._check_theme_schedule)
        if not silent:
            self.app.toast("主题自动切换设置已保存", "success")
        self._update_sched_status()

    def _browse(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择工作目录", self.workdir_entry.text().strip() or os.getcwd())
        if d:
            self.workdir_entry.setText(d)
            self.app.toast(f"已选择工作目录: {d}", "info")

    def _browse_export(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择导出目录", self.exportdir_entry.text().strip() or os.getcwd())
        if d:
            self.exportdir_entry.setText(d)
            self.app.toast(f"已选择导出目录: {d}", "info")

    def _on_window_animations_changed(self, checked):
        cfg = load_convert_config()
        cfg["window_animations_enabled"] = bool(checked)
        save_convert_config(cfg)
        setter = getattr(self.app, "set_window_animations_enabled", None)
        if callable(setter):
            setter(bool(checked))

    def _on_close_to_tray_changed(self, checked):
        cfg = load_convert_config()
        cfg["close_to_tray"] = bool(checked)
        save_convert_config(cfg)
        setter = getattr(self.app, "set_background_enabled", None)
        if callable(setter):
            setter(bool(checked))
        if self.app is not None:
            self.app.toast(
                "已开启后台模式" if checked else "已取消后台模式（关闭窗口将退出）",
                "info")

    def _apply_autostart_status(self, status):
        self.autostart_cb.blockSignals(True)
        self.autostart_cb.setChecked(bool(status.enabled))
        self.autostart_cb.blockSignals(False)
        self.autostart_cb.setEnabled(bool(status.supported and status.known))
        if status.error:
            self._set_status(self.autostart_status, status.error, "warn")
        elif status.enabled:
            self._set_status(self.autostart_status,
                "已开启：登录 Windows 后将正常显示主窗口。", "ok")
        elif status.blocked_by_windows:
            self._set_status(self.autostart_status,
                "开机自启已被 Windows 启动设置禁用；重新勾选将重新启用并指向当前程序。", "warn")
        elif status.stale:
            self._set_status(self.autostart_status,
                "启动项指向其它位置（可能是移动前的旧路径）；重新勾选将更新为当前程序。", "warn")
        else:
            self._set_status(self.autostart_status,
                "未开启：登录 Windows 后不会自动启动本软件。", "muted")
        self.scroll.sync_content()

    def _refresh_autostart_status(self):
        try:
            status = startup_registration.query_status()
        except Exception:
            self.autostart_cb.blockSignals(True)
            self.autostart_cb.setChecked(False)
            self.autostart_cb.blockSignals(False)
            self.autostart_cb.setEnabled(False)
            self._set_status(self.autostart_status,
                "读取开机自启状态失败：系统启动项暂时无法访问，请稍后重新进入本页重试。", "warn")
            self.scroll.sync_content()
            return
        self._apply_autostart_status(status)

    def _on_autostart_toggled(self, checked):
        try:
            ok, message = startup_registration.set_enabled(bool(checked))
        except Exception:
            ok, message = False, "保存开机自启设置失败：系统启动项暂时无法访问，请稍后重试。"
        self._refresh_autostart_status()
        if ok:
            if self.app is not None:
                self.app.toast(message, "success")
        else:
            self._set_status(self.autostart_status, message, "warn")
            if self.app is not None:
                self.app.toast(message, "error")
            self.scroll.sync_content()

    def _open_site(self, label, url):
        """统一站点打开：所有「打开官方链接」按钮走这里，加 toast 提示。"""
        try:
            os.startfile(url)
            self.app.toast(f"已打开「{label}」", "info")
        except Exception as e:
            self.app.toast(f"打开失败: {e}", "error")

    def _open_skill_download(self):
        """打开「下载 Skill」二级对话框（选择内置 Skill 导出到本地目录）。"""
        from gui_qt.skill_download import SkillDownloadDialog
        dlg = SkillDownloadDialog(self.app, self.app)
        dlg.exec()

    # ---- 软件更新（GitHub Releases） ----
    def _on_auto_update_changed(self, checked):
        cfg = load_convert_config()
        cfg["auto_check_update"] = bool(checked)
        save_convert_config(cfg)
        if checked:
            self._set_status(self.update_status, "已开启：启动后每天最多检查一次，仅托盘提示", "muted")

    def _check_update(self):
        info = getattr(self.app, "available_update", None)
        if info is not None and updater.is_newer(info.version, APP_VERSION):
            self._open_update_dialog(info)
            return
        self.update_btn.setEnabled(False)
        self.update_btn.setText("检查中…")
        self._set_status(self.update_status, "正在查询 GitHub Releases…", "muted")
        run_bg(lambda: updater.check_for_update(APP_VERSION), self._on_update_checked, owner=self)

    def _on_update_checked(self, result, err):
        self.update_btn.setEnabled(True)
        self.update_btn.setText("检查更新")
        if err:
            self._set_status(self.update_status, f"检查失败：{err}", "warn")
            return
        info, _ = result
        if info is None:
            self.app.available_update = None
            self._set_status(self.update_status, f"已是最新版本（v{APP_VERSION}）", "ok")
            return
        self.app.available_update = info
        self._show_update_available(info)
        self._open_update_dialog(info)

    def _show_update_available(self, info):
        self._set_status(
            self.update_status,
            f"发现新版本 v{info.version}（安装包 {info.size_text}）· 点右侧按钮查看并安装",
            "ok")
        self.update_btn.setText(f"更新到 v{info.version}")

    def _open_update_dialog(self, info):
        if not updater.is_newer(info.version, APP_VERSION):
            self.app.available_update = None
            self.update_btn.setText("检查更新")
            self._set_status(self.update_status, f"已是最新版本（v{APP_VERSION}）", "ok")
            return
        from gui_qt.update_dialog import UpdateDialog
        UpdateDialog(self.app, info, self).exec()

    def _sync_update_status(self):
        info = getattr(self.app, "available_update", None)
        if info is not None and updater.is_newer(info.version, APP_VERSION):
            self._show_update_available(info)
        else:
            self.update_btn.setText("检查更新")

    def _save(self):
        path = self.workdir_entry.text().strip()
        if not path:
            self.app.toast("请输入工作目录", "warning")
            return
        set_work_dir(path)
        self.app.toast(f"工作目录已设为: {path}", "success")
        # 同步刷新全局工作目录并广播到所有页面
        if hasattr(self.app, "work_dir"):
            self.app.work_dir = path
        if hasattr(self.app, "_refresh_all"):
            self.app._refresh_all()
        self.on_show()

    def _save_export(self):
        path = self.exportdir_entry.text().strip()
        if not path:
            self.app.toast("请输入导出目录", "warning")
            return
        if not os.path.isdir(path):
            try:
                os.makedirs(path, exist_ok=True)
            except Exception as e:
                self.app.toast(f"目录创建失败: {e}", "error")
                return
        set_export_dir(path)
        lock = "已锁定 · " if self.exportdir_lock_cb.isChecked() else ""
        self._set_status(self.exportdir_status, f"{lock}当前: {path}", "ok")
        self.app.toast("导出目录已保存", "success")

    # ---- FFmpeg 位置 ----

    def _update_ffmpeg_status(self):
        if self._ffmpeg_installing:
            return
        self._ffmpeg_status_generation += 1
        generation = self._ffmpeg_status_generation
        self.ffmpeg_status.setText("正在检测 FFmpeg…")
        self.ffmpeg_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")

        def work():
            from toolbox.component_trust import ComponentTrustError
            from toolbox.media_runtime import media_executable_source
            try:
                invalidate_ffmpeg_cache()
                exe = find_ffmpeg_exe(strict=True)
                ok, version, _head = self._probe_tool(exe)
                if not ok:
                    raise ComponentTrustError("运行检查失败，请检查运行环境或重新选择本机程序")
                source = media_executable_source(exe)
                if source == "managed":
                    return True, f"受管 FFmpeg 已通过完整性校验 · 版本 {version}"
                return True, f"本机 FFmpeg 可用 · 版本 {version} · {exe}"
            except FileNotFoundError:
                return False, "未找到 FFmpeg：请设置本机程序位置，或使用下方的一键下载"
            except ComponentTrustError as exc:
                return False, f"FFmpeg 检查未通过：{exc}"

        def done(result, err):
            if generation != self._ffmpeg_status_generation or self._ffmpeg_installing:
                return
            ok, message = result if not err and result else (
                False, "FFmpeg 检测失败：请检查本机程序位置后重试")
            self.ffmpeg_status.setText(message)
            color = "link-visited" if ok else "bright-text"
            self.ffmpeg_status.setStyleSheet(f"color: palette({color}); font-size: 11px;")

        try:
            run_bg(work, done)
        except Exception:
            done(None, "检测任务未能启动")

    def _browse_ffmpeg(self):
        d = QFileDialog.getExistingDirectory(
            self, "选择 FFmpeg 所在目录", self.ffmpeg_entry.text().strip() or os.getcwd())
        if d:
            self.ffmpeg_entry.setText(d)
            self.app.toast(f"已选择 FFmpeg 目录: {d}", "info")

    def _save_ffmpeg(self):
        path = self.ffmpeg_entry.text().strip()
        if path:
            is_dir = os.path.isdir(path)
            is_exe = os.path.isfile(path) and os.path.basename(path).lower().startswith("ffmpeg")
            if not (is_dir or is_exe):
                self.app.toast("路径无效：请填 ffmpeg 所在目录或 ffmpeg.exe 完整路径", "warning")
                return
        set_ffmpeg_path(path)
        invalidate_ffmpeg_cache()
        self._update_ffmpeg_status()
        self._refresh_dependencies(force=True)
        self.app.toast("FFmpeg 位置已保存" if path else "已恢复默认：使用系统 PATH", "success")

    def _release_cache_action_focus(self, *buttons, target=None):
        """即将失效的按钮持有焦点时，把焦点留在缓存卡内，避免跨卡滚动。"""
        if any(button.hasFocus() for button in buttons):
            (target or self.clean_result_label).setFocus(Qt.OtherFocusReason)

    def _clean_pycache(self):
        """只清理本程序源码字节码；扫描与删除由独立用例执行。"""
        from toolbox.python_cache import clean_python_cache
        if self._pycache_cancel is not None or self._media_cache_cleaning:
            return
        cancel = threading.Event()
        self._pycache_cancel = cancel

        def update_progress(state):
            if self._pycache_cancel is cancel:
                if state.phase == 'scan':
                    self.clean_result_label.setText(
                        f"正在统计：已扫描 {state.scanned_dirs} 个源码目录，"
                        f"找到 {state.total_files} 个待删文件")
                elif state.phase == 'delete':
                    self.pycache_progress.setTextVisible(True)
                    self.pycache_progress.setRange(0, max(1, state.total_files))
                    self.pycache_progress.setValue(state.processed_files)
                    self.pycache_progress.setFormat(
                        "%p% · %v / %m" if state.total_files else "正在检查空缓存目录")
                    self.clean_result_label.setText(
                        f"删除中：已处理 {state.processed_files} / {state.total_files} 个文件，"
                        f"已删除 {state.deleted_files} 个 · {format_size(state.deleted_bytes)}；"
                        f"失败 {state.failed_items} 项")

        def work():
            return clean_python_cache(
                cancel=cancel, progress=lambda state: post_to_main(update_progress, state))

        def done(result, err):
            self._pycache_cancel = None
            self.pycache_clean_btn.setEnabled(True)
            self.media_cache_clean_btn.setEnabled(True)
            # 清理结束时把卡片内焦点交还主操作按钮，再隐藏取消按钮
            if (self.pycache_cancel_btn.hasFocus()
                    or self.clean_result_label.hasFocus()):
                self.pycache_clean_btn.setFocus(Qt.OtherFocusReason)
            self.pycache_cancel_btn.hide()
            if err:
                self.pycache_progress.setRange(0, 1)
                self.pycache_progress.setValue(0)
                self.pycache_progress.setTextVisible(True)
                self.pycache_progress.setFormat("清理失败")
                self.clean_result_label.setText("清理失败：程序目录无法访问或任务未能执行，请检查后重试。")
                self.clean_result_label.setStyleSheet("color: palette(bright-text); font-size: 11px;")
                return
            state = "已取消" if result.cancelled else (
                "已停止（达到条目或时间上限）" if result.limited else (
                    "部分完成" if result.failed_items else "已完成"))
            self.pycache_progress.setTextVisible(True)
            if result.scan_complete:
                self.pycache_progress.setRange(0, max(1, result.total_files))
                self.pycache_progress.setValue(
                    result.processed_files if result.total_files else 1)
                self.pycache_progress.setFormat(
                    "%p% · %v / %m" if result.total_files else "未发现可删除文件")
                counts = f"已处理 {result.processed_files} / {result.total_files} 个文件；"
            else:
                self.pycache_progress.setRange(0, 1)
                self.pycache_progress.setValue(0)
                self.pycache_progress.setFormat("扫描已停止")
                counts = f"已扫描 {result.scanned_dirs} 个目录（扫描未完成，尚未删除）；"
            self.clean_result_label.setText(
                f"{state}：{counts}删除 {result.deleted_files} 个 .pyc，"
                f"移除 {result.deleted_dirs} 个空缓存目录，"
                f"{format_size(result.deleted_bytes)} · {result.elapsed_seconds:.1f} 秒；"
                f"失败 {result.failed_items} 项，保留 {result.retained_items} 项"
                "（仅程序源码；运行中新导入可能重建缓存）"
                + ("。未清理项请检查占用或目录权限后重试。" if result.failed_items else ""))
            color = "bright-text" if result.failed_items or result.limited else "link-visited"
            self.clean_result_label.setStyleSheet(f"color: palette({color}); font-size: 11px;")

        self.pycache_cancel_btn.setEnabled(True)
        self.pycache_cancel_btn.setText("取消清理")
        self.pycache_progress.setRange(0, 0)
        self.pycache_progress.setTextVisible(False)
        self.pycache_progress.show()
        self.pycache_cancel_btn.show()
        self.clean_result_label.show()
        # 先转移焦点，再禁用操作按钮，避免焦点跳出卡片
        self._release_cache_action_focus(
            self.pycache_clean_btn, self.media_cache_clean_btn,
            target=self.pycache_cancel_btn)
        self.pycache_clean_btn.setEnabled(False)
        self.media_cache_clean_btn.setEnabled(False)
        self.clean_result_label.setText("正在统计本程序源码缓存，完成后显示删除数量和百分比")
        self.clean_result_label.setStyleSheet("color: palette(text); font-size: 11px;")
        try:
            run_bg(work, done, owner=self)
        except Exception:
            done(None, "清理任务未能启动")

    def _cancel_pycache_cleanup(self):
        if self._pycache_cancel is not None:
            self._pycache_cancel.set()
            self._release_cache_action_focus(self.pycache_cancel_btn)
            self.pycache_cancel_btn.setEnabled(False)
            self.pycache_cancel_btn.setText("取消中")

    def _clean_media_sorter_cache(self):
        """清理媒体筛选页缓存（点击直接清理，无选择/确认弹窗）。

        覆盖：导入扫描缓存、磁盘缩略图缓存、MD5 计算缓存、
        已加载筛选页的内存预览缓存。
        不动「已分类 MD5 记录」——清掉后历史已分类文件会重新出现在待筛选列表。
        """
        if self._pycache_cancel is not None or self._media_cache_cleaning:
            return
        self._media_cache_cleaning = True
        self.clean_result_label.show()
        self._release_cache_action_focus(self.pycache_clean_btn, self.media_cache_clean_btn)
        self.pycache_progress.hide()
        self.pycache_clean_btn.setEnabled(False)
        self.media_cache_clean_btn.setEnabled(False)

        def work():
            cm = CacheManager()
            cm.clear_scan_cache()
            cm.clear_thumbnail_cache()
            cm.clear_md5_cache()
            return str(cm.base_dir)

        def done(result, err):
            self._media_cache_cleaning = False
            self.pycache_clean_btn.setEnabled(True)
            self.media_cache_clean_btn.setEnabled(True)
            # 仅当焦点仍在卡片内的结果区（清理启动时转过去）才交还操作按钮
            if self.clean_result_label.hasFocus():
                self.media_cache_clean_btn.setFocus(Qt.OtherFocusReason)
            if err:
                self.clean_result_label.setText(f"清理失败: {str(err)[:50]}")
                self.clean_result_label.setStyleSheet("color: palette(bright-text); font-size: 11px;")
                self.app.toast(f"清理媒体筛选缓存失败: {str(err)[:40]}", "error")
                return
            page = self.app.pages.get("image_sorter")
            if page is not None:
                try:
                    page.clear_memory_caches()
                except Exception:
                    pass
            self.clean_result_label.setText("媒体筛选缓存已清理（导入扫描/缩略图/MD5）")
            self.clean_result_label.setStyleSheet("color: palette(link-visited); font-size: 11px;")
            self.app.toast("媒体筛选缓存已清理", "success")

        self.clean_result_label.setText("清理媒体筛选缓存中...")
        self.clean_result_label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        try:
            run_bg(work, done)
        except Exception:
            done(None, "清理任务未能启动")

    # ----- 检测依赖 -----

    # 依赖规格表：(键, 显示名, 检测函数, 用途说明, 下载地址/命令, 是否可选, 安装动作)
    # 检测函数返回 (ok: bool, version: str)
    # 安装动作 action：
    #   pip        - pip install <下载地址>
    #   ffmpeg     - 一键下载官方包 + 安装教程
    #   external   - 打开官方下载页，用户自行安装
    #   pw_shell / asr_program / asr_model / clip_model / proxy_core - 程序内一键下载组件
    # 可选依赖未安装时标「可选」而非「缺失」，不计入缺失数量，不影响主流程
    # FULL 内置版随包提供、状态显示「已内置」的组件
    _FULL_BUNDLED = {"ffmpeg", "ffprobe", "pw_shell", "asr_program",
                     "asr_model", "clip_model"}
    _DEP_AUTO_REFRESH_SECONDS = 30

    _DEPENDENCIES = [
        ("ffmpeg", "FFmpeg", "_check_ffmpeg_detail",
         "视频处理、转码、合并、截图等核心功能", "https://www.gyan.dev/ffmpeg/builds/", False, "ffmpeg"),
        ("ffprobe", "FFprobe", "_check_ffprobe_detail",
         "ffmpeg 同包，探测视频元数据（分辨率/时长/编码）", "https://www.gyan.dev/ffmpeg/builds/", False, "ffmpeg"),
        ("PySide6", "PySide6", "_check_pyside6_detail",
         "桌面 GUI 框架（Qt for Python）", "pip install PySide6", False, "pip"),
        ("requests", "requests", "_check_requests_detail",
         "HTTP 请求库（各平台 API 调用）", "pip install requests", False, "pip"),
        ("PIL", "Pillow", "_check_pillow_detail",
         "图片处理（封面 / 截图）", "pip install Pillow", False, "pip"),
        ("bs4", "BeautifulSoup4", "_check_bs4_detail",
         "HTML 解析（封面 / 简介提取）", "pip install beautifulsoup4", False, "pip"),
        ("lxml", "lxml", "_check_lxml_detail",
         "更快的 HTML/XML 解析依赖", "pip install lxml", False, "pip"),
        ("httpx", "httpx", "_check_httpx_detail",
         "HTTP 请求库（B站 / 视频解析 / 腾讯文档）", "pip install httpx", False, "pip"),
        ("openpyxl", "openpyxl", "_check_openpyxl_detail",
         "Excel 表格导入导出", "pip install openpyxl", False, "pip"),
        ("mutagen", "mutagen", "_check_mutagen_detail",
         "音乐标签读写（MP3 / FLAC 等）", "pip install mutagen", False, "pip"),
        ("pyzipper", "证据加密组件", "_check_pyzipper_detail",
         "可选：证书记录的 AES-256 ZIP 加密导出，不装不影响其他功能",
         "pip install pyzipper==0.4.0 pycryptodomex==3.24.2", True, "pip"),
        ("websocket", "websocket-client", "_check_websocket_detail",
         "直播弹幕长连接（B站 / 抖音）", "pip install websocket-client", False, "pip"),
        ("playwright", "playwright", "_check_playwright_detail",
         "登录 / 采集浏览器驱动（缺失时相关页面不可用）", "pip install playwright", False, "pip"),
        ("douyin_sign", "抖音签名环境", "_check_douyin_sign_detail",
         "抖音评论区/弹幕/视频详情接口的 a_bogus 签名（node 或 Playwright 内置 node）",
         "https://nodejs.org/zh-cn", False, "external"),
        ("pw_shell", "采集引擎", "_check_pw_shell_detail",
         "无系统 Edge/Chrome 时的浏览器内核（约 91MB，系统已装 Edge 则不需要）",
         "https://playwright.dev/", True, "pw_shell"),
        ("asr_program", "本地转写程序", "_check_asr_program_detail",
         "离线字幕转写程序（约 84MB；不装可用在线转写接口）",
         "https://www.modelscope.cn/", True, "asr_program"),
        ("asr_model", "本地转写模型", "_check_asr_model_detail",
         "离线转写模型，越大越准也越慢（Tiny 72MB ~ Large 2944MB）",
         "https://www.modelscope.cn/", True, "asr_model"),
        ("clip_model", "图识别模型", "_check_clip_model_detail",
         "以图搜图的 CLIP 视觉编码器（约 85MB，仅图识别使用）",
         "https://hf-mirror.com/", True, "clip_model"),
        ("scan_crop_model", "扫描精裁模型", "_check_scan_crop_model_detail",
         "周边扫描件圆角卡/异形件/低对比白卡精裁（约 1.4GB；圆形仍走脚本）",
         "https://github.com/ZhengPeng7/BiRefNet/releases", True, "scan_crop_model"),
        ("local_llm_runtime", "本地总结模块", "_check_local_llm_runtime_detail",
         "可选 CPU / GPU 推理模块，可在右侧选择下载或卸载；FULL 版也不内置",
         "https://github.com/ggml-org/llama.cpp/releases", True, "local_llm"),
        ("local_llm_model", "本地总结模型", "_check_local_llm_model_detail",
         "可选 GGUF 模型，与推理模块分开准备；支持下载或导入",
         "https://huggingface.co/Qwen", True, "local_llm"),
        ("git", "Git", "_check_git_detail",
         "可选：本地资料站拉取代码 / 版本回退（不装不影响其他功能）",
         "https://git-scm.com/download/win", True, "external"),
        ("node", "Node.js", "_check_node_detail",
         "可选：本地资料站前端构建（需 node + npm 同时在 PATH，内置 node 无 npm）",
         "https://nodejs.org/zh-cn", True, "external"),
        ("proxy_core", "代理内核", "_check_proxy_core_detail",
         "可选：网络代理页使用固定可信版本；仅接受官方固定包下载或同包本地导入，启动前复验",
         "https://github.com/MetaCubeX/mihomo/releases", True, "proxy_core"),
        ("cloudflared", "cloudflared（Cloudflare 隧道）", "_check_cloudflared_detail",
         "可选：WebUI 公网快速隧道（临时 HTTPS 地址，无需账号）",
         "https://github.com/cloudflare/cloudflared/releases", True, "external"),
        ("tailscale", "Tailscale", "_check_tailscale_detail",
         "可选：WebUI 公网私有网络（需登录，启动能力后续接入）",
         "https://tailscale.com/download", True, "external"),
        ("frpc", "frp 客户端", "_check_frpc_detail",
         "可选：WebUI 自建服务器隧道（需 frpc 配置，启动能力后续接入）",
         "https://github.com/fatedier/frp/releases", True, "external"),
    ]

    def _dependency_extra(self, key, ok):
        """后台线程补充依赖行所需事实，避免回填界面时重复校验大文件。"""
        extra = {}
        try:
            if key == "douyin_sign":
                import multi_downloader as md
                extra["node_path"] = md._find_node()
            elif key == "asr_model":
                from toolbox.asr_engine import LOCAL_MODELS, local_model_present
                present = []
                for mkey, _label, _size in LOCAL_MODELS:
                    try:
                        if local_model_present(mkey):
                            present.append(mkey)
                    except Exception:
                        continue
                extra["present_models"] = present
            elif key == "asr_program":
                extra["verified"] = bool(ok)
            elif key == "pw_shell":
                from toolbox.browser import headless_shell_installed, headless_shell_size
                available = bool(ok and headless_shell_installed())
                extra["uninstall_available"] = available
                if available:
                    extra["shell_size"] = int(headless_shell_size())
            elif key == "clip_model":
                if ok:
                    from toolbox import image_embedding
                    files = image_embedding.find_model_files(
                        image_embedding.default_model_dir_readonly())
                    size = 0
                    for path in files:
                        try:
                            size += path.stat().st_size
                        except OSError:
                            continue
                    extra["model_files"] = bool(files)
                    extra["model_size"] = size
            elif key == "scan_crop_model":
                from toolbox import scan_crop_models
                snap = scan_crop_models.status()
                extra["model_present"] = bool(snap.get("present") or snap.get("partial"))
                extra["model_partial"] = bool(snap.get("partial"))
                extra["model_size"] = int(snap.get("size") or 0)
                extra["model_runtime"] = bool(snap.get("runtime"))
                extra["model_root"] = str(snap.get("root") or "")
                try:
                    extra["model_enabled"] = bool(
                        load_convert_config().get("scan_crop_model_enabled", True))
                except Exception:
                    extra["model_enabled"] = True
            elif key == "proxy_core":
                extra["verified"] = bool(ok)
                if ok:
                    from toolbox.proxy import core as proxy_core_module
                    extra["running"] = bool(proxy_core_module.is_running())
        except Exception:
            pass
        return extra

    def _refresh_dependencies(self, *, force=False):
        """依赖检测：骨架屏占位 + 后台线程执行（打开页面不卡顿）。

        首次检测先渲染灰色骨架条（脉冲动画），检测完成回填结果并缓存；
        再次进入页面复用缓存，缓存过期或手动重新检测时后台静默复核，
        结果未变化不重建界面。
        """
        if self._dep_loading:
            if force:
                self._dep_refresh_pending = True
            elif self._dep_cache is None and not self._skel_timer.isActive():
                self._skel_timer.start()
            return
        if (not force and self._dep_cache is not None
                and time.monotonic() - self._dep_last_refresh
                < self._DEP_AUTO_REFRESH_SECONDS):
            return
        self._dep_loading = True
        self.recheck_btn.setEnabled(False)
        if self._dep_cache is None:
            self._show_dep_skeleton()

        def work():
            results = []
            for key, name, fn_name, usage, url, optional, _action in self._DEPENDENCIES:
                fn = getattr(self, fn_name)
                try:
                    ok, version = fn()
                except Exception:
                    ok, version = False, "异常"
                results.append((key, name, ok, version,
                                self._dependency_extra(key, ok)))
            return results

        def done(result, err):
            self._dep_loading = False
            self.recheck_btn.setEnabled(True)
            self._stop_dep_skeleton()
            if err or result is None:
                self._dep_last_refresh = 0.0
                self._dep_cache = None
                self._clear_dep_rows()
                tip = QLabel(f"依赖检测失败: {err or '未知错误'}")
                tip.setStyleSheet("color: palette(bright-text); font-size: 11px; padding: 2px;")
                self.dependency_layout.addWidget(tip)
                self.scroll.sync_content()
                pending = self._dep_refresh_pending
                self._dep_refresh_pending = False
                if pending:
                    QTimer.singleShot(
                        0, lambda: self._refresh_dependencies(force=True))
                return
            changed = result != self._dep_cache
            self._dep_cache = result
            self._dep_last_refresh = time.monotonic()
            if changed:
                self._fill_dep_rows(result)
            pending = self._dep_refresh_pending
            self._dep_refresh_pending = False
            if pending:
                QTimer.singleShot(
                    0, lambda: self._refresh_dependencies(force=True))

        run_bg(work, done)

    # ----- 骨架屏 -----

    def _clear_dep_rows(self):
        if hasattr(self, "dep_install_feedback"):
            self.dep_install_feedback.hide()
            self.dep_install_feedback.setParent(self)
        while self.dependency_layout.count():
            item = self.dependency_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

    @staticmethod
    def _skel_style(color):
        return ("QFrame#depSkelRow { background: palette(alternate-base);"
                " border-radius: 4px; }"
                "QLabel#depSkelBar { background: %s; border-radius: 4px; }" % color)

    def _skel_bar(self, width=None):
        bar = QLabel()
        bar.setObjectName("depSkelBar")
        bar.setFixedHeight(14)
        if width:
            bar.setFixedWidth(width)
        self._skel_bars.append(bar)
        return bar

    def _show_dep_skeleton(self):
        """按依赖行布局渲染灰色骨架条占位（后台检测完成后替换）。"""
        self._clear_dep_rows()
        self._skel_bars = []
        self._skel_rows = []
        style = self._skel_style("palette(midlight)")
        for _spec in self._DEPENDENCIES:
            row = QFrame()
            row.setObjectName("depSkelRow")
            row.setStyleSheet(style)
            h = QHBoxLayout(row)
            h.setContentsMargins(8, 4, 8, 4)
            h.setSpacing(8)
            for width in (70, 110, 180):
                h.addWidget(self._skel_bar(width))
            h.addWidget(self._skel_bar(), 1)
            self._skel_rows.append(row)
            self.dependency_layout.addWidget(row)
        tip = QLabel("正在检测依赖…")
        tip.setStyleSheet("color: palette(placeholder-text); font-size: 11px; padding: 2px;")
        self.dependency_layout.addWidget(tip)
        self._skel_phase = 0
        self._skel_timer.start()
        self.scroll.sync_content()

    def _pulse_dep_skeleton(self):
        self._skel_phase = 1 - self._skel_phase
        color = "palette(shadow)" if self._skel_phase else "palette(midlight)"
        style = self._skel_style(color)
        for row in self._skel_rows:
            row.setStyleSheet(style)

    def _stop_dep_skeleton(self):
        self._skel_timer.stop()
        self._skel_bars = []
        self._skel_rows = []

    def _fill_dep_rows(self, results):
        """按检测结果重建依赖清单：每项一行 + 一键下载/安装按钮（缺失项标红）。"""
        self._clear_dep_rows()
        missing = 0
        optional_missing = 0
        for spec, item in zip(self._DEPENDENCIES, results):
            key, name, fn_name, usage, url, optional, action = spec
            _rk, _rn, ok, version = item[:4]
            extra = item[4] if len(item) > 4 and isinstance(item[4], dict) else {}
            # 三种状态：已安装 / 缺失（必装，标红）/ 可选（未装，中性色）
            # FULL 版内置项显示「已内置」，与用户自行安装区分
            # 本机 FFmpeg 的来源由后台检测确认，不凭 FULL 版本误标为内置。
            bundled = (key not in ("ffmpeg", "ffprobe") and key in self._FULL_BUNDLED and ok
                       and edition.is_full())
            if ok:
                mark_text = "已内置" if bundled else "已安装"
                mark_color = "palette(link-visited)"
                name_color, row_bg = "palette(text)", "palette(midlight)"
            elif optional:
                mark_text, mark_color = "可选", "palette(placeholder-text)"
                name_color, row_bg = "palette(text)", "palette(alternate-base)"
            else:
                mark_text, mark_color = "缺失", "palette(bright-text)"
                name_color, row_bg = "palette(bright-text)", "palette(light)"
            row = QFrame()
            row.setObjectName("depRow")
            row.setStyleSheet(
                "QFrame#depRow { background: %s; border-radius: 4px; }" % row_bg)
            row.setProperty("dependencyKey", key)
            row_layout = QVBoxLayout(row)
            row_layout.setContentsMargins(8, 4, 8, 4)
            row_layout.setSpacing(4)
            h = QHBoxLayout()
            row_layout.addLayout(h)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(8)
            # 状态指示
            mark = QLabel(mark_text)
            mark.setStyleSheet(
                "color: %s; font-weight: bold; font-size: 12px;"
                " background: transparent; border: none;" % mark_color)
            mark.setFixedWidth(70)
            h.addWidget(mark)
            name_lbl = QLabel(f"{name}")
            name_lbl.setStyleSheet(
                "color: %s; font-weight: bold; font-size: 12px;"
                " background: transparent; border: none;" % name_color)
            name_lbl.setFixedWidth(110)
            h.addWidget(name_lbl)
            ver_lbl = QLabel(version or "—")
            ver_lbl.setStyleSheet(
                "color: palette(placeholder-text); font-size: 11px; background: transparent; border: none;")
            ver_lbl.setFixedWidth(180)
            if key == "douyin_sign":
                node_path = extra.get("node_path")
                if node_path:
                    ver_lbl.setToolTip(f"node 位置: {node_path}")
            h.addWidget(ver_lbl)
            usage_lbl = QLabel(usage)
            usage_lbl.setStyleSheet(
                "color: palette(placeholder-text); font-size: 11px; background: transparent; border: none;")
            usage_lbl.setWordWrap(True)
            h.addWidget(usage_lbl, 1)
            # 安装动作统一在本卡片完成（约定 11），功能页只保留说明文案
            # 打包态（frozen）没有可用的 pip：装到的是用户自己的 Python 而不是程序本身，
            # 所以 pip 类依赖只提示重装，不给会误导的「安装」按钮
            if action == "pip" and not ok:
                if getattr(sys, "frozen", False):
                    hint = QLabel("未内置，请重装软件")
                    hint.setStyleSheet(
                        "color: palette(placeholder-text); font-size: 11px;"
                        " background: transparent; border: none;")
                    h.addWidget(hint)
                else:
                    install_btn = self._dep_btn("安装", variant="primary")
                    install_btn.setObjectName("dependencyInstall_" + key)
                    install_btn.clicked.connect(
                        lambda _c=False, k=key, n=name, u=url:
                        self._pip_install(k, n, u))
                    h.addWidget(install_btn)
            elif action == "ffmpeg" and not ok:
                # 两者同一个官方包：一键下载装好 ffmpeg，ffprobe 随之可用
                h.addWidget(self._dep_btn("一键下载", self._install_ffmpeg))
                h.addWidget(self._dep_btn("教程", self._show_ffmpeg_tutorial))
            elif action == "external" and not ok:
                dl_btn = self._dep_btn(
                    "下载", lambda n=name, u=url: self._open_browser_for_dep(n, u))
                dl_btn.setToolTip("打开官方下载页；安装后需把安装目录加入系统 PATH")
                h.addWidget(dl_btn)
            elif action == "pw_shell" and not ok:
                h.addWidget(self._dep_btn("下载", self._download_pw_shell))
            elif action == "asr_program" and not ok:
                h.addWidget(self._dep_btn("下载", self._download_asr_program))
            elif action == "asr_model":
                from toolbox.asr_engine import LOCAL_MODELS
                combo = QComboBox()
                combo.setFixedWidth(210)
                for mkey, label, size_mb in LOCAL_MODELS:
                    combo.addItem(f"{label} · {size_mb}MB", mkey)
                if "present_models" in extra:
                    present_models = list(extra.get("present_models") or ())
                else:
                    from toolbox.asr_engine import local_model_present
                    present_models = [mkey for mkey, _label, _size in LOCAL_MODELS
                                      if local_model_present(mkey)]
                if present_models:
                    for index in range(combo.count()):
                        if combo.itemData(index) in present_models:
                            combo.setCurrentIndex(index)
                            break
                h.addWidget(combo)
                h.addWidget(self._dep_btn(
                    "下载", lambda c=combo: self._download_asr_model(c.currentData())))
                if present_models and not bundled:
                    uninstall = self._dep_btn("卸载")
                    uninstall.setToolTip("卸载下拉选中的转写模型")
                    uninstall.clicked.connect(
                        lambda _c=False, c=combo: self._confirm_uninstall_asr_model(c))
                    h.addWidget(uninstall)
            elif action == "clip_model" and not ok:
                h.addWidget(self._dep_btn("下载", self._download_clip_model))
            elif action == "scan_crop_model":
                enabled_cb = QCheckBox("启用模型精裁")
                enabled_cb.setChecked(bool(extra.get("model_enabled", True)))
                enabled_cb.setToolTip(
                    "圆角卡、异形件和低对比白卡使用 BiRefNet_HR / SAM 2.1；"
                    "圆形继续走脚本椭圆裁剪，失败自动回退脚本")
                enabled_cb.toggled.connect(self._set_scan_crop_model_enabled)
                h.addWidget(enabled_cb)
                if not extra.get("model_present"):
                    dl_btn = self._dep_btn("下载", self._download_scan_crop_model)
                    dl_btn.setToolTip(
                        "下载到统一模型目录（约 1.4GB，逐文件校验长度与 SHA-256）")
                    h.addWidget(dl_btn)
                else:
                    from toolbox import scan_crop_models
                    size = int(extra.get("model_size") or 0)
                    self._add_uninstall_btn(
                        h, "扫描精裁模型",
                        "只删除统一模型目录 models/scan_crop 中的扫描模型（当前约 %s），"
                        "不影响转写模型、CLIP 或其它文件；删除后可重新下载。"
                        % format_size(size),
                        scan_crop_models.uninstall)
            elif action == "local_llm":
                shortcut_layout = h
                if self._dependency_compact:
                    shortcut_layout = QHBoxLayout()
                    shortcut_layout.addStretch(1)
                self.local_llm_panel.add_dependency_shortcuts(shortcut_layout, key)
                if self._dependency_compact:
                    row_layout.addLayout(shortcut_layout)
            elif action == "proxy_core" and not ok:
                dl_btn = self._dep_btn("下载", self._download_proxy_core)
                dl_btn.setToolTip("下载固定官方版本并校验；仅复用完整可信包，不支持部分续传")
                h.addWidget(dl_btn)
                local_btn = self._dep_btn("本地导入", self._import_proxy_core)
                local_btn.setToolTip("仅接受与固定官方版本长度及 SHA-256 一致的 ZIP 包")
                h.addWidget(local_btn)
            # 应用自行下载的本地组件：仅受控目录确实存在文件时提供卸载
            if ok and not bundled:
                if key == "pw_shell":
                    from toolbox.browser import (headless_shell_installed,
                                                 headless_shell_size,
                                                 uninstall_headless_shell)
                    available = (bool(extra.get("uninstall_available"))
                                 if "uninstall_available" in extra
                                 else headless_shell_installed())
                    if available:
                        size = (int(extra.get("shell_size") or 0)
                                if "shell_size" in extra
                                else headless_shell_size())
                        self._add_uninstall_btn(
                            h, "采集引擎",
                            "只删除程序下载的采集内核（当前约 %s），系统 Edge/Chrome "
                            "不受影响；删除后无系统浏览器时相关采集会不可用，可重新下载。"
                            % format_size(size),
                            uninstall_headless_shell,
                            "只删除本地下载的采集内核")
                elif key == "asr_program":
                    from toolbox.asr_engine import uninstall_local_program
                    if extra.get("verified", ok):
                        self._add_uninstall_btn(
                            h, "本地转写程序",
                            "删除后本地离线字幕转写不可用（在线转写不受影响），可重新下载。",
                            uninstall_local_program)
                elif key == "clip_model":
                    from toolbox import image_embedding
                    if "model_files" in extra:
                        has_files = bool(extra.get("model_files"))
                        size = int(extra.get("model_size") or 0)
                    else:
                        files = image_embedding.find_model_files(
                            image_embedding.default_model_dir_readonly())
                        has_files = bool(files)
                        size = 0
                        for path in files:
                            try:
                                size += path.stat().st_size
                            except OSError:
                                continue
                    if has_files:
                        self._add_uninstall_btn(
                            h, "图识别模型",
                            "只删除默认模型目录中的模型（当前约 %s），自定义路径与内置模型"
                            "不受影响；删除后可重新下载。" % format_size(size),
                            image_embedding.uninstall_default_model)
                elif key == "proxy_core":
                    from toolbox.proxy import install as proxy_install
                    if "verified" in extra:
                        verified = bool(extra.get("verified"))
                        running = bool(extra.get("running"))
                    else:
                        verified = proxy_install.installed() is not None
                        from toolbox.proxy import core as proxy_core_module
                        running = proxy_core_module.is_running() if verified else False
                    if verified:
                        self._add_uninstall_btn(
                            h, "代理内核",
                            "删除后内置代理不可用，外部内核与提供商配置不受影响；可重新下载。"
                            + ("当前内核正在运行，请先在网络代理页停止。" if running else ""),
                            proxy_install.uninstall_core,
                            "运行中需先停止代理" if running else "")
            if not ok:
                if optional:
                    optional_missing += 1
                else:
                    missing += 1
            if key == self._pip_key:
                row_layout.addWidget(self.dep_install_feedback)
                self.dep_install_feedback.show()
            self.dependency_layout.addWidget(row)
        self._sync_dependency_busy()
        # 总览标签 —— 通过顶部右侧的依赖卡片对外展示
        if missing or optional_missing:
            parts = []
            if missing:
                parts.append(
                    f"{missing} 项缺失（已标红 · 点「安装」自动修复，FFmpeg 可一键下载或看教程）")
            if optional_missing:
                parts.append(f"{optional_missing} 项可选未安装（不影响主流程）")
            summary = QLabel("检测完成：" + "；".join(parts))
            summary.setStyleSheet(
                "color: %s; font-size: 11px; padding: 2px;" % (
                    "palette(bright-text)" if missing else "palette(placeholder-text)"))
        else:
            summary = QLabel("所有依赖已就绪")
            summary.setStyleSheet(
                "color: palette(link-visited); font-size: 11px; padding: 2px;")
        self.dependency_layout.addWidget(summary)
        self.scroll.sync_content()

    # ----- 依赖检测实现：返回 (ok, version_str) -----

    def _probe_tool(self, exe: str):
        """运行 <exe> -version，返回 (ok, 版本号, 首行原文)。

        版本号只取首行 "version" 后的一个词（如 6.1.1 / 9.0-full_build-www.gyan.dev），
        避免整行截断后出现 "…Copyright (c) 2" 这类残缺串。
        """
        try:
            from toolbox.media_runtime import verify_media_executable, media_process_environment
            from toolbox.subprocess_guard import run
            name = Path(exe).name.lower()
            if name not in ("ffmpeg.exe", "ffprobe.exe"):
                return False, "", ""
            verified = verify_media_executable(exe, probe=name == "ffprobe.exe")
            r = run([verified, "-version"], capture_output=True, timeout=3, text=True,
                    max_output_bytes=64 * 1024, check=True, env=media_process_environment())
        except Exception:
            return False, "", ""
        if r.returncode != 0:
            return False, "", ""
        lines = (r.stdout or "").splitlines()
        head = lines[0] if lines else ""
        m = re.match(r"(?:ffmpeg|ffprobe) version ([A-Za-z0-9][A-Za-z0-9._+-]{0,95})(?:\s|$)", head)
        if not m:
            return False, "", ""
        return True, m.group(1), Path(exe).stem + " version " + m.group(1)

    def _check_ffmpeg_detail(self):
        ok, ver, _head = self._probe_tool(find_ffmpeg_exe())
        return ok, ver

    def _check_ffprobe_detail(self):
        ok, ver, _head = self._probe_tool(find_ffprobe_exe())
        return ok, ver

    def _check_pyside6_detail(self):
        try:
            import PySide6
            ver = getattr(PySide6, "__version__", "?")
            return True, f"PySide6 {ver}"
        except Exception:
            return False, ""

    def _check_requests_detail(self):
        try:
            import requests
            return True, f"requests {requests.__version__}"
        except Exception:
            return False, ""

    def _check_pillow_detail(self):
        try:
            import PIL
            return True, f"Pillow {PIL.__version__}"
        except Exception:
            return False, ""

    def _check_bs4_detail(self):
        try:
            import bs4
            from importlib.metadata import version as pkg_version
            try:
                ver = pkg_version("beautifulsoup4")
            except Exception:
                ver = "?"
            return True, f"bs4 {ver}"
        except Exception:
            return False, ""

    def _check_lxml_detail(self):
        try:
            import lxml
            from importlib.metadata import version as pkg_version
            try:
                ver = pkg_version("lxml")
            except Exception:
                ver = "?"
            return True, f"lxml {ver}"
        except Exception:
            return False, ""

    def _check_httpx_detail(self):
        try:
            import httpx
            return True, f"httpx {getattr(httpx, '__version__', '?')}"
        except Exception:
            return False, ""

    def _check_openpyxl_detail(self):
        try:
            import openpyxl
            return True, f"openpyxl {getattr(openpyxl, '__version__', '?')}"
        except Exception:
            return False, ""

    def _check_mutagen_detail(self):
        try:
            import mutagen
            return True, f"mutagen {getattr(mutagen, 'version_string', '?')}"
        except Exception:
            return False, ""

    def _check_pyzipper_detail(self):
        """证据加密导出可选依赖；同时导入其 AES 后端，避免只见包名却不能使用。"""
        try:
            import pyzipper
            from Cryptodome.Cipher import AES  # noqa: F401 - 同时核对二进制后端
            return True, f"pyzipper {getattr(pyzipper, '__version__', '?')} · AES-256"
        except Exception:
            return False, ""

    def _check_websocket_detail(self):
        """直播弹幕走 websocket-client（import 名 websocket，包名不同）。"""
        try:
            import websocket  # noqa: F401
            from importlib.metadata import version as pkg_version
            try:
                ver = pkg_version("websocket-client")
            except Exception:
                ver = "?"
            return True, f"websocket-client {ver}"
        except Exception:
            return False, ""

    def _check_playwright_detail(self):
        try:
            import playwright  # noqa: F401
            from importlib.metadata import version as pkg_version
            try:
                ver = pkg_version("playwright")
            except Exception:
                ver = "?"
            return True, f"playwright {ver}"
        except Exception:
            return False, ""

    def _check_pw_shell_detail(self):
        """采集引擎：系统 Edge / Chrome 任一存在即可，否则需要本地内核。"""
        from toolbox.browser import detect, headless_shell_installed
        try:
            env = detect()
        except Exception:
            env = {"edge": None, "chrome": None}
        shell = headless_shell_installed()
        if env.get("edge"):
            return True, f"系统 Edge {env['edge']}" + (" · 本地内核已下载" if shell else "")
        if env.get("chrome"):
            return True, f"系统 Chrome {env['chrome']}" + (" · 本地内核已下载" if shell else "")
        if shell:
            return True, "本地内核已就绪"
        return False, ""

    def _check_asr_program_detail(self):
        from toolbox.asr_engine import local_program_path, local_program_ready
        from toolbox.utils import format_size
        if not local_program_ready():
            return False, ""
        try:
            return True, f"已下载 {format_size(local_program_path().stat().st_size)}"
        except Exception:
            return True, "已下载"

    def _check_asr_model_detail(self):
        from toolbox.asr_engine import LOCAL_MODELS, local_model_ready
        ready = [label for key, label, _size in LOCAL_MODELS if local_model_ready(key)]
        if not ready:
            return False, ""
        name = ready[0].split("（")[0]
        return True, (f"{name} 等 {len(ready)} 个" if len(ready) > 1 else name)

    def _check_scan_crop_model_detail(self):
        from toolbox import scan_crop_models
        snap = scan_crop_models.status()
        if not snap.get("runtime"):
            return False, "缺 onnxruntime"
        if snap.get("present"):
            size = int(snap.get("size") or 0)
            return True, (f"BiRefNet_HR + SAM 2.1 · {size / 1024 ** 3:.2f}GB"
                          if size else "BiRefNet_HR + SAM 2.1")
        if snap.get("partial"):
            return False, "文件不完整，请卸载后重下"
        return False, "未下载"

    def _set_scan_crop_model_enabled(self, checked):
        from toolbox.config_manager import set_scan_crop_model_enabled
        try:
            set_scan_crop_model_enabled(bool(checked))
        except Exception:
            self.app.toast("保存扫描精裁模型开关失败", "error")
            self._refresh_dependencies(force=True)
            return
        text = "扫描精裁模型：已启用" if checked else "扫描精裁模型：已关闭（继续使用纯脚本）"
        self.dep_status.setText(text)
        self.dep_status.setStyleSheet(
            "color: palette(link-visited); font-size: 11px;")
        self._refresh_dependencies(force=True)

    def _download_scan_crop_model(self):
        from toolbox import scan_crop_models

        def work(report):
            def on_progress(done, total):
                total = total or 1
                pct = max(0.0, min(100.0, done * 100.0 / total))
                report(f"{pct:.1f}% · {done / 1024 ** 2:.1f} / {total / 1024 ** 2:.1f} MB")

            try:
                scan_crop_models.download(progress=on_progress)
            except Exception as exc:
                raise scan_crop_models.ScanModelError(
                    scan_crop_models.error_text(exc)) from None

        self._start_dep_download("扫描精裁模型", work)

    def _check_clip_model_detail(self):
        from toolbox import image_embedding
        if getattr(image_embedding, "ort", None) is None:
            return False, "缺 onnxruntime"
        try:
            configured = str(load_convert_config().get("image_search_model") or "")
        except Exception:
            configured = ""
        try:
            selected = image_embedding.selected_model_path(configured)
        except Exception:
            return False, ""
        status = image_embedding.model_status(selected)
        if not status.get("ready"):
            return False, ""
        size = status.get("size") or 0
        return True, (f"已就绪 {size / 1024 ** 2:.0f}MB" if size else "已就绪")

    def _check_local_llm_runtime_detail(self):
        from toolbox.livestream_summary import optional_runtime
        snapshot = optional_runtime.status()
        installed = [str(item.get("label") or item["id"])
                     for item in snapshot.get("runtimes", ()) if item.get("installed")]
        return bool(installed), " / ".join(installed) or (
            "未下载" if snapshot.get("supported") else "仅支持 Windows x64")

    def _check_local_llm_model_detail(self):
        from toolbox.livestream_summary import optional_runtime
        models = optional_runtime.status().get("models", ())
        return bool(models), f"{len(models)} 个已准备" if models else "未准备"

    def _check_git_detail(self):
        """可选依赖：本地资料站拉代码用 Git（要求已在 PATH）。"""
        from toolbox.dependency_probe import probe_git
        return probe_git()

    def _check_cloudflared_detail(self):
        from toolbox.webui_tunnel import get_tunnel
        path = get_tunnel().detect().get("cloudflare") or ""
        return bool(path), path

    def _check_tailscale_detail(self):
        from toolbox.webui_tunnel import get_tunnel
        path = get_tunnel().detect().get("tailscale") or ""
        return bool(path), path

    def _check_frpc_detail(self):
        from toolbox.webui_tunnel import get_tunnel
        path = get_tunnel().detect().get("frp") or ""
        return bool(path), path

    def _check_proxy_core_detail(self):
        """只把通过固定包与 exe 复验的受控内核判为就绪。"""
        from toolbox.proxy import install as proxy_install
        try:
            if proxy_install.installed() is not None:
                return True, "已校验固定版本"
            if proxy_install.cache_ready():
                return False, "安装包已校验，待安装"
        except Exception:
            return False, "校验不可用，请重新检测"
        return False, "未校验，请安装固定版本"

    def _check_node_detail(self):
        """可选依赖：本地资料站前端构建需要 node + npm 同时在 PATH。

        打包自带的 Playwright 驱动里只有 node.exe、没有 npm，所以不能用
        `multi_downloader._find_node()` 的兜底结果来判断这一项。
        """
        from toolbox.dependency_probe import probe_node
        return probe_node()

    def _check_douyin_sign_detail(self):
        """抖音签名环境：node 可用 + a_bogus 能生成签名。

        node 来源（PATH / Playwright 内置 / 安装位）决定显示文案；
        签名跑不通时抖音评论区会恒 0 条——这是它的核心诊断项。
        """
        import shutil
        try:
            import multi_downloader as md
            sig = md._douyin_abogus(
                "device_platform=webapp&aid=6383&count=20", md.UA_PC)
            if not sig:
                return False, "签名失败"
            node = md._find_node()
            which = shutil.which("node")
            src = "PATH" if which and os.path.normcase(os.path.abspath(node)) \
                == os.path.normcase(os.path.abspath(which)) else "Playwright 内置"
            return True, f"node: {src}"
        except Exception as e:
            return False, f"node 未找到: {str(e)[:20]}"

    # ----- 缺失项快捷安装 -----

    def _dep_btn(self, text, slot=None, *, variant="secondary"):
        """依赖行里的小按钮（高亮主色，等比缩进）。"""
        btn = QPushButton(text)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setProperty("variant", variant)
        btn.setStyleSheet("padding: 4px 10px; font-size: 11px;")
        if slot is not None:
            btn.clicked.connect(lambda _c=False: slot())
        return btn

    def _add_uninstall_btn(self, layout, name, detail, action, tooltip=""):
        btn = self._dep_btn("卸载", variant="danger")
        btn.setToolTip(tooltip or ("卸载 %s" % name))
        btn.clicked.connect(
            lambda _checked=False: self._confirm_and_uninstall(name, detail, action))
        layout.addWidget(btn)
        return btn

    def _confirm_and_uninstall(self, name, detail, action):
        if self._dep_downloading:
            self.app.toast("已有组件下载或卸载在进行中", "warning")
            return
        box = QMessageBox(self)
        box.setWindowTitle("卸载组件")
        box.setIcon(QMessageBox.Warning)
        box.setText("卸载%s？" % name)
        box.setInformativeText(detail)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        if box.exec() != QMessageBox.Yes:
            return
        self._dep_downloading = True
        self.dep_status.setText("正在卸载 %s…" % name)
        self.dep_status.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")

        def done(result, err):
            self._dep_downloading = False
            if err or not result:
                message = str(err or "未知错误")[:300]
                self.dep_status.setText("%s 卸载失败：%s" % (name, message))
                self.dep_status.setStyleSheet(
                    "color: palette(bright-text); font-size: 11px;")
                self.app.toast("%s 卸载失败" % name, "error")
            else:
                ok, freed, message = result
                if ok:
                    suffix = ("（释放 %s）" % format_size(freed)) if freed else ""
                    self.dep_status.setText("%s：%s%s" % (name, message, suffix))
                    self.dep_status.setStyleSheet(
                        "color: palette(link-visited); font-size: 11px;")
                    self.app.toast("%s 已卸载" % name, "success")
                else:
                    self.dep_status.setText("%s 卸载失败：%s" % (name, message))
                    self.dep_status.setStyleSheet(
                        "color: palette(bright-text); font-size: 11px;")
                    self.app.toast("%s 卸载失败" % name, "error")
            self._refresh_dependencies(force=True)

        run_bg(action, done)

    def _confirm_uninstall_asr_model(self, combo):
        from toolbox.asr_engine import local_model_present, uninstall_local_model

        key = combo.currentData()
        label = combo.currentText()
        if not local_model_present(key):
            self.app.toast("该转写模型未下载", "warning")
            return
        self._confirm_and_uninstall(
            "转写模型 %s" % label.split(" · ")[0],
            "将删除该模型目录；其他模型与已导出的字幕不受影响，可重新下载。",
            lambda: uninstall_local_model(key))

    def _start_dep_download(self, name, work):
        """组件下载统一入口：work(report) 在后台跑，report 回主线程写进度。

        所有安装动作只在全局设置里发起（约定 11）；完成后重跑依赖检测刷新状态。
        """
        if self._dep_downloading:
            return
        self._dep_downloading = True
        self.dep_status.setText(f"正在下载 {name}…")
        self.dep_status.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")

        def report(text):
            post_to_main(lambda: self.dep_status.setText(f"{name}：{text}"))

        def job():
            work(report)
            return True

        def done(result, err):
            self._dep_downloading = False
            if err or not result:
                self.dep_status.setText(
                    f"{name} 下载失败：{str(err or '未知错误')[:300]}")
                self.dep_status.setStyleSheet(
                    "color: palette(bright-text); font-size: 11px;")
                self.app.toast(f"{name} 下载失败", "error")
                return
            self.dep_status.setText(f"{name} 已就绪")
            self.dep_status.setStyleSheet(
                "color: palette(link-visited); font-size: 11px;")
            self.app.toast(f"{name} 已就绪", "success")
            self._refresh_dependencies(force=True)

        run_bg(job, done)

    def _download_pw_shell(self):
        """采集引擎（Playwright headless shell，约 91MB，下载到用户目录）。"""
        from toolbox.browser import download_headless_shell

        def work(report):
            messages = []
            def status(line):
                messages.append(str(line))
                report(str(line)[:60])
            ok = download_headless_shell(log=status)
            if not ok:
                from toolbox.component_trust import ComponentTrustError
                raise ComponentTrustError(messages[-1] if messages else "采集内核下载未通过完整性验收")

        self._start_dep_download("采集引擎", work)

    def _download_asr_program(self):
        """本地转写程序（whisper-faster.exe，约 84MB）。"""
        from toolbox.asr_engine import download_program

        def work(report):
            download_program(progress=lambda p, m: report(f"{m}（{p}%）"))

        self._start_dep_download("本地转写程序", work)

    def _download_asr_model(self, model_key):
        """本地转写模型（ModelScope 拉取，按所选模型大小从 72MB 到 2.9GB）。"""
        if not model_key:
            return
        from toolbox.asr_engine import LOCAL_MODELS, download_model

        label = next((lb for k, lb, _s in LOCAL_MODELS if k == model_key), model_key)

        def work(report):
            download_model(model_key, progress=lambda p, m: report(f"{m}（{p}%）"))

        self._start_dep_download(f"转写模型 {label.split('（')[0]}", work)

    def _download_clip_model(self):
        """推荐图识别模型：可信清单未验收时由底层明确阻断。"""
        from toolbox import image_embedding

        def work(report):
            def on_progress(done_bytes, total_bytes):
                total = total_bytes or 1
                report(f"{done_bytes / 1024 ** 2:.1f} / {total / 1024 ** 2:.1f} MB")

            image_embedding.download_default_model(progress=on_progress)

        self._start_dep_download("图识别模型", work)

    def _download_proxy_core(self):
        """下载固定可信代理内核，仅复用通过整包校验的缓存。"""
        from toolbox.proxy import install as proxy_install

        def work(report):
            state = {"at": time.monotonic(), "done": 0, "speed": 0.0}

            def on_progress(done_bytes, total_bytes):
                now = time.monotonic()
                span = now - state["at"]
                if span >= 0.5:
                    instant = (done_bytes - state["done"]) / span / 1024 ** 2
                    if instant > 0:
                        state["speed"] = instant
                    state["at"], state["done"] = now, done_bytes
                text = f"{done_bytes / 1024 ** 2:.1f}"
                if total_bytes:
                    text += f" / {total_bytes / 1024 ** 2:.1f} MB"
                    text += f"（{done_bytes * 100 // total_bytes}%）"
                else:
                    text += " MB"
                if state["speed"]:
                    text += f" · {state['speed']:.1f} MB/s"
                report(text)

            proxy_install.download_core(progress=on_progress, status=report)

        self._start_dep_download("代理内核", work)

    def _import_proxy_core(self):
        """本地导入：用浏览器/下载器下好 mihomo zip，绕开 GitHub 慢速。"""
        from toolbox.proxy import install as proxy_install

        path, _ = QFileDialog.getOpenFileName(
            self, "选择 mihomo 内核压缩包", "", "压缩包 (*.zip)")
        if not path:
            return

        def work(report):
            report("正在解压…")
            proxy_install.install_from_zip(
                Path(path), progress=lambda done, total: None)

        self._start_dep_download("代理内核", work)

    def _ffmpeg_install_dir(self):
        """一键下载的落地目录：用户目录（Program Files 下没有写权限）。"""
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "FengMingToolbox" / "ffmpeg" / "9.1" / "bin"

    def _create_ffmpeg_progress(self, layout):
        self.ffmpeg_feedback = QWidget(self)
        controls = QHBoxLayout(self.ffmpeg_feedback)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        self.ffmpeg_progress = QProgressBar()
        self.ffmpeg_progress.setFixedHeight(16)
        self.ffmpeg_progress.setTextVisible(False)
        self.ffmpeg_progress.setRange(0, 100)
        self.ffmpeg_progress.setValue(0)
        controls.addWidget(self.ffmpeg_progress, 1)
        self.ffmpeg_cancel_btn = QPushButton("取消")
        self.ffmpeg_cancel_btn.clicked.connect(self._cancel_ffmpeg_install)
        controls.addWidget(self.ffmpeg_cancel_btn)
        self.ffmpeg_feedback.hide()
        layout.addWidget(self.ffmpeg_feedback)

    def _cancel_ffmpeg_install(self):
        if self._ffmpeg_installing and self._ffmpeg_cancel is not None:
            self._ffmpeg_cancel.set()
            self.ffmpeg_cancel_btn.setEnabled(False)
            self.ffmpeg_status.setText("正在取消 FFmpeg 下载或安装…")

    def _apply_ffmpeg_progress(self, cancel, done, total):
        if (not self._ffmpeg_installing or self._ffmpeg_cancel is not cancel
                or cancel.is_set()):
            return
        if type(done) is not int or type(total) is not int or total <= 0:
            self.ffmpeg_progress.setRange(0, 0)
            self.ffmpeg_status.setText("正在下载 FFmpeg…")
            return
        done = max(0, min(done, total))
        sizes = f"{format_size(done)} / {format_size(total)}"
        if done == total:
            self.ffmpeg_progress.setRange(0, 0)
            self.ffmpeg_status.setText(f"FFmpeg 下载已完成（{sizes}），正在校验与安装…")
        else:
            percent = done * 100 // total
            self.ffmpeg_progress.setRange(0, 100)
            self.ffmpeg_progress.setValue(percent)
            self.ffmpeg_status.setText(f"正在下载 FFmpeg：{percent}% · {sizes}")

    def _install_ffmpeg(self):
        """一键下载官方 FFmpeg 构建，解压 ffmpeg/ffprobe 后自动写回「FFmpeg 位置」。

        下载源是 ffmpeg.org 下载页指向的 Windows 官方构建站（gyan.dev）的
        固定 9.1 essentials 包；两个 exe 完整性通过后整组发布到新版本目录。
        """
        if self._ffmpeg_installing or self._dep_downloading:
            return
        target = self._ffmpeg_install_dir()
        self._ffmpeg_installing = True
        self._ffmpeg_status_generation += 1
        cancel = self._ffmpeg_cancel = threading.Event()
        self.ffmpeg_progress.setRange(0, 0)
        self.ffmpeg_progress.setValue(0)
        self.ffmpeg_cancel_btn.setEnabled(True)
        self.ffmpeg_entry.setEnabled(False)
        self.ffmpeg_browse_btn.setEnabled(False)
        self.ffmpeg_save_btn.setEnabled(False)
        self.ffmpeg_feedback.show()
        self._sync_dependency_busy()
        self.scroll.sync_content()
        self.ffmpeg_status.setText("正在准备 FFmpeg 下载并校验现有安装包…")
        self.ffmpeg_status.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")
        last_percent = [-1]

        def progress(done, total):
            percent = done * 100 // total if total else -1
            if percent != last_percent[0] or done == total:
                last_percent[0] = percent
                post_to_main(lambda: self._apply_ffmpeg_progress(cancel, done, total))

        def work():
            from toolbox.component_install import install_ffmpeg
            from toolbox.component_trust import ComponentCancelled, ComponentTrustError
            try:
                result = install_ffmpeg(target, progress=progress, cancel=cancel)
                return "success", result, ""
            except ComponentCancelled:
                return "cancelled", None, ""
            except ComponentTrustError as exc:
                return "failed", None, str(exc)

        def done(result, err):
            self._ffmpeg_installing = False
            self._ffmpeg_cancel = None
            self.ffmpeg_cancel_btn.setEnabled(False)
            self.ffmpeg_entry.setEnabled(True)
            self.ffmpeg_browse_btn.setEnabled(True)
            self.ffmpeg_save_btn.setEnabled(True)
            self.ffmpeg_progress.setRange(0, 100)
            self._sync_dependency_busy()
            if not err and result and result[0] == "cancelled":
                self.ffmpeg_status.setText("FFmpeg 下载或安装已取消，原有文件保持不变")
                return
            if err or not result or result[0] != "success":
                msg = result[2] if not err and result else "组件下载、校验或安装失败"
                self.ffmpeg_status.setText(
                    f"FFmpeg 下载或安装失败：{msg}；可点击「一键下载」重试")
                self.ffmpeg_status.setStyleSheet(
                    "color: palette(bright-text); font-size: 11px;")
                return
            self.ffmpeg_progress.setValue(100)
            self.ffmpeg_feedback.hide()
            self._apply_ffmpeg_dir(result[1])

        try:
            run_bg(work, done)
        except Exception:
            done(None, "组件下载任务未能启动")

    def _apply_ffmpeg_dir(self, target):
        """把一键下载的目录写进设置并刷新界面。"""
        set_ffmpeg_path(str(target))
        invalidate_ffmpeg_cache()
        self.ffmpeg_entry.setText(str(target))
        self._update_ffmpeg_status()
        self._refresh_dependencies(force=True)
        self.app.toast("FFmpeg 已就绪", "success")

    def _show_ffmpeg_tutorial(self):
        """内置安装教程：一键安装说明 + 手动安装步骤 + 官方下载页入口。"""
        box = QMessageBox(self)
        box.setWindowTitle("FFmpeg 安装教程")
        box.setIcon(QMessageBox.Information)
        box.setTextFormat(Qt.RichText)
        box.setText(
            "<b>一键自动安装</b><br>"
            "点依赖清单里的「一键下载」：下载官方 FFmpeg 9.1 essentials，"
            "校验 SHA-256 后安装到本地并写入「FFmpeg 位置」，约 110MB。<br><br>"
            "<b>已有工具</b><br>"
            "可直接选择本机 FFmpeg 目录或 ffmpeg.exe；留空则检测系统 PATH。<br><br>"
            "<b>说明</b><br>"
            "· ffprobe 随 ffmpeg 包自带<br>"
            "· 自定义路径优先于受管下载<br>"
            "· 下载与安装显示进度，可点「取消」停止")
        open_btn = box.addButton("打开官方下载页", QMessageBox.ActionRole)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()
        if box.clickedButton() is open_btn:
            self._open_browser_for_dep("FFmpeg", FFMPEG_DOWNLOAD_PAGE)

    def _pip_install(self, key, name, cmd):
        """Install into the running interpreter with persistent, cancellable feedback."""
        from toolbox import dependency_installer
        if getattr(sys, "frozen", False):
            self.app.toast("未内置，请重装软件", "warning")
            return
        if self._dep_downloading or self._ffmpeg_installing:
            self.app.toast("已有组件操作在进行中，请结束后重试", "warning")
            return
        self._pip_key = key
        self._pip_retry = (key, name, cmd)
        cancel = threading.Event()
        self._pip_cancel = cancel
        self._dep_downloading = True
        self.dep_install_status.setText(name + "：正在连接安装源…")
        self.dep_install_status.setProperty("role", "caption")
        self.dep_install_progress.setRange(0, 0)
        self.dep_install_cancel.show()
        self.dep_install_cancel.setEnabled(True)
        self.dep_install_retry.hide()
        if self._dep_cache is not None:
            self._fill_dep_rows(self._dep_cache)
        self._sync_dependency_busy()
        self.scroll.sync_content()

        def progress(percent, message):
            post_to_main(self._set_pip_progress, percent, name + "：" + message)

        def done(result, err):
            self._pip_cancel = None
            self._dep_downloading = False
            self.dep_install_progress.setRange(0, 100)
            self.dep_install_cancel.hide()
            if err or not result:
                cancelled = cancel.is_set() or isinstance(
                    err, dependency_installer.DependencyInstallCancelled)
                message = (name + " 安装已取消，可点击重试。" if cancelled else
                           name + " 安装失败：" + str(err or "未返回安装结果")[:240]
                           + "；请检查网络与安装环境后重试。")
                self.dep_install_status.setText(message)
                self.dep_install_progress.setValue(0)
                self.dep_install_retry.show()
            else:
                self.dep_install_progress.setValue(100)
                self.dep_install_status.setText(
                    name + " 已安装并通过验证，已用于当前程序环境。")
                self.dep_install_retry.hide()
            self._sync_dependency_busy()
            self._refresh_dependencies(force=True)

        run_bg(lambda: dependency_installer.install_dependency(
            key, progress=progress, cancel=cancel), done, owner=self)

    def _set_pip_progress(self, percent, message):
        if self._pip_cancel is None:
            return
        if percent is None:
            self.dep_install_progress.setRange(0, 0)
        else:
            self.dep_install_progress.setRange(0, 100)
            self.dep_install_progress.setValue(max(0, min(100, int(percent))))
        self.dep_install_status.setText(message)

    def _cancel_pip_install(self):
        if self._pip_cancel is not None:
            self._pip_cancel.set()
            self.dep_install_cancel.setEnabled(False)
            self.dep_install_status.setText("正在取消安装，已完成的安装步骤保留…")

    def _retry_pip_install(self):
        if self._pip_retry is not None:
            self._pip_install(*self._pip_retry)

    def _open_browser_for_dep(self, name, url):
        """打开依赖的官方下载页（FFmpeg 教程里的「手动安装」入口）。"""
        try:
            import webbrowser
            webbrowser.open(url)
            self.app.toast(f"已打开 {name} 官方下载页", "info")
        except Exception as e:
            self.app.toast(f"无法打开浏览器: {e}", "error")

"""账号与登录对话框（PySide6 版）。

- 第一页「登录状态」：平台、账号选择与登录操作，输入/清除在「更多」菜单。
- 第二页「账号配置」：三个功能（信息获取 / 网媒追踪 / 音乐追踪）共用的账号与分组管理，
  勾选账号可用于哪些功能（原各页「设置」页已迁移到这里）。

二维码轮询在后台线程执行，所有 UI 更新通过 post_to_main 调度回主线程。
"""

import io
import os
import re
import sqlite3
import threading
import time
from contextlib import ExitStack
from html import escape

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QTabWidget, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

import auth
from gui_qt import theme
from gui_qt.auto_hide_label import AutoHideLabel
from gui_qt.cookie_platforms import COOKIE_PLATFORMS
from gui_qt.common import post_to_main, run_bg
from gui_qt.navigation import line_icon
from gui_qt.row_widgets import ElidedLabel
from toolbox import icloud_login, kuaishou_login, quick_login


_QR_LOGIN_TEXT = "扫码登陆"


# 浏览器登录入口配置：(url, 标题, 登录特征 Cookie, 登录操作提示)
# 登录特征 = 登录后才出现、能一眼认出来的 Cookie 名；判不准的平台另见
# REMOTE_VERIFY_PLATFORMS（再问一次站内接口，tracker.whoami.verify）
BROWSER_LOGIN_CONFIGS = {
    # 微博：直达 passport SSO 登录页（扫码 / 手机验证码 / 账号密码都能用），
    # url 参数登录后跳回 m.weibo.cn（采集侧用的是 m 站接口与 SUB 票）
    "weibo": ("https://passport.weibo.com/sso/signin?entry=wapsso&source=wapsso"
              "&url=https%3A%2F%2Fm.weibo.cn%2F", "微博登录（软件内）", ("SUB",),
              "扫码 / 手机验证码 / 账号密码登录（已登录时打开微博首页）"),
    "douyin": ("https://www.douyin.com/", "抖音登录（软件内）",
               ("sessionid", "sessionid_ss"), ""),
    # AcFun：登录后种 acPasstoken（长期票）；acPlatform 游客也有，不能当判据，
    # 最终以站内 personalInfo 接口为准（见 REMOTE_VERIFY_PLATFORMS）
    "acfun": ("https://www.acfun.cn/", "AcFun登录（软件内）",
              ("acPasstoken",), "点击右上角「登录」→ 扫码 / 账号密码登录（回到首页算成功）"),
    "bilibili": ("https://www.bilibili.com/", "B站登录（软件内）", ("SESSDATA",), ""),
    "qq": ("https://y.qq.com/", "QQ音乐登录（软件内）",
           ("uin", "qm_keyst"), "点击右上角「登录」→ 扫码或账号登录"),
    # 酷狗网页端把整个登录态塞在 KuGoo Cookie 里（KugooID=..&NickName=..&Pic=..），
    # 没有独立的 KugooID Cookie（旧版写成 KugouID 单 o，更找不到）
    "kugou": ("https://www.kugou.com/", "酷狗登录（软件内）",
              ("KuGoo", "KugooID", "userid"), "点击右上角「登录」→ 扫码或账号登录"),
    "kuwo": ("https://www.kuwo.cn/", "酷我登录（软件内）",
             ("userid",), "点击顶部「登录」→ 手机号验证码登录"),
    # 5sing 登录后种 5sing_auth / 5sing_ssid（游客没有），但没有它们也不代表没登录，
    # 最终以站内 user/checkstatus 接口为准（见 REMOTE_VERIFY_PLATFORMS）
    "5sing": ("http://5sing.kugou.com/login", "5sing登录（软件内）",
              ("5sing_auth", "5sing_ssid"), "账号密码登录（支持酷狗账号）"),
    "xiaohongshu": ("https://www.xiaohongshu.com/", "小红书登录（软件内）",
                    ("web_session",), "点击「登录」→ 扫码或短信验证"),
    "kuaishou": (kuaishou_login.LOGIN_URL, "快手登录", kuaishou_login.TICKETS,
                 "请在快手网页扫码或输入短信验证码并点「验证」，确认登录后再点「已获取」。"),
    "taobao": ("https://www.taobao.com/", "淘宝登录（软件内）",
               ("cookie2", "unb", "sg"),
               "点击顶部「登录」→ 扫码或手机号登录（商品列表采集用）"),
    "xianyu": ("https://www.goofish.com/", "闲鱼登录",
               ("cookie2", "unb"), "在闲鱼官网完成登录，仅用于商品搜索与详情读取"),
    # 腾讯文档：浏览器登录后除 Cookie 外还要存 localStorage（文档页的登录信息也存这里），
    # 所以登录完成时额外落一份 Playwright storage_state（见 _do_save 的 tcdoc 分支）
    "tcdoc": ("https://docs.qq.com/desktop", "腾讯文档登录（软件内）",
              ("uid", "uid_key", "DOC_SID"),
              "扫码 / 微信 / QQ 登录（登录后回文档列表即算成功）"),
    # QQ群：登录后 qinfo 群资料接口按群号读群名/人数；skey/p_skey 用于 bkn
    "qqgroup": ("https://qun.qq.com/", "QQ群登录（软件内）",
                ("uin", "skey", "p_skey"),
                "QQ扫码 / 账号密码登录（进入群管理页即算成功）"),
    # 夸克网盘：登录态在 __puus / __pus（约 3 小时一轮，页面活动会自动续期），
    # 备份任务用同一份 Cookie 直连 drive-pc.quark.cn
    "quark": ("https://pan.quark.cn/", "夸克网盘登录（软件内）",
              ("__puus", "__pus"),
              "打开夸克 App 扫码登录，或手机号 + 验证码登录（进到网盘文件页即算成功）"),
    # 移动云盘：网页登录会把会话写进 Cookie（token / skey / auth_token），
    # 带上它们就能调 /orchestration/... 的云盘接口
    "yun139": ("https://yun.139.com/", "移动云盘登录（软件内）",
               ("token", "skey"),
               "手机号 + 验证码 / 密码登录（进到「我的云盘」文件列表即算成功）"),
    # 百度网盘：登录票是 BDUSS / STOKEN，进到文件列表页即算成功
    "baidu": ("https://pan.baidu.com/disk/main", "百度网盘登录（软件内）",
              ("BDUSS", "STOKEN"),
              "扫码 / 账号密码登录（登录后进到网盘文件列表即算成功）"),
    # 115 网盘：登录后种 UID / CID / SEID 三件套，网页接口（webapi.115.com）
    # 与下载直链都靠它；登录窗停在文件列表页即可
    "115": ("https://115.com/?ct=file&ac=file&mode=wangpan", "115网盘登录（软件内）",
            ("UID", "SEID"),
            "扫码 / 账号密码登录（进到「我的文件」列表即算成功）"),
}

# 需要普通浏览器进程登录的平台：登录页会触发腾讯防水墙（TCaptcha）等
# 自动化检测，Playwright 启动的浏览器会被隐藏滑块交互条，用户无法完成
# 验证。这些平台改用系统 Edge/Chrome 普通进程（无 webdriver/CDP 注入），
# 只在 127.0.0.1 随机调试端口读取 Cookie；其余平台保持 Playwright 路径。
PLAIN_BROWSER_LOGIN_PLATFORMS = {"5sing"}

# 需要保留 Cookie 域名作用域与 localStorage 的平台：扁平 Cookie 串会丢失
# .weibo.com / .weibo.cn 这类域名区分，重新打开登录窗回种后页面仍显示未登录。
# 这些平台登录窗打开时用 Playwright storage_state 恢复，保存时同步写加密快照。
STORAGE_STATE_PLATFORMS = {
    "kuaishou": ("kuaishou.com",),
    "weibo": ("weibo.com", "weibo.cn"),
    # 5sing 走普通系统浏览器（无 Playwright），同样用加密 storage_state 保存/回种完整 Cookie
    "5sing": ("kugou.com",),
}

def _cookie_domain_priority(platform: str, cookie) -> int:
    """同名 Cookie 跨域冲突时，采集侧实际访问的域排后成为主值。"""
    dom = str((cookie or {}).get("domain") or "").lower().lstrip(".")
    if platform == "weibo":
        return 1 if dom.endswith("weibo.cn") else 0
    if platform == "kuaishou":
        return 1 if dom.endswith("kuaishou.com") else 0
    return 0


def _save_nick(plat: str, userid, name: str) -> None:
    """把登录时抓到的昵称写进缓存（whoami 取不到昵称时用它展示）。"""
    try:
        from tracker import nick_cache
        nick_cache.save(plat, userid, name)
    except Exception:
        pass


# Cookie 名判不准、需要额外问站内接口确认登录态的平台
# （5sing 的会话 Cookie 游客也有，只有 user/checkstatus 说得准）
# 快手短信验证期间不额外请求资料。保存后由账号管理器统一检查。
REMOTE_VERIFY_PLATFORMS = {"5sing", "acfun", "douyin"}


def _kugou_lite_state() -> tuple[bool, str]:
    """酷狗概念版登录态 + 展示名。返回 (已登录, 名字文本)。

    名字来源优先级：会话文件里的 nickname（扫码登录时存）→ 同 userid 的酷狗
    主账号昵称 → 「用户ID xxx」。概念版没有可用的用户信息接口，只能这样取。
    """
    try:
        from music.scrapers.kugou_lite import load_session
        d = load_session()
        if not d.get("token"):
            return False, ""
        uid = str(d.get("userid") or "")
        name = str(d.get("nickname") or "").strip()
        if not name and uid:
            from tracker import whoami
            name = whoami.kugou_nick_for(uid)
        return True, name or (f"用户ID {uid}" if uid else "")
    except Exception:
        return False, ""


def _kugou_lite_age() -> str:
    """酷狗概念版会话文件保存时长描述（按文件修改时间）。"""
    try:
        from music.scrapers.kugou_lite import session_file
        f = session_file()
        if not f.exists():
            return ""
        delta = time.time() - f.stat().st_mtime
        if delta >= 86400:
            return f"{int(delta // 86400)}天前"
        if delta >= 3600:
            return f"{int(delta // 3600)}小时前"
        if delta >= 60:
            return f"{int(delta // 60)}分钟前"
        return "刚刚"
    except Exception:
        return ""


def _legacy_profile_dir(plat: str) -> str:
    """旧持久 profile 的目录（AppData\\<应用>\\QtWebEngine\\login_<plat>）。"""
    from PySide6.QtCore import QStandardPaths
    base = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)
    return os.path.join(base, "QtWebEngine", f"login_{plat}")


def _legacy_profile_cookies(plat: str) -> dict:
    """读旧持久 profile 的 Chromium Cookies 库（Windows 上 QtWebEngine 明文存值）。

    只在 profile 未被本应用创建时调用（库不被 Chromium 锁住才能读到）。
    """
    out: dict = {}
    try:
        db = os.path.join(_legacy_profile_dir(plat), "Cookies")
        if not os.path.exists(db):
            return out
        uri = "file:" + db.replace("?", "%3F").replace("#", "%23") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            rows = con.execute(
                "select name, value from cookies where value != '' "
                "order by last_update_utc desc").fetchall()
        finally:
            con.close()
    except Exception:
        return out
    for name, value in rows:
        if name and name not in out:  # 同名多域取最近更新的
            out[name] = value
    return out


def _import_legacy_profile(plat: str, auth_keys: tuple) -> bool:
    """一次性迁移旧持久 profile 里留下的登录 Cookie 到应用存储。

    修复前（持久 profile 时代）用户在登录窗完成了登录但没能捕获保存，
    登录态只留在 Chromium 的 Cookies 库里 —— 这里把它救回 cookies.json，
    成功后删掉旧库防止重复迁移。库被占用（旧版应用还在运行）时静默跳过，
    下次再试。
    """
    try:
        if auth.load_cookies().get(plat, ""):
            return False  # 应用已有存储，无需迁移
        cks = _legacy_profile_cookies(plat)
        if not any(k in cks for k in auth_keys):
            return False  # 旧库里没有登录特征（游客态），不迁
        cookie_str = "; ".join(f"{k}={v}" for k, v in cks.items())
        auth.set_cookie(plat, cookie_str)
        for f in ("Cookies", "Cookies-journal"):
            try:
                os.remove(os.path.join(_legacy_profile_dir(plat), f))
            except OSError:
                pass
        return True
    except Exception:
        return False


class _PageScroll(QScrollArea):
    """整页滚动区：宽度跟随视口，高度按内容自适应，最小尺寸不随内容变大。

    不用 setWidgetResizable(True) 是因为页面里有换行 QLabel，布局的
    heightForWidth 会把内容高度锁死，滚动区就再也压不下去（弹窗最小高度
    随之被顶大，超过最大高度后 Qt 会忽略最大尺寸，拖动窗口就会失控放大）。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._sync_queued = False
        self.setWidgetResizable(False)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    def setWidget(self, widget):
        super().setWidget(widget)
        if widget is not None:
            widget.installEventFilter(self)
        self.sync_content()

    def eventFilter(self, watched, event):
        # 页签切换、列表重载、状态文字变化都会触发内容布局请求；
        # 重新按当前实际内容计算高度，避免沿用旧内容留下的空白滚动区。
        if watched is self.widget() and event.type() == QEvent.LayoutRequest:
            self._queue_sync()
        return super().eventFilter(watched, event)

    def _queue_sync(self):
        if self._sync_queued:
            return
        self._sync_queued = True
        QTimer.singleShot(0, self, self._run_queued_sync)

    def _run_queued_sync(self):
        self._sync_queued = False
        self.sync_content()

    def sync_content(self):
        widget = self.widget()
        if widget is None:
            return
        width = max(1, self.viewport().width())
        hfw = widget.heightForWidth(width)
        height = hfw if hfw > 0 else widget.sizeHint().height()
        height = max(height, self.viewport().height())
        if widget.width() != width or widget.height() != height:
            widget.resize(width, height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_content()

    def sizeHint(self):
        return QSize(640, 420)

    def minimumSizeHint(self):
        return QSize(320, 200)


class CookieManagerDialog(QDialog):
    accounts_changed = Signal(str)

    def __init__(self, parent, on_changed=None, initial_tab=0):
        super().__init__(parent)
        self.setWindowTitle("账号与登录")
        self.setMinimumSize(420, 320)
        self._want_size = (820, 640)
        self.on_changed = on_changed
        self._account_center = None
        self._login_loaded = False
        self._display_closed = False
        self.finished.connect(self._display_finished)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # ---- 第一页：各平台登录状态 ----
        cookie_tab = QWidget()
        cookie_tab.setStyleSheet("""
            QScrollArea#loginStatusList {
                background: palette(window); border: 1px solid palette(shadow); border-radius: 10px;
            }
            QFrame#loginPlatformRow {
                background: palette(base); border: 1px solid palette(shadow); border-radius: 10px;
            }
            QLabel#loginPlatformName { font-size: 14px; font-weight: bold; }
            QLabel#loginPlatformStatus, QLabel#loginAccountCaption { font-size: 12px; }
            QLabel#loginAccountCaption { color: palette(placeholder-text); }
            QComboBox#loginAccountSelector { padding: 3px 8px; }
            QPushButton#loginAction { padding: 3px 8px; }
        """)
        cookie_layout = QVBoxLayout(cookie_tab)
        cookie_layout.setContentsMargins(0, 0, 0, 0)
        cookie_layout.setSpacing(8)
        scroll = QScrollArea()
        scroll.setObjectName("loginStatusList")
        scroll.setWidgetResizable(True)
        self.container = QWidget()
        self.container_layout = QVBoxLayout(self.container)
        self.container_layout.setContentsMargins(10, 10, 10, 10)
        self.container_layout.setSpacing(8)
        self.container_layout.setAlignment(Qt.AlignTop)
        scroll.setWidget(self.container)
        cookie_layout.addWidget(scroll, 1)

        # 登录用户名探测：缓存 {plat: {"ok":..,"username":..} | "probing"}
        self._whoami_cache: dict = {}
        self._whoami_probing: set = set()
        self._whoami_probe_tokens = {}

        self._icloud_stop = None
        if os.name == "nt":
            cookie_layout.addWidget(self._icloud_bar())

        # 底部：浏览器环境状态（安装统一在「全局设置 → 检测依赖」，此处只显示与刷新）
        environment_bar = QFrame()
        environment_bar.setObjectName("loginEnvironmentBar")
        environment_bar.setProperty("variant", "toolbar")
        self._login_direction = QBoxLayout.LeftToRight
        self._environment_layout = QBoxLayout(self._login_direction, environment_bar)
        self._environment_layout.setSpacing(6)
        self._environment_layout.setContentsMargins(8, 6, 8, 6)
        self.pw_status = ElidedLabel()
        self._environment_layout.addWidget(self.pw_status, 1)
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        bottom.addStretch()
        self._environment_layout.addLayout(bottom)
        self.openapi_btn = self._btn("腾讯文档 OpenAPI", self._open_openapi_credentials)
        bottom.addWidget(self.openapi_btn)
        self.github_btn = self._btn("GitHub 账户", self._open_github_account)
        bottom.addWidget(self.github_btn)
        self.pw_btn = self._btn("刷新环境", self._refresh_pw_status)
        bottom.addWidget(self.pw_btn)
        cookie_layout.addWidget(environment_bar)

        self.tabs.addTab(cookie_tab, "登录状态")

        # ---- 第二页：账号配置（原三个功能页的「设置」页） ----
        # 本页内容较高，外面套一层滚动区：弹窗的最小尺寸才不会被内容高度顶大。
        # 否则「最小尺寸 > 最大尺寸」时 Qt 会忽略最大尺寸，拖动放大就会失控。
        self._account_scroll = _PageScroll()
        self.tabs.addTab(self._account_scroll, "账号配置")

        if 0 <= initial_tab < self.tabs.count():
            self.tabs.setCurrentIndex(initial_tab)
        self.tabs.currentChanged.connect(self._ensure_tab)
        self._ensure_tab(self.tabs.currentIndex())
        self._fit_to_screen(*self._want_size)

    @property
    def account_center(self):
        """兼容既有访问方，只在首次进入账号配置时读取并构造账号列表。"""
        if self._account_center is None:
            from gui_qt.account_center import AccountCenterWidget
            center = AccountCenterWidget(app=self.parent(), parent=self)
            self._account_center = center
            center.changed.connect(self.accounts_changed.emit)
            self._account_scroll.setWidget(center)
            center.changed.connect(self._account_scroll.sync_content)
        return self._account_center

    def _ensure_tab(self, index):
        if self._display_closed or not isValid(self):
            return
        if index == 1:
            self.account_center
        elif index == 0 and not self._login_loaded:
            if os.name == "nt":
                try:
                    self.icloud_check.setChecked(icloud_login.enabled())
                except icloud_login.ICloudLoginError as exc:
                    self.icloud_check.setEnabled(False)
                    self.icloud_setup.setEnabled(False)
                    self._icloud_hint(str(exc))
            self._refresh_pw_status()
            self._reload()

    def _display_finished(self, *_args):
        self._display_closed = True
        if self._icloud_stop is not None:
            self._icloud_stop.set()

    def closeEvent(self, event):
        self._display_finished()
        super().closeEvent(event)

    def _fit_to_screen(self, want_w: int, want_h: int):
        """按屏幕可用区域定尺寸：既能小于屏幕，也绝不超过屏幕。

        Qt 里 maximumSize 小于最小尺寸时会被忽略（窗口反被最小尺寸顶大，
        拖动时表现为「越拉越炸」），所以先量可用区域，再取两者的合理值。
        """
        screen = None
        if self.parent() is not None:
            screen = self.parent().screen()
        screen = screen or QApplication.primaryScreen()
        if screen is None:
            self.resize(want_w, want_h)
            return
        avail = screen.availableGeometry()
        max_w = max(420, avail.width() - 30)
        max_h = max(320, avail.height() - 40)
        self.setMaximumSize(max_w, max_h)
        width = max(420, min(want_w, max_w))
        height = max(320, min(want_h, max_h))
        self.resize(width, height)
        anchor = None
        if self.parentWidget() is not None:
            anchor = self.parentWidget().window().frameGeometry().center()
        else:
            anchor = avail.center()
        self.move(anchor.x() - width // 2, anchor.y() - height // 2)
        self._keep_on_screen()

    def _keep_on_screen(self):
        """把窗口夹在屏幕可用区域内（拖动放大时同样生效）。"""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        width = min(self.width(), max(360, avail.width() - 8))
        height = min(self.height(), max(300, avail.height() - 8))
        x = min(max(self.x(), avail.left()), max(avail.left(), avail.right() - width + 1))
        y = min(max(self.y(), avail.top()), max(avail.top(), avail.bottom() - height + 1))
        if (width, height) != (self.width(), self.height()):
            self.resize(width, height)
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_login_rows()
        if getattr(self, "_clamping", False):
            return
        self._clamping = True
        try:
            self._keep_on_screen()
        finally:
            self._clamping = False

    def _layout_login_rows(self):
        # 窄窗仅将账号与登录操作分行；缩放时不重建控件或重读账号。
        direction = QBoxLayout.TopToBottom if self.width() < 736 else QBoxLayout.LeftToRight
        if self._login_direction == direction:
            return
        self._login_direction = direction
        self._environment_layout.setDirection(direction)
        for i in range(self.container_layout.count()):
            row = self.container_layout.itemAt(i).widget()
            controls = row.findChild(QBoxLayout, "loginControlsLayout")
            if controls is not None:
                controls.setDirection(direction)

    def _open_openapi_credentials(self):
        _TcdocOpenApiDialog(self).exec()

    def _open_github_account(self):
        _GitHubTokenDialog(self).exec()

    def _icloud_bar(self):
        bar = QFrame()
        bar.setObjectName("loginICloudBar")
        bar.setProperty("variant", "toolbar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(8, 6, 8, 6)
        row.setSpacing(8)
        self.icloud_check = QCheckBox("使用 iCloud 密码", bar)
        self.icloud_check._toast_bound = True
        self.icloud_check.setToolTip("仅用于内置 Edge 登录。5sing 仍用普通浏览器。")
        self.icloud_check.clicked.connect(self._set_icloud)
        row.addWidget(self.icloud_check)
        self.icloud_status = ElidedLabel(parent=bar)
        self.icloud_status.setProperty("role", "caption")
        row.addWidget(self.icloud_status, 1)
        self.icloud_busy = QProgressBar(bar)
        self.icloud_busy.setRange(0, 0)
        self.icloud_busy.setFixedWidth(56)
        self.icloud_busy.hide()
        row.addWidget(self.icloud_busy)
        self.icloud_setup = self._btn("配置扩展", self._configure_icloud)
        self.icloud_setup.setAutoDefault(False)
        self.icloud_setup.setToolTip("仅添加 Apple 的 iCloud 密码扩展，请勿在配置窗口登录其他网站。")
        row.addWidget(self.icloud_setup)
        self._icloud_hint()
        return bar

    def _icloud_hint(self, text=""):
        text = text or "专用 Edge 使用普通模式，会保留网站数据，与日常 Edge 分开。"
        self.icloud_status.setText(text)
        self.icloud_status.setToolTip(text)

    def _set_icloud(self, checked):
        from gui_qt.toast import show_toast
        try:
            icloud_login.set_enabled(checked)
        except icloud_login.ICloudLoginError as exc:
            self.icloud_check.setChecked(not checked)
            show_toast(self, str(exc), "error")
            return
        self._icloud_hint()
        show_toast(self, "下次登录将使用专用 Edge" if checked else "已恢复临时浏览器")

    def _configure_icloud(self):
        if self._icloud_stop is not None:
            self._icloud_stop.set()
            self.icloud_setup.setEnabled(False)
            self._icloud_hint("正在关闭专用配置窗口…")
            return
        if any(d.isVisible() and d.objectName() == "platformBrowserLogin"
               for d in self.findChildren(QDialog)):
            self._icloud_hint("请先关闭浏览器登录窗口，再配置扩展。")
            return
        stop = self._icloud_stop = threading.Event()
        was_enabled = self.icloud_check.isEnabled()
        self.icloud_check.setEnabled(False)
        self.icloud_setup.setText("结束配置")
        self.icloud_busy.show()
        self._icloud_hint("请在专用 Edge 中添加并启用 Apple 官方的「iCloud 密码」，再关闭窗口。")

        def configure():
            try:
                icloud_login.configure(stop)
            except icloud_login.ICloudLoginError as exc:
                return str(exc)
            return ""

        def finished(message, error):
            if not isValid(self) or self._display_closed:
                return
            self._icloud_stop = None
            self.icloud_busy.hide()
            self.icloud_setup.setText("配置扩展")
            self.icloud_setup.setEnabled(True)
            self.icloud_check.setEnabled(was_enabled)
            self._icloud_hint()
            if message or error:
                from gui_qt.toast import show_toast
                show_toast(self, message or "无法配置扩展，请检查 Edge 后重试", "error")

        run_bg(configure, finished, owner=self)

    def _refresh_pw_status(self):
        """浏览器环境状态：Playwright 库 + 系统 Edge/Chrome + 本地采集引擎（只读检测）。"""
        try:
            import playwright  # noqa: F401
        except ImportError:
            self._set_pw_status(
                "浏览器组件：Playwright 未安装（采集需要，请在「全局设置 → 检测依赖」安装）",
                "danger")
            return
        try:
            from toolbox.browser import detect
            env = detect()
        except Exception:
            env = {"edge": None, "chrome": None, "shell": False}
        edge, chrome, shell = env["edge"], env["chrome"], env["shell"]
        if edge or chrome:
            which = f"Edge {edge}" if edge else f"Chrome {chrome}"
            self._set_pw_status(
                f"浏览器环境：系统 {which}（采集走系统浏览器，无需下载）", "success")
        elif shell:
            self._set_pw_status("浏览器环境：本地采集引擎已就绪", "success")
        else:
            self._set_pw_status(
                "浏览器环境：无系统 Edge/Chrome，请在「全局设置 → 检测依赖」下载采集引擎（约 91MB）",
                "warning")

    def _set_pw_status(self, text: str, color: str):
        self.pw_status.setText(text)
        self.pw_status.setStyleSheet(f"color: theme({color});")

    def _reload(self):
        if self._display_closed or not isValid(self):
            return
        self._login_loaded = True
        from toolbox import account_health
        states = account_health.states([plat for plat, *_ in COOKIE_PLATFORMS])
        records = account_health.records()
        while self.container_layout.count():
            item = self.container_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        cookies = auth.load_cookies()
        netease_has = bool((cookies.get("netease") or "").strip())
        row_states = {}
        for plat, name, can_qr, can_browser in COOKIE_PLATFORMS:
            lite_name = ""  # 概念版的展示名（会话文件/同账号酷狗昵称）
            if plat == "netease":
                has = netease_has
                age = auth.get_cookie_age("netease") if has else ""
            elif plat == "kugou_lite":
                has, lite_name = _kugou_lite_state()
                age = _kugou_lite_age() if has else ""
            else:
                has = bool(cookies.get(plat, "") and len(cookies.get(plat, "")) > 10)
                age = auth.get_cookie_age(plat)
            info = self._login_info(plat, has, states=states)
            row_states[plat] = (has, age, lite_name, info)
            w = QFrame()
            w.setObjectName("loginPlatformRow")
            w.setProperty("platform", plat)
            row = QVBoxLayout(w)
            row.setContentsMargins(12, 8, 12, 8)
            row.setSpacing(4)
            status = QHBoxLayout()
            status.setSpacing(8)
            row.addLayout(status)
            title = QLabel(name)
            title.setObjectName("loginPlatformName")
            title.setFixedWidth(152)
            title.setMinimumHeight(24)
            status.addWidget(title)
            label = ElidedLabel()
            label.setObjectName("loginPlatformStatus")
            self._set_status_label(label, plat, has, age, lite_name, info)
            status.addWidget(label, 1)
            if has:
                verify = self._btn("验证", lambda p=plat: self._verify(p))
                verify.setFixedWidth(52)
                verify.setFixedHeight(24)
                verify.setAccessibleName(f"{name}验证")
                status.addWidget(verify)
            controls = QBoxLayout(self._login_direction)
            controls.setObjectName("loginControlsLayout")
            controls.setSpacing(8)
            controls.addLayout(self._account_controls(plat, name), 1)
            controls.addLayout(self._login_actions(plat, name, can_qr, can_browser))
            row.addLayout(controls)
            self.container_layout.addWidget(w)

        # 自动检测只在两处发生：进入软件时（main_window 启动后台跑一遍全量）与
        # 单个平台刚登录时（保存/扫码后已用 forget_platform_login 作废该平台缓存）。
        # 因此这里只补测「没有记录」的平台，其余直接用已有结果——打开账号配置
        # 不再全量重测、也不再按时间过期重测，避免频繁请求平台接口。
        pending = []
        for plat, _n, _q, _b in COOKIE_PLATFORMS:
            if plat == "kugou_lite":
                continue  # 概念版登录态在会话文件，走 _kugou_lite_verify
            cookie = cookies.get(plat, "") or ""
            if len(cookie) > 10 and plat not in records:
                pending.append(plat)
        self._start_probes(pending, initial_rows=row_states)

    def _account_controls(self, plat, name):
        controls = QHBoxLayout()
        controls.setSpacing(6)
        caption = QLabel("账号")
        caption.setObjectName("loginAccountCaption")
        controls.addWidget(caption)
        if plat == "kugou_lite":
            controls.addWidget(QLabel("独立 App 会话"))
            controls.addStretch()
            return controls
        combo = QComboBox()
        combo.setObjectName("loginAccountSelector")
        combo.setAccessibleName(f"{name}登录账号")
        caption.setBuddy(combo)
        combo.setFocusPolicy(Qt.StrongFocus)
        combo.setFixedSize(176, 28)
        combo.setMinimumContentsLength(8)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        controls.addWidget(combo)
        add = self._btn("添加", lambda: self._add_login_account(plat, account))
        add.setAutoDefault(False)
        add.setFixedWidth(52)
        add.setAccessibleName(f"{name}添加登录账号")
        add.setToolTip("添加独立的空账号，保留现有登录记录")
        controls.addWidget(add)
        controls.addStretch()
        try:
            account = auth.cookie_account_ref(plat)
        except Exception:
            combo.addItem("账号列表读取失败")
            combo.setEnabled(False)
            add.setEnabled(False)
            return controls
        for account_id, label in account.accounts:
            combo.addItem(label, account_id)
            combo.setItemData(combo.count() - 1, f"<qt>{escape(label)}</qt>", Qt.ToolTipRole)
        combo.setCurrentIndex(combo.findData(account.selected))
        combo.setToolTip(f"<qt>{escape(combo.currentText())}</qt>")
        combo.activated.connect(lambda index: self._select_login_account(
            plat, combo.itemData(index), account))
        return controls

    def _account_selection_changed(self, plat):
        from toolbox import account_health
        self._whoami_cache.pop(plat, None)
        self._whoami_probing.discard(plat)
        self._whoami_probe_tokens.pop(plat, None)
        account_health.forget_platform_login(plat)
        self._reload()
        self._notify()

    def _login_account(self, plat):
        try:
            return auth.cookie_account_ref(plat)
        except auth.CookieStorageError:
            QMessageBox.warning(self, "无法读取账号", "登录账号列表无法安全读取，请检查本机存储后重试。")
            return None

    def _add_login_account(self, plat, account):
        label, accepted = QInputDialog.getText(
            self, "添加登录账号", "账号名称（添加后使用该行的登录操作）")
        if not accepted:
            return
        try:
            auth.add_cookie_account(plat, label, expected=account)
        except auth.CookieStorageError as exc:
            QMessageBox.warning(self, "添加失败", str(exc))
            return
        self._account_selection_changed(plat)

    def _select_login_account(self, plat, account_id, account):
        try:
            auth.select_cookie_account(plat, account_id, expected=account)
        except auth.CookieStorageError as exc:
            QMessageBox.warning(self, "切换失败", str(exc))
            self._reload()
            return
        if account_id == account.selected:
            return
        self._account_selection_changed(plat)

    def _login_actions(self, plat, name, can_qr, can_browser):
        """每列独立占位，平台缺少某个入口时其余按钮仍对齐。"""
        actions = QHBoxLayout()
        actions.setSpacing(0)
        actions.addStretch()

        def column(width, text, slot, gap=6):
            if gap:
                actions.addSpacing(gap)
            if slot is None:
                actions.addSpacing(width)
                return
            button = self._btn(text, slot)
            button.setFixedWidth(width)
            button.setAccessibleName(f"{name}{text}")
            actions.addWidget(button)
            return button

        if plat == "kugou":
            qr_action = self._kugou_app_qr
        elif plat == "kuwo":
            qr_action = self._kuwo_app_qr
        else:
            qr_action = (lambda: self._qr_login(plat)) if can_qr else None
        column(76, _QR_LOGIN_TEXT, qr_action, gap=0)
        if plat == "kugou_lite":
            column(52, "领VIP", self._kugou_lite_claim_vip)
        else:
            quick = can_browser and quick_login.supports(plat)
            fast = column(52, "快登", (lambda: self._browser_login(plat, quick=True)) if quick else None)
            if fast:
                fast.setAutoDefault(False)
                fast.setToolTip(f"直接打开{name}官网登录界面，不导入软件保存的登录记录")
        column(64, "浏览器", (lambda: self._browser_login(plat)) if can_browser else None)
        more = column(64, "更多", lambda: None, gap=12)
        more.setObjectName("loginAction")
        more.setProperty("menuButton", True)
        more.setAutoDefault(False)
        more.setToolTip("输入登录信息或清除当前账号的登录记录" if plat != "kugou_lite"
                        else "清除独立 App 会话的登录记录")
        menu = QMenu(more)
        if plat != "kugou_lite":
            menu.addAction("输入…", lambda: self._input(plat))
            menu.addSeparator()
        menu.addAction("清除…", lambda: self._confirm_clear(plat, name))
        more.setMenu(menu)
        return actions

    def _mark_relogged(self, plat):
        """刚登录成功的平台：作废它的登录态缓存，随后 _reload 只补测这一个平台。"""
        self._whoami_cache.pop(plat, None)
        from toolbox import account_health
        account_health.forget_platform_login(plat)

    @staticmethod
    def _short(s: str, limit: int = 20) -> str:
        """超长文本截断（如 QQ 音乐微信登录的 19 位 uin），避免撑破行布局。"""
        s = s or ""
        return s if len(s) <= limit else s[:limit - 3] + "..."

    def _status_text(self, plat, has, age, name="", *, info=None):
        """状态文字：登录态由 account_health 中间层给出（酷狗概念版走会话文件）。

        name：非 Cookie 平台的展示名（如酷狗概念版来自会话文件）。
        最后成功时间 = 中间层记录的 ok_at，登录态掉掉后仍能看到「上次正常」。
        """
        from toolbox import account_health
        info = self._login_info(plat, has) if info is None else info
        state = info["state"]
        shown = self._short(info.get("username") or name)
        ok_at = account_health.stamp(info.get("ok_at")) if info.get("ok_at") else ""
        if state == "probing":
            return "验证中…" + (f" · {shown}" if shown else "") + (f" · {age}" if age else "")
        if state == "ok":
            base = "已登录" + (f" · {shown}" if shown else "")
            when = account_health.human_age(info.get("ok_at")) or age
            return base + (f" · {when}" if when else "")
        if state == "warn":
            base = "无法验证 · " + account_health.warning_summary(info.get("detail"))
            base += f" · {shown}" if shown else ""
            return base + (f" · 上次正常 {ok_at}" if ok_at else "")
        if state == "bad":
            base = "登录态已失效" if has else "未登录"
            return base + (f" · 上次正常 {ok_at}" if ok_at else "")
        # unknown：还没检测完，先按有没有存过登录态显示
        base = "已保存 · 待验证" if has else "未登录"
        return base + (f" · {shown}" if shown else "") + (f" · {age}" if age else "")

    def _login_info(self, plat, has=False, *, states=None):
        """{state, username, detail, checked_at, ok_at}；酷狗概念版由会话文件判定。"""
        from toolbox import account_health
        if plat == "kugou_lite":
            cached = self._whoami_cache.get(plat)
            if cached == "probing" or plat in self._whoami_probing:
                return {"state": "probing", "username": "", "detail": "",
                        "checked_at": 0, "ok_at": 0}
            if cached is None:
                # 还没验证过：概念版只有会话文件，存在即先按已登录展示
                return {"state": "ok" if has else "bad", "username": "",
                        "detail": "", "checked_at": 0, "ok_at": 0}
            ok = cached.get("ok")
            state = "ok" if ok is True else ("bad" if ok is False else "warn")
            return {"state": state, "username": cached.get("username") or "",
                    "detail": "", "checked_at": 0, "ok_at": 0}
        info = dict(account_health.status(plat) if states is None else states[plat])
        if plat in self._whoami_probing:
            info["state"] = "probing"
        return info

    def _set_status_label(self, label, plat, has, age, lite_name, info):
        role = {"ok": "success", "warn": "warning", "bad": "danger"}.get(info["state"], "muted")
        label.setText(self._status_text(plat, has, age, lite_name, info=info))
        label.setStyleSheet(f"color: theme({role});")
        label.setToolTip(self._status_tooltip(plat, has, age, lite_name, info=info))

    def _status_tooltip(self, plat, has, age, name="", *, info=None):
        from toolbox import account_health
        info = self._login_info(plat, has) if info is None else info
        lines = [account_health.STATE_TEXT.get(info["state"], info["state"])]
        if info.get("username") or name:
            lines.append(f"登录账号：{info.get('username') or name}")
        if info["state"] == "warn":
            lines.append(account_health.warning_detail(info.get("detail")))
        elif info.get("detail"):
            lines.append(info["detail"])
        if info.get("checked_at"):
            lines.append(f"本次检测：{account_health.stamp(info['checked_at'])}"
                         f"（{account_health.human_age(info['checked_at'])}）")
        if info.get("ok_at"):
            lines.append(f"上次正常：{account_health.stamp(info['ok_at'])}"
                         f"（{account_health.human_age(info['ok_at'])}）")
        if age:
            lines.append(f"登录记录保存于 {age}")
        return "\n".join(lines)

    def _start_probes(self, plats, *, initial_rows=None):
        """批量检测：一次交给中间层并发校验，结果落盘供各处复用。"""
        from gui_qt.common import post_to_main

        if self._display_closed or not isValid(self):
            return
        plats = [p for p in plats if p and p not in self._whoami_probing]
        if not plats:
            return
        self._whoami_probing.update(plats)
        tickets = {plat: object() for plat in plats}
        self._whoami_probe_tokens.update(tickets)
        for plat in plats:
            self._render_status(plat, row_state=(initial_rows or {}).get(plat))

        def run():
            from toolbox import account_health
            try:
                account_health.refresh(accounts=[], only_platforms=plats, workers=4)
            except Exception:
                pass

            def done():
                if self._display_closed or not isValid(self):
                    return
                for plat in plats:
                    if self._whoami_probe_tokens.get(plat) is not tickets[plat]:
                        continue
                    self._whoami_probe_tokens.pop(plat, None)
                    self._whoami_probing.discard(plat)
                    self._render_status(plat)
            post_to_main(done)

        threading.Thread(target=run, daemon=True).start()

    def _start_probe(self, plat):
        self._start_probes([plat])

    def _render_status(self, plat, *, row_state=None):
        """只更新对应行的状态文字（避免整表重建闪烁）。"""
        if self._display_closed or not isValid(self):
            return
        for i in range(self.container_layout.count()):
            w = self.container_layout.itemAt(i).widget()
            if not w:
                continue
            if w.property("platform") != plat:
                continue
            status = w.findChild(QLabel, "loginPlatformStatus")
            if status:
                if row_state is not None:
                    has, age, lite_name, info = row_state
                    info = dict(info)
                    if plat in self._whoami_probing:
                        info["state"] = "probing"
                elif plat == "netease":
                    lite_name = ""
                    has = bool(auth.get_netease_cookie_stored().strip())
                    age = auth.get_cookie_age(plat) if has else ""
                elif plat == "kugou_lite":
                    has, lite_name = _kugou_lite_state()
                    age = _kugou_lite_age() if has else ""
                else:
                    lite_name = ""
                    has = bool((auth.load_cookies().get(plat, "") or "").strip())
                    age = auth.get_cookie_age(plat) if has else ""
                if row_state is None:
                    info = self._login_info(plat, has)
                self._set_status_label(status, plat, has, age, lite_name, info)
                return

    def _verify(self, plat):
        """手动验证：清缓存重新拉取登录用户名。"""
        self._whoami_cache.pop(plat, None)
        if plat == "kugou_lite":
            self._kugou_lite_verify()
            return
        self._start_probe(plat)

    def _kugou_lite_verify(self):
        """酷狗概念版验证登录：轻量搜索请求校验 token（会话文件，不走 whoami）。"""
        self._whoami_cache["kugou_lite"] = "probing"
        self._render_status("kugou_lite")

        def run():
            info = {"ok": None, "username": ""}
            msg = ""
            _has, lite_name = _kugou_lite_state()
            try:
                from music.scrapers.kugou_lite import KuGouLiteClient
                ok, msg = KuGouLiteClient().verify_session()
                info = {"ok": ok, "username": lite_name}
            except Exception as e:  # noqa: BLE001 - 网络异常按验证失败展示
                info = {"ok": False, "username": ""}
                msg = str(e)

            def done():
                self._whoami_cache["kugou_lite"] = info
                self._render_status("kugou_lite")
                if info.get("ok") is False:
                    QMessageBox.warning(self, "酷狗概念版验证", f"{msg}")
            post_to_main(done)

        threading.Thread(target=run, daemon=True).start()

    def _btn(self, text, slot):
        b = QPushButton(text)
        b.setObjectName("loginAction")
        # clicked 信号自带 checked 参数，会覆盖 lambda 的默认参数（曾导致所有按钮
        # 收到 plat=False 而静默无效）——这里显式丢弃信号参数再调 slot
        b.clicked.connect(lambda *args: slot())
        b.setFixedHeight(28)
        return b

    def _confirm_clear(self, plat, name):
        account = self._login_account(plat) if plat != "kugou_lite" else None
        if plat != "kugou_lite" and account is None:
            return
        selected_name = dict(account.accounts)[account.selected] if account else "独立 App 会话"
        box = QMessageBox(self)
        box.setWindowTitle("清除登录信息")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"清除「{name} · {selected_name}」的登录信息？")
        box.setInformativeText("只清除当前选中的账号，其他账号保留。下次使用此账号需要重新登录。")
        clear = box.addButton("清除", QMessageBox.DestructiveRole)
        clear.setAutoDefault(False)
        clear.setProperty("variant", "danger")
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        confirmed = box.clickedButton() is clear
        box.deleteLater()
        if confirmed and not self._display_closed:
            self._clear(plat, expected_account=account)

    def _input(self, plat):
        from auth import PLATFORM_NAMES
        name = PLATFORM_NAMES.get(plat, plat)
        account = self._login_account(plat)
        if account is None:
            return
        val, ok = QInputDialog.getText(self, "输入 Cookie", f"请输入 {name} 的 Cookie:")
        if not ok or not val.strip():
            return
        try:
            auth.set_cookie(plat, val.strip(), expected_account=account)
            if plat in STORAGE_STATE_PLATFORMS:
                try:
                    from toolbox.login_state_store import clear_state
                    clear_state(plat, expected_account=account)
                except Exception:
                    pass
            self._whoami_cache.pop(plat, None)
            from toolbox import account_health
            account_health.forget_platform_login(plat)
            self._reload()
            self._notify()
            QMessageBox.information(self, "成功", f"{name} Cookie 已保存")
        except Exception as e:
            QMessageBox.critical(self, "保存失败", f"{name} Cookie 写入失败：\n{e}")

    def _clear(self, plat, *, expected_account=None):
        from auth import PLATFORM_NAMES
        name = PLATFORM_NAMES.get(plat, plat)
        try:
            auth.clear_cookie(plat, expected_account=expected_account)
            from tracker import nick_cache
            nick_cache.drop(plat)  # 昵称缓存跟着登录态一起清
            if plat == "kugou_lite":
                # 概念版登录态在会话文件（非 Cookie 统一存储），需一并清除
                from music.scrapers.kugou_lite import clear_session
                clear_session()
            if plat == "tcdoc" and not (expected_account and expected_account.managed):
                # 腾讯文档还有一份 Playwright storage_state 快照，一起删掉
                # （否则清了 Cookie 但快照还在，采集侧仍认为已登录）
                from toolbox.tcdoc import session as tc_session
                tc_session.clear()
            elif plat in STORAGE_STATE_PLATFORMS:
                try:
                    from toolbox.login_state_store import clear_state
                    clear_state(plat, expected_account=expected_account)
                except Exception:
                    pass
            self._whoami_cache.pop(plat, None)
            from toolbox import account_health
            account_health.forget_platform_login(plat)  # 登录态清除后账号卡片重新判定
            self._reload()
            self._notify()
        except Exception as e:
            QMessageBox.critical(self, "清除失败", f"{name} 清除失败：\n{e}")

    def _browser_login(self, plat, *, quick=False):
        """内嵌登录：系统浏览器（Edge→Chrome）经 Playwright 有头启动，去边框后
        顶层贴合对话框页签区（视觉内嵌、键盘原生可用），轮询 context.cookies()
        获取本次登录信息。快登只打开固定官网，不恢复软件里的旧登录记录。

        对 PLAIN_BROWSER_LOGIN_PLATFORMS（5sing 等会触发腾讯防水墙的登录页）
        改用普通系统浏览器进程：Playwright 的自动化特征会让 TCaptcha 隐藏
        滑块交互条，普通进程不会；Cookie 仍通过本机 CDP 只读获取。"""
        if self._icloud_stop is not None:
            self._icloud_hint("请先结束扩展配置，再打开浏览器登录。")
            return
        if (type(plat) is not str or type(quick) is not bool
                or (quick and not quick_login.supports(plat))):
            QMessageBox.information(self, "快登", "该平台暂不支持快登，请使用列表中已有的登录方式。")
            return
        if quick:
            current_account = self._login_account(plat)
            if current_account is None:
                return
            platform_key = "quickPlatform"
            for opened in self.findChildren(QDialog, "platformBrowserLogin"):
                if (opened.isVisible() and opened.property(platform_key) == plat
                        and opened.property("loginAccountKey") == current_account.key):
                    if opened.isMinimized():
                        opened.showNormal()
                    opened.raise_()
                    opened.activateWindow()
                    return
        plain_browser = plat in PLAIN_BROWSER_LOGIN_PLATFORMS
        if plain_browser:
            try:
                from toolbox.login_browser import LoginBrowserError, PlainBrowserSession
            except ImportError:
                QMessageBox.warning(self, "不可用", "浏览器组件未安装，请改用「输入」手动粘贴 Cookie")
                return
        else:
            try:
                from toolbox.browser_process import sync_playwright
                from toolbox.browser import launch as pw_launch
            except ImportError:
                QMessageBox.warning(self, "不可用", "浏览器组件（Playwright）未安装，请改用「输入」手动粘贴 Cookie")
                return

        configs = BROWSER_LOGIN_CONFIGS

        if plat not in configs:
            QMessageBox.information(self, "提示", f"{plat} 暂不支持浏览器登录，请使用「输入」")
            return
        try:
            use_icloud = not plain_browser and os.name == "nt" and icloud_login.enabled()
        except icloud_login.ICloudLoginError as exc:
            choice = QMessageBox.question(self, "无法读取浏览器配置",
                                          f"{exc}\n本次使用原临时浏览器登录吗？",
                                          QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if choice != QMessageBox.Yes:
                return
            use_icloud = False
        url, title, auth_keys, login_hint = configs[plat]
        try:
            login_account = auth.cookie_account_ref(plat)
        except auth.CookieStorageError:
            QMessageBox.warning(self, "无法读取账号", "登录账号列表无法安全读取，请检查本机存储后重试。")
            return
        title += " · " + dict(login_account.accounts)[login_account.selected]

        def save_selected_cookie(platform, text):
            auth.set_cookie(platform, text, expected_account=login_account)

        def check_selected_account():
            if auth.cookie_account_key(plat) != login_account.key:
                raise auth.CookieIdentityError("登录账号已切换，请关闭旧登录窗口后重新打开")

        # Cookie 名判不准的平台：登录态由站内接口确认（底部提示会显示结论）
        need_remote = plat in REMOTE_VERIFY_PLATFORMS

        is_ks = plat == "kuaishou"
        # 快手与快登共用窗口归属校验、焦点保护和异步保存。
        managed_login = is_ks or quick
        dlg = QDialog(self)
        dlg.setObjectName("platformBrowserLogin")
        dlg.setProperty("loginAccountKey", login_account.key)
        if quick:
            route = quick_login.route_for(plat)
            url = route.url
            title = title.replace("登录", "快登", 1)
        if quick:
            dlg.setProperty(platform_key, plat)
            dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.setWindowTitle(f"{title} · iCloud 密码 · 普通模式" if use_icloud else title)
        if managed_login:
            # 给网页和浏览器工具栏留足空间，小屏时允许缩放或弹出独立窗口。
            available = self.screen().availableGeometry()
            dlg.setMinimumSize(640, 360)
            dlg.resize(min(1100, available.width() - 32), min(960, available.height() - 64))
        else:
            dlg.resize(1100, 780)
        v = QVBoxLayout(dlg)
        v.setContentsMargins(0, 0, 0, 0)
        capture_hint = (
            "  在下方普通浏览器中完成登录（滑块/验证码可直接拖动），"
            "确认登录成功后点击「已获取」读取并保存 Cookie"
            if plain_browser else
            "  在下方页面完成登录并等待验证后，点击「已获取」按钮保存 Cookie；已有登录态会自动回种"
            if plat == "douyin" else
            "  在下方页面完成登录后，点击「已获取」按钮保存 Cookie（页面已自动登录时可直接点击）")
        if quick:
            lead = "专用 Edge 会保留网站登录。" if use_icloud else ""
            action = (f"若未弹出登录框，请点网页上的「{route.entry}」。" if route.entry else "")
            if is_ks:
                action += "可选「手机号登录」或扫码。"
            hint = QLabel(lead + action + "请在官网完成登录，核对账号后点「已获取」。")
        elif use_icloud:
            hint = QLabel("  专用 Edge 会保留网站登录。点击手机号、账号或密码框使用 iCloud 密码，确认网页中的账号后再点「已获取」。")
            hint.setWordWrap(True)
            hint.setFrameShape(QFrame.StyledPanel)
            hint.setMargin(4)
        elif is_ks:
            hint = QLabel(login_hint)
        else:
            hint = QLabel(capture_hint
                          + ("　登录态会自动向站内接口确认" if need_remote else "")
                          + (f"　{login_hint}" if login_hint else ""))
            hint.setStyleSheet("color: #555; padding: 4px; background: #ffffff;")
        if managed_login:
            if use_icloud and not quick:
                hint.setText("专用 Edge 会保留网页登录。" + login_hint)
            hint.setWordWrap(True)
            hint.setProperty("variant", "subtle")
            hint.setMargin(8)
        v.addWidget(hint)

        # 旧持久 profile 时代留下的登录态一次性迁移（必须在 profile 创建前读库）
        from toolbox.douyin_cookie_capture import should_import_legacy_profile
        if (not quick and not use_icloud and plat not in ("tcdoc", "kuaishou")
                and should_import_legacy_profile(plat)
                and _import_legacy_profile(plat, auth_keys)):
            self._whoami_cache.pop(plat, None)
            self._reload()
            self._notify()

        # 贴合宿主：worker 找到浏览器窗口句柄后，由主线程去边框贴合此区域
        host = QFrame() if managed_login else QWidget()
        host.setAttribute(Qt.WA_NativeWindow)  # 原生句柄取物理坐标（免 DPI 换算）
        if managed_login:
            host.setProperty("variant", "card")
        else:
            host.setStyleSheet("background: #ffffff;")
        host_lay = QVBoxLayout(host)
        host_lay.setContentsMargins(0, 0, 0, 0)
        host_lbl = QLabel("正在启动登录浏览器…", host)
        host_lbl.setAlignment(Qt.AlignCenter)
        if managed_login:
            host_lbl.setWordWrap(True)
            host_lbl.setTextFormat(Qt.PlainText)
        else:
            host_lbl.setStyleSheet("color: #888; background: #ffffff;")
        host_lay.addWidget(host_lbl)
        v.addWidget(host, 1)

        def _set_host_hint(text):
            """宿主区域提示文案（'' = 隐藏，浏览器贴上来后调用）。"""
            try:
                host_lbl.setText(text)
                host_lbl.setVisible(bool(text))
            except Exception:
                pass

        # 底部操作栏：只有用户点「已获取」才保存，网页验证本身不限时。
        bar = QHBoxLayout()
        self_keys = "/".join(auth_keys)
        cap_lbl = QLabel("  已捕获 0 个 Cookie" + (
            "（登录态：等待页面加载后向站内接口确认）" if need_remote
            else f"（登录特征：{self_keys}）"))
        cap_lbl.setStyleSheet("color: #888; padding: 4px;")
        bar.addWidget(cap_lbl, 1)
        reload_btn = QPushButton("刷新")
        reload_btn.setStyleSheet("color: #1565c0;")
        reload_btn.setToolTip("页面白屏/卡死/加载异常时点此重新加载（Cookie 捕获不受影响）")
        reload_btn.clicked.connect(lambda: _reload_page() if managed_login else state["reload"].set())
        bar.addWidget(reload_btn)
        got_btn = QPushButton("已获取（保存 Cookie）")
        got_btn.setStyleSheet("background: #2e7d32; color: white; border-radius: 4px; padding: 4px 14px;")
        got_btn.clicked.connect(lambda *args: save_now())
        if not managed_login:
            bar.addWidget(got_btn)
        pop_btn = QPushButton("改独立窗口")

        def _set_pop_mode(detached=False):
            pop_btn.setText("贴回登录框" if detached else "改独立窗口")
            if detached:
                pop_btn.setToolTip("浏览器已弹出为独立窗口；点此重新贴回登录框")
            elif managed_login:
                pop_btn.setToolTip("在独立窗口中打开当前网页，可将浏览器最大化")
            else:
                pop_btn.setToolTip("页面按钮/输入异常，或需要拖动缩放浏览器时点此弹出为独立窗口；"
                                   "再点一次贴回登录框（Cookie 捕获不受影响）")
            pop_btn.setProperty("loginWindowIcon", "arrow_left" if detached else "keyboard")
            pop_btn.setIcon(line_icon(pop_btn.property("loginWindowIcon"), theme.color("text"), 16))
            pop_btn.setIconSize(QSize(16, 16))

        class _PopIconFilter(QObject):
            def eventFilter(self, obj, event):
                if event.type() == QEvent.PaletteChange:
                    pop_btn.setIcon(line_icon(
                        pop_btn.property("loginWindowIcon"), theme.color("text"), 16))
                return False

        pop_btn._icon_filter = _PopIconFilter(pop_btn)
        pop_btn.installEventFilter(pop_btn._icon_filter)
        _set_pop_mode()
        pop_btn.setStyleSheet("color: #1565c0;")
        pop_btn.setEnabled(False)  # 嵌入成功后才可用
        pop_btn.clicked.connect(lambda *args: _toggle_pop())
        bar.addWidget(pop_btn)
        cancel_btn = QPushButton("放弃")
        cancel_btn.clicked.connect(dlg.close)
        bar.addWidget(cancel_btn)
        bar_w = QFrame() if managed_login else QWidget()
        if managed_login:
            # 焦点在对话框时，回车也不能意外刷新验证页。
            bar_w.setProperty("variant", "toolbar")
            bar.setContentsMargins(12, 8, 12, 8)
            bar.setSpacing(8)
            for button in (reload_btn, got_btn, pop_btn, cancel_btn):
                button.setAutoDefault(False)
                button.setStyleSheet("")
                button.setMinimumHeight(36)
            reload_btn.setToolTip("重新加载网页，未提交的内容可能丢失")
            got_btn.setText("已获取")
            got_btn.setProperty("variant", "primary")
            got_btn.setToolTip("确认网页已登录后，保存当前账号")
            got_btn.setObjectName("saveKuaishouLogin" if is_ks else "saveQuickLogin")
            dlg.setStyleSheet('QPushButton[variant="primary"]:enabled:hover {'
                              'background: palette(highlight); border-color: palette(highlighted-text); }')
            bar.addWidget(got_btn)
            # 文案更新时保持操作栏单行，防止网页在点击验证时上下移动。
            cap_lbl.setText("等待网页验证")
            cap_lbl.setStyleSheet("")
            cap_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        bar_w.setLayout(bar)
        v.addWidget(bar_w)

        jar: dict[str, str] = {}
        seeded_cookie_jar: dict[str, str] = {}
        # 同名不同域 Cookie（如 5sing 的会话 Cookie 可能同时挂在 5sing.kugou.com
        # 与 .kugou.com 上）：主值验证不过时逐个换着试
        jar_alt: dict[str, list[str]] = {}
        capture_lock = threading.RLock()
        probe = {"ok": None, "name": "", "running": False, "last": 0.0,
                 "sig": -1, "best": ""}

        def _jar_str(d: dict) -> str:
            return "; ".join(f"{k}={v}" for k, v in d.items())

        def _capture_snapshot():
            with capture_lock:
                return dict(jar), {name: list(values)
                                   for name, values in jar_alt.items()}

        def _replace_capture(cookies):
            # A successful cookies() call is a complete current snapshot.
            # Build first: a failed read/parse must keep the last good snapshot.
            current, alternatives = {}, {}
            if plat == "douyin":
                from toolbox.douyin_cookie_capture import replace_douyin_capture_jar
                cookies = replace_douyin_capture_jar(current, cookies)
            for cookie in sorted(cookies, key=lambda c: _cookie_domain_priority(plat, c)):
                name, value = cookie.get("name"), cookie.get("value")
                if name and value:
                    previous = current.get(name)
                    if previous is not None and previous != value:
                        values = alternatives.setdefault(name, [])
                        if previous not in values:
                            values.append(previous)
                    current[name] = value
            with capture_lock:
                jar.clear()
                jar.update(current)
                jar_alt.clear()
                jar_alt.update(alternatives)

        def _capture_signature(cookie_jar=None, cookie_alts=None):
            if cookie_jar is None or cookie_alts is None:
                cookie_jar, cookie_alts = _capture_snapshot()
            if plat == "douyin":
                from toolbox.douyin_cookie_capture import cookie_capture_signature
                return cookie_capture_signature(cookie_jar)
            import hashlib
            # A verified alternate is valid only while it is still present.
            payload = repr((
                sorted((str(k), str(val)) for k, val in cookie_jar.items()),
                sorted((str(k), tuple(str(value) for value in values[:2]))
                       for k, values in cookie_alts.items())))
            return hashlib.sha256(payload.encode("utf-8", errors="replace")).digest()

        def _capture_signature_for_seed():
            if plat == "douyin":
                from toolbox.douyin_cookie_capture import cookie_capture_signature
                return cookie_capture_signature(seeded_cookie_jar)
            import hashlib
            payload = repr(sorted((str(k), str(val))
                                  for k, val in seeded_cookie_jar.items()))
            return hashlib.sha256(payload.encode("utf-8", errors="replace")).digest()

        def _variants(cookie_jar=None, cookie_alts=None):
            """捕获到的 Cookie 串候选：主值 + 同名备选（一次只换一个名）。"""
            if cookie_jar is None or cookie_alts is None:
                cookie_jar, cookie_alts = _capture_snapshot()
            yield _jar_str(cookie_jar)
            for name, alts in cookie_alts.items():
                for v in alts[:2]:
                    d = dict(cookie_jar)
                    d[name] = v
                    yield _jar_str(d)

        def _paint_cap():
            if _inactive():
                return
            if managed_login:
                if not state.get("saving") and not state.get("reloading"):
                    cap_lbl.setText("请核对网页上的账号" if _captured_login() else "等待网页验证")
                return
            capture_jar, capture_alts = _capture_snapshot()
            n = len(capture_jar)
            cap_lbl.setToolTip("、".join(sorted(capture_jar)))
            hit = any(k in capture_jar for k in auth_keys)
            if not need_remote:
                cap_lbl.setText(f"  已捕获 {n} 个 Cookie" + (
                    f"（检测到登录特征 {self_keys}）" if hit
                    else f"（登录特征：{self_keys}）"))
                cap_lbl.setStyleSheet(
                    "color: #2e7d32; padding: 4px;" if hit else "color: #888; padding: 4px;")
                return
            # 需要站内接口确认：接口结论优先，接口没结论时才用 Cookie 名兜底
            current_probe = (probe["sig"] ==
                             _capture_signature(capture_jar, capture_alts))
            ok, name = ((probe["ok"], probe["name"])
                        if current_probe else (None, ""))
            if ok is True:
                txt, color = (f"  已捕获 {n} 个 Cookie（已登录"
                              + (f"：{name}" if name else "") + "）"), "#2e7d32"
            elif ok is False:
                txt, color = ((f"  已捕获 {n} 个 Cookie（检测到登录 Cookie，"
                               "但站内接口判定未登录）") if hit else
                              (f"  已捕获 {n} 个 Cookie"
                               "（站内接口判定未登录，请先在页面完成登录）")), "#ef6c00"
            elif probe["running"]:
                txt, color = (f"  已捕获 {n} 个 Cookie"
                              + ("（检测到登录 Cookie，正在向站内接口确认…）" if hit
                                 else "（正在向站内接口确认登录态…）")), (
                    "#2e7d32" if hit else "#888")
            elif hit:
                txt, color = (f"  已捕获 {n} 个 Cookie（检测到登录特征 {self_keys}，"
                              "接口不可达未能确认昵称）"), "#2e7d32"
            elif n:
                txt, color = (f"  已捕获 {n} 个 Cookie"
                              "（站内接口不可达，无法自动确认；可直接保存）"), "#888"
            else:
                txt, color = "  已捕获 0 个 Cookie（等待页面加载…）", "#888"
            cap_lbl.setText(txt)
            cap_lbl.setStyleSheet(f"color: {color}; padding: 4px;")

        def _remote_check(force=False):
            """Cookie 名判不准的平台：拿捕获到的 Cookie 直接问站内接口。

            在页面里跑 JSONP 会受页面协议/CORS 限制，这里在后台线程请求接口；
            主值不通过时把同名不同域的备选值也试一遍。
            """
            capture_jar, capture_alts = _capture_snapshot()
            if (_inactive() or not need_remote
                    or not capture_jar or probe["running"]):
                return
            now = time.time()
            sig = _capture_signature(capture_jar, capture_alts)
            if not force and sig == probe["sig"]:
                if probe["ok"] is not None or now - probe["last"] < 5:
                    return
            probe["sig"], probe["last"], probe["running"] = sig, now, True
            probe["ok"], probe["name"], probe["best"] = None, "", ""
            candidates = list(_variants(capture_jar, capture_alts))[:4]
            _paint_cap()

            def run():
                from tracker import whoami
                info, best = {"ok": None, "username": ""}, ""
                for ck in candidates:
                    if _inactive():
                        return
                    r = whoami.verify(plat, ck)
                    if r.get("ok") is True:
                        info, best = r, ck
                        break
                    if r.get("ok") is False and info.get("ok") is None:
                        info = r

                def done():
                    probe["running"] = False
                    if _inactive():
                        return
                    if _capture_signature() != sig:
                        probe["ok"], probe["name"], probe["best"] = None, "", ""
                        _remote_check(force=True)
                        return
                    probe["ok"] = info.get("ok")
                    probe["name"] = info.get("username") or ""
                    probe["best"] = best
                    _paint_cap()
                post_to_main(done)

            threading.Thread(target=run, daemon=True).start()

        def _captured_login(captured=None) -> bool:
            """本次捕获是否已经拿到登录态（供「已获取」判断要不要确认覆盖）。"""
            capture_jar, capture_alts = captured if captured is not None else _capture_snapshot()
            if plat == "douyin":
                from toolbox.douyin_cookie_capture import is_verified_douyin_capture
                return is_verified_douyin_capture(
                    capture_jar, probe["ok"], probe["sig"])
            if quick and need_remote:
                return (probe["ok"] is True and not probe["running"]
                        and probe["sig"] == _capture_signature(capture_jar, capture_alts))
            if quick and quick_login.supports(plat):
                return quick_login.can_confirm(plat, capture_jar, auth_keys)
            if any(k in capture_jar for k in auth_keys):
                return True
            return (need_remote and probe["ok"] is True
                    and probe["sig"] ==
                    _capture_signature(capture_jar, capture_alts))

        def _refresh_cap():
            _paint_cap()
            _remote_check()

        # ==== Win32 覆盖层辅助（Playwright 启动的 Chromium 系窗口类名）====
        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        GWL_STYLE, GWL_EXSTYLE = -16, -20
        GWL_HWNDPARENT = -8
        WS_CAPTION, WS_THICKFRAME, WS_EX_TOOLWINDOW = 0x00C00000, 0x00040000, 0x00000080

        def _set_window_owner(hwnd, owner):
            """设置/清除顶层窗口 owner；64 位必须用 SetWindowLongPtrW。"""
            try:
                setter = user32.SetWindowLongPtrW
                setter.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
                setter.restype = ctypes.c_ssize_t
                setter(int(hwnd), GWL_HWNDPARENT, int(owner))
            except Exception:
                user32.SetWindowLongW(int(hwnd), GWL_HWNDPARENT, int(owner))

        def _win_proc_name(hwnd):
            """窗口所属进程名（小写）；Electron 应用（Trae/QQ 等）类名同为
            Chrome_WidgetWin_1，必须按进程名过滤防止误嵌。"""
            from ctypes import wintypes
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(260)
                size = wintypes.DWORD(260)
                ctypes.windll.kernel32.QueryFullProcessImageNameW(
                    h, 0, buf, ctypes.byref(size))
                return buf.value.rsplit("\\", 1)[-1].lower()
            finally:
                ctypes.windll.kernel32.CloseHandle(h)

        def _enum_browser_windows():
            out = []
            CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

            def _cb(hwnd, _):
                if user32.IsWindowVisible(hwnd):
                    buf = ctypes.create_unicode_buffer(64)
                    user32.GetClassNameW(hwnd, buf, 64)
                    if buf.value == "Chrome_WidgetWin_1" and \
                            _win_proc_name(hwnd) in ("msedge.exe", "chrome.exe"):
                        out.append(hwnd)
                return True
            user32.EnumWindows(CB(_cb), 0)
            return out

        SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
        SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
        SWP_NOZORDER, SWP_FRAMECHANGED = 0x0004, 0x0020
        SWP_ASYNCWINDOWPOS = 0x4000  # 关键：跨进程异步改窗口，不等对方窗口

        def _bw_show(hwnd, show=True):
            """跨进程显示/隐藏浏览器窗口。

            必须走 SetWindowPos + SWP_ASYNCWINDOWPOS：同步的 ShowWindow /
            SetWindowPos 要等目标窗口（Chromium）处理窗口消息才返回，
            页面白屏/渲染挂起时它不响应 → 主线程被永久吊死（登录框
            拖不动、按钮全点不动，实测快手白屏时如此）。
            """
            if managed_login and not _owns_login_window(hwnd):
                return
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                                SWP_NOSIZE | SWP_NOMOVE | 0x0004  # NOZORDER
                                | SWP_NOACTIVATE
                                | (SWP_SHOWWINDOW if show else 0x0080)
                                | SWP_ASYNCWINDOWPOS)

        state = {"stop": threading.Event(), "hwnd": 0, "overlay": False,
                 "box_open": False, "reload": threading.Event(),
                 "session": None, "hide_gen": 0,
                 "capture_wake": threading.Event(),
                 "capture_requested": False,
                 "capture_done": threading.Event(),
                 "worker_alive": False}

        def _inactive():
            return state["stop"].is_set() or ((use_icloud or managed_login) and not state["worker_alive"])

        def _window_rect(hwnd):
            """窗口屏幕矩形 (l, t, r, b)；失败返回 None。"""
            from ctypes import wintypes
            rc = wintypes.RECT()
            try:
                if not user32.GetWindowRect(int(hwnd), ctypes.byref(rc)):
                    return None
            except Exception:
                return None
            return rc.left, rc.top, rc.right, rc.bottom

        def _cursor_in(hwnd):
            """鼠标是否落在浏览器窗口矩形内（用户正在页面里操作）。"""
            rc = _window_rect(hwnd) if hwnd else None
            if not rc:
                return False
            from ctypes import wintypes
            pt = wintypes.POINT()
            try:
                if not user32.GetCursorPos(ctypes.byref(pt)):
                    return False
            except Exception:
                return False
            return rc[0] <= pt.x < rc[2] and rc[1] <= pt.y < rc[3]

        def _mouse_down():
            """左键是否按下（拖动窗口/在页面里拖拽时不要抢前台）。"""
            try:
                return bool(user32.GetAsyncKeyState(0x01) & 0x8000)
            except Exception:
                return False

        def _activate(hwnd):
            """把浏览器窗口真正拿到系统前台（Chromium 非激活状态会丢弃点击/按键）。

            后台进程直接 SetForegroundWindow 会被 Windows 前台锁静默拒绝（这正是
            「内嵌后页面按钮点不动、只能改独立窗口」的根因）：把前台窗口和浏览器
            窗口的输入线程都 AttachThreadInput 到本线程，调用结束后再解绑，
            SetFocus 才能真正落到 Chromium 的窗口上。
            """
            if not hwnd:
                return False
            try:
                fg = user32.GetForegroundWindow()
                tid_me = kernel32.GetCurrentThreadId()
                attached = []
                for wnd in (fg, hwnd):
                    if not wnd:
                        continue
                    tid = user32.GetWindowThreadProcessId(wnd, None)
                    if tid and tid != tid_me and tid not in attached:
                        if user32.AttachThreadInput(tid_me, tid, True):
                            attached.append(tid)
                try:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                    user32.SetFocus(hwnd)
                finally:
                    for tid in attached:
                        user32.AttachThreadInput(tid_me, tid, False)
                return user32.GetForegroundWindow() == hwnd
            except Exception:
                return False

        def _fg_root():
            """当前前台窗口的根窗口句柄（0=无）。"""
            fg = user32.GetForegroundWindow()
            if not fg:
                return 0
            return user32.GetAncestor(fg, 2) or fg  # GA_ROOT

        def _overlay_should_show():
            """贴合浏览器当前是否应可见。

            登录框激活，或前台就是浏览器本身（用户正在页面里点/打字）→ 可见；
            其余（用户在主窗口干活、切到别的程序）→ 收起：
            - 顶层贴合窗口不被 Qt 的 owned 链约束，主窗口一激活就会把它压到
              下面（「窗口存在却被 Qt 遮住」的根因），收起后再弹出最稳
            - 主窗口里右键菜单/详情框是嵌套事件循环，与跨进程覆盖层共存
              会把主线程冻死（实测），收起期间这组合不可能出现
            """
            hwnd = state.get("hwnd") or 0
            if not hwnd or not state.get("overlay"):
                return False
            try:
                if dlg.isActiveWindow():
                    return True
                if _fg_root() == hwnd or _extension_popup_active(hwnd):
                    return True
                # 前台还是登录框、鼠标已经进到页面区域：用户正要点页面，
                # 提前保持显示（否则这一刻被收起，点击就落在空白处）
                return _fg_root() == int(dlg.winId()) and _cursor_in(hwnd)
            except Exception:
                return True

        def _resync(activate=False):
            """按激活状态同步贴合层可见性（显示时同时贴合+抬 z 序）。

            activate=True 或鼠标已在页面里时，顺带把前台交给浏览器窗口：
            Chromium 未拿到系统激活就不派发点击（页面按钮点了没反应）。
            """
            hwnd = state.get("hwnd") or 0
            if not hwnd or not state.get("overlay") or state.get("box_open"):
                return
            if (managed_login and not _owns_login_window(hwnd)) or _extension_popup_active(hwnd):
                return  # 不抢回扩展弹层的焦点
            if _overlay_should_show():
                state["hide_gen"] = int(state.get("hide_gen") or 0) + 1
                if not managed_login:
                    _bw_show(hwnd, True)
                _reposition()
                if (activate or _cursor_in(hwnd)) and _fg_root() != hwnd \
                        and not _mouse_down():
                    _activate(hwnd)
            else:
                # 激活判定在跨进程窗口切换瞬间会抖动：延迟 400ms 再确认，
                # 期间鼠标在页面里或用户还在拖拽则不隐藏（实测点击页面后
                # 浏览器在 90% 情况下直接消失，就是这里抢在前台切换前隐藏）。
                generation = int(state.get("hide_gen") or 0) + 1
                state["hide_gen"] = generation

                def _hide_if_still_inactive(gen=generation):
                    if int(state.get("hide_gen") or 0) != gen:
                        return
                    if not state.get("overlay") or state.get("box_open"):
                        return
                    if (_overlay_should_show() or _mouse_down()
                            or _cursor_in(state.get("hwnd") or 0)
                            or _cursor_in(int(dlg.winId()))):
                        return
                    _bw_show(state.get("hwnd") or 0, False)

                QTimer.singleShot(400, _hide_if_still_inactive)

        def _reposition(*_a):
            """把无边框浏览器窗口贴到 host 的全局矩形上（含 z 序置顶）。"""
            hwnd = state.get("hwnd") or 0
            if not hwnd or not state.get("overlay"):
                return
            if state.get("box_open") or _extension_popup_active(hwnd):
                return  # 弹窗期间不动浏览器，不与其抢 z 序
            if managed_login and not _owns_login_window(hwnd):
                return
            try:
                # 拖动/缩放登录框时 Windows 的移动循环会让前台判定短暂失真，
                # 只要对话框仍可见且鼠标还在其窗口内，就强制保持贴合与显示，
                # 否则拖完标题栏浏览器会被隐藏且不再自动贴回（实测）。
                if not _overlay_should_show() and not (
                        dlg.isVisible() and not dlg.isMinimized()
                        and _cursor_in(int(dlg.winId()))):
                    if managed_login and dlg.isVisible() and not dlg.isMinimized():
                        # 失焦期间也同步尺寸，恢复时不让旧的网页矩形盖住操作栏。
                        bounds = _window_rect(int(host.winId()))
                        if bounds and bounds != _window_rect(hwnd):
                            l, t, r, b = bounds
                            user32.SetWindowPos(hwnd, 0, l, t, r - l, b - t,
                                                SWP_NOACTIVATE | SWP_NOZORDER | SWP_ASYNCWINDOWPOS)
                    return
                state["hide_gen"] = int(state.get("hide_gen") or 0) + 1
                if not managed_login:
                    _bw_show(hwnd, True)
                from ctypes import wintypes
                rc = wintypes.RECT()
                if user32.GetWindowRect(int(host.winId()), ctypes.byref(rc)):
                    cur = wintypes.RECT()
                    same = False
                    if user32.GetWindowRect(hwnd, ctypes.byref(cur)):
                        same = (cur.left, cur.top, cur.right, cur.bottom) == \
                               (rc.left, rc.top, rc.right, rc.bottom)
                    if same:
                        if managed_login and not user32.IsWindowVisible(hwnd):
                            _bw_show(hwnd, True)
                            return
                        # 矩形没变也要抬 z 序：主窗口激活过就会把浏览器压到
                        # 下面（被 Qt 遮住的根因），NOMOVE|NOSIZE 不触发重绘
                        if _mouse_down() or ((use_icloud or managed_login) and _fg_root() == hwnd):
                            return  # 不要把已激活的 Edge 再抬到输入框候选菜单上方
                        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                                            SWP_NOSIZE | SWP_NOMOVE
                                            | SWP_NOACTIVATE | SWP_SHOWWINDOW
                                            | SWP_ASYNCWINDOWPOS)
                    else:
                        user32.SetWindowPos(hwnd, 0, rc.left, rc.top,
                                            rc.right - rc.left, rc.bottom - rc.top,
                                            SWP_NOACTIVATE | SWP_SHOWWINDOW
                                            | SWP_ASYNCWINDOWPOS)
            except Exception:
                pass

        def _apply_fit(hwnd):
            """去边框 + 工具窗口 + 贴合 host，并把前台交给浏览器。

            保持顶层独立窗口是关键：作子窗口嵌入时 Chromium 收不到系统激活
            消息（WM_ACTIVATE/WM_ACTIVATEAPP），会按「未激活」丢弃按键，登录框
            完全打不了字（实测）；顶层贴合方案下键盘输入原生可用。
            可重复调用（弹出后再次贴回共用）。"""
            try:
                style = user32.GetWindowLongW(hwnd, GWL_STYLE)
                user32.SetWindowLongW(hwnd, GWL_STYLE,
                                      int(style) & ~(WS_CAPTION | WS_THICKFRAME))
                ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                      int(ex) | WS_EX_TOOLWINDOW)  # 不进任务栏/Alt-Tab
                # 设为登录对话框的 owned window：系统保证浏览器始终显示在对话框
                # 之上，对话框重绘/激活不会把它盖住；最小化时一起隐藏。仍是顶层
                # 窗口（不是 SetParent 子窗口），Chromium 键盘输入保持正常。
                _set_window_owner(hwnd, int(dlg.winId()))
                # 立即让去边框样式生效：跨进程只改 GWL_STYLE 不重算边框时，
                # 普通 Edge 会保留系统标题栏（实测页面被标题栏压掉一截）。
                user32.SetWindowPos(
                    hwnd, 0, 0, 0, 0, 0,
                    SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
                    | SWP_FRAMECHANGED | SWP_ASYNCWINDOWPOS)
                state["overlay"] = True
                _set_host_hint("")
                _resync(activate=True)
                # NOACTIVATE 贴入的窗口常常一次激活不成功（前台锁、页面还没
                # 首帧都会让 Chromium 处于未激活，点击被丢弃）—— 多点几次，
                # 已经在前台时 _resync 内部会直接跳过，不会抢输入焦点
                for ms in (120, 350, 800, 1500, 2600):
                    QTimer.singleShot(ms, lambda: _resync(not managed_login))
                return True
            except Exception:
                return False

        def _embed(hwnd, expected_pid=None):
            """主线程：浏览器改成无边框顶层窗口，贴合 host 区域（视觉等同内嵌）。"""
            if _inactive():
                return
            if expected_pid is not None and _window_pid(hwnd) != expected_pid:
                _set_host_hint("请在独立浏览器窗口完成登录，再回到这里保存。" if managed_login else
                               "请在专用 Edge 窗口完成登录，再回到这里保存。")
                return
            state["hwnd"] = hwnd
            state["browser_pid"] = expected_pid
            if _apply_fit(hwnd):
                _set_pop_mode()
                pop_btn.setEnabled(True)
            elif managed_login:
                _set_host_hint("请在独立浏览器窗口完成登录，确认账号后回到这里点「已获取」。")
            if not state.get("focus_filter"):
                # 对话框激活/失活/移动/缩放/最小化时保持贴合；
                # 失活时收起贴合层（防主窗口把它压到后面 + 规避嵌套循环冻死组合）
                class _FollowFilter(QObject):
                    def eventFilter(self, obj, ev):
                        t = ev.type()
                        if not state.get("overlay"):
                            return False
                        if t == QEvent.WindowStateChange:
                            if dlg.isMinimized():
                                _bw_show(state["hwnd"], False)   # 跟随隐藏
                            else:
                                QTimer.singleShot(0, _resync)
                        elif t == QEvent.WindowActivate:
                            QTimer.singleShot(0, _resync)   # 回到登录框：弹出+贴合+置顶
                        elif t == QEvent.WindowDeactivate:
                            # 焦点去向未知（可能点进浏览器页面打字）→ 延迟
                            # 判断，前台是浏览器本身就保持显示
                            QTimer.singleShot(60, _resync)
                        elif t in (QEvent.Move, QEvent.Resize, QEvent.Show):
                            QTimer.singleShot(0, _reposition)
                        return False
                filt = _FollowFilter(dlg)
                dlg.installEventFilter(filt)
                host.installEventFilter(filt)
                state["focus_filter"] = filt
            _refresh_cap()

        def _window_pid(hwnd):
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return pid.value

        def _owns_login_window(hwnd):
            return bool(hwnd and state.get("browser_pid") and _window_pid(hwnd) == state["browser_pid"])

        def _extension_popup_active(hwnd):
            # 快手验证弹窗和扩展候选框都需要保持焦点，不要把宿主抬到前面。
            if not (use_icloud or managed_login) or not state.get("browser_pid"):
                return False
            foreground = _fg_root()
            return bool(foreground and foreground != hwnd
                        and _window_pid(foreground) == state["browser_pid"])

        def _find_window(before, timeout=8.0, browser_pid=None):
            """等 Playwright 启动的浏览器窗口出现（只看窗口，不等页面加载）。"""
            deadline = time.time() + timeout
            while time.time() < deadline and not state["stop"].is_set():
                new = [h for h in _enum_browser_windows() if h not in before]
                if browser_pid is not None:
                    owned = [h for h in new if _window_pid(h) == browser_pid]
                    if owned:
                        return owned[0] if len(owned) == 1 else None
                elif new:
                    # 取面积最大的那个：启动瞬间可能还有「首次运行」之类的小弹窗
                    best, area = 0, -1
                    for h in new:
                        rc = _window_rect(h)
                        if not rc:
                            continue
                        a = (rc[2] - rc[0]) * (rc[3] - rc[1])
                        if a > area:
                            best, area = h, a
                    return best or new[0]
                time.sleep(0.12)
            return None

        def _unavailable(message):
            if state["stop"].is_set() or not isValid(dlg):
                return
            state.pop("saving", None)
            state.pop("save_request", None)
            state.pop("confirmed", None)
            state["reloading"] = False
            cap_lbl.setText("登录页不可用")
            state["overlay"] = False
            state["hwnd"] = 0
            got_btn.setEnabled(False)
            pop_btn.setEnabled(False)
            reload_btn.setEnabled(False)
            _set_host_hint(message)
            if use_icloud and dlg.isVisible():
                _info_box(QMessageBox.Warning, "专用 Edge 不可用", message, on_ok=dlg.close)

        def _plain_worker():
            """普通系统浏览器（5sing 等 TCaptcha 平台）：无自动化标记。

            登录过程不连接 CDP（连接本身不会暴露给页面，但为稳妥起见只在
            轮询 Cookie 时短暂调用 Storage.getCookies）；窗口由 _embed 贴合，
            Cookie 读取失败时保持上一次快照，不清空已捕获内容。
            已有有效登录快照时先通过 CDP 注入完整 Cookie，再打开平台主页，
            直接显示已登录状态而不是登录表单。"""
            import shutil
            import tempfile
            from pathlib import Path
            session = None
            profile = None
            try:
                check_selected_account()
                profile = Path(tempfile.mkdtemp(prefix="fmjj-login-"))
                before = set(_enum_browser_windows())
                login_state = None
                if not quick and plat in STORAGE_STATE_PLATFORMS:
                    try:
                        from toolbox.login_state_store import has_live_cookie, load_state
                        candidate = load_state(plat, expected_account=login_account)
                        if candidate and has_live_cookie(candidate, auth_keys):
                            login_state = candidate
                    except Exception:
                        login_state = None
                start_url = url
                initial_cookies = None
                if login_state:
                    initial_cookies = login_state.get("cookies") or None
                    if plat == "5sing":
                        start_url = "http://5sing.kugou.com/"
                session = PlainBrowserSession(start_url, profile, cookies=initial_cookies)
                state["session"] = session
                check_selected_account()
                if state["stop"].is_set():
                    return
                session.start()
                pid = session.pid if quick else None
                hwnd = None if quick and not pid else _find_window(before, 12.0, pid)
                if hwnd:
                    post_to_main(lambda h=hwnd: _embed(h, pid))
                elif quick:
                    post_to_main(_set_host_hint, "请在独立浏览器窗口完成登录，再回到这里点「已获取」。")
                else:
                    post_to_main(lambda: _set_host_hint(
                        "浏览器窗口未出现，请点下方「改独立窗口」重试"))
                while not state["stop"].is_set():
                    state["capture_wake"].wait(0.8)
                    state["capture_wake"].clear()
                    if state["stop"].is_set():
                        break
                    if session.exited:
                        if quick:
                            post_to_main(_unavailable, "登录页已关闭，请重新打开快登。")
                        break
                    if state["reload"].is_set():
                        state["reload"].clear()
                        session.reload()
                        if quick:
                            post_to_main(_reload_finished)
                    request = state.pop("save_request", None)
                    try:
                        # 快登确认时只读一次，确保账号和加密快照来自同一次读取。
                        captured = (quick_login.check_rows(plat, session.state_cookies()) if quick
                                    else session.cookies())
                    except LoginBrowserError:
                        if quick:
                            raise
                        continue
                    _replace_capture(captured)
                    if not quick and plat in STORAGE_STATE_PLATFORMS:
                        try:
                            state["storage_state"] = {"cookies": session.state_cookies(),
                                                      "origins": []}
                        except LoginBrowserError:
                            pass
                    post_to_main(_refresh_cap)
                    if request is not None:
                        if session.exited:
                            raise LoginBrowserError("登录页已关闭")
                        post_to_main(_finish_save, request, {"cookies": captured, "origins": []}, _capture_snapshot())
            except Exception as exc:
                def _fail(msg="请关闭快登后重试，或使用「浏览器」。" if quick else str(exc)):
                    if state["stop"].is_set() or not isValid(dlg):
                        return
                    if quick:
                        _unavailable(msg)
                        return
                    _set_host_hint("浏览器启动失败，请改用「输入」手动粘贴 Cookie")
                    if dlg.isVisible():
                        _info_box(QMessageBox.Warning, "打开失败",
                                  f"浏览器启动失败：\n{msg}\n\n可改用「输入」手动粘贴 Cookie",
                                  on_ok=dlg.close)
                post_to_main(_fail)
            finally:
                state["session"] = None
                if session is not None:
                    session.close()
                if profile is not None:
                    shutil.rmtree(profile, ignore_errors=True)

        def _ordinary_context(browser):
            check_selected_account()

            def selected_context(ctx, nav_url):
                try:
                    check_selected_account()
                    return ctx, ctx.new_page(), nav_url
                except Exception:
                    ctx.close()
                    raise

            if quick:
                # 不恢复旧记录或快照，也不改网页环境。
                ctx = browser.new_context(no_viewport=True, locale="zh-CN", accept_downloads=False)
                return selected_context(ctx, url)
            if is_ks:
                ctx = kuaishou_login.open_context(browser)
                return selected_context(ctx, url)
            login_state = None
            if plat in STORAGE_STATE_PLATFORMS:
                try:
                    from toolbox.login_state_store import load_state
                    login_state = load_state(plat, expected_account=login_account)
                except Exception:
                    login_state = None
                from toolbox.login_state_store import has_live_cookie
                if login_state and not has_live_cookie(login_state, auth_keys):
                    login_state = None
            ctx_options = {
                "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "viewport": None,
                "locale": "zh-CN",
            }
            if login_state:
                ctx_options["storage_state"] = login_state
            ctx = browser.new_context(**ctx_options)
            ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});")
            # 回种已存 Cookie：页面自动保持登录，用户可直接点「已获取」
            # 腾讯文档重新登录使用干净的临时上下文：扁平串已经丢失域信息，
            # 回种到 .qq.com 会让旧票与扫码新票并存，干扰跨域登录跳转。
            from toolbox.douyin_cookie_capture import browser_seed_cookie
            raw_stored = ("" if plat == "tcdoc" else browser_seed_cookie(
                plat, lambda: auth.get_cookie(plat)))
            nav_url = url
            if plat == "weibo" and (
                    login_state or any(k in raw_stored for k in auth_keys)):
                # passport 登录页本身是登录表单，不会因已登录而自动跳转；
                # 已有登录态时改开 m 站首页（采集侧同域），能直接看到是否恢复成功。
                nav_url = "https://m.weibo.cn/"
            stored = raw_stored
            if login_state:
                # storage_state 已带域名作用域与 localStorage；只补种扁平串中
                # 快照未覆盖的字段，保证 Cookie 完整注入。
                names = {str(c.get("name")) for c in (login_state.get("cookies") or [])
                         if isinstance(c, dict)}
                extra_domains = (".weibo.com", ".weibo.cn") if plat == "weibo" else ()
                for pair in (stored or "").split(";"):
                    n, eq, val = pair.strip().partition("=")
                    if n and eq and n not in names:
                        for dom in extra_domains:
                            try:
                                ctx.add_cookies([{"name": n, "value": val,
                                                  "domain": dom, "path": "/"}])
                            except Exception:
                                pass
                stored = ""
            if stored and plat == "douyin":
                from toolbox.douyin_cookie_capture import browser_cookie_items
                try:
                    seed_items = browser_cookie_items(stored)
                except ValueError:
                    seed_items = []
                for item in seed_items:
                    try:
                        ctx.add_cookies([item])
                    except Exception:
                        continue
                    jar[item["name"]] = item["value"]
                seeded_cookie_jar.update(jar)
            elif stored:
                from urllib.parse import urlparse
                h = urlparse(nav_url).hostname or ""
                if plat == "weibo":
                    # 微博登录页在 passport.weibo.com，采集侧用 m.weibo.cn：
                    # 扁平串没有域名信息，同时回种到两个可注册域。
                    domains = (".weibo.com", ".weibo.cn")
                elif h.count(".") == 1:
                    # 如 115.com：补前导点，避免 host-only 漏掉子域
                    domains = ("." + h,)
                else:
                    domains = ("." + h.split(".", 1)[1]
                               if h.count(".") >= 2 else h,)
                for pair in stored.split(";"):
                    n, eq, val = pair.strip().partition("=")
                    if n and eq:
                        for dom in domains:
                            try:
                                ctx.add_cookies([{"name": n, "value": val,
                                                  "domain": dom, "path": "/"}])
                            except Exception:
                                pass
                        jar[n] = val
            return selected_context(ctx, nav_url)

        def worker():
            """后台线程：Playwright 生命周期必须在创建线程内收尾（sync API 非线程安全）。"""
            if plain_browser:
                state["worker_alive"] = quick
                try:
                    _plain_worker()
                finally:
                    state["worker_alive"] = False
                return
            state["worker_alive"] = True
            try:
                before = set(_enum_browser_windows())
                with ExitStack() as stack:
                    # 登录浏览器强制直连：全部为国内站点，走系统代理反而会被本地
                    # 代理工具干扰（代理开启时 DNS 解析失败，实测 ERR_NAME_NOT_RESOLVED）。
                    if use_icloud:
                        ctx = stack.enter_context(icloud_login.login_browser(
                            plat, state["stop"], restore=not quick))
                        page, browser_pid = ctx.page, ctx.pid
                        nav_url = ("https://m.weibo.cn/" if not quick and plat == "weibo"
                                   and ctx.seeded.get("SUB") else url)
                        if plat == "douyin":
                            seeded_cookie_jar.update(ctx.seeded)
                    else:
                        p = stack.enter_context(sync_playwright())
                        args = ["--no-proxy-server"]
                        if not managed_login:
                            args.append("--disable-blink-features=AutomationControlled")
                        browser = pw_launch(p, headless=False, args=args)
                        if state["stop"].is_set():
                            return
                        ctx, page, nav_url = _ordinary_context(browser)
                        browser_pid = kuaishou_login.browser_pid(browser) if managed_login else None
                    if state["stop"].is_set():
                        return
                    # 先贴进登录框、再导航：窗口一出现就嵌入，页面在自己的窗口里
                    # 加载并显示进度条，不必等导航完成。原来的顺序是 goto 返回后
                    # 才找窗口 —— 慢站点要空白等几十秒，goto 超时更是永远不贴。
                    hwnd = (None if managed_login and not browser_pid else
                            _find_window(before, 3.5, browser_pid))
                    if state["stop"].is_set():
                        return
                    if hwnd:
                        post_to_main(lambda h=hwnd: _embed(h, browser_pid))
                    # commit = 拿到响应头就返回（比 domcontentloaded 早得多），
                    # 慢页面不再把嵌入和 Cookie 捕获一起堵住
                    try:
                        if quick:
                            quick_login.navigate(plat, ctx, page, state["stop"])
                        else:
                            page.goto(nav_url, wait_until="commit", timeout=45000)
                    except icloud_login.ICloudLoginError:
                        raise
                    except Exception:
                        # 已贴进登录框：页面会自己慢加载，也可点「刷新」重试
                        if not hwnd:
                            post_to_main(lambda: _set_host_hint(
                                "页面加载较慢，稍候…（可点下方「刷新」重试）"))
                    if not hwnd and quick:
                        post_to_main(_set_host_hint, "请在独立浏览器窗口完成登录，再回到这里点「已获取」。")
                    elif not hwnd and is_ks:
                        post_to_main(_set_host_hint, "请在独立浏览器窗口完成快手登录，确认账号后回到这里点「已获取」。")
                    elif not hwnd and use_icloud:
                        post_to_main(lambda: _set_host_hint("请在专用 Edge 窗口完成登录，再回到这里保存。"))
                    elif not hwnd:
                        hwnd = _find_window(before, 10.0)
                        if hwnd:
                            post_to_main(lambda h=hwnd: _embed(h))
                    # 专用 Edge 只跟踪本次打开的平台。
                    poll_i = 0
                    while not state["stop"].is_set():
                        # 保存前可由主线程提前唤醒，立即刷新 storage_state 后再落盘
                        state["capture_wake"].wait(1.5)
                        state["capture_wake"].clear()
                        if state["stop"].is_set():
                            break
                        poll_i += 1
                        if state["reload"].is_set():
                            state["reload"].clear()
                            try:  # 白屏/卡死的救急重载，失败保留现状
                                if use_icloud and not quick:
                                    page = ctx.page
                                if quick:
                                    quick_login.navigate(plat, ctx, page, state["stop"], refresh=True)
                                elif use_icloud and page.url == "about:blank":
                                    page.goto(nav_url, wait_until="commit", timeout=45000)
                                else:
                                    page.reload(wait_until="domcontentloaded", timeout=45000)
                            except icloud_login.ICloudLoginError as exc:
                                if not ctx.pages:
                                    raise
                                post_to_main(lambda msg=str(exc): _info_box(
                                    QMessageBox.Information, "刷新登录页", msg)
                                    if not state["stop"].is_set() else None)
                            except Exception:
                                pass
                            finally:
                                if managed_login:
                                    post_to_main(_reload_finished)
                            continue
                        request = state.pop("save_request", None)
                        if quick and not quick_login.current_page(plat, ctx, page):
                            # 第三方授权时暂停判断，不能跟随新标签或用上次结果保存。
                            if page.is_closed() or page not in ctx.pages:
                                raise icloud_login.ICloudLoginError("登录页已关闭，请重新打开登录窗口。")
                            _replace_capture([])
                            post_to_main(_refresh_cap)
                            if request is not None:
                                post_to_main(_finish_save, request, None)
                            continue
                        if is_ks:
                            # 验证期间只读浏览器中已有的本站信息，不向网页插入资料请求。
                            rows = kuaishou_login.read_rows(ctx, dedicated=use_icloud)
                            _replace_capture(rows)
                            post_to_main(_refresh_cap)
                            if (request is not None and state.get("saving") is request
                                    and not state["stop"].is_set()):
                                snapshot = kuaishou_login.capture(ctx, rows, dedicated=use_icloud)
                                if quick and not quick_login.current_page(plat, ctx, page):
                                    snapshot = None
                                post_to_main(_finish_save, request, snapshot, _capture_snapshot())
                            continue
                        force_capture = bool(state.get("capture_requested"))
                        state["capture_requested"] = False
                        try:
                            captured_cookies = (ctx.cookies(quick_login.site_urls(plat))
                                                if quick and not use_icloud else ctx.cookies())
                            if quick:
                                captured_cookies = quick_login.check_rows(plat, captured_cookies)
                            _replace_capture(captured_cookies)
                            # 只读取当前页面/框架：完整 storage_state 会临时开页，
                            # 扫码跨域期间不应每 6 秒触发这类辅助页面导航。
                            snapshot = None
                            if plat == "tcdoc" and not quick and poll_i % 4 == 0:
                                try:
                                    from toolbox.tcdoc.session import capture_login_state
                                    state["storage_state"] = capture_login_state(
                                        ctx, state.get("storage_state"), cookies=captured_cookies)
                                except Exception:
                                    pass
                            elif quick and request is not None and plat in STORAGE_STATE_PLATFORMS:
                                from toolbox.login_state_store import capture_state
                                snapshot = capture_state(
                                    ctx, cookies=captured_cookies, domains=STORAGE_STATE_PLATFORMS[plat])
                            elif not quick and plat in STORAGE_STATE_PLATFORMS and (
                                    poll_i % 4 == 0 or force_capture):
                                try:
                                    from toolbox.login_state_store import capture_state
                                    state["storage_state"] = capture_state(
                                        ctx, state.get("storage_state"),
                                        cookies=captured_cookies,
                                        domains=STORAGE_STATE_PLATFORMS[plat])
                                except Exception:
                                    pass
                            post_to_main(_refresh_cap)
                            if request is not None:
                                current = _capture_snapshot() if quick_login.current_page(plat, ctx, page) else None
                                post_to_main(_finish_save, request, snapshot, current)
                        except icloud_login.ICloudLoginError:
                            state["worker_alive"] = False
                            raise
                        except Exception:
                            state["worker_alive"] = False
                            if use_icloud and not state["stop"].is_set():
                                raise icloud_login.ICloudLoginError("无法确认本次网站登录状态，请重新打开浏览器登录。") from None
                            if quick:
                                raise
                            break
                        finally:
                            if force_capture:
                                state["capture_done"].set()
            except Exception as e:
                state["worker_alive"] = False
                if state["stop"].is_set():
                    return
                if use_icloud:
                    message = (str(e) if isinstance(e, icloud_login.ICloudLoginError) else
                               "专用 Edge 不可用，请检查扩展配置或取消勾选「使用 iCloud 密码」。")
                elif managed_login:
                    message = "登录页已关闭或不可用，请重新打开浏览器登录。"
                else:
                    message = str(e)
                def _fail(msg=message):
                    if use_icloud or managed_login:
                        _unavailable(msg)
                        return
                    _set_host_hint("浏览器启动失败，请改用「输入」手动粘贴 Cookie")
                    if dlg.isVisible():
                        _info_box(QMessageBox.Warning, "打开失败",
                                  f"浏览器启动失败：\n{msg}\n\n可改用「输入」手动粘贴 Cookie",
                                  on_ok=dlg.close)
                post_to_main(_fail)
            finally:
                state["worker_alive"] = False

        def _pop_out():
            """⌨ 保底：浏览器恢复普通独立窗口（不再贴合对话框，可随意拖动缩放）。"""
            hwnd = state.get("hwnd") or 0
            if not hwnd or (managed_login and not _owns_login_window(hwnd)):
                return
            state["overlay"] = False
            _set_pop_mode(detached=True)
            pop_btn.setEnabled(True)
            _set_host_hint("浏览器已在独立窗口中打开（不遮挡主界面），"
                           "登录完成后回到这里点「已获取」")
            try:
                style = user32.GetWindowLongW(hwnd, GWL_STYLE)
                user32.SetWindowLongW(hwnd, GWL_STYLE,
                                      int(style) | WS_CAPTION | WS_THICKFRAME)
                ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, int(ex) & ~WS_EX_TOOLWINDOW)
                _set_window_owner(hwnd, 0)  # 脱离 owner，恢复独立窗口
                # 尾部 0x4060 = SHOWWINDOW|FRAMECHANGED|ASYNCWINDOWPOS
                if managed_login:
                    # 保留当前屏幕的位置和尺寸，避免高 DPI 下窗口下沿落在屏幕外。
                    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x4060 | SWP_NOSIZE | SWP_NOMOVE)
                else:
                    user32.SetWindowPos(hwnd, 0, 100, 100, 1100, 760, 0x4060)
                _activate(hwnd)
            except Exception:
                pass

        def _re_embed():
            """把弹出为独立窗口的浏览器重新贴回登录框。"""
            hwnd = state.get("hwnd") or 0
            if not hwnd or (managed_login and not _owns_login_window(hwnd)):
                return
            if _apply_fit(hwnd):
                _set_pop_mode()
                pop_btn.setEnabled(True)

        def _toggle_pop():
            """同一个按钮：贴合 ↔ 独立窗口 互相切换。"""
            if state.get("overlay"):
                _pop_out()
            else:
                _re_embed()

        def _cleanup():
            if state["stop"].is_set():
                return
            state["stop"].set()
            state["capture_wake"].set()  # 唤醒轮询线程立即退出
            state["overlay"] = False
            session = state.get("session")
            if session is not None:
                threading.Thread(target=session.close, daemon=True).start()
            if state["hwnd"] and (not (use_icloud or managed_login) or _owns_login_window(state["hwnd"])):
                _bw_show(state["hwnd"], False)  # goto 阻塞期间避免独立窗口闪现
            state["hwnd"] = 0

        def _info_box(icon, title, text, on_ok=None):
            """非阻塞提示框：show() 代替 exec()。

            模态 exec 的嵌套事件循环在跨进程覆盖层场景下会停摆（主线程冻死、
            后续点击全被吞——实测 faulthandler 定位），非阻塞方式彻底规避。"""
            hwnd = state.get("hwnd") or 0
            hid = False
            if hwnd and state.get("overlay"):
                _bw_show(hwnd, False)  # 弹窗期间隐藏浏览器，防止盖住弹窗
                hid = True

            def _restore():
                if hid and state.get("overlay") and state.get("hwnd"):
                    _resync()  # 弹窗关闭：按当前激活状态决定弹出还是保持收起

            b = QMessageBox(dlg)
            b.setIcon(icon)
            b.setWindowTitle(title)
            b.setText(text)
            b.addButton("知道了", QMessageBox.AcceptRole)
            b.setWindowModality(Qt.WindowModal)
            state["box_open"] = True

            def _done(*_a):
                dlg.finished.disconnect(b.reject)
                state["box_open"] = False
                _restore()
                b.deleteLater()
                if on_ok and not state["stop"].is_set():
                    on_ok()

            dlg.finished.connect(b.reject)
            b.finished.connect(_done)
            b.show()

        def _confirm_box(title, text, on_yes):
            """非阻塞确认框：点「保存」才继续；「取消/ESC」不动作。"""
            hwnd = state.get("hwnd") or 0
            hid = False
            if hwnd and state.get("overlay"):
                _bw_show(hwnd, False)
                hid = True

            def _restore():
                if hid and state.get("overlay") and state.get("hwnd"):
                    _resync()

            b = QMessageBox(dlg)
            b.setIcon(QMessageBox.Question)
            b.setWindowTitle(title)
            b.setText(text)
            yes = b.addButton("保存", QMessageBox.YesRole)
            no = b.addButton("取消", QMessageBox.NoRole)
            b.setDefaultButton(no)
            b.setWindowModality(Qt.WindowModal)
            state["box_open"] = True
            ok = {"v": False}

            def _done(*_a):
                state["box_open"] = False
                _restore()
                b.deleteLater()
                if ok["v"]:
                    on_yes()

            def _click(btn):
                ok["v"] = (btn is yes)
                b.close()

            b.buttonClicked.connect(_click)
            b.finished.connect(_done)
            b.show()

        def _reload_page():
            if _inactive() or state.get("saving") or state.get("reloading"):
                return
            state["reloading"] = True
            got_btn.setEnabled(False)
            reload_btn.setEnabled(False)
            cap_lbl.setText("正在刷新网页…")
            state["reload"].set()
            state["capture_wake"].set()

        def _reload_finished():
            if not state.get("reloading") or _inactive() or not isValid(dlg):
                return
            state["reloading"] = False
            got_btn.setEnabled(True)
            reload_btn.setEnabled(True)
            _paint_cap()

        def _finish_save(request, snapshot, captured=None, *, timed_out=False):
            # 放弃、超时或另一轮保存后的迟到回调都不能写入。
            if (state["stop"].is_set() or not state["worker_alive"] or state.get("saving") is not request
                    or not isValid(dlg)):
                return
            state.pop("saving")
            state.pop("save_request", None)
            confirmed = state.pop("confirmed", None)
            got_btn.setEnabled(True)
            reload_btn.setEnabled(True)
            _paint_cap()
            if timed_out:
                _info_box(QMessageBox.Information, "读取超时",
                          "读取登录信息超时，本次未保存。请等待网页响应后再点「已获取」。")
                return
            if quick and (not captured or captured != confirmed or captured != _capture_snapshot()
                                  or not _captured_login(captured)
                                  or (plat in STORAGE_STATE_PLATFORMS and not (snapshot or {}).get("cookies"))):
                _info_box(QMessageBox.Information, "请核对账号",
                          "登录信息尚未确认或已变化，本次未保存。请返回原网页核对账号后再点「已获取」。")
                return
            if not is_ks:
                _do_save(captured, snapshot)
                return
            if not snapshot:
                _info_box(QMessageBox.Information, "等待快手验证",
                          "未能确认本次登录，请在快手网页完成验证并核对账号后重试。")
                return
            try:
                complete = kuaishou_login.save_capture(snapshot, expected_account=login_account)
            except Exception:
                _info_box(QMessageBox.Warning, "保存失败",
                          "快手登录信息未能保存，请核对网页账号和本机存储后重试。")
                return
            try:
                self._mark_relogged(plat)
                self._reload()
                self._notify()
            except Exception:
                if complete:
                    got_btn.setEnabled(False)
                    _info_box(QMessageBox.Warning, "登录状态未更新",
                              "已保存快手账号，登录状态列表未能刷新。请重新打开「账号与登录」查看。",
                              on_ok=dlg.close)
                    return
            if complete:
                dlg.close()
            else:
                _info_box(QMessageBox.Warning, "登录快照未保存",
                          "已保存账号，浏览器快照保存失败。请保持登录页打开并重试。")

        def _fresh_storage_state():
            """保存前唤醒 worker 立即重取一次 storage_state，避免保存到登录前快照。"""
            if plat not in STORAGE_STATE_PLATFORMS or not state.get("worker_alive"):
                return
            done = state.get("capture_done")
            if done is None:
                return
            done.clear()
            state["capture_requested"] = True
            state["capture_wake"].set()
            done.wait(3.0)

        def _do_save(captured=None, snapshot=None):
            if _inactive():
                return
            if not quick:
                _fresh_storage_state()
                if _inactive():
                    return
                captured = _capture_snapshot()
                snapshot = state.get("storage_state")
            # 快登使用已核对的本次副本。
            capture_jar, capture_alts = captured
            if not capture_jar:
                _info_box(QMessageBox.Warning, "无 Cookie",
                          "尚未捕获到任何 Cookie，请先在页面完成登录")
                return
            # Reuse a verified alternate only for the exact current snapshot.
            cookie_str = (probe["best"]
                          if probe["sig"] ==
                          _capture_signature(capture_jar, capture_alts)
                          else "") or _jar_str(capture_jar)
            if plat == "douyin":
                from toolbox.douyin_cookie_capture import save_cookie_capture
            state_saved = True
            try:
                if plat == "douyin":
                    save_cookie_capture(
                        capture_jar, save_selected_cookie,
                        verification_ok=probe["ok"],
                        verification_signature=probe["sig"],
                        initial_cookie_jar=seeded_cookie_jar)
                else:
                    save_selected_cookie(plat, cookie_str)
                if plat == "tcdoc" and not quick:
                    # 腾讯文档登录态还要 localStorage 那一半，顺手落一份
                    # Playwright storage_state（采集侧直接用它开浏览器）
                    from toolbox.tcdoc import session as tc_session
                    tc_session.save_state_snapshot(snapshot)
                elif plat in STORAGE_STATE_PLATFORMS:
                    # 微博登录态保存到加密 storage_state，下次打开浏览器直接恢复
                    # cookies（含域名作用域）+ localStorage；保存失败要提示，不能静默。
                    try:
                        from toolbox.login_state_store import save_state
                        state_saved = bool(save_state(plat, snapshot, expected_account=login_account))
                    except Exception:
                        state_saved = False
            except Exception as e:
                _info_box(QMessageBox.Critical, "保存失败", "登录信息未能保存，请检查本机存储后重试。"
                          if quick or use_icloud else f"Cookie 写入失败：\n{e}")
                return
            try:
                self._mark_relogged(plat)
                self._reload()
                self._notify()
            except Exception:
                if state_saved:
                    got_btn.setEnabled(False)
                    _info_box(QMessageBox.Warning, "登录状态未更新",
                              "已保存账号。请重新打开「账号与登录」查看登录状态。", on_ok=dlg.close)
                    return
            if not state_saved:
                _info_box(QMessageBox.Warning, "登录态快照未保存",
                          "登录 Cookie 已保存，但完整登录态快照未能保存；下次打开登录窗口可能需要重新登录。请保持窗口打开后重试。")
                return
            dlg.close()

        def save_now():
            if _inactive():
                return
            if managed_login:
                if state.get("saving") or state.get("reloading") or state["box_open"]:
                    return
                if quick:
                    confirmed = _capture_snapshot()
                    if not _captured_login(confirmed):
                        _info_box(QMessageBox.Information, "等待网页登录",
                                  "尚未确认本次登录，请在网页完成验证后再点「已获取」。")
                        return
                    state["confirmed"] = confirmed
                request = object()
                state["saving"] = state["save_request"] = request
                got_btn.setEnabled(False)
                reload_btn.setEnabled(False)
                cap_lbl.setText("正在读取本次登录信息…")
                state["capture_wake"].set()
                QTimer.singleShot(5000, lambda: _finish_save(request, None, timed_out=True))
                return
            capture_jar, _ = _capture_snapshot()
            if not capture_jar:
                _info_box(QMessageBox.Warning, "无 Cookie",
                          "尚未捕获到任何 Cookie，请先在页面完成登录")
                return
            if plat == "douyin":
                if probe["running"] or not _captured_login():
                    if not probe["running"]:
                        _remote_check(force=True)
                    _info_box(QMessageBox.Information, "登录状态待确认",
                              "抖音登录态尚未通过站内接口确认，请等待状态更新后再保存。")
                    return
                if _capture_signature() == _capture_signature_for_seed():
                    _info_box(QMessageBox.Information, "没有新的登录数据",
                              "当前登录状态与打开浏览器前相同，没有新的登录信息可保存；完成登录后重试。")
                    return
            if not _captured_login():
                # 只有用「没拿到登录态的捕获」覆盖「已存有效登录」时才确认；
                # 其余直接保存（旧版每次都弹「仍要保存吗」，且模态弹窗会卡死）
                stored = auth.load_cookies().get(plat, "")
                had_login = (any(k in stored for k in auth_keys) if auth_keys
                             else bool(stored.strip()))
                if had_login:
                    why = f"登录特征 {self_keys}" if auth_keys else "站内接口"
                    if need_remote:
                        why += "／站内接口"
                    _confirm_box(
                        "覆盖确认",
                        f"当前捕获 {len(capture_jar)} 个 Cookie，但未检测到登录态（{why}）。\n"
                        "保存会覆盖已存的有效登录，确定吗？",
                        _do_save)
                    return
            _do_save()

        if use_icloud or managed_login:
            dlg.finished.connect(_cleanup)
            self.finished.connect(dlg.reject)
        else:
            dlg.closeEvent = lambda ev: _cleanup()

        threading.Thread(target=worker, daemon=True).start()
        dlg.show()

    def _qr_login(self, plat):
        if plat in ("netease", "netease_playlist"):
            self._netease_qr(plat)
        elif plat == "bilibili":
            self._bilibili_qr()
        elif plat == "qq":
            self._qq_qr()
        elif plat == "kugou_lite":
            self._kugou_lite_qr()

    def _kugou_lite_qr(self):
        """酷狗概念版扫码登录：v2/qrcode 生成（官方 base64 图）→ 轮询 get_userinfo_qrcode。

        会话（token/userid）存 config/kugou_lite_session.json，登录后免扫码。
        """
        dlg, qr_label, status = self._qr_dialog("酷狗概念版扫码登录")

        def run():
            try:
                from music.scrapers.kugou_lite import KuGouLiteClient
                client = KuGouLiteClient()
                key, png = client.qr_create()
                self._show_qr_bytes(qr_label, png)
                post_to_main(status.setText, "请用酷狗概念版 App 扫码")
                while dlg.isVisible():
                    time.sleep(2)
                    r = client.qr_poll(key)
                    st = r.get("status")
                    if st == 4 and r.get("logged_in"):
                        post_to_main(self._on_qr_success, dlg,
                                    "酷狗概念版登录成功（会话已保存，下次免扫码）")
                        return
                    if st == 4:
                        post_to_main(status.setText, "已确认但未返回 token，请重试")
                        return
                    if st == 0:
                        post_to_main(status.setText, "二维码已失效，请重新登录")
                        return
                    if st == 2:
                        post_to_main(status.setText, "扫码成功，请在手机上确认")
                    elif r.get("message") and st != 1:
                        post_to_main(status.setText, f"{r['message']}")
            except Exception as e:
                post_to_main(status.setText, f"{e}")

        threading.Thread(target=run, daemon=True).start()

    def _kugou_app_qr(self):
        """酷狗主版 App 扫码：换取云歌单写入所需的 App 令牌。

        只把令牌存到独立的 App 会话文件，不改动统一登录里已保存的网页登录态。
        """
        dlg, qr_label, status = self._qr_dialog("酷狗 App 扫码登录")

        def run():
            try:
                from music import kugou_app_auth
                key, png = kugou_app_auth.qr_create()
                self._show_qr_bytes(qr_label, png)
                post_to_main(status.setText, "请用酷狗 App 扫码（用于云歌单写入，码会自动刷新）")
                while dlg.isVisible():
                    time.sleep(2)
                    result = kugou_app_auth.qr_poll(key)
                    state = result.get("status")
                    if state == 4 and result.get("logged_in"):
                        post_to_main(self._on_qr_success, dlg,
                                     "酷狗 App 登录成功，云歌单写入已就绪")
                        return
                    if state == 4:
                        post_to_main(status.setText, "已确认但未返回令牌，请重试")
                        return
                    if state == 0:
                        # 过期就自动换一张，不让用户抢时间
                        key, png = kugou_app_auth.qr_create()
                        post_to_main(self._show_qr_bytes, qr_label, png)
                        post_to_main(status.setText, "二维码已刷新，请用酷狗 App 重新扫码")
                        continue
                    if state == 2:
                        post_to_main(status.setText, "扫码成功，请在手机上确认")
                    else:
                        post_to_main(status.setText, result.get("message") or "等待扫码")
            except Exception as exc:  # noqa: BLE001 - 登录失败原因直接展示
                post_to_main(status.setText, f"{exc}")

        threading.Thread(target=run, daemon=True).start()

    def _kuwo_app_qr(self):
        """酷我 App 扫码：拿 uid + sid，供云歌单写入（pl.svc）使用。

        只写独立会话文件，不改动统一登录里的网页登录态。
        """
        dlg, qr_label, status = self._qr_dialog("酷我 App 扫码登录")

        def run():
            try:
                from music import kuwo_app_auth
                token, image = kuwo_app_auth.qr_create()
                self._show_qr_bytes(qr_label, image)
                post_to_main(status.setText, "请用酷我 App 扫码（用于歌单写入，码会自动刷新）")
                while dlg.isVisible():
                    time.sleep(2)
                    result = kuwo_app_auth.qr_poll(token)
                    state = result.get("status")
                    if state == "ok":
                        post_to_main(self._on_qr_success, dlg,
                                     "酷我 App 登录成功，歌单写入已就绪")
                        return
                    if state == "scanned":
                        post_to_main(status.setText, "扫码成功，请在手机上确认登录")
                    elif state == "expired":
                        token, image = kuwo_app_auth.qr_create()
                        post_to_main(self._show_qr_bytes, qr_label, image)
                        post_to_main(status.setText, "二维码已刷新，请用酷我 App 重新扫码")
                    elif state == "failed":
                        post_to_main(status.setText, result.get("message") or "扫码失败")
                        return
                    else:
                        post_to_main(status.setText, result.get("message") or "等待扫码")
            except Exception as exc:  # noqa: BLE001 - 登录失败原因直接展示
                post_to_main(status.setText, f"{exc}")

        threading.Thread(target=run, daemon=True).start()

    def _kugou_lite_claim_vip(self):
        """酷狗概念版领 VIP：广告播放上报（每次 +3 小时，每日 8 次上限）。

        无登录态时提示先扫码；领取结果弹窗展示。
        """
        try:
            from music.scrapers.kugou_lite import session_logged_in
            if not session_logged_in():
                QMessageBox.information(
                    self, "未登录", f"请先在酷狗概念版行点「{_QR_LOGIN_TEXT}」，登录后才能领取 VIP。")
                return
        except Exception as e:
            QMessageBox.critical(self, "错误", f"读取登录态失败：\n{e}")
            return

        def run():
            from music.scrapers.kugou_lite import KuGouLiteClient
            ok, msg = KuGouLiteClient().claim_vip()

            def done():
                QMessageBox.information(
                    self, "领取 VIP",
                    f"{'成功' if ok else '失败'} {msg}\n\n"
                    "概念版每天可领 8 次（每次 +3 小时），领满 24 小时即可当日无损下载。")
                self._reload()
            post_to_main(done)

        threading.Thread(target=run, daemon=True).start()

    def _qr_dialog(self, title):
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(360, 420)
        v = QVBoxLayout(dlg)
        v.addWidget(QLabel("请用手机 APP 扫码登录", styleSheet="font-weight: bold;"))
        qr_label = QLabel()
        qr_label.setFixedSize(280, 280)
        qr_label.setAlignment(Qt.AlignCenter)
        v.addWidget(qr_label, 0, Qt.AlignHCenter)
        status = QLabel("生成二维码中...")
        status.setStyleSheet("color: #eab308;")
        v.addWidget(status)
        dlg.show()
        return dlg, qr_label, status

    def _show_qr(self, qr_label, img):
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        self._show_qr_bytes(qr_label, buf.getvalue())

    def _show_qr_bytes(self, qr_label, data: bytes):
        qimg = QImage.fromData(data)
        pm = QPixmap.fromImage(qimg).scaled(280, 280, Qt.KeepAspectRatio, Qt.SmoothTransformation)

        def _set():
            try:
                qr_label.setPixmap(pm)
            except Exception:
                pass
        post_to_main(_set)

    def _qq_qr(self):
        """QQ音乐扫码登录：微信扫码 → wx_code → musicu.fcg LoginServer 换 musicid/musickey。

        ptlogin2 直连路线已被网关按 u1 参数封禁（403），微信扫码路线轮询走
        lp.open.weixin.qq.com（微信开放平台域名，无此限制）。
        """
        import requests
        login_account = self._login_account("qq")
        if login_account is None:
            return
        dlg, qr_label, status = self._qr_dialog("QQ音乐扫码登录")
        cancelled = threading.Event()
        dlg.finished.connect(lambda *_: cancelled.set())
        UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"}
        CONNECT = "https://open.weixin.qq.com/connect/qrconnect"
        POLL = "https://lp.open.weixin.qq.com/connect/l/qrconnect"

        def run():
            try:
                s = requests.Session()
                s.headers.update(UA)
                r = s.get(CONNECT, params={
                    "appid": "wx48db31d50e334801",
                    "redirect_uri": "https://y.qq.com/portal/wx_redirect.html?login_type=2&surl=https://y.qq.com/",
                    "response_type": "code", "scope": "snsapi_login", "state": "STATE",
                    "href": "https://y.qq.com/mediastyle/music_v17/src/css/popup_wechat.css#wechat_redirect",
                }, timeout=20)
                m = re.search(r"uuid=(.+?)\"", r.text)
                if not m:
                    post_to_main(status.setText, "生成二维码失败")
                    return
                uuid = m.group(1)
                img = s.get(f"https://open.weixin.qq.com/connect/qrcode/{uuid}",
                            headers={"Referer": CONNECT}, timeout=20)
                if not img.content:
                    post_to_main(status.setText, "二维码图片获取失败")
                    return
                self._show_qr_bytes(qr_label, img.content)
                post_to_main(status.setText, "请用微信扫码（QQ音乐登录）")
                while dlg.isVisible():
                    p = s.get(POLL, params={"uuid": uuid, "_": int(time.time() * 1000)},
                              headers={"Referer": "https://open.weixin.qq.com/"}, timeout=35)
                    m_err = re.search(r"window\.wx_errcode=(\d+);", p.text)
                    m_code = re.search(r"window\.wx_code='([^']*)';", p.text)
                    err = m_err.group(1) if m_err else ""
                    if err == "405" and m_code and m_code.group(1):
                        cookie_str = self._qq_exchange_wxcode(s, m_code.group(1))
                        if not cookie_str:
                            post_to_main(status.setText, "获取登录凭据失败，请重试")
                            return
                        if cancelled.is_set() or self._display_closed:
                            return
                        auth.set_cookie("qq", cookie_str, expected_account=login_account)
                        self._mark_relogged("qq")
                        post_to_main(self._on_qr_success, dlg, "QQ音乐登录成功，Cookie 已保存")
                        return
                    elif err == "404":
                        post_to_main(status.setText, "扫码成功，请在手机上确认")
                    elif err == "403":
                        post_to_main(status.setText, "二维码已失效，请重新登录")
                        return
                    elif err == "408":
                        post_to_main(status.setText, "等待扫码...")
                    time.sleep(2)
            except Exception as e:
                post_to_main(status.setText, f"{e}")

        threading.Thread(target=run, daemon=True).start()

    @staticmethod
    def _qq_exchange_wxcode(session, wx_code: str) -> str:
        """wx_code → musicid/musickey → 拼成 Cookie 串；失败返回空。"""
        body = {
            "comm": {"cv": 13020508, "v": 13020508, "ct": "11", "tmeAppID": "qqmusic",
                     "format": "json", "inCharset": "utf-8", "outCharset": "utf-8",
                     "uid": "0", "tmeLoginType": "1"},
            "music.login.LoginServer.Login": {
                "module": "music.login.LoginServer", "method": "Login",
                "param": {"code": wx_code, "strAppid": "wx48db31d50e334801"},
            },
        }
        r = session.post("https://u.y.qq.com/cgi-bin/musicu.fcg", json=body,
                         headers={"Referer": "https://y.qq.com/"}, timeout=20)
        login = (r.json() or {}).get("music.login.LoginServer.Login") or {}
        if login.get("code") not in (0, None):
            return ""
        user = login.get("data") or {}
        musicid = str(user.get("str_musicid") or user.get("musicid") or user.get("uin") or "")
        musickey = user.get("musickey") or user.get("music_key") or ""
        if not musicid or not musickey:
            return ""
        # 微信登录的账号日后问不到昵称（musicu 用户接口恒 500003），登录这一刻存下来
        nick = (user.get("nick") or user.get("nickname") or user.get("str_nick")
                or user.get("name") or "")
        _save_nick("qq", musicid, nick)
        return (f"uin={musicid}; qqmusic_key={musickey}; qm_keyst={musickey}; "
                f"tmeLoginType=1; wxuin={musicid};")

    def _netease_qr(self, slot: str = "netease"):
        """网易云扫码登录；slot 区分会员下载账号与歌单创建账号。"""
        from netease.music_api import QRLoginManager
        login_account = self._login_account(slot)
        if login_account is None:
            return

        playlist = slot == "netease_playlist"
        title = "网易云歌单账号扫码登录" if playlist else "网易云扫码登录"
        saved = ("网易云歌单账号登录成功，Cookie 已保存（建歌单使用这个账号）"
                 if playlist else "网易云登录成功，Cookie 已保存（下载 / 采集使用）")
        dlg, qr_label, status = self._qr_dialog(title)
        cancelled = threading.Event()
        dlg.finished.connect(lambda *_: cancelled.set())

        def run():
            try:
                manager = QRLoginManager()
                unikey = manager.generate_qr_key()
                if not unikey:
                    post_to_main(status.setText, "生成二维码失败")
                    return
                import qrcode
                qr = qrcode.QRCode(border=1)
                qr.add_data(f"https://music.163.com/login?codekey={unikey}")
                qr.make(fit=True)
                img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
                self._show_qr(qr_label, img)
                post_to_main(status.setText, "请用网易云音乐 APP 扫码")
                while dlg.isVisible():
                    time.sleep(2)
                    code, cookies = manager.check_qr_login(unikey)
                    if code == 803:
                        cookie_str = f"MUSIC_U={cookies.get('MUSIC_U', '')};os=pc;appver=8.9.70;"
                        if cancelled.is_set() or self._display_closed:
                            return
                        auth.set_cookie(slot, cookie_str, expected_account=login_account)
                        self._mark_relogged(slot)
                        post_to_main(self._on_qr_success, dlg, saved)
                        return
                    elif code == 801:
                        post_to_main(status.setText, "等待扫码...")
                    elif code == 802:
                        post_to_main(status.setText, "扫码成功，请在手机上确认")
                    else:
                        post_to_main(status.setText, f"登录失败，错误码 {code}")
            except Exception as e:
                post_to_main(status.setText, f"{e}")

        threading.Thread(target=run, daemon=True).start()

    def _bilibili_qr(self):
        import qrcode
        import requests
        login_account = self._login_account("bilibili")
        if login_account is None:
            return
        dlg, qr_label, status = self._qr_dialog("B站扫码登录")
        cancelled = threading.Event()
        dlg.finished.connect(lambda *_: cancelled.set())
        UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"}
        GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
        POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key={}"

        def run():
            try:
                s = requests.Session()
                d = s.get(GEN, headers=UA, timeout=15).json()
                if d.get("code") != 0:
                    post_to_main(status.setText, "生成二维码失败")
                    return
                url, key = d["data"]["url"], d["data"]["qrcode_key"]
                qr = qrcode.QRCode(border=1)
                qr.add_data(url)
                qr.make(fit=True)
                img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
                self._show_qr(qr_label, img)
                post_to_main(status.setText, "请用哔哩哔哩 APP 扫码")
                while dlg.isVisible():
                    time.sleep(2)
                    pd = s.get(POLL.format(key), headers=UA, timeout=15).json().get("data", {})
                    code = pd.get("code")
                    if code == 0:
                        cookies = dict(s.cookies)
                        if "SESSDATA" not in cookies:
                            u = pd.get("url") or ""
                            if u:
                                s.get(u, headers=UA, timeout=15)
                                cookies = dict(s.cookies)
                        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
                        if cancelled.is_set() or self._display_closed:
                            return
                        auth.set_cookie("bilibili", cookie_str, expected_account=login_account)
                        self._mark_relogged("bilibili")
                        post_to_main(self._on_qr_success, dlg, "B站登录成功，Cookie 已保存")
                        return
                    elif code == 86101:
                        post_to_main(status.setText, "等待扫码...")
                    elif code == 86090:
                        post_to_main(status.setText, "扫码成功，请在手机上确认")
                    elif code == 86038:
                        post_to_main(status.setText, "二维码已失效，请重新登录")
                        return
                    else:
                        post_to_main(status.setText, f"登录失败，错误码 {code}")
            except Exception as e:
                post_to_main(status.setText, f"{e}")

        threading.Thread(target=run, daemon=True).start()

    def _on_qr_success(self, dlg, msg):
        try:
            dlg.close()
        except Exception:
            pass
        self._reload()
        self._notify()
        QMessageBox.information(self, "登录成功", msg)

    def _notify(self):
        if self.on_changed:
            self.on_changed()


class _TcdocOpenApiDialog(QDialog):
    """腾讯文档官方 OpenAPI 三个 ID 的统一管理入口。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("腾讯文档 OpenAPI")
        self.setMinimumWidth(460)
        from toolbox.tcdoc import openapi
        self._openapi = openapi

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        form_panel = QFrame()
        form_panel.setObjectName("tcdocOpenApiForm")
        form_panel.setProperty("variant", "card")
        form = QVBoxLayout(form_panel)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)
        hint = QLabel("Client-Id / Access-Token / Open-Id 加密保存在本机。")
        hint.setWordWrap(True)
        form.addWidget(hint)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.client_id = QLineEdit()
        self.client_id.setPlaceholderText("Client-Id / APPid")
        self.access_token = QLineEdit()
        self.access_token.setPlaceholderText("Access-Token")
        self.access_token.setEchoMode(QLineEdit.Password)
        self.open_id = QLineEdit()
        self.open_id.setPlaceholderText("Open-Id")
        show = QCheckBox("显示 Token")
        show.toggled.connect(
            lambda on: self.access_token.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password))
        grid.addWidget(QLabel("Client-Id"), 0, 0)
        grid.addWidget(self.client_id, 0, 1)
        grid.addWidget(QLabel("Access-Token"), 1, 0)
        grid.addWidget(self.access_token, 1, 1)
        grid.addWidget(show, 1, 2)
        grid.addWidget(QLabel("Open-Id"), 2, 0)
        grid.addWidget(self.open_id, 2, 1)
        grid.setColumnStretch(1, 1)
        form.addLayout(grid)

        self.status = AutoHideLabel("")
        self.status.setProperty("role", "caption")
        self.status.setWordWrap(True)
        form.addWidget(self.status)
        v.addWidget(form_panel, 1)

        footer_panel = QFrame()
        footer_panel.setObjectName("tcdocOpenApiActions")
        footer_panel.setProperty("variant", "toolbar")
        row = QHBoxLayout(footer_panel)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(8)
        save = QPushButton("保存")
        save.setProperty("variant", "primary")
        save.clicked.connect(self._save)
        clear = QPushButton("清除")
        clear.setProperty("variant", "danger")
        clear.clicked.connect(self._clear)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(save)
        row.addWidget(clear)
        row.addStretch(1)
        row.addWidget(close)
        v.addWidget(footer_panel)

        self._fill()

    def _fill(self):
        try:
            creds = self._openapi.load_credentials()
        except Exception:
            creds = {}
        self.client_id.setText(str(creds.get("client_id") or ""))
        self.access_token.setText(str(creds.get("access_token") or ""))
        self.open_id.setText(str(creds.get("open_id") or ""))
        self.status.setText("已保存" if creds.get("access_token") else "未保存")

    def _save(self):
        client_id = self.client_id.text().strip()
        token = self.access_token.text().strip()
        open_id = self.open_id.text().strip()
        if not (client_id and token and open_id):
            QMessageBox.warning(self, "信息不完整", "请填写 Client-Id、Access-Token、Open-Id")
            return
        try:
            self._openapi.save_credentials(client_id, token, open_id)
        except Exception as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.status.setText("已保存")
        QMessageBox.information(self, "已保存", "OpenAPI 凭证已加密保存到本机")

    def _clear(self):
        if QMessageBox.question(
                self, "清除", "确认清除本机保存的 OpenAPI 凭证？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            self._openapi.clear_credentials()
        except Exception as exc:
            QMessageBox.warning(self, "清除失败", str(exc))
            return
        self._fill()


class _GitHubTokenDialog(QDialog):
    """GitHub Token 的统一管理入口。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("GitHub 账户")
        self.setMinimumWidth(460)
        from toolbox.webwiki import auth as github_auth, credentials as github_creds
        self._auth = github_auth
        self._creds = github_creds

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)
        form_panel = QFrame()
        form_panel.setObjectName("githubTokenForm")
        form_panel.setProperty("variant", "card")
        form = QVBoxLayout(form_panel)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(8)
        hint = QLabel("Token 仅保存在本机加密存储。")
        hint.setWordWrap(True)
        form.addWidget(hint)

        self.status = AutoHideLabel("")
        self.status.setProperty("role", "caption")
        self.status.setWordWrap(True)
        form.addWidget(self.status)

        self.token_edit = QLineEdit()
        self.token_edit.setPlaceholderText("Personal Access Token（ghp_… / github_pat_…）")
        self.token_edit.setEchoMode(QLineEdit.Password)
        form.addWidget(self.token_edit)
        show = QCheckBox("显示 Token")
        show.toggled.connect(
            lambda on: self.token_edit.setEchoMode(
                QLineEdit.Normal if on else QLineEdit.Password))
        form.addWidget(show)
        v.addWidget(form_panel, 1)

        footer_panel = QFrame()
        footer_panel.setObjectName("githubTokenActions")
        footer_panel.setProperty("variant", "toolbar")
        row = QHBoxLayout(footer_panel)
        row.setContentsMargins(12, 10, 12, 10)
        row.setSpacing(8)
        detect = QPushButton("识别本机账户")
        detect.clicked.connect(self._detect)
        save = QPushButton("保存")
        save.setProperty("variant", "primary")
        save.clicked.connect(self._save)
        clear = QPushButton("清除")
        clear.setProperty("variant", "danger")
        clear.clicked.connect(self._clear)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(detect)
        row.addWidget(save)
        row.addWidget(clear)
        row.addStretch(1)
        row.addWidget(close)
        v.addWidget(footer_panel)
        self._fill()

    def _fill(self):
        data = self._creds.load()
        token = str(data.get("token") or "")
        login = str(data.get("login") or "")
        if token:
            self.status.setText(f"已登录 @{login}" if login else "已登录")
        else:
            self.status.setText("未登录")
        self.token_edit.clear()

    def _detect(self):
        self.status.setText("正在识别本机 Git 凭据…")

        def done(result, err):
            data = result or {}
            if err:
                self.status.setText(f"识别失败：{err}")
                return
            login = str(data.get("login") or "")
            if data.get("token"):
                self.token_edit.setText(str(data["token"]))
                self.status.setText(
                    f"检测到 @{login}，点保存完成登录" if login
                    else "检测到本机账户，点保存完成登录")
            elif login:
                self.status.setText(f"检测到用户名 @{login}，但凭据不可用")
            else:
                self.status.setText("未检测到本机 GitHub 凭据")

        run_bg(self._auth.detect_local_account, done)

    def _save(self):
        token = self.token_edit.text().strip()
        if not token:
            QMessageBox.warning(self, "缺少 Token", "请填写 Personal Access Token")
            return
        self.status.setText("正在验证 Token…")

        def done(user, err):
            if err:
                self.status.setText(str(err))
                return
            login = str((user or {}).get("login") or "")
            self.status.setText(f"已登录 @{login}" if login else "已登录")
            self.token_edit.clear()

        run_bg(lambda: self._auth.login_with_token(token), done)

    def _clear(self):
        if QMessageBox.question(
                self, "清除", "确认清除本机保存的 GitHub 登录状态？",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            self._creds.clear()
        except Exception as exc:
            QMessageBox.warning(self, "清除失败", str(exc))
            return
        self._fill()
        self.status.setText("已清除")

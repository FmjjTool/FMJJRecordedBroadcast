"""合并页容器：把多个独立页面收进同一个导航入口，内部用页签切换。

子页仍是原来的 BasePage 实例，业务逻辑不动；容器只负责：
- 页签按需加载（首个 tab 在打开容器时加载，其余首次切到才构造）
- 页签切换时转发 on_show / on_hide
- 窗口级钩子（退出、主题、工作目录、回车、拖放）转发给已加载子页
"""

from PySide6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from gui_qt.pages.base import BasePage
from gui_qt.pages.netease import NeteasePage


class TabbedPage(BasePage):
    """带页签的页面容器。

    tabs: [(页签标题, 页面类), ...]
    lazy: True 时除当前页外，其余页面在首次切到该页签时才构造。
    """

    def __init__(self, app, tabs, lazy=False):
        super().__init__(app)
        self._app = app
        self._lazy = lazy
        self._factories = []
        self._hosts = []
        self._pages = []
        self._child_states = {}
        self._current_index = -1
        self._current = None
        self._page_visible = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        for title, page_cls in tabs:
            host = QWidget()
            host_layout = QVBoxLayout(host)
            host_layout.setContentsMargins(0, 0, 0, 0)
            self.tabs.addTab(host, title)
            self._hosts.append(host)
            self._factories.append(page_cls)
            if lazy:
                self._pages.append(None)
            else:
                page = page_cls(app)
                host_layout.addWidget(page)
                self._pages.append(page)

        if not lazy and self._pages:
            self._current_index = 0
            self._current = self._pages[0]
        self.tabs.currentChanged.connect(self._on_tab_changed)

    # ==================== 内部工具 ====================

    @staticmethod
    def _call(page, name, *args):
        fn = getattr(page, name, None)
        if fn is None:
            return
        try:
            fn(*args)
        except Exception:
            pass

    def _ensure_page(self, index):
        if index < 0 or index >= len(self._factories):
            return None
        page = self._pages[index]
        if page is None:
            page = self._factories[index](self._app)
            self._pages[index] = page
            self._hosts[index].layout().addWidget(page)
            from gui_qt.page_lifecycle import restore_page_state
            restore_page_state(page, self._child_states.pop(("_pages", index), None))
            from gui_qt import common, theme
            common.bind_checkbox_toasts(page)
            theme.adapt(page)
            page.on_hide()
        return page

    def preload_tasks(self):
        return tuple(lambda i=i: self._ensure_page(i) for i in range(len(self._factories)))

    def _on_tab_changed(self, index):
        if index == self._current_index:
            return
        if self._current is not None:
            self._call(self._current, "on_hide")
        page = self._ensure_page(index)
        self._current_index = index
        self._current = page
        if page is not None and self._page_visible:
            page._ever_shown = True
            self._call(page, "on_show")

    # ==================== 页面钩子转发 ====================

    def on_show(self):
        self._page_visible = True
        page = self._ensure_page(self.tabs.currentIndex())
        self._current_index = self.tabs.currentIndex()
        self._current = page
        if page is not None:
            page._ever_shown = True
        self._call(page, "on_show")

    def saved_child_states(self):
        return self._child_states

    def restore_child_state(self, path, state):
        self._child_states[path] = state

    def release_view_resources(self):
        for page in self._pages:
            if page is not None:
                self._call(page, "release_view_resources")

    def on_hide(self):
        self._page_visible = False
        for page in self._pages:
            if page is not None:
                self._call(page, "on_hide")

    def shutdown(self):
        for page in self._pages:
            if page is not None:
                self._call(page, "shutdown")

    def on_dir_changed(self, work_dir):
        for page in self._pages:
            if page is not None:
                self._call(page, "on_dir_changed", work_dir)

    def on_theme_changed(self):
        for page in self._pages:
            if page is not None:
                self._call(page, "on_theme_changed")

    def on_return_press(self):
        self._call(self._current, "on_return_press")

    # ==================== 拖放 ====================

    def _drop_target(self, name):
        """优先当前页；当前页不支持时退回第一个支持该钩子的已加载子页。"""
        if self._current is not None and hasattr(self._current, name):
            return self._current
        for page in self._pages:
            if page is not None and hasattr(page, name):
                return page
        return None

    def add_dropped_files(self, files):
        target = self._drop_target("add_dropped_files")
        if target is not None:
            self._call(target, "add_dropped_files", files)

    def add_dropped_folder(self, path):
        target = self._drop_target("add_dropped_folder")
        if target is not None:
            self._call(target, "add_dropped_folder", path)


class InfoToolsPage(TabbedPage):
    """信息工具：原侧栏独立信息页合并为一个页签容器。

    页签：视频评论 / B站资源 / 公众号文章 / 抖音表情 / 乐迷团统计。
    """

    TAB_KEYS = [
        "video_comments",
        "bili_resource",
        "wechat_article",
        "douyin_emoji",
        "netease_fans",
    ]

    def __init__(self, app):
        from gui_qt.page_index import page_meta
        from gui_qt.pages.bili_resource import BiliResourcePage
        from gui_qt.pages.douyin_emoji_page import DouyinEmojiPage
        from gui_qt.pages.netease_fans import NeteaseFansPage
        from gui_qt.pages.video_comments import VideoCommentsPage
        from gui_qt.pages.wechat_article import WechatArticlePage
        super().__init__(app, [
            (page_meta("video_comments").title, VideoCommentsPage),
            (page_meta("bili_resource").title, BiliResourcePage),
            (page_meta("wechat_article").title, WechatArticlePage),
            (page_meta("douyin_emoji").title, DouyinEmojiPage),
            (page_meta("netease_fans").title, NeteaseFansPage),
        ], lazy=True)
        self._tab_index = {key: i for i, key in enumerate(self.TAB_KEYS)}

    def open_tab(self, key):
        """按页面 key 切到对应页签（首页快捷卡片用）。"""
        index = self._tab_index.get(key)
        if index is not None:
            self.tabs.setCurrentIndex(index)


class MusicSearchDownloadPage(NeteasePage):
    """音乐搜索下载：单页统一入口。

    「音乐信息获取」与「音乐下载」已合并为一页：平台下拉里的「五平台对比」
    把五个平台的结果并进同一张表，勾选后直接下载或导出，不再分两个页签。
    """

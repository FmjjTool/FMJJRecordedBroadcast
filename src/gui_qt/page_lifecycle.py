"""页面挂载、会话状态与回收；后台任务的寿命独立于导航。"""

import copy
import gc
import logging
import threading
import time
from enum import Enum

from PySide6.QtCore import QObject, QThread, QTimer, Qt
from PySide6.QtWidgets import (
    QAbstractButton, QComboBox, QDoubleSpinBox, QLineEdit, QPlainTextEdit,
    QSlider, QSpinBox, QSplitter, QTabWidget, QTextEdit, QWidget, QListWidget,
)
from shiboken6 import isValid

from gui_qt import common


class PagePolicy(Enum):
    DEMAND = "按需"
    PROTECTED = "保重"
    CORE = "底层"


PROTECTED_PAGES = frozenset({"douyin_danmaku", "test_page", "bili_danmaku", "localwiki"})


def page_policy(key):
    return PagePolicy.PROTECTED if key in PROTECTED_PAGES else PagePolicy.DEMAND


def _named_widgets(page):
    """以页面属性名定位输入控件，避免重建后 QObject 地址/子树序号变化。"""
    seen = set()

    def walk(value, path):
        if id(value) in seen:
            return
        if isinstance(value, QWidget):
            seen.add(id(value))
            yield path, value
        elif isinstance(value, dict):
            seen.add(id(value))
            for key, item in value.items():
                yield from walk(item, path + (key,))
        elif isinstance(value, (list, tuple)):
            seen.add(id(value))
            for i, item in enumerate(value):
                yield from walk(item, path + (i,))

    for name, value in vars(page).items():
        yield from walk(value, (name,))


def capture_page_state(page, _seen=None):
    """只保留输入和显式业务数据，不复制线程、控件、预览或图片缓存。"""
    _seen = set() if _seen is None else _seen
    _seen.add(id(page))
    page.prepare_session_state()
    data = {}
    for name in page.SESSION_FIELDS:
        if hasattr(page, name):
            data[name] = copy.deepcopy(getattr(page, name))
    inputs = {}
    for path, w in _named_widgets(page):
        if not isValid(w):
            continue
        if isinstance(w, QLineEdit):
            # 登录凭据只由现有凭据管理器恢复，不另存一份到会话快照。
            if w.echoMode() == QLineEdit.Normal:
                inputs[path] = ("text", w.text())
        elif isinstance(w, (QPlainTextEdit, QTextEdit)) and not w.isReadOnly():
            inputs[path] = ("text", w.toPlainText())
        elif isinstance(w, QComboBox):
            inputs[path] = ("combo", (w.currentData(), w.currentText(), w.currentIndex()))
        elif isinstance(w, QAbstractButton) and w.isCheckable():
            inputs[path] = ("check", w.isChecked())
        elif isinstance(w, (QSpinBox, QDoubleSpinBox, QSlider)):
            inputs[path] = ("value", w.value())
        elif isinstance(w, QTabWidget):
            inputs[path] = ("tab", w.currentIndex())
        elif isinstance(w, QSplitter):
            inputs[path] = ("split", w.sizes())
        elif isinstance(w, QListWidget):
            inputs[path] = ("list", [(w.item(i).text(), w.item(i).checkState(),
                                      w.item(i).isSelected()) for i in range(w.count())])
    children = dict(page.saved_child_states())
    from gui_qt.pages.base import BasePage
    for path, child in _named_widgets(page):
        if isinstance(child, BasePage) and id(child) not in _seen:
            children[path] = capture_page_state(child, _seen)
    return {"data": data, "inputs": inputs, "children": children}


def restore_page_state(page, state):
    if not state:
        return
    for name, value in state.get("data", {}).items():
        setattr(page, name, copy.deepcopy(value))
    page.restore_session_data()
    # 控件信号保持屏蔽：会话恢复不触发保存配置、采集或预览。
    widgets = dict(_named_widgets(page))
    for path, (kind, value) in state.get("inputs", {}).items():
        w = widgets.get(path)
        if w is None or not isValid(w):
            continue
        blocked = w.blockSignals(True)
        try:
            if kind == "text":
                (w.setText if isinstance(w, QLineEdit) else w.setPlainText)(value)
            elif kind == "check":
                w.setChecked(value)
            elif kind == "value":
                w.setValue(value)
            elif kind == "combo":
                data, text, old_index = value
                index = w.findData(data) if data is not None else -1
                if index < 0:
                    index = w.findText(text)
                if index >= 0:
                    w.setCurrentIndex(index)
                elif w.isEditable():
                    w.setEditText(text)
            elif kind == "tab" and 0 <= value < w.count():
                w.setCurrentIndex(value)
            elif kind == "split":
                w.setSizes(value)
            elif kind == "list":
                by_text = {text: (check, selected) for text, check, selected in value}
                for i in range(w.count()):
                    item = w.item(i)
                    if item.text() in by_text:
                        check, selected = by_text[item.text()]
                        if item.flags() & Qt.ItemIsUserCheckable:
                            item.setCheckState(check)
                        item.setSelected(selected)
        finally:
            w.blockSignals(blocked)
    for path, child_state in state.get("children", {}).items():
        child = widgets.get(path)
        if child is not None:
            restore_page_state(child, child_state)
        else:
            page.restore_child_state(path, child_state)
    page.session_restored()


class PageLifecycleManager(QObject):
    """切页保留实例和输入；空闲超时或内存压力卸载并重置为初始；程序退出时统一收尾。"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.states = {}
        self.retained = {}
        self._closed = False
        self._reaper = QTimer(self)
        self._reaper.setInterval(5000)
        self._reaper.timeout.connect(self.reap)
        self.memory_pressure = False
        self.memory_rss = None
        self.memory_limit_mb = 0
        self.page_unload_minutes = 0
        self.unload_on_memory_pressure = False
        self._last_release = {}
        self._last_left = {}
        try:
            from toolbox.config_manager import get_memory_limit_mb, get_page_lifecycle_settings
            limit = get_memory_limit_mb()
            self.set_memory_limit(limit)
            minutes, unload = get_page_lifecycle_settings()
            self.set_page_lifecycle_settings(minutes, unload)
        except Exception:
            logging.getLogger(__name__).exception("页面回收配置不可用，未开启自动回收/卸载")

    def set_memory_limit(self, limit_mb):
        """仅调整当前桌面进程策略；不写配置、不终止任务、不修剪工作集。"""
        if type(limit_mb) is not int or not 0 <= limit_mb <= 131072:
            raise ValueError("invalid_memory_limit")
        self.memory_limit_mb = limit_mb
        self.memory_pressure = False
        self._last_release.clear()
        self._sync_reaper()

    def set_page_lifecycle_settings(self, minutes, unload_on_pressure):
        """Apply idle unload policy for this desktop process only."""
        if type(minutes) is not int or not 0 <= minutes <= 1440:
            raise ValueError("invalid_page_unload_minutes")
        if type(unload_on_pressure) is not bool:
            raise ValueError("invalid_unload_on_pressure")
        self.page_unload_minutes = minutes
        self.unload_on_memory_pressure = unload_on_pressure
        self._sync_reaper()

    def _sync_reaper(self):
        active = bool(self.page_unload_minutes or self.memory_limit_mb)
        if active and not self._closed:
            self._reaper.start()
        else:
            self._reaper.stop()

    @staticmethod
    def _page_tree(page):
        from gui_qt.pages.base import BasePage
        pages, seen = [], set()

        def visit(p):
            if id(p) in seen:
                return
            seen.add(id(p))
            pages.append(p)
            # B站资源等聚合页的逻辑宿主不一定有 Qt parent。
            children = p.findChildren(BasePage)
            children.extend(w for _path, w in _named_widgets(p) if isinstance(w, BasePage))
            for child in children:
                visit(child)

        visit(page)
        return pages

    def _busy(self, page):
        try:
            for child in self._page_tree(page):
                if (common.TASKS.has_owner(child) or child.has_active_tasks()
                        or child.has_critical_services() or child.preload_is_pending()):
                    return True
                # 包含属性集合中的独立线程；未知状态按忙处理，不尝试 stop/cancel。
                threads = child.findChildren(QThread)
                pending, seen = list(vars(child).values()), set()
                while pending:
                    value = pending.pop()
                    if id(value) in seen:
                        continue
                    seen.add(id(value))
                    if len(seen) > 4096:
                        return True
                    if isinstance(value, QThread):
                        threads.append(value)
                    elif isinstance(value, threading.Thread) and value.is_alive():
                        return True
                    elif type(value) in (tuple, list, set, frozenset):
                        pending.extend(value)
                    elif type(value) is dict:
                        pending.extend(value.values())
                if any(isValid(t) and t.isRunning() for t in threads):
                    return True
                if any(t.isActive() and t.isSingleShot() for t in child.findChildren(QTimer)):
                    return True
            return False
        except Exception:
            logging.getLogger(__name__).exception("页面空闲状态未知，跳过回收")
            return True

    def take(self, key):
        self._last_left.pop(key, None)
        return self.retained.pop(key, None)

    def leave(self, key, page):
        page.on_hide()
        page.hide()
        self._last_left[key] = time.monotonic()
        for child in self._page_tree(page):
            self._last_release.pop(id(child), None)

    def _safe_to_reclaim(self):
        from PySide6.QtWidgets import QApplication
        # 无法证明独立窗口的依赖归属时不清；主窗口最小化也保留当前逻辑页。
        if any(w.isVisible() and w is not self.app for w in QApplication.topLevelWidgets()):
            return False
        return not common.TASKS.active()

    def _idle_pages(self, *, deadline=None, include_never_left=False):
        pages = dict(getattr(self.app, "pages", {}))
        current_key = getattr(self.app, "current_page", None)
        stack = getattr(self.app, "stack", None)
        current = stack.currentWidget() if stack is not None else pages.get(current_key)
        preloader = getattr(self.app, "page_preloader", None)
        pending_keys = {key for key, _callback in preloader.queue} if preloader is not None else set()
        now = time.monotonic()
        rows = []
        for key, page in pages.items():
            if key == current_key or page is current or key in pending_keys:
                continue
            last = self._last_left.get(key)
            if last is None:
                if not include_never_left:
                    continue
                last = -1.0
            if deadline is not None and last >= 0 and now - last < deadline:
                continue
            if page_policy(key) == PagePolicy.PROTECTED or page.isVisible() or self._busy(page):
                continue
            rows.append((last, key, page))
        rows.sort(key=lambda row: row[0])
        return rows

    def _release_idle_caches(self):
        pages = dict(getattr(self.app, "pages", {}))
        current = pages.get(getattr(self.app, "current_page", None))
        stack = getattr(self.app, "stack", None)
        current = stack.currentWidget() if stack is not None else current
        current_tree = set(self._page_tree(current)) if current is not None and hasattr(current, "SESSION_FIELDS") else {current}
        preloader = getattr(self.app, "page_preloader", None)
        pending_keys = {key for key, _callback in preloader.queue} if preloader is not None else set()
        now, released, visited = time.monotonic(), [], set()
        for key, page in pages.items():
            if key in pending_keys or page_policy(key) == PagePolicy.PROTECTED or self._busy(page):
                continue
            for child in self._page_tree(page):
                if (id(child) in visited or child in current_tree or child.isVisible()
                        or now - self._last_release.get(id(child), -60) < 30):
                    continue
                visited.add(id(child))
                self._last_release[id(child)] = now
                if child.release_idle_memory():
                    released.append(key)
        return released

    def _dispose_page(self, key, page):
        tree = list(self._page_tree(page))
        try:
            page.shutdown()
        except Exception:
            logging.getLogger(__name__).exception("空闲页退出任务失败，仍继续释放界面: %s", key)
        for child in tree:
            try:
                child._disposed = True
                child.on_unload()
            except Exception:
                logging.getLogger(__name__).exception("空闲页卸载钩子失败: %s", key)
        stack = getattr(self.app, "stack", None)
        if stack is not None:
            try:
                stack.removeWidget(page)
            except Exception:
                logging.getLogger(__name__).exception("空闲页移除失败: %s", key)
        pages = getattr(self.app, "pages", None)
        if isinstance(pages, dict) and pages.get(key) is page:
            pages.pop(key, None)
        self._last_left.pop(key, None)
        self.states.pop(key, None)
        for child in tree:
            self._last_release.pop(id(child), None)
        page.deleteLater()
        logging.getLogger(__name__).info("空闲页已卸载: %s", key)

    def _unload_expired_pages(self):
        if not self.page_unload_minutes:
            return
        deadline = self.page_unload_minutes * 60
        count = 0
        for _last, key, page in self._idle_pages(deadline=deadline):
            self._dispose_page(key, page)
            count += 1
            if count >= 2:
                break
        if count:
            gc.collect(1)
            logging.getLogger(__name__).info("离开超时卸载空闲页: %d 个", count)

    def _unload_pages_for_memory(self):
        from toolbox.performance import process_memory
        rows = self._idle_pages(include_never_left=True)
        if not rows:
            return
        limit = self.memory_limit_mb * 1024 * 1024
        deadline = time.monotonic() + 0.25
        removed = []
        for _last, key, page in rows[:3]:
            self._dispose_page(key, page)
            removed.append(key)
            gc.collect(1)
            rss = process_memory().get("rss")
            if type(rss) is int and rss < limit:
                break
            if time.monotonic() >= deadline:
                break
        if removed:
            logging.getLogger(__name__).info("内存压力卸载空闲页: %s", ", ".join(removed))

    def reap(self):
        """超时/内存压力卸载空闲页；当前页、任务和未保存输入不清理。"""
        if self._closed:
            self.memory_pressure = False
            return
        try:
            if not self._safe_to_reclaim():
                return
            self._unload_expired_pages()
            if not self.memory_limit_mb:
                self.memory_pressure = False
                return
            from toolbox.performance import process_memory
            rss = process_memory().get("rss")
            self.memory_rss = rss if type(rss) is int and rss >= 0 else None
            self.memory_pressure = self.memory_rss is not None and rss >= self.memory_limit_mb * 1024 * 1024
            if not self.memory_pressure:
                return
            released = self._release_idle_caches()
            if released:
                gc.collect(1)
                logging.getLogger(__name__).info("内存软线回收隐藏页缓存: %s", ", ".join(dict.fromkeys(released)))
            if self.unload_on_memory_pressure:
                self._unload_pages_for_memory()
        except Exception:
            # 采样或审核失败不授权任何强制回收，下一轮可重新检查。
            logging.getLogger(__name__).exception("内存空闲回收失败，保留页面与任务")

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self._reaper.stop()
        pages = {id(p): p for p in (*self.app.pages.values(), *self.retained.values())}
        for page in pages.values():
            try:
                page.shutdown()
                for child in self._page_tree(page):
                    child._disposed = True
                    child.on_unload()
            except Exception:
                logging.getLogger(__name__).exception("后台页面退出失败")
        self.retained.clear()
        self.states.clear()
        self._last_left.clear()
        self._last_release.clear()

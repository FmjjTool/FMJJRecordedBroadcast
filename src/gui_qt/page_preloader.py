"""首页显示后分步创建页面；每步让出事件循环，控件始终在主线程创建。"""

from collections import deque
import logging
import time

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication
from gui_qt.common import run_bg


class PagePreloader(QObject):
    _IDLE_MS = 350
    _INPUT_EVENTS = frozenset((
        QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
        QEvent.MouseButtonDblClick, QEvent.MouseMove, QEvent.Wheel,
        QEvent.KeyPress, QEvent.KeyRelease, QEvent.InputMethod,
        QEvent.TouchBegin, QEvent.TouchUpdate, QEvent.TouchEnd,
    ))

    def __init__(self, app, keys, *, prepare_page=None):
        super().__init__(app)
        self.app = app
        self.queue = deque((key, None) for key in keys)
        self.total = len(self.queue)
        self.completed = 0
        self.errors = []
        self.closed = False
        self._last_input = float("-inf")
        self._stepping = False
        self._prepare_page = prepare_page
        self._preparing_key = None
        self._prepared = set()
        self._prepare_errors = {}
        self._prepare_tokens = {}
        self._pending_navigation = None
        self._event_app = QApplication.instance()
        if self._event_app is not None:
            self._event_app.installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.step)

    def start(self):
        if not self.closed and self.queue:
            self.timer.start(500)

    def defer_for_navigation(self):
        self._last_input = time.monotonic()
        if not self.closed and self.queue:
            self.timer.start(500)

    def eventFilter(self, watched, event):
        if not self.closed and self.queue and event.type() in self._INPUT_EVENTS:
            self._last_input = time.monotonic()
        return False

    def defer_navigation(self, key, callback):
        """保留最后一次未加载页导航，避免主线程等待页面/共享依赖的导入锁。"""
        self._pending_navigation = None
        if not self.closed and self._preparing_key is not None and key not in self.app.pages:
            self._pending_navigation = (key, callback)
            return True
        return False

    def _prepare(self, key):
        self._preparing_key = key
        monitor = self.app.performance_monitor
        try:
            self._prepare_tokens[key] = monitor.page_started() if monitor is not None else None
        except Exception:
            pass

        def done(_result, error):
            if self.closed:
                return
            self._preparing_key = None
            self._prepared.add(key)
            if error is not None:
                self._prepare_errors[key] = error
            pending, self._pending_navigation = self._pending_navigation, None
            self.timer.start(100)
            if pending is not None:
                if error is None or pending[0] != key:
                    pending[1](pending[0])
                else:
                    self.app.toast("打开页面失败，请重新选择该页面重试", "error")

        # 每次只导入一个注册页面；Qt 控件创建仍在 step 的主线程。
        try:
            run_bg(lambda: self._prepare_page(key), done)
        except Exception as error:
            done(None, error)

    def step(self):
        if self.closed or self._stepping:
            return
        lifecycle = getattr(self.app, "page_lifecycle", None)
        if lifecycle is not None and lifecycle.memory_pressure:
            self.app.preload_status.setText("内存达到回收线 · 暂停预载，页面仍可按需打开")
            self.timer.start(5000)
            return
        if not self.queue:
            self._update_status()
            return
        # 输入、菜单和拖动期间不插入控件构造；Paint/Timer 不延后空闲时间。
        idle_ms = (time.monotonic() - self._last_input) * 1000
        if idle_ms < self._IDLE_MS:
            self.app.preload_status.setText(
                f"页面预载 {self.completed}/{self.total} · 操作后继续")
            self.timer.start(max(50, int(self._IDLE_MS - idle_ms) + 1))
            return
        if (QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None
                or QApplication.mouseButtons() != Qt.NoButton):
            self.timer.start(200)
            return
        key, task = self.queue[0]
        if task is None and key not in self.app.pages and self._prepare_page is not None:
            if self._preparing_key is not None:
                return
            if key not in self._prepared:
                self._prepare(key)
                return
        self.queue.popleft()
        monitor = self.app.performance_monitor
        token = None
        failed = False
        self._stepping = True
        started = time.monotonic()
        try:
            if monitor is not None:
                try:
                    token = self._prepare_tokens.pop(key, None) or monitor.page_started()
                except Exception:
                    pass
            if task is None:
                error = self._prepare_errors.pop(key, None)
                if error is not None:
                    raise RuntimeError("页面模块准备失败")
                page = self.app._ensure_page(key, preload=True)
                tasks = tuple(page.preload_tasks())
                self.queue.extend((key, callback) for callback in tasks)
                self.total += len(tasks)
            else:
                task()
        except Exception:
            failed = True
            self.errors.append(key)
            logging.getLogger(__name__).exception("页面预载失败: %s", key)
        finally:
            if monitor is not None:
                try:
                    monitor.page_finished(token, key, failed, kind="page_preload")
                except Exception:
                    pass
            self.completed += 1
            self._stepping = False
        self._update_status()
        if not self.closed and self.queue:
            # 较重的构造后留出绘制与输入时间，不立即连续占满主线程。
            elapsed_ms = (time.monotonic() - started) * 1000
            self.timer.start(max(100, min(500, int(elapsed_ms * 2))))

    def _update_status(self):
        label = self.app.preload_status
        if self.queue:
            label.setText(f"页面预载 {self.completed}/{self.total}")
        elif any(page.preload_is_pending() for page in self.app.pages.values()):
            label.setText("预载：正在准备本地数据…")
            if not self.closed:
                self.timer.start(100)
        else:
            label.setText("页面预载完成" if not self.errors else f"预载完成 · {len(self.errors)} 项失败")

    def stop(self):
        self.closed = True
        self.timer.stop()
        self.queue.clear()
        self._pending_navigation = None
        self._prepare_errors.clear()
        self._prepare_tokens.clear()
        if self._event_app is not None:
            self._event_app.removeEventFilter(self)

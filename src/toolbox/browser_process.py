"""Version-adapted Playwright sync context with an owned Windows driver.

This module owns only its newly-created driver and descendants. Installed wheel
RECORD checks and held files detect corruption and replacement of that selected
local installation; they are not independent publisher or DLL authentication.
The full browser API remains optional and imports no application configuration.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import math
from pathlib import Path, PurePosixPath
import queue
import subprocess
import sys
import threading
import time

import playwright
from playwright.sync_api import Playwright as _SyncPlaywright

from .component_trust import ComponentTrustError
from .process_tree import (assign_job, close_job, create_kill_job,
                           terminate_job_preserving_handle)
from .subprocess_guard import ProcessError, _resume_windows
from .windows_input_pin import WindowsInputPin
from .windows_application_environment import application_process_environment

_VERSION = '1.66.0'
_SUPPORTED_VERSIONS = frozenset({_VERSION, '1.62.0'})
_MAX_FRAME = 8 * 1024 * 1024
_MAX_PROTOCOL = 128 * 1024 * 1024
_MAX_STDERR = 256 * 1024
_MAX_JSON_NODES = 100000
_MAX_JSON_DEPTH = 100
_START_SECONDS = 30.0
_STOP_SECONDS = 3.0
_BLOCKED = threading.Event()
_RETAINED = []
# 1.65+ 上游同步入口在进入时必须临时替换全局 PipeTransport；并发进入会互相覆盖
# 出厂传输导致部分会话未绑定受控 _DriverOwner，因此串行化这一段。
_UPSTREAM_ENTER_LOCK = threading.Lock()


def _error(reason='driver'):
    messages = {
        'version': '浏览器驱动版本不在已验证范围内，已停止操作',
        'files': '浏览器驱动文件无法安全核验，已停止操作',
        'output': '浏览器驱动通信超过安全上限，已停止操作',
        'timeout': '浏览器驱动执行超时，已停止操作',
        'cleanup': '浏览器驱动收尾未确认，已阻止新操作',
        'driver': '浏览器驱动启动或通信失败，已停止操作',
    }
    failure = ComponentTrustError(messages.get(reason, messages['driver']))
    failure.reason = reason if reason in messages else 'driver'
    return failure


def _cleanup_error(failure):
    return (isinstance(failure, (ProcessError, ComponentTrustError))
            and getattr(failure, 'reason', None) == 'cleanup')


def _pipe_queue_limit(value):
    if type(value) is not int or value not in (64, 256):
        raise _error('output')
    return value


def _retain(owner):
    _BLOCKED.set()
    if not any(item is owner for item in _RETAINED):
        _RETAINED.append(owner)


def _encode_message(message):
    """Snapshot built-in JSON values under a budget before allocating JSON.

    The snapshot also prevents a caller's concurrent container mutation from
    growing the object after the preflight. Strings are immutable references.
    Integers are limited to 4096 bits; no custom JSON/default hooks execute.
    """
    remaining, nodes = _MAX_FRAME, 0

    def charge(count):
        nonlocal remaining
        remaining -= count
        if remaining < 0:
            raise _error('output')

    def snapshot(value, depth):
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
            raise _error('output')
        kind = type(value)
        if kind is str:
            if len(value) + 2 > remaining:
                raise _error('output')
            charge(2)
            for char in value:
                code = ord(char)
                if char in '\\"\b\f\n\r\t':
                    charge(2)
                elif code < 32 or 127 < code <= 65535:
                    charge(6)
                elif code > 65535:
                    charge(12)
                else:
                    charge(1)
            return value
        if value is None or kind is bool:
            charge(4 if value is None or value is True else 5)
            return value
        if kind is int:
            if value.bit_length() > 4096:
                raise _error('output')
            charge(len(str(value)))
            return value
        if kind is float:
            if not math.isfinite(value):
                raise _error('output')
            charge(len(json.dumps(value, allow_nan=False)))
            return value
        if kind not in (dict, list, tuple):
            raise _error('output')
        charge(2)
        if kind is dict:
            result = {}
            for index, (key, item) in enumerate(value.items()):
                if type(key) is not str:
                    raise _error('output')
                if index:
                    charge(2)
                key = snapshot(key, depth + 1)
                charge(2)
                result[key] = snapshot(item, depth + 1)
        else:
            result = []
            for index, item in enumerate(value):
                if index:
                    charge(2)
                result.append(snapshot(item, depth + 1))
        return result

    result = snapshot(message, 0)
    if type(result) is not dict:
        raise _error('output')
    data = json.dumps(result, ensure_ascii=True, allow_nan=False).encode('ascii')
    if not 0 < len(data) <= _MAX_FRAME:
        raise _error('output')
    return data


class _DriverFiles:
    """Hold every recorded driver member through the owned process lifetime."""
    def __init__(self):
        self.pins = []
        self.closed = False
        self.failed = False
        try:
            distribution = importlib.metadata.distribution('playwright')
            if distribution.version not in _SUPPORTED_VERSIONS:
                raise _error('version')
            self.version = distribution.version
            expected_package = Path(distribution.locate_file('playwright/__init__.py')).absolute()
            if (playwright.__file__ is None or
                    Path(playwright.__file__).absolute() != expected_package):
                raise _error('files')
            records = [entry for entry in distribution.files or ()
                       if str(entry).endswith('.dist-info/RECORD')]
            if len(records) != 1:
                raise _error('files')
            record = Path(distribution.locate_file(records[0])).absolute()
            self.pins.append(WindowsInputPin(record))
            if record.stat().st_size > 4 * 1024 * 1024:
                raise _error('files')
            rows = list(csv.reader(io.StringIO(record.read_text(encoding='utf-8'))))
            members = {}
            for row in rows:
                if len(row) != 3:
                    raise _error('files')
                name, digest, size = row
                if not name.startswith('playwright/driver/'):
                    continue
                pure = PurePosixPath(name)
                if (pure.is_absolute() or any(part in ('', '.', '..') for part in pure.parts)
                        or name in members or not digest.startswith('sha256=')):
                    raise _error('files')
                decoded = base64.urlsafe_b64decode(digest[7:] + '===')
                length = int(size)
                if len(decoded) != 32 or not 0 < length <= 256 * 1024 * 1024:
                    raise _error('files')
                members[name] = (Path(distribution.locate_file(name)).absolute(), decoded, length)
            if (not 2 < len(members) <= 1024 or sum(item[2] for item in members.values()) > 512 * 1024 * 1024
                    or 'playwright/driver/node.exe' not in members
                    or 'playwright/driver/package/cli.js' not in members):
                raise _error('files')
            self.executable = members['playwright/driver/node.exe'][0]
            self.entrypoint = members['playwright/driver/package/cli.js'][0]
            driver = self.executable.parent
            expected = {str(item[0]).casefold() for item in members.values()}
            actual = {str(path.absolute()).casefold() for path in driver.rglob('*') if path.is_file()}
            if actual != expected:
                raise _error('files')
            for path, expected_digest, expected_size in members.values():
                self.pins.append(WindowsInputPin(path))
                digest = hashlib.sha256()
                length = 0
                with path.open('rb') as stream:
                    while block := stream.read(1024 * 1024):
                        length += len(block)
                        if length > expected_size:
                            raise _error('files')
                        digest.update(block)
                if length != expected_size or digest.digest() != expected_digest:
                    raise _error('files')
            if {str(path.absolute()).casefold() for path in driver.rglob('*') if path.is_file()} != expected:
                raise _error('files')
        except BaseException as failure:
            if _cleanup_error(failure):
                self.closed = self.failed = True
                _retain(self)
                raise _error('cleanup') from None
            try:
                closed = self.close()
            except BaseException:
                self.closed = self.failed = True
                _retain(self)
                closed = False
            if not closed:
                raise _error('cleanup') from None
            if isinstance(failure, ComponentTrustError):
                raise
            raise _error('files') from None

    def close(self):
        if self.closed:
            return not self.failed
        self.closed = True
        for pin in reversed(self.pins):
            try:
                ok = pin.close()
            except BaseException:
                ok = False
            if not ok:
                self.failed = True
        if self.failed:
            _retain(self)
        return not self.failed


class _DriverOwner:
    """Bounded duplex pipes; one native Job owns the driver and browsers."""
    def __init__(self, timeout, *, pipe_queue_limit=64):
        pipe_queue_limit = _pipe_queue_limit(pipe_queue_limit)
        if _BLOCKED.is_set():
            raise _error('cleanup')
        self.files = self.process = self.job = None
        self._spawn_pending = False
        self.browser_pins = []
        # Buffer a bounded event burst. Existing callers retain 64 frames;
        # the document-body reader may request 256 without changing byte,
        # per-frame, timeout or process-ownership limits.
        self.incoming = queue.Queue(maxsize=pipe_queue_limit)
        self.outgoing = queue.Queue(maxsize=pipe_queue_limit)
        self.stop_requested = threading.Event()
        self.initialized = threading.Event()
        self.done = threading.Event()
        self.reason = None
        self.cleanup_ok = False
        self.threads = []
        self._lock = threading.Lock()
        self._finish_lock = threading.Lock()
        self._out_bytes = 0
        self.created = time.monotonic()
        self.timeout = timeout
        try:
            if sys.platform != 'win32':
                raise _error('driver')
            self.files = _DriverFiles()
            environment = application_process_environment()
            environment.update({'PW_LANG_NAME': 'python',
                'PW_LANG_NAME_VERSION': f'{sys.version_info.major}.{sys.version_info.minor}',
                'PW_CLI_DISPLAY_VERSION': self.files.version})
            self.environment = dict(environment)
            self.job = create_kill_job()
            if self.job is None:
                raise _error('driver')
            self._spawn_pending = True
            self.process = subprocess.Popen(
                [str(self.files.executable), '--no-addons', '--no-global-search-paths',
                 str(self.files.entrypoint), 'run-driver'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.files.executable.parent, env=environment, bufsize=0,
                close_fds=True, creationflags=0x08000000 | 0x00000004)
            self._spawn_pending = False
            if not assign_job(self.job, self.process):
                raise _error('driver')
            _resume_windows(self.process)
            for method in (self._read, self._write, self._stderr):
                thread = threading.Thread(target=method, daemon=True, name='fmjj-browser-pipe')
                self.threads.append(thread)
                thread.start()
            self.monitor = threading.Thread(target=self._monitor, daemon=True, name='fmjj-browser-owner')
            self.monitor.start()
        except BaseException as failure:
            self.reason = 'cleanup' if _cleanup_error(failure) else 'driver'
            try:
                self._finish()
            except BaseException:
                self.cleanup_ok = False
                self.reason = 'cleanup'
                _retain(self)
                self.done.set()
            raise _error('cleanup' if not self.cleanup_ok else 'driver') from None

    def fail(self, reason):
        with self._lock:
            if self.reason is None:
                self.reason = reason

    def _read_exact(self, size):
        result = bytearray()
        while len(result) < size:
            block = self.process.stdout.read(min(65536, size - len(result)))
            if not block:
                raise EOFError
            result.extend(block)
        return bytes(result)

    def _read(self):
        total = 0
        try:
            while True:
                header = self._read_exact(4)
                size = int.from_bytes(header, 'little')
                total += size + 4
                if not 0 < size <= _MAX_FRAME or total > _MAX_PROTOCOL:
                    self.fail('output')
                    return
                data = self._read_exact(size)
                while not self.done.is_set():
                    try:
                        self.incoming.put(data, timeout=.05)
                        break
                    except queue.Full:
                        if self.stop_requested.is_set() or self.reason is not None:
                            return
        except EOFError:
            if not self.stop_requested.is_set():
                self.fail('driver')
        except BaseException:
            self.fail('driver')

    def _write(self):
        try:
            while not self.done.is_set():
                try:
                    data = self.outgoing.get(timeout=.05)
                except queue.Empty:
                    if self.stop_requested.is_set():
                        break
                    continue
                view = memoryview(data)
                while view:
                    chunk = view[:65536]
                    count = self.process.stdin.write(chunk)
                    if type(count) is not int or not 0 < count <= len(chunk):
                        raise OSError
                    view = view[count:]
            self.process.stdin.close()
        except BaseException:
            if not self.stop_requested.is_set():
                self.fail('driver')

    def _stderr(self):
        total = 0
        try:
            while block := self.process.stderr.read(65536):
                total += len(block)
                if total > _MAX_STDERR:
                    self.fail('output')
                    return
        except BaseException:
            self.fail('driver')

    def send(self, data):
        if type(data) is not bytes or not 0 < len(data) <= _MAX_FRAME:
            self.fail('output')
            raise _error('output')
        with self._lock:
            if self.reason is not None or self.stop_requested.is_set() or self.done.is_set():
                raise _error(self.reason or 'driver')
            self._out_bytes += len(data) + 4
            if self._out_bytes > _MAX_PROTOCOL:
                self.reason = 'output'
                raise _error('output')
        # 短暂等待写出线程消化积压，而不是一满就永久放弃整条通道；
        # 等待有界，停止或预算耗尽仍立即失败。
        frame = len(data).to_bytes(4, 'little') + data
        deadline = time.monotonic() + 5
        while True:
            with self._lock:
                if self.reason is not None or self.done.is_set():
                    raise _error(self.reason or 'driver')
            try:
                self.outgoing.put(frame, timeout=.05)
                return
            except queue.Full:
                if self.stop_requested.is_set() or time.monotonic() >= deadline:
                    with self._lock:
                        if self.reason is None:
                            self.reason = 'output'
                    raise _error('output') from None

    def pin_browser(self, path):
        with self._lock:
            if self.reason is not None or self.stop_requested.is_set() or self.done.is_set():
                raise _error(self.reason or 'driver')
            pin = WindowsInputPin(path)
            self.browser_pins.append(pin)
            return pin.path

    def _monitor(self):
        stopping = None
        try:
            while True:
                now = time.monotonic()
                if now - self.created > self.timeout or (not self.initialized.is_set() and now - self.created > _START_SECONDS):
                    self.fail('timeout')
                if self.stop_requested.is_set():
                    stopping = now if stopping is None else stopping
                exited = self.process.poll() is not None
                if exited and not self.stop_requested.is_set():
                    self.fail('driver')
                if self.reason is not None or exited or (stopping is not None and now - stopping > _STOP_SECONDS):
                    break
                self.done.wait(.02)
        except BaseException:
            self.fail('driver')
        finally:
            self._finish()

    def _finish(self):
        # Constructor interruption and monitor exit may arrive together.
        # Serialize them before any native handle can be consumed.
        with self._finish_lock:
            try:
                self._finish_once()
            except BaseException:
                self.cleanup_ok = False
                self.reason = 'cleanup'
                _retain(self)
                self.done.set()

    def _finish_once(self):
        """Consume native cleanup once; unknown ownership is retained and blocks."""
        if self.done.is_set():
            return
        self.stop_requested.set()
        preserve_inputs = (self.reason == 'cleanup'
                           or (getattr(self, '_spawn_pending', False)
                               and self.process is None))
        ok = True
        if self.job is not None:
            try:
                terminated = terminate_job_preserving_handle(self.job)
            except BaseException:
                terminated = False
            try:
                closed = close_job(self.job)
            except BaseException:
                closed = False
            if closed:
                self.job = None
            ok = bool(terminated and closed)
        if self.process is not None:
            try:
                if self.process.poll() is None and self.job is None:
                    self.process.terminate()
                self.process.wait(timeout=2)
            except BaseException:
                ok = False
            for thread in self.threads:
                try:
                    if thread.ident is not None and thread is not threading.current_thread():
                        thread.join(timeout=1)
                        if thread.is_alive():
                            ok = False
                except BaseException:
                    ok = False
            if ok:
                for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                    try:
                        pipe.close()
                    except BaseException:
                        ok = False
        if ok and not preserve_inputs:
            with self._lock:
                browser_pins = tuple(self.browser_pins)
            for pin in reversed(browser_pins):
                try:
                    ok = pin.close() and ok
                except BaseException:
                    ok = False
            if self.files is not None:
                try:
                    ok = self.files.close() and ok
                except BaseException:
                    ok = False
        self.cleanup_ok = bool(ok and not preserve_inputs)
        if not self.cleanup_ok:
            self.reason = 'cleanup'
            _retain(self)
        self.done.set()


def _transport_type(*, pipe_queue_limit=64):
    pipe_queue_limit = _pipe_queue_limit(pipe_queue_limit)
    try:
        from playwright._impl._transport import Transport
    except ImportError:
        from playwright._impl.transport import Transport

    class OwnedTransport(Transport):
        def __init__(self, loop, timeout):
            super().__init__(loop)
            self.owner = None
            self.timeout = timeout
            self.stopped = False

        async def connect(self):
            self.owner = _DriverOwner(self.timeout, pipe_queue_limit=pipe_queue_limit)

        def request_stop(self):
            self.stopped = True
            if self.owner is not None:
                self.owner.stop_requested.set()

        async def wait_until_stopped(self):
            if self.owner is None:
                return
            while not self.owner.done.is_set():
                await asyncio.sleep(.01)
            if not self.owner.cleanup_ok:
                raise _error('cleanup')

        async def run(self):
            try:
                while self.owner is not None:
                    if self.owner.done.is_set() and self.owner.incoming.empty():
                        break
                    try:
                        data = self.owner.incoming.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(.01)
                        continue
                    if not self.stopped:
                        try:
                            message = json.loads(data)
                            if type(message) is not dict:
                                raise ValueError
                            self.on_message(message)
                        except Exception:
                            self.owner.fail('driver')
                            raise _error('driver') from None
                if self.owner is not None and self.owner.reason is not None and not self.on_error_future.done():
                    self.on_error_future.set_exception(_error(self.owner.reason))
            finally:
                self.request_stop()
                await self.wait_until_stopped()

        def send(self, message):
            if self.owner is None:
                raise _error('driver')
            try:
                data = _encode_message(message)
            except ComponentTrustError:
                self.owner.fail('output')
                raise
            except Exception:
                self.owner.fail('driver')
                raise _error('driver') from None
            self.owner.send(data)

    return OwnedTransport


class _Context:
    def __init__(self, timeout, *, pipe_queue_limit=64):
        self.timeout = timeout
        self.pipe_queue_limit = _pipe_queue_limit(pipe_queue_limit)
        self.loop = self.connection = self.transport = None
        self.own_loop = False
        self.exited = False
        self._loop_cleanup_failed = False
        self._upstream_context = None

    def __enter__(self):
        if self._loop_cleanup_failed:
            raise _error('cleanup')
        try:
            importlib.import_module("playwright._impl._connection")
        except ImportError:
            return self._enter_upstream()
        from greenlet import greenlet
        from playwright._impl._connection import Connection
        from playwright._impl._greenlets import MainGreenlet
        from playwright._impl._object_factory import create_remote_object

        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = asyncio.new_event_loop()
            self.own_loop = True
        if self.loop.is_running():
            raise _error('driver')
        try:
            version = importlib.metadata.version('playwright')
        except BaseException:
            self._close_loop()
            raise
        if version not in _SUPPORTED_VERSIONS:
            self._close_loop()
            raise _error('version')
        current = greenlet.getcurrent()
        self.playwright = None
        def dispatch():
            self.loop.run_until_complete(self.connection.run_as_sync())
        fiber = MainGreenlet(dispatch)
        self.transport = _transport_type(pipe_queue_limit=self.pipe_queue_limit)(self.loop, self.timeout)
        self.connection = Connection(fiber, create_remote_object, self.transport, self.loop)
        def ready(future):
            try:
                self.playwright = _SyncPlaywright(future.result())
                self.playwright._fmjj_driver_transport = self.transport
                self.transport.owner.initialized.set()
            except Exception:
                self.transport.owner.fail('driver')
            current.switch()
        self.connection.playwright_future.add_done_callback(ready)
        try:
            fiber.switch()
            if self.playwright is None:
                raise _error('driver')
            self.playwright.stop = self.__exit__
            return self.playwright
        except BaseException as failure:
            try:
                self.__exit__()
            except Exception:
                raise _error('cleanup') from None
            raise _error('cleanup' if _cleanup_error(failure) else 'driver') from None

    def _enter_upstream(self):
        """Use upstream's 1.65+ dispatcher while keeping the owned transport.

        Playwright 1.65 renamed the private connection/transport modules and
        changed Connection's constructor. Its public sync context manager has
        the same greenlet dispatch contract; temporarily supplying our owned
        Transport is enough to keep the driver under this process's lifecycle.
        """
        from playwright._impl import out_of_process
        from playwright.sync_api._context_manager import PlaywrightContextManager

        try:
            version = importlib.metadata.version('playwright')
        except BaseException:
            raise _error('driver') from None
        if version not in _SUPPORTED_VERSIONS:
            raise _error('version')
        transport_type = _transport_type(pipe_queue_limit=self.pipe_queue_limit)
        original = out_of_process.PipeTransport

        def owned_transport(loop):
            self.transport = transport_type(loop, self.timeout)
            return self.transport

        with _UPSTREAM_ENTER_LOCK:
            out_of_process.PipeTransport = owned_transport
            try:
                context = PlaywrightContextManager()
                playwright = context.__enter__()
            except BaseException as failure:
                if self.transport is not None and self.transport.owner is not None:
                    try:
                        self.transport.request_stop()
                    except Exception:
                        pass
                raise _error('cleanup' if _cleanup_error(failure) else 'driver') from None
            finally:
                out_of_process.PipeTransport = original
        self._upstream_context = context
        self.playwright = playwright
        playwright._fmjj_driver_transport = self.transport
        # 上游 1.65+ 路径没有旧版 ready() 回调：漏掉 initialized 会让
        # _DriverOwner 在 30 秒启动窗口后误判超时，连带杀掉浏览器进程
        # （实测移动云盘等登录窗口在 30 秒左右直接消失）。
        owner = getattr(self.transport, 'owner', None)
        if owner is not None:
            owner.initialized.set()
        return playwright

    def start(self):
        return self.__enter__()

    def _close_loop(self):
        if self._loop_cleanup_failed:
            raise _error('cleanup')
        try:
            self._close_loop_once()
        except BaseException:
            self._loop_cleanup_failed = True
            _retain(self)
            raise _error('cleanup') from None

    def _close_loop_once(self):
        if self.own_loop and self.loop is not None and not self.loop.is_closed():
            pending = [task for task in asyncio.all_tasks(self.loop) if not task.done()]
            for task in pending:
                if not task.done():
                    task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()
        if self.transport is not None and self.transport.on_error_future.done() and not self.transport.on_error_future.cancelled():
            self.transport.on_error_future.exception()

    def __exit__(self, *args):
        if self.exited:
            if (self._loop_cleanup_failed or
                    (self.transport is not None and self.transport.owner is not None
                     and not self.transport.owner.cleanup_ok)):
                raise _error('cleanup')
            return
        self.exited = True
        if self._upstream_context is not None:
            try:
                self._upstream_context.__exit__(*args)
            finally:
                self._upstream_context = None
            return
        try:
            if self.connection is not None and self.transport.owner is not None:
                self.connection.stop_sync()
        finally:
            self._close_loop()


def sync_playwright(*, timeout=7200, pipe_queue_limit=64):
    """Return the bounded local sync context; no process starts before enter()."""
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 86400):
        raise _error('timeout')
    if _BLOCKED.is_set():
        raise _error('cleanup')
    return _Context(float(timeout), pipe_queue_limit=pipe_queue_limit)

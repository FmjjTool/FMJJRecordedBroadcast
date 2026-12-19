"""WebUI 独立服务进程管理（L3）：启动/停止子进程、配置与状态探测。

桌面设置页只调用本模块，不直接拼命令行或探测端口。WebUI 本身仍是
`toolbox/webui` 的 L2 显示层，由 `main.py --webui` 以独立进程启动。
"""

from __future__ import annotations

import json
import hashlib
import hmac
import codecs
import http.client
import ipaddress
import logging
import math
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import signal
import threading
import time
import webbrowser
from pathlib import Path

from toolbox.config_manager import (get_app_root, get_config_dir,
                                    load_convert_config, save_convert_config)
from toolbox.process_tree import (assign_job, close_job, create_kill_job,
                                  terminate_job_preserving_handle)
from toolbox.subprocess_guard import _resume_windows
from toolbox.windows_application_environment import application_process_environment

_DEFAULT_PORT = 8765
_START_TIMEOUT = 12.0
_STOP_TIMEOUT = 4.0
_log = logging.getLogger(__name__)
_WINDOWS = os.name == "nt"
_MAX_CHILD_LOG_BYTES = 16 * 1024 * 1024
_MAX_CHILD_LINE_CHARS = 64 * 1024
_MAX_CHILD_OUTPUT_BYTES = 32 * 1024 * 1024
_CHILD_CLEANUP_TIMEOUT = 2.0
_WEBUI_BLOCKED = threading.Event()
_WEBUI_RETAINED = []


class _OwnedWebUIProcess:
    """Keep all startup resources until their individual cleanup is confirmed.

    Job termination/close receipts are not a native all-descendants-signaled
    barrier. The leader and our pipe reader are waited separately. An uncertain
    cleanup keeps this owner and its remaining input pins and blocks reentry.
    """

    def __init__(self, proc, job, log_sink, token, pins=(), *, start=True):
        self._proc, self._job = proc, job
        self._job_bound = job is not None and proc is not None
        self._log_sink = log_sink
        self._log_raw = getattr(log_sink, "_raw", log_sink)
        self._token = token
        self._pins = list(pins)
        self._cleanup_ok = True
        self._tree_closed = self._resources_closed = False
        self._rejected = False
        self._job_terminate_attempted = self._job_terminated = False
        self._job_close_attempted = self._job_closed = False
        self._pipe_close_attempted = self._pipe_closed = False
        self._log_close_attempted = self._log_closed = False
        self._log_limit_reached = threading.Event()
        self._process_close_attempted = self._process_closed = False
        self._pins_close_attempted = False
        self._reader = self._watcher = None
        self._reader_started = self._watcher_started = False
        self._leader_wait_done = threading.Event()
        self._lock, self._finish_lock = threading.RLock(), threading.RLock()
        if start:
            try:
                self._start_threads()
            except BaseException as error:
                try:
                    self._abort_start()
                except BaseException:
                    self._retain()
                if not self._cleanup_ok or not self._resources_closed:
                    raise RuntimeError("WebUI 子进程收尾未确认，已停止再次启动") from None
                if not isinstance(error, Exception):
                    raise
                raise RuntimeError("WebUI 日志监护无法启动") from None

    def _retain(self):
        with self._lock:
            self._cleanup_ok = False
            _WEBUI_BLOCKED.set()
            if not any(owner is self for owner in _WEBUI_RETAINED):
                _WEBUI_RETAINED.append(self)

    def _start_threads(self):
        self._reader = threading.Thread(target=self._drain, name="webui-log-drain", daemon=True)
        try:
            self._reader.start()
        finally:
            self._reader_started = self._reader.ident is not None
        self._watcher = threading.Thread(target=self._watch, name="webui-process-watch", daemon=True)
        try:
            self._watcher.start()
        finally:
            self._watcher_started = self._watcher.ident is not None

    def _watch(self):
        try:
            self._proc.wait()
        except BaseException:
            self._retain()
        finally:
            self._leader_wait_done.set()
        # A leader exit must close its Job before waiting for an inherited pipe.
        self._finish()

    @property
    def pid(self):
        return self._proc.pid

    @property
    def returncode(self):
        return self._proc.returncode

    def _close_tree(self):
        with self._lock:
            if self._tree_closed:
                return self._cleanup_ok
            if self._job is not None:
                if not self._job_terminate_attempted:
                    self._job_terminate_attempted = True
                    try:
                        self._job_terminated = bool(terminate_job_preserving_handle(self._job))
                    except BaseException:
                        self._job_terminated = False
                if self._job_terminated and not self._job_close_attempted:
                    self._job_close_attempted = True
                    try:
                        self._job_closed = bool(close_job(self._job))
                    except BaseException:
                        self._job_closed = False
                    if self._job_closed:
                        self._job = None
                if not self._job_terminated or not self._job_closed:
                    self._retain()
            elif not _WINDOWS and self._proc is not None:
                # start_new_session gives this process an exclusive group. Kill
                # descendants even when the original WebUI parent already exited.
                for signum in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.killpg(self._proc.pid, signum)
                    except ProcessLookupError:
                        break
                    except OSError:
                        self._retain()
                        break
                    if signum == signal.SIGTERM:
                        time.sleep(0.05)
            # Before assignment, the suspended leader is not covered by the Job.
            if self._proc is not None and (not self._job_bound or not self._cleanup_ok):
                try:
                    if self._proc.poll() is None:
                        self._proc.kill()
                except BaseException:
                    self._retain()
            self._tree_closed = (self._cleanup_ok and
                                 (self._job is None or self._job_closed))
            return self._cleanup_ok

    def _reject_output(self):
        self._rejected = True
        self._close_tree()

    def _write_log(self, text):
        if self._log_limit_reached.is_set():
            raise RuntimeError("WebUI 日志超过安全上限")
        self._log_sink.write(text)
        if self._log_limit_reached.is_set():
            raise RuntimeError("WebUI 日志超过安全上限")

    def _drain(self):
        total = 0
        pending = ""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            pipe = self._proc.stdout
            read = getattr(pipe, "read1", pipe.read)
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_CHILD_OUTPUT_BYTES:
                    raise RuntimeError("WebUI 输出超过安全上限")
                pending += decoder.decode(chunk)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    if len(line) > _MAX_CHILD_LINE_CHARS:
                        raise RuntimeError("WebUI 输出行超过安全上限")
                    safe = line.replace(self._token, "[已隐藏]") if self._token else line
                    self._write_log(safe + "\n")
                if len(pending) > _MAX_CHILD_LINE_CHARS:
                    raise RuntimeError("WebUI 输出行超过安全上限")
            pending += decoder.decode(b"", final=True)
            if len(pending) > _MAX_CHILD_LINE_CHARS:
                raise RuntimeError("WebUI 输出行超过安全上限")
            if pending:
                safe = pending.replace(self._token, "[已隐藏]") if self._token else pending
                self._write_log(safe + "\n")
        except BaseException:
            # Never leave a child blocked on a pipe after a local log failure.
            self._reject_output()

    def _close_stream(self, name, stream):
        attempted, closed = "_" + name + "_close_attempted", "_" + name + "_closed"
        if getattr(self, attempted):
            return getattr(self, closed)
        setattr(self, attempted, True)
        try:
            if stream is not None:
                stream.close()
                raw = self._log_raw if name == "log" else stream
                if getattr(raw, "closed", True) is not True:
                    raise RuntimeError("resource close unconfirmed")
            setattr(self, closed, True)
        except BaseException:
            self._retain()
        return getattr(self, closed)

    def _finish(self):
        try:
            return self._finish_resources()
        except BaseException:
            self._retain()
            return False

    def _finish_resources(self):
        with self._finish_lock:
            if self._resources_closed:
                return self._cleanup_ok
            self._close_tree()
            try:
                if self._proc is not None:
                    self._proc.wait(timeout=_CHILD_CLEANUP_TIMEOUT)
            except BaseException:
                self._retain()
            if self._reader_started and self._reader is not threading.current_thread():
                self._reader.join(timeout=_CHILD_CLEANUP_TIMEOUT)
                if self._reader.is_alive():
                    # Closing a BufferedReader concurrently can itself block.
                    self._retain()
                    return False
            self._close_stream("pipe", getattr(self._proc, "stdout", None))
            self._close_stream("log", self._log_sink)
            if not self._process_close_attempted:
                self._process_close_attempted = True
                try:
                    if (self._watcher_started and not self._leader_wait_done.wait(
                            timeout=_CHILD_CLEANUP_TIMEOUT)):
                        raise RuntimeError("process waiter exit unconfirmed")
                    if self._proc is not None and self._proc.poll() is None:
                        raise RuntimeError("leader exit unconfirmed")
                    handle = getattr(self._proc, "_handle", None)
                    if _WINDOWS and handle is not None:
                        handle.Close()
                        if getattr(handle, "closed", True) is not True:
                            raise RuntimeError("process handle close unconfirmed")
                    self._process_closed = True
                except BaseException:
                    self._retain()
            if not (self._cleanup_ok and self._tree_closed and self._pipe_closed
                    and self._log_closed and self._process_closed):
                return False
            if not self._pins_close_attempted:
                self._pins_close_attempted = True
                for pin in reversed(self._pins):
                    try:
                        closed = pin.close()
                    except BaseException:
                        closed = False
                    if not closed:
                        self._retain()
                        return False
                self._pins.clear()
            self._resources_closed = self._cleanup_ok
            return self._resources_closed

    def _abort_start(self):
        self._close_tree()
        self._finish()

    def poll(self):
        code = self._proc.poll()
        if code is not None:
            if not self._finish() or self._rejected:
                raise RuntimeError("WebUI 子进程收尾或输出校验失败")
        elif self._rejected or not self._cleanup_ok:
            raise RuntimeError("WebUI 子进程状态无法安全确认")
        return code

    def terminate(self):
        if self._proc.poll() is None:
            self._proc.terminate()

    def kill(self):
        tree_ok = self._close_tree()
        try:
            if self._proc.poll() is None:
                self._proc.kill()
        except BaseException:
            self._retain()
        if not tree_ok:
            self._retain()

    def wait(self, timeout=None):
        code = self._proc.wait(timeout=timeout)
        if not self._finish() or self._rejected:
            raise RuntimeError("WebUI 子进程收尾失败")
        return code


class WebUILauncher:
    def __init__(self):
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._token = ""
        self._host = ""
        self._last_error = ""
        self._ready = False
        self._tls_name = ""
        self._lan_http = False

    def config(self) -> dict:
        cfg = load_convert_config()
        try:
            port = int(cfg.get("webui_port", _DEFAULT_PORT))
        except (TypeError, ValueError):
            port = _DEFAULT_PORT
        if not 1024 <= port <= 65535:
            port = _DEFAULT_PORT
        return {"port": port,
                "auto_start": bool(cfg.get("webui_auto_start", False)),
                "lan": bool(cfg.get("webui_lan", False)),
                "lan_insecure": bool(cfg.get("webui_lan_insecure", False)),
                **{key: value if type(value := cfg.get("webui_" + key, "")) is str else ""
                   for key in ("tls_cert", "tls_key", "tls_name")}}

    def save_config(self, port: int | None = None,
                    auto_start: bool | None = None,
                    lan: bool | None = None,
                    lan_insecure: bool | None = None, *,
                    tls_cert: str | None = None, tls_key: str | None = None,
                    tls_name: str | None = None) -> dict:
        cfg = load_convert_config()
        if port is not None:
            cfg["webui_port"] = int(port)
        if auto_start is not None:
            cfg["webui_auto_start"] = bool(auto_start)
        if lan is not None:
            cfg["webui_lan"] = bool(lan)
        if lan_insecure is not None:
            cfg["webui_lan_insecure"] = bool(lan_insecure)
        for key, value in (("tls_cert", tls_cert), ("tls_key", tls_key),
                           ("tls_name", tls_name)):
            if value is not None:
                if type(value) is not str or len(value) > 1024 or any(ord(c) < 32 for c in value):
                    raise ValueError("WebUI 证书配置无效")
                cfg["webui_" + key] = value
        save_convert_config(cfg)
        return self.config()

    def status(self, *, _health_timeout: float = 1.0) -> dict:
        if not self._lock.acquire(blocking=False):
            # A concurrent start/stop must not publish a provisional credential.
            return {"running": False, "ready": False, "starting": True,
                    "owned": self._proc is not None, "port": self._port,
                    "host": self._host, "url": "", "lan_ip": "",
                    "lan_url": "", "pid": 0, "error": self._last_error}
        try:
            proc = self._proc
            if proc is not None and self._process_exited(proc):
                self._clear_process()
                self._last_error = "WebUI 服务已退出，详见 logs/webui.log"
            cfg = self.config()
            port = self._port or cfg["port"]
            owned = self._proc is not None
            running = self._ready if owned else _health(port, timeout=_health_timeout)
            if running and not owned:
                self._port = port
            lan_enabled = self._host == "0.0.0.0" or (not owned and cfg["lan"])
            # HTTPS addresses use the verified configured name. An unrelated
            # LAN/DNS probe must not extend the launch readiness deadline.
            lan_ip = ""
            url = self.url() if running else ""
            if owned and not self._ready:
                running = False
            proc = self._proc
            owned = proc is not None
            return {"running": bool(running), "ready": bool(owned and self._ready),
                    "starting": bool(owned and not self._ready), "owned": owned,
                    "port": self._port or port, "host": self._host,
                    "url": url if running else "",
                    "lan_ip": lan_ip,
                    "lan_url": self.lan_url() if running and lan_enabled and owned else "",
                    "pid": proc.pid if proc is not None else 0,
                    "error": self._last_error}
        finally:
            self._lock.release()

    def _clear_process(self) -> None:
        self._ready = False
        self._proc = None
        self._token = ""
        self._port = 0
        self._host = ""
        self._tls_name = ""
        self._lan_http = False

    def _process_exited(self, proc) -> bool:
        try:
            return proc.poll() is not None
        except Exception:
            self._ready = False
            self._last_error = "无法确认 WebUI 进程状态，请重试停止服务"
            raise RuntimeError(self._last_error) from None

    def url(self) -> str:
        # 访问口令仅由本次启动的父进程持有，不读取旧的明文地址文件。
        return self._url_for(self._tls_name or "127.0.0.1")

    def lan_url(self) -> str:
        if self._host == "0.0.0.0":
            if self._tls_name:
                return self._url_for(self._tls_name)
            if self._lan_http:
                return self._url_for(_lan_ip())
        return ""

    def phone_url(self) -> str:
        return self.lan_url() or self.url()

    def _url_for(self, host: str) -> str:
        if not self._lock.acquire(blocking=False):
            return ""
        try:
            if self._tls_name:
                if host != self._tls_name:
                    return ""
            elif self._lan_http:
                if not _private_lan_ip(host):
                    return ""
            elif host != "127.0.0.1":
                return ""
            if self._proc is not None and self._process_exited(self._proc):
                self._clear_process()
            if self._ready and self._proc is not None and host and self._port and self._token:
                scheme = "https" if self._tls_name else "http"
                authority = f"[{host}]" if ":" in host else host
                return f"{scheme}://{authority}:{self._port}/?token={self._token}"
            return ""
        finally:
            self._lock.release()

    def start(self, port: int | None = None,
              lan: bool | None = None,
              lan_insecure: bool | None = None, *,
              tls_cert: str | None = None, tls_key: str | None = None,
              tls_name: str | None = None) -> dict:
        with self._lock:
            deadline = time.monotonic() + _START_TIMEOUT
            current = self.status(_health_timeout=max(0.0, deadline - time.monotonic()))
            if current["running"]:
                return current
            if self._proc is not None:
                raise RuntimeError("WebUI 进程尚未确认停止，请先停止服务后重试")
            cfg = self.config()
            try:
                target = int(port if port is not None else cfg["port"])
            except (TypeError, ValueError) as exc:
                raise ValueError("端口必须是数字") from exc
            if not 1024 <= target <= 65535:
                raise ValueError("端口必须在 1024-65535 之间")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._last_error = "WebUI 启动超时，请检查端口与运行环境后重试"
                raise RuntimeError(self._last_error)
            if _port_in_use(target, timeout=min(0.5, remaining)):
                raise ValueError(f"端口 {target} 已被其他程序占用")
            if lan is None:
                lan = cfg["lan"]
            if lan_insecure is None:
                lan_insecure = cfg["lan_insecure"]
            insecure = bool(lan and lan_insecure)
            client_tls = None
            cert = key = name = ""
            if lan and not insecure:
                try:
                    cert, key, name, client_tls = _tls_configuration(
                        cfg["tls_cert"] if tls_cert is None else tls_cert,
                        cfg["tls_key"] if tls_key is None else tls_key,
                        cfg["tls_name"] if tls_name is None else tls_name)
                except ValueError as exc:
                    self._last_error = str(exc)
                    raise
            if time.monotonic() >= deadline:
                self._last_error = "WebUI 证书检查超出启动时限，请重试"
                raise RuntimeError(self._last_error)
            host = "0.0.0.0" if lan else "127.0.0.1"
            token = secrets.token_urlsafe(24)
            self._ready = False
            try:
                proc = self._spawn(target, token, host, tls_cert=cert, tls_key=key,
                                   allow_insecure_lan=insecure)
            except Exception:
                self._last_error = "WebUI 进程无法启动，请检查运行环境后重试"
                raise RuntimeError(self._last_error) from None
            self._proc, self._port, self._token = proc, target, token
            self._host = host
            self._tls_name = name
            self._lan_http = insecure
            self._last_error = ""
            while time.monotonic() < deadline:
                if self._process_exited(proc):
                    self._clear_process()
                    self._last_error = "WebUI 进程在启动期间退出，详见 logs/webui.log"
                    raise RuntimeError(self._last_error)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                healthy = (_health(target, token, timeout=remaining,
                                   ssl_context=client_tls, server_hostname=name)
                           if client_tls is not None else _health(target, token, timeout=remaining))
                if healthy:
                    if time.monotonic() >= deadline or self._process_exited(proc):
                        break
                    self._ready = True
                    return self.status()
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.25, remaining))
            stopped = self._stop_owned(proc, timeout=2)
            self._last_error = ("WebUI 启动超时，详见 logs/webui.log" if stopped else
                                "WebUI 启动超时且尚未确认停止，请重试停止服务")
            raise RuntimeError(self._last_error)

    def _stop_owned(self, proc, *, timeout: float) -> bool:
        self._ready = False
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except Exception:
            if (getattr(proc, "_resources_closed", False)
                    and getattr(proc, "_cleanup_ok", False)):
                if self._proc is proc:
                    self._clear_process()
                return True
            # Keep the owned process for another stop attempt unless exit is proven.
            try:
                exited = proc.poll() is not None
            except Exception:
                exited = False
            if not exited:
                return False
            # A leader exit is insufficient when tree or pipe cleanup failed.
            if not getattr(proc, "_tree_closed", False) or not getattr(proc, "_cleanup_ok", False):
                return False
        if self._proc is proc:
            self._clear_process()
        return True

    def stop(self) -> dict:
        with self._lock:
            proc = self._proc
            if proc is None:
                self._ready = False
                return {"stopped": False,
                        "message": "该 WebUI 不是由本软件启动，请在对应窗口停止"}
            if not self._stop_owned(proc, timeout=_STOP_TIMEOUT):
                self._last_error = "WebUI 尚未确认停止，请重试停止服务"
                raise RuntimeError(self._last_error) from None
            self._last_error = ""
            return {"stopped": True}

    def start_if_enabled(self) -> None:
        cfg = self.config()
        if not cfg["auto_start"]:
            return
        try:
            self.start(cfg["port"])
        except Exception:
            _log.warning("WebUI 自动启动失败，请检查服务状态与运行环境")

    def shutdown(self) -> None:
        try:
            self.stop()
        except Exception:
            _log.warning("WebUI 停止失败，请检查服务状态后重试")

    def open_browser(self) -> str:
        status = self.status()
        if not status["running"]:
            raise RuntimeError("WebUI 未运行，请先启动")
        url = self.url()
        if not url:
            raise RuntimeError("未找到 WebUI 访问地址，请重新启动服务")
        try:
            webbrowser.open(url)
        except Exception:
            raise RuntimeError("无法打开浏览器，请检查默认浏览器设置") from None
        return url

    def _spawn(self, port: int, token: str, host: str, *,
               tls_cert: str = "", tls_key: str = "",
               allow_insecure_lan: bool = False) -> subprocess.Popen:
        if _WEBUI_BLOCKED.is_set():
            raise RuntimeError("WebUI 上次子进程收尾未确认，已停止再次启动")
        if (type(port) is not int or not 1024 <= port <= 65535
                or host not in ("127.0.0.1", "0.0.0.0")
                or type(token) is not str or not 16 <= len(token) <= 512
                or re.fullmatch(r"[A-Za-z0-9_-]+", token) is None):
            raise ValueError("WebUI 启动参数无效")
        for value in (tls_cert, tls_key):
            if (type(value) is not str or len(value) > 1024
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError("WebUI 证书路径无效")
        if bool(tls_cert) != bool(tls_key):
            raise ValueError("WebUI 证书配置不完整")
        if allow_insecure_lan and (host != "0.0.0.0" or tls_cert or tls_key):
            raise ValueError("WebUI 不安全局域网参数无效")
        if tls_cert:
            for value in (tls_cert, tls_key):
                path = Path(value)
                if (not path.is_absolute() or value.startswith(("\\\\", "//"))
                        or ".." in path.parts):
                    raise ValueError("WebUI 证书路径无效")
        root = get_app_root()
        python = Path(sys.executable)
        if not python.is_absolute() or not python.is_file() or not root.is_absolute():
            raise RuntimeError("WebUI 启动程序未通过路径校验")
        command = [str(python)]
        if not getattr(sys, "frozen", False):
            entry = root / "main.py"
            if not entry.is_file() or entry.is_symlink() or ".." in entry.parts:
                raise RuntimeError("WebUI 启动入口未通过路径校验")
            command.append(str(entry))
        command += ["--webui", "--webui-port", str(port),
                    f"--webui-host={host}"]
        if tls_cert or tls_key:
            command += ["--webui-tls-cert", tls_cert, "--webui-tls-key", tls_key]
        if allow_insecure_lan:
            command.append("--webui-allow-insecure-lan")
        owner = _OwnedWebUIProcess(None, None, None, token, start=False)
        try:
            # These pins fix the selected interpreter and entry identity, not
            # every Python module, extension or DLL loaded by the application.
            from toolbox.windows_executable import WindowsExecutablePin
            from toolbox.windows_input_pin import WindowsInputPin
            executable_pin = WindowsExecutablePin(str(python))
            owner._pins.append(executable_pin)
            command[0] = executable_pin.executable
            if not getattr(sys, "frozen", False):
                entry_pin = WindowsInputPin(str(entry))
                owner._pins.append(entry_pin)
                command[1] = entry_pin.path
            child_env = application_process_environment()
            child_env.update({"PYTHONIOENCODING": "utf-8",
                              "FMJJ_WEBUI_TOKEN": token})
            log_dir = root / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            from app_logger import _BoundedLogSink, MAX_LOG_BYTES
            handle = open(log_dir / "webui.log", "ab", buffering=0)
            owner._log_sink = owner._log_raw = handle
            handle.seek(0, os.SEEK_END)
            def rotate_log_segment():
                # WebUI 子进程日志沿用单文件固定上限；超限后的行只丢弃并立即拒绝输出。
                owner._log_limit_reached.set()
                return open(os.devnull, "wb", buffering=0)
            log_sink = _BoundedLogSink(
                handle, min(_MAX_CHILD_LOG_BYTES, MAX_LOG_BYTES),
                next_segment=rotate_log_segment)
            owner._log_sink = log_sink
            log_sink._size = handle.tell()
            if log_sink._size >= log_sink._maximum:
                raise RuntimeError("WebUI 日志已达到安全上限")
            # 临时阅读会话仍由桌面内存唯一持有；子进程只得到只读本机能力。
            try:
                from wechat_session import webui_environment
                optional = webui_environment()
                if (type(optional) is dict and len(optional) == 2
                        and set(optional) == {"FMJJ_WECHAT_SESSION_ENDPOINT",
                                               "FMJJ_WECHAT_SESSION_CAPABILITY"}
                        and all(type(value) is str and len(value) <= 512
                                and not any(ord(char) < 32 or ord(char) == 127 for char in value)
                                for value in optional.values())):
                    child_env.update(optional)
            except Exception:
                # 微信阅读为可选能力，本机临时通道异常不阻断既有 WebUI。
                _log.warning("临时阅读共享通道不可用，WebUI 将以无阅读会话模式启动")
            if _WINDOWS:
                owner._job = create_kill_job()
                if owner._job is None:
                    raise RuntimeError("无法建立 WebUI 子进程树保护")
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000004
                owner._proc = subprocess.Popen(
                    command, cwd=str(root), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    creationflags=flags, close_fds=True, env=child_env, shell=False)
                if not assign_job(owner._job, owner._proc):
                    raise RuntimeError("无法绑定 WebUI 子进程树保护")
                owner._job_bound = True
                _resume_windows(owner._proc)
            else:
                owner._proc = subprocess.Popen(
                    command, cwd=str(root), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    close_fds=True, env=child_env, shell=False, start_new_session=True)
            owner._start_threads()
            return owner
        except BaseException as error:
            if getattr(error, "reason", None) == "cleanup":
                # A pin/native resume helper may retain an uncertain resource.
                owner._retain()
            try:
                owner._abort_start()
            except BaseException:
                owner._retain()
            if not owner._cleanup_ok or not owner._resources_closed:
                raise RuntimeError("WebUI 子进程收尾未确认，已停止再次启动") from None
            if not isinstance(error, Exception):
                raise
            raise RuntimeError("WebUI 进程无法安全启动，请检查运行环境后重试") from None


def _lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
        return "" if ip.startswith("127.") else ip
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            return "" if ip.startswith("127.") else ip
        except OSError:
            return ""


def _private_lan_ip(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
        return (address.version == 4 and
                (address.is_private or address.is_loopback))
    except ValueError:
        return False


def _port_in_use(port: int, *, timeout: float = 0.5) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return True


def _tls_name(value: str) -> str:
    if (type(value) is not str or not 0 < len(value) <= 253 or value != value.strip()
            or any(c in value for c in "/@\\?#%*[]") or any(ord(c) < 33 for c in value)):
        raise ValueError("请填写证书匹配的域名或 IP，不含协议、端口或路径")
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        if address.version != 4:
            raise ValueError("当前 WebUI 仅监听 IPv4，请使用域名或 IPv4 访问名称")
        return address.compressed
    try:
        name = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("证书访问名称无效") from None
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(name) > 253 or re.fullmatch(label + r"(?:\." + label + r")*", name) is None:
        raise ValueError("请填写证书匹配的域名或 IP，不含协议、端口或路径")
    return name


def _tls_configuration(cert: str, key: str, name: str):
    if not cert or not key or not name:
        raise ValueError("局域网访问需要 HTTPS 证书、私钥和证书匹配的访问名称")
    name = _tls_name(name)
    try:
        # Only explicit local PEM files are accepted; never fetch a certificate.
        for value in (cert, key):
            if (type(value) is not str or len(value) > 1024
                    or any(ord(c) < 32 for c in value)):
                raise ValueError()
            path = Path(value)
            if (not path.is_absolute() or value.startswith(("\\\\", "//"))
                    or ".." in path.parts):
                raise ValueError()
            if os.name == "nt":
                import ctypes
                from ctypes import wintypes
                drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
                drive_type.argtypes = [wintypes.LPCWSTR]
                drive_type.restype = wintypes.UINT
                if drive_type(path.anchor) != 3:  # fixed local disk only
                    raise ValueError()
            # Check ancestors before accessing a descendant through a link.
            import stat
            for candidate in (*reversed(path.parents), path):
                info = candidate.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError()
                if candidate != path and not stat.S_ISDIR(info.st_mode):
                    raise ValueError()
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 2 * 1024 * 1024:
                raise ValueError()
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.minimum_version = ssl.TLSVersion.TLSv1_2
        def no_prompt():
            raise ValueError("interactive TLS keys are not supported")
        server.load_cert_chain(cert, key, password=no_prompt)
        client = ssl.create_default_context()
        client.minimum_version = ssl.TLSVersion.TLSv1_2
        client.load_verify_locations(cafile=cert)
        return cert, key, name, client
    except Exception:
        raise ValueError("HTTPS 证书或私钥不可用，请检查本地 PEM 文件、有效期及名称配置") from None


def _health(port: int, token: str = "", *, timeout: float = 1.0,
            ssl_context: ssl.SSLContext | None = None, server_hostname: str = "") -> bool:
    connection = response = timer = None
    guarded = []
    expired = threading.Event()
    try:
        budget = float(timeout)
        if not math.isfinite(budget) or budget <= 0:
            return False
        budget = min(1.0, budget)
        deadline = time.monotonic() + budget
        challenge = secrets.token_hex(16) if token else ""
        def expire():
            expired.set()
            for sock in tuple(guarded):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        # Fixed loopback TCP target; TLS identity is separately checked against
        # the configured certificate name. No DNS, proxy or redirect is used.
        class LoopbackConnection(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                guarded.append(self.sock)
                self.sock.settimeout(budget)
                if expired.is_set():
                    raise TimeoutError()
                self.sock.connect(("127.0.0.1", port))
                if ssl_context is not None:
                    if (not ssl_context.check_hostname
                            or ssl_context.verify_mode != ssl.CERT_REQUIRED
                            or not server_hostname):
                        raise ValueError("verified TLS context required")
                    self.sock = ssl_context.wrap_socket(self.sock,
                        server_hostname=server_hostname, do_handshake_on_connect=False)
                    guarded.append(self.sock)
                    remaining = deadline - time.monotonic()
                    if expired.is_set() or remaining <= 0:
                        raise TimeoutError()
                    self.sock.settimeout(remaining)
                    self.sock.do_handshake()
                remaining = deadline - time.monotonic()
                if expired.is_set() or remaining <= 0:
                    raise TimeoutError()
                self.sock.settimeout(remaining)

        connection = LoopbackConnection("127.0.0.1", port, timeout=budget)
        timer = threading.Timer(budget, expire)
        timer.daemon = True
        timer.start()
        connection.connect()
        headers = {"Connection": "close"}
        if challenge:
            headers["X-WebUI-Ready"] = challenge
        connection.request("GET", "/api/health", headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return False
        raw = response.read(2049)
        if expired.is_set() or time.monotonic() >= deadline or len(raw) > 2048:
            return False
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return False
        if not token:
            return True
        expected = hmac.new(token.encode("utf-8"),
                            b"fmjj-webui-ready-v1:" + challenge.encode("ascii"),
                            hashlib.sha256).hexdigest()
        proof = payload.get("proof")
        return isinstance(proof, str) and hmac.compare_digest(proof, expected)
    except Exception:
        return False
    finally:
        if timer is not None:
            timer.cancel()
        for item in (response, connection, *guarded):
            if item is not None:
                try:
                    item.close()
                except Exception:
                    pass


_launcher: WebUILauncher | None = None


def get_launcher() -> WebUILauncher:
    global _launcher
    if _launcher is None:
        _launcher = WebUILauncher()
    return _launcher

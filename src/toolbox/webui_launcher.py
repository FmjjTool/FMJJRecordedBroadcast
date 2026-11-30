"""WebUI 独立服务进程管理（L3）：启动/停止子进程、配置与状态探测。

桌面设置页只调用本模块，不直接拼命令行或探测端口。WebUI 本身仍是
`toolbox/webui` 的 L2 显示层，由 `main.py --webui` 以独立进程启动。
"""

from __future__ import annotations

import json
import hashlib
import hmac
import http.client
import logging
import math
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

from toolbox.config_manager import (get_app_root, get_config_dir,
                                    load_convert_config, save_convert_config)

_DEFAULT_PORT = 8765
_START_TIMEOUT = 12.0
_STOP_TIMEOUT = 4.0
_log = logging.getLogger(__name__)


class WebUILauncher:
    def __init__(self):
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._port = 0
        self._token = ""
        self._host = ""
        self._last_error = ""
        self._ready = False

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
                "lan": bool(cfg.get("webui_lan", False))}

    def save_config(self, port: int | None = None,
                    auto_start: bool | None = None,
                    lan: bool | None = None) -> dict:
        cfg = load_convert_config()
        if port is not None:
            cfg["webui_port"] = int(port)
        if auto_start is not None:
            cfg["webui_auto_start"] = bool(auto_start)
        if lan is not None:
            cfg["webui_lan"] = bool(lan)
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
            lan_ip = _lan_ip() if running and lan_enabled else ""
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
                    "lan_url": self.lan_url() if lan_ip else "",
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

    def _process_exited(self, proc) -> bool:
        try:
            return proc.poll() is not None
        except Exception:
            self._ready = False
            self._last_error = "无法确认 WebUI 进程状态，请重试停止服务"
            raise RuntimeError(self._last_error) from None

    def url(self) -> str:
        # 访问口令仅由本次启动的父进程持有，不读取旧的明文地址文件。
        return self._url_for("127.0.0.1")

    def lan_url(self) -> str:
        ip = _lan_ip()
        if not ip:
            return ""
        direct = self._url_for(ip)
        if direct:
            return direct
        source = self.url()
        if not source:
            return ""
        parts = urllib.parse.urlsplit(source)
        netloc = f"{ip}:{parts.port or self._port or _DEFAULT_PORT}"
        return urllib.parse.urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    def phone_url(self) -> str:
        return self.lan_url() or self.url()

    def _url_for(self, host: str) -> str:
        if not self._lock.acquire(blocking=False):
            return ""
        try:
            if self._proc is not None and self._process_exited(self._proc):
                self._clear_process()
            if self._ready and self._proc is not None and host and self._port and self._token:
                return f"http://{host}:{self._port}/?token={self._token}"
            return ""
        finally:
            self._lock.release()

    def start(self, port: int | None = None,
              lan: bool | None = None) -> dict:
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
            host = "0.0.0.0" if lan else "127.0.0.1"
            token = secrets.token_urlsafe(24)
            self._ready = False
            try:
                proc = self._spawn(target, token, host)
            except Exception:
                self._last_error = "WebUI 进程无法启动，请检查运行环境后重试"
                raise RuntimeError(self._last_error) from None
            self._proc, self._port, self._token = proc, target, token
            self._host = host
            self._last_error = ""
            while time.monotonic() < deadline:
                if self._process_exited(proc):
                    self._clear_process()
                    self._last_error = "WebUI 进程在启动期间退出，详见 logs/webui.log"
                    raise RuntimeError(self._last_error)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if _health(target, token, timeout=remaining):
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
            # Keep the owned process for another stop attempt unless exit is proven.
            try:
                exited = proc.poll() is not None
            except Exception:
                exited = False
            if not exited:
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

    def _spawn(self, port: int, token: str, host: str) -> subprocess.Popen:
        root = get_app_root()
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            command.append(str(root / "main.py"))
        command += ["--webui", "--webui-port", str(port),
                    f"--webui-host={host}"]
        log_dir = root / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "webui.log"
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
            if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
                flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        handle = open(log_path, "ab", buffering=0)
        try:
            # 临时阅读会话仍由桌面内存唯一持有；子进程只得到只读本机能力。
            child_env = os.environ.copy()
            # 只交给本次子进程，接收入口在导入服务前即消费；不修改父环境。
            child_env["FMJJ_WEBUI_TOKEN"] = token
            child_env.pop("FMJJ_WECHAT_SESSION_ENDPOINT", None)
            child_env.pop("FMJJ_WECHAT_SESSION_CAPABILITY", None)
            try:
                from wechat_session import webui_environment
                child_env.update(webui_environment())
            except Exception:
                # 微信阅读为可选能力，本机临时通道异常不阻断既有 WebUI。
                _log.warning("临时阅读共享通道不可用，WebUI 将以无阅读会话模式启动")
            return subprocess.Popen(
                command, cwd=str(root), stdin=subprocess.DEVNULL,
                stdout=handle, stderr=subprocess.STDOUT,
                creationflags=flags, close_fds=True, env=child_env)
        finally:
            try:
                handle.close()
            except OSError:
                pass  # 子进程可能已创建，不能因父侧日志收尾失败丢失其所有权。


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


def _port_in_use(port: int, *, timeout: float = 0.5) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return True


def _health(port: int, token: str = "", *, timeout: float = 1.0) -> bool:
    connection = response = guard_socket = timer = None
    expired = threading.Event()
    try:
        budget = float(timeout)
        if not math.isfinite(budget) or budget <= 0:
            return False
        budget = min(1.0, budget)
        deadline = time.monotonic() + budget
        challenge = secrets.token_hex(16) if token else ""
        # Fixed loopback connection: no proxy lookup and no redirect handling.
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=budget)
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        # Keep a socket reference even when HTTPResponse owns a Connection: close
        # stream. Shutdown interrupts both header and body drip reads on Windows.
        guard_socket = connection.sock.dup()

        def expire():
            expired.set()
            try:
                guard_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(remaining, expire)
        timer.daemon = True
        timer.start()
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
        for item in (response, guard_socket, connection):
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

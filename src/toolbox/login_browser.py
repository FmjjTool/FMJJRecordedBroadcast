# -*- coding: utf-8 -*-
"""普通系统浏览器登录会话：无自动化标记，本机 CDP 只读 Cookie。

为什么不用 Playwright：腾讯防水墙（TCaptcha）等验证码会识别 Playwright/CDP
自动化环境，隐藏滑块交互条，导致登录无法手动完成。本模块启动普通系统
Edge（其次 Chrome）进程，不注入脚本、不启用 Runtime/Debugger；只在
127.0.0.1 的随机调试端口上读取 Cookie，登录页本身不会出现自动化特征。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import websocket

from .process_tree import (assign_job, close_job, create_kill_job,
                           terminate_job_preserving_handle)
from .windows_input_pin import WindowsInputPin

_MAX_URL = 2048
_MAX_MESSAGE = 8 * 1024 * 1024
_MAX_TARGETS = 256
_MAX_COOKIES = 4000
_MAX_NAME = 256
_MAX_VALUE = 65536
_START_SECONDS = 20.0
_CALL_SECONDS = 5.0


class LoginBrowserError(RuntimeError):
    """普通浏览器登录会话不可用。"""


def _system_browser() -> Path:
    """只从系统固定安装目录取 Edge / Chrome，不接受调用方路径。"""
    roots = []
    for key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(key)
        if base:
            roots.append(Path(base))
    for relative in (("Microsoft", "Edge", "Application", "msedge.exe"),
                     ("Google", "Chrome", "Application", "chrome.exe")):
        for base in roots:
            candidate = base.joinpath(*relative)
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
    raise LoginBrowserError("未找到系统 Edge / Chrome 浏览器")


def _validate_url(url: str) -> str:
    if (type(url) is not str or not url or len(url) > _MAX_URL
            or any(ord(char) < 32 for char in url)):
        raise LoginBrowserError("登录地址无效")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise LoginBrowserError("登录地址无效")
    return url


def _registration_domain(url: str) -> str:
    """取登录站点的可注册域，用于过滤浏览器自带的无关 Cookie。

    不引入公共后缀库：登录平台都是常规二级域（kugou.com / qq.com 等）；
    IP 地址按完整主机名匹配。
    """
    host = (urlparse(url).hostname or "").lower().strip(".")
    try:
        import ipaddress
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    parts = [part for part in host.split(".") if part]
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


class _CdpConnection:
    """本机 CDP 最小客户端：只发固定方法，限制单条消息大小。"""

    def __init__(self, port: int, path: str):
        if type(port) is not int or not 0 < port < 65536:
            raise LoginBrowserError("浏览器调试端口无效")
        if type(path) is not str or not path.startswith("/devtools/browser/"):
            raise LoginBrowserError("浏览器调试地址无效")
        try:
            self._ws = websocket.create_connection(
                f"ws://127.0.0.1:{port}{path}", timeout=_CALL_SECONDS)
        except Exception as exc:
            raise LoginBrowserError("浏览器调试连接失败") from exc
        self._next_id = 0

    def call(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        request_id = self._next_id
        try:
            self._ws.send(json.dumps({"id": request_id, "method": method,
                                      "params": params or {}}))
        except Exception as exc:
            raise LoginBrowserError("浏览器调试发送失败") from exc
        deadline = time.monotonic() + _CALL_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LoginBrowserError("浏览器响应超时")
            self._ws.settimeout(remaining)
            try:
                raw = self._ws.recv()
            except Exception as exc:
                raise LoginBrowserError("浏览器响应中断") from exc
            if type(raw) is not str or len(raw) > _MAX_MESSAGE:
                raise LoginBrowserError("浏览器响应超过安全上限")
            try:
                message = json.loads(raw)
            except ValueError as exc:
                raise LoginBrowserError("浏览器响应格式无效") from exc
            if not isinstance(message, dict):
                raise LoginBrowserError("浏览器响应格式无效")
            if message.get("id") == request_id:
                if "error" in message:
                    raise LoginBrowserError("浏览器接口返回错误")
                result = message.get("result")
                return result if isinstance(result, dict) else {}

    def close(self):
        try:
            self._ws.close()
        except Exception:
            pass


class PlainBrowserSession:
    """普通系统浏览器会话，使用调用方提供的独立临时 profile。"""

    def __init__(self, url: str, profile_dir: Path, *, cookies=None):
        self.url = _validate_url(url)
        self.profile_dir = Path(profile_dir)
        self._initial_cookies = list(cookies) if cookies else []
        self._proc = None
        self._job = None
        self._pin = None
        self._port = None
        self._ws_path = None
        self._cdp = None
        self._page_ws_path = ""
        self._close_lock = threading.Lock()

    def start(self):
        if self._proc is not None:
            raise LoginBrowserError("浏览器会话已启动")
        executable = _system_browser()
        try:
            self._pin = WindowsInputPin(str(executable))
        except Exception as exc:
            raise LoginBrowserError("系统浏览器程序无法安全固定") from exc
        executable = Path(self._pin.path)
        profile = self.profile_dir
        try:
            profile.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.close()
            raise LoginBrowserError("浏览器临时目录不可用") from exc
        args = [
            str(executable),
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-extensions",
            "--no-proxy-server",
            "--new-window",
            "about:blank" if self._initial_cookies else self.url,
        ]
        self._job = create_kill_job()
        if self._job is None:
            self.close()
            raise LoginBrowserError("浏览器进程无法纳入受控生命周期")
        try:
            self._proc = subprocess.Popen(
                args, cwd=str(profile), close_fds=True,
                creationflags=0x08000000)  # CREATE_NO_WINDOW
        except OSError as exc:
            self.close()
            raise LoginBrowserError("浏览器启动失败") from exc
        if self._job is not None and not assign_job(self._job, self._proc):
            self.close()
            raise LoginBrowserError("浏览器进程无法纳入受控生命周期")
        deadline = time.monotonic() + _START_SECONDS
        active = profile / "DevToolsActivePort"
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise LoginBrowserError("浏览器启动后立即退出")
            try:
                lines = active.read_text(encoding="ascii", errors="strict").splitlines()
            except (OSError, UnicodeError):
                lines = []
            if len(lines) >= 2:
                try:
                    port = int(lines[0])
                except ValueError:
                    port = 0
                path = lines[1].strip()
                if 0 < port < 65536 and path.startswith("/devtools/browser/"):
                    self._port, self._ws_path = port, path
                    break
            time.sleep(0.2)
        if self._port is None:
            self.close()
            raise LoginBrowserError("浏览器调试端口未就绪")
        self._cdp = _CdpConnection(self._port, self._ws_path)
        self._cdp.call("Storage.getCookies")
        self._refresh_page_ws()
        if self._initial_cookies:
            try:
                self.set_cookies(self._initial_cookies)
            except LoginBrowserError:
                pass
            self.navigate(self.url)

    def _refresh_page_ws(self):
        """从本机调试端点读取当前页面目标（只用于刷新按钮）。"""
        try:
            import urllib.request
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self._port}/json", timeout=_CALL_SECONDS) as resp:
                body = resp.read(_MAX_MESSAGE)
            targets = json.loads(body.decode("utf-8"))
        except Exception:
            return
        if not isinstance(targets, list):
            return
        for target in targets[:_MAX_TARGETS]:
            if not isinstance(target, dict):
                continue
            if target.get("type") != "page":
                continue
            url = target.get("webSocketDebuggerUrl")
            if (type(url) is str and url.startswith(f"ws://127.0.0.1:{self._port}/devtools/page/")):
                self._page_ws_path = url
                return

    def cookies(self) -> list[dict]:
        """读取当前 profile 与登录站点同域的 Cookie（含 HttpOnly），返回精简字段。"""
        if self._cdp is None:
            raise LoginBrowserError("浏览器会话未启动")
        result = self._cdp.call("Storage.getCookies")
        raw = result.get("cookies")
        if not isinstance(raw, list) or len(raw) > _MAX_COOKIES:
            raise LoginBrowserError("浏览器 Cookie 数量异常")
        allowed = _registration_domain(self.url)
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            domain = str(item.get("domain") or "").strip().lower().lstrip(".")
            if not allowed or not (domain == allowed or domain.endswith("." + allowed)):
                continue
            if (type(name) is not str or type(value) is not str
                    or not name or len(name) > _MAX_NAME or len(value) > _MAX_VALUE):
                continue
            out.append({"name": name, "value": value})
        return out

    def state_cookies(self) -> list[dict]:
        """读取当前登录站点同域 Cookie 的完整字段（供加密快照保存，不输出值）。"""
        if self._cdp is None:
            raise LoginBrowserError("浏览器会话未启动")
        result = self._cdp.call("Storage.getCookies")
        raw = result.get("cookies")
        if not isinstance(raw, list) or len(raw) > _MAX_COOKIES:
            raise LoginBrowserError("浏览器 Cookie 数量异常")
        allowed = _registration_domain(self.url)
        out = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            domain = str(item.get("domain") or "").strip().lower()
            host = domain[1:] if domain.startswith(".") else domain
            if not allowed or not (host == allowed or host.endswith("." + allowed)):
                continue
            if (type(name) is not str or type(value) is not str
                    or not name or len(name) > _MAX_NAME or len(value) > _MAX_VALUE):
                continue
            path = str(item.get("path") or "/")
            if not path.startswith("/") or len(path) > 256:
                path = "/"
            row = {"name": name, "value": value, "domain": domain, "path": path,
                   "httpOnly": bool(item.get("httpOnly")), "secure": bool(item.get("secure"))}
            expires = item.get("expires")
            if isinstance(expires, (int, float)) and not isinstance(expires, bool):
                row["expires"] = float(expires)
            same = item.get("sameSite")
            if same in ("Strict", "Lax", "None"):
                row["sameSite"] = same
            out.append(row)
        return out

    def set_cookies(self, cookies) -> int:
        """通过本机 CDP 注入已保存 Cookie（仅启动导航前使用，不改页面自动化特征）。"""
        if self._cdp is None:
            raise LoginBrowserError("浏览器会话未启动")
        allowed = _registration_domain(self.url)
        payload = []
        for item in cookies or []:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            if (type(name) is not str or type(value) is not str or not name
                    or len(name) > _MAX_NAME or len(value) > _MAX_VALUE
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in name + value)):
                continue
            domain = str(item.get("domain") or "").strip().lower()
            host = domain[1:] if domain.startswith(".") else domain
            if not allowed or not (host == allowed or host.endswith("." + allowed)):
                continue
            path = str(item.get("path") or "/")
            if not path.startswith("/") or len(path) > 256 or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in path):
                path = "/"
            row = {"name": name, "value": value, "domain": domain, "path": path,
                   "secure": bool(item.get("secure")), "httpOnly": bool(item.get("httpOnly"))}
            same = item.get("sameSite")
            if same in ("Strict", "Lax", "None"):
                row["sameSite"] = same
            expires = item.get("expires")
            if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
                row["expires"] = float(expires)
            payload.append(row)
        if not payload:
            return 0
        if len(payload) > _MAX_COOKIES:
            raise LoginBrowserError("待注入 Cookie 数量异常")
        self._cdp.call("Storage.setCookies", {"cookies": payload})
        return len(payload)

    def navigate(self, url: str) -> bool:
        """在已有页面中导航到指定地址（用于注入登录态后打开平台主页）。"""
        try:
            target = _validate_url(url)
        except LoginBrowserError:
            return False
        if self.exited:
            return False
        if not self._page_ws_path:
            self._refresh_page_ws()
        if not self._page_ws_path:
            return False
        try:
            ws = websocket.create_connection(self._page_ws_path, timeout=_CALL_SECONDS)
            try:
                ws.send(json.dumps({"id": 1, "method": "Page.navigate",
                                    "params": {"url": target}}))
            finally:
                ws.close()
            return True
        except Exception:
            return False

    def reload(self) -> bool:
        """刷新登录页（用户点「刷新」时调用）。"""
        if self.exited:
            return False
        if not self._page_ws_path:
            self._refresh_page_ws()
        if not self._page_ws_path:
            return False
        try:
            ws = websocket.create_connection(self._page_ws_path, timeout=_CALL_SECONDS)
            try:
                ws.send(json.dumps({"id": 1, "method": "Page.reload", "params": {}}))
            finally:
                ws.close()
            return True
        except Exception:
            return False

    @property
    def pid(self) -> int | None:
        """仅返回本次启动且仍在运行的浏览器进程号。"""
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    @property
    def exited(self) -> bool:
        return self._proc is None or self._proc.poll() is not None

    def close(self):
        with self._close_lock:
            self._page_ws_path = ""
            if self._cdp is not None:
                try:
                    self._cdp.call("Browser.close")
                except Exception:
                    pass
                self._cdp.close()
                self._cdp = None
            proc = self._proc
            self._proc = None
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if self._job is not None:
                try:
                    terminate_job_preserving_handle(self._job)
                except Exception:
                    pass
                try:
                    close_job(self._job)
                except Exception:
                    pass
                self._job = None
            if self._pin is not None:
                try:
                    self._pin.close()
                except Exception:
                    pass
                self._pin = None
            for _ in range(10):
                shutil.rmtree(self.profile_dir, ignore_errors=True)
                if not self.profile_dir.exists():
                    break
                time.sleep(0.2)
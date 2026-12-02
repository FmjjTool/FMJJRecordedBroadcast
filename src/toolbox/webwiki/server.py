"""本地资料站 · 本地服务（FastAPI 后端 + 静态站反代）。

浏览器只访问 127.0.0.1:<站点端口>，页面里的 /api、/uploads 由本模块反代到
127.0.0.1:<后端端口>，不需要 nginx。服务只绑定本机回环地址，不对外网开放。
"""

from __future__ import annotations

import http.client
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

import httpx

from toolbox.subprocess_guard import ProcessError, run as run_guarded

from . import config, imgcache, localimages

UI_HINT = "本地资料站"
_MAX_PROXY_BODY = 4 * 1024 * 1024
_SAFE_PROXY_HEADERS = frozenset({
    "cache-control", "etag", "last-modified", "expires", "vary",
    "content-disposition", "x-local-image", "x-local-cache",
})


class ServerError(RuntimeError):
    """本地服务启动失败（端口占用 / 依赖缺失 / 前端未构建）。"""


def _health(port: int, timeout: float = 1.2) -> bool:
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.get(f"http://127.0.0.1:{port}/api/health")
            return resp.status_code == 200
    except Exception:  # noqa: BLE001
        return False


class _QuietServer(ThreadingHTTPServer):
    """浏览器关闭连接时不要往日志里刷 ConnectionResetError 堆栈。"""

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _StaticProxy(BaseHTTPRequestHandler):
    """静态文件 + 公开只读 API 反代；history 路由回退到 index.html。

    站点是资料浏览入口，不把后端的后台、统计、内部或上传路由暴露给
    浏览器。仅明确列出的公开 GET/HEAD 路由会被转发。
    """

    server_version = "LocalWiki/1.0"
    protocol_version = "HTTP/1.1"

    _PUBLIC_EXACT = frozenset({
        "/api/visibility",
        "/api/wiki/home", "/api/wiki/artists",
        "/api/wiki/recent-events", "/api/wiki/artist",
        "/api/wiki/guide",
        "/api/schedules", "/api/img", "/api/song-search",
        "/api/songs", "/api/events", "/api/goods",
        "/api/posts", "/api/live-records",
        "/api/albums", "/api/albums/detail", "/api/anniversaries",
        "/api/live-songs", "/api/live-songs/detail", "/api/changelogs",
        "/api/gallery", "/api/gallery/search",
        "/api/gallery/search/status",
    })
    _PUBLIC_WIKI_ASSETS = frozenset({
        "avatar.webp", "signature_1.webp", "signature_2.webp",
        "signature_3.webp", "signature_4.webp",
        "ticket_guide_1.jpg", "ticket_guide_2.jpg",
    })
    _PUBLIC_FILTER_RESOURCES = frozenset({
        "songs", "events", "goods", "posts", "live-records",
    })
    _PUBLIC_DETAIL_RESOURCES = frozenset({
        "songs", "events", "goods", "posts", "live-records",
    })

    @classmethod
    def _is_public_api_path(cls, path: str) -> bool:
        """判断路径是否属于资料浏览所需的公开只读接口。"""
        if path in cls._PUBLIC_EXACT:
            return True
        parts = path.split("/")
        if (len(parts) == 4 and parts[:3] == ["", "api", "filters"]
                and parts[3] in cls._PUBLIC_FILTER_RESOURCES):
            return True
        if (len(parts) == 4 and parts[:2] == ["", "api"]
                and parts[2] in cls._PUBLIC_DETAIL_RESOURCES
                and re.fullmatch(r"[1-9][0-9]*", parts[3])):
            return True
        if (len(parts) == 5 and parts[:4] == ["", "api", "wiki", "assets"]
                and parts[4] in cls._PUBLIC_WIKI_ASSETS):
            return True
        return False

    def log_message(self, _format, *args):  # noqa: A003 - 静默访问日志
        pass

    def do_GET(self):  # noqa: N802
        self._handle(head=False)

    def do_HEAD(self):  # noqa: N802
        self._handle(head=True)

    def do_POST(self):  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self):  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self):  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self):  # noqa: N802
        self._method_not_allowed()

    def _method_not_allowed(self):
        self._send(405, b"Read-only site", "text/plain; charset=utf-8",
                   headers=[("Allow", "GET, HEAD")])

    def _handle(self, head: bool):
        parts = urlsplit(self.path)
        decoded_path = unquote(parts.path)
        if decoded_path == "/admin" or decoded_path.startswith("/admin/"):
            self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
            return
        if parts.path == "/api/img":
            self._image(parts, head)
            return
        if parts.path.startswith("/api/"):
            if not self._is_public_api_path(parts.path):
                self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
                return
            self._proxy(parts, head)
            return
        if decoded_path == "/uploads" or decoded_path.startswith("/uploads/"):
            self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
            return
        dist = Path(self.server.dist_dir)  # type: ignore[attr-defined]
        rel = unquote(parts.path).lstrip("/")
        try:
            target = (dist / rel).resolve()
            target.relative_to(dist.resolve())
        except (OSError, ValueError):
            self._send(403, b"Forbidden", "text/plain; charset=utf-8", head=head)
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            target = dist / "index.html"
        if not target.is_file():
            self._send(404, b"dist/index.html not found", "text/plain; charset=utf-8",
                       head=head)
            return
        try:
            body = target.read_bytes()
        except OSError as exc:
            self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8", head=head)
            return
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        cache = ("no-cache" if target.name == "index.html"
                 else "public, max-age=2592000")
        self._send(200, body, ctype,
                   headers=[("Cache-Control", cache)], head=head)

    def _image(self, parts, head: bool):
        """首屏封面优先走本地缓存，未命中再让后端去图床取。"""
        query = parse_qs(parts.query)
        raw_u = (query.get("u") or [""])[0]
        try:
            size = int((query.get("size") or ["0"])[0] or 0)
        except (TypeError, ValueError):
            size = 0
        first = str(raw_u).split(" ")[0]
        root = getattr(self.server, "root_dir", "")
        if first and root:
            # 1) 腾讯文档监控已下载到本地的原图（最高优先级，完全不走网络）
            local = localimages.serve(root, first, size)
            if local:
                body, ctype = local
                self._send(200, body, ctype, headers=[
                    ("Cache-Control", "public, max-age=2592000"),
                    ("X-Local-Image", "1"),
                ], head=head)
                return
            # 2) 之前预热 / 回源留下的缩略图缓存
            cached = imgcache.load(root, first, size)
            if cached:
                body, ctype = cached
                self._send(200, body, ctype, headers=[
                    ("Cache-Control", "public, max-age=2592000"),
                    ("X-Local-Cache", "1"),
                ], head=head)
                return
        self._proxy(parts, head, cache_hint=(root, first, size))

    def _proxy(self, parts, head: bool, cache_hint=None):
        api_port = int(self.server.api_port)  # type: ignore[attr-defined]
        query = parts.query
        path_parts = parts.path.split("/")
        if (len(path_parts) == 3 and path_parts[:2] == ["", "api"]
                and path_parts[2] in self._PUBLIC_DETAIL_RESOURCES and query):
            # The API's generic list route has an optional `fields` selector.
            # The public site uses its fixed list schema, so do not expose extra
            # database columns through the local read-only entry.
            query = urlencode([
                (key, value) for key, value in parse_qsl(query, keep_blank_values=True)
                if key.casefold() != "fields"
            ])
        path = parts.path + (("?" + query) if query else "")
        headers = {}
        for key in ("Accept", "Accept-Language", "If-None-Match",
                    "If-Modified-Since", "Cache-Control"):
            value = self.headers.get(key)
            if value:
                headers[key] = value
        headers["Host"] = f"127.0.0.1:{api_port}"
        conn = http.client.HTTPConnection("127.0.0.1", api_port, timeout=60)
        try:
            conn.request("HEAD" if head else "GET", path, headers=headers)
            resp = conn.getresponse()
            length = resp.getheader("Content-Length")
            declared_length = None
            if length is not None:
                try:
                    declared_length = int(length)
                    if not 0 <= declared_length <= _MAX_PROXY_BODY:
                        raise ValueError
                except (TypeError, ValueError):
                    raise ServerError("本地 API 响应超过安全上限") from None
            body = resp.read(_MAX_PROXY_BODY + 1)
            if len(body) > _MAX_PROXY_BODY:
                raise ServerError("本地 API 响应超过安全上限")
            if not head and declared_length is not None and len(body) != declared_length:
                raise ServerError("本地 API 响应不完整")
            ctype = resp.getheader("Content-Type") or "application/octet-stream"
            if any(char in ctype for char in "\r\n") or len(ctype) > 200:
                ctype = "application/octet-stream"
            if (cache_hint and resp.status == 200 and body
                    and ctype.startswith("image/")):
                root, original, size = cache_hint
                if root and original:
                    try:
                        imgcache.save(root, original, size, body)
                    except OSError:
                        pass
            out = [(key, value) for key, value in resp.getheaders()
                   if key.lower() in _SAFE_PROXY_HEADERS
                   and "\r" not in value and "\n" not in value]
            self._send(resp.status, body, ctype, headers=out, head=head)
        except Exception:  # noqa: BLE001 - 后端未起时给前端一个固定错误
            payload = json.dumps(
                {"detail": "本地 API 未启动或响应不受支持"},
                ensure_ascii=False).encode("utf-8")
            self._send(502, payload, "application/json; charset=utf-8", head=head)
        finally:
            conn.close()

    def _send(self, status: int, body: bytes, ctype: str,
              headers=(), head: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for key, value in headers:
            if key.lower() not in ("content-type", "content-length"):
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass


class SiteService:
    """管理后端 uvicorn 与静态反代服务，只在本机回环地址监听。"""

    def __init__(self, root: Path | None = None):
        self.root = Path(root or config.root_dir())
        self.api_port, self.site_port = config.ports()
        self._backend_thread: threading.Thread | None = None
        self._backend_stop = threading.Event()
        self._backend_error = ""
        self._lifecycle_lock = threading.RLock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---------- 状态 ----------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.site_port}/"

    @property
    def running(self) -> bool:
        return bool(self._httpd is not None and self._thread and self._thread.is_alive())

    @property
    def api_running(self) -> bool:
        return _health(self.api_port)

    def status(self) -> dict:
        return {
            "running": self.running,
            "api_running": self.api_running,
            "url": self.url,
            "api_port": self.api_port,
            "site_port": self.site_port,
            "root": str(self.root),
        }

    def set_root(self, root: Path):
        with self._lifecycle_lock:
            if self.running or self._backend_thread is not None:
                raise ServerError("服务运行中，请先停止服务再更换目录")
            self.root = Path(root)
            self.api_port, self.site_port = config.ports()

    # ---------- 启动 / 停止 ----------

    def start(self, log=print) -> str:
        with self._lifecycle_lock:
            return self._start(log)

    def _start(self, log) -> str:
        if self.running:
            if self._backend_error or not self._backend_thread or not self._backend_thread.is_alive():
                raise ServerError("本地 API 不可用，请先停止服务后重试")
            return self.url
        dist = config.dist_dir(self.root)
        if not (dist / "index.html").is_file():
            raise ServerError("前端尚未构建：请先点「构建前端」或「一键部署」")
        python = config.venv_python(self.root)
        if not python.is_file():
            raise ServerError("Python 依赖尚未安装：请先点「安装依赖」或「一键部署」")

        started_api = False
        try:
            if not self.api_running:
                self._start_backend(python, log)
                started_api = True
            else:
                raise ServerError("API 端口已被其它服务占用，未接管或复用，请更换端口")
            self._start_static(log)
        except Exception:
            if started_api:
                self._stop_backend(log)
            raise
        return self.url

    def _start_backend(self, python: Path, log):
        if self._backend_thread is not None:
            raise ServerError("已有后端任务尚未收尾，未重复启动")
        api = config.api_dir(self.root)
        if not (api / "app" / "main.py").is_file():
            raise ServerError("webwiki-api/app/main.py 不存在，请先拉取代码")
        cmd = [str(python), "-m", "uvicorn", "app.main:app",
               "--host", "127.0.0.1", "--port", str(self.api_port)]
        log(f"启动本地 API：127.0.0.1:{self.api_port}")
        env = config.child_env()
        # 本机站点图片量很小（缩略图 10~30KB），默认 6 并发在首屏会排队；
        # 提高到 12，配合 NO_PROXY 直连图床，首屏缩略图从 20s+ 降到几秒。
        env.setdefault("WEBWIKI_IMG_CONCURRENCY", "12")
        self._backend_stop.clear()
        self._backend_error = ""

        def serve():
            try:
                result = run_guarded(cmd, cwd=api, env=env, timeout=86400,
                                     cancel=self._backend_stop.is_set,
                                     stderr=subprocess.STDOUT, max_output_bytes=8 * 1024 * 1024)
                self._backend_error = "本地 API 已退出" if result.returncode == 0 else "本地 API 执行失败"
            except ProcessError as exc:
                if exc.reason != "cancelled" or not self._backend_stop.is_set():
                    self._backend_error = str(exc)
            except Exception:
                self._backend_error = "本地 API 执行失败"

        worker = threading.Thread(target=serve, daemon=True)
        self._backend_thread = worker
        try:
            worker.start()
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if not worker.is_alive() or self._backend_error:
                    raise ServerError(self._backend_error or "本地 API 启动失败")
                if _health(self.api_port):
                    log("本地 API 已就绪")
                    return
                if self._backend_stop.wait(0.1):
                    raise ServerError("本地 API 启动已取消")
            raise ServerError("本地 API 启动超时（45 秒）")
        except Exception:
            self._stop_backend(log)
            raise

    def _start_static(self, log):
        try:
            httpd = _QuietServer(("127.0.0.1", self.site_port), _StaticProxy)
        except OSError as exc:
            raise ServerError(
                f"站点端口 {self.site_port} 无法监听：{exc}\n"
                "请在页面底部换一个站点端口后重试") from exc
        httpd.dist_dir = str(config.dist_dir(self.root))  # type: ignore[attr-defined]
        httpd.api_port = self.api_port  # type: ignore[attr-defined]
        httpd.root_dir = str(self.root)  # type: ignore[attr-defined]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self._httpd = httpd
        self._thread = thread
        log(f"本地站点已启动：{self.url}")

    def stop(self, log=print):
        with self._lifecycle_lock:
            self._stop(log)

    def _stop(self, log):
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._httpd = None
            self._thread = None
            log("本地站点已停止")
        self._stop_backend(log)

    def _stop_backend(self, log):
        worker = self._backend_thread
        if worker is None:
            return
        self._backend_stop.set()
        if worker.ident is not None:
            worker.join(timeout=10)
        if worker.is_alive():
            raise ServerError("本地 API 尚未完成收尾，请稍后重试")
        self._backend_thread = None
        log("本地 API 已停止" if not self._backend_error else "本地 API 已结束，请检查服务状态")


def open_site(url: str) -> bool:
    """用系统默认浏览器打开本地站点。"""
    try:
        return webbrowser.open(url, new=2)
    except Exception:  # noqa: BLE001
        return False


def open_external(url: str) -> bool:
    """用系统默认浏览器打开任意链接（腾讯文档预览等）。"""
    return open_site(url)

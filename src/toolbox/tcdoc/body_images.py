"""腾讯文档正文本地图像：只读 DOM → 无凭据下载 → 内容寻址缓存。

Owner: 本模块是 ``正文图片/`` 的唯一写入方。schema 2 的每页 .index.json
仅保存来源身份哈希及相对路径；不保存 URL、签名或登录态。图片与索引均为派生缓存，
不修改云端，旧文件不清理。archive 只引用结果，桌面与 Web 通过 safe_image_path 读取。

能力：AI 文档/普通文档的正文图像块与正文 img；有界滚动加载；复用当前页面
已成功加载的可信图床响应，缺失时匿名 HTTPS 下载，或读取页面内 blob/data。
不采附件/文件卡片图标、工具区、占位图，不支持 SVG、任意外链、
需附带账户凭据的图床、画布截图或绕过平台访问控制；单张失败保留明确状态。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import httpx

from . import browser_identity
from .http_api import SessionStopped

MAX_BYTES = 20 * 1024 * 1024
MAX_PAGE_BYTES = 128 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_SIDE = 32768
MAX_IMAGES = 200
MAX_SCROLLS = 40
MAX_REDIRECTS = 3
MAX_CAPTURE_IMAGES = 200
MAX_CAPTURE_BYTES = 128 * 1024 * 1024
MAX_INDEX_BYTES = 512 * 1024
_INDEX_GATE = threading.RLock()
_SELECTION_VERSION = 2
_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp",
               "BMP": ".bmp", "AVIF": ".avif"}
_HOSTS = ("docs.qq.com", "qpic.cn", "gtimg.com")
_IDENTITY_PARAMS = {"id", "fileid", "file_id", "imageid", "image_id", "md5", "sha256"}
_SELECTORS = {
    "aio": ("#sc-page-content", "#sc-page-edit-content", "#grid-root"),
    "doc": ("#workbench-content-container", "#grid-root"),
    "slide": ("#workbench-content-container",),
    "form": ("#workbench-content-container",),
    "pdf": ("#workbench-content-container",),
}
_SAFE_FILE = re.compile(r"^[0-9a-f]{64}\.(?:jpg|png|gif|webp|bmp|avif)$")


class BodyImagesCancelled(RuntimeError):
    """正文采集已取消；调用方不得把它降级成单页失败。"""


class _ImageInputUnaccounted(RuntimeError):
    """无法核实已读输入，不能降级成逐图失败后继续读取。"""


def _check_cancelled(is_cancelled=None) -> None:
    browser_identity.check_active()
    try:
        cancelled = bool(is_cancelled and is_cancelled())
    finally:
        browser_identity.check_active()
    if cancelled:
        raise BodyImagesCancelled("已取消正文采集")


def _emit(on_status, message: str) -> None:
    browser_identity.check_active()
    if on_status:
        try:
            on_status(message)
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001 - 状态回调不影响采集
            pass
        finally:
            browser_identity.check_active()


def _sha(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_nlink != 1) or stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def _scoped_path(relative_path: str, root: Path, *, must_exist: bool) -> Path:
    relative = str(relative_path or "")
    parts = PurePosixPath(relative).parts
    if ("\\" in relative or ":" in relative or len(parts) != 4
            or parts[0] != "正文图片"
            or any(not re.fullmatch(r"[0-9a-f]{64}", part) for part in parts[1:3])
            or not _SAFE_FILE.fullmatch(parts[3])):
        raise ValueError("正文图片路径无效")
    root = Path(root).absolute()
    if _is_link(root):
        raise ValueError("正文图片目录不允许链接")
    target = root.joinpath(*parts)
    cursor = root
    for part in parts:
        cursor = cursor / part
        if _is_link(cursor):
            raise ValueError("正文图片目录不允许链接")
    try:
        target.resolve().relative_to(root.resolve())
    except (ValueError, OSError) as exc:
        raise ValueError("正文图片路径越界") from exc
    if must_exist:
        if not target.is_file():
            raise ValueError("正文图片文件不存在")
        size = target.stat().st_size
        if size <= 0 or size > MAX_BYTES:
            raise ValueError("正文图片文件大小无效")
    return target


def _data_root() -> Path:
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    return Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]


def safe_image_path(relative_path, root=None) -> Path:
    """只允许受控目录内、无链接、有效后缀及大小的已存在图片。"""
    return _scoped_path(str(relative_path or ""), Path(root) if root is not None
                        else _data_root(), must_exist=True)


def _inspect_image(content: bytes, *, check=None) -> tuple[str, int, int]:
    from .image_probe import ImageProbeError, probe_image
    if not content or len(content) > MAX_BYTES:
        raise ValueError("图片为空或超过 20MB")
    try:
        result = probe_image(content, max_bytes=MAX_BYTES, max_pixels=MAX_PIXELS,
                             max_side=MAX_SIDE, check=check or browser_identity.check_active)
        return result["extension"], result["width"], result["height"]
    except ImageProbeError as exc:
        message = ("图片尺寸过大" if exc.reason in {"dimensions", "pixels", "frames"}
                   else "图片校验超时" if exc.reason == "timeout" else "图片损坏或格式不支持")
        raise ValueError(message) from None


def _task_scope():
    from .http_api import _JOB_IDENTITY
    return _JOB_IDENTITY.get()


def _consume_bytes(count, *, on_bytes=None):
    scope = _task_scope()
    if scope is not None:
        scope.consume_bytes(count)
    if on_bytes is not None:
        on_bytes(count)


def _reject_unaccounted_input(message):
    scope = _task_scope()
    if scope is not None:
        scope.stop()
    raise _ImageInputUnaccounted(message)


def _read_image_bytes(stream, *, check, on_bytes=None):
    chunks, size = [], 0
    while size <= MAX_BYTES:
        check()
        chunk = stream.read(min(65536, MAX_BYTES + 1 - size))
        if not chunk:
            break
        size += len(chunk)
        if on_bytes is not None:
            on_bytes(len(chunk))
        check()
        chunks.append(chunk)
    return b"".join(chunks)


def _allowed_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return (parsed.scheme == "https" and parsed.username is None
                and parsed.password is None and parsed.port in (None, 443)
                and any(host == base or host.endswith("." + base) for base in _HOSTS))
    except ValueError:
        return False


class ImageCapture:
    """复用此页面已经收到的图像响应，绝不重发浏览器请求或读取账户请求头。

    response 事件只登记受限的响应引用；DOM 明确需要该图时才读取响应体。
    缓存只在内存中按完整 URL 的哈希关联，且必须通过内容类型/实际解码检查。
    """

    def __init__(self, page):
        self._scope = browser_identity.current_scope()
        self._page = page
        self._pending = OrderedDict()
        self._bodies = OrderedDict()
        self._ready = set()
        self._bytes = 0
        self._closed = False
        self._handler = self._on_response
        self._finished_handler = self._on_finished
        try:
            page.on("response", self._handler)
            self._check_scope()
            page.on("requestfinished", self._finished_handler)
            self._check_scope()
        except SessionStopped as exc:
            self.close()
            self._scope.stop(type(exc))
        except Exception:
            self.close()
            self._scope.stop()

    def _check_scope(self) -> None:
        active = browser_identity.current_scope()
        if active is not self._scope:
            active.stop()
        self._scope.check()

    def _event_check(self) -> bool:
        """事件泵仅锁存失败；同步消费点再传播同一任务的安全错误。"""
        try:
            # Playwright 的 EventGreenlet 不继承主流程 ContextVar。事件只核
            # 固定实例的 scope；同步 get 仍要求当前流程使用同一个 scope。
            self._scope.check()
            return True
        except SessionStopped as exc:
            try:
                self._scope.stop(type(exc))
            except SessionStopped:
                pass
            self._pending.clear()
            self._bodies.clear()
            self._ready.clear()
            self._bytes = 0
            return False

    def _on_response(self, response) -> None:
        if self._closed or not self._event_check():
            return
        try:
            if (response.status != 200 or response.request.resource_type != "image"
                    or not _allowed_url(response.url)):
                return
            headers = response.headers
            content_type = str(headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if not content_type.startswith("image/") or content_type == "image/svg+xml":
                return
            length = int(headers.get("content-length") or 0)
            if length < 0 or length > MAX_BYTES:
                return
            key = _sha(str(response.url))
            self._pending[key] = response
            self._pending.move_to_end(key)
            while len(self._pending) > MAX_CAPTURE_IMAGES:
                old_key, _old_response = self._pending.popitem(last=False)
                self._ready.discard(old_key)
        except SessionStopped as exc:
            try:
                self._scope.stop(type(exc))
            except SessionStopped:
                pass
        except Exception:  # noqa: BLE001 - 不打印响应/地址/请求头
            return
        finally:
            self._event_check()

    def _on_finished(self, request) -> None:
        if self._closed or not self._event_check():
            return
        try:
            key = _sha(str(request.url))
            if key in self._pending:
                self._ready.add(key)
        except SessionStopped as exc:
            try:
                self._scope.stop(type(exc))
            except SessionStopped:
                pass
        except Exception:  # noqa: BLE001 - 请求已销毁时不影响采集
            return
        finally:
            self._event_check()

    def get(self, url: str, is_cancelled=None, *, check=None, on_bytes=None) -> bytes | None:
        """仅返回当前 DOM 使用的同一来源的已加载原始图像字节。"""
        def checkpoint():
            _check_cancelled(is_cancelled)
            if check is not None:
                check()
        self._check_scope()
        checkpoint()
        if self._closed or not _allowed_url(url):
            return None
        key = _sha(url)
        cached = self._bodies.get(key)
        if cached is not None:
            if on_bytes is not None:
                on_bytes(len(cached))
            self._bodies.move_to_end(key)
            self._check_scope()
            return cached
        if key in self._pending and key not in self._ready:
            # response 事件发生在响应头到达时。仅在请求确已结束后读 body，
            # 避免未完成的长响应阻塞取消；短暂等待让浏览器处理在途的原图。
            deadline = time.monotonic() + 1.5
            while key not in self._ready and time.monotonic() < deadline:
                checkpoint()
                try:
                    self._page.wait_for_timeout(100)
                    self._check_scope()
                except SessionStopped:
                    raise
                except Exception:
                    self._check_scope()
                    return None
            if key not in self._ready:
                return None
        response = self._pending.pop(key, None)
        self._ready.discard(key)
        if response is None:
            return None
        try:
            try:
                content = response.body()
            except SessionStopped:
                raise
            except BodyImagesCancelled:
                raise
            except Exception:
                # Opaque browser IPC failures cannot prove how much input was read.
                _reject_unaccounted_input("页面内图片读取失败")
            if not isinstance(content, bytes):
                _reject_unaccounted_input("页面内图片数据无效")
            _consume_bytes(len(content), on_bytes=on_bytes)
            checkpoint()
            if not content or len(content) > MAX_BYTES:
                return None
            _inspect_image(content, check=checkpoint)
            self._check_scope()
            if len(content) > MAX_CAPTURE_BYTES:
                return None
            while self._bodies and (self._bytes + len(content) > MAX_CAPTURE_BYTES
                                    or len(self._bodies) >= MAX_CAPTURE_IMAGES):
                _old_key, old_content = self._bodies.popitem(last=False)
                self._bytes -= len(old_content)
            self._bodies[key] = content
            self._bytes += len(content)
            self._check_scope()
            return content
        except SessionStopped:
            raise
        except BodyImagesCancelled:
            raise
        except _ImageInputUnaccounted:
            raise
        except Exception:  # noqa: BLE001 - 拒绝坏图，不把 URL 或平台错误写进结果
            self._check_scope()
            checkpoint()
            return None

    def close(self) -> None:
        """解除此实例安装的监听并释放字节，不关闭页面或浏览器。"""
        if self._closed:
            return
        self._closed = True
        for event, handler in (("response", self._handler),
                               ("requestfinished", self._finished_handler)):
            try:
                self._page.remove_listener(event, handler)
            except Exception:  # noqa: BLE001 - 页面已关闭时仍清空内存
                pass
        self._pending.clear()
        self._bodies.clear()
        self._ready.clear()
        self._bytes = 0
        self._page = None


def capture_page_responses(page) -> ImageCapture:
    """必须在 page.goto 前安装；同一页面跨子页复用，最终调用 close。"""
    return ImageCapture(page)


def _identity(source: dict) -> str:
    url = str(source.get("src") or "")
    if re.fullmatch(r'tcdoc-generated:/[0-9a-f]{64}', url):
        return _sha('generated:' + url.rsplit('/', 1)[1])
    try:
        parsed = urlsplit(url)
    except ValueError:
        return _sha("invalid:" + url)
    if parsed.scheme in ("http", "https"):
        query = sorted((key.lower(), value) for key, value in parse_qsl(parsed.query)
                       if key.lower() in _IDENTITY_PARAMS)
        return _sha((parsed.hostname or "").lower() + parsed.path + "?" + urlencode(query))
    if parsed.scheme == "data":
        return _sha(url)
    # blob URL 随浏览器会话改变，以正文块身份/DOM位置稳定关联旧的成功结果。
    return _sha("embedded:" + str(source.get("node") or ""))


def _generated_content(source):
    """Accept only bounded, content-bound raster output from the canvas parser.

    The bytes still pass the normal isolated image decoder before publication;
    this private scheme can never become a network or filesystem target.
    """
    from .aio_canvas import MAX_PNG_BYTES, MAX_SIDE, MAX_PIXELS
    import struct
    value = source.get('content')
    url = source.get('src')
    if (type(url) is not str or not re.fullmatch(r'tcdoc-generated:/[0-9a-f]{64}', url)
            or type(value) is not bytes or not 33 <= len(value) <= min(MAX_BYTES, MAX_PNG_BYTES)
            or not value.startswith(b'\x89PNG\r\n\x1a\n')
            or value[8:16] != b'\0\0\0\rIHDR'
            or _sha(value) != url.rsplit('/', 1)[1]):
        raise ValueError('正文图片来源无效')
    width, height = struct.unpack('>II', value[16:24])
    if not 0 < width <= MAX_SIDE or not 0 < height <= MAX_SIDE or width * height > MAX_PIXELS:
        raise ValueError('正文图片来源无效')
    return value


def _http_image(url: str, is_cancelled=None, *, check=None, deadline=None, on_bytes=None) -> bytes:
    deadline = min(time.monotonic() + 30, deadline if deadline is not None else float("inf"))
    def checkpoint():
        _check_cancelled(is_cancelled)
        if check is not None:
            check()
        if time.monotonic() >= deadline:
            raise ValueError("图片下载超时")
    headers = {"Accept": "image/*", "User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity",
               "Referer": "https://docs.qq.com/"}
    for redirect in range(MAX_REDIRECTS + 1):
        checkpoint()
        if not _allowed_url(url):
            raise ValueError("非受支持的腾讯图床地址")
        try:
            # 每跳独立匿名请求：不复用浏览器 context，也不接受上一跳响应的票据。
            scope = _task_scope()
            remaining = min(8, deadline - time.monotonic(),
                            scope.remaining() if scope is not None else float("inf"))
            if remaining <= 0:
                raise ValueError("图片下载超时")
            with ExitStack() as response_scope:
                with scope.effect() if scope is not None else nullcontext():
                    if scope is not None:
                        scope.reserve_request()
                        remaining = min(remaining, scope.remaining())
                    response = response_scope.enter_context(httpx.stream(
                        "GET", url, headers=headers, timeout=remaining,
                        follow_redirects=False, trust_env=False))
                checkpoint()
                # 此链路每跳都匿名；图床拒绝不构成原账户身份失效的证据。
                # 非 200 仅失败当前图片，任务身份仍由 checkpoint 独立核验。
                if response.status_code in (301, 302, 303, 307, 308):
                    if redirect == MAX_REDIRECTS:
                        raise ValueError("图片重定向次数过多")
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("图片重定向地址缺失")
                    url = urljoin(url, location)
                    continue
                if response.status_code != 200:
                    raise ValueError(f"图片请求未成功（{response.status_code}）")
                if str(response.headers.get("content-encoding", "identity")).lower() not in ("", "identity"):
                    raise ValueError("返回内容不是图片")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if content_type and not (content_type.startswith("image/")
                                         or content_type == "application/octet-stream"):
                    raise ValueError("返回内容不是图片")
                length = response.headers.get("content-length")
                if length is not None and (not length.isascii() or not length.isdecimal()
                        or len(length) > 12 or not 0 <= int(length) <= MAX_BYTES):
                    raise ValueError("图片超过 20MB")
                declared = int(length) if length is not None else None
                chunks, size = [], 0
                for chunk in response.iter_raw(65536):
                    _consume_bytes(len(chunk), on_bytes=on_bytes)
                    checkpoint()
                    size += len(chunk)
                    if size > MAX_BYTES or (declared is not None and size > declared):
                        raise ValueError("图片超过 20MB")
                    chunks.append(chunk)
                checkpoint()
                if declared is not None and size != declared:
                    raise ValueError("图片网络请求失败")
                return b"".join(chunks)
        except SessionStopped:
            raise
        except httpx.TimeoutException as exc:
            _check_cancelled(is_cancelled)
            raise ValueError("图片下载超时") from exc
        except httpx.HTTPError as exc:
            _check_cancelled(is_cancelled)
            raise ValueError("图片网络请求失败") from exc
    raise ValueError("图片重定向次数过多")


_EMBEDDED_JS = """async ({src, limit}) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    let size = 0;
    try {
        if (!(src.startsWith('blob:') || src.startsWith('data:image/')))
            return {error: 'source', bytes: size};
        const response = await fetch(src, {credentials: 'omit', redirect: 'error', signal: controller.signal});
        if (!response.ok) return {error: 'response', bytes: size};
        const reader = response.body.getReader();
        const chunks = [];
        while (true) {
            const next = await reader.read();
            if (next.done) break;
            size += next.value.length;
            if (size > limit) { await reader.cancel(); return {error: 'large', bytes: size}; }
            chunks.push(next.value);
        }
        const blob = new Blob(chunks);
        return await new Promise(resolve => {
            const file = new FileReader();
            const timeout = setTimeout(() => { file.abort(); resolve({error: 'timeout', bytes: size}); }, 5000);
            file.onload = () => { clearTimeout(timeout); resolve({data: String(file.result).split(',')[1] || '', bytes: size}); };
            file.onerror = () => { clearTimeout(timeout); resolve({error: 'read', bytes: size}); };
            file.readAsDataURL(blob);
        });
    } catch (_) { return {error: 'read', bytes: size}; }
    finally { clearTimeout(timer); }
}"""


def _embedded_image(page, url: str, is_cancelled=None, *, check=None, on_bytes=None) -> bytes:
    _check_cancelled(is_cancelled)
    if check is not None:
        check()
    if len(url) > MAX_BYTES * 4 // 3 + 1024:
        raise ValueError("图片超过 20MB")
    try:
        result = page.evaluate(_EMBEDDED_JS, {"src": url, "limit": MAX_BYTES})
    except SessionStopped:
        raise
    except BodyImagesCancelled:
        raise
    except Exception:
        _reject_unaccounted_input("页面内图片读取失败")
    finally:
        _check_cancelled(is_cancelled)
        if check is not None:
            check()
    count = result.get("bytes") if isinstance(result, dict) else None
    if type(count) is not int or not 0 <= count <= 2 ** 53 - 1:
        # Without an accountable read result, continuing could reset a failed attempt.
        _reject_unaccounted_input("页面内图片数据无效")
    _consume_bytes(count, on_bytes=on_bytes)
    if result.get("error"):
        raise ValueError("页面内图片读取失败")
    encoded = result.get("data")
    if not isinstance(encoded, str) or len(encoded) > MAX_BYTES * 4 // 3 + 8:
        _reject_unaccounted_input("页面内图片数据无效")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        _reject_unaccounted_input("页面内图片数据无效")
    if count != len(content):
        if len(content) > count:
            _consume_bytes(len(content) - count, on_bytes=on_bytes)
        _reject_unaccounted_input("页面内图片数据无效")
    if len(content) > MAX_BYTES:
        raise ValueError("图片超过 20MB")
    return content


_SOURCES_JS = r"""({selectors, max, position, sourceLimit}) => {
    const root = selectors.map(s => document.querySelector(s)).find(Boolean);
    if (!root) return {items: [], missing: true};
    let scroller = root;
    while (scroller && scroller !== document.documentElement) {
        const style = getComputedStyle(scroller);
        if (scroller.scrollHeight > scroller.clientHeight + 8 && /(auto|scroll)/.test(style.overflowY)) break;
        scroller = scroller.parentElement;
    }
    scroller = scroller || document.scrollingElement || document.documentElement;
    if (position !== null) scroller.scrollTop = position;
    const items = []; let sourceChars = 0;
    if (max === 0) return {items, top: scroller.scrollTop};
    const append = item => {
        sourceChars += item.src.length;
        if (sourceChars > sourceLimit) return false;
        items.push(item); return true;
    };
    const metadata = element => ['class', 'data-type', 'data-block-type', 'data-node-type',
        'data-tid', 'data-testid', 'role'].map(key => element.getAttribute(key) || '').join(' ');
    const imageBlock = element => /(?:^|[\s_-])(?:image|img|picture|photo)(?:[\s_-]|$)|image(?:block|container|wrapper|content)/i.test(metadata(element));
    const excluded = element => {
        for (let parent = element, depth = 0; parent && depth < 14; parent = parent.parentElement, depth++) {
            if (parent !== root && /^(BUTTON|NAV|ASIDE)$/.test(parent.tagName || '')) return true;
            const value = metadata(parent);
            if (/(?:^|[\s_-])(?:attachment|attach|file|icon|avatar|toolbar|sidebar|menu|tooltip|popover|placeholder|loading|spinner|skeleton|emoji|resize|handle|comment)(?:[\s_-]|$)|(?:file|attachment)(?:card|preview|icon|wrapper|block)|(?:toolbar|avatar|placeholder|skeleton)/i.test(value)) return true;
            if (parent.matches('a[download],[role="toolbar"],[role="menu"],[role="tooltip"]')) return true;
            if (parent === root) break;
        }
        return false;
    };
    const decorativeUrl = src => {
        if (/^data:image\/(?:svg|x-icon)/i.test(src)) return true;
        try {
            const path = new URL(src, location.href).pathname;
            return /(?:^|\/)(?:icons?|file[-_]?icons?|filetypes?|attachment[-_]?icons?|placeholders?|loading|spinner|emoji)(?:\/|[_.-])|\.(?:svg|ico)$/i.test(path)
                || /(?:^|[/_.-])(?:file[-_]?type|attach[-_]?file|default[-_]?file)(?:[/_.-]|$)/i.test(path);
        } catch (_) { return true; }
    };
    // 背景图只检查显式图像节点，不再扫描正文内所有元素的背景样式。
    const candidates = 'img,[data-block-type],[data-node-type],[data-type],[data-tid],[class*="image"],[class*="Image"],[class*="picture"],[class*="photo"]';
    const elements = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
    let visited = 0, candidate;
    while ((candidate = walker.nextNode())) {
        if (++visited > 120000) return {items: [], oversized: true};
        if (candidate.matches(candidates)) {
            if (elements.length >= 12000) return {items: [], oversized: true};
            elements.push(candidate);
        }
    }
    for (let index = 0; index < elements.length && items.length < max; index++) {
        const element = elements[index];
        if (excluded(element)) continue;
        const style = getComputedStyle(element);
        if (style.display === 'none' || style.visibility === 'hidden') continue;
        const rect = element.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const block = element.closest('[data-block-id]');
        const node = (block ? block.getAttribute('data-block-id') : '') + ':' + index;
        let explicit = imageBlock(element);
        for (let parent = element.parentElement, depth = 0; !explicit && parent && parent !== root && depth < 6;
             parent = parent.parentElement, depth++) explicit = imageBlock(parent);
        if (element.tagName === 'IMG') {
            const lazy = element.getAttribute('data-src') || element.getAttribute('data-original') || element.getAttribute('data-lazy-src') || '';
            const declared = (element.getAttribute('src') || '').trim();
            // 空 src 的 DOM 属性会解析成当前文档 URL，不能当作图片下载。
            let src = element.currentSrc || (declared ? element.src : '') || lazy;
            if (lazy && (!src || decorativeUrl(src) || (element.naturalWidth <= 2 && element.naturalHeight <= 2))) src = lazy;
            if (!src || decorativeUrl(src)) continue;
            const width = element.naturalWidth || rect.width, height = element.naturalHeight || rect.height;
            if (!lazy && width <= 2 && height <= 2) continue;
            if (!explicit && ((width <= 64 && height <= 64) || (rect.width <= 64 && rect.height <= 64))) continue;
            if (/\.(?:docx?|xlsx?|pptx?|pdf|zip|rar|7z)(?:\s|$)/i.test(element.alt || '')) continue;
            try { src = new URL(src, location.href).href; } catch (_) { continue; }
            if (!append({src, node, classification: 'body-image-v2'}))
                return {items: [], oversized: true};
            continue;
        }
        if (!imageBlock(element)) continue;
        const background = style.backgroundImage || '';
        const matcher = /url\(["']?([^"')]+)["']?\)/g;
        let match;
        while ((match = matcher.exec(background)) && items.length < max) {
            try {
                const src = new URL(match[1], location.href).href;
                if (!decorativeUrl(src) && !append({src, node: node + ':bg', classification: 'body-image-v2'}))
                    return {items: [], oversized: true};
            } catch (_) {}
        }
    }
    return {items, top: scroller.scrollTop, height: scroller.clientHeight,
            end: scroller.scrollHeight, atEnd: scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 4};
}"""


def _page_sources(page, doc: dict, is_cancelled=None, *, check=None, deadline=None) -> list[dict]:
    selectors = list(_SELECTORS.get(str(doc.get("kind") or "").lower(), ()))
    if "#workbench-content-container" not in selectors:
        selectors.append("#workbench-content-container")
    sources, seen, original = [], set(), None
    source_chars = 0
    complete, last_end = False, None
    deadline = min(time.monotonic() + 12, deadline if deadline is not None else float("inf"))
    def checkpoint():
        _check_cancelled(is_cancelled)
        if check is not None:
            check()
    def arguments(maximum, position):
        return {"selectors": selectors, "max": maximum, "position": position,
                "sourceLimit": MAX_BYTES * 4 // 3 + 1024}
    try:
        position = None
        for step in range(MAX_SCROLLS):
            checkpoint()
            if position is not None:
                page.evaluate(_SOURCES_JS, arguments(0, position))
                checkpoint()
                page.wait_for_timeout(180)
                checkpoint()
            result = page.evaluate(_SOURCES_JS, arguments(MAX_IMAGES + 1, None))
            checkpoint()
            if not isinstance(result, dict) or result.get("missing"):
                raise RuntimeError("正文图片容器未能读取")
            if result.get("oversized"):
                raise RuntimeError("正文图片来源超过采集限制")
            if original is None:
                original = result.get("top", 0)
                if original:
                    position = 0
                    continue
            for source in result.get("items") or []:
                if not isinstance(source, dict) or not source.get("src"):
                    continue
                identity = _identity(source)
                if identity not in seen:
                    source_chars += len(str(source["src"]))
                    if source_chars > MAX_BYTES * 4 // 3 + 1024:
                        raise RuntimeError("正文图片来源超过采集限制")
                    sources.append(source)
                    seen.add(identity)
            if len(sources) > MAX_IMAGES:
                raise RuntimeError("正文图片未完整读取（超过单页图片上限）")
            current_end = (result.get("end"), len(sources))
            if result.get("atEnd") and current_end == last_end:
                complete = True
                break
            if time.monotonic() >= deadline:
                break
            last_end = current_end if result.get("atEnd") else None
            position = float(result.get("top") or 0) + max(200, float(result.get("height") or 600) * .8)
    finally:
        if original is not None:
            browser_identity.check_active()
            try:
                page.evaluate(_SOURCES_JS, arguments(0, original))
                browser_identity.check_active()
            except SessionStopped:
                raise
            except Exception:  # noqa: BLE001 - 页面消失时不遮盖取消/原错误
                browser_identity.check_active()
    if not complete:
        raise RuntimeError("正文图片未完整读取（达到滚动限制）")
    return sources


def _index_path(folder: Path, root: Path) -> Path:
    # 检查目录时借用合法图片名，索引不向读取端暴露。
    relative = folder.relative_to(root).as_posix() + "/" + "0" * 64 + ".png"
    _scoped_path(relative, root, must_exist=False)
    target = folder / ".index.json"
    if _is_link(target):
        raise ValueError("正文图片索引不允许链接")
    return target


@contextmanager
def _index_gate(target: Path, check):
    """Serialize each index's read/merge/replace across cooperating processes."""
    from toolbox.durable_io import exclusive_file_lock
    from .resource_guard import reserve
    check()
    scope = _task_scope()
    timeout = min(5.0, scope.remaining() / 2) if scope is not None else 5.0
    lock = target.with_name(".index.lock")
    if _is_link(lock):
        raise ValueError("正文图片索引不允许链接")
    with _INDEX_GATE, reserve(1, check=check), exclusive_file_lock(lock, timeout=timeout):
        check()
        if _is_link(lock) or _is_link(target) or _is_link(target.parent):
            raise ValueError("正文图片索引不允许链接")
        yield
        check()


def _load_index(target: Path, check) -> dict:
    check()
    if _is_link(target):
        raise ValueError("正文图片索引不允许链接")
    if not target.is_file():
        return {}
    try:
        with target.open("rb") as stream:
            data = stream.read(MAX_INDEX_BYTES + 1)
        check()
        if len(data) > MAX_INDEX_BYTES:
            return {}
        saved = json.loads(data.decode("utf-8"))
        images = saved.get("images", {}) if saved.get("schema") == _SELECTION_VERSION else {}
        return images if isinstance(images, dict) else {}
    except (OSError, ValueError, AttributeError, RecursionError):
        check()
        return {}


def _atomic_write(target: Path, content: bytes, *, replace=False, check=None) -> None:
    from .resource_guard import ResourceLimitError, reserve
    checkpoint = check or browser_identity.check_active
    checkpoint()
    try:
        with reserve(len(content), check=checkpoint):
            _atomic_write_reserved(target, content, replace=replace, check=checkpoint)
    except ResourceLimitError:
        scope = _task_scope()
        if scope is not None:
            scope.stop()
        raise


def _atomic_write_reserved(target, content, *, replace, check):
    check()
    target.parent.mkdir(parents=True, exist_ok=True)
    check()
    if _is_link(target) or _is_link(target.parent):
        raise ValueError("正文图片目录不允许链接")
    fd, temporary = tempfile.mkstemp(prefix=".body-", suffix=".part", dir=target.parent)
    owned = os.fstat(fd)
    owned = (owned.st_dev, owned.st_ino)
    failed = False
    try:
        stream = os.fdopen(fd, "wb")
        fd = None  # fdopen 成功后描述符所有权才交给 stream。
        with stream:
            check()
            stream.write(content)
            check()
            stream.flush()
            os.fsync(stream.fileno())
        check()
        current = Path(temporary).lstat()
        if (_is_link(Path(temporary)) or (current.st_dev, current.st_ino) != owned
                or _is_link(target) or _is_link(target.parent)):
            raise ValueError("图片缓存校验失败")
        scope = _task_scope()
        with scope.effect() if scope is not None else nullcontext():
            check()
            if replace:
                os.replace(temporary, target)
            elif os.name == "nt":
                os.rename(temporary, target)  # Atomic publication without clobbering existing content.
            else:
                os.link(temporary, target)
                Path(temporary).unlink()
        check()
    except BaseException:
        failed = True
        raise
    finally:
        cleanup_error = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError as exc:
                cleanup_error = exc
        try:
            part = Path(temporary)
            if part.exists():
                current = part.lstat()
                if (_is_link(part) or (current.st_dev, current.st_ino) != owned):
                    raise OSError("图片临时文件不可用")
                part.unlink()
        except OSError as exc:
            cleanup_error = cleanup_error or exc
        if cleanup_error is not None and not failed:
            raise cleanup_error


@browser_identity.browser_task(safe_errors=(BodyImagesCancelled,))
def collect_page_images(page, doc: dict, page_id, on_status=None, is_cancelled=None,
                        capture=None, *, sources=None) -> list[dict]:
    """抓取一页正文图片；单图失败返回占位，取消直接传播，文字不被替换。"""
    deadline = time.monotonic() + 120
    from .resource_guard import ResourceLimitError
    results, total_bytes, updates = [], 0, {}
    def check_page_budget(*, before_read=False):
        _check_cancelled(is_cancelled)
        if (time.monotonic() >= deadline or total_bytes > MAX_PAGE_BYTES
                or (before_read and total_bytes >= MAX_PAGE_BYTES)):
            raise ValueError("已达到单页图片采集限额")
    def consume_page_bytes(count):
        nonlocal total_bytes
        total_bytes += count
        check_page_budget()

    _check_cancelled(is_cancelled)
    if capture is not None:
        if not isinstance(capture, ImageCapture):
            browser_identity.current_scope().stop()
        capture._check_scope()
    if sources is None:
        sources = _page_sources(page, doc, is_cancelled, check=check_page_budget, deadline=deadline)
    else:
        # HTTP body blocks supply explicit image references, never page-script
        # blobs or account headers. Validate again at the download boundary.
        from .body_preview import validate_doc
        validate_doc(doc)
        if (page is not None or capture is not None or type(page_id) is not str
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', page_id)
                or type(sources) is not list or len(sources) > MAX_IMAGES):
            raise ValueError("正文图片来源无效")
        checked_sources, identities, generated_bytes = [], set(), 0
        from .aio_blocks import MAX_GENERATED_BYTES
        for source in sources:
            check_page_budget()
            if (type(source) is not dict or type(source.get('src')) is not str
                    or not 0 < len(source['src']) <= 4096):
                raise ValueError("非受支持的腾讯图床地址")
            generated = source['src'].startswith('tcdoc-generated:/')
            if generated:
                content = _generated_content(source)
                generated_bytes += len(content)
                if generated_bytes > min(MAX_PAGE_BYTES, MAX_GENERATED_BYTES):
                    raise ValueError('已达到单页图片采集限额')
            elif not _allowed_url(source['src']) or 'content' in source:
                raise ValueError("非受支持的腾讯图床地址")
            node = source.get('node', '')
            if type(node) is not str or len(node) > 256 or any(ord(c) < 32 for c in node):
                raise ValueError("正文图片来源无效")
            selected = {'src': source['src'], 'node': node, 'classification': 'body-image-v2'}
            if generated:
                selected['content'] = content
            identity = _identity(selected)
            if identity not in identities:
                identities.add(identity)
                checked_sources.append(selected)
        sources = checked_sources
        if not sources:
            return []
    check_page_budget()
    root = _data_root().absolute()
    folder = root / "正文图片" / _sha(str(doc.get("key") or doc.get("url") or "document")) / _sha(str(page_id))
    index_path = _index_path(folder, root)
    with _INDEX_GATE:
        cache = _load_index(index_path, check_page_budget)
    check_page_budget()

    for number, source in enumerate(sources, 1):
        _check_cancelled(is_cancelled)
        key = _identity(source)
        item = {"key": key, "name": f"图片_{number:03d}", "path": "", "status": "failed",
                "error": "", "width": 0, "height": 0, "classification": "body-image-v2"}
        _emit(on_status, f"正在保存正文图片 {number}/{len(sources)}")
        try:
            check_page_budget(before_read=True)
            previous = cache.get(key)
            if (isinstance(previous, dict) and previous.get("classification") == "body-image-v2"
                    and str(previous.get("path") or "").startswith(
                    folder.relative_to(root).as_posix() + "/")):
                try:
                    cached = safe_image_path(previous.get("path"), root)
                    with cached.open("rb") as stream:
                        content = _read_image_bytes(stream, check=check_page_budget,
                                                    on_bytes=consume_page_bytes)
                    _check_cancelled(is_cancelled)
                    check_page_budget()
                    ext, width, height = _inspect_image(content, check=check_page_budget)
                    check_page_budget()
                    if cached.stem != _sha(content) or cached.suffix != ext:
                        raise ValueError("图片缓存校验失败")
                    item.update(path=cached.relative_to(root).as_posix(), status="downloaded",
                                width=width, height=height, name=item["name"] + ext)
                    _check_cancelled(is_cancelled)
                    results.append(item)
                    continue
                except (ValueError, OSError):
                    browser_identity.check_active()
                    check_page_budget()
            check_page_budget(before_read=True)
            url = str(source.get("src") or "")
            content = None
            if url.startswith('tcdoc-generated:/'):
                content = _generated_content(source)
                _consume_bytes(len(content), on_bytes=consume_page_bytes)
            elif capture is not None:
                content = capture.get(url, is_cancelled, check=check_page_budget,
                                      on_bytes=consume_page_bytes)
            if content is None:
                check_page_budget(before_read=True)
                content = (_embedded_image(page, url, is_cancelled, check=check_page_budget,
                                           on_bytes=consume_page_bytes)
                           if url.startswith(("blob:", "data:")) else
                           _http_image(url, is_cancelled, check=check_page_budget, deadline=deadline,
                                       on_bytes=consume_page_bytes))
            _check_cancelled(is_cancelled)
            check_page_budget()
            ext, width, height = _inspect_image(content, check=check_page_budget)
            check_page_budget()
            relative = (folder.relative_to(root) / (_sha(content) + ext)).as_posix()
            target = _scoped_path(relative, root, must_exist=False)
            _check_cancelled(is_cancelled)
            if not target.exists():
                try:
                    _atomic_write(target, content, check=check_page_budget)
                except FileExistsError:
                    # A concurrent publisher may have completed the same immutable blob.
                    _scoped_path(relative, root, must_exist=True)
                    with target.open("rb") as stream:
                        if _read_image_bytes(stream, check=check_page_budget,
                                             on_bytes=consume_page_bytes) != content:
                            raise ValueError("图片缓存校验失败") from None
            else:
                # 内容寻址文件不可被静默覆盖；已存在时必须验证一致。
                if not target.is_file():
                    raise ValueError("图片缓存校验失败")
                with target.open("rb") as stream:
                    existing = _read_image_bytes(stream, check=check_page_budget,
                                                 on_bytes=consume_page_bytes)
                if existing != content:
                    raise ValueError("图片缓存校验失败")
            _check_cancelled(is_cancelled)
            item.update(path=relative, status="downloaded", width=width, height=height,
                        name=item["name"] + ext)
            updates[key] = {key: value for key, value in item.items() if key != "error"}
        except SessionStopped:
            raise
        except BodyImagesCancelled:
            raise
        except _ImageInputUnaccounted:
            raise
        except ResourceLimitError:
            scope = _task_scope()
            if scope is not None:
                scope.stop()
            raise
        except ValueError as exc:
            browser_identity.check_active()
            item["error"] = str(exc) if str(exc) in {
                "图片为空或超过 20MB", "不支持的图片格式", "图片尺寸过大", "图片损坏或格式不支持", "图片校验超时",
                "非受支持的腾讯图床地址", "图片重定向次数过多", "图片重定向地址缺失", "返回内容不是图片",
                "图片超过 20MB", "图片下载超时", "图片网络请求失败", "页面内图片读取失败",
                "页面内图片数据无效", "已达到单页图片采集限额", "图片缓存校验失败"} else "图片保存失败"
            if re.fullmatch(r"图片请求未成功（\d{3}）", str(exc)):
                item["error"] = str(exc)
        except Exception:  # noqa: BLE001 - 不转储 URL/浏览器响应或平台凭据
            browser_identity.check_active()
            item["error"] = "图片保存失败"
        results.append(item)
    _check_cancelled(is_cancelled)
    if sources:
        try:
            with _index_gate(index_path, check_page_budget):
                merged = _load_index(index_path, check_page_budget)
                merged.update(updates)
                encoded = json.dumps({"schema": _SELECTION_VERSION, "images": merged}, ensure_ascii=False).encode("utf-8")
                if len(encoded) > MAX_INDEX_BYTES:
                    raise ValueError("正文图片索引超过采集限制")
                _atomic_write(index_path, encoded, replace=True, check=check_page_budget)
        except ResourceLimitError:
            scope = _task_scope()
            if scope is not None:
                scope.stop()
            raise
        except (OSError, ValueError):
            browser_identity.check_active()
            _emit(on_status, "正文图片已保存，缓存索引未能更新")
    _check_cancelled(is_cancelled)
    return results

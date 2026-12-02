"""Platform-scoped bounded network boundary for NetEase download fallback.

No account store is imported, no cookies persist, and audio is streaming only.
Legacy music clients are unchanged outside this explicitly entered scope.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import math
import re
import ssl
import time
from urllib.parse import unquote, urlsplit, urlunsplit
import httpx

MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_AUDIO_BYTES = 512 * 1024 * 1024
MAX_COVER_BYTES = 20 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_MAX_REQUESTS = 32
_METADATA_ROUTES = {
    ("www.kuwo.cn", "/search/searchMusicBykeyWord"): ("kuwo", "json"),
    ("m.kuwo.cn", "/newh5/singles/songinfoandlrc"): ("kuwo", "json"),
    ("mobilecdn.kugou.com", "/api/v3/search/song"): ("kugou", "json"),
    ("mobilecdn.kugou.com", "/api/v3/song/info"): ("kugou", "json"),
    ("m.kugou.com", "/app/i/getSongInfo.php"): ("kugou", "json"),
}
# Existing platform-specific cover policy in toolbox/webui_music_resolve.py.
_COVER_HOSTS = {
    "kuwo": ({f"img{n}.kuwo.cn" for n in range(1, 5)}
             | {f"img{n}.kwcdn.kuwo.cn" for n in range(1, 5)} | {"star.kuwo.cn"}),
    "kugou": {"imge.kugou.com", "imgessl.kugou.com", "singerimg.kugou.com"},
}
# Unknown audio targets fail closed until their concrete CDN policy is reviewed.
_AUDIO_HOST_PATTERNS = {"kuwo": (), "kugou": ()}
_AUDIO_EXTENSIONS = (".mp3", ".flac", ".ape", ".m4a", ".aac", ".ogg", ".wma", ".wav")
_COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_JSON_TYPES = {"application/json", "text/json", "text/plain", "text/javascript", "application/javascript"}


class FallbackNetworkError(ValueError):
    """Terminal guard failure; messages never contain request data."""
    error_code = "unsafe_target"


class FallbackParseError(FallbackNetworkError):
    error_code = "parse_changed"


class FallbackConnectionError(FallbackNetworkError):
    error_code = "network"


class FallbackCancelled(FallbackNetworkError):
    error_code = "cancelled"

    def __init__(self):
        super().__init__("下载已取消，已完成文件保留")


@dataclass
class _Scope:
    is_cancelled: object = None
    platform: str | None = None
    active: bool = True
    cancelled: bool = False
    requests: int = 0
    failure: FallbackNetworkError | None = None
    streams: set = field(default_factory=set, repr=False)

    def fail(self, error):
        if (self.failure is None
                or (isinstance(self.failure, FallbackConnectionError)
                    and not isinstance(error, FallbackConnectionError))):
            self.failure = error
        return self.failure

    def check(self):
        if not self.active:
            raise FallbackNetworkError("换源网络作用域已结束")
        if not self.cancelled and self.is_cancelled is not None:
            try:
                self.cancelled = bool(self.is_cancelled())
            except Exception:
                self.cancelled = True
        if self.cancelled:
            raise FallbackCancelled()
        if self.failure is not None:
            raise self.failure


_scope: ContextVar[_Scope | None] = ContextVar("netease_fallback_network", default=None)


@contextmanager
def netease_fallback_network(is_cancelled=None, platform=None):
    """Yield sticky state so callers can detect swallowed adapter failures."""
    if is_cancelled is not None and not callable(is_cancelled):
        raise FallbackNetworkError("下载取消参数无效")
    if platform not in (None, "kuwo", "kugou"):
        raise FallbackNetworkError("换源平台不在受控范围")
    state = _Scope(is_cancelled=is_cancelled, platform=platform)
    token = _scope.set(state)
    try:
        yield state
    finally:
        try:
            close_failure = None
            for response_stream in tuple(state.streams):
                try:
                    response_stream.close()
                except FallbackNetworkError as error:
                    close_failure = state.fail(error)
            if close_failure is not None:
                raise close_failure
        finally:
            state.active = False
            _scope.reset(token)


def fallback_scope_active():
    state = _scope.get()
    return state is not None and state.active


def check_scope():
    state = _scope.get()
    if state is not None:
        state.check()


def _target(value, method, platform):
    """Validate before HTTPX normalization can discard unsafe characters."""
    try:
        if (not isinstance(value, (str, httpx.URL)) or method != "GET"
                or platform not in ("kuwo", "kugou")):
            raise ValueError
        value = str(value)
        if (not value or len(value) > 8192 or "\\" in value or "#" in value
                or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in value)):
            raise ValueError
        parts = urlsplit(value)
        host, scheme = (parts.hostname or "").lower(), parts.scheme.lower()
        if (scheme not in {"https", "http"} or not host or parts.netloc.endswith(":")
                or parts.username is not None or parts.password is not None
                or parts.port not in ({None, 443} if scheme == "https" else {None, 80})):
            raise ValueError
        path = parts.path or "/"
        decoded = unquote(path)
        if ("\\" in decoded or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in decoded)):
            raise ValueError
        metadata = _METADATA_ROUTES.get((host, path))
        if metadata is not None:
            if metadata[0] != platform:
                raise ValueError
            limit, kind = MAX_METADATA_BYTES, metadata[1]
        elif decoded.lower().endswith(_COVER_EXTENSIONS) and host in _COVER_HOSTS[platform]:
            limit, kind = MAX_COVER_BYTES, "cover"
        elif (decoded.lower().endswith(_AUDIO_EXTENSIONS)
              and any(re.fullmatch(pattern, host) for pattern in _AUDIO_HOST_PATTERNS[platform])):
            limit, kind = MAX_AUDIO_BYTES, "audio"
        else:
            raise ValueError
        return urlunsplit(("https", host, path, parts.query, "")), limit, kind
    except (TypeError, ValueError):
        raise FallbackNetworkError("换源请求目标不在受控范围") from None


def _mapped_error(error):
    current, seen = error, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (isinstance(current, ssl.SSLError)
                or any(s in str(current).lower() for s in ("certificate", "ssl", "tls"))):
            return FallbackNetworkError("换源安全连接校验失败，已停止请求")
        current = current.__cause__ or current.__context__
    if isinstance(error, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)):
        return FallbackConnectionError("换源网络连接或传输中断")
    return FallbackNetworkError("换源网络请求未能安全完成")


def _search_payload(request, body):
    route = (request.url.host, request.url.path)
    if route not in {("www.kuwo.cn", "/search/searchMusicBykeyWord"),
                     ("mobilecdn.kugou.com", "/api/v3/search/song")}:
        return
    try:
        text = body.decode("utf-8-sig").strip()
        callback = re.fullmatch(r"[A-Za-z_$][\w.$]{0,127}\((.*)\)\s*;?", text, re.S)
        payload = json.loads(callback.group(1) if callback else text)
        if type(payload) is not dict:
            raise ValueError
        if "code" in payload and (type(payload["code"]) not in (str, int)
                                   or str(payload["code"]) not in {"0", "200"}):
            raise ValueError
        if route[0] == "www.kuwo.cn":
            items = payload.get("abslist")
        else:
            data = payload.get("data")
            if type(payload.get("status")) is not int or payload["status"] != 1 or type(data) is not dict:
                raise ValueError
            items = data.get("info")
        if type(items) is not list or len(items) > 200 or any(type(item) is not dict for item in items):
            raise ValueError
        for item in items:
            # Validate the same identity fields consumed by each scraper. An
            # unreadable row must not become an empty, apparently valid search.
            if route[0] == "www.kuwo.cn":
                identity = item.get("MUSICRID")
                if type(identity) not in (str, int):
                    raise ValueError
                identity = str(identity)
                if (not re.fullmatch(r"(?:MUSIC_)?[0-9]{1,19}", identity)
                        or not 0 < int(identity.removeprefix("MUSIC_")) <= 2 ** 63 - 1):
                    raise ValueError
                name = item.get("SONGNAME") or item.get("NAME")
                singer = item.get("ARTIST") or item.get("SINGER")
            else:
                identity = item.get("hash")
                if not isinstance(identity, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", identity):
                    raise ValueError
                name, singer = item.get("songname"), item.get("singername")
            if (not isinstance(name, str) or not name.strip()
                    or not isinstance(singer, str) or not singer.strip()):
                raise ValueError
    except Exception:
        raise FallbackParseError("换源搜索响应结构或业务状态无法核实") from None


class _GuardedStream(httpx.SyncByteStream):
    def __init__(self, response, state, limit, expected, check):
        self.response, self.state, self.limit = response, state, limit
        self.expected, self.check = expected, check
        self.closed = self.used = False
        state.streams.add(self)

    def __iter__(self):
        if self.used or self.closed:
            raise self.state.fail(FallbackNetworkError("换源响应流不可重复读取"))
        self.used = True
        total = 0
        try:
            chunks = iter(self.response.iter_bytes(chunk_size=_CHUNK_BYTES))
            while True:
                self.check()
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                self.check()
                total += len(chunk)
                if total > self.limit:
                    raise FallbackNetworkError("换源响应超过安全大小限制")
                yield chunk
            self.check()
            if self.expected is not None and total != self.expected:
                raise FallbackNetworkError("换源响应数据不完整或大小声明不一致")
        except FallbackNetworkError as error:
            raise self.state.fail(error)
        except Exception as error:
            raise self.state.fail(_mapped_error(error)) from None
        finally:
            self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.state.streams.discard(self)
        try:
            self.response.close()
        except Exception:
            raise self.state.fail(FallbackNetworkError("换源响应未能安全关闭")) from None


class _BoundedClient(httpx.Client):
    def __init__(self, timeout=15.0, *, transport=None):
        state = _scope.get()
        if state is None:
            raise FallbackNetworkError("换源网络作用域未启用")
        if (isinstance(timeout, bool) or not isinstance(timeout, (float, int))
                or not math.isfinite(timeout) or timeout <= 0):
            raise state.fail(FallbackNetworkError("换源请求超时参数无效"))
        self._fallback_scope = state
        self._bounded_timeout = min(float(timeout), 60.0)
        options = {"timeout": self._bounded_timeout, "follow_redirects": False,
                   "http2": False, "headers": {"User-Agent": "Mozilla/5.0"}}
        if transport is not None:
            options["transport"] = transport
        # Default environment proxy support and certificate validation remain on.
        super().__init__(**options)

    def build_request(self, method, url, **kwargs):
        state = self._fallback_scope
        state.check()
        try:
            normalized, _limit, _kind = _target(url, method, state.platform)
            return super().build_request(method, normalized, **kwargs)
        except FallbackNetworkError as error:
            raise state.fail(error)
        except Exception:
            raise state.fail(FallbackNetworkError("换源请求参数无效")) from None

    def send(self, request, *, stream=False, auth=httpx.USE_CLIENT_DEFAULT,
             follow_redirects=httpx.USE_CLIENT_DEFAULT):
        state, response = self._fallback_scope, None
        state.check()
        try:
            normalized, limit, kind = _target(request.url, request.method, state.platform)
            if auth is not httpx.USE_CLIENT_DEFAULT and auth is not None:
                raise FallbackNetworkError("换源请求认证参数不受支持")
            if kind == "audio" and not stream:
                raise FallbackNetworkError("换源音频必须使用受控流式下载")
            state.requests += 1
            if state.requests > _MAX_REQUESTS:
                raise FallbackNetworkError("换源请求次数超过本轮安全限制")
            request.url = httpx.URL(normalized)
            request.headers["Host"] = request.url.host
            request.headers["Accept-Encoding"] = "identity"
            if kind in {"audio", "cover"}:
                for header in ("Cookie", "Authorization", "Proxy-Authorization"):
                    request.headers.pop(header, None)
            seconds = self._bounded_timeout
            request.extensions = {"timeout": {
                "connect": min(seconds, 10.0), "read": seconds,
                "write": min(seconds, 10.0), "pool": min(seconds, 10.0)}}
            deadline = time.monotonic() + max(30.0, seconds * 2)

            def check():
                state.check()
                if time.monotonic() >= deadline:
                    raise FallbackNetworkError("换源请求超过安全时间限制")

            check()
            response = super().send(request, stream=True, auth=None, follow_redirects=False)
            check()
            if (len(response.headers.multi_items()) > 64
                    or sum(len(k) + len(v) + 4 for k, v in response.headers.multi_items()) > 16384):
                raise FallbackNetworkError("换源响应头超过安全限制")
            if not 200 <= response.status_code < 300:
                raise FallbackNetworkError("换源服务拒绝请求或要求重定向，已停止")
            encodings = response.headers.get_list("Content-Encoding")
            if len(encodings) > 1 or (encodings and encodings[0].strip().lower() != "identity"):
                raise FallbackNetworkError("换源响应编码不符合安全策略")
            types = response.headers.get_list("Content-Type")
            mime = types[0].split(";", 1)[0].strip().lower() if len(types) == 1 else ""
            valid_type = ((kind == "json" and mime in _JSON_TYPES)
                          or (kind == "audio" and (mime.startswith("audio/") or mime == "application/octet-stream"))
                          or (kind == "cover" and mime in {"image/jpeg", "image/png", "image/webp",
                                                               "image/gif", "application/octet-stream"}))
            if not valid_type:
                raise FallbackParseError("换源响应类型无法核实")
            lengths, expected = response.headers.get_list("Content-Length"), None
            if lengths:
                value = lengths[0].strip()
                if (len(lengths) != 1 or not value.isascii() or not value.isdecimal()
                        or len(value) > 20 or int(value) > limit):
                    raise FallbackNetworkError("换源响应大小无效或超过安全限制")
                expected = int(value)
            guarded = _GuardedStream(response, state, limit, expected, check)
            result = httpx.Response(response.status_code, headers=response.headers,
                                    stream=guarded, request=request, extensions=response.extensions)
            response = None  # guarded owns the original response lifecycle.
            if kind in {"audio", "cover"} and stream:
                return result
            try:
                result.read()
                if kind == "json":
                    _search_payload(request, result.content)
                return result
            finally:
                result.close()
        except FallbackNetworkError as error:
            raise state.fail(error)
        except Exception as error:
            raise state.fail(_mapped_error(error)) from None
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    raise state.fail(FallbackNetworkError("换源响应未能安全关闭")) from None


def scoped_client(timeout=15.0):
    """Return None outside the explicit scope, leaving legacy clients alone."""
    if _scope.get() is None:
        return None
    return _BoundedClient(timeout=timeout)

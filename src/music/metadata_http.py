"""五平台补资料专用的游客请求边界。仅在当前采集线程中生效。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import re
import ssl

import httpx

_CURRENT = ContextVar("song_metadata_requests", default=None)
_QQ_SEARCH = "/soso/fcgi-bin/client_search_cp"
_KUWO_DETAIL = "/newh5/singles/songinfoandlrc"
_KUGOU_GATEWAY = "gateway.kugou.com"
_CATALOG_HEADERS = {"host", "user-agent", "accept", "accept-language", "accept-encoding",
                    "connection", "referer", "x-requested-with"}
_RESPONSE_TYPES = {"application/json", "text/json", "text/plain", "application/javascript",
                   "text/javascript", "text/html", "application/octet-stream"}
# 只允许抓取器已有的搜索、单曲、歌词和专辑资料路径。短链只取官方页面。
_ROUTES = {
    "qq": {
        "c.y.qq.com": r"/(?:soso/fcgi-bin/client_search_cp|v8/fcg-bin/(?:fcg_play_single_song|fcg_v8_album_detail_cp)\.fcg|lyric/fcgi-bin/fcg_query_lyric_new\.fcg)",
    },
    "netease": {"music.163.com": r"/(?:api/song/(?:detail|lyric)|api/v1/album/[1-9][0-9]{0,19})?"},
    "kuwo": {
        "m.kuwo.cn": _KUWO_DETAIL,
        "www.kuwo.cn": r"/(?:search/searchMusicBykeyWord|api/www/music/musicInfo|api/www/album/albumInfo)?",
        "search.kuwo.cn": r"/r\.s",
    },
    "kugou": {
        "mobilecdn.kugou.com": r"/api/v3/(?:search/song|song/info|album/info|album/song)",
        "m.kugou.com": r"/(?:app/i/krc\.php|mixsong/[A-Za-z0-9]{1,64}\.html)",
    },
}
_ROUTES["5sing"] = {**_ROUTES["kugou"], "5sing.kugou.com": r"/(?:yc|fc|bz)/[0-9]{1,20}\.html"}


@contextmanager
def guest_metadata(platform, cancelled=None):
    from .complete_transport import Budget, MetadataHTTPError

    if platform not in _ROUTES:
        raise MetadataHTTPError("invalid_target")
    budget = Budget(cancelled)
    budget.check()
    token = _CURRENT.set((platform, budget))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def active():
    return _CURRENT.get() is not None


def error_code(error: Exception) -> str:
    """只传递固定分类。网络库的异常文本可能包含完整请求或响应。"""
    from .complete_transport import MetadataHTTPError

    if isinstance(error, MetadataHTTPError):
        return error.code if error.code in {
            "unavailable", "cancelled", "limited", "denied", "rate_limited", "parse_changed",
            "invalid_target", "network_error", "certificate", "timeout",
        } else "failed"
    # HTTPX 包装底层 TLS 错误。证书校验失败不能当作临时断网继续请求。
    cause = error
    for _ in range(6):
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "certificate"
        cause = cause.__cause__ or cause.__context__
        if cause is None:
            break
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(error, (httpx.NetworkError, ConnectionError)):
        return "network_error"
    if isinstance(error, (ValueError, TypeError, KeyError, AttributeError)):
        return "parse_changed"
    return "failed"


def temporarily_unavailable(error):
    """仅网络中断、超时或服务暂不可用时允许独立的资料补充请求。"""
    return error_code(error) in {"timeout", "network_error", "unavailable"}


def _catalog_params(url, platform):
    """只向对应平台发送该资料接口使用的固定参数，不转发任意查询。"""
    pairs = url.params.multi_items()
    params = dict(pairs)
    if len(params) != len(pairs):
        return False
    if url.path == _KUWO_DETAIL:
        return (set(params) == {"musicId", "httpsStatus"} and params["httpsStatus"] == "1"
                and bool(re.fullmatch(r"[0-9]{1,20}", params["musicId"])) and int(params["musicId"]) > 0)

    def number(key, maximum):
        value = params.get(key, "")
        return bool(re.fullmatch(r"[1-9][0-9]{0,2}", value)) and int(value) <= maximum

    if url.path in (_QQ_SEARCH, "/api/v3/search/song"):
        if platform == "qq":
            keyword, page, size = "w", "p", "n"
            fixed = {"format": "json", "type": "0"}
        else:
            keyword, page, size = "keyword", "page", "pagesize"
            fixed = {"format": "json", "showtype": "1"}
        term = params.get(keyword, "")
        return (set(params) == set(fixed) | {keyword, page, size}
                and all(params[k] == v for k, v in fixed.items())
                and 0 < len(term) <= 501 and term.strip() != ""
                and not re.search(r"[\x00-\x1f\x7f]", term)
                and number(page, 100) and number(size, 150 if platform == "5sing" else 50))
    if url.path == "/api/v3/song/info":
        return set(params) == {"hash"} and bool(re.fullmatch(r"[a-fA-F0-9]{32}", params["hash"]))
    if not re.fullmatch(r"[0-9]{1,20}", params.get("albumid", "")) or not int(params["albumid"]):
        return False
    if params.pop("format", "json") != "json":
        return False
    if url.path == "/api/v3/album/info":
        return set(params) == {"albumid"}
    return (url.path == "/api/v3/album/song" and set(params) == {"albumid", "page", "pagesize"}
            and number("page", 30) and number("pagesize", 100))


def _validate_body(path, body, check):
    from .complete_transport import MetadataHTTPError, decode_json

    if path == "/" or path.endswith(".html"):
        return
    data = bytes(body).removeprefix(b"\xef\xbb\xbf").strip()
    if path.endswith("/krc.php") and re.match(rb"\[(?:\d+[:,]|[A-Za-z]+:)", data):
        data.decode("utf-8", errors="strict")
        return
    # 兼容平台的 JSONP 外壳，禁止把登录页或错误响应当成零首搜索结果。
    callback = re.fullmatch(rb"[\w.]{1,128}\((.*)\)\s*;?", data, re.S)
    if callback:
        data = callback.group(1)
    if path in ("/r.s", "/search/searchMusicBykeyWord") and data.startswith(b"{'"):
        data = data.replace(b"'", b'"')
    payload = decode_json(data, check)
    if path.endswith("/krc.php"):
        if (payload.get("status", 1) not in (1, "1") or payload.get("error_code", 0) not in (0, "0")
                or not any(isinstance(payload.get(k), str) for k in ("content", "lyrics"))):
            raise MetadataHTTPError("unavailable")
        return
    if path.startswith("/api/v3/"):
        if type(payload.get("status")) is not int or not isinstance(payload.get("data"), dict):
            raise MetadataHTTPError("parse_changed")
        if payload["status"] != 1 or payload.get("errcode", 0) not in (0, "0"):
            raise MetadataHTTPError("unavailable")
    if path == _KUWO_DETAIL:
        status = payload.get("status", 200)
        if type(status) not in (int, str):
            raise MetadataHTTPError("parse_changed")
        if status not in (200, "200", 1, "1"):
            raise MetadataHTTPError("unavailable")
        if not isinstance(payload.get("data"), dict):
            raise MetadataHTTPError("parse_changed")
    if path == _QQ_SEARCH:
        if type(payload.get("code")) is not int:
            raise MetadataHTTPError("parse_changed")
        if payload["code"] != 0:
            raise MetadataHTTPError("unavailable")
        rows = payload["data"]["song"]["list"]
    elif path == "/api/search/get":
        result = payload.get("result") or {}
        rows = result.get("songs", [] if result.get("songCount") == 0 else None) if payload.get("code") == 200 else None
    elif path in ("/api/v3/search/song", "/api/v3/album/song"):
        rows = payload["data"]["info"]
    elif path == "/search/searchMusicBykeyWord":
        rows = payload.get("abslist")
    else:
        return
    if not isinstance(rows, list) or len(rows) > 200:
        raise MetadataHTTPError("parse_changed")
    # 搜索偶有空占位，由抓取器逐条校验。曲目表仍需逐项为对象。
    if path == "/api/v3/album/song":
        if not all(isinstance(row, dict) for row in rows):
            raise MetadataHTTPError("parse_changed")
    elif rows and not any(isinstance(row, dict) for row in rows):
        raise MetadataHTTPError("parse_changed")


def scoped_client(timeout):
    current = _CURRENT.get()
    if current is None:
        return None
    from .complete_transport import MAX_BODY_BYTES, MetadataHTTPError

    platform, budget = current
    guest_cookies = set()

    def check_request(request):
        budget.charge(request=True)
        url = request.url
        route = _ROUTES[platform].get(url.host)
        allowed = (request.method == "GET" and route and re.fullmatch(route, url.path)
                   or request.method == "POST" and platform == "netease"
                   and url.host == "music.163.com" and url.path == "/api/search/get")
        if (not allowed or url.scheme not in {"http", "https"} or url.port is not None
                or url.userinfo or url.fragment or len(str(url)) > 8192
                or url.raw_path.partition(b"?")[0] != url.path.encode("utf-8")
                or request.headers.get("host") != url.host or "authorization" in request.headers
                or "proxy-authorization" in request.headers or "x-api-key" in request.headers
                or len(request.content) > 8192
                or _CURRENT.get() is not current):
            raise MetadataHTTPError("invalid_target")
        # 只允许同一临时客户端刚从当前站点首页取得的游客状态。
        for header in request.headers.get_list("cookie"):
            if any((url.host, pair.strip()) not in guest_cookies for pair in header.split(";")):
                raise MetadataHTTPError("invalid_target")
        if ("secret" in request.headers or "csrf" in request.headers) and url.host != "www.kuwo.cn":
            raise MetadataHTTPError("invalid_target")
        netease_album = url.path.startswith("/api/v1/album/")
        if netease_album or url.host == "mobilecdn.kugou.com" or url.path in (_QQ_SEARCH, _KUWO_DETAIL):
            if (request.content or set(request.headers) - _CATALOG_HEADERS
                    or (bool(url.query) if netease_album else not _catalog_params(url, platform))):
                raise MetadataHTTPError("invalid_target")
        if url.host == "mobilecdn.kugou.com":
            # 旧 mobilecdn 主机的证书不含该域名。仅在游客资料作用域内映射这四条路径，
            # 直接访问官方 HTTPS 网关，不向旧域名发送请求，也不跟随跳转。
            url = url.copy_with(host=_KUGOU_GATEWAY, path="/mobilecdn" + url.path)
            request.headers["host"] = _KUGOU_GATEWAY
            request.headers["referer"] = "https://m.kugou.com/"
        request.url = url.copy_with(scheme="https")
        request.headers["accept-encoding"] = "identity"

    def check_response(response):
        if response.status_code != 200:
            if response.status_code == 429:
                raise MetadataHTTPError("rate_limited")
            raise MetadataHTTPError("unavailable" if response.status_code >= 500 else "denied")
        types = response.headers.get_list("content-type")
        if len(types) != 1:
            raise MetadataHTTPError("parse_changed")
        mime = types[0].partition(";")[0].lower().strip()
        length = response.headers.get("content-length", "0")
        url = response.request.url
        # QQ 搜索以旧版 JavaScript 类型返回 JSON。只对该接口兼容，正文仍须完整校验。
        qq_search = url.host == "c.y.qq.com" and url.path == _QQ_SEARCH
        if mime not in _RESPONSE_TYPES and not (qq_search and mime == "application/x-javascript"):
            raise MetadataHTTPError("parse_changed")
        if (response.headers.get("content-encoding", "identity").lower() != "identity"
                or not re.fullmatch(r"[0-9]{1,10}", length)):
            raise MetadataHTTPError("parse_changed")
        if int(length) > MAX_BODY_BYTES:
            raise MetadataHTTPError("limited")
        body = bytearray()
        for part in response.iter_bytes(chunk_size=64 * 1024):
            budget.charge(received=len(part))
            if len(body) + len(part) > MAX_BODY_BYTES:
                raise MetadataHTTPError("limited")
            body.extend(part)
        # 抓取器既使用 .text，也使用 stream()；只重放已经通过限额的响应。
        path = url.path.removeprefix("/mobilecdn") if url.host == _KUGOU_GATEWAY else url.path
        try:
            _validate_body(path, body, budget.check)
        except (KeyError, TypeError, AttributeError, UnicodeError):
            raise MetadataHTTPError("parse_changed") from None
        if path == "/":
            for header in response.headers.get_list("set-cookie"):
                guest_cookies.add((response.request.url.host, header.partition(";")[0].strip()))
        response._content = bytes(body)

    return httpx.Client(timeout=min(timeout, 15), follow_redirects=False, trust_env=False,
                        event_hooks={"request": [check_request], "response": [check_response]})

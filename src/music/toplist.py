"""L4 多平台歌曲排行榜协议适配（网易云 / QQ / 酷狗 / 酷我）。

- 只提供「榜单目录」与「榜单歌曲」只读查询；不涉及账号、写入、媒体下载。
- 协议端点与字段参考公开开源实现（guohuiyuan/music-lib 的排行榜接口描述），
  本模块为独立 Python 实现，未复制其源码；5sing 没有歌曲榜单能力。
- 传输只走固定主机、公开 DNS 固定与原主机 TLS 校验（复用现有审计过的底层
  socket 原语）；请求路由、参数集合、取消与响应预算均在执行边界校验。
- 酷狗 mobilecdn.kugou.com 证书主机名不匹配，榜单接口按参考实现使用无凭据
  HTTP（不发 Cookie / Authorization），响应大小与超时仍受限。
- 已在线验证：2026-12-20 在隔离副本以游客态实测四平台榜单目录 / 榜单歌曲 /
  热门单曲均可用；网易云榜单响应含重复字段（updateFrequency），按 JSON 惯例
  后者生效。

| 平台 | 榜单目录 | 榜单歌曲 | 热榜 ID（热门单曲） |
| --- | --- | --- | --- |
| 网易云 | POST /api/toplist | 复用现有歌单详情接口（游客） | 3778678 |
| QQ | u.y.qq.com/cgi-bin/musicu.fcg | c.y.qq.com/v8/fcg-bin/fcg_v8_toplist_cp.fcg | 26 |
| 酷狗 | http://mobilecdn.kugou.com/api/v3/rank/list | http://mobilecdn.kugou.com/api/v3/rank/song | 8888 |
| 酷我 | www.kuwo.cn/rankList（SSR 数据） | kbangserver.kuwo.cn/ksong.s | 16 |
"""
from __future__ import annotations

import html
import http.client
import json
import math
import re
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit

from toolbox.quark import download_http as wire

from .complete_transport import Budget, MetadataHTTPError
from .models import SongInfo
from .utils import parse_duration

PLATFORMS = ("netease", "qq", "kugou", "kuwo")
HOT_TOP_LIST_IDS = {"netease": "3778678", "qq": "26", "kugou": "8888", "kuwo": "16"}

MAX_BODY_BYTES = 2 * 1024**2
MAX_SECONDS = 25
MAX_LIST_ROWS = 200
MAX_PAGE_ROWS = 300
MAX_SONGS = 200
DEFAULT_SONGS = 50

_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_HOST_REFERERS = {
    "music.163.com": "https://music.163.com/",
    "u.y.qq.com": "https://y.qq.com/",
    "c.y.qq.com": "https://y.qq.com/",
    "mobilecdn.kugou.com": "https://m.kugou.com/",
    "www.kuwo.cn": "https://www.kuwo.cn/rankList",
    "kbangserver.kuwo.cn": "https://www.kuwo.cn/rankList",
}
_JSON_TYPES = frozenset({"application/json", "text/json", "text/plain",
                         "text/javascript", "application/javascript", "text/html"})
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_MESSAGES = {
    "invalid_input": "榜单查询参数无效",
    "unsupported": "该平台暂不支持歌曲榜单",
    "not_found": "未找到该榜单或榜单内暂无歌曲",
    "auth_required": "平台要求登录后才能查询榜单",
    "rate_limited": "榜单请求过于频繁，请稍后再试",
    "parse_changed": "平台榜单接口结构可能已变化",
    "network_error": "榜单查询网络异常，请稍后重试",
    "blocked": "平台暂时拒绝榜单查询",
    "cancelled": "榜单查询已取消",
    "resource_limit": "榜单查询超过本次资源或时间上限",
}


class TopListError(ValueError):
    """固定错误码 + 固定中文提示，不带远程响应正文或签名。"""

    def __init__(self, code: str = "network_error"):
        self.code = code if code in _MESSAGES else "network_error"
        super().__init__(_MESSAGES[self.code])


@dataclass(frozen=True, slots=True)
class TopListInfo:
    platform: str
    toplist_id: str
    name: str
    cover_url: str = ""
    description: str = ""
    update_frequency: str = ""
    song_count: int = 0
    play_count: int = 0
    url: str = ""
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Request:
    host: str
    method: str
    path: str
    referer: str
    kind: str  # "json" | "html"
    body: bytes = b""
    headers: tuple = ()
    scheme: str = "https"


# 路由白名单：(scheme, kind, 允许的查询参数集合)。
# 酷狗 mobilecdn.kugou.com 的证书主机名不匹配，参考实现同样使用 HTTP；
# 该榜单接口仅公开只读数据，绝不携带 Cookie 或 Authorization。
_ROUTES = {
    ("POST", "music.163.com", "/api/toplist"): ("https", "json", frozenset()),
    ("GET", "u.y.qq.com", "/cgi-bin/musicu.fcg"): ("https", "json", frozenset({"format", "data"})),
    ("GET", "c.y.qq.com", "/v8/fcg-bin/fcg_v8_toplist_cp.fcg"): (
        "https", "json", frozenset({"topid", "song_begin", "song_num", "format", "inCharset",
                                    "outCharset", "notice", "platform", "needNewCode", "tpl",
                                    "page", "type"})),
    ("GET", "mobilecdn.kugou.com", "/api/v3/rank/list"): (
        "http", "json", frozenset({"version", "plat", "showtype", "parentid", "apiver",
                                   "area_code", "withsong", "with_res_tag", "page", "pagesize"})),
    ("GET", "mobilecdn.kugou.com", "/api/v3/rank/song"): (
        "http", "json", frozenset({"version", "plat", "ranktype", "area_code", "rankid",
                                   "page", "pagesize", "with_res_tag"})),
    ("GET", "www.kuwo.cn", "/rankList"): ("https", "html", frozenset()),
    ("GET", "kbangserver.kuwo.cn", "/ksong.s"): (
        "https", "json", frozenset({"from", "fmt", "pn", "rn", "type", "data", "id",
                                    "show_copyright_off", "pcmp4"})),
}

_QQ_COMM = {"cv": 4747474, "ct": 24, "format": "json", "inCharset": "utf-8",
            "outCharset": "utf-8", "notice": 0, "platform": "yqq.json",
            "needNewCode": 1, "uin": "0", "g_tk_new_20200303": 5381, "g_tk": 5381}


# ---------------------------------------------------------------------------
# 请求构造与边界校验


def _validate_request(req: _Request) -> None:
    """在 socket 发送前独立核验主机、方法、路由、参数与头，防止越界请求。"""
    try:
        if (type(req) is not _Request or type(req.path) is not str
                or not req.path.startswith("/") or len(req.path) > 8192
                or any(ord(c) <= 32 or ord(c) >= 127 or c == "\\" for c in req.path)
                or type(req.body) is not bytes or len(req.body) > 64
                or type(req.headers) is not tuple):
            raise ValueError
        parts = urlsplit(req.path)
        if parts.scheme or parts.netloc or parts.fragment or parts.username or parts.password:
            raise ValueError
        spec = _ROUTES.get((req.method, req.host, parts.path))
        if (spec is None or req.scheme not in ("http", "https") or spec[0] != req.scheme
                or spec[1] != req.kind or req.referer != _HOST_REFERERS.get(req.host)):
            raise ValueError
        expected_params = spec[2]
        pairs = (parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True,
                           max_num_fields=32) if parts.query else [])
        if len({key for key, _ in pairs}) != len(pairs) or {k for k, _ in pairs} != set(expected_params):
            raise ValueError
        params = dict(pairs)
        header_map = dict(req.headers)
        if len(header_map) != len(req.headers):
            raise ValueError
        _check_route_values(req, parts.path, params, header_map)
    except TopListError:
        raise
    except Exception:
        raise TopListError("invalid_input") from None


def _digits(value: str, low: int, high: int) -> bool:
    return (type(value) is str and bool(re.fullmatch(r"[0-9]{1,12}", value))
            and low <= int(value) <= high)


def _fixed(params: dict, expected: dict) -> bool:
    return all(params.get(key) == value for key, value in expected.items())


def _check_route_values(req: _Request, path: str, params: dict, headers: dict) -> None:
    if req.method == "POST":
        if params or req.body or headers != {"Content-Type": "application/x-www-form-urlencoded"}:
            raise ValueError
    elif headers:
        raise ValueError

    if req.host == "music.163.com":
        return
    if req.host == "www.kuwo.cn":
        return
    if req.host == "u.y.qq.com":
        if params.get("format") != "json" or len(params["data"]) > 2048:
            raise ValueError
        payload = json.loads(params["data"])
        top = payload.get("topList") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or set(payload) != {"comm", "topList"}
                or payload.get("comm") != _QQ_COMM
                or not isinstance(top, dict) or set(top) != {"module", "method", "param"}
                or top.get("module") != "musicToplist.ToplistInfoServer"
                or top.get("method") != "GetAll" or top.get("param") != {}):
            raise ValueError
        return
    if req.host == "c.y.qq.com":
        fixed = {"format": "json", "inCharset": "utf8", "outCharset": "utf-8",
                 "notice": "0", "platform": "h5", "needNewCode": "1", "tpl": "3",
                 "page": "detail", "type": "top"}
        if (not _fixed(params, fixed) or not _digits(params["topid"], 1, 10**12 - 1)
                or not _digits(params["song_begin"], 0, 1000)
                or not _digits(params["song_num"], 1, 50)):
            raise ValueError
        return
    if req.host == "mobilecdn.kugou.com":
        if path == "/api/v3/rank/list":
            fixed = {"version": "9108", "plat": "0", "showtype": "2", "parentid": "0",
                     "apiver": "2", "area_code": "1", "withsong": "1",
                     "with_res_tag": "0", "page": "1", "pagesize": "100"}
            if not _fixed(params, fixed):
                raise ValueError
            return
        fixed = {"version": "9108", "plat": "0", "ranktype": "0", "area_code": "1",
                 "with_res_tag": "0"}
        if (not _fixed(params, fixed) or not _digits(params["rankid"], 1, 10**8)
                or not _digits(params["page"], 1, 50) or not _digits(params["pagesize"], 1, 300)):
            raise ValueError
        return
    if req.host == "kbangserver.kuwo.cn":
        fixed = {"from": "pc", "fmt": "json", "type": "bang", "data": "content",
                 "show_copyright_off": "1", "pcmp4": "1"}
        if (not _fixed(params, fixed) or not _digits(params["id"], 1, 10**12)
                or not _digits(params["pn"], 0, 100) or not _digits(params["rn"], 1, 300)):
            raise ValueError
        return
    raise ValueError


def _make_budget(cancel=None) -> Budget:
    if cancel is not None and not callable(cancel):
        is_set = getattr(cancel, "is_set", None)
        if not callable(is_set):
            raise TopListError("invalid_input")
        cancel = is_set
    budget = Budget(cancel)
    budget.deadline = budget.clock() + MAX_SECONDS
    return budget


def _budget_error(exc: MetadataHTTPError) -> TopListError:
    code = getattr(exc, "code", "")
    if code == "cancelled":
        return TopListError("cancelled")
    if code in ("limited", "response_limited"):
        return TopListError("resource_limit")
    if code == "parse_changed":
        return TopListError("parse_changed")
    return TopListError("network_error")


def _response_headers(pairs) -> dict:
    if (len(pairs) > 64 or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384
            or any(sum(k.lower() == name for k, _ in pairs) > 1
                   for name in ("content-type", "content-encoding"))):
        raise TopListError("parse_changed")
    return {str(k).lower(): str(v) for k, v in pairs}


def _check_status(status: int) -> None:
    if status == 429:
        raise TopListError("rate_limited")
    if status in (401, 403):
        raise TopListError("auth_required")
    if 300 <= status < 500:
        raise TopListError("blocked")
    if status != 200:
        raise TopListError("network_error")


def _check_content_type(value: str, req: _Request) -> None:
    kind = (value or "").split(";", 1)[0].strip().lower()
    if kind not in (_JSON_TYPES if req.kind == "json" else _HTML_TYPES):
        raise TopListError("parse_changed")


def _request_headers(req: _Request) -> dict:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json" if req.kind == "json" else "text/html",
        "Referer": req.referer,
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    headers.update(dict(req.headers))
    return headers


def _exchange_https(req: _Request, budget: Budget, deadline: float, stopped) -> bytes:
    connection = raw = None
    try:
        addresses = wire._addresses(req.host, stopped, deadline)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        connection = wire._PinnedHTTPSConnection(
            req.host, addresses, min(10, max(.01, deadline - time.monotonic())),
            context, stopped, deadline)
        connection.connect()
        connection._download_socket = connection.sock
        wire._watch_transfer(connection, stopped, deadline)
        budget.check()
        connection.putrequest(req.method, req.path, skip_accept_encoding=True)
        for name, value in _request_headers(req).items():
            connection.putheader(name, value)
        if req.body:
            connection.putheader("Content-Length", str(len(req.body)))
        connection.endheaders(req.body)
        raw = connection.getresponse()
        budget.check()
        _response_headers(raw.getheaders())
        response = wire.DownloadResponse(connection, raw, stopped, deadline)
        _check_status(response.status_code)
        _check_content_type(response.headers.get("content-type", ""), req)
        if response.content_length is not None and response.content_length > MAX_BODY_BYTES:
            raise TopListError("resource_limit")
        body = bytearray()
        for chunk in response.iter_content(16384):
            budget.check()
            budget.charge(received=len(chunk))
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise TopListError("resource_limit")
            body.extend(chunk)
        budget.check()
        return bytes(body)
    finally:
        wire._close_transport(connection, raw)


def _exchange_http(req: _Request, budget: Budget, deadline: float) -> bytes:
    """固定公开主机的 HTTP 请求（无凭据）：不跟随重定向并限制超时与响应大小。"""
    connection = response = None
    try:
        timeout = min(10, max(.01, deadline - time.monotonic()))
        connection = http.client.HTTPConnection(req.host, 80, timeout=timeout)
        connection.connect()
        connection.sock.settimeout(min(10, max(.01, deadline - time.monotonic())))
        connection.putrequest(req.method, req.path, skip_accept_encoding=True)
        for name, value in _request_headers(req).items():
            connection.putheader(name, value)
        if req.body:
            connection.putheader("Content-Length", str(len(req.body)))
        connection.endheaders(req.body)
        response = connection.getresponse()
        budget.check()
        header_map = _response_headers(response.getheaders())
        _check_status(response.status)
        _check_content_type(header_map.get("content-type", ""), req)
        declared = header_map.get("content-length")
        if declared is not None:
            declared = declared.strip()
            if not declared.isascii() or not declared.isdigit():
                raise TopListError("parse_changed")
            if int(declared) > MAX_BODY_BYTES:
                raise TopListError("resource_limit")
        body = bytearray()
        while True:
            budget.check()
            if time.monotonic() >= deadline:
                raise TopListError("resource_limit")
            chunk = response.read(16384)
            if not chunk:
                break
            budget.charge(received=len(chunk))
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                raise TopListError("resource_limit")
            body.extend(chunk)
        budget.check()
        return bytes(body)
    finally:
        try:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
        except Exception:
            pass


def _exchange(req: _Request, budget: Budget) -> bytes:
    """固定请求：HTTPS 走受控 DNS/TLS 原语；白名单 HTTP 主机无凭据并限制大小。"""
    deadline = min(budget.deadline, time.monotonic() + 20)

    def stopped():
        try:
            budget.check()
            return time.monotonic() >= deadline
        except Exception:
            return True

    try:
        budget.check()
        _validate_request(req)
        budget.charge(request=True)
        if req.scheme == "http":
            return _exchange_http(req, budget, deadline)
        return _exchange_https(req, budget, deadline, stopped)
    except TopListError:
        raise
    except MetadataHTTPError as exc:
        raise _budget_error(exc) from None
    except wire.DownloadHTTPError as exc:
        try:
            budget.check()
        except MetadataHTTPError as inner:
            raise _budget_error(inner) from None
        raise TopListError("network_error" if getattr(exc, "retryable", True) else "blocked") from None
    except Exception:
        try:
            budget.check()
        except MetadataHTTPError as exc:
            raise _budget_error(exc) from None
        raise TopListError("network_error") from None


_MAX_JSON_DEPTH = 32
_MAX_JSON_NODES = 200000
_MAX_JSON_SEPARATORS = 300000


def _decode_json(data: bytes, check) -> dict:
    """有界 JSON 解析：限制深度 / 节点 / 分隔符，拒绝重复键与非有限数。"""
    depth = separators = 0
    quoted = escaped = False
    for index, byte in enumerate(data):
        if index % 8192 == 0:
            check()
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                raise TopListError("parse_changed")
        elif byte in (93, 125):
            depth -= 1
        elif byte in (44, 58):
            separators += 1
            if separators > _MAX_JSON_SEPARATORS:
                raise TopListError("resource_limit")

    def pairs(values):
        # 平台响应存在重复字段（如同一条榜单的 updateFrequency），按 JSON 惯例后者生效。
        result = {}
        for key, value in values:
            result[key] = value
        return result

    def constant(_value):
        raise ValueError

    try:
        result = json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs,
                            parse_constant=constant)
        if type(result) is not dict:
            raise ValueError
        pending, count = [result], 0
        while pending:
            value = pending.pop()
            count += 1
            if count % 1024 == 0:
                check()
            if count > _MAX_JSON_NODES:
                raise TopListError("resource_limit")
            if type(value) is dict:
                pending.extend(value.values())
            elif type(value) is list:
                pending.extend(value)
            elif type(value) is float and not math.isfinite(value):
                raise ValueError
            elif type(value) is int and value.bit_length() > 128:
                raise ValueError
        check()
        return result
    except TopListError:
        raise
    except Exception:
        raise TopListError("parse_changed") from None


def _json_payload(req: _Request, budget: Budget) -> dict:
    body = _exchange(req, budget)
    budget.check()
    return _decode_json(body, budget.check)


def _html_text(req: _Request, budget: Budget) -> str:
    body = _exchange(req, budget)
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise TopListError("parse_changed") from None


# ---------------------------------------------------------------------------
# 字段清洗与公共校验


def _clean_text(value, *, limit: int = 1000) -> str:
    if value is None:
        return ""
    if type(value) is not str or len(value) > limit:
        raise TopListError("parse_changed")
    text = html.unescape(value).replace("\u00a0", " ")
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _count(value) -> int:
    if value is None or value == "":
        return 0
    if type(value) is str and re.fullmatch(r"[0-9]{1,15}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 10**15:
        return 0
    return value


def _image_url(value, *, size_from: str = "{size}", size_to: str = "400") -> str:
    if value is None or value == "":
        return ""
    if type(value) is not str or len(value) > 2048:
        raise TopListError("parse_changed")
    text = html.unescape(value).replace("\u00a0", " ").strip()
    if not text or any(c in "\"'<>\\" or ord(c) < 32 for c in text):
        return ""
    text = text.replace(size_from, size_to)
    if text.startswith("//"):
        text = "https:" + text
    elif text.startswith("http://"):
        text = "https://" + text[7:]
    if not text.startswith("https://"):
        return ""
    return text


def _platform(value: str) -> str:
    if type(value) is not str:
        raise TopListError("invalid_input")
    if value == "5sing" or value == "kugou_lite" or value == "novelfm":
        raise TopListError("unsupported")
    if value not in PLATFORMS:
        raise TopListError("invalid_input")
    return value


def _toplist_id(value: str) -> str:
    if type(value) is not str or not re.fullmatch(r"[1-9][0-9]{0,11}", value):
        raise TopListError("invalid_input")
    if int(value) > 10**12 - 1:
        raise TopListError("invalid_input")
    return value


def _limit(value) -> int:
    if type(value) is not int or not 1 <= value <= MAX_SONGS:
        raise TopListError("invalid_input")
    return value


# ---------------------------------------------------------------------------
# 网易云


def _netease_playlist_detail(toplist_id: str, limit: int) -> dict:
    """复用现有受控网易云歌单详情接口（游客）；单列函数便于隔离测试替换。"""
    from netease.music_api import APIException, NeteaseAPI
    try:
        return NeteaseAPI().get_playlist_detail(int(toplist_id), {}, max_tracks=limit)
    except APIException as exc:
        if getattr(exc, "error_code", "") == "network":
            raise TopListError("network_error") from None
        raise TopListError("blocked") from None
    except Exception:
        raise TopListError("network_error") from None


def _netease_toplists(budget: Budget) -> list[TopListInfo]:
    req = _Request(
        host="music.163.com", method="POST", path="/api/toplist",
        referer=_HOST_REFERERS["music.163.com"], kind="json", body=b"",
        headers=(("Content-Type", "application/x-www-form-urlencoded"),))
    payload = _json_payload(req, budget)
    code = payload.get("code")
    if type(code) is not int:
        raise TopListError("parse_changed")
    if code != 200:
        raise TopListError("blocked")
    rows = payload.get("list")
    if type(rows) is not list or len(rows) > MAX_LIST_ROWS:
        raise TopListError("parse_changed")
    result: list[TopListInfo] = []
    for item in rows:
        if type(item) is not dict:
            raise TopListError("parse_changed")
        tid = item.get("id")
        name = _clean_text(item.get("name"), limit=200)
        if type(tid) is not int or not 0 < tid <= 10**18 or not name:
            continue
        extra = {}
        toplist_type = item.get("ToplistType")
        if type(toplist_type) is str and toplist_type.strip():
            extra["toplist_type"] = toplist_type.strip()[:32]
        update_time = item.get("trackUpdateTime")
        if type(update_time) is int and update_time > 0:
            extra["update_time"] = str(update_time)
        result.append(TopListInfo(
            platform="netease", toplist_id=str(tid), name=name,
            cover_url=_image_url(item.get("coverImgUrl")),
            description=_clean_text(item.get("description"), limit=2000),
            update_frequency=_clean_text(item.get("updateFrequency"), limit=100),
            song_count=_count(item.get("trackCount")),
            play_count=_count(item.get("playCount")),
            url=f"https://music.163.com/#/discover/toplist?id={tid}", extra=extra))
    if rows and not result:
        raise TopListError("parse_changed")
    return result


def _netease_songs(toplist_id: str, limit: int, budget: Budget) -> list[SongInfo]:
    budget.check()
    data = _netease_playlist_detail(toplist_id, limit)
    budget.check()
    if not isinstance(data, dict):
        raise TopListError("parse_changed")
    tracks = data.get("tracks")
    if type(tracks) is not list or len(tracks) > 1000:
        raise TopListError("parse_changed")
    songs: list[SongInfo] = []
    for index, item in enumerate(tracks[:limit], 1):
        if type(item) is not dict:
            raise TopListError("parse_changed")
        sid = item.get("id")
        if type(sid) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(sid)):
            continue
        name = _clean_text(item.get("name"), limit=500)
        if not name:
            continue
        songs.append(SongInfo(
            song_id=str(sid), song_name=name, title=name,
            singer=_clean_text(item.get("artists"), limit=500),
            album_name=_clean_text(item.get("album"), limit=500),
            duration=parse_duration(item.get("duration", 0)),
            cover_url=_image_url(item.get("picUrl")),
            platform="netease", platform_name="网易云音乐",
            url=f"https://music.163.com/song?id={sid}",
            extra={"toplist_id": toplist_id, "rank": str(index)},
        ))
    if not songs:
        raise TopListError("not_found")
    return songs


# ---------------------------------------------------------------------------
# QQ 音乐


def _qq_toplists(budget: Budget) -> list[TopListInfo]:
    payload = {
        "comm": dict(_QQ_COMM),
        "topList": {"module": "musicToplist.ToplistInfoServer",
                    "method": "GetAll", "param": {}},
    }
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    path = "/cgi-bin/musicu.fcg?" + urlencode({"format": "json", "data": data})
    req = _Request(host="u.y.qq.com", method="GET", path=path,
                   referer=_HOST_REFERERS["u.y.qq.com"], kind="json")
    body = _json_payload(req, budget)
    code = body.get("code", 0)
    if type(code) not in (int, str) or isinstance(code, bool):
        raise TopListError("parse_changed")
    if str(code) != "0":
        raise TopListError("blocked")
    top = body.get("topList")
    if (type(top) is not dict or type(top.get("code")) not in (int, str)
            or str(top.get("code")) != "0"):
        raise TopListError("parse_changed")
    data_obj = top.get("data")
    groups = data_obj.get("group") if type(data_obj) is dict else None
    if type(groups) is not list or len(groups) > 50:
        raise TopListError("parse_changed")
    result: list[TopListInfo] = []
    for group in groups:
        if type(group) is not dict:
            raise TopListError("parse_changed")
        group_name = _clean_text(group.get("groupName"), limit=100)
        group_id = group.get("groupId") if type(group.get("groupId")) is int else 0
        rows = group.get("toplist")
        if type(rows) is not list or len(rows) > 100:
            raise TopListError("parse_changed")
        for item in rows:
            if type(item) is not dict:
                raise TopListError("parse_changed")
            top_id = item.get("topId")
            name = _clean_text(item.get("title"), limit=200)
            rec_type = item.get("recType", 0)
            if (type(top_id) is not int or not 0 < top_id <= 10**9
                    or not name or rec_type == 10010):
                continue
            cover = ""
            for key in ("frontPicUrl", "mbFrontPicUrl", "headPicUrl",
                        "mbHeadPicUrl", "musichallPicUrl"):
                cover = _image_url(item.get(key))
                if cover:
                    break
            extra = {"group": group_name, "group_id": str(group_id)}
            for key, target in (("groupType", "grouptype"), ("topType", "top_type")):
                if type(item.get(key)) is int:
                    extra[target] = str(item[key])
            title_detail = _clean_text(item.get("titleDetail"), limit=200)
            if title_detail:
                extra["title_detail"] = title_detail
            for key, target in (("period", "period"), ("updateTime", "update_time")):
                text = _clean_text(item.get(key), limit=100)
                if text:
                    extra[target] = text
            result.append(TopListInfo(
                platform="qq", toplist_id=str(top_id), name=name, cover_url=cover,
                description=_clean_text(item.get("intro"), limit=2000),
                update_frequency=_clean_text(item.get("updateTips"), limit=100),
                song_count=_count(item.get("totalNum")),
                play_count=_count(item.get("listenNum")),
                url=f"https://y.qq.com/n/ryqq/toplist/{top_id}", extra=extra))
    if groups and not result:
        raise TopListError("parse_changed")
    return result


def _qq_songs(toplist_id: str, limit: int, budget: Budget) -> list[SongInfo]:
    page_size = min(50, limit)
    songs: list[SongInfo] = []
    begin = 0
    for _ in range(4):
        if len(songs) >= limit:
            break
        params = {
            "topid": toplist_id, "song_begin": str(begin), "song_num": str(page_size),
            "format": "json", "inCharset": "utf8", "outCharset": "utf-8",
            "notice": "0", "platform": "h5", "needNewCode": "1", "tpl": "3",
            "page": "detail", "type": "top",
        }
        path = "/v8/fcg-bin/fcg_v8_toplist_cp.fcg?" + urlencode(params)
        req = _Request(host="c.y.qq.com", method="GET", path=path,
                       referer=_HOST_REFERERS["c.y.qq.com"], kind="json")
        payload = _json_payload(req, budget)
        code = payload.get("code")
        if code not in (0, "0"):
            raise TopListError("blocked" if type(code) in (int, str) else "parse_changed")
        rows = payload.get("songlist")
        if type(rows) is not list or len(rows) > page_size:
            raise TopListError("parse_changed")
        if not rows:
            break
        for offset, item in enumerate(rows):
            if type(item) is not dict:
                raise TopListError("parse_changed")
            info = item.get("data")
            if type(info) is not dict:
                raise TopListError("parse_changed")
            songmid = info.get("songmid")
            songname = _clean_text(info.get("songname"), limit=500)
            if (type(songmid) is not str or not re.fullmatch(r"[A-Za-z0-9]{8,64}", songmid)
                    or not songname):
                continue
            singers = info.get("singer")
            singer_names = []
            if isinstance(singers, list):
                for row in singers[:20]:
                    if isinstance(row, dict):
                        text = _clean_text(row.get("name"), limit=200)
                        if text:
                            singer_names.append(text)
            album_mid = info.get("albummid")
            if type(album_mid) is not str or not re.fullmatch(r"[A-Za-z0-9]{1,64}", album_mid):
                album_mid = ""
            media_mid = info.get("strMediaMid") or info.get("media_mid") or ""
            if not isinstance(media_mid, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", media_mid):
                media_mid = ""
            cover = (f"https://y.gtimg.cn/music/photo_new/T002R300x300M000{album_mid}.jpg"
                     if album_mid else "")
            # cur_count 是平台热度/弗兰值，不是名次；榜单名次按分页位置计算。
            rank = str(begin + offset + 1)
            size128 = _count(info.get("size128"))
            size320 = _count(info.get("size320"))
            sizeflac = _count(info.get("sizeflac"))
            extra = {"toplist_id": toplist_id, "rank": rank, "media_mid": media_mid,
                     "album_mid": album_mid}
            pay = info.get("pay")
            if isinstance(pay, dict) and type(pay.get("payplay")) is int:
                extra["pay_play"] = str(pay["payplay"])
            songs.append(SongInfo(
                song_id=songmid, song_name=songname, title=songname,
                singer=" / ".join(singer_names),
                album_name=_clean_text(info.get("albumname"), limit=500),
                album_id=album_mid, duration=parse_duration(info.get("interval", 0)),
                cover_url=cover, size128=size128, size320=size320, sizeflac=sizeflac,
                platform="qq", platform_name="QQ音乐",
                url=f"https://y.qq.com/n/ryqq/songDetail/{songmid}", extra=extra,
            ))
        begin += len(rows)
        if len(rows) < page_size:
            break
    songs = songs[:limit]
    if not songs:
        raise TopListError("not_found")
    return songs


# ---------------------------------------------------------------------------
# 酷狗音乐

_KUGOU_GROUPS = {1: "热门榜", 2: "地区榜", 3: "特色榜", 4: "全球榜", 5: "曲风榜"}


def _kugou_status(payload: dict) -> None:
    status = payload.get("status")
    if type(status) not in (int, str) or not (status == 1 or status == "1"):
        raise TopListError("blocked" if status is not None else "parse_changed")
    errcode = payload.get("errcode", 0)
    if type(errcode) is str and re.fullmatch(r"[0-9]{1,9}", errcode):
        errcode = int(errcode)
    if type(errcode) is not int:
        raise TopListError("parse_changed")
    if errcode != 0:
        raise TopListError("blocked")


def _kugou_cover(*candidates) -> str:
    for raw in candidates:
        text = _image_url(raw, size_from="{size}", size_to="400")
        if text:
            return text
    return ""


def _kugou_toplists(budget: Budget) -> list[TopListInfo]:
    params = {"version": "9108", "plat": "0", "showtype": "2", "parentid": "0",
              "apiver": "2", "area_code": "1", "withsong": "1",
              "with_res_tag": "0", "page": "1", "pagesize": "100"}
    path = "/api/v3/rank/list?" + urlencode(params)
    req = _Request(host="mobilecdn.kugou.com", method="GET", path=path,
                   referer=_HOST_REFERERS["mobilecdn.kugou.com"], kind="json", scheme="http")
    payload = _json_payload(req, budget)
    _kugou_status(payload)
    data = payload.get("data")
    rows = data.get("info") if type(data) is dict else None
    if type(rows) is not list or len(rows) > MAX_LIST_ROWS:
        raise TopListError("parse_changed")
    result: list[TopListInfo] = []
    for item in rows:
        if type(item) is not dict:
            raise TopListError("parse_changed")
        rank_id = item.get("rankid")
        name = _clean_text(item.get("rankname"), limit=200)
        if type(rank_id) is not int or not 0 < rank_id <= 10**8 or not name:
            continue
        extra_resp = item.get("extra")
        all_total = 0
        if isinstance(extra_resp, dict):
            resp = extra_resp.get("resp")
            if isinstance(resp, dict):
                all_total = _count(resp.get("all_total"))
        classify = item.get("classify") if type(item.get("classify")) is int else 0
        extra = {"group": _KUGOU_GROUPS.get(classify, "其他"), "classify": str(classify)}
        for key, target in (("ranktype", "rank_type"),
                            ("update_frequency_type", "freq_type"),
                            ("rank_cid", "rank_cid")):
            if type(item.get(key)) is int:
                extra[target] = str(item[key])
        publish = _clean_text(item.get("rank_id_publish_date"), limit=100)
        if publish:
            extra["publish_time"] = publish
        issue = item.get("issue")
        if type(issue) is int:
            extra["issue"] = str(issue)
        elif type(issue) is str and issue.strip():
            extra["issue"] = issue.strip()[:50]
        result.append(TopListInfo(
            platform="kugou", toplist_id=str(rank_id), name=name,
            cover_url=_kugou_cover(item.get("imgurl"), item.get("img_9"),
                                   item.get("album_img_9"), item.get("img_cover")),
            description=_clean_text(item.get("intro"), limit=2000),
            update_frequency=_clean_text(item.get("update_frequency"), limit=100),
            song_count=all_total, play_count=_count(item.get("play_times")),
            url=f"https://www.kugou.com/yy/rank/home/1-{rank_id}.html", extra=extra))
    if rows and not result:
        raise TopListError("parse_changed")
    return result


def _kugou_songs(toplist_id: str, limit: int, budget: Budget) -> list[SongInfo]:
    page_size = min(200, limit)
    songs: list[SongInfo] = []
    total = 0
    for page in range(1, 4):
        if len(songs) >= limit:
            break
        params = {"version": "9108", "plat": "0", "ranktype": "0", "area_code": "1",
                  "rankid": toplist_id, "page": str(page), "pagesize": str(page_size),
                  "with_res_tag": "0"}
        path = "/api/v3/rank/song?" + urlencode(params)
        req = _Request(host="mobilecdn.kugou.com", method="GET", path=path,
                       referer=_HOST_REFERERS["mobilecdn.kugou.com"], kind="json", scheme="http")
        payload = _json_payload(req, budget)
        _kugou_status(payload)
        data = payload.get("data")
        if type(data) is not dict:
            raise TopListError("parse_changed")
        total = _count(data.get("total"))
        rows = data.get("info")
        if type(rows) is not list or len(rows) > page_size:
            raise TopListError("parse_changed")
        if not rows:
            break
        offset = (page - 1) * page_size
        for index, item in enumerate(rows):
            if type(item) is not dict:
                raise TopListError("parse_changed")
            trans = item.get("trans_param") if isinstance(item.get("trans_param"), dict) else {}
            hash_keys = ("hash", "sqhash", "320hash", "hash_high")
            ogg_keys = ("ogg_320_hash", "ogg_128_hash")
            candidates = [item.get(key) for key in hash_keys] + [trans.get(key) for key in ogg_keys]
            final_hash = next((value.lower() for value in candidates
                               if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{32}", value)), "")
            if not final_hash:
                continue
            name = _clean_text(item.get("songname"), limit=500)
            authors = item.get("authors")
            artist = ""
            if isinstance(authors, list):
                names = [_clean_text(a.get("author_name"), limit=200)
                         for a in authors[:20] if isinstance(a, dict)]
                artist = ", ".join(n for n in names if n)
            filename = _clean_text(item.get("filename"), limit=600)
            if not name or not artist:
                parts = filename.split(" - ", 1)
                if len(parts) == 2:
                    artist = artist or parts[0].strip()
                    name = name or parts[1].strip()
                elif not name:
                    name = filename.strip()
            if not name:
                continue
            sq_hash = item.get("sqhash") if isinstance(item.get("sqhash"), str) else ""
            hq_hash = item.get("320hash") if isinstance(item.get("320hash"), str) else ""
            size128 = _count(item.get("filesize"))
            size320 = _count(item.get("320filesize"))
            sizeflac = _count(item.get("sqfilesize"))
            base_hash = item.get("hash") if isinstance(item.get("hash"), str) else ""
            if not re.fullmatch(r"[a-fA-F0-9]{32}", base_hash):
                base_hash = ""
            extra = {
                "hash": base_hash.lower(),
                "file_hash": base_hash.lower(),
                "sqhash": sq_hash,
                "320hash": hq_hash,
                "res_hash": item.get("hash_super") if isinstance(item.get("hash_super"), str) else "",
                "high_hash": item.get("hash_high") if isinstance(item.get("hash_high"), str) else "",
                "mv_hash": item.get("mvhash") if isinstance(item.get("mvhash"), str) else "",
                "toplist_id": toplist_id, "rank": str(offset + index + 1),
            }
            for key, target in (("audio_id", "audio_id"), ("album_audio_id", "album_audio_id")):
                value = item.get(key)
                if type(value) is int and value > 0:
                    extra[target] = str(value)
            album_id = item.get("album_id")
            if type(album_id) in (int, str) and str(album_id).strip():
                extra["album_id"] = str(album_id).strip()[:32]
            if type(item.get("privilege")) is int:
                extra["privilege"] = str(item["privilege"])
            cover = ""
            for raw in (item.get("album_sizable_cover"), trans.get("union_cover")):
                if isinstance(raw, str) and raw.strip():
                    cover = _image_url(raw, size_from="{size}", size_to="240")
                    if cover:
                        break
            songs.append(SongInfo(
                song_id=final_hash, song_name=name, title=name, singer=artist,
                album_name=_clean_text(item.get("remark"), limit=500),
                album_id=str(album_id or "")[:32] if album_id not in (None, 0) else "",
                duration=parse_duration(item.get("duration", 0)),
                cover_url=cover, size128=size128, size320=size320, sizeflac=sizeflac,
                platform="kugou", platform_name="酷狗音乐",
                url=f"https://www.kugou.com/song/#hash={final_hash}", extra=extra,
            ))
        if total > 0 and (len(songs) >= total or len(rows) < page_size):
            break
        if len(rows) < page_size:
            break
    songs = songs[:limit]
    if not songs:
        raise TopListError("not_found")
    return songs


# ---------------------------------------------------------------------------
# 酷我音乐 — 榜单目录解析（SSR window.__NUXT__）


def _js_skip_space(src: str, pos: int) -> int:
    while pos < len(src) and src[pos] in " \t\r\n":
        pos += 1
    return pos


def _is_js_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_$."


def _js_scan_string(src: str, pos: int) -> tuple[str, int]:
    if pos >= len(src) or src[pos] not in "\"'":
        raise TopListError("parse_changed")
    quote = src[pos]
    out = []
    i = pos + 1
    while i < len(src):
        ch = src[i]
        if ch == "\\":
            if i + 1 >= len(src):
                raise TopListError("parse_changed")
            nxt = src[i + 1]
            simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
                      "v": "\v", "0": "\0", "/": "/", "\\": "\\",
                      "\"": "\"", "'": "'"}
            if nxt in simple:
                out.append(simple[nxt])
                i += 2
                continue
            if nxt == "u" and i + 5 < len(src) and re.fullmatch(r"[0-9a-fA-F]{4}", src[i + 2:i + 6]):
                out.append(chr(int(src[i + 2:i + 6], 16)))
                i += 6
                continue
            if nxt == "x" and i + 3 < len(src) and re.fullmatch(r"[0-9a-fA-F]{2}", src[i + 2:i + 4]):
                out.append(chr(int(src[i + 2:i + 4], 16)))
                i += 4
                continue
            out.append(nxt)
            i += 2
            continue
        if ch == quote:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    raise TopListError("parse_changed")


def _js_skip_block(src: str, pos: int) -> int:
    depth = 0
    i = pos
    while i < len(src):
        ch = src[i]
        if ch in "\"'":
            _, i = _js_scan_string(src, i)
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth <= 0:
                return i + 1
        i += 1
    raise TopListError("parse_changed")


def _js_scan_value(src: str, pos: int, args: dict | None) -> tuple[str, int]:
    pos = _js_skip_space(src, pos)
    if pos >= len(src):
        raise TopListError("parse_changed")
    if src[pos] in "\"'":
        return _js_scan_string(src, pos)
    if src[pos] in "[{":
        end = _js_skip_block(src, pos)
        return src[pos:end].strip(), end
    end = pos
    while end < len(src) and _is_js_ident_char(src[end]):
        end += 1
    if end == pos:
        raise TopListError("parse_changed")
    token = src[pos:end]
    if args is not None and token in args:
        return args[token], end
    return token, end


def _js_parse_object(src: str, pos: int, args: dict | None, visit) -> int:
    if pos >= len(src) or src[pos] != "{":
        raise TopListError("parse_changed")
    pos += 1
    while pos < len(src):
        pos = _js_skip_space(src, pos)
        if pos >= len(src):
            break
        if src[pos] == "}":
            return pos + 1
        if src[pos] == ",":
            pos += 1
            continue
        if src[pos] in "\"'":
            key, pos = _js_scan_string(src, pos)
        else:
            end = pos
            while end < len(src) and _is_js_ident_char(src[end]):
                end += 1
            if end == pos:
                raise TopListError("parse_changed")
            key, pos = src[pos:end], end
        pos = _js_skip_space(src, pos)
        if pos >= len(src) or src[pos] != ":":
            raise TopListError("parse_changed")
        pos = _js_skip_space(src, pos + 1)
        value, pos = _js_scan_value(src, pos, args)
        if visit is not None:
            visit(key, value)
    raise TopListError("parse_changed")


def _kuwo_nuxt_args(inline: str) -> dict:
    header = inline.find("(function(")
    if header < 0:
        raise TopListError("parse_changed")
    names_start = header + len("(function(")
    names_end = inline.find(")", names_start)
    if names_end < 0:
        raise TopListError("parse_changed")
    names = [name.strip() for name in inline[names_start:names_end].split(",")]
    args_start = inline.rfind("}(")
    if args_start < 0:
        raise TopListError("parse_changed")
    values: dict[str, str] = {}
    pos = _js_skip_space(inline, args_start + 2)
    for name in names:
        if not name:
            continue
        if pos >= len(inline) or inline[pos] == ")":
            break
        value, next_pos = _js_scan_value(inline, pos, None)
        values[name] = value
        pos = _js_skip_space(inline, next_pos)
        if pos < len(inline) and inline[pos] == ",":
            pos = _js_skip_space(inline, pos + 1)
    if not values:
        raise TopListError("parse_changed")
    return values


def _kuwo_bang_items(src: str, args: dict) -> list[dict]:
    pos = _js_skip_space(src, 0)
    if pos >= len(src) or src[pos] != "[":
        raise TopListError("parse_changed")
    pos += 1
    items: list[dict] = []
    while pos < len(src):
        pos = _js_skip_space(src, pos)
        if pos >= len(src) or src[pos] == "]":
            break
        if src[pos] == ",":
            pos += 1
            continue
        if src[pos] != "{":
            raise TopListError("parse_changed")
        item: dict[str, str] = {}

        def visit(key, value, item=item):
            if key in ("sourceid", "name", "pic", "intro", "pub"):
                item[key] = value

        pos = _js_parse_object(src, pos, args, visit)
        if item.get("sourceid") and item.get("name"):
            items.append(item)
    return items


def _kuwo_toplists_html(page: str, *, limit: int = MAX_LIST_ROWS) -> list[TopListInfo]:
    marker = page.find("window.__NUXT__")
    if marker < 0:
        raise TopListError("parse_changed")
    inline = page[marker:]
    end = inline.find("</script>")
    if end >= 0:
        inline = inline[:end]
    args = _kuwo_nuxt_args(inline)
    menu_pos = inline.find("bangMenu:[")
    if menu_pos < 0:
        raise TopListError("parse_changed")
    src = inline[menu_pos + len("bangMenu:"):]
    pos = _js_skip_space(src, 0)
    if pos >= len(src) or src[pos] != "[":
        raise TopListError("parse_changed")
    pos += 1
    result: list[TopListInfo] = []
    while pos < len(src):
        pos = _js_skip_space(src, pos)
        if pos >= len(src) or src[pos] == "]":
            break
        if src[pos] == ",":
            pos += 1
            continue
        if src[pos] != "{":
            raise TopListError("parse_changed")
        group = {"name": "", "list": ""}

        def visit(key, value, group=group):
            if key == "name":
                group["name"] = value
            elif key == "list":
                group["list"] = value

        pos = _js_parse_object(src, pos, args, visit)
        if not group["list"].strip():
            continue
        group_name = _clean_text(group["name"], limit=100) or "其他"
        for item in _kuwo_bang_items(group["list"], args):
            tid = item.get("sourceid", "").strip()
            name = _clean_text(item.get("name"), limit=200)
            if not tid or not name or not re.fullmatch(r"[0-9]{1,12}", tid):
                continue
            pub = _clean_text(item.get("pub"), limit=100)
            extra = {"group": group_name}
            if pub:
                extra["pub"] = pub
            result.append(TopListInfo(
                platform="kuwo", toplist_id=tid, name=name,
                cover_url=_kuwo_image_url(item.get("pic", "")),
                description=_clean_text(item.get("intro"), limit=2000),
                update_frequency=pub, url="https://www.kuwo.cn/rankList", extra=extra))
            if len(result) >= limit:
                return result
    if not result:
        raise TopListError("parse_changed")
    return result


def _kuwo_image_url(raw: str) -> str:
    text = _clean_text(raw, limit=2048)
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    elif not text.startswith(("http://", "https://")):
        if text.startswith("img"):
            text = "https://" + text
        else:
            text = "https://img1.kuwo.cn/star/albumcover/" + text.lstrip("/")
    if text.startswith("http://"):
        text = "https://" + text[7:]
    for old, new in (("/120/", "/500/"), ("/150/", "/500/"), ("/240/", "/500/"),
                     ("_100.", "_500."), ("_120.", "_500."), ("_150.", "_500."),
                     ("_240.", "_500.")):
        if old in text:
            text = text.replace(old, new, 1)
    return text


def _kuwo_toplists(budget: Budget) -> list[TopListInfo]:
    req = _Request(host="www.kuwo.cn", method="GET", path="/rankList",
                   referer=_HOST_REFERERS["www.kuwo.cn"], kind="html")
    page = _html_text(req, budget)
    return _kuwo_toplists_html(page)


def _kuwo_any_str(value) -> str:
    if value is None or type(value) is bool:
        return ""
    if type(value) is str:
        return value.strip()
    if type(value) in (int, float):
        return str(int(value))
    return ""


def _kuwo_songs(toplist_id: str, limit: int, budget: Budget) -> list[SongInfo]:
    page_size = min(200, limit)
    songs: list[SongInfo] = []
    total = 0
    for page in range(0, 4):
        if len(songs) >= limit:
            break
        params = {"from": "pc", "fmt": "json", "pn": str(page), "rn": str(page_size),
                  "type": "bang", "data": "content", "id": toplist_id,
                  "show_copyright_off": "1", "pcmp4": "1"}
        path = "/ksong.s?" + urlencode(params)
        req = _Request(host="kbangserver.kuwo.cn", method="GET", path=path,
                       referer=_HOST_REFERERS["kbangserver.kuwo.cn"], kind="json")
        payload = _json_payload(req, budget)
        total = _count(payload.get("num"))
        rows = payload.get("musiclist")
        if type(rows) is not list or len(rows) > page_size:
            raise TopListError("parse_changed")
        if not rows:
            break
        offset = page * page_size
        for index, item in enumerate(rows):
            if type(item) is not dict:
                raise TopListError("parse_changed")
            rid = _kuwo_any_str(item.get("id"))
            if rid.startswith("MUSIC_"):
                rid = rid[6:]
            name = _clean_text(_kuwo_any_str(item.get("name")), limit=500)
            if not rid.isdigit() or not name:
                continue
            duration = parse_duration(_kuwo_any_str(item.get("song_duration"))
                                      or _kuwo_any_str(item.get("duration")))
            album_id = _kuwo_any_str(item.get("albumid"))
            extra = {"rid": rid, "toplist_id": toplist_id,
                     "rank": str(offset + index + 1)}
            for key, target in (("artistid", "artist_id"), ("formats", "formats"),
                                ("trend", "trend"), ("rank_change", "rank_change"),
                                ("highest_rank", "highest_rank"), ("score100", "score"),
                                ("isnew", "is_new"), ("isRedSong", "is_red_song"),
                                ("pay", "pay"), ("copyright", "copyright"),
                                ("online", "online")):
                value = _kuwo_any_str(item.get(key))
                if value:
                    extra[target] = value
            songs.append(SongInfo(
                song_id=rid, song_name=name, title=name,
                singer=_clean_text(_kuwo_any_str(item.get("artist")), limit=500),
                album_name=_clean_text(_kuwo_any_str(item.get("album")), limit=500),
                album_id=album_id[:32] if album_id.isdigit() else "",
                duration=duration, platform="kuwo", platform_name="酷我音乐",
                url=f"https://www.kuwo.cn/play_detail/{rid}", extra=extra,
            ))
        if total > 0 and (len(songs) >= total or len(rows) < page_size):
            break
        if len(rows) < page_size:
            break
    songs = songs[:limit]
    if not songs:
        raise TopListError("not_found")
    return songs


# ---------------------------------------------------------------------------
# 对外入口


def supported(platform: str) -> bool:
    return type(platform) is str and platform in PLATFORMS


def get_toplists(platform: str, *, cancel=None) -> list[TopListInfo]:
    """获取指定平台的排行榜目录；取消信号可为可调用对象或 Event。"""
    name = _platform(platform)
    budget = _make_budget(cancel)
    if name == "netease":
        return _netease_toplists(budget)
    if name == "qq":
        return _qq_toplists(budget)
    if name == "kugou":
        return _kugou_toplists(budget)
    return _kuwo_toplists(budget)


def get_toplist_songs(platform: str, toplist_id: str, *, limit: int = DEFAULT_SONGS,
                      cancel=None) -> list[SongInfo]:
    """获取指定榜单的歌曲，按名次排序并写入 ``extra['rank']``。"""
    name = _platform(platform)
    tid = _toplist_id(toplist_id)
    count = _limit(limit)
    budget = _make_budget(cancel)
    if name == "netease":
        return _netease_songs(tid, count, budget)
    if name == "qq":
        return _qq_songs(tid, count, budget)
    if name == "kugou":
        return _kugou_songs(tid, count, budget)
    return _kuwo_songs(tid, count, budget)


def get_hot_songs(platform: str, *, limit: int = DEFAULT_SONGS, cancel=None) -> list[SongInfo]:
    """获取平台热歌榜（热门单曲）前 ``limit`` 首。"""
    name = _platform(platform)
    return get_toplist_songs(name, HOT_TOP_LIST_IDS[name], limit=limit, cancel=cancel)

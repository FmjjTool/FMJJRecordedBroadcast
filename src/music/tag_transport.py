"""Guest-only fixed tag API/cover transport: no auth, jars, proxy or redirects.

Reuses public-DNS pinning and original-host TLS primitives. Search protocols
remain in tag_search; this module fixes route and resource boundaries only.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import base64
import re
import ssl
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from music.complete_transport import decode_json
from toolbox.quark import download_http as wire

MAX_SECONDS = 60
MAX_REQUESTS = 20
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_COVER_BYTES = 20 * 1024 * 1024
_CURRENT = ContextVar("music_tag_http", default=None)
_API = {
    ("POST", "music.163.com", "/weapi/cloudsearch/pc"),
    ("POST", "u.y.qq.com", "/cgi-bin/musicu.fcg"),
    ("GET", "songsearch.kugou.com", "/song_search_v2"),
    ("GET", "search.kuwo.cn", "/r.s"),
    ("GET", "music.163.com", "/api/song/lyric"),
    ("GET", "c.y.qq.com", "/lyric/fcgi-bin/fcg_query_lyric_new.fcg"),
    ("GET", "m3ws.kugou.com", "/api/v1/krc/get_krc"),
    ("GET", "m.kuwo.cn", "/newh5/singles/songinfoandlrc"),
}
_JSON_MEDIA = frozenset({
    "application/json", "text/json", "text/javascript",
    "application/javascript", "text/plain",
})
# 个别固定歌词接口以 text/html 返回合法 JSON；仅对这些精确目标放行，
# 响应体仍按 JSON 严格解析和字段校验。
_HTML_JSON_API = frozenset({
    ("c.y.qq.com", "/lyric/fcgi-bin/fcg_query_lyric_new.fcg"),
    ("m3ws.kugou.com", "/api/v1/krc/get_krc"),
    ("m.kuwo.cn", "/newh5/singles/songinfoandlrc"),
})
_COVER_SUFFIXES = ("music.126.net", "qq.com", "gtimg.cn", "kgimg.com", "kugou.com", "kuwo.cn")
_REFERERS = {"music.163.com": "https://music.163.com/", "u.y.qq.com": "https://y.qq.com/",
             "c.y.qq.com": "https://y.qq.com/", "songsearch.kugou.com": "https://www.kugou.com/",
             "m3ws.kugou.com": "https://www.kugou.com/", "search.kuwo.cn": "https://www.kuwo.cn/",
             "m.kuwo.cn": "https://www.kuwo.cn/"}


class TagHTTPError(ValueError):
    pass


class TagCancelled(InterruptedError):
    pass


class Budget:
    def __init__(self, cancelled=None):
        self.cancelled, self.deadline = cancelled, time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self.failed = False
        self.lock = threading.RLock()

    def check(self):
        try:
            if self.cancelled and self.cancelled():
                raise TagCancelled("匹配已取消")
        except TagCancelled:
            raise
        except Exception:
            raise TagCancelled("匹配已取消") from None
        if self.failed or time.monotonic() >= self.deadline:
            raise TagHTTPError("音乐匹配超过本次总预算")

    def charge(self, *, request=False, received=0):
        with self.lock:
            self.check()
            self.requests += int(request)
            self.received += received
            if self.requests > MAX_REQUESTS or self.received > MAX_TOTAL_BYTES:
                self.failed = True
                raise TagHTTPError("音乐匹配超过累计请求或响应预算")


@contextmanager
def scope(cancelled=None):
    old = _CURRENT.get()
    if old is not None:
        old.check()
        yield old
        return
    budget = Budget(cancelled)
    token = _CURRENT.set(budget)
    try:
        yield budget
    finally:
        _CURRENT.reset(token)


def bounded(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        with scope():
            return function(*args, **kwargs)
    return wrapper


def check():
    current = _CURRENT.get()
    if current is not None:
        current.check()


def pause(seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        check()
        time.sleep(min(.05, until - time.monotonic()))


def target(method, url, *, params=None, image=False):
    try:
        if type(method) is not str or method not in ("GET", "POST") or type(url) is not str:
            raise ValueError()
        parts = urlsplit(url)
        host = parts.hostname or ""
        wire._target(url, wire._Policy(host, frozenset(), ""))
        if params is not None:
            if type(params) is not dict or parts.query or any(type(k) is not str for k in params):
                raise ValueError()
            if any(type(v) not in (str, int) or type(v) is bool or len(str(v)) > 2048 for v in params.values()):
                raise ValueError()
            parts = parts._replace(query=urlencode(params))
        if image:
            if method != "GET" or not any(host == suffix or host.endswith("." + suffix) for suffix in _COVER_SUFFIXES):
                raise ValueError()
        elif (method, host, parts.path) not in _API:
            raise ValueError()
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        if len(query) > 32 or len({key for key, _ in query}) != len(query):
            raise ValueError()
        if not image:
            names = {key for key, _ in query}
            expected = {
                ("songsearch.kugou.com", "/song_search_v2"): {"keyword", "page", "pagesize", "platform", "tag", "filter", "iscorrection", "privilege_filter"},
                ("music.163.com", "/api/song/lyric"): {"os", "id", "lv", "kv", "tv"},
                ("c.y.qq.com", "/lyric/fcgi-bin/fcg_query_lyric_new.fcg"): {"songmid", "g_tk", "format"},
                ("m3ws.kugou.com", "/api/v1/krc/get_krc"): {"keyword", "hash", "timelength"},
                ("m.kuwo.cn", "/newh5/singles/songinfoandlrc"): {"musicId"},
                ("search.kuwo.cn", "/r.s"): {"all", "client", "pn", "rn", "ver", "vipver", "show_copyright_off", "newver", "correct", "ft", "cluster", "strategy", "encoding", "rformat", "vermerge", "mobi", "issubtitle"},
            }.get((host, parts.path), set())
            if names != expected:
                raise ValueError()
            values = dict(query)
            constants = {
                "songsearch.kugou.com": {"page": "1", "platform": "WebFilter", "tag": "em",
                    "filter": "2", "iscorrection": "1", "privilege_filter": "0"},
                "music.163.com": {"os": "pc", "lv": "-1", "kv": "-1", "tv": "-1"},
                "c.y.qq.com": {"g_tk": "5381", "format": "json"},
                "search.kuwo.cn": {"client": "kt", "pn": "0", "ver": "kwplayer_ar_9.2.3.2",
                    "vipver": "1", "show_copyright_off": "1", "newver": "1", "correct": "1",
                    "ft": "music", "cluster": "0", "strategy": "2012", "encoding": "utf8",
                    "rformat": "json", "vermerge": "1", "mobi": "1", "issubtitle": "1"},
            }.get(host, {}) if method == "GET" else {}
            if any(values.get(key) != value for key, value in constants.items()):
                raise ValueError()
            for key in ("pagesize", "rn"):
                if key in values and (not values[key].isdigit() or not 1 <= int(values[key]) <= 100):
                    raise ValueError()
            for key in ("id", "musicId"):
                if key in values and re.fullmatch(r"[0-9]{1,20}", values[key]) is None:
                    raise ValueError()
            for key in ("songmid", "hash"):
                if key in values and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", values[key]) is None:
                    raise ValueError()
            if "timelength" in values and (not values["timelength"].isdigit() or int(values["timelength"]) > 2**31-1):
                raise ValueError()
            for key in ("keyword", "all"):
                if key in values and (not values[key].strip() or len(values[key]) > 1600 or
                        any(ord(c) < 32 for c in values[key])):
                    raise ValueError()
        path = parts.path + ("?" + parts.query if parts.query else "")
        if len(path) > 8192:
            raise ValueError()
        return host, path, urlunsplit(parts)
    except Exception:
        raise TagHTTPError("音乐匹配目标不在受控 HTTPS 范围") from None


class Client:
    def __init__(self, *, timeout=20.0, headers=None):
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise TagHTTPError("音乐请求时限无效")
        self.timeout = float(timeout)
        self.headers = dict(headers or {})
        self.budget = _CURRENT.get() or Budget()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, *, params=None):
        return self.request("GET", url, params=params)

    def post(self, url, *, content=None, json=None):
        return self.request("POST", url, content=content, value=json)

    @contextmanager
    def stream(self, method, url):
        response = self.request(method, url, image=True)
        try:
            yield response
        finally:
            response.close()

    def request(self, method, url, *, params=None, content=None, value=None, image=False):
        host, path, final = target(method, url, params=params, image=image)
        if content is not None and value is not None:
            raise TagHTTPError("音乐请求内容无效")
        if value is not None:
            if type(value) is not dict:
                raise TagHTTPError("音乐请求内容无效")
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
            content_type = "application/json"
        else:
            body = b"" if content is None else content
            content_type = "application/x-www-form-urlencoded"
        if type(body) is not bytes or len(body) > 16384 or (method == "GET" and body):
            raise TagHTTPError("音乐请求内容超过安全上限")
        if method == "POST":
            try:
                if host == "u.y.qq.com":
                    if content is not None or set(value) != {"req_0"}:
                        raise ValueError()
                    request = value["req_0"]
                    if (type(request) is not dict or set(request) != {"module", "method", "param"} or
                            request["module"] != "music.search.SearchCgiService" or
                            request["method"] != "DoSearchForQQMusicDesktop"):
                        raise ValueError()
                    item = request["param"]
                    if (type(item) is not dict or set(item) != {"search_type", "query", "page_num", "num_per_page"}
                            or type(item["search_type"]) is not int or item["search_type"] != 0
                            or type(item["page_num"]) is not int or item["page_num"] != 1
                            or type(item["num_per_page"]) is not int or not 1 <= item["num_per_page"] <= 100
                            or type(item["query"]) is not str or not item["query"].strip()
                            or len(item["query"]) > 1600 or any(ord(c) < 32 for c in item["query"])):
                        raise ValueError()
                elif host == "music.163.com":
                    if value is not None:
                        raise ValueError()
                    pairs = parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True)
                    if len(pairs) != 2 or {key for key, _ in pairs} != {"params", "encSecKey"}:
                        raise ValueError()
                    item = dict(pairs)
                    if re.fullmatch(r"[0-9a-f]{256}", item["encSecKey"]) is None:
                        raise ValueError()
                    encrypted = base64.b64decode(item["params"], validate=True)
                    if not encrypted or len(encrypted) > 8192 or len(encrypted) % 16:
                        raise ValueError()
                else:
                    raise ValueError()
            except Exception:
                raise TagHTTPError("音乐只读请求结构无法核实") from None
        self.budget.charge(request=True)
        data, headers = self._exchange(method, host, path, body, content_type, image)
        return httpx.Response(200, content=data, headers=headers, request=httpx.Request(method, final))

    def _exchange(self, method, host, path, body, content_type, image):
        budget = self.budget
        connection = raw = None
        deadline = min(budget.deadline, time.monotonic() + self.timeout)
        def stopped():
            try:
                budget.check()
                return time.monotonic() >= deadline
            except Exception:
                return True
        try:
            addresses = wire._addresses(host, stopped, deadline)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            tls.load_default_certs()
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(10, max(.01, deadline-time.monotonic())), tls, stopped, deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            headers = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity", "Connection": "close",
                       "Accept": "image/*" if image else "application/json,text/javascript,text/plain"}
            if host in _REFERERS:
                headers["Referer"] = _REFERERS[host]
            if method == "POST":
                headers.update({"Content-Type": content_type, "Content-Length": str(len(body)),
                                "X-Requested-With": "XMLHttpRequest"})
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders(body)
            raw = connection.getresponse()
            budget.check()
            pairs = raw.getheaders()
            if len(pairs) > 64 or sum(len(k)+len(v)+4 for k,v in pairs) > 16384 or any(
                    sum(key.lower() == name for key, _ in pairs) > 1 for name in ("content-type", "content-encoding")):
                raise TagHTTPError("音乐响应头无法核实")
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            base_path = path.split("?", 1)[0]
            allowed = (media.startswith("image/") if image else (
                media in _JSON_MEDIA
                or (media == "text/html" and (host, base_path) in _HTML_JSON_API)))
            if response.status_code != 200 or not allowed:
                raise TagHTTPError("音乐平台拒绝访问、要求跳转或响应类型无法核实")
            maximum = MAX_COVER_BYTES if image else MAX_BODY_BYTES
            if response.content_length is not None and response.content_length > maximum:
                raise TagHTTPError("音乐响应超过大小预算")
            result = bytearray()
            for chunk in response.iter_content(16384):
                budget.charge(received=len(chunk))
                if len(result) + len(chunk) > maximum:
                    raise TagHTTPError("音乐响应超过大小预算")
                result.extend(chunk)
            budget.check()
            return bytes(result), {"Content-Type": media}
        except (TagHTTPError, TagCancelled):
            raise
        except Exception:
            budget.check()
            raise TagHTTPError("音乐平台请求未能安全完成") from None
        finally:
            wire._close_transport(connection, raw)

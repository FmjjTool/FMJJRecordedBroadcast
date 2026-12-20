# -*- coding: utf-8 -*-
"""微博超话数据采集（访客态免登录）。

核心接口（2026-11 实测）：
  GET https://weibo.com/ajax_proxy/chaohua/page?flowId=<超话ID><频道后缀>
  - flowId 不带后缀：返回超话头部 + 频道列表
  - 游标翻页：下一页参数取返回体 moreInfo.params，since_id 必须原样回传
  - 访客 cookie：passport.weibo.com/visitor 两步换取；请求头同时带
    Referer + X-XSRF-TOKEN，否则返回 303403

已知边界：
  - 阅读量 / 影响力 / 榜单分数在网页端不存在（仅 App 超话详情页 / 主持人后台可见）
  - 帖子总数、粉丝数只有「4.8万 / 21万」这类缩略文案，无精确值
  - 「最新」频道翻页不是严格时间倒序，深翻会混入零星老帖
"""

from __future__ import annotations

import html
import json
import math
import re
import ssl
import statistics
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

import requests
from toolbox.quark import download_http as wire

API_PAGE = "https://weibo.com/ajax_proxy/chaohua/page"
PAGE_URL = "https://weibo.com/p/%s"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
DATE_FMT = "%a %b %d %H:%M:%S %z %Y"  # Sun Nov 15 19:35:04 +0800 2026
PAGE_INTERVAL = 1.0  # 每页间隔秒数，太快会触发 303403

# Application safety budgets; these are not remote protocol maxima.
_MAX_BODY = 8 * 1024 * 1024
_MAX_TOTAL = 128 * 1024 * 1024
_MAX_CHANNELS = 16
_MAX_PAGES = 500
_MAX_REQUESTS = _MAX_CHANNELS * _MAX_PAGES + 4
_MAX_SECONDS = 3600
_MAX_ITEMS = 1000

_TOPIC_ID_RE = re.compile(r"(10080[0-9a-fA-F]{10,})")
# header.channelInfo 缺失时的兜底频道（flowId 后缀按 2026-11 实测）
FALLBACK_CHANNELS = [
    ("热门", "_-_recommend", 5),
    ("最新", "_-_feed", 70),
    ("精华", "_-_soul", 30),
    ("水帖专区", "__10010001_-_tag_comment_sort", 30),
]
DEFAULT_MAX_PAGES = {name: pages for name, _suffix, pages in FALLBACK_CHANNELS}

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
POST_COLUMNS = [
    ("id", "帖子ID"), ("mblogid", "短链ID"), ("author", "作者"), ("uid", "UID"),
    ("author_followers", "作者粉丝数"), ("author_verified", "是否认证"),
    ("dt_str", "发布时间"), ("text", "正文"), ("source", "发布设备"),
    ("region", "地区"), ("reposts", "转发"), ("comments", "评论"),
    ("likes", "点赞"), ("pics", "图片数"), ("is_long", "是否长文"), ("url", "链接"),
]


class ChaohuaError(RuntimeError):
    """超话接口 / 会话异常。"""


class ChaohuaStopped(ChaohuaError):
    """用户停止采集。"""


def _invalid_response():
    return ChaohuaError("超话接口响应格式无效或超出安全范围")


# Cursor fields observed in moreInfo.params; only these may be echoed back.
_CURSOR_KEYS = ("since_id", "page", "count", "max_id", "page_common_ext",
                "first_page_request_id")
_CURSOR_ALLOWED = {"flowId", *_CURSOR_KEYS}



def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _invalid_response()
        result[key] = value
    return result


def _json_constant(_value):
    raise _invalid_response()


def _strict_json(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_json_object, parse_constant=_json_constant)
        pending, count = [(value, 0)], 0
        while pending:
            node, depth = pending.pop()
            count += 1
            if count > 100000 or depth > 32:
                raise _invalid_response()
            if isinstance(node, dict):
                if any(len(key) > 4096 for key in node):
                    raise _invalid_response()
                pending.extend((item, depth + 1) for item in node.values())
            elif isinstance(node, list):
                pending.extend((item, depth + 1) for item in node)
            elif isinstance(node, str) and len(node) > 1024 * 1024:
                raise _invalid_response()
            elif isinstance(node, float) and not math.isfinite(node):
                raise _invalid_response()
            elif isinstance(node, int) and node.bit_length() > 256:
                raise _invalid_response()
        return value
    except Exception:
        raise _invalid_response() from None


def _visitor_json(text, callback, *, allow_json=False):
    """Decode the expected visitor callback without evaluating JavaScript."""
    name = re.escape(callback)
    match = re.fullmatch(
        rf"(?:window\.{name}\s*&&\s*)?{name}\s*\((.*)\)\s*;?",
        text.strip(), re.S,
    )
    if match is not None:
        return _strict_json(match.group(1))
    if allow_json:
        return _strict_json(text)
    raise _invalid_response()


def _parse_guest_cookie(value):
    """Parse one bounded visitor Set-Cookie header, normalizing valid Expires dates."""
    if type(value) is not str or not value or len(value) > 65536:
        raise _invalid_response()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _invalid_response()

    parts = value.split(";")
    pair = parts[0].strip()
    name, separator, cookie_value = pair.partition("=")
    name = name.strip()
    if (not separator or not re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,256}", name)
            or "," in cookie_value):
        raise _invalid_response()

    allowed = {"domain", "expires", "max-age", "path", "secure", "httponly", "samesite"}
    seen = set()
    normalized = [pair]
    for part in parts[1:]:
        attribute = part.strip()
        if not attribute:
            raise _invalid_response()
        key, has_value, content = attribute.partition("=")
        key = key.strip().lower()
        content = content.strip()
        if (not re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,64}", key)
                or key not in allowed or key in seen):
            raise _invalid_response()
        seen.add(key)
        if key in {"secure", "httponly"}:
            if has_value:
                raise _invalid_response()
            normalized.append(key)
            continue
        if not has_value or (not content and key != "path"):
            raise _invalid_response()
        if key == "expires":
            try:
                expires = parsedate_to_datetime(content)
                if expires.tzinfo is None:
                    raise ValueError
                content = format_datetime(expires.astimezone(timezone.utc), usegmt=True)
            except Exception:
                raise _invalid_response() from None
        normalized.append(f"{key}={content}")

    cookies = SimpleCookie()
    cookies.load("; ".join(normalized))
    if len(cookies) != 1 or name not in cookies:
        raise _invalid_response()
    return cookies


# ==================== 基础工具 ====================

def extract_topic_id(raw: str) -> str:
    """从超话链接或纯 ID 中提取 10080... 超话 ID。"""
    if type(raw) is not str or len(raw) > 16384:
        raise ValueError("超话目标格式无效")
    m = _TOPIC_ID_RE.search(raw or "")
    if not m:
        raise ValueError("未识别到超话 ID（应形如 10080857b3593b49a1cef3b2585f65295e0419）")
    return m.group(1)


def page_url(topic_id: str) -> str:
    return PAGE_URL % topic_id


def parse_dt(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value or "", DATE_FMT).replace(tzinfo=None)
    except Exception:
        return None


def _safe_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _clean_text(value: str | None) -> str:
    text = re.sub(r"<br\s*/?>", " ", value or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def normalize_post(raw: dict) -> dict:
    """把微博 status 对象压平成分析用字段（不存在阅读量字段）。"""
    if type(raw) is not dict or type(raw.get("user", {})) is not dict:
        raise _invalid_response()
    user = raw.get("user") or {}
    for obj, fields in ((raw, ("mblogid", "created_at", "text", "source", "region_name")),
                        (user, ("screen_name",))):
        if any(obj.get(key) is not None and type(obj[key]) is not str for key in fields):
            raise _invalid_response()
    for obj, fields in ((raw, ("idstr", "id")), (user, ("idstr", "id"))):
        if any(obj.get(key) is not None and (type(obj[key]) not in (str, int)
                or not re.fullmatch(r"[0-9]{1,32}", str(obj[key]))) for key in fields):
            raise _invalid_response()
    if not (raw.get("idstr") or raw.get("id")):
        raise _invalid_response()
    for obj, fields in ((raw, ("pic_num", "reposts_count", "comments_count", "attitudes_count")),
                        (user, ("followers_count",))):
        for key in fields:
            value = obj.get(key)
            if value is not None and (type(value) not in (str, int)
                    or not re.fullmatch(r"[0-9]{1,16}", str(value)) or int(value) > (1 << 53) - 1):
                raise _invalid_response()
    for obj, key in ((raw, "isLongText"), (user, "verified")):
        if obj.get(key) is not None and (type(obj[key]) not in (bool, int) or obj[key] not in (False, True)):
            raise _invalid_response()
    if (raw.get("mblogid") and not re.fullmatch(r"[A-Za-z0-9]{1,128}", raw["mblogid"])
            or "pic_ids" in raw and (type(raw["pic_ids"]) is not list or len(raw["pic_ids"]) > 1000)):
        raise _invalid_response()
    dt = parse_dt(raw.get("created_at"))
    uid = str(user.get("idstr") or user.get("id") or "")
    mblogid = str(raw.get("mblogid") or "")
    pics = raw.get("pic_num")
    if pics is None:
        pics = len(raw.get("pic_ids") or [])
    return {
        "id": str(raw.get("idstr") or raw.get("id") or ""),
        "mblogid": mblogid,
        "author": user.get("screen_name") or "",
        "uid": uid,
        "author_followers": _safe_int(user.get("followers_count")),
        "author_verified": bool(user.get("verified")),
        "created_at_raw": raw.get("created_at") or "",
        "dt": dt,
        "dt_str": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "",
        "text": _clean_text(raw.get("text")),
        "source": _clean_text(raw.get("source")),
        "region": raw.get("region_name") or "",
        "reposts": _safe_int(raw.get("reposts_count")),
        "comments": _safe_int(raw.get("comments_count")),
        "likes": _safe_int(raw.get("attitudes_count")),
        "pics": _safe_int(pics),
        "is_long": bool(raw.get("isLongText")),
        "url": f"https://weibo.com/{uid}/{mblogid}" if uid and mblogid else "",
    }


def dedupe_posts(posts: list[dict]) -> list[dict]:
    seen, unique = set(), []
    for post in posts:
        pid = post.get("id") or ""
        if not pid or pid in seen:
            continue
        seen.add(pid)
        unique.append(post)
    return unique


def merge_posts(data: dict[str, list[dict]]) -> list[dict]:
    """跨频道按帖子 ID 去重，并保留首次出现的频道名。"""
    seen, merged = set(), []
    for channel, posts in data.items():
        for post in posts:
            pid = post.get("id") or ""
            if not pid or pid in seen:
                continue
            seen.add(pid)
            item = dict(post)
            item["channel"] = channel
            merged.append(item)
    return merged


# ==================== 采集客户端 ====================

class ChaohuaClient:
    """访客态超话采集器。progress(msg) 用于回传进度，stop_event 用于停止。"""

    def __init__(self, topic_id: str, progress=None, stop_event: threading.Event | None = None):
        self.topic_id = extract_topic_id(topic_id).lower()
        if len(self.topic_id) > 85:
            raise ChaohuaError("超话目标格式无效")
        self.progress = progress
        self.stop_event = stop_event or threading.Event()
        self.session: requests.Session | None = None
        self._xsrf = ""
        self._failed = False
        self._deadline = time.monotonic() + _MAX_SECONDS
        self._received = self._requests = 0

    # ---------- 会话 ----------
    def _say(self, message: str):
        if self.progress is not None:
            try:
                self.progress(message)
            except Exception:
                pass

    def build_session(self) -> requests.Session:
        """两步换取访客 cookie：genvisitor 拿 tid → incarnate 换 SUB/SUBP。"""
        self._check()
        if self.session is not None:
            return self.session
        session = requests.Session()
        session.trust_env = False
        session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        self.session = session
        fingerprint = {
            "os": "1", "browser": "Chrome142", "fonts": "undefined",
            "screenInfo": "1920*1080*24", "plugins": "",
        }
        try:
            text = self._exchange("POST",
                "https://passport.weibo.com/visitor/genvisitor",
                data={"cb": "gen_callback", "fp": json.dumps(fingerprint)},
                media_types={"application/json", "text/javascript", "application/javascript", "text/plain"},
            )
            value = _visitor_json(text, "gen_callback")
            payload = value.get("data", value) if type(value) is dict else None
            if (type(payload) is not dict or type(value.get("retcode", 20000000)) is not int
                    or value.get("retcode", 20000000) != 20000000
                    or "data" in value and "tid" in value):
                raise _invalid_response()
            tid = payload.get("tid")
            # An opaque visitor ticket is URL-encoded by requests; punctuation
            # (including base64 padding) is not a reason to reject a valid ticket.
            if type(tid) is not str or not 1 <= len(tid) <= 4096 or any(ord(ch) <= 32 or ord(ch) > 126 for ch in tid):
                raise ChaohuaError("访客身份获取失败（未返回 tid）")
            visitor_reply = self._exchange("GET",
                "https://passport.weibo.com/visitor/visitor",
                params={
                    "a": "incarnate", "t": tid, "w": "2", "c": "095",
                    "gc": "", "cb": "cross_domain", "from": "weibo",
                    "_rand": str(int(time.time() * 1000)),
                },
                media_types={"application/json", "text/javascript", "application/javascript", "text/plain"},
            )
            reply = _visitor_json(visitor_reply, "cross_domain", allow_json=True)
            if (type(reply) is not dict or type(reply.get("retcode")) is not int
                    or reply["retcode"] != 20000000
                    or "data" in reply and type(reply["data"]) is not dict):
                raise ChaohuaError("访客身份未能安全建立")
            # 访问目标页：服务端下发 XSRF-TOKEN，并把超话上下文写入 cookie
            self._exchange("GET", page_url(self.topic_id),
                           media_types={"text/html", "application/xhtml+xml", "application/json"})
        except Exception:
            self._reject()
            raise
        return session

    def _check(self):
        if self.stop_event.is_set():
            raise ChaohuaStopped("已停止")
        if self._failed or time.monotonic() >= self._deadline:
            raise ChaohuaError("超话采集已停止或超过总时间预算")

    def _reject(self):
        self._failed = True
        self._xsrf = ""
        if self.session is not None:
            session = self.session
            self.session = None
            try:
                session.close()
            except Exception:
                pass

    def close(self):
        """Release this operation's ephemeral identity; never rebuild it implicitly."""
        self._reject()

    def _flow(self, value, *, overview=False):
        if (not isinstance(value, str) or not value.startswith(self.topic_id)
                or len(value) > len(self.topic_id) + 128
                or not re.fullmatch("[A-Za-z0-9_-]+", value)
                or value == self.topic_id and not overview
                or value != self.topic_id and not value[len(self.topic_id):].startswith("_")):
            raise ChaohuaError("超话频道超出选中目标范围")
        return value

    def _validate_cursor(self, key, value):
        """Validate one bounded cursor field before it can be sent back."""
        if key in ("since_id", "page_common_ext", "first_page_request_id"):
            valid = (type(value) is str and 1 <= len(value) <= 4096
                     and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value))
        elif key == "page":
            valid = type(value) is int and 0 <= value <= 100000
        elif key == "count":
            valid = type(value) is int and 0 <= value <= 1000
        elif key == "max_id":
            valid = type(value) is int and 0 <= value < 2 ** 63
        else:
            valid = False
        if not valid:
            self._reject()
            raise _invalid_response()

    def _exchange(self, method, url, *, params=None, data=None, headers=None, media_types):
        """Exact official routes, pinned public TLS, no proxy or redirects."""
        connection = raw = None
        try:
            self._check()
            request = requests.Request(method, url, params=params, data=data, headers=headers)
            prepared = self.session.prepare_request(request)
            host = urlsplit(prepared.url).hostname or ""
            host, path = wire._target(prepared.url, wire._Policy(host, frozenset(), ""))
            route = (method, host, urlsplit(prepared.url).path)
            allowed = {
                ("POST", "passport.weibo.com", "/visitor/genvisitor"),
                ("GET", "passport.weibo.com", "/visitor/visitor"),
                ("GET", "weibo.com", "/p/" + self.topic_id),
                ("GET", "weibo.com", "/ajax_proxy/chaohua/page"),
            }
            if route not in allowed or len(prepared.url) > 16384:
                raise ChaohuaError("超话请求目标不在受控范围")
            clean = dict(prepared.headers)
            clean.pop("Cookie", None)
            cookie_header = self._cookie_header(prepared.url)
            if cookie_header:
                clean["Cookie"] = cookie_header
            clean.update({"Accept-Encoding": "identity", "Connection": "close"})
            if host != "weibo.com" or route[2] != "/ajax_proxy/chaohua/page":
                clean.pop("X-XSRF-TOKEN", None)
            if (len(clean) > 32 or sum(len(k) + len(v) for k, v in clean.items()) > 32768
                    or any(ord(ch) < 32 or ord(ch) == 127 for k, v in clean.items() for ch in k + v)):
                raise ChaohuaError("超话请求头格式无效")
            body = prepared.body or b""
            body = body.encode("utf-8") if isinstance(body, str) else body
            if not isinstance(body, bytes) or len(body) > 65536:
                raise ChaohuaError("超话请求体超过安全范围")
            self._requests += 1
            if self._requests > _MAX_REQUESTS:
                raise ChaohuaError("超话请求超过累计预算")
            deadline = min(self._deadline, time.monotonic() + 30)
            def stopped():
                return self.stop_event.is_set() or self._failed or time.monotonic() >= deadline
            addresses = wire._addresses(host, stopped, deadline)
            context = ssl.create_default_context()
            context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection(host, addresses, 10, context, stopped, deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            for key, value in clean.items():
                self._check()
                connection.putheader(key, value)
            self._check()
            connection.endheaders(body)
            raw = connection.getresponse()
            response = wire.DownloadResponse(connection, raw, stopped, deadline)
            if response.status_code != 200:
                raise ChaohuaError("超话平台未接受请求，已停止")
            types = [v for k, v in raw.getheaders() if k.lower() == "content-type"]
            if len(types) != 1 or types[0].partition(";")[0].strip().lower() not in media_types:
                raise _invalid_response()
            if response.content_length is not None and response.content_length > _MAX_BODY:
                raise ChaohuaError("超话响应超过大小预算")
            content = bytearray()
            for chunk in response.iter_content(65536):
                self._check()
                self._received += len(chunk)
                if len(content) + len(chunk) > _MAX_BODY or self._received > _MAX_TOTAL:
                    raise ChaohuaError("超话响应超过大小预算")
                content.extend(chunk)
            self._check()
            # Guest response tickets remain in this one in-memory session.
            for key, value in raw.getheaders():
                if key.lower() != "set-cookie":
                    continue
                cookies = _parse_guest_cookie(value)
                for name, item in cookies.items():
                    domain = (item["domain"] or host).lstrip(".").lower()
                    request_path = route[2]
                    default_path = request_path.rsplit("/", 1)[0] or "/"
                    cookie_path = item["path"] if item["path"].startswith("/") else default_path
                    if (domain not in (host, "weibo.com") or len(item.value) > 16384
                            or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,256}", name)
                            or not cookie_path.startswith("/") or len(cookie_path) > 4096):
                        raise _invalid_response()
                    # Keep the server path: a page-only ticket must not gain API scope.
                    expires = None
                    if item["max-age"]:
                        if not re.fullmatch(r"-?[0-9]{1,10}", item["max-age"]):
                            raise _invalid_response()
                        expires = int(time.time()) + int(item["max-age"])
                    elif item["expires"]:
                        try:
                            expires = int(parsedate_to_datetime(item["expires"]).timestamp())
                        except Exception:
                            raise _invalid_response() from None
                    if expires is not None and expires <= time.time():
                        if any(c.domain == domain and c.path == cookie_path and c.name == name for c in self.session.cookies):
                            self.session.cookies.clear(domain, cookie_path, name)
                    else:
                        ticket = requests.cookies.create_cookie(name, item.value, domain=domain,
                            path=cookie_path, secure=True, expires=expires)
                        ticket.domain_specified = bool(item["domain"])
                        self.session.cookies.set_cookie(ticket)
            if len(self.session.cookies) > 64:
                raise _invalid_response()
            return bytes(content).decode("utf-8-sig", errors="strict")
        except ChaohuaStopped:
            self._reject()
            raise
        except Exception:
            self._reject()
            if self.stop_event.is_set():
                raise ChaohuaStopped("已停止") from None
            raise ChaohuaError("超话连接或响应未能安全完成") from None
        finally:
            wire._close_transport(connection, raw)

    def _cookie_header(self, url):
        host, path = urlsplit(url).hostname, urlsplit(url).path or "/"
        selected = []
        for ticket in self.session.cookies if self.session else ():
            domain = ticket.domain.lstrip(".").lower()
            domain_ok = host == domain or ticket.domain_specified and host.endswith("." + domain)
            scope = ticket.path or "/"
            path_ok = path == scope or path.startswith(scope) and (scope.endswith("/") or path[len(scope):].startswith("/"))
            if domain_ok and path_ok and (ticket.expires is None or ticket.expires > time.time()):
                selected.append(ticket)
        selected.sort(key=lambda ticket: -len(ticket.path or "/"))
        return "; ".join(ticket.name + "=" + ticket.value for ticket in selected)

    def _headers(self) -> dict:
        # Derive the CSRF header only from cookies applicable to this API URL.
        # A page-only ticket must not gain API scope through an unqualified get().
        cookie_header = self._cookie_header(API_PAGE)
        tokens = [part.strip().partition("=")[2] for part in (cookie_header or "").split(";")
                  if part.strip().partition("=")[0] == "XSRF-TOKEN"]
        if len(tokens) > 1:
            raise _invalid_response()
        return {
            "Referer": page_url(self.topic_id),
            "X-Requested-With": "XMLHttpRequest",
            "X-XSRF-TOKEN": tokens[0] if tokens else "",
            "Accept": "application/json, text/plain, */*",
        }

    def _sleep(self, seconds: float):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop_event.is_set():
                return
            self._check()
            time.sleep(min(0.1, max(0.0, end - time.monotonic())))

    def _request(self, params: dict) -> dict:
        """Use the bounded transport once; refusal is terminal for this client."""
        try:
            self._check()
            if type(params) is not dict or not params or set(params) - _CURSOR_ALLOWED:
                raise _invalid_response()
            self._flow(params.get("flowId"), overview=True)
            for key in _CURSOR_KEYS:
                if key in params:
                    self._validate_cursor(key, params[key])
            if self.session is None:
                self._say("正在换取访客身份 ...")
                self.build_session()
            data = _strict_json(self._exchange("GET", API_PAGE, params=params,
                headers=self._headers(), media_types={"application/json"}))
            if type(data) is dict:
                success = {"ok": ((int, 1),), "code": ((int, 100000), (str, "100000")),
                           "retcode": ((int, 20000000),)}
                for key, values in success.items():
                    if key in data and not any(type(data[key]) is kind and data[key] == value for kind, value in values):
                        raise ChaohuaError("超话平台未接受请求，已停止")
            if (type(data) is not dict or type(data.get("items")) is not list
                    or len(data["items"]) > _MAX_ITEMS
                    or any(type(item) is not dict for item in data["items"])):
                raise _invalid_response()
            return data
        except Exception:
            self._reject()
            raise

    # ---------- 头部 / 频道 ----------
    def fetch_overview(self) -> dict:
        try:
            return self._fetch_overview()
        except Exception:
            self.close()
            raise

    def _fetch_overview(self) -> dict:
        """返回超话基础信息 + 频道列表（flowId 从接口动态读取）。"""
        data = self._request({"flowId": self.topic_id})
        wrapper = data.get("header")
        if type(wrapper) is not dict or type(wrapper.get("data")) is not dict:
            self._reject()
            raise _invalid_response()
        header = wrapper["data"]
        if header.get("oid") not in (None, "", self.topic_id, "1022:" + self.topic_id):
            self._reject()
            raise _invalid_response()
        for key in ("nick", "page_title", "desc", "oid", "portrait_hd"):
            if header.get(key) is not None and type(header[key]) is not str:
                self._reject()
                raise _invalid_response()
        desc_more = header.get("desc_more", [])
        labels_raw = header.get("label_list", [])
        if (type(desc_more) is not list or len(desc_more) > 128
                or type(labels_raw) is not list or len(labels_raw) > 128
                or any(type(item) is not dict for item in desc_more + labels_raw)):
            self._reject()
            raise _invalid_response()
        stats: dict[str, str] = {}
        for item in desc_more:
            if any(item.get(key) is not None and type(item[key]) is not str for key in ("desc", "desc_num")):
                self._reject()
                raise _invalid_response()
            key = (item.get("desc") or "").strip()
            if key:
                stats[key] = item.get("desc_num") or ""
        if any(x.get("text") is not None and type(x["text"]) is not str for x in labels_raw):
            self._reject()
            raise _invalid_response()
        labels = [x["text"] for x in labels_raw if x.get("text")]
        shared = header.get("share_content", {})
        channel_info = data.get("channelInfo", {})
        if (type(shared) is not dict or type(channel_info) is not dict
                or shared.get("description") is not None and type(shared["description"]) is not str):
            self._reject()
            raise _invalid_response()
        channel_rows = channel_info.get("channels", [])
        if type(channel_rows) is not list or len(channel_rows) > _MAX_CHANNELS:
            self._reject()
            raise _invalid_response()

        channels = []
        for channel in channel_rows:
            if type(channel) is not dict:
                self._reject()
                raise _invalid_response()
            flow_id = self._flow(channel.get("flowId"))
            if any(channel.get(key) is not None and type(channel[key]) is not str for key in ("title", "name")):
                self._reject()
                raise _invalid_response()
            name = (channel.get("title") or channel.get("name") or "").strip()
            if not name:
                name = flow_id.rsplit("_-_", 1)[-1] or "频道"
            channels.append({
                "name": name,
                "flow_id": flow_id,
                "max_pages": DEFAULT_MAX_PAGES.get(name, 10),
            })
        if not channels:
            channels = [
                {"name": name, "flow_id": self.topic_id + suffix, "max_pages": pages}
                for name, suffix, pages in FALLBACK_CHANNELS
            ]

        fans_label, fans_str = "", ""
        for key, value in stats.items():
            if key != "帖子":
                fans_label, fans_str = key, value
                break

        return {
            "nick": header.get("nick") or "",
            "page_title": header.get("page_title") or "",
            "desc": _clean_text(header.get("desc")),
            "labels": labels,
            "post_count_str": stats.get("帖子", ""),
            "fans_label": fans_label,
            "fans_str": fans_str,
            "share_desc": shared.get("description") or "",
            "topic_id": self.topic_id,
            "portrait": header.get("portrait_hd") or "",
            "channels": channels,
            "url": page_url(self.topic_id),
        }

    # ---------- 频道翻页 ----------
    def crawl_channel(self, name: str, flow_id: str, max_pages: int) -> tuple[list[dict], int]:
        try:
            return self._crawl_channel(name, flow_id, max_pages)
        except Exception:
            self.close()
            raise

    def _crawl_channel(self, name: str, flow_id: str, max_pages: int) -> tuple[list[dict], int]:
        """游标翻页：since_id 原样回传；每页保留 flowId；到底或达到页数上限停止。"""
        self._flow(flow_id)
        if (type(name) is not str or not 1 <= len(name) <= 256
                or type(max_pages) is not int or not 1 <= max_pages <= _MAX_PAGES):
            self._reject()
            raise ChaohuaError("超话频道或页数超出安全范围")
        params = {"flowId": flow_id}
        posts: list[dict] = []
        seen_requests = set()
        pages = 0
        while pages < max_pages and not self.stop_event.is_set():
            signature = tuple(sorted((key, str(value)) for key, value in params.items()))
            if signature in seen_requests:
                break
            seen_requests.add(signature)
            try:
                data = self._request(params)
            except ChaohuaStopped:
                break
            feeds = [item.get("data") for item in data["items"] if item.get("category") == "feed"]
            if any(type(item) is not dict for item in feeds):
                self._reject()
                raise _invalid_response()
            if not feeds:
                break
            posts.extend(normalize_post(item) for item in feeds)
            pages += 1
            self._say(f"「{name}」第 {pages} 页 +{len(feeds)} 条，累计 {len(posts)} 条")

            more = data.get("moreInfo", {})
            if type(more) is not dict:
                self._reject()
                raise _invalid_response()
            next_params = more.get("params", {})
            if type(next_params) is not dict or set(next_params) - _CURSOR_ALLOWED:
                self._reject()
                raise _invalid_response()
            if "flowId" in next_params and next_params["flowId"] != flow_id:
                self._reject()
                raise _invalid_response()
            if "since_id" not in next_params or next_params["since_id"] == "":
                break
            for key in _CURSOR_KEYS:
                if key in next_params:
                    self._validate_cursor(key, next_params[key])
            params = {"flowId": flow_id}
            for key in _CURSOR_KEYS:
                if key in next_params:
                    params[key] = next_params[key]
            self._sleep(PAGE_INTERVAL)
        return posts, pages

    def crawl(self, channels: list[dict]) -> dict[str, list[dict]]:
        """依次采集选中频道，返回 {频道名: 去重后帖子列表}。"""
        try:
            return self._crawl(channels)
        finally:
            self.close()

    def _crawl(self, channels: list[dict]) -> dict[str, list[dict]]:
        if type(channels) is not list or not 1 <= len(channels) <= _MAX_CHANNELS:
            raise ChaohuaError("超话频道数量超出安全范围")
        names, flows = set(), set()
        for channel in channels:
            if type(channel) is not dict or set(channel) != {"name", "flow_id", "max_pages"}:
                raise _invalid_response()
            name, flow = channel["name"], self._flow(channel["flow_id"])
            if (type(name) is not str or not 1 <= len(name) <= 256 or name in names or flow in flows
                    or type(channel["max_pages"]) is not int or not 1 <= channel["max_pages"] <= _MAX_PAGES):
                raise _invalid_response()
            names.add(name)
            flows.add(flow)
        result: dict[str, list[dict]] = {}
        total = len(channels)
        for index, channel in enumerate(channels, 1):
            if self.stop_event.is_set():
                self._say("已停止采集")
                break
            name = channel.get("name") or "频道"
            flow_id = channel.get("flow_id") or ""
            max_pages = channel["max_pages"]
            self._say(f"[{index}/{total}] 开始采集「{name}」（最多 {max_pages} 页）")
            posts, pages = self.crawl_channel(name, flow_id, max_pages)
            unique = dedupe_posts(posts)
            result[name] = unique
            self._say(f"[{index}/{total}]「{name}」完成：{pages} 页 / {len(posts)} 条（去重后 {len(unique)}）")
        return result


def fetch_overview(topic_id: str, progress=None, stop_event=None) -> dict:
    """便捷入口：建立访客会话并返回超话头部信息。"""
    client = ChaohuaClient(topic_id, progress=progress, stop_event=stop_event)
    try:
        return client.fetch_overview()
    finally:
        client.close()


# ==================== 统计 ====================

def build_summary(data: dict[str, list[dict]]) -> dict:
    merged = merge_posts(data)
    channel_stats = []
    for channel, posts in data.items():
        likes = [post["likes"] for post in posts]
        dates = [post["dt"] for post in posts if post.get("dt")]
        channel_stats.append({
            "name": channel,
            "count": len(posts),
            "avg_likes": sum(likes) / len(likes) if likes else 0.0,
            "median_likes": statistics.median(likes) if likes else 0,
            "max_likes": max(likes) if likes else 0,
            "pic_rate": 100 * sum(1 for post in posts if post["pics"] > 0) / len(posts) if posts else 0.0,
            "authors": len({post["author"] for post in posts if post["author"]}),
            "start": min(dates).strftime("%Y-%m-%d") if dates else "",
            "end": max(dates).strftime("%Y-%m-%d") if dates else "",
        })

    author_posts = Counter(post["author"] or "（未知）" for post in merged)
    author_likes: Counter = Counter()
    author_max_likes: dict[str, int] = defaultdict(int)
    sources = Counter()
    regions = Counter()
    months: dict[str, dict] = defaultdict(lambda: {"count": 0, "likes": 0, "max": 0})
    daily: dict[str, dict] = defaultdict(lambda: {
        "count": 0, "likes": 0, "comments": 0, "reposts": 0})
    hours = [0] * 24
    weekdays = [0] * 7

    for post in merged:
        author = post["author"] or "（未知）"
        author_likes[author] += post["likes"]
        author_max_likes[author] = max(author_max_likes[author], post["likes"])
        sources[post["source"] or "（未知）"] += 1
        regions[post["region"] or "（未知）"] += 1
        dt = post.get("dt")
        if dt is not None:
            month = dt.strftime("%Y-%m")
            months[month]["count"] += 1
            months[month]["likes"] += post["likes"]
            months[month]["max"] = max(months[month]["max"], post["likes"])
            day = dt.strftime("%Y-%m-%d")
            daily[day]["count"] += 1
            daily[day]["likes"] += post["likes"]
            daily[day]["comments"] += post["comments"]
            daily[day]["reposts"] += post["reposts"]
            hours[dt.hour] += 1
            weekdays[dt.weekday()] += 1

    return {
        "unique": len(merged),
        "raw_total": sum(len(posts) for posts in data.values()),
        "channels": channel_stats,
        "authors_top": author_posts.most_common(10),
        "likes_top": [(name, likes, author_max_likes[name])
                      for name, likes in author_likes.most_common(10)],
        "months": [(month, months[month]) for month in sorted(months)],
        "daily": [(day, daily[day]) for day in sorted(daily)],
        "sources_top": sources.most_common(10),
        "regions_top": regions.most_common(10),
        "hours": hours,
        "weekdays": weekdays,
    }


# ==================== Excel 导出 ====================

class _ChaohuaNativeWorkbook:
    """Bounded seekable original writer with a sealed native download receipt."""
    def __init__(self, path, checkpoint):
        from toolbox.native_export_file import NativeExportFile
        self._checkpoint = checkpoint
        self.failed = self.closed = False
        self.published, self.receipts = {}, {}
        self.size = 0
        self._native = NativeExportFile(self, path)

    def reject(self):
        self.failed = True
        raise ValueError("超话导出文件写入或资源校验失败") from None

    def checkpoint(self):
        if self.failed:
            self.reject()
        try:
            self._checkpoint()
        except BaseException:
            self.failed = True
            raise

    def _ready(self):
        self.checkpoint()
        if self.closed:
            self.reject()

    def tell(self):
        self._ready()
        value = self._native.tell()
        if type(value) is not int or not 0 <= value <= self.size:
            self.reject()
        return value

    def seek(self, offset, whence=0):
        self._ready()
        if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
            self.reject()
        position = offset + (self.tell() if whence == 1 else self.size if whence == 2 else 0)
        if not 0 <= position <= self.size:
            self.reject()
        result = self._native.seek(offset, whence)
        if type(result) is not int or result != position:
            self.reject()
        return result

    def write(self, data):
        self._ready()
        if type(data) not in (bytes, bytearray, memoryview):
            self.reject()
        view = memoryview(data).cast("B")
        end = self.tell() + view.nbytes
        if end > 32 * 1024 * 1024:
            self.reject()
        try:
            written = 0
            while written < view.nbytes:
                self.checkpoint()
                chunk = view[written:written + 65536]
                count = self._native.write(chunk)
                if type(count) is not int or not 0 < count <= chunk.nbytes:
                    self.reject()
                written += count
            self.size = max(self.size, end)
            self.checkpoint()
            return written
        except BaseException:
            self.failed = True
            raise

    def flush(self):
        self._ready()
        self._native.flush()
        self.checkpoint()

    def close(self):
        if self.closed:
            if self.failed:
                self.reject()
            return
        self.closed = True
        try:
            self._native.close()
        except BaseException:
            self.failed = True
            raise


def export_xlsx(info: dict, data: dict[str, list[dict]], path: str | Path | None = None,
                *, with_receipt=False, snapshots=None):
    import secrets

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from toolbox import output_privacy
    from toolbox.export_output import ExportOutputs, save_workbook

    failure = "超话导出内容格式或资源限制校验失败，请减少数量后重试"
    if type(with_receipt) is not bool:
        raise ValueError(failure)
    deadline, input_bytes = time.monotonic() + 30, 0
    publishing = False

    def checkpoint():
        if not publishing and time.monotonic() >= deadline:
            raise ValueError(failure)

    def text(value):
        nonlocal input_bytes
        checkpoint()
        if value is None:
            value = ""
        if type(value) is not str or len(value) > 32767:
            raise ValueError(failure)
        try:
            size = len(value.encode("utf-8"))
            if (size > 65536 or input_bytes + size > 8 * 1024 * 1024
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value)):
                raise ValueError(failure)
            cleaned = output_privacy.clean_text(value)
            if type(cleaned) is not str or len(cleaned) > 32767:
                raise ValueError(failure)
            cleaned_size = len(cleaned.encode("utf-8"))
            # Charge both source and sanitized forms: derived text is an additional
            # render input and must not bypass the aggregate budget.
            charge = size + cleaned_size
            if (cleaned_size > 65536 or input_bytes + charge > 8 * 1024 * 1024
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", cleaned)):
                raise ValueError(failure)
            input_bytes += charge
            return cleaned
        except Exception:
            raise ValueError(failure) from None

    def number(value):
        checkpoint()
        if type(value) is not int or not 0 <= value <= (1 << 53) - 1:
            raise ValueError(failure)
        return value

    if (type(info) is not dict or len(info) > 64 or type(data) is not dict
            or len(data) > 32):
        raise ValueError(failure)
    if snapshots is None:
        snapshots = []
    if type(snapshots) is not list or len(snapshots) > 5000:
        raise ValueError(failure)
    safe_info = {key: text(info.get(key)) for key in (
        "nick", "topic_id", "url", "desc", "post_count_str",
        "fans_label", "fans_str", "share_desc")}
    labels = info.get("labels")
    if labels is None:
        labels = []
    if type(labels) is not list or len(labels) > 128:
        raise ValueError(failure)
    safe_info["labels"] = [text(label) for label in labels]
    text(" / ".join(safe_info["labels"]))
    safe_data, total, post_ids = {}, 0, {}
    for channel, posts in data.items():
        checkpoint()
        if type(channel) is not str or type(posts) is not list or len(posts) > 5000 - total:
            raise ValueError(failure)
        total += len(posts)
        clean_channel = text(channel)
        if clean_channel in safe_data:
            raise ValueError(failure)
        clean_posts = []
        for post in posts:
            checkpoint()
            if type(post) is not dict or len(post) > 64:
                raise ValueError(failure)
            clean = {key: text(post.get(key)) for key in (
                "id", "mblogid", "author", "uid", "dt_str", "text",
                "source", "region", "url")}
            raw_id = post.get("id") or ""
            if clean["id"] in post_ids and post_ids[clean["id"]] != raw_id:
                raise ValueError(failure)
            post_ids[clean["id"]] = raw_id
            for key in ("author_followers", "reposts", "comments", "likes", "pics"):
                clean[key] = number(post.get(key, 0))
            for key in ("author_verified", "is_long"):
                value = post.get(key)
                if value is not None and type(value) is not bool:
                    raise ValueError(failure)
                clean[key] = value
            value = post.get("dt")
            if value is not None and (type(value) is not datetime or value.tzinfo is not None):
                raise ValueError(failure)
            clean["dt"] = value
            clean_posts.append(clean)
        safe_data[clean_channel] = clean_posts
    text("、".join(safe_data))
    info, data = safe_info, safe_data

    default_path = path is None
    if path is None:
        from toolbox.config_manager import export_category_path, get_export_dir_readonly
        base = export_category_path("weibo_chaohua", get_export_dir_readonly())
        nick = re.sub(r'[\\/:*?"<>|]', "_", info.get("nick") or info.get("topic_id") or "微博超话")[:80]
        if not nick.endswith("超话"):
            nick += "超话"
        suffix = "数据采集" if data else "运营数据"
        path = base / f"{nick}_{suffix}_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    if type(path) not in (str, type(Path())):
        raise ValueError(failure)
    if len(str(path)) > 4096:
        raise ValueError(failure)
    path = Path(path).absolute()
    root = path.parent
    while not root.exists():
        checkpoint()
        root = root.parent
    output = ExportOutputs([root], workspace=root,
        open_output=lambda target: open(target, "xb", buffering=0), checkpoint=checkpoint,
        max_total_bytes=32 * 1024 * 1024, max_file_bytes=32 * 1024 * 1024, max_entries=128)
    output.path(path, missing=True)
    if default_path and path.exists():
        raise ValueError("同名导出文件已存在，请稍后重试")
    output.mkdir(path.parent)

    summary = build_summary(data)
    checkpoint()
    wb = Workbook()
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="E6A23C")
    head_align = Alignment(horizontal="center", vertical="center")
    used_titles: set[str] = set()

    def sheet_title(base: str) -> str:
        clean = re.sub(r"[\\/*?:\[\]]", "_", str(base))[:31] or "Sheet"
        # Validate each final candidate after replacement, truncation and suffix
        # composition; case-insensitive ownership prevents openpyxl renaming it.
        for index in range(len(used_titles) + 1):
            suffix = f"({index + 1})" if index else ""
            title = clean[:31 - len(suffix)] + suffix
            if text(title) != title:
                raise ValueError(failure)
            key = title.lower()
            if key not in used_titles:
                used_titles.add(key)
                return title
        raise ValueError(failure)

    def write_sheet(name: str, headers: list[str], rows: list[list],
                    widths: list[int] | None = None):
        ws = wb.create_sheet(sheet_title(name))
        ws.append(headers)
        for column in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=column)
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = head_align
        for row in rows:
            checkpoint()
            ws.append([text(value) if type(value) is str else value for value in row])
        if widths:
            for index, width in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(index)].width = width
        ws.freeze_panes = "A2"
        if ws.max_row > 1:
            ws.auto_filter.ref = ws.dimensions
        return ws

    # 汇总
    ws = wb.active
    ws.title = sheet_title("汇总")
    used_titles.add(ws.title.lower())
    summary_rows = [
        ("超话名称", info.get("nick") or ""),
        ("超话 ID", info.get("topic_id") or ""),
        ("页面地址", info.get("url") or ""),
        ("简介", info.get("desc") or ""),
        ("分类 / 签到", " / ".join(info.get("labels") or [])),
        ("帖子数（页面文案）", info.get("post_count_str") or ""),
        ("粉丝数（页面文案）",
         f'{info.get("fans_label") or "粉丝"} {info.get("fans_str") or ""}'.strip()),
        ("分享文案", info.get("share_desc") or ""),
        ("采集时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("采集频道", "、".join(data.keys())),
        ("帖子条数（含频道重复）", summary["raw_total"]),
        ("唯一帖子数（跨频道去重）", summary["unique"]),
        ("说明", "阅读量 / 影响力 / 榜单分数网页端不存在；"
                 "「最新」频道深翻会混入零星老帖。"),
    ]
    ws.append(["指标", "值"])
    for cell in ws[1]:
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = head_align
    for key, value in summary_rows:
        ws.append([text(key), text(value) if type(value) is str else value])
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 90
    ws.freeze_panes = "A2"
    for row in ws.iter_rows(min_row=2, max_col=2):
        row[1].alignment = Alignment(vertical="top", wrap_text=True)

    # 运营趋势：数据库快照优先，没有历史时保留本次解析值
    def delta_text(value):
        if type(value) not in (int, float):
            return ""
        if value == 0:
            return "0"
        return f"{'↑' if value > 0 else '↓'}{abs(int(value))}"

    snapshot_rows = []
    for row in snapshots:
        checkpoint()
        if type(row) is not dict or len(row) > 64:
            raise ValueError(failure)
        captured = row.get("captured_at")
        if type(captured) not in (int, float):
            raise ValueError(failure)
        try:
            captured_text = datetime.fromtimestamp(float(captured)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            raise ValueError(failure) from None
        snapshot_rows.append([
            captured_text,
            text(row.get("category_text") or ""),
            delta_text(row.get("rank_delta")),
            text(row.get("checkin_text") or ""),
            delta_text(row.get("checkin_delta")),
            text(row.get("post_count_str") or ""),
            delta_text(row.get("post_delta")),
            (text(row.get("fans_label") or "粉丝") + " "
             + text(row.get("fans_str") or "")).strip(),
            delta_text(row.get("fans_delta")),
        ])
    if not snapshot_rows:
        snapshot_rows.append([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            next((item for item in safe_info["labels"] if "签到" not in item), ""),
            "",
            next((item for item in safe_info["labels"] if "签到" in item), ""),
            "",
            safe_info["post_count_str"],
            "",
            (safe_info["fans_label"] or "粉丝") + " " + safe_info["fans_str"],
            "",
        ])
    write_sheet("运营趋势",
                ["采集时间", "分类排名", "排名变化", "今日签到", "签到变化",
                 "帖子数", "帖子变化", "粉丝数", "粉丝变化"],
                snapshot_rows, [20, 30, 10, 22, 10, 14, 10, 18, 10])

    if data:
        # 各频道明细
        detail_widths = [19, 13, 20, 15, 12, 9, 19, 70, 22, 16, 7, 7, 7, 8, 8, 46]
        for channel, posts in data.items():
            rows = [[post.get(key, "") for key, _label in POST_COLUMNS] for post in posts]
            write_sheet(channel, [label for _key, label in POST_COLUMNS],
                        rows, detail_widths)

        # 每日互动
        write_sheet("每日互动", ["日期", "帖数", "赞", "评论", "转发"],
                    [[day, item["count"], item["likes"], item["comments"], item["reposts"]]
                     for day, item in summary["daily"]],
                    [12, 10, 12, 10, 10])

        # 月度趋势
        write_sheet(
            "月度趋势", ["月份", "帖数", "点赞合计", "均赞", "最高赞"],
            [[month, item["count"], item["likes"],
              round(item["likes"] / item["count"], 1) if item["count"] else 0,
              item["max"]] for month, item in summary["months"]],
            [12, 10, 12, 10, 10],
        )

        # 作者榜（全局去重后统计）
        merged = merge_posts(data)
        author_likes: Counter = Counter()
        for post in merged:
            author_likes[post["author"] or "（未知）"] += post["likes"]
        write_sheet("作者榜-发帖", ["排名", "作者", "帖数", "累计获赞"],
                    [[rank, author, count, author_likes[author]]
                     for rank, (author, count) in enumerate(summary["authors_top"], 1)],
                    [8, 30, 10, 12])
        write_sheet("作者榜-获赞", ["排名", "作者", "累计获赞", "最高单帖赞"],
                    [[rank, author, likes, max_likes]
                     for rank, (author, likes, max_likes) in enumerate(summary["likes_top"], 1)],
                    [8, 30, 12, 12])

        # 设备 / 地区 / 时段
        total = max(1, summary["unique"])
        write_sheet("设备分布", ["设备", "帖数", "占比"],
                    [[name, count, f"{100 * count / total:.1f}%"]
                     for name, count in Counter(
                         post["source"] or "（未知）" for post in merged).most_common()],
                    [30, 10, 10])
        write_sheet("地区分布", ["地区", "帖数", "占比"],
                    [[name, count, f"{100 * count / total:.1f}%"]
                     for name, count in Counter(
                         post["region"] or "（未知）" for post in merged).most_common()],
                    [20, 10, 10])
        write_sheet("发帖时段", ["时段", "帖数"],
                    [[f"{hour:02d}时", count]
                     for hour, count in enumerate(summary["hours"])],
                    [10, 10])
        write_sheet("星期分布", ["星期", "帖数"],
                    [[WEEKDAY_NAMES[index], count]
                     for index, count in enumerate(summary["weekdays"])],
                    [10, 10])

        # 全局 TOP50
        top_posts = sorted(merged, key=lambda post: post["likes"], reverse=True)[:50]
        write_sheet(
            "全局TOP50",
            ["排名", "频道", "日期", "作者", "赞", "评论", "转发", "图片",
             "地区", "设备", "正文", "链接"],
            [[rank, post.get("channel", ""),
              post["dt"].strftime("%Y-%m-%d") if post.get("dt") else "",
              post["author"], post["likes"], post["comments"], post["reposts"],
              post["pics"], post["region"], post["source"],
              post["text"][:120], post["url"]]
             for rank, post in enumerate(top_posts, 1)],
            [6, 10, 12, 20, 8, 8, 8, 8, 14, 24, 70, 44],
        )

    if with_receipt:
        from toolbox.recording_download import RecordingReceipt
        stream = None
        try:
            for sheet in wb.worksheets:
                for row in sheet.iter_rows():
                    checkpoint()
                    for cell in row:
                        if type(cell.value) is str:
                            cell.value = text(cell.value)
                            cell.data_type = "s"
                            cell.hyperlink = None
            stream = _ChaohuaNativeWorkbook(path, checkpoint)
            save_workbook(wb, stream, checkpoint)
            checkpoint()
            stream.close()
            receipt = stream.receipts.get(path)
            if type(receipt) is not RecordingReceipt or receipt.size != stream.size:
                raise ValueError(failure)
            return path, receipt
        except Exception:
            raise ValueError(failure) from None
        finally:
            wb.close()
            if stream is not None and not stream.closed:
                stream.failed = True
                try:
                    stream.close()
                except Exception:
                    pass

    temporary = path.with_name("." + secrets.token_hex(12) + ".xlsx")
    try:
        for sheet in wb.worksheets:
            for row in sheet.iter_rows():
                checkpoint()
                for cell in row:
                    if type(cell.value) is str:
                        cell.value = text(cell.value)
                        cell.data_type = "s"
                        cell.hyperlink = None
        with output.open(temporary) as stream:
            save_workbook(wb, stream, checkpoint)
        checkpoint()
        if default_path and path.exists():
            raise ValueError(failure)
        # The completed file is the commit point; no timed work follows it.
        publishing = True
        output.replace(temporary, path, overwrite=not default_path)
        output.finish()
    except Exception:
        raise ValueError(failure) from None
    finally:
        wb.close()
        output.remove_owned(temporary)
    return path

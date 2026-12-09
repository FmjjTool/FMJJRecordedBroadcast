"""Bounded comment transport; reuse pinned TLS, never upload-engine routes.

Only the fixed account/archive/comment routes below are reachable. No redirects,
proxy environment, cookie jar, response-cookie persistence or implicit retries.
"""
from __future__ import annotations

from urllib.parse import urlsplit
import math
import re
import requests

from .bili_upload_http import Budget, Session, UploadHTTPError
from .sidecar_merge import _decode_bounded
from .quark import download_http as wire

ROUTES = {
    "account": ("GET", "api.bilibili.com", "/x/web-interface/nav"),
    "archives": ("GET", "member.bilibili.com", "/x2/creative/web/archives/sp"),
    "video": ("GET", "api.bilibili.com", "/x/web-interface/view"),
    "comments": ("GET", "api.bilibili.com", "/x/v2/reply"),
    "reply": ("GET", "api.bilibili.com", "/x/v2/reply/reply"),
    "image": ("POST", "api.bilibili.com", "/x/dynamic/feed/draw/upload_bfs"),
    "send": ("POST", "api.bilibili.com", "/x/v2/reply/add"),
    "pin": ("POST", "api.bilibili.com", "/x/v2/reply/top"),
}


_FIELDS = {
    "account": set(),
    "archives": {"pn", "ps"},
    "video": {"aid"},
    "comments": {"type", "oid", "pn", "ps", "sort"},
    "reply": {"type", "oid", "root", "pn", "ps"},
    "image": {"category", "biz", "csrf"},
    "send": {"type", "oid", "message", "plat", "root", "parent", "csrf"},
    "pin": {"type", "oid", "rpid", "action", "csrf"},
}


def _fields(operation, credential, fields):
    """Wire-level allowlist: no unpin, nested reply, arbitrary form or CSRF mix."""
    if type(fields) is not dict:
        raise ValueError
    required = _FIELDS[operation]
    optional = {"pictures"} if operation == "send" else set()
    if not required <= fields.keys() or fields.keys() - required - optional:
        raise ValueError
    if any(type(k) is not str or type(v) not in (str, int)
           or len(str(v)) > 16384 for k, v in fields.items()):
        raise ValueError
    for key in ("aid", "oid", "rpid"):
        if key in fields and (type(fields[key]) is not int or not 0 < fields[key] < 2**63):
            raise ValueError
    fixed = {"type": 1, "plat": 1, "sort": 0, "parent": 0, "action": 1}
    if operation == "send":
        fixed["root"] = 0
    if operation in {"comments", "reply"}:
        fixed.update(pn=1, ps=1)
    if operation == "archives":
        fixed["ps"] = 100
        if type(fields["pn"]) is not int or not 1 <= fields["pn"] <= 50:
            raise ValueError
    if operation == "reply" and (type(fields["root"]) is not int or not 0 < fields["root"] < 2**63):
        raise ValueError
    for key, value in fixed.items():
        if key in fields and (type(fields[key]) is not int or fields[key] != value):
            raise ValueError
    if "csrf" in fields:
        cookies = {}
        for part in credential.split(";"):
            key, sep, value = part.strip().partition("=")
            if not key:
                continue
            if not sep or key in cookies:
                raise ValueError
            cookies[key] = value
        csrf = fields["csrf"]
        if (type(csrf) is not str or not re.fullmatch(r"[0-9a-fA-F]{32}", csrf)
                or cookies.get("bili_jct") != csrf or not cookies.get("SESSDATA")):
            raise ValueError
    if operation == "image" and (fields["category"] != "daily" or fields["biz"] != "new_dyn"):
        raise ValueError
    if operation == "send":
        message = fields["message"]
        if (type(message) is not str or not 0 < len(message) <= 1000 or not message.strip()
                or any((ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) <= 159
                       or 0xD800 <= ord(c) <= 0xDFFF for c in message)):
            raise ValueError
        if "pictures" in fields:
            raw = fields["pictures"]
            if type(raw) is not str or len(raw) > 8192:
                raise ValueError
            pictures = _decode_bounded(raw.encode("utf-8"))
            if type(pictures) is not list or len(pictures) != 1:
                raise ValueError
            _picture_fields(pictures[0])


def _picture_fields(value):
    """Bound the public image metadata at the wire/storage boundary, not in Qt."""
    if type(value) is not dict or set(value) != {"img_src", "img_width", "img_height", "img_size"}:
        raise ValueError
    source = value["img_src"]
    if type(source) is not str or len(source) > 2048 or any(ord(c) <= 32 for c in source):
        raise ValueError
    parsed = urlsplit(source)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port is not None
            or parsed.query or parsed.fragment or "\\" in source
            or not re.fullmatch(r"[a-z0-9.-]+\.(?:hdslb|biliimg)\.com", host)
            or not parsed.path.startswith("/bfs/") or ".." in parsed.path.split("/")):
        raise ValueError
    width, height, size = (value[key] for key in ("img_width", "img_height", "img_size"))
    if (type(width) is not int or type(height) is not int or not 0 < width <= 8192
            or not 0 < height <= 8192 or width * height > 16_000_000
            or type(size) not in (int, float) or not math.isfinite(size) or not 0 < size <= 4096):
        raise ValueError


class CommentBudget(Budget):
    def __init__(self, check):
        super().__init__(check)
        import time
        self.deadline = time.monotonic() + 3600

    def charge(self, *, sent=0, received=0, request=False):
        super().charge(sent=sent, received=received, request=request)
        if self.requests > 1500 or self.sent > 128 * 1024**2 or self.received > 64 * 1024**2:
            raise UploadHTTPError("评论请求超过总预算")


class CommentTransport(Session):
    def __init__(self, check):
        super().__init__("comment", CommentBudget(check))

    def request(self, operation, *, credential, params=None, data=None, image=None):
        self.budget.check()
        if self.closed:
            raise UploadHTTPError("评论连接已关闭")
        try:
            method, host, route = ROUTES[operation]
            if (type(credential) is not str or not 0 < len(credential) <= 16384
                    or any(ord(c) < 32 or ord(c) > 126 for c in credential)):
                raise ValueError
            if method == "GET" and (data is not None or image is not None):
                raise ValueError
            if method == "POST" and params is not None:
                raise ValueError
            # Copy before validation/serialization so the caller cannot mutate the
            # field mapping between checks. POST is deliberately not a generic API.
            params = dict(params) if type(params) is dict else params
            data = dict(data) if type(data) is dict else data
            _fields(operation, credential, (params if params is not None else {}) if method == "GET" else data)
            files = None
            if image is not None:
                if (operation != "image" or type(image) is not bytes or not 0 < len(image) <= 2 * 1024**2
                        or not image.startswith(b"\x89PNG\r\n\x1a\n")):
                    raise ValueError
                files = {"file_up": ("comment.png", image, "image/png")}
            if operation == "image" and image is None:
                raise ValueError
            prepared = requests.Request(method, "https://" + host + route,
                headers={"Cookie": credential, "User-Agent": "Mozilla/5.0",
                         "Origin": "https://www.bilibili.com",
                         "Referer": "https://www.bilibili.com/"},
                params=params, data=data, files=files).prepare()
            parsed = urlsplit(prepared.url)
            actual_host, path = wire._target(prepared.url, wire._Policy(host, frozenset(), ""))
            if actual_host != host or parsed.path != route or parsed.fragment:
                raise ValueError
            body = prepared.body or b""
            body = body.encode("utf-8") if type(body) is str else body
            if type(body) is not bytes or len(body) > 3 * 1024**2:
                raise ValueError
            self.budget.charge(sent=len(body), request=True)
        except UploadHTTPError:
            raise
        except Exception:
            raise UploadHTTPError("评论请求参数或目标无效") from None
        return self._exchange(method, host, path, dict(prepared.headers), body, 45)

"""Bounded comment transport; reuse pinned TLS, never upload-engine routes.

Only the fixed account/archive/comment routes below are reachable. No redirects,
proxy environment, cookie jar, response-cookie persistence or implicit retries.
"""
from __future__ import annotations

from urllib.parse import urlsplit
import requests

from .bili_upload_http import Budget, Session, UploadHTTPError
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
            for fields in (params, data):
                if fields is not None and (type(fields) is not dict or len(fields) > 20
                        or any(type(k) is not str or type(v) not in (str, int)
                               or len(k) > 64 or len(str(v)) > 16384 for k, v in fields.items())):
                    raise ValueError
            files = None
            if image is not None:
                if operation != "image" or type(image) is not bytes or not 0 < len(image) <= 2 * 1024**2:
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

"""Bounded in-memory transport for Kuaishou comment reads; never saves sessions."""
from __future__ import annotations

import json
import re
import time

import httpx

MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REQUESTS = 120
MAX_SECONDS = 180
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_GRAPHQL = "https://www.kuaishou.com/graphql"
_QUERY = (
    "query commentListQuery($photoId: String, $pcursor: String) {"
    " visionCommentList(photoId: $photoId, pcursor: $pcursor) {"
    " commentCount pcursor rootComments {"
    " commentId authorId authorName content headurl timestamp likedCount"
    " subCommentCount subComments { commentId authorId authorName content"
    " headurl timestamp likedCount replyToUserName } } } }"
)
_MESSAGES = {
    "input": "快手抓取参数不符合安全要求",
    "network": "快手请求失败，请检查网络后重试",
    "auth": "快手需要登录或登录已失效",
    "blocked": "快手暂时拒绝访问，请稍后重试",
    "restricted": "快手平台限制抓取，请稍后在浏览器完成验证后重试",
    "rate": "快手请求过于频繁，请稍后再试",
    "parse": "快手响应结构无法识别，请稍后重试",
    "redirect": "快手请求被重定向，已停止本次请求",
    "limit": "快手抓取已达本轮资源或时限上限",
    "identity": "快手登录状态已变化，请重新抓取",
    "cancelled": "快手抓取已取消",
    "not_found": "快手内容不存在或已删除",
}


class KuaishouHTTPError(RuntimeError):
    def __init__(self, code):
        self.code = code if code in _MESSAGES else "network"
        super().__init__(_MESSAGES[self.code])


def checked_photo_id(value):
    text = str(value) if type(value) in (str, int) else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,128}", text):
        raise KuaishouHTTPError("input")
    return text


class Client:
    def __init__(self, cookie="", *, should_stop=None, identity_check=None):
        if (type(cookie) is not str or len(cookie) > 16384
                or any(ord(c) < 32 or ord(c) > 126 for c in cookie)):
            raise KuaishouHTTPError("input")
        self.cookie = cookie
        self.should_stop = should_stop
        self.identity_check = identity_check
        self.deadline = time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self.client = httpx.Client(timeout=httpx.Timeout(15, connect=5),
                                   follow_redirects=False, verify=True,
                                   trust_env=False,
                                   headers={"User-Agent": UA,
                                            "Accept-Encoding": "identity",
                                            "Content-Type": "application/json",
                                            "Referer": "https://www.kuaishou.com/"})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cookie = ""
        self.client.close()

    def check(self):
        if self.should_stop and self.should_stop():
            raise KuaishouHTTPError("cancelled")
        if time.monotonic() >= self.deadline:
            raise KuaishouHTTPError("limit")
        if self.identity_check:
            try:
                same = self.identity_check()
            except Exception:
                same = False
            if not same:
                raise KuaishouHTTPError("identity")

    def comments(self, photo_id, pcursor=""):
        photo_id = checked_photo_id(photo_id)
        if len(str(pcursor)) > 128 or any(ord(c) < 32 or ord(c) > 126 for c in str(pcursor)):
            raise KuaishouHTTPError("input")
        self.check()
        if self.requests >= MAX_REQUESTS:
            raise KuaishouHTTPError("limit")
        self.requests += 1
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        payload = {"operationName": "commentListQuery",
                   "variables": {"photoId": photo_id, "pcursor": str(pcursor)},
                   "query": _QUERY}
        self.client.cookies.clear()
        try:
            with self.client.stream("POST", _GRAPHQL, content=json.dumps(payload),
                                    headers=headers) as response:
                self.check()
                if 300 <= response.status_code < 400:
                    raise KuaishouHTTPError("redirect")
                if response.status_code in (401, 403):
                    raise KuaishouHTTPError("auth" if response.status_code == 401 else "blocked")
                if response.status_code == 429:
                    raise KuaishouHTTPError("rate")
                if response.status_code != 200:
                    raise KuaishouHTTPError("network")
                length = response.headers.get("content-length")
                if length and (not length.isascii() or not length.isdigit()
                               or int(length) > MAX_PAGE_BYTES):
                    raise KuaishouHTTPError("limit")
                body = bytearray()
                for chunk in response.iter_bytes(chunk_size=16384):
                    self.check()
                    if (len(body) + len(chunk) > MAX_PAGE_BYTES
                            or self.received + len(chunk) > MAX_TOTAL_BYTES):
                        raise KuaishouHTTPError("limit")
                    body.extend(chunk)
                    self.received += len(chunk)
                self.check()
                try:
                    document = json.loads(body)
                except (ValueError, UnicodeError, RecursionError):
                    raise KuaishouHTTPError("parse") from None
                if type(document) is not dict:
                    raise KuaishouHTTPError("parse")
                result = document.get("result")
                if result not in (None, 0, "0"):
                    message = str(document.get("error_msg")
                                  or document.get("message") or "")
                    if result in (50, 2001) or "captcha" in message.lower() \
                            or "antispam" in message.lower():
                        raise KuaishouHTTPError("restricted")
                    if result == 2 or "登录" in message:
                        raise KuaishouHTTPError("auth")
                    raise KuaishouHTTPError("blocked")
                errors = document.get("errors")
                if errors:
                    message = json.dumps(errors, ensure_ascii=False)
                    if "captcha" in message.lower() or "antispam" in message.lower():
                        raise KuaishouHTTPError("restricted")
                    if "登录" in message:
                        raise KuaishouHTTPError("auth")
                    raise KuaishouHTTPError("blocked")
                data = document.get("data")
                if type(data) is not dict or type(data.get("visionCommentList")) is not dict:
                    raise KuaishouHTTPError("parse")
                return data["visionCommentList"]
        except KuaishouHTTPError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            raise KuaishouHTTPError("parse") from None
        except httpx.HTTPError:
            raise KuaishouHTTPError("network") from None
        finally:
            self.client.cookies.clear()
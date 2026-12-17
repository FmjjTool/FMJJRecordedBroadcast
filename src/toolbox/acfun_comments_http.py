"""Bounded in-memory transport for AcFun comment/danmaku reads; never saves sessions."""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urlsplit

import httpx

MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_REQUESTS = 200
MAX_SECONDS = 180
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_HOST = "www.acfun.cn"
_COMMENT_PATH = "/rest/pc-direct/comment/list"
_DANMAKU_PATH = "/rest/pc-direct/new-danmaku/list"
_COMMENT_KEYS = {"sourceId", "sourceType", "page", "pivotCommentId",
                 "newPivotCommentId", "supportZtEmot"}
_MESSAGES = {
    "input": "AcFun 抓取参数不符合安全要求",
    "network": "AcFun 请求失败，请检查网络后重试",
    "auth": "AcFun 需要登录或登录已失效",
    "blocked": "AcFun 暂时拒绝访问，请稍后重试",
    "rate": "AcFun 请求过于频繁，请稍后再试",
    "parse": "AcFun 响应结构无法识别，请稍后重试",
    "redirect": "AcFun 请求被重定向，已停止本次请求",
    "limit": "AcFun 抓取已达本轮资源或时限上限",
    "identity": "AcFun 登录状态已变化，请重新抓取",
    "cancelled": "AcFun 抓取已取消",
    "not_found": "AcFun 内容不存在或已删除",
}


class AcFunHTTPError(RuntimeError):
    def __init__(self, code):
        self.code = code if code in _MESSAGES else "network"
        super().__init__(_MESSAGES[self.code])


def numeric(value, *, zero=True):
    text = str(value) if type(value) in (int, str) else ""
    if (not re.fullmatch(r"[0-9]{1,24}", text)
            or (not zero and int(text) == 0)):
        raise AcFunHTTPError("input")
    return text


def checked_url(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname != _HOST
                or parts.username or parts.password or parts.port not in (None, 443)
                or len(url) > 4096 or any(ord(c) < 32 for c in url)):
            raise ValueError
        return parts
    except (TypeError, ValueError):
        raise AcFunHTTPError("input") from None


class Client:
    def __init__(self, cookie="", *, should_stop=None, identity_check=None):
        if (type(cookie) is not str or len(cookie) > 16384
                or any(ord(c) < 32 or ord(c) > 126 for c in cookie)):
            raise AcFunHTTPError("input")
        self.cookie = cookie
        self.should_stop = should_stop
        self.identity_check = identity_check
        self.deadline = time.monotonic() + MAX_SECONDS
        self.requests = self.received = 0
        self.client = httpx.Client(timeout=httpx.Timeout(15, connect=5),
                                   follow_redirects=False, verify=True,
                                   trust_env=False,
                                   headers={"User-Agent": UA,
                                            "Accept-Encoding": "identity"})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cookie = ""
        self.client.close()

    def check(self):
        if self.should_stop and self.should_stop():
            raise AcFunHTTPError("cancelled")
        if time.monotonic() >= self.deadline:
            raise AcFunHTTPError("limit")
        if self.identity_check:
            try:
                same = self.identity_check()
            except Exception:
                same = False
            if not same:
                raise AcFunHTTPError("identity")

    def _read(self, response, *, json_mode):
        if 300 <= response.status_code < 400:
            raise AcFunHTTPError("redirect")
        if response.status_code in (401, 403):
            raise AcFunHTTPError("auth" if response.status_code == 401 else "blocked")
        if response.status_code == 429:
            raise AcFunHTTPError("rate")
        if response.status_code == 404:
            raise AcFunHTTPError("not_found")
        if response.status_code != 200:
            raise AcFunHTTPError("network")
        if json_mode:
            media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if media not in {"application/json", "text/json"}:
                raise AcFunHTTPError("parse")
        length = response.headers.get("content-length")
        if length and (not length.isascii() or not length.isdigit()
                       or int(length) > MAX_PAGE_BYTES):
            raise AcFunHTTPError("limit")
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            self.check()
            if (len(body) + len(chunk) > MAX_PAGE_BYTES
                    or self.received + len(chunk) > MAX_TOTAL_BYTES):
                raise AcFunHTTPError("limit")
            body.extend(chunk)
            self.received += len(chunk)
        self.check()
        if not json_mode:
            return bytes(body).decode("utf-8", errors="replace")
        try:
            document = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            raise AcFunHTTPError("parse") from None
        if type(document) is not dict:
            raise AcFunHTTPError("parse")
        stack, nodes = [(document, 0)], 0
        while stack:
            value, depth = stack.pop()
            nodes += 1
            if nodes > 100000 or depth > 32:
                raise AcFunHTTPError("limit")
            if type(value) is dict:
                stack.extend((v, depth + 1) for v in value.values())
            elif type(value) is list:
                stack.extend((v, depth + 1) for v in value)
        return document

    def _request(self, method, url, *, params=None, data=None, json_mode=True):
        self.check()
        checked_url(url)
        if self.requests >= MAX_REQUESTS:
            raise AcFunHTTPError("limit")
        self.requests += 1
        headers = {"Referer": "https://www.acfun.cn/"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        self.client.cookies.clear()
        try:
            with self.client.stream(method, url, params=params, data=data,
                                    headers=headers) as response:
                self.check()
                return self._read(response, json_mode=json_mode)
        except AcFunHTTPError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            raise AcFunHTTPError("parse") from None
        except httpx.HTTPError:
            raise AcFunHTTPError("network") from None
        finally:
            self.client.cookies.clear()

    def page(self, ac_id):
        ac_id = numeric(ac_id, zero=False)
        return self._request("GET", f"https://{_HOST}/v/ac{ac_id}", json_mode=False)

    def comments(self, douga_id, page, pivot_id="0", new_pivot=""):
        douga_id = numeric(douga_id, zero=False)
        page = int(page)
        pivot_id = numeric(pivot_id)
        if not 1 <= page <= 50:
            raise AcFunHTTPError("input")
        if len(str(new_pivot)) > 24 or not re.fullmatch(r"[0-9]*", str(new_pivot)):
            raise AcFunHTTPError("input")
        return self._request(
            "GET", f"https://{_HOST}{_COMMENT_PATH}",
            params={"sourceId": douga_id, "sourceType": "3", "page": str(page),
                    "pivotCommentId": pivot_id,
                    "newPivotCommentId": str(new_pivot),
                    "supportZtEmot": "true"})

    def danmaku(self, video_id, pcursor="1", count=200):
        video_id = numeric(video_id, zero=False)
        if (not re.fullmatch(r"[0-9]{1,8}", str(pcursor))
                or not 1 <= int(count) <= 500):
            raise AcFunHTTPError("input")
        return self._request(
            "POST", f"https://{_HOST}{_DANMAKU_PATH}",
            data={"resourceId": video_id, "resourceType": "9",
                  "enableAdvanced": "true", "pcursor": str(pcursor),
                  "count": str(count), "sortType": "1", "asc": "false"})
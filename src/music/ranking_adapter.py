"""Kugou song chart metadata (L4), with no account access or persistence.

Capability: signed HTTPS song search and chart summaries/details; no playback,
downloads, account fallback or chart-history reconstruction. Pages are bounded.

| Platform | Single song | Search | Timeline/tracking | Identity | Fallback |
| Kugou | chart metadata by album_audio_id | song candidates | unsupported | guest / injected enabled standard or lite identity | L3 only: lite expiry → enabled standard once |

Search and overview are always public. L3 selects lite if present, otherwise
standard or guest. Only an explicit expired login can trigger a new standard
attempt. L4 never picks accounts, refreshes them or follows redirects.
Search pages contain at most 50 candidates; chart pages at most 100 entries,
both stop at page 100. The documented guest detail request was rejected with
code 20010; this is reported as ParseChanged, never as an empty result or proof
that authentication is required. A successful live detail response is unverified.
Protocol: MakcRe/KuGouMusicApi (MIT), module/search.js, song_ranking.js,
song_ranking_filter.js and util/helper.js. The EchoMusic UI is not copied.

The exact routes below have independent request policies. Only the existing
public-DNS pinning, original-host TLS and bounded JSON primitives are reused;
their existing download/metadata route policies are not extended.
"""
from __future__ import annotations

import hashlib
import re
import ssl
import threading
import time
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit

from toolbox.quark import download_http as wire
from .complete_transport import MetadataHTTPError, decode_json

_HOST = "gateway.kugou.com"
_SEARCH = "/v2/search/song"
_INFO = "/grow/v1/song_ranking/play_page/ranking_info"
_FILTER = "/grow/v1/song_ranking/unlock/v2/ranking_filter"
_APPID = 1005
_CLIENTVER = 20489
_SIGN_SALT = "OIlwieks28dk2k092lksi2UIkp"  # Public Android protocol constant.
_PROFILES = {
    "standard": (_APPID, _CLIENTVER, _SIGN_SALT),
    "lite": (3116, 11440, "LnT6xpN3khm36zse0QzvmgTZ3waWdRSA"),
}
_DETAIL_HEADERS = {"kg-rc": "1", "kg-thash": "5d816a0", "kg-rec": "1",
                   "kg-rf": "B9EDA08A64250DEFFBCADDEE00F8F25F"}
_UA = "Android15-1070-11083-46-0-DiscoveryDRADProtocol-wifi"
MAX_BODY_BYTES = 2 * 1024**2
MAX_SECONDS = 20
MAX_PAGE = 100

_MESSAGES = {
    "invalid_input": "歌曲榜单查询参数无效",
    "auth_required": "平台要求登录，当前查询仅使用公开数据",
    "auth_expired": "酷狗登录状态已失效，榜单明细暂不可用",
    "rate_limited": "请求过于频繁，请稍后再试",
    "parse_changed": "平台榜单接口结构可能已变化",
    "network_error": "榜单查询网络异常，请稍后重试",
    "blocked": "平台暂时拒绝榜单查询",
    "cancelled": "榜单查询已取消",
    "resource_limit": "榜单查询已达到本次资源上限",
}


class RankingError(Exception):
    """Fixed messages never contain remote bodies, signed URLs or identity."""

    def __init__(self, code: str = "network_error"):
        self.code = code if code in _MESSAGES else "network_error"
        super().__init__(_MESSAGES[self.code])


class _Budget:
    def __init__(self, cancel, identity_check=None):
        if cancel is not None and not callable(cancel) and not isinstance(cancel, threading.Event):
            raise RankingError("invalid_input")
        self.cancel = cancel
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancelled = False
        self.identity_check = identity_check

    def check(self):
        if self.cancel is not None and not self.cancelled:
            try:
                self.cancelled = bool(self.cancel() if callable(self.cancel) else self.cancel.is_set())
            except Exception:
                self.cancelled = True
        if self.cancelled:
            raise RankingError("cancelled")
        if self.identity_check is not None:
            try:
                if self.identity_check() is False:
                    raise ValueError
            except Exception:
                raise RankingError("auth_required") from None
        if time.monotonic() >= self.deadline:
            raise RankingError("resource_limit")

    def stopped(self):
        try:
            self.check()
            return False
        except RankingError:
            return True


def _page(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise RankingError("invalid_input")
    return value


def _song_id(value):
    if type(value) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise RankingError("invalid_input")
    return value


def _keyword(value):
    if (type(value) is not str or not value.strip() or len(value) > 200
            or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)):
        raise RankingError("invalid_input")
    return value.strip()


def _auth_fields(value):
    """Only a caller-owned enabled identity may supply native query fields."""
    if value is None:
        return None
    if (type(value) is not dict or set(value) - {"token", "userid", "mid", "dfid"}
            or not {"token", "userid"}.issubset(value)):
        raise RankingError("invalid_input")
    token = value["token"]
    userid = value["userid"]
    if type(userid) is int:
        userid = str(userid)
    if (type(token) is not str or not re.fullmatch(r"[!-~]{1,4096}", token)
            or type(userid) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", userid)):
        raise RankingError("invalid_input")
    result = {"token": token, "userid": userid}
    for key in ("mid", "dfid"):
        item = value.get(key)
        if item is not None:
            if type(item) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item):
                raise RankingError("invalid_input")
            result[key] = item
    return result


def _route_params(route, params):
    """Validate at the actual execution boundary, including direct calls."""
    if type(route) is not str or type(params) is not dict:
        raise RankingError("invalid_input")
    if route == _SEARCH and set(params) == {"keyword", "page", "pagesize"}:
        return {"keyword": _keyword(params["keyword"]),
                "page": _page(params["page"], MAX_PAGE),
                "pagesize": _page(params["pagesize"], 50),
                "platform": "AndroidFilter", "iscorrection": 1,
                "privilegefilter": 0, "area_code": 1, "dopicfull": 1}
    if route == _INFO and set(params) == {"album_audio_id"}:
        return {"album_audio_id": _song_id(params["album_audio_id"])}
    if route == _FILTER and set(params) == {"album_audio_id", "page", "pagesize"}:
        return {"album_audio_id": _song_id(params["album_audio_id"]),
                "page": _page(params["page"], MAX_PAGE),
                "pagesize": _page(params["pagesize"], 100)}
    raise RankingError("invalid_input")


def _business_response(payload, route, page_size):
    """Recognize denial separately from an empty, successful result."""
    if type(payload) is not dict:
        raise RankingError("parse_changed")
    codes = [payload[k] for k in ("error_code", "err_code", "errcode") if k in payload]
    if any(type(code) not in (str, int) for code in codes):
        raise RankingError("parse_changed")
    try:
        error = int(codes[0]) if codes else 0
    except ValueError:
        raise RankingError("parse_changed") from None
    # Conflicting codes must not be mistaken for success or trigger a retry.
    if any(str(code) != str(error) for code in codes):
        raise RankingError("parse_changed")
    if error in (20017, 20018):
        status = payload.get("status")
        if type(status) not in (int, str) or str(status) != "0":
            raise RankingError("parse_changed")
        raise RankingError("auth_expired")
    if error == 20006:
        raise RankingError("auth_required")
    if error == 429:
        raise RankingError("rate_limited")
    if error == 20010:
        # The observed rejection code alone does not identify the root cause.
        # Do not disguise an unaccepted API contract as no charts or proof
        # that the caller needs to log in.
        raise RankingError("parse_changed")
    if error != 0:
        raise RankingError("blocked")
    if type(payload.get("status")) not in (int, str) or str(payload["status"]) != "1":
        raise RankingError("parse_changed")
    data = payload.get("data")
    if type(data) is not dict:
        raise RankingError("parse_changed")
    key = "lists" if route == _SEARCH and "lists" in data else ("list" if route != _INFO else "info")
    rows = data.get(key)
    if type(rows) is not list or any(type(row) is not dict for row in rows):
        raise RankingError("parse_changed")
    if len(rows) > (100 if route == _INFO else page_size):
        raise RankingError("resource_limit")
    if route == _INFO and "title2" in data and type(data["title2"]) is not str:
        raise RankingError("parse_changed")
    if "total" in data:
        total = data["total"]
        if (type(total) not in (str, int) or type(total) is bool
                or not re.fullmatch(r"[0-9]{1,10}", str(total))):
            raise RankingError("parse_changed")
    return payload


def _wire_request(path, headers):
    """The socket boundary independently rejects other routes and headers."""
    try:
        if (type(path) is not str or len(path) > 8192 or type(headers) is not dict
                or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in path)):
            raise ValueError
        parts = urlsplit(path)
        if parts.scheme or parts.netloc or parts.fragment or parts.path not in {_SEARCH, _INFO, _FILTER}:
            raise ValueError
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
        params = dict(pairs)
        if len(params) != len(pairs):
            raise ValueError
        profiles = (_PROFILES.values() if parts.path == _FILTER
                    else (_PROFILES["standard"],))
        profile = next((item for item in profiles
                        if params.get("appid") == str(item[0])
                        and params.get("clientver") == str(item[1])), None)
        if profile is None:
            raise ValueError
        common = {"dfid", "mid", "uuid", "appid", "clientver", "clienttime", "signature", "token", "userid"}
        authenticated = "token" in params or "userid" in params
        if authenticated:
            if parts.path != _FILTER:
                raise ValueError
            _auth_fields({key: params.get(key) for key in ("token", "userid", "mid", "dfid")})
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", params.get("dfid", ""))
                or params.get("uuid") != "-"
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", params.get("mid", ""))
                or not re.fullmatch(r"[1-9][0-9]{8,10}", params.get("clienttime", ""))):
            raise ValueError
        business = {k: v for k, v in params.items() if k not in common}
        if parts.path == _SEARCH:
            fixed = {"platform": "AndroidFilter", "iscorrection": "1",
                     "privilegefilter": "0", "area_code": "1", "dopicfull": "1"}
            if any(business.pop(k, None) != v for k, v in fixed.items()):
                raise ValueError
        for name in ("page", "pagesize"):
            if name in business:
                if not re.fullmatch(r"[0-9]{1,3}", business[name]):
                    raise ValueError
                business[name] = int(business[name])
        _route_params(parts.path, business)
        signature = params.pop("signature")
        plain = "".join(f"{k}={v}" for k, v in sorted(params.items()))
        salt = profile[2]
        expected = hashlib.md5(f"{salt}{plain}{salt}".encode("utf-8")).hexdigest()
        if signature != expected:
            raise ValueError
        allowed = {"User-Agent": _UA, "Accept": "application/json",
                   "Accept-Encoding": "identity", "Connection": "close",
                   "dfid": params["dfid"], "mid": params["mid"], "clienttime": params["clienttime"]}
        if parts.path == _SEARCH:
            allowed["x-router"] = "complexsearch.kugou.com"
        elif parts.path == _FILTER:
            allowed.update(_DETAIL_HEADERS)
        if headers != allowed:
            raise ValueError
    except (ValueError, TypeError, KeyError, RankingError):
        raise RankingError("invalid_input") from None


class RankingAdapter:
    """One-page native responses; each call has its own cancellable deadline."""

    def __init__(self, *, auth=None, identity_check=None, profile="standard"):
        if type(profile) is not str or profile not in _PROFILES:
            raise RankingError("invalid_input")
        if identity_check is not None and not callable(identity_check):
            raise RankingError("invalid_input")
        self._auth = _auth_fields(auth)
        self._identity_check = identity_check
        self._profile = profile

    def search(self, keyword: str, page: int = 1, page_size: int = 20, *, cancel=None) -> dict:
        return self._request(_SEARCH, {"keyword": keyword, "page": page, "pagesize": page_size}, cancel)

    def ranking_info(self, album_audio_id: str, *, cancel=None) -> dict:
        return self._request(_INFO, {"album_audio_id": album_audio_id}, cancel)

    def ranking_filter(self, album_audio_id: str, page: int = 1, page_size: int = 30, *, cancel=None) -> dict:
        return self._request(_FILTER, {"album_audio_id": album_audio_id, "page": page,
                                      "pagesize": page_size}, cancel)

    def _request(self, route, params, cancel=None):
        budget = _Budget(cancel, self._identity_check)
        budget.check()
        business = _route_params(route, params)
        # Guest identity is generated in memory for this call, unrelated to any
        # real browser/device/account and never saved or sent to other hosts.
        mid = uuid.uuid4().hex
        dfid = "-"
        if self._auth is not None and route == _FILTER:
            mid = self._auth.get("mid", mid)
            dfid = self._auth.get("dfid", dfid)
        now = int(time.time())
        appid, version, salt = _PROFILES[self._profile if route == _FILTER else "standard"]
        signed = {"dfid": dfid, "mid": mid, "uuid": "-", "appid": appid,
                  "clientver": version, "clienttime": now, **business}
        if self._auth is not None and route == _FILTER:
            signed.update({key: self._auth[key] for key in ("token", "userid")})
        parameter_string = "".join(f"{key}={value}" for key, value in sorted(signed.items()))
        signed["signature"] = hashlib.md5(
            f"{salt}{parameter_string}{salt}".encode("utf-8")).hexdigest()
        path = route + "?" + urlencode(signed)
        if len(path) > 8192:
            raise RankingError("resource_limit")
        headers = {"User-Agent": _UA, "Accept": "application/json", "Accept-Encoding": "identity",
                   "Connection": "close", "dfid": dfid, "mid": mid, "clienttime": str(now)}
        if route == _SEARCH:
            headers["x-router"] = "complexsearch.kugou.com"
        elif route == _FILTER:
            headers.update(_DETAIL_HEADERS)
        body = self._exchange(path, headers, budget)
        budget.check()
        try:
            payload = decode_json(body, budget.check)
        except MetadataHTTPError:
            raise RankingError("parse_changed") from None
        return _business_response(payload, route, business.get("pagesize", 100))

    @staticmethod
    def _exchange(path, headers, budget):
        connection = raw = None
        try:
            budget.check()
            _wire_request(path, headers)
            addresses = wire._addresses(_HOST, budget.stopped, budget.deadline)
            # Construct explicitly: create_default_context may honor SSLKEYLOGFILE.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = wire._PinnedHTTPSConnection(
                _HOST, addresses, min(8, max(.01, budget.deadline - time.monotonic())),
                context, budget.stopped, budget.deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, budget.stopped, budget.deadline)
            budget.check()
            connection.putrequest("GET", path, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            raw = connection.getresponse()
            budget.check()
            pairs = raw.getheaders()
            if (len(pairs) > 64 or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384
                    or any(sum(k.lower() == field for k, _ in pairs) > 1
                           for field in ("content-type", "content-encoding"))):
                raise RankingError("parse_changed")
            response = wire.DownloadResponse(connection, raw, budget.stopped, budget.deadline)
            status = response.status_code
            if status == 429:
                raise RankingError("rate_limited")
            if status == 401:
                raise RankingError("auth_required")
            if 300 <= status < 500:
                raise RankingError("blocked")
            if status != 200:
                raise RankingError("network_error")
            kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            # The native gateway labels its JSON search response as text/plain.
            # Keep strict bounded JSON/business validation after reading it.
            if kind not in {"application/json", "text/json", "text/plain"}:
                raise RankingError("parse_changed")
            if response.content_length is not None and response.content_length > MAX_BODY_BYTES:
                raise RankingError("resource_limit")
            body = bytearray()
            for chunk in response.iter_content(16384):
                budget.check()
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise RankingError("resource_limit")
                body.extend(chunk)
            budget.check()
            return bytes(body)
        except RankingError:
            raise
        except wire.DownloadHTTPError as exc:
            budget.check()
            raise RankingError("network_error" if exc.retryable else "blocked") from None
        except Exception:
            budget.check()
            raise RankingError("network_error") from None
        finally:
            wire._close_transport(connection, raw)

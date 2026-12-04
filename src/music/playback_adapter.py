"""Native playback URLs and bounded in-memory audio, independent of old clients.

Capability matrix (single song only; no search/history/account persistence):
QQ / Kugou / 5sing: fixed native HTTPS URL APIs, guest rights only.
Kuwo: only explicit audio URLs in native detail metadata.
Netease: native resolver using the L3-provided enabled main-account snapshot.
Kugou Lite / Novelfm: existing HTTPS media metadata only; unavailable metadata
fails explicitly. No automatic VIP claims, account changes, HTTP or browser fallback.

The shared netdisk module supplies socket/DNS/TLS primitives only. Its public
download policy is not extended or called. API responses are at most 2 MiB; a
media request is at most 64 MiB / 120 seconds and never touches the filesystem.
Live platform availability is not asserted by isolated fixture tests.
"""
from __future__ import annotations

import json
import re
import secrets
import ssl
import threading
import time
from urllib.parse import unquote, urlencode, urljoin, urlsplit, urlunsplit

from toolbox.quark import download_http as wire
from .complete_transport import MetadataHTTPError, decode_json

MAX_AUDIO_BYTES = 64 * 1024**2
MAX_JSON_BYTES = 2 * 1024**2
MAX_SECONDS = 120
_API_SECONDS = 25
_UA = "Mozilla/5.0 FengMingToolbox/1.0"
_PLATFORMS = {"qq", "kugou", "kuwo", "5sing", "netease", "kugou_lite", "novelfm"}
_EXTENSIONS = {"mp3", "m4a", "mp4", "aac", "flac", "ogg", "wav", "wma", "ape"}
_MIME = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "mp4": "audio/mp4",
         "aac": "audio/aac", "flac": "audio/flac", "ogg": "audio/ogg",
         "wav": "audio/wav", "wma": "audio/x-ms-wma", "ape": "audio/ape"}
_REFERERS = {"qq": "https://y.qq.com/", "kugou": "https://m.kugou.com/",
             "5sing": "https://5sing.kugou.com/", "kuwo": "https://m.kuwo.cn/",
             "netease": "https://music.163.com/", "kugou_lite": "https://m.kugou.com/",
             "novelfm": "https://m.novelfm.com/"}
_MESSAGES = {
    "invalid_input": "播放参数无效，请重新选择歌曲",
    "auth_required": "平台需要登录或当前歌曲没有公开播放权限",
    "rate_limited": "播放请求过于频繁，请稍后再试",
    "not_found": "歌曲音频不存在或已失效",
    "parse_changed": "平台播放接口结构可能已变化",
    "network_error": "播放网络异常，请稍后重试",
    "blocked": "平台暂时拒绝播放，或音频地址不在受控范围",
    "cancelled": "播放准备已取消",
    "resource_limit": "播放准备已达到大小或时间上限",
    "unsupported": "当前歌曲暂无可用的公开音频地址",
}


class PlaybackError(Exception):
    def __init__(self, code="network_error"):
        self.code = code if code in _MESSAGES else "network_error"
        super().__init__(_MESSAGES[self.code])


def _netease_cookie(value):
    """Keep only native authorization fields, never caller header syntax."""
    if (type(value) is not str or len(value) > 16384
            or any(ord(char) < 32 or ord(char) > 126 for char in value)):
        raise PlaybackError('invalid_input')
    fields = value.split(';')
    if len(fields) > 65:
        raise PlaybackError('invalid_input')
    allowed = {'MUSIC_U', 'MUSIC_A', '__csrf', 'NMTID'}
    selected = {}
    for field in fields:
        if not field.strip():
            continue
        name, sep, item = field.strip().partition('=')
        if (not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", name)
                or len(item) > 8192
                or any(not (0x21 <= ord(c) <= 0x7e) or ord(c) in (34, 44, 59, 92) for c in item)):
            raise PlaybackError('invalid_input')
        if name in allowed:
            if name in selected:
                raise PlaybackError('invalid_input')
            selected[name] = item
    return '; '.join(f'{name}={item}' for name, item in selected.items())


class _Budget:
    def __init__(self, cancel, seconds=MAX_SECONDS):
        if cancel is not None and not callable(cancel) and not isinstance(cancel, threading.Event):
            raise PlaybackError("invalid_input")
        self.cancel, self.cancelled = cancel, False
        self.deadline = time.monotonic() + seconds

    def check(self):
        if not self.cancelled and self.cancel is not None:
            try:
                self.cancelled = bool(self.cancel() if callable(self.cancel) else self.cancel.is_set())
            except Exception:
                self.cancelled = True
        if self.cancelled:
            raise PlaybackError("cancelled")
        if time.monotonic() >= self.deadline:
            raise PlaybackError("resource_limit")

    def stopped(self):
        try:
            self.check()
            return False
        except PlaybackError:
            return True


def _identifier(value, pattern):
    if type(value) is not str or not re.fullmatch(pattern, value):
        raise PlaybackError("invalid_input")
    return value


def _media_target(url, platform):
    """Execution-boundary URL validation; API/login/image targets are excluded."""
    if type(platform) is not str or platform not in _PLATFORMS:
        raise PlaybackError("invalid_input")
    try:
        if type(url) is not str or len(url) > 8192:
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname or ""
        wire._target(url, wire._Policy(host, frozenset(), ""))
        path = unquote(parts.path)
        if (parts.fragment or not parts.path or parts.path == "/" or "\\" in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(p in {".", ".."} for p in path.split("/"))):
            raise ValueError
        ext = path.rsplit(".", 1)[-1].lower()
        if ext not in _EXTENSIONS and platform != "novelfm":
            raise ValueError
        if platform == "qq":
            valid = bool(re.fullmatch(r"(?:[a-z0-9-]+\.)?stream\.qqmusic\.qq\.com", host))
        elif platform in {"kugou", "kugou_lite", "5sing"}:
            valid = bool(re.fullmatch(r"(?:webfs|fs[a-z0-9-]*)\.(?:[a-z0-9-]+\.)?kugou\.com", host)
                         or re.fullmatch(r"(?:[a-z0-9-]+\.)?kugou\.net", host))
        elif platform == "kuwo":
            # Native metadata's audio CDN family, never www/m/i/API hosts.
            valid = bool(re.fullmatch(r"[a-z0-9-]*cdn[a-z0-9-]*\.kuwo\.(?:cn|com)", host)
                         or re.fullmatch(r"[a-z0-9-]+\.(?:sycdn|kwcdn)\.kuwo\.cn", host))
        elif platform == "netease":
            valid = host == "music.126.net" or host.endswith(".music.126.net")
        else:
            valid = host == "novelfmvod.com" or host.endswith(".novelfmvod.com")
        if not valid:
            raise ValueError
        return host, parts.path + ("?" + parts.query if parts.query else "")
    except (ValueError, TypeError, wire.DownloadHTTPError):
        raise PlaybackError("blocked") from None


def _api_target(method, url, params, body):
    """Only native URL lookup APIs, strict field sets, and no caller headers."""
    try:
        if type(method) is not str or type(url) is not str:
            raise ValueError
        parts = urlsplit(url)
        host, route = parts.hostname or "", parts.path
        wire._target(url, wire._Policy(host, frozenset(), ""))
        if parts.query or parts.fragment:
            raise ValueError
        params, body = ({} if params is None else params), ({} if body is None else body)
        if type(params) is not dict or type(body) is not dict:
            raise ValueError
        encoded, content_type, valid = b"", "", False
        if method == "GET" and not body:
            if (host, route) == ("c.y.qq.com", "/v8/fcg-bin/fcg_play_single_song.fcg"):
                valid = (set(params) == {"songmid", "format"} and params.get("format") == "json"
                         and bool(re.fullmatch(r"[A-Za-z0-9]{1,64}", str(params.get("songmid", "")))))
            elif (host, route) == ("m.kugou.com", "/app/i/getSongInfo.php"):
                valid = (set(params) == {"cmd", "hash"} and params.get("cmd") == "playInfo"
                         and bool(re.fullmatch(r"[a-fA-F0-9]{32}", str(params.get("hash", "")))))
            elif (host, route) == ("m.kuwo.cn", "/newh5/singles/songinfoandlrc"):
                valid = (set(params) == {"musicId", "httpsStatus"} and type(params.get("httpsStatus")) is int
                         and params["httpsStatus"] == 1
                         and bool(re.fullmatch(r"[1-9][0-9]{0,19}", str(params.get("musicId", "")))))
            elif (host, route) == ("mobileapi.5sing.kugou.com", "/song/getSongUrl"):
                valid = (set(params) == {"songtype", "songid", "version"}
                         and params.get("songtype") in {"yc", "fc", "bz"}
                         and params.get("version") == "6.6.72"
                         and bool(re.fullmatch(r"[1-9][0-9]{0,19}", str(params.get("songid", "")))))
        elif method == "POST" and not params:
            if (host, route) == ("u.y.qq.com", "/cgi-bin/musicu.fcg"):
                comm, req = body.get("comm"), body.get("req_0")
                valid = (set(body) == {"comm", "req_0"}
                         and comm == {"uin": "0", "format": "json", "ct": 24, "cv": 0}
                         and type(req) is dict and set(req) == {"module", "method", "param"}
                         and req["module"] == "vkey.GetVkeyServer" and req["method"] == "CgiGetVkey")
                p = req.get("param", {}) if type(req) is dict else {}
                valid = (valid and type(p) is dict
                         and set(p) == {"filename", "guid", "songmid", "songtype", "uin", "loginflag", "platform"}
                         and p.get("uin") == "0" and type(p.get("loginflag")) is int
                         and p["loginflag"] == 1 and p.get("platform") == "20"
                         and type(p.get("guid")) is str and re.fullmatch(r"[0-9]{10}", p["guid"])
                         and type(p.get("filename")) is list and len(p["filename"]) == 1
                         and type(p.get("songmid")) is list and len(p["songmid"]) == 1
                         and p.get("songtype") == [0]
                         and type(p["filename"][0]) is str
                         and re.fullmatch(r"M500[A-Za-z0-9]{1,64}\.mp3", p["filename"][0])
                         and type(p["songmid"][0]) is str
                         and re.fullmatch(r"[A-Za-z0-9]{1,64}", p["songmid"][0]))
                if not valid:
                    raise ValueError
                encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")
                content_type = "application/json"
            elif (host, route) == ("interface3.music.163.com", "/eapi/song/enhance/player/url/v1"):
                encrypted = body.get("params")
                valid = (set(body) == {"params"} and type(encrypted) is str
                         and bool(re.fullmatch(r"[a-fA-F0-9]{32,32768}", encrypted))
                         and len(encrypted) % 32 == 0)
                if not valid:
                    raise ValueError
                encoded = urlencode(body).encode("ascii")
                content_type = "application/x-www-form-urlencoded"
        if not valid or len(encoded) > 32780:
            raise ValueError
        path = route + ("?" + urlencode(params) if params else "")
        if len(path) > 2048:
            raise ValueError
        platform = {"c.y.qq.com": "qq", "u.y.qq.com": "qq", "m.kugou.com": "kugou",
                    "m.kuwo.cn": "kuwo", "mobileapi.5sing.kugou.com": "5sing",
                    "interface3.music.163.com": "netease"}[host]
        return host, path, encoded, content_type, platform
    except (ValueError, TypeError, KeyError, wire.DownloadHTTPError):
        raise PlaybackError("invalid_input") from None


def _descriptor(url, platform, *, preview=False, duration=0):
    # Several native APIs advertise legacy HTTP CDN links. Upgrade the URL
    # before policy checks; only a verified HTTPS request can ever be sent.
    # A server without valid TLS fails, with no HTTP retry or redirect fallback.
    if type(url) is str:
        try:
            parts = urlsplit(url)
            if ((parts.scheme == "http" or (not parts.scheme and url.startswith("//")))
                    and parts.port in {None, 80} and not parts.username and not parts.password):
                url = urlunsplit(("https", parts.hostname or "", parts.path, parts.query, parts.fragment))
        except ValueError:
            raise PlaybackError("blocked") from None
    _media_target(url, platform)
    ext = urlsplit(url).path.rsplit(".", 1)[-1].lower()
    return {"url": url, "mime": _MIME.get(ext, "audio/mp4" if platform == "novelfm" else ""),
            "is_preview": bool(preview),
            "duration": duration if type(duration) is int and 0 <= duration <= 24 * 3600 * 1000 else 0}


class PlaybackAdapter:
    """Read-only injected identity; no storage, redirect or retry side effects."""

    def __init__(self, *, netease_cookie='', identity_check=None):
        self._netease_cookie = _netease_cookie(netease_cookie)
        if identity_check is not None and not callable(identity_check):
            raise PlaybackError('invalid_input')
        self._identity_check = identity_check

    def _check_identity(self):
        if self._identity_check is not None:
            try:
                self._identity_check()
            except Exception:
                raise PlaybackError('auth_required') from None

    def check_identity(self):
        self._check_identity()

    def request_json(self, method, url, *, params=None, body=None, cancel=None, netease_cookie=''):
        budget = _Budget(cancel, _API_SECONDS)
        data = self._request_json(method, url, params, body, budget, netease_cookie=netease_cookie)
        budget.check()
        return data

    def _request_json(self, method, url, params, body, budget, *, netease_cookie=''):
        _api_target(method, url, params, body)
        data = self._exchange(method, url, params=params, body=body, budget=budget,
                              netease_cookie=netease_cookie,
                              identity_check=self._check_identity if url ==
                              'https://interface3.music.163.com/eapi/song/enhance/player/url/v1' else None)
        try:
            payload = decode_json(data, budget.check)
        except MetadataHTTPError:
            raise PlaybackError("parse_changed") from None
        if type(payload) is not dict:
            raise PlaybackError("parse_changed")
        return payload

    def resolve(self, song: dict, *, cancel=None) -> dict:
        budget = _Budget(cancel, _API_SECONDS)
        budget.check()
        if (type(song) is not dict or type(song.get("platform")) is not str
                or song["platform"] not in _PLATFORMS):
            raise PlaybackError("invalid_input")
        platform = song["platform"]
        sid = song.get("song_id")
        extra = song.get("extra", {})
        if type(extra) is not dict or len(extra) > 256:
            raise PlaybackError("invalid_input")
        if platform == "netease":
            from .netease_playback_adapter import resolve_netease
            self._check_identity()
            result = resolve_netease(song, cancel=cancel, adapter=self, cookie=self._netease_cookie)
            self._check_identity()
            return result
        # An existing platform-provided media URL remains subject to the same
        # strict CDN validation as newly resolved URLs and download execution.
        direct = [song.get("play_url")]
        if platform == "novelfm":
            direct += [extra.get("novelfm_main_url"), extra.get("novelfm_back_url")]
        files = song.get("files", [])
        if type(files) is not list or len(files) > 32:
            raise PlaybackError("invalid_input")
        direct += [f.get("url") for f in files if type(f) is dict]
        for value in direct:
            if not value:
                continue
            try:
                return _descriptor(value, platform, preview=bool(song.get("preview_end")))
            except PlaybackError:
                continue
        if platform == "kugou_lite":
            raise PlaybackError("auth_required")
        if platform == "novelfm":
            raise PlaybackError("unsupported")
        if platform == "qq":
            return self._qq(sid, extra, budget)
        if platform == "kuwo":
            return self._kuwo(sid, budget)
        if platform == "5sing" and type(sid) is str and "/" in sid:
            return self._fivesing(sid, budget)
        return self._kugou(sid, platform, budget)

    def _qq(self, sid, extra, budget):
        sid = _identifier(sid, r"[A-Za-z0-9]{1,64}")
        nested = extra.get("file") if type(extra.get("file")) is dict else {}
        mid = extra.get("media_mid") or extra.get("strMediaMid") or nested.get("media_mid")
        if not mid:
            detail = self._request_json("GET", "https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg",
                                        {"songmid": sid, "format": "json"}, None, budget)
            info = detail.get("data")
            if type(info) is list:
                info = info[0] if info else {}
            if type(info) is not dict:
                raise PlaybackError("parse_changed")
            media = info.get("file") if type(info.get("file")) is dict else {}
            mid = media.get("media_mid") or info.get("strMediaMid")
        mid = _identifier(mid, r"[A-Za-z0-9]{1,64}")
        filename = f"M500{mid}.mp3"
        body = {"comm": {"uin": "0", "format": "json", "ct": 24, "cv": 0},
                "req_0": {"module": "vkey.GetVkeyServer", "method": "CgiGetVkey",
                          "param": {"filename": [filename],
                                    "guid": str(secrets.randbelow(9_000_000_000) + 1_000_000_000),
                                    "songmid": [sid], "songtype": [0], "uin": "0",
                                    "loginflag": 1, "platform": "20"}}}
        payload = self._request_json("POST", "https://u.y.qq.com/cgi-bin/musicu.fcg", None, body, budget)
        req = payload.get("req_0")
        if type(req) is not dict or type(req.get("data")) is not dict:
            raise PlaybackError("parse_changed")
        if payload.get("code", 0) not in (0, "0") or req.get("code", 0) not in (0, "0"):
            raise PlaybackError("auth_required")
        data = req["data"]
        entries, servers = data.get("midurlinfo"), data.get("sip", ["https://dl.stream.qqmusic.qq.com/"])
        if type(entries) is not list or len(entries) > 10 or type(servers) is not list or len(servers) > 20:
            raise PlaybackError("parse_changed")
        for entry in entries:
            if (type(entry) is not dict or entry.get("filename") != filename
                    or entry.get("result", 0) not in (0, "0") or entry.get("subcode", 0) not in (0, "0")):
                continue
            path = entry.get("purl")
            if type(path) is not str or not path:
                continue
            for server in servers:
                if type(server) is not str:
                    continue
                try:
                    return _descriptor(urljoin(server, path), "qq")
                except (ValueError, PlaybackError):
                    continue
        raise PlaybackError("auth_required")

    def _kugou(self, sid, platform, budget):
        sid = _identifier(sid, r"[a-fA-F0-9]{32}")
        data = self._request_json("GET", "https://m.kugou.com/app/i/getSongInfo.php",
                                  {"cmd": "playInfo", "hash": sid}, None, budget)
        raw = data.get("url") or data.get("backupUrl")
        urls = raw if type(raw) is list else [raw]
        if len(urls) > 20:
            raise PlaybackError("parse_changed")
        for url in urls:
            if not url:
                continue
            try:
                return _descriptor(url, platform, preview=data.get("is_free_part") in (1, "1", True)
                                   or data.get("isFreePart") in (1, "1", True))
            except PlaybackError:
                continue
        if raw is None and not any(k in data for k in ("error", "err_code", "status")):
            raise PlaybackError("parse_changed")
        raise PlaybackError("auth_required")

    def _kuwo(self, sid, budget):
        sid = _identifier(sid, r"(?:MUSIC_)?[1-9][0-9]{0,19}").removeprefix("MUSIC_")
        data = self._request_json("GET", "https://m.kuwo.cn/newh5/singles/songinfoandlrc",
                                  {"musicId": sid, "httpsStatus": 1}, None, budget).get("data")
        if type(data) is not dict:
            raise PlaybackError("parse_changed")
        info = data.get("songinfo", data)
        if type(info) is not dict:
            raise PlaybackError("parse_changed")
        formats = info.get("formats")
        if type(formats) is dict:
            for key in ("128kbps", "192kbps", "320kbps", "flac", "ape"):
                if formats.get(key):
                    try:
                        return _descriptor(formats[key], "kuwo")
                    except PlaybackError:
                        continue
        elif formats is not None and type(formats) is not str:
            raise PlaybackError("parse_changed")
        raise PlaybackError("auth_required")

    def _fivesing(self, sid, budget):
        sid = _identifier(sid, r"(?:yc|fc|bz)/[1-9][0-9]{0,19}")
        mode, number = sid.split("/")
        data = self._request_json("GET", "https://mobileapi.5sing.kugou.com/song/getSongUrl",
                                  {"songtype": mode, "songid": number, "version": "6.6.72"},
                                  None, budget).get("data")
        if type(data) is not dict:
            raise PlaybackError("parse_changed")
        for key in ("lqurl", "hqurl", "squrl"):
            if data.get(key):
                try:
                    return _descriptor(data[key], "5sing")
                except PlaybackError:
                    continue
        raise PlaybackError("auth_required")

    def fetch_audio(self, url, platform, *, cancel=None, progress=None) -> bytes:
        budget = _Budget(cancel)
        if progress is not None and not callable(progress):
            raise PlaybackError("invalid_input")
        _media_target(url, platform)
        if platform == 'netease':
            self._check_identity()
        result = self._exchange("GET", url, platform=platform, budget=budget, progress=progress,
                                identity_check=self._check_identity if platform == 'netease' else None)
        if platform == 'netease':
            self._check_identity()
        return result

    @staticmethod
    def _exchange(method, url, *, params=None, body=None, platform=None, budget, progress=None,
                  netease_cookie='', identity_check=None):
        connection = raw = None
        try:
            budget.check()
            media = platform is not None
            if media:
                if method != "GET" or params or body:
                    raise PlaybackError("invalid_input")
                host, path = _media_target(url, platform)
                encoded, content_type = b"", ""
            else:
                host, path, encoded, content_type, platform = _api_target(method, url, params, body)
            if netease_cookie and (media or method != 'POST' or url !=
                    'https://interface3.music.163.com/eapi/song/enhance/player/url/v1'):
                raise PlaybackError('invalid_input')
            native_cookie = _netease_cookie(netease_cookie)
            addresses = wire._addresses(host, budget.stopped, budget.deadline)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            connection = wire._PinnedHTTPSConnection(
                host, addresses, min(8, max(.01, budget.deadline - time.monotonic())),
                context, budget.stopped, budget.deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, budget.stopped, budget.deadline)
            if identity_check is not None:
                identity_check()
            budget.check()
            connection.putrequest(method, path, skip_accept_encoding=True)
            headers = {"User-Agent": _UA, "Accept": "*/*" if media else "application/json",
                       "Accept-Encoding": "identity", "Connection": "close",
                       "Referer": _REFERERS[platform]}
            if content_type:
                headers.update({"Content-Type": content_type, "Content-Length": str(len(encoded))})
            if not media and platform == 'netease':
                headers['Cookie'] = 'os=pc; appver=; osver=; deviceId=pyncm!' + (
                    '; ' + native_cookie if native_cookie else '')
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders(encoded if encoded else None)
            raw = connection.getresponse()
            budget.check()
            if identity_check is not None:
                identity_check()
            pairs = raw.getheaders()
            if (len(pairs) > 64 or sum(len(k) + len(v) + 4 for k, v in pairs) > 16384
                    or any(sum(k.lower() == field for k, _ in pairs) > 1
                           for field in ("content-type", "content-encoding"))):
                raise PlaybackError("parse_changed")
            response = wire.DownloadResponse(connection, raw, budget.stopped, budget.deadline)
            status = response.status_code
            if status == 429:
                raise PlaybackError("rate_limited")
            if status in {401, 403}:
                raise PlaybackError("auth_required")
            if status in {404, 410}:
                raise PlaybackError("not_found")
            if 300 <= status < 500:
                raise PlaybackError("blocked")
            if status != 200:
                raise PlaybackError("network_error")
            kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media:
                valid_type = (kind.startswith("audio/") or kind in {"application/octet-stream",
                              "binary/octet-stream", "application/mp4", "video/mp4", "application/ogg"})
            else:
                valid_type = kind in {"application/json", "text/json", "text/plain"}
            if not valid_type:
                raise PlaybackError("parse_changed")
            maximum = MAX_AUDIO_BYTES if media else MAX_JSON_BYTES
            if response.content_length is not None and response.content_length > maximum:
                raise PlaybackError("resource_limit")
            received = bytearray()
            for chunk in response.iter_content(65536):
                budget.check()
                if len(received) + len(chunk) > maximum:
                    raise PlaybackError("resource_limit")
                received.extend(chunk)
                if progress is not None:
                    try:
                        progress(len(received), response.content_length)
                    except Exception:
                        raise PlaybackError("cancelled") from None
            budget.check()
            if not received:
                raise PlaybackError("not_found" if media else "parse_changed")
            return bytes(received)
        except PlaybackError:
            raise
        except wire.DownloadHTTPError as exc:
            budget.check()
            raise PlaybackError("network_error" if exc.retryable else "blocked") from None
        except Exception:
            budget.check()
            raise PlaybackError("network_error") from None
        finally:
            wire._close_transport(connection, raw)

"""5sing 歌单写入（网页 songlist 接口，JSONP）。

协议来源：`/my/writing/songlist`（歌单管理）页面的 `songlist_v3.js`：

- 创建/修改：`GET {service}/songlist/songlistadd?jsoncallback=&title=&pic=&content=&label=&id=`
- 加歌：`GET {service}/songlist/addsongtolist?jsoncallback=&ZjID=&IDType=,yc$123,fc$456`
- 封面：`POST {service}/upload/pic?type=album` 表单上传，返回 `data.file`

平台约束：歌单必须有封面、至少一个标签；歌曲标识是「类型$歌曲ID」
（类型取 yc/fc/bz）。新计划在预览阶段固定原生 ID；执行和恢复不重新模糊选择。
只读恢复核对支持官方 HTTPS 身份与完整歌单 HTML；旧 HTTP 写协议仍只保留
既有兼容路径，未核实 HTTPS 写契约前 recovery_supported=False。
所有请求都只读 `auth` 提供的当前登录态，不回写凭据。
"""

from __future__ import annotations

import json
import re
import time
from contextlib import closing
from difflib import SequenceMatcher
from html import unescape
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlsplit

import httpx

from ..models import SongInfo
from .base import (
    AddSongsResult,
    AuthRequiredError,
    BasePlaylistWriter,
    ParseChangedError,
    PlatformRejectedError,
    RateLimitedError,
    UnsupportedPlatformError,
)

SERVICE = "http://service.5sing.kugou.com"
MAIN = "https://5sing.kugou.com"
SEARCH_PAGE = "https://5ssearch.kugou.com/home/index"
MANAGE_PAGE = f"{MAIN}/my/writing/songlist"
RECOVERY_SERVICE = "https://5sservice.kugou.com"
FIVESING_RECOVERY_SUPPORTED = False
FIVESING_RECOVERY_BLOCK_REASON = "5sing 恢复写入的 HTTPS 协议尚未核实，当前仅支持只读核对"
_NATIVE_KEY_RE = re.compile(r"(?:yc|fc|bz)\$[1-9][0-9]{0,19}\Z")
_PLAYLIST_ID_RE = re.compile(r"[0-9a-f]{24}\Z")
_MAX_SNAPSHOT_SONGS = 10000
_MAX_HTML_BYTES = 4 * 1024 * 1024

# 歌单标签只能取平台给定的词表；「流行」是最通用的一个
DEFAULT_LABEL = "流行"
DEFAULT_CONTENT = "由封茗囧菌数据汇总库创建"

_JSONP_RE = re.compile(r"^\s*[\w$.]+\((.*)\)\s*;?\s*$", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_ALBUM_ID_RE = re.compile(r'albumid\s*=\s*"([0-9a-fA-F]{16,32})"')
_ALBUM_TITLE_RE = re.compile(r'class="s_title[^"]*"[^>]*>\s*<a[^>]*>(.*?)</a>', re.S)
_DATA_LIST_RE = re.compile(r"var\s+dataList\s*=\s*'(.*?)'\s*;", re.S)


def _json_object(text: str) -> dict:
    """平台返回体有两种壳：JSONP `cb({...})` 与 HTML 里嵌 `{...}`，都取出对象。"""
    raw = (text or "").strip()
    match = _JSONP_RE.match(raw)
    if match:
        raw = match.group(1).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no json object")
    body = json.loads(raw[start:end + 1])
    if not isinstance(body, dict):
        raise ValueError("not an object")
    return body


def _plain(text: str) -> str:
    """去掉搜索结果的 <em> 高亮与多余空白，统一成可比较文本。"""
    value = _TAG_RE.sub("", text or "")
    return " ".join(value.split()).lower()


def _similar(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def _title_matches(shown: str, wanted: str) -> bool:
    """歌单页会把「测试」这类词打码成 **，比较时按通配符处理。"""
    if _plain(shown) == _plain(wanted):
        return True
    pattern = "".join("." if ch == "*" else re.escape(ch) for ch in _plain(shown))
    return bool(pattern) and re.fullmatch(pattern, _plain(wanted)) is not None


def _account_id(value) -> str:
    if type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,19}", str(value)):
        return str(value)
    raise ValueError("invalid account id")


def _native_reference(value: str) -> str:
    if not isinstance(value, str) or len(value) > 512:
        return ""
    if _NATIVE_KEY_RE.fullmatch(value):
        return value
    match = re.fullmatch(r"(yc|fc|bz)/([1-9][0-9]{0,19})", value)
    if match:
        return f"{match[1]}${match[2]}"
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or url.hostname != "5sing.kugou.com"
                or url.netloc != "5sing.kugou.com" or url.query or url.fragment):
            return ""
    except ValueError:
        return ""
    match = re.fullmatch(r"/(?:m/detail/)?(yc|fc|bz)/([1-9][0-9]{0,19})\.html", url.path)
    return f"{match[1]}${match[2]}" if match else ""


def normalize_native_song(song: SongInfo) -> SongInfo:
    """Fix one explicit native reference without searching or mutating its input.

    Preview may resolve a shared-library candidate once. Execution and resume
    must consume this canonical ID and must never make a new fuzzy selection.
    """
    try:
        if not isinstance(song, SongInfo):
            raise ValueError("invalid song")
        references = [value for value in (song.song_id, song.url) if value]
        keys = [_native_reference(value) for value in references]
        explicit = [key for key in keys if key]
        for value, key in zip(references, keys):
            if not key and (value.startswith(("yc$", "fc$", "bz$", "yc/", "fc/", "bz/"))
                            or "://" in value):
                raise ValueError("malformed native reference")
        extra = dict(song.extra or {})
        pinned = extra.get("fivesing_native_song_id")
        if (not explicit or any(key != explicit[0] for key in explicit)
                or pinned not in (None, "", explicit[0])):
            raise ValueError("missing or conflicting native reference")
        key = explicit[0]
        kind, ident = key.split("$", 1)
        extra["fivesing_native_song_id"] = key
        return song.model_copy(update={"song_id": key, "platform": "5sing",
                                       "platform_name": "5sing", "extra": extra,
                                       "url": f"{MAIN}/{kind}/{ident}.html"})
    except (ValueError, TypeError, AttributeError):
        raise ParseChangedError("5sing 原生歌曲引用无法确认，请重新预览选择",
                                platform="5sing", phase="resolve") from None


def _shared_search_hint(song: SongInfo) -> bool:
    """Accept scraper hashes only as public-search hints, never native IDs."""
    if (not isinstance(song, SongInfo) or song.platform not in ("", "5sing")
            or (song.extra or {}).get("fivesing_native_song_id") not in (None, "")
            or len(song.song_id) > 512 or len(song.url) > 512
            or len(song.song_name or song.title) > 300 or len(song.singer) > 300
            or song.song_id.startswith(("yc$", "fc$", "bz$", "yc/", "fc/", "bz/"))
            or "://" in song.song_id):
        return False
    if not song.url:
        return True
    match = re.fullmatch(r"https://5sing\.kugou\.com/m/detail/([0-9a-fA-F]{32})\.html", song.url)
    return bool(match and re.fullmatch(r"[0-9a-fA-F]{32}", song.song_id)
                and match[1].lower() == song.song_id.lower())


def _playlist_declarations(scripts: list[str]) -> tuple[list[str], list[str]]:
    """Read fixed top-level declarations, excluding comments and literals.

    This is deliberately not a JavaScript interpreter. Unsupported template or
    regular-expression syntax in an identity-bearing script fails closed.
    """
    owners, gids = [], []
    for script in scripts:
        if "OwnerUserID" not in script and "GdID" not in script:
            continue
        masked = list(script)
        index = 0
        while index < len(script):
            start, char = index, script[index]
            if char in ("'", '"'):
                index += 1
                while index < len(script):
                    if script[index] == "\\":
                        index += 2
                    elif script[index] == char:
                        index += 1
                        break
                    elif script[index] in "\r\n":
                        raise ValueError("unsupported script literal")
                    else:
                        index += 1
                else:
                    raise ValueError("unclosed script literal")
            elif script.startswith("//", index):
                end = script.find("\n", index + 2)
                index = len(script) if end < 0 else end
            elif script.startswith("/*", index):
                end = script.find("*/", index + 2)
                if end < 0:
                    raise ValueError("unclosed script comment")
                index = end + 2
            elif char in (chr(96), "/"):
                raise ValueError("unsupported identity script syntax")
            else:
                index += 1
                continue
            masked[start:index] = " " * (index - start)
        code = "".join(masked)
        declarations = {match.start(): match for match in re.finditer(r"\bvar\s+(OwnerUserID|GdID)\b", code)}
        stack = []
        for index, char in enumerate(code):
            match = declarations.get(index)
            if match:
                if stack or code[:index].rstrip()[-1:] not in ("", ";", "}"):
                    raise ValueError("conditional identity declaration")
                if match[1] == "OwnerUserID":
                    literal = re.match(r"var\s+OwnerUserID\s*=\s*([1-9][0-9]{0,19})\s*;", script[index:])
                    if literal is None:
                        raise ValueError("unknown owner declaration")
                    owners.append(literal[1])
                else:
                    literal = re.match(r"var\s+GdID\s*=\s*([\"'])([0-9a-fA-F]{24})\1\s*;", script[index:])
                    if literal is None:
                        raise ValueError("unknown playlist declaration")
                    gids.append(literal[2].lower())
            if char in "({[":
                stack.append(char)
            elif char in ")}]":
                if not stack or "({[".index(stack.pop()) != ")}]".index(char):
                    raise ValueError("unbalanced identity script")
        if stack:
            raise ValueError("unbalanced identity script")
    return owners, gids


def _raw_cookie(cookie: dict[str, str]) -> str:
    if not isinstance(cookie, dict) or not cookie or len(cookie) > 256:
        raise ValueError("missing session")
    pairs = []
    for key, value in cookie.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]{1,256}", key)
                or not isinstance(value, str) or not value.isascii()
                or any(ord(char) < 33 or ord(char) == 127 or char == ";" for char in value)):
            raise ValueError("invalid session")
        pairs.append(f"{key}={value}")
    raw = "; ".join(pairs)
    if len(raw) > 65536:
        raise ValueError("session too large")
    return raw


class _SnapshotHTML(HTMLParser):
    """Parse only the official detail title and dj_songitems list.

    A count, continuous sequence, one native key per row, and closed scoped
    markup are required. An unrelated sidebar or selector cannot supply rows.
    """
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
             "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.info = self.detail = self.list_depth = self.title = self.count = self.seq = None
        self.row = None
        self.rows = []
        self.scripts = []
        self.script = None
        self.titles = []
        self.counts = []
        self.info_count = self.detail_count = self.list_count = 0

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        depth = len(self.stack) + 1
        if depth > 256:
            raise ValueError("HTML nesting limit")
        scoped = self.info is not None or self.detail is not None
        if (scoped or set(classes) & {"dj_detail_info", "dj_detail_lists", "dj_songitems"}) and len(values) != len(attrs):
            raise ValueError("duplicate scoped attribute")
        if "dj_detail_info" in classes:
            if self.info is not None:
                raise ValueError("nested detail")
            self.info_count += 1
            self.info = depth
        if "dj_detail_lists" in classes:
            if self.detail is not None:
                raise ValueError("nested list detail")
            self.detail_count += 1
            self.detail = depth
        if self.info is not None and tag == "h2" and "dj_title" in classes:
            if self.title is not None:
                raise ValueError("nested title")
            self.title = depth
            self.titles.append([])
        if self.detail is not None:
            if (set(classes) & {"pager", "pagination", "load-more", "load_more", "loadmore", "next-page"}
                    or values.get("rel") == "next"
                    or values.get("data-has-more") in ("true", "1")):
                raise ValueError("unread continuation")
            if tag == "span" and "number" in classes:
                if self.count is not None:
                    raise ValueError("nested count")
                self.count = depth
                self.counts.append([])
            if tag == "ul" and "dj_songitems" in classes:
                if self.list_depth is not None:
                    raise ValueError("nested song list")
                self.list_count += 1
                self.list_depth = depth
        if self.list_depth is not None:
            if tag == "li":
                if self.row is not None:
                    raise ValueError("nested song row")
                self.row = {"depth": depth, "sequence": [], "keys": [], "links": []}
            if self.row is not None:
                if tag == "cite" and "seq_number" in classes:
                    if self.seq is not None or self.row["sequence"]:
                        raise ValueError("duplicate sequence")
                    self.seq = depth
                if tag == "a" and "songinfo" in values:
                    self.row["keys"].append(values["songinfo"])
                if tag == "a" and "songlist_hits" in classes and values.get("href", "").startswith(("http:", "https:")):
                    self.row["links"].append(values["href"])
        if (tag == "script" and not values.get("src")
                and values.get("type", "").strip().lower() in ("", "text/javascript", "application/javascript")):
            self.script = []
        if tag not in self._VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self._VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            if self.info is not None or self.detail is not None:
                raise ValueError("unclosed scoped markup")
            if tag in self.stack:
                del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag):]
            return
        depth = len(self.stack)
        self.stack.pop()
        if tag == "script" and self.script is not None:
            self.scripts.append("".join(self.script))
            self.script = None
        if self.seq == depth:
            self.seq = None
        if self.row is not None and self.row["depth"] == depth:
            if len(self.rows) >= _MAX_SNAPSHOT_SONGS:
                raise ValueError("too many rows")
            self.rows.append(self.row)
            self.row = None
        for name in ("info", "detail", "list_depth", "title", "count"):
            if getattr(self, name) == depth:
                setattr(self, name, None)

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        if self.title is not None:
            self.titles[-1].append(data)
        if self.count is not None:
            self.counts[-1].append(data)
        if self.seq is not None and self.row is not None:
            self.row["sequence"].append(data)

    def snapshot(self, expected_id: str, account_id: str) -> dict:
        if (self.info_count != 1 or self.detail_count != 1 or self.list_count != 1
                or self.info is not None or self.detail is not None or self.row is not None
                or len(self.titles) != 1 or len(self.counts) != 1):
            raise ValueError("missing complete scoped list")
        owners, gids = _playlist_declarations(self.scripts)
        if (len(owners) != 1 or _account_id(owners[0]) != account_id
                or len(gids) != 1 or gids[0] != expected_id):
            raise ValueError("playlist identity or owner mismatch")
        name = " ".join("".join(self.titles[0]).split())
        match = re.fullmatch(r"\s*[（(]\s*([0-9]{1,5})\s*[）)]\s*", "".join(self.counts[0]))
        if (not name or len(name) > 1000 or any(ord(char) < 32 for char in name)
                or match is None or int(match[1]) > _MAX_SNAPSHOT_SONGS
                or int(match[1]) != len(self.rows)):
            raise ValueError("invalid metadata or incomplete count")
        keys = []
        for index, row in enumerate(self.rows, 1):
            if "".join(row["sequence"]).strip() != f"{index}.":
                raise ValueError("incomplete sequence")
            candidates = row["keys"]
            if (not candidates or any(not isinstance(key, str) or not _NATIVE_KEY_RE.fullmatch(key) for key in candidates)
                    or any(key != candidates[0] for key in candidates)
                    or any(_native_reference(link) != candidates[0] for link in row["links"])):
                raise ValueError("conflicting native keys")
            keys.append(candidates[0])
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate native keys")
        return {"playlist_id": expected_id, "name": name, "owner_account_id": account_id,
                "song_ids": keys, "complete": True}


class FiveSingPlaylistWriter(BasePlaylistWriter):
    platform = "5sing"
    platform_name = "5sing"
    supports_create = True
    verified = True
    supports_sort = False
    note = "创建/加歌已实测通过；封面与标签自动补齐，歌曲按歌名回查 5sing ID"
    batch_size = 20
    recovery_supported = FIVESING_RECOVERY_SUPPORTED
    recovery_block_reason = FIVESING_RECOVERY_BLOCK_REASON
    normalize_native_song = staticmethod(normalize_native_song)

    def _recovery_client(self, transport=None) -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(5.0, connect=5.0), verify=True,
                            trust_env=False, follow_redirects=False, transport=transport)

    def _bounded_html(self, client: httpx.Client, url: str, *, phase: str,
                      deadline: float, raw_cookie: str = "", params=None) -> str:
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.netloc not in ("5sing.kugou.com", "5ssearch.kugou.com")
                    or parsed.query or parsed.fragment
                    or raw_cookie and parsed.netloc != "5sing.kugou.com"):
                raise ValueError("unapproved target")
            if time.monotonic() >= deadline:
                raise ValueError("read deadline")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("read deadline")
            request = client.build_request("GET", url, params=params,
                                           timeout=httpx.Timeout(min(5.0, remaining)),
                                           headers={"Accept": "text/html", "Accept-Encoding": "identity",
                                                    "Referer": f"{MAIN}/"})
            # A legacy client may contain a hostless jar. Search never receives it.
            request.headers.pop("Cookie", None)
            request.headers.pop("Authorization", None)
            if raw_cookie:
                request.headers["Cookie"] = raw_cookie
            with closing(client.send(request, stream=True, follow_redirects=False)) as response:
                if response.status_code in (401, 403):
                    raise AuthRequiredError("需要登录", platform=self.platform, phase=phase)
                if response.status_code == 429:
                    raise RateLimitedError("请求过于频繁，请稍后再试", platform=self.platform, phase=phase)
                if response.status_code != 200:
                    raise ValueError("unexpected status")
                media = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media not in ("text/html", "application/xhtml+xml"):
                    raise ValueError("unexpected media")
                if response.headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
                    raise ValueError("unexpected encoding")
                length = response.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,10}", length)
                                          or int(length) > _MAX_HTML_BYTES):
                    raise ValueError("response limit")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline or len(body) + len(chunk) > _MAX_HTML_BYTES:
                        raise ValueError("response limit or deadline")
                    body.extend(chunk)
                if time.monotonic() >= deadline:
                    raise ValueError("read deadline")
            return body.decode("utf-8")
        except (ValueError, TypeError, RecursionError, httpx.HTTPError, httpx.StreamError):
            raise ParseChangedError("5sing 返回内容无法安全核对，操作已停止",
                                    platform=self.platform, phase=phase) from None

    def playlist_snapshot(self, playlist_id: str, cookie: dict[str, str], *,
                          account_id: str | None = None,
                          transport: Optional[httpx.BaseTransport] = None) -> dict:
        """Read two complete stable owner-bound HTML passes, without saving state.

        Public detail HTML declares OwnerUserID/GdID and its scoped list count,
        continuous row sequence and native songinfo keys. Unknown pagination,
        empty shells, changed markup or inconsistent passes fail closed.
        """
        from tracker.whoami import fivesing_identity

        try:
            if not isinstance(playlist_id, str) or not _PLAYLIST_ID_RE.fullmatch(playlist_id):
                raise ValueError("invalid playlist id")
            expected_account = _account_id(account_id) if account_id is not None else None
        except (ValueError, TypeError):
            raise ParseChangedError("5sing 歌单或账号引用无效", platform=self.platform, phase="read") from None
        try:
            raw = _raw_cookie(cookie)
        except ValueError:
            raise AuthRequiredError("需要登录", platform=self.platform, phase="read") from None
        deadline = time.monotonic() + 60.0

        def identity() -> str:
            result = fivesing_identity(raw, transport=transport, deadline=deadline)
            if result.get("ok") is False:
                raise AuthRequiredError("需要登录", platform=self.platform, phase="read")
            if result.get("ok") is not True or time.monotonic() >= deadline:
                raise ParseChangedError("5sing 当前账号无法核对，操作已停止", platform=self.platform, phase="read")
            try:
                verified = _account_id(result.get("account_id"))
            except ValueError:
                raise ParseChangedError("5sing 当前账号无法核对，操作已停止", platform=self.platform, phase="read") from None
            if expected_account is not None and verified != expected_account:
                raise AuthRequiredError("当前账号与预览账号不一致，操作已停止", platform=self.platform, phase="read")
            return verified

        verified_account = identity()
        try:
            url = f"{MAIN}/{verified_account}/dj/{playlist_id}.html"
            with self._recovery_client(transport) as client:
                def read():
                    text = self._bounded_html(client, url, phase="read", deadline=deadline, raw_cookie=raw)
                    parser = _SnapshotHTML()
                    parser.feed(text)
                    parser.close()
                    return parser.snapshot(playlist_id, verified_account)

                first = read()
                if read() != first:
                    raise ValueError("playlist changed")
            if identity() != verified_account:
                raise AuthRequiredError("当前账号已变化，操作已停止", platform=self.platform, phase="read")
            return first
        except (ValueError, TypeError, RecursionError):
            raise ParseChangedError("5sing 歌单身份、归属或完整曲目无法确认，操作已停止",
                                    platform=self.platform, phase="read") from None

    def preview_native_candidates(self, songs: list[SongInfo], cookie=None, *,
                                  transport: Optional[httpx.BaseTransport] = None) -> list[SongInfo]:
        """Resolve only during preview; public search receives no credentials."""
        if not isinstance(songs, list) or len(songs) > 1000:
            raise ParseChangedError("5sing 预览曲目数量无效", platform=self.platform, phase="resolve")
        resolved = []
        deadline = time.monotonic() + 60.0
        with self._recovery_client(transport) as client:
            for song in songs:
                try:
                    normalized = normalize_native_song(song)
                except ParseChangedError:
                    if not _shared_search_hint(song) or time.monotonic() >= deadline:
                        raise
                    normalized = self._resolve_native_candidate(client, song, deadline=deadline)
                    if normalized is None or time.monotonic() >= deadline:
                        raise ParseChangedError("5sing 未找到可确认的原生歌曲，请调整预览选择",
                                                platform=self.platform, phase="resolve") from None
                resolved.append(normalized)
        return resolved

    def add_native_songs(self, playlist_id: str, native_ids: list[str], cookie: dict[str, str], *,
                         account_id: str, transport: Optional[httpx.BaseTransport] = None) -> AddSongsResult:
        """Fail closed until the legacy write route has a verified HTTPS contract.

        Official globals.js maps HTTPS services, but the public old songlist
        plugin hardcodes HTTP for addsongtolist. It does not prove this write
        route's HTTPS alias, atomicity or receipt semantics. Never probe by writing.
        """
        try:
            if (not isinstance(playlist_id, str) or not _PLAYLIST_ID_RE.fullmatch(playlist_id)
                    or not isinstance(native_ids, list) or not 0 < len(native_ids) <= self.batch_size
                    or any(not isinstance(key, str) or not _NATIVE_KEY_RE.fullmatch(key) for key in native_ids)
                    or len(set(native_ids)) != len(native_ids)):
                raise ValueError("invalid native batch")
            _account_id(account_id)
        except (ValueError, TypeError):
            raise ParseChangedError("5sing 恢复批次引用无效", platform=self.platform, phase="add") from None
        try:
            _raw_cookie(cookie)
        except ValueError:
            raise AuthRequiredError("需要登录", platform=self.platform, phase="add") from None
        raise UnsupportedPlatformError(self.recovery_block_reason, platform=self.platform, phase="add")

    # ------------------------------------------------------------------
    # 底层请求
    def _jsonp(self, client: httpx.Client, path: str, params: dict,
               phase: str) -> dict:
        """调用 JSONP 接口并解析花括号对象；非 JSONP 或空响应归为结构变化。"""
        query = dict(params)
        query["jsoncallback"] = "cb"
        resp = client.get(f"{SERVICE}{path}", params=query)
        text = (resp.text or "").strip()
        try:
            return _json_object(text)
        except Exception as exc:  # noqa: BLE001 - 统一转类型化错误
            snippet = " ".join(text.split())[:120] or "空响应"
            raise ParseChangedError(
                f"平台返回内容无法解析（HTTP {resp.status_code}）：{snippet}",
                platform=self.platform, phase=phase,
            ) from exc

    def _ensure_login(self, client: httpx.Client, phase: str) -> None:
        """歌单管理页只有登录后才带 currentUserId；否则是跳转占位页。"""
        resp = client.get(MANAGE_PAGE)
        text = resp.text or ""
        if not re.search(r"var\s+currentUserId\s*=\s*\d+", text):
            raise AuthRequiredError(
                "5sing 登录状态不可用，请先在账号管理里重新登录",
                platform=self.platform, phase=phase,
            )

    # ------------------------------------------------------------------
    # 封面：歌单必须带封面，这里生成一张纯色方图上传
    def _cover_bytes(self) -> bytes:
        try:
            from io import BytesIO

            from PIL import Image

            image = Image.new("RGB", (320, 320), (70, 130, 120))
            for y in range(320):
                shade = int(70 + 90 * (y / 320))
                image.paste((shade - 30, shade, shade - 20), (0, y, 320, y + 1))
            buffer = BytesIO()
            image.save(buffer, format="PNG")
            return buffer.getvalue()
        except Exception:  # noqa: BLE001 - 缺 Pillow 时用内置 1×1 PNG 兜底
            import base64

            return base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg"
                "YGD4DwABBAEAwS2OUAAAAABJRU5ErkJggg==")

    def _upload_cover(self, client: httpx.Client) -> str:
        resp = client.post(
            f"{SERVICE}/upload/pic",
            params={"back": f"{MAIN}/my/handler/getimgwithaccess",
                    "tm": "force", "type": "album"},
            files={"album_fileUpload": ("cover.png", self._cover_bytes(), "image/png")},
            headers={"Referer": MANAGE_PAGE, "X-Requested-With": "XMLHttpRequest"},
        )
        text = (resp.text or "").strip()
        try:
            body = _json_object(text)
        except Exception as exc:  # noqa: BLE001
            raise ParseChangedError(
                f"封面上传返回无法解析：{' '.join(text.split())[:120] or '空响应'}",
                platform=self.platform, phase="create",
            ) from exc
        data = body.get("data")
        path = (data or {}).get("file") if isinstance(data, dict) else ""
        if not path or body.get("isSuccess") is False:
            message = body.get("message") or "封面上传失败"
            raise PlatformRejectedError(
                f"上传歌单封面失败：{message}",
                platform=self.platform, phase="create",
            )
        return str(path)

    # ------------------------------------------------------------------
    # 歌曲 ID 回查：曲库条目多为共享库 hash，写入需要 5sing 自己的「类型$ID」
    def _search_native(self, client: httpx.Client, keyword: str, *, deadline=None) -> list[dict]:
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 650:
            raise ParseChangedError("5sing 搜索条件无效", platform=self.platform, phase="resolve")
        deadline = min(deadline, time.monotonic() + 20.0) if deadline is not None else time.monotonic() + 20.0
        text = self._bounded_html(client, SEARCH_PAGE, phase="resolve",
                                  deadline=deadline, params={"keyword": keyword})
        matches = _DATA_LIST_RE.findall(text)
        if len(matches) != 1:
            raise ParseChangedError("5sing 搜索结果结构变化，无法定位歌曲 ID",
                                    platform=self.platform, phase="resolve")

        def unique(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate search field")
                obj[key] = value
            return obj

        def reject_constant(_value):
            raise ValueError("invalid JSON constant")

        try:
            body = matches[0].strip()
            try:
                rows = json.loads(body, object_pairs_hook=unique, parse_constant=reject_constant)
            except json.JSONDecodeError:
                # 页面里是 '转义后的 JSON 字符串'，先解一层字符串再解析
                rows = json.loads(json.loads('"' + body + '"'), object_pairs_hook=unique,
                                  parse_constant=reject_constant)
            if not isinstance(rows, list) or len(rows) > 5000:
                raise ValueError("invalid search list")
            valid = []
            for row in rows:
                if (not isinstance(row, dict) or row.get("typeEname") not in ("yc", "fc", "bz")
                        or type(row.get("songId")) not in (int, str)
                        or not _NATIVE_KEY_RE.fullmatch(f"{row.get('typeEname')}${row.get('songId')}")
                        or not isinstance(row.get("songName"), str)
                        or any(row.get(field) is not None and not isinstance(row.get(field), str)
                               for field in ("singer", "nickName"))):
                    raise ValueError("invalid search song")
                valid.append(row)
        except (ValueError, TypeError, RecursionError):
            raise ParseChangedError(
                "5sing 搜索结果结构变化，无法定位歌曲 ID",
                platform=self.platform, phase="add",
            ) from None
        return valid

    def _resolve_native_candidate(self, client: httpx.Client, song: SongInfo, *, deadline=None) -> SongInfo | None:
        """Choose once and expose the actual native result for user review."""
        title = _plain(song.song_name or song.title)
        singer = _plain(song.singer)
        if not title:
            return None
        rows = self._search_native(client, f"{(song.song_name or song.title)} {song.singer or ''}".strip(), deadline=deadline)
        best_row, best_score = None, 0.0
        for row in rows:
            row_title = _plain(str(row.get("songName") or ""))
            row_singer = _plain(str(row.get("singer") or row.get("nickName") or ""))
            score = _similar(title, row_title)
            if score < 0.62:
                continue
            if singer and row_singer:
                score = score * 0.7 + _similar(singer, row_singer) * 0.3
            if score > best_score:
                best_score = score
                best_row = row
        if best_row is None or best_score < 0.62:
            return None
        name = " ".join(unescape(_TAG_RE.sub("", best_row["songName"])).split())
        singer = " ".join(unescape(_TAG_RE.sub("", best_row.get("singer") or best_row.get("nickName") or "")).split())
        if not name or len(name) > 1000 or len(singer) > 1000:
            raise ParseChangedError("5sing 原生歌曲信息无法确认", platform=self.platform, phase="resolve")
        key = f"{best_row['typeEname']}${best_row['songId']}"
        return normalize_native_song(SongInfo(
            song_id=key, song_name=name, title=name, singer=singer,
            platform=self.platform, platform_name=self.platform_name,
            extra={"fivesing_preview_resolved": True},
        ))

    def resolve_song_key(self, client: httpx.Client, song: SongInfo, *, deadline=None) -> str:
        """把一条曲目换成 `yc$123456` 形式；找不到时返回空串。"""
        try:
            return normalize_native_song(song).song_id
        except ParseChangedError:
            if not _shared_search_hint(song):
                raise
        candidate = self._resolve_native_candidate(client, song, deadline=deadline)
        return candidate.song_id if candidate is not None else ""

    # ------------------------------------------------------------------
    def _find_playlist_id(self, client: httpx.Client, title: str) -> str:
        """歌单管理页按标题取最新一个；songlistadd 不回传 ID。"""
        resp = client.get(MANAGE_PAGE)
        # 按 <li> 切块后再配对，避免跨卡片把 ID 和别人的标题连在一起
        for chunk in re.split(r"<li\b", resp.text or ""):
            id_match = _ALBUM_ID_RE.search(chunk)
            title_match = _ALBUM_TITLE_RE.search(chunk)
            if not (id_match and title_match):
                continue
            if _title_matches(title_match.group(1), title):
                return id_match.group(1)
        return ""

    def create_playlist(self, name: str, cookie: dict[str, str], *,
                        transport: Optional[httpx.BaseTransport] = None) -> str:
        playlist_title = (name or "").strip()
        if not playlist_title:
            raise PlatformRejectedError(
                "歌单名不能为空", platform=self.platform, phase="create")
        with self._client(cookie, transport) as client:
            self._ensure_login(client, "create")
            pic = self._upload_cover(client)
            body = self._jsonp(client, "/songlist/songlistadd", {
                "title": playlist_title,
                "pic": pic,
                "content": DEFAULT_CONTENT,
                "label": DEFAULT_LABEL,
                "id": "",
            }, "create")
            code = body.get("code")
            if code != 0:
                message = body.get("msg") or body.get("message") or ""
                if "登录" in str(message):
                    raise AuthRequiredError(
                        "5sing 登录状态不可用，请先在账号管理里重新登录",
                        platform=self.platform, phase="create")
                raise PlatformRejectedError(
                    f"创建歌单失败（错误码 {code}）{'：' + str(message) if message else ''}",
                    platform=self.platform, phase="create")
            playlist_id = self._find_playlist_id(client, playlist_title)
            if not playlist_id:
                raise ParseChangedError(
                    "歌单创建成功但未能取回歌单 ID，请到 5sing「歌单管理」确认后重试",
                    platform=self.platform, phase="create")
            return playlist_id

    def add_songs(self, playlist_id: str, songs: list[SongInfo],
                  cookie: dict[str, str], *,
                  transport: Optional[httpx.BaseTransport] = None,
                  progress=None) -> AddSongsResult:
        result = AddSongsResult()
        if not songs:
            return result
        with self._client(cookie, transport) as client:
            self._ensure_login(client, "add")
            keys: list[tuple[str, str]] = []
            for song in songs:
                label = song.song_name or song.title or song.song_id
                try:
                    key = self.resolve_song_key(client, song)
                except ParseChangedError as exc:
                    result.failed.append((label, str(exc)))
                    continue
                if key:
                    keys.append((key, label))
                else:
                    result.failed.append((label, "5sing 曲库未找到这首歌"))

            total = len(keys)
            done = 0
            for start in range(0, total, self.batch_size):
                batch = keys[start:start + self.batch_size]
                body = self._jsonp(client, "/songlist/addsongtolist", {
                    "ZjID": playlist_id,
                    "IDType": "," + ",".join(key for key, _ in batch),
                }, "add")
                code = body.get("code")
                message = str(body.get("msg") or body.get("message") or "")
                if code == 0:
                    result.added.extend(key for key, _ in batch)
                elif "频繁" in message:
                    raise RateLimitedError(
                        "5sing 提示操作过于频繁，请稍后再试",
                        platform=self.platform, phase="add", retryable=True)
                elif "登录" in message:
                    raise AuthRequiredError(
                        "5sing 登录状态不可用，请先在账号管理里重新登录",
                        platform=self.platform, phase="add")
                else:
                    detail = f"：{message}" if message else f"（错误码 {code}）"
                    for _, label in batch:
                        result.failed.append((label, f"添加失败{detail}"))
                done += len(batch)
                if progress:
                    progress(done, total)
        return result

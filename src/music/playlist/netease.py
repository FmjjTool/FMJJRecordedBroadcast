"""网易云音乐歌单写入（网页 API）。

创建：POST /api/playlist/create
加歌：POST /api/playlist/manipulate/tracks
登录态：Cookie 中的 MUSIC_U；POST 需带 csrf_token（取自 __csrf Cookie）。
"""

from __future__ import annotations

import json
import time
import zlib
from typing import Optional

import httpx

from ..models import SongInfo
from .base import (
    AddSongsResult,
    AuthRequiredError,
    BasePlaylistWriter,
    DEFAULT_UA,
    ParseChangedError,
    PlatformRejectedError,
    PlaylistWriteError,
    RateLimitedError,
    response_json,
    safe_error_code,
)

BASE = "https://music.163.com"


class NeteasePlaylistWriter(BasePlaylistWriter):
    platform = "netease"
    platform_name = "网易云音乐"
    verified = True
    supports_sort = True
    note = "创建/加歌/排序已实测通过"
    batch_size = 100

    def _csrf(self, cookie: dict[str, str]) -> str:
        return cookie.get("__csrf") or cookie.get("csrf") or ""

    def create_playlist(self, name: str, cookie: dict[str, str], *,
                        transport: Optional[httpx.BaseTransport] = None) -> str:
        data = {"name": name}
        csrf = self._csrf(cookie)
        if csrf:
            data["csrf_token"] = csrf
        headers = {
            "Referer": f"{BASE}/",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        with self._client(cookie, transport) as client:
            resp = client.post(f"{BASE}/api/playlist/create", data=data, headers=headers)
        body = response_json(resp, platform=self.platform, phase="create")
        code = _code(body)
        if code == 200:
            playlist = body.get("playlist") or {}
            playlist_id = playlist.get("id") or body.get("id")
            if not playlist_id:
                raise ParseChangedError(
                    "创建成功但未返回歌单 ID，接口可能已变化",
                    platform=self.platform, phase="create",
                )
            return str(playlist_id)
        if code in (301, 302, 401):
            raise AuthRequiredError(
                "登录状态不可用，请先在账号管理中重新登录",
                platform=self.platform, phase="create",
            )
        if code == 429:
            raise RateLimitedError(
                "网易云请求过于频繁，请稍后再试",
                platform=self.platform, phase="create", retryable=True,
            )
        raise PlatformRejectedError(
            _error_message(body, "创建歌单失败"),
            platform=self.platform, phase="create",
        )

    def add_songs(self, playlist_id: str, songs: list[SongInfo],
                  cookie: dict[str, str], *,
                  transport: Optional[httpx.BaseTransport] = None,
                  progress=None) -> AddSongsResult:
        result = AddSongsResult()
        if not songs:
            return result
        track_ids = [song.song_id for song in songs if song.song_id]
        if len(track_ids) != len(songs):
            missing = [song.song_name or song.song_id for song in songs if not song.song_id]
            for name in missing:
                result.failed.append((name, "缺少网易云歌曲 ID"))
        if not track_ids:
            return result

        payload_ids = [int(track_id) if str(track_id).isdigit() else track_id
                       for track_id in track_ids]
        data = {
            "op": "add",
            "pid": playlist_id,
            "trackIds": json.dumps(payload_ids, separators=(",", ":")),
            "imme": "true",
        }
        csrf = self._csrf(cookie)
        if csrf:
            data["csrf_token"] = csrf
        headers = {
            "Referer": f"{BASE}/",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        with self._client(cookie, transport) as client:
            resp = client.post(f"{BASE}/api/playlist/manipulate/tracks", data=data,
                               headers=headers, follow_redirects=False)
        if resp.status_code in (401, 403):
            raise AuthRequiredError("登录已失效", platform=self.platform, phase="add")
        if resp.status_code == 429:
            raise RateLimitedError(
                "网易云请求过于频繁，请稍后再试", platform=self.platform,
                phase="add", retryable=True,
            )
        if resp.status_code != 200:
            raise ParseChangedError(
                "添加歌曲请求未返回成功状态，写入结果尚未确认，请重新核对歌单",
                platform=self.platform, phase="add",
            )
        body = response_json(resp, platform=self.platform, phase="add")
        code = _code(body)
        if code == 200:
            result.added.extend(track_ids)
            if progress:
                progress(len(track_ids), len(track_ids))
            return result
        if code in (301, 302, 401):
            raise AuthRequiredError(
                "登录状态不可用，请先在账号管理中重新登录",
                platform=self.platform, phase="add",
            )
        if code == 429:
            raise RateLimitedError(
                "网易云请求过于频繁，请稍后再试",
                platform=self.platform, phase="add", retryable=True,
            )
        raise PlatformRejectedError(
            _error_message(body, "添加歌曲失败"),
            platform=self.platform, phase="add",
        )

    def add_songs_ordinary(self, playlist_id: str, songs: list[SongInfo],
                           cookie: dict[str, str], *,
                           transport: Optional[httpx.BaseTransport] = None,
                           progress=None) -> AddSongsResult:
        """Use the ordinary body receipt without imposing recovery's HTTP 200 gate.

        Only a successful HTTP response and explicit platform success can pass.
        Response bounds, fixed HTTPS target and no write replay still apply.
        """
        result = AddSongsResult()
        if not songs:
            return result
        try:
            playlist_id = _snapshot_id(playlist_id)
        except ValueError:
            raise ParseChangedError("网易云歌单 ID 无效", platform=self.platform, phase="add") from None
        track_ids = []
        for song in songs:
            if not song.song_id:
                result.failed.append((song.song_name or song.song_id, "缺少网易云歌曲 ID"))
                continue
            try:
                _snapshot_id(song.song_id)
            except ValueError:
                result.failed.append((song.song_name or song.song_id, "网易云歌曲 ID 无效"))
                continue
            track_ids.append(song.song_id)
        if not track_ids:
            return result
        data = {
            "op": "add", "pid": playlist_id,
            "trackIds": json.dumps([int(track_id) for track_id in track_ids], separators=(",", ":")),
            "imme": "true",
        }
        csrf = self._csrf(cookie)
        if csrf:
            data["csrf_token"] = csrf
        headers = {
            "Referer": f"{BASE}/", "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "identity",
        }
        body = self._ordinary_add_response(cookie, data, headers, transport)
        code = _code(body)
        if code == 200:
            result.added.extend(track_ids)
            if progress:
                progress(len(track_ids), len(track_ids))
            return result
        if code in (301, 302, 401):
            raise AuthRequiredError(
                "登录状态不可用，请先在账号管理中重新登录",
                platform=self.platform, phase="add",
            )
        if code == 429:
            raise RateLimitedError(
                "网易云请求过于频繁，请稍后再试",
                platform=self.platform, phase="add", retryable=True,
            )
        raise PlatformRejectedError(
            _error_message(body, "添加歌曲失败"), platform=self.platform, phase="add",
        )

    def _ordinary_add_response(self, cookie: dict[str, str], data: dict, headers: dict, transport) -> dict:
        maximum = 1024 * 1024
        deadline = time.monotonic() + 30.0
        try:
            with self._client(cookie, transport) as client:
                with client.stream(
                    "POST", f"{BASE}/api/playlist/manipulate/tracks",
                    data=data, headers=headers, follow_redirects=False,
                ) as response:
                    if response.status_code in (401, 403):
                        raise AuthRequiredError("登录已失效", platform=self.platform, phase="add")
                    if response.status_code == 429:
                        raise RateLimitedError(
                            "网易云请求过于频繁，请稍后再试", platform=self.platform,
                            phase="add", retryable=True,
                        )
                    if not 200 <= response.status_code < 300:
                        raise ValueError("unexpected HTTP status")
                    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if (len(response.headers.get_list("content-type")) != 1
                            or media_type not in ("application/json", "text/json", "text/plain")):
                        raise ValueError("unexpected content type")
                    encoding = response.headers.get("content-encoding", "identity").strip().lower()
                    if encoding not in ("identity", "gzip"):
                        raise ValueError("unexpected compression")
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
                    length = response.headers.get("content-length")
                    if length is not None and (not length.isascii() or not length.isdecimal()
                                               or len(length) > 10 or int(length) > maximum):
                        raise ValueError("invalid response length")
                    raw, received = bytearray(), 0
                    for chunk in response.iter_raw():
                        received += len(chunk)
                        if time.monotonic() > deadline or received > maximum:
                            raise ValueError("response limit")
                        if decoder is not None:
                            chunk = decoder.decompress(chunk, maximum - len(raw) + 1)
                            if decoder.unused_data or decoder.unconsumed_tail:
                                raise ValueError("unexpected gzip data")
                        if time.monotonic() > deadline or len(raw) + len(chunk) > maximum:
                            raise ValueError("response limit")
                        raw.extend(chunk)
                    if length is not None and received != int(length):
                        raise ValueError("incomplete response")
                    if decoder is not None and not decoder.eof:
                        raise ValueError("incomplete gzip response")
            if time.monotonic() > deadline:
                raise ValueError("response deadline")
            body = json.loads(raw, object_pairs_hook=_snapshot_object,
                              parse_constant=_snapshot_invalid_constant)
            if not isinstance(body, dict):
                raise ValueError("invalid response object")
            code = body.get("code")
            digits = code[1:] if type(code) is str and code.startswith("-") else code
            if (type(code) is not int and not (type(digits) is str and digits.isascii()
                    and digits.isdecimal() and 0 < len(digits) <= 10)):
                raise ValueError("invalid platform code")
            return body
        except (httpx.HTTPError, httpx.StreamError, ValueError, TypeError, RecursionError, zlib.error):
            raise ParseChangedError(
                "网易云添加回执无法核对，已停止；请先核对歌单，不会自动重试",
                platform=self.platform, phase="add",
            ) from None

    def playlist_url(self, playlist_id: str, cookie: dict[str, str], *,
                     name: str = "",
                     transport: Optional[httpx.BaseTransport] = None) -> str:
        ident = str(playlist_id or "").strip()
        if not ident:
            return ""
        return f"https://music.163.com/playlist?id={ident}"

    def _detail(self, playlist_id: str, cookie: dict[str, str],
                transport=None) -> dict:
        """歌单详情（名字 + trackIds）；拿不到返回空字典。"""
        ident = str(playlist_id or "").strip()
        if not ident:
            return {}
        try:
            with self._client(cookie, transport) as client:
                resp = client.get(f"{BASE}/api/v6/playlist/detail",
                                  params={"id": ident, "n": 1000},
                                  headers={"Referer": f"{BASE}/"})
            body = response_json(resp, platform=self.platform, phase="read")
        except Exception:  # noqa: BLE001 - 读不到按未知处理
            return {}
        playlist = body.get("playlist")
        return playlist if isinstance(playlist, dict) else {}

    def playlist_song_ids(self, playlist_id: str, cookie: dict[str, str], *,
                          transport: Optional[httpx.BaseTransport] = None) -> set[str]:
        playlist = self._detail(playlist_id, cookie, transport)
        return {str(item.get("id")) for item in (playlist.get("trackIds") or [])
                if isinstance(item, dict) and item.get("id")}

    def playlist_snapshot(self, playlist_id: str, cookie: dict[str, str], *,
                          transport: Optional[httpx.BaseTransport] = None) -> dict:
        """只读核对歌单身份、归属与完整曲目，失败时绝不返回空快照。

        与兼容接口 playlist_song_ids 分开：只接受完整且无重复的 trackIds，
        最多 10000 首 / 2 MiB；不跟随重定向、不重试、不保存响应登录态。
        账号身份及是否允许写入仍由 L3 用例核对。
        """
        try:
            ident = _snapshot_id(playlist_id)
        except ValueError:
            raise ParseChangedError(
                "歌单 ID 无效，请重新核对执行日志", platform=self.platform, phase="read",
            ) from None
        if not cookie:
            raise AuthRequiredError("需要登录", platform=self.platform, phase="read")
        try:
            with httpx.Client(
                timeout=20.0, follow_redirects=False, cookies=cookie,
                transport=transport, headers={"User-Agent": DEFAULT_UA},
            ) as client:
                with client.stream(
                    "GET", f"{BASE}/api/v6/playlist/detail",
                    params={"id": ident, "n": 10000},
                    headers={"Referer": f"{BASE}/"},
                ) as resp:
                    if resp.status_code == 401:
                        raise AuthRequiredError(
                            "登录已失效", platform=self.platform, phase="read",
                        )
                    if resp.status_code == 429:
                        raise RateLimitedError(
                            "网易云请求过于频繁，请稍后再试", platform=self.platform,
                            phase="read", retryable=True,
                        )
                    if resp.status_code != 200:
                        raise PlatformRejectedError(
                            "平台未返回可验证的歌单快照，请稍后重试",
                            platform=self.platform, phase="read",
                        )
                    content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                    if content_type != "application/json" and not content_type.endswith("+json"):
                        raise ValueError("invalid content type")
                    raw = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if len(raw) + len(chunk) > 2 * 1024 * 1024:
                            raise ValueError("snapshot too large")
                        raw.extend(chunk)
            body = json.loads(
                raw, object_pairs_hook=_snapshot_object,
                parse_constant=_snapshot_invalid_constant,
            )
            if not isinstance(body, dict) or type(body.get("code")) is not int:
                raise ValueError("invalid response code")
            if body["code"] in (301, 302, 401):
                raise AuthRequiredError("登录已失效", platform=self.platform, phase="read")
            if body["code"] == 429:
                raise RateLimitedError(
                    "网易云请求过于频繁，请稍后再试", platform=self.platform,
                    phase="read", retryable=True,
                )
            if body["code"] != 200:
                raise PlatformRejectedError(
                    "平台拒绝读取歌单，请核对歌单后重试", platform=self.platform, phase="read",
                )
            playlist = body.get("playlist")
            if not isinstance(playlist, dict) or _snapshot_id(playlist.get("id")) != ident:
                raise ValueError("playlist identity mismatch")
            creator = playlist.get("creator")
            if not isinstance(creator, dict):
                raise ValueError("missing owner")
            owner = _snapshot_id(creator.get("userId"))
            name = playlist.get("name")
            if (not isinstance(name, str) or not name.strip() or len(name) > 1000
                    or any(ord(character) < 32 for character in name)):
                raise ValueError("invalid playlist name")
            count = playlist.get("trackCount")
            tracks = playlist.get("trackIds")
            if (type(count) is not int or not 0 <= count <= 10000
                    or not isinstance(tracks, list) or len(tracks) != count
                    or any(obj.get(key) is True for obj in (body, playlist)
                           for key in ("more", "hasMore"))):
                raise ValueError("incomplete track list")
            ids = []
            for item in tracks:
                if not isinstance(item, dict):
                    raise ValueError("invalid track item")
                ids.append(_snapshot_id(item.get("id")))
            if len(set(ids)) != len(ids):
                raise ValueError("duplicate track ids")
        except httpx.HTTPError:
            raise PlaylistWriteError(
                "歌单快照读取失败：网络异常，请稍后重试", platform=self.platform,
                phase="read", retryable=True,
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise ParseChangedError(
                "歌单快照结构无效或曲目不完整，请重新核对后重试",
                platform=self.platform, phase="read",
            ) from None
        return {"playlist_id": ident, "name": name, "owner_account_id": owner,
                "song_ids": ids, "complete": True}

    def playlist_exists(self, playlist_id: str, cookie: dict[str, str], *,
                        name: str = "",
                        transport: Optional[httpx.BaseTransport] = None) -> bool:
        playlist = self._detail(playlist_id, cookie, transport)
        if not playlist:
            return False
        got_name = str(playlist.get("name") or "").strip()
        return not (name and got_name and got_name != str(name).strip())

    def playlist_exists_ordinary(self, playlist_id: str, cookie: dict[str, str], *,
                                 name: str = "",
                                 transport: Optional[httpx.BaseTransport] = None) -> bool:
        """Treat history as a hint until this session proves ownership and title."""
        try:
            ident = _snapshot_id(playlist_id)
            if not cookie or not isinstance(name, str) or not name.strip():
                return False
            from tracker.whoami import netease_identity

            raw = "; ".join(f"{key}={value}" for key, value in cookie.items())
            identity = netease_identity(raw, transport=transport)
            if identity.get("ok") is not True:
                return False
            account_id = _snapshot_id(identity.get("account_id"))
            snapshot = self.playlist_snapshot(ident, cookie, transport=transport)
            return (snapshot.get("complete") is True and snapshot.get("playlist_id") == ident
                    and snapshot.get("owner_account_id") == account_id
                    and snapshot.get("name") == name)
        except Exception:
            return False

    def sort_songs(self, playlist_id: str, ordered_song_ids: list[str],
                   cookie: dict[str, str], *,
                   transport: Optional[httpx.BaseTransport] = None) -> None:
        if not ordered_song_ids:
            return
        data = {
            "op": "update",
            "pid": playlist_id,
            "trackIds": json.dumps([str(x) for x in ordered_song_ids],
                                   separators=(",", ":")),
        }
        csrf = self._csrf(cookie)
        if csrf:
            data["csrf_token"] = csrf
        headers = {
            "Referer": f"{BASE}/",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        with self._client(cookie, transport) as client:
            resp = client.post(f"{BASE}/api/playlist/manipulate/tracks",
                               data=data, headers=headers)
        body = response_json(resp, platform=self.platform, phase="sort")
        code = _code(body)
        if code == 200:
            return
        if code in (301, 302, 401):
            raise AuthRequiredError(
                "登录状态不可用，请先在账号管理中重新登录",
                platform=self.platform, phase="sort",
            )
        if code == 429:
            raise RateLimitedError(
                "网易云请求过于频繁，请稍后再试",
                platform=self.platform, phase="sort", retryable=True,
            )
        raise PlatformRejectedError(
            _error_message(body, "排序失败"),
            platform=self.platform, phase="sort",
        )


def _code(body: dict) -> int:
    try:
        return int(body.get("code", -1))
    except (TypeError, ValueError):
        return -1


def _snapshot_id(value) -> str:
    if type(value) is int:
        value = str(value)
    if (not isinstance(value, str) or not value.isascii() or not value.isdigit()
            or not 0 < len(value) <= 20 or int(value) <= 0):
        raise ValueError("invalid numeric identity")
    return str(int(value))


def _snapshot_object(pairs) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _snapshot_invalid_constant(_value):
    raise ValueError("non-finite JSON number")


def _error_message(body: dict, fallback: str) -> str:
    code = safe_error_code(body.get("code"))
    return f"{fallback}（错误码 {code}）"

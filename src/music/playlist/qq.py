"""QQ音乐歌单写入（网页 API）。

创建：POST /splcloud/fcgi-bin/create_playlist.fcg
加歌：POST https://u.y.qq.com/cgi-bin/musicu.fcg
      module=music.musicasset.PlaylistDetailWrite, method=AddSonglist
登录态：uin + qm_keyst/qqmusic_key；接口使用固定 g_tk=5381。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
import zlib
from typing import Optional

import httpx

from ..models import SongInfo
from .base import (
    AddSongsResult,
    AuthRequiredError,
    BasePlaylistWriter,
    ParseChangedError,
    PlatformRejectedError,
    RateLimitedError,
    response_json,
    safe_error_code,
)

BASE = "https://c.y.qq.com"
CREATE_URL = f"{BASE}/splcloud/fcgi-bin/create_playlist.fcg?g_tk=5381"
MUSICU_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
SONG_DETAIL_URL = f"{BASE}/v8/fcg-bin/fcg_play_single_song.fcg"
REFERER = "https://y.qq.com/n/yqq/playlist"
SIGN_SALT = "CJBPACrRuNy7"
QQ_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36 "
    "QQJSSDK/1.3 /ANDROIDQQMUSIC/11050108 QQMusic/11.5.1.8 H5/1"
)
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_SNAPSHOT_SONGS = 10000


def _g_tk(cookie: dict[str, str]) -> int:
    key = (cookie.get("qqmusic_key") or cookie.get("qm_keyst")
           or cookie.get("p_skey") or cookie.get("skey") or "")
    h = 5381
    for ch in key:
        h = ((h << 5) + h + ord(ch)) & 0x7FFFFFFF
    return h


def _qq_uin(cookie: dict[str, str]) -> str:
    for key in ("uin", "p_uin", "wxuin", "luin"):
        raw = str(cookie.get(key) or "").strip().lstrip("oO")
        digits = re.sub(r"\D", "", raw)
        if digits:
            return digits
    return ""


class QQPlaylistWriter(BasePlaylistWriter):
    platform = "qq"
    platform_name = "QQ音乐"
    verified = True
    prepend = True
    note = "创建/加歌已实测通过（musicu 签名）"
    # 单首失败会让整批返回 invalid request，逐首加便于隔离无效 mid
    batch_size = 1

    def _checked_client(self, cookie: dict[str, str], transport=None) -> httpx.Client:
        # Keep this stricter transport local to the recovery/add call chain.
        return httpx.Client(
            timeout=httpx.Timeout(20.0, connect=8.0), verify=True,
            follow_redirects=False, cookies=cookie, transport=transport,
            headers={"User-Agent": QQ_UA, "Accept-Encoding": "identity"},
        )

    def _checked_json(self, client: httpx.Client, method: str, url: str, *,
                      phase: str, **kwargs) -> dict:
        try:
            if (method, url) not in (("POST", MUSICU_URL), ("GET", SONG_DETAIL_URL)):
                raise ValueError("unexpected target")
            deadline = time.monotonic() + 30.0
            with client.stream(method, url, follow_redirects=False, **kwargs) as resp:
                if time.monotonic() > deadline:
                    raise ValueError("response deadline")
                if resp.status_code in (401, 403):
                    raise AuthRequiredError("需要登录", platform=self.platform, phase=phase)
                if resp.status_code == 429:
                    raise RateLimitedError(
                        "QQ音乐请求过于频繁，请稍后重新核对",
                        platform=self.platform, phase=phase,
                    )
                if resp.status_code != 200:
                    raise ValueError("unexpected status")
                media_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                # Preserve legacy plain-text JSON and gzip parsing on these fixed routes.
                # Keep both wire and decoded bodies bounded; never resend a write.
                if (len(resp.headers.get_list("content-type")) != 1
                        or media_type not in ("application/json", "text/json", "text/plain")):
                    raise ValueError("unexpected content type")
                encoding = resp.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("identity", "gzip"):
                    raise ValueError("unexpected compression")
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
                length = resp.headers.get("content-length")
                if length is not None and (not length.isascii() or not length.isdecimal()
                                           or len(length) > 10 or int(length) > _MAX_RESPONSE_BYTES):
                    raise ValueError("invalid response length")
                raw, received = bytearray(), 0
                for chunk in resp.iter_raw():
                    received += len(chunk)
                    if time.monotonic() > deadline or received > _MAX_RESPONSE_BYTES:
                        raise ValueError("response limit")
                    if decoder is not None:
                        chunk = decoder.decompress(chunk, _MAX_RESPONSE_BYTES - len(raw) + 1)
                        if decoder.unused_data or decoder.unconsumed_tail:
                            raise ValueError("unexpected gzip data")
                    if (time.monotonic() > deadline
                            or len(raw) + len(chunk) > _MAX_RESPONSE_BYTES):
                        raise ValueError("response limit")
                    raw.extend(chunk)
                if length is not None and received != int(length):
                    raise ValueError("incomplete response")
                if decoder is not None and not decoder.eof:
                    raise ValueError("incomplete gzip response")
            if time.monotonic() > deadline:
                raise ValueError("response deadline")
            body = json.loads(raw, object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
            if not isinstance(body, dict):
                raise ValueError("invalid response object")
            if time.monotonic() > deadline:
                raise ValueError("response deadline")
            return body
        except (httpx.HTTPError, httpx.StreamError, ValueError, TypeError, RecursionError, zlib.error):
            raise ParseChangedError(
                "QQ音乐响应或网络状态无法确认，已停止；请先核对歌单，不会自动重试",
                platform=self.platform, phase=phase,
            ) from None

    def _ordinary_json(self, client: httpx.Client, method: str, url: str, *,
                       phase: str, **kwargs) -> dict:
        """普通制作兼容读取：有界响应与常见压缩（gzip / deflate），失败不重放。

        任何失败都归为 ParseChangedError；写入调用方先只读核对远端歌单，
        确认未写入后才允许重新发送一次。
        """
        try:
            if (method, url) not in (("POST", MUSICU_URL), ("GET", SONG_DETAIL_URL)):
                raise ValueError("unexpected target")
            deadline = time.monotonic() + 30.0
            with client.stream(method, url, follow_redirects=False, **kwargs) as resp:
                if resp.status_code in (401, 403):
                    raise AuthRequiredError("需要登录", platform=self.platform, phase=phase)
                if resp.status_code == 429:
                    raise RateLimitedError(
                        "QQ音乐请求过于频繁，请稍后重新核对",
                        platform=self.platform, phase=phase,
                    )
                if resp.status_code != 200:
                    raise ValueError("unexpected status")
                media_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if media_type not in ("application/json", "text/json", "text/plain"):
                    raise ValueError("unexpected content type")
                encoding = (resp.headers.get("content-encoding") or "identity").strip().lower()
                if encoding not in ("identity", "gzip", "x-gzip", "deflate"):
                    raise ValueError("unexpected compression")
                wire = bytearray()
                for chunk in resp.iter_raw():
                    if time.monotonic() > deadline or len(wire) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise ValueError("response limit")
                    wire.extend(chunk)
            if time.monotonic() > deadline:
                raise ValueError("response deadline")
            raw = _decode_limited(wire, encoding, _MAX_RESPONSE_BYTES)
            body = json.loads(raw, parse_constant=_invalid_constant)
            if not isinstance(body, dict):
                raise ValueError("invalid response object")
            return body
        except (AuthRequiredError, RateLimitedError):
            raise
        except (httpx.HTTPError, httpx.StreamError, ValueError, TypeError, RecursionError, zlib.error):
            raise ParseChangedError(
                "QQ音乐响应或网络状态无法确认，已停止；请先核对歌单，不会自动重试",
                platform=self.platform, phase=phase,
            ) from None

    def _ordinary_receipt(self, body: dict) -> tuple[int, dict, bool]:
        """解析普通加歌回执，兼容 code / retCode 两种字段。"""
        if "code" in body:
            outer = _strict_code(body["code"])
            if outer != 0:
                return outer, body, True
        if "req_0" in body:
            receipt = body["req_0"]
        elif "req_1" in body:
            receipt = body["req_1"]
        else:
            raise ValueError("missing operation receipt")
        if not isinstance(receipt, dict):
            raise ValueError("invalid receipt")
        codes = []
        for container in (receipt, receipt.get("data")):
            if not isinstance(container, dict):
                continue
            for key in ("code", "retCode"):
                if key in container:
                    codes.append(_strict_code(container[key]))
        if not codes:
            raise ValueError("missing receipt code")
        code = next((value for value in codes if value != 0), 0)
        return code, receipt, False

    def _operation(self, body: dict, *, phase: str) -> dict:
        try:
            if "code" in body:
                outer_code = _strict_code(body["code"])
                if outer_code != 0:
                    self._reject_code(outer_code, phase=phase)
            req = body.get("req_0")
            if not isinstance(req, dict):
                raise ValueError("missing operation receipt")
            code = _strict_code(req.get("code"))
        except (ValueError, TypeError):
            raise ParseChangedError(
                "QQ音乐未返回可核对的操作回执，已停止；请先核对歌单",
                platform=self.platform, phase=phase,
            ) from None
        if code != 0:
            self._reject_code(code, phase=phase)
        return req

    def _reject_code(self, code: int, *, phase: str) -> None:
        if code in (1000, 1001):
            raise AuthRequiredError("需要登录", platform=self.platform, phase=phase)
        if code == 429:
            raise RateLimitedError(
                "QQ音乐请求过于频繁，请稍后重新核对", platform=self.platform, phase=phase,
            )
        raise PlatformRejectedError(
            f"QQ音乐拒绝本次操作（错误码 {code}）", platform=self.platform, phase=phase,
        )

    def _signed_operation(self, client: httpx.Client, payload: dict, *, phase: str) -> dict:
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        sign = ("zza" + "".join(random.choice("0123456789abcdef") for _ in range(10))
                + hashlib.md5((SIGN_SALT + text).encode()).hexdigest())
        body = self._checked_json(
            client, "POST", MUSICU_URL, phase=phase, params={"sign": sign},
            content=text.encode("utf-8"), headers={
                "Content-Type": "application/json", "Origin": "https://i.y.qq.com",
                "Referer": "https://y.qq.com/",
            },
        )
        return self._operation(body, phase=phase)

    def create_playlist(self, name: str, cookie: dict[str, str], *,
                        transport: Optional[httpx.BaseTransport] = None) -> str:
        uin = _qq_uin(cookie)
        if not uin:
            raise AuthRequiredError(
                "登录状态缺少账号信息，请先在账号管理中重新登录",
                platform=self.platform, phase="create",
            )
        data = {
            "loginUin": uin,
            "hostUin": 0,
            "format": "json",
            "inCharset": "utf8",
            "outCharset": "utf8",
            "notice": 0,
            "platform": "yqq",
            "needNewCode": 0,
            "g_tk": 5381,
            "uin": uin,
            "name": name,
            "show": 1,
            "formsender": 1,
            "utf8": 1,
            "qzreferrer": "https://y.qq.com/portal/profile.html#sub=other&tab=create&",
        }
        headers = {
            "Referer": REFERER,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        with self._client(cookie, transport) as client:
            resp = client.post(CREATE_URL, data=data, headers=headers)
        body = response_json(resp, platform=self.platform, phase="create")
        code = _code(body)
        if code == 0:
            dirid = body.get("dirid") or body.get("dissid") or (body.get("data") or {}).get("dirid")
            if not dirid:
                raise ParseChangedError(
                    "创建成功但未返回歌单 ID，接口可能已变化",
                    platform=self.platform, phase="create",
                )
            return str(dirid)
        if code in (1, 1000):
            raise AuthRequiredError(
                "登录状态不可用，请先在账号管理中重新登录",
                platform=self.platform, phase="create",
            )
        if code == 21:
            # 同名歌单已存在：直接复用它继续加歌，避免中断后重跑必须先删歌单
            existing = body.get("dirid") or (body.get("data") or {}).get("dirid")
            if existing:
                return str(existing)
            raise PlatformRejectedError(
                "已存在同名歌单，请在 QQ音乐里删除或换一个名称",
                platform=self.platform, phase="create",
            )
        if code == 429:
            raise RateLimitedError(
                "QQ音乐请求过于频繁，请稍后再试",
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
        uin = _qq_uin(cookie)
        if not uin:
            raise AuthRequiredError(
                "登录状态缺少账号信息，请先在账号管理中重新登录",
                platform=self.platform, phase="add",
            )
        try:
            playlist_id = _positive_id(playlist_id)
        except ValueError:
            raise ParseChangedError("QQ音乐歌单 ID 无效", platform=self.platform, phase="add") from None
        v_song_info = []
        resolved: list[SongInfo] = []
        with self._checked_client(cookie, transport) as client:
            for song in songs:
                numeric_id, song_type = self._resolve_song_ref(client, song)
                if not numeric_id:
                    result.failed.append(
                        (song.song_name or song.song_id, "缺少QQ音乐数字歌曲 ID"))
                    continue
                v_song_info.append({"songType": song_type, "songId": numeric_id})
                resolved.append(song)
            if not v_song_info:
                return result

            payload = {
                "comm": {
                    "g_tk": _g_tk(cookie),
                    "uin": uin,
                    "format": "json",
                    "inCharset": "utf-8",
                    "outCharset": "utf-8",
                    "notice": 0,
                    "platform": "h5",
                    "needNewCode": 1,
                },
                "req_0": {
                    "module": "music.musicasset.PlaylistDetailWrite",
                    "method": "AddSonglist",
                    "param": {
                        "dirId": int(playlist_id) if str(playlist_id).isdigit() else playlist_id,
                        "v_songInfo": v_song_info,
                    },
                },
            }
            # A write can have landed even if its response was lost. Never resend.
            receipt = self._signed_operation(client, payload, phase="add")
            detail = receipt.get("data")
            if isinstance(detail, dict) and "code" in detail:
                try:
                    code = _strict_code(detail["code"])
                except ValueError:
                    raise ParseChangedError(
                        "QQ音乐添加回执无法核对，已停止；请先核对歌单",
                        platform=self.platform, phase="add",
                    ) from None
                if code != 0:
                    self._reject_code(code, phase="add")
        result.added.extend(song.song_id for song in resolved)
        if progress:
            progress(len(resolved), len(songs))
        return result

    def add_songs_ordinary(self, playlist_id: str, songs: list[SongInfo],
                           cookie: dict[str, str], *,
                           transport: Optional[httpx.BaseTransport] = None,
                           progress=None) -> AddSongsResult:
        """Ordinary creation keeps legacy references and receipt variants.

        Verified recovery continues to use add_songs. A lost or malformed write
        receipt is verified against the live playlist before any replay; the
        former ordinary path replayed blindly, which this path does not do.
        """
        result = AddSongsResult()
        if not songs:
            return result
        uin = _qq_uin(cookie)
        if not uin:
            raise AuthRequiredError(
                "登录状态缺少账号信息，请先在账号管理中重新登录",
                platform=self.platform, phase="add",
            )
        try:
            playlist_id = _positive_id(playlist_id)
        except ValueError:
            raise ParseChangedError("QQ音乐歌单 ID 无效", platform=self.platform, phase="add") from None
        resolved: list[SongInfo] = []
        references = []
        with self._client(cookie, transport) as client:
            for song in songs:
                try:
                    numeric_id, song_type = self._resolve_song_ref_ordinary(client, song)
                except (AuthRequiredError, RateLimitedError):
                    raise
                except ParseChangedError:
                    result.failed.append(
                        (song.song_name or song.song_id, "QQ音乐歌曲详情暂时无法读取"))
                    continue
                except Exception:
                    numeric_id, song_type = 0, 0
                if not numeric_id:
                    result.failed.append((song.song_name or song.song_id, "缺少QQ音乐数字歌曲 ID"))
                    continue
                references.append({"songType": song_type, "songId": numeric_id})
                resolved.append(song)
            if not references:
                return result

            pending = list(zip(resolved, references))
            for attempt in range(2):
                payload = {
                    "comm": {
                        "g_tk": _g_tk(cookie), "uin": uin, "format": "json",
                        "inCharset": "utf-8", "outCharset": "utf-8", "notice": 0,
                        "platform": "h5", "needNewCode": 1,
                    },
                    "req_0": {
                        "module": "music.musicasset.PlaylistDetailWrite",
                        "method": "AddSonglist",
                        "param": {"dirId": int(playlist_id),
                                  "v_songInfo": [reference for _, reference in pending]},
                    },
                }
                text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
                sign = ("zza" + "".join(random.choice("0123456789abcdef") for _ in range(10))
                        + hashlib.md5((SIGN_SALT + text).encode()).hexdigest())
                body = None
                try:
                    body = self._ordinary_json(
                        client, "POST", MUSICU_URL, phase="add", params={"sign": sign},
                        content=text.encode("utf-8"), headers={
                            "User-Agent": QQ_UA, "Content-Type": "application/json",
                            "Origin": "https://i.y.qq.com", "Referer": "https://y.qq.com/",
                        },
                    )
                except (AuthRequiredError, RateLimitedError):
                    raise
                except ParseChangedError:
                    body = None
                code = receipt = None
                outer_reject = False
                if body is not None:
                    try:
                        code, receipt, outer_reject = self._ordinary_receipt(body)
                    except (ValueError, TypeError):
                        body = None
                if body is None:
                    # 回执不明：先只读核对歌单，已加入按成功计数，绝不能盲目重放
                    mids = self._ordinary_playlist_mids(
                        playlist_id, cookie, transport=transport)
                    if mids is None:
                        raise ParseChangedError(
                            "QQ音乐响应异常，且无法核对歌单内容，已停止；请先核对歌单，不会自动重试",
                            platform=self.platform, phase="add",
                        )
                    still_pending = []
                    for song, reference in pending:
                        if str(song.song_id or "") in mids:
                            result.added.append(song.song_id)
                        else:
                            still_pending.append((song, reference))
                    pending = still_pending
                    if not pending:
                        break
                    if attempt == 0:
                        time.sleep(0.6)
                        continue
                    result.failed.extend(
                        (song.song_name or song.song_id, "QQ音乐暂时异常，歌曲未加入")
                        for song, _ in pending)
                    pending = []
                    break
                if outer_reject:
                    self._reject_code(code, phase="add")
                if code == 0:
                    result.added.extend(song.song_id for song, _ in pending)
                    pending = []
                    break
                if code in (1000, 1001, 429):
                    self._reject_code(code, phase="add")
                message = _error_message(receipt, "添加歌曲失败")
                result.failed.extend(
                    (song.song_name or song.song_id, message)
                    for song, _ in pending)
                pending = []
                break
        if result.added:
            if progress:
                progress(len(result.added), len(songs))
            return result
        return result

    def _ordinary_playlist_mids(self, playlist_id: str, cookie: dict[str, str], *,
                                transport: Optional[httpx.BaseTransport] = None) -> set[str] | None:
        """只读核对歌单当前 MID 集合；读不到完整结果返回 None，不当作空歌单。"""
        ident = str(playlist_id or "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,19}", ident):
            return None
        tid = ""
        for attempt in range(3):
            try:
                tid = self._tid_of(ident, cookie, transport=transport)
            except Exception:
                tid = ""
            if tid:
                break
            if attempt < 2:
                time.sleep(0.5)
        if not tid:
            return None
        params = {"type": 1, "json": 1, "utf8": 1, "onlysong": 0,
                  "disstid": tid, "format": "json", "g_tk": 5381}
        for attempt in range(3):
            if attempt:
                time.sleep(0.5)
            try:
                with self._client(cookie, transport) as client:
                    with client.stream(
                        "GET", f"{BASE}/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
                        params=params, headers={"Referer": "https://y.qq.com/"},
                    ) as resp:
                        if resp.status_code != 200:
                            continue
                        media_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                        if media_type not in ("application/json", "text/json", "text/plain"):
                            continue
                        encoding = (resp.headers.get("content-encoding") or "identity").strip().lower()
                        if encoding not in ("identity", "gzip", "x-gzip", "deflate"):
                            raise ValueError("unexpected compression")
                        wire = bytearray()
                        for chunk in resp.iter_raw():
                            if len(wire) + len(chunk) > _MAX_RESPONSE_BYTES:
                                raise ValueError("response limit")
                            wire.extend(chunk)
                data = json.loads(_decode_limited(wire, encoding, _MAX_RESPONSE_BYTES),
                                  parse_constant=_invalid_constant)
                if not isinstance(data, dict):
                    continue
                cdlist = data.get("cdlist")
                if not isinstance(cdlist, list) or not cdlist or not isinstance(cdlist[0], dict):
                    continue
                songs = cdlist[0].get("songlist")
                if not isinstance(songs, list):
                    continue
                found = set()
                for song in songs:
                    if not isinstance(song, dict):
                        raise ValueError("invalid song entry")
                    mid = str(song.get("songmid") or song.get("mid") or "").strip()
                    if mid:
                        found.add(mid)
                    numeric = song.get("songid") or song.get("id")
                    if type(numeric) is int and numeric > 0:
                        found.add(str(numeric))
                    elif isinstance(numeric, str) and numeric.isascii() and numeric.isdigit():
                        found.add(numeric)
                return found
            except (httpx.HTTPError, httpx.StreamError, ValueError, TypeError, RecursionError, zlib.error):
                continue
        return None

    def _resolve_song_ref_ordinary(self, client: httpx.Client, song: SongInfo) -> tuple[int, int]:
        numeric_id = self._extra_int(song, "id", "songid", "songId")
        try:
            song_type = _strict_code((song.extra or {}).get("type") or 0)
            if song_type < 0:
                raise ValueError("invalid song type")
        except (ValueError, TypeError):
            song_type = 0
        if numeric_id:
            return int(_positive_id(numeric_id)), song_type
        mid = str(song.song_id or "")
        if not mid:
            return 0, song_type
        if mid.isascii() and mid.isdigit() and len(mid) <= 20:
            return int(_positive_id(int(mid))), song_type
        if not re.fullmatch(r"[A-Za-z0-9]{1,64}", mid):
            return 0, song_type
        data = None
        for attempt in range(3):
            try:
                data = self._ordinary_json(
                    client, "GET", SONG_DETAIL_URL, phase="resolve",
                    params={"songmid": mid, "format": "json"},
                    headers={"Referer": "https://y.qq.com/"},
                )
                break
            except (AuthRequiredError, RateLimitedError):
                raise
            except ParseChangedError:
                if attempt == 2:
                    raise
                time.sleep(0.6)
        if data is None:
            raise ParseChangedError(
                "QQ音乐歌曲详情暂时无法读取，已停止本首", platform=self.platform, phase="resolve")
        if "code" in data and _strict_code(data["code"]) != 0:
            self._reject_code(_strict_code(data["code"]), phase="resolve")
        info = data.get("data") or []
        if isinstance(info, list):
            info = info[0] if info else {}
        if not isinstance(info, dict):
            return 0, song_type
        numeric_id = info.get("id") or info.get("songid") or 0
        song_type = _strict_code(info.get("type") or 0)
        if song_type < 0:
            raise ValueError("invalid song type")
        return (int(_positive_id(numeric_id)) if numeric_id else 0), song_type

    def playlist_snapshot(self, playlist_id: str, cookie: dict[str, str], *,
                          transport: Optional[httpx.BaseTransport] = None) -> dict:
        """Read a complete, stable, owned playlist; never treat read failures as empty.

        QQ's official Web client maps dirid to public id with optype=3 and reads
        uniform_get_Dissinfo pages. The caller must separately bind the returned
        encrypted owner to the verified current identity. No account state is saved.
        """
        try:
            ident = _positive_id(playlist_id)
            if ident == "201":
                raise ValueError("not a created playlist")
            if not cookie or not _qq_uin(cookie):
                raise AuthRequiredError("需要登录", platform=self.platform, phase="read")
            deadline = time.monotonic() + 120.0

            with self._checked_client(cookie, transport) as client:
                def read(param: dict) -> dict:
                    if time.monotonic() > deadline:
                        raise ValueError("snapshot deadline")
                    req = self._signed_operation(client, {
                        "comm": {"g_tk": _g_tk(cookie), "uin": _qq_uin(cookie),
                                 "format": "json", "platform": "h5", "needNewCode": 1},
                        "req_0": {"module": "music.srfDissInfo.aiDissInfo",
                                  "method": "uniform_get_Dissinfo", "param": param},
                    }, phase="read")
                    if time.monotonic() > deadline:
                        raise ValueError("snapshot deadline")
                    data = req.get("data")
                    if not isinstance(data, dict):
                        raise ValueError("missing playlist data")
                    return data

                initial = read({"dirid": int(ident), "optype": 3, "tag": 1,
                                "userinfo": 0, "pic_dpi": 300})
                info = initial.get("dirinfo")
                if not isinstance(info, dict) or _positive_id(info.get("dirid")) != ident:
                    raise ValueError("internal playlist mismatch")
                tid = _positive_id(info.get("id"))

                def full_read() -> tuple[list[str], tuple]:
                    ids, metadata = [], None
                    for offset in range(0, _MAX_SNAPSHOT_SONGS, 100):
                        data = read({"disstid": tid, "userinfo": 1, "tag": 1,
                                     "orderlist": 1, "song_begin": offset, "song_num": 100,
                                     "onlysonglist": 0, "enc_host_uin": ""})
                        if _strict_code(data.get("code")) != 0:
                            raise ValueError("playlist detail rejected")
                        detail = data.get("dirinfo")
                        if (not isinstance(detail, dict)
                                or _positive_id(detail.get("dirid")) != ident
                                or _positive_id(detail.get("id")) != tid):
                            raise ValueError("playlist identity mismatch")
                        owner = detail.get("encrypt_uin")
                        if (not isinstance(owner, str)
                                or not 0 < len(owner) <= 256
                                or any(not 33 <= ord(char) <= 126 for char in owner)
                                or data.get("encrypt_login") != owner
                                or type(detail.get("owndir")) is not int
                                or detail["owndir"] != 1):
                            raise ValueError("playlist ownership unverified")
                        creator = detail.get("creator")
                        if (isinstance(creator, dict) and "encrypt_uin" in creator
                                and creator["encrypt_uin"] != owner):
                            raise ValueError("conflicting owner")
                        name, count = detail.get("title"), data.get("total_song_num")
                        if (not isinstance(name, str) or not name.strip() or len(name) > 1000
                                or any(ord(char) < 32 for char in name)
                                or type(count) is not int or not 0 <= count <= _MAX_SNAPSHOT_SONGS):
                            raise ValueError("invalid playlist metadata")
                        current = (name, owner, count)
                        if metadata is None:
                            metadata = current
                        elif current != metadata:
                            raise ValueError("playlist metadata changed")
                        page = data.get("songlist")
                        if (not isinstance(page, list)
                                or len(page) != min(100, max(0, count - offset))):
                            raise ValueError("incomplete page")
                        for item in page:
                            if isinstance(item, dict) and "songInfo" in item:
                                item = item["songInfo"]
                            if not isinstance(item, dict):
                                raise ValueError("invalid song entry")
                            mid = _song_mid(item)
                            ids.append(mid)
                        if len(set(ids)) != len(ids):
                            raise ValueError("duplicate song MID")
                        if len(ids) == count:
                            if any(data.get(key) is True for key in ("more", "hasMore")):
                                raise ValueError("unexpected remaining songs")
                            return ids, metadata
                    raise ValueError("snapshot limit")

                ids, metadata = full_read()
                # With no revision token, two matching complete passes catch
                # pagination shifts rather than silently accepting a mixed view.
                if full_read() != (ids, metadata):
                    raise ValueError("playlist changed during pagination")
            return {"playlist_id": ident, "name": metadata[0],
                    "owner_encrypted_account_id": metadata[1],
                    "song_ids": ids, "complete": True}
        except (ValueError, TypeError, RecursionError):
            raise ParseChangedError(
                "QQ音乐歌单身份、归属或完整曲目无法确认，恢复已停止",
                platform=self.platform, phase="read",
            ) from None

    def _tid_of(self, playlist_id: str, cookie: dict[str, str],
                transport=None) -> str:
        """dirId → 网页歌单 id（tid）；解析不出返回空串。"""
        uin = _qq_uin(cookie)
        ident = str(playlist_id or "").strip()
        if not uin or not ident:
            return ""
        if not ident.isdigit():
            # 已经是 tid 时直接用，歌词单接口都用 tid
            return ident
        payload = {
            "comm": {
                "g_tk": _g_tk(cookie),
                "uin": uin,
                "format": "json",
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "notice": 0,
                "platform": "h5",
                "needNewCode": 1,
            },
            "req_0": {
                "module": "music.musicasset.PlaylistBaseRead",
                "method": "GetPlaylistByUin",
                "param": {"uin": uin, "sin": 0, "size": 200, "songNumTag": 0},
            },
        }
        headers = {
            "User-Agent": QQ_UA,
            "Content-Type": "application/json",
            "Origin": "https://i.y.qq.com",
            "Referer": "https://y.qq.com/",
        }
        for attempt in range(3):
            text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
            sign = ("zza" + "".join(random.choice("0123456789abcdef") for _ in range(10))
                    + hashlib.md5((SIGN_SALT + text).encode()).hexdigest())
            try:
                with self._client(cookie, transport) as client:
                    resp = client.post(f"{MUSICU_URL}?sign={sign}",
                                       content=text.encode("utf-8"), headers=headers)
                body = response_json(resp, platform=self.platform, phase="url")
                break
            except (httpx.HTTPError, ParseChangedError, ValueError, TypeError, RecursionError):
                if attempt == 2:
                    return ""
                time.sleep(0.5)
        url = _playlist_url_from_account(_musicu_req(body), ident)
        return url.rsplit("/", 1)[-1] if url else ""

    def playlist_song_ids(self, playlist_id: str, cookie: dict[str, str], *,
                          transport: Optional[httpx.BaseTransport] = None) -> set[str]:
        """歌单里已有的歌曲 mid（公开接口，重跑/复用时去重用）。"""
        found = self._ordinary_playlist_mids(playlist_id, cookie, transport=transport)
        return found if found is not None else set()

    def playlist_exists(self, playlist_id: str, cookie: dict[str, str], *,
                        name: str = "",
                        transport: Optional[httpx.BaseTransport] = None) -> bool:
        tid = self._tid_of(playlist_id, cookie, transport)
        if not tid:
            return False
        title = _playlist_title(tid, transport)
        if not title:
            return False
        return not (name and title.strip() != str(name).strip())

    def playlist_exists_ordinary(self, playlist_id: str, cookie: dict[str, str], *,
                                 name: str = "",
                                 transport: Optional[httpx.BaseTransport] = None) -> bool:
        """Reuse only an internal ID resolved through the current account's list."""
        try:
            ident = _positive_id(playlist_id)
            if ident == "201" or not isinstance(name, str) or not name.strip():
                return False
            return self.playlist_exists(ident, cookie, name=name, transport=transport) is True
        except Exception:
            return False

    def playlist_url(self, playlist_id: str, cookie: dict[str, str], *,
                     name: str = "",
                     transport: Optional[httpx.BaseTransport] = None) -> str:
        """dirId → 歌单公开页（真正链接用的是 tid，不是 dirId）。"""
        tid = self._tid_of(playlist_id, cookie, transport)
        if not tid:
            return ""
        # dirId 与网页 id 不是一个体系（201=「我喜欢」），解析后再按歌单名核对一次
        if name:
            title = _playlist_title(tid, transport)
            if title and title.strip() != str(name).strip():
                return ""
        return f"https://y.qq.com/n/ryqq_v2/playlist/{tid}"
    def _resolve_song_ref(self, client: httpx.Client, song: SongInfo) -> tuple[int, int]:
        mid = str(song.song_id or "")
        if not mid:
            return 0, 0
        try:
            if not re.fullmatch(r"[A-Za-z0-9]{1,64}", mid):
                raise ValueError("invalid MID")
            extra = song.extra or {}
            song_type = _strict_code(extra.get("type", 0))
            if song_type < 0:
                raise ValueError("invalid song type")
            for key in ("id", "songid", "songId"):
                if key in extra and extra[key] not in (None, ""):
                    numeric_id = _positive_id(extra[key])
                    cached_mid = _song_mid(extra, optional=True)
                    if cached_mid is not None and cached_mid != mid:
                        raise ValueError("cached song mismatch")
                    return int(numeric_id), song_type
        except (ValueError, TypeError):
            raise ParseChangedError("QQ音乐歌曲引用无效，已停止添加",
                                    platform=self.platform, phase="resolve") from None
        data = self._checked_json(
            client, "GET", SONG_DETAIL_URL, phase="resolve",
            params={"songmid": mid, "format": "json"},
            headers={"Referer": "https://y.qq.com/"},
        )
        try:
            code = _strict_code(data.get("code"))
        except ValueError:
            raise ParseChangedError("QQ音乐歌曲响应无法核对",
                                    platform=self.platform, phase="resolve") from None
        if code != 0:
            self._reject_code(code, phase="resolve")
        info = data.get("data") or []
        if isinstance(info, list):
            info = info[0] if len(info) == 1 else {}
        try:
            if not isinstance(info, dict) or _song_mid(info) != mid:
                raise ValueError("song identity mismatch")
            numeric_id = _positive_id(info.get("id") or info.get("songid"))
            song_type = _strict_code(info.get("type", 0))
            if song_type < 0:
                raise ValueError("invalid song type")
            return int(numeric_id), song_type
        except (ValueError, TypeError):
            raise ParseChangedError(
                "QQ音乐歌曲身份无法核对，已停止添加",
                platform=self.platform, phase="resolve",
            ) from None


def _song_mid(info: dict, *, optional: bool = False) -> str | None:
    values = [info[key] for key in ("mid", "songmid")
              if key in info and info[key] not in (None, "")]
    if not values and optional:
        return None
    if (not values
            or any(not isinstance(value, str)
                   or not re.fullmatch(r"[A-Za-z0-9]{1,64}", value) for value in values)
            or any(value != values[0] for value in values)):
        raise ValueError("invalid or conflicting song MID")
    return values[0]


def _strict_code(value) -> int:
    if type(value) is int and -(2 ** 31) <= value < 2 ** 31:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,10}", value):
        number = int(value)
        if -(2 ** 31) <= number < 2 ** 31:
            return number
    raise ValueError("invalid result code")


def _positive_id(value) -> str:
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        return value
    raise ValueError("invalid numeric id")


def _unique_object(pairs) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response field")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def _decode_limited(wire, encoding: str, maximum: int) -> bytes:
    """有界解压普通回执正文；压缩流与解压结果都不得超过上限。"""
    raw = bytes(wire)
    if encoding == "identity":
        if len(raw) > maximum:
            raise ValueError("response limit")
        return raw
    if encoding in ("gzip", "x-gzip"):
        wbits = 16 + zlib.MAX_WBITS
    else:
        wbits = zlib.MAX_WBITS
    try:
        decoded = _inflate_limited(raw, wbits, maximum)
    except zlib.error:
        if encoding != "deflate":
            raise
        decoded = _inflate_limited(raw, -zlib.MAX_WBITS, maximum)
    return decoded


def _inflate_limited(raw: bytes, wbits: int, maximum: int) -> bytes:
    decoder = zlib.decompressobj(wbits)
    out = decoder.decompress(raw, maximum + 1)
    if len(out) > maximum or decoder.unconsumed_tail:
        raise ValueError("response limit")
    tail = decoder.flush(maximum + 1 - len(out))
    if len(out) + len(tail) > maximum:
        raise ValueError("response limit")
    if not decoder.eof or decoder.unused_data:
        raise ValueError("incomplete compressed response")
    return out + tail


def _playlist_url_from_account(req: dict, dirid: str) -> str:
    """GetPlaylistByUin 回执（已拆到 req_0）→ 歌单页链接（tid 才是网页用的 id）。"""
    try:
        code = int((req or {}).get("code", 0))
    except (TypeError, ValueError):
        code = 0
    if code != 0:
        return ""
    for item in (req.get("data") or {}).get("v_playlist") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("dirId") or item.get("dirid") or "") == str(dirid):
            tid = str(item.get("tid") or item.get("dissid") or "").strip()
            if tid:
                return f"https://y.qq.com/n/ryqq_v2/playlist/{tid}"
    return ""


def _playlist_title(tid: str, transport=None) -> str:
    """网页歌单 id → 歌单名（用于核对 dirId 解析是否命中目标歌单）。"""
    if not tid:
        return ""
    params = {"type": 1, "json": 1, "utf8": 1, "onlysong": 0,
              "disstid": tid, "format": "json", "g_tk": 5381}
    for attempt in range(3):
        try:
            with httpx.Client(timeout=10.0, follow_redirects=True,
                              transport=transport,
                              headers={"User-Agent": QQ_UA,
                                       "Referer": "https://y.qq.com/"}) as client:
                resp = client.get(f"{BASE}/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg",
                                  params=params)
            data = resp.json()
            cdlist = data.get("cdlist") or []
            first = cdlist[0] if cdlist and isinstance(cdlist[0], dict) else {}
            title = str(first.get("dissname") or "").strip()
            if title:
                return title
        except Exception:  # noqa: BLE001 - 拿不到名字时不影响已解析出的链接
            pass
        if attempt < 2:
            time.sleep(0.5)
    return ""


def _musicu_req(body: dict) -> dict:
    if isinstance(body, list):
        body = body[0] if body else {}
    if not isinstance(body, dict):
        return {}
    req = body.get("req_0") or body.get("req_1")
    return req if isinstance(req, dict) else body


def _code(body: dict) -> int:
    try:
        return int(body.get("code", -1))
    except (TypeError, ValueError):
        return -1


def _error_message(body: dict, fallback: str) -> str:
    code = safe_error_code(body.get("subcode") or body.get("code"))
    return f"{fallback}（错误码 {code}）"

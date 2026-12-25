"""
======================================================================
  网易云音乐 (music.163.com) 抓取器
  API: music.163.com/api  |  数据: 搜索+46字段详情+歌词+专辑+播放直链+全extra
======================================================================
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

import httpx

from ..base_scraper import BaseScraper
from ..models import SongInfo, AlbumInfo, FileInfo, MVInfo, PayInfo
from ..metadata import duration_fields, fields
from ..utils import get_client, make_headers, safe_json

_API_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_API_STATIC_ROUTES = frozenset({
    ("GET", ""),
    ("GET", "/"),
    ("POST", "/api/search/get"),
    ("POST", "/api/cloudsearch/pc"),
    ("GET", "/api/song/detail"),
    ("GET", "/api/song/lyric"),
})


class NeteaseRequestError(RuntimeError):
    """网易云请求越界或响应不符合传输安全限制。"""


def _request_bounded(client, method: str, url: str, **kwargs):
    """在抓取器传输边界校验网易云目标、重定向和响应体预算。"""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError):
        raise NeteaseRequestError("网易云请求目标无效") from None
    method = str(method or "").upper()
    path = parsed.path
    route_ok = (method, path) in _API_STATIC_ROUTES
    if method == "GET" and re.fullmatch(r"/api/v1/album/[1-9][0-9]{0,19}", path):
        route_ok = not parsed.query and not kwargs.get("params")
    if (method not in {"GET", "POST"} or parsed.scheme.lower() != "https"
            or (parsed.hostname or "").lower() != "music.163.com"
            or port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.fragment or not route_ok
            or any(key in kwargs for key in ("follow_redirects", "timeout", "verify",
                                              "stream", "proxies"))):
        raise NeteaseRequestError("网易云请求目标或参数不受支持")

    try:
        with client.stream(method, url, follow_redirects=False, **kwargs) as response:
            if 300 <= response.status_code < 400:
                raise NeteaseRequestError("网易云返回重定向，已拒绝继续请求")
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if declared is not None:
                declared = declared.strip()
                if (not declared.isascii() or not declared.isdecimal()
                        or int(declared) > _API_MAX_RESPONSE_BYTES):
                    raise NeteaseRequestError("网易云响应超过安全大小限制")
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if not chunk:
                    continue
                if len(body) + len(chunk) > _API_MAX_RESPONSE_BYTES:
                    raise NeteaseRequestError("网易云响应超过安全大小限制")
                body.extend(chunk)
            response._content = bytes(body)
        return response
    except NeteaseRequestError:
        raise
    except httpx.HTTPError as exc:
        from ..metadata_http import active, error_code
        if active():
            from ..complete_transport import MetadataHTTPError
            raise MetadataHTTPError(error_code(exc)) from None
        raise NeteaseRequestError("网易云网络请求失败") from None


class NeteaseScraper(BaseScraper):
    platform = "netease"
    platform_name = "网易云音乐"

    BASE = "https://music.163.com"
    SEARCH_URL = f"{BASE}/api/cloudsearch/pc"
    SONG_URL   = f"{BASE}/api/song/detail"
    LYRIC_URL  = f"{BASE}/api/song/lyric"
    ALBUM_URL  = f"{BASE}/api/v1/album"

    # ------------------------------------------------------------------
    def _init_cookies(self, client) -> None:
        try:
            _request_bounded(client, "GET", self.BASE, headers=make_headers())
        except Exception:
            pass

    # ------------------------------------------------------------------
    def search_song(self, keyword: str, page: int = 1, limit: int = 10) -> list[SongInfo]:
        """网易云搜索的 duration 与 dt 均为毫秒，包括不足十秒的曲目。"""
        offset = (page - 1) * limit
        params = {"s": keyword, "type": 1, "offset": offset, "limit": limit}
        headers = make_headers(referer=f"{self.BASE}/search/", extra={"X-Requested-With": "XMLHttpRequest"})
        with get_client() as client:
            self._init_cookies(client)
            resp = _request_bounded(client, "POST", f"{self.BASE}/api/search/get",
                                    data=params, headers=headers)
        data = safe_json(resp.text)
        if not data or data.get("code") != 200:
            return []

        songs = self._search_rows(data.get("result", {}).get("songs") or [], self._parse_search_item,
                                  id_pattern=r"[1-9][0-9]{0,19}")
        self._fill_covers(songs)
        return songs

    def _parse_search_item(self, row: dict) -> SongInfo:
        item = fields(row)
        al = fields(item.get("album") or item.get("al"))
        ar = item.get("artists", []) or item.get("ar", [])
        ar0 = fields(ar[0]) if ar else {}
        song_name = item.get("name", "")

        return SongInfo(
            song_id=str(item.get("id", "")),
            song_name=song_name,
            title=song_name,
            alias=item.get("alias") or item.get("alia") or [],
            singer=_join_ar(ar),
            singer_id=str(ar0.get("id", "")),
            album_name=al.get("name", ""),
            album_id=str(al.get("id", "")),
            **duration_fields(item.get("duration") or item.get("dt"), in_ms=True),
            language=_detect_lang(song_name),
            cover_url=al.get("picUrl", "") or _cover_url(al.get("id")),
            mv=MVInfo(id=str(item.get("mvid", ""))),
            pay=PayInfo(fee=item.get("fee", 0)),
            popularity=float(item.get("pop", item.get("popularity", 0))),
            publish_time=al.get("publishTime", 0),
            release_date=_ts2date(al.get("publishTime", 0)),
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"https://music.163.com/song?id={item.get('id', '')}",
            extra=_remainder(item, "id name alias artists album mvid fee pop"),
        )

    def _fill_covers(self, songs) -> None:
        """搜索接口不带封面：按 ID 批量补一次 song/detail 的 al.picUrl。"""
        need = [s for s in songs if not s.cover_url and s.song_id]
        if not need:
            return
        params = {"ids": "[" + ",".join(s.song_id for s in need) + "]"}
        headers = make_headers(referer=f"{self.BASE}/",
                               extra={"X-Requested-With": "XMLHttpRequest"})
        try:
            with get_client() as client:
                self._init_cookies(client)
                resp = _request_bounded(client, "GET", self.SONG_URL,
                                        params=params, headers=headers)
            data = safe_json(resp.text) or {}
            covers = {
                str(item.get("id", "")): (
                    (item.get("al") or item.get("album") or {}).get("picUrl") or "")
                for item in data.get("songs", [])
            }
            for song in need:
                song.cover_url = covers.get(song.song_id, "") or song.cover_url
        except Exception:
            pass

    # ------------------------------------------------------------------
    def get_song_detail(self, song_id: str) -> Optional[SongInfo]:
        params = {"ids": f"[{song_id}]"}
        headers = make_headers(referer=f"{self.BASE}/", extra={"X-Requested-With": "XMLHttpRequest"})
        try:
            with get_client() as client:
                self._init_cookies(client)
                resp = _request_bounded(client, "GET", self.SONG_URL,
                                        params=params, headers=headers)
        except Exception as exc:
            return self._lyrics_only(song_id, self._get_lyrics, exc)
        data = safe_json(resp.text)
        if not data or data.get("code") != 200:
            return None

        songs = data.get("songs", [])
        if not songs:
            return None
        item = next((s for s in songs if isinstance(s, dict)
                     and str(s.get("id")) == str(song_id)), None)
        if not item:
            return None

        item = fields(item)
        al = fields(item.get("al") or item.get("album"))
        ar = item.get("ar", []) or item.get("artists", [])
        ar0 = fields(ar[0]) if ar else {}
        song_name = item.get("name", "")
        warnings = []
        try:
            lyrics = self._get_lyrics(song_id)
        except Exception:
            # 歌词请求独立于详情，失败时保留已核对的歌曲元数据。
            lyrics = ""
            warnings.append("歌词获取失败，歌曲详情仍可用")

        # 各音质文件
        files = []
        for qkey, qlabel in [("lMusic","128kbps"),("mMusic","192kbps"),("hMusic","320kbps"),("sqMusic","FLAC"),("hrMusic","Hi-Res")]:
            mobj = fields(item.get(qkey))
            if mobj and mobj.get("size"):
                files.append(FileInfo(
                    quality=qlabel, size=mobj.get("size", 0),
                    extension=mobj.get("extension", ""),
                    bitrate=mobj.get("bitrate", 0), sr=mobj.get("sr", 0),
                ))


        return SongInfo(
            song_id=str(item.get("id", song_id)),
            song_name=song_name,
            title=song_name,
            alias=item.get("alias") or item.get("alia") or [],
            singer=_join_ar(ar),
            singer_id=str(ar0.get("id", "")),
            album_name=al.get("name", ""),
            album_id=str(al.get("id", "")),
            track_no=item.get("no", item.get("position", 0)),
            disc_no=str(item.get("disc", item.get("cd", ""))),
            **duration_fields(item.get("dt") or item.get("duration"), in_ms=True),
            lyrics=lyrics,
            fetch_warnings=warnings,
            cover_url=al.get("picUrl", "") or _cover_url(al.get("id")),
            mv=MVInfo(id=str(item.get("mvid", "")), vid=item.get("mv", {}).get("vid", "") if isinstance(item.get("mv"), dict) else ""),
            files=files,
            pay=PayInfo(fee=item.get("fee", 0)),
            release_date=_ts2date(item.get("publishTime", al.get("publishTime", 0))),
            publish_time=item.get("publishTime", al.get("publishTime", 0)),
            popularity=item.get("pop", item.get("popularity", 0.0)),
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"https://music.163.com/song?id={item.get('id', '')}",
            extra=_remainder(item, "id name alias no position disc cd ar artists al album fee mvid mv pop popularity hMusic mMusic lMusic sqMusic hrMusic bMusic publishTime"),
        )

    # ------------------------------------------------------------------
    def _get_lyrics(self, song_id: str) -> str:
        params = {"id": song_id, "lv": -1}
        headers = make_headers(referer=f"{self.BASE}/", extra={"X-Requested-With": "XMLHttpRequest"})
        with get_client() as client:
            self._init_cookies(client)
            resp = _request_bounded(client, "GET", self.LYRIC_URL,
                                    params=params, headers=headers)
        data = safe_json(resp.text)
        if not isinstance(data, dict) or data.get("code") != 200:
            raise NeteaseRequestError("歌词接口未返回有效数据")
        lrc = data.get("lrc") or ""
        lyrics = lrc.get("lyric") or "" if isinstance(lrc, dict) else lrc
        if not isinstance(lyrics, str):
            raise NeteaseRequestError("歌词格式无法识别")
        return lyrics

    # ------------------------------------------------------------------
    def get_album(self, album_id: str, *, max_songs: int | None = None) -> Optional[AlbumInfo]:
        album_id = str(album_id)
        if not re.fullmatch(r"[1-9][0-9]{0,19}", album_id):
            raise NeteaseRequestError("网易云专辑 ID 无效")
        headers = make_headers(referer=f"{self.BASE}/", extra={"X-Requested-With": "XMLHttpRequest"})
        with get_client() as client:
            resp = _request_bounded(client, "GET", f"{self.ALBUM_URL}/{album_id}",
                                    headers=headers)
        data = safe_json(resp.text)
        if not data or data.get("code") != 200:
            return None

        ad = fields(data.get("album"))
        if str(ad.get("id")) != album_id:
            return None
        songs_data = data.get("songs") or ad.get("songs") or []
        if not isinstance(songs_data, list):
            raise NeteaseRequestError("网易云专辑曲目格式无效")
        ar = ad.get("artists", []) or ad.get("ar", [])
        ar0 = fields(ar[0]) if ar else {}
        album_name = ad.get("name", "")

        album_songs = []
        for row in songs_data[:max_songs]:
            item = fields(row)
            if not item.get("id"):
                continue
            item_ar = item.get("ar", []) or item.get("artists", [])
            album_songs.append(SongInfo(
                song_id=str(item.get("id", "")),
                song_name=item.get("name", ""),
                singer=_join_ar(item_ar),
                album_name=album_name,
                album_id=album_id,
                **duration_fields(item.get("dt") or item.get("duration"), in_ms=True),
                track_no=item.get("no", item.get("position", 0)),
                platform=self.platform,
                platform_name=self.platform_name,
                cover_url=ad.get("picUrl", ""),
                url=f"https://music.163.com/song?id={item['id']}",
                extra=_remainder(item, "id name no position ar artists"),
            ))

        pub_time = ad.get("publishTime", 0)
        album_type = ad.get("type", ad.get("subType", ""))
        type_map = {"专辑": "录音室专辑", "EP": "EP", "Single": "单曲", "Live": "现场专辑"}
        album_type = type_map.get(album_type, album_type)

        return AlbumInfo(
            album_id=album_id,
            album_name=album_name,
            title=album_name,
            singer=_join_ar(ar),
            singer_id=str(ar0.get("id", "")),
            release_date=_ts2date(pub_time),
            publish_time=pub_time,
            description=ad.get("description") or ad.get("desc") or ad.get("briefDesc") or "",
            album_type=album_type,
            language=_detect_lang(album_name),
            company=ad.get("company") or "",
            cover_url=ad.get("picUrl", "") or _cover_url(album_id),
            song_count=ad.get("size", len(songs_data)),
            songs=album_songs,
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"https://music.163.com/album?id={album_id}",
            extra=_remainder(ad, "name id type subType size picUrl publishTime description company artists ar songs desc"),
        )

    # ------------------------------------------------------------------
    @staticmethod
    def extract_song_id(text: str) -> str:
        """从完整歌曲链接解析网易云歌曲 ID。"""
        value = (text or "").strip()
        if not value:
            return ""
        if value.isdigit():
            return value
        if not re.search(r"/song(?:/|#|$|\?)", value):
            return ""
        match = re.search(r"[?&]id=(\d+)", value) or re.search(r"/song/(\d+)", value)
        return match.group(1) if match else ""

    # ------------------------------------------------------------------
    def get_play_url(self, song_id: str) -> str:
        return f"https://music.163.com/song/media/outer/url?id={song_id}.mp3"

    # ------------------------------------------------------------------
    def search_by_album(self, singer: str, album_name: str, limit: int = 20) -> list[SongInfo]:
        """网易云专辑搜索：先用原生专辑API(type=10)，再用歌曲搜索+筛选"""
        # 方式1: 原生专辑搜索
        params = {"s": f"{singer} {album_name}", "type": 10, "offset": 0, "limit": limit, "sub": "false"}
        headers = make_headers(referer=f"{self.BASE}/search/", extra={"X-Requested-With": "XMLHttpRequest"})
        with get_client() as client:
            self._init_cookies(client)
            resp = _request_bounded(client, "POST", self.SEARCH_URL,
                                    data=params, headers=headers)
        data = safe_json(resp.text)
        if data and data.get("code") == 200:
            for alb in data.get("result", {}).get("albums", []):
                al_name = alb.get("name", "")
                al_artist = (alb.get("artist") or {}).get("name", "")
                if _match_album(al_name, album_name) and _match_artist(al_artist, singer):
                    # 获取专辑歌曲
                    al_id = str(alb.get("id", ""))
                    album = self.get_album(al_id)
                    if album and album.songs:
                        return album.songs
        # 方式2: 歌曲搜索+筛选（fallback）
        return super().search_by_album(singer, album_name, limit)


# ------------------------------------------------------------------

def _join_ar(artists: list) -> str:
    if not artists: return ""
    return " / ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name"))


def _cover_url(album_id) -> str:
    # 图床路径是加密文件名而非专辑 ID，用 ID 拼直链必 404；留空由上层用接口返回的 picUrl
    return ""


def _detect_lang(name: str) -> str:
    if not name: return ""
    if re.search(r'[\u4e00-\u9fff]', name): return "国语"
    if re.search(r'[\u3040-\u309f\u30a0-\u30ff]', name): return "日语"
    if re.search(r'[\uac00-\ud7af]', name): return "韩语"
    return "外语"


def _ts2date(ts: int) -> str:
    if not ts or ts <= 0: return ""
    try: return datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
    except: return str(ts)


def _remainder(obj: dict, exclude: str) -> dict:
    skip = set(exclude.split())
    return {k: v for k, v in obj.items() if k not in skip}


def _match_album(found: str, target: str) -> bool:
    f, t = found.strip().lower(), target.strip().lower()
    if not f or not t:
        return False
    return t == f or t in f or (len(f) >= max(3, len(t) * 0.6) and f in t)


def _match_artist(found: str, target: str) -> bool:
    f, t = found.strip().lower(), target.strip().lower()
    if not f or not t:
        return True
    return t == f or t in f or f in t

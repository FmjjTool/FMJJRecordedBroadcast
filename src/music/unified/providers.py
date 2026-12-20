"""五平台 provider 适配（L3，Qt-free）。

复用现有 ``music.scrapers`` 抓取器、``netease`` 专用接口与
``music.downloader`` 的下载直链通道，统一返回 ``music.models`` 领域对象与
本包 DTO；不直接读写凭据文件、不依赖 Qt、不落盘媒体。
"""
from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from ..downloader import normalize_quality, resolve_download_url as _resolve_download_url
from ..models import AlbumInfo, PlaylistInfo, SongInfo
from ..scrapers.fivesing import FiveSingScraper
from ..scrapers.kugou import KugouScraper
from ..scrapers.kuwo import KuwoScraper
from ..scrapers.netease import NeteaseScraper
from ..scrapers.qq_music import QQMusicScraper
from ..utils import parse_duration
from . import _validation as _v
from .capabilities import PLATFORM_NAMES
from .errors import UnifiedMusicError
from .models import ResolvedMedia

_UNSUPPORTED_ALBUM = "该平台暂不支持专辑解析或专辑搜索"
_UNSUPPORTED_TOPLIST = "该平台暂不支持歌曲榜单"

_DOWNLOAD_ERROR_MARKERS = (
    ("登录", "auth_required"),
    ("权限", "auth_required"),
    ("授权", "auth_required"),
    ("音质", "unsupported"),
    ("无效", "invalid_input"),
    ("变化", "parse_changed"),
    ("频繁", "rate_limited"),
    ("拒绝", "blocked"),
    ("失败", "network_error"),
)


def detect_platform(text: str) -> str:
    """从分享链接识别平台；纯 ID 或无法识别时返回空串。"""
    if type(text) is not str:
        return ""
    value = text.strip().lower()
    if not value:
        return ""
    if "5sing.kugou.com" in value or "5sing.com" in value:
        return "5sing"
    if "y.qq.com" in value or "qq.com" in value:
        return "qq"
    if "music.163.com" in value:
        return "netease"
    if "kugou.com" in value:
        return "kugou"
    if "kuwo.cn" in value:
        return "kuwo"
    return ""


def _download_error(message: str) -> UnifiedMusicError:
    """把既有通道的本地固定错误文案归类为统一错误码（不匹配远程文本）。"""
    text = message if isinstance(message, str) else ""
    for marker, code in _DOWNLOAD_ERROR_MARKERS:
        if marker in text:
            return UnifiedMusicError(code)
    return UnifiedMusicError("unsupported")


class _ScraperProvider:
    """现有五平台抓取器的统一包装（QQ / 酷狗 / 酷我 / 5sing 共用）。"""

    platform = ""
    platform_name = ""
    scraper_cls = None
    album_supported = True
    toplist_supported = True

    def __init__(self):
        self._scraper = self.scraper_cls()

    # ---- 输入解析（可被平台子类覆写） ----
    def extract_song_id(self, text: str) -> str:
        try:
            return self._scraper.extract_song_id(text) or ""
        except NotImplementedError:
            return ""
        except Exception:
            raise UnifiedMusicError("network_error") from None

    def extract_playlist_id(self, text: str) -> str:
        try:
            return self._scraper.extract_playlist_id(text) or ""
        except NotImplementedError:
            return ""
        except Exception:
            raise UnifiedMusicError("network_error") from None

    def extract_album_id(self, text: str) -> str:
        try:
            return self._scraper.extract_album_id(text) or ""
        except NotImplementedError:
            return ""
        except Exception:
            raise UnifiedMusicError("network_error") from None

    # ---- 统一能力 ----
    def search_songs(self, keyword: str, page: int = 1, limit: int = 10) -> list[SongInfo]:
        kw = _v.keyword(keyword)
        page = _v.page(page)
        limit = _v.search_limit(limit)
        try:
            songs = self._scraper.search_song(kw, page=page, limit=limit)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        return [song for song in (songs or []) if isinstance(song, SongInfo)]

    def get_song(self, song_id: str) -> SongInfo:
        sid = _v.song_id(self.platform, song_id)
        try:
            detail = self._scraper.get_song_detail(sid)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        if not isinstance(detail, SongInfo):
            raise UnifiedMusicError("not_found")
        if not detail.platform:
            detail.platform = self.platform
        if not detail.platform_name:
            detail.platform_name = self.platform_name
        return detail

    def parse_song(self, text: str) -> SongInfo:
        value = _v.text(text, label="歌曲链接或 ID")
        sid = self.extract_song_id(value)
        if not sid:
            raise UnifiedMusicError("invalid_input", "请输入正确的歌曲链接或 ID")
        return self.get_song(sid)

    def get_lyric(self, song_id: str) -> str:
        return self.get_song(song_id).lyrics or ""

    def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        pid = _v.playlist_id(self.platform, playlist_id)
        try:
            result = self._scraper.get_playlist(pid)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        if not isinstance(result, PlaylistInfo):
            raise UnifiedMusicError("not_found")
        return result

    def parse_playlist(self, text: str) -> PlaylistInfo:
        value = _v.text(text, label="歌单链接或 ID")
        pid = self.extract_playlist_id(value)
        if not pid:
            raise UnifiedMusicError("invalid_input", "请输入正确的歌单链接或 ID")
        return self.get_playlist(pid)

    def get_album(self, album_id: str) -> AlbumInfo:
        if not self.album_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_ALBUM)
        aid = _v.album_id(self.platform, album_id)
        try:
            result = self._scraper.get_album(aid)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        if not isinstance(result, AlbumInfo):
            raise UnifiedMusicError("not_found")
        return result

    def parse_album(self, text: str) -> AlbumInfo:
        if not self.album_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_ALBUM)
        value = _v.text(text, label="专辑链接或 ID")
        aid = self.extract_album_id(value)
        if not aid:
            raise UnifiedMusicError("invalid_input", "请输入正确的专辑链接或 ID")
        return self.get_album(aid)

    def search_albums(self, keyword: str, limit: int = 30) -> list[AlbumInfo]:
        if not self.album_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_ALBUM)
        kw = _v.keyword(keyword)
        limit = _v.album_limit(limit)
        try:
            rows = self._scraper.search_album(kw, limit)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        return [row for row in (rows or []) if isinstance(row, AlbumInfo)]

    def resolve_download_url(self, song: SongInfo, quality: str = "highest") -> ResolvedMedia:
        if not isinstance(song, SongInfo):
            raise UnifiedMusicError("invalid_input", "歌曲参数无效")
        if song.platform != self.platform:
            raise UnifiedMusicError("invalid_input", "歌曲平台不匹配")
        _v.song_id(self.platform, song.song_id)
        if type(quality) is not str:
            raise UnifiedMusicError("invalid_input", "音质参数无效")
        try:
            got = _resolve_download_url(song, quality)
        except UnifiedMusicError:
            raise
        except Exception:
            raise UnifiedMusicError("network_error") from None
        if got.error:
            raise _download_error(got.error)
        return ResolvedMedia(
            url=got.url, ext=got.ext, quality=got.quality, is_preview=got.is_preview,
            via_platform=got.via_platform, referer=got.referer)

    def get_toplists(self):
        if not self.toplist_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_TOPLIST)
        from .. import toplist
        try:
            return list(toplist.get_toplists(self.platform))
        except toplist.TopListError as exc:
            raise UnifiedMusicError(exc.code) from None

    def get_toplist_songs(self, toplist_id: str, limit: int = 50) -> list[SongInfo]:
        if not self.toplist_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_TOPLIST)
        from .. import toplist
        try:
            return list(toplist.get_toplist_songs(self.platform, toplist_id, limit=limit))
        except toplist.TopListError as exc:
            raise UnifiedMusicError(exc.code) from None

    def get_hot_songs(self, limit: int = 50) -> list[SongInfo]:
        if not self.toplist_supported:
            raise UnifiedMusicError("unsupported", _UNSUPPORTED_TOPLIST)
        from .. import toplist
        try:
            return list(toplist.get_hot_songs(self.platform, limit=limit))
        except toplist.TopListError as exc:
            raise UnifiedMusicError(exc.code) from None


class QQMusicProvider(_ScraperProvider):
    platform = "qq"
    platform_name = PLATFORM_NAMES["qq"]
    scraper_cls = QQMusicScraper


class KugouProvider(_ScraperProvider):
    platform = "kugou"
    platform_name = PLATFORM_NAMES["kugou"]
    scraper_cls = KugouScraper

    def parse_song(self, text: str) -> SongInfo:
        """酷狗支持 mixsong 短链：先取一次页面解析 hash 与附加元数据。"""
        value = _v.text(text, label="歌曲链接或 ID")
        sid = KugouScraper.extract_song_id(value)
        extra: dict = {}
        if not sid and re.search(r"/mixsong/[A-Za-z0-9]+\.html", value):
            try:
                info = self._scraper.resolve_link_ids(value)
            except Exception:
                raise UnifiedMusicError("network_error") from None
            if isinstance(info, dict):
                raw = info.get("song_id")
                if isinstance(raw, str) and re.fullmatch(r"[a-fA-F0-9]{32}", raw):
                    sid = raw
                    raw_extra = info.get("extra")
                    if isinstance(raw_extra, dict):
                        for key, item in raw_extra.items():
                            if (isinstance(key, str) and len(key) <= 64
                                    and isinstance(item, (str, int)) and not isinstance(item, bool)):
                                extra[key] = item
        if not sid:
            raise UnifiedMusicError("invalid_input", "请输入正确的歌曲链接或 ID")
        song = self.get_song(sid)
        for key, item in extra.items():
            song.extra.setdefault(key, item)
        return song


class KuwoProvider(_ScraperProvider):
    platform = "kuwo"
    platform_name = PLATFORM_NAMES["kuwo"]
    scraper_cls = KuwoScraper


class FiveSingProvider(_ScraperProvider):
    platform = "5sing"
    platform_name = PLATFORM_NAMES["5sing"]
    scraper_cls = FiveSingScraper
    album_supported = False
    toplist_supported = False

    def parse_song(self, text: str) -> SongInfo:
        """5sing 分享链接 /m/detail/<hash>.html 由本层补齐解析。"""
        value = _v.text(text, label="歌曲链接或 ID")
        sid = self.extract_song_id(value)
        if not sid:
            match = re.search(r"5sing\.kugou\.com/(?:m/)?detail/([a-fA-F0-9]{32})\.html", value)
            if match:
                sid = match.group(1)
        if not sid:
            raise UnifiedMusicError("invalid_input", "请输入正确的歌曲链接或 ID")
        return self.get_song(sid)


# ---------------------------------------------------------------------------
# 网易云：搜索/单曲/专辑走现有 NeteaseScraper；歌单、专辑搜索与歌曲地址走
# 现有 netease 接口（通过统一管理层只读获取当前登录态，游客同样可用）。


class _NeteaseAPI:
    """现有网易云接口的薄封装；隔离测试可整体替换为假实现。"""

    def playlist_detail(self, playlist_id: str, cookies: dict) -> dict:
        from netease import playlist_detail
        return playlist_detail(int(playlist_id), cookies)

    def album_detail(self, album_id: str, cookies: dict) -> dict:
        from netease import album_detail
        return album_detail(int(album_id), cookies)

    def search_album(self, keyword: str, cookies: dict, limit: int) -> list:
        from netease import search_album
        return search_album(keyword, cookies, limit)

    def song_url(self, song_id: str, level: str, cookies: dict) -> dict:
        from netease import url_v1
        return url_v1(int(song_id), level, cookies)


def _default_netease_cookie() -> str:
    from auth import get_netease_cookie
    return get_netease_cookie()


_NETEASE_LEVELS = {
    "highest": "jymaster",
    "flac": "lossless",
    "320k": "exhigh",
    "192k": "exhigh",
    "128k": "standard",
}


def _api_error(exc) -> UnifiedMusicError:
    if not hasattr(exc, "error_code"):
        return UnifiedMusicError("network_error")
    if getattr(exc, "error_code", "") == "network":
        return UnifiedMusicError("network_error")
    return UnifiedMusicError("blocked")


def _singer_text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        name = value.get("name")
        return name.strip() if isinstance(name, str) else ""
    if isinstance(value, list):
        names = []
        for row in value[:20]:
            if isinstance(row, dict):
                name = row.get("name")
                if isinstance(name, str) and name.strip():
                    names.append(name.strip())
            elif isinstance(row, str) and row.strip():
                names.append(row.strip())
        return "/".join(names)
    return ""


def _netease_route_id(kind: str, value: str) -> str:
    """解析网易云歌单 / 专辑链接或纯数字 ID；不接受其它主机与结构。"""
    if value.isdigit():
        ident = value
    elif value.startswith(("https://", "http://")):
        try:
            parts = urlsplit(value)
            if (parts.username is not None or parts.password is not None
                    or (parts.hostname or "").lower() != "music.163.com"
                    or parts.port not in (None, 80 if parts.scheme == "http" else 443)):
                raise ValueError
            route = urlsplit(parts.fragment) if parts.fragment.startswith("/") else parts
            if route.path.rstrip("/") == f"/{kind}":
                ident = (parse_qs(route.query, max_num_fields=16).get("id") or [""])[0]
            else:
                match = re.fullmatch(rf"/{kind}/([0-9]{{1,20}})/?", route.path)
                ident = match.group(1) if match else ""
        except ValueError:
            ident = ""
        if not ident:
            raise UnifiedMusicError("invalid_input", "请输入所选模式的正确链接或 ID")
    else:
        raise UnifiedMusicError("invalid_input", "请输入所选模式的正确链接或 ID")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", ident) or int(ident) > 2**63 - 1:
        raise UnifiedMusicError("invalid_input", "请输入所选模式的正确链接或 ID")
    return ident


def _netease_playlist(data, playlist_id: str) -> PlaylistInfo:
    if not isinstance(data, dict):
        raise UnifiedMusicError("parse_changed")
    raw_name = data.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise UnifiedMusicError("parse_changed")
    name = (raw_name or "").strip()
    tracks = data.get("tracks")
    if tracks is None:
        tracks = []
    if not isinstance(tracks, list) or len(tracks) > 10000:
        raise UnifiedMusicError("parse_changed")
    songs: list[SongInfo] = []
    for item in tracks:
        if not isinstance(item, dict):
            raise UnifiedMusicError("parse_changed")
        raw_id = item.get("id")
        if type(raw_id) not in (int, str) or not str(raw_id).isdigit() or int(str(raw_id)) <= 0:
            continue
        sid = str(raw_id)
        title = item.get("name") if isinstance(item.get("name"), str) else ""
        songs.append(SongInfo(
            song_id=sid, song_name=title, title=title,
            singer=_singer_text(item.get("artists")),
            album_name=item.get("album") if isinstance(item.get("album"), str) else "",
            duration=parse_duration(item.get("duration", 0)),
            cover_url=item.get("picUrl") if isinstance(item.get("picUrl"), str) else "",
            platform="netease", platform_name=PLATFORM_NAMES["netease"],
            url=f"https://music.163.com/song?id={sid}",
        ))
    if not name and not songs:
        raise UnifiedMusicError("not_found")
    track_count = data.get("trackCount")
    song_count = track_count if type(track_count) is int and track_count >= 0 else len(songs)
    return PlaylistInfo(
        playlist_id=str(data.get("id") or playlist_id), name=name,
        creator=data.get("creator") if isinstance(data.get("creator"), str) else "",
        cover_url=data.get("coverImgUrl") if isinstance(data.get("coverImgUrl"), str) else "",
        description=data.get("description") if isinstance(data.get("description"), str) else "",
        song_count=song_count, songs=songs,
        platform="netease", platform_name=PLATFORM_NAMES["netease"],
        url=f"https://music.163.com/playlist?id={playlist_id}",
    )


def _netease_album(data, album_id: str) -> AlbumInfo:
    if not isinstance(data, dict):
        raise UnifiedMusicError("parse_changed")
    raw_name = data.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise UnifiedMusicError("parse_changed")
    name = (raw_name or "").strip()
    rows = data.get("songs")
    if rows is None:
        rows = []
    if not isinstance(rows, list) or len(rows) > 10000:
        raise UnifiedMusicError("parse_changed")
    songs: list[SongInfo] = []
    for item in rows:
        if not isinstance(item, dict):
            raise UnifiedMusicError("parse_changed")
        raw_id = item.get("id")
        if type(raw_id) not in (int, str) or not str(raw_id).isdigit() or int(str(raw_id)) <= 0:
            continue
        sid = str(raw_id)
        title = item.get("name") if isinstance(item.get("name"), str) else ""
        songs.append(SongInfo(
            song_id=sid, song_name=title, title=title,
            singer=_singer_text(item.get("artists")),
            album_name=item.get("album") if isinstance(item.get("album"), str) else name,
            album_id=album_id,
            duration=parse_duration(item.get("duration", 0)),
            cover_url=item.get("picUrl") if isinstance(item.get("picUrl"), str) else "",
            platform="netease", platform_name=PLATFORM_NAMES["netease"],
            url=f"https://music.163.com/song?id={sid}",
        ))
    if not name and not songs:
        raise UnifiedMusicError("not_found")
    publish_time = data.get("publishTime")
    publish_time = publish_time if type(publish_time) is int and publish_time > 0 else 0
    release_date = ""
    if publish_time:
        try:
            release_date = datetime.fromtimestamp(publish_time / 1000).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            release_date = ""
    size = data.get("size")
    song_count = size if type(size) is int and size >= 0 else len(songs)
    singer = _singer_text(data.get("artist")) or next((s.singer for s in songs if s.singer), "")
    return AlbumInfo(
        album_id=str(data.get("id") or album_id), album_name=name, title=name,
        singer=singer,
        release_date=release_date, publish_time=publish_time,
        description=data.get("description") if isinstance(data.get("description"), str) else "",
        cover_url=data.get("coverImgUrl") if isinstance(data.get("coverImgUrl"), str) else "",
        song_count=song_count, songs=songs,
        platform="netease", platform_name=PLATFORM_NAMES["netease"],
        url=f"https://music.163.com/album?id={album_id}",
    )


class NeteaseProvider(_ScraperProvider):
    platform = "netease"
    platform_name = PLATFORM_NAMES["netease"]
    scraper_cls = NeteaseScraper

    def __init__(self, *, cookie_getter=None, api=None):
        super().__init__()
        self._cookie_getter = cookie_getter or _default_netease_cookie
        self._api = api or _NeteaseAPI()

    def _cookies(self) -> dict:
        try:
            raw = self._cookie_getter()
        except Exception:
            raise UnifiedMusicError("auth_required") from None
        if not raw:
            return {}
        if not isinstance(raw, str):
            raise UnifiedMusicError("auth_required")
        from netease import parse_cookie_string
        try:
            parsed = parse_cookie_string(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def parse_song(self, text: str) -> SongInfo:
        value = _v.text(text, label="歌曲链接或 ID")
        try:
            sid = NeteaseScraper.extract_song_id(value)
        except Exception:
            sid = ""
        if not sid:
            raise UnifiedMusicError("invalid_input", "请输入正确的歌曲链接或 ID")
        return self.get_song(sid)

    def parse_playlist(self, text: str) -> PlaylistInfo:
        value = _v.text(text, label="歌单链接或 ID")
        return self.get_playlist(_netease_route_id("playlist", value))

    def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        pid = _v.playlist_id(self.platform, playlist_id)
        cookies = self._cookies()
        try:
            data = self._api.playlist_detail(pid, cookies)
        except UnifiedMusicError:
            raise
        except Exception as exc:
            raise _api_error(exc) from None
        return _netease_playlist(data, pid)

    def parse_album(self, text: str) -> AlbumInfo:
        value = _v.text(text, label="专辑链接或 ID")
        return self.get_album(_netease_route_id("album", value))

    def get_album(self, album_id: str) -> AlbumInfo:
        aid = _v.album_id(self.platform, album_id)
        cookies = self._cookies()
        try:
            data = self._api.album_detail(aid, cookies)
        except UnifiedMusicError:
            raise
        except Exception as exc:
            raise _api_error(exc) from None
        return _netease_album(data, aid)

    def search_albums(self, keyword: str, limit: int = 30) -> list[AlbumInfo]:
        kw = _v.keyword(keyword)
        limit = _v.album_limit(limit)
        cookies = self._cookies()
        try:
            rows = self._api.search_album(kw, cookies, limit)
        except UnifiedMusicError:
            raise
        except Exception as exc:
            raise _api_error(exc) from None
        if not isinstance(rows, list) or len(rows) > max(limit, 100):
            raise UnifiedMusicError("parse_changed")
        albums: list[AlbumInfo] = []
        for item in rows[:limit]:
            if not isinstance(item, dict):
                raise UnifiedMusicError("parse_changed")
            raw_id = item.get("id")
            if type(raw_id) not in (int, str) or not str(raw_id).isdigit() or int(str(raw_id)) <= 0:
                continue
            name = item.get("name") if isinstance(item.get("name"), str) else ""
            if not name.strip():
                continue
            aid = str(raw_id)
            albums.append(AlbumInfo(
                album_id=aid, album_name=name.strip(), title=name.strip(),
                singer=_singer_text(item.get("artist")),
                cover_url=item.get("picUrl") if isinstance(item.get("picUrl"), str) else "",
                platform="netease", platform_name=PLATFORM_NAMES["netease"],
                url=f"https://music.163.com/album?id={aid}",
            ))
        return albums

    def resolve_download_url(self, song: SongInfo, quality: str = "highest") -> ResolvedMedia:
        if not isinstance(song, SongInfo):
            raise UnifiedMusicError("invalid_input", "歌曲参数无效")
        if song.platform != self.platform:
            raise UnifiedMusicError("invalid_input", "歌曲平台不匹配")
        sid = _v.song_id(self.platform, song.song_id)
        if type(quality) is not str:
            raise UnifiedMusicError("invalid_input", "音质参数无效")
        try:
            normalized = normalize_quality(quality)
        except ValueError:
            raise UnifiedMusicError("invalid_input", "音质参数无效") from None
        level = _NETEASE_LEVELS[normalized]
        cookies = self._cookies()
        try:
            result = self._api.song_url(sid, level, cookies)
        except UnifiedMusicError:
            raise
        except Exception as exc:
            raise _api_error(exc) from None
        if not isinstance(result, dict):
            raise UnifiedMusicError("parse_changed")
        rows = result.get("data")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise UnifiedMusicError("parse_changed")
        row = rows[0]
        if str(row.get("id")) != sid:
            raise UnifiedMusicError("parse_changed")
        url = row.get("url")
        if url in (None, ""):
            fee = row.get("fee", 0)
            if type(fee) is not int:
                raise UnifiedMusicError("parse_changed")
            raise UnifiedMusicError("auth_required" if fee else "not_found")
        if (type(url) is not str or len(url) > 8192 or "\\" in url
                or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)):
            raise UnifiedMusicError("parse_changed")
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            port = parts.port
        except ValueError:
            raise UnifiedMusicError("parse_changed") from None
        if (parts.scheme not in ("http", "https") or parts.username is not None
                or parts.password is not None or parts.fragment
                or port not in (None, 80 if parts.scheme == "http" else 443)
                or not (host == "music.126.net" or host.endswith(".music.126.net"))):
            raise UnifiedMusicError("parse_changed")
        if parts.scheme == "http":
            url = "https://" + url[len("http://"):]
        trial = row.get("freeTrialInfo")
        if trial is not None and not isinstance(trial, dict):
            raise UnifiedMusicError("parse_changed")
        path = urlsplit(url).path
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if ext not in {"mp3", "flac", "m4a", "aac", "ogg", "wav"}:
            ext = ""
        reported = row.get("level")
        reported = reported if isinstance(reported, str) and re.fullmatch(r"[a-z0-9_]{1,32}", reported) else level
        return ResolvedMedia(
            url=url, ext=("." + ext) if ext else "", quality=reported,
            is_preview=bool(trial), referer="https://music.163.com/")


def build_providers(*, netease_cookie_getter=None) -> dict:
    """构建五个平台 provider；种子顺序与 ``capabilities.PLATFORMS`` 一致。"""
    return {
        "qq": QQMusicProvider(),
        "netease": NeteaseProvider(cookie_getter=netease_cookie_getter),
        "kugou": KugouProvider(),
        "kuwo": KuwoProvider(),
        "5sing": FiveSingProvider(),
    }

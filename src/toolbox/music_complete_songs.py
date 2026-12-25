"""完整歌曲只读索引与平台详情匹配。

数据来自腾讯文档本地快照 tables.db 的「完整歌曲」表（ss_ktwk0t），
只读不写回。音乐信息页选中歌曲后，优先用表内平台链接取详情，
链接缺失或无法解析时回退到歌名搜索。
"""

from __future__ import annotations

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, unquote, urlsplit

from music import (
    FiveSingScraper, KugouScraper, KuwoScraper, NeteaseScraper, QQMusicScraper,
)
from music import metadata
from music.base_scraper import merge_song_details
from music.metadata_http import error_code, guest_metadata
from music.models import AlbumInfo, SongInfo
from music.unified import _validation

DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_ID = "ss_ktwk0t"

LINK_FIELDS = {
    "kugou": "酷狗音乐",
    "qq": "QQ音乐",
    "netease": "网易云音乐",
    "kuwo": "酷我音乐",
    "5sing": "5sing",
}

# 与音乐信息页五列顺序一致：key, 显示名, 采集器, 完整歌曲链接列
PLATFORM_SPECS = (
    ("kugou", "酷狗音乐", KugouScraper, "酷狗音乐"),
    ("qq", "QQ音乐", QQMusicScraper, "QQ音乐"),
    ("netease", "网易云音乐", NeteaseScraper, "网易云音乐"),
    ("kuwo", "酷我音乐", KuwoScraper, "酷我音乐"),
    ("5sing", "5sing音乐", FiveSingScraper, "5sing"),
)


_NOVELFM_HOSTS = {"m.novelfm.com", "novelfm.com",
                  "m.changdunovel.com", "changdunovel.com"}


def _checked_novelfm_reference(mode: str, reference: str) -> str:
    """番茄音乐只做单曲解析：允许整段分享口令，但只把其中官方 URL 交给适配器。

    平台没有搜索接口，也不接受任意文本当歌曲 ID；服务边界在这里把
    「书名号 + emoji + 口令码」的分享正文收敛成一个受信任的 HTTPS 链接。
    """
    if mode != "song":
        raise ValueError("番茄音乐仅支持分享链接单曲解析")
    if not isinstance(reference, str) or not reference.strip():
        raise ValueError("请粘贴番茄音乐分享口令或分享链接")
    if len(reference) > 2048:
        raise ValueError("分享内容过长，请只粘贴一条分享口令")
    from music.scrapers.novelfm import extract_share_url
    url = extract_share_url(reference)
    if not url:
        raise ValueError("未识别到番茄音乐分享链接，请粘贴完整分享口令或 m.novelfm.com/s/ 链接")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or host not in _NOVELFM_HOSTS
            or parts.username or parts.password or parts.port not in {None, 443}
            or any(char.isspace() for char in url)):
        raise ValueError("请输入番茄音乐官方分享链接")
    return url


def _checked_platform_reference(platform: str, mode: str, reference: str) -> str:
    """在服务边界拒绝非官方 URL；适配器只接收当前平台的输入。"""
    if platform == "novelfm":
        return _checked_novelfm_reference(mode, reference)
    hosts = {
        "netease": {"music.163.com", "y.music.163.com", "m.music.163.com"},
        "qq": {"y.qq.com", "i.y.qq.com", "c.y.qq.com"},
        "kugou": {"kugou.com", "www.kugou.com", "m.kugou.com"},
        "kugou_lite": {"kugou.com", "www.kugou.com", "m.kugou.com"},
        "kuwo": {"kuwo.cn", "www.kuwo.cn", "m.kuwo.cn"},
        "5sing": {"5sing.kugou.com"},
    }
    if platform not in hosts or mode not in {"search", "song", "playlist", "album", "artist"}:
        raise ValueError("不支持的平台或解析模式")
    if not isinstance(reference, str):
        raise ValueError("请输入关键词或所选平台的链接 / ID")
    value = reference.strip()
    decoded = unquote(value)
    if (not value or len(value) > 2048 or re.search(r"[\x00-\x1f\x7f\\]", decoded)):
        raise ValueError("请输入有效的关键词或所选平台的链接 / ID")
    # 名称搜索允许 Re:make 一类标题；只有链接形态才按 URL 校验。
    is_url = ("://" in value or value.startswith("//")
              or re.match(r"https?:", value, re.IGNORECASE))
    if mode not in {"search", "album", "artist"}:
        is_url = is_url or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", value)
    if is_url:
        try:
            parts = urlsplit(value)
            if (parts.scheme not in {"https", "http"} or parts.hostname not in hosts[platform]
                    or parts.username is not None or parts.password is not None
                    or parts.port not in (None, 443 if parts.scheme == "https" else 80)
                    or any(char.isspace() for char in value)):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ValueError("请输入所选平台的官方链接或 ID") from None
    return value


def public_song_url(platform, url) -> str:
    """录入行仅保留对应平台的公开页面，拒绝跨站、认证信息或非标准端口。"""
    from .output_privacy import clean_text
    try:
        if platform == "fivesing":
            platform = "5sing"
        if platform not in LINK_FIELDS or not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return ""
        original = _checked_platform_reference(platform, "song", url)
        parts = urlsplit(original)
        if platform == "kugou" and re.fullmatch(r"hash=[a-fA-F0-9]{32}", parts.fragment):
            return f"https://www.kugou.com/song/#{parts.fragment}"
        if platform == "netease" and parts.fragment.startswith("/song"):
            return f"https://music.163.com/song?id={_netease_resource_id('song', original)}"
        clean = clean_text(original)
        return clean if clean.startswith(("http://", "https://")) else ""
    except (ValueError, UnicodeError):
        return ""


def _platform_scraper(platform: str):
    if platform == "kugou_lite":
        from music.scrapers.kugou_lite import KuGouLiteScraper
        return KuGouLiteScraper()
    if platform == "novelfm":
        from music.scrapers.novelfm import NovelfmScraper
        return NovelfmScraper()
    scraper_cls = next((spec[2] for spec in PLATFORM_SPECS if spec[0] == platform), None)
    if scraper_cls is None:
        raise ValueError("不支持的平台")
    return scraper_cls()


def _detail_with_album(scraper, song_id: str):
    """复用五平台详情与专辑获取，不补搜其它歌曲、不申请播放直链。"""
    detail = scraper.get_song_detail(song_id)
    if detail is not None:
        if not _attach_album(scraper, detail):
            detail.fetch_warnings.append("专辑补充信息获取失败，歌曲详情已保留")
    return detail


def _netease_resource_id(mode: str, query: str) -> str:
    if query.isdigit():
        value = query
    elif query.startswith(("https://", "http://")):
        parts = urlsplit(query)
        route = urlsplit(parts.fragment) if parts.fragment.startswith("/") else parts
        if route.path.rstrip("/") == f"/{mode}":
            value = (parse_qs(route.query).get("id") or [""])[0]
        else:
            match = re.fullmatch(rf"/{mode}/([0-9]{{1,20}})/?", route.path)
            value = match.group(1) if match else ""
        if not value:
            raise ValueError("请输入所选模式的正确链接或 ID")
    else:
        return ""
    if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) <= 0:
        raise ValueError("请输入正确的链接或 ID")
    return value


def fetch_platform_resource(platform: str, mode: str, reference: str,
                            singer: str = "", artist_name: str = "") -> tuple:
    """只获取当前平台资源，返回原详情/领域对象，仅供展示，无持久化。

    与五平台对比共用采集器和详情工作流；不调用跨平台搜索、资料合并、
    完整歌曲快照或文档写入。网易云保留原接口字典（含翻译歌词）。
    """
    query = _checked_platform_reference(platform, mode, reference)
    if any(not isinstance(value, str) or len(value) > 300
           or re.search(r"[\x00-\x1f\x7f]", value) for value in (singer, artist_name)):
        raise ValueError("请输入有效的歌手名称")
    if platform == "netease":
        return _fetch_netease_resource(mode, query, singer)
    if platform == "5sing" and mode == "album":
        raise ValueError("5sing 不提供专辑解析")
    scraper = _platform_scraper(platform)
    if mode == "search":
        keyword = f"{singer} {query}".strip() if singer else query
        return "songs", scraper.search_song(keyword, 1, 30) or []
    if mode == "song":
        resolver = getattr(scraper, "resolve_song_id", None)
        try:
            song_id = resolver(query) if resolver else ""
        except (NotImplementedError, ValueError, TypeError):
            song_id = ""
        song_id = song_id or scraper.extract_song_id(query)
        if not song_id and platform == "kugou_lite":
            song_id = KugouScraper().resolve_song_id(query)
        patterns = {
            "qq": r"[A-Za-z0-9]{1,64}", "kuwo": r"[0-9]{1,20}",
            "kugou": r"[a-fA-F0-9]{32}", "kugou_lite": r"[a-fA-F0-9]{32}",
            "5sing": r"(?:[a-fA-F0-9]{32}|(?:yc|fc|bz)/[0-9]{1,20})",
            # 短链 code 或完整的 music-share 长链（长链里含 share_id 等参数）
            "novelfm": r"(?:[A-Za-z0-9_-]{4,64}|https://[A-Za-z0-9._/?=&%:+~-]{1,1024})",
        }
        if (not isinstance(song_id, str) or not re.fullmatch(patterns[platform], song_id)
                or song_id.isdigit() and int(song_id) <= 0):
            raise ValueError("请输入正确的歌曲链接或 ID")
        detail = _detail_with_album(scraper, song_id)
        if detail is None:
            raise ValueError("未找到该歌曲（可能已下架或链接失效）")
        return "song", detail
    if mode == "playlist":
        entity_id = scraper.extract_playlist_id(query)
        if not entity_id:
            raise ValueError("请输入正确的歌单链接或 ID")
        result = scraper.get_playlist(entity_id)
        if result is None:
            raise ValueError("未找到该歌单（可能已删除或链接失效）")
        return "playlist", result
    if mode == "album":
        entity_id = scraper.extract_album_id(query)
        if entity_id:
            result = scraper.get_album(entity_id)
            if result is None:
                raise ValueError("未找到该专辑（可能已下架或链接失效）")
            return "album", result
        if query.startswith(("http://", "https://")):
            raise ValueError("请输入正确的专辑链接或 ID")
        albums = scraper.search_album(query, 30) or []
        if not albums:
            raise ValueError("没有找到匹配的专辑，试试专辑链接或更完整的专辑名")
        return "albums", albums
    entity_id = scraper.extract_artist_id(query)
    candidates = []
    if not entity_id and artist_name and re.fullmatch(r"[\w-]{1,64}", query):
        entity_id = query
    if not entity_id:
        if query.startswith(("http://", "https://")):
            raise ValueError("请输入正确的歌手主页链接或 ID")
        candidates = scraper.search_artist(query, 10) or []
        if not candidates:
            raise ValueError("没有找到该歌手，换个名字或贴主页链接试试")
        candidates.sort(key=lambda item: _artist_match_score(item.get("name"), query))
        entity_id = candidates[0]["id"]
        artist_name = candidates[0].get("name", "")
    result = scraper.get_artist(entity_id, artist_name)
    if result is None:
        raise ValueError("未找到该歌手（可能链接失效或需要登录）")
    return "artist", {"candidates": candidates, "artist": result}


def _artist_match_score(name, query):
    punctuation = r"[\s\-_·・.,，。()（）\[\]【】{}<>《》\"'’‘“”：:;；!！?？/、|~～]+"
    name, query = (re.sub(punctuation, "", str(value or "")).lower()
                   for value in (name, query))
    if not query or name == query:
        return 0
    if name.startswith(query):
        return 1
    return 2 if query in name else 3


def song_duration_ms(song) -> int:
    """桌面列表的时长契约为毫秒，领域对象仍按平台原有单位保存。"""
    return metadata.milliseconds(song)


def preferred_song(songs, title, singer, *, linked=False):
    """完整歌曲链接指定的曲目优先，关键词检索只选匹配版本。"""
    if linked:
        return next(iter(songs), None)
    return metadata.best_match(songs, title, singer)


def current_song_metadata(song) -> list[tuple[str, str]]:
    """仅映射当前歌曲/同源专辑和歌词中明确返回的内容，不推断业务分类。"""
    if isinstance(song, dict):
        extra = song
        album = song.get("_album") or {}
        lyrics = song.get("_lyric") or ""
    else:
        extra = song.extra or {}
        album = metadata.album_for(song)
        lyrics = song.lyrics or ""
    album = album if isinstance(album, dict) else {}
    fields = []
    for label, value in (
            ("歌曲简介", metadata.description(extra)),
            ("专辑简介", album.get("description")),
            ("发行公司", album.get("company")),
            ("专辑类型", album.get("album_type")),
            ("专辑语种", album.get("language")),
            ("专辑流派", album.get("genre"))):
        if isinstance(value, str) and value.strip():
            fields.append((label, value.strip()))
    single = metadata.single_album_credits(
        metadata.value(song, "song_name") or metadata.value(song, "name"),
        album.get("album_name") or album.get("name"), album.get("song_count") or album.get("size"),
        metadata.description(album))
    credits = metadata.credits(lyrics, metadata.description(extra), single)
    for key, name in (("作词", "作词人"), ("作曲", "作曲人"), ("原唱", "原唱艺人"), ("出品方", "出品方")):
        value = credits.get(name)
        if value:
            fields.append((key, value))
    if extra.get("_album_unavailable"):
        fields.append(("专辑信息状态", "专辑补充信息获取失败，歌曲详情已保留"))
    return fields


def _fetch_netease_resource(mode, query, singer):
    from auth import get_netease_cookie
    from netease import (
        parse_cookie_string, search_music, search_album, playlist_detail, album_detail,
        get_song_detail, get_lyric, get_pic_url, search_artist, artist_detail,
        artist_songs, artist_albums,
    )
    entity_id = _netease_resource_id(mode, query) if mode != "search" else ""
    if mode in {"song", "playlist"} and not entity_id:
        raise ValueError("请输入正确的歌曲链接或 ID" if mode == "song" else "请输入正确的歌单链接或 ID")
    cookies = parse_cookie_string(get_netease_cookie() or "")
    keyword = f"{singer} {query}".strip() if singer else query
    if mode == "search":
        return "songs", search_music(keyword, cookies, limit=50)
    if mode == "song":
        info = get_song_detail(int(entity_id))
        if not isinstance(info, dict) or not info:
            raise ValueError("未找到歌曲详情，请检查链接或稍后重试")
        info = dict(info)
        try:
            lyric_data = get_lyric(int(entity_id), cookies)
            if not isinstance(lyric_data, dict):
                raise ValueError
            info["_lyric_unavailable"] = False
        except Exception:
            lyric_data = {}
            info["_lyric_unavailable"] = True
        for source, target in (("lrc", "_lyric"), ("tlyric", "_tlyric")):
            value = lyric_data.get(source, "")
            info[target] = value if isinstance(value, str) else ""
        album = info.get("al") if isinstance(info.get("al"), dict) else {}
        old_album = info.get("album") if isinstance(info.get("album"), dict) else {}
        pic = album.get("picUrl") or info.get("picUrl") or old_album.get("picUrl")
        pic_id = album.get("pic") or old_album.get("pic")
        if not pic and pic_id:
            try:
                pic = get_pic_url(pic_id, 300)
            except Exception:
                pic = ""
        info["_picUrl"] = pic
        album_id = str(album.get("id") or old_album.get("id") or "")
        if re.fullmatch(r"[0-9]{1,20}", album_id) and int(album_id) > 0:
            try:
                info["_album"] = album_detail(int(album_id), cookies)
            except Exception:
                info["_album_unavailable"] = True
        return "song", info
    if mode == "playlist":
        return "playlist", playlist_detail(int(entity_id), cookies)
    if mode == "album":
        return (("album", album_detail(int(entity_id), cookies)) if entity_id
                else ("albums", search_album(keyword, cookies, limit=30)))
    candidates = []
    if not entity_id:
        candidates = search_artist(query, cookies, limit=10)
        if not candidates:
            raise ValueError("没有找到该歌手，换个名字或贴主页链接试试")
        candidates.sort(key=lambda item: _artist_match_score(item.get("name"), query))
        entity_id = candidates[0]["id"]
    info = artist_detail(int(entity_id), cookies)
    songs = artist_songs(int(entity_id))
    albums = artist_albums(int(entity_id), limit=50)
    return "artist", {"candidates": candidates, "artist": {
        "id": entity_id, "name": info.get("name", ""), "pic": info.get("picUrl", ""),
        "desc": info.get("briefDesc", ""), "song_count": info.get("musicSize") or len(songs),
        "album_count": info.get("albumSize") or len(albums),
        "url": f"https://music.163.com/#/artist?id={entity_id}", "songs": songs, "albums": albums,
    }}


def _tables_db_path() -> Path:
    from toolbox.tcdoc import config as tcdoc_config
    return tcdoc_config.tables_db_path()


def _text(value) -> str:
    if isinstance(value, list):
        return "、".join(_text(item) for item in value if _text(item))
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value or "").strip()


def load_complete_songs(path=None) -> list[dict]:
    """读取本地完整歌曲快照，返回按表格顺序的只读条目。"""
    db = Path(path) if path else _tables_db_path()
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT row_no, data_json FROM rows WHERE doc_key=? AND tab_id=?"
                " ORDER BY row_no", (DOC_KEY, TAB_ID)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    songs = []
    for row_no, payload in rows:
        try:
            values = json.loads(payload or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        title = _text(values.get("歌曲名称"))
        if not title:
            continue
        songs.append({
            "row_no": row_no,
            "title": title,
            "singer": _text(values.get("演唱者")),
            "duration": _text(values.get("歌曲时长")),
            "date": _text(values.get("首发日期")),
            "album": _text(values.get("所属专辑")),
            "intro": _text(values.get("歌曲简介")),
            "language": _text(values.get("语言")),
            "lyricist": _text(values.get("作词人")),
            "composer": _text(values.get("作曲人")),
            "company": _text(values.get("出品方")),
            "original_artist": _text(values.get("原唱艺人")),
            "accompaniment": _text(values.get("可用伴奏形式")),
            "track_no": _text(values.get("音轨号")),
            "links": {key: _text(values.get(field)) for key, field in LINK_FIELDS.items()},
        })
    return songs


def _attach_album(scraper, item, albums=None) -> bool:
    """按平台和专辑 ID 复用，单曲里只留曲目索引，专辑列表保留详细曲目。"""
    album_id = str(item.album_id or "")
    if not album_id or album_id == "0":
        return True
    if scraper.platform not in LINK_FIELDS:
        if item.extra.get("_album"):
            return True
        if not re.fullmatch(r"[0-9]{1,20}", album_id):
            return False
        try:
            album = scraper.get_album(album_id)
            if album:
                item.extra["_album"] = album.model_dump()
            return bool(album)
        except Exception:
            return False
    key = (scraper.platform, album_id)
    if albums is None:
        albums = {}
    if key not in albums:
        album = None
        try:
            old = metadata.album_for(item)
            if old and old.get("album_id") == album_id:
                album = AlbumInfo.model_validate(old)
            else:
                # 5sing 的共享曲库使用酷狗的数字专辑 ID。
                platform = "kugou" if scraper.platform == "5sing" else scraper.platform
                _validation.album_id(platform, album_id)
                album = scraper.get_album(album_id, max_songs=50)
        except Exception:
            album = None
        if (not isinstance(album, AlbumInfo) or album.album_id != album_id
                or album.platform and album.platform != scraper.platform):
            album = None
        albums[key] = album
    album = albums[key]
    if not album:
        return False
    album.platform = scraper.platform
    album.platform_name = scraper.platform_name
    # 检索结果在内存中保留对应专辑的完整资料，导出时再压缩歌曲内的重复曲目。
    item.extra["_album"] = album.model_dump()
    item.album_name = item.album_name or album.album_name
    item.cover_url = item.cover_url or album.cover_url
    for track in album.songs:
        if (item.song_id and track.song_id == item.song_id
                and track.platform in ("", item.platform) and track.album_id in ("", album_id)):
            item.track_no = item.track_no or track.track_no
            if not metadata.seconds(item):
                item.duration, item.interval = metadata.seconds(track), track.interval
            break
    return True


def _detail(scraper, song_id):
    song_id = _validation.song_id(scraper.platform, song_id)
    detail = scraper.get_song_detail(song_id)
    if (not isinstance(detail, SongInfo) or detail.platform != scraper.platform
            or detail.song_id != song_id):
        return None
    return detail


def enrich_song(scraper, item, *, albums=None, details=None, cancelled=None):
    """导出入口始终用游客请求，不依赖调用方设置客户端。"""
    with guest_metadata(item.platform, cancelled):
        return _enrich_song(scraper, item, albums=albums, details=details)


def _enrich_song(scraper, item, *, albums=None, details=None):
    """在游客请求范围内补选定歌曲，失败仍保留检索摘要。缓存只活到这批结束。"""
    if item.platform != scraper.platform or item.platform not in LINK_FIELDS:
        raise ValueError("歌曲与平台不一致")
    key = (item.platform, item.song_id)
    if details is None:
        details = {}
    if key not in details:
        try:
            details[key] = _detail(scraper, item.song_id)
        except Exception:
            details[key] = None
    detail = details[key]
    if detail is not None:
        merge_song_details(item, detail)
    else:
        item.fetch_warnings.append("歌曲详情获取失败，已保留检索资料")
    if not _attach_album(scraper, item, albums):
        item.fetch_warnings.append("专辑补充信息获取失败，歌曲详情已保留")
    item.lyrics = metadata.lyrics_for(item)
    item.duration = metadata.seconds(item)
    return item


def _add_accompaniment_probe(key: str, scraper, songs: list, title: str, limit: int) -> list:
    """酷我链接只返回原曲时，补搜一次伴奏。"""
    if key != "kuwo" or not title or any(metadata.accompaniment(item) for item in songs):
        return songs
    try:
        extras = scraper.search(f"{title} 伴奏", limit=limit)
    except Exception:
        return songs
    seen = {item.song_id for item in songs if item.song_id}
    for item in extras:
        if (item.song_id not in seen and metadata.accompaniment(item)
                and metadata.match_score(item, title, "", backing=True)):
            songs.append(item)
            seen.add(item.song_id)
    return songs


def fetch_platform_songs(song: dict, platform_specs: Iterable = PLATFORM_SPECS,
                         limit: int = 8, status_out: dict | None = None, *, cancelled=None,
                         search_only=False, errors_out: dict | None = None) -> dict[str, list[SongInfo]]:
    """链接优先，失败回退搜索。状态回执与录入页兼容，另按平台返回脱敏的错误码。"""
    title = _validation.keyword(song.get("title"))
    singer = _validation.text(song.get("singer") or "", limit=300, required=False)
    links = song.get("links") or {}
    specs = tuple(platform_specs)
    _validation.search_limit(limit)
    if not isinstance(links, dict) or len(specs) > len(PLATFORM_SPECS):
        raise ValueError("平台参数无效")

    def query(key, scraper, link_field):
        url = links.get(key) or links.get(link_field)
        if url and not search_only:
            try:
                url = _checked_platform_reference(key, "song", url)
                resolver = getattr(scraper, "resolve_song_id", None) or scraper.extract_song_id
                detail = _detail(scraper, resolver(url))
            except Exception:
                detail = None
            if detail:
                detail.song_name = detail.song_name or title
                detail.singer = detail.singer or singer
                if not _attach_album(scraper, detail):
                    detail.fetch_warnings.append("专辑补充信息获取失败，歌曲详情已保留")
                detail.duration = metadata.seconds(detail)
                detail.lyrics = metadata.lyrics_for(detail)
                return _add_accompaniment_probe(key, scraper, [detail], title, limit), "matched"
        songs = scraper.search(f"{singer} {title}".strip(), limit=limit)
        songs = [item for item in songs if isinstance(item, SongInfo) and item.platform == key]
        if search_only:
            return songs, "available"
        target = preferred_song(songs, title, singer)
        if target is not None:
            _enrich_song(scraper, target)
        return _add_accompaniment_probe(key, scraper, songs, title, limit), "available"

    def one(spec):
        key, _label, scraper_cls, link_field = spec
        try:
            with guest_metadata(key, cancelled):
                scraper = scraper_cls()
                if scraper.platform != key:
                    raise ValueError("平台不一致")
                songs, status = query(key, scraper, link_field)
            return key, songs, status, ""
        except Exception as exc:
            return key, [], "unavailable", error_code(exc)

    with ThreadPoolExecutor(max_workers=max(1, len(specs))) as pool:
        outcomes = list(pool.map(one, specs))
    results = {}
    for key, songs, state, error in outcomes:
        results[key] = songs
        if status_out is not None:
            status_out[key] = state
        if errors_out is not None:
            if error:
                errors_out[key] = error
            else:
                errors_out.pop(key, None)
    return results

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
from music.models import SongInfo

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


def current_song_metadata(song) -> list[tuple[str, str]]:
    """仅映射当前歌曲/同源专辑和歌词中明确返回的内容，不推断业务分类。"""
    if isinstance(song, dict):
        extra = song
        album = song.get("_album") or {}
        lyrics = song.get("_lyric") or ""
    else:
        extra = song.extra or {}
        album = extra.get("_album") or {}
        lyrics = song.lyrics or ""
    album = album if isinstance(album, dict) else {}
    fields = []
    for label, value in (
            ("歌曲简介", extra.get("description") or extra.get("intro")),
            ("专辑简介", album.get("description")),
            ("发行公司", album.get("company")),
            ("专辑类型", album.get("album_type")),
            ("专辑语种", album.get("language")),
            ("专辑流派", album.get("genre"))):
        if isinstance(value, str) and value.strip():
            fields.append((label, value.strip()[:1200]))
    for key in ("作词", "作曲", "原唱"):
        value = _credit_from_lyrics(lyrics, key)
        if value:
            fields.append((key, value[:240]))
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


def _search_keyword(song: dict) -> str:
    return " ".join(part for part in (song.get("singer"), song.get("title")) if part).strip()


_TITLE_CLEAN_RE = re.compile(r"[\s（）()【】\[\]《》〈〉·•\-_/&、,，.。!！?？:：'\"“”‘’]+")
_LANGUAGE_ORDER = ("汉语（CN）", "日语（JP）", "韩语（KP）", "英语（EN）")


def _norm_title(text) -> str:
    return _TITLE_CLEAN_RE.sub("", str(text or "")).lower()


def _title_matches(left, right) -> bool:
    a, b = _norm_title(left), _norm_title(right)
    return bool(a and b and (a in b or b in a))


def _attach_album(scraper, item) -> bool:
    album_id = str(getattr(item, "album_id", "") or "")
    if not album_id or album_id == "0" or (item.extra or {}).get("_album"):
        return True
    pattern = r"[A-Za-z0-9]{1,64}" if scraper.platform == "qq" else r"[0-9]{1,20}"
    if not re.fullmatch(pattern, album_id):
        return False
    try:
        album = scraper.get_album(album_id)
    except Exception:
        return False
    if album:
        item.extra["_album"] = album.model_dump()
    return bool(album)


def _add_accompaniment_probe(key: str, scraper, songs: list, title: str, limit: int) -> list:
    """酷我链接只返回原曲时，补搜一次伴奏，避免「可用伴奏形式」永远为空。"""
    if key != "kuwo" or not title:
        return songs
    if any("伴奏" in f"{item.song_name or ''} {item.album_name or ''}" for item in songs):
        return songs
    try:
        extras = scraper.search(f"{title} 伴奏", limit=limit)
    except Exception:
        return songs
    seen = {item.song_id for item in songs if item.song_id}
    for item in extras:
        text = f"{item.song_name or ''} {item.album_name or ''}"
        if item.song_id in seen or not _title_matches(text, title):
            continue
        songs.append(item)
        seen.add(item.song_id)
    return songs


def fetch_platform_songs(song: dict, platform_specs: Iterable = PLATFORM_SPECS,
                         limit: int = 8, status_out: dict | None = None) -> dict[str, list[SongInfo]]:
    """按完整歌曲条目取五平台结果：链接优先，失败回退歌名搜索。

    ``status_out`` 是可选的内存态回执，不写入歌曲条目或本地快照：
    ``matched`` 表示链接/ID直取成功，``available`` 表示搜索请求完成，
    ``unavailable`` 表示平台请求或抓取器初始化失败。
    """
    links = song.get("links") or {}
    specs = tuple(platform_specs)

    def one(spec):
        key, _label, scraper_cls, link_field = spec
        try:
            scraper = scraper_cls()
        except Exception:
            return key, [], "unavailable"
        url = str(links.get(key) or links.get(link_field) or "").strip()
        song_id = ""
        if url:
            try:
                resolver = getattr(scraper, "resolve_song_id", None)
                song_id = resolver(url) if resolver else scraper.extract_song_id(url)
            except (NotImplementedError, ValueError, TypeError):
                song_id = ""
        if song_id:
            try:
                detail = _detail_with_album(scraper, song_id)
                if detail:
                    detail.song_name = detail.song_name or song.get("title", "")
                    detail.singer = detail.singer or song.get("singer", "")
                    detail.platform = getattr(scraper, "platform", "")
                    detail.platform_name = getattr(scraper, "platform_name", "")
                    details = _add_accompaniment_probe(
                        key, scraper, [detail], song.get("title", ""), limit)
                    return key, details, "matched"
            except Exception:
                pass
        try:
            songs = scraper.search(_search_keyword(song), limit=limit)
        except Exception:
            return key, [], "unavailable"
        target = next((item for item in songs
                       if _title_matches(item.song_name, song.get("title"))), None)
        if target is not None:
            try:
                scraper.fetch_full_detail(target)
            except Exception:
                pass
        songs = _add_accompaniment_probe(key, scraper, songs, song.get("title", ""), limit)
        return key, songs, "available"

    with ThreadPoolExecutor(max_workers=max(1, len(specs))) as pool:
        outcomes = list(pool.map(one, specs))
    results = {key: songs for key, songs, _state in outcomes}
    if status_out is not None:
        status_out.update({key: state for key, _songs, state in outcomes})
    return results


def _date_text(value) -> str:
    match = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(value or ""))
    if not match:
        return ""
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def _album_value(results: dict, field: str) -> str:
    for key in ("qq", "netease", "kugou", "kuwo", "5sing"):
        for item in (results.get(key) or [])[:1]:
            album = (item.extra or {}).get("_album")
            if isinstance(album, dict):
                value = str(album.get(field) or "").strip()
                if value:
                    return value
    return ""


def _first_song_value(results: dict, field: str) -> str:
    for key in ("qq", "netease", "kugou", "kuwo", "5sing"):
        for item in (results.get(key) or [])[:1]:
            value = getattr(item, field, "")
            if value:
                return str(value)
    return ""


def _release_dates(results: dict) -> list[str]:
    dates = []
    for key in ("qq", "netease", "kugou", "kuwo", "5sing"):
        for item in (results.get(key) or [])[:1]:
            album = (item.extra or {}).get("_album")
            values = []
            if isinstance(album, dict):
                values.append(album.get("release_date"))
            values.append(getattr(item, "release_date", ""))
            for value in values:
                text = _date_text(value)
                if text and text not in dates:
                    dates.append(text)
    return dates


def _normalize_language(*values) -> str:
    found = []
    for value in values:
        for part in re.split(r"[、,，/;；&|]+", str(value or "")):
            text = part.strip()
            if not text:
                continue
            if any(key in text for key in ("国语", "华语", "汉语", "中文", "粤语")):
                mapped = "汉语（CN）"
            elif any(key in text for key in ("日语", "日文")):
                mapped = "日语（JP）"
            elif any(key in text for key in ("韩语", "韩文")):
                mapped = "韩语（KP）"
            elif any(key in text for key in ("英语", "英文")):
                mapped = "英语（EN）"
            else:
                continue
            if mapped not in found:
                found.append(mapped)
    found.sort(key=lambda item: _LANGUAGE_ORDER.index(item)
               if item in _LANGUAGE_ORDER else len(_LANGUAGE_ORDER))
    return "、".join(found)


_CREDIT_RE = re.compile(r"^(作词|作曲|出品|原唱)[^：:]{0,24}[：:]\s*(.+)$")


def _credit_from_lyrics(lyrics: str, key: str) -> str:
    for line in (lyrics or "").splitlines()[:40]:
        clean = re.sub(r"^\s*\[\d{1,2}:\d{2}(?:[.:]\d+)?\]\s*", "", line).strip()
        match = _CREDIT_RE.match(clean)
        if match and match.group(1) == key:
            return match.group(2).strip()
    return ""


def _singer_names(singer: str) -> list[str]:
    return [part.strip() for part in re.split(r"[、,/，&;；]+|\s+feat\.?\s+",
                                              str(singer or ""), flags=re.I)
            if part.strip()]


def _chorus_form(singer: str) -> str:
    count = len(_singer_names(singer))
    if count <= 1:
        return "单人演唱"
    return "双人合唱" if count == 2 else "多人合唱"


def _accompaniment_form(results: dict, title: str) -> str:
    """伴奏形式判断（口径与腾讯表格「可用伴奏形式」一致）。

    - 歌名 / 专辑名带「和声」字样 → 和声伴奏
    - 带「伴奏」/ instrumental / off vocal，或 5sing 的伴奏模式 → 纯伴奏（即普通伴奏）
    - 都没有 → 无伴奏
    """
    has_plain = False
    for items in results.values():
        for item in items:
            text = f"{item.song_name or ''} {item.album_name or ''}"
            if not _title_matches(text, title):
                continue
            lowered = text.lower()
            if "和声" in text:
                return "和声伴奏"
            mode = str(getattr(item, "mode", "") or "")
            if (mode == "伴奏"
                    or "伴奏" in text
                    or "instrumental" in lowered
                    or "off vocal" in lowered):
                has_plain = True
    return "纯伴奏" if has_plain else "无伴奏"


def _original_artist(results: dict, fallback_singer: str) -> str:
    for key in ("netease", "qq", "kugou", "kuwo", "5sing"):
        for item in (results.get(key) or [])[:1]:
            extra = item.extra or {}
            origin = extra.get("originSongSimpleData")
            if isinstance(origin, dict):
                names = [str(artist.get("name") or "").strip()
                         for artist in origin.get("artists") or []
                         if isinstance(artist, dict)]
                names = [name for name in names if name]
                if names:
                    return "、".join(names)
            cover_type = str(extra.get("originCoverType", ""))
            if cover_type == "0":
                return item.singer or fallback_singer
            credited = _credit_from_lyrics(item.lyrics, "原唱")
            if credited:
                return credited
            if getattr(item, "mode", "") == "原唱":
                return item.singer or fallback_singer
    return ""


def build_song_profile(song: dict, platform_results: dict) -> dict:
    """汇总平台详情、专辑详情与歌词头，生成完整歌曲填充预览。"""
    all_items = [item for items in platform_results.values() for item in items]
    lyrics = max((item.lyrics or "" for item in all_items), key=len, default="")
    singer = song.get("singer") or _first_song_value(platform_results, "singer")
    dates = _release_dates(platform_results)
    chosen_date = _date_text(song.get("date")) or (dates[0] if dates else "")
    language = _normalize_language(
        _album_value(platform_results, "language"),
        _first_song_value(platform_results, "language"),
        song.get("language", ""))
    intro = song.get("intro") or _album_value(platform_results, "description")
    company = song.get("company") or _album_value(platform_results, "company")
    album = song.get("album") or _album_value(platform_results, "album_name") \
        or _first_song_value(platform_results, "album_name")
    original = song.get("original_artist") or _original_artist(platform_results, singer)
    accompaniment = _accompaniment_form(platform_results, song.get("title", ""))
    conflicts = {}
    if len(dates) > 1:
        conflicts["首发日期"] = dates
    if song.get("accompaniment") and song["accompaniment"] != accompaniment:
        conflicts["可用伴奏形式"] = [song["accompaniment"], accompaniment]
    return {
        "歌曲名称": song.get("title") or _first_song_value(platform_results, "song_name"),
        "演唱者": singer,
        "歌曲简介": intro,
        "完整歌词": lyrics,
        "歌曲时长": song.get("duration") or _format_seconds(
            all_items[0].duration if all_items else 0),
        "作词人": song.get("lyricist") or _credit_from_lyrics(lyrics, "作词"),
        "作曲人": song.get("composer") or _credit_from_lyrics(lyrics, "作曲"),
        "出品方": company,
        "首发日期": chosen_date,
        "语言": language,
        "原唱艺人": original,
        "合唱形式": _chorus_form(singer),
        "可用伴奏形式": accompaniment,
        "所属专辑": album,
        "音轨号": str(song.get("track_no")
                       or _first_song_value(platform_results, "track_no") or ""),
        "封面图": _first_song_value(platform_results, "cover_url"),
        "_首发日期候选": dates,
        "_conflicts": conflicts,
    }


def _format_seconds(seconds) -> str:
    try:
        total = int(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    return f"{total // 60}:{total % 60:02d}"

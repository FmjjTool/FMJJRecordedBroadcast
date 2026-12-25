"""四平台在线标签/歌词/封面搜索：对齐 musictag 的联网匹配行为。

数据源：网易云、QQ 音乐、酷狗、酷我。
能力：
    · search_tracks()   多源多趟搜索（全名 / 仅标题 / 专辑+艺术家）
    · rank_candidates() 按标题/艺术家/专辑相似度排序 + musictag 的优先提升规则
    · load_lyric()      按平台取 LRC（含网易云/QQ 翻译）
    · download_cover()  按图床带 Referer 下载封面（webp 自动转 jpg）
    · auto_match()      单文件自动匹配：最佳候选 + 歌词 + 封面
"""

from __future__ import annotations

import base64
import json
import random
import re
import string
import io
import warnings
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from music import tag_transport as _tag_transport
from music.tags_io import release_date

try:
    from Crypto.Cipher import AES
except Exception:  # pragma: no cover - requirements 已声明 pycryptodome
    AES = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SOURCE_NAMES = {
    "netease": "网易云音乐",
    "qq": "QQ音乐",
    "kugou": "酷狗音乐",
    "kuwo": "酷我音乐",
}
DEFAULT_SOURCES = ["netease", "qq", "kugou", "kuwo"]
DEFAULT_CONNECTOR = "/"
_MAX_COVER_BYTES = 20 * 1024 * 1024
_MAX_COVER_PIXELS = 40_000_000
_COVER_MIMES = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
}


@dataclass
class TagCandidate:
    source: str = ""
    source_id: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    year: str = ""
    track: int = 0
    disc: int = 0
    genre: str = ""
    comment: str = ""
    cover_url: str = ""
    duration: int = 0          # 毫秒
    original_title: str = ""
    # 平台附加标识
    qq_mid: str = ""
    kugou_hash: str = ""
    netease_album_id: str = ""
    # 排序用
    search_pass: int = 0
    result_order: int = 0
    source_order: int = 0
    scores: tuple[float, float, float] = (0.0, 0.0, 0.0)
    # 歌词
    lyric: str = ""
    lyric_trans: str = ""
    albumartist: str = ""
    composer: str = ""
    lyricist: str = ""
    lyric_source: str = ""

    @property
    def source_name(self) -> str:
        return SOURCE_NAMES.get(self.source, self.source)

    @property
    def track_label(self) -> str:
        if self.track <= 0:
            return ""
        return f"Track {self.track}" + (f" of {self.disc}" if self.disc > 1 else "")


@dataclass
class MatchResult:
    candidate: TagCandidate | None = None
    ranked: list[TagCandidate] = field(default_factory=list)
    cover: bytes = b""
    cover_mime: str = ""
    errors: dict[str, str] = field(default_factory=dict)


# ==================== HTTP ====================

def _client(timeout: float = 20.0, headers: dict | None = None):
    return _tag_transport.Client(timeout=timeout, headers=headers)


def _json(resp):
    text = (resp.text or "").strip()
    if text.startswith("MusicJsonCallback"):
        match = re.fullmatch(r"MusicJsonCallback[0-9]*\((.*)\);?", text, re.S)
        if match is None:
            raise _tag_transport.TagHTTPError("音乐响应包装无法核实")
        data = match[1].encode("utf-8")
    else:
        data = resp.content
    return _tag_transport.decode_json(data, _tag_transport.check)


def _list_result(value):
    if type(value) is not list or len(value) > 100 or any(type(item) is not dict for item in value):
        raise _tag_transport.TagHTTPError("音乐候选响应结构无法核实")
    return value


def referer_for(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "163" in host or "126.net" in host:
        return "https://music.163.com/"
    if "qq.com" in host or "gtimg.cn" in host:
        return "https://y.qq.com/"
    if "kugou" in host or "kgimg" in host:
        return "https://www.kugou.com/"
    if "kuwo" in host:
        return "https://www.kuwo.cn/"
    return ""


def _cover_host_allowed(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.rstrip(".").lower()
    return (host == "music.163.com" or host.endswith(".126.net")
            or host == "y.qq.com" or host.endswith(".qq.com")
            or host.endswith(".gtimg.cn") or host.endswith(".kugou.com")
            or host.endswith(".kgimg.com") or host.endswith(".kuwo.cn"))


# ==================== 网易云 weapi 加密 ====================

_NE_AES_KEY = b"0CoJUm6Qyw8W8jud"
_NE_AES_IV = b"0102030405060708"
_NE_RSA_EXP = 0x010001
_NE_RSA_MOD = int(
    "00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725"
    "152b3ab17a876aea8a5aa76d2e417629ec4ee341f56135fccf695280104e0312e"
    "cbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424d8"
    "13cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7", 16)
_NE_ALPHABET = string.ascii_letters + string.digits
_NE_COMMENT_PREFIX = "163 key(Don't modify):"
_NE_COMMENT_KEY = b"#14ljk_!\\]&0U<'("


def _aes_cbc_b64(data: bytes, key: bytes, iv: bytes) -> str:
    if AES is None:
        raise RuntimeError("缺少 pycryptodome，无法调用网易云加密接口")
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    return base64.b64encode(AES.new(key, AES.MODE_CBC, iv).encrypt(data)).decode()


def _rsa_encrypt(text: str) -> str:
    message = int.from_bytes(text[::-1].encode("ascii"), "big")
    cipher = pow(message, _NE_RSA_EXP, _NE_RSA_MOD)
    return format(cipher, "x").rjust(256, "0")


def _netease_encrypt(payload: dict) -> tuple[str, str]:
    secret = "".join(random.choice(_NE_ALPHABET) for _ in range(16))
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    first = _aes_cbc_b64(raw.encode("utf-8"), _NE_AES_KEY, _NE_AES_IV)
    params = _aes_cbc_b64(first.encode("ascii"), secret.encode("ascii"), _NE_AES_IV)
    return params, _rsa_encrypt(secret)






def _ne_headers() -> dict:
    return {
        "Host": "music.163.com",
        "Referer": "https://music.163.com",
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/webp,image/apng,*/*;q=0.8"),
        "X-Real-IP": f"112.88.{random.randint(0, 255)}.{random.randint(0, 255)}",
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _netease_search_raw(query: str, limit: int) -> list[dict]:
    params, enc_sec = _netease_encrypt({
        "s": query, "type": 1, "limit": limit, "total": "true", "offset": 0,
    })
    body = f"params={_urlencode(params)}&encSecKey={_urlencode(enc_sec)}"
    with _client(headers=_ne_headers()) as client:
        resp = client.post("https://music.163.com/weapi/cloudsearch/pc", content=body.encode("utf-8"))
    data = _json(resp)
    if type(data.get("code")) is not int or data["code"] != 200 or type(data.get("result")) is not dict:
        raise _tag_transport.TagHTTPError("网易云候选响应结构无法核实")
    result = data["result"]
    songs = result.get("songs")
    if songs is None and type(result.get("songCount")) is int and result["songCount"] == 0:
        songs = []
    return _list_result(songs)


def _urlencode(value: str) -> str:
    from urllib.parse import quote
    return quote(str(value), safe="")


def _people(connector: str, *variants) -> str:
    """Accept only explicit names, never stringify an ID or a response object."""
    for value in variants:
        if value is None or value == "":
            continue
        people = value if isinstance(value, list) else [value]
        if len(people) > 64:
            raise _tag_transport.TagHTTPError("音乐署名人数超过安全上限")
        names = []
        for person in people:
            name = person.get("name") if isinstance(person, dict) else person
            if type(name) is not str:
                continue
            if len(name) > 512 or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", name):
                raise _tag_transport.TagHTTPError("音乐署名格式无法核实")
            name = _catalog_text(name)
            if (name.strip(" -—_./？?") and not name.isdecimal() and name not in names
                    and name.casefold() not in {"null", "none", "未知", "暂无", "无", "unknown", "n/a"}
                    and not re.search(r"https?://|[<>]", name, re.I)):
                names.append(name)
        if names:
            result = connector.join(names)
            if len(result) > 512:
                raise _tag_transport.TagHTTPError("音乐署名超过安全上限")
            return result
    return ""


def _credits(item: dict, connector: str, album=None) -> dict:
    album = album or {}
    return {
        "albumartist": _people(connector, album.get("artists"), album.get("artist"),
                               album.get("singer"), album.get("ar"), item.get("albumArtist"),
                               item.get("albumArtists"), item.get("albumArtistName"),
                               item.get("album_artist"), item.get("albumartist"),
                               item.get("AlbumSingerName"), item.get("ALBUMARTIST")),
        "composer": _people(connector, item.get("composer"), item.get("composers"),
                            item.get("Composer"), item.get("COMPOSER")),
        "lyricist": _people(connector, item.get("lyricist"), item.get("lyricists"),
                            item.get("Lyricist"), item.get("LYRICIST")),
    }


def _published(*values) -> str:
    """Chinese catalogue timestamps represent Beijing dates, even on a US host."""
    result = ""
    for raw in values:
        if not ((type(raw) is str and len(raw) <= 64) or
                (type(raw) is int and 0 < raw <= 9999999999999)):
            continue
        text = str(raw).strip()
        if re.fullmatch(r"[1-9](?:[0-9]{8,9}|[0-9]{11,12})", text):
            seconds = int(text) // (1000 if len(text) >= 12 else 1)
            parsed = datetime.fromtimestamp(seconds, timezone(timedelta(hours=8))).date().isoformat()
        else:
            parsed = release_date(text)
        if parsed and (not result or parsed.startswith(result + "-")):
            result = parsed
            if len(result) == 10:
                break
    return result


def _netease_candidate(item: dict, connector: str) -> TagCandidate:
    album = item.get("al") or item.get("album") or {}
    artists = item.get("ar") or item.get("artists") or []
    names = [a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")]
    aliases = item.get("alia") or item.get("alias") or []
    year = _published(album.get("publishTime"), item.get("publishTime"))
    track = _to_int(item.get("no") or item.get("position") or 0)
    disc = _to_int(str(item.get("cd") or item.get("disc") or "").split("/")[0])
    cover = (album.get("picUrl") or "").replace("http://", "https://")
    if cover:
        cover = cover.split("?")[0]
    return TagCandidate(
        source="netease", source_id=str(item.get("id") or ""),
        title=str(item.get("name") or ""), artist=connector.join(names),
        album=str(album.get("name") or ""), year=year, track=track, disc=disc,
        comment="\n".join(str(a) for a in aliases if a),
        cover_url=cover, duration=_to_int(item.get("dt") or item.get("duration") or 0),
        netease_album_id=str(album.get("id") or ""),
        **_credits(item, connector, album),
    )


def search_netease(query: str, limit: int = 15, connector: str = DEFAULT_CONNECTOR) -> list[TagCandidate]:
    return [_netease_candidate(x, connector) for x in _netease_search_raw(query, limit)
            if isinstance(x, dict) and x.get("id")]


# ==================== QQ 音乐 ====================

_QQ_EMPTY_LYRIC = ("WzAwOjAwOjAwXeatpOatjOabsuS4uuayoeacieWhq+ivjeeahOe6r+mfs+S5kO+8"
                   "jOivt+aCq+aso+i1jw==")
_QQ_GENRES = {
    0: "流行", 1: "Pop", 2: "摇滚", 3: "民谣", 4: "电子", 5: "舞曲", 6: "说唱",
    7: "轻音乐", 8: "爵士", 9: "乡村", 10: "古典", 11: "R&B", 12: "古风",
    13: "影视原声", 14: "动漫", 15: "游戏", 16: "网络", 17: "实验", 18: "另类",
    19: "世界音乐", 20: "新世纪",
}


def _qq_headers() -> dict:
    return {
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        "referer": "https://i.y.qq.com/",
        "Content-Type": "application/json",
    }


def _qq_search_raw(query: str, limit: int, retries: int = 4) -> list[dict]:
    payload = {
        "req_0": {
            "method": "DoSearchForQQMusicDesktop",
            "module": "music.search.SearchCgiService",
            "param": {"search_type": 0, "query": query, "page_num": 1,
                      "num_per_page": limit},
        }
    }
    for attempt in range(retries):
        with _client(headers=_qq_headers()) as client:
            resp = client.post("https://u.y.qq.com/cgi-bin/musicu.fcg", json=payload)
        data = _json(resp)
        if isinstance(data, dict):
            req = data.get("req_0") or {}
            if req.get("code") == 2001 and attempt + 1 < retries:
                _tag_transport.pause(2 ** (attempt + 1))
                continue
            if type(req) is not dict or type(req.get("code")) is not int or req["code"] != 0:
                raise _tag_transport.TagHTTPError("QQ 音乐候选响应结构无法核实")
            songs = ((req.get("data") or {}).get("body") or {}).get("song") or {}
            return _list_result(songs.get("list") if isinstance(songs, dict) else None)
    return []


def _decode_html(text: str) -> str:
    return (str(text or "").replace("&amp;", "&").replace("&lt;", "<")
            .replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'"))


def _qq_candidate(item: dict, connector: str) -> TagCandidate:
    album = item.get("album") or {}
    singers = item.get("singer") or []
    names = [s.get("name", "") for s in singers if isinstance(s, dict) and s.get("name")]
    mid = str(album.get("mid") or "")
    cover = f"https://y.qq.com/music/photo_new/T002R800x800M000{mid}.jpg" if mid else ""
    genre_id = _to_int(item.get("genre") or 0)
    return TagCandidate(
        source="qq", source_id=str(item.get("id") or item.get("mid") or ""),
        qq_mid=str(item.get("mid") or ""),
        title=_decode_html(item.get("title") or item.get("name") or ""),
        original_title=_decode_html(item.get("name") or ""),
        artist=connector.join(names),
        album=_decode_html(album.get("name") or ""),
        year=_published(item.get("time_public"), album.get("time_public"), item.get("pubtime")),
        **_credits(item, connector, album),
        track=_to_int(item.get("index_album") or 0),
        disc=_to_int(item.get("index_cd") or 0),
        genre=_QQ_GENRES.get(genre_id, ""),
        comment=_decode_html(item.get("subtitle") or ""),
        cover_url=cover, duration=_to_int(item.get("interval") or 0) * 1000,
    )


def search_qq(query: str, limit: int = 15, connector: str = DEFAULT_CONNECTOR) -> list[TagCandidate]:
    out = []
    for item in _qq_search_raw(query, limit):
        if not isinstance(item, dict):
            continue
        cand = _qq_candidate(item, connector)
        if cand.source_id and cand.album:
            out.append(cand)
    return out


# ==================== 酷狗 ====================

def _kugou_headers() -> dict:
    return {
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/webp,image/apng,*/*;q=0.8"),
    }


def _kugou_search_raw(query: str, limit: int) -> list[dict]:
    with _client(headers=_kugou_headers()) as client:
        resp = client.get(
            "https://songsearch.kugou.com/song_search_v2",
            params={"keyword": query, "page": 1, "pagesize": limit,
                    "platform": "WebFilter", "tag": "em", "filter": 2,
                    "iscorrection": 1, "privilege_filter": 0})
    data = _json(resp)
    if type(data.get("status")) is not int or data["status"] != 1 or type(data.get("data")) is not dict:
        raise _tag_transport.TagHTTPError("酷狗候选响应结构无法核实")
    return _list_result(data["data"].get("lists"))


def _catalog_text(value) -> str:
    return _decode_html(re.sub(r"</?em>", "", str(value or ""))).strip()


def _kugou_cover(value) -> str:
    url = str(value or "").strip()
    if url.startswith("http://"):
        url = "https://" + url[7:]
    if not url.startswith("https://"):
        return ""
    return url.replace("{size}", "400")


def _kugou_candidate(item: dict, connector: str) -> TagCandidate:
    return TagCandidate(
        source="kugou",
        source_id=str(item.get("Audioid") or item.get("FileHash") or ""),
        kugou_hash=str(item.get("FileHash") or ""),
        title=_catalog_text(item.get("SongName")),
        artist=_catalog_text(item.get("SingerName")),
        album=_catalog_text(item.get("AlbumName")),
        year=_published(item.get("PublishTime"), item.get("ReleaseDate"), item.get("release_date"),
                        item.get("publish_time"), item.get("publishtime")),
        **_credits(item, connector),
        cover_url=_kugou_cover(item.get("Image")),
        duration=_to_int(item.get("Duration") or 0) * 1000,
    )


def search_kugou(query: str, limit: int = 15, connector: str = DEFAULT_CONNECTOR) -> list[TagCandidate]:
    out = []
    for item in _kugou_search_raw(query, limit):
        if not isinstance(item, dict):
            continue
        cand = _kugou_candidate(item, connector)
        if cand.source_id:
            out.append(cand)
    return out


# ==================== 酷我 ====================

def _kuwo_headers() -> dict:
    return {
        "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                   "image/webp,image/apng,*/*;q=0.8"),
        "referer": "https://kuwo.cn",
    }


def _kuwo_search_raw(query: str, limit: int) -> list[dict]:
    url = ("https://search.kuwo.cn/r.s?all={q}&client=kt&pn=0&rn={n}"
           "&ver=kwplayer_ar_9.2.3.2&vipver=1&show_copyright_off=1&newver=1"
           "&correct=1&ft=music&cluster=0&strategy=2012&encoding=utf8"
           "&rformat=json&vermerge=1&mobi=1&issubtitle=1").format(
               q=_urlencode(query), n=limit)
    with _client(headers=_kuwo_headers()) as client:
        resp = client.get(url)
    data = _json(resp)
    items = (data or {}).get("abslist")
    items = _list_result(items)
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("ALBUM"):
            out.append(item)
            continue
        children = item.get("SUBLIST")
        if isinstance(children, list):
            for child in children:
                if (isinstance(child, dict)
                        and child.get("SONGNAME") == item.get("SONGNAME")
                        and child.get("ARTISTID") == item.get("ARTISTID")
                        and child.get("ALBUM")):
                    out.append(child)
    return out


def _kuwo_cover(short: str) -> str:
    s = (short or "").strip()
    if not s:
        return ""
    s = re.sub(r"^\d+/", "500/", s)
    if s.startswith("http"):
        return s
    return "https://img2.kuwo.cn/star/albumcover/" + s.lstrip("/")


def _kuwo_candidate(item: dict, connector: str) -> TagCandidate:
    rid = re.sub(r"^MUSIC_", "", str(item.get("MUSICRID") or ""))
    return TagCandidate(
        source="kuwo", source_id=rid,
        title=_decode_html(item.get("SONGNAME") or ""),
        original_title=_decode_html(item.get("NAME") or ""),
        artist=_decode_html(item.get("ARTIST") or ""),
        album=_decode_html(item.get("ALBUM") or ""),
        year=_published(item.get("RELEASEDATE"), item.get("releaseDate"), item.get("pub")),
        **_credits(item, connector),
        duration=_to_int(item.get("DURATION") or 0) * 1000,
        cover_url=_kuwo_cover(item.get("web_albumpic_short") or ""),
    )


def search_kuwo(query: str, limit: int = 8, connector: str = DEFAULT_CONNECTOR) -> list[TagCandidate]:
    return [_kuwo_candidate(x, connector) for x in _kuwo_search_raw(query, limit)
            if isinstance(x, dict)]


# ==================== 歌词 ====================

def _netease_lyric(candidate: TagCandidate) -> tuple[str, str]:
    with _client(headers={"Referer": "https://music.163.com/",
                          "X-Requested-With": "XMLHttpRequest"}) as client:
        resp = client.get("https://music.163.com/api/song/lyric",
                          params={"os": "pc", "id": candidate.source_id,
                                  "lv": -1, "kv": -1, "tv": -1})
    data = _json(resp)
    if type(data.get("code")) is not int or data["code"] != 200:
        raise _tag_transport.TagHTTPError("网易云歌词响应结构无法核实")
    if not any(key in data for key in ("lrc", "nolyric", "uncollected")):
        raise _tag_transport.TagHTTPError("网易云歌词响应结构无法核实")
    for key in ("lrc", "tlyric"):
        if key in data and (type(data[key]) is not dict or type(data[key].get("lyric", "")) is not str):
            raise _tag_transport.TagHTTPError("网易云歌词响应结构无法核实")
    lyric = ((data.get("lrc") or {}).get("lyric") or "")
    trans = ((data.get("tlyric") or {}).get("lyric") or "")
    return ("" if lyric == "null" else lyric,
            "" if trans == "null" else trans)


def _qq_lyric(candidate: TagCandidate) -> tuple[str, str]:
    if not candidate.qq_mid:
        return "", ""
    with _client(headers={"Referer": "https://y.qq.com/"}) as client:
        resp = client.get("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
                          params={"songmid": candidate.qq_mid, "g_tk": 5381,
                                  "format": "json"})
    data = _json(resp)
    if (type(data.get("code")) is not int or data["code"] != 0
            or type(data.get("retcode")) is not int or data["retcode"] != 0
            or type(data.get("lyric")) is not str):
        raise _tag_transport.TagHTTPError("QQ 音乐歌词响应结构无法核实")
    encoded = data.get("lyric") or ""
    encoded_trans = data.get("trans") or ""
    if encoded == "null":
        encoded = ""
    if encoded_trans == "null":
        encoded_trans = ""
    if encoded == _QQ_EMPTY_LYRIC:
        return "", ""
    for value in (encoded, encoded_trans):
        if type(value) is not str:
            raise _tag_transport.TagHTTPError("QQ 音乐歌词编码无法核实")
        if value:
            try:
                base64.b64decode(value, validate=True).decode("utf-8")
            except Exception:
                raise _tag_transport.TagHTTPError("QQ 音乐歌词编码无法核实") from None
    lyric = _b64_text(encoded)
    trans = _b64_text(encoded_trans)
    return _decode_html(lyric), _decode_html(trans)


def _kugou_lyric(candidate: TagCandidate) -> tuple[str, str]:
    keyword = f"{candidate.title.strip()} - {candidate.artist.strip()}".strip(" -")
    if not candidate.kugou_hash:
        return "", ""
    with _client(headers=_kugou_headers()) as client:
        resp = client.get("https://m3ws.kugou.com/api/v1/krc/get_krc",
                          params={"keyword": keyword, "hash": candidate.kugou_hash,
                                  "timelength": candidate.duration})
    data = _json(resp)
    if type(data.get("data")) is not dict or type(data["data"].get("lrc")) is not str:
        raise _tag_transport.TagHTTPError("酷狗歌词响应结构无法核实")
    lrc = data["data"]["lrc"]
    return str(lrc), ""


def _kuwo_lyric(candidate: TagCandidate) -> tuple[str, str]:
    if not candidate.source_id:
        return "", ""
    with _client(headers=_kuwo_headers()) as client:
        resp = client.get("https://m.kuwo.cn/newh5/singles/songinfoandlrc",
                          params={"musicId": candidate.source_id})
    data = _json(resp)
    if type(data.get("data")) is not dict or type(data["data"].get("lrclist")) is not list:
        raise _tag_transport.TagHTTPError("酷我歌词响应结构无法核实")
    payload = data["data"]
    info = payload.get("songinfo") or {}
    if type(info) is not dict or ("pic" in info and type(info["pic"]) is not str):
        raise _tag_transport.TagHTTPError("酷我歌词封面结构无法核实")
    if info.get("pic"):
        candidate.cover_url = _kuwo_cover(str(info["pic"]).replace("http://", "https://"))
    lines = payload.get("lrclist") or []
    if len(lines) > 10_000:
        raise _tag_transport.TagHTTPError("歌词行数超过安全上限")
    grouped: dict[int, list[str]] = {}
    for line in lines:
        if type(line) is not dict or type(line.get("lineLyric")) is not str or type(line.get("time")) not in (str, int, float):
            raise _tag_transport.TagHTTPError("酷我歌词行结构无法核实")
        try:
            seconds = float(line["time"])
            if not math.isfinite(seconds) or not 0 <= seconds <= 86400:
                raise ValueError()
            ms = int(seconds * 1000)
        except (TypeError, ValueError, OverflowError):
            raise _tag_transport.TagHTTPError("酷我歌词时间无法核实") from None
        text = _decode_html(line["lineLyric"])
        grouped.setdefault(ms, []).append(text)
    if not grouped:
        return "", ""
    primary, trans = [], []
    for ms in sorted(grouped):
        texts = [t for t in grouped[ms] if t.strip()]
        if not texts:
            continue
        stamp = _fmt_lrc_time(ms)
        main = texts[0]
        others = texts[1:]
        if others and not _has_chinese(main) and _has_chinese(others[0]):
            main, others = others[0], [main] + others[1:]
        primary.append(f"{stamp}{main}")
        if others:
            trans.append(f"{stamp}{' '.join(others)}")
    return "\n".join(primary), "\n".join(trans)


@_tag_transport.bounded
def load_lyric(candidate: TagCandidate, *, strict=False) -> tuple[str, str]:
    """返回 (原文 LRC, 翻译 LRC)。"""
    try:
        if candidate.source == "netease":
            return _netease_lyric(candidate)
        if candidate.source == "qq":
            return _qq_lyric(candidate)
        if candidate.source == "kugou":
            return _kugou_lyric(candidate)
        if candidate.source == "kuwo":
            return _kuwo_lyric(candidate)
    except Exception:
        if strict:
            raise _tag_transport.TagHTTPError("歌词未能安全加载，请稍后重试") from None
        return "", ""
    return "", ""


def merge_lyrics(lyric: str, translated: str) -> str:
    """把翻译按时间轴插到原文下一行（musictag 的 MergeDownloadedLyrics 简化版）。"""
    if not translated:
        return lyric
    trans_map: dict[str, str] = {}
    for line in translated.splitlines():
        m = re.match(r"(\[[^\]]+\])(.*)", line.strip())
        if m and m.group(2).strip():
            trans_map[m.group(1)] = m.group(2).strip()
    if not trans_map:
        return lyric
    out = []
    for line in lyric.splitlines():
        out.append(line)
        m = re.match(r"(\[[^\]]+\])(.*)", line.strip())
        if m and m.group(1) in trans_map:
            out.append(f"{m.group(1)}{trans_map[m.group(1)]}")
    return "\n".join(out)


def _b64_text(value: str) -> str:
    if not value:
        return ""
    try:
        return base64.b64decode(value).decode("utf-8", "replace")
    except Exception:
        return value


def _json_text(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


def _fmt_lrc_time(ms: int) -> str:
    total, millis = divmod(max(0, int(ms)), 1000)
    m, s = divmod(total, 60)
    return f"[{m:02d}:{s:02d}.{millis // 10:02d}]"


def _has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


# ==================== 封面 ====================

@_tag_transport.bounded
def download_cover(url: str, timeout: float = 15.0, *, strict=False) -> tuple[bytes, str]:
    url = (url or "").strip()
    if not url or not _cover_host_allowed(url):
        if strict:
            raise _tag_transport.TagHTTPError("封面目标不在受控范围")
        return b"", ""
    headers = {"User-Agent": UA}
    ref = referer_for(url)
    if ref:
        headers["Referer"] = ref
    try:
        with _client(timeout=timeout, headers=headers) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return b"", ""
                declared = (resp.headers.get("content-length") or "").strip()
                if declared.isdigit() and int(declared) > _MAX_COVER_BYTES:
                    return b"", ""
                chunks = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > _MAX_COVER_BYTES:
                        return b"", ""
                    chunks.append(chunk)
                data = b"".join(chunks)
    except Exception:
        if strict:
            raise _tag_transport.TagHTTPError("封面未能安全加载，请稍后重试") from None
        return b"", ""
    if len(data) < 500:
        return b"", ""
    return _validate_cover(data)


def _validate_cover(data: bytes) -> tuple[bytes, str]:
    if not isinstance(data, bytes) or not 0 < len(data) <= _MAX_COVER_BYTES:
        return b"", ""
    try:
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                image_format = probe.format
                if image_format not in _COVER_MIMES:
                    return b"", ""
                if (probe.width <= 0 or probe.height <= 0
                        or probe.width * probe.height > _MAX_COVER_PIXELS):
                    return b"", ""
                probe.verify()
            if image_format == "WEBP":
                converted = _webp_to_jpeg(data)
                return (converted, "image/jpeg") if converted else (b"", "")
            with Image.open(io.BytesIO(data)) as source:
                source.load()
        return data, _COVER_MIMES[image_format]
    except Exception:
        return b"", ""


def _webp_to_jpeg(data: bytes) -> bytes:
    try:
        from PIL import Image
        if not isinstance(data, bytes) or not 0 < len(data) <= _MAX_COVER_BYTES:
            return b""
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if (source.format != "WEBP" or source.width <= 0
                        or source.height <= 0
                        or source.width * source.height > _MAX_COVER_PIXELS):
                    return b""
                source.load()
                with source.convert("RGB") as img:
                    out = io.BytesIO()
                    img.save(out, format="JPEG", quality=92)
        return out.getvalue()
    except Exception:
        return b""


# ==================== 相似度与排序 ====================

_ARTIST_SEP = re.compile(r"[/&,]|，|、")
_PUNCT = {"（": "(", "）": ")", "！": "!", "？": "?", "…": "...", "，": ",",
          "。": ".", "：": ":", "．": "."}


def normalize_for_match(text: str) -> str:
    text = str(text or "")
    for a, b in _PUNCT.items():
        text = text.replace(a, b)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[:] +", ":", text)
    text = re.sub(r"[,] +", ",", text)
    text = re.sub(r"[.] +", ".", text)
    text = re.sub(r"[!] +", "!", text)
    text = re.sub(r"[?] +", "?", text)
    text = re.sub(r" +[/]", "/", text)
    text = re.sub(r"[/] +", "/", text)
    text = re.sub(r" {2,}", " ", text)
    return text.strip().lower()


def _levenshtein(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (0 if ca.upper() == cb.upper() else 1)))
        prev = cur
    return prev[-1]


def text_similarity(reference: str, candidate: str) -> float:
    max_len = max(len(reference or ""), len(candidate or ""))
    if max_len <= 0:
        return 0.0
    return 1.0 - _levenshtein(reference or "", candidate or "") / max_len


def artist_similarity(reference: str, candidate: str) -> float:
    sim = text_similarity(reference, candidate)
    if sim >= 0.6:
        return sim
    parts = [p for p in _ARTIST_SEP.split(candidate or "") if p.strip()]
    if len(parts) > 1:
        for part in parts:
            sim = max(text_similarity(reference, part) - 0.01, sim)
    return sim


def calculate_scores(title: str, artist: str, album: str,
                     cand: TagCandidate) -> tuple[float, float, float]:
    t = normalize_for_match(title)
    a = normalize_for_match(artist)
    al = normalize_for_match(album)
    ct = normalize_for_match(cand.title)
    ca = normalize_for_match(cand.artist)
    cal = normalize_for_match(cand.album)
    co = normalize_for_match(cand.original_title)
    if not a:
        # 目标没有艺术家：把「标题 艺术家 / 艺术家 标题」也纳入标题比较
        title_only = ct
        ct = f"{title_only} {ca}".strip()
        variants = [title_only, f"{ca} {title_only}".strip()]
        if co:
            variants += [co, f"{co} {ca}".strip(), f"{ca} {co}".strip()]
        ca = ""
        title_score = max([text_similarity(t, ct)] + [text_similarity(t, v) for v in variants if v])
    else:
        title_score = text_similarity(t, ct)
        for alt in (co,):
            if alt:
                title_score = max(title_score, text_similarity(t, alt))
    artist_score = artist_similarity(a, ca)
    album_score = text_similarity(al, cal)
    return title_score, artist_score, album_score


def _contains_either_way(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a in b or b in a)


def _is_instrumental(title: str) -> bool:
    t = (title or "").lower()
    return any(k in t for k in ("instrumental", "off vocal", "伴奏", "纯音乐"))


def rank_candidates(candidates: list[TagCandidate], title: str, artist: str,
                    album: str, used_filename: bool = False) -> list[TagCandidate]:
    if not candidates:
        return []
    for cand in candidates:
        cand.scores = calculate_scores(title, artist, album, cand)
    ranked = sorted(candidates, key=lambda c: (
        -c.scores[0], -c.scores[1], -c.scores[2],
        c.source_order, c.search_pass, c.result_order))
    ranked = _promote_best(ranked, title, artist, album)
    if used_filename and " - " in (title or ""):
        ranked = _filename_fallback(ranked, title)
    return ranked


def _promote_best(ranked: list[TagCandidate], title: str, artist: str,
                  album: str) -> list[TagCandidate]:
    if not ranked:
        return ranked
    t = normalize_for_match(title)
    a = normalize_for_match(artist)
    al = normalize_for_match(album)
    best = ranked[0]
    best_title = normalize_for_match(best.title)
    best_comp = normalize_for_match(best.original_title or best.title)
    best_artist = normalize_for_match(best.artist)

    def move_to_front(idx: int) -> list[TagCandidate]:
        return [ranked[idx]] + ranked[:idx] + ranked[idx + 1:]

    # 伴奏/纯音乐变体：优先换回非伴奏母版
    if not _is_instrumental(t) and _is_instrumental(best_title):
        for i, cand in enumerate(ranked[1:], 1):
            ct = normalize_for_match(cand.title)
            if (not _is_instrumental(ct)
                    and normalize_for_match(cand.artist) == best_artist
                    and ct and best_title.startswith(ct)):
                return move_to_front(i)

    if a:
        # 艺术家不够强时，优先提升「艺术家强匹配 + 标题/专辑命中」的候选
        if ranked[0].scores[1] < 0.8:
            for i, cand in enumerate(ranked[1:], 1):
                if cand.scores[1] < 0.8:
                    continue
                ct = normalize_for_match(cand.title)
                ccomp = normalize_for_match(cand.original_title or cand.title)
                cal = normalize_for_match(cand.album)
                if _contains_either_way(ccomp, t) and cal and al and _contains_either_way(cal, al):
                    return move_to_front(i)
            for i, cand in enumerate(ranked[1:], 1):
                if cand.scores[1] < 0.8:
                    continue
                ccomp = normalize_for_match(cand.original_title or cand.title)
                if _contains_either_way(ccomp, t):
                    return move_to_front(i)
        # 当前最佳标题/专辑与目标明显不符，而后面有强艺术家候选
        if (not _contains_either_way(best_comp, t)
                and ranked[0].scores[0] < 0.8):
            for i, cand in enumerate(ranked[1:], 1):
                if (cand.scores[1] >= 0.8
                        and _contains_either_way(normalize_for_match(cand.artist), a)
                        and _contains_either_way(normalize_for_match(cand.original_title or cand.title), t)):
                    return move_to_front(i)
    if al:
        # 专辑命中优先
        for i, cand in enumerate(ranked):
            cal = normalize_for_match(cand.album)
            ccomp = normalize_for_match(cand.original_title or cand.title)
            if cal and _contains_either_way(cal, al) and _contains_either_way(ccomp, t):
                if i:
                    return move_to_front(i)
                break
    return ranked


def _filename_fallback(ranked: list[TagCandidate], filename_title: str) -> list[TagCandidate]:
    """文件名是「艺术家 - 标题」时，按拆分后的标题/艺术家再排一次；可信才采用。"""
    parts = filename_title.split(" - ", 1)
    if len(parts) != 2:
        return ranked
    artist_part, title_part = parts[0].strip(), parts[1].strip()
    if not artist_part or not title_part:
        return ranked
    fb = []
    for cand in ranked:
        cand.scores = calculate_scores(title_part, artist_part, "", cand)
        fb.append(cand)
    fb.sort(key=lambda c: (-c.scores[0], -c.scores[1], -c.scores[2],
                           c.source_order, c.search_pass, c.result_order))
    fb = _promote_best(fb, title_part, artist_part, "")
    best = fb[0]
    title_ok = (_contains_either_way(title_part.lower(), best.title.lower())
                and best.scores[0] >= 0.5)
    artist_ok = (_contains_either_way(artist_part.lower(), best.artist.lower())
                 and best.scores[1] >= 0.5)
    strong = best.scores[0] >= 0.8 and best.scores[1] >= 0.8
    return fb if (title_ok and artist_ok) or strong else ranked


# ==================== 多源搜索 ====================

_SOURCE_FUNCS = {
    "netease": search_netease,
    "qq": search_qq,
    "kugou": search_kugou,
    "kuwo": search_kuwo,
}


@_tag_transport.bounded
def search_tracks(title: str, artist: str = "", album: str = "",
                  sources: list[str] | None = None, *, used_filename: bool = False,
                  connector: str = DEFAULT_CONNECTOR,
                  errors: dict | None = None,
                  progress=None) -> list[TagCandidate]:
    """多源多趟搜索并排序（对齐 musictag SearchCurrentContextTracks）。"""
    if (type(title) is not str or type(artist) is not str or type(album) is not str
            or type(connector) is not str or not 1 <= len(connector) <= 8
            or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", connector)
            or any(len(value) > 512 or any(ord(c) < 32 for c in value) for value in (title, artist, album))
            or (sources is not None and (type(sources) is not list or not sources
                or any(type(source) is not str or source not in _SOURCE_FUNCS for source in sources)))):
        raise _tag_transport.TagHTTPError("音乐查询条件无效")
    sources = [s for s in (sources or DEFAULT_SOURCES) if s in _SOURCE_FUNCS]
    title = (title or "").strip()
    artist = (artist or "").strip()
    album = (album or "").strip()
    if not title:
        return []

    seen: set[tuple[str, str]] = set()
    all_candidates: list[TagCandidate] = []
    pass_no = 0

    for order, source in enumerate(sources):
        func = _SOURCE_FUNCS[source]
        queries: list[tuple[str, int]] = []
        if source in ("netease", "qq"):
            queries.append((f"{title} {artist}".strip(), 15))
            if artist:
                queries.append((title, 10))
            if album and album != title:
                queries.append((f"{album} {artist}".strip(), 8))
        elif source == "kuwo":
            queries.append((f"{title} {artist}".strip(), 8))
        else:  # kugou
            queries.append((f"{title} {artist}".strip(), 15))
            if artist:
                queries.append((title, 10))

        got_any = False

        def run_query(query: str, limit: int, q_index: int):
            nonlocal got_any
            _tag_transport.check()
            if not query:
                return
            if progress:
                try:
                    progress(f"搜索 {SOURCE_NAMES.get(source, source)}：{query}")
                except Exception:
                    pass
            try:
                results = func(query, limit, connector)
            except Exception as exc:
                if errors is not None:
                    errors[source] = f"{type(exc).__name__}: {exc}"
                results = []
            _tag_transport.check()
            if len(results) > 100 or len(all_candidates) + len(results) > 200:
                raise _tag_transport.TagHTTPError("音乐候选数量超过安全上限")
            for r_index, cand in enumerate(results):
                if any(type(getattr(cand, field)) is not str or len(getattr(cand, field)) > 512 for field in ("title", "artist", "album")):
                    raise _tag_transport.TagHTTPError("候选文字超过安全上限")
                key = (cand.source, cand.source_id)
                if not cand.source_id or key in seen:
                    continue
                seen.add(key)
                cand.source_order = order
                cand.search_pass = pass_no + q_index
                cand.result_order = r_index
                all_candidates.append(cand)
                got_any = True

        for q_index, (query, limit) in enumerate(queries):
            run_query(query, limit, q_index)
        # 酷我：首趟无结果时按「专辑 + 艺术家」再搜一次（musictag 行为）
        if source == "kuwo" and not got_any and album and album != title:
            run_query(f"{album} {artist}".strip(), 8, len(queries))
        pass_no += len(queries) + (1 if source == "kuwo" else 0)

    return rank_candidates(all_candidates, title, artist, album, used_filename)


@_tag_transport.bounded
def auto_match(title: str, artist: str = "", album: str = "",
               sources: list[str] | None = None, *, used_filename: bool = False,
               need_lyric: bool = True, need_cover: bool = True,
               connector: str = DEFAULT_CONNECTOR,
               progress=None) -> MatchResult:
    errors: dict[str, str] = {}
    ranked = search_tracks(title, artist, album, sources, used_filename=used_filename,
                           connector=connector, errors=errors, progress=progress)
    result = MatchResult(ranked=ranked, errors=errors)
    if not ranked:
        return result
    best = _complete_credits(ranked)
    result.candidate = best

    if need_lyric:
        # 最佳候选无歌词或歌词来源失败时，按同歌（标题 + 艺术家一致）依次尝试其它来源
        sources_tried = set()
        for cand in [best] + [c for c in ranked[1:] if _same_song(c, best)]:
            if cand.source in sources_tried:
                continue
            sources_tried.add(cand.source)
            if len(sources_tried) > 4:
                break
            if progress:
                progress(f"获取歌词：{cand.title}")
            lyric, translated = load_lyric(cand)
            if lyric:
                # A lyric fallback can be a reissue. Its album, track number,
                # artwork and date must not replace the winning recording.
                best.lyric = merge_lyrics(lyric, translated)
                best.lyric_trans = translated
                best.lyric_source = cand.source
                break

    if need_cover:
        urls = []
        for cand in [best] + [c for c in ranked[1:] if _same_track(c, best)]:
            if cand.cover_url and cand.cover_url not in urls:
                urls.append(cand.cover_url)
        for url in urls[:2]:
            if progress:
                progress(f"下载封面：{best.title}")
            data, mime = download_cover(url)
            if data:
                result.cover, result.cover_mime = data, mime
                break
    return result


def _complete_credits(ranked: list[TagCandidate]) -> TagCandidate:
    """Only use unambiguous fields from an exact, duration-checked recording."""
    best = replace(ranked[0])
    if not (best.title and best.artist and best.album and best.duration > 0):
        return best
    same = [c for c in ranked[1:] if c.source != best.source and _same_track(c, best)
            and c.duration > 0 and abs(c.duration - best.duration) <= 2000
            and not (best.track and c.track and best.track != c.track)
            and not (best.disc and c.disc and best.disc != c.disc)
            and (c.year.startswith(best.year) or best.year.startswith(c.year))]
    dates = {c.year for c in same if c.year}
    if dates:
        full = max(dates, key=len)
        if not all(full.startswith(value) for value in dates):
            return best
        if len(full) > len(best.year):
            best.year = full
    for key in ("albumartist", "composer", "lyricist"):
        if not getattr(best, key):
            names = {getattr(c, key) for c in same if getattr(c, key)}
            if len(names) == 1:
                setattr(best, key, names.pop())
    return best


def _same_track(a: TagCandidate, b: TagCandidate) -> bool:
    return (normalize_for_match(a.title) == normalize_for_match(b.title)
            and normalize_for_match(a.artist) == normalize_for_match(b.artist)
            and normalize_for_match(a.album) == normalize_for_match(b.album))


def _same_song(a: TagCandidate, b: TagCandidate) -> bool:
    return (normalize_for_match(a.title) == normalize_for_match(b.title)
            and normalize_for_match(a.artist) == normalize_for_match(b.artist))


# ==================== 工具 ====================

def _to_int(value) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def format_duration(ms: int) -> str:
    total = max(0, int(ms or 0)) // 1000
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"

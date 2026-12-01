"""
======================================================================
  番茄音乐 / 番茄畅听 (m.novelfm.com) 抓取器
  入口: App 分享短链 → Goofy SSR 分享页 → window._ROUTER_DATA
======================================================================

平台没有开放的 Web 搜索接口，SSR 应用只暴露 music-share 一个真实路由，
因此本适配器只做「分享口令 / 分享链接 → 单曲详情」，不提供搜索、歌单、
专辑与歌手主页。

短链 302 到 m.changdunovel.com/ug-ssr/pages/music-share，页面内嵌的
window._ROUTER_DATA 里 pageData 直接含成品音源直链、封面、逐字歌词与
曲目元数据，不需要登录、不需要 App 凭据、不涉及任何加密媒体格式。

实测该平台只分发单一音质档：AAC-LC / 44.1kHz / 立体声 / 128kbps，
封装为 ftyp=M4A 的纯音频 mp4。直链 query 里的 qs / br / mime_type 与
x-tos-process 媒体处理参数均被服务端忽略，不存在更高码率可选。
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlsplit

from ..base_scraper import BaseScraper
from ..models import FileInfo, SongInfo
from ..utils import get_client, make_headers

PLATFORM = "novelfm"
PLATFORM_NAME = "番茄音乐"

SHORT_HOST = "m.novelfm.com"
LONG_HOST = "m.changdunovel.com"

# 分享口令正文里混有书名号、emoji、€ 口令码，正则只抓链接本体。
_SHORT_RE = re.compile(
    r"(?:https?://)?m\.novelfm\.com/s/(?P<code>[A-Za-z0-9_-]{4,64})/?",
    re.IGNORECASE)
_LONG_RE = re.compile(
    r"https?://m\.changdunovel\.com/ug-ssr/pages/music-share\?[^\s\"'<>]+",
    re.IGNORECASE)
_CODE_RE = re.compile(r"[A-Za-z0-9_-]{4,64}")
_ROUTER_RE = re.compile(
    r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*;?\s*</script>",
    re.DOTALL)

_SAFE_HOSTS = (
    (SHORT_HOST, "novelfm.com"),
    (LONG_HOST, "changdunovel.com"),
)


class ShareParseError(ValueError):
    """番茄音乐分享链接解析失败（对外显示中文提示）。"""


def extract_share_url(text: str) -> str:
    """从整段分享口令 / 纯链接里提取可直接请求的分享页 URL。

    优先返回规范化的短链（短链会由服务端 302 带上完整 share_id 等参数，
    比自己拼 music-share URL 更可靠）；只有长链时原样返回。
    """
    if not isinstance(text, str):
        return ""
    short = _SHORT_RE.search(text)
    if short:
        return f"https://{SHORT_HOST}/s/{short.group('code')}/"
    long = _LONG_RE.search(text)
    if long:
        return long.group(0).rstrip(".,;，。；、")
    return ""


def normalize_share_url(value: str) -> str:
    """把 song_id / 输入统一还原为可请求的分享页 URL。"""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if _CODE_RE.fullmatch(value):
        return f"https://{SHORT_HOST}/s/{value}/"
    found = extract_share_url(value)
    if not found:
        return ""
    try:
        parts = urlsplit(found)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or parts.username or parts.password \
            or parts.port not in {None, 80, 443}:
        return ""
    if not any(host == item or host.endswith("." + item)
               for pair in _SAFE_HOSTS for item in pair):
        return ""
    return found


def share_code(text: str) -> str:
    """短链里的一段 code；长链输入返回空串。"""
    url = extract_share_url(text)
    match = re.fullmatch(
        rf"https://{re.escape(SHORT_HOST)}/s/([A-Za-z0-9_-]{{4,64}})/", url)
    return match.group(1) if match else ""


def lyric_to_lrc(raw: str) -> str:
    """平台逐字歌词 → 标准 LRC。

    原始形如 ``[850,1910]<0,240,0>编<240,210,0>曲：...``，
    每行开头是 [起始毫秒, 持续毫秒]，尖括号段是逐字时间轴。
    """
    if not isinstance(raw, str) or not raw.strip():
        return ""
    lines = []
    for line in raw.split("\n"):
        head = re.match(r"\[(\d+),(\d+)\](.*)", line)
        if not head:
            continue
        text = re.sub(r"<[^>]*>", "", head.group(3)).strip()
        if not text:
            continue
        ms = int(head.group(1))
        minutes, seconds = divmod(ms, 60000)
        lines.append(f"[{minutes:02d}:{seconds / 1000:05.2f}]{text}")
    return "\n".join(lines)


def _page_data(html: str) -> dict:
    match = _ROUTER_RE.search(html)
    if not match:
        raise ShareParseError("番茄音乐分享页结构已变化，请更新后重试")
    import json
    try:
        route = json.loads(match.group(1))
    except (ValueError, TypeError) as exc:
        raise ShareParseError("番茄音乐分享页数据解析失败") from exc
    loader = route.get("loaderData") if isinstance(route, dict) else None
    entry = loader.get("music-share_page") if isinstance(loader, dict) else None
    page = entry.get("pageData") if isinstance(entry, dict) else None
    if not isinstance(page, dict) or not isinstance(page.get("api_book_info"), dict):
        raise ShareParseError("番茄音乐分享链接已失效或未返回歌曲信息")
    return page


def fetch_share_page(url: str, client=None) -> dict:
    """请求分享页并返回 pageData。client 可注入以便离线测试。"""
    if not url:
        raise ShareParseError("缺少番茄音乐分享链接")
    headers = make_headers(referer=f"https://{SHORT_HOST}/")

    def request(session):
        try:
            response = session.get(url, headers=headers)
        except Exception as exc:
            raise ShareParseError("番茄音乐分享页请求失败，请检查网络后重试") from exc
        if getattr(response, "status_code", 0) != 200:
            raise ShareParseError("番茄音乐分享链接已失效，请重新复制分享口令")
        html = getattr(response, "text", "") or ""
        if len(html) > 2_000_000:
            raise ShareParseError("番茄音乐分享页响应异常，请稍后重试")
        return _page_data(html)

    if client is not None:
        return request(client)
    try:
        with get_client(timeout=30) as session:
            return request(session)
    except ShareParseError:
        raise
    except Exception as exc:
        raise ShareParseError("番茄音乐分享页请求失败，请检查网络后重试") from exc


def _safe_https_url(value) -> str:
    """只接受番茄官方 HTTPS 直链，拒绝内嵌凭据 / 异常端口 / 非白名单域。"""
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower().rstrip(".")
    if (parts.scheme != "https" or parts.username or parts.password
            or parts.port not in {None, 443}):
        return ""
    if any(host == suffix or host.endswith("." + suffix)
           for suffix in ("novelfmvod.com", "novelfmpic.com")):
        return value
    return ""


def song_from_page(page: dict, share_url: str) -> SongInfo:
    """把 SSR pageData 映射为 SongInfo；音质如实标注为 128k AAC。"""
    book = page.get("api_book_info") or {}
    video = page.get("video_info") or {}
    common = book.get("common_book_info") or {}
    authors = book.get("author_infos") or []
    author = authors[0] if isinstance(authors, list) and authors else {}
    if not isinstance(author, dict):
        author = {}

    name = str(book.get("name") or book.get("book_name") or "").strip()
    singer = str(book.get("author") or author.get("name") or "").strip()
    if not name:
        raise ShareParseError("番茄音乐分享页未返回歌曲名称")

    main_url = _safe_https_url(video.get("main_url"))
    back_url = _safe_https_url(video.get("back_url"))
    cover = _safe_https_url(book.get("audio_thumb_uri") or page.get("audio_thumb_uri_webp"))
    # webp 备用封面可能落在 p3-novelfm-sign 域名，同样受白名单保护
    if not cover:
        cover = _safe_https_url(page.get("audio_thumb_uri_webp"))

    book_id = str(book.get("book_id") or book.get("id") or "").strip()
    code = share_code(share_url)
    song_id = code or share_url
    files = []
    if main_url:
        files.append(FileInfo(quality="128k AAC", size=0, extension="m4a",
                              bitrate=128000, sr=44100, url=main_url))

    return SongInfo(
        song_id=song_id,
        song_name=name,
        title=name,
        singer=singer,
        singer_id=str(author.get("author_id") or ""),
        album_name=str(common.get("album_title") or ""),
        album_id="",  # 平台不返回专辑 ID，留空避免误触发跨专辑补搜
        duration=0,   # SSR 不含时长；下载后由媒体头识别
        lyrics=lyric_to_lrc(page.get("lyric_info")),
        cover_url=cover,
        play_url=main_url,
        files=files,
        platform=PLATFORM,
        platform_name=PLATFORM_NAME,
        url=share_url,
        extra={
            "novelfm_share_url": share_url,
            "novelfm_book_id": book_id,
            "novelfm_main_url": main_url,
            "novelfm_back_url": back_url,
            "novelfm_quality": "128k AAC-LC / 44.1kHz / stereo",
            "novelfm_quality_note": "平台仅分发 128k AAC-LC，无更高音质档位",
            "novelfm_can_download": bool(page.get("can_download")),
        },
    )


class NovelfmScraper(BaseScraper):
    platform = PLATFORM
    platform_name = PLATFORM_NAME

    # ------------------------------------------------------------------
    @staticmethod
    def extract_song_id(text: str) -> str:
        code = share_code(text)
        return code or extract_share_url(text)

    def resolve_song_id(self, text: str) -> str:
        """短链收敛为 code，长链保留为 URL，二者都能被 get_song_detail 使用。"""
        return self.extract_song_id(text)

    @staticmethod
    def extract_playlist_id(text: str) -> str:
        raise NotImplementedError

    def search_song(self, keyword: str, page: int = 1, limit: int = 10) -> list[SongInfo]:
        """番茄音乐没有开放 Web 搜索接口；搜索统一返回空，不伪造结果。

        用户入口是「单曲解析」：粘贴 App 分享口令或分享链接。
        """
        return []

    def get_song_detail(self, song_id: str) -> Optional[SongInfo]:
        share_url = normalize_share_url(song_id)
        if not share_url:
            raise ShareParseError("请输入番茄音乐分享链接或 m.novelfm.com/s/ 短链 code")
        page = fetch_share_page(share_url)
        return song_from_page(page, share_url)

    def get_play_url(self, song_id: str) -> str:
        try:
            page = fetch_share_page(normalize_share_url(song_id))
        except ShareParseError:
            return ""
        return _safe_https_url((page.get("video_info") or {}).get("main_url"))

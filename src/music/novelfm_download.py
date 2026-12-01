"""番茄音乐下载适配：下载前重新解析分享页，取带新鲜签名的官方音频直链。

平台只分发 128k AAC-LC（M4A），没有 320k / 无损档位。指定更高音质时
明确报错，不静默降档、不虚构码率、不二次转码冒充高音质。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from .models import SongInfo
from .scrapers.novelfm import (
    ShareParseError, _safe_https_url, fetch_share_page, normalize_share_url,
)


@dataclass
class NovelfmUrlDetails:
    url: str = ""
    ext: str = ""
    quality: str = ""
    error: str = ""
    is_preview: bool = False


def _audio_url(value) -> str:
    """音频直链只允许 novelfmvod.com，避免把封面 CDN 当成音频下载。"""
    url = _safe_https_url(value)
    if not url:
        return ""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return url if host == "novelfmvod.com" or host.endswith(".novelfmvod.com") else ""


def resolve_novelfm_url(song: SongInfo, quality: str = "highest") -> NovelfmUrlDetails:
    quality = quality or "highest"
    if quality not in {"highest", "128k", "default"}:
        return NovelfmUrlDetails(error="番茄音乐仅提供 128k AAC，无更高音质档位")
    extra = song.extra if isinstance(song.extra, dict) else {}
    share_url = normalize_share_url(extra.get("novelfm_share_url") or song.song_id or "")
    if not share_url:
        return NovelfmUrlDetails(error="番茄音乐分享链接无效，请重新解析歌曲")
    try:
        page = fetch_share_page(share_url)
    except ShareParseError as exc:
        return NovelfmUrlDetails(error=str(exc))
    video = page.get("video_info") or {}
    url = _audio_url(video.get("main_url")) or _audio_url(video.get("back_url"))
    if not url:
        return NovelfmUrlDetails(error="番茄音乐未返回可下载的音频直链，请重新复制分享口令")
    return NovelfmUrlDetails(url=url, ext=".m4a", quality="128kbps")

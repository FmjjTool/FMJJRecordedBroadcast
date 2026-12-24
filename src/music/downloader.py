"""
音乐下载用例：统一选择最高可用档，并保留平台实际返回的音质与试听状态。

平台授权与文件定位由适配器处理；指定档位不静默降低，自动换源保留音质要求。
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from typing import Optional

from .models import SongInfo
from .utils import get_client, make_headers, safe_json, kuwo_secret, kuwo_web_token, KUWO_COOKIE_KEY


@dataclass
class DownloadResult:
    success: bool = False
    file_path: str = ""
    error_message: str = ""
    is_preview: bool = False
    quality: str = ""
    via_platform: str = ""  # 换源成功时记录实际提供文件的平台
    error_code: str = ""
    warning_message: str = ""


@dataclass
class _UrlResult:
    url: str = ""
    ext: str = "mp3"
    error: str = ""
    is_preview: bool = False
    quality: str = ""
    referer: str = ""


_PREVIEW_SECONDS = 15  # 短于此且原曲更长 → 视为试听片段


def _safe_name(text: str, maxlen: int = 80) -> str:
    from toolbox.utils import sanitize_filename
    return sanitize_filename(text, maxlen, "未知", collapse_ws=False)


def _detect_preview(content: bytes, expected_seconds: int) -> bool:
    if expected_seconds <= 30:
        return False
    try:
        import io
        import mutagen
        audio = mutagen.File(io.BytesIO(content))
        real = audio.info.length
    except Exception:
        # 无法解析时长时，按大小粗判：128k 试听约 180KB
        return expected_seconds > 60 and len(content) < 400_000
    return real < _PREVIEW_SECONDS or real + 5 < expected_seconds * 0.5


def normalize_quality(quality: str = "") -> str:
    """兼容桌面旧值及 Web 音质值；空值统一为最高可用。"""
    value = str(quality or "").strip().lower()
    value = {"": "highest", "default": "highest", "lossless": "flac",
             "exhigh": "320k", "higher": "192k", "standard": "128k",
             "sq": "320k", "hq": "192k", "lq": "128k",
             "128": "128k", "320": "320k"}.get(value, value)
    if value not in {"highest", "flac", "320k", "192k", "128k"}:
        raise ValueError("不支持该音质，请重新选择")
    return value


def _quality_matches(requested: str, ext: str, actual: str) -> bool:
    if requested == "highest":
        return True
    lossless = ext.lower() in (".flac", ".ape") and actual.upper() == ext[1:].upper()
    if requested == "flac":
        return lossless
    if lossless:
        return True
    rate = re.search(r"(\d+(?:\.\d+)?)\s*k", actual, re.I)
    return bool(rate and float(rate.group(1)) >= int(requested[:-1]) * 0.95)


def _audio_details(content: bytes, ext: str) -> tuple[str, str]:
    """从媒体头确认格式/码率，不以所选音质冒充实际音质。"""
    import io
    import mutagen
    if content.startswith(b"fLaC"):
        ext = ".flac"
    elif content.startswith(b"MAC "):
        ext = ".ape"
    elif content.startswith(b"OggS"):
        ext = ".ogg"
    elif content.startswith(b"RIFF") and content[8:12] == b"WAVE":
        ext = ".wav"
    elif len(content) > 1 and content[0] == 255 and content[1] & 246 == 240:
        ext = ".aac"
    elif content.startswith(b"ID3") or (len(content) > 1 and content[0] == 255 and content[1] & 224 == 224):
        ext = ".mp3"
    elif content[4:8] == b"ftyp":
        ext = ".m4a"
    try:
        if ext == ".aac":
            from mutagen.aac import AAC
            audio = AAC(io.BytesIO(content))
        else:
            audio = mutagen.File(io.BytesIO(content))
        if audio is not None:
            kinds = {"FLAC": ".flac", "MonkeysAudio": ".ape", "MP3": ".mp3",
                     "MP4": ".m4a", "AAC": ".aac", "ASF": ".wma", "WAVE": ".wav"}
            ext = kinds.get(type(audio).__name__, ext)
            if ext in (".flac", ".ape"):
                return ext, ext[1:].upper()
            rate = getattr(audio.info, "bitrate", 0) or 0
            if rate:
                return ext, f"{round(rate / 1000)}kbps"
            return ext, ext[1:].upper()
    except Exception:
        pass
    return ext, ""


def _save(content: bytes, base_name: str, ext: str, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{base_name}{ext}")
    i = 1
    while os.path.exists(path):
        path = os.path.join(out_dir, f"{base_name}({i}){ext}")
        i += 1
    with open(path, "wb") as f:
        f.write(content)
    return path


_COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _download_cover(cover_url: str, referer: str, audio_path: str) -> str:
    """下载封面存为与音频同名的图片文件；失败静默，不影响歌曲下载。"""
    if not cover_url:
        return ""
    from urllib.parse import urlparse
    ext = os.path.splitext(urlparse(cover_url).path)[1].lower()
    if ext not in _COVER_EXTS:
        ext = ".jpg"
    path = os.path.splitext(audio_path)[0] + ext
    if os.path.exists(path):
        return path
    from .netease_fallback_transport import fallback_scope_active
    if fallback_scope_active():
        return _download_netease_cover(cover_url, referer, audio_path, ext)
    try:
        with get_client(timeout=15) as client:
            resp = client.get(cover_url, headers=make_headers(referer=referer))
        if resp.status_code != 200 or len(resp.content) < 100:
            return ""
        with open(path, "wb") as f:
            f.write(resp.content)
        return path
    except Exception:
        return ""


def _download_to(url: str, referer: str, base_name: str, ext: str, out_dir: str,
                 expected_seconds: int = 0, requested_quality: str = "highest") -> DownloadResult:
    from .netease_fallback_transport import fallback_scope_active
    if fallback_scope_active():
        return _stream_netease_fallback(url, referer, base_name, out_dir,
                                        expected_seconds, requested_quality)
    try:
        with get_client(timeout=60) as client:
            resp = client.get(url, headers=make_headers(referer=referer))
    except Exception:
        return DownloadResult(error_message="音频下载失败：网络连接不可用，请稍后重试")
    if resp.status_code != 200 or len(resp.content) < 1024:
        return DownloadResult(error_message=f"直链获取失败(HTTP {resp.status_code})")
    if resp.content.lstrip()[:1] in (b"<", b"{", b"["):
        return DownloadResult(error_message="下载失败：平台返回了错误页面，请稍后重试")
    ext, actual = _audio_details(resp.content, ext)
    if not actual:
        return DownloadResult(error_message="下载失败：无法识别平台返回的音频文件，请稍后重试")
    if not _quality_matches(requested_quality, ext, actual):
        return DownloadResult(error_message="下载失败：实际文件未达到所选音质，请选择最高可用或其他档位")
    preview = _detect_preview(resp.content, expected_seconds)
    path = _save(resp.content, base_name, ext, out_dir)
    return DownloadResult(success=True, file_path=path, is_preview=preview, quality=actual)


# ---------------------------------------------------------------------------
# 各平台直链解析


def _url_kugou(song: SongInfo, quality: str) -> _UrlResult:
    from .kugou_download import resolve_kugou_url
    return resolve_kugou_url(song, quality)


def _url_kuwo_web(song: SongInfo) -> _UrlResult:
    """酷我 Web playUrl（Secret 头）→ 免费歌 320k MP3 全曲。

    VIP 歌返回 code=-1（付费提示），由调用方回退 antiserver 拿试听。
    """
    with get_client() as client:
        token = kuwo_web_token(client)
        if not token:
            return _UrlResult(error="")
        headers = make_headers(referer=f"https://www.kuwo.cn/play_detail/{song.song_id}",
                               extra={"Secret": kuwo_secret(token),
                                      "Cookie": f"{KUWO_COOKIE_KEY}={token}"})
        resp = client.get(
            "https://www.kuwo.cn/api/v1/www/music/playUrl",
            params={"mid": song.song_id, "type": "music", "httpsStatus": "1",
                    "reqId": str(uuid.uuid4()), "plat": "web_www", "from": ""},
            headers=headers)
    data = safe_json(resp.text)
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        return _UrlResult(error="酷我下载接口可能已变化，请稍后重试")
    if data.get("code") != 200:
        return _UrlResult(error="")
    from .kuwo_download import _safe_audio_url
    url = _safe_audio_url(data["data"].get("url"))
    if not url:
        return _UrlResult(error="")
    return _UrlResult(url=url, ext=".mp3")


def _url_kuwo(song: SongInfo, quality: str) -> _UrlResult:
    """优先平台已提供的授权音质文件；兼容旧播放通道并检测实际媒体。"""
    from .kuwo_download import resolve_url
    resolved = resolve_url(song, quality)
    if resolved.url or quality == "flac":
        return resolved
    if quality != "128k":
        got = _url_kuwo_web(song)
        if got.url:
            return got
        if quality != "highest":
            return resolved
    with get_client() as client:
        resp = client.get(
            "https://antiserver.kuwo.cn/anti.s",
            params={"type": "convert_url3", "rid": song.song_id, "format": "wma"},
            headers=make_headers(referer="https://kuwo.cn/"))
    data = safe_json(resp.text)
    if not isinstance(data, dict):
        return _UrlResult(error="酷我下载接口可能已变化，请稍后重试")
    from .kuwo_download import _safe_audio_url
    url = _safe_audio_url(data.get("url"))
    if not url:
        return _UrlResult(error="酷我拒绝该歌曲的直链请求（VIP/版权限制）")
    return _UrlResult(url=url, ext=".wma", quality="128kbps")


def _url_fivesing(song: SongInfo, quality: str) -> _UrlResult:
    song_id = song.song_id
    if "/" not in song_id:
        # 搜索结果带的是酷狗 hash（共享数据库）→ 走酷狗通道兜底
        quality = normalize_quality(quality)
        got = _url_kugou(song, "320k" if quality == "192k" else quality)
        got.referer = _REFERERS["kugou"]
        got.via_platform = "酷狗"
        return got
    mode, num = song_id.split("/", 1)
    if mode not in {"yc", "fc", "bz"} or not num.isdigit():
        return _UrlResult(error="5sing 歌曲标识无效，请重新解析歌曲")
    with get_client() as client:
        resp = client.get(
            "http://mobileapi.5sing.kugou.com/song/getSongUrl",
            params={"songtype": mode, "songid": num, "version": "6.6.72"},
            headers=make_headers(referer="https://5sing.kugou.com/"))
    data = safe_json(resp.text)
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        return _UrlResult(error="5sing 下载接口可能已变化，请稍后重试")
    payload = data["data"]
    quality = normalize_quality(quality)
    levels = {"320k": ("sq", "320kbps"), "192k": ("hq", "192kbps"),
              "128k": ("lq", "128kbps")}
    candidates = list(levels.values()) if quality == "highest" else [levels.get(quality)]
    for candidate in candidates:
        if candidate is None:
            continue
        prefix, tag = candidate
        from .kugou_download import safe_audio_url
        url = safe_audio_url(payload.get(f"{prefix}url"))
        if url:
            ext = str(payload.get(f"{prefix}ext") or "mp3").lower().lstrip(".")
            return _UrlResult(url=url, ext=f".{ext}", quality=tag)
    return _UrlResult(error="5sing 未提供所选音质，请选择最高可用或其他档位")


def _url_qq(song: SongInfo, quality: str) -> _UrlResult:
    from .qq_download import resolve_url
    return resolve_url(song, quality)


def _url_kugou_lite(song: SongInfo, quality: str) -> _UrlResult:
    """酷狗概念版直链：v5/url（登录态 + 概念版免费 VIP 可下高音质/无损）。"""
    from .scrapers.kugou_lite import KuGouLiteClient
    try:
        return KuGouLiteClient().song_url_details(
            song.song_id, quality, album_id=song.album_id,
            album_audio_id=song.extra.get("album_audio_id") or song.extra.get("AlbumAudioID") or 0,
            metadata=song.extra)
    except Exception:
        return _UrlResult(error="酷狗概念版下载地址请求失败，请稍后重试")


def _url_novelfm(song: SongInfo, quality: str) -> _UrlResult:
    """番茄音乐：重新解析分享页拿新鲜签名直链（仅 128k AAC-LC）。"""
    from .novelfm_download import resolve_novelfm_url
    return resolve_novelfm_url(song, quality)


_RESOLVERS = {
    "kugou": _url_kugou,
    "kuwo": _url_kuwo,
    "5sing": _url_fivesing,
    "qq": _url_qq,
    "kugou_lite": _url_kugou_lite,
    "novelfm": _url_novelfm,
}

_REFERERS = {
    "kugou": "https://www.kugou.com/",
    "kuwo": "https://kuwo.cn/",
    "5sing": "https://5sing.kugou.com/",
    "qq": "https://y.qq.com/",
    "kugou_lite": "https://www.kugou.com/",
    "novelfm": "https://m.novelfm.com/",
}


# ---------------------------------------------------------------------------
# 对外入口


def download_song(song: SongInfo, out_dir: str, quality: str = "",
                  include_cover: bool = True) -> DownloadResult:
    """下载一首歌。song.platform 决定解析通道。"""
    resolver = _RESOLVERS.get(song.platform)
    if not resolver:
        return DownloadResult(error_message=f"平台 {song.platform or '?'} 暂不支持下载")
    if not song.song_id:
        return DownloadResult(error_message="缺少歌曲 ID")

    try:
        quality = normalize_quality(quality)
    except ValueError as exc:
        return DownloadResult(error_message=str(exc))
    got = resolver(song, quality)
    if got.error:
        return DownloadResult(error_message=got.error)
    if not got.url:
        return DownloadResult(error_message="平台未返回可下载的音频，请稍后重试")
    if got.quality and not _quality_matches(quality, got.ext, got.quality):
        return DownloadResult(error_message="平台未提供所选音质，请选择最高可用或其他档位")

    base = f"{_safe_name(song.singer)} - {_safe_name(song.song_name)}".strip()
    base = re.sub(r"\s+", " ", base)
    referer = getattr(got, "referer", "") or _REFERERS[song.platform]
    result = _download_to(got.url, referer, base, got.ext, out_dir, song.duration, quality)
    result.quality = result.quality or got.quality
    result.is_preview = result.is_preview or got.is_preview
    result.via_platform = getattr(got, "via_platform", "")
    if include_cover and result.success and song.cover_url:
        _download_cover(song.cover_url, referer, result.file_path)
    return result


@dataclass
class DownloadUrlInfo:
    """单曲下载直链解析结果（不下载媒体、不写文件、不修改账号）。"""
    url: str = ""
    ext: str = ""
    quality: str = ""
    is_preview: bool = False
    via_platform: str = ""
    referer: str = ""
    error: str = ""


def resolve_download_url(song: SongInfo, quality: str = "") -> DownloadUrlInfo:
    """解析单曲的平台下载直链，复用 ``download_song`` 的通道与音质校验。

    只做地址解析，不发起媒体下载、不落盘；错误信息为本地固定文案。
    """
    if not isinstance(song, SongInfo):
        return DownloadUrlInfo(error="歌曲参数无效")
    resolver = _RESOLVERS.get(song.platform)
    if not resolver:
        return DownloadUrlInfo(error=f"平台 {song.platform or '?'} 暂不支持下载")
    if not song.song_id:
        return DownloadUrlInfo(error="缺少歌曲 ID")
    try:
        quality = normalize_quality(quality)
    except ValueError as exc:
        return DownloadUrlInfo(error=str(exc))
    got = resolver(song, quality)
    if got.error:
        return DownloadUrlInfo(error=got.error)
    if not got.url:
        return DownloadUrlInfo(error="平台未返回可下载的音频，请稍后重试")
    if got.quality and not _quality_matches(quality, got.ext, got.quality):
        return DownloadUrlInfo(error="平台未提供所选音质，请选择最高可用或其他档位")
    return DownloadUrlInfo(
        url=got.url, ext=got.ext, quality=got.quality, is_preview=bool(got.is_preview),
        via_platform=getattr(got, "via_platform", ""),
        referer=getattr(got, "referer", "") or _REFERERS.get(song.platform, ""),
    )


def quality_options(platform: str) -> list[tuple[str, str]]:
    """(值, 显示名) 列表。"""
    highest = [("highest", "最高可用")]
    if platform == "novelfm":
        # 实测只有 128k AAC-LC 一档，不列出平台并不存在的无损 / 320k 选项
        return [("highest", "最高可用（128k AAC）"), ("128k", "128k 标准")]
    if platform == "5sing":
        return highest + [("320k", "320k SQ"), ("192k", "192k HQ"), ("128k", "128k 标准")]
    if platform in ("kugou", "kuwo", "kugou_lite", "qq"):
        return highest + [("flac", "无损 FLAC / APE"), ("320k", "320k 高音质"), ("128k", "128k 标准")]
    return [("default", "默认")]


def default_quality(platform: str) -> str:
    """平台默认音质（换源下载到其他平台时使用该平台最优档）。"""
    return "highest" if platform in _RESOLVERS else ""


# ---------------------------------------------------------------------------
# 跨平台智能换源：失败/仅试听时，去其他平台找同名曲

_FALLBACK_ORDER = ["kuwo", "kugou", "kugou_lite"]
_FALLBACK_NAMES = {"kuwo": "酷我", "kugou": "酷狗", "kugou_lite": "酷狗概念版",
                   "netease": "网易云"}


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lower()


def _match_score(cand_name, cand_singer, cand_duration, song: SongInfo) -> int:
    """候选与原曲相似度：歌名必须沾边，歌手/时长加权。"""
    n, cn = _norm_text(song.song_name), _norm_text(cand_name)
    s, cs = _norm_text(song.singer), _norm_text(cand_singer)
    if not n or not cn:
        return -100
    if cn == n:
        score = 50
    elif n in cn or cn in n:
        score = 35
    else:
        return -100
    if s and cs:
        if s == cs:
            score += 30
        elif s in cs or cs in s:
            score += 20
        else:
            score -= 20
    dur = song.duration or 0
    if dur and cand_duration:
        diff = abs(dur - cand_duration)
        if diff <= 3:
            score += 20
        elif diff <= 10:
            score += 5
        elif diff > 30:
            score -= 25
    return score


def _find_on(platform: str, song: SongInfo, *, strict: bool = False):
    """在指定平台搜索同名曲，返回最佳候选 SongInfo（无则 None）。"""
    from .scrapers.kuwo import KuwoScraper
    from .scrapers.kugou import KugouScraper
    from .scrapers.kugou_lite import KuGouLiteScraper
    keyword = f"{song.song_name} {song.singer}".strip()
    try:
        if platform == "kuwo":
            cands = KuwoScraper().search_song(keyword, 1, 20) or []
        elif platform == "kugou_lite":
            # 概念版搜索需登录，未登录抛异常 → 跳过
            cands = KuGouLiteScraper().search_song(keyword, 1, 20) or []
        else:
            cands = KugouScraper().search_song(keyword, 1, 20) or []
    except Exception:
        if strict:
            raise
        return None
    scored = []
    for c in cands:
        sc = _match_score(c.song_name, c.singer, c.duration, song)
        if sc >= 45:
            scored.append((sc, c))
    if not scored:
        return None
    scored.sort(key=lambda t: -t[0])
    return scored[0][1]




def _try_netease(song: SongInfo, out_dir: str, quality: str = "highest",
                 include_cover: bool = True, is_cancelled=None,
                 cancel_event=None) -> Optional[DownloadResult]:
    """Use only an unambiguous exact NetEase match and the guarded shared path."""
    try:
        from auth import cookie_identity_lease
        from netease import get_song_detail, parse_cookie_string, search_music
        native_quality = {"highest": "jymaster", "flac": "lossless",
                          "320k": "exhigh", "192k": "exhigh",
                          "128k": "standard"}[quality]
        if (not _norm_text(song.song_name) or not _norm_text(song.singer)
                or type(song.duration) is not int or song.duration <= 0):
            return None
        if _smart_download_cancelled(is_cancelled, cancel_event):
            return _cancelled_download_result()
        keyword = f"{song.song_name} {song.singer}".strip()
        with cookie_identity_lease("netease") as identity:
            cookies = parse_cookie_string(identity.value) if identity.value else {}
            results = search_music(keyword, cookies, limit=20)
            if _smart_download_cancelled(is_cancelled, cancel_event):
                return _cancelled_download_result()
            if not isinstance(results, list) or len(results) > 20:
                return None
            verified = []
            for item in results:
                if _smart_download_cancelled(is_cancelled, cancel_event):
                    return _cancelled_download_result()
                if not isinstance(item, dict):
                    return None
                raw_id = item.get("id")
                candidate_id = str(raw_id) if type(raw_id) in (int, str) else ""
                if (not candidate_id.isascii() or not candidate_id.isdecimal()
                        or len(candidate_id) > 19 or int(candidate_id) <= 0):
                    continue
                search_name, search_artists = item.get("name"), item.get("artists")
                if (not isinstance(search_name, str) or not isinstance(search_artists, str)
                        or _norm_text(search_name) != _norm_text(song.song_name)
                        or _norm_text(search_artists) != _norm_text(song.singer)):
                    continue
                detail = get_song_detail(int(candidate_id))
                if _smart_download_cancelled(is_cancelled, cancel_event):
                    return _cancelled_download_result()
                if not isinstance(detail, dict) or not detail:
                    continue
                if str(detail.get("id")) != candidate_id:
                    continue
                artist_rows = detail.get("ar")
                if (not isinstance(detail.get("name"), str)
                        or not isinstance(artist_rows, list) or not artist_rows
                        or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                               for row in artist_rows)):
                    return None
                artists = "/".join(row["name"] for row in artist_rows)
                duration_ms = detail.get("dt")
                if (type(duration_ms) is not int or duration_ms <= 0
                        or _norm_text(detail["name"]) != _norm_text(song.song_name)
                        or _norm_text(artists) != _norm_text(song.singer)
                        or abs(duration_ms / 1000 - song.duration) > 5):
                    continue
                if (_norm_text(search_name) != _norm_text(detail["name"])
                        or _norm_text(search_artists) != _norm_text(artists)):
                    return None
                album = detail.get("al")
                if not isinstance(album, dict):
                    return None
                verified.append((candidate_id, detail, artists, album))
            if len(verified) != 1:
                return None
            candidate_id, detail, artists, album = verified[0]
            candidate = SongInfo(
                song_id=candidate_id, song_name=detail["name"], singer=artists,
                album_name=str(album.get("name") or ""),
                duration=round(detail["dt"] / 1000),
                cover_url=str(album.get("picUrl") or ""), platform="netease")
        # 文件传输与发布不占用外层身份租约：download_netease_song 自身只把
        # 元数据请求放进租约，并在发布前核对当前账号未发生变化。
        result = download_netease_song(
            candidate, out_dir, native_quality, fallback=False,
            include_cover=include_cover, is_cancelled=is_cancelled,
            cancel_event=cancel_event)
    except Exception:
        if _smart_download_cancelled(is_cancelled, cancel_event):
            return _cancelled_download_result()
        return None
    if result and getattr(result, "error_code", "") == "cancelled":
        return result
    if result and result.success and result.file_path:
        result.via_platform = "网易云"
        return result
    if _smart_download_cancelled(is_cancelled, cancel_event):
        return _cancelled_download_result()
    return None


def download_song_smart(song: SongInfo, out_dir: str, quality: str = "",
                        fallback: bool = True, include_cover: bool = True,
                        is_cancelled=None, cancel_event=None) -> DownloadResult:
    """下载一首歌，失败或仅试听时自动换源：酷我→酷狗→网易云。"""
    try:
        quality = normalize_quality(quality)
    except ValueError as exc:
        return DownloadResult(error_message=str(exc))
    if is_cancelled is not None and not callable(is_cancelled):
        return DownloadResult(error_message="取消参数无效")
    if cancel_event is not None:
        try:
            valid_cancel_event = (
                callable(getattr(cancel_event, "is_set", None))
                and callable(getattr(cancel_event, "wait", None)))
        except Exception:
            valid_cancel_event = False
        if not valid_cancel_event:
            return DownloadResult(error_message="取消参数无效")
    if _smart_download_cancelled(is_cancelled, cancel_event):
        return _cancelled_download_result()
    try:
        result = download_song(song, out_dir, quality, include_cover=include_cover)
    except Exception:
        if _smart_download_cancelled(is_cancelled, cancel_event):
            return _cancelled_download_result()
        raise
    if _smart_download_cancelled(is_cancelled, cancel_event):
        # A source may finish while the user requests cancellation. Preserve its
        # completed result and stop before starting another source.
        return result if result.success else _cancelled_download_result()
    if result.success and not result.is_preview:
        return result
    if not fallback:
        return result
    if _smart_download_cancelled(is_cancelled, cancel_event):
        return _cancelled_download_result()

    # 保底：至少拿到试听片段也比纯失败强
    best = result if result.success else None
    for pf in _FALLBACK_ORDER:
        if _smart_download_cancelled(is_cancelled, cancel_event):
            return _cancelled_download_result()
        if pf == song.platform:
            continue
        try:
            cand = _find_on(pf, song)
        except Exception:
            if _smart_download_cancelled(is_cancelled, cancel_event):
                return _cancelled_download_result()
            continue
        if _smart_download_cancelled(is_cancelled, cancel_event):
            return _cancelled_download_result()
        if cand is None:
            continue
        try:
            target_quality = "320k" if quality == "192k" and pf != "5sing" else quality
            r = download_song(cand, out_dir, target_quality, include_cover=include_cover)
        except Exception:
            if _smart_download_cancelled(is_cancelled, cancel_event):
                return _cancelled_download_result()
            continue
        if getattr(r, "error_code", "") == "cancelled":
            return r
        if _smart_download_cancelled(is_cancelled, cancel_event):
            if r.success:
                r.via_platform = _FALLBACK_NAMES.get(pf, pf)
                return r
            return _cancelled_download_result()
        if r.success and not r.is_preview:
            r.via_platform = _FALLBACK_NAMES.get(pf, pf)
            return r
        if r.success and best is None:
            best = r

    nr = _try_netease(song, out_dir, quality, include_cover=include_cover,
                       is_cancelled=is_cancelled, cancel_event=cancel_event)
    if nr is not None:
        if getattr(nr, "error_code", "") == "cancelled":
            return nr
        if nr.success and not nr.is_preview:
            return nr
        if nr.success and best is None:
            best = nr

    if _smart_download_cancelled(is_cancelled, cancel_event):
        return best if best is not None else _cancelled_download_result()
    if best is not None:
        return best
    return result


def _netease_cancelled(is_cancelled) -> bool:
    if is_cancelled is None:
        return False
    try:
        return bool(is_cancelled())
    except Exception:
        return True


def _smart_download_cancelled(is_cancelled, cancel_event) -> bool:
    if _netease_cancelled(is_cancelled):
        return True
    if cancel_event is None:
        return False
    try:
        return bool(cancel_event.is_set())
    except Exception:
        return True


def _cancelled_download_result() -> DownloadResult:
    return DownloadResult(error_message="下载已取消", error_code="cancelled")


class _CallbackCancelEvent:
    """Let the native chunk/retry checks observe callback-only cancellation."""
    def __init__(self, callback):
        from threading import Event
        self._callback = callback
        self._event = Event()

    def is_set(self):
        if _netease_cancelled(self._callback):
            self._event.set()
        return self._event.is_set()

    def wait(self, timeout=None):
        from time import monotonic
        deadline = None if timeout is None else monotonic() + max(0, timeout)
        while not self.is_set():
            remaining = None if deadline is None else deadline - monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self._event.wait(0.05 if remaining is None else min(0.05, remaining))
        return True


def _download_netease_cover(url: str, referer: str, audio_path: str, ext: str) -> str:
    """Stream an optional cover only while this invocation's scope is active."""
    from pathlib import Path
    target = Path(audio_path).with_suffix(ext)
    created = False
    try:
        with get_client(timeout=15) as client:
            with client.stream("GET", url, headers=make_headers(referer=referer)) as response:
                if response.status_code != 200:
                    return ""
                with target.open("xb") as output:
                    created = True
                    size = 0
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        size += len(chunk)
                        if size > 20 * 1024 * 1024:
                            raise ValueError("封面超过安全大小限制")
                        output.write(chunk)
                if size < 100:
                    raise ValueError("封面数据不完整")
        return str(target)
    except FileExistsError:
        return str(target)
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        return ""


def _stream_netease_fallback(url: str, referer: str, base_name: str, out_dir: str,
                              expected_seconds: int, requested: str) -> DownloadResult:
    """The scoped transport validates targets; the service streams to its stage."""
    from pathlib import Path
    import tempfile
    temporary = None
    try:
        with get_client(timeout=60) as client:
            with client.stream("GET", url, headers=make_headers(referer=referer)) as response:
                if response.status_code != 200:
                    return DownloadResult(error_message="换源平台未提供可下载的音频",
                                          error_code="unknown")
                with tempfile.NamedTemporaryFile(prefix=".transfer-", suffix=".audio",
                                                  dir=out_dir, delete=False) as output:
                    temporary = Path(output.name)
                    size = 0
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        size += len(chunk)
                        if size > 512 * 1024 * 1024:
                            raise ValueError("音频超过安全大小限制")
                        output.write(chunk)
        result = DownloadResult(success=True, file_path=str(temporary))
        ext = _inspect_netease_result(result, out_dir, expected_seconds, requested)
        base = _safe_name(base_name, 170)
        for number in range(10000):
            name = base if number == 0 else f"{base}({number})"
            target = Path(out_dir) / (name + ext)
            if not target.exists() and not target.is_symlink():
                temporary.rename(target)
                temporary = None
                result.file_path = str(target)
                return result
        raise ValueError("换源暂存文件重名过多")
    except Exception as exc:
        code = getattr(exc, "error_code", "")
        return DownloadResult(error_message="换源音频未能安全下载或未达到所选音质",
                              error_code=code if code in {"network", "media_transfer"} else "unknown")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _download_netease_candidate(song: SongInfo, out_dir: str, quality: str,
                                  include_cover: bool, expected_seconds: float = 0) -> DownloadResult:
    """Use only each reviewed resolver; no legacy web/preview-channel retry."""
    from .netease_fallback_transport import check_scope
    if song.platform == "kuwo":
        from .kuwo_download import resolve_url
        got = resolve_url(song, quality)
    elif song.platform == "kugou":
        from .kugou_download import resolve_kugou_url
        got = resolve_kugou_url(song, quality)
    else:
        return DownloadResult(error_message="换源平台不受支持", error_code="unknown")
    check_scope()
    if got.error or not got.url:
        return DownloadResult(error_message="换源平台未提供可用的授权音频", error_code="unknown")
    if got.quality and not _quality_matches(quality, got.ext, got.quality):
        return DownloadResult(error_message="换源平台未提供所选音质", error_code="unknown")
    base = f"{_safe_name(song.singer)} - {_safe_name(song.song_name)}".strip()
    referer = _REFERERS[song.platform]
    expected = _netease_expected_seconds(expected_seconds, song.duration)
    result = _download_to(got.url, referer, base, got.ext, out_dir, expected, quality)
    result.is_preview = result.is_preview or got.is_preview
    if include_cover and result.success and song.cover_url:
        _download_cover(song.cover_url, referer, result.file_path)
    check_scope()
    return result


def _netease_owned_file(path, stage, maximum: int):
    """Only inspect/publish regular files created inside this download's stage."""
    import stat
    from pathlib import Path
    source = Path(path)
    if source.is_symlink() or not stat.S_ISREG(source.lstat().st_mode):
        raise ValueError("下载结果文件无效")
    source = source.resolve(strict=True)
    source.relative_to(Path(stage).resolve(strict=True))
    size = source.stat().st_size
    if size <= 0 or size > maximum:
        raise ValueError("下载结果超过安全大小限制或为空")
    return source


def _inspect_netease_result(result: DownloadResult, stage, expected_seconds: int,
                             requested: str) -> str:
    """Inspect the file through mutagen's seekable reader, never read it all."""
    import math
    import mutagen
    expected_seconds = _netease_expected_seconds(expected_seconds)
    source = _netease_owned_file(result.file_path, stage, 512 * 1024 * 1024)
    audio = mutagen.File(source)
    if audio is None:
        raise ValueError("下载失败：无法识别平台返回的音频文件")
    kinds = {"FLAC": ".flac", "MonkeysAudio": ".ape", "MP3": ".mp3",
             "MP4": ".m4a", "AAC": ".aac", "ASF": ".wma",
             "WAVE": ".wav", "OggVorbis": ".ogg", "OggOpus": ".ogg"}
    ext = kinds.get(type(audio).__name__)
    length = float(getattr(audio.info, "length", 0) or 0)
    rate = float(getattr(audio.info, "bitrate", 0) or 0)
    if not ext or not math.isfinite(length) or length <= 0:
        raise ValueError("下载失败：无法识别平台返回的音频文件")
    actual = (ext[1:].upper() if ext in {".flac", ".ape"} else
              f"{round(rate / 1000)}kbps" if math.isfinite(rate) and rate > 0 else "")
    if not actual:
        raise ValueError("下载失败：无法确认实际音质")
    if not _quality_matches(requested, ext, actual):
        raise ValueError("下载失败：实际文件未达到所选音质，请选择最高可用或其他档位")
    if length > expected_seconds + 5:
        raise ValueError("下载失败：音频时长与原曲不符")
    result.quality = actual
    result.is_preview = result.is_preview or length < expected_seconds - 5
    return ext


def _netease_expected_seconds(*values) -> float:
    import math
    for value in values:
        if type(value) not in (int, float):
            continue
        try:
            seconds = float(value)
        except (ValueError, OverflowError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    raise ValueError("无法确认原曲时长，未将下载标为完整歌曲")


def _publish_netease_result(result: DownloadResult, stage, out_dir, ext: str,
                            include_cover: bool, is_cancelled) -> DownloadResult:
    """Atomically publish complete staged files without replacing user files."""
    from pathlib import Path
    import os
    source = _netease_owned_file(result.file_path, stage, 512 * 1024 * 1024)
    suffixes = (".lrc", ".tlrc", ".tlyric", ".translated.lrc")
    if include_cover:
        suffixes += _COVER_EXTS
    companions = []
    for suffix in suffixes:
        candidate = source.with_name(source.stem + suffix)
        if candidate.exists() or candidate.is_symlink():
            maximum = 20 * 1024 * 1024 if suffix in _COVER_EXTS else 2 * 1024 * 1024
            companions.append((_netease_owned_file(candidate, stage, maximum), suffix))
    created = []

    def remove_our_links():
        for target, staged_file, identity in reversed(created):
            try:
                current = target.lstat()
                if (not target.is_symlink()
                        and (current.st_dev, current.st_ino) == identity):
                    target.unlink()
            except OSError:
                pass
        created.clear()

    try:
        for number in range(10000):
            stem = source.stem if number == 0 else f"{source.stem}({number})"
            targets = [(source, Path(out_dir) / (stem + ext), 512 * 1024 * 1024)]
            targets += [(item, Path(out_dir) / (stem + suffix),
                         20 * 1024 * 1024 if suffix in _COVER_EXTS else 2 * 1024 * 1024)
                        for item, suffix in companions]
            if any(target.exists() or target.is_symlink() for _, target, _ in targets):
                continue
            try:
                # The private stage lives under out_dir, so a hard link is a
                # same-volume, atomic, no-overwrite publication on supported
                # filesystems. Never fall back to a visible copy into the final
                # name if the filesystem cannot provide that guarantee.
                for item, target, maximum in targets:
                    if _netease_cancelled(is_cancelled):
                        raise ValueError("下载已取消")
                    staged_stat = item.lstat()
                    if item.is_symlink() or not item.is_file() or staged_stat.st_size > maximum:
                        raise ValueError("下载结果文件无效或超过安全大小限制")
                    os.link(item, target)
                    staged_identity = (staged_stat.st_dev, staged_stat.st_ino)
                    created.append((target, item, staged_identity))
                    published_stat = target.lstat()
                    if (target.is_symlink()
                            or (published_stat.st_dev, published_stat.st_ino) != staged_identity):
                        raise ValueError("下载目标在发布期间发生变化")
                    if _netease_cancelled(is_cancelled):
                        raise ValueError("下载已取消")
            except FileExistsError:
                remove_our_links()
                continue
            result.file_path = str(targets[0][1])
            return result
        raise ValueError("下载文件重名过多，请更换输出目录")
    except Exception:
        remove_our_links()
        raise


_NETEASE_SAFE_ERRORS = {
    "network": "网易云连接失败，请稍后重试",
    "media_transfer": "网易云媒体传输失败，请稍后重试",
    "auth_required": "网易云当前登录状态不可用",
    "entitlement_denied": "网易云未授权该歌曲下载",
    "no_download_url": "网易云暂未提供该歌曲的下载地址",
    "api_response": "网易云接口返回异常，请稍后重试",
    "unsafe_target": "网易云媒体下载目标不受支持",
    "tls": "网易云安全连接验证失败",
    "output": "网易云下载文件保存失败",
    "cancelled": "下载已取消",
}
_NETEASE_TRANSPORT_ERRORS = {"network", "media_transfer"}


def _netease_safe_error(code) -> str:
    """Only allowlisted static messages cross the service boundary."""
    if not isinstance(code, str):
        return "网易云下载失败，请稍后重试"
    return _NETEASE_SAFE_ERRORS.get(code, "网易云下载失败，请稍后重试")


def _netease_identity_unchanged(snapshot) -> bool:
    """发布前核对当前网易云身份（开关/凭据值/存储代次）与下载启动时一致。"""
    if snapshot is None:
        return False
    try:
        from auth import cookie_identity_snapshot
        current = cookie_identity_snapshot("netease")
    except Exception:
        return False
    return current.token == snapshot.token and current.value == snapshot.value


def _netease_auth_changed_result() -> DownloadResult:
    return DownloadResult(error_message=_netease_safe_error("auth_required"),
                          error_code="auth_required")


def download_netease_song(song: SongInfo, out_dir: str, quality: str = "jymaster",
                           fallback: bool = True, include_cover: bool = True,
                           is_cancelled=None, cancel_event=None,
                           progress_cb=None) -> DownloadResult:
    """Download the original ID; typed transport failures may change source.

    The native default/master and surround modes keep their existing highest
    available behavior. Entitlement/auth/unknown failures and previews never
    change source. Explicit lossless/Hi-Res require a lossless file; the
    returned quality always describes the actual audio, never a platform mode.
    A private stage makes cancellation/rejection cleanup independent of user
    files. Publishing keeps the native basename and adds a suffix on collision.
    A supplied event also reaches native chunk/retry checks; a callback alone
    is bridged to the same native checks with a bounded polling wait.
    progress_cb(done_bytes, total_bytes) forwards native transfer progress.
    The credential identity lease covers only the short metadata request; the
    media transfer runs outside the global credential lock and publishing
    re-checks that the enabled NetEase identity did not change meanwhile.
    """
    from pathlib import Path
    import tempfile
    cancelled = DownloadResult(error_message="下载已取消", error_code="cancelled")
    if is_cancelled is not None and not callable(is_cancelled):
        return DownloadResult(error_message="取消参数无效")
    if progress_cb is not None and not callable(progress_cb):
        return DownloadResult(error_message="下载参数无效")
    if cancel_event is None and is_cancelled is not None:
        cancel_event = _CallbackCancelEvent(is_cancelled)
    if cancel_event is not None:
        if (not callable(getattr(cancel_event, "is_set", None))
                or not callable(getattr(cancel_event, "wait", None))):
            return DownloadResult(error_message="取消参数无效")
        caller_cancelled = is_cancelled

        def is_cancelled():
            return cancel_event.is_set() or (caller_cancelled is not None and caller_cancelled())

    if _netease_cancelled(is_cancelled):
        return cancelled
    if (not isinstance(song, SongInfo) or song.platform != "netease"
            or not isinstance(song.song_id, str)
            or not song.song_id.isascii() or not song.song_id.isdecimal()
            or len(song.song_id) > 19 or not 0 < int(song.song_id) <= 2 ** 63 - 1):
        return DownloadResult(error_message="网易云歌曲 ID 无效，请重新解析歌曲")
    if type(fallback) is not bool or type(include_cover) is not bool:
        return DownloadResult(error_message="下载参数无效")
    native_quality = quality or "jymaster"
    targets = {"standard": "128k", "exhigh": "320k",
               "lossless": "flac", "hires": "flac",
               "sky": "highest", "jyeffect": "highest", "jymaster": "highest"}
    requested = targets.get(native_quality) if isinstance(native_quality, str) else None
    if requested is None:
        return DownloadResult(error_message="不支持该音质，请重新选择")
    try:
        output = Path(out_dir).absolute()
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".netease-", dir=output) as stage:
            original = DownloadResult(error_message="网易云下载失败，请稍后重试", error_code="unknown")
            best, best_ext = None, ""
            retry_allowed = False
            transport_codes = _NETEASE_TRANSPORT_ERRORS
            NativeDownloadException = ()
            CookieIdentityErrorType = ()
            identity_guard = None
            try:
                from auth import cookie_identity_lease
                from auth import CookieIdentityError as CookieIdentityErrorType
                from netease import MusicDownloader
                try:
                    from netease.music_downloader import DownloadException as NativeDownloadException
                except ImportError:
                    # Lightweight adapters may expose the native downloader
                    # without its package path; untyped exceptions stay terminal.
                    NativeDownloadException = ()
                if _netease_cancelled(is_cancelled):
                    return cancelled
                # 身份租约只覆盖带登录态的短元数据请求（地址/详情/歌词）。
                info_options = {}
                if cancel_event is not None:
                    info_options["cancel_event"] = cancel_event
                with cookie_identity_lease("netease") as identity:
                    identity_guard = identity
                    native = MusicDownloader(download_dir=stage, cookie_string=identity.value)
                    music_info = native.get_music_info(int(song.song_id), native_quality,
                                                       **info_options)
                if _netease_cancelled(is_cancelled):
                    return cancelled
                # 媒体文件传输不持全局凭据锁：不阻塞 UI 线程读取登录态或其它任务，
                # 多首歌曲的传输也才能真正并行；发布前再核对身份是否仍是同一账号。
                native_options = {"include_cover": include_cover, "music_info": music_info}
                if cancel_event is not None:
                    native_options["cancel_event"] = cancel_event
                if progress_cb is not None:
                    native_options["progress_cb"] = progress_cb
                native_result = native.download_music_file(
                    int(song.song_id), native_quality, **native_options)
                if _netease_cancelled(is_cancelled):
                    return cancelled
                if getattr(native_result, "cancelled", False):
                    return cancelled
                if native_result and native_result.success:
                    original = DownloadResult(success=True, file_path=native_result.file_path or "")
                    info = getattr(native_result, "music_info", None)
                    if getattr(info, "warning_message", "") == "歌词暂未取得，音频已保存":
                        original.warning_message = "歌词暂未取得，音频已保存"
                    expected = _netease_expected_seconds(getattr(info, "duration", 0), song.duration)
                    best_ext = _inspect_netease_result(original, stage, expected, requested)
                    if not original.is_preview:
                        if not _netease_identity_unchanged(identity_guard):
                            return _netease_auth_changed_result()
                        return _publish_netease_result(original, stage, output, best_ext,
                                                       include_cover, is_cancelled)
                    best = original
                elif native_result:
                    raw_code = getattr(native_result, "error_code", "")
                    code = (raw_code if isinstance(raw_code, str)
                            and raw_code in _NETEASE_SAFE_ERRORS else "unknown")
                    original.error_message = _netease_safe_error(code)
                    retry_allowed = code in transport_codes
                    original.error_code = code
            except Exception as exc:
                if isinstance(CookieIdentityErrorType, type) and isinstance(exc, CookieIdentityErrorType):
                    code = "auth_required"
                else:
                    raw_code = (getattr(exc, "error_code", "")
                                if isinstance(exc, NativeDownloadException) else "")
                    code = (raw_code if isinstance(raw_code, str)
                            and raw_code in _NETEASE_SAFE_ERRORS else "unknown")
                retry_allowed = code in transport_codes
                original = DownloadResult(error_message=_netease_safe_error(code),
                                          error_code=code)
            if _netease_cancelled(is_cancelled):
                return cancelled
            if not fallback or not retry_allowed:
                if best is not None:
                    if not _netease_identity_unchanged(identity_guard):
                        return _netease_auth_changed_result()
                    return _publish_netease_result(best, stage, output, best_ext,
                                                   include_cover, is_cancelled)
                return original
            # Cross-platform identity requires complete, consistent metadata;
            # the legacy smart-download fuzzy score alone is not sufficient.
            if not _norm_text(song.song_name) or not _norm_text(song.singer):
                return original
            try:
                original_seconds = _netease_expected_seconds(song.duration)
            except ValueError:
                return original
            from .netease_fallback_transport import netease_fallback_network
            for platform in ("kuwo", "kugou"):
                with netease_fallback_network(is_cancelled, platform=platform) as network_scope:
                    if _netease_cancelled(is_cancelled):
                        return cancelled
                    try:
                        candidate = _find_on(platform, song, strict=True)
                        network_scope.check()
                        if _netease_cancelled(is_cancelled):
                            return cancelled
                        if candidate is None:
                            continue
                        if candidate.platform != platform:
                            return original
                        candidate_id = candidate.song_id
                        valid_id = (bool(re.fullmatch(r"[0-9]{1,19}", candidate_id))
                                    and 0 < int(candidate_id) <= 2 ** 63 - 1 if platform == "kuwo" else
                                    bool(re.fullmatch(r"[a-fA-F0-9]{32}", candidate_id)))
                        candidate_seconds = _netease_expected_seconds(candidate.duration)
                        if (not valid_id or not _norm_text(candidate.song_name)
                                or not _norm_text(candidate.singer)
                                or _norm_text(candidate.song_name) != _norm_text(song.song_name)
                                or _norm_text(candidate.singer) != _norm_text(song.singer)
                                or abs(candidate_seconds - original_seconds) > 5
                                or _match_score(candidate.song_name, candidate.singer,
                                                candidate.duration, song) < 45):
                            return original
                        result = _download_netease_candidate(candidate, stage, requested,
                                                             include_cover=include_cover,
                                                             expected_seconds=song.duration)
                        network_scope.check()
                        if _netease_cancelled(is_cancelled):
                            return cancelled
                        if not result.success:
                            if result.error_code in transport_codes:
                                continue
                            return original
                        expected = _netease_expected_seconds(song.duration, candidate.duration)
                        ext = _inspect_netease_result(result, stage, expected, requested)
                        result.via_platform = _FALLBACK_NAMES[platform]
                        if not result.is_preview:
                            return _publish_netease_result(result, stage, output, ext,
                                                           include_cover, is_cancelled)
                        # A preview is an access/entitlement outcome, never a
                        # reason to try a further source. Preserve it as preview.
                        return _publish_netease_result(result, stage, output, ext,
                                                       include_cover, is_cancelled)
                    except Exception as exc:
                        if _netease_cancelled(is_cancelled):
                            return cancelled
                        if getattr(exc, "error_code", "") in transport_codes:
                            continue
                        return original
            if best is not None:
                if not _netease_identity_unchanged(identity_guard):
                    return _netease_auth_changed_result()
                return _publish_netease_result(best, stage, output, best_ext,
                                               include_cover, is_cancelled)
            return original
    except Exception:
        if _netease_cancelled(is_cancelled):
            return cancelled
        return DownloadResult(error_message="下载文件保存失败，未覆盖已有文件，请稍后重试")

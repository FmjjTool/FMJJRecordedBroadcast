"""酷我下载地址适配：只选择平台已提供、可用的非加密音频直链。

- 优先使用歌曲详情 / 平台已声明授权直链；详情接口异常时走公开 mobi
  ``convert_url_with_sign`` 接口兜底（2000kflac / flac / 320kmp3 / 128kmp3）。
- 只接受未加密 FLAC/APE 与匹配码率的 MP3，拒绝 mflac 等加密格式；不通过
  伪造参数绕过会员权限。账号仅由统一管理层只读提供。
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .models import FileInfo, SongInfo
from .scrapers.kuwo import _parse_formats
from .utils import get_client, make_headers, safe_json


@dataclass
class UrlResult:
    url: str = ""
    ext: str = ""
    quality: str = ""
    error: str = ""
    is_preview: bool = False


_DETAIL_URL = "https://m.kuwo.cn/newh5/singles/songinfoandlrc"
_MOBI_URL = "https://mobi.kuwo.cn/mobi.s"
_MOBI_SOURCE = "kwplayercar_ar_6.0.0.9_B_jiakong_vh.apk"
_MOBI_BRS = {
    "highest": ("2000kflac", "flac", "320kmp3", "128kmp3"),
    "flac": ("2000kflac", "flac"),
    "320k": ("320kmp3",),
    "128k": ("128kmp3",),
}
_QUALITIES = {"highest", "flac", "320k", "128k"}
_AUDIO_FORMATS = {"flac", "ape", "wav", "mp3", "ogg", "aac", "m4a", "wma"}
_LOSSLESS = {"flac", "ape"}
_MAX_DETAIL_CHARS = 2_000_000


def _safe_audio_url(value: str) -> str:
    """元数据中的地址仅接受酷我平台/CDN 域名，拒绝本机和任意跳转目标。"""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
                or parsed.port not in {None, 80, 443}):
            return ""
    except ValueError:
        return ""
    if not any(host == suffix or host.endswith("." + suffix)
               for suffix in ("kuwo.cn", "kuwo.com")):
        return ""
    return value


def _format(file: FileInfo) -> str:
    ext = (file.extension or "").lower().lstrip(".")
    if not ext:
        try:
            ext = urlsplit(file.url or "").path.rsplit(".", 1)[-1].lower()
        except ValueError:
            return ""
    return ext if ext in _AUDIO_FORMATS else ""


def _bitrate(file: FileInfo) -> int:
    rate = file.bitrate or 0
    if not rate:
        match = re.search(r"(\d+)\s*(k(?:bps)?|bps)", file.quality or "", re.I)
        if match:
            rate = int(match.group(1))
            if match.group(2).lower().startswith("k"):
                rate *= 1000
    if 0 < rate < 10_000:
        rate *= 1000
    return rate


def _rank(file: FileInfo) -> tuple[int, int]:
    ext = _format(file)
    if ext in _LOSSLESS:
        return 1, {"flac": 3, "ape": 2}[ext]
    return 0, _bitrate(file)


def _pick(files: list[FileInfo], quality: str) -> UrlResult | None:
    candidates = []
    for file in files:
        ext = _format(file)
        url = _safe_audio_url(file.url)
        rate = _bitrate(file)
        if not ext or not url:
            continue
        if quality == "flac" and ext not in _LOSSLESS:
            continue
        if quality in {"320k", "128k"}:
            if ext != "mp3" or rate != int(quality[:-1]) * 1000:
                continue
        candidates.append((file, url, ext, rate))
    if not candidates:
        return None
    file, url, ext, rate = max(candidates, key=lambda row: _rank(row[0]))
    tag = ext.upper() if ext in _LOSSLESS else (f"{rate // 1000}kbps" if rate else ext.upper())
    return UrlResult(url=url, ext="." + ext, quality=tag)


def _detail_files(song_id: str) -> tuple[list[FileInfo], str]:
    try:
        from auth import get_cookie
        account = get_cookie("kuwo")
    except Exception:
        return [], "酷我无法读取当前登录状态"
    headers = make_headers(referer="https://m.kuwo.cn/")
    if account:
        headers["Cookie"] = account
    try:
        with get_client(timeout=15) as client:
            # 禁止跟随重定向，确保登录态只发送到上面的固定平台主机。
            response = client.get(_DETAIL_URL, params={"musicId": song_id, "httpsStatus": 1},
                                  headers=headers, follow_redirects=False)
    except Exception:
        return [], "酷我歌曲详情请求异常，请稍后重试"
    if response.status_code in {401, 403}:
        return [], "酷我需要登录或当前账号没有该音质权限"
    if response.status_code == 429:
        return [], "酷我请求过于频繁，请稍后再试"
    if response.status_code != 200:
        return [], f"酷我歌曲详情请求失败（HTTP {response.status_code}）"
    if len(response.text) > _MAX_DETAIL_CHARS:
        return [], "酷我歌曲详情响应超出大小限制"
    payload = safe_json(response.text)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return [], "酷我歌曲详情接口可能已变化"
    wrapper = payload["data"]
    info = wrapper.get("songinfo", wrapper)
    if not isinstance(info, dict):
        return [], "酷我歌曲详情接口可能已变化"
    return _parse_formats(info.get("formats")), ""


def _mobi_result(song_id: str, quality: str) -> UrlResult | None:
    """公开 mobi 直链接口兜底：只接受未加密且档位匹配的音频，拒绝 mflac。"""
    try:
        from auth import get_cookie
        account = get_cookie("kuwo")
    except Exception:
        account = ""
    headers = make_headers(referer="https://www.kuwo.cn/")
    if account:
        headers["Cookie"] = account
    last_error = ""
    try:
        with get_client(timeout=15) as client:
            for br in _MOBI_BRS.get(quality, ()):
                user = f"C_APK_guanwang_{time.time_ns()}{random.randint(0, 999999)}"
                params = {"f": "web", "source": _MOBI_SOURCE, "from": "PC",
                          "type": "convert_url_with_sign", "br": br,
                          "rid": song_id, "user": user}
                try:
                    response = client.get(_MOBI_URL, params=params, headers=headers,
                                          follow_redirects=False)
                except Exception:
                    return None
                if response.status_code in {401, 403}:
                    return None
                if response.status_code == 429:
                    return UrlResult(error="酷我请求过于频繁，请稍后再试")
                if response.status_code != 200 or len(response.text) > _MAX_DETAIL_CHARS:
                    continue
                payload = safe_json(response.text)
                if not isinstance(payload, dict):
                    continue
                data = payload.get("data")
                if not isinstance(data, dict):
                    continue
                url = _safe_audio_url(data.get("url") if isinstance(data.get("url"), str) else "")
                if not url:
                    continue
                fmt = str(data.get("format") or "").lower().strip()
                try:
                    rate = int(float(data.get("bitrate") or 0))
                except (TypeError, ValueError):
                    rate = 0
                if rate > 100_000:
                    rate //= 1000
                if fmt in _LOSSLESS:
                    ext, actual_quality = "." + fmt, fmt.upper()
                elif fmt == "mp3" or (not fmt and urlsplit(url).path.lower().endswith(".mp3")):
                    if rate <= 0:
                        continue
                    ext, actual_quality = ".mp3", f"{rate}kbps"
                else:
                    last_error = "酷我仅返回加密或未知音频格式"
                    continue
                if quality == "flac" and ext not in (".flac", ".ape"):
                    last_error = "酷我未提供 FLAC/APE 无损下载地址（平台仅返回非无损或加密格式）"
                    continue
                if quality == "320k" and not (ext == ".mp3" and rate >= 280):
                    last_error = "酷我未提供 320kbps MP3 下载地址"
                    continue
                if quality == "128k" and not (ext == ".mp3" and 120 <= rate < 200):
                    last_error = "酷我未提供 128kbps MP3 下载地址"
                    continue
                return UrlResult(url=url, ext=ext, quality=actual_quality)
    except Exception:
        return None
    return UrlResult(error=last_error) if last_error else None


def resolve_url(song: SongInfo, quality: str = "highest") -> UrlResult:
    """解析指定音质；显式档缺少授权直链时返回错误，不默降。"""
    quality = quality or "highest"
    if quality not in _QUALITIES:
        return UrlResult(error="酷我不支持所选音质")
    song_id = str(song.song_id or "").removeprefix("MUSIC_")
    if not song_id.isdigit():
        return UrlResult(error="酷我歌曲 ID 无效")
    files = list(song.files or [])
    selected = _pick(files, quality)
    if selected and (quality != "highest" or selected.ext in {".flac", ".ape"}):
        # 最高档若已有无损直链直接使用；非无损先尝试详情 / mobi 获取更高档。
        return selected
    detailed, error = _detail_files(song_id)
    merged = _pick(files + detailed, quality)
    if merged and (quality != "highest" or merged.ext in {".flac", ".ape"}):
        return merged
    mobile = _mobi_result(song_id, quality)
    if isinstance(mobile, UrlResult) and mobile.url:
        return mobile
    if merged:
        return merged
    if isinstance(mobile, UrlResult) and mobile.error:
        return mobile
    if error:
        return UrlResult(error=error)
    label = {"flac": "FLAC/APE 无损", "320k": "320kbps MP3", "128k": "128kbps MP3"}.get(quality, "可用")
    return UrlResult(error=f"酷我未提供{label}下载地址（可能受歌曲权限或接口限制）")

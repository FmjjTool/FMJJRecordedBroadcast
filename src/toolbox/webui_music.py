"""音乐搜索与下载 WebUI 适配（L3，Qt-free）。

桌面「音乐信息获取 / 音乐下载」合并页的核心动作在此复现：
搜索（单平台或五平台对比）与勾选下载（失败/试听自动换源）。
歌单创建与标签写入不在本模块范围内。
"""

from __future__ import annotations

import json
from typing import Callable, Iterable

from toolbox.output_privacy import json_bytes, public_payload
from toolbox.task_file_log import clean_message

MERGE = "all"
MERGE_LABEL = "五平台对比"

_DOWNLOAD_META_KEYS = ("media_mid", "strMediaMid", "sqhash", "320hash", "HQFileHash",
                       "SQFileHash", "HQHash", "SQHash", "album_audio_id", "AlbumAudioID")


def _public_output(value):
    """Build a bounded public JSON value or refuse without diagnostic content."""
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError() from None


def _logger(on_log):
    consumer = on_log or (lambda _msg: None)

    def log(message):
        try:
            message = _public_output(clean_message(message))
        except Exception:
            return
        consumer(message)

    return log


def _error_text(error):
    # Filtering a truncated prefix cannot recognize a longer registered value.
    return _public_output(str(error))[:200]


def _quality_catalog() -> dict:
    """Keep internal quality selection separate from its public projection."""
    from music.downloader import quality_options
    catalog = {pid: [{"value": value, "label": label} for value, label in quality_options(pid)]
               for pid in ("qq", "kugou", "kuwo", "5sing", "kugou_lite", "novelfm")}
    catalog["all"] = [{"value": "highest", "label": "各平台最高可用"},
                      {"value": "flac", "label": "无损 FLAC / APE"},
                      {"value": "320k", "label": "320k 高音质"},
                      {"value": "192k", "label": "192k 高音质"},
                      {"value": "128k", "label": "128k 标准"}]
    catalog["netease"] = [{"value": "jymaster", "label": "超清母带"},
                          {"value": "lossless", "label": "无损"},
                          {"value": "exhigh", "label": "320k"},
                          {"value": "higher", "label": "192k"},
                          {"value": "standard", "label": "标准"}]
    return {"platforms": catalog}


def download_quality_options() -> dict:
    """桌面与 Web 共用平台音质声明，不在前端手抄参数映射。"""
    return _public_output(_quality_catalog())


def _platforms() -> list[tuple[str, str, type]]:
    from music import ALL_PLATFORMS
    return list(ALL_PLATFORMS)


def _label_map() -> dict[str, str]:
    return {pid: name for pid, name, _ in _platforms()}


def _duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _row(song) -> dict:
    return {
        "platform": song.platform,
        "platform_name": _label_map().get(song.platform, song.platform),
        "song_id": song.song_id,
        "name": song.song_name or song.title,
        "singer": song.singer or "",
        "album": song.album_name or "",
        "album_id": song.album_id or "",
        "duration": int(song.duration or 0),
        "duration_text": _duration_text(song.duration or 0),
        "cover": song.cover_url or "",
        "download_meta": {key: song.extra[key] for key in _DOWNLOAD_META_KEYS
                          if isinstance(song.extra.get(key), (str, int))},
    }


def _song_from_row(row: dict):
    from music.models import SongInfo
    metadata = row.get("download_meta")
    metadata = metadata if isinstance(metadata, dict) else {}
    return SongInfo(
        platform=row.get("platform") or "",
        song_id=str(row.get("song_id") or ""),
        song_name=row.get("name") or "",
        singer=row.get("singer") or "",
        album_name=row.get("album") or "",
        album_id=str(row.get("album_id") or ""),
        duration=int(row.get("duration") or 0),
        cover_url=row.get("cover") or "",
        extra={key: str(metadata[key])[:80] for key in _DOWNLOAD_META_KEYS
               if isinstance(metadata.get(key), (str, int))},
    )


def search(payload: dict, on_log: Callable[[str], None] | None = None,
           is_cancelled: Callable[[], bool] | None = None,
           on_songs: Callable[[list], None] | None = None) -> dict:
    """按关键词搜索歌曲；platform=all 时五平台依次搜并合并。"""
    log = _logger(on_log)
    keyword = str(payload.get("keyword") or "").strip()
    if not keyword:
        raise ValueError("请输入歌曲关键词")
    platform = str(payload.get("platform") or "")
    limit = max(1, min(int(payload.get("limit") or 20), 50))
    known = _label_map()
    if platform != MERGE and platform not in known:
        raise ValueError("未知音乐平台")

    targets = [(MERGE, MERGE_LABEL)] if platform == MERGE else [
        (platform, known[platform])]
    if platform == MERGE:
        targets = [(pid, name) for pid, name, _ in _platforms()]

    items: list[dict] = []
    captured_songs = []
    failures: list[dict] = []
    for pid, name in targets:
        if is_cancelled and is_cancelled():
            break
        log(f"搜索 {name}：{keyword}")
        scraper_cls = next(cls for p, _, cls in _platforms() if p == pid)
        try:
            songs = scraper_cls().search_song(keyword, 1, limit) or []
        except Exception as exc:  # noqa: BLE001 - 单平台失败不影响整体
            failures.append({"platform": pid, "name": name,
                             "error": _error_text(exc)})
            log(f"{name} 失败：{exc}")
            continue
        for song in songs:
            if on_songs is not None:
                # The scraper's identity labels are not a filesystem authority.
                # Keep the original model untouched and canonicalize only the
                # optional snapshot branch used by information exports.
                song = song.model_copy(update={"platform": pid, "platform_name": name})
                captured_songs.append(song)
            items.append(_row(song))
        log(f"{name} 命中 {len(songs)} 首")

    if not items and failures:
        first = failures[0]
        raise ValueError(_public_output(
            f"{first['name']}搜索失败：{first['error']}")) from None
    summary = f"{keyword} · {len(items)} 首"
    if failures:
        summary += f"（{len(failures)} 个平台失败）"
    if on_songs is not None:
        on_songs(captured_songs)
    return _public_output({"keyword": keyword, "items": items, "total": len(items),
                           "failures": failures, "summary": summary})


def download(payload: dict, on_log: Callable[[str], None] | None = None,
             is_cancelled: Callable[[], bool] | None = None) -> dict:
    """下载勾选歌曲，网易云复用共享校验、保存与取消契约。"""
    from music.downloader import download_netease_song, download_song_smart
    from toolbox.config_manager import get_music_download_dir

    log = _logger(on_log)
    rows = payload.get("items") or []
    if not isinstance(rows, list) or not rows:
        raise ValueError("请先勾选要下载的歌曲")
    if len(rows) > 100:
        raise ValueError("一次最多下载 100 首")
    quality = str(payload.get("quality") or "")
    fallback = payload.get("fallback", True)
    if type(fallback) is not bool:
        raise ValueError("换源选项无效，请重新选择")
    include_cover = payload.get("include_cover", True)
    if type(include_cover) is not bool:
        raise ValueError("封面选项无效，请重新选择")
    out_dir = str(get_music_download_dir())
    log("下载目录：歌曲下载目录")

    files: list[dict] = []
    failures: list[dict] = []
    warnings: list[dict] = []
    preview = 0
    for index, row in enumerate(rows, 1):
        if is_cancelled and is_cancelled():
            log("已取消")
            break
        song = _song_from_row(row if isinstance(row, dict) else {})
        title = f"{song.singer} - {song.song_name}".strip(" -")
        log(f"[{index}/{len(rows)}] {title or song.song_id}")
        if not song.song_id or not song.platform:
            failures.append({"title": title, "error": "缺少歌曲 ID 或平台"})
            continue
        try:
            if song.platform == "netease":
                level = {"": "jymaster", "default": "jymaster", "highest": "jymaster",
                         "flac": "lossless", "320k": "exhigh", "192k": "exhigh",
                         "higher": "exhigh",
                         "128k": "standard"}.get(quality, quality)
                if level not in {"jymaster", "jyeffect", "sky", "hires", "lossless",
                                 "exhigh", "standard"}:
                    raise ValueError("网易云不支持所选音质")
                result = download_netease_song(
                    song, out_dir, level, fallback=fallback,
                    include_cover=include_cover, is_cancelled=is_cancelled)
            else:
                result = download_song_smart(song, out_dir, quality,
                                             fallback=fallback,
                                             include_cover=include_cover,
                                             is_cancelled=is_cancelled)
        except Exception as exc:  # noqa: BLE001
            error = ("网易云下载失败，请稍后重试" if song.platform == "netease"
                     else _error_text(exc))
            failures.append({"title": title, "error": error})
            continue
        if getattr(result, "error_code", "") == "cancelled":
            log("已取消")
            break
        if result.success and result.file_path:
            if result.is_preview:
                preview += 1
            warning = ("歌词暂未取得，音频已保存"
                       if song.platform == "netease" and getattr(
                           result, "warning_message", "") == "歌词暂未取得，音频已保存"
                       else "")
            if warning:
                warnings.append({"title": title, "warning": warning})
            files.append({
                "title": title,
                "file": str(result.file_path).replace("\\", "/").rsplit("/", 1)[-1],
                "quality": result.quality or "",
                "preview": bool(result.is_preview),
                "via": result.via_platform or song.platform,
                "warning": warning,
            })
        else:
            raw_error = getattr(result, "error_message", "")
            error = raw_error if isinstance(raw_error, str) and raw_error else "下载失败"
            if song.platform == "netease":
                generic = "网易云下载失败，请稍后重试"
                by_code = {"network": "网易云网络连接失败，请稍后重试",
                           "media_transfer": "网易云媒体传输未完成，请稍后重试",
                           "auth_required": "网易云当前登录状态不可用",
                           "entitlement_denied": "网易云未授权该歌曲下载",
                           "no_download_url": "网易云暂未提供该歌曲的下载地址",
                           "api_response": "网易云接口返回异常，请稍后重试",
                           "unsafe_target": "网易云媒体下载目标不受支持",
                           "tls": "网易云安全连接验证失败",
                           "output": "网易云下载文件保存失败"}
                # Expose only known codes or exact static diagnostics; never
                # pass through exception text, malformed codes, or payloads.
                by_safe_message = {
                    "网易云连接失败，请稍后重试": by_code["network"],
                    "网易云媒体传输失败，请稍后重试": by_code["media_transfer"],
                    "网易云当前登录状态不可用": by_code["auth_required"],
                    "网易云未授权该歌曲下载": by_code["entitlement_denied"],
                    "网易云暂未提供该歌曲的下载地址": by_code["no_download_url"],
                    "网易云接口返回异常，请稍后重试": by_code["api_response"],
                    "网易云媒体下载目标不受支持": by_code["unsafe_target"],
                    "网易云安全连接验证失败": by_code["tls"],
                    "网易云下载文件保存失败": by_code["output"],
                    generic: generic,
                }
                raw_code = getattr(result, "error_code", "")
                code = raw_code if isinstance(raw_code, str) else ""
                error = by_code.get(code, by_safe_message.get(error, generic))
            failures.append({"title": title,
                             "error": error})

    total = len(files) + len(failures)
    parts = [f"成功 {len(files)}"]
    if preview:
        parts.append(f"试听 {preview}")
    if failures:
        parts.append(f"失败 {len(failures)}")
    if warnings:
        parts.append(f"歌词暂未取得，音频已保存（{len(warnings)} 首）")
    return _public_output({"files": files, "failures": failures, "total": total,
                           "preview": preview, "out_dir": "歌曲下载目录",
                           "warnings": warnings,
                           "summary": " / ".join(parts)})

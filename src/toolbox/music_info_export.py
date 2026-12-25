"""桌面「导出选中」用例。只查询入选歌曲的公开资料，不申请媒体或修改搜索缓存。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import secrets
import threading

from music import ALL_PLATFORMS, SearchResult, SongInfo, export_all_formats, metadata
from . import music_complete_songs as source
from .export_output import ExportOutputs
from .output_privacy import clean_text, public_payload

_NAMES = {key: name for key, name, _ in ALL_PLATFORMS}
MAX_BATCH_BYTES = 24 * 1024 * 1024


def _from_row(row, default):
    current = row.get("_song")
    platform = (row.get("_platform_key") or row.get("_platform")
                or getattr(current, "platform", "") or default)
    if platform not in _NAMES:
        raise ValueError("所选歌曲来源不明，请重新检索")
    if isinstance(current, SongInfo):
        song = current.model_copy(deep=True)
        if (song.platform and song.platform != platform
                or row.get("id") and song.song_id and str(row["id"]) != song.song_id):
            raise ValueError("所选歌曲标识不一致，请重新检索")
    else:
        song = SongInfo(extra=dict(row.get("extra") or {}))
    song.platform = platform
    song.platform_name = _NAMES[platform]
    song.song_id = song.song_id or str(row.get("id") or "")
    song.song_name = metadata.text(song.song_name, row.get("name"), song.title)
    song.singer = metadata.text(song.singer, row.get("artists"))
    song.album_name = metadata.text(song.album_name, row.get("album"))
    song.album_id = song.album_id or str(row.get("album_id") or "")
    song.cover_url = metadata.text(song.cover_url, row.get("picUrl"))
    if not metadata.plain_lyrics(song.lyrics):
        song.lyrics = next((raw for raw in (row.get("_lyric"), row.get("lyrics"))
                            if metadata.plain_lyrics(raw)), song.lyrics)
    song.url = metadata.text(song.url, row.get("url"))
    song.release_date = metadata.text(song.release_date, row.get("release_date"))
    if not metadata.seconds(song):
        # 桌面行的 duration 是毫秒，包括网易云单平台的搜索字典。
        ms = row.get("duration") or row.get("dt") or 0
        if str(ms).isascii() and str(ms).isdigit() and len(str(ms)) <= 10:
            song.duration, song.interval = int(ms) // 1000, int(ms)
    if isinstance(row.get("_album"), dict):
        song.extra.setdefault("_album", row["_album"])
    if desc := metadata.description(row):
        song.extra.setdefault("description", desc)
    return song


def _remove_media_urls(fields):
    if isinstance(fields, dict):
        for key, value in list(fields.items()):
            if key.replace("_", "").lower() in {"playurl", "downloadurl", "audiofileurl", "audiourl", "streamurl"}:
                del fields[key]
            else:
                _remove_media_urls(value)
    elif isinstance(fields, list):
        for value in fields:
            _remove_media_urls(value)


def _public(item):
    """仅导出领域数据。移除直链、认证字段、临时参数，保留酷狗公开歌曲标识。"""
    payload = item.model_dump()
    for song in [payload, *payload.get("songs", [])]:
        album = metadata.album_for(song)
        if not album:
            song["extra"].pop("_album", None)
        else:
            album["songs"] = [
                {key: track[key] for key in ("song_id", "song_name", "url", "duration", "track_no") if key in track}
                for track in (album.get("songs") or [])[:50] if isinstance(track, dict)]
        if song.get("platform") == "netease" and "song_id" in song:
            song["url"] = source.public_song_url("netease", song["url"])
    data = public_payload(payload)
    for song in [data, *data.get("songs", [])]:
        _remove_media_urls(song["extra"])
        if "play_url" in song:
            song["play_url"] = ""
        for file in song.get("files", []):
            file["url"] = ""
        if (song.get("platform") == "kugou" and re.fullmatch(r"[a-fA-F0-9]{32}", song.get("song_id", ""))
                and song.get("url") == "https://www.kugou.com/song/"):
            song["url"] += "#hash=" + song["song_id"]
    return type(item).model_validate(data)


def collect_selected(rows, default, keyword, *, cancelled, event):
    if not 1 <= len(rows) <= 300:
        raise ValueError("请每批选择 1 至 300 首歌曲")
    songs = []
    groups = {}
    initial = 0
    for index, row in enumerate(rows):
        if cancelled():
            raise InterruptedError
        song = _from_row(row, default)
        initial += len(song.model_dump_json().encode("utf-8"))
        if initial > MAX_BATCH_BYTES:
            raise ValueError("所选歌曲资料过大，请分批导出")
        songs.append(song)
        groups.setdefault(song.platform, []).append((index, song))

    # 除单次请求上限外，所有平台共用一份导出数据预算，在生成多种格式前拦截。
    used = 0
    lock = threading.Lock()
    stopped = threading.Event()

    def bounded(item):
        nonlocal used
        public = _public(item)
        size = len(public.model_dump_json().encode("utf-8"))
        with lock:
            used += size
            if used > MAX_BATCH_BYTES:
                raise ValueError("歌曲资料过大，请分批导出")
        return public

    def done():
        return stopped.is_set() or cancelled()

    def collect(platform):
        details, albums, exported = {}, {}, {}
        scraper = source._platform_scraper(platform) if platform in source.LINK_FIELDS else None
        for index, song in groups[platform]:
            if done():
                raise InterruptedError
            label = f"{index + 1}. {song.platform_name} · {clean_text(song.song_name)[:40]}"
            event("start", label)
            try:
                if scraper:
                    source.enrich_song(scraper, song, albums=albums, details=details, cancelled=done)
                    if done():
                        raise InterruptedError
                    missing = [name for name, value in (("歌词", metadata.plain_lyrics(song.lyrics)),
                               ("简介", metadata.introduction(song)[0]), ("时长", metadata.seconds(song))) if not value]
                    if missing:
                        song.fetch_warnings.append("未取得" + "、".join(missing))
                    key = (song.platform, song.album_id)
                    if key not in exported and albums.get(key) is not None:
                        exported[key] = bounded(albums[key])
                songs[index] = bounded(song)
            except Exception:
                if done():
                    event("cancelled", label)
                    raise InterruptedError from None
                stopped.set()
                event("done", label, False)
                raise
            event("done", label, True)
        return list(exported.values())

    with ThreadPoolExecutor(max_workers=min(len(groups), 5)) as pool:
        try:
            albums = [album for group in pool.map(collect, groups) for album in group]
        except InterruptedError:
            if stopped.is_set():
                raise ValueError("歌曲资料导出已停止，请减少勾选数量后重试") from None
            raise
    return SearchResult(keyword=clean_text(keyword) or "音乐导出",
                        platforms_available=[_NAMES[key] for key in groups],
                        total_songs=len(songs), total_albums=len(albums), songs=songs, albums=albums)


def _publish(result, cancelled):
    from .config_manager import get_export_subdir
    root = Path(get_export_subdir("music_info")).absolute()
    output = ExportOutputs([root], workspace=root, open_output=lambda p: p.open("xb"),
                           checkpoint=lambda: None, is_cancelled=cancelled,
                           max_total_bytes=128 * 1024 * 1024)
    try:
        staging = output.mkdir_exclusive(root / (".music-" + secrets.token_hex(8)))
        paths = export_all_formats(result, str(staging), literal_strings=True, output=output)
        folder = output.path(paths["输出目录"])
        if folder.parent != staging:
            output.reject()
        destination = root / folder.name
        for i in range(2, 1002):
            if not output.path(destination, missing=True).exists():
                break
            destination = root / f"{folder.name} ({i})"
        else:
            output.reject()
        output.finish()
        # 同盘整目录发布。Windows rename 在目标被抢占时拒绝覆盖。
        folder.rename(destination)
    except BaseException:
        output.cleanup_owned()
        raise
    try:
        staging.rmdir()
    except OSError:
        pass  # 目录不再为空时不清理来历不明的文件。
    return destination


def export_selected(rows, default, keyword, *, cancelled, event, durations_out=None):
    """回执只包含已完成的导出，取消和失败不会覆盖旧结果。"""
    try:
        result = collect_selected(rows, default, keyword, cancelled=cancelled, event=event)
        if cancelled():
            raise InterruptedError
        folder = _publish(result, cancelled)
        songs = result.songs
        if durations_out is not None:
            durations_out.extend(metadata.milliseconds(s) for s in songs)
        return (f"已导出 {len(songs)} 首，简介 {sum(bool(metadata.introduction(s)[0]) for s in songs)} 首，"
                f"歌词 {sum(bool(metadata.plain_lyrics(s.lyrics)) for s in songs)} 首，"
                f"时长 {sum(bool(metadata.seconds(s)) for s in songs)} 首，专辑 {len(result.albums)} 张，"
                f"{sum(bool(s.fetch_warnings) for s in songs)} 首有补充提示。目录 {folder}")
    except InterruptedError:
        return "已取消音乐信息导出"
    except Exception:
        raise ValueError("音乐信息导出失败，请检查导出目录或减少勾选数量后重试") from None

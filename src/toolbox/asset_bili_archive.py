"""B站资源归档：补关联跨日期的视频副本，按视频主名补本地封面。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import unicodedata

from .asset_media_copies import (
    COVER_SUFFIXES as _COVER_SUFFIXES, IMAGE_TYPES as _IMAGE_TYPES, MAX_COVER as _MAX_COVER,
    fold_video_copies, read_owners as _read_owners,
)
from .asset_mp4 import compatible_duration, movie_duration
from .config_manager import configured_export_root, get_export_subdir_path
from .convert_cache_store import ConvertCacheError
from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .utils import DATA_DIR_SUFFIX, norm_platform_dir, sanitize_filename


def _archive_video(path, root):
    """只接受已获取数据下 B站媒体目录中的视频，不解析链接或创建目录。"""
    video = Path(path)
    parts = video.relative_to(root).parts
    if (len(parts) < 2 or not all(valid_name(p) for p in parts)
            or parts[0].endswith(DATA_DIR_SUFFIX)
            or norm_platform_dir(parts[0]) != "bilibili"
            or video.suffix.lower() not in {".mp4", ".mov", ".m4v"}):
        raise ValueError("视频不在 B站归档范围内")
    return video


def _filename_key(text):
    # 对齐下载器的文件名清洗，兼容全角问号。保留完整文本，不能用分桶的前 20 字。
    text = unicodedata.normalize("NFKC", text)
    return sanitize_filename(text, len(text), "")


def _legacy_key(video, root):
    # 作者名可以含下划线。优先使用作者目录确定分界，不拼成一串再比较。
    if not re.match(r"^\d{8}_", video.stem) or re.search(r"~[0-9a-f]{6}\d*$", video.stem):
        return None
    name = video.stem[9:]
    if video.parent.parent == root:
        author, _, title = name.partition("_")
    else:
        author = video.parent.name
        if not name.startswith(author + "_"):
            return None
        title = name[len(author) + 1:]
    return _filename_key(author), _filename_key(title)


def _entry_key(entry):
    author, title = entry.get("author"), entry.get("title")
    if not isinstance(author, str) or not isinstance(title, str):
        return None
    author, title = _filename_key(author), _filename_key(title)
    if not author or author == "未知" or len(re.sub(r"[\W_]", "", title)) < 4:
        return None
    return author, title


def attach_unmatched_videos(entries, media_map, root, *, on_progress=None):
    """常规匹配后补关联，再统一核对已关联及仍落单的视频，供详情、补图和清单共用。"""
    _attach_bili_videos(entries, media_map, root, on_progress=on_progress)
    fold_video_copies(entries, media_map, root, on_progress=on_progress)


def _attach_bili_videos(entries, media_map, root, *, on_progress=None):
    """常规匹配后只收回有明确归属的 B站视频和随附封面，不合并两条采集记录。"""
    groups = [key for key in media_map if key[2] == "bilibili" and key[0]]
    if not groups:
        return
    by_id, by_name, matched = {}, {}, {}
    for entry in entries:
        if (entry.get("platform") != "bilibili" or entry.get("is_dynamic")
                or entry.get("archive_conflict") or entry.get("archive_metadata_issue")
                or not entry.get("video_id")):
            continue
        vid = str(entry.get("video_id") or "")
        if vid.startswith("dyn_"):
            continue
        if vid:
            by_id[vid] = entry
        for media in entry["media_files"]:
            if media["type"] == "video":
                matched[Path(media["path"]).with_suffix("")] = entry
        name = _entry_key(entry)
        if name:
            by_name[name] = entry if name not in by_name else None

    if not by_id and not by_name:
        return
    owners = {}

    def owner_of(path):
        video = _archive_video(path, root)
        if video.parent not in owners:
            owners[video.parent] = _read_owners(video.parent)
        directory = owners[video.parent]
        if directory is None:
            raise ValueError("视频归属无法核对")
        return directory.get(video.stem)

    durations = {}

    def duration_of(path):
        video = _archive_video(path, root)
        if video not in durations:
            with locked_directory(video.parent) as directory, directory.file(video.name) as stream:
                durations[video] = movie_duration(stream, os.fstat(stream.fileno()).st_size)
        return durations[video]

    checked = {}
    for index, key in enumerate(groups):
        if on_progress:
            on_progress("跨日核对", index, len(groups))
        for media in media_map[key]:
            if media["type"] != "video" or media.get("pkg") or media.get("archive_issue"):
                continue
            try:
                video = Path(media["path"])
                owner = owner_of(video)
                # 有归属只认作品 ID。也要排除同日先匹配到另一投稿的情况。
                entry = by_id.get(owner) if owner else by_name.get(_legacy_key(video, root))
                if not entry or not entry.get("date_part") or entry["date_part"] == key[0]:
                    continue
                if id(entry) not in checked:
                    vid = str(entry.get("video_id") or "")
                    originals = [m["path"] for m in entry["media_files"] if m["type"] == "video"]
                    checked[id(entry)] = (originals if all(owner_of(p) in (None, vid)
                                                          for p in originals) else None)
                originals = checked[id(entry)]
                if originals is None:
                    continue
                # 同名旧文件可能是另一场。已有本地视频时，时长冲突或未知不能自动套用原图。
                if not owner and originals and not any(
                        compatible_duration(duration_of(video), duration_of(p)) for p in originals):
                    continue
                matched[video.with_suffix("")] = entry
            except (OSError, TypeError, ValueError):
                continue

    if on_progress:
        on_progress("跨日核对", len(groups), len(groups))
    if not matched:
        return
    # 同一短键中可能还有别的作者、长标题或图片，逐个主名分派，不整桶移动。
    for key in groups:
        remaining = []
        for media in media_map[key]:
            if media.get("archive_issue"):
                remaining.append(media)
                continue
            path = Path(media["path"])
            entry = matched.get(path.with_suffix(""))
            if entry is None and media["type"] == "image":
                for suffix in _COVER_SUFFIXES[1:]:
                    if path.stem.lower().endswith(suffix) and len(path.stem) > len(suffix):
                        entry = matched.get(path.with_name(path.stem[:-len(suffix)]))
                        break
            if entry is None:
                remaining.append(media)
            else:
                media["archive_match"] = "跨日核对"
                entry["media_files"].append(media)
        if remaining:
            media_map[key] = remaining
        else:
            del media_map[key]


@dataclass(frozen=True)
class CoverRequest:
    video: Path
    local: Path | None
    url: str
    source_video: Path | None = None
    owner: str = ""
    expected_key: tuple[str, str] | None = None


def is_live_attachment(media):
    """实况照片的伴随视频不单独要求视频封面。"""
    return (media.get("type") == "video" and not media.get("archive_literal_title")
            and bool(re.search(r"_live\d*$", Path(media["path"]).stem, re.I)))


def video_cover_inventory(files):
    """按主名识别视频附图与缺图视频。只用本条清单，复核窗口仍会核对磁盘。"""
    videos = [Path(m["path"]) for m in files if m.get("type") == "video" and not m.get("pkg")
              and not is_live_attachment(m)]
    if not videos:
        return {}, []
    images = {p.with_suffix(""): p for m in files if m.get("type") == "image"
              and (p := Path(m["path"])).suffix.lower() in _IMAGE_TYPES}
    sources, missing = {}, []
    for video in videos:
        cover = next((images[key] for suffix in _COVER_SUFFIXES
                      if (key := video.with_name(video.stem + suffix)) in images), None)
        if cover:
            sources[cover] = video
        else:
            missing.append(video)
    return sources, missing


def scan_archive_covers(entries):
    """按本次明确选中的视频复核，跨日期副本优先使用原投稿的标题与日期。"""
    from .cover_automation import scan_paths, validate_row_metadata
    from .date_folders import split_date_range

    root = configured_export_root()
    videos, images = {}, set()
    for entry in entries:
        if entry.get("archive_conflict") or entry.get("archive_metadata_issue"):
            continue
        date = entry.get("date_part")
        for media in entry.get("media_files") or []:
            if not isinstance(media, dict) or not media.get("path"):
                continue
            if media.get("type") == "image":
                images.add(Path(media["path"]))
            if media.get("type") != "video" or is_live_attachment(media):
                continue
            try:
                # 保留原路径，交给 scan_paths 逐层拒绝链接，不先解析到链接目标。
                path = Path(media["path"]).relative_to(root).as_posix()
            except (KeyError, TypeError, ValueError):
                continue
            metadata = None
            if (entry.get("platform") == "bilibili" and not entry.get("is_dynamic")
                    and str(entry.get("file_path") or "").lower().endswith(".json")
                    and date and media.get("date_part") and media["date_part"] != date):
                published = str(entry.get("publish_time") or "")[:10]
                day = split_date_range(published)[0] or date
                try:
                    metadata = validate_row_metadata({"title": entry.get("title"), "date": day})
                except ValueError:
                    pass  # 无效原记录仍按文件名复核。
            videos.setdefault(path, metadata)
    rows = scan_paths(root, list(videos))
    discovered = {}
    for row in rows:
        metadata = videos.get(row["video"])
        if metadata and row["status"] == "ready":
            row.update(metadata, reason="沿用原投稿")
        if row["status"] == "exists":
            # 独立生成或下载刚刚完成时，复核清单已看到新图片，卡片可能尚未收到回执。
            video, cover = root / row["video"], root / row["cover"]
            if cover not in images and cover.parent == video.parent:
                try:
                    with locked_directory(video.parent) as directory:
                        directory.check(cover.name)
                    discovered[video] = cover
                except (ValueError, OSError):
                    continue
    return root, rows, discovered


def missing_covers(entries):
    """按每个视频核对清单。只传不可变快照给后台，不在主线程逐文件读盘。"""
    requests = {}
    for entry in entries:
        if (entry.get("platform") != "bilibili" or entry.get("archive_conflict")
                or entry.get("archive_metadata_issue")
                or not str(entry.get("file_path") or "").lower().endswith(".json")):
            continue
        sources, missing = video_cover_inventory(entry.get("media_files") or [])
        if not missing:
            continue
        # 仅复用明确属于同作品另一份视频的封面，不拿图集或其它附件代替。
        owner = str(entry.get("_bili_bvid") or entry.get("video_id") or "")
        expected_key = _entry_key(entry) if sources or len(missing) > 1 else None
        # 多份已配图副本只选唯一的原日期图，来源不明确时仍查官方地址。
        candidates = list(sources) if len(sources) == 1 else [
            image for image in sources if image.stem[:8] == entry.get("date_part")]
        url = str(entry.get("cover_url") or "").strip()
        if not url.startswith(("https://", "http://", "//")):
            url = ""
        for video in missing:
            local = candidates[0] if len(candidates) == 1 else None
            if local and (local.parent != video.parent or local.stem[:8] == video.stem[:8]):
                local = None
            if local or url:
                request = CoverRequest(video, local, url, sources.get(local), owner, expected_key)
                requests.setdefault(video, request)
    return tuple(requests.values())


def _cover_bytes(request, budget, root, directory, owners):
    from .image_safety import image_validate, read_image_bytes
    from .media_download_http import open_response

    if request.local:
        source = request.local
        original = _archive_video(request.source_video, root)
        if (original.parent != request.video.parent or source.parent != original.parent
                or source.suffix.lower() not in _IMAGE_TYPES
                or source.with_suffix("") not in {original.with_name(original.stem + suffix)
                                                 for suffix in _COVER_SUFFIXES}):
            raise ValueError("封面与原视频不匹配")
        original_owner = owners.get(original.stem)
        same_id = request.owner and original_owner == request.owner == owners.get(request.video.stem)
        if not same_id:
            key = _legacy_key(original, root)
            if (original_owner not in (None, request.owner) or not key
                    or key != _legacy_key(request.video, root)):
                raise ValueError("视频副本归属不一致")
        with directory.file(original.name) as stream:
            if not os.fstat(stream.fileno()).st_size:
                raise ValueError("原视频为空")
            data = read_image_bytes(source, max_bytes=_MAX_COVER, check=budget.check)
        budget.consume(len(data))
        expected = _IMAGE_TYPES[source.suffix.lower()]
    else:
        url = request.url
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("http://"):
            url = "https://" + url[7:]
        with open_response(url, "bilibili", budget) as response:
            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            expected = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP",
                        "image/gif": "GIF"}.get(mime)
            if not expected:
                raise ValueError("封面响应类型不支持")
            data = b"".join(response.chunks(maximum=_MAX_COVER))
    info = image_validate(data, max_bytes=_MAX_COVER, allowed_formats=(expected,), check=budget.check)
    if info.get("format") != expected or _IMAGE_TYPES.get(info.get("extension")) != expected:
        raise ValueError("封面类型与图片不一致")
    return data, info["extension"]


def _sibling_cover(directory, video):
    from .cover_automation import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS

    if any(directory.check(video.stem + ext, missing_ok=True) for ext in VIDEO_EXTENSIONS
           if ext != video.suffix.lower()):
        raise ValueError("多个视频对应同一封面名")
    for suffix in _COVER_SUFFIXES:
        for ext in IMAGE_EXTENSIONS:
            name = video.stem + suffix + ext
            if directory.check(name, missing_ok=True):
                if ext not in _IMAGE_TYPES:
                    raise ValueError("已有其它格式封面")
                return directory.path / name
    return None


def backfill_covers(requests, *, cancelled=None):
    """只为当前归档内仍存在的视频补图。路径、来源和发布任一校验失败均保留原文件。"""
    from .media_download_http import Budget

    root = get_export_subdir_path("video_data")
    budget = Budget(cancelled=cancelled, seconds=180, max_bytes=256 * 1024 * 1024,
                    max_requests=512, max_files=512)
    completed, by_folder = {}, {}
    for request in requests:
        if budget.stopped():
            break
        try:
            video = _archive_video(request.video, root)
            with locked_directory(video.parent) as directory, directory.file(video.name) as stream:
                if not os.fstat(stream.fileno()).st_size:
                    raise ValueError("视频为空")
                existing = _sibling_cover(directory, video)
                if existing is None:
                    owners = _read_owners(video.parent, by_folder)
                    if owners is None or owners.get(video.stem) not in (None, request.owner):
                        raise ValueError("视频归属不一致")
                    # 同日的旧匹配按短标题分桶，多视频时不能把另一作品也补成这一张图。
                    if (request.expected_key and video.stem not in owners
                            and _legacy_key(video, root) != request.expected_key):
                        raise ValueError("视频作者或完整标题不一致")
                    budget.consume(files=1)
                    data, ext = _cover_bytes(request, budget, root, directory, owners)
                    with directory.temporary() as temp:
                        with temp.path.open("wb") as output:
                            if output.write(data) != len(data):
                                raise OSError("封面未完整写入")
                            output.flush()
                            os.fsync(output.fileno())
                        if (get_export_subdir_path("video_data") != root
                                or _read_owners(video.parent, by_folder) != owners):
                            raise ValueError("导出目录或视频归属已改变")
                        existing = _sibling_cover(directory, video)
                        budget.check(effect=True)
                        if existing is None:
                            existing = temp.publish(video.stem + ext)
            completed[video] = existing
        except (OSError, ValueError, TypeError, ConvertCacheError) as exc:
            logging.getLogger(__name__).warning("B站归档封面未补齐（%s）", type(exc).__name__)
    return completed

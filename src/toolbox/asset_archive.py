"""资源归档的作品归属。只消费扫描器核对过的文件，保留无法唯一分配的媒体。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from hashlib import sha256
from pathlib import Path
import re
import unicodedata

from .asset_media_copies import read_owners
from .asset_related import comment_source_stem
from .platform_names import DIRECTORY_PLATFORM_NAMES
from .utils import DATA_DIR_SUFFIX, MEDIA_DIR_SUFFIX, norm_platform_dir, sanitize_filename


SCHEMA = 3
# 采集记录的解析字段独立于媒体分类版本。分类变化无需重读所有 JSON。
RECORD_SCHEMA = 2
# 匹配规则独立版本，旧 SQL 可继续启动读取，首次手动刷新再核对已有归属。
MATCH_SCHEMA = 1
IMAGE_EXTENSIONS = frozenset({'.jpg', '.jpeg', '.png', '.gif', '.webp'})
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | {'.mov', '.mp4', '.m4v'}
PLATFORMS = {**DIRECTORY_PLATFORM_NAMES, "youtube": "YouTube", "douyin_member": "抖音会员群"}
_ALIASES = {name.casefold(): key for key, label in PLATFORMS.items() for name in (key, label)}
_CLAIM = re.compile(r"~[0-9a-f]{6}\d*$", re.I)
_IMAGE_SUFFIX = re.compile(r"(?:_封面|[._]cover|_图\d{3}|_\d+)$", re.I)
_LIVE_SUFFIX = re.compile(r"_live\d*$", re.I)
_CONTROLLED_VIDEO_SUFFIX = re.compile(
    r"(?<=_[0-9a-f]{12})_(?:stored_quality_unverified|(?:1080|720|480)P|"
    r"mp4_(?:1080p|720p|hd|sd)_mp4|stream_url(?:_hd)?|mp4_url|"
    r"progressive_qn_(?:6|16|32|64|74|80|112|116|120|125|126|127)_分段(?:0[1-9]|[12]\d|3[0-2]))$", re.I)


def archive_platform(folder):
    """仅供资源归档使用。额外的平台只参与归档浏览，不推断为其它平台。"""
    value = str(folder or "").casefold()
    for suffix in (DATA_DIR_SUFFIX, MEDIA_DIR_SUFFIX):
        if value.endswith(suffix):
            value = value[:-len(suffix)]
            break
    return _ALIASES.get(value) or norm_platform_dir(folder)


def platform_label(key):
    return PLATFORMS.get(key, "未知平台" if key in (None, "", "unknown") else key)


def _clean(value):
    value = unicodedata.normalize("NFKC", str(value or ""))
    return sanitize_filename(value, len(value), "")


def valid_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        return ""
    return value


def work_key(entry):
    platform = entry.get("platform")
    vid = str(entry.get("video_id") or "").strip()
    return (platform, vid) if platform in PLATFORMS and vid else None


def dedupe_entries(entries):
    """同平台、同 ID 以最新采集为准。转载、不同作者的动态保留独立身份。"""
    rows, by_id = [], {}
    for it in entries:
        key = work_key(it)
        if not key or key not in by_id:
            if key:
                by_id[key] = len(rows)
            rows.append(it)
            continue
        idx = by_id[key]
        current = rows[idx]
        if str(it.get("fetched_at") or "") > str(current.get("fetched_at") or ""):
            rows[idx], it = it, current
        rows[idx].setdefault("archive_records", []).extend(
            [it["file_path"], *it.get("archive_records", [])])

    out = []
    for item in rows:
        bvid = item.get("_bili_bvid")
        target = by_id.get(("bilibili", bvid)) if bvid else None
        if (target is not None and item.get("platform") == "bilibili"
                and item.get("is_dynamic") and item.get("_archive_av")
                and not rows[target].get("is_dynamic")
                and valid_date(item.get("date_part")) and item.get("author") not in (None, "", "未知")
                and item.get("title") and all(item.get(k) == rows[target].get(k)
                                              for k in ("date_part", "author", "title"))):
            rows[target].setdefault("archive_records", []).extend(
                [item["file_path"], *item.get("archive_records", [])])
            rows[target].setdefault("archive_aliases", []).append(str(item["video_id"]))
        else:
            out.append(item)
    return out


def _stems(stem, kind):
    """原名优先，同时保留后缀的两种解释，防止把标题末尾的编号当成图片序号。"""
    base = (_IMAGE_SUFFIX if kind == "image" else _CONTROLLED_VIDEO_SUFFIX).sub("", stem)
    if kind != "image" and base == stem:
        base = _LIVE_SUFFIX.sub("", stem)
    return (stem, base) if base and base != stem else (stem,)


def _split(stem, parent):
    day = valid_date(stem[:8]) if stem[8:9] == "_" else ""
    rest = stem[9:] if day else stem
    if parent and rest.startswith(parent + "_"):
        return day, parent, rest[len(parent) + 1:]
    author, sep, title = rest.partition("_")
    return day, author if sep and day else "", title if sep and day else rest


def _comment_attachment(parts):
    """文件区与旧平铺布局中的评论图片，媒体目录中的普通标题保持原样。"""
    if (len(parts) > 1 and archive_platform(parts[0])
            and parts[0].casefold().endswith(DATA_DIR_SUFFIX.casefold())):
        parts = parts[1:]
    return bool(parts and (
        (len(parts) == 1 and comment_source_stem(Path(parts[-1]).stem))
        or (len(parts) == 2 and parts[0].lower().endswith("_images")
            and comment_source_stem(parts[0][:-7]))))


def restore_cached_entries(root, items, metadata):
    """兼容已完成的归档清单。只转换缓存字段，不访问资源目录或源文件。"""
    schema = metadata.get("archive_schema")
    if schema == SCHEMA:
        return items, metadata
    if schema != 2:
        return None
    from .config_manager import EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES
    bases = {Path(root) / mapping["video_data"]
             for mapping in (EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES)}

    def comment(path):
        if not isinstance(path, str) or not path:
            return False
        file = Path(path)
        if ".." in file.parts:
            return False
        for base in bases:
            try:
                parts = file.relative_to(base).parts
            except ValueError:
                continue
            if file.suffix.lower() == ".json":
                return bool((len(parts) == 1 or (len(parts) == 2 and archive_platform(parts[0])))
                            and comment_source_stem(file.stem))
            if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                return _comment_attachment(parts)
        return False

    restored = []
    for item in items:
        if comment(item.get("file_path")):
            continue
        row = dict(item)
        row["media_files"] = [m for m in item.get("media_files") or []
                              if not comment(m.get("path"))]
        if comment(row.get("cover_url")):
            row["cover_url"] = next((m["path"] for m in row["media_files"]
                                     if m.get("type") == "image"), "")
        for field in ("archive_records", "archive_copies"):
            if field in row:
                row[field] = [value for value in row[field]
                              if not comment(value.get("path") if isinstance(value, dict) else value)]
        if not str(row.get("file_path") or "").lower().endswith(".json"):
            row["expected_imgs"] = sum(m.get("type") == "image" for m in row["media_files"])
        restored.append(row)
    return restored, {**metadata, "archive_schema": SCHEMA}


def group_media(root, files, image_extensions, media_map):
    """按实际目录和完整主名分组。不能从导出根目录以上或作者名称猜测平台。"""
    root = Path(root)
    for full in files:
        path = Path(full)
        parts = path.relative_to(root).parts
        kind = "image" if path.suffix.lower() in image_extensions else "video"
        # 评论附件属于采集资料，不参与作品媒体、封面或落单作品计数。
        # 仅识别文件区及旧平铺布局，媒体区的普通标题和资源包保持原样。
        if root.name != "B站资源" and kind == "image":
            if _comment_attachment(parts):
                continue
        media = dict(path=str(path), name=path.name, type=kind)
        if root.name == "B站资源":
            # 包名、类别和根目录共同定位一个包，保留嵌套产物。
            if len(parts) < 2:
                package = path.stem
            else:
                package = parts[1] if len(parts) > 2 else parts[0]
            package_path = root.joinpath(*parts[:2]) if len(parts) > 2 else path.parent / package
            key = ("", str(package_path), "bilibili")
            media.update(date_part="", author=parts[0] if len(parts) > 1 else "",
                         subdir="bilibili", pkg=package)
        else:
            platform = archive_platform(parts[0]) if len(parts) >= 2 else ""
            parent = path.parent.name if len(parts) >= 3 else ""
            stem = _stems(path.stem, kind)[-1]
            day, author, title = _split(stem, parent)
            key = (day, str(path.with_name(stem)), platform)
            media.update(date_part=day, author=author, subdir=platform, archive_title=title)
            if parent:
                media["archive_author_dir"] = parent
            if (len(parts) > 3 or (len(parts) > 1 and not platform)
                    or (parent and not stem.startswith(f"{day}_{parent}_"))):
                media["archive_issue"] = "目录与文件名无法相互印证"
        media_map.setdefault(key, []).append(media)


def _name_key(entry):
    day, author = valid_date(entry.get("date_part")), _clean(entry.get("author"))
    title = _clean(entry.get("title"))
    if day and author and author != "未知" and title:
        return day, author, title
    return None


def _name_keys(entry):
    """完整名称及现有下载器的确定命名。截断后同名仍须唯一，不作前缀推断。"""
    original = _name_key(entry)
    if original is None:
        return set()
    keys = {original}
    limits = [(60, 50)]
    if entry.get("platform") == "bilibili":
        limits.append((80, 80))
    for author_limit, title_limit in limits:
        keys.add((original[0], _clean(sanitize_filename(entry["author"], author_limit, "")),
                  _clean(sanitize_filename(entry["title"], title_limit, ""))))
    key = work_key(entry)
    if key:
        author = _clean(sanitize_filename(entry["author"], 40, "未知"))
        title = _clean(sanitize_filename(entry["title"], 48, "作品"))
        for vid in {key[1], *map(str, entry.get("archive_aliases", ()))}:
            digest = sha256((key[0] + "|" + vid).encode()).hexdigest()[:12]
            keys.add((original[0], author, title + "_" + digest))
    return keys


def _author_keys(entry):
    author = str(entry.get("author") or "")
    values = [author, sanitize_filename(author, 40, ""), sanitize_filename(author, 60, "")]
    if entry.get("platform") == "bilibili":
        values.append(sanitize_filename(author, 80, ""))
    return {_clean(value) for value in values} - {"", "未知"}


def match_media(entries, media_map, *, on_progress=None):
    """逐文件核对。ID 表存在但指向别处、文件主名有歧义时禁止按名称降级。"""
    ids, names, flat_names = {}, defaultdict(list), defaultdict(list)
    for entry in entries:
        key = work_key(entry)
        if key:
            ids[key] = entry
            for alias in entry.get("archive_aliases", ()):
                ids[key[0], alias] = entry
        # 缺少 ID 的同名记录同样构成歧义，不允许另一条直接认领。
        for name in _name_keys(entry):
            for platform in {entry.get("platform"), ""}:
                day, author, title = name
                names[platform, day, author, title].append(entry)
                flat_names[platform, day, author + "_" + title].append(entry)

    folders = defaultdict(list)
    for key, files in media_map.items():
        for media in files:
            if not media.get("pkg") and not media.get("archive_issue"):
                folders[Path(media["path"]).parent].append((key, media))

    assigned, conflicted = set(), set()
    for index, (folder, batch) in enumerate(folders.items()):
        if on_progress:
            on_progress(index, len(folders))
        owners = read_owners(folder)
        if owners is not None:
            normalized = {k.casefold(): v for k, v in owners.items()}
            if len(normalized) != len(owners):
                owners = None
        proposals = []
        for (day, _, platform), media in batch:
            stems = _stems(Path(media["path"]).stem, media["type"])
            # 每份文件只引用原名和去后缀的两个候选列表，不复制整组同名记录。
            candidates = []
            parent = media.get("archive_author_dir")
            if day:
                for stem in stems:
                    if parent:
                        title = _clean(stem[10 + len(parent):])
                        matched = names.get((platform, day, _clean(parent), title))
                    else:
                        matched = flat_names.get((platform, day, _clean(stem[9:])))
                    if matched:
                        candidates.append(matched)
            claims = ({normalized[s.casefold()] for s in stems if s.casefold() in normalized}
                      if owners is not None else set())
            entry = None
            reason = ""
            if owners is None:
                reason = "归属表无法核对"
            elif len(claims) > 1:
                reason = "文件对应多个作品 ID"
            elif claims:
                entry = ids.get((platform, next(iter(claims))))
                if entry is None:
                    reason = "归属表中的作品 ID 缺少采集记录"
                elif (not _author_keys(entry)
                      or (parent and _clean(parent) not in _author_keys(entry))
                      or (not parent and not any(_clean(stems[0][9:]).startswith(a + "_")
                                                 for a in _author_keys(entry)))):
                    reason = "作品 ID 与文件作者不一致"
            elif any(_CLAIM.search(s) for s in stems):
                reason = "重名文件缺少归属记录"
            elif len({id(it) for matches in candidates for it in matches}) > 1:
                reason = "同名文件对应多条采集记录"
            elif candidates:
                if work_key(candidates[0][0]):
                    entry = candidates[0][0]
                else:
                    reason = "匹配的采集记录缺少作品 ID"
            if entry is not None and len(stems) > 1:
                if ((claims and stems[0].casefold() in normalized)
                        or any(_clean(stems[0][9:]) == name[1] + "_" + name[2]
                               for name in _name_keys(entry))):
                    media["archive_literal_title"] = True
            proposals.append((media, entry, candidates, reason, bool(claims)))

        # 所有权文件在枚举中变动时，整目录暂不关联，也不交给跨日推断。
        changed = owners is not None and read_owners(folder) != owners
        for media, entry, candidates, reason, claimed in proposals:
            if changed:
                reason = "核对期间归属表发生变化"
            if reason:
                media["archive_issue"] = reason
                if entry is not None:
                    entry.setdefault("archive_conflict", reason)
                for matches in candidates:
                    if id(matches) in conflicted:
                        continue
                    conflicted.add(id(matches))
                    for candidate in matches:
                        if work_key(candidate):
                            candidate.setdefault("archive_conflict", reason)
            elif entry is not None:
                media["archive_match"] = "作品 ID" if claimed else "日期、作者和确定文件名"
                media["author"] = entry["author"]
                entry["media_files"].append(media)
                assigned.add(id(media))

    if on_progress:
        on_progress(len(folders), len(folders))
    for key in list(media_map):
        remaining = [m for m in media_map[key] if id(m) not in assigned]
        if remaining:
            media_map[key] = remaining
        else:
            del media_map[key]


def unreadable_entry(path):
    """保留无法解析的采集文件，不能把它当作纯文本或可下载作品。"""
    file = Path(path)
    return dict(platform=archive_platform(file.parent.name) or "unknown", video_id="",
                author="", title=file.stem, description="", date_part=valid_date(file.stem[:8]),
                publish_time="", video_url="", cover_url="", play_count=0, like_count=0,
                comment_count=0, file_path=str(file), raw_data={}, media_files=[],
                archive_metadata_issue="采集记录无法读取，请核对文件内容")


def unassigned_entry(files):
    first = files[0]
    package = first.get("pkg")
    images = [m for m in files if m["type"] == "image"]
    issue = next((m.get("archive_issue") for m in files if m.get("archive_issue")), "")
    if not issue and any(m.get("archive_same_content") for m in files):
        issue = "视频内容相同，缺少唯一归属，已分别保留"
    return dict(platform=first.get("subdir") or "unknown", author=first["author"],
                title=package or first.get("archive_title") or first["name"], description="",
                date_part=first["date_part"], publish_time="", video_url="", fetched_at="",
                play_count=0, like_count=0, comment_count=0, duration=0,
                file_path=first["path"], raw_data={}, media_files=files, expected_imgs=len(images),
                cover_url=images[0]["path"] if images else "", archive_package=bool(package),
                archive_conflict="" if package else issue or "没有唯一匹配的采集记录")

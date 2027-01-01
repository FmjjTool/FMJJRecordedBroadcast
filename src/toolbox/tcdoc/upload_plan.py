"""本地已获取数据 → 腾讯文档官方动态的上云只读比对（Qt-free）。

本模块只读本地 JSON / 本地媒体文件与腾讯文档云端实时记录（只读接口），不写任何
文件、不刷新本地快照。用于「本地匹云端」方向：
- 待上云：本地有、云端按同平台身份（或无身份旧行按标题/正文 + 日期 ±1 天）未匹配到；
- 云端缺图：本地命中云端已有行，但云端「封面图」实际图片条数少于本地图片数
  （含云端为空），且本地有可上传的图片线索；
- 云端已齐：命中云端且云端「封面图」图片条数不少于本地，不进入待处理列表。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import stat as stat_module
from typing import Callable

from toolbox.tcdoc import backfill, bridge
from toolbox.utils import sanitize_filename

STATUS_UPLOAD = "upload"
STATUS_MISSING_IMAGES = "missing_images"
# 兼容既有调用与筛选键：缺封面（云端 0 张）同为云端缺图的一种。
STATUS_MISSING_COVER = STATUS_MISSING_IMAGES
STATUS_LABELS = {
    STATUS_UPLOAD: "待上云",
    STATUS_MISSING_IMAGES: "云端缺图",
}
_KIND_FROM_LOCAL = {"视频": "video", "图文": "image", "动态": "dynamic"}
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
_DIR_INDEX: dict[str, tuple[int, dict]] = {}
_OWNERS_CACHE: dict[str, tuple[int, dict]] = {}
_NUMBERED_IMAGE = re.compile(r"^(?P<base>.+)_(?P<num>[0-9]+)$")
_FIGURE_IMAGE = re.compile(r"^(?P<base>.+)_图(?P<num>[0-9]+)$")
_COVER_IMAGE = re.compile(r"^(?P<base>.+)_封面$")


@dataclass(frozen=True)
class LocalUploadCandidate:
    platform: str
    local_index: int
    title: str
    publish_date: str
    video_id: str
    kind: str
    page_url: str
    identity_keys: tuple[str, ...]
    status: str
    local_type: str
    local_relative_path: str
    local_cover_url: str
    local_image_files: tuple[str, ...]
    local_image_url_count: int
    local_item: dict | None = None
    cloud_row_no: int = 0
    cloud_record_id: str = ""
    cloud_row: dict | None = None
    cloud_match_key: str = ""
    cloud_match_method: str = ""
    cloud_match_count: int = 0
    cloud_image_count: int = 0

    @property
    def local_image_count(self) -> int:
        return len(self.local_image_files)

    @property
    def has_local_image_files(self) -> bool:
        return bool(self.local_image_files)

    @property
    def has_any_local_image(self) -> bool:
        return bool(self.local_image_files or self.local_cover_url or self.local_image_url_count)

    @property
    def cloud_has_cover(self) -> bool:
        if self.cloud_row is None:
            return False
        return bool(self.cloud_image_count > 0
                    or backfill._cell_text(self.cloud_row.get("封面图")).strip())

    @property
    def missing_image_count(self) -> int:
        if self.cloud_row is None or self.local_image_count <= 0:
            return 0
        cloud = max(0, int(self.cloud_image_count or 0))
        if cloud == 0 and backfill._cell_text(self.cloud_row.get("封面图")).strip():
            cloud = 1
        return max(0, self.local_image_count - cloud)


@dataclass(frozen=True)
class LocalUploadSummary:
    platform: str
    label: str
    local_total: int
    matched_cloud: int
    completed: int
    uploadable: int
    missing_cover: int
    missing_cover_no_local_image: int
    uploadable_with_files: int
    missing_cover_with_files: int
    missing_images: int = 0


@dataclass(frozen=True)
class LocalUploadPlan:
    # 字段名保留兼容，值为本次从腾讯文档云端实时读取的时间
    snapshot_time: str
    export_root: Path
    summaries: tuple[LocalUploadSummary, ...]
    candidates: tuple[LocalUploadCandidate, ...]
    total_local: int
    total_matched: int
    total_completed: int
    total_uploadable: int
    total_missing_cover: int
    total_missing_cover_no_local_image: int
    total_uploadable_with_files: int
    total_missing_cover_with_files: int
    direction: str = "local_to_cloud"

    @property
    def total_candidates(self) -> int:
        return len(self.candidates)

    @property
    def total_missing_images(self) -> int:
        return self.total_missing_cover


def _dir_index(directory: Path) -> dict:
    """缓存目录内文件清单，覆盖单图、序号多图、新下载器 _图NNN 与 _封面。"""
    directory = Path(directory)
    try:
        stamp = directory.stat().st_mtime_ns
    except OSError:
        stamp = 0
    key = str(directory)
    cached = _DIR_INDEX.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    files: dict[str, Path] = {}
    by_prefix: dict[str, list[tuple[str, Path]]] = {}
    by_stem: dict[str, list[tuple[str, Path]]] = {}
    numbered: dict[str, list[tuple[int, str, Path]]] = {}
    covers: dict[str, list[tuple[str, Path]]] = {}
    if stamp:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file() or entry.is_symlink():
                            continue
                    except OSError:
                        continue
                    name = entry.name.lower()
                    if not name.endswith(_IMAGE_SUFFIXES):
                        continue
                    path = Path(entry.path)
                    files[name] = path
                    start = 0
                    while True:
                        dot = name.find(".", start)
                        if dot < 0:
                            break
                        by_prefix.setdefault(name[:dot], []).append((name, path))
                        start = dot + 1
                    stem = os.path.splitext(name)[0]
                    by_stem.setdefault(stem, []).append((name, path))
                    match = _NUMBERED_IMAGE.fullmatch(stem) or _FIGURE_IMAGE.fullmatch(stem)
                    if match:
                        numbered.setdefault(match.group("base"), []).append(
                            (int(match.group("num")), name, path))
                        continue
                    cover = _COVER_IMAGE.fullmatch(stem)
                    if cover:
                        covers.setdefault(cover.group("base"), []).append((name, path))
        except OSError:
            files = {}
            by_prefix = {}
            by_stem = {}
            numbered = {}
            covers = {}
    index = {"files": files, "by_prefix": by_prefix, "by_stem": by_stem,
             "numbered": numbered, "covers": covers}
    _DIR_INDEX[key] = (stamp, index)
    return index


def _stem_owners(directory: Path) -> dict:
    path = Path(directory) / ".stem_owners.json"
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return {"registered": {}, "by_owner": {}}
    key = str(path)
    cached = _OWNERS_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        owners = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        owners = {}
    if not isinstance(owners, dict):
        owners = {}
    registered: dict[str, list[tuple[str, str]]] = {}
    by_owner: dict[str, list[tuple[int, str]]] = {}
    for order, (name, owner) in enumerate(owners.items()):
        if _safe_stem_name(name):
            registered.setdefault(name.lower(), []).append((name, owner))
            if isinstance(owner, str):
                by_owner.setdefault(owner, []).append((order, name))
    data = {"registered": registered, "by_owner": by_owner}
    _OWNERS_CACHE[key] = (stamp, data)
    return data


def _safe_stem_name(value: str) -> bool:
    return (isinstance(value, str) and value not in ("", ".", "..")
            and not any(ord(char) < 32 or char in '<>:"/\\|?*' for char in value)
            and not value.endswith((".", " ")))


def _owned_stems(directory: Path, stem: str, owner_ids: set[str],
                 owners_data: dict | None = None) -> list[str]:
    data = owners_data if owners_data is not None else _stem_owners(directory)
    registered = data["registered"]
    by_owner = data["by_owner"]
    identities = {str(value) for value in owner_ids if value}
    owned: list[tuple[int, str]] = []
    for identity in identities:
        owned.extend(by_owner.get(identity, ()))
    if owned:
        selected: dict[str, str] = {}
        for _order, name in sorted(owned, key=lambda item: item[0]):
            if _safe_stem_name(name) and all(
                    isinstance(owner, str) and owner in identities
                    for _, owner in registered.get(name.lower(), ())):
                selected.setdefault(name.lower(), name)
        return sorted(selected.values(), key=lambda name: name.lower() != stem.lower())
    return [stem] if _safe_stem_name(stem) and stem.lower() not in registered else []


def _owner_ids(video_id: str, keys: tuple[str, ...]) -> set[str]:
    ids = {video_id} if video_id else set()
    if video_id.startswith("dyn_"):
        ids.add(video_id[4:])
    for key in keys:
        suffix = key.rsplit(":", 1)[-1]
        if suffix:
            ids.add(suffix)
            if key.startswith("bilibili:dynamic:"):
                ids.add("dyn_" + suffix)
    return ids


def _local_image_files(export_root: Path, platform: str,
                       item: dict, video_id: str, keys: tuple[str, ...],
                       root_resolved: Path | None = None,
                       media_cache: dict | None = None) -> tuple[str, ...]:
    media_folder = backfill.PLATFORM_FOLDERS[platform].replace("_文件", "_媒体")
    author = sanitize_filename(str(item.get("作者") or "未知"))
    title = sanitize_filename(str(item.get("标题") or ""), 50)
    day = re.sub(r"[^0-9]", "", str(item.get("发布时间") or "")[:10])
    if not author or not title or not day:
        return ()
    directory = export_root / media_folder / author
    root_abs = root_resolved or export_root.resolve()
    cache_key = str(directory)
    cached = media_cache.get(cache_key) if media_cache is not None else None
    if cached is None:
        cached = {"exists": False, "owners": None, "index": None}
        try:
            if directory.is_dir() and not directory.is_symlink():
                directory_abs = directory.resolve()
                if directory_abs.is_relative_to(root_abs):
                    cached = {"exists": True, "owners": _stem_owners(directory),
                              "index": _dir_index(directory)}
        except OSError:
            pass
        if media_cache is not None:
            media_cache[cache_key] = cached
    if not cached["exists"]:
        return ()
    stem = f"{day}_{author}_{title}"
    stems = _owned_stems(directory, stem, _owner_ids(video_id, keys), cached["owners"])
    if not stems:
        return ()
    by_prefix = cached["index"]["by_prefix"]
    by_stem = cached["index"].get("by_stem", {})
    numbered = cached["index"].get("numbered", {})
    covers = cached["index"].get("covers", {})
    numbered_found: list[tuple[int, str, Path]] = []
    plain_found: list[tuple[str, Path]] = []
    cover_found: list[tuple[str, Path]] = []
    for stem_value in stems:
        low = stem_value.lower()
        numbered_found.extend(numbered.get(low, ()))
        plain_found.extend(by_stem.get(low, ()))
        cover_found.extend(covers.get(low, ()))
        # 兼容旧缓存里没有 by_stem/numbered 时仍按旧前缀精确查同名图。
        if not (by_stem or numbered or covers):
            for name, path in by_prefix.get(low, ()):
                if name.startswith(low + ".") and any(
                        name.endswith(ext) for ext in _IMAGE_SUFFIXES):
                    plain_found.append((name, path))
    # 与单条上传一致：多图取序号图片（按数字顺序）；没有序号图时取同名单图；
    # 只有 _封面 时才用封面兜底，避免把封面缩略图额外算作一张正文图片。
    if numbered_found:
        selected = [(name, path) for _num, name, path in sorted(
            numbered_found, key=lambda item: (item[0], item[1]))]
    elif plain_found:
        selected = sorted(plain_found, key=lambda item: item[0])
    elif cover_found:
        selected = sorted(cover_found, key=lambda item: item[0])
    else:
        selected = []
    found: list[str] = []
    seen: set[str] = set()
    for name, path in selected:
        if name in seen:
            continue
        seen.add(name)
        try:
            # _dir_index 已跳过符号链接；此处只做词法相对路径，避免逐文件 resolve 的磁盘开销。
            relative = path.relative_to(root_abs).as_posix()
        except (OSError, ValueError):
            continue
        found.append(relative)
    return tuple(found)


def _local_image_url_count(item: dict) -> int:
    raw = item.get("原始数据")
    if not isinstance(raw, dict):
        return 0
    best = 0
    for key in ("images", "image_urls", "pics", "image_infos", "image_list"):
        value = raw.get(key)
        if isinstance(value, list):
            best = max(best, len(value))
    return best


def _is_cover_missing(row: dict) -> bool:
    return not backfill._cell_text(row.get("封面图")).strip()


def _match_method(key: str) -> str:
    if ":tcdoc:" in key:
        return "内容指纹"
    if key.startswith("bilibili:dynamic:"):
        return "动态链接"
    if key.startswith("bilibili:video:"):
        return "作品ID/链接"
    if key.startswith("weibo:"):
        return "微博ID/链接"
    return "作品链接/ID"


def _cloud_cover_text(row: dict) -> str:
    return backfill._cell_text(row.get("封面图")).strip()


def _info_cloud_image_count(info: dict) -> int:
    """云端行图片条数：优先取实时读取保留的原始条目数，旧数据按封面文本兜底。"""
    fallback = 1 if _cloud_cover_text(info.get("row") or {}) else 0
    counts = info.get("image_counts")
    if isinstance(counts, dict) and "封面图" in counts:
        value = counts.get("封面图")
        if type(value) is int and value > 0:
            return value
        if type(value) is int and value == 0:
            return fallback
    return fallback


def _cloud_row_complete(info: dict, local_image_count: int) -> bool:
    cloud_count = _info_cloud_image_count(info)
    if local_image_count > 0:
        return cloud_count >= local_image_count
    return cloud_count > 0


def load_plan(*, export_root=None, client=None,
              cancel: Callable[[], bool] | None = None) -> LocalUploadPlan:
    """只读比对本地已获取数据与腾讯文档云端实时记录，生成上云待处理候选。"""
    root = backfill._safe_export_root(export_root)
    root_resolved = root.resolve()
    counts = {p: {"local": 0, "matched": 0, "completed": 0, "upload": 0,
                  "missing_cover": 0, "missing_no_image": 0,
                  "upload_files": 0, "missing_files": 0} for p in backfill.PLATFORMS}
    candidates: list[LocalUploadCandidate] = []
    media_cache: dict[str, dict] = {}
    local_records: list[dict] = []

    # 云端实时读取与本地扫描互不依赖，并行执行；云端读取通常 5-10 秒，可被扫描时间覆盖。
    cloud_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tcdoc-cloud")
    cloud_future = cloud_pool.submit(backfill.read_live_cloud_rows,
                                     client=client, cancel=cancel,
                                     include_image_counts=True)
    try:
        for platform in backfill.PLATFORMS:
            if cancel and cancel():
                raise InterruptedError("上云比对已取消")
            folder = root_resolved / backfill.PLATFORM_FOLDERS[platform]
            if not folder.is_dir():
                continue
            local_index = 0
            def load_json_file(path):
                if cancel and cancel():
                    raise InterruptedError("上云比对已取消")
                name = path.name
                relative_parts = path.relative_to(folder).parts
                if (name.startswith(".") or name.startswith("_")
                        or name.endswith("_raw.json") or name.endswith("_comments.json")
                        or any(part.startswith(".") for part in relative_parts)):
                    return None
                try:
                    file_stat = path.lstat()
                    if stat_module.S_ISLNK(file_stat.st_mode):
                        return None
                    if not stat_module.S_ISREG(file_stat.st_mode):
                        return None
                    if file_stat.st_size > backfill._MAX_LOCAL_JSON_BYTES:
                        raise backfill.BackfillError("读取本地已获取数据失败，已停止上云比对")
                    return path, json.loads(path.read_text(encoding="utf-8"))
                except backfill.BackfillError:
                    raise
                except Exception as exc:
                    raise backfill.BackfillError("读取本地已获取数据失败，已停止上云比对") from exc

            paths = sorted(folder.rglob("*.json"))
            with ThreadPoolExecutor(max_workers=6,
                                    thread_name_prefix="tcdoc-local") as pool:
                loaded = list(pool.map(load_json_file, paths))
            for entry in loaded:
                if entry is None:
                    continue
                path, data = entry
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    local_index += 1
                    counts[platform]["local"] += 1
                    title = backfill._cell_text(item.get("标题")).strip() or "（未命名条目）"
                    parsed_day = backfill._parse_date(item.get("发布时间"))
                    publish_date = parsed_day.isoformat() if parsed_day else ""
                    video_id = backfill._cell_text(item.get("视频ID")).strip()
                    raw_type = backfill._cell_text(item.get("类型")).strip()
                    kind = _KIND_FROM_LOCAL.get(raw_type, "video")
                    page_url = (backfill._cell_text(item.get("链接")).strip()
                                or backfill._cell_text(item.get("原始URL")).strip())
                    keys = tuple(sorted(backfill._local_identity_keys(platform, item)))
                    cover_url = backfill._cell_text(item.get("封面URL")).strip()
                    image_files = _local_image_files(
                        root_resolved, platform, item, video_id, keys, root_resolved,
                        media_cache)
                    image_url_count = _local_image_url_count(item)
                    norm_title = bridge._norm_title(title)[:backfill._FUZZY_MAX_CHARS]
                    norm_body = bridge._norm_title(
                        backfill._cell_text(item.get("正文")))[:backfill._FUZZY_MAX_CHARS]
                    try:
                        relative_path = path.relative_to(root_resolved).as_posix()
                    except (OSError, ValueError):
                        relative_path = path.name
                    local_records.append({
                        "platform": platform,
                        "local_index": local_index,
                        "title": title,
                        "parsed_day": parsed_day,
                        "publish_date": publish_date,
                        "video_id": video_id,
                        "raw_type": raw_type,
                        "kind": kind,
                        "page_url": page_url,
                        "keys": keys,
                        "cover_url": cover_url,
                        "image_files": image_files,
                        "image_url_count": image_url_count,
                        "norm_title": norm_title,
                        "norm_body": norm_body,
                        "relative_path": relative_path,
                        "item": item,
                    })
        cloud_read_time, rows = cloud_future.result()
    finally:
        cloud_pool.shutdown(wait=True)

    cloud_keys: dict[str, dict[str, list[dict]]] = {p: {} for p in backfill.PLATFORMS}
    cloud_text: dict[str, dict[str, list[tuple[str, str, dict]]]] = {
        p: {} for p in backfill.PLATFORMS}
    for entry in rows:
        if len(entry) == 4:
            row_no, record_id, row, image_counts = entry
        else:
            row_no, record_id, row = entry
            image_counts = {}
        if cancel and cancel():
            raise InterruptedError("上云比对已取消")
        platform = bridge._platform_of(backfill._cell_text(row.get("发布平台")))
        if platform not in cloud_keys:
            continue
        info = {"row_no": row_no, "record_id": record_id, "row": row,
                "image_counts": image_counts if isinstance(image_counts, dict) else {}}
        keys = backfill._row_identity_keys(platform, row)
        day = backfill._parse_date(row.get("发布时间"))
        for key in keys:
            cloud_keys[platform].setdefault(key, []).append(info)
        if not keys and day is not None:
            identity = backfill._content_fingerprint(platform, row, day)
            if identity is not None:
                cloud_keys[platform].setdefault(identity[0], []).append(info)
            cloud_title = bridge._norm_title(
                backfill._cell_text(row.get("作品标题")))[:backfill._FUZZY_MAX_CHARS]
            cloud_body = bridge._norm_title(
                backfill._cell_text(row.get("作品内容")))[:backfill._FUZZY_MAX_CHARS]
            if cloud_title or cloud_body:
                cloud_text[platform].setdefault(day.isoformat(), []).append(
                    (cloud_title, cloud_body, info))

    for record in local_records:
        if cancel and cancel():
            raise InterruptedError("上云比对已取消")
        platform = record["platform"]
        local_index = record["local_index"]
        title = record["title"]
        parsed_day = record["parsed_day"]
        keys = record["keys"]
        cover_url = record["cover_url"]
        image_files = record["image_files"]
        image_url_count = record["image_url_count"]
        norm_title = record["norm_title"]
        norm_body = record["norm_body"]
        relative_path = record["relative_path"]
        item = record["item"]

        matched: list[tuple[dict, str, str]] = []
        seen_rows: set[tuple[int, str]] = set()
        for key in keys:
            for info in cloud_keys[platform].get(key, ()):
                row_key = (int(info["row_no"]), str(info["record_id"]))
                if row_key in seen_rows:
                    continue
                seen_rows.add(row_key)
                matched.append((info, key, _match_method(key)))
        if not matched and norm_title and parsed_day is not None:
            for delta in (-1, 0, 1):
                bucket = cloud_text[platform].get(
                    (parsed_day + timedelta(days=delta)).isoformat(), ())
                for cloud_title, cloud_body, info in bucket:
                    row_key = (int(info["row_no"]), str(info["record_id"]))
                    if row_key in seen_rows:
                        continue
                    if backfill._title_similar(cloud_title, norm_title, norm_body):
                        seen_rows.add(row_key)
                        matched.append((info, "", "文本相似（无身份旧行）"))
                        break

        if matched:
            counts[platform]["matched"] += 1
            if any(_cloud_row_complete(info, len(image_files))
                   for info, _k, _m in matched):
                counts[platform]["completed"] += 1
                continue
            info, match_key, match_method = matched[0]
            if not (image_files or cover_url or image_url_count):
                counts[platform]["missing_no_image"] += 1
                continue
            counts[platform]["missing_cover"] += 1
            if image_files:
                counts[platform]["missing_files"] += 1
            candidates.append(LocalUploadCandidate(
                platform=platform,
                local_index=local_index,
                title=title,
                publish_date=record["publish_date"],
                video_id=record["video_id"],
                kind=record["kind"],
                page_url=record["page_url"],
                identity_keys=keys,
                status=STATUS_MISSING_IMAGES,
                local_type=record["raw_type"],
                local_relative_path=relative_path,
                local_cover_url=cover_url,
                local_image_files=image_files,
                local_image_url_count=image_url_count,
                local_item=dict(item),
                cloud_row_no=int(info["row_no"]),
                cloud_record_id=str(info["record_id"]),
                cloud_row=dict(info["row"]),
                cloud_match_key=match_key,
                cloud_match_method=match_method,
                cloud_match_count=len(matched),
                cloud_image_count=_info_cloud_image_count(info),
            ))
        else:
            counts[platform]["upload"] += 1
            if image_files:
                counts[platform]["upload_files"] += 1
            candidates.append(LocalUploadCandidate(
                platform=platform,
                local_index=local_index,
                title=title,
                publish_date=record["publish_date"],
                video_id=record["video_id"],
                kind=record["kind"],
                page_url=record["page_url"],
                identity_keys=keys,
                status=STATUS_UPLOAD,
                local_type=record["raw_type"],
                local_relative_path=relative_path,
                local_cover_url=cover_url,
                local_image_files=image_files,
                local_image_url_count=image_url_count,
                local_item=dict(item),
            ))

    platform_order = {p: index for index, p in enumerate(backfill.PLATFORMS)}
    candidates.sort(key=lambda c: (
        platform_order.get(c.platform, 99),
        "" if c.status == STATUS_MISSING_COVER else "1",
        -int(c.publish_date.replace("-", "")) if c.publish_date else 0,
        c.local_index,
    ))
    # 按平台分组；同平台内待补封面优先，再按发布日期新→旧，同日保持本地文件顺序。
    summaries = tuple(LocalUploadSummary(
        platform=p,
        label=backfill.PLATFORM_LABELS[p],
        local_total=counts[p]["local"],
        matched_cloud=counts[p]["matched"],
        completed=counts[p]["completed"],
        uploadable=counts[p]["upload"],
        missing_cover=counts[p]["missing_cover"],
        missing_cover_no_local_image=counts[p]["missing_no_image"],
        uploadable_with_files=counts[p]["upload_files"],
        missing_cover_with_files=counts[p]["missing_files"],
        missing_images=counts[p]["missing_cover"],
    ) for p in backfill.PLATFORMS)
    return LocalUploadPlan(
        snapshot_time=cloud_read_time,
        export_root=root,
        summaries=summaries,
        candidates=tuple(candidates),
        total_local=sum(c.local_total for c in summaries),
        total_matched=sum(c.matched_cloud for c in summaries),
        total_completed=sum(c.completed for c in summaries),
        total_uploadable=sum(c.uploadable for c in summaries),
        total_missing_cover=sum(c.missing_cover for c in summaries),
        total_missing_cover_no_local_image=sum(c.missing_cover_no_local_image for c in summaries),
        total_uploadable_with_files=sum(c.uploadable_with_files for c in summaries),
        total_missing_cover_with_files=sum(c.missing_cover_with_files for c in summaries),
    )


def format_summary(plan: LocalUploadPlan) -> str:
    parts = [
        f"本地 {plan.total_local:,} 条",
        f"已匹配云端 {plan.total_matched:,} 条",
        f"云端缺图 {plan.total_missing_cover:,} 条",
        f"待上云 {plan.total_uploadable:,} 条",
    ]
    if plan.total_uploadable_with_files or plan.total_missing_cover_with_files:
        parts.append(
            f"有本地图片文件：待上云 {plan.total_uploadable_with_files:,}、"
            f"云端缺图 {plan.total_missing_cover_with_files:,}")
    return "；".join(parts)


def filter_candidates(candidates, platform: str | None, image_filter: str):
    """按平台与图片/状态筛选候选，返回新列表（保持顺序）。"""
    result = []
    for candidate in candidates:
        if platform is not None and candidate.platform != platform:
            continue
        if image_filter == "has_local_files" and not candidate.has_local_image_files:
            continue
        if image_filter == "no_local_files" and candidate.has_local_image_files:
            continue
        if image_filter == "cloud_missing_cover" and candidate.status != STATUS_MISSING_COVER:
            continue
        if image_filter == "upload_pending" and candidate.status != STATUS_UPLOAD:
            continue
        if image_filter == "image_kind" and candidate.kind not in ("image", "dynamic"):
            continue
        result.append(candidate)
    return result

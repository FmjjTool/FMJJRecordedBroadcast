"""本地已获取数据 → 腾讯文档官方动态的上云只读比对（Qt-free）。

本模块只读本地 JSON / 本地媒体文件与腾讯文档云端实时记录（只读接口），不写任何
文件、不刷新本地快照。用于「本地匹云端」方向：
- 待上云：本地有、云端按同平台身份（或无身份旧行按标题/正文 + 日期 ±1 天）未匹配到；
- 云端缺图：本地命中云端已有行，但云端「封面图」实际图片条数少于本地图片数
  （含云端为空），且本地有可上传的图片线索；
- 封面异常：云端图片条数已不少于本地，但云端图片标题日期与记录发布日期不符且
  标题与作品标题不相似（只读识别，需用户显式选择覆盖修复）；
- 云端已齐：命中云端且云端「封面图」图片条数不少于本地、未发现封面异常，不进入待处理列表。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import functools
import json
import os
from pathlib import Path
import re
import stat as stat_module
from typing import Callable

from toolbox.tcdoc import backfill, bridge, field_maps, text_backfill
from toolbox.tcdoc.proofreading import post_fields
from toolbox.utils import sanitize_filename

STATUS_UPLOAD = "upload"
STATUS_MISSING_IMAGES = "missing_images"
# 云端图片张数与本地相同或更多，但云端图片标题显示属于其它日期/作品；只读标出，需人工选择覆盖修复。
STATUS_COVER_MISMATCH = "cover_mismatch"
# 云端已有唯一对应行、图片无需处理，但已匹配到的正文/作者/发布时间/链接与本地存在差异。
STATUS_TEXT_BACKFILL = "text_backfill"
# 兼容既有调用与筛选键：缺封面（云端 0 张）同为云端缺图的一种。
STATUS_MISSING_COVER = STATUS_MISSING_IMAGES
STATUS_LABELS = {
    STATUS_UPLOAD: "待上云",
    STATUS_MISSING_IMAGES: "云端缺图",
    STATUS_COVER_MISMATCH: "封面异常",
    STATUS_TEXT_BACKFILL: "字段待回填",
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
    upload_values: tuple[tuple[str, str], ...] = ()
    cloud_row_no: int = 0
    cloud_record_id: str = ""
    cloud_row: dict | None = None
    cloud_match_key: str = ""
    cloud_match_method: str = ""
    cloud_match_count: int = 0
    cloud_image_count: int = 0
    cloud_mismatch_count: int = 0
    cloud_mismatch_titles: tuple[str, ...] = ()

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
    cover_mismatch: int = 0
    text_backfill: int = 0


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
    total_cover_mismatch: int = 0
    # 云端已有唯一行、图片无需处理，但勾选字段存在可回填差异的条目（动态按规则筛选）。
    text_candidates: tuple[LocalUploadCandidate, ...] = ()
    total_text_backfill: int = 0

    @property
    def total_candidates(self) -> int:
        return len(self.candidates)

    @property
    def total_text_candidates(self) -> int:
        return len(self.text_candidates)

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


def _owner_ids(video_id: str, keys: tuple[str, ...], item: dict | None = None) -> set[str]:
    ids = {video_id} if video_id else set()
    if video_id.startswith("dyn_"):
        ids.add(video_id[4:])
    for key in keys:
        suffix = key.rsplit(":", 1)[-1]
        if suffix:
            ids.add(suffix)
            if key.startswith("bilibili:dynamic:"):
                ids.add("dyn_" + suffix)
    # 旧版媒体下载器在没有视频 ID 时以 local_YYYYMMDDHHMMSS（发布时间到秒）登记归属。
    # 同一目录同名 stem 的归属已按完整标题和日期校验，这里只补齐该发布时间分钟的 60 个秒值。
    if isinstance(item, dict):
        raw = backfill._cell_text(item.get("发布时间")).strip()
        match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})", raw)
        if match:
            year, month, day, hour, minute = (int(part) for part in match.groups())
            prefix = f"local_{year:04d}{month:02d}{day:02d}{hour:02d}{minute:02d}"
            ids.update(f"{prefix}{second:02d}" for second in range(60))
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
    stems = _owned_stems(directory, stem, _owner_ids(video_id, keys, item), cached["owners"])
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


_IMAGE_TITLE_DATE_PATTERNS = (
    re.compile(r"^(20\d{2})[-_/.](\d{1,2})[-_/.](\d{1,2})"),
    re.compile(r"^(20\d{2})(\d{2})(\d{2})"),
    re.compile(r"^(20\d{2})年(\d{1,2})月(\d{1,2})日"),
)
_IMAGE_TITLE_DATE_PREFIX = re.compile(
    r"^(?:20\d{2}[-_/.]\d{1,2}[-_/.]\d{1,2}"
    r"(?:[ _-]\d{1,2}[_:时]\d{1,2}(?:[_:分]\d{1,2}秒?)?)?"
    r"|20\d{2}年\d{1,2}月\d{1,2}日(?:\d{1,2}时\d{1,2}分(?:\d{1,2}秒)?)?"
    r"|20\d{2}\d{2}\d{2})[ _-]*"
)


def _image_title_day(title: str) -> str:
    text = str(title or "").strip()
    for pattern in _IMAGE_TITLE_DATE_PATTERNS:
        match = pattern.match(text)
        if not match:
            continue
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return ""
    return ""


def _image_title_remainder(title: str) -> str:
    text = _IMAGE_TITLE_DATE_PREFIX.sub("", str(title or "").strip(), count=1)
    text = re.sub(r"^BV[0-9A-Za-z]+", "", text)
    text = re.sub(r"\.(?:jpe?g|png|webp|gif|bmp)$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"_(?:\d+|图\d+|封面)$", "", text)
    return text.strip(" _-")


def _image_title_matches_record(title: str, record_norm: str) -> bool:
    remainder = _image_title_remainder(title)
    if not remainder:
        return False
    candidates = [remainder]
    parts = remainder.split("_")
    for index in range(1, len(parts)):
        candidates.append("_".join(parts[index:]))
    for candidate in candidates:
        norm = bridge._norm_title(candidate)[:backfill._FUZZY_MAX_CHARS]
        if norm and backfill._title_similar(norm, record_norm, ""):
            return True
    return False


def _upload_text_match_score(cloud_title: str, local_title: str,
                             local_body: str, author_norm: str = "") -> float:
    """无身份旧行的文本匹配分；禁止仅用账号名或短标题包含关系误绑。

    返回 0 表示不匹配；分数越高越可信，用于同日多候选时唯一归属。
    """
    if not cloud_title:
        return 0.0
    best = 0.0
    for local_text, is_title in ((local_title, True), (local_body, False)):
        if not local_text:
            continue
        if (is_title and author_norm and local_title == author_norm
                and cloud_title != local_title):
            # 标题只有账号名时，不能因为云端长标题里包含账号名就当成同一作品。
            continue
        score = 0.0
        if cloud_title == local_text and len(local_text) >= 4:
            score = 1.0 if is_title else 0.97
        elif len(local_text) >= 8 and (
                cloud_title.startswith(local_text[:20]) or local_text[:20] in cloud_title):
            shorter = min(len(local_text), len(cloud_title))
            longer = max(len(local_text), len(cloud_title))
            if shorter >= 8:
                score = 0.55 + 0.4 * (shorter / max(1, longer))
        elif len(cloud_title) >= 12 and len(local_text) >= 8 and (
                cloud_title[:20] in local_text or local_text[:20] in cloud_title):
            shorter = min(len(local_text), len(cloud_title))
            longer = max(len(local_text), len(cloud_title))
            if shorter >= 8:
                score = 0.5 + 0.35 * (shorter / max(1, longer))
        elif backfill._fuzzy_text_similar(cloud_title, local_text):
            score = 0.65
        if score > best:
            best = score
    return best


def _assign_text_claims(local_records: list[dict], cloud_keys: dict,
                         cloud_text: dict) -> dict[int, tuple[dict, str, str]]:
    """给无身份旧行建立一对一文本匹配，返回 {local_records 下标: (info, method, '')}。"""
    identity_claimed: set[tuple[str, int, str]] = set()
    for record in local_records:
        platform = record["platform"]
        for key in record.get("keys") or ():
            for info in cloud_keys.get(platform, {}).get(key, ()):
                identity_claimed.add(
                    (platform, int(info["row_no"]), str(info["record_id"])))
    pairs: list[tuple] = []
    for order, record in enumerate(local_records):
        platform = record["platform"]
        norm_title = record.get("norm_title") or ""
        parsed_day = record.get("parsed_day")
        if not norm_title or parsed_day is None:
            continue
        for delta in (-1, 0, 1):
            bucket = cloud_text.get(platform, {}).get(
                (parsed_day + timedelta(days=delta)).isoformat(), ())
            for cloud_title, _cloud_body, info in bucket:
                row_key = (platform, int(info["row_no"]), str(info["record_id"]))
                if row_key in identity_claimed:
                    continue
                score = _upload_text_match_score(
                    cloud_title, norm_title, record.get("norm_body") or "",
                    record.get("norm_author") or "")
                if score <= 0:
                    continue
                pairs.append((score, -abs(delta), -order, row_key, order, info))
    pairs.sort(key=lambda item: item[:4], reverse=True)
    claims: dict[int, tuple[dict, str, str]] = {}
    used_rows: set[tuple[str, int, str]] = set()
    for _score, _delta, _neg_order, row_key, order, info in pairs:
        if order in claims or row_key in used_rows:
            continue
        claims[order] = (info, "", "文本相似（无身份旧行）")
        used_rows.add(row_key)
    return claims


def _cover_mismatch_titles(image_titles, publish_date: str,
                           record_title: str) -> tuple[str, ...]:
    """按图片标题中的日期与作品标题，标出与记录日期不符的云端旧图。"""
    day = str(publish_date or "").strip()
    record_norm = bridge._norm_title(record_title)[:backfill._FUZZY_MAX_CHARS]
    if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", day) or not record_norm:
        return ()
    bad = []
    for raw in image_titles or ():
        title = str(raw or "").strip()
        if not title:
            continue
        image_day = _image_title_day(title)
        if not image_day or image_day == day:
            continue
        if _image_title_matches_record(title, record_norm):
            continue
        bad.append(title)
    return tuple(bad)


def _info_cover_mismatch(info: dict, publish_date: str,
                         record_title: str) -> tuple[str, ...]:
    titles_map = info.get("image_titles")
    if not isinstance(titles_map, dict):
        return ()
    field_title = field_maps.target(backfill.DOC_KEY, backfill.TAB_ID, "封面图") or backfill.FIELD_NAME
    titles = titles_map.get(field_title, ())
    if not isinstance(titles, (list, tuple)):
        return ()
    return _cover_mismatch_titles(titles, publish_date, record_title)


def _cloud_row_complete(info: dict, local_image_count: int) -> bool:
    cloud_count = _info_cloud_image_count(info)
    if local_image_count > 0:
        return cloud_count >= local_image_count
    return cloud_count > 0


_FIRST_FRAME = "第一帧"
_MEDIA_ID_TOKEN = re.compile(r"id([0-9a-z]{12,})", re.I)
_MEDIA_HEX_TOKEN = re.compile(r"(?<![0-9a-z])([0-9a-f]{24})(?![0-9a-z])", re.I)
_MEDIA_DAY_PREFIX = re.compile(r"^(\d{8})_")


def _identity_tokens(keys) -> set[str]:
    """从身份键提取可用于文件名匹配的作品 ID（排除内容指纹）。"""
    tokens: set[str] = set()
    for key in keys or ():
        if not isinstance(key, str) or ":tcdoc:" in key:
            continue
        suffix = key.rsplit(":", 1)[-1].strip().casefold()
        if not suffix:
            continue
        tokens.add(suffix)
        if suffix.startswith("dyn_"):
            tokens.add(suffix[4:])
        if key.startswith("bilibili:dynamic:"):
            tokens.add("dyn_" + suffix)
    return tokens


def _media_index(export_root: Path, platform: str, media_cache: dict) -> dict:
    """扫描平台媒体目录中独立存在的本地图片（无本地 JSON 也可识别）。

    仅做只读目录/文件索引；跳过符号链接、隐藏文件与视频第一帧缩略图。
    """
    key = ("media-index", str(export_root), platform)
    cached = media_cache.get(key)
    if cached is not None:
        return cached
    empty = {"exists": False, "groups": {}, "by_token": {}, "by_day": {}}
    folder = export_root / backfill.PLATFORM_FOLDERS[platform].replace("_文件", "_媒体")
    try:
        if not folder.is_dir() or folder.is_symlink():
            media_cache[key] = empty
            return empty
        folder_abs = folder.resolve()
        if not folder_abs.is_relative_to(export_root):
            media_cache[key] = empty
            return empty
    except OSError:
        media_cache[key] = empty
        return empty

    groups: dict[tuple[str, str], dict] = {}
    by_token: dict[str, set[tuple[str, str]]] = defaultdict(set)
    by_day: dict[str, list[tuple[str, str]]] = defaultdict(list)
    try:
        walker = os.walk(folder_abs, topdown=True, followlinks=False)
        for dirpath, dirnames, _filenames in walker:
            dirnames[:] = sorted(
                name for name in dirnames
                if not name.startswith(".")
                and not os.path.islink(os.path.join(dirpath, name)))
            directory = Path(dirpath)
            try:
                if not directory.resolve().is_relative_to(folder_abs):
                    continue
            except OSError:
                continue
            index = _dir_index(directory)
            owners_data = _stem_owners(directory)
            variants: dict[str, dict[str, list]] = defaultdict(
                lambda: {"numbered": [], "plain": [], "cover": []})
            for name_lower, path in index["files"].items():
                if name_lower.startswith(".") or _FIRST_FRAME in name_lower:
                    continue
                stem = os.path.splitext(name_lower)[0]
                match = _NUMBERED_IMAGE.fullmatch(stem) or _FIGURE_IMAGE.fullmatch(stem)
                if match:
                    variants[match.group("base")]["numbered"].append(
                        (int(match.group("num")), name_lower, path))
                    continue
                cover = _COVER_IMAGE.fullmatch(stem)
                if cover:
                    variants[cover.group("base")]["cover"].append((name_lower, path))
                else:
                    variants[stem]["plain"].append((name_lower, path))
            try:
                rel_dir = directory.relative_to(folder_abs).as_posix()
            except ValueError:
                continue
            for base_lower, variant in variants.items():
                numbered = variant["numbered"]
                plain = variant["plain"]
                cover = variant["cover"]
                if numbered:
                    selected = [(name, path) for _num, name, path in sorted(
                        numbered, key=lambda item: (item[0], item[1]))]
                elif plain:
                    selected = sorted(plain, key=lambda item: item[0])
                elif cover:
                    selected = sorted(cover, key=lambda item: item[0])
                else:
                    continue
                files: list[str] = []
                for name, path in selected:
                    try:
                        relative = path.relative_to(export_root).as_posix()
                    except (OSError, ValueError):
                        continue
                    if relative not in files:
                        files.append(relative)
                if not files:
                    continue
                group_key = (rel_dir, base_lower)
                tokens: set[str] = set()
                for _name, path in selected:
                    for match in _MEDIA_ID_TOKEN.finditer(path.name.lower()):
                        tokens.add(match.group(1).casefold())
                    for match in _MEDIA_HEX_TOKEN.finditer(path.name.lower()):
                        tokens.add(match.group(1).casefold())
                for _registered_name, owner in owners_data["registered"].get(base_lower, ()):
                    if isinstance(owner, str) and owner.strip():
                        tokens.add(owner.strip().casefold())
                title_norm = ""
                untitled = False
                day_match = _MEDIA_DAY_PREFIX.match(base_lower)
                day_digits = day_match.group(1) if day_match else ""
                if day_match:
                    rest = base_lower[day_match.end():]
                    title_part = rest.split("_", 1)[1] if "_" in rest else ""
                    folder_name = directory.name.casefold()
                    for prefix in (folder_name, sanitize_filename(directory.name).casefold()):
                        if prefix and title_part.startswith(prefix):
                            title_part = title_part[len(prefix):]
                            break
                    # 旧版文件名为合法文件名会把空格改成下划线；比较前还原为空格，
                    # 避免 yes_or_no / 哇呜_热情... 这类标题因下划线而漏匹配。
                    title_part = title_part.replace("_", " ")
                    title_norm = bridge._norm_title(title_part)[:backfill._FUZZY_MAX_CHARS]
                    untitled = (not title_norm or title_part.casefold().startswith("untitled"))
                author_parts = Path(rel_dir).parts if rel_dir not in ("", ".") else ()
                author_folder = author_parts[0] if author_parts else directory.name
                group = {
                    "files": tuple(files),
                    "rel_dir": rel_dir,
                    "author_folder": author_folder,
                    "base_stem": base_lower,
                    "day": day_digits,
                    "title_norm": title_norm,
                    "untitled": untitled,
                }
                groups[group_key] = group
                for token in tokens:
                    by_token[token].add(group_key)
                if day_digits:
                    by_day[day_digits].append(group_key)
    except OSError:
        pass
    data = {"exists": True, "groups": groups,
            "by_token": {k: set(v) for k, v in by_token.items()},
            "by_day": {k: list(v) for k, v in by_day.items()}}
    media_cache[key] = data
    return data


def _media_title_matches(cloud_norm: str, local_norm: str) -> bool:
    if not cloud_norm or not local_norm:
        return False
    if backfill._title_similar(cloud_norm, local_norm, ""):
        return True
    # 旧媒体文件常截去话题标签，短标题需允许直接前缀匹配。
    return len(local_norm) >= 4 and cloud_norm.startswith(local_norm)


def _media_author_matches(group: dict, cloud_author: str) -> bool:
    if not cloud_author:
        return True
    author = sanitize_filename(cloud_author.strip()).casefold()
    return bool(author) and group["author_folder"].casefold() == author


def _media_candidates_for_platform(root_resolved: Path, platform: str,
                                   cloud_infos: list[dict],
                                   matched_rows: set[tuple[int, str]],
                                   local_used_files: set[str],
                                   local_tokens: set[str],
                                   counts: dict, media_cache: dict,
                                   cancel: Callable[[], bool] | None = None) -> list[LocalUploadCandidate]:
    """为没有本地 JSON、但本地媒体目录已有图片的云端行补充缺图候选。"""
    index = _media_index(root_resolved, platform, media_cache)
    if not index["exists"]:
        return []
    groups = index["groups"]
    eligible: list[tuple[int, dict, set[str]]] = []
    for info in cloud_infos:
        row_key = (int(info["row_no"]), str(info["record_id"]))
        if row_key in matched_rows:
            continue
        row = info["row"]
        tokens = _identity_tokens(backfill._row_identity_keys(platform, row))
        if tokens & local_tokens:
            continue
        eligible.append((row_key, info, tokens))
    if not eligible:
        return []

    assigned: dict[int, tuple[tuple[str, ...], str]] = {}
    used = set(local_used_files)
    token_rows: dict[str, list[int]] = defaultdict(list)
    for index_no, (_row_key, _info, tokens) in enumerate(eligible):
        for token in tokens:
            token_rows[token].append(index_no)
    for index_no, (_row_key, _info, tokens) in enumerate(eligible):
        group_keys: list[tuple[str, str]] = []
        for token in sorted(tokens):
            if len(token_rows.get(token, ())) > 1:
                continue
            for group_key in sorted(index["by_token"].get(token, ())):
                if group_key not in group_keys:
                    group_keys.append(group_key)
        files: list[str] = []
        for group_key in group_keys:
            for relative in groups[group_key]["files"]:
                if relative not in used and relative not in files:
                    files.append(relative)
        if files:
            for relative in files:
                used.add(relative)
            assigned[index_no] = (tuple(files), "本地媒体文件（作品ID匹配）")

    day_author_counts: dict[tuple[str, str], int] = defaultdict(int)
    for info in cloud_infos:
        row = info["row"]
        day = backfill._parse_date(row.get("发布时间"))
        author = backfill._cell_text(row.get("发布账号") or row.get("作者")).strip()
        if day is not None:
            day_author_counts[(day.isoformat(), sanitize_filename(author).casefold())] += 1
    for index_no, (_row_key, info, _tokens) in enumerate(eligible):
        if index_no in assigned:
            continue
        row = info["row"]
        day = backfill._parse_date(row.get("发布时间"))
        if day is None:
            continue
        cloud_title = backfill._cell_text(row.get("作品标题")).strip()
        cloud_norm = bridge._norm_title(cloud_title)[:backfill._FUZZY_MAX_CHARS]
        cloud_author = backfill._cell_text(row.get("发布账号") or row.get("作者")).strip()
        day_key = day.strftime("%Y%m%d")
        matched_groups: list[tuple[str, str]] = []
        exact_groups: list[tuple[str, str]] = []
        untitled_groups: list[tuple[str, str]] = []
        for group_key in index["by_day"].get(day_key, ()):
            group = groups[group_key]
            if not _media_author_matches(group, cloud_author):
                continue
            if all(relative in used for relative in group["files"]):
                continue
            if group["untitled"]:
                untitled_groups.append(group_key)
                continue
            if cloud_norm and _media_title_matches(cloud_norm, group["title_norm"]):
                matched_groups.append(group_key)
                if group["title_norm"] == cloud_norm:
                    exact_groups.append(group_key)
        selected_key = None
        method = ""
        if len(exact_groups) == 1 and len(matched_groups) == 1:
            selected_key = exact_groups[0]
            method = "本地媒体文件（日期标题匹配）"
        elif len(matched_groups) == 1:
            selected_key = matched_groups[0]
            method = "本地媒体文件（日期标题匹配）"
        elif not matched_groups and len(untitled_groups) == 1:
            author_key = sanitize_filename(cloud_author).casefold()
            if day_author_counts.get((day.isoformat(), author_key), 0) == 1:
                selected_key = untitled_groups[0]
                method = "本地媒体文件（同日唯一图片组）"
        if selected_key is None:
            continue
        files = tuple(relative for relative in groups[selected_key]["files"] if relative not in used)
        if not files:
            continue
        for relative in files:
            used.add(relative)
        assigned[index_no] = (files, method)

    produced: list[LocalUploadCandidate] = []
    for index_no, (row_key, info, tokens) in enumerate(eligible):
        if index_no not in assigned:
            continue
        if cancel and cancel():
            raise InterruptedError("上云比对已取消")
        files, method = assigned[index_no]
        row = info["row"]
        cloud_count = _info_cloud_image_count(info)
        counts[platform]["local"] += 1
        counts[platform]["matched"] += 1
        parsed_day = backfill._parse_date(row.get("发布时间"))
        publish_date = parsed_day.isoformat() if parsed_day else ""
        title = (backfill._cell_text(row.get("作品标题")).strip()
                 or backfill._cell_text(row.get("作品内容")).strip()[:50] or "（未命名条目）")
        mismatch = _info_cover_mismatch(info, publish_date, title)
        if cloud_count >= len(files):
            if not mismatch:
                counts[platform]["completed"] += 1
                continue
            status = STATUS_COVER_MISMATCH
            counts[platform]["mismatch"] += 1
        else:
            counts[platform]["missing_cover"] += 1
            counts[platform]["missing_files"] += 1
            status = STATUS_MISSING_IMAGES
        author = backfill._cell_text(row.get("发布账号") or row.get("作者")).strip()
        page_url = backfill._cell_text(row.get("作品链接")).strip()
        raw_type = backfill._cell_text(row.get("动态类型")).strip()
        kind = _KIND_FROM_LOCAL.get(raw_type, "video")
        keys = tuple(sorted(backfill._row_identity_keys(platform, row)))
        video_id = (backfill._cell_text(row.get("作品ID")).strip()
                    or (sorted(tokens)[0] if tokens else ""))
        local_item = {
            "平台": backfill.PLATFORM_LABELS.get(platform, platform),
            "标题": title,
            "正文": backfill._cell_text(row.get("作品内容")).strip(),
            "作者": author,
            "发布时间": publish_date,
            "链接": page_url,
            "原始URL": page_url,
            "封面URL": "",
            "类型": raw_type,
            "视频ID": video_id,
        }
        produced.append(LocalUploadCandidate(
            platform=platform,
            local_index=counts[platform]["local"],
            title=title,
            publish_date=publish_date,
            video_id=video_id,
            kind=kind,
            page_url=page_url,
            identity_keys=keys,
            status=status,
            local_type=raw_type,
            local_relative_path=files[0],
            local_cover_url="",
            local_image_files=files,
            local_image_url_count=0,
            local_item=local_item,
            cloud_row_no=int(info["row_no"]),
            cloud_record_id=str(info["record_id"]),
            cloud_row=dict(row),
            cloud_match_key=(sorted(tokens)[0] if tokens else ""),
            cloud_match_method=method,
            cloud_match_count=1,
            cloud_image_count=cloud_count,
            cloud_mismatch_count=len(mismatch),
            cloud_mismatch_titles=tuple(mismatch[:3]),
        ))
    return produced


def _with_frozen_field_maps(func):
    """整次比对固定使用同一份字段映射，避免每个候选逐字段反复探测 config 路径。"""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with field_maps.snapshot(text_backfill.DOC_KEY, text_backfill.TAB_ID):
            return func(*args, **kwargs)
    return wrapper


@_with_frozen_field_maps
def load_plan(*, export_root=None, client=None,
              cancel: Callable[[], bool] | None = None) -> LocalUploadPlan:
    """只读比对本地已获取数据与腾讯文档云端实时记录，生成上云待处理候选。"""
    root = backfill._safe_export_root(export_root)
    root_resolved = root.resolve()
    counts = {p: {"local": 0, "matched": 0, "completed": 0, "upload": 0,
                  "missing_cover": 0, "missing_no_image": 0,
                  "upload_files": 0, "missing_files": 0, "mismatch": 0,
                  "text": 0}
              for p in backfill.PLATFORMS}
    candidates: list[LocalUploadCandidate] = []
    text_candidates: list[LocalUploadCandidate] = []
    media_cache: dict[str, dict] = {}
    local_records: list[dict] = []

    # 云端实时读取与本地扫描互不依赖，并行执行；云端读取通常 5-10 秒，可被扫描时间覆盖。
    cloud_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tcdoc-cloud")
    cloud_future = cloud_pool.submit(backfill.read_live_cloud_rows,
                                     client=client, cancel=cancel,
                                     include_image_counts=True,
                                     include_image_titles=True)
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
                    norm_author = bridge._norm_title(
                        backfill._cell_text(item.get("作者")))[:backfill._FUZZY_MAX_CHARS]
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
                        "norm_author": norm_author,
                        "relative_path": relative_path,
                        "item": item,
                    })
        cloud_read_time, rows = cloud_future.result()
    finally:
        cloud_pool.shutdown(wait=True)

    cloud_keys: dict[str, dict[str, list[dict]]] = {p: {} for p in backfill.PLATFORMS}
    cloud_text: dict[str, dict[str, list[tuple[str, str, dict]]]] = {
        p: {} for p in backfill.PLATFORMS}
    cloud_infos: dict[str, list[dict]] = {p: [] for p in backfill.PLATFORMS}
    for entry in rows:
        image_titles = {}
        if len(entry) == 5:
            row_no, record_id, row, image_counts, image_titles = entry
        elif len(entry) == 4:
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
                "image_counts": image_counts if isinstance(image_counts, dict) else {},
                "image_titles": image_titles if isinstance(image_titles, dict) else {}}
        cloud_infos[platform].append(info)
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

    # 上传动态与已有行回填共用校对层 post_fields：按同一份云端索引与上传口径
    # 预计算本地归一字段，后续筛选、差异展示、写入都只使用这一份结果。
    remote_index = bridge._remote_index(
        [{"values": entry[2]} for entry in rows if len(entry) >= 3],
        text_backfill.DOC_KEY, text_backfill.TAB_ID)
    for record in local_records:
        record["upload_values"] = ()

    matched_cloud_rows: set[tuple[int, str]] = set()
    local_used_files: set[str] = set()
    local_tokens_by_platform: dict[str, set[str]] = {p: set() for p in backfill.PLATFORMS}
    text_claims = _assign_text_claims(local_records, cloud_keys, cloud_text)
    for record_order, record in enumerate(local_records):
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
        local_used_files.update(image_files)
        local_tokens_by_platform[platform].update(_identity_tokens(keys))

        matched: list[tuple[dict, str, str]] = []
        seen_rows: set[tuple[int, str]] = set()
        for key in keys:
            for info in cloud_keys[platform].get(key, ()):
                row_key = (int(info["row_no"]), str(info["record_id"]))
                if row_key in seen_rows:
                    continue
                seen_rows.add(row_key)
                matched.append((info, key, _match_method(key)))
        if not matched and text_claims:
            claim = text_claims.get(record_order)
            if claim is not None:
                info, match_key_item, match_method_item = claim
                row_key = (int(info["row_no"]), str(info["record_id"]))
                if row_key not in seen_rows:
                    seen_rows.add(row_key)
                    matched.append((info, match_key_item, match_method_item))

        if matched:
            matched_cloud_rows.update(
                (int(info["row_no"]), str(info["record_id"]))
                for info, _k, _m in matched)
            counts[platform]["matched"] += 1
            upload_values = post_fields.stored_upload_values(
                post_fields.upload_values_for_local(
                    record["item"], platform, record["kind"],
                    index=remote_index, cover_url=cover_url,
                    has_images=bool(image_files)))
            record["upload_values"] = upload_values
            publish_date = record["publish_date"]
            complete_mismatch = []
            completed = False
            for info, match_key_item, match_method_item in matched:
                if not _cloud_row_complete(info, len(image_files)):
                    continue
                mismatch = _info_cover_mismatch(info, publish_date, title)
                if mismatch:
                    complete_mismatch.append(
                        (info, match_key_item, match_method_item, mismatch))
                else:
                    completed = True
                    break
            image_candidate_added = False
            if completed:
                counts[platform]["completed"] += 1
            elif complete_mismatch:
                info, match_key, match_method, mismatch = complete_mismatch[0]
                status = STATUS_COVER_MISMATCH
                counts[platform]["mismatch"] += 1
                candidates.append(LocalUploadCandidate(
                    platform=platform,
                    local_index=local_index,
                    title=title,
                    publish_date=publish_date,
                    video_id=record["video_id"],
                    kind=record["kind"],
                    page_url=record["page_url"],
                    identity_keys=keys,
                    status=status,
                    local_type=record["raw_type"],
                    local_relative_path=relative_path,
                    local_cover_url=cover_url,
                    local_image_files=image_files,
                    local_image_url_count=image_url_count,
                    local_item=dict(item),
                    upload_values=record["upload_values"],
                    cloud_row_no=int(info["row_no"]),
                    cloud_record_id=str(info["record_id"]),
                    cloud_row=dict(info["row"]),
                    cloud_match_key=match_key,
                    cloud_match_method=match_method,
                    cloud_match_count=len(matched),
                    cloud_image_count=_info_cloud_image_count(info),
                    cloud_mismatch_count=len(mismatch),
                    cloud_mismatch_titles=tuple(mismatch[:3]),
                ))
                image_candidate_added = True
            else:
                info, match_key, match_method = matched[0]
                mismatch = _info_cover_mismatch(info, publish_date, title)
                if not (image_files or cover_url or image_url_count):
                    counts[platform]["missing_no_image"] += 1
                else:
                    counts[platform]["missing_cover"] += 1
                    if image_files:
                        counts[platform]["missing_files"] += 1
                    status = STATUS_MISSING_IMAGES
                    candidates.append(LocalUploadCandidate(
                        platform=platform,
                        local_index=local_index,
                        title=title,
                        publish_date=publish_date,
                        video_id=record["video_id"],
                        kind=record["kind"],
                        page_url=record["page_url"],
                        identity_keys=keys,
                        status=status,
                        local_type=record["raw_type"],
                        local_relative_path=relative_path,
                        local_cover_url=cover_url,
                        local_image_files=image_files,
                        local_image_url_count=image_url_count,
                        local_item=dict(item),
                        upload_values=record["upload_values"],
                        cloud_row_no=int(info["row_no"]),
                        cloud_record_id=str(info["record_id"]),
                        cloud_row=dict(info["row"]),
                        cloud_match_key=match_key,
                        cloud_match_method=match_method,
                        cloud_match_count=len(matched),
                        cloud_image_count=_info_cloud_image_count(info),
                        cloud_mismatch_count=len(mismatch),
                        cloud_mismatch_titles=tuple(mismatch[:3]),
                    ))
                    image_candidate_added = True
            if not image_candidate_added and len(matched) == 1:
                info, match_key, match_method = matched[0]
                mismatch = _info_cover_mismatch(info, publish_date, title)
                text_candidate = LocalUploadCandidate(
                    platform=platform,
                    local_index=local_index,
                    title=title,
                    publish_date=publish_date,
                    video_id=record["video_id"],
                    kind=record["kind"],
                    page_url=record["page_url"],
                    identity_keys=keys,
                    status=STATUS_TEXT_BACKFILL,
                    local_type=record["raw_type"],
                    local_relative_path=relative_path,
                    local_cover_url=cover_url,
                    local_image_files=image_files,
                    local_image_url_count=image_url_count,
                    local_item=dict(item),
                    upload_values=record["upload_values"],
                    cloud_row_no=int(info["row_no"]),
                    cloud_record_id=str(info["record_id"]),
                    cloud_row=dict(info["row"]),
                    cloud_match_key=match_key,
                    cloud_match_method=match_method,
                    cloud_match_count=len(matched),
                    cloud_image_count=_info_cloud_image_count(info),
                    cloud_mismatch_count=len(mismatch),
                    cloud_mismatch_titles=tuple(mismatch[:3]),
                )
                if text_backfill.has_any_backfill_diff(text_candidate):
                    text_candidates.append(text_candidate)
                    counts[platform]["text"] += 1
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
                upload_values=record["upload_values"],
            ))

    # 本地 JSON 缺失但媒体目录仍有封面图片时，按作品 ID / 日期标题 / 同日唯一图片组
    # 与未被本地条目命中的云端行配对，避免旧媒体封面整批漏识别。
    for platform in backfill.PLATFORMS:
        if cancel and cancel():
            raise InterruptedError("上云比对已取消")
        candidates.extend(_media_candidates_for_platform(
            root_resolved, platform, cloud_infos[platform], matched_cloud_rows,
            local_used_files, local_tokens_by_platform[platform], counts,
            media_cache, cancel))

    platform_order = {p: index for index, p in enumerate(backfill.PLATFORMS)}
    status_order = {STATUS_MISSING_IMAGES: 0, STATUS_COVER_MISMATCH: 1, STATUS_UPLOAD: 2,
                    STATUS_TEXT_BACKFILL: 3}
    candidates.sort(key=lambda c: (
        platform_order.get(c.platform, 99),
        status_order.get(c.status, 9),
        -int(c.publish_date.replace("-", "")) if c.publish_date else 0,
        c.local_index,
    ))
    text_candidates.sort(key=lambda c: (
        platform_order.get(c.platform, 99),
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
        cover_mismatch=counts[p]["mismatch"],
        text_backfill=counts[p]["text"],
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
        total_cover_mismatch=sum(c.cover_mismatch for c in summaries),
        text_candidates=tuple(text_candidates),
        total_text_backfill=sum(c.text_backfill for c in summaries),
    )


def format_summary(plan: LocalUploadPlan) -> str:
    parts = [
        f"本地 {plan.total_local:,} 条",
        f"已匹配云端 {plan.total_matched:,} 条",
        f"云端缺图 {plan.total_missing_cover:,} 条",
    ]
    if getattr(plan, "total_cover_mismatch", 0):
        parts.append(f"封面异常 {plan.total_cover_mismatch:,} 条")
    parts.append(f"待上云 {plan.total_uploadable:,} 条")
    if getattr(plan, "total_text_backfill", 0):
        parts.append(f"字段待回填 {plan.total_text_backfill:,} 条")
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
        if image_filter == "cover_mismatch" and candidate.status != STATUS_COVER_MISMATCH:
            continue
        if image_filter == "upload_pending" and candidate.status != STATUS_UPLOAD:
            continue
        if image_filter == "image_kind" and candidate.kind not in ("image", "dynamic"):
            continue
        result.append(candidate)
    return result

"""资产库查询用例（L3）：统计、数据库浏览、条目分页与本地资源扫描缓存。

WebUI 与桌面页面只调用本模块，不直接访问 asset_index / increment_db /
导出目录。只读；返回相对信息，不向界面暴露绝对路径。
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import OrderedDict
from io import BytesIO
from pathlib import Path

from toolbox import asset_groups, asset_index, increment_db
from toolbox.asset_related import comment_source_stem
from toolbox.config_manager import (
    EXPORT_CATEGORIES, LEGACY_EXPORT_CATEGORIES, _check_directory_chain,
    export_category_names, export_named_category_path, get_export_dir_readonly,
)

_KNOWN_PLATFORMS = ("douyin", "bilibili", "weibo", "kuaishou",
                    "xiaohongshu", "tieba", "zhihu")
_SORT_COLUMNS = {
    "fetched_at", "kind", "title", "author", "publish_time",
    "play_count", "like_count", "comment_count", "video_url",
}
_DB_COLUMNS = [
    "dedup_key", "fetched_at", "kind", "video_id", "title", "author",
    "publish_time", "play_count", "like_count", "comment_count",
    "share_count", "favorite_count", "danmaku_count", "coin_count",
    "duration", "video_url",
]
_PLATFORM_ORDER = ["douyin", "bilibili", "weibo", "kuaishou",
                   "xiaohongshu", "acfun", "tieba", "zhihu"]
_LOCAL_SCAN_LIMIT = 50000
_DETAIL_MAX_CHARS = 200 * 1024
_DETAIL_FIELDS = (
    ("title", "标题"), ("author", "作者"), ("platform", "平台"),
    ("publish_time", "发布时间"), ("video_id", "视频 ID"),
    ("duration", "时长"), ("play_count", "播放"), ("like_count", "点赞"),
    ("comment_count", "评论"), ("coin_count", "投币"),
    ("danmaku_count", "弹幕"), ("video_url", "链接"),
)
_LOCAL_CACHE_TTL = 300
_ENTRY_CACHE_TTL = 60
_LOCAL_GROUP_LIMIT = 200
_PREVIEW_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
_PREVIEW_VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov", ".webm"}
_PREVIEW_MAX_BYTES = 20 * 1024 * 1024
_THUMB_CACHE_MAX_ITEMS = 240
_THUMB_CACHE_MAX_BYTES = 8 * 1024 * 1024
_THUMB_CACHE_TTL = 300
_THUMB_MAX_OUTPUT_BYTES = 256 * 1024
_PREVIEW_SLOTS = threading.BoundedSemaphore(2)


_ENTRY_READ_MAX_BYTES = 8 * 1024 * 1024
_ENTRY_READ_CHUNK = 64 * 1024
_ENTRY_READ_MAX_NODES = 100000
_ENTRY_READ_MAX_DEPTH = 32
_ENTRY_READ_MAX_TEXT_BYTES = 2 * 1024 * 1024
_ENTRY_READ_MAX_SECONDS = 120.0


class _EntryReadLimit(ValueError):
    pass


class _EntryReadBudget:
    """Cooperative per-document limits; not an OS memory or hard time quota."""

    def __init__(self):
        self.started = self.last = self._now()

    def _now(self):
        value = time.monotonic()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise _EntryReadLimit()
        return value

    def check(self):
        now = self._now()
        if now < self.last or now - self.started >= _ENTRY_READ_MAX_SECONDS:
            raise _EntryReadLimit()
        self.last = now


def _entry_json_preflight(text, budget):
    """Bound lexical structure before parsing, including overwritten keys."""
    stack = []
    quoted = escaped = scalar = False
    nodes = 0
    for index, char in enumerate(text):
        if index % 4096 == 0:
            budget.check()
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char in ' \t\r\n,:':
            scalar = False
            continue
        if char in '}]':
            if not stack or stack.pop() != ('{' if char == '}' else '['):
                raise ValueError()
            scalar = False
            continue
        if char in '{["' or not scalar:
            nodes += 1
            if nodes > _ENTRY_READ_MAX_NODES or len(stack) > _ENTRY_READ_MAX_DEPTH:
                raise _EntryReadLimit()
        if char in '{[':
            stack.append(char)
            scalar = False
        elif char == '"':
            quoted = True
            scalar = False
        else:
            scalar = True
    budget.check()
    if quoted or stack:
        raise ValueError()


def _entry_read_model(value, budget):
    nodes = 0

    def visit(item, depth=0):
        nonlocal nodes
        budget.check()
        nodes += 1
        if nodes > _ENTRY_READ_MAX_NODES or depth > _ENTRY_READ_MAX_DEPTH:
            raise _EntryReadLimit()
        kind = type(item)
        if kind is str:
            if len(item) > _ENTRY_READ_MAX_TEXT_BYTES or len(item.encode('utf-8')) > _ENTRY_READ_MAX_TEXT_BYTES:
                raise _EntryReadLimit()
        elif item is None or kind is bool:
            return
        elif kind is int:
            if item.bit_length() > 4096:
                raise _EntryReadLimit()
        elif kind is float:
            if not math.isfinite(item):
                raise _EntryReadLimit()
        elif kind is list:
            for child in item:
                visit(child, depth + 1)
        elif kind is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise _EntryReadLimit()
                visit(key, depth + 1)
                visit(child, depth + 1)
        else:
            raise _EntryReadLimit()

    visit(value)


def _entry_nonfinite(value):
    raise _EntryReadLimit()


def _parse_entry_text(text, budget):
    _entry_json_preflight(text, budget)

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            _entry_read_model(key, budget)
            _entry_read_model(value, budget)
            result[key] = value
        return result

    payload = json.loads(text, parse_constant=_entry_nonfinite,
                         object_pairs_hook=object_pairs)
    budget.check()
    _entry_read_model(payload, budget)
    budget.check()
    return payload


def _read_entry_text(path, *, errors='strict'):
    budget = _EntryReadBudget()
    stream = open(path, 'rb')
    try:
        budget.check()
        raw = bytearray()
        while True:
            budget.check()
            size = min(_ENTRY_READ_CHUNK, _ENTRY_READ_MAX_BYTES + 1 - len(raw))
            block = stream.read(size)
            budget.check()
            if type(block) is not bytes or len(block) > size:
                raise _EntryReadLimit()
            if not block:
                break
            raw.extend(block)
            if len(raw) > _ENTRY_READ_MAX_BYTES:
                raise _EntryReadLimit()
    finally:
        stream.close()
    budget.check()
    text = raw.decode('utf-8', errors=errors)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    budget.check()
    return text, budget


def _read_entry_payload(path):
    return _parse_entry_text(*_read_entry_text(path))


def _cached_entry_payload(raw):
    budget = _EntryReadBudget()
    if type(raw) is str:
        if len(raw) > _ENTRY_READ_MAX_BYTES or len(raw.encode('utf-8')) > _ENTRY_READ_MAX_BYTES:
            raise _EntryReadLimit()
        text = raw
    elif type(raw) in (bytes, bytearray):
        if len(raw) > _ENTRY_READ_MAX_BYTES:
            raise _EntryReadLimit()
        text = raw.decode(json.detect_encoding(raw), 'surrogatepass')
    else:
        raise ValueError()
    budget.check()
    return _parse_entry_text(text, budget)


class CollectedRecordReader:
    """桌面列表一次解析一批，下载按需重读。解析结果只在调用方任务中保留。"""

    def __init__(self):
        from toolbox.config_manager import get_export_subdir_path
        self.root = get_export_subdir_path("video_data")

    def _target(self, path):
        from toolbox.media_file_guard import valid_name
        from toolbox.asset_archive import archive_platform

        target = Path(path)
        parts = target.relative_to(self.root).parts
        if (target.suffix.lower() != ".json" or len(parts) not in (1, 2)
                or not all(valid_name(part) for part in parts)
                or (len(parts) == 2 and not archive_platform(parts[0]))):
            raise ValueError("不支持的采集记录路径")
        return target

    @staticmethod
    def _read_record(directory, name, expected=None):
        try:
            with directory.file(name) as stream:
                info = os.fstat(stream.fileno())
                size = info.st_size
                if expected is not None and (info.st_mtime, size) != expected:
                    raise ValueError("采集记录发生变化")
                if not 0 < size <= _ENTRY_READ_MAX_BYTES:
                    raise _EntryReadLimit("采集记录大小超限")
                raw = stream.read(size + 1)
                if len(raw) != size:
                    raise ValueError("采集记录发生变化")
        except _EntryReadLimit:
            raise
        except (OSError, ValueError):
            # 枚举后消失、被替换或写入占用时不发布不完整的清单，下一轮再核对。
            if expected is not None:
                raise OSError("asset_scan_directory_modified") from None
            raise
        data = _cached_entry_payload(raw)
        if isinstance(data, list):
            data = data[0] if data else None
        if not isinstance(data, dict):
            raise ValueError("采集记录格式不正确")
        return data

    def read(self, path) -> dict:
        from toolbox.native_media_directory import locked_directory
        target = self._target(path)
        with locked_directory(target.parent) as directory:
            return self._read_record(directory, target.name)

    def index_records(self, signatures):
        """保留索引查询的原有四元组，只返回能解析的采集记录。"""
        from toolbox.asset_images import pic_urls_from_data
        for path, data, raw in self.archive_records(signatures):
            if data is not None:
                pics, lives = pic_urls_from_data(raw)
                yield path, data, len(pics), len(lives)

    def archive_records(self, signatures):
        """按目录复用句柄，逐条产出主记录与伴随原文。解析失败的文件保留为 None。"""
        from toolbox.native_media_directory import locked_directory
        groups = {}
        for path in signatures:
            target = self._target(path)
            groups.setdefault(target.parent, []).append((path, target.name))
        for parent, records in groups.items():
            for start in range(0, len(records), 128):
                with locked_directory(parent) as directory:
                    for path, name in records[start:start + 128]:
                        mt, size, raw_mt, raw_size = signatures[path]
                        try:
                            data = self._read_record(directory, name, (mt, size))
                        except (ValueError, RecursionError):
                            yield path, None, None
                            continue
                        except OSError:
                            raise ValueError("asset_scan_directory_modified") from None
                        raw = None
                        if raw_mt is not None:
                            try:
                                raw = self._read_record(directory, name[:-5] + "_raw.json",
                                                        (raw_mt, raw_size))
                            except (ValueError, RecursionError):
                                pass
                            except OSError:
                                raise ValueError("asset_scan_directory_modified") from None
                        yield path, data, raw


class AssetQueryService:
    """资产查询用例。实例持有条目与本地扫描的短时缓存，可跨请求复用。"""

    def __init__(self):
        self._entries_cache: tuple[str, int, list, bool] | None = None
        self._entries_truncated = False
        self._entries_loaded_at = 0.0
        self._entries_revision = 0
        self._entries_view_updated = None
        self._entry_media: dict[str, list[dict]] = {}
        self._entries_lock = threading.RLock()
        self._local_cache: dict[str, dict] = {}
        self._local_lock = threading.Lock()

    def summary(self) -> dict:
        try:
            json_rows, media_rows, db_bytes = asset_index.stats()
        except Exception:
            json_rows, media_rows, db_bytes = 0, 0, 0
        root = get_export_dir_readonly()
        categories = export_category_names(root)
        return {
            "index": {"json_rows": int(json_rows), "media_rows": int(media_rows),
                      "db_bytes": int(db_bytes)},
            "categories": categories,
            "export_root_name": root.name,
        }

    def db_tables(self) -> dict:
        raw = [{"name": name, "rows": int(count)}
               for name, count in increment_db.list_tables()]
        rank = {name: index for index, name in enumerate(_PLATFORM_ORDER)}
        raw.sort(key=lambda item: (rank.get(item["name"], len(rank)),
                                   item["name"]))
        return {"tables": raw}

    def db_rows(self, platform: str, page: int, page_size: int,
                keyword: str = "", author: str = "", order_by: str = "",
                ascending: bool = False) -> dict:
        tables = [name for name, _count in increment_db.list_tables()]
        if platform not in tables:
            raise ValueError("平台表不存在")
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        order = order_by if order_by in _SORT_COLUMNS else ""
        rows, total = increment_db.query_rows(
            platform, keyword=keyword, author=author,
            limit=page_size, offset=(page - 1) * page_size,
            order_by=order, ascending=bool(ascending))
        pages = max(1, (int(total) + page_size - 1) // page_size)
        if page > pages:
            page = pages
            if total:
                rows, total = increment_db.query_rows(
                    platform, keyword=keyword, author=author,
                    limit=page_size, offset=(page - 1) * page_size,
                    order_by=order, ascending=bool(ascending))
        columns = [name for name, _kind in increment_db.COLUMNS
                   if name in _DB_COLUMNS]
        indexes = [i for i, (name, _kind) in enumerate(increment_db.COLUMNS)
                   if name in _DB_COLUMNS]
        data = []
        for row in rows:
            item = {}
            for column, index in zip(columns, indexes):
                value = row[index]
                if column == "description" and isinstance(value, str):
                    value = value[:2000]
                item[column] = value
            data.append(item)
        return {"platform": platform, "columns": columns, "rows": data,
                "total": int(total), "page": page, "page_size": page_size,
                "pages": pages}

    def entries(self, page: int, page_size: int, keyword: str = "",
                platform: str = "") -> dict:
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        items = self.entry_rows(keyword, platform)
        total = len(items)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        start = (page - 1) * page_size
        return {"items": items[start:start + page_size], "total": total,
                "page": page, "page_size": page_size, "pages": pages,
                "truncated": bool(self._entries_truncated)}

    def entry_rows(self, keyword: str = "", platform: str = "") -> list[dict]:
        """返回完整内存清单；内部状态筛选不经过公开接口的分页上限。"""
        items = self._entry_rows()
        kw = (keyword or "").strip().lower()
        if kw:
            items = [item for item in items
                     if kw in (item.get("title") or "").lower()
                     or kw in (item.get("author") or "").lower()]
        if platform:
            items = [item for item in items if item.get("platform") == platform]
        return [dict(item) for item in items]

    def entry_for(self, platform: str, video_id: str) -> dict | None:
        """按平台 + 作品 ID 定位资产数据条目（供评论归档到条目目录）。"""
        target = str(platform or "").lower()
        aliases = {"bili": "bilibili", "bilibili": "bilibili"}
        target = aliases.get(target, target)
        key = str(video_id or "").strip().lower()
        if not target or not key:
            return None
        exact = None
        loose = None
        for row in self.entry_rows():
            row_platform = _platform_of(str(row.get("platform") or ""))
            if aliases.get(row_platform, row_platform) != target:
                continue
            row_id = str(row.get("video_id") or "").strip().lower()
            row_url = " ".join((str(row.get("raw_url") or ""),
                                str(row.get("url") or ""))).lower()
            if row_id and row_id == key:
                exact = row
                break
            if loose is None and key in row_url:
                loose = row
        row = exact or loose
        if not row:
            return None
        root = (get_export_dir_readonly() / EXPORT_CATEGORIES["video_data"]).resolve()
        rel = str(row.get("path") or "").replace("\\", "/").strip("/")
        if not rel or ".." in rel.split("/"):
            return None
        target_path = (root / rel)
        try:
            target_path = target_path.resolve()
            target_path.relative_to(root)
        except (OSError, ValueError):
            return None
        if target_path.suffix.lower() != ".json":
            return None
        return {"dir": str(target_path.parent), "stem": target_path.stem,
                "file_path": str(target_path)}

    def refresh_entry_paths(self, paths: list[str]) -> dict:
        """只重读指定 JSON，并修补现有清单；不触发目录枚举或全量加载。"""
        root = (get_export_dir_readonly() / EXPORT_CATEGORIES["video_data"]).resolve()
        targets = list(dict.fromkeys(_entry_target(root, rel) for rel in paths))
        items, removed = [], []
        for target in targets:
            rel = target.relative_to(root).as_posix()
            if not target.is_file():
                removed.append(rel)
                continue
            try:
                payload = _read_entry_payload(target)
            except (OSError, ValueError) as exc:
                raise ValueError("条目文件读取失败，请检查文件后重试") from exc
            if isinstance(payload, list):
                payload = payload[0] if payload else None
            if not isinstance(payload, dict):
                raise ValueError("条目文件格式不正确")
            items.append(_entry_payload(root, target, payload))
        with self._entries_lock:
            cached = self._entries_cache
            if cached and cached[0] == str(root):
                replacements = {item["path"]: item for item in items}
                gone = set(removed)
                rows = [replacements.pop(row["path"], row) for row in cached[2]
                        if row["path"] not in gone]
                rows.extend(replacements.values())
                rows.sort(key=lambda row: row.get("publish_time") or "", reverse=True)
                self._entries_cache = (cached[0], _entry_stamp(root), rows, cached[3])
            for rel in removed:
                self._entry_media.pop(rel, None)
            self._entries_revision += 1
        return {"items": items, "removed": removed}

    @staticmethod
    def media_paths(root, extensions) -> list[str]:
        from toolbox.asset_scan import iter_media_paths
        return iter_media_paths(root, extensions)

    def collected_media_paths(self, export_root, extensions):
        from toolbox.asset_scan import collected_media_paths
        return collected_media_paths(self.media_roots(export_root), extensions)

    def collected_media_groups(self, export_root, extensions, image_extensions, *, on_progress=None) -> dict:
        """各分类按自身根目录识别相对路径，共用一份媒体索引快照。"""
        from toolbox.asset_archive import group_media
        from toolbox.asset_scan import iter_collected_media
        groups = {}
        for root, paths in iter_collected_media(self.media_roots(export_root), extensions,
                                                on_progress=on_progress):
            group_media(root, paths, image_extensions, groups)
        return groups

    @staticmethod
    def collected_json_files(root, *, on_progress=None) -> dict:
        from toolbox.asset_scan import list_collected_json_files
        return list_collected_json_files(root, on_progress=on_progress)

    def folder_names(self, export_root=None) -> list[str]:
        """Desktop folder choices: registered leaves plus safe unregistered roots.

        Type containers are not products. Keep custom top-level directories visible
        without turning arbitrary text into a directory access capability.
        """
        from toolbox.asset_scan import (
            _MAX_DIRECTORY_ENTRIES, _scan_component, _scan_directory,
        )
        root = _check_directory_chain(
            get_export_dir_readonly() if export_root is None else export_root)
        containers = {name.split("/", 1)[0] for name in EXPORT_CATEGORIES.values()
                      if "/" in name}
        registered = {*LEGACY_EXPORT_CATEGORIES.values(), *EXPORT_CATEGORIES.values()}
        names = set()
        try:
            with _scan_directory(root):
                names.update(export_category_names(root))
                with os.scandir(root) as entries:
                    for count, entry in enumerate(entries, 1):
                        if count > _MAX_DIRECTORY_ENTRIES:
                            raise ValueError("asset_folder_scan_limit")
                        name = _scan_component(entry.name)
                        if name in containers or name in registered:
                            continue
                        try:
                            path = _check_directory_chain(root / name)
                            if path.is_dir():
                                names.add(name)
                        except (OSError, ValueError):
                            continue
        except FileNotFoundError:
            return []
        except OSError:
            raise ValueError("asset_folder_scan_unavailable") from None
        return sorted(names, key=str.lower)

    def folder_root(self, name: str, export_root=None) -> Path:
        """Resolve one listed folder; no creation, fallback or path traversal."""
        if type(name) is not str:
            raise ValueError("分类目录不存在或无法安全读取")
        root = _check_directory_chain(
            get_export_dir_readonly() if export_root is None else export_root)
        if name not in self.folder_names(root):
            raise ValueError("分类目录不存在或无法安全读取")
        return _check_directory_chain(root / name)

    def media_roots(self, export_root=None) -> list[Path]:
        """Only archived entries and Bili resources, in both existing layouts."""
        root = _check_directory_chain(
            get_export_dir_readonly() if export_root is None else export_root)
        wanted = {mapping[key] for mapping in (LEGACY_EXPORT_CATEGORIES, EXPORT_CATEGORIES)
                  for key in ("video_data", "bili_resource")}
        return [export_named_category_path(name, root)
                for name in export_category_names(root) if name in wanted]

    def category_root(self, category: str) -> Path:
        root = export_named_category_path(category, get_export_dir_readonly())
        if not root.is_dir():
            raise ValueError("分类目录不存在")
        return root

    def scan_local(self, category: str, on_progress=None) -> dict:
        """同步扫描分类目录并写入缓存；on_progress(count) 可抛异常中止。"""
        root = self.category_root(category)
        groups, truncated = asset_groups.load_dir_groups(
            str(root), limit_files=_LOCAL_SCAN_LIMIT, cat=category,
            on_progress=on_progress)
        payload = [_local_group_payload(group) for group in groups]
        files = sum(item["n_img"] + item["n_vid"] + item["n_aud"]
                    + item["n_doc"] for item in payload)
        with self._local_lock:
            self._local_cache[category] = {
                "groups": payload, "truncated": bool(truncated),
                "files": int(files), "stamp": _dir_stamp(root),
                "scanned_at": time.time(),
            }
        summary = f"扫描 {files} 个文件，聚合 {len(payload)} 个条目"
        if truncated:
            summary += f"（超过 {_LOCAL_SCAN_LIMIT} 个文件，结果已截断）"
        return {"category": category, "summary": summary, "files": int(files),
                "groups": len(payload), "truncated": bool(truncated)}

    def entry_detail(self, path: str) -> dict:
        """条目二级详情：读取导出 JSON 概要与原始文本（只读，限制 200KB）。"""
        root = get_export_dir_readonly() / EXPORT_CATEGORIES["video_data"]
        rel = str(path or "").replace("\\", "/").strip("/")
        if not rel or ".." in rel.split("/"):
            raise ValueError("条目路径不合法")
        target = root / rel
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError("条目不在导出目录内") from exc
        if not target.is_file():
            raise ValueError("导出文件不存在或已被移动")
        if target.suffix.lower() != ".json":
            raise ValueError("只支持查看 JSON 导出文件")
        try:
            stat = target.stat()
        except OSError as exc:
            raise ValueError("导出文件读取失败") from exc
        try:
            raw, budget = _read_entry_text(target, errors="replace")
        except _EntryReadLimit:
            raise ValueError("条目文件超过安全读取上限") from None
        truncated = len(raw) > _DETAIL_MAX_CHARS
        text = raw[:_DETAIL_MAX_CHARS]
        try:
            data = _parse_entry_text(raw, budget)
        except _EntryReadLimit:
            raise ValueError("条目文件超过安全读取上限") from None
        except ValueError:
            data = {}
        fields = []
        if isinstance(data, dict):
            for key, label in _DETAIL_FIELDS:
                value = data.get(key)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)[:200]
                if value in (None, ""):
                    continue
                fields.append({"label": label, "value": str(value)[:300]})
        return {"path": rel, "file": target.name,
                "size": int(stat.st_size),
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                      time.localtime(stat.st_mtime)),
                "fields": fields, "text": text, "truncated": truncated,
                "note": "只读详情：显示导出 JSON 的字段与原文，最多 200KB。"}

    def local_stat(self, category: str, rel_dir: str, name: str) -> dict:
        """本地分类文件的详情（大小 / 修改时间 / 类型），只读。"""
        root = self.category_root(category)
        rel = str(rel_dir or "").replace("\\", "/").strip("/")
        file_name = str(name or "").strip()
        if not file_name or ".." in file_name or "/" in file_name:
            raise ValueError("文件名不合法")
        if ".." in rel.split("/"):
            raise ValueError("目录不合法")
        target = (root / rel / file_name) if rel else (root / file_name)
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError("文件不在分类目录内") from exc
        if not target.is_file():
            raise ValueError("文件不存在或已被移动")
        stat = target.stat()
        ext = target.suffix.lower()
        kind = ("image" if ext in _PREVIEW_IMAGE_EXTS
                else "video" if ext in _PREVIEW_VIDEO_EXTS else "file")
        return {"category": category, "dir": rel, "name": file_name,
                "size": int(stat.st_size),
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S",
                                      time.localtime(stat.st_mtime)),
                "kind": kind,
                "previewable": kind in ("image", "video")}

    def preview_local(self, category: str, rel_dir: str, name: str) -> tuple:
        """预览分类目录内文件：图片返回原字节，视频返回 ffmpeg 首帧。

        只读（首帧走 stdout 管道，不写任何目录）；返回 (bytes, mime)。
        路径越界 / 缺失 / 超大图片均抛 ValueError。
        """
        root = self.category_root(category)
        rel = str(rel_dir or "").replace("\\", "/").strip("/")
        file_name = str(name or "").strip()
        if not file_name or ".." in file_name or "/" in file_name:
            raise ValueError("文件名不合法")
        if ".." in rel.split("/"):
            raise ValueError("目录不合法")
        target = (root / rel / file_name) if rel else (root / file_name)
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError("文件不在分类目录内") from exc
        if not target.is_file():
            raise ValueError("文件不存在或已被移动")
        ext = target.suffix.lower()
        if ext in _PREVIEW_IMAGE_EXTS:
            size = target.stat().st_size
            if size > _PREVIEW_MAX_BYTES:
                raise ValueError("图片过大，请在桌面端查看")
            from toolbox import asset_preview
            if not _PREVIEW_SLOTS.acquire(blocking=False):
                raise ValueError("预览任务较多，请稍后重试")
            try:
                image = asset_preview.read_local_preview_image(
                    target, max_bytes=_PREVIEW_MAX_BYTES)
            finally:
                _PREVIEW_SLOTS.release()
            if image is None:
                raise ValueError("图片无法安全预览")
            return image
        if ext in _PREVIEW_VIDEO_EXTS:
            if not _PREVIEW_SLOTS.acquire(blocking=False):
                raise ValueError("预览任务较多，请稍后重试")
            try:
                return _video_first_frame(target), "image/png"
            finally:
                _PREVIEW_SLOTS.release()
        raise ValueError("该文件类型不支持预览")

    def thumbnail_local(self, category: str, rel_dir: str, name: str) -> tuple:
        """缩略图：图片或视频首帧经 ffmpeg 缩放到 200px，内存缓存 300 秒。"""
        global _thumb_cache_bytes
        root = self.category_root(category)
        rel = str(rel_dir or "").replace("\\", "/").strip("/")
        file_name = str(name or "").strip()
        if not file_name or ".." in file_name or "/" in file_name:
            raise ValueError("文件名不合法")
        if ".." in rel.split("/"):
            raise ValueError("目录不合法")
        target = (root / rel / file_name) if rel else (root / file_name)
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError as exc:
            raise ValueError("文件不在分类目录内") from exc
        if not target.is_file():
            raise ValueError("文件不存在或已被移动")
        ext = target.suffix.lower()
        if ext not in _PREVIEW_IMAGE_EXTS and ext not in _PREVIEW_VIDEO_EXTS:
            raise ValueError("该文件类型不支持缩略图")
        is_video = ext in _PREVIEW_VIDEO_EXTS
        from toolbox import asset_preview
        try:
            identity = asset_preview.local_media_identity(
                target, is_video=is_video,
                max_bytes=None if is_video else _PREVIEW_MAX_BYTES)
        except OSError:
            raise ValueError("媒体文件无法安全预览") from None
        cache_key = (os.path.normcase(os.path.abspath(target)), identity)
        now = time.monotonic()
        with _thumb_lock:
            for key, (cached_at, cached_data) in list(_thumb_cache.items()):
                if now - cached_at > _THUMB_CACHE_TTL:
                    _thumb_cache.pop(key, None)
                    _thumb_cache_bytes -= len(cached_data)
            cached = _thumb_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_data = cached
                if now - cached_at <= _THUMB_CACHE_TTL:
                    _thumb_cache.move_to_end(cache_key)
                    return cached_data, "image/jpeg"
                _thumb_cache.pop(cache_key, None)
                _thumb_cache_bytes -= len(cached_data)
        if not _PREVIEW_SLOTS.acquire(blocking=False):
            raise ValueError("预览任务较多，请稍后重试")
        try:
            data = _scaled_frame(target, is_video=is_video)
        finally:
            _PREVIEW_SLOTS.release()
        try:
            current = asset_preview.local_media_identity(
                target, is_video=is_video,
                max_bytes=None if is_video else _PREVIEW_MAX_BYTES)
        except OSError:
            raise ValueError("媒体文件在生成预览期间发生变化") from None
        if current != identity:
            raise ValueError("媒体文件在生成预览期间发生变化")
        if len(data) <= _THUMB_CACHE_MAX_BYTES:
            with _thumb_lock:
                existing = _thumb_cache.get(cache_key)
                if existing is not None:
                    existing_at, existing_data = existing
                    if now - existing_at <= _THUMB_CACHE_TTL:
                        _thumb_cache.move_to_end(cache_key)
                        return existing_data, "image/jpeg"
                    _thumb_cache.pop(cache_key, None)
                    _thumb_cache_bytes -= len(existing_data)
                while _thumb_cache and (
                        len(_thumb_cache) >= _THUMB_CACHE_MAX_ITEMS
                        or _thumb_cache_bytes + len(data) > _THUMB_CACHE_MAX_BYTES):
                    _, (_, removed) = _thumb_cache.popitem(last=False)
                    _thumb_cache_bytes -= len(removed)
                if _THUMB_CACHE_MAX_ITEMS > 0:
                    _thumb_cache[cache_key] = (now, data)
                    _thumb_cache_bytes += len(data)
        return data, "image/jpeg"

    def local_groups(self, category: str, page: int = 1,
                     page_size: int = 40) -> dict:
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        root = self.category_root(category)
        with self._local_lock:
            cached = self._local_cache.get(category)
        if cached is None:
            return {"category": category, "status": "idle", "groups": [],
                    "total": 0, "page": 1, "page_size": page_size,
                    "pages": 1, "truncated": False, "files": 0,
                    "scanned_at": 0, "stale": False}
        groups = cached["groups"]
        total = len(groups)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        start = (page - 1) * page_size
        stamp = _dir_stamp(root)
        stale = (bool(stamp and cached["stamp"] and stamp != cached["stamp"])
                 or time.time() - cached["scanned_at"] > _LOCAL_CACHE_TTL)
        return {"category": category, "status": "ready",
                "groups": groups[start:start + page_size], "total": total,
                "page": page, "page_size": page_size, "pages": pages,
                "truncated": bool(cached["truncated"]),
                "files": int(cached["files"]),
                "scanned_at": int(cached["scanned_at"]), "stale": bool(stale)}

    def _entry_rows(self) -> list[dict]:
        with self._entries_lock:
            export_root = get_export_dir_readonly().resolve()
            root = (export_root / EXPORT_CATEGORIES["video_data"]).resolve()
            stamp = _entry_stamp(root)
            cached = self._entries_cache
            now = time.monotonic()
            if (cached and cached[0] == str(root) and cached[1] == stamp
                    and now - self._entries_loaded_at < _ENTRY_CACHE_TTL):
                self._entries_truncated = cached[3]
                return cached[2]

            rows, view = [], None
            self._entries_truncated = False
            if asset_index.db_path().exists():
                view = asset_index.fetch_view(
                    str(export_root), f"entries:{asset_index.VER}")
                if view is None:
                    view = asset_index.fetch_view(str(root), "entries")
            view_token = ((str(export_root), view.get("updated"))
                          if view else None)
            use_view = view is not None and isinstance(view.get("items"), list)
            if (use_view and cached and cached[0] == str(root)
                    and view_token == self._entries_view_updated):
                # TTL 到期只核对持久清单版本；相同版本不能退回目录扫描，
                # 否则会丢失完整清单、媒体匹配及定向刷新后的内存结果。
                self._entries_loaded_at = now
                self._entries_cache = (cached[0], stamp, cached[2], cached[3])
                self._entries_truncated = cached[3]
                return cached[2]
            self._entry_media = {}
            if use_view:
                for item in view["items"]:
                    row = self._from_cached(root, item)
                    if row is not None:
                        rows.append(row)
                        self._entry_media[row["path"]] = [
                            dict(media) for media in item.get("media_files") or []
                            if isinstance(media, dict)]
                self._entries_view_updated = view_token
            else:
                rows = self._scan_json(root)
            rows.sort(key=lambda item: item.get("publish_time") or "", reverse=True)
            self._entries_cache = (str(root), stamp, rows, self._entries_truncated)
            self._entries_loaded_at = now
            self._entries_revision += 1
            return rows

    @staticmethod
    def _from_cached(root: Path, item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        file_path = str(item.get("file_path") or "")
        try:
            # 清单展示不访问每条文件。读取详情/下载时仍由 _entry_target
            # 做真实路径与链接越界检查；此处仅接受根内的规范 JSON 路径。
            if not file_path or not Path(file_path).is_absolute():
                return None
            target = Path(os.path.abspath(file_path))
            rel = target.relative_to(root).as_posix()
            if (target.suffix.lower() != ".json" or target.stem.endswith("_raw")
                    or comment_source_stem(target.stem)):
                return None
        except (ValueError, OSError):
            return None
        return {
            "title": item.get("title") or "-",
            "author": item.get("author") or "-",
            "platform": item.get("platform") or "",
            "publish_time": item.get("publish_time") or "",
            "play": _num(item.get("play_count")),
            "like": _num(item.get("like_count")),
            "url": item.get("video_url") or "",
            "raw_url": item.get("raw_url") or "",
            "file": os.path.basename(file_path),
            "path": rel,
            "video_id": str(item.get("video_id") or ""),
            "cover": item.get("cover_url") or "",
            "images": int(item.get("expected_imgs") or 0),
        }

    def _scan_json(self, root: Path) -> list[dict]:
        rows: list[dict] = []
        if not root.is_dir():
            return rows
        cached = asset_index.fetch_all() if asset_index.db_path().exists() else {}
        scanned = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if not name.lower().endswith(".json"):
                    continue
                stem = os.path.splitext(name)[0]
                if stem.endswith("_raw") or comment_source_stem(stem):
                    continue
                scanned += 1
                if scanned > 2000:
                    self._entries_truncated = True
                    return rows
                path = os.path.join(dirpath, name)
                payload = None
                hit = cached.get(os.path.normcase(os.path.abspath(path)))
                if hit and hit[4]:
                    try:
                        payload = _cached_entry_payload(hit[4])
                    except (ValueError, TypeError):
                        payload = None
                if not isinstance(payload, dict):
                    try:
                        payload = _read_entry_payload(path)
                    except (OSError, ValueError):
                        continue
                if isinstance(payload, list):
                    payload = payload[0] if payload else {}
                if not isinstance(payload, dict):
                    continue
                rows.append(_entry_payload(root, Path(path), payload))
        return rows


def _entry_stamp(root: Path) -> int:
    try:
        return root.stat().st_mtime_ns
    except OSError:
        return 0


def _entry_target(root: Path, rel: str) -> Path:
    rel = str(rel or "").replace("\\", "/")
    if not rel or Path(rel).is_absolute() or ".." in rel.split("/"):
        raise ValueError("条目路径不合法")
    target = (root / rel).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("条目不在已获取数据目录内") from exc
    if (target.suffix.lower() != ".json" or target.stem.endswith("_raw")
            or comment_source_stem(target.stem)):
        raise ValueError("只支持已获取资源的 JSON 条目")
    return target


def _entry_payload(root: Path, path: Path, payload: dict) -> dict:
    platform = (_platform_of(str(payload.get("平台") or payload.get("platform") or ""))
                or _platform_of(str(path.relative_to(root))) or "")
    return {
        "title": payload.get("标题") or payload.get("title") or path.stem,
        "author": payload.get("作者") or payload.get("author") or "-",
        "platform": platform,
        "publish_time": payload.get("发布时间") or payload.get("publish_time") or "",
        "play": _num(payload.get("播放量") if platform != "weibo" else payload.get("阅览量"))
                or _num(payload.get("play_count")),
        "like": _num(payload.get("点赞数") or payload.get("like_count")),
        "url": payload.get("原始URL") or payload.get("链接") or payload.get("video_url") or "",
        "raw_url": payload.get("原始URL") or "",
        "file": path.name, "path": path.relative_to(root).as_posix(),
        "video_id": str(payload.get("视频ID") or payload.get("video_id") or ""),
        "cover": payload.get("封面") or payload.get("cover_url") or "",
        "images": _num(payload.get("图片数") or payload.get("expected_imgs")),
    }


def _local_group_payload(group: dict) -> dict:
    files = group.get("files") or []
    cover = next((item for item in files if item.get("type") == "image"), None)
    if cover is None:
        cover = next((item for item in files if item.get("type") == "video"),
                     None)
    return {
        "title": group.get("title") or "",
        "date": group.get("date") or "",
        "mtime": group.get("mtime") or "",
        "size": int(group.get("size") or 0),
        "n_img": int(group.get("n_img") or 0),
        "n_vid": int(group.get("n_vid") or 0),
        "n_aud": int(group.get("n_aud") or 0),
        "n_doc": int(group.get("n_doc") or 0),
        "cover": {"name": cover.get("name") or "",
                  "dir": cover.get("rel_dir") or ""} if cover else None,
        "files": [{
            "name": item.get("name") or "",
            "type": item.get("type") or "",
            "size": int(item.get("size") or 0),
            "rel_dir": item.get("rel_dir") or "",
        } for item in files[:_LOCAL_GROUP_LIMIT]],
    }


def _dir_stamp(root: Path) -> int:
    try:
        return int(root.stat().st_mtime)
    except OSError:
        return 0


def _platform_of(text: str) -> str:
    from toolbox.utils import norm_platform_dir
    found = norm_platform_dir(text or "")
    if found:
        return found
    low = (text or "").lower()
    for key in _KNOWN_PLATFORMS:
        if key in low:
            return key
    return ""


def _num(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0

def _video_first_frame(path: Path) -> bytes:
    """Extract one bounded frame through the shared local-media boundary."""
    from toolbox import asset_preview
    frame = asset_preview.extract_video_preview_frame(path)
    if not frame:
        raise ValueError("视频首帧无法安全提取")
    return frame

_thumb_cache: OrderedDict[
    tuple[str, tuple[int, int, int, int]], tuple[float, bytes]
] = OrderedDict()
_thumb_cache_bytes = 0
_thumb_lock = threading.Lock()


def _scaled_frame(path: Path, is_video: bool) -> bytes:
    """Return a small JPEG made from a decoder-checked bounded preview."""
    from PIL import Image
    from toolbox import asset_preview
    source = (asset_preview.extract_video_preview_frame(path) if is_video
              else asset_preview.extract_image_preview_frame(path))
    if not source:
        raise ValueError("缩略图无法安全生成")
    try:
        with Image.open(BytesIO(source), formats=("PNG",)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > 20_000_000:
                raise ValueError
            opened.load()
            image = opened.convert("RGB")
        try:
            image.thumbnail((200, 200), Image.LANCZOS)
            output = BytesIO()
            image.save(output, format="JPEG", quality=78, optimize=True)
            data = output.getvalue()
        finally:
            image.close()
    except Exception:
        raise ValueError("缩略图无法安全生成") from None
    if not 0 < len(data) <= _THUMB_MAX_OUTPUT_BYTES:
        raise ValueError("缩略图超过安全输出上限")
    return data

# -*- coding: utf-8 -*-
"""同一天多场录制的弹幕 / 时间轴合并（L4 纯逻辑，不依赖 Qt）。

- 弹幕：读取 `_弹幕.jsonl`，按 timestamp 排序，按
  (timestamp, method, 用户, 内容, 礼物) 去重后写成一个新的 JSONL。
- 时间轴：读取 `_时间轴.json`，按首锚点墙钟排序；目标视频是这些录制按顺序
  拼接时，用每段时长累计出偏移，把各段锚点换算到目标视频 PTS，写成一条
  指向目标视频的记录，现有弹幕对齐 / 写时间码逻辑无需改动。
- 通过共享文件 owner 发布；覆盖前按原生句柄移至唯一恢复备份，再无覆盖
  发布新文件。该过程可恢复但并非整体原子替换，不删除原始输入。
"""

from __future__ import annotations

import json
import io
import math
import os
import shutil
import time
from pathlib import Path

DANMAKU_SUFFIX = "_弹幕.jsonl"
TIMELINE_SUFFIX = "_时间轴.json"
COVER_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SOURCE_FILES = 200
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 256 * 1024
MAX_MESSAGES = 200000
MAX_ANCHORS = 100000
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 500000
MAX_COVER_BYTES = 20 * 1024 * 1024
MAX_COVER_PIXELS = 40000000


def list_danmaku_files(folder) -> list[Path]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir()
                  if path.is_file() and path.name.endswith(DANMAKU_SUFFIX))


def list_timeline_files(folder) -> list[Path]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir()
                  if path.is_file() and path.name.endswith(TIMELINE_SUFFIX))


def list_cover_files(folder) -> list[Path]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted(path for path in folder.iterdir()
                  if path.is_file() and path.stem.endswith("_封面")
                  and path.suffix.lower() in COVER_SUFFIXES)


def copy_cover(source, out_base) -> dict:
    """Copy a verified sibling cover through the shared recording file owner."""
    from .recording_file_store import recording_directory
    source, base = Path(source), Path(out_base)
    out = base.parent / (base.name + source.suffix.lower())
    _same_folder_sources([source], out)
    with recording_directory(out.parent, write=True) as owner:
        previous = owner.snapshot(out.name, missing_ok=True)
        data = owner.read(source.name, max_bytes=MAX_COVER_BYTES)
        validate_cover_bytes(data, source.suffix.lower())
        receipt = owner.backup_replace(out.name, data, previous)
    return {"out": str(out), "source": str(source),
            "backup": str(out.parent / receipt["backup"]) if receipt.get("backup") else ""}


def _atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def backup_existing(path) -> str:
    """覆盖前备份目标文件；返回备份路径，没有旧文件返回空串。"""
    path = Path(path)
    if not path.is_file():
        return ""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    number = 2
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{stamp}-{number}")
        number += 1
    shutil.copy2(path, backup)
    return str(backup)


def _timestamp(message):
    value = message.get("timestamp") or message.get("ts") or 0
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _event_key(message):
    user = message.get("user") or {}
    gift = message.get("gift") or {}
    return (
        _timestamp(message),
        str(message.get("method") or ""),
        str(user.get("name") or "") if isinstance(user, dict) else "",
        str(message.get("content") or message.get("text") or ""),
        str(gift.get("name") or "") if isinstance(gift, dict) else "",
        str(gift.get("count") or "") if isinstance(gift, dict) else "",
    )


def merge_danmaku(paths, out_path) -> dict:
    """Merge sibling JSONL sources through the shared safe recording owner."""
    from .recording_file_store import recording_directory
    out = Path(out_path)
    names = _same_folder_sources(paths, out)
    with recording_directory(out.parent, write=True) as owner:
        previous = owner.snapshot(out.name, missing_ok=True)
        sources = _read_sources(owner, names)
        data, result = build_danmaku_payload(sources)
        receipt = owner.backup_replace(out.name, data, previous)
    return {**result, "out": str(out),
            "backup": str(out.parent / receipt["backup"]) if receipt.get("backup") else ""}


def _probe_duration(path) -> float:
    from .timecode import probe
    return float(probe(str(path)).get("duration") or 0)


def _anchors(entry):
    anchors = []
    for item in entry.get("anchors") or []:
        if not isinstance(item, dict):
            continue
        try:
            anchors.append({"pts_ms": int(item.get("pts_ms") or 0),
                            "wall_ms": int(item.get("wall_ms") or 0)})
        except (TypeError, ValueError, OverflowError):
            continue
    return sorted(anchors, key=lambda item: (item["pts_ms"], item["wall_ms"]))


def _first_wall(entry):
    anchors = _anchors(entry)
    return min((item["wall_ms"] for item in anchors), default=None)


def merge_timelines(paths, out_path, target_video, duration_of=None) -> dict:
    """Merge timelines without opening document-supplied absolute media paths."""
    from .recording_file_store import recording_directory
    from .media_file_guard import valid_name
    from .organize_engine import VIDEO_EXTS
    out, target = Path(out_path), Path(target_video)
    names = _same_folder_sources(paths, out)
    _same_folder_sources([target], out)
    duration_of = duration_of or _probe_duration
    with recording_directory(out.parent, write=True) as owner:
        previous = owner.snapshot(out.name, missing_ok=True)
        owner.pin(target.name, for_external=True)
        sources = _read_sources(owner, names)
        authorized = {str(target): str(owner.path / target.name)}
        def exists(raw):
            name = Path(raw).name
            if not valid_name(name) or Path(name).suffix.lower() not in VIDEO_EXTS:
                return False
            if owner.pin(name, missing_ok=True, for_external=True) is None:
                return False
            authorized[raw] = str(owner.path / name)
            return True
        def duration(raw):
            return duration_of(authorized[raw])
        data, result = build_timeline_payload(sources, str(target),
            duration_of=duration, source_exists=exists)
        receipt = owner.backup_replace(out.name, data, previous)
    return {**result, "out": str(out),
            "backup": str(out.parent / receipt["backup"]) if receipt.get("backup") else ""}


class SidecarBudgetError(ValueError):
    """A complete merge cannot be performed inside the declared resource limits."""


class SidecarAbort(RuntimeError):
    """Cancellation or authority failure that a media probe must never suppress."""


def _check(check):
    if check is not None:
        check()


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("JSON 包含重复字段")
        value[key] = item
    return value


def _decode_bounded(data, check=None):
    # Bound nesting and separator count before json.loads allocates containers.
    depth = separators = 0
    quoted = escaped = False
    for index, byte in enumerate(data):
        if index % 16384 == 0:
            _check(check)
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
            continue
        if byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise SidecarBudgetError("JSON 层级超过安全上限")
        elif byte in (93, 125):
            depth -= 1
        elif byte in (44, 58):
            separators += 1
            if separators > MAX_JSON_NODES:
                raise SidecarBudgetError("JSON 项目超过安全上限")
    def constant(_value):
        raise ValueError("JSON 包含无效数值")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs,
                       parse_constant=constant)
    pending, count = [(value, 0)], 0
    while pending:
        item, level = pending.pop()
        count += 1
        if count % 1024 == 0:
            _check(check)
        if count > MAX_JSON_NODES or level > MAX_JSON_DEPTH:
            raise SidecarBudgetError("JSON 项目或层级超过安全上限")
        kind = type(item)
        if kind is dict:
            pending.extend((child, level + 1) for child in item.values())
        elif kind is list:
            pending.extend((child, level + 1) for child in item)
        elif kind is float and not math.isfinite(item):
            raise ValueError("JSON 包含无效数值")
        elif kind is int and item.bit_length() > 256:
            raise ValueError("JSON 数值超过安全上限")
    _check(check)
    return value


def _source_data(sources):
    if type(sources) not in (list, tuple) or not 0 < len(sources) <= MAX_SOURCE_FILES:
        raise ValueError("请选择 1–200 个附属文件")
    total, seen, result = 0, set(), []
    for item in sources:
        if (type(item) not in (tuple, list) or len(item) != 2
                or type(item[0]) is not str or not item[0] or len(item[0]) > 255
                or type(item[1]) is not bytes):
            raise ValueError("附属文件输入无效")
        name, data = item
        if name.casefold() in seen:
            raise ValueError("附属文件列表包含重复项")
        seen.add(name.casefold())
        total += len(data)
        if len(data) > MAX_SOURCE_BYTES or total > MAX_TOTAL_BYTES:
            raise SidecarBudgetError("附属文件超过大小上限")
        result.append((name, data))
    return result


def _read_sources(owner, names):
    """Apply the aggregate budget before allocating each pinned source buffer."""
    total, sources = 0, []
    for name in names:
        snapshot = owner.snapshot(name)
        total += snapshot["size"]
        if snapshot["size"] > MAX_SOURCE_BYTES or total > MAX_TOTAL_BYTES:
            raise SidecarBudgetError("附属文件超过大小上限")
        sources.append((name, owner.read(name, max_bytes=MAX_SOURCE_BYTES, expected=snapshot)))
    return sources


def build_danmaku_payload(sources, *, check=None):
    """Bounded Qt-free transformation; storage and path authorization stay with L5/L3."""
    sources = _source_data(sources)
    messages, invalid = [], 0
    for _name, data in sources:
        _check(check)
        for index, line in enumerate(io.BytesIO(data)):
            if index % 1024 == 0:
                _check(check)
            if len(line) > MAX_LINE_BYTES:
                raise SidecarBudgetError("单条弹幕超过大小上限")
            line = line.strip()
            if not line:
                continue
            try:
                message = _decode_bounded(line, check)
            except SidecarBudgetError:
                raise
            except (ValueError, UnicodeError, RecursionError):
                invalid += 1
                continue
            if not isinstance(message, dict):
                invalid += 1
                continue
            messages.append(message)
            if len(messages) > MAX_MESSAGES:
                raise SidecarBudgetError("弹幕条数超过安全上限")
    if not messages:
        raise ValueError("没有可合并的弹幕")
    _check(check)
    messages.sort(key=_timestamp)
    seen, merged = set(), []
    for index, message in enumerate(messages):
        if index % 1024 == 0:
            _check(check)
        key = _event_key(message)
        if key not in seen:
            seen.add(key)
            merged.append(message)
    data = ("\n".join(json.dumps(message, ensure_ascii=False, separators=(",", ":"),
                                 allow_nan=False) for message in merged) + "\n").encode("utf-8")
    if len(data) > MAX_TOTAL_BYTES:
        raise SidecarBudgetError("弹幕输出超过大小上限")
    _check(check)
    return data, {"files": len(sources), "total": len(messages), "merged": len(merged),
                  "duplicates": len(messages) - len(merged), "invalid": invalid}


def build_timeline_payload(sources, target_video, *, duration_of=None,
                           source_exists=None, check=None, created_at_ms=None):
    """Use the existing wall-clock ordering and cumulative-duration anchor transform.

    The caller authorizes every source through source_exists and duration_of.
    This pure entry never stats or opens a file mentioned inside a document.
    """
    sources = _source_data(sources)
    if type(target_video) is not str or not target_video or len(target_video) > 16000:
        raise ValueError("目标视频无效")
    duration_of = duration_of or (lambda _path: 0.0)
    source_exists = source_exists or (lambda _path: False)
    loaded, invalid, anchor_count = [], 0, 0
    for name, raw in sources:
        _check(check)
        try:
            document = _decode_bounded(raw, check)
        except SidecarBudgetError:
            raise
        except (ValueError, UnicodeError, RecursionError):
            invalid += 1
            continue
        if type(document) is not dict or type(document.get("files")) is not list:
            invalid += 1
            continue
        entries = []
        for entry in document["files"]:
            _check(check)
            if (type(entry) is not dict or type(entry.get("anchors")) is not list
                    or type(entry.get("file", "")) is not str
                    or len(entry.get("file", "")) > 16000):
                continue
            anchor_count += len(entry["anchors"])
            if anchor_count > MAX_ANCHORS:
                raise SidecarBudgetError("时间轴锚点超过安全上限")
            if _first_wall(entry) is not None:
                entries.append(entry)
        if entries:
            loaded.append((name, document, entries))
        else:
            invalid += 1
    if not loaded:
        raise ValueError("没有可合并的时间轴")
    flat, seen = [], set()
    for name, document, entries in loaded:
        for entry in entries:
            _check(check)
            anchors = _anchors(entry)
            key = (os.path.normcase(os.path.abspath(entry.get("file") or "")),
                   tuple((item["pts_ms"], item["wall_ms"]) for item in anchors))
            if key not in seen:
                seen.add(key)
                flat.append({"name": name, "document": document, "entry": entry,
                             "anchors": anchors, "wall": _first_wall(entry)})
    flat.sort(key=lambda item: (item["wall"], item["entry"].get("file") or ""))

    def duration(path):
        _check(check)
        try:
            value = float(duration_of(path) or 0)
            value = value if math.isfinite(value) and 0 <= value <= 366 * 86400 else 0.0
        except SidecarAbort:
            raise
        except Exception:  # Probe failure retains the documented estimation behavior.
            value = 0.0
        _check(check)
        return value

    target_duration = duration(target_video)
    offsets, cumulative, estimated = [], 0, 0
    for index, item in enumerate(flat):
        _check(check)
        source = item["entry"].get("file") or ""
        # Authorization/identity failures in this callback must propagate.
        seconds = duration(source) if source and source_exists(source) else 0.0
        if seconds <= 0:
            estimated += 1
            if index + 1 < len(flat):
                seconds = max(0.0, (flat[index + 1]["wall"] - item["wall"]) / 1000.0)
            elif target_duration:
                seconds = max(0.0, target_duration - cumulative / 1000.0)
        if not math.isfinite(seconds) or seconds > 366 * 86400:
            raise ValueError("时间轴时长超过安全上限")
        offsets.append(cumulative)
        cumulative += int(round(seconds * 1000))
    merged, anchor_seen = [], set()
    for item, offset in zip(flat, offsets):
        for anchor in item["anchors"]:
            key = (anchor["pts_ms"] + offset, anchor["wall_ms"])
            if key not in anchor_seen:
                anchor_seen.add(key)
                merged.append({"pts_ms": key[0], "wall_ms": key[1]})
    merged.sort(key=lambda item: (item["pts_ms"], item["wall_ms"]))
    if not merged:
        raise ValueError("时间轴里没有有效锚点")
    first, target = loaded[0][1], Path(target_video)
    created = first.get("created")
    if created is None:
        created = int(time.time() * 1000) if created_at_ms is None else created_at_ms
    if type(created) is not int or not 0 <= created < 2 ** 63:
        raise ValueError("时间轴创建时间无效")
    document = {"version": 2, "platform": str(first.get("platform") or ""),
                "room": str(first.get("room") or ""), "base": target.stem,
                "created": created, "target": str(target), "merged": True,
                "sources": [name for name, _document, _entries in loaded],
                "files": [{"file": str(target), "anchors": merged}]}
    data = (json.dumps(document, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_TOTAL_BYTES:
        raise SidecarBudgetError("时间轴输出超过大小上限")
    _check(check)
    return data, {"files": len(sources), "entries": len(flat), "anchors": len(merged),
                  "offsets": offsets, "estimated": estimated, "duration_ms": cumulative,
                  "target_duration_ms": int(round(target_duration * 1000)), "invalid": invalid}


def validate_cover_bytes(data, suffix):
    """Verify bounded cover bytes without changing image metadata or pixel content."""
    if type(data) is not bytes or len(data) > MAX_COVER_BYTES or suffix not in COVER_SUFFIXES:
        raise ValueError("封面格式或大小无效")
    try:
        import warnings
        from PIL import Image, ImageFile
        if ImageFile.LOAD_TRUNCATED_IMAGES:
            raise ValueError
        expected = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[suffix]
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if (image.format != expected or width <= 0 or height <= 0
                        or width * height > MAX_COVER_PIXELS or max(width, height) > 20000):
                    raise ValueError
                image.verify()
            # JPEG verify() alone accepts a truncated scan/EOI. Decode the
            # bounded first frame as well before publishing the original bytes.
            with Image.open(io.BytesIO(data)) as image:
                image.load()
            if ImageFile.LOAD_TRUNCATED_IMAGES:
                raise ValueError
    except Exception:
        raise ValueError("封面无法安全读取或图像超过大小上限") from None
    return data


def _same_folder_sources(paths, out):
    if type(paths) not in (list, tuple) or not 0 < len(paths) <= MAX_SOURCE_FILES:
        raise ValueError("请选择 1–200 个附属文件")
    parent = os.path.normcase(os.path.abspath(out.parent))
    names, seen = [], set()
    for value in paths:
        path = Path(value)
        if os.path.normcase(os.path.abspath(path.parent)) != parent:
            raise ValueError("只允许合并同一日期文件夹的附属文件")
        key = path.name.casefold()
        if key in seen:
            raise ValueError("附属文件列表包含重复项")
        seen.add(key)
        names.append(path.name)
    return names

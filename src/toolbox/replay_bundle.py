"""直播回放包读写（L3）：导出、合并、解析 zip/json。不依赖 Qt。"""

from __future__ import annotations

import atexit
from contextlib import ExitStack
import io
import json
import math
import os
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from archive_safety import (ArchiveSafetyError, BoundedZip, checked_path, decode_image,
                            read_file, safe_component)
from .archive_output import ArchiveTemporaryDirectory, archive_output_directory

MAX_REPLAY_ARCHIVE_BYTES = 16 * 1024**3
MAX_REPLAY_VIDEO_BYTES = 16 * 1024**3
MAX_REPLAY_JSON_BYTES = 16 * 1024**2
MAX_REPLAY_COVER_BYTES = 16 * 1024**2
MAX_REPLAY_TOTAL_BYTES = 16 * 1024**3 + 64 * 1024**2
MAX_REPLAY_ENTRIES = 2048
MAX_REPLAY_RATIO = 300
MAX_REPLAY_CASTS = 500000
MAX_REPLAY_INPUTS = 64
MAX_REPLAY_MERGE_BYTES = 64 * 1024**2
MAX_REPLAY_SECONDS = 120
_REPLAY_ERROR = "回放包格式或资源限制不安全，未生成合并包"
_REPLAY_EXPORT_ERROR = "回放包导出失败，输入或资源限制不安全"
_MAX_EXPORT_STRING_BYTES = 256 * 1024
_MAX_EXPORT_DEPTH = 16

CAST_TXT_TYPES = (
    ("WebcastChatMessage", "弹幕"),
    ("WebcastGiftMessage", "礼物"),
    ("WebcastSocialMessage", "关注"),
    ("WebcastLikeMessage", "点赞"),
    ("WebcastMemberMessage", "进入"),
)

_tmp_dirs: list[str] = []
_tmp_owners: dict[str, ArchiveTemporaryDirectory] = {}
_tmp_lock = threading.RLock()
_tmp_preparing: set[str] = set()
_tmp_cancelled: set[str] = set()


def cleanup_tmp_dirs():
    """清理解析回放包时解压出的临时视频目录。"""
    with _tmp_lock:
        results = [remove_tmp_dir(path) for path in list(_tmp_dirs)]
    return all(results)


atexit.register(cleanup_tmp_dirs)


def remove_tmp_dir(path):
    """停止回放时立即删除解压目录，并从退出清理列表移除。"""
    try:
        path = os.path.abspath(os.fspath(path))
    except (TypeError, ValueError, OSError):
        return False
    with _tmp_lock:
        owner = _tmp_owners.get(path)
        if owner is None or path not in _tmp_dirs:
            return False
        if path in _tmp_preparing:
            _tmp_cancelled.add(path)
            return False
        if not owner.close():
            return False
        _tmp_owners.pop(path)
        _tmp_dirs.remove(path)
        _tmp_cancelled.discard(path)
        return True


def _archive(path):
    return BoundedZip(path, max_archive=MAX_REPLAY_ARCHIVE_BYTES,
                      max_entries=MAX_REPLAY_ENTRIES,
                      max_member=max(MAX_REPLAY_VIDEO_BYTES, MAX_REPLAY_JSON_BYTES, MAX_REPLAY_COVER_BYTES),
                      max_total=MAX_REPLAY_TOTAL_BYTES, max_ratio=MAX_REPLAY_RATIO,
                      seconds=MAX_REPLAY_SECONDS)


def _json(raw):
    def reject(_value):
        raise ArchiveSafetyError()
    return json.loads(raw.decode("utf-8-sig"), parse_constant=reject)


def _checked_casts(casts):
    if not isinstance(casts, list) or len(casts) > MAX_REPLAY_CASTS:
        raise ArchiveSafetyError()
    for cast in casts:
        if not isinstance(cast, dict):
            raise ArchiveSafetyError()
        timestamp = cast.get("timestamp") or cast.get("ts") or 0
        if (not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool)
                or not math.isfinite(timestamp) or not 0 < timestamp < 253402185600000):
            raise ArchiveSafetyError()
        for key in ("user", "gift"):
            if cast.get(key) is not None and not isinstance(cast[key], dict):
                raise ArchiveSafetyError()
    return casts


def _cover(raw):
    with decode_image(raw, max_bytes=MAX_REPLAY_COVER_BYTES, max_pixels=32 * 1024**2):
        return raw


def cast_txt_line(c: dict):
    """一条弹幕 → dycast TXT 行（HH:mm:ss.SSS|[昵称]：内容）。"""
    ts = c.get("timestamp") or 0
    time_str = (datetime.fromtimestamp(ts / 1000).strftime("%H:%M:%S.%f")[:-3]
                if ts else "??:??:??.???")
    name = (c.get("user") or {}).get("name") or "unknown"
    if c.get("gift"):
        text = f"送出了 {c['gift'].get('name') or '礼物'} × {c['gift'].get('count') or 1}"
    else:
        text = c.get("content") or ""
    return f"{time_str}|[{name}]：{text}" if text else None


def _write_zip(out_path, bundle, casts, cover=None, video_path=None, rec_meta=None):
    meta_json = json.dumps(rec_meta, ensure_ascii=False, indent=1) if rec_meta else None
    txt_files = []
    for method, label in CAST_TXT_TYPES:
        lines = [line for c in casts if c.get("method") == method
                 for line in [cast_txt_line(c)] if line]
        if lines:
            txt_files.append((f"{label}.txt", "\n".join(lines)))
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED) as z:
        z.writestr("data.json", json.dumps(bundle, ensure_ascii=False, indent=1))
        z.writestr("全量弹幕.json", json.dumps(casts, ensure_ascii=False, indent=1))
        for name, content in txt_files:
            z.writestr(name, content)
        if cover:
            z.writestr("cover.jpg", cover)
        if video_path:
            z.write(video_path, "recording.flv")
            if meta_json:
                z.writestr("recording_meta.json", meta_json)


def _export_path(value, *, directory=False):
    """Reject unsafe spelling before abspath can erase dot components."""
    raw = Path(os.fspath(value))
    for component in raw.parts[1:] if raw.anchor else raw.parts:
        safe_component(component, max_length=255)
    path = Path(os.path.abspath(raw))
    if directory:
        return checked_path(path, directory=True)
    if path.suffix.casefold() != ".zip":
        raise ArchiveSafetyError()
    safe_component(path.name, max_length=240)
    checked_path(path.parent, directory=True)
    return path


def _export_text(value, limit, *, empty=True):
    if type(value) is not str or (not empty and not value) or len(value) > limit:
        raise ArchiveSafetyError()
    if len(value.encode("utf-8")) > limit or "\x00" in value:
        raise ArchiveSafetyError()
    return value


def _export_component(value, fallback, limit):
    value = _export_text(value, 4096).strip() or fallback
    value = "".join("_" if ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"/\\|?*'
                    else ch for ch in value).strip(" .") or fallback
    # Limit UTF-16 units as well as Python characters for Windows filenames.
    value = value.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore").rstrip(" .")
    try:
        return safe_component(value, max_length=limit)
    except ArchiveSafetyError:
        return safe_component("_" + value[:limit - 1], max_length=limit)


def replay_export_path(output_dir, *, room, anchor, cast_count):
    """Build a fresh replay filename inside the caller-selected output root."""
    try:
        if type(cast_count) is not int or not 0 < cast_count <= MAX_REPLAY_CASTS:
            raise ArchiveSafetyError()
        directory = _export_path(output_dir, directory=True)
        anchor = _export_component(anchor, "未知主播", 80)
        room = _export_component(room, "room", 60)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        leaf = f"{anchor}-{room}-{stamp}-{cast_count}条-{uuid.uuid4().hex[:12]}.zip"
        safe_component(leaf, max_length=240)
        return directory / leaf
    except Exception:
        raise ValueError(_REPLAY_EXPORT_ERROR) from None


def _export_json(value, check):
    """Bound structure and strings before stdlib can allocate an encoded chunk."""
    estimated = 0
    active = set()

    def walk(item, depth=0):
        nonlocal estimated
        check()
        if depth > _MAX_EXPORT_DEPTH:
            raise ArchiveSafetyError()
        kind = type(item)
        if kind is str:
            if len(item) > _MAX_EXPORT_STRING_BYTES:
                raise ArchiveSafetyError()
            size = len(item.encode("utf-8"))
            if size > _MAX_EXPORT_STRING_BYTES:
                raise ArchiveSafetyError()
            estimated += size + 2
        elif item is None or kind is bool:
            estimated += 5
        elif kind is int:
            if item.bit_length() > 64:
                raise ArchiveSafetyError()
            estimated += 22
        elif kind is float:
            if not math.isfinite(item):
                raise ArchiveSafetyError()
            estimated += 24
        elif kind in (dict, list):
            if id(item) in active:
                raise ArchiveSafetyError()
            active.add(id(item))
            estimated += 2 + 2 * len(item)
            if estimated > MAX_REPLAY_JSON_BYTES:
                raise ArchiveSafetyError()
            if kind is dict:
                snapshot = {}
                for key, child in item.items():
                    if type(key) is not str or len(key) > 256:
                        raise ArchiveSafetyError()
                    walk(key, depth + 1)
                    snapshot[key] = walk(child, depth + 1)
            else:
                snapshot = []
                for child in item:
                    snapshot.append(walk(child, depth + 1))
            active.remove(id(item))
            return snapshot
        else:
            raise ArchiveSafetyError()
        if estimated > MAX_REPLAY_JSON_BYTES:
            raise ArchiveSafetyError()
        return item

    snapshot = walk(value)
    output = io.BytesIO()
    encoder = json.JSONEncoder(ensure_ascii=False, indent=1, allow_nan=False)
    for part in encoder.iterencode(snapshot):
        check()
        raw = part.encode("utf-8")
        if output.tell() + len(raw) > MAX_REPLAY_JSON_BYTES:
            raise ArchiveSafetyError()
        output.write(raw)
    return output.getvalue()


class _ReplayCoverBuffer(io.BytesIO):
    def __init__(self, check):
        super().__init__()
        self.check = check

    def write(self, data):
        self.check()
        if self.tell() + len(data) > MAX_REPLAY_COVER_BYTES:
            raise ArchiveSafetyError()
        return super().write(data)


class _ReplayZipSink:
    """Forward-only ZIP output on one exclusive, directory-relative handle."""
    def __init__(self, directory, handle, check):
        self.directory, self.handle, self.check = directory, handle, check
        self.position = 0
        self.identity = directory._api.identity(handle)

    def tell(self):
        return self.position

    def seek(self, *args):
        raise OSError("forward-only replay output")

    def write(self, data):
        self.check()
        view = memoryview(data).cast("B")
        total = len(view)
        if self.position + total > MAX_REPLAY_ARCHIVE_BYTES:
            raise ArchiveSafetyError()
        while view:
            self.check()
            chunk = bytes(view[:65536])
            written = self.directory._api.write(self.handle, chunk)
            if not 0 < written <= len(chunk):
                raise ArchiveSafetyError()
            self.position += written
            view = view[written:]
        return total

    def flush(self):
        self.check()
        if self.directory._api.identity(self.handle) != self.identity:
            raise ArchiveSafetyError()
        self.directory._api.flush(self.handle)


def _write_replay_zip(out_path, casts, *, room, anchor, title, like_count,
                      cover_bytes, video_path, rec_meta, output_dir, is_cancelled):
    from .recording_cover_storage import WindowsDirectoryGuard
    from .recording_file_guard import locked_directory

    if is_cancelled is not None and not callable(is_cancelled):
        raise ArchiveSafetyError()
    deadline = time.monotonic() + MAX_REPLAY_SECONDS

    def check():
        if time.monotonic() >= deadline or (is_cancelled is not None and is_cancelled()):
            raise ArchiveSafetyError()

    check()
    out = _export_path(out_path)
    if output_dir is not None and out.parent != _export_path(output_dir, directory=True):
        raise ArchiveSafetyError()
    if type(casts) is not list or not casts or len(casts) > MAX_REPLAY_CASTS:
        raise ArchiveSafetyError()
    room = _export_text(room, 4096, empty=False)
    anchor = _export_text(anchor, 4096, empty=False)
    title = _export_text(title, 16384)
    if type(like_count) is not int or not 0 <= like_count <= 2**63 - 1:
        raise ArchiveSafetyError()
    if rec_meta is not None:
        if type(rec_meta) is not dict:
            raise ArchiveSafetyError()
        rec_meta = _json(_export_json(rec_meta, check))
        start = rec_meta.get("startTimestamp")
        if (type(start) not in (int, float) or not math.isfinite(start)
                or not 0 < start < 253402185600000):
            raise ArchiveSafetyError()
    # Serialize once into bounded immutable snapshots before writing any output.
    casts_json = _export_json(casts, check)
    casts = _checked_casts(_json(casts_json))
    for cast in casts:
        check()
        for key in ("method", "content"):
            if cast.get(key) is not None and type(cast[key]) is not str:
                raise ArchiveSafetyError()
        for part in (cast.get("user") or {}, cast.get("gift") or {}):
            if part.get("name") is not None and type(part["name"]) is not str:
                raise ArchiveSafetyError()
    cover = None
    if cover_bytes is not None:
        if type(cover_bytes) is not bytes or not 0 < len(cover_bytes) <= MAX_REPLAY_COVER_BYTES:
            raise ArchiveSafetyError()
        with decode_image(cover_bytes, max_bytes=MAX_REPLAY_COVER_BYTES,
                          max_pixels=32 * 1024**2) as image:
            stream = _ReplayCoverBuffer(check)
            image.save(stream, format="JPEG", quality=90)
            cover = stream.getvalue()
        if not 0 < len(cover) <= MAX_REPLAY_COVER_BYTES:
            raise ArchiveSafetyError()
    bundle = {"_bundle": True, "exportTime": datetime.now().isoformat(),
              "roomId": room, "nickname": anchor, "avatar": "", "cover": "",
              "title": title, "likeCount": like_count, "casts": casts}
    data_json = _export_json(bundle, check)
    content_bytes = len(casts_json) + len(data_json) + len(cover or b"")
    text_sizes = {}
    for method, label in CAST_TXT_TYPES:
        size = 0
        for cast in casts:
            check()
            if cast.get("method") == method:
                line = cast_txt_line(cast)
                if line:
                    size += len(line.encode("utf-8")) + (1 if size else 0)
                    if size > MAX_REPLAY_JSON_BYTES:
                        raise ArchiveSafetyError()
        text_sizes[method] = size
        content_bytes += size
    if content_bytes > MAX_REPLAY_MERGE_BYTES:
        raise ArchiveSafetyError()

    with ExitStack() as stack:
        video = None
        video_size = 0
        if video_path is not None:
            source = Path(os.fspath(video_path))
            for component in source.parts[1:] if source.anchor else source.parts:
                safe_component(component, max_length=255)
            source = Path(os.path.abspath(source))
            inputs = stack.enter_context(locked_directory(source.parent))
            pinned = stack.enter_context(inputs.file(source.name))
            if not 1024 < pinned.size <= MAX_REPLAY_VIDEO_BYTES:
                raise ArchiveSafetyError()
            video = stack.enter_context(open(pinned.path, "rb"))
            info = os.fstat(video.fileno())
            if info.st_nlink != 1 or info.st_size != pinned.size:
                raise ArchiveSafetyError()
            video_stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            video_size = pinned.size
            if rec_meta is None:
                rec_meta = {"startTimestamp": casts[0].get("timestamp"), "file": "recording.flv"}
        meta_json = _export_json(rec_meta, check) if rec_meta is not None else None
        content_bytes += len(meta_json or b"")
        if (content_bytes > MAX_REPLAY_MERGE_BYTES
                or content_bytes + video_size > MAX_REPLAY_TOTAL_BYTES
                or content_bytes + video_size + 65536 > MAX_REPLAY_ARCHIVE_BYTES):
            raise ArchiveSafetyError()

        directory = WindowsDirectoryGuard(str(out.parent))
        if not directory.open():
            raise ArchiveSafetyError()
        staged = None
        try:
            if directory._api._drive_type(directory.path[:2] + "\\") != 3:
                raise ArchiveSafetyError()
            leaf = ".replay-export-" + uuid.uuid4().hex + ".part"
            staged = Path(directory.path) / leaf
            _, key = directory._leaf(str(staged))
            handle = directory._api.open_relative(directory._handles[-1], leaf, directory=False)
            directory._files[key] = {"handle": handle, "published": False, "delete_marked": False}
            sink = _ReplayZipSink(directory, handle, check)
            with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
                archive.writestr("data.json", data_json)
                archive.writestr("全量弹幕.json", casts_json)
                for method, label in CAST_TXT_TYPES:
                    if not text_sizes[method]:
                        continue
                    with archive.open(f"{label}.txt", "w") as target:
                        first = True
                        for cast in casts:
                            check()
                            if cast.get("method") != method:
                                continue
                            line = cast_txt_line(cast)
                            if line:
                                target.write((("" if first else "\n") + line).encode("utf-8"))
                                first = False
                if cover is not None:
                    archive.writestr("cover.jpg", cover)
                if video is not None:
                    copied = 0
                    with archive.open("recording.flv", "w", force_zip64=True) as target:
                        while True:
                            check()
                            chunk = video.read(min(65536, video_size - copied + 1))
                            if not chunk:
                                break
                            copied += len(chunk)
                            if copied > video_size:
                                raise ArchiveSafetyError()
                            target.write(chunk)
                    info = os.fstat(video.fileno())
                    if (copied != video_size or
                            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != video_stamp):
                        raise ArchiveSafetyError()
                    archive.writestr("recording_meta.json", meta_json)
            sink.flush()
            check()
            directory.publish(str(staged), str(out))
            staged = None
        finally:
            if staged is not None and not directory.unlink(str(staged)):
                directory.cleanup_ok = False
            if not directory.close():
                raise ArchiveSafetyError()
    return str(out)


def write_replay_zip(out_path, casts, *, room, anchor, title="", like_count=0,
                     cover_bytes=None, video_path=None, rec_meta=None,
                     output_dir=None, is_cancelled=None) -> str:
    """Export one bounded package atomically; refuse existing paths and unsafe inputs."""
    try:
        return _write_replay_zip(out_path, casts, room=room, anchor=anchor, title=title,
                                 like_count=like_count, cover_bytes=cover_bytes,
                                 video_path=video_path, rec_meta=rec_meta,
                                 output_dir=output_dir, is_cancelled=is_cancelled)
    except Exception:
        raise ValueError(_REPLAY_EXPORT_ERROR) from None


def _merge_replay_zips(paths, out_dir):
    """Read bounded business members, then publish one new complete ZIP."""
    if not isinstance(paths, (list, tuple)) or not 0 < len(paths) <= MAX_REPLAY_INPUTS:
        raise ArchiveSafetyError()
    deadline = time.monotonic() + MAX_REPLAY_SECONDS
    consumed = 0

    def check():
        if time.monotonic() >= deadline:
            raise ArchiveSafetyError()

    def read_member(package, name, limit):
        nonlocal consumed
        check()
        raw = package.read(name, limit=min(limit, MAX_REPLAY_MERGE_BYTES - consumed))
        consumed += len(raw)
        return raw

    def add_bundle(data):
        if isinstance(data, dict) and data.get("_bundle"):
            # Retain metadata only; do not retain unused arbitrary JSON payloads.
            bundles.append({key: data.get(key) for key in
                            ("exportTime", "nickname", "roomId", "avatar", "title", "likeCount")})

    all_casts = []
    bundles = []
    cover = None
    skipped = []
    for path in paths:
        check()
        path = os.fspath(path)
        try:
            if path.lower().endswith(".json"):
                raw = read_file(path, min(MAX_REPLAY_JSON_BYTES, MAX_REPLAY_MERGE_BYTES - consumed))
                consumed += len(raw)
                data = _json(raw)
                casts = data.get("casts") if isinstance(data, dict) else data
                add_bundle(data)
            else:
                with _archive(path) as z:
                    names = z.infos
                    casts = None
                    if "全量弹幕.json" in names:
                        casts = _json(read_member(z, "全量弹幕.json", MAX_REPLAY_JSON_BYTES))
                    if "data.json" in names:
                        data = _json(read_member(z, "data.json", MAX_REPLAY_JSON_BYTES))
                        if not isinstance(data, dict):
                            raise ArchiveSafetyError()
                        if not casts:
                            casts = data.get("casts") or []
                        add_bundle(data)
                    if cover is None and "cover.jpg" in names:
                        cover = _cover(read_member(z, "cover.jpg", MAX_REPLAY_COVER_BYTES))
            if not casts:
                skipped.append(os.path.basename(path))
                continue
            casts = _checked_casts(casts)
            if len(all_casts) + len(casts) > MAX_REPLAY_CASTS:
                raise ArchiveSafetyError()
            all_casts.extend(c for c in casts if c.get("timestamp"))
        except ArchiveSafetyError:
            raise
        except Exception:
            skipped.append(os.path.basename(path))
    if len(all_casts) < 2:
        raise ValueError("no_data")

    all_casts.sort(key=lambda c: c.get("timestamp") or 0)
    seen = set()
    merged = []
    for c in all_casts:
        check()
        key = (c.get("timestamp"), c.get("method"),
               (c.get("user") or {}).get("name"), c.get("content"),
               (c.get("gift") or {}).get("name"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(c)

    bundles.sort(key=lambda b: b.get("exportTime") or "")
    first = bundles[0] if bundles else {}
    anchor = safe_component(first.get("nickname") or "未知主播", max_length=100)
    room = safe_component(str(first.get("roomId") or "room"), max_length=80)
    like = max((_as_int(b.get("likeCount")) for b in bundles), default=0)
    out_dir = Path(os.fspath(out_dir))
    for component in out_dir.parts[1:] if out_dir.anchor else out_dir.parts:
        safe_component(component, max_length=255)
    out_dir = Path(os.path.abspath(out_dir))
    ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out = out_dir / f"{anchor}-{room}-合并-{ts}-{len(merged)}条.zip"
    safe_component(out.name, max_length=240)
    bundle = {
        "_bundle": True,
        "exportTime": datetime.now().isoformat(),
        "mergedFrom": [os.path.basename(p) for p in paths],
        "roomId": room,
        "nickname": anchor,
        "avatar": first.get("avatar") or "",
        "cover": "",
        "title": first.get("title") or "",
        "likeCount": like,
        "casts": merged,
    }
    # Bound final JSON/TXT expansion before _write_zip constructs its copies.
    output_bytes = 0
    encoder = json.JSONEncoder(ensure_ascii=False, indent=1, allow_nan=False)
    for value in (bundle, merged):
        member_bytes = 0
        for part in encoder.iterencode(value):
            check()
            size = len(part.encode("utf-8"))
            output_bytes += size
            member_bytes += size
            if member_bytes > MAX_REPLAY_JSON_BYTES or output_bytes > MAX_REPLAY_MERGE_BYTES:
                raise ArchiveSafetyError()
    for cast in merged:
        check()
        line = cast_txt_line(cast)
        output_bytes += len((line or "").encode("utf-8")) + 1
        if output_bytes + len(cover or b"") > MAX_REPLAY_MERGE_BYTES:
            raise ArchiveSafetyError()
    with archive_output_directory(out_dir, create=True) as directory:
        with directory.stage(MAX_REPLAY_MERGE_BYTES + 65536, check=check) as staged:
            _write_zip(staged, bundle, merged, cover=cover)
            check()
            staged.publish(out.name)
    return {"out": str(out), "total": len(all_casts), "merged": len(merged),
            "skipped": skipped, "files": len(paths)}


def merge_replay_zips(paths, out_dir):
    """合并虚构/用户选择的本地包；拒绝不安全输入，错误不带路径或内容。"""
    try:
        return _merge_replay_zips(paths, out_dir)
    except Exception:
        raise ValueError(_REPLAY_ERROR) from None


def _as_int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def parse_replay_file(path):
    """解析回放包 → dict(casts/bundle/video/rec_meta/zip_dir/cover)，失败返回 None。"""
    tmp = None
    completed = False
    try:
        path = os.fspath(path)
        if path.lower().endswith(".json"):
            bundle = _json(read_file(path, MAX_REPLAY_JSON_BYTES))
            casts = (bundle or {}).get("casts") if isinstance(bundle, dict) else None
            if casts:
                _checked_casts(casts)
                return {"casts": casts, "bundle": bundle}
            return None
        with _archive(path) as z:
            names = z.infos
            if "data.json" not in names:
                return None
            bundle = _json(z.read("data.json", limit=MAX_REPLAY_JSON_BYTES))
            casts = bundle.get("casts") if isinstance(bundle, dict) else None
            if not casts:
                return None
            _checked_casts(casts)
            out = {"casts": casts, "bundle": bundle}
            if "recording_meta.json" in names:
                meta = _json(z.read("recording_meta.json", limit=MAX_REPLAY_JSON_BYTES))
                if not isinstance(meta, dict):
                    raise ArchiveSafetyError()
                out["rec_meta"] = meta
            for name in names:
                if name.lower().startswith("cover."):
                    out["cover"] = _cover(z.read(name, limit=MAX_REPLAY_COVER_BYTES))
                    break
            if "recording.flv" in names:
                with _tmp_lock:
                    if len(_tmp_owners) >= 8:
                        raise ArchiveSafetyError()
                    owner = ArchiveTemporaryDirectory(tempfile.gettempdir())
                    if not owner.open():
                        raise ArchiveSafetyError()
                    tmp = owner.path
                    _tmp_owners[tmp] = owner
                    _tmp_dirs.append(tmp)  # Register before the first fallible copy.
                    _tmp_preparing.add(tmp)
                vpath = os.path.join(tmp, "recording.flv")
                def check_copy():
                    z.check()
                    with _tmp_lock:
                        if tmp in _tmp_cancelled:
                            raise ArchiveSafetyError()
                with owner.writer("recording.flv", MAX_REPLAY_VIDEO_BYTES, check=check_copy) as f:
                    z.copy("recording.flv", f, limit=MAX_REPLAY_VIDEO_BYTES)
                out["video"] = vpath
                out["zip_dir"] = tmp
        with _tmp_lock:
            if tmp is not None and tmp in _tmp_cancelled:
                raise ArchiveSafetyError()
            _tmp_preparing.discard(tmp)
            completed = True
            return out
    except Exception:
        return None
    finally:
        if tmp is not None and not completed:
            with _tmp_lock:
                _tmp_preparing.discard(tmp)
            remove_tmp_dir(tmp)

"""直播回放包读写（L3）：导出、合并、解析 zip/json。不依赖 Qt。"""

from __future__ import annotations

import atexit
import json
import math
import os
import shutil
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from archive_safety import (ArchiveSafetyError, BoundedZip, checked_path, decode_image,
                            identity, read_file, safe_component, unlink_owned)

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

CAST_TXT_TYPES = (
    ("WebcastChatMessage", "弹幕"),
    ("WebcastGiftMessage", "礼物"),
    ("WebcastSocialMessage", "关注"),
    ("WebcastLikeMessage", "点赞"),
    ("WebcastMemberMessage", "进入"),
)

_tmp_dirs: list[str] = []
_tmp_owners: dict[str, tuple[int, int]] = {}


def cleanup_tmp_dirs():
    """清理解析回放包时解压出的临时视频目录。"""
    for path in list(_tmp_dirs):
        remove_tmp_dir(path)


atexit.register(cleanup_tmp_dirs)


def remove_tmp_dir(path):
    """停止回放时立即删除解压目录，并从退出清理列表移除。"""
    path = os.path.abspath(os.fspath(path))
    stamp = _tmp_owners.get(path)
    if stamp is None or path not in _tmp_dirs:
        return
    try:
        if identity(checked_path(path, directory=True)) != stamp:
            return
        shutil.rmtree(path)
    except (OSError, ArchiveSafetyError):
        return
    _tmp_owners.pop(path, None)
    _tmp_dirs.remove(path)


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


def write_replay_zip(out_path, casts, *, room, anchor, title="", like_count=0,
                     cover_bytes=None, video_path=None, rec_meta=None) -> str:
    """写 dycast 全量格式回放包；返回输出路径。"""
    has_video = bool(video_path and os.path.exists(video_path)
                     and os.path.getsize(video_path) > 1024)
    if has_video and not rec_meta:
        rec_meta = {"startTimestamp": casts[0].get("timestamp"), "file": "recording.flv"}
    bundle = {
        "_bundle": True,
        "exportTime": datetime.now().isoformat(),
        "roomId": room,
        "nickname": anchor,
        "avatar": "",
        "cover": "",
        "title": title,
        "likeCount": like_count,
        "casts": casts,
    }
    _write_zip(out_path, bundle, casts, cover=cover_bytes,
               video_path=video_path if has_video else None, rec_meta=rec_meta)
    return str(out_path)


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
    out_dir = checked_path(out_dir, directory=True, missing=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    checked_path(out_dir, directory=True)
    parent_stamp = identity(out_dir)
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
        for part in encoder.iterencode(value):
            check()
            output_bytes += len(part.encode("utf-8"))
            if output_bytes > MAX_REPLAY_MERGE_BYTES:
                raise ArchiveSafetyError()
    for cast in merged:
        check()
        line = cast_txt_line(cast)
        output_bytes += len((line or "").encode("utf-8")) + 1
        if output_bytes + len(cover or b"") > MAX_REPLAY_MERGE_BYTES:
            raise ArchiveSafetyError()
    fd, temp_name = tempfile.mkstemp(prefix=".replay-merge-", suffix=".part", dir=out_dir)
    os.close(fd)
    staged = Path(temp_name)
    stamp = identity(staged)
    try:
        _write_zip(staged, bundle, merged, cover=cover)
        check()
        if identity(checked_path(out_dir, directory=True)) != parent_stamp:
            raise ArchiveSafetyError()
        os.link(staged, out)  # Atomic, fails when any target already exists.
    finally:
        unlink_owned(staged, stamp)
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
                tmp = os.path.abspath(tempfile.mkdtemp(prefix="replay_"))
                _tmp_owners[tmp] = identity(tmp)
                _tmp_dirs.append(tmp)  # Register before the first fallible copy.
                vpath = os.path.join(tmp, "recording.flv")
                with open(vpath, "xb") as f:
                    z.copy("recording.flv", f, limit=MAX_REPLAY_VIDEO_BYTES)
                    f.flush()
                    os.fsync(f.fileno())
                out["video"] = vpath
                out["zip_dir"] = tmp
        completed = True
        return out
    except Exception:
        return None
    finally:
        if tmp is not None and not completed:
            remove_tmp_dir(tmp)

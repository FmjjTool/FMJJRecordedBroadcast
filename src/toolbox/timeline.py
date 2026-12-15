# -*- coding: utf-8 -*-
"""录制时间轴锚点（P1）：把「绝对墙钟」映射到「视频内时间」。

录制时在每个起录/续录/分段起点记一条锚点 `{pts_ms, wall_ms}`，写成
`<视频主干>_时间轴.json`；之后对齐弹幕（每条消息自带 epoch 毫秒）或写时间码时，
按锚点分段线性换算：

    video_ms = anchor.pts_ms + (wall_ms - anchor.wall_ms)

断流重连会新增一条锚点（pts 接 _output_ts_offset），因此停顿期间墙钟在走、
视频时间不走，映射天然正确；不需要单独记 gap 列表。
"""

from __future__ import annotations

import json
import os
import logging
from pathlib import Path
import time
from datetime import datetime
from typing import Optional

SUFFIX = "_时间轴.json"
VERSION = 1


def path_for(video_path) -> str:
    """视频文件 → 同名时间轴文件（`a.ts` → `a_时间轴.json`）。"""
    root, _ = os.path.splitext(str(video_path))
    return root + SUFFIX


def load(video_path) -> Optional[dict]:
    """读时间轴：直接给视频路径或时间轴路径都行；不存在返回 None。"""
    path = str(video_path)
    if not path.endswith(SUFFIX):
        path = path_for(path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("files"):
        return None
    return data


def _atomic_json(path, data):
    """TimelineRecorder is the v1 owner; retain earlier snapshots on replacement.

    Use the existing pinned store, not a shared fixed .tmp name. Unsupported
    directories and unsafe/occupied files fail closed; recording itself continues.
    """
    from .native_media_directory import locked_directory
    from .recording_file_store import recording_directory
    from .recording_stream_output import ensure_recording_directory

    path = Path(os.path.abspath(path))
    payload = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    if len(payload) > 16 * 1024 * 1024:
        raise ValueError("时间轴超过大小限制")
    # Existing ancestors must be opened, not repeatedly passed to OPEN_IF.
    # Creation and the subsequent lifetime pin both reject reparse points.
    ensure_recording_directory(path.parent)
    with locked_directory(path.parent):
        with recording_directory(path.parent, write=True) as store:
            before = store.snapshot(path.name, missing_ok=True)
            store.backup_replace(path.name, payload, expected=before)


def decode_recovery(data: bytes, base: str) -> dict:
    """Validate an old fixed timeline .tmp, without following paths in its JSON."""
    from .sidecar_merge import _decode_bounded

    if type(data) is not bytes or not 0 < len(data) <= 16 * 1024 * 1024:
        raise ValueError("时间轴大小无效")
    value = _decode_bounded(data)
    if (type(value) is not dict or type(value.get("version")) is not int
            or value["version"] != VERSION):
        raise ValueError("时间轴版本无效")
    entries = value.get("files")
    if type(entries) is not list or not 0 < len(entries) <= 10000:
        raise ValueError("时间轴文件清单无效")
    matched, count = False, 0
    for entry in entries:
        if type(entry) is not dict or type(entry.get("file")) is not str:
            raise ValueError("时间轴文件记录无效")
        # Paths are metadata only. They never choose a read/write destination.
        matched |= os.path.normcase(Path(entry["file"]).stem) == os.path.normcase(base)
        anchors = entry.get("anchors")
        if type(anchors) is not list or not anchors:
            raise ValueError("时间轴缺少锚点")
        count += len(anchors)
        if count > 100000:
            raise ValueError("时间轴锚点超过上限")
        for anchor in anchors:
            if (type(anchor) is not dict
                    or type(anchor.get("pts_ms")) is not int
                    or type(anchor.get("wall_ms")) is not int
                    or not 0 <= anchor["pts_ms"] < 2**63
                    or not 0 < anchor["wall_ms"] < 2**63):
                raise ValueError("时间轴锚点无效")
    if not matched:
        raise ValueError("时间轴与文件名不匹配")
    return value


def relocated_payload(data: bytes, source_video, target_video) -> bytes:
    """Rebind only one exact video record; callers retain the original bytes.

    This v1-owner transform does not follow any JSON path. Other segment records
    keep their own identities; an ambiguous or stale association is not guessed.
    """
    source = os.path.normcase(os.path.abspath(os.fspath(source_video)))
    target = os.path.abspath(os.fspath(target_video))
    value = decode_recovery(data, Path(source_video).stem)
    matches = [entry for entry in value["files"]
               if os.path.normcase(entry["file"]) == source]
    if len(matches) != 1:
        raise ValueError("时间轴未唯一匹配来源视频，已保留来源，请核对视频记录")
    if source == os.path.normcase(target):
        return data
    matches[0]["file"] = target
    if (type(value.get("base")) is str
            and os.path.normcase(value["base"]) == os.path.normcase(Path(source_video).stem)):
        value["base"] = Path(target_video).stem
    payload = json.dumps(value, ensure_ascii=False, indent=1).encode("utf-8")
    if len(payload) > 16 * 1024 * 1024:
        raise ValueError("迁移后的时间轴超过大小限制，已保留来源")
    return payload


class TimelineRecorder:
    """一场录制的锚点写入器；每次 add_anchor 尝试保存，失败有日志回执。"""

    def __init__(self, video_path, *, platform="", room="", base=""):
        self.video_path = os.path.abspath(str(video_path))
        self.json_path = path_for(self.video_path)
        self.data = {
            "version": VERSION,
            "platform": platform,
            "room": str(room),
            "base": base or os.path.splitext(os.path.basename(self.video_path))[0],
            "created": int(time.time() * 1000),
            "files": [],
        }

    # ---------- 写入 ----------
    def _entry(self, file_path):
        path = os.path.abspath(str(file_path))
        for item in self.data["files"]:
            if os.path.normcase(item["file"]) == os.path.normcase(path):
                return item
        item = {"file": path, "anchors": []}
        self.data["files"].append(item)
        return item

    def add_anchor(self, file_path, wall_ms, pts_ms=0, *, persist=True):
        """默认立即保存。持有弹幕文件时可暂记分段，释放目录后由录制器调用 save。"""
        entry = self._entry(file_path)
        entry["anchors"].append({"pts_ms": int(pts_ms), "wall_ms": int(wall_ms)})
        entry["anchors"].sort(key=lambda a: a["pts_ms"])
        if persist:
            self.save()

    def save(self):
        try:
            _atomic_json(self.json_path, self.data)
        except (OSError, ValueError) as error:
            # Never interrupt media capture, but do not silently claim persistence.
            if not getattr(self, "_save_failed", False):
                logging.getLogger(__name__).warning(
                    "时间轴保存未确认（%s），请核对正式文件和同目录恢复备份，录制继续",
                    type(error).__name__, exc_info=True)
            self._save_failed = True
            return False
        self._save_failed = False
        return True


# ---------- 换算 ----------
def anchor_wall_ms(tl: dict, file_path=None) -> Optional[int]:
    """第一个锚点的墙钟时间（通常就是首帧时间）。"""
    for entry in tl.get("files") or []:
        if file_path and os.path.normcase(os.path.abspath(str(file_path))) != \
                os.path.normcase(entry.get("file", "")):
            continue
        anchors = entry.get("anchors") or []
        if anchors:
            return int(min(anchors, key=lambda a: a["pts_ms"])["wall_ms"])
    return None


def start_datetime(tl: dict, file_path=None) -> Optional[datetime]:
    wall = anchor_wall_ms(tl, file_path)
    return datetime.fromtimestamp(wall / 1000) if wall else None


def video_ms_for_wall(tl: dict, wall_ms, file_path=None) -> Optional[int]:
    """墙钟 → 该文件内的视频毫秒；没有可用锚点返回 None。"""
    for entry in tl.get("files") or []:
        if file_path and os.path.normcase(os.path.abspath(str(file_path))) != \
                os.path.normcase(entry.get("file", "")):
            continue
        anchors = sorted(entry.get("anchors") or [], key=lambda a: a["pts_ms"])
        if not anchors:
            continue
        chosen = anchors[0]
        for a in anchors:
            if a["wall_ms"] <= wall_ms:
                chosen = a
            else:
                break
        later = [a for a in anchors if a["wall_ms"] > chosen["wall_ms"]]
        elapsed = wall_ms - chosen["wall_ms"]
        if later:
            nxt = min(later, key=lambda a: a["wall_ms"])
            # 两条锚点之间 = 正常播放 + 可能的停顿；最多只推进到下一锚点的 PTS
            return int(chosen["pts_ms"] + min(elapsed, nxt["pts_ms"] - chosen["pts_ms"]))
        return int(chosen["pts_ms"] + elapsed)
    return None


def wall_ms_for_video(tl: dict, video_ms, file_path=None) -> Optional[int]:
    """视频毫秒 → 墙钟（取所在锚点段）。"""
    for entry in tl.get("files") or []:
        if file_path and os.path.normcase(os.path.abspath(str(file_path))) != \
                os.path.normcase(entry.get("file", "")):
            continue
        anchors = sorted(entry.get("anchors") or [], key=lambda a: a["pts_ms"])
        if not anchors:
            continue
        chosen = anchors[0]
        for a in anchors:
            if a["pts_ms"] <= video_ms:
                chosen = a
            else:
                break
        return int(chosen["wall_ms"] + (video_ms - chosen["pts_ms"]))
    return None
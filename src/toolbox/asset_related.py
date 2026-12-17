# -*- coding: utf-8 -*-
"""作品关联采集资料查询（L3，只读，不依赖 Qt）。

按平台 + 作品 ID 找到评论区 / 作品弹幕的归档目录与文件，
供资产详情把同一作品的评论、弹幕集中展示。不创建目录、不读取凭据。
"""

from __future__ import annotations

import os
from pathlib import Path

from toolbox.config_manager import (
    EXPORT_CATEGORIES, export_category_path, get_export_dir_readonly,
)

# 评论 / 弹幕导出目录使用的中文平台名（与评论页、抓取任务保持一致）
_PLATFORM_DIRS = {
    "douyin": "抖音",
    "bili": "B站",
    "bilibili": "B站",
    "weibo": "微博",
    "kuaishou": "快手",
    "acfun": "AcFun",
    "xiaohongshu": "小红书",
}
_COMMENT_SUFFIXES = (".json", ".txt", ".png")
_DANMAKU_SUFFIXES = (".json", ".jsonl", ".xml", ".ass", ".srt", ".txt", ".csv")


def _safe_video_id(value) -> str:
    text = str(value or "").strip()
    if (not text or len(text) > 128 or text in {".", ".."}
            or text.endswith((".", " "))
            or any(ch in text for ch in '\\/:*?"<>|\x00\r\n')
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        return ""
    return text


def _product_dir(category: str, platform, video_id, export_root=None) -> Path | None:
    name = _PLATFORM_DIRS.get(str(platform or "").lower())
    ident = _safe_video_id(video_id)
    if not name or not ident:
        return None
    root = export_category_path(
        category, get_export_dir_readonly() if export_root is None else export_root)
    path = root / name / ident
    try:
        if not path.is_dir():
            return None
        resolved = path.resolve()
        if os.path.commonpath((str(resolved), str(root.resolve()))) != str(root.resolve()):
            return None
        return resolved
    except (OSError, ValueError):
        return None


def _files(path: Path | None, suffixes) -> list[dict]:
    if path is None:
        return []
    out = []
    try:
        with os.scandir(path) as entries:
            for entry in sorted(entries, key=lambda item: item.name.lower()):
                if len(out) >= 200:
                    break
                if not entry.is_file(follow_symlinks=False):
                    continue
                if Path(entry.name).suffix.lower() not in suffixes:
                    continue
                out.append({"name": entry.name,
                            "path": str(path / entry.name)})
    except OSError:
        return []
    return out


def comments_for(platform, video_id, export_root=None, entry_path="") -> dict:
    """评论归档文件：优先资产条目目录内的 {stem}_comments.*，兼容旧评论区目录。"""
    entry = Path(str(entry_path or "")).absolute()
    if entry_path:
        try:
            root = export_category_path(
                "video_data", get_export_dir_readonly() if export_root is None else export_root)
            entry = entry.resolve()
            entry.relative_to(root.resolve())
            if entry.suffix.lower() == ".json" and entry.parent.is_dir():
                stem = entry.stem
                files = []
                for pattern in (f"{stem}_comments*.json", f"{stem}_comments*.txt",
                                f"{stem}_comments*.png"):
                    for target in sorted(entry.parent.glob(pattern),
                                         key=lambda item: item.name.lower()):
                        if target.is_file():
                            files.append({"name": target.name,
                                          "path": str(target)})
                for image_dir in sorted(
                        entry.parent.glob(f"{stem}_comments*_images"),
                        key=lambda item: item.name.lower()):
                    if not image_dir.is_dir():
                        continue
                    with os.scandir(image_dir) as entries:
                        for item in sorted(entries, key=lambda node: node.name.lower()):
                            if item.is_file(follow_symlinks=False) and Path(
                                    item.name).suffix.lower() in {".jpg", ".jpeg",
                                                                  ".png", ".webp",
                                                                  ".gif", ".bmp"}:
                                files.append({"name": item.name,
                                              "path": str(image_dir / item.name)})
                if files:
                    return {"dir": str(entry.parent), "files": files}
        except (OSError, ValueError):
            pass
    path = _product_dir("video_comments", platform, video_id, export_root)
    return {"dir": str(path) if path else "",
            "files": _files(path, _COMMENT_SUFFIXES)}


def danmaku_for(platform, video_id, export_root=None) -> dict:
    """作品弹幕归档文件。"""
    path = _product_dir("video_danmaku", platform, video_id, export_root)
    return {"dir": str(path) if path else "",
            "files": _files(path, _DANMAKU_SUFFIXES)}
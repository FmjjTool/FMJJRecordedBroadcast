# -*- coding: utf-8 -*-
"""作品关联采集资料查询（L3，只读，不依赖 Qt）。

按平台 + 作品 ID 找到评论区 / 作品弹幕的归档目录与文件，
供资产详情把同一作品的评论、弹幕集中展示。不创建目录、不读取凭据。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from toolbox.config_manager import (
    export_category_path, get_export_dir_readonly,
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
_COMMENT_STEM = re.compile(r"(.+)_comments(?:_[1-9][0-9]*)*", re.I)


def comment_source_stem(stem: str) -> str:
    """评论导出的主名，兼容批次和重名序号，只识别完整后缀。"""
    match = _COMMENT_STEM.fullmatch(stem)
    return match[1] if match else ""


def _entry_comments(entry: Path) -> list[dict]:
    from toolbox.asset_scan import (
        _MAX_DIRECTORY_ENTRIES, _scan_directory, _scan_file_info,
    )

    files, count = [], 0

    def children(folder):
        nonlocal count
        names = []
        with os.scandir(folder) as entries:
            for item in entries:
                count += 1
                if count > _MAX_DIRECTORY_ENTRIES:
                    raise ValueError("asset_comments_scan_limit")
                names.append(item.name)
        return sorted(names, key=str.casefold)

    def add(path):
        if _scan_file_info(path) is not None:
            files.append({"name": path.name, "path": str(path)})

    # 文件名可能含 [视频] 等 glob 元字符，按字面主名匹配。
    # 只枚举已锁定的真实目录，配图同样拒绝链接和硬链接。
    with _scan_directory(entry.parent):
        if _scan_file_info(entry) is None:
            return []
        stem = entry.stem.casefold()
        for name in children(entry.parent):
            target = entry.parent / name
            if (target.suffix.lower() in _COMMENT_SUFFIXES
                    and comment_source_stem(target.stem).casefold() == stem):
                add(target)
            elif (name.lower().endswith("_images")
                    and comment_source_stem(name[:-7]).casefold() == stem):
                with _scan_directory(target):
                    for image in children(target):
                        path = target / image
                        if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
                            add(path)
    return files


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
            entry.relative_to(root.resolve())
            if entry.suffix.lower() == ".json" and entry.parent.is_dir():
                files = _entry_comments(entry)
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

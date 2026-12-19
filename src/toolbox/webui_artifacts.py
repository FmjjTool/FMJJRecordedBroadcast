"""WebUI 采集工具（只读）：浏览四个子页导出的本地产物。

只读目录与文件；抓取 / 导出仍在桌面端。文件操作限制在各自的导出根目录内。
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from toolbox.config_manager import (
    export_category_path, get_export_dir_readonly, get_export_subdir_path,
)
from toolbox.output_privacy import json_bytes, public_payload

_KINDS = {
    "comments": ("视频评论区", "评论区"),
    "bili": ("B站资源", "B站资源"),
    "wechat": ("公众号解析", "公众号文章"),
    "emoji": ("抖音表情包", "抖音表情包"),
    "taobao": ("淘宝商品", "淘宝商品"),
    "douyin_shop": ("抖音商城", "抖音商品"),
    "bili_shop": ("B站小店", "B站小店"),
    "xianyu": ("闲鱼商品", "闲鱼商品"),
}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_MAX_PREVIEW = 20 * 1024 * 1024
_MAX_ARTIFACT_DOWNLOAD = 2 * 1024 * 1024 * 1024
MAX_SCAN_ENTRIES = 20000
MAX_SCAN_DEPTH = 32
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_SHOPPING = {"taobao", "douyin_shop", "bili_shop", "xianyu"}
_CATEGORY_BY_KIND = {
    "bili": "bili_resource",
    "taobao": "taobao_shop",
    "douyin_shop": "douyin_shop",
    "bili_shop": "bili_shop",
    "xianyu": "xianyu_shop",
}


def _public_output(value):
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError() from None


def kind_names() -> list[dict]:
    return _public_output([{"key": key, "name": value[0], "folder": value[1]}
                           for key, value in _KINDS.items()])


def _root(kind: str) -> Path:
    if kind in _CATEGORY_BY_KIND:
        export = Path(get_export_dir_readonly())
        path = export_category_path(_CATEGORY_BY_KIND[kind], export)
        if kind in _SHOPPING:
            from toolbox.shopping_archive import inside
            return inside(path, export)
        return path
    if kind == "comments":
        return Path(get_export_subdir_path("video_comments"))
    if kind == "wechat":
        return Path(get_export_subdir_path("wechat"))
    if kind == "emoji":
        return Path(get_export_subdir_path("douyin_emoji"))
    raise ValueError("未知产物类型")


def _is_link_path(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        raise ValueError("产物目录无法安全读取") from None
    return (path.is_symlink()
            or bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
            or bool(getattr(path, "is_junction", lambda: False)()))


def _safe_root(kind: str) -> Path:
    """Resolve an artifact root only after rejecting linked components."""
    raw = Path(os.path.abspath(_root(kind)))
    current = Path(raw.anchor) if raw.anchor else Path()
    relative = raw.relative_to(current) if raw.anchor else raw
    for part in relative.parts:
        current = current / part
        if _is_link_path(current):
            raise ValueError("产物目录不能使用链接或目录联接")
    return raw.resolve()


def _file_row(path: Path, root: Path) -> dict:
    try:
        info = path.lstat()
    except OSError:
        return {}
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
        return {}
    return {
        "name": path.name,
        "rel": path.relative_to(root).as_posix(),
        "size": int(info.st_size),
        "mtime": info.st_mtime,
        "is_image": path.suffix.lower() in _IMAGE_EXTS,
    }


class _ScanBudget:
    def __init__(self, maximum: int | None = None):
        self.maximum = MAX_SCAN_ENTRIES if maximum is None else maximum
        self.visited = 0

    def entries(self, folder: Path):
        entries = []
        try:
            with os.scandir(folder) as iterator:
                for entry in iterator:
                    self.visited += 1
                    if self.visited > self.maximum:
                        raise ValueError("产物目录超过安全扫描范围")
                    entries.append(entry)
        except ValueError:
            raise
        except OSError:
            raise ValueError("产物目录无法安全读取") from None
        return sorted(entries, key=lambda item: item.name)


def _linked_entry(entry) -> bool:
    try:
        if entry.is_symlink():
            return True
        info = entry.stat(follow_symlinks=False)
        return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
    except OSError:
        raise ValueError("产物目录在扫描时发生变化") from None


def _reject_link_components(path: Path, root: Path) -> None:
    try:
        relative = path.relative_to(root)
        current = root
        for part in relative.parts:
            current = current / part
            info = current.lstat()
            if (current.is_symlink()
                    or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT):
                raise ValueError("不支持链接文件或目录")
    except ValueError:
        raise
    except OSError:
        raise ValueError("文件不存在或无法安全读取") from None


def _walk_files(folder: Path, root: Path, limit: int, *, shopping=False,
                budget: _ScanBudget | None = None) -> list[dict]:
    budget = budget or _ScanBudget()
    if shopping:
        return _shopping_files(folder, root, limit, budget=budget)
    files = []
    pending = [(folder, 0)]
    while pending:
        current, depth = pending.pop()
        if depth >= MAX_SCAN_DEPTH:
            # Refuse rather than silently omit any entry at the depth boundary.
            if budget.entries(current):
                raise ValueError("产物目录超过安全扫描范围")
            continue
        entries = budget.entries(current)
        directories = []
        for entry in entries:
            if _linked_entry(entry):
                continue
            path = Path(entry.path)
            try:
                if entry.is_dir(follow_symlinks=False):
                    directories.append(path)
                elif entry.is_file(follow_symlinks=False):
                    row = _file_row(path, root)
                    if row:
                        files.append(row)
                        if len(files) >= limit:
                            return files
            except OSError:
                raise ValueError("产物目录在扫描时发生变化") from None
        pending.extend((path, depth + 1) for path in reversed(directories))
    return files


def _shopping_files(folder: Path, root: Path, limit: int, *,
                    budget: _ScanBudget) -> list[dict]:
    """Prune private/linked directories before descending, with a hard bound."""
    from toolbox.shopping_archive import inside
    files, pending = [], [(folder, 0)]
    while pending:
        current, depth = pending.pop()
        current = inside(current, root)
        entries = budget.entries(current)
        for entry in entries:
            if entry.name.startswith(".") or _linked_entry(entry):
                continue
            path = Path(entry.path)
            try:
                inside(path, root)
            except ValueError:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth + 1 >= MAX_SCAN_DEPTH:
                        raise ValueError("产物目录超过安全扫描范围")
                    pending.append((path, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    row = _file_row(path, root)
                    if row:
                        files.append(row)
                        if len(files) >= limit:
                            return files
            except OSError:
                raise ValueError("产物目录在扫描时发生变化") from None
    return sorted(files, key=lambda item: item["rel"])


def list_artifacts(kind: str, group_limit: int = 200,
                   file_limit: int = 200) -> dict:
    kind = str(kind or "").strip()
    if kind not in _KINDS:
        raise ValueError("未知产物类型")
    root = _safe_root(kind)
    group_limit = max(1, min(500, int(group_limit)))
    file_limit = max(1, min(1000, int(file_limit)))
    budget = _ScanBudget()
    label = _KINDS[kind][1]
    if not root.is_dir():
        return _public_output({"kind": kind, "label": label, "groups": [], "total": 0,
                               "note": ("尚未保存闲鱼商品；搜索或解析后勾选商品，再点「入库并下载」。"
                                        if kind == "xianyu" else
                                        f"暂无产物目录（{root.name}）。桌面端导出后刷新。")})
    groups = []
    if kind == "comments":
        for platform_entry in budget.entries(root):
            if _linked_entry(platform_entry) or not platform_entry.is_dir(follow_symlinks=False):
                continue
            platform_dir = Path(platform_entry.path)
            for video_entry in budget.entries(platform_dir):
                if _linked_entry(video_entry) or not video_entry.is_dir(follow_symlinks=False):
                    continue
                video_dir = Path(video_entry.path)
                files = _walk_files(video_dir, root, file_limit, budget=budget)
                groups.append({
                    "name": f"{platform_dir.name} / {video_dir.name}",
                    "rel": f"{platform_dir.name}/{video_dir.name}",
                    "files": files,
                    "total": len(files),
                    "images": sum(1 for item in files if item["is_image"]),
                })
                if len(groups) >= group_limit:
                    break
            if len(groups) >= group_limit:
                break
    else:
        root_entries = budget.entries(root)
        root_files = []
        for entry in root_entries:
            if _linked_entry(entry) or not entry.is_file(follow_symlinks=False):
                continue
            if kind in _SHOPPING and (entry.name.startswith(".") or entry.name == "_backups"):
                continue
            row = _file_row(Path(entry.path), root)
            if row:
                root_files.append(row)
        if root_files:
            groups.append({"name": "根目录", "rel": "",
                           "files": root_files[:file_limit],
                           "total": len(root_files),
                           "images": sum(1 for item in root_files
                                         if item["is_image"])})
        for entry in root_entries:
            if _linked_entry(entry) or not entry.is_dir(follow_symlinks=False):
                continue
            folder = Path(entry.path)
            if kind in _SHOPPING:
                if folder.name.startswith(".") or folder.name == "_backups":
                    continue
                from toolbox.shopping_archive import inside
                try:
                    inside(folder, root)
                except ValueError:
                    continue
            files = _walk_files(folder, root, file_limit,
                                shopping=kind in _SHOPPING, budget=budget)
            groups.append({
                "name": folder.name,
                "rel": folder.name,
                "files": files,
                "total": len(files),
                "images": sum(1 for item in files if item["is_image"]),
            })
            if len(groups) >= group_limit:
                break
    return _public_output({
        "kind": kind, "label": label, "groups": groups,
        "total": sum(group["total"] for group in groups),
        "note": ("本地闲鱼商品资料与图片。" if kind == "xianyu"
                 else "只读浏览；抓取与导出仍在桌面端。"),
    })


def resolve_file(kind: str, rel: str, *, preview: bool = False) -> Path:
    kind = str(kind or "").strip()
    rel = str(rel or "").strip()
    if kind not in _KINDS:
        raise ValueError("未知产物类型")
    if not rel:
        raise ValueError("缺少文件路径")
    root = _safe_root(kind)
    if kind in _SHOPPING:
        from toolbox.shopping_archive import inside
        if any(part.startswith(".") for part in Path(rel).parts):
            raise ValueError("不支持下载内部归档文件")
        inside(root / rel, root)
    candidate = root / rel
    _reject_link_components(candidate, root)
    target = candidate.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("文件不在产物目录内") from exc
    if not target.is_file():
        raise ValueError("文件不存在")
    if preview:
        if target.suffix.lower() not in _IMAGE_EXTS:
            raise ValueError("只支持预览图片")
        try:
            if target.stat().st_size > _MAX_PREVIEW:
                raise ValueError("图片超过 20MB，请下载查看")
        except OSError as exc:
            raise ValueError("文件读取失败") from exc
    return target


def _opened_file(kind: str, rel: str, *, preview: bool = False):
    path = resolve_file(kind, rel, preview=preview)
    root = _safe_root(kind)
    try:
        _reject_link_components(path, root)
        path.resolve(strict=True).relative_to(root)
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode)
                or getattr(before, "st_file_attributes", 0) & _REPARSE_POINT
                or before.st_nlink != 1):
            raise ValueError("文件无法安全读取")
        maximum = _MAX_PREVIEW if preview else _MAX_ARTIFACT_DOWNLOAD
        if before.st_size < 0 or before.st_size > maximum:
            raise ValueError("文件超过安全读取限制")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            handle = os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise
        try:
            opened = os.fstat(handle.fileno())
            identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            opened_identity = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            if (opened_identity != identity or not stat.S_ISREG(opened.st_mode)
                    or getattr(opened, "st_file_attributes", 0) & _REPARSE_POINT
                    or opened.st_nlink != 1):
                raise ValueError("文件在打开时发生变化")
            try:
                _reject_link_components(path, root)
                path.resolve(strict=True).relative_to(root)
                current = path.lstat()
                current_identity = (current.st_dev, current.st_ino, current.st_size,
                                    current.st_mtime_ns)
            except (OSError, ValueError):
                raise ValueError("文件在打开时发生变化") from None
            if current_identity != identity:
                raise ValueError("文件在打开时发生变化")
        except BaseException:
            handle.close()
            raise
        return handle, identity
    except ValueError:
        raise
    except (OSError, TypeError):
        raise ValueError("文件无法安全读取") from None


def read_preview(kind: str, rel: str) -> bytes:
    handle, identity = _opened_file(kind, rel, preview=True)
    try:
        data = handle.read(_MAX_PREVIEW + 1)
        opened = os.fstat(handle.fileno())
        current = (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
        if len(data) > _MAX_PREVIEW or current != identity or len(data) != identity[2]:
            raise ValueError("图片读取期间发生变化")
        return data
    finally:
        handle.close()


def open_download(kind: str, rel: str):
    return _opened_file(kind, rel, preview=False)

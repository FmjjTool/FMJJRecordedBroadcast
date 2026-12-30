"""Lazy, read-only inventory of saved download results (L3).

Indexes names and attributes only. Selected groups reuse the supervised readers;
no business owner, repository code, configuration or network is initialised.
Protected/runtime files are counted as exclusions, never parsed.
"""
from __future__ import annotations

import base64
import heapq
import os
from pathlib import Path
import re
import time

_MAX_ENTRIES = 200000
_MAX_GROUPS = 4096
_MAX_DEPTH = 16
_MAX_SECONDS = 30
_SKIP_DIRS = {"config", "logs", "log", "日志", "调试", "debug", "cache", "缓存",
              "backup", "backups", "备份", "备份文件", "pycache", "node_modules",
              "src", "scripts", "tools", "tests", "dist", "build", "vendor",
              "browser", "profiles", "user data", "localstorage", "sessionstorage"}
_SKIP_FILES = {"config.json", "settings.json", "package.json", "package-lock.json",
               "tsconfig.json", "manifest.json", "project.config.json", "project.private.config.json"}
_SKIP_SUFFIXES = {".log", ".lock", ".bak", ".old", ".tmp", ".py", ".pyc", ".js", ".ts", ".mjs", ".cjs",
                  ".jsx", ".tsx", ".vue", ".css", ".scss", ".qss", ".exe", ".dll",
                  ".ps1", ".bat", ".cmd", ".sh", ".pem", ".key", ".pfx", ".p12", ".env",
                  ".ini", ".cfg", ".toml", ".yml", ".yaml", ".wxml", ".wxss", ".wxs", ".map"}
_BACKUP = re.compile(
    r"(?:[.]bak(?:[.-]|$)|[.]fmjj-recovery-|[.]pre-|[.]backup(?:[.-]|$)"
    r"|[.]before-\d{8}-\d{6}(?:[.-]|$)|(?:-wal|-shm|-journal)$)", re.I)
_FORMATS = {".json": "JSON", ".jsonl": "JSONL", ".ndjson": "JSONL", ".jsonlines": "JSONL",
            **{ext: "Excel" for ext in (".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".ods")},
            **{ext: "数据库" for ext in (".db", ".sqlite", ".sqlite3", ".db3")}}


def _invalid_component(part):
    from . import readers
    return (not part or part in {".", ".."} or part != part.rstrip(" .")
            or any(ord(char) < 32 or char in ':<>\"|?*' for char in part)
            or part.split(".", 1)[0].upper() in readers._DEVICES)


def _classification(relative):
    """Shared by enumeration and direct batch validation; never trust a UI batch."""
    from . import sources as owner
    from . import readers
    parts = relative.parts
    if (not parts or relative.is_absolute() or len(parts) > _MAX_DEPTH + 1
            or any(_invalid_component(part) or part.startswith((".", "~$"))
                   or owner._SECRET_NAME.search(part) or readers._sensitive_component(part)
                   for part in parts)):
        return None
    if _skip_directory(parts[:-1]):
        return None
    name, suffix = parts[-1].casefold(), relative.suffix.lower()
    if (name in _SKIP_FILES or suffix in _SKIP_SUFFIXES or _BACKUP.search(name)
            or owner._EXPORT_TEMP_NAME.fullmatch(name)):
        return None
    # Local site roots contain application repositories. Only the known generated
    # business-data directories enter parsing, never arbitrary repository JSON.
    if parts[0] == "本地资料站":
        if not any(part.casefold() in {"data", "exports", "content", "数据", "导出"} for part in parts[2:-1]):
            return None
    family = _FORMATS.get(suffix, suffix[1:].upper() or "文件属性")
    folders = parts[:-1]
    return " / ".join((*folders, family))


def _skip_directory(parts):
    from . import sources as owner
    from . import readers
    return any(part.startswith(".") or owner._SECRET_NAME.search(part)
               or readers._sensitive_component(part)
               or _BACKUP.search(part)
               or part.casefold().strip("_") in _SKIP_DIRS for part in parts)


def _identifier(kind, value):
    return "download_files/" + kind + ":" + base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def locate_folder(dataset_id):
    """A saved source ID locates its parent without scanning unrelated folders."""
    from . import sources as owner
    if not dataset_id:
        return ""
    try:
        _sid, encoded, *_tail = dataset_id.split("/")
        kind, encoded = encoded.split(":", 1)
        if _sid != "download_files" or kind not in {"d", "g"} or len(encoded) > 5500:
            raise ValueError
        text = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode("utf-8")
        return text if kind == "d" else "/".join(text.split(" / ")[:-1])
    except (ValueError, TypeError, UnicodeError):
        raise owner.SourceError("保存方案的来源位置无效，请重新选择 download 分组") from None


def index(root, cancel=None, progress=None, *, folder="", sample_limit=3, sample_offset=0):
    from . import sources as owner
    if (type(sample_limit) is not int or sample_limit not in {3, 5}
            or type(sample_offset) is not int or not 0 <= sample_offset <= 10000):
        raise owner.SourceError("参考窗口无效，请重新读取目录")
    candidates = min(owner._EXPORT_BATCH_FILES, sample_offset + sample_limit + 1)
    root = owner._safe(root, root)
    if not root.is_dir():
        return []
    relative_folder = Path(folder) if folder else Path()
    if (relative_folder.is_absolute() or ".." in relative_folder.parts
            or _skip_directory(relative_folder.parts) or len(relative_folder.parts) > _MAX_DEPTH
            or any(_invalid_component(part) for part in relative_folder.parts)):
        raise owner.SourceError("目录位置不属于可读取的业务范围")
    directory = owner._safe(root / relative_folder, root)
    if not directory.is_dir():
        raise owner.SourceError("业务目录已不存在，请重读 download 目录")
    groups, excluded, directories = {}, 0, []
    started, entries = time.monotonic(), 0
    with os.scandir(directory) as handle:
        for entry in handle:
            owner._check(cancel)
            entries += 1
            if entries > _MAX_ENTRIES or time.monotonic() - started > _MAX_SECONDS:
                raise owner.SourceError("download 目录检查达到资源上限，未返回不完整目录；请选择具体功能来源")
            if entries % 500 == 0:
                owner._notify(progress, f"正在检查 download 目录：{entries} 项，尚未解析业务内容")
            path = Path(entry.path)
            parts = path.relative_to(root).parts
            if (_skip_directory(parts[:-1]) or entry.name.startswith((".", "~$"))
                    or _BACKUP.search(entry.name)):
                excluded += 1
                continue
            if owner._linked(path):
                # A link is an explicit failure, even if other files were valid.
                raise owner.SourceError("download 目录包含链接，未展开；请使用具体功能来源检查保存位置")
            if entry.is_dir(follow_symlinks=False):
                if _skip_directory(parts):
                    excluded += 1
                elif len(parts) > _MAX_DEPTH:
                    raise owner.SourceError("download 业务目录层级超过安全上限，未返回不完整目录")
                else:
                    directories.append(path.relative_to(root).as_posix())
                    if len(groups) + len(directories) > _MAX_GROUPS:
                        raise owner.SourceError("download 来源分组超过安全上限，请选择具体功能来源")
                continue
            group = _classification(path.relative_to(root))
            if not entry.is_file(follow_symlinks=False) or group is None:
                excluded += 1
                continue
            # Windows DirEntry.stat can report st_nlink=0; use a fresh path
            # stat for identity/link validation rather than its cached data.
            info = path.lstat()
            if info.st_nlink != 1:
                raise owner.SourceError("download 业务文件包含硬链接，未读取")
            slot = groups.setdefault(group, {"count": 0, "samples": []})
            if len(groups) + len(directories) > _MAX_GROUPS:
                raise owner.SourceError("download 来源分组超过安全上限，请选择具体功能来源")
            slot["count"] += 1
            value = (info.st_mtime_ns, path.relative_to(root).as_posix())
            heapq.heappush(slot["samples"], value)
            if len(slot["samples"]) > candidates:
                heapq.heappop(slot["samples"])
    result = []
    for relative in sorted(directories, key=str.casefold):
        batch = {"group": relative, "index": 1, "files": [], "folder": relative}
        batch["selection"] = owner._export_selection(batch)
        data = owner._dataset("download_files", relative, status="deferred",
                              message="选择后检查下一层目录；尚未读取文件内容")
        data.update(id=_identifier("d", relative), batch=batch, file_count=0,
                    reference_only=True, navigation_path=relative.split("/")[:-1],
                    display_name=relative.split("/")[-1] + " / 打开目录")
        result.append(data)
    for group, slot in sorted(groups.items()):
        names = [name for _mtime, name in sorted(slot["samples"], reverse=True)]
        batch = {"group": group, "index": 1, "files": names, "total_file_count": slot["count"]}
        batch["selection"] = owner._export_selection(batch)
        data = owner._dataset("download_files", group, status="deferred",
                              message=f"已发现 {slot['count']} 文件；选择后每类业务记录合计最多 {sample_limit} 条完整参考")
        data.update(id=_identifier("g", group), batch=batch, file_count=len(names), total_file_count=slot["count"],
                    reference_only=True, navigation_path=group.split(" / "), display_name=f"参考样本（最多 {sample_limit} 条）")
        result.append(data)
    if excluded:
        data = owner._dataset("download_files", f"{folder}/目录排除说明", status="skipped",
                              message=f"已排除 {excluded} 个运行、受保护或程序目录项（目录不继续展开）；备份、日志、配置和程序源码不作为匹配数据")
        data.update(navigation_path=list(relative_folder.parts), display_name="目录排除说明")
        result.append(data)
    return result


def open_folder(root, batch, cancel=None, progress=None, *, sample_limit=3, sample_offset=0):
    from . import sources as owner
    if (not isinstance(batch, dict) or set(batch) != {"group", "index", "files", "selection", "folder"}
            or type(batch["index"]) is not int or batch["index"] != 1
            or batch["files"] != [] or not isinstance(batch["folder"], str)
            or not 1 <= len(batch["folder"]) <= 4096 or batch["group"] != batch["folder"]
            or batch["selection"] != owner._export_selection(batch)):
        raise owner.SourceError("目录选择无效，请重读 download 目录")
    return index(root, cancel, progress, folder=batch["folder"], sample_limit=sample_limit, sample_offset=sample_offset)


def inputs(root, batch, cancel=None):
    from . import sources as owner
    from . import readers
    if (not isinstance(batch, dict) or set(batch) not in (
            {"group", "index", "files", "selection"},
            {"group", "index", "files", "selection", "total_file_count"})
            or type(batch["index"]) is not int or batch["index"] != 1
            or not isinstance(batch["group"], str) or len(batch["group"]) > 4096
            or not isinstance(batch["files"], list) or not 1 <= len(batch["files"]) <= owner._EXPORT_BATCH_FILES
            or any(not isinstance(name, str) or not name or len(name) > 4096 for name in batch["files"])
            or batch["selection"] != owner._export_selection(batch)):
        raise owner.SourceError("目录参考分组无效，请重读来源目录")
    if "total_file_count" in batch and (type(batch["total_file_count"]) is not int
            or not len(batch["files"]) <= batch["total_file_count"] <= _MAX_ENTRIES):
        raise owner.SourceError("参考候选总数无效，请重读来源目录")
    result, seen = [], set()
    for name in batch["files"]:
        owner._check(cancel)
        relative = Path(name)
        if relative.as_posix() != name or _classification(relative) != batch["group"]:
            raise owner.SourceError("参考文件超出所选业务分组，未读取")
        path = owner._safe(root / relative, root)
        key = str(path).casefold()
        if key in seen or not path.is_file() or path.stat().st_nlink != 1:
            raise owner.SourceError("参考文件已变化、重复或包含硬链接，请重读来源目录")
        seen.add(key)
        item = owner._Input(path, root, group=batch["group"])
        structured = (
            readers._DOCUMENTS | readers._EXCEL | readers._DATABASE | readers._OTHER_ARCHIVES
            | set(owner._EXPORT_SUFFIXES) | owner._IMAGES | {".zip", ".tcdoc", ".bcc", ".doc", ".xls", ".ods"})
        item.attributes_only = path.suffix.lower() in owner._MEDIA or path.suffix.lower() not in structured
        if relative.parts[0] == "本地资料站" and path.suffix.lower() in readers._DATABASE:
            # Site databases may mix business rows and login tables. Without a
            # registered business-table whitelist, never copy or parse the DB.
            item.attributes_only = True
        if path.name == "账号历史.db":
            item.tables = ("records", "record_extra", "live_records")
            item.allow_missing_tables = True
        elif path.name == "chat_export.db":
            item.tables = ("conversations", "messages")
        elif path.name == "访问统计.db":
            item.tables = ("snapshots",)
        result.append(item)
    if "total_file_count" in batch:
        return owner._ReferenceInputs(result, total=batch["total_file_count"],
                                      unread_groups=(batch["group"],) if batch["total_file_count"] > len(result) else ())
    return result

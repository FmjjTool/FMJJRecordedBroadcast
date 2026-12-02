"""WebUI 批量改名：扫描文件夹、按规则生成预览、执行改名。

规则引擎与桌面共用 `toolbox.rename_rules`；执行前需二次确认。
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path

from toolbox.rename_rules import apply_rules, join_name, split_name

_MAX_FILES = 2000
_EXT_GROUPS = {
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"),
    "video": (".mp4", ".flv", ".mkv", ".avi", ".mov", ".ts", ".webm"),
    "audio": (".mp3", ".flac", ".wav", ".aac", ".m4a", ".ogg"),
    "subtitle": (".srt", ".ass", ".vtt", ".lrc"),
    "doc": (".txt", ".md", ".doc", ".docx", ".pdf", ".xlsx"),
}
_ILLEGAL_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                   *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


def _name_error(name: str) -> str:
    from toolbox.media_file_guard import valid_name

    return "" if valid_name(name) and not any(ord(ch) == 127 for ch in name) else "文件名格式无效"


# 表单字段表：前端控件、L2 透传、L3 配置三处都从这里读，新增参数只改这一处。
FIELDS: dict[str, dict] = {
    "recursive": {"type": "bool", "default": False},
    "filter": {"type": "enum", "default": "all", "allow": ("all", *_EXT_GROUPS)},
    "dir_rename": {"type": "bool", "default": False},
    "template": {"type": "str", "default": ""},
    "prefix": {"type": "str", "default": ""},
    "suffix": {"type": "str", "default": ""},
    "find": {"type": "str", "default": ""},
    "to": {"type": "str", "default": ""},
    "regex": {"type": "bool", "default": False},
    "replace_all": {"type": "bool", "default": True},
    "replace_case": {"type": "bool", "default": False},
    "case": {"type": "enum", "default": "",
             "allow": ("", "upper", "lower", "capital")},
    "convert": {"type": "enum", "default": "",
                "allow": ("", "full2half", "half2full")},
    "ext_case": {"type": "enum", "default": "",
                 "allow": ("", "upper", "lower", "delete")},
    "new_ext": {"type": "str", "default": ""},
    "pos_text": {"type": "str", "default": ""},
    "pos_idx": {"type": "int", "default": 0, "min": 0},
    "from_right": {"type": "bool", "default": False},
    "kw": {"type": "str", "default": ""},
    "kw_text": {"type": "str", "default": ""},
    "kw_after": {"type": "bool", "default": True},
    "del_types": {"type": "strlist", "default": [],
                  "allow": ("space", "digit", "lower", "upper",
                            "chinese", "special")},
    "del_pos": {"type": "int", "default": 0, "min": 0},
    "del_cnt": {"type": "int", "default": 0, "min": 0},
    "del_from_right": {"type": "bool", "default": False},
    "del_kw": {"type": "str", "default": ""},
    "del_kw_cnt": {"type": "int", "default": 0, "min": 0},
    "del_dir": {"type": "enum", "default": "right", "allow": ("right", "left")},
    "del_incl": {"type": "bool", "default": False},
    "numbering": {"type": "bool", "default": False},
    "num_mode": {"type": "enum", "default": "suffix", "allow": ("suffix", "prefix")},
    "step": {"type": "int", "default": 1, "min": 1, "max": 1000000},
    "random": {"type": "bool", "default": False},
    "start": {"type": "int", "default": 1, "min": 0},
    "width": {"type": "int", "default": 2, "min": 1, "max": 6},
    "textmode": {"type": "str", "default": ""},
    "ignore_ext": {"type": "bool", "default": True},
    "conflict": {"type": "bool", "default": True},
}


def normalize(options: dict | None) -> dict:
    """Exact JSON form values; absent values use defaults, invalid values reject.

    Browser number inputs submit decimal strings. No truthiness conversion,
    clamping or dropping unknown keys is permitted at the execution boundary.
    Regex compilation intentionally happens only in the isolated worker.
    """
    if options is None:
        options = {}
    if type(options) is not dict or set(options) - set(FIELDS):
        raise ValueError("批量改名选项格式无效")
    out: dict = {}
    for name, spec in FIELDS.items():
        raw = options.get(name)
        kind = spec["type"]
        if raw is None:
            raw = list(spec["default"]) if kind == "strlist" else spec["default"]
        if kind == "bool":
            if type(raw) is not bool:
                raise ValueError("批量改名开关格式无效")
            out[name] = raw
        elif kind == "int":
            if type(raw) is str and re.fullmatch(r"[0-9]{1,10}", raw):
                raw = int(raw)
            if (type(raw) is not int or not spec.get("min", 0) <= raw <= spec.get("max", 1000000000)):
                raise ValueError("批量改名数字超出范围")
            value = raw
            out[name] = value
        elif kind == "enum":
            if type(raw) is not str or raw not in spec["allow"]:
                raise ValueError("批量改名选项值无效")
            out[name] = raw
        elif kind == "strlist":
            if (type(raw) is not list or len(raw) > len(spec["allow"])
                    or any(type(item) is not str or item not in spec["allow"] for item in raw)
                    or len(set(raw)) != len(raw)):
                raise ValueError("批量改名删除类型格式无效")
            out[name] = list(raw)
        else:
            limit = 1024 * 1024 if name == "textmode" else 4096
            if (type(raw) is not str or len(raw) > limit or "\x00" in raw
                    or any(0xD800 <= ord(char) <= 0xDFFF for char in raw)
                    or len(raw.encode("utf8")) > limit):
                raise ValueError("批量改名文本格式或大小无效")
            out[name] = raw
    return out


def _cfg_from_options(options: dict) -> dict:
    value = normalize(options)
    return {
        "whole": {"case": value["case"],
                  "num": "random" if value["random"] else "",
                  "convert": value["convert"],
                  "ext_case": value["ext_case"],
                  "new_ext": value["new_ext"].strip()},
        "replace": {"find": value["find"], "to": value["to"],
                    "all": value["replace_all"], "case": value["replace_case"], "regex": value["regex"]},
        "add": {"prefix": value["prefix"], "suffix": value["suffix"],
                "pos_idx": value["pos_idx"] if value["pos_text"] else 0,
                "pos_text": value["pos_text"],
                "from_right": value["from_right"],
                "kw": value["kw"], "kw_text": value["kw_text"],
                "kw_after": value["kw_after"]},
        "del": {"types": value["del_types"],
                "pos": value["del_pos"], "cnt": value["del_cnt"],
                "from_right": value["del_from_right"],
                "kw": value["del_kw"], "kw_cnt": value["del_kw_cnt"],
                "dir_right": value["del_dir"] != "left",
                "incl_kw": value["del_incl"]},
        "num": {"on": value["numbering"], "mode": value["num_mode"],
                "start": value["start"], "step": value["step"],
                "width": value["width"]},
        "template": value["template"],
        "options": {"ignore_ext": value["ignore_ext"],
                    "conflict": value["conflict"]},
    }


def _scan(path: str, recursive: bool, filter_key: str,
          include_dirs: bool = False) -> tuple[list[tuple[Path, str]], bool]:
    """扫描待处理项，返回 [(路径, "file" | "dir")] 与是否被截断。"""
    root = Path(str(path or "").strip())
    if not path or not root.is_dir():
        raise ValueError("文件夹不存在或不可访问")
    allowed = _EXT_GROUPS.get(filter_key)
    found: list[tuple[Path, str]] = []
    dirs: list[tuple[Path, str]] = []
    truncated = False
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            if include_dirs:
                for name in dirnames:
                    dirs.append((Path(dirpath) / name, "dir"))
            for name in sorted(filenames):
                candidate = Path(dirpath) / name
                if allowed and candidate.suffix.lower() not in allowed:
                    continue
                found.append((candidate, "file"))
                if len(found) + len(dirs) >= _MAX_FILES:
                    truncated = True
                    return found + dirs, truncated
    else:
        for candidate in sorted(root.iterdir()):
            if candidate.is_dir():
                if include_dirs:
                    dirs.append((candidate, "dir"))
                continue
            if allowed and candidate.suffix.lower() not in allowed:
                continue
            found.append((candidate, "file"))
            if len(found) + len(dirs) >= _MAX_FILES:
                truncated = True
                return found + dirs, truncated
    return found + dirs, truncated


def preview(path: str, options: dict | None = None, *,
            isolated=None, cancel=None) -> dict:
    from toolbox.webui_preview_operations import call_preview
    from toolbox.batch_rename_plans import bind_preview, preview_slot

    options = normalize(options)
    with preview_slot():
        result = call_preview("rename_batch_preview", {"path": path, "options": options},
                              isolated=isolated, cancel=cancel)
        return bind_preview(path, options, result, cancel=cancel)


def _preview_local(path: str, options: dict | None = None) -> dict:
    from toolbox.batch_rename_plans import capture

    options = normalize(options)
    recursive, filter_key = options["recursive"], options["filter"]
    observed = capture(path, options)
    root = Path(observed["root"])
    files = [(root.joinpath(*rel.split("/")), observed["entries"][rel]["kind"])
             for rel in observed["selection"]]
    truncated = False
    cfg = _cfg_from_options(options)
    # This private function is invoked by the fixed read-only worker operation.
    # Validate pattern AND replacement before the canonical engine's legacy
    # re.error fallback. No caller-controlled regex runs in the parent.
    if cfg["replace"]["regex"] and cfg["replace"]["find"]:
        pattern = cfg["replace"]["find"]
        try:
            compiled = re.compile(pattern, 0 if cfg["replace"]["case"] else re.IGNORECASE)
            compiled.sub(cfg["replace"]["to"], "", count=1)
        except (re.error, IndexError, OverflowError):
            raise ValueError("正则表达式或替换引用无效") from None
        cfg["replace"]["find"] = compiled
    dir_cfg = {**cfg, "whole": {**cfg["whole"], "ext_case": "",
                                "new_ext": ""}}
    ignore_ext = cfg["options"]["ignore_ext"]
    conflict = cfg["options"]["conflict"]
    text_lines = [line.strip() for line in
                  str(options.get("textmode") or "").splitlines()]
    now = datetime.now()
    rows = []
    used: dict[tuple[str, str], int] = {}
    changed = 0
    # Include unselected files and directories so auto-numbering never hides
    # a collision with a filtered-out existing destination.
    occupied = {(str(Path(rel).parent).casefold(), Path(rel).name.casefold())
                for rel in observed["entries"] if rel}
    for index, (file_path, kind) in enumerate(files):
        name = file_path.name
        rel = file_path.relative_to(root).as_posix()
        rel_parent = _rel_parent(file_path, root)
        if kind == "dir":
            # 目录没有扩展名：不拆扩展名，也不套用扩展名相关规则
            new_stem, new_ext = apply_rules(name, "", dir_cfg, index, now)
        else:
            stem, ext = split_name(name, ignore_ext)
            new_stem, new_ext = apply_rules(stem, ext, cfg, index, now)
        if not new_stem or new_stem in (".", ".."):
            new_stem = name if kind == "dir" else (stem or "未命名")
        new_name = join_name(new_stem, new_ext)
        status = "不变"
        override = text_lines[index] if index < len(text_lines) else ""
        if override:
            new_name = override
            status = "文本模式" if override != name else "不变"
        if _name_error(new_name):
            raise ValueError("规则生成了无效文件名")
        if conflict:
            candidate = new_name
            own = (rel_parent.casefold(), name.casefold())
            dot = candidate.rfind(".") if kind == "file" else -1
            base, suffix = ((candidate[:dot], candidate[dot:]) if dot > 0 else (candidate, ""))
            number = 0
            while ((rel_parent.casefold(), candidate.casefold()) in used
                   or ((rel_parent.casefold(), candidate.casefold()) in occupied
                       and (rel_parent.casefold(), candidate.casefold()) != own)):
                number += 1
                if number > _MAX_FILES:
                    raise ValueError("重名数量超过处理预算")
                candidate = f"{base}_{number}{suffix}"
            if candidate != new_name:
                new_name, status = candidate, "冲突已加序号"
        used[(rel_parent.casefold(), new_name.casefold())] = 1
        if new_name != name:
            changed += 1
            if status == "不变":
                status = "将改名"
        size = 0 if kind == "dir" else observed["entries"][rel]["snapshot"]["size"]
        rows.append({
            "index": index + 1,
            "old": name,
            "rel": rel,
            "new": new_name,
            "status": status,
            "kind": kind,
            "ext": new_ext or "（无）",
            "size": size,
        })
    _mark_duplicates(rows)
    return {
        "path": str(root),
        "rows": rows,
        "total": len(rows),
        "changed": changed,
        "truncated": truncated,
        "recursive": recursive,
        "filter": filter_key,
        "note": "预览不执行改名；执行前会再次校验并二次确认。",
    }


def _rel_parent(path: Path, root: Path) -> str:
    parent = path.parent
    try:
        return str(parent.relative_to(root)).lower()
    except ValueError:
        return ""


def _mark_duplicates(rows: list[dict]) -> None:
    """标记最终重名；可信计划生成时会拒绝整批。"""
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        rel_parent = str(Path(row["rel"]).parent).lower()
        key = (rel_parent, row["new"].lower())
        counts[key] = counts.get(key, 0) + 1
    for row in rows:
        rel_parent = str(Path(row["rel"]).parent).lower()
        key = (rel_parent, row["new"].lower())
        if counts[key] > 1 and row["new"] != row["old"]:
            row["status"] = "重名，无法执行"



def overview() -> dict:
    from toolbox.config_manager import load_convert_config_readonly
    from toolbox.batch_rename_plans import recent_receipts

    cfg = load_convert_config_readonly()
    work_dir = str(cfg.get("work_dir") or "").strip()
    return {
        "work_dir": work_dir,
        "filters": [{"key": "all", "name": "全部文件"}]
        + [{"key": key, "name": name}
           for key, name in (("image", "图片"), ("video", "视频"),
                             ("audio", "音频"), ("subtitle", "字幕"),
                             ("doc", "文档"))],
        "note": "预览不执行改名；执行前会再次校验并二次确认。",
        "receipts": recent_receipts(),
    }


def execute(payload, *, cancel=None) -> dict:
    from toolbox.batch_rename_plans import execute as execute_plan

    return execute_plan(payload, cancel=cancel)


def undo_preview(payload, *, cancel=None) -> dict:
    from toolbox.batch_rename_plans import undo_preview as prepare_undo

    return prepare_undo(payload, cancel=cancel)


def undo_execute(payload, *, cancel=None) -> dict:
    from toolbox.batch_rename_plans import undo_execute as execute_undo

    return execute_undo(payload, cancel=cancel)


def receipt(payload) -> dict:
    from toolbox.batch_rename_plans import receipt as read_receipt

    return read_receipt(payload)

"""WebUI 文件时间修改（L3）：扫描文件夹、计算目标时间、预览与写入。

规则与桌面「批量改名 → 时间修改」页共用 `toolbox.file_time_rules`：
只改文件的修改 / 创建 / 访问时间，不改文件名与内容。
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path

from toolbox.file_time_rules import (apply_time_rule, compute_times,
                                     compute_pinned_times, parse_offset, parse_time_text)

_MODES = ("set", "offset", "name")
_FILTERS = (("all", "全部文件"), ("image", "图片"), ("video", "视频"),
            ("audio", "音频"), ("subtitle", "字幕"), ("doc", "文档"))


def _fmt(value: float | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")


def _options(options: dict | None, *, applying=False, path=None) -> dict:
    if options is None:
        options = {}
    allowed = {"path", "recursive", "filter", "mode", "value", "offset"}
    if applying:
        allowed.add("confirmed")
    if type(options) is not dict or set(options) - allowed:
        raise ValueError("文件时间选项格式无效")
    if "path" in options:
        selected = options["path"]
        if (type(selected) is not str or path is None
                or str(_root(selected)).casefold() != str(_root(path)).casefold()):
            raise ValueError("文件时间目标与选项不一致")
    if applying and options.get("confirmed") is not True:
        raise ValueError("缺少执行确认")
    result = {"recursive": False, "filter": "all", "mode": "set",
              "value": "", "offset": ""}
    for name in result:
        if name not in options:
            continue
        value = options[name]
        if name == "recursive":
            if type(value) is not bool:
                raise ValueError("文件时间开关格式无效")
        elif (type(value) is not str or len(value) > 256
                or any(ord(char) < 32 or ord(char) == 127
                       or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
            raise ValueError("文件时间参数格式无效")
        result[name] = value
    if (result["mode"] not in _MODES
            or result["filter"] not in {key for key, _ in _FILTERS}):
        raise ValueError("文件时间选项值无效")
    if result["mode"] == "set" and parse_time_text(result["value"]) is None:
        raise ValueError("请输入有效的目标时间")
    if result["mode"] == "offset" and isinstance(parse_offset(result["offset"]), str):
        raise ValueError("请输入有效的时间偏移量")
    return result


def overview() -> dict:
    from toolbox.config_manager import load_convert_config

    cfg = load_convert_config()
    return {
        "work_dir": str(cfg.get("work_dir") or "").strip(),
        "modes": [{"key": "set", "name": "指定时间"},
                  {"key": "offset", "name": "偏移量"},
                  {"key": "name", "name": "按文件名时间"}],
        "filters": [{"key": key, "name": name} for key, name in _FILTERS],
        "note": "只改文件时间（修改 / 创建 / 访问），不改文件名与内容；"
                "扫描范围沿用批量改名页的文件夹、子文件夹与类型筛选。",
    }


def _root(path: str) -> Path:
    from toolbox.batch_rename_plans import _root as protected_root

    return Path(protected_root(path))


def _capture(path, options, *, budget=None):
    from toolbox.batch_rename_plans import capture

    return capture(str(_root(path)), {"recursive": options["recursive"],
                   "filter": options["filter"], "dir_rename": False}, budget=budget)


def preview(path: str, options: dict | None = None, *,
            isolated=None, cancel=None) -> dict:
    from toolbox.webui_preview_operations import call_preview

    options = _options(options, path=path)
    return call_preview("file_time_preview", {"path": str(_root(path)), "options": options},
                        isolated=isolated, cancel=cancel)


def _preview_local(path: str, options: dict | None = None) -> dict:
    opts = _options(options, path=path)
    observed = _capture(path, opts)
    root = Path(observed["root"])
    rows = []
    ready = 0
    index = 0
    for relative in observed["selection"]:
        file_path = root.joinpath(*relative.split("/"))
        index += 1
        try:
            stat = file_path.stat()
        except OSError:
            rows.append({"index": index, "rel": str(file_path.name),
                         "name": file_path.name, "mtime": "", "ctime": "",
                         "new_mtime": "文件不可访问", "new_ctime": "",
                         "status": "失败"})
            continue
        result = compute_times(str(file_path), opts["mode"], opts["value"],
                               opts["offset"])
        row = {
            "index": index,
            "rel": str(file_path.relative_to(root)),
            "name": file_path.name,
            "mtime": _fmt(stat.st_mtime),
            "ctime": _fmt(stat.st_ctime),
        }
        if isinstance(result, str):
            row.update({"new_mtime": result, "new_ctime": "", "status": "跳过"})
        else:
            atime, mtime, ctime = result
            row.update({
                "new_mtime": _fmt(mtime),
                "new_ctime": _fmt(ctime) or "（不变）",
                "status": "待应用",
            })
            ready += 1
        rows.append(row)
    return {
        "path": str(root),
        "rows": rows,
        "total": len(rows),
        "ready": ready,
        "truncated": False,
        "mode": opts["mode"],
        "note": "预览只计算时间，不写盘；应用前会再次计算并二次确认。",
    }


def apply(path: str, options: dict | None = None, *, cancel=None) -> dict:
    from toolbox.batch_rename_plans import Budget
    from toolbox.file_time_store import _ticks, timestamp_target

    opts = _options(options, applying=True, path=path)
    budget = Budget(cancel)
    observed = _capture(path, opts, budget=budget)
    root = Path(observed["root"])
    plan = []
    # Validate the complete selected range before the first timestamp write.
    for relative in observed["selection"]:
        budget.check()
        file_path = root.joinpath(*relative.split("/"))
        expected = observed["entries"][relative]["snapshot"]
        parent_identity = observed["entries"][relative.rpartition("/")[0]]["snapshot"]["identity"]
        with timestamp_target(str(file_path), expected=expected,
                              expected_parent=parent_identity) as target:
            result = compute_pinned_times(str(file_path), target.times, opts["mode"],
                                          opts["value"], opts["offset"])
            if not isinstance(result, str):
                for value in result:
                    if value is not None:
                        _ticks(value)
        plan.append((file_path, result, expected, parent_identity))
    return _execute_plan(plan, opts, budget, root=root)


def _execute_plan(plan, opts, budget, *, root=None):
    # Reserve the complete named receipt before any side effect. This stays
    # below Job's 1 MiB public result cap even with escaped JSON metadata.
    names = [str(item[0].relative_to(root)) if root is not None else item[0].name
             for item in plan]
    if sum(128 + len(json.dumps(name, ensure_ascii=False).encode('utf-8'))
           for name in names) > 768 * 1024:
        raise ValueError('文件名回执超过大小预算，请缩小范围')
    applied = 0
    uncertain = 0
    failed = []
    stopped = False
    rows = []
    for index, (file_path, result, expected, parent_identity) in enumerate(plan):
        try:
            budget.check()
        except ValueError:
            stopped = True
            failed.extend({"name": item[0].name, "error": "操作已停止，尚未修改"}
                          for item in plan[index:])
            rows.extend({"index": number, "name": names[number], "status": "已取消"}
                        for number in range(index, len(plan)))
            break
        if isinstance(result, str):
            failed.append({"name": file_path.name, "error": result})
            rows.append({"index": index, "name": names[index], "status": "已跳过"})
            continue
        try:
            reason = apply_time_rule(str(file_path), opts["mode"], opts["value"], opts["offset"],
                                     expected=expected, expected_parent=parent_identity)
            if reason:
                failed.append({"name": file_path.name, "error": reason})
                rows.append({"index": index, "name": names[index], "status": "已跳过"})
                continue
        except (ValueError, OSError):
            uncertain += 1
            failed.append({"name": file_path.name, "error": "文件变化、被占用或时间写入未能核查，请刷新核对"})
            rows.append({"index": index, "name": names[index], "status": "失败"})
            continue
        applied += 1
        rows.append({"index": index, "name": names[index], "status": "已完成"})
    return {
        "path": "",
        "applied": applied,
        "failed": failed,
        "total": applied + len(failed),
        "ok": not failed and not stopped,
        "stopped": stopped,
        "uncertain": uncertain,
        "rows": rows,
    }


def collect_files(paths, *, cancel=None):
    """Bounded desktop selection; native observation rejects links/state paths."""
    from toolbox.batch_rename_plans import Budget, MAX_ITEMS
    from toolbox.file_time_store import _path, timestamp_target

    if type(paths) is not list or not 0 < len(paths) <= MAX_ITEMS:
        raise ValueError("每批请选择 1–2000 个文件或文件夹")
    budget = Budget(cancel)
    files, seen = [], set()
    for raw in paths:
        budget.check()
        path = str(_path(raw))
        if Path(path).is_dir():
            observed = _capture(path, {"recursive": True, "filter": "all"}, budget=budget)
            selected = [str(Path(observed["root"]).joinpath(*item.split("/")))
                        for item in observed["selection"]]
        else:
            with timestamp_target(path):
                pass
            selected = [path]
        for item in selected:
            key = os.path.normcase(item)
            if key not in seen:
                files.append(item)
                seen.add(key)
                if len(files) > MAX_ITEMS:
                    raise ValueError("完整选区超过 2000 个文件，请缩小范围")
    return files


def _selected_plan(paths, opts, budget):
    from toolbox.batch_rename_plans import MAX_ITEMS
    from toolbox.file_time_store import _path, _ticks, timestamp_target

    if type(paths) is not list or not 0 < len(paths) <= MAX_ITEMS:
        raise ValueError("每批请选择 1–2000 个文件")
    plan, seen = [], set()
    for raw in paths:
        budget.check()
        path = str(_path(raw))
        key = os.path.normcase(path)
        if key in seen:
            raise ValueError("文件选区包含重复项，请重新添加")
        seen.add(key)
        with timestamp_target(path) as target:
            result = compute_pinned_times(path, target.times, opts["mode"],
                                          opts["value"], opts["offset"])
            if not isinstance(result, str):
                for value in result:
                    if value is not None:
                        _ticks(value)
            plan.append((Path(path), result, target.snapshot, target.parent_identity))
    return plan


def preview_selected_files(paths, options, *, cancel=None):
    from toolbox.batch_rename_plans import Budget

    opts = _options(options)
    plan = _selected_plan(paths, opts, Budget(cancel))
    return {"rows": [{"index": index, "result": result}
                     for index, (_, result, _, _) in enumerate(plan)]}


def apply_selected_files(paths, options, *, confirmed=False, cancel=None):
    from toolbox.batch_rename_plans import Budget

    if confirmed is not True:
        raise ValueError("缺少执行确认")
    opts = _options(options)
    budget = Budget(cancel)
    return _execute_plan(_selected_plan(paths, opts, budget), opts, budget)

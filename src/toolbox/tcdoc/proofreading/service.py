"""校对层 L3 契约，桌面只消费普通 dict，业务逻辑不依赖 Qt。

来源返回多个逻辑数据集；数据集保留嵌套 rows 与 evidence。fields 对完整
数据集发现 JSON Pointer 字段（/* 表示数组元素，~2 转义字面星号）。
preview 只生成原值/最终值和本地快照比较，供通用规则测试与方案配置。
冻结业务请求的交接由 business 模块负责，在线比对及写入仍由业务中间层执行。
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import re
import time

from . import grid
from .contracts import ProofreadError, RULES, SCHEMA_VERSION, normalize_row_policy
_SECRET_KEYS = frozenset({
    "cookie", "cookies", "authorization", "access_token", "refresh_token",
    "password", "passwd", "secret", "client_secret", "api_key",
    "apikey", "storage_state", "localstorage", "sessionstorage",
})
_LABELS = {"id": "编号", "title": "标题", "name": "名称",
           "text": "正文", "content": "内容", "description": "描述",
           "author": "作者", "author_name": "作者名称", "platform": "平台",
           "url": "链接", "link": "链接", "created_at": "发布时间",
           "fetched_at": "采集时间", "recorded_ts": "记录时间",
           "fans": "粉丝数", "likes": "点赞数", "comments": "评论数",
           "shares": "转发数", "duration": "时长", "images": "图片",
           "tags": "标签", "start": "开始时间", "end": "结束时间",
           "data": "业务数据", "raw_data": "原始数据", "raw_json": "原始数据"}
_CST = timezone(timedelta(hours=8))
_TECHNICAL_FIELDS = frozenset({"_source_evidence"})
_ACCOUNT_NAMES = frozenset({"account", "account_id", "account_name", "author_name", "author_id", "uid",
    "账号", "账户", "账号名称", "账号归档名称", "作者", "作者名称", "昵称", "发布账号", "直播账户", "group_no"})


def _check(cancel):
    if cancel and cancel():
        raise InterruptedError("读取已取消")


def _clean(value, depth=0):
    if depth > 40:
        raise ProofreadError("数据嵌套超过 40 层，请在来源功能整理后重试")
    if isinstance(value, dict):
        return {str(k): _clean(v, depth + 1) for k, v in value.items()
                if str(k).casefold().replace("-", "_") not in _SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [_clean(v, depth + 1) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, bytes):
        return {"字节数": len(value), "类型": "二进制附件"}
    if isinstance(value, float) and not math.isfinite(value):
        raise ProofreadError("数据含无效数字，请在来源功能核对后重试")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def catalog():
    from . import sources
    return sources.catalog()


def discover_sources(*, roots=None, cancel=None, progress=None):
    """发现已保存的数据候选；字段和记录仍在显式选来源后读取。"""
    from . import sources
    return sources.discover_sources(roots=roots, cancel=cancel, progress=progress)


def list_plans(*, root=None):
    from . import store
    return store.list_plans(root=root)


def save_plan(plan, *, root=None):
    from . import store
    return store.save_plan(plan, root=root)


def upload_binding(target, origin, *, root=None):
    """仅读取引用，即使方案已修改，用户也可显式解除失效关联。"""
    from . import store
    return store.upload_binding(target.get('doc_key'), target.get('tab_id'), origin, root=root)


def set_upload_binding(target, origin, plan, expected, *, root=None):
    from . import store
    return store.bind_upload(target.get('doc_key'), target.get('tab_id'), origin,
                             (plan or {}).get('id'), (plan or {}).get('revision'),
                             root=root, expected=expected)


def delete_plan(identifier, *, root=None):
    from . import store
    return store.delete_plan(identifier, root=root)


def load_file(path, *, text_mode="auto", cancel=None, progress=None):
    """Explicit local export selection; reuse bounded readers and stable content evidence."""
    from . import readers, sources
    _check(cancel)
    candidate, root = readers._safe_path(path)
    if candidate.suffix.lower() not in {".json", ".jsonl", ".ndjson", ".csv", ".tsv",
            ".xlsx", ".xlsm", ".xltx", ".xltm", ".txt", ".md", ".markdown",
            ".html", ".htm", ".docx", ".pdf", ".xml", ".bcc", ".srt", ".vtt"}:
        raise ProofreadError("请选择 JSON、XLSX、TXT、CSV 或受支持的文档导出文件")
    before = sources._stamp(candidate, root, cancel)
    parsed = readers.read_file(candidate, root=root, cancel=cancel, progress=progress, text_mode=text_mode)
    if sources._stamp(candidate, root, cancel) != before:
        raise ProofreadError("导出文件在读取期间发生变化，请保存完成后重读")
    if any(item.get("status") not in {"ready", "empty", "metadata"} for item in parsed):
        item = next(item for item in parsed if item.get("status") not in {"ready", "empty", "metadata"})
        raise ProofreadError(item.get("message") or "导出文件读取失败，未返回部分数据")
    result = []
    for item in parsed:
        _check(cancel)
        result.append({**item, "id": "local-file:" + item["key"],
                       "source_id": "local-file", "source_name": "本地导出文件",
                       "name": candidate.name + " / " + item["name"],
                       "function_path": "手动选择导出文件",
                       "rows": [_clean(row) for row in item["rows"]],
                       "evidence": [deepcopy(before), *deepcopy(item.get("evidence") or [])]})
    return result


def account_choices(dataset, pointer, *, cancel=None):
    """Exact scalar values from the chosen source field; never consult login/account storage."""
    from .contracts import normalize_account_filter
    normalize_account_filter({"field": pointer, "values": []})
    _business_pointer(pointer)
    found = OrderedDict()
    read_value = _value_getter(dataset)
    for row in dataset.get("rows") or []:
        _check(cancel)
        value = read_value(row, pointer)
        if isinstance(value, (dict, list)):
            raise ProofreadError("账号筛选字段包含对象或数组，请改选具体的账号名称或编号字段")
        key = _json(value)
        if len(key) > 4096:
            raise ProofreadError("所选字段的值过长，请改选账号名称或编号字段")
        item = found.setdefault(key, {"key": key, "label": _text(value) or "（未标注账号）", "count": 0})
        item["count"] += 1
        if len(found) > 10000:
            raise ProofreadError("所选字段超过 10000 个不同值，请改选账号名称或编号字段")
    return list(found.values())


def account_labels(selection):
    """Readable selected values for the UI; persisted selectors remain exact JSON scalars."""
    from .contracts import normalize_account_filter
    selected = normalize_account_filter(selection)
    return [_text(json.loads(value)) or "（未标注账号）" for value in selected.get("values") or []]


def filter_dataset(dataset, selection=None, *, cancel=None):
    from .contracts import normalize_account_filter
    selection = normalize_account_filter(selection)
    if not selection:
        return dataset
    pointer, wanted = selection["field"], set(selection["values"])
    _business_pointer(pointer)
    rows, present, missing = [], False, object()
    read_value = _value_getter(dataset)
    for row in dataset.get("rows") or []:
        _check(cancel)
        value = read_value(row, pointer, missing=missing)
        present = present or value is not missing
        if value is missing:
            value = None
        if isinstance(value, (dict, list)):
            raise ProofreadError("账号筛选字段已变成对象或数组，请重新选择")
        if _json(value) in wanted:
            rows.append(row)
    if not present and dataset.get("rows"):
        raise ProofreadError("账号筛选字段已缺失，请重新选择账号范围")
    return {**dataset, "rows": rows}


def load_source(source_id, *, roots=None, cancel=None, progress=None, lazy=False, batch=None,
                reference=False, locate=None, sample_limit=3, sample_offset=0):
    from . import sources, templates
    result = sources.load_source(source_id, roots=roots, cancel=cancel, progress=progress,
                                 lazy=lazy, batch=batch, reference=reference, locate=locate,
                                 sample_limit=sample_limit, sample_offset=sample_offset)
    last_progress = 0.0

    def notify(message, *, force=False):
        nonlocal last_progress
        now = time.monotonic()
        if progress is not None and (force or now - last_progress >= 0.2):
            sources._notify(progress, message)
            last_progress = now

    for number, dataset in enumerate(result, 1):
        _check(cancel)
        dataset["template"] = templates.describe(dataset)
        rows = dataset.get("rows", [])
        label = str(dataset.get("name") or dataset.get("id") or "记录")
        stage = f"正在整理数据集：{number}/{len(result)} · {label}"
        notify(f"{stage}（0/{len(rows)} 行）", force=True)
        cleaned = []
        for index, row in enumerate(rows):
            if index % 100 == 0:
                _check(cancel)
                notify(f"{stage}（{index}/{len(rows)} 行）")
            cleaned.append(_clean(row))
        _check(cancel)
        dataset["rows"] = cleaned
        notify(f"{stage}（{len(rows)}/{len(rows)} 行）", force=True)
    if source_id == "music_info":
        albums, album_evidence = [], []
        for dataset in result:
            _check(cancel)
            found = [row for row in dataset.get("rows") or []
                     if row.get("专辑名") and "发行公司" in row]
            if found:
                albums.extend(found)
                for evidence in dataset.get("evidence") or []:
                    if evidence not in album_evidence:
                        album_evidence.append(evidence)
        for dataset in result:
            if albums and any("歌曲名" in row for row in dataset.get("rows") or []):
                dataset["automatic_context"] = {"albums": albums}
                for evidence in album_evidence:
                    if evidence not in dataset.setdefault("evidence", []):
                        dataset["evidence"].append(evidence)
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
    for number, dataset in enumerate(result, 1):
        _check(cancel)
        label = str(dataset.get("name") or dataset.get("id") or "记录")
        stage = f"正在校验数据集签名：{number}/{len(result)} · {label}"
        notify(stage, force=True)
        digest, byte_count = hashlib.sha256(), 0
        payload = {"id": dataset.get("id"), "rows": dataset["rows"],
                   "automatic_context": dataset.get("automatic_context"),
                   "template": templates.describe(dataset),
                   "evidence": dataset.get("evidence", [])}
        # Preserve the former canonical JSON bytes without retaining the entire
        # serialized dataset, and allow cancellation between encoding chunks.
        for index, chunk in enumerate(encoder.iterencode(payload)):
            if index % 256 == 0:
                _check(cancel)
                notify(f"{stage}（已校验 {byte_count} 字节）")
            encoded = chunk.encode("utf-8")
            digest.update(encoded)
            byte_count += len(encoded)
        _check(cancel)
        dataset["signature"] = digest.hexdigest()
        notify(f"{stage}（已校验 {byte_count} 字节）", force=True)
    return result


def _escape(part):
    return str(part).replace("~", "~0").replace("/", "~1").replace("*", "~2")


def _unescape(part):
    return part.replace("~2", "*").replace("~1", "/").replace("~0", "~")


def _business_pointer(pointer):
    from .readers import _secret_key
    if any(_secret_key(_unescape(part)) or _unescape(part) in _TECHNICAL_FIELDS
           for part in pointer[1:].split("/")):
        raise ProofreadError("此字段不能作为业务参考或账号筛选")


def account_fields(available):
    """UI-ready scalar candidates, with likely account/name fields first."""
    result = [dict(f) for f in available if not f["key"].startswith("/原自动获取/")
              and not any(kind in f.get("kind", "") for kind in ("对象", "数组"))]
    for field in result:
        field["account_candidate"] = _unescape(field["key"].rsplit("/", 1)[-1]).casefold() in _ACCOUNT_NAMES
    return sorted(result, key=lambda f: not f["account_candidate"])


def value_at(row, pointer, *, missing=None):
    """取嵌套值；数组投影保留顺序，不将不同数组做笛卡尔积。"""
    if not pointer:
        return row
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ProofreadError("来源字段格式已失效，请重新选择字段")

    def visit(node, parts):
        if not parts:
            return node
        part, tail = parts[0], parts[1:]
        if part == "*":
            if not isinstance(node, list):
                return missing
            return [visit(child, tail) for child in node]
        key = _unescape(part)
        return visit(node.get(key), tail) if isinstance(node, dict) and key in node else missing

    return visit(row, pointer[1:].split("/"))


def _value_getter(dataset):
    """Resolve reviewed spelling aliases only, without rewriting source records.

    Every consumer (samples, rules, filters and formal processing) uses this
    accessor. Conflicting spellings fail rather than choosing an arbitrary value.
    Prefix aliases preserve full dynamic raw/extra paths and array projections.
    """
    from . import templates
    definitions = templates.fields(dataset)
    groups = []
    for field in definitions:
        candidates = tuple(dict.fromkeys((field["key"], *(field.get("aliases") or []))))
        groups.append(candidates)
    absent = object()

    def query(row, pointer):
        value = value_at(row, pointer, missing=absent)
        if "*" not in pointer.split("/") or not isinstance(value, list):
            return value
        def clean_projection(node):
            if node is absent:
                return None
            return [clean_projection(child) for child in node] if isinstance(node, list) else node
        return clean_projection(value)

    def read(row, pointer, *, missing=None, with_path=False):
        direct = query(row, pointer)
        alternatives = []
        for group in groups:
            prefixes = [prefix for prefix in group if pointer == prefix or pointer.startswith(prefix + "/")]
            for prefix in prefixes:
                suffix = pointer[len(prefix):]
                for alias in group:
                    candidate = alias + suffix
                    if candidate != pointer and candidate not in alternatives:
                        alternatives.append(candidate)
        found = [] if direct is absent else [(direct, pointer)]
        for candidate in alternatives:
            value = query(row, candidate)
            if value is not absent:
                found.append((value, candidate))
        if not found:
            return (missing, pointer) if with_path else missing
        if any(_json(value) != _json(found[0][0]) for value, _path in found[1:]):
            raise ProofreadError("同一业务字段的导出别名值冲突，请核对来源后重新测试")
        return found[0] if with_path else found[0][0]

    return read


def source_value(dataset, row, pointer, *, missing=None):
    """Read a stable business pointer using this dataset's reviewed aliases."""
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ProofreadError("来源字段格式已失效，请重新选择字段")
    _business_pointer(pointer)
    return _value_getter(dataset)(row, pointer, missing=missing)


def _kind(value):
    if value is None:
        return "空值"
    if isinstance(value, bool):
        return "布尔"
    if isinstance(value, (int, float)):
        return "数字"
    if isinstance(value, list):
        return "数组"
    if isinstance(value, dict):
        return "对象"
    return "文本"


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return _json(value)
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def fields(dataset, *, target=None, roots=None, mappings=None, cancel=None):
    """固定契约与样例扩展合并；不以样例缺字段推断其不存在或值为零。"""
    from . import templates
    rows = _automatic_dataset(dataset, target=target, roots=roots, mappings=mappings, cancel=cancel).get("rows") or []
    found = OrderedDict()
    definitions = templates.fields(dataset)
    read_value = _value_getter(dataset)
    for definition in definitions:
        _check(cancel)
        pointer = definition["key"]
        _business_pointer(pointer)
        found[pointer] = {**deepcopy(definition), "origin": "template",
                          "kinds": set(), "sample": "", "sample_row": 0,
                          "sample_state": "missing", "present": 0, "empty": 0,
                          "total": len(rows)}
    for row_no, row in enumerate(rows, 1):
        _check(cancel)
        present = set()

        def walk(node, pointer, labels, depth=0):
            _check(cancel)
            if depth > 40:
                raise ProofreadError("字段嵌套超过 40 层，请先整理来源数据")
            if pointer:
                item = found.setdefault(pointer, {"key": pointer, "label": " / ".join(labels),
                                                   "kinds": set(), "sample": "",
                                                   "origin": "discovered", "sample_state": "missing",
                                                   "empty": 0,
                                                   "sample_row": 0,
                                                   "present": 0, "total": len(rows)})
                item["kinds"].add(_kind(node))
                empty = node is None or isinstance(node, (str, list, dict)) and len(node) == 0
                if item["sample_state"] != "value":
                    sample = _text(node)
                    item["sample"] = sample[:200] + ("…" if len(sample) > 200 else "")
                    item["sample_row"] = row_no
                    item["sample_state"] = "empty" if empty else "value"
                if pointer not in present:
                    item["present"] += 1
                    item["empty"] += int(empty)
                    present.add(pointer)
            if isinstance(node, dict):
                for key, val in node.items():
                    if key in _TECHNICAL_FIELDS:
                        continue
                    if str(key).casefold().replace("-", "_") in _SECRET_KEYS:
                        continue
                    label = _LABELS.get(str(key), str(key))
                    if label != str(key):
                        label += f"（{key}）"
                    walk(val, pointer + "/" + _escape(key), labels + [label], depth + 1)
            elif isinstance(node, list):
                for val in node:
                    walk(val, pointer + "/*", labels + ["每项"], depth + 1)

        # Canonical fields keep their identity when another export spelling is
        # present, while the unmodified original tree still exposes extensions.
        absent = object()
        for definition in definitions:
            pointer = definition["key"]
            if value_at(row, pointer, missing=absent) is absent:
                value = read_value(row, pointer, missing=absent)
                if value is not absent:
                    walk(value, pointer, [definition["label"]])
        walk(row, "", [])
    result = []
    for item in found.values():
        kinds = item.pop("kinds") - {"空值"}
        declared = {"string": "文本", "str": "文本", "integer": "数字", "int": "数字",
                    "number": "数字", "float": "数字", "boolean": "布尔",
                    "bool": "布尔", "object": "对象", "dict": "对象", "array": "数组",
                    "list": "数组"}.get(item.get("type"), item.get("type") or "空值")
        item["kind"] = " / ".join(sorted(kinds)) or declared
        item["missing"] = max(0, len(rows) - item["present"])
        item.setdefault("canonical_key", item["key"])
        if item["key"].startswith("/原自动获取/"):
            item["label"] = automatic_source_label(item["key"], dataset.get("source_id"))
        result.append(item)
    return result


def apply_rule(value, rule="original", argument="", *, replacement="", cancel=None):
    if rule not in RULES:
        raise ProofreadError("处理规则已失效，请重新选择")
    if rule in {"regex_extract", "regex_replace"}:
        from .regex_rules import apply_many
        result = apply_many([None if value is None else _text(value)], rule, argument,
                            replacement, cancel=cancel)[0]
        if result.get("error"):
            raise ProofreadError(result["error"])
        return result.get("value")
    if rule == "legacy_raw":
        from toolbox.tcdoc import field_maps
        return field_maps.raw_value({"value": value}, "@value")
    if rule == "default":
        return argument if value is None or value == "" or value == [] else value
    if value is None:
        return None
    if rule == "original":
        return deepcopy(value)
    if rule in {"text", "trim"}:
        text = _text(value)
        return text.strip() if rule == "trim" else text
    if rule == "json":
        return _json(value)
    if rule == "join":
        if not isinstance(value, list):
            raise ProofreadError("合并规则需要数组，请选择数组字段或改用文本规则")
        return (argument or "、").join(_text(v) for v in value if v is not None)
    if rule == "first":
        if not isinstance(value, list):
            raise ProofreadError("取第一项需要数组，请重新选择来源字段")
        return deepcopy(value[0]) if value else None
    if rule == "number":
        if isinstance(value, bool) or isinstance(value, (dict, list)):
            raise ProofreadError("该值不能转为数字，请核对来源字段")
        try:
            number = Decimal(str(value).strip().replace(",", ""))
            if not number.is_finite():
                raise InvalidOperation
            result = int(number) if number == number.to_integral() else float(number)
            if isinstance(result, float) and not math.isfinite(result):
                raise InvalidOperation
            return result
        except (InvalidOperation, ValueError, OverflowError):
            raise ProofreadError("该值不能转为数字，请核对来源字段") from None
    if rule == "date":
        try:
            if isinstance(value, (int, float)):
                point = datetime.fromtimestamp(value / 1000 if abs(value) >= 1e11 else value, _CST)
            else:
                text = str(value).strip()
                if re.fullmatch(r"\d{10}|\d{13}", text):
                    return apply_rule(int(text), rule, argument)
                try:
                    point = datetime.fromisoformat(text.replace("Z", "+00:00"))
                except ValueError:
                    point = datetime.strptime(text.replace("/", "-").replace(".", "-"), "%Y-%m-%d")
                if point.tzinfo is not None:
                    point = point.astimezone(_CST)
            result = point.strftime(argument or "%Y-%m-%d %H:%M:%S")
            if not result:
                raise ValueError
            return result
        except (TypeError, ValueError, OSError, OverflowError):
            raise ProofreadError("日期无法识别，请核对来源值和日期格式") from None
    raise ProofreadError("处理规则不可用")


def _decode_json(value, expected):
    if isinstance(value, expected):
        return value
    try:
        def pairs(items):
            result = {}
            for key, item in items:
                if key in result:
                    raise ValueError
                result[key] = item
            return result

        def invalid_constant(_value):
            raise ValueError

        result = json.loads(value or ("[]" if expected is list else "{}"),
                            object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, TypeError):
        raise ProofreadError("腾讯文档本地快照损坏，请重新同步表格数据") from None
    if not isinstance(result, expected):
        raise ProofreadError("腾讯文档本地快照结构不支持，请重新同步表格数据")
    return result


def targets(*, roots=None, cancel=None, progress=None):
    """只读本地腾讯表快照；不调用会初始化或迁移数据库的 owner 入口。"""
    from toolbox.config_manager import EXPORT_CATEGORIES
    from toolbox.tcdoc import config as tc_cfg, openapi, table_scope
    from . import readers, sources
    context = sources.resolve_roots(roots)
    path = Path(context["export"]) / EXPORT_CATEGORIES["tcdoc"] / "tables.db"
    if not path.exists():
        return []
    datasets = readers.read_file(path, root=context["export"], cancel=cancel,
                                 progress=progress, allowed_tables={"sheets", "rows"})
    by_table = {}
    for dataset in datasets:
        if dataset.get("status") not in {"ready", "empty"}:
            raise ProofreadError(dataset.get("message") or "表格快照读取失败，请重新同步后重试")
        by_table[str(dataset.get("key", "")).split(":")[-1]] = dataset.get("rows", [])
    raw_docs = context.get("convert", {}).get("tcdocs")
    # 与 load_docs 保持 None/未配置回退、显式 [] 不恢复默认的口径；
    # 仅取静态常量，避免只读校对通过配置 owner 触发目录探测或初始化。
    if not isinstance(raw_docs, list):
        raw_docs = tc_cfg.DEFAULT_DOCS
    doc_names = {str(d.get("key")): str(d.get("name") or d.get("key"))
                 for d in raw_docs if isinstance(d, dict)}
    doc_names.setdefault(openapi.WRITABLE_DOC_KEY, "封茗囧菌数据汇总库")
    grids = {(str(sheet.get("doc_key") or ""), str(sheet.get("tab_id") or ""))
             for sheet in by_table.get("sheets", []) if sheet.get("kind") == "grid"}
    records = {}
    for row in by_table.get("rows", []):
        _check(cancel)
        pair = (str(row.get("doc_key") or ""), str(row.get("tab_id") or ""))
        records.setdefault(pair, []).append({"recordID": str(row.get("record_id") or ""),
                                              **({"row_no": row.get("row_no")} if pair in grids else {}),
                                              "values": _decode_json(row.get("data_json"), dict)})
    result = []
    for sheet in by_table.get("sheets", []):
        if sheet.get("skipped"):
            continue
        key, tab = str(sheet.get("doc_key") or ""), str(sheet.get("tab_id") or "")
        cols = _decode_json(sheet.get("cols_json"), list)
        normalized = []
        for col in cols:
            if not isinstance(col, dict):
                raise ProofreadError("表格字段快照不完整，请重新同步后重试")
            normalized.append({**col, "fieldID": str(col.get("fieldID") or col.get("id") or ""),
                               "fieldTitle": str(col.get("fieldTitle") or col.get("name") or ""),
                               "fieldType": int(col.get("fieldType") or col.get("type") or 0)})
        is_grid = (key, tab) in grids
        result.append({"doc_key": key, "doc_name": doc_names.get(key, key),
                       "tab_id": tab, "tab_name": str(sheet.get("tab_name") or tab),
                       **({"kind": "grid", "n_rows": sheet.get("n_rows")} if is_grid else {}),
                       "columns": openapi.normalize_fields(normalized),
                       "records": records.get((key, tab), []),
                       "writable": not is_grid and table_scope.write_access(
                           key, tab, settings=context.get("convert", {})),
                       "snapshot_only": True, "fetched_at": sheet.get("fetched_at") or ""})
    return result


def _fingerprint(payload):
    target = payload.get("target") or {}
    checked = {key: payload.get(key) for key in ("schema_version", "headers", "rows", "mapping",
               "key_col", "source_signature", "plan", "evidence", "errors")}
    if "reference_only" in payload:
        checked["reference_only"] = payload["reference_only"]
    target_keys = ("doc_key", "tab_id", "columns")
    if target.get("kind") == "grid":
        target_keys += ("kind", "n_rows", "fetched_at", "records")
        checked.update(actions=payload.get("actions"), details=payload.get("details"))
    checked["target"] = {k: target.get(k) for k in target_keys}
    try:
        return _digest(checked)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ProofreadError("无法核对目标快照与处理结果，请重新读取数据") from None


def _source_signature(dataset):
    """测试绑定同时冻结数据证据与当前字段语义，模板升级后必须重测。"""
    from . import templates
    return _digest({"id": dataset.get("id"), "source_id": dataset.get("source_id"),
                    "logical_key": dataset.get("logical_key"),
                    "reference_only": dataset.get("reference_only", False),
                    "sample": dataset.get("sample"),
                    "sample_limit": dataset.get("sample_limit"),
                    "sample_offset": dataset.get("sample_offset"),
                    "rows": dataset.get("rows") or [],
                    "evidence": dataset.get("evidence") or [],
                    "template": templates.describe(dataset),
                    "field_definitions": templates.fields(dataset)})


def _binding_value(value, binding, field, *, transformed=False, cancel=None):
    """单字段参考与完整校对共用转换、目标类型校验和选项延期口径。"""
    from toolbox.tcdoc import openapi
    kind = int(field.get("fieldType") or 0)
    if kind not in openapi.SUPPORTED_TYPES:
        raise ProofreadError("目标列是只读或暂不支持的类型，请重新选择")
    if not transformed:
        value = apply_rule(value, binding.get("rule", "original"), str(binding.get("argument") or ""),
                           replacement=str(binding.get("replacement") or ""), cancel=cancel)
    if kind == 1 and isinstance(value, (dict, list)):
        value = _json(value)
    if kind not in {9, 17} or field.get("_options"):
        ok, reason = openapi.encode_value(field, value)
        if not ok:
            raise ProofreadError(str(reason))
    return value


def _target_sample_values(records, field, *, cancel=None):
    from toolbox.tcdoc import openapi
    if not isinstance(records, list):
        raise ProofreadError("目标记录快照不完整，请重新同步后重试")
    title = str(field.get("fieldTitle") or field.get("name") or "")
    samples = []
    for record in records:
        _check(cancel)
        if not isinstance(record, dict):
            raise ProofreadError("目标记录快照不完整，请重新同步后重试")
        values = record.get("values", {})
        if not isinstance(values, dict):
            raise ProofreadError("目标记录快照不完整，请重新同步后重试")
        value = openapi.display_value(field, _clean(values.get(title)))
        if value.strip() and value not in samples:
            samples.append(value)
        if len(samples) >= 3:
            break
    return samples


def _cell_reference(snapshot, address, target):
    column, row = grid.parse_address(address)
    address = f"{column}{row}"
    value = snapshot.lookup(address)
    return {"target_state": "matched", "target_values": [_text(value)], "address": address,
            "target_message": f"单元格 {address} 的已有值", "snapshot_at": str(target.get("fetched_at") or "")}


def _check_grid_source(row, cancel):
    # 直接调用也检查整条来源，避免选择父对象或正则转换时带出受保护的嵌套值。
    from . import readers
    if not isinstance(row, dict):
        raise ProofreadError("普通表格的来源记录格式无效")
    try:
        readers._tree(row, lambda: _check(cancel))
    except readers.ReaderError as exc:
        raise ProofreadError(str(exc)) from None


def target_reference(target, field_id, *, cancel=None):
    """只读指定单元格的值或当前目标列的三个样例；不依赖来源或生成交接许可。"""
    _check(cancel)
    if not isinstance(target, dict):
        raise ProofreadError("目标表格快照不可用，请重新同步后重试")
    if not isinstance(field_id, str) or not field_id.strip():
        raise ProofreadError("请先选择腾讯目标列")
    if target.get("kind") == "grid":
        snapshot = grid.Snapshot(target, cancel=cancel)
        if field_id not in snapshot.columns:
            return _cell_reference(snapshot, field_id, target)
    columns = target.get("columns")
    if not isinstance(columns, list) or any(not isinstance(field, dict) for field in columns):
        raise ProofreadError("目标字段快照不完整，请重新同步后重试")
    fields = [field for field in columns
              if str(field.get("fieldID") or field.get("id") or "") == field_id]
    if len(fields) != 1:
        raise ProofreadError("目标列已失效或编号重复，请重新选择")
    field = fields[0]
    title = str(field.get("fieldTitle") or field.get("name") or "")
    if not title.strip():
        raise ProofreadError("目标字段快照不完整，请重新同步后重试")
    if any(name.strip().casefold().replace("-", "_") in _SECRET_KEYS
           for name in (field_id, title)):
        raise ProofreadError("此目标列不能作为业务参考")
    values = _target_sample_values(target.get("records", []), field, cancel=cancel)
    return {"target_state": "samples", "target_values": values,
            "target_message": "该列已有值的格式样例，尚未匹配到具体行",
            "snapshot_at": str(target.get("fetched_at") or "")}


def field_reference(dataset, plan, target, source, *, row_no=1, roots=None, mappings=None, cancel=None):
    """只读当前行的完整原值、规则值和目标快照参考；不生成交接许可。

    唯一匹配复用中间层的字段编码与比较。没有唯一匹配时返回最多三个
    列样例，并明确区分状态；不拿相似行或首行冒充当前行的已有值。
    """
    from toolbox.tcdoc import mapping_workflow as workflow, openapi
    is_grid = grid.is_grid(plan, target)
    dataset = filter_dataset(dataset, plan.get("account_filter"), cancel=cancel)
    rows = dataset.get("rows") or []
    if isinstance(row_no, bool) or not isinstance(row_no, int) or not 1 <= row_no <= len(rows):
        raise ProofreadError("参考行已失效，请重新选择来源记录")
    if not isinstance(source, str) or not source.startswith("/"):
        raise ProofreadError("请先选择来源字段")
    _business_pointer(source)
    _check(cancel)
    if is_grid:
        _check_grid_source(rows[row_no - 1], cancel)
    data = _automatic_dataset({**dataset, "rows": [_clean(rows[row_no - 1])]},
                              target=target, roots=roots, mappings=mappings, cancel=cancel)
    original = data["rows"][0]
    read_value = _value_getter(data)
    missing = object()
    raw, source_path = read_value(original, source, missing=missing, with_path=True)
    source_present = raw is not missing
    if not source_present:
        raw = None
    source_state = ("missing" if not source_present else
                    "empty" if raw is None or isinstance(raw, (str, list, dict)) and len(raw) == 0 else "value")
    bindings = plan.get("bindings") or []
    if is_grid and (not isinstance(bindings, list) or any(not isinstance(item, dict) for item in bindings)):
        raise ProofreadError("普通表格的单元格对应格式无效")
    binding = next((b for b in bindings if b.get("source") == source), {})
    result = {"row_no": row_no, "row_count": len(rows),
              "row_name": _text(read_value(original, plan["row_name_source"]))
                          if plan.get("row_name_source") else "",
              "source": deepcopy(raw), "source_path": source_path,
              "source_present": source_present, "source_state": source_state,
              "final": None, "error": "",
              "target_state": "unconfigured", "target_values": [], "record_id": "",
              "target_message": "先选择目标列和对应匹配字段，可查看该列已有样例",
              "snapshot_at": str(target.get("fetched_at") or ""), "deferred": False}
    if is_grid:
        try:
            position = grid.binding_target(binding)
            if position.get("source_row", 0) > len(rows):
                raise ProofreadError("指定的来源记录已不在当前筛选范围内，请重新选择")
            address = grid.resolve(position, original, read_value)
            result.update(_cell_reference(grid.Snapshot(target, cancel=cancel), address, target), row_name=address)
            result["final"] = _grid_value(raw, binding, present=source_present, cancel=cancel)
        except ProofreadError as exc:
            result["error"] = str(exc)
            if result["target_state"] != "matched":
                result.update(target_state="invalid", target_message=str(exc))
        return result
    columns = {str(f.get("fieldID") or f.get("id")): f for f in target.get("columns") or []}
    field = columns.get(str(binding.get("target"))) or {}
    if str(field.get("fieldTitle") or field.get("name") or "").casefold().replace("-", "_") in _SECRET_KEYS:
        raise ProofreadError("此目标列不能作为业务参考")
    if not field:
        result["error"] = "请选择腾讯目标列，查看规则处理后的待录入值"
        return result
    try:
        result["final"] = _binding_value(raw, binding, field, cancel=cancel)
        result["deferred"] = int(field.get("fieldType") or 0) in {9, 17} and not field.get("_options")
    except (ValueError, TypeError, OverflowError) as exc:
        result["error"] = str(exc)
    match_id = str(plan.get("match_field") or "")
    matches = [b for b in bindings if str(b.get("target")) == match_id]
    key_field = columns.get(match_id)
    records = target.get("records") or []
    record = None
    if match_id and key_field and len(matches) == 1:
        try:
            key_value = _binding_value(read_value(original, matches[0]["source"]), matches[0], key_field, cancel=cancel)
            title = str(key_field.get("fieldTitle") or "")
            action = workflow.compare([title], [{title: key_value}], {title: match_id},
                                      {match_id: key_field}, title, records)[0]
            result["record_id"] = str(action.get("record_id") or "")
            candidates = [r for r in records if result["record_id"]
                          and str(r.get("recordID")) == result["record_id"]]
            if len(candidates) > 1:
                raise ProofreadError("目标快照记录编号重复，无法确认已有值")
            record = candidates[0] if candidates else None
            if record is not None:
                result.update(target_state="matched", target_message="唯一匹配行的已有值")
            elif action.get("op") == "新增":
                result.update(target_state="unmatched", target_message="目标快照没有匹配行；下方仅为该列格式样例")
            else:
                message = str(action.get("message") or "匹配值无法确认")
                result.update(target_state="ambiguous" if "多行相同标识" in message else "invalid",
                              target_message=message + "；下方仅为该列格式样例")
        except (ValueError, TypeError, OverflowError) as exc:
            result.update(target_state="invalid", record_id="",
                          target_message=str(exc) + "；下方仅为该列格式样例")
    title = str(field.get("fieldTitle") or field.get("name") or "")
    if record is not None:
        _check(cancel)
        result["target_values"].append(
            openapi.display_value(field, _clean((record.get("values") or {}).get(title))))
    else:
        result["target_values"] = _target_sample_values(records, field, cancel=cancel)
    return result


def rule_reference(dataset, plan, target, *, missing=(), roots=None, mappings=None, cancel=None, progress=None):
    """最多五条只读规则参考；不生成正式预览或交接许可。"""
    from toolbox.tcdoc import openapi

    from . import templates

    deadline = time.monotonic() + 30

    def check():
        if cancel and cancel():
            raise InterruptedError("任务已取消")
        if time.monotonic() >= deadline:
            raise TimeoutError("规则测试超过30秒，未完成；请减少测试项或简化规则后重试")
        return False

    check()
    if dataset.get("status") not in {"ready", "metadata"}:
        raise ProofreadError(dataset.get("message") or "来源没有可测试的样例，请重读来源")
    # 先按用户范围筛选，再限制参考条数；不对截取后的数据二次筛选。
    catalogue = _automatic_dataset(dataset, target=target, roots=roots, mappings=mappings, cancel=check)
    selected = filter_dataset(catalogue, plan.get("account_filter"), cancel=check)
    if grid.is_grid(plan, target):
        tested = _grid_preview(selected, plan, target, [], cancel=check, progress=progress, rule_only=True)
        return {**tested, "missing": list(missing)}
    samples = {**selected, "rows": (selected.get("rows") or [])[:5]}
    if not samples["rows"]:
        raise ProofreadError("当前账号范围没有样例，请调整筛选或重读来源")
    source_keys = {item["key"] for item in fields(catalogue, cancel=check)}
    for definition in templates.fields(catalogue):
        check()
        group = (definition["key"], *(definition.get("aliases") or []))
        for pointer in tuple(source_keys):
            for prefix in group:
                if pointer == prefix or pointer.startswith(prefix + "/"):
                    source_keys.update(alias + pointer[len(prefix):] for alias in group)
    columns = {str(c.get("fieldID") or c.get("id") or ""): c
               for c in target.get("columns") or []}
    items, seen, titles = [], set(), set()
    for binding in plan["bindings"]:
        check()
        fid = str(binding.get("target") or "")
        field = columns.get(fid)
        if binding.get("source") not in source_keys or field is None:
            raise ProofreadError("字段对应已失效，请重新选择来源字段和目标列")
        title = str(field.get("fieldTitle") or field.get("name") or "")
        if fid in seen or title in titles or not title:
            raise ProofreadError("目标列重复或缺少名称，请每列保留一条对应关系")
        if int(field.get("fieldType") or 0) not in openapi.SUPPORTED_TYPES:
            raise ProofreadError(f"目标列「{title}」是只读或暂不支持的类型，请取消对应")
        seen.add(fid)
        titles.add(title)
        items.append((binding, title))
    if not items:
        raise ProofreadError("请至少选择一个来源字段与目标列的对应关系")
    details, errors = [], []
    for number in range(1, len(samples["rows"]) + 1):
        row = {"row_no": number, "row_name": f"第 {number} 条",
               "source": {}, "final": {}, "source_states": {}, "errors": [],
               "notes": [], "rule_only": True, "deferred": False}
        for index, (binding, title) in enumerate(items, 1):
            check()
            if progress:
                progress(f"正在测试字段规则：第 {number}/{len(samples['rows'])} 条 · 字段 {index}/{len(items)}")
            display_plan = {**plan, "bindings": [binding], "account_filter": {}, "match_field": ""}
            reference = field_reference(samples, display_plan, target, binding["source"],
                row_no=number, roots=roots, mappings=mappings, cancel=check)
            check()
            row["source"][title] = reference["source"]
            row["final"][title] = reference["final"]
            row["source_states"][title] = reference["source_state"]
            row["row_name"] = reference.get("row_name") or row["row_name"]
            row["deferred"] = row["deferred"] or reference["deferred"]
            if reference["source_state"] in {"missing", "empty"}:
                state = "本条未提供来源字段" if reference["source_state"] == "missing" else "来源为空值"
                row["notes"].append(f"「{title}」{state}")
            if reference["error"]:
                row["errors"].append(f"「{title}」：{reference['error']}")
        details.append(row)
        errors.extend(f"第 {number} 条：{error}" for error in row["errors"])
    check()
    return {"details": details, "errors": errors, "missing": list(missing)}


def _regex_values(data, bindings, *, cancel=None):
    from .regex_rules import apply_many
    result = {}
    read_value = _value_getter(data)
    for binding, _field, title in bindings:
        if binding.get("rule") in {"regex_extract", "regex_replace"}:
            values = [read_value(row, binding["source"]) for row in data.get("rows") or []]
            result[title] = apply_many([None if v is None else _text(v) for v in values],
                binding["rule"], str(binding.get("argument") or ""),
                str(binding.get("replacement") or ""), cancel=cancel)
    return result


def _grid_value(raw, binding, *, present, transformed=None, cancel=None):
    if not present:
        raise ProofreadError("本条记录未提供新值来源字段")
    if transformed and transformed.get("error"):
        raise ProofreadError(transformed["error"])
    value = _binding_value(transformed["value"] if transformed is not None else raw, binding,
                           {"fieldType": 1}, transformed=transformed is not None, cancel=cancel)
    if value is None or isinstance(value, str) and not value.strip():
        raise ProofreadError("单元格新值为空，不会清空原值")
    return value


def _grid_preview(data, plan, target, errors, *, cancel, progress, rule_only=False):
    """每项只读一个明确坐标。固定地址只读取选中的来源行，动态地址逐条解析。"""
    snapshot = grid.Snapshot(target, cancel=cancel)
    rows = data.get("rows") or []
    bindings = plan.get("bindings") or []
    if not isinstance(rows, list) or not rows:
        errors.append("来源没有可校对的记录，请重新选择来源或筛选范围")
    if not isinstance(bindings, list) or not bindings:
        errors.append("请至少添加一条单元格对应")
    if errors:
        raise ProofreadError("；".join(dict.fromkeys(errors)))
    if len(rows) > grid.MAX_ROWS or len(bindings) > grid.MAX_CELLS:
        raise ProofreadError("单元格对应数量超过普通表格上限")
    read_value = _value_getter(data)
    details, actions, visited, checked_rows = [], [], {}, set()
    absent = object()
    total = 0
    for binding in bindings:
        _check(cancel)
        position = grid.binding_target(binding)
        index = position.get("source_row")
        if index is not None and index > len(rows):
            raise ProofreadError("指定的来源记录已不在当前筛选范围内，请重新选择")
        selected = rows if index is None else [rows[index - 1]]
        if rule_only:
            selected = selected[:5]
        total += len(selected)
        if total > grid.MAX_CELLS:
            raise ProofreadError("单元格对应数量超过普通表格上限")
        for number, original in enumerate(selected, index or 1):
            _check(cancel)
            if number not in checked_rows:
                _check_grid_source(original, cancel)
                checked_rows.add(number)
        # 复用受限正则批处理。固定地址不触及其它来源行，动态规则每列只调度一次。
        transformed = _regex_values({**data, "rows": selected}, [(binding, None, "cell")],
                                    cancel=cancel).get("cell")
        for offset, original in enumerate(selected):
            _check(cancel)
            source_row = index or offset + 1
            address, old, new, raw = "", None, None, None
            issues = []
            try:
                address = grid.resolve(position, original, read_value)
                old = snapshot.lookup(address)
                if address in visited:
                    problem = f"目标单元格 {address} 重复，请确保每格只有一个新值"
                    previous = visited[address]
                    if problem not in details[previous]["errors"]:
                        details[previous]["errors"].append(problem)
                        actions[previous].update(op="错误", message=problem)
                    raise ProofreadError(problem)
                visited[address] = len(details)
                raw = read_value(original, binding["source"], missing=absent)
                new = _grid_value(raw, binding, present=raw is not absent,
                                  transformed=transformed[offset] if transformed is not None else None,
                                  cancel=cancel)
            except ProofreadError as exc:
                issues.append(str(exc))
                errors.append(f"第 {source_row} 条：{exc}")
            changed = _text(old) != _text(new)
            message = issues[0] if issues else f"{_text(old) or '（空值）'} → {_text(new)}"
            actions.append({"row_no": source_row, "key": address, "old": old, "new": new,
                            "op": "错误" if issues else "更新" if changed else "不变", "message": message})
            details.append({"row_no": source_row, "address": address, "row_name": address,
                            "source": {address: None if raw is absent else raw},
                            "final": {} if issues else {address: new}, "errors": issues})
            if progress and len(details) % 200 == 0:
                progress(f"已核对 {len(details)} 个单元格")
    _check(cancel)
    if rule_only:
        for detail in details:
            detail["rule_only"] = True
        return {"details": details, "errors": errors}
    result = {"schema_version": SCHEMA_VERSION, "headers": [], "mapping": {}, "key_col": "",
              "rows": [d["final"] for d in details], "details": details, "actions": actions,
              "errors": list(dict.fromkeys(errors)), "warnings": ["仅校对本地单元格快照，不提交云端修改"],
              "target": target, "plan": plan, "source_signature": _source_signature(data),
              "evidence": deepcopy(data.get("evidence") or []), "reference_only": True}
    result["fingerprint"] = _fingerprint(result)
    return result


def preview(dataset, plan, target, *, roots=None, mappings=None, cancel=None, progress=None):
    from toolbox.tcdoc import mapping_workflow as workflow, openapi
    catalogue = _automatic_dataset(dataset, target=target, roots=roots, mappings=mappings, cancel=cancel)
    data = filter_dataset(catalogue, plan.get("account_filter"), cancel=cancel)
    plan = _clean(deepcopy(plan))
    plan["row_policy"] = normalize_row_policy(plan.get("row_policy"))
    target = deepcopy(target)
    errors, warnings = [], []
    if data.get("status") not in {"ready", "metadata"}:
        errors.append(data.get("message") or "来源没有可校对的数据，请先在对应功能采集")
    for name, actual in (("source_id", data.get("source_id")), ("dataset_id", data.get("id"))):
        if plan.get(name) and plan[name] != actual:
            errors.append("方案的数据来源已变化，请重新选择并校对")
    selected_target = plan.get("target") or {}
    if grid.is_grid(plan, target):
        return _grid_preview(data, plan, target, errors, cancel=cancel, progress=progress)
    if any(selected_target.get(k) != target.get(k) for k in ("doc_key", "tab_id")):
        errors.append("方案的目标表已变化，请重新选择并校对")
    columns = target.get("columns") or []
    field_by_id = {str(f.get("fieldID")): f for f in columns if f.get("fieldID")}
    # A parameter can be absent in the selected account's rows yet still belong
    # to this dataset (and accept a default-value rule). Validate its identity
    # against all records, then convert only the rows in the selected range.
    all_fields = {f["key"] for f in fields(catalogue, cancel=cancel)}
    # Historical user mappings retain their explicit spelling. The same reviewed
    # alias resolver serves them after an export changes spelling.
    from . import templates
    for definition in templates.fields(catalogue):
        group = (definition["key"], *(definition.get("aliases") or []))
        existing = list(all_fields)
        for pointer in existing:
            for prefix in group:
                if pointer == prefix or pointer.startswith(prefix + "/"):
                    all_fields.update(alias + pointer[len(prefix):] for alias in group)
    headers, mapping, bindings = [], {}, []
    seen = set()
    for binding in plan.get("bindings") or []:
        source, fid = binding.get("source"), str(binding.get("target") or "")
        field = field_by_id.get(fid)
        if source not in all_fields or field is None:
            errors.append("字段对应已失效，请重新选择来源字段和目标列")
            continue
        title = str(field.get("fieldTitle") or "")
        if fid in seen or title in headers or not title:
            errors.append("目标列重复或缺少名称，请每列保留一条对应关系")
            continue
        if int(field.get("fieldType") or 0) not in openapi.SUPPORTED_TYPES:
            errors.append(f"目标列「{title}」是只读或暂不支持的类型，请取消对应")
            continue
        if binding.get("rule", "original") not in RULES:
            errors.append("字段规则已失效，请重新选择")
            continue
        seen.add(fid)
        headers.append(title)
        mapping[title] = fid
        bindings.append((binding, field, title))
    if not bindings:
        errors.append("请至少选择一个来源字段与目标列的对应关系")
    key_col = next((h for h, fid in mapping.items() if fid == plan.get("match_field")), "")
    if not key_col:
        errors.append("请选择已对应的唯一标识列，用于匹配目标行")
    regex_values = _regex_values(data, bindings, cancel=cancel)
    read_value = _value_getter(data)
    rows, details = [], []
    for pos, original in enumerate(data.get("rows") or [], 1):
        _check(cancel)
        final, raw_values, row_errors = {}, {}, []
        for binding, field, title in bindings:
            value = read_value(original, binding["source"])
            raw_values[title] = deepcopy(value)
            try:
                transformed = title in regex_values
                if transformed:
                    converted = regex_values[title][pos - 1]
                    if converted.get("error"):
                        raise ProofreadError(converted["error"])
                    value = converted.get("value")
                final[title] = _binding_value(value, binding, field, transformed=transformed, cancel=cancel)
            except (ValueError, TypeError, OverflowError) as exc:
                row_errors.append(f"「{title}」：{exc}")
        name_source = plan.get("row_name_source")
        row_name = _text(read_value(original, name_source)) if name_source else _text(final.get(key_col))
        rows.append(final)
        details.append({"row_no": pos, "row_name": row_name or f"第 {pos} 条",
                        "source": raw_values, "final": deepcopy(final), "errors": row_errors})
        errors.extend(f"第 {pos} 条：{message}" for message in row_errors)
        if progress and pos % 200 == 0:
            progress(f"校对 {pos} / {len(data['rows'])} 条")
    if not rows:
        errors.append("来源没有记录，请先在对应功能采集后刷新")
    deferred = any(int(f.get("fieldType") or 0) in {9, 17} and not f.get("_options")
                   for _, f, _ in bindings)
    if deferred:
        warnings.append("本地快照没有完整下拉选项，交给中间层后需连接并实时对比云端")
    if not errors and not deferred:
        actions = workflow.compare(headers, rows, mapping, field_by_id, key_col,
                                   target.get("records") or [], row_policy=plan["row_policy"])
        errors.extend(f"第 {a['row_no']} 条：{a.get('message', '')}" for a in actions if a.get("op") == "错误")
    else:
        actions = [{"row_no": i, "op": "待云端比对", "key": _text(row.get(key_col)),
                    "message": "交接后读取最新字段和记录再确认"} for i, row in enumerate(rows, 1)]
    result = {"schema_version": SCHEMA_VERSION, "headers": headers, "rows": rows,
              "mapping": mapping, "key_col": key_col, "details": details, "actions": actions,
              "errors": list(dict.fromkeys(errors)), "warnings": warnings, "plan": plan,
              "target": target, "source_signature": _source_signature(data),
              "evidence": deepcopy(data.get("evidence") or [])}
    if data.get("reference_only"):
        result["reference_only"] = True
        result["warnings"].append("仅测试参考样本；实际录入请在原页面选择数据")
    result["fingerprint"] = _fingerprint(result)
    return result


def confirm_bindings(preview_result, *, dataset, plan, target, roots=None, mappings=None, cancel=None):
    """确认测试通过且仍对应当前数据/规则的绑定；不保存、不录入。"""
    _check(cancel)
    if (preview_result.get("schema_version") != SCHEMA_VERSION or not preview_result.get("rows")
            or preview_result.get("errors")
            or preview_result.get("fingerprint") != _fingerprint(preview_result)):
        raise ProofreadError("临时测试组未通过，请测试成功后再确认绑定")
    expected = _clean(deepcopy(plan))
    expected["row_policy"] = normalize_row_policy(expected.get("row_policy"))
    if grid.is_grid(expected, target):
        # 直接比较 dict 会把 True 和 1、False 和 0 视为相同，坐标和值需同时核对类型。
        current = {**preview_result, "target": target, "plan": expected}
        if preview_result.get("reference_only") is not True or _fingerprint(current) != preview_result["fingerprint"]:
            raise ProofreadError("单元格快照或对应规则已变化，请重新测试")
    elif expected != preview_result.get("plan") or any(
            (preview_result.get("target") or {}).get(key) != target.get(key)
            for key in ("doc_key", "tab_id", "columns", "records")):
        raise ProofreadError("测试后对应规则或目标已变化，请重新测试")
    data = filter_dataset(_automatic_dataset(dataset, target=target, roots=roots, mappings=mappings,
                                             cancel=cancel), expected.get("account_filter"), cancel=cancel)
    signature = _source_signature(data)
    if signature != preview_result.get("source_signature"):
        raise ProofreadError("测试后参考数据已变化，请重新测试")
    _verify_source_evidence(data.get("evidence") or [], cancel=cancel)
    return deepcopy(expected.get("bindings") or [])


def _verify_evidence_file(evidence, *, cancel=None, verify_content=True, journal=False):
    path = Path(evidence["path"])
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise OSError
    exists = path.exists()
    if "exists" in evidence and exists != bool(evidence["exists"]):
        raise OSError
    if not exists:
        if "exists" not in evidence:
            raise OSError
        return
    before = path.stat()
    if evidence.get("properties_only") and (before.st_ctime_ns != evidence.get("ctime_ns")
            or before.st_ino != evidence.get("inode") or before.st_dev != evidence.get("device")
            or before.st_nlink != 1):
        raise OSError
    if (before.st_size != evidence.get("size")
            or before.st_mtime_ns != evidence.get("mtime_ns")
            or (journal and before.st_size)):
        raise OSError
    if verify_content and evidence.get("sha256"):
        digest = hashlib.sha256()
        deadline = time.monotonic() + 60
        with path.open("rb") as stream:
            while True:
                _check(cancel)
                if time.monotonic() > deadline:
                    raise TimeoutError
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
        after = path.stat()
        if (digest.hexdigest() != evidence["sha256"]
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino)):
            raise OSError


def _verify_source_evidence(evidence_items, *, cancel=None, verify_content=True):
    for evidence in evidence_items:
        _check(cancel)
        if not isinstance(evidence, dict) or not evidence.get("path"):
            continue
        try:
            _verify_evidence_file(evidence, cancel=cancel, verify_content=verify_content)
            for suffix in ("wal", "journal"):
                sidecar = evidence.get(suffix)
                if isinstance(sidecar, dict) and sidecar.get("path"):
                    _verify_evidence_file(sidecar, cancel=cancel, verify_content=verify_content,
                                          journal=suffix == "journal")
        except InterruptedError:
            raise
        except TimeoutError:
            raise ProofreadError("来源摘要校验超时，请缩小来源数据范围后重新校对") from None
        except (OSError, ValueError):
            raise ProofreadError("来源数据已变化或不可读，请刷新来源后重新校对") from None


def _configured_pairs(target, *, roots=None, mappings=None):
    from toolbox.tcdoc import field_maps
    if mappings is None:
        from . import sources
        mappings = sources.resolve_roots(roots).get("convert", {}).get(field_maps.CONFIG_KEY, {})
    normalized = field_maps._normalize(mappings)
    pairs = dict(normalized.get(field_maps.WILDCARD) or {})
    pairs.update(normalized.get(field_maps.table_key(target.get("doc_key"), target.get("tab_id"))) or {})
    return pairs


_POST_AUTOMATIC_FIELDS = (
    "作品标题", "发布时间", "发布平台", "发布账号", "作品时长", "作品内容",
    "发布位置", "动态类型", "动态链接(b站)", "作品链接",
)
_AUTOMATIC_FIELDS = {
    "collected": _POST_AUTOMATIC_FIELDS,
    "increment": _POST_AUTOMATIC_FIELDS,
    "tracker_lives": (
        "直播账户", "直播标题", "开始时间", "结束时间", "直播平台", "直播链接1",
    ),
    "music_info": (
        "歌曲名称", "演唱者", "歌曲简介", "完整歌词", "歌曲时长", "作词人",
        "作曲人", "出品方", "首发日期", "语言", "合唱形式", "QQ音乐",
        "网易云音乐", "酷狗音乐", "5sing", "酷我音乐", "汽水音乐", "所属专辑",
    ),
    "tickets": (
        "活动名称", "活动日期", "年份", "城市", "场馆名称", "场馆地址（文本）",
        "活动状态", "活动类型", "舞台环节", "签售环节", "票档价格", "购票链接 1",
    ),
    "shop_taobao": (
        "周边名称", "首发日期", "周边价格", "获取方式", "来源渠道",
    ),
}
_AUTOMATIC_TABLE_LABELS = {
    "collected": "官方动态", "increment": "官方动态", "tracker_lives": "直播记录",
    "music_info": "完整歌曲", "tickets": "线下活动", "shop_taobao": "周边图鉴",
}
# 界面展示的真实取值来源，与各业务转换使用的字段一致；不是可编辑的原始输入。
# 按来源区分，避免「首发日期」等同名自动字段在完整歌曲与周边图鉴间显示错误来源。
_POST_AUTOMATIC_ORIGINS = {
    "作品标题": "本地作品 title（为空取 description 前 80 字）",
    "发布时间": "本地作品 publish_time",
    "发布平台": "本地作品 platform",
    "发布账号": "本地作品 author",
    "作品时长": "本地作品 duration",
    "作品内容": "本地作品 description",
    "发布位置": "云端已有平台/类型分布推断（无本地字段）",
    "动态类型": "云端已有平台/类型分布推断（无本地字段）",
    "动态链接(b站)": "本地作品 _dyn_url（bilibili 动态/opus）",
    "作品链接": "本地作品 _page_url（平台 + 作品 ID 生成）",
}
_AUTOMATIC_ORIGINS = {
    "collected": _POST_AUTOMATIC_ORIGINS,
    "increment": _POST_AUTOMATIC_ORIGINS,
    "tracker_lives": {
        "直播账户": "账号追踪抖音账号 name（去平台后缀）",
        "直播标题": "抖音直播历史场次 title",
        "开始时间": "抖音直播历史场次 start",
        "结束时间": "抖音直播历史场次 end",
        "直播平台": "固定值「抖音」",
        "直播链接1": "已发布投稿 jobs 的 bvid（按录制日期+平台+开播时间匹配）",
    },
    "music_info": {
        "歌曲名称": "导出 歌曲名",
        "演唱者": "导出 歌手",
        "歌曲简介": "导出 歌曲简介（无则同平台 专辑简介）",
        "完整歌词": "导出 歌词 / 完整歌词（清洗后取最长）",
        "歌曲时长": "导出 时长(秒/毫秒)",
        "作词人": "歌词正文/专辑简介署名 metadata.credits",
        "作曲人": "歌词正文/专辑简介署名 metadata.credits",
        "出品方": "导出 发行公司",
        "首发日期": "导出 发行时间",
        "语言": "导出 语种",
        "合唱形式": "由演唱者人数推断",
        "QQ音乐": "导出 URL链接（QQ音乐平台）",
        "网易云音乐": "导出 URL链接（网易云平台）",
        "酷狗音乐": "导出 URL链接（酷狗平台）",
        "5sing": "导出 URL链接（5sing平台）",
        "酷我音乐": "导出 URL链接（酷我平台）",
        "汽水音乐": "导出 URL链接（汽水平台）",
        "所属专辑": "导出 专辑名",
    },
    "tickets": {
        "活动名称": "票务 标题（无票务解析时本地动态标题）",
        "活动日期": "票务 时间 / 本地动态时间",
        "年份": "活动日期前 4 位",
        "城市": "票务 城市",
        "场馆名称": "票务 场馆",
        "场馆地址（文本）": "票务 地址",
        "活动状态": "票务 状态 + 日期推断",
        "活动类型": "标题 / 分类 / 介绍关键词推断",
        "舞台环节": "票务命中舞台规则时固定「含舞台」",
        "签售环节": "演出介绍 + 购票须知提取",
        "票档价格": "场次明细票档名称/价格",
        "购票链接 1": "票务 链接",
    },
    "shop_taobao": {
        "周边名称": "淘宝商品 标题（清洗去前缀/日期）",
        "首发日期": "shopping.taobao_release_date",
        "周边价格": "淘宝商品 价格原文",
        "获取方式": "固定值「整套购买、单独购买」",
        "来源渠道": "淘宝商品 店铺",
    },
}


def _automatic_origin(name, source_id=""):
    origins = _AUTOMATIC_ORIGINS.get(str(source_id or "")) or {}
    if name in origins:
        return origins[name]
    for table_origins in _AUTOMATIC_ORIGINS.values():
        if name in table_origins:
            return table_origins[name]
    return f"{name}（程序自动计算）"


def automatic_source_label(pointer, source_id=""):
    """把自动取值内部指针翻译为真实来源；其它字段路径原样返回。"""
    text = str(pointer or "")
    prefix = "/原自动获取/"
    if text.startswith(prefix):
        name = _unescape(text[len(prefix):])
        return _automatic_origin(name, source_id)
    return text


def automatic_default_catalog():
    """列出内置自动写入字段预览；不读取配置、数据或目标表，不代表已绑定。"""
    rows, seen = [], set()
    for source_id, names in _AUTOMATIC_FIELDS.items():
        table = _AUTOMATIC_TABLE_LABELS.get(source_id, source_id)
        for name in names:
            if (table, name) in seen:
                continue
            seen.add((table, name))
            rows.append({
                "source_id": source_id,
                "table": table,
                "name": name,
                "origin": _automatic_origin(name, source_id),
                "source": "/原自动获取/" + _escape(name),
                "rule": "original",
                "optional": source_id == "tickets" and name == "场馆地址（文本）",
            })
    return rows


def _automatic_dataset(dataset, *, target=None, roots=None, mappings=None, cancel=None):
    """为已知业务成果提供原自动获取的计算字段；不改源记录或合并行。

    只复用旧中间层纯转换，不调用采集/数据库初始化或上传入口。字段目录
    和最终预览共用此函数，因此默认样例与实际交接采用同一套转换。
    图片列、自动备注标记及专项回填不属于普通字段绑定，不进入该映射。
    """
    _check(cancel)
    result = deepcopy(dataset)
    if (target or {}).get("kind") == "grid":
        target = None  # 可复用来源计算字段，不将字母列解释成智能表的业务字段。
    sid = result.get("source_id")
    if sid not in _AUTOMATIC_FIELDS:
        return result
    from toolbox.tcdoc import bridge
    pairs = _configured_pairs(target, roots=roots, mappings=mappings) if target else {}
    def mapped(name):
        return next((column for column, source in pairs.items() if source == name),
                    "" if name in pairs else name)
    index = (bridge._remote_index((target or {}).get("records") or [], field_mapping=pairs)
             if sid in {"collected", "increment"} else {})
    live_options = set()
    if sid == "tracker_lives":
        for record in (target or {}).get("records") or []:
            _check(cancel)
            live_options.update(bridge._split_multi((record.get("values") or {}).get(mapped("直播账户"))))
    for row in result.get("rows") or []:
        _check(cancel)
        if "原自动获取" in row:
            continue
        values = {}
        if sid in {"collected", "increment"} and ("title" in row or "description" in row):
            values = bridge._row_from_group([row], index)
        elif sid == "tracker_lives" and any(k in row for k in ("start", "开播时间")):
            session = dict(row)
            for key, chinese in (("start", "开播时间"), ("end", "结束时间"),
                                 ("title", "标题"), ("room_id", "房间号")):
                if key not in session:
                    session[key] = row.get(chinese)
            context = row.get("_source_context") or {}
            account = str(row.get("account") or row.get("账号") or context.get("账号") or context.get("账户")
                          or context.get("账号归档名称") or "")
            values = bridge._live_row(bridge._live_account_label(account, live_options), session)["values"]
        elif sid == "music_info" and row.get("歌曲名"):
            albums = (result.get("automatic_context") or {}).get("albums") or []
            values = bridge._row_from_song_group([row], albums, bridge.SONG_FALLBACK_COLUMNS)
        elif sid == "tickets" and any(k in row for k in ("标题", "场馆", "演出介绍")):
            candidate = bridge.ticket_candidate(row)
            if candidate:
                values = {
                    "活动名称": candidate.get("name") or "",
                    "活动日期": candidate.get("date") or "",
                    "年份": candidate.get("year") or "",
                    "城市": candidate.get("city") or "",
                    "场馆名称": candidate.get("venue") or "",
                    "场馆地址（文本）": candidate.get("address") or "",
                    "活动状态": candidate.get("status") or "",
                    "活动类型": candidate.get("type") or "",
                    "舞台环节": candidate.get("stage") or "",
                    "签售环节": candidate.get("signing") or "",
                    "票档价格": candidate.get("ticket_price") or "",
                    "购票链接 1": candidate.get("source") or "",
                }
        elif sid == "shop_taobao" and any(k in row for k in ("标题", "商品ID", "本地图片")):
            context = row.get("_source_context") or {}
            shop_name = str(row.get("店铺") or row.get("shop_name")
                            or context.get("父记录标题") or "")
            candidate = bridge.shopping_candidate(row, shop_name)
            values = {
                "周边名称": candidate.get("name") or "",
                "首发日期": candidate.get("date") or "",
                "周边价格": candidate.get("price") or "",
                "获取方式": candidate.get("acquire") or "",
                "来源渠道": candidate.get("author") or "",
            }
        if values:
            allowed = set(_AUTOMATIC_FIELDS[sid])
            row["原自动获取"] = {k: _clean(v) for k, v in values.items()
                                if k in allowed and not k.startswith("_")}
    return result


def default_plan(dataset, target, *, roots=None, mappings=None, cancel=None):
    """将已有自动取值和旧配置变成首次可见、可修改的默认校对方案。

    保存方案由调用方优先载入，本函数从不保存或覆盖方案/旧配置。无明确
    对应的字段保持未勾选；相同末级字段在不同对象中出现时不猜测。
    """
    from toolbox.tcdoc import field_maps, mapping_workflow, openapi
    from . import sources, templates
    _check(cancel)
    target = deepcopy(target or {})
    plan = {"id": "", "name": "原有自动获取默认方案",
            "source_id": str(dataset.get("source_id") or ""),
            "dataset_id": str(dataset.get("id") or ""),
            "target": {k: str(target.get(k) or "") for k in ("doc_key", "doc_name", "tab_id", "tab_name")},
            "bindings": [], "match_field": "", "row_name_source": "",
            "default_origin": "empty", "message": "请先选择有数据的来源和已保存快照的目标表"}
    description = templates.describe(dataset)
    plan.update({key: description.get(key, "") for key in ("template_id", "template_version")})
    if target.get("kind") == "grid":
        plan["target"]["kind"] = "grid"
        plan["message"] = "请选择固定单元格，或指定列标来源与行号来源"
        return plan
    if not target.get("columns"):
        return plan
    if mappings is None:
        mappings = sources.resolve_roots(roots).get("convert", {}).get(field_maps.CONFIG_KEY, {})
    normalized = field_maps._normalize(mappings)
    pairs = dict(normalized.get(field_maps.WILDCARD) or {})
    pairs.update(normalized.get(field_maps.table_key(target.get("doc_key"), target.get("tab_id"))) or {})
    available = fields(dataset, target=target, roots=roots, mappings=mappings, cancel=cancel)
    by_pointer = {item["key"]: item for item in available}
    by_name = {}
    for pointer in by_pointer:
        name = _unescape(pointer.rsplit("/", 1)[-1])
        if name != "*" and not pointer.startswith(("/原自动获取/", "/原有映射结果/")):
            by_name.setdefault(name, []).append(pointer)
    # 已核实的别名只产生可审阅的首次建议，不写回用户历史方案。
    by_alias = {}
    for item in available:
        if item.get("origin") != "template":
            continue
        names = [item.get("label"), item.get("canonical_key")]
        names.extend(_unescape(alias.rsplit("/", 1)[-1]) for alias in item.get("aliases") or []
                     if isinstance(alias, str) and alias.startswith("/"))
        for alias in names:
            if alias:
                by_alias.setdefault(str(alias), set()).add(item["key"])
    explicit = {}
    for name, source in pairs.items():
        if source:
            explicit.setdefault(source, name)
    unresolved, lookup, source_for = [], {}, {}
    for col in target.get("columns") or []:
        _check(cancel)
        name = str(col.get("fieldTitle") or col.get("name") or "")
        fid = str(col.get("fieldID") or col.get("id") or "")
        source = pairs.get(name, name)
        if (not source or not fid or not name
                or int(col.get("fieldType") or col.get("type") or 0) not in openapi.SUPPORTED_TYPES
                or source in explicit and explicit[source] != name):
            continue
        pointer, rule = "", "original"
        # 中间层上下文已经应用过旧配置，禁止重复转换。
        context_pointer = "/原有映射结果/" + _escape(name)
        automatic = "/原自动获取/" + _escape(source)
        if context_pointer in by_pointer and (dataset.get("legacy_sources") or {}).get(name) == source:
            pointer = context_pointer
        elif source.startswith("@"):
            suffix = "/".join(_escape(part) for part in source[1:].split("."))
            candidates = [prefix + suffix for prefix in ("/程序字段/_raw/", "/_raw/", "/", "/raw_data/", "/raw_json/")]
            pointer = next((p for p in candidates if p in by_pointer), "")
            rule = "legacy_raw"
        elif automatic in by_pointer:
            pointer = automatic
        else:
            if name not in pairs and len(by_alias.get(source, set())) == 1:
                pointer = next(iter(by_alias[source]))
            for p in ("/" + _escape(source), "/程序字段/" + _escape(source)):
                if not pointer and p in by_pointer:
                    pointer = p
                    break
            if not pointer and len(by_name.get(source, [])) == 1:
                pointer = by_name[source][0]
        if not pointer:
            if name in pairs:
                unresolved.append(name)
            continue
        # 当前桌面一个来源字段对应一目标列；严格保留旧首条优先。
        if pointer in source_for.values():
            continue
        definition = by_pointer[pointer]
        metadata = {key: definition[key] for key in ("canonical_key", "template_version") if definition.get(key)}
        if description.get("template_id"):
            metadata["template_id"] = description["template_id"]
        plan["bindings"].append({"source": pointer, "target": fid, "rule": rule, "argument": "", **metadata})
        lookup[name], source_for[name] = fid, pointer
    by_id = {str(c.get("fieldID") or c.get("id")): c for c in target["columns"]}
    stable = [name for name in lookup if _stable_identity(source_for[name], by_pointer[source_for[name]])]
    wanted = mapping_workflow.suggest_key(stable, lookup, by_id)
    plan["match_field"] = lookup.get(wanted, "")
    plan["row_name_source"] = next((source_for[n] for n in ("作品标题", "直播标题", "歌曲名称", "标题") if n in source_for), source_for.get(wanted, ""))
    has_automatic = any(b["source"].startswith(("/原自动获取/", "/原有映射结果/")) for b in plan["bindings"])
    plan["default_origin"] = "legacy_config" if pairs else ("automatic" if has_automatic else "same_name")
    plan["message"] = ("已带入原字段配置和自动获取值，可直接校对、调整" if pairs else
                       "已带入原自动获取值和同名对应，可直接校对、调整" if has_automatic else
                       "未找到旧字段配置，已带入唯一同名对应；其余字段请手动选择")
    plan["unresolved_defaults"] = unresolved
    if unresolved:
        plan["message"] += f"；{len(unresolved)} 个原配置列在当前来源未找到字段，未自动勾选"
    return plan


def _stable_identity(pointer, definition=None):
    """只建议记录 ID/业务链接；标题、账户昵称和房间号不能代替记录身份。"""
    name = _unescape(str(pointer).rsplit("/", 1)[-1]).casefold().replace("_", "")
    canonical = str((definition or {}).get("canonical_key") or "").rsplit("/", 1)[-1].casefold().replace("_", "")
    if any(part in name for part in ("author", "account", "room", "avatar", "cover", "作者", "账户", "账号", "房间", "封面", "头像")):
        return False
    exact = {"id", "编号", "唯一标识", "唯一编号", "recordid", "videoid", "songid", "albumid",
             "bvid", "awemeid", "statusid", "直播id", "作品id", "动态id", "视频id", "歌曲id"}
    return (name in exact or canonical in exact
            or any(part in name for part in ("作品链接", "动态链接", "歌曲链接", "直播链接", "活动链接"))
            or name in {"url", "rawurl", "videourl", "songurl", "link"})


def legacy_plan(target, rows, *, roots=None, mappings=None):
    """将既有程序字段/@原始字段映射接入校对页，不改写旧配置。

    原 field_maps 继续是旧流程的逻辑 owner。这里只读现有配置，复用其
    优先级、默认同名、不写及 raw_value 规则；生成独立的新方案作为起点。
    显式映射同一来源时按旧逻辑仅保留第一列，避免兼容时重复写入。
    """
    from toolbox.tcdoc import field_maps, openapi
    from . import sources
    target = deepcopy(target or {})
    if target.get("kind") == "grid":
        raise ProofreadError("普通表格须按单元格坐标校对，不能套用原有智能表格映射")
    key, tab = str(target.get("doc_key") or ""), str(target.get("tab_id") or "")
    if mappings is None:
        mappings = sources.resolve_roots(roots).get("convert", {}).get(field_maps.CONFIG_KEY, {})
    normalized = field_maps._normalize(mappings)
    pairs = dict(normalized.get(field_maps.WILDCARD) or {})
    pairs.update(normalized.get(field_maps.table_key(key, tab)) or {})
    columns = []
    for col in target.get("columns") or []:
        if not isinstance(col, dict):
            continue
        columns.append({**col, "fieldID": str(col.get("fieldID") or col.get("id") or ""),
                        "fieldTitle": str(col.get("fieldTitle") or col.get("name") or ""),
                        "fieldType": int(col.get("fieldType") or col.get("type") or 0)})
    selected, used = [], set()
    # 与 field_maps.target 一致：配置先后决定显式来源的唯一目标，
    # 即便第一目标列已被删除，也不能擅自回退到第二列或同名列。
    explicit_targets = {}
    for name, source in pairs.items():
        if source:
            explicit_targets.setdefault(source, name)
    clean_rows = [_clean(deepcopy(row)) for row in rows or [] if isinstance(row, dict)]
    for col in columns:
        name, fid = col["fieldTitle"], col["fieldID"]
        source = pairs.get(name, name)
        if (not source or source in used or not fid
                or col["fieldType"] not in openapi.SUPPORTED_TYPES):
            continue
        if source in explicit_targets and explicit_targets[source] != name:
            continue
        if not source.startswith("@") and not any(source in row for row in clean_rows):
            continue
        used.add(source)
        selected.append((name, source, fid))
    adapted = []
    for row in clean_rows:
        values = {}
        for name, source, _ in selected:
            values[name] = (field_maps.raw_value(row.get("_raw") or row.get("raw_data") or {}, source)
                            if source.startswith("@") else row.get(source))
        adapted.append({"原有映射结果": values, "程序字段": row})
    dataset = {"id": "bridge_context", "name": "中间层当前候选",
               "source_id": "bridge_context", "source_name": "中间层当前候选",
               "function_path": "腾讯文档 / 中间层同步", "format": "内存记录",
               "status": "ready" if adapted else "empty",
               "message": "已沿用原有字段映射逻辑；新方案保存不修改旧配置",
               "rows": adapted, "evidence": [],
               "legacy_sources": {name: source for name, source, _ in selected}}
    bindings = [{"source": "/原有映射结果/" + _escape(name), "target": fid,
                 "rule": "original", "argument": ""} for name, _, fid in selected]
    by_id = {c["fieldID"]: c for c in columns}
    lookup = {name: fid for name, _, fid in selected}
    from toolbox.tcdoc import mapping_workflow
    wanted = mapping_workflow.suggest_key(list(lookup), lookup, by_id)
    plan = {"id": "", "name": "沿用原有字段对应",
            "source_id": dataset["source_id"], "dataset_id": dataset["id"],
            "target": {k: str(target.get(k) or "") for k in ("doc_key", "doc_name", "tab_id", "tab_name")},
            "bindings": bindings, "match_field": lookup.get(wanted, ""),
            "row_name_source": "/原有映射结果/" + _escape(wanted) if wanted else ""}
    return {"dataset": dataset, "plan": plan}

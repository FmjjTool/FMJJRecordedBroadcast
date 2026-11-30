"""校对层 L3 契约，桌面只消费普通 dict，业务逻辑不依赖 Qt。

来源返回多个逻辑数据集；数据集保留嵌套 rows 与 evidence。fields 对完整
数据集发现 JSON Pointer 字段（/* 表示数组元素，~2 转义字面星号）。
preview 只生成原值/最终值和本地快照比较；handoff 冻结后交给既有
mapping_workflow，连接、实时比对、刷新门禁及写确认仍由原中间层负责。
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


def delete_plan(identifier, *, root=None):
    from . import store
    return store.delete_plan(identifier, root=root)


def load_source(source_id, *, roots=None, cancel=None, progress=None):
    from . import sources
    result = sources.load_source(source_id, roots=roots, cancel=cancel, progress=progress)
    last_progress = 0.0

    def notify(message, *, force=False):
        nonlocal last_progress
        now = time.monotonic()
        if progress is not None and (force or now - last_progress >= 0.2):
            sources._notify(progress, message)
            last_progress = now

    for number, dataset in enumerate(result, 1):
        _check(cancel)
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


def value_at(row, pointer):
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
                return None
            return [visit(child, tail) for child in node]
        key = _unescape(part)
        return visit(node.get(key), tail) if isinstance(node, dict) and key in node else None

    return visit(row, pointer[1:].split("/"))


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
    """遍历全部记录发现字段；样例只影响显示，不限制可用字段数量。"""
    rows = _automatic_dataset(dataset, target=target, roots=roots, mappings=mappings, cancel=cancel).get("rows") or []
    found = OrderedDict()
    for row in rows:
        _check(cancel)
        present = set()

        def walk(node, pointer, labels, depth=0):
            _check(cancel)
            if depth > 40:
                raise ProofreadError("字段嵌套超过 40 层，请先整理来源数据")
            if pointer:
                item = found.setdefault(pointer, {"key": pointer, "label": " / ".join(labels),
                                                   "kinds": set(), "sample": "",
                                                   "present": 0, "total": len(rows)})
                item["kinds"].add(_kind(node))
                if item["sample"] == "" and node is not None:
                    sample = _text(node)
                    item["sample"] = sample[:200] + ("…" if len(sample) > 200 else "")
                if pointer not in present:
                    item["present"] += 1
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

        walk(row, "", [])
    result = []
    for item in found.values():
        kinds = item.pop("kinds") - {"空值"}
        item["kind"] = " / ".join(sorted(kinds)) or "空值"
        result.append(item)
    return result


def apply_rule(value, rule="original", argument=""):
    if rule not in RULES:
        raise ProofreadError("处理规则已失效，请重新选择")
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
    from toolbox.tcdoc import config as tc_cfg, openapi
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
    records = {}
    for row in by_table.get("rows", []):
        _check(cancel)
        pair = (str(row.get("doc_key") or ""), str(row.get("tab_id") or ""))
        records.setdefault(pair, []).append({"recordID": str(row.get("record_id") or ""),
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
        result.append({"doc_key": key, "doc_name": doc_names.get(key, key),
                       "tab_id": tab, "tab_name": str(sheet.get("tab_name") or tab),
                       "columns": openapi.normalize_fields(normalized),
                       "records": records.get((key, tab), []),
                       "writable": key == openapi.WRITABLE_DOC_KEY and tab in openapi.WRITABLE_TAB_IDS,
                       "snapshot_only": True, "fetched_at": sheet.get("fetched_at") or ""})
    return result


def _fingerprint(payload):
    target = payload.get("target") or {}
    return _digest({key: payload.get(key) for key in ("schema_version", "headers", "rows",
                      "mapping", "key_col", "source_signature", "plan", "evidence", "errors")} | {
        "target": {k: target.get(k) for k in ("doc_key", "tab_id", "columns")}})


def preview(dataset, plan, target, *, roots=None, mappings=None, cancel=None, progress=None):
    from toolbox.tcdoc import mapping_workflow as workflow, openapi
    data = _automatic_dataset(dataset, target=target, roots=roots, mappings=mappings, cancel=cancel)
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
    if any(selected_target.get(k) != target.get(k) for k in ("doc_key", "tab_id")):
        errors.append("方案的目标表已变化，请重新选择并校对")
    columns = target.get("columns") or []
    field_by_id = {str(f.get("fieldID")): f for f in columns if f.get("fieldID")}
    all_fields = {f["key"] for f in fields(data, cancel=cancel)}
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
    rows, details = [], []
    for pos, original in enumerate(data.get("rows") or [], 1):
        _check(cancel)
        final, raw_values, row_errors = {}, {}, []
        for binding, field, title in bindings:
            value = value_at(original, binding["source"])
            raw_values[title] = deepcopy(value)
            try:
                value = apply_rule(value, binding.get("rule", "original"), str(binding.get("argument") or ""))
                # 文本字段保留对象/数组的完整 JSON，避免 Python repr 或原 API 的标量丢失。
                if int(field.get("fieldType") or 0) == 1 and isinstance(value, (dict, list)):
                    value = _json(value)
                # 本地字段快照不含下拉选项；交接后由实时字段校验，不猜测选项。
                deferred = int(field.get("fieldType") or 0) in {9, 17} and not field.get("_options")
                if not deferred:
                    ok, reason = openapi.encode_value(field, value)
                    if not ok:
                        raise ProofreadError(str(reason))
                final[title] = value
            except (ValueError, TypeError, OverflowError) as exc:
                row_errors.append(f"「{title}」：{exc}")
        name_source = plan.get("row_name_source")
        row_name = _text(value_at(original, name_source)) if name_source else _text(final.get(key_col))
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
              "target": target, "source_signature": _digest({"id": data.get("id"),
                       "rows": data.get("rows") or [], "evidence": data.get("evidence") or []}),
              "evidence": deepcopy(data.get("evidence") or [])}
    result["fingerprint"] = _fingerprint(result)
    return result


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


def validate_handoff(payload, *, cancel=None, verify_content=True):
    from toolbox.tcdoc import openapi
    normalize_row_policy((payload.get("plan") or {}).get("row_policy"))
    if payload.get("schema_version") != SCHEMA_VERSION or not payload.get("rows"):
        raise ProofreadError("校对结果不完整，请重新生成预览")
    if payload.get("errors"):
        raise ProofreadError("校对结果仍有错误，请修正后重新预览")
    if payload.get("fingerprint") != _fingerprint(payload):
        raise ProofreadError("校对结果或规则已变化，请重新预览并确认")
    for evidence in payload.get("evidence") or []:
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
    target = payload.get("target") or {}
    try:
        openapi.validate_write_scope(target.get("doc_key", ""), target.get("tab_id", ""))
    except openapi.ApiError:
        raise ProofreadError("此目标仅可校对预览，当前不在允许写入范围内") from None
    return True


def handoff(preview_result, *, cancel=None):
    validate_handoff(preview_result, cancel=cancel)
    return deepcopy(preview_result)


def _configured_pairs(target, *, roots=None, mappings=None):
    from toolbox.tcdoc import field_maps
    if mappings is None:
        from . import sources
        mappings = sources.resolve_roots(roots).get("convert", {}).get(field_maps.CONFIG_KEY, {})
    normalized = field_maps._normalize(mappings)
    pairs = dict(normalized.get(field_maps.WILDCARD) or {})
    pairs.update(normalized.get(field_maps.table_key(target.get("doc_key"), target.get("tab_id"))) or {})
    return pairs


def _automatic_dataset(dataset, *, target=None, roots=None, mappings=None, cancel=None):
    """为已知业务成果提供原自动获取的计算字段；不改源记录或合并行。

    只复用旧中间层纯转换，不调用采集/数据库初始化或上传入口。字段目录
    和最终预览共用此函数，因此默认样例与实际交接采用同一套转换。
    """
    _check(cancel)
    result = deepcopy(dataset)
    sid = result.get("source_id")
    if sid not in {"collected", "increment", "tracker_lives", "music_info"}:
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
            account = str(row.get("账号") or context.get("账号") or context.get("账户")
                          or context.get("账号归档名称") or "")
            values = bridge._live_row(bridge._live_account_label(account, live_options), session)["values"]
        elif sid == "music_info" and row.get("歌曲名"):
            albums = (result.get("automatic_context") or {}).get("albums") or []
            values = bridge._row_from_song_group([row], albums, bridge.SONG_FALLBACK_COLUMNS)
        if values:
            row["原自动获取"] = {k: _clean(v) for k, v in values.items() if not k.startswith("_")}
    return result


def default_plan(dataset, target, *, roots=None, mappings=None, cancel=None):
    """将已有自动取值和旧配置变成首次可见、可修改的默认校对方案。

    保存方案由调用方优先载入，本函数从不保存或覆盖方案/旧配置。无明确
    对应的字段保持未勾选；相同末级字段在不同对象中出现时不猜测。
    """
    from toolbox.tcdoc import field_maps, mapping_workflow, openapi
    from . import sources
    _check(cancel)
    target = deepcopy(target or {})
    plan = {"id": "", "name": "原有自动获取默认方案",
            "source_id": str(dataset.get("source_id") or ""),
            "dataset_id": str(dataset.get("id") or ""),
            "target": {k: str(target.get(k) or "") for k in ("doc_key", "doc_name", "tab_id", "tab_name")},
            "bindings": [], "match_field": "", "row_name_source": "",
            "default_origin": "empty", "message": "请先选择有数据的来源和已保存快照的目标表"}
    if not dataset.get("rows") or not target.get("columns"):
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
            for p in ("/" + _escape(source), "/程序字段/" + _escape(source)):
                if p in by_pointer:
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
        plan["bindings"].append({"source": pointer, "target": fid, "rule": rule, "argument": ""})
        lookup[name], source_for[name] = fid, pointer
    by_id = {str(c.get("fieldID") or c.get("id")): c for c in target["columns"]}
    wanted = mapping_workflow.suggest_key(list(lookup), lookup, by_id)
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


def legacy_plan(target, rows, *, roots=None, mappings=None):
    """将既有程序字段/@原始字段映射接入校对页，不改写旧配置。

    原 field_maps 继续是旧流程的逻辑 owner。这里只读现有配置，复用其
    优先级、默认同名、不写及 raw_value 规则；生成独立的新方案作为起点。
    显式映射同一来源时按旧逻辑仅保留第一列，避免兼容时重复写入。
    """
    from toolbox.tcdoc import field_maps, openapi
    from . import sources
    target = deepcopy(target or {})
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

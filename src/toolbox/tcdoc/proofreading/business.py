"""Freeze reviewed business uploads without changing the legacy field-map store.

This Qt-free L3 module owns only in-memory schema version 1 plans. It performs
no cloud writes, credential reads, collection, download, or persistent writes.
Legacy defaults are read once by create_request; all later stages use frozen
field IDs and values. The existing business writer owns locking and writes.
"""
from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
import uuid

from .contracts import ProofreadError, normalize_row_policy
from . import matching, service

VERSION = 1
KIND = "business_upload"
PLAN_TTL = 60 * 60
OFFICIAL_DOC = "DRnd3bkhkQUR1aEJr"
PROFILE_TABS = matching.PROFILE_TABS
NEW_OPTION_TITLES = frozenset({"发布账号", "发布平台", "动态类型", "发布位置"})
_CST = timezone(timedelta(hours=8))
_IMAGE_LIMIT = 20 * 1024 * 1024


def _check(cancel):
    if cancel and cancel():
        raise InterruptedError("校对已取消")


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        raise ProofreadError("校对计划含不可冻结的数据，请重新准备来源") from None


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _fingerprint(value):
    return _digest({k: v for k, v in value.items() if k != "fingerprint"})


def _target(target, profile):
    target = service._clean(deepcopy(target or {}))
    if profile not in PROFILE_TABS:
        raise ProofreadError("此表不支持业务上传")
    if (target.get("doc_key"), target.get("tab_id")) != (OFFICIAL_DOC, PROFILE_TABS[profile]):
        raise ProofreadError("业务类型与允许写入的目标表不一致")
    return target


def _fields(raw_fields):
    out, ids, titles = [], set(), set()
    for raw in raw_fields or []:
        if not isinstance(raw, dict):
            raise ProofreadError("目标字段快照格式异常")
        fid = str(raw.get("fieldID") or raw.get("id") or "")
        title = str(raw.get("fieldTitle") or raw.get("name") or "")
        try:
            kind = int(raw.get("fieldType") or raw.get("type") or 0)
        except (TypeError, ValueError, OverflowError):
            raise ProofreadError("目标字段类型异常") from None
        if not fid or not title or fid in ids or title in titles:
            raise ProofreadError("目标字段缺少唯一身份或存在同名列，请重新读取")
        ids.add(fid)
        titles.add(title)
        options = raw.get("_options")
        if not isinstance(options, list):
            options = next((block.get("options") for key, block in raw.items()
                            if str(key).startswith("property") and isinstance(block, dict)
                            and isinstance(block.get("options"), list)), [])
        clean_options = []
        for option in options:
            if not isinstance(option, dict):
                raise ProofreadError("目标字段选项快照格式异常")
            clean_options.append(service._clean({key: option.get(key) for key in
                                ("id", "text", "style") if key in option}))
        out.append({"fieldID": fid, "fieldTitle": title, "fieldType": kind,
                    "_options": clean_options})
    if not out:
        raise ProofreadError("目标表没有可校对的字段快照")
    return out


def _image_origin(path, cancel=None, *, root=None):
    """经受管文件读取核对原图。转码成 PNG 的附件也必须绑定原图内容。"""
    from ..import_local import _ImageOperation, _read_media, ImportErrorDetail
    path = Path(path)
    if not path.is_absolute() or str(path).startswith(('\\', '//')):
        raise ProofreadError('附件必须是已准备好的本地图片')
    root = Path(root or path.parent)
    try:
        data = _read_media(path, root, _ImageOperation(lambda: _check(cancel)))
    except (OSError, ImportErrorDetail) as exc:
        _check(cancel)
        raise ProofreadError('附件已变化或路径不安全，请重新准备') from exc
    return {'path': str(path), 'media_root': str(root), 'origin_size': len(data),
            'origin_digest': hashlib.sha256(data).hexdigest()}


def check_image(snapshot, cancel=None):
    origin = _image_origin(snapshot['path'], cancel, root=snapshot.get('media_root'))
    if any(origin[key] != snapshot.get(key) for key in origin):
        raise ProofreadError('校对后附件发生变化，请重新准备后校对')


def _snapshot_image(image, cancel=None):
    _check(cancel)
    try:
        data = image.read_verified()
        if not isinstance(data, bytes) or not 0 < len(data) <= _IMAGE_LIMIT:
            raise ProofreadError("附件内容无效或超过 20 MiB")
        digest = hashlib.sha256(data).hexdigest()
        if digest != str(image.digest) or len(data) != int(image.size):
            raise ProofreadError("附件摘要与已准备内容不一致")
        result = _image_origin(image.path, cancel, root=getattr(image, "media_root", None))
        result.update({"size": len(data), "digest": digest, "mime": str(image.mime),
                       "name": str(image.upload_name), "selected": True})
        if any(c in result["name"] for c in '\r\n"'):
            raise ProofreadError("图片文件名不能安全上传")
        if getattr(image, "data", None) is not None:
            result["data_b64"] = base64.b64encode(data).decode("ascii")
        return result
    except (OSError, AttributeError, TypeError, ValueError, RuntimeError):
        raise ProofreadError("已准备的附件不可读，请重新准备后校对") from None


def _restore_image(snapshot, cancel=None):
    from toolbox.tcdoc.import_local import LocalImage
    _check(cancel)
    try:
        check_image(snapshot, cancel)
        data = (base64.b64decode(snapshot["data_b64"], validate=True)
                if "data_b64" in snapshot else None)
        image = LocalImage(Path(snapshot["path"]), int(snapshot["size"]),
                           str(snapshot["digest"]), str(snapshot["mime"]),
                           data=data, name=str(snapshot["name"]), media_root=Path(snapshot["media_root"]))
        image.read_verified()
        return image
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        raise ProofreadError("校对后附件缺失、发生变化或不可读，请重新校对") from None


def _source_key(record, profile):
    from toolbox.tcdoc import import_pending as pending
    columns = record.get("columns") if profile == "posts" else record
    columns = columns or {}
    key = str(record.get("key") or "")
    if profile == "posts":
        derived = pending.link_key(str(columns.get("作品链接") or columns.get("动态链接(b站)") or ""))
        if not derived or key and key != derived:
            raise ProofreadError("来源缺少稳定原帖身份或身份与内容不一致")
        return derived
    derived = pending.live_key(columns)
    if not str(columns.get("直播标题") or "").strip() or not str(columns.get("开始时间") or "").strip():
        raise ProofreadError("直播来源缺少稳定的标题与开始日期")
    if key and key != derived:
        raise ProofreadError("直播来源身份与内容不一致")
    return derived


def create_request(target, records, *, profile="posts", source="批量上传",
                   fields=None, roots=None, mappings=None, cancel=None):
    """Read legacy defaults once, freezing prepared records and local attachments."""
    from toolbox.tcdoc import bridge
    _check(cancel)
    target = _target(target, profile)
    if profile not in ('posts', 'lives'):
        raise ProofreadError('请从该表的业务入口使用内置校对与已关联方案')
    target["columns"] = _fields(fields if fields is not None else target.get("columns"))
    if not isinstance(records, (list, tuple)) or not records:
        raise ProofreadError("请选择需要校对的业务记录")
    pairs = service._configured_pairs(target, roots=roots, mappings=mappings)
    mapped = lambda name: next((column for column, value in pairs.items() if value == name),
                               "" if name in pairs else name)
    by_title = {field["fieldTitle"]: field for field in target["columns"]}
    attachment_targets = {}
    for role, semantic in (("cover", "封面图"), ("comment", "评论区图片")):
        field = by_title.get(mapped(semantic)) if profile == "posts" else None
        attachment_targets[role] = field["fieldID"] if field and field["fieldType"] == 5 else ""
    remark_title = next((column for column, value in pairs.items()
                         if value in bridge.REMARK_ALIASES and column in by_title), "")
    if not remark_title:
        remark_title = next((name for name in bridge.REMARK_ALIASES
                             if name not in pairs and name in by_title), "")
    remark_field = by_title.get(remark_title)
    if remark_field and remark_field["fieldType"] != 1:
        remark_field = None
    now = datetime.now(_CST)
    frozen, flat_rows, keys = [], [], set()
    for record in records:
        _check(cancel)
        if not isinstance(record, dict) or record.get("_existing"):
            raise ProofreadError("此校对业务只允许新增，不能接管已有行图片追加")
        key = _source_key(record, profile)
        if key in keys:
            raise ProofreadError("本批来源身份重复，请先核对候选记录")
        keys.add(key)
        columns = service._clean(deepcopy(record.get("columns") or {} if profile == "posts" else record))
        columns.pop("_images", None)
        columns.pop("_comment_images", None)
        columns["_raw"] = service._clean(deepcopy(record.get("_raw") or columns.get("_raw") or {}))
        if remark_field:
            base = next((columns.get(name) for name in bridge.REMARK_ALIASES if columns.get(name)),
                        columns.get(remark_title))
            mark = bridge.append_auto_remark(base, now=now)
            semantic = pairs.get(remark_title, remark_title)
            columns[semantic] = mark
        source_id = _digest({"profile": profile, "key": key})
        title = str(columns.get("作品标题" if profile == "posts" else "直播标题") or key)
        attachments = {"cover": [], "comment": []}
        if profile == "posts":
            if not record.get("_comment_images_prepared"):
                raise ProofreadError("请在校对前准备好评论区图片")
            for role, name in (("cover", "_images"), ("comment", "_comment_images")):
                attachments[role] = [_snapshot_image(image, cancel) for image in record.get(name) or []]
        item = {"source_id": source_id, "key": key, "title": title, "columns": columns,
                "attachments": attachments, "missing_slots": service._clean(record.get("missing_slots") or []),
                "expected_images": int(record.get("expected_images") or len(attachments["cover"])),
                "comment_note": str(record.get("comment_note") or "")}
        item["source_fingerprint"] = _digest(item)
        frozen.append(item)
        flat_rows.append(columns)
    # Freeze the already-read effective pairs; do not read config a second time.
    legacy = service.legacy_plan(target, flat_rows, roots=roots, mappings={"*": pairs})
    dataset = legacy["dataset"]
    dataset["id"] = "business_upload"
    dataset["source_id"] = "business_upload"
    dataset["name"] = "已选择的业务上传记录"
    dataset["source_name"] = str(target.get("source_name") or source)
    dataset["function_path"] = str(target.get("function_path") or
                                  ("资产库 / 单条作品" if "资产" in str(source) else "腾讯文档 / 中间层同步"))
    for row, item in zip(dataset["rows"], frozen):
        row["来源记录身份"] = item["source_id"]
    plan = legacy["plan"]
    plan["row_policy"] = normalize_row_policy(add_only=True)
    plan.update({"source_id": dataset["source_id"], "dataset_id": dataset["id"]})
    by_id = {field["fieldID"]: field for field in target["columns"]}
    link_ids = {field["fieldID"] for field in target["columns"] if field["fieldType"] == 8}
    if profile == "posts" and plan.get("match_field") not in link_ids:
        plan["match_field"] = next((binding["target"] for binding in plan["bindings"]
                                     if binding["target"] in link_ids), "")
    title_pointer = next((binding["source"] for binding in plan["bindings"]
                          if by_id[binding["target"]]["fieldTitle"] in ("作品标题", "直播标题")), "")
    if title_pointer:
        plan["row_name_source"] = title_pointer
    created = time.time()
    request = {"kind": KIND, "version": VERSION, "request_id": uuid.uuid4().hex,
               "target": target, "profile": profile, "source": str(source),
               "intent": "add_only", "dataset": dataset, "plan": plan, "records": frozen,
               "remark_field_id": remark_field["fieldID"] if remark_field else "",
               "attachment_targets": attachment_targets, "created_at": created,
               "expires_at": created + PLAN_TTL}
    request["fingerprint"] = _fingerprint(request)
    return request


def _validate_request(request, cancel=None):
    _check(cancel)
    if not isinstance(request, dict) or request.get("kind") != KIND or request.get("version") != VERSION:
        raise ProofreadError("业务校对请求无效，请从原功能重新打开")
    if request.get("fingerprint") != _fingerprint(request):
        raise ProofreadError("业务来源或附件计划已变化，请重新准备后校对")
    _target(request.get("target"), request.get("profile"))
    try:
        if not math.isfinite(request["expires_at"]) or time.time() >= request["expires_at"]:
            raise ProofreadError("业务校对会话已过期，请重新准备并校对")
    except (KeyError, TypeError):
        raise ProofreadError("业务校对会话时间无效") from None
    return True


def local_preview(request, plan, *, attachment_targets=None, cancel=None):
    """Freeze reviewed field values while deferring option encoding to cloud preview."""
    from toolbox.tcdoc import openapi
    from .contracts import RULES, SCHEMA_VERSION
    _validate_request(request, cancel)
    target, plan = deepcopy(request["target"]), service._clean(deepcopy(plan or {}))
    if plan.get("account_filter"):
        raise ProofreadError("本次业务记录已冻结；请回原来源重新选择账号和记录后再校对")
    plan["row_policy"] = normalize_row_policy(plan.get("row_policy"), add_only=True)
    dataset = request["dataset"]
    errors, warnings, headers, mapping, bindings = [], [], [], {}, []
    selected_target = plan.get("target") or {}
    if any(selected_target.get(key) != target.get(key) for key in ("doc_key", "tab_id")):
        errors.append("方案的目标表已变化，请重新选择并校对")
    if any(plan.get(key) != dataset.get(actual) for key, actual in
           (("source_id", "source_id"), ("dataset_id", "id"))):
        errors.append("方案的数据来源已变化，请重新打开业务校对")
    by_id = {field["fieldID"]: field for field in target["columns"]}
    available = {field["key"] for field in service.fields(dataset, cancel=cancel)}
    for binding in plan.get("bindings") or []:
        _check(cancel)
        fid, pointer = str(binding.get("target") or ""), binding.get("source")
        field = by_id.get(fid)
        if pointer not in available or field is None:
            errors.append("字段对应已失效，请重新选择来源字段和目标列")
            continue
        title = field["fieldTitle"]
        if fid in mapping.values() or title in mapping:
            errors.append("目标列重复，请每列保留一条对应关系")
            continue
        if field["fieldType"] not in openapi.SUPPORTED_TYPES:
            errors.append(f"目标列「{title}」是只读或暂不支持的类型，请取消对应")
            continue
        if binding.get("rule", "original") not in RULES:
            errors.append("处理规则已失效，请重新选择")
            continue
        headers.append(title)
        mapping[title] = fid
        bindings.append((binding, field, title))
    key_col = next((title for title, fid in mapping.items() if fid == plan.get("match_field")), "")
    if not bindings or not key_col:
        errors.append("请选择字段对应和已对应的唯一标识列")
    regex_values = service._regex_values(dataset, bindings, cancel=cancel)
    rows, details = [], []
    for index, original in enumerate(dataset.get("rows") or [], 1):
        _check(cancel)
        final, raw_values, row_errors = {}, {}, []
        for binding, field, title in bindings:
            raw = service.value_at(original, binding["source"])
            raw_values[title] = deepcopy(raw)
            try:
                if title in regex_values:
                    converted = regex_values[title][index - 1]
                    if converted.get("error"):
                        raise ProofreadError(converted["error"])
                    value = converted.get("value")
                else:
                    value = service.apply_rule(raw, binding.get("rule", "original"),
                        str(binding.get("argument") or ""), cancel=cancel)
                if field["fieldType"] == 1 and isinstance(value, (dict, list)):
                    value = _json(value)
                _encoded, missing = _encode(field, value, request["profile"])
                if missing:
                    warnings.append("本批含待新增下拉选项，交给中间层后须逐批明确确认")
                final[title] = value
            except (ValueError, TypeError, OverflowError) as exc:
                row_errors.append(f"「{title}」：{exc}")
        name_pointer = plan.get("row_name_source")
        row_name = service._text(service.value_at(original, name_pointer)) if name_pointer else service._text(final.get(key_col))
        rows.append(final)
        details.append({"row_no": index, "row_name": row_name or f"第 {index} 条",
                        "source": raw_values, "final": deepcopy(final), "errors": row_errors})
        errors.extend(f"第 {index} 条：{message}" for message in row_errors)
    result = {"schema_version": SCHEMA_VERSION, "headers": headers, "rows": rows,
              "mapping": mapping, "key_col": key_col, "details": details,
              "actions": [{"row_no": i, "op": "待云端比对", "key": service._text(row.get(key_col)),
                           "message": "交接后读取最新字段和记录，仅新增或跳过"}
                          for i, row in enumerate(rows, 1)],
              "errors": errors, "warnings": list(dict.fromkeys(warnings)), "plan": plan,
              "target": target, "source_signature": _digest(dataset), "evidence": []}
    choices = deepcopy(request["attachment_targets"] if attachment_targets is None else attachment_targets)
    choices = {role: str(choices.get(role) or "") for role in ("cover", "comment")}
    by_id = {field["fieldID"]: field for field in request["target"]["columns"]}
    for role, fid in choices.items():
        if fid and (fid not in by_id or by_id[fid]["fieldType"] != 5):
            result["errors"].append("附件目标不是当前表的图片字段，请重新选择")
        if fid and request["profile"] != "posts":
            result["errors"].append("直播业务不支持图片附件")
    if choices["cover"] and choices["cover"] == choices["comment"]:
        result["errors"].append("封面图与评论区图片不能对应同一个目标字段")
    match = str(plan.get("match_field") or "")
    match_field = by_id.get(match) or {}
    if request["profile"] == "posts" and match_field.get("fieldType") != 8:
        result["errors"].append("官方动态必须用已对应的原帖链接字段作为唯一标识")
    if len(result.get("rows") or []) != len(request["records"]):
        result["errors"].append("校对记录数量与冻结来源不一致，请重新打开")
    for detail, record in zip(result.get("details") or [], request["records"]):
        detail["source_id"] = record["source_id"]
        detail["attachments"] = {role: {"target": choices[role],
                                  "selected": len(record["attachments"][role]) if choices[role] else 0,
                                  "files": [{key: image.get(key) for key in ("name", "size", "digest")}
                                            for image in record["attachments"][role]]}
                                 for role in ("cover", "comment")}
        detail["missing_slots"] = deepcopy(record["missing_slots"])
        detail["comment_note"] = record["comment_note"]
    result["kind"] = KIND
    match_fields = {"key_field_id": match, "title_field_id": "", "date_field_id": ""}
    if request["profile"] == "lives":
        bound = [(binding, field) for binding, field, _title in bindings]
        text_fields = [field for _binding, field in bound if field["fieldType"] == 1]
        date_fields = [field for _binding, field in bound if field["fieldType"] == 4]
        title = (match_field if match_field.get("fieldType") == 1 else None)
        if title is None:
            title = next((field for binding, field in bound
                          if field["fieldType"] == 1 and binding["source"] == plan.get("row_name_source")), None)
        if title is None:
            title = next((field for binding, field in bound
                          if binding["source"].rsplit("/", 1)[-1] == "直播标题"), None)
        if title is None:
            title = next((field for field in text_fields if field["fieldTitle"] == "直播标题"), None)
        date = (match_field if match_field.get("fieldType") == 4 else None)
        if date is None:
            date = next((field for binding, field in bound
                         if binding["source"].rsplit("/", 1)[-1] == "开始时间"), None)
        if date is None:
            date = next((field for field in date_fields if field["fieldTitle"] == "开始时间"), None)
        if date is None and len(date_fields) == 1:
            date = date_fields[0]
        match_fields.update({"title_field_id": title["fieldID"] if title else "",
                             "date_field_id": date["fieldID"] if date else ""})
        if match_field.get("fieldType") != 8 and not (title and date):
            result["errors"].append("直播唯一标识须对应回放链接，或明确的开始日期与标题")
    result["business"] = {"version": VERSION, "request": deepcopy(request),
                          "attachment_targets": choices, "intent": "add_only",
                          "match": match_fields}
    result["errors"] = list(dict.fromkeys(result["errors"]))
    result["fingerprint"] = _fingerprint(result)
    return result


def validate_handoff(payload, *, cancel=None):
    _check(cancel)
    if not isinstance(payload, dict) or payload.get("kind") != KIND:
        raise ProofreadError("缺少已确认的业务校对结果，请重新校对")
    if payload.get("fingerprint") != _fingerprint(payload):
        raise ProofreadError("校对结果或对应规则已变化，请重新预览并确认")
    normalize_row_policy((payload.get("plan") or {}).get("row_policy"), add_only=True)
    business = payload.get("business") or {}
    if business.get("version") != VERSION or business.get("intent") != "add_only":
        raise ProofreadError("业务校对操作意图无效")
    request = business.get("request") or {}
    _validate_request(request, cancel)
    if payload.get("errors") or not payload.get("rows"):
        raise ProofreadError("校对仍有错误或没有记录，请修正后重新预览")
    if payload.get("target") != request["target"]:
        raise ProofreadError("校对目标与冻结业务请求不一致")
    if len(payload["rows"]) != len(request["records"]):
        raise ProofreadError("校对记录与来源数量不一致")
    check_versions(request)
    for record in request["records"]:
        for role, images in record["attachments"].items():
            if business["attachment_targets"].get(role):
                for image in images:
                    check_image(image, cancel)
    return True


def handoff(payload, *, cancel=None):
    validate_handoff(payload, cancel=cancel)
    return deepcopy(payload)


def _cell(row, field):
    values = row.get("values") or {}
    if field["fieldID"] in values and field["fieldTitle"] in values and values[field["fieldID"]] != values[field["fieldTitle"]]:
        raise ProofreadError("云端同一字段的身份值与列名值不一致，请重新读取")
    return values.get(field["fieldID"], values.get(field["fieldTitle"]))


def _choice_tokens(value, options):
    if value is None or value == "":
        return []
    raw = value if isinstance(value, (list, tuple)) else [value]
    tokens = []
    for item in raw:
        if isinstance(item, dict):
            item = item.get("text") or item.get("id") or ""
        text = str(item).strip()
        exact = any(str(option.get("text") or "").strip() == text
                    or str(option.get("id") or "") == text for option in options)
        for token in ([text] if exact else re.split(r"[,，、;；|]", text)):
            token = token.strip()
            if token and token not in tokens:
                tokens.append(token)
    return tokens


def _encode(field, value, profile):
    from toolbox.tcdoc import openapi
    kind, title = field["fieldType"], field["fieldTitle"]
    if kind in {9, 17}:
        encoded, missing = [], []
        for token in _choice_tokens(value, field["_options"]):
            hits = [option for option in field["_options"]
                    if str(option.get("text") or "").strip() == token or str(option.get("id") or "") == token]
            if len(hits) == 1 and hits[0].get("id"):
                encoded.append(deepcopy(hits[0]))
            elif hits:
                raise ProofreadError(f"目标列「{title}」没有唯一有效选项")
            elif profile == "posts" and kind == 17 and title in NEW_OPTION_TITLES:
                missing.append(token)
                encoded.append({"text": token})
            else:
                raise ProofreadError(f"目标列「{title}」没有匹配的既有选项")
        if kind == 9 and len(encoded) > 1:
            raise ProofreadError(f"目标列「{title}」只能选择一个既有选项")
        return encoded or None, missing
    if kind == 4 and value not in (None, ""):
        text = str(value).strip()
        try:
            if re.fullmatch(r"\d{13}", text):
                return text, []
            if re.fullmatch(r"\d{10}", text):
                return str(int(text) * 1000), []
            point = datetime.fromisoformat(text.replace("Z", "+00:00").replace("/", "-"))
            point = point.replace(tzinfo=_CST) if point.tzinfo is None else point.astimezone(_CST)
            return str(int(point.timestamp() * 1000)), []
        except (TypeError, ValueError, OverflowError):
            raise ProofreadError(f"目标列「{title}」日期无法识别") from None
    if kind == 8 and profile == "lives" and value not in (None, ""):
        from toolbox.tcdoc import tables
        label, url = tables.split_link(value)
        if url:
            if not re.match(r"^https?://", url):
                raise ProofreadError(f"目标列「{title}」需要 http(s) 链接")
            return [{"type": "url", "text": label or url, "link": url}], []
    try:
        ok, encoded = openapi.encode_value(field, value)
    except (TypeError, ValueError, OverflowError):
        raise ProofreadError(f"目标列「{title}」的值无法编码") from None
    if not ok:
        raise ProofreadError(str(encoded))
    return encoded, []


def _match_key(payload, row, fields_by_id, *, remote=False):
    from toolbox.tcdoc import import_pending as pending
    from toolbox.tcdoc import openapi
    profile = payload["business"]["request"]["profile"]
    key_title = payload["key_col"]
    fid = payload["mapping"][key_title]
    field = fields_by_id[fid]
    value = _cell(row, field) if remote else row.get(key_title)
    if field["fieldType"] == 8:
        if remote and isinstance(value, list):
            value = next((part.get("link") for part in value if isinstance(part, dict) and part.get("link")), "")
        elif isinstance(value, dict):
            value = value.get("link") or ""
        text = str(value or "").strip()
        if profile == "posts":
            return pending.link_key(text) or ""
        if text:
            from toolbox.tcdoc import tables
            return "link:" + tables.split_link(text)[1]
    if profile == "posts":
        return ""
    # A live source without a replay URL uses its reviewed date and title fields.
    match = payload["business"]["match"]
    title_id, date_id = match["title_field_id"], match["date_field_id"]
    title_field, date_field = fields_by_id.get(title_id), fields_by_id.get(date_id)
    if title_field is None or date_field is None:
        return ""
    if remote:
        title = openapi.text_of(_cell(row, title_field))
        raw_date = _cell(row, date_field)
    else:
        title_key = next((key for key, value in payload["mapping"].items() if value == title_id), "")
        date_key = next((key for key, value in payload["mapping"].items() if value == date_id), "")
        title, raw_date = str(row.get(title_key) or ""), row.get(date_key)
    try:
        if isinstance(raw_date, list):
            raw_date = openapi.text_of(raw_date)
        encoded, _missing = _encode({**date_field, "fieldType": 4}, raw_date, "lives")
        day = datetime.fromtimestamp(int(encoded) / 1000, _CST).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    if not title.strip() or not day:
        return ""
    return pending.live_key({"直播标题": title, "开始时间": day})


def review_fingerprint(action):
    """Stable review identity even when this batch creates approved choice IDs."""
    values = deepcopy(action.get("values") or {})
    for title, kind in (action.get("kinds") or {}).items():
        if kind in {9, 17} and title in values:
            values[title] = [str(item.get("text") or "") for item in values[title] or []]
    return _digest({key: action.get(key) for key in
                    ("source_id", "key", "title", "operation", "record_ids",
                     "kinds", "field_ids", "image_groups_metadata", "missing_slots", "comment_note")}
                   | {"values": values})


def preview(payload, fields, remote_records, *, cancel=None):
    """Compare frozen values with fresh cloud fields/rows; never remap defaults."""
    validate_handoff(payload, cancel=cancel)
    return _compare(payload, fields, remote_records, cancel=cancel)


def recheck(payload, fields, remote_records, source_id, *, cancel=None):
    """提交前核对当前方案、期限及单条记录身份，变化时在发送前拒绝。"""
    request = payload['business']['request']
    if not request.get('origin') or time.time() >= request['expires_at']:
        raise ProofreadError('业务校对结果已过期，请重新预览')
    check_versions(request)
    return _compare(payload, fields, remote_records, current=source_id, cancel=cancel)


def recheck_written(payload, remote_records, source_id, *, cancel=None):
    """写入后只按冻结的写入上下文确认记录身份，不再受当前方案或预览期限影响。"""
    return _compare(payload, payload['target']['columns'], remote_records,
                    current=source_id, cancel=cancel)


def _compare(payload, fields, remote_records, *, current=None, cancel=None):
    normalized = _fields(fields)
    by_id = {field["fieldID"]: field for field in normalized}
    original_by_id = {field["fieldID"]: field for field in payload["target"]["columns"]}
    business = payload["business"]
    policy = normalize_row_policy((payload.get("plan") or {}).get("row_policy"), add_only=True)
    request = business["request"]
    used_ids = set(payload["mapping"].values()) | {fid for fid in business["attachment_targets"].values() if fid}
    for fid in used_ids:
        old, fresh = original_by_id.get(fid), by_id.get(fid)
        if old is None or fresh is None or any(old[key] != fresh[key] for key in ("fieldID", "fieldTitle", "fieldType")):
            raise ProofreadError("云端目标字段已删除、改名或改类型，请重新校对")
    compiled = bool(request.get('origin'))
    if compiled:
        used_ids.update(original_by_id)
        if set(original_by_id) != set(by_id) or any(
                any(old[key] != by_id[fid][key] for key in ('fieldTitle', 'fieldType'))
                for fid, old in original_by_id.items()):
            raise ProofreadError('表结构已变化，请重新校对')
        names = request['names']
        cloud = matching.index(request['profile'], names, remote_records, cancel, fields=normalized)
        blocked = matching.conflicts(request['profile'], names, payload['rows']) if current is None else {}
    schema = {fid: by_id[fid] for fid in sorted(used_ids)}
    known, remote_ids = {}, set()
    for record in (() if compiled else remote_records or []):
        _check(cancel)
        rid = str(record.get("recordID") or "")
        if not rid or rid in remote_ids:
            raise ProofreadError("云端记录缺少唯一身份，请重新读取后比对")
        remote_ids.add(rid)
        key = _match_key(payload, record, by_id, remote=True)
        if key:
            known.setdefault(key, []).append(rid)
    actions, errors, new_options, local_keys = [], [], {}, set()
    for index, (row, record) in enumerate(zip(payload["rows"], request["records"]), 1):
        _check(cancel)
        if current is not None and record['source_id'] != current:
            continue
        detail = payload["details"][index - 1]
        action = {"source_id": record["source_id"], "row_no": index,
                  "key": "", "title": str(detail.get("row_name") or record["title"]),
                  "op": "add", "operation": "add", "record_ids": [], "values": {},
                  "values_by_id": {}, "kinds": {}, "field_ids": {},
                  "image_groups_metadata": {}, "created_options": {},
                  "missing_slots": deepcopy(record["missing_slots"]),
                  "comment_note": record["comment_note"], "skipped_fields": {}}
        try:
            if compiled:
                if record.get('error'):
                    raise ProofreadError(record['error'])
                if index - 1 in blocked:
                    raise ProofreadError(blocked[index - 1])
                key, ids, operation, message = matching.compare(
                    request['profile'], names, row, cloud, local_keys, same_day=record['same_day'])
                action.update(key=key, record_ids=ids, needs_review=record['same_day'],
                              display=display_values(row, record['kinds'], detail.get('changes')))
                if operation == 'error':
                    raise ProofreadError(message)
                if operation == 'add' and record.get('existing_preview'):
                    raise ProofreadError('本行来自已有直播的补空或覆盖预览，不能转为新增')
                if operation == 'add' and record['same_day']:
                    message = '疑似重复或同日多场，请核对后手工勾选。' + message
                if operation == 'add' and policy['unmatched'] == 'skip':
                    operation, message = 'skip', '已按未匹配行策略跳过'
                action.update(key=key, operation=operation, op=operation, message=message,
                              record_ids=ids, values=deepcopy(row), kinds=deepcopy(record['kinds']),
                              skipped_fields=deepcopy(record['skipped_fields']))
                for title, encoded in row.items():
                    fid = payload['mapping'][title]
                    action['values_by_id'][fid] = deepcopy(encoded)
                    action['field_ids'][title] = fid
                for role, images in record['attachments'].items():
                    fid = business['attachment_targets'][role]
                    title = by_id[fid]['fieldTitle']
                    action['kinds'][title] = 5
                    action['field_ids'][title] = fid
                    action['image_groups_metadata'][title] = deepcopy(images)
                if operation == 'add':
                    action['created_options'] = deepcopy(record['created_options'])
                    for title, missing in action['created_options'].items():
                        bucket = new_options.setdefault(title, [])
                        bucket.extend(value for value in missing if value not in bucket)
                action['review_fingerprint'] = review_fingerprint(action)
                action['fingerprint'] = _fingerprint(action)
                actions.append(action)
                continue
            key = _match_key(payload, row, by_id)
            if not key:
                raise ProofreadError("最终唯一标识无法确定原帖身份；直播须已对应日期与标题")
            action["key"] = key
            if key in local_keys:
                raise ProofreadError("本批校对后的唯一标识重复，请修正后重新校对")
            local_keys.add(key)
            for title, fid in payload["mapping"].items():
                field = by_id[fid]
                encoded, missing = _encode(field, row.get(title), request["profile"])
                if encoded is not None:
                    action["values"][field["fieldTitle"]] = encoded
                    action["values_by_id"][fid] = deepcopy(encoded)
                    action["kinds"][field["fieldTitle"]] = field["fieldType"]
                    action["field_ids"][field["fieldTitle"]] = fid
                if missing:
                    action["created_options"][field["fieldTitle"]] = missing
            for role, fid in business["attachment_targets"].items():
                if fid:
                    field = by_id[fid]
                    action["kinds"][field["fieldTitle"]] = 5
                    action["field_ids"][field["fieldTitle"]] = fid
                    action["image_groups_metadata"][field["fieldTitle"]] = deepcopy(record["attachments"][role])
            if key in known:
                action.update({"op": "skip", "operation": "skip", "record_ids": sorted(known[key]),
                               "created_options": {}, "message": "云端已存在，保持只新增并跳过"})
            elif policy["unmatched"] == "skip":
                action.update({"op": "skip", "operation": "skip",
                               "created_options": {}, "message": "按未匹配行策略跳过"})
            else:
                for title, missing in action["created_options"].items():
                    bucket = new_options.setdefault(title, [])
                    bucket.extend(value for value in missing if value not in bucket)
        except (ValueError, TypeError, OverflowError) as exc:
            action.update({"op": "error", "operation": "error", "message": str(exc)})
            errors.append(f"第 {index} 条：{exc}")
        action["review_fingerprint"] = review_fingerprint(action)
        action["fingerprint"] = _fingerprint(action)
        actions.append(action)
    result = {"kind": KIND, "version": VERSION, "request_id": request["request_id"],
              "plan_name": str(payload["plan"].get("name") or "内置规则"),
              "payload_fingerprint": payload["fingerprint"],
              "schema_fingerprint": _digest(schema), "schema": schema,
              "actions": actions, "errors": errors, "new_options": new_options,
              "rows_before": len(remote_records or [])}
    result["fingerprint"] = _fingerprint(result)
    return result


def display_values(row, kinds, changes=None):
    from .. import bridge
    display = {}
    for title, raw in row.items():
        value = bridge._cell_text(raw)
        if kinds.get(title) == 4 and value.isdigit() and len(value) == 13:
            value = datetime.fromtimestamp(int(value) / 1000, _CST).strftime('%Y-%m-%d %H:%M:%S')
        elif kinds.get(title) == 8:
            link = bridge._live_link_value(raw)
            if link and link != value:
                value = f'{value} · {link}'
        if title in (changes or {}):
            value = f'{changes[title][0]} → {value}'
        display[title] = value
    return display


def _options_for(actions):
    result = {}
    for action in actions:
        if action["operation"] != "add":
            continue
        for title, values in action["created_options"].items():
            result.setdefault(title, []).extend(value for value in values if value not in result[title])
    return {title: sorted(values) for title, values in sorted(result.items()) if values}


def validate_selected(payload, cloud_preview, fields, remote_records, selected_ids, *,
                      approved_options=None, cancel=None):
    """Recheck under the caller's lock and materialize only explicitly selected IDs."""
    if not isinstance(cloud_preview, dict) or cloud_preview.get("fingerprint") != _fingerprint(cloud_preview):
        raise ProofreadError("云端比对结果已变化，请重新比对并确认")
    fresh = preview(payload, fields, remote_records, cancel=cancel)
    if fresh["fingerprint"] != cloud_preview["fingerprint"] and not (
            payload['business']['request'].get('origin') == 'direct'
            and fresh['schema'] == cloud_preview['schema']
            and fresh['payload_fingerprint'] == cloud_preview.get('payload_fingerprint')
            and len(fresh['actions']) == len(cloud_preview['actions'])
            and all(a == b or (a['source_id'] == b['source_id'] and a['operation'] == 'skip'
                    and b['operation'] == 'add' and a['record_ids'])
                    for a, b in zip(fresh['actions'], cloud_preview['actions']))):
        raise ProofreadError("云端字段、选项或匹配记录已变化，请重新比对并确认")
    if not isinstance(selected_ids, (list, tuple, set)) or not selected_ids:
        raise ProofreadError("请勾选明确的业务记录后再提交")
    ids = [str(value) for value in selected_ids]
    if len(set(ids)) != len(ids):
        raise ProofreadError("勾选记录身份重复，请重新选择")
    by_id = {action["source_id"]: action for action in fresh["actions"]}
    if any(identifier not in by_id for identifier in ids):
        raise ProofreadError("勾选记录已失效，请按稳定记录身份重新选择")
    selected = [deepcopy(by_id[identifier]) for identifier in ids]
    if any(action["operation"] == "error" for action in selected):
        raise ProofreadError("勾选记录仍有校对错误，请修正后重新比对")
    # 核对的是用户实际确认的集合。直传并发命中只会减少写入，不得新增未确认的选项。
    expected = _options_for([a for a in cloud_preview['actions'] if a['source_id'] in ids])
    approved = {} if approved_options is None else approved_options
    if (type(approved) is not dict or any(type(title) is not str or type(values) is not list
            or any(type(value) is not str for value in values)
            for title, values in approved.items()) or
            {title: sorted(values) for title, values in approved.items()} != expected):
        raise ProofreadError('本批新增下拉选项尚未精确确认，或确认范围已变化')
    records = {record["source_id"]: record for record in payload["business"]["request"]["records"]}
    attachment_targets = payload["business"]["attachment_targets"]
    restored = {}
    for action in selected:
        _check(cancel)
        record = records[action["source_id"]]
        action["image_groups"], action["images"], action["comment_images"] = {}, [], []
        if action["operation"] == "skip":
            continue
        for role, fid in attachment_targets.items():
            if not fid or role not in record["attachments"]:
                continue
            title = fresh["schema"][fid]["fieldTitle"]
            images = []
            for image in record['attachments'][role]:
                key = _digest(image)
                if key not in restored:
                    restored[key] = _restore_image(image, cancel)
                images.append(restored[key])
            action["image_groups"][title] = images
            if role in ('comment', '评论区图片'):
                action['comment_images'].extend(images)
            else:
                action['images'].extend(images)
        action["profile"] = payload["business"]["request"]["profile"]
        action["source"] = payload["business"]["request"]["source"]
    return selected


def prepare(target, records, *, fields, profile, source, encode, merch_images,
            origin='bridge', direct_review=None, cancel=None):
    """日常入口的业务校对。内置编码器仅在这里运行，交接后只按冻结值提交。"""
    from .. import bridge, field_maps, table_scope
    from . import candidates

    target = _target(target, profile)
    doc, tab = target['doc_key'], target['tab_id']
    table_scope.require_write(doc, tab)
    if not records or origin not in ('bridge', 'direct', 'cli'):
        raise ProofreadError('请先选择本次校对的来源与记录')
    if origin == 'direct' and (profile != 'posts' or direct_review is None):
        raise ProofreadError('作品直传缺少本批实时核验结果')
    normalized = _fields(fields)
    target = {k: str(target.get(k) or '') for k in ('doc_key', 'tab_id', 'doc_name', 'tab_name')}
    target['columns'] = normalized
    by_title = {f['fieldTitle']: f for f in normalized}
    details, frozen, rows, mapping, attachments = [], [], [], {}, {}
    created = time.time()
    originals = [dict(r if profile == 'lives' else r['columns']) for r in records]
    with field_maps.snapshot(doc, tab) as pairs:
        names = matching.columns(profile, doc, tab, normalized, direct=origin == 'direct')
        if origin == 'direct':
            plan = direct_review.rule_plan()
            overrides = [dict(r.get('_proofread_overrides') or {}) for r in records]
        else:
            records, plan, overrides = candidates.apply(records, target, normalized, profile, origin, pairs, cancel=cancel)
        for index, record in enumerate(records, 1):
            _check(cancel)
            if record.get('_existing') or record.get('blocked'):
                raise ProofreadError('只能新增已通过预检的候选，不能追加已有活动宣传图')
            columns = record if profile == 'lives' else record['columns']
            try:
                values, kinds, skipped = encode(record)
            except (ValueError, RuntimeError) as exc:
                from ..import_local import ImportErrorDetail
                if not isinstance(exc, ImportErrorDetail) or origin != 'bridge':
                    raise
                # 单行字段缺失只阻止该行，保证同一批内其他记录仍可校对、勾选。
                sid = _digest([profile, 'blocked', index])
                title = str(columns.get(matching.NAMES[profile]) or f'第 {index} 行')
                frozen.append({'source_id': sid, 'title': title, 'error': str(exc), 'attachments': {},
                               'missing_slots': [], 'comment_note': ''})
                rows.append({})
                details.append({'row_no': index, 'source_id': sid, 'row_name': title, 'errors': [str(exc)]})
                continue
            values, kinds, skipped = candidates.merge_values(
                values, kinds, skipped, overrides[index - 1], normalized)
            groups = candidates.images(profile, record, names, by_title, kinds, skipped, merch_images)
            if set(groups) & set(values):
                raise ProofreadError('图片列与文本列冲突，请核对字段映射')
            images = {}
            for title, (role, files) in groups.items():
                attachments[role] = by_title[title]['fieldID']
                images[role] = [_snapshot_image(image, cancel) for image in files]
            kinds = {k: v for k, v in kinds.items() if k in values}
            if not values or set(kinds) != set(values):
                raise ProofreadError('字段计划不完整，请检查上传方案')
            for title in values:
                mapping[title] = by_title[title]['fieldID']
            ids = matching.identities(profile, names, values)
            key = next(iter(ids), '')
            if not key or (profile == 'posts' and (not record.get('key') or record['key'] not in ids)):
                raise ProofreadError('来源身份与本次写入内容不一致，请重新核验')
            if profile not in ('posts', 'lives') and record.get('key') != key:
                raise ProofreadError('名称与来源身份不一致，请重新核对')
            sid = _digest([profile, key, index])
            title = str(columns.get(matching.NAMES[profile]) or key)
            selected = candidates.choices(values, kinds, by_title, profile)
            frozen.append({'source_id': sid, 'key': key, 'title': title, 'kinds': kinds,
                           'created_options': selected, 'attachments': images,
                           'comment_note': str(record.get('comment_note') or skipped.get('评论区图片') or ''),
                           'missing_slots': list(record.get('missing_slots') or []),
                           'skipped_fields': skipped, 'same_day': profile == 'lives' and bool(record.get('_needs_review')),
                           'existing_preview': profile == 'lives' and record.get('_dup') in bridge.LIVE_DUP_MODES.values()})
            rows.append(deepcopy(values))
            details.append({'row_no': index, 'source_id': sid, 'row_name': title,
                            'final': deepcopy(values), 'errors': [],
                            'changes': {k: [str(originals[index - 1].get(k) or ''), str(v or '')]
                                        for k, v in columns.items() if k in names and
                                        v != originals[index - 1].get(k)}})
    remark = next((mapping.get(names.get(name)) for name in bridge.REMARK_ALIASES
                   if mapping.get(names.get(name))), '')
    request = {'kind': KIND, 'version': VERSION, 'request_id': uuid.uuid4().hex,
               'origin': origin, 'target': target, 'profile': profile, 'source': source,
               'intent': 'add_only', 'created_at': created, 'expires_at': created + PLAN_TTL,
               'records': frozen, 'attachment_targets': attachments, 'remark_field_id': remark,
               'names': names, 'mapping_version': _digest(list(pairs.items())),
               'plan_version': _digest(plan), 'selection': table_scope.selection_revision(doc)}
    request['fingerprint'] = _fingerprint(request)
    result = {'kind': KIND, 'target': target, 'rows': rows, 'mapping': mapping, 'details': details,
              'plan': plan or {'name': '沿用原业务规则', 'row_policy': normalize_row_policy(add_only=True)},
              'errors': [], 'business': {'version': VERSION, 'intent': 'add_only',
                                        'request': request, 'attachment_targets': attachments}}
    result['fingerprint'] = _fingerprint(result)
    return result


def check_versions(request):
    from .. import field_maps, table_scope
    from . import candidates
    if not request.get('origin'):
        return
    doc, tab = request['target']['doc_key'], request['target']['tab_id']
    if (table_scope.selection_revision(doc) != request['selection']
            or _digest(list(field_maps.mapping(doc, tab).items())) != request['mapping_version']
            or _digest(candidates.rules(doc, tab, request['origin'])) != request['plan_version']):
        raise ProofreadError('子表授权、字段映射或上传方案已变化，请重新校对')

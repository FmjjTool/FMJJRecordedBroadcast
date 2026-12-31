"""校对方案唯一持久化 owner。v1 以方案 ID 去重，可选 grid 坐标配置不迁移旧方案。

仅保存规则和引用，不保存数据样例、凭据或云端写入许可。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from toolbox.config_manager import get_config_dir_readonly
from toolbox.durable_io import atomic_write_json, exclusive_file_lock

from . import grid
from .contracts import ProofreadError, RULES, normalize_row_policy, normalize_account_filter

_ID = re.compile(r"^[0-9a-f]{32}$")
_FILE = "tcdoc_proofreading_plans.json"
_MAX_BYTES = 8 * 1024 * 1024


def _path(root=None):
    base = Path(root) if root is not None else get_config_dir_readonly()
    path = base / _FILE
    for part in (base, *base.parents, path, path.with_suffix(".lock")):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise ProofreadError("校对方案目录含链接，请检查全局设置中的目录")
    return path


def _read(path):
    if not path.exists():
        return {"schema_version": 1, "plans": []}
    if path.stat().st_size > _MAX_BYTES:
        raise ProofreadError("校对方案文件过大，请检查保存目录")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        raise ProofreadError("校对方案读取失败，请检查文件后重试；原文件已保留") from None
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("plans"), list):
        raise ProofreadError("校对方案版本不支持，原文件已保留")
    links = value.get("upload_bindings", {})
    if not isinstance(links, dict) or any(
            type(key) is not str or not isinstance(link, dict)
            or not _ID.fullmatch(str(link.get("id", "")))
            or type(link.get("revision")) is not int or link["revision"] < 1
            for key, link in links.items()):
        raise ProofreadError("上传方案关联格式异常，请检查保存的方案")
    for plan in value["plans"]:
        if not isinstance(plan, dict) or not isinstance(plan.get("target"), dict):
            raise ProofreadError("校对方案格式无效，原文件已保留")
        if plan["target"].get("kind") == "grid":
            _normalized(plan)
    return value


def list_plans(*, root=None):
    return deepcopy(_read(_path(root))["plans"])


def _normalized(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("target"), dict):
        raise ProofreadError("请选择有效的目标文档和子表")
    target = plan.get("target") or {}
    result = {key: str(plan.get(key) or "") for key in (
        "id", "name", "source_id", "dataset_id", "match_field", "row_name_source")}
    result["target"] = {key: str(target.get(key) or "") for key in
                        ("doc_key", "doc_name", "tab_id", "tab_name")}
    is_grid = grid.is_grid(plan, target)
    if is_grid:
        grid.validate_identity(target)
        result["target"]["kind"] = "grid"
    if "draft" in plan and not isinstance(plan["draft"], bool):
        raise ProofreadError("草稿状态无效，请重新保存")
    result["draft"] = plan.get("draft", False)
    # Persistence is never proof that current source/target evidence was tested.
    result["validation_state"] = "untested" if result["draft"] else "requires_retest"
    for key in ("template_id", "template_version"):
        value = plan.get(key) or ""
        if not isinstance(value, (str, int)) or isinstance(value, bool) or len(str(value)) > 200:
            raise ProofreadError("字段模板标识无效，请重新载入来源")
        if value:
            result[key] = str(value)
    if not result["name"].strip() or not result["source_id"] or not result["dataset_id"]:
        raise ProofreadError("请填写方案名称并选择来源数据集后保存")
    if not result["target"]["doc_key"] or not result["target"]["tab_id"]:
        raise ProofreadError("请选择目标文档和子表后保存")
    if is_grid and not isinstance(plan.get("bindings", []), list):
        raise ProofreadError("普通表格的单元格对应格式无效")
    bindings, coordinates = [], set()
    for item in plan.get("bindings") or []:
        if not isinstance(item, dict):
            raise ProofreadError("字段对应格式无效，请重新选择")
        binding = {key: str(item.get(key) or "") for key in ("source", "target", "argument")}
        binding["rule"] = str(item.get("rule") or "original")
        if binding["rule"] == "regex_replace":
            binding["replacement"] = str(item.get("replacement") or "")
        if not binding["source"].startswith("/") or not binding["target"] or binding["rule"] not in RULES:
            raise ProofreadError("字段对应或处理规则不完整，请核对后保存")
        if is_grid:
            position = grid.binding_target(item)
            identity = ((position["column_source"], position["row_source"])
                        if position["target"] == grid.DYNAMIC else position["target"])
            if identity in coordinates:
                raise ProofreadError("普通表格目标单元格重复，请检查坐标对应")
            coordinates.add(identity)
            binding.update(position)
        elif item.get("target") == grid.DYNAMIC or {"source_row", "column_source", "row_source"} & item.keys():
            raise ProofreadError("单元格坐标只能用于普通表格方案")
        for key in ("canonical_key", "template_id", "template_version"):
            value = item.get(key) or ""
            limit = 4096 if key == "canonical_key" else 200
            if not isinstance(value, (str, int)) or isinstance(value, bool) or len(str(value)) > limit:
                raise ProofreadError("字段模板标识无效，请重新选择字段")
            if value:
                binding[key] = str(value)
        bindings.append(binding)
    if not result["draft"]:
        if is_grid and not bindings:
            raise ProofreadError("请先设置单元格对应后保存")
        if not is_grid and result["match_field"] not in {b["target"] for b in bindings}:
            raise ProofreadError("请设置字段对应与目标行匹配键后保存")
    elif result["match_field"] and result["match_field"] not in {b["target"] for b in bindings}:
        raise ProofreadError("目标行匹配键不在当前字段对应中，请重新选择")
    result["bindings"] = bindings
    result["row_policy"] = normalize_row_policy(plan.get("row_policy"))
    result["account_filter"] = normalize_account_filter(plan.get("account_filter"))
    return result


def save_plan(plan, *, root=None):
    value = _normalized(plan)
    identifier = value["id"] or uuid4().hex
    if not _ID.fullmatch(identifier):
        raise ProofreadError("方案编号无效，请另存为新方案")
    path = _path(root)
    with exclusive_file_lock(path.with_suffix(".lock"), timeout=2):
        data = _read(path)
        old = next((p for p in data["plans"] if p.get("id") == identifier), None)
        if old and plan.get("revision") != old.get("revision"):
            raise ProofreadError("方案已被其他窗口更新，请重新载入后保存")
        value["id"] = identifier
        value["revision"] = int((old or {}).get("revision") or 0) + 1
        value["updated_at"] = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        data["plans"] = [p for p in data["plans"] if p.get("id") != identifier] + [value]
        serialized = json.dumps(data, ensure_ascii=False, indent=1).replace("\n", os.linesep)
        if len(serialized.encode("utf-8")) > _MAX_BYTES:
            raise ProofreadError("校对方案保存后将超过文件大小限制，原文件已保留")
        atomic_write_json(path, data)
    return deepcopy(value)


def delete_plan(identifier, *, root=None):
    if not _ID.fullmatch(str(identifier)):
        raise ProofreadError("方案编号无效，请重新载入")
    path = _path(root)
    with exclusive_file_lock(path.with_suffix(".lock"), timeout=2):
        data = _read(path)
        if any(link["id"] == identifier for link in data.get("upload_bindings", {}).values()):
            raise ProofreadError("该方案已用于业务上传，请先解除上传关联")
        data["plans"] = [p for p in data["plans"] if p.get("id") != identifier]
        atomic_write_json(path, data)


def upload_link(doc, tab, origin, *, root=None):
    """v1 可选关联按业务入口、候选数据集、文档、表和动作隔离，仅保存引用。"""
    data = _read(_path(root))
    link = data.get('upload_bindings', {}).get(_upload_key(doc, tab, origin))
    if not link:
        return None
    plan = _checked_plan(data, link['id'], link['revision'], doc, tab)
    return deepcopy(plan)


def _upload_key(doc, tab, origin):
    from ..table_scope import DOC_KEY, ROW_TAB_IDS
    if (doc != DOC_KEY or tab not in ROW_TAB_IDS or origin not in ('bridge', 'direct', 'cli')
            or origin != 'bridge' and tab != 'ss_h2uh2s'):
        raise ProofreadError('当前来源或目标不允许关联上传方案')
    return '|'.join((origin, 'bridge_context', doc, tab, 'add_only'))


def _checked_plan(data, identifier, revision, doc, tab):
    found = [p for p in data['plans'] if p.get('id') == identifier]
    if len(found) != 1 or found[0].get('revision') != revision:
        raise ProofreadError('关联的上传方案已变化或不存在，请重新测试后关联')
    plan = _normalized(found[0])
    if (plan['draft'] or plan.get('account_filter') or plan['target'].get('kind') == 'grid'
            or (plan['target']['doc_key'], plan['target']['tab_id']) != (doc, tab)
            or (plan['source_id'], plan['dataset_id']) != ('bridge_context', 'bridge_context')):
        raise ProofreadError('请使用同一子表已确认的中间层候选方案，不重复筛选账号')
    normalize_row_policy(plan['row_policy'], add_only=True)
    return dict(plan, revision=revision)


def upload_binding(doc, tab, origin, *, root=None):
    data = _read(_path(root))
    link = data.get('upload_bindings', {}).get(_upload_key(doc, tab, origin), {})
    if not link:
        return {}
    current = next((p for p in data['plans'] if p['id'] == link['id']), {})
    return {**link, 'name': current.get('name', '方案缺失'),
            'expired': current.get('revision') != link['revision']}


def bind_upload(doc, tab, origin, identifier, revision, *, root=None, expected=None):
    key = _upload_key(doc, tab, origin)
    path = _path(root)
    with exclusive_file_lock(path.with_suffix('.lock'), timeout=2):
        data = _read(path)
        links = data.setdefault('upload_bindings', {})
        if expected is not None and links.get(key, {}) != {k: expected[k] for k in ('id', 'revision') if k in expected}:
            raise ProofreadError('当前关联已在其他窗口改变，请重新查看')
        if identifier is None:
            links.pop(key, None)
        else:
            _checked_plan(data, identifier, revision, doc, tab)
            links[key] = {'id': identifier, 'revision': revision}
        if len(json.dumps(data, ensure_ascii=False, indent=1).replace('\n', os.linesep).encode('utf-8')) > _MAX_BYTES:
            raise ProofreadError('校对方案文件过大，未改变上传关联')
        atomic_write_json(path, data)

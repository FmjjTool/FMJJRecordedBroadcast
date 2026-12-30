"""校对方案唯一持久化 owner，不保存数据样例、凭据或云端写入许可。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from uuid import uuid4

from toolbox.config_manager import get_config_dir_readonly
from toolbox.durable_io import atomic_write_json, exclusive_file_lock

from .contracts import ProofreadError, RULES, normalize_row_policy, normalize_account_filter

_ID = re.compile(r"^[0-9a-f]{32}$")
_FILE = "tcdoc_proofreading_plans.json"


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
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ProofreadError("校对方案文件过大，请检查保存目录")
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ProofreadError("校对方案读取失败，请检查文件后重试；原文件已保留") from None
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("plans"), list):
        raise ProofreadError("校对方案版本不支持，原文件已保留")
    return value


def list_plans(*, root=None):
    return deepcopy(_read(_path(root))["plans"])


def _normalized(plan):
    target = plan.get("target") or {}
    result = {key: str(plan.get(key) or "") for key in (
        "id", "name", "source_id", "dataset_id", "match_field", "row_name_source")}
    result["target"] = {key: str(target.get(key) or "") for key in
                        ("doc_key", "doc_name", "tab_id", "tab_name")}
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
    bindings = []
    for item in plan.get("bindings") or []:
        binding = {key: str(item.get(key) or "") for key in ("source", "target", "argument")}
        binding["rule"] = str(item.get("rule") or "original")
        if binding["rule"] == "regex_replace":
            binding["replacement"] = str(item.get("replacement") or "")
        if not binding["source"].startswith("/") or not binding["target"] or binding["rule"] not in RULES:
            raise ProofreadError("字段对应或处理规则不完整，请核对后保存")
        for key in ("canonical_key", "template_id", "template_version"):
            value = item.get(key) or ""
            limit = 4096 if key == "canonical_key" else 200
            if not isinstance(value, (str, int)) or isinstance(value, bool) or len(str(value)) > limit:
                raise ProofreadError("字段模板标识无效，请重新选择字段")
            if value:
                binding[key] = str(value)
        bindings.append(binding)
    if not result["draft"] and (not bindings or result["match_field"] not in {b["target"] for b in bindings}):
        raise ProofreadError("请设置字段对应与目标行匹配键后保存")
    if result["match_field"] and result["match_field"] not in {b["target"] for b in bindings}:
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
        atomic_write_json(path, data)
    return deepcopy(value)


def delete_plan(identifier, *, root=None):
    if not _ID.fullmatch(str(identifier)):
        raise ProofreadError("方案编号无效，请重新载入")
    path = _path(root)
    with exclusive_file_lock(path.with_suffix(".lock"), timeout=2):
        data = _read(path)
        data["plans"] = [p for p in data["plans"] if p.get("id") != identifier]
        atomic_write_json(path, data)

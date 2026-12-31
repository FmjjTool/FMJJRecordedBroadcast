"""通用校对的只读逐行比对，以及桌面 / Web 云端记录编辑用例（Qt-free）。

只读比对仍供通用校对复用；云端编辑只更新统一子表授权范围内的已有行。
远端写入由 openapi.TdClient 执行，刷新门禁与 import_pending 写入锁保持。
不提供本地表格新增 / 差异回写，不删除记录、不改表结构。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import re
import secrets
import threading
from typing import Callable

from toolbox.tcdoc import data_protection, openapi
from toolbox.tcdoc.proofreading.contracts import normalize_row_policy
from toolbox.tcdoc.proofreading import dispatch

CLOUD_EDITABLE_TYPES = openapi.SUPPORTED_TYPES | {7, 16}
MAX_CLOUD_EDIT_RECORDS = 300


class MappingError(ValueError):
    """需要用户修正数据或重新比对；可能附带已完成行的 receipt。"""


class MappingWriteUnknown(MappingError):
    """写请求或读回结果无法确认；禁止自动重试。"""


class CloudUndoState:
    """仅在当前会话内保留最近一批已核验回写的原值，不落盘。

    凭证绑定实际客户端身份与目标；预览只接受这里生成的反向计划。
    恢复写入一经尝试即消费对应记录，未知结果也不能重复提交。
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._busy = False
        self._discard_pending = False
        self._binding = None
        self._token = ""
        self._entries = {}

    @property
    def available(self) -> bool:
        with self._lock:
            return bool(self._entries)

    @property
    def record_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def field_count(self) -> int:
        with self._lock:
            return sum(len(plan["changes"]) for plan in self._entries.values())

    def clear(self) -> None:
        with self._lock:
            # 页面关闭或身份失效可立即销毁原值；在途任务不能稍后重新填回。
            if self._busy:
                self._discard_pending = True
            self._binding = None
            self._token = ""
            self._entries.clear()

    def _start_capture(self, client, file_id, sheet_id):
        with self._lock:
            if self._discard_pending:
                return
            self._binding = _undo_binding(client, file_id, sheet_id)
            self._token = secrets.token_urlsafe(24)
            self._entries.clear()

    def _check_binding(self, client, file_id, sheet_id):
        with self._lock:
            if (not self._entries or self._binding != _undo_binding(
                    client, file_id, sheet_id)):
                raise MappingError("没有当前登录及目标表可恢复的回写记录，请重新核对")

    def _remember(self, rid, fields, before, after):
        values, changes, snapshot, strict_snapshot = {}, [], {}, {}
        for fid, field in fields.items():
            title = str(field["fieldTitle"])
            values[title] = deepcopy(before[fid])
            snapshot[fid] = _value_key(field, after[fid])
            strict_snapshot[fid] = _strict_value_key(after[fid])
            changes.append({"field_id": fid, "field": title,
                            "remote": openapi.display_value(field, after[fid]),
                            "local": openapi.display_value(field, before[fid])})
        with self._lock:
            if self._discard_pending:
                return
            self._entries[rid] = {
                "record_id": rid, "values": values, "changes": changes,
                "_snapshot": snapshot, "_strict_snapshot": strict_snapshot,
                "_fields": _field_signature({fid: fid for fid in fields}, fields),
                "_undo_token": self._token,
            }

    def _consume(self, rid):
        with self._lock:
            if self._discard_pending or rid not in self._entries:
                raise MappingError("恢复记录已清除，未继续写入")
            self._entries.pop(rid)


def _undo_binding(client, file_id, sheet_id):
    try:
        identity = "\0".join((client.client_id, client.open_id, client.token))
    except (AttributeError, TypeError):
        raise MappingError("当前登录状态无法核对，请重新连接后操作") from None
    if not all((client.client_id, client.open_id, client.token)):
        raise MappingError("当前登录状态无法核对，请重新连接后操作")
    return (hashlib.sha256(identity.encode()).hexdigest(), file_id, sheet_id)


def _strict_value_key(value) -> str:
    """保留空白、链接标题及完整结构；恢复不能覆盖仅显示上相近的新值。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise MappingError("云端单元格结构无法安全核对，未继续写入") from None


@contextmanager
def _undo_operation(state):
    if not isinstance(state, CloudUndoState):
        raise MappingError("云端恢复记录无效，请重新读取当前表格")
    with state._lock:
        if state._busy:
            raise MappingError("此恢复记录已有任务进行中，请等待完成")
        state._busy = True
        state._discard_pending = False
    try:
        yield
    finally:
        with state._lock:
            state._busy = False


def _name(value) -> str:
    return re.sub(r"[\s_\-（）()]+", "", str(value or "")).casefold()


def suggest_key(headers: list[str], mapping: dict[str, str],
                field_by_id: dict[str, dict]) -> str:
    """优先稳定链接 / ID，其次标题；不以标题默默覆盖已有同名行。"""
    candidates = [header for header in headers
                  if mapping.get(header) in field_by_id]

    def rank(header):
        field = field_by_id[mapping[header]]
        name = _name(header)
        title = _name(field.get("fieldTitle"))
        if name in {"id", "recordid", "记录id", "作品id", "动态id", "直播id",
                    "唯一id", "唯一标识", "唯一编号"}:
            return 0
        if int(field.get("fieldType") or 0) == 8:
            return 1 if any(word in title for word in ("作品链接", "直播链接", "动态链接")) else 2
        if any(word in name for word in ("bvid", "statusid", "videoid")):
            return 2
        if any(word in name for word in ("链接", "url", "link")):
            return 3
        if any(word in name for word in ("标题", "名称", "name", "title")):
            return 5
        return 6

    return min(candidates, key=rank) if candidates else ""


def _value_key(field: dict, value) -> str:
    # 链接的可见标题可以不同，记录身份必须按实际地址比较。
    if int(field.get("fieldType") or 0) == 8:
        if isinstance(value, list):
            links = [str(item.get("link") or "").strip()
                     for item in value if isinstance(item, dict)]
            if any(links):
                return "|".join(link for link in links if link)
        if isinstance(value, dict) and value.get("link"):
            return str(value["link"]).strip()
    return openapi.value_key(field, value)


def _encode(field: dict, raw):
    try:
        return openapi.encode_value(field, raw)
    except (TypeError, ValueError, OverflowError):
        return False, f"「{field.get('fieldTitle') or '该字段'}」的值无法识别"


def _mapping_error(headers, mapping, field_by_id, key_col) -> str:
    if key_col not in headers or not mapping.get(key_col):
        return "请选择已匹配的唯一标识列后重新比对"
    if not mapping:
        return "请先匹配本地列与云端字段"
    targets: set[str] = set()
    titles: set[str] = set()
    for col, fid in mapping.items():
        if not fid:
            continue
        if col not in headers or fid not in field_by_id:
            return "字段匹配已失效，请刷新字段后重新匹配"
        field = field_by_id[fid]
        title = str(field.get("fieldTitle") or "")
        if not title:
            return "云端字段缺少名称，请刷新字段后重试"
        if fid in targets or title in titles:
            return f"多列匹配到同一个云端字段「{title}」，请保留一列后重新比对"
        if sum(str(item.get("fieldTitle") or "") == title
               for item in field_by_id.values()) > 1:
            return f"云端存在同名字段「{title}」，无法安全写入"
        targets.add(fid)
        titles.add(title)
    if mapping.get(key_col) not in field_by_id:
        return "唯一标识列的字段匹配已失效，请重新匹配"
    return ""


def _field_signature(mapping, field_by_id):
    return {fid: deepcopy({key: field_by_id[fid].get(key) for key in
                           ("fieldID", "fieldTitle", "fieldType", "_options")})
            for fid in mapping.values() if fid in field_by_id}


def _record_field_value(record, field):
    values = record.get("values") or {}
    title = str(field.get("fieldTitle") or "")
    fid = str(field.get("fieldID") or "")
    return values.get(title, values.get(fid))


_CLOUD_REVIEWS = dispatch.PendingReviews()


class _CloudPlans(list):
    """校对身份跟随内存中的整批结果，普通行列表、前端 JSON 不能替代。"""


def _review_cloud(plans, file_id, sheet_id, action):
    result = _CloudPlans(plans)
    result.review_id = secrets.token_urlsafe(24)
    try:
        checked = dispatch.review(openapi.WRITABLE_DOC_KEY, sheet_id, action, (file_id, sheet_id, action, plans))
        _CLOUD_REVIEWS.remember(result.review_id, checked)
    except dispatch.ProtectionError as exc:
        raise MappingError(str(exc)) from None
    return result


def prepare_cloud_updates(field_by_id: dict[str, dict], records: list[dict],
                          updates: list[dict], *, file_id='', sheet_id='') -> list[dict]:
    """把用户暂存的云端单元格编辑变成按 recordID 锁定的预览计划。"""
    if not isinstance(updates, list) or not updates or len(updates) > MAX_CLOUD_EDIT_RECORDS:
        raise MappingError(f"请选择 1–{MAX_CLOUD_EDIT_RECORDS} 条记录并编辑后再预览")
    fields = {str(fid): field for fid, field in field_by_id.items()}
    title_counts = Counter(str(field.get("fieldTitle") or "") for field in fields.values())
    by_record = defaultdict(list)
    for record in records:
        rid = str(record.get("recordID") or "").strip()
        if rid:
            by_record[rid].append(record)
    seen_records: set[str] = set()
    plans = []
    for update in updates:
        if not isinstance(update, dict):
            raise MappingError("修改预览格式无效，请重新选择记录")
        rid = str(update.get("record_id") or "").strip()
        patch = update.get("values")
        if not rid or rid in seen_records or not isinstance(patch, dict) or not patch:
            raise MappingError("修改预览包含空记录、重复记录或空字段，请重新选择")
        seen_records.add(rid)
        matches = by_record.get(rid, [])
        if len(matches) != 1:
            raise MappingError("所选记录已不存在或记录 ID 不唯一，请刷新云端数据")
        record = matches[0]
        values = {}
        snapshot = {}
        fields_used = {}
        changes = []
        for raw_fid, raw in patch.items():
            fid = str(raw_fid or "").strip()
            field = fields.get(fid)
            title = str((field or {}).get("fieldTitle") or "").strip()
            if (field is None or not title
                    or int(field.get("fieldType") or 0) not in CLOUD_EDITABLE_TYPES):
                raise MappingError("所选字段不支持回写，请刷新字段并重新编辑")
            if title_counts[title] != 1:
                raise MappingError(f"云端存在同名字段「{title}」，无法安全回写")
            ok, encoded = _encode(field, raw)
            if not ok:
                raise MappingError(str(encoded))
            old = _record_field_value(record, field)
            if encoded is None:
                if openapi.display_value(field, old).strip():
                    raise MappingError(f"「{title}」不能用空值清除，请保留原内容后再预览")
                continue
            before_key = _value_key(field, old)
            if before_key == _value_key(field, encoded):
                continue
            values[title] = encoded
            snapshot[fid] = before_key
            fields_used[fid] = field
            changes.append({
                "field_id": fid, "field": title,
                "remote": openapi.display_value(field, old),
                "local": openapi.display_value(field, encoded),
            })
        if values:
            plans.append({
                "record_id": rid, "values": values, "changes": changes,
                "_snapshot": snapshot,
                "_strict_snapshot": {fid: _strict_value_key(_record_field_value(record, field))
                                     for fid, field in fields_used.items()},
                "_fields": _field_signature(
                    {fid: fid for fid in fields_used}, fields),
            })
    if not plans:
        raise MappingError("没有检测到可回写的字段变化")
    # 不带目标的调用只能用作本地预演。
    return _review_cloud(plans, file_id, sheet_id, 'cloud') if file_id and sheet_id else plans


def compare(headers: list[str], rows: list[dict], mapping: dict[str, str],
            field_by_id: dict[str, dict], key_col: str,
            records: list[dict], *, row_policy=None) -> list[dict]:
    """逐本地行给出新增 / 更新 / 不变 / 错误，不产生任何写入。"""
    policy = normalize_row_policy(row_policy)
    error = _mapping_error(headers, mapping, field_by_id, key_col)
    if error:
        return [{"row_no": pos, "op": "错误", "key": "",
                 "record_id": "", "values": {}, "changes": [],
                 "message": error} for pos, _ in enumerate(rows, 1)]
    key_field = field_by_id[mapping[key_col]]
    key_title = key_field["fieldTitle"]
    remote_index: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        key = _value_key(key_field, (record.get("values") or {}).get(key_title))
        if key:
            remote_index[key].append(record)
    normalized_keys = []
    for row in rows:
        ok, value = _encode(key_field, row.get(key_col))
        normalized_keys.append(_value_key(key_field, value) if ok and value is not None else "")
    counts = Counter(key for key in normalized_keys if key)
    signature = _field_signature(mapping, field_by_id)
    actions = []
    for pos, (row, key) in enumerate(zip(rows, normalized_keys), 1):
        base = {"row_no": pos, "key": key or str(row.get(key_col) or "").strip(),
                "record_id": "", "values": {}, "changes": [],
                "_fields": signature}
        errors = []
        if not key:
            errors.append("唯一标识为空或格式无法识别")
        elif counts[key] > 1:
            errors.append(f"本地存在 {counts[key]} 行相同标识，请先核对重复行")
        elif len(remote_index.get(key, [])) > 1:
            errors.append("云端存在多行相同标识，无法确定要匹配的记录")
        values = {}
        by_title = {}
        for col, fid in mapping.items():
            if not fid:
                continue
            field = field_by_id[fid]
            ok, encoded = _encode(field, row.get(col))
            if not ok:
                errors.append(str(encoded))
            elif encoded is not None:
                values[field["fieldTitle"]] = encoded
                by_title[field["fieldTitle"]] = field
        if errors:
            actions.append({**base, "op": "错误", "message": "；".join(errors)})
            continue
        record = (remote_index.get(key) or [None])[0]
        existing = (record.get("values") or {}) if record else {}
        changes = []
        changed = {}
        snapshot = {}
        for title, encoded in values.items():
            field = by_title[title]
            current = existing.get(title)
            snapshot[title] = _value_key(field, current)
            if record is None or snapshot[title] != _value_key(field, encoded):
                changed[title] = encoded
                changes.append({"field": title,
                                "local": openapi.display_value(field, encoded),
                                "remote": openapi.display_value(field, current)})
        if record is None:
            actions.append({**base, "op": "新增", "values": values,
                            "changes": changes, "_snapshot": snapshot,
                            "message": "云端没有相同标识，可新增这一行"})
        elif not record.get("recordID"):
            actions.append({**base, "op": "错误",
                            "message": "匹配记录缺少记录 ID，无法安全写入"})
        elif changed:
            actions.append({**base, "op": "更新", "record_id": str(record["recordID"]),
                            "values": changed, "changes": changes, "_snapshot": snapshot,
                            "message": "仅更新：" + "、".join(changed)})
        else:
            actions.append({**base, "op": "不变", "record_id": str(record["recordID"]),
                            "_snapshot": snapshot, "message": "已存在且内容一致，自动跳过"})
    for action in actions:
        action["_row_policy"] = dict(policy)
        matched = action["op"] in {"更新", "不变"}
        if ((matched and policy["matched"] == "skip")
                or (action["op"] == "新增" and policy["unmatched"] == "skip")):
            action.update({"op": "跳过", "values": {}, "changes": [],
                           "message": "按已匹配行策略跳过" if matched else "按未匹配行策略跳过"})
    return actions


def _check_cancelled(is_cancelled, receipt):
    if is_cancelled and is_cancelled():
        exc = MappingError(f"已取消（已写入 {receipt['added'] + receipt['updated']} 行）")
        receipt["cancelled"] = True
        exc.receipt = _public_receipt(receipt)
        raise exc


def _public_receipt(receipt):
    return deepcopy({key: value for key, value in receipt.items() if not key.startswith("_")})


def _ensure_gate(doc_key, tab_id):
    from toolbox import sync_refresh
    allowed, reason = sync_refresh.upload_allowed(doc_key, tab_id)
    if not allowed:
        raise MappingError(f"暂不允许写入：{reason}。请先在中间层完成「同步前刷新」。")


def _read_cloud_state(client, file_id, sheet_id, log):
    try:
        fields = client.get_fields(file_id, sheet_id)
        records = client.get_records(file_id, sheet_id, log)
    except Exception:
        # 读请求失败没有使前面已验证的写入变成未知；外层统一附上已完成回执。
        # 原始响应可能含平台数据，不传给界面、日志或异常链。
        raise MappingError("读取云端字段或记录失败，已停止；请检查网络后重新比对") from None
    return fields, records


@contextmanager
def _selected_write_lock(receipt):
    from toolbox import sync_refresh
    from toolbox.tcdoc import import_pending
    with import_pending._write_lock():
        try:
            yield
        finally:
            if receipt.pop("_attempted", False):
                # 必须在释放跨进程锁之前作废，不能让下一写入方抢到旧刷新记录。
                sync_refresh.invalidate("映射回写已提交，需重新刷新后再写")


def execute_cloud_updates(client, file_id: str, sheet_id: str,
                          preview_actions: list[dict],
                          log: Callable[[str], None], is_cancelled=None, *,
                          undo_state=None) -> dict:
    """逐 recordID 执行云端编辑计划，重读旧值并逐字段核验回写结果。"""
    if undo_state is None:
        return _execute_cloud_actions(client, file_id, sheet_id, preview_actions,
                                      log, is_cancelled)
    with _undo_operation(undo_state):
        return _execute_cloud_actions(client, file_id, sheet_id, preview_actions,
                                      log, is_cancelled, capture_state=undo_state)


def _execute_cloud_actions(client, file_id, sheet_id, preview_actions, log,
                           is_cancelled=None, *, capture_state=None, restore_state=None):
    client.validate_write_target(file_id, sheet_id)
    if (not isinstance(preview_actions, list) or not preview_actions
            or len(preview_actions) > MAX_CLOUD_EDIT_RECORDS):
        raise MappingError("编辑预览已失效，请重新选择记录")
    ids = [str(item.get("record_id") or "") for item in preview_actions
           if isinstance(item, dict)]
    if (len(ids) != len(preview_actions) or any(not rid for rid in ids)
            or len(set(ids)) != len(ids)):
        raise MappingError("编辑预览包含无效或重复记录，请重新载入云端数据")
    preview_actions = deepcopy(preview_actions)
    mode = 'restore' if restore_state is not None else 'cloud'
    basis = (file_id, sheet_id, mode, preview_actions)
    try:
        checked, _ = _CLOUD_REVIEWS.take(getattr(preview_actions, 'review_id', ''), basis)
    except dispatch.ProtectionError as exc:
        raise MappingError(str(exc)) from None
    data_protection.validate_batch_count(len(preview_actions))
    receipt = {"added": 0, "updated": 0, "verified": True,
               "record_ids": [], "unknown_record_outcome": False,
               "cancelled": False}
    if restore_state is not None:
        receipt["restored"] = 0
    capture_started = False
    _check_cancelled(is_cancelled, receipt)
    _ensure_gate(openapi.WRITABLE_DOC_KEY, sheet_id)
    try:
        with _selected_write_lock(receipt):
            _ensure_gate(openapi.WRITABLE_DOC_KEY, sheet_id)
            _check_cancelled(is_cancelled, receipt)
            fields, records = _read_cloud_state(client, file_id, sheet_id, log)
            for action in preview_actions:
                data_protection.validate_write(openapi.WRITABLE_DOC_KEY, sheet_id, {
                    "updateRecords": {"records": [{"recordID": action["record_id"],
                                                    "values": action.get("values") or {}}]}},
                                               fields=fields)
            for index, action in enumerate(preview_actions):
                _check_cancelled(is_cancelled, receipt)
                if index:
                    # 只校验当前行的字段与旧值，避免覆盖预览后云端的并发修改。
                    fields, records = _read_cloud_state(client, file_id, sheet_id, log)
                current_fields = {str(item.get("fieldID") or ""): item
                                  for item in fields if item.get("fieldID")}
                expected_fields = action.get("_fields") or {}
                if not expected_fields or _field_signature(
                        {fid: fid for fid in expected_fields}, current_fields) != expected_fields:
                    raise MappingError("云端字段定义已变化，未继续写入；请刷新后重新编辑")
                rid = str(action["record_id"])
                matches = [item for item in records
                           if str(item.get("recordID") or "") == rid]
                if len(matches) != 1:
                    raise MappingError("所选记录已不存在或记录 ID 不唯一，未继续写入")
                record = matches[0]
                values = {}
                fields_to_check = {}
                for fid, old_key in (action.get("_snapshot") or {}).items():
                    field = current_fields.get(str(fid))
                    if field is None:
                        raise MappingError("云端字段已变化，未继续写入")
                    current = _record_field_value(record, field)
                    if _value_key(field, current) != old_key:
                        raise MappingError("该记录在预览后已被修改，未继续写入；请重新载入后核对")
                    if (_strict_value_key(current) !=
                            (action.get("_strict_snapshot") or {}).get(str(fid))):
                        raise MappingError("字段原值在校对后已变化，未继续写入，请人工核对")
                    fields_to_check[str(fid)] = field
                for change in action.get("changes") or []:
                    fid = str(change.get("field_id") or "")
                    field = fields_to_check.get(fid)
                    title = str((field or {}).get("fieldTitle") or "")
                    if not field or title != change.get("field"):
                        raise MappingError("编辑预览已失效，请刷新字段后重新编辑")
                    if title not in (action.get("values") or {}):
                        raise MappingError("编辑预览缺少变更值，请重新编辑")
                    values[title] = deepcopy(action["values"][title])
                if not values or len(values) != len(action.get("changes") or []):
                    raise MappingError("编辑预览没有可写字段，请重新编辑")
                _check_cancelled(is_cancelled, receipt)
                before = ({fid: deepcopy(_record_field_value(record, field))
                           for fid, field in fields_to_check.items()}
                          if capture_state is not None else {})
                if capture_state is not None and not capture_started:
                    capture_state._start_capture(client, file_id, sheet_id)
                    capture_started = True
                if restore_state is not None:
                    # 消费发生在写请求前：结果未知的记录也不得重放恢复请求。
                    restore_state._consume(rid)
                receipt["_attempted"] = True
                try:
                    with dispatch.sending(client, checked, basis, dispatch.row_update(rid, values)):
                        client.update_records(file_id, sheet_id, [{"recordID": rid, "values": values}])
                    receipt["updated"] += 1
                    saved_fields, saved_records = _read_cloud_state(
                        client, file_id, sheet_id, log)
                    saved_by_id = {str(item.get("fieldID") or ""): item
                                   for item in saved_fields if item.get("fieldID")}
                    saved_matches = [item for item in saved_records
                                     if str(item.get("recordID") or "") == rid]
                    if len(saved_matches) != 1:
                        raise MappingWriteUnknown("写后无法按记录 ID 唯一读回该记录")
                    saved = saved_matches[0]
                    strict_readback = capture_state is not None or restore_state is not None
                    if strict_readback and _field_signature(
                            {fid: fid for fid in expected_fields}, saved_by_id) != expected_fields:
                        raise MappingWriteUnknown("写后字段定义发生变化，无法确认回写结果")
                    for change in action.get("changes") or []:
                        fid = str(change.get("field_id") or "")
                        field = saved_by_id.get(fid)
                        if field is None or _value_key(field, _record_field_value(
                                saved, field)) != _value_key(field, values[field["fieldTitle"]]):
                            raise MappingWriteUnknown("写后字段读回内容与预期不一致")
                        if strict_readback and not _written_value_matches(
                                field, _record_field_value(saved, field), values[field["fieldTitle"]]):
                            raise MappingWriteUnknown("写后字段完整内容与预期不一致")
                    if capture_state is not None:
                        after = {fid: deepcopy(_record_field_value(saved, saved_by_id[fid]))
                                 for fid in fields_to_check}
                        capture_state._remember(rid, fields_to_check, before, after)
                    if restore_state is not None:
                        receipt["restored"] += 1
                    receipt["record_ids"].append(rid)
                except data_protection.ProtectionError:
                    raise
                except Exception as exc:
                    receipt["verified"] = False
                    receipt["unknown_record_outcome"] = True
                    unknown = MappingWriteUnknown(
                        "云端编辑结果未能确认，已停止且不会自动重试；请到表格核对后再操作")
                    unknown.receipt = _public_receipt(receipt)
                    if capture_state is not None or restore_state is not None:
                        raise unknown from None
                    raise unknown from exc
                try:
                    log(f"记录 {rid} 已更新并读回核对（{receipt['updated']}/{len(preview_actions)}）")
                except Exception:
                    if capture_state is None and restore_state is None:
                        raise
                    _check_cancelled(is_cancelled, receipt)
                    raise MappingError("任务反馈中断，已停止；已完成的写入核验记录已保留") from None
    except MappingError as exc:
        if not hasattr(exc, "receipt"):
            exc.receipt = _public_receipt(receipt)
        raise
    except data_protection.ProtectionError:
        if capture_state is None and restore_state is None:
            raise
        protected = MappingError("数据防护已阻止后续写入；已完成的写入核验记录已保留")
        protected.receipt = _public_receipt(receipt)
        raise protected from None
    return receipt


def _written_value_matches(field, actual, expected):
    # 数字/日期允许平台将 int/float 或毫秒 int/str 规范化；其它单元格
    # 保留完整结构，尤其不能忽略文本空白和链接显示标题。恢复快照另取实际读回值。
    if int(field.get("fieldType") or 0) in {2, 4}:
        return _value_key(field, actual) == _value_key(field, expected)
    return _strict_value_key(actual) == _strict_value_key(expected)


def prepare_cloud_undo(client, file_id: str, sheet_id: str,
                       undo_state: CloudUndoState, log: Callable[[str], None],
                       is_cancelled=None) -> list[dict]:
    """用当前会话可信原值生成恢复预览；只读，不绕过后续写入门禁。"""
    with _undo_operation(undo_state):
        client.validate_write_target(file_id, sheet_id)
        undo_state._check_binding(client, file_id, sheet_id)
        _check_cancelled(is_cancelled, {"added": 0, "updated": 0})
        with undo_state._lock:
            plans = deepcopy(list(undo_state._entries.values()))
        fields, records = _read_cloud_state(client, file_id, sheet_id, log)
        current_fields = {str(field.get("fieldID") or ""): field
                          for field in fields if field.get("fieldID")}
        for plan in plans:
            _check_cancelled(is_cancelled, {"added": 0, "updated": 0})
            expected_fields = plan["_fields"]
            if _field_signature({fid: fid for fid in expected_fields}, current_fields) != expected_fields:
                raise MappingError("云端字段定义已变化，不能恢复旧值；请人工核对")
            matches = [row for row in records
                       if str(row.get("recordID") or "") == plan["record_id"]]
            if len(matches) != 1:
                raise MappingError("待恢复的记录已不存在或记录 ID 不唯一，未恢复旧值")
            for fid, expected in plan["_strict_snapshot"].items():
                if _strict_value_key(_record_field_value(matches[0], current_fields[fid])) != expected:
                    raise MappingError("回写后的字段已被再次修改，未恢复旧值；请人工核对")
        return _review_cloud(plans, file_id, sheet_id, "restore")


def execute_cloud_undo(client, file_id: str, sheet_id: str,
                       preview_actions: list[dict], log: Callable[[str], None],
                       is_cancelled=None, *, undo_state: CloudUndoState) -> dict:
    """恢复当前可信预览中的原值；逐条消费，不创建重做或补偿任务。"""
    with _undo_operation(undo_state):
        client.validate_write_target(file_id, sheet_id)
        undo_state._check_binding(client, file_id, sheet_id)
        with undo_state._lock:
            expected = list(undo_state._entries.values())
            if not isinstance(preview_actions, list) or preview_actions != expected:
                raise MappingError("恢复预览已失效，请重新预览最近一次回写")
            plans = deepcopy(preview_actions)
        return _execute_cloud_actions(client, file_id, sheet_id, plans, log,
                                      is_cancelled, restore_state=undo_state)

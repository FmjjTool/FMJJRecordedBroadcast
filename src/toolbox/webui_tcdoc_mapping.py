"""云端记录编辑的 Web 用例；只持有短期内存预览，复用共享逐行执行器。"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import secrets
import threading
import time

from toolbox.table_sort_keys import sort_key, sort_records
from toolbox.tcdoc import mapping_workflow as workflow, openapi

SESSION_TTL = 1800
TARGETS = {
    "official": {"name": "官方动态", "tab_id": "ss_h2uh2s"},
    "live": {"name": "直播记录", "tab_id": "ss_1xgstm"},
}


def _target(tab):
    target = TARGETS.get(str(tab or ""))
    if target is None:
        raise ValueError("请选择「官方动态」或「直播记录」")
    openapi.validate_write_scope(openapi.WRITABLE_DOC_KEY, target["tab_id"])
    return target


def _client():
    # get_cookie 尊重管理层总开关；不使用绕过有效状态的旧读取入口。
    import auth
    try:
        raw = json.loads(auth.get_cookie(openapi.CRED_KEY) or "{}")
        values = [str(raw.get(key) or "").strip()
                  for key in ("client_id", "access_token", "open_id")]
    except Exception:
        raise ValueError("需要登录后重试连接") from None
    if not all(values):
        raise ValueError("需要登录后重试连接")
    return openapi.TdClient(*values)


def _identity(client):
    return hashlib.sha256("\0".join((client.client_id, client.open_id, client.token)).encode()).hexdigest()


class MappingSessions:
    """预览不落盘、不接收主机路径；服务端保存可信计划并防重复提交。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._sessions = {}

    @staticmethod
    def _cloud_fields(fields):
        return [{
            "id": str(field.get("fieldID") or ""),
            "name": str(field.get("fieldTitle") or ""),
            "type": openapi.FIELD_TYPES.get(int(field.get("fieldType") or 0), "其他"),
            "field_type": int(field.get("fieldType") or 0),
            "editable": int(field.get("fieldType") or 0) in workflow.CLOUD_EDITABLE_TYPES,
            "options": deepcopy(field.get("_options") or []),
        } for field in fields if field.get("fieldID") and field.get("fieldTitle")]

    @classmethod
    def _cloud_rows(cls, records, fields):
        result = []
        for record in records:
            rid = str(record.get("recordID") or "").strip()
            if not rid:
                continue
            values = record.get("values") or {}
            shown = {}
            for field in fields:
                fid = str(field.get("fieldID") or "")
                shown[fid] = openapi.display_value(
                    field, values.get(field.get("fieldTitle"), values.get(fid)))
            result.append({"record_id": rid, "values": shown})
        return result

    def _cloud_read(self, tab, log):
        target = _target(tab)
        client = _client()
        file_id = client.convert_file_id(openapi.WRITABLE_DOC_KEY)
        client.validate_write_target(file_id, target["tab_id"])
        fields = client.get_fields(file_id, target["tab_id"])
        records = client.get_records(file_id, target["tab_id"], log)
        return target, client, file_id, fields, records

    @staticmethod
    def _undo_info(item):
        undo = item["undo_state"]
        return {"undo_available": undo.available, "undo_records": undo.record_count,
                "undo_fields": undo.field_count}

    @staticmethod
    def _clear_preview(item):
        item["cloud_preview"] = ""
        item["cloud_plans"] = []
        item["cloud_preview_mode"] = ""

    @classmethod
    def _check_identity(cls, item, client):
        if _identity(client) != item.get("identity"):
            item["undo_state"].clear()
            cls._clear_preview(item)
            raise ValueError("登录状态已变化，请重新读取云端数据")

    @staticmethod
    def _preview_mode(payload):
        mode = str(payload.get("mode") or "edit")
        if mode not in {"edit", "undo"}:
            raise ValueError("云端编辑操作无效")
        return mode

    def cloud_schema(self, tab, log, is_cancelled, session_id=None, *, preserve_undo=True):
        target = _target(tab)
        if is_cancelled():
            return {"cancelled": True}
        sid = str(session_id or "")
        item = None
        if sid:
            with self._lock:
                try:
                    item = self._get(sid)
                except ValueError:
                    # 已过期或未知会话重新读取；不能复用调用方指定的会话标识。
                    sid = ""
                else:
                    if item["busy"]:
                        raise ValueError("此表格已有任务进行中，请等待完成")
                    item["busy"] = True
        try:
            target, client, file_id, fields, records = self._cloud_read(tab, log)
            if is_cancelled():
                return {"cancelled": True}
            identity = _identity(client)
            with self._lock:
                undo = item["undo_state"] if item is not None else workflow.CloudUndoState()
                if item is not None and (not preserve_undo or item["tab"] != tab
                        or item["identity"] != identity or item["file_id"] != file_id):
                    undo.clear()
                state = {
                    "tab": tab, "fields": deepcopy(fields), "busy": bool(item is not None),
                    "touched": time.monotonic(), "identity": identity,
                    "cloud_records": deepcopy(records), "cloud_preview": "",
                    "cloud_plans": [], "cloud_preview_mode": "",
                    "cloud_needs_refresh": False, "file_id": file_id, "undo_state": undo,
                }
                if item is None:
                    sid = secrets.token_urlsafe(24)
                    self._sessions[sid] = state
                else:
                    item.update(state)
                return {"session": sid, "tab": tab, "target": target["name"],
                        "fields": self._cloud_fields(fields), "total": len(records),
                        **self._undo_info(state)}
        finally:
            if item is not None:
                self.release(sid)

    def cloud_rows(self, sid, page=1, query="", sort_column="", direction="", visible=None):
        if direction not in {"", "asc", "desc"}:
            raise ValueError("排序方向无效")
        with self._lock:
            item = self._get(sid)
            if not item.get("cloud_records") and not item.get("fields"):
                raise ValueError("云端数据已过期，请重新读取")
            fields = item["fields"]
            allowed = {str(field.get("fieldID")): field for field in fields}
            visible_ids = [str(fid) for fid in (visible or []) if str(fid) in allowed]
            if not visible_ids:
                visible_ids = [str(field.get("fieldID")) for field in fields[:8]]
            rows = self._cloud_rows(item.get("cloud_records") or [], fields)
            query = str(query or "").strip().casefold()
            if query:
                rows = [row for row in rows if query in (row["record_id"] + " " +
                    " ".join(str(row["values"].get(fid) or "") for fid in allowed)).casefold()]
            if sort_column:
                if sort_column != "record_id" and sort_column not in allowed:
                    raise ValueError("排序列不存在")
                rows = sort_records(rows, lambda row: sort_key(
                    row["record_id"] if sort_column == "record_id"
                    else row["values"].get(sort_column, "")), ascending=direction == "asc")
            total = len(rows)
            pages = max(1, (total + 199) // 200)
            try:
                page = int(page)
            except (TypeError, ValueError):
                page = 1
            page = max(1, min(page, pages))
            return {"rows": rows[(page - 1) * 200:page * 200], "total": total,
                    "page": page, "pages": pages, "visible": visible_ids,
                    "fields": self._cloud_fields(fields),
                    "needs_refresh": bool(item.get("cloud_needs_refresh")),
                    **self._undo_info(item)}

    def cloud_preview(self, payload, log, is_cancelled):
        sid = str(payload.get("session") or "")
        item = self._begin(sid)
        try:
            self._clear_preview(item)
            mode = self._preview_mode(payload)
            if item.get("cloud_needs_refresh"):
                raise ValueError("回写状态已变化，请先刷新云端数据")
            if is_cancelled():
                return {"cancelled": True}
            client = _client()
            self._check_identity(item, client)
            if mode == "undo":
                target = _target(item["tab"])
                file_id = client.convert_file_id(openapi.WRITABLE_DOC_KEY)
                client.validate_write_target(file_id, target["tab_id"])
                if file_id != item["file_id"]:
                    item["undo_state"].clear()
                    raise ValueError("当前文档已变化，请重新读取云端数据")
                plans = workflow.prepare_cloud_undo(
                    client, file_id, target["tab_id"], item["undo_state"], log, is_cancelled)
            else:
                updates = payload.get("updates")
                if not isinstance(updates, list):
                    raise ValueError("修改清单格式无效")
                fields = {str(field.get("fieldID")): field for field in item["fields"]}
                plans = workflow.prepare_cloud_updates(
                    fields, item.get("cloud_records") or [], updates,
                    file_id=item["file_id"], sheet_id=_target(item["tab"])["tab_id"])
            if not plans:
                raise ValueError("没有可撤销的回写，请重新读取后核对" if mode == "undo" else "没有可回写的修改")
            if is_cancelled():
                return {"cancelled": True}
            token = secrets.token_urlsafe(24)
            with self._lock:
                item["cloud_preview"] = token
                item["cloud_plans"] = deepcopy(plans)
                item["cloud_preview_mode"] = mode
            changes = [change for plan in plans for change in plan["changes"]]
            return {"preview": token, "plans": [{"record_id": plan["record_id"],
                "changes": deepcopy(plan["changes"])} for plan in plans],
                "updated": len(plans), "changes": len(changes), "mode": mode,
                **self._undo_info(item)}
        finally:
            self.release(sid)

    def cloud_execute(self, payload, log, is_cancelled):
        if payload.get("confirmed") is not True:
            raise ValueError("请先确认回写范围")
        sid = str(payload.get("session") or "")
        item = self._begin(sid)
        try:
            mode = self._preview_mode(payload)
            if item.get("cloud_needs_refresh"):
                raise ValueError("回写状态已变化，请先刷新云端数据")
            token = str(payload.get("preview") or "")
            if (not token or token != item.get("cloud_preview")
                    or mode != item.get("cloud_preview_mode") or not item.get("cloud_plans")):
                raise ValueError("云端编辑预览已失效，请重新预览")
            plans = deepcopy(item["cloud_plans"])
            self._clear_preview(item)
            target = _target(item["tab"])
            client = _client()
            self._check_identity(item, client)
            file_id = client.convert_file_id(openapi.WRITABLE_DOC_KEY)
            client.validate_write_target(file_id, target["tab_id"])
            if file_id != item["file_id"]:
                item["undo_state"].clear()
                raise ValueError("当前文档已变化，请重新读取云端数据")
            try:
                execute = workflow.execute_cloud_undo if mode == "undo" else workflow.execute_cloud_updates
                result = execute(client, file_id, target["tab_id"], plans, log, is_cancelled,
                                 undo_state=item["undo_state"])
            except workflow.MappingError as exc:
                result = dict(getattr(exc, "receipt", {}) or {})
                result.update(summary=str(exc), error=str(exc),
                              cancelled=bool(result.get("cancelled") or is_cancelled()))
            needs_refresh = bool(result.get("error") or result.get("updated")
                                 or result.get("unknown_record_outcome"))
            with self._lock:
                if needs_refresh:
                    item["cloud_needs_refresh"] = True
                result["needs_refresh"] = bool(item.get("cloud_needs_refresh"))
                result.update(self._undo_info(item), mode=mode)
            self._history(target, result)
            return result
        finally:
            self.release(sid)

    def _get(self, session_id):
        now = time.monotonic()
        for key, item in list(self._sessions.items()):
            if now - item["touched"] > SESSION_TTL and not item["busy"]:
                del self._sessions[key]
        item = self._sessions.get(str(session_id or ""))
        if item is None:
            raise ValueError("云端编辑预览已过期，请重新读取")
        item["touched"] = now
        return item

    def _begin(self, sid):
        with self._lock:
            item = self._get(sid)
            if item["busy"]:
                raise ValueError("此表格已有任务进行中，请等待完成")
            item["busy"] = True
            return item

    def release(self, sid):
        with self._lock:
            item = self._sessions.get(sid)
            if item:
                item["busy"] = False
                item["touched"] = time.monotonic()

    @staticmethod
    def _history(target, result):
        if not (result.get("added") or result.get("updated") or result.get("unknown_record_outcome")):
            return
        from toolbox.tcdoc import push_history
        restoring = result.get("mode") == "undo"
        push_history.record(doc_key=openapi.WRITABLE_DOC_KEY, tab_id=target["tab_id"],
            tab_name=target["name"], source="Web 撤销回写" if restoring else "Web 映射回写",
            status="需核对" if result.get("error") else "成功", added=result.get("added", 0),
            failed=1 if result.get("error") else 0, record_ids=result.get("record_ids", []),
            note=(f"恢复旧值 {result.get('restored', 0)} 条；" if restoring else
                  f"逐行更新 {result.get('updated', 0)} 条；") + str(result.get("summary") or ""))

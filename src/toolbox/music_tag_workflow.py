"""Qt-free music draft use cases; never writes media or configuration.

Workbooks are bounded, short-lived in-memory input sessions, not a second
business store. Results are drafts; the existing tag writer owns persistence.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import base64
import json
import secrets
import threading
import time

from toolbox import music_tag_operations as operations

TTL_SECONDS = 300
MAX_WORKBOOKS = 4
MAX_MEMORY = 4 * 1024 * 1024


@contextmanager
def owned_workflow():
    """A desktop background call owns, and always closes, its private pool."""
    from toolbox.webui.isolated_calls import IsolatedCalls
    calls = IsolatedCalls(timeout=30, max_active=1)
    workflow = MusicTagWorkflow(isolated=calls)
    try:
        yield workflow
    finally:
        try:
            calls.close()
        finally:
            workflow.close()


def preview_text_owned(payload, *, is_cancelled=lambda: False):
    with owned_workflow() as workflow:
        return workflow.text_preview(payload, is_cancelled=is_cancelled)


def preview_matrix_owned(payload, *, is_cancelled=lambda: False):
    with owned_workflow() as workflow:
        return workflow._call("music_tag_xlsx_match", payload, is_cancelled)


def read_xlsx_owned(path, *, is_cancelled=lambda: False):
    """Desktop file-picker input: native no-follow bounded read, then worker."""
    from pathlib import Path
    from toolbox.media_file_guard import locked_directory, valid_name
    selected = Path(path)
    if not valid_name(selected.name) or selected.suffix.lower() != ".xlsx":
        raise ValueError("仅支持不含宏的 .xlsx 表格")
    with locked_directory(selected.parent) as directory:
        with directory.file(selected.name) as stream:
            data = stream.read(operations.MAX_XLSX_BYTES + 1)
    if not data or len(data) > operations.MAX_XLSX_BYTES:
        raise ValueError("表格为空或超过 1 MiB")
    with owned_workflow() as workflow:
        result = workflow._call("music_tag_xlsx_read", {"filename": selected.name,
            "data": base64.b64encode(data).decode("ascii")}, is_cancelled)
    return result["matrix"]["headers"], result["matrix"]["rows"]


class MusicTagPreferences:
    """Use the one configuration owner without broad legacy saves."""
    def read(self):
        from toolbox.config_manager import music_tag_settings_readonly_session
        try:
            with music_tag_settings_readonly_session() as context:
                return {"settings": context["settings"], "revision": context["revision"]}
        except Exception:
            raise ValueError("音乐标签设置暂无法安全读取，请稍后重试") from None

    def save(self, payload):
        from toolbox.config_manager import save_music_tag_settings
        if type(payload) is not dict or set(payload) != {"settings", "revision"}:
            raise ValueError("音乐标签设置参数无效")
        try:
            context = save_music_tag_settings(payload["settings"], payload["revision"])
            return {"settings": context["settings"], "revision": context["revision"], "saved": True}
        except Exception:
            raise ValueError("保存结果暂无法核实，请重新读取设置并核对后重试") from None


class MusicTagWorkflow:
    def __init__(self, *, isolated, clock=time.monotonic):
        if isolated is None or not callable(getattr(isolated, "call", None)):
            raise ValueError("音乐草稿处理服务不可用")
        self._isolated = isolated
        self._clock = clock
        self._lock = threading.Lock()
        self._workbooks = {}
        self._searches = {}
        self._closed = False

    def _call(self, operation, payload, is_cancelled):
        with self._lock:
            if self._closed:
                raise ValueError("音乐草稿服务已停止")
        payload = operations.validate_payload(operation, payload)
        if is_cancelled():
            raise InterruptedError()
        result = self._isolated.call(operation, payload, cancel=is_cancelled)
        result = operations.validate_result(operation, result)
        if is_cancelled():
            raise InterruptedError()
        from toolbox.output_privacy import json_bytes, public_payload
        result = operations.validate_result(operation, public_payload(result))
        json_bytes(result)
        with self._lock:
            if self._closed:
                raise ValueError("音乐草稿服务已停止")
        return result

    def text_preview(self, payload, *, is_cancelled=lambda: False):
        result = self._call("music_tag_text_preview", payload, is_cancelled)
        if [row["id"] for row in result["rows"]] != [row["id"] for row in payload["rows"]]:
            raise ValueError("音乐草稿身份校验失败，请重新预览")
        return result

    def _prune(self):
        now = self._clock()
        for key in list(self._workbooks):
            if self._workbooks[key]["expires"] <= now:
                del self._workbooks[key]
        for key in list(self._searches):
            if self._searches[key]["expires"] <= now:
                del self._searches[key]

    def manual_search(self, payload, *, is_cancelled=lambda: False):
        if type(payload) is not dict or set(payload) != {"context", "title", "artist", "album", "sources"}:
            raise ValueError("音乐查询参数无效")
        context = payload["context"]
        if type(context) is not str or not 1 <= len(context) <= 128:
            raise ValueError("编辑器上下文已失效，请重新打开文件")
        settings = MusicTagPreferences().read()["settings"]
        result = self._call("music_tag_manual_search", {key: payload[key] for key in
            ("title", "artist", "album", "sources")} | {"connector": settings["connector"]}, is_cancelled)
        from music.tag_search import SOURCE_NAMES
        candidates, public = {}, []
        for value in result["candidates"]:
            key = secrets.token_urlsafe(18)
            candidates[key] = value
            public.append({key: value[key] for key in ("title", "artist", "album", "year", "track",
                "disc", "genre", "comment", "duration", "scores")} | {
                "id": key, "source": value["source"], "source_name": SOURCE_NAMES[value["source"]]})
        with self._lock:
            self._prune()
            size = len(json.dumps(candidates, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            if self._closed or size > MAX_MEMORY or sum(value["size"] for value in self._searches.values()) + size > MAX_MEMORY:
                raise ValueError("音乐候选会话暂不可用或超过容量，请稍后重试")
            if len(self._searches) >= 4:
                raise ValueError("候选会话已满，请关闭旧搜索或稍后重试")
            search = secrets.token_urlsafe(24)
            self._searches[search] = {"context": context, "candidates": candidates,
                                      "expires": self._clock() + TTL_SECONDS, "size": size}
        return {"version": 1, "search": search, "context": context, "candidates": public,
                "sources": result["sources"], "expires_in": TTL_SECONDS}

    def manual_preview(self, payload, *, is_cancelled=lambda: False):
        from toolbox.music_tag_manual_operations import TEXT_FIELDS
        expected = {"search", "candidate", "context", "fields", "lyrics", "cover"}
        if type(payload) is not dict or set(payload) != expected:
            raise ValueError("候选预览参数无效")
        for key in ("search", "candidate", "context"):
            if type(payload[key]) is not str or not 1 <= len(payload[key]) <= 128:
                raise ValueError("候选会话无效，请重新搜索")
        fields = payload["fields"]
        if (type(fields) is not list or any(type(key) is not str or key not in TEXT_FIELDS for key in fields)
                or len(set(fields)) != len(fields) or type(payload["lyrics"]) is not bool
                or type(payload["cover"]) is not bool or not (fields or payload["lyrics"] or payload["cover"])):
            raise ValueError("请明确选择需要载入的候选字段")
        with self._lock:
            self._prune()
            if self._closed:
                raise ValueError("音乐草稿服务已停止")
            search = self._searches.get(payload["search"])
            if search is None or search["context"] != payload["context"]:
                raise ValueError("候选会话已过期或文件已切换，请重新搜索")
            candidate = search["candidates"].get(payload["candidate"])
            if candidate is None:
                raise ValueError("候选不属于本次搜索，请重新选择")
            candidate = copy.deepcopy(candidate)
        result = self._call("music_tag_manual_preview", {"candidate": candidate,
            "lyrics": payload["lyrics"], "cover": payload["cover"]}, is_cancelled)
        selected = {key: value for key, value in result["fields"].items()
                    if key in fields or key == "lyrics" and payload["lyrics"]}
        return {"version": 1, "context": payload["context"], "candidate": payload["candidate"],
                "fields": selected, "picture": {"data": result["cover"], "mime": result["cover_mime"],
                    "name": "matched-cover.png" if result["cover_mime"] == "image/png" else "matched-cover.jpg"}
                if result["cover"] else None}

    def xlsx_upload(self, payload, *, is_cancelled=lambda: False):
        result = self._call("music_tag_xlsx_read", payload, is_cancelled)
        matrix = result["matrix"]
        size = sum(len(value.encode("utf-8")) for row in [matrix["headers"], *matrix["rows"]]
                   for value in row)
        with self._lock:
            self._prune()
            if self._closed or len(self._workbooks) >= MAX_WORKBOOKS or sum(
                    value["size"] for value in self._workbooks.values()) + size > MAX_MEMORY:
                raise ValueError("表格会话容量已满，请关闭旧表格或稍后重试")
            key = secrets.token_urlsafe(24)
            self._workbooks[key] = {"matrix": matrix, "size": size,
                                    "expires": self._clock() + TTL_SECONDS}
        return {"version": 1, "workbook": key, "headers": matrix["headers"],
                "row_count": len(matrix["rows"]), "mapping": result["mapping"],
                "duplicates": result["duplicates"], "expires_in": TTL_SECONDS,
                "max_comparisons": operations.MAX_COMPARISONS,
                "fields": [{"key": key, "label": label}
                           for key, label in operations.XLSX_FIELD_LABELS]}

    def xlsx_preview(self, payload, *, is_cancelled=lambda: False):
        if type(payload) is not dict or set(payload) != {"workbook", "mapping", "rows"}:
            raise ValueError("表格匹配参数无效")
        key = payload["workbook"]
        if type(key) is not str or not 1 <= len(key) <= 128:
            raise ValueError("表格会话无效，请重新选择表格")
        with self._lock:
            self._prune()
            workbook = self._workbooks.get(key)
            if workbook is None:
                raise ValueError("表格会话已过期，请重新选择表格")
            matrix = copy.deepcopy(workbook["matrix"])
        result = self._call("music_tag_xlsx_match", {"matrix": matrix,
            "mapping": payload["mapping"], "rows": payload["rows"]}, is_cancelled)
        if [row["id"] for row in result["rows"]] != [row["id"] for row in payload["rows"]]:
            raise ValueError("音乐草稿身份校验失败，请重新预览")
        return result

    def close(self):
        # The application owns and closes its injected worker pool separately.
        # Clearing input sessions never touches media, settings or other pools.
        with self._lock:
            self._closed = True
            self._workbooks.clear()
            self._searches.clear()

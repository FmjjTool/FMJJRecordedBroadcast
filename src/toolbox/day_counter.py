"""Qt-free day-counter use cases and event schema.

Schema v1 stores at most 500 one-time Gregorian events. Each event has a
stable UUID, title, ISO date, optional note and pin state. The JSON file is
the primary user-data store. day_counter_store is its only persistence owner.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import uuid
from datetime import date

from toolbox import day_counter_store as _store
from toolbox.config_layout import check_json_size
from toolbox.config_manager import get_config_dir, get_config_dir_readonly

MAX_EVENTS = 500
MAX_TITLE_CHARS = 80
MAX_NOTE_CHARS = 500
MAX_BATCH_CHARS = 300_000
_PREVIEW_KEY = secrets.token_bytes(32)
_BATCH_DATE = re.compile(r"([0-9]{4})([-/])([0-9]{1,2})\2([0-9]{1,2})")
_ID_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_EVENT_KEYS = {"id", "title", "date", "note", "pinned"}


class DayCounterError(RuntimeError):
    """Safe, user-facing failure from the local event store."""


class DayCounterInputError(ValueError):
    """A title, date or note did not meet the public service contract."""


def _text(value, label: str, maximum: int, *, multiline: bool = False) -> str:
    if type(value) is not str:
        raise DayCounterInputError(f"{label}格式无效")
    value = value.replace("\r\n", "\n").replace("\r", "\n") if multiline else value
    value = value.strip()
    if not value or len(value) > maximum:
        raise DayCounterInputError(f"{label}不能为空且最多 {maximum} 个字符")
    for char in value:
        code = ord(char)
        if code == 127 or code < 32 and not (multiline and char in "\n\t"):
            raise DayCounterInputError(f"{label}含有不支持的控制字符")
        if 0xD800 <= code <= 0xDFFF:
            raise DayCounterInputError(f"{label}格式无效")
    return value


def _event_id(value: str) -> str:
    if type(value) is not str or not _ID_RE.fullmatch(value):
        raise DayCounterInputError("事件标识无效，请刷新后重试")
    return value


def build_event(title: str, target_date: str, note: str = "", pinned: bool = False,
                event_id: str | None = None) -> dict:
    """Normalize one event before any persistence side effect."""
    title = _text(title, "事件名称", MAX_TITLE_CHARS)
    if type(target_date) is not str or not _DATE_RE.fullmatch(target_date):
        raise DayCounterInputError("目标日期无效，请重新选择")
    try:
        parsed_date = date.fromisoformat(target_date)
    except ValueError:
        raise DayCounterInputError("目标日期无效，请重新选择") from None
    if parsed_date.isoformat() != target_date:
        raise DayCounterInputError("目标日期无效，请重新选择")
    if type(note) is not str:
        raise DayCounterInputError("备注格式无效")
    note = note.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(note) > MAX_NOTE_CHARS:
        raise DayCounterInputError(f"备注最多 {MAX_NOTE_CHARS} 个字符")
    for char in note:
        code = ord(char)
        if code == 127 or code < 32 and char not in "\n\t":
            raise DayCounterInputError("备注含有不支持的控制字符")
        if 0xD800 <= code <= 0xDFFF:
            raise DayCounterInputError("备注格式无效")
    if type(pinned) is not bool:
        raise DayCounterInputError("置顶状态无效")
    if event_id is None:
        event_id = uuid.uuid4().hex
    else:
        event_id = _event_id(event_id)
    return {
        "id": event_id,
        "title": title,
        "date": target_date,
        "note": note,
        "pinned": pinned,
    }


def _validate_payload(payload: dict | None) -> list[dict]:
    if payload is None:
        return []
    if (type(payload) is not dict or set(payload) != {"version", "events"}
            or type(payload.get("version")) is not int or payload["version"] != 1
            or type(payload.get("events")) is not list
            or len(payload["events"]) > MAX_EVENTS):
        raise DayCounterError("倒数日数据格式或版本无效，原数据已保留")
    events = []
    seen = set()
    try:
        for item in payload["events"]:
            if type(item) is not dict or set(item) != _EVENT_KEYS or item["id"] is None:
                raise DayCounterInputError("事件字段不完整")
            event = build_event(item["title"], item["date"], item["note"],
                                item["pinned"], item["id"])
            if event["id"] in seen:
                raise DayCounterInputError("事件标识重复")
            seen.add(event["id"])
            events.append(event)
    except (DayCounterInputError, KeyError):
        raise DayCounterError("倒数日数据内容无效，原数据已保留") from None
    return events


def _read_payload() -> dict | None:
    try:
        return _store.load_payload(get_config_dir_readonly())
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise DayCounterError("读取倒数日失败：本地数据无法安全读取，请检查后重试") from None


def list_events() -> list[dict]:
    events = _validate_payload(_read_payload())
    today = date.today()
    for event in events:
        event["days_left"] = (date.fromisoformat(event["date"]) - today).days
    events.sort(key=lambda item: (
        not item["pinned"],
        item["days_left"] < 0,
        item["date"] if item["days_left"] >= 0 else "",
        -item["days_left"] if item["days_left"] < 0 else 0,
        item["title"].casefold(),
        item["id"],
    ))
    return events


def _batch_lines(text: str) -> list[tuple[int, list[str]]]:
    if type(text) is not str or len(text) > MAX_BATCH_CHARS:
        raise DayCounterInputError(f"请粘贴不超过 {MAX_BATCH_CHARS} 个字符的事件清单")
    lines = []
    header_allowed = True
    source = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    for number, line in enumerate(source.split("\n"), 1):
        if not line.strip(" \t"):
            continue
        if len(lines) >= MAX_EVENTS:
            raise DayCounterInputError(f"每次最多录入 {MAX_EVENTS} 行，请分批粘贴")
        columns = [part.strip() for part in line.split("\t" if "\t" in line else "|", 3)]
        if header_allowed:
            header_allowed = False
            if (len(columns) in (2, 3) and columns[0] in ("名称", "事件名称")
                    and columns[1] in ("日期", "目标日期") and columns[2:] in ([], ["备注"])):
                continue
        lines.append((number, columns))
    if not lines:
        raise DayCounterInputError("请先粘贴包含事件名称和目标日期的清单")
    return lines


def _batch_event(columns: list[str]) -> dict:
    if len(columns) not in (2, 3):
        raise DayCounterInputError("每行需要名称、日期和可选备注，请用制表符或 | 分隔")
    match = _BATCH_DATE.fullmatch(columns[1])
    if not match:
        raise DayCounterInputError("日期请按 YYYY-MM-DD 或 YYYY/M/D 填写")
    year, _, month, day = match.groups()
    target_date = f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    try:
        return build_event(columns[0], target_date, columns[2] if len(columns) == 3 else "")
    except DayCounterInputError as exc:
        if str(exc).startswith("目标日期"):
            raise DayCounterInputError("日期不存在，请核对年月日") from None
        raise


def _batch_plan(lines: list[tuple[int, list[str]]], payload: dict | None) -> tuple[dict, list[dict]]:
    events = _validate_payload(payload)
    original = payload["events"] if payload else []
    existing = {(event["title"], event["date"]) for event in events}
    first_lines = {}
    rows, additions = [], []
    errors = 0
    for number, columns in lines:
        try:
            event = _batch_event(columns)
        except DayCounterInputError as exc:
            rows.append({"line": number, "status": "error", "message": str(exc)})
            errors += 1
            continue
        key = (event["title"], event["date"])
        if key in existing:
            status, message = "duplicate", "已有同名同日事件"
        elif key in first_lines:
            status, message = "duplicate", f"与第 {first_lines[key]} 行重复"
        else:
            first_lines[key] = number
            additions.append(event)
            status, message = "new", "待新增"
        rows.append({"line": number, "status": status, "message": message,
                     "title": event["title"], "date": event["date"], "note": event["note"]})

    problem = ""
    if errors:
        problem = "请修正标出的行再预览，本次尚未写入任何事件"
    elif not additions:
        problem = "全部事件都已存在，无需录入"
    elif len(events) + len(additions) > MAX_EVENTS:
        problem = f"最多保存 {MAX_EVENTS} 个事件，还能新增 {MAX_EVENTS - len(events)} 个，请减少条目"
    else:
        try:
            # Legacy entries can contain surrounding whitespace. Keep the exact original fields.
            check_json_size({"version": 1, "events": original + additions}, _store.MAX_FILE_BYTES)
        except ValueError:
            problem = "录入后将超过本地文件大小限制，请减少条目或缩短备注"
    return {"rows": rows, "new": len(additions), "skipped": len(rows) - errors - len(additions),
            "errors": errors, "problem": problem}, additions


def _preview_id(text: str, payload: dict | None) -> str:
    # Bind confirmation to the exact input and the validated snapshot without caching user text.
    data = json.dumps([text, payload], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.digest(_PREVIEW_KEY, data, "sha256").hex()


def preview_batch(text: str) -> dict:
    """Read-only preview. A blocked plan never receives a confirmation identifier."""
    lines = _batch_lines(text)
    payload = _read_payload()
    plan, _ = _batch_plan(lines, payload)
    plan["preview_id"] = "" if plan["problem"] else _preview_id(text, payload)
    return plan


def append_batch(text: str, preview_id: str, *, confirmed: bool) -> dict:
    """Recheck the preview inside the store lock and commit all additions in a single write."""
    if (confirmed is not True or type(preview_id) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", preview_id)):
        raise DayCounterInputError("请先预览并确认要录入的事件")
    lines = _batch_lines(text)
    result = {}

    def apply(payload):
        plan, additions = _batch_plan(lines, payload)
        if plan["problem"] or not hmac.compare_digest(preview_id, _preview_id(text, payload)):
            raise DayCounterInputError("清单或已有事件发生变化，请重新预览后再确认")
        original = payload["events"] if payload else []
        updated = {"version": 1, "events": original + additions}
        _validate_payload(updated)
        result.update(added=len(additions), skipped=plan["skipped"])
        return updated

    try:
        _store.change_payload(get_config_dir(), apply)
    except (DayCounterInputError, DayCounterError):
        raise
    except (OSError, ValueError, TypeError, RecursionError):
        raise DayCounterError("批量录入未能完成，请刷新核对本地事件后重新预览") from None
    return result


def save_event(title: str, target_date: str, note: str = "", pinned: bool = False,
               event_id: str | None = None) -> dict:
    event = build_event(title, target_date, note, pinned, event_id)

    def apply(payload):
        events = _validate_payload(payload)
        if event_id is None:
            if len(events) >= MAX_EVENTS:
                raise DayCounterError(f"最多保存 {MAX_EVENTS} 个事件，请先删除不再需要的条目")
            events.append(event)
        else:
            index = next((i for i, old in enumerate(events) if old["id"] == event_id), None)
            if index is None:
                raise DayCounterError("所选事件已不存在，请刷新后重试")
            events[index] = event
        return {"version": 1, "events": events}

    try:
        _store.change_payload(get_config_dir(), apply)
    except DayCounterError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise DayCounterError("保存倒数日失败：本地数据未安全更新，请检查后重试") from None
    return dict(event)


def set_pinned(event_id: str, pinned: bool) -> dict:
    event_id = _event_id(event_id)
    if type(pinned) is not bool:
        raise DayCounterInputError("置顶状态无效")

    def apply(payload):
        events = _validate_payload(payload)
        for event in events:
            if event["id"] == event_id:
                event["pinned"] = pinned
                return {"version": 1, "events": events}
        raise DayCounterError("所选事件已不存在，请刷新后重试")

    try:
        _store.change_payload(get_config_dir(), apply)
    except DayCounterError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise DayCounterError("更新置顶状态失败：本地数据未安全更新，请检查后重试") from None
    return {"id": event_id, "pinned": pinned}


def delete_event(event_id: str) -> None:
    event_id = _event_id(event_id)

    def apply(payload):
        events = _validate_payload(payload)
        remaining = [event for event in events if event["id"] != event_id]
        if len(remaining) == len(events):
            raise DayCounterError("所选事件已不存在，请刷新后重试")
        return {"version": 1, "events": remaining}

    try:
        _store.change_payload(get_config_dir(), apply)
    except DayCounterError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise DayCounterError("删除倒数日失败：本地数据未安全更新，请检查后重试") from None

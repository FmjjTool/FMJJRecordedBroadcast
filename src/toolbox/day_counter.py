"""Qt-free day-counter use cases and event schema.

Schema v1 stores at most 500 one-time Gregorian events. Each event has a
stable UUID, title, ISO date, optional note and pin state. The JSON file is
the primary user-data store. day_counter_store is its only persistence owner.
"""

from __future__ import annotations

import re
import uuid
from datetime import date

from toolbox import day_counter_store as _store
from toolbox.config_manager import get_config_dir, get_config_dir_readonly

MAX_EVENTS = 500
MAX_TITLE_CHARS = 80
MAX_NOTE_CHARS = 500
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
            if type(item) is not dict or set(item) != _EVENT_KEYS:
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


def list_events() -> list[dict]:
    try:
        events = _validate_payload(_store.load_payload(get_config_dir_readonly()))
    except DayCounterError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise DayCounterError("读取倒数日失败：本地数据无法安全读取，请检查后重试") from None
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

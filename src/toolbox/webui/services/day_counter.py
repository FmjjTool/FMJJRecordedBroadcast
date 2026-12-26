"""Thin WebUI adapter for the shared day-counter use cases."""

from __future__ import annotations

from toolbox import day_counter


class DayCounterService:
    def list_events(self) -> dict:
        return {"events": day_counter.list_events()}

    def preview_batch(self, payload: dict):
        body = _object_payload(payload, {"text"})
        return _batch_response(day_counter.preview_batch, text=body.get("text"))

    def append_batch(self, payload: dict):
        body = _object_payload(payload, {"text", "preview_id", "confirmed"})
        return _batch_response(day_counter.append_batch, text=body.get("text"),
                               preview_id=body.get("preview_id"), confirmed=body.get("confirmed"))

    def save_event(self, payload: dict) -> dict:
        body = _object_payload(payload, {"title", "date", "note", "pinned", "id"})
        event = day_counter.save_event(
            title=body.get("title"),
            target_date=body.get("date"),
            note=body.get("note", ""),
            pinned=body.get("pinned", False),
            event_id=body.get("id"),
        )
        return {"event": event}

    def set_pinned(self, payload: dict) -> dict:
        body = _object_payload(payload, {"id", "pinned"})
        return {"event": day_counter.set_pinned(body.get("id"), body.get("pinned"))}

    def delete_event(self, payload: dict) -> dict:
        body = _object_payload(payload, {"id"})
        day_counter.delete_event(body.get("id"))
        return {"deleted": True}


def _batch_response(operation, **kwargs):
    try:
        return operation(**kwargs)
    except day_counter.DayCounterInputError as exc:
        return 400, {"error": str(exc)}
    except day_counter.DayCounterError as exc:
        return 409, {"error": str(exc)}


def _object_payload(payload: dict, allowed_keys: set[str]) -> dict:
    if (type(payload) is not dict
            or any(type(key) is not str or key not in allowed_keys for key in payload)):
        raise ValueError("倒数日参数格式无效")
    return payload

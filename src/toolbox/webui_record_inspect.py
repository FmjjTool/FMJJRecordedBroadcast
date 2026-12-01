"""Qt-free L3 entry for the existing read-only Bilibili room probe.

Other platforms may have cache/browser side effects and are intentionally not
registered in the isolated worker. No recording or desktop control is exposed.
"""
from __future__ import annotations


def inspect_bili(payload):
    if (type(payload) is not dict or set(payload) != {"platform", "room"} or
            type(payload.get("platform")) is not str or payload["platform"] != "bili" or
            type(payload.get("room")) is not str or
            not 0 < len(payload["room"]) <= 2048):
        raise ValueError("房间探测参数无效")
    from toolbox.live_room_resolver import parse_room_input
    room = parse_room_input("bili", payload["room"])
    if not room:
        raise ValueError("无法识别房间号")
    from toolbox import live_record
    info = live_record.fetch_info("bili", str(room))
    if type(info) is not dict:
        raise ValueError("房间探测响应无效")
    qualities = info.get("qualities") or {}
    if type(qualities) is not dict or len(qualities) > 64:
        raise ValueError("房间探测响应无效")
    online = info.get("online") or 0
    if type(online) is str and len(online) <= 20 and online.isdigit():
        online = int(online)
    if type(online) is not int or not 0 <= online <= 2 ** 63 - 1:
        raise ValueError("房间探测响应无效")
    return {"platform": "bili", "room": str(room), "name": info.get("name") or "",
            "live": bool(info.get("live")), "online": online,
            "title": info.get("title") or "", "qualities": list(qualities),
            "stream": bool(info.get("stream")), "error": info.get("error") or ""}

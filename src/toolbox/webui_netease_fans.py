"""WebUI 乐迷团统计：读取本地快照，并支持按歌手 ID 或主页链接抓取。

复用共享用例 ``netease_fans_service``（L3）与快照存储（L5）；本模块 Qt-free，
只返回去除绝对路径的稳定 DTO，不直接访问平台接口或文件系统。
"""

from __future__ import annotations

import json

from toolbox import netease_fans_service as service
from toolbox.output_privacy import json_bytes, public_payload
from toolbox.task_file_log import clean_message

_NOTE = "抓取后保存快照到统一导出目录的「账号追踪/网易云乐迷团」；未登录网易云时今日听歌与笔记人数可能为 0。"
_MAX_ROWS = 200


def _public_output(value):
    """Return only a bounded, safe final JSON representation."""
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:  # noqa: BLE001 - fixed failure text can also collide
        raise ValueError("乐迷团统计结果无法安全输出") from None


def _snapshot_row(data: dict) -> dict:
    meta, artist, group, stats = (data["meta"], data["artist"],
                                  data["group"], data["stats"])
    return {
        "artist_id": meta["artist_id"],
        "artist": artist["name"],
        "group": group["name"],
        "group_id": meta["group_id"],
        "fans_nameplate": group["fans_nameplate"],
        "brief": group["brief"],
        "fetched_at": meta["fetched_at"],
        "date": meta["date"],
        "logged_in": meta["logged_in"],
        "total_members": stats["total_members"],
        "active_members": stats["active_members"],
        "new_members_week": stats["new_members_week"],
        "played_song_uv": stats["played_song_uv"],
        "fans_note_uv": stats["fans_note_uv"],
    }


def overview() -> dict:
    snapshots = service.list_snapshots()
    deltas = service.snapshot_deltas(snapshots)
    rows = []
    for item, change in list(zip(snapshots, deltas))[:_MAX_ROWS]:
        row = _snapshot_row(item)
        row["changes"] = dict(change["deltas"])
        row["previous_at"] = change["previous_at"]
        rows.append(row)
    return _public_output({"snapshots": rows, "total": len(rows), "note": _NOTE})


def fetch(payload: dict, on_progress=None, on_log=None, is_cancelled=None) -> dict:
    """确认后抓取一次并保存快照；返回去除路径的公开结果。"""
    if not isinstance(payload, dict):
        raise ValueError("请求格式不正确")
    if payload.get("confirmed") is not True:
        raise ValueError("请先确认抓取并保存快照")
    artist = payload.get("artist")
    if (type(artist) is not str or not artist.strip() or len(artist.strip()) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in artist)):
        raise ValueError("请输入网易云歌手 ID 或主页链接")
    artist = artist.strip()
    if is_cancelled is not None and not callable(is_cancelled):
        raise ValueError("取消参数无效")

    def say(message) -> None:
        try:
            message = json.loads(json_bytes(public_payload(clean_message(message))))
        except Exception:  # noqa: BLE001 - unsafe output reaches neither callback
            return
        if type(message) is not str:
            return
        if on_log:
            on_log(message)
        if on_progress:
            on_progress(None, message)

    if is_cancelled is not None and is_cancelled():
        return _public_output({"cancelled": True, "summary": "已取消，未抓取"})
    say("正在读取乐迷团统计")
    try:
        result = service.fetch_and_save(artist, is_cancelled=is_cancelled)
    except service.FansServiceError as exc:
        if exc.code == "cancelled":
            return _public_output({"cancelled": True, "summary": "已取消，未保存快照"})
        raise ValueError(str(exc)) from None
    except Exception:  # noqa: BLE001 - 统一出口不泄露原始异常
        raise ValueError("抓取或保存失败，请检查网络、登录状态与导出目录权限后重试") from None
    data = result["data"]
    row = _snapshot_row(data)
    return _public_output({
        **row,
        "summary": (f"「{row['artist']}」乐迷团统计已保存：今日听歌 {row['played_song_uv']:,} 人，"
                    f"成员 {row['total_members']:,} 人"),
        "note": _NOTE,
    })

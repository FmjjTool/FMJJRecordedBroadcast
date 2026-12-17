"""网易云乐迷团统计用例（L3，Qt-free）。

输入歌手 ID 或主页链接，经 L4 适配器读取乐迷团统计，再由 L5 唯一写入方保存快照。
登录信息由统一认证管理层只读获取；未登录或登录失效时匿名读取，平台对今日听歌 UV 与
今日发布笔记 UV 返回 0。桌面页、WebUI 与定时任务共用本用例，不直接访问平台或文件。
"""

from __future__ import annotations

from datetime import date
from itertools import groupby

LOGIN_HINT = "未登录网易云时，今日听歌人数与今日发布笔记人数可能为 0；请先登录网易云后再抓取。"
LOGIN_EXPIRED_WARNING = "当前未使用网易云登录，今日听歌人数与今日发布笔记人数可能为 0。"
DEFAULT_ARTIST = "封茗囧菌"


class FansServiceError(ValueError):
    """面向用户的用例错误；code 为稳定分类，消息不含凭据、路径或响应原文。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def parse_artist_id(text) -> str:
    from platforms.netease_fans_group import FansGroupError, parse_artist_id as _parse
    try:
        return _parse(text)
    except FansGroupError as exc:
        raise FansServiceError(exc.code, exc.message) from None


def _request_cookie() -> str:
    """只读获取采集用登录信息；读取失败回落匿名，不影响成员统计读取。"""
    try:
        from auth import get_netease_cookie
        value = get_netease_cookie()
        return value if isinstance(value, str) else ""
    except Exception:  # noqa: BLE001 - 统一认证读取失败不泄露细节
        return ""


def fetch_and_save(text, *, is_cancelled=None) -> dict:
    """抓取并保存一个歌手的乐迷团统计；返回 {data, path}。"""
    artist_id = parse_artist_id(text)
    if is_cancelled is not None and not callable(is_cancelled):
        raise FansServiceError("invalid_input", "取消参数无效")
    if is_cancelled is not None and is_cancelled():
        raise FansServiceError("cancelled", "已取消")
    from platforms import netease_fans_group as adapter
    try:
        data = adapter.fetch_fans_group(
            artist_id, cookie=_request_cookie(), is_cancelled=is_cancelled)
    except adapter.FansGroupError as exc:
        if exc.code == "cancelled":
            raise FansServiceError("cancelled", "已取消") from None
        raise FansServiceError(exc.code, exc.message) from None
    except Exception:  # noqa: BLE001 - 不把底层细节或凭据带出用例
        raise FansServiceError("network", "网络异常，请检查网络或代理后重试") from None
    if is_cancelled is not None and is_cancelled():
        raise FansServiceError("cancelled", "已取消")
    from toolbox import netease_fans_store as store
    try:
        path = store.save_snapshot(data)
    except ValueError:
        raise FansServiceError("parse_changed", "乐迷团接口返回格式已变化，暂无法保存统计") from None
    except Exception:  # noqa: BLE001 - 文件系统错误不包含路径
        raise FansServiceError("save_failed", "保存快照失败，请检查导出目录权限后重试") from None
    return {"data": data, "path": path}


def list_snapshots() -> list[dict]:
    """只读返回本地历史快照（最多 1000 条，按抓取时间倒序）。"""
    from toolbox import netease_fans_store as store
    try:
        return store.history_snapshots()
    except Exception:  # noqa: BLE001 - 读取失败按无本地快照展示
        return []


def snapshot_deltas(rows: list[dict]) -> list[dict]:
    """比较有效快照的前次统计，结果与输入同序且不修改输入。

    同秒记录各自比较更早的一次；前次同秒有不同统计时无法确定先后，省略标记。
    日计数只在同日、登录标记相同时比较，周计数只在同 ISO 年/周比较。
    """
    result = [{"previous_at": "", "deltas": {}} for _ in rows]
    groups = {}
    for index, snapshot in enumerate(rows):
        meta = snapshot["meta"]
        groups.setdefault((meta["artist_id"], meta["group_id"]), []).append(index)
    for indices in groups.values():
        indices.sort(key=lambda index: rows[index]["meta"]["fetched_at"])
        previous = None
        for _stamp, bucket in groupby(indices, key=lambda i: rows[i]["meta"]["fetched_at"]):
            current_indices = list(bucket)
            for index in current_indices:
                if previous is None:
                    continue
                current = rows[index]
                meta, old_meta = current["meta"], previous["meta"]
                keys = ["total_members", "active_members"]
                if (meta["date"] == old_meta["date"]
                        and meta["logged_in"] == old_meta["logged_in"]):
                    keys.extend(("played_song_uv", "fans_note_uv"))
                if (date.fromisoformat(meta["date"]).isocalendar()[:2]
                        == date.fromisoformat(old_meta["date"]).isocalendar()[:2]):
                    keys.append("new_members_week")
                changes = {key: current["stats"][key] - previous["stats"][key]
                           for key in keys}
                result[index] = {"previous_at": old_meta["fetched_at"],
                                 "deltas": {key: value for key, value in changes.items() if value}}
            candidate = rows[current_indices[0]]
            previous = candidate if all(
                rows[i]["stats"] == candidate["stats"]
                and rows[i]["meta"]["logged_in"] == candidate["meta"]["logged_in"]
                for i in current_indices) else None
    return result


def latest_for(artist_id) -> dict | None:
    from toolbox import netease_fans_store as store
    try:
        return store.latest_for(artist_id)
    except Exception:  # noqa: BLE001
        return None

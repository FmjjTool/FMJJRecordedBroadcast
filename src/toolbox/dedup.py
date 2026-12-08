"""采集内容去重键（collected.db / increment.db 共用）。

键优先级：video_id（稳定平台 ID）→ video_url → raw_url。
抖音 CDN 直链带签名/过期参数，不能当键；用户主页链接（raw_url）也不能当键。
"""

from __future__ import annotations


def merge_collected_snapshot(previous: dict, current: dict) -> dict:
    """同一稳定作品重采集：更新有效字段，保留未返回的完整正文/图片/原文。

    不是历史快照列表；计数为 0 仍是有效新值，较早的采集快照不覆盖较新值。
    不允许稳定键碰撞时把其它平台或作品覆盖成当前作品。
    """
    from datetime import datetime
    if type(previous) is not dict or type(current) is not dict:
        raise ValueError("采集快照格式无效")
    for field in ("platform", "video_id"):
        if previous.get(field) and current.get(field) and previous[field] != current[field]:
            raise ValueError("采集稳定键对应的作品身份不一致，原记录保留")

    def timestamp(record):
        try:
            return datetime.fromisoformat(record.get("fetched_at", "")).timestamp()
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    old_time, new_time = timestamp(previous), timestamp(current)
    if old_time is not None and new_time is not None and new_time < old_time:
        return previous

    def merge(old, new, depth=0):
        if depth > 32:
            raise ValueError("采集快照层级超过预算")
        result = dict(old)
        for key, value in new.items():
            if value is None or value == "" or value == [] or value == {}:
                if key not in result:
                    result[key] = value
                continue
            if type(value) is dict and type(result.get(key)) is dict:
                result[key] = merge(result[key], value, depth + 1)
            else:
                result[key] = value
        return result

    return merge(previous, current)


def collect_key(info) -> str:
    """返回采集条目的稳定去重键；支持 dataclass 对象与字典。"""
    if isinstance(info, dict):
        return str(info.get("video_id") or info.get("video_url")
                   or info.get("raw_url") or "").strip()
    return str(getattr(info, "video_id", "") or getattr(info, "video_url", "")
               or getattr(info, "raw_url", "") or "").strip()

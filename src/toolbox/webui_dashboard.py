"""工作台 Web 用例：复用本地只读统计，不持有桌面页面状态。"""

from __future__ import annotations

from toolbox.dashboard_stats import load_dashboard_data
from toolbox import dashboard_records
from toolbox.public_json import checked_public


@checked_public
def overview() -> dict:
    """返回共享数据总览；不触发采集、同步或平台写入。"""
    return dashboard_records._public(load_dashboard_data())


@checked_public
def watch_settings() -> dict:
    return dashboard_records.watch_settings()


@checked_public
def save_watch_settings(payload) -> dict:
    return dashboard_records.save_watch_settings(payload)


@checked_public
def recent_changes(source="all", page=1, page_size=20, order="time", direction="desc") -> dict:
    return dashboard_records.recent_changes(source, page, page_size, order, direction)


@checked_public
def record_detail(record_id) -> dict:
    return dashboard_records.record_detail(record_id)

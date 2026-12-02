"""工作台只读数据服务。"""

from __future__ import annotations

from toolbox import webui_dashboard


class DashboardService:
    def overview(self) -> dict:
        return webui_dashboard.overview()

    def watch_settings(self) -> dict:
        return webui_dashboard.watch_settings()

    def save_watch_settings(self, payload) -> dict:
        return webui_dashboard.save_watch_settings(payload)

    def recent_changes(self, source="all", page=1, page_size=20, order="time", direction="desc") -> dict:
        return webui_dashboard.recent_changes(source, page, page_size, order, direction)

    def record_detail(self, record_id) -> dict:
        return webui_dashboard.record_detail(record_id)

"""媒体筛选 WebUI 适配（L2）：源文件夹、扫描、预览与分类写操作。"""

from __future__ import annotations

import sqlite3

from toolbox import webui_image_sorter
from toolbox.webui.jobs import JobCancelled


class ImageSorterService:
    def __init__(self, jobs=None):
        self.jobs = jobs

    def overview(self) -> dict:
        return webui_image_sorter.overview()

    def scan(self, kind: str, keyword: str, limit: int) -> dict:
        return webui_image_sorter.scan(kind, keyword, limit)

    def file(self, ref: str, preview: bool = False):
        return webui_image_sorter.resolve(ref, preview=preview)

    def transfer(self, payload: dict) -> dict:
        return webui_image_sorter.transfer(
            payload.get("refs") or [], str(payload.get("mode") or ""),
            str(payload.get("target") or ""), payload.get("confirmed") is True)

    def delete(self, payload: dict) -> dict:
        return webui_image_sorter.delete_to_trash(
            payload.get("refs") or [], payload.get("confirmed") is True)

    def rename(self, payload: dict) -> dict:
        return webui_image_sorter.rename(
            str(payload.get("ref") or ""), str(payload.get("name") or ""),
            payload.get("confirmed") is True)

    def md5_filter(self, payload: dict) -> dict:
        refs = payload.get("refs") or []
        if self.jobs is None:
            return webui_image_sorter.md5_filter(refs)

        def work(task):
            try:
                return webui_image_sorter.md5_filter(
                    refs,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=lambda done, total, message: task.update(
                        message, (done / total) if total else None),
                )
            except InterruptedError as exc:
                raise JobCancelled() from exc
            except (OSError, sqlite3.Error) as exc:
                raise ValueError("媒体分析失败：文件或缓存不可用，请刷新扫描后重试") from exc

        return {"job": self.jobs.submit("image_sorter_md5", work).id}

    def duplicates(self, payload: dict) -> dict:
        refs = payload.get("refs") or []
        keep_rule = str(payload.get("keep_rule") or "latest")
        if keep_rule not in ("latest", "manual"):
            raise ValueError("重复文件保留规则不正确")
        if self.jobs is None:
            return webui_image_sorter.duplicate_scan(refs, keep_rule=keep_rule)

        def work(task):
            try:
                return webui_image_sorter.duplicate_scan(
                    refs,
                    keep_rule=keep_rule,
                    is_cancelled=lambda: bool(task.cancel_requested),
                    on_progress=lambda done, total, message: task.update(
                        message, (done / total) if total else None),
                )
            except InterruptedError as exc:
                raise JobCancelled() from exc
            except (OSError, sqlite3.Error) as exc:
                raise ValueError("媒体分析失败：文件或缓存不可用，请刷新扫描后重试") from exc

        return {"job": self.jobs.submit("image_sorter_duplicates", work).id}

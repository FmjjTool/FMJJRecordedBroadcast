"""批量改名 WebUI 适配（L2）：预览与执行改名。"""

from __future__ import annotations

from toolbox import webui_rename_batch
from toolbox.webui_rename_batch import FIELDS


def _options(payload: dict) -> dict:
    """按中间层的字段表整表透传，不逐个点名，避免漏字段。"""
    return {name: payload[name] for name in FIELDS if name in payload}


class RenameBatchService:
    def __init__(self, *, isolated=None):
        self._isolated = isolated

    def overview(self) -> dict:
        return webui_rename_batch.overview()

    def preview(self, payload: dict) -> dict:
        if type(payload) is not dict or set(payload) - {"path", *FIELDS}:
            raise ValueError("批量改名预览参数格式无效")
        path = payload.get("path")
        if type(path) is not str or not path:
            raise ValueError("请填写要扫描的文件夹")
        return webui_rename_batch.preview(path, _options(payload),
                                          isolated=self._isolated)

    def execute(self, payload: dict) -> dict:
        return webui_rename_batch.execute(payload)

    def undo_preview(self, payload: dict) -> dict:
        return webui_rename_batch.undo_preview(payload)

    def undo_execute(self, payload: dict) -> dict:
        return webui_rename_batch.undo_execute(payload)

    def receipt(self, payload: dict) -> dict:
        return webui_rename_batch.receipt(payload)

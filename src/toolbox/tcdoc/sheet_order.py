"""Read-only sheet order from the user's 2026-12-30 reference screenshot.

This is the supplied display standard, not a live Tencent document order.
It performs no I/O and grants no additional reading or writing capability.
"""

from __future__ import annotations

from collections.abc import Iterable


_DOCUMENT_KEY = "DRnd3bkhkQUR1aEJr"
_STANDARD = (
    ("33mt1g", "囧菌百科"),
    ("ss_ktwk0t", "完整歌曲"),
    ("ss_rvstfu", "歌曲片段"),
    ("ss_e1kkm2", "线下活动"),
    ("ss_m4q6fa", "奖讯热榜"),
    ("ss_ekd4cz", "周边图鉴"),
    ("ss_1xgstm", "直播记录"),
    ("ss_h2uh2s", "官方动态"),
    ("ss_nqkthd", "更新日志"),
    ("ss_87lt57", "官方动态「图集数据库」"),
    ("ss_3b0ozq", "专辑索引表「完整歌曲」"),
)
_BY_ID = {tab_id: index for index, (tab_id, _name) in enumerate(_STANDARD)}
_BY_NAME = {name: index for index, (_tab_id, name) in enumerate(_STANDARD)}


def order_sheets(doc_key: str, sheets: Iterable[dict]) -> list[dict]:
    """Return the reference order; preserve unknown and other-document order."""
    if doc_key != _DOCUMENT_KEY:
        return list(sheets)

    def rank(sheet):
        tab_id = sheet.get("tab_id")
        if tab_id in _BY_ID:
            return _BY_ID[tab_id]
        name = sheet.get("tab_name", sheet.get("name"))
        return _BY_NAME.get(name, len(_STANDARD))

    return sorted(sheets, key=rank)

"""Read-only source sheet order with a legacy reference fallback.

The supplied 2026-12-30 screenshot is only used without saved source evidence.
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


def order_sheets(doc_key: str, sheets: Iterable[dict], *,
                 source_order: Iterable[str] | None = None) -> list[dict]:
    """Use validated source IDs first; absent sheets keep their input order.

    Callers validate and bound persisted source IDs before using this pure
    helper. An empty source list has no evidence and uses the legacy fallback.
    """
    source = list(source_order) if source_order is not None else []
    if source:
        positions = {tab_id: index for index, tab_id in enumerate(source)}
        return sorted(sheets, key=lambda sheet: positions.get(sheet.get("tab_id"), len(source)))
    if doc_key != _DOCUMENT_KEY:
        return list(sheets)

    def rank(sheet):
        tab_id = sheet.get("tab_id")
        if tab_id in _BY_ID:
            return _BY_ID[tab_id]
        name = sheet.get("tab_name", sheet.get("name"))
        return _BY_NAME.get(name, len(_STANDARD))

    return sorted(sheets, key=rank)

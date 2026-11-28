"""采集结果 WebUI 写操作用例（L3），复用唯一存储 owner。"""

from __future__ import annotations

from toolbox import collected_store

MAX_DELETE_KEYS = 20000
_MAX_KEY_LENGTH = 4096


def delete_selected(keys, *, db_path=None) -> int:
    """只删除页面明确传入的稳定键，不扩展到刷新后新增的记录。"""
    if not isinstance(keys, (list, tuple)) or not keys:
        raise ValueError("请先勾选要删除的条目")
    if len(keys) > MAX_DELETE_KEYS:
        raise ValueError(f"一次最多删除 {MAX_DELETE_KEYS:,} 条，请减少勾选后重试")
    normalized = []
    for key in keys:
        if (not isinstance(key, str) or not key or key != key.strip()
                or len(key) > _MAX_KEY_LENGTH
                or any(ord(char) < 32 or ord(char) == 127 for char in key)):
            raise ValueError("所选条目无效，请刷新后重试")
        normalized.append(key)
    return collected_store.delete_keys(list(dict.fromkeys(normalized)), db_path=db_path)


def clear_platform(platform, *, db_path=None) -> int:
    """按采集结果页当前平台栏筛选语义清空，不触碰已下载文件。"""
    if not isinstance(platform, str) or platform not in collected_store.COLLECTED_PLATFORM_KEYS:
        raise ValueError("采集结果栏位无效，请刷新页面后重试")
    return collected_store.clear_platform(platform, db_path=db_path)


def clear_all(*, db_path=None) -> int:
    """清空 collected.db 主数据；派生归档与下载文件不在本用例范围。"""
    return collected_store.clear_items(db_path=db_path)

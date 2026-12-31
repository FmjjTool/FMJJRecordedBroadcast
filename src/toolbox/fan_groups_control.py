"""群级启停状态与粉丝群过滤（L3 用例，无 Qt 依赖）。

唯一存储：`config/fan_groups_group_state.json`（schema v1）。
- 每条停用记录固定为 {platform, owner_id, group_id}；
- QQ 群的 owner_id 统一为空字符串，group_id 为群号；
- 其它三个平台按账号归属（owner_id）+ 群 ID 区分；
- 文件缺失时视为全部启用；文件损坏或校验失败时抛出明确错误，调用方 fail-closed，
  不会把损坏状态当成“全部启用”而继续抓取。

停用的语义：
- QQ群：定时快照、手动刷新、头像下载、资料刷新和订阅导入都不再请求该群；
- 抖音/微博/B站：平台接口按账号返回全部群，停用群的新数据不写入、不更新，
  仅保留上次已保存资料；该账号下其他启用群照常更新。
"""
from __future__ import annotations

import re
from pathlib import Path

PLATFORM_ORDER = ("douyin", "weibo", "bilibili", "qqgroup")
PLATFORM_LABELS = {"douyin": "抖音", "weibo": "微博", "bilibili": "B站", "qqgroup": "QQ群"}
STATE_FILENAME = "fan_groups_group_state.json"
STATE_VERSION = 1
MAX_STATE_BYTES = 2 * 1024 * 1024
MAX_DISABLED = 5000

_GROUP_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_QQ_GROUP_NO_RE = re.compile(r"[0-9]{5,12}")
_OWNER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,256}")


def _config_dir() -> Path:
    from toolbox.config_manager import get_config_dir
    return get_config_dir()


def _state_path() -> Path:
    return _config_dir() / STATE_FILENAME


def owner_key(platform: str, owner_id: str) -> str:
    """规范化并校验账号归属；QQ群不按账号区分，统一为空字符串。"""
    if type(platform) is not str or platform not in PLATFORM_LABELS:
        raise ValueError("粉丝群平台无效")
    if type(owner_id) is not str:
        raise ValueError("粉丝群账号归属无效")
    if platform == "qqgroup":
        if owner_id in ("", "all"):
            return ""
        raise ValueError("QQ群账号归属无效")
    if _OWNER_ID_RE.fullmatch(owner_id) is None:
        raise ValueError("粉丝群账号归属无效")
    return owner_id


def _group_key(platform: str, owner_id: str, group_id: str) -> tuple[str, str, str]:
    owner = owner_key(platform, owner_id)
    if type(group_id) is not str:
        raise ValueError("粉丝群编号无效")
    pattern = _QQ_GROUP_NO_RE if platform == "qqgroup" else _GROUP_ID_RE
    if pattern.fullmatch(group_id) is None:
        raise ValueError("粉丝群编号无效")
    return platform, owner, group_id


def _read_disabled() -> set[tuple[str, str, str]]:
    from toolbox.config_layout import read_config_object
    try:
        data = read_config_object(_state_path(), MAX_STATE_BYTES)
    except FileNotFoundError:
        return set()
    except Exception:
        raise ValueError("群启停状态文件无法读取，请检查后再操作") from None
    if data is None:
        return set()
    if (type(data) is not dict or set(data) != {"version", "disabled"}
            or data.get("version") != STATE_VERSION
            or type(data.get("disabled")) is not list
            or len(data["disabled"]) > MAX_DISABLED):
        raise ValueError("群启停状态文件格式无效，已保留原文件")
    disabled: set[tuple[str, str, str]] = set()
    for item in data["disabled"]:
        if type(item) is not dict or set(item) != {"platform", "owner_id", "group_id"}:
            raise ValueError("群启停状态文件格式无效，已保留原文件")
        try:
            key = _group_key(item["platform"], item["owner_id"], item["group_id"])
        except ValueError:
            raise ValueError("群启停状态文件格式无效，已保留原文件") from None
        disabled.add(key)
    return disabled


def _write_disabled(disabled: set[tuple[str, str, str]]) -> None:
    from toolbox.config_layout import read_config_object
    from toolbox.durable_io import atomic_write_json, exclusive_file_lock

    order = {platform: index for index, platform in enumerate(PLATFORM_ORDER)}
    rows = [
        {"platform": platform, "owner_id": owner, "group_id": group_id}
        for platform, owner, group_id in sorted(
            disabled, key=lambda key: (order[key[0]], key[1], key[2]))
    ]
    data = {"version": STATE_VERSION, "disabled": rows}
    path = _state_path()
    lock = path.with_name(path.name + ".lock")
    try:
        with exclusive_file_lock(lock, timeout=5):
            atomic_write_json(path, data)
            if read_config_object(path, MAX_STATE_BYTES) != data:
                raise ValueError
    except Exception:
        raise ValueError("群启停状态保存失败，请稍后重试") from None


def load_disabled_groups() -> set[tuple[str, str, str]]:
    """读取全部停用记录；缺失为空白，损坏时抛出 ValueError。"""
    return _read_disabled()


def disabled_group_ids(platform: str, owner_id: str) -> set[str]:
    owner = owner_key(platform, owner_id)
    return {group_id for p, o, group_id in _read_disabled()
            if p == platform and o == owner}


def group_enabled(platform: str, owner_id: str, group_id: str) -> bool:
    key = _group_key(platform, owner_id, group_id)
    return key not in _read_disabled()


def set_group_enabled(platform: str, owner_id: str, group_id: str, enabled: bool) -> bool:
    """写入单个群的启用/停用状态，并在保存后读回核对。"""
    if type(enabled) is not bool:
        raise ValueError("群启停状态无效")
    key = _group_key(platform, owner_id, group_id)
    disabled = _read_disabled()
    changed = (key in disabled) == enabled
    if changed:
        if enabled:
            disabled.discard(key)
        else:
            if len(disabled) >= MAX_DISABLED:
                raise ValueError("停用群数量超过上限，请先启用部分群")
            disabled.add(key)
        _write_disabled(disabled)
    return True


def clear_group_state(platform: str, owner_id: str, group_id: str) -> bool:
    """取消订阅或删除群后清理其启停记录；不存在时返回 False。"""
    key = _group_key(platform, owner_id, group_id)
    disabled = _read_disabled()
    if key not in disabled:
        return False
    disabled.discard(key)
    _write_disabled(disabled)
    return True


def clear_owner_state(platform: str, owner_id: str) -> bool:
    """取消账号订阅后清理该账号名下的群启停记录。"""
    owner = owner_key(platform, owner_id)
    disabled = _read_disabled()
    kept = {key for key in disabled if not (key[0] == platform and key[1] == owner)}
    if len(kept) == len(disabled):
        return False
    _write_disabled(kept)
    return True


def _group_from_previous(platform: str, row: dict):
    from platforms import fan_groups as fg
    if type(row) is not dict or type(row.get("group_id")) is not str:
        return None
    group_id = row["group_id"]
    if (_QQ_GROUP_NO_RE if platform == "qqgroup" else _GROUP_ID_RE).fullmatch(group_id) is None:
        return None
    values = {"platform": platform}
    for key in ("group_id", "name", "member_count", "member_limit", "group_no",
                "owner_uid", "avatar", "avatar_path", "entry_limit", "tags",
                "notice", "url"):
        if key in row:
            values[key] = row[key]
    try:
        return fg.FanGroup(**values)
    except TypeError:
        return None


def merge_disabled_groups(platform: str, owner_id: str, fresh_groups: list,
                          previous_payload: dict | None) -> tuple[list, set[str]]:
    """从本次结果中排除停用群的新数据，并保留上次已保存的停用群资料。

    返回 (用于页面展示/保存的群列表, 本次跳过的停用群 ID 集合)。
    """
    from platforms import fan_groups as fg
    owner = owner_key(platform, owner_id)
    disabled = disabled_group_ids(platform, owner)
    if not disabled:
        return list(fresh_groups), set()
    kept = []
    skipped: set[str] = set()
    for group in fresh_groups:
        if isinstance(group, fg.FanGroup) and group.group_id in disabled:
            skipped.add(group.group_id)
            continue
        kept.append(group)
    present = {group.group_id for group in kept}
    previous_rows = (previous_payload or {}).get("groups") or []
    if isinstance(previous_rows, list):
        for row in previous_rows:
            if not isinstance(row, dict):
                continue
            group_id = row.get("group_id")
            if group_id not in disabled:
                continue
            skipped.add(group_id)
            if group_id in present:
                continue
            restored = _group_from_previous(platform, row)
            if restored is not None:
                kept.append(restored)
                present.add(group_id)
    return kept, skipped

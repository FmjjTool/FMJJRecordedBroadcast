"""腾讯文档定时采集内容的唯一字段定义与校验（Qt-free L3）。

配置字段版本 1：convert 配置中的 tcdoc_scheduled_actions 为 primary；
唯一写入方仍为 task_center 经 config_manager 保存，本模块只读且不做迁移。
旧配置缺少该字段时保持原有指标、表格行为，不自动订阅修订或成员名单。
修订、成员等数据仍由各自原有 owner 入库和导出，不新建存储。
"""

from __future__ import annotations

CONFIG_KEY = "tcdoc_scheduled_actions"
DEFAULT_ACTIONS = ("history", "tables")
_ACTION_LABELS = (
    ("history", "指标历史 / 采集明细"),
    ("tables", "表格同步"),
    ("revisions", "修订记录（增量）"),
    ("members", "成员名单（全量）"),
)


def validate_settings(values) -> dict:
    """拒绝无效/空/未知内容，按固定顺序去重返回可保存的 DTO。"""
    if not isinstance(values, dict) or set(values) != {"actions"}:
        raise ValueError("腾讯文档采集内容无效，请重新选择")
    actions = values["actions"]
    if not isinstance(actions, (list, tuple)) or not actions:
        raise ValueError("请至少勾选一项腾讯文档采集内容")
    known = {action for action, _label in _ACTION_LABELS}
    if any(not isinstance(action, str) or action not in known for action in actions):
        raise ValueError("腾讯文档采集内容包含未知项，请重新选择")
    selected = set(actions)
    return {"actions": [action for action, _label in _ACTION_LABELS
                        if action in selected]}


def get_actions(cfg=None) -> list[str]:
    """读取已配置动作；仅缺少字段时兼容旧计划，显式空值不回退。"""
    if cfg is None:
        from .config import load_cfg
        cfg = load_cfg()
    return validate_settings({
        "actions": cfg.get(CONFIG_KEY, DEFAULT_ACTIONS),
    })["actions"]


def get_settings(cfg=None) -> dict:
    """供桌面/Web 同源通用计划表单读取，不持有可变界面状态。"""
    return {
        "fields": [{
            "name": "actions", "type": "multiselect",
            "label": "采集内容", "required": True, "summary": "labels",
            "default": list(DEFAULT_ACTIONS),
            "choices": [{"value": action, "label": label}
                        for action, label in _ACTION_LABELS],
        }],
        "values": {"actions": get_actions(cfg)},
        "hint": "采集全部已配置文档；关闭腾讯文档页的「自动维护」后整轮跳过。"
                "修订记录按增量抓取，成员名单需要文档管理权限。",
    }

"""校对层共享的纯值契约；不依赖服务、存储或界面。"""
from collections import OrderedDict

SCHEMA_VERSION = 1
RULES = OrderedDict((
    ("original", "保留原值"), ("text", "转为文本"), ("trim", "去首尾空白"),
    ("number", "转为数字"), ("date", "日期格式"), ("join", "合并数组"),
    ("first", "取第一项"), ("json", "保留为 JSON 文本"),
    ("default", "空值使用默认值"), ("legacy_raw", "原配置的原始字段取值"),
))


class ProofreadError(ValueError):
    """校对条件失效或需要用户修正的输入；不包含原始数据或凭据。"""


def normalize_row_policy(value=None, *, add_only=False):
    """旧方案沿用原行为；显式非法策略拒绝，业务上传禁止更新。"""
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - {"matched", "unmatched"}:
        raise ProofreadError("行处理策略无效，请重新选择已匹配行和未匹配行的动作")
    policy = {"matched": value.get("matched", "skip" if add_only else "update"),
              "unmatched": value.get("unmatched", "add")}
    if (policy["matched"] not in ("update", "skip")
            or policy["unmatched"] not in ("add", "skip")):
        raise ProofreadError("行处理策略无效：已匹配行仅可更新或跳过，未匹配行仅可新增或跳过")
    if add_only and policy["matched"] != "skip":
        raise ProofreadError("业务上传仅支持新增，已匹配行必须跳过")
    return policy

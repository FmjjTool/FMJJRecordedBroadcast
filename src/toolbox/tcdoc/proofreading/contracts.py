"""校对层共享的纯值契约；不依赖服务、存储或界面。"""
from collections import OrderedDict
import json
import math

SCHEMA_VERSION = 1
RULES = OrderedDict((
    ("original", "保留原值"), ("text", "转为文本"), ("trim", "去首尾空白"),
    ("number", "转为数字"), ("date", "日期格式"), ("join", "合并数组"),
    ("first", "取第一项"), ("json", "保留为 JSON 文本"),
    ("default", "空值使用默认值"), ("legacy_raw", "原配置的原始字段取值"),
    ("regex_extract", "正则提取"), ("regex_replace", "正则替换"),
))


class ProofreadError(ValueError):
    """校对条件失效或需要用户修正的输入；不包含原始数据或凭据。"""


def normalize_account_filter(value=None):
    if value is None or value == {}:
        return {}
    if (not isinstance(value, dict) or set(value) != {"field", "values"}
            or not isinstance(value["field"], str) or not value["field"].startswith("/")
            or len(value["field"]) > 4096 or len(value["field"].split("/")) > 42
            or not isinstance(value["values"], list) or len(value["values"]) > 10000
            or any(not isinstance(v, str) or len(v) > 4096 for v in value["values"])):
        raise ProofreadError("来源账号筛选无效，请重新选择账号字段与范围")
    if sum(len(v.encode("utf-8", errors="replace")) for v in value["values"]) > 512 * 1024:
        raise ProofreadError("来源账号筛选范围过大，请缩小所选范围")
    for raw in value["values"]:
        try:
            scalar = json.loads(raw)
            if isinstance(scalar, (dict, list)) or isinstance(scalar, float) and not math.isfinite(scalar):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise ProofreadError("来源账号筛选值无效，请重新选择") from None
    return {"field": value["field"], "values": list(dict.fromkeys(value["values"]))}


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

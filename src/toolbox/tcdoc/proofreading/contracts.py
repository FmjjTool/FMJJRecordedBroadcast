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

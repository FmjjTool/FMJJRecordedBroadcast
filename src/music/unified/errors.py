"""统一音乐解析库的固定错误分类（L3，Qt-free）。

错误码与 ``layering-contract`` 的平台适配策略一致：
``invalid_input / auth_required / rate_limited / not_found / parse_changed /
network_error / blocked / unsupported / cancelled / resource_limit``。

``message`` 只能使用本地固定文案，不得传入平台响应正文、Cookie、签名或带
凭据的 URL；调用方只应展示 ``str(exc)`` 与 ``exc.code``。
"""
from __future__ import annotations

CODES = frozenset({
    "invalid_input", "auth_required", "rate_limited", "not_found",
    "parse_changed", "network_error", "blocked", "unsupported",
    "cancelled", "resource_limit",
})

MESSAGES = {
    "invalid_input": "参数无效，请检查平台、链接或 ID",
    "auth_required": "平台要求登录或当前账号没有可用权限",
    "rate_limited": "请求过于频繁，请稍后再试",
    "not_found": "未找到对应内容（可能已下架或链接失效）",
    "parse_changed": "平台接口结构可能已变化，暂时无法解析",
    "network_error": "网络请求失败，请稍后重试",
    "blocked": "平台暂时拒绝请求，请稍后重试",
    "unsupported": "当前平台或该能力暂不支持",
    "cancelled": "操作已取消",
    "resource_limit": "本次请求超过资源上限，请稍后重试",
}


class UnifiedMusicError(ValueError):
    """统一错误：稳定错误码 + 固定中文提示，不带远程响应内容。"""

    def __init__(self, code: str = "network_error", message: str = ""):
        self.code = code if code in CODES else "network_error"
        super().__init__(message or MESSAGES[self.code])

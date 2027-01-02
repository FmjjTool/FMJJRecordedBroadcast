"""腾讯文档云端拉取的两层通道契约与显式路由。

两层通道相互独立，不共享客户端、会话或凭据，也不做隐式跨层回退：

- ``api``：官方 OpenAPI，使用统一管理器里的 ``tcdoc_openapi`` 凭据；
  由 ``LocalImportClient``、``openapi.TdClient``、``grid_reader``、
  ``dashboard_metrics`` 等适配器发起。
- ``http``：浏览器登录态直连，使用 ``http_api._SessionClient`` /
  ``aio_http.AioClient`` 等适配器发起。

每个拉取操作必须在 ``_POLICIES`` 中声明允许的通道：
- 单通道操作只允许该通道；
- 多通道（``route``）操作必须由调用方按目标明确选择本次通道，不能自动
  合并两份结果或擅自改用另一层凭据。

本模块是 L4 纯策略/路由设施：不读取凭据、不发请求、不写数据。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping

API = "api"
HTTP = "http"
BOTH = "both"

_VALID_CHANNELS = frozenset((API, HTTP))
# 与 tables.SYNC_KINDS 保持一致；两份表数据的读取方式不同。
TABLE_HTTP_KINDS = frozenset(("sheet", "smartsheet"))


class PullLayerError(RuntimeError):
    """拉取通道声明或路由失败；固定安全文案，不包含凭据或响应内容。"""


class PullPolicyError(PullLayerError):
    """拉取操作未声明、声明通道不允许或缺少对应处理器。"""


@dataclass(frozen=True)
class PullPolicy:
    """单个拉取操作的通道声明。

    channels 为允许的通道集合；mode 为 ``single``（只有一个通道）或
    ``route``（允许多个通道，但每次调用只能明确选择一个）。
    """

    channels: tuple[str, ...]
    mode: str
    description: str = ""

    def allows(self, channel: str) -> bool:
        return channel in self.channels


def _policy(channels: tuple[str, ...], *, mode: str = "single",
            description: str = "") -> PullPolicy:
    if (not channels or any(channel not in _VALID_CHANNELS for channel in channels)
            or len(set(channels)) != len(channels)):
        raise ValueError("拉取策略的通道声明无效")
    if mode == "single" and len(channels) != 1:
        raise ValueError("单通道路由必须且只能声明一个通道")
    if mode == "route" and len(channels) < 2:
        raise ValueError("多通道路由至少应声明两个通道")
    if mode not in {"single", "route"}:
        raise ValueError("不支持的拉取策略模式")
    return PullPolicy(tuple(channels), mode, description)


# 按操作声明通道；新增/调整拉取链路时先改这里，再接入对应适配器与调用方。
_POLICIES: Mapping[str, PullPolicy] = MappingProxyType({
    # 官方 API：智能表字段/记录读取（LocalImportClient 全部只读方法）。
    "smartbook.read": _policy(
        (API,), description="智能表字段/记录读取：官方 OpenAPI（LocalImportClient）"),
    # 官方 API：TdClient 的映射/云端编辑读取（字段、记录、文件转换、子表清单）。
    "mapping.read": _policy(
        (API,), description="字段映射与云端编辑读取：官方 OpenAPI（TdClient）"),
    # 官方 API：普通在线表格 grid 读取（grid_reader / http_api._fetch_grid_sheet）。
    "table.grid": _policy(
        (API,), description="普通在线表格 grid 完整读取：官方 OpenAPI（grid_reader）"),
    # 官方 API：管理后台在线表格同步的只读请求。
    "dashboard.sheet.access": _policy(
        (API,), description="管理后台在线表格读取：官方 OpenAPI（spreadsheet v3）"),

    # 直接 HTTP：文档骨架、智能表分段读取。
    "document.skeleton": _policy(
        (HTTP,), description="文档骨架与版本：浏览器登录态直接 HTTP（opendoc）"),
    "table.smartsheet": _policy(
        (HTTP,), description="智能表格 sheet/smartsheet 分段读取：直接 HTTP（opendoc）"),

    # 同时接入两层：按子表类型显式路由；文档骨架仍走 HTTP。
    "table.collect": _policy(
        (API, HTTP), mode="route",
        description="表格全量同步：grid 走 API，sheet/smartsheet 走 HTTP，骨架走 HTTP"),

    # 直接 HTTP：指标、成员、浏览、历史、修订与 AIO 正文读取。
    "metrics.collect": _policy(
        (HTTP,), description="浏览量/成员数/已查看人数指标采集：直接 HTTP"),
    "members.collect": _policy(
        (HTTP,), description="完整成员名单与人数交叉核验：直接 HTTP"),
    "browse.collect": _policy(
        (HTTP,), description="浏览记录逐页读取：直接 HTTP"),
    "history.collect": _policy(
        (HTTP,), description="历史记录视图的云端身份预检：直接 HTTP"),
    "revision.collect": _policy(
        (HTTP,), description="修订记录逐页读取：直接 HTTP"),
    "operation_log.collect": _policy(
        (HTTP,), description="操作记录逐页读取：直接 HTTP"),
    "aio_body.collect": _policy(
        (HTTP,), description="智能文档 AIO 正文/目录/嵌入/表格读取：直接 HTTP"),
})


def policy_for(operation: str) -> PullPolicy:
    """返回操作的通道声明；未声明的操作直接拒绝，避免调用方自行猜测。"""
    if not isinstance(operation, str) or operation not in _POLICIES:
        raise PullPolicyError(f"拉取操作未声明通道策略：{operation!r}")
    return _POLICIES[operation]


def require(operation: str, channel: str) -> PullPolicy:
    """在执行边界校验操作允许走指定通道，不是该通道时拒绝执行。"""
    policy = policy_for(operation)
    if not isinstance(channel, str) or not policy.allows(channel):
        allowed = "、".join(policy.channels)
        raise PullPolicyError(
            f"拉取操作「{operation}」不允许走 {channel!r} 通道（已声明：{allowed}）")
    return policy


def table_channel(kind: str) -> str:
    """表格同步按子表类型选择通道；未知类型拒绝，不猜测回退。"""
    if kind == "grid":
        return API
    if kind in TABLE_HTTP_KINDS:
        return HTTP
    raise PullPolicyError(f"表格类型未声明拉取通道：{kind!r}")


def run_pull(operation: str, *, channel: str | None = None,
             selector: Callable[[str], str] | None = None,
             api: Callable[[], Any] | None = None,
             http: Callable[[], Any] | None = None) -> Any:
    """按操作声明选择并执行一个通道处理器。

    - 单通道操作：自动选择唯一通道；同时传入 selector 或非法通道时拒绝。
    - 多通道 route 操作：必须显式传 channel 或 selector；二者不能同时传。
    - 只执行最终选中的处理器，不自动跨层回退、合并或交换凭据。
    """
    if channel is not None and selector is not None:
        raise PullPolicyError("channel 与 selector 不能同时指定")
    policy = policy_for(operation)
    if channel is None:
        if policy.mode == "single":
            channel = policy.channels[0]
        else:
            if not callable(selector):
                raise PullPolicyError(
                    f"拉取操作「{operation}」声明了多通道，必须明确选择本次通道")
            channel = selector(operation)
    require(operation, channel)
    handlers = {API: api, HTTP: http}
    for name, handler in handlers.items():
        if handler is not None and not callable(handler):
            raise PullPolicyError(f"拉取操作「{operation}」的 {name} 处理器不可调用")
        if handler is not None and name not in policy.channels:
            raise PullPolicyError(
                f"拉取操作「{operation}」提供了未声明的 {name} 通道处理器")
    handler = handlers.get(channel)
    if not callable(handler):
        raise PullPolicyError(f"拉取操作「{operation}」缺少 {channel} 通道处理器")
    return handler()

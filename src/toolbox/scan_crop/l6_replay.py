"""L6 存储 / 回放 / 导出层。

本层先提供回放 provider 注册口：``replay_working_image(slot)`` 按 priority
依次询问 provider，返回非 None 结果即采用；外部 provider 抛错或返回非法值时
跳过并继续后续 provider。内置 ``builtin.legacy_replay`` 为最终兜底，异常保持
原样抛出（例如 ``read_working_image`` 的尺寸不一致 RuntimeError）。
多源海报和附加手动转向只走内置回放，以逐张核对身份和像素并正确转向。

ImageSlot 字段契约与导出函数 ``save_cropped`` 当前仍在页面模块中；后续迁移
导出适配器时可沿用同一注册表模式扩展，不在本阶段扩大改动范围。
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .contracts import CropLayer, LAYER_SPECS, TraceEvent

LAYER = CropLayer.L6_REPLAY_EXPORT
SPEC = next(item for item in LAYER_SPECS if item.layer is LAYER)

_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,63}$")
_BUILTIN_PREFIX = "builtin."
_MAX_PROVIDERS = 16


class ReplayRegistrationError(ValueError):
    """回放 provider 注册参数非法或冲突。"""


@dataclass(frozen=True)
class ReplayHandler:
    name: str
    run: Callable[[Any], Any]
    priority: int = 100
    builtin: bool = False


class _ReplayRegistry:
    def __init__(self, max_providers: int = _MAX_PROVIDERS):
        self._max_providers = max_providers
        self._handlers: list[ReplayHandler] = []
        self._lock = threading.RLock()

    def register(self, handler: ReplayHandler) -> None:
        if not isinstance(handler, ReplayHandler):
            raise ReplayRegistrationError("回放 handler 必须是 ReplayHandler")
        if not isinstance(handler.name, str) or not _NAME_RE.match(handler.name):
            raise ReplayRegistrationError("回放 handler 名称格式非法")
        if handler.builtin and not handler.name.startswith(_BUILTIN_PREFIX):
            raise ReplayRegistrationError("内置回放 handler 必须使用 builtin. 前缀")
        if not handler.builtin and handler.name.startswith(_BUILTIN_PREFIX):
            raise ReplayRegistrationError("builtin. 前缀为保留命名空间")
        if isinstance(handler.priority, bool) or not isinstance(handler.priority, int):
            raise ReplayRegistrationError("回放 handler priority 必须是整数")
        if not (-1000 <= handler.priority <= 1000):
            raise ReplayRegistrationError("回放 handler priority 超出允许范围")
        if not callable(handler.run):
            raise ReplayRegistrationError("回放 handler run 必须可调用")
        with self._lock:
            existing = next((item for item in self._handlers if item.name == handler.name), None)
            if existing is not None:
                if existing.builtin and handler.builtin:
                    self._handlers.remove(existing)
                else:
                    raise ReplayRegistrationError(f"回放 handler 名称已注册：{handler.name}")
            if len(self._handlers) >= self._max_providers:
                raise ReplayRegistrationError("回放 handler 数量超过上限")
            self._handlers.append(handler)
            self._handlers.sort(key=lambda item: (item.priority, item.name))

    def handlers(self) -> tuple[ReplayHandler, ...]:
        with self._lock:
            return tuple(self._handlers)


_REPLAY_REGISTRY = _ReplayRegistry()


def register_replay_provider(
    name: str,
    run: Callable[[Any], Any],
    *,
    priority: int = 100,
    registry: Optional[_ReplayRegistry] = None,
) -> None:
    """注册受信任回放 provider；返回 None 表示不处理，继续询问下一 provider。"""
    target = registry if registry is not None else _REPLAY_REGISTRY
    target.register(ReplayHandler(name=name, run=run, priority=priority, builtin=False))


def register_builtin_replay_provider(
    name: str,
    run: Callable[[Any], Any],
    *,
    priority: int = 1000,
) -> None:
    _REPLAY_REGISTRY.register(ReplayHandler(
        name=name, run=run, priority=priority, builtin=True))


def replay_working_image(
    slot: Any,
    *,
    on_error: Optional[Callable[[str, Exception], None]] = None,
    trace: Optional[list] = None,
):
    built_in_only = getattr(slot, "poster", None) is not None or getattr(slot, "manual_turn", 0) != 0
    for handler in _REPLAY_REGISTRY.handlers():
        if built_in_only and not handler.builtin:
            continue
        started = time.perf_counter()
        if handler.builtin:
            result = handler.run(slot)
            if trace is not None:
                trace.append(TraceEvent(
                    layer=LAYER, handler=handler.name,
                    status="ok" if result is not None else "skipped",
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
            if result is not None:
                return result
            continue
        try:
            result = handler.run(slot)
            if result is None:
                if trace is not None:
                    trace.append(TraceEvent(
                        layer=LAYER, handler=handler.name, status="skipped",
                        elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
                continue
            if trace is not None:
                trace.append(TraceEvent(
                    layer=LAYER, handler=handler.name, status="ok",
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
            return result
        except Exception as exc:
            if trace is not None:
                trace.append(TraceEvent(
                    layer=LAYER, handler=handler.name, status="rejected",
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                    error_type=type(exc).__name__))
            if on_error is not None:
                try:
                    on_error(handler.name, exc)
                except Exception:
                    pass
            continue
    raise RuntimeError("没有可用的工作图回放处理器")
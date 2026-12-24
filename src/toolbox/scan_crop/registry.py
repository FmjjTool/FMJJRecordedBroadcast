"""扫描精裁分层架构：受控阶段注册表与执行器（无 Qt 依赖）。

安全不变量
----------
1. 只允许应用内受信任代码在 import 时注册；不提供配置/磁盘/网络发现或动态加载。
2. ``builtin.`` 命名空间保留给内置实现；外部 handler 禁止使用该前缀。
3. 名称、层归属、priority、covers、总数与输出结构全部校验；顺序确定。
4. 扩展 handler 抛错或返回非法 pieces 时回滚到进入该 handler 前的有效快照，
   不污染后续层；内置 handler 异常保持原样向上抛出。
5. 本模块不是沙箱；注册的 handler 与应用同权限，接入前必须审计其代码。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable, Optional

from .contracts import (CropLayer, LAYER_ORDER, LayerHandler, LayerResult,
                        PipelineContext, TraceEvent)

_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{2,63}$")
_BUILTIN_PREFIX = "builtin."
_MAX_HANDLERS = 64
_MAX_PIECES = 512
_PRIORITY_MIN = -1000
_PRIORITY_MAX = 1000
_ORDER_INDEX = {layer: index for index, layer in enumerate(LAYER_ORDER)}


class HandlerRegistrationError(ValueError):
    """handler 注册参数非法或冲突。"""


class LayerOutputError(RuntimeError):
    """内置 handler 破坏了返回值契约。"""


def validate_pieces(value) -> bool:
    if not isinstance(value, list) or len(value) > _MAX_PIECES:
        return False
    for piece in value:
        if not isinstance(piece, dict):
            return False
        if piece.get("work") is None:
            return False
        shape = piece.get("shape")
        if shape is not None and not isinstance(shape, (tuple, list)):
            return False
        angle = piece.get("angle", 0.0)
        if isinstance(angle, bool) or not isinstance(angle, (int, float)):
            return False
    return True


def _coerce_output(result) -> tuple[list, bool]:
    if isinstance(result, LayerResult):
        return list(result.pieces), bool(result.handled)
    if isinstance(result, list):
        return result, False
    raise LayerOutputError("handler 返回值必须是 LayerResult 或 pieces 列表")


class LayerRegistry:
    """线程安全的分层 handler 注册表；每层按 (priority, name) 排序。"""

    def __init__(self, max_handlers: int = _MAX_HANDLERS):
        if (isinstance(max_handlers, bool) or not isinstance(max_handlers, int)
                or not (1 <= max_handlers <= _MAX_HANDLERS)):
            raise HandlerRegistrationError("max_handlers 超出允许范围")
        self._max_handlers = max_handlers
        self._handlers: list[LayerHandler] = []
        self._lock = threading.RLock()

    def _validate_handler(self, handler: LayerHandler) -> None:
        if not isinstance(handler, LayerHandler):
            raise HandlerRegistrationError("handler 必须是 LayerHandler")
        if not isinstance(handler.name, str) or not _NAME_RE.match(handler.name):
            raise HandlerRegistrationError("handler 名称格式非法")
        if handler.builtin and not handler.name.startswith(_BUILTIN_PREFIX):
            raise HandlerRegistrationError("内置 handler 必须使用 builtin. 前缀")
        if not handler.builtin and handler.name.startswith(_BUILTIN_PREFIX):
            raise HandlerRegistrationError("builtin. 前缀为保留命名空间")
        if not isinstance(handler.layer, CropLayer) or handler.layer not in _ORDER_INDEX:
            raise HandlerRegistrationError("handler 层归属非法")
        if isinstance(handler.priority, bool) or not isinstance(handler.priority, int):
            raise HandlerRegistrationError("handler priority 必须是整数")
        if not (_PRIORITY_MIN <= handler.priority <= _PRIORITY_MAX):
            raise HandlerRegistrationError("handler priority 超出允许范围")
        if not callable(handler.run):
            raise HandlerRegistrationError("handler run 必须可调用")
        if not isinstance(handler.description, str) or len(handler.description) > 200:
            raise HandlerRegistrationError("handler 描述过长或类型非法")
        if not isinstance(handler.covers, tuple):
            raise HandlerRegistrationError("handler covers 必须是元组")
        if handler.covers:
            if not handler.builtin:
                raise HandlerRegistrationError("只有内置 handler 可声明 covers")
            base_index = _ORDER_INDEX[handler.layer]
            for covered in handler.covers:
                if not isinstance(covered, CropLayer) or covered not in _ORDER_INDEX:
                    raise HandlerRegistrationError("covers 含非法层")
                if _ORDER_INDEX[covered] < base_index:
                    raise HandlerRegistrationError("covers 只能向后覆盖当前层及后续层")

    def register(self, handler: LayerHandler) -> None:
        self._validate_handler(handler)
        with self._lock:
            existing = next((item for item in self._handlers if item.name == handler.name), None)
            if existing is not None:
                if existing.builtin and handler.builtin:
                    self._handlers.remove(existing)
                else:
                    raise HandlerRegistrationError(f"handler 名称已注册：{handler.name}")
            if len(self._handlers) >= self._max_handlers:
                raise HandlerRegistrationError("handler 数量超过上限")
            self._handlers.append(handler)
            self._handlers.sort(key=lambda item: (
                _ORDER_INDEX[item.layer], item.priority, item.name))

    def register_builtin(self, handler: LayerHandler) -> None:
        if not handler.builtin:
            raise HandlerRegistrationError("内置 handler 必须标记 builtin=True")
        self.register(handler)

    def has(self, name: str) -> bool:
        with self._lock:
            return any(item.name == name for item in self._handlers)

    def handlers(self, layer: Optional[CropLayer] = None) -> tuple[LayerHandler, ...]:
        with self._lock:
            items = tuple(self._handlers)
        if layer is None:
            return items
        return tuple(item for item in items if item.layer == layer)

    def run_layer(
        self,
        layer: CropLayer,
        context: PipelineContext,
        pieces: list,
        *,
        trace: Optional[list] = None,
        on_error: Optional[Callable[[str, Exception], None]] = None,
    ) -> tuple[list, dict]:
        """执行某一层的全部 handler，返回 (pieces, 被接管的覆盖层映射)。"""
        if not validate_pieces(pieces):
            raise LayerOutputError(f"进入 {layer.value} 前 pieces 非法")
        current = list(pieces)
        covered: dict[CropLayer, str] = {}
        for handler in self.handlers(layer):
            started = time.perf_counter()
            note = ""
            if handler.builtin:
                raw = handler.run(context, current)
                result_pieces, handled = _coerce_output(raw)
                if not validate_pieces(result_pieces):
                    raise LayerOutputError(f"内置 handler 输出非法：{handler.name}")
                current = result_pieces
                if trace is not None:
                    trace.append(TraceEvent(
                        layer=layer, handler=handler.name, status="ok",
                        elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
            else:
                snapshot = [dict(piece) for piece in current]
                try:
                    raw = handler.run(context, [dict(piece) for piece in current])
                    result_pieces, handled = _coerce_output(raw)
                    if not validate_pieces(result_pieces):
                        raise LayerOutputError("扩展 handler 输出不满足 pieces 契约")
                    current = result_pieces
                    if trace is not None:
                        trace.append(TraceEvent(
                            layer=layer, handler=handler.name, status="ok",
                            elapsed_ms=round((time.perf_counter() - started) * 1000, 2)))
                except Exception as exc:
                    current = snapshot
                    if trace is not None:
                        trace.append(TraceEvent(
                            layer=layer, handler=handler.name, status="rejected",
                            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                            error_type=type(exc).__name__))
                    if on_error is not None:
                        try:
                            on_error(handler.name, exc)
                        except Exception:
                            pass
                    continue
            if handled:
                for covered_layer in handler.covers:
                    covered[covered_layer] = handler.name
                if trace is not None and handler.covers:
                    trace.append(TraceEvent(
                        layer=layer, handler=handler.name, status="handled",
                        note=",".join(item.value for item in handler.covers)))
                break
        return current, covered


GLOBAL_REGISTRY = LayerRegistry()


def register_builtin_handler(handler: LayerHandler) -> None:
    GLOBAL_REGISTRY.register_builtin(handler)


def register_external_handler(
    layer: CropLayer,
    name: str,
    run,
    *,
    priority: int = 100,
    description: str = "",
    registry: Optional[LayerRegistry] = None,
) -> None:
    """受信任扩展模块入口；仅允许应用内代码调用，禁止动态加载。"""
    target = registry if registry is not None else GLOBAL_REGISTRY
    target.register(LayerHandler(
        name=name, layer=layer, run=run, priority=priority,
        description=description, builtin=False))
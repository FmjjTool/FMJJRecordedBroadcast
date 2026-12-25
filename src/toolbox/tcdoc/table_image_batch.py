"""单篇表格一次补图与存档共享的受控校验器。只缓存已解码内容的摘要和格式。"""

from __future__ import annotations

import hashlib
import threading
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from .image_probe import ImageProbeError, probe_session

_CURRENT = ContextVar("tcdoc_table_image_batch", default=None)


class _Batch:
    def __init__(self):
        self._lock = threading.Lock()
        self._stack = ExitStack()
        self._probe = None
        self._verified = {}

    def inspect(self, data, *, max_bytes, max_pixels, check):
        # 逐次检查本入口的上限。版本单图上限比下载更小，不能因命中而越过。
        if not 0 < len(data) <= max_bytes:
            raise ImageProbeError("size")
        check()
        digest = hashlib.sha256(data).hexdigest()
        key = digest, len(data), max_pixels
        with self._lock:
            check()
            if key not in self._verified:
                if self._probe is None:
                    self._probe = self._stack.enter_context(probe_session())
                try:
                    result = self._probe.probe(data, max_bytes=max_bytes,
                                               max_pixels=max_pixels, check=check)
                except BaseException:
                    # 探测失败会关闭子进程，下一张必须重新创建。回收失败继续上抛。
                    self._probe = None
                    self._stack.close()
                    raise
                check()
                self._verified[key] = result["extension"], result["mime"]
            extension, mime = self._verified[key]
            return digest, extension, mime

    def close(self):
        self._stack.close()
        self._verified.clear()


@contextmanager
def table_batch(doc_key):
    """仅在工作进程内部按文档传递，调用方和 IPC 均不能提供校验结果。"""
    current = _CURRENT.get()
    if current is not None and current[0] == doc_key:
        yield current[1]
        return
    batch = _Batch()
    token = _CURRENT.set((doc_key, batch))
    try:
        yield batch
    finally:
        _CURRENT.reset(token)
        batch.close()

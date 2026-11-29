"""网盘上传的读取进度；仅在内存汇总，不持有账户或写入传输状态。"""

from __future__ import annotations

import io
import threading
import time
from collections import deque


class TransferSpeed:
    """按近期字节增量采样，首次回调的续传偏移不计入速率。"""

    def __init__(self, clock=None, window: float = 2.0):
        self._clock = clock or time.monotonic
        self._window = window
        self._samples = deque()
        self._last = None

    def reset(self) -> None:
        self._samples.clear()
        self._last = None

    def sample(self, sent: int) -> float:
        now = self._clock()
        sent = max(0, int(sent))
        if self._last is None or sent < self._last:
            self._samples.clear()
        self._last = sent
        self._samples.append((now, sent))
        while len(self._samples) > 2 and self._samples[1][0] <= now - self._window:
            self._samples.popleft()
        start, base = self._samples[0]
        elapsed = now - start
        return max(0.0, (sent - base) / elapsed) if elapsed >= 0.1 else 0.0


class UploadProgress:
    """汇总已确认分片与正在发送的片；同片重试覆盖而非累加。"""

    def __init__(self, total: int, completed: int = 0, callback=None):
        self.total = max(0, int(total))
        self.completed = max(0, int(completed))
        self.callback = callback
        self._active = {}
        self._finished = set()
        self._lock = threading.RLock()
        self._last_emit = 0.0
        self._last_sent = None
        self._report(force=True)

    def _report(self, force=False):
        now = time.monotonic()
        sent = min(self.total, self.completed + sum(self._active.values()))
        if not force and now - self._last_emit < 0.1 and sent >= (self._last_sent or 0):
            return
        self._last_emit = now
        self._last_sent = sent
        if self.callback is not None:
            try:
                self.callback(sent, self.total)
            except Exception:  # noqa: BLE001 - 表现回调不能打断平台传输
                pass

    def update(self, part_key, sent_bytes: int) -> None:
        with self._lock:
            if part_key in self._finished:
                return
            self._active[part_key] = max(0, int(sent_bytes))
            self._report(force=sent_bytes == 0)

    def finish(self, part_key, length: int) -> None:
        with self._lock:
            if part_key in self._finished:
                return
            self._active.pop(part_key, None)
            self._finished.add(part_key)
            self.completed += max(0, int(length))
            self._report(force=True)

    def reader(self, handle_or_bytes, length: int, part_key):
        return _ProgressReader(self, handle_or_bytes, length, part_key)


class _ProgressReader:
    def __init__(self, progress, source, length, key):
        self._source = io.BytesIO(source) if isinstance(source, bytes) else source
        self._start = self._source.tell()
        self._length = max(0, int(length))
        self._position = 0
        self._progress = progress
        self._key = key
        progress.update(key, 0)

    def __len__(self):
        return self._length

    def tell(self):
        return self._position

    def seek(self, offset, whence=0):
        position = (offset if whence == 0 else self._position + offset
                    if whence == 1 else self._length + offset)
        if not 0 <= position <= self._length:
            raise ValueError("读取范围超出当前分片")
        self._source.seek(self._start + position)
        self._position = position
        self._progress.update(self._key, position)
        return position

    def read(self, size=-1):
        remaining = self._length - self._position
        if remaining <= 0:
            return b""
        data = self._source.read(min(remaining, size) if size is not None and size >= 0
                                 else remaining)
        self._position += len(data)
        self._progress.update(self._key, self._position)
        return data

"""任务页单次测试的进度与协作取消。只公开固定阶段和已处理数量。"""

from __future__ import annotations

from threading import Event
import time

from toolbox.output_privacy import final_log_text

_STAGES = frozenset((
    "读取账号列表", "已处理账号", "读取订阅列表", "已处理订阅", "已处理超话",
    "已处理达人", "已处理歌手", "读取备份设置", "扫描备份目录", "核对中 · 已处理文件",
    "校验中 · 已处理文件", "上传中 · 已处理文件", "已处理文件", "查询站点访问统计",
))


class TaskProgress:
    """每次测试独立使用。兼容账号采集和网盘已有的 Event 读取接口。"""

    def __init__(self, on_progress, is_cancelled):
        self._send = on_progress
        self._cancel = is_cancelled
        self._previous = None
        self._stopped = Event()

    def is_set(self) -> bool:
        if self._cancel is not None and not self._stopped.is_set():
            # 取消一经确认不再恢复。若已接入的取消通道失效，也不继续派发新操作。
            try:
                stop = self._cancel()
            except Exception:
                stop = True
            if stop is not False:
                self._stopped.set()
        return self._stopped.is_set()

    def wait(self, timeout: float) -> bool:
        # 网盘分片重试间隔也响应取消，不增加重试次数。
        deadline = time.monotonic() + timeout
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._stopped.wait(min(0.1, remaining))
        return True

    def report(self, stage: str, done: int = 0, total: int = 0, *,
               file_percent: int | None = None) -> None:
        if (self._send is None or type(stage) is not str or stage not in _STAGES
                or type(done) is not int or type(total) is not int
                or not 0 <= done <= total <= 2_147_483_647):
            return
        if file_percent is not None:
            if (stage != "已处理文件" or type(file_percent) is not int
                    or not 0 <= file_percent <= 100 or done >= total):
                return
            stage = f"当前文件已上传 {file_percent}% · 已处理文件"
        frame = (stage, done, total)
        if frame == self._previous or self.is_set():
            return
        try:
            # 不转发业务日志、对象名或路径。连同计数按最终显示的整行再次校验。
            text = f"{stage} {done}/{total}" if total else stage
            if final_log_text(text) == text:
                self._previous = frame
                self._send(*frame)
        except Exception:  # 展示失败不影响采集或保存，不回退到原始消息。
            return


def cancelled_result(total=0, succeeded=0, failures=(), *, failed=None) -> dict:
    """仅统计已经收尾的对象，未执行部分不算失败。"""
    if failed is None:
        failed = len(failures)
    count = f"（成功 {succeeded}/{total}，失败 {failed}）" if total else ""
    return {"status": "cancelled", "ok": False,
            "summary": f"已取消{count}，已保存的结果保留",
            "total": total, "succeeded": succeeded, "failed": failed,
            "skipped": max(0, total - succeeded - failed), "failures": list(failures)}

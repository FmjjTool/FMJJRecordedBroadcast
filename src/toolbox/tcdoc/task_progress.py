"""腾讯文档采集的阶段进度。只传固定文案和有界计数。"""

from __future__ import annotations

import re
import time

_STAGES = frozenset(("准备采集", "读取历史指标", "保存历史指标", "读取文档", "读取表格",
                     "保存表格", "导出表格", "登记表格图片", "检查本地图片", "下载缺失图片",
                     "生成采集版本", "核对版本图片", "写入版本图片", "核对近期日程",
                     "采集修订记录", "采集成员名单", "汇总结果"))
_WIRE = re.compile(r"([^|]{1,16})\|([0-9]{1,7})/([0-9]{1,7})\|([0-9]{1,7})/([0-9]{1,7})")


def decode(text):
    """工作进程和接收端共用白名单。阶段计数与整轮项目完成数各自独立。"""
    match = _WIRE.fullmatch(text) if type(text) is str else None
    if not match or match[1] not in _STAGES:
        raise ValueError("采集进度无效")
    finished, planned, done, total = map(int, match.groups()[1:])
    if not (finished <= planned <= 4_000_000 and done <= total <= 1_000_000):
        raise ValueError("采集进度无效")
    prefix = f"已处理 {finished}/{planned} 项 · " if planned else ""
    # 复用原有导出帧，已打开的旧版任务页也能识别。行数只表示数据整理进度。
    if match[1] == "导出表格" and total:
        if done == total:
            return prefix + "写入表格文件", 0, 0
        return prefix + "整理表格行", done, total
    return prefix + match[1], done, total


def receiver(on_progress):
    if on_progress is None:
        return None

    def receive(text):
        on_progress(*decode(text))
    return receive


class Reporter:
    """仅在任务工作进程内使用。进度不传文档名、请求、文件名或异常原文。"""

    def __init__(self, send, cancel, planned):
        self.send = send
        self.cancel = cancel
        self.planned = planned
        self.finished = 0
        # 允许短暂连发。按每秒两条补充，整轮 900 秒仍在 IPC 帧数限制内。
        self._tokens = 32.0
        self._last = time.monotonic()
        self._previous = ""

    def check(self):
        if self.cancel and self.cancel():
            from .job_runtime import JobCancelled
            raise JobCancelled()

    def stage(self, label, done=0, total=0):
        self.check()
        if not self.send:
            return
        text = f"{label}|{self.finished}/{self.planned}|{done}/{total}"
        decode(text)
        now = time.monotonic()
        self._tokens = min(32.0, self._tokens + (now - self._last) * 2)
        self._last = now
        if text == self._previous or (self._tokens < 1 and label != "汇总结果"):
            return
        self._tokens -= 1
        self._previous = text
        self.send(text)

    def __call__(self, text):
        # 既有导出、补图和版本接口仍可给其他调用方发送中文状态。只接收固定阶段进度。
        self.check()
        match = re.fullmatch(r"(导出表格|检查本地图片|下载缺失图片|核对版本图片|写入版本图片) ([0-9]{1,7})/([0-9]{1,7})", text)
        if match:
            self.stage(match[1], int(match[2]), int(match[3]))


class Steps:
    """大批量操作只在首尾或间隔达到一秒后发进度，避免阻塞采集。"""

    def __init__(self, send, label, total):
        self.send = send
        self.label = label
        self.total = total
        self.done = 0
        self.last = time.monotonic()
        if send and total:
            send(f"{label} 0/{total}")

    def advance(self):
        self.done += 1
        if not self.send or not self.total:
            return
        now = time.monotonic()
        if self.done == self.total or now - self.last >= 1:
            self.last = now
            self.send(f"{self.label} {self.done}/{self.total}")

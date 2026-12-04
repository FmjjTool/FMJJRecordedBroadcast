"""文件时间规则（Qt-free）：解析时间文本、按文件名提取时间、写入文件时间。

桌面「批量改名 → 时间修改」页与 WebUI 共用这一份实现：只改文件的修改 /
创建 / 访问时间，不改文件名与内容。写入仅支持本地 NTFS，
通过原生无链接句柄一次设置并读回核查，不安全时拒绝。
"""

from __future__ import annotations

import os
import math
import re
from datetime import datetime

_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d",
    "%Y%m%d%H%M%S", "%Y%m%d",
)
_OFFSET_RE = re.compile(r"([+-])(\d+(?:\.\d+)?)([smhd])")
_OFFSET_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_NAME_RE = re.compile(
    r"(20\d{2})[-_.年/](\d{1,2})[-_.月/](\d{1,2})日?"
    r"(?:[-_ T](\d{1,2})[-_:T时](\d{1,2})(?:[-_:分](\d{1,2}))?)?")
_NAME_COMPACT_RE = re.compile(
    r"(20\d{2})(\d{2})(\d{2})[-_ ]?(\d{2})?(\d{2})?(\d{2})?")


def parse_time_text(text: str) -> float | None:
    """解析常见时间文本，返回时间戳；无法解析返回 None。"""
    text = str(text or "").strip()
    if not text:
        return None
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return None


def parse_offset(text: str) -> float | str:
    """解析偏移量（+2h / -210m / -30s / +1d），返回秒数或错误文本。"""
    match = _OFFSET_RE.fullmatch(str(text or "").strip().lower())
    if not match:
        return "偏移格式错误（示例：-210m、+2h、-30s、+1d）"
    sign = 1 if match.group(1) == "+" else -1
    value = sign * float(match.group(2)) * _OFFSET_UNITS[match.group(3)]
    if not math.isfinite(value) or abs(value) > 253402300799:
        return "偏移量超出有效范围"
    return value


def parse_time_from_name(name: str) -> tuple[float, float, float] | None:
    """从文件名提取时间（2024-01-02、20240102、2024-01-02 15-04-05 等）。"""
    match = _NAME_RE.search(name)
    if match:
        year, month, day = (int(match.group(1)), int(match.group(2)),
                            int(match.group(3)))
        hour = int(match.group(4) or 12)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
    else:
        match = _NAME_COMPACT_RE.search(name)
        if not match:
            return None
        year, month, day = (int(match.group(1)), int(match.group(2)),
                            int(match.group(3)))
        hour = int(match.group(4) or 12)
        minute = int(match.group(5) or 0)
        second = int(match.group(6) or 0)
    try:
        ts = datetime(year, month, day, hour, minute, second).timestamp()
    except ValueError:
        return None
    return (ts, ts, ts)


def compute_times(path: str, mode: str, value: str = "",
                  offset: str = "") -> tuple[float, float, float | None] | str:
    """按方式计算目标 (atime, mtime, ctime)；无法计算时返回错误文本。"""
    try:
        stat = os.stat(path)
    except OSError:
        return "文件不可访问"
    if mode == "set":
        ts = parse_time_text(value)
        if ts is None:
            return "时间格式错误（示例：2026-08-21 20:30:00）"
        return (ts, ts, ts)
    if mode == "offset":
        delta = parse_offset(offset)
        if isinstance(delta, str):
            return delta
        return (stat.st_atime + delta, stat.st_mtime + delta,
                (stat.st_ctime + delta) if os.name == "nt" else None)
    if mode == "name":
        got = parse_time_from_name(os.path.basename(path))
        if not got:
            return "文件名无时间"
        return got
    return "未知的时间修改方式"


def set_file_times(path: str, atime: float, mtime: float,
                   ctime: float | None) -> None:
    """通过持有的无链接 NTFS 句柄一次写入并核查三个时间。"""
    from toolbox.file_time_store import timestamp_target

    with timestamp_target(path) as target:
        target.set(atime, mtime, ctime)


def apply_time_rule(path: str, mode: str, value: str = "", offset: str = "",
                    *, expected=None, expected_parent=None) -> str | None:
    """执行时从同一文件句柄计算偏移，避免路径重开或混用快照。"""
    from toolbox.file_time_store import timestamp_target

    with timestamp_target(path, expected=expected, expected_parent=expected_parent) as target:
        times = compute_pinned_times(path, target.times, mode, value, offset)
        if isinstance(times, str):
            return times
        target.set(*times)
    return None


def compute_pinned_times(path, current, mode, value="", offset=""):
    """Apply the shared rule to timestamps read through the pinned owner."""
    if mode == "set":
        stamp = parse_time_text(value)
        if stamp is None:
            return "时间格式错误"
        return (stamp, stamp, stamp)
    if mode == "offset":
        delta = parse_offset(offset)
        return delta if isinstance(delta, str) else tuple(item + delta for item in current)
    if mode == "name":
        return parse_time_from_name(os.path.basename(path)) or "文件名无时间"
    return "未知的时间修改方式"

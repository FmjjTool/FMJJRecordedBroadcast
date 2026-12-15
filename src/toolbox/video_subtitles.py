"""视频操作的字幕选段用例。仅读取本地字幕，时间统一为整数毫秒。"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .edit_engine import MAX_SUBTITLE_CLIPS, cut_subtitle_clips
from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .tcdoc.proofreading.reader_documents import DocumentError, decode_text, read_document
from .utils import is_video_file


SUBTITLE_SUFFIXES = (".srt", ".vtt", ".ass", ".ssa")
_MAX_BYTES = 8 * 1024 * 1024
_MAX_CUES = 50_000


@dataclass(frozen=True)
class Cue:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class SubtitleTrack:
    video: Path
    name: str
    cues: tuple[Cue, ...]
    skipped: int
    clipped: int

    def intervals(self, rows, *, separate=False):
        """按原始行号分组，保留连续台词之间的停顿和重叠台词的最晚终点。"""
        if (not isinstance(rows, (list, tuple)) or len(rows) > _MAX_CUES
                or any(type(i) is not int or not 0 <= i < len(self.cues) for i in rows)):
            raise ValueError("字幕选择无效，请重新选择")
        parts = []
        previous = -2
        for i in sorted(set(rows)):
            cue = self.cues[i]
            if not separate and i == previous + 1:
                start, end = parts[-1]
                parts[-1] = (start, max(end, cue.end))
            else:
                parts.append((cue.start, cue.end))
            previous = i
        parts = list(dict.fromkeys(parts))
        if len(parts) > MAX_SUBTITLE_CLIPS:
            raise ValueError(f"一次最多选择 {MAX_SUBTITLE_CLIPS} 段，请分批操作")
        return parts

    def export(self, rows, out_dir, *, separate=False, progress=None, cancel=None):
        parts = self.intervals(rows, separate=separate)
        return cut_subtitle_clips(self.video, parts, out_dir, progress, cancel)


def append_subtitle_parts(existing, parts):
    """不改变已有手工标记或其重复次数，只追加时间不同的选区。"""
    known = set(existing)
    added = [part for part in dict.fromkeys(parts) if part not in known]
    return sorted([*existing, *added]) if added else existing, added


def _read_source(video, subtitle):
    if subtitle is None:
        directory = video.parent
        names = [video.stem + suffix for suffix in SUBTITLE_SUFFIXES]
        names.insert(1, video.stem + "_音轨1.srt")
    else:
        path = Path(subtitle)
        if path.suffix.lower() not in SUBTITLE_SUFFIXES or not valid_name(path.name):
            raise ValueError("请选择 SRT、VTT、ASS 或 SSA 字幕文件")
        directory, names = path.parent, [path.name]
    with locked_directory(directory) as folder:
        for name in names:
            if not valid_name(name):
                continue
            try:
                with folder.file(name) as stream:
                    if os.fstat(stream.fileno()).st_size > _MAX_BYTES:
                        raise ValueError("字幕超过 8 MiB，请拆分后重试")
                    data = stream.read(_MAX_BYTES + 1)
                    if not data or len(data) > _MAX_BYTES:
                        raise ValueError("字幕为空或超过 8 MiB，请重新选择")
                    return name, data
            except FileNotFoundError:
                continue
    if subtitle is not None:
        raise ValueError("找不到字幕文件，请重新选择")
    return None


def load_video_subtitles(video, duration_ms, subtitle=None, *, cancel=None):
    """只匹配当前视频的同目录文件，用户也可显式选择另一份带时间码的字幕。"""
    video = Path(video)
    if not video.is_absolute() or not valid_name(video.name) or not is_video_file(str(video)):
        raise ValueError("请先选择本地视频")
    if type(duration_ms) is not int or duration_ms <= 0:
        raise ValueError("未能读取视频时长，请重新选择视频")
    deadline = time.monotonic() + 15

    def check():
        if cancel and cancel():
            raise InterruptedError("已取消字幕读取")
        if time.monotonic() > deadline:
            raise TimeoutError("读取字幕超时，请拆分后重试")

    check()
    try:
        source = _read_source(video, subtitle)
    except OSError:
        raise ValueError("无法读取字幕，请检查本地目录和文件权限后重试") from None
    if source is None:
        return None
    name, data = source
    check()
    # 复用离线时间轴解析器，不调用文档服务，不渲染字幕中的标记。
    try:
        suffix = Path(name).suffix.lower()
        if suffix in (".ass", ".ssa"):
            # 在解析样式标签前限制单行复杂度，避免损坏的标签拖慢整个界面。
            for line in decode_text(data).splitlines():
                check()
                if len(line) > 16384 or line.count("{") > 512:
                    raise DocumentError("ASS/SSA 单行过长或样式标签过多")
        rows = read_document(data, suffix, check=check,
                             max_rows=_MAX_CUES, max_bytes=_MAX_BYTES)[0]["rows"]
    except DocumentError as exc:
        raise ValueError(f"读取字幕失败，{exc}，请检查文件后重试") from None
    except (ValueError, OverflowError):
        raise ValueError("字幕时间码无效，请检查文件后重试") from None
    cues = []
    clipped = 0
    for row in rows:
        check()
        if len(row["text"]) > 4096:
            raise ValueError("单句字幕超过 4096 字符，请拆分后重试")
        if row["start"] >= duration_ms / 1000:
            continue
        start = round(row["start"] * 1000)
        end = duration_ms if row["end"] >= duration_ms / 1000 else round(row["end"] * 1000)
        text = " ".join(row["text"].split())
        if end <= start or re.search(r"(?m)^\s*\d[\d:.,]*\s*-->", row["text"]):
            raise ValueError("字幕时间码或分段无效，请检查文件后重试")
        if not text:
            continue
        clipped += row["end"] > duration_ms / 1000
        cues.append(Cue(start, end, text))
    if not cues:
        raise ValueError("视频时长内没有可用的字幕，请选择对应的字幕文件")
    cues.sort(key=lambda cue: cue.start)
    return SubtitleTrack(video, name, tuple(cues), len(rows) - len(cues), clipped)

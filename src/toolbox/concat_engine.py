"""视频合并引擎。

参考 LosslessCut 的合并实现（src/main/ffmpeg.ts runFfmpegConcat / ConcatDialog.tsx）：
- 用 concat demuxer 从 stdin 读文件列表（`-f concat -safe 0 -protocol_whitelist file,pipe,fd -i -`）
- 列表项写成 `file 'file:<绝对路径>'`，单引号按 `'\''` 转义
- 无损拼接前按轨道逐项比对编码参数（codec/分辨率/像素格式/帧率/time_base 等），不一致给出提示
- 不检查 avg_frame_rate（同参数文件之间常有微小差异，参考 LosslessCut issue #2759）

与 LosslessCut 的差异：参数不一致时提供「兼容转码」模式，先把每个文件归一化到
第一文件的画面参数，再用 concat demuxer 无损拼接，保证产物可播放。
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
from .media_process import run_media
from .subprocess_guard import ProcessError
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .utils import find_ffmpeg_exe, find_ffprobe_exe

MODE_COPY = "copy"          # 无损拼接（仅重新封装，不转码）
MODE_ENCODE = "encode"      # 兼容转码（参数不一致时使用）

# Desktop-selection use case only; legacy cut/Web contracts are unchanged.
MAX_MERGE_FILES = 200
_MERGE_FILE_BYTES = 64 * 1024**3
_MERGE_TOTAL_BYTES = 128 * 1024**3
_MERGE_SECONDS = 86400

ProgressCb = Optional[Callable[[int, str], None]]
CancelCb = Optional[Callable[[], bool]]

# 与 LosslessCut 一致的轨道参数比对项
_COMPARE_KEYS = (
    "codec_name", "width", "height", "pix_fmt", "level", "profile",
    "sample_fmt", "r_frame_rate", "time_base",
)


class ConcatError(RuntimeError):
    """合并失败。"""


class ConcatCancelled(RuntimeError):
    """用户中止。"""


class ConcatPartialError(ConcatError):
    """An output was published, but the operation did not finish cleanly."""

    def __init__(self, output):
        self.output = Path(output)
        self.published = True
        super().__init__("合并输出已发布，但收尾未确认；请刷新核对输出和临时文件，不要直接重试")


@dataclass
class MediaInfo:
    path: Path
    duration: float = 0.0
    streams: List[dict] = field(default_factory=list)

    @property
    def has_video(self) -> bool:
        return any(s.get("codec_type") == "video" for s in self.streams)

    @property
    def has_audio(self) -> bool:
        return any(s.get("codec_type") == "audio" for s in self.streams)

    @property
    def video_stream(self) -> Optional[dict]:
        return next((s for s in self.streams if s.get("codec_type") == "video"), None)


def _no_window() -> int:
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _run_probe(path: Path) -> dict:
    cmd = [
        find_ffprobe_exe(), "-v", "error",
        "-print_format", "json", "-show_format", "-show_streams", str(path),
    ]
    try:
        proc = run_media(cmd, probe=True, capture_output=True, timeout=120,
                              creationflags=_no_window())
    except FileNotFoundError as exc:
        raise ConcatError("ffprobe 未找到，请先在全局设置指定 FFmpeg 位置") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-200:]
        raise ConcatError(f"读取媒体信息失败: {detail.strip() or path.name}")
    try:
        return json.loads((proc.stdout or b"").decode("utf-8", errors="ignore"))
    except Exception as exc:
        raise ConcatError(f"解析媒体信息失败: {path.name}") from exc


def probe_json(path: Path) -> dict:
    """ffprobe 原始 JSON（含 tags / side_data，供元数据与旋转读取）。"""
    return _run_probe(Path(path))


def probe_media(path: Path) -> MediaInfo:
    path = Path(path)
    if not path.exists():
        raise ConcatError(f"文件不存在: {path}")
    data = probe_json(path)
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    streams = [s for s in (data.get("streams") or [])
               if s.get("codec_type") in ("video", "audio", "subtitle")]
    return MediaInfo(path=path, duration=duration, streams=streams)


def check_compatibility(infos: List[MediaInfo]) -> List[str]:
    """按 LosslessCut 的规则逐轨比对，返回可读的问题列表（空 = 参数一致）。"""
    if len(infos) < 2:
        return []
    problems: List[str] = []
    first = infos[0]
    for info in infos[1:]:
        if len(info.streams) != len(first.streams):
            problems.append(
                f"{info.path.name}: 轨道数 {len(info.streams)} ≠ {first.path.name} 的 {len(first.streams)}")
        for idx, stream in enumerate(info.streams):
            if idx >= len(first.streams):
                break
            ref = first.streams[idx]
            if ref.get("codec_type") != stream.get("codec_type"):
                problems.append(
                    f"{info.path.name}: 第{idx + 1}轨类型 {stream.get('codec_type')} ≠ {ref.get('codec_type')}")
                continue
            for key in _COMPARE_KEYS:
                a, b = stream.get(key), ref.get(key)
                if a != b:
                    problems.append(
                        f"{info.path.name}: 第{idx + 1}轨 {key} {a} ≠ {b}")
    return problems


def _escape_concat_path(path: Path) -> str:
    """concat 列表转义：单引号写成 '\\''，并加 file: 前缀避免协议解析问题。"""
    resolved = str(Path(path).resolve())
    if any(ord(char) < 32 for char in resolved):
        raise ConcatError("媒体路径含有不支持的控制字符")
    escaped = resolved.replace("'", "'\\''")
    return f"file 'file:{escaped}'"


def _parse_fps(value: str) -> Optional[float]:
    if not value:
        return None
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else None
        return float(value)
    except (TypeError, ValueError):
        return None


def _ffmpeg_progress_stream(cmd: List[str], total_sec: float,
                            progress: ProgressCb, cancel: CancelCb,
                            label: str = "", base: int = 0, span: int = 100,
                            stdin_text: Optional[str] = None) -> None:
    """Bounded progress parsing; cancellation also works without child output."""
    progress = progress or (lambda _p, _m: None)
    total_us = max(1.0, total_sec * 1_000_000)
    last_percent = base

    def on_line(line):
        nonlocal last_percent
        key, _, value = line.strip().partition("=")
        if key not in ("out_time_us", "out_time_ms") or not value.isdigit():
            return
        ratio = min(1.0, int(value) / total_us)
        percent = base + int(span * ratio)
        if percent > last_percent:
            last_percent = percent
            progress(min(99, percent), f"{label} {percent}%" if label else f"{percent}%")
    try:
        result = run_media(cmd, input=stdin_text, text=True,
                           timeout=min(86400, max(3600, total_sec * 4 + 300)),
                           cancel=cancel, on_stdout=on_line,
                           max_output_bytes=32 * 1024 * 1024)
    except ProcessError as exc:
        if exc.reason == "cancelled":
            raise ConcatCancelled("已停止合并") from None
        raise ConcatError(str(exc)) from None
    if result.returncode:
        raise ConcatError(f"媒体程序执行失败（退出码 {result.returncode}）")


def _concat_copy(paths: List[Path], out_path: Path, total_sec: float,
                 progress: ProgressCb, cancel: CancelCb,
                 base: int = 0, span: int = 100) -> None:
    concat_txt = "\n".join(_escape_concat_path(p) for p in paths) + "\n"
    cmd = [
        find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-progress", "pipe:1", "-nostats",
        # 与 LosslessCut 相同：列表从 stdin 读，避免 concat 协议白名单报错
        "-f", "concat", "-safe", "0",
        "-protocol_whitelist", "file,pipe,fd", "-i", "-",
        "-map", "0", "-ignore_unknown",
        "-map_metadata", "0", "-map_chapters", "0",
        "-c", "copy",
    ]
    if out_path.suffix.lower() in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd += ["-y", str(out_path)]
    _ffmpeg_progress_stream(cmd, total_sec, progress, cancel,
                            label="合并", base=base, span=span,
                            stdin_text=concat_txt)


def _normalize_one(src: Path, dst: Path, target_w: int, target_h: int,
                   fps: str, progress: ProgressCb, cancel: CancelCb,
                   info: MediaInfo, base: int, span: int) -> None:
    """把单个文件归一化到目标画面参数（无音轨补静音），供转码模式拼接。"""
    vf = (f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
          f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
    if fps:
        vf += f",fps={fps}"
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats", "-i", str(src)]
    if info.has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
        audio_args = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
        audio_args = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    cmd += ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", *audio_args,
            "-movflags", "+faststart", "-y", str(dst)]
    _ffmpeg_progress_stream(cmd, info.duration, progress, cancel,
                            label=f"转码 {src.name}", base=base, span=span)


def concat_media(paths: List[Path], out_path: Path, mode: str = MODE_COPY,
                 progress: ProgressCb = None, cancel: CancelCb = None) -> Path:
    """按顺序拼接多个媒体文件，返回输出路径。

    mode=copy：无损拼接（要求编码参数一致，否则可能失败/花屏）
    mode=encode：先统一转码到第一文件的画面参数，再无损拼接
    """
    progress = progress or (lambda _p, _m: None)
    paths = [Path(p) for p in paths]
    if len(paths) < 2:
        raise ConcatError("至少需要 2 个文件才能合并")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    progress(1, "读取文件信息")
    infos = [probe_media(p) for p in paths]
    total_sec = sum(i.duration for i in infos)
    if total_sec <= 0:
        raise ConcatError("无法读取视频时长，文件可能损坏")

    existed_before = out_path.exists()
    try:
        if mode == MODE_ENCODE:
            ref = infos[0]
            vstream = ref.video_stream
            if vstream is None:
                raise ConcatError("第一个文件没有视频轨，无法作为转码基准")
            target_w = int(vstream.get("width") or 1920)
            target_h = int(vstream.get("height") or 1080)
            fps = vstream.get("r_frame_rate") or ""
            workdir = Path(tempfile.mkdtemp(prefix="fmjj_concat_"))
            parts: List[Path] = []
            try:
                for idx, info in enumerate(infos):
                    if cancel and cancel():
                        raise ConcatCancelled("已停止合并")
                    base = 2 + int(82 * idx / len(infos))
                    span = max(1, int(82 / len(infos)))
                    part = workdir / f"part_{idx:03d}.mp4"
                    _normalize_one(info.path, part, target_w, target_h, fps,
                                   progress, cancel, info, base, span)
                    parts.append(part)
                concat_sec = sum(media_duration(p) for p in parts)
                _concat_copy(parts, out_path, concat_sec, progress, cancel,
                             base=85, span=14)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
        else:
            _concat_copy(paths, out_path, total_sec, progress, cancel,
                         base=2, span=97)
    except Exception:
        # 中途失败/取消：删掉半截产物（只删本次新建的文件）
        if not existed_before:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    if not out_path.exists() or out_path.stat().st_size == 0:
        raise ConcatError("输出文件为空，合并失败")
    progress(100, f"合并完成：{out_path.name}")
    return out_path


def concat_selected_media(paths: List[Path], out_path: Path, mode: str = MODE_COPY,
                          progress: ProgressCb = None, cancel: CancelCb = None) -> Path:
    """Desktop selection entry: pin inputs, stage output, publish without replacement.

    Explicitly selected local input parents are the read roots; the chosen output
    parent is the only write root. The legacy concat_media API (also used by cut
    and Web use cases) keeps its existing contract. No configuration is accessed.
    """
    from contextlib import ExitStack
    from .media_file_guard import valid_name
    from .native_media_directory import locked_directory
    from .recording_file_store import recording_directory
    from .recording_stream_output import ensure_recording_directory

    if type(paths) not in (list, tuple) or not 2 <= len(paths) <= MAX_MERGE_FILES:
        raise ConcatError(f"请选择 2–{MAX_MERGE_FILES} 个视频")
    if mode not in (MODE_COPY, MODE_ENCODE):
        raise ConcatError("合并方式无效")
    paths = [Path(p).absolute() for p in paths]
    if len({os.path.normcase(str(p)) for p in paths}) != len(paths):
        raise ConcatError("合并列表包含重复文件")
    out_path = Path(out_path).absolute()
    if not valid_name(out_path.name) or out_path.suffix.lower() not in {".mp4", ".mkv", ".mov"}:
        raise ConcatError("合并输出文件名或格式无效")
    if os.path.normcase(str(out_path)) in {os.path.normcase(str(p)) for p in paths}:
        raise ConcatError("合并输出不能覆盖输入视频")

    deadline = time.monotonic() + _MERGE_SECONDS
    stages, temporary = [], None

    def check():
        if cancel and cancel():
            raise ConcatCancelled("已停止合并")
        if time.monotonic() >= deadline:
            raise ConcatError("合并超过 24 小时执行预算，未发布输出")
        return False

    def poll():
        # Called by the process guard even when FFmpeg emits no progress lines.
        # This is cooperative monitoring, not a hard filesystem allocation quota.
        check()
        total = 0
        for stage in stages:
            info, _ = stage.guard.native.info(stage.handle)
            identity = (info.volume, info.index_high, info.index_low)
            size = (int(info.size_high) << 32) | int(info.size_low)
            if identity != stage.identity or size > _MERGE_FILE_BYTES:
                raise ConcatError("合并临时文件身份变化或超过单文件 64 GiB 预算，未发布输出")
            total += size
        if total > _MERGE_TOTAL_BYTES:
            raise ConcatError("合并临时输出合计超过 128 GiB 预算，未发布输出")
        return False

    def report(percent, message):
        check()
        if progress and percent < 100:
            progress(percent, message)

    check()
    try:
        with ExitStack() as stack:
            parents, input_bytes = {}, 0
            for path in paths:
                check()
                key = os.path.normcase(str(path.parent))
                if key not in parents:
                    parents[key] = stack.enter_context(locked_directory(path.parent))
                reader = stack.enter_context(parents[key].file(path.name))
                size = os.fstat(reader.fileno()).st_size
                input_bytes += size
                if not 0 < size <= _MERGE_FILE_BYTES or input_bytes > _MERGE_TOTAL_BYTES:
                    raise ConcatError("输入视频为空或超过大小预算（单文件 64 GiB，合计 128 GiB）")
            ensure_recording_directory(out_path.parent)
            stack.enter_context(locked_directory(out_path.parent))
            output = stack.enter_context(recording_directory(out_path.parent, write=True))
            if output.snapshot(out_path.name, missing_ok=True) is not None:
                raise ConcatError("输出文件已存在，请更换名称后重试")
            infos = []
            report(1, "读取文件信息")
            for path in paths:
                check()
                info = probe_media(path)
                if (not math.isfinite(info.duration) or not 0 < info.duration <= _MERGE_SECONDS
                        or not info.has_video):
                    raise ConcatError("输入视频缺少有效视频轨或时长，未开始合并")
                infos.append(info)
            total_sec = sum(info.duration for info in infos)
            if not 0 < total_sec <= _MERGE_SECONDS:
                raise ConcatError("视频总时长超过 24 小时处理预算")
            problems = check_compatibility(infos)
            for problem in problems[:10]:
                report(1, problem)
            if problems and mode == MODE_COPY:
                report(1, "参数不一致，无损拼接可能失败或花屏，可改用兼容转码")
            if mode == MODE_ENCODE:
                reference = infos[0].video_stream
                try:
                    target_w = int(reference.get("width") or 0)
                    target_h = int(reference.get("height") or 0)
                    fps = str(reference.get("r_frame_rate") or "")
                    fps_value = _parse_fps(fps)
                except (TypeError, ValueError, OverflowError):
                    raise ConcatError("转码基准的画面参数无效") from None
                if (not 0 < target_w <= 8192 or not 0 < target_h <= 8192
                        or target_w * target_h > 40000000
                        or len(fps) > 32 or not re.fullmatch(r"[0-9]+(?:/[0-9]+)?", fps)
                        or fps_value is None or not math.isfinite(fps_value)
                        or not 0 < fps_value <= 240):
                    raise ConcatError("转码基准超过画面预算（边长 8192、4000 万像素、240 帧/秒）")
            with output.external_output(out_path.suffix.lower()) as temporary:
                stages.append(temporary)
                if mode == MODE_ENCODE:
                    with ExitStack() as parts_stack:
                        parts = []
                        for index, info in enumerate(infos):
                            poll()
                            part = parts_stack.enter_context(output.external_output(".mp4"))
                            stages.append(part)
                            base = 2 + int(82 * index / len(infos))
                            span = max(1, int(82 / len(infos)))
                            _normalize_one(info.path, part.path, target_w, target_h, fps,
                                           report, poll, info, base, span)
                            poll()
                            parts_stack.enter_context(output.seal_external(part, _MERGE_FILE_BYTES))
                            parts.append(part.path)
                        _concat_copy(parts, temporary.path, total_sec, report, poll,
                                     base=85, span=14)
                        poll()
                    # Parts are removed before final publication, by their own
                    # verified identities; unknown files are never walked/deleted.
                    stages[:] = [temporary]
                else:
                    _concat_copy(paths, temporary.path, total_sec, report, poll,
                                 base=2, span=97)
                poll()
                with output.seal_external(temporary, _MERGE_FILE_BYTES):
                    check()
                    output.publish_external(temporary, out_path.name, expected=None)
        if progress:
            progress(100, f"合并完成：{out_path.name}")
        return out_path
    except Exception as error:
        if temporary is not None and temporary.published:
            raise ConcatPartialError(out_path) from error
        raise


def media_duration(path: Path) -> float:
    try:
        return probe_media(path).duration
    except ConcatError:
        return 0.0


def unique_output_path(path: Path) -> Path:
    """输出文件重名时追加 _2、_3 …"""
    path = Path(path)
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    idx = 2
    while True:
        candidate = path.with_name(f"{stem}_{idx}{suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def find_videos_in(folder: str) -> List[Path]:
    """递归收集文件夹内的视频文件（按文件名排序）。"""
    from .utils import is_video_file
    found: List[Path] = []
    for root, _dirs, names in os.walk(folder):
        for name in names:
            fp = os.path.join(root, name)
            if is_video_file(fp):
                found.append(Path(fp))
    return sorted(found, key=lambda p: str(p).lower())

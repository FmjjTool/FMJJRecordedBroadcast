"""视频剪辑引擎：无损切割、片段导出、轨道提取、帧截图。

切割策略参考 LosslessCut：
- 无损切割：`-ss` 放在输入前（关键帧定位）+ `-c copy`，速度快、不损画质，
  代价是起点会对齐到前一个关键帧；
- 精确切割：重新编码视频轨（音频同样转码），起点准确但慢；
- 片段拼接复用 concat_engine 的 concat demuxer 实现。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from .media_process import run_media
from .subprocess_guard import ProcessError
import tempfile
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .concat_engine import (
    ConcatCancelled, ConcatError, _ffmpeg_progress_stream, _no_window,
    concat_media, media_duration, probe_media, unique_output_path,
)
from .utils import find_ffmpeg_exe, find_ffprobe_exe
from .image_safety import ImageSafetyError, image_metadata

ProgressCb = Optional[Callable[[int, str], None]]
CancelCb = Optional[Callable[[], bool]]

_AUDIO_EXT = {
    "aac": ".m4a",
    "alac": ".m4a",
    "mp3": ".mp3",
    "opus": ".opus",
    "vorbis": ".ogg",
    "flac": ".flac",
    "ac3": ".ac3",
    "eac3": ".eac3",
    "dts": ".dts",
    "truehd": ".thd",
    "pcm_s16le": ".wav",
    "pcm_s24le": ".wav",
    "pcm_s32le": ".wav",
    "pcm_f32le": ".wav",
}
_BITMAP_SUB = {"hdmv_pgs_subtitle": ".sup", "dvd_subtitle": ".sub", "dvb_subtitle": ".sub"}


class EditError(RuntimeError):
    """剪辑操作失败。"""


class EditCancelled(RuntimeError):
    """用户中止。"""


# ==================== 轨道 ====================

def probe_tracks(path: Path) -> List[dict]:
    """返回音频/字幕轨列表（含 ffprobe 原始字段）。"""
    info = probe_media(Path(path))
    return [s for s in info.streams if s.get("codec_type") in ("audio", "subtitle")]


def track_extension(stream: dict) -> str:
    """轨道对应的输出扩展名（音轨按编码，字幕按文字/位图）。"""
    codec = str(stream.get("codec_name") or "").lower()
    if stream.get("codec_type") == "audio":
        return _AUDIO_EXT.get(codec, ".mka")
    if codec in _BITMAP_SUB:
        return _BITMAP_SUB[codec]
    return ".srt"


def extract_track(src: Path, stream: dict, out_dir: Path = None) -> Path:
    """提取单条音轨/字幕轨到源文件同目录（不重新编码）。"""
    src = Path(src)
    if not src.exists():
        raise EditError(f"文件不存在: {src.name}")
    stream_index = int(stream.get("index", -1))
    if stream_index < 0:
        raise EditError("无效的轨道编号")
    out_dir = Path(out_dir) if out_dir else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    kind = "音轨" if stream.get("codec_type") == "audio" else "字幕"
    ext = track_extension(stream)
    base = out_dir / f"{src.stem}_{kind}{stream_index}{ext}"
    out = base
    idx = 2
    while out.exists():
        out = base.with_name(f"{base.stem}_{idx}{base.suffix}")
        idx += 1

    codec = str(stream.get("codec_name") or "").lower()
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(src), "-map", f"0:{stream_index}"]
    if stream.get("codec_type") == "subtitle" and codec not in _BITMAP_SUB:
        cmd += ["-c:s", "srt"]
    else:
        cmd += ["-c", "copy"]
    cmd += [str(out)]
    try:
        proc = run_media(cmd, capture_output=True, timeout=3600,
                              creationflags=_no_window())
    except FileNotFoundError as exc:
        raise EditError("ffmpeg 未找到，请先在全局设置指定 FFmpeg 位置") from exc
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise EditError(f"提取失败: {detail.strip() or out.name}")
    return out


def extract_all_tracks(src: Path, out_dir: Path = None,
                       progress: ProgressCb = None) -> List[Path]:
    """提取文件内全部音轨与字幕轨。"""
    progress = progress or (lambda _p, _m: None)
    tracks = probe_tracks(src)
    if not tracks:
        raise EditError("该文件没有音轨或字幕轨")
    outputs: List[Path] = []
    for idx, stream in enumerate(tracks):
        progress(int(5 + 90 * idx / len(tracks)),
                 f"提取轨道 {idx + 1}/{len(tracks)}")
        outputs.append(extract_track(src, stream, out_dir))
    progress(100, f"已提取 {len(outputs)} 条轨道")
    return outputs


# ==================== 切割 ====================

_COPY_CONTAINERS = {".mp4", ".mkv", ".mov", ".ts", ".flv", ".webm", ".avi", ".wmv"}


def _cut_ext(src: Path) -> str:
    """切割输出容器：尽量沿用源容器，避免字幕等轨道在 mp4 里不兼容。"""
    suffix = src.suffix.lower()
    return suffix if suffix in _COPY_CONTAINERS else ".mp4"


def _check_cut_output(src: Path, out: Path) -> None:
    if src.resolve() == out.resolve() or (out.exists() and src.samefile(out)):
        raise EditError("输出文件不能覆盖源视频，请修改文件名或输出目录")


def cut_one(src: Path, out: Path, start_ms: int, end_ms: int,
            mode: str = "copy", progress: ProgressCb = None,
            cancel: CancelCb = None, base: int = 0, span: int = 100) -> Path:
    """切割单个片段。mode=copy 无损（关键帧对齐）/ precise 精确重编码。"""
    src, out = Path(src), Path(out)
    _check_cut_output(src, out)
    if out.exists():
        raise EditError(f"输出文件已存在: {out.name}")
    start_ms = max(0, int(start_ms))
    duration_sec = max(0.05, (int(end_ms) - start_ms) / 1000)
    out.parent.mkdir(parents=True, exist_ok=True)
    _render_cut(src, out, start_ms, duration_sec, mode, progress, cancel, base, span)
    if not out.exists() or out.stat().st_size == 0:
        raise EditError(f"切割输出为空: {out.name}")
    return out


def _render_cut(src, out, start_ms, duration_sec, mode, progress, cancel, base, span,
                *, limit_formats=False):
    """调用已有切割编码器，目标由调用方创建或校验。"""
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats"]
    if limit_formats:
        cmd += ["-format_whitelist", _CLIP_FORMATS]
    cmd += ["-ss", f"{start_ms / 1000:.3f}", "-i", str(src), "-t", f"{duration_sec:.3f}"]
    if mode == "precise":
        cmd += ["-map", "0:v:0", "-map", "0:a:0?",
                "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
                "-c:a", "aac", "-b:a", "192k"]
    else:
        # 无损模式：视频/音频直接复制；mp4 容器不支持 subrip/ass，
        # 文字字幕转 mov_text，位图字幕（pgs/dvd）直接丢弃避免封装失败
        subs = [s for s in probe_media(src).streams
                if s.get("codec_type") == "subtitle"]
        mp4_out = out.suffix.lower() in (".mp4", ".mov", ".m4v")
        if mp4_out and subs:
            text_subs = all(
                str(s.get("codec_name") or "").lower()
                in ("subrip", "ass", "ssa", "mov_text", "webvtt")
                for s in subs)
            if text_subs:
                cmd += ["-map", "0", "-ignore_unknown",
                        "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text"]
            else:
                cmd += ["-map", "0:v?", "-map", "0:a?", "-ignore_unknown", "-c", "copy"]
        else:
            cmd += ["-map", "0", "-ignore_unknown", "-c", "copy"]
        cmd += ["-avoid_negative_ts", "make_zero"]
    if out.suffix.lower() in (".mp4", ".mov", ".m4v"):
        cmd += ["-movflags", "+faststart"]
    cmd += ["-y", str(out)]
    try:
        _ffmpeg_progress_stream(cmd, duration_sec, progress, cancel,
                                label=out.name, base=base, span=span)
    except ConcatCancelled as exc:
        raise EditCancelled(str(exc)) from exc
    except ConcatError as exc:
        raise EditError(str(exc)) from exc


MAX_SUBTITLE_CLIPS = 200
_CLIP_BYTES = 64 * 1024 ** 3
_CLIP_FORMATS = "mov,matroska,webm,flv,mpegts,avi,asf,rm,ogg"


def _clip_duration_ms(path, cancel):
    """只探测首条视频流及容器时长，拒绝播放列表、纯音频和无有效画面的输出。"""
    cmd = [find_ffprobe_exe(), "-v", "error", "-format_whitelist", _CLIP_FORMATS,
           "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
           "-of", "json", str(path)]
    try:
        result = run_media(cmd, probe=True, check=True, capture_output=True, timeout=30,
                           cancel=cancel, max_output_bytes=64 * 1024, creationflags=_no_window())
        data = json.loads(result.stdout)
        video = data["streams"][0]
        width, height = int(video["width"]), int(video["height"])
        duration = round(float(data["format"]["duration"]) * 1000)
    except (ProcessError, OSError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        raise EditError("读取视频信息失败，请检查视频和 FFmpeg 后重试") from None
    if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 40_000_000):
        raise EditError("视频画面尺寸超出限制，请更换视频")
    if duration <= 0:
        raise EditError("没有可用的视频时长")
    return duration


def cut_subtitle_clips(src: Path, segments: list[tuple[int, int]], out_dir: Path,
                       progress: ProgressCb = None, cancel: CancelCb = None) -> list[Path]:
    """精确逐段导出。锁定输入及输出目录，逐段核验后发布，保留已完成的文件。"""
    from .media_file_guard import valid_name
    from .native_media_directory import locked_directory
    from .utils import is_video_file

    src, out_dir = Path(src), Path(out_dir)
    if not valid_name(src.name) or not is_video_file(str(src)):
        raise EditError("请选择有效的本地视频")
    if not isinstance(segments, (list, tuple)) or not 1 <= len(segments) <= MAX_SUBTITLE_CLIPS:
        raise EditError(f"每次可导出 1–{MAX_SUBTITLE_CLIPS} 段字幕")
    parts = []
    for pair in segments:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(type(n) is not int for n in pair) or not 0 <= pair[0] < pair[1]):
            raise EditError("字幕区间无效，请重新选择")
        parts.append(tuple(pair))
    if sum(b - a for a, b in parts) > 86_400_000:
        raise EditError("片段总时长超过 24 小时，请分批导出")
    deadline = time.monotonic() + 86400
    outputs = []
    total = len(parts)
    written = 0

    def check():
        if cancel and cancel():
            raise EditCancelled(f"已取消（完成 {len(outputs)}/{total}）")
        if time.monotonic() >= deadline:
            raise EditError("字幕导出超时，请分批导出")

    check()
    with (locked_directory(src.parent) as source, source.file(src.name) as reader,
          locked_directory(out_dir) as target):
        if not 0 < os.fstat(reader.fileno()).st_size <= _CLIP_BYTES:
            raise EditError("视频为空或超过 64 GiB，请更换视频")
        duration = _clip_duration_ms(src, check)
        if any(end > duration for _, end in parts):
            raise EditError("字幕区间超出视频时长，请重新载入视频和字幕")
        for i, (start, end) in enumerate(parts):
            check()
            stem = f"{src.stem}_字幕片段{i + 1:02d}"
            for n in range(1, 1001):
                name = (stem if n == 1 else f"{stem}_{n}") + ".mp4"
                if not target.check(name, missing_ok=True):
                    break
            else:
                raise EditError("同名文件过多，请更换输出目录")
            with target.temporary(".mp4") as stage:
                def poll():
                    check()
                    stat, _ = target.native.info(stage.handle)
                    size = (stat.size_high << 32) | stat.size_low
                    if size > _CLIP_BYTES or written + size > 2 * _CLIP_BYTES:
                        raise EditError("片段超过输出大小限制，请缩短选区或分批导出")
                    return False

                def report(percent, _message):
                    if progress:
                        progress((100 * i + percent) // total, f"导出字幕片段 {i + 1}/{total}")

                report(0, "")
                _render_cut(src, stage.path, start, (end - start) / 1000,
                            "precise", report, poll, 0, 100, limit_formats=True)
                with target.file(stage.name) as sealed:
                    poll()
                    size = os.fstat(sealed.fileno()).st_size
                    try:
                        _clip_duration_ms(stage.path, check)
                    except EditError:
                        raise EditError(f"第 {i + 1} 段无法读取，请检查视频或扩大选区") from None
                    check()
                    outputs.append(stage.publish(name))
                    written += size
    return outputs


def complement_segments(segments: List[Tuple[int, int]],
                        duration_ms: int) -> List[Tuple[int, int]]:
    """返回被选中片段之外的区间（用于「删除选中片段」）。"""
    result: List[Tuple[int, int]] = []
    cursor = 0
    for start, end in sorted(segments):
        start = max(0, min(int(start), duration_ms))
        if start - cursor >= 200:
            result.append((cursor, start))
        cursor = max(cursor, int(end))
    if duration_ms - cursor >= 200:
        result.append((cursor, duration_ms))
    return result


def cut_segments(src: Path, segments: List[Tuple[int, int]], out_dir: Path,
                 mode: str = "copy", merge: bool = False,
                 merged_name: str = "", progress: ProgressCb = None,
                 cancel: CancelCb = None) -> List[Path]:
    """批量切割片段。

    merge=False：每段单独输出到 out_dir；
    merge=True：先切到临时文件再按顺序拼成一个文件（输出到 out_dir/merged_name）。
    """
    progress = progress or (lambda _p, _m: None)
    src = Path(src)
    if not segments:
        raise EditError("没有可导出的片段")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = _cut_ext(src)
    final = None
    if merge:
        name = merged_name or f"{src.stem}_片段合并{ext}"
        if Path(name).name != name:
            raise EditError("合并文件名不能包含目录，请通过输出目录选择位置")
        final = (out_dir / name).with_suffix(ext)
        _check_cut_output(src, final)
        final = unique_output_path(final)
    total = len(segments)
    parts: List[Path] = []
    tmpdir: Optional[Path] = None
    try:
        for idx, (start, end) in enumerate(segments):
            if cancel and cancel():
                raise EditCancelled("已停止切割")
            if end <= start:
                continue
            base = int(5 + (80 if merge else 92) * idx / total)
            span = max(1, int((80 if merge else 92) / total))
            if merge:
                if tmpdir is None:
                    # 与最终输出同盘，完成后才原子重命名，失败不影响已有文件。
                    tmpdir = Path(tempfile.mkdtemp(prefix="fmjj_cut_", dir=out_dir))
                dst = tmpdir / f"part_{idx:03d}{ext}"
            else:
                dst = unique_output_path(out_dir / f"{src.stem}_片段{idx + 1:02d}{ext}")
            progress(base, f"切割 {idx + 1}/{total}")
            parts.append(cut_one(src, dst, start, end, mode, progress, cancel,
                                 base=base, span=span))
        if merge:
            if not parts:
                raise EditError("没有有效的片段可合并")
            if cancel and cancel():
                raise EditCancelled("已停止切割")
            if len(parts) == 1:
                staged = parts[0]
            else:
                staged = tmpdir / f"merged{ext}"
                concat_media(parts, staged, "copy", progress, cancel)
            if cancel and cancel():
                raise EditCancelled("已停止切割")
            if not staged.is_file() or staged.stat().st_size == 0:
                raise EditError("合并输出为空")
            # Windows rename 拒绝覆盖竞争期间出现的文件。
            staged.rename(final)
            return [final]
        return parts
    finally:
        if tmpdir is not None:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)


# ==================== 截图 ====================

def snapshot(src: Path, time_ms: int, out_dir: Path = None,
             image_format: str = "jpg") -> Path:
    """导出指定时间点的一帧。"""
    src = Path(src)
    if not src.exists():
        raise EditError(f"文件不存在: {src.name}")
    out_dir = Path(out_dir) if out_dir else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time_ms) // 1000
    h, rem = divmod(stamp, 3600)
    m, s = divmod(rem, 60)
    ext = ".png" if image_format.lower() == "png" else ".jpg"
    out = out_dir / f"{src.stem}_帧{h:02d}-{m:02d}-{s:02d}{ext}"
    idx = 2
    while out.exists():
        out = out_dir / f"{src.stem}_帧{h:02d}-{m:02d}-{s:02d}_{idx}{ext}"
        idx += 1
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{max(0, int(time_ms)) / 1000:.3f}", "-i", str(src),
           "-frames:v", "1"]
    cmd += ["-q:v", "2"] if ext == ".jpg" else []
    cmd += [str(out)]
    proc = run_media(cmd, capture_output=True, timeout=120,
                          creationflags=_no_window())
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-200:]
        raise EditError(f"截图失败: {detail.strip()}")
    return out


def _extract_frame(src: Path, time_ms: int, image_format: str, *,
                   cancel: CancelCb = None) -> bytes:
    """只调用 ffmpeg 把指定时间点的一帧写到 stdout（不落盘、不在此进程解码）。"""
    if cancel is not None and not callable(cancel):
        raise EditError("取帧参数无效")

    def checkpoint():
        if cancel is not None and cancel():
            raise EditCancelled("已停止取帧")

    checkpoint()
    try:
        src = Path(src)
        if not src.is_file():
            raise EditError("取帧失败：源文件不可读")
        codec = "png" if str(image_format).lower() == "png" else "mjpeg"
        cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
               "-ss", f"{max(0, int(time_ms)) / 1000:.3f}", "-i", str(src),
               "-frames:v", "1", "-f", "image2pipe", "-vcodec", codec, "pipe:1"]
        proc = run_media(cmd, capture_output=True, timeout=120, cancel=cancel,
                         max_output_bytes=20 * 1024 * 1024,
                         creationflags=_no_window())
        checkpoint()
        data = proc.stdout or b""
        if proc.returncode != 0:
            raise EditError("取帧失败：外部程序执行失败")
        return data
    except ProcessError as error:
        if error.reason == "cancelled":
            raise EditCancelled("已停止取帧") from None
        raise EditError("取帧失败：外部程序未安全完成") from None
    except (OSError, TypeError, ValueError, OverflowError):
        raise EditError("取帧失败：参数或源文件无效") from None


def frame_bytes(src: Path, time_ms: int, image_format: str = "png", *,
                cancel: CancelCb = None) -> bytes:
    """把指定时间点的一帧读进内存（不落盘），用于复制到剪贴板。

    与 snapshot 的区别：ffmpeg 直接把图片写 stdout（image2pipe），
    不产生临时文件，适合「复制当前帧」这种一次性操作。
    """
    if cancel is not None and not callable(cancel):
        raise EditError("取帧参数无效")

    def checkpoint():
        if cancel is not None and cancel():
            raise EditCancelled("已停止取帧")

    data = _extract_frame(src, time_ms, image_format, cancel=cancel)
    try:
        kind = "PNG" if str(image_format).lower() == "png" else "JPEG"
        info = image_metadata(data, max_frames=1, max_total_pixels=40_000_000,
                              allowed_formats=(kind,), timeout=10.0, check=checkpoint)
        if info["format"] != kind or info["frames"] != 1:
            raise EditError("取帧失败：图片格式不符")
        checkpoint()
        return data
    except ImageSafetyError:
        raise EditError("取帧失败：图片未通过安全验证") from None
    except (OSError, TypeError, ValueError, OverflowError):
        raise EditError("取帧失败：参数或源文件无效") from None


def frame_jpeg(src: Path, time_ms: int, *, cancel: CancelCb = None) -> bytes:
    """只抽取单帧 JPEG 原始字节，不在此进程解码校验压缩图。

    仅供随后立即交给受控图片 worker（如 ``image_raster``）完成全部帧校验、
    格式限制与缩略图解码的只读预览链路；调用方不得直接展示或落盘原始字节。
    """
    return _extract_frame(src, time_ms, "jpg", cancel=cancel)


def snapshot_every(src: Path, interval_sec: float, out_dir: Path = None,
                   progress: ProgressCb = None,
                   cancel: CancelCb = None) -> List[Path]:
    """按固定间隔批量抽帧。"""
    progress = progress or (lambda _p, _m: None)
    src = Path(src)
    duration = media_duration(src)
    if duration <= 0:
        raise EditError("无法读取视频时长")
    interval = max(0.1, float(interval_sec))
    out_dir = Path(out_dir) if out_dir else src.parent / f"{src.stem}_frames"
    out_dir.mkdir(parents=True, exist_ok=True)
    count = max(1, int(duration // interval))
    outputs: List[Path] = []
    for idx in range(count):
        if cancel and cancel():
            raise EditCancelled("已停止抽帧")
        t_ms = int(idx * interval * 1000)
        progress(int(5 + 90 * idx / count), f"抽帧 {idx + 1}/{count}")
        outputs.append(snapshot(src, t_ms, out_dir))
    progress(100, f"已导出 {len(outputs)} 帧")
    return outputs


def media_info(path: Path):
    """兼容性别名：给页面读取时长/轨道。"""
    return probe_media(Path(path))


# ==================== 检测：静音 / 黑帧 / 场景 ====================

def _run_detect(cmd: List[str], handler, cancel: CancelCb) -> None:
    """Bounded detection; nonzero exits and quiet cancellation are failures."""
    try:
        run_media(cmd, stdout=subprocess.DEVNULL, text=True, timeout=86400,
                  on_stderr=handler, cancel=cancel, check=True,
                  max_output_bytes=32 * 1024 * 1024)
    except ProcessError as exc:
        if exc.reason == "cancelled":
            raise EditCancelled("已停止检测") from None
        raise EditError(str(exc)) from None


def _base_detect_cmd(src: Path, filter_args: List[str]) -> List[str]:
    return [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "info", "-nostats",
            "-i", str(src), *filter_args, "-f", "null", "-"]


def detect_silence(src: Path, noise_db: float = -30.0, min_sec: float = 0.5,
                   progress: ProgressCb = None, cancel: CancelCb = None
                   ) -> List[Tuple[int, int]]:
    """检测静音区间（毫秒），用于按静音切分长录播。"""
    progress = progress or (lambda _p, _m: None)
    src = Path(src)
    progress(2, "检测静音…")
    ranges: List[Tuple[float, float]] = []
    state = {"start": None}

    def handler(line: str):
        if "silence_start:" in line:
            match = re.search(r"silence_start:\s*(-?[\d.]+)", line)
            if match:
                state["start"] = max(0.0, float(match.group(1)))
        elif "silence_end:" in line:
            match = re.search(r"silence_end:\s*([\d.]+)", line)
            if match and state["start"] is not None:
                ranges.append((state["start"], float(match.group(1))))
                state["start"] = None

    cmd = _base_detect_cmd(
        src, ["-af", f"silencedetect=noise={noise_db}dB:d={min_sec}", "-vn"])
    _run_detect(cmd, handler, cancel)
    duration = media_duration(src)
    if state["start"] is not None:
        ranges.append((state["start"], duration))
    progress(100, f"检测到 {len(ranges)} 段静音")
    return [(int(a * 1000), int(b * 1000)) for a, b in ranges if b > a]


def detect_black(src: Path, min_sec: float = 0.5, pix_th: float = 0.10,
                 progress: ProgressCb = None, cancel: CancelCb = None
                 ) -> List[Tuple[int, int]]:
    """检测黑帧区间（毫秒）。"""
    progress = progress or (lambda _p, _m: None)
    src = Path(src)
    progress(2, "检测黑帧…")
    ranges: List[Tuple[float, float]] = []

    def handler(line: str):
        if "black_start:" not in line:
            return
        start = re.search(r"black_start:\s*([\d.]+)", line)
        end = re.search(r"black_end:\s*([\d.]+)", line)
        if start and end:
            ranges.append((float(start.group(1)), float(end.group(1))))

    cmd = _base_detect_cmd(
        src, ["-vf", f"blackdetect=d={min_sec}:pix_th={pix_th}", "-an"])
    _run_detect(cmd, handler, cancel)
    progress(100, f"检测到 {len(ranges)} 段黑帧")
    return [(int(a * 1000), int(b * 1000)) for a, b in ranges if b > a]


def detect_scenes(src: Path, threshold: float = 0.4,
                  progress: ProgressCb = None, cancel: CancelCb = None
                  ) -> List[int]:
    """检测场景切换时间点（毫秒）。"""
    progress = progress or (lambda _p, _m: None)
    src = Path(src)
    progress(2, "检测场景切换…")
    points: List[int] = []

    def handler(line: str):
        if "pts_time:" in line and "Parsed_showinfo" in line:
            match = re.search(r"pts_time:\s*([\d.]+)", line)
            if match:
                points.append(int(float(match.group(1)) * 1000))

    cmd = _base_detect_cmd(
        src, ["-vf", f"select='gt(scene,{threshold})',showinfo", "-an"])
    _run_detect(cmd, handler, cancel)
    progress(100, f"检测到 {len(points)} 个切换点")
    return sorted(set(points))


def cut_points_from_ranges(ranges: List[Tuple[int, int]]) -> List[int]:
    """把区间转成切点（取中点，避免切掉语音首尾）。"""
    return sorted({int((a + b) // 2) for a, b in ranges if b > a})


def segments_from_points(points: List[int], duration_ms: int,
                         min_len_ms: int = 400) -> List[Tuple[int, int]]:
    """由切点生成首尾相接的片段列表。"""
    bounds = [0] + sorted({p for p in points if 0 < p < duration_ms}) + [duration_ms]
    segments = []
    for start, end in zip(bounds, bounds[1:]):
        if end - start >= min_len_ms:
            segments.append((int(start), int(end)))
    return segments


# ==================== 片段导出：CSV / EDL / 章节 ====================

def _timecode(ms: int, fps: int = 30) -> str:
    total_frames = int(round(max(0, ms) / 1000 * fps))
    frames = total_frames % fps
    total_sec = total_frames // fps
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}:{frames:02d}"


def segments_csv_text(segments: List[Tuple[int, int]]) -> str:
    lines = ["序号,开始秒,结束秒,时长秒,开始时间,结束时间"]
    for idx, (start, end) in enumerate(segments, 1):
        lines.append(
            f"{idx},{start/1000:.3f},{end/1000:.3f},{(end-start)/1000:.3f},"
            f"{start/1000:.2f},{end/1000:.2f}")
    return "\ufeff" + "\n".join(lines)


def export_segments_csv(segments: List[Tuple[int, int]], path: Path) -> Path:
    path = Path(path)
    path.write_text(segments_csv_text(segments), encoding="utf-8")
    return path


def parse_segments_csv(text: str) -> List[Tuple[int, int]]:
    """解析本工具导出的片段 CSV 文本（序号,开始秒,结束秒,...）。

    首行是表头时跳过；用户手写的无表头 CSV 也能识别。
    """
    segments: List[Tuple[int, int]] = []
    lines = text.splitlines()
    offset = 0
    if lines:
        head = [p.strip() for p in lines[0].split(",")]
        if len(head) >= 3:
            try:
                float(head[1])
                float(head[2])
            except ValueError:
                offset = 1
    for line in lines[offset:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            start = float(parts[1])
            end = float(parts[2])
        except ValueError:
            continue
        if end > start:
            segments.append((int(start * 1000), int(end * 1000)))
    if not segments:
        raise EditError("CSV 里没有可识别的片段")
    return segments


def import_segments_csv(path: Path) -> List[Tuple[int, int]]:
    """导入本工具导出的片段 CSV（序号,开始秒,结束秒,...）。"""
    return parse_segments_csv(Path(path).read_text(encoding="utf-8-sig"))


def edl_text(segments: List[Tuple[int, int]], fps: int = 30) -> str:
    lines = ["TITLE: FMJJ Segments", "FCM: NON-DROP FRAME", ""]
    record = 0
    for idx, (start, end) in enumerate(segments, 1):
        src_in = _timecode(start, fps)
        src_out = _timecode(end, fps)
        rec_in = _timecode(record, fps)
        record += end - start
        rec_out = _timecode(record, fps)
        lines.append(
            f"{idx:03d}  AX       V     C        "
            f"{src_in} {src_out} {rec_in} {rec_out}")
    return "\n".join(lines)


def export_edl(segments: List[Tuple[int, int]], path: Path, fps: int = 30) -> Path:
    path = Path(path)
    path.write_text(edl_text(segments, fps), encoding="utf-8")
    return path


def chapters_text(segments: List[Tuple[int, int]]) -> str:
    lines = [";FFMETADATA1"]
    for idx, (start, end) in enumerate(segments, 1):
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}",
                  f"END={end}", f"title=片段 {idx}"]
    return "\n".join(lines) + "\n"


def export_chapters(segments: List[Tuple[int, int]], path: Path) -> Path:
    """导出 ffmetadata 章节文件（可被播放器/剪辑软件识别）。"""
    path = Path(path)
    path.write_text(chapters_text(segments), encoding="utf-8")
    return path


def write_chapters(src: Path, segments: List[Tuple[int, int]], out_path: Path) -> Path:
    """把片段写成章节并封装进输出视频（不重新编码）。"""
    src, out_path = Path(src), Path(out_path)
    meta = Path(tempfile.mkstemp(prefix="fmjj_chapters_", suffix=".txt")[1])
    try:
        export_chapters(segments, meta)
        cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(src), "-i", str(meta),
               "-map", "0", "-map_metadata", "1", "-map_chapters", "1",
               "-c", "copy", str(out_path)]
        proc = run_media(cmd, capture_output=True, timeout=3600,
                              creationflags=_no_window())
        if proc.returncode != 0 or not out_path.exists():
            detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
            raise EditError(f"写入章节失败: {detail.strip()}")
        return out_path
    finally:
        try:
            meta.unlink(missing_ok=True)
        except OSError:
            pass


# ==================== 元数据 / 旋转 ====================

def read_metadata(src: Path) -> dict:
    from .concat_engine import probe_json
    data = probe_json(Path(src))
    tags = (data.get("format") or {}).get("tags") or {}
    rotation = 0
    for stream in data.get("streams") or []:
        if stream.get("codec_type") != "video":
            continue
        for side in stream.get("side_data_list") or []:
            if "rotation" in side:
                try:
                    rotation = int(float(side["rotation"])) % 360
                except (TypeError, ValueError):
                    rotation = 0
        break
    return {
        "title": tags.get("title", ""),
        "artist": tags.get("artist", ""),
        "comment": tags.get("comment", ""),
        "date": tags.get("date", ""),
        "rotation": rotation,
    }


def write_metadata(src: Path, out_path: Path, tags: dict,
                   rotation: Optional[int] = None) -> Path:
    """无损改元数据/旋转（重新封装，不转码）。"""
    src, out_path = Path(src), Path(out_path)
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y"]
    # ffmpeg 7+ 用输入侧 -display_rotation 写显示矩阵（rotate 元数据已不生效）
    if rotation is not None:
        cmd += ["-display_rotation", str(rotation)]
    cmd += ["-i", str(src), "-map", "0", "-c", "copy"]
    for key in ("title", "artist", "comment", "date"):
        value = tags.get(key)
        if value is not None:
            cmd += ["-metadata", f"{key}={value}"]
    cmd += [str(out_path)]
    proc = run_media(cmd, capture_output=True, timeout=1800,
                          creationflags=_no_window())
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise EditError(f"写入元数据失败: {detail.strip()}")
    return out_path


# ==================== 轨道增删替换 ====================

def _pick_container(src: Path, need_mkv: bool = False) -> str:
    suffix = src.suffix.lower()
    if need_mkv:
        return ".mkv"
    return suffix if suffix in (".mp4", ".mkv", ".mov") else ".mkv"


def add_external_audio(src: Path, audio_file: Path, out_path: Path,
                       replace: bool = False) -> Path:
    """追加/替换音轨（不转码）。外部音轨编码不适合 mp4 时自动改用 mkv。"""
    src, audio_file = Path(src), Path(audio_file)
    tracks = [t for t in probe_tracks(audio_file) if t.get("codec_type") == "audio"]
    if not tracks:
        raise EditError("外部文件没有音轨")
    codec = str(tracks[0].get("codec_name") or "").lower()
    mp4_ok = codec in ("aac", "mp3", "alac", "ac3", "eac3")
    out_path = Path(out_path)
    if out_path.suffix.lower() in (".mp4", ".mov") and not mp4_ok:
        out_path = out_path.with_suffix(".mkv")
    if replace:
        maps = ["-map", "0:v?", "-map", "1:a:0", "-map", "0:s?"]
    else:
        maps = ["-map", "0", "-map", "1:a:0"]
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(src), "-i", str(audio_file), *maps, "-c", "copy",
           str(out_path)]
    proc = run_media(cmd, capture_output=True, timeout=3600,
                          creationflags=_no_window())
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise EditError(f"音轨处理失败: {detail.strip()}")
    return out_path


def add_external_subtitle(src: Path, sub_file: Path, out_path: Path) -> Path:
    """给视频添加字幕轨（mp4 自动转 mov_text，其他容器直接复制）。"""
    src, sub_file = Path(src), Path(sub_file)
    out_path = Path(out_path)
    mp4_out = out_path.suffix.lower() in (".mp4", ".mov")
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(src), "-i", str(sub_file),
           "-map", "0", "-map", "1:s:0", "-c", "copy"]
    if mp4_out:
        cmd += ["-c:s", "mov_text"]
    cmd += [str(out_path)]
    proc = run_media(cmd, capture_output=True, timeout=3600,
                          creationflags=_no_window())
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise EditError(f"添加字幕失败: {detail.strip()}")
    return out_path


def remove_tracks(src: Path, stream_indices: List[int], out_path: Path) -> Path:
    """删除指定轨道（不转码）。"""
    if not stream_indices:
        raise EditError("没有选中要删除的轨道")
    src, out_path = Path(src), Path(out_path)
    cmd = [find_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(src), "-map", "0"]
    for index in stream_indices:
        cmd += ["-map", f"-0:{int(index)}"]
    cmd += ["-c", "copy", str(out_path)]
    proc = run_media(cmd, capture_output=True, timeout=3600,
                          creationflags=_no_window())
    if proc.returncode != 0 or not out_path.exists():
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise EditError(f"删除轨道失败: {detail.strip()}")
    return out_path

"""Offline metadata readers. No thumbnail extraction, conversion, OCR or ASR."""
from __future__ import annotations

import json
import math
import subprocess
import time
from pathlib import Path

from .reader_documents import dataset, xml_root

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
                  ".heic", ".heif", ".avif", ".ico"}
AUDIO_SUFFIXES = {".flac", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".mp4", ".m4b", ".wma",
                  ".wav", ".ape", ".wv", ".tta", ".dsf", ".aiff", ".aif", ".mpc", ".aac", ".amr"}
VIDEO_SUFFIXES = {".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".m4v", ".ts", ".mts",
                  ".m2ts", ".mpeg", ".mpg", ".wmv", ".vob", ".3gp", ".rmvb"}
_DEMUXERS = {".mp4": "mov", ".mov": "mov", ".m4v": "mov", ".m4a": "mov", ".m4b": "mov",
             ".3gp": "mov", ".mkv": "matroska", ".webm": "matroska", ".avi": "avi",
             ".flv": "flv", ".ts": "mpegts", ".mts": "mpegts", ".m2ts": "mpegts",
             ".mpeg": "mpeg", ".mpg": "mpeg", ".vob": "mpeg", ".wmv": "asf", ".rmvb": "rm", ".amr": "amr"}


class MediaError(ValueError):
    """A metadata error without filenames, subprocess output or tag contents."""


def _plain(value, depth=0):
    if depth > 8:
        return {"unexpanded": True}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"binary_bytes": len(value)}
    if isinstance(value, dict):
        return {str(k): _plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(v, depth + 1) for v in value]
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return str(value)


def image_metadata(data, suffix, *, check, max_pixels=50000000):
    check()
    from ..image_probe import ImageProbeError, metadata_image
    try:
        row = metadata_image(data, max_bytes=64 * 1024 * 1024,
            max_pixels=max_pixels, max_total_pixels=200_000_000,
            require_heif=suffix in (".heic", ".heif"), check=check)
    except ImageProbeError as exc:
        if exc.reason == "missing_dependency":
            return dataset("media", "媒体属性", suffix.lstrip(".").upper(), [],
                status="missing_dependency",
                message="缺少图片读取组件 Pillow 或 HEIC/HEIF 组件，请在全局设置中检查依赖")
        raise MediaError("图片损坏、格式无法识别或超过安全读取限额") from None
    check()
    row = {**row, "size_bytes": len(data)}
    return dataset("media", "媒体属性", row["format"], [row], status="metadata",
        message="受控进程已校验完整图片并读取元数据；未执行 OCR 或图片内容识别")


def _ffprobe_path():
    from toolbox.media_runtime import media_executable_candidates
    candidates = media_executable_candidates(probe=True)
    return candidates[0] if len(candidates) == 1 else None


def _video_payload(data, check):
    if type(data) is not bytes or not 0 < len(data) <= 4 * 1024 * 1024:
        raise MediaError("媒体探测返回无效结构")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise MediaError("媒体探测返回重复字段")
            result[key] = value
        return result
    def constant(_value):
        raise MediaError("媒体探测返回无效数值")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise MediaError("媒体探测返回无效结构") from None
    if type(value) is not dict:
        raise MediaError("媒体探测返回无效结构")
    stack, count = [(value, 0)], 0
    while stack:
        current, depth = stack.pop()
        count += 1
        if count % 256 == 0:
            check()
        if depth > 32 or count > 100000:
            raise MediaError("媒体探测返回结构超过安全限额")
        if type(current) is dict:
            stack.extend((child, depth + 1) for child in current.values())
        elif type(current) is list:
            stack.extend((child, depth + 1) for child in current)
        elif type(current) is float and not math.isfinite(current):
            raise MediaError("媒体探测返回无效数值")
    check()
    return value


def _video(path, check):
    check()
    deadline = time.monotonic() + 20
    try:
        executable = _ffprobe_path()
    except (OSError, ValueError, RuntimeError):
        raise MediaError("FFprobe 工具来源无法安全确认，请在全局设置检查依赖") from None
    if not executable:
        return None, "missing_dependency", "未找到 FFprobe；请在全局设置检查现有依赖，媒体附件仍可登记"
    demuxer = _DEMUXERS.get(path.suffix.lower())
    if not demuxer:
        return None, "unsupported", "该媒体封装尚无受限探测适配；未执行附件"
    command = [executable, "-v", "error", "-max_alloc", "67108864", "-probesize", "8388608",
               "-analyzeduration", "5000000", "-protocol_whitelist", "file", "-f", demuxer,
               "-print_format", "json", "-show_entries",
               "format=format_name,duration,size,bit_rate:format_tags=title,artist,album,date,comment:"
               "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,duration,bit_rate,sample_rate,channels:stream_tags=title,language",
               str(path)]
    from toolbox.media_file_guard import locked_directory
    from toolbox.media_runtime import media_process_environment
    from toolbox.media_stream_process import pinned_media_executable
    from toolbox.subprocess_guard import ProcessError, run
    def checkpoint():
        check()
        if time.monotonic() >= deadline:
            raise MediaError("媒体元数据读取超时（20 秒），未执行转码")
        return False
    try:
        with locked_directory(path.parent) as directory, directory.file(path.name):
            with pinned_media_executable(executable, probe=True) as verified:
                command[0] = verified
                checkpoint()
                result = run(command, timeout=deadline - time.monotonic(),
                    env=media_process_environment(), cancel=checkpoint,
                    stderr=subprocess.DEVNULL, check=True, max_output_bytes=4 * 1024 * 1024)
        checkpoint()
        value = _video_payload(result.stdout, checkpoint)
        return value, "metadata", "只读取媒体属性；未执行 ASR、转码、抽帧或网络请求"
    except (ProcessError, OSError, ValueError) as exc:
        if isinstance(exc, (MediaError, InterruptedError)):
            raise
        raise MediaError("媒体封装、工具来源或安全读取校验失败，未返回部分数据") from None


def _audio(path, check):
    check()
    if path.stat().st_size > 512 * 1024 * 1024:
        return None, "error", "音频标签读取的源文件大小超过安全上限（512 MB）"
    try:
        import mutagen
        from music.tags_io import load_tags
    except ImportError:
        return None, "missing_dependency", "缺少音频标签读取组件 mutagen，请在全局设置中检查依赖"
    try:
        audio = mutagen.File(str(path))
        if audio is None:
            return None, "unsupported", "音频格式无法识别；未读取到可用标签"
        info = getattr(audio, "info", None)
        row = {"tags": load_tags(str(path)), "audio": {
            "duration": getattr(info, "length", None), "bitrate": getattr(info, "bitrate", None),
            "sample_rate": getattr(info, "sample_rate", None), "channels": getattr(info, "channels", None),
            "bits_per_sample": getattr(info, "bits_per_sample", None)}}
        check()
        return _plain(row), "metadata", "只读取音频标签和属性；未修改标签或执行 ASR"
    except InterruptedError:
        raise
    except Exception as exc:
        raise MediaError("音频损坏或标签无法读取") from exc


def read_media(path, *, check, read_bytes):
    suffix = path.suffix.lower()
    fmt = suffix.lstrip(".").upper()
    if suffix in IMAGE_SUFFIXES:
        return [image_metadata(read_bytes(path), suffix, check=check)]
    if suffix == ".svg":
        root = xml_root(read_bytes(path))
        if root.tag.rsplit("}", 1)[-1].lower() != "svg":
            raise MediaError("SVG 根结构无效")
        return [dataset("media", "媒体属性", "SVG", [{"attributes": dict(root.attrib)}], status="metadata",
                        message="只读取 SVG 根属性；不渲染脚本、外部资源或图片内容")]
    base = {"format": fmt, "size_bytes": path.stat().st_size}
    if suffix == ".svga":
        return [dataset("media", "媒体属性", "SVGA", [base], status="metadata",
                        message="仅登记 SVGA 动画附件和文件大小；尚无动画容器解析器")]
    results = []
    if suffix in AUDIO_SUFFIXES:
        row, status, message = _video(path, check) if suffix == ".amr" else _audio(path, check)
        name = "音频属性" if suffix == ".amr" else "音频标签与属性"
        results.append(dataset("audio", name, fmt, [{**base, **row}] if row else [base],
                               status=status, message=message))
    if suffix in VIDEO_SUFFIXES:
        row, status, message = _video(path, check)
        results.append(dataset("media", "媒体属性", fmt, [{**base, **row}] if row else [base],
                               status=status, message=message))
    return results or [dataset("media", "媒体属性", fmt, [base], status="metadata", message="仅登记附件属性")]

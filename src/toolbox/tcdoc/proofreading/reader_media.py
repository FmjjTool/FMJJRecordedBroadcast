"""Offline metadata readers. No thumbnail extraction, conversion, OCR or ASR."""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tempfile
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
    try:
        from PIL import ExifTags, Image
    except ImportError:
        return dataset("media", "媒体属性", suffix.lstrip(".").upper(), [],
                       status="missing_dependency", message="缺少图片读取组件 Pillow，请在全局设置中检查依赖")
    if suffix in (".heic", ".heif"):
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except ImportError:
            return dataset("media", "媒体属性", "HEIF", [], status="missing_dependency",
                           message="缺少 HEIC/HEIF 读取组件 pillow-heif，请在全局设置中检查依赖")
    try:
        with Image.open(io.BytesIO(data)) as picture:
            width, height = picture.size
            if width <= 0 or height <= 0 or width * height > max_pixels:
                raise MediaError("图片像素数量超过安全上限")
            row = {"format": picture.format or suffix.lstrip(".").upper(), "width": width,
                   "height": height, "mode": picture.mode, "size_bytes": len(data),
                   "frames": getattr(picture, "n_frames", 1)}
            exif = picture.getexif()
            row["exif"] = {str(ExifTags.TAGS.get(key, key)): _plain(value) for key, value in exif.items()}
            row["properties"] = {str(k): _plain(v) for k, v in picture.info.items()
                                 if k not in ("exif", "icc_profile")}
            check()
            return dataset("media", "媒体属性", row["format"], [row], status="metadata",
                           message="只读取图片头和元数据；未执行 OCR 或图片内容识别")
    except (MediaError, InterruptedError):
        raise
    except Exception as exc:
        raise MediaError("图片损坏、格式无法识别或所需解码组件不可用") from exc


def _ffprobe_path():
    candidates = []
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        candidates.extend(Path(bundled) / part for part in ("ffprobe.exe", "bin/ffprobe.exe", "ffmpeg/bin/ffprobe.exe"))
    root = Path(__file__).resolve().parents[4]
    candidates.extend(root / part for part in ("ffprobe.exe", "bin/ffprobe.exe", "ffmpeg/bin/ffprobe.exe"))
    found = shutil.which("ffprobe")
    if found:
        candidates.append(Path(found))
    return next((str(candidate) for candidate in candidates if candidate.is_file() and not candidate.is_symlink()), None)


def _video(path, check):
    executable = _ffprobe_path()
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
    check()
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=error,
                                       cwd=str(path.parent), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise MediaError("无法启动已安装的 FFprobe 读取组件") from exc
        deadline = time.monotonic() + 20
        try:
            while process.poll() is None:
                check()
                if time.monotonic() > deadline:
                    raise MediaError("媒体元数据读取超时（20 秒），未执行转码")
                if output.tell() > 4 * 1024 * 1024 or error.tell() > 1024 * 1024:
                    raise MediaError("媒体探测输出超过安全上限")
                time.sleep(0.05)
            check()
            if process.returncode:
                raise MediaError("媒体封装损坏或 FFprobe 无法读取")
            if output.tell() > 4 * 1024 * 1024:
                raise MediaError("媒体探测输出超过安全上限")
            output.seek(0)
            try:
                value = json.loads(output.read(4 * 1024 * 1024 + 1))
            except (ValueError, UnicodeError) as exc:
                raise MediaError("媒体探测返回无效结构") from exc
            if not isinstance(value, dict):
                raise MediaError("媒体探测返回无效结构")
            return value, "metadata", "只读取媒体属性；未执行 ASR、转码、抽帧或网络请求"
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)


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

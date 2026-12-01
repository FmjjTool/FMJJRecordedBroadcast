"""关闭录制前的收尾打包：把正在写的 TS/FLV 定稿，再合并分段、重封装成 mp4。

为什么需要：
- 录制中的文件由 ffmpeg 持续写入，直接结束进程可能丢掉文件尾（moov/索引），
  表现为「打不开 / 时长不对 / 花屏」。
- 关闭窗口或退出软件时先 `stop()`（发 q → 等 ffmpeg 自己收尾），再走这里把
  同场分段合并、重封装成 mp4，用户拿到的是可直接播放的成品。

约束：
- **不改动、不删除原始录制文件**，只额外产出 `<主干>_打包.mp4`；打包失败保留原文件。
- 纯 ffmpeg `-c copy`，不重编码，画质不变；找不到 ffmpeg 时如实返回失败原因。
- 本模块不依赖 Qt，供界面关闭流程与测试共用。
"""

from __future__ import annotations

import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from .media_process import run_media
from .media_stream_process import pinned_media_executable
from .recording_file_guard import locked_directory
from .subprocess_guard import ProcessError

# 音轨录制产物不转 mp4
_AUDIO_EXTS = {".m4a", ".aac", ".mp3", ".wav"}
_SEGMENT_RE = re.compile(r"^(?P<base>.+)_(?P<index>\d{3})$")
_MAX_SEGMENTS = 4096
_MAX_LIST_BYTES = 2 * 1024 * 1024
_MAX_PACKAGE_BYTES = 1024 ** 4
_FORMATS = {".ts": "mpegts", ".flv": "flv", ".mp4": "mov",
            ".m4a": "mov", ".aac": "aac", ".mp3": "mp3", ".wav": "wav"}


def _cancelled(cancel):
    return bool(cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel()))


def _source_path(value):
    raw = os.fspath(value)
    if (not isinstance(raw, str) or len(raw) > 16000
            or not re.match(r"^[A-Za-z]:[\\/]", raw)
            or any(ord(ch) < 32 for ch in raw)):
        raise ValueError("invalid recording path")
    path = Path(raw)
    if path.suffix.lower() not in _FORMATS:
        raise ValueError("unsupported recording format")
    return path


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def base_stem(path) -> str:
    """分段文件的场次主干：`xxx_001` → `xxx`；普通文件返回自身主干。"""
    stem = Path(path).stem
    m = _SEGMENT_RE.match(stem)
    return m.group("base") if m else stem


def collect_segments(path) -> list[Path]:
    """同一场的全部分段（含主干文件），按文件名排序。"""
    path = Path(path)
    stem = path.stem
    base = base_stem(path)
    folder = path.parent
    if not folder.is_dir():
        return [path] if path.exists() else []

    found = []
    for scanned, item in enumerate(folder.iterdir(), 1):
        if scanned > 100000:
            raise ValueError("recording directory scan limit")
        if item.suffix.lower() != path.suffix.lower():
            continue
        name = item.stem
        if name == base or re.match(r"^" + re.escape(base) + r"_\d{3}$", name):
            info = item.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError("unsafe recording segment")
            if info.st_size > 0:
                found.append(item)
                if len(found) > _MAX_SEGMENTS:
                    raise ValueError("recording segment count limit")
    if not found:
        return [path] if _size(path) > 0 else []
    found.sort(key=lambda p: (0 if p.stem == base else 1, p.stem))
    return found


def output_path(source) -> Path:
    """打包输出：`<主干>_打包.mp4`（音轨保留原后缀），重名自动加序号。"""
    source = Path(source)
    suffix = source.suffix if source.suffix.lower() in _AUDIO_EXTS else ".mp4"
    folder = source.parent
    stem = base_stem(source)
    if stem.endswith("_打包"):
        stem = stem[:-3]
    candidate = folder / f"{stem}_打包{suffix}"
    index = 2
    while os.path.lexists(candidate):
        if index > _MAX_SEGMENTS:
            raise ValueError("recording output name limit")
        candidate = folder / f"{stem}_打包_{index}{suffix}"
        index += 1
    return candidate


def _concat_text(paths: list[Path]) -> str:
    if not 0 < len(paths) <= _MAX_SEGMENTS:
        raise ValueError("recording segment count limit")
    lines = []
    size = 0
    for p in paths:
        raw = os.fspath(p)
        if not isinstance(raw, str) or any(ord(ch) < 32 for ch in raw):
            raise ValueError("invalid recording segment path")
        safe = raw.replace("\\", "/").replace("'", "'\\''")
        entry = f"file '{safe}'\noption format_whitelist mpegts,flv,mov,aac,mp3,wav\n"
        size += len(entry.encode("utf-8"))
        if size > _MAX_LIST_BYTES:
            raise ValueError("recording concat list limit")
        lines.append(entry)
    return "".join(lines)


def _concat_list(paths: list[Path], workdir: Path) -> Path:
    """兼容工具接口；清单有界且独占创建，不覆盖已有文件。"""
    text = _concat_text(paths)
    list_path = workdir / "concat.txt"
    with list_path.open("x", encoding="utf-8") as stream:
        stream.write(text)
    return list_path


def package_file(path, progress=None, cancel=None) -> dict:
    """把一场录制打包成 mp4。返回 {ok, source, output, message, segments}。"""
    result = {"ok": False, "source": str(path), "output": "", "message": "",
              "segments": []}
    try:
        if _cancelled(cancel):
            raise ProcessError("cancelled")
        source = _source_path(path)
        with locked_directory(source.parent) as directory, ExitStack() as pins:
            sources = collect_segments(source)
            result["segments"] = [str(p) for p in sources]
            if not sources:
                result["message"] = "没有可打包的录制文件（可能还没写入内容）"
                return result
            total_bytes = 0
            for item in sources:
                if _cancelled(cancel):
                    raise ProcessError("cancelled")
                pinned = pins.enter_context(directory.file(item.name))
                total_bytes += pinned.size
                if total_bytes > _MAX_PACKAGE_BYTES:
                    raise ProcessError("output")
            from .utils import find_ffmpeg_exe
            exe = find_ffmpeg_exe()
            if not exe:
                result["message"] = "未找到 ffmpeg，无法打包（原文件已保留）"
                return result
            out = output_path(sources[0])
            if progress:
                progress(f"打包 {sources[0].stem}（{len(sources)} 个文件）…")
            with directory.temporary(out.suffix) as temporary:
                budget = min(_MAX_PACKAGE_BYTES, max(16 * 1024 * 1024, total_bytes * 2))
                def checkpoint():
                    if temporary.size > budget:
                        raise ProcessError("output")
                    return _cancelled(cancel)
                cmd = [exe, "-y", "-hide_banner", "-loglevel", "error"]
                options = {}
                if len(sources) == 1:
                    cmd += ["-f", _FORMATS[source.suffix.lower()], "-i", str(sources[0])]
                else:
                    cmd += ["-f", "concat", "-safe", "0", "-i", "-"]
                    options["input"] = _concat_text(sources).encode("utf-8")
                cmd += ["-c", "copy"]
                if out.suffix.lower() in {".mp4", ".m4a"}:
                    cmd += ["-movflags", "+faststart"]
                cmd.append(str(temporary.path))
                with pinned_media_executable(exe) as executable:
                    cmd[0] = executable
                    proc = run_media(cmd, capture_output=True, timeout=1800,
                                     max_output_bytes=1024 * 1024, cancel=checkpoint, **options)
                if proc.returncode != 0 or temporary.size <= 0:
                    raise ProcessError("exit")
                if checkpoint():
                    raise ProcessError("cancelled")
                published = temporary.publish(out.name)
                result["output"] = str(published)
        result.update({"ok": True, "output": str(published),
                       "message": f"已打包 {len(sources)} 个文件 → {out.name}"})
    except ProcessError as exc:
        result["message"] = "打包失败：" + str(exc)
    except FileExistsError:
        result["message"] = "打包失败：输出文件已存在（原文件已保留）"
    except Exception:
        result["message"] = "打包失败：文件不可安全读写或工具不可用（原文件已保留）"
    return result


def package_many(paths, progress=None, cancel=None) -> list[dict]:
    """批量打包（按场次去重），progress(done, total, text) 用于界面进度。"""
    seen, results = set(), []
    files = []
    for path in paths or []:
        if not path:
            continue
        key = str(Path(path).parent / base_stem(path))
        if key in seen:
            continue
        seen.add(key)
        files.append(path)

    total = len(files)
    for index, path in enumerate(files, 1):
        def tick(text, _i=index, _t=total):
            if progress:
                progress(_i, _t, text)
        tick(f"准备打包 {Path(path).name}…")
        results.append(package_file(path, progress=tick, cancel=cancel))
        if _cancelled(cancel):
            break
    return results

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
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .media_process import run_media
from .recording_cover_storage import _local_path
from .recording_file_guard import locked_directory
from .subprocess_guard import ProcessError

# 音轨录制产物不转 mp4
_AUDIO_EXTS = {".m4a", ".aac", ".mp3", ".wav"}
_FORMATS = {".ts": "mpegts", ".flv": "flv", ".mp4": "mov", ".m4a": "mov",
            ".aac": "aac", ".mp3": "mp3", ".wav": "wav"}
_MAX_PACKAGE_BYTES = 1024 ** 4
_MAX_SEGMENTS = 4096
_SEGMENT_RE = re.compile(r"^(?P<base>.+)_(?P<index>[0-9]{3,4})$")


@dataclass(frozen=True)
class ShutdownResult:
    ok: bool
    issue: str = ""
    platform: str = ""


def shutdown_live(owners, *, keep_originals_only=False) -> ShutdownResult:
    """只接收本机录制和预览的所有者。先全部停止，任何未知回执都不得打包。"""
    from .live_record import PLATFORMS

    owners = tuple(owners)
    if not owners:
        return ShutdownResult(True)
    # 首次退出不得跳过打包。只接受本进程上次已停止、仍有待打包文件的明确选择。
    keep = (keep_originals_only is True
            and all(m.shutdown_issue == "" for _, m, _ in owners)
            and any(m.shutdown_outputs for _, m, _ in owners))
    # 各平台独立收尾，避免前一个平台的网络等待拖延后面平台的停录。
    with ThreadPoolExecutor(max_workers=len(PLATFORMS), thread_name_prefix="live-close") as pool:
        stops = [(key, manager, pool.submit(manager.shutdown)) for key, manager, _ in owners]
        previews = [(key, pool.submit(preview.close)) for key, _, preview in owners]
    for key, manager, future in stops:
        if future.exception() is not None or future.result() is not True:
            return ShutdownResult(False, getattr(manager, "shutdown_issue", "") or "recording", key)
    for key, future in previews:
        if future.exception() is not None or future.result() is not True:
            return ShutdownResult(False, "preview", key)

    # 只有上次打包失败后用户明确选择仅保留原件，才跳过打包。停录和预览仍需确认。
    if keep:
        return ShutdownResult(True)
    outputs = [path for _, manager, _ in owners for path in manager.shutdown_outputs]
    if not outputs:
        return ShutdownResult(True)
    if not all(outputs):
        return ShutdownResult(False, "package")
    try:
        results = package_many(outputs)
        # 一场可能有多条分段路径，按与 package_many 相同的顺序、分组核对回执。
        keys = list(dict.fromkeys(map(_package_key, outputs)))
        if len(results) != len(keys):
            return ShutdownResult(False, "package")
        completed = {key for key, result in zip(keys, results) if result.get("ok") is True}
        packaged = {p for p in outputs if _package_key(p) in completed}
        for _, manager, _ in owners:
            manager.mark_packaged(packaged)
        if len(completed) != len(keys):
            return ShutdownResult(False, "package")
    except Exception:
        return ShutdownResult(False, "package")
    return ShutdownResult(True)


def _package_key(path):
    source = Path(path)
    return source.parent, base_stem(source), source.suffix.lower()


def base_stem(path) -> str:
    """分段文件的场次主干：`xxx_001` → `xxx`；普通文件返回自身主干。"""
    stem = Path(path).stem
    m = _SEGMENT_RE.match(stem)
    return m.group("base") if m else stem


def collect_segments(path) -> list[Path]:
    """同一场的全部分段（含主干文件），按分段编号排序。"""
    path = Path(path)
    base = base_stem(path)
    found = []
    for scanned, item in enumerate(path.parent.iterdir(), 1):
        if scanned > 100_000:
            raise ValueError("录制目录文件过多")
        if item.suffix.lower() != path.suffix.lower():
            continue
        match = _SEGMENT_RE.fullmatch(item.stem)
        if item.stem == base or (match and match.group("base") == base):
            info = item.lstat()
            if info.st_nlink != 1 or getattr(info, "st_file_attributes", 0) & 0x410:
                raise ValueError("录制分段不是独立文件")
            if info.st_size > 0:
                found.append(item)
                if len(found) > _MAX_SEGMENTS:
                    raise ValueError("录制分段过多")
    # 录制器用 %03d，超过 999 后会产生四位编号。
    found.sort(key=lambda p: -1 if p.stem == base else int(p.stem.rsplit("_", 1)[1]))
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
            raise ValueError("录制打包重名过多")
        candidate = folder / f"{stem}_打包_{index}{suffix}"
        index += 1
    return candidate


def _concat_input(paths: list[Path]) -> bytes:
    # 清单由本进程生成，走标准输入，不让外部清单改变文件范围。
    lines = []
    for path in paths:
        escaped = path.as_posix().replace("'", "'\\''")
        lines.append(f"file 'file:{escaped}'\noption format_whitelist mpegts,flv,mov,aac,mp3,wav\n")
    data = "".join(lines).encode("utf-8")
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("录制分段清单过大")
    return data


def package_file(path, progress=None) -> dict:
    """仅在所有输入和输出目录均受保护时打包，成功后再发布，不覆盖原文件。"""
    from .utils import find_ffmpeg_exe

    result = {"ok": False, "source": str(path), "output": "", "message": "", "segments": []}
    try:
        checked = _local_path(path)
        if not checked or not checked[1]:
            raise ValueError("录制路径无效")
        source = Path(checked[0])
        fmt = _FORMATS[source.suffix.lower()]
        with locked_directory(source.parent) as directory, ExitStack() as pins:
            sources = collect_segments(source)
            if not sources:
                result["message"] = "没有可打包的录制文件（可能还没写入内容）"
                return result
            result["segments"] = [str(item) for item in sources]
            total_bytes = 0
            for item in sources:
                pinned = pins.enter_context(directory.file(item.name))
                total_bytes += pinned.size
                if not pinned.size or total_bytes > _MAX_PACKAGE_BYTES:
                    raise ValueError("录制文件大小无效")
            exe = find_ffmpeg_exe()
            if not exe:
                result["message"] = "未找到 ffmpeg，无法打包（原文件已保留）"
                return result
            out = output_path(sources[0])
            if progress:
                progress(f"打包 {sources[0].stem}（{len(sources)} 个文件）…")
            with directory.temporary(out.suffix) as temporary:
                # -y 只允许写本次创建、持有句柄的临时文件。最终名称由 publish 排他发布。
                cmd = [exe, "-y", "-hide_banner", "-loglevel", "error"]
                data = None
                if len(sources) == 1:
                    cmd += ["-f", fmt, "-i", str(sources[0])]
                else:
                    cmd += ["-f", "concat", "-safe", "0", "-i", "-"]
                    data = _concat_input(sources)
                cmd += ["-c", "copy"]
                if out.suffix.lower() in {".mp4", ".m4a"}:
                    cmd += ["-movflags", "+faststart"]
                limit = min(_MAX_PACKAGE_BYTES, max(16 * 1024 * 1024, total_bytes * 2))
                proc = run_media([*cmd, str(temporary.path)], timeout=1800, input=data,
                                 max_output_bytes=1024 * 1024, cancel=lambda: temporary.size > limit)
                if proc.returncode != 0 or not 0 < temporary.size <= limit:
                    raise ProcessError("exit")
                published = temporary.publish(out.name)
        result.update(ok=True, output=str(published),
                      message=f"已打包 {len(sources)} 个文件 → {published.name}")
    except ProcessError as exc:
        result["message"] = "打包失败：" + str(exc)
    except Exception:
        result["message"] = "打包失败：请检查录制文件、目录权限和可用空间（原文件已保留）"
    return result


def package_many(paths, progress=None) -> list[dict]:
    """批量打包（按场次去重），progress(done, total, text) 用于界面进度。"""
    seen, results = set(), []
    files = []
    for path in paths or []:
        if not path:
            continue
        key = _package_key(path)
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
        results.append(package_file(path, progress=tick))
    return results
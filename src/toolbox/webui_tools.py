"""WebUI 工具用例（L3）：音频提取、字幕转换、日历、迁移的扫描与执行。

只允许工作目录内的文件；输出沿用桌面引擎（音频同目录、按音轨编码；
字幕按配置输出到原目录或统一导出目录）。转换只生成新文件，输出与源文件
同名时跳过，避免覆盖源文件。

本模块是 Web 专用中间层，与桌面端隔离：只依赖 L4 引擎 / L5 设施，
不 import PySide6 / gui_qt，不改桌面页面行为。文件迁移复用桌面
「文件迁移」页的合并语义：文件级合并、同名跳过记录重复、移动后
清理空目录；Web 端不提供重复项的覆盖 / 删除本地处理。
"""

from __future__ import annotations

from contextlib import contextmanager, ExitStack, nullcontext
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path, PureWindowsPath

from toolbox import audio_engine
from toolbox.config_manager import (
    get_export_subdir, get_export_subdir_path, load_convert_config,
    load_convert_config_readonly,
    convert_cache_transaction,
)
from toolbox.media_file_guard import locked_directory, validate_relative_paths, valid_name
from toolbox.date_folders import today_str
from toolbox.subtitle_engine import SubtitleConverter
from toolbox.utils import VIDEO_EXTS

_MAX_FILES = 2000
_MAX_TASK_FILES = 200
_SUBTITLE_EXTS = {".bcc", ".json", ".ass", ".srt", ".txt"}
_SUBTITLE_FORMAT_LABELS = {
    "text": "纯文字 TXT",
    "timed_text": "带时间轴 TXT",
    "lrc": "LRC",
    "ass": "ASS",
    "srt": "SRT",
}
# 与桌面「视频操作」页 COMPRESS_PRESETS 同值：标签, 清晰度, 压缩率。
_COMPRESS_PRESETS = {
    "light": ("轻度（画质优先）", 88, 12),
    "normal": ("标准", 75, 35),
    "strong": ("高强度（体积优先）", 60, 62),
}
_COMPRESS_RESOLUTIONS = (
    ("keep", "保持原始"),
    ("1920x1080", "1920x1080"),
    ("1280x720", "1280x720"),
    ("854x480", "854x480"),
)
_MAX_CUT_SEGMENTS = 50
_VIDEO_CONVERT_EXTENSIONS = (".mp4", ".mkv", ".mov")
_VIDEO_CONVERT_OPTION_KEYS = {
    "output_extension",
    "preserve_metadata",
    "preserve_timestamps",
    "enable_cache",
    "enable_encode_fallback",
}


class ToolCancelled(Exception):
    """任务被取消（由调用方在 is_cancelled 回调中确认）。"""


def audio_overview() -> dict:
    root = _work_root()
    files = _scan_videos(root)
    all_tracks = load_convert_config().get("audio_extract_mode") == "all"
    return {
        "work_dir": root.name if root else "",
        "has_work_dir": bool(root),
        "all_tracks": bool(all_tracks),
        "mode": "全部音轨" if all_tracks else "第一条音轨",
        "files": len(files),
        "limited": len(files) >= _MAX_FILES,
        "note": "输出与桌面端一致：视频同目录，按音轨编码生成音频文件；只处理工作目录内的视频。",
    }


def list_audio_sources(limit: int = 200) -> dict:
    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    limit = max(1, min(500, int(limit)))
    files = _scan_videos(root)
    items = []
    for path in files[:limit]:
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({
            "path": _rel(root, path),
            "name": path.name,
            "dir": path.parent.name,
            "size": int(stat.st_size),
            "mtime": time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(stat.st_mtime)),
        })
    return {"items": items, "total": len(files),
            "limited": len(files) >= _MAX_FILES,
            "truncated": len(files) > limit,
            "note": "只列出工作目录下的视频文件。"}


def extract_audio(rel_paths, all_tracks: bool = False, on_progress=None,
                  is_cancelled=None) -> dict:
    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    raw = [str(item or "").strip() for item in (rel_paths or [])]
    raw = [item for item in raw if item][:_MAX_TASK_FILES]
    if not raw:
        raise ValueError("请选择要提取的视频")
    paths = [_resolve(root, rel) for rel in raw]
    results = []
    ok = 0
    for index, path in enumerate(paths, 1):
        if is_cancelled and is_cancelled():
            raise ToolCancelled("任务已取消")
        rel = _rel(root, path)
        try:
            outputs = audio_engine.extract_audio_tracks(
                path, all_tracks=bool(all_tracks))
            results.append({"file": rel, "ok": True,
                            "outputs": [item.name for item in outputs]})
            ok += 1
        except Exception as exc:
            results.append({"file": rel, "ok": False,
                            "error": str(exc)[:300]})
        if on_progress:
            on_progress(index, len(paths), rel)
    return {"summary": f"完成 {ok}/{len(paths)} 个文件",
            "results": results, "ok": ok, "failed": len(paths) - ok}


def subtitle_overview() -> dict:
    cfg = load_convert_config_readonly()
    root, scan = _recording_source_snapshot(cfg, _SUBTITLE_EXTS)
    configured = [fmt for fmt in (cfg.get("subtitle_formats") or [])
                  if fmt in _SUBTITLE_FORMAT_LABELS]
    if not configured:
        configured = ["text"]
    same_dir = bool(cfg.get("subtitle_use_same_dir", True))
    return {
        "work_dir": root.name if root else "",
        "has_work_dir": bool(root),
        "files": scan["total"],
        "limited": scan["truncated"],
        "total_is_lower_bound": scan["truncated"],
        "excluded": scan["excluded"],
        "formats": [{"key": key, "label": label}
                    for key, label in _SUBTITLE_FORMAT_LABELS.items()],
        "default_formats": configured,
        "output": "原文件同目录" if same_dir else "统一导出目录/字幕",
        "note": "转换只生成新文件；输出与源文件同名时跳过，避免覆盖源文件。",
    }


def list_subtitle_sources(limit: int = 200) -> dict:
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("来源列表数量无效")
    root, scan = _recording_source_snapshot(load_convert_config_readonly(), _SUBTITLE_EXTS)
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    return {"items": scan["items"][:limit], "total": scan["total"],
            "limited": scan["truncated"],
            "total_is_lower_bound": scan["truncated"],
            "excluded": scan["excluded"],
            "truncated": scan["truncated"] or scan["total"] > limit,
            "note": "支持的字幕格式：" + " / ".join(sorted(_SUBTITLE_EXTS))}


def _recording_source_snapshot(config, extensions):
    """Use bounded native discovery before any source-path metadata lookup."""
    from toolbox.webui_recording_sources import scan
    root = config.get("work_dir", "")
    if type(root) is not str:
        raise ValueError("工作目录格式无效")
    if not root:
        return None, {"items": [], "total": 0, "truncated": False, "excluded": 0}
    return Path(root), scan(root, extensions, max_files=_MAX_FILES)


_SUBTITLE_MAX_CALL_BYTES = 512 * 1024 * 1024
_SUBTITLE_MAX_CALL_ENTRIES = 4096
_SUBTITLE_MAX_CALL_SECONDS = 120.0


class _SubtitleBudgetRefused(ValueError):
    """A whole-call resource refusal must not become a per-file failure."""


class _SubtitleCallBudget:
    def __init__(self, is_cancelled, checkpoint):
        self._failure = None
        self._is_cancelled = is_cancelled
        self._checkpoint = checkpoint
        self._clock = time.monotonic
        self._bytes = self._entries = 0
        self._max_bytes = _SUBTITLE_MAX_CALL_BYTES
        self._max_entries = _SUBTITLE_MAX_CALL_ENTRIES
        self._seconds = _SUBTITLE_MAX_CALL_SECONDS
        try:
            if (type(self._max_bytes) is not int or self._max_bytes <= 0
                    or type(self._max_entries) is not int or self._max_entries <= 0
                    or not self._finite_number(self._seconds) or self._seconds <= 0):
                raise _SubtitleBudgetRefused("字幕转换整批预算无效")
            self._started = self._last = self._read_clock()
        except BaseException as exc:
            self._failure = exc
            raise

    @staticmethod
    def _finite_number(value):
        try:
            return type(value) in (int, float) and math.isfinite(value)
        except (OverflowError, ValueError):
            return False

    def _read_clock(self):
        try:
            now = self._clock()
        except Exception:
            raise _SubtitleBudgetRefused("字幕转换预算时钟不可用") from None
        if not self._finite_number(now):
            raise _SubtitleBudgetRefused("字幕转换预算时钟无效")
        return now

    def _check_time(self):
        now = self._read_clock()
        if now < self._last or now - self._started >= self._seconds:
            raise _SubtitleBudgetRefused("字幕转换已达到整批时间预算")
        self._last = now

    def raise_if_failed(self):
        if self._failure is not None:
            raise self._failure

    def check(self):
        self.raise_if_failed()
        try:
            self._check_time()
            if self._is_cancelled and self._is_cancelled():
                raise ToolCancelled("任务已取消")
            if self._checkpoint is not None:
                self._checkpoint()
            self._check_time()
            if self._is_cancelled and self._is_cancelled():
                raise ToolCancelled("任务已取消")
        except BaseException as exc:
            self._failure = exc
            raise

    def reserve(self, *, byte_count=0, entries=0):
        self.check()
        try:
            if (type(byte_count) is not int or byte_count < 0
                    or type(entries) is not int or entries < 0
                    or byte_count > self._max_bytes - self._bytes
                    or entries > self._max_entries - self._entries):
                raise _SubtitleBudgetRefused("字幕转换已达到整批输出预算")
            # Reserve attempts before native calls; skips/failures do not refund.
            self._bytes += byte_count
            self._entries += entries
        except BaseException as exc:
            self._failure = exc
            raise


def convert_subtitles(rel_paths, formats, on_progress=None,
                      is_cancelled=None, *, checkpoint=None) -> dict:
    budget = _SubtitleCallBudget(is_cancelled, checkpoint)
    budget.check()
    cfg = load_convert_config_readonly()
    budget.check()
    root = _work_root(cfg)
    budget.check()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    if (type(formats) is not list or not 0 < len(formats) <= 5
            or any(type(fmt) is not str or fmt not in _SUBTITLE_FORMAT_LABELS for fmt in formats)):
        raise ValueError("请至少选择一种输出格式")
    chosen = list(dict.fromkeys(formats))
    from toolbox.webui_subtitle_delete import validate_subtitle_targets
    raw = validate_subtitle_targets(rel_paths, str(root))
    paths = [root / rel for rel in raw]
    if any(path.suffix.lower() not in _SUBTITLE_EXTS for path in paths):
        raise ValueError("不是支持的字幕文件")
    same_dir = cfg.get("subtitle_use_same_dir", True)
    dated = cfg.get("subtitle_use_date_folder", False)
    if type(same_dir) is not bool or type(dated) is not bool:
        raise ValueError("字幕输出设置无效")
    converter = SubtitleConverter()
    budget.check()
    results = []
    ok = 0
    with ExitStack() as stack:
        budget.check()
        stack.enter_context(locked_directory(root))
        budget.check()
        parents, streams = {}, []
        for path in paths:
            budget.check()
            key = os.path.normcase(str(path.parent))
            if key not in parents:
                parents[key] = stack.enter_context(locked_directory(path.parent))
                budget.check()
            stream = stack.enter_context(parents[key].file(path.name))
            budget.check()
            if os.fstat(stream.fileno()).st_size > 16 * 1024 * 1024:
                raise ValueError("单个字幕文件不能超过 16 MiB")
            streams.append(stream)
            budget.check()
        output = None
        if not same_dir:
            budget.check()
            directory = get_export_subdir_path("subtitle")
            budget.check()
            if dated:
                directory = directory / today_str()
            # The pinned owner may create every non-volume path component.
            budget.reserve(entries=len(directory.parts) - 1)
            output = stack.enter_context(locked_directory(directory, create=True))
            budget.check()
        for index, (path, stream) in enumerate(zip(paths, streams), 1):
            budget.check()
            rel, outputs, skipped = _rel(root, path), [], []
            try:
                content = stream.read(16 * 1024 * 1024 + 1)
                budget.check()
                if len(content) > 16 * 1024 * 1024:
                    raise ValueError("字幕超过大小限制")
                result = converter.convert_file(path.name, content, chosen)
                budget.check()
                if not result.get("success"):
                    raise ValueError("字幕内容无法转换")
                files = result.get("output_files")
                if type(files) is not list or not 0 < len(files) <= 5:
                    raise ValueError("字幕转换输出无效")
                prepared = []
                total = 0
                for item in files:
                    budget.check()
                    name, data = item.get("filename"), item.get("content")
                    if not valid_name(name):
                        raise ValueError("字幕输出文件名无效")
                    if type(data) is str:
                        data = data.encode("utf-8")
                    if type(data) is not bytes:
                        raise ValueError("字幕转换内容无效")
                    total += len(data)
                    if total > 32 * 1024 * 1024:
                        raise ValueError("字幕输出超过大小限制")
                    prepared.append((name, data))
                budget.check()
                destination = parents[os.path.normcase(str(path.parent))] if same_dir else output
                for name, data in prepared:
                    # Native publication creates a temporary and a final hard link.
                    budget.reserve(byte_count=len(data), entries=2)
                    try:
                        destination.publish_bytes(name, data, 32 * 1024 * 1024)
                        outputs.append(name)
                    except FileExistsError:
                        skipped.append(name)
                    budget.check()
                results.append({"file": rel, "ok": True, "outputs": outputs, "skipped": skipped})
                ok += 1
            except ToolCancelled:
                raise
            except Exception:
                budget.raise_if_failed()
                budget.check()
                results.append({"file": rel, "ok": False, "outputs": outputs,
                                "error": "字幕转换或输出失败；已生成的文件保留，请刷新核对"})
            if on_progress:
                on_progress(index, len(paths), rel)
            budget.check()
    budget.check()
    return {"summary": f"完成 {ok}/{len(paths)} 个文件",
            "results": results, "ok": ok, "failed": len(paths) - ok}


def video_overview() -> dict:
    root = _work_root(load_convert_config_readonly())
    files = _scan_videos(root)
    options = validate_video_convert_options()
    return {
        "has_work_dir": bool(root),
        "work_dir": root.name if root else "",
        "output_extension": options["output_extension"],
        "convert_extensions": [
            {"value": ext, "label": ext.upper().lstrip(".")}
            for ext in _VIDEO_CONVERT_EXTENSIONS
        ],
        "convert_options": {
            key: options[key] for key in (
                "preserve_metadata", "preserve_timestamps",
                "enable_cache", "enable_encode_fallback",
            )
        },
        "files": len(files),
        "limited": len(files) >= _MAX_FILES,
        "note": "只生成新文件，不删除、不改写源视频；压缩 / 截图输出到源视频同目录，"
                "合并 / 切割输出到工作目录根；已有同名文件自动加序号，不覆盖。"
                "转换输出格式与跳过规则跟随桌面端全局设置。",
        "compress_presets": [
            {"value": key, "label": label}
            for key, (label, _q, _r) in _COMPRESS_PRESETS.items()
        ],
        "resolutions": [
            {"value": value, "label": label}
            for value, label in _COMPRESS_RESOLUTIONS
        ],
        "merge_modes": [
            {"value": "copy", "label": "无损拼接（推荐）"},
            {"value": "encode", "label": "兼容转码（参数不一致时）"},
        ],
        "merge_exts": [".mp4", ".mkv"],
        "cut_exports": [
            {"value": "each", "label": "逐段导出"},
            {"value": "merge", "label": "拼接成一个文件"},
            {"value": "complement", "label": "删除选中片段（导出剩余）"},
        ],
        "cut_modes": [
            {"value": "copy", "label": "无损（关键帧边界，快）"},
            {"value": "precise", "label": "精确（重编码，准）"},
        ],
        "snapshot_formats": [
            {"value": "jpg", "label": "JPG"},
            {"value": "png", "label": "PNG"},
        ],
    }


def list_video_sources(limit: int = 200) -> dict:
    root = _work_root(load_convert_config_readonly())
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    limit = max(1, min(500, int(limit)))
    files = _scan_videos(root)
    return {"items": _file_items(root, files[:limit]), "total": len(files),
            "limited": len(files) >= _MAX_FILES,
            "truncated": len(files) > limit,
            "note": "只列出工作目录下的视频文件。"}


def validate_video_convert_options(options=None) -> dict:
    """校验 Web 可覆盖的转换选项，并返回受限的规范值。

    WebUI 只允许修改桌面转换配置中的安全表现选项；输出目录和删源策略
    永远由本中间层固定，不能通过请求体覆盖。
    """
    cfg = dict(load_convert_config_readonly())
    if options is None:
        options = {}
    if type(options) is not dict:
        raise ValueError("转换参数格式无效")
    unknown = set(options) - _VIDEO_CONVERT_OPTION_KEYS
    if unknown:
        raise ValueError("包含不支持的转换参数")

    output_extension = options.get(
        "output_extension", cfg.get("output_extension", ".mp4"))
    if type(output_extension) is not str:
        raise ValueError("输出格式无效")
    output_extension = output_extension.strip().lower()
    if output_extension not in _VIDEO_CONVERT_EXTENSIONS:
        raise ValueError("不支持的输出格式")

    values = {"output_extension": output_extension}
    for key, default in (
        ("preserve_metadata", True),
        ("preserve_timestamps", True),
        ("enable_cache", True),
        ("enable_encode_fallback", False),
    ):
        value = options.get(key, cfg.get(key, default))
        if type(value) is not bool:
            raise ValueError("转换参数必须是布尔值")
        values[key] = value
    return values


def clear_convert_cache() -> dict:
    """清空转换记录；不删除、不改写任何视频文件。"""
    try:
        with convert_cache_transaction() as session:
            session.save({})
    except Exception:
        raise ValueError("转换缓存正在使用或无法安全清除，请稍后重试") from None
    return {
        "cleared": True,
        "summary": "转换缓存已清除（只清除记录，不删除视频）",
    }


@contextmanager
def _video_cache_session():
    from toolbox.convert_cache_store import ConvertCacheBusyError, ConvertCacheError
    try:
        with convert_cache_transaction() as session:
            yield session
    except ConvertCacheBusyError:
        raise ValueError("转换缓存正在使用，请稍后重试") from None
    except ConvertCacheError:
        raise ValueError("转换缓存读写失败；已生成的文件保留，请刷新核对后重试") from None


def convert_videos(rel_paths, options=None, on_progress=None,
                   is_cancelled=None) -> dict:
    """批量格式转换（无损优先；Web 强制同目录、不删源）。"""
    from toolbox.convert_engine import (
        convert_one_file, get_output_path, is_convert_cached,
        update_convert_cache,
    )

    cfg = dict(load_convert_config_readonly())
    root = _work_root(cfg)
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    raw = validate_relative_paths(rel_paths, _MAX_TASK_FILES)
    paths = [root / rel for rel in raw]
    if any(path.suffix.lower() not in VIDEO_EXTS for path in paths):
        raise ValueError("不是支持的视频文件")
    cfg.update(validate_video_convert_options(options))
    cfg["output_dir"] = ""
    cfg["delete_source_after_success"] = False
    results = []
    ok = 0
    with ExitStack() as stack:
        stack.enter_context(locked_directory(root))
        guards = {}
        for path in paths:
            key = os.path.normcase(str(path.parent))
            if key not in guards:
                guards[key] = stack.enter_context(locked_directory(path.parent))
            parent = guards[key]
            stack.enter_context(parent.file(path.name))
            parent.check(get_output_path(path, root, cfg).name, missing_ok=True)
        session = stack.enter_context(_video_cache_session() if cfg["enable_cache"] else nullcontext())
        cache = session.load() if session else {}
        for index, path in enumerate(paths, 1):
            if is_cancelled and is_cancelled():
                raise ToolCancelled("任务已取消")
            rel = _rel(root, path)
            dst = get_output_path(path, root, cfg)
            parent = guards[os.path.normcase(str(path.parent))]
            cfg["_output_guard"] = parent
            cached = False
            if cfg["enable_cache"] and is_convert_cached(cache, path):
                try:
                    with parent.file(dst.name):
                        cached = True
                except FileNotFoundError:
                    pass
            if cached:
                results.append({
                    "file": rel, "ok": True, "mode": "cache",
                    "output": dst.name, "error": "",
                })
                ok += 1
                if on_progress:
                    on_progress(index, len(paths), rel)
                continue
            result = convert_one_file(
                path, root, cfg,
                should_stop=lambda: bool(is_cancelled and is_cancelled()))
            if getattr(result, "interrupted", False):
                raise ToolCancelled("任务已取消")
            success = bool(getattr(result, "success", False))
            results.append({
                "file": rel,
                "ok": success,
                "mode": getattr(result, "mode", "") or "",
                "output": getattr(getattr(result, "dst", None), "name", "") or "",
                "error": (getattr(result, "error_detail", "") or
                          getattr(result, "error_type", "") or "") and "转换失败，请检查文件或转换组件",
            })
            ok += 1 if success else 0
            if cfg["enable_cache"]:
                update_convert_cache(cache, path, success, getattr(result, "dst", None))
                session.save(cache)
            if on_progress:
                on_progress(index, len(paths), rel)
    return {"summary": f"完成 {ok}/{len(paths)} 个文件",
            "results": results, "ok": ok, "failed": len(paths) - ok}


def validate_compress_options(preset: str, resolution: str) -> tuple[str, str]:
    """校验压缩预设与分辨率，返回规范化后的 (preset, resolution)。"""
    key = str(preset or "normal")
    if key not in _COMPRESS_PRESETS:
        raise ValueError("未知压缩强度")
    res = str(resolution or "keep")
    if res not in {value for value, _label in _COMPRESS_RESOLUTIONS}:
        raise ValueError("不支持的压缩分辨率")
    return key, res


def compress_videos(rel_paths, preset: str = "normal", resolution: str = "keep",
                    clear_metadata: bool = True, on_progress=None,
                    is_cancelled=None) -> dict:
    """批量压缩视频（ffmpeg 重编码，输出 <名>_compressed_video，源文件不动）。

    参数与桌面压缩预设一致：清晰度 / 压缩率换算 CRF，可选缩放分辨率与
    清除元数据。不 import 桌面的 QThread 实现，避免 WebUI 依赖 PySide6。
    """
    from toolbox.utils import find_ffmpeg_exe

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    key, resolution = validate_compress_options(preset, resolution)
    _label, quality, ratio = _COMPRESS_PRESETS[key]
    raw = [str(item or "").strip() for item in (rel_paths or [])]
    raw = [item for item in raw if item][:_MAX_TASK_FILES]
    if not raw:
        raise ValueError("请选择要压缩的视频")
    paths = [_resolve(root, rel) for rel in raw]
    ffmpeg_bin = find_ffmpeg_exe()
    if not ffmpeg_bin:
        raise ValueError("未找到 ffmpeg，请先在全局设置中配置 FFmpeg 位置")
    results = []
    ok = 0
    for index, path in enumerate(paths, 1):
        if is_cancelled and is_cancelled():
            raise ToolCancelled("任务已取消")
        rel = _rel(root, path)
        out = _compressed_output(path)
        try:
            before = int(path.stat().st_size)
        except OSError:
            before = 0
        try:
            _run_compress_ffmpeg(
                ffmpeg_bin, path, out, quality, ratio, resolution,
                bool(clear_metadata),
                lambda pct, idx=index, name=rel: _report(
                    on_progress, idx - 1 + pct, len(paths), name),
                is_cancelled)
            after = int(out.stat().st_size)
            results.append({"file": rel, "ok": True, "output": out.name,
                            "before": before, "after": after})
            ok += 1
        except ToolCancelled:
            _remove_quietly(out)
            raise
        except Exception as exc:
            _remove_quietly(out)
            results.append({"file": rel, "ok": False, "output": "",
                            "before": before, "after": 0,
                            "error": str(exc)[:300]})
        _report(on_progress, index, len(paths), rel)
    return {"summary": f"压缩完成 {ok}/{len(paths)} 个文件",
            "results": results, "ok": ok, "failed": len(paths) - ok}


def _run_compress_ffmpeg(ffmpeg_bin: str, src: Path, out: Path, quality: int,
                         ratio: int, resolution: str, clear_metadata: bool,
                         on_percent, is_cancelled) -> None:
    import math

    from toolbox.concat_engine import media_duration
    from toolbox.media_process import run_media
    from toolbox.subprocess_guard import ProcessError

    try:
        if is_cancelled and is_cancelled():
            raise ToolCancelled("任务已取消")
        duration = media_duration(src)
    except ToolCancelled:
        raise
    except Exception:
        raise RuntimeError("ffmpeg 压缩失败，请检查文件或转换组件") from None
    crf = max(16, min(35 - int(quality * 0.2) + int(ratio * 0.15), 42))
    webm = out.suffix.lower() == ".webm"
    cmd = [ffmpeg_bin, "-y", "-progress", "pipe:1", "-nostats",
           "-i", str(src)]
    if clear_metadata:
        cmd += ["-map_metadata", "-1"]
    if webm:
        cmd += ["-c:v", "libvpx-vp9", "-crf", str(crf)]
    else:
        cmd += ["-c:v", "libx264", "-crf", str(crf)]
    scale = _scale_filter(resolution)
    if scale:
        cmd += ["-vf", scale]
    if webm:
        cmd += ["-c:a", "libopus", "-b:a", "96k"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    if out.suffix.lower() in (".mp4", ".mov"):
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out))

    last_bucket = -1

    def on_line(raw_line):
        nonlocal last_bucket
        key, _, value = raw_line.strip().partition("=")
        if (key != "out_time_us" or not 0 < len(value) <= 20
                or not value.isascii() or not value.isdecimal()):
            return
        if duration > 0 and math.isfinite(duration) and on_percent:
            pct = min(int(value) / 1_000_000.0 / duration, 0.999)
            bucket = int(pct * 100)
            if bucket != last_bucket:
                last_bucket = bucket
                on_percent(pct)

    try:
        # The shared boundary pins the selected tool, restricts input protocols
        # and owns the suspended child's Job, quiet cancellation and cleanup.
        run_media(cmd, timeout=86400, text=True, encoding="utf-8",
                  errors="replace", check=True, cancel=is_cancelled,
                  on_stdout=on_line, max_output_bytes=8 * 1024 * 1024)
        if not out.is_file() or out.stat().st_size == 0:
            raise RuntimeError("ffmpeg 压缩失败，请检查文件或转换组件")
    except ToolCancelled:
        raise
    except ProcessError as exc:
        if exc.reason == "cancelled":
            raise ToolCancelled("任务已取消") from None
        raise RuntimeError("ffmpeg 压缩失败，请检查文件或转换组件") from None
    except Exception:
        raise RuntimeError("ffmpeg 压缩失败，请检查文件或转换组件") from None


def _compressed_output(src: Path) -> Path:
    ext = src.suffix.lower()
    candidate = src.with_name(f"{src.stem}_compressed_video{ext}")
    idx = 1
    while candidate.exists():
        candidate = src.with_name(f"{src.stem}_compressed_video_{idx}{ext}")
        idx += 1
    return candidate


def _scale_filter(resolution: str) -> str:
    text = str(resolution or "").strip().lower()
    if text in ("", "keep") or "x" not in text:
        return ""
    width, height = text.split("x", 1)
    try:
        return (f"scale={max(int(width), 2)}:{max(int(height), 2)}"
                ":force_original_aspect_ratio=decrease")
    except ValueError:
        return ""


def merge_videos(rel_paths, mode: str = "copy", output_name: str = "",
                 output_ext: str = ".mp4", on_progress=None,
                 is_cancelled=None) -> dict:
    """按顺序合并视频（复用桌面 concat_engine；输出到工作目录根）。"""
    from toolbox.concat_engine import (ConcatCancelled, ConcatError,
                                       MODE_COPY, MODE_ENCODE,
                                       check_compatibility, concat_media,
                                       probe_media, unique_output_path)

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    raw = [str(item or "").strip() for item in (rel_paths or [])]
    raw = [item for item in raw if item][:_MAX_TASK_FILES]
    if len(raw) < 2:
        raise ValueError("至少选择 2 个视频才能合并")
    paths = [_resolve(root, rel) for rel in raw]
    mode = str(mode or MODE_COPY)
    if mode not in (MODE_COPY, MODE_ENCODE):
        raise ValueError("未知合并方式")
    ext = str(output_ext or ".mp4").lower()
    if ext not in (".mp4", ".mkv"):
        raise ValueError("合并输出只支持 mp4 / mkv")
    name = str(output_name or "").strip() or \
        f"合并_{time.strftime('%Y%m%d_%H%M%S')}"
    name = re.sub(r'[\\/:*?"<>|]', " ", name).strip() or "合并视频"
    if Path(name).suffix.lower() != ext:
        name += ext
    out = unique_output_path(root / name)

    try:
        infos = [probe_media(path) for path in paths]
    except ConcatError as exc:
        raise ValueError(str(exc)) from exc
    problems = check_compatibility(infos)
    if problems and mode == MODE_COPY:
        note = "参数不一致，无损拼接可能失败或花屏，建议改用兼容转码"
    else:
        note = "编码参数一致" if not problems else "按兼容转码合并"
    if on_progress:
        on_progress(0, 1, f"开始合并 {len(paths)} 个文件")

    def progress(percent, message):
        _report(on_progress, max(0, min(100, int(percent))) / 100.0, 1,
                message or "合并中")

    try:
        concat_media(paths, out, mode, progress=progress,
                     cancel=lambda: bool(is_cancelled and is_cancelled()))
    except ConcatCancelled as exc:
        raise ToolCancelled(str(exc)) from exc
    except ConcatError as exc:
        raise RuntimeError(str(exc)) from exc
    return {"summary": f"合并完成：{out.name}（{note}）",
            "output": out.name, "problems": problems[:10], "ok": True}


def cut_video(rel_path: str, segments, mode: str = "copy",
              export: str = "each", merged_name: str = "",
              on_progress=None, is_cancelled=None) -> dict:
    """按片段切割单个视频（复用桌面 edit_engine；输出到工作目录根）。"""
    from toolbox.concat_engine import probe_media
    from toolbox.edit_engine import (EditCancelled, EditError,
                                     complement_segments, cut_segments)

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    mode = str(mode or "copy")
    if mode not in ("copy", "precise"):
        raise ValueError("未知切割方式")
    export = str(export or "each")
    if export not in ("each", "merge", "complement"):
        raise ValueError("未知导出方式")
    rows = []
    for item in segments or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("切割片段格式不正确")
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, ValueError) as exc:
            raise ValueError("切割时间必须是毫秒数") from exc
        if start < 0 or end <= start:
            raise ValueError("切割片段结束时间必须大于开始时间")
        rows.append((start, end))
    if not rows:
        raise ValueError("请至少填写一个切割片段")
    if len(rows) > _MAX_CUT_SEGMENTS:
        raise ValueError(f"单次最多切割 {_MAX_CUT_SEGMENTS} 个片段")
    try:
        total_ms = int(probe_media(path).duration * 1000)
    except Exception as exc:
        raise ValueError(f"无法读取视频时长：{exc}") from exc
    if total_ms <= 0:
        raise ValueError("无法读取视频时长，文件可能损坏")
    clamped = []
    for start, end in rows:
        start = max(0, min(start, total_ms))
        end = max(0, min(end, total_ms))
        if end > start:
            clamped.append((start, end))
    if not clamped:
        raise ValueError("切割片段超出视频时长")
    if export == "complement":
        clamped = complement_segments(clamped, total_ms)
        if not clamped:
            raise ValueError("选中片段覆盖了整段视频，没有可导出的内容")
    merge = export in ("merge", "complement")
    name = re.sub(r'[\\/:*?"<>|]', " ", str(merged_name or "")).strip()
    name = name or f"{path.stem}_片段合并"
    if not Path(name).suffix:
        name += ".mp4"
    if on_progress:
        on_progress(0, 1, f"开始切割 {len(clamped)} 段")

    def progress(percent, message):
        _report(on_progress, max(0, min(100, int(percent))) / 100.0, 1,
                message or "切割中")

    try:
        outputs = cut_segments(
            path, clamped, root, mode, merge=merge,
            merged_name=name if merge else "", progress=progress,
            cancel=lambda: bool(is_cancelled and is_cancelled()))
    except EditCancelled as exc:
        raise ToolCancelled(str(exc)) from exc
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    return {"summary": f"切割完成：输出 {len(outputs)} 个文件",
            "outputs": [item.name for item in outputs], "ok": True}


def snapshot_video(rel_path: str, mode: str = "single", position: str = "",
                   interval_sec: float = 0, image_format: str = "jpg",
                   on_progress=None, is_cancelled=None) -> dict:
    """截图：单帧导出到视频同目录，或按间隔抽帧到「<文件名>_frames」。"""
    from toolbox.edit_engine import (EditCancelled, EditError, snapshot,
                                     snapshot_every)

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    fmt = "png" if str(image_format or "").lower() == "png" else "jpg"
    mode = str(mode or "single")
    try:
        if mode == "interval":
            interval = float(interval_sec or 0)
            if interval < 0.1:
                raise ValueError("抽帧间隔至少 0.1 秒")
            if interval > 3600:
                raise ValueError("抽帧间隔不能超过 3600 秒")
            outputs = snapshot_every(
                path, interval, progress=lambda percent, message: _report(
                    on_progress,
                    max(0, min(100, int(percent))) / 100.0, 1,
                    message or "抽帧中"),
                cancel=lambda: bool(is_cancelled and is_cancelled()))
            return {"summary": f"已导出 {len(outputs)} 帧",
                    "folder": f"{path.stem}_frames",
                    "outputs": [item.name for item in outputs][:200],
                    "ok": True}
        if mode != "single":
            raise ValueError("未知截图方式")
        time_ms = _parse_time_ms(position)
        if time_ms is None:
            raise ValueError("时间点格式不正确，可用 90、01:30 或 00:01:30")
        out = snapshot(path, time_ms, path.parent, image_format=fmt)
        return {"summary": f"已截图：{out.name}", "outputs": [out.name],
                "ok": True}
    except EditCancelled as exc:
        raise ToolCancelled(str(exc)) from exc
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc


def _parse_time_ms(text) -> int | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        parts = raw.split(":")
        if len(parts) == 1:
            seconds = float(parts[0])
        elif len(parts) == 2:
            seconds = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            seconds = (int(parts[0]) * 3600 + int(parts[1]) * 60 +
                       float(parts[2]))
        else:
            return None
    except ValueError:
        return None
    if seconds < 0:
        return None
    return int(seconds * 1000)


def _report(on_progress, done, total, name) -> None:
    if on_progress:
        on_progress(done, total, name)


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


# ==================== 视频操作：轨道 / 音轨字幕 / 元数据 / 章节 ====================

_AUDIO_EXTS = {".m4a", ".mp3", ".aac", ".flac", ".wav", ".opus", ".ogg", ".ac3"}
_SUBTITLE_VIDEO_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
_META_KEYS = ("title", "artist", "comment", "date")
_ROTATIONS = (0, 90, 180, 270)


def video_tracks(rel_path: str) -> dict:
    """列出视频内可提取的音轨 / 字幕轨（只读）。"""
    from toolbox.edit_engine import probe_tracks

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    tracks = []
    for stream in probe_tracks(path):
        tags = stream.get("tags") or {}
        tracks.append({
            "index": int(stream.get("index") or -1),
            "kind": "audio" if stream.get("codec_type") == "audio" else "subtitle",
            "codec": str(stream.get("codec_name") or ""),
            "language": str(tags.get("language") or ""),
            "title": str(tags.get("title") or ""),
        })
    return {"path": _rel(root, path), "tracks": tracks,
            "note": "提取或删除轨道都只生成新文件，不修改源视频。"}


def extract_video_tracks(rel_path: str, indices=None, on_progress=None,
                         is_cancelled=None) -> dict:
    from toolbox.edit_engine import EditError, extract_all_tracks, extract_track, probe_tracks

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    chosen = None
    if indices is not None:
        if not isinstance(indices, list) or not indices:
            raise ValueError("请先勾选要提取的轨道")
        if any(type(value) is not int for value in indices):
            raise ValueError("轨道编号不正确")
        chosen = sorted(set(indices))
        if any(value < 0 for value in chosen):
            raise ValueError("轨道编号不正确")
    try:
        if chosen is None:
            outputs = extract_all_tracks(
                path, root,
                progress=lambda percent, message: _report(
                    on_progress, max(0, min(100, int(percent))) / 100.0, 1,
                    message or "提取轨道"))
        else:
            tracks = {int(item.get("index", -1)): item
                      for item in probe_tracks(path)}
            if any(value not in tracks for value in chosen):
                raise ValueError("所选轨道不存在，请刷新轨道列表")
            outputs = []
            total = len(chosen)
            for position, value in enumerate(chosen, 1):
                if is_cancelled and is_cancelled():
                    raise ToolCancelled("任务已取消")
                outputs.append(extract_track(path, tracks[value], root))
                _report(on_progress, position / total, 1,
                        f"提取轨道 {position}/{total}")
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    scope = "选中" if chosen is not None else "全部"
    return {"summary": f"已提取{scope} {len(outputs)} 条轨道",
            "outputs": [item.name for item in outputs], "ok": True}


def remove_video_tracks(rel_path: str, indices, on_progress=None,
                        is_cancelled=None) -> dict:
    from toolbox.concat_engine import probe_media
    from toolbox.edit_engine import EditError, probe_tracks, remove_tracks

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    chosen = []
    for value in indices or []:
        try:
            chosen.append(int(value))
        except (TypeError, ValueError) as exc:
            raise ValueError("轨道编号不正确") from exc
    chosen = sorted(set(chosen))
    if not chosen:
        raise ValueError("请先选择要删除的轨道")
    allowed = {int(item.get("index") or -1) for item in probe_tracks(path)}
    if any(index not in allowed for index in chosen):
        raise ValueError("所选轨道不存在，请刷新轨道列表")
    total = len(probe_media(path).streams)
    if total - len(chosen) <= 0:
        raise ValueError("不能删除全部轨道")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    out = _video_output(path, "删轨")
    _report(on_progress, 0.3, 1, "正在删除轨道")
    try:
        result = remove_tracks(path, chosen, out)
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    _report(on_progress, 1, 1, "完成")
    return {"summary": f"已删除 {len(chosen)} 条轨道", "output": result.name,
            "outputs": [result.name], "ok": True}


def add_video_audio(rel_path: str, audio_rel: str, replace: bool = False,
                    on_progress=None, is_cancelled=None) -> dict:
    from toolbox.edit_engine import EditError, add_external_audio

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    audio = _resolve_extra(root, audio_rel, _AUDIO_EXTS, "音频")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    tag = "替换音轨" if replace else "追加音轨"
    out = _video_output(path, tag)
    _report(on_progress, 0.3, 1, tag)
    try:
        result = add_external_audio(path, audio, out, replace=bool(replace))
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    _report(on_progress, 1, 1, "完成")
    return {"summary": f"{tag}完成：{result.name}",
            "output": result.name, "outputs": [result.name], "ok": True}


def add_video_subtitle(rel_path: str, subtitle_rel: str, on_progress=None,
                       is_cancelled=None) -> dict:
    from toolbox.edit_engine import EditError, add_external_subtitle

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    subtitle = _resolve_extra(root, subtitle_rel, _SUBTITLE_VIDEO_EXTS, "字幕")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    out = _video_output(path, "加字幕")
    _report(on_progress, 0.3, 1, "正在添加字幕")
    try:
        result = add_external_subtitle(path, subtitle, out)
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    _report(on_progress, 1, 1, "完成")
    return {"summary": f"字幕已添加：{result.name}",
            "output": result.name, "outputs": [result.name], "ok": True}


def video_metadata(rel_path: str) -> dict:
    from toolbox.video_details import read_video_details

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    details = read_video_details(path)
    tags = details.get("tags") or {}
    return {"path": _rel(root, path),
            "summary_lines": list(details.get("summary_lines") or []),
            "tags": {key: str(tags.get(key) or "") for key in _META_KEYS},
            "rotation": int(details.get("rotation") or 0),
            "rotations": list(_ROTATIONS),
            "note": "写入元数据会重新封装为新文件（不转码），源视频保留。"}


def write_video_metadata(rel_path: str, tags, rotation=0, on_progress=None,
                         is_cancelled=None) -> dict:
    from toolbox.edit_engine import EditError, write_metadata

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    raw = tags if isinstance(tags, dict) else {}
    values = {}
    for key in _META_KEYS:
        text = str(raw.get(key) or "").strip()
        if len(text) > 500:
            raise ValueError("元数据字段过长（每个最多 500 字）")
        values[key] = text
    try:
        rotation_value = int(rotation or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("旋转角度不正确") from exc
    if rotation_value not in _ROTATIONS:
        raise ValueError("旋转角度只支持 0 / 90 / 180 / 270")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    out = _video_output(path, "meta")
    _report(on_progress, 0.3, 1, "正在写入元数据")
    try:
        result = write_metadata(path, out, values, rotation_value)
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    _report(on_progress, 1, 1, "完成")
    return {"summary": f"元数据已写入：{result.name}",
            "output": result.name, "outputs": [result.name], "ok": True}


def write_video_chapters(rel_path: str, segments, on_progress=None,
                         is_cancelled=None) -> dict:
    from toolbox.edit_engine import EditError, write_chapters

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    rows = _segment_rows(segments)
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    out = _video_output(path, "章节")
    _report(on_progress, 0.3, 1, "正在写入章节")
    try:
        result = write_chapters(path, rows, out)
    except EditError as exc:
        raise RuntimeError(str(exc)) from exc
    _report(on_progress, 1, 1, "完成")
    return {"summary": f"章节已写入：{result.name}",
            "output": result.name, "outputs": [result.name], "ok": True}


_DETECT_KINDS = ("silence", "black", "scene")


# ==================== 片段清单导入 / 导出（CSV / EDL / 章节） ====================

_SEGMENT_DOC_FORMATS = {
    "csv": ("csv", "text/csv; charset=utf-8"),
    "edl": ("edl", "text/plain; charset=utf-8"),
    "chapters": ("txt", "text/plain; charset=utf-8"),
}


def _plain_segment_rows(segments) -> list[tuple[int, int]]:
    """校验片段但不套用切割任务的条数上限（导出只读，不生成文件）。"""
    rows = []
    for item in segments or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("片段格式不正确")
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, ValueError) as exc:
            raise ValueError("片段时间必须是毫秒数") from exc
        if start < 0 or end <= start:
            raise ValueError("片段结束时间必须大于开始时间")
        rows.append((start, end))
    if not rows:
        raise ValueError("请至少填写一个片段")
    return rows


_VIDEO_PREVIEW_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".webm": "video/webm",
    ".avi": "video/x-msvideo", ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv",
}


def video_preview_target(rel_path: str) -> dict:
    """视频预览：只允许工作目录内、浏览器可尝试播放的视频文件。"""
    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    if not path.is_file():
        raise ValueError("视频不存在或已被移动")
    mime = _VIDEO_PREVIEW_MIME.get(path.suffix.lower())
    if not mime:
        raise ValueError("该文件不是可预览的视频格式")
    return {"path": path, "content_type": mime, "size": path.stat().st_size}


def segment_clock(ms: int) -> str:
    """毫秒 → HH:MM:SS.s，与网页片段输入框一致。"""
    total = max(0, int(ms)) / 1000
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    return f"{hours:02d}:{minutes:02d}:{total - hours * 3600 - minutes * 60:04.1f}"


def export_segments_document(segments, fmt: str = "csv", name: str = "") -> dict:
    """生成片段清单文本并在内存返回，不写磁盘、不改源文件。"""
    from toolbox import edit_engine

    rows = _plain_segment_rows(segments)
    fmt = str(fmt or "csv").strip().lower()
    if fmt not in _SEGMENT_DOC_FORMATS:
        raise ValueError("未知导出格式，只支持 csv / edl / chapters")
    if fmt == "csv":
        text = edit_engine.segments_csv_text(rows)
    elif fmt == "edl":
        text = edit_engine.edl_text(rows)
    else:
        text = edit_engine.chapters_text(rows)
    stem = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "").strip()).strip(" ._")
    ext, mime = _SEGMENT_DOC_FORMATS[fmt]
    return {"text": text, "filename": f"{stem or '片段清单'}.{ext}",
            "content_type": mime, "count": len(rows)}


def import_segments_document(text: str) -> dict:
    """解析片段 CSV 文本（本工具导出格式），返回毫秒片段与时间码行。"""
    from toolbox.edit_engine import EditError, parse_segments_csv

    raw = str(text or "")
    if not raw.strip():
        raise ValueError("请先选择或粘贴 CSV 内容")
    try:
        rows = parse_segments_csv(raw)
    except EditError as exc:
        raise ValueError(str(exc)) from exc
    return {"segments": [[start, end] for start, end in rows],
            "text": "\n".join(segment_clock(start) + "-" + segment_clock(end)
                              for start, end in rows),
            "count": len(rows)}


def detect_video(rel_path: str, kind: str, threshold=None, min_sec=0.5,
                 on_progress=None, is_cancelled=None) -> dict:
    """检测静音段 / 黑帧段 / 场景切换点（只读，不生成文件）。"""
    from toolbox.concat_engine import media_duration
    from toolbox.edit_engine import (EditCancelled, cut_points_from_ranges,
                                     detect_black, detect_scenes,
                                     detect_silence)

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    kind = str(kind or "")
    if kind not in _DETECT_KINDS:
        raise ValueError("未知检测类型")
    try:
        seconds = float(min_sec if min_sec is not None else 0.5)
    except (TypeError, ValueError) as exc:
        raise ValueError("最短时长不正确") from exc
    if not 0.1 <= seconds <= 10:
        raise ValueError("最短时长需在 0.1 到 10 秒之间")
    try:
        value = float(threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError("检测阈值不正确") from exc
    if kind == "silence" and not -60 <= value <= 0:
        raise ValueError("静音阈值需在 -60 到 0 dB 之间")
    if kind in ("black", "scene") and not 0.01 <= value <= 1:
        raise ValueError("阈值需在 0.01 到 1 之间")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")

    def progress(percent, message):
        _report(on_progress, max(0, min(100, int(percent))) / 100.0, 1,
                message or "检测中")

    try:
        if kind == "silence":
            ranges = detect_silence(path, value, seconds, progress=progress,
                                    cancel=is_cancelled)
            points = cut_points_from_ranges(ranges)
            summary = f"检测到 {len(ranges)} 段静音，{len(points)} 个切点"
        elif kind == "black":
            ranges = detect_black(path, seconds, value, progress=progress,
                                  cancel=is_cancelled)
            points = cut_points_from_ranges(ranges)
            summary = f"检测到 {len(ranges)} 段黑帧，{len(points)} 个切点"
        else:
            ranges = []
            points = detect_scenes(path, value, progress=progress,
                                   cancel=is_cancelled)
            summary = f"检测到 {len(points)} 个场景切换点"
    except EditCancelled as exc:
        raise ToolCancelled(str(exc)) from exc
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    return {"kind": kind, "path": _rel(root, path),
            "ranges": [[int(a), int(b)] for a, b in ranges],
            "points": [int(item) for item in points],
            "duration_ms": int(media_duration(path) * 1000),
            "summary": summary, "ok": True}


def video_extra_sources(kind: str, limit: int = 200) -> dict:
    """列出工作目录内可用的外部音轨 / 字幕文件。"""
    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    kind = str(kind or "")
    if kind == "audio":
        exts, label = _AUDIO_EXTS, "音频"
    elif kind == "subtitle":
        exts, label = _SUBTITLE_VIDEO_EXTS, "字幕"
    else:
        raise ValueError("未知外部文件类型")
    limit = max(1, min(500, int(limit)))
    files = _scan_by_exts(root, exts)
    return {"kind": kind, "label": label,
            "items": _file_items(root, files[:limit]),
            "total": len(files),
            "truncated": len(files) > limit,
            "note": f"只列出工作目录内的{label}文件。"}


def _segment_rows(segments) -> list[tuple[int, int]]:
    rows = []
    for item in segments or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("片段格式不正确")
        try:
            start, end = int(item[0]), int(item[1])
        except (TypeError, ValueError) as exc:
            raise ValueError("片段时间必须是毫秒数") from exc
        if start < 0 or end <= start:
            raise ValueError("片段结束时间必须大于开始时间")
        rows.append((start, end))
    if not rows:
        raise ValueError("请至少填写一个片段")
    if len(rows) > _MAX_CUT_SEGMENTS:
        raise ValueError(f"单次最多处理 {_MAX_CUT_SEGMENTS} 个片段")
    return rows


def _video_output(src: Path, tag: str) -> Path:
    from toolbox.concat_engine import unique_output_path

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    ext = src.suffix.lower() if src.suffix.lower() in (".mp4", ".mkv", ".mov") else ".mkv"
    return unique_output_path(root / f"{src.stem}_{tag}{ext}")


def _resolve_extra(root: Path, rel: str, exts: set[str], label: str) -> Path:
    path = (root / str(rel or "").strip()).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label}文件不在工作目录内") from exc
    if not path.is_file():
        raise ValueError(f"{label}文件不存在或已被移动")
    if path.suffix.lower() not in exts:
        raise ValueError(f"不是支持的{label}格式")
    return path


def organize_overview() -> dict:
    from toolbox.organize_engine import scan_files

    root = _work_root()
    if root is None:
        return {"has_work_dir": False, "work_dir": "", "files": 0,
                "groups": 0, "no_date": 0, "sources": [], "recursive": False,
                "note": "尚未设置工作目录，请先在桌面端全局设置中配置。"}
    groups, no_date = scan_files(str(root))
    files = sum(len(items) for items in groups.values()) + len(no_date)
    sources, recursive = _organize_sources()
    return {"has_work_dir": True, "work_dir": root.name,
            "files": files, "groups": len(groups),
            "no_date": len(no_date),
            "sources": [{"path": str(path), "exists": Path(path).is_dir()}
                        for path in sources],
            "recursive": bool(recursive),
            "note": "按文件名日期分组；勾选分组后「整理选中分组」把视频移入对应日期文件夹"
                    "（附属文件随视频移动）。无日期视频不参与。"}


def _organize_sources() -> tuple[list[str], bool]:
    from toolbox import bili_upload as organize_cfg

    try:
        settings = organize_cfg.load_settings()
    except Exception:  # noqa: BLE001
        settings = {}
    sources = [str(item) for item in (settings.get("sources") or [])
               if str(item).strip()]
    return sources, bool(settings.get("recursive"))


def organize_save_sources(payload: dict) -> dict:
    """保存 A 端来源文件夹与是否递归（与桌面端共用 config/organize.json）。"""
    from toolbox import bili_upload as organize_cfg

    raw = payload.get("sources")
    if raw is None:
        sources, recursive = _organize_sources()
    else:
        if not isinstance(raw, list):
            raise ValueError("来源列表格式不正确")
        sources = []
        for item in raw:
            text = str(item or "").strip()
            if not text:
                continue
            path = Path(text)
            if not path.is_absolute():
                raise ValueError("来源文件夹请填写完整路径")
            if not path.is_dir():
                raise ValueError(f"来源文件夹不存在：{text}")
            if str(path) not in sources:
                sources.append(str(path))
        recursive = bool(payload.get("recursive"))
    if len(sources) > 50:
        raise ValueError("来源文件夹最多 50 个")
    try:
        organize_cfg.save_settings({"sources": sources,
                                    "recursive": bool(recursive)})
    except OSError as exc:
        raise ValueError(f"来源设置保存失败：{exc}") from exc
    return {"ok": True, "sources": sources, "recursive": bool(recursive)}


def organize_scan_sources() -> dict:
    """扫描 A 端来源，返回迁移计划摘要（只读，不移动文件）。"""
    from toolbox.organize_engine import scan_sources

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    sources, recursive = _organize_sources()
    if not sources:
        raise ValueError("还没有添加 A 端来源文件夹")
    plan, skipped = scan_sources(sources, str(root), recursive)
    by_date: dict[str, int] = {}
    no_date = 0
    for item in plan:
        if item.get("date"):
            by_date[item["date"]] = by_date.get(item["date"], 0) + 1
        else:
            no_date += 1
    return {
        "total": len(plan),
        "by_date": [{"date": date, "count": count}
                    for date, count in sorted(by_date.items(), reverse=True)],
        "no_date": no_date,
        "samples": [{"name": item["name"], "date": item.get("date") or "",
                     "companions": len(item.get("companions") or [])}
                    for item in plan[:30]],
        "skipped": [str(text) for text in skipped[:50]],
        "skipped_total": len(skipped),
        "recursive": bool(recursive),
        "note": "只读扫描：空文件、最近 30 秒仍在写入、已在工作目录内的视频会被跳过。",
    }


def organize_migrate(payload: dict, on_progress=None,
                     is_cancelled=None) -> dict:
    """把 A 端来源视频迁移到工作目录日期文件夹（执行前重新扫描）。"""
    from toolbox.organize_engine import execute_migration, scan_sources

    if payload.get("confirmed") is not True:
        raise ValueError("请在页面上确认后再迁移")
    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    sources, recursive = _organize_sources()
    if not sources:
        raise ValueError("还没有添加 A 端来源文件夹")
    plan, skipped = scan_sources(sources, str(root), recursive)
    if not plan:
        raise ValueError("来源里没有可迁移的视频（空文件 / 最近仍在写入 / 已在工作目录内）")
    for item in plan:
        if not item.get("date"):
            item["date"] = _mtime_date(item["path"])
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")

    def progress(current, total, result) -> None:
        if not on_progress:
            return
        text = (f"已迁移：{result['target']}"
                if result.get("ok")
                else f"失败：{result.get('source')} · {result.get('error')}")
        on_progress(current, total, text)

    results = execute_migration(str(root), plan, on_progress=progress)
    ok = [item for item in results if item.get("ok")]
    failed = [item for item in results if not item.get("ok")]
    companions = sum(len(item.get("companions") or []) for item in ok)
    companion_skipped = [reason for item in results
                         for reason in (item.get("companion_skipped") or [])]
    return {
        "summary": (f"来源迁移完成：成功 {len(ok)} 个，失败 {len(failed)} 个"
                    + (f"，带出附属文件 {companions} 个" if companions else "")),
        "moved": len(ok),
        "failed": len(failed),
        "companions": companions,
        "failed_files": [str(item.get("source") or "") for item in failed][:100],
        "skipped": [str(text) for text in skipped[:50]],
        "companion_skipped": companion_skipped[:50],
        "note": "同名自动编号、校验成功后删除来源；完成后可到「命名投稿」继续。",
    }


def _mtime_date(path) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(Path(path).stat().st_mtime))
    except OSError:
        return ""


def list_organize_preview(limit: int = 100) -> dict:
    from toolbox.organize_engine import scan_files

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    limit = max(1, min(500, int(limit)))
    groups, no_date = scan_files(str(root))
    rows = []
    for date_str in sorted(groups)[:limit]:
        items = groups[date_str]
        size = sum(int(item.get("size") or 0) for item in items)
        rows.append({
            "date": date_str,
            "count": len(items),
            "size": size,
            "files": [str(item.get("name") or "")
                      for item in items][:50],
        })
    return {"groups": rows,
            "no_date": [str(name) for name in no_date][:200],
            "note": "只读预览：不会移动或改名。「整理选中分组」才执行移动。"}


def organize_run(dates, on_progress=None, is_cancelled=None) -> dict:
    """执行整理：移动选中日期分组的视频到日期文件夹（复用桌面引擎）。

    不信任客户端提交的文件列表——执行前重新扫描，仅按选中的日期键
    过滤；无日期文件不参与（桌面端同口径）。
    """
    from toolbox.organize_engine import execute_organize, scan_files

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    chosen = [str(item or "").strip() for item in (dates or [])]
    chosen = [item for item in chosen if item]
    if not chosen:
        raise ValueError("请选择要整理的日期分组")
    groups, _no_date = scan_files(str(root))
    selected = {}
    for date_str in chosen:
        items = groups.get(date_str)
        if not items:
            continue
        selected[date_str] = items
    if not selected:
        raise ValueError("所选分组没有可整理的视频（可能已整理）")
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    total = sum(len(items) for items in selected.values())
    if on_progress:
        on_progress(0, total, "开始整理")
    success, failed, failed_files = execute_organize(str(root), selected)
    if on_progress:
        on_progress(total, total, "整理完成")
    return {"summary": f"整理完成：成功 {success} 个，失败 {failed} 个",
            "moved": int(success), "failed": int(failed),
            "failed_files": [str(name) for name in failed_files][:100],
            "note": "视频已移动到对应日期文件夹；附属文件随视频一起移动。"}


def rename_overview() -> dict:
    from toolbox.rename_engine import is_standard_recording_name

    root, scan = _recording_source_snapshot(load_convert_config_readonly(), VIDEO_EXTS)
    standard = sum(1 for item in scan["items"]
                   if is_standard_recording_name(item["name"]))
    options = rename_options()
    return {
        "has_work_dir": bool(root),
        "work_dir": root.name if root else "",
        "files": scan["total"],
        "standard": standard,
        "nonstandard": scan["total"] - standard,
        "limited": scan["truncated"],
        "total_is_lower_bound": scan["truncated"],
        "excluded": scan["excluded"],
        "accounts": options["accounts"],
        "types": options["types"],
        "platforms": options["platforms"],
        "copyright_enabled": options["copyright_enabled"],
        "copyright_text": options["copyright_text"],
        "note": "改名为标准命名（日期_时间_账户_类型_版本_平台_标题），"
                "附属文件同步改名；可选写入版权标签（使用桌面命名投稿"
                "设置的附加信息）。",
    }


def rename_options() -> dict:
    from toolbox.webui_rename_settings import options
    return options()


def _rename_copyright_text() -> str:
    from toolbox.config_manager import get_rename_config

    return str(get_rename_config().extra_info or "").strip()


def rename_execute(rel_path: str, account: str, types, danmu: bool,
                   platform: str, title: str, copyright: bool = False,
                   on_progress=None) -> dict:
    """按桌面模板生成标准名并改名（单文件，含附属同步与可选版权标签）。

    版权标签复用桌面 `video_meta.write_copyright`：写标准 copyright，
    MP4 家族同时写「备注」；文本取桌面命名投稿设置的附加信息。版权
    写入失败时保留已改名的视频并在结果中返回失败原因。
    """
    import time as _time

    from toolbox import video_meta
    from toolbox.rename_engine import (extract_file_title, extract_time_str,
                                       rebase_companions)
    from toolbox.utils import clean_special_chars

    root = _work_root()
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    path = _resolve(root, str(rel_path or ""))
    account = str(account or "").strip()
    if not account:
        raise ValueError("请选择直播账户")
    chosen = [str(item or "").strip() for item in (types or [])
              if str(item or "").strip()]
    if not chosen:
        raise ValueError("请至少选择一种直播类型")
    copyright_text = _rename_copyright_text()
    if copyright and not copyright_text:
        raise ValueError("已勾选写入版权属性，但桌面端命名投稿设置的附加信息为空")
    _report(on_progress, 1, 3, "正在改名")
    version = "有弹幕" if danmu else "无弹幕"
    platform = str(platform or "").strip()
    name = path.stem
    date_match = re.search(r"(20\d{2}-\d{2}-\d{2})", name)
    date = date_match.group(1) if date_match else "0000-00-00"
    time_str = extract_time_str(name)
    if time_str == "00-00-00":
        time_str = _time.strftime("%H-%M-%S")
    final_title = str(title or "").strip() or extract_file_title(name)
    parts = [date, time_str, account, "+".join(chosen), version]
    if platform:
        parts.append(platform)
    cleaned = clean_special_chars(final_title)
    if cleaned:
        parts.append(cleaned)
    new_name = "_".join(parts) + path.suffix.lower()
    if any(character in new_name for character in '<>:"/\\|?*'):
        raise ValueError("新文件名包含非法字符，请检查账户/类型/标题")
    dst = path.with_name(new_name)
    renamed = dst.resolve() != path.resolve()
    if renamed:
        if dst.exists():
            raise ValueError(f"目标已存在：{new_name}")
        for attempt in range(6):
            try:
                path.rename(dst)
                break
            except PermissionError:
                if attempt == 5:
                    raise ValueError(
                        "视频仍被占用，改名未执行（可能有程序正在预览/播放"
                        "或同步该文件），请关闭后重试")
                _time.sleep(0.3)
    sidecars, skipped = [], []
    if renamed:
        try:
            sidecars, skipped = rebase_companions(str(path), str(dst))
        except Exception:
            sidecars, skipped = [], []
    copyright_result = {"requested": bool(copyright), "ok": True, "message": ""}
    if copyright:
        _report(on_progress, 2, 3, "正在写入版权标签")
        ok, message = video_meta.write_copyright(str(dst), copyright_text)
        copyright_result = {"requested": True, "ok": bool(ok),
                            "message": str(message or "")}
    _report(on_progress, 3, 3, "完成")
    message = "文件名已一致，无需改名" if not renamed else f"已改名为 {new_name}"
    if copyright:
        message += "；" + ("版权标签已写入" if copyright_result["ok"]
                          else f"版权写入失败：{copyright_result['message']}")
    return {"ok": True, "message": message, "new_name": new_name,
            "sidecars": len(sidecars or []), "skipped": len(skipped or []),
            "renamed": renamed, "copyright": copyright_result}


def list_rename_preview(limit: int = 200) -> dict:
    from toolbox.rename_engine import (extract_file_title, extract_time_str,
                                       is_standard_recording_name)
    from toolbox.utils import norm_platform_dir

    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("来源列表数量无效")
    root, scan = _recording_source_snapshot(load_convert_config_readonly(), VIDEO_EXTS)
    if root is None:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    items = []
    for source in scan["items"][:limit]:
        rel = source["path"]
        name = source["name"]
        platform = ""
        for part in Path(rel).parts[:-1]:
            platform = norm_platform_dir(part)
            if platform:
                break
        date_match = re.search(r"(20\d{2}-\d{2}-\d{2})", name)
        items.append({
            "path": rel,
            "name": name,
            "dir": source["dir"],
            "platform": platform,
            "date": date_match.group(1) if date_match else "",
            "time": extract_time_str(name),
            "title": extract_file_title(name),
            "standard": is_standard_recording_name(name),
        })
    return {"items": items, "total": scan["total"],
            "limited": scan["truncated"],
            "total_is_lower_bound": scan["truncated"],
            "excluded": scan["excluded"],
            "truncated": scan["truncated"] or scan["total"] > limit,
            "note": "只读文件列表，不会改名；选择账户 / 类型 / 弹幕后，"
                    "由服务器生成最终命名计划，确认后执行。"}


def calendar_days() -> dict:
    """有界观察日期目录；身份绑定、部分统计与跳过项均显式返回。"""
    from datetime import date
    from toolbox.date_folders import date_folder_value, folder_date_label

    skip = _calendar_skip_folders()
    scan = _calendar_scan_state()
    rows = []
    with _calendar_lock_root(scan) as (root, native, root_info):
        try:
            with os.scandir(root) as entries:
                while _calendar_can_scan(scan, scan["scanned_entries"],
                                         _CALENDAR_MAX_ROOT_ENTRIES,
                                         "root_entry_budget"):
                    if len(rows) >= _CALENDAR_MAX_DAYS:
                        _calendar_mark(scan, "day_count_budget", limited=True)
                        break
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    scan["scanned_entries"] += 1
                    scan["remaining"] -= 1
                    name = entry.name
                    prefix = date_folder_value(name)
                    if not prefix or name in skip:
                        continue
                    if not _calendar_component(name):
                        _calendar_mark(scan, "unsafe_entry", skipped=1)
                        continue
                    target = root / name
                    try:
                        observed = _calendar_observe(target)
                        if observed.st_file_attributes & 0x400:
                            _calendar_mark(scan, "reparse_entry", skipped=1)
                            continue
                        if not observed.st_file_attributes & 0x10:
                            continue
                        with _calendar_lock_entry(native, target, True,
                                                  observed, scan) as info:
                            brief = _folder_brief(target, native, scan)
                            handle = _calendar_make_handle(name, root_info, info)
                        raw_date = folder_date_label(prefix)
                        try:
                            date.fromisoformat(raw_date)
                            date_text, invalid = raw_date, False
                        except ValueError:
                            date_text, invalid = "", True
                        rows.append({"folder": name, "date": date_text,
                                     "date_prefix": raw_date,
                                     "invalid_date": invalid, "handle": handle,
                                     "files": brief["total"], "size": brief["size"],
                                     "limited": brief["limited"],
                                     "incomplete": brief["incomplete"],
                                     "files_is_lower_bound": brief["incomplete"],
                                     "size_is_lower_bound": brief["incomplete"],
                                     "scanned_entries": brief["scanned_entries"],
                                     "skipped": brief["skipped"],
                                     "errors": brief["errors"]})
                        if brief["incomplete"]:
                            _calendar_mark(scan, "day_scan_incomplete",
                                           limited=brief["limited"])
                            scan["skipped"] += brief["skipped"]
                    except (OSError, ValueError):
                        _calendar_mark(scan, "entry_unreadable_or_changed", skipped=1)
        except OSError:
            _calendar_mark(scan, "root_scan_failed")
        if _calendar_directory_changed(native, root_info):
            _calendar_mark(scan, "directory_changed")
    rows.sort(key=lambda row: row["folder"], reverse=True)
    result = {"days": rows, "total": len(rows),
              "note": "按日期文件夹浏览；数量和大小仅含已读取的直属普通文件。"
                      "扫描有预算，部分结果会明确标注；目录内容并非原子快照。",
              **_calendar_scan_flags(scan)}
    return _calendar_finish(result, "days")


def calendar_day_files(folder: str, limit: int = 500) -> dict:
    """通过概览返回的短期签名句柄读取同一工作根、同一日期目录。"""
    binding = _calendar_read_handle(folder)
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("文件数量必须是1至1000的整数")
    name = binding["n"]
    if name in _calendar_skip_folders():
        raise ValueError("日期目录设置已变化，请刷新日历")
    scan = _calendar_scan_state()
    with _calendar_lock_root(scan) as (root, native, root_info):
        if not _calendar_same_digest(binding["r"], _calendar_identity(root_info)):
            raise ValueError("工作目录已变化，请刷新日历")
        target = root / name
        try:
            observed = _calendar_observe(target)
            with _calendar_lock_entry(native, target, True, observed, scan) as info:
                if not _calendar_same_digest(binding["d"], _calendar_identity(info)):
                    raise ValueError("日期目录已变化，请刷新日历")
                result = _folder_brief(target, native, scan, limit)
        except (OSError, ValueError):
            raise ValueError("日期目录不可安全读取或已变化，请刷新日历") from None
    if scan["incomplete"]:
        result["incomplete"] = result["truncated"] = result["total_is_lower_bound"] = True
        result["limited"] = result["limited"] or scan["limited"]
        result["errors"] = list(dict.fromkeys(result["errors"] + scan["errors"]))[:16]
    result.pop("size")
    result["folder"] = name
    result["note"] = ("只列出已读取的直属普通文件；跳过链接和不可安全读取项。"
                      "扫描有预算，部分计数为下限；打开文件请在桌面端操作。")
    return _calendar_finish(result, "files")


_LAUNCHER_TTL = 120
_LAUNCHER_MAX_ITEMS = 128
_LAUNCHER_MAX_HANDLES = 256
_LAUNCHER_MAX_RECORD = 32 * 1024
_LAUNCHER_MAX_PAYLOAD = 2 * 1024 * 1024
_LAUNCHER_HANDLES: dict[str, tuple[float, bytes]] = {}
_LAUNCHER_HANDLE_BYTES = 0
_LAUNCHER_LOCK = threading.Lock()
_LAUNCHER_START_LOCK = threading.Lock()


def _launcher_config_snapshot() -> tuple[list, str]:
    """Only the existing configuration owner reads storage; never cache it all."""
    from toolbox.config_manager import load_launcher_items_readonly
    items = load_launcher_items_readonly()
    if type(items) is not list or len(items) > _LAUNCHER_MAX_ITEMS:
        raise ValueError("快捷项列表无效或超过128项，请在桌面端检查")
    for item in items:
        if (type(item) is not dict
                or set(item) - {"name", "path", "icon", "type", "linked"}):
            raise ValueError("快捷项配置格式不受支持，请在桌面端检查")
        for key, limit in (("name", 256), ("path", 4096),
                           ("icon", 4096), ("type", 16)):
            value = item.get(key, "")
            if (type(value) is not str or len(value) > limit
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError("快捷项字段类型、长度或字符不受支持")
        if ("linked" in item and type(item["linked"]) is not bool
                or item.get("type", "") not in ("", "app", "link")):
            raise ValueError("快捷项类型设置不受支持")
    try:
        payload = json.dumps(items, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
    except (UnicodeError, TypeError, ValueError):
        raise ValueError("快捷项配置编码不受支持") from None
    if len(payload) > 1024 * 1024:
        raise ValueError("快捷项列表超过1MiB，请在桌面端检查")
    return json.loads(payload), hashlib.sha256(payload).hexdigest()


def _launcher_prune(now: float) -> None:
    global _LAUNCHER_HANDLE_BYTES
    for handle, (expires, payload) in list(_LAUNCHER_HANDLES.items()):
        if expires <= now:
            _LAUNCHER_HANDLE_BYTES -= len(payload)
            del _LAUNCHER_HANDLES[handle]


def _launcher_issue(record: dict) -> str:
    global _LAUNCHER_HANDLE_BYTES
    payload = json.dumps(record, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    if len(payload) > _LAUNCHER_MAX_RECORD:
        raise ValueError("快捷项目标信息过长，未开放启动")
    with _LAUNCHER_LOCK:
        now = time.monotonic()
        _launcher_prune(now)
        while (_LAUNCHER_HANDLES and (len(_LAUNCHER_HANDLES) >= _LAUNCHER_MAX_HANDLES
                or _LAUNCHER_HANDLE_BYTES + len(payload) > _LAUNCHER_MAX_PAYLOAD)):
            old = next(iter(_LAUNCHER_HANDLES))
            _LAUNCHER_HANDLE_BYTES -= len(_LAUNCHER_HANDLES.pop(old)[1])
        for _ in range(8):
            handle = secrets.token_urlsafe(32)
            if handle not in _LAUNCHER_HANDLES:
                _LAUNCHER_HANDLES[handle] = (now + _LAUNCHER_TTL, payload)
                _LAUNCHER_HANDLE_BYTES += len(payload)
                return handle
    raise ValueError("无法生成启动确认，请刷新后重试")


def _launcher_claim(index, launch_handle) -> dict:
    global _LAUNCHER_HANDLE_BYTES
    if type(index) is not int or not 0 <= index < _LAUNCHER_MAX_ITEMS:
        raise ValueError("快捷项编号必须是有效整数")
    if (type(launch_handle) is not str
            or re.fullmatch(r"[A-Za-z0-9_-]{43}", launch_handle) is None):
        raise ValueError("缺少有效启动确认，请刷新后重新确认")
    with _LAUNCHER_LOCK:
        _launcher_prune(time.monotonic())
        entry = _LAUNCHER_HANDLES.pop(launch_handle, None)
        if entry is not None:
            _LAUNCHER_HANDLE_BYTES -= len(entry[1])
    if entry is None:
        raise ValueError("启动确认已失效或已使用，请核对主机状态后刷新")
    record = json.loads(entry[1])
    if record["index"] != index:
        raise ValueError("启动确认与快捷项不一致，请刷新后重新确认")
    return record


def _launcher_target_path(value: str) -> Path:
    if (type(value) is not str or not 0 < len(value) <= 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("快捷项目标路径无效")
    if os.name != "nt":
        raise ValueError("当前系统无法安全固定启动目标，请使用桌面端")
    win = PureWindowsPath(value)
    parts = value.replace("/", "\\").split("\\")
    if (not re.fullmatch(r"[A-Za-z]:", win.drive) or win.root != "\\"
            or len(win.parts) < 2 or len(win.parts) > 64
            or any(part in ("", ".", "..") or ":" in part
                   or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                   for part in parts[1:])):
        raise ValueError("仅支持本地绝对路径，不支持设备、共享、链接或特殊路径")
    return Path(str(win))


@contextmanager
def _launcher_locked_target(value: str, expected=None):
    """Pin every ancestor and the exact file until CreateProcess returns."""
    target = _launcher_target_path(value)
    handles, close = [], None
    try:
        import ctypes
        from ctypes import wintypes

        class FileInfo(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD),
                        ("created", wintypes.FILETIME),
                        ("accessed", wintypes.FILETIME),
                        ("written", wintypes.FILETIME),
                        ("volume", wintypes.DWORD),
                        ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
                        ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
        info_of = kernel.GetFileInformationByHandle
        info_of.argtypes, info_of.restype = [wintypes.HANDLE, ctypes.POINTER(FileInfo)], wintypes.BOOL
        final = kernel.GetFinalPathNameByHandleW
        final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        final.restype = wintypes.DWORD
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes, drive_type.restype = [wintypes.LPCWSTR], wintypes.UINT
        if drive_type(target.anchor) != 3:  # DRIVE_FIXED; no network/removable indirection.
            raise ValueError("仅支持本机固定磁盘中的程序")
        identities = []
        for part in [*reversed(target.parents), target]:
            is_file = part == target
            # READ_DATA / LIST_DIRECTORY + READ_ATTRIBUTES participate in share checks.
            # SHARE_READ (+WRITE for directories), never DELETE.
            handle = create(str(part), 0x81, 1 if is_file else 3, None, 3, 0x02200000, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ValueError("无法安全固定快捷项目标，请检查路径或占用后刷新")
            handles.append(handle)
            info = FileInfo()
            if not info_of(handle, ctypes.byref(info)):
                raise ValueError("无法安全核验快捷项目标身份")
            if (info.attributes & 0x400 or bool(info.attributes & 0x10) == is_file
                    or not (info.index_high or info.index_low)):
                raise ValueError("不支持链接、重解析点或无法核验身份的目标")
            buffer = ctypes.create_unicode_buffer(4097)
            length = final(handle, buffer, len(buffer), 0)
            actual = buffer.value
            if actual.startswith("\\\\?\\"):
                actual = actual[4:]
            if (not 0 < length < len(buffer)
                    or os.path.normcase(os.path.normpath(actual)) != os.path.normcase(str(part))):
                raise ValueError("快捷项目标路径已变化或包含别名，请刷新后检查")
            identity = [int(info.volume), int(info.index_high), int(info.index_low)]
            if is_file:
                if info.links != 1 or not (info.size_high or info.size_low):
                    raise ValueError("不支持空文件或硬链接快捷项")
                identity += [int(info.size_high), int(info.size_low),
                             int(info.created.dwHighDateTime), int(info.created.dwLowDateTime),
                             int(info.written.dwHighDateTime), int(info.written.dwLowDateTime)]
            identities.append(identity)
        if expected is not None and identities != expected:
            raise ValueError("快捷项目标身份已变化，请刷新后重新确认")
        yield identities
    except (OSError, AttributeError, ImportError):
        raise ValueError("当前环境无法安全固定启动目标，请使用桌面端") from None
    finally:
        if close is not None:
            for handle in reversed(handles):
                close(handle)


def launcher_overview() -> dict:
    """List existing shortcuts and issue bounded, one-use native-target confirmations."""
    from urllib.parse import urlsplit

    items, digest = _launcher_config_snapshot()
    with _LAUNCHER_LOCK:
        _launcher_prune(time.monotonic())
    rows = []
    for index, item in enumerate(items, 1):
        path = item.get("path", "")
        name = item.get("name") or f"软件{index}"
        is_link = path.lower().startswith(("http://", "https://"))
        row = {"index": index, "name": name, "type": "link" if is_link else "app",
               "exists": False, "url": "", "launchable": False,
               "launch_handle": "", "blocked_reason": ""}
        if is_link:
            try:
                url = urlsplit(path)
                if (not url.hostname or url.username is not None or url.password is not None
                        or path != path.strip()):
                    raise ValueError()
                _ = url.port
                row.update(exists=True, url=path)
            except ValueError:
                row["blocked_reason"] = "链接格式不受支持，请在桌面端检查"
        elif not path:
            row["blocked_reason"] = "尚未配置程序路径"
        else:
            try:
                with _launcher_locked_target(path) as identity:
                    row["exists"] = True
                    if PureWindowsPath(path).suffix.lower() not in (".exe", ".com"):
                        raise ValueError("Web端仅支持EXE/COM，批处理及文件关联请使用桌面端")
                    row["launch_handle"] = _launcher_issue(
                        {"index": index - 1, "config": digest, "name": name,
                         "path": path, "identity": identity})
                    row["launchable"] = True
            except ValueError as exc:
                row["blocked_reason"] = str(exc)
        rows.append(row)
    return {"items": rows, "total": len(rows),
            "note": "链接在浏览器新标签打开；软件仅支持Windows本机固定磁盘的EXE/COM。"
                    "启动确认120秒内单次有效，变更、占用或无法核验时拒绝，请刷新后重新确认。"}


def launcher_launch(index, launch_handle=None) -> dict:
    """Never launch by an unbound position, including direct non-HTTP calls."""
    record = _launcher_claim(index, launch_handle)
    _, digest = _launcher_config_snapshot()
    if digest != record["config"]:
        raise ValueError("快捷项配置已变化，请刷新后重新确认")
    _start_detached(record["path"], record["identity"], record["config"])
    return {"ok": True, "mode": "app", "name": record["name"],
            "message": f"已在运行WebUI的电脑上发出启动请求：{record['name']}"}


def _start_detached(path: str, identity, config_digest: str) -> None:
    if PureWindowsPath(path).suffix.lower() not in (".exe", ".com"):
        raise ValueError("Web端不执行批处理或系统文件关联，请使用桌面端")
    if not _LAUNCHER_START_LOCK.acquire(blocking=False):
        raise ValueError("另一个启动请求正在处理，请核对主机状态后刷新")
    try:
        with _launcher_locked_target(path, identity):
            _, current = _launcher_config_snapshot()
            if current != config_digest:
                raise ValueError("快捷项配置已变化，请刷新后重新确认")
            try:
                subprocess.Popen(
                    [path], executable=path, cwd=str(PureWindowsPath(path).parent),
                    shell=False, close_fds=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            except OSError:
                raise ValueError("启动请求失败，请先核对主机状态，再刷新重新确认") from None
    finally:
        _LAUNCHER_START_LOCK.release()


_CALENDAR_MAX_ROOT_ENTRIES = 4000
_CALENDAR_MAX_DAYS = 1000
_CALENDAR_MAX_DAY_ENTRIES = 10000
_CALENDAR_MAX_SCAN_ENTRIES = 20000
_CALENDAR_MAX_ANCESTORS = 64
_CALENDAR_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_CALENDAR_SCAN_SECONDS = 3.0
_CALENDAR_HANDLE_SECONDS = 600
_CALENDAR_HANDLE_KEY = secrets.token_bytes(32)
_CALENDAR_NATIVE = None
_CALENDAR_NATIVE_LOCK = threading.Lock()


def _calendar_component(name: str) -> bool:
    return (type(name) is str and 0 < len(name) <= 255
            and len(name.encode("utf-8", errors="surrogatepass")) <= 1024
            and name not in {".", ".."} and not name.endswith((" ", "."))
            and not any(ord(ch) < 32 or ch in '\\/:*?"<>|'
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
            and not re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name))


def _calendar_skip_folders() -> set[str]:
    # Keep the existing configuration owner; never read/copy its storage here.
    try:
        from toolbox.config_manager import get_rename_config
        items = get_rename_config().skip_subfolders
        if (type(items) not in (list, tuple) or len(items) > 2000
                or any(type(item) is not str or len(item) > 255 for item in items)):
            raise ValueError
        return set(items)
    except Exception:
        raise ValueError("无法核实日期目录排除设置，请在桌面端检查后刷新") from None


def _calendar_native():
    """Use native no-follow handles; missing safety APIs never fall back to paths."""
    global _CALENDAR_NATIVE
    if os.name != "nt":
        raise ValueError("当前主机缺少日历安全读取能力，请在桌面端查看")
    with _CALENDAR_NATIVE_LOCK:
        if _CALENDAR_NATIVE is not None:
            return _CALENDAR_NATIVE
        try:
            import ctypes
            from ctypes import wintypes

            class FileInfo(ctypes.Structure):
                _fields_ = [("attributes", wintypes.DWORD),
                            ("created", wintypes.FILETIME),
                            ("accessed", wintypes.FILETIME),
                            ("modified", wintypes.FILETIME),
                            ("volume", wintypes.DWORD),
                            ("size_high", wintypes.DWORD),
                            ("size_low", wintypes.DWORD),
                            ("links", wintypes.DWORD),
                            ("index_high", wintypes.DWORD),
                            ("index_low", wintypes.DWORD)]

            class FileId(ctypes.Structure):
                _fields_ = [("volume", ctypes.c_ulonglong),
                            ("identifier", ctypes.c_ubyte * 16)]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                          wintypes.DWORD, ctypes.c_void_p,
                                          wintypes.DWORD, wintypes.DWORD,
                                          wintypes.HANDLE]
            kernel.CreateFileW.restype = wintypes.HANDLE
            kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE,
                                                          ctypes.POINTER(FileInfo)]
            kernel.GetFileInformationByHandle.restype = wintypes.BOOL
            kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE,
                                                            ctypes.c_int,
                                                            ctypes.c_void_p,
                                                            wintypes.DWORD]
            kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
            kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE,
                                                        wintypes.LPWSTR,
                                                        wintypes.DWORD,
                                                        wintypes.DWORD]
            kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            _CALENDAR_NATIVE = (ctypes, kernel, FileInfo, FileId)
            return _CALENDAR_NATIVE
        except Exception:
            raise ValueError("当前主机缺少日历安全读取能力，请在桌面端查看") from None


def _calendar_handle_info(native, handle) -> dict:
    ctypes, kernel, FileInfo, FileId = native
    info, identity = FileInfo(), FileId()
    if (not kernel.GetFileInformationByHandle(handle, ctypes.byref(info))
            or not kernel.GetFileInformationByHandleEx(
                handle, 18, ctypes.byref(identity), ctypes.sizeof(identity))):
        raise ValueError("无法核实日历目录或文件身份")
    path_buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetFinalPathNameByHandleW(handle, path_buffer, 32768, 0)
    if not 0 < length < 32768:
        raise ValueError("无法核实日历目录或文件边界")
    final = path_buffer.value
    if not re.match(r"^\\\\\?\\[A-Za-z]:\\", final):
        raise ValueError("日历只支持可核实的本机磁盘目录")
    return {"attributes": int(info.attributes),
            "volume": int(identity.volume),
            "legacy_volume": int(info.volume), "links": int(info.links),
            "id": bytes(identity.identifier).hex(),
            "path": os.path.normcase(os.path.normpath(final[4:])),
            "size": (int(info.size_high) << 32) | int(info.size_low),
            "modified": ((int(info.modified.dwHighDateTime) << 32)
                         | int(info.modified.dwLowDateTime))}


def _calendar_observe(path: Path):
    # DirEntry.stat on Windows may not contain the full file ID.
    return os.stat(path, follow_symlinks=False)


@contextmanager
def _calendar_lock_entry(native, path: Path, directory: bool, observed=None, scan=None):
    ctypes, kernel, _, _ = native
    if scan is not None and time.monotonic() >= scan["deadline"]:
        raise ValueError("日历安全路径核验超过时间预算，请稍后刷新")
    handle = kernel.CreateFileW(str(path), 0x81, 0x1, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ValueError("目录或文件正被修改，无法安全读取")
    try:
        info = _calendar_handle_info(native, handle)
        expected_path = os.path.normcase(os.path.normpath(str(path)))
        if (info["attributes"] & 0x400
                or bool(info["attributes"] & 0x10) != directory
                or (not directory and info["links"] != 1)
                or info["path"] != expected_path):
            raise ValueError("目录或文件边界已变化")
        if observed is not None:
            if (int(observed.st_ino) != int.from_bytes(bytes.fromhex(info["id"]), "little")
                    or int(observed.st_dev) & 0xFFFFFFFF != info["legacy_volume"]
                    or observed.st_file_attributes & 0x400):
                raise ValueError("目录或文件身份已变化")
        info["handle"] = handle
        yield info
        # Re-open while the first handle is held, so path and native identity
        # cannot silently drift between observation and response construction.
        # Once the cooperative deadline expires, retain the original no-delete
        # handle and verify it directly. Cleanup is still bounded by 64 ancestors;
        # no safety validation or handle release is skipped to meet a timer.
        if scan is not None and time.monotonic() >= scan["deadline"]:
            _calendar_mark(scan, "time_budget", limited=True)
            current = _calendar_handle_info(native, handle)
            if (current["attributes"] & 0x400
                    or bool(current["attributes"] & 0x10) != directory
                    or (not directory and current["links"] != 1)
                    or (current["path"], current["volume"], current["id"])
                    != (info["path"], info["volume"], info["id"])):
                raise ValueError("目录或文件身份已变化")
            return
        probe = kernel.CreateFileW(str(path), 0x81, 0x1, None, 3, 0x02200000, None)
        if probe == ctypes.c_void_p(-1).value:
            raise ValueError("目录或文件身份已变化")
        try:
            current = _calendar_handle_info(native, probe)
            if (current["attributes"] & 0x400
                    or bool(current["attributes"] & 0x10) != directory
                    or (not directory and current["links"] != 1)
                    or (current["path"], current["volume"], current["id"])
                    != (info["path"], info["volume"], info["id"])):
                raise ValueError("目录或文件身份已变化")
        finally:
            kernel.CloseHandle(probe)
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _calendar_lock_root(scan=None):
    from contextlib import ExitStack

    # Keep configuration ownership, but validate lexically before any is_dir/stat
    # could follow a configured UNC/device/reparse path. Shared _work_root is untouched.
    try:
        cfg = load_convert_config()
    except Exception:
        raise ValueError("无法读取工作目录设置，请在桌面端检查") from None
    text = cfg.get("work_dir", "") if type(cfg) is dict else None
    if type(text) is not str:
        raise ValueError("工作目录配置格式无效，请在桌面端检查")
    text = text.strip()
    if not text:
        raise ValueError("尚未设置工作目录，请先在桌面端全局设置中配置")
    if (len(text) > 32000 or not re.match(r"^[A-Za-z]:[\\/]", text)
            or any(not _calendar_component(part)
                   for part in re.split(r"[\\/]", text[3:]) if part)
            or any(part in {".", ".."} for part in re.split(r"[\\/]", text[3:]))):
        raise ValueError("工作目录必须是可核实的本机绝对路径")
    root = Path(os.path.normpath(text))
    if len(root.parts) > _CALENDAR_MAX_ANCESTORS:
        raise ValueError("工作目录层级超过日历安全读取上限")
    scan = scan if scan is not None else _calendar_scan_state()
    native = _calendar_native()
    try:
        with ExitStack() as stack:
            current = Path(root.anchor)
            info = stack.enter_context(_calendar_lock_entry(
                native, current, True, _calendar_observe(current), scan))
            for component in root.parts[1:]:
                if time.monotonic() >= scan["deadline"]:
                    raise ValueError("日历安全路径核验超过时间预算")
                current = current / component
                info = stack.enter_context(_calendar_lock_entry(
                    native, current, True, _calendar_observe(current), scan))
            yield root, native, info
    except (OSError, ValueError):
        raise ValueError("工作目录不可安全读取或已变化，请检查后刷新日历") from None


def _calendar_identity(info: dict) -> str:
    data = json.dumps([info["path"], info["volume"], info["id"]],
                      ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _calendar_same_digest(left: str, right: str) -> bool:
    import hmac
    return hmac.compare_digest(left, right)


def _calendar_make_handle(name: str, root_info: dict, info: dict) -> str:
    import base64
    import hmac

    payload = json.dumps({"v": 1, "n": name, "r": _calendar_identity(root_info),
                          "d": _calendar_identity(info),
                          "e": int(time.time()) + _CALENDAR_HANDLE_SECONDS},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > 1400:
        raise ValueError("日期目录名过长")
    body = base64.urlsafe_b64encode(payload).rstrip(b"=")
    signature = base64.urlsafe_b64encode(hmac.digest(
        _CALENDAR_HANDLE_KEY, body, "sha256")).rstrip(b"=")
    return (body + b"." + signature).decode("ascii")


def _calendar_read_handle(value: str) -> dict:
    import base64
    import hmac
    from toolbox.date_folders import is_date_folder

    try:
        if (type(value) is not str or len(value) > 2048
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}", value)):
            raise ValueError
        body, signature = value.encode("ascii").split(b".")
        expected = base64.urlsafe_b64encode(hmac.digest(
            _CALENDAR_HANDLE_KEY, body, "sha256")).rstrip(b"=")
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        raw = base64.b64decode(body + b"=" * (-len(body) % 4), altchars=b"-_", validate=True)
        if len(raw) > 1400:
            raise ValueError
        payload = json.loads(raw.decode("utf-8"))
        if (type(payload) is not dict or set(payload) != {"v", "n", "r", "d", "e"}
                or type(payload["v"]) is not int or payload["v"] != 1
                or not _calendar_component(payload["n"])
                or not is_date_folder(payload["n"])
                or any(type(payload[key]) is not str
                       or not re.fullmatch(r"[a-f0-9]{64}", payload[key]) for key in ("r", "d"))
                or type(payload["e"]) is not int
                or not int(time.time()) < payload["e"] <= int(time.time()) + _CALENDAR_HANDLE_SECONDS):
            raise ValueError
        return payload
    except Exception:
        raise ValueError("日期目录选择已失效，请刷新日历") from None


def _calendar_scan_state() -> dict:
    return {"deadline": time.monotonic() + _CALENDAR_SCAN_SECONDS,
            "remaining": _CALENDAR_MAX_SCAN_ENTRIES,
            "scanned_entries": 0, "skipped": 0, "limited": False,
            "incomplete": False, "errors": []}


def _calendar_mark(scan: dict, reason: str, *, limited=False, skipped=0):
    scan["incomplete"] = True
    scan["limited"] = scan["limited"] or limited
    scan["skipped"] += skipped
    if reason not in scan["errors"] and len(scan["errors"]) < 16:
        scan["errors"].append(reason)


def _calendar_can_scan(scan: dict, count: int, maximum: int, reason: str) -> bool:
    if time.monotonic() >= scan["deadline"]:
        _calendar_mark(scan, "time_budget", limited=True)
        return False
    if scan["remaining"] <= 0:
        _calendar_mark(scan, "scan_entry_budget", limited=True)
        return False
    if count >= maximum:
        _calendar_mark(scan, reason, limited=True)
        return False
    return True


def _calendar_scan_flags(scan: dict) -> dict:
    return {key: scan[key] for key in ("limited", "incomplete", "scanned_entries",
                                       "skipped", "errors")} | {
        "truncated": scan["incomplete"],
        "total_is_lower_bound": scan["incomplete"]}


def _calendar_directory_changed(native, info: dict) -> bool:
    return _calendar_handle_info(native, info["handle"])["modified"] != info["modified"]


def _folder_brief(folder: Path, native, budget: dict, limit: int = 0) -> dict:
    """Calendar-only bounded, nonrecursive observation with held directory parent."""
    scan = _calendar_scan_state()
    scan["deadline"] = budget["deadline"]
    total = size = 0
    files = []
    with _calendar_lock_entry(native, folder, True, _calendar_observe(folder), scan) as directory:
        try:
            with os.scandir(folder) as entries:
                while True:
                    scan["remaining"] = budget["remaining"]
                    if not _calendar_can_scan(scan, scan["scanned_entries"],
                                               _CALENDAR_MAX_DAY_ENTRIES,
                                               "day_entry_budget"):
                        break
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    scan["scanned_entries"] += 1
                    budget["remaining"] -= 1
                    if not _calendar_component(entry.name):
                        _calendar_mark(scan, "unsafe_entry", skipped=1)
                        continue
                    path = folder / entry.name
                    try:
                        observed = _calendar_observe(path)
                        if observed.st_file_attributes & 0x400:
                            _calendar_mark(scan, "reparse_entry", skipped=1)
                            continue
                        if observed.st_file_attributes & 0x10:
                            continue
                        with _calendar_lock_entry(native, path, False, observed, scan) as info:
                            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(
                                info["modified"] / 10000000 - 11644473600))
                            item = {"name": entry.name, "size": info["size"], "mtime": stamp}
                        total += 1
                        size += info["size"]
                        if limit:
                            files.append(item)
                            files.sort(key=lambda row: row["name"])
                            if len(files) > limit:
                                files.pop()
                    except (OSError, ValueError, OverflowError):
                        _calendar_mark(scan, "entry_unreadable_or_changed", skipped=1)
        except OSError:
            _calendar_mark(scan, "day_scan_failed")
        if _calendar_directory_changed(native, directory):
            _calendar_mark(scan, "directory_changed")
    result = {"files": files, "total": total, "size": size,
              **_calendar_scan_flags(scan)}
    result["truncated"] = scan["incomplete"] or (bool(limit) and total > len(files))
    return result


def _calendar_finish(result: dict, collection: str) -> dict:
    # Bound the exact complete DTO before server privacy cleaning/enveloping;
    # the HTTP layer retains its separate final response-size guard.
    def encoded_size():
        return len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8"))

    if encoded_size() <= _CALENDAR_MAX_RESPONSE_BYTES:
        return result
    items = result[collection]
    result["limited"] = result["incomplete"] = result["truncated"] = True
    if "response_size_budget" not in result["errors"]:
        result["errors"] = (result["errors"] + ["response_size_budget"])[-16:]
    if collection == "days":
        result["total_is_lower_bound"] = True
    low, high, best = 0, len(items), -1
    while low <= high:
        middle = (low + high) // 2
        result[collection] = items[:middle]
        if collection == "days":
            result["total"] = middle
        if encoded_size() <= _CALENDAR_MAX_RESPONSE_BYTES:
            best, low = middle, middle + 1
        else:
            high = middle - 1
    if best < 0:
        raise ValueError("日历响应超过安全大小限制")
    result[collection] = items[:best]
    if collection == "days":
        result["total"] = best
    if encoded_size() > _CALENDAR_MAX_RESPONSE_BYTES:
        raise ValueError("日历响应超过安全大小限制")
    return result


# ==================== 文件迁移（复用桌面合并语义，独立实现） ====================

_MAX_MIGRATE_FOLDERS = 200
_MIGRATE_BINDING_TTL = 600.0
_MIGRATE_RUN_SECONDS = 3600.0
_MIGRATE_COPY_CHUNK = 1024 * 1024
_MIGRATE_BINDINGS = {}
_MIGRATE_BINDINGS_LOCK = threading.Lock()
_MIGRATE_ERROR_MESSAGES = {
    "unsafe_entry": "源或目标路径无法安全核验",
    "directory_changed": "目录在执行期间发生变化，已停止",
    "entry_unreadable_or_changed": "文件在执行期间不可读或已变化",
    "target_type_conflict": "目标项目类型冲突，已跳过",
    "target_changed": "目标在写入期间发生变化，已停止",
    "write_failed": "写入失败，结果未通过核对",
    "postcheck_failed": "写后核对失败，结果未计入成功",
    "delete_failed": "源文件删除未通过安全核对",
    "cleanup_failed": "源目录清理未完成",
    "config_changed": "目录配置在确认后发生变化，请刷新预检",
    "preflight_expired": "迁移预检已过期，请刷新后重新确认",
    "time_budget": "迁移超过执行时间预算，已停止",
}


def migrate_overview() -> dict:
    """迁移概览：工作目录、目标目录与模式说明。"""
    cfg = load_convert_config()
    root = _work_root()
    target = str(cfg.get("migrate_target_dir") or "").strip()
    return {
        "has_work_dir": root is not None,
        "work_dir": root.name if root else "",
        "target_dir": Path(target).name if target else "",
        "has_target_dir": bool(target) and Path(target).is_dir(),
        "note": ("复制保留源文件，剪切移动并在迁移后清理空目录；"
                 "同名文件跳过并计入重复，不覆盖目标。"
                 "目标目录可在「全局设置 → 目录设置」里修改。"),
    }


def migrate_scan() -> dict:
    """只读、有界地观察目录与同路径冲突；返回值不是迁移执行计划。"""
    from contextlib import ExitStack
    from toolbox.date_folders import is_date_folder

    scan = {"deadline": time.monotonic() + _MIGRATE_SCAN_SECONDS,
            "scanned_entries": 0, "skipped": 0, "errors": [],
            "scan_complete": True, "folders_complete": True,
            "conflicts_complete": True, "conflicts_total": 0,
            "conflicts_truncated": False, "limited": False,
            "source_ready": False, "target_ready": False,
            "source_label": "", "target_label": "",
            "binding_root": None, "binding_target": None,
            "binding_config": None, "binding_folders": {}}
    result = {"folders": [], "total": 0, "today": today_str(), "conflicts": [],
              "note": "预检只读取目录与元数据；同路径冲突不表示内容相同，观察结果不能作为执行计划。"}
    try:
        native = _migrate_native()
        with ExitStack() as stack:
            cfg, config_snapshot = stack.enter_context(_migrate_config_snapshot(native, scan))
            try:
                root = _migrate_path(cfg[0])
                root_info = stack.enter_context(_migrate_lock_chain(native, root, scan))
                scan.update(source_ready=True, source_label=root.name or root.drive)
                scan["binding_root"] = _migrate_binding_identity(root_info)
            except (OSError, ValueError):
                _migrate_mark(scan, "source_unavailable")
                root = None
            try:
                target = _migrate_path(cfg[1])
                target_info = stack.enter_context(_migrate_lock_chain(native, target, scan))
                if (root is not None and root_info["volume"] == target_info["volume"]
                        and os.path.commonpath([root_info["native_path"], target_info["native_path"]]) in (
                        root_info["native_path"], target_info["native_path"])):
                    _migrate_mark(scan, "nested_roots")
                    target = None
                else:
                    scan.update(target_ready=True, target_label=target.name or target.drive)
                    scan["binding_target"] = _migrate_binding_identity(target_info)
            except (OSError, ValueError):
                _migrate_mark(scan, "target_unavailable")
                target = None
            if root is not None:
                try:
                    entries = _migrate_entries(native, root_info, scan)
                    root_count = 0
                    while _migrate_budget(scan, root_count, _MIGRATE_MAX_ROOT_ENTRIES,
                                          "root_entry_budget"):
                        try:
                            entry = next(entries)
                        except StopIteration:
                            break
                        root_count += 1
                        scan["scanned_entries"] += 1
                        name = entry["name"]
                        if not is_date_folder(name):
                            continue
                        if len(result["folders"]) >= _MAX_MIGRATE_FOLDERS:
                            _migrate_mark(scan, "folder_budget", limited=True)
                            scan["folders_complete"] = False
                            break
                        scan["binding_folders"][name] = dict(entry)
                        row = {"folder": name, "date": _folder_date_text(name),
                               "files": 0, "size": 0, "is_today": name[:8] == result["today"],
                               "stats_complete": True, "conflicts": 0,
                               "conflicts_complete": target is not None}
                        if _migrate_visit(native, root / name,
                                          target / name if target is not None else None,
                                          (), row, scan, result["conflicts"], top=True,
                                          source_parent=root_info, target_parent=target_info if target is not None else None,
                                          expected=entry):
                            result["folders"].append(row)
                    else:
                        scan["folders_complete"] = False
                    if _migrate_info(native, root_info["handle"])["modified"] != root_info["modified"]:
                        _migrate_mark(scan, "directory_changed")
                        scan["folders_complete"] = False
                except (OSError, ValueError):
                    _migrate_mark(scan, "entry_unreadable_or_changed")
                    scan["folders_complete"] = False
            else:
                scan["folders_complete"] = False
        # Recheck only through the same safe owner context. The legacy locator
        # follows paths and is never called by this preflight.
        from toolbox.config_manager import open_config_readonly_snapshot
        with open_config_readonly_snapshot(
                lambda directory, **kwargs: _migrate_owner_probe(native, scan, directory, **kwargs)) as current:
            if (os.path.normcase(str(current[1])) != os.path.normcase(str(config_snapshot["path"]))
                    or any(current[0][key] != value for key, value in config_snapshot["identity"].items())):
                _migrate_mark(scan, "config_changed")
            else:
                scan["binding_config"] = {
                    "path": config_snapshot["path"],
                    "identity": dict(config_snapshot["identity"]),
                    "values": {"source": cfg[0], "target": cfg[1]},
                }
    except (OSError, ValueError) as exc:
        reason = str(exc)
        _migrate_mark(scan, reason if reason in {"native_unavailable", "config_invalid",
                                               "config_unavailable", "unsafe_config_path"}
                      else "entry_unreadable_or_changed")
        scan["folders_complete"] = False
    result["folders"].sort(key=lambda row: row["folder"])
    result["conflicts"].sort(key=lambda row: (row["folder"], row["name"]))
    result["total"] = len(result["folders"])
    return _migrate_finish(result, scan)


# Migration-only read boundary. No helpers below are used by the existing run,
# other toolbox cores, configuration owner, or calendar; no executable handles
# or paths are exposed in the observation DTO.
_MIGRATE_SCAN_SECONDS = 4.0
_MIGRATE_MAX_ROOT_ENTRIES = 4000
_MIGRATE_MAX_SCAN_ENTRIES = 20000
_MIGRATE_MAX_DEPTH = 32
_MIGRATE_MAX_ANCESTORS = 64
_MIGRATE_MAX_CONFLICTS = 500
_MIGRATE_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MIGRATE_MAX_CONFIG_BYTES = 2 * 1024 * 1024


def _migrate_component(name: str) -> bool:
    return (type(name) is str and 0 < len(name) <= 255
            and len(name.encode("utf-8", errors="surrogatepass")) <= 1024
            and name not in {".", ".."} and not name.endswith((" ", "."))
            and not any(ord(ch) < 32 or ch in '\\/:*?"<>|'
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
            and not re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name))


def _migrate_path(text) -> Path:
    if (type(text) is not str or not text.strip() or len(text) > 32000
            or not re.match(r"^[A-Za-z]:[\\/]", text.strip())):
        raise ValueError("unsafe_entry")
    text = text.strip()
    if any(not _migrate_component(part) for part in re.split(r"[\\/]", text[3:]) if part):
        raise ValueError("unsafe_entry")
    path = Path(os.path.normpath(text))
    if len(path.parts) > _MIGRATE_MAX_ANCESTORS:
        raise ValueError("depth_budget")
    return path


def _migrate_native():
    if os.name != "nt":
        raise ValueError("native_unavailable")
    try:
        import ctypes
        from ctypes import wintypes

        class Info(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("created", wintypes.FILETIME),
                        ("accessed", wintypes.FILETIME), ("modified", wintypes.FILETIME),
                        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

        class Identity(ctypes.Structure):
            _fields_ = [("volume", ctypes.c_ulonglong), ("identifier", ctypes.c_ubyte * 16)]

        class Basic(ctypes.Structure):
            _fields_ = [("created", ctypes.c_longlong), ("accessed", ctypes.c_longlong),
                        ("modified", ctypes.c_longlong), ("changed", ctypes.c_longlong),
                        ("attributes", wintypes.DWORD)]

        class Unicode(ctypes.Structure):
            _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT),
                        ("buffer", wintypes.LPWSTR)]

        class Attributes(ctypes.Structure):
            _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE),
                        ("name", ctypes.POINTER(Unicode)), ("attributes", wintypes.ULONG),
                        ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]

        class Status(ctypes.Union):
            _fields_ = [("code", wintypes.LONG), ("pointer", ctypes.c_void_p)]

        class IoStatus(ctypes.Structure):
            _fields_ = [("status", Status), ("information", ctypes.c_size_t)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = (
            ("GetFileInformationByHandle", [wintypes.HANDLE, ctypes.POINTER(Info)], wintypes.BOOL),
            ("GetFileInformationByHandleEx", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                              wintypes.DWORD], wintypes.BOOL),
            ("GetFinalPathNameByHandleW", [wintypes.HANDLE, wintypes.LPWSTR,
                                          wintypes.DWORD, wintypes.DWORD], wintypes.DWORD),
            ("GetFileType", [wintypes.HANDLE], wintypes.DWORD),
            ("QueryDosDeviceW", [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD], wintypes.DWORD),
            ("GetVolumeInformationByHandleW", [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                                                ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                                ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
                                                wintypes.DWORD], wintypes.BOOL),
            ("ReadFile", [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL))
        for name, arguments, restype in signatures:
            function = getattr(kernel, name)
            function.argtypes, function.restype = arguments, restype
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        ntdll.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                                     ctypes.POINTER(Attributes), ctypes.POINTER(IoStatus),
                                     ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                     wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        ntdll.NtCreateFile.restype = wintypes.LONG
        ntdll.NtQueryInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(IoStatus),
                                                ctypes.c_void_p, wintypes.ULONG, ctypes.c_int]
        ntdll.NtQueryInformationFile.restype = wintypes.LONG
        return ctypes, kernel, Info, Identity, wintypes, ntdll, Unicode, Attributes, IoStatus, Basic
    except Exception:
        raise ValueError("native_unavailable") from None


def _migrate_info(native, handle) -> dict:
    ctypes, kernel, Info, Identity, _ = native[:5]
    info, identity, basic = Info(), Identity(), native[9]()
    if (kernel.GetFileType(handle) != 1
            or not kernel.GetFileInformationByHandle(handle, ctypes.byref(info))
            or not kernel.GetFileInformationByHandleEx(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity))
            or not kernel.GetFileInformationByHandleEx(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic))):
        raise ValueError("entry_unreadable_or_changed")
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetFinalPathNameByHandleW(handle, buffer, 32768, 0)
    if not 0 < length < 32768 or not re.match(r"^\\\\\?\\[A-Za-z]:\\", buffer.value):
        raise ValueError("unsafe_entry")
    dos_path = os.path.normcase(os.path.normpath(buffer.value[4:]))
    length = kernel.GetFinalPathNameByHandleW(handle, buffer, 32768, 2)
    if not 0 < length < 32768 or not re.match(r"^\\Device\\HarddiskVolume[1-9][0-9]*\\", buffer.value):
        raise ValueError("unsafe_entry")
    return {"path": dos_path, "native_path": os.path.normcase(os.path.normpath(buffer.value)),
            "volume": int(identity.volume), "id": bytes(identity.identifier).hex(),
            "attributes": int(info.attributes), "links": int(info.links),
            "type": "directory" if info.attributes & 0x10 else "file",
            "size": (int(info.size_high) << 32) | int(info.size_low),
            "created": int(basic.created), "changed": int(basic.changed),
            "modified": (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)}


def _migrate_volume(native, anchor):
    ctypes, kernel = native[:2]
    buffer = ctypes.create_unicode_buffer(1024)
    count = kernel.QueryDosDeviceW(anchor[:2], buffer, 1024)
    names = buffer[:count].split("\0") if 0 < count <= 1024 else []
    names = [name for name in names if name]
    if len(names) != 1 or not re.fullmatch(r"\\Device\\HarddiskVolume[1-9][0-9]*", names[0]):
        raise ValueError("unsafe_entry")
    return {"drive": os.path.normcase(anchor), "device": os.path.normcase(names[0])}


@contextmanager
def _migrate_lock(native, path: Path, scan: dict, *, directory=None, read=False,
                  parent=None, volume=None, permission=0, expected=None, share=1):
    ctypes, kernel = native[:2]
    ntdll, Unicode, Attributes, IoStatus = native[5:9]
    if time.monotonic() >= scan["deadline"]:
        _migrate_mark(scan, "time_budget", limited=True)
        raise ValueError("time_budget")
    if parent is None:
        if path != Path(path.anchor):
            raise ValueError("unsafe_entry")
        volume = volume or _migrate_volume(native, path.anchor)
        name = volume["device"] + "\\"
        expected_native = os.path.normcase(os.path.normpath(name))
        parent_handle = None
    else:
        if not _migrate_component(path.name):
            raise ValueError("unsafe_entry")
        name = path.name
        volume = parent["mapping"]
        expected_native = os.path.normcase(os.path.normpath(parent["native_path"] + "\\" + name))
        parent_handle = parent["handle"]
    encoded = name.encode("utf-16-le")
    if not encoded or len(encoded) > 65532:
        raise ValueError("unsafe_entry")
    buffer = ctypes.create_unicode_buffer(name)
    unicode = Unicode(len(encoded), len(encoded) + 2, ctypes.cast(buffer, native[4].LPWSTR))
    attributes = Attributes(ctypes.sizeof(Attributes), parent_handle, ctypes.pointer(unicode),
                            0x1040, None, None)  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
    io = IoStatus()
    opened = native[4].HANDLE()
    options = 0x20 | (1 if directory is True else 0x40 if directory is False else 0)
    status = int(ntdll.NtCreateFile(ctypes.byref(opened), 0x100081 | permission,
                                   ctypes.byref(attributes), ctypes.byref(io), None,
                                   0, share, 1, options, None, 0)) & 0xFFFFFFFF
    handle = opened.value
    if status != 0 or io.status.code != 0 or io.information != 1 or handle in (None, 0, ctypes.c_void_p(-1).value):
        if handle not in (None, 0, ctypes.c_void_p(-1).value) and not kernel.CloseHandle(handle):
            raise ValueError("entry_unreadable_or_changed")
        if status in (0xC000000F, 0xC0000034, 0xC000003A):
            raise FileNotFoundError
        if status == 0xC0000022:
            raise PermissionError(5, "entry_unreadable_or_changed")
        raise ValueError("entry_unreadable_or_changed")
    try:
        info = _migrate_info(native, handle)
        if (info["attributes"] & 0x400 or (info["type"] == "file" and info["links"] != 1)
                or info["native_path"] != expected_native
                or info["path"] != os.path.normcase(os.path.normpath(str(path)))
                or (parent is not None and info["volume"] != parent["volume"])
                or (directory is not None and (info["type"] == "directory") != directory)):
            raise ValueError("unsafe_entry")
        if expected is not None:
            # NTFS directory index EOF is not the directory size returned by
            # GetFileInformationByHandle. Only files have comparable sizes.
            keys = ("id", "attributes", "created", "modified", "changed")
            if info["type"] == "file":
                keys += ("size",)
            if any(info[key] != expected[key] for key in keys):
                raise ValueError("entry_unreadable_or_changed")
        if parent is None:
            filesystem = ctypes.create_unicode_buffer(32)
            serial, maximum, flags = native[4].DWORD(), native[4].DWORD(), native[4].DWORD()
            if (not kernel.GetVolumeInformationByHandleW(handle, None, 0, ctypes.byref(serial),
                    ctypes.byref(maximum), ctypes.byref(flags), filesystem, 32)
                    or filesystem.value != "NTFS" or _migrate_volume(native, path.anchor) != volume):
                raise ValueError("unsafe_entry")
        info["handle"] = handle
        info["mapping"] = volume
        if permission & 0x02000000:  # MAXIMUM_ALLOWED: query only, never write.
            access, query = native[4].DWORD(), IoStatus()
            if (ntdll.NtQueryInformationFile(handle, ctypes.byref(query), ctypes.byref(access),
                                             ctypes.sizeof(access), 8) != 0
                    or query.status.code != 0 or query.information != ctypes.sizeof(access)
                    or access.value & 0x100081 != 0x100081):
                raise ValueError("entry_unreadable_or_changed")
            info["access"] = int(access.value)
        yield info
        current = _migrate_info(native, handle)
        if any(current[key] != info[key] for key in ("path", "native_path", "volume", "id", "attributes", "links",
                                                     "created", "changed", "modified", "size")):
            raise ValueError("directory_changed" if info["type"] == "directory" else "entry_unreadable_or_changed")
        if parent is None and _migrate_volume(native, path.anchor) != volume:
            raise ValueError("entry_unreadable_or_changed")
    finally:
        if not kernel.CloseHandle(handle):
            raise ValueError("entry_unreadable_or_changed")


@contextmanager
def _migrate_lock_chain(native, path: Path, scan: dict, *, file=False, permission=0):
    from contextlib import ExitStack

    volume = _migrate_volume(native, path.anchor)
    with ExitStack() as stack:
        current = Path(path.anchor)
        info = stack.enter_context(_migrate_lock(native, current, scan, directory=True, volume=volume))
        for index, component in enumerate(path.parts[1:], 1):
            current = current / component
            leaf = file and index == len(path.parts) - 1
            final = index == len(path.parts) - 1
            info = stack.enter_context(_migrate_lock(native, current, scan, parent=info,
                                                     directory=not leaf, read=leaf,
                                                     permission=permission if final else 0))
        yield info


@contextmanager
def _migrate_owner_probe(native, scan, directory, *, require_writable):
    from contextlib import ExitStack

    try:
        directory = _migrate_path(str(directory))
    except (OSError, ValueError):
        raise ValueError("unsafe_config_path") from None
    with ExitStack() as stack:
        parent = stack.enter_context(_migrate_lock_chain(native, directory.parent, scan))
        folder = stack.enter_context(_migrate_lock(native, directory, scan, parent=parent,
                                                  directory=True,
                                                  permission=0x02000000 if require_writable else 0,
                                                  share=3))
        if require_writable and not folder["access"] & 2:
            # The OS reports the rights granted to this same held object.
            # Opening/query errors never become a fallback decision.
            yield None
            return
        path = directory / "config.json"
        info = stack.enter_context(_migrate_lock(native, path, scan, parent=folder,
                                                 directory=False, read=True))
        yield info, path


def _migrate_entries(native, directory, scan):
    """Enumerate the verified directory handle; never re-open its DOS path."""
    import struct

    ctypes, kernel = native[:2]
    first = True
    returned = 0
    seen = set()
    while True:
        if not _migrate_budget(scan):
            raise ValueError("entry_unreadable_or_changed")
        buffer = ctypes.create_string_buffer(65536)
        if not kernel.GetFileInformationByHandleEx(directory["handle"], 20 if first else 19,
                                                   buffer, len(buffer)):
            if ctypes.get_last_error() == 18:  # ERROR_NO_MORE_FILES
                return
            raise ValueError("entry_unreadable_or_changed")
        first = False
        offset = 0
        while True:
            returned += 1
            if returned > _MIGRATE_MAX_SCAN_ENTRIES + 2 or time.monotonic() >= scan["deadline"]:
                _migrate_mark(scan, "scan_entry_budget" if returned > _MIGRATE_MAX_SCAN_ENTRIES + 2
                              else "time_budget", limited=True)
                raise ValueError("entry_unreadable_or_changed")
            if offset + 88 > len(buffer):
                raise ValueError("entry_unreadable_or_changed")
            next_offset, _ = struct.unpack_from("<II", buffer, offset)
            created, _, modified, changed, size, _ = struct.unpack_from("<qqqqqq", buffer, offset + 8)
            attributes, name_length, _, tag = struct.unpack_from("<IIII", buffer, offset + 56)
            if (not name_length or name_length % 2 or offset + 88 + name_length > len(buffer)
                    or (next_offset and (next_offset % 8 or next_offset < 88 + name_length
                                         or offset + next_offset > len(buffer)))):
                raise ValueError("entry_unreadable_or_changed")
            try:
                name = buffer.raw[offset + 88:offset + 88 + name_length].decode("utf-16-le")
            except UnicodeError:
                raise ValueError("unsafe_entry") from None
            if name not in (".", ".."):
                key = os.path.normcase(name)
                if key in seen or not _migrate_component(name) or size < 0:
                    raise ValueError("unsafe_entry")
                seen.add(key)
                yield {"name": name, "id": buffer.raw[offset + 72:offset + 88].hex(),
                       "attributes": attributes, "size": size, "created": created,
                       "modified": modified, "changed": changed, "tag": tag}
            if not next_offset:
                break
            offset += next_offset


@contextmanager
def _migrate_config_snapshot(native, scan: dict):
    from toolbox.config_manager import open_config_readonly_snapshot

    try:
        with open_config_readonly_snapshot(
                lambda directory, **kwargs: _migrate_owner_probe(native, scan, directory, **kwargs)) as snapshot:
            info, path = snapshot
            if info["size"] > _MIGRATE_MAX_CONFIG_BYTES:
                raise ValueError("config_invalid")
            ctypes, kernel, _, _, wintypes = native[:5]
            buffer = ctypes.create_string_buffer(info["size"] + 1)
            count = wintypes.DWORD()
            if not kernel.ReadFile(info["handle"], buffer, info["size"] + 1, ctypes.byref(count), None):
                raise ValueError("config_unavailable")
            if count.value != info["size"]:
                raise ValueError("config_invalid")
            try:
                text = buffer.raw[:count.value].decode("utf-8-sig")
                depth = nodes = 0
                quoted = escaped = False
                for char in text:
                    if quoted:
                        if escaped:
                            escaped = False
                        elif char == "\\":
                            escaped = True
                        elif char == '"':
                            quoted = False
                    elif char == '"':
                        quoted = True
                    elif char in "[{":
                        depth += 1
                        nodes += 1
                    elif char in "]}":
                        depth -= 1
                    elif char in ",:":
                        nodes += 1
                    if depth > 32 or nodes > 50000:
                        raise ValueError
                def pairs(items):
                    result = {}
                    for key, value in items:
                        if key in result:
                            raise ValueError
                        result[key] = value
                    return result
                def invalid_constant(_):
                    raise ValueError
                def finite_float(value):
                    import math
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError
                    return number
                data = json.loads(text, object_pairs_hook=pairs, parse_constant=invalid_constant,
                                  parse_float=finite_float)
                if type(data) is not dict or type(data.get("convert", {})) is not dict:
                    raise ValueError
                convert = data.get("convert", {})
                source = data.get("work_dir", convert.get("work_dir", ""))
                target = convert.get("migrate_target_dir", "")
                if type(source) is not str or type(target) is not str:
                    raise ValueError
            except (ValueError, UnicodeError, RecursionError, OverflowError):
                raise ValueError("config_invalid") from None
            yield (source, target), {"path": path,
                                    "identity": {key: info[key] for key in ("path", "native_path", "volume", "id",
                                        "attributes", "links", "created", "changed", "modified", "size")}}
    except FileNotFoundError:
        raise ValueError("config_unavailable") from None


def _migrate_mark(scan: dict, reason: str, *, limited=False, skipped=0, incomplete=True):
    scan["scan_complete"] = scan["scan_complete"] and not incomplete
    scan["conflicts_complete"] = False
    scan["limited"] = scan["limited"] or limited
    scan["skipped"] += skipped
    if reason not in scan["errors"] and len(scan["errors"]) < 16:
        scan["errors"].append(reason)


def _migrate_budget(scan: dict, count=0, maximum=None, reason="scan_entry_budget") -> bool:
    if time.monotonic() >= scan["deadline"]:
        _migrate_mark(scan, "time_budget", limited=True)
        return False
    if scan["scanned_entries"] >= _MIGRATE_MAX_SCAN_ENTRIES:
        _migrate_mark(scan, "scan_entry_budget", limited=True)
        return False
    if maximum is not None and count >= maximum:
        _migrate_mark(scan, reason, limited=True)
        return False
    return True


def _migrate_metadata(info: dict) -> dict:
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info["modified"] / 10000000 - 11644473600))
    except (ValueError, OverflowError, OSError):
        raise ValueError("entry_unreadable_or_changed") from None
    return {"type": info["type"], "size": info["size"] if info["type"] == "file" else None,
            "mtime": stamp}


def _migrate_binding_identity(info: dict) -> dict:
    return {key: info[key] for key in
            ("path", "native_path", "volume", "id", "attributes", "links",
             "created", "changed", "modified", "size") if key in info}


def _migrate_identity_matches(current: dict, expected: dict, *, metadata: bool = False) -> bool:
    keys = ("path", "native_path", "volume", "id", "attributes", "links")
    if metadata:
        keys += ("created", "changed", "modified", "size")
    return all(key in current and key in expected and current[key] == expected[key]
               for key in keys)


def _migrate_issue_binding(scan: dict) -> str:
    binding = {
        "created": time.monotonic(),
        "expires": time.monotonic() + _MIGRATE_BINDING_TTL,
        "config": scan.get("binding_config"),
        "root": scan.get("binding_root"),
        "target": scan.get("binding_target"),
        "folders": {name: dict(value) for name, value in
                     (scan.get("binding_folders") or {}).items()},
    }
    if not binding["config"] or not binding["root"] or not binding["target"]:
        return ""
    token = secrets.token_urlsafe(32)
    with _MIGRATE_BINDINGS_LOCK:
        now = time.monotonic()
        for key in list(_MIGRATE_BINDINGS):
            if _MIGRATE_BINDINGS[key]["expires"] <= now:
                _MIGRATE_BINDINGS.pop(key, None)
        _MIGRATE_BINDINGS[token] = binding
    return token


def _migrate_drop_binding(token: str | None) -> None:
    if not token:
        return
    with _MIGRATE_BINDINGS_LOCK:
        _MIGRATE_BINDINGS.pop(token, None)


def claim_migrate_binding(token: str, mode: str, folders) -> dict:
    """Atomically consume a complete preflight binding for one run."""
    if type(token) is not str or not token or len(token) > 128:
        raise ValueError(_MIGRATE_ERROR_MESSAGES["preflight_expired"])
    if type(mode) is not str or mode not in ("copy", "move"):
        raise ValueError("迁移模式只支持复制或剪切")
    if type(folders) is not list or not folders or len(folders) > _MAX_MIGRATE_FOLDERS:
        raise ValueError("请选择要迁移的日期文件夹")
    if any(type(name) is not str or not name for name in folders) or len(set(folders)) != len(folders):
        raise ValueError("迁移文件夹列表无效")
    with _MIGRATE_BINDINGS_LOCK:
        binding = _MIGRATE_BINDINGS.pop(token, None)
    if not binding or binding["expires"] <= time.monotonic():
        raise ValueError(_MIGRATE_ERROR_MESSAGES["preflight_expired"])
    allowed = binding.get("folders") or {}
    if any(name not in allowed for name in folders):
        raise ValueError("所选文件夹已变化，请刷新预检")
    return {**binding, "mode": mode, "folders_selected": list(folders)}


def _migrate_visit(native, source, target, relative, row, scan, conflicts, *, top=False,
                    source_parent=None, target_parent=None, expected=None):
    from contextlib import ExitStack

    if len(relative) > _MIGRATE_MAX_DEPTH or len("/".join(relative)) > 4096:
        _migrate_mark(scan, "depth_budget", limited=True, skipped=1)
        row["stats_complete"] = row["conflicts_complete"] = False
        return True
    try:
        with ExitStack() as stack:
            left = stack.enter_context(_migrate_lock(native, source, scan, parent=source_parent, expected=expected))
            if top and left["type"] != "directory":
                return False
            right = None
            if target is not None:
                try:
                    right = stack.enter_context(_migrate_lock(native, target, scan, parent=target_parent))
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    _migrate_mark(scan, "entry_unreadable_or_changed", skipped=1)
                    row["conflicts_complete"] = False
            if right is not None and (left["type"] == "file" or right["type"] == "file"):
                row["conflicts"] += 1
                scan["conflicts_total"] += 1
                if len(conflicts) < _MIGRATE_MAX_CONFLICTS:
                    conflicts.append({"folder": row["folder"], "name": "/".join(relative) or ".",
                                      "source": _migrate_metadata(left), "target": _migrate_metadata(right),
                                      "content_checked": False})
                else:
                    _migrate_mark(scan, "conflict_detail_budget", limited=True, incomplete=False)
                    scan["conflicts_truncated"] = True
                    row["conflicts_complete"] = False
                if left["type"] == "directory":
                    _migrate_mark(scan, "target_branch_blocked")
                    row["conflicts_complete"] = False
            if left["type"] == "file":
                row["files"] += 1
                row["size"] += left["size"]
            else:
                destination = target if right is not None and right["type"] == "directory" else None
                entries = _migrate_entries(native, left, scan)
                while _migrate_budget(scan):
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    scan["scanned_entries"] += 1
                    name = entry["name"]
                    _migrate_visit(native, source / name,
                                   destination / name if destination is not None else None,
                                   (*relative, name), row, scan, conflicts, source_parent=left,
                                   target_parent=right if destination is not None else None, expected=entry)
                else:
                    row["stats_complete"] = row["conflicts_complete"] = False
        return True
    except (OSError, ValueError) as exc:
        reason = str(exc)
        _migrate_mark(scan, reason if reason in {"unsafe_entry", "directory_changed", "time_budget"}
                      else "entry_unreadable_or_changed", skipped=1)
        row["stats_complete"] = row["conflicts_complete"] = False
        return True


def _migrate_finish(result: dict, scan: dict) -> dict:
    ready = scan["source_ready"] and scan["target_ready"]
    scan["conflicts_complete"] = (ready and scan["conflicts_complete"] and scan["scan_complete"]
                                   and all(row["conflicts_complete"] for row in result["folders"]))
    complete = ready and scan["scan_complete"] and scan["folders_complete"] and scan["conflicts_complete"]
    result["preflight"] = {"version": 1, "read_only": True, "observation_only": True,
                           "status": "complete" if complete else "partial" if ready else "blocked",
                           "complete": complete, "observed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           **{key: scan[key] for key in ("source_ready", "target_ready", "source_label",
                              "target_label", "scan_complete", "folders_complete", "conflicts_complete",
                              "conflicts_total", "conflicts_truncated", "scanned_entries", "skipped", "errors")},
                           "conflicts_total_is_lower_bound": not scan["scan_complete"], "limited": scan["limited"]}
    if complete:
        handle = _migrate_issue_binding(scan)
        if handle:
            result["preflight"]["handle"] = handle
        else:
            result["preflight"]["complete"] = False
            result["preflight"]["status"] = "partial"
            result["preflight"]["errors"] = (result["preflight"]["errors"]
                                                   + ["binding_unavailable"])[-16:]
    def size():
        return len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    if size() > _MIGRATE_MAX_RESPONSE_BYTES and result["conflicts"]:
        conflicts = result["conflicts"]
        result["preflight"].update(complete=False, conflicts_complete=False,
                                    conflicts_truncated=True, limited=True)
        if ready:
            result["preflight"]["status"] = "partial"
        if "response_size_budget" not in result["preflight"]["errors"]:
            result["preflight"]["errors"] = (result["preflight"]["errors"] + ["response_size_budget"])[-16:]
        low, high, best = 0, len(conflicts), 0
        while low <= high:
            middle = (low + high) // 2
            result["conflicts"] = conflicts[:middle]
            if size() <= _MIGRATE_MAX_RESPONSE_BYTES:
                best, low = middle, middle + 1
            else:
                high = middle - 1
        result["conflicts"] = conflicts[:best]
        retained = {}
        for item in result["conflicts"]:
            retained[item["folder"]] = retained.get(item["folder"], 0) + 1
        for row in result["folders"]:
            if row["conflicts"] > retained.get(row["folder"], 0):
                row["conflicts_complete"] = False
        _migrate_drop_binding(result["preflight"].pop("handle", None))
    if size() > _MIGRATE_MAX_RESPONSE_BYTES:
        _migrate_drop_binding(result["preflight"].pop("handle", None))
        raise ValueError("迁移预检响应超过安全大小限制")
    return result


def _migrate_fixed_error(code: str) -> str:
    return _MIGRATE_ERROR_MESSAGES.get(code, "迁移未完成，请刷新预检后重试")


def _migrate_lstat(path: Path) -> dict:
    import stat
    info = os.lstat(path)
    attrs = int(getattr(info, "st_file_attributes", 0))
    if attrs & 0x400 or info.st_nlink != 1:
        raise ValueError("unsafe_entry")
    if stat.S_ISREG(info.st_mode):
        kind = "file"
    elif stat.S_ISDIR(info.st_mode):
        kind = "directory"
    else:
        raise ValueError("unsafe_entry")
    return {"type": kind, "size": int(info.st_size),
            "mtime_ns": int(info.st_mtime_ns), "ctime_ns": int(info.st_ctime_ns),
            "dev": int(info.st_dev), "ino": int(info.st_ino),
            "links": int(info.st_nlink), "attributes": attrs}


def _migrate_stat_matches(path: Path, expected: dict, *, include_size=True) -> bool:
    current = _migrate_lstat(path)
    keys = ("type", "mtime_ns", "ctime_ns", "dev", "ino", "links", "attributes")
    if include_size:
        keys += ("size",)
    return all(current.get(key) == expected.get(key) for key in keys)


def _migrate_hash_file(path: Path, expected: dict, is_cancelled=None, guard=None) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        while True:
            if guard:
                guard()
            if is_cancelled and is_cancelled():
                raise ToolCancelled("任务已取消")
            block = handle.read(_MIGRATE_COPY_CHUNK)
            if not block:
                break
            total += len(block)
            digest.update(block)
    if not _migrate_stat_matches(path, expected):
        raise ValueError("entry_unreadable_or_changed")
    return digest.hexdigest(), total


def _migrate_collect_files(folder: Path, is_cancelled=None, guard=None) -> tuple[list, list]:
    files, directories = [], []
    pending = [Path("")]
    while pending:
        if guard:
            guard()
        if is_cancelled and is_cancelled():
            raise ToolCancelled("任务已取消")
        relative = pending.pop()
        current = folder / relative
        current_info = _migrate_lstat(current)
        if current_info["type"] != "directory":
            raise ValueError("unsafe_entry")
        # Keep the selected date-folder itself in the cleanup set.  The
        # previous walk removed empty nested directories but left an empty
        # date-folder behind after a successful move.
        directories.append((relative, current_info))
        try:
            entries = list(os.scandir(current))
        except OSError:
            raise ValueError("entry_unreadable_or_changed") from None
        for entry in entries:
            if guard:
                guard()
            name = entry.name
            if not _migrate_component(name):
                raise ValueError("unsafe_entry")
            child = relative / name
            child_path = folder / child
            info = _migrate_lstat(child_path)
            if info["type"] == "directory":
                pending.append(child)
            else:
                files.append((child, info))
    return files, directories


def _migrate_validate_parent(path: Path) -> None:
    current = path
    chain = []
    while current and current != current.parent:
        chain.append(current)
        current = current.parent
    for item in reversed(chain):
        info = _migrate_lstat(item)
        if info["type"] != "directory":
            raise ValueError("target_type_conflict")


def _migrate_ensure_parent(path: Path) -> None:
    missing = []
    current = path
    while True:
        try:
            info = _migrate_lstat(current)
        except FileNotFoundError:
            missing.append(current)
            if current == current.parent:
                raise ValueError("target_type_conflict") from None
            current = current.parent
            continue
        if info["type"] != "directory":
            raise ValueError("target_type_conflict")
        break
    _migrate_validate_parent(current)
    for item in reversed(missing):
        try:
            item.mkdir()
        except FileExistsError:
            pass
        info = _migrate_lstat(item)
        if info["type"] != "directory":
            raise ValueError("target_type_conflict")


def _migrate_copy_one(source: Path, target: Path, expected: dict, mode: str,
                      is_cancelled=None, guard=None, native=None, scan=None) -> tuple[str, int]:
    from contextlib import nullcontext
    import shutil
    source_lock = (_migrate_lock_chain(native, source, scan, file=True)
                   if native is not None and scan is not None else nullcontext())
    try:
        with source_lock:
            source_hash, source_size = _migrate_hash_file(source, expected, is_cancelled, guard)
            if source_size != expected["size"]:
                raise ValueError("entry_unreadable_or_changed")
            _migrate_validate_parent(target.parent)
            try:
                fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            except FileExistsError:
                raise ValueError("target_changed") from None
            with os.fdopen(fd, "wb") as out, open(source, "rb") as inp:
                while True:
                    if guard:
                        guard()
                    if is_cancelled and is_cancelled():
                        raise ToolCancelled("任务已取消")
                    block = inp.read(_MIGRATE_COPY_CHUNK)
                    if not block:
                        break
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
            if not _migrate_stat_matches(source, expected):
                raise ValueError("entry_unreadable_or_changed")
            source_hash_after, source_size_after = _migrate_hash_file(source, expected, is_cancelled, guard)
            if source_hash_after != source_hash or source_size_after != source_size:
                raise ValueError("entry_unreadable_or_changed")
            copied_hash, copied_size = _migrate_hash_file(target, _migrate_lstat(target), is_cancelled, guard)
            if copied_hash != source_hash or copied_size != source_size:
                raise ValueError("postcheck_failed")
            try:
                shutil.copystat(source, target, follow_symlinks=False)
            except OSError:
                raise ValueError("write_failed") from None
            copied_hash, copied_size = _migrate_hash_file(target, _migrate_lstat(target), is_cancelled, guard)
            if copied_hash != source_hash or copied_size != source_size:
                raise ValueError("postcheck_failed")
        if mode == "move":
            _migrate_delete_source(source, expected, native, scan, is_cancelled=is_cancelled, guard=guard)
        return source_hash, source_size
    except BaseException:
        try:
            if target.exists() and _migrate_lstat(target)["type"] == "file":
                target.unlink()
        except (OSError, ValueError):
            pass
        raise


def _migrate_native_dispose(native, info: dict) -> bool:
    """Mark a held native file handle for deletion.

    The native path is deliberately handle based.  Callers using the isolated
    smoke harness yield no native handle, so they retain the portable unlink
    fallback in ``_migrate_delete_source``.
    """
    handle = info.get("handle")
    if handle in (None, 0):
        return False
    try:
        ctypes = native[0]
        ntdll = native[5]
        io_status_type = native[8]
        setter = getattr(ntdll, "NtSetInformationFile", None)
        if setter is None:
            return False
        disposition = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFORMATION.DeleteFile
        io_status = io_status_type()
        status = int(setter(handle, ctypes.byref(io_status), ctypes.byref(disposition),
                            ctypes.sizeof(disposition), 13)) & 0xFFFFFFFF
        return status == 0 and int(io_status.status.code) == 0
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def _migrate_delete_source(source: Path, expected: dict, native, scan: dict,
                           *, is_cancelled=None, guard=None) -> None:
    """Reacquire the source identity and delete it while the lock is held."""
    if guard:
        guard()
    if is_cancelled and is_cancelled():
        raise ToolCancelled("任务已取消")
    with _migrate_lock_chain(native, source, scan, file=True, permission=0x00010000) as info:
        if info.get("handle") is not None:
            if info.get("type") != "file" or not _migrate_stat_matches(source, expected):
                raise ValueError("entry_unreadable_or_changed")
            if not _migrate_native_dispose(native, info):
                raise ValueError("delete_failed")
        else:
            # The isolated smoke harness has no native handle.  Keep its
            # portable fallback while production uses the held native handle;
            # its simplified lock shim does not expose the file type.
            if not _migrate_stat_matches(source, expected):
                raise ValueError("entry_unreadable_or_changed")
            try:
                os.unlink(source)
            except OSError:
                raise ValueError("delete_failed") from None
    try:
        _migrate_lstat(source)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise ValueError("delete_failed") from None
    raise ValueError("delete_failed")


def migrate_run(mode: str, folders, on_progress=None,
                 is_cancelled=None, binding=None) -> dict:
    """执行迁移：执行期重新核验目录身份，成功项写后核对后才计数。"""
    if mode not in ("copy", "move"):
        raise ValueError("迁移模式只支持复制或剪切")
    if not binding:
        raise ValueError("请先刷新预检并重新确认迁移目标")
    native = _migrate_native()
    deadline = time.monotonic() + _MIGRATE_RUN_SECONDS
    def guard():
        if time.monotonic() >= deadline:
            raise ValueError("time_budget")
    scan = {"deadline": time.monotonic() + _MIGRATE_RUN_SECONDS,
            "scanned_entries": 0, "skipped": 0, "errors": [],
            "scan_complete": True, "folders_complete": True,
            "conflicts_complete": True, "limited": False}
    results, duplicates = [], []
    with _migrate_config_snapshot(native, scan) as current:
        (source_text, target_text), config_snapshot = current
        expected_config = binding.get("config") or {}
        if (source_text, target_text) != (expected_config.get("values", {}).get("source"),
                                           expected_config.get("values", {}).get("target")):
            raise ValueError(_migrate_fixed_error("config_changed"))
        if (os.path.normcase(str(config_snapshot.get("path")))
                != os.path.normcase(str(expected_config.get("path")))
                or not _migrate_identity_matches(config_snapshot.get("identity", {}),
                                                 expected_config.get("identity", {}), metadata=True)):
            raise ValueError(_migrate_fixed_error("config_changed"))
        root = _migrate_path(source_text)
        target = _migrate_path(target_text)
        if _paths_nested(root, target):
            raise ValueError("目标目录不能是工作目录的父目录/子目录（会递归迁移）")
        with _migrate_lock_chain(native, root, scan) as root_info:
            if not _migrate_identity_matches(root_info, binding.get("root") or {}, metadata=False):
                raise ValueError(_migrate_fixed_error("config_changed"))
        with _migrate_lock_chain(native, target, scan) as target_info:
            if not _migrate_identity_matches(target_info, binding.get("target") or {}, metadata=False):
                raise ValueError(_migrate_fixed_error("config_changed"))
        raw = list(binding.get("folders_selected") or folders)
        for index, name in enumerate(raw, 1):
            if is_cancelled and is_cancelled():
                raise ToolCancelled("任务已取消")
            with _migrate_lock_chain(native, root, scan) as current_root:
                if not _migrate_identity_matches(current_root, binding.get("root") or {}, metadata=False):
                    raise ValueError(_migrate_fixed_error("config_changed"))
            with _migrate_lock_chain(native, target, scan) as current_target:
                if not _migrate_identity_matches(current_target, binding.get("target") or {}, metadata=False):
                    raise ValueError(_migrate_fixed_error("config_changed"))
            src_dir, dst_dir = root / name, target / name
            row = {"folder": name, "ok": False, "moved": 0,
                   "duplicates": 0, "error": ""}
            try:
                guard()
                expected_folder = (binding.get("folders") or {}).get(name)
                try:
                    destination_info = _migrate_lstat(dst_dir)
                except FileNotFoundError:
                    destination_info = None
                if destination_info is not None and destination_info["type"] != "directory":
                    raise ValueError("target_type_conflict")
                with _migrate_lock_chain(native, src_dir, scan) as src_info:
                    if src_info["type"] != "directory":
                        raise ValueError("unsafe_entry")
                    if expected_folder and any(
                            key in expected_folder and src_info.get(key) != expected_folder[key]
                            for key in ("id", "attributes", "links")):
                        raise ValueError("directory_changed")
                files, directories = _migrate_collect_files(src_dir, is_cancelled, guard)
                for relative, expected in files:
                    if is_cancelled and is_cancelled():
                        raise ToolCancelled("任务已取消")
                    src_file, dst_file = src_dir / relative, dst_dir / relative
                    try:
                        dst_info = _migrate_lstat(dst_file)
                    except FileNotFoundError:
                        dst_info = None
                    if dst_info is not None:
                        if dst_info["type"] == "file":
                            duplicates.append({"folder": name,
                                                "name": str(relative).replace("\\", "/")})
                            row["duplicates"] += 1
                            continue
                        raise ValueError("target_type_conflict")
                    _migrate_ensure_parent(dst_file.parent)
                    _migrate_copy_one(src_file, dst_file, expected, mode, is_cancelled, guard,
                                      native=native, scan=scan)
                    row["moved"] += 1
                if mode == "move":
                    for relative, expected in sorted(
                            directories, key=lambda item: len(item[0].parts), reverse=True):
                        path = src_dir / relative
                        try:
                            if _migrate_stat_matches(path, expected, include_size=False):
                                path.rmdir()
                        except (OSError, ValueError):
                            row["error"] = _migrate_fixed_error("cleanup_failed")
                row["ok"] = not row["error"]
            except ToolCancelled:
                raise
            except FileNotFoundError:
                row["error"] = _migrate_fixed_error("entry_unreadable_or_changed")
            except ValueError as exc:
                row["error"] = _migrate_fixed_error(str(exc))
            except OSError:
                row["error"] = _migrate_fixed_error("write_failed")
            results.append(row)
            if on_progress:
                on_progress(index, len(raw), name)
    ok = sum(1 for row in results if row["ok"])
    total_moved = sum(row["moved"] for row in results)
    return {"summary": f"迁移 {ok}/{len(results)} 个文件夹，共 {total_moved} 个文件，重复跳过 {len(duplicates)} 个文件",
            "results": results, "ok": ok, "failed": len(results) - ok,
            "moved": total_moved, "duplicates": duplicates[:500]}


def _folder_stats_deep(folder: Path) -> tuple[int, int]:
    """递归统计文件夹的文件数与总大小（对齐桌面迁移页口径）。"""
    count = 0
    total = 0
    for file_root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                stat = (Path(file_root) / name).stat()
            except OSError:
                continue
            count += 1
            total += stat.st_size
    return count, total


def _folder_date_text(name: str) -> str:
    text = name[:8]
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return name


def _paths_nested(a: Path, b: Path) -> bool:
    try:
        common = os.path.commonpath([str(a.resolve()), str(b.resolve())])
    except ValueError:
        return False
    return common == str(a.resolve()) or common == str(b.resolve())


def _work_root(config=None) -> Path | None:
    cfg = load_convert_config() if config is None else config
    text = str(cfg.get("work_dir") or "").strip()
    if not text:
        return None
    root = Path(text)
    return root if root.is_dir() else None


def _scan_videos(root: Path | None) -> list[Path]:
    return _scan_by_exts(root, VIDEO_EXTS)


def _scan_by_exts(root: Path | None, exts: set[str]) -> list[Path]:
    if root is None:
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames
                             if not name.startswith("."))
        for name in sorted(filenames):
            if Path(name).suffix.lower() in exts:
                found.append(Path(dirpath) / name)
                if len(found) >= _MAX_FILES:
                    return sorted(found)
    return sorted(found)


def _file_items(root: Path, files: list[Path]) -> list[dict]:
    items = []
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({
            "path": _rel(root, path),
            "name": path.name,
            "dir": path.parent.name,
            "size": int(stat.st_size),
            "mtime": time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(stat.st_mtime)),
        })
    return items


def _resolve(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("文件不在工作目录内") from exc
    if not path.is_file():
        raise ValueError("文件不存在或已被移动")
    if path.suffix.lower() not in VIDEO_EXTS:
        raise ValueError("不是可提取的视频文件")
    return path


def _resolve_subtitle(root: Path, rel: str) -> Path:
    path = (root / rel).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("文件不在工作目录内") from exc
    if not path.is_file():
        raise ValueError("文件不存在或已被移动")
    if path.suffix.lower() not in _SUBTITLE_EXTS:
        raise ValueError("不是支持的字幕文件")
    return path


def _rel(root: Path, path: Path) -> str:
    return str(path.relative_to(root)).replace("\\", "/")

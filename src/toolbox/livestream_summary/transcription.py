"""直播总结的转录入口：复用语音引擎，仅处理工作目录内的已选视频。"""

from __future__ import annotations

from pathlib import Path

from toolbox import asr_engine
from toolbox.config_manager import load_convert_config
from toolbox.utils import VIDEO_EXTS

_MAX_FILES = 200


class _EngineConfigurationError(ValueError):
    """只承载 validate_engine 返回的明确配置提示。"""


def _sources(rel_paths, cfg: dict) -> tuple[Path, list[Path]]:
    work = str(cfg.get("work_dir") or "").strip()
    if not work:
        raise ValueError("尚未设置工作目录，请先在全局设置中配置")
    root = Path(work).resolve()
    if not isinstance(rel_paths, list) or not rel_paths or len(rel_paths) > _MAX_FILES:
        raise ValueError("请选择 1 至 200 个视频")
    paths = []
    seen = set()
    for rel in rel_paths:
        if (not isinstance(rel, str) or not rel.strip() or len(rel) > 4096
                or Path(rel).is_absolute() or ":" in rel):
            raise ValueError("视频路径无效")
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise ValueError("视频不在工作目录内") from None
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
            raise ValueError("请选择工作目录内的视频")
        for suffix in (".srt", ".txt"):
            output = path.with_suffix(suffix)
            try:
                output.resolve().relative_to(root)
            except ValueError:
                raise ValueError("转录输出不在工作目录内") from None
            if output.is_symlink():
                raise ValueError("转录输出不能是符号链接")
        if path not in seen:
            paths.append(path)
            seen.add(path)
    return root, paths


def check_sources(rel_paths) -> None:
    try:
        _sources(rel_paths, load_convert_config())
    except OSError:
        raise ValueError("无法读取转录来源，请检查文件可用性与访问权限。") from None


def run(rel_paths, *, on_log=None, is_cancelled=None, on_progress=None) -> dict:
    cfg = load_convert_config()
    try:
        root, paths = _sources(rel_paths, cfg)
    except OSError:
        raise ValueError("无法读取转录来源，请检查文件可用性与访问权限。") from None
    log = on_log or (lambda _message: None)
    cancelled = is_cancelled or (lambda: False)

    def check_cancel():
        if cancelled():
            raise asr_engine.AsrCancelled("已停止转录")

    engine = str(cfg.get("asr_engine") or "bijian")
    local_model = str(cfg.get("asr_local_model") or "base")
    whisper_api = {
        "base_url": str(cfg.get("asr_whisper_base") or ""),
        "api_key": str(cfg.get("asr_whisper_key") or ""),
        "model": str(cfg.get("asr_whisper_model") or "whisper-1"),
    }
    skip_existing = bool(cfg.get("asr_skip_existing", True))
    validated = False
    results, transcripts = [], []
    for index, source in enumerate(paths):
        check_cancel()
        rel = source.relative_to(root).as_posix()
        srt = source.with_suffix(".srt")
        try:
            reused = skip_existing and srt.is_file() and srt.stat().st_size > 0
            if reused:
                transcript = srt
                log(f"使用已有字幕：{srt.name}")
            else:
                if not validated:
                    error = asr_engine.validate_engine(engine, local_model, whisper_api)
                    if error:
                        raise _EngineConfigurationError(error)
                    validated = True
                log(f"开始转录：{source.name}")

                def progress(percent, message):
                    check_cancel()
                    if on_progress:
                        overall = (index + max(0, min(100, percent)) / 100) / len(paths)
                        on_progress(overall, f"正在转录：{source.name}")

                segments = asr_engine.transcribe_audio(
                    source, engine, local_model=local_model, whisper_api=whisper_api,
                    language=str(cfg.get("asr_language") or "zh"),
                    chunk_sec=int(float(cfg.get("asr_chunk_minutes", 10)) * 60),
                    concurrency=int(cfg.get("asr_concurrency", 3)),
                    progress=progress, cancel=cancelled)
                check_cancel()
                outputs = asr_engine.write_subtitles(
                    segments, source, with_txt=bool(cfg.get("asr_output_txt", True)))
                available = [path for path in outputs if path.is_file()
                             and path.stat().st_size > 0]
                available.sort(key=lambda path: path.suffix.lower() != ".txt")
                if not available:
                    raise ValueError("转录未生成可用文字")
                transcript = available[0]
            check_cancel()
            item = {"name": transcript.name,
                    "rel": transcript.relative_to(root).as_posix()}
            if item not in transcripts:
                transcripts.append(item)
            results.append({"file": rel, "ok": True, "transcript": item,
                            "reused": reused})
        except asr_engine.AsrCancelled:
            raise
        except Exception as exc:
            if isinstance(exc, _EngineConfigurationError):
                message = str(exc)[:300]
            elif isinstance(exc, OSError):
                message = "转录文件读写失败，请检查文件可用性与访问权限。"
            else:
                message = "语音识别失败，请检查媒体文件与语音设置后重试。"
            results.append({"file": rel, "ok": False, "error": message})
            log(f"转录失败：{source.name} · {message}")
        if on_progress:
            on_progress((index + 1) / len(paths), f"已处理 {index + 1}/{len(paths)}")
    check_cancel()
    ok = sum(bool(item["ok"]) for item in results)
    return {"summary": f"转录完成 {ok}/{len(paths)} 个文件",
            "results": results, "transcripts": transcripts,
            "ok": ok, "failed": len(paths) - ok}

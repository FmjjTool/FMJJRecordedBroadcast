"""WebUI 直播总结：转录文件、模型设置、已保存总结，以及总结任务。

AI 总结走共享流水线：读取完整转录、提取信息点、核对参考、生成终稿和格式校验；
本地规则模式不联网。结果保存成功后才报告任务完成。
"""

from __future__ import annotations

from datetime import datetime
from dataclasses import replace
from pathlib import Path

from toolbox import livestream_summary_rule as rule
from toolbox.config_manager import get_export_subdir, load_convert_config
from toolbox.livestream_summary import config as ls_config
from toolbox.livestream_summary import pipeline
from toolbox.livestream_summary import conversations
from toolbox.livestream_summary.client import CancelledError
from toolbox.livestream_summary.local_options import FIELD_SPECS, defaults, normalize_options
from toolbox.livestream_summary.session import (
    client_session, fetch_models as fetch_available_models,
)

_MAX_TEXT = 512 * 1024


def _ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def _saved_dir() -> Path:
    return Path(get_export_subdir("livestream_summary"))


def overview(rel: str = "") -> dict:
    if not isinstance(rel, str) or len(rel) > 4096:
        raise ValueError("转录文件路径无效")
    cfg = load_convert_config()
    work = str(cfg.get("work_dir") or "").strip()
    transcripts = []
    if work:
        for path in rule.scan_transcripts(work):
            try:
                stat = path.stat()
            except OSError:
                continue
            try:
                source_rel = path.relative_to(Path(work)).as_posix()
            except ValueError:
                source_rel = path.name
            transcripts.append({
                "name": path.name,
                "rel": source_rel,
                "size": int(stat.st_size),
                "mtime": _ts(stat.st_mtime),
            })
    if rel:
        target = _transcript_path(rel)
        target_rel = target.relative_to(Path(work).resolve()).as_posix()
        if not any(item["rel"] == target_rel for item in transcripts):
            try:
                stat = target.stat()
            except OSError:
                raise ValueError("转录文件无法读取，请重新选择") from None
            transcripts.append({
                "name": target.name, "rel": target_rel,
                "size": int(stat.st_size), "mtime": _ts(stat.st_mtime),
            })
    saved = []
    out_dir = _saved_dir()
    if out_dir.is_dir():
        for path in sorted(out_dir.iterdir(),
                           key=lambda item: item.stat().st_mtime
                           if item.is_file() else 0, reverse=True):
            if not path.is_file() or path.suffix.lower() not in (".txt", ".md"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            saved.append({
                "name": path.name,
                "size": int(stat.st_size),
                "mtime": _ts(stat.st_mtime),
            })
    try:
        settings = ls_config.load_settings()
        mode = settings.mode
        base_url = settings.base_url
        api_format = settings.api_format
        model = settings.model
        chunk_chars = settings.chunk_chars
        has_key = bool(ls_config.has_api_key())
        local = settings.local
    except Exception:
        mode, base_url, model, chunk_chars, has_key = "ai", "", "", 6000, False
        api_format = ls_config.API_FORMAT_CHAT_COMPLETIONS
        local = defaults()
    from toolbox.livestream_summary import optional_runtime
    return {
        "work_dir_set": bool(work),
        "transcripts": transcripts,
        "saved": saved,
        "settings": {"mode": mode, "base_url": base_url,
                     "api_format": api_format,
                     "api_formats": [
                         {"value": value, "label": label}
                         for value, label in ls_config.API_FORMATS.items()],
                     "default_base_urls": ls_config.DEFAULT_BASE_URLS,
                     "model": model, "chunk_chars": chunk_chars,
                     "has_key": has_key, "local": local},
        "local_fields": FIELD_SPECS,
        "local_runtime": optional_runtime.status(),
        "output_label": "直播总结输出目录",
        "note": "本地推理模块与模型在全局设置中按需准备，标准版与 FULL 版均不内置。",
    }


def saved_text(name: str) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("缺少文件名")
    root = _saved_dir().resolve()
    target = (root / name).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("文件不在总结目录内") from exc
    if not target.is_file() or target.suffix.lower() not in (".txt", ".md"):
        raise ValueError("总结文件不存在")
    try:
        if target.stat().st_size > _MAX_TEXT:
            raise ValueError("总结文件超过 512KB，请到桌面端查看")
        text = target.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        raise ValueError("总结文件读取失败") from exc
    return {"name": target.name, "source_name": target.name, "text": text}


def conversation_list(query="", offset=0, limit=30) -> dict:
    query = str(query or "").strip()
    if len(query) > 300:
        raise ValueError("搜索关键词过长")
    return conversations.list_conversations(
        query=query, offset=max(0, int(offset)), limit=max(1, min(100, int(limit))))


def conversation_detail(conversation_id: str) -> dict:
    return conversations.get_conversation(str(conversation_id or "").strip())


def settings_snapshot() -> dict:
    settings = ls_config.load_settings()
    return {
        "mode": settings.mode,
        "base_url": settings.base_url,
        "api_format": settings.api_format,
        "api_formats": [
            {"value": value, "label": label}
            for value, label in ls_config.API_FORMATS.items()],
        "default_base_urls": ls_config.DEFAULT_BASE_URLS,
        "model": settings.model,
        "chunk_chars": settings.chunk_chars,
        "local": settings.local,
        "local_fields": FIELD_SPECS,
        "has_key": bool(ls_config.has_api_key()),
        "modes": ls_config.MODES,
        "default_base_url": ls_config.DEFAULT_BASE_URL,
    }


def save_settings(payload: dict) -> dict:
    """保存模型设置；api_key 仅在提交非空时覆盖，永不回显。"""
    current = ls_config.load_settings()
    base_url = str(payload.get("base_url") or current.base_url).strip()
    model = str(payload.get("model", current.model) or "").strip()
    mode = str(payload.get("mode") or current.mode)
    api_format = str(payload.get("api_format") or current.api_format).strip()
    if mode != "ai":
        base_url, model = current.base_url, current.model
        api_format = current.api_format
    if mode not in ls_config.MODES:
        raise ValueError("未知的总结模式")
    if api_format not in ls_config.API_FORMATS:
        raise ValueError("未知的接口格式")
    if mode == "ai" and not model:
        raise ValueError("请填写模型名称")
    local = normalize_options(payload.get("local", current.local))
    ls_config.save_settings(ls_config.Settings(
        base_url=base_url or ls_config.DEFAULT_BASE_URL,
        api_format=api_format,
        model=model,
        chunk_chars=current.chunk_chars,
        output_dir=current.output_dir,
        mode=mode,
        local=local,
    ))
    api_key = str(payload.get("api_key") or "").strip() if mode == "ai" else ""
    if api_key:
        if not ls_config.save_api_key(api_key):
            raise ValueError("API Key 保存失败（本机加密存储不可用）")
    return {"settings": settings_snapshot(),
            "summary": "设置已保存" + ("（含新 API Key）" if api_key else "")}


def test_connection(on_log=None, is_cancelled=None, on_progress=None) -> dict:
    settings = ls_config.load_settings()
    log = on_log or (lambda _message: None)
    cancel = _CancelFlag(is_cancelled or (lambda: False))
    def progress(percent, message):
        log(message)
        if on_progress:
            on_progress(percent, message)
    with client_session(settings, cancel=cancel, progress=progress) as client:
        message = client.test_connection(cancel=cancel)
    return {"message": str(message or "连接正常"),
            "summary": "本地模型连接正常" if settings.mode == "local"
            else f"连接正常 · {settings.model}"}


def fetch_models(payload: dict, is_cancelled=None) -> dict:
    """Return model IDs for the explicitly selected interface; never save the key."""
    current = ls_config.load_settings()
    base_url = str(payload.get("base_url", current.base_url) or "").strip()
    api_format = str(payload.get("api_format", current.api_format) or "").strip()
    api_key = str(payload.get("api_key") or "").strip()
    if len(base_url) > 2048:
        raise ValueError("接口地址过长")
    if len(api_key) > 8192:
        raise ValueError("API Key 长度无效")
    result = fetch_available_models(
        base_url, api_format, api_key,
        cancel=_CancelFlag(is_cancelled or (lambda: False)))
    return result


def _transcript_path(rel: str) -> Path:
    cfg = load_convert_config()
    work = str(cfg.get("work_dir") or "").strip()
    if not work:
        raise ValueError("还没有设置工作目录（系统设置 → 目录）")
    base = Path(work).resolve()
    value = str(rel or "").strip()
    if not value or value.startswith("/") or ":" in value:
        raise ValueError("请选择转录文件")
    target = (base / value).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise ValueError("转录文件不在工作目录内") from None
    if not target.is_file() or target.suffix.lower() not in (".txt", ".srt"):
        raise ValueError("转录文件不存在")
    return target


def check_transcript(rel: str) -> None:
    _transcript_path(rel)


def prepare_tcdoc(payload: dict) -> dict:
    """仅准备直播记录 AI 摘要的候选与实时旧值，不接受任意目标。"""
    from toolbox.livestream_summary import tcdoc
    text = payload.get("text", "")
    source_name = payload.get("source_name", "")
    query = payload.get("query", "")
    if (not isinstance(text, str) or not text.strip()
            or len(text.encode("utf-8")) > _MAX_TEXT):
        raise ValueError("总结正文为空或超过 512KB")
    if not isinstance(source_name, str) or len(source_name) > 512:
        raise ValueError("总结文件名无效")
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("直播记录查询条件过长")
    return tcdoc.prepare(text, source_name=source_name, query=query)


def apply_tcdoc(payload: dict) -> dict:
    from toolbox.livestream_summary import tcdoc
    preview_id = payload.get("preview_id", "")
    record_id = payload.get("record_id", "")
    if (not isinstance(preview_id, str) or not preview_id or len(preview_id) > 128
            or not isinstance(record_id, str) or not record_id or len(record_id) > 256):
        raise ValueError("请重新预览并选择直播记录")
    if payload.get("confirmed") is not True:
        raise ValueError("请确认本次 AI 摘要替换")
    return tcdoc.apply(preview_id, record_id, confirmed=True)


def run_summary(payload: dict, on_log=None, is_cancelled=None, on_progress=None) -> dict:
    log = on_log or (lambda _msg: None)
    settings = ls_config.load_settings()
    mode = str(payload.get("mode") or settings.mode)
    if mode not in ls_config.MODES:
        raise ValueError("未知的总结模式")
    settings = replace(settings, mode=mode)
    source = _transcript_path(str(payload.get("rel") or ""))
    log(f"开始总结（{ls_config.MODES[mode]}）：{source.name}")

    cancel = is_cancelled or (lambda: False)
    flag = _CancelFlag(cancel)
    if flag.is_set():
        raise CancelledError("已停止")
    text = rule.read_transcript(source)
    folder = str(source.parent)

    def progress(stage: str, percent: int | None, message: str) -> None:
        if flag.is_set():
            raise CancelledError("已停止")
        log(f"{message}")
        if on_progress:
            on_progress(percent, message)

    if mode == "rule":
        result = pipeline.run_rule(text, source.name, folder=folder)
    else:
        with client_session(settings, cancel=flag,
                            progress=lambda percent, message: progress(
                                "load", None, message)) as client:
            log("读取完整转录，不分段、不截断")
            result = pipeline.run(
                text, source.name, client,
                progress=progress, cancel=flag,
                folder=folder,
                max_tokens=settings.local["max_tokens"] if mode == "local" else 8192)

    if flag.is_set():
        raise CancelledError("已停止")
    progress("save", None, "保存总结")
    if flag.is_set():
        raise CancelledError("已停止")
    conversation = conversations.save_summary(
        result, source, text, settings, cancel=flag)
    export_error = conversation.get("export_error") or ""
    if export_error:
        log("会话已保存；TXT 导出失败，请查看历史会话")
    else:
        log(f"已保存：{conversation.get('export_name', '')}")
    if on_progress:
        on_progress(100, "已完成，会话已保存")

    stats = result.stats or {}
    summary = (f"完成：全文 · {stats.get('requests', 0)} 次请求"
               if mode != "rule" else f"完成：本地规则 · {stats.get('chars', 0)} 字")
    return {
        "name": conversation.get("export_name", ""),
        "conversation_id": conversation["id"],
        "revision": conversation["revision"],
        "source_name": source.name,
        "text": result.text,
        "stats": stats,
        "problems": list(result.problems or []),
        "mode": mode,
        "export_error": export_error,
        "summary": summary + (" · 会话已保存，TXT 导出失败"
                              if export_error else " · 会话与 TXT 已保存"),
    }


def run_chat(payload: dict, on_log=None, is_cancelled=None, on_progress=None) -> dict:
    log = on_log or (lambda _message: None)
    settings = ls_config.load_settings()
    mode = str(payload.get("mode") or settings.mode)
    if mode not in ("ai", "local"):
        raise ValueError("续聊需要选择模型接口或本地模型")
    settings = replace(settings, mode=mode)
    flag = _CancelFlag(is_cancelled or (lambda: False))

    def progress(_stage, percent, message):
        log(message)
        if on_progress:
            on_progress(percent, message)

    detail = conversations.continue_conversation(
        str(payload.get("conversation_id") or ""),
        str(payload.get("text") or ""), settings,
        expected_revision=payload.get("revision"), cancel=flag, progress=progress)
    if on_progress:
        on_progress(100, "续聊完成，问答已保存")
    return {"conversation_id": detail["id"], "revision": detail["revision"],
            "summary": "续聊完成，问答已保存"}


class _CancelFlag:
    """把 is_cancelled 回调包装成 pipeline 需要的 is_set() 接口。"""

    def __init__(self, check):
        self._check = check

    def is_set(self) -> bool:
        return bool(self._check())

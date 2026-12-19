"""WebUI 直播总结：转录文件、模型设置、已保存总结，以及总结任务。

AI 总结走共享流水线：读取完整转录、提取信息点、核对参考、生成终稿和格式校验；
本地规则模式不联网。结果保存成功后才报告任务完成。
"""

from __future__ import annotations

import json
import math

from toolbox.output_privacy import (
    MAX_RESPONSE_BYTES, MAX_RESPONSE_DEPTH, MAX_RESPONSE_NODES, MAX_TEXT_BYTES,
    clean_text, json_bytes, public_payload,
)

from datetime import datetime
from dataclasses import replace
from pathlib import Path

from toolbox import livestream_summary_rule as rule
from toolbox.config_manager import get_export_subdir, load_convert_config
from toolbox.livestream_summary import config as ls_config
from toolbox.livestream_summary import pipeline
from toolbox.livestream_summary import conversations
from toolbox.livestream_summary import sources
from toolbox.livestream_summary.client import CancelledError
from toolbox.livestream_summary.local_options import FIELD_SPECS, defaults, normalize_options
from toolbox.livestream_summary.session import (
    client_session, fetch_models as fetch_available_models,
)

_MAX_TEXT = 512 * 1024

# Operation fields are fixed by each public response schema.
_OVERVIEW_OUTPUT_CONTROLS = (('work_dir_set',),
 ('groups', '*', 'key'),
 ('groups', '*', 'rels'),
 ('groups', '*', 'input_rels'),
 ('groups', '*', 'fingerprint'),
 ('groups', '*', 'selection_mode'),
 ('groups', '*', 'sources', '*', 'rel'),
 ('transcripts', '*', 'rel'),
 ('saved', '*', 'name'),
 ('local_fields',),
 ('local_runtime', 'runtimes', '*', 'id'),
 ('local_runtime', 'runtimes', '*', 'version'),
 ('local_runtime', 'models', '*', 'id'),
 ('local_runtime', 'model_catalog', '*', 'id'),
 ('settings', 'mode'),
 ('settings', 'base_url'),
 ('settings', 'api_format'),
 ('settings', 'api_formats', '*', 'value'),
 ('settings', 'default_base_urls'),
 ('settings', 'model'),
 ('settings', 'has_key'),
 ('settings', 'local', 'backend'),
 ('settings', 'local', 'model'))

_SAVED_TEXT_OUTPUT_CONTROLS = (('name',), ('source_name',))

_CONVERSATION_LIST_OUTPUT_CONTROLS = (('items', '*', 'id'),
 ('items', '*', 'conversation_id'),
 ('items', '*', 'revision'),
 ('items', '*', 'mode'),
 ('items', '*', 'export_name'))

_CONVERSATION_DETAIL_OUTPUT_CONTROLS = (('id',),
 ('conversation_id',),
 ('revision',),
 ('mode',),
 ('export_name',),
 ('source_name',),
 ('messages', '*', 'role'),
 ('messages', '*', 'kind'))

_SETTINGS_SNAPSHOT_OUTPUT_CONTROLS = (('mode',),
 ('base_url',),
 ('api_format',),
 ('api_formats', '*', 'value'),
 ('default_base_urls',),
 ('model',),
 ('has_key',),
 ('local', 'backend'),
 ('local', 'model'),
 ('local_fields',),
 ('modes',),
 ('default_base_url',))

_SAVE_SETTINGS_OUTPUT_CONTROLS = (('settings', 'mode'),
 ('settings', 'base_url'),
 ('settings', 'api_format'),
 ('settings', 'api_formats', '*', 'value'),
 ('settings', 'default_base_urls'),
 ('settings', 'model'),
 ('settings', 'has_key'),
 ('settings', 'local', 'backend'),
 ('settings', 'local', 'model'),
 ('settings', 'local_fields'),
 ('settings', 'modes'),
 ('settings', 'default_base_url'))

_FETCH_MODELS_OUTPUT_CONTROLS = (('models',),)

_RUN_SUMMARY_OUTPUT_CONTROLS = (('name',),
 ('conversation_id',),
 ('revision',),
 ('source_name',),
 ('mode',),
 ('sources', '*', 'rel'),
 ('sources', '*', 'name'))

_RUN_CHAT_OUTPUT_CONTROLS = (('conversation_id',), ('revision',))


def _output_snapshot(value):
    """Copy only bounded built-in JSON values; tuples keep old JSON semantics."""
    nodes = size = 0
    active = set()
    def walk(item, depth=0):
        nonlocal nodes, size
        nodes += 1
        if nodes > MAX_RESPONSE_NODES or depth > MAX_RESPONSE_DEPTH:
            raise ValueError()
        kind = type(item)
        if kind is str:
            if len(item) > MAX_TEXT_BYTES:
                raise ValueError()
            encoded_size = len(item.encode("utf-8"))
            size += encoded_size
            if encoded_size > MAX_TEXT_BYTES or size > MAX_RESPONSE_BYTES:
                raise ValueError()
            return item
        if item is None or kind is bool:
            return item
        if kind is int and item.bit_length() <= 4096:
            return item
        if kind is float and math.isfinite(item):
            return item
        if kind not in (dict, list, tuple) or id(item) in active:
            raise ValueError()
        if len(item) * (2 if kind is dict else 1) > MAX_RESPONSE_NODES - nodes:
            raise ValueError()
        active.add(id(item))
        try:
            if kind in (list, tuple):
                return [walk(child, depth + 1) for child in item]
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError()
                result[walk(key, depth + 1)] = walk(child, depth + 1)
            return result
        finally:
            active.remove(id(item))
    return walk(value)


def _same_output_shape(before, after):
    if type(before) is not type(after):
        return False
    kind = type(before)
    if kind is dict:
        return (list(before) == list(after) and
                all(_same_output_shape(before[key], after[key]) for key in before))
    if kind is list:
        return (len(before) == len(after) and
                all(_same_output_shape(left, right) for left, right in zip(before, after)))
    if kind is float and before == 0 and after == 0:
        return math.copysign(1.0, before) == math.copysign(1.0, after)
    return kind is str or before == after


def _same_output_value(before, after):
    if not _same_output_shape(before, after):
        return False
    kind = type(before)
    if kind is dict:
        return all(_same_output_value(before[key], after[key]) for key in before)
    if kind is list:
        return all(_same_output_value(left, right) for left, right in zip(before, after))
    return before == after


def _require_output_control(before, after, path):
    if not path:
        if not _same_output_value(before, after):
            raise ValueError()
        return
    part, *rest = path
    if part == "*":
        if type(before) is not list:
            raise ValueError()
        for left, right in zip(before, after):
            _require_output_control(left, right, rest)
    elif type(before) is dict and part in before:
        _require_output_control(before[part], after[part], rest)


def _public_response(value, controls=()):
    try:
        snapshot = _output_snapshot(value)
        output = json.loads(json_bytes(public_payload(snapshot)))
        if type(output) is not dict or not _same_output_shape(snapshot, output):
            raise ValueError()
        for path in controls:
            _require_output_control(snapshot, output, path)
        return output
    except Exception:
        raise ValueError() from None


def _emit_log(consumer, message):
    try:
        text = clean_text(message)
        if type(text) is not str or len(text.encode("utf-8")) > 16 * 1024:
            return
        expected = {"message": text}
        output = json.loads(json_bytes(expected))
        if not _same_output_value(expected, output):
            return
        safe_text = output["message"]
    except Exception:
        return
    consumer(safe_text)


def _emit_progress(consumer, percent, message):
    try:
        if percent is not None and not (
                type(percent) is int and percent.bit_length() <= 4096 or
                type(percent) is float and math.isfinite(percent)):
            return
        text = clean_text(message)
        if type(text) is not str or len(text.encode("utf-8")) > 16 * 1024:
            return
        expected = {"percent": percent, "message": text}
        output = json.loads(json_bytes(expected))
        if not _same_output_value(expected, output):
            return
        safe_percent, safe_text = output["percent"], output["message"]
    except Exception:
        return
    consumer(safe_percent, safe_text)


def _ts(value) -> str:
    try:
        return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def _saved_dir() -> Path:
    return Path(get_export_subdir("livestream_summary"))


def _saved_files(root: Path):
    """按年月子目录和旧根目录列出总结文件（只读，不跟随链接）。"""
    rows = []
    try:
        top = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return rows
    for path in top:
        if path.is_dir() and not path.is_symlink() and path.name[:4].isdigit() and path.name[4:5] == "-":
            try:
                rows.extend(child for child in path.iterdir()
                            if child.is_file() and not child.is_symlink())
            except OSError:
                continue
        elif path.is_file() and not path.is_symlink():
            rows.append(path)
    return rows


def _source_rels(value) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > 2000:
        raise ValueError("请选择有效的转录来源组")
    for rel in value:
        if (not isinstance(rel, str) or not rel.strip() or len(rel) > 4096
                or rel.startswith(("/", "\\")) or ":" in rel
                or ".." in Path(rel).parts):
            raise ValueError("转录文件路径无效")
    return list(value)


def _summary_group(payload: dict, cancel=None):
    cfg = load_convert_config()
    work = str(cfg.get("work_dir") or "").strip()
    rels = _source_rels(payload.get("rels") if "rels" in payload else
                        [payload.get("rel")])
    selection_mode = payload.get("selection_mode", "handoff")
    key = payload.get("expected_key")
    fingerprint = payload.get("expected_fingerprint")
    if selection_mode not in ("handoff", "scan"):
        raise ValueError("转录来源选择无效，请重新选择")
    if key is not None and (not isinstance(key, str) or not key or len(key) > 256):
        raise ValueError("转录来源标识无效，请重新选择")
    if fingerprint is not None and (not isinstance(fingerprint, str)
            or len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint)):
        raise ValueError("转录来源校验无效，请重新选择")
    if selection_mode == "scan":
        if not key or not fingerprint:
            raise ValueError("请刷新后重新选择转录来源组")
        group = next((item for item in sources.discover_groups(work, cancel=cancel)
                      if item.key == key), None)
        if (group is None or group.fingerprint != fingerprint
                or list(group.input_rels) != rels):
            raise ValueError("转录来源已变化，请重新选择后再开始总结")
        return group
    return sources.resolve_group(work, rels, expected_key=key,
                                 expected_fingerprint=fingerprint, cancel=cancel)


def overview(rel: str = "", rels=None) -> dict:
    if not isinstance(rel, str) or len(rel) > 4096:
        raise ValueError("转录文件路径无效")
    cfg = load_convert_config()
    work = str(cfg.get("work_dir") or "").strip()
    if rels is not None or rel:
        groups = sources.group_sources(work, _source_rels(rels if rels is not None else [rel]))
    else:
        groups = sources.discover_groups(work) if work else []
    group_dtos = [group.to_dict() for group in groups]
    transcripts = [dict(item) for group in groups for item in group.sources]
    saved = []
    out_dir = _saved_dir()
    if out_dir.is_dir():
        for path in sorted(_saved_files(out_dir),
                           key=lambda item: item.stat().st_mtime
                           if item.is_file() else 0, reverse=True):
            if not path.is_file() or path.suffix.lower() not in (".txt", ".md"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            saved.append({
                "name": path.relative_to(out_dir).as_posix(),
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
    return _public_response({
        "work_dir_set": bool(work),
        "transcripts": transcripts,
        "groups": group_dtos,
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
    }, controls=_OVERVIEW_OUTPUT_CONTROLS)


def saved_text(name: str) -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("缺少文件名")
    root = _saved_dir().resolve()
    target = (root / name).resolve()
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise ValueError("文件不在总结目录内") from exc
    if (len(relative.parts) > 2 or any(part in (".", "..") for part in relative.parts)
            or not target.is_file() or target.suffix.lower() not in (".txt", ".md")):
        raise ValueError("总结文件不存在")
    try:
        if target.stat().st_size > _MAX_TEXT:
            raise ValueError("总结文件超过 512KB，请到桌面端查看")
        text = target.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        raise ValueError("总结文件读取失败") from exc
    return _public_response({"name": target.name, "source_name": target.name, "text": text}, controls=_SAVED_TEXT_OUTPUT_CONTROLS)


def conversation_list(query="", offset=0, limit=30) -> dict:
    query = str(query or "").strip()
    if len(query) > 300:
        raise ValueError("搜索关键词过长")
    return _public_response(conversations.list_conversations(
        query=query, offset=max(0, int(offset)), limit=max(1, min(100, int(limit)))), controls=_CONVERSATION_LIST_OUTPUT_CONTROLS)


def conversation_detail(conversation_id: str) -> dict:
    return _public_response(conversations.get_conversation(str(conversation_id or "").strip()), controls=_CONVERSATION_DETAIL_OUTPUT_CONTROLS)


def settings_snapshot() -> dict:
    settings = ls_config.load_settings()
    return _public_response({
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
    }, controls=_SETTINGS_SNAPSHOT_OUTPUT_CONTROLS)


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
    api_key = str(payload.get("api_key") or "").strip() if mode == "ai" else ""
    if api_key:
        # 先通过安全保存边界，避免加密拒绝时普通设置已经落盘。
        if not ls_config.save_api_key(api_key):
            raise ValueError("API Key 保存失败（本机加密存储不可用）")
    ls_config.save_settings(ls_config.Settings(
        base_url=base_url or ls_config.DEFAULT_BASE_URL,
        api_format=api_format,
        model=model,
        chunk_chars=current.chunk_chars,
        output_dir=current.output_dir,
        mode=mode,
        local=local,
    ))
    return _public_response({"settings": settings_snapshot(),
            "summary": "设置已保存" + ("（含新 API Key）" if api_key else "")}, controls=_SAVE_SETTINGS_OUTPUT_CONTROLS)


def test_connection(on_log=None, is_cancelled=None, on_progress=None) -> dict:
    settings = ls_config.load_settings()
    log = on_log or (lambda _message: None)
    cancel = _CancelFlag(is_cancelled or (lambda: False))
    def progress(percent, message):
        _emit_log(log, message)
        if on_progress:
            _emit_progress(on_progress, percent, message)
    with client_session(settings, cancel=cancel, progress=progress) as client:
        message = client.test_connection(cancel=cancel)
    return _public_response({"message": str(message or "连接正常"),
            "summary": "本地模型连接正常" if settings.mode == "local"
            else f"连接正常 · {settings.model}"})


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
    return _public_response(result, controls=_FETCH_MODELS_OUTPUT_CONTROLS)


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
    cancel = is_cancelled or (lambda: False)
    flag = _CancelFlag(cancel)
    if flag.is_set():
        raise CancelledError("已停止")
    group = _summary_group(payload, cancel=flag)
    selected = sources.read_group(group, cancel=flag)
    text, source_name = selected.text, selected.source_name
    folder = group.date
    _emit_log(log, f"开始总结（{ls_config.MODES[mode]}）：{group.label}")
    for index, item in enumerate(selected.sources, 1):
        _emit_log(log, f"来源 {index}/{len(selected.sources)}：{item['rel']}")

    def progress(stage: str, percent: int | None, message: str) -> None:
        if flag.is_set():
            raise CancelledError("已停止")
        _emit_log(log, f"{message}")
        if on_progress:
            _emit_progress(on_progress, percent, message)

    if mode == "rule":
        result = pipeline.run_rule(text, source_name, folder=folder)
    else:
        with client_session(settings, cancel=flag,
                            progress=lambda percent, message: progress(
                                "load", None, message)) as client:
            _emit_log(log, "读取完整转录，不分段、不截断")
            result = pipeline.run(
                text, source_name, client,
                progress=progress, cancel=flag,
                folder=folder,
                max_tokens=settings.local["max_tokens"] if mode == "local" else 8192)

    if flag.is_set():
        raise CancelledError("已停止")
    progress("save", None, "保存总结")
    if flag.is_set():
        raise CancelledError("已停止")
    stats = {**(result.stats or {}), **selected.stats}
    result.stats = stats
    conversation = conversations.save_summary(
        result, source_name, text, settings, cancel=flag)
    export_error = conversation.get("export_error") or ""
    if export_error:
        _emit_log(log, "会话已保存；TXT 导出失败，请查看历史会话")
    else:
        _emit_log(log, f"已保存：{conversation.get('export_name', '')}")
    if on_progress:
        _emit_progress(on_progress, 100, "已完成，会话已保存")

    summary = (f"完成：全文 · {stats.get('requests', 0)} 次请求"
               if mode != "rule" else f"完成：本地规则 · {stats.get('chars', 0)} 字")
    return _public_response({
        "name": conversation.get("export_name", ""),
        "conversation_id": conversation["id"],
        "revision": conversation["revision"],
        "source_name": source_name,
        "sources": list(selected.sources),
        "source_count": len(selected.sources),
        "date": group.date,
        "text": result.text,
        "stats": stats,
        "problems": list(result.problems or []),
        "mode": mode,
        "export_error": export_error,
        "summary": summary + (" · 会话已保存，TXT 导出失败"
                              if export_error else " · 会话与 TXT 已保存"),
    }, controls=_RUN_SUMMARY_OUTPUT_CONTROLS)


def run_chat(payload: dict, on_log=None, is_cancelled=None, on_progress=None) -> dict:
    log = on_log or (lambda _message: None)
    settings = ls_config.load_settings()
    mode = str(payload.get("mode") or settings.mode)
    if mode not in ("ai", "local"):
        raise ValueError("续聊需要选择模型接口或本地模型")
    settings = replace(settings, mode=mode)
    flag = _CancelFlag(is_cancelled or (lambda: False))

    def progress(_stage, percent, message):
        _emit_log(log, message)
        if on_progress:
            _emit_progress(on_progress, percent, message)

    detail = conversations.continue_conversation(
        str(payload.get("conversation_id") or ""),
        str(payload.get("text") or ""), settings,
        expected_revision=payload.get("revision"), cancel=flag, progress=progress)
    if on_progress:
        _emit_progress(on_progress, 100, "续聊完成，问答已保存")
    return _public_response({"conversation_id": detail["id"], "revision": detail["revision"],
            "summary": "续聊完成，问答已保存"}, controls=_RUN_CHAT_OUTPUT_CONTROLS)


class _CancelFlag:
    """把 is_cancelled 回调包装成 pipeline 需要的 is_set() 接口。"""

    def __init__(self, check):
        self._check = check

    def is_set(self) -> bool:
        return bool(self._check())

"""桌面票务操作。获取只更新列表缓存，入库与 JSON 导出共用单场归档流程。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re

import tickets
from . import config_manager, ticket_http, ticket_store
from .media_file_guard import locked_directory, valid_name
from .output_privacy import json_bytes


_EVENT_KINDS = {"damai": "damai_item", "showstart": "showstart_event",
                "bilibili_show": "bili_project"}


def event_url(event):
    """只打开当前演出本身的第一方 HTTPS 详情页。"""
    kind, event_id = tickets.detect_ticket_platform(event.url)
    if kind and kind == _EVENT_KINDS.get(event.platform) and event_id == event.event_id:
        return event.url.strip()
    return ""


def fetch_events(text, *, scope, platforms, cancelled, progress):
    selected = tickets.normalize_ticket_platforms(platforms)
    if (type(text) is not str or not text.strip() or len(text) > 4096
            or any(ord(c) < 32 or ord(c) == 127 for c in text) or scope not in ("recent", "all")):
        raise ValueError("请输入有效的演出链接或关键词")
    with ticket_http.scope(cancelled=cancelled):
        ticket_http.check()
        kind, _ = tickets.detect_ticket_platform(text)
        if kind:
            events = tickets.parse_ticket_url(text, scope=scope, platforms=selected)
            diag = {}
        elif "/" in text or ":" in text or len(text) > 256:
            raise ValueError("无法识别的票务链接")
        else:
            events, diag = tickets.search_tickets_by_keyword(
                text, scope=scope, platforms=selected, cancelled=cancelled, progress=progress)
    if not isinstance(events, (list, tuple)) or len(events) > 300:
        raise ValueError("票务查询结果超出范围")
    # 一个平台返回的残缺记录不应挡住其它有效场次，也不回显平台原始异常。
    issues = []
    for key, label in tickets.TICKET_PLATFORM_OPTIONS:
        message = diag.get(key)
        if not isinstance(message, str) or message in ("大麦无结果", "秀动全国无在售演出"):
            continue
        if "超时" in message:
            issues.append(f"{label}超时已跳过")
        elif "已退回关键词" in message:
            issues.append(f"{label}仅返回关键词结果")
        else:
            issues.append(f"{label}获取失败，可粘贴演出链接重试")
    valid = []
    for event in events:
        try:
            _check_event(event, selected)
        except ValueError:
            continue
        valid.append(event)
    if len(valid) != len(events):
        issues.append(f"已跳过 {len(events) - len(valid)} 条无效结果")
    try:
        tickets.save_latest_events(valid)
    except Exception:
        return valid, issues, True
    return valid, issues, False


def _check_event(event, selected):
    if (not isinstance(event, tickets.ShowEvent) or event.platform not in _EVENT_KINDS
            or tickets.ticket_platform_key(event.platform) not in selected
            or type(event.event_id) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", event.event_id)):
        raise ValueError("所选演出平台或标识无效")


@dataclass
class ArchiveResult:
    saved: dict = field(default_factory=dict)
    cached: int = 0
    failed: int = 0
    missing: int = 0
    stopped: bool = False
    requires_check: bool = False
    exported: bool = False

    def count_images(self, assets):
        self.missing += assets["failed"]


def _publish_json(path, events, details):
    rows, failures = [], []
    for key, event in events.items():
        row = event.to_dict()
        if key in details:
            row.update({k: v for k, v in details[key].to_dict().items() if k != "获取时间" and v})
        else:
            failures.append(f"{key[0]} / {key[1]} 详情未入库")
        rows.append(ticket_store.public_data(row))
    data = {"演出": rows, "导出告警": failures} if failures else rows
    with ticket_store.session(write=True, base=path.parent) as store:
        store.publish(path.name, json_bytes(data))


def _fetch_detail(event, platforms, progress):
    try:
        return tickets.fetch_ticket_detail(event, platforms=platforms)
    except ticket_http.TicketHTTPError as exc:
        # 只重试详情读取的临时网络错误。写入开始后不自动重试。
        if exc.kind != "NetworkError":
            raise
        progress("演出详情获取失败，5 秒后重试")
        ticket_http.pause(5)
        return tickets.fetch_ticket_detail(event, platforms=platforms)


def archive_events(events, cache, *, platforms, cancelled, progress, json_path=None):
    selected = tickets.normalize_ticket_platforms(platforms)
    if not 1 <= len(events) <= 300:
        raise ValueError("请选择 1 至 300 场演出")
    unique = {}
    for ev in events:
        _check_event(ev, selected)
        key = ev.platform, ev.event_id
        if key in cache and (cache[key].platform, cache[key].event_id) != key:
            raise ValueError("已保存的演出资料与当前选择不一致")
        unique.setdefault(key, ev)
    path = Path(json_path) if json_path else None
    if path:
        if (not path.is_absolute() or not valid_name(path.name) or path.suffix.lower() != ".json"
                or path.name.lower() in ("_latest.json", "event.json")):
            raise ValueError("请选择新的 JSON 文件")
        with locked_directory(path.parent) as directory:
            if directory.check(path.name, missing_ok=True):
                raise ValueError("文件已存在，请选择新的 JSON 文件")

    todo = [ev for key, ev in unique.items() if key not in cache]
    result = ArchiveResult(cached=len(unique) - len(todo))
    # 保持列表缓存、分享图与票务存储共用的「票务演出」根目录。
    base = config_manager.export_named_category_path("票务演出", config_manager.configured_export_root())
    for index, ev in enumerate(todo, 1):
        try:
            with ticket_http.scope(cancelled=cancelled):
                ticket_http.check()
                if index > 1:
                    ticket_http.pause(1.5)
                progress(f"正在入库 {index}/{len(todo)}")
                detail = _fetch_detail(ev, selected, progress)
        except ticket_http.TicketCancelled:
            result.stopped = True
            break
        except Exception:
            result.failed += 1
            continue
        # 当前场次开始落盘后等写入方给出回执，避免停止信号把已完成的档案误报为失败。
        try:
            tickets.download_event_images(detail, base, on_result=result.count_images)
        except Exception:
            result.requires_check = True
            break
        result.saved[(ev.platform, ev.event_id)] = detail
    result.stopped = result.stopped or cancelled()
    if path and not result.stopped and not result.requires_check:
        try:
            _publish_json(path, unique, {**cache, **result.saved})
            result.exported = True
        except Exception:
            result.requires_check = True
    return result

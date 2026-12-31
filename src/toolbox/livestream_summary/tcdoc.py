"""直播总结 → 腾讯文档直播记录 AI 摘要（Qt-free 共享用例）。

只修改固定文档、固定子表中预览时确认的既有行及单个文本列。
预览在进程内短期保存旧值、字段与账号身份的摘要，不新增业务存储；
云端唯一写入方仍为 LocalImportClient，写入互斥沿用既有 owner。
桌面及 WebUI 各自进程持有预览，不共享页面状态或保存认证信息。

本入口不接入「同步前刷新」（2026-12-14 用户明确）：预览即实时读取云端
字段与记录，旧摘要取自同一次读取；写入前在同一写入锁内重读所选行并按
指纹比对，写后读回核对。因此不再要求中间层三步刷新凭证，也不受其
作废影响；其它上传 / 行级修改入口的刷新门禁不变。
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time

from toolbox import livestream_summary_rule as rule
from toolbox.tcdoc.import_local import (
    ImportErrorDetail, LocalImportClient, ManagedAuth, UnknownWriteResult,
)
from toolbox.tcdoc.openapi import display_value, encode_value, normalize_fields
from toolbox.tcdoc.proofreading import changes, dispatch

log = logging.getLogger(__name__)

DOC_NAME = "封茗囧菌数据汇总库"
DOC_KEY = "DRnd3bkhkQUR1aEJr"
TAB_NAME = "直播记录"
TAB_ID = "ss_1xgstm"
FIELD_NAME = "AI 摘要"
TEXT_TYPES = frozenset({1, 7, 16})
PREVIEW_TTL = 30 * 60
MAX_PREVIEWS = 8
MAX_TEXT_CHARS = 512 * 1024
_ROW_FIELDS = ("直播标题", "开始时间", "直播账户", "直播平台")
_previews: dict[str, dict] = {}
_preview_lock = threading.Lock()


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")).hexdigest()


def _read_auth() -> str:
    import auth
    return auth.get_cookie("tcdoc_openapi") or ""


def _client() -> LocalImportClient:
    try:
        client = LocalImportClient(ManagedAuth(_read_auth), DOC_KEY, TAB_ID)
        client.connect()
        return client
    except ImportErrorDetail:
        raise ValueError("连接腾讯文档失败：需要有效登录及文档访问权限，请检查后重试") from None
    except Exception:
        raise ValueError("连接腾讯文档失败，请检查网络后重试") from None


def _identity(client) -> str:
    try:
        return _digest(client.auth.headers())
    except Exception:
        raise ValueError("登录状态已变化，请重新预览后重试") from None


def _field(fields: list[dict], title: str, *, required: bool = False):
    matches = [field for field in fields if field.get("fieldTitle") == title]
    if len(matches) > 1 or (required and len(matches) != 1):
        raise ValueError(f"腾讯文档「{title}」列无法唯一识别，请检查表格后重试")
    return matches[0] if matches else None


def _value(record: dict, field: dict | None):
    if field is None:
        return None
    values = record.get("values") or {}
    if not isinstance(values, dict):
        raise ValueError("直播记录字段值格式无效，请刷新后重试")
    return values.get(field["fieldTitle"], values.get(str(field.get("fieldID") or "")))


def _read(client) -> tuple[list[dict], list[dict]]:
    if client.doc_key != DOC_KEY or client.tab_id != TAB_ID:
        raise ValueError("只允许写入直播记录表的 AI 摘要")
    try:
        fields = normalize_fields(client.get_fields())
        records = client.get_records()
    except ImportErrorDetail as exc:
        raise ValueError(str(exc)) from None
    except Exception:
        raise ValueError("读取腾讯文档失败，请检查网络后重新预览") from None
    target = _field(fields, FIELD_NAME, required=True)
    for title in (FIELD_NAME, *_ROW_FIELDS):
        field = _field(fields, title)
        try:
            kind = int((field or {}).get("fieldType") or 0)
        except (ValueError, TypeError):
            raise ValueError("腾讯文档列类型无法识别，请检查表格后重试") from None
        if title == FIELD_NAME and (not field.get("fieldID") or kind not in TEXT_TYPES):
            raise ValueError("腾讯文档「AI 摘要」不是支持写入的文本列，已停止")
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise ValueError("直播记录清单格式无效，请刷新后重试")
    ids = [str(row.get("recordID") or "") for row in records]
    if any(not rid for rid in ids) or len(set(ids)) != len(ids):
        raise ValueError("直播记录缺少唯一记录标识，请刷新后重试")
    for row in records:
        _value(row, target)
    return fields, records


def _fingerprint(fields: list[dict], record: dict) -> str:
    used = [_field(fields, title) for title in (FIELD_NAME, *_ROW_FIELDS)]
    return _digest({
        "fields": used,
        "values": [_value(record, field) for field in used],
    })


def _same_text(left, right) -> bool:
    """比对写入内容与云端读回文本，忽略空白差异。

    文本列读回时平台可能按段落分段返回，换行 / 行尾空格会丢失；只按空白
    差异判定"未写入"会误报未知结果，因此比对前去掉全部空白字符。
    """
    def norm(value) -> str:
        return "".join(str(value or "").split())
    return norm(left) == norm(right)


def _write_check() -> dict:
    """本入口的写入条件：不再依赖「同步前刷新」。

    预览已实时读取云端，写入前在锁内重读并按指纹比对，写后逐次读回；
    中间层刷新凭证的作废 / 过期与本入口无关，避免「先上传再转发」被锁。
    """
    return {"allowed": True,
            "message": "本次预览已实时读取云端；写入只改所选行的 AI 摘要"}


def _prune(now: float) -> None:
    for key, item in list(_previews.items()):
        if now - item["created"] >= PREVIEW_TTL:
            del _previews[key]


def prepare(text: str, source_name: str = "", query: str = "") -> dict:
    """实时读取候选和旧摘要；日期决定排序并把最匹配的候选交给界面自动选中。"""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("还没有可转发的总结，请先生成并核对结果")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("总结超过 512K 字符，请缩短后重试")
    if not isinstance(source_name, str) or len(source_name) > 2048:
        raise ValueError("转录文件名无效，请重新选择文件")
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("检索文字不能超过 200 字符")
    text = text.strip()
    query = query.strip().casefold()
    client = _client()
    identity = _identity(client)
    fields, records = _read(client)
    target = _field(fields, FIELD_NAME, required=True)
    preferred, _ = rule.extract_date(source_name, "")
    preferred = f"{preferred[:4]}-{preferred[4:6]}-{preferred[6:8]}" if preferred else ""
    rows, fingerprints = [], {}
    for record in records:
        rid = str(record["recordID"])
        shown = {title: display_value(_field(fields, title) or {},
                                      _value(record, _field(fields, title)))
                 for title in _ROW_FIELDS}
        item = {"record_id": rid, "title": shown["直播标题"],
                "date": shown["开始时间"], "account": shown["直播账户"],
                "platform": shown["直播平台"],
                "old_value": display_value(target, _value(record, target))}
        if query and query not in " ".join(
                str(item[key]) for key in ("record_id", "title", "date", "account", "platform")
        ).casefold():
            continue
        item["label"] = " · ".join(value for value in (
            item["date"], item["title"], item["account"], item["platform"], rid) if value)
        rows.append(item)
        fingerprints[rid] = _fingerprint(fields, record)
    rows.sort(key=lambda item: (bool(preferred) and item["date"][:10] == preferred,
                                item["date"], item["record_id"]), reverse=True)
    checked = dispatch.review(DOC_KEY, TAB_ID, 'summary', changes.summary_basis(text, fingerprints))
    preview_id = secrets.token_urlsafe(24)
    with _preview_lock:
        now = time.monotonic()
        _prune(now)
        while len(_previews) >= MAX_PREVIEWS:
            del _previews[next(iter(_previews))]
        _previews[preview_id] = {"created": now, "text": text, "review": checked,
                                 "identity": identity, "rows": fingerprints}
    return {"preview_id": preview_id, "doc_name": DOC_NAME, "doc_key": DOC_KEY,
            "tab_name": TAB_NAME, "tab_id": TAB_ID, "field": FIELD_NAME,
            "new_value": text, "rows": rows, "preferred_date": preferred,
            "write_check": _write_check()}


def apply(preview_id: str, record_id: str, confirmed: bool = False) -> dict:
    """消费一次预览，只改选中行；不重试任何可能已提交的写请求。"""
    if confirmed is not True:
        raise ValueError("请先核对旧摘要与新摘要并确认转发")
    with _preview_lock:
        _prune(time.monotonic())
        preview = _previews.pop(str(preview_id or ""), None)
    rid = str(record_id or "").strip()
    if preview is None:
        raise ValueError("转发预览已过期或已使用，请重新预览")
    if not rid or rid not in preview["rows"]:
        raise ValueError("请选择本次预览中的直播记录")
    client = _client()
    if _identity(client) != preview["identity"]:
        raise ValueError("登录状态已变化，请重新预览后重试")
    from toolbox.tcdoc import import_pending
    base = {"doc_name": DOC_NAME, "doc_key": DOC_KEY, "tab_name": TAB_NAME,
            "tab_id": TAB_ID, "field": FIELD_NAME, "record_id": rid}
    with import_pending._write_lock():
        fields, records = _read(client)
        if _identity(client) != preview["identity"]:
            raise ValueError("登录状态已变化，请重新预览后重试")
        selected = next((row for row in records if str(row["recordID"]) == rid), None)
        if selected is None or _fingerprint(fields, selected) != preview["rows"][rid]:
            raise ValueError("该直播记录或字段在预览后已变化，未写入；请重新预览并核对")
        target = _field(fields, FIELD_NAME, required=True)
        current = display_value(target, _value(selected, target))
        if _same_text(current, preview["text"]):
            log.info("摘要转发：云端已与总结一致，跳过写入 record_id=%s", rid)
            return {**base, "verified": True, "updated": 0, "skipped": 1,
                    "summary": "云端 AI 摘要已与总结一致，已跳过重复转发"}
        ok, encoded = encode_value(target, preview["text"])
        if not ok or encoded is None:
            raise ValueError("AI 摘要内容无法写入，请重新生成并核对总结")
        try:
            basis = changes.summary_basis(preview['text'], preview['rows'])
            values = {FIELD_NAME: encoded}
            with dispatch.sending(client, preview['review'], basis, dispatch.row_update(rid, values)):
                client.update_record(rid, values)
            # 提交后任何读取失败或不一致都属于未知结果，不能再次尝试写入。
            try:
                after_fields, after_records = _read(client)
                after_target = _field(after_fields, FIELD_NAME, required=True)
                after = next((row for row in after_records if str(row["recordID"]) == rid), None)
                after_text = display_value(
                    after_target, _value(after, after_target)) if after is not None else ""
                if (after is None or after_target != target
                        or not _same_text(after_text, preview["text"])):
                    log.warning(
                        "摘要转发：读回与写入不一致 record_id=%s 期望 %d 字 / 读回 %d 字",
                        rid, len(str(preview["text"])), len(str(after_text)))
                    raise UnknownWriteResult("AI 摘要读回内容不一致")
            except Exception:
                raise UnknownWriteResult("AI 摘要写入后无法确认读回结果") from None
        except UnknownWriteResult:
            log.warning("摘要转发：结果未确认 record_id=%s，不自动重试", rid)
            return {**base, "verified": False, "updated": 0,
                    "unknown_record_outcome": True,
                    "summary": "转发结果未能确认，已停止且不会自动重试；请到腾讯文档核对该直播记录"}
        except ImportErrorDetail as exc:
            log.warning("摘要转发：写入被拒绝 record_id=%s error=%s", rid, exc)
            raise ValueError(f"转发 AI 摘要失败：{exc}；请重新预览后再操作") from None
        except Exception as exc:  # noqa: BLE001 - 结果未知一律停止，不重试
            log.warning("摘要转发：写入异常 record_id=%s error=%s", rid, type(exc).__name__)
            return {**base, "verified": False, "updated": 0,
                    "unknown_record_outcome": True,
                    "summary": "转发结果未能确认，已停止且不会自动重试；请到腾讯文档核对该直播记录"}
    log.info("摘要转发：写入并读回一致 record_id=%s", rid)
    return {**base, "verified": True, "updated": 1,
            "summary": "已转发至直播记录的 AI 摘要，并读回核对一致"}

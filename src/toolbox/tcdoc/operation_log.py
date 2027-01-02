"""腾讯文档 · 操作记录（只读 HTTP 拉取 + 本地 JSON/文本存档）。

数据来源：`GET https://docs.qq.com/cgi-go/padinfo/get_version_record`
（参数 globalPadId / page / xsrf，需要登录态；每页 20 条，只读分页）。

存档 owner：本模块是 `download/腾讯文档数据/操作记录/` 的唯一写入方。
每个文档写两份文件（文件名主干 = config.doc_stem(doc)）：
- `<主干>.json`：只读拉取留用结构（doc_key / name / title / pad_id /
  global_pad_id / source / pages / nums / record_count / time_min / time_max /
  fetched_at / complete / authors / records[]）；
- `<主干>.txt`：同序文本列表（表头说明 + 序号 / 时间 / 操作人 / 操作）。

本模块只读云端操作记录，不调用任何删除、还原、修改类接口；写入仅限本地
存档目录的原子替换（临时文件 + fsync + os.replace），路径经 storage_guard
校验。schema 版本：1（与 2027-01-02 留用的只读拉取 JSON 兼容）。
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from . import config
from . import http_api
from . import pull_layers
from . import storage_guard as guard

CST = timezone(timedelta(hours=8))
ENTRY_URL = "https://docs.qq.com/cgi-go/padinfo/get_version_record"
SOURCE = "GET https://docs.qq.com/cgi-go/padinfo/get_version_record"
MAX_RECORDS = 20_000
MAX_AUTHORS = 2_000
MAX_NUMS = 1_000_000
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_PAGES = http_api.MAX_REQUESTS
_MAX_TIME_MS = 253402300799999  # 9999-12-31 23:59:59.999（毫秒，北京时间上界）
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_GLOBAL_PAD_RE = re.compile(r"[0-9]{1,20}\$[A-Za-z0-9_-]{1,256}\Z")

_FILE_TYPE = {
    0: "文档", 1: "PPT文稿", 2: "Word文档", 3: "Excel工作表", 4: "TXT文件",
    5: "PDF文件", 6: "音频文件", 7: "视频文件", 8: "压缩包", 9: "OFD文件",
}

_RECORD_TYPES = {
    0: "RECORD_TYPE_USER_NEW", 1: "RECORD_TYPE_MAKE_COPY", 2: "RECORD_TYPE_EXPORT_PAD",
    3: "RECORD_TYPE_LONGPIC", 4: "RECORD_TYPE_TEMPLATE", 5: "RECORD_TYPE_PRINT_PAD",
    6: "RECORD_TYPE_COPY_FULL_TEXT", 7: "RECORD_TYPE_IMPORT_PAD",
    8: "RECORD_TYPE_NEW_CREATE", 9: "RECORD_TYPE_NEW_CREATE_FROM_DRIVE",
    10: "RECORD_TYPE_NEW_CREATE_FROM_COPY", 11: "RECORD_TYPE_NEW_CREATE_FROM_TEMPLATE",
    12: "RECORD_TYPE_EXPORT_TO_DRIVE", 13: "RECORD_TYPE_FORM_TO_SHEET",
    14: "RECORD_TYPE_UPLOAD_PAD", 15: "RECORD_TYPE_DOWNLOAD_PAD",
    16: "RECORD_TYPE_EXPORT_DRIVE_PDF", 17: "RECORD_TYPE_EXPORT_LOCAL_PDF",
    18: "RECORD_TYPE_LOCAL_LINK", 20: "RECORD_TYPE_PUBLISH",
    21: "RECORD_TYPE_IMPORT_FROM_DRIVE", 22: "RECORD_TYPE_PDF_EXPORTED_FROM_DOC",
    23: "RECORD_TYPE_PDF_EXPORTED_FROM_SHEET", 24: "RECORD_TYPE_PDF_EXPORTED_FROM_SLIDE",
    25: "RECORD_TYPE_CONVERT_TO_ONLINE_DOC", 26: "RECORD_TYPE_NEW_VERSION",
    27: "RECORD_TYPE_CONVERT_TO_ONLINE_SHEET", 28: "RECORD_TYPE_CONVERT_TO_ONLINE_SLIDES",
    29: "RECORD_TYPE_MAKE_COPY_FROM_VERSION", 30: "RECORD_TYPE_EXPORT_PAD_FROM_VERSION",
}

_ACTION_TEXT = {
    0: "创建此文档", 1: "生成一份副本", 2: "导出一份{ft}到本地", 3: "生成一张图片",
    4: "将此文档保存为模板", 5: "打印此文档", 6: "复制全文",
    7: "通过导入一份{ft}来创建此文档", 8: "创建此文档",
    9: "通过导入一份{ft}来创建此文档", 10: "创建此文档", 11: "通过模板来创建此文档",
    12: "导出一份{ft}", 13: "通过收集表来创建此文档",
    14: "通过上传一份{ft}来创建此文档", 15: "下载了{ft}到本地", 16: "导出为云端PDF",
    17: "导出PDF到本地", 18: "生成本地快捷方式", 20: "将文档发布为网页",
    21: "通过导入一份{ft}来创建此文档", 22: "从WORD来创建此文档",
    23: "从Excel来创建此文档", 24: "从PPT来创建此文档", 25: "转为在线文档",
    26: "保存了一份版本「{alias}」", 27: "转为在线表格", 28: "转为在线幻灯片",
    29: "对版本「{alias}」生成副本", 30: "导出了版本「{alias}」到本地",
}


class OperationLogError(RuntimeError):
    """操作记录抓取或本地存档失败（不包含任何凭据）。"""


class OperationLogCancelled(RuntimeError):
    """操作记录抓取在落盘前被取消；本地旧存档保持不变。"""


def _check_active():
    scope = http_api._JOB_IDENTITY.get()
    if scope is not None:
        scope.check()


def _emit(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except (http_api.SessionStopped, OperationLogCancelled):
            raise
        except Exception:  # noqa: BLE001 - 状态回调不允许影响只读采集
            _check_active()


def _doc_key(doc) -> str:
    if type(doc) is not dict:
        raise OperationLogError("文档参数不可用")
    key = doc.get("key")
    if type(key) is not str or _KEY_RE.fullmatch(key) is None:
        raise OperationLogError("文档标识无效，请重新选择文档")
    return key


def _doc_name(doc, key: str) -> str:
    name = doc.get("name")
    if type(name) is not str or not name.strip() or len(name) > 512:
        return key
    return name


def _ts_text(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, CST).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def action_text(record: dict) -> str:
    """操作类型 + 文件类型 + 版本名 → 与腾讯文档面板一致的中文动作。"""
    template = _ACTION_TEXT.get(record.get("recordType"))
    if template is None:
        return "执行了操作"
    return template.format(
        ft=_FILE_TYPE.get(record.get("fileType"), "文件"),
        alias=str(record.get("alias") or ""),
    )


def _raw_text(item: dict, name: str, limit: int) -> str:
    value = item.get(name)
    if value is None:
        return ""
    if type(value) is not str or len(value) > limit:
        raise ValueError
    return value


def _normalize_raw_record(item) -> dict:
    if type(item) is not dict:
        raise ValueError
    return {
        "v": http_api._integer(item.get("v"), minimum=0, maximum=2 ** 31 - 1),
        "recordId": http_api._integer(item.get("recordId"), minimum=0, maximum=2 ** 63 - 1),
        "rev": http_api._integer(item.get("rev"), minimum=0, maximum=2 ** 63 - 1),
        "time": http_api._integer(item.get("time"), minimum=0, maximum=_MAX_TIME_MS),
        "creator": _raw_text(item, "creator", 128),
        "url": _raw_text(item, "url", 4096),
        "alias": _raw_text(item, "alias", 1024),
        "recordType": http_api._integer(item.get("recordType"), minimum=0, maximum=1023),
        "fileType": http_api._integer(
            0 if item.get("fileType") is None else item.get("fileType"),
            minimum=0, maximum=1023),
        "d": _raw_text(item, "d", 64),
    }


def _normalize_page(data, page: int) -> dict:
    """校验一页响应并收敛为内部数据结构；结构异常一律终止采集。"""
    try:
        if type(data) is not dict:
            raise ValueError
        payload = data.get("data")
        if type(payload) is not dict:
            raise ValueError
        raw_records = payload.get("records")
        if raw_records is None:
            raw_records = []
        if type(raw_records) is not list:
            raise ValueError
        pages = http_api._integer(payload.get("pages", 0), minimum=0, maximum=MAX_PAGES)
        echo = payload.get("page")
        if echo is not None and http_api._integer(
                echo, minimum=1, maximum=MAX_PAGES) != page:
            raise ValueError
        nums = http_api._integer(
            payload.get("nums", len(raw_records)), minimum=0, maximum=MAX_NUMS)
        raw_creators = payload.get("creators")
        if raw_creators is None:
            raw_creators = {}
        if type(raw_creators) is not dict or len(raw_creators) > 5000:
            raise ValueError
        authors = {}
        for cid, info in raw_creators.items():
            if type(cid) is not str or not 0 < len(cid) <= 128 or type(info) is not dict:
                raise ValueError
            name = info.get("name")
            corp = info.get("corp_name")
            name = "" if name is None else name
            corp = "" if corp is None else corp
            if (type(name) is not str or len(name) > 512
                    or type(corp) is not str or len(corp) > 512):
                raise ValueError
            authors[cid] = {"name": name, "corp_name": corp}
        records = [_normalize_raw_record(item) for item in raw_records]
        return {"records": records, "pages": pages, "nums": nums, "authors": authors}
    except http_api.SessionStopped:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise http_api.SessionStopped("操作记录结构不可用，采集已停止") from None


def _fetch_page(client, doc: dict, global_pad: str, page: int, xsrf: str) -> dict:
    url = f"{ENTRY_URL}?{urlencode({'globalPadId': global_pad, 'page': page, 'xsrf': xsrf})}"
    try:
        data = http_api._get_json(client, url, doc)
    except http_api.SessionStopped:
        raise
    except http_api.HttpError:
        raise OperationLogError(f"第 {page} 页拉取失败") from None
    code = data.get("retcode")
    if code not in (0, None):
        code = http_api._integer(code, minimum=-(2 ** 31), maximum=2 ** 31 - 1)
        raise OperationLogError(f"第 {page} 页操作记录接口返回错误（代码 {code}）")
    return data


def _authors_from_raw(authors: dict) -> dict:
    if type(authors) is not dict:
        raise OperationLogError("操作记录保存参数不可用")
    out = {}
    for cid, info in authors.items():
        if type(cid) is not str or not 0 < len(cid) <= 128 or type(info) is not dict:
            raise OperationLogError("操作记录保存参数不可用")
        name = info.get("name", "")
        corp = info.get("corp_name", "")
        if (type(name) is not str or len(name) > 512
                or type(corp) is not str or len(corp) > 512):
            raise OperationLogError("操作记录保存参数不可用")
        out[cid] = {"name": name, "corp_name": corp}
    if len(out) > MAX_AUTHORS:
        raise OperationLogError("操作记录作者数超出单次处理限制")
    return out


def collect(doc: dict, on_status=None, max_pages: int | None = None,
            cancelled=None) -> dict:
    """只读拉取该文档全部操作记录（最新在前），返回待保存 DTO。

    cancelled 为可选无参回调；返回 True 时在下一页请求前抛出
    OperationLogCancelled，不写任何本地文件。
    """
    pull_layers.require("operation_log.collect", pull_layers.HTTP)
    key = _doc_key(doc)
    name = _doc_name(doc, key)
    if max_pages is not None and (type(max_pages) is not int
                                  or not 1 <= max_pages <= MAX_PAGES):
        raise OperationLogError("操作记录页数限制无效")
    if cancelled is not None and not callable(cancelled):
        raise OperationLogError("操作记录取消回调无效")
    jar, xsrf = http_api._login_fields()
    _emit(on_status, "正在读取文档信息…")
    with http_api._client(jar) as client:
        sk = http_api.doc_skeleton(client, doc)
        pad_id = str(sk.get("pad_id") or "")
        if not pad_id:
            raise OperationLogError("文档骨架里没有 padId（可能无权限 / 文档已删除）")
        domain_id = str(sk.get("domain_id") or "300000000")
        global_pad = f"{domain_id}${pad_id}"
        if _GLOBAL_PAD_RE.fullmatch(global_pad) is None:
            raise http_api.SessionStopped("操作记录请求参数不可用")
        title = str(sk.get("title") or name)

        pages = 0
        nums = 0
        authors: dict = {}
        raw_records: list[dict] = []
        seen: set[int] = set()
        complete = True
        page = 1
        while True:
            if cancelled is not None:
                _check_active()
                if cancelled():
                    raise OperationLogCancelled("操作记录抓取已取消")
            attempts = 1 if page == 1 else 3
            last_err: OperationLogError | None = None
            payload = None
            for attempt in range(attempts):
                try:
                    data = _fetch_page(client, doc, global_pad, page, xsrf)
                    payload = _normalize_page(data, page)
                    last_err = None
                    break
                except OperationLogCancelled:
                    raise
                except OperationLogError as exc:
                    last_err = exc
                    if attempt + 1 < attempts:
                        time.sleep(0.8 * (attempt + 1))
            if last_err is not None or payload is None:
                raise last_err or OperationLogError(f"第 {page} 页拉取失败")
            if page == 1:
                pages = payload["pages"]
                nums = payload["nums"]
                if pages:
                    _emit(on_status, f"共 {pages} 页 / {nums} 条操作记录，正在读取第 1/{pages} 页…")
                else:
                    _emit(on_status, "该文档没有可读取的操作记录")
            else:
                pages = max(pages, payload["pages"])
                nums = max(nums, payload["nums"])
            for cid, info in payload["authors"].items():
                authors.setdefault(cid, info)
            if len(authors) > MAX_AUTHORS:
                raise OperationLogError("操作记录作者数超出单次处理限制")
            hit_cap = False
            for item in payload["records"]:
                if item["recordId"] in seen:
                    continue
                seen.add(item["recordId"])
                raw_records.append(item)
                if len(raw_records) > MAX_RECORDS:
                    raw_records.pop()
                    seen.discard(item["recordId"])
                    complete = False
                    hit_cap = True
                    break
            client.check()
            if hit_cap or (len(raw_records) >= MAX_RECORDS
                           and (pages > page or nums > len(raw_records))):
                complete = False
                break
            if max_pages is not None and page >= max_pages:
                if page < pages or nums > len(raw_records):
                    complete = False
                break
            if page >= pages:
                break
            time.sleep(0.05)
            page += 1
            if page > 1 and pages >= 5 and (page % 5 == 0 or page == pages):
                _emit(on_status, f"正在读取操作记录第 {page}/{pages} 页…")

    if not complete:
        _emit(on_status, "操作记录已达单次读取上限，已保留最新部分")
    records: list[dict] = []
    for raw in raw_records:
        _check_active()
        author = authors.get(raw["creator"]) or {}
        records.append({
            "v": raw["v"], "recordId": raw["recordId"], "rev": raw["rev"],
            "time": raw["time"], "time_text": _ts_text(raw["time"]),
            "creator": raw["creator"],
            "creator_name": str(author.get("name") or ""),
            "recordType": raw["recordType"],
            "record_type": _RECORD_TYPES.get(raw["recordType"], ""),
            "fileType": raw["fileType"],
            "file_type": _FILE_TYPE.get(raw["fileType"], ""),
            "alias": raw["alias"], "url": raw["url"], "d": raw["d"],
            "text": action_text(raw),
        })
    records.sort(key=lambda row: (row["time"] or 0, row["v"] or 0), reverse=True)
    return {
        "doc_key": key, "name": name, "title": title,
        "pad_id": pad_id, "global_pad_id": global_pad,
        "source": SOURCE,
        "pages": pages, "nums": nums, "record_count": len(records),
        "time_min": records[-1]["time_text"] if records else "",
        "time_max": records[0]["time_text"] if records else "",
        "fetched_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "complete": bool(complete),
        "authors": _authors_from_raw(authors),
        "records": records,
    }


def _normalize_saved(data, key: str) -> dict:
    """校验存档结构并收敛字段；任何异常都转为固定安全文案。"""
    try:
        if type(data) is not dict or data.get("doc_key") != key:
            raise ValueError
        raw_records = data.get("records")
        if type(raw_records) is not list or len(raw_records) > MAX_RECORDS:
            raise ValueError
        text = lambda item, name, limit: _saved_text(item, name, limit)  # noqa: E731
        records = []
        for item in raw_records:
            if type(item) is not dict:
                raise ValueError
            records.append({
                "v": http_api._integer(item.get("v"), minimum=0, maximum=2 ** 31 - 1),
                "recordId": http_api._integer(item.get("recordId"), minimum=0, maximum=2 ** 63 - 1),
                "rev": http_api._integer(item.get("rev"), minimum=0, maximum=2 ** 63 - 1),
                "time": http_api._integer(item.get("time"), minimum=0, maximum=_MAX_TIME_MS),
                "time_text": text(item, "time_text", 32),
                "creator": text(item, "creator", 128),
                "creator_name": text(item, "creator_name", 512),
                "recordType": http_api._integer(item.get("recordType"), minimum=0, maximum=1023),
                "record_type": text(item, "record_type", 64),
                "fileType": http_api._integer(item.get("fileType", 0), minimum=0, maximum=1023),
                "file_type": text(item, "file_type", 32),
                "alias": text(item, "alias", 1024),
                "url": text(item, "url", 4096),
                "d": text(item, "d", 64),
                "text": text(item, "text", 512),
            })
        complete = data.get("complete", True)
        if type(complete) is not bool:
            raise ValueError
        pages = http_api._integer(data.get("pages", 0), minimum=0, maximum=MAX_PAGES)
        nums = http_api._integer(data.get("nums", len(records)), minimum=0, maximum=MAX_NUMS)
        record_count = http_api._integer(
            data.get("record_count", len(records)), minimum=0, maximum=MAX_RECORDS)
        meta = {
            "doc_key": key,
            "name": _saved_text(data, "name", 512) or key,
            "title": _saved_text(data, "title", 512) or key,
            "pad_id": _saved_text(data, "pad_id", 256),
            "global_pad_id": _saved_text(data, "global_pad_id", 300),
            "pages": pages, "nums": nums, "record_count": record_count,
            "time_min": _saved_text(data, "time_min", 32),
            "time_max": _saved_text(data, "time_max", 32),
            "fetched_at": _saved_text(data, "fetched_at", 32),
            "complete": complete,
        }
        return {"meta": meta, "records": records, "authors": data.get("authors")}
    except OperationLogError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError,
            http_api.SessionStopped):
        raise OperationLogError("操作记录存档不可用，请重新抓取") from None


def _saved_text(item: dict, name: str, limit: int) -> str:
    value = item.get(name)
    if value is None:
        return ""
    if type(value) is not str or len(value) > limit:
        raise ValueError
    return value


def _archive_path(doc: dict, key: str) -> Path:
    stem = config.doc_stem({"key": key, "name": _doc_name(doc, key)})
    path = guard.checked_path(config.operation_logs_dir() / f"{stem}.json")
    return path


def _write_bytes(target: Path, raw: bytes) -> None:
    target = guard.checked_path(target)
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise OperationLogError("操作记录存档超过大小限制")
    _check_active()
    try:
        with guard.effect():
            _check_active()
            target.parent.mkdir(parents=True, exist_ok=True)
            target = guard.checked_path(target)
            fd, temporary = tempfile.mkstemp(
                prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                guard.check_active()
                os.replace(temporary, target)
                guard.sync_parent(target)
            finally:
                if os.path.exists(temporary):
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
    except OperationLogError:
        raise
    except (OSError, ValueError):
        raise OperationLogError("操作记录写入失败，请检查存档目录后重试") from None


def _txt_cell(value) -> str:
    return str(value if value is not None else "").replace("\t", " ").replace(
        "\r", " ").replace("\n", " ")


def _render_txt(data: dict) -> str:
    lines = [
        f"{_txt_cell(data['name'])} - 操作记录（只读拉取）",
        f"文档：{data['doc_key']}（pad：{data['global_pad_id']}）",
        f"接口：{SOURCE}   页数：{data['pages']}  条数：{data['record_count']}"
        f"（nums={data['nums']}）",
        f"时间范围：{data['time_min']} ~ {data['time_max']}",
        f"拉取时间（北京时间）：{data['fetched_at']}",
        "",
        "序号\t时间\t操作人\t操作",
    ]
    for index, row in enumerate(data["records"], 1):
        lines.append(
            f"{index}\t{_txt_cell(row['time_text'])}\t{_txt_cell(row['creator_name'])}"
            f"\t{_txt_cell(row['text'])}")
    return "\n".join(lines) + "\n"


def save(result: dict, doc: dict) -> dict:
    """把 collect() 的结果原子写入 操作记录/<主干>.json 与 .txt，返回回执摘要。"""
    key = _doc_key(doc)
    if type(result) is not dict or result.get("doc_key") != key:
        raise OperationLogError("操作记录保存目标不一致")
    parsed = _normalize_saved(result, key)
    meta = parsed["meta"]
    authors = _authors_from_raw(result.get("authors") or {})
    data = {
        "doc_key": meta["doc_key"], "name": meta["name"], "title": meta["title"],
        "pad_id": meta["pad_id"], "global_pad_id": meta["global_pad_id"],
        "source": SOURCE,
        "pages": meta["pages"], "nums": meta["nums"],
        "record_count": len(parsed["records"]),
        "time_min": meta["time_min"], "time_max": meta["time_max"],
        "fetched_at": meta["fetched_at"], "complete": meta["complete"],
        "authors": authors, "records": parsed["records"],
    }
    key = data["doc_key"]
    json_text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    txt_text = _render_txt(data)
    json_path = _archive_path(doc, key)
    txt_path = json_path.with_suffix(".txt")
    _write_bytes(json_path, json_text.encode("utf-8"))
    _write_bytes(txt_path, txt_text.encode("utf-8"))
    return {
        "doc_key": key, "name": data["name"], "title": data["title"],
        "pages": data["pages"], "nums": data["nums"],
        "record_count": data["record_count"],
        "time_min": data["time_min"], "time_max": data["time_max"],
        "fetched_at": data["fetched_at"], "complete": data["complete"],
    }


def _read_text_file(path: Path) -> str:
    path = guard.checked_path(path)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARCHIVE_BYTES:
            raise OperationLogError("操作记录存档不可用，请重新抓取")
        with open(path, "rb") as stream:
            raw = stream.read(MAX_ARCHIVE_BYTES + 1)
        if len(raw) > MAX_ARCHIVE_BYTES:
            raise OperationLogError("操作记录存档超过大小限制")
        return raw.decode("utf-8")
    except OperationLogError:
        raise
    except (OSError, UnicodeError, ValueError):
        raise OperationLogError("操作记录存档读取失败，请重新抓取") from None


def load(doc: dict, *, limit: int = MAX_RECORDS) -> dict | None:
    """读取当前文档的本地操作记录；没有存档返回 None，不创建/修改文件。"""
    key = _doc_key(doc)
    if type(limit) is not int or not 1 <= limit <= MAX_RECORDS:
        raise OperationLogError("操作记录显示条数无效")
    _check_active()
    root = guard.checked_path(config.operation_logs_dir())
    exact = _archive_path(doc, key)
    path = None
    if exact.is_file():
        path = exact
    else:
        try:
            candidates = sorted(root.glob("*.json"))[:200]
        except OSError:
            candidates = []
        for item in candidates:
            try:
                checked = guard.checked_path(item)
                if checked == exact or not checked.is_file():
                    continue
                probe = _read_text_file(checked)
                raw = http_api._load_json(probe, check=guard.check_active)
            except (OperationLogError, ValueError, OSError):
                continue
            if type(raw) is dict and raw.get("doc_key") == key:
                path = checked
                break
    if path is None:
        return None
    text = _read_text_file(path)
    try:
        raw = http_api._load_json(text, check=guard.check_active)
    except (ValueError, http_api.SessionStopped):
        _check_active()
        raise OperationLogError("操作记录存档不可用，请重新抓取") from None
    parsed = _normalize_saved(raw, key)
    records = parsed["records"]
    total = len(records)
    rows = records if limit >= total else records[:limit]
    _check_active()
    return {"meta": parsed["meta"], "records": rows, "total": total}


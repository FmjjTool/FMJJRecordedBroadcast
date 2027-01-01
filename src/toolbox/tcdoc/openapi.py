"""腾讯文档官方 OpenAPI：读取字段/记录，按字段标题回写智能表格。

只做官方接口，不碰内部协同协议。凭证存在 Cookie 管理器的加密文件里
（key = tcdoc_openapi），不写 config.json，也不打印到日志。
"""

from __future__ import annotations

import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import requests
from toolbox.tcdoc import pull_layers, table_scope

API_ROOT = "https://docs.qq.com/openapi"
BATCH = 50
CRED_KEY = "tcdoc_openapi"
WRITABLE_DOC_KEY = table_scope.DOC_KEY
# 兼容调用方的能力集合；实际权限还须核对统一子表勾选。
WRITABLE_TAB_IDS = table_scope.ROW_TAB_IDS

FIELD_TYPES = {
    1: "文本", 2: "数字", 3: "复选框", 4: "日期", 5: "图片", 6: "附件",
    7: "电话", 8: "链接", 9: "单选", 10: "创建人", 11: "成员",
    12: "创建时间", 13: "最后编辑时间", 16: "邮箱", 17: "多选",
    18: "关联", 19: "公式", 21: "关联", 25: "自动编号",
}
SUPPORTED_TYPES = {1, 2, 3, 4, 8, 9, 17}


class ApiError(RuntimeError):
    pass


# 记录总数进程内提示：同一表格后续读取直接按总数并发拉全部分页，避免每次先探测首页。
_RECORD_TOTAL_HINTS: dict[tuple[str, str], int] = {}
_RECORD_TOTAL_HINTS_LOCK = threading.Lock()


def _cached_record_total(file_id: str, sheet_id: str) -> int | None:
    with _RECORD_TOTAL_HINTS_LOCK:
        value = _RECORD_TOTAL_HINTS.get((str(file_id), str(sheet_id)))
    return value if isinstance(value, int) and value > 0 else None


def _remember_record_total(file_id: str, sheet_id: str, count: Any) -> None:
    if type(count) is not int or count <= 0:
        return
    with _RECORD_TOTAL_HINTS_LOCK:
        _RECORD_TOTAL_HINTS[(str(file_id), str(sheet_id))] = count


def _forget_record_total(file_id: str, sheet_id: str) -> None:
    with _RECORD_TOTAL_HINTS_LOCK:
        _RECORD_TOTAL_HINTS.pop((str(file_id), str(sheet_id)), None)


def clear_record_total_hints() -> None:
    with _RECORD_TOTAL_HINTS_LOCK:
        _RECORD_TOTAL_HINTS.clear()


def validate_write_scope(doc_key: str, tab_id: str) -> None:
    try:
        table_scope.require_write(doc_key, tab_id)
    except table_scope.TableScopeError as exc:
        raise ApiError(str(exc)) from None


# ==================== 凭证（加密存 Cookie 管理器） ====================

def load_credentials() -> dict:
    data: dict = {}
    try:
        import auth
        raw = auth.load_cookies().get(CRED_KEY, "")
        if raw:
            data = json.loads(raw)
    except Exception:  # noqa: BLE001 - 凭据缺失/损坏按空处理
        data = {}
    for key, env in (("client_id", "TC_CLIENT_ID"),
                     ("access_token", "TC_ACCESS_TOKEN"),
                     ("open_id", "TC_OPEN_ID")):
        if not data.get(key):
            data[key] = os.environ.get(env, "")
    return data


def save_credentials(client_id: str, access_token: str, open_id: str) -> None:
    import auth
    auth.set_cookie(CRED_KEY, json.dumps(
        {"client_id": client_id.strip(), "access_token": access_token.strip(),
         "open_id": open_id.strip()}, ensure_ascii=False))


def clear_credentials() -> None:
    import auth
    auth.clear_cookie(CRED_KEY)


# ==================== 官方 API ====================

def normalize_fields(raw_fields: list[dict]) -> list[dict]:
    fields = []
    for raw in raw_fields:
        field = dict(raw)
        field["_options"] = []
        for key, value in raw.items():
            if key.startswith("property") and isinstance(value, dict):
                options = value.get("options")
                if isinstance(options, list):
                    field["_options"] = [opt for opt in options if isinstance(opt, dict)]
                    break
        fields.append(field)
    return fields


class TdClient:
    pull_layer = pull_layers.API

    def __init__(self, client_id: str, token: str, open_id: str):
        self.client_id = client_id.strip()
        self.token = token.strip()
        self.open_id = open_id.strip()
        self.sess = requests.Session()
        self._doc_keys: dict[str, str] = {}
        self._field_cache: dict[tuple[str, str], list[dict]] = {}

    def _headers(self) -> dict:
        return {"Access-Token": self.token, "Client-Id": self.client_id,
                "Open-Id": self.open_id, "Content-Type": "application/json"}

    def _request(self, method: str, url: str, **kwargs) -> dict:
        if "json" in kwargs:
            from copy import deepcopy
            kwargs["json"] = deepcopy(kwargs["json"])
        self._validate_request(method, url, kwargs)
        kwargs.setdefault("timeout", 30)
        kwargs["allow_redirects"] = False
        payload = kwargs.get("json")
        if method == "GET" or (isinstance(payload, dict) and payload
                               and set(payload) <= {"getFields", "getRecords"}):
            pull_layers.require("mapping.read", pull_layers.API)
        from toolbox.tcdoc import protection_rules
        writing = isinstance(payload, dict) and bool(set(payload) & protection_rules.WRITE_OPERATIONS)
        headers = self._headers()
        try:
            effect = nullcontext()
            if writing:
                path = urlsplit(url).path
                match = re.fullmatch(r"/openapi/smartbook/v2/files/([^/]+)/sheets/([^/]+)", path)
                file_id, sheet_id = (unquote(value, errors="strict") for value in match.groups())
                from toolbox.tcdoc.proofreading import dispatch
                dispatch.consume(self, self._doc_keys.get(file_id, ""), sheet_id, payload)
                effect = table_scope.write_session(self._doc_keys.get(file_id, ""), sheet_id)
            with effect:
                resp = self.sess.request(method, url, headers=headers, **kwargs)
        except table_scope.TableScopeError as exc:
            raise protection_rules.ProtectionError(str(exc)) from None
        try:
            body = resp.json()
        except ValueError as exc:
            raise ApiError(f"HTTP {resp.status_code}: {resp.text[:200]}") from exc
        if body.get("ret") != 0:
            raise ApiError(f"ret={body.get('ret')} {body.get('msg')}")
        return body.get("data") or {}

    def _validate_request(self, method: str, url: str, options: dict) -> None:
        """在唯一网络出口检查目标和正文，直接调用也不能绕过行级防护。"""
        from toolbox.tcdoc import protection_rules, protection_store
        error = protection_store.ProtectionError
        if not isinstance(url, str):
            raise error("数据防护已阻止请求：官方 API 目标无效")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise error("数据防护已阻止请求：官方 API 目标无效") from None
        if (parts.scheme != "https" or parts.netloc != "docs.qq.com"
                or parts.query or parts.fragment
                or not parts.path.startswith("/openapi/")):
            raise error("数据防护已阻止请求：仅允许明确的官方 API 目标")
        if method == "GET":
            if (parts.path != "/openapi/drive/v2/util/converter"
                    and not re.fullmatch(r"/openapi/smartbook/v2/files/[^/]+/sheets", parts.path)):
                raise error("数据防护已阻止请求：不支持的官方读取路径")
            if any(options.get(name) is not None for name in ("json", "data", "files")):
                raise error("数据防护已阻止请求：读取操作不能携带写入正文")
            return
        match = re.fullmatch(r"/openapi/smartbook/v2/files/([^/]+)/sheets/([^/]+)", parts.path)
        if (method != "POST" or match is None
                or any(options.get(name) is not None for name in ("data", "files"))
                or options.get("params")):
            raise error("数据防护已阻止请求：不支持的官方操作或写入路径")
        try:
            file_id, sheet_id = (unquote(value, errors="strict") for value in match.groups())
        except UnicodeError:
            raise error("数据防护已阻止请求：官方 API 路径编码无效") from None
        if self._sheet_url(file_id, sheet_id) != url:
            raise error("数据防护已阻止请求：官方 API 路径无法明确核对")
        payload = options.get("json")
        if not isinstance(payload, dict) or not payload:
            raise error("数据防护已阻止请求：缺少明确的官方操作")
        operations = set(payload)
        if operations <= {"getFields", "getRecords"}:
            if ("getFields" in payload and payload["getFields"] != {}
                    or "getRecords" in payload and (
                        not isinstance(payload["getRecords"], dict)
                        or set(payload["getRecords"]) - {"offset", "limit"})):
                raise error("数据防护已阻止请求：读取操作格式无效")
            return
        try:
            self.validate_write_target(file_id, sheet_id)
        except ApiError as exc:
            raise error(str(exc)) from None
        rules = protection_store.read()[0]
        protection_rules.validate_payload(self._doc_keys.get(file_id, ""), sheet_id,
                                           payload, rules=rules)
        if operations != {"deleteRecords"}:
            fields = self._field_cache.get((file_id, sheet_id))
            if fields is None:
                fields = self.get_fields(file_id, sheet_id)
            protection_rules.validate_payload(self._doc_keys.get(file_id, ""), sheet_id,
                                               payload, fields=fields, rules=rules)

    def convert_file_id(self, encoded_id: str) -> str:
        pull_layers.require("mapping.read", pull_layers.API)
        data = self._request(
            "GET", f"{API_ROOT}/drive/v2/util/converter",
            params={"type": 2, "value": encoded_id})
        file_id = data.get("fileID")
        if not file_id:
            raise ApiError("fileID 转换失败")
        self._doc_keys[file_id] = encoded_id
        return file_id

    def validate_write_target(self, file_id: str, sheet_id: str) -> None:
        # 只接受本客户端通过官方转换接口核实过的文档身份。
        validate_write_scope(self._doc_keys.get(file_id, ""), sheet_id)

    def list_sheets(self, file_id: str) -> list[dict]:
        pull_layers.require("mapping.read", pull_layers.API)
        data = self._request(
            "GET", f"{API_ROOT}/smartbook/v2/files/{quote(file_id, safe='')}/sheets")
        return data.get("getSheet") or []

    def _sheet_url(self, file_id: str, sheet_id: str) -> str:
        return (f"{API_ROOT}/smartbook/v2/files/{quote(file_id, safe='')}"
                f"/sheets/{quote(sheet_id, safe='')}")

    def _action(self, file_id: str, sheet_id: str, payload: dict) -> dict:
        return self._request("POST", self._sheet_url(file_id, sheet_id), json=payload)

    def get_fields(self, file_id: str, sheet_id: str) -> list[dict]:
        pull_layers.require("mapping.read", pull_layers.API)
        data = self._action(file_id, sheet_id, {"getFields": {}})
        fields = normalize_fields((data.get("getFields") or {}).get("fields") or [])
        self._field_cache[(file_id, sheet_id)] = fields
        return fields

    def get_records_page(self, file_id: str, sheet_id: str,
                         offset: int = 0, limit: int = 100) -> dict:
        pull_layers.require("mapping.read", pull_layers.API)
        data = self._action(file_id, sheet_id,
                            {"getRecords": {"offset": offset, "limit": limit}})
        return data.get("getRecords") or {}

    @staticmethod
    def _validated_record_pages(blocks: list[dict], offsets: list[int],
                                expected_total: int | None = None) -> int:
        total = None
        for offset, block in zip(offsets, blocks, strict=True):
            if not isinstance(block, dict):
                raise LookupError
            rows = block.get("records")
            block_total = block.get("total")
            if (not isinstance(rows, list) or not isinstance(block_total, int)
                    or block_total < 0):
                raise LookupError
            if total is None:
                total = block_total
            elif block_total != total:
                raise LookupError
            if expected_total is not None and block_total != expected_total:
                raise LookupError
            expected_len = min(1000, max(0, total - offset))
            if len(rows) != expected_len:
                raise LookupError
            want_more = offset + expected_len < total
            if bool(block.get("hasMore")) != want_more:
                raise LookupError
            if want_more:
                next_offset = block.get("next")
                if next_offset is not None and next_offset != offset + len(rows):
                    raise LookupError
        return total

    def _fetch_record_pages(self, file_id: str, sheet_id: str,
                            offsets: list[int]) -> list[dict]:
        def fetch(offset):
            # 官方 getRecords 单页上限 1000；并行读取并由调用方校验页边界。
            page = self.get_records_page(file_id, sheet_id, offset, 1000)
            if not isinstance(page, dict):
                raise LookupError
            return page

        if len(offsets) == 1:
            return [fetch(offsets[0])]
        with ThreadPoolExecutor(max_workers=min(6, len(offsets)),
                                thread_name_prefix="tcdoc-page") as pool:
            return list(pool.map(fetch, offsets))

    def _get_records_sequential(self, file_id: str, sheet_id: str, log=None) -> list[dict]:
        out: list[dict] = []
        offset = 0
        for _ in range(1000):
            block = self.get_records_page(file_id, sheet_id, offset, 100)
            records = block.get("records") or []
            out.extend(records)
            total = block.get("total")
            if log:
                log(f"读取腾讯记录 {len(out)}/{total if total is not None else '?'}")
            if not block.get("hasMore") or not records:
                if isinstance(total, int) and total == len(out):
                    _remember_record_total(file_id, sheet_id, total)
                break
            next_offset = block.get("next")
            offset = (int(next_offset) if isinstance(next_offset, int)
                      and next_offset > offset else offset + len(records))
        return out

    def get_records(self, file_id: str, sheet_id: str, log=None) -> list[dict]:
        pull_layers.require("mapping.read", pull_layers.API)
        hint = _cached_record_total(file_id, sheet_id)
        if isinstance(hint, int) and 0 < hint <= 1000 * 1000:
            offsets = [i * 1000 for i in range((hint + 999) // 1000)]
            try:
                blocks = self._fetch_record_pages(file_id, sheet_id, offsets)
                total = self._validated_record_pages(blocks, offsets)
                records = []
                for block in blocks:
                    records.extend(block["records"])
                if len(records) != total:
                    raise LookupError
                _remember_record_total(file_id, sheet_id, len(records))
                if log:
                    log(f"读取腾讯记录 {len(records)}/{total}")
                return records
            except (LookupError, ApiError):
                _forget_record_total(file_id, sheet_id)
                # 旧总数已过期（或分页异常）：继续按“先取第一页再并发其余页”重新拉取完整结果。

        try:
            first = self.get_records_page(file_id, sheet_id, 0, 1000)
        except LookupError:
            first = None
        if not isinstance(first, dict) or not isinstance(first.get("records"), list):
            return self._get_records_sequential(file_id, sheet_id, log)
        rows = first["records"]
        if not first.get("hasMore"):
            if isinstance(first.get("total"), int) and first["total"] != len(rows):
                return self._get_records_sequential(file_id, sheet_id, log)
            _remember_record_total(file_id, sheet_id, len(rows))
            if log:
                log(f"读取腾讯记录 {len(rows)}/{first.get('total', len(rows))}")
            return list(rows)
        total = first.get("total")
        first_next = first.get("next")
        if (not isinstance(total, int) or total <= len(rows) or len(rows) != 1000
                or (first_next is not None and first_next != 1000)):
            return self._get_records_sequential(file_id, sheet_id, log)
        offsets = list(range(1000, total, 1000))
        all_offsets = [0] + offsets
        try:
            blocks = [first] + self._fetch_record_pages(file_id, sheet_id, offsets)
            checked_total = self._validated_record_pages(
                blocks, all_offsets, expected_total=total)
            records = []
            for block in blocks:
                records.extend(block["records"])
            if len(records) != checked_total:
                raise LookupError
            _remember_record_total(file_id, sheet_id, len(records))
            if log:
                log(f"读取腾讯记录 {len(records)}/{checked_total}")
            return records
        except LookupError:
            return self._get_records_sequential(file_id, sheet_id, log)

    def add_records(self, file_id: str, sheet_id: str, records: list[dict]) -> dict:
        result = self._action(file_id, sheet_id, {"addRecords": {"records": records}})
        hint = _cached_record_total(file_id, sheet_id)
        if isinstance(hint, int) and isinstance(records, list):
            _remember_record_total(file_id, sheet_id, hint + len(records))
        else:
            _forget_record_total(file_id, sheet_id)
        return result

    def update_records(self, file_id: str, sheet_id: str, records: list[dict]) -> dict:
        return self._action(file_id, sheet_id, {"updateRecords": {"records": records}})



# ==================== 值编码 / 展示 ====================

def text_of(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(
            str(item.get("text") or item.get("link") or item.get("name") or "")
            for item in value if isinstance(item, dict))
    if isinstance(value, dict):
        return str(value.get("text") or value.get("link") or value.get("name") or "")
    return str(value)


def _to_ms(value: Any) -> str | None:
    if isinstance(value, datetime):
        return str(int(value.timestamp() * 1000))
    text = str(value).strip()
    if re.fullmatch(r"\d{12,}", text):
        return text
    if re.fullmatch(r"\d{10}", text):
        return str(int(text) * 1000)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return str(int(datetime.strptime(text, fmt).timestamp() * 1000))
        except ValueError:
            continue
    return None


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "y", "是", "✓", "on")


def value_key(field: dict, value: Any) -> str:
    ftype = int(field.get("fieldType") or 0)
    if value is None:
        return ""
    if ftype in (1, 7, 16):
        return text_of(value).strip()
    if ftype == 2:
        raw = text_of(value).strip()
        try:
            return str(float(raw))
        except ValueError:
            return raw
    if ftype == 3:
        return "1" if (value is True or _truthy(value)) else "0"
    if ftype == 4:
        return str(value).strip()
    if ftype in (9, 17):
        if isinstance(value, list):
            ids = [str(x.get("id") or x.get("text") or "") for x in value
                   if isinstance(x, dict)]
            return "|".join(sorted(i for i in ids if i))
        return text_of(value).strip()
    if ftype in (5, 6, 8):
        return text_of(value).strip()
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def display_value(field: dict, value: Any) -> str:
    ftype = int(field.get("fieldType") or 0)
    if value is None:
        return ""
    if ftype in (9, 17) and isinstance(value, list):
        return "、".join(text_of(x) for x in value)
    if ftype == 4 and str(value).strip().isdigit():
        try:
            return datetime.fromtimestamp(int(value) / 1000).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError):
            return str(value)
    return text_of(value)


def encode_value(field: dict, value: Any) -> tuple[bool, Any]:
    ftype = int(field.get("fieldType") or 0)
    title = field.get("fieldTitle") or field.get("fieldID")
    if value is None or (isinstance(value, str) and not value.strip()):
        return True, None
    text = str(value).strip() if not isinstance(value, (list, dict)) else text_of(value).strip()

    if ftype in (1, 7, 16):
        return True, [{"type": "text", "text": str(value)}]
    if ftype == 2:
        try:
            return True, float(text) if "." in text else int(text)
        except ValueError:
            return False, f"「{title}」需要数字"
    if ftype == 3:
        return True, _truthy(value)
    if ftype == 4:
        ms = _to_ms(value)
        return (True, ms) if ms else (False, f"「{title}」日期格式无法识别")
    if ftype == 8:
        if not re.match(r"^https?://", text):
            return False, f"「{title}」需要 http(s) 链接"
        return True, [{"link": text, "text": text, "type": "url"}]
    if ftype in (9, 17):
        options = field.get("_options") or []
        if not options:
            return False, f"「{title}」没有可选选项"

        def find_option(raw: str):
            return next((opt for opt in options
                         if str(opt.get("text") or "").strip() == raw
                         or str(opt.get("id") or "") == raw), None)

        if isinstance(value, (list, tuple)):
            raw_values = [str(v).strip() for v in value if str(v).strip()]
        else:
            raw_values = [text]
        matched, missing = [], []
        for raw in raw_values:
            hit = find_option(raw)
            if hit is not None:
                matched.append(hit)
                continue
            parts = [part.strip() for part in re.split(r"[,，、;；|]", raw)
                     if part.strip()]
            if len(parts) <= 1:
                missing.append(raw)
                continue
            for part in parts:
                part_hit = find_option(part)
                if part_hit is None:
                    missing.append(part)
                else:
                    matched.append(part_hit)
        if missing:
            names = "、".join(str(opt.get("text") or "") for opt in options[:6])
            return False, f"「{title}」找不到选项：{'、'.join(missing)}（可选：{names}）"
        if ftype == 9:
            matched = matched[:1]
        encoded = []
        for opt in matched:
            item = {"id": opt.get("id")}
            if opt.get("style") is not None:
                item["style"] = opt["style"]
            if opt.get("text") is not None:
                item["text"] = opt["text"]
            encoded.append(item)
        return True, encoded
    return False, f"「{title}」类型 {FIELD_TYPES.get(ftype, ftype)} 暂不支持写入"

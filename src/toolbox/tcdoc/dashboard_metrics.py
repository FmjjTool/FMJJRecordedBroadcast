# -*- coding: utf-8 -*-
"""腾讯文档「管理后台」两格指标自动写回（只读凭据 + 固定目标）。

2026-12-20 用户明确授权：指标采集成功后，把主文档本次最新采集到的
浏览量写入同一文档「管理后台」工作表 AZ171、成员数写入 AZ173。
只允许这两个单元格按标准样式写入：宋体 10 号、黑色、左对齐、非粗体 /
斜体 / 下划线 / 删除线，不改背景色与其它单元格、工作表或结构。
写前读取工作表与旧值，写后读回两格确认；失败或结果未知只记录，不自动重试。
"""

from __future__ import annotations

import json
import math
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from .import_local import ImportErrorDetail, ManagedAuth, NoRedirects

API_ROOT = "https://docs.qq.com/openapi"
DASHBOARD_DOC_KEY = "DRnd3bkhkQUR1aEJr"
DASHBOARD_SHEET_ID = "33mt1g"
# A1 坐标固定：AZ=第 52 列（0 基 51）；AZ171=浏览人数（0 基 170），AZ173=注册/成员数（0 基 172）。
CELL_SPECS = {
    "views": {"ref": "AZ171", "row": 170, "col": 51, "label": "浏览量"},
    "members": {"ref": "AZ173", "row": 172, "col": 51, "label": "成员数"},
}
_TEXT_FORMAT = {
    "font": "SimSun",
    "fontSize": 10,
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "color": {"red": 0, "green": 0, "blue": 0, "alpha": 255},
}
_CELL_FORMAT = {"textFormat": _TEXT_FORMAT}
_TIMEOUT = 20
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_METRIC = 10 ** 12
_FILE_ID_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_$][A-Za-z0-9_$.-]{0,127}$")
_ALLOWED_HEADERS = ("Access-Token", "Client-Id", "Open-Id", "Accept")


class DashboardWriteError(RuntimeError):
    """可安全展示的写回失败；不含凭据、原始响应或本机路径。"""


class DashboardUnknownResult(DashboardWriteError):
    """写回请求可能已执行但读回未确认；不自动重试。"""


def _default_reader() -> str:
    import auth as auth_module

    return auth_module.get_cookie("tcdoc_openapi") or ""


def _default_auth() -> ManagedAuth:
    return ManagedAuth(_default_reader)


def _metric_int(raw) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str) and re.fullmatch(r"\d+", raw.strip()):
        value = int(raw.strip())
    else:
        return None
    if not 0 <= value <= _MAX_METRIC:
        return None
    return value


def _cell_number(raw) -> int | float:
    if isinstance(raw, bool):
        raise DashboardWriteError("目标单元格内容不是数值")
    if isinstance(raw, (int, float)):
        value = float(raw)
        if not math.isfinite(value):
            raise DashboardWriteError("目标单元格内容不是数值")
        return int(value) if value.is_integer() else value
    if isinstance(raw, str):
        text = raw.strip().replace(",", "")
        if re.fullmatch(r"\d+", text):
            return int(text)
        if re.fullmatch(r"\d+\.0+", text):
            return int(text.split(".", 1)[0])
    raise DashboardWriteError("目标单元格内容不是数值")


def _same_number(left, right: int) -> bool:
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return False


def _cell_format() -> dict:
    return {"textFormat": {
        "font": _TEXT_FORMAT["font"],
        "fontSize": _TEXT_FORMAT["fontSize"],
        "bold": False,
        "italic": False,
        "strikethrough": False,
        "underline": False,
        "color": dict(_TEXT_FORMAT["color"]),
    }}


def _is_target_format(cell_format) -> bool:
    if not isinstance(cell_format, dict) or set(cell_format) != {"textFormat"}:
        return False
    text_format = cell_format.get("textFormat")
    if not isinstance(text_format, dict) or set(text_format) != set(_TEXT_FORMAT):
        return False
    for key in ("font", "fontSize", "bold", "italic", "strikethrough", "underline"):
        value, expected = text_format.get(key), _TEXT_FORMAT[key]
        if type(value) is not type(expected) or value != expected:
            return False
    color = text_format.get("color")
    if not isinstance(color, dict) or set(color) != set(_TEXT_FORMAT["color"]):
        return False
    for key, expected in _TEXT_FORMAT["color"].items():
        value = color.get(key)
        if type(value) is not int or value != expected:
            return False
    return True


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate-json-key")
        value[key] = item
    return value


def _reject_constant(_value):
    raise ValueError("non-finite-json")


class DashboardMetricsClient:
    """固定文档 / 工作表 / 单元格的在线表格读写客户端。"""

    def __init__(self, auth, *, opener=None):
        self.auth = auth
        self.opener = opener or build_opener(NoRedirects())
        self.file_id = ""
        self.sheet_title = ""

    @staticmethod
    def _file_id(raw) -> str:
        if type(raw) is not str or _FILE_ID_RE.fullmatch(raw) is None:
            raise DashboardWriteError("在线表格文档标识无效")
        return raw

    @staticmethod
    def _converter_path() -> str:
        return "/drive/v2/util/converter?" + urlencode(
            {"type": 2, "value": DASHBOARD_DOC_KEY})

    def _get_path_allowed(self, path: str) -> None:
        if path == self._converter_path():
            return
        if not self.file_id:
            raise DashboardWriteError("尚未核对文档身份")
        file_part = quote(self._file_id(self.file_id), safe="")
        if path == f"/spreadsheet/v3/files/{file_part}?concise=1":
            return
        for spec in CELL_SPECS.values():
            ref = spec["ref"]
            if path == f"/spreadsheet/v3/files/{file_part}/{DASHBOARD_SHEET_ID}/{ref}:{ref}":
                return
        raise DashboardWriteError("数据防护已阻止请求：不支持的官方读取路径")

    def _check_write_payload(self, path: str, payload) -> set[str]:
        if not self.file_id:
            raise DashboardWriteError("尚未核对文档身份")
        expected = (f"/spreadsheet/v3/files/{quote(self._file_id(self.file_id), safe='')}"
                    f"/batchUpdate")
        if path != expected:
            raise DashboardWriteError("数据防护已阻止请求：不支持的官方写入路径")
        if not isinstance(payload, dict) or set(payload) != {"requests"}:
            raise DashboardWriteError("数据防护已阻止请求：写入载荷格式无效")
        requests = payload.get("requests")
        if not isinstance(requests, list) or not 1 <= len(requests) <= len(CELL_SPECS):
            raise DashboardWriteError("数据防护已阻止请求：写入范围数量无效")
        targets: set[str] = set()
        for item in requests:
            if not isinstance(item, dict) or set(item) != {"updateRangeRequest"}:
                raise DashboardWriteError("数据防护已阻止请求：仅允许更新指定单元格")
            request = item.get("updateRangeRequest")
            if not isinstance(request, dict) or set(request) != {"sheetId", "gridData"}:
                raise DashboardWriteError("数据防护已阻止请求：写入参数无效")
            if request.get("sheetId") != DASHBOARD_SHEET_ID:
                raise DashboardWriteError("数据防护已阻止请求：工作表不在授权范围")
            grid = request.get("gridData")
            if not isinstance(grid, dict) or set(grid) != {"startRow", "startColumn", "rows"}:
                raise DashboardWriteError("数据防护已阻止请求：写入区域格式无效")
            key = next((name for name, spec in CELL_SPECS.items()
                        if grid.get("startRow") == spec["row"]
                        and grid.get("startColumn") == spec["col"]), None)
            if key is None or key in targets:
                raise DashboardWriteError("数据防护已阻止请求：仅允许写入 AZ171 / AZ173")
            rows = grid.get("rows")
            if not isinstance(rows, list) or len(rows) != 1:
                raise DashboardWriteError("数据防护已阻止请求：每次只能写入一个单元格值")
            row = rows[0]
            if not isinstance(row, dict) or set(row) != {"values"}:
                raise DashboardWriteError("数据防护已阻止请求：单元格行格式无效")
            values = row.get("values")
            if not isinstance(values, list) or len(values) != 1:
                raise DashboardWriteError("数据防护已阻止请求：每次只能写入一个单元格值")
            cell = values[0]
            if not isinstance(cell, dict) or set(cell) != {"cellValue", "cellFormat"}:
                raise DashboardWriteError("数据防护已阻止请求：必须同时写入数值与标准文字样式")
            cell_value = cell.get("cellValue")
            if not isinstance(cell_value, dict) or set(cell_value) != {"text"}:
                raise DashboardWriteError("数据防护已阻止请求：仅允许写入标准文本数值")
            text = cell_value.get("text")
            if type(text) is not str or re.fullmatch(r"\d{1,13}", text) is None:
                raise DashboardWriteError("数据防护已阻止请求：写入值必须为非负整数文本")
            number = int(text)
            if not 0 <= number <= _MAX_METRIC:
                raise DashboardWriteError("数据防护已阻止请求：写入值超出范围")
            if not _is_target_format(cell.get("cellFormat")):
                raise DashboardWriteError(
                    "数据防护已阻止请求：仅允许写入标准文字样式（宋体 10 号黑色左对齐、无粗斜下划线删除线、不改背景）")
            targets.add(key)
        return targets

    def _stage_label(self, path: str) -> str:
        if path == self._converter_path():
            return "转换文档标识："
        if path.endswith("?concise=1"):
            return "核对工作表："
        if path.endswith("/batchUpdate"):
            return "写入管理后台："
        if "/33mt1g/AZ173:AZ173" in path:
            return "读取 AZ173："
        if "/33mt1g/AZ171:AZ171" in path:
            return "读取 AZ171："
        return ""

    @staticmethod
    def _status_code(parsed: dict) -> tuple[int | None, bool]:
        for key in ("ret", "code"):
            value = parsed.get(key)
            if type(value) is int:
                return value, True
        return None, False

    @staticmethod
    def _code_detail(code: int) -> str:
        if code == 37019:
            return "腾讯文档官方授权校验失败（ret=37019）：Access-Token 错误或已过期"
        if code in (10302, 10303, 10313):
            return f"腾讯文档官方授权校验失败（ret={code}）"
        if code == 400006:
            return "腾讯文档官方接口未授权（ret=400006）：需要在线表格编辑权限"
        return f"官方接口返回码 {code}"

    def _request(self, method: str, path: str, payload=None) -> dict:
        write = method == "POST"
        if method == "GET":
            self._get_path_allowed(path)
            if payload is not None:
                raise DashboardWriteError("数据防护已阻止请求：读取操作不能携带写入正文")
            body = None
        elif method == "POST":
            self._check_write_payload(path, payload)
            body = json.dumps(payload, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8")
        else:
            raise DashboardWriteError("数据防护已阻止请求：不支持的官方请求方法")
        try:
            headers = self.auth.headers()
        except ImportErrorDetail as exc:
            raise DashboardWriteError(str(exc)) from None
        headers = {key: str(headers[key]) for key in _ALLOWED_HEADERS
                   if isinstance(headers, dict) and key in headers}
        if write:
            headers["Content-Type"] = "application/json"
        if not all(headers.get(key) for key in ("Access-Token", "Client-Id", "Open-Id")):
            raise DashboardWriteError("腾讯文档官方凭据不可用或总开关已关闭")
        request = Request(API_ROOT + path, data=body, headers=headers, method=method)
        error_type = DashboardUnknownResult if write else DashboardWriteError
        suffix = "；未自动重试" if write else ""
        stage = self._stage_label(path)
        try:
            with self.opener.open(request, timeout=_TIMEOUT) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                if type(status) is not int or not 200 <= status < 300:
                    raise error_type(f"{stage}官方接口 HTTP {status}{suffix}")
                content_type = ""
                try:
                    content_type = response.headers.get("Content-Type") or ""
                except Exception:
                    content_type = ""
                media = content_type.split(";", 1)[0].strip().lower()
                if not (media in {"application/json", "text/plain", "text/json"}
                        or media.endswith("+json")):
                    raise error_type(f"{stage}官方接口响应类型异常{suffix}")
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if not isinstance(raw, (bytes, bytearray)) or len(raw) > _MAX_RESPONSE_BYTES:
                    raise error_type(f"{stage}官方接口响应超过限制{suffix}")
                parsed = json.loads(bytes(raw).decode("utf-8"),
                                    object_pairs_hook=_unique_object,
                                    parse_constant=_reject_constant)
        except HTTPError as exc:
            raise error_type(f"{stage}官方接口 HTTP {exc.code}{suffix}") from None
        except (URLError, TimeoutError, OSError):
            raise error_type(f"{stage}官方接口连接失败{suffix}") from None
        except (ValueError, UnicodeError, RecursionError):
            raise error_type(f"{stage}官方接口响应无法解析{suffix}") from None
        if not isinstance(parsed, dict):
            raise error_type(f"{stage}官方接口响应格式异常{suffix}")
        code, has_envelope = self._status_code(parsed)
        if has_envelope and code != 0:
            raise DashboardWriteError(stage + self._code_detail(code) + suffix)
        if path == self._converter_path():
            # 文件转换使用 drive v2 统一 ret/data 信封。
            if not has_envelope:
                if isinstance(parsed.get("fileID"), str):
                    return parsed
                raise error_type(f"{stage}官方接口响应格式异常{suffix}")
            data = parsed.get("data")
            if not isinstance(data, dict):
                raise error_type(f"{stage}官方接口缺少 data{suffix}")
            return data
        if has_envelope:
            # 在线表格 v3 文档：可能返回 ret/code + data 信封，也可能直接返回
            # 接口定义的回包结构体（HTTP 200 即成功，例如 properties / gridData）。
            data = parsed.get("data")
            if isinstance(data, dict):
                return data
            if data is not None:
                raise error_type(f"{stage}官方接口缺少 data{suffix}")
            return {key: value for key, value in parsed.items()
                    if key not in ("ret", "code", "msg", "message")}
        if "error" in parsed and len(parsed) == 1:
            raise DashboardWriteError(f"{stage}官方接口返回错误{suffix}")
        return parsed

    def connect(self) -> None:
        if self.file_id:
            return
        data = self._request("GET", self._converter_path())
        file_id = self._file_id(data.get("fileID"))
        self.file_id = file_id
        try:
            info = self._request(
                "GET", f"/spreadsheet/v3/files/{quote(file_id, safe='')}?concise=1")
            properties = info.get("properties")
            if not isinstance(properties, list):
                raise DashboardWriteError("无法核对在线表格工作表清单")
            matches = [item for item in properties
                       if isinstance(item, dict)
                       and (item.get("sheetId") or item.get("sheetID")) == DASHBOARD_SHEET_ID]
            if len(matches) != 1:
                raise DashboardWriteError("未找到「管理后台」目标工作表，已停止写回")
        except Exception:
            self.file_id = ""
            raise
        self.sheet_title = str(matches[0].get("title") or "")

    def read_cell(self, key: str):
        spec = CELL_SPECS.get(key)
        if spec is None:
            raise DashboardWriteError("不允许读取该单元格")
        if not self.file_id:
            raise DashboardWriteError("尚未核对文档身份")
        ref = spec["ref"]
        path = (f"/spreadsheet/v3/files/{quote(self.file_id, safe='')}/"
                f"{DASHBOARD_SHEET_ID}/{ref}:{ref}")
        data = self._request("GET", path)
        grid = data.get("gridData")
        if not isinstance(grid, dict):
            raise DashboardWriteError("目标单元格读取结果格式异常")
        if (grid.get("startRow") != spec["row"]
                or grid.get("startColumn") != spec["col"]):
            raise DashboardWriteError("目标单元格位置不一致，已停止写回")
        rows = grid.get("rows")
        if not isinstance(rows, list) or not rows:
            return None
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise DashboardWriteError("目标单元格读取结果格式异常")
        values = rows[0].get("values")
        if not isinstance(values, list) or len(values) != 1:
            raise DashboardWriteError("目标单元格读取结果格式异常")
        cell = values[0]
        if not isinstance(cell, dict):
            raise DashboardWriteError("目标单元格读取结果格式异常")
        cell_value = cell.get("cellValue")
        if cell_value is None or cell_value == {}:
            return None
        if not isinstance(cell_value, dict):
            raise DashboardWriteError("目标单元格内容不是数值")
        if "number" in cell_value:
            return _cell_number(cell_value["number"])
        if "text" in cell_value:
            raw = str(cell_value.get("text") or "").strip()
            if not raw:
                return None
            return _cell_number(raw)
        raise DashboardWriteError("目标单元格内容不是数值")

    def _write_requests(self, changes: dict[str, int]) -> dict:
        requests_out = []
        for key in ("views", "members"):
            if key not in changes:
                continue
            spec = CELL_SPECS[key]
            requests_out.append({"updateRangeRequest": {
                "sheetId": DASHBOARD_SHEET_ID,
                "gridData": {
                    "startRow": spec["row"],
                    "startColumn": spec["col"],
                    "rows": [{"values": [{
                        "cellValue": {"text": str(changes[key])},
                        "cellFormat": _cell_format(),
                    }]}],
                },
            }})
        return {"requests": requests_out}

    def write_cells(self, changes: dict[str, int]) -> None:
        if not isinstance(changes, dict) or not changes:
            raise DashboardWriteError("写入内容为空")
        if not set(changes) <= set(CELL_SPECS):
            raise DashboardWriteError("数据防护已阻止请求：仅允许写入 AZ171 / AZ173")
        if not self.file_id:
            raise DashboardWriteError("尚未核对文档身份")
        file_id = self._file_id(self.file_id)
        clean = {}
        for key, value in changes.items():
            number = _metric_int(value)
            if number is None:
                raise DashboardWriteError("写入指标值无效")
            clean[key] = number
        payload = self._write_requests(clean)
        path = f"/spreadsheet/v3/files/{quote(file_id, safe='')}/batchUpdate"
        self._request("POST", path, payload)

    def sync(self, views: int, members: int) -> dict:
        if not self.file_id:
            self.connect()
        targets = {"views": views, "members": members}
        old = {}
        for key in ("views", "members"):
            value = self.read_cell(key)
            if value is None:
                raise DashboardWriteError(
                    f"目标单元格 {CELL_SPECS[key]['ref']} 为空或不是数值，已停止写回")
            old[key] = int(value) if float(value).is_integer() else value
        changes = {key: value for key, value in targets.items()
                   if not _same_number(old.get(key), value)}
        if not changes:
            return {
                "status": "unchanged",
                "message": "目标单元格已是本次采集值，无需写入",
                "views": views, "members": members, "old": old,
                "cells": {key: CELL_SPECS[key]["ref"] for key in targets},
            }
        write_unknown = False
        try:
            self.write_cells(changes)
        except DashboardUnknownResult:
            write_unknown = True
        read_ok = True
        try:
            for key in ("views", "members"):
                current = self.read_cell(key)
                if not _same_number(current, targets[key]):
                    read_ok = False
                    break
        except DashboardWriteError:
            read_ok = False
        if not read_ok:
            raise DashboardUnknownResult(
                "管理后台指标写回后读回未确认；未自动重试")
        return {
            "status": "written",
            "message": ("已写回管理后台（请求响应异常，但两格读回已确认）"
                        if write_unknown else "已写回管理后台"),
            "views": views, "members": members, "old": old,
            "changed": sorted(changes),
            "cells": {key: CELL_SPECS[key]["ref"] for key in targets},
        }


def write_latest_metrics(doc_key: str, views, members, *,
                         auth=None, opener=None) -> dict:
    """只为主文档把本次采集值写入固定两格；返回可安全记录的回执。"""
    if doc_key != DASHBOARD_DOC_KEY:
        return {"status": "skipped", "reason": "not-target"}
    views_value, members_value = _metric_int(views), _metric_int(members)
    if views_value is None or members_value is None:
        return {"status": "skipped_incomplete",
                "message": "浏览量或成员数缺失 / 无效，未写回管理后台"}
    try:
        client = DashboardMetricsClient(auth or _default_auth(), opener=opener)
        return client.sync(views_value, members_value)
    except DashboardUnknownResult as exc:
        return {"status": "unknown", "message": str(exc)}
    except (DashboardWriteError, ImportErrorDetail) as exc:
        return {"status": "failed", "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 不向日志暴露任意底层异常文本
        return {"status": "failed",
                "message": f"管理后台指标写回失败（{type(exc).__name__}）"}


def _log_text(name: str, receipt: dict, views, members) -> str:
    label = str(name or DASHBOARD_DOC_KEY)
    status = receipt.get("status")
    if status == "written":
        return (f"[{label}] 管理后台指标已写回：浏览量 {views}"
                f"（{CELL_SPECS['views']['ref']}）/ 成员数 {members}"
                f"（{CELL_SPECS['members']['ref']}）")
    if status == "unchanged":
        return f"[{label}] 管理后台指标已是目标值，无需写回"
    if status == "unknown":
        return f"[{label}] 管理后台指标写回结果待核对：{receipt.get('message') or '未知'}"
    return f"[{label}] 管理后台指标写回失败：{receipt.get('message') or status}"


def sync_after_metrics_capture(doc_key: str, name: str, ok: bool,
                               views, members, *, log=None,
                               auth=None, opener=None) -> dict:
    """指标采集成功后的自动写回入口；仅主文档会联网写两格。"""
    if doc_key != DASHBOARD_DOC_KEY:
        return {"status": "skipped", "reason": "not-target"}
    if ok is not True:
        return {"status": "skipped", "reason": "capture-failed"}
    receipt = write_latest_metrics(doc_key, views, members,
                                   auth=auth, opener=opener)
    if callable(log):
        try:
            log(_log_text(name, receipt, views, members))
        except Exception:
            pass
    return receipt

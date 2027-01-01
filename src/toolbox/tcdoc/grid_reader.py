"""在线表格的只读、完整坐标值适配；不将未支持或短缺响应当作空表。"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date, time
import json
import math
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from . import pull_layers

MAX_ROWS = 100_000
MAX_COLS = 512
MAX_CELLS = 1_000_000
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_API_ROOT = "https://docs.qq.com/openapi"
_MAX_CELL_BYTES = 256 * 1024
_MAX_TEXT_BYTES = 16 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_DOC = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_FILE = re.compile(r"(?!.*\.\.)[A-Za-z0-9_$][A-Za-z0-9_$.-]{0,127}\Z")
_VALUE_TYPES = frozenset({"text", "number", "link", "time", "location", "select"})
_DATA_TYPES = frozenset({"DATA_TYPE_UNSPECIFIED", "SELECT", "TIME", "LOCATION", "STAR",
                         "FORMUAL", "CHECKBOX"})  # 腾讯实际响应的公式拼写与复选值类型。


class GridReadError(RuntimeError):
    """可以向用户显示的固定错误，不包含响应内容或认证信息。"""


def _invalid(message="在线表格响应结构无法完整核对，已停止同步"):
    raise GridReadError(message)


def _integer(value, minimum=0, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        _invalid()
    return value


def _string(value):
    if (not isinstance(value, str) or "\x00" in value or "\x01" in value
            or len(value) > _MAX_CELL_BYTES):
        _invalid("在线表格包含无法安全保留的单元格值，已停止同步")
    try:
        if len(value.encode("utf-8")) > _MAX_CELL_BYTES:
            _invalid("在线表格单元格内容超过限制，已停止同步")
    except UnicodeError:
        _invalid()
    return value


def _column(index):
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _time_value(value):
    if not isinstance(value, dict) or not value:
        _invalid()
    allowed = {"year", "month", "day", "hour", "minute", "second"}
    if set(value) - allowed:
        _invalid()
    has_date = bool(set(value) & {"year", "month", "day"})
    has_time = bool(set(value) & {"hour", "minute", "second"})
    if has_date and not {"year", "month", "day"} <= set(value):
        _invalid()
    for number in value.values():
        _integer(number)
    try:
        date_part = date(value["year"], value["month"], value["day"]).isoformat() if has_date else ""
        time_part = time(value.get("hour", 0), value.get("minute", 0),
                         value.get("second", 0)).isoformat() if has_time else ""
    except (ValueError, OverflowError):
        _invalid("在线表格包含无法识别的日期时间，已停止同步")
    return date_part + (" " if date_part and time_part else "") + time_part


def _link_value(value):
    from .tables import LINK_FIELD_SEP
    if (not isinstance(value, dict) or not {"url", "text"} <= set(value)
            or set(value) - {"url", "text", "overwrite"}
            or "overwrite" in value and type(value["overwrite"]) is not bool):
        _invalid()
    url, text = _string(value["url"]), _string(value["text"])
    if (not url or LINK_FIELD_SEP in url or LINK_FIELD_SEP in text
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)
            or "\\" in url):
        _invalid()
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        _invalid()
    if not parsed.scheme and not parsed.netloc:
        # 内部跳转或未带协议的目标按纯文本保留；不补协议、不生成可执行链接。
        return _string(json.dumps({"text": text, "url": url}, ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":")))
    if (parsed.scheme not in {"http", "https"} or not host or parsed.username is not None
            or parsed.password is not None or port is not None and not 1 <= port <= 65535
            or any(char in host for char in " /\\%")):
        _invalid()
    return _string(text + LINK_FIELD_SEP + url)


def _structured_value(kind, value):
    if not isinstance(value, dict):
        _invalid()
    if kind == "location":
        allowed = {"longitude", "latitude", "name", "uid", "source"}
        if set(value) != allowed:
            _invalid()
        for item in value.values():
            _string(item)
    else:
        if set(value) != {"multiple", "value", "options"} or type(value["multiple"]) is not bool:
            _invalid()
        selected, options = value["value"], value["options"]
        if (not isinstance(selected, list) or not isinstance(options, list)
                or len(selected) > 10000 or len(options) > 10000
                or not value["multiple"] and len(selected) > 1):
            _invalid()
        ids = set()
        for option in options:
            if not isinstance(option, dict) or set(option) != {"id", "text", "color"}:
                _invalid()
            option_id = _string(option["id"])
            _string(option["text"])
            if not option_id or option_id in ids:
                _invalid()
            ids.add(option_id)
            color = option["color"]
            if not isinstance(color, dict) or set(color) != {"red", "green", "blue", "alpha"}:
                _invalid()
            for component in color.values():
                _integer(component, maximum=255)
        selected_ids = set()
        for selected_id in selected:
            _string(selected_id)
            if selected_id not in ids or selected_id in selected_ids:
                _invalid()
            selected_ids.add(selected_id)
    return _string(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _cell_value(cell):
    if not isinstance(cell, dict) or set(cell) - {"cellValue", "cellFormat", "dataType"}:
        _invalid()
    if "cellFormat" in cell and cell["cellFormat"] is not None and not isinstance(cell["cellFormat"], dict):
        _invalid()
    if "dataType" in cell and cell["dataType"] not in _DATA_TYPES:
        _invalid()
    if "cellValue" not in cell:
        if cell.get("dataType") == "FORMUAL":
            _invalid()
        return ""
    value = cell["cellValue"]
    if value is None and cell.get("dataType", "DATA_TYPE_UNSPECIFIED") == "DATA_TYPE_UNSPECIFIED":
        return ""
    if not isinstance(value, dict):
        _invalid()
    if not value:
        if cell.get("dataType") == "FORMUAL":
            _invalid()
        return ""
    # 实际范围读取会同时返回计算值和 formula；这里只保存返回值，
    # 公式源不属于值快照。没有计算值时仍拒绝，不能把公式当成空格。
    if "formula" in value:
        _string(value["formula"])
        value = {key: item for key, item in value.items() if key != "formula"}
    if len(value) != 1 or not set(value) <= _VALUE_TYPES:
        _invalid("在线表格含当前不支持的单元格类型，已停止同步")
    kind, item = next(iter(value.items()))
    if kind == "text":
        if isinstance(item, str) and "\x02" in item:
            _invalid("在线表格包含无法安全保留的单元格值，已停止同步")
        return _string(item)
    if kind == "number":
        if type(item) not in {int, float} or isinstance(item, float) and not math.isfinite(item):
            _invalid()
        return _string(str(item))
    if kind == "link":
        return _link_value(item)
    if kind == "time":
        return _time_value(item)
    return _structured_value(kind, item)


class _Reader:
    def __init__(self, doc_key, tab, scope, auth, opener):
        from .import_local import ImportErrorDetail, ManagedAuth, NoRedirects
        self._auth_error = ImportErrorDetail
        if (not isinstance(doc_key, str) or not _DOC.fullmatch(doc_key)
                or not isinstance(tab, dict) or not isinstance(tab.get("id"), str)
                or not _ID.fullmatch(tab["id"]) or tab.get("type") != "grid"):
            _invalid("在线表格目标无效，已停止同步")
        self.doc_key, self.tab, self.scope = doc_key, tab, scope
        scope.check()
        if auth is None:
            import auth as manager
            try:
                auth = ManagedAuth(lambda: manager.get_cookie("tcdoc_openapi"))
            except ImportErrorDetail:
                _invalid("腾讯文档官方读取认证不可用，已停止同步")
        self.auth = auth
        self.opener = opener if opener is not None else build_opener(NoRedirects())
        self.converter = "/drive/v2/util/converter?" + urlencode({"type": 2, "value": doc_key})
        self.allowed = {self.converter}

    def _headers(self):
        try:
            source = self.auth.headers()
        except self._auth_error:
            _invalid("腾讯文档官方认证已改变或不可用，已停止同步")
        headers = {}
        for name in ("Access-Token", "Client-Id", "Open-Id"):
            value = source.get(name) if isinstance(source, dict) else None
            if (not isinstance(value, str) or not value or len(value) > 16384
                    or any(ord(char) < 33 or ord(char) > 126 for char in value)):
                _invalid("腾讯文档官方认证格式不可用，已停止同步")
            headers[name] = value
        return {**headers, "Accept": "application/json", "Accept-Encoding": "identity"}

    def request(self, path):
        from .http_api import _load_json
        self.scope.check()
        if path not in self.allowed:
            _invalid("在线表格请求目标未通过校验，已停止同步")
        url = _API_ROOT + path
        try:
            with ExitStack() as stack:
                with self.scope.effect():
                    self.scope.reserve_request()
                    request = Request(url, headers=self._headers(), method="GET")
                    response = stack.enter_context(self.opener.open(
                        request, timeout=min(30.0, self.scope.remaining())))
                self.scope.check()
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                if type(status) is not int or not 200 <= status < 300:
                    _invalid("在线表格官方接口读取失败，已停止同步")
                if hasattr(response, "geturl") and response.geturl() != url:
                    _invalid("在线表格官方接口发生异常跳转，已停止同步")
                media = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                encoding = (response.headers.get("Content-Encoding") or "identity").strip().lower()
                if (media not in {"application/json", "text/json", "text/plain"}
                        and not (media.startswith("application/") and media.endswith("+json"))
                        or encoding != "identity"):
                    _invalid("在线表格官方接口响应类型异常，已停止同步")
                parts, size = [], 0
                while True:
                    self.scope.check()
                    block = response.read(min(65536, MAX_RESPONSE_BYTES + 1 - size))
                    if not isinstance(block, bytes):
                        _invalid()
                    self.scope.consume_bytes(len(block))
                    size += len(block)
                    if size > MAX_RESPONSE_BYTES:
                        _invalid("在线表格官方接口响应超过限制，已停止同步")
                    if not block:
                        break
                    parts.append(block)
                self.scope.check()
                raw = b"".join(parts)
                self.scope.consume_decoded_bytes(len(raw))
                text = raw.decode("utf-8")
                parsed = _load_json(text, check=self.scope.check)
        except HTTPError as exc:
            exc.close()
            raise GridReadError("在线表格官方接口读取失败，已停止同步") from None
        except (URLError, TimeoutError, OSError):
            raise GridReadError("在线表格官方接口连接失败，已停止同步") from None
        except (ValueError, UnicodeError, RecursionError):
            raise GridReadError("在线表格官方接口响应无法解析，已停止同步") from None
        # 同一 ManagedAuth 快照在响应结束后也须成立，包含最后一次元数据请求。
        self._headers()
        self.scope.check()
        if not isinstance(parsed, dict):
            _invalid()
        codes = [parsed[key] for key in ("ret", "code") if key in parsed]
        if any(type(code) is not int or code != 0 for code in codes) or "error" in parsed:
            _invalid("在线表格官方接口未返回成功结果，已停止同步")
        if codes:
            if "data" in parsed:
                if not isinstance(parsed["data"], dict):
                    _invalid()
                return parsed["data"]
            return {key: item for key, item in parsed.items()
                    if key not in {"ret", "code", "msg", "message"}}
        return parsed

    def metadata(self, path):
        data = self.request(path)
        properties = data.get("properties")
        if not isinstance(properties, list) or len(properties) > 2000:
            _invalid("无法完整核对在线表格工作表信息，已停止同步")
        matches = []
        for prop in properties:
            self.scope.check()
            if not isinstance(prop, dict):
                _invalid()
            if prop.get("sheetId") == self.tab["id"]:
                matches.append(prop)
        if len(matches) != 1:
            _invalid("未能唯一核对在线表格目标工作表，已停止同步")
        target = matches[0]
        title = _string(target.get("title"))
        rows = _integer(target.get("rowCount"))
        cols = _integer(target.get("columnCount"))
        if rows > MAX_ROWS or cols > MAX_COLS or rows * cols > MAX_CELLS:
            _invalid("在线表格已用区域超过本次完整同步限制，已停止同步")
        for key, used in (("rowTotal", rows), ("columnTotal", cols)):
            if key in target:
                _integer(target[key], minimum=used)
        return target["sheetId"], title, rows, cols

    def read(self):
        converted = self.request(self.converter)
        file_id = converted.get("fileID")
        if not isinstance(file_id, str) or not _FILE.fullmatch(file_id):
            _invalid("未能核对在线表格文件标识，已停止同步")
        base = "/spreadsheet/v3/files/" + quote(file_id, safe="")
        metadata_path = base + "?concise=0"
        self.allowed.add(metadata_path)
        boundary = self.metadata(metadata_path)
        tab_id, title, row_count, col_count = boundary
        self.scope.consume_sheet_work(row_count * col_count, 0)
        columns = [{"id": _column(index), "name": _column(index), "type": 1, "typeName": "文本"}
                   for index in range(1, col_count + 1)]
        rows = []
        for index in range(row_count):
            if index % 128 == 0:
                self.scope.check()
            rows.append({"record_id": f"grid-row:{index + 1}", "row_no": index + 1, "values": {}})
        text_bytes = 0
        for left in range(0, col_count, 200):
            width = min(200, col_count - left)
            height_limit = min(1000, 10000 // width)
            for top in range(0, row_count, height_limit):
                self.scope.check()
                height = min(height_limit, row_count - top)
                address = f"{_column(left + 1)}{top + 1}:{_column(left + width)}{top + height}"
                path = base + "/" + quote(tab_id, safe="") + "/" + address
                self.allowed.add(path)
                try:
                    tile = self.request(path).get("gridData")
                finally:
                    self.allowed.discard(path)
                if (not isinstance(tile, dict) or set(tile) - {
                        "startRow", "startColumn", "rows", "rowMetadata", "columnMetadata"}
                        or type(tile.get("startRow")) is not int or tile["startRow"] != top
                        or type(tile.get("startColumn")) is not int or tile["startColumn"] != left):
                    _invalid("在线表格分块位置无法核对，已停止同步")
                for key in ("rowMetadata", "columnMetadata"):
                    if key in tile and not isinstance(tile[key], list):
                        _invalid()
                tile_rows = tile.get("rows")
                if not isinstance(tile_rows, list) or len(tile_rows) != height:
                    _invalid("在线表格返回的分块行数不完整，已停止同步")
                for offset, tile_row in enumerate(tile_rows):
                    self.scope.check()
                    if not isinstance(tile_row, dict) or set(tile_row) != {"values"}:
                        _invalid()
                    values = tile_row["values"]
                    if not isinstance(values, list) or len(values) != width:
                        _invalid("在线表格返回的分块列数不完整，已停止同步")
                    target = rows[top + offset]["values"]
                    for column_offset, cell in enumerate(values):
                        rendered = _cell_value(cell)
                        text_bytes += len(rendered.encode("utf-8"))
                        if text_bytes > _MAX_TEXT_BYTES:
                            _invalid("在线表格文本总量超过限制，已停止同步")
                        target[columns[left + column_offset]["id"]] = rendered
        if self.metadata(metadata_path) != boundary:
            _invalid("在线表格工作表信息在读取期间变化，请重新同步")
        self._headers()
        self.scope.check()
        return {"tab_id": tab_id, "tab_name": title, "kind": "grid", "columns": columns,
                "rows": rows, "expected_rows": row_count}


def fetch_sheet(doc_key, tab, scope, *, auth=None, opener=None) -> dict:
    """在调用方同一身份/配额中完整读取已用值；失败不返回部分表。

    仅保留官方范围接口提供的值与坐标；公式源、图片二进制、合并和版式
    不属于此适配器的完整性承诺。调用方仍须核对整文档版本再提交快照。
    """
    pull_layers.require("table.grid", pull_layers.API)
    try:
        return _Reader(doc_key, tab, scope, auth, opener).read()
    except (TypeError, KeyError, IndexError, AttributeError, OverflowError, UnicodeError):
        raise GridReadError("在线表格响应结构无法完整核对，已停止同步") from None

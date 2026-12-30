"""Read-only, bounded business-result adapters for the proofreading service.

L4 parsers only: the L3 source catalogue supplies approved business locations.
No owner initialisation, configuration discovery, network, migrations or cloud
writes occur here. SQLite is copied with its stable WAL into an ephemeral
directory before SQLite opens it, so the source never gains an SHM/journal.
Limits are failures, never successful partial/empty results. Source values stay
nested; field discovery and JSON Pointer selection belong to the service.
"""
from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import time
import zipfile
from datetime import date, datetime, time as datetime_time
from pathlib import Path, PurePosixPath

from .reader_documents import DocumentError, dataset, decode_text, read_document
from .reader_media import AUDIO_SUFFIXES, IMAGE_SUFFIXES, VIDEO_SUFFIXES, MediaError, image_metadata, read_media
from .reference_sampling import Sampler

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_MEMBER_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10002
MAX_COMPRESSION_RATIO = 1000
MAX_DB_BYTES = 512 * 1024 * 1024
MAX_ROWS = 100000
MAX_TOTAL_ROWS = 250000
MAX_DATASETS = 256
MAX_COLUMNS = 2048
MAX_DEPTH = 32
MAX_NODES = 2000000
MAX_CELL_CHARS = 2 * 1024 * 1024
MAX_READ_SECONDS = 60
_EXCEL = {".xlsx", ".xlsm", ".xltx", ".xltm"}
_DATABASE = {".db", ".sqlite", ".sqlite3", ".db3"}
_OTHER_ARCHIVES = {".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".tbz2", ".xz", ".txz",
                   ".cab", ".iso", ".zst", ".lzma", ".zipx", ".001", ".jar", ".apk", ".epub", ".pptx"}
_DOCUMENTS = {".txt", ".md", ".markdown", ".html", ".htm", ".docx", ".pdf", ".xml", ".ttml",
              ".srt", ".ass", ".ssa", ".vtt", ".lrc", ".yrc", ".krc", ".krcd", ".ksc", ".qrc",
              ".trc", ".elrc", ".edl", ".ffmeta", ".ffmetadata"}
_SECRET_KEYS = {"cookie", "cookies", "authorization", "accesstoken", "refreshtoken", "idtoken",
                "clientsecret", "password", "passwd", "apikey", "secretkey", "sessionkey",
                "storagestate", "loginstate", "browserstorage", "tcdocstate"}
# Exact platform metadata flag; its value must be a boolean, never credential text.
_BUSINESS_BOOLEAN_KEYS = frozenset({"is_audio_url_with_cookie"})
_DETAIL_IDENTITIES = frozenset({
    "video_id", "bvid", "aweme_id", "note_id", "song_id", "album_id",
    "product_id", "item_id", "event_id", "activity_id", "article_id", "comment_id",
    "视频ID", "歌曲ID", "专辑ID", "商品ID", "演出ID", "活动ID", "文章ID", "评论ID",
})
_SENSITIVE_NAMES = {"config.json", "cookies.json", "cookie.txt", "tcdoc_state.json", "storage_state.json",
                    "credentials.json", "login_state.json", "localstorage", "sessionstorage", "browser",
                    "browser_profile", "browser_profiles", "profiles", "user data", "login data", "web data"}
_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10)}


class ReaderError(ValueError):
    """A safe display message; never wrap a raw exception into the message."""


def _secret_key(value):
    if value in _BUSINESS_BOOLEAN_KEYS:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", str(value).lower())
    return normalized in _SECRET_KEYS or "cookie" in normalized or normalized.endswith(("accesstoken", "refreshtoken", "clientsecret"))


def _protected_field(key, value):
    return _secret_key(key) or key in _BUSINESS_BOOLEAN_KEYS and type(value) is not bool


def _sensitive_component(value):
    low = str(value).lower()
    stem = Path(low).stem
    return low in _SENSITIVE_NAMES or "cookie" in low or stem in {"credentials", "storage_state", "login_state", "tcdoc_state"}


def _reparse(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                           & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def _safe_path(path, root=None):
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\x00" in raw or raw.startswith(("\\\\", "//")):
        raise ReaderError("仅允许受控本地业务文件路径")
    candidate = Path(raw)
    if ".." in candidate.parts:
        raise ReaderError("文件路径不允许包含上级目录跳转")
    if root is None:
        candidate = candidate.absolute()
        base = candidate.parent
    else:
        if os.fspath(root).startswith(("\\\\", "//")):
            raise ReaderError("数据目录必须是受控本地目录")
        base = Path(root).absolute()
        candidate = (base / candidate if not candidate.is_absolute() else candidate).absolute()
    if any(":" in part for part in candidate.parts if part != candidate.anchor):
        raise ReaderError("文件路径不允许备用数据流或设备标识")
    try:
        candidate.relative_to(base)
        candidate.resolve(strict=True).relative_to(base.resolve(strict=True))
    except (ValueError, OSError, RuntimeError) as exc:
        raise ReaderError("文件不存在或超出已登记的数据目录") from exc
    for part in candidate.parts:
        if _sensitive_component(part):
            raise ReaderError("认证、配置或浏览器状态文件不属于校对数据源")
        if part.rstrip(" .").split(".", 1)[0].upper() in _DEVICES:
            raise ReaderError("不允许读取设备路径")
    for ancestor in reversed((candidate, *candidate.parents)):
        if _reparse(ancestor):
            raise ReaderError("数据源路径不允许符号链接、目录联接或重解析点")
    if not candidate.is_file():
        raise ReaderError("数据源不是普通文件")
    return candidate, base


def _stamp(path):
    try:
        if _reparse(path) or not path.is_file():
            raise ReaderError("数据源或数据库附属文件含不允许的链接")
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except FileNotFoundError:
        return None


def _read_bytes(path, check, limit=MAX_FILE_BYTES):
    before = _stamp(path)
    if before is None or before[2] > limit:
        raise ReaderError("文件不存在或大小超过安全上限")
    parts, size = [], 0
    with path.open("rb") as stream:
        while True:
            check()
            part = stream.read(1024 * 1024)
            if not part:
                break
            size += len(part)
            if size > limit:
                raise ReaderError("读取时文件大小超过安全上限")
            parts.append(part)
    if before != _stamp(path):
        raise ReaderError("数据文件正在更新，请采集结束后重试")
    return b"".join(parts)


def _tree(value, check):
    stack, count = [(value, 0)], 0
    while stack:
        current, depth = stack.pop()
        count += 1
        if count % 1024 == 0:
            check()
        if depth > MAX_DEPTH or count > MAX_NODES:
            raise ReaderError("字段嵌套深度或值数量超过安全上限，未返回部分数据")
        if isinstance(current, dict):
            if len(current) > MAX_COLUMNS:
                raise ReaderError("单条记录字段数量超过安全上限")
            for key, child in current.items():
                if _protected_field(key, child):
                    raise ReaderError("检测到认证或凭据字段，已阻止读取该文件")
                if len(str(key)) > 4096:
                    raise ReaderError("字段名称超过安全上限")
                stack.append((child, depth + 1))
        elif isinstance(current, (list, tuple)):
            if len(current) > MAX_TOTAL_ROWS:
                raise ReaderError("数组长度超过安全上限")
            stack.extend((child, depth + 1) for child in current)
        elif isinstance(current, str) and len(current) > MAX_CELL_CHARS:
            raise ReaderError("单个字段内容超过安全上限，未截断原值")
        elif isinstance(current, float) and not math.isfinite(current):
            raise ReaderError("字段含非有限数值，无法安全读取")
        elif current is not None and not isinstance(current, (str, bool, int, float)):
            raise ReaderError("字段含不支持的数据类型")


def _json(data, check):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ReaderError("JSON 含重复字段，无法确定原值")
            out[key] = value
        return out

    def constant(_value):
        raise ReaderError("JSON 含非标准数值")

    check()
    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
    except ReaderError:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ReaderError("JSON 内容损坏、编码无效或嵌套过深") from exc
    _tree(value, check)
    return value


def _pointer(value):
    return str(value).replace("~", "~0").replace("/", "~1")


def _records(value):
    if isinstance(value, list):
        return [item if isinstance(item, dict) else {"value": item} for item in value]
    if isinstance(value, dict):
        return [value] if value else []
    return [{"value": value}]


def _json_datasets(value, fmt="JSON", prefix=""):
    out = [dataset(prefix + "json:/", "记录", fmt, _records(value), evidence=[{"pointer": ""}])]
    stack = [(value, "")]
    while stack:
        node, pointer = stack.pop()
        if not isinstance(node, dict):
            continue
        for key, child in node.items():
            path = pointer + "/" + _pointer(key)
            if isinstance(child, list):
                out.append(dataset(prefix + "json:" + path, str(key) or "记录", fmt, _records(child),
                                   evidence=[{"pointer": path}]))
            elif isinstance(child, dict):
                stack.append((child, path))
            if len(out) > MAX_DATASETS:
                raise ReaderError("JSON 数据集数量超过安全上限")
    return out


def _reference_json(data, fmt, check, sampler):
    """Decode selected complete records, retaining parent metadata separately.

    Unselected array bodies are scanned for safe structure, not materialised as
    Python records. Arrays *inside* a selected record remain complete.
    """
    text = decode_text(data)
    def nonstandard(_value):
        raise ReaderError("JSON 含非标准数值")
    decoder = json.JSONDecoder(object_pairs_hook=_unique_pairs, parse_constant=nonstandard)
    windows = {}

    def space(index):
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        return index

    def raw(index):
        check()
        try:
            value, end = decoder.raw_decode(text, index)
        except (ValueError, RecursionError) as exc:
            raise ReaderError("JSON 内容损坏、编码无效或嵌套过深") from exc
        _tree(value, check)
        return value, end

    def skip(index, depth=0):
        # Validate omitted structure and protected keys without materialising
        # its records. Selected records alone become complete Python trees.
        check()
        index = space(index)
        if depth > MAX_DEPTH or index >= len(text):
            raise ReaderError("JSON 嵌套过深或结构未闭合")
        opener = text[index]
        if opener not in "[{":
            _value, end = raw(index)
            return end
        closer = "}" if opener == "{" else "]"
        index, keys = space(index + 1), set()
        while index < len(text) and text[index] != closer:
            protected_boolean = False
            if opener == "{":
                key, index = raw(index)
                if not isinstance(key, str) or key in keys or _secret_key(key):
                    raise ReaderError("JSON 含重复、无效或受保护字段")
                keys.add(key)
                if len(keys) > MAX_COLUMNS:
                    raise ReaderError("JSON 字段数量超过安全上限")
                index = space(index)
                if index >= len(text) or text[index] != ":":
                    raise ReaderError("JSON 对象字段结构无效")
                index = space(index + 1)
                protected_boolean = key in _BUSINESS_BOOLEAN_KEYS
            if protected_boolean:
                value, index = raw(index)
                if type(value) is not bool:
                    raise ReaderError("检测到受保护认证字段，已阻止读取该文件")
            else:
                index = skip(index, depth + 1)
            index = space(index)
            if index < len(text) and text[index] == ",":
                index = space(index + 1)
                if index >= len(text) or text[index] == closer:
                    raise ReaderError("JSON 含无效尾随分隔符")
            elif index >= len(text) or text[index] != closer:
                raise ReaderError("JSON 数组或对象结构无效")
        if index >= len(text):
            raise ReaderError("JSON 数组或对象未闭合")
        return index + 1

    def array(index, pointer):
        window = sampler.window("json:" + (pointer or "/"), pointer.rsplit("/", 1)[-1], fmt)
        windows[pointer] = window
        values, index = [], space(index + 1)
        while index < len(text) and text[index] != "]":
            if window.skipped >= window.offset and len(values) >= window.limit:
                window.has_more = True
                index = skip(index)
            else:
                value, index = raw(index)
                if window.skipped < window.offset:
                    window.skipped += 1
                else:
                    values.append(value)
            index = space(index)
            if index < len(text) and text[index] == ",":
                index = space(index + 1)
                if index >= len(text) or text[index] == "]":
                    raise ReaderError("JSON 数组含无效尾随分隔符")
            elif index >= len(text) or text[index] != "]":
                raise ReaderError("JSON 数组结构无效")
        if index >= len(text):
            raise ReaderError("JSON 数组未闭合")
        return values, index + 1

    def container(index, pointer="", depth=0):
        check()
        if depth > MAX_DEPTH:
            raise ReaderError("JSON 嵌套深度超过安全上限")
        index = space(index)
        if index >= len(text):
            raise ReaderError("JSON 内容为空或未闭合")
        if text[index] == "[":
            return array(index, pointer)
        if text[index] != "{":
            return raw(index)
        value, index = {}, space(index + 1)
        while index < len(text) and text[index] != "}":
            key, index = raw(index)
            if not isinstance(key, str) or key in value or _secret_key(key):
                raise ReaderError("JSON 含重复、无效或受保护字段")
            index = space(index)
            if index >= len(text) or text[index] != ":":
                raise ReaderError("JSON 对象字段结构无效")
            if pointer == "" and key in _DETAIL_IDENTITIES:
                # A saved detail object is one complete business record. Its
                # nested parameter arrays are fields, not independent samples.
                windows.clear()
                return raw(space(0))
            if key in {"raw_data", "raw_json", "payload", "_decoded"}:
                child, index = raw(space(index + 1))
            else:
                child, index = container(index + 1, pointer + "/" + _pointer(key), depth + 1)
            if _protected_field(key, child):
                raise ReaderError("检测到认证或凭据字段，已阻止读取该文件")
            value[key] = child
            if len(value) > MAX_COLUMNS:
                raise ReaderError("JSON 字段数量超过安全上限")
            index = space(index)
            if index < len(text) and text[index] == ",":
                index = space(index + 1)
                if index >= len(text) or text[index] == "}":
                    raise ReaderError("JSON 对象含无效尾随分隔符")
            elif index >= len(text) or text[index] != "}":
                raise ReaderError("JSON 对象结构无效")
        if index >= len(text):
            raise ReaderError("JSON 对象未闭合")
        return value, index + 1

    value, end = container(0)
    if space(end) != len(text):
        raise ReaderError("JSON 含多余内容")
    result = _json_datasets(value, fmt)
    def parent_fields(node):
        if not isinstance(node, dict):
            return node
        return {key: child if key in {"raw_data", "raw_json", "payload", "_decoded"} else parent_fields(child)
                for key, child in node.items() if key in {"raw_data", "raw_json", "payload", "_decoded"} or not isinstance(child, list)}
    parent = parent_fields(value) if isinstance(value, dict) else {}
    for item in result:
        if parent:
            item["parent_context"] = parent
        pointer = item["evidence"][0]["pointer"]
        if pointer in windows:
            windows[pointer].attach(item)
        else:
            window = sampler.window(item["key"], item["name"], fmt)
            if isinstance(value, dict) and windows and pointer == "":
                # Parent metadata supplies context, but the sampled container
                # is not presented as a complete business record.
                item["sample_container"] = True
                window.attach(item)
            else:
                item["rows"] = window.take(item["rows"], check)
                window.attach(item)
    return result


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReaderError("JSON 含重复字段，无法确定原值")
        result[key] = value
    return result


def _json_lines(data, check, sample_rows=None):
    window = sample_rows.window("records", "记录", "JSONL") if sample_rows is not None else None
    text = decode_text(data)
    def values():
        count = 0
        for number, line in enumerate(io.StringIO(text), 1):
            check()
            if not line.strip():
                continue
            if len(line) > MAX_CELL_CHARS:
                raise ReaderError(f"JSONL 第 {number} 行超过安全上限")
            count += 1
            if sample_rows is None and count > MAX_ROWS:
                raise ReaderError("JSONL 行数超过安全上限，未返回部分数据")
            try:
                value = _json(line, check)
            except ReaderError as exc:
                raise ReaderError(f"JSONL 第 {number} 行无效；整批未作为成功结果返回") from exc
            yield value if isinstance(value, dict) else {"value": value}
    rows = window.take(values(), check) if window else list(values())
    if len(rows) > MAX_ROWS:
        raise ReaderError("JSONL 行数超过安全上限，未返回部分数据")
    data = dataset("records", "记录", "JSONL", rows, evidence=[{"kind": "line_order", "first_line": 1}])
    return [window.attach(data) if window else data]


def _headers(values):
    used, out = set(), []
    for index, value in enumerate(values, 1):
        base = str(value).strip() if value is not None else ""
        base = base or f"列{index}"
        candidate, n = base, 2
        while candidate in used:
            candidate, n = f"{base}_{n}", n + 1
        used.add(candidate)
        out.append(candidate)
    return out


def _csv(data, suffix, check, sample_rows=None):
    text = decode_text(data)
    if not text.strip():
        return [dataset("table", "表格", suffix[1:].upper(), [])]
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",\t;") if suffix != ".tsv" else csv.excel_tab
    except csv.Error:
        dialect = csv.excel
    window = sample_rows.window("table", "表格", suffix[1:].upper()) if sample_rows is not None else None
    raw, width = [], 0
    try:
        for row in csv.reader(io.StringIO(text, newline=""), dialect, strict=True):
            check()
            if len(raw) > MAX_ROWS or len(row) > MAX_COLUMNS:
                raise ReaderError("表格行数或列数超过安全上限")
            if not raw:
                if any(_protected_field(name, None) for name in _headers(row)):
                    raise ReaderError("检测到认证或凭据字段，已阻止读取该文件")
                raw.append(row)
                width = len(row)
                continue
            if any(len(value) > MAX_CELL_CHARS for value in row):
                raise ReaderError("单个字段内容超过安全上限，未截断原值")
            if window is not None and not any(value.strip() for value in row):
                continue
            if window is not None and window.skipped < window.offset:
                window.skipped += 1
                continue
            if window is not None and len(raw) > window.limit:
                window.has_more = True
                continue
            raw.append(row)
            width = max(width, len(row))
    except csv.Error as exc:
        raise ReaderError("CSV/TSV 引号、列分隔或单元格大小无效") from exc
    if not raw:
        return [dataset("table", "表格", suffix[1:].upper(), [])]
    names = _headers(raw[0] + [None] * (width - len(raw[0])))
    rows = [{name: row[index] if index < len(row) else "" for index, name in enumerate(names)}
            for row in raw[1:] if any(value.strip() for value in row)]
    data = dataset("table", "表格", suffix[1:].upper(), rows, evidence=[{"header_row": 1}])
    return [window.attach(data) if window else data]


def _zip_info(archive, check):
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ReaderError("压缩包条目数量超过安全上限")
    seen, total = set(), 0
    for item in infos:
        check()
        name = item.filename
        pure = PurePosixPath(name)
        parts = pure.parts
        if (not name or len(name) > 2048 or "\x00" in name or "\\" in name or ":" in name
                or pure.is_absolute() or ".." in parts or name in seen
                or stat.S_ISLNK(item.external_attr >> 16)
                or any(_sensitive_component(part) for part in parts)
                or any(part.rstrip(" .").split(".", 1)[0].upper() in _DEVICES for part in parts)):
            raise ReaderError("压缩包含重复条目、不安全路径或链接")
        if item.flag_bits & 1:
            raise ReaderError("加密压缩包不能自动读取，校对层不接收或保存密码")
        if item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            raise ReaderError("压缩包使用不支持的压缩算法")
        if item.file_size < 0 or item.file_size > MAX_ARCHIVE_BYTES or item.file_size > max(1, item.compress_size) * MAX_COMPRESSION_RATIO:
            raise ReaderError("压缩包条目大小或压缩比超过安全上限")
        total += item.file_size
        if total > MAX_ARCHIVE_BYTES:
            raise ReaderError("压缩包展开总量超过安全上限")
        seen.add(name)
    return infos


def _member(archive, name, check, limit=MAX_MEMBER_BYTES):
    item = archive.getinfo(name)
    if item.file_size > limit:
        raise ReaderError("包内业务内容超过安全上限")
    size, parts = 0, []
    with archive.open(item) as stream:
        while True:
            check()
            part = stream.read(min(1024 * 1024, limit - size + 1))
            if not part:
                break
            size += len(part)
            if size > limit:
                raise ReaderError("包内业务内容超过安全上限")
            parts.append(part)
    if size != item.file_size:
        raise ReaderError("包内业务内容长度校验失败")
    return b"".join(parts)


def _cell(value):
    if isinstance(value, (datetime, date, datetime_time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return {"binary_bytes": len(value)}
    return value


def _excel(path, check, sample_rows=None):
    try:
        from openpyxl import load_workbook
    except ImportError:
        return [dataset("workbook", "工作簿", "EXCEL", [], status="missing_dependency",
                        message="缺少 Excel 读取组件 openpyxl，请在全局设置中检查依赖")]
    with zipfile.ZipFile(path) as archive:
        _zip_info(archive, check)
        for item in archive.infolist():
            if item.filename.lower().endswith(".xml"):
                data = _member(archive, item.filename, check)
                if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I):
                    raise ReaderError("Excel XML 含不允许的实体声明")
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    cached = None
    try:
        cached = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        if len(workbook.worksheets) > MAX_DATASETS:
            raise ReaderError("Excel 工作表数量超过安全上限")
        out = []
        for sheet in workbook.worksheets:
            check()
            if (sample_rows is None and (sheet.max_row or 0) > MAX_ROWS + 1) or (sheet.max_column or 0) > MAX_COLUMNS:
                raise ReaderError("Excel 工作表行列数量超过安全上限")
            # Some producer files understate their used range; do not lose cells
            # merely because the workbook dimension metadata is stale.
            sheet.reset_dimensions()
            cached[sheet.title].reset_dimensions()
            iterator = sheet.iter_rows()
            cache_iterator = cached[sheet.title].iter_rows(values_only=True)
            first = next(iterator, ())
            next(cache_iterator, ())
            raw_headers = [cell.value for cell in first]
            window = sample_rows.window("sheet:" + sheet.title, sheet.title, path.suffix[1:].upper()) if sample_rows is not None else None
            raw_rows, formulas, width = [], False, len(raw_headers)
            for row_number, cells in enumerate(iterator, 2):
                check()
                cache_values = next(cache_iterator, ())
                if row_number > MAX_ROWS + 1 or len(cells) > MAX_COLUMNS:
                    raise ReaderError("Excel 工作表实际行列数量超过安全上限")
                values = []
                for index, cell in enumerate(cells):
                    value = cell.value
                    if cell.data_type == "f":
                        formulas = True
                        value = {"formula": value, "cached_value": _cell(cache_values[index]) if index < len(cache_values) else None}
                    values.append(_cell(value))
                if any(value is not None and value != "" for value in values):
                    if window is not None and window.skipped < window.offset:
                        window.skipped += 1
                        continue
                    if window is not None and len(raw_rows) >= window.limit:
                        window.has_more = True
                        break
                    raw_rows.append(values)
                    width = max(width, len(values))
            names = _headers(raw_headers + [None] * (width - len(raw_headers)))
            rows = [{name: values[index] if index < len(values) else None for index, name in enumerate(names)}
                    for values in raw_rows]
            message = "公式保留原文与 cached_value；不执行公式、外链或宏，缓存可能为空或过期" if formulas else "不执行公式、外链或宏"
            data = dataset("sheet:" + sheet.title, sheet.title, path.suffix[1:].upper(), rows,
                           message=message, evidence=[{"sheet": sheet.title, "header_row": 1}])
            out.append(window.attach(data) if window else data)
        return out
    finally:
        workbook.close()
        if cached is not None:
            cached.close()


def _copy(source, target, check):
    remaining = MAX_DB_BYTES
    with source.open("rb") as reader, target.open("wb") as writer:
        while True:
            check()
            block = reader.read(min(1024 * 1024, remaining + 1))
            if not block:
                break
            remaining -= len(block)
            if remaining < 0:
                raise ReaderError("数据库快照超过安全上限")
            writer.write(block)


def _sqlite(path, root, check, notify, allowed_tables, allow_missing_tables=False, sample_rows=None):
    if allow_missing_tables and allowed_tables is None:
        raise ReaderError("兼容旧库缺表时必须指定业务表白名单，未读取全库")
    # Do not import database owners: many read-looking functions initialise or migrate.
    from toolbox import dolt_runtime as _dolt_rt
    _dolt_entry = _dolt_rt.get_entry_for_path(path) if _dolt_rt.enabled() else None
    with contextlib.ExitStack() as _stack:
        if _dolt_entry is not None:
            connection = sqlite3.connect(str(path), timeout=2)
        else:
            folder = _stack.enter_context(tempfile.TemporaryDirectory(prefix="fmjj-proofreading-db-"))
            target = Path(folder) / "data.db"
            wal, journal = Path(str(path) + "-wal"), Path(str(path) + "-journal")
            target_wal = Path(str(target) + "-wal")
            for attempt in range(2):
                check()
                for sidecar in (wal, journal):
                    if sidecar.exists():
                        _safe_path(sidecar, root)
                before = tuple(_stamp(item) for item in (path, wal, journal))
                if before[0] is None or before[2] and before[2][2]:
                    raise ReaderError("数据库正在更新或回滚日志待处理，请稍后重试")
                if sum(item[2] for item in before[:2] if item) > MAX_DB_BYTES:
                    raise ReaderError("数据库和 WAL 快照合计超过安全上限")
                _copy(path, target, check)
                if before[1] is not None:
                    _copy(wal, target_wal, check)
                elif target_wal.exists():
                    target_wal.unlink()
                if before == tuple(_stamp(item) for item in (path, wal, journal)):
                    break
            else:
                raise ReaderError("数据库连续更新，未取得一致快照")
            with target.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\x00":
                    raise ReaderError("文件不是可读取的 SQLite 数据库")
            connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=2)
        stopped = [False]
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("BEGIN")
            def interrupt():
                try:
                    check()
                except (InterruptedError, ReaderError):
                    stopped[0] = True
                    return 1
                return 0

            connection.set_progress_handler(interrupt, 1000)
            tables = connection.execute("SELECT name, sql FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
            selected = None if allowed_tables is None else ({allowed_tables} if isinstance(allowed_tables, str) else {str(name) for name in allowed_tables})
            missing = set()
            if selected is not None:
                tables = [(name, sql) for name, sql in tables if name in selected]
                missing = selected - {name for name, _sql in tables}
                if missing and not allow_missing_tables:
                    raise ReaderError("指定的业务数据表不存在")
                if allow_missing_tables and not tables:
                    return [dataset("database", "数据库", "SQLITE", [], status="empty",
                                    message="当前旧库没有白名单中的业务表；未读取任何其他表",
                                    evidence=[{"selection": "allowed_tables_only", "requested_tables": sorted(selected)}])]
            if len(tables) > MAX_DATASETS:
                raise ReaderError("SQLite 数据表数量超过安全上限")
            out, total_rows = [], 0
            for name, statement in tables:
                check()
                notify("正在读取 SQLite 业务表")
                if _secret_key(name) or _sensitive_component(name):
                    raise ReaderError("数据库含认证或凭据表，已阻止读取")
                if re.match(r"\s*CREATE\s+VIRTUAL\s+TABLE", statement or "", re.I):
                    out.append(dataset(name, name, "SQLITE", [], status="unsupported",
                                       message="不执行 SQLite 虚拟表或扩展模块"))
                    continue
                quoted = '"' + name.replace('"', '""') + '"'
                query = "SELECT * FROM " + quoted
                window = sample_rows.window(name, name, "SQLITE", [{"table": name}]) if sample_rows is not None else None
                related = (sample_rows is not None and name == "record_extra"
                           and selected is not None and {"records", "record_extra"} <= selected
                           and any(table == "records" for table, _sql in tables))
                if related:
                    # Extension rows are parameters of the sampled parent records.
                    # Limiting this table independently would silently drop fields.
                    parent = sample_rows.window("records", "records", "SQLITE", [{"table": "records"}])
                    cursor = connection.execute(query + ' WHERE record_id IN (SELECT id FROM "records" LIMIT ? OFFSET ?)',
                                                (parent.limit, parent.offset))
                else:
                    if window is not None:
                        window.skipped = connection.execute(
                            'SELECT COUNT(*) FROM (SELECT 1 FROM ' + quoted + ' LIMIT ?)', (window.offset,)).fetchone()[0]
                        cursor = connection.execute(query + " LIMIT ? OFFSET ?", (window.limit + 1, window.offset))
                    else:
                        cursor = connection.execute(query)
                names = [column[0] for column in cursor.description or ()]
                if len(names) > MAX_COLUMNS or any(_secret_key(column) for column in names):
                    raise ReaderError("SQLite 列数超过安全上限或包含认证字段")
                rows, binary = [], False
                while True:
                    check()
                    batch = cursor.fetchmany(512)
                    if not batch:
                        break
                    for values in batch:
                        binary |= any(isinstance(value, bytes) for value in values)
                        rows.append(dict(zip(names, (_cell(value) for value in values))))
                    total_rows += len(batch)
                    if len(rows) > MAX_ROWS or total_rows > MAX_TOTAL_ROWS:
                        raise ReaderError("SQLite 记录数超过安全上限，未返回部分表格")
                message = "BLOB 仅登记字节数，不将二进制当作文本" if binary else "使用源库及 WAL 的一致只读副本"
                if sample_rows is not None:
                    if not related:
                        window.has_more = len(rows) > window.limit
                        rows = rows[:window.limit]
                    message = (f"仅参考取样，最多 {sample_rows.limit} 条主记录"
                               + ("及其完整扩展参数；" if related else "；") + message)
                evidence = {"table": name, "snapshot": "stable_db_and_wal"}
                if allow_missing_tables:
                    evidence.update(selection="allowed_tables_only", missing_tables=sorted(missing))
                    if missing:
                        message += f"；当前旧库缺少 {len(missing)} 个可选业务表，仅读取白名单中现存表"
                data = dataset(name, name, "SQLITE", rows, message=message, evidence=[evidence])
                out.append(window.attach(data) if window is not None else data)
            return out or [dataset("database", "数据库", "SQLITE", [])]
        except sqlite3.Error as exc:
            check()
            if stopped[0]:
                raise ReaderError("SQLite 查询超过安全时限") from exc
            raise ReaderError("SQLite 快照损坏、格式不支持或查询失败") from exc
        finally:
            connection.close()


def _tcdoc(archive, infos, check):
    names = {item.filename for item in infos}
    if not {"manifest.json", "content.json"} <= names or any(name not in ("manifest.json", "content.json") and not re.fullmatch(r"assets/[0-9a-f]{64}", name) for name in names):
        raise ReaderError("TCDOC 文件清单无效")
    manifest = _json(_member(archive, "manifest.json", check, 8 * 1024 * 1024), check)
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ReaderError("不支持该 TCDOC 格式版本")
    files, assets, meta = manifest.get("files"), manifest.get("assets"), manifest.get("meta")
    if (not isinstance(files, dict) or set(files) != names - {"manifest.json"}
            or not isinstance(assets, dict) or not isinstance(meta, dict)
            or meta.get("source") not in ("tables", "body")
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", str(manifest.get("doc_key") or ""))
            or set(assets) != {name.split("/", 1)[1] for name in names if name.startswith("assets/")}):
        raise ReaderError("TCDOC 索引或来源声明无效")
    contents = None
    for name, info in files.items():
        check()
        if not isinstance(info, dict) or info.get("size") != archive.getinfo(name).file_size:
            raise ReaderError("TCDOC 长度索引无效")
        digest = hashlib.sha256()
        size = 0
        parts = [] if name == "content.json" else None
        with archive.open(name) as stream:
            while True:
                check()
                block = stream.read(1024 * 1024)
                if not block:
                    break
                size += len(block)
                if size > info["size"] or name == "content.json" and size > MAX_MEMBER_BYTES:
                    raise ReaderError("TCDOC 内容大小超过限制")
                digest.update(block)
                if parts is not None:
                    parts.append(block)
        if size != info["size"] or digest.hexdigest() != info.get("sha256"):
            raise ReaderError("TCDOC 内容完整性校验失败")
        if parts is not None:
            contents = _json(b"".join(parts), check)
    if not isinstance(contents, dict) or not isinstance(contents.get("sheets"), list) or not isinstance(contents.get("pages"), list):
        raise ReaderError("TCDOC 正文结构无效")
    if meta["source"] == "tables" and contents["pages"] or meta["source"] == "body" and contents["sheets"]:
        raise ReaderError("TCDOC 来源与内容不匹配")
    context = {"doc_key": str(manifest["doc_key"]), "source": meta["source"]}
    out = []
    for sheet in contents["sheets"]:
        if not isinstance(sheet, dict) or not isinstance(sheet.get("rows"), list) or not isinstance(sheet.get("columns"), list):
            raise ReaderError("TCDOC 表格结构无效")
        if any(not isinstance(row, dict) or not isinstance(row.get("values"), dict) for row in sheet["rows"]):
            raise ReaderError("TCDOC 记录结构无效")
        key = str(sheet.get("tab_id") or sheet.get("tab_name") or "")
        if not key:
            raise ReaderError("TCDOC 缺少表格标识")
        out.append(dataset("sheet:" + key, str(sheet.get("tab_name") or "表格"), "TCDOC", sheet["rows"],
                           evidence=[{**context, "tab_id": sheet.get("tab_id"),
                                      "tab_name": str(sheet.get("tab_name") or "表格"),
                                      "columns": sheet["columns"]}]))
    if contents["pages"]:
        if any(not isinstance(page, dict) or not isinstance(page.get("text"), str) for page in contents["pages"]):
            raise ReaderError("TCDOC 正文页结构无效")
        out.append(dataset("pages", "正文", "TCDOC", contents["pages"], evidence=[dict(context)]))
    attachments = []
    for key, item in assets.items():
        if not isinstance(item, dict) or item.get("entry") != "assets/" + key or files[item["entry"]].get("sha256") != key:
            raise ReaderError("TCDOC 附件索引无效")
        attachments.append({"asset_id": key, "entry": item["entry"], "mime": item.get("mime"),
                            "size_bytes": files[item["entry"]]["size"]})
    if attachments:
        out.append(dataset("attachments", "附件", "TCDOC", attachments, status="metadata",
                           message="附件通过摘要校验，仅登记元数据，不解压或执行", evidence=[dict(context)]))
    return out or [dataset("document", "采集版本", "TCDOC", [], evidence=[dict(context)])]


def _archive(path, check):
    with zipfile.ZipFile(path) as archive:
        infos = _zip_info(archive, check)
        if path.suffix.lower() == ".tcdoc":
            return _tcdoc(archive, infos, check)
        if path.suffix.lower() == ".livp":
            rows = [{"entry": item.filename, "size_bytes": item.file_size} for item in infos if not item.is_dir()]
            out = [dataset("attachments", "实况照片附件", "LIVP", rows, status="metadata",
                           message="仅读取包内目录和封面元数据；不解出视频或抽帧")]
            cover = next((item for item in infos if Path(item.filename).suffix.lower() in IMAGE_SUFFIXES), None)
            if cover:
                image = image_metadata(_member(archive, cover.filename, check, MAX_FILE_BYTES),
                                       Path(cover.filename).suffix.lower(), check=check)
                image["key"], image["name"] = "cover", "实况照片封面属性"
                image["evidence"] = [{"entry": cover.filename}]
                out.append(image)
            return out
        names = {item.filename for item in infos}
        out = []
        for name in ("data.json", "全量弹幕.json", "recording_meta.json"):
            if name in names:
                value = _json(_member(archive, name, check), check)
                semantic = {"data.json": "回放记录", "全量弹幕.json": "全量弹幕", "recording_meta.json": "录制信息"}[name]
                for item in _json_datasets(value, "REPLAY-ZIP", "entry:" + name + ":"):
                    if item["name"] == "记录":
                        item["name"] = semantic
                    item["evidence"].append({"entry": name})
                    out.append(item)
        entries = [{"entry": item.filename, "size_bytes": item.file_size,
                    "compressed_bytes": item.compress_size} for item in infos if not item.is_dir()]
        out.append(dataset("attachments", "包内文件", "ZIP", entries, status="metadata",
                           message="仅读取已知回放 JSON 结构与文件目录；不任意解压或执行附件"))
        return out


def _other_archive(path, check):
    try:
        from toolbox.sevenzip import SevenZipError, available, list_archive_limited
    except ImportError:
        return [dataset("attachments", "包内文件", path.suffix[1:].upper(), [], status="missing_dependency",
                        message="缺少归档目录读取组件，请在全局设置中检查依赖")]

    if not available():
        return [dataset("attachments", "包内文件", path.suffix[1:].upper(), [], status="missing_dependency",
                        message="未找到 7-Zip 目录读取组件，请在全局设置中检查依赖")]

    class Stop:
        def is_set(self):
            check()
            return False

    try:
        entries = list_archive_limited(path, max_entries=MAX_ARCHIVE_ENTRIES,
                                       max_total_size=MAX_ARCHIVE_BYTES, timeout=20, stop_event=Stop())
    except SevenZipError as exc:
        check()
        raise ReaderError("归档目录无法读取、超过限制或 7-Zip 不可用；未执行解压") from exc
    return [dataset("attachments", "包内文件", path.suffix[1:].upper(),
                    [{"entry": item.path, "size_bytes": item.size, "compressed_bytes": item.packed,
                      "encrypted": item.encrypted} for item in entries if not item.is_dir], status="metadata",
                    message="仅限有界目录读取；不自动解密、解压或执行包内文件")]


def _finish(result, check, sample_rows=None):
    if len(result) > MAX_DATASETS:
        raise ReaderError("数据集数量超过安全上限")
    total, keys = 0, set()
    for item in result:
        check()
        if item["key"] in keys:
            raise ReaderError("存在重复数据集标识，未合并可能冲突的数据")
        keys.add(item["key"])
        rows = item["rows"]
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ReaderError("读取器返回了无效记录结构")
        if sample_rows is not None:
            if "_sample_window" not in item:
                window = sample_rows.window(item["key"], item["name"], item.get("format", ""), item.get("evidence"))
                rows = item["rows"] = window.take(rows, check)
                window.attach(item)
            item["message"] = (f"仅参考取样，最多 {sample_rows.limit} 条；" + str(item.get("message") or ""))
        total += len(rows)
        if len(rows) > MAX_ROWS or total > MAX_TOTAL_ROWS:
            raise ReaderError("记录数量超过安全上限，未返回部分数据")
        _tree(rows, check)
        _tree(item.get("evidence", []), check)
    return result


def read_file(path, *, root=None, cancel=None, progress=None, allowed_tables=None,
              allow_missing_tables=False, text_mode="auto", sample_rows=None, sample_offset=0, _sample_select=None):
    """Return complete datasets or an explicit failure; only cancellation raises.

    allowed_tables optionally narrows a SQLite read to registered business tables.
    allow_missing_tables=True requires that whitelist and reads only its existing
    intersection; an empty intersection returns explicit empty, never all tables.
    All other files ignore it. No selected field/value is stringified or flattened.
    """
    started = time.monotonic()

    def check():
        if cancel is not None and cancel():
            raise InterruptedError("已取消数据源读取")
        if time.monotonic() - started > MAX_READ_SECONDS:
            raise ReaderError("数据源读取超过安全时限，未返回部分数据")

    def notify(message):
        if progress is not None:
            progress(message)

    fmt = "UNKNOWN"
    try:
        check()
        path, root = _safe_path(path, root)
        if text_mode not in {"auto", "lines", "table"}:
            raise ReaderError("文本读取方式无效，请重新选择")
        if sample_rows is not None and (type(sample_rows) is not int or not 1 <= sample_rows <= 5):
            raise ReaderError("参考取样数量必须为 1 至 5 条")
        if (type(sample_offset) is not int or not 0 <= sample_offset <= 10000
                or _sample_select is not None and not callable(_sample_select)
                or sample_rows is None and (sample_offset or _sample_select is not None)):
            raise ReaderError("参考取样位置无效，请重新选择")
        sampler = Sampler(sample_rows, sample_offset, _sample_select) if sample_rows is not None else None
        suffix = path.suffix.lower()
        fmt = suffix.lstrip(".").upper() or "UNKNOWN"
        before = _stamp(path)
        notify("正在只读解析业务数据")
        if suffix in _DATABASE:
            # SQLite applies the row bound at SELECT; companion parameter rows
            # must reach the source adapter intact before parent records are built.
            return _finish(_sqlite(path, root, check, notify, allowed_tables, allow_missing_tables, sampler), check)
        if suffix in _EXCEL or suffix in (".zip", ".tcdoc", ".livp"):
            if before[2] > MAX_ARCHIVE_BYTES:
                raise ReaderError("压缩文件大小超过安全上限")
            result = _excel(path, check, sampler) if suffix in _EXCEL else _archive(path, check)
        elif suffix in IMAGE_SUFFIXES | AUDIO_SUFFIXES | VIDEO_SUFFIXES | {".svg", ".svga"}:
            result = read_media(path, check=check, read_bytes=lambda value: _read_bytes(value, check))
        elif suffix in _OTHER_ARCHIVES:
            if before[2] > MAX_ARCHIVE_BYTES:
                raise ReaderError("归档文件大小超过安全上限")
            result = _other_archive(path, check)
        elif suffix in (".xls", ".ods", ".doc"):
            result = [dataset("document", "数据源", fmt, [], status="unsupported",
                              message="当前未接入该旧版或独立格式的可靠只读解析组件；请另存为 XLSX、DOCX 或标准文本")]
        elif suffix == ".bin":
            result = [dataset("media", "附件属性", "BIN", [{"size_bytes": before[2]}], status="metadata",
                              message="未知二进制仅登记附件；实时弹幕帧解析不等于任意 BIN 文件可解析")]
        elif sample_rows is not None and suffix not in _DOCUMENTS | {".json", ".bcc", ".jsonl", ".ndjson", ".jsonlines", ".csv", ".tsv"}:
            result = [dataset("file", "文件属性", fmt,
                              [{"file_name": path.name, "extension": suffix, "size_bytes": before[2]}],
                              status="metadata", message="仅登记文件属性；此格式尚无内容解析器，未读取正文")]
        else:
            data = _read_bytes(path, check)
            if suffix in (".json", ".bcc"):
                if sampler is not None:
                    result = _reference_json(data, fmt, check, sampler)
                    if suffix == ".bcc" and not any(item["key"] == "json:/body" for item in result):
                        raise ReaderError("BCC 缺少 body 字幕数组")
                else:
                    value = _json(data, check)
                    if suffix == ".bcc" and (not isinstance(value, dict) or not isinstance(value.get("body"), list)):
                        raise ReaderError("BCC 缺少 body 字幕数组")
                    result = _json_datasets(value, fmt)
            elif suffix in (".jsonl", ".ndjson", ".jsonlines"):
                result = _json_lines(data, check, sampler)
            elif suffix in (".csv", ".tsv"):
                result = _csv(data, suffix, check, sampler)
            elif suffix in _DOCUMENTS:
                if suffix == ".txt" and text_mode == "auto":
                    lines = [line for line in decode_text(data).splitlines() if line.strip()]
                    is_jsonl = len(lines) > 1 and all(line.lstrip().startswith(("{", "[")) for line in lines)
                else:
                    is_jsonl = False
                if suffix == ".txt" and text_mode == "table":
                    result = _csv(data, suffix, check, sampler)
                elif suffix == ".txt" and text_mode == "lines":
                    rows = []
                    window = sampler.window("lines", "逐行文本", "TXT") if sampler is not None else None
                    for number, line in enumerate(io.StringIO(decode_text(data)), 1):
                        check()
                        line = line.rstrip("\r\n")
                        if line.strip():
                            if window is not None and window.skipped < window.offset:
                                window.skipped += 1
                                continue
                            if window is not None and len(rows) >= window.limit:
                                window.has_more = True
                                break
                            if len(rows) >= MAX_ROWS:
                                raise ReaderError("逐行文本记录超过安全上限，未返回部分数据")
                            rows.append({"line_no": number, "text": line})
                    result = [dataset("lines", "逐行文本", "TXT", rows)]
                    if window is not None:
                        window.attach(result[0])
                elif is_jsonl:
                    result = _json_lines(data, check, sampler)
                else:
                    if suffix == ".docx":
                        with zipfile.ZipFile(io.BytesIO(data)) as archive:
                            _zip_info(archive, check)
                    result = read_document(data, suffix, check=check, max_rows=MAX_ROWS, max_bytes=MAX_FILE_BYTES)
            else:
                result = [dataset("file", "数据源", fmt, [], status="unsupported",
                                  message="该格式尚无可靠只读解析器；未将附件下载能力当作结构读取能力")]
        check()
        if before != _stamp(path):
            raise ReaderError("数据文件正在更新，请采集完成后重试")
        return _finish(result, check, sampler)
    except InterruptedError:
        raise
    except (ReaderError, DocumentError, MediaError) as exc:
        return [dataset("file", "读取状态", fmt, [], status="error", message=str(exc))]
    except ImportError:
        return [dataset("file", "读取状态", fmt, [], status="missing_dependency",
                        message="缺少此格式的可选读取组件，请在全局设置中检查依赖")]
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, AttributeError,
            zipfile.BadZipFile, sqlite3.Error, RecursionError, OverflowError):
        if cancel is not None and cancel():
            raise InterruptedError("已取消数据源读取")
        return [dataset("file", "读取状态", fmt, [], status="error",
                        message="数据文件损坏、被占用、编码不支持或读取失败；未返回部分数据")]

"""Bounded read-only song-list format input (L4).

No account/configuration lookup, network request, extraction, or file write is
performed here. The sole input is an explicitly supplied local regular file;
matching, field aliases and deduplication remain with playlist_service.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_ROWS = 10000
MAX_COLUMNS = 32
MAX_FIELD_CHARS = 4096
MAX_JSON_DEPTH = 8
MAX_JSON_NODES = 100000
MAX_ZIP_ENTRIES = 256
MAX_ZIP_MEMBER_BYTES = 8 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ZIP_RATIO = 200
MAX_XML_NODES = 200000
MAX_XML_DEPTH = 64
_SUFFIXES = frozenset({'.txt', '.json', '.csv', '.xlsx', '.xlsm'})
_RESERVED = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.I)


@dataclass
class SourceInput:
    kind: str
    rows: list[list[str]] = field(default_factory=list)
    items: list = field(default_factory=list)


class SourceInputError(ValueError):
    """Fixed diagnostic for rejected or malformed source input."""


def _reject(message='歌曲清单格式无效或超出安全限制'):
    raise SourceInputError(message)


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 1024)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_mode


def _version(info):
    # Windows lstat/fstat expose different ctime semantics on some Python/NTFS
    # combinations. Compare ctime only between reads of the same open handle.
    return (*_identity(info), info.st_size, info.st_mtime_ns)


def _directory_chain(path):
    result = []
    for parent in reversed(path.parents):
        info = os.lstat(parent)
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            _reject('歌曲清单路径不能经过链接或特殊目录')
        result.append((parent, _identity(info)))
    return result


def _snapshot(path):
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or '\x00' in raw:
        _reject('歌曲清单路径无效')
    # Refuse device namespaces, UNC shares, ADS, traversal and reserved devices
    # before opening. This reader deliberately accepts local files only.
    if raw.startswith(('\\', '//')) or any(ord(char) < 32 for char in raw):
        _reject('歌曲清单必须是本地普通文件')
    path = Path(raw)
    if any(part in ('.', '..') or _RESERVED.match(part) or part.endswith((' ', '.'))
           or ':' in part for part in path.parts if part and part != path.anchor):
        _reject('歌曲清单路径无效')
    if path.suffix.lower() not in _SUFFIXES:
        _reject('歌曲清单仅支持 txt、json、csv、xlsx 或 xlsm')
    path = Path(os.path.abspath(path))
    parents = _directory_chain(path)
    before = os.lstat(path)
    if _linked(before) or not stat.S_ISREG(before.st_mode):
        _reject('歌曲清单必须是未链接的普通文件')
    if not 0 <= before.st_size <= MAX_FILE_BYTES:
        _reject('歌曲清单不能超过 4 MiB')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if (_linked(opened) or not stat.S_ISREG(opened.st_mode)
                or _version(opened) != _version(before)):
            _reject('歌曲清单在读取前已变化')
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                _reject('歌曲清单不能超过 4 MiB')
            chunks.append(chunk)
        after = os.fstat(fd)
        named = os.lstat(path)
        if (_version(after) != _version(opened) or after.st_ctime_ns != opened.st_ctime_ns
                or _version(named) != _version(opened)
                or _linked(named) or total != opened.st_size):
            _reject('歌曲清单在读取期间已变化')
        for parent, identity in parents:
            current = os.lstat(parent)
            if _linked(current) or _identity(current) != identity:
                _reject('歌曲清单目录在读取期间已变化')
        return path.suffix.lower(), b''.join(chunks)
    finally:
        os.close(fd)


def _text(data):
    try:
        text = data.decode('utf-8-sig')
    except UnicodeError:
        _reject('歌曲清单必须使用有效的 UTF-8 编码')
    if '\x00' in text:
        _reject()
    return text


def _field(value):
    text = '' if value is None else str(value)
    if len(text) > MAX_FIELD_CHARS:
        _reject('歌曲清单单个字段不能超过 4096 个字符')
    return text.strip()


def _rows(values):
    rows = []
    for row in values:
        if len(rows) >= MAX_ROWS or len(row) > MAX_COLUMNS:
            _reject('歌曲清单最多 10000 行、32 列')
        rows.append([_field(value) for value in row])
    return rows


def _json_preflight(text):
    depth = count = 0
    quoted = escaped = token = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted, token = True, False
            count += 1
        elif char in '[{':
            depth += 1
            count += 1
            token = False
            if depth > MAX_JSON_DEPTH:
                _reject('JSON 歌曲清单嵌套过深')
        elif char in ']}':
            depth -= 1
            token = False
        elif char.isspace() or char in ',:':
            token = False
        elif not token:
            token = True
            count += 1
        if count > MAX_JSON_NODES:
            _reject('JSON 歌曲清单结构过大')


def _json_items(text):
    _json_preflight(text)
    def pairs(values):
        if len(values) > MAX_COLUMNS:
            _reject('JSON 歌曲条目字段过多')
        result = {}
        for key, value in values:
            if key in result:
                _reject('JSON 歌曲清单含重复字段')
            result[key] = value
        return result
    def number(value):
        if len(value) > 64:
            _reject('JSON 数值过长')
        result = float(value) if any(char in value for char in '.eE') else int(value)
        if isinstance(result, float) and not math.isfinite(result):
            _reject('JSON 数值必须有限')
        return result
    data = json.loads(text, object_pairs_hook=pairs, parse_int=number, parse_float=number,
                      parse_constant=lambda _value: _reject('JSON 数值必须有限'))
    nodes = 0
    stack = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            _reject('JSON 歌曲清单结构过大')
        if isinstance(value, str):
            _field(value)
        elif isinstance(value, dict):
            for key, child in value.items():
                _field(key)
                stack.append((child, depth + 1))
        elif isinstance(value, list):
            if len(value) > MAX_ROWS:
                _reject('歌曲清单最多 10000 行')
            stack.extend((child, depth + 1) for child in value)
    if isinstance(data, dict):
        data = data.get('songs') or data.get('items') or data.get('list') or []
    if not isinstance(data, list):
        _reject('JSON 歌曲清单应为数组，或包含 songs/items/list 数组')
    for item in data:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            _reject('JSON 歌曲条目必须是文本或对象')
        for key, value in item.items():
            if key == 'links' and isinstance(value, dict):
                for link in value.values():
                    if isinstance(link, (dict, list)):
                        _reject('JSON 歌曲链接必须是单个字段')
                    _field(link)
            elif isinstance(value, (dict, list)):
                _reject('JSON 歌曲条目字段不能再嵌套数组或对象')
            else:
                _field(value)
    return data


def _sheet_coordinate(value):
    match = re.fullmatch(r'([A-Za-z]{1,3})([1-9][0-9]{0,6})', value)
    if not match:
        _reject('Excel 清单单元格坐标无效')
    column = 0
    for char in match[1].upper():
        column = column * 26 + ord(char) - 64
    if column > MAX_COLUMNS or int(match[2]) > MAX_ROWS:
        _reject('歌曲清单最多 10000 行、32 列')


def _xml(data, *, worksheet=False, relationships=False):
    text = _text(data)
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)', text, re.I):
        _reject('Excel 清单不能包含 DTD 或实体声明')
    parser = ElementTree.XMLPullParser(events=('start', 'end'))
    depth = nodes = 0
    for start in range(0, len(text), 32768):
        parser.feed(text[start:start + 32768])
        for event, node in parser.read_events():
            if event == 'start':
                depth += 1
                nodes += 1
                if depth > MAX_XML_DEPTH or nodes > MAX_XML_NODES or len(node.attrib) > 64:
                    _reject('Excel 清单 XML 结构过大')
                if any(len(key) > MAX_FIELD_CHARS or len(value) > MAX_FIELD_CHARS for key, value in node.attrib.items()):
                    _reject('Excel 清单 XML 属性过长')
                if relationships and node.attrib.get('TargetMode', '').casefold() == 'external':
                    _reject('Excel 清单不能包含外部引用')
                if worksheet:
                    tag = node.tag.rsplit('}', 1)[-1]
                    if tag == 'dimension':
                        for coordinate in node.attrib.get('ref', '').split(':'):
                            _sheet_coordinate(coordinate)
                    elif tag == 'row':
                        row = node.attrib.get('r', '')
                        if not re.fullmatch(r'[1-9][0-9]{0,6}', row) or int(row) > MAX_ROWS:
                            _reject('Excel 清单行号无效或超限')
                    elif tag == 'c':
                        _sheet_coordinate(node.attrib.get('r', ''))
            else:
                if len(node.text or '') > MAX_FIELD_CHARS or len(node.tail or '') > MAX_FIELD_CHARS:
                    _reject('Excel 清单字段过长')
                depth -= 1
                node.clear()
    parser.close()


def _check_workbook(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES:
            _reject('Excel 清单压缩条目过多')
        names = set()
        total = 0
        for info in entries:
            name = info.filename
            parts = name.rstrip('/').split('/')
            if (not name or name.startswith('/') or '\\' in name or ':' in name or '\x00' in name
                    or any(part in ('', '.', '..') for part in parts)
                    or name.casefold() in names or info.flag_bits & 1
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or stat.S_ISLNK(info.external_attr >> 16)):
                _reject('Excel 清单压缩结构不安全')
            names.add(name.casefold())
            if (info.file_size < 0 or info.file_size > MAX_ZIP_MEMBER_BYTES
                    or info.file_size > max(1, info.compress_size) * MAX_ZIP_RATIO):
                _reject('Excel 清单解压大小或压缩比超限')
            total += info.file_size
            if total > MAX_ZIP_TOTAL_BYTES:
                _reject('Excel 清单总解压大小超限')
            if info.is_dir():
                continue
            with archive.open(info) as stream:
                content = stream.read(MAX_ZIP_MEMBER_BYTES + 1)
            if len(content) != info.file_size or len(content) > MAX_ZIP_MEMBER_BYTES:
                _reject('Excel 清单实际解压大小无效')
            if name.lower().endswith(('.xml', '.rels')):
                _xml(content, worksheet=name.lower().startswith('xl/worksheets/'),
                     relationships=name.lower().endswith('.rels'))


def _excel_rows(data):
    _check_workbook(data)
    try:
        from openpyxl import load_workbook
    except ImportError:
        _reject('读取 Excel 需要 openpyxl')
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        if len(workbook.sheetnames) > 32 or workbook.active is None:
            _reject('Excel 清单工作表无效或过多')
        sheet = workbook.active
        if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLUMNS:
            _reject('歌曲清单最多 10000 行、32 列')
        # All actual worksheet coordinates were bounded before openpyxl; ignore
        # producer dimensions so understated dimensions cannot truncate songs.
        sheet.reset_dimensions()
        return _rows(sheet.iter_rows(values_only=True))
    finally:
        workbook.close()


def read_source_input(path: str | Path) -> SourceInput:
    """Read one immutable bounded snapshot; failures reveal no input content."""
    try:
        suffix, data = _snapshot(path)
        if suffix in ('.xlsx', '.xlsm'):
            return SourceInput('rows', rows=_excel_rows(data))
        text = _text(data)
        if suffix == '.json':
            return SourceInput('json', items=_json_items(text))
        if suffix == '.csv':
            return SourceInput('rows', rows=_rows(csv.reader(io.StringIO(text, newline=''), strict=True)))
        rows = []
        for index, line in enumerate(io.StringIO(text, newline=None), 1):
            if index > MAX_ROWS:
                _reject('歌曲清单最多 10000 行')
            if len(line) > MAX_FIELD_CHARS * 3 + 16:
                _reject('歌曲清单单行过长')
            value = line.strip()
            if value and not value.startswith('#'):
                rows.append(re.split(r'\t|\s+\|\s+|\s+-\s+|\s+—\s+', value, maxsplit=2))
        return SourceInput('rows', rows=_rows(rows))
    except SourceInputError:
        raise
    except Exception:
        # Third-party spreadsheet parser failures can carry XML/input values.
        # The public input boundary always returns a fixed diagnostic.
        raise ValueError('歌曲清单无法读取，或格式不受支持') from None

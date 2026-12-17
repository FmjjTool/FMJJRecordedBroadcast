"""L5 delegated account document sessions; no discovery or application imports.

Canonical owners choose a fixed file and codec.  Sessions pin native NTFS
objects, compare snapshots, retain recovery files and verify published bytes.
This is recoverable publication, not a transaction across account stores.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from toolbox.recording_file_store import (RecordingPartialError, RecordingStoreError,
                                         recording_directory)

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000
MAX_RECOVERIES = 16


def text(value, maximum=2048, *, empty=True):
    if (type(value) is not str or len(value) > maximum or (not empty and not value)
            or any(ord(c) < 32 or ord(c) == 127 or c in '|\u0085\u2028\u2029'
                   for c in value)):
        raise ValueError('账号字段格式无效，原数据已保留')
    return value


def _tree(value, depth=0, budget=None):
    budget = [0] if budget is None else budget
    budget[0] += 1
    if depth > 12 or budget[0] > 40000:
        raise ValueError('账号文档超过结构预算')
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str or len(key) > 256:
                raise ValueError('账号文档键无效')
            _tree(item, depth + 1, budget)
    elif type(value) is list:
        if len(value) > MAX_ROWS:
            raise ValueError('账号文档超过行数预算')
        for item in value:
            _tree(item, depth + 1, budget)
    elif type(value) is str:
        if len(value) > 16384:
            raise ValueError('账号文档字段超过预算')
    elif value is not None and type(value) not in (bool, int, float):
        raise ValueError('账号文档类型无效')
    elif type(value) in (int, float):
        if len(str(value)) > 64 or str(value) in ('nan', 'inf', '-inf'):
            raise ValueError('账号文档数值无效')


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('账号文档包含重复键')
        result[key] = value
    return result


def json_decode(data):
    if type(data) is not bytes or len(data) > MAX_BYTES:
        raise ValueError('账号文档超过大小预算')
    try:
        value = json.loads(data.decode('utf-8-sig'), object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        _tree(value)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('账号文档损坏或结构超限，已保留原文件') from None


def json_encode(value):
    _tree(value)
    data = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    if len(data) > MAX_BYTES:
        raise ValueError('账号文档超过大小预算')
    return data


class JsonCodec:
    def __init__(self, kind='accounts'):
        self.kind = kind

    def validate(self, value):
        _tree(value)
        if self.kind == 'groups':
            if type(value) is not dict or len(value) > 10:
                raise ValueError('账号分组结构无效')
            for key, name in value.items():
                if re.fullmatch(r'([0-9])\1', key) is None:
                    raise ValueError('账号分组编号无效')
                text(name, 120, empty=False)
        elif self.kind == 'accounts':
            if type(value) is not list or len(value) > MAX_ROWS:
                raise ValueError('账号名单结构无效')
            for row in value:
                if type(row) is not dict or not row.get('url'):
                    # Legacy merged records need an explicit migration; never
                    # reinterpret a fallback/default list as persisted truth.
                    raise ValueError('账号名单存在旧格式或无效条目，请先在桌面核对')
                text(row['url'], 2048, empty=False)
                text(row.get('name', ''), 300)
                text(row.get('platform', ''), 40)
                if 'group_ids' in row:
                    if type(row['group_ids']) is not list or len(row['group_ids']) > 10:
                        raise ValueError('账号分组结构无效')
                    for gid in row['group_ids']:
                        if type(gid) is not str or re.fullmatch(r'([0-9])\1', gid) is None:
                            raise ValueError('账号分组编号无效')
                if 'group_id' in row:
                    text(row['group_id'], 32)
        elif self.kind != 'document' or type(value) is not dict:
            raise ValueError('账号文档类型无效')
        return value

    def decode(self, data):
        return self.validate(json_decode(data))

    def encode(self, value):
        return json_encode(self.validate(value))

    def empty(self):
        return [] if self.kind == 'accounts' else {}


class InfoCodec:
    """Preserve comments, blank lines and byte-identical unmodified records."""
    def __init__(self, account_type):
        self.account_type = account_type
        self.lines, self.original = [], {}
        self.newline, self.bom = '\n', False

    def empty(self):
        return []

    def validate(self, rows):
        if type(rows) is not list or len(rows) > MAX_ROWS:
            raise ValueError('信息账号名单结构无效')
        tokens = set()
        for row in rows:
            if type(row) is not dict or set(row) - {'url', 'name', 'group_ids', 'group_name', 'note', 'kind', 'info_enabled', '_line'}:
                raise ValueError('信息账号条目无效')
            if type(row.get('info_enabled', True)) is not bool:
                raise ValueError('信息获取启用状态无效')
            for key in ('url', 'name', 'group_name', 'note', 'kind'):
                text(row.get(key, ''), 2048 if key in ('url', 'note') else 300, empty=key != 'url')
            gids = row.get('group_ids', [])
            if (type(gids) is not list or len(gids) > 10
                    or any(type(gid) is not str or re.fullmatch(r'([0-9])\1', gid) is None for gid in gids)):
                raise ValueError('信息账号分组无效')
            if row.get('kind', '') not in ('', 'video', 'dynamic', 'all'):
                raise ValueError('采集类型无效')
            token = row.get('_line')
            if token is not None:
                if type(token) is not int or token not in self.original or token in tokens:
                    raise ValueError('信息账号原始行绑定无效')
                tokens.add(token)
        return rows

    def decode(self, data):
        if len(data) > MAX_BYTES:
            raise ValueError('信息账号文件超过大小预算')
        try:
            self.bom = data.startswith(b'\xef\xbb\xbf')
            source = data.decode('utf-8-sig')
        except UnicodeError:
            raise ValueError('信息账号文件编码无效') from None
        self.newline = '\r\n' if '\r\n' in source else '\n'
        self.lines, self.original = source.splitlines(keepends=True), {}
        rows = []
        for index, line in enumerate(self.lines):
            stripped = line.strip()
            if not stripped or stripped.startswith('#'):
                continue
            account = self.account_type.from_line(stripped)
            row = {key: deepcopy(getattr(account, key)) for key in
                   ('url', 'name', 'group_ids', 'group_name', 'note', 'kind', 'info_enabled')}
            row['_line'] = index
            self.original[index] = deepcopy(row)
            rows.append(row)
        return self.validate(rows)

    def encode(self, rows):
        self.validate(rows)
        output, position = [], 0
        def append(line):
            if output and not output[-1].endswith(('\n', '\r')):
                output[-1] += self.newline
            output.append(line)
        for index, line in enumerate(self.lines):
            if index not in self.original:
                append(line)
            elif position < len(rows):
                row = rows[position]
                if row == self.original.get(row.get('_line')):
                    raw = self.lines[row['_line']]
                    append(raw)
                else:
                    clean = {key: value for key, value in row.items() if key != '_line'}
                    append(self.account_type(**clean).to_line() + self.newline)
                position += 1
        while position < len(rows):
            clean = {key: value for key, value in rows[position].items() if key != '_line'}
            append(self.account_type(**clean).to_line() + self.newline)
            position += 1
        data = (('\ufeff' if self.bom else '') + ''.join(output)).encode('utf-8')
        if len(data) > MAX_BYTES:
            raise ValueError('信息账号文件超过大小预算')
        return data


class DocumentSession:
    def __init__(self, owner, name, codec, *, write=False, context=''):
        self.owner, self.name, self.codec, self.write = owner, name, codec, write
        self.snapshot = owner.snapshot(name, missing_ok=True)
        self.raw = owner.read(name, MAX_BYTES) if self.snapshot is not None else b''
        self.items = codec.decode(self.raw) if self.snapshot is not None else codec.empty()
        self.binding = {'directory': list(owner.identity), 'name': name,
                        'exists': self.snapshot is not None,
                        'snapshot': deepcopy(self.snapshot),
                        'sha256': hashlib.sha256(self.raw).hexdigest(), 'context': context}

    def commit(self, items):
        if not self.write:
            raise RecordingStoreError('此账号会话只读')
        data = self.codec.encode(deepcopy(items))
        if data == self.raw:
            return {'status': 'noop', 'verified': True}
        recoveries = [name for name in self.owner.names(4096)
                      if name.startswith(self.name + '.fmjj-recovery-') and name.endswith('.bak')]
        if len(recoveries) >= MAX_RECOVERIES:
            raise RecordingStoreError('账号恢复副本达到保留上限，请先人工核对')
        receipt = self.owner.backup_replace(self.name, data, self.snapshot)
        try:
            self.snapshot = self.owner.snapshot(self.name)
            actual = self.owner.read(self.name, MAX_BYTES)
            if actual != data:
                raise ValueError
        except Exception:
            raise RecordingPartialError(dict(receipt, verified=False)) from None
        self.raw = actual
        self.items = deepcopy(items)
        return dict(receipt, status='done', verified=True)


@contextmanager
def owner_session(path, codec, *, write=False, context=''):
    path = Path(path)
    with recording_directory(path.parent, write=write) as owner:
        yield DocumentSession(owner, path.name, codec, write=write, context=context)

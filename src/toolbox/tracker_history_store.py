"""L5 account-history sessions delegated by the canonical tracker owners.

The primary backend is a per-category SQLite database; the legacy XLSX workbook
remains available as the explicit migration source and rollback backend.
Readers never create directories; writers use native NTFS directory locks,
pinned sources and recoverable CAS publication. Unknown publication is explicit
and must never be retried automatically. XLSX ZIP expansion/cell counts and the
5-second scan check remain bounded; openpyxl's package parsing itself is not a
preemptible hard timeout.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from datetime import datetime
import ctypes
import hashlib
import io
import json
import math
from pathlib import Path
import re
import threading
import time
import zipfile

from toolbox import config_manager
from toolbox.convert_cache_store import config_readonly_session_probe
from toolbox.media_file_guard import locked_directory, valid_name
from toolbox.recording_file_store import (recording_directory, RecordingBusyError,
                                         RecordingPartialError, RecordingStoreError)
from toolbox.tracker_history_db import DB_NAME, DatabaseSession, MAX_DB as DB_MAX_BYTES

MAX_BYTES = 8 * 1024**2
MAX_ROWS = 20000
MAX_CELLS = 250000
MAX_RECOVERIES = 16
BACKEND_FILE = '账号历史设置.json'
BACKEND_VALUES = ('auto', 'db', 'xlsx')


class HistoryError(ValueError):
    def __init__(self, message='账号历史暂时无法安全完整读取'):
        super().__init__(message)


def cell(value):
    if value is None or type(value) is bool:
        return value
    if type(value) is int and value.bit_length() < 128:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, datetime):
        return value.isoformat(sep=' ')
    if (type(value) is str and len(value) <= 8192
            and not any(ord(c) < 32 and c not in '\t\r\n' or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        return value
    raise HistoryError('账号历史字段无效或超过预算')


def leaf(name):
    if type(name) is not str or not name.strip() or len(name) > 300:
        raise HistoryError('账号名称无效')
    from toolbox.utils import sanitize_filename
    value = sanitize_filename(name, 120, '账号', collapse_ws=False) + '.xlsx'
    if not valid_name(value):
        raise HistoryError('账号历史文件名无效')
    return value


@contextmanager
def location(category):
    if category not in ('tracker', 'music_tracker'):
        raise HistoryError()
    # Config owner owns location precedence. Probe pins config.json and does
    # not perform a write test, migration or credential initialization.
    with config_manager.open_config_readonly_snapshot(config_readonly_session_probe) as document:
        raw = document.get('export_dir', '')
        if type(raw) is not str:
            raise HistoryError('历史导出位置配置无效')
        root = Path(raw) if raw else config_manager.get_app_root() / 'download'
        yield config_manager.export_category_path(category, root)


def workbook(data, *, editable=False):
    if type(data) is not bytes or len(data) > MAX_BYTES:
        raise HistoryError('历史工作簿超过大小预算')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            items = archive.infolist()
            if len(items) > 128:
                raise HistoryError()
            names, expanded = set(), 0
            for item in items:
                name = item.filename
                if (name in names or name.startswith(('/', chr(92)))
                        or '..' in name.split('/') or chr(92) in name or ':' in name
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or item.flag_bits & 1 or (item.external_attr >> 16) & 0o170000 == 0o120000
                        or item.file_size > 16 * 1024**2
                        or item.file_size > max(4096, item.compress_size * 200)):
                    raise HistoryError()
                names.add(name)
                # Existing metrics/live caches use this ordinary XLSX subset.
                # Do not silently round-trip an extension that openpyxl could
                # discard (macros, embedded objects, drawings, custom parts).
                if editable and not (name in {'[Content_Types].xml', '_rels/.rels',
                        'docProps/app.xml', 'docProps/core.xml', 'xl/workbook.xml',
                        'xl/styles.xml', 'xl/sharedStrings.xml', 'xl/_rels/workbook.xml.rels'}
                        or re.fullmatch(r'xl/(?:worksheets/sheet[0-9]+|theme/theme[0-9]+)\.xml', name)):
                    raise HistoryError('历史工作簿含无法保证保留的扩展，已拒绝改写')
                expanded += item.file_size
                if expanded > 32 * 1024**2:
                    raise HistoryError('历史工作簿超过展开预算')
                raw = archive.read(item)
                if len(raw) != item.file_size:
                    raise HistoryError()
                if name.lower().endswith(('.xml', '.rels')):
                    upper = raw.replace(bytes([0]), b'').upper()
                    if b'<!DOCTYPE' in upper or b'<!ENTITY' in upper or re.search(rb"TARGETMODE\s*=\s*['\"]EXTERNAL['\"]", upper):
                        raise HistoryError('历史工作簿包含外部引用或实体')
        import openpyxl
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            if len(book.sheetnames) > 8:
                raise HistoryError()
            count, deadline = 0, time.monotonic() + 5
            for sheet in book:
                if sheet.max_row > MAX_ROWS + 1 or sheet.max_column > 64:
                    raise HistoryError('历史行列超过读取预算')
                for row in sheet.iter_rows():
                    count += len(row)
                    if count > MAX_CELLS or time.monotonic() > deadline:
                        raise HistoryError('历史工作簿超过读取预算')
                    for item in row:
                        if item.data_type == 'f':
                            raise HistoryError('历史工作簿包含公式，已拒绝改写')
                        cell(item.value)
        finally:
            book.close()
        return openpyxl.load_workbook(io.BytesIO(data), read_only=not editable, data_only=False, keep_links=False)
    except HistoryError:
        raise
    except Exception:
        raise HistoryError('历史工作簿损坏或不可安全读取') from None


def _records_from_book(book):
    if book is None:
        return []
    sheet = book.active
    if sheet.title == '直播历史':
        sheet = next((item for item in book if item.title != '直播历史'), None)
    if sheet is None:
        raise HistoryError('指标历史页不存在')
    rows = iter(sheet.iter_rows(values_only=True))
    headers = list(next(rows, ()))
    if (not headers or headers[0] != 'time' or len(set(headers)) != len(headers)
            or any(type(key) is not str or not key or len(key) > 80 for key in headers)):
        raise HistoryError('指标历史表头无效')
    result = []
    for values in rows:
        if not any(value not in (None, '') for value in values):
            continue
        item = dict(zip(headers, (cell(value) for value in values)))
        item['_time'] = item.pop('time', '') or ''
        result.append(item)
    result.reverse()
    return result


def _live_rows_from_book(book):
    if book is None or '直播历史' not in book.sheetnames:
        return []
    expected = ['开播时间', '结束时间', '时长(分钟)', '标题', '房间号', '隐藏']
    header = next(book['直播历史'].iter_rows(max_row=1, values_only=True), ())
    if list(header) != expected:
        raise HistoryError('直播历史表头无效，原文件已保留')
    result = []
    for values in book['直播历史'].iter_rows(min_row=2, values_only=True):
        values = list(values) + [None] * 6
        if not values[4] and not values[0]:
            continue
        result.append({'start': cell(values[0]) or '', 'end': cell(values[1]) or '',
                       'dur': cell(values[2]) if values[2] is not None else '',
                       'title': cell(values[3]) or '', 'room_id': str(cell(values[4]) or ''),
                       'hide': cell(values[5]) or '否'})
    def key(row):
        try:
            value = datetime.fromisoformat(str(row['start']).strip())
            return (value.year, value.month, value.day, value.hour,
                    value.minute, value.second, value.microsecond)
        except (TypeError, ValueError):
            return (0,) * 7
    return sorted(result, key=key, reverse=True)


def _recovery_mtime(owner, name):
    with owner.native.opened(name, owner.handle, directory=False) as (_, info, _path):
        return (int(info.modified.dwHighDateTime) << 32) | int(info.modified.dwLowDateTime)


def _delete_recovery(owner, name):
    native = owner.native
    value = ctypes.c_ubyte(1)
    with native.opened(name, owner.handle, directory=False, delete=True, links=1) as (handle, _, _path):
        if not native.k.SetFileInformationByHandle(
                handle, 4, ctypes.byref(value), ctypes.sizeof(value)):
            raise OSError('账号历史恢复副本无法清理')


def _prune_xlsx_recoveries(owner, name):
    pattern = re.compile(re.escape(name) + r'\.fmjj-recovery-[0-9a-f]{32}\.bak\Z')
    recoveries = [item for item in owner.names(10000) if pattern.fullmatch(item)]
    excess = len(recoveries) - (MAX_RECOVERIES - 1)
    if excess <= 0:
        return
    ordered = sorted(recoveries, key=lambda item: (_recovery_mtime(owner, item), item))
    for item in ordered[:excess]:
        _delete_recovery(owner, item)


class Session:
    def __init__(self, owner, name, fields, *, write=False, context=''):
        self.owner, self.name, self.fields, self.write = owner, name, list(fields), write
        self.snapshot = owner.snapshot(name, missing_ok=True) if owner else None
        self.raw = owner.read(name, MAX_BYTES) if self.snapshot else b''
        self.binding = {'directory': list(owner.identity) if owner else None,
                        'snapshot': self.snapshot, 'sha256': hashlib.sha256(self.raw).hexdigest(), 'context': context}
        # An existing zero-byte file is corruption, never an empty history
        # that a later append may silently replace.
        self.book = workbook(self.raw, editable=write) if self.snapshot is not None else None
        self.records = self._records()
        self.last_receipt = None

    def close(self):
        if self.book:
            self.book.close()

    def _records(self):
        return _records_from_book(self.book)

    def _ensure_book(self):
        if not self.write or self.owner is None:
            raise HistoryError('历史会话只读')
        if self.book is None:
            import openpyxl
            self.book = openpyxl.Workbook()
            self.book.active.title = '指标数据'
            self.book.active.append(['time'] + self.fields)
        return self.book

    @staticmethod
    def _append(sheet, values):
        sheet.append(values)
        for item in sheet[sheet.max_row]:
            if type(item.value) is str:
                item.data_type = 's'  # provider text never becomes an Excel formula

    def append(self, record):
        if type(record) is not dict:
            raise HistoryError('采集失败，未写入指标历史')
        if record.get('error'):
            # 把采集器给出的固定失败文案带出来（不含凭据或响应原文），
            # 否则界面只剩一句通用提示，无法判断是登录态还是接口变化。
            detail = str(record.get('error') or '')[:80]
            raise HistoryError('采集失败，未写入指标历史' + (f'：{detail}' if detail else ''))
        book = self._ensure_book()
        sheet = book.active
        if sheet.title == '直播历史':
            sheet = next(item for item in book if item.title != '直播历史')
        headers = [item.value for item in sheet[1]]
        for key in ['time'] + self.fields:
            if key not in headers:
                headers.append(key)
                sheet.cell(1, len(headers), key)
        if sheet.max_row >= MAX_ROWS + 1:
            raise HistoryError('历史已达保留预算，原记录全部保留')
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self._append(sheet, [now if key == 'time' else cell(record.get(key, '')) for key in headers])
        return self.commit()

    def live_rows(self):
        return _live_rows_from_book(self.book)

    def merge_live(self, rows, headers):
        if type(rows) is not list or len(rows) > MAX_ROWS:
            raise HistoryError('直播历史超过预算')
        book = self._ensure_book()
        existing = set()
        for row in self.live_rows():
            existing.add(row['room_id'] or str(row['start']) + '|' + str(row['title']))
            if row['room_id']:
                existing.add(str(row['start']) + '|' + str(row['title']))
        if '直播历史' not in book.sheetnames:
            sheet = book.create_sheet('直播历史')
            sheet.append(list(headers))
        else:
            sheet = book['直播历史']
        added = 0
        for row in rows:
            if type(row) is not dict:
                raise HistoryError('直播历史条目无效')
            room = str(cell(row.get('room_id')) or '')
            key = room or str(cell(row.get('start')) or '') + '|' + str(cell(row.get('title')) or '')
            if key in existing:
                continue
            if sheet.max_row >= MAX_ROWS + 1:
                raise HistoryError('直播历史超过保留预算')
            existing.add(key)
            existing.add(str(cell(row.get('start')) or '') + '|' + str(cell(row.get('title')) or ''))
            self._append(sheet, [cell(row.get('start', '')), cell(row.get('end', '')),
                                 cell(row.get('dur', '')), cell(row.get('title', '')), room, cell(row.get('hide', '否'))])
            added += 1
        if added:
            self.commit()
        return added

    def commit(self):
        if not self.write or self.owner is None or self.book is None:
            raise HistoryError('历史会话只读')
        output = io.BytesIO()
        self.book.save(output)
        data = output.getvalue()
        checked = workbook(data)
        checked.close()
        try:
            _prune_xlsx_recoveries(self.owner, self.name)
        except Exception:
            raise HistoryError('历史恢复副本已达上限，原文件保留') from None
        receipt = self.owner.backup_replace(self.name, data, self.snapshot)
        try:
            self.snapshot = self.owner.snapshot(self.name)
            if self.owner.read(self.name, MAX_BYTES) != data:
                raise HistoryError()
        except Exception:
            raise RecordingPartialError(dict(receipt, verified=False)) from None
        self.raw = data
        self.last_receipt = dict(receipt, verified=True, status='saved')
        return dict(self.last_receipt)


def _read_backend(path):
    try:
        with locked_directory(path) as directory:
            try:
                with directory.file(BACKEND_FILE) as stream:
                    raw = stream.read(4097)
            except FileNotFoundError:
                return 'auto'
    except FileNotFoundError:
        return 'auto'
    if len(raw) > 4096:
        raise HistoryError('账号历史存储设置无效')
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError):
        raise HistoryError('账号历史存储设置无效') from None
    if (type(payload) is not dict or set(payload) != {'version', 'backend'}
            or payload.get('version') != 1 or payload.get('backend') not in BACKEND_VALUES):
        raise HistoryError('账号历史存储设置无效')
    return payload['backend']


def _write_backend_owner(owner, backend):
    if backend not in BACKEND_VALUES:
        raise HistoryError('账号历史存储设置无效')
    data = json.dumps({'version': 1, 'backend': backend},
                      ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')
    snapshot = owner.snapshot(BACKEND_FILE, missing_ok=True)
    owner.backup_replace(BACKEND_FILE, data, snapshot)


def _dolt_active(path):
    """Return True when this account-history directory is backed by Dolt."""
    from toolbox import dolt_runtime as _dolt_rt
    return bool(_dolt_rt.enabled() and _dolt_rt.get_entry_for_path(path / DB_NAME) is not None)


def _effective_backend(category, path):
    backend = _read_backend(path)
    if backend != 'auto':
        return backend
    if _dolt_active(path):
        return 'db'
    try:
        for attempt in range(40):
            try:
                with recording_directory(path, write=False) as owner:
                    if owner.snapshot(DB_NAME, missing_ok=True) is not None:
                        return 'db'
                    if any(_legacy_name(name) for name in owner.names(10000)):
                        return 'xlsx'
                    return 'db'
            except RecordingStoreError:
                if attempt == 39:
                    raise
                time.sleep(0.02)
    except (FileNotFoundError, RecordingStoreError):
        if path.exists():
            raise
        return 'db'


@contextmanager
def history_session(category, name, fields, *, write=False):
    filename = leaf(name)
    account = filename[:-5]
    if type(write) is not bool:
        raise HistoryError()
    with location(category) as path, ExitStack() as stack:
        try:
            stack.enter_context(locked_directory(path, create=write))
        except FileNotFoundError:
            if write:
                raise HistoryError() from None
            backend = _effective_backend(category, path)
            session = (DatabaseSession(None, account, fields, context=str(path))
                       if backend == 'db' else Session(None, filename, fields, context=str(path)))
        else:
            backend = _effective_backend(category, path)
            deadline = time.monotonic() + 5
            while True:
                try:
                    owner = stack.enter_context(recording_directory(path, write=write))
                    break
                except RecordingBusyError:
                    if not write or time.monotonic() >= deadline:
                        raise HistoryError('账号历史正在写入，请稍后重试') from None
                    threading.Event().wait(0.02)
            session = (DatabaseSession(owner, account, fields, write=write, context=str(path))
                       if backend == 'db' else Session(owner, filename, fields, write=write, context=str(path)))
        try:
            yield session
        finally:
            session.close()


def _legacy_name(name):
    return (type(name) is str and name.endswith('.xlsx')
            and '.fmjj-recovery-' not in name and not name.endswith('.migrated.bak'))


def _read_legacy(owner, name):
    data = owner.read(name, MAX_BYTES)
    book = workbook(data)
    try:
        return _records_from_book(book), _live_rows_from_book(book)
    finally:
        book.close()


def history_migration_status(category):
    """Read-only dry-run report for the legacy workbook history."""
    with location(category) as path:
        backend = _read_backend(path)
        dolt_active = _dolt_active(path)
        db_exists = dolt_active
        legacy, errors = [], []
        try:
            with recording_directory(path, write=False) as owner:
                if not dolt_active:
                    db_exists = owner.snapshot(DB_NAME, missing_ok=True) is not None
                for name in owner.names(10000):
                    if not _legacy_name(name):
                        continue
                    try:
                        records, live = _read_legacy(owner, name)
                        legacy.append({'file': name, 'records': len(records), 'live': len(live)})
                    except Exception as exc:  # noqa: BLE001 - report each bad file
                        errors.append({'file': name, 'error': str(exc)[:200]})
        except (FileNotFoundError, RecordingStoreError):
            if path.exists():
                raise
        effective = _effective_backend(category, path)
        return {'category': category, 'backend': backend, 'effective': effective,
                'db_exists': db_exists, 'db_path': str(path / DB_NAME),
                'legacy': legacy, 'errors': errors,
                'total_records': sum(item['records'] for item in legacy),
                'total_live': sum(item['live'] for item in legacy)}


def _snapshot_dir(path):
    root = path / '迁移快照'
    with locked_directory(root, create=True):
        pass
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    candidate = root / stamp
    suffix = 1
    while candidate.exists():
        suffix += 1
        candidate = root / f'{stamp}_{suffix}'
    with locked_directory(candidate, create=True):
        return candidate


def migrate_history(category, *, confirmed=False):
    """Copy legacy workbooks to a snapshot and import them into the database."""
    if confirmed is not True:
        raise HistoryError('迁移前需要确认历史存储报告')
    status = history_migration_status(category)
    if status['errors']:
        names = '、'.join(item['file'] for item in status['errors'][:3])
        raise HistoryError(f'存在无法读取的旧历史文件，已停止迁移：{names}')
    with location(category) as path:
        dolt_active = _dolt_active(path)
        with recording_directory(path, write=True) as owner:
            names = [name for name in owner.names(10000) if _legacy_name(name)]
            db_snapshot = None if dolt_active else owner.snapshot(DB_NAME, missing_ok=True)
            if not names and db_snapshot is None and not dolt_active:
                return {'status': 'empty', 'category': category,
                        'db_path': str(path / DB_NAME), 'legacy': []}
            snapshot_dir = _snapshot_dir(path)
            manifest = {'version': 1, 'category': category,
                        'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                        'source_dir': str(path), 'files': []}
            normalized = {'version': 1, 'category': category,
                          'created_at': manifest['created_at'], 'accounts': []}
            with locked_directory(snapshot_dir) as snapshot:
                if db_snapshot is not None:
                    db_data = owner.read(DB_NAME, DB_MAX_BYTES)
                    snapshot.publish_bytes(DB_NAME, db_data, DB_MAX_BYTES)
                    manifest['db_before'] = {
                        'file': DB_NAME, 'size': len(db_data),
                        'sha256': hashlib.sha256(db_data).hexdigest()}
                for name in names:
                    data = owner.read(name, MAX_BYTES)
                    records, live = _read_legacy(owner, name)
                    snapshot.publish_bytes(name, data, MAX_BYTES)
                    manifest['files'].append({
                        'file': name, 'size': len(data),
                        'sha256': hashlib.sha256(data).hexdigest(),
                        'records': len(records), 'live': len(live)})
                    normalized['accounts'].append({
                        'name': Path(name).stem, 'records': records, 'live': live})
                normalized_data = json.dumps(normalized, ensure_ascii=False).encode('utf-8')
                if len(normalized_data) > 64 * 1024**2:
                    raise HistoryError('历史迁移数据超过大小预算，已停止迁移')
                snapshot.publish_bytes('normalized.json', normalized_data, 64 * 1024**2)
                manifest_data = json.dumps(manifest, ensure_ascii=False).encode('utf-8')
                snapshot.publish_bytes('manifest.json', manifest_data, 1024**2)
            receipt = None
            if normalized['accounts']:
                session = DatabaseSession(owner, None, [], write=True, context=str(path))
                try:
                    for item in normalized['accounts']:
                        session.import_account(item['name'], item['records'], item['live'])
                    receipt = session.commit()
                finally:
                    session.close()
            _write_backend_owner(owner, 'db')
            return {'status': 'done', 'category': category,
                    'snapshot_dir': str(snapshot_dir),
                    'db_path': str(path / DB_NAME),
                    'accounts': len(normalized['accounts']),
                    'records': sum(len(item['records']) for item in normalized['accounts']),
                    'live': sum(len(item['live']) for item in normalized['accounts']),
                    'receipt': receipt}

"""One bounded worker-only projection of the fixed unbound event snapshot.

No initialization, account adoption, network search or writeback occurs.
Ordinary file observations are not HANDLE isolation against replacement.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time

DOC_KEY = 'DRnd3bkhkQUR1aEJr'
TAB_NAME = '线下活动'
TAB_FALLBACK = 'ss_e1kkm2'
MAX_YEARS = 64
MAX_SHEETS = 2000
MAX_ROWS = 100_000
MAX_EVENTS = 20_000
MAX_SONGS = 4096
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_RAW_BYTES = 48 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_NODES = 400_000
MAX_FIELD_BYTES = 256 * 1024
_FIELDS = ('date', 'name', 'province', 'city', 'venue', 'status', 'kind')
_INPUT_FIELDS = ('活动日期', '活动名称', '省份', '城市', '场馆名称', '活动状态',
                 '活动类型', '标准化曲目', '演唱曲目', '现场LIVE 1', '现场LIVE 2', '现场LIVE 3')
_HEX = re.compile(r'[0-9a-f]{64}\Z')


def _access():
    from . import local_access
    return local_access


def _reject(reason='protocol'):
    _access()._reject(reason)


def _string(value, maximum=MAX_FIELD_BYTES, *, empty=True):
    if type(value) is not str or not empty and not value or len(value) > maximum:
        return False
    try:
        return len(value.encode('utf-8')) <= maximum
    except UnicodeError:
        return False


def _year_string(value):
    # Legacy event.year is date[:4], including non-ASCII prefixes.
    return _string(value, 16) and len(value) <= 4


def freeze_years(years):
    """Freeze at most 64 builtin items without user iterators or str."""
    if years is None:
        return None
    if type(years) not in (list, tuple, set, frozenset):
        _reject('input')
    expected = len(years)
    if expected > MAX_YEARS:
        _reject('input')
    iterator, missing, values = iter(years), object(), []
    for index in range(expected + 1):
        try:
            value = next(iterator, missing)
        except RuntimeError:
            _reject('input')
        if index == expected:
            if value is not missing or len(years) != expected:
                _reject('input')
            break
        if value is missing or not _year_string(value):
            _reject('input')
        values.append(value)
    return sorted(set(values)) if values else None


def validate_options(options):
    if type(options) is not dict or set(options) != {'years'}:
        _reject('input')
    years = options['years']
    if years is not None and (type(years) is not list or not 1 <= len(years) <= MAX_YEARS
            or any(not _year_string(value) for value in years) or years != sorted(set(years))):
        _reject('input')
    return options


def validate_view(options, value):
    validate_options(options)
    if (type(value) is not dict or set(value) != {'cache_stamp', 'sheet_found', 'events'}
            or type(value['cache_stamp']) is not str or _HEX.fullmatch(value['cache_stamp']) is None
            or type(value['sheet_found']) is not bool or type(value['events']) is not list
            or len(value['events']) > MAX_EVENTS or not value['sheet_found'] and value['events']):
        _reject()
    previous = None
    for event in value['events']:
        if (type(event) is not dict or set(event) != {*_FIELDS, 'songs', 'existing_links'}
                or any(not _string(event[name], empty=name not in ('date', 'name')) for name in _FIELDS)
                or len(event['date']) > 10 or type(event['songs']) is not list
                or len(event['songs']) > MAX_SONGS
                or any(not _string(song, empty=False) for song in event['songs'])
                or len(set(event['songs'])) != len(event['songs'])
                or type(event['existing_links']) is not list or len(event['existing_links']) > 3):
            _reject()
        for link in event['existing_links']:
            if type(link) is not list or len(link) != 2 or any(not _string(part, empty=False) for part in link):
                _reject()
        key = event['date'], event['name']
        if previous is not None and key > previous:
            _reject()
        if options['years'] is not None and event['date'][:4] not in options['years']:
            _reject()
        previous = key
    _access().bounded_tree(value, max_nodes=MAX_NODES)
    _access()._encoded_limit(value, MAX_RESULT_BYTES)
    return value


def _feed(digest, value):
    for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(',', ':')).iterencode(value):
        _access().active_operation().check()
        digest.update(chunk.encode('ascii'))
    digest.update(b'\n')


def _sheets(conn, operation, digest):
    invalid = conn.execute(
        "SELECT COUNT(*) FROM sheets WHERE doc_key=? AND "
        "(typeof(tab_id) NOT IN ('text','null') OR typeof(tab_name) NOT IN ('text','null'))", (DOC_KEY,)).fetchone()
    sizes = conn.execute(
        'SELECT COUNT(*),COALESCE(MAX(length(CAST(tab_id AS BLOB))),0),'
        'COALESCE(MAX(length(CAST(tab_name AS BLOB))),0),'
        'COALESCE(SUM(COALESCE(length(CAST(tab_id AS BLOB)),0)+COALESCE(length(CAST(tab_name AS BLOB)),0)),0) '
        'FROM sheets WHERE doc_key=?', (DOC_KEY,)).fetchone()
    if not invalid or invalid[0]:
        _reject()
    if (not sizes or sizes[0] > MAX_SHEETS or sizes[1] > 256 or sizes[2] > 2048
            or sizes[3] > MAX_RAW_BYTES):
        _reject('resources')
    operation.charge(sizes[3])
    named = fallback = None
    observed = 0
    cursor = conn.execute('SELECT tab_id,tab_name FROM sheets WHERE doc_key=? ORDER BY rowid LIMIT ?', (DOC_KEY, MAX_SHEETS + 1))
    for tab, name in cursor:
        operation.step()
        observed += 1
        if observed > sizes[0]:
            _reject('changed')
        if tab is not None and not _string(tab, 256) or name is not None and (not _string(name, 2048) or len(name) > 512):
            _reject()
        _feed(digest, ['sheet', tab, name])
        if named is None and name == TAB_NAME:
            named = tab or TAB_FALLBACK
        if fallback is None and tab == TAB_FALLBACK:
            fallback = tab
    if observed != sizes[0]:
        _reject('changed')
    return named or fallback


def _events(conn, tab, operation, digest, years):
    from . import table_cache
    from toolbox.offline_events import _parse_event
    invalid = conn.execute(
        "SELECT COUNT(*) FROM rows WHERE doc_key=? AND tab_id=? AND "
        "(typeof(row_no)!='integer' OR row_no<0 OR typeof(data_json)!='text')", (DOC_KEY, tab)).fetchone()
    sizes = conn.execute('SELECT COUNT(*),COALESCE(MAX(length(CAST(data_json AS BLOB))),0),'
        'COALESCE(SUM(length(CAST(data_json AS BLOB))),0) FROM rows WHERE doc_key=? AND tab_id=?', (DOC_KEY, tab)).fetchone()
    if not invalid or invalid[0]:
        _reject()
    if not sizes or sizes[0] > MAX_ROWS or sizes[1] > MAX_JSON_BYTES or sizes[2] > MAX_RAW_BYTES:
        _reject('resources')
    operation.check()
    cursor = conn.execute('SELECT rowid,row_no,data_json FROM rows WHERE doc_key=? AND tab_id=? ORDER BY row_no,rowid LIMIT ?',
        (DOC_KEY, tab, MAX_ROWS + 1))
    nodes, observed, events = [0], 0, []
    while True:
        operation.check()
        batch = cursor.fetchmany(16)
        if not batch:
            break
        for identity, row_no, encoded in batch:
            operation.step()
            observed += 1
            if observed > sizes[0]:
                _reject('changed')
            _feed(digest, ['row', identity, row_no, encoded])
            values = table_cache._preflight(encoded, nodes)
            if type(values) is not dict or len(values) > 2048:
                _reject()
            projection = {name: values.get(name) for name in _INPUT_FIELDS}
            for part in projection.values():
                _access().validate_cell(part, operation=operation)
            # The original song parser uses ordered list membership. Bound its
            # number of input segments before entering that unchanged parser.
            song_text = str(projection['标准化曲目'] or projection['演唱曲目'] or '')
            if sum(song_text.count(char) for char in '、,，') >= MAX_SONGS:
                _reject('resources')
            operation.check()
            event = _parse_event(projection)
            operation.check()
            if event is not None and (years is None or event.year in years):
                if len(events) >= MAX_EVENTS:
                    _reject('resources')
                events.append(event)
    if observed != sizes[0]:
        _reject('changed')
    operation.check()
    events.sort(key=lambda event: (event.date, event.name), reverse=True)
    operation.check()
    return [{**{name: getattr(event, name) for name in _FIELDS},
             'songs': list(event.songs), 'existing_links': [list(link) for link in event.existing_links]} for event in events]


def local_view(options):
    access = _access()
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    from . import table_cache
    root = access.current_root()
    if root is None:
        _reject('input')
    path = root / 'tables.db'
    before = table_cache._files(path, allow_wal=True)
    digest = hashlib.sha256()
    _feed(digest, ['offline-events-v1', DOC_KEY, options['years']])
    found, events = False, []
    try:
        if before[0] is not None and before[0][2]:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.1)) as conn:
                conn.set_progress_handler(lambda: (operation.check(), 0)[1], 1000)
                if hasattr(conn, 'setlimit'):
                    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_JSON_BYTES + 65536)
                    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
                for pragma in ('query_only=ON', 'trusted_schema=OFF', 'temp_store=MEMORY', 'busy_timeout=100'):
                    conn.execute('PRAGMA ' + pragma)
                conn.execute('BEGIN')
                populated, _, _ = table_cache._schema(conn)
                if populated:
                    tab = _sheets(conn, operation, digest)
                    found = tab is not None
                    if found:
                        events = _events(conn, tab, operation, digest, options['years'])
                operation.check()
        if not table_cache._same_database(before, table_cache._files(path, allow_wal=True)):
            _reject('changed')
        value = dict(cache_stamp=digest.hexdigest(), sheet_found=found, events=events)
        validate_view(options, value)
        operation.check()
        return value
    except access.LocalAccessError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        operation.check()
        _reject('operation')


def _schedule_stamp(path):
    from . import storage_guard as guard
    guard.checked_sqlite_path(path)
    def stamp(part):
        info = part.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    main = stamp(path)
    if not main[2]:
        _reject()
    try:
        if path.with_name(path.name + '-journal').stat().st_size:
            _reject('busy')
    except FileNotFoundError:
        pass
    try:
        wal = stamp(path.with_name(path.name + '-wal'))
    except FileNotFoundError:
        wal = None
    return main, wal


def read_schedule_snapshot():
    """采集进程内只读固定表的日期和名称，沿用本轮身份与时限，不启动离线任务。"""
    from toolbox import config_manager
    from . import http_api, job_runtime, storage_guard as guard, table_cache
    scope = http_api._JOB_IDENTITY.get()
    if scope is None or not job_runtime.is_worker():
        _reject('input')
    deadline = time.monotonic() + min(10.0, scope.remaining())
    base = config_manager.get_export_dir_readonly()
    path = base / config_manager.EXPORT_CATEGORIES['tcdoc'] / 'tables.db'
    before = _schedule_stamp(path)
    nodes = [0]
    total = 0

    def check():
        scope.check()
        if time.monotonic() >= deadline:
            _reject('timeout')

    def decode(text):
        nonlocal total
        if type(text) is not str:
            _reject()
        size = _access()._utf8_size(text, MAX_JSON_BYTES)
        total += size
        if total > MAX_RAW_BYTES:
            _reject('resources')
        scope.consume_decoded_bytes(size)
        value = table_cache._decode_json(text, nodes, check)
        return _access().bounded_tree(value, max_nodes=MAX_NODES)

    target = (DOC_KEY, TAB_FALLBACK)
    events = []
    with closing(guard.connect(path, readonly=True, timeout=.1)) as conn:
        conn.set_progress_handler(lambda: (check(), 0)[1], 1000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_JSON_BYTES + 65536)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 65536)
        for pragma in ('query_only=ON', 'trusted_schema=OFF', 'temp_store=MEMORY'):
            conn.execute('PRAGMA ' + pragma)
        conn.execute('BEGIN')
        if not table_cache._schema(conn)[0]:
            _reject()
        meta = conn.execute('SELECT n_rows,skipped,cols_json FROM sheets '
                            'WHERE doc_key=? AND tab_id=?', target).fetchone()
        if (meta is None or type(meta[0]) is not int or not 0 <= meta[0] <= MAX_ROWS
                or type(meta[1]) is not int or meta[1] != 0):
            _reject()
        columns = decode(meta[2])
        if type(columns) is not list or len(columns) > 2048:
            _reject()
        names = set()
        for column in columns:
            if (type(column) is not dict or not _string(column.get('name'), 2048, empty=False)
                    or column['name'] in names):
                _reject()
            names.add(column['name'])
        if not {'活动日期', '活动名称'} <= names:
            _reject()
        count = 0
        rows = conn.execute('SELECT row_no,data_json FROM rows WHERE doc_key=? AND tab_id=? '
                            'ORDER BY row_no LIMIT ?', (*target, meta[0] + 1))
        for row_no, encoded in rows:
            count += 1
            if count > meta[0] or type(row_no) is not int or row_no < 0:
                _reject()
            values = decode(encoded)
            if (type(values) is not dict or len(values) > 2048
                    or not _string(values.get('活动日期'), 256)
                    or not _string(values.get('活动名称'), 1024)):
                _reject()
            day, name = values['活动日期'].strip(), values['活动名称'].strip()
            if not day and not name:
                continue
            if not day or not name or len(events) >= MAX_EVENTS:
                _reject()
            events.append({'date': day, 'name': name})
        if count != meta[0]:
            _reject('changed')
        check()
    if before != _schedule_stamp(path):
        _reject('changed')
    check()
    return events


def read_events(years, *, check=None, timeout=60.0):
    return _access().call('local_offline_events', {}, {'years': years}, check=check, timeout=timeout)['result']

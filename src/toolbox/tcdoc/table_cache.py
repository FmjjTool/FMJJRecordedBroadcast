"""Bounded credential-free legacy tables.db views in schema-2 native workers.

tables/images remain the only writers; their known legacy/schema-2 layouts are
read without initialization, migration or mkdir. A stamp binds selected-document
content, not an account. Observed closed-file checks are not HANDLE isolation.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3

MAX_SHEETS = 2000
MAX_ROWS = 100_000
MAX_CHANGES = 60_000  # 变更日志按天累积；20k 时整页概览会被判 resources 拒绝，
                      # 表格页因此空白（2026-12-06 实测该文档已 22316 条）。
MAX_IMAGES = 200_000
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_TEXT_BYTES = 48 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
MAX_NODES = 400_000
OPERATIONS = frozenset(('local_table_overview', 'local_table_page', 'local_table_changes'))
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_SHEET = {'tab_id', 'tab_name', 'kind', 'columns', 'n_rows', 'skipped', 'fetched_at'}
_CHANGE = {'ts', 'tab_name', 'kind', 'record_id', 'summary'}


def _local():
    from . import local_access
    return local_access


def _reject(reason='protocol'):
    _local()._reject(reason)


def _text(value, maximum=512, *, empty=True):
    return _local()._text(value, maximum, empty=empty)


def _summary(value):
    # Legacy row_summary keeps newlines, carriage returns and tabs verbatim.
    # Preserve those three controls while retaining the existing 4096-char /
    # 16384-byte SQL limit; all other controls and surrogate code points fail.
    return (type(value) is str and len(value) <= 4096 and not any(
        (ord(char) < 32 and char not in '\n\r\t') or ord(char) == 127
        or 0xD800 <= ord(char) <= 0xDFFF for char in value))


def _change_text(name, value):
    return _summary(value) if name == 'summary' else _text(value, 512)


def _int(value, high):
    return type(value) is int and 0 <= value <= high


def _stamp(value, *, empty=False):
    return type(value) is str and ((empty and value == '') or _HEX.fullmatch(value) is not None)


def validate_options(operation, selector, options):
    local = _local()
    keys = {'doc_key', 'tab_id'} if operation == 'local_table_page' else {'doc_key'}
    if (operation not in OPERATIONS or type(selector) is not dict or set(selector) != keys
            or type(selector['doc_key']) is not str or local._KEY.fullmatch(selector['doc_key']) is None
            or type(options) is not dict):
        _reject('input')
    if operation == 'local_table_overview':
        if options:
            _reject('input')
    elif operation == 'local_table_changes':
        if (set(options) != {'limit', 'expected_stamp'} or not local._int(options['limit'], 1, 60)
                or not _stamp(options['expected_stamp'], empty=True)):
            _reject('input')
    elif (not _text(selector['tab_id'], 256, empty=False)
            or set(options) != {'offset', 'page_size', 'newest_first', 'sort_column', 'descending', 'expected_stamp'}
            or not _int(options['offset'], MAX_ROWS) or not local._int(options['page_size'], 1, 200)
            or type(options['newest_first']) is not bool or type(options['descending']) is not bool
            or not _text(options['sort_column'], 512) or not _stamp(options['expected_stamp'], empty=True)):
        _reject('input')


def _columns(value):
    if type(value) is not list or len(value) > 2048:
        _reject('resources')
    names, ids = set(), set()
    for column in value:
        if (type(column) is not dict or set(column) - {'id', 'name', 'type', 'typeName', 'options'}
                or not {'id', 'name'} <= set(column)
                or not _text(column['id'], 256, empty=False) or column['id'] in ids
                or not _text(column['name'], 512, empty=False) or column['name'] in names
                or column.get('type') is not None and not _int(column['type'], 1_000_000)
                or 'typeName' in column and not _text(column['typeName'], 128)
                or 'options' in column and type(column['options']) is not dict):
            _reject()
        for key, part in column.get('options', {}).items():
            if not _text(key, 512) or not _text(part, 2048):
                _reject()
        ids.add(column['id'])
        names.add(column['name'])
    return names


def _sheet(value):
    if (type(value) is not dict or set(value) != _SHEET
            or not _text(value['tab_id'], 256, empty=False)
            or not _text(value['tab_name'], 512) or not _text(value['kind'], 64)
            or not _text(value['fetched_at'], 64) or not _int(value['n_rows'], MAX_ROWS)
            or type(value['skipped']) is not bool):
        _reject()
    _columns(value['columns'])


def _values(value):
    if type(value) is not dict or len(value) > 2048:
        _reject()
    for name, part in value.items():
        if not _text(name, 512, empty=False) or type(part) is not str:
            _reject()
        _local().validate_cell(part)


def _render(sheets):
    from . import tables
    try:
        tables.validate_rendered_sheets(sheets)
    except (tables.RenderLimitError, ValueError, TypeError, KeyError, UnicodeError, OverflowError):
        _reject('resources')


def validate_view(operation, selector, options, value):
    validate_options(operation, selector, options)
    _local().bounded_tree(value, max_nodes=MAX_NODES)
    fields = {'cache_stamp', 'sheets', 'stats'} if operation == 'local_table_overview' else (
        {'cache_stamp', 'rows'} if operation == 'local_table_changes' else
        {'cache_stamp', 'sheet', 'rows', 'total', 'offset', 'image_stats'})
    if type(value) is not dict or set(value) != fields or not _stamp(value['cache_stamp']):
        _reject()
    if options.get('expected_stamp') and options['expected_stamp'] != value['cache_stamp']:
        _reject('changed')
    if operation == 'local_table_overview':
        sheets, stats = value['sheets'], value['stats']
        if (type(sheets) is not list or len(sheets) > MAX_SHEETS
                or type(stats) is not dict or set(stats) != {'sheets', 'rows', 'last'}
                or not _int(stats['sheets'], MAX_SHEETS) or not _int(stats['rows'], MAX_ROWS)
                or not _text(stats['last'], 64)):
            _reject()
        seen = set()
        for sheet in sheets:
            _sheet(sheet)
            if sheet['tab_id'] in seen:
                _reject()
            seen.add(sheet['tab_id'])
        if (stats['last'] != max((s['fetched_at'] for s in sheets), default='')
                or stats['sheets'] != sum(not s['skipped'] for s in sheets)):
            _reject()
        _render([dict(s, rows=[]) for s in sheets])
    elif operation == 'local_table_page':
        sheet, rows, total, offset, images = (value[n] for n in ('sheet', 'rows', 'total', 'offset', 'image_stats'))
        if sheet is not None:
            _sheet(sheet)
            if sheet['tab_id'] != selector['tab_id']:
                _reject()
        if (type(rows) is not list or not _int(total, MAX_ROWS)
                or type(offset) is not int or offset != min(options['offset'], max(0, (total - 1) // options['page_size'] * options['page_size']))
                or len(rows) != min(options['page_size'], max(0, total - offset))
                or sheet is None and (rows or total)
                or type(images) is not dict or set(images) != {'total', 'done', 'failed', 'pending'}
                or any(not _int(n, MAX_IMAGES) for n in images.values())
                or images['total'] != images['done'] + images['failed'] + images['pending']):
            _reject()
        for row in rows:
            if type(row) is not dict or set(row) != {'row_no', 'values'} or not _int(row['row_no'], 2**63 - 1):
                _reject()
            _values(row['values'])
        if sheet is not None:
            if options['sort_column'] and options['sort_column'] not in _columns(sheet['columns']):
                _reject('input')
            _render([dict(sheet, rows=[dict(r, record_id='') for r in rows])])
    else:
        rows = value['rows']
        if type(rows) is not list or len(rows) > options['limit']:
            _reject()
        for row in rows:
            if (type(row) is not dict or set(row) != _CHANGE or row['kind'] not in ('新增', '修改', '删除')
                    or any(not _change_text(n, row[n]) for n in _CHANGE)):
                _reject()
    return value


def _files(path, *, allow_wal=False):
    result = []
    for suffix in ('', '-wal', '-shm', '-journal'):
        _local().active_operation().step()
        part = _local()._local_path(path.with_name(path.name + suffix), file=True)
        try:
            info = part.stat()
        except FileNotFoundError:
            result.append(None)
            continue
        if suffix and info.st_size and (not allow_wal or suffix == '-journal'):
            _reject('busy')
        result.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(result)


def _same_database(before, after):
    # SQLite owns the read transaction, including committed WAL pages.
    # Retain file identity checks without rejecting a concurrent WAL commit.
    old, new = before[0], after[0]
    if old is None or not old[2]:
        return before == after
    return new is not None and old[:2] == new[:2]

def _schema(conn):
    from . import tables, storage_guard as guard
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if type(version) is not int or version not in (0, 1, 2):
        _reject()
    bound = conn.execute("SELECT COUNT(*),COALESCE(MAX(length(CAST(sql AS BLOB))),0),COALESCE(SUM(length(CAST(sql AS BLOB))),0) FROM sqlite_master WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence'").fetchone()
    if not bound or bound[0] > 32 or bound[1] > 65536 or bound[2] > 262144:
        _reject('resources')
    rows = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_autoindex_*' AND name!='sqlite_sequence' LIMIT 33").fetchmany(33)
    if any(any(type(x) is not str for x in row) for row in rows):
        _reject()
    actual = {(r[0], r[1]): (r[2], guard._normalize(r[3])) for r in rows}
    if not actual and version == 0:
        return False, False, False
    variants = tuple(tables._SCHEMA + capture + images for capture in ('', guard.CAPTURE_SCHEMA)
                     for images in ('', tables._IMAGE_SCHEMA))
    if not any(actual == guard._template(script) for script in variants):
        _reject()
    return True, ('table', 'images') in actual, ('table', '_tcdoc_capture_state') in actual


def _preflight(encoded, state):
    operation = _local().active_operation()
    operation.charge(_local()._utf8_size(encoded, MAX_JSON_BYTES))
    value = _decode_json(encoded, state, operation.check)
    _local().bounded_tree(value, operation=operation, max_nodes=MAX_NODES)
    return value


def _decode_json(encoded, state, check):
    """只解析已限长的快照文本，调用方负责自己的身份、字节预算和树校验。"""
    depth = 0
    quoted = escaped = scalar = False
    for index, char in enumerate(encoded):
        if index % 4096 == 0:
            check()
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted, scalar = True, False
            state[0] += 1
        elif char in '[{':
            depth += 1
            scalar = False
            state[0] += 1
            if depth > 24:
                _reject('resources')
        elif char in ']}':
            depth -= 1
            scalar = False
            if depth < 0:
                _reject()
        elif char in ',: \t\r\n':
            scalar = False
        elif not scalar:
            scalar = True
            state[0] += 1
        if state[0] > MAX_NODES:
            _reject('resources')
    if quoted or depth:
        _reject()
    def pairs(parts):
        result = {}
        for key, part in parts:
            if key in result:
                _reject()
            result[key] = part
        return result
    try:
        value = json.loads(encoded, object_pairs_hook=pairs, parse_constant=lambda _: _reject())
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        _reject()
    return value


def _records(conn, table, columns, doc_key, maximum, limits, integer=(), nullable=(), order='rowid'):
    """Only private fixed SQL identifiers; quota/type checks precede TEXT fetch."""
    operation = _local().active_operation()
    clauses, measurements = [], ['COUNT(*)']
    for name in columns:
        if name in integer:
            clauses.append(f"(typeof({name})!='integer' OR {name}<0)")
        else:
            clause = f"typeof({name})!='text'"
            if name in nullable:
                clause = f"({clause} AND typeof({name})!='null')"
            clauses.append(clause)
            measurements.extend((f'COALESCE(MAX(length(CAST({name} AS BLOB))),0)',
                                 f'COALESCE(SUM(length(CAST({name} AS BLOB))),0)'))
    bounded = conn.execute(f'SELECT {",".join(measurements)} FROM {table} WHERE doc_key=?', (doc_key,)).fetchone()
    invalid = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE doc_key=? AND ({" OR ".join(clauses)})', (doc_key,)).fetchone()
    if not invalid or invalid[0]:
        _reject()
    if not bounded or bounded[0] > maximum:
        _reject('resources')
    total, position = 0, 1
    for name in columns:
        if name not in integer:
            if bounded[position] > limits.get(name, 4096):
                _reject('resources')
            total += bounded[position + 1]
            position += 2
    if total > MAX_TEXT_BYTES:
        _reject('resources')
    operation.charge(total)
    operation.check()
    cursor = conn.execute(f'SELECT {",".join(columns)} FROM {table} WHERE doc_key=? ORDER BY {order} LIMIT ?', (doc_key, maximum + 1))
    while True:
        operation.check()
        rows = cursor.fetchmany(16)
        if not rows:
            break
        for row in rows:
            operation.step()
            yield row


def _clean_summary(value):
    """变更摘要会带回格式控制符以外的个别控制字符；DTO 不接受控制字符，
    这里按位替换为空格，既保留长度与可读性，也不把控制字符送到界面。"""
    if type(value) is not str:
        return value
    return "".join(" " if ((ord(ch) < 32 and ch not in "\n\r\t") or ord(ch) == 127) else ch
                   for ch in value)


def _snapshot(conn, doc_key, has_images, has_capture):
    sheets, by_tab, changes, image_counts, nodes = [], {}, [], {}, [0]
    digest = hashlib.sha256()
    def feed(table, row):
        # 逐块身份核对会把 33k 行放大成数秒；_records 的逐行 step 已按
        # STEP_CHECK_INTERVAL 批次核对，操作边界与结果校验仍是完整核对。
        for chunk in json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(',', ':')).iterencode([table, *row]):
            digest.update(chunk.encode('ascii'))
        digest.update(b'\n')
    feed('selected', (doc_key,))
    for row in _records(conn, 'sheets', ('tab_id','tab_name','kind','cols_json','n_rows','skipped','fetched_at'), doc_key, MAX_SHEETS,
            {'tab_id':256,'tab_name':2048,'kind':256,'cols_json':MAX_JSON_BYTES,'fetched_at':256},
            integer=('n_rows','skipped'), nullable=('tab_name','kind','fetched_at')):
        feed('sheets', row)
        tab, name, kind, encoded, count, skipped, fetched = row
        if skipped not in (0, 1):
            _reject()
        sheet = dict(tab_id=tab, tab_name=name or '', kind=kind or '', columns=_preflight(encoded,nodes), n_rows=count, skipped=bool(skipped), fetched_at=fetched or '')
        _sheet(sheet)
        sheets.append(sheet)
        by_tab[tab] = []
    for row in _records(conn, 'rows', ('tab_id','record_id','row_no','data_json','row_hash','updated_ts','synced_at'), doc_key, MAX_ROWS,
            {'tab_id':256,'record_id':512,'data_json':MAX_JSON_BYTES,'row_hash':64,'updated_ts':256,'synced_at':256},
            integer=('row_no',), nullable=('updated_ts','synced_at'), order='tab_id,row_no,record_id'):
        feed('rows', row)
        tab, record, number, encoded, _, updated, _ = row
        if tab not in by_tab or not _text(record,512,empty=False):
            _reject()
        values = _preflight(encoded,nodes)
        _values(values)
        by_tab[tab].append(dict(record_id=record,row_no=number,values=values,updated_ts=updated))
    # 变更视图只用到 ts/tab_name/kind/record_id/summary；before/after JSON 从不
    # 返回界面，却占该文档 40 MB 文本预算，会把整页概览顶到 resources 拒绝。
    for row in _records(conn,'changes',('id','ts','tab_id','tab_name','kind','record_id','summary'), doc_key, MAX_CHANGES,
            {'ts':256,'tab_id':256,'tab_name':2048,'kind':64,'record_id':512,'summary':16384},
            integer=('id',), order='id DESC'):
        feed('changes',row)
        _, ts, _, name, kind, record, summary = row
        change = dict(ts=ts,tab_name=name,kind=kind,record_id=record,summary=_clean_summary(summary))
        if kind not in ('新增','修改','删除') or any(not _change_text(k,change[k]) for k in _CHANGE):
            _reject()
        changes.append(change)
    for row in _records(conn,'doc_meta',('rev','updated_at'),doc_key,1,{'rev':4096,'updated_at':256},nullable=('rev','updated_at')):
        feed('doc_meta',row)
    if has_capture:
        for row in _records(conn,'_tcdoc_capture_state',('generation',),doc_key,1,{},integer=('generation',)):
            feed('capture',row)
    if has_images:
        columns=('tab_id','record_id','field','idx','tab_name','row_no','summary','url','image_key','local_path','file_size','status','error','updated_at')
        for row in _records(conn,'images',columns,doc_key,MAX_IMAGES,{'url':128*1024,'local_path':32760,'summary':16384},
                integer=('idx','row_no','file_size'),nullable=('tab_name','summary','url','image_key','local_path','error','updated_at'),order='tab_id,record_id,field,idx'):
            feed('images',row)
            tab, status = row[0], row[11]
            if not _text(tab,256,empty=False) or status not in ('pending','done','failed'):
                _reject()
            counts = image_counts.setdefault(tab,dict(total=0,done=0,failed=0,pending=0))
            counts['total'] += 1
            counts[status] += 1
    _render([dict(s,rows=by_tab[s['tab_id']]) for s in sheets])
    return dict(cache_stamp=digest.hexdigest(),sheets=sheets,by_tab=by_tab,changes=changes,images=image_counts)


def local_view(operation, selector, options):
    _local().require_local_worker()
    validate_options(operation, selector, options)
    local, op = _local(), _local().active_operation()
    doc_key = selector['doc_key']
    if local.current_document()['key'] != doc_key:
        _reject('input')
    path = local.current_root() / 'tables.db'
    before = _files(path, allow_wal=True)
    try:
        empty_digest = hashlib.sha256(json.dumps(['selected',doc_key],ensure_ascii=True,separators=(',',':')).encode('ascii') + b'\n').hexdigest()
        snapshot = dict(cache_stamp=empty_digest,sheets=[],by_tab={},changes=[],images={})
        if before[0] is not None and before[0][2]:
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.1)) as conn:
                conn.set_progress_handler(lambda: (op.check(),0)[1],1000)
                if hasattr(conn,'setlimit'):
                    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_JSON_BYTES+65536)
                    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,65536)
                for pragma in ('query_only=ON','trusted_schema=OFF','temp_store=MEMORY','busy_timeout=100'):
                    conn.execute('PRAGMA '+pragma)
                conn.execute('BEGIN')
                populated, images, capture = _schema(conn)
                if populated:
                    snapshot = _snapshot(conn,doc_key,images,capture)
                op.check()
        if not _same_database(before, _files(path, allow_wal=True)):
            _reject('changed')
        stamp = snapshot['cache_stamp']
        if options.get('expected_stamp') and options['expected_stamp'] != stamp:
            _reject('changed')
        if operation == 'local_table_overview':
            sheets = snapshot['sheets']
            value = dict(cache_stamp=stamp,sheets=sheets,stats=dict(sheets=sum(not s['skipped'] for s in sheets),
                rows=sum(map(len,snapshot['by_tab'].values())),last=max((s['fetched_at'] for s in sheets),default='')))
        elif operation == 'local_table_changes':
            value = dict(cache_stamp=stamp,rows=snapshot['changes'][:options['limit']])
        else:
            from . import table_preview
            from toolbox.table_sort_keys import sort_records
            tab = selector['tab_id']
            sheet = next((s for s in snapshot['sheets'] if s['tab_id']==tab),None)
            rows = snapshot['by_tab'].get(tab,[])
            if sheet is not None:
                if options['sort_column'] and options['sort_column'] not in _columns(sheet['columns']):
                    _reject('input')
                if options['newest_first']:
                    rows = table_preview.sort_newest_first(rows,sheet)
                if options['sort_column']:
                    rows = sort_records(rows,lambda r: table_preview._preview_sort_key(r['values'].get(options['sort_column'])),ascending=not options['descending'])
            total = len(rows)
            offset = min(options['offset'],max(0,(total-1)//options['page_size']*options['page_size']))
            value = dict(cache_stamp=stamp,sheet=sheet,rows=[dict(row_no=r['row_no'],values=r['values']) for r in rows[offset:offset+options['page_size']]],
                total=total,offset=offset,image_stats=snapshot['images'].get(tab,dict(total=0,done=0,failed=0,pending=0)))
        validate_view(operation,selector,options,value)
        op.check()
        return value
    except local.LocalAccessError:
        raise
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,UnicodeError,OverflowError,RecursionError):
        op.check()
        _reject('operation')


def read_overview(doc_key, *, check=None, timeout=60.0):
    return _local().call('local_table_overview',{'doc_key':doc_key},{},check=check,timeout=timeout)['result']


def read_page(doc_key, tab_id, offset=0, page_size=200, newest_first=True, sort_column='',
              descending=False, *, expected_stamp='', check=None, timeout=60.0):
    return _local().call('local_table_page',{'doc_key':doc_key,'tab_id':tab_id},
        dict(offset=offset,page_size=page_size,newest_first=newest_first,sort_column=sort_column,
             descending=descending,expected_stamp=expected_stamp),check=check,timeout=timeout)['result']


def read_changes(doc_key, limit=60, *, expected_stamp='', check=None, timeout=60.0):
    return _local().call('local_table_changes',{'doc_key':doc_key},
        dict(limit=limit,expected_stamp=expected_stamp),check=check,timeout=timeout)['result']

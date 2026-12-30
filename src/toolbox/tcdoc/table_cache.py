"""Bounded credential-free legacy tables.db views in native workers.

tables/images remain the only writers; their known legacy/schema-3 layouts are
read without initialization, migration or mkdir. A stamp binds selected-document
version, not an account. Only requested rows are decoded. Observed DB/WAL
changes trigger document revalidation; they do not version unrelated documents.
File identity checks are not HANDLE isolation or adversarial tamper proof.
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
    if type(version) is not int or version not in (0, 1, 2, 3):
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
    variants = tuple(tables._SCHEMA + capture + images + ordering
                     for capture in ('', guard.CAPTURE_SCHEMA)
                     for images in ('', tables._IMAGE_SCHEMA)
                     for ordering in ('', tables._ORDER_SCHEMA))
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


def _records(conn, table, columns, doc_key, maximum, limits, integer=(), nullable=(),
             order='rowid', *, tab_id=None, limit=None, offset=0, record_ids=None):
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
    where, parameters = 'doc_key=?', [doc_key]
    if tab_id is not None:
        where += ' AND tab_id=?'
        parameters.append(tab_id)
    if record_ids is not None:
        if not record_ids:
            return
        where += ' AND record_id IN (' + ','.join('?' for _ in record_ids) + ')'
        parameters.extend(record_ids)
    # Limit the SQL relation before inspecting TEXT when a bounded recent list
    # is requested. Selected table rows are bounded separately before sorting.
    source = table
    if limit is not None:
        source = f'(SELECT {",".join(columns)} FROM {table} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?)'
        parameters.extend((limit, offset))
        where = '1'
    bounded = conn.execute(f'SELECT {",".join(measurements)} FROM {source} WHERE {where}', parameters).fetchone()
    invalid = conn.execute(f'SELECT COUNT(*) FROM {source} WHERE {where} AND ({" OR ".join(clauses)})', parameters).fetchone()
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
    selected_order = '' if limit is not None else f' ORDER BY {order}'
    cursor = conn.execute(f'SELECT {",".join(columns)} FROM {source} WHERE {where}{selected_order} LIMIT ?', (*parameters, maximum + 1))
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


def _read_sheets(conn, doc_key, tab_id=None):
    sheets, nodes = [], [0]
    for row in _records(conn, 'sheets', ('tab_id','tab_name','kind','cols_json','n_rows','skipped','fetched_at'), doc_key, MAX_SHEETS,
            {'tab_id':256,'tab_name':2048,'kind':256,'cols_json':MAX_JSON_BYTES,'fetched_at':256},
            integer=('n_rows','skipped'), nullable=('tab_name','kind','fetched_at'), tab_id=tab_id):
        tab, name, kind, encoded, count, skipped, fetched = row
        if skipped not in (0, 1):
            _reject()
        sheet = dict(tab_id=tab, tab_name=name or '', kind=kind or '', columns=_preflight(encoded,nodes), n_rows=count, skipped=bool(skipped), fetched_at=fetched or '')
        _sheet(sheet)
        sheets.append(sheet)
    return sheets


def _read_sheet_order(conn, doc_key):
    """Read only bounded source evidence from the current SQLite snapshot."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_tcdoc_sheet_order'").fetchone()
    if not exists:
        return None
    result, ids = [], set()
    for tab_id, position in _records(conn, '_tcdoc_sheet_order', ('tab_id', 'position'),
            doc_key, MAX_SHEETS, {'tab_id': 256}, integer=('position',), order='position,tab_id'):
        if (not _text(tab_id, 256, empty=False) or re.fullmatch(r'[A-Za-z0-9_-]{1,256}', tab_id) is None
                or tab_id in ids or position != len(result) + 1):
            _reject()
        result.append((tab_id, position))
        ids.add(tab_id)
    orphan = conn.execute(
        'SELECT 1 FROM _tcdoc_sheet_order AS ordering LEFT JOIN sheets AS sheet '
        'ON sheet.doc_key=ordering.doc_key AND sheet.tab_id=ordering.tab_id '
        'WHERE ordering.doc_key=? AND sheet.tab_id IS NULL LIMIT 1', (doc_key,)).fetchone()
    if orphan:
        _reject()
    return result


def _read_changes(conn, doc_key, limit):
    changes = []
    for row in _records(conn,'changes',('id','ts','tab_id','tab_name','kind','record_id','summary'), doc_key, MAX_CHANGES,
            {'ts':256,'tab_id':256,'tab_name':2048,'kind':64,'record_id':512,'summary':16384},
            integer=('id',), order='id DESC', limit=limit):
        _, ts, _, name, kind, record, summary = row
        change = dict(ts=ts,tab_name=name,kind=kind,record_id=record,summary=_clean_summary(summary))
        if kind not in ('新增','修改','删除') or any(not _change_text(k,change[k]) for k in _CHANGE):
            _reject()
        changes.append(change)
    return changes


def _observed_version(files):
    # SHM lock bookkeeping changes when readers attach; it is not content.
    return (files[0], files[1], files[3])


def _version_stamp(conn, doc_key, has_capture):
    """Hash bounded document metadata without fetching every row's JSON.

    tables.save_doc is the sole row writer and updates data_json/row_hash in
    the same transaction. Include row identity/order as well as that stored
    content hash: second-resolution timestamps and capture tickets alone do
    not identify a saved document. Image download progress is independent of
    table data; its current counts are read with each requested page.
    """
    digest = hashlib.sha256()
    def feed(table, row):
        digest.update(json.dumps((table,row),ensure_ascii=True,separators=(',',':')).encode('ascii'))
        digest.update(b'\n')
    feed('version',('table-view-v4',doc_key))
    source_order = _read_sheet_order(conn, doc_key)
    feed('sheet_order',(source_order is not None,))
    for item in source_order or ():
        feed('sheet_order',item)
    sources = (
        ('sheets',('tab_id','tab_name','kind','cols_json','n_rows','skipped','fetched_at'),MAX_SHEETS,
         {'tab_id':256,'tab_name':2048,'kind':256,'cols_json':MAX_JSON_BYTES,'fetched_at':256},
         ('n_rows','skipped'),('tab_name','kind','fetched_at'),'rowid',None),
        ('rows',('tab_id','row_no','record_id','row_hash','updated_ts','synced_at'),MAX_ROWS,
         {'tab_id':256,'record_id':512,'row_hash':64,'updated_ts':256,'synced_at':256},
         ('row_no',),('row_hash','updated_ts','synced_at'),'tab_id,row_no,record_id',None),
        ('doc_meta',('rev','updated_at'),1,{'rev':4096,'updated_at':256},
         (),('rev','updated_at'),'rowid',None),
        # Only the public recent-change projection participates, not the
        # potentially large before/after bodies or unrequested older history.
        ('changes',('id','ts','tab_id','tab_name','kind','record_id','summary'),60,
         {'ts':256,'tab_id':256,'tab_name':2048,'kind':64,'record_id':512,'summary':16384},
         ('id',),(),'id DESC',60),
    )
    for table,columns,maximum,limits,integer,nullable,order,limit in sources:
        feed(table,())
        for row in _records(conn,table,columns,doc_key,maximum,limits,integer=integer,
                nullable=nullable,order=order,limit=limit):
            feed(table,row)
    if has_capture:
        feed('capture',())
        for row in _records(conn,'_tcdoc_capture_state',('generation',),doc_key,1,{},integer=('generation',)):
            feed('capture',row)
    return digest.hexdigest()


def _row_count(conn, doc_key, tab_id=None):
    where, values = 'doc_key=?', [doc_key]
    if tab_id is not None:
        where += ' AND tab_id=?'
        values.append(tab_id)
    count = conn.execute('SELECT COUNT(*) FROM rows WHERE '+where, values).fetchone()[0]
    if not _int(count, MAX_ROWS):
        _reject('resources')
    return count


def _image_counts(conn, doc_key, tab_id, has_images):
    counts = dict(total=0,done=0,failed=0,pending=0)
    if has_images:
        row = conn.execute("SELECT COUNT(*),COALESCE(SUM(status='done'),0),COALESCE(SUM(status='failed'),0),COALESCE(SUM(status='pending'),0) FROM images WHERE doc_key=? AND tab_id=?",(doc_key,tab_id)).fetchone()
        if any(not _int(count,MAX_IMAGES) for count in row) or row[0] != sum(row[1:]):
            _reject('resources')
        counts = dict(zip(('total','done','failed','pending'),row))
    return counts


def _read_rows(conn, doc_key, tab_id, page_size, offset=0, *, record_ids=None, reverse=False):
    rows, nodes = [], [0]
    for record, number, encoded in _records(conn,'rows',('record_id','row_no','data_json'),doc_key,page_size,
            {'record_id':512,'data_json':MAX_JSON_BYTES},integer=('row_no',),
            order='row_no DESC,record_id DESC' if reverse else 'row_no,record_id',
            tab_id=tab_id,limit=page_size,offset=offset,record_ids=record_ids):
        if not _text(record,512,empty=False):
            _reject()
        values = _preflight(encoded,nodes)
        _values(values)
        rows.append(dict(record_id=record,row_no=number,values=values))
    if record_ids is not None:
        by_id = {r['record_id']:r for r in rows}
        if len(by_id) != len(record_ids):
            _reject('changed')
        rows = [by_id[record] for record in record_ids]
    return rows


def _sorted_ids(conn, doc_key, sheet, options, offset, total):
    """SQLite extracts only ordering cells; full JSON is decoded after LIMIT."""
    from functools import lru_cache
    from . import table_preview
    tab_id = sheet['tab_id']
    column = options['sort_column']
    if column and column not in _columns(sheet['columns']):
        _reject('input')
    newest_first = options['newest_first'] and sheet['kind'] != 'grid'
    newest = ''
    if newest_first:
        newest = table_preview.date_column(sheet,[])
        if not newest and total:
            sample = _read_rows(conn,doc_key,tab_id,min(20,total))
            newest = table_preview.date_column(sheet,sample)
    terms = []
    if column:
        terms.append((column,options['descending']))
    if newest and newest != column:
        terms.append((newest,True))
    if not terms:
        return None
    # Reject oversize/type-invalid JSON before SQLite's JSON table-valued parser
    # sees it. The cap covers only this table and never returns all its bodies.
    bounded = conn.execute("SELECT COUNT(*),COALESCE(MAX(length(CAST(data_json AS BLOB))),0),COALESCE(SUM(length(CAST(data_json AS BLOB))),0),SUM(typeof(data_json)!='text') FROM rows WHERE doc_key=? AND tab_id=?",(doc_key,tab_id)).fetchone()
    if (bounded[0] != total or bounded[1] > MAX_JSON_BYTES or bounded[2] > MAX_TEXT_BYTES
            or bounded[3]):
        _reject('resources')
    operation = _local().active_operation()
    operation.charge(bounded[2])
    failure = []
    @lru_cache(maxsize=4096)
    def key(value):
        return table_preview._preview_sort_key(value)
    def empty(value):
        try:
            operation.step()
            if value is not None:
                if type(value) is not str:
                    _reject()
                _local().validate_cell(value)
            return int(key(value) == (9,0))
        except BaseException as error:
            failure.append(error)
            raise
    def compare(left,right):
        try:
            a,b = key(left),key(right)
            return (a>b)-(a<b)
        except BaseException as error:
            failure.append(error)
            raise
    conn.create_function('tcdoc_empty',1,empty)
    conn.create_collation('tcdoc_preview',compare)
    cells, orders, parameters = [], [], []
    for index,(name,descending) in enumerate(terms):
        alias = 'value'+str(index)
        # A bound json_each key handles names containing quotes/dots/brackets.
        cells.append("(SELECT CASE WHEN type='text' THEN value ELSE 0 END FROM json_each(data_json) WHERE key=? LIMIT 1) AS "+alias)
        parameters.append(name)
        orders.extend(('tcdoc_empty('+alias+') ASC',
            '(CASE WHEN tcdoc_empty('+alias+')=0 THEN '+alias+' END) COLLATE tcdoc_preview '+('DESC' if descending else 'ASC')))
    fallback = 'DESC' if newest_first and not newest else 'ASC'
    orders.extend(('row_no '+fallback,'record_id '+fallback))
    sql = ('SELECT record_id FROM (SELECT record_id,row_no,'+','.join(cells)+
           ' FROM rows WHERE doc_key=? AND tab_id=? LIMIT -1 OFFSET 0) ORDER BY '+
           ','.join(orders)+' LIMIT ? OFFSET ?')
    try:
        result = [r[0] for r in conn.execute(sql,(*parameters,doc_key,tab_id,options['page_size'],offset))]
    except sqlite3.Error:
        if failure:
            raise failure[0]
        raise
    if any(not _text(record,512,empty=False) for record in result):
        _reject()
    return result


def _scoped_view(conn, operation, doc_key, selector, options, has_images):
    if operation == 'local_table_overview':
        from .sheet_order import order_sheets
        source_order = _read_sheet_order(conn, doc_key)
        sheets = order_sheets(doc_key, _read_sheets(conn,doc_key),
                             source_order=[tab for tab, _position in source_order] if source_order else None)
        return dict(sheets=sheets,stats=dict(sheets=sum(not s['skipped'] for s in sheets),
            rows=_row_count(conn,doc_key),last=max((s['fetched_at'] for s in sheets),default='')))
    if operation == 'local_table_changes':
        return dict(rows=_read_changes(conn,doc_key,options['limit']))
    tab = selector['tab_id']
    sheets = _read_sheets(conn,doc_key,tab)
    sheet = sheets[0] if sheets else None
    total = _row_count(conn,doc_key,tab) if sheet and not sheet['skipped'] else 0
    offset = min(options['offset'],max(0,(total-1)//options['page_size']*options['page_size']))
    rows = []
    if total:
        ids = _sorted_ids(conn,doc_key,sheet,options,offset,total)
        rows = _read_rows(conn,doc_key,tab,options['page_size'],offset if ids is None else 0,
            record_ids=ids,reverse=bool(options['newest_first'] and sheet['kind'] != 'grid' and ids is None))
    elif sheet and options['sort_column'] and options['sort_column'] not in _columns(sheet['columns']):
        _reject('input')
    return dict(sheet=sheet,rows=[dict(row_no=r['row_no'],values=r['values']) for r in rows],
        total=total,offset=offset,image_stats=_image_counts(conn,doc_key,tab,has_images and bool(sheet and not sheet['skipped'])))


def local_view(operation, selector, options):
    _local().require_local_worker()
    validate_options(operation, selector, options)
    local, op = _local(), _local().active_operation()
    doc_key = selector['doc_key']
    if local.current_document()['key'] != doc_key:
        _reject('input')
    path = local.current_root() / 'tables.db'
    before = _files(path, allow_wal=True)
    observed = _observed_version(before)
    try:
        empty_stamp = hashlib.sha256(json.dumps(['table-view-v4','empty',doc_key],ensure_ascii=True,separators=(',',':')).encode('ascii')).hexdigest()
        stamp = empty_stamp
        value = (dict(sheets=[],stats=dict(sheets=0,rows=0,last='')) if operation == 'local_table_overview'
                 else dict(rows=[]) if operation == 'local_table_changes' else
                 dict(sheet=None,rows=[],total=0,offset=0,image_stats=dict(total=0,done=0,failed=0,pending=0)))
        empty_value = value
        if before[0] is not None and before[0][2]:
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.1)) as conn:
                conn.set_progress_handler(lambda: (op.check(),0)[1],1000)
                if hasattr(conn,'setlimit'):
                    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_JSON_BYTES+65536)
                    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,65536)
                for pragma in ('query_only=ON','trusted_schema=OFF','temp_store=MEMORY','busy_timeout=100'):
                    conn.execute('PRAGMA '+pragma)
                data_version = conn.execute('PRAGMA data_version').fetchone()[0]
                conn.execute('BEGIN')
                populated, images, capture = _schema(conn)
                if populated:
                    stamp = _version_stamp(conn,doc_key,capture)
                    if options.get('expected_stamp') and options['expected_stamp'] != stamp:
                        _reject('changed')
                    value = _scoped_view(conn,operation,doc_key,selector,options,images)
                # End the snapshot before checking a concurrent commit. A
                # second SELECT in the old transaction would only confirm
                # stale data. Physical changes/data_version are global hints;
                # only this document's newer logical stamp invalidates it.
                reread = False
                for verification in range(3):
                    conn.rollback()
                    current = _files(path,allow_wal=True)
                    if not _same_database(before,current):
                        _reject('changed')
                    current_version = conn.execute('PRAGMA data_version').fetchone()[0]
                    if _observed_version(current) == observed and current_version == data_version:
                        break
                    # Check each verification snapshot's own end boundary
                    # too. A commit during its hash scan must not be hidden
                    # by an unchanged (but already stale) document stamp.
                    if verification == 2:
                        _reject('changed')
                    observed, data_version = _observed_version(current), current_version
                    conn.execute('BEGIN')
                    populated, images, capture = _schema(conn)
                    latest = _version_stamp(conn,doc_key,capture) if populated else empty_stamp
                    if latest == stamp:
                        continue
                    if options.get('expected_stamp') or reread:
                        _reject('changed')
                    # An initial unbound read may catch one ongoing capture.
                    # Read its newer snapshot once, then verify it again; a
                    # bound page or a repeatedly changing document must fail.
                    stamp = latest
                    value = (_scoped_view(conn,operation,doc_key,selector,options,images)
                             if populated else empty_value)
                    reread = True
                op.check()
        after = _files(path,allow_wal=True)
        if not _same_database(before,after):
            _reject('changed')
        if options.get('expected_stamp') and options['expected_stamp'] != stamp:
            _reject('changed')
        value['cache_stamp'] = stamp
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

"""Fixed local bridge target projection; no online or write capability."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sqlite3

MAX_DOCUMENTS = 20_000
MAX_SHEETS = 2000
MAX_TARGETS = 20_000
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_RAW_BYTES = 48 * 1024 * 1024
MAX_RESULT_BYTES = 16 * 1024 * 1024
_TARGET = frozenset(('doc_key','doc_name','doc_url','tab_id','tab_name','n_rows','columns','profile'))
_PREFS = frozenset(('tcdoc_bridge_doc_key','tcdoc_bridge_tab_id','tcdoc_bridge_days','tcdoc_bridge_accounts'))
_PROFILES = frozenset(('fragments','events','merch','lives','songs','posts'))


def _access():
    from . import local_access
    return local_access


def _reject(reason='protocol'):
    _access()._reject(reason)


def validate_options(options):
    if type(options) is not dict or options:
        _reject('input')


def _digest(value, operation=None):
    digest = hashlib.sha256()
    _access()._encoded_limit(value, MAX_RESULT_BYTES)
    for chunk in json.JSONEncoder(ensure_ascii=True,allow_nan=False,separators=(',',':')).iterencode(value):
        if operation is not None:
            operation.step()
        digest.update(chunk.encode('ascii'))
    return digest.hexdigest()


def validate_view(value, *, operation=None):
    from . import table_cache
    access = _access()
    access.bounded_tree(value, operation=operation)
    if (type(value) is not dict or set(value) != {'cache_stamp','targets','preferences'}
            or not access._stamp(value['cache_stamp'])
            or type(value['targets']) is not list or len(value['targets']) > MAX_TARGETS
            or type(value['preferences']) is not dict or set(value['preferences']) != _PREFS):
        _reject()
    for target in value['targets']:
        if operation is not None:
            operation.step()
        if (type(target) is not dict or set(target) != _TARGET
                or type(target['doc_key']) is not str or access._KEY.fullmatch(target['doc_key']) is None
                or not access._text(target['doc_name'],4096,empty=False)
                or not access._text(target['doc_url'],4096,empty=False)
                or not access._text(target['tab_id'],256,empty=False)
                or not access._text(target['tab_name'],512)
                or not access._int(target['n_rows'],0,table_cache.MAX_ROWS)
                or type(target['profile']) is not str or target['profile'] not in _PROFILES):
            _reject()
        table_cache._columns(target['columns'])
        from . import config
        parsed = config.parse_url(target['doc_url'])
        if parsed is None or parsed[2] != target['doc_url']:
            _reject()
    prefs = value['preferences']
    if (not access._text(prefs['tcdoc_bridge_doc_key'],200)
            or not access._text(prefs['tcdoc_bridge_tab_id'],256)
            or not access._int(prefs['tcdoc_bridge_days'],-2**63,2**63-1)
            or type(prefs['tcdoc_bridge_accounts']) is not list
            or len(prefs['tcdoc_bridge_accounts']) > 2000
            or any(not access._text(name,512) for name in prefs['tcdoc_bridge_accounts'])):
        _reject()
    access._encoded_limit(value,MAX_RESULT_BYTES)
    return value


def _configuration(settings, operation):
    from . import config, field_maps, table_scope
    access = _access()
    convert = settings.get('convert',{})
    if type(convert) is not dict:
        _reject('input')
    raw = convert.get('tcdocs')
    if type(raw) is not list:
        raw = config.DEFAULT_DOCS
    if len(raw) > MAX_DOCUMENTS:
        _reject('resources')
    docs = []
    for item in raw:
        operation.step()
        access.bounded_tree(item,max_nodes=2000,max_string=4096)
        doc = config.normalize_doc(item)
        if doc is None:
            continue
        if (type(doc['key']) is not str or access._KEY.fullmatch(doc['key']) is None
                or not access._text(doc['name'],4096,empty=False)
                or not access._text(doc['url'],4096,empty=False)):
            _reject('input')
        docs.append(doc)
    selected = {}
    for doc in docs:
        selection = table_scope.read_selection(doc['key'], settings=convert)
        if not selection['missing']:
            selected[doc['key']] = selection['value']
        tabs = table_scope.selection_names(selection['value'])
        if type(tabs) is list:
            if len(tabs) > MAX_SHEETS:
                _reject('resources')
            for name in tabs:
                operation.step()
                if not access._text(name,512):
                    _reject('input')
    raw_maps = convert.get('tcdoc_field_maps')
    access.bounded_tree(raw_maps,operation=operation,max_nodes=100_000,max_string=8192)
    maps = field_maps._normalize(raw_maps)
    if len(maps) > 2000:
        _reject('resources')
    for scope,pairs in maps.items():
        operation.step()
        if not access._text(scope,512) or len(pairs) > 2048:
            _reject('resources')
        for column,source in pairs.items():
            operation.step()
            if not access._text(column,512,empty=False) or not access._text(source,8192):
                _reject('input')
    accounts = convert.get('tcdoc_bridge_accounts') or []
    if type(accounts) is not list or len(accounts) > 2000:
        _reject('input')
    if any(not access._text(name,512) for name in accounts):
        _reject('input')
    try:
        days = int(convert.get('tcdoc_bridge_days',30) or 30)
    except (ValueError,TypeError,OverflowError):
        days = 30
    prefs = dict(tcdoc_bridge_doc_key=convert.get('tcdoc_bridge_doc_key') or '',
                 tcdoc_bridge_tab_id=convert.get('tcdoc_bridge_tab_id') or '',
                 tcdoc_bridge_days=days,tcdoc_bridge_accounts=list(accounts))
    return docs,selected,maps,prefs


def _profile(doc_key, sheet, pairs):
    # Use the established profile constants; this function has no config IO.
    from . import bridge
    names = {column['name'] for column in sheet['columns']}
    def required(fields):
        result = []
        for internal in fields:
            target = next((column for column,source in pairs.items() if source == internal),
                          '' if internal in pairs else internal)
            if target:
                result.append(target)
        return result
    tab = sheet['tab_id']
    if doc_key == bridge.SONG_DOC_KEY:
        if tab == bridge.FRAGMENT_TAB_ID:
            return 'fragments'
        for special,profile,fields in ((bridge.EVENT_TAB_ID,'events',bridge.EVENT_REQUIRED_COLUMNS),
                (bridge.MERCH_TAB_ID,'merch',bridge.MERCH_REQUIRED_COLUMNS),
                (bridge.LIVE_TAB_ID,'lives',bridge.LIVE_REQUIRED_COLUMNS)):
            if tab == special:
                return profile if all(name in names for name in required(fields)) else ''
        if tab == bridge.SONG_TAB_ID:
            fields = required(bridge.SONG_REQUIRED_COLUMNS)
            return 'songs' if fields and all(name in names for name in fields) else ''
    fields,links = required(bridge.REQUIRED_COLUMNS),required(bridge.LINK_COLUMNS)
    return 'posts' if fields and all(name in names for name in fields) and any(name in names for name in links) else ''


def _sheets(conn, keys, operation):
    from . import table_cache
    output,nodes,count,raw_bytes = {},[0],0,0
    for key in keys:
        operation.step()
        output[key] = []
        for row in table_cache._records(conn,'sheets',
                ('tab_id','tab_name','kind','cols_json','n_rows','skipped','fetched_at'),key,MAX_SHEETS,
                {'tab_id':256,'tab_name':2048,'kind':256,'cols_json':MAX_JSON_BYTES,'fetched_at':256},
                integer=('n_rows','skipped'),nullable=('tab_name','kind','fetched_at')):
            count += 1
            if count > MAX_SHEETS:
                _reject('resources')
            tab,name,kind,encoded,total,skipped,fetched = row
            raw_bytes += _access()._utf8_size(encoded,MAX_JSON_BYTES)
            if raw_bytes > MAX_RAW_BYTES:
                _reject('resources')
            if skipped not in (0,1):
                _reject()
            sheet = dict(tab_id=tab,tab_name=name or '',kind=kind or '',
                         columns=table_cache._preflight(encoded,nodes),n_rows=total,
                         skipped=bool(skipped),fetched_at=fetched or '')
            table_cache._sheet(sheet)
            output[key].append(sheet)
    return output


def local_view(options, *, settings):
    access = _access()
    access.require_local_worker()
    validate_options(options)
    operation = access.active_operation()
    from . import table_cache, table_scope
    try:
        docs,selected,maps,prefs = _configuration(settings,operation)
        path = access.current_root()/'tables.db'
        before = table_cache._files(path, allow_wal=True)
        sheets = {}
        if before[0] is not None and before[0][2]:
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.1)) as conn:
                conn.set_progress_handler(lambda:(operation.check(),0)[1],1000)
                if hasattr(conn,'setlimit'):
                    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,MAX_JSON_BYTES+65536)
                    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH,65536)
                for pragma in ('query_only=ON','trusted_schema=OFF','temp_store=MEMORY','busy_timeout=100'):
                    conn.execute('PRAGMA '+pragma)
                conn.execute('BEGIN')
                populated,_,_ = table_cache._schema(conn)
                if populated:
                    sheets = _sheets(conn,dict.fromkeys(doc['key'] for doc in docs),operation)
                operation.check()
        if not table_cache._same_database(before, table_cache._files(path, allow_wal=True)):
            _reject('changed')
        targets = []
        for doc in docs:
            operation.step()
            for sheet in sheets.get(doc['key'],[]):
                operation.step()
                if sheet['skipped'] or not table_scope.sync_allows(
                        doc['key'], sheet['tab_id'], sheet['tab_name'],
                        settings={'tcdoc_sync_tabs': selected}):
                    continue
                pairs = dict(maps.get('*') or {})
                pairs.update(maps.get(doc['key'].strip()+'|'+sheet['tab_id'].strip()) or {})
                profile = _profile(doc['key'],sheet,pairs)
                if not profile:
                    continue
                if len(targets) >= MAX_TARGETS:
                    _reject('resources')
                targets.append(dict(doc_key=doc['key'],doc_name=doc['name'],doc_url=doc['url'],
                    tab_id=sheet['tab_id'],tab_name=sheet['tab_name'],n_rows=sheet['n_rows'],
                    columns=sheet['columns'],profile=profile))
        # The stamp binds the exact configuration projection and all selected
        # document sheet metadata, including currently hidden sheets.
        stamp = _digest([docs,selected,maps,prefs,sheets],operation)
        value = dict(cache_stamp=stamp,targets=targets,preferences=prefs)
        validate_view(value,operation=operation)
        operation.check()
        return value
    except access.LocalAccessError:
        raise
    except (OSError,sqlite3.Error,ValueError,TypeError,KeyError,UnicodeError,OverflowError,RecursionError):
        operation.check()
        _reject('operation')


def read_targets(*,check=None,timeout=60.0):
    return _access().call('local_bridge_targets',{}, {},check=check,timeout=timeout)['result']

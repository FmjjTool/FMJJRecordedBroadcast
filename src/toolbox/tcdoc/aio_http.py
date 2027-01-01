"""Bounded, connection-reusing reads of one identity-bound AIO document.

This adapter owns no storage and never accepts a caller-selected URL, token,
pad or HTTP method.  The existing session owns authentication and its pool;
only fixed AIO reads and reachable Hina/table GETs are added here, outside
the shared sheet client's endpoint allowlist.
"""
from __future__ import annotations

import copy
import json
import re
from contextlib import ExitStack
from urllib.parse import urlencode

import httpx

from . import http_api as api
from . import pull_layers
from .browser_identity import current_scope, validate_document

_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_PATHS = {name: '/api/smartdoc/get/' + name
          for name in ('blocks', 'doc', 'pagechunk', 'records')}
_PATHS['embed_open'] = '/embed-block/data/open'
_PATHS['table_clientvar'] = '/dop-api/clientvar'
_PATHS['table_sheet'] = '/dop-api/get/sheet'
_GET_KINDS = frozenset(('embed_open', 'table_clientvar', 'table_sheet'))
_EMBED_KINDS = frozenset(('hina_mind_map', 'hina_flow_chart'))
_TABLES = frozenset(('block', 'collection', 'collectionview'))
MAX_PAGES = 2000
MAX_RECORDS = 50_000
MAX_CHILDREN = 20_000
MAX_CHUNKS = 2000
MAX_RESPONSE = 24 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024
MAX_EMBEDS = 200
MAX_EMBED_TEXT = 8 * 1024 * 1024
MAX_TABLES = 200
MAX_TABLE_ROWS = 50_000
MAX_TABLE_COLUMNS = 2000
MAX_TABLE_CHUNKS = 1000


class AioClient:
    """One frozen task, document binding and HTTP pool; no automatic retry."""
    pull_layer = pull_layers.HTTP

    def __init__(self, doc, check=None):
        pull_layers.require("aio_body.collect", pull_layers.HTTP)
        self._scope = current_scope()
        self._callback = check
        self._base = None
        self._closed = False
        self._pad = None
        self._pages = None
        self._page_ids = set()
        self._allowed_blocks = set()
        self._top_ids = ()
        self._top_records = {}
        self._embed_pages = {}
        self._embed_ids = set()
        self._embed_cache = {}
        self._host = None
        self._smartsheet_id = None
        self._table_pages = {}
        self._table_ids = set()
        self._table_targets = set()
        self._table_vars = {}
        self._table_ranges = {}
        self._table_cache = {}
        if check is not None and not callable(check):
            self._scope.stop()
        validate_document(doc)
        if (doc.get('kind') != 'aio' or doc.get('url', '').split('?', 1)[0].rstrip('/')
                != 'https://docs.qq.com/aio/' + doc.get('key', '')):
            self._scope.stop()
        self._doc = dict(doc)
        self.check()
        try:
            self._base = api._SessionClient()
            skeleton = api.doc_skeleton(self._base, self._doc, retries=1)
            self.check()
            domain, pad = skeleton.get('domain_id'), skeleton.get('pad_id')
            if (skeleton.get('doc_key') != self._doc['key']
                    or type(domain) is not str or not re.fullmatch(r'[0-9]{1,12}', domain)
                    or type(pad) is not str or not _ID.fullmatch(pad)):
                self._stop()
            self._pad = domain + '$' + pad
            # Official ScConfig maps padId to docInfo.padInfo.padId and
            # separately constructs globalPadId as domainId + '$' + padId;
            # the embedded SDK's getHostPadId uses the former.
            self._host = pad
            self._token = api.session.parse_cookie_string(self._scope._identity).get('TOK', '')
            self.check()
        except BaseException:
            self.close()
            raise

    def _stop(self, error=api.SessionStopped):
        self._scope.stop(error)

    def check(self):
        if current_scope() is not self._scope or self._closed:
            self._scope.stop()
        self._scope.check()
        if self._base is not None:
            self._base.check()
        if self._callback is not None:
            self._callback()
        self._scope.check()

    def close(self):
        if not self._closed:
            self._closed = True
            if self._base is not None:
                self._base.close()

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.check()
        finally:
            self.close()

    @property
    def top_page_ids(self):
        self.check()
        return self._top_ids

    def _id(self, value):
        if type(value) is not str or not _ID.fullmatch(value):
            self._stop()
        return value

    def _ids(self, values, maximum=MAX_CHILDREN):
        if type(values) is not list or len(values) > maximum:
            self._stop()
        result = [self._id(value) for value in values]
        if len(set(result)) != len(result):
            self._stop()
        return result

    def _cursor(self, value):
        if value is None or value == []:
            return None
        if (type(value) is not list or len(value) != 1
                or type(value[0]) is not dict or set(value[0]) != {'id', 'table'}
                or value[0]['table'] != 'block'):
            self._stop()
        self._id(value[0]['id'])
        return value

    def _validate_payload(self, kind, value):
        if type(kind) is not str or kind not in _PATHS or type(value) is not dict:
            self._stop()
        if kind == 'table_clientvar':
            if (set(value) != {'id', 'room', 'hostId'}
                    or type(value.get('id')) is not str or value['id'] not in self._table_ids
                    or type(value.get('room')) is not int or value['room'] != 1
                    or type(value.get('hostId')) is not str or value['hostId'] != self._host):
                self._stop()
            return
        if kind == 'table_sheet':
            keys = {'padId', 'subId', 'startrow', 'endrow', 'outformat', 'normal', 'nowb',
                    'needSheetState', 'rev', 'enableSmartsheetSplit', 'hostId'}
            if (set(value) != keys or type(value.get('padId')) is not str
                    or type(value.get('subId')) is not str
                    or type(value.get('rev')) is not int
                    or type(value.get('hostId')) is not str or value['hostId'] != self._host
                    or any(type(value.get(key)) is not int or value[key] != 1 for key in
                           ('outformat', 'normal', 'nowb', 'needSheetState', 'enableSmartsheetSplit'))
                    or type(value.get('startrow')) is not int
                    or type(value.get('endrow')) is not int
                    or not 0 <= value['startrow'] <= value['endrow'] < MAX_TABLE_ROWS
                    or self._table_ranges.get((value['padId'], value['subId'], value['rev']))
                       != (value['startrow'], value['endrow'])):
                self._stop()
            return
        if type(value.get('padId')) is not str or value['padId'] != self._pad:
            self._stop()
        if kind == 'embed_open':
            if (set(value) != {'id', 'padId'} or type(value.get('id')) is not str
                    or value['id'] not in self._embed_ids):
                self._stop()
        elif kind == 'blocks':
            if (set(value) != {'padId', 'blockTypes'}
                    or value['blockTypes'] != ['page', 'smartsheet_page']):
                self._stop()
        elif kind == 'doc':
            page_id = value.get('pageId')
            if (set(value) != {'padId', 'pageId', 'chunked'}
                    or type(page_id) is not str
                    or (page_id != '' and page_id not in self._page_ids)
                    or type(value['chunked']) is not int or value['chunked'] != 1):
                self._stop()
        elif kind == 'pagechunk':
            if (set(value) != {'padId', 'pageId', 'cursor', 'limit', 'chunkNumber', 'chunked'}
                    or type(value.get('pageId')) is not str
                    or value['pageId'] not in self._page_ids
                    or type(value['chunkNumber']) is not int
                    or not 0 <= value['chunkNumber'] <= MAX_CHUNKS
                    or type(value['chunked']) is not int or value['chunked'] != 1
                    or type(value['limit']) is not int):
                self._stop()
            cursor = self._cursor(value['cursor'])
            if ((cursor is None and (value['cursor'] is not None or value['limit'] != 100
                                     or value['chunkNumber'] != 0))
                    or (cursor is not None and (value['limit'] != 300 or value['chunkNumber'] < 1))):
                self._stop()
        else:
            requests = value.get('requests')
            if (set(value) != {'padId', 'requests'} or type(requests) is not list
                    or not 1 <= len(requests) <= 200):
                self._stop()
            ids = set()
            for item in requests:
                if (type(item) is not dict or set(item) != {'pointer', 'version'}
                        or type(item['version']) is not int or item['version'] != 0
                        or type(item['pointer']) is not dict
                        or set(item['pointer']) != {'table', 'id'}):
                    self._stop()
                pointer = item['pointer']
                if (pointer['table'] != 'block' or type(pointer['id']) is not str
                        or pointer['id'] not in self._allowed_blocks or pointer['id'] in ids):
                    self._stop()
                ids.add(pointer['id'])

    def _request(self, kind, payload):
        self.check()
        self._validate_payload(kind, payload)
        embed = kind == 'embed_open'
        get = kind in _GET_KINDS
        body = None if get else json.dumps(payload, separators=(',', ':'), ensure_ascii=True,
                                            allow_nan=False).encode('ascii')
        if body is not None and len(body) > (64 * 1024 if kind == 'records' else 4096):
            self._stop()
        base = self._base
        if base._requests >= api.MAX_REQUESTS:
            self._stop()
        base._requests += 1
        query = {**payload, 'xsrf': self._token} if get else {'xsrf': self._token}
        url = 'https://docs.qq.com' + _PATHS[kind] + '?' + urlencode(query)
        headers = {'accept': 'application/json', 'content-type': 'application/json',
                   'accept-encoding': 'identity', 'referer': 'https://docs.qq.com/',
                   'origin': 'https://docs.qq.com', 'cookie': base._cookie}
        raw = bytearray()
        try:
            base._http.cookies.clear()
            with ExitStack() as response_scope:
                with self._scope.effect():
                    self.check()
                    self._scope.reserve_request()
                    seconds = min(15.0, self._scope.remaining())
                    response = response_scope.enter_context(base._http.stream(
                        'GET' if get else 'POST', url, headers=headers, content=body,
                        follow_redirects=False,
                        timeout=httpx.Timeout(seconds, connect=min(10.0, seconds))))
                self.check()
                status = response.status_code
                if status == 401:
                    self._stop(api.LoginRejected)
                if status == 403:
                    self._stop(api.AccessDenied)
                if not 200 <= status < 300 or status == 206:
                    self._stop()
                raw_headers = list(response.headers.multi_items())
                if (len(raw_headers) > 256
                        or sum(len(k) + len(v) for k, v in raw_headers) > 64 * 1024):
                    self._stop()
                mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                encoding = response.headers.get('content-encoding', 'identity').strip().lower()
                if mime not in api._JSON_TYPES or encoding not in ('', 'identity'):
                    self._stop()
                length = response.headers.get('content-length')
                if length is not None and (not length.isascii() or not length.isdecimal()
                        or len(length) > 12 or int(length) > MAX_RESPONSE
                        or int(length) > MAX_TOTAL - base._bytes):
                    self._stop()
                for chunk in response.iter_raw(64 * 1024):
                    self.check()
                    if (type(chunk) is not bytes or len(raw) + len(chunk) > MAX_RESPONSE
                            or base._bytes + len(chunk) > MAX_TOTAL):
                        self._stop()
                    self._scope.consume_bytes(len(chunk))
                    base._bytes += len(chunk)
                    raw.extend(chunk)
                self.check()
                if length is not None and len(raw) != int(length):
                    self._stop()
        except httpx.HTTPError:
            self._stop()
        finally:
            base._http.cookies.clear()
        self.check()
        self._scope.consume_decoded_bytes(len(raw))
        try:
            decoded = api._load_json(bytes(raw).decode('utf-8-sig'), check=self.check)
        except (ValueError, UnicodeError, RecursionError):
            self._stop()
        self._scope._accept_api_response(decoded)
        if embed:
            code = decoded.get('retCode')
            if type(code) is int and code == 12100:
                self._stop(api.LoginRejected)
            data = decoded.get('data')
            if (type(code) is not int or code != 0 or type(data) is not dict
                    or type(data.get('head')) is not int
                    or not 0 <= data['head'] <= 2 ** 53 - 1
                    or type(data.get('text')) is not str
                    or len(data['text']) > MAX_EMBED_TEXT
                    or (data['head'] != 0 and not data['text'])):
                self._stop()
            try:
                text_bytes = len(data['text'].encode('utf-8'))
            except UnicodeError:
                self._stop()
            if text_bytes > MAX_EMBED_TEXT:
                self._stop()
            self.check()
            return {'version': data['head'], 'content': data['text']}
        if kind in ('table_clientvar', 'table_sheet'):
            key = 'result' if kind == 'table_clientvar' else 'data'
            if (type(decoded.get('retcode')) is not int or decoded['retcode'] != 0
                    or type(decoded.get(key)) is not dict):
                self._stop()
            self.check()
            return decoded[key]
        if (type(decoded.get('retcode')) is not int or decoded['retcode'] != 0
                or type(decoded.get('result')) is not (list if kind == 'blocks' else dict)):
            self._stop()
        self.check()
        return decoded['result']

    def _parent(self, value):
        table, parent = value.get('parentTable'), value.get('parentId')
        if (type(parent) is not str
                or (parent != self._pad if table == 'space' else
                    table not in ('block', 'collection') or not _ID.fullmatch(parent))):
            self._stop()
        return parent, table

    def _title(self, props):
        title = props.get('title', []) if type(props) is dict else []
        if type(title) is list and len(title) <= 512:
            if any(type(part) is not list or not part or type(part[0]) is not str for part in title):
                self._stop()
            title = ''.join(part[0] for part in title)
        if (type(title) is not str or len(title) > 512
                or any(ord(char) < 32 or ord(char) == 127 for char in title)):
            self._stop()
        return title

    def _merge(self, target, source):
        if type(source) is not dict or set(source) - _TABLES:
            self._stop()
        changed = 0
        for table, rows in source.items():
            if type(rows) is not dict or len(rows) > MAX_RECORDS:
                self._stop()
            output = target.setdefault(table, {})
            for key, wrapper in rows.items():
                self.check()
                self._id(key)
                if type(wrapper) is not dict or type(wrapper.get('value')) is not dict:
                    self._stop()
                value = wrapper['value']
                version = value.get('version')
                if (value.get('id') != key or type(value.get('spaceId')) is not str
                        or value['spaceId'] != self._pad or type(version) is not int
                        or not 0 <= version <= 2 ** 53 - 1
                        or ('enabled' in value and type(value['enabled']) is not bool)):
                    self._stop()
                if 'parentId' in value or 'parentTable' in value:
                    self._parent(value)
                if 'children' in value:
                    self._allowed_blocks.update(self._ids(value['children']))
                if len(self._allowed_blocks) > MAX_RECORDS:
                    self._stop()
                previous = output.get(key)
                if previous is None or version >= previous['value']['version']:
                    if previous != wrapper:
                        changed += 1
                    output[key] = wrapper
        if sum(len(rows) for rows in target.values()) > MAX_RECORDS:
            self._stop()
        return changed

    def _document(self, page_id):
        result = self._request('doc', {'padId': self._pad, 'pageId': page_id, 'chunked': 1})
        current = result.get('curPageId')
        if (result.get('padId') != self._pad or type(result.get('model')) is not int
                or result['model'] != 1 or type(current) is not str
                or (current != page_id if page_id else current not in self._page_ids)):
            self._stop()
        self._cursor(result.get('cursor'))
        return result

    def directory(self):
        self.check()
        if self._pages is not None:
            return copy.deepcopy(self._pages)
        rows = self._request('blocks', {'padId': self._pad,
                                       'blockTypes': ['page', 'smartsheet_page']})
        if len(rows) > MAX_PAGES:
            self._stop()
        pages, seen = [], set()
        for row in rows:
            self.check()
            if (type(row) is not dict or type(row.get('id')) is not str
                    or not _ID.fullmatch(row['id']) or row['id'] in seen
                    or row.get('type') not in ('page', 'smartsheet_page')
                    or type(row.get('enabled')) is not bool
                    or type(row.get('spaceId')) is not str or row['spaceId'] != self._pad):
                self._stop()
            seen.add(row['id'])
            parent, table = self._parent(row)
            children = self._ids(row.get('children', []))
            title = self._title(row.get('props'))
            if row['enabled']:
                pages.append({'id': row['id'], 'title': title, 'parent_id': parent,
                              'parent_table': table, 'children': children})
        self._page_ids = {page['id'] for page in pages}
        self._allowed_blocks.update(self._page_ids)
        if pages:
            initial = self._document('')
            space = initial.get('space')
            if type(space) is not dict or space.get('id') != self._pad:
                self._stop()
            if space.get('smartsheetId') is not None:
                self._smartsheet_id = self._id(space['smartsheetId'])
            top = self._ids(space.get('pages'), MAX_PAGES)
            if set(top) - self._page_ids:
                self._stop()
            self._top_ids = tuple(top)
            top_pages = initial.get('topPages')
            if type(top_pages) is not dict:
                self._stop()
            self._merge(self._top_records, top_pages.get('records'))
        self._pages = pages
        self.check()
        return copy.deepcopy(pages)

    def _chunk(self, page_id, cursor, number):
        result = self._request('pagechunk', {'padId': self._pad, 'pageId': page_id,
            'cursor': cursor, 'limit': 100 if cursor is None else 300,
            'chunkNumber': number, 'chunked': 1})
        if (('padId' in result and result['padId'] != self._pad)
                or ('curPageId' in result and result['curPageId'] != page_id)):
            self._stop()
        return result

    def _missing(self, records, page_id):
        blocks = records.get('block', {})
        stack, visited, missing = [page_id], set(), []
        while stack:
            self.check()
            block_id = stack.pop()
            if block_id in visited:
                continue
            visited.add(block_id)
            if len(visited) > MAX_RECORDS:
                self._stop()
            wrapper = blocks.get(block_id)
            if wrapper is None:
                missing.append(block_id)
                continue
            value = wrapper['value']
            if value.get('enabled') is False:
                continue
            if block_id != page_id and value.get('type') in ('page', 'smartsheet_page'):
                continue
            stack.extend(reversed(value.get('children', [])))
        return missing

    def _fetch_records(self, ids):
        return self._request('records', {'padId': self._pad, 'requests': [
            {'pointer': {'table': 'block', 'id': block_id}, 'version': 0}
            for block_id in ids]})

    def _complete_chunks(self, records, page_id, cursor, number=1):
        seen, fresh = set(), set()
        while cursor is not None:
            marker = cursor[0]['id']
            if marker in seen or number > MAX_CHUNKS:
                self._stop()
            seen.add(marker)
            chunk = self._chunk(page_id, cursor, number)
            changed = self._merge(records, chunk.get('records'))
            fresh.update(chunk['records'].get('block', {}))
            cursor = self._cursor(chunk.get('cursor'))
            if cursor is not None and not changed:
                self._stop()
            number += 1
        return fresh

    def read_page(self, page_id):
        self.check()
        if self._pages is None or type(page_id) is not str or page_id not in self._page_ids:
            self._stop()
        self._embed_pages.pop(page_id, None)
        self._table_pages.pop(page_id, None)
        result = self._document(page_id)
        current = result.get('curPageData')
        if type(current) is not dict:
            self._stop()
        records = {}
        self._merge(records, self._top_records)
        top = result.get('topPages')
        if top is not None:
            if type(top) is not dict:
                self._stop()
            self._merge(records, top.get('records'))
        self._merge(records, current.get('records'))
        fresh = set(current['records'].get('block', {}))
        fresh.update(self._complete_chunks(records, page_id, self._cursor(result.get('cursor'))))
        root = records.get('block', {}).get(page_id, {}).get('value', {})
        if page_id not in fresh or not root or 'children' not in root:
            chunk = self._chunk(page_id, None, 0)
            self._merge(records, chunk.get('records'))
            self._complete_chunks(records, page_id, self._cursor(chunk.get('cursor')))
            refreshed = self._fetch_records([page_id]).get('records')
            self._merge(records, refreshed)
            if page_id not in refreshed.get('block', {}):
                self._stop()
        attempted = set()
        while True:
            missing = self._missing(records, page_id)
            if not missing:
                break
            if set(missing) & attempted:
                self._stop()
            for start in range(0, len(missing), 200):
                batch = missing[start:start + 200]
                attempted.update(batch)
                self._merge(records, self._fetch_records(batch).get('records'))
        root = records.get('block', {}).get(page_id, {}).get('value')
        if (type(root) is not dict or root.get('enabled') is not True
                or root.get('type') not in ('page', 'smartsheet_page')):
            self._stop()
        self._register_embeds(page_id, records)
        self.check()
        return records

    def _register_embeds(self, page_id, records):
        """Freeze only enabled blocks reachable inside this completed page."""
        blocks = records.get('block', {})
        stack, visited, targets, tables = [(page_id, None, 0)], set(), [], []
        while stack:
            self.check()
            key, parent, depth = stack.pop()
            if key in visited or len(visited) >= MAX_RECORDS or depth > 128:
                self._stop()
            visited.add(key)
            value = blocks.get(key, {}).get('value')
            if (type(value) is not dict or value.get('enabled') is not True
                    or value.get('spaceId') != self._pad or value.get('id') != key
                    or type(value.get('type')) is not str
                    or type(value.get('props')) is not dict
                    or (parent is not None and (value.get('parentId') != parent
                                               or value.get('parentTable') != 'block'))):
                self._stop()
            kind = value['type']
            if key != page_id and kind in ('page', 'smartsheet_page'):
                continue
            if kind in _EMBED_KINDS:
                embed_id = self._id(value['props'].get('hinaId'))
                if len(targets) >= MAX_EMBEDS:
                    self._stop()
                targets.append((key, kind, embed_id))
            if kind == 'smartsheet':
                secret_id = self._id(value['props'].get('secretId'))
                table_id = self._id(value['props'].get('tableId'))
                if secret_id != self._smartsheet_id or len(tables) >= MAX_TABLES:
                    self._stop()
                tables.append((key, secret_id, table_id))
            children = self._ids(value.get('children', []))
            stack.extend((child, key, depth + 1) for child in reversed(children))
        self._embed_ids.update(target[2] for target in targets)
        if len(self._embed_ids) > MAX_RECORDS:
            self._stop()
        self._embed_pages[page_id] = tuple(targets)
        self._table_ids.update(target[1] for target in tables)
        self._table_targets.update((target[1], target[2]) for target in tables)
        if len(self._table_ids) > MAX_TABLES:
            self._stop()
        if len(self._table_targets) > MAX_TABLES:
            self._stop()
        self._table_pages[page_id] = tuple(tables)

    def read_embeds(self, page_id):
        """Read this page's bound mind/flow content; callers supply no raw IDs."""
        self.check()
        if type(page_id) is not str or page_id not in self._embed_pages:
            self._stop()
        result = {}
        for block_id, kind, embed_id in self._embed_pages[page_id]:
            self.check()
            cache_key = (kind, embed_id)
            cached = self._embed_cache.get(cache_key)
            if cached is None:
                if len(self._embed_cache) >= MAX_EMBEDS:
                    self._stop()
                data = self._request('embed_open', {'id': embed_id, 'padId': self._pad})
                self.check()
                cached = {'kind': kind, 'id': embed_id, **data}
                self._embed_cache[cache_key] = cached
            result[block_id] = dict(cached)
        self.check()
        return result

    def _table_clientvar(self, secret_id, table_id):
        """Bind a reachable table to its own header, pad and base revision."""
        self.check()
        if (type(secret_id) is not str or type(table_id) is not str
                or (secret_id, table_id) not in self._table_targets):
            self._stop()
        cached = self._table_vars.get(secret_id)
        if cached is None:
            result = self._request('table_clientvar',
                {'id': secret_id, 'room': 1, 'hostId': self._host})
            variables = result.get('clientVars')
            if type(variables) is not dict:
                self._stop()
            pad = variables.get('globalPadId')
            collab = variables.get('collab_client_vars')
            if (type(pad) is not str
                    or not re.fullmatch(r'[0-9]{1,12}\$[A-Za-z0-9_-]{1,256}', pad)
                    or type(collab) is not dict or type(collab.get('rev')) is not int
                    or not 0 <= collab['rev'] <= 2 ** 53 - 1):
                self._stop()
            header = collab.get('header')
            if (type(header) is not list or not 1 <= len(header) <= 2000
                    or type(header[0]) is not dict or header[0].get('type') != 'ms'
                    or type(header[0].get('d')) is not list
                    or not 1 <= len(header[0]['d']) <= MAX_TABLES):
                self._stop()
            table_ids = set()
            seen = set()
            for entry in header[0]['d']:
                self.check()
                if type(entry) is not dict:
                    self._stop()
                key = self._id(entry.get('id'))
                if (key in seen or type(entry.get('attribute')) is not int
                        or not 0 <= entry['attribute'] <= 2 ** 31 - 1
                        or type(entry.get('hidden')) is not bool
                        or type(entry.get('type')) is not str):
                    self._stop()
                seen.add(key)
                if (entry['attribute'] != 1 and not entry['hidden']
                        and entry['type'] == 'smartsheet'):
                    table_ids.add(key)
            cached = (pad, collab['rev'], frozenset(table_ids))
            self._table_vars[secret_id] = cached
        if table_id not in cached[2]:
            self._stop()
        return cached[0], cached[1]

    def _table_chunk(self, pad, table_id, revision, start, end):
        self.check()
        if (type(pad) is not str or type(table_id) is not str or type(revision) is not int
                or not any((secret_id, table_id) in self._table_targets
                           and binding[0] == pad and binding[1] == revision
                           and table_id in binding[2]
                           for secret_id, binding in self._table_vars.items())):
            self._stop()
        self._table_ranges[(pad, table_id, revision)] = (start, end)
        try:
            return self._request('table_sheet', {'padId': pad, 'subId': table_id,
                'startrow': start, 'endrow': end, 'outformat': 1, 'normal': 1, 'nowb': 1,
                'needSheetState': 1, 'rev': revision, 'enableSmartsheetSplit': 1,
                'hostId': self._host})
        finally:
            self._table_ranges.pop((pad, table_id, revision), None)

    def read_tables(self, page_id):
        """Return bound raw sheet chunks; mutation decoding belongs to the parser."""
        self.check()
        if type(page_id) is not str or page_id not in self._table_pages:
            self._stop()
        result = {}
        for block_id, secret_id, table_id in self._table_pages[page_id]:
            self.check()
            cache_key = (secret_id, table_id)
            cached = self._table_cache.get(cache_key)
            if cached is None:
                if len(self._table_cache) >= MAX_TABLES:
                    self._stop()
                pad, revision = self._table_clientvar(secret_id, table_id)
                start, chunks, dimensions = 0, [], None
                while True:
                    self.check()
                    if len(chunks) >= MAX_TABLE_CHUNKS:
                        self._stop()
                    end = min(start + 60, MAX_TABLE_ROWS - 1)
                    data = self._table_chunk(pad, table_id, revision, start, end)
                    # The chunk envelope is validated here; its mutation model
                    # remains opaque until the dedicated pure parser accepts it.
                    if (type(data.get('sheetId')) is not str or data['sheetId'] != table_id
                            or 'globalPadId' in data and (type(data['globalPadId']) is not str
                                                        or data['globalPadId'] != pad)
                            or 'padSubId' in data and (type(data['padSubId']) is not str
                                                     or data['padSubId'] != table_id)
                            or type(data.get('startrow')) is not int or data['startrow'] != start
                            or type(data.get('endrow')) is not int
                            or data['endrow'] != end and not (start == 0 and data['endrow'] == -1)
                            or type(data.get('rev')) is not int or data['rev'] != revision):
                        self._stop()
                    attributed = data.get('initialAttributedText')
                    text = attributed.get('text') if type(attributed) is dict else None
                    if (type(text) is not list or not 1 <= len(text) <= MAX_RECORDS
                            or any(type(item) is not dict for item in text)):
                        self._stop()
                    rows, columns = text[0].get('max_row'), text[0].get('max_col')
                    if (type(rows) is not int or not 0 <= rows <= MAX_TABLE_ROWS
                            or type(columns) is not int or not 0 <= columns <= MAX_TABLE_COLUMNS
                            or dimensions is not None and dimensions != (rows, columns)):
                        self._stop()
                    covered_end = rows - 1 if data['endrow'] == -1 else min(rows - 1, end)
                    if (('start_row_index' in text[0]
                            and (type(text[0]['start_row_index']) is not int
                                 or text[0]['start_row_index'] != start))
                            or ('end_row_index' in text[0]
                                and (type(text[0]['end_row_index']) is not int
                                     or text[0]['end_row_index'] != covered_end))):
                        self._stop()
                    dimensions = (rows, columns)
                    chunks.append(data)
                    if data['endrow'] == -1 or rows <= end + 1:
                        break
                    start = end + 1
                    if start >= MAX_TABLE_ROWS:
                        self._stop()
                cached = {'kind': 'smartsheet', 'id': secret_id, 'table_id': table_id,
                          'version': revision, 'chunks': chunks}
                self._table_cache[cache_key] = cached
            result[block_id] = copy.deepcopy(cached)
        self.check()
        return result

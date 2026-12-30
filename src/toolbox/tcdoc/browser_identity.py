"""一次浏览器采集的身份与预请求边界；不保存浏览器或账户状态。"""

from __future__ import annotations

import re
import json
import time
from contextlib import ExitStack
from functools import wraps
from urllib.parse import parse_qsl, urlencode, urlsplit
from weakref import WeakKeyDictionary

from . import session
from .http_api import (SessionStopped, IdentityChanged, _JOB_IDENTITY, _JSON_TYPES,
                       _SELF_PATH, _READ_ENDPOINTS, _client, _load_json,
                       _validate_self_target,
                       doc_skeleton, job_identity_scope)
from .tables import strip_jsonp

MAX_BROWSER_REQUESTS = 4096
MAX_BROWSER_SECONDS = 900
MAX_BROWSER_URL = 128 * 1024
MAX_BROWSER_POST = 1024 * 1024
MAX_BROWSER_RESPONSE = 24 * 1024 * 1024
MAX_BROWSER_TOTAL = 256 * 1024 * 1024
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_ASSET_HOSTS = ("qpic.cn", "gtimg.com")
_DOC_IMAGE_HOST = re.compile(r"docimg[0-9]{1,3}\.docs\.qq\.com\Z")
_DOC_IMAGE_PATH = re.compile(r"/image/[A-Za-z0-9_-]{1,256}\.(?:png|jpe?g|gif|webp|bmp|avif|ico)\Z", re.I)
_READ_POSTS = frozenset({
    "/api/permission/collaboration/get_count", "/api/collaboratorsearch/list",
})
_READ_GETS = frozenset({
    "/dop-api/opendoc", "/cgi-bin/online_docs/browser_list",
    "/dop-api/get/history", "/cgi-bin/online_docs/user_info", "/favicon.ico",
})
_AIO_DOC_READ = '/api/smartdoc/get/doc'
_AIO_PAGE_READ = '/api/smartdoc/get/pagechunk'
_AIO_RECORD_READ = '/api/smartdoc/get/records'
_AIO_DIRECTORY_READ = '/api/smartdoc/get/blocks'
_AIO_READS = frozenset({_AIO_DOC_READ, _AIO_PAGE_READ, _AIO_RECORD_READ})
_AIO_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_AIO_POST_LIMIT = 4096
_DOCUMENT_PATH = re.compile(r"/(?:aio|doc|sheet|smartsheet|slide|form|pdf|mind)/[A-Za-z0-9_-]{1,256}/?\Z")
_STATIC_PATH = re.compile(r"/[A-Za-z0-9_./@-]+\.(?:js|css|json|map|woff2?|ttf|otf|png|jpe?g|gif|webp|ico|svg|avif)\Z", re.I)
_BOUND_CONTEXTS = WeakKeyDictionary()
_DIAGNOSTICS = frozenset({
    'blocked-target', 'blocked-method', 'blocked-path', 'blocked-websocket',
    'blocked-self-target', 'blocked-aio-target', 'discarded-response-cookies', 'failed-event',
    'failed-request', 'failed-headers', 'failed-abort',
    'failed-preflight', 'failed-transport', 'failed-response-status',
    'failed-response-headers', 'failed-response-encoding', 'failed-response-size',
    'failed-response-body', 'failed-response-api', 'failed-publish',
    'failed-response', 'failed-websocket',
})


class _BlockedRequest(Exception):
    """An unapproved page request is never sent; it grants no task authority."""

    def __init__(self, reason):
        self.reason = reason


class _RequestBoundary:
    """Each route callback owns its stage across nested browser events."""

    def __init__(self):
        self.stage = 'event'


def current_scope():
    scope = _JOB_IDENTITY.get()
    if scope is None:
        raise SessionStopped("采集任务安全校验失败，已停止") from None
    scope.check()
    return scope


def check_active() -> None:
    """纯本地调用无身份依赖；在采集内则必须遵守已固定的任务身份。"""
    scope = _JOB_IDENTITY.get()
    if scope is not None:
        scope.check()


def browser_step(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        check_active()
        try:
            result = func(*args, **kwargs)
        except SessionStopped as exc:
            scope = _JOB_IDENTITY.get()
            if scope is not None:
                scope.stop(type(exc))
            raise
        except Exception:
            check_active()
            raise
        check_active()
        return result
    return guarded


def browser_task(func=None, *, safe_errors=()):
    def decorate(target):
        @wraps(target)
        def guarded(*args, **kwargs):
            with job_identity_scope():
                try:
                    return target(*args, **kwargs)
                except SessionStopped:
                    raise
                except Exception as exc:
                    # 已声明安全的失败必须先原样抛出：任务范围内的协议/预算
                    # 拒绝已令 scope 失效，先做 check_active 会把真实原因改成
                    # 通用的「安全校验失败」，界面与日志都无法定位。
                    if isinstance(exc, safe_errors):
                        raise
                    check_active()
                    raise RuntimeError("文档读取失败，请稍后重试") from None
        return guarded
    return decorate(func) if func is not None else decorate


def browser_url(value: str, *, document=False):
    if (type(value) is not str or not value or len(value) > MAX_BROWSER_URL
            or "\\" in value or "#" in value
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)):
        raise ValueError
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443)
            or len(host) > 253 or not host.isascii()
            or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
            or not (host == "docs.qq.com" or (not document and (any(
                host == base or host.endswith("." + base) for base in _ASSET_HOSTS)
                or (_DOC_IMAGE_HOST.fullmatch(host) and _DOC_IMAGE_PATH.fullmatch(parsed.path)))))):
        raise ValueError
    return parsed


def validate_document(doc) -> None:
    scope = current_scope()
    try:
        if type(doc) is not dict:
            raise ValueError
        parsed = browser_url(doc.get("url"), document=True)
        if not _DOCUMENT_PATH.fullmatch(parsed.path):
            raise ValueError
        for name, limit in (("key", 256), ("name", 512), ("kind", 32)):
            value = doc.get(name, "")
            if type(value) is not str or len(value) > limit or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in value):
                raise ValueError
    except Exception:
        scope.stop()


class BrowserIdentityGuard:
    """拦截整个新context的HTTP；SW/WS拒绝，不依赖可被绕过的request事件。"""

    def __init__(self, scope, *, body_doc=None):
        if scope is not current_scope():
            current_scope().stop()
        self.scope = scope
        self._started = time.monotonic()
        self._requests = 0
        self._received = 0
        self._jar = session.parse_cookie_string(scope._identity)
        self._preflight_done = False
        self._diagnosed = set()
        self._failure_reported = False
        self._aio_pad_id = None
        self._aio_page_ids = set()
        self._aio_loaded_pages = {}
        if body_doc is not None:
            if type(body_doc) is not dict:
                self.scope.stop()
            body_doc = dict(body_doc)
            validate_document(body_doc)
            target = browser_url(body_doc['url'], document=True)
            if (body_doc.get('kind') == 'aio' and target.path.rstrip('/')
                    == '/aio/' + body_doc.get('key', '')):
                # Bind the selected document using the existing authenticated
                # read adapter, never a padId chosen by a page request.
                with _client() as client:
                    skeleton = doc_skeleton(client, dict(body_doc), retries=1)
                domain, pad = skeleton.get('domain_id'), skeleton.get('pad_id')
                if (skeleton.get('doc_key') != body_doc['key']
                        or type(domain) is not str or not re.fullmatch(r'[0-9]{1,12}', domain)
                        or type(pad) is not str or not _AIO_ID.fullmatch(pad)):
                    self.scope.stop()
                self._aio_pad_id = domain + '$' + pad
        self.check()

    def _aio_read_body(self, request, parsed, method):
        """Validate each read contract against the selected document binding."""
        try:
            if self._aio_pad_id is None or method != 'POST':
                raise ValueError
            if len(parsed.query) > 1024:
                raise ValueError
            query = parse_qsl(parsed.query, keep_blank_values=True,
                              strict_parsing=True, max_num_fields=4)
            token = self._jar.get('TOK', '')
            single = (len(query) == 1 and query[0][0] == 'xsrf'
                      and (query[0][1] == '' or _AIO_ID.fullmatch(query[0][1])))
            # The current web runtime adds a blank user field and the same
            # frozen token two or three times. Accept only these verified shapes; the entire
            # query is discarded and rebuilt before the request is sent.
            official = (bool(_AIO_ID.fullmatch(token)) and parsed.query in (
                'u=' + ('&xsrf=' + token) * 2,
                'u=' + ('&xsrf=' + token) * 3))
            if not (single or official):
                raise ValueError
            body = request.post_data_buffer
            limit = 64 * 1024 if parsed.path == _AIO_RECORD_READ else _AIO_POST_LIMIT
            if type(body) is not bytes or len(body) > limit:
                raise ValueError
            value = _load_json(body.decode('utf-8'), check=self.check)
            if (type(value) is not dict or type(value.get('padId')) is not str
                    or value['padId'] != self._aio_pad_id):
                raise ValueError
            if parsed.path == _AIO_DOC_READ:
                if (set(value) != {'padId', 'pageId', 'chunked'}
                        or type(value['pageId']) is not str
                        or (value['pageId'] != '' and not _AIO_ID.fullmatch(value['pageId']))
                        or type(value['chunked']) is not int or value['chunked'] != 1):
                    raise ValueError
            elif parsed.path == _AIO_PAGE_READ:
                if (set(value) != {'padId', 'pageId', 'cursor', 'limit', 'chunkNumber', 'chunked'}
                        or type(value['pageId']) is not str or not _AIO_ID.fullmatch(value['pageId'])
                        or type(value['limit']) is not int
                        or type(value['chunkNumber']) is not int or not 0 <= value['chunkNumber'] <= 2000
                        or type(value['chunked']) is not int or value['chunked'] != 1):
                    raise ValueError
                cursor = value['cursor']
                if cursor is None:
                    if value['limit'] != 100:
                        raise ValueError
                elif (type(cursor) is not list or len(cursor) != 1
                        or type(cursor[0]) is not dict or set(cursor[0]) != {'id', 'table'}
                        or cursor[0]['table'] != 'block' or type(cursor[0]['id']) is not str
                        or not _AIO_ID.fullmatch(cursor[0]['id'])
                        or value['limit'] != 300 or value['chunkNumber'] < 1):
                    raise ValueError
            elif parsed.path == _AIO_RECORD_READ:
                if set(value) != {'padId', 'requests'}:
                    raise ValueError
                requests = value['requests']
                if type(requests) is not list or not 1 <= len(requests) <= 200:
                    raise ValueError
                ids = set()
                for item in requests:
                    if (type(item) is not dict or set(item) != {'pointer', 'version'}
                            or type(item['version']) is not int or item['version'] != 0
                            or type(item['pointer']) is not dict
                            or set(item['pointer']) != {'table', 'id'}):
                        raise ValueError
                    pointer = item['pointer']
                    if (pointer['table'] != 'block' or type(pointer['id']) is not str
                            or not _AIO_ID.fullmatch(pointer['id']) or pointer['id'] in ids):
                        raise ValueError
                    ids.add(pointer['id'])
            else:
                raise ValueError
            return body
        except (ValueError, UnicodeError, RecursionError):
            raise _BlockedRequest('aio-target') from None

    def read_aio_page_directory(self):
        """读取绑定文档的页面清单；页面脚本不能选择目标或复用此权限。"""
        from types import SimpleNamespace
        if current_scope() is not self.scope or self._aio_pad_id is None:
            current_scope().stop()
        self._event()
        request = SimpleNamespace(
            url='https://docs.qq.com' + _AIO_DIRECTORY_READ,
            post_data_buffer=json.dumps({'padId':self._aio_pad_id,
                'blockTypes':['page','smartsheet_page']}, separators=(',',':')).encode('utf-8'))
        try:
            result = self._transfer(None, request, urlsplit(request.url), 'POST',
                {'content-type':'application/json','accept':'application/json',
                 'origin':'https://docs.qq.com'}, _RequestBoundary(), body=request.post_data_buffer)
            self._aio_page_ids = {row['id'] for row in result}
            return result
        except SessionStopped:
            raise
        except Exception:
            self.scope.stop()

    def _aio_directory(self, decoded):
        rows = decoded.get('result')
        if type(rows) is not list or len(rows) > 2000:
            self.scope.stop()
        seen, result = set(), []
        for row in rows:
            self.check()
            if (type(row) is not dict or type(row.get('id')) is not str
                    or not _AIO_ID.fullmatch(row['id']) or row['id'] in seen
                    or row.get('type') not in ('page','smartsheet_page')
                    or type(row.get('enabled')) is not bool):
                self.scope.stop()
            seen.add(row['id'])
            parent, table = row.get('parentId'), row.get('parentTable')
            if (type(row.get('spaceId')) is not str or row['spaceId'] != self._aio_pad_id
                    or type(parent) is not str
                    or (parent != self._aio_pad_id if table == 'space' else
                        table not in ('block','collection') or not _AIO_ID.fullmatch(parent))):
                self.scope.stop()
            props = row.get('props')
            title = props.get('title', []) if type(props) is dict else []
            if type(title) is list and len(title) <= 512:
                if any(type(part) is not list or not part or type(part[0]) is not str for part in title):
                    self.scope.stop()
                title = ''.join(part[0] for part in title)
            if (type(title) is not str or len(title) > 512
                    or any(ord(ch)<32 or ord(ch)==127 for ch in title)):
                self.scope.stop()
            if row['enabled']:
                result.append({'id':row['id'],'title':title,
                    'parent_id':parent,'parent_table':table})
        return result

    def check(self):
        self.scope.check()
        if time.monotonic() - self._started > MAX_BROWSER_SECONDS:
            self.scope.stop()

    def remaining(self):
        self.check()
        seconds = min(self.scope.remaining(),
                      MAX_BROWSER_SECONDS - (time.monotonic() - self._started))
        if seconds <= 0:
            self.scope.stop()
        return seconds

    def _note(self, code):
        # Event greenlets do not inherit task ContextVars. Use only fixed
        # codes here, once per code/context; never pass request/exception text.
        if code not in _DIAGNOSTICS or code in self._diagnosed:
            return
        self._diagnosed.add(code)
        from . import job_runtime
        job_runtime._diagnose({'operation': 'browser_guard'}, 'boundary=' + code)

    def _event(self):
        self.check()
        self._requests += 1
        if self._requests > MAX_BROWSER_REQUESTS:
            self.scope.stop()

    def _latch(self, error=SessionStopped, *, stage):
        # Later callbacks checking a stopped scope are consequences of the
        # first failure, not additional diagnoses of requests/responses.
        if not self._failure_reported:
            self._failure_reported = True
            self._note('failed-' + stage)
        try:
            self.scope.stop(error)
        except SessionStopped:
            pass

    def install(self, context):
        self.check()
        try:
            context.route("**/*", self._route)
            context.route_web_socket("**/*", self._websocket)
            context.on("response", self._response)
            # url形式创建host-only Cookie，不使用.qq.com域，也不依赖route改Cookie。
            cookies = [{"name": name, "value": value, "url": "https://docs.qq.com/",
                        "secure": True} for name, value in self._jar.items()]
            with self.scope.effect():
                self.check()
                if cookies:
                    context.add_cookies(cookies)
                self.check()
                _BOUND_CONTEXTS[context] = self
        except SessionStopped:
            raise
        except Exception:
            self.scope.stop()

    def _route(self, route, request=None):
        """事件泵内只锁存失败并abort；由同步流程检查点统一抛出。"""
        boundary = _RequestBoundary()
        try:
            self._event()
            boundary.stage = 'request'
            request = request if request is not None else route.request
            try:
                parsed = browser_url(request.url)
            except ValueError:
                raise _BlockedRequest('target') from None
            if request.redirected_from is not None:
                raise _BlockedRequest('target')
            method = request.method
            if _DOC_IMAGE_HOST.fullmatch(parsed.hostname or '') and (
                    method != 'GET' or request.resource_type != 'image'):
                raise _BlockedRequest('method')
            aio_read = parsed.hostname == 'docs.qq.com' and parsed.path in _AIO_READS
            body = None
            if aio_read:
                body = self._aio_read_body(request, parsed, method)
            if parsed.hostname == "docs.qq.com" and parsed.path == _SELF_PATH:
                if method != "GET":
                    raise _BlockedRequest('self-target')
                try:
                    _validate_self_target(parsed)
                except SessionStopped:
                    # A page may query another member or request JSONP. Do
                    # not send it, treat it as self proof, or stop the task.
                    # The internally generated preflight remains mandatory.
                    raise _BlockedRequest('self-target') from None
            if method not in ("GET", "HEAD") and not (
                    method == "POST" and parsed.hostname == "docs.qq.com"
                    and (parsed.path in _READ_POSTS or aio_read)):
                raise _BlockedRequest('method')
            if method in ("GET", "HEAD") and parsed.hostname == "docs.qq.com":
                if (not aio_read and parsed.path not in _READ_GETS and not _DOCUMENT_PATH.fullmatch(parsed.path)
                        and not (_STATIC_PATH.fullmatch(parsed.path)
                                 and all(part not in (".", "..") for part in parsed.path.split("/")))):
                    raise _BlockedRequest('path')
            boundary.stage = 'headers'
            if method == "POST" and not aio_read:
                body = request.post_data_buffer
                if body is not None and (type(body) is not bytes or len(body) > MAX_BROWSER_POST):
                    raise ValueError
            headers = request.all_headers()
            if type(headers) is not dict or any(
                    type(k) is not str or type(v) is not str for k, v in headers.items()):
                raise ValueError
            headers = {key.lower(): value for key, value in headers.items()}
            if aio_read and headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                raise _BlockedRequest('aio-target')
            if sum(len(k) + len(v) for k, v in headers.items()) > 64 * 1024:
                raise ValueError
            if headers.get("authorization") or headers.get("proxy-authorization"):
                raise ValueError
            cookie = headers.get("cookie", "")
            if cookie and (parsed.hostname != "docs.qq.com"
                           or session.parse_cookie_string(cookie) != self._jar):
                raise ValueError
            self.check()
            # Chromium会在用户route之外自动跟随redirect；不把请求交回浏览器发送。
            self._transfer(route, request, parsed, method, headers, boundary, body=body)
            self.check()
            return
        except _BlockedRequest as exc:
            self._note('blocked-' + exc.reason)
            # Analytics, editing and other unapproved page traffic stay
            # blocked. Their mere presence does not invalidate this identity.
        except IdentityChanged:
            self._latch(IdentityChanged, stage=boundary.stage)
        except Exception:
            self._latch(stage=boundary.stage)
        try:
            route.abort("blockedbyclient")
        except Exception:
            self._latch(stage='abort')

    def _transfer(self, route, request, parsed, method, browser_headers, boundary, *, body=None):
        import httpx
        request_serial = self._requests
        directory = route is None
        if directory:
            if (current_scope() is not self.scope or self._aio_pad_id is None
                    or request.url != 'https://docs.qq.com' + _AIO_DIRECTORY_READ
                    or parsed.geturl() != request.url or method != 'POST'
                    or body != json.dumps({'padId':self._aio_pad_id,
                        'blockTypes':['page','smartsheet_page']},separators=(',',':')).encode('utf-8')):
                current_scope().stop()

        is_self = parsed.hostname == "docs.qq.com" and parsed.path == _SELF_PATH
        if is_self:
            _validate_self_target(parsed)
            if method != "GET":
                self.scope.stop()
        elif parsed.hostname == "docs.qq.com" and self._jar and not self._preflight_done:
            boundary.stage = 'preflight'
            # 页面事件不能自行绕开认证预检；复验在真正发送文档请求之前。
            with job_identity_scope(self.scope):
                with _client() as client:
                    client.preflight({"url": "https://docs.qq.com/"})
            self._preflight_done = True
        self.check()
        # 不转发页面自带Cookie、签名头、条件缓存或Range；仅使用必要标准头。
        headers = {key: browser_headers[key] for key in (
            "accept", "accept-language", "user-agent", "content-type",
        ) if key in browser_headers}
        headers["accept-encoding"] = "identity"
        headers["referer"] = "https://docs.qq.com/"
        if parsed.hostname == "docs.qq.com":
            if self._jar:
                headers["cookie"] = "; ".join(f"{k}={v}" for k, v in self._jar.items())
            if "origin" in browser_headers:
                headers["origin"] = "https://docs.qq.com"
            if "x-xsrf-token" in browser_headers:
                headers["x-xsrf-token"] = self._jar.get("TOK", "")
        aio_read = directory or (parsed.hostname == 'docs.qq.com' and parsed.path in _AIO_READS)
        content = (body if aio_read else request.post_data_buffer) if method == "POST" else None
        # The web runtime can choose a different xsrf token even while its
        # Cookie header stays unchanged. Never forward that page-chosen token;
        # construct this read's query from the same frozen jar as its headers.
        url = ('https://docs.qq.com' + parsed.path + '?'
               + urlencode({'xsrf': self._jar.get('TOK', '')})) if aio_read else request.url
        self.check()
        # 每请求独立内存jar；不接受环境代理、不读浏览器或磁盘快照。
        remaining = self.remaining()
        boundary.stage = 'transport'
        with httpx.Client(trust_env=False, verify=True, follow_redirects=False,
                          timeout=httpx.Timeout(min(15.0, remaining),
                                                connect=min(10.0, remaining))) as client:
            self.check()
            with ExitStack() as response_scope:
                with self.scope.effect():
                    self.scope.reserve_request()
                    remaining = self.remaining()
                    response = response_scope.enter_context(client.stream(
                        method, url, headers=headers, content=content,
                        timeout=httpx.Timeout(min(15.0, remaining),
                                              connect=min(10.0, remaining))))
                self.check()
                boundary.stage = 'response-status'
                status = response.status_code
                if parsed.hostname == "docs.qq.com":
                    if status == 401:
                        self.scope.stop(IdentityChanged)
                    if status == 403:
                        self.scope.stop()
                if not 200 <= status < 600 or 300 <= status < 400 or status in (206, 407):
                    self.scope.stop()
                if (is_self or aio_read) and not 200 <= status < 300:
                    self.scope.stop()
                raw_headers = list(response.headers.multi_items())
                boundary.stage = 'response-headers'
                if (len(raw_headers) > 256
                        or sum(len(k) + len(v) for k, v in raw_headers) > 64 * 1024):
                    self.scope.stop()
                # A normal document/CDN response may issue temporary tickets.
                # This per-request client is discarded; never fulfill these
                # headers into Chromium or replace the fixed outbound jar.
                if any(k.lower() == 'set-cookie' for k, v in raw_headers):
                    self._note('discarded-response-cookies')
                boundary.stage = 'response-encoding'
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in ("", "identity"):
                    self.scope.stop()
                size = response.headers.get("content-length")
                boundary.stage = 'response-size'
                if size is not None and (not size.isascii() or not size.isdecimal()
                        or len(size) > 12 or int(size) > MAX_BROWSER_RESPONSE):
                    self.scope.stop()
                data = bytearray()
                boundary.stage = 'response-body'
                for chunk in response.iter_raw(64 * 1024):
                    self.check()
                    if type(chunk) is not bytes:
                        self.scope.stop()
                    self._received += len(chunk)
                    if len(data) + len(chunk) > MAX_BROWSER_RESPONSE or self._received > MAX_BROWSER_TOTAL:
                        self.scope.stop()
                    self.scope.consume_bytes(len(chunk))
                    data.extend(chunk)
                self.check()
                if method != "HEAD" and size is not None and len(data) != int(size):
                    self.scope.stop()
                loaded_page_id = None
                is_api = (parsed.hostname == "docs.qq.com"
                          and ((method, parsed.path) in _READ_ENDPOINTS or aio_read))
                if is_api:
                    boundary.stage = 'response-api'
                    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if mime not in _JSON_TYPES:
                        self.scope.stop()
                    try:
                        text = bytes(data).decode("utf-8-sig")
                        decoded = _load_json(strip_jsonp(text)
                            if method == "GET" and not is_self else text, check=self.check)
                    except (ValueError, RecursionError, UnicodeError):
                        self.scope.stop()
                    if is_self:
                        self.scope._accept_self_response(parsed, decoded)
                        self._preflight_done = True
                    else:
                        self.scope._accept_api_response(decoded)
                        if aio_read and (type(decoded.get('retcode')) is not int
                                or decoded['retcode'] != 0
                                or (not directory and type(decoded.get('result')) is not dict)):
                            self.scope.stop()
                        if (aio_read and not directory and parsed.path != _AIO_DOC_READ
                                and type(decoded['result'].get('records')) is not dict):
                            self.scope.stop()
                        if directory:
                            result = self._aio_directory(decoded)
                            self.check()
                            return result
                        if aio_read and parsed.path in (_AIO_DOC_READ, _AIO_PAGE_READ):
                            loaded_page_id = _load_json(body.decode('utf-8'),check=self.check).get('pageId')
                            if loaded_page_id:
                                if len(self._aio_loaded_pages) >= 2000 and loaded_page_id not in self._aio_loaded_pages:
                                    self.scope.stop()
                excluded = {"set-cookie", "content-length", "transfer-encoding", "connection",
                            "keep-alive", "te", "trailer", "upgrade", "proxy-authenticate",
                            "proxy-authorization", "content-encoding"}
                excluded.update(part.strip().lower() for part in response.headers.get("connection", "").split(","))
                safe_headers = {k.lower(): v for k, v in raw_headers if k.lower() not in excluded}
                boundary.stage = 'publish'
                with self.scope.effect():
                    self.check()
                    route.fulfill(status=status, headers=safe_headers, body=bytes(data))
                    self.check()
                    if loaded_page_id:
                        self._aio_loaded_pages[loaded_page_id] = max(
                            self._aio_loaded_pages.get(loaded_page_id, 0), request_serial)
        self.check()

    def _websocket(self, route):
        # 不连接远端：长连接的后续消息无法由HTTP逐请求检查覆盖。
        try:
            self._event()
            route.close(code=1008, reason="文档采集安全限制")
            self.check()
            self._note('blocked-websocket')
        except Exception:
            self._latch(stage='websocket')

    def _response(self, response):
        try:
            self.check()
            if browser_url(response.url).hostname == "docs.qq.com":
                if response.status == 401:
                    self.scope.stop(IdentityChanged)
                if response.status == 403:
                    self.scope.stop()
            if 300 <= response.status < 400:
                self.scope.stop()
            # 不采纳新的浏览器身份；即使服务器回票也不能重新绑定当前任务。
            if any(key.lower() == "set-cookie" for key in response.all_headers()):
                self.scope.stop()
            self.check()
        except IdentityChanged:
            self._latch(IdentityChanged, stage='response')
        except Exception:
            self._latch(stage='response')


def require_browser_context(context):
    scope = current_scope()
    guard = _BOUND_CONTEXTS.get(context)
    if guard is None or guard.scope is not scope:
        scope.stop()
    guard.check()
    return guard

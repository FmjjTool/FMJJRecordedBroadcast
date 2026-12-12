"""Bounded WebUI output filtering; never reads application credential stores.

Structured credentials are removed, credential-shaped free text is replaced,
and URLs retain only explicitly public identity parameters. Opaque unlabelled
business secrets still require producer-specific DTOs; this is not a detector
for arbitrary secret encodings or downloadable file contents.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import sys
import unicodedata
import types
from pathlib import Path, PosixPath, WindowsPath, PurePosixPath, PureWindowsPath
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_NODES = 100_000
MAX_RESPONSE_DEPTH = 32
MAX_TEXT_BYTES = 2 * 1024 * 1024
_HIDDEN = "[已隐藏敏感信息]"
_SECRET_KEYS = frozenset({
    "cookie", "cookies", "setcookie", "authorization", "proxyauthorization",
    "password", "passwd", "pwd", "secret", "clientsecret", "apikey", "accesskey",
    "token", "accesstoken", "refreshtoken", "idtoken", "ticket", "session",
    "sessionid", "sessionkey", "storagestate", "csrf", "csrftoken", "auth",
    "authkey", "authentication", "privatekey", "signingkey", "credentials",
    "credential", "localstorage", "sessionstorage", "密码", "密钥", "令牌", "凭据",
    "sessdata", "bilijct", "dedeuseridckmd5", "skey", "pskey", "xsrf", "xsrftoken",
})
_SECRET_PARTS = frozenset({"cookie", "cookies", "authorization", "password", "passwd",
                           "secret", "csrf", "xsrf", "token", "session", "skey",
                           "credential", "credentials"})
_PUBLIC_QUERY = frozenset({"id", "songid", "songmid", "albumid", "albummid", "singerid",
                           "singermid", "artistid", "mid", "platform", "type", "page"})
_AUTH_TEXT = re.compile(
    r"(?:\b(?:cookie|set.cookie|authorization|proxy.authorization|access[ _-]?token|"
    r"refresh[ _-]?token|id[ _-]?token|token|ticket|password|passwd|pwd|api[ _-]?keys?|"
    r"sessdata|bili[ _-]?jct|dedeuserid__ckmd5|p[ _-]?skey|skey|bdstoken|"
    r"client[ _-]?secret|session(?:[ _-]?(?:id|key))?|csrf(?:[ _-]?token)?|"
    r"credentials?|storage[ _-]?state)|密码|密钥|令牌|凭据)[\"']?\s*[:=]|"
    r"\bBearer\s+\S+|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    re.IGNORECASE)
_URL = re.compile(r"(?:https?:)?//[^\s<>\"'\[\]()]+", re.IGNORECASE)
_TERMINAL_CONTROL = re.compile(r"[\x1b\x80-\x9f]")
_LOG_TEXT_FIELDS = ("name", "pathname", "filename", "module", "funcName",
                    "levelname", "threadName", "processName", "taskName")
_secrets = set()
_secret_lock = threading.Lock()


class PrivacyError(ValueError):
    """Fixed, public-safe output failure."""


def register_secret(value):
    if type(value) is not str or not value or len(value) > 512:
        raise PrivacyError("服务凭据格式校验失败")
    with _secret_lock:
        if value not in _secrets and len(_secrets) >= 4096:
            raise PrivacyError("服务会话容量已满，请重启服务")
        _secrets.add(value)


def _secret_key(key):
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    parts = set(re.findall(r"[a-z0-9]+", separated.casefold()))
    normalized = "".join(re.findall(r"[a-z0-9]+", key.casefold()))
    return (key in _SECRET_KEYS or normalized in _SECRET_KEYS or
            normalized.startswith(("apikey", "accesskey")) or normalized.endswith("token") or
            bool(parts & _SECRET_PARTS))


def _public_url(value):
    try:
        url = urlsplit(value)
        if url.scheme.lower() not in ("", "http", "https") or not url.hostname:
            return "[已隐藏链接]"
        host = url.hostname
        if ":" in host:
            host = "[" + host + "]"
        if url.port is not None:
            host += ":" + str(url.port)
        query = [(key, val) for key, val in parse_qsl(url.query, keep_blank_values=True,
                                                     max_num_fields=256)
                 if key.casefold() in _PUBLIC_QUERY and len(val) <= 200]
        return urlunsplit((url.scheme, host, url.path, urlencode(query), ""))
    except (ValueError, UnicodeError):
        return "[已隐藏链接]"


def _inspection_char(char):
    code = ord(char)
    # These default-ignorable marks are Mn, not Cc/Cf. Limit this view to
    # explicitly handled invisibles rather than normalizing arbitrary text.
    invisible_mark = (code == 0x034F or 0xFE00 <= code <= 0xFE0F or
                      0xE0100 <= code <= 0xE01EF)
    return (char in "\n\r\t" or
            (not invisible_mark and unicodedata.category(char) not in ("Cc", "Cf")))


def _public_urls_in_original(value, inspection):
    # Map matches with two forward cursors; a per-character offset list would
    # amplify the bounded text into a large array of Python integers.
    parts = []
    source_pos = inspection_pos = previous = 0
    for match in _URL.finditer(inspection):
        while inspection_pos < match.start():
            if _inspection_char(value[source_pos]):
                inspection_pos += 1
            source_pos += 1
        # Keep invisible marks belonging to preceding text/emoji outside the
        # replaced URL span, including a variation selector adjacent to it.
        while source_pos < len(value) and not _inspection_char(value[source_pos]):
            source_pos += 1
        start = source_pos
        while inspection_pos < match.end():
            if _inspection_char(value[source_pos]):
                inspection_pos += 1
            source_pos += 1
        parts.append(value[previous:start])
        parts.append(_public_url(match.group()))
        previous = source_pos
    parts.append(value[previous:])
    return "".join(parts)


def clean_text(value):
    if type(value) is not str or len(value) > MAX_TEXT_BYTES:
        raise PrivacyError("输出内容格式或资源限制校验失败")
    try:
        if len(value.encode("utf-8")) > MAX_TEXT_BYTES:
            raise PrivacyError("输出内容格式或资源限制校验失败")
    except UnicodeError:
        raise PrivacyError("输出内容格式或资源限制校验失败") from None
    # Inspect what a terminal/renderer can display, not just the raw spelling.
    # Keep ordinary line breaks and harmless text (including joined emoji) in
    # the returned value; this view is only for detecting disguised secrets.
    # Terminal commands can consume separators or move/erase prior text. Do
    # not attempt to reconstruct arbitrary display state from escape codes.
    if _TERMINAL_CONTROL.search(value):
        return _HIDDEN
    inspection = "".join(char for char in value if _inspection_char(char))
    if _AUTH_TEXT.search(value) or _AUTH_TEXT.search(inspection):
        return _HIDDEN
    with _secret_lock:
        secrets = tuple(_secrets)
    # Snapshot the bounded in-memory set; never read a credential file.
    if any(secret in value or secret in inspection for secret in secrets):
        return _HIDDEN
    if inspection != value and _URL.search(inspection):
        # Obscuring the scheme or authority must not evade URL filtering.
        return _public_urls_in_original(value, inspection)
    return _URL.sub(lambda match: _public_url(match.group()), value)


def public_payload(value):
    nodes = size = 0
    active = set()

    def walk(item, depth=0):
        nonlocal nodes, size
        nodes += 1
        if nodes > MAX_RESPONSE_NODES or depth > MAX_RESPONSE_DEPTH:
            raise PrivacyError("输出内容格式或资源限制校验失败")
        kind = type(item)
        if kind is str:
            if len(item) > MAX_RESPONSE_BYTES - size:
                raise PrivacyError("输出内容格式或资源限制校验失败")
            size += len(item.encode("utf-8"))
            if size > MAX_RESPONSE_BYTES:
                raise PrivacyError("输出内容格式或资源限制校验失败")
            return clean_text(item)
        if item is None or kind is bool:
            return item
        if kind is int and item.bit_length() <= 4096:
            return item
        if kind is float and math.isfinite(item):
            return item
        if kind not in (dict, list) or id(item) in active:
            raise PrivacyError("输出内容格式或资源限制校验失败")
        if len(item) * (2 if kind is dict else 1) > MAX_RESPONSE_NODES - nodes:
            raise PrivacyError("输出内容格式或资源限制校验失败")
        active.add(id(item))
        try:
            if kind is list:
                return [walk(child, depth + 1) for child in item]
            result = {}
            for key, child in item.items():
                if type(key) is not str:
                    raise PrivacyError("输出内容格式或资源限制校验失败")
                # Charge keys and inspect values even for fields being removed.
                cleaned_key = walk(key, depth + 1)
                cleaned_child = walk(child, depth + 1)
                if not _secret_key(key) and cleaned_key != _HIDDEN:
                    result[cleaned_key] = cleaned_child
            return result
        finally:
            active.remove(id(item))
    try:
        return walk(value)
    except (UnicodeError, OverflowError, RecursionError):
        raise PrivacyError("输出内容格式或资源限制校验失败") from None


def _check_serialized_json(data):
    # Serialization can assemble a registered secret from escaped text or
    # punctuation spanning otherwise public fields. Reject the document rather
    # than replacing text inside it and risking invalid JSON.
    with _secret_lock:
        secrets = tuple(_secrets)
    if not secrets:
        return
    value = data.decode("utf-8")
    if any(secret in value for secret in secrets):
        raise PrivacyError("输出内容格式或资源限制校验失败")
    # Retain the existing display-inspection semantics without applying the
    # 2 MiB per-field limit to this already bounded 8 MiB JSON document.
    # Chunk the inspection view so its temporary character list stays bounded.
    overlap = max(map(len, secrets)) - 1
    tail = ""
    previous_changed = False
    for start in range(0, len(value), 65536):
        fragment = value[start:start + 65536]
        inspection = "".join(char for char in fragment if _inspection_char(char))
        changed = inspection != fragment
        window = tail + inspection
        if (changed or previous_changed) and any(secret in window for secret in secrets):
            raise PrivacyError("输出内容格式或资源限制校验失败")
        tail = window[-overlap:] if overlap else ""
        previous_changed = changed


def json_bytes(value):
    clean = public_payload(value)
    data = bytearray()
    for fragment in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(clean):
        encoded = fragment.encode("utf-8")
        if len(encoded) > MAX_RESPONSE_BYTES - len(data):
            raise PrivacyError("输出内容格式或资源限制校验失败")
        data.extend(encoded)
    _check_serialized_json(data)
    return bytes(data)


def final_log_text(value, fallback=""):
    """Release only a bounded text value stable at the existing final gate."""
    for candidate in (value, fallback):
        if type(candidate) is not str or len(candidate) > MAX_TEXT_BYTES:
            continue
        try:
            if json.loads(json_bytes(candidate)) == candidate:
                return candidate
        except (PrivacyError, json.JSONDecodeError, UnicodeError, OverflowError, RecursionError):
            pass
    return ""


class PrivacyStream:
    """Buffer complete lines so split writes cannot separate a key and value."""
    def __init__(self, stream):
        self._stream = stream
        self._pending = ""
        self._discard = False
        self._lock = threading.RLock()

    def write(self, data):
        if type(data) is not str:
            return 0
        with self._lock:
            start = 0

            def consume(end, newline):
                nonlocal start
                if not self._discard:
                    if end - start + len(self._pending) > 65536:
                        self._pending = ""
                        self._discard = True
                        self._stream.write(final_log_text("[日志内容已拒绝]\n"))
                    else:
                        self._pending += data[start:end]
                if newline:
                    if not self._discard:
                        try:
                            line = clean_text(self._pending.rstrip("\r\n"))
                        except PrivacyError:
                            line = "[日志内容已拒绝]"
                        self._stream.write(final_log_text(line + "\n", "[日志内容已拒绝]\n"))
                    self._pending = ""
                    self._discard = False
                start = end

            # Scan lazily: splitlines() allocates one entry per supplied line,
            # even after an oversized line has already been rejected.
            for match in re.finditer(r"\r\n?|\n", data):
                consume(match.end(), True)
            if start < len(data):
                consume(len(data), False)
        return len(data)

    def finish(self):
        """At stream shutdown only, validate the final unterminated line."""
        with self._lock:
            if self._pending or self._discard:
                self.write("\n")
            self._stream.flush()

    def flush(self):
        # Never release a partial line: its later suffix may contain the secret.
        self._stream.flush()

    def isatty(self):
        return False

    @property
    def encoding(self):
        return getattr(self._stream, "encoding", "utf-8")


def safe_exception_text(error, tb=None):
    """All diagnostic frames and causes, without __str__, source or local variables.

    The bounded traversal is a safety ceiling, not the old 32-frame display cap.
    Only primitive exception args are rendered; arbitrary objects remain opaque.
    Each field is filtered separately so one sensitive argument does not erase
    the remaining useful traceback. Never open an application credential store.
    """
    lines, seen = [], set()
    pending = [(error, tb, "")]
    budget = 0
    try:
        while pending:
            exc, trace, relation = pending.pop()
            if not isinstance(exc, BaseException):
                continue
            if id(exc) in seen:
                lines.append("[重复异常引用]")
                continue
            seen.add(id(exc))
            if len(seen) > 1024:
                lines.append("[异常链超过安全资源上限]")
                break
            if relation:
                lines.append(relation)
            name = type.__dict__["__name__"].__get__(type(exc), type)
            args = BaseException.args.__get__(exc)
            fields = []
            for value in args[:64]:
                if type(value) in (str, bool, int, float, type(None)):
                    if type(value) is int and value.bit_length() > 4096:
                        text = "[参数超过安全资源上限]"
                    else:
                        text = str(value)
                    fields.append(clean_text(text) if len(text) <= 65536 else
                                  "[参数超过安全资源上限]")
                else:
                    fields.append("[非文本异常参数]")
            lines.append(clean_text(name) + (": " + "; ".join(fields) if fields else ""))
            trace = trace if trace is not None else BaseException.__traceback__.__get__(exc)
            while trace is not None:
                if type(trace) is not types.TracebackType:
                    raise TypeError("invalid_traceback")
                budget += 1
                if budget > 10000:
                    lines.append("[堆栈超过安全资源上限]")
                    break
                code = trace.tb_frame.f_code
                filename = code.co_filename if len(code.co_filename) <= 4096 else "[路径已省略]"
                function = code.co_name if len(code.co_name) <= 1024 else "[函数名已省略]"
                lines.append(clean_text(f"  {filename}:{trace.tb_lineno} in {function}"))
                trace = trace.tb_next
            if isinstance(exc, BaseExceptionGroup):
                children = BaseExceptionGroup.exceptions.__get__(exc)
                for child in reversed(children[:1024]):
                    pending.append((child, None, "异常组成员:"))
            cause = BaseException.__cause__.__get__(exc)
            context = BaseException.__context__.__get__(exc)
            if cause is not None:
                pending.append((cause, None, "直接原因:"))
            elif context is not None and not BaseException.__suppress_context__.__get__(exc):
                pending.append((context, None, "先前异常:"))
            if sum(len(line) for line in lines) > MAX_TEXT_BYTES // 2:
                lines.append("[异常诊断超过安全资源上限]")
                break
        return final_log_text("\n".join(lines), "[异常诊断已拒绝]")
    except BaseException:
        return "[异常诊断已拒绝]"


_FULL_ERRORS = False


def install_logging_filter(*, full_errors=False):
    """App logs may opt into full safe errors; Web output keeps its old boundary."""
    global _FULL_ERRORS
    if full_errors:
        _FULL_ERRORS = True
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_fmjj_webui_private", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        message = "[日志内容已拒绝]"
        values = record.args
        # Pathlib's concrete standard classes are safe; never invoke a caller's
        # arbitrary __str__/__fspath__ merely to write a log message.
        path_types = (Path, PosixPath, WindowsPath, PurePosixPath, PureWindowsPath)
        if type(values) is tuple and len(values) <= 64:
            values = tuple(str(v) if type(v) in path_types else v for v in values)
        elif type(values) is dict and len(values) <= 64:
            values = {k: str(v) if type(v) in path_types else v for k, v in values.items()}
        candidates = (list(values.values()) if type(values) is dict and len(values) <= 64 else
                      list(values) if type(values) is tuple and len(values) <= 64 else [object()])
        safe_types = (str, bool, int, float, type(None))
        if (type(record.msg) is str and len(record.msg) <= 65536 and
                record.msg.count("%") <= 64 and len(candidates) <= 64 and
                not (values and re.search(r"\*|\d{5,}", record.msg)) and
                all(type(value) in safe_types and
                    (type(value) is not str or len(value) <= 65536) and
                    (type(value) is not int or value.bit_length() <= 4096)
                    for value in candidates)):
            try:
                message = clean_text(record.msg % values if values else record.msg)
            except (PrivacyError, ValueError, TypeError, OverflowError):
                pass
        record.msg, record.args = final_log_text(message, "[日志内容已拒绝]"), ()
        diagnostic = None
        if _FULL_ERRORS and type(record.exc_info) is tuple and len(record.exc_info) == 3:
            diagnostic = safe_exception_text(record.exc_info[1], record.exc_info[2])
        record.exc_info, record.exc_text, record.stack_info = None, diagnostic, None
        # Standard metadata is formatter input too. It can contain dynamic
        # logger/thread names or caller-supplied paths and function names.
        for key in _LOG_TEXT_FIELDS:
            if key not in record.__dict__:
                continue
            value = record.__dict__[key]
            if value is None:
                continue
            cleaned = "[日志字段已拒绝]"
            if type(value) is str and len(value) <= 4096:
                try:
                    if len(value.encode("utf-8")) <= 4096:
                        cleaned = clean_text(value)
                except (PrivacyError, UnicodeError):
                    pass
            record.__dict__[key] = final_log_text(cleaned, "[日志字段已拒绝]")
        return record
    factory._fmjj_webui_private = True
    logging.setLogRecordFactory(factory)
    previous_make = logging.Logger.makeRecord
    if not getattr(previous_make, "_fmjj_webui_private", False):
        def make_record(logger, name, level, fn, lno, msg, args, exc_info,
                        func=None, extra=None, sinfo=None):
            # Logger attaches extra fields after the factory. Filter that
            # channel before a custom formatter can interpolate it.
            safe_extra = {}
            if type(extra) is dict and len(extra) <= 64:
                for key, value in extra.items():
                    if (type(key) is not str or
                            re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", key) is None or
                            _secret_key(key)):
                        continue
                    if type(value) is str and len(value) <= 4096:
                        try:
                            safe_extra[key] = final_log_text(clean_text(value), "[日志字段已拒绝]")
                        except PrivacyError:
                            safe_extra[key] = final_log_text("[日志字段已拒绝]")
                    elif value is None or type(value) is bool or (
                            type(value) is int and value.bit_length() <= 4096) or (
                            type(value) is float and math.isfinite(value)):
                        rendered = str(value)
                        safe_extra[key] = value if final_log_text(rendered) == rendered else ""
                    else:
                        safe_extra[key] = final_log_text("[日志字段已拒绝]")
            return previous_make(logger, name, level, fn, lno, msg, args,
                                 exc_info, func=func, extra=safe_extra, sinfo=sinfo)
        make_record._fmjj_webui_private = True
        logging.Logger.makeRecord = make_record
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and not isinstance(stream, PrivacyStream):
            setattr(sys, name, PrivacyStream(stream))

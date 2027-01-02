"""腾讯文档监控 · 纯 HTTP 直连采集（不启动浏览器）。

参考 FmjjTool/webwiki-api 的 `tcdoc/http_sync.py`：dop-api 只校验 Referer，
带上文档地址即可拿 JSON；之前浏览器能请求，是因为同源页面自动带了 Referer。

链路：
- 表格：opendoc 文档骨架（取 rev + 工作表清单）→ 逐表分段拉取 → 复用 tables 解码；
- 指标：opendoc 骨架取 padId/domainId →
  `permission/collaboration/get_count`（成员数）+
  `online_docs/browser_list`（浏览量 / 已查看人数）。

省流量：骨架里的 `collab_client_vars.rev` 是版本号，未变化时定时任务只发
一个骨架请求，不拉整份表格；传输与解析仍按下方限额执行。
"""

from __future__ import annotations

import base64
import heapq
import json
import math
import re
import time
import zlib
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Lock
from typing import Callable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import httpx

from . import session
from . import principal
from . import pull_layers
from . import tables as t
from .task_progress import Reporter

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36")
TIMEOUT = 60
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# 整轮通用 HTTP 响应字节预算（接口 / 表格 JSON 等）。表格图片下载字节由
# images._ImageBudget 按文档单独累计（512MiB），不占用本预算。
MAX_TOTAL_RESPONSE_BYTES = 512 * 1024 * 1024
MAX_REQUESTS = 4096
MAX_SESSION_SECONDS = 900
MAX_REQUEST_BODY_BYTES = 1024 * 1024
MAX_URL_LENGTH = 128 * 1024
MAX_JSON_DEPTH = 64
MAX_JSON_NODES = 500_000
MAX_DECODED_BYTES = 32 * 1024 * 1024
MAX_TOTAL_DECODED_BYTES = 256 * 1024 * 1024
MAX_SHEET_CELLS = 1_000_000
MAX_TOTAL_SHEET_CELLS = 2_000_000
MAX_SHEET_FIELDS = 512
MAX_SHEET_RECORDS = 10_000
MAX_SHEET_ORDER_WORK = 30_000_000
MAX_TOTAL_SHEET_ORDER_WORK = 120_000_000
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "identity",
}
GET_COUNT_URL = "https://docs.qq.com/api/permission/collaboration/get_count"
BROWSER_LIST_URL = "https://docs.qq.com/cgi-bin/online_docs/browser_list"


class HttpError(RuntimeError):
    """采集失败（网络 / 状态码 / 结构异常）。"""


class SessionStopped(HttpError):
    """安全边界或会话预算拒绝；不可按单项失败继续/重试。"""


class IdentityChanged(SessionStopped):
    """启动身份已不可用；本会话永久停止，不能自动换号。"""


class LoginRequired(IdentityChanged):
    """当前没有可用的登录状态。"""


class LoginIncomplete(IdentityChanged):
    """登录信息缺少采集所需的字段。"""


class LoginRejected(IdentityChanged):
    """平台明确返回未登录。"""


class GuestIdentity(IdentityChanged):
    """已登录请求被识别为游客。"""


class AccessDenied(SessionStopped):
    """平台拒绝访问，不能据此判定登录失效。"""


class PreflightUnavailable(SessionStopped):
    """登录预检请求未能完成。"""


class PrincipalUnavailable(SessionStopped):
    """无可信服务器主体；不能选择账号持久化分区。"""


class TrafficLimitExceeded(SessionStopped):
    """整轮通用响应流量或图片文档流量超过限额；已提交的本地结果可能保留。"""


_IDENTITY_UNAVAILABLE = "登录状态已变化，采集已停止"
_JOB_STOPPED = "采集任务安全校验失败，已停止"
_TRAFFIC_LIMITED = "采集流量达到限额，已停止"
_PRINCIPAL_UNAVAILABLE = "服务器账号身份暂不可核实，账户数据保存已停止"
# 只跨进程传固定原因码。嵌套任务、父子进程均锁存首次停止的类型。
_SESSION_FAILURES = {
    SessionStopped: ("session", _JOB_STOPPED),
    TrafficLimitExceeded: ("traffic", _TRAFFIC_LIMITED),
    IdentityChanged: ("identity", _IDENTITY_UNAVAILABLE),
    PrincipalUnavailable: ("principal", _PRINCIPAL_UNAVAILABLE),
    LoginRequired: ("login_required", "采集需要登录腾讯文档"),
    LoginIncomplete: ("login_incomplete", "腾讯文档登录信息不完整，采集已停止"),
    LoginRejected: ("login_rejected", "腾讯文档返回未登录，采集已停止"),
    GuestIdentity: ("guest", "腾讯文档返回游客身份，采集已停止"),
    AccessDenied: ("access_denied", "腾讯文档拒绝访问，采集已停止"),
    PreflightUnavailable: ("preflight", "腾讯文档登录验证请求失败，采集已停止"),
}
_SESSION_TYPES = {code: error for error, (code, _) in _SESSION_FAILURES.items()}


def session_reason(exc: SessionStopped) -> str:
    return _SESSION_FAILURES.get(type(exc), _SESSION_FAILURES[SessionStopped])[0]


def session_error(reason: str) -> type[SessionStopped]:
    return _SESSION_TYPES.get(reason, SessionStopped)


_SELF_PATH = "/cgi-bin/online_docs/user_info"
_SELF_URL = "https://docs.qq.com" + _SELF_PATH
_JOB_IDENTITY: ContextVar[JobIdentityScope | None] = ContextVar(
    "tcdoc_job_identity", default=None)
_READ_ENDPOINTS = frozenset({
    ("GET", "/dop-api/opendoc"),
    ("POST", "/api/permission/collaboration/get_count"),
    ("GET", "/cgi-bin/online_docs/browser_list"),
    ("POST", "/api/collaboratorsearch/list"),
    ("POST", "/v2/privilege/get_user"),
    ("GET", "/dop-api/get/history"),
    ("POST", "/api/smartdoc/get/snapshots"),
    ("GET", "/cgi-bin/online_docs/user_info"),
    ("GET", "/cgi-go/padinfo/get_version_record"),
})
_JSON_TYPES = frozenset({
    "application/json", "text/json", "text/plain",
    "application/javascript", "text/javascript",
})


class JobIdentityScope:
    """一轮采集共享的身份版本、协作租约和不可重置的资源预算。"""

    def __init__(self):
        self._lock = Lock()
        self._failure = None
        self._render_budget = t.RenderBudget()
        self._deadline = time.monotonic() + MAX_SESSION_SECONDS
        self._counts = {"requests": 0, "bytes": 0, "decoded": 0,
                        "cells": 0, "order": 0}
        self._limits = {"requests": MAX_REQUESTS, "bytes": MAX_TOTAL_RESPONSE_BYTES,
                        "decoded": MAX_TOTAL_DECODED_BYTES,
                        "cells": MAX_TOTAL_SHEET_CELLS,
                        "order": MAX_TOTAL_SHEET_ORDER_WORK}
        try:
            self._snapshot = session.identity_snapshot()
        except Exception:
            raise IdentityChanged(_IDENTITY_UNAVAILABLE) from None
        self._identity = self._snapshot.value  # 匿名也固定版本，不能中途升级。
        self._principal_binding = object()
        self._principal = None
        self._worker_budget_claimed = False
        self.check()

    def stop(self, error=SessionStopped) -> None:
        with self._lock:
            if self._failure is None and self._render_budget.failed:
                self._failure = (SessionStopped, _JOB_STOPPED)
            if self._failure is None:
                if not isinstance(error, type) or error not in _SESSION_FAILURES:
                    error = SessionStopped
                self._failure = (error, _SESSION_FAILURES[error][1])
            failure, message = self._failure
        raise failure(message) from None

    def check(self) -> None:
        # 高频协作检查点：先做一次文件戳比对（不读内容、不解密）。凭据文件
        # 一旦有任何写入，文件戳必然变化，此时退回下面的全量核对；真正写盘
        # 或取账号主体的效果边界（effect/require_principal/verify_token）仍
        # 走 identity_lease 全量复核，不依赖这个快路径。
        self._check_local()
        if session.identity_stamp_unchanged(self._snapshot):
            self._check_local()
            return
        # 不在scope锁内等待管理器锁，避免与副作用租约形成反向锁序。
        try:
            current = session.identity_snapshot()
        except session.IdentityUnavailable:
            self.stop(IdentityChanged)
        if (current.token != self._snapshot.token
                or current.value != self._identity):
            self.stop(IdentityChanged)
        self._check_local()

    def _check_local(self) -> None:
        with self._lock:
            if self._failure is None and (self._render_budget.failed
                    or time.monotonic() >= self._deadline):
                self._failure = (SessionStopped, _JOB_STOPPED)
            failure = self._failure
        if failure is not None:
            error, message = failure
            raise error(message) from None

    def export_token(self) -> dict:
        """受控worker stdin的版本断言；不是可注入凭据的override。"""
        self.check()
        try:
            value = session.export_identity_token(self._snapshot)
        except session.IdentityUnavailable:
            self.stop(IdentityChanged)
        self.check()
        return value

    def verify_token(self, value) -> None:
        self.check()
        try:
            session.verify_identity_token(self._snapshot, value)
        except session.IdentityUnavailable:
            self.stop(IdentityChanged)
        self.check()


    def require_principal(self) -> str:
        """账户分区唯一准入；匿名公开数据由调用方选独立匿名分区。"""
        self.check()
        with self._lock:
            proof = self._principal
        try:
            partition = principal._partition_for(proof, self._principal_binding)
        except (ValueError, TypeError, AttributeError):
            self.stop(PrincipalUnavailable)
        self.check()
        return partition

    def _accept_api_response(self, data: dict) -> None:
        """Inspect only the fixed API's outer auth envelope, never row data."""
        self.check()
        if type(data) is not dict:
            self.stop()
        for key in ("retcode", "cgicode"):
            code = data.get(key)
            if key in data and type(code) is not int:
                self.stop()
            if code == 12100:
                self.stop(LoginRejected)
        if "login" in data:
            if type(data["login"]) is not bool:
                self.stop()
            if self._identity and data["login"] is False:
                self.stop(LoginRejected)
        self.check()

    def _accept_self_response(self, target, data: dict) -> None:
        """执行边界已验TLS/同源/self query/有界JSON后才可调用。"""
        self.check()
        _validate_self_target(target)
        if type(data) is not dict:
            self.stop()
        codes = (data.get("retcode"), data.get("cgicode"))
        login = data.get("login")
        if not self._identity:
            # 匿名冻结任务不因页面报告登录而升级，也不为游客状态签主体。
            if login is not False or any(key in data and (
                    type(data[key]) is not int or data[key] not in (0, 12100))
                    for key in ("retcode", "cgicode")):
                self.stop()
            return
        if login is False or any(type(code) is int and code == 12100 for code in codes):
            self.stop(LoginRejected)
        # The official client also constructs a login:true guest. These known
        # zero-subject sentinels cannot validate a credentialed task. They do
        # not establish a stable principal contract for nonzero subjects.
        if any(type(data.get(key)) in (int, str) and data[key] in (0, "0")
               for key in ("uid", "tinyid")):
            self.stop(GuestIdentity)
        if login is not True or any(key in data and (
                type(data[key]) is not int or data[key] != 0)
                for key in ("retcode", "cgicode")):
            self.stop()
        try:
            observed = principal._proof_from_self_response(
                (target.scheme, target.hostname, target.path), data, self._principal_binding)
        except Exception:
            self.stop(PrincipalUnavailable)
        changed = False
        with self._lock:
            if self._principal is not None:
                try:
                    changed = not principal._same_principal(
                        self._principal, observed, self._principal_binding)
                except (ValueError, TypeError, AttributeError):
                    changed = True
            elif observed is not None:
                self._principal = observed
        if changed:
            self.stop(IdentityChanged)
        self.check()

    def remaining(self) -> float:
        """可用于下一次合作式阻塞的剩余秒数，不承诺抢占在途调用。"""
        self.check()
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self.stop()
        return remaining

    @contextmanager
    def effect(self):
        """副作用准入到完成与协作管理器更新串行；不撤回既有副作用。"""
        self._check_local()
        try:
            with session.identity_lease(self._snapshot):
                self._check_local()
                yield
                self._check_local()
        except session.IdentityUnavailable:
            self.stop(IdentityChanged)

    def _consume(self, name: str, amount: int) -> None:
        self.check()
        if type(amount) is not int or amount < 0:
            self.stop()
        with self._lock:
            if self._failure is None:
                if self._worker_budget_claimed:
                    self._failure = (SessionStopped, _JOB_STOPPED)
                elif amount > self._limits[name] - self._counts[name]:
                    # 响应字节耗尽给出明确的流量限额原因；解码 / 表格结构
                    # 预算仍沿用通用安全停止提示。
                    error = TrafficLimitExceeded if name == "bytes" else SessionStopped
                    self._failure = (error, _SESSION_FAILURES[error][1])
                else:
                    self._counts[name] += amount
        self._check_local()

    def claim_worker_budget(self) -> None:
        """Give one worker exclusive use of this unused task's budgets.

        The parent retains identity checks and publication leases. It cannot
        start another worker or perform later transport, parsing or rendering
        work under the same scope, even after a successful child return.
        """
        self.check()
        with self._lock:
            if self._failure is None:
                if self._worker_budget_claimed or any(self._counts.values()):
                    self._failure = (SessionStopped, _JOB_STOPPED)
                else:
                    try:
                        self._render_budget.delegate_to_worker()
                    except t.RenderLimitError:
                        self._failure = (SessionStopped, _JOB_STOPPED)
                    else:
                        self._worker_budget_claimed = True
        self._check_local()
        self.check()

    def reserve_request(self) -> None:
        self._consume("requests", 1)

    def consume_bytes(self, count: int) -> None:
        self._consume("bytes", count)

    def consume_decoded_bytes(self, count: int) -> None:
        self._consume("decoded", count)

    def consume_sheet_work(self, cells: int, order_work: int) -> None:
        self._consume("cells", cells)
        self._consume("order", order_work)

    def wait(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(max(0, min(.1, end - time.monotonic(), self.remaining())))
        self.check()


@contextmanager
def job_identity_scope(scope=None):
    """同步嵌套复用身份；线程池必须显式传递同一个scope。"""
    active = _JOB_IDENTITY.get()
    if scope is None:
        scope = active if active is not None else JobIdentityScope()
    if not isinstance(scope, JobIdentityScope):
        raise SessionStopped(_JOB_STOPPED) from None
    if active is not None and active is not scope:
        active.stop()
    token = _JOB_IDENTITY.set(scope)
    try:
        with t.render_scope(scope._render_budget):
            scope.check()
            yield scope
            scope.check()
    except t.RenderLimitError:
        scope.stop()
    except SessionStopped as exc:
        scope.stop(type(exc))
    finally:
        _JOB_IDENTITY.reset(token)


def check_job_identity() -> None:
    """采集流水线内部不可脱离任务身份边界单独保存。"""
    scope = _JOB_IDENTITY.get()
    if scope is None:
        raise SessionStopped(_JOB_STOPPED) from None
    scope.check()


def run_with_job_identity(scope, func, *args, **kwargs):
    with job_identity_scope(scope):
        return func(*args, **kwargs)


def job_identity(func):
    @wraps(func)
    def guarded(*args, **kwargs):
        with job_identity_scope():
            return func(*args, **kwargs)
    return guarded


def _json_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError
        out[key] = value
    return out


def _invalid_constant(value):
    raise ValueError


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError
    return result


def _load_json(text: str, check=None):
    # 先以常量空间扫描，避免先创建海量对象后才发现节点/深度超限。
    depth = nodes = i = 0
    size = len(text)
    next_check = 0  # 每 64 KiB 一次协作检查点：单次解析开销可控，
                    # 又不因逐段核查把身份比对放大成主要耗时。
    while i < size:
        if check is not None and i >= next_check:
            check()
            next_check = i + 65536
        char = text[i]
        if char.isspace() or char in ":,":
            i += 1
            continue
        if char in "}]":
            depth -= 1
            if depth < 0:
                raise ValueError
            i += 1
            continue
        level = depth
        if char == '"':
            i += 1
            while i < size:
                if check is not None and i >= next_check:
                    check()
                    next_check = i + 65536
                if text[i] == "\\":
                    i += 2
                elif text[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            nxt = i
            while nxt < size and text[nxt].isspace():
                nxt += 1
            if nxt < size and text[nxt] == ":":
                continue  # 对象键另受原文长度约束，节点口径与树校验相同。
        elif char in "{[":
            depth += 1
            i += 1
        else:
            while i < size and not text[i].isspace() and text[i] not in ",]}:":
                if check is not None and i >= next_check:
                    check()
                    next_check = i + 65536
                i += 1
        nodes += 1
        if nodes > MAX_JSON_NODES or level > MAX_JSON_DEPTH:
            raise ValueError
    return json.loads(text, object_pairs_hook=_json_object, parse_constant=_invalid_constant,
                      parse_float=_finite_float)


def _response_boundary(func):
    """平台结构异常不把响应值通过转换异常带入 UI/日志。"""
    @wraps(func)
    def guarded(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except SessionStopped as exc:
            client = args[0] if args else kwargs.get("client")
            if isinstance(client, _SessionClient):
                client._stop(type(exc), str(exc))
            raise
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
            client = args[0] if args else kwargs.get("client")
            if isinstance(client, _SessionClient):
                client._stop(SessionStopped, "接口数据结构不可用，采集已停止")
            raise SessionStopped("接口数据结构不可用，采集已停止") from None
    return guarded


def _integer(value, minimum=0, maximum=2 ** 53 - 1) -> int:
    if type(value) is str and value.isascii() and value.isdecimal() and len(value) <= 16:
        value = int(value)
    elif type(value) is float and math.isfinite(value) and value.is_integer():
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise SessionStopped("接口数值不可用，采集已停止")
    return value


# ==================== 基础 ====================

def _cookie_jar() -> dict[str, str]:
    try:
        scope = _JOB_IDENTITY.get()
        if scope is not None:
            scope.check()
            identity = scope._identity
        else:
            identity = session.identity_snapshot().value
        return session.parse_cookie_string(identity)
    except SessionStopped:
        raise
    except Exception:  # noqa: BLE001 - 不把读取/校验失败当成匿名身份
        raise IdentityChanged(_IDENTITY_UNAVAILABLE) from None


def _xsrf(jar: dict[str, str]) -> str:
    return str(jar.get("TOK") or "")


def _login_fields() -> tuple[dict[str, str], str]:
    jar = _cookie_jar()
    if not jar:
        raise LoginRequired(_SESSION_FAILURES[LoginRequired][1])
    xsrf = _xsrf(jar)
    if not xsrf:
        raise LoginIncomplete(_SESSION_FAILURES[LoginIncomplete][1])
    return jar, xsrf


def _trusted_url(value: str):
    if (type(value) is not str or not value or len(value) > MAX_URL_LENGTH
            or any(ord(c) <= 32 or ord(c) == 127 for c in value)
            or "\\" in value):
        raise SessionStopped("请求目标不可用")
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.hostname != "docs.qq.com"
                or url.port not in (None, 443) or url.username is not None
                or url.password is not None or url.fragment
                or url.netloc.lower() not in ("docs.qq.com", "docs.qq.com:443")):
            raise ValueError
    except ValueError:
        raise SessionStopped("请求目标不可用") from None
    return url


def _validate_self_target(target) -> None:
    """u必须唯一且为空；不能把另一用户查询或JSONP当self证明。"""
    try:
        if (target.scheme, target.hostname, target.path) != principal.SELF_SOURCE:
            raise ValueError
        pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=8, encoding="utf-8", errors="strict")
        values = dict(pairs)
        if (len(values) != len(pairs) or values.get("u") != ""
                or set(values) - {"u", "xsrf", "get_vip_info"}
                or values.get("get_vip_info", "1") != "1"):
            raise ValueError
    except (ValueError, TypeError, AttributeError, UnicodeError):
        raise SessionStopped("服务器身份预检目标不可用，采集已停止") from None


def _referer(doc: dict) -> str:
    # 文档链接可能带临时参数；Referer 仅保留可信来源与路径。
    value = doc.get("url") or "https://docs.qq.com/"
    if type(value) is not str:
        raise SessionStopped("文档地址不可用")
    # 页面锚点不参与 HTTP Referer。请求目标自身仍禁止 fragment。
    url = _trusted_url(value.split("#", 1)[0])
    return urlunsplit(("https", "docs.qq.com", url.path or "/", "", ""))


def _validate_snapshot_target(target, payload, xsrf: str) -> None:
    """智能文档历史仅接入固定的只读列表协议，不接入版本还原。"""
    try:
        pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=2, encoding="utf-8", errors="strict")
        if (len(pairs) != 1 or pairs[0] != ("xsrf", xsrf)
                or type(xsrf) is not str or not 0 < len(xsrf) <= 4096
                or type(payload) is not dict or set(payload) != {"padId", "version"}
                or type(payload["padId"]) is not str
                or re.fullmatch(r"[0-9]{1,20}\$[A-Za-z0-9_-]{1,256}", payload["padId"]) is None
                or type(payload["version"]) is not int
                or not 0 <= payload["version"] <= 2**63 - 1):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        raise SessionStopped("智能文档修订请求参数不可用") from None


def _validate_member_target(target, payload, xsrf: str) -> None:
    """完整成员读取固定为文件权限 v2，禁止夹带权限修改参数。"""
    try:
        pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=2, encoding="utf-8", errors="strict")
        if (len(pairs) != 1 or pairs[0] != ("xsrf", xsrf)
                or type(xsrf) is not str or not 0 < len(xsrf) <= 4096
                or type(payload) is not dict
                or set(payload) != {"id", "type", "version", "xsrf"}
                or type(payload["id"]) is not str
                or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", payload["id"]) is None
                or type(payload["type"]) is not int or payload["type"] != 2
                or payload["version"] != "v2" or payload["xsrf"] != xsrf):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        raise SessionStopped("成员名单请求参数不可用") from None


def _validate_version_record_target(target, xsrf: str) -> None:
    """操作记录只读分页：固定 globalPadId + page + xsrf，不接入删除类操作。"""
    try:
        pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=3, encoding="utf-8", errors="strict")
        values = dict(pairs)
        page = values.get("page", "")
        if (len(values) != len(pairs)
                or set(values) != {"globalPadId", "page", "xsrf"}
                or type(xsrf) is not str or not 0 < len(xsrf) <= 4096
                or values.get("xsrf") != xsrf
                or type(values.get("globalPadId")) is not str
                or re.fullmatch(r"[0-9]{1,20}\$[A-Za-z0-9_-]{1,256}",
                                values["globalPadId"]) is None
                or not page.isascii() or not page.isdigit()
                or page != str(int(page))
                or not 1 <= int(page) <= MAX_REQUESTS):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        raise SessionStopped("操作记录请求参数不可用") from None


class _SessionClient:
    """固定一次有效身份的只读 HTTP 会话，不暴露原生传输客户端。

    请求准入使用管理器协作租约；逐块和发布前复核固定持久版本。
    不能撤回已发出的请求，响应票据只在内存丢弃。
    """

    def __init__(self, jar: dict[str, str] | None = None):
        self._scope = _JOB_IDENTITY.get()
        if self._scope is None:
            self._scope = JobIdentityScope()
        self._scope.check()
        self._failure = None
        self._closed = False
        self._requests = self._bytes = self._decoded_bytes = self._cells = 0
        self._order_work = 0
        self._started = time.monotonic()
        self._preflight_done = False
        try:
            self._identity = self._scope._identity
            current = session.parse_cookie_string(self._identity)
            if jar is not None and (type(jar) is not dict or jar != current):
                raise ValueError
            # 从当前票据重建，绝不保留调用方可变字典或响应 Set-Cookie。
            self._cookie = "; ".join(f"{name}={value}" for name, value in current.items())
            self._cookie.encode("ascii")
        except Exception:
            if self._scope is not None:
                self._scope.stop(IdentityChanged)
            raise IdentityChanged(_IDENTITY_UNAVAILABLE) from None
        try:
            self._http = httpx.Client(headers=BASE_HEADERS, timeout=TIMEOUT,
                                      follow_redirects=False, trust_env=False, verify=True)
        except Exception:
            if self._scope is not None:
                self._scope.stop()
            raise SessionStopped("网络会话不可用") from None
        try:
            self.check()
        except Exception:
            self.close()
            raise

    def _stop(self, error: type[SessionStopped], message: str | None = None):
        if message is None:
            message = _SESSION_FAILURES[error][1]
        self._failure = (error, message)
        try:
            self.close()
        finally:
            if self._scope is not None:
                self._scope.stop(error)
            raise error(message) from None

    def check(self) -> None:
        # 也供已关闭传输后的最终 DTO 校验使用；失败身份永不恢复。
        if self._scope is not None:
            try:
                self._scope.check()
            except SessionStopped as exc:
                self._stop(type(exc), str(exc))
        if self._failure is not None:
            error, message = self._failure
            raise error(message) from None
        if time.monotonic() - self._started >= MAX_SESSION_SECONDS:
            self._stop(SessionStopped, "采集超过时限，已停止")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._http.close()
            except Exception:
                raise SessionStopped("采集连接关闭失败") from None

    def __enter__(self):
        self.check()
        if self._closed:
            raise SessionStopped("采集会话已关闭")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.check()
        finally:
            self.close()

    def _validate_tree(self, data, byte_limit=None) -> None:
        stack = [(iter((data,)), 0)]
        count = 0
        text_size = 0
        while stack:
            iterator, depth = stack[-1]
            try:
                node = next(iterator)
            except StopIteration:
                stack.pop()
                continue
            count += 1
            if count % 1024 == 0:
                self.check()
            if byte_limit is not None:
                if node is not None and type(node) not in (bool, int, float, str, dict, list):
                    self._stop(SessionStopped, "请求参数不可用")
                text_size += 1 + (len(node) if type(node) is str else 0)
                if type(node) is dict:
                    if any(type(key) is not str for key in node):
                        self._stop(SessionStopped, "请求参数不可用")
                    text_size += sum(len(key) for key in node)
                if text_size > byte_limit or (type(node) is int and node.bit_length() > 4096):
                    self._stop(SessionStopped, "请求参数超过限额")
            if count > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
                self._stop(SessionStopped, "接口数据超过结构限额")
            if type(node) is float and not math.isfinite(node):
                self._stop(SessionStopped, "接口数据结构不可用")
            if type(node) is dict:
                stack.append((iter(node.values()), depth + 1))
            elif type(node) is list:
                stack.append((iter(node), depth + 1))
        self.check()

    def _validate_user_info(self, target, data: dict) -> None:
        try:
            self._scope._accept_self_response(target, data)
        except SessionStopped as exc:
            self._stop(type(exc), str(exc))
        self._preflight_done = True

    def preflight(self, doc: dict) -> None:
        """每个传输client独立复验；游客公开请求不需要认证预检。"""
        self.check()
        if self._cookie and not self._preflight_done:
            query = urlencode({"u": "", "xsrf": _xsrf(
                session.parse_cookie_string(self._identity)), "get_vip_info": 1})
            self.request_json("GET", _SELF_URL + "?" + query, doc)
        self.check()

    def request_json(self, method: str, url: str, doc: dict, payload=None) -> dict:
        self.check()
        if self._closed:
            raise SessionStopped("采集会话已关闭")
        try:
            target = _trusted_url(url)
            referer = _referer(doc)
            if (method, target.path) not in _READ_ENDPOINTS:
                raise SessionStopped("请求接口不可用")
            is_self = target.path == _SELF_PATH
            if is_self:
                _validate_self_target(target)
            if target.path == "/api/smartdoc/get/snapshots":
                _validate_snapshot_target(target, payload, _xsrf(
                    session.parse_cookie_string(self._identity)))
            if target.path == "/v2/privilege/get_user":
                _validate_member_target(target, payload, _xsrf(
                    session.parse_cookie_string(self._identity)))
            if target.path == "/cgi-go/padinfo/get_version_record":
                _validate_version_record_target(target, _xsrf(
                    session.parse_cookie_string(self._identity)))
            if method == "POST":
                if type(payload) is not dict:
                    raise SessionStopped("请求参数不可用")
                self._validate_tree(payload, byte_limit=MAX_REQUEST_BODY_BYTES)
                body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii")
                if len(body) > MAX_REQUEST_BODY_BYTES:
                    raise SessionStopped("请求参数超过限额")
            else:
                body = None
        except SessionStopped as exc:
            self._stop(SessionStopped, str(exc))
        except (TypeError, ValueError, RecursionError):
            self._stop(SessionStopped, "请求参数不可用")
        if not is_self:
            self.preflight(doc)
        if self._requests >= MAX_REQUESTS:
            self._stop(SessionStopped, "采集请求超过限额")
        self._requests += 1
        headers = {"Referer": referer, "Cookie": self._cookie}
        if body is not None:
            headers["Content-Type"] = "application/json"
        remaining = min(self._scope.remaining(),
                        MAX_SESSION_SECONDS - (time.monotonic() - self._started))
        if remaining <= 0:
            self._stop(SessionStopped, "采集超过时限，已停止")
        self.check()
        raw = bytearray()
        try:
            self._http.cookies.clear()
            with ExitStack() as response_scope:
                # 锁只覆盖实际发送与响应头准入，不覆盖整段下载。管理器完成
                # 撤销后，后续块和最终发布检查拒绝，但在途请求无法撤回。
                with self._scope.effect():
                    self._scope.reserve_request()
                    remaining = min(remaining, self._scope.remaining())
                    resp = response_scope.enter_context(self._http.stream(
                        method, url, headers=headers, content=body,
                        timeout=min(TIMEOUT, remaining), follow_redirects=False))
                self.check()
                if resp.status_code == 401:
                    self._stop(LoginRejected)
                if resp.status_code == 403:
                    self._stop(AccessDenied)
                if 300 <= resp.status_code < 400:
                    self._stop(SessionStopped, "接口重定向已拒绝")
                if not 200 <= resp.status_code < 300:
                    if is_self:
                        self._stop(PreflightUnavailable)
                    raise HttpError(f"HTTP {resp.status_code}")
                mime = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                encoding = resp.headers.get("Content-Encoding", "identity").strip().lower()
                if mime not in _JSON_TYPES or encoding not in ("", "identity"):
                    self._stop(SessionStopped, "接口返回格式不可用")
                length = resp.headers.get("Content-Length")
                if length is not None:
                    if (len(length) > 20 or not length.isascii()
                            or not length.isdecimal()):
                        self._stop(SessionStopped, "接口响应长度不可用")
                    declared = int(length)
                    if (declared > MAX_RESPONSE_BYTES
                            or declared + self._bytes > MAX_TOTAL_RESPONSE_BYTES):
                        self._stop(SessionStopped, "接口响应超过限额")
                for chunk in resp.iter_bytes():
                    self.check()
                    if (type(chunk) is not bytes
                            or len(raw) + len(chunk) > MAX_RESPONSE_BYTES
                            or self._bytes + len(chunk) > MAX_TOTAL_RESPONSE_BYTES):
                        self._stop(SessionStopped, "接口响应超过限额")
                    self._scope.consume_bytes(len(chunk))
                    raw.extend(chunk)
                    self._bytes += len(chunk)
                if length is not None and len(raw) != declared:
                    self._stop(SessionStopped, "接口响应长度不完整")
        except SessionStopped:
            raise
        except Exception:  # noqa: BLE001 - 传输/读取/关闭异常都不回显底层内容
            if is_self:
                self._stop(PreflightUnavailable)
            self.check()
            raise HttpError("网络异常，请稍后重试") from None
        finally:
            self._http.cookies.clear()
        self.check()
        try:
            text = bytes(raw).decode("utf-8-sig")
            data = _load_json(t.strip_jsonp(text) if method == "GET" and not is_self else text,
                              check=self.check)
        except (ValueError, RecursionError):
            self._stop(SessionStopped, "接口返回内容不可用")
        if type(data) is not dict:
            self._stop(SessionStopped, "接口返回结构异常")
        self._validate_tree(data)
        if is_self:
            self._validate_user_info(target, data)
        else:
            self._scope._accept_api_response(data)
        return data


def _client(jar: dict[str, str] | None = None) -> _SessionClient:
    return _SessionClient(jar)


def _get_json(client: _SessionClient, url: str, doc: dict) -> dict:
    if not isinstance(client, _SessionClient):
        raise SessionStopped("采集会话不可用")
    return client.request_json("GET", url, doc)


def _post_json(client: _SessionClient, url: str, doc: dict, payload: dict) -> dict:
    if not isinstance(client, _SessionClient):
        raise SessionStopped("采集会话不可用")
    return client.request_json("POST", url, doc, payload)


def _bounded_sheet_chunk(client: _SessionClient, chunk: dict, *, metadata=None) -> dict:
    """先约束嵌套压缩与稠密单元格预算，再交给既有表格解码器。"""
    client.check()
    try:
        if type(chunk) is not dict:
            raise ValueError
        blob = chunk.get("smartsheet")
        if not blob:
            return chunk
        if type(blob) is str:
            if blob.lstrip()[:1] in ("[", "{"):
                raw = blob.encode("utf-8")
            else:
                compressed = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
                decoder = zlib.decompressobj()
                raw = decoder.decompress(compressed, MAX_DECODED_BYTES + 1)
                if not decoder.eof or decoder.unconsumed_tail or decoder.unused_data:
                    raise ValueError
            if (len(raw) > MAX_DECODED_BYTES
                    or client._decoded_bytes + len(raw) > MAX_TOTAL_DECODED_BYTES):
                raise ValueError
            client._decoded_bytes += len(raw)
            client._scope.consume_decoded_bytes(len(raw))
            data = _load_json(raw.decode("utf-8"), check=client.check)
        else:
            data = blob
        client._validate_tree(data)
        blocks = data[0] if type(data) is list and data and type(data[0]) is list else data
        if type(blocks) is not list:
            raise ValueError
        # get/sheet only sends field/user/view definitions in the first range.
        # A continuation containing records alone must use that same verified
        # metadata before both work accounting and rendering. An explicitly
        # returned metadata block is authoritative, including an empty one.
        if metadata is not None:
            if (type(metadata) is not list
                    or any(type(block) is not dict or str(block.get('t')) != '3005'
                           for block in metadata)):
                raise ValueError
            if not any(type(block) is dict and str(block.get('t')) == '3005'
                       for block in blocks):
                blocks = [*metadata, *blocks]
                client._validate_tree(blocks)
        fields = records = 0
        field_order = record_order = 0
        for block in blocks:
            client.check()
            if type(block) is not dict:
                raise ValueError
            body = t.deep_unkey(block.get("c"))
            if type(body) is not dict:
                continue
            if str(block.get("t")) == "3005":
                parsed_fields, _, views = t.parse_meta_block({"c": body})
                fields = len(parsed_fields)
                for view in views:
                    for key in ("fieldOrder", "recordOrder"):
                        order = view.get(key) or []
                        if (type(order) is not list or any(type(item) is not str for item in order)
                                or len(set(order)) != len(order)):
                            raise ValueError
                field_order = max((len(v.get("fieldOrder") or []) for v in views), default=0)
                record_order = max((len(v.get("recordOrder") or []) for v in views), default=0)
            elif str(block.get("t")) == "3028":
                parsed_records, _ = t.parse_records_block({"c": body})
                records = len(parsed_records)
        # 既有解析器保留视图顺序里的重复项，因此按最坏输出乘积计费。
        cells = (fields + field_order) * (records + record_order)
        if cells > MAX_SHEET_CELLS or client._cells + cells > MAX_TOTAL_SHEET_CELLS:
            raise ValueError
        # 空记录/空字段的乘积为零，仍须约束既有列表 membership 的二次工作量。
        order_work = (fields * max(fields, field_order)
                      + records * max(records, record_order))
        if (fields > MAX_SHEET_FIELDS or field_order > MAX_SHEET_FIELDS * 2
                or records > MAX_SHEET_RECORDS or record_order > MAX_SHEET_RECORDS
                or order_work > MAX_SHEET_ORDER_WORK
                or client._order_work + order_work > MAX_TOTAL_SHEET_ORDER_WORK):
            raise ValueError
        client._cells += cells
        client._order_work += order_work
        client._scope.consume_sheet_work(cells, order_work)
        client.check()
        return {**chunk, "smartsheet": blocks}
    except SessionStopped:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, zlib.error):
        client._stop(SessionStopped, "表格数据不可用或超过解码限额")


def _client_vars(data: dict) -> dict:
    return data.get("clientVars") or {}


def _collab_vars(data: dict) -> dict:
    return _client_vars(data).get("collab_client_vars") or {}


def _validated_tab_ids(tabs: list[dict]) -> set[str]:
    """骨架标识必须唯一且可安全用于工作表请求；未知页面类型仍可跳过。"""
    identifiers: set[str] = set()
    for tab in tabs:
        identifier = tab.get("id") if type(tab) is dict else None
        if (type(identifier) is not str
                or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", identifier) is None
                or identifier in identifiers):
            raise HttpError("文档工作表标识无效或重复，本次同步未保存")
        identifiers.add(identifier)
    return identifiers


@_response_boundary
def doc_skeleton(client: _SessionClient, doc: dict, retries: int = 1) -> dict:
    """文档骨架：返回 rev / 工作表清单 / padId / domainId / 标题。

    大文档首次可能返回空 header，表格同步传 retries=4 多等几轮；
    指标采集只需要 padId，重试 1 次即可。
    """
    pull_layers.require("document.skeleton", pull_layers.HTTP)
    key = doc.get("key") or t.doc_key_of(doc.get("url"))
    url = t.API_BASE.format(key=quote(str(key or ""), safe=""))
    last: dict = {}
    for attempt in range(max(1, retries)):
        if attempt:
            client._scope.wait(2.0)
        data = _get_json(client, url, doc)
        cv, cc = _client_vars(data), _collab_vars(data)
        tabs = [tab for head in cc.get("header") or [] for tab in head.get("d") or []]
        _validated_tab_ids(tabs)
        pad_id = str(cv.get("padId") or cc.get("padId") or "")
        domain_id = str(cv.get("domainId") or "")
        if "$" in pad_id:
            prefix, _, plain = pad_id.partition("$")
            pad_id = plain
            domain_id = domain_id or prefix
        last = {
            "doc_key": key,
            "rev": str(cc.get("rev") or ""),
            "tabs": tabs,
            "pad_id": pad_id,
            "domain_id": domain_id or "300000000",
            "title": cv.get("title") or doc.get("name") or key,
        }
        if tabs or retries <= 1:
            return last
    return last


# ==================== 指标（浏览量 / 成员数 / 已查看人数） ====================

@_response_boundary
def _members(client: _SessionClient, doc: dict, pad_id: str, xsrf: str) -> int:
    pull_layers.require("members.collect", pull_layers.HTTP)
    if not xsrf:
        raise LoginIncomplete(_SESSION_FAILURES[LoginIncomplete][1])
    data = _post_json(client, f"{GET_COUNT_URL}?{urlencode({'u': '', 'xsrf': xsrf})}", doc,
                      {"pad_id": pad_id})
    if data.get("retcode") not in (0, None):
        raise HttpError("成员数接口拒绝访问")
    result = data["result"]
    if type(result) is not dict:
        raise SessionStopped("成员数结构不可用")
    return _integer(result["count"])


@_response_boundary
def _browse_metrics(client: _SessionClient, doc: dict, domain_id: str,
                    pad_id: str, xsrf: str) -> tuple[int | None, int | None]:
    pull_layers.require("browse.collect", pull_layers.HTTP)
    if not xsrf:
        raise LoginIncomplete(_SESSION_FAILURES[LoginIncomplete][1])
    url = f"{BROWSER_LIST_URL}?{urlencode({'u': '', 'domain_id': domain_id, 'pad_id': pad_id, 'start': 0, 'limit': 15, 'xsrf': xsrf, 't': int(time.time() * 1000)})}"
    data = _get_json(client, url, doc)
    code = data.get("retcode", data.get("ret"))
    if code not in (0, None):
        raise HttpError("浏览记录接口拒绝访问")
    views, readers = data.get("views"), data.get("total")
    return (_integer(views) if views is not None else None,
            _integer(readers) if readers is not None else None)


@job_identity
@_response_boundary
def collect_metrics(docs: list[dict], on_status=None) -> list[dict]:
    """纯 HTTP 采集浏览量 / 成员数 / 已查看人数。"""
    pull_layers.require("metrics.collect", pull_layers.HTTP)
    if not docs:
        raise RuntimeError("尚未配置任何腾讯文档，请先在「文档维护」里添加")
    jar, xsrf = _login_fields()
    results: list[dict] = []
    with _client(jar) as client:
        for i, doc in enumerate(docs, start=1):
            client.check()
            name = doc.get("name") or doc.get("key")
            if isinstance(on_status, Reporter):
                on_status.stage("读取历史指标", i - 1, len(docs))
            else:
                _emit(on_status, f"（{i}/{len(docs)}）正在读取指标：{name}")
            key = doc.get("key") or t.doc_key_of(doc.get("url"))
            base = {"key": key, "doc_key": key, "name": name,
                    "url": doc.get("url"), "ok": False}
            try:
                sk = doc_skeleton(client, doc)
                pad_id = sk["pad_id"]
                if not pad_id:
                    raise HttpError("文档骨架里没有 padId（可能无权限 / 文档已删除）")
                members = views = readers = None
                errors: list[str] = []
                try:
                    members = _members(client, doc, pad_id, xsrf)
                except SessionStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - 指标允许单边缺失
                    errors.append(f"成员数：{exc}")
                try:
                    views, readers = _browse_metrics(
                        client, doc, sk["domain_id"], pad_id, xsrf)
                except SessionStopped:
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"浏览记录：{exc}")
                if members is None and views is None:
                    raise HttpError("；".join(errors) or "指标接口无返回")
                source = "接口"
                if views is None:
                    source = "未读取到浏览量（接口）"
                if errors:
                    source += "；" + "；".join(errors)
                base.update(ok=True, views=views, members=members, readers=readers,
                            source=source, title=sk.get("title") or name)
            except SessionStopped:
                raise
            except Exception as exc:  # noqa: BLE001 - 单文档失败继续其余文档
                base["error"] = str(exc)
            results.append(base)
    client.check()
    return results


# ==================== 表格（骨架 → 逐表 → 解码） ====================

def _fetch_grid_sheet(client: _SessionClient, doc: dict, tab: dict) -> dict:
    """普通表格独立走官方只读范围接口，不放宽固定指标写回接口。"""
    from .grid_reader import GridReadError, fetch_sheet
    pull_layers.require("table.grid", pull_layers.API)
    key = doc.get("key") or t.doc_key_of(doc.get("url"))
    client.check()
    try:
        sheet = fetch_sheet(key, tab, client._scope)
    except GridReadError as exc:
        raise HttpError(str(exc)) from None
    client.check()
    return sheet


def _verify_table_capture(client: _SessionClient, doc: dict, initial: dict) -> None:
    """分表读取发布前须属于同一版本和有序目录，不能仅核对工作表集合。"""
    key = doc.get("key") or t.doc_key_of(doc.get("url"))
    latest = doc_skeleton(client, doc)

    def signature(value):
        return [(str(tab.get("id") or ""), str(tab.get("type") or ""))
                for tab in value["tabs"]]

    if (not initial.get("rev") or initial.get("doc_key") != key
            or latest.get("doc_key") != key
            or latest.get("rev") != initial["rev"]
            or signature(latest) != signature(initial)):
        raise HttpError("文档版本或工作表已变化，本次全量读取未保存，请重新同步")
    client.check()


def _source_order_rows(client: _SessionClient, merged: dict[str, dict],
                       orders: list[list[str]]) -> list[dict]:
    """合并分段源行序的先后约束；不以分块到达次序替代完整视图顺序。"""
    limit = t.MAX_SOURCE_RECORDS
    if (type(merged) is not dict or len(merged) > limit
            or type(orders) is not list or len(orders) > 60):
        raise HttpError("表格源顺序超过安全限制，本次同步未保存")
    client.check()
    first, incoming, outgoing = {}, {}, {}
    steps = edges = 0

    def checkpoint():
        nonlocal steps
        steps += 1
        if steps > limit * 16:
            raise HttpError("表格源顺序超过安全限制，本次同步未保存")
        if steps % 128 == 0:
            client.check()

    def identifier(value):
        return (type(value) is str and 1 <= len(value) <= 256
                and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None)

    for record_id, row in merged.items():
        checkpoint()
        if (not identifier(record_id) or type(row) is not dict
                or row.get("record_id") != record_id):
            raise HttpError("表格记录标识无效，本次同步未保存")
    for order in orders:
        if type(order) is not list or len(order) > limit:
            raise HttpError("表格源顺序超过安全限制，本次同步未保存")
        previous, seen = None, set()
        for record_id in order:
            checkpoint()
            if not identifier(record_id) or record_id in seen:
                raise HttpError("表格源行序无效，本次同步未保存")
            seen.add(record_id)
            if record_id not in first:
                if len(first) >= limit:
                    raise HttpError("表格源顺序超过安全限制，本次同步未保存")
                first[record_id] = len(first)
                incoming[record_id] = 0
            if previous is not None:
                targets = outgoing.setdefault(previous, set())
                if record_id not in targets:
                    edges += 1
                    if edges > limit * 2:
                        raise HttpError("表格源顺序超过安全限制，本次同步未保存")
                    targets.add(record_id)
                    incoming[record_id] += 1
            previous = record_id

    ready = []
    for record_id, count in incoming.items():
        checkpoint()
        if count == 0:
            heapq.heappush(ready, (first[record_id], record_id))
    rows, visited = [], 0
    while ready:
        checkpoint()
        _, record_id = heapq.heappop(ready)
        visited += 1
        if record_id in merged:
            rows.append(merged[record_id])
        for target in outgoing.get(record_id, ()):
            checkpoint()
            incoming[target] -= 1
            if incoming[target] == 0:
                heapq.heappush(ready, (first[target], target))
    if visited != len(first):
        raise HttpError("表格分段行序存在冲突，本次同步未保存")
    # 无源排名的记录仍保留；只有这部分沿用首次收集的相对顺序。
    for record_id, row in merged.items():
        checkpoint()
        if record_id not in first:
            rows.append(row)
    for position, row in enumerate(rows, start=1):
        checkpoint()
        row["row_no"] = position
    client.check()
    return rows


@_response_boundary
@t._render_limited
def _fetch_sheet(client: _SessionClient, doc: dict, tab: dict) -> dict:
    """纯 HTTP 分段拉取一张表，结构与非 HTTP 版 tables._fetch_sheet 一致。"""
    pull_layers.require("table.smartsheet", pull_layers.HTTP)
    key = doc.get("key") or t.doc_key_of(doc.get("url"))
    base = t.API_BASE.format(key=quote(str(key or ""), safe=""))
    columns = None
    view_identity = field_order = None
    record_orders = []
    merged: dict[str, dict] = {}
    expected = None
    start = 0
    metadata = None
    for _ in range(60):  # 60 批 × BATCH 行，足够兜住超大表
        url = f"{base}&{urlencode({'tab': tab['id'], 'startrow': start, 'endrow': start + t.BATCH})}"
        data = _get_json(client, url, doc)
        cc = _collab_vars(data)
        chunks = cc["initialAttributedText"]["text"]
        if type(chunks) is not list or not chunks or type(chunks[0]) is not dict:
            raise SessionStopped("表格数据结构不可用")
        chunk = chunks[0]
        if "smartsheet" not in chunk:
            raise SessionStopped("表格数据结构不可用")
        expected = _integer(chunk["max_row"])
        chunk = _bounded_sheet_chunk(client, chunk, metadata=metadata)
        metadata = [block for block in chunk['smartsheet']
                    if type(block) is dict and str(block.get('t')) == '3005']
        try:
            part = t.parse_chunk(chunk, tab, include_order=True)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            client._stop(SessionStopped, "表格数据结构不可用")
        client.check()
        source = part.get("source_order")
        if (type(source) is not dict
                or set(source) != {"view_index", "view_name", "field_order", "record_order"}
                or (source["view_index"] is not None
                    and (type(source["view_index"]) is not int
                         or not 0 <= source["view_index"] < t.MAX_SOURCE_RECORDS))
                or type(source["view_name"]) is not str
                or type(source["field_order"]) is not list
                or type(source["record_order"]) is not list
                or type(part.get("columns")) is not list or type(part.get("rows")) is not list):
            raise HttpError("表格视图或顺序信息无法核实，本次同步未保存")
        if part["rows"] and not part["columns"]:
            raise HttpError("表格字段缺失，无法完整读取记录，本次同步未保存")
        if part["columns"]:
            if columns and columns != part["columns"]:
                raise HttpError("表格字段在分段读取期间变化，本次同步未保存")
            columns = part["columns"]
        if source["view_index"] is not None or source["view_name"]:
            identity = (source["view_index"], source["view_name"])
            if view_identity is not None and view_identity != identity:
                raise HttpError("表格视图在分段读取期间变化，本次同步未保存")
            view_identity = identity
        if source["field_order"]:
            if field_order is not None and field_order != source["field_order"]:
                raise HttpError("表格列序在分段读取期间变化，本次同步未保存")
            field_order = source["field_order"]
        record_orders.append(source["record_order"])
        for pos, row in enumerate(part["rows"]):
            if pos % 128 == 0:
                client.check()
            merged[row["record_id"]] = row
            if len(merged) > t.MAX_SOURCE_RECORDS:
                raise HttpError("表格记录超过安全限制，本次同步未保存")

        max_row = chunk.get("max_row")
        last = chunk.get("end_row_index")
        expected = _integer(max_row)
        last = _integer(last, minimum=-1) if last is not None else None
        if not part["rows"] or last is None:
            break
        if expected is not None and int(last) + 1 >= expected:
            break
        start = int(last) + 1

    rows = _source_order_rows(client, merged, record_orders)
    return {"tab_id": tab["id"], "tab_name": tab.get("name") or tab["id"],
            "kind": tab.get("type"), "columns": columns or [], "rows": rows,
            "expected_rows": expected}


@job_identity
@_response_boundary
def collect_tables(docs: list[dict], on_status=None,
                   known_revs: dict[str, str] | None = None,
                   force: bool = False,
                   tab_ids: set[str] | None = None,
                   known_tabs: dict[str, dict[str, str]] | None = None) -> list[dict]:
    """纯 HTTP 采集智能表格和普通表格；版本与本地目录均匹配时跳过。

    tab_ids：只拉取这些子表；None = 文档内的全部可同步子表。
    known_tabs：本地已有子表的类型；须覆盖全部当前源子表，才允许按版本跳过。
    """
    if not docs:
        raise RuntimeError("尚未配置任何腾讯文档")
    known_revs = known_revs or {}
    jar = _cookie_jar()
    results: list[dict] = []
    def publish(item):
        t.validate_rendered_document(item)
        results.append(item)
    with _client(jar) as client, t.render_scope():
        for doc in docs:
            client.check()
            name = doc.get("name") or doc.get("key")
            key = doc.get("key") or t.doc_key_of(doc.get("url"))
            t.validate_rendered_document({"doc_key": key, "name": name})
            if isinstance(on_status, Reporter):
                on_status.stage("读取文档", len(results), len(docs))
            else:
                _emit(on_status, f"读取文档版本：{name}")
            try:
                sk = doc_skeleton(client, doc, retries=4)
            except SessionStopped:
                raise
            except HttpError as exc:
                publish({"doc_key": key, "name": name, "ok": False,
                                "error": str(exc), "sheets": [], "skipped": []})
                continue
            rev = sk["rev"]
            t.validate_rendered_document({"rev": rev})
            if not sk["tabs"]:
                publish({"doc_key": key, "name": name, "ok": False,
                                "error": "文档没有返回任何工作表"
                                         "（可能已删除 / 无权限 / 是旧版文档）",
                                "sheets": [], "skipped": [], "rev": rev})
                continue
            # 局部同步也携带整份源目录；持久层不能从分开的 sheets/skipped
            # 或 SQLite 插入顺序恢复跨类型、未选中子表的原有位置。
            tab_order = [tab["id"] for tab in sk["tabs"]]
            tabs = sk["tabs"]
            if tab_ids is not None:
                source_ids = {tab["id"] for tab in tabs}
                if not tab_ids or not set(tab_ids).issubset(source_ids):
                    publish({"doc_key": key, "name": name, "ok": False,
                                    "error": "目标子表不存在或已无权限访问",
                                    "sheets": [], "skipped": [], "rev": rev})
                    continue
                tabs = [tab for tab in tabs if tab["id"] in tab_ids]
                if any(tab.get("type") not in t.TABLE_KINDS for tab in tabs):
                    publish({"doc_key": key, "name": name, "ok": False,
                                    "error": "目标子表不是可同步的表格类型",
                                    "sheets": [], "skipped": [], "rev": rev})
                    continue

            expected_ids = {tab["id"] for tab in tabs
                            if tab.get("type") in t.TABLE_KINDS}
            skipped = [{"tab_id": tab["id"], "name": tab.get("name"),
                        "kind": tab.get("type")} for tab in tabs
                       if tab.get("type") not in t.TABLE_KINDS]
            if not expected_ids:
                publish({"doc_key": key, "name": name, "ok": False,
                         "error": "文档没有返回可同步的表格", "rev": rev,
                         "sheets": [], "skipped": skipped})
                continue
            if not rev:
                publish({"doc_key": key, "name": name, "ok": False,
                         "error": "文档版本不可核实，本次全量读取未保存", "rev": rev,
                         "sheets": [], "skipped": skipped})
                continue
            prev = known_revs.get(key)
            known = known_tabs.get(key) if type(known_tabs) is dict else None
            directory_known = (
                type(known) is dict
                and all(type(known.get(tab["id"])) is str
                        and known.get(tab["id"]) == tab.get("type")
                        for tab in sk["tabs"])
            )
            if not force and prev and rev and prev == rev and directory_known:
                _emit(on_status, f"文档未变化（rev={rev}），跳过拉取")
                publish({"doc_key": key, "name": name, "ok": True,
                         "rev": rev, "unchanged": True,
                         "sheets": [], "skipped": skipped, "tab_order": tab_order})
                continue

            sheets = []
            total = len(tabs)
            for index, tab in enumerate(tabs, start=1):
                kind = tab.get("type")
                if kind not in t.TABLE_KINDS:
                    continue
                if isinstance(on_status, Reporter):
                    on_status.stage("读取表格", index - 1, total)
                else:
                    _emit(on_status, f"读取表格 {tab.get('name')}（{index}/{total}）")
                try:
                    sheet = pull_layers.run_pull(
                        "table.collect",
                        selector=lambda _operation: pull_layers.table_channel(kind),
                        api=lambda: _fetch_grid_sheet(client, doc, tab),
                        http=lambda: _fetch_sheet(client, doc, tab))
                    if (type(sheet) is not dict or sheet.get("tab_id") != tab["id"]
                            or sheet.get("kind") != kind):
                        raise HttpError("表格返回标识或类型与文档清单不一致，本次同步未保存")
                except SessionStopped:
                    raise
                except HttpError as exc:
                    sheets = None
                    publish({"doc_key": key, "name": name, "ok": False,
                                    "error": f"{tab.get('name')}: {exc}",
                                    "sheets": [], "skipped": [], "rev": rev})
                    break
                sheet["doc_key"] = key
                sheets.append(sheet)
            if sheets is None:
                continue
            collected_ids = [sheet["tab_id"] for sheet in sheets]
            if (len(collected_ids) != len(set(collected_ids))
                    or set(collected_ids) != expected_ids
                    or set(collected_ids) & {item["tab_id"] for item in skipped}):
                publish({"doc_key": key, "name": name, "ok": False,
                         "error": "表格采集结果与文档清单不完整一致，本次同步未保存",
                         "sheets": [], "skipped": skipped, "rev": rev})
                continue
            try:
                _verify_table_capture(client, doc, sk)
            except SessionStopped:
                raise
            except HttpError as exc:
                publish({"doc_key": key, "name": name, "ok": False,
                         "error": str(exc), "sheets": [], "skipped": [], "rev": rev})
                continue

            # 关联字段（类型 18/21）存的是对方 recordId，要等全部表到齐再翻译成名称
            t.resolve_links(sheets)
            client.check()
            publish({"doc_key": key, "name": name, "ok": True, "rev": rev,
                            "unchanged": False, "sheets": sheets, "skipped": skipped,
                            "tab_order": tab_order})
    client.check()
    return results


def _emit(on_status: Callable[[str], None] | None, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except Exception:  # noqa: BLE001 - 状态回调不许影响采集
            pass

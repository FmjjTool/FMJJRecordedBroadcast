"""本地资料站 · 站点后台访问统计（mandisa.cn 内部 analytics API）。

数据源：``POST https://mandisa.cn/api/internal/analytics``
- 正文只传当前后台密码（+ 可选 date / scope），不需要用户名、Cookie 或 Origin；
  网页里改密后这里要跟着改，旧密码立即失效。
- 与 /admin 共用「15 分钟内最多 5 次失败」的密码配额，密码错不要反复重试；
  正常查询另有限制（全局每分钟 60 次），超限返回 429 与 Retry-After。

本地落地（与站点代码目录解耦：换「资料站目录」不会丢历史）：
- ``download/站点监控数据/访问统计.db``   按 (日期, 口径) 去重保存采集结果
- ``logs/webwiki/采集日志.log``  定时任务的无界面运行日志
- ``config/webwiki_analytics.json``       后台密码（Fernet + 本机标识派生密钥）

密码只进上面那个独立小文件，不写导出目录、不进日志、不回显；Cookie 管理器里的
真实 Cookie 与本模块无关，不做任何读写。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import urllib.error
import urllib.request
from datetime import date as day_type, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from toolbox.config_manager import get_config_dir, get_export_subdir, load_convert_config
from toolbox.durable_io import atomic_write_json
from toolbox.output_privacy import PrivacyError, json_bytes, register_secret
from toolbox.task_file_log import append_line, clean_message

from . import analytics_store as store, analytics_http as http

API_URL = "https://mandisa.cn/api/internal/analytics"
ADMIN_URL = "https://mandisa.cn/admin"

# 北京时间：站点按北京时间切日，本地也用它算「今天」
BEIJING = timezone(timedelta(hours=8))

# 统计口径：human 最严（默认），qualified 加行为合格，all 全部分类
SCOPES = (
    ("human", "严格验证（默认）"),
    ("qualified", "严格验证 + 行为合格"),
    ("all", "全部分类"),
)
SCOPE_LABELS = dict(SCOPES)

_TOTAL_KEYS = ("visitors", "sessions", "pageviews", "online")

_HTTP_HINTS = {
    400: "日期或统计口径不合法",
    401: "后台密码错误或已改密（连续失败会锁定 15 分钟）",
    403: "请求来源不在允许列表（走服务端 JSON POST 不需要 Origin）",
    405: "该接口只接受 POST",
    413: "请求正文超过 4 KiB",
    415: "该接口只接受 JSON 正文",
    503: "站点后台未配置 / 已关闭，或统计存储暂不可用",
}


class AnalyticsError(RuntimeError):
    """Fixed safe message and honest retry/partial-result classification."""
    def __init__(self, message='', *, code='failed', stop_batch=False, unknown=False):
        super().__init__(message)
        self.code, self.stop_batch, self.unknown = code, stop_batch, unknown


class EncryptionError(AnalyticsError):
    """安全保存不可用；错误文案不包含密码或底层异常。"""


class StorageError(OSError):
    def __init__(self, message='', *, unknown=False):
        super().__init__(message)
        self.unknown = unknown


_MAX_STORE_BYTES = 1024 * 1024
_MAX_REQUEST_BYTES = 4 * 1024
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_LOG_MESSAGE_BYTES = 2048
_MAX_LOG_FIELD_BYTES = 64
_MAX_FETCH_LOG_ROWS = 300
_REJECTED_LOG_TEXT = "[日志内容已拒绝]"


def _log_text(value, max_bytes: int = _MAX_LOG_MESSAGE_BYTES) -> str:
    """Bound and filter the whole value; never format or truncate an object."""
    message = _REJECTED_LOG_TEXT
    if value is None:
        message = ""
    elif type(value) is str and len(value) <= max_bytes:
        try:
            if len(value.encode("utf-8")) <= max_bytes:
                message = clean_message(value)
                if len(message.encode("utf-8")) > max_bytes:
                    message = _REJECTED_LOG_TEXT
        except Exception:  # noqa: BLE001 - unavailable filtering fails closed
            message = _REJECTED_LOG_TEXT
    # A marker may itself equal an in-memory secret. Reject instead of
    # publishing a replacement that still contains that secret.
    return json.loads(json_bytes(message))


def _public_error(message, error_type=AnalyticsError):
    try:
        message = _log_text(message)
    except Exception:  # noqa: BLE001 - even a fixed error can collide with a secret
        message = ""
    return error_type(message)


def _register_password(password) -> str:
    """Register only the in-memory request secret before any public output."""
    if type(password) is not str or not password or len(password) > 512:
        raise _public_error("后台密码格式不合法")
    try:
        password.encode("utf-8")
        register_secret(password)
    except Exception:  # noqa: BLE001 - never send a secret without output protection
        # Registration may have failed before this secret became known to the
        # filter. Even a fixed error could equal it; expose no message here.
        raise AnalyticsError() from None
    return password


def _error_message(error) -> str:
    if type(error) is AnalyticsError and len(error.args) == 1:
        return _public_error(error.args[0]).args[0]
    return _public_error("接口调用失败").args[0]


# ==================== 基础信息 ====================

def today() -> str:
    """站点口径的今天（北京时间 YYYY-MM-DD）。"""
    return datetime.now(BEIJING).strftime("%Y-%m-%d")


def api_url(context=None) -> str:
    if context is None:
        with store.configuration() as selected:
            return api_url(selected)
    value = context['convert'].get('webwiki_analytics_api')
    if value is not None and type(value) is not str:
        raise _public_error('统计接口地址未通过安全校验')
    candidate = (value or '').strip() or API_URL
    try:
        parts = urlsplit(candidate)
        if (parts.scheme != 'https' or parts.hostname not in ('mandisa.cn', 'mandisa.wiki')
                or parts.username is not None or parts.password is not None
                or parts.port not in (None,443) or parts.path != '/api/internal/analytics'
                or parts.query or parts.fragment): raise ValueError
    except (TypeError,ValueError):
        raise _public_error('统计接口地址未通过安全校验') from None
    # Normalize legacy official settings in memory; only the new host is requested.
    return API_URL


def scope_label(scope: str) -> str:
    return SCOPE_LABELS.get(str(scope or ""), str(scope or "-"))


# ==================== 密码存取（本机加密） ====================

def secret_path() -> Path:
    return get_config_dir() / "webwiki_analytics.json"


def _machine_seed() -> str:
    """本机标识（Windows MachineGuid）；取不到时退回网卡节点号。"""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography") as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
            if value:
                return str(value)
    except Exception:  # noqa: BLE001 - 非 Windows / 无权限时退回节点号
        pass
    try:
        import uuid

        node = uuid.getnode()
        if node:
            return f"node-{node}"
    except Exception:  # noqa: BLE001
        pass
    return "local-default"


def _fernet_key() -> bytes:
    """独立盐值派生密钥：与 Cookie 加密互不影响，改这里不会动已有登录态。"""
    seed = f"fmjj-webwiki-analytics-v1:{_machine_seed()}".encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(seed).digest())


def _encrypt(text: str) -> str:
    if not text:
        return ""
    try:
        from cryptography.fernet import Fernet

        return "enc:" + Fernet(_fernet_key()).encrypt(text.encode("utf-8")).decode("ascii")
    except Exception:  # noqa: BLE001 - 安全依赖或加密失败时拒绝保存
        raise EncryptionError(
            "安全保存失败：本机加密不可用，请检查依赖后重试") from None


def _decrypt(text: str) -> str:
    if not text:
        return ""
    if not text.startswith("enc:"):
        return text
    try:
        from cryptography.fernet import Fernet

        return Fernet(_fernet_key()).decrypt(text[4:].encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001 - 换机 / 重装系统后密钥不匹配
        return ""


def has_password() -> bool:
    return bool(load_password())


def load_password(context=None) -> str:
    if context is None:
        with store.configuration() as selected:
            return load_password(selected)
    value = store.read_secret(context)
    if not value: return ''
    result = _decrypt(value)
    if value.startswith('enc:') and not result:
        raise _public_error('已存访问凭据无法解密，请核对当前设置')
    return result


def _validate_store(path: Path, *, verify_encrypted: bool = True) -> None:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(candidate):
            raise ValueError("Unsafe storage path")
    if not path.exists():
        return
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Unsafe storage file")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_STORE_BYTES + 1)
    if len(raw) > _MAX_STORE_BYTES:
        raise ValueError("Storage limit exceeded")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("password"), str):
        raise ValueError("Invalid storage data")
    if verify_encrypted and data["password"].startswith("enc:") and not _decrypt(data["password"]):
        raise ValueError("Unreadable encrypted data")


def _store_payload(payload: dict) -> None:
    try:
        if len(json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")) > _MAX_STORE_BYTES:
            raise ValueError("Storage limit exceeded")
        path = secret_path()
        _validate_store(path)
        atomic_write_json(path, payload)
    except Exception:  # noqa: BLE001 - 失败不泄露路径、密码或底层异常
        raise StorageError(
            "安全保存失败：存储不可用或已有数据异常，请检查后重试") from None


def save_password(password: str) -> bool:
    """加密保存后台密码；失败抛 EncryptionError，传空串等于清除。"""
    password = str(password or "").strip()
    if not password:
        try:
            path = secret_path()
            _validate_store(path, verify_encrypted=False)
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - 清除失败不能伪报成功或泄露数据
            raise StorageError(
                "清除失败：存储不可用或已有数据异常，请检查后重试") from None
        return True
    encrypted = _encrypt(password)
    payload = {
        "password": encrypted,
        "encrypted": encrypted.startswith("enc:"),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _store_payload(payload)
    return bool(payload["encrypted"])


# ==================== 本地历史库 ====================

DB_NAME = "访问统计.db"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS snapshots (
        stat_date TEXT NOT NULL,
        scope TEXT NOT NULL,
        generated_at TEXT NOT NULL DEFAULT '',
        visitors INTEGER NOT NULL DEFAULT 0,
        sessions INTEGER NOT NULL DEFAULT 0,
        pageviews INTEGER NOT NULL DEFAULT 0,
        online INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL DEFAULT '{}',
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (stat_date, scope)
    )""",
    """CREATE TABLE IF NOT EXISTS fetch_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        stat_date TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT '',
        ok INTEGER NOT NULL DEFAULT 1,
        message TEXT NOT NULL DEFAULT ''
    )""",
)

_READY: set[str] = set()


def data_dir() -> Path:
    return get_export_subdir("webwiki_monitor")


def db_path() -> Path:
    return data_dir() / DB_NAME


def log_path() -> Path:
    from toolbox.config_manager import get_log_path
    return get_log_path("采集日志.log", "webwiki")


def _connect():
    raise StorageError('统计历史须通过受控存储入口读取')


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def normalize(data: dict, scope: str, expected_date=None) -> dict:
    scope = validate_scope(scope)
    if type(data) is not dict or data.get('scope') != scope:
        raise AnalyticsError('统计响应的口径不匹配，未保存本次数据', code='parse',stop_batch=True)
    if type(data.get('date')) is not str:
        raise AnalyticsError('统计响应缺少实际日期，未保存本次数据',code='parse',stop_batch=True)
    try:
        actual_date = validate_date(data['date'])
    except AnalyticsError:
        raise AnalyticsError('统计响应日期格式已变化，未保存本次数据',code='parse',stop_batch=True) from None
    if expected_date is not None and actual_date != expected_date:
        raise AnalyticsError('统计响应的日期不匹配，未保存本次数据', code='parse',stop_batch=True)
    generated = data.get('generated_at', '')
    totals = data.get('totals')
    try:
        valid_generated = (type(generated) is str and len(generated) <= 128
            and len(generated.encode('utf-8')) <= 128
            and not any(ord(ch)<32 or 127<=ord(ch)<=159 for ch in generated))
    except UnicodeError:
        valid_generated = False
    if (not valid_generated or type(totals) is not dict
            or any(type(totals.get(key)) is not int or not 0<=totals[key]<=2**53-1 for key in _TOTAL_KEYS)):
        raise AnalyticsError('统计响应的总量或时间格式已变化，未保存本次数据', code='parse',stop_batch=True)
    row = {'date':actual_date,'scope':scope,'generated_at':generated,
           'totals':{key:totals[key] for key in _TOTAL_KEYS}}
    try:
        if json.loads(json_bytes(row)) != row: raise ValueError
    except Exception:
        raise AnalyticsError('统计响应包含不支持内容，未保存本次数据',code='parse',stop_batch=True) from None
    return row


def save_snapshot(data: dict, scope: str, *, context=None, audit_message=None) -> dict:
    row = normalize(data,scope)
    totals = row['totals']
    fetched = datetime.now(BEIJING).strftime('%Y-%m-%d %H:%M:%S')
    result = {'stat_date':row['date'],'date':row['date'],'scope':row['scope'],
              'generated_at':row['generated_at'],**totals,'fetched_at':fetched}
    try:
        with store.database(_SCHEMA,context=context,write=True) as session:
            conn=session.connection
            values=(row['date'],row['scope'],row['generated_at'],totals['visitors'],
                    totals['sessions'],totals['pageviews'],totals['online'],
                    json.dumps(row,ensure_ascii=False,allow_nan=False),fetched)
            conn.execute('INSERT INTO snapshots (stat_date,scope,generated_at,visitors,sessions,'
                'pageviews,online,payload,fetched_at) VALUES (?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(stat_date,scope) DO UPDATE SET generated_at=excluded.generated_at,'
                'visitors=excluded.visitors,sessions=excluded.sessions,pageviews=excluded.pageviews,'
                'online=excluded.online,payload=excluded.payload,fetched_at=excluded.fetched_at', values)
            if audit_message is not None:
                _insert_log(conn,True,audit_message,row['date'],scope,fetched)
            check=conn.execute('SELECT stat_date,scope,generated_at,visitors,sessions,pageviews,'
                               'online,payload,fetched_at FROM snapshots WHERE stat_date=? AND scope=?',
                               (row['date'],scope)).fetchone()
            if tuple(check or ()) != values: raise StorageError('统计保存前核对失败')
            receipt=session.publish()
            result['save_state']='verified'
            result['recovery_backup']=receipt.get('backup','')
        return result
    except store.AnalyticsStoreError as error:
        raise StorageError(_log_text(str(error)),unknown=error.unknown) from None


def _db_path_ro() -> Path:
    with store.configuration() as context:
        return context['export'] / '站点监控数据' / DB_NAME


def load_latest_ro(scope: str | None = None) -> dict:
    rows=load_history_ro(1,scope)
    return rows[0] if rows else {}


def load_history_ro(limit: int = 14, scope: str | None = None) -> list[dict]:
    if type(limit) is not int or not 1<=limit<=300:
        raise _public_error('统计历史读取数量无效')
    with store.configuration() as context:
        selected=validate_scope(scope if scope is not None else context['convert'].get('webwiki_analytics_scope','human'))
        with store.database(_SCHEMA,context=context) as session:
            return _history_rows(session,selected,limit)


def has_today_ro(scope: str | None = None) -> bool:
    rows=load_history_ro(1,scope)
    return bool(rows and rows[0]['stat_date']==today())


def load_fetch_log_ro(limit: int = 50) -> list[dict]:
    if type(limit) is not int or not 1<=limit<=300:
        raise _public_error('统计日志读取数量无效')
    with store.database(_SCHEMA) as session:
        return _fetch_log_rows(session,limit)


def load_history(limit: int = 14, scope: str | None = None) -> list[dict]:
    return load_history_ro(limit,scope)


def deltas(row: dict, rows: list[dict]) -> tuple[int | None, int | None]:
    """用本地历史算「前一日 / 7 日前」的访客差；本地没那天的数据返回 None。"""
    scope = str(row.get("scope") or "")
    try:
        base_day = datetime.strptime(
            str(row.get("stat_date") or row.get("date") or ""), "%Y-%m-%d")
    except ValueError:
        return None, None
    index = {r.get("stat_date"): r for r in rows if str(r.get("scope") or "") == scope}
    base = _as_int(row.get("visitors"))

    def diff(days: int) -> int | None:
        day = (base_day - timedelta(days=days)).strftime("%Y-%m-%d")
        other = index.get(day)
        return None if other is None else base - _as_int(other.get("visitors"))

    return diff(1), diff(7)


def log_run(ok: bool, message: str, stat_date: str = '', scope: str = '', *, context=None) -> None:
    if type(ok) is not bool: raise _public_error('采集日志参数不合法',StorageError)
    if stat_date: validate_date(stat_date)
    if scope: validate_scope(scope)
    try:
        with store.database(_SCHEMA,context=context,write=True) as session:
            _insert_log(session.connection,ok,message,stat_date,scope,
                        datetime.now(BEIJING).strftime('%Y-%m-%d %H:%M:%S'))
            session.publish()
    except store.AnalyticsStoreError as error:
        raise StorageError(_log_text(str(error)),unknown=error.unknown) from None


# ==================== 接口调用 ====================

def _http_message(error: urllib.error.HTTPError) -> str:
    code = int(getattr(error, "code", 0) or 0)
    hint = _HTTP_HINTS.get(code, "接口返回异常")
    if code == 429:
        retry = ""
        try:
            retry = str(error.headers.get("Retry-After") or "").strip()
        except Exception:  # noqa: BLE001
            retry = ""
        hint = f"查询过快或密码尝试过多，请 {retry or '稍后'} 秒后重试" if retry \
            else "查询过快或密码尝试过多，请稍后重试"
    return f"HTTP {code}：{hint}"


def _post(body: dict, timeout: float, direct: bool = True, *, cancelled=None, context=None) -> dict:
    return http.post(api_url(context),body,timeout,cancelled=cancelled)


def _network_hint(error: BaseException) -> str:
    reason = getattr(error, "reason", None) or error
    text = str(reason).strip() or error.__class__.__name__
    return text[:160]


def fetch(password: str, date: str | None = None, scope: str = 'human',
          timeout: float = 20.0, *, is_cancelled=None, context=None) -> dict:
    scope=validate_scope(scope)
    target=validate_date(date)
    password=_register_password(password)
    if type(timeout) not in (int,float) or not .1<=timeout<=60:
        raise _public_error('网络超时参数不合法')
    _active(is_cancelled)
    try:
        result=_post({'password':password,'scope':scope,'date':target},timeout,True,
                     cancelled=is_cancelled,context=context)
    except http.AnalyticsHTTPError as error:
        raise AnalyticsError(_log_text(str(error)),code=error.code,stop_batch=error.stop_batch) from None
    except AnalyticsError: raise
    except Exception:
        raise AnalyticsError('统计请求未能安全完成',code='transport',stop_batch=True) from None
    _active(is_cancelled)
    if type(result) is not dict or type(result.get('code')) is not int:
        raise AnalyticsError('统计响应格式已变化，未保存本次数据',code='parse',stop_batch=True)
    if result['code']!=0:
        raise AnalyticsError('统计接口拒绝本次查询，已停止后续查询',code='remote',stop_batch=True)
    return normalize(result.get('data'),scope,target)


def collect(scope: str | None = None, date: str | None = None, log=None, *,
            is_cancelled=None, context=None) -> dict:
    if context is None:
        with store.configuration() as selected:
            return collect(scope,date,log,is_cancelled=is_cancelled,context=selected)
    scope=validate_scope(scope if scope is not None else context['convert'].get('webwiki_analytics_scope','human'))
    target=validate_date(date)
    _active(is_cancelled)
    password=load_password(context)
    if not password: raise AnalyticsError('需要验证访问权限',code='credential',stop_batch=True)
    password=_register_password(password)
    def say(message):
        if callable(log):
            try: log(_log_text(message))
            except Exception: pass
    say(f'查询站点统计（{scope_label(scope)}，{target}）')
    try:
        data=fetch(password,target,scope,is_cancelled=is_cancelled,context=context)
    except AnalyticsError as error:
        if error.code!='cancelled':
            try: log_run(False,_error_message(error),target,scope,context=context)
            except (StorageError,store.AnalyticsStoreError): pass
        raise
    _active(is_cancelled)
    totals=data['totals']
    message=(f"{target} 访客 {totals['visitors']} · 打开 {totals['sessions']}"
             f" · 浏览量 {totals['pageviews']} · 在线 {totals['online']}")
    row=save_snapshot(data,scope,context=context,audit_message=message)
    say(message)
    return row


def append_job_log(text: str) -> None:
    """先脱敏再追加；单行16KiB、文件2MiB，满/忙/不可用拒绝新增。"""
    try:
        message = json.loads(json_bytes(clean_message(text)))
        # Only the log owner may create logs/; business/export roots stay untouched.
        append_line(log_path(), message)
    except Exception:  # noqa: BLE001 - no raw diagnostic fallback
        pass


def validate_scope(value):
    if type(value) is not str or value not in SCOPE_LABELS:
        raise _public_error('统计口径无效，请重新选择')
    return value


def validate_date(value, *, base=None):
    base = base or today()
    if value is None: value=base
    try:
        if type(value) is not str or len(value)!=10: raise ValueError
        parsed=day_type.fromisoformat(value)
        if parsed.isoformat()!=value or not 0<=(day_type.fromisoformat(base)-parsed).days<=90:
            raise ValueError
    except (ValueError,TypeError):
        raise _public_error('统计日期须为今天或近90天内的有效日期') from None
    return value


def _active(cancelled):
    if cancelled is not None and cancelled():
        raise AnalyticsError('已取消查询，已核对的数据保留',code='cancelled',stop_batch=True)


def _insert_log(conn,ok,message,stat_date,scope,stamp):
    values=json.loads(json_bytes([_log_text(stamp,64),_log_text(stat_date,64),
        _log_text(scope,64),1 if ok else 0,_log_text(message)]))
    conn.execute('INSERT INTO fetch_log (at,stat_date,scope,ok,message) VALUES (?,?,?,?,?)',values)
    conn.execute('DELETE FROM fetch_log WHERE id <= (SELECT MAX(id) FROM fetch_log)-300')


def _history_rows(session,scope,limit):
    if session is None: return []
    conn=session.connection
    keys=('stat_date','scope','generated_at','visitors','sessions','pageviews','online','fetched_at')
    rows=conn.execute('SELECT '+','.join(keys)+' FROM snapshots WHERE scope=? '
                      'ORDER BY stat_date DESC,fetched_at DESC LIMIT ?',(scope,limit)).fetchall()
    return [dict(zip(keys,row)) for row in rows]


def _fetch_log_rows(session,limit):
    if session is None: return []
    conn=session.connection
    columns=[];params=[]
    for name,cap in (('at',64),('stat_date',64),('scope',64),('message',2048)):
        columns.append(f"CASE WHEN typeof({name})='text' AND length(CAST({name} AS BLOB))<=? THEN {name} ELSE ? END")
        params.extend((cap,_REJECTED_LOG_TEXT))
    columns.append("CASE WHEN typeof(ok)='integer' AND ok IN(0,1) THEN ok ELSE 0 END")
    params.append(limit)
    rows=conn.execute('SELECT '+','.join(columns)+' FROM fetch_log ORDER BY id DESC LIMIT ?',params).fetchall()
    result=[{'at':_log_text(row[0],64),'stat_date':_log_text(row[1],64),
             'scope':_log_text(row[2],64),'message':_log_text(row[3]),'ok':row[4]} for row in rows]
    return json.loads(json_bytes(result))


def overview_ro(scope=None):
    with store.configuration() as context:
        selected=validate_scope(scope if scope is not None else context['convert'].get('webwiki_analytics_scope','human'))
        with store.database(_SCHEMA,context=context) as session:
            history=_history_rows(session,selected,90)
            latest=history[0] if history else {}
            return {'scope':selected,'scope_label':scope_label(selected),
                    'scope_options':[{'value':key,'label':label} for key,label in SCOPES],
                    'today':today(),'min_date':(day_type.fromisoformat(today())-timedelta(days=90)).isoformat(),
                    'latest':latest,'history':history,'fetch_log':_fetch_log_rows(session,50),
                    'has_today':bool(latest and latest['stat_date']==today()),
                    'state':'ready' if history else 'empty'}

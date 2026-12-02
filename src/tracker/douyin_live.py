# -*- coding: utf-8 -*-
"""抖音直播历史（直播动态）采集与缓存。

数据链路（2026-11-04 实测，见 _smoke/_smoke_dy_live_history.py）：
- 接口：GET webcast.amemv.com/webcast/moment/audience_show/
  ?aid=6383&app_name=douyin_web&max_time={游标}&anchor_id={数字uid}
  纯游客可用（无需 Cookie/a_bogus），每页固定 5 条，has_more/max_time 链式翻页。
- uid 解析：抖音号直解直播间页 HTML anchor 块；sec_uid 走 iesdouyin 分享页
  SSR（直播动态卡 goto_url 带 anchor_id），该页被 JSVM 风控壳保护时回退到
  profile 采集器三级链路。解析出的 uid 记回账号配置 douyin_uid，下次免解析；
  profile 采集返回的 record.uid 优先级最高。
- 回放：web 端拿不到官方回放（App 专属），本模块只存直播场次记录。

缓存保持追加写入；读取时统一按开播时间降序，兼容既有缓存的混合顺序，
不因展示排序改写缓存。空值或无法解析的开播时间排在最后。
"""
import re
import time
from contextlib import closing
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import requests

from .accounts import _xlsx_path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
API = "https://webcast.amemv.com/webcast/moment/audience_show/"

SEC_UID_RE = re.compile(r"MS4wLjABAAAA[\w-]+")

_MAX_JSON_BYTES = 1024 * 1024
_MAX_HTML_BYTES = 2 * 1024 * 1024
_MAX_PAGES = 20
_MAX_PAGE_ROWS = 5  # audience_show 的既有协议每页固定五场。
_MAX_REDIRECTS = 5
_RESOLVE_SECONDS = 120.0
_HISTORY_SECONDS = 120.0
_RESPONSE_SECONDS = 25.0
_ID_RE = re.compile(r"[0-9]{1,32}\Z")
_ROOM_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SEC_RE = re.compile(r"MS4wLjABAAAA[A-Za-z0-9_-]{1,244}\Z")
_REDIRECT_CODES = frozenset((301, 302, 303, 307, 308))


class _LiveBoundaryError(RuntimeError):
    """Only fixed, credential-free messages may leave this adapter."""


def _invalid(message="抖音直播历史返回格式已变化，请稍后重试"):
    raise _LiveBoundaryError(message)


def _deadline(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _invalid("抖音直播历史请求超时，请稍后重试")
    return remaining


def _identifier(value, pattern, message):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        _invalid(message)
    return value


def _number(value, *, maximum=253402214399):
    """Protocol integers may be decimal strings, never booleans or floats."""
    if isinstance(value, bool):
        _invalid()
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,32}", value):
        number = int(value)
    else:
        _invalid()
    if not 0 <= number <= maximum:
        _invalid()
    return number


def _split_url(value):
    # Check before urlsplit: it silently strips several control characters.
    if (not isinstance(value, str) or not value or len(value) > 4096
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)
            or "\\" in value):
        _invalid("抖音账号链接无效")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)
                or parsed.hostname not in {"v.douyin.com", "www.douyin.com", "douyin.com",
                                           "www.iesdouyin.com", "live.douyin.com",
                                           "webcast.amemv.com"}):
            _invalid("抖音账号链接无效")
    except ValueError:
        _invalid("抖音账号链接无效")
    return parsed


def _account_target(value):
    """Accept only observed account routes; identity never comes from a query."""
    parsed = _split_url(value)
    host, path = parsed.hostname, parsed.path
    if host == "v.douyin.com" and re.fullmatch(r"/[A-Za-z0-9_-]{1,128}/?", path):
        return "short", path.strip("/")
    if host in ("www.douyin.com", "douyin.com"):
        match = re.fullmatch(r"/user/(MS4wLjABAAAA[A-Za-z0-9_-]{1,244})/?", path)
        if match:
            return "sec", match.group(1)
        match = re.fullmatch(r"/([A-Za-z0-9_-]{1,128})/?", path)
        if match and match.group(1) not in {"user", "share"}:
            identity = match.group(1)
            if identity.isdigit():
                return "uid", _identifier(identity, _ID_RE, "抖音用户标识无效")
            return "room", identity
    if host == "www.iesdouyin.com":
        match = re.fullmatch(r"/share/user/(MS4wLjABAAAA[A-Za-z0-9_-]{1,244})/?", path)
        if match:
            return "sec", match.group(1)
    if host == "live.douyin.com":
        match = re.fullmatch(r"/([A-Za-z0-9_-]{1,128})/?", path)
        if match:
            return "room", match.group(1)
    _invalid("抖音账号链接无效")


def _one_header(response, name):
    """Reject ambiguous framing and redirect metadata, including duplicate lines."""
    raw_headers = getattr(getattr(response, "raw", None), "headers", None)
    getlist = getattr(raw_headers, "getlist", None)
    if callable(getlist):
        values = list(getlist(name))
    else:
        headers = getattr(response, "headers", None)
        if not hasattr(headers, "items"):
            _invalid()
        values = [v for k, v in headers.items() if str(k).lower() == name.lower()]
    if len(values) > 1 or any(not isinstance(v, str) for v in values):
        _invalid()
    value = values[0] if values else ""
    if len(value) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        _invalid()
    return value.strip()


def _response_status(response, url):
    status = getattr(response, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int):
        _invalid()
    actual = _split_url(getattr(response, "url", ""))
    expected = _split_url(url)
    if ((actual.hostname, actual.path) != (expected.hostname, expected.path)
            or actual.fragment):
        _invalid()
    return status


def _get(session, url, deadline, *, params=None):
    remaining = _deadline(deadline)
    try:
        return session.get(url, params=params, stream=True, allow_redirects=False,
                           timeout=(min(5.0, remaining), min(15.0, remaining)))
    except Exception:
        _invalid("抖音直播历史网络请求失败，请稍后重试")


def _read(response, url, deadline, maximum, media_types):
    if not 200 <= _response_status(response, url) < 300:
        _invalid("抖音直播历史请求被拒绝，请稍后重试")
    media = _one_header(response, "Content-Type").partition(";")[0].strip().lower()
    if media not in media_types:
        _invalid()
    length = _one_header(response, "Content-Length")
    if length and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) > maximum):
        _invalid("抖音直播历史响应超出限制或格式无效")
    transfer = _one_header(response, "Transfer-Encoding").lower()
    if transfer not in ("", "chunked") or transfer and length:
        _invalid()
    # iter_content yields decompressed bytes: compressed responses share the same cap.
    deadline = min(deadline, time.monotonic() + _RESPONSE_SECONDS)
    body = bytearray()
    try:
        _deadline(deadline)
        for chunk in response.iter_content(chunk_size=8192):
            _deadline(deadline)
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                _invalid()
            if len(body) + len(chunk) > maximum:
                _invalid("抖音直播历史响应超出限制或格式无效")
            body.extend(chunk)
        _deadline(deadline)
    except _LiveBoundaryError:
        raise
    except Exception:
        _invalid("抖音直播历史响应读取失败，请稍后重试")
    return bytes(body)


def _json(response, url, deadline):
    body = _read(response, url, deadline, _MAX_JSON_BYTES, {"application/json"})
    try:
        # Keep history-cache imports independent of optional profile collectors.
        from .collectors._http_safety import parse_json_document
        value = parse_json_document(body)
        # Bound nesting and aggregate node count before any domain traversal.
        stack, count = [(value, 0)], 0
        while stack:
            item, depth = stack.pop()
            count += 1
            if depth > 32 or count > 50000:
                _invalid()
            if isinstance(item, dict):
                stack.extend((v, depth + 1) for v in item.values())
            elif isinstance(item, list):
                stack.extend((v, depth + 1) for v in item)
        return value
    except _LiveBoundaryError:
        raise
    except Exception:
        _invalid()


def _html(session, url, deadline, target):
    seen = set()
    for hop in range(_MAX_REDIRECTS + 1):
        _deadline(deadline)
        if url in seen or _account_target(url) != target:
            _invalid("抖音账号页面跳转无效")
        seen.add(url)
        with closing(_get(session, url, deadline)) as response:
            status = _response_status(response, url)
            if status in _REDIRECT_CODES:
                location = _one_header(response, "Location")
                if not location or hop == _MAX_REDIRECTS:
                    _invalid("抖音账号页面跳转无效")
                url = urljoin(url, location)
                continue
            body = _read(response, url, deadline, _MAX_HTML_BYTES, {"text/html", "application/xhtml+xml"})
            charset = _one_header(response, "Content-Type")
            match = re.search(r"(?:^|;)\s*charset\s*=\s*['\"]?([A-Za-z0-9._-]{1,40})", charset, re.I)
            encoding = match.group(1) if match else "utf-8"
            try:
                return body.decode(encoding, errors="strict")
            except (LookupError, UnicodeError):
                _invalid()
    _invalid("抖音账号页面跳转无效")

# 直播历史 sheet 列（room_id 必须按文本写入，纯数字会被 Excel 转浮点丢精度）
_LIVE_HEADERS = ["开播时间", "结束时间", "时长(分钟)", "标题", "房间号", "隐藏"]


def _session() -> requests.Session:
    s = requests.Session()
    try:
        # These public endpoints never use netrc, environment proxies or stored credentials.
        s.trust_env = False
        s.headers.update({"User-Agent": UA, "Referer": "https://live.douyin.com/"})
        return s
    except Exception:
        s.close()
        _invalid("抖音直播历史请求初始化失败")


def resolve_by_sec_uid(sec_uid: str) -> str:
    """sec_uid → 数字 uid。首选 iesdouyin 分享页 SSR（快）；
    该页被 JSVM 风控壳保护时（2026-11 起常见），回退到已有 profile 采集器的
    有界回退链路拿 uid；网络或响应安全校验失败时不回退。"""
    sec_uid = _identifier(sec_uid, _SEC_RE, "抖音用户标识无效")
    with closing(_session()) as session:
        return _resolve_by_sec_uid(session, sec_uid, time.monotonic() + _RESOLVE_SECONDS)


def _resolve_by_sec_uid(session, sec_uid, deadline):
    html = _html(session, f"https://www.iesdouyin.com/share/user/{sec_uid}",
                 deadline, ("sec", sec_uid))
    identities = set(re.findall(r"anchor_id%3D([0-9]{1,32})(?=[^A-Za-z0-9_-]|$)", html))
    identities.update(re.findall(r'"anchor_id"\s*:\s*"([0-9]{1,32})"', html))
    identities.update(re.findall(r'"anchor_id"\s*:\s*([0-9]{1,32})(?=\s*[,}])', html))
    if len(identities) > 1:
        _invalid("抖音用户标识返回不一致，请稍后重试")
    if identities:
        return identities.pop()
    _deadline(deadline)
    try:
        from .collectors.douyin import _sync_collect
        rec = _sync_collect(sec_uid)
    except Exception:
        _invalid("抖音用户标识暂时无法解析，请稍后重试")
    _deadline(deadline)
    if isinstance(rec, dict) and not rec.get("error"):
        value = rec.get("uid")
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str) and _ID_RE.fullmatch(value):
            return value
    _invalid("抖音用户标识暂时无法解析，请稍后重试")


def resolve_by_douyin_id(douyin_id: str) -> str:
    """抖音号 → 数字 uid（直播间页 HTML anchor 块直解，游客稳定；room/enter 兜底）。"""
    douyin_id = _identifier(douyin_id, _ROOM_RE, "抖音直播间标识无效")
    with closing(_session()) as session:
        return _resolve_by_douyin_id(session, douyin_id, time.monotonic() + _RESOLVE_SECONDS)


def _resolve_by_douyin_id(session, douyin_id, deadline):
    html = _html(session, f"https://live.douyin.com/{douyin_id}", deadline, ("room", douyin_id))
    norm = html.replace('\\"', '"')  # SSR 有转义/非转义两种变体，先归一
    m = re.search(rf'"web_rid":"{re.escape(douyin_id)}"[\s\S]{{0,800}}?'
                  r'"anchor":\{"id_str":"([0-9]{1,32})","sec_uid":"([^"]+)"'
                  r'\s*,"nickname":"([^"]*)"', norm)
    if m:
        return m.group(1)
    url = "https://live.douyin.com/webcast/room/web/enter/"
    with closing(_get(session, url, deadline, params={
            "aid": "6383", "app_name": "douyin_web", "live_id": "1",
            "device_platform": "web", "language": "zh-CN", "web_rid": douyin_id,
    })) as response:
        data = _json(response, url, deadline)
    if (type(data.get("status_code")) is not int or data["status_code"] != 0
            or not isinstance(data.get("data"), dict)
            or not isinstance(data["data"].get("user"), dict)):
        _invalid()
    return _identifier(data["data"]["user"].get("id_str"), _ID_RE,
                       "抖音直播间未返回有效用户标识")


def resolve_uid_from_url(url: str) -> str:
    """账号链接 → 数字 uid：sec_uid 走分享页 SSR，抖音号直解直播间页，纯数字直接用。"""
    if isinstance(url, str):
        url = url.strip(" ")
    if isinstance(url, str) and _ID_RE.fullmatch(url):
        return url
    if isinstance(url, str) and _SEC_RE.fullmatch(url):
        return resolve_by_sec_uid(url)
    target = _account_target(url)
    deadline = time.monotonic() + _RESOLVE_SECONDS
    with closing(_session()) as session:
        if target[0] == "short":
            seen = set()
            for hop in range(_MAX_REDIRECTS + 1):
                _deadline(deadline)
                if url in seen:
                    _invalid("抖音短链接跳转无效")
                seen.add(url)
                target = _account_target(url)
                if target[0] != "short":
                    break
                with closing(_get(session, url, deadline)) as response:
                    status = _response_status(response, url)
                    location = _one_header(response, "Location")
                    if status not in _REDIRECT_CODES or not location or hop == _MAX_REDIRECTS:
                        _invalid("抖音短链接跳转无效")
                    url = urljoin(url, location)
            else:
                _invalid("抖音短链接跳转无效")
        if target[0] == "uid":
            return target[1]
        if target[0] == "sec":
            return _resolve_by_sec_uid(session, target[1], deadline)
        if target[0] == "room":
            return _resolve_by_douyin_id(session, target[1], deadline)
    _invalid("链接无法解析出抖音用户标识")


def fetch_live_history(uid: str, max_pages: int = 20) -> list:
    """audience_show 链式翻页（每页 5 条，最多 100 场）。返回 [{start,end,dur,title,room_id,hide}]，最新在前。"""
    uid = _identifier(uid, _ID_RE, "抖音用户标识无效")
    if type(max_pages) is not int or not 1 <= max_pages <= _MAX_PAGES:
        _invalid("直播历史页数需为 1–20 的整数")
    deadline = time.monotonic() + _HISTORY_SECONDS
    rows, cursor, seen, page_keys = [], 0, set(), set()
    with closing(_session()) as session:
        for page in range(max_pages):
            _deadline(deadline)
            with closing(_get(session, API, deadline, params={
                    "aid": "6383", "app_name": "douyin_web",
                    "max_time": str(cursor), "anchor_id": uid,
            })) as response:
                payload = _json(response, API, deadline)
            if type(payload.get("status_code")) is not int or payload["status_code"] != 0:
                _invalid("抖音直播历史请求被拒绝，请稍后重试")
            data = payload.get("data")
            if (not isinstance(data, dict) or "history_data" not in data
                    or not isinstance(data["history_data"], (list, type(None)))):
                _invalid()
            records = data["history_data"] or []
            more = data.get("has_more")
            if not (isinstance(more, bool) or type(more) is int and more in (0, 1)):
                _invalid()
            if len(records) > _MAX_PAGE_ROWS or more and not records:
                _invalid()
            parsed = [_history_record(record) for record in records]
            key = tuple((record["room_id"], record["start"], record["title"]) for record in parsed)
            if parsed and key in page_keys:
                _invalid("抖音直播历史分页未推进，请稍后重试")
            page_keys.add(key)
            rows.extend(parsed)
            if not more:
                break
            next_cursor = _number(data.get("max_time"), maximum=9223372036854775807)
            if not next_cursor or next_cursor in seen or cursor and next_cursor >= cursor:
                _invalid("抖音直播历史分页未推进，请稍后重试")
            seen.add(next_cursor)
            cursor = next_cursor
            if page + 1 < max_pages:
                time.sleep(min(0.3, _deadline(deadline)))
    return rows


def _history_record(record):
    if not isinstance(record, dict):
        _invalid()
    st = _number(record.get("start_time") if record.get("start_time") is not None else 0)
    et = _number(record.get("end_time") if record.get("end_time") is not None else 0)
    if st and et and et < st:
        _invalid()
    room = record.get("room_id_str")
    if room is None or room == "":
        room = record.get("room_id")
    if room is None or room == "":
        room = ""
    elif isinstance(room, int) and not isinstance(room, bool):
        room = str(room)
    if not isinstance(room, str) or room and not _ID_RE.fullmatch(room):
        _invalid()
    if not room and not st:
        _invalid()
    title = record.get("title", "")
    if (not isinstance(title, str) or len(title) > 8192 or title.lstrip().startswith("=")
            or any(ord(ch) < 32 and ch not in "\t\n\r" or 0xD800 <= ord(ch) <= 0xDFFF
                   or ord(ch) in (0xFFFE, 0xFFFF) for ch in title)):
        _invalid()
    hidden = record.get("is_hide", False)
    if not (isinstance(hidden, bool) or type(hidden) is int and hidden in (0, 1)):
        _invalid()
    try:
        return {"start": datetime.fromtimestamp(st).strftime("%Y-%m-%d %H:%M") if st else "",
                "end": datetime.fromtimestamp(et).strftime("%Y-%m-%d %H:%M") if et else "",
                "dur": (et - st) // 60 if st and et else "", "title": title,
                "room_id": room, "hide": "是" if hidden else "否"}
    except (ValueError, OverflowError, OSError):
        _invalid()


def save_live_history(name: str, rows: list) -> int:
    """合并直播场次到账号 xlsx 的「直播历史」sheet（按房间号去重），返回新增条数。"""
    import openpyxl
    path = _xlsx_path(name)
    existing = set()
    if path.exists():
        wb = openpyxl.load_workbook(path)
        if "直播历史" in wb.sheetnames:
            for row in wb["直播历史"].iter_rows(min_row=2, values_only=True):
                if row and (row[4] or row[0]):
                    rid = str(row[4] or "")
                    existing.add(rid or f"{row[0]}|{row[3]}")
                    # 无房间号的历史导入行与接口行可能同场，额外登记时间+标题键防重复
                    if rid:
                        existing.add(f"{row[0]}|{row[3]}")
    else:
        wb = openpyxl.Workbook()
        ws0 = wb.active
        ws0.title = "指标数据"
        from .accounts import _RECORD_FIELDS
        ws0.append(["time"] + _RECORD_FIELDS)  # 与 save_history 同结构，保证表头先落盘
    if "直播历史" not in wb.sheetnames:
        ws = wb.create_sheet("直播历史")
        ws.append(_LIVE_HEADERS)
    else:
        ws = wb["直播历史"]
    new = 0
    for r in rows:  # 新场次追加到末尾；展示顺序由 load_live_history 统一处理
        rid = str(r.get("room_id") or "")
        # 折叠组等场次可能无 room_id，退化用「开播时间+标题」作合并键
        key = rid or f"{r.get('start', '')}|{r.get('title', '')}"
        if key in existing:
            continue
        existing.add(key)
        ws.append([r.get("start", ""), r.get("end", ""), r.get("dur", ""),
                   r.get("title", ""), rid, r.get("hide", "否")])
        new += 1
    if new:
        wb.save(path)
    return new


def load_live_history(name: str) -> list:
    """读取账号「直播历史」sheet，返回 [{start,end,dur,title,room_id,hide}]（最新在前）。无缓存返回 []。"""
    import openpyxl
    path = _xlsx_path(name)
    if not path.exists():
        return []
    try:
        wb = openpyxl.load_workbook(path)
        if "直播历史" not in wb.sheetnames:
            return []
        rows = list(wb["直播历史"].iter_rows(min_row=2, values_only=True))
    except Exception:
        return []
    out = []
    for row in rows:
        if not row or (not row[4] and not row[0]):
            continue
        out.append({"start": row[0] or "", "end": row[1] or "",
                    "dur": row[2] if row[2] not in (None, "") else "",
                    "title": row[3] or "", "room_id": str(row[4]),
                    "hide": row[5] or "否"})

    def start_key(record):
        try:
            value = datetime.fromisoformat(str(record["start"]).strip())
            return (value.year, value.month, value.day,
                    value.hour, value.minute, value.second, value.microsecond)
        except (ValueError, TypeError):
            return (0,) * 7

    out.sort(key=start_key, reverse=True)
    return out


def collect_and_save(acc: dict, uid: str = None) -> dict:
    """采集直播历史并合并进账号缓存（追踪页采集入口）。返回 {total, new, uid, error}。

    uid 优先级：profile 采集返回的 record.uid → 账号配置缓存的 douyin_uid → 链接解析。
    """
    try:
        uid = (uid or "").strip() or (acc.get("douyin_uid") or "").strip()
        if not uid:
            uid = resolve_uid_from_url(acc.get("url", ""))
        rows = fetch_live_history(uid)
        new = save_live_history(acc.get("name", "未命名"), rows)
        cached = len(load_live_history(acc.get("name", "未命名")))
        _persist_uid(acc, uid)
        return {"total": len(rows), "new": new, "cached": cached, "uid": uid, "error": ""}
    except _LiveBoundaryError as exc:
        return {"total": None, "new": 0, "uid": None, "error": str(exc)}
    except Exception:
        return {"total": None, "new": 0, "uid": None,
                "error": "抖音直播历史采集或保存失败，请稍后重试"}


def _persist_uid(acc: dict, uid: str):
    """把解析出的数字 uid 记回账号配置（douyin_uid），下次采集免解析。"""
    if acc.get("douyin_uid") == uid or not (acc.get("url") or "").strip():
        return
    try:
        from .accounts import load_accounts, save_accounts
        accounts = load_accounts()
        for a in accounts:
            if a.get("url") == acc.get("url"):
                a["douyin_uid"] = uid
                save_accounts(accounts)
                break
    except Exception:
        pass

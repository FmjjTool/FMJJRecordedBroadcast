"""账号登录状态中间层：登录态检测只在这里发生。

三层职责分工：
    account_registry   账号身份与所属功能（四份主数据是唯一事实来源）
    account_health     各平台登录态检测 + 结果落盘   ← 本模块
    GUI                「登录状态」页签 / 侧栏卡片，只读 status() / states()

为什么必须单独一层：
- 检测要联网（每个平台一次接口校验），不能放在绘制路径上；
- 结果要跨会话保留（「最后正常时间」只有落盘才有意义）；
- 登录态按平台维护（一个平台一张票），同一份结果要给「登录状态」页签和侧栏卡片
  同时使用，检测逻辑只写一处，避免两边各问一遍、结论互相打架。

状态（界面绿/黄/红/灰）：
    ok      已登录（站内接口确认票有效）
    warn    无法验证（附固定的本地检测原因，不代表登录失效）
    bad     未登录 / 登录态已失效
    unknown 还没检测过
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from tracker import kuaishou_health as _kuaishou_health
    _kuaishou_health.install()
except Exception:  # 登录健康层不能因单个平台的兼容钩子失效而整体不可用
    _kuaishou_health = None

# ==================== 常量 ====================

CACHE_NAME = "account_health.json"
CACHE_VERSION = 2  # v2：记录键从「账号」改为「平台登录态」
MAX_CACHE_BYTES = 64 * 1024
MAX_PLATFORM_ENTRIES = 32
# 登录态多久算「过期」：只用于界面标注（stale），不再驱动自动重测——
# 自动检测只在进入软件时跑一遍、以及单个平台刚登录时补测一次。
STALE_SECONDS = 6 * 3600
DEFAULT_WORKERS = 4

STATE_OK = "ok"
STATE_WARN = "warn"
STATE_BAD = "bad"
STATE_UNKNOWN = "unknown"

STATE_TEXT = {STATE_OK: "已登录", STATE_WARN: "无法验证", STATE_BAD: "未登录",
              STATE_UNKNOWN: "未检测"}

# Only fixed local text crosses the probe -> cache -> UI boundary.  Never use
# remote messages, exception strings or unknown reason values as display text.
_WARNING_MESSAGES = {
    "invalid_input": ("信息格式不兼容", "登录信息格式不兼容，暂时无法确认账号"),
    "missing_fields": ("缺少校验信息", "缺少校验所需信息，暂时无法确认账号"),
    "web_verification_unsupported": (
        "网页登录暂不支持校验",
        "当前网页登录暂不支持校验，无法确认登录状态；不代表已失效，无需因此反复登录"),
    "busy": ("检测繁忙", "检测繁忙，请稍后点击「验证」重试"),
    "cancelled": ("检测已停止", "检测已停止，可点击「验证」重试"),
    "timeout": ("检测超时", "检测超时，请稍后点击「验证」重试"),
    "network": ("网络连接未完成", "网络或安全连接未完成，请检查网络后重试"),
    "platform_restricted": ("平台限制检测", "平台暂时限制检测，请稍后重试"),
    "response_incompatible": ("平台响应不兼容", "平台返回内容暂不兼容，当前无法确认登录状态"),
    "identity_mismatch": ("账号身份未确认", "平台返回的账号身份未能确认，当前无法确认登录状态"),
    "profile_unconfirmed": (
        "平台未确认资料",
        "平台未确认账号资料，暂时无法确认登录状态；不代表已失效，可稍后点击「验证」重试"),
    "cleanup_failed": ("检测未完整结束", "检测未完整结束，请稍后重试"),
    "unsupported": ("暂不支持检测", "该平台暂不支持登录检测"),
    "unknown": ("原因待确认", "本次未能确认登录状态，可点击「验证」重试"),
}
_WARNING_SUMMARIES = {detail: short for short, detail in _WARNING_MESSAGES.values()}
# These are existing local messages from the Xianyu adapter.  Older generic
# cache text is deliberately not treated as evidence of a missing endpoint.
_WARNING_SUMMARIES.update({
    "闲鱼尚未返回已登录账号": "账号身份未确认",
    "闲鱼临时验证尚未完成，请稍后重试": "检测未完整结束",
    "闲鱼验证网络不可用，请稍后重试": "网络连接未完成",
})


def warning_detail(detail) -> str:
    """Accept only known local warning text, including old v2 cache entries."""
    if type(detail) is str and detail in _WARNING_SUMMARIES:
        return detail
    return _WARNING_MESSAGES["unknown"][1]


def warning_summary(detail) -> str:
    """Short, fixed warning for the login row; never echoes caller text."""
    return _WARNING_SUMMARIES[warning_detail(detail)]

_LOCK = threading.RLock()
_FORGOTTEN_PLATFORMS: set[str] = set()
_CACHE_INVALID = False
# On a failed atomic write, retain only the latest validated derived snapshot
# for this cache target. Immutable JSON bytes keep it bounded and copy-safe.
_PENDING_CACHE: tuple[str, bytes] | None = None
# Only the latest in-flight check may publish a platform's derived status.
# Tickets contain no credentials and exist only while a check is running.
_PROBE_TICKETS: dict[str, object] = {}


# ==================== 缓存读写 ====================

def _cache_path():
    from toolbox.config_manager import get_config_dir
    return get_config_dir() / CACHE_NAME


def _empty() -> dict:
    return {"v": CACHE_VERSION, "platforms": {}}


def _valid_cache_data(data) -> bool:
    if (not isinstance(data, dict) or type(data.get("v")) is not int
            or data["v"] != CACHE_VERSION):
        return False
    platforms = data.get("platforms")
    if not isinstance(platforms, dict) or len(platforms) > MAX_PLATFORM_ENTRIES:
        return False
    for platform, entry in platforms.items():
        if not isinstance(platform, str) or not platform or not isinstance(entry, dict):
            return False
        login = entry.get("login", STATE_UNKNOWN)
        if not isinstance(login, str) or login not in STATE_TEXT:
            return False
        for field in ("platform", "username", "detail"):
            if field in entry and not isinstance(entry[field], str):
                return False
        for field in ("checked_at", "ok_at"):
            if field in entry:
                value = entry[field]
                if type(value) not in (int, float):
                    return False
                try:
                    finite = math.isfinite(float(value))
                except (OverflowError, ValueError):
                    finite = False
                if not finite:
                    return False
    return True


def _read() -> dict:
    with _LOCK:
        try:
            path = _cache_path()
            if _PENDING_CACHE is not None and _PENDING_CACHE[0] == os.fspath(path):
                # This snapshot already includes forgotten entries being removed.
                # Disk tombstones must not hide a subsequent valid recheck.
                return json.loads(_PENDING_CACHE[1])
            if _CACHE_INVALID:
                return _empty()
            with path.open("rb") as cache_file:
                raw = cache_file.read(MAX_CACHE_BYTES + 1)
            if len(raw) > MAX_CACHE_BYTES:
                return _empty()
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return _empty()
        if not _valid_cache_data(data):
            return _empty()  # 结构升级（旧版记录的是账号主页探测）：旧结果不可信，重测
        data["platforms"] = {
            platform: entry for platform, entry in data["platforms"].items()
            if platform not in _FORGOTTEN_PLATFORMS
        }
        return data


def _write(data: dict) -> bool:
    """Return disk persistence success; a valid failed write stays session-local."""
    global _CACHE_INVALID, _PENDING_CACHE
    with _LOCK:
        temporary_path = None
        path = None
        payload = None
        try:
            if not isinstance(data, dict):
                return False
            payload_data = dict(data)
            payload_data["v"] = CACHE_VERSION
            if not _valid_cache_data(payload_data):
                return False
            encoded = json.dumps(payload_data, ensure_ascii=False, indent=2).encode("utf-8")
            if len(encoded) > MAX_CACHE_BYTES:
                return False
            # Validate the exact immutable snapshot used by both disk and memory.
            if not _valid_cache_data(json.loads(encoded)):
                return False
            payload = encoded
            path = _cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    mode="wb", prefix=f".{path.name}.", suffix=".tmp",
                    dir=path.parent, delete=False) as cache_file:
                temporary_path = cache_file.name
                cache_file.write(payload)
            os.replace(temporary_path, path)
            temporary_path = None
            _PENDING_CACHE = None
            _FORGOTTEN_PLATFORMS.clear()
            _CACHE_INVALID = False
            return True
        except Exception:
            if path is not None and payload is not None:
                _PENDING_CACHE = (os.fspath(path), payload)
            if temporary_path is not None:
                try:
                    os.unlink(temporary_path)
                except Exception:
                    pass
        return False


def records() -> dict:
    """{platform: 记录} 快照（只读）。"""
    return dict(_read().get("platforms") or {})


def forget_platform_login(platform: str) -> None:
    """平台重新登录/清除 Cookie 后：缓存立刻作废，下次检测重问。"""
    global _CACHE_INVALID
    with _LOCK:
        platform = str(platform)
        _PROBE_TICKETS.pop(platform, None)
        data = _read()
        if data["platforms"].pop(platform, None) is not None:
            if not _write(data):
                if (platform in _FORGOTTEN_PLATFORMS
                        or len(_FORGOTTEN_PLATFORMS) < MAX_PLATFORM_ENTRIES):
                    _FORGOTTEN_PLATFORMS.add(platform)
                else:
                    _FORGOTTEN_PLATFORMS.clear()
                    _CACHE_INVALID = True
                try:
                    _cache_path().unlink()
                except Exception:
                    pass


# ==================== 时间与文案 ====================

def human_age(ts, now=None) -> str:
    """时间戳 → 「刚刚 / 12 分钟前 / 3 小时前 / 2 天前」。"""
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    delta = max(0.0, (float(now) if now else time.time()) - ts)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    return f"{int(delta // 86400)} 天前"


def stamp(ts) -> str:
    """时间戳 → 「11-22 14:03」（详情提示用）。"""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return ""


# ==================== 状态合成 ====================

def _status_of_entry(entry: dict | None, platform: str = "") -> dict:
    """平台缓存记录 → GUI 直接可用的状态字段。"""
    entry = entry or {}
    if not entry:
        return {"state": STATE_UNKNOWN, "text": STATE_TEXT[STATE_UNKNOWN],
                "detail": "还没检测过这个平台的登录态", "checked_at": 0,
                "ok_at": 0, "username": "", "stale": False,
                "platform": platform}
    state = entry.get("login") or STATE_UNKNOWN
    if state not in STATE_TEXT:
        state = STATE_UNKNOWN
    checked_at = float(entry.get("checked_at") or 0)
    detail = str(entry.get("detail") or "")
    if state == STATE_WARN:
        detail = warning_detail(detail)
    return {
        "state": state,
        "text": STATE_TEXT[state],
        "detail": detail or "登录态正常",
        "checked_at": checked_at,
        "ok_at": float(entry.get("ok_at") or 0),
        "username": str(entry.get("username") or ""),
        "stale": bool(checked_at) and (time.time() - checked_at) > STALE_SECONDS,
        "platform": platform or str(entry.get("platform") or ""),
    }


def status(account) -> dict:
    """某个账号（或平台 key）所在平台的登录状态。

    account 可以是注册表账号 dict、平台 key，也可以是账号 id（无法定位平台时返回未检测）。
    """
    if isinstance(account, dict):
        platform = str(account.get("platform") or "")
    else:
        platform = str(account or "")
        known = _read().get("platforms") or {}
        if platform not in known:
            platform = ""
    entry = (_read().get("platforms") or {}).get(platform)
    return _status_of_entry(entry, platform)


def states(platforms) -> dict[str, dict]:
    """一次读盘拿到多个平台的状态（卡片/列表批量展示用）。"""
    entries = _read().get("platforms") or {}
    return {str(p): _status_of_entry(entries.get(str(p)), str(p))
            for p in platforms if p}


def needs_check(account) -> bool:
    """平台没有记录 / 结果超过 STALE_SECONDS。仅作过期判定，不驱动自动重测。"""
    platform = ""
    if isinstance(account, dict):
        platform = str(account.get("platform") or "")
    elif isinstance(account, str):
        platform = account
    if not platform:
        return True
    entry = (_read().get("platforms") or {}).get(platform)
    if not entry:
        return True
    try:
        age = time.time() - float(entry.get("checked_at") or 0)
    except (TypeError, ValueError):
        return True
    return age >= STALE_SECONDS


# ==================== 登录态检测 ====================

def _has_stored(platform: str) -> bool:
    try:
        import auth
        if platform == "netease":
            return bool((auth.get_netease_cookie_stored() or "").strip())
        return bool((auth.load_cookies().get(platform) or "").strip())
    except Exception:
        return False


def probe_platform(platform: str) -> tuple[str, str, str]:
    """跑一次平台登录态校验，返回 (state, username, detail)。不写缓存、不碰界面。"""
    try:
        if platform == "kuaishou":
            from tracker import kuaishou_health
            kuaishou_health.install()
            info = kuaishou_health.probe()
        else:
            from tracker import whoami
            info = whoami.probe_details(platform)
    except Exception:  # noqa: BLE001 - 单个平台异常不影响整批
        return STATE_WARN, "", _WARNING_MESSAGES["unknown"][1]
    if type(info) is not dict:
        return STATE_WARN, "", _WARNING_MESSAGES["unknown"][1]
    ok = info.get("ok")
    username = info.get("username")
    if type(username) is not str:
        username = ""
    if ok is True:
        return STATE_OK, username, ""
    if ok is False:
        detail = ("还没有登录这个平台" if not _has_stored(platform)
                  else "登录态已失效，请重新登录")
        return STATE_BAD, "", detail
    # Unknown is a diagnosis, never proof that the stored login has expired.
    if platform == "xianyu" and info.get("detail"):
        return STATE_WARN, username, warning_detail(info["detail"])
    reason = info.get("reason")
    if type(reason) is not str or reason not in _WARNING_MESSAGES:
        reason = "unknown"
    if platform in ("qq", "kuwo", "5sing"):
        username = ""
    return STATE_WARN, username, _WARNING_MESSAGES[reason][1]


def _store_platform(platform: str, state: str, username: str, detail: str) -> None:
    now = time.time()
    with _LOCK:
        data = _read()
        entry = data["platforms"].get(platform) or {}
        ok_at = float(entry.get("ok_at") or 0)
        if state == STATE_OK:
            ok_at = now
        data["platforms"][platform] = {
            "platform": platform,
            "login": state,
            "username": username,
            "detail": detail,
            "checked_at": now,
            "ok_at": ok_at,
        }
        _write(data)


def _probe_and_store(platform: str) -> None:
    ticket = object()
    with _LOCK:
        if (platform not in _PROBE_TICKETS
                and len(_PROBE_TICKETS) >= MAX_PLATFORM_ENTRIES):
            return
        _PROBE_TICKETS[platform] = ticket
    try:
        state, username, detail = probe_platform(platform)
        with _LOCK:
            if _PROBE_TICKETS.get(platform) is ticket:
                _store_platform(platform, state, username, detail)
    finally:
        with _LOCK:
            if _PROBE_TICKETS.get(platform) is ticket:
                _PROBE_TICKETS.pop(platform, None)


def refresh(accounts=None, only_platforms=None, progress=None,
            workers: int = DEFAULT_WORKERS) -> dict:
    """检测平台登录态并落盘。

    accounts: 账号行（只用来在本参数缺省时推断平台；同一平台只检测一次）
    only_platforms: 只检测这些平台（显式给出时以它为准）
    progress(done, total): 每检测完一个平台回调一次（在工作线程里调用）
    """
    if only_platforms is None and accounts is None:
        from toolbox import account_registry
        accounts = account_registry.list_accounts()
    accounts = list(accounts or [])
    if only_platforms is not None:
        platforms = []
        for platform in only_platforms:
            platform = str(platform or "")
            if platform and platform not in platforms:
                platforms.append(platform)
    else:
        platforms = []
        for account in accounts:
            platform = str(account.get("platform") or "")
            if platform and platform not in platforms:
                platforms.append(platform)
    total = len(platforms)
    if not total:
        return

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, total))) as pool:
        futures = [pool.submit(_probe_and_store, platform) for platform in platforms]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                pass
            done += 1
            if progress is not None:
                try:
                    progress(done, total)
                except Exception:
                    pass

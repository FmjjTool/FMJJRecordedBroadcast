"""Read-only song ranking use cases shared by desktop and thin WebUI callers.

Native chart details prefer the enabled concept-account snapshot, with the
standard account used when absent or once after explicit expiry. No account
changes, database or media operations are used. Kugou responses become
bounded display DTOs here; the adapter owns the HTTPS protocol. Search identities
are MixSongID/album_audio_id, never audio file IDs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import html
import copy
import re
import time

SEARCH_PAGE_SIZE = 20
DETAIL_PAGE_SIZE = 30
MAX_DETAIL_PAGES = 10
MAX_SECONDS = 60
MAX_PLATFORMS = 100
DEFAULT_SEARCH_FALLBACK = "甜妹感 封茗囧菌"
DEFAULT_SEARCH_ARTIST = "封茗囧菌"
_MAX_SEARCH_KEYWORD = 120
_MESSAGES = {
    "invalid_input": "请输入有效的歌曲关键词或酷狗歌曲 ID",
    "auth_required": "需要登录",
    "auth_expired": "酷狗登录状态已失效，榜单明细暂不可用",
    "rate_limited": "请求过于频繁，请稍后再试",
    "parse_changed": "榜单接口返回格式无法核实，请稍后重试",
    "network_error": "榜单查询网络异常，请稍后重试",
    "blocked": "平台暂时拒绝访问，请稍后重试",
    "cancelled": "榜单查询已取消",
    "resource_limit": "榜单查询超过本次时间或响应预算，请稍后重试",
}


class MusicRankingError(ValueError):
    """A stable code and fixed user message, without remote response content."""

    def __init__(self, code="invalid_input"):
        self.code = code if code in _MESSAGES else "network_error"
        super().__init__(_MESSAGES[self.code])


def _id(value, *, response=False):
    if type(value) is int:
        value = str(value)
    if (type(value) is not str or not re.fullmatch(r"[1-9][0-9]{0,19}", value)):
        raise MusicRankingError("parse_changed" if response else "invalid_input")
    return value


def _text(value, limit=500, *, required=False):
    if value is None:
        value = ""
    if (type(value) is not str or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise MusicRankingError("parse_changed")
    value = value.strip()
    if required and not value:
        raise MusicRankingError("parse_changed")
    return value


def _number(value, *, maximum=10**9, optional=False):
    if value is None and optional:
        return 0
    if type(value) is str and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= maximum:
        raise MusicRankingError("parse_changed")
    return value


def _first(record, *keys):
    for key in keys:
        if record.get(key) not in (None, ""):
            return record[key]
    return None


def _record(value, maximum=100):
    if type(value) is not dict or len(value) > maximum:
        raise MusicRankingError("parse_changed")
    return value


def _response(value):
    raw = _record(value)
    status = raw.get("status")
    if type(status) not in (int, str) or (type(status) is str and status not in ("0", "1")):
        raise MusicRankingError("parse_changed")
    if status not in (1, "1"):
        code = raw.get("error_code", raw.get("err_code", raw.get("errcode")))
        if code in (20017, 20018, "20017", "20018"):
            raise MusicRankingError("auth_expired")
        raise MusicRankingError("auth_required" if code in (152, 20006) else "blocked")
    return _record(raw.get("data"))


def _list(value, maximum):
    if type(value) is not list or len(value) > maximum:
        raise MusicRankingError("parse_changed")
    return value


class _Budget:
    def __init__(self, cancel):
        self.cancel = cancel
        self.deadline = time.monotonic() + MAX_SECONDS
        self.pages_left = MAX_DETAIL_PAGES

    def check(self):
        try:
            stopped = (self.cancel() if callable(self.cancel) else self.cancel.is_set()) if self.cancel is not None else False
        except Exception:
            stopped = True
        if stopped:
            raise MusicRankingError("cancelled")
        if time.monotonic() >= self.deadline:
            raise MusicRankingError("resource_limit")

    def stopped(self):
        try:
            self.check()
            return False
        except MusicRankingError:
            return True


def _adapter(value):
    if value is not None:
        return value
    from music.ranking_adapter import RankingAdapter
    return RankingAdapter()


def _standard_credentials(value):
    """Read only chart fields from one managed snapshot, including web KuGoo IDs."""
    if (type(value) is not str or len(value) > 16384
            or any(ord(char) < 32 or ord(char) > 126 for char in value)):
        raise ValueError
    parts = value.split(';')
    if len(parts) > 65:
        raise ValueError
    fields = {}
    for part in parts:
        if not part.strip():
            continue
        name, sep, item = part.strip().partition('=')
        if (not sep or not re.fullmatch(r"[!#$%&'*+.^_|~0-9A-Za-z-]{1,128}", name)
                or name in fields or len(item) > 8192):
            raise ValueError
        fields[name] = item

    # A nickname or an ID alone is not an authenticated chart identity.
    ids = {fields[k] for k in ('userid', 'KugooID', 'KugouID') if fields.get(k)}
    for part in fields.get('KuGoo', '').split('&'):
        name, sep, item = part.partition('=')
        if name in ('KugooID', 'KugouID'):
            if not sep or not item:
                raise ValueError
            ids.add(item)
    token = fields.get('token') or fields.get('t')
    if not token and not ids:
        return None
    if not token or len(ids) != 1:
        raise ValueError
    credentials = {'token': token, 'userid': ids.pop()}
    for key, aliases in (('mid', ('KUGOU_API_MID', 'mid', 'kg_mid')),
                         ('dfid', ('dfid', 'kg_dfid'))):
        item = next((fields[name] for name in aliases if fields.get(name)), '')
        if item:
            credentials[key] = item
    return credentials


def _standard_adapter(*, expired_lite=None):
    """Only the initial selection can be anonymous. A retry pins both snapshots."""
    from music.ranking_adapter import RankingAdapter
    try:
        from auth import cookie_identity_snapshot
        if expired_lite is not None and not expired_lite.is_current():
            raise ValueError
        snapshot = cookie_identity_snapshot('kugou')
        credentials = _standard_credentials(snapshot.value) if snapshot.enabled else None
        if expired_lite is not None and not credentials:
            return None

        def check_identity():
            current = cookie_identity_snapshot('kugou')
            return (current.enabled == snapshot.enabled and current.token == snapshot.token
                    and current.value == snapshot.value
                    and (expired_lite is None or expired_lite.is_current()))

        return RankingAdapter(auth=credentials, identity_check=check_identity)
    except Exception:
        raise MusicRankingError('auth_required') from None


def _detail_adapter():
    from music.ranking_adapter import RankingAdapter
    try:
        from music.scrapers.kugou_lite import session_identity_snapshot
        lite = session_identity_snapshot()
        if lite is not None:
            return RankingAdapter(auth=lite.credentials, identity_check=lite.is_current,
                                  profile="lite"), lite
    except Exception:
        raise MusicRankingError('auth_required') from None
    return _standard_adapter(), None


def _call(budget, function, *args, **kwargs):
    budget.check()
    try:
        value = function(*args, **kwargs, cancel=budget.stopped)
    except Exception as error:
        budget.check()
        raise MusicRankingError(getattr(error, "code", "network_error")) from None
    budget.check()
    return _response(value)


def _default_keyword_from_rows(rows):
    best = None
    if not isinstance(rows, (list, tuple)):
        return DEFAULT_SEARCH_FALLBACK
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = row.get("title")
        if not isinstance(title, str):
            continue
        title = " ".join(title.split())
        if (not title or len(title) > _MAX_SEARCH_KEYWORD
                or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF
                       for char in title)):
            continue
        match = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(row.get("date") or ""))
        if not match:
            continue
        try:
            released = date(*(int(part) for part in match.groups()))
        except ValueError:
            continue
        row_no = row.get("row_no")
        order = row_no if type(row_no) is int else 0
        if best is None or (released, order) > (best[0], best[1]):
            best = (released, order, title)
    if best is None:
        return DEFAULT_SEARCH_FALLBACK
    keyword = f"{best[2]} {DEFAULT_SEARCH_ARTIST}"
    if len(keyword) > _MAX_SEARCH_KEYWORD or any(ord(char) < 32 or ord(char) == 127 for char in keyword):
        return DEFAULT_SEARCH_FALLBACK
    return keyword


def default_search_keyword():
    """默认榜单搜索词：完整歌曲快照中首发日期最新的歌曲名 + 封茗囧菌。

    只读使用本地腾讯文档快照；快照缺失、不可读或没有带有效首发日期的
    歌曲时回退到固定默认值。同一天有多首时取快照行号靠后的记录。
    """
    try:
        from toolbox.music_complete_songs import load_complete_songs
        rows = load_complete_songs()
    except Exception:
        return DEFAULT_SEARCH_FALLBACK
    return _default_keyword_from_rows(rows)


def search_songs(keyword, page=1, *, cancel=None, adapter=None):
    """Search one bounded page of songs carrying a verified ranking identity."""
    if (type(keyword) is not str or not keyword.strip() or len(keyword) > 120
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in keyword)
            or type(page) is not int or not 1 <= page <= 100):
        raise MusicRankingError()
    budget = _Budget(cancel)
    provider = _adapter(adapter)
    data = _call(budget, provider.search, keyword.strip(), page=page, page_size=SEARCH_PAGE_SIZE)
    rows = _list(data.get("lists", data.get("list")), SEARCH_PAGE_SIZE)
    total = _number(data.get("total"))
    result, seen = [], set()
    for value in rows:
        budget.check()
        # Native v2 search carries more than 100 bounded audio-quality fields.
        row = _record(value, 256)
        identity = _id(_first(row, "MixSongID", "mixsongid", "album_audio_id", "AlbumAudioID"), response=True)
        name = _text(_first(row, "SongName", "FileName", "songname"), required=True)
        name = _text(html.unescape(re.sub(r"</?em>", "", name, flags=re.IGNORECASE)), required=True)
        artist = _text(_first(row, "SingerName", "singername"))
        if not artist and row.get("Singers") is not None:
            singers = _list(row["Singers"], 30)
            artist = " / ".join(_text(_first(_record(s), "name", "Name"), 120, required=True) for s in singers)
            if len(artist) > 1000:
                raise MusicRankingError("parse_changed")
        song = {"album_audio_id": identity, "name": name, "artist": artist,
                "album": _text(_first(row, "AlbumName", "album_name")),
                # Native v2 Duration is seconds (173 means 02:53), matching
                # EchoMusic's mapper and the public desktop/Web DTO.
                "duration": _number(_first(row, "Duration", "duration"), maximum=7*86400, optional=True)}
        if identity not in seen:
            seen.add(identity)
            result.append(song)
    budget.check()
    if ((rows and total < (page - 1) * SEARCH_PAGE_SIZE + len(rows))
            or (not rows and total > (page - 1) * SEARCH_PAGE_SIZE)):
        raise MusicRankingError("parse_changed")
    return {"songs": result, "total": total, "page": page, "page_size": SEARCH_PAGE_SIZE,
            "has_more": page < 100 and page * SEARCH_PAGE_SIZE < total}


def _platform(row):
    value = _first(row, "platform", "platform_id", "platformId")
    identity = "" if value is None or value in (0, "0") else _id(value, response=True)
    name = _text(_first(row, "platform_name", "platformName"), 120)
    if not identity and not name:
        raise MusicRankingError("parse_changed")
    return identity, name


def _group(groups, platform, name):
    if platform:
        matched = [g for g in groups if g["platform"] == platform]
        if not matched and name:
            matched = [g for g in groups if not g["platform"] and g["name"] == name]
            if len(matched) == 1:
                matched[0]["platform"] = platform
    else:
        matched = [g for g in groups if g["name"] == name]
    if len(matched) == 1:
        return matched[0]
    if len(groups) >= MAX_PLATFORMS:
        raise MusicRankingError("resource_limit")
    result = {"platform": platform, "name": name or f"平台 {platform}",
              "times": 0, "last_date": "", "charts": []}
    groups.append(result)
    return result


@dataclass
class _Details:
    groups: list
    count: int = 0
    truncated: bool = False
    error: str | None = None


def _read_details(identity, budget, provider, overview):
    """Start at page one with fresh groups, counts and deduplication for this identity."""
    groups = copy.deepcopy(overview)
    seen, count, received, truncated = set(), 0, 0, False
    details_error = None
    expected_total = None
    for page in range(1, budget.pages_left + 1):
        # Commit one fully validated page at a time. A malformed later row
        # must not publish a half-validated page or overwrite earlier metrics.
        previous_groups, previous_count = copy.deepcopy(groups), count
        try:
            data = _call(budget, provider.ranking_filter, identity, page=page, page_size=DETAIL_PAGE_SIZE)
            rows = _list(data.get("list"), DETAIL_PAGE_SIZE)
            if "total" in data:
                total = _number(data["total"])
                if expected_total is not None and expected_total != total:
                    raise MusicRankingError("parse_changed")
                expected_total = total
            new = 0
            for value in rows:
                budget.check()
                row = _record(value)
                platform, name = _platform(row)
                chart = {"name": _text(row.get("name"), 300, required=True),
                         "count": _number(row.get("count"), optional=True),
                         "best_rank": _number(_first(row, "top_ranking", "topRanking"), optional=True),
                         "area": _number(row.get("area"), maximum=10**6, optional=True)}
                target = _group(groups, platform, name)
                # A chart's identity excludes cumulative metrics, which can
                # change while paging. Repeated pages remain deduplicated.
                key = (id(target), chart["name"], chart["area"])
                if key in seen:
                    previous = next(c for c in target["charts"] if c["name"] == chart["name"] and c["area"] == chart["area"])
                    previous["count"] = max(previous["count"], chart["count"])
                    ranks = [r for r in (previous["best_rank"], chart["best_rank"]) if r > 0]
                    previous["best_rank"] = min(ranks) if ranks else 0
                    continue
                seen.add(key)
                target["charts"].append(chart)
                new += 1
                count += 1
            budget.check()
        except MusicRankingError as error:
            if error.code == "cancelled":
                raise
            groups, count = previous_groups, previous_count
            details_error = error.code
            truncated = True
            break
        budget.pages_left -= 1
        received += len(rows)
        if expected_total is not None and received >= expected_total:
            truncated = count < expected_total
            break
        if not rows or len(rows) < DETAIL_PAGE_SIZE:
            truncated = expected_total is not None and received < expected_total
            break
        if not new or not budget.pages_left:
            truncated = True
            break
    return _Details(groups, count, truncated, details_error)


def query_rankings(album_audio_id, *, cancel=None, adapter=None):
    """Read summaries and at most 300 unique chart records in one 60s budget.

    Platform identities take precedence over names. No single-platform fallback
    attaches unrelated details, and ranking_num is never interpreted as a rank.
    """
    identity = _id(album_audio_id)
    budget = _Budget(cancel)
    provider = _adapter(adapter)
    info = _call(budget, provider.ranking_info, identity)
    summary = _text(info.get("title2"), 2000)
    overview = []

    for value in _list(info.get("info"), MAX_PLATFORMS):
        budget.check()
        row = _record(value)
        item = _group(overview, *_platform(row))
        item["times"] = max(item["times"], _number(row.get("ranking_times"), optional=True))
        date = _text(row.get("last_time"), 80)
        if date > item["last_date"]:
            item["last_date"] = date

    result = _Details(overview)
    used_standard_fallback = False
    try:
        budget.check()
        # A caller-supplied adapter owns its identity. Never add a managed one.
        provider, lite = _detail_adapter() if adapter is None else (adapter, None)
        result = _read_details(identity, budget, provider, overview)
        if lite is not None and result.error == "auth_expired":
            budget.check()
            standard = _standard_adapter(expired_lite=lite)
            if standard is not None:
                budget.check()
                used_standard_fallback = True
                retry = _read_details(identity, budget, standard, overview)
                # Keep the fuller verified partial result if the retry also fails.
                # Pages from different accounts must never be stitched together.
                if retry.truncated and retry.count < result.count:
                    result.error = retry.error or ("resource_limit" if not budget.pages_left else "parse_changed")
                else:
                    result = retry
        budget.check()
    except MusicRankingError as error:
        if error.code == "cancelled":
            raise
        result.error = result.error or error.code
        result.truncated = True

    details_error = None
    if result.error:
        message = _MESSAGES[result.error]
        if used_standard_fallback:
            if result.error == "auth_expired":
                message = "酷狗概念版和主版登录均已失效，榜单明细暂不可用"
            else:
                message = f"酷狗概念版登录已失效，主版查询未完成。{message}"
        details_error = {"code": result.error, "message": message}
    return {"album_audio_id": identity, "summary": summary, "platforms": result.groups,
            "truncated": result.truncated, "detail_count": result.count,
            "details_status": "complete" if not details_error else ("partial" if result.count else "unavailable"),
            "details_error": details_error, "used_standard_fallback": used_standard_fallback}

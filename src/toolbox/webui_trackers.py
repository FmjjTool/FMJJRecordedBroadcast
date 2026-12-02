"""WebUI 账户追踪（音乐 / 网媒）：清单与历史缓存、批量采集、导出变化对比图片。

清单与历史只读本地（xlsx 缓存）；批量采集与导出复用桌面端 L4
（`music_account.accounts` / `tracker.accounts` 与各自 `export_png`）。
抖音账号采集顺带抓直播历史，失败不影响指标结果。本模块 Qt-free。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import re
import time
import json
import math
from pathlib import Path

from toolbox.platform_names import (MEDIA_PLATFORM_NAMES,
                                    MUSIC_PLATFORM_NAMES)
from toolbox.table_sort_keys import parse_datetime, sort_key, sort_records

_KINDS = {"music": "音乐账号", "media": "网媒账号"}

MUSIC_METRICS = [
    ("粉丝数", ("fans",)),
    ("关注数", ("following",)),
    ("播放/听众", ("listens",)),
    ("歌曲数", ("songs",)),
    ("专辑数", ("albums",)),
    ("MV数", ("mvs",)),
    ("作品数", ("works",)),
    ("简介", ("sign",)),
]
MEDIA_METRICS = [
    ("粉丝数", ("fans",)),
    ("关注数", ("following",)),
    ("获赞数", ("likes",)),
    ("内容数", ("video_count", "weibo_count")),
    ("等级", ("level",)),
    ("认证", ("official_title", "verified_reason", "verified")),
    ("简介", ("sign",)),
    ("昵称", ("name",)),
]
_NUM_KEYS = {"fans", "following", "listens", "songs", "albums", "mvs",
             "works", "likes", "video_count", "weibo_count", "level"}
LIVE_COLUMNS = [
    {"key": "start", "label": "开播时间"},
    {"key": "end", "label": "结束时间"},
    {"key": "dur", "label": "时长(分钟)"},
    {"key": "title", "label": "标题"},
    {"key": "room_id", "label": "房间号"},
]


class TrackerOutputError(ValueError):
    """A rejected public result, with no unsafe diagnostic text."""


def _public_bytes(value):
    try:
        from toolbox.output_privacy import public_payload, json_bytes
        return json_bytes(public_payload(value))
    except Exception:
        raise TrackerOutputError() from None


def public_result(value):
    """Freeze and check the final JSON, including rebuilt L2 results."""
    try:
        return json.loads(_public_bytes(value))
    except Exception:
        raise TrackerOutputError() from None


class _OutputBudget:
    """Bound accumulated public parts before adding another row or log."""
    def __init__(self):
        # Keep room for the fixed envelope, counters, commas and field names.
        self.remaining = 8 * 1024 * 1024 - 64 * 1024

    def take(self, value, *, preserve=False):
        try:
            data = _public_bytes(value)
            charge = len(data) + 2
            if charge > self.remaining:
                raise TrackerOutputError()
            if preserve:
                # Sorting and platform deduplication use the original scalar
                # values. The public check above rejects non-JSON objects;
                # this bounded snapshot also charges values hidden by it.
                raw = bytearray()
                encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
                for fragment in encoder.iterencode(value):
                    encoded = fragment.encode("utf-8")
                    if len(encoded) > self.remaining - 2 - len(raw):
                        raise TrackerOutputError()
                    raw.extend(encoded)
                snapshot = json.loads(raw)
                charge = max(charge, len(raw) + 2)
            else:
                snapshot = json.loads(data)
            self.remaining -= charge
            return snapshot
        except Exception:
            raise TrackerOutputError() from None


def _group_text(group_ids, groups):
    parts = []
    remaining = 2 * 1024 * 1024
    for gid in group_ids:
        key = _output_text(gid)
        if not key:
            continue
        part = (key + " " + _output_text(groups.get(key))).strip()
        charge = len(part.encode("utf-8")) + (3 if parts else 0)
        if charge > remaining:
            raise TrackerOutputError() from None
        remaining -= charge
        parts.append(part)
    return "、".join(parts)


def _output_count(value):
    value = _output_scalar(value)
    raw = _output_text(value)
    if _clean_output_text(raw) != raw:
        raise TrackerOutputError() from None
    return max(0, int(value or 0))


def _output_scalar(value):
    kind = type(value)
    if value is None or kind is bool:
        return value
    if kind is int and value.bit_length() <= 4096:
        return value
    if kind is float and math.isfinite(value):
        return value
    if kind is str and len(value) <= 2 * 1024 * 1024:
        try:
            if len(value.encode('utf-8')) <= 2 * 1024 * 1024:
                return value
        except UnicodeError:
            pass
    raise TrackerOutputError() from None


def _output_text(value, default="") -> str:
    # Validate before bool/str so provider objects cannot run formatting hooks.
    value = _output_scalar(value)
    return str(value or default)


def _output_mapping(value):
    if type(value) is not dict or len(value) > 100_000:
        raise TrackerOutputError() from None
    for key in value:
        if type(key) is not str:
            raise TrackerOutputError() from None
        _output_scalar(key)
    return value


def _output_rows(value):
    if value is None:
        return []
    if type(value) not in (list, tuple) or len(value) > 100_000:
        raise TrackerOutputError() from None
    return value


def _clean_output_text(value) -> str:
    try:
        from toolbox.output_privacy import clean_text
        return clean_text(_output_text(value))
    except Exception:
        raise TrackerOutputError() from None


def _output_line(value) -> str:
    try:
        text = _clean_output_text(value).replace("\r", "\\r").replace("\n", "\\n")
        text = _clean_output_text(text)
        if len(text.encode("utf-8")) > 16 * 1024:
            raise TrackerOutputError()
        return public_result(text)
    except Exception:
        raise TrackerOutputError() from None


def _music_module():
    from music_account import accounts
    return accounts


def _media_module():
    from tracker import accounts
    return accounts


def _media_platform(module, account: dict) -> str:
    platform = str(account.get("platform") or "").strip()
    if not platform:
        try:
            platform = str((module.parse_url(account.get("url", "")) or [""])[0] or "")
        except Exception:
            platform = ""
    return platform


def _cache_name(account: dict) -> str:
    # 与 tracker.accounts._xlsx_path 使用完全相同的规范化规则。
    from toolbox.utils import sanitize_filename
    return sanitize_filename(str(account.get("name") or ""), 120, "账号",
                             collapse_ws=False).casefold()


def _check_cache_names(targets, accounts=None) -> None:
    all_accounts = targets if accounts is None else accounts
    counts = {}
    for account in all_accounts:
        key = _cache_name(account)
        counts[key] = counts.get(key, 0) + 1
    if any(counts.get(_cache_name(account), 0) > 1 for account in targets):
        raise ValueError("账号名称重复或对应同一缓存文件，请先调整账号名称")


def _live_targets(payload: dict, *, single: bool = False) -> list[dict]:
    plans = prepare_media_live_collect(payload)
    if single and len(plans) != 1:
        raise ValueError('请选择一个抖音账号')
    return [deepcopy(plan.target) for plan in plans]



def prepare_media_live_collect(payload: dict) -> list:
    _payload(payload, {'kind', 'platform', 'id', 'revision', 'name'})
    if payload.get('kind', 'media') != 'media' or payload.get('platform', 'douyin') != 'douyin':
        raise ValueError('直播历史仅支持抖音账号')
    base = dict(payload, kind='media', platform='douyin')
    if payload.get('id') or 'name' in payload:
        base.pop('platform')
        plan = _prepare_selected(base)
        if plan.target['platform'] != 'douyin':
            raise ValueError('直播历史仅支持抖音账号')
        return [plan]
    return prepare_collect_all(base)



def _live_number(value):
    if type(value) is float and not math.isfinite(value):
        return None
    value = _output_scalar(value)
    if value in (None, "") or isinstance(value, bool):
        return None
    raw = str(value)
    if _clean_output_text(raw) != raw:
        return None
    try:
        number = float(value)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _live_room_id(value) -> str:
    # 兼容既有读取器将 Excel 空单元格转成字符串 None 的情况。
    text = _output_text(value).strip()
    return "" if text.casefold() in ("none", "null") else text


def _live_sort_key(row: dict, key: str) -> tuple:
    value = row.get(key)
    if key in ("start", "end"):
        text = str(value or "").strip()
        date = parse_datetime(text)
        if date is None:
            try:
                date = datetime.fromisoformat(text)
            except (ValueError, TypeError):
                return (9, 0)
        return (1, (date.year, date.month, date.day, date.hour,
                    date.minute, date.second, date.microsecond))
    if key == "room_id" and value:
        text = str(value).strip()
        return (0, int(text)) if text.isdecimal() else (2, text.casefold())
    return sort_key(value)


def media_live_history(name: str, limit: int = 50, offset: int = 0,
                       sort: str = '', direction: str = '') -> dict:
    limit, offset = _page_int(limit, 1, 200), _page_int(offset, 0, 20000)
    sort, direction = _sort_input(sort, direction, {c['key'] for c in LIVE_COLUMNS}, 'start')
    with _registry('media') as registry:
        module = _media_module()
        accounts = _account_rows('media', module, registry.items)
        account = _select_account(accounts, {'name': name})
        if account['platform'] != 'douyin':
            raise ValueError('直播历史仅支持抖音账号')
        with module.open_history_session(account['name']) as session:
            source = session.live_rows()
            revision = _digest({'account': registry.binding, 'history': session.binding})
        budget = _OutputBudget()
        rows = [budget.take({'start': _output_text(row.get('start')),
                'end': _output_text(row.get('end')), 'dur': _live_number(row.get('dur')),
                'title': _output_text(row.get('title')), 'room_id': _live_room_id(row.get('room_id'))},
                preserve=True) for row in source]
    rows = sort_records(rows, lambda row: _live_sort_key(row, sort), ascending=direction == 'asc')
    return public_result({'kind': 'media', 'id': _target_id(account), 'name': account['name'],
        'columns': [dict(c) for c in LIVE_COLUMNS], 'rows': rows[offset:offset + limit],
        'total': len(rows), 'complete': True, 'revision': revision,
        'limit': limit, 'offset': offset, 'sort': sort, 'direction': direction})



def collect_media_live_history(targets: list, on_progress=None,
                               on_log=None, is_cancelled=None) -> dict:
    return collect_prepared(targets, on_progress, on_log, is_cancelled, live_only=True)



def _fmt_value(key: str, value) -> str:
    value = _output_scalar(value)
    if value is None or value == "":
        return "-"
    raw = str(value)
    text = _clean_output_text(raw)
    # Check the complete value before numeric formatting or display truncation.
    if text != raw:
        return text if len(text) <= 32 else text[:32] + "…"
    if key == "verified":
        return "已认证" if value else "-"
    if key in _NUM_KEYS:
        try:
            return f"{int(float(value)):,}"
        except (TypeError, ValueError, OverflowError):
            return text
    return text if len(text) <= 32 else text[:32] + "…"


def _latest_metrics(record: dict, metrics) -> list[dict]:
    record = _output_mapping(record)
    cells = []
    budget = _OutputBudget()
    for label, keys in metrics:
        value = None
        for key in keys:
            candidate = _output_scalar(record.get(key))
            if candidate not in (None, ""):
                value = candidate
                break
        cells.append(budget.take({"label": label,
                                  "value": _fmt_value(keys[0], value)}))
    return cells


def _overview(kind: str) -> dict:
    module = _kind_module(kind)
    metrics = MUSIC_METRICS if kind == 'music' else MEDIA_METRICS
    names = MUSIC_PLATFORM_NAMES if kind == 'music' else MEDIA_PLATFORM_NAMES
    budget, rows, deadline = _OutputBudget(), [], time.monotonic() + 12
    with _registry(kind) as registry:
        revision = _digest(registry.binding)
        accounts = _account_rows(kind, module, registry.items)
        with module.open_registry_session('groups') as group_session:
            groups = deepcopy(group_session.items)
        public_groups = budget.take(groups)
        for account in accounts:
            if time.monotonic() > deadline:
                raise ValueError('账号概览超过读取预算，请稍后重试')
            platform, name = account['platform'], account['name']
            history, error = [], ''
            try:
                _check_cache_names([account], accounts)
                history = module.load_history_snapshot(name)['rows']
            except Exception:
                error = '历史无法安全完整读取，请核对缓存后重试'
            latest = _output_mapping(history[0]) if history else {}
            group_ids = account.get('group_ids')
            if group_ids is None:
                group_ids = [account.get('group_id')] if account.get('group_id') else []
            rows.append(budget.take({
                'id': _target_id(account), 'revision': revision,
                'name': name, 'platform': platform,
                'platform_name': names.get(platform, platform),
                'group': _group_text(group_ids, groups),
                'records': None if error else len(history),
                'history_state': 'unavailable' if error else 'complete',
                'history_error': error, 'last_time': _output_text(latest.get('_time')),
                'metrics': _latest_metrics(latest, metrics)}, preserve=True))
    platforms = []
    for row in rows:
        item = {'key': row['platform'], 'name': row['platform_name']}
        if item not in platforms:
            platforms.append(budget.take(item, preserve=True))
    return public_result({'kind': kind, 'accounts': rows, 'total': len(rows),
                          'revision': revision, 'platforms': platforms, 'groups': public_groups,
                          'note': '采集结果经写后核对保存；历史为完整缓存的排序分页。'})



def music_overview() -> dict:
    return _overview("music")


def media_overview() -> dict:
    return _overview("media")


def _history(kind: str, name: str, limit: int = 50, offset: int = 0,
             sort: str = '', direction: str = '', **binding) -> dict:
    return history_page(dict(binding, kind=kind, name=name, limit=limit, offset=offset,
                             sort=sort, direction=direction))



def music_history(name: str = '', limit: int = 50, offset: int = 0,
                  sort: str = '', direction: str = '', **binding) -> dict:
    return _history('music', name, limit, offset, sort, direction, **binding)



def media_history(name: str = '', limit: int = 50, offset: int = 0,
                  sort: str = '', direction: str = '', **binding) -> dict:
    return _history('media', name, limit, offset, sort, direction, **binding)



def _modules(kind: str):
    kind = str(kind or "").strip()
    if kind == "music":
        from music_account import accounts as acc_mod
        from music_account import export_png as export_mod
    elif kind == "media":
        from tracker import accounts as acc_mod
        from tracker import export_png as export_mod
    else:
        raise ValueError("未知账号类型")
    return kind, acc_mod, export_mod


def collect_all(payload: dict, on_progress=None, on_log=None,
                is_cancelled=None) -> dict:
    return collect_prepared(prepare_collect_all(payload), on_progress, on_log, is_cancelled)



def export_png(payload: dict) -> dict:
    """导出该账号最近两次采集的变化对比 PNG（返回图片字节）。"""
    kind, acc_mod, export_mod = _modules(payload.get("kind"))
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("缺少账号名称")
    platform = str(payload.get("platform") or "").strip()
    try:
        accounts = list(acc_mod.load_accounts())
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"读取账号清单失败：{exc}") from exc
    account = next((item for item in accounts
                    if str(item.get("name") or "") == name
                    and (not platform
                         or str(item.get("platform") or "") == platform)), None)
    if account is None:
        raise ValueError("账号不存在或已改名，请刷新后重试")
    try:
        history = list(acc_mod.load_history(name))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"读取历史失败：{exc}") from exc
    if len(history) < 2:
        raise ValueError("该账号至少需要两次采集数据才能导出变化对比")
    try:
        path = export_mod.export_diff_png(account, history, theme="dark")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"导出图片失败：{exc}") from exc
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise ValueError(f"读取导出图片失败：{exc}") from exc
    return {"data": data, "filename": target.name, "size": len(data),
            "summary": f"已导出 {target.name}（{_KINDS[kind]}变化对比）"}


def _progress(on_progress, done, total, text) -> None:
    if on_progress:
        try:
            event = public_result({"done": done, "total": total,
                                   "text": _output_line(text)})
            on_progress(event["done"], event["total"], event["text"])
        except Exception:
            raise TrackerOutputError() from None


def groups(kind: str) -> dict:
    """账号分组列表（音乐 / 网媒各自的 groups 配置）。"""
    _kind, acc_mod, _export = _modules(kind)
    try:
        mapping = acc_mod.get_groups()
    except Exception:  # noqa: BLE001
        raise ValueError(public_result("读取分组失败，请稍后重试")) from None
    mapping = _output_mapping({} if mapping is None else mapping)
    items = [(_output_scalar(gid), _output_scalar(name))
             for gid, name in mapping.items()]
    budget = _OutputBudget()
    try:
        rows = [budget.take({"id": str(gid), "name": str(name)})
                for gid, name in sorted(items)]
    except TrackerOutputError:
        raise
    except Exception:
        raise TrackerOutputError() from None
    return public_result({"groups": rows, "total": len(rows)})


def group_png(payload: dict) -> dict:
    """导出某分组全部账号的变化对比合成 PNG（返回字节）。"""
    _kind, acc_mod, export_mod = _modules(payload.get("kind"))
    group_id = str(payload.get("group_id") or "").strip()
    if not group_id:
        raise ValueError("请选择分组")
    mapping = acc_mod.get_groups() or {}
    group_name = str(mapping.get(group_id) or "").strip()
    if not group_name:
        raise ValueError("分组不存在或已删除，请刷新后重试")
    try:
        path = export_mod.export_group_png(group_id, group_name)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"导出分组图片失败：{exc}") from exc
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise ValueError(f"读取导出图片失败：{exc}") from exc
    return {"data": data, "filename": target.name, "size": len(data),
            "summary": f"已导出分组「{group_name}」变化对比（{target.name}）"}


def _payload(value, allowed):
    if type(value) is not dict or any(type(key) is not str or key not in allowed for key in value):
        raise ValueError('账号追踪参数格式不正确')
    return value


def _kind_module(kind):
    if type(kind) is not str or kind not in _KINDS:
        raise ValueError('未知账号类型')
    return _music_module() if kind == 'music' else _media_module()


def _digest(value):
    data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


@contextmanager
def _registry(kind, *, exclusive=False):
    module = _kind_module(kind)
    try:
        with module.open_registry_session(write=exclusive) as session:
            yield session
    except (TrackerOutputError, ValueError):
        raise
    except Exception:
        raise ValueError('账号清单无法安全读取，请刷新后重试') from None


def _account_rows(kind, module, source):
    from toolbox.account_registry import TRACK_PLATFORMS, MUSIC_PLATFORMS
    from urllib.parse import urlsplit
    hosts = {'bilibili': {'space.bilibili.com', 'www.bilibili.com', 'bilibili.com'},
             'weibo': {'weibo.com', 'www.weibo.com', 'm.weibo.cn', 'weibo.cn'},
             'douyin': {'douyin.com', 'www.douyin.com'},
             'kuaishou': {'kuaishou.com', 'www.kuaishou.com'},
             'xiaohongshu': {'xiaohongshu.com', 'www.xiaohongshu.com'},
             'netease': {'music.163.com'}, 'qq': {'y.qq.com'},
             'kugou': {'kugou.com', 'www.kugou.com', 'm.kugou.com'},
             'kuwo': {'kuwo.cn', 'www.kuwo.cn'}, 'fivesing': {'5sing.kugou.com'}}
    allowed = MUSIC_PLATFORMS if kind == 'music' else TRACK_PLATFORMS
    rows = []
    for raw in _output_rows(source):
        raw = deepcopy(_output_mapping(raw))
        parsed = module.parse_url(raw['url'])
        platform = parsed[0] if parsed else ''
        if (platform not in allowed or raw.get('platform') not in (None, '', platform)
                or type(raw.get('name')) is not str or not raw['name'].strip()):
            raise ValueError('账号平台、链接或名称无效，请先核对账号配置')
        try:
            url = urlsplit(raw['url'])
            if (url.scheme not in ('https', 'http') or url.hostname not in hosts[platform]
                    or url.username or url.password or url.port is not None
                    or raw.get('platform_id') not in (None, '', parsed[1])):
                raise ValueError()
        except (ValueError, KeyError):
            raise ValueError('账号主页与缓存标识不一致，请先核对账号配置') from None
        if kind == 'music' and raw.get('kind') not in (None, '', parsed[2]):
            raise ValueError('音乐账号类型与主页不一致，请先核对账号配置')
        raw['platform'] = platform
        # The network adapter receives only the identity parsed from the pinned
        # stored homepage; a stale cached platform_id can never redirect it.
        raw['platform_id'] = parsed[1]
        if kind == 'music':
            raw['kind'] = parsed[2]
        rows.append(raw)
    return rows


def _target_id(account):
    from toolbox.account_registry import _account_id
    return _account_id(account['platform'], account['url'])


def _select_account(accounts, payload):
    account_id, name = payload.get('id'), payload.get('name')
    if account_id is not None:
        if type(account_id) is not str or re.fullmatch(r'acc_[0-9a-f]{12}', account_id) is None:
            raise ValueError('账号标识无效，请刷新后重试')
        targets = [a for a in accounts if _target_id(a) == account_id]
        if name not in (None, '') and (type(name) is not str or any(a['name'] != name for a in targets)):
            raise ValueError('账号名称已变化，请刷新后重试')
    else:
        if type(name) is not str or not name.strip() or len(name) > 300:
            raise ValueError('请选择账号')
        targets = [a for a in accounts if a['name'] == name]
    if len(targets) != 1:
        raise ValueError('账号不存在或存在重复，请刷新并核对账号配置')
    _check_cache_names(targets, accounts)
    return targets[0]


def _check_revision(value, current):
    if value not in (None, '') and (type(value) is not str or re.fullmatch(r'[0-9a-f]{64}', value) is None or value != current):
        raise ValueError('账号清单已变化，请刷新后重试')


def _page_int(value, minimum, maximum):
    if type(value) is str and re.fullmatch(r'[0-9]{1,6}', value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError('历史分页参数不正确')
    return value


def _sort_input(sort, direction, keys, default):
    if type(sort) is not str or type(direction) is not str:
        raise ValueError('历史排序参数不正确')
    if not sort and direction:
        raise ValueError('历史排序参数不正确')
    if sort and sort not in keys or direction not in ('', 'asc', 'desc'):
        raise ValueError('历史排序参数不正确')
    return (sort or default, direction or 'desc')


def _metric_raw(record, keys):
    for key in keys:
        value = _output_scalar(record.get(key))
        if value not in (None, ''):
            return value
    return None


def _history_row(current, previous, metrics, index):
    from toolbox.tracker_diff import fans_comparable, diff_items, num_delta
    values = {'time': _output_scalar(current.get('_time')) or None}
    display = {'time': values['time'] or '-'}
    deltas, changes, notes = {}, [], []
    comparable = previous is not None and not current.get('error') and not previous.get('error')
    if previous is not None and not comparable:
        notes.append('相邻记录采集失败，不计算增减')
    if comparable and not fans_comparable(previous, current):
        notes.append('粉丝统计来源或约数口径变化，不计算粉丝增减')
    # Shared diff helpers expect finite numeric inputs. Preserve raw workbook
    # values for display/details but adapt each selected fallback before calling
    # them: strings such as inf/1e9999 are text, never comparable counts.
    numeric_current = {key: current.get(key) for key in ('name', 'fans_source', 'fans_approximate')}
    numeric_previous = {key: previous.get(key) for key in ('name', 'fans_source', 'fans_approximate')} if previous is not None else {}
    for _label, keys in metrics:
        if keys[0] in _NUM_KEYS:
            numeric_current[keys[0]] = _live_number(_metric_raw(current, keys))
            numeric_previous[keys[0]] = _live_number(_metric_raw(previous, keys)) if previous is not None else None
    shared = diff_items(numeric_previous, numeric_current, [(label, keys[0]) for label, keys in metrics if keys[0] in _NUM_KEYS]) if comparable else []
    for label, keys in metrics:
        key, value = keys[0], _metric_raw(current, keys)
        values[key], display[key] = value, _fmt_value(key, value)
        prior = _metric_raw(previous, keys) if previous is not None else None
        delta = None
        if comparable and key in _NUM_KEYS and (key != 'fans' or fans_comparable(previous, current)):
            delta = num_delta(numeric_previous, numeric_current, [key])
        deltas[key] = delta
        if comparable and value != prior and (key != 'fans' or fans_comparable(previous, current)):
            matched = next((item for item in shared if item.get('field') == key), None)
            changes.append({'field': key, 'label': label, 'previous': prior, 'current': value,
                'delta': delta, 'direction': matched['direction'] if matched else 'note',
                'text': matched['text'] if matched else label + '已变化'})
    if comparable and current.get('name') != previous.get('name') and not any(c['field'] == 'name' for c in changes):
        changes.insert(0, {'field': 'name', 'label': '昵称', 'previous': previous.get('name'),
            'current': current.get('name'), 'delta': None, 'direction': 'note', 'text': '昵称已变化'})
    for note in notes:
        changes.append({'field': '', 'label': '统计说明', 'previous': None, 'current': None,
                        'delta': None, 'direction': 'note', 'text': note})
    # Legacy display keys are retained; numeric sorting uses separate raw values.
    return dict(display, source_index=index, values=values, display=display,
                deltas=deltas, changes=changes, error=bool(current.get('error')))


def _history_sort_entry(current, previous, metrics, index, sort):
    """Keep only an index/key while comparing original adjacent records."""
    from toolbox.tracker_diff import fans_comparable
    comparable = previous is not None and not current.get('error') and not previous.get('error')
    fans_match = previous is None or fans_comparable(previous, current)
    changed = set()
    if comparable:
        changed = {keys[0] for _label, keys in metrics
                   if _metric_raw(current, keys) != _metric_raw(previous, keys)
                   and (keys[0] != 'fans' or fans_match)}
        if current.get('name') != previous.get('name'):
            changed.add('name')
    change_count = len(changed) + int(previous is not None and not comparable) + int(comparable and not fans_match)
    if sort == 'changes':
        key = (0, change_count)
    elif sort == 'time':
        key = _live_sort_key({'start': _output_scalar(current.get('_time')) or None}, 'start')
    else:
        keys = next(keys for _label, keys in metrics if keys[0] == sort)
        value = _metric_raw(current, keys)
        key = sort_key(_live_number(value) if sort in _NUM_KEYS else value)
    return {'source_index': index, 'key': key}


def history_page(payload):
    _payload(payload, {'kind', 'id', 'name', 'revision', 'history_revision', 'limit', 'offset', 'sort', 'direction'})
    kind = payload.get('kind')
    module, metrics = _kind_module(kind), MUSIC_METRICS if kind == 'music' else MEDIA_METRICS
    limit = _page_int(payload.get('limit', 50), 1, 200)
    offset = _page_int(payload.get('offset', 0), 0, 20000)
    columns = [{'key': 'time', 'label': '采集时间'}] + [{'key': keys[0], 'label': label} for label, keys in metrics]
    columns.append({'key': 'changes', 'label': '增减与变化'})
    sort, direction = _sort_input(payload.get('sort', ''), payload.get('direction', ''), {c['key'] for c in columns}, 'time')
    with _registry(kind) as registry:
        revision = _digest(registry.binding)
        _check_revision(payload.get('revision'), revision)
        accounts = _account_rows(kind, module, registry.items)
        account = _select_account(accounts, payload)
        snapshot = module.load_history_snapshot(account['name'])
        history_revision = _digest({'account': registry.binding, 'history': snapshot['binding']})
        prior_revision = payload.get('history_revision')
        if prior_revision not in (None, '') and (type(prior_revision) is not str or prior_revision != history_revision):
            raise ValueError('历史缓存已变化，请重新载入第一页')
        source = _output_rows(snapshot['rows'])
        # Validate every original scalar, but do not charge all expanded history
        # details against a single response budget before pagination. The native
        # owner already bounds the complete workbook and source cell count.
        for row in source:
            _output_mapping(row)
            for value in row.values():
                _output_scalar(value)
            _OutputBudget().take(row, preserve=True)
        table = [_history_sort_entry(row, source[i + 1] if i + 1 < len(source) else None, metrics, i, sort)
                 for i, row in enumerate(source)]
    table = sort_records(table, lambda item: item['key'], ascending=direction == 'asc')
    budget, rows = _OutputBudget(), []
    for item in table[offset:offset + limit]:
        index = item['source_index']
        rows.append(budget.take(_history_row(source[index], source[index + 1] if index + 1 < len(source) else None, metrics, index), preserve=True))
    return public_result({'kind': kind, 'id': _target_id(account), 'name': account['name'],
        'columns': columns, 'rows': rows, 'total': len(source),
        'limit': limit, 'offset': offset, 'sort': sort, 'direction': direction, 'complete': True,
        'revision': revision, 'history_revision': history_revision,
        'note': '先按原始相邻采集记录计算变化，再整库排序分页；空值始终最后。'})


@dataclass(frozen=True)
class _CollectPlan:
    kind: str
    account_id: str
    revision: str
    target: dict


def prepare_collect_one(payload):
    _payload(payload, {'kind', 'id', 'revision'})
    if set(payload) != {'kind', 'id', 'revision'} or type(payload.get('revision')) is not str or re.fullmatch(r'[0-9a-f]{64}', payload['revision']) is None:
        raise ValueError('单账号采集需要完整账号标识与清单版本，请刷新后重试')
    return _prepare_selected(payload)


def _prepare_selected(payload):
    """Internal legacy-live selection; public collect-one never accepts a name."""
    _payload(payload, {'kind', 'id', 'revision', 'name'})
    kind = payload.get('kind')
    module = _kind_module(kind)
    with _registry(kind) as registry:
        revision = _digest(registry.binding)
        _check_revision(payload.get('revision'), revision)
        accounts = _account_rows(kind, module, registry.items)
        account = _select_account(accounts, payload)
        return _CollectPlan(kind, _target_id(account), revision, deepcopy(account))


def prepare_collect_all(payload):
    _payload(payload, {'kind', 'platform', 'revision'})
    kind, platform = payload.get('kind'), payload.get('platform', '')
    module = _kind_module(kind)
    if type(platform) is not str or len(platform) > 40:
        raise ValueError('账号平台筛选无效')
    with _registry(kind) as registry:
        revision = _digest(registry.binding)
        _check_revision(payload.get('revision'), revision)
        accounts = _account_rows(kind, module, registry.items)
        targets = [a for a in accounts if not platform or a['platform'] == platform]
        if not targets:
            raise ValueError('没有符合条件的账号')
        _check_cache_names(targets, accounts)
        ids = [_target_id(a) for a in accounts]
        if len(set(ids)) != len(ids):
            raise ValueError('账号清单存在重复目标，请先核对')
        return [_CollectPlan(kind, _target_id(a), revision, deepcopy(a)) for a in targets]


@contextmanager
def _bound_plan(plan):
    if type(plan) is not _CollectPlan:
        raise ValueError('缺少服务端绑定的采集目标')
    module = _kind_module(plan.kind)
    with _registry(plan.kind) as registry:
        _check_revision(plan.revision, _digest(registry.binding))
        accounts = _account_rows(plan.kind, module, registry.items)
        account = _select_account(accounts, {'id': plan.account_id})
        if account != plan.target:
            raise ValueError('采集目标已变化，请刷新后重试')
        # Native registry pins remain open across collection and publication;
        # no account list/UID write-back is allowed in this use case.
        yield module, deepcopy(account)


def _cancelled(callback):
    return bool(callback and callback())


def _collect_live(module, account, record, is_cancelled):
    from tracker import douyin_live
    uid = record.get('uid') or account.get('douyin_uid')
    if not uid:
        uid = douyin_live.resolve_uid_from_url(account['url'])
    rows = douyin_live.fetch_live_history(uid)
    if _cancelled(is_cancelled):
        return {'status': 'cancelled', 'saved': False, 'verified': False, 'new': 0}
    with module.open_history_session(account['name'], write=True) as session:
        added = session.merge_live(rows, douyin_live._LIVE_HEADERS)
        cached = len(session.live_rows())
        return {'status': 'saved' if added else 'noop', 'saved': bool(added), 'verified': True,
                'new': added, 'cached': cached, 'total': len(rows)}


def _execute_plan(plan, is_cancelled, live_only, bound=None):
    from toolbox.recording_file_store import RecordingPartialError
    receipt = {'id': plan.account_id, 'name': _output_text(plan.target.get('name')),
               'collected': False, 'saved': False, 'verified': False, 'status': 'failed'}
    if _cancelled(is_cancelled):
        return dict(receipt, status='cancelled')
    try:
        from contextlib import nullcontext
        with (nullcontext(bound) if bound is not None else _bound_plan(plan)) as (module, account):
            if _cancelled(is_cancelled):
                return dict(receipt, status='cancelled')
            if live_only:
                if plan.kind != 'media' or account['platform'] != 'douyin':
                    raise ValueError()
                live = _collect_live(module, account, {}, is_cancelled)
                return dict(receipt, collected=True, saved=live['saved'], verified=live['verified'],
                            status=live['status'], live=live)
            record = _output_mapping(module.collect_account(account))
            if (not record or record.get('platform') not in (None, '', account['platform'])
                    or _output_scalar(record.get('error'))):
                return dict(receipt, error='采集失败，未写入历史')
            receipt['collected'] = True
            if _cancelled(is_cancelled):
                return dict(receipt, status='cancelled')
            saved = module.save_history_verified(account['name'], record)
            if type(saved) is not dict or saved.get('verified') is not True or saved.get('published') is not True:
                return dict(receipt, status='needs_review', saved=None, error='保存结果不确定，请核对后再操作')
            receipt.update(status='saved', saved=True, verified=True)
            if plan.kind == 'media' and account['platform'] == 'douyin' and not _cancelled(is_cancelled):
                try:
                    receipt['live'] = _collect_live(module, account, record, is_cancelled)
                except RecordingPartialError:
                    receipt['live'] = {'status': 'needs_review', 'saved': None, 'verified': False,
                                       'error': '直播历史保存结果不确定，请先核对'}
                except Exception:
                    receipt['live'] = {'status': 'failed', 'saved': False, 'verified': False,
                                       'error': '直播历史补充采集失败；指标已核对保存'}
            return receipt
    except RecordingPartialError:
        return dict(receipt, status='needs_review', saved=None, verified=False,
                    error='保存结果不确定，请人工核对；不会自动重试')
    except TrackerOutputError:
        raise
    except Exception:
        return dict(receipt, error='账号采集或安全保存失败，请核对后重试')


def collect_one(plan, on_progress=None, on_log=None, is_cancelled=None):
    return collect_prepared([plan], on_progress, on_log, is_cancelled)


def collect_prepared(plans, on_progress=None, on_log=None, is_cancelled=None, *, live_only=False):
    if type(plans) is not list or not plans or len(plans) > 2000 or any(type(p) is not _CollectPlan for p in plans):
        raise ValueError('缺少服务端绑定的采集目标')
    kinds = {p.kind for p in plans}
    if len(kinds) != 1 or len({p.account_id for p in plans}) != len(plans):
        raise ValueError('采集目标重复或类型不一致')
    budget, results, logs = _OutputBudget(), [], []
    # Job DTOs have a stricter cap than ordinary HTTP responses. Refuse an
    # oversized batch before any provider call or publication.
    if sum(len(p.target['name'].encode('utf-8')) * 4 + 1200 for p in plans) > 768 * 1024:
        raise ValueError('本批账号结果超过预算，请按平台分批采集')
    budget.remaining = 768 * 1024
    kind = next(iter(kinds))
    module = _kind_module(kind)
    # Canonical registry owner supplies a native cross-process directory lease
    # and pins its exact source file. It is read only: no commit or UID write.
    # Hold one lease for the whole four-worker batch, never four competing leases.
    with _registry(kind, exclusive=True) as registry:
        revision = _digest(registry.binding)
        accounts = _account_rows(kind, module, registry.items)
        bound_accounts = []
        for plan in plans:
            _check_revision(plan.revision, revision)
            account = _select_account(accounts, {'id': plan.account_id})
            if account != plan.target:
                raise ValueError('采集目标已变化，请刷新后重试')
            bound_accounts.append(deepcopy(account))
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(_execute_plan, plan, is_cancelled, live_only, (module, account)): plan
                       for plan, account in zip(plans, bound_accounts) if not _cancelled(is_cancelled)}
            for future in as_completed(futures):
                result = budget.take(future.result())
                results.append(result)
                status = result['status']
                state_text = {'saved': '已保存并核对', 'noop': '已核对，无新增', 'cancelled': '已取消，未新增写入',
                              'failed': '失败，未完成保存', 'needs_review': '保存结果不确定，请先人工核对'}[status]
                message = budget.take(_output_line(result['name'] + '：' + state_text))
                logs.append(message)
                if on_log:
                    on_log(message)
                _progress(on_progress, len(results), len(plans), f'已处理 {len(results)}/{len(plans)} 个账号')
    cancelled = _cancelled(is_cancelled) or any(r['status'] == 'cancelled' for r in results)
    ok = sum(r['verified'] and r['status'] in ('saved', 'noop') for r in results)
    failed = sum(r['status'] == 'failed' for r in results)
    review = sum(r['status'] == 'needs_review' or r.get('live', {}).get('status') == 'needs_review' for r in results)
    live = sum(r.get('live', {}).get('verified', False) for r in results)
    live_failed = sum(r.get('live', {}).get('status') == 'failed' for r in results)
    summary = f'采集{"已取消" if cancelled else "结束"}：核对成功 {ok}，失败 {failed}，需核对 {review}'
    return public_result({'ok': ok, 'failed': failed, 'needs_review': review, 'live': live,
        'live_failed': live_failed, 'new': sum(r.get('live', {}).get('new', 0) for r in results),
        'cached': sum(r.get('live', {}).get('cached', 0) for r in results),
        'processed': len(results), 'total': len(plans), 'cancelled': cancelled, 'results': results,
        'failures': [r for r in results if r['status'] in ('failed', 'needs_review')],
        'logs': logs[-200:], 'summary': summary,
        'note': '取消等待当前采集/保存结束；已核对结果保留。结果不确定时禁止自动重试。'})

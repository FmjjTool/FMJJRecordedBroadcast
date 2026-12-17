"""微博评论用例：详情预检、顶层与楼中楼分页、筛选和导出。

普通 BID 在本地转换 MID；详情受限不等于内容不存在。评论使用同一
登录身份读取，hotflow 与旧接口兼容，楼中楼预览和分页按评论 ID 去重。
"""

from __future__ import annotations

import html as _html
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from toolbox.comments_fetch_result import FetchResult
from toolbox.weibo_comments_http import CommentsClient, CommentHTTPError, numeric, checked_url

PAGE_SIZE = 10
IMG_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/134.0.0.0 Safari/537.36",
              "Referer": "https://weibo.com/"}
M_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15"
M_COMMENTS_API = "https://m.weibo.cn/api/comments/show"
HOTFLOW_API = "https://m.weibo.cn/comments/hotflow"

_FID_RE = re.compile(r'[0-9]{1,8}:[0-9]{1,24}\Z')
_BID_RE = re.compile(r'[A-Za-z0-9]{8,24}\Z')
_BASE62 = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
MAX_COMMENTS = 5000


# ==================== 输入解析 ====================

def parse_input(text: str) -> tuple[str, str]:
    """仅识别官方链接/ID；短链限官方 HTTPS 跳转且不携带登录态。"""
    s = (text or "").strip()
    if not s or len(s) > 4096:
        return "", ""
    if _FID_RE.fullmatch(s):
        return "fid", s
    if _BID_RE.fullmatch(s):
        return "bid", s
    if re.match(r'^(?:(?:www\.)?weibo\.com|m\.weibo\.cn|video\.weibo\.com|h5\.video\.weibo\.com|t\.cn)/', s, re.I):
        s = 'https://' + s
    match = re.search(r'https?://[^\s<>]+', s)
    if not match:
        return '', ''
    url = match.group(0).rstrip('，。；)）')
    if url.startswith('http://'):
        url = 'https://' + url[len('http://'):]
    try:
        parts = checked_url(url)
        if parts.hostname == 't.cn':
            if not re.fullmatch(r'/[A-Za-z0-9]{1,32}', parts.path):
                return '', ''
            with CommentsClient() as client:
                url = client.resolve(url)
            parts = checked_url(url)
        if parts.hostname == 'video.weibo.com' and parts.path == '/show':
            from urllib.parse import parse_qs
            ident = (parse_qs(parts.query).get('fid') or [''])[0]
            return ('fid', ident) if _FID_RE.fullmatch(ident) else ('', '')
        match = re.fullmatch(r'/(?:tv/show|show)/([0-9]+:[0-9]+)', parts.path)
        if match and parts.hostname in {'weibo.com', 'www.weibo.com', 'h5.video.weibo.com'}:
            return ('fid', match[1]) if _FID_RE.fullmatch(match[1]) else ('', '')
        match = re.fullmatch(r'/(?:[0-9]+|status|detail)/([A-Za-z0-9]{8,24})/?', parts.path)
        if match and parts.hostname in {'weibo.com', 'www.weibo.com', 'm.weibo.cn'}:
            return 'bid', match[1]
    except CommentHTTPError:
        return '', ''
    return "", ""


def bid_to_mid(ident: str) -> str:
    """微博原生四位 base62 → 七位十进制分组，不依赖详情网络。"""
    if type(ident) is not str or not _BID_RE.fullmatch(ident):
        raise CommentHTTPError('input')
    if ident.isdigit():
        return numeric(ident, zero=False)
    if len(ident) > 16:
        raise CommentHTTPError('input')
    groups = []
    for end in range(len(ident), 0, -4):
        value = 0
        for char in ident[max(0, end - 4):end]:
            value = value * 62 + _BASE62.index(char)
        groups.append(str(value).zfill(7) if end > 4 else str(value))
    return numeric(''.join(reversed(groups)), zero=False)


# ==================== 抓取 ====================

def _credentials(cookie):
    # A task holds one snapshot. Each request rechecks it without storing
    # response tickets or switching accounts part way through pagination.
    if type(cookie) is not str:
        raise CommentHTTPError('input')
    if cookie:
        return cookie, None
    try:
        from auth import cookie_identity_snapshot
        snapshot = cookie_identity_snapshot('weibo')
    except Exception:
        raise CommentHTTPError('identity') from None
    def check():
        current = cookie_identity_snapshot('weibo')
        return current.token == snapshot.token and current.value == snapshot.value
    return snapshot.value, check


def _error(document):
    msg = document.get('msg') or document.get('message') or ''
    code = str(document.get('errno') or document.get('error_code') or '')
    if type(msg) is not str:
        raise CommentHTTPError('parse')
    if code == '20101' or any(s in msg for s in ('不存在', '已删除', '已被删除')):
        return 'not_found'
    if any(s in msg for s in ('还没有人评论', '暂无数据', '暂无评论')):
        return 'empty'
    if any(s in msg for s in ('登录', '登陆')):
        return 'auth'
    if any(s in msg for s in ('频繁', '频次', '请求过多')):
        return 'rate'
    return 'blocked'


def fetch_video_info(ident: str, cookie: str = '') -> dict:
    """只有明确删除响应才认定不存在；其余预检失败返回 unknown。"""
    out = dict(exists=False, unknown=False, desc='', author='', comment_count=0, mid='')
    if type(ident) is not str:
        raise CommentHTTPError('input')
    fid = bool(_FID_RE.fullmatch(ident))
    mid = '' if fid else bid_to_mid(ident)
    try:
        ck, identity_check = _credentials(cookie)
        with CommentsClient(ck, identity_check=identity_check) as client:
            if fid:
                d = client.playinfo(ident)
                data = d.get('data') or {}
                st = data.get('Component_Play_Playinfo') if type(data) is dict else None
            else:
                d = client.get('/api/statuses/show', {'id': mid})
                if d.get('ok') == 0 or d.get('error_code') or d.get('errno'):
                    reason = _error(d)
                    return {**out, 'unknown': reason != 'not_found', 'mid': mid, 'reason': reason}
                st = d.get('data', d)
            if type(st) is not dict:
                raise CommentHTTPError('parse')
            found = st.get('mid') or st.get('idstr') or st.get('id') or (st.get('media_id') if fid else '')
            if not found:
                raise CommentHTTPError('parse')
            numeric(found, zero=False)
            user = st.get('user')
            user = {} if user is None else user
            if type(user) is not dict:
                raise CommentHTTPError('parse')
            for value in (st.get('text', ''), st.get('title', ''),
                          user.get('screen_name', ''), st.get('nickname', '')):
                if type(value) is not str:
                    raise CommentHTTPError('parse')
            count = st.get('comments_count') or 0
            numeric(count)
            out.update(exists=True, mid=str(found),
                desc=_strip_html(st.get('text') or st.get('title') or '')[:60] or '微博',
                author=user.get('screen_name') or st.get('nickname') or '',
                comment_count=int(count))
            return out
    except CommentHTTPError as exc:
        return {**out, 'unknown': True, 'mid': mid, 'reason': exc.code}


def _items(value):
    if type(value) is not list or len(value) > 500:
        raise CommentHTTPError('parse')
    for item in value:
        if type(item) is not dict:
            raise CommentHTTPError('parse')
        numeric(item.get('id') or item.get('idstr'), zero=False)
        for field in ('text', 'text_raw', 'source'):
            if field in item and (type(item[field]) is not str or len(item[field]) > 128 * 1024):
                raise CommentHTTPError('parse')
        if item.get('user') is not None and type(item['user']) is not dict:
            raise CommentHTTPError('parse')
        for field in ('screen_name', 'profile_image_url', 'avatar_hd'):
            field_value = (item.get('user') or {}).get(field)
            if field_value is not None and type(field_value) is not str:
                raise CommentHTTPError('parse')
        for field in ('pic', 'pic_infos'):
            if field in item and item[field] is not None and type(item[field]) not in (dict, list):
                raise CommentHTTPError('parse')
        pic = item.get('pic')
        pic = {} if pic is None else pic
        infos = item.get('pic_infos')
        infos = {} if infos is None else infos
        if type(pic) is not dict:
            raise CommentHTTPError('parse')
        pictures = list(infos.values()) if type(infos) is dict else infos
        if len(pictures) > 256:
            raise CommentHTTPError('parse')
        for picture in [pic] + pictures:
            if type(picture) is not dict or (picture.get('large') is not None and type(picture['large']) is not dict):
                raise CommentHTTPError('parse')
            for url in ((picture.get('large') or {}).get('url', ''), picture.get('bmiddle', '')):
                if type(url) is not str:
                    raise CommentHTTPError('parse')
        for field in ('total_number', 'reply_count', 'reply_id'):
            if item.get(field) not in (None, ''):
                numeric(item[field])
    return value


def _cursor(value):
    return numeric(value or 0)


def fetch_comments(mid: str, cookie: str = '', pages: int = 10,
                   progress=None, should_stop=None) -> list:
    """顶层和每根楼中楼分别最多 pages 页，返回兼容 list 的部分结果状态。"""
    if type(pages) is not int or not 1 <= pages <= 50:
        raise CommentHTTPError('input')
    if type(mid) is not str:
        raise CommentHTTPError('input')
    result, seen = FetchResult(), set()
    roots = []
    if should_stop and should_stop():
        result.cancelled = True
        return result
    if _FID_RE.fullmatch(mid):
        info = fetch_video_info(mid, cookie)
        mid = info.get('mid') or ''
        if not mid:
            raise CommentHTTPError(info.get('reason') or 'parse')
    else:
        mid = bid_to_mid(mid)

    def report(message):
        if progress:
            progress(message, len(result), MAX_COMMENTS)

    def partial(message):
        result.mark_partial(message)
        report(message)

    def add(item, root=None):
        ident = str(item.get('id') or item.get('idstr'))
        if ident in seen:
            return False
        if len(result) >= MAX_COMMENTS:
            raise CommentHTTPError('limit')
        row = {k: v for k, v in item.items() if k != 'comments'}
        row['root_id'] = str(root.get('id') or root.get('idstr')) if root else ident
        row['is_reply'] = root is not None
        quoted = item.get('reply_comment') or {}
        reply = item.get('reply_id') or (quoted.get('id') if type(quoted) is dict else '')
        if reply in (None, '', 0, '0'):
            reply = ''
        row['reply_id'] = str(reply or row['root_id']) if root else ''
        target = item.get('reply_to_user') or ''
        if type(target) is dict:
            target = target.get('screen_name') or ''
        if not target and type(quoted) is dict and type(quoted.get('user')) is dict:
            target = quoted['user'].get('screen_name') or ''
        if not target and root and row['reply_id'] == row['root_id']:
            target = (root.get('user') or {}).get('screen_name') or ''
        row['reply_to_user'] = target if type(target) is str else ''
        seen.add(ident)
        result.append(row)
        return True

    if should_stop and should_stop():
        result.cancelled = True
        return result
    ck, identity_check = _credentials(cookie)
    try:
        with CommentsClient(ck, should_stop=should_stop, identity_check=identity_check) as client:
            # Old posts without a hot flow still expose the legacy page API.
            legacy = False
            cursor, mtype, cursors = '0', '0', set()
            for page in range(1, pages + 1):
                client.check()
                if legacy:
                    d = client.get('/api/comments/show', {'id': mid, 'page': page})
                else:
                    d = client.get('/comments/hotflow', {'id': mid, 'mid': mid,
                        'max_id': cursor, 'max_id_type': mtype})
                if d.get('ok') != 1:
                    reason = _error(d)
                    if reason == 'empty':
                        break
                    if not legacy and page == 1 and reason == 'blocked':
                        legacy = True
                        report('微博热评流不可用，尝试兼容评论接口')
                        d = client.get('/api/comments/show', {'id': mid, 'page': 1})
                        if d.get('ok') != 1:
                            reason = _error(d)
                            if reason == 'empty':
                                break
                            raise CommentHTTPError(reason)
                    else:
                        raise CommentHTTPError(reason)
                data = d.get('data')
                if type(data) is not dict:
                    raise CommentHTTPError('parse')
                items = _items(data.get('data'))
                added = 0
                for item in items:
                    if add(item):
                        roots.append(item)
                        added += 1
                        preview = item.get('comments') or []
                        if type(preview) is dict:
                            preview = preview.get('data') or []
                        for child in _items(preview):
                            add(child, item)
                report(f'已抓取 {len(roots)} 条顶层评论 / 共 {len(result)} 条（含楼中楼）')
                if not items:
                    break
                if not added:
                    partial('顶层分页未产生新评论，已保留部分结果')
                    break
                if not legacy:
                    cursor, mtype = _cursor(data.get('max_id')), _cursor(data.get('max_id_type'))
                    if cursor == '0':
                        break
                    key = (cursor, mtype)
                    if key in cursors:
                        partial('顶层分页游标重复，已保留部分结果')
                        break
                    cursors.add(key)
                if page == pages:
                    partial('顶层评论已达本次页数上限，仅保留已抓取部分')
                else:
                    time.sleep(.25)

            for root in roots:
                client.check()
                rid = str(root.get('id') or root.get('idstr'))
                count = root.get('total_number', root.get('reply_count'))
                have = sum(1 for row in result if row.get('is_reply') and row['root_id'] == rid)
                if count is not None:
                    numeric(count)
                    if int(count) <= have:
                        continue
                cursor, mtype, cursors = '0', '0', set()
                for page in range(1, pages + 1):
                    client.check()
                    try:
                        d = client.get('/comments/hotFlowChild', {'cid': rid,
                            'max_id': cursor, 'max_id_type': mtype})
                        if d.get('ok') != 1:
                            reason = _error(d)
                            if reason == 'empty':
                                break
                            raise CommentHTTPError(reason)
                        data = d.get('data')
                        if type(data) is dict:
                            paging = data
                            data = data['data'] if 'data' in data else data.get('comments')
                        else:
                            paging = d
                        children = _items(data)
                        added = sum(add(child, root) for child in children)
                        report(f'楼中楼抓取中，已抓取 {len(result)} 条评论')
                        cursor = _cursor(paging.get('max_id'))
                        mtype = _cursor(paging.get('max_id_type'))
                        if not children or cursor == '0':
                            if count is not None and sum(1 for row in result if row.get('is_reply') and row['root_id'] == rid) < int(count):
                                partial('部分楼中楼未由平台返回，已保留当前结果')
                            break
                        if page > 1 and not added:
                            partial('楼中楼分页未产生新回复，已保留部分结果')
                            break
                        key = (cursor, mtype)
                        if key in cursors:
                            partial('楼中楼分页游标重复，已保留部分结果')
                            break
                        cursors.add(key)
                        if page == pages:
                            partial('楼中楼已达本次页数上限，仅保留已抓取部分')
                        else:
                            time.sleep(.25)
                    except CommentHTTPError as exc:
                        if exc.code in {'cancelled', 'limit', 'identity', 'rate', 'auth'}:
                            raise
                        partial('部分楼中楼抓取失败：' + str(exc))
                        break
    except CommentHTTPError as exc:
        if exc.code == 'cancelled':
            result.cancelled = True
            report(f'已取消，保留 {len(result)} 条评论')
        elif result:
            partial('仅保留已抓取部分：' + str(exc))
        else:
            raise
    order = {str(root.get('id') or root.get('idstr')): index for index, root in enumerate(roots)}
    result.sort(key=lambda row: (order.get(row['root_id'], len(order)), bool(row['is_reply'])))
    return result


# ==================== 字段提取 ====================

def _strip_html(text: str) -> str:
    """评论 HTML → 纯文本：emoji img 取 alt、@链接保留文字、<br> 换行。"""
    if not text:
        return ""
    t = re.sub(r"<br\s*/?\s*>", "\n", text, flags=re.I)
    t = re.sub(r'<img[^>]*alt="([^"]+)"[^>]*>', r"\1", t)
    t = re.sub(r"<a[^>]*>(.*?)</a>", r"\1", t, flags=re.S)
    t = re.sub(r"<[^>]+>", "", t)
    return _html.unescape(t).strip()


def comment_text(c: dict) -> str:
    text = _strip_html(c.get("text") or c.get("text_raw") or "")
    if c.get('is_reply') and not re.match(r'回复[^:：]{1,80}[:：]', text):
        target = c.get('reply_to_user') or ''
        text = (f'回复@{target}：' if target else '楼中楼：') + text
    return text


def comment_user(c: dict) -> str:
    return (c.get("user") or {}).get("screen_name") or "?"


def comment_author_ids(c: dict) -> set[str]:
    """评论作者的微博 UID 集合；用于精确识别账号本人评论。"""
    uid = str((c.get("user") or {}).get("id") or "").strip()
    return {uid} if uid else set()


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("like_counts") or c.get("like_count")
                   or c.get("attitudes_count") or 0)
    except (TypeError, ValueError):
        return 0


def avatar_url(c: dict) -> str:
    u = c.get("user") or {}
    return u.get("avatar_hd") or u.get("profile_image_url") or ""


def image_urls(c: dict) -> list:
    """微博评论配图（pic_infos / pic 兜底）。"""
    out = []
    pics = c.get("pic_infos")
    items = pics.values() if isinstance(pics, dict) else (
        pics if isinstance(pics, list) else [])
    for p in items:
        u = ((p or {}).get("large") or {}).get("url") or (p or {}).get("bmiddle") or ""
        if u:
            out.append(u)
    if not out:
        p = c.get("pic") or {}
        u = (p.get("large") or {}).get("url") or p.get("bmiddle") or ""
        if u:
            out.append(u)
    return out


def comment_ts(c: dict) -> int:
    ts = c.get("created_at")
    if isinstance(ts, (int, float)):
        return int(ts)
    s = str(ts or "").strip()
    now = int(time.time())
    try:
        return int(datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").timestamp())
    except ValueError:
        pass
    m = re.fullmatch(r"(\d+)秒前", s)
    if m:
        return now - int(m.group(1))
    m = re.fullmatch(r"(\d+)分钟前", s)
    if m:
        return now - int(m.group(1)) * 60
    m = re.fullmatch(r"(\d+)小时前", s)
    if m:
        return now - int(m.group(1)) * 3600
    m = re.fullmatch(r"(\d+)天前", s)
    if m:
        return now - int(m.group(1)) * 86400
    if s.startswith("刚刚"):
        return now
    m = re.fullmatch(r"昨天\s*(\d{1,2}):(\d{2})", s)
    if m:
        t = datetime.now() - timedelta(days=1)
        return int(t.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                             second=0).timestamp())
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", s)
    if m:
        t = datetime.now()
        try:
            return int(t.replace(month=int(m.group(1)), day=int(m.group(2)),
                                 hour=12, minute=0, second=0).timestamp())
        except ValueError:
            return 0
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            return int(datetime(int(m.group(1)), int(m.group(2)),
                                int(m.group(3))).timestamp())
        except ValueError:
            return 0
    return 0


def comment_time(c: dict) -> str:
    raw = str(c.get("created_at") or "").strip()
    # m端评论常只给日期（YYYY-MM-DD），原样显示避免补 00:00 误导
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", raw):
        return raw
    ts = comment_ts(c)
    if not ts:
        return raw
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (TypeError, ValueError, OSError):
        return ""


def comment_extra(c: dict) -> str:
    src = _strip_html(c.get("source") or "")
    if src.startswith("来自"):
        src = src[2:]
    parts = [x for x in (comment_time(c), src) if x]
    return " · ".join(parts)


# ==================== 搜索 / 筛选 / 保存 / 导出（共用层） ====================

from toolbox import comments_common as _cc


def filter_comments(comments: list, keyword: str = "", user: str = "",
                    image_mode: str = "all", min_likes: int = 0,
                    sort_by: str = "default") -> list:
    return _cc.filter_comments(sys.modules[__name__], comments, keyword, user,
                               image_mode, min_likes, sort_by)


def save_raw(comments: list, out_dir: Path, progress=None,
             task_event=None, threads: int = 4, *, output=None,
             basename: str = "comments") -> dict:
    return _cc.save_raw(sys.modules[__name__], comments, out_dir, progress,
                        task_event=task_event, threads=threads, output=output,
                        basename=basename)


def export_comments_png(comments: list, meta: dict, out_path: Path,
                        progress=None, *, output=None) -> Path:
    return _cc.export_comments_png(sys.modules[__name__], comments, meta,
                                   out_path, progress, output=output)

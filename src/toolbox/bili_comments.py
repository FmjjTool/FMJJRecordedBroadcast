"""B站评论区：抓取（图片+文本原始数据）/ 搜索筛选 / 导出长图。

- 视频：/x/web-interface/view 解析 BV/av + 标题（游客 buvid 指纹 / 登录 Cookie）
- 评论：/x/v2/reply WBI 签名翻页（热评排序，游客可翻前几页）
- 楼中楼：预览合并 /x/v2/reply/reply 分页，默认平铺并保留回复关系
- 图片：content.pictures（B站评论配图）
"""

from __future__ import annotations

import re
import sys
import time
import math
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from bili.wbi import UA, build_cookie_header, sign_wbi
from toolbox.bili_comments_http import (
    CollectionClient, CollectionStopped, CommentFetchError, validate_cookie,
)
from toolbox.comments_fetch_result import FetchResult

VIEW_API = "https://api.bilibili.com/x/web-interface/view"
DYN_API = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
REPLY_API = "https://api.bilibili.com/x/v2/reply"
CHILD_REPLY_API = "https://api.bilibili.com/x/v2/reply/reply"
PAGE_SIZE = 20
MAX_COMMENTS = 5000
IMG_HEADERS = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}

# 风控码（游客指纹被拦）：无法判定，不当作「视频不存在」
_RISK_CODES = {-352, -412, 412, -509, -799}


def _login_cookie() -> str:
    try:
        from auth import get_cookie
        return get_cookie("bilibili") or ""
    except Exception:
        raise CommentFetchError('登录状态无法安全读取，已停止抓取', kind='AuthRequired') from None


def _headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://www.bilibili.com/",
            "Accept-Language": "zh-CN,zh;q=0.9"}


def _credential_state(cookie):
    value = validate_cookie(cookie or _login_cookie())
    check = None if cookie else lambda: _login_cookie() == value
    return value, check


def _number(value, *, zero=False):
    if (type(value) not in (int, str) or not re.fullmatch(r'[0-9]{1,19}', str(value))
            or not (0 if zero else 1) <= int(value) < 2**63):
        raise CommentFetchError('评论编号或分页字段无效', kind='ParseChanged')
    return int(value)


def _envelope(response):
    try:
        data = response.json()
        if type(data) is not dict or type(data.get('code')) is not int:
            raise ValueError
    except Exception:
        raise CommentFetchError('评论响应结构已变化', kind='ParseChanged') from None
    code = data['code']
    if code:
        kind, hint = (('AuthRequired', '需要登录才能继续抓取') if code in {-101, -111, -4001}
                      else ('NotFound', '作品或评论区不存在') if code in {-404, 12006}
                      else ('RateLimited', '请求过于频繁，请稍后再试') if code in _RISK_CODES
                      else ('Blocked', '平台暂时拒绝访问，请稍后再试'))
        raise CommentFetchError(hint, kind=kind)
    result = data.get('data')
    if type(result) is not dict:
        raise CommentFetchError('评论响应缺少必要字段', kind='ParseChanged')
    return result


def _comment_fields(row):
    """Validate every field consumed by the desktop, filters and exporters."""
    def text(value, limit):
        if (type(value) is not str or len(value) > limit
                or any(0xD800 <= ord(char) <= 0xDFFF for char in value)):
            raise CommentFetchError('评论文本字段结构已变化', kind='ParseChanged')
        return value

    def image_url(value):
        value = text(value, 8192)
        if not value:
            return
        try:
            parsed = urlsplit(value)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username or parsed.password or parsed.port not in (None, 80, 443)
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError
        except Exception:
            raise CommentFetchError('评论图片链接格式无效', kind='ParseChanged') from None

    member, content = row.get('member'), row.get('content')
    if type(member) is not dict or type(content) is not dict:
        raise CommentFetchError('评论作者或正文结构已变化', kind='ParseChanged')
    text(content.get('message'), 65536)
    text(member.get('uname', ''), 512)
    if member.get('mid') is not None:
        _number(member['mid'], zero=True)
    image_url(member.get('avatar', ''))
    for key in ('like', 'ctime'):
        if row.get(key) is not None:
            _number(row[key], zero=True)
    control = row.get('reply_control')
    if control is not None:
        if type(control) is not dict:
            raise CommentFetchError('评论附加字段结构已变化', kind='ParseChanged')
        text(control.get('location', ''), 1024)
    pictures = content.get('pictures')
    if pictures is None:
        return
    if type(pictures) is not list or len(pictures) > 100:
        raise CommentFetchError('评论图片列表结构已变化', kind='ParseChanged')
    for picture in pictures:
        if type(picture) is not dict:
            raise CommentFetchError('评论图片字段结构已变化', kind='ParseChanged')
        image_url(picture.get('img_src'))
        for key in ('img_width', 'img_height'):
            if key in picture and not 0 < _number(picture[key]) <= 100000:
                raise CommentFetchError('评论图片尺寸无效', kind='ParseChanged')
        size = picture.get('img_size')
        if size is not None and (type(size) not in (int, float)
                or not math.isfinite(size) or not 0 <= size <= 2**31):
            raise CommentFetchError('评论图片大小无效', kind='ParseChanged')


# ==================== 输入解析 ====================

def parse_input(text: str) -> tuple[str, str]:
    """解析输入 → (kind, id)。kind: bvid / aid / dynamic / ''。

    支持：视频链接（bilibili.com/video/BV... 或 b23.tv 短链，短链在此网络跳转解析）、
    动态链接（t.bilibili.com/{id}、bilibili.com/opus/{id}，含动态短链）、
    纯 BV 号、纯 av 号/纯数字 aid、含 ?bvid= 的链接、纯动态 ID（长数字）。
    """
    s = (text or "").strip()
    if not s:
        return "", ""
    m = re.search(r"b23\.tv/([A-Za-z0-9]+)", s)
    if m:
        try:
            with httpx.Client(timeout=10, follow_redirects=True,
                              headers=_headers()) as c:
                r = c.get(f"https://b23.tv/{m.group(1)}")
                s = str(r.url)
        except Exception:
            return "", ""
    m = (re.search(r"bilibili\.com/video/(BV[A-Za-z0-9]{10})", s)
         or re.search(r"[?&]bvid=(BV[A-Za-z0-9]{10})", s, re.I))
    if m:
        return "bvid", m.group(1)
    m = re.search(r"(?:^|[^\d])[aA][vV](\d{5,12})", s)
    if m:
        return "aid", m.group(1)
    m = re.fullmatch(r"(BV[A-Za-z0-9]{10})", s)
    if m:
        return "bvid", m.group(1)
    if re.fullmatch(r"\d{5,12}", s):
        return "aid", s
    # 动态：t.bilibili.com/{id}、/opus/{id}、/dynamic/{id}；纯长数字动态 ID
    m = (re.search(r"t\.bilibili\.com/(\d{5,20})", s)
         or re.search(r"bilibili\.com/(?:opus|dynamic)/(\d{5,20})", s))
    if m:
        return "dynamic", m.group(1)
    if re.fullmatch(r"\d{13,20}", s):
        return "dynamic", s
    return "", ""


# ==================== 抓取 ====================

def fetch_video_info(ident: str, cookie: str = "") -> dict:
    """视频详情预检。返回 {exists, unknown, desc, author, comment_count, aid}。"""
    out = {"exists": False, "unknown": False, "desc": "", "author": "",
           "comment_count": 0, "aid": ""}
    param = _video_param(ident)
    try:
        credential, identity_check = _credential_state(cookie)
        with CollectionClient(headers=_headers(), identity_check=identity_check) as c:
            ck = build_cookie_header(c, credential)
            c.check()
            r = c.get(VIEW_API, params=param, headers={"Cookie": ck})
            data = _envelope(r)
    except CommentFetchError as error:
        return out if error.kind == 'NotFound' else {**out, "unknown": True}
    except Exception:
        return {**out, "unknown": True}
    try:
        stat, owner = data.get("stat") or {}, data.get("owner") or {}
        if type(stat) is not dict or type(owner) is not dict:
            raise ValueError
        out.update({
            "exists": True,
            "desc": str(data.get("title") or ""),
            "author": owner.get("name") or "",
            "comment_count": _number(stat.get("reply") or 0, zero=True),
            "aid": str(_number(data.get("aid"))),
        })
    except Exception:
        return {**out, "exists": False, "unknown": True}
    return out


def _video_param(ident):
    if type(ident) is not str:
        raise CommentFetchError('视频编号格式无效', kind='Input')
    if re.fullmatch(r'BV[A-Za-z0-9]{10}', ident):
        return {'bvid': ident}
    return {'aid': _number(ident)}


def fetch_dynamic_info(dynamic_id: str, cookie: str = "") -> dict:
    """动态详情预检（t.bilibili.com/{id} / opus/{id}）。

    接口：/x/polymer/web-dynamic/v1/detail，参数名必须是 **id**（用
    dynamic_id 会被 Gaia 风控拦 4101139），游客 + buvid Cookie 可查。
    返回 {exists, unknown, desc, author, comment_count, comment_id,
    comment_type}。comment_id/comment_type 是该动态评论区的权威坐标
    （basic.comment_id_str/comment_type）：图文/转发动态的评论挂在相簿
    （type=1/11）或源动态下，只有纯文字动态才是 type=17 + 动态 ID 本身。
    """
    out = {"exists": False, "unknown": False, "desc": "", "author": "",
           "comment_count": 0, "comment_id": "", "comment_type": 0}
    dynamic_id = str(_number(dynamic_id))
    try:
        credential, identity_check = _credential_state(cookie)
        with CollectionClient(headers=_headers(), identity_check=identity_check) as c:
            ck = build_cookie_header(c, credential)
            c.check()
            r = c.get(DYN_API, params={
                "id": dynamic_id, "platform": "web",
                "features": "itemOpusStyle,opusBigCover,onlyfanVote"},
                headers={"Cookie": ck,
                         "Referer": "https://www.bilibili.com/"})
            data = _envelope(r)
    except CommentFetchError as error:
        return out if error.kind == 'NotFound' else {**out, "unknown": True}
    except Exception:
        return {**out, "unknown": True}
    item = data.get("item") or {}
    if not item:
        return out
    basic = item.get("basic") or {}
    author, desc = "", ""
    comment_count = 0
    # modules 新版是 dict（module_author/module_dynamic/module_stat），
    # 旧版是 list——双兼容
    mods = item.get("modules") or {}
    if isinstance(mods, dict):
        ma = mods.get("module_author") or {}
        md = mods.get("module_dynamic") or {}
        ms = mods.get("module_stat") or {}
    else:
        ma, md, ms = {}, {}, {}
        for m in mods if isinstance(mods, list) else []:
            if m.get("module_author"):
                ma = m["module_author"]
            elif m.get("module_dynamic"):
                md = m["module_dynamic"]
            elif m.get("module_stat"):
                ms = m["module_stat"]
    author = ma.get("name") or ""
    # 正文：文字动态 desc / 图文 opus 标题或描述 / 转发动态 desc.text
    major_opus = (md.get("major") or {}).get("opus") or {}
    desc = ((md.get("desc") or {}).get("text")
            or major_opus.get("title")
            or ((major_opus.get("description") or {}).get("text") or ""))
    cc = ms.get("comment")
    if isinstance(cc, dict):
        cc = cc.get("count")
    try:
        comment_count = int(cc or 0)
    except (TypeError, ValueError):
        comment_count = 0
    out.update({
        "exists": True, "desc": desc, "author": author,
        "comment_count": comment_count,
        "comment_id": str(basic.get("comment_id_str") or ""),
        "comment_type": int(basic.get("comment_type") or 0),
    })
    return out


def fetch_comments(oid: str, cookie: str = "", pages: int = 10,
                   progress=None, should_stop=None, ctype: int = 1) -> list:
    """抓取顶层和楼中楼，返回兼容 list 的 FetchResult。

    oid 支持 aid 或 BV 号（自动转 aid）；视频评论 ctype=1（默认），
    动态评论 ctype 取 fetch_dynamic_info 返回的 comment_type（1/11/17），
    oid 为其 comment_id（图文/转发动态的评论挂在相簿或源动态下）。
    热评排序（sort=2）；pages 同时限制顶层和每根评论的子回复页数，
    全调用受请求/响应体/时间/5000条上限约束。预览与子回复分页按rpid去重。
    """
    if type(pages) is not int or not 1 <= pages <= 50:
        raise CommentFetchError('抓取页数须为1到50', kind='Input')
    if type(ctype) is not int or ctype not in {1, 11, 17}:
        raise CommentFetchError('评论区类型无效', kind='Input')
    if type(oid) is not str:
        raise CommentFetchError('评论区编号无效', kind='Input')
    param = _video_param(oid) if ctype == 1 else {'aid': _number(oid)}
    out, by_id = FetchResult(), {}

    def warn(message):
        out.mark_partial(message)
        if progress:
            progress(message, 0, pages)

    def append(row, root=None):
        if type(row) is not dict:
            raise CommentFetchError('评论字段结构已变化', kind='ParseChanged')
        rid = str(_number(row.get('rpid_str') or row.get('rpid')))
        root_id = str(root['rpid_str'] if root is not None else rid)
        parent = str(_number(row.get('parent_str') or row.get('parent') or root_id)) if root is not None else ''
        if root is not None and row.get('root_str', row.get('root')) is not None:
            actual_root = _number(row.get('root_str') or row.get('root'), zero=True)
            if actual_root not in {0, int(root_id)}:
                raise CommentFetchError('楼中楼归属不一致，已停止抓取', kind='ParseChanged')
        _comment_fields(row)
        if rid in by_id:
            if by_id[rid]['root_id'] != root_id:
                raise CommentFetchError('评论归属不一致，已停止抓取', kind='ParseChanged')
            return by_id[rid], False
        if len(out) >= MAX_COMMENTS:
            raise CommentFetchError('抓取达到评论条数上限，结果可能不完整', kind='Limit')
        item = dict(row)
        item.pop('replies', None)
        item.update(rpid_str=rid, root_id=root_id, reply_id=parent, is_reply=root is not None)
        if root is not None:
            target = by_id.get(parent)
            if target is not None and target['root_id'] != root_id:
                raise CommentFetchError('楼中楼回复归属不一致', kind='ParseChanged')
            item['reply_to_user'] = ((target.get('member') or {}).get('uname') or '') if target else ''
        by_id[rid] = item
        out.append(item)
        return item, True

    def rows(data):
        if 'replies' not in data:
            raise CommentFetchError('评论响应缺少列表字段', kind='ParseChanged')
        values = data.get('replies')
        if values is None:
            return []
        if type(values) is not list or len(values) > 100:
            raise CommentFetchError('评论列表结构已变化', kind='ParseChanged')
        return values

    def page_total(data, number):
        page = data.get('page')
        if page is None:
            return None
        if type(page) is not dict:
            raise CommentFetchError('评论分页结构已变化', kind='ParseChanged')
        reported = page.get('num', page.get('pn'))
        if reported is not None and _number(reported) != number:
            raise CommentFetchError('评论分页停滞，结果可能不完整', kind='ParseChanged')
        return _number(page['count'], zero=True) if 'count' in page else None

    def request(c, path, params, ck):
        c.check()
        url = sign_wbi(path, params, c)
        return _envelope(c.get(url, headers={'Cookie': ck}))

    def children(c, parent, source, ck, oid_value):
        previews = source.get('replies')
        if previews is None:
            previews = []
        if type(previews) is not list or len(previews) > 100:
            raise CommentFetchError('楼中楼预览结构已变化', kind='ParseChanged')
        root_id = parent['rpid_str']
        for child in previews:
            c.check()
            append(child, parent)
        declared = source.get('rcount', source.get('count'))
        expected = _number(declared, zero=True) if declared is not None else None
        preview_ids = {key for key, value in by_id.items()
                       if value['is_reply'] and value['root_id'] == root_id}
        if expected == 0 or (expected is not None and len(preview_ids) >= expected):
            return
        if expected is None and not previews:
            return
        seen_pages, server_ids = set(), set()
        for child_page in range(1, pages + 1):
            c.check()
            data = request(c, CHILD_REPLY_API, {'type': ctype, 'oid': oid_value,
                'root': int(root_id), 'pn': child_page, 'ps': PAGE_SIZE}, ck)
            batch, total = rows(data), page_total(data, child_page)
            if not batch:
                if expected is not None and len(server_ids | {
                        key for key, value in by_id.items() if value['is_reply'] and value['root_id'] == root_id}) < expected:
                    warn('楼中楼返回内容少于平台标记数量，结果可能不完整')
                return
            signature = tuple(str(_number(value.get('rpid_str') or value.get('rpid')))
                              for value in batch if type(value) is dict)
            if signature in seen_pages:
                warn('楼中楼分页停滞，结果可能不完整')
                return
            seen_pages.add(signature)
            new_ids = set(signature) - server_ids
            if not new_ids:
                warn('楼中楼分页没有新增评论，结果可能不完整')
                return
            server_ids.update(signature)
            for child in batch:
                c.check()
                append(child, parent)
            if progress:
                progress(f'已获取 {len(out)} 条评论（含楼中楼）', child_page, pages)
            target = total if total is not None else expected
            if target is not None and len(server_ids) >= target:
                return
            if target is None and len(batch) < PAGE_SIZE:
                return
            if child_page == pages:
                warn('楼中楼达到本次页数上限，结果可能不完整')
            else:
                time.sleep(0.2)

    try:
        credential, identity_check = _credential_state(cookie)
        with CollectionClient(headers=_headers(), should_stop=should_stop,
                              identity_check=identity_check) as c:
            ck = build_cookie_header(c, credential)
            c.check()
            oid_value = _number(_envelope(c.get(VIEW_API, params=param, headers={'Cookie': ck}))['aid']) \
                if 'bvid' in param else param['aid']
            seen_pages, roots = set(), set()
            for pn in range(1, pages + 1):
                data = request(c, REPLY_API, {'type': ctype, 'oid': oid_value,
                    'pn': pn, 'ps': PAGE_SIZE, 'sort': 2}, ck)
                batch, total = rows(data), page_total(data, pn)
                if not batch:
                    if total is not None and len(roots) < total:
                        warn('评论列表少于平台标记数量，可能需要登录或已受限')
                    break
                signature = tuple(str(_number(value.get('rpid_str') or value.get('rpid')))
                                  for value in batch if type(value) is dict)
                if signature in seen_pages or not (set(signature) - roots):
                    warn('评论分页停滞，结果可能不完整')
                    break
                seen_pages.add(signature)
                for source in batch:
                    c.check()
                    parent, _ = append(source)
                    roots.add(parent['rpid_str'])
                    try:
                        children(c, parent, source, ck, oid_value)
                    except CollectionStopped:
                        raise
                    except CommentFetchError as error:
                        warn('部分楼中楼未完整获取：' + str(error))
                        if error.kind != 'ParseChanged':
                            raise
                if progress:
                    progress(f'已获取 {len(out)} 条评论（含楼中楼）', pn, pages)
                # count can include child replies on Bilibili; do not use it as
                # a top-level row count or end a full page prematurely.
                if len(batch) < PAGE_SIZE:
                    if total is not None and total > len(out):
                        warn('评论返回内容少于平台标记数量，结果可能不完整')
                    break
                if pn == pages:
                    warn('顶层评论达到本次页数上限，结果可能不完整')
                else:
                    time.sleep(0.2)
    except CollectionStopped:
        out.cancelled = True
        warn('已停止抓取，保留已获取的评论')
    except CommentFetchError as error:
        if not out:
            raise
        warn('抓取未完整完成：' + str(error))
    except Exception:
        if not out:
            raise CommentFetchError('评论响应结构已变化，请稍后再试', kind='ParseChanged') from None
        warn('部分评论响应结构已变化，结果可能不完整')
    for item in out:
        if item['is_reply']:
            target = by_id.get(item['reply_id'])
            if target is not None and target['root_id'] == item['root_id']:
                item['reply_to_user'] = target['member'].get('uname') or ''
    return out


# ==================== 字段提取 ====================

def comment_text(c: dict) -> str:
    text = (c.get("content") or {}).get("message") or ""
    if c.get('is_reply'):
        target = c.get('reply_to_user') or c.get('reply_id') or c.get('root_id') or ''
        prefix = f'回复 @{target}：' if c.get('reply_to_user') else f'回复评论 {target}：'
        return prefix + text
    return text


def comment_user(c: dict) -> str:
    return (c.get("member") or {}).get("uname") or "?"


def comment_author_ids(c: dict) -> set[str]:
    """评论作者的 B 站 UID 集合；用于精确识别账号本人评论。"""
    mid = str((c.get("member") or {}).get("mid") or "").strip()
    return {mid} if mid else set()


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("like") or 0)
    except (TypeError, ValueError):
        return 0


def avatar_url(c: dict) -> str:
    return (c.get("member") or {}).get("avatar") or ""


def image_urls(c: dict) -> list:
    out = []
    for p in ((c.get("content") or {}).get("pictures") or []):
        u = p.get("img_src") or ""
        if u:
            out.append(u)
    return out


def comment_ts(c: dict) -> int:
    try:
        return int(c.get("ctime") or 0)
    except (TypeError, ValueError):
        return 0


def comment_time(c: dict) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(comment_ts(c)))
    except (TypeError, ValueError, OSError):
        return ""


def comment_extra(c: dict) -> str:
    loc = ((c.get("reply_control") or {}).get("location") or "").replace("IP属地：", "")
    parts = [x for x in (comment_time(c), loc) if x]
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

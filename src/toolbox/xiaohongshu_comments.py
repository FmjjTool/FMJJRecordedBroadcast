"""小红书评论用例：笔记预检、首屏/浏览器评论、楼中楼、筛选与导出。

网页评论接口需要平台签名；本模块优先读取页面 __INITIAL_STATE__ 的首屏评论，
登录态下用无头浏览器拦截 comment/page 响应补充分页。Cookie 只在本机浏览器
上下文中使用，不写入日志或磁盘。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from toolbox import comments_common as _cc
from toolbox.comments_fetch_result import FetchResult

MAX_COMMENTS = 5000
_NOTE_RE = re.compile(r"[0-9a-f]{24}", re.I)
_URL_RE = re.compile(r"xiaohongshu\.com/(?:explore|discovery/item)/([0-9a-f]{24})", re.I)
_SHORT_RE = re.compile(r"xhslink\.com/(?:a/)?([A-Za-z0-9_-]{3,64})", re.I)


class XiaohongshuCommentError(RuntimeError):
    pass


def parse_input(text: str) -> tuple[str, str]:
    s = (text or "").strip()
    if not s or len(s) > 4096:
        return "", ""
    if _NOTE_RE.fullmatch(s):
        return "note", s
    if re.match(r"^(?:(?:www\.)?xiaohongshu\.com)/", s, re.I):
        s = "https://" + s
    if re.match(r"^(?:www\.)?xhslink\.com/", s, re.I):
        s = "https://" + s
    m = re.search(r"https?://[^\s<>]+", s)
    if not m:
        return "", ""
    url = m.group(0)
    match = _URL_RE.search(url)
    if match:
        return "note", match.group(1)
    match = _SHORT_RE.search(url)
    return ("short", match.group(1)) if match else ("", "")


def _page_url(note_id: str, source_url: str = "") -> str:
    """保留分享链接的 xsec_token 等查询参数；只接受小红书官方域名。"""
    raw = (source_url or "").strip()
    if raw:
        if re.match(r"^(?:(?:www\.)?xiaohongshu\.com)/", raw, re.I):
            raw = "https://" + raw
        match = re.search(r"https?://[^\s<>]+", raw)
        if match:
            url = match.group(0)
            try:
                from urllib.parse import urlsplit
                parts = urlsplit(url)
                if (parts.scheme == "https"
                        and parts.hostname in {"xiaohongshu.com", "www.xiaohongshu.com"}
                        and _URL_RE.search(url)):
                    return url
            except (TypeError, ValueError):
                pass
    return f"https://www.xiaohongshu.com/explore/{note_id}"


def resolve_short(code: str) -> str:
    """解析 xhslink.com 分享短链为笔记 ID；只跟随官方短链一次。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,64}", str(code or "")):
        raise XiaohongshuCommentError("小红书短链格式无效")
    try:
        import httpx
        with httpx.Client(timeout=15, follow_redirects=False, verify=True,
                          trust_env=False,
                          headers={"User-Agent": "Mozilla/5.0"}) as client:
            response = client.get(f"https://xhslink.com/{code}")
            if not 300 <= response.status_code < 400:
                raise XiaohongshuCommentError("小红书短链解析失败")
            match = _URL_RE.search(response.headers.get("location", ""))
            if not match:
                raise XiaohongshuCommentError("小红书短链未指向有效笔记")
            return match.group(1)
    except XiaohongshuCommentError:
        raise
    except Exception as exc:
        raise XiaohongshuCommentError("小红书短链解析失败") from exc


def _credentials(cookie):
    if type(cookie) is not str:
        raise XiaohongshuCommentError("小红书抓取参数不符合安全要求")
    if cookie:
        return cookie
    try:
        from auth import cookie_identity_snapshot
        return cookie_identity_snapshot("xiaohongshu").value
    except Exception:
        return ""


def _state(html: str):
    marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html or "")
    if not marker:
        return None
    start = marker.end()
    depth = 0
    in_string = escaped = False
    for index in range(start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(re.sub(r"\bundefined\b", "null",
                                             html[start:index + 1]))
                except ValueError:
                    return None
    return None


def _note_from_state(state, note_id):
    if not isinstance(state, dict):
        return {}
    note = (state.get("note") or {})
    mapping = note.get("noteDetailMap") or {}
    entry = mapping.get(note_id) or {}
    value = entry.get("note") if isinstance(entry, dict) else None
    if isinstance(value, dict):
        return value
    first = note.get("firstNoteId") or ""
    entry = mapping.get(first) or {}
    return entry.get("note") if isinstance(entry, dict) else {}


def fetch_video_info(note_id: str, cookie: str = "", source_url: str = "") -> dict:
    out = dict(exists=False, unknown=False, desc="", author="", comment_count=0)
    if not _NOTE_RE.fullmatch(str(note_id or "")):
        raise XiaohongshuCommentError("小红书抓取参数不符合安全要求")
    try:
        from platforms.xiaohongshu import _fetch
        html = _fetch(_page_url(note_id, source_url), cookie=_credentials(cookie))
    except Exception:
        return {**out, "unknown": True, "reason": "network"}
    note = _note_from_state(_state(html), note_id)
    if not note:
        return {**out, "unknown": True, "reason": "parse"}
    title = str(note.get("title") or note.get("desc") or "")
    user = note.get("user") or {}
    count = note.get("commentCount") or (note.get("interactInfo") or {}).get("commentCount") or 0
    try:
        count = int(str(count).replace("万", "0000").replace("+", "") or 0)
    except (TypeError, ValueError):
        count = 0
    return {"exists": True, "unknown": False,
            "desc": title[:60] or "小红书笔记",
            "author": str(user.get("nickname") or ""),
            "comment_count": count}


def _comment_items(value):
    if value is None:
        return []
    if type(value) is not list:
        return []
    return [item for item in value if type(item) is dict]


def _add(row, root, result, seen):
    ident = str(row.get("id") or row.get("commentId") or "").strip()
    if not ident or ident in seen:
        return False
    if len(result) >= MAX_COMMENTS:
        return False
    item = dict(row)
    item["root_id"] = str(root.get("id") or ident) if root is not None else ident
    item["is_reply"] = root is not None
    item["reply_id"] = str(root.get("id") or "") if root is not None else ""
    item["reply_to_user"] = str(row.get("replyToUserName") or "")
    seen.add(ident)
    result.append(item)
    return True


def _browser_comments(note_id, cookie, pages, should_stop, source_url=""):
    """登录态下用无头浏览器滚动并拦截评论分页响应。"""
    url = _page_url(note_id, source_url)
    found = []
    try:
        from toolbox.browser_process import sync_playwright
        from toolbox.browser import launch
    except Exception:
        return found
    try:
        with sync_playwright() as playwright:
            browser = launch(playwright, headless=True,
                             args=["--disable-blink-features=AutomationControlled"],
                             timeout=30000)
            try:
                context = browser.new_context(
                    user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/126.0.0.0 Safari/537.36"),
                    viewport={"width": 1366, "height": 900}, locale="zh-CN")
                if cookie:
                    cookies = []
                    for part in cookie.split(";"):
                        name, _, value = part.strip().partition("=")
                        if name and value:
                            cookies.append({"name": name, "value": value,
                                            "domain": ".xiaohongshu.com", "path": "/"})
                    if cookies:
                        context.add_cookies(cookies)
                page = context.new_page()

                def on_response(response):
                    if "comment/page" not in response.url:
                        return
                    try:
                        body = response.json()
                    except Exception:
                        return
                    data = body.get("data") if isinstance(body, dict) else None
                    if isinstance(data, dict) and isinstance(data.get("comments"), list):
                        found.append(data)

                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3000)
                for _ in range(max(2, pages * 2)):
                    if should_stop and should_stop():
                        break
                    page.mouse.wheel(0, 1800)
                    page.wait_for_timeout(1200)
                    if len(found) >= pages:
                        break
            finally:
                browser.close()
    except Exception:
        return found
    return found


def fetch_comments(note_id: str, cookie: str = "", pages: int = 10,
                   progress=None, should_stop=None, source_url: str = "") -> list:
    if type(pages) is not int or not 1 <= pages <= 50:
        raise XiaohongshuCommentError("小红书抓取参数不符合安全要求")
    if not _NOTE_RE.fullmatch(str(note_id or "")):
        raise XiaohongshuCommentError("小红书抓取参数不符合安全要求")
    result, seen = FetchResult(), set()
    if should_stop and should_stop():
        result.cancelled = True
        return result

    def report(message):
        if progress:
            progress(message, len(result), MAX_COMMENTS)

    with_cookie = _credentials(cookie)
    url = _page_url(note_id, source_url)
    try:
        from platforms.xiaohongshu import _fetch
        html = _fetch(url, cookie=with_cookie)
        note = _note_from_state(_state(html), note_id)
        if not note:
            if should_stop and should_stop():
                result.cancelled = True
                return result
            raise XiaohongshuCommentError(
                "小红书需要登录或链接已失效（请使用带 xsec_token 的分享链接）")
        for root in _comment_items(note.get("comments")):
            _add(root, None, result, seen)
            for child in _comment_items(root.get("subComments")):
                _add(child, root, result, seen)
        report(f"已读取首屏 {len(result)} 条评论")
        if not result:
            raise XiaohongshuCommentError("该笔记暂无可读取的评论")
        # 首屏之外由浏览器滚动补充；没有浏览器或未登录时保留首屏部分结果
        for page_data in _browser_comments(note_id, with_cookie, pages,
                                           should_stop, source_url=source_url):
            if should_stop and should_stop():
                result.cancelled = True
                break
            for root in _comment_items(page_data.get("comments")):
                _add(root, None, result, seen)
                for child in _comment_items(root.get("subComments")):
                    _add(child, root, result, seen)
        if should_stop and should_stop():
            result.cancelled = True
        return result
    except XiaohongshuCommentError:
        raise
    except Exception as exc:
        from platforms.page_http import PageHTTPError
        if isinstance(exc, PageHTTPError):
            raise XiaohongshuCommentError(
                "小红书需要登录或链接已失效（请使用带 xsec_token 的分享链接）") from None
        raise XiaohongshuCommentError("小红书页面读取失败，请稍后重试") from None


# ==================== 字段提取 ====================

def comment_text(c: dict) -> str:
    text = str(c.get("content") or "").strip()
    if c.get("is_reply") and not re.match(r"回复[^:：]{1,80}[:：]", text):
        target = str(c.get("reply_to_user") or "")
        text = (f"回复@{target}：" if target else "楼中楼：") + text
    return text


def comment_user(c: dict) -> str:
    user = c.get("userInfo") or c.get("user") or {}
    return str(user.get("nickname") or "?") if isinstance(user, dict) else "?"


def comment_author_ids(c: dict) -> set[str]:
    user = c.get("userInfo") or c.get("user") or {}
    uid = str(user.get("userId") or user.get("id") or "").strip() if isinstance(user, dict) else ""
    return {uid} if uid else set()


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("likeCount") or 0)
    except (TypeError, ValueError):
        return 0


def avatar_url(c: dict) -> str:
    user = c.get("userInfo") or c.get("user") or {}
    return str(user.get("image") or "") if isinstance(user, dict) else ""


def image_urls(c: dict) -> list:
    out = []
    for picture in c.get("pictures") or []:
        if isinstance(picture, dict):
            url = picture.get("urlDefault") or picture.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                out.append(url)
    return out


def comment_ts(c: dict) -> int:
    try:
        value = int(c.get("createTime") or 0)
    except (TypeError, ValueError):
        return 0
    if value > 10 ** 12:
        value //= 1000
    return max(0, value)


def comment_time(c: dict) -> str:
    raw = str(c.get("createTime") or "")
    if raw and not raw.isdigit():
        return raw
    ts = comment_ts(c)
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (TypeError, ValueError, OSError):
        return ""


def comment_extra(c: dict) -> str:
    parts = [x for x in (comment_time(c), str(c.get("ipLocation") or "")) if x]
    return " · ".join(parts)


# ==================== 搜索 / 筛选 / 保存 / 导出（共用层） ====================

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
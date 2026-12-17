"""快手评论用例：视频预检、评论分页、楼中楼、筛选与导出。

快手网页评论 GraphQL 需要登录态。登录后使用应用已保存的快手 Cookie
只在请求内存中转发；未登录或风控时返回明确状态，不伪造空结果。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

from toolbox import comments_common as _cc
from toolbox.comments_fetch_result import FetchResult
from toolbox.kuaishou_comments_http import (
    Client, KuaishouHTTPError, checked_photo_id,
)

MAX_COMMENTS = 5000
_SHORT_RE = re.compile(r"kuaishou\.com/short-video/([A-Za-z0-9_-]{3,128})", re.I)
_F_RE = re.compile(r"kuaishou\.com/f/([A-Za-z0-9_-]{3,128})", re.I)
_V_SHORT_RE = re.compile(r"v\.kuaishou\.com/([A-Za-z0-9_-]{3,128})", re.I)


# ==================== 输入解析 ====================

def parse_input(text: str) -> tuple[str, str]:
    s = (text or "").strip()
    if not s or len(s) > 4096:
        return "", ""
    if re.fullmatch(r"[A-Za-z0-9_-]{3,128}", s):
        return "photo", s
    if re.match(r"^(?:(?:www|m|v)\.)?kuaishou\.com/", s, re.I):
        s = "https://" + s
    m = re.search(r"https?://[^\s<>]+", s)
    if not m:
        return "", ""
    url = m.group(0)
    match = _SHORT_RE.search(url)
    if match:
        return "photo", match.group(1)
    match = _F_RE.search(url)
    if match:
        return "short", match.group(1)
    match = _V_SHORT_RE.search(url)
    if match:
        return "vshort", match.group(1)
    return "", ""


# ==================== 抓取 ====================

def _credentials(cookie):
    if type(cookie) is not str:
        raise KuaishouHTTPError("input")
    if cookie:
        return cookie, None
    try:
        from auth import cookie_identity_snapshot
        snapshot = cookie_identity_snapshot("kuaishou")
    except Exception:
        raise KuaishouHTTPError("identity") from None

    def check():
        current = cookie_identity_snapshot("kuaishou")
        return current.token == snapshot.token and current.value == snapshot.value

    return snapshot.value, check


def _resolve_short(code: str) -> str:
    """短链解析为 photo id；只跟随快手官方短链一次。"""
    try:
        from platforms.kuaishou import _fetch
        html = _fetch(f"https://www.kuaishou.com/f/{code}")
    except Exception:
        raise KuaishouHTTPError("network") from None
    match = _SHORT_RE.search(html or "")
    if not match:
        raise KuaishouHTTPError("parse")
    return match.group(1)


def resolve_short(code: str) -> str:
    """公开函数：解析 f/ 或 v.kuaishou.com 分享短链。"""
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,128}", str(code or "")):
        raise KuaishouHTTPError("input")
    try:
        return _resolve_short(code)
    except KuaishouHTTPError:
        pass
    try:
        import httpx
        with httpx.Client(timeout=15, follow_redirects=False, verify=True,
                          trust_env=False,
                          headers={"User-Agent": "Mozilla/5.0"}) as client:
            response = client.get(f"https://v.kuaishou.com/{code}")
            if not 300 <= response.status_code < 400:
                raise KuaishouHTTPError("parse")
            match = _SHORT_RE.search(response.headers.get("location", ""))
            if not match:
                raise KuaishouHTTPError("parse")
            return match.group(1)
    except KuaishouHTTPError:
        raise
    except Exception as exc:
        raise KuaishouHTTPError("network") from exc


def fetch_video_info(photo_id: str, cookie: str = "") -> dict:
    out = dict(exists=False, unknown=False, desc="", author="", comment_count=0)
    try:
        photo_id = checked_photo_id(photo_id)
    except KuaishouHTTPError:
        raise
    try:
        from platforms.kuaishou import KuaishouParser
        info = KuaishouParser().parse(
            f"https://www.kuaishou.com/short-video/{photo_id}")
    except Exception:
        return {**out, "unknown": True, "reason": "network"}
    if info is None:
        return {**out, "unknown": True, "reason": "parse"}
    return {
        "exists": True, "unknown": False,
        "desc": str(getattr(info, "title", "") or "快手视频")[:60],
        "author": str(getattr(info, "author", "") or ""),
        "comment_count": int(getattr(info, "comment_count", 0) or 0),
        "video_id": photo_id,
    }


def _items(value, limit=1000):
    if value is None:
        return []
    if type(value) is not list or len(value) > limit:
        raise KuaishouHTTPError("parse")
    return [item for item in value if type(item) is dict]


def _add(row, root, result, seen):
    ident = str(row.get("commentId") or "").strip()
    if not ident or ident in seen:
        return False
    if len(result) >= MAX_COMMENTS:
        raise KuaishouHTTPError("limit")
    item = dict(row)
    item["root_id"] = str(root.get("commentId") or ident) if root is not None else ident
    item["is_reply"] = root is not None
    item["reply_id"] = str(root.get("commentId") or "") if root is not None else ""
    item["reply_to_user"] = str(row.get("replyToUserName") or "")
    seen.add(ident)
    result.append(item)
    return True


def fetch_comments(photo_id: str, cookie: str = "", pages: int = 10,
                   progress=None, should_stop=None) -> list:
    if type(pages) is not int or not 1 <= pages <= 50:
        raise KuaishouHTTPError("input")
    photo_id = checked_photo_id(photo_id)
    result, seen = FetchResult(), set()
    if should_stop and should_stop():
        result.cancelled = True
        return result

    def report(message):
        if progress:
            progress(message, len(result), MAX_COMMENTS)

    def partial(message):
        result.mark_partial(message)
        report(message)

    ck, identity_check = _credentials(cookie)
    try:
        with Client(ck, should_stop=should_stop,
                    identity_check=identity_check) as client:
            pcursor = ""
            for page in range(1, pages + 1):
                client.check()
                data = client.comments(photo_id, pcursor)
                roots = _items(data.get("rootComments"))
                added = 0
                for root in roots:
                    if _add(root, None, result, seen):
                        added += 1
                    for child in _items(root.get("subComments")):
                        _add(child, root, result, seen)
                report(f"已抓取 {len(result)} 条评论（含楼中楼）")
                new_cursor = str(data.get("pcursor") or "")
                if not roots or new_cursor in ("", "no_more", pcursor):
                    break
                if not added:
                    partial("评论分页未产生新内容，已保留部分结果")
                    break
                pcursor = new_cursor
            if should_stop and should_stop():
                result.cancelled = True
            return result
    except KuaishouHTTPError as exc:
        if exc.code == "cancelled":
            result.cancelled = True
            return result
        raise


# ==================== 字段提取 ====================

def comment_text(c: dict) -> str:
    text = str(c.get("content") or "").strip()
    if c.get("is_reply") and not re.match(r"回复[^:：]{1,80}[:：]", text):
        target = str(c.get("reply_to_user") or "")
        text = (f"回复@{target}：" if target else "楼中楼：") + text
    return text


def comment_user(c: dict) -> str:
    return str(c.get("authorName") or "?")


def comment_author_ids(c: dict) -> set[str]:
    uid = str(c.get("authorId") or "").strip()
    return {uid} if uid else set()


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("likedCount") or 0)
    except (TypeError, ValueError):
        return 0


def avatar_url(c: dict) -> str:
    return str(c.get("headurl") or "")


def image_urls(c: dict) -> list:
    value = c.get("commentImage") or c.get("imageUrl") or ""
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return [value]
    return []


def comment_ts(c: dict) -> int:
    try:
        value = int(c.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0
    if value > 10 ** 12:
        value //= 1000
    return max(0, value)


def comment_time(c: dict) -> str:
    ts = comment_ts(c)
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (TypeError, ValueError, OSError):
        return ""


def comment_extra(c: dict) -> str:
    return comment_time(c)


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
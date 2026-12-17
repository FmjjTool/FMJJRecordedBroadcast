"""AcFun 评论用例：视频预检、顶层/楼中楼分页、筛选与导出。

接口使用公开的 PC 评论列表（sourceId=dougaId、sourceType=3），
楼中楼来自每页 subCommentsMap，并对尚未展开的子评论继续翻页。
仅使用内存中的登录态快照，不保存响应票据。
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from toolbox import comments_common as _cc
from toolbox.comments_fetch_result import FetchResult
from toolbox.acfun_comments_http import AcFunHTTPError, Client, numeric

MAX_COMMENTS = 5000
_PAGE_SIZE = 50
_AC_RE = re.compile(r"ac([0-9]{1,24})\Z", re.I)
_URL_RE = re.compile(r"acfun\.cn/v/(ac[0-9]{1,24})", re.I)


# ==================== 输入解析 ====================

def parse_input(text: str) -> tuple[str, str]:
    s = (text or "").strip()
    if not s or len(s) > 4096:
        return "", ""
    m = _AC_RE.fullmatch(s)
    if m:
        return "ac", m.group(1)
    if s.isdigit() and len(s) <= 24:
        return "ac", s
    if re.match(r"^(?:(?:www|m|w)\.)?acfun\.cn/", s, re.I):
        s = "https://" + s
    m = re.search(r"https?://[^\s<>]+", s)
    if not m:
        return "", ""
    m2 = _URL_RE.search(m.group(0))
    return ("ac", m2.group(1)[2:]) if m2 else ("", "")


# ==================== 抓取 ====================

def _credentials(cookie):
    if type(cookie) is not str:
        raise AcFunHTTPError("input")
    if cookie:
        return cookie, None
    try:
        from auth import cookie_identity_snapshot
        snapshot = cookie_identity_snapshot("acfun")
    except Exception:
        raise AcFunHTTPError("identity") from None

    def check():
        current = cookie_identity_snapshot("acfun")
        return current.token == snapshot.token and current.value == snapshot.value

    return snapshot.value, check


def _balanced_json(text: str, marker: str):
    """读取 marker 后第一个完整 JSON 对象（花括号配平，兼容字符串）。"""
    start = text.find(marker)
    if start < 0:
        return None
    start += len(marker)
    while start < len(text) and text[start] in " \t\r\n=":
        start += 1
    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    in_string = escaped = False
    for index in range(start, len(text)):
        char = text[index]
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
                    return json.loads(text[start:index + 1])
                except ValueError:
                    return None
    return None


def _page_info(html: str):
    for marker in ("window.pageInfo = window.videoInfo =",
                   "window.pageInfo=window.videoInfo=",
                   "window.videoInfo ="):
        data = _balanced_json(html, marker)
        if isinstance(data, dict):
            return data
    return None


def fetch_video_info(ident: str, cookie: str = "") -> dict:
    """明确删除/不存在才认定 not_found；其余预检失败返回 unknown。"""
    out = dict(exists=False, unknown=False, desc="", author="",
               comment_count=0, douga_id="", video_id="")
    try:
        ac_id = numeric(ident, zero=False)
    except AcFunHTTPError:
        raise
    if not ac_id:
        raise AcFunHTTPError("input")
    try:
        ck, identity_check = _credentials(cookie)
        with Client(ck, identity_check=identity_check) as client:
            html = client.page(ac_id)
    except AcFunHTTPError as exc:
        if exc.code == "not_found":
            return out
        return {**out, "unknown": True, "reason": exc.code}
    if "页面不存在" in html or "视频不存在" in html:
        return out
    data = _page_info(html)
    if not isinstance(data, dict):
        return {**out, "unknown": True, "reason": "parse"}
    douga = data.get("dougaId") or ac_id
    current = data.get("currentVideoId") or ""
    title = str(data.get("title") or "").strip()
    try:
        numeric(douga, zero=False)
    except AcFunHTTPError:
        return {**out, "unknown": True, "reason": "parse"}
    count = data.get("commentCount", data.get("commentCountRealValue", 0))
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        count = 0
    return {
        "exists": True, "unknown": False,
        "desc": title[:60] or "AcFun 视频",
        "author": "",
        "comment_count": max(0, count),
        "douga_id": str(douga),
        "video_id": str(current) if current else str(douga),
    }


def _items(value, limit=1000):
    if type(value) is not list or len(value) > limit:
        raise AcFunHTTPError("parse")
    return [item for item in value if type(item) is dict]


def _error(document):
    result = document.get("result")
    if result in (0, "0"):
        return ""
    message = str(document.get("error_msg") or document.get("message") or "")
    if any(s in message for s in ("登录", "登陆")):
        return "auth"
    if any(s in message for s in ("频繁", "频次", "稍后")):
        return "rate"
    if any(s in message for s in ("参数", "格式")):
        return "input"
    return "blocked"


def _add(row, root, result, seen):
    ident = str(row.get("commentId") or "").strip()
    if not ident or not re.fullmatch(r"[0-9]{1,24}", ident) or ident in seen:
        return False
    if len(result) >= MAX_COMMENTS:
        raise AcFunHTTPError("limit")
    item = dict(row)
    item["root_id"] = str(root.get("commentId") or ident) if root is not None else ident
    item["is_reply"] = root is not None
    item["reply_id"] = (str(root.get("commentId") or "")
                        if root is not None else "")
    item["reply_to_user"] = str(row.get("replyToUserName") or "")
    seen.add(ident)
    result.append(item)
    return True


def fetch_comments(ac_id: str, cookie: str = "", pages: int = 10,
                   progress=None, should_stop=None) -> list:
    """顶层与每根楼中楼分别最多 pages 页，返回兼容 list 的部分结果状态。"""
    if type(pages) is not int or not 1 <= pages <= 50:
        raise AcFunHTTPError("input")
    ac_id = numeric(ac_id, zero=False)
    result, seen = FetchResult(), set()
    info = fetch_video_info(ac_id, cookie)
    douga = info.get("douga_id") or ac_id
    if should_stop and should_stop():
        result.cancelled = True
        return result

    def report(message):
        if progress:
            progress(message, len(result), MAX_COMMENTS)

    def partial(message):
        result.mark_partial(message)
        report(message)

    def collect(document, root=None):
        if root is None:
            return _items(document.get("rootComments"))
        block = (document.get("subCommentsMap") or {}).get(
            str(root.get("commentId")))
        block = block if type(block) is dict else {}
        return _items(block.get("subComments"))

    ck, identity_check = _credentials(cookie)
    try:
        with Client(ck, should_stop=should_stop,
                    identity_check=identity_check) as client:
            roots = []
            for page in range(1, pages + 1):
                client.check()
                document = client.comments(douga, page)
                reason = _error(document)
                if reason:
                    if reason in ("auth", "rate", "blocked", "input"):
                        raise AcFunHTTPError(reason)
                    break
                items = collect(document)
                added = 0
                for root in items:
                    if _add(root, None, result, seen):
                        roots.append(root)
                        added += 1
                    block = (document.get("subCommentsMap") or {}).get(
                        str(root.get("commentId"))) or {}
                    for child in _items((block.get("subComments") if type(block) is dict else None) or []):
                        _add(child, root, result, seen)
                report(f"已抓取 {len(roots)} 条顶层评论 / 共 {len(result)} 条（含楼中楼）")
                total_pages = document.get("totalPage")
                try:
                    total_pages = int(total_pages or 0)
                except (TypeError, ValueError):
                    total_pages = 0
                if not items or (total_pages and page >= total_pages):
                    break
                if not added:
                    partial("顶层分页未产生新评论，已保留部分结果")
                    break

            # 楼中楼预览不完整时，用 pivotCommentId 继续拉取该根评论的子页
            for root in roots:
                if should_stop and should_stop():
                    result.cancelled = True
                    break
                root_id = str(root.get("commentId") or "")
                try:
                    expected = int(root.get("subCommentCount") or 0)
                except (TypeError, ValueError):
                    expected = 0
                if expected <= 0:
                    continue
                have = sum(1 for item in result
                           if str(item.get("root_id")) == root_id and item.get("is_reply"))
                if have >= expected:
                    continue
                last = next((str(item.get("commentId")) for item in reversed(result)
                             if str(item.get("root_id")) == root_id
                             and item.get("is_reply")), "")
                for page in range(2, pages + 1):
                    client.check()
                    document = client.comments(douga, page, root_id, last)
                    reason = _error(document)
                    if reason:
                        if reason == "input":
                            partial("楼中楼分页参数不被支持，已保留部分结果")
                        elif reason in ("auth", "rate", "blocked"):
                            raise AcFunHTTPError(reason)
                        break
                    block = (document.get("subCommentsMap") or {}).get(root_id) or {}
                    children = _items((block.get("subComments") if type(block) is dict else None) or [])
                    fresh = 0
                    for child in children:
                        if _add(child, root, result, seen):
                            fresh += 1
                    if not fresh:
                        break
                    last = str(children[-1].get("commentId") or last)
                    have += fresh
                    if have >= expected:
                        break
            if should_stop and should_stop():
                result.cancelled = True
            return result
    except AcFunHTTPError as exc:
        if exc.code == "cancelled":
            result.cancelled = True
            return result
        raise


# ==================== 字段提取 ====================

def _image_info_url(info) -> str:
    if not isinstance(info, dict):
        return ""
    for key in ("originImage", "expandedImage", "smallSharedImage", "thumbnailImage"):
        node = info.get(key)
        if not isinstance(node, dict):
            continue
        for item in node.get("cdnUrls") or []:
            if isinstance(item, dict) and item.get("url"):
                return str(item["url"])
    return ""


def _strip_ubb(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"\[emot=[^\]]*\]", "[表情]", text)
    text = re.sub(r"\[[^\[\]]{1,20}\]", "", text)
    return text.strip()


def comment_text(c: dict) -> str:
    text = _strip_ubb(str(c.get("content") or ""))
    if c.get("is_reply") and not re.match(r"回复[^:：]{1,80}[:：]", text):
        target = str(c.get("reply_to_user") or "")
        text = (f"回复@{target}：" if target else "楼中楼：") + text
    return text


def comment_user(c: dict) -> str:
    return str(c.get("userName") or "?")


def comment_author_ids(c: dict) -> set[str]:
    uid = str(c.get("userId") or "").strip()
    return {uid} if uid else set()


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("likeCount") or 0)
    except (TypeError, ValueError):
        return 0


def avatar_url(c: dict) -> str:
    url = str(c.get("avatarImage") or "").strip()
    if url:
        return url
    return _image_info_url(c.get("userHeadImgInfo"))


def image_urls(c: dict) -> list:
    url = str(c.get("imageUrl") or "").strip()
    if url:
        return [url]
    found = _image_info_url(c.get("imageInfo"))
    return [found] if found else []


def comment_ts(c: dict) -> int:
    try:
        value = int(c.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0
    if value > 10 ** 12:
        value //= 1000
    return max(0, value)


def comment_time(c: dict) -> str:
    raw = str(c.get("postDate") or "").strip()
    if raw:
        return raw
    ts = comment_ts(c)
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (TypeError, ValueError, OSError):
        return ""


def comment_extra(c: dict) -> str:
    parts = [x for x in (comment_time(c), str(c.get("deviceModel") or ""),
                         str(c.get("ipLocation") or "")) if x]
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
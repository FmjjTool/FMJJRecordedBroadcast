"""抖音评论区：抓取（图片+文本原始数据）/ 搜索筛选 / 导出长图。

评论能力：
- 顶层 /comment/list/ 与楼中楼 /comment/list/reply/ 均使用 a_bogus 签名；
  只读统一账号的当前登录态，未登录时仅使用本次内存游客会话
- 顶层与每根回复最多 1–50 页，整次最多 200 请求 / 5000 条 / 32 MiB；
  单响应 2 MiB，180 秒合作检查期限，分页停滞与部分失败明确标记
- 作者模式：HTTP 直调 post 列表（常被 Argus 风控拦截）→ Playwright 回退
- 导出：PIL 绘制评论区长图（头像/昵称/文本/图片内嵌，仿抖音 App 浅色样式）
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

import requests

from multi_downloader import UA_PC, _douyin_abogus

COMMENT_API = "https://www.douyin.com/aweme/v1/web/comment/list/"
REPLY_API = "https://www.douyin.com/aweme/v1/web/comment/list/reply/"
DETAIL_API = "https://www.douyin.com/aweme/v1/web/aweme/detail/"
PAGE_SIZE = 20
IMG_HEADERS = {"User-Agent": UA_PC, "Referer": "https://www.douyin.com/"}


# ==================== 抓取 ====================

def _sess(cookie: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA_PC, "Referer": "https://www.douyin.com/"})
    if cookie:
        s.headers["Cookie"] = cookie
    return s


def _cookie_or_guest() -> str:
    """优先登录 Cookie；无则空串（游客模式）。"""
    try:
        from auth import get_cookie
        return get_cookie("douyin") or ""
    except Exception:
        return ""


def fetch_video_info(aweme_id: str, cookie: str = "") -> dict:
    """视频详情预检（aweme/detail 完整浏览器指纹参数）。

    返回 {exists, unknown, desc, author, comment_count, aweme_type}。
    exists=False 且 unknown=False：接口正常返回但无详情 → 视频确实不存在。
    unknown=True：请求被风控（空响应/解析失败），无法判定，调用方不应据此报「视频不存在」。
    """
    if not cookie:
        cookie = _cookie_or_guest()
    base = (DETAIL_API + "?"
            "device_platform=webapp&aid=6383&channel=channel_pc_web"
            f"&aweme_id={aweme_id}&update_version_code=170400&pc_client_type=1"
            "&version_code=190500&version_name=19.5.0&cookie_enabled=true"
            "&screen_width=1536&screen_height=864&browser_language=zh-CN"
            "&browser_platform=Win32&browser_name=Chrome&browser_version=127.0.0.0"
            "&browser_online=true&engine_name=Blink&engine_version=127.0.0.0"
            "&os_name=Windows&os_version=10&cpu_core_num=8&device_memory=8"
            "&platform=PC&downlink=1.25&effective_type=4g&round_trip_time=50")
    out = {"exists": False, "unknown": False, "desc": "", "author": "",
           "comment_count": 0, "aweme_type": None}
    d = None
    for attempt in range(2):
        # 第 2 次降级游客（登录 Cookie 失效/被风控的兜底）
        use_ck = cookie if attempt == 0 else ""
        s = _sess(use_ck)
        if not use_ck:
            try:
                s.get("https://www.douyin.com/", timeout=15)
            except Exception:
                pass
        a_bogus = _douyin_abogus(base.split("?")[1], UA_PC)
        if not a_bogus:
            return {**out, "unknown": True}
        try:
            r = s.get(f"{base}&a_bogus={a_bogus}", timeout=15)
            if not r.text.strip():
                raise ValueError("空响应（风控）")
            d = r.json()
            break
        except Exception:
            d = None
            time.sleep(1.2)
    if d is None:
        return {**out, "unknown": True}
    aw = d.get("aweme_detail") or {}
    if not aw:
        return out
    stat = aw.get("statistics") or {}
    out.update({
        "exists": True,
        "desc": str(aw.get("desc") or ""),
        "author": (aw.get("author") or {}).get("nickname") or "",
        "comment_count": int(stat.get("comment_count") or 0),
        "aweme_type": aw.get("aweme_type"),
    })
    return out


MAX_COMMENT_BYTES = 2 * 1024 * 1024
MAX_COMMENT_TOTAL_BYTES = 32 * 1024 * 1024
MAX_COMMENT_REQUESTS = 200
MAX_COMMENTS = 5000
MAX_COMMENT_SECONDS = 180


class CommentFetchError(RuntimeError):
    """固定、脱敏的评论抓取失败，不携带请求 URL 或响应正文。"""

    def __init__(self, kind: str):
        self.kind = kind
        messages = {
            "network": "抖音评论网络异常",
            "blocked": "抖音暂时拒绝访问评论",
            "auth": "抖音评论需要登录或登录状态已变化",
            "rate_limited": "抖音请求过于频繁，请稍后再试",
            "parse_changed": "抖音评论接口可能已变化",
            "signature": "抖音评论签名不可用",
            "limit": "已达本次抖音评论抓取限制",
            "cancelled": "已停止抖音评论抓取",
            "target": "抖音评论请求参数无效",
        }
        super().__init__(messages.get(kind, "抖音评论抓取失败"))


def _comment_number(value, *, maximum=10**32 - 1) -> str:
    if (type(value) not in (str, int)
            or re.fullmatch(r"[0-9]{1,32}", str(value)) is None
            or int(value) > maximum):
        raise CommentFetchError("parse_changed")
    return str(value)


class _CommentRun:
    """评论与楼中楼共用的请求边界；只访问抖音固定 HTTPS 路由。"""

    def __init__(self, session, should_stop, identity_check):
        self.session, self.should_stop = session, should_stop
        self.identity_check = identity_check
        self.deadline = time.monotonic() + MAX_COMMENT_SECONDS
        self.requests = self.size = 0

    def check(self):
        if self.should_stop and self.should_stop():
            raise CommentFetchError("cancelled")
        if time.monotonic() >= self.deadline:
            raise CommentFetchError("limit")
        if self.identity_check:
            self.identity_check()

    def read(self, endpoint, params=None):
        self.check()
        home = endpoint == "https://www.douyin.com/" and params is None
        if not home:
            allowed = {"device_platform", "aid", "app_name", "version_code",
                       "cursor", "count", "item_type"}
            allowed |= ({"aweme_id"} if endpoint == COMMENT_API else
                        {"item_id", "comment_id"})
            if (endpoint not in (COMMENT_API, REPLY_API) or type(params) is not dict
                    or set(params) != allowed
                    or any(type(v) is not str or len(v) > 64 for v in params.values())
                    or params.get("device_platform") != "webapp"
                    or params.get("aid") != "6383"
                    or params.get("app_name") != "aweme"
                    or params.get("version_code") != "170808"
                    or params.get("item_type") != "0"
                    or params.get("count") != str(PAGE_SIZE)):
                raise CommentFetchError("target")
            for name in ({"cursor", "aweme_id"} if endpoint == COMMENT_API else
                         {"cursor", "item_id", "comment_id"}):
                _comment_number(params[name])
            query = urlencode(params)
            signature = _douyin_abogus(query, UA_PC)
            self.check()
            if type(signature) is not str or not signature or len(signature) > 2048:
                raise CommentFetchError("signature")
            url = endpoint + "?" + query + "&" + urlencode({"a_bogus": signature})
        else:
            url = endpoint
        if self.requests >= MAX_COMMENT_REQUESTS:
            raise CommentFetchError("limit")
        self.requests += 1
        response = None
        try:
            response = self.session.get(url, timeout=(5, 15), stream=True,
                                        allow_redirects=False, verify=True)
            self.check()
            if response.status_code in (401, 403):
                raise CommentFetchError("auth" if response.status_code == 401 else "blocked")
            if response.status_code == 429:
                raise CommentFetchError("rate_limited")
            if 300 <= response.status_code < 400:
                raise CommentFetchError("blocked")
            if response.status_code != 200:
                raise CommentFetchError("network")
            mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if mime not in (("text/html",) if home else ("application/json", "text/json")):
                raise CommentFetchError("parse_changed")
            maximum = MAX_COMMENT_BYTES
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isdigit() or int(length) > maximum):
                raise CommentFetchError("limit")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                self.check()
                self.size += len(chunk)
                if len(chunk) > maximum - len(body) or self.size > MAX_COMMENT_TOTAL_BYTES:
                    raise CommentFetchError("limit")
                body.extend(chunk)
            self.check()
            if home:
                return None
            try:
                data = json.loads(bytes(body))
            except (ValueError, UnicodeError, RecursionError):
                raise CommentFetchError("parse_changed") from None
            if type(data) is not dict or type(data.get("status_code")) is not int:
                raise CommentFetchError("parse_changed")
            if data["status_code"] != 0:
                raise CommentFetchError("blocked")
            if "comments" not in data:
                raise CommentFetchError("parse_changed")
            comments = data.get("comments")
            if comments is None:
                comments = []
            if type(comments) is not list or len(comments) > 200:
                raise CommentFetchError("parse_changed")
            if type(data.get("has_more")) not in (int, bool) or data["has_more"] not in (0, 1):
                raise CommentFetchError("parse_changed")
            if data["has_more"]:
                _comment_number(data.get("cursor"))
            # Validate before publishing the page, including the embedded previews.
            for item in comments:
                _validate_comment(item)
                previews = item.get("reply_comment")
                if previews is None:
                    previews = []
                if type(previews) is not list or len(previews) > 200:
                    raise CommentFetchError("parse_changed")
                for preview in previews:
                    _validate_comment(preview)
            return data
        except requests.RequestException:
            raise CommentFetchError("network") from None
        finally:
            if response is not None:
                response.close()


def _validate_comment(item):
    if type(item) is not dict:
        raise CommentFetchError("parse_changed")
    _comment_number(item.get("cid"))
    if (item.get("text") is not None and type(item["text"]) is not str
            or len(item.get("text") or "") > 100000
            or type(item.get("user") or {}) is not dict):
        raise CommentFetchError("parse_changed")
    user = item.get("user") or {}
    if (user.get("nickname") is not None and type(user["nickname"]) is not str
            or len(user.get("nickname") or "") > 1000):
        raise CommentFetchError("parse_changed")
    for name in ("avatar_medium", "avatar_thumb", "avatar_larger"):
        _validate_url_list(user.get(name))
    images = item.get("image_list")
    if images is None:
        images = []
    if type(images) is not list or len(images) > 256:
        raise CommentFetchError("parse_changed")
    for image in images:
        if type(image) is not dict:
            raise CommentFetchError("parse_changed")
        for name in ("origin_url", "download_url", "medium_url", "crop_url", "thumb_url"):
            _validate_url_list(image.get(name))
    if (item.get("ip_label") is not None and type(item["ip_label"]) is not str
            or len(item.get("ip_label") or "") > 1000):
        raise CommentFetchError("parse_changed")
    for name in ("create_time", "digg_count"):
        if item.get(name) not in (None, ""):
            _comment_number(item[name], maximum=2**63 - 1)
    for name in ("reply_comment_total", "reply_id", "reply_to_reply_id"):
        if item.get(name) not in (None, ""):
            _comment_number(item[name])


def _validate_url_list(value):
    if value is None:
        return
    if type(value) is not dict:
        raise CommentFetchError("parse_changed")
    urls = value.get("url_list")
    if urls is None:
        return
    if (type(urls) is not list or len(urls) > 64
            or any(type(url) is not str or len(url) > 8192 for url in urls)):
        raise CommentFetchError("parse_changed")


def fetch_comments(aweme_id: str, cookie: str = "", pages: int = 10,
                   progress=None, should_stop=None) -> list:
    """抓取顶层与楼中楼，按根评论及其回复排列，保持 list 调用兼容。

    顶层与每个根评论各最多 pages 页（1–50）；整次请求还受 200 请求、
    5000 条、32 MiB 与 180 秒合作检查期限限制。登录身份固定，只有网络
    故障最多重试两次；拒绝/结构变化不自动换号。取消或部分失败保留已取结果。
    """
    from toolbox.comments_fetch_result import FetchResult

    if (type(aweme_id) is not str
            or re.fullmatch(r"[0-9]{15,32}", aweme_id) is None
            or type(pages) is not int or not 1 <= pages <= 50):
        raise ValueError("抖音作品 ID 或抓取页数无效（页数需为 1–50）")
    identity_check = None
    if not cookie:
        try:
            from auth import cookie_identity_snapshot
            identity = cookie_identity_snapshot("douyin")
            cookie = identity.value
        except Exception:
            raise CommentFetchError("auth") from None

        def identity_check():
            try:
                current = cookie_identity_snapshot("douyin")
                if current.token != identity.token or current.value != identity.value:
                    raise ValueError
            except Exception:
                raise CommentFetchError("auth") from None
    if (type(cookie) is not str or len(cookie) > 16384
            or any(ord(char) < 32 or ord(char) > 126 for char in cookie)):
        raise CommentFetchError("auth")
    out, seen, roots = FetchResult(), set(), []
    session = _sess(cookie)
    run = _CommentRun(session, should_stop, identity_check)

    def note(message):
        out.mark_partial(message)
        if progress:
            progress(message, len(roots), pages)

    def append(item, root=None):
        cid = str(item["cid"])
        if cid in seen:
            return False
        if len(out) >= MAX_COMMENTS:
            raise CommentFetchError("limit")
        copied = {k: v for k, v in item.items() if k != "reply_comment"}
        copied.update({"is_reply": False, "root_id": ""})
        if root is not None:
            target = item.get("reply_to_reply_id")
            if target in (None, "", 0, "0"):
                target = root["cid"]
            copied.update({"is_reply": True, "root_id": str(root["cid"]),
                           "reply_id": str(target)})
            reply_user = item.get("reply_to_user")
            target_user = ((reply_user.get("nickname") if type(reply_user) is dict else
                            reply_user if type(reply_user) is str else "")
                           or ((root.get("user") or {}).get("nickname")
                               if str(target) == str(root["cid"]) else "") or "")
            if type(target_user) is str:
                copied["reply_to_user"] = target_user[:200]
        seen.add(cid)
        out.append(copied)
        return True

    def request(root, cursor):
        params = {"device_platform": "webapp", "aid": "6383",
                  "app_name": "aweme", "version_code": "170808",
                  "cursor": str(cursor), "count": str(PAGE_SIZE), "item_type": "0"}
        params.update({"aweme_id": aweme_id} if root is None else
                      {"item_id": aweme_id, "comment_id": str(root["cid"])})
        for attempt in range(3):
            try:
                return run.read(COMMENT_API if root is None else REPLY_API, params)
            except CommentFetchError as error:
                if error.kind != "network" or attempt == 2:
                    raise
                run.check()
                time.sleep(0.2 * (2 ** attempt))

    try:
        run.check()
        if not cookie:
            run.read("https://www.douyin.com/")
        cursor, cursors = "0", set()
        for page in range(pages):
            run.check()
            data = request(None, cursor)
            comments = data.get("comments") or []
            added = False
            for root in comments:
                if append(root):
                    roots.append(root)
                    added = True
                for child in root.get("reply_comment") or []:
                    append(child, root)
            if progress:
                progress(f"已获取 {len(out)} 条评论（含楼中楼预览）", page + 1, pages)
            if not data["has_more"]:
                break
            next_cursor = str(data["cursor"])
            if not added or next_cursor == cursor or next_cursor in cursors:
                note("抖音顶层评论翻页停滞，仅保留部分结果")
                break
            if page + 1 == pages:
                note("已达抖音顶层评论页数限制，当前为部分结果")
                break
            cursors.add(cursor)
            cursor = next_cursor
            time.sleep(0.2)
        for root in roots:
            previews = root.get("reply_comment") or []
            total = int(root.get("reply_comment_total") or 0)
            if (root.get("reply_comment_total") is not None
                    and total <= len({str(item["cid"]) for item in previews})):
                continue
            if not total and not previews:
                continue
            cursor, cursors = "0", set()
            try:
                for page in range(pages):
                    run.check()
                    data = request(root, cursor)
                    comments = data.get("comments") or []
                    added = sum(append(child, root) for child in comments)
                    if progress:
                        progress(f"已获取 {len(out)} 条评论（含楼中楼）", page + 1, pages)
                    if not data["has_more"]:
                        actual = sum(item.get("is_reply") and item.get("root_id") == str(root["cid"])
                                     for item in out)
                        if total > actual:
                            note("抖音楼中楼返回内容少于平台标记数量，仅保留部分结果")
                        break
                    next_cursor = str(data["cursor"])
                    if (not comments or page > 0 and not added
                            or next_cursor == cursor or next_cursor in cursors):
                        note("抖音楼中楼翻页停滞，仅保留部分结果")
                        break
                    if page + 1 == pages:
                        note("已达抖音楼中楼页数限制，当前为部分结果")
                        break
                    cursors.add(cursor)
                    cursor = next_cursor
                    time.sleep(0.2)
            except CommentFetchError as error:
                if error.kind in ("cancelled", "limit", "auth"):
                    raise
                note(f"{error}，楼中楼仅保留部分结果")
    except CommentFetchError as error:
        if error.kind == "cancelled":
            out.cancelled = True
            if progress:
                progress("已停止抖音评论抓取，保留已获取结果", len(roots), pages)
        elif out:
            note(f"{error}，仅保留部分结果")
        else:
            raise
    finally:
        session.close()
    # The preview and fetched pages may interleave roots; put each reply after
    # its root without changing the source order within either group.
    grouped = {}
    for item in out:
        if item.get("is_reply"):
            grouped.setdefault(item["root_id"], []).append(item)
    ordered = []
    users = {str(item["cid"]): (item.get("user") or {}).get("nickname")
             for item in out}
    for item in out:
        if item.get("is_reply") and not item.get("reply_to_user"):
            target_user = users.get(item["reply_id"])
            if target_user:
                item["reply_to_user"] = target_user
        if not item.get("is_reply"):
            ordered.append(item)
            ordered.extend(grouped.get(str(item["cid"]), []))
    out[:] = ordered
    return out


def fetch_author_videos(sec_uid: str, limit: int = 3) -> list:
    """作者主页最新视频 → [(aweme_id, desc), ...]。

    HTTP 直调 post 接口常被 Argus 风控拦截 → 回退 Playwright（Cookie 优先游客兜底）。
    """
    # ---- 尝试1：HTTP 直调 ----
    try:
        from auth import get_cookie
        cookie = get_cookie("douyin") or ""
        s = _sess(cookie)
        if not cookie:
            try:
                s.get("https://www.douyin.com/", timeout=15)
            except Exception:
                pass
        params = {
            "device_platform": "webapp", "aid": "6383", "sec_user_id": sec_uid,
            "max_cursor": "0", "locate_query": "false", "show_live_replay_strategy": "1",
            "need_time_list": "1", "time_list_query": "0", "whale_cut_token": "",
            "cut_version": "1", "count": str(limit),
        }
        query = "&".join(f"{k}={v}" for k, v in params.items())
        a_bogus = _douyin_abogus(query, UA_PC)
        r = s.get(f"https://www.douyin.com/aweme/v1/web/aweme/post/?{query}&a_bogus={a_bogus}",
                  timeout=15)
        d = r.json()
        if d.get("status_code") == 0:
            vids = [(str(aw.get("aweme_id")), (aw.get("desc") or "")[:25])
                    for aw in (d.get("aweme_list") or [])][:limit]
            if vids:
                return vids
    except Exception:
        pass

    # ---- 尝试2：Playwright ----
    try:
        from platforms.douyin import DouyinParser
        infos = DouyinParser().fetch_user_posts(
            f"https://www.douyin.com/user/{sec_uid}", limit)
        return [(i.video_id, (i.title or "")[:25]) for i in infos if i.video_id][:limit]
    except Exception:
        return []


def parse_input(text: str) -> tuple[str, str]:
    """解析输入 → (kind, id)。kind: aweme / sec_uid / ''。

    支持：视频链接 / note 链接 / modal_id / 纯 aweme_id / 主页链接 / sec_uid= / 纯 sec_uid
    """
    s = (text or "").strip()
    if not s:
        return "", ""
    m = re.search(r"(?:video/|note/|modal_id=|aweme_id=)(\d{15,})", s) or \
        re.search(r"/(\d{15,})/?$", s)
    if m:
        return "aweme", m.group(1)
    if s.isdigit() and len(s) >= 15:
        return "aweme", s
    m = re.search(r"sec_uid=([A-Za-z0-9_-]{20,})", s)
    if m:
        return "sec_uid", m.group(1)
    m = re.search(r"douyin\.com/user/([A-Za-z0-9_-]{20,})", s)
    if m:
        return "sec_uid", m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", s):
        return "sec_uid", s
    return "", ""


# ==================== 字段提取 ====================

def image_urls(comment: dict) -> list:
    """一条评论里的所有图片地址（清晰度优先：origin > download > medium > crop > thumb）。

    每张图的 url_list 是同一图片的多个镜像，只取首个，避免重复下载。
    """
    urls = []
    for img in comment.get("image_list") or []:
        for key in ("origin_url", "download_url", "medium_url", "crop_url", "thumb_url"):
            obj = img.get(key)
            if isinstance(obj, dict):
                ul = obj.get("url_list") or []
                if ul and ul[0] not in urls:
                    urls.append(ul[0])
                break
    return urls


def avatar_url(comment: dict) -> str:
    u = comment.get("user") or {}
    for key in ("avatar_medium", "avatar_thumb", "avatar_larger"):
        obj = u.get(key) or {}
        ul = obj.get("url_list") or []
        if ul:
            return ul[0]
    return ""


def comment_text(c: dict) -> str:
    text = c.get("text") or ""
    if c.get("is_reply"):
        target = c.get("reply_to_user")
        prefix = (f"回复 @{target}：" if target else
                  f"楼中楼（回复评论 {c['reply_id']}）：" if c.get("reply_id") else "楼中楼：")
        return prefix + text
    return text


def comment_user(c: dict) -> str:
    return (c.get("user") or {}).get("nickname") or "?"


def comment_author_ids(c: dict) -> set[str]:
    """评论作者的抖音身份集合（sec_uid / uid）；用于精确识别账号本人评论。"""
    user = c.get("user") or {}
    values = {str(user.get("sec_uid") or "").strip(),
              str(user.get("uid") or "").strip()}
    return {value for value in values if value}


def comment_likes(c: dict) -> int:
    try:
        return int(c.get("digg_count") or 0)
    except (TypeError, ValueError):
        return 0


def comment_time(c: dict) -> str:
    ts = c.get("create_time")
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError):
        return ""


def comment_ts(c: dict) -> int:
    try:
        return int(c.get("create_time") or 0)
    except (TypeError, ValueError):
        return 0


def comment_extra(c: dict) -> str:
    parts = [x for x in (comment_time(c), c.get("ip_label") or "") if x]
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


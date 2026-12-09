"""Bilibili own-video comments adapter (L4), fixed HTTP only.

Capabilities: own archives/sp candidates (100/page, bounded by L3); public view
ownership/state validation; one PNG upload; root picture comment; pin + readback.
Auth: one immutable manager snapshot, leased for each request. No browser or
anonymous fallback; risk controls stop the batch. Readback uses the same account
and therefore does NOT certify visibility to other users. Never replaces a pin.
"""
from __future__ import annotations

import json
import math
import re
from urllib.parse import urlsplit, urlunsplit

from .bili_comment_http import CommentTransport, UploadHTTPError


class CommentError(ValueError):
    def __init__(self, message, *, kind="ParseChanged", uncertain=False):
        super().__init__(message)
        self.kind, self.uncertain = kind, uncertain


def number(value, *, zero=False):
    if type(value) is str and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not ((0 if zero else 1) <= value < 2**63):
        raise CommentError("平台返回的编号无效，请停止并核对")
    return value


def text(value, maximum):
    if (type(value) is not str or len(value) > maximum
            or any((ord(c) < 32 and c not in "\n\t") or 127 <= ord(c) <= 159
                   or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise CommentError("文字格式或长度无效")
    return value


def image_url(value):
    try:
        if type(value) is not str or len(value) > 2048 or any(ord(c) <= 32 for c in value):
            raise ValueError
        if value.startswith("//"):
            value = "https:" + value
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme not in {"http", "https"} or parts.username or parts.password
                or parts.port is not None or parts.query or parts.fragment
                or not any(host.endswith("." + suffix) for suffix in ("hdslb.com", "biliimg.com"))
                or not parts.path.startswith("/bfs/") or "\\" in value
                or ".." in parts.path.split("/")):
            raise ValueError
        return urlunsplit(("https", host, parts.path, "", ""))
    except Exception:
        raise CommentError("平台返回的评论图片地址无效") from None


def picture(value):
    if type(value) is not dict:
        raise CommentError("评论图片响应结构已变化")
    result = {"img_src": image_url(value.get("img_src")),
              "img_width": number(value.get("img_width")),
              "img_height": number(value.get("img_height"))}
    size = value.get("img_size")
    if (type(size) not in (int, float) or not math.isfinite(size) or not 0 < size <= 4096
            or max(result["img_width"], result["img_height"]) > 8192
            or result["img_width"] * result["img_height"] > 16_000_000):
        raise CommentError("评论图片尺寸或大小无效")
    result["img_size"] = size
    return result


def credentials(snapshot):
    value = snapshot.value
    if not snapshot.enabled or not value:
        raise CommentError("需要登录", kind="AuthRequired")
    if type(value) is not str or len(value) > 16384 or any(ord(c) < 32 or ord(c) > 126 for c in value):
        raise CommentError("登录状态不可用", kind="AuthRequired")
    fields = {}
    for part in value.split(";"):
        key, sep, val = part.strip().partition("=")
        if not key:
            continue
        if not sep or key in fields:
            raise CommentError("登录状态不可用", kind="AuthRequired")
        fields[key] = val
    csrf = fields.get("bili_jct", "")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", csrf) or not fields.get("SESSDATA"):
        raise CommentError("登录状态不完整，无法发送评论", kind="AuthRequired")
    return value, csrf


class CommentAdapter:
    def __init__(self, snapshot, check, *, transport=None):
        credentials(snapshot)
        self._snapshot, self._check = snapshot, check
        self._transport = transport or CommentTransport(check)

    def close(self):
        self._transport.close()
        self._snapshot = None

    def _request(self, operation, *, params=None, data=None, image=None, empty=False):
        import auth
        write = operation in {"image", "send", "pin"}
        dispatched = False
        try:
            self._check()
            with auth.cookie_identity_lease("bilibili", self._snapshot) as current:
                value, csrf = credentials(current)
                payload = {**data, "csrf": csrf} if write else None
                dispatched = True
                response = self._transport.request(operation, credential=value,
                    params=params, data=payload, image=image)
                if response.status_code == 429:
                    raise CommentError("请求过于频繁，已停止本批任务", kind="RateLimited", uncertain=write)
                if response.status_code != 200:
                    raise CommentError("评论连接未成功，请核对平台页面", kind="NetworkError", uncertain=write)
                try:
                    envelope = response.json()
                    if type(envelope) is not dict or type(envelope.get("code")) is not int:
                        raise ValueError
                except Exception:
                    raise CommentError("评论响应结构已变化，请核对平台页面", uncertain=write) from None
                code = envelope["code"]
                if code:
                    kind = ("AuthRequired" if code in {-101, -111, -4001} else
                            "RateLimited" if code in {-412, -509, 12015, 12020} else
                            "Blocked" if code in {-403, 12002, 12009, 12029, 12051} else
                            "NotFound" if code in {-404, 12006} else "Rejected")
                    hint = {"AuthRequired": "登录已失效，本批任务已停止",
                            "RateLimited": "请求过于频繁，本批任务已停止",
                            "Blocked": "平台拒绝此操作，请到平台核对；不会替换已有置顶",
                            "NotFound": "作品或评论不存在"}.get(kind, "平台未接受此操作，请核对操作条件")
                    raise CommentError(hint, kind=kind, uncertain=write and code <= -500)
                result = envelope.get("data")
                if not empty and type(result) is not dict:
                    raise CommentError("评论响应缺少必要字段，请核对平台页面", uncertain=write)
                return result
        except CommentError:
            raise
        except UploadHTTPError as error:
            raise CommentError("评论连接未完整完成；未自动重发", kind="NetworkError",
                               uncertain=write and error.uncertain) from None
        except auth.CookieIdentityError:
            raise CommentError("登录身份已变化或不可核实，本批任务已停止", kind="AuthRequired",
                               uncertain=write and dispatched) from None
        except Exception:
            raise CommentError("评论操作未完整完成，请核对平台页面", kind="NetworkError",
                               uncertain=write and dispatched) from None

    def account(self):
        data = self._request("account")
        if data.get("isLogin") is not True:
            raise CommentError("登录已失效", kind="AuthRequired")
        return {"mid": number(data.get("mid")), "name": text(data.get("uname"), 128)}

    def archives(self, page):
        if type(page) is not int or not 1 <= page <= 50:
            raise CommentError("投稿页码超出范围", kind="Input")
        data = self._request("archives", params={"pn": page, "ps": 100})
        rows, paging = data.get("arc_audits"), data.get("page")
        if (type(rows) is not list or len(rows) > 100 or type(paging) is not dict
                or number(paging.get("pn")) != page or number(paging.get("ps")) != 100):
            raise CommentError("投稿列表或分页结构已变化")
        total, result, seen = number(paging.get("count"), zero=True), [], set()
        if len(rows) != min(100, max(0, total - (page - 1) * 100)):
            raise CommentError("投稿数量与分页内容不一致，请重新抓取")
        for row in rows:
            archive = row.get("Archive") if type(row) is dict else None
            if type(archive) is not dict:
                raise CommentError("投稿列表缺少稿件信息")
            aid, bvid = number(archive.get("aid")), archive.get("bvid")
            if aid in seen or type(bvid) is not str or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
                raise CommentError("投稿列表编号重复或无效")
            seen.add(aid)
            result.append({"aid": aid, "bvid": bvid, "title": text(archive.get("title"), 512)})
        return result, total

    def video(self, aid, mid):
        aid, mid = number(aid), number(mid)
        data = self._request("video", params={"aid": aid})
        owner = data.get("owner")
        if type(owner) is not dict or number(data.get("aid")) != aid:
            raise CommentError("稿件详情结构已变化")
        if number(owner.get("mid")) != mid:
            raise CommentError("已跳过：该作品不属于当前账号", kind="NotOwned")
        if type(data.get("state")) is not int or data["state"] != 0:
            raise CommentError("已跳过：该作品尚未公开或不可操作", kind="NotFound")
        return data

    def pinned(self, aid, mid):
        aid, mid = number(aid), number(mid)
        data = self._request("comments", params={"type": 1, "oid": aid, "pn": 1, "ps": 1, "sort": 0})
        upper = data.get("upper")
        if type(upper) is not dict or number(upper.get("mid")) != mid:
            raise CommentError("无法确认当前账号拥有此评论区，已拒绝写入", kind="NotOwned")
        candidates, found = [], False
        if "top" in upper:
            candidates.append(upper["top"])
            found = True
        tops = data.get("top")
        if type(tops) is dict and "upper" in tops:
            candidates.append(tops["upper"])
            found = True
        if not found:
            raise CommentError("置顶状态缺失，已拒绝写入")
        ids = set()
        for row in candidates:
            if row is None:
                ids.add(0)
            elif type(row) is dict:
                ids.add(number(row.get("rpid_str") or row.get("rpid")))
            else:
                raise CommentError("置顶状态结构已变化")
        if len(ids) != 1:
            raise CommentError("置顶状态不一致，已拒绝写入")
        return ids.pop()

    def upload_image(self, image, width, height):
        from .image_safety import image_validate
        meta = image_validate(image, max_bytes=2 * 1024**2, max_pixels=16_000_000,
            max_side=8192, max_frames=1, allowed_formats=("PNG",), check=self._check)
        if (meta.get("width"), meta.get("height")) != (width, height):
            raise CommentError("评论图片尺寸校验失败", kind="Input")
        data = self._request("image", data={"category": "daily", "biz": "new_dyn"}, image=image)
        result = picture({"img_src": data.get("image_url"), "img_width": data.get("image_width"),
                          "img_height": data.get("image_height"), "img_size": data.get("img_size")})
        if (result["img_width"], result["img_height"]) != (width, height):
            raise CommentError("平台返回的图片尺寸不一致，已停止发送")
        return result

    def _owned(self, aid):
        """Direct adapter calls also verify the actual account, not a caller MID."""
        mid = self.account()["mid"]
        self.video(aid, mid)
        return mid, self.pinned(aid, mid)

    def send(self, aid, message, uploaded):
        aid, message = number(aid), text(message, 1000)
        if not message.strip():
            raise CommentError("评论文案不能为空", kind="Input")
        uploaded = picture(uploaded) if uploaded is not None else None
        _, pinned = self._owned(aid)
        if pinned:
            raise CommentError("已跳过：已有置顶评论，未发送或替换", kind="ExistingPin")
        data = {"type": 1, "oid": aid, "message": message, "plat": 1, "root": 0, "parent": 0}
        if uploaded is not None:
            data["pictures"] = json.dumps([uploaded], ensure_ascii=False, separators=(",", ":"))
        result = self._request("send", data=data)
        try:
            return number(result.get("rpid_str") or result.get("rpid"))
        except CommentError:
            raise CommentError("评论可能已发送，但未返回可核实编号；禁止补发", uncertain=True) from None

    def verify_reply(self, aid, rpid, mid, message, uploaded):
        aid, rpid, mid = number(aid), number(rpid), number(mid)
        data = self._request("reply", params={"type": 1, "oid": aid, "root": rpid, "pn": 1, "ps": 1})
        row = data.get("root")
        if type(row) is not dict:
            raise CommentError("评论已发送，但暂未查到；可能审核中，不能补发", kind="Unverified")
        member, content = row.get("member"), row.get("content")
        if (number(row.get("rpid_str") or row.get("rpid")) != rpid or number(row.get("oid")) != aid
                or number(row.get("root"), zero=True) != 0 or number(row.get("parent"), zero=True) != 0
                or type(member) is not dict or number(member.get("mid")) != mid
                or type(content) is not dict or content.get("message") != message):
            raise CommentError("评论回读内容或归属不一致；禁止补发", kind="Unverified")
        # An absent field is compatible with old text-only replies, but a wrong
        # falsey type (e.g. {} or "") is not evidence that the comment has no image.
        images = content.get("pictures", [])
        if type(images) is not list or len(images) != int(uploaded is not None):
            raise CommentError("评论回读图片未核实；禁止补发", kind="Unverified")
        if uploaded is not None:
            actual = picture(images[0])
            if any(actual[key] != uploaded[key] for key in ("img_src", "img_width", "img_height")):
                raise CommentError("评论回读图片不一致；禁止补发", kind="Unverified")
        return True

    def pin(self, aid, rpid):
        aid, rpid = number(aid), number(rpid)
        mid, pinned = self._owned(aid)
        if pinned not in (0, rpid):
            raise CommentError("已有不同置顶评论，未替换", kind="ExistingPin")
        data = self._request("reply", params={"type": 1, "oid": aid, "root": rpid, "pn": 1, "ps": 1})
        row = data.get("root")
        if (type(row) is not dict or number(row.get("rpid_str") or row.get("rpid")) != rpid
                or number(row.get("oid")) != aid or number(row.get("root"), zero=True) != 0
                or number(row.get("parent"), zero=True) != 0 or type(row.get("member")) is not dict
                or number(row["member"].get("mid")) != mid):
            raise CommentError("无法确认该评论属于当前账号和作品，未置顶", kind="Unverified")
        if pinned != rpid:
            # The API has no compare-and-set primitive. A concurrent platform
            # change after the last read cannot be prevented client-side.
            self._request("pin", data={"type": 1, "oid": aid, "rpid": rpid, "action": 1}, empty=True)

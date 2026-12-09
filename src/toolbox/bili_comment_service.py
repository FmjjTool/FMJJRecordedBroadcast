"""Qt-free own-upload comment use cases (L3).

The service owns single-use confirmation plans, selection/account binding,
sequential cooldown, cancellation and durable before-send fencing. The UI never
gets a credential snapshot. Template and publication records have one L5 owner.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import logging
from pathlib import Path
import secrets
import threading
import time

from .bili_comment_api import CommentAdapter, CommentError, credentials, number, text, picture
from .bili_comment_store import CommentStore, CommentStoreError
from .image_safety import image_png, image_raster, ImageSafetyError
from .table_sort_keys import sort_key, sort_records

log = logging.getLogger(__name__)
DEFAULT_MESSAGE = "欢迎各位老师加入数据库群哦~"
MAX_BATCH = 50


@dataclass(frozen=True)
class CommentImage:
    png: bytes = field(repr=False)
    width: int
    height: int
    preview: dict = field(repr=False, compare=False)


@dataclass(frozen=True)
class CommentTemplate:
    message: str = DEFAULT_MESSAGE
    image: CommentImage | None = field(default=None, repr=False)


def _message(value):
    value = text(value, 1000)
    if not value.strip():
        raise CommentError("请填写评论文案（1～1000 字）", kind="Input")
    return value


def _digest(message, image):
    return hashlib.sha256(message.encode("utf-8") + b"\0" +
                          (hashlib.sha256(image.png).digest() if image else b"no-image")).hexdigest()


def prepare_image(source, *, check=None):
    """Pinned read + bounded worker re-encode, never decode compressed input in Qt."""
    try:
        png = image_png(source, max_bytes=8 * 1024**2, max_pixels=16_000_000,
            max_side=8192, max_frames=1, allowed_formats=("PNG", "JPEG", "WEBP"),
            png_bytes=2 * 1024**2, check=check)
        import struct
        width, height = struct.unpack(">II", png[16:24])
        preview = image_raster(png, max_bytes=2 * 1024**2, max_pixels=16_000_000,
            max_side=8192, max_frames=1, side=240, allowed_formats=("PNG",), check=check)
        return CommentImage(png, width, height, preview)
    except ImageSafetyError:
        raise CommentError("图片读取失败：仅支持本地普通 PNG/JPEG/WebP；单帧、8 MB、1600 万像素以内", kind="Input") from None


def template_load():
    document = CommentStore().template()
    if document is None:
        # Existing bundle data mapping includes gui_qt/assets in both editions.
        # This is a static resource path, not a Qt/UI dependency. Never write a
        # default into the user's template merely by opening this window.
        source = Path(__file__).resolve().parents[1] / "gui_qt" / "assets" / "bili_comment_qrcode.png"
        return CommentTemplate(DEFAULT_MESSAGE, prepare_image(source))
    if set(document) != {"schema", "message", "image"}:
        raise CommentStoreError()
    message = _message(document["message"])
    encoded = document["image"]
    if encoded is None:
        return CommentTemplate(message)
    try:
        if type(encoded) is not str or len(encoded) > 3 * 1024**2:
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
    except Exception:
        raise CommentStoreError() from None
    return CommentTemplate(message, prepare_image(data))


def template_save(message, image):
    message = _message(message)
    if image is not None:
        if type(image) is not CommentImage:
            raise CommentError("评论图片无效，请重新选择", kind="Input")
        image = prepare_image(image.png)
    CommentStore().save_template({"schema": 1, "message": message,
        "image": base64.b64encode(image.png).decode("ascii") if image else None})
    return CommentTemplate(message, image)


def display_rows(rows, statuses, query="", column=-1, ascending=True, page=1):
    """Whole loaded catalog sorts BEFORE display pagination (200 rows/page)."""
    keys = {1: "title", 2: "bvid", 3: "status"}
    needle = query.strip().casefold()
    selected = [{**row, "status": statuses.get(row["aid"], "未开始")} for row in rows
                if not needle or needle in (row["title"] + " " + row["bvid"]).casefold()]
    if column in keys:
        selected = sort_records(selected, lambda row: sort_key(row[keys[column]]), ascending)
    count = len(selected)
    pages = max(1, (count + 199) // 200)
    page = min(max(1, int(page)), pages)
    return {"rows": selected[(page - 1) * 200:page * 200], "count": count, "pages": pages, "page": page}


class CommentService:
    def __init__(self):
        self._lock = threading.Lock()
        self._catalog = None
        self._plans = {}

    @staticmethod
    def _snapshot():
        import auth
        try:
            snapshot = auth.cookie_identity_snapshot("bilibili")
            credentials(snapshot)
            return snapshot
        except CommentError:
            raise
        except Exception:
            raise CommentError("登录身份不可安全核实，请检查当前登录状态", kind="AuthRequired") from None

    @staticmethod
    def _cancel_check(cancel):
        if cancel.is_set():
            raise CommentError("已取消；已发送评论和操作记录保留", kind="Cancelled")

    def fetch(self, limit=200, *, cancel=None, progress=None):
        if type(limit) is not int or not 1 <= limit <= 5000:
            raise CommentError("抓取数量须在 1～5000 之间", kind="Input")
        if not self._lock.acquire(blocking=False):
            raise CommentError("已有评论任务在运行", kind="Busy")
        cancel = cancel if cancel is not None else threading.Event()
        self._catalog = None
        self._plans.clear()
        client = None
        try:
            check = lambda: self._cancel_check(cancel)
            snapshot = self._snapshot()
            client = CommentAdapter(snapshot, check)
            account = client.account()
            rows, seen, expected_total = [], set(), None
            for page in range(1, 51):
                check()
                batch, total = client.archives(page)
                if expected_total is not None and total != expected_total:
                    raise CommentError("投稿数量在翻页时变化，请重新抓取以避免漏选")
                expected_total = total
                if any(row["aid"] in seen for row in batch) or not batch and len(rows) < min(total, limit):
                    raise CommentError("投稿分页停滞或重复，请重新抓取")
                seen.update(row["aid"] for row in batch)
                rows.extend(batch[:max(0, limit - len(rows))])
                if progress:
                    progress(len(rows), min(total, limit), "抓取投稿中")
                if len(rows) >= min(total, limit):
                    break
                if len(batch) < 100:
                    raise CommentError("投稿分页不完整，请重新抓取")
            current = self._snapshot()
            if current.token != snapshot.token or current.value != snapshot.value:
                raise CommentError("登录身份已变化，请重新抓取", kind="AuthRequired")
            catalog_id = secrets.token_urlsafe(24)
            self._catalog = {"id": catalog_id, "snapshot": snapshot, "account": account,
                             "rows": {row["aid"]: row for row in rows}}
            return {"id": catalog_id, "account": account, "rows": rows, "total": expected_total}
        finally:
            if client is not None:
                client.close()
            self._lock.release()

    def prepare(self, catalog_id, aids, message, image, interval=8, *, pin_only=False):
        if not self._lock.acquire(blocking=False):
            raise CommentError("已有评论任务在运行", kind="Busy")
        try:
            catalog = self._catalog
            if catalog is None or catalog_id != catalog["id"]:
                raise CommentError("投稿列表已失效，请重新抓取", kind="Input")
            if (type(aids) not in (tuple, list) or not 1 <= len(aids) <= MAX_BATCH
                    or any(type(aid) is not int or aid not in catalog["rows"] for aid in aids)
                    or len(set(aids)) != len(aids)):
                raise CommentError("每批请勾选 1～50 个已抓取作品", kind="Input")
            if type(interval) is not int or not 5 <= interval <= 120 or type(pin_only) is not bool:
                raise CommentError("发送间隔须为 5～120 秒", kind="Input")
            message = _message(message)
            if image is not None:
                if type(image) is not CommentImage:
                    raise CommentError("评论图片无效，请重新选择", kind="Input")
                image = prepare_image(image.png)
            snapshot = self._snapshot()
            if snapshot.token != catalog["snapshot"].token or snapshot.value != catalog["snapshot"].value:
                raise CommentError("账号或登录状态已变化，请重新抓取", kind="AuthRequired")
            token = secrets.token_urlsafe(32)
            self._plans.clear()
            self._plans[token] = {"catalog": catalog, "aids": tuple(aids), "message": message,
                "image": image, "digest": _digest(message, image), "interval": interval,
                "pin_only": pin_only, "expires": time.monotonic() + 300}
            return {"token": token, "account": dict(catalog["account"]), "count": len(aids),
                    "message": message, "image": bool(image), "pin_only": pin_only,
                    "titles": [catalog["rows"][aid]["title"] for aid in aids], "interval": interval}
        finally:
            self._lock.release()

    def discard(self, token):
        if type(token) is str:
            with self._lock:
                self._plans.pop(token, None)

    def run(self, token, *, cancel=None, progress=None):
        if type(token) is not str or not 1 <= len(token) <= 128:
            raise CommentError("确认已失效，请重新勾选并确认", kind="Input")
        if not self._lock.acquire(blocking=False):
            raise CommentError("已有评论任务在运行", kind="Busy")
        client = None
        cancel = cancel if cancel is not None else threading.Event()
        results, stopped = [], False
        try:
            plan = self._plans.pop(token, None)
            if plan is None or time.monotonic() >= plan["expires"]:
                raise CommentError("确认已失效，请重新勾选并确认", kind="Input")
            check = lambda: self._cancel_check(cancel)
            check()
            client = CommentAdapter(plan["catalog"]["snapshot"], check)
            account = client.account()
            if account["mid"] != plan["catalog"]["account"]["mid"]:
                raise CommentError("当前账号与确认账号不一致", kind="AuthRequired")
            uploaded = None
            with CommentStore().session(write=True) as store:
                store.journal()  # Corrupt/unknown state stops BEFORE any external write.
                for index, aid in enumerate(plan["aids"]):
                    try:
                        check()
                        if index and cancel.wait(plan["interval"]):
                            check()
                        result, uploaded = self._one(client, store, account["mid"], aid, plan, uploaded, check)
                    except CommentError as error:
                        result = {"aid": aid, "state": "uncertain" if error.uncertain else "failed",
                                  "message": str(error), "kind": error.kind}
                        results.append(result)
                        if progress:
                            progress(len(results), len(plan["aids"]), result)
                        if error.uncertain or error.kind not in {"NotOwned", "NotFound", "ExistingPin", "Duplicate", "Unverified", "Rejected"}:
                            stopped = True
                            break
                        continue
                    except Exception:
                        results.append({"aid": aid, "state": "failed", "message": str(CommentStoreError()), "kind": "Storage"})
                        if progress:
                            progress(len(results), len(plan["aids"]), results[-1])
                        stopped = True
                        break
                    results.append(result)
                    if progress:
                        progress(len(results), len(plan["aids"]), result)
            log.info("B站投稿评论任务：选择 %d，已核对 %d，取消 %s", len(plan["aids"]), len(results), cancel.is_set())
            return {"results": results, "total": len(plan["aids"]), "cancelled": cancel.is_set(),
                    "stopped": stopped or len(results) < len(plan["aids"])}
        finally:
            if client is not None:
                client.close()
            self._lock.release()

    @staticmethod
    def _one(client, store, mid, aid, plan, uploaded, check):
        client.video(aid, mid)
        pinned = client.pinned(aid, mid)
        record = store.get(mid, aid)
        message, digest = plan["message"], plan["digest"]
        rpid = record["rpid"] if record else 0
        if pinned and pinned != rpid:
            raise CommentError("已跳过：已有不同置顶评论，未发送或替换", kind="ExistingPin")
        if record and record["state"] in {"sending", "uncertain"}:
            raise CommentError("发送结果不明或曾中断，已拦截补发；请到作品评论区核对", kind="Duplicate")
        if record and record["state"] != "failed":
            if not plan["pin_only"]:
                raise CommentError("已有发送记录，未重复发送；可选“仅重试置顶”", kind="Duplicate")
            if record["digest"] != digest:
                raise CommentError("原评论与当前图文不同，禁止补发；恢复原图文后仅重试置顶", kind="Duplicate")
            uploaded = picture(record["picture"]) if record["picture"] is not None else None
        elif plan["pin_only"]:
            raise CommentError("没有可核实的原评论编号，未发送新评论", kind="Duplicate")
        else:
            check()
            if plan["image"] is not None and uploaded is None:
                image = plan["image"]
                uploaded = client.upload_image(image.png, image.width, image.height)
            check()
            # Write the durable fence BEFORE the external side effect. Failure
            # after this point cannot clear the fence or silently republish.
            store.record(mid, aid, digest, "sending", picture=uploaded)
            try:
                rpid = client.send(aid, message, uploaded)
            except CommentError as error:
                store.record(mid, aid, digest, "uncertain" if error.uncertain else "failed", picture=uploaded)
                raise
            except Exception:
                store.record(mid, aid, digest, "uncertain", picture=uploaded)
                raise CommentError("发送结果不明；已拦截补发，请到作品核对", uncertain=True) from None
            store.record(mid, aid, digest, "sent", rpid=rpid, picture=uploaded)
        check()
        try:
            client.verify_reply(aid, rpid, mid, message, uploaded)
            # Recheck ownership and pin immediately before the pin side effect.
            client.video(aid, mid)
            current_pin = client.pinned(aid, mid)
            if current_pin not in (0, rpid):
                raise CommentError("评论已发送，但已有不同置顶；未替换", kind="ExistingPin")
            if current_pin != rpid:
                store.record(mid, aid, digest, "pinning", rpid=rpid, picture=uploaded)
                try:
                    client.pin(aid, rpid)
                except CommentError as error:
                    store.record(mid, aid, digest, "pin_uncertain" if error.uncertain else "pin_failed", rpid=rpid, picture=uploaded)
                    raise CommentError("评论已发送；" + str(error) + "；只能核对或重试置顶，不能重发",
                                       kind=error.kind, uncertain=error.uncertain) from None
            if client.pinned(aid, mid) != rpid:
                raise CommentError("评论已发送；置顶回读未核实，仅可重试置顶", kind="Unverified")
            store.record(mid, aid, digest, "pinned", rpid=rpid, picture=uploaded)
            return {"aid": aid, "state": "pinned", "rpid": rpid,
                    "message": "已完成：当前账号回读已置顶（他人可见性未验证）"}, uploaded
        except CommentError as error:
            # The persisted rpid remains authoritative even when readback fails.
            if not str(error).startswith("评论已发送"):
                raise CommentError("评论已发送；" + str(error) + "；未重发", kind=error.kind,
                                   uncertain=error.uncertain) from None
            raise

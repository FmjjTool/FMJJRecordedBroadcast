"""L3: offline ticket/product share cards; explicit public DTOs, no Qt/network.

Only already acquired fields and identity-checked local archives are used. The
renderer remains the single image implementation; publication never falls back
from its protected no-clobber writer. Receipts survive cancellation and errors.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from toolbox.output_privacy import clean_text

MAX_ITEMS = 30
_LABELS = {"damai": "大麦", "showstart": "秀动", "bilibili_show": "B站会员购",
           "taobao": "淘宝", "douyin": "抖音商城", "bili": "B站小店", "xianyu": "闲鱼"}
_ROOTS = {"damai": "票务演出", "showstart": "票务演出", "bilibili_show": "票务演出",
          "taobao": "淘宝商品", "douyin": "抖音商品", "bili": "B站小店", "xianyu": "闲鱼商品"}
_TICKETS = frozenset(("damai", "showstart", "bilibili_show"))
_URL = re.compile(r"https?://[^\s<>\"'\[\]()]+", re.I)
_LOCAL = re.compile(r"(?:[A-Za-z]:[\\/][^\s]*|\\\\[^\s]+|file:[^\s]+)", re.I)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_NUMERIC = re.compile(r"[0-9]{1,32}\Z")
_BEIJING = timezone(timedelta(hours=8))


class ShareError(ValueError):
    """Fixed, public-safe service failure."""


class ShareCancelled(ShareError):
    def __init__(self):
        super().__init__("已取消分享，已生成图片保留")


@dataclass(frozen=True)
class ShareRequest:
    platform: str
    item: object
    detail: object = None
    shop_name: str = ""


@dataclass(frozen=True)
class ShareDocument:
    platform: str
    item_id: str
    title: str
    sections: tuple
    local_dir: str = ""
    local_files: tuple = ()

    @property
    def source(self):
        return _LABELS[self.platform]


@dataclass
class ShareReceipt:
    requested: int
    completed: int = 0
    paths: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cancelled: bool = False
    error: str = ""
    # A native publication can succeed before temporary cleanup fails. Never
    # retry that document automatically or describe its output as absent.
    requires_check: bool = False


def _get(value, key, default=""):
    return value.get(key, default) if type(value) is dict else getattr(value, key, default)


def public_link(value):
    """Retain only known public product/event routes and necessary identity.

    In particular Damai itemId is not lost to the generic Web response filter.
    Arbitrary paths, userinfo, ports, signatures and tracking are never copied.
    This routine performs no requests or short-link expansion.
    """
    if type(value) is not str or len(value) > 4096:
        return ""
    try:
        u = urlsplit(value)
        if (u.scheme not in ("http", "https") or u.username or u.password
                or u.port is not None or not u.hostname):
            return ""
        host = u.hostname.lower()
        query = parse_qs(u.query, max_num_fields=64)
        routes = {
            ("m.damai.cn", "/damai/detail/item.html"): ("itemId",),
            ("detail.damai.cn", "/item.htm"): ("id",),
            ("show.bilibili.com", "/platform/detail.html"): ("id",),
            ("item.taobao.com", "/item.htm"): ("id",),
            ("detail.tmall.com", "/item.htm"): ("id",),
            ("www.goofish.com", "/item"): ("id",),
            ("goofish.com", "/item"): ("id",),
            ("haohuo.jinritemai.com", "/views/product/item2"): ("id",),
            ("haohuo.jinritemai.com", "/views/product/detail"): ("id",),
            ("mall.bilibili.com", "/detail.html"): ("itemsId",),
        }
        keys = routes.get((host, u.path))
        if keys:
            kept = []
            for key in keys:
                values = query.get(key, [])
                if len(values) != 1 or not _NUMERIC.fullmatch(values[0]):
                    return ""
                kept.append((key, values[0]))
            return urlunsplit(("https", host, u.path, urlencode(kept), ""))
        if host in ("www.showstart.com", "m.showstart.com") and re.fullmatch(r"/event/[0-9]{1,32}/?", u.path):
            return urlunsplit(("https", host, u.path, "", ""))
        if host in ("b23.tv", "v.douyin.com") and re.fullmatch(r"/[A-Za-z0-9_-]{1,64}/?", u.path):
            return urlunsplit(("https", host, u.path, "", ""))
    except (ValueError, UnicodeError):
        pass
    return ""


def clean_share_text(value):
    """Public field text; preserve only producer-specific public URLs.

    Generic filtering still inspects the whole field for disguised secrets.
    Machine paths and unrecognized URLs are never displayed in share cards.
    """
    if type(value) is not str or len(value) > 32768:
        raise ShareError("分享资料字段过长或格式无效，请减少内容")
    inspected = clean_text(value)
    if inspected == "[已隐藏敏感信息]":
        return inspected
    parts, previous = [], 0
    for match in _URL.finditer(value):
        parts.append(clean_text(value[previous:match.start()]))
        parts.append(public_link(match.group()) or "[链接已省略]")
        previous = match.end()
    parts.append(clean_text(value[previous:]))
    # Do not reconstruct disguised schemes/authorities stripped by clean_text.
    if any(ord(char) < 32 and char not in "\n\r\t" for char in value):
        return inspected
    return _LOCAL.sub("[本地路径已隐藏]", "".join(parts))


class _Fields:
    def __init__(self, check):
        self.check = check or (lambda: None)
        self.bytes = self.rows = 0
        self.sections = []

    def text(self, value):
        self.check()
        if value is None:
            value = ""
        if type(value) in (int, float):
            if (type(value) is int and value.bit_length() > 128
                    or type(value) is float and not math.isfinite(value)):
                raise ShareError("分享资料数值无效")
            value = str(value)
        if type(value) is not str or len(value) > 32768:
            raise ShareError("分享资料字段过长或格式无效，请减少内容")
        self.bytes += len(value.encode("utf-8"))
        if self.bytes > 512 * 1024:
            raise ShareError("单品分享文字超过限制，请减少内容")
        return clean_share_text(value)

    def sequence(self, value, limit=300):
        self.check()
        if value in (None, ""):
            return ()
        if type(value) not in (tuple, list) or len(value) > limit:
            raise ShareError("分享资料列表过长或格式无效")
        return value

    def add(self, heading, values):
        rows = []
        for value in values:
            text = self.text(value)
            if text:
                rows.append(text)
        if rows:
            self.rows += len(rows)
            if self.rows > 1000:
                raise ShareError("单品分享资料超过 1000 行，请减少内容")
            self.sections.append((heading, tuple(rows)))


def _local_hints(value, directory, files):
    raw = _get(value, directory, "") or ""
    if type(raw) is not str or len(raw) > 16000:
        raise ShareError("本地图片位置格式无效")
    found = []
    for name in files:
        rows = _get(value, name, ()) or ()
        if type(rows) is str:
            rows = (rows,)
        if type(rows) not in (tuple, list) or len(rows) > 300:
            raise ShareError("本地图片列表格式无效")
        for path in rows[:3]:
            if type(path) is not str or len(path) > 16000:
                raise ShareError("本地图片位置格式无效")
            found.append(path)
    return raw, tuple(found[:3])


def make_document(request, *, check=None):
    """Explicit whitelist mapping; never calls to_dict(), extra or network."""
    if type(request) is not ShareRequest or request.platform not in _LABELS:
        raise ShareError("分享来源无效，请重新选择商品或演出")
    p, item, detail = request.platform, request.item, request.detail
    f = _Fields(check)
    key = _get(item, "event_id" if p in _TICKETS else "product_id" if p == "douyin" else "item_id")
    if type(key) is not str or not _ID.fullmatch(key):
        raise ShareError("商品或演出标识无效，请重新解析")
    if p in _TICKETS:
        if _get(item, "platform") != p or (detail is not None and type(detail) is not dict):
            raise ShareError("演出资料与来源不匹配，请重新解析")
        def value(attr, label):
            return detail.get(label) or _get(item, attr) if detail else _get(item, attr)
        title = f.text(value("title", "标题")) or "未命名演出"
        f.add("演出信息", (f"{label}：{f.text(value(attr, label))}" for attr, label in (
            ("subtitle", "副标题"), ("artists", "艺人"), ("city", "城市"),
            ("venue", "场馆"), ("address", "地址"), ("show_time", "时间"),
            ("show_duration", "演出时长"), ("sale_start", "开售时间"),
            ("price_range", "票价"), ("status", "状态"), ("merchant", "主办方"),
            ("category", "分类")) if value(attr, label) not in (None, "")))
        f.add("演出介绍", (value("description_text", "演出介绍"),))
        f.add("退票政策", (value("refund_policy", "退票政策"),))
        for notice in f.sequence(value("notice_items", "购票须知")):
            if type(notice) is dict:
                f.add("购票须知", (f.text(notice.get("标题", "")) + "\n" + f.text(notice.get("内容", "")),))
            else:
                f.add("购票须知", (notice,))
        f.add("常见问题", f.sequence(value("faqs", "常见问题")))
        f.add("标签", f.sequence(value("tags", "标签")))
        for guest in f.sequence(value("guests_detail", "嘉宾明细")):
            if type(guest) is not dict:
                raise ShareError("嘉宾资料格式无效")
            f.add("嘉宾", ("\n".join(f.text(guest.get(k, "")) for k in ("名字", "标签", "简介")),))
        sessions = f.sequence(value("sessions", "场次明细"))
        for s in sessions:
            name, start = _get(s, "name", _get(s, "场次")), _get(s, "start_time", _get(s, "开始时间"))
            rows = [f.text(name) + " " + f.text(start)]
            for t in f.sequence(_get(s, "tickets", _get(s, "票档", ()))):
                rows.append(" | ".join(f.text(_get(t, attr, _get(t, label)))
                                       for attr, label in (("name", "名称"), ("price", "价格"),
                                                           ("status", "状态"), ("desc", "说明"))))
            f.add("场次与票档", rows)
        hints = detail if detail and detail.get("本地图片目录") else item
        directory, files = _local_hints(hints, "本地图片目录" if hints is detail else "image_dir",
                                      ("本地封面", "本地海报") if hints is detail else ("local_cover", "local_poster"))
        link = public_link(value("url", "链接"))
    else:
        if detail is not None:
            if _get(detail, "item_id") != key:
                raise ShareError("商品详情与当前商品不匹配，请重新解析")
            data = detail
        else:
            data = item
        title = f.text(_get(data, "title") or _get(item, "title")) or "未命名商品"
        if p == "taobao":
            for attr, label in (("price", "价格"), ("sales", "销量"), ("reserve_price", "原价"),
                                ("coupon", "优惠券"), ("shop_name", "店铺"),
                                ("delivery", "物流"), ("shop_scores", "店铺评分")):
                val = _get(data, attr) or _get(item, attr)
                if val not in (None, ""):
                    f.add(label, (val,))
            for sku in f.sequence(_get(data, "skus", ())):
                f.add("选购规格", (" | ".join(f.text(_get(sku, k)) for k in ("names", "price", "quantity")),))
            for group in f.sequence(_get(data, "sku_props", ())):
                f.add("规格参数", (f.text(_get(group, "name")) + "：" + " / ".join(
                    f.text(_get(v, "name")) for v in f.sequence(_get(group, "values", ()))),))
            for param in f.sequence(_get(data, "params", ())):
                if type(param) not in (list, tuple) or len(param) != 2:
                    raise ShareError("商品参数格式无效")
                f.add("商品参数", (f.text(param[0]) + "：" + f.text(param[1]),))
            desc = _get(data, "desc_text", ())
            f.add("商品描述", (desc,) if type(desc) is str else f.sequence(desc))
            directory, files = _local_hints(data, "image_dir", ("local_main",))
            link = public_link(_get(data, "url") or _get(item, "url"))
        elif p in ("douyin", "bili"):
            f.add("价格", (_get(data, "price_text"),))
            if p == "douyin":
                f.add("销量", (_get(data, "sales"),))
            else:
                f.add("副标题", (_get(data, "sub_title"),))
                f.add("状态", ("已售罄" if _get(data, "sell_out", False) else "以商品页面为准",))
                f.add("来源", (_get(data, "source"),))
            directory, files = _local_hints(data, "local_dir", ("image_file",))
            link = public_link(_get(data, "share_url") or _get(data, "card_url") or _get(data, "detail_url"))
        else:
            for attr, label in (("price", "价格"), ("sales", "销量"), ("seller", "卖家"),
                                ("location", "地区"), ("status", "状态"), ("description", "商品描述")):
                f.add(label, (_get(data, attr),))
            directory, files = _local_hints(data, "local_dir", ("local_images",))
            link = public_link(_get(data, "url"))
        if request.shop_name and not _get(data, "shop_name"):
            f.add("店铺", (request.shop_name,))
    if link:
        f.add("公开链接", (link,))
    return ShareDocument(p, key, title, tuple(f.sections), directory, files)


class _Batch:
    def __init__(self, check):
        from toolbox.image_render import SharePngBudget
        self.budget = SharePngBudget(check=check, seconds=120)
        self.scanned = self.input_bytes = self.text_bytes = self.canvas_pixels = 0
        self.decode_pixels = 320_000_000

    def check(self):
        self.budget.check()

    def scan(self):
        self.check()
        self.scanned += 1
        if self.scanned > 4096:
            raise ShareError("本批分享目录扫描超过限制，请减少数量")

    def source(self, size):
        self.check()
        self.input_bytes += size
        if self.input_bytes > 64 * 1024 * 1024:
            raise ShareError("本批本地图片与资料读取超过 64 MiB，请减少数量")


def _read_json(path, batch):
    from toolbox.image_safety import read_image_bytes
    data = read_image_bytes(path, max_bytes=512 * 1024, check=batch.check)
    batch.source(len(data))
    try:
        result = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return result if type(result) is dict else None


def _within(path, root):
    text = os.fspath(path)
    if ".." in text.replace("\\", "/").split("/"):
        raise ShareError("本地图片位置不在允许范围，已拒绝读取")
    candidate = Path(os.path.abspath(text))
    if not candidate.is_relative_to(root):
        raise ShareError("本地图片位置不在允许范围，已拒绝读取")
    return candidate


def _children(root, batch):
    # The caller holds the directory handle. Enumeration supplies hints only;
    # every candidate is reopened through the native guard before any reading.
    with os.scandir(root) as entries:
        rows = []
        for entry in entries:
            batch.scan()
            if not entry.name.startswith("."):
                rows.append(root / entry.name)
    return sorted(rows, key=lambda p: (p.name.casefold(), p.name))


def _archive_candidates(doc, root, batch):
    from toolbox.media_file_guard import locked_directory
    seen = set()
    if doc.local_dir:
        hint = _within(doc.local_dir, root)
        relative = hint.relative_to(root)
        if relative.parts:
            if relative.parts[0].startswith("网页批次_") and len(relative.parts) >= 2:
                hint = root / relative.parts[0] / relative.parts[1]
            else:
                hint = root / relative.parts[0]
            seen.add(hint)
            yield hint
    if doc.platform in _TICKETS:
        return
    for folder in _children(root, batch):
        batch.check()
        if folder.name.startswith(("_", ".")):
            continue
        if folder.name.startswith("网页批次_"):
            try:
                with locked_directory(folder):
                    children = _children(folder, batch)
            except (OSError, ValueError):
                batch.check()
                continue
        else:
            children = (folder,)
        for child in children:
            if child not in seen:
                seen.add(child)
                yield child


def _identity_and_files(doc, folder, batch):
    """Caller pins folder throughout identity validation and image reading."""
    from toolbox.image_safety import ImageSafetyError
    if doc.platform in _TICKETS:
        if not re.fullmatch(r"ticket_[0-9a-f]{32}", folder.name):
            return ()
        try:
            data = _read_json(folder / "event.json", batch)
        except ImageSafetyError:
            return ()
        record = data.get("data") if data else None
        if (not data or data.get("schema") != 1 or data.get("kind") != "ticket_event"
                or type(record) is not dict or str(record.get("演出ID")) != doc.item_id
                or record.get("平台") not in (doc.platform, doc.source)):
            return ()
        assets = data.get("assets")
        if type(assets) is not dict:
            return ()
        names = []
        for group in ("cover", "poster"):
            rows = assets.get(group, [])
            if type(rows) is not list or len(rows) > 80:
                return ()
            for name in rows[:3]:
                if (type(name) is str and name.startswith(folder.name + "/")
                        and re.fullmatch(group + r"_[0-9]{3}\.jpg", name.split("/")[-1])
                        and len(Path(name).parts) == 2):
                    names.append(folder / Path(name).name)
        return tuple(names[:3])
    valid = False
    for path in (folder / "资料" / "归档信息.json", folder / "资料" / "item.json",
                 folder / "item.json", folder / "资料" / f"商品信息_{doc.item_id}.json",
                 folder / f"商品信息_{doc.item_id}.json"):
        batch.check()
        try:
            data = _read_json(path, batch)
        except ImageSafetyError:
            continue
        if not data:
            continue
        if path.name == "归档信息.json":
            valid = (data.get("schema_version") == 1 and data.get("kind") == "shopping_archive"
                     and data.get("item_id") == doc.item_id)
            # A conflicting manifest always wins over legacy filename hints.
            if not valid:
                return ()
        else:
            valid = str(data.get("item_id") or data.get("product_id") or data.get("商品ID") or "") == doc.item_id
        if valid:
            break
    if not valid:
        return ()
    names = []
    for raw in doc.local_files:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = Path(doc.local_dir or folder) / candidate
        candidate = _within(candidate, folder)
        if candidate.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
            names.append(candidate)
    from toolbox.media_file_guard import locked_directory
    for directory in (folder / "图片" / "主图", folder):
        try:
            with locked_directory(directory):
                for path in _children(directory, batch):
                    if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
                        if path not in names:
                            names.append(path)
                        if len(names) >= 3:
                            break
        except FileNotFoundError:
            continue
        if len(names) >= 3:
            break
    return tuple(names[:3])


def _cover(doc, export_root, batch):
    from toolbox.image_safety import ImageSafetyError, image_raster, read_image_bytes
    from toolbox.media_file_guard import locked_directory
    root = export_root / _ROOTS[doc.platform]
    try:
        with locked_directory(root):
            for folder in _archive_candidates(doc, root, batch):
                batch.check()
                try:
                    with locked_directory(folder):
                        paths = _identity_and_files(doc, folder, batch)
                        for path in paths:
                            batch.check()
                            try:
                                data = read_image_bytes(path, max_bytes=20 * 1024 * 1024, check=batch.check)
                                batch.source(len(data))
                                # Charge the *maximum* possible work before decoding;
                                # even failed decodes cannot replenish this batch budget.
                                allowance = min(40_000_000, batch.decode_pixels)
                                if allowance <= 0:
                                    raise ShareError("本批图片解码超过像素预算，请减少数量")
                                batch.decode_pixels -= allowance
                                return image_raster(data, max_bytes=20 * 1024 * 1024,
                                    max_pixels=min(20_000_000, allowance), max_side=32768,
                                    max_frames=128, max_total_pixels=allowance, side=2048,
                                    auto_orient=True, allowed_formats=("JPEG", "PNG", "WEBP", "GIF", "BMP"),
                                    timeout=10, check=batch.check)
                            except ImageSafetyError as exc:
                                batch.check()
                                if exc.reason not in ("input", "size", "format", "dimensions", "frames", "pixels", "decode"):
                                    raise ShareError("图片安全进程不可用，请检查运行环境后重试") from None
                                continue
                        if paths:
                            return None
                except (FileNotFoundError, OSError):
                    continue
    except FileNotFoundError:
        return None
    except ImageSafetyError:
        batch.check()
        return None
    except ShareError:
        raise
    except ValueError:
        batch.check()
        # Protection failures never trigger ordinary file reads or another decoder.
        return None
    return None


def _notify(callback, value):
    if callback is not None:
        try:
            callback(value)
        except Exception:
            pass  # observers cannot turn a published page into a failed save


def export_share_cards(requests, output_dir, *, export_root=None, theme="light",
                       is_cancelled=None, on_progress=None):
    """Offline bounded batch, stopping on uncertain publication; no auto-retry.

    Returned paths are verified publication receipts, including partial pages.
    ``export_root`` is the configured archive root (injectable for isolation),
    never a credential or arbitrary per-item path supplied by an input record.
    """
    if type(requests) not in (tuple, list) or not 0 < len(requests) <= MAX_ITEMS:
        raise ShareError("每次请选择 1–30 件商品或演出分享")
    if theme not in ("light", "dark"):
        raise ShareError("分享图主题无效")
    from toolbox import image_render as render
    from toolbox.media_file_guard import locked_directory
    def checkpoint():
        if is_cancelled is not None and is_cancelled():
            raise ShareCancelled()
    batch = _Batch(checkpoint)
    receipt = ShareReceipt(len(requests))
    try:
        documents, seen = [], set()
        for request in requests:
            batch.check()
            doc = make_document(request, check=batch.check)
            identity = (doc.platform, doc.item_id)
            if identity in seen:
                continue
            seen.add(identity)
            batch.text_bytes += len(doc.title.encode("utf-8")) + sum(
                len(h.encode("utf-8")) + sum(len(r.encode("utf-8")) for r in rows) for h, rows in doc.sections)
            if batch.text_bytes > 1024 * 1024:
                raise ShareError("本批分享文字超过 1 MiB，请减少数量")
            documents.append(doc)
        receipt.requested = len(documents)
        if export_root is None:
            from toolbox.config_manager import get_export_dir_readonly
            export_root = get_export_dir_readonly()
        export_root = Path(os.path.abspath(os.fspath(export_root)))
        target = Path(os.path.abspath(os.fspath(output_dir)))
        with locked_directory(target, create=True) as directory:
            stamp = datetime.now(_BEIJING).strftime("%Y%m%d_%H%M%S")
            for index, doc in enumerate(documents):
                batch.check()
                _notify(on_progress, {"completed": index, "total": len(documents),
                    "message": f"生成分享图 {index + 1}/{len(documents)}", "pages": len(receipt.paths)})
                pages = render.plan_share_card(doc.title, doc.sections, check=batch.check)
                pixels = sum(render.WIDTH * (render.HEADER_H + render.FOOTER_H + render.SHARE_CODES_H
                    + 2 * render.MARGIN + (480 if i == 0 else 0) + sum(b[2] + 16 for b in blocks))
                    for i, blocks in enumerate(pages))
                batch.canvas_pixels += pixels
                if batch.canvas_pixels > 128_000_000:
                    raise ShareError("本批分享画布超过像素限制，请减少数量")
                cover = _cover(doc, export_root, batch)
                if cover is None:
                    receipt.warnings.append(f"第 {index + 1} 件无可用本地主图，使用占位")
                stem = f"分享_{render.safe_filename_part(doc.title, 44)}_{stamp}_{index + 1:02d}"
                paths = None
                for version in range(1, 101):
                    batch.check()
                    suffix = "" if version == 1 else f"_{version}"
                    candidates = [target / f"{stem}{suffix}_{page + 1:02d}.png" for page in range(len(pages))]
                    if all(not directory.check(path.name, missing_ok=True) for path in candidates):
                        paths = candidates
                        break
                if paths is None:
                    raise ShareError("同名分享图过多，请选择其他目录")
                publishing = True
                try:
                    render.render_share_card(doc.title, doc.source + " · 已取得的资料", doc.sections, paths,
                        source=doc.source, theme=theme, cover=cover, write_budget=batch.budget,
                        on_page=receipt.paths.append)
                    publishing = False
                finally:
                    if publishing:
                        receipt.requires_check = True
                receipt.completed += 1
                _notify(on_progress, {"completed": receipt.completed, "total": len(documents),
                    "message": f"已生成 {receipt.completed}/{len(documents)} 件 · {len(receipt.paths)} 张",
                    "pages": len(receipt.paths)})
    except ShareCancelled:
        receipt.cancelled = True
    except (ShareError, render.ShareRenderError) as exc:
        receipt.error = str(exc)
    except Exception:
        receipt.error = "分享图未能安全生成，请检查本地目录与运行环境后重试"
    return receipt

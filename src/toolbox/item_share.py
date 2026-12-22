"""L3: offline ticket/product share cards; explicit public DTOs, no Qt/network.

Only already acquired fields and identity-checked local archives are used. The
renderer remains the single image implementation; publication never falls back
from its protected no-clobber writer. Receipts survive cancellation and errors.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import re
from toolbox.share_text import ShareError, clean_share_text, public_link

MAX_ITEMS = 30
_LABELS = {"damai": "大麦", "showstart": "秀动", "bilibili_show": "B站会员购",
           "taobao": "淘宝", "douyin": "抖音商城", "bili": "B站小店", "xianyu": "闲鱼"}
_CATEGORIES = {"damai": "tickets", "showstart": "tickets", "bilibili_show": "tickets",
               "taobao": "taobao_shop", "douyin": "douyin_shop", "bili": "bili_shop", "xianyu": "xianyu_shop"}
_TICKETS = frozenset(("damai", "showstart", "bilibili_show"))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
_BEIJING = timezone(timedelta(hours=8))

# 仅限制分享摘要，不修改源数据。详情中的场次 ID、按钮和售卖元数据不作为展示字段。
_GUEST_MAX = 10
_SESSION_MAX = 5
_TIER_MAX = 8
_SALE_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[./年-]\s*(\d{1,2})\s*[./月-]\s*(\d{1,2})(?!\d)日?")
_SALE_STATES = {"已结束", "已下架", "已售罄", "售罄", "售票中", "预售中", "未开售", "即将开售",
                "在售", "可售", "可购", "不可购", "暂停销售", "缺货", "已取消", "延期"}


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


def _first_public_link(*values):
    for value in values:
        link = public_link(value)
        if link:
            return link
    return ""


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
        cleaned = clean_share_text(value)
        self.bytes += len(value.encode("utf-8"))
        if self.bytes > 512 * 1024:
            raise ShareError("单品分享文字超过限制，请减少内容")
        return cleaned

    def short(self, value, limit=80):
        text = " ".join(self.text(value).split())
        return text if len(text) <= limit else text[:limit].rstrip() + "…"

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


def _request_identity(request):
    if (type(request) is not ShareRequest or type(request.platform) is not str
            or request.platform not in _LABELS):
        raise ShareError("分享来源无效，请重新选择商品或演出")
    p, item, detail = request.platform, request.item, request.detail
    key = _get(item, "event_id" if p in _TICKETS else "product_id" if p == "douyin" else "item_id")
    if type(key) is not str or not _ID.fullmatch(key):
        raise ShareError("商品或演出标识无效，请重新解析")
    if p in _TICKETS:
        from tickets import ShowEvent
        if (type(item) is not ShowEvent or item.platform != p
                or detail is not None and (type(detail) is not ShowEvent
                    or detail.platform != p or detail.event_id != key)):
            raise ShareError("演出资料与来源不匹配，请重新解析")
    elif detail is not None and _get(detail, "item_id") != key:
        raise ShareError("商品详情与当前商品不匹配，请重新解析")
    return p, key


def prepare_share_requests(requests, *, check=None):
    """Selection dedup, not storage dedup: stable first order, richer snapshots.

    Up to 50 visited search pages of 30 rows may repeat the same item. Bound
    raw rows independently, then apply the 30-item limit to unique identities.
    Never merge fields from different snapshots or mutate source/page records.
    """
    if type(requests) not in (tuple, list) or not 0 < len(requests) <= 1500:
        raise ShareError("所选分享资料数量无效或超过限制，请减少数量")
    selected, quality = {}, {}
    for request in requests:
        if check is not None:
            check()
        identity = _request_identity(request)
        rank = (request.detail is not None,)
        if request.platform == "xianyu":
            row = request.detail if request.detail is not None else request.item
            description = _get(row, "description")
            rank += (_get(row, "image_scope") == "detail",
                     type(description) is str and bool(description),
                     _get(row, "saved") is True)
        if identity not in selected or rank > quality[identity]:
            selected[identity] = request
            quality[identity] = rank
        if len(selected) > MAX_ITEMS:
            raise ShareError("每次最多分享 30 件，请减少勾选数量")
    return tuple(selected.values())


def _ticket_price(text):
    # 仅规范明确的人民币金额；保留「起」、套票等平台原文。
    match = re.fullmatch(r"[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?(?:\s*[-~至–—]\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?)?", text)
    if not match:
        return text
    low, high = match.groups()
    return f"¥{low} – ¥{high}" if high and high != low else f"¥{low}"


def _sale_date(text):
    def iso(match):
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            return match.group()

    # 只统一已有日期的写法。结束日没有年份时，不擅自补上年份。
    text = _SALE_DATE.sub(iso, text)
    text = re.sub(r"(?<=\d)\s*[-~—～]\s*(?=\d{4}-\d\d-\d\d)", " 至 ", text)
    return re.sub(r"(?<=\d{4}-\d\d-\d\d)\s*[-~—～]\s*(\d{1,2})[./月-](\d{1,2})(?!\d)日?",
                  lambda m: f" 至 {m[1]:0>2}-{m[2]:0>2}", text)


def _ticket_sessions(f, sessions, show, hide_sale):
    # 大麦限购列表将 showTime 复制到每场。仅按原文去重，不解析场次日期。
    groups, prices = [], []
    partial = has_caption = False
    for session in f.sequence(sessions):
        name = f.text(_get(session, "name", _get(session, "场次"))).strip()
        start = f.text(_get(session, "start_time", _get(session, "开始时间"))).strip()
        if name == show or re.fullmatch(r"场次\s*\d*|\d{5,}|售票票种", name):
            name = ""
        if start in (show, name):
            start = ""
        caption = "  ".join(filter(None, (name, start)))
        tiers = []
        entries = f.sequence(_get(session, "tickets", _get(session, "票档", ())))
        if len(entries) > _TIER_MAX:
            partial = True
        for t in entries[:_TIER_MAX]:
            label, price, state = (f.short(_get(t, attr, _get(t, key)), 50)
                                   for attr, key in (("name", "名称"), ("price", "价格"), ("status", "状态")))
            amount = _ticket_price(price)
            if _ticket_price(label) == amount:
                label = ""
            if label or amount:
                prices.append(amount)
                sale = state if state in _SALE_STATES and not hide_sale else ""
                row = "  ".join(filter(None, (label, amount, sale)))
                if row not in tiers:
                    tiers.append(row)
        group = "\n".join(filter(None, (caption, "    ·    ".join(tiers))))
        if group and group not in groups:
            if len(groups) == _SESSION_MAX:
                partial = True
                break
            groups.append(group)
            has_caption = has_caption or bool(caption)
    if partial and groups:
        groups.append("仅列部分场次与票档，详见演出页面")
    return groups, prices, partial, has_caption


def _ticket_lineup(f, artists, guests):
    artists = f.short(artists, 1000)
    if artists.startswith(("[{", "{", "['", '["')):
        artists = ""  # 部分来源把结构化 performers 转成了字符串。
    names = re.split(r"[、,，;；]|\s+/\s+", artists)
    for guest in f.sequence(guests):
        if type(guest) is not dict:
            raise ShareError("嘉宾资料格式无效")
        names.append(f.short(guest.get("名字", "")))
    lineup = {}
    for name in names:
        name = name.strip()
        if name:
            key = re.sub(r"\s+", "", name).replace("（", "(").replace("）", ")").casefold()
            lineup.setdefault(key, name)
    if lineup:
        people = "、".join(list(lineup.values())[:_GUEST_MAX])
        f.add("演出阵容", (people + (" 等" if len(lineup) > _GUEST_MAX else ""),))


_NOTICE_FIELDS = (
    ("演出时长", ("演出时长", "活动时长")),
    ("主办方", ("主办方", "主办单位")),
    ("限购规则", ("限购", "购票限制")),
    ("退换规则", ("退票", "退款", "退换", "换票")),
    ("儿童政策", ("儿童", "未成年")),
    ("入场证件", ("证件", "实名")),
    ("携带限制", ("禁带", "禁止携带", "禁止带入")),
    ("入场方式", ("入场", "检票")),
    ("座位安排", ("座位", "选座", "座席")),
    ("取票方式", ("取票", "取纸质票")),
    ("购票提示", ("购票须知", "票务说明")),
)


def _ticket_text(f, raw, *, event_time=False):
    # 时间须知保留平台的空白、纯数字和「待定」等写法，同样过滤链接和联系方式。
    text = f.text(raw).strip()
    if not event_time:
        text = " ".join(text.split())
        if text.isdigit() or text.rstrip("。.") in ("以现场为准", "以实际演出为准", "暂无", "待定", "无", "-"):
            return ""
    if (text.startswith(("[{", "{", "['", '["'))
            or re.search(r"[<>]|https?://|\[(?:已隐藏敏感信息|本地路径已隐藏|链接已省略)\]|"
                         r"联系方式|联系电话|客服热线|微信号|\d{11,}|@\S{1,80}\.", text, re.I)):
        return ""
    return text


def _ticket_excerpt(text, limit):
    if len(text) <= limit:
        return text
    # 优先在完整句后收尾，避免把句中的限制条件截成一句承诺。
    end = max(text.rfind(p, 0, limit) for p in "。！？；") + 1
    return text[:end or limit].rstrip() + "…"


def _ticket_notices(notices, policy, omit):
    # 同类内容在截短前去重。会员购经常把退款详情拼在政策后，又单独下发一次。
    facts = {}
    for label, content in notices:
        if not content or omit(content) or omit(label):
            continue
        for field_name, words in _NOTICE_FIELDS:
            if any(word in label for word in words):
                previous = facts.get(field_name, "")
                if field_name == "退换规则" and content in policy:
                    break
                if not previous or previous in content:
                    facts[field_name] = content
                elif content not in previous and len(previous) < 100:
                    facts[field_name] = previous.rstrip("。；") + "；" + content
                break

    # 大麦 serviceTerm 是混合标签，不能整体归为退款政策，也不能取代详细条款。
    refund = facts.get("退换规则", "")
    if " / " in policy or (len(policy) <= 16 and any(k in policy for k in ("实名", "电子票", "发票"))):
        tags = dict.fromkeys(t.strip() for t in policy.split(" / ") if t.strip())
        facts["票务服务"] = "  ·  ".join(t for t in tags if t not in refund)
    elif policy and policy not in refund:
        policy = policy.replace("支持有条件退款（详见退款说明）；", "支持有条件退款，")
        facts["退换规则"] = policy.rstrip("。；") + "；" + refund if refund else policy
    return facts


def _ticket_overview(f, detail, title, facts):
    def key(text):
        return re.sub(r"[\W_]", "", text).casefold()

    intro = detail("description_text")
    intro = re.sub(r"^(?:演出介绍|演出简介|项目介绍|活动介绍)\s*[:：]?\s*", "", intro)
    intro = intro.removeprefix(title).lstrip(" ：:·—-")
    if not intro or key(intro) in key(title):
        intro = detail("subtitle")
        if key(intro) in key(title) or key(title) in key(intro):
            intro = ""
    overview = [_ticket_excerpt(intro, 110)]
    for label, attr in (("演出类型", "category"), ("演出时长", "show_duration"), ("主办方", "merchant")):
        text = detail(attr) or facts.get(label, "")
        if text and text not in overview[0]:
            overview.append(label + "  " + _ticket_excerpt(text, 64))
    f.add("演出概况", overview)


def _ticket_details(f, value, title, notices, state, hide_sale):
    def omit(text):
        return hide_sale and any(k in text for k in ("正在售票", "售票中", "预售中", "立即购票", "即将开售"))

    def detail(attr):
        text = _ticket_text(f, value(attr))
        return "" if omit(text) else text

    facts = _ticket_notices(notices, detail("refund_policy"), omit)
    _ticket_overview(f, detail, title, facts)
    if state in _SALE_STATES:
        facts["售票状态"] = state
    if not hide_sale:
        facts["开售时间"] = _sale_date(_ticket_text(f, value("sale_start")))

    # 按用途归类，避免售票信息挤掉靠后的限购、退换与入场条件。
    seen = set()

    def rows(labels):
        for label in labels:
            text = facts.get(label, "")
            if text and text not in seen:
                seen.add(text)
                yield label + "  " + _ticket_excerpt(text, 140 if label == "退换规则" else 96)

    f.add("购票须知", rows(("售票状态", "开售时间", "票务服务", "限购规则", "退换规则", "取票方式", "购票提示")))
    f.add("入场须知", rows(("入场方式", "入场证件", "儿童政策", "座位安排", "携带限制")))


def _ticket_sections(f, value):
    """Project a public event snapshot into three lead fields and grouped detail rows."""
    title = f.short(value("title"), 32768) or "未命名演出"
    # 以平台给出的演出时间为准。仅在字段为空时从时间须知补充，不按标题或年份纠正。
    show = f.text(value("show_time")).strip()
    notices = []
    for notice in f.sequence(value("notice_items")):
        if type(notice) is not dict:
            continue
        label = f.short(notice.get("标题", ""), 24)
        is_time = label.removeprefix("基本信息·") in ("演出时间", "活动日期")
        content = _ticket_text(f, notice.get("内容", ""), event_time=is_time)
        if is_time:
            show = show or content
        else:
            notices.append((label, content))
    raw_state = value("status")
    state = f.short(raw_state.get("display_name", "") if type(raw_state) is dict else raw_state)
    hide_sale = state in ("已结束", "已下架", "已取消", "延期", "已售罄", "售罄", "暂停销售")
    groups, prices, partial, has_caption = _ticket_sessions(f, value("sessions"), show, hide_sale)
    city = f.short(value("city"))
    venue, address = f.short(value("venue")), f.short(value("address"))
    if city and city.removesuffix("市") not in title + venue + address:
        venue = " · ".join(filter(None, (city, venue)))
    if not venue:
        venue, address = address or city, ""
    price = _ticket_price(f.short(value("price_range")))
    # 秀动详情的 price_range 仅是首档。只在所列票档均有明确金额时计算范围。
    if prices and (not price or value("platform") == "showstart"):
        if not partial and all(re.fullmatch(r"¥\d+(?:\.\d+)?", p) for p in prices):
            amounts = sorted(set(prices), key=lambda p: (Decimal(p[1:]), p))
            price = amounts[0] if len(amounts) == 1 else f"{amounts[0]} – {amounts[-1]}"
        else:
            price = "见下方票档"
    f.add("演出时间", (show or ("见下方场次" if has_caption else "暂无数据"),))
    f.add("演出地点", (venue or "待确认", address if address != venue else ""))
    f.add("参考票价", (price or "暂无数据",))
    _ticket_lineup(f, value("artists"), value("guests_detail"))
    f.add("场次与票档", groups)
    _ticket_details(f, value, title, notices, state, hide_sale)
    return title


def make_document(request, *, check=None):
    """Explicit whitelist mapping; never calls to_dict(), extra or network."""
    p, key = _request_identity(request)
    item, detail = request.item, request.detail
    f = _Fields(check)
    if p in _TICKETS:
        def value(attr):
            # Domain fields only: to_dict() merges arbitrary platform extras.
            val = getattr(detail, attr) if detail is not None else None
            return val if val not in (None, "", [], ()) else getattr(item, attr)

        title = _ticket_sections(f, value)
        hints = detail if detail is not None and detail.image_dir else item
        directory, files = _local_hints(hints, "image_dir", ("local_cover", "local_poster"))
        link = _first_public_link(detail.url if detail is not None else "", item.url)
    else:
        data = detail if detail is not None else item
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
            link = _first_public_link(_get(data, "url"), _get(item, "url"))
        elif p in ("douyin", "bili"):
            f.add("价格", (_get(data, "price_text"),))
            if p == "douyin":
                f.add("销量", (_get(data, "sales"),))
            else:
                f.add("副标题", (_get(data, "sub_title"),))
                f.add("状态", ("已售罄" if _get(data, "sell_out", False) else "以商品页面为准",))
                f.add("来源", (_get(data, "source"),))
            directory, files = _local_hints(data, "local_dir", ("image_file",))
            link = _first_public_link(_get(data, "share_url"), _get(data, "card_url"),
                                      _get(data, "detail_url"))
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
            if doc.platform in _TICKETS:
                hint = (root / relative.parts[0] / relative.parts[1]
                        if len(relative.parts) >= 2 else root / relative.parts[0])
            elif relative.parts[0].startswith("网页批次_") and len(relative.parts) >= 2:
                hint = root / relative.parts[0] / relative.parts[1]
            elif len(relative.parts) >= 2:
                hint = root / relative.parts[0] / relative.parts[1]
            else:
                hint = root / relative.parts[0]
            seen.add(hint)
            yield hint
    if doc.platform in _TICKETS:
        return
    skip = {"资料", "图片", "导出", "main", "sku", "desc"}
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
            for child in children:
                if child not in seen:
                    seen.add(child)
                    yield child
                yield from _expand_snapshot(child, skip, seen, batch)
        else:
            if folder not in seen:
                seen.add(folder)
                yield folder
            yield from _expand_snapshot(folder, skip, seen, batch)


def _expand_snapshot(folder, skip, seen, batch):
    """产品/场次分组目录下的快照子目录。"""
    from toolbox.media_file_guard import locked_directory
    if folder.name in skip or folder.name.startswith((".", "_")):
        return
    try:
        with locked_directory(folder):
            children = _children(folder, batch)
    except (OSError, ValueError):
        return
    if any(child.name in skip for child in children):
        return
    for child in children:
        if child.name in skip or child.name.startswith((".", "_")):
            continue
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
                parts = Path(name).parts if type(name) is str else ()
                if (len(parts) in (2, 3) and parts[-2] == folder.name
                        and re.fullmatch(group + r"_[0-9]{3}\.jpg", parts[-1])):
                    names.append(folder / parts[-1])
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
    from toolbox.config_manager import export_category_path
    try:
        root = export_category_path(_CATEGORIES[doc.platform], export_root)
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


_FIT_DROP = {
    **{platform: ("演出概况", "场次与票档", "演出阵容", "入场须知", "购票须知") for platform in _TICKETS},
    # 商品：保留价格与公开链接
    "taobao": ("店铺评分", "物流", "商品描述", "商品参数", "规格参数", "选购规格",
               "原价", "销量", "店铺", "优惠券"),
    "douyin": ("销量",),
    "bili": ("来源", "状态", "副标题"),
    "xianyu": ("地区", "卖家", "销量", "状态", "商品描述"),
}
_FIT_CORE = ("演出时间", "演出地点", "参考票价", "场次与票档", "价格", "公开链接")
_FIT_LEVELS = ((70, 6), (50, 4), (40, 3), (32, 2), (24, 1))


def _fit_single_page(doc, render, check, *, has_cover=True):
    """分享图硬性单页：一件商品 / 一场演出只出一张，先丢次要区块再压行。

    票务保留演出信息、场次与票档、公开链接，商品保留价格与公开链接；
    其余按 `_FIT_DROP` 顺序省略。任何输入都只返回单页文档，绝不分页。
    """
    sections = list(doc.sections)
    ticket = doc.platform in _TICKETS

    def page_count(rows):
        try:
            return len(render.plan_share_card(doc.title, rows, check=check, ticket=ticket, has_cover=has_cover))
        except render.ShareRenderError:
            # 超过 16 页等极端输入同样按「放不下」处理，继续压缩而不是报错。
            return 99

    if page_count(sections) <= 1:
        return doc
    for name in _FIT_DROP.get(doc.platform, ()):
        if ticket and name == "场次与票档":
            # 只保留完整的场次，继续精简时也不能恢复已省略的长票档再从中截断。
            for i, (heading, rows) in enumerate(sections):
                if heading != name:
                    continue
                for count in range(min(len(rows), _SESSION_MAX) - 1, -1, -1):
                    sections[i] = (heading, rows[:count] + ("更多票档详见演出页面",))
                    if page_count(sections) == 1:
                        return replace(doc, sections=tuple(sections))
            continue
        trimmed = [(h, rows) for h, rows in sections if h != name]
        if len(trimmed) == len(sections) or not trimmed:
            continue
        sections = trimmed
        if page_count(sections) <= 1:
            return replace(doc, sections=tuple(sections))
    for limit, cap in _FIT_LEVELS:
        compact = [(h, tuple(r[:limit] + ("…" if len(r) > limit else "")
                             for r in rows[:cap])) for h, rows in sections]
        if page_count(compact) <= 1:
            return replace(doc, sections=tuple(compact))
        sections = compact
    # 正常标题下走不到这里；保留最小可读内容，仍只输出一张。
    title = doc.title if len(doc.title) <= 60 else doc.title[:60] + "…"
    core = [(h, rows) for h, rows in sections if h in _FIT_CORE] or sections[:1]
    tiny = [(h, tuple(r[:20] for r in rows[:1])) for h, rows in core[:4]]
    return replace(doc, title=title, sections=tuple(tiny))


def export_share_cards(requests, output_dir, *, export_root=None, theme="light",
                       is_cancelled=None, on_progress=None):
    """Offline bounded batch, stopping on uncertain publication; no auto-retry.

    Returned paths are verified publication receipts, including partial pages.
    ``export_root`` is the configured archive root (injectable for isolation),
    never a credential or arbitrary per-item path supplied by an input record.
    """
    requests = prepare_share_requests(requests)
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
        documents = []
        for request in requests:
            batch.check()
            doc = make_document(request, check=batch.check)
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
                # 分享图一件一张是硬约束：演出与商品都先压成单页再出图。
                ticket = doc.platform in _TICKETS
                cover = _cover(doc, export_root, batch) if ticket else None
                doc = _fit_single_page(doc, render, batch.check, has_cover=cover is not None)
                pages = render.plan_share_card(doc.title, doc.sections, check=batch.check,
                                               ticket=ticket, has_cover=cover is not None)
                pixels = sum(render.WIDTH * render.share_page_height(blocks, i, ticket=ticket)
                             for i, blocks in enumerate(pages))
                batch.canvas_pixels += pixels
                if batch.canvas_pixels > 128_000_000:
                    raise ShareError("本批分享画布超过像素限制，请减少数量")
                if not ticket:
                    cover = _cover(doc, export_root, batch)
                if cover is None:
                    fallback = "使用文字版" if ticket else "使用占位"
                    receipt.warnings.append(f"第 {index + 1} 件无可用本地主图，{fallback}")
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
                    subtitle = doc.source + ("  ·  演出分享" if ticket else " · 已取得的资料")
                    render.render_share_card(doc.title, subtitle, doc.sections, paths, ticket=ticket,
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

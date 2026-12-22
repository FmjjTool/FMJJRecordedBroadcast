"""票务平台解析：大麦 / 秀动 / B站会员购。

数据模型 ShowEvent（演出）+ ShowSession（场次）+ TicketTier（票档）。
- 大麦：mtop API（两步令牌签名，游客可用）——艺人页演出列表 + 演出详情
- 秀动：HTML 解析（游客可用）——艺人页演出列表 + 事件详情（含票种）
- B站会员购：公开 API（游客可用）——关键词搜索 + 项目详情（场次+票档）
"""

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from toolbox import ticket_http as httpx
from toolbox.ticket_http import browser_launch as pw_launch

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

TICKET_PLATFORM_OPTIONS = (
    ("damai", "大麦"),
    ("showstart", "秀动"),
    ("bilibili", "B站会员购"),
)
_TICKET_PLATFORM_LABELS = dict(TICKET_PLATFORM_OPTIONS)
_TICKET_PLATFORM_ALIASES = {
    **{key: key for key, _label in TICKET_PLATFORM_OPTIONS},
    "bilibili_show": "bilibili",
    "bili": "bilibili",
}


def _ticket_id(value):
    value = str(value) if type(value) is int and not isinstance(value, bool) else value
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', value) is None:
        raise ValueError('票务演出或艺人标识无效')
    return value


def ticket_platform_key(value: str) -> str:
    """搜索键 / 演出实体平台键 → 统一的平台键；未知值返回空串。"""
    return _TICKET_PLATFORM_ALIASES.get(str(value or "").strip(), "")


def normalize_ticket_platforms(platforms=None) -> tuple[str, ...]:
    """校验平台白名单；省略时全选，显式空列表不回退到全选。"""
    if platforms is None:
        return tuple(key for key, _label in TICKET_PLATFORM_OPTIONS)
    if not isinstance(platforms, (list, tuple, set, frozenset)):
        raise ValueError("平台选择格式无效，请重新勾选平台")
    selected = set()
    for value in platforms:
        key = ticket_platform_key(value) if isinstance(value, str) else ""
        if not key:
            raise ValueError("平台只支持大麦 / 秀动 / B站会员购")
        selected.add(key)
    if not selected:
        raise ValueError("请至少勾选一个平台")
    return tuple(key for key, _label in TICKET_PLATFORM_OPTIONS if key in selected)


@dataclass
class TicketTier:
    name: str = ""      # 票档名（预售票 / VIP预售票 / 【9.25】180）
    price: str = ""     # 价格
    status: str = ""    # 已售罄/预售中/未开售/售票中
    desc: str = ""      # 附加说明


@dataclass
class ShowSession:
    name: str = ""      # 场次名（10月1日 / 【9.25】）
    start_time: str = ""
    tickets: list = field(default_factory=list)   # TicketTier 列表


@dataclass
class ShowEvent:
    platform: str = ""       # damai / showstart / bilibili_show
    platform_cn: str = ""
    event_id: str = ""
    title: str = ""
    subtitle: str = ""       # 副标题（如 苏州音乐会 → "【深圳】..."）
    artists: str = ""
    city: str = ""
    venue: str = ""
    address: str = ""
    show_time: str = ""
    show_duration: str = ""  # 演出时长
    sale_start: str = ""     # 开售时间
    price_range: str = ""
    status: str = ""
    url: str = ""
    cover: str = ""
    want_count: str = ""
    description_html: str = ""   # 演出介绍（HTML，含宣传图）
    description_text: str = ""   # 纯文本演出介绍
    images: list = field(default_factory=list)            # 宣传图/剧照 URL 列表
    seat_images: list = field(default_factory=list)       # 座位图 URL 列表
    notice_items: list = field(default_factory=list)      # 购票须知列表 [{"标题":..., "内容":...}]
    faqs: list = field(default_factory=list)              # FAQ 列表
    refund_policy: str = ""   # 退票/换票规则
    merchant: str = ""       # 主办方/项目方
    contact: str = ""        # 客服/联系方式
    venue_lat: str = ""      # 场馆经纬度
    venue_lng: str = ""
    category: str = ""       # 演出分类（音乐会/话剧/体育...）
    tags: list = field(default_factory=list)              # 标签
    sessions: list = field(default_factory=list)          # ShowSession 列表
    guests_detail: list = field(default_factory=list)     # 嘉宾明细 [{"名字","头像","简介","标签"}]
    poster: str = ""         # 演出主海报（与封面区分：详情页大海报）
    venue_image: str = ""    # 场馆图
    extra: dict = field(default_factory=dict)             # 平台特有字段
    # 图片下载结果：本地路径
    image_dir: str = ""      # 图片下载目录
    local_cover: list = field(default_factory=list)
    local_poster: list = field(default_factory=list)
    local_images: list = field(default_factory=list)
    local_seat: list = field(default_factory=list)
    local_guests: list = field(default_factory=list)
    local_venue: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "平台": self.platform_cn or self.platform,
            "演出ID": self.event_id,
            "标题": self.title,
            "副标题": self.subtitle,
            "艺人": self.artists,
            "城市": self.city,
            "场馆": self.venue,
            "地址": self.address,
            "经纬度": (f"{self.venue_lat},{self.venue_lng}"
                       if self.venue_lat and self.venue_lng else ""),
            "时间": self.show_time,
            "演出时长": self.show_duration,
            "开售时间": self.sale_start,
            "票价": self.price_range,
            "状态": self.status,
            "想看": self.want_count,
            "分类": self.category,
            "主办方": self.merchant,
            "联系方式": self.contact,
            "退票政策": self.refund_policy,
            "演出介绍": self.description_text,
            "演出介绍HTML": self.description_html,
            "宣传图": self.images,
            "座位图": self.seat_images,
            "购票须知": self.notice_items,
            "常见问题": self.faqs,
            "标签": self.tags,
            "链接": self.url,
            "封面": self.cover,
            "海报": self.poster,
            "场馆图": self.venue_image,
            "嘉宾明细": [{"名字": g.get("名字", ""), "头像": g.get("头像", ""),
                        "简介": g.get("简介", ""), "标签": g.get("标签", ""),
                        **({"艺人海报": g["艺人海报"]} if g.get("艺人海报") else {})}
                       for g in self.guests_detail if g.get("名字")],
            "获取时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        d.update(self.extra)
        if self.sessions:
            d["场次明细"] = [
                {"场次": s.name, "开始时间": s.start_time,
                 "票档": [{"名称": t.name, "价格": t.price, "状态": t.status,
                           "说明": t.desc} for t in s.tickets]}
                for s in self.sessions]
        if self.image_dir:
            d["本地图片目录"] = self.image_dir
            local = {"本地封面": self.local_cover, "本地海报": self.local_poster,
                     "本地宣传图": self.local_images, "本地座位图": self.local_seat,
                     "本地嘉宾头像": self.local_guests, "本地场馆图": self.local_venue}
            d.update({k: v for k, v in local.items() if v})
        return {k: v for k, v in d.items() if v not in ("", [], None)}


# ==================== 大麦（mtop 两步令牌） ====================

_DAMAI_APPKEY = "12574478"


def _damai_mtop(api: str, version: str, payload: dict):
    """大麦 mtop H5 调用：第一步拿 _m_h5_tk 令牌，第二步带签名重试。"""
    s = httpx.Client(headers={"User-Agent": UA, "Referer": "https://m.damai.cn/",
                              "Origin": "https://m.damai.cn"},
                     timeout=25, follow_redirects=True)
    data_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

    def _call():
        t = str(int(time.time() * 1000))
        sign = hashlib.md5(f"&{t}&{_DAMAI_APPKEY}&{data_str}".encode()).hexdigest()
        s.get(f"https://mtop.damai.cn/h5/{api}/{version}/",
              params={"jsv": "2.7.5", "appKey": _DAMAI_APPKEY, "t": t, "sign": sign,
                      "api": api, "v": version, "type": "json", "dataType": "json",
                      "data": data_str})
        tk = ""
        for c in s.cookies.jar:
            if c.name == "_m_h5_tk":
                tk = c.value.split("_")[0]
        if not tk:
            return None
        t2 = str(int(time.time() * 1000))
        sign2 = hashlib.md5(f"{tk}&{t2}&{_DAMAI_APPKEY}&{data_str}".encode()).hexdigest()
        r = s.get(f"https://mtop.damai.cn/h5/{api}/{version}/",
                  params={"jsv": "2.7.5", "appKey": _DAMAI_APPKEY, "t": t2, "sign": sign2,
                          "api": api, "v": version, "H5Request": "true",
                          "type": "json", "timeout": "10000", "dataType": "json",
                          "valueType": "string", "forceAntiCreep": "true",
                          "AntiCreep": "true", "data": data_str})
        try:
            return r.json()
        except Exception:
            return None

    d = _call()
    if d is None:
        # 令牌为空 → 用艺人页 API 热身（该接口必发令牌），再重试
        warm = {"args": json.dumps({"comboArtisteId": "0", "comboChannel": "2",
                                    "dmChannel": "damai@damaih5_h5",
                                    "comboCityId": "", "platform": "8"}),
                "patternVersion": "1.2", "patternName": "app_artiste_home",
                "platform": "8", "comboChannel": "2", "dmChannel": "damai@damaih5_h5"}
        warm_str = json.dumps(warm, separators=(",", ":"), ensure_ascii=False)
        t = str(int(time.time() * 1000))
        sign = hashlib.md5(f"&{t}&{_DAMAI_APPKEY}&{warm_str}".encode()).hexdigest()
        s.get("https://mtop.damai.cn/h5/mtop.damai.mec.aristotle.get/3.0/",
              params={"jsv": "2.7.5", "appKey": _DAMAI_APPKEY, "t": t, "sign": sign,
                      "api": "mtop.damai.mec.aristotle.get", "v": "3.0",
                      "type": "originaljson", "dataType": "json", "data": warm_str})
        d = _call()
    return d


def _walk_nodes(nodes: list):
    """递归展开大麦动态卡片 nodes 树。"""
    for n in nodes or []:
        if isinstance(n, dict):
            yield n
            yield from _walk_nodes(n.get("nodes") or [])


@httpx.bounded
def parse_damai_artist(artist_id: str) -> tuple:
    """大麦艺人页 → (艺人名, [ShowEvent])。"""
    artist_id = _ticket_id(artist_id)
    payload = {
        "args": json.dumps({"comboArtisteId": str(artist_id), "comboChannel": "2",
                            "dmChannel": "damai@damaih5_h5", "comboCityId": "852",
                            "platform": "8"}),
        "patternVersion": "1.2", "patternName": "app_artiste_home",
        "platform": "8", "comboChannel": "2", "dmChannel": "damai@damaih5_h5",
    }
    d = _damai_mtop("mtop.damai.mec.aristotle.get", "3.0", payload)
    if not d or not str((d.get("ret") or [""])[0]).startswith("SUCCESS"):
        err = (d or {}).get("ret") or ["大麦接口调用失败"]
        raise RuntimeError(f"大麦艺人页获取失败：{str(err[0])[:60]}")
    outer = d.get("data") or {}
    inner = outer.get("data") or {}
    artist_name = ((inner.get("top") or {}).get("artistName")) or ""
    events = []
    for node in _walk_nodes(outer.get("nodes") or []):
        data = node.get("data") or {}
        if data.get("type") != "PERFORMANCE":
            continue
        schema = data.get("schema") or ""
        item_id = ""
        m = re.search(r"itemId=(\d+)", schema)
        if m:
            item_id = m.group(1)
        events.append(ShowEvent(
            platform="damai", platform_cn="大麦",
            event_id=item_id,
            title=data.get("name") or "",
            city=data.get("cityName") or "",
            venue=data.get("venueName") or "",
            show_time=data.get("showTime") or "",
            price_range=data.get("priceStr") or "",
            status=data.get("buttonText") or "",
            url=schema or f"https://m.damai.cn/damai/detail/item.html?itemId={item_id}",
            cover=data.get("verticalPic") or "",
            extra={"热度": data.get("ipvuv") or ""} if data.get("ipvuv") else {},
        ))
    if not events:
        raise RuntimeError("该艺人暂无在售/即将开售的演出")
    return artist_name, events


@httpx.bounded
def parse_damai_item(item_id: str) -> ShowEvent:
    """大麦演出详情 → ShowEvent（含场次 ID、限购、退票规则、艺人阵容、演出介绍HTML）。"""
    item_id = _ticket_id(item_id)
    payload = {"itemId": str(item_id), "platform": "8", "comboChannel": "2",
               "dmChannel": "damai@damaih5_h5"}
    d = _damai_mtop("mtop.damai.item.detail.getdetail", "1.0", payload)
    if not d or not str((d.get("ret") or [""])[0]).startswith("SUCCESS"):
        err = (d or {}).get("ret") or ["大麦接口调用失败"]
        raise RuntimeError(f"大麦详情获取失败：{str(err[0])[:60]}")
    data = d.get("data") or {}
    item = data.get("item") or {}
    if not item:
        raise RuntimeError("大麦未返回演出数据")
    if _ticket_id(item.get('itemId')) != item_id:
        raise ValueError('大麦详情身份与请求不一致')
    guide = data.get("guide") or {}
    venue = data.get("venue") or {}
    artists = "、".join(a.get("name", "") for a in (guide.get("artists") or [])
                        if a.get("name"))
    guests_detail = [{"名字": a.get("name") or "", "头像": a.get("picUrl") or "",
                      "简介": (a.get("desc") or "").strip(), "标签": a.get("tag") or ""}
                     for a in (guide.get("artists") or []) if a.get("name")]
    extra = {}
    if item.get("purchaseLimitation"):
        extra["限购"] = f"每单限购 {item['purchaseLimitation']} 张"
    real = (item.get("realName") or {})
    if real.get("type") == "1":
        extra["实名制"] = "需实名制购票入场"
    if item.get("showDuration"):
        extra["演出时长"] = item["showDuration"]
    want = (guide.get("want") or {})
    if want.get("wantNum"):
        extra["想看人数"] = want.get("wantNumStr") or want.get("wantNum")
    # ====== 演出介绍（HTML + 纯文本 + 图片列表） ======
    desc_html = ""
    desc_text = ""
    images = []
    desc = data.get("desc") or {}
    intro = desc.get("introduce") or ""
    if intro:
        desc_html = intro
        # 提取 <img src="...">
        images = re.findall(r'src="(https?://[^"]+)"', intro)
        # 纯文本（去标签）
        desc_text = re.sub(r"<[^>]+>", " ", intro)
        desc_text = re.sub(r"\s+", " ", desc_text).strip()
    # ====== 完整购票须知（按子标题归类） ======
    notice_items = []
    for t in ((data.get("serviceTips") or {}).get("importantNotes") or []):
        title = (t.get("title") or "").strip()
        content = (t.get("content") or "").strip()
        if title and content:
            notice_items.append({"标题": title, "内容": content[:300]})
    # ====== 座位图 ======
    seat_images = list(item.get("seatImages") or [])
    # ====== FAQ ======
    faqs = list(data.get("faqs") or [])
    # ====== 退票/换票政策 ======
    refund_policy = ""
    service_term = (data.get("serviceTips") or {}).get("serviceTerm") or []
    refund_tags = [t.get("tagName") for t in service_term if t.get("tagName")]
    if refund_tags:
        refund_policy = " / ".join(refund_tags)
    if not refund_policy:
        for n in notice_items:
            if "退" in n["标题"] or "换" in n["标题"]:
                refund_policy = n["内容"]
                break
    # ====== 场次（performLimits：场次ID + 单场限购） ======
    sessions = []
    for pl in (data.get("performLimits") or []):
        sessions.append(ShowSession(
            name=f"场次 {pl.get('performId', '')}",
            start_time=item.get("showTime") or "",
            tickets=[],
        ))
        if pl.get("singleLimitation"):
            extra.setdefault("限购", "")
            extra["限购"] = f"单场限购 {pl['singleLimitation']} 张"
    # 逐档票档只由 PC itemsku 子页下发；未开售、风控或接口结构变化时保持为空，
    # 由展示层回退票价区间（绝不补造档位）。
    try:
        sku = _damai_sku_tiers(item_id)
    except Exception:
        sku = None
    if sku and sessions:
        sku_pid, sku_name, sku_tiers = sku
        for sess in sessions:
            if sess.name == f"场次 {sku_pid}":
                sess.name = sku_name or sess.name
                sess.tickets = sku_tiers
                break
    elif len(sessions) == 1 and item.get("showTime"):
        sessions[0].name = str(item["showTime"])
    # ====== 副标题：常见为 "【城市】xxx" ======
    subtitle = item.get("itemNameDisplay") or ""
    if not subtitle and item.get("subTitle"):
        subtitle = item["subTitle"]
    return ShowEvent(
        platform="damai", platform_cn="大麦",
        event_id=str(item.get("itemId") or item_id),
        title=item.get("itemName") or "",
        subtitle=subtitle,
        artists=artists,
        city=item.get("cityName") or "",
        venue=venue.get("venueName") or "",
        address=venue.get("venueAddr") or "",
        venue_lat=str(venue.get("lat") or ""),
        venue_lng=str(venue.get("lng") or ""),
        show_time=item.get("showTime") or "",
        show_duration=item.get("showDuration") or "",
        sale_start=(data.get("saleInfo") or {}).get("saleStartTime") or "",
        price_range=(data.get("price") or {}).get("range") or "",
        status=((data.get("buyButton") or {}).get("text")) or "",
        url=f"https://m.damai.cn/damai/detail/item.html?itemId={item_id}",
        cover=((item.get("itemPics") or {}).get("itemPicList") or [{}])[0].get("picUrl", ""),
        poster=images[0] if images else "",   # 大麦主海报=介绍首图（详情页大图）
        want_count=want.get("wantNumStr") or "",
        description_html=desc_html,
        description_text=desc_text,
        images=images,
        seat_images=seat_images,
        notice_items=notice_items,
        faqs=faqs,
        refund_policy=refund_policy,
        sessions=sessions,
        guests_detail=guests_detail,
        extra=extra,
    )


# ==================== 秀动（HTML 解析） ====================

def _showstart_get(path: str) -> str:
    r = httpx.get(f"https://www.showstart.com{path}",
                  headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
                  timeout=20, follow_redirects=True)
    if r.status_code != 200:
        raise RuntimeError(f"秀动页面请求失败（HTTP {r.status_code}）")
    return r.text


def _strip_tags(s: str) -> str:
    from html import unescape
    return unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or ""))).strip()


@httpx.bounded
def parse_showstart_artist(artist_id: str) -> list:
    """秀动艺人页 → [ShowEvent]。"""
    artist_id = _ticket_id(artist_id)
    html = _showstart_get(f"/artist/{artist_id}")
    events = []
    # 卡片结构：<a href="/event/306602"> <p class="name">..</p> <p class="performerName">..
    #          <p class="price"><em>¥180起</em></p> <p class="time">2026/09/25 17:20</p>
    #          <p class="addr">场馆名</p></a>
    card_re = re.compile(
        r'<a href="(/event/\d+)"[^>]*>.*?<p class="name"[^>]*>(.*?)</p>'
        r'.*?<p class="performerName"[^>]*>(.*?)</p>'
        r'.*?<p class="price"[^>]*>.*?<em[^>]*>(.*?)</em>'
        r'.*?<p class="time"[^>]*>(.*?)</p>'
        r'.*?<p class="addr"[^>]*>(.*?)</p>', re.S)
    for m in card_re.finditer(html):
        url, name, performers, price, stime, addr = m.groups()
        events.append(ShowEvent(
            platform="showstart", platform_cn="秀动",
            event_id=url.split("/")[-1],
            title=_strip_tags(name),
            artists=_strip_tags(performers).replace("艺人：", ""),
            show_time=_strip_tags(stime),
            price_range=_strip_tags(price),
            venue=_strip_tags(addr),
            url=f"https://www.showstart.com{url}",
        ))
    if not events:
        raise RuntimeError("秀动艺人页未解析到演出（可能无演出或页面结构变化）")
    return events


@httpx.bounded
def parse_showstart_event(event_id: str) -> ShowEvent:
    """秀动事件页 → ShowEvent（含票种列表）。

    页面为 Nuxt SSR，关键数据在 window.__NUXT__ 的 detail 对象里
    （IIFE 参数化压缩，用正则取字段而非整体 JSON 解析）。
    """
    event_id = _ticket_id(event_id)
    html = _showstart_get(f"/event/{event_id}")
    m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.S)
    title = _strip_tags(m.group(1)) if m else ""
    if not title:
        # NUXT 里 title 值可能含 \" 转义引号（如 “国风起时\"苏州），须一并匹配
        m = re.search(r'detail\s*:\s*\{[^{}]{0,40}title\s*:\s*"((?:[^"\\]|\\.){2,120})"', html)
        if m:
            title = m.group(1).replace('\\"', '"')
    if not title:
        raise ValueError('秀动详情缺少可识别的演出标题')
    # ====== 时间（多种兜底） ======
    stime = ""
    plain = _strip_tags(html).replace("|", "｜")
    m = re.search(r"演出时间：([^<｜|]{4,40})", plain) or \
        re.search(r"showTime[\"']?\s*[:=]\s*[\"']([^\"']+)", html)
    if m:
        stime = m.group(1).strip()
    # 正文是「演出时间：06月12日 20:20-06月12日 23:00 艺人： xxx 场地： xxx」
    # 连排，截到下一个字段名之前，别把「艺人：」拼进时间
    if stime:
        stime = re.split(r"\s*(?:艺人|场地|地址|票价|主办方|演出时间)\s*[：:]",
                         stime)[0].strip()
    # 城市：正文里「场地: 北京 场馆名」的第一段即城市
    city_s = ""
    cm = re.search(r"场地\s*[：:]\s*(\S+?)\s", plain)
    if cm:
        city_s = cm.group(1).strip()
    # ====== 演出介绍（HTML/纯文本） ======
    desc_html = ""
    desc_text = ""
    images = []
    # 匹配 detail.content 或 detail.desc
    for pat in (r'detail\s*:\s*\{[^{}]{0,40}content\s*:\s*"((?:[^"\\]|\\.){20,3000})"',
                r'detail\s*:\s*\{[^{}]{0,40}desc\s*:\s*"((?:[^"\\]|\\.){20,3000})"',
                r'description\s*:\s*"((?:[^"\\]|\\.){20,3000})"'):
        m = re.search(pat, html)
        if m:
            raw = m.group(1).replace('\\"', '"').replace("\\n", "\n")
            desc_html = raw
            images = re.findall(r'src="([^"]+)"', raw)
            desc_text = re.sub(r"<[^>]+>", " ", raw)
            desc_text = re.sub(r"\s+", " ", desc_text).strip()
            break
    # 兜底：直接从 HTML 取 <div class="content"> 段落
    if not desc_text:
        m = re.search(r'<div class="(?:detail|intro|content)[^"]*"[^>]*>(.*?)</div>', html, re.S)
        if m:
            raw = m.group(1)
            images = re.findall(r'src="([^"]+)"', raw)
            desc_text = _strip_tags(raw)[:1500]
    # ====== 艺人（performers 数组含 avatar 头像 + poster 艺人海报） ======
    performers = []
    guests_detail = []
    poster = ""
    pm = re.search(r"performers\s*:\s*\[(.*?)\]\s*,\s*\w+\s*:", html, re.S)
    if not pm:
        pm = re.search(r"performers\s*:\s*\[(.{0,8000}?)\]", html, re.S)
    if pm:
        from html import unescape as _unesc
        for gm in re.finditer(
                r'\{\s*userType:[^{}]*?name:"((?:[^"\\]|\\.){1,60})"'
                r'[^{}]*?avatar:"((?:[^"\\]|\\.)+)"'
                r'(?:[^{}]*?poster:"((?:[^"\\]|\\.)+)")?', pm.group(1)):
            name = gm.group(1).replace('\\"', '"')
            av = _unesc(gm.group(2).replace("\\u002F", "/").replace("\\/", "/"))
            po = (_unesc(gm.group(3).replace("\\u002F", "/").replace("\\/", "/"))
                  if gm.group(3) else "")
            performers.append(name)
            guests_detail.append({"名字": name, "头像": av,
                                  "简介": "", "标签": "", "艺人海报": po})
    if not performers:
        pm = re.search(r"<p class=\"performerName\"[^>]*>(.*?)</p>", html, re.S)
        if pm:
            performers = [_strip_tags(x) for x in re.findall(r">([^<>]{2,30})<", pm.group(1))]
    # 主海报：detail.poster（NUXT）；兜底 detail 大图
    pom = re.search(r'detail\s*:\s*\{[^{}]{0,120}?poster\s*:\s*"((?:[^"\\]|\\.){10,300})"', html)
    if pom:
        poster = pom.group(1).replace("\\u002F", "/").replace("\\/", "/")
    if not poster:
        om = re.search(r'og:image"\s+content="([^"]+)"', html)
        if om:
            poster = om.group(1)
    # 兜底：页面正文大图（showstart 图床 1080_6816 长图）
    if not images:
        for u in re.findall(r'(https?://s\d?\.showstart\.com/img/\d{4}/[^"\'?]+\.(?:jpg|png|webp))', html):
            if u not in images and "logo" not in u and "beian" not in u:
                images.append(u)
    # ====== 场馆 + 地址 ======
    venue = addr = ""
    vm = re.search(r'href="/venue/\d+"[^>]*>([^<]{2,50})', html)
    if vm:
        venue = vm.group(1).strip()
    am = re.search(r"地址：([^<]{6,80})", html)
    if am:
        addr = am.group(1).strip()
    # ====== 票种 ======
    tiers = []
    for tm in re.finditer(
            r"[¥￥]\s*(\d+(?:\.\d+)?)\s*([^<｜]{0,40})", html):
        price = tm.group(1)
        desc = _strip_tags(tm.group(2))[:40]
        tiers.append(TicketTier(name=desc or price, price=f"¥{price}", desc=desc))
    # 去重（同名同价）
    seen = set()
    uniq_tiers = []
    for t in tiers:
        key = (t.price, t.desc)
        if key not in seen:
            seen.add(key)
            uniq_tiers.append(t)
    sessions = [ShowSession(name="售票票种", tickets=uniq_tiers)] if uniq_tiers else []
    # ====== 演出时长 ======
    duration = ""
    dm = re.search(r"(?:演出时长|时长)[\s:：]*([^<｜|]{2,30})", _strip_tags(html))
    if dm:
        duration = dm.group(1).strip()
    # ====== 开售时间 ======
    sale_start = ""
    sm = re.search(r"(?:开售时间|开售)[\s:：]*([^<｜|]{4,40})", _strip_tags(html))
    if sm:
        sale_start = sm.group(1).strip()
    # ====== 票务政策 ======
    refund_policy = ""
    rm = re.search(r"退票政策[\s:：]*([^<｜|]{6,80})", _strip_tags(html))
    if rm:
        refund_policy = rm.group(1).strip()
    # ====== 主办方 / 项目方 ======
    merchant = ""
    mm = re.search(r"(?:主办方|项目方|承办方)[\s:：]*([^\s<｜|]{2,40})", _strip_tags(html))
    if mm:
        merchant = mm.group(1).strip()
    return ShowEvent(
        platform="showstart", platform_cn="秀动",
        event_id=str(event_id),
        title=title,
        artists="、".join(x for x in performers if x and x != "/")[:200],
        city=city_s,
        venue=venue,
        address=addr,
        show_time=stime,
        show_duration=duration,
        sale_start=sale_start,
        price_range=f"¥{uniq_tiers[0].price[1:]}" if uniq_tiers else "",
        url=f"https://www.showstart.com/event/{event_id}",
        poster=poster,
        description_html=desc_html,
        description_text=desc_text,
        images=images,
        refund_policy=refund_policy,
        merchant=merchant,
        sessions=sessions,
        guests_detail=guests_detail,
    )


# ==================== B站会员购（公开 API） ====================

def _bili_show_headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://show.bilibili.com/"}


@httpx.bounded
def search_bilibili_show(keyword: str) -> list:
    """B站会员购关键词搜索 → [ShowEvent]。
    搜索接口要求 buvid cookie（游客可），先访问首页种 cookie 再搜；
    pagesize>20 接口返回空，固定 16。
    """
    if type(keyword) is not str or not keyword.strip() or len(keyword) > 256:
        raise ValueError('票务关键词无效或过长')
    s = httpx.Client(headers=_bili_show_headers(), timeout=20,
                     follow_redirects=True)
    try:
        s.get("https://www.bilibili.com/")  # 种 buvid3
    except Exception:
        pass
    r = s.get("https://show.bilibili.com/api/ticket/search/list",
              params={"version": "134", "keyword": keyword, "pagesize": 16,
                      "page": 1, "platform": "web"})
    d = r.json()
    if d.get("errno") != 0:
        raise RuntimeError(f"B站会员购搜索失败：{d.get('msg')}")
    events = []
    for it in (d.get("data") or {}).get("result") or []:
        pid = it.get("id") or it.get("ticket_id") or ""
        stime = it.get("start_time") or ""
        if isinstance(stime, (int, float)):
            stime = _bili_time(stime)
        events.append(ShowEvent(
            platform="bilibili_show", platform_cn="B站会员购",
            event_id=str(pid),
            title=it.get("project_name") or it.get("title") or "",
            city=it.get("city") or "",
            venue=it.get("venue_name") or "",
            show_time=stime,
            price_range=_bili_price(it.get("price_low"), it.get("price_high")),
            status=it.get("sale_flag") or "",
            url=it.get("url") or f"https://show.bilibili.com/platform/detail.html?id={pid}",
            cover=it.get("cover") or "",
            want_count=str(it.get("want_num") or "") if it.get("want_num") else "",
        ))
    if not events:
        raise RuntimeError(f"「{keyword}」无搜索结果")
    return events


@httpx.bounded
def parse_bilibili_project(project_id: str) -> ShowEvent:
    """B站会员购项目详情 → ShowEvent（含场次+票档+演出介绍+公告）。"""
    project_id = _ticket_id(project_id)
    r = httpx.get("https://show.bilibili.com/api/ticket/project/get",
                  params={"id": project_id, "project_id": project_id},
                  headers=_bili_show_headers(), timeout=20)
    d = r.json()
    if d.get("errno") != 0:
        raise RuntimeError(f"B站会员购详情获取失败：{d.get('msg')}")
    data = d.get("data") or {}
    if _ticket_id(data.get('id')) != project_id:
        raise ValueError('B站会员购详情身份与请求不一致')

    # ====== 演出介绍（performance_desc 新结构 {list:[{module,details}]}；
    #         旧项目为空，回退 description 字符串可能含 HTML） ======
    desc_html = ""
    desc_text = ""
    images = []
    base_info_items = []    # base_info 模块：活动日期/场馆地址/入场说明等结构化条目
    custom_sections = []    # custom 模块：票种福利等自定义文字段落
    raw_pd = data.get("performance_desc")
    if isinstance(raw_pd, dict):
        for mod in (raw_pd.get("list") or []):
            if not isinstance(mod, dict):
                continue
            det = mod.get("details")
            module = mod.get("module") or ""
            if module == "activity_content" and isinstance(det, str):
                desc_html += det
                for u in re.findall(r'src="([^"]+)"', det):
                    if u.startswith("//"):
                        u = "https:" + u
                    if u and u not in images:
                        images.append(u)
            elif isinstance(det, list):
                for it in det:
                    if isinstance(it, dict) and it.get("title"):
                        base_info_items.append(
                            (str(it["title"]), str(it.get("content") or "")))
            elif isinstance(det, str) and det.strip():
                text = re.sub(r"<[^>]+>", " ", det)
                text = re.sub(r"\s+", " ", text).strip()
                if text:
                    custom_sections.append(
                        (mod.get("module_name") or module or "补充说明", text))
    elif isinstance(raw_pd, str) and raw_pd.strip():
        desc_html = raw_pd
    if not desc_html and not images:
        legacy = data.get("description") or ""
        if isinstance(legacy, str) and "<" in legacy:
            desc_html = legacy
            for u in re.findall(r'src="([^"]+)"', legacy):
                if u.startswith("//"):
                    u = "https:" + u
                if u and u not in images:
                    images.append(u)
    if desc_html:
        desc_text = re.sub(r"<[^>]+>", " ", desc_html)
        desc_text = re.sub(r"\s+", " ", desc_text).strip()

    # ====== 嘉宾明细（guests：头像+简介，详情页"参展嘉宾"数据源） ======
    guests_detail = []
    for g in (data.get("guests") or []):
        if not isinstance(g, dict) or not g.get("name"):
            continue
        img = g.get("guest_img") or g.get("guestImg") or g.get("avatar") or ""
        if isinstance(img, str) and img.startswith("//"):
            img = "https:" + img
        guests_detail.append({
            "名字": g.get("name") or "",
            "头像": img,
            "简介": str(g.get("description") or "").strip(),
            "标签": str(g.get("tag") or g.get("guest_type") or ""),
        })

    # ====== 公告 / 通知 / 免责声明 ======
    notice_items = []
    for key, label in (("notice", "购票须知"), ("bulletin", "项目公告"),
                        ("disclaimer", "免责声明"), ("refund_desc", "退款说明"),
                        ("refund_desc_detail", "退款详情"),
                        ("ticket_desc", "票务说明"),
                        ("contact_notice", "联系须知")):
        v = data.get(key)
        if not v:
            continue
        if isinstance(v, list):
            v = "\n".join(str(x) for x in v if x)
        if isinstance(v, dict):
            v = (v.get("content") or v.get("text") or v.get("desc") or "")
        v = str(v).strip()
        if v:
            notice_items.append({"标题": label, "内容": v[:500]})
    # base_info 模块结构化条目（活动日期/场馆地址/入场说明/儿童说明等）+ 自定义段落
    for title, content in base_info_items:
        if content:
            notice_items.append({"标题": f"基本信息·{title}", "内容": content[:500]})
    for title, content in custom_sections:
        notice_items.append({"标题": title, "内容": content[:500]})

    # ====== 退票政策 ======
    refund_policy = ""
    is_refund = data.get("is_refund")
    all_refund = data.get("all_refund")
    if is_refund == 10:
        refund_policy = "支持有条件退款（详见退款说明）"
    elif is_refund == 0 or all_refund == 1:
        refund_policy = "不支持退款"
    elif is_refund == 1:
        refund_policy = "支持退款"
    rdd_raw = data.get("refund_desc_detail") or data.get("refund_desc") or ""
    if isinstance(rdd_raw, list):
        rdd = "\n".join(str(x) for x in rdd_raw if x)
    elif isinstance(rdd_raw, dict):
        rdd = (rdd_raw.get("content") or rdd_raw.get("text") or
               rdd_raw.get("desc") or "")
    else:
        rdd = str(rdd_raw) if rdd_raw else ""
    if rdd and rdd not in refund_policy:
        refund_policy = (refund_policy + "；" + rdd[:200]).strip("；")

    # ====== 头图（performance_image：{banner, banners[], card_square, first}） ======
    pi = data.get("performance_image")
    if isinstance(pi, str) and pi.strip().startswith("{"):
        try:
            pi = json.loads(pi)   # B站此字段是 JSON 字符串而非 dict
        except (ValueError, TypeError):
            pi = {}
    banners = []
    if isinstance(pi, dict):
        b = ((pi.get("banner") or {}).get("url")) or ""
        if b:
            banners.append(b)
        for x in (pi.get("banners") or []):
            u = (x or {}).get("url") or ""
            if u and u not in banners:
                banners.append(u)
    seat_images = []
    cover = data.get("cover") or ""
    if cover.startswith("//"):
        cover = "https:" + cover
    banner = data.get("banner") or ""
    if banner.startswith("//"):
        banner = "https:" + banner
    if not banner and banners:
        banner = banners[0]
    if banner and not images:
        images.insert(0, banner)   # 无活动详情图的老项目用头图兜底
    for u in banners[1:]:          # 额外 banner（头图数组）并入宣传图
        if u.startswith("//"):
            u = "https:" + u
        if u and u not in images and u != banner:
            images.append(u)
    # 场馆图（place_info.base_pic）
    venue_image = (data.get("place_info") or {}).get("base_pic") or ""
    if isinstance(venue_image, str) and venue_image.startswith("//"):
        venue_image = "https:" + venue_image

    # ====== 实名制 ======
    id_bind = data.get("id_bind") or {}
    real_name = ""
    if isinstance(id_bind, dict):
        if id_bind.get("open") == 1 or id_bind.get("type"):
            real_name = "需实名购票"
    if not real_name:
        bi = data.get("buyer_info") or {}
        if isinstance(bi, dict) and bi.get("type") == 1:
            real_name = "需实名购票"

    # ====== 限购 ======
    limit = ""
    for sk in (data.get("screen_list") or []):
        for tk in (sk.get("ticket_list") or []):
            sl = tk.get("static_limit") or {}
            if sl.get("num"):
                limit = f"单笔限购 {sl['num']} 张"
                break
        if limit:
            break

    # ====== 主办方 ======
    merchant = ""
    m = data.get("merchant") or {}
    if isinstance(m, dict):
        merchant = m.get("name") or m.get("account_name") or m.get("account") or ""
    elif isinstance(m, str):
        merchant = m

    # ====== 标签 ======
    tags = []
    for t in (data.get("tags") or []):
        if isinstance(t, dict):
            n = t.get("name") or t.get("title")
        else:
            n = str(t)
        if n:
            tags.append(n)
    sale_tags = []
    for t in (data.get("sale_tags") or []):
        if isinstance(t, dict):
            n = t.get("name") or t.get("title") or t.get("text")
        else:
            n = str(t)
        if n:
            sale_tags.append(n)

    # ====== 场次+票档 ======
    sessions = []
    for sk in (data.get("screen_list") or []):
        tiers = []
        for tk in (sk.get("ticket_list") or []):
            sale = tk.get("sale_flag") or {}
            status = sale.get("display_name") if isinstance(sale, dict) else str(sale)
            tiers.append(TicketTier(
                name=tk.get("desc") or "",
                price=_bili_price(tk.get("price")),
                status=status or ("可购" if tk.get("clickable") else "不可购"),
                desc=(f"id={tk.get('id','')} saleStart={tk.get('sale_start','')} saleEnd={tk.get('sale_end','')} "
                      f"limit={((tk.get('static_limit') or {}).get('num') or '-')}")[:200],
            ))
        sessions.append(ShowSession(
            name=sk.get("name") or "",
            start_time=_bili_time(sk.get("start_time")),
            tickets=tiers,
        ))

    # ====== 开售时间 ======
    sale_start = _bili_time(data.get("sale_begin") or data.get("sale_start") or
                            data.get("sale_begin_time"))

    extra = {}
    if limit:
        extra["限购"] = limit
    if real_name:
        extra["实名制"] = real_name
    if sale_tags:
        extra["销售标签"] = " / ".join(sale_tags[:8])
    pi = data.get("project_label") or {}
    if isinstance(pi, dict) and pi.get("title"):
        extra["项目标签"] = pi["title"]
    if data.get("keywords"):
        extra["关键词"] = data["keywords"]

    # 想去人数
    wish = data.get("wish_info") or {}
    want_count = ""
    if isinstance(wish, dict):
        w = wish.get("wish_count") or wish.get("wishCount")
        if w:
            want_count = str(w)

    return ShowEvent(
        platform="bilibili_show", platform_cn="B站会员购",
        event_id=str(data.get("id") or project_id),
        title=data.get("name") or data.get("title") or "",
        subtitle=data.get("name") or "",
        artists=_strip_tags(str(data.get("performers") or ""))[:200]
        if data.get("performers") else "",
        city=data.get("city_name") or "",
        venue=data.get("venue_name") or "",
        address=data.get("venue_address") or "",
        show_time=f"{_bili_time(data.get('start_time'))} ~ {_bili_time(data.get('end_time'))}"
        if data.get("end_time") else _bili_time(data.get("start_time")),
        show_duration=str(data.get("duration") or ""),
        sale_start=sale_start,
        price_range=_bili_price(data.get("price_low"), data.get("price_high")),
        status=data.get("sale_flag") or "",
        url=f"https://show.bilibili.com/platform/detail.html?id={project_id}",
        cover=cover,
        poster=banner,
        venue_image=venue_image,
        want_count=want_count,
        description_html=desc_html,
        description_text=desc_text,
        images=images,
        seat_images=seat_images,
        notice_items=notice_items,
        refund_policy=refund_policy,
        merchant=merchant,
        tags=tags,
        sessions=sessions,
        guests_detail=guests_detail,
        extra=extra,
    )


def _bili_price(low, high=None) -> str:
    """分 → 元。"""
    try:
        lo = int(low or 0)
    except (ValueError, TypeError):
        return ""
    if lo <= 0:
        return ""
    lo_s = f"{lo / 100:g}"
    if high in (None, "", low):
        return f"¥{lo_s}"
    try:
        hi = int(high)
        return f"¥{lo_s}-{hi / 100:g}"
    except (ValueError, TypeError):
        return f"¥{lo_s}"


def _bili_time(ts) -> str:
    try:
        ts = int(ts)
        if ts <= 0:
            return ""
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OSError):
        return ""


# ==================== URL 路由 ====================

def detect_ticket_platform(url: str) -> tuple:
    """Recognize only an exact first-party HTTPS ticket URL."""
    from urllib.parse import urlsplit, parse_qs
    if type(url) is not str or len(url) > 4096:
        return None, None
    url = url.strip()
    if '://' not in url:
        return None, None
    try:
        part = urlsplit(url)
        if (part.scheme != 'https' or part.username is not None or part.password is not None
                or part.port not in (None, 443) or part.fragment or '\\' in url
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            return 'unknown_url', ''
        query = parse_qs(part.query, keep_blank_values=True, max_num_fields=20)
        def one(name):
            values = query.get(name, [])
            if len(values) != 1 or re.fullmatch(r'[1-9][0-9]{0,19}', values[0]) is None:
                return ''
            return values[0]
        host = part.hostname
        if host in {'damai.cn', 'm.damai.cn', 'www.damai.cn', 'detail.damai.cn'}:
            if part.path == '/shows/artist.html' and one('artistId'):
                return 'damai_artist', one('artistId')
            # 演出详情页路径迭代过：/damai/detail/item.html、/shows/item.html
            # 以及分享短链都落在同一个 itemId/projectId 上。
            if part.path.endswith('/item.html'):
                value = one('itemId') or one('projectId')
                if value: return 'damai_item', value
        if host in {'showstart.com', 'www.showstart.com'}:
            match = re.fullmatch(r'/(artist|event)/([1-9][0-9]{0,19})/?', part.path)
            if match: return 'showstart_' + match[1], match[2]
        if host == 'show.bilibili.com':
            if part.path == '/platform/detail.html':
                value = one('id') or one('project_id')
                if value: return 'bili_project', value
            if part.path == '/platform/search.html' and len(query.get('searchValue', [])) == 1:
                value = query['searchValue'][0]
                if value and len(value) <= 256: return 'bili_search', value
    except (TypeError, ValueError):
        pass
    return 'unknown_url', ''



@httpx.bounded
def parse_ticket_url(url: str, keyword: str = "", *, scope: str = "all",
                     platforms=None) -> list:
    """统一入口：URL 或关键词 → [ShowEvent]。

    scope='recent' 时只保留今天及以后的演出；无 URL 时用关键词走 B站会员购搜索。
    platforms 为本次允许请求的平台，None 保持兼容全选；在请求前校验。
    """
    selected = normalize_ticket_platforms(platforms)
    kind, pid = detect_ticket_platform(url)
    key = ticket_platform_key((kind or "").split("_", 1)[0])
    if not key and not kind and keyword.strip():
        key = "bilibili"
    if key and key not in selected:
        raise ValueError(f"链接所属平台「{_TICKET_PLATFORM_LABELS[key]}」未勾选")
    if kind == "damai_artist":
        _name, events = parse_damai_artist(pid)
    elif kind == "damai_item":
        events = [parse_damai_item(pid)]
    elif kind == "showstart_artist":
        events = parse_showstart_artist(pid)
    elif kind == "showstart_event":
        events = [parse_showstart_event(pid)]
    elif kind == "bili_project":
        events = [parse_bilibili_project(pid)]
    elif kind == "bili_search":
        events = search_bilibili_show(pid)
    elif kind == "unknown_url":
        raise ValueError("无法识别的票务链接（支持大麦艺人/演出、秀动艺人/事件、B站会员购搜索/项目）")
    elif keyword.strip():
        # 纯关键词 → B站会员购搜索
        events = search_bilibili_show(keyword.strip())
    else:
        raise ValueError("请输入票务链接或搜索关键词")
    return _filter_recent(events) if scope == "recent" else events


@httpx.bounded
def fetch_ticket_detail(event, *, platforms=None):
    """Fetch a selected server-held event; identity never comes from a URL."""
    selected = normalize_ticket_platforms(platforms)
    key = ticket_platform_key(getattr(event, 'platform', ''))
    event_id = getattr(event, 'event_id', '')
    if (key not in selected or type(event_id) is not str
            or re.fullmatch(r'[1-9][0-9]{0,19}', event_id) is None):
        raise ValueError('所选演出平台或标识无效')
    dispatch = {'damai': parse_damai_item, 'showstart': parse_showstart_event,
                'bilibili': parse_bilibili_project}
    httpx.check()
    result = dispatch[key](event_id)
    if (not isinstance(result, ShowEvent) or ticket_platform_key(result.platform) != key
            or result.event_id != event_id or type(result.title) is not str or not result.title.strip()):
        raise ValueError('票务详情与所选演出身份不一致，已拒绝复用')
    httpx.check()
    return result


# ==================== 跨平台关键词搜索（统一入口） ====================

# 用户常用艺人/活动关键词 → 大麦艺人 ID 映射（手动维护，非必需）。
# 未命中映射的关键词走 _damai_search_keyword 游客搜索（Playwright）；
# 命中映射的关键词走艺人详情页通道（数据更全：含场次+票档）。
_DAMAI_ARTIST_ID_HINTS = {
    "封茗囧菌": "33879518699",
    "封茗囧菌咨讯站": "33879518699",
    # 后面追加同类歌手的映射...
}

# 已知常用艺人对应秀动艺人 ID（同样手动维护）。
# 关键词接口只返回在售/即将开演场次；艺人页同时保留历史演出，
# 因此常查艺人走艺人页通道，避免「全国无在售演出」时完全没有结果。
_SHOWSTART_ARTIST_ID_HINTS = {
    "封茗囧菌": "8982311",
    "封茗囧菌咨讯站": "8982311",
}


def _norm_artist_name(name) -> str:
    """艺人名归一化：去空格/标点/大小写，便于「封茗囧菌」精确命中。"""
    return re.sub(r"[\s·．.\-_/、,，（）()【】\[\]]+", "", str(name or "")).lower()


_DATE_RE = re.compile(r"(20\d{2})\s*[.\-/年]\s*(\d{1,2})\s*[.\-/月]\s*(\d{1,2})")


def _event_date(show_time: str):
    """从演出时间文本取首个日期（2026.09.25 / 2026-09-25 / 2026/09/25）。"""
    m = _DATE_RE.search(show_time or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None


def _filter_recent(events: list) -> list:
    """近期范围：只保留今天及以后（无法解析日期的保留，避免误删）。"""
    today = datetime.now().date()
    kept = []
    for ev in events or []:
        d = _event_date(ev.show_time)
        if d is None or d >= today:
            kept.append(ev)
    return kept


_DAMAI_SKU_URL = "https://detail.damai.cn/subpage"
_DAMAI_SKU_SECONDS = 8
_DAMAI_SKU_MAX = 512 * 1024


def _damai_sku_payload(text: str):
    """大麦 itemsku 子页 → (performId, performName, [TicketTier])；非票档响应返回 None。

    该子页是唯一带逐档票档的通道（mtop getdetail 只给 price.range）：
    `perform.skuList[]` 的 priceName / price / skuSalable 即票档名、价格与可售状态。
    风控时会返回滑块页或 `error`，一律视为没有数据，不重试。
    """
    if not text or len(text) > _DAMAI_SKU_MAX:
        return None
    head = text[:400]
    if "x5secdata" in head or "punish" in head.lower() or "滑块" in head:
        return None
    body = text.strip()
    if body.startswith("__jp") or "__jp" in body[:24]:
        start, end = body.find("("), body.rfind(")")
        if start < 0 or end <= start:
            return None
        body = body[start + 1:end]
    try:
        data = json.loads(body)
    except ValueError:
        return None
    perform = data.get("perform") if isinstance(data, dict) else None
    if not isinstance(perform, dict):
        return None
    perform_id = str(perform.get("performId") or "").strip()
    if not perform_id:
        return None
    tiers = []
    for sku in (perform.get("skuList") or [])[:40]:
        if not isinstance(sku, dict):
            continue
        label = str(sku.get("priceName") or "").strip()
        if not label:
            continue
        try:
            amount = float(str(sku.get("price") or "").strip())
        except ValueError:
            continue
        if not 0 < amount < 1000000:
            continue
        salable = str(sku.get("skuSalable") or "").strip().lower() == "true"
        tiers.append(TicketTier(name=label, price=f"¥{amount:g}",
                                status="可售" if salable else "已售罄"))
    if not tiers:
        return None
    return perform_id, str(perform.get("performName") or "").strip(), tiers


@httpx.bounded
def _damai_sku_tiers(item_id: str):
    """取大麦逐档票档；未开售、风控或结构变化 → None（调用方回退票价区间）。"""
    item_id = _ticket_id(item_id)
    params = {"itemId": item_id, "apiVersion": "2.0", "dmChannel": "pc@damai_pc",
              "bizCode": "ali.china.damai", "scenario": "itemsku",
              "dataType": "", "dataId": "", "privilegeActId": "", "callback": "__jp0"}
    headers = {"User-Agent": UA,
               "Referer": f"https://detail.damai.cn/item.htm?id={item_id}"}
    try:
        with httpx.Client(headers=headers, timeout=_DAMAI_SKU_SECONDS,
                          follow_redirects=True) as client:
            resp = client.get(_DAMAI_SKU_URL, params=params)
        return _damai_sku_payload(resp.text)
    except Exception:
        return None


def _pick_artist(items: list, keyword: str) -> tuple:
    """从平台艺人搜索结果中选最匹配的一个 → (id, name)。"""
    rows = [it for it in (items or []) if isinstance(it, dict)
            and str(it.get("id") or "").strip()]
    if not rows:
        return "", ""
    norm = _norm_artist_name(keyword)
    for it in rows:
        if _norm_artist_name(it.get("name")) == norm:
            return str(it["id"]), str(it.get("name") or "")
    if norm:
        for it in rows:
            n = _norm_artist_name(it.get("name"))
            if n and (norm in n or n in norm):
                return str(it["id"]), str(it.get("name") or "")
    first = rows[0]
    return str(first["id"]), str(first.get("name") or "")


def _damai_browser_search(keyword: str, log=None) -> tuple:
    """大麦游客关键词搜索 → ([ShowEvent], [艺人])。

    轻量列表：标题/城市/场馆/票价/封面。mtop.damai.wireless.search.search
    游客 HTTP 直调会被 RGV587 滑块风控拦（带淘宝 Cookie 也无效——环境风控
    而非登录风控），必须真实浏览器。直达搜索页，页面加载即自动触发搜索；
    拦截 data 含 keyword 的 search.search 响应 → projectInfo / baccountInfo。
    """
    from toolbox.browser_process import sync_playwright
    from urllib.parse import urlparse, parse_qs, quote

    keyword = (keyword or "").strip()
    if not keyword:
        return [], []

    def _run_once() -> tuple:
        """单次浏览器搜索 → (hits, artists, blocked)。"""
        hits: list = []
        artists: list = []
        state = {"blocked": False, "confirmed": False}

        def _events_from(data: dict) -> list:
            evts = []
            for pr in (data.get("projectInfo") or []):
                if not isinstance(pr, dict):
                    continue
                pid = str(pr.get("id") or "")
                if not pid:
                    continue
                ss = pr.get("showStatus")
                evts.append(ShowEvent(
                    platform="damai", platform_cn="大麦",
                    event_id=pid,
                    title=str(pr.get("name") or ""),
                    artists=str(pr.get("actores") or "").replace(";", " / "),
                    city=str(pr.get("cityName") or pr.get("venueCity") or ""),
                    venue=str(pr.get("venueName") or ""),
                    show_time=str(pr.get("showTime") or ""),
                    price_range=str(pr.get("priceStr") or
                                    pr.get("formattedPriceStr") or ""),
                    status=str(ss.get("desc") or "") if isinstance(ss, dict) else "",
                    category=str(pr.get("categoryName") or ""),
                    cover=str(pr.get("verticalPic") or ""),
                    url=f"https://m.damai.cn/damai/detail/item.html?projectId={pid}",
                ))
            return evts

        def _artists_from(data: dict) -> list:
            """baccountInfo 里 type=2 的条目是艺人卡片。"""
            out = []
            for a in (data.get("baccountInfo") or []):
                if not isinstance(a, dict) or str(a.get("type")) != "2":
                    continue
                did = str(a.get("damaiId") or "").strip()
                name = str(a.get("name") or "").strip()
                if did and name:
                    out.append({"id": did, "name": name,
                                "performance": a.get("performanceCount") or 0})
            return out

        with sync_playwright(
                timeout=httpx.browser_timeout(cap=httpx.BROWSER_CHANNEL_SECONDS)) as p:
            browser = pw_launch(p, headless=True, args=[
                "--disable-blink-features=AutomationControlled", "--no-sandbox"])
            try:
                ctx = browser.new_context(
                    user_agent=("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                                "Mobile/15E148 Safari/604.1"),
                    viewport={"width": 414, "height": 896}, locale="zh-CN",
                    is_mobile=True, has_touch=True)
                page = ctx.new_page()

                def on_response(resp):
                    u = resp.url
                    if "mtop.damai.wireless.search.search" not in u:
                        return
                    try:
                        qs = parse_qs(urlparse(u).query)
                        data_param = (qs.get("data") or [""])[0]
                        if keyword not in data_param:
                            return  # 热搜榜等无关键词调用
                        body = resp.json()
                        ret = str(body.get("ret"))
                        if "RGV587" in ret or "FAIL_SYS_USER_VALIDATE" in ret:
                            state["blocked"] = True
                            return
                        if "SUCCESS" in ret:
                            data = body.get("data") or {}
                            hits.extend(_events_from(data))
                            artists.extend(_artists_from(data))
                            state["confirmed"] = True
                    except Exception:
                        pass

                page.on("response", on_response)
                # 直达搜索页：URL 带 keyword，页面加载即自动触发搜索
                # （fill+回车在 SPA 受控输入框上不触发状态更新，实测无效）
                page.goto(
                    f"https://m.damai.cn/shows/search.html?keyword={quote(keyword)}",
                    wait_until="domcontentloaded", timeout=10000)
                try:
                    page.wait_for_selector("input", timeout=4000)
                except Exception:
                    pass
                page.wait_for_timeout(3500)
                page.mouse.wheel(0, 1000)   # 滚一屏触发懒加载
                page.wait_for_timeout(800)
            finally:
                browser.close()
        if not state["confirmed"] and not state["blocked"]:
            raise RuntimeError("大麦搜索响应未确认，请稍后重试")
        return hits, artists, state["blocked"]

    # RGV587 滑块风控有波动性，但重试会让单通道耗时翻倍；这里只跑一次，
    # 受限时直接给出明确提示，由用户决定是否稍后再试。
    try:
        hits, artists, blocked = _run_once()
    except Exception as e:
        msg = str(e)
        if "ERR_CONNECTION" in msg or "ERR_NAME" in msg or "Timeout" in msg:
            raise RuntimeError("大麦连接失败（可能触发风控限流，请稍后再试）")
        raise
    if blocked and not hits and not artists:
        raise RuntimeError("大麦搜索被平台限流，请在浏览器搜索后粘贴演出链接（或稍后重试）")
    return hits, artists


def _damai_search_keyword(keyword: str, log=None) -> list:
    """大麦游客关键词搜索 → [ShowEvent]（只看在售/近期结果）。"""
    return _damai_browser_search(keyword, log=log)[0]


# 秀动 Web 列表页：SSR 只给城市/风格字典，演出卡片全部由客户端接口拉取
_SHOWSTART_LIST_PAGE = "https://www.showstart.com/event/list?cityCode=10"

# /api/web/activity/list 的固定参数骨架（字段少一个就返回「参数不全」）
_SHOWSTART_LIST_BODY = {
    "pageNo": 1, "pageSize": 20,
    "cityCode": "",          # 空串 = 全国；填 10 = 只给北京，会漏掉外地演出
    "activityIds": "", "coupon": "", "keyword": "", "organizerId": "",
    "performerId": "", "showStyle": "", "showTime": "", "showType": "",
    "siteId": "", "sortType": "", "themeId": "", "timeRange": "",
    "tourId": "", "type": "", "tag": "",
}


def _showstart_events_from_api(items: list) -> list:
    """activity/list 返回的 result 列表 → [ShowEvent]。"""
    events = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        eid = str(it.get("id") or "").strip()
        title = str(it.get("title") or "").strip()
        if not eid or not title:
            continue
        events.append(ShowEvent(
            platform="showstart", platform_cn="秀动",
            event_id=eid,
            title=title,
            artists=str(it.get("performers") or ""),
            city=str(it.get("cityName") or ""),
            venue=str(it.get("siteName") or ""),
            show_time=str(it.get("showTime") or ""),
            price_range=str(it.get("price") or ""),
            status="已售罄" if str(it.get("soldOut") or "") == "1" else "",
            cover=str(it.get("poster") or ""),
            url=f"https://www.showstart.com/event/{eid}",
        ))
    return events


def _showstart_api_search(keyword: str, pages: int = 1, log=None) -> tuple:
    """秀动关键词搜索（Web 客户端接口）→ ([ShowEvent], totalCount)。

    秀动已把演出列表改成纯客户端渲染：`/event/list?keyword=` 的 SSR HTML
    不再内嵌任何演出卡片（只剩城市/风格字典），真实数据来自
    `POST /api/web/activity/list`，且请求头必须带 crpsign/cusid/cusat/
    crrtraceid 等签名（前端 axios 拦截器生成）。HTTP 直调只能拿到
    「参数不全」，所以这里必须借助真实浏览器。

    做法：Playwright 打开一次列表页拿到 Nuxt 运行时，再复用
    `window.$nuxt.$axios` 发请求——拦截器自动补签名，等价于站内搜索框。
    """
    from toolbox.browser_process import sync_playwright

    keyword = (keyword or "").strip()
    if not keyword:
        return [], 0

    events: list = []
    total = 0
    with sync_playwright(
            timeout=httpx.browser_timeout(cap=httpx.BROWSER_CHANNEL_SECONDS)) as p:
        browser = pw_launch(p, headless=True, args=[
            "--disable-blink-features=AutomationControlled", "--no-sandbox"])
        try:
            ctx = browser.new_context(
                user_agent=UA, viewport={"width": 1400, "height": 900},
                locale="zh-CN", timezone_id="Asia/Shanghai")
            page = ctx.new_page()
            page.goto(_SHOWSTART_LIST_PAGE, wait_until="domcontentloaded",
                      timeout=12000)
            page.wait_for_timeout(1200)
            if not page.evaluate("!!(window.$nuxt && window.$nuxt.$axios)"):
                raise RuntimeError("秀动页面 axios 未就绪（页面结构可能再变）")
            for pg_no in range(1, max(1, pages) + 1):
                body = dict(_SHOWSTART_LIST_BODY)
                body["pageNo"] = pg_no
                body["keyword"] = keyword
                # 页面内请求必须有超时：接口不响应时 evaluate 会一直等，
                # 驱动超时后异常也无法安全回收。
                data = page.evaluate(
                    """async (arg) => {
                        const r = await Promise.race([
                            window.$nuxt.$axios.post('/web/activity/list', arg.body),
                            new Promise((_, reject) =>
                                setTimeout(() => reject(new Error('timeout')), arg.ms))]);
                        return r.data || {};
                    }""", {"body": body, "ms": 8000})
                if not isinstance(data, dict) or str(data.get("state")) != "1":
                    raise RuntimeError("秀动搜索需浏览器验证，请稍后重试或粘贴演出链接")
                res = data.get("result") or {}
                total = int(res.get("totalCount") or 0)
                pg_events = _showstart_events_from_api(res.get("result") or [])
                events.extend(pg_events)
                if len(pg_events) < 20 or len(events) >= total:
                    break
        finally:
            browser.close()
    if log:
        log(f"  秀动接口命中 {len(events)} 场（total={total}）")
    return events, total


def _showstart_search_keyword_ssr(keyword: str, log=None) -> list:
    """秀动关键词搜索（旧 HTTP SSR 解析，已失效，仅作无浏览器环境兜底）。

    2025 年底秀动把列表页改成客户端渲染后，`/event/list?keyword=` 的 SSR
    HTML 里已经没有演出卡片（恒返回 0 条），保留此函数只为 Playwright
    不可用时给出「通道不可用」的明确报错。
    """
    from urllib.parse import quote

    keyword = (keyword or "").strip()
    if not keyword:
        return []
    html = _showstart_get(f"/event/list?keyword={quote(keyword)}")
    card_re = re.compile(
        r'<a href="(/event/\d+)"[^>]*>.*?<div class="title"[^>]*>(.*?)</div>'
        r'.*?<div class="artist"[^>]*>(.*?)</div>'
        r'.*?<div class="price"[^>]*>.*?<span[^>]*>(.*?)</span>'
        r'.*?<div class="time"[^>]*>(.*?)</div>'
        r'.*?<div class="addr"[^>]*>(.*?)</div>', re.S)
    events = []
    for m in card_re.finditer(html):
        url, name, performers, price, stime, addr = m.groups()
        addr_s = _strip_tags(addr)
        vm = re.match(r"\[([^\]]+)\]\s*(.*)", addr_s)
        city = vm.group(1) if vm else ""
        venue = vm.group(2).strip() if vm else addr_s
        events.append(ShowEvent(
            platform="showstart", platform_cn="秀动",
            event_id=url.split("/")[-1],
            title=_strip_tags(name),
            artists=_strip_tags(performers).replace("艺人：", ""),
            city=city,
            venue=venue,
            show_time=_strip_tags(stime).replace("时间：", ""),
            price_range=_strip_tags(price),
            url=f"https://www.showstart.com{url}",
        ))
    return events


def _showstart_artist_from_response(data, keyword: str, log=None) -> tuple:
    """解析 /web/performer/list 响应 → (艺人ID, 艺人名)。"""
    if not isinstance(data, dict) or str(data.get("state")) != "1":
        if log:
            log(f"  秀动艺人搜索异常: {str(data)[:120]}")
        return "", ""
    rows = ((data.get("result") or {}).get("result") or [])
    picked = _pick_artist(rows, keyword)
    if log and not picked[0]:
        log(f"  秀动未匹配到艺人：{keyword}")
    return picked


def _showstart_search_artist(keyword: str, log=None) -> tuple:
    """秀动艺人搜索 → (艺人ID, 艺人名)；无命中返回 ("", "")。

    艺人列表页同样是客户端渲染，真实接口为 POST /web/performer/list，
    需前端签名头；复用页面 $nuxt.$axios 调一次（返回 id/name/activityNum）。
    """
    from toolbox.browser_process import sync_playwright

    keyword = (keyword or "").strip()
    if not keyword:
        return "", ""
    with sync_playwright(
            timeout=httpx.browser_timeout(cap=httpx.BROWSER_CHANNEL_SECONDS)) as p:
        browser = pw_launch(p, headless=True, args=[
            "--disable-blink-features=AutomationControlled", "--no-sandbox"])
        try:
            ctx = browser.new_context(
                user_agent=UA, viewport={"width": 1400, "height": 900},
                locale="zh-CN", timezone_id="Asia/Shanghai")
            page = ctx.new_page()
            page.goto("https://www.showstart.com/artist/list",
                      wait_until="domcontentloaded", timeout=12000)
            page.wait_for_timeout(1200)
            if not page.evaluate("!!(window.$nuxt && window.$nuxt.$axios)"):
                raise RuntimeError("秀动艺人页 axios 未就绪（页面结构可能再变）")
            data = page.evaluate(
                """async (arg) => {
                    const r = await Promise.race([
                        window.$nuxt.$axios({
                            url: '/web/performer/list', method: 'post',
                            params: {searchKeyword: arg.kw, styleId: '',
                                     pageNo: 1, pageSize: 12}}),
                        new Promise((_, reject) =>
                            setTimeout(() => reject(new Error('timeout')), arg.ms))]);
                    return r.data || {};
                }""", {"kw": keyword, "ms": 8000})
            if not isinstance(data, dict) or str(data.get("state")) != "1":
                raise RuntimeError("秀动搜索需浏览器验证，请稍后重试或粘贴演出链接")
        finally:
            browser.close()
    return _showstart_artist_from_response(data, keyword, log=log)


def _showstart_search_keyword(keyword: str, log=None) -> list:
    """秀动关键词搜索 → [ShowEvent]（走 Web 客户端接口，需浏览器）。

    接口必须带前端签名头，HTTP 直调只会拿到「参数不全」，因此主通道是
    Playwright + 页面内的 $nuxt.$axios（详见 _showstart_api_search）。
    Playwright 不可用或接口异常时退回旧 SSR 解析（恒为 0，但不会崩）。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    try:
        events, _total = _showstart_api_search(keyword, log=log)
        return events
    except httpx.TicketCancelled:
        raise
    except Exception as e:
        if log:
            log(f"  秀动接口通道失败，退回 SSR 解析: {str(e)[:100]}")
        return _showstart_search_keyword_ssr(keyword, log=log)


def _merge_events(*groups) -> list:
    """合并多组演出并按平台+ID去重（保持先后顺序）。"""
    seen = set()
    out = []
    for group in groups:
        for ev in group or []:
            if ev.event_id:
                key = (ev.platform, ev.event_id)
            else:
                key = (ev.platform, ev.title[:30], ev.show_time or "")
            if key in seen:
                continue
            seen.add(key)
            out.append(ev)
    return out


def _channel_failure(exc) -> str:
    """通道异常 → 界面短提示；驱动/预算超时统一归为「超时已跳过」。"""
    text = str(exc)
    lowered = text.lower()
    for token in ("超过安全上限", "超过总时长", "超过总资源", "timeout", "超时"):
        if token in text or token in lowered:
            return "超时已跳过"
    return f"失败: {text[:80]}"


def _damai_scope_events(keyword: str, scope: str, artist_id: str, diag: dict) -> list:
    """按查询范围取大麦演出：recent=关键词在售列表；all=艺人页含历史。"""
    if scope == "recent":
        did = ""
    else:
        did = artist_id or _DAMAI_ARTIST_ID_HINTS.get(keyword) or ""
    browser_events = None
    if scope == "all" and not did:
        try:
            browser_events, artists = _damai_browser_search(keyword)
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            diag["damai"] = _channel_failure(e)
            return []
        did, _name = _pick_artist(artists, keyword)
    if did:
        try:
            _name, evts = parse_damai_artist(did)
            if browser_events:
                evts = _merge_events(evts, browser_events)
            diag["damai"] = len(evts)
            return evts
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            if browser_events is None:
                diag["damai"] = _channel_failure(e)
                return []
            diag["damai"] = f"艺人页失败，已退回关键词: {str(e)[:50]}"
    if browser_events is None:
        try:
            browser_events = _damai_search_keyword(keyword)
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            diag["damai"] = _channel_failure(e)
            return []
    if scope == "recent":
        browser_events = _filter_recent(browser_events)
    diag["damai"] = len(browser_events) if browser_events else "大麦无结果"
    return browser_events


def _showstart_scope_events(keyword: str, scope: str, artist_id: str,
                            diag: dict) -> list:
    """按查询范围取秀动演出：recent=关键词在售列表；all=艺人页含历史。"""
    sid = "" if scope == "recent" else (
        artist_id or _SHOWSTART_ARTIST_ID_HINTS.get(keyword) or "")
    artist_err = ""
    if scope == "all" and not sid:
        try:
            sid, _name = _showstart_search_artist(keyword)
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            artist_err = _channel_failure(e)
    if sid:
        try:
            evts = parse_showstart_artist(sid)
            diag["showstart"] = len(evts)
            return evts
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            artist_err = f"艺人页失败: {str(e)[:50]}"
    try:
        evts = _showstart_search_keyword(keyword)
    except httpx.TicketCancelled:
        raise
    except Exception as e:
        diag["showstart"] = _channel_failure(e)
        return []
    if scope == "recent":
        evts = _filter_recent(evts)
    if evts:
        diag["showstart"] = len(evts)
    elif artist_err:
        diag["showstart"] = artist_err
    else:
        diag["showstart"] = "秀动全国无在售演出"
    return evts


def search_tickets_by_keyword(keyword: str, *,
                              platform: str = "all",
                              damai_artist_id: str = "",
                              showstart_artist_id: str = "",
                              scope: str = "all", platforms=None,
                              cancelled=None, progress=None) -> tuple:
    """跨平台统一关键词搜索 → ([ShowEvent], {platform: error_or_count})。

    platform: 'all' | 'bilibili' | 'damai' | 'showstart' —— 多平台时分别走各平台通道
    platforms: 允许请求的平台列表；提供时优先于旧单平台参数，None 兼容旧调用。
    scope: 'all'（含历史）| 'recent'（只在售/即将开演）
    cancelled: 可选无参回调，返回 True 时尽快中断（界面「停止」用）。
    progress: 可选单参回调，接收当前通道的简述，用于界面分阶段提示。

    平台特性：
    - B站会员购：纯 API 关键词搜索，**无需登录**，覆盖率最高；结果含历史
            项目，近期范围按日期过滤，所有范围原样保留
    - 大麦：recent 走游客 Playwright 关键词搜索；all 先按关键词搜艺人，
            再用艺人页通道取含历史的完整列表（显式 damai_artist_id / 映射表优先）
    - 秀动：recent 走 Web 客户端接口 activity/list（只在售）；all 先按关键词
            搜艺人（POST /web/performer/list），再走艺人页 SSR（含历史演出），
            显式 showstart_artist_id / 映射表优先

    失败时不抛错，会把错误信息塞到第二项 dict 里，方便 UI 多平台结果汇总展示；
    用户主动停止时抛 TicketCancelled，由调用方按「已停止」处理。
    """
    with httpx.scope(cancelled=cancelled):
        return _search_tickets_by_keyword(
            keyword, platform=platform, damai_artist_id=damai_artist_id,
            showstart_artist_id=showstart_artist_id, scope=scope,
            platforms=platforms, progress=progress)


def _search_tickets_by_keyword(keyword: str, *,
                               platform: str = "all",
                               damai_artist_id: str = "",
                               showstart_artist_id: str = "",
                               scope: str = "all", platforms=None,
                               progress=None) -> tuple:
    selected = normalize_ticket_platforms(
        None if platform == "all" else [platform]
    ) if platforms is None else normalize_ticket_platforms(platforms)
    keyword = (keyword or "").strip()
    if not keyword:
        return [], {"_error": "请输入关键词"}
    scope = "recent" if scope == "recent" else "all"

    results: list = []
    diag: dict = {}

    def report(text):
        if progress is None:
            return
        try:
            progress(text)
        except Exception:
            pass

    # 1. B 站会员购（主路径，API 关键词搜索）
    if "bilibili" in selected:
        report("正在查询 B站会员购…")
        try:
            bili = search_bilibili_show(keyword)
            if scope == "recent":
                bili = _filter_recent(bili)
            results.extend(bili)
            diag["bilibili"] = len(bili)
        except httpx.TicketCancelled:
            raise
        except Exception as e:
            diag["bilibili"] = _channel_failure(e)

    # 2. 大麦
    if "damai" in selected:
        report("正在查询大麦…")
        results.extend(_damai_scope_events(keyword, scope, damai_artist_id, diag))

    # 3. 秀动
    if "showstart" in selected:
        report("正在查询秀动…")
        results.extend(_showstart_scope_events(
            keyword, scope, showstart_artist_id, diag))

    # 去重（按 platform + event_id + title 前缀）
    seen = set()
    unique = []
    for ev in results:
        # 构造唯一 key：event_id 优先，否则 title + show_time
        key = (ev.platform, ev.event_id or "") or (
            (ev.platform, ev.title[:30], ev.show_time or ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(ev)
    return unique, diag


# ==================== 图片下载 ====================

def _safe_folder_name(s: str, maxlen: int = 40) -> str:
    """演出标题 → 合法目录名（统一走 toolbox.utils.sanitize_filename）。"""
    from toolbox.utils import sanitize_filename
    return sanitize_filename(str(s or ""), maxlen, "未命名", collapse_ws=False)


def _img_ext(url: str) -> str:
    m = re.search(r"\.(jpe?g|png|webp|gif)(?:[?~]|$)", url, re.I)
    return "." + m.group(1).lower().replace("jpeg", "jpg") if m else ".jpg"


_REFERER_BY_HOST = (
    ("hdslb.com", "https://show.bilibili.com/"),
    ("damai.cn", "https://m.damai.cn/"),
    ("alicdn.com", "https://m.damai.cn/"),
    ("showstart.com", "https://www.showstart.com/"),
)


def _download_images(urls: list, folder: Path, prefix: str, log=None) -> list:
    """下载图片到目录（失败跳过不致命），返回本地路径列表。"""
    if not urls:
        return []
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i, u in enumerate(urls, 1):
        if not u:
            continue
        if u.startswith("//"):
            u = "https:" + u
        # 秀动缩略参数（?imageMogr2/thumb）去掉拿原图
        if "imageMogr2" in u:
            u = u.split("?")[0]
        referer = ""
        for host, ref in _REFERER_BY_HOST:
            if host in u:
                referer = ref
                break
        path = folder / f"{prefix}{i:02d}{_img_ext(u)}"
        try:
            r = httpx.get(u, timeout=30, follow_redirects=True,
                          headers={"User-Agent": UA,
                                   **({"Referer": referer} if referer else {})})
            r.raise_for_status()
            if len(r.content) < 2000:
                raise RuntimeError("内容过小疑似防盗链占位图")
            path.write_bytes(r.content)
            out.append(str(path))
        except Exception as e:
            if log:
                log(f"图片下载失败 {u[-40:]}: {str(e)[:40]}")
    return out


def save_latest_events(events, base_dir=None) -> str:
    """Save schema-1 derived ticket cache through its shared native owner."""
    from toolbox.ticket_store import save_latest, public_data
    rows = list(events or [])
    if len(rows) > 300:
        raise ValueError('票务缓存超过条目预算')
    return save_latest([public_data(event.to_dict()) for event in rows], base=base_dir)



@httpx.bounded
def download_event_images(ev: ShowEvent, base_dir, log=None, *, on_result=None) -> ShowEvent:
    """Download selected-event images through the bounded ticket native owner."""
    from toolbox.ticket_store import download_assets
    groups = {
        'cover': [ev.cover] if ev.cover else [], 'poster': [ev.poster] if ev.poster else [],
        'images': list(ev.images), 'seat': list(ev.seat_images),
        'guests': [url for guest in ev.guests_detail for url in
                   (guest.get('头像'), guest.get('艺人海报')) if url],
        'venue': [ev.venue_image] if ev.venue_image else [],
    }
    result = download_assets(groups, base=base_dir, metadata=ev.to_dict())
    ev.image_dir = str(Path(base_dir) / result['folder'])
    for field_name, group in (('local_cover', 'cover'), ('local_poster', 'poster'),
                         ('local_images', 'images'), ('local_seat', 'seat'),
                         ('local_guests', 'guests'), ('local_venue', 'venue')):
        setattr(ev, field_name, [str(Path(base_dir) / name) for name in result['groups'][group]])
    if on_result:
        on_result(result)
    if log:
        log(f"图片下载完成：{result['saved']} 张，{result['failed']} 张未完成")
    return ev

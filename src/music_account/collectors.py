"""五个音乐平台账号/歌手数据采集器。

网易云使用固定账号快照和受控 HTTPS，拒绝后停止；其余平台保留原回退流程。

平台与目标：
- 网易云 netease：用户(user) / 歌手(artist)
- QQ音乐 qq：歌手(singer mid)
- 酷狗 kugou：歌手(singerid)
- 酷我 kuwo：歌手(rid)
- 5sing fivesing：用户(uid)

统一 record 字段：platform, kind, name, fans, following, listens, songs,
albums, mvs, works, sign, region, birthday, extra, avatar, url, error。

Cookie 是账号凭据，能不用就不用（降低风控/封号风险）；
其余平台仅在游客方式不可用时按原流程接入登录态。
"""

import hashlib
import json
import random
import re
import ssl
import time

import httpx

from toolbox.browser import launch as pw_launch

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
             "Mobile/15E148 Safari/604.1")

# 酷狗 openapi 签名盐（抓包自 m.kugou.com，2026-08 验证有效）
KG_SALT = "NVPh5oo715z5DIWAeQlhMDsWXXQV4hwt"

# 网易云省份代码（GB/T 2260 前两位；7 位自定义码如 1000000 不在表内 → 留空）
NE_PROVINCES = {
    "11": "北京", "12": "天津", "13": "河北", "14": "山西", "15": "内蒙古",
    "21": "辽宁", "22": "吉林", "23": "黑龙江", "31": "上海", "32": "江苏",
    "33": "浙江", "34": "安徽", "35": "福建", "36": "江西", "37": "山东",
    "41": "河南", "42": "湖北", "43": "湖南", "44": "广东", "45": "广西",
    "46": "海南", "50": "重庆", "51": "四川", "52": "贵州", "53": "云南",
    "54": "西藏", "61": "陕西", "62": "甘肃", "63": "青海", "64": "宁夏",
    "65": "新疆", "71": "台湾", "81": "香港", "82": "澳门",
}

from toolbox.platform_names import MUSIC_PLATFORM_NAMES as PLATFORM_NAMES


def _client(referer, cookie="", ua=UA, timeout=15):
    headers = {"User-Agent": ua, "Referer": referer}
    if cookie:
        headers["Cookie"] = cookie
    return httpx.Client(timeout=timeout, headers=headers, follow_redirects=True)


def _bd_date(ms):
    """毫秒时间戳 → 'YYYY-MM-DD'，异常返回 ''。"""
    try:
        from datetime import datetime
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OSError, OverflowError):
        return ""


def _int(v):
    """宽容整数化：'1.2万'/12300.0/'12,300' → int，失败返回 None。"""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().replace(",", "")
    m = re.match(r"^([\d.]+)\s*万$", s)
    if m:
        return int(float(m.group(1)) * 10000)
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return None


def _ne_region(province, city=""):
    """网易云 province/city 代码 → 省名（仅标准 6 位 GB 码）。"""
    if not province:
        return ""
    p = str(province)
    if len(p) == 6 and p[:2] in NE_PROVINCES:
        return NE_PROVINCES[p[:2]]
    return ""


# ==================== 网易云 ====================

_NE_BODY_BYTES = 1024 * 1024
_NE_TOTAL_SECONDS = 30


class _NetEaseRejected(ValueError):
    """Terminal refusal; never authorizes browser or credential fallback."""


def _netease_id(value):
    if type(value) not in (str, int):
        raise _NetEaseRejected("网易云账号标识无效")
    result = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,19}", result):
        raise _NetEaseRejected("网易云账号标识无效")
    return result


def _netease_cookie():
    try:
        from auth import get_cookie
        value = get_cookie("netease")
        if (type(value) is not str or len(value) > 16384
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise ValueError
        value.encode("latin-1")
        return value
    except Exception:
        raise _NetEaseRejected("网易云账号状态无法安全确认") from None


def _netease_json(data):
    def pairs(items):
        # 重复键按 JSON 常规语义「后者覆盖」，不再整包拒绝：
        # 网易云响应里出现重复键时，整页指标会因此被判"结构无效"。
        result = {}
        for key, value in items:
            result[key] = value
        return result
    def integer(value):
        if len(value) > 20:
            raise ValueError("int-too-long")
        return int(value)
    def invalid(_value):
        raise ValueError("json-constant")
    def decimal(value):
        # 网易云的 user/detail 里会出现浮点数；只要有限值就接受，
        # 非有限值（NaN/Inf）仍然拒绝（JSON 里不该出现）。
        if len(value) > 40:
            raise ValueError("float-too-long")
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError("float-nonfinite")
        return number
    def tree(value, depth=0):
        budget[0] += 1
        if depth > 12 or budget[0] > 12000:
            raise ValueError
        if type(value) is dict:
            for key, child in value.items():
                if type(key) is not str or len(key) > 128:
                    raise ValueError
                tree(child, depth + 1)
        elif type(value) is list:
            if len(value) > 2000:
                raise ValueError
            for child in value:
                tree(child, depth + 1)
        elif type(value) is str and len(value) > 4096:
            raise ValueError
    budget = [0]
    try:
        result = json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs,
                            parse_int=integer, parse_float=decimal, parse_constant=invalid)
    except Exception as exc:
        # 只报异常类别、偏移、字节数与首字节，不输出响应内容。
        head = data[:1]
        pos = getattr(exc, "pos", "")
        where = ("@%s" % pos) if isinstance(pos, int) else ""
        raise _NetEaseRejected(
            "网易云接口响应结构无效（解析失败：%s%s%s；%d 字节，首字节=%s）"
            % (type(exc).__name__, (":" + str(exc)[:40]) if str(exc) else "",
               where, len(data or b""),
               head.hex() if head else "空")) from None
    try:
        tree(result)
    except Exception:
        raise _NetEaseRejected("网易云接口响应结构无效（规模超出校验上限）") from None
    if type(result) is not dict:
        raise _NetEaseRejected("网易云接口响应结构无效（顶层不是对象）")
    if type(result.get("code")) is not int:
        raise _NetEaseRejected(
            "网易云接口响应结构无效（code 类型=%s，顶层键=%d）"
            % (type(result.get("code")).__name__, len(result)))
    if result["code"] != 200:
        raise _NetEaseRejected("网易云暂时拒绝访问（code=%d）" % result["code"])
    return result


def _netease_profile(data, pid, kind):
    key = "artist" if kind == "artist" else "profile"
    value = data.get(key)
    identity = "id" if kind == "artist" else "userId"
    if type(value) is not dict or _netease_id(value.get(identity)) != pid:
        raise _NetEaseRejected("网易云返回的账号身份不一致")
    numbers = ("musicSize", "albumSize", "mvSize", "accountId") if kind == "artist" else (
        "followeds", "follows", "playlistCount", "province", "city", "eventCount")
    for field in numbers:
        item = value.get(field)
        if item is not None and (type(item) is not int or not 0 <= item <= 10**15):
            raise _NetEaseRejected("网易云接口字段类型无效")
    for field in ("name", "nickname", "signature", "briefDesc", "artistName", "avatarUrl", "picUrl", "img1v1Url"):
        item = value.get(field)
        if item is not None and (type(item) is not str or len(item) > 4096
                or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in item)):
            raise _NetEaseRejected("网易云接口字段类型无效")
    for field in ("level", "listenSongs"):
        item = data.get(field)
        if item is not None and (type(item) is not int or not 0 <= item <= 10**15):
            raise _NetEaseRejected("网易云接口字段类型无效")
    birthday = value.get("birthday")
    if birthday is not None and (type(birthday) is not int or not -3*10**12 <= birthday <= 253402214399000):
        raise _NetEaseRejected("网易云接口字段类型无效")
    alias = value.get("alias", [])
    if type(alias) is not list or len(alias) > 100 or any(type(item) is not str or len(item) > 500 for item in alias):
        raise _NetEaseRejected("网易云接口字段类型无效")
    return value


class _NetEaseScope:
    def __init__(self, cookie=None, is_cancelled=None):
        if is_cancelled is not None and not callable(is_cancelled):
            raise _NetEaseRejected("网易云取消参数无效")
        self.cancelled = is_cancelled
        self.deadline = time.monotonic() + _NE_TOTAL_SECONDS
        self.requests = 0
        current = _netease_cookie()
        if cookie is not None and (type(cookie) is not str or cookie != current):
            raise _NetEaseRejected("网易云账号状态已变化，请重新采集")
        self.cookie = current
        self.check()

    def check(self):
        if self.cancelled is not None:
            try:
                cancelled = self.cancelled()
            except Exception:
                raise _NetEaseRejected("网易云取消状态无法安全确认") from None
            if type(cancelled) is not bool:
                raise _NetEaseRejected("网易云取消状态无法安全确认")
            if cancelled:
                raise _NetEaseRejected("网易云采集已取消")
        if time.monotonic() >= self.deadline:
            raise _NetEaseRejected("网易云采集超过总时间预算")
        if _netease_cookie() != self.cookie:
            raise _NetEaseRejected("网易云账号状态已变化，请重新采集")

    def get(self, pid, kind):
        from toolbox.quark import download_http as wire
        self.check()
        pid = _netease_id(pid)
        if type(kind) is not str or kind not in ("user", "artist") or self.requests >= 2:
            raise _NetEaseRejected("网易云采集目标或请求预算无效")
        self.requests += 1
        path = f"/api/v1/artist/{pid}" if kind == "artist" else f"/api/v1/user/detail/{pid}"
        connection = raw = None
        def stopped():
            try:
                self.check()
                return False
            except Exception:
                return True
        try:
            addresses = wire._addresses("music.163.com", stopped, self.deadline)
            self.check()
            context = ssl.create_default_context()
            context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection("music.163.com", addresses,
                min(10, max(.01, self.deadline-time.monotonic())), context, stopped, self.deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, stopped, self.deadline)
            self.check()
            connection.putrequest("GET", path, skip_accept_encoding=True)
            headers = {"User-Agent":UA, "Referer":"https://music.163.com/",
                       "Accept":"application/json", "Accept-Encoding":"identity", "Connection":"close"}
            if self.cookie:
                headers["Cookie"] = self.cookie
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            raw = connection.getresponse()
            pairs = raw.getheaders()
            if (len(pairs) > 100 or sum(len(key)+len(value) for key,value in pairs) > 32768
                    or len([key for key,_ in pairs if key.lower() == "content-type"]) != 1):
                raise _NetEaseRejected("网易云响应头无效")
            response = wire.DownloadResponse(connection, raw, stopped, self.deadline)
            if response.status_code != 200:
                raise _NetEaseRejected("网易云暂时拒绝访问" if response.status_code in (401,403,429)
                                       else "网易云响应状态无效")
            if response.headers.get("content-type", "").split(";",1)[0].strip().lower() not in {
                    "application/json", "text/json"}:
                raise _NetEaseRejected("网易云响应类型无效")
            if response.content_length is not None and response.content_length > _NE_BODY_BYTES:
                raise _NetEaseRejected("网易云响应超过大小预算")
            data = bytearray()
            for chunk in response.iter_content(65536):
                self.check()
                if len(data) + len(chunk) > _NE_BODY_BYTES:
                    raise _NetEaseRejected("网易云响应超过大小预算")
                data.extend(chunk)
            self.check()
            result = _netease_json(bytes(data))
            _netease_profile(result, pid, kind)
            self.check()
            return result
        except _NetEaseRejected:
            raise
        except Exception:
            self.check()
            raise _NetEaseRejected("网易云连接或响应未能安全完成") from None
        finally:
            wire._close_transport(connection, raw)


def _netease_user_fields(c, acc_id, rec, extras):
    """歌手关联的用户账号 → 粉丝/关注/生日/地区（artist 也走这里补字段）。"""
    prof = c.get(_netease_id(acc_id), "user")["profile"]
    if prof.get("followeds") is not None:
        rec["fans"] = _int(prof.get("followeds"))
    if prof.get("follows") is not None:
        rec["following"] = _int(prof.get("follows"))
    bd = _bd_date(prof.get("birthday"))
    if bd:
        rec["birthday"] = bd
    region = _ne_region(prof.get("province"), prof.get("city"))
    if region:
        rec["region"] = region
    if not rec.get("sign") and prof.get("signature"):
        rec["sign"] = prof.get("signature")
    if prof.get("artistName"):
        extras.append(f"音乐人：{prof['artistName']}")


def _netease_http(pid, kind, cookie=None, *, is_cancelled=None):
    pid = _netease_id(pid)
    if type(kind) is not str or kind not in ("", "user", "artist"):
        raise _NetEaseRejected("网易云账号类型无效")
    c = _NetEaseScope(cookie, is_cancelled)
    try:
        if kind == "artist":
            d = c.get(pid, "artist")
            artist = d["artist"]
            rec = {
                "platform": "netease", "kind": "artist", "pid": pid,
                "name": artist.get("name") or "",
                "songs": _int(artist.get("musicSize")),
                "albums": _int(artist.get("albumSize")),
                "mvs": _int(artist.get("mvSize")),
                "sign": artist.get("briefDesc") or "",
                "avatar": artist.get("picUrl") or artist.get("img1v1Url") or "",
                "url": f"https://music.163.com/#/artist?id={pid}",
            }
            extras = []
            alias = artist.get("alias") or []
            if alias:
                extras.append("别名：" + "、".join(str(a) for a in alias[:3]))
            # 作品数 = 单曲+专辑+MV（网易云无独立"作品"统计）
            works = sum(v for v in (rec.get("songs"), rec.get("albums"),
                                    rec.get("mvs")) if v)
            if works:
                rec["works"] = works
            # 歌手关联的用户账号：粉丝/关注/生日/地区（游客可读）
            acc_id = artist.get("accountId")
            if acc_id:
                _netease_user_fields(c, acc_id, rec, extras)
            if extras:
                rec["extra"] = "；".join(extras)
            c.check()
            return rec

        d = c.get(pid, "user")
        prof = d["profile"]
        rec = {
            "platform": "netease", "kind": "user", "pid": pid,
            "name": prof.get("nickname") or "",
            "fans": _int(prof.get("followeds")),
            "following": _int(prof.get("follows")),
            "works": _int(prof.get("playlistCount")),
            "sign": prof.get("signature") or "",
            "region": _ne_region(prof.get("province"), prof.get("city")),
            "level": _int(d.get("level")),
            "avatar": prof.get("avatarUrl") or "",
            "url": f"https://music.163.com/#/user/home?id={pid}",
        }
        bd = _bd_date(prof.get("birthday"))
        if bd:
            rec["birthday"] = bd
        extras = []
        if prof.get("artistName"):
            extras.append(f"音乐人：{prof['artistName']}")
        if _int(d.get("listenSongs")):
            extras.append(f"累计听歌 {d['listenSongs']:,}")
        if _int(prof.get("eventCount")):
            extras.append(f"动态 {prof['eventCount']}")
        if extras:
            rec["extra"] = "；".join(extras)
        c.check()
        return rec
    finally:
        c.cookie = ""


def _netease_playwright(pid, kind):
    """游客 Playwright 兜底：渲染用户/歌手主页提取文本指标。"""
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "netease", "error": "未安装 Playwright 组件"}

    if kind == "artist":
        url = f"https://music.163.com/artist?id={pid}"
    else:
        url = f"https://music.163.com/user/home?id={pid}"
    with sync_playwright() as pw:
        browser = pw_launch(pw, headless=True, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 900},
                                      locale="zh-CN")
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(6000)
            text = ""
            for f in page.frames:
                try:
                    t = f.evaluate("document.body.innerText")
                except Exception:
                    continue
                if t and len(t) > len(text):
                    text = t
            if not text or len(text) < 50:
                return {"platform": "netease", "error": "页面未渲染出内容"}
            rec = {"platform": "netease", "kind": kind or "user", "pid": pid, "url": url}
            m = re.search(r"粉丝[^\d\n]{0,10}([\d,]+)", text)
            if m:
                rec["fans"] = _int(m.group(1))
            m = re.search(r"关注[^\d\n]{0,10}([\d,]+)", text)
            if m:
                rec["following"] = _int(m.group(1))
            m = re.search(r"(?:歌曲|单曲)[^\d\n]{0,8}([\d,]+)", text)
            if m:
                rec["songs"] = _int(m.group(1))
            m = re.search(r"专辑[^\d\n]{0,8}([\d,]+)", text)
            if m:
                rec["albums"] = _int(m.group(1))
            m = re.search(r"MV[^\d\n]{0,8}([\d,]+)", text)
            if m:
                rec["mvs"] = _int(m.group(1))
            m = re.search(r"地区[：:\s]*([^\s\n]{2,12})", text)
            if m:
                rec["region"] = m.group(1)
            if not (rec.get("fans") or rec.get("songs") or rec.get("following")):
                return {"platform": "netease", "error": "页面未解析到有效数据"}
            return rec
        finally:
            browser.close()


def _collect_netease(pid, kind, *, is_cancelled=None):
    return _netease_http(pid, kind, is_cancelled=is_cancelled)


# ==================== QQ音乐 ====================

def _qq_desc(c, mid, rec, extras):
    """歌手简介接口（XML）：生日/国籍/出生地/职业等基本资料。

    format=json 已死（"no supply"），format=xml 游客仍可用；
    部分歌手未填基本资料 → basic 为空，属正常。
    """
    try:
        r = c.get("https://c.y.qq.com/splcloud/fcgi-bin/fcg_get_singer_desc.fcg",
                  params={"singermid": mid, "utf8": 1, "format": "xml",
                          "outCharset": "utf-8"})
        xml = r.text or ""
    except Exception:
        return
    items = {}
    for m in re.finditer(r"<key><!\[CDATA\[(.*?)\]\]></key>"
                         r"<value><!\[CDATA\[(.*?)\]\]></value>", xml, re.S):
        items[m.group(1).strip()] = m.group(2).strip()
    if items.get("生日"):
        rec["birthday"] = items["生日"]
    region = " ".join(x for x in (items.get("国籍"), items.get("出生地")) if x)
    if region:
        rec["region"] = region
    for label, key in [("职业", "职业"), ("星座", "星座"), ("身高", "身高"),
                       ("体重", "体重"), ("语言", "语言"), ("代表作", "代表作")]:
        v = items.get(key)
        if v:
            extras.append(f"{label}：{v[:24]}")


def _qq_http(mid, cookie=""):
    payload = {
        "comm": {"ct": 19, "cv": 0},
        "singer": {
            "module": "music.web_singer_info_svr",
            "method": "get_singer_detail_info",
            "param": {"sort": 5, "singermid": mid, "sin": 0, "num": 1},
        },
    }
    with _client(f"https://y.qq.com/n/ryqq/singer/{mid}", cookie) as c:
        r = c.post("https://u.y.qq.com/cgi-bin/musicu.fcg", json=payload,
                   headers={"Origin": "https://y.qq.com"})
        try:
            d = r.json()
        except ValueError:
            return {"platform": "qq", "error": "接口返回异常（非 JSON）"}

    singer = d.get("singer") or {}
    data = singer.get("data") or {}
    info = data.get("singer_info") or {}
    if not info:
        return {"platform": "qq", "error": f"接口无歌手数据（code={d.get('code')}）"}

    extras = data.get("extras") or []
    listen_count = 0
    for it in extras:
        if isinstance(it, dict):
            listen_count = max(listen_count, _int(it.get("listen_count")) or 0)
    rec = {
        "platform": "qq", "kind": "singer", "pid": mid,
        "name": info.get("name") or "",
        "fans": _int(info.get("fans")),
        "songs": _int(data.get("total_song")),
        "albums": _int(data.get("total_album")),
        "mvs": _int(data.get("total_mv")),
        "listens": listen_count or None,
        "sign": data.get("singer_brief") or "",
        "avatar": f"https://y.gtimg.cn/music/photo_new/T001R300x300M000{mid}.jpg",
        "url": f"https://y.qq.com/n/ryqq/singer/{mid}",
    }
    works = sum(v for v in (rec.get("songs"), rec.get("albums"),
                            rec.get("mvs")) if v)
    if works:
        rec["works"] = works
    extra_list = []
    _qq_desc(c, mid, rec, extra_list)
    if extra_list:
        rec["extra"] = "；".join(extra_list)
    return rec


def _collect_qq(mid, kind):
    cookie = ""
    try:
        from auth import get_cookie
        cookie = get_cookie("qq")
    except Exception:
        pass

    r = _qq_http(mid)
    if not r.get("error"):
        return r
    # QQ 歌手页对游客基本不渲染（SPA 需登录态），跳过 Playwright 直接 Cookie 重试
    if cookie:
        r = _qq_http(mid, cookie=cookie)
        if not r.get("error"):
            return r
    return {"platform": "qq", "error": "游客与 Cookie 方式均失败，请稍后重试"}


# ==================== 酷狗 ====================

def _kg_sign(params, body=None):
    """酷狗 openapi 签名：SALT + 按 key 排序的 'k=v' 拼接 [+ body JSON] + SALT → md5。

    2026-08-30 用用户提供的打卡榜抓包样例验证：
    md5(SALT + "appid=1058clienttime=...clientver=1000dfid=-..." + SALT) 完全吻合。
    """
    parts = [f"{k}={params[k]}" for k in sorted(params) if k != "signature"]
    plain = KG_SALT + "".join(parts)
    if body is not None:
        plain += json.dumps(body, separators=(",", ":"))
    plain += KG_SALT
    return hashlib.md5(plain.encode()).hexdigest()


def _kg_base_params(mid32):
    return {"appid": "1058", "mid": mid32, "uuid": mid32, "dfid": "-",
            "clientver": "1000", "clienttime": str(int(time.time() * 1000)),
            "srcappid": "2919"}


def _kugou_http(sid, cookie=""):
    rec = {"platform": "kugou", "kind": "singer", "pid": str(sid),
           "url": f"https://www.kugou.com/yy/singer/home/{sid}.html"}
    with _client("https://m.kugou.com/", cookie) as c:
        # ① 歌手主页信息（名字/歌曲数/专辑数/MV数/头像）
        try:
            r = c.get("https://gateway.kugou.com/mobilecdn/api/v3/singer/info",
                      params={"singerid": sid})
            d = (r.json().get("data") or {})
            if d.get("singername"):
                rec["name"] = d.get("singername")
                rec["songs"] = _int(d.get("songcount"))
                rec["albums"] = _int(d.get("albumcount"))
                rec["mvs"] = _int(d.get("mvcount"))
                rec.setdefault("sign", d.get("profile") or d.get("intro") or "")
                img = d.get("imgurl") or ""
                rec["avatar"] = img.replace("{size}", "240") if img else ""
        except Exception:
            pass

        # ② openapi 作者信息（粉丝/月听众/地区/生日/短简介，带签名）
        # 结构：data.author_info.{base,extra,singer_info,fans_info}
        # （fans_info 在 author_info 层级下，2026-08-30 修复：曾错读 data 层级致恒空）
        try:
            mid32 = "".join(random.choices("0123456789abcdef", k=32))
            params = _kg_base_params(mid32)
            body = {"author_id": int(sid), "need_song_list": 0, "page": 1, "pagesize": 1}
            params["signature"] = _kg_sign(params, body)
            r = c.post("https://gateway.kugou.com/openapi/v2/union/author/audios",
                       params=params,
                       content=json.dumps(body, separators=(",", ":")),
                       headers={"Content-Type": "application/json"})
            data = r.json().get("data") or {}
            ai = data.get("author_info") or {}
            base = ai.get("base") or {}
            extra = ai.get("extra") or {}
            si = ai.get("singer_info") or {}
            fans_info = ai.get("fans_info") or {}
            if base.get("author_name"):
                rec["name"] = base["author_name"]
            if si.get("songcount"):
                rec["songs"] = _int(si.get("songcount"))
            if si.get("albumcount"):
                rec["albums"] = _int(si.get("albumcount"))
            if si.get("mvcount"):
                rec["mvs"] = _int(si.get("mvcount"))
            if si.get("intro"):
                rec["sign"] = si.get("intro")
            if fans_info.get("fans") is not None:
                rec["fans"] = _int(fans_info.get("fans"))
            if si.get("month_listener"):
                rec["listens"] = _int(si.get("month_listener"))
            region = " ".join(x for x in (base.get("country"), extra.get("areaname")) if x)
            if region:
                rec["region"] = region
            if base.get("birthday"):
                rec["birthday"] = str(base.get("birthday"))
            if extra.get("short_intro"):
                rec["sign"] = extra["short_intro"]
            kg_extras = []
            if si.get("year_listener"):
                kg_extras.append(f"年听众 {int(si['year_listener']):,}")
            if si.get("charge_video_count"):
                kg_extras.append(f"付费视频 {si['charge_video_count']}")
            if kg_extras:
                rec["extra"] = "；".join(kg_extras)
        except Exception:
            pass

        # ③ 打卡榜接口（带签名）：粉丝数兜底（data.fans_count）
        if not rec.get("fans"):
            try:
                mid32 = "".join(random.choices("0123456789abcdef", k=32))
                params = _kg_base_params(mid32)
                params.update({"singer_id": str(sid), "rank_type": "1", "limit": "100"})
                params["signature"] = _kg_sign(params)
                r = c.get("https://gateway.kugou.com/singerdiscuss/v3/discuss/"
                          "get_fans_attendance_rank", params=params)
                fc = ((r.json().get("data") or {}).get("fans_count"))
                if fc is not None:
                    rec["fans"] = _int(fc)
            except Exception:
                pass

    if not rec.get("name"):
        return {"platform": "kugou", "error": "接口无歌手数据（可能歌手ID无效）"}
    works = sum(v for v in (rec.get("songs"), rec.get("albums"),
                            rec.get("mvs")) if v)
    if works:
        rec["works"] = works
    return rec


def _kugou_playwright(sid):
    """游客 Playwright 兜底：渲染 m.kugou.com 歌手页提取粉丝/月听众。"""
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "kugou", "error": "未安装 Playwright 组件"}

    with sync_playwright() as pw:
        browser = pw_launch(pw, headless=True, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(user_agent=MOBILE_UA, viewport={"width": 390, "height": 844},
                                      locale="zh-CN", is_mobile=True, has_touch=True)
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.goto(f"https://m.kugou.com/singer/{sid}",
                      wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(6000)
            try:
                text = page.evaluate("document.body.innerText")
            except Exception:
                text = ""
            if not text or len(text) < 50:
                return {"platform": "kugou", "error": "页面未渲染出内容"}
            rec = {"platform": "kugou", "kind": "singer", "pid": str(sid),
                   "url": f"https://www.kugou.com/yy/singer/home/{sid}.html"}
            for pat, key in [(r"粉丝[^\d\n]{0,8}([\d.万亿]+)", "fans"),
                             (r"月听众[^\d\n]{0,8}([\d.万亿]+)", "listens"),
                             (r"歌曲[^\d\n]{0,8}([\d.万亿]+)", "songs"),
                             (r"专辑[^\d\n]{0,8}([\d.万亿]+)", "albums"),
                             (r"MV[^\d\n]{0,8}([\d.万亿]+)", "mvs")]:
                m = re.search(pat, text)
                if m:
                    rec[key] = _num_cn(m.group(1))
            if not (rec.get("fans") or rec.get("listens") or rec.get("songs")):
                return {"platform": "kugou", "error": "页面未解析到有效数据"}
            return rec
        finally:
            browser.close()


def _num_cn(s):
    """'1.2万'/'3.4亿' → int。"""
    s = str(s).strip().replace(",", "")
    try:
        if s.endswith("亿"):
            return int(float(s[:-1]) * 100000000)
        if s.endswith("万"):
            return int(float(s[:-1]) * 10000)
        return int(float(s))
    except (ValueError, TypeError):
        return None


def _collect_kugou(sid, kind):
    cookie = ""
    try:
        from auth import get_cookie
        cookie = get_cookie("kugou")
    except Exception:
        pass

    r = _kugou_http(sid)
    if not r.get("error"):
        # HTTP 无粉丝/月听众（粉丝接口已下线）→ Playwright 渲染补齐缺失字段
        if not (r.get("fans") or r.get("listens")):
            pw_rec = _kugou_playwright(sid)
            for k, v in pw_rec.items():
                if v and not r.get(k):
                    r[k] = v
        return r
    r = _kugou_playwright(sid)
    if not r.get("error"):
        return r
    if cookie:
        r = _kugou_http(sid, cookie=cookie)
        if not r.get("error"):
            return r
    return {"platform": "kugou", "error": "游客与 Cookie 方式均失败，请稍后重试"}


# ==================== 酷我 ====================

def _split_top_level(s):
    """顶层逗号分割（尊重字符串与括号嵌套），用于 NUXT 实参列表。"""
    parts, buf, depth, in_str, esc = [], [], 0, False, False
    for ch in s:
        if in_str:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            buf.append(ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _kuwo_singer_info(html):
    """从酷我 SSR 页面提取 singerInfo dict，还原 NUXT 压缩变量。

    NUXT 把重复值抽成 IIFE 参数：
    (function(a,b,c,d,e,f){...singerInfo:{birthday:a,country:d,...}}("",0,false,"中国","...","/"))
    旧实现把所有裸标识符一律替换成空串，country/birthday 等真实值全丢（地区恒空的根因）。
    """
    idx = html.find("singerInfo:")
    if idx < 0:
        return None
    s = html.rfind("<script", 0, idx)
    e = html.find("</script>", idx)
    script = html[s:e] if s >= 0 and e > s else html

    varmap = {}
    m = re.search(r"\(function\(([^)]*)\)\{", script)
    tail = script.rstrip().rstrip(";")
    if tail.endswith(")"):
        tail = tail[:-1]
    i = tail.rfind("}(")
    if m and i >= 0:
        args_raw = tail[i + 2:]
        if args_raw.endswith(")"):
            args_raw = args_raw[:-1]
        names = [p.strip() for p in m.group(1).split(",")]
        for name, val in zip(names, _split_top_level(args_raw)):
            varmap[name] = val

    start = html.find("{", idx)
    depth, end = 0, -1
    for j in range(start, len(html)):
        ch = html[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = j + 1
                break
    if end <= start:
        return None
    raw = html[start:end]

    def repl(mo):
        v = mo.group(1)
        return ":" + varmap[v] if v in varmap else ':""'

    raw = re.sub(r":\s*([A-Za-z_$][\w$]*)\s*(?=[,}\]])", repl, raw)
    fixed = re.sub(r"([{,])(\w+)\s*:", r'\1"\2":', raw)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError:
        return None


def _kuwo_http(rid, cookie=""):
    with _client("https://www.kuwo.cn/", cookie) as c:
        r = c.get(f"https://www.kuwo.cn/singer_detail/{rid}")
    html = r.text or ""
    info = _kuwo_singer_info(html)
    if info is None:
        return {"platform": "kuwo", "error": "页面无歌手数据（可能歌手ID无效）"}

    def gv(*keys):
        for k in keys:
            v = info.get(k)
            if v not in (None, "", "-", '""'):
                return v
        return None

    name = gv("name", "artistName")
    if not name:
        return {"platform": "kuwo", "error": "页面无歌手名（可能歌手ID无效）"}
    import html as _html
    desc = ""
    if gv("info"):
        desc = _html.unescape(str(gv("info"))).replace("\xa0", " ").strip()
    rec = {
        "platform": "kuwo", "kind": "singer", "pid": str(rid),
        "name": str(name),
        "fans": _num_cn(gv("artistFans", "fansNum")),
        "songs": _num_cn(gv("musicNum", "songNum")),
        "albums": _num_cn(gv("albumNum")),
        "mvs": _num_cn(gv("mvNum")),
        "sign": desc or str(gv("gener") or ""),
        "avatar": gv("pic300") or gv("pic70") or "",
        "url": f"https://www.kuwo.cn/singer_detail/{rid}",
    }
    region = " ".join(str(x) for x in (gv("country"), gv("birthplace")) if x)
    if region:
        rec["region"] = region
    if gv("birthday"):
        rec["birthday"] = str(gv("birthday"))
    works = sum(v for v in (rec.get("songs"), rec.get("albums"),
                            rec.get("mvs")) if v)
    if works:
        rec["works"] = works
    extras = []
    for label, key in [("性别", "gener"), ("星座", "constellation"), ("身高", "tall"),
                       ("体重", "weight"), ("语言", "language"), ("别名", "aartist")]:
        v = gv(key)
        if v:
            extras.append(f"{label}：{v}")
    if extras:
        rec["extra"] = "；".join(extras)
    return rec


def _kuwo_playwright(rid):
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "kuwo", "error": "未安装 Playwright 组件"}

    with sync_playwright() as pw:
        browser = pw_launch(pw, headless=True, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 900},
                                      locale="zh-CN")
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.goto(f"https://www.kuwo.cn/singer_detail/{rid}",
                      wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(5000)
            try:
                text = page.evaluate("document.body.innerText")
            except Exception:
                text = ""
            if not text or len(text) < 50:
                return {"platform": "kuwo", "error": "页面未渲染出内容"}
            rec = {"platform": "kuwo", "kind": "singer", "pid": str(rid),
                   "url": f"https://www.kuwo.cn/singer_detail/{rid}"}
            for pat, key in [(r"粉丝[^\d\n]{0,8}([\d.万亿]+)", "fans"),
                             (r"(?:歌曲|单曲)[^\d\n]{0,8}([\d.万亿]+)", "songs"),
                             (r"专辑[^\d\n]{0,8}([\d.万亿]+)", "albums"),
                             (r"MV[^\d\n]{0,8}([\d.万亿]+)", "mvs")]:
                m = re.search(pat, text)
                if m:
                    rec[key] = _num_cn(m.group(1))
            if not (rec.get("fans") or rec.get("songs")):
                return {"platform": "kuwo", "error": "页面未解析到有效数据"}
            return rec
        finally:
            browser.close()


def _collect_kuwo(rid, kind):
    cookie = ""
    try:
        from auth import get_cookie
        cookie = get_cookie("kuwo")
    except Exception:
        pass

    r = _kuwo_http(rid)
    if not r.get("error"):
        return r
    r = _kuwo_playwright(rid)
    if not r.get("error"):
        return r
    if cookie:
        r = _kuwo_http(rid, cookie=cookie)
        if not r.get("error"):
            return r
    return {"platform": "kuwo", "error": "游客与 Cookie 方式均失败，请稍后重试"}


# ==================== 5sing ====================

def _fivesing_http(c, uid):
    r = c.get(f"https://5sing.kugou.com/{uid}/default.html")
    html = r.text or ""

    # 数字统计在 <div class="number" id="totalfans"><a href="/{uid}/fans/1.html">1394</a>，
    # 必须锚定 id 后第一个数字（直接全局找 key 会误配 href 里的 uid）
    def num(key):
        m = re.search(rf'id="{key}"[^>]*>\s*(?:<a[^>]*>)?\s*([\d,]+)', html)
        return int(m.group(1).replace(",", "")) if m else None

    name = None
    m = re.search(r'<h1[^>]*>([^<]+)</h1>', html)
    if m:
        name = m.group(1).strip()
    if not name:
        m = re.search(r'class="nick"[^>]*>([^<]+)<', html)
        if m:
            name = m.group(1).strip()
    if not name:
        t = re.search(r"<title>([^<]+)</title>", html)
        if t:
            title = t.group(1).strip().split("_")[0].split("-")[0].strip()
            if title and title not in ("5sing", "中国原创音乐基地"):
                name = title
    if not name and "totalfans" not in html:
        return {"platform": "fivesing", "error": "页面无用户数据（可能用户ID无效）"}

    rec = {
        "platform": "fivesing", "kind": "user", "pid": str(uid),
        "name": name or "",
        "fans": num("totalfans"),
        "following": num("totalfriend"),
        "listens": num("totalrq"),
        "url": f"https://5sing.kugou.com/{uid}/default.html",
    }
    # 个人介绍：<h3>…个人介绍</h3><p>&nbsp;&nbsp; 文本</p>
    m = re.search(r'个人介绍</h3>\s*<p>([^<]{2,300})</p>', html)
    if m:
        import html as _html
        rec["sign"] = _html.unescape(m.group(1)).replace("\xa0", " ").strip()
    # 性别：资料区 sex 图标后的 span（值如"其他"是性别，不是地区；
    # 5sing 主页/资料页已无地区与生日数据，两字段只能留空）
    extras = []
    m = re.search(r'class="lt sex[^"]*"[^>]*>sex</b>\s*'
                  r'<span class="lt">([^<]+)</span>', html)
    if m and m.group(1).strip():
        extras.append(f"性别：{m.group(1).strip()}")
    if extras:
        rec["extra"] = "；".join(extras)
    return rec


def _fivesing_works(c, uid):
    """作品数 = 原创yc + 翻唱fc + 伴奏bz 列表页 SSR 的 '(N首)'。"""
    total = 0
    for sub in ("yc", "fc", "bz"):
        try:
            r = c.get(f"https://5sing.kugou.com/{uid}/{sub}/1.html")
            m = re.search(r"\((\d+)首\)", r.text or "")
            if m:
                total += int(m.group(1))
        except Exception:
            continue
    return total or None


def _fivesing_playwright(uid):
    try:
        from toolbox.browser_process import sync_playwright
    except ImportError:
        return {"platform": "fivesing", "error": "未安装 Playwright 组件"}

    with sync_playwright() as pw:
        browser = pw_launch(pw, headless=True, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 900},
                                      locale="zh-CN")
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.goto(f"https://5sing.kugou.com/{uid}/default.html",
                      wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            try:
                text = page.evaluate("document.body.innerText")
            except Exception:
                text = ""
            if not text or len(text) < 30:
                return {"platform": "fivesing", "error": "页面未渲染出内容"}
            rec = {"platform": "fivesing", "kind": "user", "pid": str(uid),
                   "url": f"https://5sing.kugou.com/{uid}/default.html"}
            for pat, key in [(r"粉丝[^\d\n]{0,8}([\d,]+)", "fans"),
                             (r"关注[^\d\n]{0,8}([\d,]+)", "following"),
                             (r"人气[^\d\n]{0,8}([\d,]+)", "listens")]:
                m = re.search(pat, text)
                if m:
                    rec[key] = _int(m.group(1))
            t = re.search(r"^([^\n]{1,30})的", text)
            if t:
                rec["name"] = t.group(1).strip()
            if not (rec.get("fans") or rec.get("listens")):
                return {"platform": "fivesing", "error": "页面未解析到有效数据"}
            return rec
        finally:
            browser.close()


def _collect_fivesing(uid, kind):
    try:
        with _client("https://5sing.kugou.com/") as c:
            r = _fivesing_http(c, uid)
            if not r.get("error"):
                works = _fivesing_works(c, uid)
                if works:
                    r["works"] = works
                return r
    except Exception:
        pass
    r = _fivesing_playwright(uid)
    if not r.get("error"):
        return r
    # 5sing 无 Cookie 登录通道，游客即全部能力
    return {"platform": "fivesing", "error": "游客方式失败，请稍后重试"}


# ==================== 统一入口 ====================

_COLLECTORS = {
    "netease": _collect_netease,
    "qq": _collect_qq,
    "kugou": _collect_kugou,
    "kuwo": _collect_kuwo,
    "fivesing": _collect_fivesing,
}


def collect(platform, pid, kind="", *, is_cancelled=None):
    """采集一个音乐平台账号/歌手。platform ∈ 五平台，pid 为平台内 ID，
    kind ∈ {"user", "artist", "singer", ""}（空=平台只有一种目标）。"""
    fn = _COLLECTORS.get(platform)
    if not fn:
        return {"platform": platform or "unknown", "error": f"未知平台 {platform}"}
    try:
        if platform == "netease":
            return fn(pid, kind, is_cancelled=is_cancelled)
        return fn(str(pid).strip(), (kind or "").strip())
    except _NetEaseRejected as exc:
        return {"platform": "netease", "error": str(exc)}
    except Exception as e:
        if platform == "netease":
            return {"platform": "netease", "error": "网易云采集未能安全完成"}
        return {"platform": platform, "error": f"采集异常：{e}"}


# ==================== 名称搜索（设置页“搜索账号”用） ====================

def search_account(platform, keyword):
    """按名称搜索平台账号/歌手，返回 [{name, id, kind, url, fans}]。"""
    kw = (keyword or "").strip()
    if not kw:
        return []
    try:
        if platform == "netease":
            return _search_netease(kw)
        if platform == "qq":
            return _search_qq(kw)
        if platform == "kugou":
            return _search_kugou(kw)
        if platform == "kuwo":
            return _search_kuwo(kw)
    except Exception:
        pass
    return []


def _search_netease(kw):
    out = []
    with _client("https://music.163.com/") as c:
        # 歌手优先（音乐人主要形态）
        r = c.get("https://music.163.com/api/search/get/web",
                  params={"type": 100, "s": kw, "limit": 8, "offset": 0})
        for a in (r.json().get("result") or {}).get("artists") or []:
            out.append({
                "name": a.get("name") or "", "id": a.get("id"), "kind": "artist",
                "url": f"https://music.163.com/#/artist?id={a.get('id')}",
                "fans": _int(a.get("fansSize")),
            })
        # 用户
        r = c.get("https://music.163.com/api/search/get/web",
                  params={"type": 1002, "s": kw, "limit": 8, "offset": 0})
        for u in (r.json().get("result") or {}).get("userprofiles") or []:
            out.append({
                "name": u.get("nickname") or "", "id": u.get("userId"), "kind": "user",
                "url": f"https://music.163.com/#/user/home?id={u.get('userId')}",
                "fans": _int(u.get("followeds")),
            })
    return out[:12]


def _search_qq(kw):
    with _client("https://y.qq.com/") as c:
        r = c.get("https://c.y.qq.com/soso/fcgi-bin/client_search_cp",
                  params={"w": kw, "format": "json", "p": 1, "n": 10, "type": 1})
        lst = ((r.json().get("data") or {}).get("song") or {}).get("list") or []
    seen, out = set(), []
    for s in lst:
        for si in s.get("singer") or []:
            mid = si.get("mid")
            if mid and mid not in seen:
                seen.add(mid)
                out.append({
                    "name": si.get("name") or "", "id": mid, "kind": "singer",
                    "url": f"https://y.qq.com/n/ryqq/singer/{mid}", "fans": None,
                })
    return out[:12]


def _search_kugou(kw):
    with _client("https://m.kugou.com/") as c:
        # mobilecdn 走 https 证书不匹配（CN 不含该域名），必须 http
        r = c.get("http://mobilecdn.kugou.com/api/v3/search/singer",
                  params={"keyword": kw, "page": 1, "pagesize": 12, "format": "json"})
        lst = r.json().get("data") or []
    return [{
        "name": s.get("singername") or "", "id": s.get("singerid"), "kind": "singer",
        "url": f"https://www.kugou.com/yy/singer/home/{s.get('singerid')}.html",
        "fans": _int(s.get("fanscount")),
    } for s in lst if s.get("singerid")]


def _search_kuwo(kw):
    with _client("https://www.kuwo.cn/") as c:
        r = c.get("https://www.kuwo.cn/search/searchMusicBykeyWord",
                  params={"vipver": 1, "client": "kt", "ft": "music", "cluster": 0,
                          "strategy": 2012, "encoding": "utf8", "rformat": "json",
                          "mobi": 1, "issubtitle": 1, "show_copyright_off": 1,
                          "pn": 0, "rn": 10, "all": kw})
        lst = r.json().get("abslist") or []
    seen, out = set(), []
    for s in lst:
        rid = s.get("ARTISTID")
        if rid and rid not in seen:
            seen.add(rid)
            out.append({
                "name": s.get("ARTIST") or "", "id": rid, "kind": "singer",
                "url": f"https://www.kuwo.cn/singer_detail/{rid}", "fans": None,
            })
    return out[:12]

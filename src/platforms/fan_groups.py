"""粉丝群 / QQ群公开信息查询：抖音 / 微博 / B站 / QQ群。

QQ群（2026-11 实测）：
  免登录 GET https://qun.qq.com/universal-share/share?ac=1&authKey=...
  - 服务端渲染的 HTML 里含群名、群号、人数（memberCnt / member-count）
  - 免登录只能读「已有分享链接」：authKey/token 按群独立签发，改群号会 err -1/9/10，
    无登录态也无法通过 CreateShare 生成新链接 → 免登录拿不到任意群的人数
  登录   POST https://qun.qq.com/cgi-bin/qun_mgr/get_group_list   （bkn=hash33(skey)）
  - ec=0 即登录态有效（登录状态检测用它），只回已加入群的名字，不含人数
  登录   POST https://qun.qq.com/cgi-bin/group_search/pc_group_search
  - keyword=群号、bkn 有效时返回该群 name / member_num / max_member_num，
    不要求已加入该群（2026-11 实测：未加入的群也能取到人数）
  登录   GET  https://qinfo.clt.qq.com/cgi-bin/qun_info/get_group_info_all
  - 只认自己的会话票据，群网页登录态常被判 no login，仅作备用
  匿名按群号查询：以上登录接口都必须带 skey/bkn，空 bkn 一律 {"ec":4,"em":"user err"}，
  旧版 qun_mgr/search_group 已下线（404）→ 没有可用的免登录按群号接口


抖音（2026-11 实测）：
  GET https://www.douyin.com/aweme/v1/web/im_group_api/list/other/
      ?device_platform=webapp&aid=6383&channel=channel_pc_web
      &sec_owner_uid=<sec_uid>&optional_group_types=["13","18"]
      &ext={"im_group_list_other_sort":"2"}&...&a_bogus=<签名>
  - 游客态返回 blocked，必须带登录 Cookie；a_bogus 由 toolbox/abogus_cli.js 生成
  - 返回 group_id / group_name / group_member_count / entry_limit / group_tags

微博（2026-11 实测）：
  GET https://weibo.com/ajax/profile/sidedetail?uid=<uid>
  - 需登录 Cookie；data.fansgroup.affiliated_groups 里是全部粉丝群
  - 返回 id / no（群号） / name / member_count / max_member / group_url

B站（2026-11 实测）：
  GET https://api.vc.bilibili.com/link_group/v1/member/my_groups?up_mid=<mid>&...
  - 需登录 Cookie；只返回「当前账号已加入」的应援团
  - 网页端没有 UP 全部群的公开列表；已知 group_id 时可查详情/成员

群头像：三平台列表接口都直接返回头像 URL（group_icon / avatar / group_cover），
无需额外请求；查询后自动下载到 <群目录>/头像/，文件名 序号_群名_群ID.ext。
"""

from __future__ import annotations

import base64
import html
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests
from toolbox import fan_groups_http as _http

PLATFORM_LABELS = {"douyin": "抖音", "weibo": "微博", "bilibili": "B站",
                   "qqgroup": "QQ群"}

UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")

# QQ 群官方目录：只存公开群名与群号，不预置任何群分享 token。
# 人数需要每个群各自的 universal-share 分享链接，群号不能代替。
QQ_GROUP_CATALOG = (
    {"name": "【封茗囧菌 青龙宫】", "no": "691575264"},
    {"name": "【封茗囧菌 朱雀宫】", "no": "948877302"},
    {"name": "【封茗囧菌 玄武宫】", "no": "927955571"},
    {"name": "【封茗囧菌 白虎宫】", "no": "653742745"},
    {"name": "【封茗囧菌 应龙宫】", "no": "951080398"},
    {"name": "囧菌直播通知群", "no": "982956634"},
    {"name": "囧菌官方周边群", "no": "387717507"},
    {"name": "囧菌娃娃2.0选号群", "no": "619206018"},
)

DOUYIN_API = "https://www.douyin.com/aweme/v1/web/im_group_api/list/other/"
WEIBO_API = "https://weibo.com/ajax/profile/sidedetail"
BILI_API = "https://api.vc.bilibili.com/link_group/v1/member/my_groups"

_DY_URL_RE = re.compile(r"douyin\.com/user/([A-Za-z0-9_-]{20,})", re.I)
_DY_SEC_RE = re.compile(r"^\s*(MS4wLjABAAAA[\w\-]{10,})\s*$")
_WB_URL_RE = re.compile(r"weibo\.(?:com|cn)/(?:u/)?(\d{5,})", re.I)
_WB_UID_RE = re.compile(r"^\s*(\d{5,})\s*$")
_BILI_URL_RE = re.compile(r"space\.bilibili\.com/(\d+)", re.I)
_BILI_MID_RE = re.compile(r"^\s*(\d{2,})\s*$")

_WEIBO_JOIN = {1: "申请加入", 2: "邀请加入", 3: "付费加入"}


@dataclass
class FanGroup:
    platform: str = ""
    group_id: str = ""
    name: str = ""
    member_count: int | None = None
    member_limit: int | None = None
    group_no: str = ""
    owner_uid: str = ""
    avatar: str = ""
    avatar_path: str = ""
    entry_limit: str = ""
    tags: str = ""
    notice: str = ""
    url: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def member_text(self) -> str:
        if self.member_count is None:
            return "-"
        if self.member_limit:
            return f"{self.member_count}/{self.member_limit}"
        return str(self.member_count)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["platform_label"] = PLATFORM_LABELS.get(self.platform, self.platform)
        return d


# ==================== 输入解析 ====================

def extract_douyin_sec_uid(text: str) -> str:
    raw = (text or "").strip()
    m = _DY_URL_RE.search(raw)
    if m:
        return m.group(1)
    m = _DY_SEC_RE.match(raw)
    if m:
        return m.group(1)
    raise ValueError("没识别到抖音 sec_uid（请粘贴用户主页链接）")


def extract_weibo_uid(text: str) -> str:
    raw = (text or "").strip()
    m = _WB_URL_RE.search(raw)
    if m:
        return m.group(1)
    m = _WB_UID_RE.match(raw)
    if m:
        return m.group(1)
    raise ValueError("没识别到微博 UID（请粘贴 weibo.com/u/<UID> 或直接输入 UID）")


def extract_bili_mid(text: str) -> str:
    raw = (text or "").strip()
    m = _BILI_URL_RE.search(raw)
    if m:
        return m.group(1)
    m = _BILI_MID_RE.match(raw)
    if m:
        return m.group(1)
    raise ValueError("没识别到 B站 UID（请粘贴 space.bilibili.com/<UID> 或直接输入 UID）")


def _b64decode_any(text: str) -> bytes:
    raw = (text or "").strip()
    if not raw:
        return b""
    padded = raw + "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except (ValueError, TypeError):
        return base64.b64decode(padded, altchars=b"-_")


def extract_qq_group_no(text: str) -> str:
    """从 QQ 群分享链接 / 加群链接 / 群号中提取群号。"""
    raw = html.unescape((text or "").strip())
    if re.fullmatch(r"\d{5,12}", raw):
        return raw
    parsed = urlparse(raw)
    query = parse_qs(parsed.query)
    for key in ("group_code", "groupCode", "gc", "group_id"):
        for value in query.get(key) or []:
            value = str(value).strip()
            if re.fullmatch(r"\d{5,12}", value):
                return value
    busi = (query.get("busi_data") or [""])[0]
    if busi:
        try:
            data = json.loads(_b64decode_any(busi).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict):
            for key in ("groupCode", "group_code", "gc"):
                value = str(data.get(key) or "").strip()
                if re.fullmatch(r"\d{5,12}", value):
                    return value
    raise ValueError("没识别到 QQ 群号（请粘贴群分享链接或群号）")


def qq_share_url(text: str) -> str:
    """校验并规范化 QQ 群资料分享链接（只允许 qun.qq.com 的 universal-share）。"""
    if (type(text) is not str or not 0 < len(text) <= 8192
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        raise ValueError("请粘贴完整有效的 QQ 群资料分享链接")
    raw = html.unescape((text or "").strip())
    if raw.startswith("http://"):
        raw = "https://" + raw[len("http://"):]
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        raise ValueError("QQ 群资料分享链接格式无效，请重新复制完整链接") from None
    if parsed.scheme != "https":
        raise ValueError("QQ 群分享链接必须以 https:// 开头")
    if (parsed.hostname or "").lower() not in ("qun.qq.com", "www.qun.qq.com"):
        raise ValueError("请粘贴 qun.qq.com 的 QQ 群资料分享链接")
    if parsed.path.rstrip("/") != "/universal-share/share":
        raise ValueError("请粘贴 qun.qq.com/universal-share/share 形式的分享链接")
    if (parsed.username is not None or parsed.password is not None
            or port not in (None, 443) or parsed.fragment or "#" in raw
            or "\\" in raw):
        raise ValueError("QQ 群资料分享链接格式无效，请重新复制完整链接")
    # Classifying/saving a link uses the same exact HTTPS routes as network I/O.
    _http.target(raw, "GET")
    query = parse_qs(parsed.query)
    if not (query.get("busi_data") or query.get("data")):
        raise ValueError("分享链接缺少群资料参数，请重新复制完整链接")
    try:
        numbers = [n for key in ("group_code", "groupCode", "gc", "group_id")
                   for n in query.get(key, [])]
        if any(len(query.get(key, [])) > 1 for key in ("busi_data", "data", "authKey")):
            raise ValueError
        if query.get("busi_data"):
            payload = json.loads(_b64decode_any(query["busi_data"][0]).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
            numbers.extend(str(payload[k]) for k in ("groupCode", "group_code", "gc") if k in payload)
        if len(set(numbers)) != 1 or not re.fullmatch(r"[0-9]{5,12}", numbers[0]):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("分享链接中的群号缺失或不一致，请重新复制完整链接") from None
    return raw


def _share_page_info(body: str) -> dict:
    """QQ 的 Nuxt 页面用数组下标引用数据，只取群资料字段，不执行脚本。"""
    script = re.search(r'''<script\b[^>]*\bid=["']__NUXT_DATA__["'][^>]*>''', body, re.I)
    if not script:
        return {}
    end = body.find("</script>", script.end())
    try:
        if not 0 < end - script.end() <= 512 * 1024:
            raise ValueError
        values = json.loads(body[script.end():end])
        if not isinstance(values, list) or len(values) > 20000:
            raise ValueError
        groups = [item for item in values if isinstance(item, dict)
                  and 'groupcode' in item and 'memberCnt' in item]
        if not groups:
            return {}
        info, = groups

        def value(key):
            pos = info.get(key)
            return values[pos] if type(pos) is int and 0 <= pos < len(values) else None

        no, count = str(value('groupcode')), value('memberCnt')
        if not re.fullmatch(r'[0-9]{5,12}', no) or type(count) is not int or not 0 <= count < 2**53:
            raise ValueError
        desc = value('description') or value('memo')
        limit = value('maxMemberCnt')
        created = value('createtime')
        return {'no': no, 'count': count,
                'description': desc if isinstance(desc, str) else '',
                'limit': limit if type(limit) is int and count <= limit < 2**53 else None,
                'created': created if type(created) is int and 0 < created < 2**32 else None}
    except (ValueError, RecursionError):
        raise ValueError('群资料结构无法核对，请重新复制分享链接') from None


def fetch_qqgroup(text: str, timeout: float = 20.0) -> "FanGroup":
    """读取 QQ 群资料分享页（无需登录），解析群名与当前人数。"""
    url = qq_share_url(text)
    group_no = extract_qq_group_no(url)
    try:
        response = _http.get(
            url,
            headers={"User-Agent": UA_MOBILE, "Referer": "https://qun.qq.com/"},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise ValueError(f"读取 QQ 群分享页失败：{type(exc).__name__}") from None
    if response.status_code != 200:
        raise ValueError(f"QQ 群分享页 HTTP {response.status_code}（链接可能已失效）")
    final = urlparse(getattr(response, "url", "") or url)
    if (final.hostname or "").lower() not in ("qun.qq.com", "www.qun.qq.com"):
        raise ValueError("QQ 群分享页跳转到了非预期域名，已停止解析")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in ("text/html", "application/xhtml+xml"):
        raise ValueError("QQ 群分享页未返回有效网页，请核对完整资料分享链接")
    content = response.content
    if type(content) is not bytes or len(content) > _http.MAX_BODY:
        raise ValueError("QQ 群分享页超过大小预算或格式无效")
    body = content.decode("utf-8", "ignore")
    info = _share_page_info(body)
    name_match = re.search(
        r'<div[^>]*class="[^"]*group-name[^"]*"[^>]*>(.*?)</div>', body, re.S)
    count_match = re.search(
        r'<span[^>]*class="[^"]*member-count[^"]*"[^>]*>\s*([\d,]+)\s*人', body)
    if not count_match and not info and '__NUXT_DATA__' not in body:
        count_match = re.search(r'"memberCnt"\s*:\s*(\d+)', body)
    if not name_match or not (count_match or info):
        raise ValueError("分享链接已失效，或该群未公开人数")
    name = html.unescape(re.sub(r"<[^>]+>", "", name_match.group(1))).strip()
    try:
        member_count = int(count_match.group(1).replace(",", "")) if count_match else info['count']
    except (TypeError, ValueError):
        raise ValueError("分享页人数格式无法识别") from None
    page_no_match = re.search(r"群号[:：]\s*(\d{5,12})", body)
    if not page_no_match:
        page_no_match = re.search(r'"groupcode"\s*:\s*"(\d{5,12})"', body)
    page_no = page_no_match.group(1) if page_no_match else group_no
    if page_no != group_no or info.get('no', group_no) != group_no:
        raise ValueError("分享页群号与链接不一致")
    if info.get('count', member_count) != member_count:
        raise ValueError("分享页人数不一致，请重新查询")
    avatar_match = re.search(
        r'<img[^>]*class="[^"]*avatar[^"]*"[^>]*src="([^"]+)"', body)
    avatar = html.unescape(avatar_match.group(1)) if avatar_match else ""
    description = info.get('description', '')
    desc_match = re.search(r'"description":"((?:\\.|[^"\\])*)"', body)
    if desc_match and not info:
        try:
            description = json.loads('"' + desc_match.group(1) + '"')
        except (ValueError, json.JSONDecodeError):
            description = ""
    return FanGroup(
        platform="qqgroup",
        group_id=page_no or group_no,
        name=name,
        member_count=member_count,
        member_limit=info.get('limit'),
        group_no=page_no or group_no,
        owner_uid="",
        avatar="" if avatar.startswith("data:") else avatar,
        avatar_path="",
        entry_limit="分享链接",
        tags="、".join(dict.fromkeys(_clean_qq_text(tag) for tag in re.findall(
            r'<[^>]*class="[^\"]*\bgroup-tag-item\b[^\"]*"[^>]*>([^<]{1,120})<', body)[:32])),
        notice=description,
        url="",
        raw={'created': info.get('created')},
    )


def is_qq_share_text(text: str) -> bool:
    try:
        qq_share_url(text)
        return True
    except ValueError:
        return False


def _cookie_value(cookie: str, name: str) -> str:
    for part in (cookie or "").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip() == name:
            return value.strip()
    return ""


def _qq_bkn(cookie: str) -> str:
    skey = _cookie_value(cookie, "skey") or _cookie_value(cookie, "p_skey")
    if not skey:
        raise ValueError("QQ 群登录态不完整（缺少会话票据），请重新完成 QQ 群登录")
    hash_value = 5381
    for char in skey:
        hash_value += (hash_value << 5) + ord(char)
    return str(hash_value & 0x7FFFFFFF)


def _first_value(data: dict, keys: tuple[str, ...]):
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def _fetch_qqgroup_qinfo(group_no: str, timeout: float = 20.0,
                         cookie: str | None = None) -> "FanGroup":
    """用 QQ 群登录态读取官方群资料（qinfo，可能不含人数）。"""
    group_no = extract_qq_group_no(group_no)
    cookie = _cookie("qqgroup") if cookie is None else cookie
    if not cookie:
        raise ValueError("需要 QQ 群登录态，请先完成 QQ 群登录后重试")
    bkn = _qq_bkn(cookie)
    url = "https://qinfo.clt.qq.com/cgi-bin/qun_info/get_group_info_all"
    try:
        response = _http.get(
            url,
            params={"gc": group_no, "bkn": bkn, "t": "basic",
                    "from": "1", "src": "qinfo_v3"},
            headers={"User-Agent": UA_PC, "Cookie": cookie,
                     "Referer": f"https://qinfo.clt.qq.com/qinfo_v3/member.html"
                                f"?groupuin={group_no}"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise ValueError(f"读取 QQ 群资料失败：{type(exc).__name__}") from exc
    if response.status_code != 200:
        raise ValueError(f"QQ 群资料 HTTP {response.status_code}")
    try:
        parsed = response.json()
    except (ValueError, TypeError):
        raise ValueError("QQ 群资料接口返回的不是 JSON（登录态可能已失效）") from None
    payload = parsed if isinstance(parsed, dict) else {}
    ec = payload.get("ec")
    try:
        ec_int = int(ec) if ec is not None else 0
    except (TypeError, ValueError):
        ec_int = -1
    if ec_int == 4:
        # qinfo 只认它自己的会话票据，群网页登录态常被它判 no login；
        # 这不等于 QQ 群登录失效，只为让上层改走群搜索，不要吓用户。
        raise ValueError("群资料接口(qinfo)不接受当前登录态，改用群搜索")
    if ec_int == 7:
        raise ValueError("没有权限查看该群资料（可能需要先加入该群）")
    if ec_int != 0:
        em = str(payload.get("em") or "").strip()
        raise ValueError(f"QQ 群资料接口返回 ec={ec_int}" + (f"：{em}" if em else ""))
    data = payload.get("data")
    data = data if isinstance(data, dict) else payload
    candidates = [data]
    for key in ("group_info", "groupinfo", "group"):
        nested = data.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    name = count = limit = owner = notice = None
    fields = (
        ("group_name", "groupName", "gname", "name", "group_nick"),
        ("group_member_num", "groupMemberNum", "member_num", "memberNum",
         "group_member_count", "member_count", "memberCnt", "gmembernum"),
        ("group_max_member", "groupMaxMember", "max_member", "maxMember",
         "max_member_num", "group_max_member_num"),
        ("group_owner", "groupOwner", "owner", "owner_uin", "group_owner_uin"),
        ("group_memo", "memo", "group_notice", "description", "group_desc"),
    )
    for item in candidates:
        name = name or _first_value(item, fields[0])
        count = count if count is not None else _first_value(item, fields[1])
        limit = limit if limit is not None else _first_value(item, fields[2])
        owner = owner or _first_value(item, fields[3])
        notice = notice or _first_value(item, fields[4])
    try:
        member_count = int(str(count).replace(",", "")) if count is not None else None
    except (TypeError, ValueError):
        member_count = None
    if not name or member_count is None:
        keys = "、".join(str(k) for k in list(payload)[:16])
        raise ValueError(f"QQ 群资料接口返回格式变化（顶层字段：{keys or '无'}）")
    try:
        member_limit = int(str(limit).replace(",", "")) if limit is not None else None
    except (TypeError, ValueError):
        member_limit = None
    return FanGroup(
        platform="qqgroup",
        group_id=group_no,
        name=str(name),
        member_count=member_count,
        member_limit=member_limit,
        group_no=group_no,
        owner_uid=str(owner or ""),
        avatar=f"https://p.qlogo.cn/gh/{group_no}/{group_no}/",
        avatar_path="",
        entry_limit="登录查询",
        tags="",
        notice=str(notice or ""),
        url="",
        raw={},
    )


def _clean_qq_text(text) -> str:
    return re.sub(r"[​‌‍﻿]", "", str(text or "")).strip()


def _fetch_qqgroup_search(group_no: str, timeout: float = 20.0,
                          cookie: str | None = None) -> "FanGroup":
    """登录态下用 QQ 群搜索接口按群号取群名与人数（QQ-Groups-Spider 同源接口）。"""
    cookie = _cookie("qqgroup") if cookie is None else cookie
    if not cookie:
        raise ValueError("需要 QQ 群登录态，请先完成 QQ 群登录后重试")
    bkn = _qq_bkn(cookie)
    data = {
        "k": "交友", "n": "8", "st": "1", "iso": "1", "src": "1", "v": "4903",
        "bkn": bkn, "isRecommend": "false", "city_id": "0", "from": "1",
        "keyword": group_no, "sort": "0", "wantnum": "24", "page": "0", "ldw": bkn,
    }
    try:
        response = _http.post(
            "https://qun.qq.com/cgi-bin/group_search/pc_group_search",
            data=data,
            headers={"User-Agent": UA_PC, "Cookie": cookie,
                     "Referer": "http://find.qq.com/index.html?version=1"
                                "&im_version=5533&width=910&height=610&search_target=0"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise ValueError(f"QQ 群搜索失败：{type(exc).__name__}") from exc
    if response.status_code != 200:
        raise ValueError(f"QQ 群搜索 HTTP {response.status_code}")
    try:
        payload = response.json()
    except (ValueError, TypeError):
        raise ValueError("QQ 群搜索返回的不是 JSON（登录态可能已失效）") from None
    if not isinstance(payload, dict):
        payload = {}
    ec = payload.get("ec")
    try:
        ec_int = int(ec) if ec is not None else 0
    except (TypeError, ValueError):
        ec_int = -1
    if ec_int == 4:
        raise ValueError("QQ 群登录态失效，请重新完成 QQ 群登录")
    if ec_int != 0:
        em = str(payload.get("em") or "").strip()
        raise ValueError(f"QQ 群搜索返回 ec={ec_int}" + (f"：{em}" if em else ""))
    groups = payload.get("group_list") or []
    match = next((g for g in groups
                  if isinstance(g, dict) and str(g.get("code")) == group_no), None)
    if match is None:
        raise ValueError("QQ 群搜索未找到该群（可能未公开，或当前账号无权查看）")
    try:
        member_count = int(str(match.get("member_num")).replace(",", ""))
    except (TypeError, ValueError):
        member_count = None
    if member_count is None:
        raise ValueError("QQ 群搜索返回缺少人数")
    try:
        member_limit = int(str(match.get("max_member_num")).replace(",", ""))
    except (TypeError, ValueError):
        member_limit = None
    labels = match.get("labels") or []
    tags = "、".join(_clean_qq_text(
        x.get("label") if isinstance(x, dict) else x) for x in labels)
    return FanGroup(
        platform="qqgroup",
        group_id=group_no,
        name=_clean_qq_text(match.get("name")) or group_no,
        member_count=member_count,
        member_limit=member_limit,
        group_no=group_no,
        owner_uid=str(match.get("owner_uin") or ""),
        avatar=f"https://p.qlogo.cn/gh/{group_no}/{group_no}/",
        avatar_path="",
        entry_limit="登录查询",
        tags=tags,
        notice=_clean_qq_text(match.get("memo")),
        url="",
        raw={},
    )


def qq_login_probe(cookie: str, timeout: float = 15.0) -> dict:
    """只读验证内存中的候选会话；不读取、保存或刷新账户。"""
    unknown = {"ok": None, "username": "", "detail": "暂时无法验证 QQ 群登录状态"}
    try:
        from platforms.login_probe import verify_login

        result = verify_login('qqgroup', cookie, user_agent=UA_PC, timeout=timeout)
        if result['ok'] is True and type(result['username']) is str:
            return {"ok": True, "username": result['username'], "detail": ""}
        if result['ok'] is False:
            return {"ok": False, "username": "", "detail": "QQ 群尚未登录或登录状态已失效"}
    except Exception:
        pass
    return unknown


def qqgroup_cookie() -> str:
    """只读读取当前 QQ 群登录态，供一次刷新复用。"""
    return _cookie("qqgroup")


def fetch_qqgroup_by_cookie(group_no: str, timeout: float = 20.0, *,
                             cookie: str | None = None) -> "FanGroup":
    """登录态按群号取群资料：群搜索优先（任意群可查），qinfo 作备用。"""
    group_no = extract_qq_group_no(group_no)
    cookie = _cookie("qqgroup") if cookie is None else cookie
    if not cookie:
        raise ValueError("需要 QQ 群登录态，请先完成 QQ 群登录后重试")
    errors: list[str] = []
    for fetcher in (_fetch_qqgroup_search, _fetch_qqgroup_qinfo):
        _http.check()
        try:
            return fetcher(group_no, timeout=timeout, cookie=cookie)
        except ValueError as exc:
            errors.append(str(exc))
    # 群搜索的报错更贴近真实原因（未公开/无权/失效），优先展示
    raise ValueError(errors[0] if errors else "QQ 群资料读取失败")


def fetch_qqgroup_any(text: str, timeout: float = 20.0, *,
                      cookie: str | None = None) -> "FanGroup":
    """完整分享链接仅走匿名请求；无效/失效分享不回退登录查询。"""
    if type(text) is not str:
        raise ValueError("请粘贴完整群资料分享链接或群号")
    if "universal-share" in text.lower() or is_qq_share_text(text):
        return fetch_qqgroup(text, timeout=timeout)
    group_no = extract_qq_group_no(text)
    return fetch_qqgroup_by_cookie(group_no, timeout=timeout, cookie=cookie)


def extract_owner_id(platform: str, text: str) -> str:
    if platform == "douyin":
        return extract_douyin_sec_uid(text)
    if platform == "weibo":
        return extract_weibo_uid(text)
    if platform == "bilibili":
        return extract_bili_mid(text)
    if platform == "qqgroup":
        return extract_qq_group_no(text)
    raise ValueError(f"不支持的平台：{platform}")


def profile_url(platform: str, owner_id: str) -> str:
    """平台 + 账号 ID → 主页链接。

    统一账号身份用同一份规范化链接：粉丝群订阅名单、网媒追踪、信息获取
    指向同一账号时才能被账号注册表识别成同一条记录。
    """
    owner_id = str(owner_id or "").strip()
    if not owner_id:
        return ""
    if platform == "douyin":
        return f"https://www.douyin.com/user/{owner_id}"
    if platform == "weibo":
        return f"https://weibo.com/u/{owner_id}"
    if platform == "bilibili":
        return f"https://space.bilibili.com/{owner_id}"
    return ""


# ==================== Cookie ====================

def _cookie(platform: str) -> str:
    try:
        from auth import get_cookie, is_cookie_enabled
        if not is_cookie_enabled():
            return ""
        return get_cookie(platform) or ""
    except Exception:
        return ""


def _require_cookie(platform: str) -> str:
    ck = _cookie(platform)
    if not ck:
        raise ValueError(f"需要{PLATFORM_LABELS[platform]}登录态："
                         f"请到「Cookie 管理」登录{PLATFORM_LABELS[platform]}后重试")
    return ck


# ==================== 抖音 ====================

def _douyin_params(sec_uid: str) -> dict:
    return {
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "sec_owner_uid": sec_uid,
        "optional_group_types": '["13","18"]',
        "ext": '{"im_group_list_other_sort":"2"}',
        "update_version_code": "170400", "pc_client_type": "1",
        "pc_libra_divert": "Windows", "support_h265": "1", "support_dash": "1",
        "cpu_core_num": "16", "version_code": "170400", "version_name": "17.4.0",
        "cookie_enabled": "true", "screen_width": "1440", "screen_height": "1000",
        "browser_language": "zh-CN", "browser_platform": "Win32",
        "browser_name": "Chrome", "browser_version": "131.0.0.0",
        "browser_online": "true", "engine_name": "Blink",
        "engine_version": "131.0.0.0", "os_name": "Windows", "os_version": "10",
        "device_memory": "32", "platform": "PC", "downlink": "10",
        "effective_type": "4g", "round_trip_time": "50",
    }


def _url_of(v) -> str:
    """头像字段兼容字符串 / {url_list} / 列表三种形态。"""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in ("url_list", "url", "uri"):
            u = _url_of(v.get(k))
            if u:
                return u
    elif isinstance(v, (list, tuple)):
        for x in v:
            u = _url_of(x)
            if u:
                return u
    return ""


def fetch_douyin(sec_uid: str, timeout: float = 20.0) -> list[FanGroup]:
    from urllib.parse import urlencode
    from multi_downloader import _douyin_abogus

    ck = _require_cookie("douyin")
    query = urlencode(_douyin_params(sec_uid))
    abogus = _douyin_abogus(query, UA_PC)
    if not abogus:
        raise ValueError("抖音 a_bogus 签名失败（node 异常）")

    r = _http.get(f"{DOUYIN_API}?{query}&a_bogus={abogus}",
                     headers={"User-Agent": UA_PC, "Cookie": ck,
                              "Referer": f"https://www.douyin.com/user/{sec_uid}"},
                     timeout=timeout)
    body = (r.text or "").strip()
    if body == "blocked":
        raise ValueError("抖音返回 blocked：登录态失效或游客被风控，"
                         "请到「Cookie 管理」重新登录抖音")
    if not body:
        raise ValueError("抖音接口返回空响应（可能被风控，请稍后重试）")
    d = r.json()
    if d.get("status_code") != 0:
        raise ValueError(f"抖音接口错误 code={d.get('status_code')} "
                         f"{d.get('status_msg') or ''}".strip())

    out: list[FanGroup] = []
    from toolbox.fan_groups_store import group_rows
    for g in group_rows(d.get("group_list")):
        tags = g.get("group_tags") or []
        out.append(FanGroup(
            platform="douyin",
            group_id=str(g.get("group_id") or ""),
            name=str(g.get("group_name") or ""),
            member_count=_int_or_none(g.get("group_member_count")),
            group_no="",
            owner_uid=str(g.get("group_owner_uid") or ""),
            avatar=_url_of(g.get("group_icon")),
            entry_limit=str(g.get("entry_limit") or ""),
            tags="、".join(str(t) for t in tags if t),
            notice=str(g.get("group_desc") or ""),
            url="",
            raw=g,
        ))
    return out


def _int_or_none(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _first_int(mapping, *keys) -> int | None:
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return _int_or_none(value)
    return None


# ==================== 微博 ====================

def fetch_weibo(uid: str, timeout: float = 25.0) -> list[FanGroup]:
    ck = _require_cookie("weibo")
    r = _http.get(WEIBO_API, params={"uid": uid},
                     headers={"User-Agent": UA_PC, "Cookie": ck,
                              "Referer": f"https://weibo.com/u/{uid}"},
                     timeout=timeout)
    if r.status_code != 200:
        raise ValueError(f"微博接口 HTTP {r.status_code}（登录态可能已失效）")
    try:
        data = (r.json() or {}).get("data") or {}
    except Exception:
        raise ValueError("微博接口返回的不是 JSON（登录态可能已失效）")
    fg = data.get("fansgroup") or {}
    from toolbox.fan_groups_store import group_rows
    groups = group_rows(fg.get("affiliated_groups"))
    if not groups:
        raise ValueError("没有查到粉丝群（该账号未创建粉丝群，或粉丝群未公开）")

    out: list[FanGroup] = []
    for g in groups:
        jt = g.get("affi_join_type")
        tags = [str(t.get("title") or "") for t in (g.get("tags") or []) if t.get("title")]
        out.append(FanGroup(
            platform="weibo",
            group_id=str(g.get("id") or ""),
            name=str(g.get("name") or g.get("system_name") or ""),
            member_count=_first_int(g, "member_count", "member_num", "memberCount"),
            member_limit=_first_int(g, "max_member", "max_member_num", "member_max"),
            group_no=str(g.get("no") or ""),
            owner_uid=str(g.get("owner") or ""),
            avatar=_url_of(g.get("avatar")) or _url_of(g.get("round_avatar")),
            entry_limit=_WEIBO_JOIN.get(jt, "暂不可加入" if jt is None else f"类型 {jt}"),
            tags="、".join(tags),
            notice=str(g.get("summary") or ""),
            url=str(g.get("group_url") or ""),
            raw=g,
        ))
    return out


# ==================== B站 ====================

def _bili_member_count(group_id: str, cookie: str, timeout: float = 20.0) -> int | None:
    """Count members through the public 应援团 member list; None if unavailable."""
    if not group_id:
        return None
    try:
        response = _http.get(
            "https://api.vc.bilibili.com/link_group/v1/group/member_list",
            params={"group_id": group_id},
            headers={"User-Agent": UA_PC, "Cookie": cookie,
                     "Referer": f"https://space.bilibili.com/{group_id}/fansgroup"},
            timeout=timeout,
        )
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        members = data.get("list") if isinstance(data, dict) else None
        if type(members) is list and 0 <= len(members) <= 100000:
            return len(members)
    except Exception:  # noqa: BLE001 - count is optional, list remains usable
        pass
    return None


def fetch_bili(mid: str, timeout: float = 20.0) -> list[FanGroup]:
    ck = _require_cookie("bilibili")
    r = _http.get(BILI_API,
                     params={"up_mid": mid, "build": "0",
                             "mobi_app": "web", "platform": "web"},
                     headers={"User-Agent": UA_PC, "Cookie": ck,
                              "Referer": f"https://space.bilibili.com/{mid}",
                              "Origin": "https://space.bilibili.com"},
                     timeout=timeout)
    try:
        d = r.json()
    except Exception:
        raise ValueError("B站接口返回的不是 JSON（登录态可能已失效）")
    if d.get("code") == -101:
        raise ValueError("B站未登录或登录态失效：请到「Cookie 管理」重新登录 B站")
    if d.get("code") != 0:
        raise ValueError(f"B站接口错误 code={d.get('code')} {d.get('message') or ''}".strip())

    out: list[FanGroup] = []
    from toolbox.fan_groups_store import group_rows
    for g in group_rows((d.get("data") or {}).get("list")):
        group_id = str(g.get("group_id") or "")
        out.append(FanGroup(
            platform="bilibili",
            group_id=group_id,
            name=str(g.get("group_name") or ""),
            member_count=_bili_member_count(group_id, ck, timeout),
            group_no="",
            owner_uid=str(g.get("owner_uid") or ""),
            avatar=_url_of(g.get("group_cover")),
            entry_limit="",
            tags="",
            notice=str(g.get("group_notice") or ""),
            url=f"https://space.bilibili.com/{mid}/fansgroup",
            raw=g,
        ))
    if not out:
        raise ValueError("没有查到应援团：网页端只显示当前账号已加入的群，"
                         "可先在 B站 App/网页加入后再查")
    return out


FETCHERS = {"douyin": fetch_douyin, "weibo": fetch_weibo, "bilibili": fetch_bili}


@_http.bounded
def fetch_groups(platform: str, text: str, progress=None, *,
                 cookie: str | None = None) -> tuple[str, list[FanGroup]]:
    """输入主页链接/ID → (owner_id, 群列表)。"""
    if platform == "qqgroup":
        owner_id = extract_qq_group_no(text)
        if progress:
            progress(f"QQ群 {owner_id}：正在读取群资料...")
        return owner_id, [fetch_qqgroup_any(text, cookie=cookie)]
    owner_id = extract_owner_id(platform, text)
    if progress:
        progress(f"{PLATFORM_LABELS[platform]} ID：{owner_id}，正在查询...")
    return owner_id, FETCHERS[platform](owner_id)


def safe_target_text(platform: str, value: str) -> str:
    """日志/进度里使用的安全标识；QQ 群不输出含 token 的分享链接。"""
    if platform == "qqgroup":
        try:
            return extract_qq_group_no(value)
        except ValueError:
            return "(无效分享链接)"
    return str(value or "")


def qq_group_catalog() -> list[dict]:
    return [dict(item) for item in QQ_GROUP_CATALOG]


# ==================== 快照 / 变化 ====================

def _safe_name(name: str, max_len: int = 60) -> str:
    from toolbox.utils import sanitize_filename
    # sec_uid 里含连续下划线，不能折叠，否则目录名会和真实 ID 对不上
    return sanitize_filename(str(name or ""), max_len, "unknown", collapse_ws=False)


def group_dir(platform: str, owner_id: str, create: bool = True) -> Path:
    from toolbox.config_manager import get_export_subdir
    d = get_export_subdir("fan_groups") / PLATFORM_LABELS.get(platform, platform) / _safe_name(owner_id)
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def load_latest(platform: str, owner_id: str) -> dict | None:
    """Pinned read; malformed or active files are never disguised as missing."""
    from toolbox.fan_groups_store import read_latest
    return read_latest(platform, owner_id)


def load_recent(platform: str | None = None) -> dict | None:
    """最近一份结构化快照；platform 为空时跨平台取最近一份。"""
    from toolbox.fan_groups_store import read_latest_overall
    return read_latest_overall(platform)


def diff_members(groups: list[FanGroup], previous: dict | None) -> dict[str, int | None]:
    """当前群列表 vs 上次快照 → {group_id: 人数变化}（新群为 None）。"""
    if not previous:
        return {}
    prev = {str(g.get("group_id")): g.get("member_count")
            for g in previous.get("groups") or []}
    out: dict[str, int | None] = {}
    for g in groups:
        if g.group_id not in prev:
            out[g.group_id] = None
            continue
        old = prev.get(g.group_id)
        if isinstance(old, int) and isinstance(g.member_count, int):
            out[g.group_id] = g.member_count - old
        else:
            out[g.group_id] = 0
    return out


def _snapshot_payload(platform: str, owner_id: str, groups: list[FanGroup],
                      note: str = "") -> dict:
    return {
        "platform": platform,
        "platform_label": PLATFORM_LABELS.get(platform, platform),
        "owner_id": owner_id,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": note,
        "groups": [{key:value for key,value in g.to_dict().items() if key != "raw"}
                   for g in groups],
    }


def save_snapshot(platform: str, owner_id: str, groups: list[FanGroup],
                  note: str = "") -> Path:
    from toolbox.fan_groups_store import save_snapshot as publish, safe_groups
    safe_groups(platform, owner_id, groups)
    payload = _snapshot_payload(platform, owner_id, groups, note)
    from toolbox.fan_groups_store import encoded
    _http.reserve_output(2 * len(encoded(payload)))
    return publish(platform, owner_id, payload)




# ==================== 群头像 ====================

_AVATAR_REFERER = {
    "douyin": "https://www.douyin.com/",
    "weibo": "https://weibo.com/",
    "bilibili": "https://space.bilibili.com/",
    "qqgroup": "https://qun.qq.com/",
}
_IMG_EXT_RE = re.compile(r"\.(jpe?g|png|webp|gif)(?:[?~!]|$)", re.I)


def avatar_dir(platform: str, owner_id: str, create: bool = True) -> Path:
    d = group_dir(platform, owner_id, create=create) / "头像"
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d




def _fetch_avatar(url: str, platform: str, timeout: float = 15.0) -> tuple[bytes, str]:
    if type(url) is not str:
        raise ValueError("头像地址格式无效")
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    response = _http.image(url, platform, headers={"User-Agent": UA_PC}, timeout=timeout)
    return normalize_avatar(response.content), url


def normalize_avatar(data):
    import io
    from PIL import Image
    try:
        if type(data) is not bytes or len(data)>2*1024**2:
            raise ValueError
        with Image.open(io.BytesIO(data)) as image:
            if (image.format not in {"JPEG", "PNG", "WEBP", "GIF"}
                    or max(image.size) > 4096 or image.width * image.height > 4_000_000
                    or getattr(image, "n_frames", 1) > 1):
                raise ValueError
            image.load()
            output = io.BytesIO()
            image.convert("RGB").save(output, format="JPEG", quality=90)
            data = output.getvalue()
            if len(data) > 2 * 1024**2:
                raise ValueError
            return data
    except Exception:
        raise ValueError("头像格式或像素超过限制") from None




@_http.bounded
def download_avatars(platform: str, owner_id: str, groups: list[FanGroup],
                     progress=None, force: bool = False) -> tuple[int, int]:
    """下载群头像到 <群目录>/头像/，返回 (成功数, 有头像的群数)。

    默认复用已下载文件（按群 ID 匹配）；force=True 重新下载并覆盖。
    """
    from toolbox.fan_groups_store import save_avatar_change, safe_groups
    safe_groups(platform, owner_id, groups)
    ok = total = 0
    for idx, g in enumerate(groups, 1):
        _http.check()
        if not g.avatar:
            g.avatar_path = ""
            continue
        total += 1
        if progress:
            progress(f"下载群头像 {idx}/{len(groups)}：{g.name or g.group_id}")
        try:
            data, _ = _fetch_avatar(g.avatar, platform)
            _http.reserve_output(len(data))
            name = _safe_name(g.name, 30) or "群"
            gid = _safe_name(g.group_id, 40) or f"{idx:02d}"
            path = save_avatar_change(
                platform, owner_id, g.group_id,
                f"{idx:02d}_{name}_{gid}.jpg", data)
            g.avatar_path = str(path)
            ok += 1
        except _http.FanGroupCancelled:
            raise
        except Exception:  # noqa: BLE001
            g.avatar_path = ""
            if progress:
                progress(f"群头像 {idx}/{len(groups)} 下载未完成")
    return ok, total


def download_group_avatar(group: FanGroup, force: bool = False) -> bool:
    """下载单个 QQ 群头像到该群自己的目录（QQ 群是一群一目录，不能共用 owner）。

    默认复用 `<群目录>/头像/` 下已有文件，force=True 重新下载并覆盖。
    失败不抛异常（头像只是装饰），返回是否拿到本地文件。
    """
    if not group.avatar:
        group.avatar_path = ""
        return False
    return bool(download_avatars("qqgroup", group.group_id, [group], force=force)[0])


# ==================== Excel ====================

def export_xlsx(platform: str, owner_id: str, groups: list[FanGroup],
                changes: dict[str, int | None] | None = None,
                path: Path | None = None, *, overwrite: bool = True) -> Path:
    import secrets
    import time

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from toolbox import output_privacy
    from toolbox.export_output import ExportOutputs, save_workbook

    failure = "粉丝群导出内容格式或资源限制校验失败，请减少数量后重试"
    deadline, input_bytes = time.monotonic() + 30, 0
    publishing = False

    def checkpoint():
        if not publishing and time.monotonic() >= deadline:
            raise ValueError(failure)

    def text(value):
        nonlocal input_bytes
        checkpoint()
        if type(value) is not str or len(value) > 32767:
            raise ValueError(failure)
        try:
            size = len(value.encode("utf-8"))
            if (size > 65536 or input_bytes + size > 8 * 1024 * 1024
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value)):
                raise ValueError(failure)
            cleaned = output_privacy.clean_text(value)
            if type(cleaned) is not str or len(cleaned) > 32767:
                raise ValueError(failure)
            cleaned_size = len(cleaned.encode("utf-8"))
            # Charge both source and sanitized forms: derived text is an additional
            # render input and must not bypass the aggregate budget.
            charge = size + cleaned_size
            if (cleaned_size > 65536 or input_bytes + charge > 8 * 1024 * 1024
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", cleaned)):
                raise ValueError(failure)
            input_bytes += charge
            return cleaned
        except Exception:
            raise ValueError(failure) from None

    def number(value, *, signed=False):
        checkpoint()
        if value is not None and (type(value) is not int or value.bit_length() > 53
                                  or (not signed and value < 0)):
            raise ValueError(failure)
        return value

    if (type(overwrite) is not bool or type(groups) is not list or len(groups) > 5000
            or type(platform) is not str or platform not in PLATFORM_LABELS
            or type(owner_id) is not str or len(owner_id) > 256
            or (changes is not None and (type(changes) is not dict or len(changes) > 5000))):
        raise ValueError(failure)
    safe_changes = {}
    for key, value in (changes or {}).items():
        text(key)
        safe_changes[key] = number(value, signed=True)
    rows = []
    for index, group in enumerate(groups, 1):
        checkpoint()
        if type(group) is not FanGroup:
            raise ValueError(failure)
        values = {key: text(getattr(group, key)) for key in (
            "name", "group_id", "group_no", "owner_uid", "entry_limit",
            "tags", "notice", "url", "avatar_path")}
        delta = safe_changes.get(group.group_id)
        delta_text = "" if delta is None else (f"+{delta}" if delta > 0 else str(delta))
        avatar_file = text(f"头像/{Path(values['avatar_path']).name}") if values["avatar_path"] else ""
        rows.append([index, values["name"], values["group_id"], values["group_no"],
                     number(group.member_count), delta_text, number(group.member_limit),
                     values["owner_uid"], values["entry_limit"], values["tags"],
                     values["notice"], values["url"], avatar_file])

    default_path = path is None
    allow_overwrite = overwrite and not default_path
    if path is None:
        from toolbox.config_manager import export_category_path, get_export_dir_readonly
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = (export_category_path("fan_groups", get_export_dir_readonly())
                / PLATFORM_LABELS[platform] / _safe_name(owner_id) / f"粉丝群_{ts}.xlsx")
    if type(path) not in (str, type(Path())):
        raise ValueError(failure)
    if len(str(path)) > 4096:
        raise ValueError(failure)
    path = Path(path).absolute()
    root = path.parent
    while not root.exists():
        checkpoint()
        root = root.parent
    output = ExportOutputs([root], workspace=root,
        open_output=lambda target: open(target, "xb", buffering=0), checkpoint=checkpoint,
        max_total_bytes=32 * 1024 * 1024, max_file_bytes=32 * 1024 * 1024, max_entries=128)
    output.path(path, missing=True)
    if not allow_overwrite and path.exists():
        raise ValueError("同名导出文件已存在，请稍后重试")
    output.mkdir(path.parent)

    wb = Workbook()
    ws = wb.active
    ws.title = "粉丝群"
    headers = ["序号", "群名", "群ID", "群号", "人数", "人数变化", "人数上限",
               "群主UID", "进群条件", "标签", "公告/简介", "群链接", "头像文件", "采集时间"]
    ws.append(headers)
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="C2185B")
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = head_font
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    widths = [6, 30, 22, 12, 12, 10, 10, 16, 16, 18, 46, 44, 34, 18]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for row in rows:
        checkpoint()
        ws.append([*row, now])
    temporary = path.with_name("." + secrets.token_hex(12) + ".xlsx")
    try:
        for row in ws.iter_rows():
            checkpoint()
            for cell in row:
                if type(cell.value) is str:
                    cell.value = text(cell.value)
                    cell.data_type = "s"
                    cell.hyperlink = None
        with output.open(temporary) as stream:
            save_workbook(wb, stream, checkpoint)
        checkpoint()
        if not allow_overwrite and path.exists():
            raise ValueError(failure)
        # The completed file is the commit point; no timed work follows it.
        publishing = True
        output.replace(temporary, path, overwrite=allow_overwrite)
        output.finish()
    except Exception:
        raise ValueError(failure) from None
    finally:
        wb.close()
        output.remove_owned(temporary)
    return path

"""线下活动「活动歌单」回写（L3，Qt-free）。

歌单在网易云 / QQ音乐 / 酷狗创建成功后，把各平台歌单链接写到腾讯文档
「线下活动」对应的三个链接列：

    活动歌单_网易云 / 活动歌单_酷狗 / 活动歌单_QQ

约定：
- 列由用户在腾讯文档侧维护，程序只写不建列；表里没有该列就跳过并报原因；
- 只改目标行这三个列，其它字段一律不动；
- 单元格已有其它内容时保留，不提供覆盖或手工补链；
- 写完立即读回校验，回执里区分 已写入 / 已是该链接 / 已有其它链接 / 未通过校验；
- 酷狗链接先做只读网页探测（`playlist_link.VERIFY_BEFORE_WRITE`），
  探测不通过就不写，避免把打不开的地址写进真实表格。
"""

from __future__ import annotations

import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from music import playlist_link

from . import field_maps
from .import_local import ImportErrorDetail, LocalImportClient, ManagedAuth, NoRedirects, UnknownWriteResult
from . import protection_rules
from .proofreading import changes, dispatch

EVENT_DOC = "DRnd3bkhkQUR1aEJr"
EVENT_TAB = "ss_e1kkm2"
_PROBE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
STATUS_LABELS = {
    "written": "已写入",
    "unchanged": "已是该链接",
    "conflict": "已有其它链接",
    "missing_column": "缺少目标列",
    "mapped_off": "映射为不写",
    "no_public_url": "平台无网页链接",
    "unverified": "链接校验未通过",
    "failed": "写入失败",
    "unknown": "写入结果待核对",
}

_NOT_FOUND_MARKERS = ("notfound", "没有找到相关", "您输入的网址可能不正确",
                      "页面不存在", "404 not found", "歌单不存在")


def summary_text(receipt) -> str:
    """回写回执 → 一行说明（桌面页 / WebUI 共用）。"""
    if not receipt:
        return "活动歌单：未回写"
    items = receipt.get("items") or []
    if not items:
        return f"活动歌单：{receipt.get('message') or '未回写'}"
    parts = []
    for item in items:
        label = STATUS_LABELS.get(item.get("status"), item.get("status") or "")
        parts.append(f"{item.get('column') or item.get('platform')} {label}"
                     + (f"（{item['message']}）" if item.get("message") else ""))
    return "活动歌单：" + "；".join(parts)


def _default_reader():
    import auth as auth_module
    return auth_module.get_cookie("tcdoc_openapi") or ""


def _text(value) -> str:
    if isinstance(value, list):
        return "".join(_text(item) for item in value if _text(item))
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value or "").strip()


def _cell_url(value) -> str:
    """单元格值 → 链接 URL；兼容两级字符串、链接数组与纯文本。"""
    if isinstance(value, list):
        for item in value:
            url = _cell_url(item)
            if url:
                return url
        return ""
    if isinstance(value, dict):
        raw = str(value.get("link") or value.get("url")
                  or value.get("text") or "").strip()
        match = re.search(r"https?://\S+", raw)
        return match.group(0).rstrip("）)】]") if match else ""
    raw = str(value or "").strip()
    if "\u0002" in raw:
        raw = raw.split("\u0002", 1)[1]
    match = re.search(r"https?://\S+", raw)
    return match.group(0).rstrip("）)】]") if match else ""


def _norm_date(value) -> str:
    raw = _text(value)
    if not raw:
        return ""
    if raw.isdigit():
        seconds = int(raw) / (1000 if len(raw) > 10 else 1)
        try:
            return time.strftime("%Y-%m-%d", time.localtime(seconds))
        except (OSError, OverflowError):
            return raw
    return raw[:10]


def _field_type(fields, title: str) -> int:
    hits = [f for f in fields or () if str(f.get("fieldTitle") or "") == title]
    if len(hits) != 1:
        return 0
    return int(hits[0].get("fieldType") or 0)


def find_event_record(records, event) -> dict | None:
    """只定位所选 recordID，并核对活动名称与日期；不按同名猜测。"""
    if not isinstance(records, list) or not isinstance(event, dict):
        return None
    hits = [row for row in records if isinstance(row, dict)
            and row.get("recordID") == event.get("record_id")]
    return hits[0] if len(hits) == 1 and protection_rules.playlist_event_matches(hits[0], event) else None


def probe_page(url: str, name: str = "", timeout: float = 8.0) -> tuple[bool, str]:
    """只读探测歌单网页是否真的可打开；返回 (是否通过, 说明)。

    音乐平台是前端渲染，正文里不一定有歌单名：这里以「状态码 + 路径 + 无错误页文案」
    判断，歌单名命中只作为加分项，不作为必要条件。
    """
    try:
        protection_rules.validate_playlist_url("活动歌单_酷狗", url)
    except ValueError:
        return False, "不是对应平台的公开歌单地址"
    if type(timeout) not in {int, float} or not 0 < timeout <= 15:
        return False, "链接探测超时参数无效"
    request = Request(url, headers={"User-Agent": _PROBE_UA,
                                    "Accept": "text/html,application/xhtml+xml"})
    try:
        with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200) or 200)
            final = str(response.geturl() or url)
            protection_rules.validate_playlist_url("活动歌单_酷狗", final)
            raw = response.read(400_001)
            if len(raw) > 400_000:
                return False, "网页内容超过探测限制"
            if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                return False, "网页响应类型异常"
            body = raw.decode("utf-8", "replace")
    except HTTPError as exc:
        return False, f"网页返回 HTTP {exc.code}（链接已失效）"
    except (URLError, TimeoutError, OSError, ValueError):
        return False, "网页无法安全访问或发生跳转，未写入"
    if status != 200:
        return False, f"网页返回 HTTP {status}（链接已失效）"
    path = urlsplit(final).path
    if "/special/single/" not in path and "/playlist" not in path:
        return False, "网页跳转到了非歌单页（链接已失效）"
    lowered = body.lower()
    if any(marker in lowered for marker in _NOT_FOUND_MARKERS):
        return False, "网页显示歌单不存在（链接已失效）"
    if name and name in body:
        return True, "网页可访问"
    if len(body) < 1500:
        return False, "网页内容为空（链接已失效）"
    return True, "网页可访问"


def parse_input(platform: str, text: str) -> str:
    """手填的歌单链接或 ID → 可写入的 http(s) 链接；无法识别时抛 ValueError。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if re.match(r"^https?://", raw, re.I):
        if not urlsplit(raw).hostname:
            raise ValueError(f"链接无法识别：{raw}")
        return raw
    if not re.match(r"^[A-Za-z0-9_-]{2,64}$", raw):
        raise ValueError(f"歌单 ID 无法识别：{raw}")
    if platform == "kugou":
        # 酷狗只认歌单全局 ID（collection_3_<uid>_<listid>_0）或完整链接：
        # 光有 listid 拼不出公开页，数字 specialid 又和 listid 不是一回事。
        if re.match(r"^collection_\d+_\d+_\d+_\d+$", raw):
            return playlist_link.url_of(platform, raw)
        raise ValueError("酷狗请粘贴歌单链接，或填 collection_3_<uid>_<listid>_0 形式的歌单全局 ID")
    url = playlist_link.url_of(platform, raw)
    if not url:
        raise ValueError(f"{platform} 暂不支持生成歌单链接")
    return url


def write_manual(event, entries, *, reader=None, client_factory=None,
                 overwrite: bool = False, probe=None) -> dict:
    """手工录入不属于歌单制作的三列专用例外。"""
    raise ImportErrorDetail("手工歌单录入未开放；仅支持制作成功后的所选活动三列回填")


def write_results(event, results, *, reader=None, client_factory=None,
                  overwrite: bool = False, probe=None) -> dict:
    """把平台歌单链接回写到线下活动行；返回逐项回执。"""
    links = playlist_link.build_links(results)
    if not links:
        return {"ok": False, "event": _text((event or {}).get("name")),
                "record_id": "", "items": [],
                "message": "没有可回写的平台歌单（未创建成功或平台不受支持）"}
    return _write_links(event, links, reader=reader, client_factory=client_factory,
                        overwrite=overwrite, probe=probe, verify=True)


def _write_links(event, links, *, reader=None, client_factory=None,
                 overwrite: bool = False, probe=None, verify: bool = True) -> dict:
    receipt = {"ok": False, "event": _text((event or {}).get("name")),
               "record_id": "", "items": [], "message": ""}
    if overwrite:
        receipt["message"] = "活动歌单仅允许填空，不支持覆盖已有内容"
        return receipt
    if (not isinstance(event, dict) or not event.get("record_id")
            or not event.get("name") or "date" not in event):
        receipt["message"] = "所选活动缺少记录身份，请刷新快照并重新选择"
        return receipt

    factory = client_factory or LocalImportClient
    client = factory(ManagedAuth(reader or _default_reader), EVENT_DOC, EVENT_TAB,
                     playlist_event=event)
    client.connect()
    fields = client.get_fields()
    record = find_event_record(client.get_records(), event)
    if record is None:
        receipt["message"] = "所选活动的记录、名称或日期已变化，请刷新快照并重新选择"
        return receipt
    record_id = str(record["recordID"])
    receipt["record_id"] = record_id
    values = record["values"]

    for link in links:
        column = field_maps.target(EVENT_DOC, EVENT_TAB, link["column"])
        item = {"platform": link["platform"], "column": column or link["column"],
                "url": link["url"], "status": "", "message": ""}
        receipt["items"].append(item)
        if not link["url"]:
            item.update(status="no_public_url", message="平台未返回明确公开歌单链接，未回填")
            continue
        if not column:
            item.update(status="mapped_off", message="字段映射已把该列设为不写")
            continue
        if column != link["column"] or column not in protection_rules.PLAYLIST_COLUMNS:
            item.update(status="failed", message="歌单回填仅允许对应平台的原生列，已停止")
            break
        try:
            protection_rules.validate_playlist_url(column, link["url"])
        except ValueError:
            item.update(status="unverified", message="不是对应平台的明确公开歌单链接")
            continue
        kind = _field_type(fields, column)
        if kind not in (1, 8):
            item.update(status="missing_column", message="目标列缺失、不唯一或不是链接/文本列")
            continue
        current = protection_rules._playlist_current(values.get(column))
        if current == link["url"]:
            item.update(status="unchanged", message="已是该歌单链接")
            continue
        if current is None or current:
            item.update(status="conflict", message="已有其它内容，已保留")
            continue
        if verify and link.get("verify"):
            check = (probe or probe_page)(link["url"], link.get("playlist_name") or "")
            if not check[0]:
                item.update(status="unverified", message="公开歌单网页校验未通过，未回填")
                continue
        try:
            name = link.get('playlist_name') or ''
            basis = changes.playlist_change(record, column, fields, link['url'], kind, name)
            checked = dispatch.review(EVENT_DOC, EVENT_TAB, 'playlist', basis)
            with dispatch.sending(client, checked, basis, basis['update']):
                client.update_playlist_link(record_id, column, link['url'], field_type=kind, text=name)
        except UnknownWriteResult as exc:
            item.update(status="unknown", message=str(exc))
            break
        except (ImportErrorDetail, ValueError) as exc:
            item.update(status="failed", message=str(exc))
            break
        # 执行边界已逐次读回；不重试，也不在后续平台写完才核对。
        item.update(status="written", message="写入并读回一致")

    counts = {}
    for item in receipt["items"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    receipt["ok"] = bool(counts.get("written") or counts.get("unchanged")) and not any(
        counts.get(key) for key in ("failed", "unknown", "unverified"))
    receipt["message"] = "；".join(
        f"{name} {count}" for name, count in counts.items()) or "没有可回写的项"
    return receipt

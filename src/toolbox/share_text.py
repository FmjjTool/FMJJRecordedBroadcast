"""Pure public-text policy shared by share DTOs and the image renderer.

No Qt, rendering, platform requests or application stores. General credential
inspection remains owned by output_privacy; route-specific allowlists here do
not widen the WebUI response filter. Unknown links and machine paths are hidden.
"""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from toolbox.output_privacy import PrivacyError, _inspection_char, clean_text

_HIDDEN = "[已隐藏敏感信息]"
_NUMERIC = re.compile(r"[0-9]{1,32}\Z")
_ROUTES = {
    ("m.damai.cn", "/damai/detail/item.html"): "itemId",
    ("detail.damai.cn", "/item.htm"): "id",
    ("show.bilibili.com", "/platform/detail.html"): "id",
    ("item.taobao.com", "/item.htm"): "id",
    ("detail.tmall.com", "/item.htm"): "id",
    ("www.goofish.com", "/item"): "id",
    ("goofish.com", "/item"): "id",
    ("haohuo.jinritemai.com", "/views/product/item2"): "id",
    ("haohuo.jinritemai.com", "/views/product/detail"): "id",
    ("haohuo.jinritemai.com", "/ecommerce/trade/detail/index.html"): "id",
    ("mall.bilibili.com", "/detail.html"): "itemsId",
}
# One inspection pass handles network URLs and local paths, including obscured
# schemes/authorities. Match Windows paths first so their slashes are not URLs.
_LOCATIONS = re.compile(
    r"(?P<local>[A-Za-z]:[\\/][^\s<>\"'\[\]()]*|\\\\[^\s<>\"'\[\]()]+|"
    r"file:[^\s<>\"'\[\]()]+|(?<![\w/])/(?:Users|home|tmp|var|etc|mnt|media|Volumes|opt|root)/[^\s<>\"'\[\]()]*)|"
    r"(?P<url>(?:[A-Za-z][A-Za-z0-9+.-]{0,31}:)?//[^\s<>\"'\[\]()]+)",
    re.IGNORECASE,
)


class ShareError(ValueError):
    """Fixed, public-safe share input/service failure."""


def public_link(value):
    """Keep only known public routes and one unambiguous identity parameter.

    Direct calls reject controls, invisibles, userinfo and explicit ports before
    urlsplit can normalize them away. No requests or short-link expansion.
    """
    if (type(value) is not str or not value or len(value) > 4096
            or any(char.isspace() or not _inspection_char(char) or
                   unicodedata.category(char) == "Cs" for char in value)):
        return ""
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or url.username or url.password
                or url.port is not None or not url.hostname):
            return ""
        host = url.hostname.lower()
        key = _ROUTES.get((host, url.path))
        if key:
            query = parse_qs(url.query, keep_blank_values=True, max_num_fields=64)
            values = query.get(key, [])
            if len(values) != 1 or not _NUMERIC.fullmatch(values[0]):
                return ""
            return urlunsplit(("https", host, url.path, urlencode(((key, values[0]),)), ""))
        if (host in ("www.showstart.com", "m.showstart.com")
                and re.fullmatch(r"/event/[0-9]{1,32}/?", url.path)):
            return urlunsplit(("https", host, url.path, "", ""))
        if (host in ("b23.tv", "v.douyin.com")
                and re.fullmatch(r"/[A-Za-z0-9_-]{1,64}/?", url.path)):
            return urlunsplit(("https", host, url.path, "", ""))
    except (ValueError, UnicodeError):
        pass
    return ""


def clean_share_text(value):
    """Inspect the whole field, then replace locations in its display view.

    The same inspection-character rule as the generic privacy gate prevents
    invisible separators bypassing URL/path handling. Two forward cursors map
    replaced spans back to the original, retaining benign joined emoji outside
    locations without allocating a per-character integer offset table.
    """
    if type(value) is not str or len(value) > 32768:
        raise ShareError("分享资料字段过长或格式无效，请减少内容")
    try:
        inspected = clean_text(value)
    except PrivacyError:
        raise ShareError("分享资料文字格式无效，请重新解析") from None
    if inspected == _HIDDEN:
        return _HIDDEN
    if any(unicodedata.category(char) == "Cc" and char not in "\n\r\t" for char in value):
        return _HIDDEN
    inspection = "".join(char for char in value if _inspection_char(char))
    parts = []
    source_pos = inspection_pos = previous = 0
    for match in _LOCATIONS.finditer(inspection):
        while inspection_pos < match.start():
            if _inspection_char(value[source_pos]):
                inspection_pos += 1
            source_pos += 1
        while source_pos < len(value) and not _inspection_char(value[source_pos]):
            source_pos += 1
        start = source_pos
        while inspection_pos < match.end():
            if _inspection_char(value[source_pos]):
                inspection_pos += 1
            source_pos += 1
        parts.append(value[previous:start])
        if match.lastgroup == "local":
            parts.append("[本地路径已隐藏]")
        else:
            parts.append(public_link(match.group()) or "[链接已省略]")
        previous = source_pos
    parts.append(value[previous:])
    return "".join(parts)

# -*- coding: utf-8 -*-
"""四川观察专站的有界选流；只读公开清单，不读取分片/密钥或保存状态（L4）。

分辨率、帧率、带宽均来自 HLS 清单声明，并非媒体实测；未知参数不从
地址里的 4K 等名称推断。独立音视频轨不能降成单视频子流，以免静默丢音轨。
"""
from __future__ import annotations

import math
import re
import time
from urllib.parse import urljoin, urlsplit

from toolbox import webpage_stream

MAX_ROOTS = 12
MAX_REQUESTS = 24
MAX_PLAYLIST_BYTES = 128 * 1024
MAX_TOTAL_BYTES = 1024 * 1024
MAX_VARIANTS = 32
MAX_OPTIONS = 128
MAX_DEPTH = 2
MAX_MEDIA_URIS = 256
TOTAL_SECONDS = 12.0
REQUEST_SECONDS = 2.0
_ATTRS = re.compile(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^,"\r\n]*)', re.I)
_AUDIO_CODECS = ("mp4a", "ac-3", "ec-3", "opus", "flac")


class SelectionError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def _attrs(line):
    raw = line.partition(":")[2]
    attrs, pos = {}, 0
    while pos < len(raw):
        match = _ATTRS.match(raw, pos)
        if match is None:
            raise ValueError("invalid attributes")
        key, value = match.groups()
        key = key.upper()
        if key in attrs:
            raise ValueError("duplicate attributes")
        attrs[key] = value.strip().strip('"')
        pos = match.end()
        if pos < len(raw):
            if raw[pos] != "," or pos + 1 == len(raw):
                raise ValueError("invalid attributes")
            pos += 1
    return attrs


def _number(value, maximum):
    raw = str(value or "")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,3})?", raw):
        return 0
    number = float(raw)
    return number if math.isfinite(number) and 0 < number <= maximum else 0


def _metrics(attrs):
    match = re.fullmatch(r"([0-9]{1,5})[xX]([0-9]{1,5})", attrs.get("RESOLUTION", ""))
    width, height = (map(int, match.groups()) if match else (0, 0))
    if not (0 < width <= 16384 and 0 < height <= 16384):
        width = height = 0
    bandwidth = (_number(attrs.get("BANDWIDTH"), 1000000000)
                 or _number(attrs.get("AVERAGE-BANDWIDTH"), 1000000000))
    return {"width": width, "height": height,
            "fps": _number(attrs.get("FRAME-RATE"), 240),
            "bandwidth": int(bandwidth)}


def _origin(url):
    parts = urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), (
        parts.port or (443 if parts.scheme.lower() == "https" else 80))


def _child_url(uri, parent):
    clean = webpage_stream._media_url(urljoin(parent, uri))
    if not clean:
        return ""
    # 只转交同源已有的签名白名单参数；不覆盖子级参数，不向其它源扩散。
    signed = (webpage_stream._signed_query_parts(urlsplit(parent).query)
              if _origin(clean) == _origin(parent) else [])
    return webpage_stream._append_signed_query(clean, signed)


class _Probe:
    def __init__(self, client, headers, host_ok):
        self.client = client
        self.headers = webpage_stream.sanitize_headers(headers)
        self.headers.setdefault("User-Agent", webpage_stream.UA)
        self.host_ok = host_ok or webpage_stream._default_host_ok
        self.deadline = time.monotonic() + TOTAL_SECONDS
        self.requests = self.bytes = 0
        self.limited = False
        self.drm = False
        self.cache = {}

    def allowed(self, url):
        if webpage_stream._media_url(url) != url:
            return False
        parts = urlsplit(url)
        return webpage_stream._host_allowed(
            (parts.hostname or "").lower(), parts.port, self.host_ok, {})

    def available(self):
        ok = (time.monotonic() < self.deadline and self.requests < MAX_REQUESTS
              and self.bytes < MAX_TOTAL_BYTES)
        self.limited = self.limited or not ok
        return ok

    def read(self, url):
        if url in self.cache:
            return self.cache[url]
        current = url
        result = None
        try:
            for hop in range(4):
                if not self.available() or not self.allowed(current) or not self.available():
                    break
                headers = dict(self.headers)
                headers["Accept-Encoding"] = "identity"
                if _origin(current) != _origin(url):
                    headers.pop("Origin", None)
                # 每个请求均清空临时 Cookie，包括同源重定向及下一个候选。
                self.client.cookies.clear()
                self.requests += 1
                timeout = min(REQUEST_SECONDS, max(0.05, self.deadline - time.monotonic()))
                with self.client.stream("GET", current, headers=headers, timeout=timeout) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location") or ""
                        if not location or hop == 3:
                            break
                        nxt = urljoin(current, location)
                        if webpage_stream._media_url(nxt) != nxt:
                            break
                        current = nxt
                        continue
                    if response.status_code != 200:
                        break
                    if response.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
                        break
                    ctype = response.headers.get("content-type", "").lower().split(";", 1)[0]
                    if ctype not in ("application/vnd.apple.mpegurl", "application/x-mpegurl",
                                      "audio/mpegurl", "audio/x-mpegurl", "text/plain",
                                      "application/octet-stream", "video/x-flv", "video/flv"):
                        break
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        self.bytes += len(chunk)
                        if (self.bytes > MAX_TOTAL_BYTES or len(body) + len(chunk) > MAX_PLAYLIST_BYTES
                                or time.monotonic() >= self.deadline):
                            self.limited = True
                            return None
                        body.extend(chunk)
                        if body.startswith(b"FLV"):
                            result = {"url": current, "hls": False, "text": ""}
                            break
                    if result is not None:
                        break
                    text = bytes(body).decode("utf-8-sig", "replace").strip()
                    if not text.startswith("#EXTM3U"):
                        break
                    if webpage_stream.drm_protected(text):
                        self.drm = True
                        break
                    result = {"url": current, "hls": True, "text": text}
                    break
        except Exception:  # noqa: BLE001 - 不输出原始异常/响应/签名地址
            pass
        self.cache[url] = result
        return result


def _variants(text, parent):
    try:
        return _parse_variants(text, parent)
    except ValueError:
        return [], True


def _parse_variants(text, parent):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not any(line.upper().startswith("#EXT-X-STREAM-INF:") for line in lines):
        return None, False
    groups = {}
    for line in lines:
        if line.upper().startswith("#EXT-X-MEDIA:"):
            attrs = _attrs(line)
            if attrs.get("TYPE") in ("AUDIO", "VIDEO") and attrs.get("GROUP-ID"):
                group = attrs["TYPE"], attrs["GROUP-ID"]
                groups[group] = groups.get(group, False) or "URI" in attrs
    variants, unsupported = [], False
    count = 0
    for index, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        count += 1
        if count > MAX_VARIANTS:
            return [], True
        attrs = _attrs(line)
        if any(kind in attrs and groups.get((kind, attrs[kind]), True)
               for kind in ("AUDIO", "VIDEO")):
            unsupported = True
            continue
        meta = _metrics(attrs)
        codecs = [part.strip().lower() for part in attrs.get("CODECS", "").split(",") if part.strip()]
        if codecs and all(codec.startswith(_AUDIO_CODECS) for codec in codecs):
            continue
        # URI 必须紧随该条声明，允许中间普通注释，但不能借下一变体的 URI。
        uri = ""
        for nxt in lines[index + 1:]:
            if nxt.upper().startswith("#EXT-X-STREAM-INF:"):
                break
            if not nxt.startswith("#"):
                uri = nxt
                break
        if uri:
            url = _child_url(uri, parent)
            if url:
                variants.append(dict(meta, url=url))
    return variants, unsupported


def _media_safe(text, parent, probe):
    """只校验当前清单资源地址，不请求分片/初始化段/密钥。"""
    uris = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            uris.append(line)
        elif line.startswith("#EXT") and re.search(r"\bURI\s*=", line, re.I):
            try:
                attrs = _attrs(line)
            except ValueError:
                return False
            if not attrs.get("URI"):
                return False
            uris.append(attrs["URI"])
        if len(uris) > MAX_MEDIA_URIS:
            probe.limited = True
            return False
    if not uris:
        return False
    checked = set()
    for uri in uris:
        if time.monotonic() >= probe.deadline:
            probe.limited = True
            return False
        url = _child_url(uri, parent)
        if not url:
            return False
        origin = _origin(url)
        if origin not in checked:
            if len(checked) >= 32 or not probe.allowed(url):
                return False
            checked.add(origin)
    return True


def select_stream(candidates, headers, quality="", *, host_ok=None, transport=None):
    """在有限范围比较声明参数并验证最高子清单；失败回退，不访问分片或密钥。"""
    import httpx

    options = {"trust_env": False, "follow_redirects": False, "timeout": REQUEST_SECONDS}
    if transport is not None:
        options["transport"] = transport
    with httpx.Client(**options) as client:
        probe = _Probe(client, headers, host_ok)
        queue, leaves, seen = [], [], {}
        unsupported = False

        def add(item, depth, ancestors):
            if item["url"] in ancestors:
                return
            previous = seen.get(item["url"])
            if previous is not None:
                fields = ("width", "height", "fps", "bandwidth")
                if (item["width"] * item["height"], item["fps"], item["bandwidth"]) > (
                        previous["width"] * previous["height"], previous["fps"], previous["bandwidth"]):
                    previous.update({field: item[field] for field in fields})
                    # 已展开的 master 需把后来的更高父声明传到缺参数子级。
                    # 使用缓存重展开，不增加请求；子级显式声明仍优先。
                    if previous.get("expanded") and previous not in queue:
                        queue.append(previous)
                return
            if len(seen) >= MAX_OPTIONS:
                probe.limited = True
                return
            entry = dict(item, depth=depth, ancestors=ancestors)
            seen[item["url"]] = entry
            queue.append(entry)

        ranked = webpage_stream.rank_candidates(candidates, quality)
        probe.limited = len(ranked) > MAX_ROOTS
        for root in ranked[:MAX_ROOTS]:
            if not probe.available():
                break
            data = probe.read(root["url"])
            if data is None:
                continue
            variants, rejected = _variants(data["text"], data["url"]) if data["hls"] else (None, False)
            unsupported = unsupported or rejected
            if variants is None:
                add(dict(_metrics({}), url=root["url"]), 0, ())
            else:
                for variant in variants:
                    add(variant, 1, (data["url"],))

        requested = str(quality or "").lower().removesuffix("p")
        target = int(requested) if requested in {"2160", "1440", "1080", "720", "480", "360"} else 0

        def key(item):
            return (bool(target and min(item["width"], item["height"]) == target),
                    item["width"] * item["height"], item["fps"], item["bandwidth"])

        expansions = 0
        while queue:
            if expansions >= MAX_OPTIONS * 2 or time.monotonic() >= probe.deadline:
                probe.limited = True
                break
            expansions += 1
            queue.sort(key=key, reverse=True)
            item = queue.pop(0)
            data = probe.read(item["url"])
            if data is None:
                continue
            variants, rejected = _variants(data["text"], data["url"]) if data["hls"] else (None, False)
            unsupported = unsupported or rejected
            if variants is not None:
                item["expanded"] = True
                if item["depth"] >= MAX_DEPTH:
                    probe.limited = True
                    continue
                ancestors = item["ancestors"] + (data["url"],)
                for variant in variants:
                    if not variant["width"]:
                        variant["width"], variant["height"] = item["width"], item["height"]
                    for field in ("fps", "bandwidth"):
                        variant[field] = variant[field] or item[field]
                    add(variant, item["depth"] + 1, ancestors)
                continue
            if data["hls"] and not any(line.startswith("#EXTINF:") for line in data["text"].splitlines()):
                continue
            if data["hls"] and not _media_safe(data["text"], data["url"], probe):
                continue
            leaves.append((item, data))

        # 不能在首个叶子就返回：低档/未知子 master 内也可能再声明更高变体。
        if leaves:
            item, data = max(leaves, key=lambda pair: key(pair[0]))
            dimensions = ("%d×%d（清单声明%s）" % (
                              item["width"], item["height"], "，范围受限" if probe.limited else "")
                          if item["width"] and item["height"] else "参数未知")
            return {"stream": data["url"], "is_hls": data["hls"],
                    "quality": "四川观察 · " + dimensions, "quality_key": "sctv",
                    "quality_selection": {"source": "hls_manifest" if item["width"] else "unknown",
                                          "width": item["width"], "height": item["height"],
                                          "fps": item["fps"], "bandwidth": item["bandwidth"],
                                          "limited": probe.limited, "requests": probe.requests}}
        if probe.drm:
            raise SelectionError("Unsupported", "四川观察未找到可用公开流，探测中发现受 DRM 保护的候选")
        if unsupported:
            raise SelectionError("Unsupported", "四川观察当前清单超出支持范围，或使用独立音视频轨，无法安全选择最高档")
        raise SelectionError("NetworkError", "四川观察已开播，但探测范围内无可用流，将在下次检测重新解析")

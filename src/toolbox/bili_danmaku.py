"""B站视频弹幕（XML→ASS）与 CC 字幕（JSON→SRT）导出。

网络请求仅访问公开的弹幕/字幕接口，不保存 Cookie；单文件限制 16 MiB。
供 B站视频下载完成后附带生成同名 .ass / .srt 文件，失败不影响视频成品。
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import httpx

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_MAX_TEXT = 16 * 1024 * 1024
_SUBTITLE_HOSTS = {"aisubtitle.hdslb.com", "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}

_ASS_HEADER = (
    "[Script Info]\n"
    "Title: Bilibili Danmaku\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n"
    "Timer: 100.0000\n\n"
    "[V4+ Styles]\n"
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
    "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
    "Style: Default,Arial,28,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,"
    "100,100,0,0,1,1.5,0,8,10,10,10,1\n\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)


def _ass_time(seconds: float) -> str:
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    whole = int(seconds % 60)
    centi = int(round((seconds - int(seconds)) * 100))
    if centi >= 100:
        centi = 99
    return f"{hours}:{minutes:02d}:{whole:02d}.{centi:02d}"


def _srt_time(seconds: float) -> str:
    whole = int(seconds)
    millis = int(round((seconds - whole) * 1000))
    if millis >= 1000:
        millis = 999
    hours = whole // 3600
    minutes = (whole % 3600) // 60
    return f"{hours:02d}:{minutes:02d}:{whole % 60:02d},{millis:03d}"


def xml_to_ass(xml_content: str, output_path: str) -> str:
    """B站弹幕 XML → ASS；解析失败或没有可转换条目时返回空串。"""
    try:
        root = ET.fromstring(xml_content)
    except Exception:
        return ""
    tracks = [0.0] * 20
    events = []
    for node in root.findall("d"):
        text = node.text or ""
        parts = (node.get("p") or "").split(",")
        if len(parts) < 4 or not text:
            continue
        try:
            start = float(parts[0])
            mode = int(parts[1])
            color_value = int(parts[3])
        except (TypeError, ValueError):
            continue
        red = (color_value >> 16) & 0xFF
        green = (color_value >> 8) & 0xFF
        blue = color_value & 0xFF
        color = f"&H00{blue:02X}{green:02X}{red:02X}"
        text = text.replace("{", "｛").replace("}", "｝").replace("\n", " ")
        end = start + 7.0
        if mode == 1:
            selected = 0
            for index, last in enumerate(tracks):
                if start >= last:
                    selected = index
                    break
            else:
                selected = int(start) % len(tracks)
            tracks[selected] = start + 4.5
            y = 50 + selected * 45
            effect = f"\\move(1920,{y},-600,{y})\\c{color}"
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{{{effect}}}{text}")
        elif mode == 4:
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{{\\an2\\c{color}}}{text}")
        elif mode == 5:
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{{\\an8\\c{color}}}{text}")
        else:
            events.append(f"Dialogue: 0,{_ass_time(start)},{_ass_time(end)},Default,,0,0,0,,{{\\c{color}}}{text}")
    if not events:
        return ""
    try:
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write(_ASS_HEADER)
            handle.write("\n".join(events))
    except OSError:
        return ""
    return output_path


def json_to_srt(json_content: str, output_path: str) -> str:
    """B站 CC 字幕 JSON → SRT；没有正文时返回空串。"""
    try:
        body = (json.loads(json_content) or {}).get("body") or []
    except (ValueError, TypeError, AttributeError):
        return ""
    lines = []
    for index, item in enumerate(body):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        try:
            start = float(item.get("from", 0.0))
            end = float(item.get("to", 0.0))
        except (TypeError, ValueError):
            continue
        lines.append(str(index + 1))
        lines.append(f"{_srt_time(start)} --> {_srt_time(end)}")
        lines.append(content)
        lines.append("")
    if not lines:
        return ""
    try:
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines))
    except OSError:
        return ""
    return output_path


def _headers(cookie="") -> dict:
    headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _read_limited(response) -> str:
    content = response.content
    if len(content) > _MAX_TEXT:
        return ""
    return content.decode("utf-8", errors="replace")


def fetch_danmaku_xml(cid, cookie="") -> str:
    try:
        with httpx.Client(timeout=15, follow_redirects=True, headers=_headers(cookie)) as client:
            response = client.get("https://api.bilibili.com/x/v1/dm/list.so",
                                  params={"oid": str(int(cid))})
            if response.status_code != 200:
                return ""
            return _read_limited(response)
    except (httpx.HTTPError, ValueError, TypeError):
        return ""


def _subtitle_url(value: str) -> str:
    value = str(value or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    try:
        parts = urlsplit(value)
        if parts.scheme != "https" or parts.hostname not in _SUBTITLE_HOSTS:
            return ""
    except ValueError:
        return ""
    return value


def fetch_subtitle_json(bvid, cid, cookie="") -> str:
    try:
        with httpx.Client(timeout=15, follow_redirects=True, headers=_headers(cookie)) as client:
            response = client.get("https://api.bilibili.com/x/player/v2",
                                  params={"bvid": str(bvid), "cid": str(int(cid))})
            if response.status_code != 200:
                return ""
            payload = response.json() or {}
            subtitles = ((payload.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
            for item in subtitles:
                url = _subtitle_url(item.get("subtitle_url", ""))
                if not url:
                    continue
                subtitle = client.get(url)
                if subtitle.status_code == 200:
                    return _read_limited(subtitle)
    except (httpx.HTTPError, ValueError, TypeError):
        return ""
    return ""


def save_for_video(bvid, cid, stem_path: str, cookie="", cancel_check=None) -> dict:
    """下载弹幕/字幕并写同名 .ass/.srt；返回实际生成的文件路径。"""
    def cancelled():
        return bool(cancel_check and cancel_check())

    result = {}
    if cancelled():
        return result
    danmaku = fetch_danmaku_xml(cid, cookie)
    if danmaku and not cancelled():
        path = xml_to_ass(danmaku, stem_path + ".ass")
        if path:
            result["ass"] = path
    if cancelled():
        return result
    subtitle = fetch_subtitle_json(bvid, cid, cookie)
    if subtitle and not cancelled():
        path = json_to_srt(subtitle, stem_path + ".srt")
        if path:
            result["srt"] = path
    return result
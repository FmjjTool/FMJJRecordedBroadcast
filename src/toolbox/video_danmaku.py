"""作品弹幕抓取（L3）：B站 / AcFun 公开弹幕接口，保存为 JSON + TXT。

只访问公开作品弹幕接口，不使用或保存登录凭据；单响应限制 16 MiB。
其他平台没有公开作品弹幕接口时返回明确的不支持状态，不写空文件。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx

from toolbox.config_manager import export_category_path, get_export_dir_readonly

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 200000
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_PLATFORM_DIRS = {"bili": "B站", "bilibili": "B站", "acfun": "AcFun"}
_SUPPORTED = ("bili", "bilibili", "acfun")


class DanmakuError(RuntimeError):
    pass


def _safe_video_id(value) -> str:
    text = str(value or "").strip()
    if (not text or len(text) > 128 or text in {".", ".."}
            or text.endswith((".", " "))
            or any(ch in text for ch in '\\/:*?"<>|\x00\r\n')
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in text)):
        return ""
    return text


def supported(platform) -> bool:
    return str(platform or "").lower() in _SUPPORTED


def _read_limited(response) -> bytes:
    length = response.headers.get("content-length")
    if length and (not length.isascii() or not length.isdigit()
                   or int(length) > MAX_RESPONSE_BYTES):
        raise DanmakuError("弹幕响应超过安全大小限制")
    content = response.content
    if len(content) > MAX_RESPONSE_BYTES:
        raise DanmakuError("弹幕响应超过安全大小限制")
    return content


def _bili_guest_cookie() -> str:
    """游客设备指纹 + ticket；不读取账号 Cookie。"""
    try:
        from toolbox.bili_comments import _headers
        from toolbox.bili_comments_http import CollectionClient
        from bili.wbi import build_cookie_header
        with CollectionClient(headers=_headers()) as client:
            return build_cookie_header(client, "")
    except Exception:
        return ""


def _bili_cid(ident: str, cookie: str = "") -> str:
    ident = str(ident or "").strip()
    if re.fullmatch(r"BV[A-Za-z0-9]{10}", ident):
        params = {"bvid": ident}
    elif ident.isdigit():
        params = {"aid": ident}
    else:
        raise DanmakuError("无法识别 B站作品 ID")
    try:
        from toolbox.bili_comments import _headers
        from toolbox.bili_comments_http import CollectionClient
        from bili.wbi import build_cookie_header
        with CollectionClient(headers=_headers()) as client:
            if not cookie:
                cookie = build_cookie_header(client, "")
            response = client.get("https://api.bilibili.com/x/web-interface/view",
                                  params=params, headers={"Cookie": cookie})
            if response.status_code != 200:
                raise DanmakuError("B站作品详情读取失败")
            document = response.json() or {}
    except DanmakuError:
        raise
    except (ValueError, TypeError, KeyError):
        raise DanmakuError("B站作品详情读取失败") from None
    except Exception:
        raise DanmakuError("B站作品详情读取失败") from None
    data = document.get("data") or {}
    cid = data.get("cid") or 0
    if not isinstance(cid, int) or cid <= 0:
        raise DanmakuError("B站作品缺少弹幕编号（cid）")
    return str(cid)


def _fetch_bili(ident: str, progress=None) -> list:
    cookie = _bili_guest_cookie()
    cid = _bili_cid(ident, cookie)
    if progress:
        progress("读取 B站弹幕…")
    headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
    if cookie:
        headers["Cookie"] = cookie
    try:
        with httpx.Client(timeout=20, follow_redirects=False, verify=True,
                          trust_env=False, headers=headers) as client:
            response = client.get("https://api.bilibili.com/x/v1/dm/list.so",
                                  params={"oid": cid})
            if response.status_code != 200:
                raise DanmakuError("B站弹幕读取失败")
            content = _read_limited(response)
    except DanmakuError:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        raise DanmakuError("B站弹幕读取失败") from None
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        # The endpoint may return JSON ({"code":...}) on risk-control.
        raise DanmakuError("B站弹幕返回结构无法识别") from None
    records = []
    for node in root.findall("d"):
        text = (node.text or "").strip()
        parts = (node.get("p") or "").split(",")
        if not text or len(parts) < 4:
            continue
        try:
            position = float(parts[0])
            mode = int(parts[1])
            color = int(parts[3])
        except (TypeError, ValueError):
            continue
        records.append({"time": round(max(0.0, position), 3), "text": text,
                        "mode": mode, "color": color, "user": ""})
        if len(records) >= MAX_RECORDS:
            break
    return records


def _fetch_acfun(ident: str, pages: int, progress=None,
                 should_stop=None) -> list:
    from toolbox.acfun_comments import fetch_video_info
    from toolbox.acfun_comments_http import Client
    # 公开弹幕接口无需账号凭据；传固定非空值避免读取本机保存的登录态
    info = fetch_video_info(ident, cookie="public-danmaku")
    video_id = info.get("video_id") or info.get("douga_id") or ""
    if not video_id:
        raise DanmakuError("AcFun 作品详情读取失败")
    records, seen = [], set()
    try:
        with Client() as client:
            pcursor = "1"
            for _page in range(1, max(1, min(pages, 50)) + 1):
                client.check()
                data = client.danmaku(video_id, pcursor)
                items = data.get("danmakus") or []
                if not isinstance(items, list):
                    raise DanmakuError("AcFun 弹幕返回结构无法识别")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    ident_d = str(item.get("danmakuId") or "")
                    if ident_d and ident_d in seen:
                        continue
                    text = str(item.get("body") or "").strip()
                    if not text:
                        continue
                    try:
                        position = int(item.get("position") or 0) / 1000.0
                    except (TypeError, ValueError):
                        position = 0.0
                    records.append({"time": round(max(0.0, position), 3),
                                    "text": text,
                                    "mode": int(item.get("mode") or 1),
                                    "color": int(item.get("color") or 16777215),
                                    "user": str(item.get("userId") or "")})
                    if ident_d:
                        seen.add(ident_d)
                    if len(records) >= MAX_RECORDS:
                        break
                if progress:
                    progress(f"已读取 AcFun 弹幕 {len(records)} 条")
                if should_stop and should_stop():
                    break
                nxt = str(data.get("pcursor") or "")
                if not items or not nxt or nxt in ("no_more", pcursor):
                    break
                pcursor = nxt
    except DanmakuError:
        raise
    except Exception as exc:
        raise DanmakuError(f"AcFun 弹幕读取失败：{exc}") from None
    return records


def fetch_for(platform: str, ident: str, pages: int = 10, progress=None,
              should_stop=None) -> dict:
    """抓取并保存一个作品的弹幕；不支持平台返回 supported=False。"""
    key = str(platform or "").lower()
    if key not in _SUPPORTED:
        return {"supported": False, "count": 0, "files": [],
                "reason": "该平台暂未提供作品弹幕接口"}
    video_id = _safe_video_id(ident)
    if not video_id:
        raise DanmakuError("作品 ID 不符合安全要求")
    if key in ("bili", "bilibili"):
        records = _fetch_bili(video_id, progress=progress)
        platform_name = "B站"
    else:
        records = _fetch_acfun(video_id, pages, progress=progress,
                               should_stop=should_stop)
        platform_name = "AcFun"
    if progress:
        progress(f"弹幕 {len(records)} 条，正在保存…")
    paths = _save(platform_name, video_id, records)
    return {"supported": True, "count": len(records),
            "dir": str(paths["dir"]), "files": paths["files"],
            "reason": ""}


def _save(platform_name: str, video_id: str, records: list) -> dict:
    root = export_category_path("video_danmaku", get_export_dir_readonly())
    out_dir = root / platform_name / video_id
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"弹幕_{video_id}.json"
    txt_path = out_dir / f"弹幕_{video_id}.txt"
    if json_path.exists() or txt_path.exists():
        raise DanmakuError("该作品弹幕已存在，请先检查作品弹幕目录")
    payload = json.dumps({"platform": platform_name, "video_id": video_id,
                          "count": len(records), "records": records},
                         ensure_ascii=False, indent=2)
    lines = []
    for item in records:
        seconds = max(0.0, float(item.get("time") or 0))
        minutes, sec = divmod(seconds, 60)
        hours, minutes = divmod(int(minutes), 60)
        lines.append(f"[{hours:02d}:{minutes:02d}:{sec:06.3f}] {item.get('text', '')}")
    created = []
    for path, data in ((json_path, payload),
                       (txt_path, "\n".join(lines) + ("\n" if lines else ""))):
        try:
            if path.exists():
                raise FileExistsError(path)
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(data)
            created.append(path)
        except FileExistsError:
            _discard(created)
            raise DanmakuError("该作品弹幕已存在，请先检查作品弹幕目录") from None
        except OSError:
            _discard(created)
            raise DanmakuError("弹幕文件保存失败，请检查磁盘与目录权限") from None
    return {"dir": out_dir, "files": [json_path, txt_path]}


def _discard(created: list):
    """只清理本次新建的文件；不触碰已经存在的旧文件。"""
    for path in created:
        try:
            path.unlink()
        except OSError:
            pass
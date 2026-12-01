# -*- coding: utf-8 -*-
"""弹幕烧录成片：视频 + 弹幕包 → 带弹幕的 mp4。

- 输入视频：本软件录制的 .ts/.flv/.mp4（有 `<视频主干>_时间轴.json` 时按 P1 锚点对齐，
  没有时间轴则退回文件名起始时间 + 线性映射）；
- 输入弹幕：弹幕姬导出的 `.jsonl`（逐条 epoch 毫秒）或回放包 `.zip`（data.json）；
- 输出：H.264 mp4，画面沿用弹幕画布版式（右栏：北京时间/在线观众/礼物榜/弹幕列表），
  原音轨直接复制，不重编码。

渲染用 Pillow 逐帧合成（静态侧栏缓存 + 每条弹幕文本只渲染一次），帧管道直接喂给
ffmpeg（优先 NVENC，回退 x264），不落中间帧文件。
"""

from __future__ import annotations

import bisect
import io
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw

from . import image_render
from . import timeline as TL
from . import timecode as TC
from .media_runtime import media_process_environment
from .media_stream_process import pinned_media_executable, spawn_media_stream
from .recording_cover_storage import _local_path as _checked_local_path
from .recording_file_guard import locked_directory
from .subprocess_guard import ProcessError, run as run_process

BEIJING = timezone(timedelta(hours=8))
CHAT_COLORS = ("#7dd3fc", "#c4b5fd", "#f9a8d4", "#86efac", "#fde68a")
CHAT_TYPES = {"WebcastChatMessage": "chat", "WebcastGiftMessage": "gift",
              "DANMU_MSG": "chat", "SEND_GIFT": "gift"}
_MAX_EVENT_BYTES = 16 * 1024 * 1024
_MAX_EVENTS = 50000
_MAX_RENDER_SECONDS = 1800
_MAX_RENDER_FRAMES = 216000
_MAX_TIMELINE_BYTES = 4 * 1024 * 1024
_MAX_TIMELINE_FILES = 1024
_MAX_TIMELINE_ANCHORS = 4096
_MAX_CHAT_BLOCK_PIXELS = 1024 * 1024
_MAX_CHAT_CACHE_BYTES = 16 * 1024 * 1024


class DanmakuRenderError(RuntimeError):
    """弹幕合成失败（视频/弹幕无法读取、ffmpeg 未就绪等）。"""


@dataclass
class RenderOptions:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    font_size: float = 16          # 1280×720 基准字号，按画布缩放
    rows: int = 8
    sidebar_ratio: float = 0.21
    background_alpha: int = 235
    footer: str = "使用信息请标明来源"
    encoder: str = "auto"          # auto / nvenc / x264
    audio: bool = True


def _ffmpeg() -> str:
    from .utils import find_ffmpeg_exe
    return find_ffmpeg_exe()


def _run(args, timeout=8):
    with pinned_media_executable(args[0]) as executable:
        command = [executable, *args[1:]]
        return run_process(command, capture_output=True, timeout=timeout,
                           max_output_bytes=1024 * 1024, env=media_process_environment())


def _probe_video(video, cancel=None):
    from .utils import find_ffprobe_exe
    with pinned_media_executable(find_ffprobe_exe(), probe=True) as executable:
        result = run_process([executable, "-v", "error", "-max_alloc", "67108864",
                              "-protocol_whitelist", "file,pipe,fd",
                              "-format_whitelist", "mpegts,flv,mov",
                              "-show_streams", "-show_format", "-of", "json", str(video)],
                             capture_output=True, timeout=20, max_output_bytes=1024 * 1024,
                             env=media_process_environment(), cancel=cancel)
    try:
        data = json.loads(result.stdout)
        streams = data.get("streams") if isinstance(data, dict) else None
        if (result.returncode != 0 or not isinstance(streams, list)
                or not 0 < len(streams) <= 1024
                or any(not isinstance(stream, dict) for stream in streams)
                or not any(stream.get("codec_type") == "video" for stream in streams)
                or not isinstance(data.get("format"), dict)):
            raise ValueError
        duration = float(data["format"].get("duration", 0))
        if not math.isfinite(duration) or not 0 < duration <= 604800:
            raise ValueError
        return {"duration": duration,
                "has_audio": any(stream.get("codec_type") == "audio" for stream in streams)}
    except Exception:
        raise DanmakuRenderError("无法安全读取视频参数") from None


def _local_file(path):
    parsed = _checked_local_path(os.fspath(path))
    if parsed is None:
        raise DanmakuRenderError("请选择本地录制文件")
    return Path(parsed[0])


def _is_cancelled(cancel):
    return bool(cancel is not None and (cancel.is_set() if hasattr(cancel, "is_set") else cancel()))


def _ts_ms(m: dict) -> Optional[int]:
    try:
        v = float(m.get("timestamp") or m.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    return int(v) if math.isfinite(v) and 0 < v < 253402185600000 else None


def _gift_number(value, default, minimum):
    value = value or default
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not minimum <= value <= 1000000000:
        raise DanmakuRenderError("弹幕礼物数值无效或超过安全范围")
    return value


def _bundle_casts(path, checkpoint):
    """Read only event JSON; attached covers and recordings are never extracted."""
    def check():
        if checkpoint:
            checkpoint()

    def reject_constant(_value):
        raise ValueError

    class Sink(io.BytesIO):
        def write(self, block):
            check()
            if self.tell() + len(block) > _MAX_EVENT_BYTES:
                raise DanmakuRenderError("弹幕数据超过安全大小限制")
            return super().write(block)

    try:
        check()
        if path.suffix.lower() == ".json":
            with path.open("rb") as stream:
                raw = stream.read(_MAX_EVENT_BYTES + 1)
            if len(raw) > _MAX_EVENT_BYTES:
                raise ValueError
        elif path.suffix.lower() == ".zip":
            from archive_safety import BoundedZip
            with BoundedZip(path, max_archive=_MAX_EVENT_BYTES, max_entries=2048,
                            max_member=_MAX_EVENT_BYTES, max_total=4 * _MAX_EVENT_BYTES,
                            max_ratio=300, seconds=60) as archive, Sink() as output:
                if "data.json" not in archive.infos:
                    raise ValueError
                archive.copy("data.json", output, limit=_MAX_EVENT_BYTES)
                raw = output.getvalue()
        else:
            raise ValueError
        check()
        bundle = json.loads(raw.decode("utf-8-sig"), parse_constant=reject_constant)
        casts = bundle.get("casts") if isinstance(bundle, dict) else None
        if not isinstance(casts, list) or len(casts) > _MAX_EVENTS:
            raise ValueError
        for index, cast in enumerate(casts):
            if index % 256 == 0:
                check()
            if not isinstance(cast, dict):
                raise ValueError
            timestamp = cast.get("timestamp") or cast.get("ts") or 0
            if (not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool)
                    or not math.isfinite(timestamp) or not 0 < timestamp < 253402185600000
                    or any(cast.get(key) is not None and not isinstance(cast[key], dict)
                           for key in ("user", "gift"))):
                raise ValueError
        return casts
    except DanmakuRenderError:
        raise
    except Exception:
        raise DanmakuRenderError("弹幕包无效或超过安全范围") from None


def load_events(path, *, checkpoint=None) -> list[dict]:
    """读弹幕包 → 统一事件列表（按时间排序）。"""
    path = _local_file(path)
    casts = None
    with locked_directory(path.parent) as directory, directory.file(path.name) as pinned:
        if not 0 < pinned.size <= _MAX_EVENT_BYTES:
            raise DanmakuRenderError("弹幕文件超过安全大小限制")
        if path.suffix.lower() in (".jsonl", ".txt"):
            casts = []
            with open(path, encoding="utf-8") as fh:
                while True:
                    if checkpoint:
                        checkpoint()
                    line = fh.readline(65537)
                    if not line:
                        break
                    if len(line) > 65536:
                        raise DanmakuRenderError("弹幕单条记录过长")
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        casts.append(json.loads(line))
                    except ValueError:
                        continue
                    if len(casts) > _MAX_EVENTS:
                        raise DanmakuRenderError("弹幕记录过多")
        else:
            casts = _bundle_casts(path, checkpoint)
        if not isinstance(casts, list) or len(casts) > _MAX_EVENTS:
            raise DanmakuRenderError("弹幕记录过多或结构无效")

    events = []
    for index, m in enumerate(casts):
        if checkpoint and index % 256 == 0:
            checkpoint()
        if not isinstance(m, dict):
            continue
        method = str(m.get("method") or "")
        kind = CHAT_TYPES.get(method)
        if not kind:
            continue
        ts = _ts_ms(m)
        if not ts:
            continue
        user = m.get("user") if isinstance(m.get("user"), dict) else {}
        nick = str(user.get("name") or m.get("nickname") or "观众")[:80]
        gift = m.get("gift") if isinstance(m.get("gift"), dict) else {}
        if kind == "gift" and not gift:
            continue
        count = _gift_number(gift.get("count"), 1, 1)
        price = _gift_number(gift.get("price"), 0, 0)
        if kind == "gift":
            body = "送出了 %s ×%s" % (str(gift.get("name") or "礼物")[:80],
                                      count)
        else:
            body = str(m.get("content") or "")[:600]
            if not body:
                continue
        events.append({"ts": ts, "kind": kind, "nick": nick, "body": body,
                       "gift_name": str(gift.get("name") or "")[:80],
                       "gift_count": count, "gift_price": price})
    events.sort(key=lambda e: e["ts"])
    return events


# ==================== 时间映射 ====================

def _load_timeline(video):
    """Read this recording's sidecar without the generic unbounded loader."""
    path = Path(os.path.splitext(os.fspath(video))[0] + "_时间轴.json")
    try:
        with locked_directory(path.parent) as directory, directory.file(path.name) as pinned:
            if not 0 < pinned.size <= _MAX_TIMELINE_BYTES:
                raise ValueError
            with path.open("rb") as stream:
                raw = stream.read(_MAX_TIMELINE_BYTES + 1)
            if len(raw) != pinned.size:
                raise ValueError
        data = json.loads(raw.decode("utf-8"))
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list) or not 0 < len(files) <= _MAX_TIMELINE_FILES:
            raise ValueError
        count = 0
        for entry in files:
            if (not isinstance(entry, dict) or not isinstance(entry.get("file"), str)
                    or not entry["file"] or len(entry["file"]) > 16000
                    or any(ord(ch) < 32 for ch in entry["file"])):
                raise ValueError
            anchors = entry.get("anchors")
            if not isinstance(anchors, list):
                raise ValueError
            count += len(anchors)
            if count > _MAX_TIMELINE_ANCHORS:
                raise ValueError
            for anchor in anchors:
                if (not isinstance(anchor, dict) or type(anchor.get("pts_ms")) is not int
                        or not 0 <= anchor["pts_ms"] <= 604800000
                        or type(anchor.get("wall_ms")) is not int
                        or not 0 < anchor["wall_ms"] < 253402185600000):
                    raise ValueError
        return data
    except FileNotFoundError:
        return None
    except Exception:
        raise DanmakuRenderError("录制时间轴无效或超过安全范围") from None


def resolve_mapping(video, events) -> dict:
    """返回墙钟↔视频时间映射：{"timeline": tl|None, "base_wall": ms}。"""
    tl = _load_timeline(video)
    if tl:
        wall = TL.anchor_wall_ms(tl, video)
        if wall is not None:
            return {"timeline": tl, "base_wall": wall}
    base = TC.parse_start_time(video)
    if base is None and events:
        base = datetime.fromtimestamp(events[0]["ts"] / 1000)
    if base is None:
        raise DanmakuRenderError("视频没有时间轴、文件名也没有录制时间，无法对齐弹幕")
    return {"timeline": None, "base_wall": int(base.timestamp() * 1000)}


def _wall_to_video_ms(mapping, wall_ms, video) -> int:
    tl = mapping["timeline"]
    if tl:
        got = TL.video_ms_for_wall(tl, wall_ms, video)
        if got is not None:
            return got
    return int(wall_ms - mapping["base_wall"])


def _video_to_wall_ms(mapping, video_ms, video) -> int:
    tl = mapping["timeline"]
    if tl:
        got = TL.wall_ms_for_video(tl, video_ms, video)
        if got is not None:
            return got
    return int(mapping["base_wall"] + video_ms)


def pick_window(events, mapping, video, seconds: float) -> tuple[int, int]:
    """没有指定起点时，挑弹幕最密集的一段（chat 权重 2、礼物 1）。"""
    times = [_wall_to_video_ms(mapping, e["ts"], video) for e in events]
    weights = [0]
    for event in events:
        weights.append(weights[-1] + (2 if event["kind"] == "chat" else 1))
    best, best_score = 0, -1
    for i, t in enumerate(times):
        if t < 0:
            continue
        j = bisect.bisect_right(times, t + int(seconds * 1000))
        score = weights[j] - weights[i]
        if score > best_score:
            best, best_score = t, score
    return max(0, best), max(0, best) + int(seconds * 1000)


# ==================== 画面 ====================

class _Layout:
    def __init__(self, opt: RenderOptions):
        self.w, self.h = opt.width, opt.height
        self.scale = min(self.w / 1280, self.h / 720)
        self.sidebar_w = max(220, int(self.w * opt.sidebar_ratio))
        self.sidebar_x = self.w - self.sidebar_w
        self.top = int(200 * self.scale)
        self.footer_h = int(85 * self.scale)
        self.chat_h = self.h - self.top - self.footer_h
        self.font = opt.font_size * self.scale
        self.rows = opt.rows


def _font(size: float, bold=False):
    return image_render.font(max(10, int(size)), bold)


def _wrap(draw, text, fnt, first_w, rest_w, max_lines=None):
    lines, cur, width = [], "", first_w
    for ch in text:
        if draw.textlength(cur + ch, font=fnt) > width and cur:
            lines.append(cur)
            if max_lines is not None and len(lines) >= max_lines:
                return lines
            cur, width = ch, rest_w
        else:
            cur += ch
    lines.append(cur)
    return lines


class _ChatBlock:
    """一条弹幕的预渲染小图（昵称彩色 + 正文，首行给昵称让位）。"""

    def __init__(self, nick, body, gift, lay: _Layout, *, reserve=None):
        self.nick = nick = str(nick)[:80]
        body = str(body)[:600]
        self.head = nick + "："
        size = lay.font
        head_font = _font(size, True)
        body_font = _font(size)
        pad = 12 * lay.scale
        inner = lay.sidebar_w - pad * 2
        self.line_h = max(1, int(size * 1.34))
        max_width = max(1, min(lay.sidebar_w, int(inner) + 2))
        height_limit = min(int(lay.chat_h), _MAX_CHAT_BLOCK_PIXELS // max_width)
        if height_limit <= 0:
            raise DanmakuRenderError("弹幕位图超过安全大小限制")
        max_lines = max(1, (height_limit - 2) // self.line_h)
        # 先用临时画布量宽度，再定小图尺寸
        with Image.new("RGB", (8, 8)) as probe_image:
            probe = ImageDraw.Draw(probe_image)
            head_w = probe.textlength(self.head, font=head_font)
            lines = _wrap(probe, body, body_font, max(40, inner - head_w), inner, max_lines)
            width = max([head_w] + [probe.textlength(t, font=body_font) for t in lines])
        width = max(1, min(max_width, int(min(inner, max(width, 10))) + 2))
        height = max(1, min(height_limit, self.line_h * len(lines) + 2))
        if width * height > _MAX_CHAT_BLOCK_PIXELS:
            raise DanmakuRenderError("弹幕位图超过安全大小限制")
        self.byte_size = width * height * 4
        if reserve is not None:
            reserve(self.byte_size)
        img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        color = CHAT_COLORS[sum(map(ord, nick)) % len(CHAT_COLORS)]
        draw.text((0, 0), self.head, font=head_font, fill=color)
        x, y = head_w, 0
        body_color = "#facc15" if gift else "#ffffff"
        for line in lines:
            draw.text((x, y), line, font=body_font, fill=body_color)
            x, y = 0, y + self.line_h
        self.image = img
        self.height = height


def _cache_block(cache, key, nick, body, gift, lay):
    """Evict old bitmaps before allocating the next RGBA block."""
    if key in cache:
        cache.pop(key).image.close()

    def reserve(needed):
        if needed > _MAX_CHAT_CACHE_BYTES:
            raise DanmakuRenderError("弹幕缓存超过安全大小限制")
        used = sum(block.byte_size for block in cache.values())
        while cache and (len(cache) >= lay.rows * 3 or used + needed > _MAX_CHAT_CACHE_BYTES):
            block = cache.pop(next(iter(cache)))
            used -= block.byte_size
            block.image.close()
        if used + needed > _MAX_CHAT_CACHE_BYTES:
            raise DanmakuRenderError("弹幕缓存超过安全大小限制")

    cache[key] = _ChatBlock(nick, body, gift, lay, reserve=reserve)
    return cache[key]


def _sidebar_overlay(lay: _Layout, opt: RenderOptions) -> Image.Image:
    """静态部分：右侧底色、顶部条、右下角来源文字（只覆盖侧栏，粘贴更快）。"""
    layer = Image.new("RGBA", (lay.sidebar_w, lay.h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    alpha = max(0, min(255, opt.background_alpha))
    d.rectangle((0, 0, lay.sidebar_w, lay.h), fill=(36, 37, 48, alpha))
    d.rectangle((0, 0, lay.sidebar_w, lay.top), fill=(55, 56, 69, alpha))
    d.text((12 * lay.scale, lay.h - 78 * lay.scale),
           opt.footer, font=_font(14 * lay.scale), fill="#d4d4d8")
    return layer


def _gift_ledger_add(sessions, rank, e, wall_s):
    """抖音礼物重复推送按会话增量累计（同 GiftLedger 的简化版）。"""
    key = (e["nick"], e["gift_name"])
    sess = sessions.get(key)
    if sess and (wall_s - sess["time"] > 15 or wall_s < sess["time"]):
        sess = None
    settled = sess["count"] if sess else 0
    delta = max(0, e["gift_count"] - settled)
    if e["gift_count"] == 1 and sess:
        delta = 1
    sessions[key] = {"count": max(e["gift_count"], settled), "time": wall_s}
    if delta:
        row = rank.setdefault(e["nick"], {"giftCount": 0, "totalValue": 0})
        row["giftCount"] += delta
        row["totalValue"] += e["gift_price"] * delta


def _clock_text(wall_ms) -> str:
    return datetime.fromtimestamp(wall_ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _frame_with_overlay(base_rgb: Image.Image, lay: _Layout, opt: RenderOptions,
                        static: Image.Image, wall_ms, blocks, rank, online="—"):
    img = base_rgb
    img.paste(static, (lay.sidebar_x, 0), static)
    draw = ImageDraw.Draw(img, "RGBA")
    inset = int(40 * lay.scale)
    draw.rectangle((inset, inset, lay.w - lay.sidebar_w - inset, lay.h - inset),
                   outline=(255, 255, 255, 40), width=2)

    def shadow(xy, text, size):
        draw.text((xy[0] + 2, xy[1] + 2), text, font=_font(size * lay.scale),
                  fill=(0, 0, 0, 190))
        draw.text(xy, text, font=_font(size * lay.scale), fill="#ffffff")

    # 时钟/来源：压在主画面左上（与弹幕画布一致）
    shadow((20 * lay.scale, 12 * lay.scale), "北京时间（UTC+8）", 24)
    shadow((20 * lay.scale, 45 * lay.scale), _clock_text(wall_ms), 24)

    draw.text((lay.sidebar_x + 12 * lay.scale, 6 * lay.scale),
              "在线观众：" + online, font=_font(14 * lay.scale), fill="#e5e7eb")
    draw.text((lay.sidebar_x + 12 * lay.scale, 34 * lay.scale),
              "礼物贡献榜", font=_font(18 * lay.scale), fill="#ffffff")

    if not rank:
        draw.text((lay.sidebar_x + 12 * lay.scale, 95 * lay.scale), "等待礼物",
                  font=_font(14 * lay.scale), fill="#a1a1aa")
    for i, (user, data) in enumerate(rank[:3]):
        y = (65 + i * 43) * lay.scale
        draw.text((lay.sidebar_x + 12 * lay.scale, y), str(i + 1),
                  font=_font(18 * lay.scale), fill=("#fb7185", "#fb923c", "#facc15")[i])
        draw.ellipse((lay.sidebar_x + 34 * lay.scale, y + 3 * lay.scale,
                      lay.sidebar_x + 64 * lay.scale, y + 33 * lay.scale),
                     fill=CHAT_COLORS[sum(map(ord, user)) % len(CHAT_COLORS)])
        draw.text((lay.sidebar_x + 49 * lay.scale, y + 18 * lay.scale), user[:1],
                  font=_font(15 * lay.scale), fill="#22232c", anchor="mm")
        draw.text((lay.sidebar_x + 74 * lay.scale, y), user,
                  font=_font(15 * lay.scale), fill="#ffffff")
        draw.text((lay.sidebar_x + 74 * lay.scale, y + 20 * lay.scale),
                  "%s 件 · %s 抖币" % (format(data["giftCount"], ","),
                                     format(data["totalValue"], ",")),
                  font=_font(11 * lay.scale), fill="#d4d4d8")

    bottom = lay.top + lay.chat_h - 8 * lay.scale
    for block in reversed(blocks[-lay.rows:]):
        bottom -= block.height
        if bottom < lay.top:
            break
        img.paste(block.image, (int(lay.sidebar_x + 12 * lay.scale), int(bottom)),
                  block.image)
        bottom -= 14 * lay.scale
    return img


def _pick_encoder(opt: RenderOptions) -> list[str]:
    choice = (opt.encoder or "auto").lower()
    if choice in ("nvenc", "auto"):
        res = _run([_ffmpeg(), "-hide_banner", "-encoders"])
        if res.returncode == 0 and b"h264_nvenc" in (res.stdout or b"").split():
            return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21", "-b:v", "0"]
        if choice == "nvenc":
            raise DanmakuRenderError("当前 ffmpeg 不支持 NVENC")
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]


def _render(video, danmaku, out, *, start_ms: Optional[int] = None,
           duration_ms: Optional[int] = None, options: Optional[RenderOptions] = None,
           on_progress: Optional[Callable[[int, int], None]] = None, cancel=None,
           checkpoint=None, deadline=None) -> dict:
    """把一个片段合成成带弹幕的 mp4；返回统计信息。"""
    opt = options or RenderOptions()
    deadline = deadline or time.monotonic() + _MAX_RENDER_SECONDS

    def check():
        if _is_cancelled(cancel):
            raise DanmakuRenderError("弹幕渲染已取消")
        if time.monotonic() >= deadline:
            raise DanmakuRenderError("弹幕渲染超过 30 分钟")
        if checkpoint:
            checkpoint()

    check()
    video = os.path.abspath(str(video))
    if not os.path.isfile(video):
        raise DanmakuRenderError("视频不存在：%s" % video)
    events = load_events(danmaku, checkpoint=check)
    if not events:
        raise DanmakuRenderError("弹幕包里没有可渲染的弹幕/礼物")
    info = _probe_video(video, cancel=lambda: (check() or False))
    total_ms = int(info["duration"] * 1000)
    mapping = resolve_mapping(video, events)

    if start_ms is None:
        start_ms, end_ms = pick_window(events, mapping, video,
                                      (duration_ms or 60_000) / 1000)
        if duration_ms:
            end_ms = start_ms + duration_ms
    else:
        end_ms = total_ms if duration_ms is None else start_ms + duration_ms
    start_ms = max(0, min(int(start_ms), max(0, total_ms - 1000)))
    end_ms = min(int(end_ms), total_ms)
    if end_ms - start_ms < 1000:
        raise DanmakuRenderError("片段太短（%d ms），至少 1 秒" % (end_ms - start_ms))

    # 预计算每条弹幕在视频里的出现时间
    prepared = []
    for index, e in enumerate(events):
        if index % 256 == 0:
            check()
        at = _wall_to_video_ms(mapping, e["ts"], video)
        if at < start_ms - 2000:
            # 起点之前的礼物仍要进榜
            prepared.append({"event": e, "at": at, "before": True})
            continue
        if at > end_ms:
            continue
        prepared.append({"event": e, "at": at, "before": False})
    prepared.sort(key=lambda x: (x["before"], x["at"]))
    upcoming = [p for p in prepared if not p["before"]]
    before = [p for p in prepared if p["before"]]

    lay = _Layout(opt)
    static = _sidebar_overlay(lay, opt)
    block_cache: dict[int, _ChatBlock] = {}
    sessions, rank = {}, {}
    for p in before:
        e = p["event"]
        if e["kind"] == "gift":
            _gift_ledger_add(sessions, rank, e, e["ts"] / 1000)

    fps = max(1, int(opt.fps))
    frames = max(1, int(round((end_ms - start_ms) / 1000 * fps)))
    if frames > _MAX_RENDER_FRAMES:
        raise DanmakuRenderError("渲染帧数超过安全上限，请缩短片段")
    enc = _pick_encoder(opt)

    decode = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
              "-max_alloc", "67108864", "-ss", "%.3f" % (start_ms / 1000),
              "-protocol_whitelist", "file,pipe,fd",
              "-format_whitelist", "mpegts,flv,mov", "-i", video,
              "-t", "%.3f" % ((end_ms - start_ms) / 1000),
              "-vf", "fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,"
                     "pad=%d:%d:(ow-iw)/2:(oh-ih)/2" % (fps, opt.width, opt.height,
                                                       opt.width, opt.height),
              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    encode = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
              "-f", "rawvideo", "-pix_fmt", "rgb24",
              "-s", "%dx%d" % (opt.width, opt.height), "-r", str(fps), "-i", "-"]
    if opt.audio and info.get("has_audio"):
        encode += ["-ss", "%.3f" % (start_ms / 1000),
                   "-t", "%.3f" % ((end_ms - start_ms) / 1000),
                   "-protocol_whitelist", "file,pipe,fd",
                   "-format_whitelist", "mpegts,flv,mov", "-i", video,
                   "-map", "0:v:0", "-map", "1:a?"]
    encode += enc + ["-pix_fmt", "yuv420p"]
    if opt.audio and info.get("has_audio"):
        encode += ["-c:a", "copy", "-shortest"]
    encode += ["-movflags", "+faststart", out]

    dec = encp = None
    stopped = threading.Event()
    failure = []
    cleanup_ok = True
    def supervise():
        while not stopped.wait(0.05):
            try:
                check()
            except Exception as error:
                failure.append(error)
                for proc in (dec, encp):
                    if proc is not None:
                        try:
                            proc.terminate()
                        except Exception:
                            failure.append(DanmakuRenderError("弹幕渲染停止失败"))
                return

    watcher = threading.Thread(target=supervise, daemon=True, name="danmaku-render-control")
    frame_size = opt.width * opt.height * 3
    cursor = 0
    last_raw = None
    try:
        check()
        watcher.start()
        dec = spawn_media_stream(decode, timeout=_MAX_RENDER_SECONDS)
        check()
        encp = spawn_media_stream(encode, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  timeout=_MAX_RENDER_SECONDS)
        for idx in range(frames):
            check()
            chunks, received = [], 0
            while received < frame_size:
                part = dec.stdout.read(frame_size - received)
                if not part:
                    break
                chunks.append(part)
                received += len(part)
            raw = b"".join(chunks)
            if len(raw) < frame_size:      # 源视频比预期短：重复上一帧
                raw = last_raw or raw + b"\x00" * (frame_size - len(raw))
            last_raw = raw
            base = Image.frombytes("RGB", (opt.width, opt.height), raw)
            now_ms = start_ms + idx * 1000 / fps
            while cursor < len(upcoming) and upcoming[cursor]["at"] <= now_ms:
                p = upcoming[cursor]
                e = p["event"]
                cursor += 1
                if e["kind"] == "gift":
                    _gift_ledger_add(sessions, rank, e,
                                     _video_to_wall_ms(mapping, p["at"], video) / 1000)
                key = cursor - 1
                _cache_block(block_cache, key, e["nick"], e["body"], e["kind"] == "gift", lay)
            blocks = [block_cache[k] for k in sorted(block_cache)[-lay.rows * 3:]]
            wall_ms = _video_to_wall_ms(mapping, now_ms, video)
            frame = _frame_with_overlay(
                base, lay, opt, static, wall_ms, blocks,
                sorted(rank.items(), key=lambda kv: (-kv[1]["totalValue"],
                                                     -kv[1]["giftCount"], kv[0])))
            try:
                data = memoryview(frame.tobytes())
                while data:
                    check()
                    written = encp.stdin.write(data)
                    if type(written) is not int or not 0 < written <= len(data):
                        raise DanmakuRenderError("弹幕渲染写入失败")
                    data = data[written:]
            finally:
                frame.close()
                if frame is not base:
                    base.close()
            if on_progress:
                on_progress(idx + 1, frames)
    except BaseException as error:
        failure.append(error)
    finally:
        if encp is not None:
            try:
                encp.stdin.close()
            except Exception:
                cleanup_ok = False
        for proc in (dec, encp):
            if proc is None:
                continue
            try:
                if failure:
                    proc.terminate()
                if proc.wait(timeout=60) != 0:
                    failure.append(DanmakuRenderError("弹幕渲染程序执行失败"))
            except Exception:
                cleanup_ok = False
                try:
                    proc.terminate()
                except Exception:
                    pass
            finally:
                try:
                    if not proc.close():
                        cleanup_ok = False
                except Exception:
                    cleanup_ok = False
        stopped.set()
        if watcher.ident is not None:
            watcher.join(2)
            cleanup_ok = cleanup_ok and not watcher.is_alive()
        static.close()
        for block in block_cache.values():
            block.image.close()
    if failure:
        error = failure[0]
        if isinstance(error, DanmakuRenderError):
            raise error
        if not isinstance(error, Exception):
            raise error
        raise DanmakuRenderError("弹幕渲染失败，未发布成片") from None
    if not cleanup_ok:
        raise DanmakuRenderError("弹幕渲染收尾失败，未发布成片")
    if not os.path.exists(out) or os.path.getsize(out) < 1024:
        raise DanmakuRenderError("没有生成有效输出：%s" % out)
    return {"ok": True, "out": out, "start_ms": start_ms, "end_ms": end_ms,
            "frames": frames, "events": len(upcoming),
            "timeline": bool(mapping["timeline"])}


def render(video, danmaku, out, *, start_ms: Optional[int] = None,
           duration_ms: Optional[int] = None, options: Optional[RenderOptions] = None,
           on_progress: Optional[Callable[[int, int], None]] = None, cancel=None) -> dict:
    """有界本地渲染；只发布完整新成片，不覆盖输入或已有输出。"""
    try:
        opt = options or RenderOptions()
        if (type(opt.width) is not int or type(opt.height) is not int
                or not 640 <= opt.width <= 3840 or not 360 <= opt.height <= 2160
                or opt.width % 2 or opt.height % 2
                or type(opt.fps) is not int or not 1 <= opt.fps <= 60
                or type(opt.rows) is not int or not 1 <= opt.rows <= 30
                or not math.isfinite(opt.font_size) or not 8 <= opt.font_size <= 72
                or not math.isfinite(opt.sidebar_ratio) or not 0.1 <= opt.sidebar_ratio <= 0.5
                or type(opt.footer) is not str or len(opt.footer) > 600
                or opt.encoder not in {"auto", "nvenc", "x264"}):
            raise DanmakuRenderError("弹幕渲染参数超过安全范围")
        if _is_cancelled(cancel):
            raise DanmakuRenderError("弹幕渲染已取消")
        video, danmaku, out = map(_local_file, (video, danmaku, out))
        if video.suffix.lower() not in {".ts", ".flv", ".mp4"} or out.suffix.lower() != ".mp4":
            raise DanmakuRenderError("请选择 TS、FLV 或 MP4 视频，并输出为 MP4")
        deadline = time.monotonic() + _MAX_RENDER_SECONDS
        with ExitStack() as stack:
            source_dir = stack.enter_context(locked_directory(video.parent))
            pinned = stack.enter_context(source_dir.file(video.name))
            if not 0 < pinned.size <= 1024 ** 4:
                raise DanmakuRenderError("输入视频超过安全大小限制")
            output_dir = stack.enter_context(locked_directory(out.parent))
            if os.path.lexists(out):
                raise DanmakuRenderError("输出文件已存在，请选择新文件名")
            temporary = stack.enter_context(output_dir.temporary(".mp4"))
            def checkpoint():
                if temporary.size > min(64 * 1024 ** 3, max(16 * 1024 * 1024, pinned.size * 2)):
                    raise DanmakuRenderError("渲染输出超过安全大小限制")
            result = _render(str(video), str(danmaku), str(temporary.path), start_ms=start_ms,
                             duration_ms=duration_ms, options=opt, on_progress=on_progress,
                             cancel=cancel, checkpoint=checkpoint, deadline=deadline)
            checkpoint()
            if _is_cancelled(cancel):
                raise DanmakuRenderError("弹幕渲染已取消")
            published = temporary.publish(out.name)
        result["out"] = str(published)
        return result
    except DanmakuRenderError:
        raise
    except Exception:
        raise DanmakuRenderError("弹幕渲染失败，请检查文件与工具后重试") from None

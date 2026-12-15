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
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw

from . import avatar_cache, image_render
from .danmaku_recorder import short_count_text
from . import timeline as TL
from . import timecode as TC
from .media_runtime import media_process_environment
from .media_stream_process import pinned_media_executable, spawn_media_stream
from .recording_cover_storage import _local_path as _checked_local_path
from .recording_file_guard import locked_directory
from .recording_sidecar_output import locked_recording_directory
from .subprocess_guard import ProcessError, run as run_process

BEIJING = timezone(timedelta(hours=8))
CHAT_COLORS = ("#7dd3fc", "#c4b5fd", "#f9a8d4", "#86efac", "#fde68a")
CHAT_TYPES = {"WebcastChatMessage": "chat", "WebcastEmojiChatMessage": "chat",
              "WebcastGiftMessage": "gift", "WebcastBindingGiftMessage": "gift",
              "DANMU_MSG": "chat", "SEND_GIFT": "gift"}
# 在线观众：房间人数序列 / 房间统计消息带真实人数，只用于顶部「在线观众」
STAT_TYPES = {"RoomSnapshot", "WebcastRoomUserSeqMessage", "WebcastRoomStatsMessage",
              "WebcastMemberMessage", "ONLINE_RANK_COUNT"}
_MAX_EVENT_BYTES = 16 * 1024 * 1024
_MAX_EVENTS = 50000
_MAX_RENDER_SECONDS = 1800
_MAX_RENDER_FRAMES = 216000
_MAX_TIMELINE_BYTES = 4 * 1024 * 1024
_MAX_TIMELINE_FILES = 1024
_MAX_TIMELINE_ANCHORS = 4096
_MAX_CHAT_BLOCK_PIXELS = 1024 * 1024
_MAX_CHAT_CACHE_BYTES = 16 * 1024 * 1024
_PIPE_BUFFER_BYTES = 1024 * 1024
# 全片渲染：按固定分片时长烧录到日期缓存目录，中断后可续载，最后合并
_FULL_SEGMENT_SECONDS = 180
_MIN_FULL_SEGMENT_SECONDS = 10
_MAX_FULL_SEGMENT_SECONDS = 1800
_MAX_FULL_SEGMENTS = 1024
_MAX_FULL_FRAMES = 1296000          # 约 12 小时 @30fps
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_MERGE_SECONDS = 3600
_MAX_AVATAR_BYTES = 512 * 1024
_MAX_AVATAR_PIXELS = 4 * 1024 * 1024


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
    align_first: bool = False      # 只按用户选择将整场弹幕提前到片头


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


def _online_number(m: dict) -> Optional[int]:
    """房间消息里的真实在线人数（roomTotal 优先，memberCount 兜底）。"""
    for key in ("roomTotal", "memberCount"):
        value = m.get(key)
        if type(value) is int and 0 <= value <= 1000000000:
            return value
    # 旧版同步录制只保存房间统计的展示文本。只接受完整十进制人数，
    # 不能从其他消息或“万+”、累计观看等文案中猜测在线人数。
    if m.get("method") == "WebcastRoomStatsMessage":
        content = m.get("content")
        if type(content) is str and re.fullmatch(r"[0-9]{1,10}", content):
            value = int(content)
            if value <= 1_000_000_000:
                return value
    return None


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
        ts = _ts_ms(m)
        if not ts:
            continue
        if method in STAT_TYPES:
            online = _online_number(m)
            if online is None and method == "RoomSnapshot":
                online = short_count_text(m.get("roomTotalStr"))
            if online is not None:
                events.append({"ts": ts, "kind": "stats", "online": online})
            continue
        kind = CHAT_TYPES.get(method)
        if not kind:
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
                       "gift_count": count, "gift_price": price,
                       "repeat_end": type(gift.get("repeatEnd")) is int and gift["repeatEnd"] == 1,
                       "avatar": avatar_cache.checked_url(user.get("avatar")) or ""})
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


def _event_timing(events, mapping, video, total_ms, opt):
    """始终以整段视频为准，分片不能各自消除开头的空档。"""
    first = next(e for e in events if e["kind"] in ("chat", "gift"))
    first_ms = _wall_to_video_ms(mapping, first["ts"], video)
    if opt.align_first and first_ms >= total_ms:
        raise DanmakuRenderError("首条弹幕超出视频时长，请检查是否选了同场弹幕文件")
    return first_ms, max(0, first_ms) if opt.align_first else 0


def pick_window(events, mapping, video, seconds: float, *, advance_ms=0) -> tuple[int, int]:
    """没有指定起点时，挑弹幕最密集的一段（chat 权重 2、礼物 1）。"""
    shown = [e for e in events if e["kind"] in ("chat", "gift")]
    times = [_wall_to_video_ms(mapping, e["ts"], video) - advance_ms for e in shown]
    weights = [0]
    for event in shown:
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
        self.line_h = max(1, int(self.font * 1.34))
        # 弹幕区按画布高度铺满（抖音官方同款：底部对齐、能放多少放多少），
        # opt.rows 只作为下限；顶部留一行空隙，不贴住榜单区。
        fit_rows = max(1, int((self.chat_h - self.line_h) // (self.line_h + 14 * self.scale)))
        self.rows = max(1, min(30, max(int(opt.rows), fit_rows)))
        self.avatar = max(8, int(30 * self.scale))


def _font(size: float, bold=False):
    return image_render.font(max(10, int(size)), bold)


def _wrap(draw, text, fnt, first_w, rest_w, max_lines=None):
    """逐字换行；返回 (行列表, 是否被截断)。"""
    lines, cur, width = [], "", first_w
    for ch in text:
        if draw.textlength(cur + ch, font=fnt) > width and cur:
            lines.append(cur)
            if max_lines is not None and len(lines) >= max_lines:
                return lines, True
            cur, width = ch, rest_w
        else:
            cur += ch
    lines.append(cur)
    return lines, False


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
        # 先用临时画布量宽度，再定小图尺寸；首行要算上昵称宽度，
        # 否则小图比文字窄，右侧会把半个字裁掉（历史 bug）。
        with Image.new("RGB", (8, 8)) as probe_image:
            probe = ImageDraw.Draw(probe_image)
            head_w = probe.textlength(self.head, font=head_font)
            lines, truncated = _wrap(probe, body, body_font,
                                     max(40, inner - head_w), inner, max_lines)
            if truncated:
                lines[-1] = lines[-1] + "…"
            widths = [probe.textlength(t, font=body_font) for t in lines]
            widths[0] += head_w
            width = max(widths)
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
    if e.get("repeat_end"):
        sessions.pop(key, None)
    else:
        sessions[key] = {"count": max(e["gift_count"], settled), "time": wall_s}
    if delta:
        row = rank.setdefault(e["nick"], {"giftCount": 0, "totalValue": 0})
        row["giftCount"] += delta
        row["totalValue"] += e["gift_price"] * delta
    if e.get("avatar"):
        rank.setdefault(e["nick"], {"giftCount": 0, "totalValue": 0})["avatar"] = e["avatar"]


def _clock_text(wall_ms) -> str:
    return datetime.fromtimestamp(wall_ms / 1000, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _online_at(stat_ts, stat_val, wall_ms) -> Optional[int | str]:
    """取 wall_ms 时刻最近一次上报的在线人数。"""
    if not stat_ts:
        return None
    index = bisect.bisect_right(stat_ts, wall_ms) - 1
    return stat_val[index] if index >= 0 else None


def _avatar_thumb(path, size: int):
    """本地头像 → 圆形贴图；解码失败返回 None（调用方回退首字圆形）。"""
    if not path:
        return None
    try:
        path = Path(path)
        with locked_recording_directory(path.parent) as folder, folder.file(path.name) as pinned:
            if not 0 < pinned.size <= _MAX_AVATAR_BYTES:
                return None
            with path.open("rb") as stream:
                raw = stream.read(pinned.size + 1)
            if len(raw) != pinned.size:
                return None
        from archive_safety import decode_image
        with decode_image(raw, max_bytes=_MAX_AVATAR_BYTES,
                          max_pixels=_MAX_AVATAR_PIXELS) as opened:
            source = opened.convert("RGBA")
    except Exception:
        return None
    try:
        side = min(source.size)
        left = (source.width - side) // 2
        top = (source.height - side) // 2
        thumb = source.crop((left, top, left + side, top + side)).resize(
            (size, size), Image.LANCZOS)
        source.close()
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        thumb.putalpha(mask)
        mask.close()
        return thumb
    except Exception:
        return None


def _rank_key(item):
    nick, row = item
    return -row["totalValue"], -row["giftCount"], nick


def _rank_avatar_urls(events):
    """预取和绘制共用榜单口径。优先最终前三和开场前三，其余按贡献补齐。"""
    if not any(e["kind"] == "gift" and e.get("avatar") for e in events):
        return {}
    sessions, rank = {}, {}
    opening, last_ts = [], None
    for e in events:
        if e["kind"] != "gift":
            continue
        # 同一推送包内的礼物时间相同，等整批入榜再取开场前三。
        if not opening and len(rank) >= 3 and e["ts"] != last_ts:
            opening = sorted(rank.items(), key=_rank_key)[:3]
        last_ts = e["ts"]
        _gift_ledger_add(sessions, rank, e, last_ts / 1000)
    ranked = sorted(rank.items(), key=_rank_key)
    urls = {}
    for nick, row in ranked[:3] + opening + ranked:
        if row.get("avatar"):
            urls[nick] = row["avatar"]
            if len(urls) == 8:
                break
    return urls


def _rank_avatars(events, lay: _Layout, check) -> dict:
    """榜单前几名的圆形头像（只读本地缓存；渲染阶段不发网络请求）。"""
    thumbs = {}
    for nick, url in _rank_avatar_urls(events).items():
        check()
        path = avatar_cache.lookup(url)
        thumb = _avatar_thumb(path, lay.avatar) if path else None
        if thumb is not None:
            thumbs[nick] = thumb
    return thumbs


class _Overlay:
    """侧栏分层缓存：静态底 / 榜单头 / 弹幕区 / 时钟，只在内容变化时重绘。

    旧实现每帧把时钟、在线人数、榜单、全部弹幕重新绘一遍（人眼看不到差别，
    但 1080p 30fps 下每帧要跑十几次 FreeType）。现在每帧只做 3～4 次 paste，
    时钟按秒、榜单按内容、弹幕区按「显示中的弹幕块」变化，合成快一个量级。
    """

    def __init__(self, lay: _Layout, opt: RenderOptions):
        self.lay, self.opt = lay, opt
        self.static = _sidebar_overlay(lay, opt)
        self._top_key = self._top = None
        self._chat_key = self._chat = None
        self._clock_key = self._clock = None

    # ---- 静态底：右侧底色 + 顶部条 + 右下角来源 ----

    def _clock_layer(self, wall_ms):
        lay = self.lay
        text = _clock_text(wall_ms)
        if text == self._clock_key:
            return self._clock
        height = max(1, int(90 * lay.scale))
        layer = Image.new("RGBA", (max(1, lay.sidebar_x), height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        for xy, value in (((20 * lay.scale, 12 * lay.scale), "北京时间（UTC+8）"),
                          ((20 * lay.scale, 45 * lay.scale), text)):
            draw.text((xy[0] + 2, xy[1] + 2), value,
                      font=_font(24 * lay.scale), fill=(0, 0, 0, 190))
            draw.text(xy, value, font=_font(24 * lay.scale), fill="#ffffff")
        if self._clock is not None:
            self._clock.close()
        self._clock, self._clock_key = layer, text
        return layer

    def _top_layer(self, online, rank, avatars):
        lay = self.lay
        rows = tuple((user, data["giftCount"], data["totalValue"])
                     for user, data in rank[:3])
        key = (online, rows)
        if key == self._top_key:
            return self._top
        layer = Image.new("RGBA", (lay.sidebar_w, max(1, lay.top)), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        shown = format(online, ",") if isinstance(online, int) else (short_count_text(online) or "—")
        draw.text((12 * lay.scale, 6 * lay.scale), "在线观众：" + shown,
                  font=_font(14 * lay.scale), fill="#e5e7eb")
        draw.text((12 * lay.scale, 34 * lay.scale), "礼物贡献榜",
                  font=_font(18 * lay.scale), fill="#ffffff")
        if not rows:
            draw.text((12 * lay.scale, 95 * lay.scale), "等待礼物",
                      font=_font(14 * lay.scale), fill="#a1a1aa")
        for i, (user, data) in enumerate(rank[:3]):
            y = (65 + i * 43) * lay.scale
            draw.text((12 * lay.scale, y), str(i + 1),
                      font=_font(18 * lay.scale),
                      fill=("#fb7185", "#fb923c", "#facc15")[i])
            box = (int(34 * lay.scale), int(y + 3 * lay.scale))
            avatar = (avatars or {}).get(user)
            if avatar is not None:
                layer.paste(avatar, box, avatar)     # 圆形头像（已带透明遮罩）
            else:
                draw.ellipse((box[0], box[1], box[0] + lay.avatar - 1,
                              box[1] + lay.avatar - 1),
                             fill=CHAT_COLORS[sum(map(ord, user)) % len(CHAT_COLORS)])
                draw.text((box[0] + lay.avatar / 2, box[1] + lay.avatar / 2), user[:1],
                          font=_font(15 * lay.scale), fill="#22232c", anchor="mm")
            draw.text((74 * lay.scale, y), user, font=_font(15 * lay.scale), fill="#ffffff")
            draw.text((74 * lay.scale, y + 20 * lay.scale),
                      "%s 件 · %s 抖币" % (format(data["giftCount"], ","),
                                         format(data["totalValue"], ",")),
                      font=_font(11 * lay.scale), fill="#d4d4d8")
        if self._top is not None:
            self._top.close()
        self._top, self._top_key = layer, key
        return layer

    def _chat_layer(self, blocks):
        lay = self.lay
        key = tuple(id(block) for block in blocks[-lay.rows:])
        if key == self._chat_key:
            return self._chat
        layer = Image.new("RGBA", (lay.sidebar_w, max(1, lay.chat_h)), (0, 0, 0, 0))
        bottom = lay.chat_h - 8 * lay.scale
        for block in reversed(blocks[-lay.rows:]):
            bottom -= block.height
            if bottom < 0:
                break
            layer.paste(block.image, (int(12 * lay.scale), int(bottom)), block.image)
            bottom -= 14 * lay.scale
        if self._chat is not None:
            self._chat.close()
        self._chat, self._chat_key = layer, key
        return layer

    def draw(self, base_rgb, wall_ms, blocks, rank, online=None, avatars=None):
        lay = self.lay
        img = base_rgb
        img.paste(self.static, (lay.sidebar_x, 0), self.static)
        top = self._top_layer(online, rank, avatars)
        img.paste(top, (lay.sidebar_x, 0), top)
        chat = self._chat_layer(blocks)
        if chat is not None:
            img.paste(chat, (lay.sidebar_x, lay.top), chat)
        clock = self._clock_layer(wall_ms)
        if clock is not None:
            img.paste(clock, (0, 0), clock)
        return img

    def close(self):
        for layer in (self.static, self._top, self._chat, self._clock):
            if layer is not None:
                try:
                    layer.close()
                except Exception:
                    pass
        self._top = self._chat = self._clock = None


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
    if not any(e["kind"] in ("chat", "gift") for e in events):
        raise DanmakuRenderError("弹幕包里没有可渲染的弹幕/礼物")
    info = _probe_video(video, cancel=lambda: (check() or False))
    total_ms = int(info["duration"] * 1000)
    mapping = resolve_mapping(video, events)
    first_ms, advance_ms = _event_timing(events, mapping, video, total_ms, opt)

    if start_ms is None:
        start_ms, end_ms = pick_window(events, mapping, video,
                                      (duration_ms or 60_000) / 1000, advance_ms=advance_ms)
        if duration_ms:
            end_ms = start_ms + duration_ms
    else:
        end_ms = total_ms if duration_ms is None else start_ms + duration_ms
    start_ms = max(0, min(int(start_ms), max(0, total_ms - 1000)))
    end_ms = min(int(end_ms), total_ms)
    if end_ms - start_ms < 1000:
        raise DanmakuRenderError("片段太短（%d ms），至少 1 秒" % (end_ms - start_ms))

    # 预计算每条弹幕在视频里的出现时间；房间人数消息单独整理成时间线
    prepared = []
    stat_ts, stat_val = [], []
    for index, e in enumerate(events):
        if index % 256 == 0:
            check()
        if e["kind"] == "stats":
            stat_ts.append(e["ts"])
            stat_val.append(e["online"])
            continue
        at = _wall_to_video_ms(mapping, e["ts"], video) - advance_ms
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
    overlay = _Overlay(lay, opt)
    block_cache: dict[int, _ChatBlock] = {}
    sessions, rank = {}, {}
    tl = mapping["timeline"] or {}
    capture_start = tl.get("danmaku_start_ms")
    opening_cache = (tl.get("platform") == "douyin"
                     and type(capture_start) is int and capture_start > 0
                     and capture_start <= mapping["base_wall"])
    # 仅新同步录制明确标记的预接入消息可填片头。旧包、其他平台和后续分片沿旧行为。
    for i, p in enumerate(before):
        e = p["event"]
        if e["kind"] == "gift":
            _gift_ledger_add(sessions, rank, e, e["ts"] / 1000)
        if (opening_cache and start_ms == 0 and capture_start <= e["ts"]
                and e["ts"] < mapping["base_wall"]):
            _cache_block(block_cache, i - len(before), e["nick"], e["body"],
                         e["kind"] == "gift", lay)
    avatars = _rank_avatars(events, lay, check)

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
              # 半帧边界上 -t 可能比 round 多输出一帧，读满计划帧数后管道会阻塞。
              "-frames:v", str(frames),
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

    dec = encp = decoder = None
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
        # 解码 stdout 是未缓冲管道（bufsize=0）：直接 read(6MB) 每次只拿回 32KB，
        # 1080p 一帧要 190 次唤醒（实测 9 帧/秒）。套一层 1MB 缓冲后读满一帧
        # 只需一次调用，整条管线从 9 帧/秒提到 150+ 帧/秒。
        decoder = io.BufferedReader(dec.stdout, buffer_size=_PIPE_BUFFER_BYTES)
        check()
        encp = spawn_media_stream(encode, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  timeout=_MAX_RENDER_SECONDS)
        for idx in range(frames):
            check()
            chunks, received = [], 0
            while received < frame_size:
                part = decoder.read(frame_size - received)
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
                    _gift_ledger_add(sessions, rank, e, e["ts"] / 1000)
                key = cursor - 1
                _cache_block(block_cache, key, e["nick"], e["body"], e["kind"] == "gift", lay)
            blocks = [block_cache[k] for k in sorted(block_cache)[-lay.rows * 3:]]
            wall_ms = _video_to_wall_ms(mapping, now_ms, video)
            # 北京时间仍跟视频走，只有弹幕、礼物和在线人数使用提前后的时间。
            stats_wall = (_video_to_wall_ms(mapping, now_ms + advance_ms, video)
                          if advance_ms else wall_ms)
            frame = overlay.draw(
                base, wall_ms, blocks, sorted(rank.items(), key=_rank_key),
                online=_online_at(stat_ts, stat_val, stats_wall),
                avatars=avatars)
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
        if decoder is not None:
            try:
                decoder.close()
            except Exception:
                cleanup_ok = False
        overlay.close()
        for block in block_cache.values():
            block.image.close()
        for thumb in avatars.values():
            thumb.close()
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
            "first_event_ms": first_ms, "advance_ms": advance_ms,
            "timeline": bool(mapping["timeline"])}


def _validate_options(opt: RenderOptions):
    if (type(opt.width) is not int or type(opt.height) is not int
            or not 640 <= opt.width <= 3840 or not 360 <= opt.height <= 2160
            or opt.width % 2 or opt.height % 2
            or type(opt.fps) is not int or not 1 <= opt.fps <= 60
            or type(opt.rows) is not int or not 1 <= opt.rows <= 30
            or not math.isfinite(opt.font_size) or not 8 <= opt.font_size <= 72
            or not math.isfinite(opt.sidebar_ratio) or not 0.1 <= opt.sidebar_ratio <= 0.5
            or type(opt.footer) is not str or len(opt.footer) > 600
            or type(opt.align_first) is not bool
            or opt.encoder not in {"auto", "nvenc", "x264"}):
        raise DanmakuRenderError("弹幕渲染参数超过安全范围")


def render(video, danmaku, out, *, start_ms: Optional[int] = None,
           duration_ms: Optional[int] = None, options: Optional[RenderOptions] = None,
           on_progress: Optional[Callable[[int, int], None]] = None, cancel=None) -> dict:
    """有界本地渲染；只发布完整新成片，不覆盖输入或已有输出。"""
    try:
        opt = options or RenderOptions()
        _validate_options(opt)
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


# ==================== 全片渲染（分片缓存 + 续载 + 合并） ====================

_SAFE_JOB_NAME_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff_-]+")
_CACHE_SEG_RE = re.compile(r"^seg_\d{4}\.mp4$")
_CACHE_TEMP_RE = re.compile(
    r"^(?:\.recording-package-[0-9a-f]{32}\.(?:mp4|txt)|\.seg_\d{4}_[0-9a-f]{12}\.part\.mp4)$")


def _segment_plan(total_ms: int, segment_ms: int) -> list[tuple[int, int]]:
    """整片按固定时长切分；末尾不足 1 秒的尾巴并入上一片，避免出现过短分片。"""
    starts = list(range(0, max(1, total_ms), segment_ms))
    while len(starts) > 1 and total_ms - starts[-1] < 1000:
        starts.pop()
    return [(start, (starts[i + 1] if i + 1 < len(starts) else total_ms) - start)
            for i, start in enumerate(starts)]


def _recording_day(video: Path) -> str:
    """日期缓存文件夹名：优先取录制文件名里的日期，否则取视频文件修改日期（北京时间）。"""
    day = _name_day(video)
    if day is not None:
        return day.strftime("%Y-%m-%d")
    try:
        return datetime.fromtimestamp(video.stat().st_mtime, BEIJING).strftime("%Y-%m-%d")
    except OSError:
        return datetime.now(BEIJING).strftime("%Y-%m-%d")


def _is_link_dir(path: Path) -> bool:
    junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(junction is not None and junction())


def _job_folder_name(video: Path, digest: str) -> str:
    stem = _SAFE_JOB_NAME_RE.sub("_", Path(video).stem).strip("_ ")[:48] or "video"
    return "%s_%s" % (stem, digest[:10])


def _file_stamp(path: Path) -> dict:
    stat = path.stat()
    return {"path": str(path), "size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}


def _job_digest(video: Path, danmaku: Path, opt: RenderOptions, total_ms: int,
                segment_ms: int) -> str:
    """任务签名：视频、弹幕、渲染参数或分片方案任一变化都会换新缓存目录，不混用旧分片。"""
    signature = {
        # 旧分片可能缺失预接入聊天、在线人数和榜单头像，不能与新渲染混用。
        "version": 3, "video": _file_stamp(video), "danmaku": _file_stamp(danmaku),
        **_options_dict(opt),
        "total_ms": total_ms, "segment_seconds": segment_ms,
    }
    raw = json.dumps(signature, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _ensure_cache_dir(path: Path, label: str):
    try:
        if os.path.lexists(path):
            if _is_link_dir(path) or not path.is_dir():
                raise DanmakuRenderError("%s不可用，请选择其他文件夹" % label)
        else:
            path.mkdir()
    except DanmakuRenderError:
        raise
    except OSError:
        raise DanmakuRenderError("%s无法创建，请检查写入权限或换一个位置" % label) from None


def _read_manifest(job_dir: Path) -> dict:
    """只读取同目录普通单链接文件里的清单；缺失、损坏或越界一律视为没有缓存。"""
    path = job_dir / "manifest.json"
    try:
        with locked_directory(job_dir) as directory, directory.file(path.name) as pinned:
            if not 0 < pinned.size <= _MAX_MANIFEST_BYTES:
                return {}
            with path.open("rb") as handle:
                raw = handle.read(pinned.size + 1)
        if len(raw) != pinned.size:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if (not isinstance(data, dict) or data.get("version") != 1
                or not isinstance(data.get("digest"), str)
                or type(data.get("total_ms")) is not int
                or type(data.get("segment_seconds")) is not int
                or not isinstance(data.get("done"), list)
                or len(data["done"]) > _MAX_FULL_SEGMENTS
                or any(type(i) is not int or not 0 <= i < _MAX_FULL_SEGMENTS
                       for i in data["done"])):
            return {}
        return data
    except Exception:
        return {}


def _write_manifest(job_dir: Path, payload: dict):
    target = job_dir / "manifest.json"
    temp = job_dir / ("manifest.json.%s.part" % uuid.uuid4().hex)
    try:
        with open(temp, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        os.replace(temp, target)
    except OSError:
        raise DanmakuRenderError(
            "分片缓存清单写入失败，请检查缓存目录的写入权限或换一个位置") from None
    finally:
        try:
            if os.path.lexists(temp):
                os.remove(temp)
        except OSError:
            pass


def _clean_stale_cache_temps(job_dir: Path):
    """清掉上次被强行中断留下的临时文件（只限本工具的临时命名）。"""
    try:
        with os.scandir(job_dir) as listing:
            for item in listing:
                if (_CACHE_TEMP_RE.match(item.name)
                        and not item.is_symlink() and item.is_file()):
                    try:
                        os.remove(item.path)
                    except OSError:
                        pass
    except OSError:
        pass


def _cached_segment_ok(job_dir: Path, name: str, expected_ms: int, limit: int, check) -> bool:
    """续载前逐片校验：普通单链接文件、大小合理、可探测且时长与计划一致。"""
    try:
        with locked_directory(job_dir) as jobdir, jobdir.file(name) as pinned:
            if not 1024 < pinned.size <= limit:
                return False
            check()
            info = _probe_video(str(job_dir / name), cancel=lambda: (check() or False))
            check()
    except DanmakuRenderError:
        check()                     # 取消会让 check 再次抛出；否则只是探测失败
        return False
    except Exception:
        return False
    return abs(info["duration"] * 1000 - expected_ms) <= max(1500.0, expected_ms * 0.02)


def _remove_cached_segment(job_dir: Path, name: str):
    """重渲染前清掉同名旧分片（发布是不覆盖改名，旧文件占名会失败）。"""
    if not _CACHE_SEG_RE.match(name):
        return
    path = job_dir / name
    try:
        if os.path.lexists(path):
            if _is_link_dir(path) or not path.is_file():
                raise DanmakuRenderError("缓存目录中的分片不是普通文件，请更换缓存位置")
            os.remove(path)
    except DanmakuRenderError:
        raise
    except OSError:
        raise DanmakuRenderError(
            "缓存目录中的旧分片无法替换，请关闭占用该文件的程序或更换缓存位置") from None


def _cleanup_job_cache(job_dir: Path, names: list[str]) -> bool:
    """合并成功后清理本任务的分片缓存；目录里还有别的东西就原样保留。"""
    try:
        for name in names + ["manifest.json"]:
            path = job_dir / name
            if os.path.lexists(path):
                if _is_link_dir(path) or not path.is_file():
                    return False
                os.remove(path)
        with os.scandir(job_dir) as listing:
            for item in listing:
                if (_CACHE_TEMP_RE.match(item.name) and not item.is_symlink()
                        and item.is_file()):
                    try:
                        os.remove(item.path)
                    except OSError:
                        return False
        if any(True for _ in job_dir.iterdir()):
            return False
        job_dir.rmdir()
        try:
            job_dir.parent.rmdir()          # 日期目录里没有其他任务时才移除
        except OSError:
            pass
        return True
    except OSError:
        return False


def _merge_segments(list_path: str, target: str, has_audio: bool, check):
    """把全部分片按清单顺序无损拼接（ffmpeg concat 流复制，不重新编码音视频）。"""
    args = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-max_alloc", "67108864",
            "-protocol_whitelist", "file,pipe,fd",
            "-format_whitelist", "concat,mpegts,flv,mov",
            "-f", "concat", "-safe", "0", "-i", list_path,
            "-map", "0:v:0"]
    if has_audio:
        args += ["-map", "0:a?"]
    args += ["-c", "copy", "-movflags", "+faststart", target]
    try:
        with pinned_media_executable(args[0]) as executable:
            result = run_process([executable, *args[1:]], capture_output=True,
                                 timeout=_MAX_MERGE_SECONDS, max_output_bytes=1024 * 1024,
                                 env=media_process_environment(),
                                 cancel=lambda: (check() or False))
    except ProcessError:
        check()
        raise DanmakuRenderError("成片合成失败，分片缓存已保留，可再次开始续载重试") from None
    if result.returncode != 0:
        check()
        raise DanmakuRenderError("成片合成失败，分片缓存已保留，可再次开始续载重试")


def _resume_state_path() -> Path:
    from .config_manager import get_config_dir
    return get_config_dir() / "danmaku_render_state.json"


def _options_dict(opt: RenderOptions) -> dict:
    return {"width": opt.width, "height": opt.height, "fps": opt.fps,
            "font_size": float(opt.font_size), "rows": opt.rows,
            "sidebar_ratio": float(opt.sidebar_ratio),
            "background_alpha": opt.background_alpha, "footer": opt.footer,
            "encoder": opt.encoder, "audio": bool(opt.audio), "align_first": opt.align_first}


def _options_from_dict(value) -> Optional[RenderOptions]:
    if value is None:
        return RenderOptions()
    if not isinstance(value, dict):
        return None
    try:
        opt = RenderOptions(
            width=value["width"], height=value["height"], fps=value["fps"],
            font_size=float(value["font_size"]), rows=value["rows"],
            sidebar_ratio=float(value["sidebar_ratio"]),
            background_alpha=value["background_alpha"], footer=value["footer"],
            encoder=value["encoder"], audio=bool(value["audio"]),
            align_first=value.get("align_first", False))
        if type(opt.background_alpha) is not int or not 0 <= opt.background_alpha <= 255:
            return None
        _validate_options(opt)
        return opt
    except Exception:
        return None


def load_resume_state() -> dict:
    """读取上次全片渲染的现场（视频/弹幕/输出/缓存位置/参数）；缺失或无效返回 {}。"""
    path = _resume_state_path()
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024:
            return {}
        with open(path, "rb") as handle:
            raw = handle.read(16 * 1024 + 1)
        if len(raw) > 16 * 1024:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            return {}
        fields = {}
        for key in ("video", "danmaku", "out", "cache_root"):
            value = data.get(key)
            parsed = _checked_local_path(value) if isinstance(value, str) else None
            if parsed is None:
                return {}
            fields[key] = parsed[0]
        seconds = data.get("segment_seconds")
        fields["segment_seconds"] = (seconds if type(seconds) is int
                                     and _MIN_FULL_SEGMENT_SECONDS <= seconds <= _MAX_FULL_SEGMENT_SECONDS
                                     else _FULL_SEGMENT_SECONDS)
        options = _options_from_dict(data.get("options"))
        if options is None:
            return {}
        fields["options"] = options
        return fields
    except Exception:
        return {}


def save_resume_state(video, danmaku, out, cache_root,
                      segment_seconds: int = _FULL_SEGMENT_SECONDS,
                      options: Optional[RenderOptions] = None) -> bool:
    """记录当前全片渲染现场，软件意外退出或重启后可据此找回并续载。"""
    try:
        from .durable_io import atomic_write_json
        opt = options or RenderOptions()
        atomic_write_json(_resume_state_path(), {
            "version": 1, "video": os.fspath(video), "danmaku": os.fspath(danmaku),
            "out": os.fspath(out), "cache_root": os.fspath(cache_root),
            "segment_seconds": int(segment_seconds), "options": _options_dict(opt)})
        return True
    except Exception:
        return False


def clear_resume_state():
    try:
        path = _resume_state_path()
        if path.is_file() and not path.is_symlink():
            path.unlink()
    except OSError:
        pass


def inspect_full_job(video, danmaku, *, cache_root,
                     segment_seconds: int = _FULL_SEGMENT_SECONDS,
                     options: Optional[RenderOptions] = None) -> dict:
    """只读查看全片渲染缓存现状（不创建目录、不渲染）：共有几片、已完成几片。"""
    try:
        opt = options or RenderOptions()
        _validate_options(opt)
        if (type(segment_seconds) is not int
                or not _MIN_FULL_SEGMENT_SECONDS <= segment_seconds <= _MAX_FULL_SEGMENT_SECONDS):
            return {}
        video, danmaku = _local_file(video), _local_file(danmaku)
        parsed = (_checked_local_path(os.fspath(cache_root))
                  if isinstance(cache_root, (str, os.PathLike)) else None)
        if parsed is None:
            return {}
        cache_root = Path(parsed[0])
        if (not video.is_file() or _is_link_dir(cache_root) or not cache_root.is_dir()):
            return {}
        info = _probe_video(str(video))
        total_ms = int(round(info["duration"] * 1000))
        if total_ms < 1000:
            return {}
        segments = _segment_plan(total_ms, segment_seconds * 1000)
        if len(segments) > _MAX_FULL_SEGMENTS:
            return {}
        digest = _job_digest(video, danmaku, opt, total_ms, segment_seconds * 1000)
        job_dir = cache_root / _recording_day(video) / _job_folder_name(video, digest)
        if _is_link_dir(job_dir) or not job_dir.is_dir():
            return {}
        manifest = _read_manifest(job_dir)
        if (manifest.get("digest") != digest or manifest.get("total_ms") != total_ms
                or manifest.get("segment_seconds") != segment_seconds * 1000):
            return {}
        done = 0
        with locked_directory(job_dir) as jobdir:
            for index, name in enumerate("seg_%04d.mp4" % i for i in range(len(segments))):
                if index not in manifest["done"]:
                    continue
                try:
                    with jobdir.file(name) as pinned:
                        if 1024 < pinned.size <= 64 * 1024 ** 3:
                            done += 1
                except Exception:
                    continue
        return {"segments": len(segments), "done": done, "complete": done == len(segments),
                "cache_dir": str(job_dir), "total_ms": total_ms}
    except Exception:
        return {}


def render_full(video, danmaku, out, *, cache_root,
                segment_seconds: int = _FULL_SEGMENT_SECONDS,
                options: Optional[RenderOptions] = None,
                on_progress: Optional[Callable[[int, int], None]] = None,
                on_status: Optional[Callable[[str], None]] = None,
                cancel=None) -> dict:
    """渲染全片：整片按分片烧录到「缓存位置/录制日期/任务」目录，可续载，最后合并成片。

    - 每片完成后立即落盘并记入 manifest.json；取消、失败或程序退出后再次开始，
      逐片校验并跳过已完成的分片（从分片续载），只补渲染缺失或损坏的分片；
    - 任务目录由「视频 + 弹幕 + 渲染参数 + 分片方案」的签名决定，改了任一输入会
      自动换新目录，不会混用旧分片；
    - 全部分片完成后用 ffmpeg concat 流复制合并，校验时长后原子发布到 out；
      成功后清理本任务缓存，任何失败都保留缓存供续载。
    """
    try:
        opt = options or RenderOptions()
        _validate_options(opt)
        if (type(segment_seconds) is not int
                or not _MIN_FULL_SEGMENT_SECONDS <= segment_seconds <= _MAX_FULL_SEGMENT_SECONDS):
            raise DanmakuRenderError("分片时长超过安全范围")

        def check():
            if _is_cancelled(cancel):
                raise DanmakuRenderError("弹幕渲染已取消")

        check()
        video, danmaku, out = map(_local_file, (video, danmaku, out))
        parsed_cache = (_checked_local_path(os.fspath(cache_root))
                        if isinstance(cache_root, (str, os.PathLike)) else None)
        if parsed_cache is None:
            raise DanmakuRenderError("缓存位置无效，请选择本地文件夹")
        cache_root = Path(parsed_cache[0])
        if video.suffix.lower() not in {".ts", ".flv", ".mp4"} or out.suffix.lower() != ".mp4":
            raise DanmakuRenderError("请选择 TS、FLV 或 MP4 视频，并输出为 MP4")
        if not video.is_file():
            raise DanmakuRenderError("视频不存在，请重新选择视频")
        if os.path.lexists(out):
            raise DanmakuRenderError("输出文件已存在，请选择新文件名")
        if _is_link_dir(cache_root) or not cache_root.is_dir():
            raise DanmakuRenderError("缓存位置不存在，请选择一个文件夹")

        # 输入按段由 _render 逐次加锁校验；这里不长期持有源文件锁，
        # 否则会让其子目录（缓存目录可能在其下）无法再打开写入。
        video_size = video.stat().st_size
        if not 0 < video_size <= 1024 ** 4:
            raise DanmakuRenderError("输入视频超过安全大小限制")
        if not 0 < danmaku.stat().st_size <= _MAX_EVENT_BYTES:
            raise DanmakuRenderError("弹幕文件超过安全大小限制")
        info = _probe_video(str(video), cancel=lambda: (check() or False))
        total_ms = int(round(info["duration"] * 1000))
        if total_ms < 1000:
            raise DanmakuRenderError("视频太短，无法渲染全片")
        has_audio = bool(info.get("has_audio"))
        events = load_events(danmaku, checkpoint=check)
        if not any(e["kind"] in ("chat", "gift") for e in events):
            raise DanmakuRenderError("弹幕包里没有可渲染的弹幕/礼物")
        first_ms, advance_ms = _event_timing(
            events, resolve_mapping(video, events), video, total_ms, opt)
        missing_avatars = (any(e["kind"] == "gift" for e in events)
                           and not any(e["kind"] == "gift" and e.get("avatar") for e in events))
        del events
        segments = _segment_plan(total_ms, segment_seconds * 1000)
        if len(segments) > _MAX_FULL_SEGMENTS:
            raise DanmakuRenderError("分片数量超过安全上限，请调大分片时长")
        fps = max(1, int(opt.fps))
        seg_frames = [max(1, int(round(dur / 1000 * fps))) for _start, dur in segments]
        total_frames = sum(seg_frames)
        if total_frames > _MAX_FULL_FRAMES:
            raise DanmakuRenderError("视频过长，超过全片渲染的安全上限")
        max_output = min(64 * 1024 ** 3, max(16 * 1024 ** 2, video_size * 2))

        segment_ms = segment_seconds * 1000
        digest = _job_digest(video, danmaku, opt, total_ms, segment_ms)
        date_dir = cache_root / _recording_day(video)
        job_dir = date_dir / _job_folder_name(video, digest)
        _ensure_cache_dir(date_dir, "日期缓存文件夹")
        _ensure_cache_dir(job_dir, "分片缓存目录")
        names = ["seg_%04d.mp4" % i for i in range(len(segments))]
        manifest = _read_manifest(job_dir)
        matching = (manifest.get("digest") == digest
                    and manifest.get("total_ms") == total_ms
                    and manifest.get("segment_seconds") == segment_ms)
        done = set()
        # 注意：这里不长期持有缓存目录锁——_render 每片都会锁视频/弹幕目录，
        # 缓存位置又常在视频目录或其上级/下级，两层目录锁嵌套会互相拒绝。
        # 分片先写同目录的随机临时名，校验通过后再不覆盖改名（失败保留已存分片）。
        _clean_stale_cache_temps(job_dir)
        save_resume_state(video, danmaku, out, cache_root, segment_seconds, opt)
        if matching:
            for index, name in enumerate(names):
                check()
                if (index in manifest["done"]
                        and _cached_segment_ok(job_dir, name, segments[index][1],
                                               max_output, check)):
                    done.add(index)
        reused = len(done)

        def manifest_payload():
            return {"version": 1, "digest": digest, "total_ms": total_ms,
                    "segment_seconds": segment_ms, "segments": len(segments),
                    "done": sorted(done)}

        _write_manifest(job_dir, manifest_payload())
        finished = sum(seg_frames[i] for i in done)
        if on_progress and finished:
            on_progress(finished, total_frames)

        for index, (seg_start, seg_dur) in enumerate(segments):
            check()
            if index in done:
                continue
            if _is_link_dir(job_dir) or not job_dir.is_dir():
                raise DanmakuRenderError("分片缓存目录不可用，请更换缓存位置后重试")
            name = names[index]
            _remove_cached_segment(job_dir, name)
            if on_status:
                on_status("正在渲染全片：第 %d/%d 片%s" % (
                    index + 1, len(segments),
                    "（已从缓存续载 %d 片）" % reused if reused else ""))
            frames = seg_frames[index]
            base = sum(seg_frames[i] for i in done)
            temp_path = job_dir / (".seg_%04d_%s.part.mp4" % (index, uuid.uuid4().hex[:12]))
            try:
                with open(temp_path, "xb"):
                    pass            # 先占住随机临时名，后续由 ffmpeg 写入

                def checkpoint():
                    try:
                        if temp_path.stat().st_size > max_output:
                            raise DanmakuRenderError("渲染输出超过安全大小限制")
                    except OSError:
                        pass

                def report(current, _total, base=base, frames=frames):
                    if on_progress:
                        on_progress(base + min(int(current), frames), total_frames)

                _render(str(video), str(danmaku), str(temp_path),
                        start_ms=seg_start, duration_ms=seg_dur, options=opt,
                        on_progress=report, cancel=cancel, checkpoint=checkpoint)
                check()
                made = _probe_video(str(temp_path), cancel=lambda: (check() or False))
                expected_seg = seg_dur / 1000.0
                if abs(made["duration"] - expected_seg) > max(1.5, expected_seg * 0.02):
                    raise DanmakuRenderError(
                        "第 %d/%d 片渲染校验未通过，已完成的分片保留在缓存目录，可再次开始续载重试"
                        % (index + 1, len(segments)))
                if os.path.lexists(job_dir / name):
                    raise DanmakuRenderError(
                        "缓存目录中的分片无法替换，请关闭占用该文件的程序或更换缓存位置")
                os.replace(temp_path, job_dir / name)
            except OSError:
                raise DanmakuRenderError(
                    "分片缓存写入失败，请检查缓存位置的写入权限或换一个位置") from None
            finally:
                try:
                    if os.path.lexists(temp_path):
                        os.remove(temp_path)
                except OSError:
                    pass
            done.add(index)
            _write_manifest(job_dir, manifest_payload())

        # 合并成片（输出目录可能与缓存目录互为上下级，此时已无缓存目录锁）
        check()
        if on_status:
            on_status("分片已全部完成，正在合成成片（共 %d 片）…" % len(segments))
        list_path = job_dir / ("concat.%s.txt" % uuid.uuid4().hex)
        try:
            with open(list_path, "x", encoding="utf-8", newline="\n") as handle:
                for name in names:
                    line = (job_dir / name).as_posix().replace("'", "'\\''")
                    handle.write("file '%s'\n" % line)
        except OSError:
            raise DanmakuRenderError("成片合成准备失败，分片缓存已保留，可再次开始续载重试") from None
        try:
            with ExitStack() as stack:
                try:
                    output_dir = stack.enter_context(locked_directory(out.parent))
                except OSError:
                    raise DanmakuRenderError(
                        "输出位置不可用，请检查输出文件夹后重试") from None
                temporary = stack.enter_context(output_dir.temporary(".mp4"))
                _merge_segments(str(list_path), str(temporary.path), has_audio, check)
                check()
                if not 1024 < temporary.size <= max_output:
                    raise DanmakuRenderError(
                        "成片合成结果无效，分片缓存已保留，可再次开始续载重试")
                merged = _probe_video(str(temporary.path), cancel=lambda: (check() or False))
                expected = total_ms / 1000.0
                if abs(merged["duration"] - expected) > max(2.0, expected * 0.01):
                    raise DanmakuRenderError(
                        "成片合成时长校验未通过，分片缓存已保留，可再次开始续载重试")
                check()
                published = temporary.publish(out.name)
        finally:
            try:
                if os.path.lexists(list_path):
                    os.remove(list_path)
            except OSError:
                pass

        cleaned = _cleanup_job_cache(job_dir, names)
        clear_resume_state()
        return {"ok": True, "out": str(published), "start_ms": 0, "end_ms": total_ms,
                "frames": total_frames, "segments": len(segments),
                "reused_segments": reused, "cache_dir": str(job_dir),
                "first_event_ms": first_ms, "advance_ms": advance_ms,
                "missing_avatars": missing_avatars, "cache_cleaned": cleaned}
    except DanmakuRenderError:
        raise
    except Exception:
        raise DanmakuRenderError("全片渲染失败，请检查文件与工具后重试") from None


# ==================== 榜单头像预取（渲染前，只写本地缓存） ====================

def prefetch_avatars(danmaku, *, cancel=None, limit=8, budget_seconds=20.0) -> dict:
    """渲染前把榜单前几名头像抓到本地缓存；渲染阶段只读缓存、不联网。

    失败、越界或超预算都只是少一张头像（回退首字圆形），不阻断渲染。
    """
    def check():
        if _is_cancelled(cancel):
            raise DanmakuRenderError("弹幕渲染已取消")

    try:
        check()
        events = load_events(danmaku, checkpoint=check)
        ordered = list(dict.fromkeys(_rank_avatar_urls(events).values()))
        if not ordered:
            return {}
        check()
        return avatar_cache.prepare(ordered, cancel=cancel, limit=max(0, int(limit)),
                                    deadline=time.monotonic() + min(20.0, max(0.0, budget_seconds)))
    except Exception:
        return {}


# ==================== 文件夹自动匹配（选文件夹 → 视频 + 弹幕） ====================

_VIDEO_EXTS = {".ts", ".flv", ".mp4"}
_DANMAKU_EXTS = {".jsonl", ".json", ".zip"}
_MAX_SCAN_ENTRIES = 4096
_MAX_SCAN_DIRS = 256
_DAY_RE = re.compile(r"(?<!\d)(?P<y>\d{4})-?(?P<mo>\d{2})-?(?P<d>\d{2})(?!\d)")
_SEGMENT_SUFFIX_RE = re.compile(r"[_-]\d{3}$")
_RENDER_SUFFIX_RE = re.compile(r"[_-](弹幕|弹幕版|render|danmaku)$")


def _scan_files(root, depth=1):
    """有界枚举目录（不跟随符号链接，最多 depth 层子目录）。"""
    found, queue, entries = [], [(Path(root), 0)], 0
    while queue and entries < _MAX_SCAN_ENTRIES:
        current, level = queue.pop(0)
        try:
            with os.scandir(current) as listing:
                for item in listing:
                    entries += 1
                    if entries > _MAX_SCAN_ENTRIES:
                        break
                    try:
                        if item.is_symlink():
                            continue
                        if item.is_dir():
                            if level < depth and len(queue) < _MAX_SCAN_DIRS:
                                queue.append((Path(item.path), level + 1))
                            continue
                        if item.is_file():
                            found.append(Path(item.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _clean_stem(name) -> str:
    stem = Path(name).stem.lower()
    stem = _RENDER_SUFFIX_RE.sub("", stem)
    return _SEGMENT_SUFFIX_RE.sub("", stem)


def _name_day(path) -> Optional[datetime]:
    match = _DAY_RE.search(Path(path).stem)
    if not match:
        return None
    try:
        return datetime(int(match["y"]), int(match["mo"]), int(match["d"]))
    except ValueError:
        return None


def _pair_rank(video: Path, danmaku: Path, video_start: Optional[datetime]):
    """(等级, 偏差秒, 改动时间偏差, 名字)，越小越优先：
    0 同名 → 1 同日实时记录（room_YYYYMMDD.jsonl）→ 2 带时刻的回放包 → 3 同日文件。
    """
    d_stem = _clean_stem(danmaku.name)
    if _clean_stem(video.name) == d_stem:
        return (0, 0.0, 0.0, d_stem)
    if video_start is None:
        return None
    day = _name_day(danmaku)
    stamp = TC.parse_start_time(danmaku)
    try:
        mtime = datetime.fromtimestamp(danmaku.stat().st_mtime)
        mtime_delta = abs((mtime - video_start).total_seconds())
    except OSError:
        mtime, mtime_delta = None, float("inf")
    if day is not None and stamp is None and day.date() == video_start.date():
        return (1, abs((video_start - day).total_seconds()), mtime_delta, d_stem)
    if stamp is not None and stamp.date() == video_start.date():
        return (2, abs((video_start - stamp).total_seconds()), mtime_delta, d_stem)
    if mtime is not None and mtime.date() == video_start.date():
        return (3, abs((video_start - mtime).total_seconds()), mtime_delta, d_stem)
    return None


def match_folder(folder, *, extra_dirs=()) -> list[dict]:
    """选一个文件夹 → 自动配对「录制视频 + 弹幕文件」（选文件夹即可用）。

    候选目录 = 所选文件夹（含一层子目录）+ 额外的导出目录（默认调用方传入
    「弹幕/实时记录」目录）。配不上弹幕的视频也返回，弹幕留空由用户手选。
    """
    root = _local_file(folder)
    if not root.is_dir():
        raise DanmakuRenderError("请选择一个文件夹")
    files = _scan_files(root)
    for extra in extra_dirs:
        try:
            files.extend(_scan_files(_local_file(extra)))
        except (OSError, DanmakuRenderError):
            continue
    videos, danmaku = [], []
    for path in files:
        suffix = path.suffix.lower()
        if suffix in _VIDEO_EXTS and not _RENDER_SUFFIX_RE.search(path.stem):
            videos.append(path)
        elif suffix in _DANMAKU_EXTS and path.name.lower() != "data.json":
            danmaku.append(path)
    videos = sorted(set(videos), key=lambda p: p.name.lower())
    danmaku = sorted(set(danmaku), key=lambda p: p.name.lower())
    pairs = []
    for video in videos:
        start = TC.parse_start_time(video)
        best = None
        for candidate in danmaku:
            try:
                key = _pair_rank(video, candidate, start)
            except OSError:
                key = None
            if key is not None and (best is None or key < best[0]):
                best = (key, candidate)
        pairs.append({"video": str(video),
                      "danmaku": str(best[1]) if best else "",
                      "start_ms": int(start.timestamp() * 1000) if start else None,
                      "label": video.name + ("  ←  " + best[1].name if best else "  ←  未匹配弹幕")})
    return pairs

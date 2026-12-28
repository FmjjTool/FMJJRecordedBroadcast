# -*- coding: utf-8 -*-
"""直播录制内核（平台无关）：抖音 / B站 同源。

设计依据（两处参考项目，不是凭感觉写的）：

1. 江湖录播（D:/PythonApps/Python版全量）
   - 两种录制方式：「录制流」= ffmpeg -c copy；「下载流」= 直接 GET FLV 并按
     tag 边界落盘（dy/flv_downloader.py）。
   - 下载流的核心价值：CDN 断流后带 Range 续传，只写完整 FLV tag，任何时刻
     文件都能解析；服务端忽略 Range 时绝不 append（换新文件继续录）。
   - ffmpeg 那路必须先发 'q' 优雅收尾，直接 terminate 会丢 mp4 moov。
   - 分段 / 录满 N 分钟停止 / 清晰度按优先级取流（dy/recorder.py、dy/monitor.py）。

2. 录播姬 BililiveRecorder 2.20.0
   - 自动分段模式：Disabled / ByTime / BySize（CuttingMode.cs）；
   - 断流重连间隔 TimingStreamRetry（默认 6s）、无匹配画质重连更久；
   - 弹幕录制、封面保存、按主播名分目录的文件名模板
     （{{roomId}}-{{name}}/录制-{{roomId}}-{{now}}-{{title}}.flv）。

本模块只做「取流 → 录制 → 分段 → 重连 → 状态」，不碰任何 Qt 控件，
便于离屏测试；界面在 gui_qt/live_record_window.py。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import wait

from . import douyin_quality
from .process_tree import assign_job, close_job, create_kill_job
from .douyin_quality import QUALITY_LABEL as DOUYIN_QUALITY_LABEL, QUALITY_ORDER as DOUYIN_QUALITY_ORDER

# ==================== 常量 ====================

_EVENT_WRITE_LOCK = threading.Lock()
# 监控可能还在等待一次取流或房间解析。停止意图立即生效，所有代次共用等待上限。
_MONITOR_SHUTDOWN_SECONDS = 60.0
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_TAG_HDR = 11            # FLV tag 头（11 字节）
_PREV_SIZE = 4           # PreviousTagSize
_FLV_HEADER = 13         # 9 字节文件头 + 4 字节 PreviousTagSize0
_READ_CHUNK = 64 * 1024
_RECONNECT_MIN = 0.8
_RECONNECT_MAX = 10.0
_MAX_RECONNECT = 60
_MB = 1024 * 1024
_MAX_TAG = 16 * _MB      # 单 tag 上限，超过视为失步
_SEAM_GAP_MS = 33        # 接缝处补的帧间隔（约 1 帧）
_SEAM_TOL_MS = 100       # 时间戳回退判定容差

PLATFORMS = {
    "douyin": {"name": "抖音直播", "referer": "https://live.douyin.com/"},
    "bili": {"name": "B站直播", "referer": "https://live.bilibili.com/"},
    "kuaishou": {"name": "快手直播", "referer": "https://live.kuaishou.com/"},
    "weibo": {"name": "微博直播", "referer": "https://weibo.com/"},
    "xiaohongshu": {"name": "小红书直播", "referer": "https://www.xiaohongshu.com/"},
    "netease": {"name": "网易云直播", "referer": "https://look.163.com/"},
    "cctv": {"name": "CCTV直播", "referer": "https://tv.cctv.com/"},
    "custom": {"name": "自定义直播源", "referer": ""},
}

# 弹幕接入：B站/抖音走原生接口，快手/微博/小红书/网易云走页面消息通道；CCTV / 自定义源无弹幕
DANMAKU_PLATFORMS = tuple(key for key in PLATFORMS if key not in ("cctv", "custom"))

# 输出容器：抖音与新增平台默认 TS、B站默认 FLV（用户可在「录制设置 → 输出格式」里改）
OUTPUT_FORMAT_AUTO = "自动（抖音 TS · B站 FLV）"
OUTPUT_FORMATS = (OUTPUT_FORMAT_AUTO, "TS（MPEG-TS）", "FLV")


def resolve_format(platform, settings=None):
    """返回该平台这次录制的容器：'ts' / 'flv'。

    为什么分平台默认：抖音 CDN 断流频繁、时间戳用的是服务器绝对时钟，FLV
    一旦拼接就会花屏，TS 天然能容忍（每个 PES 自带 PTS，可任意拼接）；B站
    FLV 直连稳定、时间戳从 0 起，写 FLV 可以直接落盘、断点续录代价最小。
    快手/微博/小红书/网易云/CCTV/自定义源以 HLS/FLV 为主，只能走 ffmpeg 转封装到 TS。
    """
    v = str((settings or {}).get("output_format") or OUTPUT_FORMAT_AUTO)
    if v.startswith("TS"):
        return "ts"
    if v.startswith("FLV"):
        return "flv"
    return "flv" if platform == "bili" else "ts"


def supports_danmaku(platform):
    return platform in DANMAKU_PLATFORMS


def supports_flv_download(platform):
    """下载流（FLV tag 直写）只适用于原生 FLV 平台；HLS 平台必须走 ffmpeg。"""
    return platform in ("douyin", "bili")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")


def safe_name(s):
    """文件名安全化（主播名可能带 : / * 等非法字符）。"""
    from toolbox.utils import sanitize_filename
    return sanitize_filename(str(s or ""), 80, "未知主播", collapse_ws=False)


def _danmaku_account(platform, platform_root, room):
    """房间号 → 主播目录名；优先读取已绑定主播，其次匹配已有弹幕文件。"""
    room = str(room or "").strip()
    try:
        state = load_state() or {}
        platforms = state.get("platforms") if isinstance(state, dict) else {}
        data = platforms.get(platform) if isinstance(platforms, dict) else {}
        anchors = data.get("anchors") if isinstance(data, dict) else []
        for item in anchors or []:
            if not isinstance(item, dict):
                continue
            if room and str(item.get("room") or "").strip() != room:
                continue
            name = str(item.get("name") or "").strip()
            if name:
                return name
            break
    except Exception:
        pass
    if not room:
        return ""
    try:
        from pathlib import Path
        pattern = re.compile(r"(?<!\d)" + re.escape(room) + r"(?!\d)")
        for child in sorted(Path(platform_root).iterdir(), key=lambda p: p.name):
            if not child.is_dir() or child.name.startswith("."):
                continue
            folder = child / "弹幕"
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                if pattern.search(entry.name):
                    return child.name
    except OSError:
        pass
    return room


def live_danmaku_dir(platform, room=None, *, create=True, realtime=False):
    """独立弹幕输出与录制同主播目录：直播/录制/<平台>/<主播>/弹幕[/实时记录]。"""
    from pathlib import Path
    from toolbox import config_manager as config
    from toolbox.convert_cache_store import ConvertCacheError
    from toolbox.native_media_directory import locked_directory

    try:
        root = config.configured_export_root()
        base = config.export_category_path("live_record", root)
        platform_name = (PLATFORMS.get(platform) or {}).get("name") or str(platform)
        platform_root = base / platform_name
        anchor = _danmaku_account(platform, platform_root, room)
        path = platform_root / safe_name(anchor) / "弹幕" if anchor else platform_root
        if realtime:
            path = path / "实时记录"
        path = config._check_directory_chain(path)
        if create:
            with locked_directory(Path(path), create=True):
                pass
        return Path(path)
    except (OSError, TypeError, ValueError, ConvertCacheError) as exc:
        raise OSError("弹幕保存目录不可用，请检查保存目录和权限") from exc


def record_dir(base_dir, anchor_name, when=None, date_folder=True):
    """主播录制目录：`<保存目录>/<主播名>/<YYYYMMDD>`。

    日期层与「自动整理」一致（8 位 YYYYMMDD），录制文件、弹幕、封面、
    时间轴都写在同一日期文件夹里；date_folder=False 时退回主播目录。
    when 传时间戳用于测试/补偿历史日期，默认当前时间。
    """
    anchor_dir = os.path.join(str(base_dir or ""), safe_name(anchor_name))
    if not date_folder:
        return anchor_dir
    moment = time.localtime(when) if when else time.localtime()
    return os.path.join(anchor_dir, time.strftime("%Y%m%d", moment))


def fmt_duration(sec):
    try:
        sec = int(sec or 0)
    except (TypeError, ValueError):
        sec = 0
    sec = max(0, sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


# ==================== FLV 写入（tag 对齐） ====================

class FlvDownloadError(Exception):
    """不可恢复错误（响应不是 FLV / HTTP 拒绝）。"""


class FlvWriter:
    """按 FLV tag 边界写盘：任何时刻文件都以完整 tag 收尾。

    直播流单个 tag 几 KB，网络分片可能把 tag 切开；只有凑齐
    「11 字节头 + DataSize + 4 字节 PreviousTagSize」才落盘。

    seam_fix=True（「下载流」录制默认开启）时额外做三件事，专治花屏：
      1. tag 校验 + 失步重同步：类型必须是 8/9/18、长度合理、PreviousTagSize
         自洽；不合格就向后扫描重新对齐，绝不把错位字节写进文件；
      2. 接缝对齐：断流重连后丢弃到下一个关键帧为止的视频帧。解码器不会
         再拿到「没有参考帧的 P 帧」，接缝处因此不花屏；
      3. 时间戳续写：把新一段的时间戳整体平移到上一段末尾之后，文件内
         时间戳单调递增（播放器不会因回退而解错帧）。
    """

    def __init__(self, path, resume=False, seam_fix=False, *, sink=None, observe=None):
        self._observe = observe
        self._own_file = sink is None
        if self._own_file:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            sink = open(path, "ab" if resume else "wb")
        self._f = sink
        self.path = path
        self.off = os.path.getsize(path) if resume else 0
        if self._own_file:
            self._f.seek(self.off)
        self._buf = bytearray()
        self._state = 0 if self.off == 0 else 1
        self.tags = 0
        self.seam_fix = seam_fix
        self.dropped = 0          # 失步丢弃的字节段 / 帧数
        self.ts_fixed = 0         # 接缝处的时间戳平移次数
        self._shift = 0           # 当前时间戳平移量（ms）
        self._last = {}           # tag 类型 -> 已写入的最后一个时间戳
        self._seam = False        # 处于「等关键帧」状态
        self._f.flush()

    # ---------- 校验 / 重同步 ----------
    @staticmethod
    def _head_ok(buf, pos, n):
        if n - pos < _TAG_HDR:
            return False
        if buf[pos] not in (8, 9, 18):
            return False
        size = int.from_bytes(buf[pos + 1:pos + 4], "big")
        return 0 < size <= _MAX_TAG

    def _resync(self, buf, pos, n, limit=256 * 1024):
        """从 pos+1 起找下一个自洽的 tag，返回 buf 内新偏移（-1=数据不够）。"""
        end = min(n - _TAG_HDR, pos + limit)
        i = pos + 1
        while i <= end:
            if self._head_ok(buf, i, n):
                size = int.from_bytes(buf[i + 1:i + 4], "big")
                blk = _TAG_HDR + size + _PREV_SIZE
                if n - i < blk:
                    return -1            # tag 没到齐，等更多数据再判
                if int.from_bytes(buf[i + _TAG_HDR + size:i + blk], "big") == size + _TAG_HDR:
                    return i
            i += 1
        return -1

    # ---------- 接缝 ----------
    def begin_seam(self):
        """告知「这是一次重连后的新连接」：丢到下一个关键帧为止。

        必须同时清掉缓冲区里上一连接残留的「半个 tag」——它和新的流首尾不相接，
        留着会让写入器一直等这个永远补不齐的 tag，直到 16MB 兜底才恢复，
        表现就是断流之后整段没录上。
        """
        if self.seam_fix:
            self._seam = True
            del self._buf[:]

    @staticmethod
    def _video_key(head):
        """判断视频 tag 是不是真正可解码的关键帧：True/False，判断不了返回 None。

        AVC/HEVC 的 sequence header（packet type 0）虽然 frame_type 也是 1，
        但它只是解码器配置、不是画面，不能当作接缝闭合点——否则接缝会停在
        配置帧上，后面紧跟的 P 帧照样花屏。
        """
        if not head:
            return None
        flag = head[0]
        if flag & 0x80:                       # enhanced FLV（HEVC / AV1）
            if len(head) > 1 and (flag & 0x0F) == 0:
                return None                   # sequence start
            return (flag >> 4) & 0x07 == 1
        if (flag & 0x0F) != 7:                # 非 AVC：不做关键帧过滤
            return None
        if len(head) > 1 and head[1] == 0:
            return None                       # AVC sequence header
        return (flag >> 4) == 1

    def _fix_ts(self, ttype, raw, head):
        """返回 (写入用时间戳, 是否写入)。"""
        if ttype not in (8, 9):
            return raw + self._shift, True
        ts = raw + self._shift
        last = self._last.get(ttype)
        if last is not None and ts < last - _SEAM_TOL_MS:
            # 时间戳重新起算（新一轮连接）→ 平移到上一段末尾之后
            self._shift += (last + _SEAM_GAP_MS) - ts
            ts = raw + self._shift
            self._seam = True
            self.ts_fixed += 1
        if self._seam:
            if ttype == 8:
                return ts, False              # 关键帧没到之前不收音频
            key = self._video_key(head)
            if key is False:
                return ts, False
            if key is True:
                self._seam = False            # 关键帧到了，接缝闭合
        self._last[ttype] = ts
        return ts, True

    def _flush_tags(self):
        buf = self._buf
        n = len(buf)
        pos = written = 0
        while True:
            if self._state == 0:
                if n - pos < _FLV_HEADER:
                    break
                if bytes(buf[pos:pos + 3]) != b"FLV":
                    raise FlvDownloadError(
                        "响应不是 FLV 流")
                header = bytes(buf[pos:pos + _FLV_HEADER])
                self._f.write(header)
                if self._observe:
                    self._observe("flv", header)
                written += _FLV_HEADER
                pos += _FLV_HEADER
                self.off += _FLV_HEADER
                self._state = 1
                continue
            if n - pos < _TAG_HDR:
                break
            ttype = buf[pos]
            size = int.from_bytes(buf[pos + 1:pos + 4], "big")
            block = _TAG_HDR + size + _PREV_SIZE
            ok = (ttype in (8, 9, 18) and 0 < size <= _MAX_TAG)
            if not ok:
                if not self.seam_fix:
                    # 老行为：按长度硬切（保留向后兼容）
                    if size <= 0 or n - pos < block:
                        break
                else:
                    nxt = self._resync(buf, pos, n)
                    if nxt < 0:
                        break
                    self.dropped += 1
                    pos = nxt
                    continue
            if n - pos < block:
                break
            if self.seam_fix and int.from_bytes(
                    buf[pos + _TAG_HDR + size:pos + block], "big") != size + _TAG_HDR:
                nxt = self._resync(buf, pos, n)   # PreviousTagSize 不自洽 → 失步
                if nxt < 0:
                    break
                self.dropped += 1
                pos = nxt
                continue
            raw_ts = ((buf[pos + 4] << 16) | (buf[pos + 5] << 8)
                      | buf[pos + 6] | (buf[pos + 7] << 24))
            if self.seam_fix:
                head = bytes(buf[pos + _TAG_HDR:pos + _TAG_HDR + min(size, 8)])
                ts, keep = self._fix_ts(ttype, raw_ts, head)
                if not keep:
                    self.dropped += 1
                    pos += block
                    continue
            else:
                ts = raw_ts
            data = bytearray(buf[pos:pos + block])
            data[4] = (ts >> 16) & 0xFF
            data[5] = (ts >> 8) & 0xFF
            data[6] = ts & 0xFF
            data[7] = (ts >> 24) & 0xFF
            data[-4:] = (size + _TAG_HDR).to_bytes(4, "big")
            self._f.write(data)
            if self._observe:
                self._observe("flv", data)
            written += block
            pos += block
            self.off += block
            self.tags += 1
        if pos:
            del buf[:pos]
        return written

    def feed(self, data):
        if not data:
            return 0
        self._buf += data
        if len(self._buf) > 16 * _MB:   # 错位兜底：宁可丢一段也不写坏文件
            if self.seam_fix:
                keep = self._resync(self._buf, 0, len(self._buf))
                if keep > 0:
                    del self._buf[:keep]
                else:
                    del self._buf[:]
            else:
                del self._buf[:]
            self._state = 1
        out = self._flush_tags()
        if out:
            self._f.flush()
        return out

    @property
    def buffered(self):
        return len(self._buf)

    @property
    def consumed(self):
        return self.off + len(self._buf)

    def close(self):
        try:
            self._f.flush()
        finally:
            try:
                if self._own_file:
                    self._f.close()
            except Exception:
                pass


# ==================== 下载流录制 ====================

class StreamDownloader:
    """直接下载 FLV 流（江湖「下载流」等价实现）。

    比 ffmpeg 强：只写完整 tag、断流后自动缝接（关键帧对齐 + 时间戳续写，
    不花屏、不换文件）、可按时间/大小分段、录满 N 分钟自动停。
    stop() 只置标志，由线程自己关文件。
    """

    def __init__(self, url, path, headers=None, stop_minutes=0,
                 segment_minutes=0, segment_mb=0, base_name="record",
                 outdir=None, label="", refresh_url=None, on_media_start=None, quality_session=None):
        self._quality = quality_session
        self._sink = None
        self._cleanup_ok = True
        self.limit_reached = self.counted_disconnect = False
        self.url = url
        self.path = path
        self.headers = dict(headers or {})
        self.stop_minutes = stop_minutes or 0
        self.segment_minutes = segment_minutes or 0
        self.segment_mb = segment_mb or 0
        self.label = label
        self._base = base_name
        self._outdir = outdir or (os.path.dirname(path) or ".")
        # 重连时刷新直链：B站/抖音的 flv 地址有时效（几分钟），只重试旧地址
        # 会在地址过期后永远失败（录播姬每次重连都重新取流，这里对齐）
        self._refresh_url = refresh_url
        self.on_media_start = on_media_start   # (wall_ms, file_path, pts_ms)
        self._anchor_pending = None
        self._stop = threading.Event()
        self._thread = None
        self._start = 0.0
        self._elapsed_at_end = 0
        self._seg_started = 0.0
        self._seg_index = 1
        self._rotations = 0
        self._last_file = path
        self._written = 0
        self._reconnects = 0
        self._stalled = 0
        self._received = 0
        self.error = ""
        self._w = None

    # ---------- 查询 ----------
    def is_active(self):
        return bool(self._thread and self._thread.is_alive()
                    and not self._stop.is_set())

    def elapsed(self):
        if not self._start:
            return 0
        return int(time.time() - self._start) if self.is_active() else int(self._elapsed_at_end)

    def output_of(self):
        return self._last_file

    def bytes_written(self):
        return self._written

    def reconnects(self):
        return self._reconnects

    # ---------- 控制 ----------
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="flvdl-%s" % (self.label or self._base))
        self._thread.start()
        return True

    def stop(self, timeout=8.0):
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
        return self._cleanup_ok and not (t and t.is_alive())

    # ---------- 文件轮转 ----------
    def _new_writer(self, resume=False):
        if self.segment_minutes or self.segment_mb or self._rotations > 0:
            p = os.path.join(self._outdir, "%s_%03d.flv" % (self._base, self._seg_index))
        else:
            p = self.path
        self._last_file = p
        if self._quality:
            from .recording_stream_output import RecordingOutput
            if self._sink is None:
                self._sink = RecordingOutput(p, sidecars=True).open()
            else:
                self._sink.rotate(p)
        w = FlvWriter(p, resume=resume, seam_fix=True, sink=self._sink,
                      observe=self._quality.feed if self._quality else None)
        self._seg_started = time.time()
        self._anchor_pending = p       # 等第一段字节真正写下去再记锚点
        return w

    def _should_segment(self, writer):
        if not writer:
            return False
        if self.segment_minutes and self._seg_started \
                and time.time() - self._seg_started >= self.segment_minutes * 60:
            return True
        if self.segment_mb and writer.off >= self.segment_mb * _MB:
            return True
        return False

    # ---------- 主循环 ----------
    def _run(self):
        backoff = _RECONNECT_MIN
        writer = None
        self._start = time.time()
        self._elapsed_at_end = 0
        reconnecting = False
        try:
            while not self._stop.is_set():
                if self.stop_minutes and time.time() - self._start >= self.stop_minutes * 60:
                    self.limit_reached = True
                    break
                if self._should_segment(writer):
                    writer.close()
                    writer = None
                    self._seg_index += 1
                    continue
                if writer is None:
                    writer = self._new_writer(resume=False)
                    self._w = writer
                    continue

                # 断线重连前刷新直链（地址过期是 B站/抖音断流的常见原因）
                if reconnecting and self._quality:
                    self._quality.reconnects += 1
                if reconnecting and self._refresh_url:
                    try:
                        new_url = self._refresh_url()
                        if new_url:
                            self.url = new_url
                    except Exception:
                        pass
                # 重连后的新连接从「onMetaData + seq header + 关键帧」重新开始，
                # 标记接缝：写入器丢弃到关键帧为止的帧，接缝处才不会花屏
                if reconnecting:
                    try:
                        writer.begin_seam()
                    except Exception:
                        pass

                self.counted_disconnect = False
                got_before = self._received
                try:
                    verdict = self._drain(writer)
                except FlvDownloadError as e:
                    self.error = str(e)
                    break
                except Exception as e:
                    if self._quality and getattr(e, "code", None) == "cleanup":
                        self._cleanup_ok = False
                        break
                    if self._stop.is_set():
                        break
                    if self._quality and (isinstance(e, OSError) or getattr(e, "code", "") in {"budget", "input"}):
                        self.error = "录制输入或输出校验失败"
                        break
                    self.error = "直播流读取中断" if self._quality else str(e)
                    verdict = "error"

                if self._quality:
                    if self._received > got_before:
                        self.error = ""
                    if verdict == "segment":
                        reconnecting = False
                        continue
                    if verdict == "stopped" or self._stop.is_set() or self.limit_reached:
                        break
                    self._quality.breaks += 1
                    self.counted_disconnect = True

                # 连续零进度 → 判定流已结束（避免永远重连）
                if self._received <= got_before:
                    self._stalled += 1
                else:
                    self._stalled = 0
                if self._stalled >= 3:
                    self.error = "连续 %d 次重连都没有新数据，判定流已结束" % self._stalled
                    break

                backoff = _RECONNECT_MIN
                if verdict == "stopped":
                    break
                if self._stop.is_set():
                    break
                reconnecting = True
                self._reconnects += 1
                if self._reconnects >= _MAX_RECONNECT:
                    self.error = "连续重连 %d 次仍失败：%s" % (_MAX_RECONNECT, self.error)
                    break
                self._stop.wait(backoff)
                backoff = min(backoff * 2, _RECONNECT_MAX)
        except (OSError, ValueError):
            self.error = "录制文件无法安全写入"
        finally:
            try:
                if writer:
                    writer.close()
            except OSError:
                self._cleanup_ok = False
            if self._sink:
                self._cleanup_ok &= self._sink.close()
            self._w = None
            self._elapsed_at_end = int(time.time() - self._start) if self._start else 0

    def _drain(self, writer):
        """开一次连接读到断流为止，返回 eof / stopped / segment。

        直播流是「滑动窗口」，不是静态文件：同一字节偏移在两次连接里对应的
        是完全不同的时间点，因此这里不发 Range 续传——每次重连都从流头重新
        拉，由 FlvWriter 的接缝逻辑（关键帧对齐 + 时间戳平移）把新老两段
        缝到一起。这样断流只会丢掉一两帧，不会产生花屏，也不会再换新文件。
        """
        if self._quality:
            from .media_stream_input import open_media_stream
            from .recording_probe import check_douyin_url
            check_douyin_url(self.url)
            response = open_media_stream(self.url, headers=self.headers, cancel=self._stop.is_set)
        else:
            req = urllib.request.Request(self.url)
            for k, v in self.headers.items():
                if v:
                    req.add_header(k, v)
            response = urllib.request.urlopen(req, timeout=90)
        with response as resp:
            if not self._quality:
                code = getattr(resp, "status", None) or resp.getcode()
                if code not in (200, 206):
                    raise FlvDownloadError("HTTP %s" % code)
            while not self._stop.is_set():
                if self._should_segment(writer):
                    return "segment"
                if self.stop_minutes and time.time() - self._start >= self.stop_minutes * 60:
                    self.limit_reached = True
                    return "eof"
                chunk = resp.read(_READ_CHUNK)
                if not chunk:
                    return "eof"
                self._received += len(chunk)
                written = writer.feed(chunk)
                self._written += written
                if written and self._anchor_pending:
                    pending, self._anchor_pending = self._anchor_pending, None
                    if self.on_media_start:
                        try:
                            self.on_media_start(int(time.time() * 1000), pending, 0)
                        except Exception:
                            pass
            return "stopped"


# ==================== 录制流（ffmpeg） ====================

def _recording_is_full_ffmpeg(exe):
    """完整版判定：rawvideo 封装 + https 协议。

    预览/回放解码需要 rawvideo；直播拉流全是 https，需要 TLS。
    TRAE 等工具捆绑的精简版可能带 rawvideo 但没有 TLS——PATH 命中它时
    直播预览/录制会全部静默失败（ffmpeg 报 Protocol not found、0 字节输出），
    必须跳过。
    """
    try:
        r = subprocess.run([exe, "-hide_banner", "-muxers"],
                           capture_output=True, timeout=8)
        if b"rawvideo" not in r.stdout:
            return False
        r = subprocess.run([exe, "-hide_banner", "-protocols"],
                           capture_output=True, timeout=8)
        return b"https" in r.stdout
    except Exception:
        return False


def find_ffmpeg():
    """定位 ffmpeg：缓存 → 候选中优先 rawvideo+https 完整版（PATH 可能命中
    缺 TLS 的精简版）。找不到完整版时回退首个存在的候选（本地文件操作仍可用，
    直播拉流会由调用方报「缺 https」错误）。"""
    from toolbox.utils import find_ffmpeg_exe
    from toolbox.live_video import _ffmpeg_path, _ffmpeg_https
    if _ffmpeg_path[0]:
        return _ffmpeg_path[0]
    candidates = [find_ffmpeg_exe(),
                  "D:/Programs/ffmpeg/bin/ffmpeg.exe",
                  "D:/Program/ffmpeg/bin/ffmpeg.exe",
                  "C:/ffmpeg/bin/ffmpeg.exe"]
    fallback = None
    for exe in candidates:
        if not exe or not os.path.exists(exe):
            continue
        if _recording_is_full_ffmpeg(exe):
            _ffmpeg_path[0] = exe
            _ffmpeg_https[0] = True
            return exe
        if fallback is None:
            fallback = exe
    if fallback:
        _ffmpeg_path[0] = fallback
    return fallback


class FfmpegRecorder:
    """ffmpeg -c copy 录制（江湖「录制流」等价实现）。

    抖音走受控输入、输出与有界诊断丢弃；其它平台沿用文件诊断。
    stderr 不能使用无人读取的 PIPE，以免长跑时写满管道、阻塞媒体输出。

    fmt="ts"（抖音默认）走 MPEG-TS。抖音仅在媒体时间戳和一次性续写
    能力均可确认时，使用 -output_ts_offset 接续同一文件；其余情况新建文件。
    """

    def __init__(self, url, path, headers=None, stop_minutes=0,
                 segment_minutes=0, segment_mb=0, audio_only=False, log_dir=None,
                 fmt="flv", ts_offset_ms=0, on_media_start=None, quality_session=None,
                 resume=None, input_args=None, hls_relay=None):
        self._quality = quality_session
        self._resume_input = resume
        self.resume_capability = None
        self.keep_output = False
        self._cancel = threading.Event()
        self._reader = None
        self._timestamps = None
        self._cleanup_ok = True
        self.limit_reached = False
        self.url = url
        self.path = path
        self.headers = dict(headers or {})
        self.stop_minutes = stop_minutes or 0
        self.segment_minutes = segment_minutes or 0
        self.segment_mb = segment_mb or 0
        self.audio_only = audio_only
        self.log_dir = log_dir or os.path.dirname(path)
        self.fmt = "ts" if (audio_only or fmt == "ts") else "flv"
        self.ts_offset_ms = int(ts_offset_ms or 0)
        self.on_media_start = on_media_start   # (wall_ms, file_path, pts_ms)
        self._media_started = False
        self._proc = None
        self._job = None
        self._errf = None
        self._out = None
        self._pump_t = None
        self._written = 0
        self.start_ts = 0
        self.error = ""
        self._elapsed_at_end = 0
        self.input_args = list(input_args or [])
        self.hls_relay = hls_relay

    def _stop_hls_relay(self):
        """停止 HLS 清单刷新线程并关闭本机回环服务（幂等）。"""
        relay, self.hls_relay = self.hls_relay, None
        if relay is not None:
            try:
                relay.stop()
            except Exception:  # noqa: BLE001 - 收尾失败不覆盖录制结果
                pass

    # ---------- 命令组装 ----------
    def _build_args(self, exe):
        args = [exe, "-hide_banner", "-loglevel", "warning",
                "-rw_timeout", "15000000"]
        hdr = "".join("%s: %s\r\n" % (k, v) for k, v in self.headers.items() if v)
        # -headers 是 HTTP 协议选项，本地 HLS 清单输入不能带；清单中分片的
        # 鉴权已在生成时写入 URL，不再依赖请求头。
        if hdr and self.url.startswith("http"):
            args += ["-headers", hdr]
        # 本地 HLS 清单需要显式放行清单内引用的 http/https 分片协议。
        if self.input_args:
            args += list(self.input_args)
        if self.url.startswith("http"):
            # HTTP 输入断线自动重连（ffmpeg 原生能力，避免一断就退出）。
            # 进程内续流不产生接缝，比反复重启进程干净得多。
            args += ["-reconnect", "1", "-reconnect_streamed", "1",
                     "-reconnect_delay_max", "5"]
        args += ["-i", self.url]
        if self.audio_only:
            args += ["-vn", "-c:a", "copy"]
        else:
            args += ["-c", "copy"]
        if self.stop_minutes:
            args += ["-t", str(int(self.stop_minutes * 60))]
        if self.segment_minutes:
            root, ext = os.path.splitext(self.path)
            args += ["-f", "segment", "-segment_time", str(int(self.segment_minutes * 60)),
                     "-reset_timestamps", "1",
                     "-segment_format", "mpegts" if self.fmt == "ts" else "flv",
                     root + "_%03d" + (ext or ".ts")]
            return args, False
        if self.fmt == "ts":
            if self.ts_offset_ms > 0:
                # 接续上一次录制的时间戳，追加到同一 .ts 上不会出现回退跳变
                args += ["-output_ts_offset", "%.3f" % (self.ts_offset_ms / 1000.0)]
            args += ["-f", "mpegts", "pipe:1"]
            return args, True
        args += ["-f", "flv", self.path]
        return args, False

    def _start_douyin(self):
        """抖音只接收受控 FLV 字节。FFmpeg 不接触平台 URL、请求头或输出路径。"""
        from .media_stream_process import spawn_media_stream
        from .recording_probe import check_douyin_url
        from .recording_stream_output import RecordingOutput, SegmentPipeOutput
        from .utils import find_ffmpeg_exe
        try:
            check_douyin_url(self.url)
            args = [find_ffmpeg_exe(strict=True), "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "pipe", "-f", "flv", "-i", "pipe:0"]
            args += ["-vn", "-c:a", "copy"] if self.audio_only else ["-c", "copy"]
            if self.stop_minutes:
                args += ["-t", str(int(self.stop_minutes * 60))]
            container = "mpegts" if self.fmt == "ts" else "flv"
            if self.segment_minutes:
                self._out = SegmentPipeOutput(self.path, sidecars=True, on_media_start=self.on_media_start,
                    on_error=self._segment_error, on_chunk=self._observe, publish_progress=True).open()
                if self.fmt == "flv":
                    # Named pipes cannot seek back to rewrite the FLV metadata header.
                    args += ["-segment_format_options", "flvflags=no_duration_filesize"]
                args += ["-f", "segment", "-segment_time", str(int(self.segment_minutes * 60)),
                         "-reset_timestamps", "1", "-segment_format", container, "-segment_wrap",
                         str(self._out.wrap), "-y", self._out.pattern]
            else:
                self._out = RecordingOutput(self.path, resume=self._resume_input, sidecars=True,
                                            publish_progress=True).open()
                if self.fmt == "ts":
                    from .recording_probe import TsTimestamps
                    self._timestamps = TsTimestamps(self.ts_offset_ms)
                    args += ["-muxdelay", "0"]
                else:
                    args += ["-flvflags", "no_duration_filesize"]
                if self.ts_offset_ms and self.fmt == "ts":
                    args += ["-output_ts_offset", "%.3f" % (self.ts_offset_ms / 1000)]
                args += ["-f", container, "pipe:1"]
            self._proc = spawn_media_stream(args, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL if self.segment_minutes else subprocess.PIPE)
            if self.segment_minutes:
                self._out.bind_pid(self._proc.pid)
            else:
                self._pump_t = threading.Thread(target=self._pump, name="douyin-mux", daemon=True)
                self._pump_t.start()
            self.start_ts = int(time.time() * 1000)
            self._reader = threading.Thread(target=self._input_flv, name="douyin-flv", daemon=True)
            self._reader.start()
            return True
        except Exception:
            self.error = "抖音录制启动失败，请检查媒体工具、直播地址和输出目录"
            self._stop_douyin(1)
            return False

    def _segment_error(self):
        self._cancel.set()
        if self._proc is not None:
            self._proc.terminate()

    def _input_flv(self):
        from .media_stream_input import open_media_stream
        from .recording_flv_input import FlvPackets
        proc = self._proc
        packets = FlvPackets()
        try:
            with open_media_stream(self.url, headers=self.headers, cancel=self._cancel.is_set) as stream:
                while not self._cancel.is_set() and proc.poll() is None:
                    chunk = stream.read(_READ_CHUNK)
                    if not chunk:
                        if not self._cancel.is_set():
                            packets.finish()
                        break
                    for packet in packets.feed(chunk):
                        if self._cancel.is_set() or proc.poll() is not None:
                            return
                        # Once started, finish this complete tag even if stop
                        # arrives during a short pipe write. EOF then remains
                        # on a packet boundary, without truncating a video NAL.
                        view = memoryview(packet)
                        while view:
                            written = proc.stdin.write(view)
                            if not written:
                                raise OSError
                            view = view[written:]
        except Exception as exc:
            if getattr(exc, "code", None) == "cleanup":
                self._cleanup_ok = False
            if not self._cancel.is_set() and proc.poll() is None:
                self.error = "直播流读取中断"
        finally:
            try:
                proc.stdin.close()  # EOF 让转封装器排空并写尾，不能混入交互命令。
            except OSError:
                pass

    def _observe(self, data):
        if self._timestamps:
            self._timestamps.feed(data)
        self._quality.feed(self.fmt, data)

    def _stop_douyin(self, timeout):
        self._cancel.set()
        self._elapsed_at_end = int(time.time() - self.start_ts / 1000) if self.start_ts else 0
        proc = self._proc
        if proc:
            try:
                if (self._reader is None or self._reader.ident is None) and proc.stdin:
                    proc.stdin.close()
                code = proc.wait(timeout=timeout)
                if code:
                    self.error = self.error or "转封装异常结束"
                elif self.stop_minutes and self._elapsed_at_end >= int(self.stop_minutes * 60) - 1:
                    self.limit_reached = True
            except Exception:
                proc.terminate()
                self.error = "转封装收尾超时或失败"
        for worker in (self._reader, self._pump_t):
            if worker and worker.ident is not None:
                worker.join(timeout=5)
                if worker.is_alive():
                    self._cleanup_ok = False
        if proc:
            self._cleanup_ok &= proc.close()
        if (self.stop_minutes and self._timestamps and self._timestamps.minimum is not None
                and self._timestamps.maximum is not None):
            media_seconds = (self._timestamps.maximum - self._timestamps.minimum) / 90000
            self.limit_reached |= media_seconds >= int(self.stop_minutes * 60) - .1
        if self._out is not None and not (self._pump_t and self._pump_t.is_alive()):
            if self.segment_minutes:
                self._cleanup_ok &= self._out.finish()
                self._written = self._out.bytes_written
            else:
                if (self.keep_output and self._cleanup_ok and self.fmt == "ts" and not self.audio_only
                        and self._written and not self.limit_reached):
                    try:
                        self._timestamps.finish()
                        offset = self._timestamps.next_offset_ms()
                        if offset is not None:
                            self.resume_capability = self._out.resume_capability(offset)
                    except OSError:
                        self.error = "续录输出无法确认，下一次另建文件"
                self._cleanup_ok &= self._out.close()
        return self._cleanup_ok

    def start(self):
        if self._quality:
            return self._start_douyin()
        exe = find_ffmpeg()
        if not exe:
            self.error = "未找到 ffmpeg（请把 ffmpeg 放到 bin/ 或加入 PATH）"
            self._stop_hls_relay()
            return False
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        args, use_pipe = self._build_args(exe)
        try:
            os.makedirs(self.log_dir, exist_ok=True)
            self._errf = open(os.path.join(
                self.log_dir, os.path.basename(self.path) + ".ffmpeg.log"), "wb")
            if use_pipe:
                # 管道 + 追加写：断流重连后接着原文件写，不截断已录内容
                self._out = open(self.path, "ab")
                self._proc = self._spawn_recording_process(
                    args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self._errf, bufsize=0,
                    creationflags=CREATE_NO_WINDOW)
                self._pump_t = threading.Thread(target=self._pump, daemon=True,
                                                name="ffmpeg-pump")
                self._pump_t.start()
            else:
                self._proc = self._spawn_recording_process(
                    args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=self._errf, creationflags=CREATE_NO_WINDOW)
        except (OSError, RuntimeError) as e:
            self.error = str(e)
            if self._proc is not None:
                try:
                    if self._proc.poll() is None:
                        self._proc.terminate()
                except Exception:
                    pass
                self._proc = None
            self._close_all()
            self._stop_hls_relay()
            return False
        self.start_ts = int(time.time() * 1000)
        if not use_pipe and self.on_media_start:
            threading.Thread(target=self._watch_outputs, daemon=True,
                             name="ffmpeg-first-frame").start()
        return True

    def _notify_media(self, file_path, pts_ms=0):
        cb = self.on_media_start
        if not cb:
            return
        try:
            cb(int(time.time() * 1000), str(file_path), int(pts_ms or 0))
        except Exception:
            pass

    def _watch_outputs(self):
        """直接落盘/分段模式：轮询输出文件，出现即记一条起录锚点（误差 ≤1 秒）。"""
        root, ext = os.path.splitext(self.path)
        ext = ext or ".ts"
        seen = set()
        while True:
            files = []
            if self.segment_minutes:
                folder = os.path.dirname(self.path) or "."
                prefix = os.path.basename(root) + "_"
                try:
                    files = [os.path.join(folder, n) for n in os.listdir(folder)
                             if n.startswith(prefix) and n.endswith(ext)]
                except OSError:
                    files = []
            else:
                files = [self.path]
            for f in files:
                if f in seen:
                    continue
                try:
                    if os.path.getsize(f) <= 0:
                        continue
                except OSError:
                    continue
                seen.add(f)
                self._notify_media(f, 0 if self.segment_minutes else self.ts_offset_ms)
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            time.sleep(1.0)

    def _pump(self):
        """ffmpeg stdout 媒体字节流→文件；独立线程持续读取，避免管道阻塞。"""
        p = self._proc
        if p is None or p.stdout is None:
            return
        try:
            while True:
                chunk = p.stdout.read(64 * 1024)
                if not chunk:
                    break
                if self._out is not None:
                    try:
                        self._out.write(chunk)
                        self._out.flush()
                        self._written += len(chunk)
                        if self._quality:
                            self._observe(chunk)
                    except Exception:
                        if self._quality:
                            self.error = "录制写入失败"
                            self._cancel.set()
                            p.terminate()
                        break
                    if not self._media_started:
                        self._media_started = True
                        self._notify_media(self.path, self.ts_offset_ms)
        finally:
            try:
                if self._out is not None:
                    self._out.flush()
            except Exception:
                pass

    def is_active(self):
        return self._proc is not None and self._proc.poll() is None

    def elapsed(self):
        if not self.start_ts:
            return 0
        if self.is_active():
            return int(time.time() - self.start_ts / 1000)
        return int(self._elapsed_at_end)

    def output_of(self):
        return self.path

    def bytes_written(self):
        return self._written

    def stop(self, timeout=20):
        """发 'q' 让 ffmpeg 写完文件尾；超时才 terminate（会丢尾）。"""
        try:
            if self._quality:
                return self._stop_douyin(timeout)
            p, self._proc = self._proc, None
            if p is None:
                if not self.error and self.hls_relay is not None:
                    if getattr(self.hls_relay, "error", ""):
                        self.error = "直播清单刷新失败（签名可能已过期，请用辅助窗口重新抓流）"
                return getattr(self, "_last_stop_ok", True)
            self._elapsed_at_end = int(time.time() - self.start_ts / 1000) if self.start_ts else 0
            try:
                if p.stdin:
                    p.stdin.write(b"q")
                    p.stdin.flush()
                    p.stdin.close()
            except Exception:
                pass
            try:
                code = p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    p.terminate()
                    code = p.wait(timeout=8)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                    code = None
            if code and not self.error:
                try:
                    if not os.path.exists(self.path) or os.path.getsize(self.path) == 0:
                        self.error = "ffmpeg 异常退出（请查看 .ffmpeg.log）"
                except OSError:
                    pass
            t = self._pump_t
            if t is not None and t.is_alive():
                t.join(timeout=5)
            self._close_all()
            if not self.error and self.hls_relay is not None:
                if getattr(self.hls_relay, "error", ""):
                    self.error = "直播清单刷新失败（签名可能已过期，请用辅助窗口重新抓流）"
            if not self.error and not self.segment_minutes:
                try:
                    if os.path.exists(self.path) and os.path.getsize(self.path) == 0:
                        self.error = "录制没有写入任何数据（可能被防盗链拦截）"
                except OSError:
                    pass
            self._last_stop_ok = p.poll() is not None and not (t and t.is_alive())
            return self._last_stop_ok
        finally:
            self._stop_hls_relay()

    def _spawn_recording_process(self, args, **kwargs):
        """非抖音录制进程挂入本进程 Job：主程序崩溃/强杀时随进程树一起关闭。"""
        job = create_kill_job()
        if not job:
            raise RuntimeError("无法建立录制进程树保护")
        self._job = job
        try:
            proc = subprocess.Popen(args, **kwargs)
        except Exception:
            self._close_job()
            raise
        try:
            assigned = bool(assign_job(job, proc))
        except Exception:
            assigned = False
        if not assigned:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._close_job()
            raise RuntimeError("无法将录制进程纳入程序进程树")
        return proc

    def _close_job(self):
        job, self._job = self._job, None
        if job is not None:
            try:
                close_job(job)
            except Exception:
                pass

    def _close_all(self):
        self._close_job()
        for attr in ("_out", "_errf"):
            f = getattr(self, attr, None)
            setattr(self, attr, None)
            if f:
                try:
                    f.close()
                except Exception:
                    pass


# ==================== 主播（录制任务实体） ====================

class Anchor:
    """一个被监控/录制的主播（平台无关）。"""

    FIELDS = ("platform", "room", "name", "title", "online", "cover",
              "live", "last_check", "monitoring", "recording", "rec_state",
              "elapsed", "quality", "quality_label", "segment",
              "segment_minutes", "segment_mb", "stop_minutes", "content",
              "remark", "notify_live", "notify_offline", "notify_rec_start",
              "notify_rec_stop", "notify_online", "selected", "error",
              # 账号配置里的「用于直播录制」：记住该主播属于哪个统一账号，
              # 取消勾选时按它精确移除；老数据没有这两个字段也能正常加载。
              "account_id", "url", "referer", "page_url")

    def __init__(self, **kw):
        self.platform = kw.get("platform") or "douyin"
        self.room = str(kw.get("room") or "")
        self.name = kw.get("name") or ""
        self.title = kw.get("title") or ""
        self.online = kw.get("online") or 0
        self.cover = kw.get("cover") or ""
        self.live = bool(kw.get("live"))
        self.last_check = kw.get("last_check") or ""
        self.monitoring = bool(kw.get("monitoring"))
        self.recording = bool(kw.get("recording"))
        self.rec_state = kw.get("rec_state") or "未录制"
        self.elapsed = int(kw.get("elapsed") or 0)
        self.quality = kw.get("quality") or ""       # 取流用的档位 key（B站是 qn）
        self.quality_label = kw.get("quality_label") or ""  # 界面显示用（原画/1080P…）
        self.segment = bool(kw.get("segment"))
        self.segment_minutes = int(kw.get("segment_minutes") or 0)
        self.segment_mb = int(kw.get("segment_mb") or 0)
        self.stop_minutes = int(kw.get("stop_minutes") or 0)
        self.content = int(kw.get("content") or 0)   # 0=视频（有视频有声）1=音频
        self.remark = kw.get("remark") or ""
        # 逐主播提醒开关（WebHook 推送按事件 + 该主播开关过滤）
        self.notify_live = bool(kw.get("notify_live", True))
        self.notify_offline = bool(kw.get("notify_offline", True))
        self.notify_rec_start = bool(kw.get("notify_rec_start", True))
        self.notify_rec_stop = bool(kw.get("notify_rec_stop", True))
        self.notify_online = bool(kw.get("notify_online", False))
        self.selected = bool(kw.get("selected"))
        self.error = kw.get("error") or ""
        self.account_id = kw.get("account_id") or ""
        self.url = kw.get("url") or ""
        self.referer = kw.get("referer") or ""
        self.page_url = kw.get("page_url") or ""   # 自定义源辅助窗口的原始页面地址
        # 待开播主播（room 暂时为空，靠账号主页解析补号）的重解析时间点
        self._resolve_at = float(kw.get("_resolve_at") or 0)

    @property
    def key(self):
        # 待开播主播还没有房间号，用账号标识兜底，避免多条空房间号互相覆盖
        ident = self.room or ("待开播:" + (self.account_id or self.url))
        return "%s:%s" % (self.platform, ident)

    @property
    def live_url(self):
        if not self.room:
            # 待开播主播还没有房间号：先给出账号主页，别拼出假的直播间地址
            return self.url or ""
        if self.platform == "bili":
            return "https://live.bilibili.com/%s" % self.room
        if self.platform == "douyin":
            return "https://live.douyin.com/%s" % self.room
        from toolbox import live_stream
        return live_stream.live_url(self.platform, self.room)

    def to_dict(self):
        return {k: getattr(self, k) for k in self.FIELDS}

    @classmethod
    def from_dict(cls, d):
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.FIELDS})


# ==================== 平台取流 ====================

# 直播录制平台 → 统一账户管理层使用的平台键
_LOGIN_KEYS = {"bili": "bilibili"}
# 无需登录的平台（公开直播源 / 自定义源）
_NO_LOGIN_PLATFORMS = frozenset({"cctv", "custom"})


def needs_login(platform: str) -> bool:
    """该直播平台是否需要统一账户登录态。"""
    return platform not in _NO_LOGIN_PLATFORMS


def login_key(platform: str) -> str:
    """直播录制平台对应的统一账户管理平台键。"""
    return _LOGIN_KEYS.get(platform, platform)


def login_cookie(platform: str) -> str:
    """从统一账户管理层读取当前登录态（受总开关/有效期控制）。

    只用于当次平台请求，读完即丢；未登录或已关闭时返回空串，按游客态处理。
    """
    try:
        from auth import get_cookie
        return get_cookie(login_key(platform)) or ""
    except Exception:
        return ""


def has_login(platform: str) -> bool:
    """平台当前是否可用登录态（只返回布尔，不输出凭据内容）。"""
    if not needs_login(platform):
        return False
    return bool(login_cookie(platform))


def _pick_douyin_stream(streams, quality="", metadata=None):
    """手选优先。自动按档位起选，比较尺寸、帧率和同编码码率。"""
    from toolbox.douyin_live import _better_stream, _valid_stream
    if not streams:
        return "", ""
    if quality and _valid_stream(streams.get(quality)):
        return quality, streams[quality]
    metadata = metadata or {}
    best = ""
    for key in sorted(streams, key=lambda k: -DOUYIN_QUALITY_ORDER.get(k, 0)):
        if _valid_stream(streams[key]) and (not best or _better_stream(metadata.get(best), metadata.get(key))):
            best = key
    return (best, streams[best]) if best else ("", "")


def fetch_douyin(room, quality=""):
    """抖音房间信息 + 流地址。

    从统一账户管理层只读获取已启用登录态，优先登录取流、失败回退游客态；
    best_quality 只在录制启用，不增加监控/弹幕轮询的补查请求。
    """
    from toolbox import douyin_live
    info = douyin_live.fetch_room_info(str(room), login=True, best_quality=True)
    streams = info.get("streams") or {}
    qk, url = _pick_douyin_stream(streams, quality, info.get("stream_meta"))
    status = info.get("status")
    live = int(status or 0) == 2
    # 未开播不是错误：只有「开着播却取不到流」才算错误（避免表格里红字误报）
    err = info.get("error") or ""
    if status is None:
        err = err or "未读取到直播状态，请稍后重试"
        digits = re.sub(r"\D", "", str(room))
        if re.fullmatch(r"\d{15,16}", digits):
            # 抖音分享/主页里给的主播 ID、用户 ID 长得像房间号，但读不到直播
            err = ("这是抖音的用户/主播 ID，不是直播间号。"
                   "请填 11~13 位直播间号（live.douyin.com/ 后面那段）或 19 位房间 ID")
        elif "无法" in err and "查看" in err:
            err += "（该号可能不是直播间号，请粘贴直播间链接或用 19 位房间 ID）"
    elif not live:
        err = ""
    elif not url:
        err = err or "未找到可用直播流"
    return {
        "live": live,
        "status": status,
        "title": info.get("title") or "",
        "name": info.get("anchor") or "",
        "online": info.get("online") or "",
        "cover": info.get("cover") or info.get("avatar") or "",
        "stream": url,
        "quality": DOUYIN_QUALITY_LABEL.get(qk, qk),
        "quality_key": qk,
        "stream_meta": (info.get("stream_meta") or {}).get(qk, {}),
        "access": ("登录态" if info.get("login_used") else
                   "游客态（登录态回退）" if info.get("login_note") else "游客态"),
        # 自动（空串）和显式优选都在开录前做有界实测；手动档位不追加取样。
        "candidates": [(k, streams[k], (info.get("stream_meta") or {}).get(k, {}))
                       for k in sorted(streams, key=lambda k: -DOUYIN_QUALITY_ORDER.get(k, 0))
                       if douyin_live._valid_stream(streams[k])]
                      if quality in ("", "best_verified") else [],
        "qualities": {DOUYIN_QUALITY_LABEL.get(k, k): k for k in
                      sorted(streams, key=lambda x: -DOUYIN_QUALITY_ORDER.get(x, 0))},
        "error": err,
        # 登录态失效后已自动降级游客态：note 给界面/日志提示，不当成错误
        "note": info.get("login_note") or "",
    }


def fetch_bili(room, qn=10000):
    """B站房间信息 + 流地址。

    登录态从统一账户管理层只读取得（用于高画质取流），未登录时按游客态。
    """
    from toolbox import bili_live
    cookie = login_cookie("bili")
    info = bili_live.fetch_room_info(str(room), cookie=cookie)
    play = bili_live.fetch_play_url(str(room), qn, cookie=cookie)
    status = info.get("live_status")
    if status is None:
        status = play.get("live_status")
    live = int(status or 0) == 1
    url = play.get("flv") or ""
    err = info.get("error") or ""
    if status is None:
        err = err or play.get("error") or "未读取到直播状态，请稍后重试"
    elif not live:
        err = ""      # 未开播/轮播不算错误
    elif not url:
        err = play.get("error") or "未找到可用直播流"
    return {
        "live": live,
        "status": status,
        "title": info.get("title") or play.get("title") or "",
        "name": info.get("uname") or "",
        "online": info.get("watch_num") or 0,
        "cover": info.get("cover") or "",
        "stream": url,
        "quality": play.get("quality_desc") or "",
        "quality_key": "",
        "qualities": {desc or str(q): q for q, desc in (play.get("qn_list") or [])},
        "is_hls": bool(play.get("is_hls")),
        "error": err,
    }


def fetch_info(platform, room, quality="", referer=""):
    try:
        if platform == "bili":
            qn = 10000
            if quality and str(quality).isdigit():
                qn = int(quality)
            return fetch_bili(room, qn)
        if platform == "douyin":
            return fetch_douyin(room, quality)
        from toolbox import live_stream
        return live_stream.fetch(platform, room, quality, referer=referer)
    except Exception as e:  # noqa: BLE001
        return {"live": False, "error": "抖音取流失败" if platform == "douyin" else str(e),
                "stream": "", "title": "",
                "name": "", "online": "", "cover": "", "qualities": {}}


def fetch_status(platform, room, referer=""):
    """监控只检测开关播，不反复获取流地址/画质。查询失败不视为下播。"""
    try:
        if platform == "bili":
            from toolbox.bili_live import fetch_room_info
            info = fetch_room_info(room)
            field, live_value, online_field = "live_status", 1, "watch_num"
        elif platform == "douyin":
            from toolbox.douyin_live import fetch_room_info
            info = fetch_room_info(room, login=False)
            field, live_value, online_field = "status", 2, "online"
        else:
            from toolbox import live_stream
            return live_stream.fetch_status(platform, room, referer=referer)
        if info.get("error") or field not in info:
            return {"error": info.get("error") or "房间状态缺失"}
        result = {"live": int(info[field]) == live_value, "status": info[field],
                  "title": info.get("title") or "", "online": info.get(online_field) or 0}
        if platform == "douyin":
            result.update(name=info.get("anchor") or "",
                          cover=info.get("cover") or info.get("avatar") or "")
        return result
    except Exception as error:
        if platform == "douyin":
            from toolbox.douyin_live import room_request_error
            return {"error": room_request_error(error)}
        return {"error": str(error)}


# ==================== 录制任务管理 ====================

DEFAULT_SETTINGS = {
    "interval": 30,          # 开播检测间隔（秒）
    "mode": "下载流",         # 下载流（FLV，断线续传）/ 录制流（ffmpeg）
    "output_format": OUTPUT_FORMAT_AUTO,   # 自动（抖音 TS · B站 FLV）/ TS / FLV
    "segment_mode": "关闭",   # 关闭 / 按时间 / 按大小（录播姬 CuttingMode）
    "segment_minutes": 30,   # 按时间：每段分钟数
    "segment_mb": 1024,      # 按大小：每段 MB
    "stop_minutes": 0,       # 录满 N 分钟停止（0=不限）
    "outdir": "",            # 保存目录（空=导出目录/直播录制/<平台>）
    "date_folder": True,     # 主播目录下再按 YYYYMMDD 建日期文件夹（同自动整理）
    "retry_delay": 6,        # 断流后重连间隔（秒，录播姬 TimingStreamRetry）
    "max_retry": 30,         # 单场最多重试次数
    "save_danmaku": True,    # 六平台 JSONL；B站另存 XML
    "render_danmaku": True,  # 开录自动启动独立弹幕渲染窗口
    "save_cover": True,      # 录制时保存直播封面（录播姬 SaveStreamCover）
    # 标题命中这些正则时不录（录播姬 TitleFilterPatterns，多个用 ; 分隔）
    "title_filter": "",
    # WebHook 推送（企业微信/钉钉/飞书/自定义）
    "push": {"enabled": False, "platform": "企业微信机器人", "url": "",
             "prefix": "",
             "events": {"开播": True, "关播": True, "开始录制": True,
                        "停止录制": True, "在线人数": False}},
    "online_threshold": 10000,   # 在线人数提醒阈值
}

# 待开播主播（还没有房间号，靠账号主页解析）的最短重解析间隔（秒）
RESOLVE_MIN_INTERVAL = 60


class _DouyinMediaStart:
    """协调视频启动和首帧两个信号。媒体线程不取调度锁，停止时可以安全等待它。"""

    def __init__(self, timeline, recorder, outdir, base, save):
        self.timeline = timeline
        self.recorder = recorder
        self.outdir, self.base, self.save = outdir, base, save
        self._lock = threading.Lock()
        self._started = self._anchored = self._closed = self._deferred = False
        self._bind_thread = None

    def video_started(self):
        with self._lock:
            self._started = True
            ready = self._anchored and not self._closed
        if ready:
            return self._bind()
        return True

    def on_media(self, wall_ms, file_path=None, pts_ms=0):
        with self._lock:
            if self._closed:
                return
            # 目录被 JSONL 持柄固定时，Windows 无法原子替换时间轴。先发布首帧，
            # 后续分段仍按实时时钟记锚点，等弹幕文件关闭再统一发布。
            defer = self._anchored and self.save
            self.timeline.add_anchor(file_path or self.timeline.video_path, wall_ms,
                                     pts_ms, persist=not defer)
            self._deferred |= defer
            if self._anchored:
                return
            self._anchored = True
            ready = self._started
        if ready:
            self._bind()

    def _bind(self):
        # 刷出几千条缓存可能需要数秒，不能占用视频写入首帧的线程。
        with self._lock:
            if self._closed:
                return False
            if self._bind_thread is not None:
                return True
            worker = threading.Thread(
                target=self.recorder.bind_output, args=(self.outdir, self.base),
                kwargs={"save": self.save}, name="dy-danmaku-bind", daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self.recorder._log("弹幕文件接入失败（不影响视频录制）", "warn")
                return False
            self._bind_thread = worker
        return True

    def wait_binding(self):
        with self._lock:
            self._closed = True
            worker = self._bind_thread
        if worker is None:
            return True
        if worker is threading.current_thread():
            return False
        worker.join(timeout=15)
        return not worker.is_alive()

    def finish(self):
        with self._lock:
            self._closed = True
            if self._deferred:
                self.timeline.save()


class RecordManager:
    """一个平台的录制调度器：检测开播 → 自动开录 → 断流重连 → 关播停止。

    线程模型：一个监控线程按 interval 轮询所有「是否监控」的主播；
    录制任务各自跑在自己的线程/进程里，互不阻塞。
    """

    def __init__(self, platform, settings=None, on_event=None, on_change=None,
                 on_record_state=None, on_danmaku=None, on_capture_error=None):
        self.platform = platform
        self.settings = {**DEFAULT_SETTINGS, **(settings or {})}
        self.anchors = []
        self._on_event = on_event or (lambda level, text: None)
        self._on_change = on_change or (lambda: None)
        self._on_record_state = on_record_state or (lambda a, active: None)
        self._on_danmaku = on_danmaku or (lambda key, name, text, message: None)
        self._on_capture_error = on_capture_error or (lambda a, error: None)
        self._tasks = {}       # key -> StreamDownloader / FfmpegRecorder
        self._task_info = {}   # key -> {"kind": "dl"/"ff", "out": path}
        self._danmaku = {}     # key -> DanmakuRecorder（含抖音取流中的预接入）
        self._retry = {}       # key -> {"count": n, "next": ts}
        self._resume = {}      # key -> {"path": .., "offset_ms": ..}（TS 续录）
        self._quality = {}     # 抖音单场统计，跨自动重连，绝不写入主播配置
        self._reports = set()
        self._timelines = {}   # key -> TimelineRecorder（P1 时间轴锚点）
        self._lock = threading.RLock()
        self._thread = None
        self._stop = threading.Event()
        self.cycles = 0
        self.last_run = ""
        self.running = False
        # 状态代次：清除状态后 +1，正在跑的检测结果按旧代次直接丢弃，
        # 避免清完几秒后被迟到的「取流失败」重新写回表格。
        self._epoch = 0
        self._shutdown_requested = threading.Event()
        self._monitor_generation = 0
        self._monitor_threads = []
        self._stopping = {}  # 主播 -> 手动停录结束事件，退出时等已有操作完成
        self._shutdown_outputs = None
        self.shutdown_issue = None
        self._stop_failures = {}  # key -> complete retained owner; never retried
        self._session_complete = None

    def set_session_complete(self, callback):
        """注册整场录制结束回调；回调由后台线程执行，不得直接操作界面。"""
        self._session_complete = callback

    def _notify_session_complete(self, a, task, manual):
        callback = self._session_complete
        if callback is None or self.closing:
            return
        try:
            from .organize_engine import VIDEO_EXTS
            outdir = getattr(a, '_auto_upload_outdir', '')
            base = getattr(a, '_auto_upload_base', '')
            output = task.output_of() if task is not None else ''
            if not outdir and output:
                outdir = os.path.dirname(output)
            if not base and output:
                base = os.path.splitext(os.path.basename(output))[0]
            if not outdir or not base or not os.path.isdir(outdir):
                return
            pattern = re.compile(r'^%s(?:_\d{3})?\.[^.]+$' % re.escape(base), re.I)
            files = sorted(entry.path for entry in os.scandir(outdir)
                           if entry.is_file() and pattern.match(entry.name)
                           and os.path.splitext(entry.name)[1].lower() in VIDEO_EXTS)
            if not files:
                return
            event = {'platform': a.platform, 'name': a.name or a.room, 'room': a.room,
                     'files': files, 'manual': bool(manual),
                     'reason': getattr(a, '_auto_upload_reason', '')}
            threading.Thread(target=callback, args=(event,), daemon=True).start()
        except Exception:  # noqa: BLE001
            return

    # ---------- 事件 / 推送 / 记录 ----------
    def emit(self, text, level="info"):
        self._on_event(level, text)

    def _pusher(self):
        from toolbox.webhook import Pusher
        return Pusher(self.settings.get("push") or {})

    def push(self, a, event, text, flag_attr=""):
        """按「全局事件开关 + 该主播提醒开关」推送 WebHook（异步，失败不影响录制）。"""
        if flag_attr and not getattr(a, flag_attr, True):
            return
        try:
            if self._pusher().push(event, text):
                self.emit("已推送[%s] %s" % (event, text), "info")
        except Exception as e:  # noqa: BLE001
            self.emit("推送失败：%s" % e, "warn")

    def record_event(self, a, action, detail=""):
        """记录数据/YYYY-MM-DD_录制事件.csv（对齐江湖录播的 append_record_event）。"""
        try:
            from toolbox.recording_sidecar_output import append_recording_csv
            path = os.path.join(self.event_dir(), time.strftime("%Y-%m-%d_录制事件.csv"))
            header = ["时间", "平台", "主播名称", "房间号", "动作", "详情"]
            row = [time.strftime("%Y-%m-%d %H:%M:%S"), PLATFORMS[a.platform]["name"],
                   str(a.name or a.room), str(a.room), str(action), str(detail)]
            with _EVENT_WRITE_LOCK:
                saved = append_recording_csv(path, row, header)
            if not saved:
                self.emit("录制事件未写入，请检查记录文件和可用空间", "warn")
        except (OSError, ValueError):
            self.emit("录制事件目录不可用，请检查保存目录", "warn")

    def quality_details(self, a):
        session = self._quality.get(a.key)
        return session.details() if session else ""

    def _finish_quality(self, a, reason, *, confirmed=True):
        session = self._quality.pop(a.key, None)
        if session is None:
            return
        # 原因只接受内部常量，不能把异常文本、地址或上游字段串入技术记录。
        if reason not in {"关播", "手动停止", "删除", "一键停止", "已录时间归零", "录满停止",
                          "异常中断", "收尾未确认", "重连取消", "录制停止", "重连失败", "退出软件"}:
            reason = "录制停止"
        resume = self._resume.pop(a.key, None)
        if resume and resume.get("capability") is not None:
            confirmed = resume["capability"].close() and confirmed
        self._reports = {job for job in self._reports if not job.done() or job.exception()}
        # Freeze identity before asynchronous finalization, even if the user edits this row.
        identity = Anchor(platform=a.platform, room=a.room, name=a.name)
        self._reports.add(session.finish(reason, lambda detail: self.record_event(
            identity, "录制技术记录", detail), confirmed=confirmed))

    def _verify_quality(self, a, info, cancel):
        if (a.platform == "douyin" and a.quality in ("", "best_verified")
                and info.get("stream") and not a.content):
            return douyin_quality.choose(info, {"User-Agent": UA,
                "Referer": PLATFORMS["douyin"]["referer"]}, cancel)
        return info

    def changed(self):
        try:
            self._on_change()
        except Exception:
            pass

    # ---------- 目录 ----------
    def out_dir(self, *, create=True):
        """仅在打开目录或实际录制时创建。未配置的平台和 Web 修复共用原默认根。"""
        from pathlib import Path
        from toolbox import config_manager as config
        from toolbox.convert_cache_store import ConvertCacheError
        from toolbox.native_media_directory import locked_directory

        try:
            custom = self.settings.get("outdir")
            if custom:
                path = Path(custom).expanduser().absolute()
            else:
                root = config.configured_export_root()
                path = config.export_category_path("live_record", root) / PLATFORMS[self.platform]["name"]
            path = config._check_directory_chain(path)
            if create:
                with locked_directory(path, create=True):
                    pass
            return str(path)
        except (OSError, TypeError, ValueError, ConvertCacheError) as exc:
            raise OSError("录制目录不可用，请检查保存目录和权限") from exc

    def event_dir(self):
        from toolbox.native_media_directory import locked_directory
        path = os.path.join(os.path.dirname(self.out_dir(create=False)), "记录数据")
        with locked_directory(path, create=True):
            return path

    @property
    def closing(self):
        return self._shutdown_requested.is_set()

    def request_shutdown(self):
        """确认关闭时立即拒绝新旧请求，不在界面线程等待管理锁或网络。"""
        self._shutdown_requested.set()
        self._stop.set()

    @property
    def shutdown_outputs(self):
        return self._shutdown_outputs

    def _remember_shutdown_outputs(self):
        # 调用方持锁。手动停录也可能在退出线程取得管理锁之前刚好写完。
        if self._shutdown_outputs is None:
            self._shutdown_outputs = tuple(
                (self._task_info.get(key) or {}).get('out')
                for key in dict.fromkeys((*self._tasks, *self._resume)))

    def resume_after_shutdown(self):
        """录制资源全部归还、打包完成，但宿主尚无法退出时允许新的手动操作。"""
        with self._lock:
            if self.shutdown_issue != '' or self._shutdown_outputs != ():
                return False
            self._shutdown_outputs = None
            self.shutdown_issue = None
            self._shutdown_requested.clear()
            return True

    def mark_packaged(self, paths):
        """只移除已明确完成的打包项。其余路径随管理器保留到下次确认退出。"""
        with self._lock:
            self._shutdown_outputs = tuple(p for p in self._shutdown_outputs if p not in paths)

    def has_pending_work(self):
        """供空闲回收判断。锁忙或仍有资源未交还时保留页面。"""
        if not self._lock.acquire(blocking=False):
            return True
        try:
            return bool(self.closing or self.running or self._tasks or self._danmaku
                        or self._stopping or self._stop_failures or self._resume
                        or any(t.is_alive() for t in self._monitor_threads)
                        or any(not j.done() or j.cancelled() or j.exception() is not None
                               for j in self._reports))
        finally:
            self._lock.release()

    def record_intent(self, a):
        with self._lock:
            if self.closing or not any(item is a for item in self.anchors):
                return None
            return (self._epoch, id(a), a.key, getattr(a, '_record_serial', 0))

    def request_start(self, a):
        with self._lock:
            if (self.closing or a.key in self._stop_failures
                    or not any(item is a for item in self.anchors)):
                return None
            if not self._preparing_danmaku(a):
                a._record_serial = getattr(a, '_record_serial', 0) + 1
            a._record_suppressed = False
            a._auto_upload_outdir = ''
            a._auto_upload_base = ''
            a._auto_upload_reason = ''
            a._want_record = True
            return self.record_intent(a)

    def cancel_record_intent(self, a, *, suppress=True, stop_danmaku=True):
        target = None
        with self._lock:
            a._record_serial = getattr(a, '_record_serial', 0) + 1
            if suppress:
                a._record_suppressed = True
            if stop_danmaku and self._preparing_danmaku(a):
                target = a
        # 弹幕收尾可能等待网络/线程退出，放到锁外执行，避免卡住管理锁。
        if target is not None:
            self._stop_owned(target, None)

    def _preparing_danmaku(self, a):
        # 只在管理锁内判断。取流前已登记，视频成功后转为同一任务的正式连接。
        return a.key in self._danmaku and a.key not in self._tasks

    def set_monitoring(self, a, enabled):
        with self._lock:
            if type(enabled) is not bool or not any(item is a for item in self.anchors):
                return False
            if enabled:
                if self.closing or a.key in self._stop_failures:
                    return False
                if not a.monitoring:
                    self.cancel_record_intent(a, suppress=False)
                    a._record_suppressed = False
                a.monitoring = True
            else:
                self.cancel_record_intent(a)
                a.monitoring = False
            return True

    def _intent_current(self, a, intent, auto=False):
        if intent is None or intent != self.record_intent(a):
            return False
        if a.key in self._stop_failures:
            return False
        return not auto or (a.monitoring and self._auto_record(a))

    def _monitor_current(self, monitor):
        return (monitor is None or (monitor[0] == self._monitor_generation
                and monitor[1] is self._stop and self.running
                and not monitor[1].is_set() and not self.closing))

    def has_stop_failures(self):
        with self._lock:
            return bool(self._stop_failures)

    def has_record_owner(self, a):
        with self._lock:
            return (a.key in self._tasks or a.key in self._danmaku
                    or a.key in self._stop_failures)

    def _stop_owned(self, a, task, *, key=None):
        key = key or a.key
        # Keep pre-stop references: legacy stop() may clear native fields.
        # 只在登记/回收阶段持锁；task.stop() 会等待 ffmpeg/线程退出，
        # 必须放在锁外，否则界面刷新和监控线程会被一起卡住。
        with self._lock:
            if key in self._stop_failures:
                return False
            info = self._task_info.get(key)
            rec = self._danmaku.get(key)
            retained = [task, info, self._timelines.get(key), rec]
            if task is not None:
                retained.extend(getattr(task, name, None) for name in
                                ('_proc', '_out', '_errf', '_thread', '_pump_t', '_w'))
            self._stop_failures[key] = {
                'anchor': a, 'task': task, 'info': info, 'retained': retained,
                'result': 'unknown'}
        try:
            # 自定义源多为本地 HLS 清单，q 后通常立即退出；限制等待时间，
            # 避免网络卡住时用户长时间停在“停止录制”。
            timeout = 6 if getattr(a, "platform", "") == "custom" else 20
            result = True if task is None else task.stop(timeout=timeout)
            self._stop_failures[key]['stop_result'] = result
            stopped = result is True
        except Exception as exc:
            self._stop_failures[key]['stop_error_type'] = type(exc).__name__
            stopped = False
        if stopped and info and info.get("media_start"):
            stopped = info["media_start"].wait_binding()
        if stopped:
            stopped = self._stop_danmaku(key) is True
        if not stopped:
            with self._lock:
                self._finish_quality(a, '收尾未确认', confirmed=False)
                a.recording = True
                a.rec_state = '收尾未确认'
            self.changed()
            return False
        if task is not None and info and info.get("media_start"):
            info["media_start"].finish()
        with self._lock:
            self._stop_failures.pop(key, None)
        return True

    def remove_anchor(self, a):
        with self._lock:
            if self.closing or not any(item is a for item in self.anchors):
                return False
            had_owner = a.key in self._tasks or a.key in self._danmaku
        # 停止任务可能等待 ffmpeg 退出，不能在持锁时删除主播。
        stopped = self.stop_record(a, reason='删除')
        with self._lock:
            if (had_owner and stopped is not True) or a.key in self._stop_failures:
                return False
            self.anchors.remove(a)
            return True

    # ---------- 监控 ----------
    def start_monitor(self):
        with self._lock:
            if self.closing or self.running:
                return False
            if not any(a.monitoring for a in self.anchors):
                self.emit('没有主播加入监控：请先在「监控状态」列打开', 'warn')
                return False
            self._monitor_generation += 1
            generation = self._monitor_generation
            self._stop = threading.Event()
            stop = self._stop
            self._monitor_threads = [thread for thread in self._monitor_threads if thread.is_alive()]
            self._thread = threading.Thread(target=self._loop, args=(generation, stop),
                                            daemon=True, name='rec-monitor-%s' % self.platform)
            self._monitor_threads.append(self._thread)
            self.running = True
            for a in self.anchors:
                a._record_suppressed = False
            self._thread.start()
        self.emit('监控已启动（每 %d 秒检测一次开播）' % int(self.settings['interval']), 'ok')
        self.changed()
        return True

    def stop_monitor(self):
        targets = []
        with self._lock:
            was_running = self.running
            self._epoch += 1
            self._monitor_generation += 1
            self._stop.set()
            self.running = False
            targets = [a for a in list(self.anchors) if self._preparing_danmaku(a)]
        # 弹幕预接入收尾放到锁外，避免阻塞界面与监控线程。
        for a in targets:
            self._stop_owned(a, None)
        if was_running:
            self.emit('监控已停止', 'warn')
            self.changed()
        return was_running

    def _loop(self, generation, stop):
        while self._monitor_current((generation, stop)):
            t0 = time.time()
            try:
                self._cycle(monitor=(generation, stop))
            except Exception as e:  # noqa: BLE001
                self.emit("监控循环异常：%s" % e, "error")
            if not self._monitor_current((generation, stop)):
                return
            self.cycles += 1
            self.last_run = time.strftime("%Y-%m-%d %H:%M:%S")
            self.changed()
            interval = max(5, int(self.settings.get("interval") or 30))
            stop.wait(max(1.0, interval - (time.time() - t0)))

    def _cycle(self, monitor=None):
        pending = [a for a in list(self.anchors)
                   if a.monitoring and self._needs_resolve(a)]
        if pending:
            self._resolve_pending(pending, intents=[self.record_intent(a) for a in pending], monitor=monitor)
        for a in list(self.anchors):
            if self._stop.is_set() or not self._monitor_current(monitor):
                return
            if not a.monitoring:
                continue
            if not a.room:
                # 待开播主播本轮还没解析出房间号：等下一轮，别拿空号去请求
                continue
            # 抖音周期检测保持匿名；开播后 start_record 再单次登录优先取流。
            self.check_one(a, status_only=a.platform in ("douyin", "cctv")
                       or (a.live and a.recording), monitor=monitor)
        if self._monitor_current(monitor):
            self.poll_finished()

    # ---------- 待开播主播：账号主页 → 房间号 ----------
    def _pending_interval(self):
        """待开播主播的重解析间隔：默认 60 秒（开播后最多 1 分钟就能补上）。"""
        return max(RESOLVE_MIN_INTERVAL, int(self.settings.get("interval") or 30))

    def _needs_resolve(self, a):
        if a.room or not a.url:
            return False
        from toolbox import live_room_resolver
        if not live_room_resolver.can_resolve_room(a.platform, a.url):
            return False
        return time.time() >= float(a._resolve_at or 0)

    def _resolve_pending(self, anchors, *, intents, monitor=None):
        """批量解析待开播主播的房间号；抖音账号共用一次浏览器会话。"""
        from toolbox import live_room_resolver
        items = [(a.platform, a.url) for a in anchors]
        try:
            results = live_room_resolver.resolve_many(items)
        except Exception as e:  # noqa: BLE001
            self.emit("待开播主播解析失败：%s" % e, "warn")
            return
        resolved = {}
        now = time.time()
        with self._lock:
            for a, intent, (room, note) in zip(anchors, intents, results):
                if not self._intent_current(a, intent) or not self._monitor_current(monitor):
                    continue
                a.last_check = time.strftime("%Y-%m-%d %H:%M:%S")
                if room:
                    a.room = room
                    a._resolve_at = 0
                    a.error = ""
                    self.emit("「%s」已取到直播间号 %s" % (a.name or a.url[:20], room), "ok")
                    live_room_resolver.remember(
                        a.account_id, a.platform, a.url, room, note or "账号主页解析")
                else:
                    a._resolve_at = now + self._pending_interval()
                    if note and note != getattr(a, "_note", ""):
                        a._note = note
                        self.emit("「%s」%s" % (a.name or a.url[:20], note), "info")
                resolved[id(a)] = self.record_intent(a)
        self.changed()
        return resolved

    # ---------- 单个主播检测 ----------
    def _notify_capture_error(self, a, error):
        """自定义源遇到网页/登录/403 错误时通知界面可打开辅助窗口。"""
        if a.platform != "custom" or not error:
            return
        if not any(hint in str(error) for hint in ("网页", "登录", "403", "拒绝访问")):
            return
        try:
            self._on_capture_error(a, str(error))
        except Exception:  # noqa: BLE001 - 界面回调失败不影响检测
            pass

    def check_one(self, a, status_only=False, *, intent=None, monitor=None):
        intent = intent if intent is not None else self.record_intent(a)
        if not self._intent_current(a, intent) or not self._monitor_current(monitor):
            return
        if not a.room:
            # 手动「立即检测」或刚加进来的待开播主播：先解析房间号
            resolved = self._resolve_pending([a], intents=[intent], monitor=monitor)
            intent = (resolved or {}).get(id(a))
            if not self._intent_current(a, intent) or not self._monitor_current(monitor):
                return
            if not a.room:
                self.changed()
                return
        # 「立即检测」也可能触发自动开录。先确认开播，不在这里串行等最佳画质取流。
        if (a.platform == "douyin" and a.monitoring and not a.recording
                and self._auto_record(a) and self._wants_danmaku()):
            status_only = True
        info = (fetch_status(a.platform, a.room, getattr(a, "referer", "")) if status_only
                else fetch_info(a.platform, a.room, a.quality, getattr(a, "referer", "")))
        with self._lock:
            if not self._intent_current(a, intent) or not self._monitor_current(monitor):
                # 检测期间用户清除了状态：这批结果已经过期，不能再写回
                return
            a.last_check = time.strftime("%Y-%m-%d %H:%M:%S")
            prev_error = a.error or ""
            a.error = info.get("error") or ""
            if a.error and info.get("status") is None:
                # 查询失败不是关播；保留上一状态，正常收流的任务继续运行。
                if a.error != prev_error:
                    operation = "开播检测" if status_only else "取流"
                    self.emit("「%s」%s失败：%s" % (a.name or a.room, operation, a.error), "warn")
                if not status_only:
                    # 监控/立即检测遇到网页/登录/403 时由界面决定是否弹出辅助窗口；
                    # 正在录制时的状态查询失败不打断录制。
                    self._notify_capture_error(a, a.error)
                self.changed()
                return
            if info.get("note") and info["note"] != getattr(a, "_note", ""):
                a._note = info["note"]
                self.emit("「%s」%s" % (a.name or a.room, info["note"]), "warn")
            was_live = a.live
            a.live = bool(info.get("live"))
            if info.get("title"):
                a.title = info["title"]
            if info.get("name") and not a.name:
                a.name = info["name"]
            if info.get("online") not in (None, ""):
                a.online = info["online"]
            if info.get("cover"):
                a.cover = info["cover"]
            if a.live and not was_live:
                text = "「%s」开播了（在线 %s）%s" % (
                    a.name or a.room, a.online or "-",
                    ("｜" + a.title) if a.title else "")
                self.emit(text, "ok")
                self.record_event(a, "开播", a.title or "")
                self.push(a, "开播", text, "notify_live")
            elif was_live and not a.live:
                self.emit("「%s」已关播" % (a.name or a.room), "warn")
                a._force_flv = False      # 新一场直播重新按默认格式来
                self.record_event(a, "关播", "")
                self.push(a, "关播", "「%s」已关播" % (a.name or a.room), "notify_offline")
                if a.recording or self._preparing_danmaku(a) or a.key in self._quality:
                    self.stop_record(a, reason="关播", keep_intent=True)
            # 在线人数提醒（阈值全局，逐主播开关）
            if a.live and a.notify_online:
                try:
                    th = int(self.settings.get("online_threshold") or 0)
                    if th and int(str(a.online).replace(",", "") or 0) >= th:
                        self.push(a, "在线人数", "「%s」在线人数达到 %s"
                                  % (a.name or a.room, a.online), "")
                except (TypeError, ValueError):
                    pass
            # 自动开录
            should_start = (a.live and a.monitoring and self._auto_record(a) and not a.recording
                            and a.key not in self._retry)
            start_info = info if "stream" in info else None
            self.changed()
        if should_start:
            self.start_record(a, start_info, intent=intent, auto=True)

    def _auto_record(self, a):
        """是否要录：主播开了「是否录制」，或本平台设置了「监控到就录」。"""
        return not getattr(a, "_record_suppressed", False) and bool(a.recording or getattr(a, "_want_record", False)
                    or self.settings.get("record_all"))

    # ---------- 录制 ----------
    def _record_params(self, a):
        seg_mode = self.settings.get("segment_mode") or "关闭"
        seg_min = int(self.settings.get("segment_minutes") or 0) if seg_mode == "按时间" else 0
        seg_mb = int(self.settings.get("segment_mb") or 0) if seg_mode == "按大小" else 0
        if a.segment:
            seg_min = a.segment_minutes or seg_min
            seg_mb = a.segment_mb or seg_mb
        stop_min = a.stop_minutes or int(self.settings.get("stop_minutes") or 0)
        return seg_min, seg_mb, stop_min

    def start_record(self, a, info=None, *, intent=None, check=None, auto=False):
        with self._lock:
            intent = intent if intent is not None else self.record_intent(a)
            if not self._intent_current(a, intent, auto=auto):
                return False, '录制请求已取消或上次收尾未确认'
            if a.recording:
                return False, "已在录制中"
            if self._preparing_danmaku(a):
                return False, "正在启动录制"
            if check is not None:
                check()
            key = a.key
            early = None
            if (a.platform == "douyin" and a.room and self._wants_danmaku()
                    and (not info or info.get("stream"))):
                early = self._start_danmaku(a, None, None, buffered=True)
        # 抓取器在自己的线程接收消息。网络取流不持管理锁，停止无需等取流返回。
        try:
            return self._start_video(a, info, intent, check, auto, early)
        finally:
            with self._lock:
                # 只回收本次尚未交接的连接，过期请求不得关闭后一次开录。
                if (early is not None and self._danmaku.get(key) is early
                        and key not in self._tasks):
                    self._stop_owned(a, None, key=key)

    def _start_video(self, a, info, intent, check, auto, early):
        info = info or fetch_info(a.platform, a.room, a.quality, getattr(a, "referer", ""))
        info = self._verify_quality(a, info, lambda: not self._intent_current(a, intent, auto=auto))
        if check is not None:
            check()
        # 签名 HLS 清单中继会发起网络请求，必须在管理锁外准备；否则
        # “开始录制”期间的停止/刷新会被取流等待拖住。
        prepare_url = info.get("stream") or ""
        prepare_headers = {"User-Agent": UA,
                           "Referer": getattr(a, "referer", "") or PLATFORMS[a.platform]["referer"]}
        if a.platform == "custom":
            try:
                from toolbox.webpage_stream import recording_headers
                prepare_headers.update(recording_headers(info.get("headers")))
            except Exception:  # noqa: BLE001 - 校验失败按无额外请求头处理
                pass
        hls_relay = None
        input_args = None
        if a.platform == "custom" and info.get("is_hls") and prepare_url:
            try:
                from toolbox.webpage_stream import prepare_hls_relay
                hls_relay = prepare_hls_relay(prepare_url, prepare_headers)
            except Exception:  # noqa: BLE001 - 无法中继时保留原始地址
                hls_relay = None
            if hls_relay is not None:
                prepare_url = hls_relay.path
                input_args = ["-protocol_whitelist",
                              "file,http,https,tcp,tls,crypto,data"]

        def drop_relay():
            nonlocal hls_relay
            relay, hls_relay = hls_relay, None
            if relay is not None:
                try:
                    relay.stop()
                except Exception:  # noqa: BLE001 - 收尾失败不覆盖启动结果
                    pass

        with self._lock:
            if check is not None:
                check()
            if not self._intent_current(a, intent, auto=auto) or a.recording:
                drop_relay()
                return False, '录制请求已取消或上次收尾未确认'
            url = prepare_url
            # 标题过滤（录播姬 TitleFilterPatterns）：命中则不录，避免录到广告/回放
            tf = str(self.settings.get("title_filter") or "").strip()
            if tf and info.get("title"):
                for pat in re.split(r"[;；]", tf):
                    pat = pat.strip()
                    if not pat:
                        continue
                    try:
                        if re.search(pat, info["title"]):
                            self.emit("「%s」标题命中过滤规则「%s」，本次不录" % (
                                a.name or a.room, pat), "warn")
                            self._finish_quality(a, "重连取消")
                            drop_relay()
                            return False, "标题命中过滤规则"
                    except re.error:
                        continue
            if not url:
                self._finish_quality(a, "重连失败")
                error = str(info.get("error") or "无可用直播流（未开播或被限制）")
                self.emit("「%s」%s" % (a.name or a.room, error), "warn")
                drop_relay()
                return False, error
            outdir = record_dir(self.out_dir(), a.name or a.room,
                                date_folder=bool(self.settings.get("date_folder", True)))
            if a.platform == "douyin":
                from .recording_stream_output import ensure_recording_directory
                from .recording_probe import check_douyin_url
                try:
                    check_douyin_url(url)
                    ensure_recording_directory(outdir)
                except (OSError, ValueError, RuntimeError):
                    self._finish_quality(a, "重连失败")
                    self.emit("抖音录制地址或保存目录未通过校验", "error")
                    drop_relay()
                    return False, "抖音录制地址或保存目录未通过校验"
            else:
                os.makedirs(outdir, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            base = "%s_%s" % (safe_name(a.name or a.room), ts)
            audio_only = int(getattr(a, "content", 0) or 0) == 1
            fmt = resolve_format(a.platform, self.settings)   # 抖音 ts / B站 flv
            if (getattr(a, "_force_flv", False) and not audio_only
                    and supports_flv_download(a.platform)):
                fmt = "flv"        # 本场 TS 直录失败过 → 退回 FLV 原样下载
            ext = ".ts" if (audio_only or fmt == "ts") else ".flv"
            path = os.path.join(outdir, base + ext)
            if not getattr(a, '_auto_upload_outdir', ''):
                a._auto_upload_outdir = outdir
                a._auto_upload_base = base
            ts_off = 0
            # 同一场直播补录：ffmpeg 进程意外退出后回到同一个文件，时间戳接着
            # 上一次继续（-output_ts_offset），不会出现回退跳变，也不会碎文件
            rs = self._resume.pop(a.key, None)
            resume = rs.get("capability") if rs else None
            if resume is not None:
                if fmt == "ts" and not audio_only and not self._record_params(a)[0] and time.monotonic() < resume.deadline:
                    path, ts_off = resume.path, resume.offset_ms
                else:
                    if not resume.close():
                        drop_relay()
                        return False, "上次录制收尾未确认"
                    resume = None
            elif (a.platform != "douyin" and rs and fmt == "ts" and not audio_only
                  and os.path.exists(rs.get("path") or "")):
                path = rs["path"]
                ts_off = int(rs.get("offset_ms") or 0)
            # P1 时间轴：首帧墙钟 ↔ 视频 PTS 锚点，供弹幕对齐/写时间码使用
            from toolbox import timeline as TL
            previous = self._timelines.get(a.key) if a.platform == "douyin" and ts_off else None
            if previous is not None and previous.video_path == os.path.abspath(path):
                tl = previous  # 同一 TS 续录，沿用首帧及此前的锚点。
            else:
                tl = TL.TimelineRecorder(path, platform=a.platform, room=a.room, base=base)
            sync = None
            if early is not None and self._wants_danmaku():
                save = bool(self.settings.get("save_danmaku"))
                if not ts_off and save:
                    tl.data["danmaku_start_ms"] = early.start_ms
                sync = _DouyinMediaStart(tl, early, outdir, base, save)

            session = None
            if a.platform == "douyin":
                session = self._quality.get(a.key) or douyin_quality.RecordingQuality()
                session.source(info, audio_only)

            def _anchor(wall_ms, file_path=None, pts_ms=0):
                if session:
                    session.add_path(file_path or path)
                if sync is not None:
                    sync.on_media(wall_ms, file_path, pts_ms)
                else:
                    tl.add_anchor(file_path or path, wall_ms, pts_ms)

            seg_min, seg_mb, stop_min = self._record_params(a)
            # 请求头已在锁外按白名单清洗（录制边界仍只回放 Referer/Origin/
            # User-Agent/Accept-Language，不转发 Cookie）。
            headers = dict(prepare_headers)
            mode = self.settings.get("mode") or "下载流"
            if audio_only or info.get("is_hls") or fmt == "ts":
                # 音频录制 / HLS / TS 输出都只能走 ffmpeg（下载流只写 FLV）
                mode = "录制流"
            if mode == "录制流":
                task = FfmpegRecorder(url, path, headers=headers,
                                      stop_minutes=stop_min,
                                      segment_minutes=seg_min, log_dir=outdir,
                                      audio_only=audio_only, fmt=fmt,
                                      ts_offset_ms=ts_off,
                                      on_media_start=_anchor,
                                      input_args=input_args,
                                      hls_relay=hls_relay,
                                      **({"quality_session": session, "resume": resume} if session else {}))
                ok = task.start()
                kind = "ff"
            else:
                def refresh():
                    fresh = fetch_info(a.platform, a.room, a.quality, getattr(a, "referer", ""))
                    if session and fresh.get("stream"):
                        fresh = self._verify_quality(a, fresh, task._stop.is_set)
                        check_douyin_url(fresh["stream"])
                        session.source(fresh)
                    return fresh.get("stream") or ""

                task = StreamDownloader(url, path, headers=headers,
                                        stop_minutes=stop_min,
                                        segment_minutes=seg_min,
                                        segment_mb=seg_mb,
                                        base_name=base, outdir=outdir,
                                        label=a.name or a.room,
                                        on_media_start=_anchor,
                                        refresh_url=refresh,
                                        **({"quality_session": session} if session else {}))
                ok = task.start()
                kind = "dl"
            if not ok:
                if resume is not None:
                    resume.close()
                self._timelines.pop(a.key, None)
                self._finish_quality(a, "重连失败")
                err = getattr(task, "error", "") or "录制启动失败"
                self.emit("「%s」%s" % (a.name or a.room, err), "error")
                drop_relay()
                return False, err
            if session:
                if a.key in self._quality:
                    session.reconnects += 1
                self._quality[a.key] = session
                if session.selection:
                    self.emit(session.selection, "info" if info.get("verified_count") else "warn")
            self._tasks[a.key] = task
            self._timelines[a.key] = tl
            self._task_info[a.key] = {"kind": kind, "out": path}
            if sync is not None:
                self._task_info[a.key]["media_start"] = sync
            a.recording = True
            a.rec_state = "录制中"
            a.elapsed = 0
            if info.get("quality") and a.quality != "best_verified":
                a.quality_label = info["quality"]
            chosen = session.tier if session else a.quality_label
            self._retry.pop(a.key, None)
            # 录播姬的「保存直播封面」：开录时把封面存到该主播目录（失败不影响录制）
            if info.get("cover") and self.settings.get("save_cover", True):
                self._save_cover(info["cover"], outdir, base, strict=(a.platform == "custom"))
            # 录播姬的「弹幕录制」：和视频同名，B站 XML / 抖音 JSONL
            self._notify_record_state(a, True)
            if early is not None:
                if sync is None or not sync.video_started():
                    self._stop_danmaku(a.key)
            elif a.platform != "douyin" and self._wants_danmaku():
                self._start_danmaku(a, outdir, base)
            text = "「%s」开始录制（%s · %s · %s）" % (
                a.name or a.room, mode, fmt.upper(),
                chosen or info.get("quality") or "默认清晰度")
            self.emit(text, "ok")
            self.record_event(a, "开始录制", "%s | %s" % (path, chosen or ""))
            self.push(a, "开始录制", text, "notify_rec_start")
            self.changed()
            return True, ""

    # ---------- 弹幕录制 ----------
    def _notify_record_state(self, a, active):
        try:
            self._on_record_state(a, active)
        except Exception:
            pass

    def _wants_danmaku(self):
        return self.settings.get("save_danmaku") or self.settings.get("render_danmaku")

    def _start_danmaku(self, a, outdir, base, *, buffered=False):
        if not supports_danmaku(a.platform):
            self.emit("「%s」该平台暂不支持弹幕录制（不影响视频）"
                      % (a.name or a.room), "info")
            return
        try:
            from toolbox.danmaku_recorder import DanmakuRecorder
            key = a.key
            rec = DanmakuRecorder(a.platform, a.room, outdir, base,
                                  on_log=lambda t, lv="info": self.emit(t, lv),
                                  save=bool(self.settings.get("save_danmaku")),
                                  on_message=lambda n, t, m: self._on_danmaku(key, n, t, m))
            started = rec.start(buffered=buffered)
            if started or rec.cleanup_ok is not True:
                self._danmaku[key] = rec
                return rec
        except Exception:  # noqa: BLE001
            self.emit("弹幕录制启动失败（不影响视频）", "warn")

    def _stop_danmaku(self, key):
        rec = self._danmaku.get(key)
        if rec is None:
            return True
        try:
            rec.stop()
            stopped = getattr(rec, 'cleanup_ok', None) is True
        except Exception:
            stopped = False
        if stopped:
            self._danmaku.pop(key, None)
        return stopped

    @staticmethod
    def _save_cover(url, outdir, base, *, strict=False):
        dest = os.path.join(outdir, base + "_封面.jpg")

        def work():
            try:
                if strict:
                    # 自定义源的封面可能来自任意网页：逐跳公网校验、限体积、只收图片
                    from toolbox.webpage_stream import download_cover
                    download_cover(url, dest)
                    return
                import httpx
                r = httpx.get(url, timeout=15, follow_redirects=True,
                              headers={"User-Agent": UA})
                if r.status_code == 200 and r.content:
                    with open(dest, "wb") as f:
                        f.write(r.content)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True).start()

    def stop_record(self, a, reason='', *, keep_intent=False):
        with self._lock:
            if a.key in self._stopping or (self.closing and reason != '退出软件'):
                return False
            preparing = self._preparing_danmaku(a)
            self.cancel_record_intent(a, suppress=not keep_intent,
                                      stop_danmaku=False)
            if a.key in self._stop_failures:
                return False
            task = self._tasks.get(a.key)
            if task is not None:
                try:
                    a.elapsed = task.elapsed()
                except Exception:
                    pass
            if not preparing and task is None and a.key not in self._danmaku:
                return False
            if task and a.key in self._quality and getattr(task, "error", ""):
                reason = "异常中断"
            a._auto_upload_reason = reason
            key = a.key
            done = self._stopping[key] = threading.Event()
        try:
            return self._finish_stop(a, task, reason, preparing)
        finally:
            with self._lock:
                self._stopping.pop(key, None)
                done.set()

    def _finish_stop(self, a, task, reason, preparing):
        # 等待 ffmpeg/下载线程收尾可能很慢，必须在管理锁外执行。
        if not self._stop_owned(a, task):
            return False
        with self._lock:
            if self.closing:
                self._remember_shutdown_outputs()
            self._finish_quality(a, reason)
            self._tasks.pop(a.key, None)
            self._task_info.pop(a.key, None)
            self._timelines.pop(a.key, None)
            a.recording = False
            a.rec_state = '已停止'
            self._retry.pop(a.key, None)
            self._resume.pop(a.key, None)
        self._notify_record_state(a, False)
        if task is not None:
            text = '「%s」停止录制%s（已录 %s）' % (
                a.name or a.room, ('·' + reason) if reason else '',
                fmt_duration(a.elapsed))
            self.emit(text, 'warn')
            self.record_event(a, '停止录制', reason or '')
            self.push(a, '停止录制', text, 'notify_rec_stop')
        self.changed()
        if not self.closing and task is not None and reason in ('手动停止', '一键停止'):
            self._notify_session_complete(a, task, True)
        return task is not None or preparing

    def stop_all(self):
        return self._stop_all('一键停止')

    def _stop_all(self, reason):
        with self._lock:
            self._epoch += 1
            anchors = list(self.anchors)
            for failure in self._stop_failures.values():
                a = failure['anchor']
                if not any(item is a for item in anchors):
                    anchors.append(a)
        stopped = True
        for a in anchors:
            had_owner = self.has_record_owner(a)
            result = self.stop_record(a, reason=reason)
            if had_owner and result is not True:
                stopped = False
        return (stopped and not self.has_stop_failures()
                and not self._tasks and not self._danmaku)

    def reset_states(self, notify=True, keep_intent=False):
        """清空运行状态（主播列表、备注与录制设置保留）。

        停监控、停录制，主播的直播/录制/监控/在线等状态归零，轮次计数与
        上次检测时间清空；调用方负责刷新界面与持久化。
        keep_intent=True 用于启动恢复：保留「是否录制」与「监控状态」两个
        用户意图标记，避免重启后把所有主播的录制/监控设置清成默认。
        """
        if self.closing:
            return False
        intents = [(a, a.monitoring, a._want_record) for a in self.anchors]
        self._epoch += 1
        self.stop_monitor()
        self.running = False
        if self.stop_all() is not True:
            return False
        with self._lock:
            self._tasks.clear()
            self._task_info.clear()
            self._retry.clear()
            self._resume.clear()
        self.cycles = 0
        self.last_run = ""
        for a in self.anchors:
            a.live = False
            a.online = 0
            a.last_check = ""
            a.error = ""
            a.recording = False
            a.rec_state = "未录制"
            a.elapsed = 0
            if not keep_intent:
                a.monitoring = False
                a._want_record = False
            a.selected = False
            a.title = ""
            a.cover = ""
            a._note = ""
            a._force_flv = False
        if keep_intent:
            for a, monitoring, want in intents:
                a.monitoring, a._want_record = monitoring, want
                a._record_suppressed = False
        if notify:
            self.changed()
        return True

    def is_recording(self, a):
        if a.key in self._stop_failures:
            return True
        t = self._tasks.get(a.key)
        return bool(t and t.is_active())

    def elapsed(self, a):
        t = self._tasks.get(a.key)
        if t is not None and a.recording:
            return t.elapsed()
        return a.elapsed

    def output_of(self, a):
        t = self._tasks.get(a.key)
        if t is not None:
            return t.output_of()
        return (self._task_info.get(a.key) or {}).get("out") or ""

    def bytes_written(self, a):
        """当前录制任务已写入字节数；优先实际文件大小，退回任务计数。"""
        task = self._tasks.get(a.key)
        if task is None:
            return 0
        # 界面显示以磁盘上的实际文件为准，避免管道缓冲导致“流大小”
        # 与资源管理器/播放器看到的大小不一致。
        try:
            path = task.output_of()
            if path and os.path.isfile(path):
                size = int(os.path.getsize(path))
                if size > 0:
                    return size
        except (OSError, TypeError, ValueError):
            pass
        try:
            written = int(task.bytes_written() or 0)
        except Exception:
            written = 0
        return max(0, written)

    def active_count(self):
        return sum(1 for a in self.anchors if a.recording and self.is_recording(a))

    # ---------- 结束回收 / 断线重连 ----------
    def _reap(self, a, task):
        """任务结束的统一回收（监控线程与界面刷新都走这里）。

        以前界面每秒的 sync_tasks 会先把已结束的任务从 _tasks 里摘掉，
        监控线程的 poll_finished 再看到 task is None 就直接跳过——「自动续录」
        因此被静默吞掉，表现为一场直播被打成好几个碎文件。合并到一处后
        无论谁先发现，续录都只调度一次。
        """
        with self._lock:
            if (self.closing or a.key in self._stopping or a.key in self._stop_failures
                    or self._tasks.get(a.key) is not task):
                return
            if getattr(task, "_reaped", False):
                return
            session = self._quality.get(a.key)
            timed = bool(getattr(task, "limit_reached", False))
            retry = (not timed and a.live and a.monitoring
                     and (getattr(a, "_want_record", False) or (session and self.settings.get("record_all")))
                     and not getattr(a, "_record_suppressed", False)
                     and (session.reconnects if session else 0) < int(self.settings.get("max_retry") or 30))
            if session:
                task.keep_output = retry
            if not self._stop_owned(a, task):
                return
            task._reaped = True
            if getattr(task, "limit_reached", False):
                timed, retry = True, False
            err = getattr(task, "error", "") or ""
            a.elapsed = task.elapsed()
            with self._lock:
                if self._tasks.get(a.key) is task:
                    self._tasks.pop(a.key, None)
            self._notify_record_state(a, False)
            a.recording = False
            a.rec_state = "已停止"
            # TS 直录一个字节都没产出（个别房间推 HEVC / 增强型 FLV，ffmpeg 转封装
            # 失败）→ 本场自动降级成 FLV 原样下载，保证不空手
            try:
                out = task.output_of()
                if (getattr(task, "fmt", "") == "ts" and supports_flv_download(a.platform)
                        and out and os.path.exists(out) and os.path.getsize(out) == 0):
                    a._force_flv = True
                    self.emit("「%s」TS 直录没有产出，本场改用 FLV 原样下载"
                              % (a.name or a.room), "warn")
            except Exception:
                pass
            if err:
                self.emit("「%s」录制中断：%s" % (a.name or a.room, err), "warn")
            else:
                self.emit("「%s」录制结束（已录 %s）" % (
                    a.name or a.room, fmt_duration(a.elapsed)), "info")
            if session:
                if timed:
                    a._record_suppressed = True
                elif not getattr(task, "counted_disconnect", False):
                    session.breaks += 1
                if not retry:
                    self._finish_quality(a, "录满停止" if timed else "异常中断")
                else:
                    self.record_event(a, "录制断流", session.details())
            if not retry:
                if not err:
                    self._notify_session_complete(a, task, False)
                return
            # 直播还在 + 还开着录制 → 按间隔重试（录播姬 TimingStreamRetry 同款）
            r = self._retry.setdefault(a.key, {"count": 0, "next": 0})
            if r["count"] >= int(self.settings.get("max_retry") or 30):
                return
            r["count"] = session.reconnects + 1 if session else r["count"] + 1
            r["next"] = time.time() + int(self.settings.get("retry_delay") or 6)
            # TS 续录：回到同一个文件、时间戳接着上次（避免碎文件 / 跳变花屏）
            try:
                self._resume[a.key] = {
                    "path": task.output_of() or "",
                    "capability": getattr(task, "resume_capability", None),
                    "offset_ms": (int(getattr(task, "ts_offset_ms", 0) or 0)
                                  + a.elapsed * 1000 + 300),
                }
            except Exception:
                pass
            self.emit("「%s」将在 %d 秒后自动重连续录（第 %d 次）" % (
                a.name or a.room, int(self.settings.get("retry_delay") or 6),
                r["count"]), "info")

    def poll_finished(self):
        now = time.time()
        for a in list(self.anchors):
            if a.key in self._stop_failures or not a.recording:
                continue
            task = self._tasks.get(a.key)
            if task is None or task.is_active():
                continue
            self._reap(a, task)
        # 到点重试
        for key, r in list(self._retry.items()):
            if not r.get("next") or now < r["next"]:
                continue
            a = next((x for x in self.anchors if x.key == key), None)
            if a is None or not a.live or not self._auto_record(a) or not a.monitoring:
                if a is not None:
                    with self._lock:
                        self._finish_quality(a, "重连取消")
                self._retry.pop(key, None)
                continue
            if key in self._stop_failures:
                continue
            intent = self.record_intent(a)
            self._retry.pop(key, None)
            ok, _ = self.start_record(a, intent=intent, auto=True)
            if not ok:
                with self._lock:
                    if not a.recording and self.record_intent(a) == intent:
                        self._finish_quality(a, "重连失败")

    def sync_tasks(self):
        """轻量同步（界面每秒调用）：任务结束时按同一套规则收尾并续录。"""
        for a in list(self.anchors):
            if a.key in self._stop_failures or not a.recording:
                continue
            task = self._tasks.get(a.key)
            if task is None:
                a.recording = False
                a.rec_state = "已停止"
                continue
            if not task.is_active():
                self._reap(a, task)

    # ---------- 状态持久化 ----------
    def to_dict(self):
        return {"settings": dict(self.settings),
                "anchors": [{**a.to_dict(), "want_record": bool(getattr(a, "_want_record", False))}
                            for a in self.anchors]}

    def load_dict(self, d):
        if self._tasks or self._danmaku or self._stop_failures or self.closing:
            return False
        d = d or {}
        self.settings = {**DEFAULT_SETTINGS, **(d.get("settings") or {})}
        self.anchors = []
        for item in (d.get("anchors") or []):
            a = Anchor.from_dict(item)
            a.platform = self.platform
            a.recording = False       # 重启后没有活动任务
            a.rec_state = "未录制"
            a.live = False
            a._want_record = bool(item.get("recording") or item.get("want_record"))
            self.anchors.append(a)
        return True

    def shutdown(self):
        """先撤销开录意图，再等待已有资源确认停止。仅从实际持有的任务取打包路径。"""
        self.request_shutdown()
        with self._lock:
            self.shutdown_issue = 'recording'
            self._remember_shutdown_outputs()
            threads = tuple(self._monitor_threads)
            stopping = tuple(self._stopping.values())
        self.stop_monitor()
        # 已在「一键停止」中时等同一份回执，避免重复停止或把进行中误判成失败。
        deadline = time.monotonic() + _MONITOR_SHUTDOWN_SECONDS
        for done in stopping:
            done.wait(timeout=max(0.0, deadline - time.monotonic()))
        stopped = self._stop_all('退出软件') is True
        with self._lock:
            # 断流后的重连间隔也可能持有 TS 文件，先归还再打包。
            for a in self.anchors:
                if a.key not in self._resume or self.has_record_owner(a):
                    continue
                capability = self._resume[a.key].get('capability')
                if capability is not None:
                    try:
                        closed = capability.close() is True
                    except Exception:
                        closed = False
                    if not closed:
                        self._stop_failures[a.key] = {
                            'anchor': a, 'task': None, 'retained': [capability], 'result': 'unknown'}
                        stopped = False
                        continue
                self._resume.pop(a.key)
                self._retry.pop(a.key, None)
                self._finish_quality(a, '重连取消')
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            reports = tuple(self._reports)
        done, pending = wait(reports, timeout=15)
        with self._lock:
            if (not stopped or self._stop_failures or self._tasks or self._danmaku
                    or self._stopping or self._resume):
                self.shutdown_issue = 'recording'
            elif any(thread.is_alive() for thread in threads):
                self.shutdown_issue = 'monitor'
            elif pending or any(job.cancelled() or job.exception() is not None for job in done):
                self.shutdown_issue = 'report'
            else:
                self.shutdown_issue = ''
            return not self.shutdown_issue


# ==================== 配置读写 ====================

def _state_path():
    try:
        from toolbox.config_manager import get_config_dir
        return get_config_dir() / "live_record.json"
    except Exception:
        from pathlib import Path
        return Path(__file__).resolve().parent.parent.parent / "config" / "live_record.json"


def load_state():
    p = _state_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


_state_lock = threading.RLock()


def save_state(state):
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        from toolbox.durable_io import atomic_write_json
        with _state_lock:
            atomic_write_json(p, state)
        return True
    except Exception:
        return False


# ==================== 统一账号 → 录制主播（账号配置「用于直播录制」） ====================

# 统一账号平台键 → 录制平台键（统一层叫 bilibili，录制层叫 bili）
ACCOUNT_PLATFORM_KEYS = {"bilibili": "bili"}


def record_platform(account_platform: str) -> str:
    return ACCOUNT_PLATFORM_KEYS.get(account_platform, account_platform)


def list_account_anchors() -> dict:
    """统一账号 id → 已绑定的录制主播（只读，供账号配置显示勾选状态）。"""
    state = load_state() or {}
    out = {}
    for plat, data in (state.get("platforms") or {}).items():
        for item in (data or {}).get("anchors") or []:
            aid = (item or {}).get("account_id")
            if aid:
                out[aid] = {"platform": plat,
                            "room": str(item.get("room") or ""),
                            "name": item.get("name") or ""}
    return out


def set_account_anchor(account_id: str, account_platform: str, room: str,
                       name: str = "", url: str = ""):
    """把统一账号绑定为一个录制主播；同平台同房间号复用，不重复添加。

    room 可以为空：抖音/B站/快手这类能从账号主页反推直播间号的平台，
    先记成「待开播」主播，监控线程开播时自动补上房间号。
    只写 platform/room/name/account_id/url，其它录制设置保持原样；
    返回 (是否成功, 提示文本)。
    """
    room = str(room or "").strip()
    if not account_id:
        return False, "缺少账号"
    plat = record_platform(account_platform)
    if plat not in PLATFORMS:
        return False, "该平台不支持直播录制"
    if not room:
        from toolbox import live_room_resolver
        if not live_room_resolver.can_resolve_room(account_platform, url):
            return False, "缺少直播间号"
    state = load_state() or {}
    platforms = state.setdefault("platforms", {})
    data = platforms.setdefault(plat, {})
    anchors = data.setdefault("anchors", [])
    target = None
    for item in anchors:
        if room and str(item.get("room") or "") == room:
            target = item
            break
    if target is None:
        for item in anchors:
            if item.get("account_id") == account_id:
                target = item
                break
    if target is not None:
        target["account_id"] = account_id
        if room:
            target["room"] = room
        if name:
            target["name"] = name
        if url:
            target["url"] = url
        # 一个账号只对应一个主播：房间号换了就把旧的那条清掉
        data["anchors"] = [x for x in anchors
                           if x is target or x.get("account_id") != account_id]
        save_state(state)
        return True, ("已绑定到已有主播" if room else "已在直播录制中（待开播）")
    anchors.append({"platform": plat, "room": room, "name": name,
                    "account_id": account_id, "url": url,
                    "monitoring": False, "recording": False})
    save_state(state)
    if not room:
        return True, "已加入直播录制（未开播，开播后自动补房间号）"
    return True, "已加入直播录制"


def remove_account_anchor(account_id: str) -> bool:
    """取消「用于直播录制」：按 account_id 把主播从列表移除（不删录制文件）。"""
    if not account_id:
        return False
    state = load_state() or {}
    changed = False
    for data in (state.get("platforms") or {}).values():
        anchors = (data or {}).get("anchors") or []
        keep = [x for x in anchors if (x or {}).get("account_id") != account_id]
        if len(keep) != len(anchors):
            data["anchors"] = keep
            changed = True
    if changed:
        save_state(state)
    return changed

def open_account_binding_session(*, write=False):
    """Dedicated verified owner entry; only idle account-binding changes.

    Does not discover/start/stop recorder instances, resolve rooms or call auth.
    Existing load/save callers retain their behavior.
    """
    from contextlib import contextmanager
    from pathlib import Path
    from copy import deepcopy
    import hashlib
    from toolbox import config_manager
    from toolbox.convert_cache_store import config_readonly_session_probe
    from toolbox.account_config_store import JsonCodec, json_encode, owner_session, text

    def idle(row):
        if any(row.get(key) for key in ('recording', 'monitoring', 'want_record')):
            raise ValueError('该主播仍有监控或录制设置，请先在直播端核对')

    def validate(document):
        if type(document) is not dict or type(document.get('platforms', {})) is not dict:
            raise ValueError('直播绑定文档结构无效')
        count, seen = 0, set()
        for platform, state in document.get('platforms', {}).items():
            if type(state) is not dict or type(state.get('anchors', [])) is not list:
                raise ValueError('直播主播列表结构无效')
            for row in state.get('anchors', []):
                count += 1
                if count > 2000 or type(row) is not dict:
                    raise ValueError('直播主播列表超限或无效')
                aid = row.get('account_id')
                if aid:
                    if type(aid) is not str or re.fullmatch(r'acc_[0-9a-f]{12}', aid) is None or aid in seen:
                        raise ValueError('直播账号绑定无效或重复')
                    seen.add(aid)
                    text(row.get('name', ''), 300)
                    text(str(row.get('room') or ''), 128)
                    text(row.get('url', ''), 2048)

    class BindingSession:
        def __init__(self, session):
            validate(session.items)
            self._session = session
            self.items, self.binding = session.items, session.binding

        def commit(self, document):
            # Validate at the canonical owner, even for direct non-Web callers.
            validate(document)
            before, after = deepcopy(self.items), deepcopy(document)
            old_platforms, new_platforms = before.pop('platforms', {}), after.pop('platforms', {})
            if before != after:
                raise ValueError('账号绑定不能修改录制设置')
            for platform in set(old_platforms) | set(new_platforms):
                old = deepcopy(old_platforms.get(platform, {}))
                new = deepcopy(new_platforms.get(platform, {}))
                old_rows, new_rows = old.pop('anchors', []), new.pop('anchors', [])
                if old != new or platform not in PLATFORMS:
                    raise ValueError('账号绑定不能修改平台录制设置')
                # Existing unrelated anchors must remain byte-semantic identical.
                # Changed/removed rows must be account-bound and persistently idle.
                remaining = list(new_rows)
                changed = []
                placements, added = [], []
                for index, row in enumerate(old_rows):
                    if row in remaining:
                        placements.append((new_rows.index(row), index))
                        remaining.remove(row)
                    else:
                        if not row.get('account_id'):
                            raise ValueError('不能修改无账号归属的主播')
                        idle(row)
                        changed.append(row)
                binding_keys = {'account_id', 'room', 'name', 'url'}
                for row in remaining:
                    idle(row)
                    if not row.get('account_id'):
                        raise ValueError('缺少主播账号归属')
                    protected = {key: value for key, value in row.items() if key not in binding_keys}
                    original = next((item for item in changed if
                        {key: value for key, value in item.items() if key not in binding_keys} == protected), None)
                    if original is not None:
                        placements.append((new_rows.index(row), old_rows.index(original)))
                        changed.remove(original)
                    elif changed:
                        raise ValueError('账号绑定不能改变既有主播的录制设置')
                    elif (set(row) - binding_keys - {'platform', 'monitoring', 'recording'}
                          or row.get('platform', platform) != platform
                          or row.get('monitoring', False) is not False
                          or row.get('recording', False) is not False):
                        raise ValueError('新增绑定不能携带录制设置')
                    else:
                        added.append(new_rows.index(row))
                order = [index for _, index in sorted(placements)]
                if order != sorted(order) or (added and placements and min(added) < max(position for position, _ in placements)):
                    raise ValueError('账号绑定不能重排主播列表')
            return self._session.commit(document)

    @contextmanager
    def opened():
        @contextmanager
        def probe(directory, *, require_writable):
            with config_readonly_session_probe(directory, require_writable=require_writable) as value:
                yield (value, Path(directory)) if value is not None else None
        with _state_lock:
            with config_manager.open_config_readonly_snapshot(probe) as (document, path):
                with owner_session(path / 'live_record.json', JsonCodec('document'),
                                   write=write, context=hashlib.sha256(json_encode(document)).hexdigest()) as session:
                    yield BindingSession(session)
    return opened()

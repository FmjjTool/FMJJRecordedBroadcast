"""Bounded recording probes. Neither source URLs nor paths reach ffprobe."""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from .media_runtime import media_process_environment
from .media_stream_input import MediaInputError, _target, open_media_stream
from .media_stream_process import pinned_media_executable
from .native_media_directory import locked_directory
from .subprocess_guard import run
from .utils import find_ffprobe_exe


# 高码率原画的首个关键帧可能超过 512 KiB；截在帧中会让 FFprobe
# 读不到尺寸，从而在优选时错误排除高画质源。仍保留固定内存/传输上限。
SAMPLE_LIMIT = 2 * 1024 * 1024
_FORMATS = {"ts": "mpegts", "flv": "flv"}


def check_douyin_url(url):
    # Require the Douyin family on the first hop. open_media_stream enforces
    # public address pinning and the same family on every subsequent hop.
    _target(url, family=1)


def _number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _fps(value):
    top, _, bottom = str(value).partition("/")
    div = _number(bottom or 1)
    rate = _number(top) / div if div > 0 else 0
    return round(rate, 3) if 0 < rate <= 240 else 0


def _parse(result, sample):
    streams = result.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    meta = {}
    duration = _number((result.get("format") or {}).get("duration"))
    if not sample and 0 < duration <= 48 * 3600:
        meta["duration"] = duration
    if not video:
        if audio.get("codec_name") in {"aac", "mp3", "opus", "ac3"}:
            meta["audio"] = audio["codec_name"].upper()
        return meta
    width, height = video.get("width"), video.get("height")
    if type(width) is int and type(height) is int and 0 < width <= 16384 and 0 < height <= 16384:
        meta.update(width=width, height=height)
    codec = video.get("codec_name")
    if codec in {"h264", "hevc", "av1", "vp9"}:
        meta["codec"] = codec
    fps = _fps(video.get("avg_frame_rate")) or _fps(video.get("r_frame_rate"))
    if fps:
        meta["fps"] = fps
    # Ignore container hints for video bitrate. Measure video packet bytes
    # over media time, excluding the potentially truncated last packet.
    packets = [p for p in result.get("packets", []) if p.get("stream_index") == video.get("index")
               and p.get("dts_time") is not None]
    if len(packets) >= 5:
        span = _number(packets[-1]["dts_time"]) - _number(packets[0]["dts_time"])
        if .2 <= span <= 30:
            rate = round(8 * sum(_number(p.get("size")) for p in packets[:-1]) / span)
            if 0 < rate <= 1_000_000_000:
                meta["bitrate"] = rate
    return meta


def _probe(fmt, *, data=None, file=None, cancel=None, timeout=4):
    sample = data is not None
    if (fmt not in _FORMATS or sample == (file is not None) or timeout <= 0
            or (sample and (not isinstance(data, bytes) or not 0 < len(data) <= SAMPLE_LIMIT))
            or (cancel and cancel())):
        return {}
    protocol = "pipe" if sample else "fd"
    fields = "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate:format=duration"
    if sample:
        fields += ":packet=stream_index,dts_time,size"
    with pinned_media_executable(find_ffprobe_exe(strict=True), probe=True) as exe:
        args = [exe, "-v", "error", "-protocol_whitelist", protocol, "-f", _FORMATS[fmt],
                "-probesize", str(SAMPLE_LIMIT), "-analyzeduration", "2500000", "-max_alloc", "67108864",
                "-show_entries", fields, "-of", "json", "pipe:0" if sample else "fd:"]
        result = run(args, input=data, stdin_file=file, env=media_process_environment(),
                     timeout=min(timeout, 5), cancel=cancel, max_output_bytes=512 * 1024, check=True)
    return _parse(json.loads(result.stdout), sample)


def probe_sample(fmt, data, *, cancel=None, timeout=4):
    try:
        return _probe(fmt, data=data, cancel=cancel, timeout=timeout)
    except Exception:
        return {}


def _flv_duration(stream, size, fps):
    """Non-seekable muxers cannot rewrite duration. Read only the boundary tags."""
    def tag(pos):
        if not 13 <= pos <= size - 15:
            raise ValueError
        stream.seek(pos)
        head = stream.read(11)
        length = int.from_bytes(head[1:4], "big") + 11
        if head[0] not in {8, 9, 18} or pos + length + 4 > size:
            raise ValueError
        stream.seek(pos + length)
        if int.from_bytes(stream.read(4), "big") != length:
            raise ValueError
        stamp = (head[7] << 24) + int.from_bytes(head[4:7], "big")
        return head[0], stamp, pos + length + 4

    stream.seek(0)
    header = stream.read(9)
    if header[:3] != b"FLV":
        return 0
    pos = int.from_bytes(header[5:], "big") + 4
    for _ in range(16):
        kind, start, pos = tag(pos)
        if kind in {8, 9}:
            break
    else:
        return 0
    end = size
    last = 0
    for _ in range(16):
        if end <= pos:
            break
        stream.seek(end - 4)
        end -= 4 + int.from_bytes(stream.read(4), "big")
        kind, stamp, _ = tag(end)
        if kind in {8, 9} and 0 < stamp - start <= 86400000:
            last = max(last, (stamp - start) / 1000 + (1 / fps if fps and kind == 9 else 0))
    return last


def probe_file(path, *, timeout=5):
    """Only inspect a closed, pinned recording. Keep byte count if the tool is missing."""
    size = None
    try:
        path = Path(path)
        fmt = path.suffix[1:].lower()
        if fmt not in _FORMATS:
            return None, {}
        with locked_directory(path.parent) as directory, directory.file(path.name) as stream:
            size = os.fstat(stream.fileno()).st_size
            if 0 < size <= 64 * 1024**3:
                meta = _probe(fmt, file=stream, timeout=timeout)
                if fmt == "flv":
                    try:
                        # After a reconnect the original metadata may still describe only the first part.
                        span = _flv_duration(stream, size, meta.get("fps"))
                        if span and (not meta.get("duration") or abs(span - meta["duration"]) > .025):
                            meta["duration"] = span
                            meta["estimated"] = True
                    except (OSError, ValueError, IndexError):
                        pass
                return size, meta
    except Exception:
        pass
    return size, {}


def probe_candidate(url, headers, deadline, cancel):
    """One small prefix per distinct FLV. Never re-open a rejected URL by other means."""
    try:
        check_douyin_url(url)
        end = min(deadline - .6, time.monotonic() + 2.2)
        data = bytearray()
        if cancel() or end <= time.monotonic():
            return {}
        try:
            with open_media_stream(url, headers=headers, timeout=end - time.monotonic(),
                                   cancel=cancel) as stream:
                while len(data) < SAMPLE_LIMIT and not cancel() and time.monotonic() < end - .1:
                    chunk = stream.read(min(65536, SAMPLE_LIMIT - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) >= 3 and data[:3] != b"FLV":
                        return {}
        except MediaInputError as error:
            # A slow source may deliver a useful prefix before its sampling deadline.
            # Cleanup, cancellation and target failures must still reject the sample.
            if error.code != "timeout":
                raise
        return probe_sample("flv", bytes(data), cancel=cancel, timeout=deadline - time.monotonic())
    except Exception:
        return {}


class TsTimestamps:
    """Conservative, bounded MPEG-TS/PES timestamp evidence for resume only."""

    _WRAP = 1 << 33

    def __init__(self, reference_ms=0):
        self.reliable = True
        self.maximum = None
        self.minimum = None
        self._reference = int(reference_ms) * 90
        self._tail = b""
        self._heads = {}
        self._last = {}
        self._cc = {}
        self._pmt = set()
        self._media = set()

    def _psi(self, pid, payload):
        # FFmpeg's ordinary small PAT/PMT sections fit in one packet. Larger
        # or fragmented tables remain valid recordings, but cannot resume.
        pos = 1 + payload[0]
        section = payload[pos:]
        size = 3 + ((section[1] & 15) << 8 | section[2])
        if size > len(section) or size < 12:
            raise ValueError
        section = section[:size]
        if pid == 0:
            if section[0] != 0 or (size - 12) % 4:
                raise ValueError
            for pos in range(8, size - 4, 4):
                if section[pos] or section[pos + 1]:
                    self._pmt.add(((section[pos + 2] & 31) << 8) | section[pos + 3])
            if len(self._pmt) > 16:
                raise ValueError
        else:
            if section[0] != 2 or size < 16:
                raise ValueError
            pos = 12 + ((section[10] & 15) << 8 | section[11])
            while pos < size - 4:
                if pos + 5 > size - 4:
                    raise ValueError
                self._media.add(((section[pos + 1] & 31) << 8) | section[pos + 2])
                pos += 5 + ((section[pos + 3] & 15) << 8 | section[pos + 4])
            if pos != size - 4 or len(self._media) > 32:
                raise ValueError

    def _timestamp(self, data, prefix):
        if (len(data) != 5 or data[0] >> 4 != prefix
                or not all(data[i] & 1 for i in (0, 2, 4))):
            raise ValueError
        return ((data[0] & 14) << 29 | data[1] << 22
                | (data[2] & 254) << 14 | data[3] << 7 | data[4] >> 1)

    def _unwrap(self, raw, reference):
        return reference + ((raw - reference + (self._WRAP // 2)) % self._WRAP
                            - self._WRAP // 2)

    def _pes(self, pid):
        data = self._heads[pid]
        if len(data) < 9:
            return
        size = 9 + data[8]
        if len(data) < size:
            return
        self._heads.pop(pid, None)
        flags = data[7] >> 6
        if data[6] & 0xc0 != 0x80 or flags not in (2, 3) or data[8] < (10 if flags == 3 else 5):
            raise ValueError
        raw = self._timestamp(data[9:14], flags)
        reference = self._last.get(pid, self.maximum if self.maximum is not None else self._reference)
        pts = self._unwrap(raw, reference)
        if pts < 0:
            raise ValueError
        self.minimum = pts if self.minimum is None else min(self.minimum, pts)
        self._last[pid] = pts
        upper = pts
        if flags == 3:
            dts = self._unwrap(self._timestamp(data[14:19], 1), pts)
            if dts < 0:
                raise ValueError
            upper = max(upper, dts)
        self.maximum = upper if self.maximum is None else max(self.maximum, upper)

    def feed(self, chunk):
        if not self.reliable:
            return
        data = self._tail + chunk
        end = len(data) - len(data) % 188
        self._tail = data[end:]
        try:
            for offset in range(0, end, 188):
                packet = data[offset:offset + 188]
                if packet[0] != 0x47 or packet[1] & 0x80 or packet[3] & 0xc0:
                    raise ValueError
                pid = ((packet[1] & 31) << 8) | packet[2]
                if pid == 0x1fff:
                    continue
                control = (packet[3] >> 4) & 3
                if not control:
                    raise ValueError
                pos = 4
                if control & 2:
                    pos = 5 + packet[4]
                    if pos > 188:
                        raise ValueError
                if not control & 1:
                    continue
                if pos >= 188 or (pid not in self._cc and len(self._cc) >= 64):
                    raise ValueError
                cc = packet[3] & 15
                if pid in self._cc and cc != (self._cc[pid] + 1) % 16:
                    raise ValueError
                self._cc[pid] = cc
                payload = packet[pos:]
                if pid == 0 or pid in self._pmt:
                    if not packet[1] & 0x40:
                        raise ValueError
                    self._psi(pid, payload)
                    continue
                if pid not in self._media:
                    continue
                if packet[1] & 0x40:
                    if pid in self._heads:
                        raise ValueError
                    if not payload.startswith(b"\x00\x00\x01"):
                        raise ValueError
                    self._heads[pid] = payload[:264]
                elif pid in self._heads:
                    self._heads[pid] = (self._heads[pid] + payload)[:264]
                if pid in self._heads:
                    self._pes(pid)
        except (ValueError, IndexError):
            self.reliable = False
            self._heads.clear()
            self._tail = b""

    def finish(self):
        self.reliable = bool(self.reliable and not self._tail and not self._heads
                             and self.maximum is not None and self.maximum >= 0 and self._media
                             and self._media.issubset(self._last))

    def next_offset_ms(self):
        if not self.reliable or self.maximum is None:
            return None
        return (self.maximum + 89) // 90 + 300

"""抖音录制的选流与单场统计。只向界面和录制事件提供有限字段。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
import threading
import time

from . import recording_probe as probe
from .douyin_live import _better_stream, _stream_metadata


QUALITY_ORDER = {"_origin": 100, "_md": 95, "FULL_HD1": 90, "UHD": 85,
                 "HD1": 80, "SD1": 70, "SD2": 60, "LD": 50}
QUALITY_LABEL = {"_origin": "原画", "_md": "蓝光", "FULL_HD1": "1080P", "UHD": "UHD",
                 "HD1": "720P", "SD1": "540P", "SD2": "360P", "LD": "360P"}
_CODECS = {"h264": "H.264", "hevc": "H.265", "av1": "AV1", "vp9": "VP9"}
_ACCESS = ("登录态", "游客态", "游客态（登录态回退）")
_PROBES = ThreadPoolExecutor(3, thread_name_prefix="douyin-probe")
_SLOTS = threading.BoundedSemaphore(3)
_FINAL = ThreadPoolExecutor(2, thread_name_prefix="record-summary")


def _submit(function, *args):
    # Do not queue samples or signed URLs behind another room's probes.
    if not _SLOTS.acquire(blocking=False):
        return None
    try:
        job = _PROBES.submit(function, *args)
    except RuntimeError:
        _SLOTS.release()
        return None
    job.add_done_callback(lambda _: _SLOTS.release())
    return job


def choose(info, headers, cancel):
    """仅在开录及换源时采样。按原优先顺序决胜，不依赖并发完成先后。"""
    stop = threading.Event()
    deadline = time.monotonic() + 4

    def cancelled():
        return stop.is_set() or time.monotonic() >= deadline or cancel()

    # Include the current automatic choice even if it lies outside the top tiers.
    rows = [(info.get("quality_key"), info.get("stream"), info.get("stream_meta"))]
    rows.extend(info.get("candidates") or [])
    jobs = {}
    for key, url, declared in rows:
        if cancelled() or len(jobs) >= 3:
            break
        if not url or url in jobs:
            continue
        job = _submit(probe.probe_candidate, url, headers, deadline, cancelled)
        if job is not None:
            jobs[url] = (key, declared, job)
    pending = {job for _, _, job in jobs.values()}
    while pending and not cancelled():
        _, pending = wait(pending, timeout=.05)
    stop.set()
    choice, best, count = {}, {}, 0
    for url, (key, declared, job) in jobs.items():
        if not job.done() or job.cancelled() or job.exception():
            continue
        measured = _stream_metadata(job.result())
        if not (measured.get("width") and measured.get("codec")):
            continue
        count += 1
        if not best or _better_stream(best, measured):
            best = measured
            choice = dict(stream=url, quality_key=key, quality=QUALITY_LABEL.get(key, "其他档位"),
                          stream_meta=declared, verified=measured)
    return {**info, **choice, "probed": len(jobs), "verified_count": count, "candidates": []}


def describe(meta):
    parts = []
    if meta.get("width") and meta.get("height"):
        parts.append(f'{meta["width"]}×{meta["height"]}')
    if meta.get("codec") in _CODECS:
        parts.append(_CODECS[meta["codec"]])
    if meta.get("audio"):
        parts.append(meta["audio"])
    if meta.get("fps"):
        parts.append(f'{meta["fps"]:g} FPS')
    if meta.get("bitrate"):
        parts.append(f'视频 {meta["bitrate"] / 1e6:.2f} Mbps')
    return " · ".join(parts) or "未知"


class RecordingQuality:
    """One session across process restarts. Never retain the fetch result or source URL."""
    def __init__(self):
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.paths = {}
        self.breaks = self.reconnects = 0
        self.access = self.tier = "未知"
        self.declared = self.measured = self.preview = {}
        self.written = 0
        self._overflow = False
        self.selection = ""
        self.audio_only = False
        self._sample = bytearray()
        self._job = None
        self._generation = 0
        self._bytes = self._rate = 0
        self._since = 0
        self._lock = threading.Lock()

    def source(self, info, audio_only=False):
        with self._lock:
            self._generation += 1
            self.audio_only = audio_only
            self.tier = QUALITY_LABEL.get(info.get("quality_key"), "其他档位")
            self.access = info.get("access") if info.get("access") in _ACCESS else "未知"
            self.declared = _stream_metadata(info.get("stream_meta")) if not audio_only else {}
            self.preview = _stream_metadata(info.get("verified")) if not audio_only else {}
            self.measured = {}
            self._job = None
            self.selection = ""
            if "probed" in info:
                count = info["verified_count"]
                self.selection = (f'优选核验 {count}/{info["probed"]} 路' if count
                                  else "优选未能核验，已回退自动")
            self._sample = bytearray()
            self._bytes = self._rate = 0
            self._since = 0

    def add_path(self, path):
        # A TS resume reports the same path again. Count the completed file once.
        with self._lock:
            if len(self.paths) < 4096 or str(path) in self.paths:
                self.paths[str(path)] = None
            else:
                self._overflow = True

    def feed(self, fmt, data):
        """Called only on the recording worker after a successful write."""
        now = time.monotonic()
        with self._lock:
            if not self._since:
                self._since = now
            self.written += len(data)
            self._bytes += len(data)
            span = now - self._since
            if span >= 5:
                self._rate = self._bytes * 8 / span
                self._bytes = 0
                self._since = now
            if self._sample is None:
                return
            self._fmt = fmt
            self._sample.extend(data[:probe.SAMPLE_LIMIT - len(self._sample)])
            if len(self._sample) < probe.SAMPLE_LIMIT and span < 2:
                return
            generation = self._generation
            sample = bytes(self._sample)
            self._sample = None
        job = _submit(probe.probe_sample, fmt, sample)
        if job is None:
            # A busy probe pool must never slow the writer. Keep the prefix for the report.
            with self._lock:
                if generation == self._generation:
                    self._sample = bytearray(sample)
        else:
            self._job = job

            def done(result):
                if not result.cancelled() and not result.exception() and result.result():
                    with self._lock:
                        if generation == self._generation:
                            self.measured = result.result()
            job.add_done_callback(done)

    def details(self):
        with self._lock:
            items = [self.tier, self.access]
            if self.audio_only:
                items.append("仅音频")
            if self.selection:
                items.append(self.selection)
            if self.measured:
                items.append("录制实测 " + describe(self.measured))
            elif self.preview:
                items.append("候选实测 " + describe(self.preview))
            else:
                items.append("实测参数待确认")
            if self._rate:
                items.append(f"近期写入 {self._rate / 1e6:.2f} Mbps")
            if self.declared:
                items.append("平台声明 " + describe(self.declared))
            return "　|　".join(items)

    def finish(self, reason, callback, *, confirmed=True):
        def write():
            callback(self.summary(reason, confirmed=confirmed))
        return _FINAL.submit(write)

    def summary(self, reason, *, confirmed=True):
        deadline = time.monotonic() + 12
        if self._job:
            wait([self._job], timeout=2)
        with self._lock:
            paths = list(self.paths)
            measured = dict(self.measured)
            sample = self._sample
            written = self.written
        if confirmed and sample:
            measured.update(probe.probe_sample(self._fmt, bytes(sample)))
        total = duration = 0
        estimated = False
        sizes_ok = times_ok = confirmed and bool(paths) and not self._overflow
        if confirmed:
            for path in paths:
                if time.monotonic() >= deadline:
                    sizes_ok = times_ok = False
                    break
                size, meta = probe.probe_file(path, timeout=deadline - time.monotonic())
                sizes_ok &= size is not None
                times_ok &= bool(meta.get("duration"))
                total += size or 0
                duration += meta.get("duration", 0)
                estimated |= bool(meta.get("estimated"))
                if meta.get("width") or meta.get("audio"):
                    measured.update(meta)
        # Prefer successful writes when a segment was moved or is still occupied.
        if confirmed and written:
            times_ok &= sizes_ok and total == written
            if not sizes_ok:
                total, sizes_ok = written, True
        parts = ["开录 " + self.started, self.tier, self.access, self.selection,
                 "录制实测 " + describe(measured), "平台声明 " + describe(self.declared) if self.declared else "",
                 f"文件 {len(paths)} 个" if not self._overflow else "文件超过 4096 个", f"写入 {total} 字节" if sizes_ok else "写入大小未知",
                 f"媒体时长 {'约' if estimated else ''}{duration:.2f} 秒" if times_ok else "媒体时长未知",
                 f"平均总码率 {total * 8 / duration / 1e6:.2f} Mbps" if sizes_ok and times_ok else "",
                 f"断流 {self.breaks} 次", f"重连 {self.reconnects} 次", reason]
        return " | ".join(filter(None, parts))

# -*- coding: utf-8 -*-
"""FLV 修复器（对应录播姬工具箱的「修复视频文件」）。

解决的问题（直播录制常见损坏形态）：
  1. 文件尾部被截断 → 最后一个 tag 只有半个，播放器解析到一半报错；
  2. 断流重连后时间戳回退/跳变（第二段从 0 开始）→ 播放器卡住或进度条错乱；
  3. PreviousTagSize 字段与实际数据长度不一致（某些 CDN 分片拼接导致）；
  4. 中间夹了非法 tag（类型不是 8/9/18）→ 后续全部无法解析；
  5. 断流拼接处缺关键帧 → 解码器拿到没有参考帧的 P 帧，画面花屏/绿块；
  6. CDN 重复推送同一段内容（含夹在中间的 onMetaData）→ 播放时反复重复同一段、时长异常。

处理方式（无损，只重排时间戳与长度字段，不转码、不动音视频数据）：
  · 丢掉尾部不完整的 tag，保证文件以完整 tag 收尾；
  · 以视频关键帧、序列头（AVC sequence header / 序列结束等）为边界切块；内容完全相同的块
    若在时间戳不连续处再次出现，视为 CDN 重复推送整块丢弃（参照录播姬 RemoveDuplicatedChunkRule
    的块指纹 + 最近 16 块窗口；时间连续的重复内容视为真实静态画面，不误删）；
  · 时间戳按「上一保留 tag」为基准重排：源时间戳差值绝对值超过 500ms 视为跳变，把后续锚定到
    按各流帧间隔推算出的下一个目标时间戳（音频 20–24ms 越界回退 22ms、视频 15–50ms 越界回退
    33ms，参照录播姬 UpdateTimestampJumpRule），不再把跳变一律压成 100ms；首个输出 tag 归零；
  · 时间戳跳变点之后丢弃非关键帧视频帧和音频，直到下一个关键帧；文件开头直接是 P 帧时同样
    丢弃到下一个关键帧，把「花屏段」变成干净切口；
  · 重新计算每个 tag 后的 PreviousTagSize；
  · 遇到非法 tag 时向后扫描重新对齐（最多 64KB），失败则在该点截断并报告；
  · 源文件的 script tag（含中段 onMetaData）全部不再原样复制，改为重新生成唯一的 onMetaData：
    duration / filesize / hasVideo / hasAudio / 编码 id / lasttimestamp / lastkeyframe* /
    keyframes{times, filepositions}（两遍扫描：第一遍统计并记录关键帧在输出中的位置，第二遍写出）。

参考：BililiveRecorder.Flv（Tag 读写 / 时间戳修正 / 去重规则思路），本实现为纯 Python 流式处理，
大文件不会一次性读进内存。
"""

from __future__ import annotations

import collections
import hashlib
import os
import struct

_TAG_HDR = 11
_PREV_SIZE = 4
_FLV_HEADER = 13
_MAX_TAG = 16 * 1024 * 1024     # 单 tag 上限，超过视为错位
_MAX_JUMP_MS = 500              # 时间戳跳变阈值（与录播姬一致）

_AUDIO_DUR_MIN, _AUDIO_DUR_MAX, _AUDIO_DUR_FALLBACK = 20, 24, 22
_VIDEO_DUR_MIN, _VIDEO_DUR_MAX, _VIDEO_DUR_FALLBACK = 15, 50, 33

_CHUNK_WINDOW = 16              # 去重：保留最近 N 个未丢弃块的指纹
_CHUNK_MAX_BYTES = 32 * 1024 * 1024
_CHUNK_MAX_TAGS = 8192
_KEYFRAME_LIMIT = 500000        # 元数据 keyframes 索引条数上限


def _ts24(b):
    return (b[0] << 16) | (b[1] << 8) | b[2]


def _mk_ts(ts, ext):
    ts &= 0xFFFFFF
    return bytes(((ts >> 16) & 0xFF, (ts >> 8) & 0xFF, ts & 0xFF, ext & 0xFF))


def _read_checked(stream, size, checkpoint):
    chunks = []
    while size:
        checkpoint()
        block = stream.read(min(size, 64 * 1024))
        checkpoint()
        if not block:
            break
        chunks.append(block)
        size -= len(block)
    return b"".join(chunks)


def _find_next_tag(f, start, limit=64 * 1024, checkpoint=lambda: None):
    """从 start 起向后找下一个「看起来合法」的 tag 头，返回偏移或 -1。"""
    checkpoint()
    f.seek(start)
    buf = _read_checked(f, limit, checkpoint)
    for i in range(len(buf) - _TAG_HDR):
        if i % 1024 == 0:
            checkpoint()
        t = buf[i]
        if t not in (8, 9, 18):
            continue
        size = int.from_bytes(buf[i + 1:i + 4], "big")
        if size <= 0 or size > _MAX_TAG:
            continue
        # 校验：该 tag 结束处的 PreviousTagSize 应等于 size + 11
        end = i + _TAG_HDR + size
        if end + _PREV_SIZE <= len(buf):
            prev = int.from_bytes(buf[end:end + _PREV_SIZE], "big")
        else:
            f.seek(start + end)
            ps = _read_checked(f, _PREV_SIZE, checkpoint)
            if len(ps) < _PREV_SIZE:
                continue
            prev = int.from_bytes(ps, "big")
        if prev == size + _TAG_HDR:
            return start + i
    return -1


def _video_kind(payload):
    """视频 tag 分类：'key' / 'inter' / 'aux'（序列头、序列结束等配置）/ 'unknown'（判断不了）。"""
    if not payload:
        return "unknown"
    flag = payload[0]
    if flag & 0x80:                       # enhanced FLV（HEVC / AV1 等）
        pkt = flag & 0x0F
        if pkt in (0, 2):                 # SequenceStart / SequenceEnd
            return "aux"
        if pkt in (1, 3):                 # CodedFrames / CodedFramesX
            frame = (flag >> 4) & 0x07
            if frame == 1:
                return "key"
            if frame == 2:
                return "inter"
        return "unknown"
    if (flag & 0x0F) != 7 or len(payload) < 2:
        return "unknown"                  # 非 AVC：不做关键帧判断
    if payload[1] == 0:
        return "aux"                      # AVC sequence header（配置帧，不是画面）
    if payload[1] != 1:
        return "aux"                      # AVC end of sequence 等
    return "key" if (flag >> 4) == 1 else "inter"


def _video_codec_id(payload):
    if payload and not (payload[0] & 0x80):
        return payload[0] & 0x0F
    return None


def _audio_codec_id(payload):
    if payload:
        return payload[0] >> 4
    return None


def _new_stats():
    return {"ok": False, "tags": 0, "dropped": 0, "ts_fixed": 0, "resync": 0,
            "seam_dropped": 0, "dedup_chunks": 0, "dedup_dropped": 0,
            "scripts_dropped": 0, "keyframes": 0, "out": "", "error": ""}


class _Repairer:
    """FLV 修复状态机（两遍扫描共用同一实现，输入相同则输出一致）。"""

    def __init__(self, st):
        self.st = st
        self._chunk = []
        self._chunk_hash = hashlib.blake2b(digest_size=16)
        self._chunk_bytes = 0
        self._chunk_start_src = 0
        self._history = collections.deque(maxlen=_CHUNK_WINDOW)
        self._started = False
        self._offset = 0
        self._last_src = 0
        self._last_out = 0
        self._last_src_s = [None, None]   # [音频, 视频]
        self._last_out_s = [None, None]
        self._dur_s = [None, None]
        self._max_out = 0
        self._need_key = False
        self._wrote_any = False
        self._frames_written = 0
        self._has_video = False
        self._has_audio = False
        self._video_codec = None
        self._audio_codec = None

    # ---------- 输入 ----------
    def feed(self, ttype, tail, src_ts, data):
        """喂入一个源 tag，返回本次因块关闭而产出的输出 tag 列表。"""
        if ttype == 18:
            self.st["scripts_dropped"] += 1
            return ()
        kind = _video_kind(data) if ttype == 9 else None
        out = ()
        if self._chunk and (kind in ("key", "aux")
                            or self._chunk_bytes >= _CHUNK_MAX_BYTES
                            or len(self._chunk) >= _CHUNK_MAX_TAGS):
            out = self._close_chunk()
        if not self._chunk:
            self._chunk_start_src = src_ts
        self._chunk.append((ttype, tail, src_ts, data, kind))
        h = self._chunk_hash
        h.update(bytes((ttype,)))
        h.update(len(data).to_bytes(3, "big"))
        h.update(data)
        self._chunk_bytes += len(data)
        return out

    def finish(self):
        if not self._chunk:
            return []
        return self._close_chunk()

    # ---------- 分块去重 ----------
    def _close_chunk(self):
        chunk = self._chunk
        self._chunk = []
        digest = self._chunk_hash.digest()
        self._chunk_hash = hashlib.blake2b(digest_size=16)
        self._chunk_bytes = 0
        start_src = self._chunk_start_src
        dup = False
        if self._wrote_any and abs(start_src - self._last_src) > _MAX_JUMP_MS:
            # 只有与上一个保留 tag 时间不连续时，才把相同指纹视为重复推送；
            # 时间连续的相同块（静态画面 + 静音）保留，避免误删。
            for old_digest, _old_start in self._history:
                if old_digest == digest:
                    dup = True
                    break
        if dup:
            self.st["dedup_chunks"] += 1
            self.st["dedup_dropped"] += len(chunk)
            return ()
        self._history.append((digest, start_src))
        out = []
        for ttype, tail, src_ts, data, kind in chunk:
            item = self._emit_tag(ttype, tail, src_ts, data, kind)
            if item is not None:
                out.append(item)
        return out

    # ---------- 时间戳 ----------
    def _expected_next(self):
        if not self._started:
            return 0
        if self._last_out_s[1] is not None:
            v = self._last_out_s[1] + (self._dur_s[1] or _VIDEO_DUR_FALLBACK)
        else:
            v = self._last_out + _VIDEO_DUR_FALLBACK
        if self._last_out_s[0] is not None:
            a = self._last_out_s[0] + (self._dur_s[0] or _AUDIO_DUR_FALLBACK)
        else:
            a = self._last_out + _AUDIO_DUR_FALLBACK
        return max(v, a)

    def _plan_ts(self, src_ts):
        """只计算、不落状态：返回 (out_ts, 是否发生跳变重锚)。"""
        if not self._started:
            self._started = True
            self._offset = -src_ts
            return 0, False
        diff = src_ts - self._last_src
        if diff < -_MAX_JUMP_MS or diff > _MAX_JUMP_MS:
            return self._expected_next(), True
        out = src_ts + self._offset
        if out < 0:
            return self._expected_next(), True
        return out, False

    # ---------- 单 tag ----------
    def _emit_tag(self, ttype, tail, src_ts, data, kind):
        out, jumped = self._plan_ts(src_ts)
        need_key = self._need_key or jumped     # 跳变点之后要等关键帧
        if need_key:
            if ttype == 8 or kind == "inter":
                self.st["seam_dropped"] += 1
                return None
            if kind in ("key", "unknown"):
                need_key = False
            # aux（序列头 / 序列结束）保留，继续等关键帧
        elif ttype == 9 and kind == "inter" and self._frames_written == 0:
            # 文件开头直接是 P 帧：丢掉前面的非关键帧，等下一个关键帧
            self._need_key = True
            self.st["seam_dropped"] += 1
            return None
        if jumped:
            # 只有真正保留的 tag 才落重锚状态并计入「时间戳修正」处数
            new_offset = out - src_ts
            if new_offset != self._offset:
                self.st["ts_fixed"] += 1
            self._offset = new_offset
        self._need_key = need_key
        out = self._commit(ttype, src_ts, out, data, kind)
        return (ttype, tail, out, data, kind)

    def _commit(self, ttype, src_ts, out, data, kind):
        if not self._wrote_any:
            if out:
                self._offset -= out
                out = 0
        self._wrote_any = True
        self._last_src = src_ts
        self._last_out = out
        if out > self._max_out:
            self._max_out = out
        s = 1 if ttype == 9 else 0
        prev_src = self._last_src_s[s]
        if prev_src is not None:
            d = src_ts - prev_src
            if s == 1:
                lo, hi = _VIDEO_DUR_MIN, _VIDEO_DUR_MAX
            else:
                lo, hi = _AUDIO_DUR_MIN, _AUDIO_DUR_MAX
            if lo <= d <= hi:
                self._dur_s[s] = d
        self._last_src_s[s] = src_ts
        self._last_out_s[s] = out
        if s == 1:
            self._has_video = True
            if kind in ("key", "inter"):
                self._frames_written += 1
            if self._video_codec is None:
                self._video_codec = _video_codec_id(data)
        else:
            self._has_audio = True
            if self._audio_codec is None:
                self._audio_codec = _audio_codec_id(data)
        return out


def _iter_source_tags(fi, check, st):
    """读取 FLV 头并产出源 tag：('head', 13字节头) 或 (ttype, tail, ts, data)。"""
    head = _read_checked(fi, _FLV_HEADER, check)
    if len(head) < _FLV_HEADER or head[:3] != b"FLV":
        raise ValueError("不是 FLV 文件（缺少 FLV 头）")
    yield ("head", head)
    while True:
        check()
        pos = fi.tell()
        hdr = _read_checked(fi, _TAG_HDR, check)
        if len(hdr) < _TAG_HDR:
            break
        ttype = hdr[0]
        size = int.from_bytes(hdr[1:4], "big")
        if ttype not in (8, 9, 18) or size > _MAX_TAG:
            nxt = _find_next_tag(fi, pos + 1, checkpoint=check)
            if nxt < 0:
                st["dropped"] += 1
                break
            st["resync"] += 1
            fi.seek(nxt)
            continue
        data = _read_checked(fi, size, check)
        if len(data) < size:
            st["dropped"] += 1
            break
        _read_checked(fi, _PREV_SIZE, check)  # 原 PreviousTagSize 不用，重算
        src_ts = _ts24(hdr[4:7]) | (hdr[7] << 24)
        yield (ttype, hdr[8:11], src_ts, data)


def _scan(src, check, report, total, base_frac, span):
    """一遍扫描：返回 (repairer, 关键帧列表[(out_ts, rel_off)], 相对数据字节数, stats)。"""
    st = _new_stats()
    rep = _Repairer(st)
    keyframes = []
    rel = 0
    seen = 0
    with open(src, "rb") as fi:
        for item in _iter_source_tags(fi, check, st):
            if item[0] == "head":
                continue
            for out in rep.feed(item[0], item[1], item[2], item[3]):
                if out[4] == "key" and len(keyframes) < _KEYFRAME_LIMIT:
                    keyframes.append((out[2], rel))
                rel += _TAG_HDR + len(out[3]) + _PREV_SIZE
            seen += 1
            if seen % 500 == 0:
                report(base_frac + span * min(1.0, fi.tell() / total))
        for out in rep.finish():
            if out[4] == "key" and len(keyframes) < _KEYFRAME_LIMIT:
                keyframes.append((out[2], rel))
            rel += _TAG_HDR + len(out[3]) + _PREV_SIZE
    return rep, keyframes, rel, st


def _noop():
    return None


def _amf_number(v):
    return b"\x00" + struct.pack(">d", float(v))


def _amf_bool(v):
    return b"\x01" + (b"\x01" if v else b"\x00")


def _amf_string(s):
    b = s.encode("utf-8")
    return b"\x02" + len(b).to_bytes(2, "big") + b


def _amf_prop(name, value):
    b = name.encode("utf-8")
    return len(b).to_bytes(2, "big") + b + value


def _amf_number_array(values):
    return b"\x0a" + len(values).to_bytes(4, "big") + b"".join(_amf_number(v) for v in values)


def _amf_object(props):
    body = b"".join(_amf_prop(k, v) for k, v in props)
    return b"\x03" + body + b"\x00\x00\x09"


def _metadata_payload(meta, keyframes, pos_add):
    """生成 onMetaData script tag 的 payload（AMF0）。keyframes 为 [(out_ms, rel_off)]。"""
    times = [t / 1000.0 for t, _ in keyframes]
    poss = [p + pos_add for _, p in keyframes]
    props = [
        ("duration", _amf_number(meta["duration"])),
        ("filesize", _amf_number(meta["filesize"])),
        ("hasKeyframes", _amf_bool(True)),
        ("hasVideo", _amf_bool(meta["has_video"])),
        ("hasAudio", _amf_bool(meta["has_audio"])),
    ]
    if meta["video_codec"] is not None:
        props.append(("videocodecid", _amf_number(meta["video_codec"])))
    if meta["audio_codec"] is not None:
        props.append(("audiocodecid", _amf_number(meta["audio_codec"])))
    props += [
        ("lasttimestamp", _amf_number(meta["lasttimestamp"])),
        ("lastkeyframetimestamp", _amf_number(meta["lastkeyframetimestamp"])),
        ("lastkeyframelocation", _amf_number(meta["lastkeyframelocation"])),
        ("keyframes", _amf_object([
            ("times", _amf_number_array(times)),
            ("filepositions", _amf_number_array(poss)),
        ])),
        ("metadatacreator", _amf_string("FMJJ flv_repair")),
    ]
    body = b"".join(_amf_prop(k, v) for k, v in props)
    head = b"\x02" + (10).to_bytes(2, "big") + b"onMetaData"
    return head + b"\x08" + len(props).to_bytes(4, "big") + body + b"\x00\x00\x09"


def repair_flv(src, dst=None, on_progress=None, *, checkpoint=None, open_output=None):
    """修复 FLV。返回统计 dict：
    ok / tags / dropped / ts_fixed / resync / seam_dropped / dedup_chunks / dedup_dropped /
    scripts_dropped / keyframes / out / error。

    seam_dropped = 跳变点之后（含文件开头的 P 帧）被丢掉的非关键帧与非关键帧期间的音频数量；
    dedup_chunks / dedup_dropped = 被判定为重复推送而整块丢弃的视频块数量 / tag 数量
    （块以视频关键帧、序列头为边界，内容指纹 + 最近 16 块窗口，时间连续的同内容块不丢）。
    """
    st = _new_stats()
    if dst is None:
        root, ext = os.path.splitext(src)
        dst = root + "_修复" + (ext or ".flv")
    st["out"] = dst
    controlled = checkpoint is not None or open_output is not None
    check = checkpoint if checkpoint is not None else _noop
    check()
    if os.path.abspath(src) == os.path.abspath(dst):
        st["error"] = "输出文件不能覆盖源文件"
        return st
    try:
        total = max(1, os.path.getsize(src))
    except OSError as e:
        st["error"] = str(e)
        return st

    def report(value):
        if not on_progress:
            return
        try:
            on_progress(max(0.0, min(0.99, value)))
        except Exception:
            if controlled:
                raise
            pass

    try:
        check()
        # 第一遍：扫描、去重、重排时间戳，得到关键帧在输出中的相对位置
        rep1, keyframes, rel_bytes, st1 = _scan(src, check, report, total, 0.0, 0.45)
        check()
        if not rep1._wrote_any:
            st["error"] = "没有解析到有效 tag"
            return st
        meta = {
            "duration": round(rep1._max_out / 1000.0, 3),
            "filesize": 0,
            "has_video": rep1._has_video,
            "has_audio": rep1._has_audio,
            "video_codec": rep1._video_codec,
            "audio_codec": rep1._audio_codec,
            "lasttimestamp": round(rep1._max_out / 1000.0, 3),
            "lastkeyframetimestamp": round(keyframes[-1][0] / 1000.0, 3) if keyframes else 0.0,
            "lastkeyframelocation": 0,
        }
        payload = _metadata_payload(meta, keyframes, 0)
        meta_total = _TAG_HDR + len(payload) + _PREV_SIZE
        base = _FLV_HEADER + meta_total
        meta["filesize"] = base + rel_bytes
        if keyframes:
            meta["lastkeyframelocation"] = base + keyframes[-1][1]
        payload = _metadata_payload(meta, keyframes, base)
        if _TAG_HDR + len(payload) + _PREV_SIZE != meta_total:
            raise ValueError("元数据长度不一致")
        check()

        # 第二遍：写出
        st = _new_stats()
        rep2 = _Repairer(st)
        kf2 = []
        rel2 = 0
        seen = 0
        with open(src, "rb") as fi, (open_output(dst) if open_output else open(dst, "wb")) as fo:
            first = True
            for item in _iter_source_tags(fi, check, st):
                if item[0] == "head":
                    if first:
                        first = False
                        check()
                        fo.write(item[1][:9] + b"\x00\x00\x00\x00")
                        fo.write(bytes((18,)) + len(payload).to_bytes(3, "big")
                                 + b"\x00\x00\x00\x00\x00\x00\x00" + payload
                                 + (len(payload) + _TAG_HDR).to_bytes(4, "big"))
                        st["tags"] += 1
                        check()
                    continue
                for out in rep2.feed(item[0], item[1], item[2], item[3]):
                    ttype, tail, out_ts, data, kind = out
                    if kind == "key" and len(kf2) < _KEYFRAME_LIMIT:
                        kf2.append((out_ts, rel2))
                    check()
                    fo.write(bytes((ttype,)) + len(data).to_bytes(3, "big")
                             + _mk_ts(out_ts, (out_ts >> 24) & 0xFF) + tail + data
                             + (len(data) + _TAG_HDR).to_bytes(4, "big"))
                    st["tags"] += 1
                    rel2 += _TAG_HDR + len(data) + _PREV_SIZE
                seen += 1
                if seen % 500 == 0:
                    report(0.45 + 0.53 * min(1.0, fi.tell() / total))
                    check()
            for out in rep2.finish():
                ttype, tail, out_ts, data, kind = out
                if kind == "key" and len(kf2) < _KEYFRAME_LIMIT:
                    kf2.append((out_ts, rel2))
                check()
                fo.write(bytes((ttype,)) + len(data).to_bytes(3, "big")
                         + _mk_ts(out_ts, (out_ts >> 24) & 0xFF) + tail + data
                         + (len(data) + _TAG_HDR).to_bytes(4, "big"))
                st["tags"] += 1
                rel2 += _TAG_HDR + len(data) + _PREV_SIZE
            check()
        st["out"] = dst
        if kf2 != keyframes or rel2 != rel_bytes:
            st["error"] = "源文件在修复期间发生变化，请重新修复"
            st["ok"] = False
        else:
            st["keyframes"] = len(keyframes)
            st["ok"] = st["tags"] > 1        # 至少有一个数据 tag（1 个是重建的 onMetaData）
            if not st["ok"]:
                st["error"] = "没有解析到有效 tag"
    except Exception as e:  # noqa: BLE001
        if controlled:
            raise
        st["error"] = str(e)
        st["ok"] = False
    if not st["ok"] and not controlled:
        try:
            if os.path.exists(dst) and os.path.getsize(dst) < 1024:
                os.remove(dst)
        except OSError:
            pass
    return st

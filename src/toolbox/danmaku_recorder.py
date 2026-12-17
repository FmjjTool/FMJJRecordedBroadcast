# -*- coding: utf-8 -*-
"""录制时同步保存弹幕（对应录播姬的「弹幕录制」）。

- B站：写成录播姬/官方播放器都能读的 XML：
      <?xml version="1.0" encoding="UTF-8"?><i>
      <d p="相对秒,模式,字号,颜色,时间戳ms,弹幕池,用户ID,行ID">内容</d>…
      </i>
- 所有平台都额外写 JSONL（method/timestamp/content/user/gift），逐条同步持有的
  文件句柄；不覆盖既有文件。B站 XML 每次成功更新保持闭合，IO 失败保留部分文件。
- 快手/微博/小红书/网易云由 live_chat.BrowserChatFetcher 采集页面消息通道，
  分类与字段对齐抖音/B站（弹幕/礼物/进场/点赞/关注）。

弹幕连接失败绝不影响视频录制：所有异常都在本类内部吞掉并回调日志。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections import deque
from xml.sax.saxutils import escape
from .avatar_cache import recordable_url
from .recording_sidecar_output import SidecarFile, SidecarJsonl
from .recording_cover_storage import _valid_component


# 每个正在取流的房间独立限额。只暂存已校验的业务消息，不保存原始协议包。
_MAX_PENDING_MESSAGES = 4096
_MAX_PENDING_BYTES = 8 * 1024 * 1024


def _checked_message(name, text, metadata):
    """Bound and snapshot adapter data before either persistence or rendering."""
    if (type(name) is not str or len(name) > 64
            or type(text) is not str or len(text) > 16384
            or (metadata is not None and type(metadata) is not dict)):
        raise ValueError
    nodes = 0
    characters = len(name) + len(text)

    def copy_value(value, depth=0):
        nonlocal nodes, characters
        nodes += 1
        if nodes > 2048 or depth > 8:
            raise ValueError
        kind = type(value)
        if kind is str:
            characters += len(value)
            if len(value) > 16384 or characters > 65536:
                raise ValueError
            return value
        if value is None or kind is bool:
            return value
        if kind is int and value.bit_length() <= 63:
            return value
        if kind is float and math.isfinite(value):
            return value
        if kind is list and len(value) <= 256:
            return [copy_value(item, depth + 1) for item in value]
        if kind is dict and len(value) <= 128:
            result = {}
            for key, item in value.items():
                if type(key) is not str or len(key) > 256:
                    raise ValueError
                copy_value(key, depth + 1)
                result[key] = copy_value(item, depth + 1)
            return result
        raise ValueError

    meta = copy_value(metadata if metadata is not None else {})
    for key in ("type", "nickname", "content", "giftName", "giftIcon"):
        if meta.get(key) is not None and type(meta[key]) is not str:
            raise ValueError
    stamp = meta.get("ts")
    if stamp is not None and stamp != "":
        if type(stamp) is str and len(stamp) <= 19 and stamp.isascii() and stamp.isdecimal():
            stamp = int(stamp)
        if type(stamp) is not int or not 0 <= stamp <= 2**63 - 1:
            raise ValueError
    for key in ("giftCount", "giftPrice"):
        value = meta.get(key)
        if value is not None:
            if type(value) not in (int, float, str) or (type(value) is str and len(value) > 64):
                raise ValueError
            if not math.isfinite(float(value)):
                raise ValueError
    encoded = json.dumps([name, text, meta], ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > 65536:
        raise ValueError
    return meta, stamp or int(time.time() * 1000)


def _record_id(value):
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,19}", value) and int(value) < 2**64:
        return value
    return None


def short_count_text(value):
    """仅保留平台的数字缩写，不接受任意文本或把缩写换算成精确数。"""
    if (type(value) is str and len(value) <= 16
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[万亿]\+?|\+)", value)):
        return value
    return None


def _record_fields(m):
    """录制与回放共用的业务字段白名单。0 和缺省分开，累计观看不代替在线人数。"""
    fields = {}
    for key in ("roomTotal", "memberCount", "roomTotalUser", "likeCount", "likeTotal", "followCount"):
        value = m.get(key)
        limit = 1_000_000_000 if key in ("roomTotal", "memberCount") else 2**63 - 1
        if type(value) is int and 0 <= value <= limit:
            fields[key] = value
    for key in ("roomTotalStr", "roomTotalUserStr", "likeTotalStr", "followCountStr"):
        value = m.get(key)
        if short_count_text(value) or (key == "roomTotalUserStr" and type(value) is str
                                      and re.fullmatch(r"[0-9]{1,19}|[0-9]{1,3}(?:,[0-9]{3}){1,6}", value)):
            fields[key] = value
    if m.get("source") in ("im", "ws", "room"):
        fields["source"] = m["source"]
    if _record_id(m.get("messageId")):
        fields["messageId"] = m["messageId"]
    stamp = m.get("serverTimestamp")
    if type(stamp) is int and 1_000_000_000_000 <= stamp < 10_000_000_000_000:
        fields["serverTimestamp"] = stamp
    return fields


def _combo_fields(m):
    fields = {}
    for key in ("repeatEnd", "repeatCount", "comboCount"):
        value = m.get(key)
        if type(value) is int and 0 <= value <= (1 if key == "repeatEnd" else 2**63 - 1):
            fields[key] = value
    return fields


def _record_pieces(pieces):
    if type(pieces) is not list:
        return []
    result = []
    for part in pieces:
        if type(part) is not dict:
            continue
        text = part.get("text") if type(part.get("text")) is str else ""
        url = recordable_url(part.get("url"))
        if text or url:
            piece = {"type": 2 if url else 1, "text": text}
            if url:
                piece["url"] = url
            result.append(piece)
    return result


def make_danmaku_record(name, text, metadata):
    """同步录制、弹幕姬实时记录和回放包使用相同的有界快照，不透传协议包。"""
    m, ts = _checked_message(name, text, metadata)
    rec = {"method": m.get("type") or "", "timestamp": int(ts),
           "content": m.get("content") or text or "",
           "user": {"name": m.get("nickname") or ""}, **_record_fields(m)}
    avatar = recordable_url(m.get("avatar"))
    if avatar:
        rec["user"]["avatar"] = avatar
    if m.get("giftName") or rec["method"] in ("WebcastGiftMessage", "WebcastBindingGiftMessage"):
        gift = {"name": m.get("giftName") or "礼物", "count": m.get("giftCount") or 1,
                "price": m.get("giftPrice") or 0, "icon": recordable_url(m.get("giftIcon")),
                **_combo_fields(m)}
        if _record_id(m.get("giftId")):
            gift["id"] = m["giftId"]
        rec["gift"] = gift
    pieces = _record_pieces(m.get("rtf"))
    if pieces:
        rec["rtfContent"] = pieces
    # 输出字段名和换行也计入单条限额，不能让一条过长消息中断后续录制。
    if len(json.dumps(rec, ensure_ascii=False, allow_nan=False).encode("utf-8")) >= 65536:
        raise ValueError
    return rec, m


def replay_danmaku_fields(record):
    """恢复可选的统计、时钟和连击信息，兼容没有这些字段的旧记录。"""
    fields = _record_fields(record)
    gift = record.get("gift")
    if type(gift) is dict:
        fields.update(_combo_fields(gift))
        if _record_id(gift.get("id")):
            fields["giftId"] = gift["id"]
    return fields


def _xml_text(value):
    """Replace XML 1.0 forbidden code points; keep original text in JSONL."""
    return escape("".join(char if (char in "\t\n\r" or 0x20 <= ord(char) <= 0xD7FF
                                    or 0xE000 <= ord(char) <= 0xFFFD
                                    or 0x10000 <= ord(char) <= 0x10FFFF) else "\ufffd"
                          for char in value))


class DanmakuRecorder:
    """一个房间的弹幕录制任务。"""

    def __init__(self, platform, room, out_dir, base_name, on_log=None,
                 on_message=None, save=True):
        self.platform = platform
        self.room = str(room)
        self.out_dir = out_dir
        self.base = base_name
        self.on_log = on_log or (lambda text, level="info": None)
        self.on_message = on_message
        self.save = save
        self._journal = None
        self._started = False
        self._stopped = False
        self._invalid_reported = False
        self.cleanup_ok = True
        self._write_failed = False
        self._retained = []
        self.path = ""
        self._f = None
        self._lock = threading.RLock()
        self._fetcher = None
        self._count = 0
        self._received_push = False
        self._start_ms = int(time.time() * 1000)
        self._pending = None
        self._pending_bytes = 0
        self._overflow_reported = False

    # ---------- 生命周期 ----------
    def _log(self, text, level="info"):
        try:
            self.on_log(text, level)
        except Exception:
            pass

    @property
    def start_ms(self):
        return self._start_ms

    def _open_output(self):
        if not self.save:
            return
        if not isinstance(self.base, str) or not _valid_component(self.base + ".xml"):
            raise ValueError
        self.path = os.path.join(self.out_dir, self.base + "_弹幕.jsonl")
        self._journal = SidecarJsonl(self.path)
        if self.platform == "bili":
            self._f = SidecarFile(os.path.join(self.out_dir, self.base + ".xml")).open()
            prefix = b'<?xml version="1.0" encoding="UTF-8"?><i>'
            self._f.write(prefix + b"</i>")
            self._xml_end = len(prefix)

    def start(self, *, buffered=False):
        """抖音同步录制可先接入，视频启动成功后再绑定文件和转发回调。"""
        try:
            with self._lock:
                if self._started or self._stopped or (buffered and self.platform != "douyin"):
                    return False
                self._started = True
                if buffered:
                    self._pending = deque()
                else:
                    self._open_output()
                self._start_ms = int(time.time() * 1000)
        except Exception:  # noqa: BLE001
            self._write_failed = True
            self._log("弹幕文件创建失败（不影响视频录制）", "warn")
            self.stop()
            return False
        try:
            if self.platform == "bili":
                from toolbox.bili_live import BiliLiveFetcher
                fetcher = BiliLiveFetcher(self.room, on_message=self._on_msg,
                                          on_room_info=None, on_status=self._on_status)
            elif self.platform == "douyin":
                from toolbox.douyin_live import DouyinLiveFetcher
                fetcher = DouyinLiveFetcher(self.room, on_message=self._on_msg,
                                            on_room_info=None, on_status=self._on_status,
                                            interactive=False)
            else:
                from toolbox.live_chat import BrowserChatFetcher
                fetcher = BrowserChatFetcher(
                    self.platform, self.room, on_message=self._on_msg,
                    on_room_info=None, on_status=self._on_status)
            with self._lock:
                if self._stopped:
                    return False
                self._fetcher = fetcher
                fetcher.start()
                if not buffered:
                    self._log_started()
            return True
        except Exception:  # noqa: BLE001
            self._log("弹幕连接失败（不影响视频录制）", "warn")
            self.stop()
            return False

    def _log_started(self):
        target = "：" + os.path.basename(self.path) if self.path else "（实时渲染）"
        self._log("弹幕接入已开启" + target, "ok")

    def bind_output(self, out_dir, base_name, *, save):
        """沿用原连接。回放缓存与写入新消息共用一把锁，避免交接时漏写或乱序。"""
        try:
            with self._lock:
                if self._stopped or self._pending is None:
                    return False
                self.out_dir, self.base, self.save = out_dir, base_name, save
                self._open_output()
                while self._pending:
                    data = self._pending.popleft()
                    self._pending_bytes -= len(data)
                    self._deliver(*json.loads(data))
                self._pending = None
                if self._stopped:
                    return False
                self._log_started()
                return True
        except Exception:
            self._write_failed = True
            self._log("弹幕文件创建失败（不影响视频录制）", "warn")
            self.stop()
            return False

    def stop(self):
        with self._lock:
            if self._stopped:
                return self._count
            self._stopped = True
            self._pending = None
            self._pending_bytes = 0
            fetcher, self._fetcher = self._fetcher, None
            journal, self._journal = self._journal, None
            xml, self._f = self._f, None
            count = self._count
        # Fetchers may join their callback thread; never stop them under the write lock.
        if fetcher is not None:
            deadline = time.monotonic() + 15.0
            fetcher_ok = True
            worker = None
            try:
                # Browser fetchers clear _thread inside stop; capture it first.
                worker = getattr(fetcher, "_thread", None)
                fetcher.stop()
            except Exception:
                fetcher_ok = False
            if worker is not None:
                try:
                    if worker is threading.current_thread():
                        raise RuntimeError
                    worker.join(max(0.0, deadline - time.monotonic()))
                    if worker.is_alive():
                        raise RuntimeError
                except Exception:
                    fetcher_ok = False
            if not fetcher_ok:
                self.cleanup_ok = False
                self._retained.append(fetcher)
                self._log("弹幕连接尚未完整收尾（不影响视频录制）", "warn")
        self._close_files(journal, xml)
        if self.path and self.cleanup_ok and not self._write_failed:
            if self.platform == "douyin" and not self._received_push:
                self._log("仅收到房间统计，未录到弹幕推送" if count else "本次未收到弹幕数据", "warn")
            else:
                self._log("弹幕录制已结束（%d 条）：%s"
                          % (count, os.path.basename(self.path)), "info")
        return count

    def _close_files(self, journal, xml):
        for resource in (journal, xml):
            if resource is None:
                continue
            try:
                ok = resource.close() is True
            except Exception:
                ok = False
            if not ok:
                self.cleanup_ok = False
                self._retained.append(resource)
        if not self.cleanup_ok:
            self._log("弹幕文件收尾失败（不影响视频录制）", "warn")

    # ---------- 回调 ----------
    def _on_status(self, status, msg):
        with self._lock:
            if self._stopped:
                return
            if status == "error":
                self._log("弹幕连接失败（不影响视频录制）", "warn")
            elif status == "not_live":
                self._log("弹幕连接：直播未开播或已结束", "warn")
            elif status == "auth_login":
                self._log("弹幕账号：登录态已核验，正在接入推送", "info")
            elif status == "auth_unverified":
                self._log("弹幕账号：已携带现有登录态，平台暂未确认身份", "warn")
            elif status == "auth_guest":
                self._log("弹幕已回退游客：礼物和部分资料可能缺失", "warn")
            elif status == "auth_changed":
                self._log("弹幕账号状态已变化，本次弹幕连接已停止", "warn")

    def _on_msg(self, name, text, m=None):
        if self._stopped:
            return
        try:
            rec, m = make_danmaku_record(name, text, m)
        except Exception:
            with self._lock:
                if not self._stopped and not self._invalid_reported:
                    self._invalid_reported = True
                    self._log("已跳过格式无效或超出限额的弹幕消息", "warn")
            return
        with self._lock:
            if self._stopped:
                return
            if self._pending is not None:
                # 按实际编码字节计费，避免深层对象常驻。满时保留最接近视频首帧的消息。
                data = json.dumps([name, text, m, rec], ensure_ascii=False,
                                  allow_nan=False, separators=(",", ":")).encode("utf-8")
                self._pending.append(data)
                self._pending_bytes += len(data)
                while (len(self._pending) > _MAX_PENDING_MESSAGES
                       or self._pending_bytes > _MAX_PENDING_BYTES):
                    self._pending_bytes -= len(self._pending.popleft())
                    if not self._overflow_reported:
                        self._overflow_reported = True
                        self._log("弹幕启动缓存已满，仅保留最近的消息", "warn")
                return
            self._deliver(name, text, m, rec)

    def _deliver(self, name, text, m, rec):
        """调用方持有写入锁。始终使用接收时的时间，不能用缓存刷出时间。"""
        ts = rec["timestamp"]
        try:
            line = None
            if self._f and name in ("弹幕", "表情弹幕"):
                rel = max(0.0, (int(ts) - self._start_ms) / 1000.0)
                rowid = str(abs(hash((ts, m.get("nickname") or "", m.get("content") or ""))) % 10**12)
                body = _xml_text(m.get("content") or text or "")
                line = ('<d p="%.3f,1,25,16777215,%d,0,0,%s">%s</d>'
                        % (rel, int(ts), rowid, body))
            if self._journal and not self._write_failed:
                self._journal.write(rec)
            if line is not None and not self._write_failed:
                encoded = line.encode("utf-8")
                self._f.write_tail(self._xml_end, encoded + b"</i>")
                self._xml_end += len(encoded)
            if not self._write_failed:
                self._count += 1
                if rec["method"] != "RoomSnapshot":
                    self._received_push = True
        except Exception:
            self._write_failed = True
            journal, self._journal = self._journal, None
            xml, self._f = self._f, None
            self._close_files(journal, xml)
            self._log("弹幕写入失败（不影响视频录制）", "warn")
            return
        if self.on_message:
            try:
                self.on_message(name, text, m)
            except Exception:
                pass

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
import threading
import time
from xml.sax.saxutils import escape
from .avatar_cache import recordable_url
from .recording_sidecar_output import SidecarFile, SidecarJsonl
from .recording_cover_storage import _valid_component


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
        self._start_ms = int(time.time() * 1000)

    # ---------- 生命周期 ----------
    def _log(self, text, level="info"):
        try:
            self.on_log(text, level)
        except Exception:
            pass

    def start(self):
        with self._lock:
            if self._started or self._stopped:
                return False
            self._started = True
        try:
            with self._lock:
                if self._stopped:
                    return False
                if self.save:
                    if not isinstance(self.base, str) or not _valid_component(self.base + ".xml"):
                        raise ValueError
                    self.path = os.path.join(self.out_dir, self.base + "_弹幕.jsonl")
                    self._journal = SidecarJsonl(self.path)
                    if self.platform == "bili":
                        self._f = SidecarFile(os.path.join(self.out_dir, self.base + ".xml")).open()
                        prefix = b'<?xml version="1.0" encoding="UTF-8"?><i>'
                        self._f.write(prefix + b"</i>")
                        self._xml_end = len(prefix)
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
                                            on_room_info=None, on_status=self._on_status)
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
                self._log("弹幕接入已开启%s" % (("：" + os.path.basename(self.path)) if self.path else "（实时渲染）"), "ok")
            return True
        except Exception:  # noqa: BLE001
            self._log("弹幕连接失败（不影响视频录制）", "warn")
            self.stop()
            return False

    def stop(self):
        with self._lock:
            if self._stopped:
                return self._count
            self._stopped = True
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

    def _on_msg(self, name, text, m=None):
        if self._stopped:
            return
        try:
            m, ts = _checked_message(name, text, m)
            rec = {"method": m.get("type") or "", "timestamp": int(ts),
                   "content": m.get("content") or text or "",
                   "user": {"name": m.get("nickname") or ""}}
            avatar = recordable_url(m.get("avatar"))
            if avatar and rec["user"]["name"]:
                rec["user"]["avatar"] = avatar
            # 与弹幕姬回放包一致。零人也有效，累计观看量不能代替在线人数。
            for key in ("roomTotal", "memberCount"):
                value = m.get(key)
                if type(value) is int and 0 <= value <= 1_000_000_000:
                    rec[key] = value
                    break
            if m.get("giftName"):
                rec["gift"] = {"name": m["giftName"], "count": m.get("giftCount") or 1,
                               "price": m.get("giftPrice") or 0, "icon": m.get("giftIcon") or ""}
            if m.get("rtf"):
                rec["rtfContent"] = m["rtf"]
            # 输出字段名和换行也计入单条限额，不能让一条过长消息中断后续录制。
            if len(json.dumps(rec, ensure_ascii=False, allow_nan=False).encode("utf-8")) >= 65536:
                raise ValueError
        except Exception:
            with self._lock:
                if not self._stopped and not self._invalid_reported:
                    self._invalid_reported = True
                    self._log("已忽略格式异常或超出限额的弹幕消息", "warn")
            return
        with self._lock:
            if self._stopped:
                return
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
                self._count += 1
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

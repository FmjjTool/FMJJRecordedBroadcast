"""Bounded ASR orchestration over the existing platform clients.

No account store is read here. Anonymous platform clients receive an isolated
transport; explicit Whisper credentials stay bound to their exact HTTPS host.
Every chunk must finish before any result is returned to the L3 file owner.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import copy
import json
import math
from pathlib import Path
import re
import secrets
import ssl
import threading
import time
from urllib.parse import urlsplit

import requests

from . import asr_engine as legacy
from .quark import download_http as wire
from .recording_file_store import recording_directory, recording_temporary_directory
from .sidecar_merge import _decode_bounded
from .utils import AUDIO_EXTS
from .audio_engine import _AUDIO_MUXERS

AsrError, AsrCancelled, AsrSegment = legacy.AsrError, legacy.AsrCancelled, legacy.AsrSegment
MAX_SOURCE = 8 * 1024**3
MAX_CHUNK = 25 * 1024**2
MAX_CHUNKS = 128
MAX_CHUNK_TOTAL = 512 * 1024**2
MAX_RESPONSE = 4 * 1024**2
MAX_RESPONSE_TOTAL = 64 * 1024**2
MAX_SEGMENTS = 100000
MAX_TEXT_BYTES = 8 * 1024**2
MAX_SECONDS = 7200
_B_ROOT = legacy.BcutClient.API
_J_ROOT = legacy.JianyingClient.BASE
_J_SIGN = legacy.JianyingClient.SIGN_URL
_B_UPLOAD_SUFFIXES = ("bilibili.com", "bilivideo.com")
# New vendor/CDN contracts fail closed until explicitly reviewed here.
_J_UPLOAD_SUFFIXES = ("bytedanceapi.com",)
_HEADERS = {"user-agent", "content-type", "authorization", "x-amz-date",
            "x-amz-security-token", "content-crc32", "appvr", "device-time",
            "pf", "sign", "sign-ver", "tdid", "t"}


class _Budget:
    def __init__(self, cancel):
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancel = cancel
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.responses = self.requests = self.sent = 0

    def check(self):
        if self.cancel is not None:
            try:
                cancelled = self.cancel()
            except Exception:
                raise AsrError("无法核实转录取消状态") from None
            if cancelled:raise AsrCancelled("转录已取消")
        if self.stopped.is_set():
            raise AsrError("任一音频块未完整完成，未生成完整字幕")
        if time.monotonic() >= self.deadline:
            raise AsrError("转录超过总时间预算")

    def cancelled(self):
        try:
            self.check()
            return False
        except Exception:
            return True

    def charge(self, *, sent=0, received=0, request=False):
        self.check()
        with self.lock:
            self.requests += int(request)
            self.sent += sent
            self.responses += received
            if (self.requests > 4096 or self.sent > 1024**3
                    or self.responses > MAX_RESPONSE_TOTAL):
                raise AsrError("转录网络请求超过总预算")


def _url(value):
    try:
        host = urlsplit(value).hostname or ""
        host, path = wire._target(value, wire._Policy(host, frozenset(), ""))
        if (all(char in "0123456789." for char in host)
                or host.endswith((".local", ".localhost", ".internal", ".invalid", ".test"))):
            raise ValueError
        return host, path
    except Exception:
        raise AsrError("转录目标必须是受控公网 HTTPS 地址") from None


def _vendor(url, suffixes):
    host, _ = _url(url)
    if not any(host == suffix or host.endswith("." + suffix) for suffix in suffixes):
        raise AsrError("动态上传目标尚未纳入转录安全策略")
    return requests.Request("GET", url).prepare().url


def _json(data, check=None):
    if type(data) is not bytes or len(data) > MAX_RESPONSE:
        raise AsrError("转录响应超过大小预算")
    try:
        value = _decode_bounded(data, check)
        if type(value) is not dict:
            raise ValueError
        return value
    except (AsrCancelled, AsrError):
        raise
    except Exception:
        raise AsrError("转录响应结构或数值无效") from None


def _text(value, maximum=8192, *, empty=False):
    if (type(value) is not str or (not value and not empty) or len(value) > maximum
            or "\0" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise AsrError("转录响应字段无效")
    return value


def _token(value):
    if type(value) is int and 0 < value < 10**64:
        return value
    return _text(value, 4096)


def _utterances(items, duration_ms, *, seconds=False, text_key="text"):
    if type(items) is not list or len(items) > 10000:
        raise AsrError("转录分段数量或结构无效")
    previous, size = -1, 0
    for item in items:
        if type(item) is not dict:
            raise AsrError("转录分段结构无效")
        start = item.get("start" if seconds else "start_time")
        end = item.get("end" if seconds else "end_time")
        allowed = (int, float) if seconds else (int,)
        if (type(start) not in allowed or type(end) not in allowed
                or not math.isfinite(start) or not math.isfinite(end)):
            raise AsrError("转录分段时间无效")
        factor = 1000 if seconds else 1
        if not 0 <= start * factor <= end * factor <= duration_ms + 10000 or start < previous:
            raise AsrError("转录分段时间越界或未排序")
        previous = start
        size += len(_text(item.get(text_key), empty=True).encode("utf-8"))
        if size > MAX_TEXT_BYTES:
            raise AsrError("转录文本超过大小预算")


def _segments(parts, duration_ms):
    if type(parts) is not list or len(parts) > MAX_SEGMENTS:
        raise AsrError("转录分段数量无效")
    previous, total = -1, 0
    for part in parts:
        if (not isinstance(part, AsrSegment) or type(part.start_ms) is not int
                or type(part.end_ms) is not int
                or not 0 <= part.start_ms <= part.end_ms <= duration_ms + 10000
                or part.start_ms < previous):
            raise AsrError("转录分段时间或结构无效")
        previous = part.start_ms
        total += len(_text(part.text, empty=True).encode("utf-8"))
        if total > MAX_TEXT_BYTES:
            raise AsrError("转录文本超过大小预算")
    return parts


def _strict_srt(data, duration_ms):
    if type(data) is not bytes or not data or len(data) > MAX_RESPONSE:
        raise AsrError("转录字幕为空或超过预算")
    try:
        text = data.decode("utf-8-sig")
        blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
        if len(blocks) > 10000:
            raise ValueError
        for block in blocks:
            lines = block.splitlines()
            if not lines or not re.fullmatch(r"[0-9]{1,8}", lines[0].strip()) or len(lines) < 3:
                raise ValueError
            match = legacy._SRT_TIME_RE.fullmatch(lines[1].strip())
            if not match or any(int(value) >= 60 for value in (match[2], match[3], match[6], match[7])):
                raise ValueError
        result = legacy.parse_srt(text)
        if len(result) != len(blocks):
            raise ValueError
        return _segments(result, duration_ms)
    except AsrError:
        raise
    except Exception:
        raise AsrError("转录字幕结构不完整，未接受部分解析结果") from None


class _Response:
    def __init__(self, status, headers, content, parsed=None):
        self.status_code, self.headers = status, requests.structures.CaseInsensitiveDict(headers)
        self.content, self._parsed = content, parsed

    @property
    def text(self):
        try:
            return self.content.decode("utf-8-sig")
        except UnicodeError:
            raise AsrError("转录响应文本编码无效") from None

    def json(self):
        if self._parsed is None:
            raise AsrError("转录响应不是完整 JSON")
        return copy.deepcopy(self._parsed)

    def raise_for_status(self):
        if not 200 <= self.status_code < 300:
            raise AsrError("转录服务拒绝请求；未自动重发")


class _Session:
    """A requests-shaped adapter with no ambient session or credential state."""
    def __init__(self, engine, budget, duration_ms, chunk_size, whisper_url=""):
        self.engine, self.budget = engine, budget
        self.duration_ms, self.chunk_size = duration_ms, chunk_size
        self.deadline = min(budget.deadline, time.monotonic() + 1200)
        self.whisper_url = whisper_url
        self.tickets = {}
        self.spent_tickets = set()

    def close(self):
        self.tickets.clear()
        self.spent_tickets.clear()

    def check(self):
        self.budget.check()
        if time.monotonic() >= self.deadline:
            raise AsrError("单块转录超过时间预算")

    def stopped(self):
        try:
            self.check()
            return False
        except Exception:
            return True

    def get(self, url, **kwargs):return self.request("GET", url, **kwargs)
    def post(self, url, **kwargs):return self.request("POST", url, **kwargs)
    def put(self, url, **kwargs):return self.request("PUT", url, **kwargs)

    def request(self, method, url, **kwargs):
        self.check()
        try:
            if method not in {"GET", "POST", "PUT"} or set(kwargs) - {"headers", "timeout", "data", "json", "params", "files"}:
                raise ValueError
            kwargs.pop("timeout", None)  # The native transport owns its total deadline.
            headers = kwargs.pop("headers", {})
            if type(headers) is not dict or len(headers) > 24:
                raise ValueError
            clean, total = {}, 0
            for key, value in headers.items():
                if (type(key) is not str or type(value) is not str or key.lower() not in _HEADERS
                        or any(ord(char) < 32 or ord(char) == 127 for char in key + value)):
                    raise ValueError
                total += len(key) + len(value)
                if total > 32768 or key.lower() in clean:
                    raise ValueError
                clean[key.lower()] = value
            prepared = requests.Request(method, url, headers=clean, **kwargs).prepare()
            host, path = _url(prepared.url)
            route = urlsplit(prepared.url).path or "/"
            fixed = (self.engine == legacy.ENGINE_BIJIAN and host == "member.bilibili.com"
                     and (method, route) in {("POST", "/x/bcut/rubick-interface/resource/create"),
                         ("POST", "/x/bcut/rubick-interface/resource/create/complete"),
                         ("POST", "/x/bcut/rubick-interface/task"),
                         ("GET", "/x/bcut/rubick-interface/task/result")})
            fixed = fixed or (self.engine == legacy.ENGINE_JIANYING and (
                (host == urlsplit(_J_ROOT).hostname and method == "POST" and route in {
                    "/lv/v1/upload_sign", "/lv/v1/audio_subtitle/submit", "/lv/v1/audio_subtitle/query"})
                or (prepared.url == _J_SIGN and method == "POST")
                or (host == "vod.bytedanceapi.com" and method == "GET" and route == "/"
                    and "Action=ApplyUploadInner&" in prepared.url)))
            fixed = fixed or (self.engine == legacy.ENGINE_WHISPER_API
                              and method == "POST" and prepared.url == self.whisper_url)
            ticket = self.tickets.get((method, prepared.url))
            if not fixed and (ticket is None or (method, prepared.url) in self.spent_tickets):
                raise ValueError
            if ("authorization" in clean and not (self.engine == legacy.ENGINE_WHISPER_API and fixed)
                    and not (self.engine == legacy.ENGINE_JIANYING and (
                        host == "vod.bytedanceapi.com" or ticket is not None
                        and clean["authorization"] == ticket))):
                raise ValueError
            if "x-amz-security-token" in clean and host != "vod.bytedanceapi.com":
                raise ValueError
            body = prepared.body or b""
            body = body.encode("utf-8") if type(body) is str else body
            if type(body) is not bytes or len(body) > MAX_CHUNK + 65536:
                raise ValueError
            self.budget.charge(sent=len(body), request=True)
            if ticket is not None:
                # An uncertain upload must not be retried with the same ticket.
                self.spent_tickets.add((method, prepared.url))
        except (AsrError, AsrCancelled):
            raise
        except Exception:
            raise AsrError("转录请求参数、凭据目标或上传票据无效") from None
        response = self._exchange(method, host, path, dict(prepared.headers), body,
                                  report=bool(ticket is not None and method == "POST"))
        parsed = self._ingest(method, prepared.url, response)
        response._parsed = parsed
        return response

    def _exchange(self, method, host, path, headers, body, *, report=False):
        connection = raw = None
        try:
            self.check()
            addresses = wire._addresses(host, self.stopped, self.deadline)
            context = ssl.create_default_context()
            context.keylog_filename = None
            connection = wire._PinnedHTTPSConnection(host, addresses,
                min(30, max(.01, self.deadline - time.monotonic())), context,
                self.stopped, self.deadline)
            connection.connect()
            connection._download_socket = connection.sock
            wire._watch_transfer(connection, self.stopped, self.deadline)
            connection.putrequest(method, path, skip_accept_encoding=True)
            for key, value in {**headers, "Accept-Encoding": "identity", "Connection": "close"}.items():
                connection.putheader(key, value)
            connection.endheaders()
            for start in range(0, len(body), 65536):
                self.check()
                connection.send(body[start:start + 65536])
            raw = connection.getresponse()
            pairs = raw.getheaders()
            if len([1 for key, _ in pairs if key.lower() == "content-type"]) > 1:
                raise AsrError("转录响应头重复")
            response = wire.DownloadResponse(connection, raw, self.stopped, self.deadline)
            # The existing J protocol's CRC report may return 400; recognition
            # still must submit and return a fully validated result afterwards.
            if not 200 <= response.status_code < 300 and not (report and response.status_code == 400):
                raise AsrError("转录服务拒绝请求或返回跳转；未自动重发")
            if response.content_length is not None and response.content_length > MAX_RESPONSE:
                raise AsrError("转录响应超过大小预算")
            data = bytearray()
            for chunk in response.iter_content(65536):
                self.check()
                self.budget.charge(received=len(chunk))
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise AsrError("转录响应超过大小预算")
            self.check()
            return _Response(response.status_code,
                {key: value for key, value in response.headers.items()
                 if key in {"content-type", "etag", "content-crc32"}}, bytes(data))
        except (AsrError, AsrCancelled):
            raise
        except Exception:
            self.budget.check()
            raise AsrError("转录连接或响应未完整完成；未自动重发") from None
        finally:
            wire._close_transport(connection, raw)

    def _ingest(self, method, url, response):
        route = urlsplit(url).path
        ticket = self.tickets.get((method, url))
        if ticket is not None:
            if self.engine == legacy.ENGINE_BIJIAN:
                _text(response.headers.get("etag"), 1024)
            return None
        kind = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if kind != "application/json" and not (kind.startswith("application/") and kind.endswith("+json")):
            if self.engine == legacy.ENGINE_WHISPER_API and kind in {"text/plain", "application/x-subrip", "text/srt"}:
                _strict_srt(response.content, self.duration_ms)
                return None
            raise AsrError("转录响应类型无效")
        document = _json(response.content, self.check)
        if self.engine == legacy.ENGINE_WHISPER_API:
            _utterances(document.get("segments"), self.duration_ms, seconds=True)
        elif self.engine == legacy.ENGINE_BIJIAN:
            if "code" in document and (type(document["code"]) is not int or document["code"] != 0):
                raise AsrError("转录服务拒绝请求")
            data = document.get("data")
            if type(data) is not dict:
                raise AsrError("转录响应缺少完整数据")
            if route.endswith("/resource/create"):
                for key in ("resource_id", "in_boss_key", "upload_id"):_token(data.get(key))
                size = data.get("per_size")
                urls = data.get("upload_urls")
                if (type(size) is not int or not 0 < size <= MAX_CHUNK or type(urls) is not list
                        or not 1 <= len(urls) <= 128 or len(urls) != math.ceil(self.chunk_size / size)):
                    raise AsrError("音频分片上传契约无效")
                for target in urls:
                    target = _vendor(target, _B_UPLOAD_SUFFIXES)
                    if ("PUT", target) in self.tickets:raise AsrError("上传票据重复")
                    self.tickets[("PUT", target)] = ""
            elif route.endswith("/resource/create/complete"):
                _vendor(data.get("download_url"), _B_UPLOAD_SUFFIXES)
            elif route.endswith("/task/result"):
                state = data.get("state")
                if type(state) is not int or state not in {0, 1, 2, 3, 4}:
                    raise AsrError("转录任务状态无效")
                if state == 4:
                    value = data.get("result")
                    value = _json(value.encode("utf-8"), self.check) if type(value) is str else value
                    if type(value) is not dict:raise AsrError("转录任务结果不完整")
                    _utterances(value.get("utterances"), self.duration_ms, text_key="transcript")
                    data["result"] = value
            elif route.endswith("/task"):_token(data.get("task_id"))
        elif url == _J_SIGN:
            if not re.fullmatch(r"[a-fA-F0-9]{16,512}", _text(document.get("sign"), 512)):
                raise AsrError("签名响应结构无效")
        elif urlsplit(url).hostname == "vod.bytedanceapi.com":
            result = document.get("Result")
            upload = result.get("UploadAddress") if type(result) is dict else None
            if type(upload) is not dict:raise AsrError("上传地址结构无效")
            stores, hosts = upload.get("StoreInfos"), upload.get("UploadHosts")
            if type(stores) is not list or len(stores) != 1 or type(stores[0]) is not dict or type(hosts) is not list or len(hosts) != 1:
                raise AsrError("上传地址数量无效")
            store = stores[0]
            uri, identity, auth = (_text(store.get(key), 4096) for key in ("StoreUri", "UploadID", "Auth"))
            if (any(char in uri + identity for char in "?#\\\r\n") or uri.startswith("/")
                    or any(part in {"", ".", ".."} for part in uri.split("/"))):
                raise AsrError("上传地址路径无效")
            target = _vendor("https://" + _text(hosts[0], 253) + "/" + uri, _J_UPLOAD_SUFFIXES)
            for verb, query in (("PUT", f"?partNumber=1&uploadID={identity}"), ("POST", f"?uploadID={identity}")):
                self.tickets[(verb, requests.Request(verb, target + query).prepare().url)] = auth
        else:
            if type(document.get("ret")) not in (str, int) or str(document["ret"]) != "0" or type(document.get("data")) is not dict:
                raise AsrError("转录服务响应状态或数据无效")
            data = document["data"]
            if route.endswith("/upload_sign"):
                for key in ("access_key_id", "secret_access_key", "session_token"):_text(data.get(key), 8192)
            elif route.endswith("/submit"):_token(data.get("id"))
            elif route.endswith("/query") and "utterances" in data:
                _utterances(data["utterances"], self.duration_ms)
        return document


def _whisper_config(config):
    if type(config) is not dict or set(config) != {"base_url", "api_key", "model"}:
        raise AsrError("Whisper 设置无效")
    base = _text(config["base_url"], 4096).rstrip("/")
    _url(base)
    _text(config["api_key"], 8192)
    _text(config["model"], 256)
    if any(ord(char) < 32 or ord(char) == 127 for char in config["api_key"]):
        raise AsrError("Whisper 设置无效")
    return {**config, "base_url": base}


def _duration(path, budget):
    result = legacy.run_media([legacy.find_ffprobe_exe(), "-v", "error", "-show_entries",
        "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        probe=True, capture_output=True, text=True, timeout=min(60, max(1, budget.deadline-time.monotonic())),
        cancel=budget.cancelled, check=True, max_output_bytes=65536)
    try:
        value = float(result.stdout.strip())
        if result.returncode or not math.isfinite(value) or not 0 < value <= 7*86400:
            raise ValueError
        return value
    except Exception:
        raise AsrError("音频时长无效或超过安全预算") from None


def _local(path, model, language, budget, owner, length, progress):
    with ExitStack() as pins:
        root = legacy.get_models_dir()
        program = pins.enter_context(recording_directory(root))
        program.snapshot(legacy.PROGRAM_FILE, for_external=True)
        models = pins.enter_context(recording_directory(root, "faster-whisper-" + model))
        for name in legacy.model_specs(model):models.snapshot(name, for_external=True)
        client = legacy.LocalWhisperClient(model, language)
        def read_output(output):
            if Path(output).parent != owner.path:
                raise AsrError("本地字幕输出越界")
            data = owner.read(Path(output).name, MAX_RESPONSE)
            snapshot = owner.snapshot(Path(output).name)
            segments = _strict_srt(data, int(length*1000))
            owner.discard_created(Path(output).name, snapshot)
            return segments
        return client.transcribe(path, progress, budget.cancelled,
            timeout=min(1800, max(1, budget.deadline-time.monotonic())),
            output_dir=owner.path, output_reader=read_output)


def transcribe_audio(audio_path, engine, *, local_model="base", whisper_api=None,
                     language="zh", chunk_sec=600, overlap_sec=10, concurrency=3,
                     progress=None, cancel=None):
    """Return complete validated segments; a failed chunk never yields partial success."""
    if (type(engine) is not str or engine not in dict(legacy.ASR_ENGINES)
            or type(local_model) is not str or local_model not in {key for key, _, _ in legacy.LOCAL_MODELS}
            or type(language) is not str or len(language) > 16
            or (language and language != "auto" and re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?", language) is None)
            or type(chunk_sec) is not int or not 30 <= chunk_sec <= 3600
            or type(overlap_sec) is not int or not 0 <= overlap_sec <= min(300, chunk_sec//2)
            or type(concurrency) is not int or not 1 <= concurrency <= 5
            or (cancel is not None and not callable(cancel))
            or (progress is not None and not callable(progress))):
        raise AsrError("转录参数无效")
    config = _whisper_config(whisper_api) if engine == legacy.ENGINE_WHISPER_API else None
    budget = _Budget(cancel)
    notify = progress or (lambda percent, message: None)
    language = "" if language == "auto" else language
    try:
        path = Path(audio_path)
        if (not path.is_absolute() or path.suffix.lower() not in AUDIO_EXTS | set(_AUDIO_MUXERS)
                or any(part.casefold() in {"config", "configs", "auth", "credentials", "cookies",
                    "cookie", "tokens", "sessions", "profile", "profiles"} for part in path.parts[1:-1])):
            raise AsrError("音频路径无效或位于状态目录")
        with recording_directory(path.parent) as source:
            snapshot = source.snapshot(path.name, for_external=True)
            if not 0 < snapshot["size"] <= MAX_SOURCE:raise AsrError("音频超过大小预算")
            budget.check()
            duration = _duration(path, budget)
            chunks = legacy.plan_chunks(duration, chunk_sec, overlap_sec)
            if not 1 <= len(chunks) <= MAX_CHUNKS:raise AsrError("音频切块数量超过预算")
            with recording_temporary_directory() as owner:
                with ExitStack() as stages:
                    files, total = [], 0
                    for index, (start, length) in enumerate(chunks):
                        budget.check()
                        temporary = stages.enter_context(owner.external_output())
                        try:
                            legacy.extract_mp3_chunk(path, start, length, temporary.path,
                                cancel=budget.cancelled, timeout=min(1800, max(1, budget.deadline-time.monotonic())),
                                max_bytes=MAX_CHUNK)
                        except AsrCancelled:
                            raise
                        except Exception:
                            budget.check()
                            raise AsrError("音频切块未完整完成，未发送转录请求") from None
                        info = stages.enter_context(owner.seal_external(temporary, MAX_CHUNK))
                        if abs(_duration(temporary.path, budget) - length) > .25:
                            raise AsrError("音频切块时长不完整")
                        total += info["size"]
                        if total > MAX_CHUNK_TOTAL:raise AsrError("音频切块总大小超过预算")
                        files.append(temporary.path)
                        notify(2 + int(6*(index+1)/len(chunks)), "音频切块")
                    results = [None]*len(chunks)
                    percentages, progress_lock = [0]*len(chunks), threading.Lock()
                    def run_chunk(index):
                        budget.check()
                        length = chunks[index][1]
                        def callback(percent, _message):
                            with progress_lock:
                                percentages[index] = max(percentages[index], min(100, max(0, percent)))
                                overall = min(97, 8+int(88*sum(percentages)/(100*len(chunks))))
                            notify(overall, "转录音频块")
                        if engine == legacy.ENGINE_LOCAL:
                            return _local(files[index], local_model, language, budget, owner, length, callback)
                        endpoint = config["base_url"] + "/audio/transcriptions" if config else ""
                        transport = _Session(engine, budget, int(length*1000), files[index].stat().st_size, endpoint)
                        try:
                            if engine == legacy.ENGINE_WHISPER_API:
                                client = legacy.WhisperApiClient(config["base_url"], config["api_key"], config["model"],
                                    session=transport, upload_filename="audio.mp3")
                                return client.transcribe(files[index], callback, transport.stopped, language)
                            elif engine == legacy.ENGINE_BIJIAN:
                                client = legacy.BcutClient()
                                client.session.close();client.session = transport
                            else:
                                client = legacy.JianyingClient.__new__(legacy.JianyingClient)
                                client.session = transport
                                client.tdid = str(390+int(str(legacy.datetime.now().year)[-1])) + f"{secrets.randbelow(10**13):013d}"
                                client.duration_reader = lambda _path: length
                            return client.transcribe(files[index], callback, transport.stopped)
                        finally:transport.close()
                    workers = 1 if engine == legacy.ENGINE_LOCAL else concurrency
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futures = {pool.submit(run_chunk, index):index for index in range(len(chunks))}
                        first, segment_count, text_bytes = None, 0, 0
                        for future in as_completed(futures):
                            try:
                                index = futures[future]
                                results[index] = _segments(future.result(), int(chunks[index][1]*1000))
                                segment_count += len(results[index])
                                text_bytes += sum(len(part.text.encode("utf-8")) for part in results[index])
                                if segment_count > MAX_SEGMENTS or text_bytes > MAX_TEXT_BYTES:
                                    raise AsrError("转录结果超过总分段或文本预算")
                            except Exception as error:
                                if first is None:first = error
                                budget.stopped.set()
                                for pending in futures:pending.cancel()
                        if first is not None:
                            if cancel is not None and cancel():raise AsrCancelled("转录已取消")
                            raise AsrError("任一音频块未完整完成，未生成完整字幕") from None
                    budget.check()
                    if any(part is None for part in results):raise AsrError("转录结果缺少音频块")
                    merged = legacy._merge_segments(results, [int(start*1000) for start, _ in chunks], overlap_sec*1000)
                    _segments(merged, int(duration*1000))
                    if not merged:raise AsrError("未识别到完整文字")
                    notify(100, "转录完成")
                    return merged
    except (AsrError, AsrCancelled):
        raise
    except Exception:
        budget.check()
        raise AsrError("转录未完整完成，未生成字幕") from None

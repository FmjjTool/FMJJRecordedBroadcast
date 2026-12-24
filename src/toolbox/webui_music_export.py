"""Qt-free exports of exact, bounded music-search snapshots.

Search snapshots are derived, process-local JSON bytes (schema 1), not another
music database, credential store or persistent configuration. This module owns
only snapshot expiry and export workspaces; the shared music exporter owns the
raw/translated format rules. Outputs are private JobManager attachments and
never use the user's music-information directory. No export fetches metadata.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zipfile

from music.models import SearchResult, SongInfo
from toolbox import webui_music
from toolbox.native_export_file import NativeExportFile as _NativeExportFile

from toolbox.public_json import checked_public


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


MAX_RESULTS = 3
MAX_ROWS = 300
MAX_MEMORY = 24 * 1024 * 1024
TTL_SECONDS = 30 * 60
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_BYTES = MAX_OUTPUT_BYTES + 1024 * 1024
MAX_NODES = 100_000
MAX_DEPTH = 16
MAX_STRING_BYTES = 2 * 1024 * 1024
_PUBLIC_QUERY = {"id", "songid", "songmid", "albumid", "albummid", "singerid",
                 "singermid", "artistid", "mid", "platform", "type"}
_SECRET_KEYS = {"cookie", "cookies", "setcookie", "authorization", "proxyauthorization",
                "password", "passwd", "pwd", "secret", "clientsecret", "apikey",
                "accesskey", "accesstoken", "refreshtoken", "idtoken", "token",
                "session", "sessionid", "sessionkey", "storagestate", "csrf",
                "csrftoken", "auth", "authkey", "authentication", "privatekey",
                "signingkey", "credentials", "credential", "localstorage", "sessionstorage"}
_SECRET_PARTS = {"cookie", "cookies", "authorization", "password", "passwd", "secret",
                 "csrf", "token"}
_CONTENT_FIELDS = {"song_name", "title", "subtitle", "alias", "singer", "album_name", "lyrics"}
_URL = re.compile(r"(?:https?:)?//[^\s<>\"'\[\]()]+", re.IGNORECASE)
_AUTH_TEXT = re.compile(
    r"\b(?:cookie|authorization|access[_ -]?token|refresh[_ -]?token|password|passwd|"
    r"client[_ -]?secret)[\"']?\s*[:=]", re.IGNORECASE)


class _ExportError(ValueError):
    """Deliberately public, path-free diagnostic text."""


def _secret_key(key):
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    parts = set(re.findall(r"[a-z0-9]+", separated.casefold()))
    normalized = "".join(re.findall(r"[a-z0-9]+", key.casefold()))
    return normalized in _SECRET_KEYS or bool(parts & _SECRET_PARTS)


def _public_url(value):
    try:
        source = urlsplit(value)
        if source.scheme.lower() not in ("", "http", "https") or not source.hostname:
            return "[已移除链接]"
        host = source.hostname
        if ":" in host:
            host = "[" + host + "]"
        if source.port is not None:
            host += ":" + str(source.port)
        query = [(key, val) for key, val in parse_qsl(source.query, keep_blank_values=True,
                                                    max_num_fields=1000)
                 if key.casefold() in _PUBLIC_QUERY and len(val) <= 200]
        fragment = ""
        if (source.hostname.lower() in ("www.kugou.com", "kugou.com")
                and source.path.rstrip("/") == "/song"):
            # Kugou song pages use a public song hash as their fragment route.
            # Keep only that identity, never other fragment parameters.
            hashes = [val for key, val in parse_qsl(source.fragment, max_num_fields=1000)
                      if key == "hash"]
            if len(hashes) == 1 and re.fullmatch(r"[a-fA-F0-9]{32}", hashes[0]):
                fragment = "hash=" + hashes[0]
        return urlunsplit((source.scheme, host, source.path, urlencode(query), fragment))
    except (ValueError, UnicodeError):
        return "[已移除链接]"


class _Cleaner:
    def __init__(self):
        self.nodes = 0
        self.bytes = 0
        self.redactions = 0

    def walk(self, value, *, depth=0, content=False):
        self.nodes += 1
        if depth > MAX_DEPTH or self.nodes > MAX_NODES:
            raise _ExportError("搜索信息结构过大，请缩小搜索范围后重试导出")
        if value is None or type(value) in (bool, int):
            if type(value) is int and value.bit_length() > 4096:
                raise _ExportError("搜索信息含不支持的数据，请重新搜索后重试")
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise _ExportError("搜索信息含不支持的数据，请重新搜索后重试")
            return value
        if type(value) is str:
            size = len(value.encode("utf-8"))
            self.bytes += size
            if size > MAX_STRING_BYTES or self.bytes > MAX_MEMORY:
                raise _ExportError("搜索信息过大，请缩小搜索范围后重试导出")
            if not content and value.lstrip().startswith(("{", "[")):
                try:
                    embedded = json.loads(value)
                except RecursionError:
                    raise _ExportError("搜索信息结构过大，请缩小搜索范围后重试导出") from None
                except ValueError:
                    embedded = None
                if type(embedded) in (dict, list):
                    # Some adapters retain the raw response as JSON text.
                    # Preserve that field's string type while cleaning its tree.
                    clean = self.walk(embedded, depth=depth + 1)
                    return json.dumps(clean, ensure_ascii=False, allow_nan=False)
            if not content and _AUTH_TEXT.search(value):
                self.redactions += 1
                return "[已移除敏感信息]"
            cleaned = _URL.sub(lambda match: _public_url(match.group()), value)
            if cleaned != value:
                self.redactions += 1
            return cleaned
        if type(value) is list:
            return [self.walk(item, depth=depth + 1, content=content) for item in value]
        if type(value) is dict:
            result = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise _ExportError("搜索信息含不支持的数据，请重新搜索后重试")
                if _secret_key(key):
                    self.redactions += 1
                    continue
                self.bytes += len(key.encode("utf-8"))
                if self.bytes > MAX_MEMORY:
                    raise _ExportError("搜索信息过大，请缩小搜索范围后重试导出")
                result[key] = self.walk(item, depth=depth + 1,
                                        content=depth == 0 and key in _CONTENT_FIELDS)
            return result
        raise _ExportError("搜索信息含不支持的数据，请重新搜索后重试")


def _check_cancel(callback):
    if callback():
        raise InterruptedError("已取消音乐信息导出")


def _progress(callback, message, fraction):
    callback(message, fraction)


def _regular(path):
    value = path.lstat()
    if (stat.S_ISLNK(value.st_mode)
            or getattr(value, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)):
        raise _ExportError("导出产物位置不安全，请重新导出")
    return value


class _ExportOutputs:
    """Export-specific high-water budgets layered over the task output sink."""

    def __init__(self, root, open_output, checkpoint, is_cancelled):
        self.root = root
        self._open_output = open_output
        self._checkpoint = checkpoint
        self._is_cancelled = is_cancelled
        self.failed = False
        self.raw_bytes = 0
        self.files = 0
        self.active = set()

    def reject(self):
        self.failed = True
        raise _ExportError("导出写入或资源限制校验失败，请减少勾选歌曲后重试")

    def checkpoint(self):
        self._checkpoint()
        _check_cancel(self._is_cancelled)
        if self.failed:
            self.reject()

    def _path(self, value):
        self.checkpoint()
        path = Path(value)
        try:
            relative = path.relative_to(self.root)
            if any(part == '..' or part.endswith(('.', ' ')) or
                   _is_reserved(part) or
                   any(char in '<>:"|?*' or ord(char) < 32 or ord(char) == 127 for char in part)
                   for part in relative.parts):
                self.reject()
            current = self.root
            for part in (None, *relative.parts[:-1]):
                if part is not None:
                    current /= part
                if not stat.S_ISDIR(_regular(current).st_mode):
                    self.reject()
            return path
        except (OSError, ValueError, TypeError):
            self.reject()

    def mkdir(self, value):
        self.checkpoint()
        path = Path(value)
        try:
            relative = path.relative_to(self.root)
            current = self.root
            for part in relative.parts:
                current /= part
                self._path(current)
                self.checkpoint()
                try:
                    current.mkdir()
                except FileExistsError:
                    pass
                if not stat.S_ISDIR(_regular(current).st_mode):
                    self.reject()
        except (OSError, ValueError, TypeError):
            self.reject()

    def open(self, value, *, archive=False):
        path = self._path(value)
        if self.files >= MAX_ROWS + 10:
            self.reject()
        try:
            raw = self._open_output(path)
        except Exception:
            self.failed = True
            raise
        self.files += 1
        stream = _ExportFile(self, raw, archive)
        self.active.add(stream)
        return stream

    def finish(self):
        self.checkpoint()
        if self.active:
            self.reject()


class _ExportFile:
    """Charge file growth before delegation, including ZIP seek/close writes."""

    def __init__(self, owner, raw, archive):
        self.owner, self.raw, self.archive = owner, raw, archive
        self.size = 0
        self.closed = False

    def _call(self, method, *args):
        try:
            self.owner.checkpoint()
            if self.closed:
                self.owner.reject()
            return getattr(self.raw, method)(*args)
        except Exception:
            self.owner.failed = True
            raise

    def write(self, data):
        try:
            if type(data) not in (bytes, bytearray, memoryview):
                self.owner.reject()
            length = memoryview(data).nbytes
            end = self.tell() + length
            growth = max(0, end - self.size)
            if end > (MAX_ARCHIVE_BYTES if self.archive else MAX_FILE_BYTES):
                self.owner.reject()
            if not self.archive:
                if self.owner.raw_bytes + growth > MAX_OUTPUT_BYTES:
                    self.owner.reject()
                self.owner.raw_bytes += growth
            self.size = max(self.size, end)
            if self._call('write', data) != length:
                self.owner.reject()
            return length
        except Exception:
            self.owner.failed = True
            raise

    def tell(self):
        return self._call('tell')

    def seek(self, *args):
        return self._call('seek', *args)

    def flush(self):
        return self._call('flush')

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.raw.close()
            except Exception:
                self.owner.failed = True
                raise
            finally:
                self.owner.active.discard(self)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class MusicSearchExports:
    """Search normally, retain safe full models, then export selected IDs only."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.RLock()
        self._export_lock = threading.Lock()
        self._results = OrderedDict()

    def _expire(self):
        now = self._clock()
        for key in list(self._results):
            if now - self._results[key]["created"] >= TTL_SECONDS:
                del self._results[key]

    @checked_public
    def search(self, payload, on_log=None, is_cancelled=None):
        captured = []
        outcome = webui_music.search(payload, on_log=on_log, is_cancelled=is_cancelled,
                                     on_songs=captured.extend)
        return self._remember(outcome, captured)

    @checked_public
    def resolve(self, payload, on_log=None, is_cancelled=None):
        from toolbox import webui_music_resolve

        captured = []
        outcome = webui_music_resolve.resolve_entity(
            payload, on_log=on_log, is_cancelled=is_cancelled, on_songs=captured.extend)
        if is_cancelled and is_cancelled():
            raise InterruptedError("已取消单曲解析")
        return self._remember(outcome, captured)

    def _remember(self, outcome, captured):
        outcome.update(export_result_id="", export_available=False, expires_in=TTL_SECONDS,
                       export_message="没有可导出的歌曲结果")
        if not captured:
            return outcome
        try:
            if len(captured) > MAX_ROWS or len(captured) != len(outcome["items"]):
                raise _ExportError("搜索结果过多，请缩小范围后重试导出")
            cleaner = _Cleaner()
            keyword = cleaner.walk(outcome["keyword"], content=True)
            songs = []
            for song in captured:
                if not isinstance(song, SongInfo):
                    raise _ExportError("搜索信息格式不受支持，请重新搜索后重试")
                clean = cleaner.walk(song.model_dump(mode="python"))
                # Validation also verifies nested file, MV and payment fields.
                validated = SongInfo.model_validate(clean)
                songs.append(json.dumps(validated.model_dump(mode="python"), ensure_ascii=False,
                                        allow_nan=False, separators=(",", ":")).encode("utf-8"))
            size = sum(map(len, songs)) + len(keyword.encode("utf-8"))
            if size > MAX_MEMORY:
                raise _ExportError("搜索信息过大，请缩小搜索范围后重试导出")
            key = secrets.token_urlsafe(24)
            with self._lock:
                self._expire()
                while self._results and (len(self._results) >= MAX_RESULTS
                        or sum(item["size"] for item in self._results.values()) + size > MAX_MEMORY):
                    self._results.popitem(last=False)
                self._results[key] = {"created": self._clock(), "keyword": keyword,
                                      "songs": tuple(songs), "size": size,
                                      "redactions": cleaner.redactions}
            for index, row in enumerate(outcome["items"]):
                row["export_id"] = str(index)
            outcome.update(export_result_id=key, export_available=True, export_message="")
        except _ExportError as error:
            outcome["export_message"] = str(error)
        except Exception:
            outcome["export_message"] = "搜索信息暂不能导出，请重新搜索后重试"
        return outcome

    def export_selected(self, payload, output_dir, *, on_progress=lambda message, value: None,
                        is_cancelled=lambda: False, open_output=None, checkpoint=None):
        # There is no direct-file fallback, including calls that bypass HTTP.
        if not callable(open_output) or not callable(checkpoint):
            raise _ExportError("导出任务缺少受控写入边界，请重新启动任务后重试")
        checkpoint()
        if (not isinstance(payload, dict) or set(payload) != {"result_id", "ids"}
                or not isinstance(payload.get("result_id"), str)
                or not 1 <= len(payload["result_id"]) <= 128):
            raise _ExportError("导出选择无效，请重新搜索并勾选歌曲")
        ids = payload["ids"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_ROWS
                or any(type(item) is not str for item in ids) or len(ids) != len(set(ids))):
            raise _ExportError("请选择有效且不重复的歌曲后导出")
        with self._lock:
            self._expire()
            snapshot = self._results.get(payload["result_id"])
            if snapshot is None:
                raise _ExportError("搜索结果已失效，请重新搜索后导出")
            known = {str(index) for index in range(len(snapshot["songs"]))}
            if any(item not in known for item in ids):
                raise _ExportError("勾选歌曲不属于当前搜索结果，请重新选择")
            chosen = [song for index, song in enumerate(snapshot["songs"]) if str(index) in ids]
            keyword, redactions = snapshot["keyword"], snapshot["redactions"]
        _check_cancel(is_cancelled)
        if not self._export_lock.acquire(blocking=False):
            raise _ExportError("已有音乐信息导出任务，请稍后重试")
        staging = None
        try:
            workspace = Path(output_dir)
            if not stat.S_ISDIR(_regular(workspace).st_mode):
                raise _ExportError("导出任务目录不可用，请重新导出")
            workspace = workspace.resolve(strict=True)
            checkpoint()
            staging = Path(tempfile.mkdtemp(prefix="music-export-", dir=workspace))
            output = _ExportOutputs(staging, open_output, checkpoint, is_cancelled)
            output.checkpoint()
            songs = [SongInfo.model_validate(json.loads(song)) for song in chosen]
            labels = list(dict.fromkeys(song.platform_name for song in songs))
            result = SearchResult(keyword=keyword, songs=songs, total_songs=len(songs),
                                  platforms_available=labels)
            _progress(on_progress, "正在生成音乐信息文件", 0.1)
            _check_cancel(is_cancelled)
            from music.exporter import export_all_formats
            outputs = export_all_formats(result, str(staging), literal_strings=True, output=output)
            output.finish()
            required = ("原始JSON", "汇总JSON", "完整JSON", "Excel", "Markdown")
            if not isinstance(outputs, dict) or any(key not in outputs for key in required):
                raise _ExportError("音乐信息文件未完整生成，请重新导出")
            for key in required:
                path = Path(outputs[key])
                if (not path.resolve(strict=True).is_relative_to(staging)
                        or not stat.S_ISREG(_regular(path).st_mode)):
                    raise _ExportError("音乐信息文件未完整生成，请重新导出")
            _check_cancel(is_cancelled)
            manifest = {"schema_version": 1, "keyword": keyword, "songs": len(songs),
                        "platforms": labels, "sanitized": bool(redactions),
                        "created_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")}
            with output.open(staging / "manifest.json") as stream:
                stream.write(json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
            files = []
            total = 0
            for path in sorted(staging.rglob("*")):
                output.checkpoint()
                state = _regular(path)
                if stat.S_ISDIR(state.st_mode):
                    continue
                if (not stat.S_ISREG(state.st_mode) or state.st_nlink != 1 or
                        path.suffix.lower() not in (".json", ".md", ".xlsx")):
                    raise _ExportError("导出产物类型不受支持，请重新导出")
                if not path.resolve(strict=True).is_relative_to(staging):
                    raise _ExportError("导出产物位置不安全，请重新导出")
                total += state.st_size
                if state.st_size > MAX_FILE_BYTES or total > MAX_OUTPUT_BYTES:
                    raise _ExportError("导出内容过大，请减少勾选歌曲后重试")
                files.append((path, state))
            if not files or len(files) > MAX_ROWS + 10:
                raise _ExportError("导出文件数量无效，请减少勾选歌曲后重试")
            archive = staging / "音乐搜索结果.zip"
            # Stored entries keep the decompressed and attachment budgets equal;
            # highly repetitive public metadata cannot form a compressed bomb.
            with output.open(archive, archive=True) as stream, \
                    zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as package:
                for index, (path, state) in enumerate(files, 1):
                    output.checkpoint()
                    # Copy in bounded chunks so a single large entry remains
                    # cancellable and all ZIP headers/directory bytes are charged.
                    info = zipfile.ZipInfo.from_file(path, path.relative_to(staging).as_posix())
                    output._path(path)
                    with path.open("rb") as source, package.open(info, "w") as entry:
                        def verify_source():
                            current = os.fstat(source.fileno())
                            if (not os.path.samestat(state, current) or current.st_nlink != 1 or
                                    current.st_size != state.st_size or current.st_mtime_ns != state.st_mtime_ns):
                                output.reject()
                        verify_source()
                        while True:
                            output.checkpoint()
                            verify_source()
                            chunk = source.read(64 * 1024)
                            if not chunk:
                                break
                            entry.write(chunk)
                        verify_source()
                    _progress(on_progress, f"已打包 {index}/{len(files)} 个文件",
                              0.55 + 0.4 * index / len(files))
                    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
                        raise _ExportError("导出包过大，请减少勾选歌曲后重试")
            _check_cancel(is_cancelled)
            output.finish()
            public = {"schema_version": 1, "count": len(songs), "formats": ["JSON", "Excel", "Markdown"],
                      "file_count": len(files), "sanitized": bool(redactions),
                      "summary": f"已导出 {len(songs)} 首歌曲的信息，可下载完整导出包"}
            _progress(on_progress, "音乐信息导出包已生成", 1.0)
            return public, archive
        except InterruptedError:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            raise
        except _ExportError:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            raise
        except Exception:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            raise _ExportError("音乐信息导出失败，请减少勾选歌曲并重试") from None
        finally:
            self._export_lock.release()


class _NativeExportOutputs(_ExportOutputs):
    """Existing byte/seek budgets with native held directory/file boundaries."""
    def __init__(self,root,checkpoint,is_cancelled):
        self.published={}
        self.receipts={}
        self._directories={Path(root)}
        self._last_scan=0.0
        self._deadline=time.monotonic()+180.0
        super().__init__(root,lambda path:_NativeExportFile(self,path),checkpoint,is_cancelled)

    def checkpoint(self):
        # Native writes retain per-write growth budgets. A Job checkpoint scans
        # all retained workspaces, so admit that expensive scan at most four
        # times per second while checking cancellation/deadline on every call.
        _check_cancel(self._is_cancelled)
        now=time.monotonic()
        if self.failed or now>=self._deadline: self.reject()
        if now-self._last_scan>=0.25:
            self._checkpoint();self._last_scan=time.monotonic()
        _check_cancel(self._is_cancelled)

    def _path(self,value):
        from toolbox.media_file_guard import valid_name
        self.checkpoint()
        path=Path(value)
        try:
            relative=path.relative_to(self.root)
            if not relative.parts or any(not valid_name(part) for part in relative.parts): self.reject()
        except (ValueError,TypeError): self.reject()
        return path

    def mkdir(self,value):
        from toolbox.native_media_directory import locked_directory
        path=self._path(value)
        relative=path.relative_to(self.root); current=self.root
        directories=set(self._directories)
        for part in relative.parts:
            current/=part; directories.add(current)
        if len(directories)>32: self.reject()
        with locked_directory(path,create=True): self.checkpoint()
        self._directories=directories


class BasicRecordExports:
    """Public bounded export capability; never search, resolve or fetch metadata."""
    def export_records(self,records,source,plan,output_dir,*,checkpoint,
                       on_progress=lambda message,value:None,is_cancelled=lambda:False):
        from contextlib import ExitStack
        from music.complete_metadata import MetadataSong,_id
        from toolbox.native_media_directory import locked_directory
        from toolbox.media_file_guard import Directory
        if not callable(checkpoint) or not callable(is_cancelled):
            raise _ExportError('基础信息导出缺少受控任务边界')
        if (type(records) is not tuple or not 1<=len(records)<=MAX_ROWS
                or type(source) is not dict or type(plan) is not dict
                or set(source)!={'batch_id','entity_id','revision','scope','source_complete','total','platform','kind','name','snapshot_kind','expires_in'}
                or set(plan)!={'batch_id','revision','offset','count','format'}
                or type(source['batch_id']) is not str or not re.fullmatch(r'v_[A-Za-z0-9_-]{32}',source['batch_id'])
                or type(source['entity_id']) is not str or not re.fullmatch(r'e_[A-Za-z0-9_-]{32}',source['entity_id'])
                or type(source['revision']) is not str or not re.fullmatch(r'[a-f0-9]{64}',source['revision'])
                or source['scope'] not in {'entity','selection'} or type(source['source_complete']) is not bool
                or source['scope']=='entity' and not source['source_complete']
                or type(source['total']) is not int or not 1<=source['total']<=10000
                or type(source['expires_in']) is not int or not 0<=source['expires_in']<=900
                or source['platform'] not in {'qq','netease','5sing'}
                or source['kind'] not in {'playlist','album','artist'}
                or source['snapshot_kind'] not in {'single_response','fixed_membership','page_totals_only'}
                or type(source['name']) is not str or len(source['name'])>1000
                or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in source['name'])
                or type(plan.get('offset')) is not int or plan['offset']<0
                or type(plan.get('count')) is not int or plan['count']!=len(records)
                or type(source.get('total')) is not int or plan['offset']+len(records)>source['total']
                or plan.get('batch_id')!=source.get('batch_id')
                or plan.get('revision')!=source.get('revision')
                or plan.get('format')!='basic_all'):
            raise _ExportError('基础信息导出范围与冻结批次不一致')
        cleaner=_Cleaner(); songs=[]; basic=[]
        names={'qq':'QQ音乐','netease':'网易云音乐','5sing':'5sing音乐'}
        for row in records:
            checkpoint(); _check_cancel(is_cancelled)
            if type(row) is not MetadataSong or row.platform not in names or row.platform!=source.get('platform'):
                raise _ExportError('基础信息导出曲目来源无效')
            _id(row.id,row.platform)
            if (type(row.duration) is not int or not 0<=row.duration<=86400
                    or any(type(value) is not str or len(value)>2048
                        or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in value)
                        for value in (row.title,row.singer,row.album,row.url,row.mode))
                    or not row.title
                    or (row.platform=='5sing' and row.mode!={'yc':'原唱','fc':'翻唱','bz':'伴奏'}[row.id.split('/')[0]])):
                raise _ExportError('基础信息导出曲目字段无效')
            record=cleaner.walk(row.public()); basic.append(record)
            songs.append(SongInfo(song_id=record['id'],song_name=record['title'],title=record['title'],
                singer=record['singer'],album_name=record['album'],duration=record['duration'],
                url=record['url'],mode=record['mode'],platform=row.platform,platform_name=names[row.platform]))
        result=SearchResult(keyword='基础信息',songs=songs,total_songs=len(songs),
            platforms_available=list(dict.fromkeys(song.platform_name for song in songs)))
        try:
            with ExitStack() as stack:
                workspace=stack.enter_context(locked_directory(Path(output_dir)))
                name='music-basic-'+secrets.token_hex(16)
                handle,_,_=stack.enter_context(workspace.native.opened(name,workspace.handle,directory=True,temp=True))
                staging=Directory(workspace.native,workspace.path/name,handle)
                output=_NativeExportOutputs(staging.path,checkpoint,is_cancelled)
                on_progress('生成本轮基础信息文件',0.1)
                from music.exporter import export_all_formats
                paths=export_all_formats(result,str(staging.path),literal_strings=True,output=output)
                output.finish()
                required=('原始JSON','汇总JSON','完整JSON','Excel','Markdown')
                if type(paths) is not dict or any(Path(paths.get(key,'')) not in output.published for key in required):
                    raise _ExportError('基础信息文件未完整生成，请重试本轮')
                manifest={'schema_version':1,'basic_fields_only':True,
                    'available_fields':['platform','id','title','singer','album','duration','url','mode'],
                    'unavailable_fields':['lyrics','cover','audio_qualities','full_platform_metadata'],
                    'source':cleaner.walk({key:source[key] for key in ('platform','kind','name','scope','source_complete','snapshot_kind','total','revision')}),
                    'range':{'start':plan['offset']+1,'end':plan['offset']+len(records),'count':len(records)},
                    'sanitized':bool(cleaner.redactions),
                    'created_at':datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')}
                for filename,data in (('manifest.json',manifest),('basic_records.json',basic)):
                    with output.open(staging.path/filename) as stream:
                        stream.write(json.dumps(data,ensure_ascii=False,allow_nan=False,indent=2).encode('utf-8'))
                files=tuple(output.published.items())
                archive=staging.path/'基础信息导出.zip'
                with output.open(archive,archive=True) as stream, zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_STORED) as package:
                    for index,(path,size) in enumerate(files,1):
                        output.checkpoint()
                        with locked_directory(path.parent) as parent, parent.file(path.name) as original:
                            import hashlib,msvcrt
                            from toolbox.recording_cover_storage import _WindowsApi
                            receipt=output.receipts.get(path)
                            if receipt is None or os.fstat(original.fileno()).st_size!=size or _WindowsApi().identity(msvcrt.get_osfhandle(original.fileno()))!=receipt.identity:
                                output.reject()
                            digest=hashlib.sha256()
                            info=zipfile.ZipInfo(path.relative_to(staging.path).as_posix())
                            with package.open(info,'w') as entry:
                                received=0
                                while True:
                                    output.checkpoint(); chunk=original.read(65536)
                                    if not chunk: break
                                    received+=len(chunk);digest.update(chunk)
                                    if received>size: output.reject()
                                    if entry.write(chunk)!=len(chunk): output.reject()
                                if received!=size or digest.digest()!=receipt.sha256: output.reject()
                        on_progress(f'已打包 {index}/{len(files)} 个文件',0.5+0.45*index/len(files))
                output.finish()
                if archive not in output.published or archive not in output.receipts: output.reject()
                checkpoint();_check_cancel(is_cancelled)
                on_progress('本轮基础信息导出包已生成',1.0)
                return {'count':len(records),'range':manifest['range'],'basic_fields_only':True,
                    'file_count':len(files),'formats':['JSON','Excel','Markdown'],
                    'sanitized':manifest['sanitized'],'summary':f'已导出第 {plan["offset"]+1}–{plan["offset"]+len(records)} 首基础信息'},archive,output.receipts[archive]
        except InterruptedError: raise
        except _ExportError: raise
        except Exception:
            checkpoint(); _check_cancel(is_cancelled)
            raise _ExportError('基础信息导出失败：受控文件未完整生成，请重试本轮') from None

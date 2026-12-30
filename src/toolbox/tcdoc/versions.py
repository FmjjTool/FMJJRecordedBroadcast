"""不可变的腾讯文档采集版本（本地只读打开，不恢复云端或覆盖当前库）。

Owner: 本模块唯一写入 ``腾讯文档数据/采集版本/<doc-key SHA256>/``。
Schema 1: 每次成功采集一个 .tcdoc ZIP，内含 manifest.json、content.json
及内容寻址的图片字节；主数据是当次本地采集内容，当前 tables/pages 库仍由原
owner 管理。版本永久保留，不自动删除；无凭据、浏览器状态、请求头或配置副本。
读取只接受文档 key 和版本 ID，不解压、不执行文件、不接受外部路径。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import uuid
import zipfile
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from . import storage_guard as guard
from .task_progress import Steps

CST = timezone(timedelta(hours=8))
SCHEMA_VERSION = 1
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_CONTENT_BYTES = 128 * 1024 * 1024
MAX_ASSET_BYTES = 32 * 1024 * 1024
# 当前主文档约 3 千余张唯一原图合计约 1.7 GiB；保留增长余量并仍受资源预留上限约束。
MAX_TOTAL_BYTES = 3 * 1024 * 1024 * 1024
MAX_ENTRIES = 10002
MAX_RECORDS = 1_000_000
MAX_IMAGE_PIXELS = 160_000_000  # 与 image_probe.MAX_SOURCE_PIXELS 一致，覆盖 15000×10000 原图
MAX_COMPRESSION_RATIO = 1000
_VERSION_RE = re.compile(r"^\d{8}T\d{12}-[0-9a-f]{32}$")
_ASSET_RE = re.compile(r"^[0-9a-f]{64}$")
_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif",
          "WEBP": "image/webp", "BMP": "image/bmp", "AVIF": "image/avif"}


class VersionError(ValueError):
    """版本缺失、损坏或不符合受控格式；错误信息不含文件路径。"""


def _check_active():
    from .browser_identity import check_active
    check_active()


def _capture_step(func):
    # 仅创建版本时惰性接入既有任务边界；历史离线读取不依赖身份。
    @wraps(func)
    def guarded(*args, **kwargs):
        from .browser_identity import browser_step
        return browser_step(func)(*args, **kwargs)
    return guarded


@contextmanager
def _closing(resource):
    failed = False
    try:
        yield resource
    except BaseException:
        failed = True
        raise
    finally:
        try:
            resource.close()
        except Exception:
            if not failed:
                _check_active()
                raise
        _check_active()


def _key(doc_key) -> str:
    value = str(doc_key or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        raise VersionError("文档标识无效")
    return value


def _version_id(value) -> str:
    value = str(value or "")
    if not _VERSION_RE.fullmatch(value):
        raise VersionError("采集版本标识无效")
    try:
        datetime.strptime(value.split("-", 1)[0], "%Y%m%dT%H%M%S%f")
    except ValueError as exc:
        raise VersionError("采集版本标识无效") from exc
    return value


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(info.st_mode) and info.st_nlink != 1) or stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024))


def _scoped(path: Path, root: Path) -> Path:
    """限定根目录，拒绝路径中任意链接 / Windows reparse point。"""
    root, path = Path(root).absolute(), Path(path).absolute()
    def resolved(value):
        # Windows 目录在并发创建前后可能分别返回普通路径和 \\?\ 长路径。
        value = str(value.resolve())
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value)
    try:
        relative = path.relative_to(root)
        resolved(path).relative_to(resolved(root))
    except (ValueError, OSError) as exc:
        raise VersionError("采集版本路径无效") from exc
    cursor = root
    if _is_link(cursor):
        raise VersionError("采集版本目录不允许链接")
    for part in relative.parts:
        cursor /= part
        if _is_link(cursor):
            raise VersionError("采集版本目录不允许链接")
    return path


def _data_root() -> Path:
    from .local_access import current_root
    local = current_root()
    if local is not None:
        return local
    from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
    return Path(get_export_dir_readonly()) / EXPORT_CATEGORIES["tcdoc"]


def _folder(doc_key: str) -> Path:
    data = _data_root()
    root = _scoped(data / "采集版本", data)
    return _scoped(root / _sha(_key(doc_key).encode("utf-8")), root)


def _target(doc_key: str, version_id: str) -> Path:
    folder = _folder(doc_key)
    return _scoped(folder / f"{_version_id(version_id)}.tcdoc", folder)


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _json_read(data: bytes):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise VersionError("采集版本含重复字段")
            result[key] = value
        return result
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                          parse_constant=lambda _value: (_ for _ in ()).throw(
                              VersionError("采集版本数值无效")))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise VersionError("采集版本内容损坏") from exc


def _database(path: Path):
    """仅在已存在库上打开读事务，所有 SELECT 共享同一个 SQLite 快照。"""
    _check_active()
    path = Path(path).absolute()
    if not path.is_file() or _is_link(path):
        raise VersionError("暂无可保存的本地采集内容")
    conn = guard.connect(path, readonly=True, timeout=10)
    try:
        _check_active()
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        _check_active()
        conn.execute("BEGIN")
        _check_active()
        return conn
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        _check_active()
        raise


@contextmanager
def _read_database(path):
    with _closing(_database(path)) as conn:
        _check_active()
        yield conn


def _records(conn, statement, parameters=()):
    _check_active()
    cursor = conn.execute(statement, parameters)
    _check_active()
    for row in cursor:
        _check_active()
        yield row
        _check_active()
    _check_active()


def _image(data: bytes, probe=None) -> str:
    from .image_probe import ImageProbeError, probe_image
    try:
        if probe is not None:
            return probe.probe(data, max_bytes=MAX_ASSET_BYTES,
                               max_pixels=MAX_IMAGE_PIXELS, check=_check_active)["mime"]
        return probe_image(data, max_bytes=MAX_ASSET_BYTES,
                           max_pixels=MAX_IMAGE_PIXELS, check=_check_active)["mime"]
    except ImageProbeError:
        raise VersionError("本地图片不可用") from None


class _Assets:
    def __init__(self, probe=None, *, batch=None, on_status=None):
        # asset_id -> (受控本地路径, 字节数, MIME, 所属受控图片根)；不驻留图片字节。
        self.files: dict[str, tuple[Path, int, str, Path]] = {}
        self.total = 0
        self.missing = 0
        self._probe = probe
        self.batch = batch
        self.on_status = on_status

    @_capture_step
    def add(self, local_path, *, source: str, status="downloaded") -> dict:
        result = {"asset_id": "", "status": "missing"}
        try:
            if status != "downloaded" or not local_path:
                raise VersionError("图片尚未下载")
            root = _data_root().absolute()
            given = Path(str(local_path))
            path = given if given.is_absolute() else root / given
            controlled = root / ("正文图片" if source == "body" else "图片")
            _scoped(controlled, root)
            path = _scoped(path, controlled)
            if (not path.is_file() or not 0 < path.stat().st_size <= MAX_ASSET_BYTES):
                raise VersionError("本地图片不可用")
            _check_active()
            with _closing(path.open("rb")) as stream:
                chunks = bytearray()
                while True:
                    _check_active()
                    chunk = stream.read(min(64 * 1024, MAX_ASSET_BYTES + 1 - len(chunks)))
                    _check_active()
                    if not chunk:
                        break
                    chunks.extend(chunk)
                    if len(chunks) > MAX_ASSET_BYTES:
                        raise VersionError("本地图片不可用")
                data = bytes(chunks)
            _check_active()
            if self.batch is None:
                asset_id = _sha(data)
                mime = _image(data, self._probe)
            else:
                from .image_probe import ImageProbeError
                try:
                    asset_id, _, mime = self.batch.inspect(
                        data, max_bytes=MAX_ASSET_BYTES, max_pixels=MAX_IMAGE_PIXELS,
                        check=_check_active)
                except ImageProbeError:
                    raise VersionError("本地图片不可用") from None
            _check_active()
            if asset_id not in self.files:
                if len(self.files) >= MAX_ENTRIES - 2:
                    raise VersionError("采集版本图片数量超出限制")
                if self.total + len(data) > MAX_TOTAL_BYTES - MAX_CONTENT_BYTES:
                    raise VersionError("采集版本图片总量超出限制")
                self.files[asset_id] = (path, len(data), mime, controlled)
                self.total += len(data)
            _check_active()
            return {"asset_id": asset_id, "status": "downloaded"}
        except (OSError, VersionError):
            _check_active()
            self.missing += 1
            return result


@_capture_step
def _write(doc: dict, source: str, sheets: list, pages: list,
           assets: _Assets, complete: bool) -> dict:
    key = _key(doc.get("key") or doc.get("doc_key"))
    stamp = datetime.now(CST)
    random_id = uuid.uuid4().hex
    version_id = stamp.strftime("%Y%m%dT%H%M%S%f") + "-" + random_id
    captured_at = stamp.strftime("%Y-%m-%d %H:%M:%S")
    meta = {"version_id": version_id, "captured_at": captured_at,
            "label": f"{captured_at} - {random_id}", "source": source,
            "complete": bool(complete), "missing_images": assets.missing,
            "sheets": len(sheets), "rows": sum(len(s.get("rows", [])) for s in sheets),
            "pages": len(pages), "images": len(assets.files),
            "name": str(doc.get("name") or key)}
    content = _json_bytes({"sheets": sheets, "pages": pages})
    if len(content) > MAX_CONTENT_BYTES:
        raise VersionError("采集版本正文或表格超出大小限制")
    files = {"content.json": {"size": len(content), "sha256": _sha(content)}}
    asset_meta = {}
    for asset_id, (_path, size, mime, _controlled) in assets.files.items():
        _check_active()
        entry = f"assets/{asset_id}"
        files[entry] = {"size": size, "sha256": asset_id}
        asset_meta[asset_id] = {"entry": entry, "mime": mime}
    manifest = _json_bytes({"schema_version": SCHEMA_VERSION, "doc_key": key,
                            "meta": meta, "files": files, "assets": asset_meta})
    _check_active()
    if len(manifest) > MAX_MANIFEST_BYTES:
        raise VersionError("采集版本索引超出大小限制")
    if len(manifest) + len(content) + assets.total > MAX_TOTAL_BYTES:
        raise VersionError("采集版本总量超出限制")
    target = _target(key, version_id)
    from .resource_guard import ResourceLimitError, reserve
    # Includes local headers, UTF-8 entry names, central directory and EOCD.
    peak = len(manifest) + len(content) + assets.total + (len(assets.files) + 2) * 1024 + 1024 * 1024
    try:
        with reserve(peak, check=_check_active):
            return _publish_package(target, manifest, content, assets, meta)
    except ResourceLimitError:
        from .http_api import _JOB_IDENTITY
        scope = _JOB_IDENTITY.get()
        if scope is not None:
            scope.stop()
        raise


def _write_asset(package, entry, path, controlled, asset_id, size):
    """流式写入一张原图并复验大小与 SHA-256，避免把全部图片常驻内存。"""
    _check_active()
    path = _scoped(path, controlled)
    if not path.is_file() or path.stat().st_size != size:
        raise VersionError("采集版本图片已变化，请重试")
    info = zipfile.ZipInfo(entry)
    info.compress_type = zipfile.ZIP_STORED
    digest = hashlib.sha256()
    written = 0
    with _closing(path.open("rb")) as stream, _closing(package.open(info, "w")) as target:
        while True:
            _check_active()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > size:
                raise VersionError("采集版本图片已变化，请重试")
            digest.update(chunk)
            target.write(chunk)
        _check_active()
    if written != size or digest.hexdigest() != asset_id:
        raise VersionError("采集版本图片已变化，请重试")


def _publish_package(target, manifest, content, assets, meta):
    target.parent.mkdir(parents=True, exist_ok=True)
    _check_active()
    _scoped(target, target.parent)
    fd, temporary = tempfile.mkstemp(prefix=".capture-", suffix=".tmp", dir=target.parent)
    failed = False
    try:
        _check_active()
        stream = os.fdopen(fd, "w+b")
        fd = None
        with _closing(stream):
            _check_active()
            # STORED 避免高度可压缩的正文被误判为 ZIP bomb，也无需解压临时目录。
            with _closing(zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED)) as package:
                _check_active()
                package.writestr("manifest.json", manifest)
                _check_active()
                package.writestr("content.json", content)
                _check_active()
                progress = Steps(assets.on_status, "写入版本图片", len(assets.files))
                for asset_id, (path, size, _mime, controlled) in assets.files.items():
                    _write_asset(package, f"assets/{asset_id}", path, controlled, asset_id, size)
                    progress.advance()
                    _check_active()
            _check_active()
            stream.flush()
            _check_active()
            os.fsync(stream.fileno())
            _check_active()
        _check_active()
        if target.exists():
            raise VersionError("采集版本标识重复，请重试")
        _check_active()
        from .http_api import _JOB_IDENTITY
        scope = _JOB_IDENTITY.get()
        with scope.effect() if scope is not None else nullcontext():
            _check_active()
            # Windows rename 在目标存在时失败；POSIX 用链接发布避免覆盖既有版本。
            if os.name == "nt":
                os.rename(temporary, target)
            else:
                os.link(temporary, target)
                _check_active()
                os.unlink(temporary)
        # 发布完成后观察到换号时保留完整版本，但不能回执成功。
        _check_active()
        return meta
    except BaseException:
        failed = True
        raise
    finally:
        cleanup_error = None
        try:
            if fd is not None:
                os.close(fd)
        except Exception as exc:
            cleanup_error = exc
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except Exception as exc:
            if cleanup_error is None:
                cleanup_error = exc
        _check_active()
        if cleanup_error is not None and not failed:
            raise cleanup_error


@contextmanager
def _probe_scope(check):
    """复用受控探测进程；并发槽位暂满时回退到逐张一次性 probe_image。"""
    from .image_probe import ImageProbeError, probe_session
    with ExitStack() as stack:
        probe = None
        try:
            probe = stack.enter_context(probe_session(check=check))
        except ImageProbeError as exc:
            if exc.reason != "busy":
                raise
        yield probe


@_capture_step
def capture_tables(doc: dict, *, path=None, complete: bool = True, on_status=None) -> dict:
    """从已提交的表格库一致性只读快照创建版本；不经 init_db、不改原库。"""
    key = _key(doc.get("key") or doc.get("doc_key"))
    sheets = []
    count = 0
    from .table_image_batch import table_batch
    with table_batch(key) as batch:
        assets = _Assets(batch=batch, on_status=on_status)
        with _read_database(Path(path or _data_root() / "tables.db")) as conn:
            from . import tables
            guard.validate_schema(conn, (tables._SCHEMA,), 3,
                                  optional_scripts=(guard.CAPTURE_SCHEMA, tables._IMAGE_SCHEMA, tables._ORDER_SCHEMA))
            names = {r[0] for r in _records(conn, "SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"sheets", "rows"} <= names:
                raise VersionError("暂无可保存的本地表格")
            total = (conn.execute("SELECT COUNT(*) FROM images WHERE doc_key=?", (key,)).fetchone()[0]
                     if "images" in names else 0)
            progress = Steps(on_status, "核对版本图片", total)
            for tab_id in tables._ordered_tab_ids(conn, key):
                item = conn.execute("SELECT * FROM sheets WHERE doc_key=? AND tab_id=?", (key, tab_id)).fetchone()
                if item is None:
                    raise VersionError("本地表格目录已变化")
                sheet = {"tab_id": item["tab_id"], "tab_name": item["tab_name"],
                         "kind": item["kind"], "columns": _json_read(str(item["cols_json"] or "[]").encode()),
                         "skipped": bool(item["skipped"]), "fetched_at": item["fetched_at"], "rows": []}
                for row in _records(conn, "SELECT record_id,row_no,data_json,updated_ts,synced_at FROM rows "
                                        "WHERE doc_key=? AND tab_id=? ORDER BY row_no,record_id", (key, item["tab_id"])):
                    count += 1
                    if count > MAX_RECORDS:
                        raise VersionError("采集版本行数超出限制")
                    sheet["rows"].append({"record_id": row["record_id"], "row_no": row["row_no"],
                                          "values": _json_read(str(row["data_json"] or "{}").encode()),
                                          "updated_ts": row["updated_ts"], "synced_at": row["synced_at"], "images": []})
                by_id = {r["record_id"]: r for r in sheet["rows"]}
                if "images" in names:
                    for image in _records(conn, "SELECT record_id,field,idx,local_path,status FROM images "
                                              "WHERE doc_key=? AND tab_id=? ORDER BY row_no,field,idx", (key, item["tab_id"])):
                        row = by_id.get(image["record_id"])
                        if row is not None:
                            row["images"].append({"field": image["field"], "index": image["idx"],
                                                  **assets.add(image["local_path"], source="tables",
                                                               status="downloaded" if image["status"] == "done" else image["status"])})
                        progress.advance()
                sheets.append(sheet)
            conn.rollback()
            _check_active()
    if not sheets:
        raise VersionError("暂无可保存的本地表格")
    return _write(doc, "tables", sheets, [], assets, complete)


@_capture_step
def capture_body(doc: dict, *, path=None, complete: bool = True) -> dict:
    """保存完整已提交正文和受控本地图片；不使用截断的 page_changes。"""
    key = _key(doc.get("key") or doc.get("doc_key"))
    pages = []
    with _probe_scope(_check_active) as probe:
        assets = _Assets(probe)
        with _read_database(Path(path or _data_root() / "pages.db")) as conn:
            from . import archive, body_preview as limits
            guard.validate_schema(conn, (archive._SCHEMA, archive._SCHEMA + guard.CAPTURE_SCHEMA,
                archive._SCHEMA_V2, archive._SCHEMA_V2 + guard.CAPTURE_SCHEMA,
                *archive._legacy_schemas()), 3, meta_version=True)
            names = {r[0] for r in _records(conn, "SELECT name FROM sqlite_master WHERE type='table'")}
            if "pages" not in names:
                raise VersionError("暂无可保存的本地正文")
            image_map = ({r["page_id"]: _json_read(str(r["images_json"] or "[]").encode())
                          for r in _records(conn, "SELECT page_id,images_json FROM page_assets WHERE doc_key=?", (key,))}
                         if "page_assets" in names else {})
            formats = (archive._format_records(conn, key, check=_check_active)
                       if 'page_formats' in names else {})
            for item in _records(conn, "SELECT page_id,title,level,page_order,content,fetched_at FROM pages "
                                     "WHERE doc_key=? ORDER BY page_order,page_id", (key,)):
                if len(pages) >= MAX_RECORDS:
                    raise VersionError("采集版本页数超出限制")
                images = []
                for image in image_map.get(item["page_id"], []):
                    _check_active()
                    if not isinstance(image, dict):
                        raise VersionError("本地正文图片清单无效")
                    images.append({"key": str(image.get("key") or ""),
                                   "name": str(image.get("name") or "图片"),
                                   "width": int(image.get("width") or 0), "height": int(image.get("height") or 0),
                                   **assets.add(image.get("path"), source="body", status=image.get("status"))})
                pages.append({"id": item["page_id"], "title": item["title"], "text": item["content"],
                              "html": formats.get(item["page_id"], ''),
                              "level": item["level"], "order": item["page_order"], "fetched_at": item["fetched_at"],
                              "images_captured": item["page_id"] in image_map, "images": images})
                limits.html_bytes(pages[-1]['html'], image_count=len(images), check=_check_active)
            conn.rollback()
            _check_active()
    return _write(doc, "body", [], pages, assets, complete)


def _package(doc_key: str, version_id: str):
    key, version_id = _key(doc_key), _version_id(version_id)
    target = _target(key, version_id)
    try:
        if not target.is_file() or target.stat().st_size > MAX_TOTAL_BYTES + 4 * 1024 * 1024:
            raise VersionError("采集版本不存在或大小超出限制")
        package = zipfile.ZipFile(target, "r")
        try:
            info = package.infolist()
            if not 2 <= len(info) <= MAX_ENTRIES:
                raise VersionError("采集版本文件数量无效")
            seen, size = set(), 0
            for item in info:
                name = item.filename
                if (name in seen or item.flag_bits & 1 or item.is_dir()
                        or stat.S_ISLNK(item.external_attr >> 16)
                        or name not in ("manifest.json", "content.json")
                        and not re.fullmatch(r"assets/[0-9a-f]{64}", name)):
                    raise VersionError("采集版本文件清单无效")
                limit = MAX_MANIFEST_BYTES if name == "manifest.json" else (
                    MAX_CONTENT_BYTES if name == "content.json" else MAX_ASSET_BYTES)
                if (item.file_size < 0 or item.file_size > limit
                        or item.file_size > max(1, item.compress_size) * MAX_COMPRESSION_RATIO
                        or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise VersionError("采集版本文件大小或压缩方式无效")
                size += item.file_size
                seen.add(name)
            if size > MAX_TOTAL_BYTES or not {"manifest.json", "content.json"} <= seen:
                raise VersionError("采集版本总量或内容无效")
            manifest = _json_read(package.read("manifest.json"))
            if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
                raise VersionError("不支持该采集版本格式")
            meta, files, assets = manifest.get("meta"), manifest.get("files"), manifest.get("assets")
            if (manifest.get("doc_key") != key or not isinstance(meta, dict)
                    or meta.get("version_id") != version_id or meta.get("source") not in ("tables", "body")
                    or not isinstance(files, dict) or set(files) != seen - {"manifest.json"}
                    or not isinstance(assets, dict)
                    or set(assets) != {n.split("/", 1)[1] for n in seen if n.startswith("assets/")}):
                raise VersionError("采集版本与文档不匹配或索引无效")
            for name, item in files.items():
                if (not isinstance(item, dict) or item.get("size") != package.getinfo(name).file_size
                        or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("sha256") or ""))):
                    raise VersionError("采集版本校验信息无效")
            for asset_id, item in assets.items():
                if (not isinstance(item, dict) or item.get("entry") != f"assets/{asset_id}"
                        or item.get("mime") not in _MIMES.values()
                        or files[item["entry"]]["sha256"] != asset_id):
                    raise VersionError("采集版本图片索引无效")
            return package, manifest
        except Exception:
            package.close()
            raise
    except (OSError, zipfile.BadZipFile, RuntimeError, KeyError) as exc:
        raise VersionError("采集版本缺失或损坏") from exc


def _checked(package, manifest, entry: str) -> bytes:
    try:
        info = manifest["files"][entry]
        with package.open(entry) as stream:
            data = stream.read(int(info["size"]) + 1)
        if len(data) != info["size"] or _sha(data) != info["sha256"]:
            raise VersionError("采集版本完整性校验失败")
        return data
    except (OSError, zipfile.BadZipFile, RuntimeError, KeyError) as exc:
        raise VersionError("采集版本完整性校验失败") from exc


def _meta(manifest: dict) -> dict:
    """仅返回显示字段，忽略不可信归档里附带的任何额外属性。"""
    meta = manifest["meta"]
    version_id = meta["version_id"]
    stamp, random_id = version_id.split("-", 1)
    captured_at = datetime.strptime(stamp, "%Y%m%dT%H%M%S%f").strftime("%Y-%m-%d %H:%M:%S")
    def number(name):
        value = meta.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_RECORDS:
            raise VersionError("采集版本统计无效")
        return value
    return {"version_id": version_id, "captured_at": captured_at,
            "label": f"{captured_at} - {random_id}", "source": meta["source"],
            "complete": meta.get("complete") is True,
            "missing_images": number("missing_images"),
            **{k: number(k) for k in ("sheets", "rows", "pages", "images")},
            "name": str(meta.get("name") or manifest["doc_key"])}


def _compatibility_read(function, *args, **kwargs):
    from .local_access import LocalAccessError
    checkpoint, caller_errors = kwargs.get("check"), []
    if callable(checkpoint):
        def preserve_checkpoint_error():
            try:
                checkpoint()
            except BaseException as exc:
                caller_errors.append(exc)
                raise
        kwargs["check"] = preserve_checkpoint_error
    try:
        return function(*args, **kwargs)
    except LocalAccessError as exc:
        if caller_errors and exc is caller_errors[-1]:
            raise
        error = VersionError(str(exc))
        error.reason = exc.reason
        raise error from None


def list_versions(doc_key: str, source=None, *, check=None,
                  timeout: float = 60.0) -> list[dict]:
    """Bounded compatibility index; archive reads belong to the local worker."""
    if source is not None and source not in ("tables", "body"):
        raise VersionError("采集版本来源无效")
    from . import version_service
    return _compatibility_read(version_service.list_versions, doc_key, source,
                                check=check, timeout=timeout)


def read_version(doc_key: str, version_id: str, *, check=None,
                 timeout: float = 60.0) -> dict:
    """Return the old DTO shape only when bounded worker pages can rebuild it."""
    from . import version_service
    return _compatibility_read(version_service.read_version, doc_key, version_id,
                                check=check, timeout=timeout)


def _validate_images(images, manifest):
    if not isinstance(images, list):
        raise VersionError("采集版本图片结构无效")
    allowed = {"asset_id", "status", "key", "name", "width", "height", "field", "index"}
    for image in images:
        if (not isinstance(image, dict) or set(image) - allowed
                or image.get("asset_id") and image["asset_id"] not in manifest["assets"]):
            raise VersionError("采集版本图片结构无效")


def read_asset(doc_key: str, version_id: str, asset_id: str, *,
               check=None, timeout: float = 60.0) -> tuple[bytes, str]:
    """Bounded encoded bytes/MIME, not pixel-certified; display uses raster."""
    from . import version_service
    return _compatibility_read(version_service.read_asset, doc_key, version_id,
                                asset_id, check=check, timeout=timeout)


# Fixed local-read owner APIs. Public compatibility readers above delegate to
# the bounded service; these private owner APIs alone read archive contents and
# require the operation established by local_access.execute().
def _local_manifest(manifest, version_id, operation):
    from . import local_access as access
    access.bounded_tree(manifest, max_nodes=100_000, max_string=access.MAX_CELL_BYTES)
    if (type(manifest) is not dict or set(manifest) != {"schema_version",
            "doc_key", "meta", "files", "assets"}
            or type(manifest["schema_version"]) is not int
            or manifest["schema_version"] != SCHEMA_VERSION):
        raise VersionError("采集版本索引格式无效")
    access.validate_meta(manifest["meta"], version_id)
    if manifest["meta"]["images"] != len(manifest["assets"]):
        raise VersionError("采集版本图片计数无效")
    # Canonical manifest bytes bind both the metadata and declared content hash.
    # A later read still verifies the actual content before returning any page.
    operation.check()
    stamp = _sha(_json_bytes(manifest))
    operation.check()
    return _meta(manifest), stamp


def _local_info(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024):
        raise VersionError("采集版本文件类型无效")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _local_content(doc_key, version_id, expected_stamp):
    from . import local_access as access
    operation = access.active_operation()
    target = _target(doc_key, version_id)
    before = _local_info(target)
    operation.check()
    package, manifest = _package(doc_key, version_id)
    try:
        meta, stamp = _local_manifest(manifest, version_id, operation)
        if expected_stamp and stamp != expected_stamp:
            raise access.LocalAccessError("changed")
        operation.check()
        content = _json_read(_checked(package, manifest, "content.json"))
        operation.check()
    finally:
        package.close()
    operation.check()
    if _local_info(target) != before:
        raise access.LocalAccessError("changed")
    access.bounded_tree(content, operation=operation, max_nodes=access.MAX_OPERATIONS,
                        max_string=MAX_CONTENT_BYTES)
    if (type(content) is not dict or set(content) != {"sheets", "pages"}
            or type(content["sheets"]) is not list or type(content["pages"]) is not list
            or len(content["sheets"]) > access.MAX_DESCRIPTORS
            or len(content["pages"]) > access.MAX_DESCRIPTORS):
        raise VersionError("采集版本内容结构或数量无效")
    if (meta["source"] == "tables" and content["pages"]
            or meta["source"] == "body" and content["sheets"]):
        raise VersionError("采集版本来源与内容不匹配")
    sheets, pages, rows, seen_tabs, seen_pages = [], [], 0, set(), set()
    for sheet in content["sheets"]:
        operation.step()
        if (type(sheet) is not dict or set(sheet) != {"tab_id", "tab_name",
                "kind", "columns", "skipped", "fetched_at", "rows"}
                or type(sheet["rows"]) is not list):
            raise VersionError("采集版本工作表结构无效")
        descriptor = {key: sheet[key] for key in ("tab_id", "tab_name",
                       "kind", "columns", "skipped", "fetched_at")}
        descriptor["total"] = len(sheet["rows"])
        access.validate_sheet(descriptor)
        if sheet["tab_id"] in seen_tabs:
            raise VersionError("采集版本工作表标识重复")
        seen_tabs.add(sheet["tab_id"])
        seen_records = set()
        for row in sheet["rows"]:
            operation.step()
            if (type(row) is not dict or set(row) != {"record_id", "row_no",
                    "values", "updated_ts", "synced_at", "images"}
                    or type(row["values"]) is not dict
                    or not access._text(row["record_id"], 256)
                    or not access._int(row["row_no"], 0, MAX_RECORDS)
                    or not access._text(row["updated_ts"], 64)
                    or not access._text(row["synced_at"], 64)):
                raise VersionError("采集版本行结构无效")
            if row["record_id"] in seen_records:
                raise VersionError("采集版本记录标识重复")
            seen_records.add(row["record_id"])
            for value in row["values"].values():
                access.validate_cell(value, operation=operation)
            _validate_images(row["images"], manifest)
            access._images(row["images"])
            rows += 1
            if rows > MAX_RECORDS:
                raise access.LocalAccessError("resources")
        sheets.append(descriptor)
    html_total = 0
    for page in content["pages"]:
        operation.step()
        fields = {"id", "title", "text", "level", "order", "fetched_at", "images_captured", "images"}
        if (type(page) is not dict or set(page) not in (fields, fields | {'html'})
                or type(page["text"]) is not str):
            raise VersionError("采集版本正文结构无效")
        from . import body_preview as limits
        try:
            html_total += limits.html_bytes(page.get('html', ''),
                image_count=len(page['images']) if type(page['images']) is list else 0,
                check=operation.step)
        except (ValueError, RuntimeError, TypeError):
            raise VersionError("采集版本正文排版无效") from None
        if html_total > limits.MAX_HTML_BYTES:
            raise access.LocalAccessError('resources')
        descriptor = {key: page[key] for key in ("id", "title", "level",
                      "order", "fetched_at", "images_captured", "images")}
        descriptor["total_chars"] = len(page["text"])
        descriptor['html'] = page.get('html', '')
        access.validate_page(descriptor)
        _validate_images(page["images"], manifest)
        if page["id"] in seen_pages:
            raise VersionError("采集版本页面标识重复")
        seen_pages.add(page["id"])
        pages.append(descriptor)
    if meta["sheets"] != len(sheets) or meta["pages"] != len(pages) or meta["rows"] != rows:
        raise VersionError("采集版本内容与计数不匹配")
    operation.check()
    return content, meta, stamp, sheets, pages


def _local_scan(doc_key, source):
    from . import local_access as access
    operation = access.active_operation()
    folder = _folder(doc_key)
    rows, evidence, invalid, count = [], [], 0, 0
    try:
        if not folder.is_dir():
            if folder.exists():
                raise VersionError("采集版本目录类型无效")
            return rows, evidence, invalid
        with os.scandir(folder) as entries:
            for entry in entries:
                operation.step()
                count += 1
                if count > access.MAX_INDEX_ENTRIES:
                    raise access.LocalAccessError("resources")
                path = _scoped(Path(entry.path), folder)
                info = _local_info(path)
                if not entry.name.endswith(".tcdoc"):
                    continue
                version_id = entry.name[:-6]
                if not access._version(version_id):
                    evidence.append((entry.name, info, "invalid-name"))
                    invalid += 1
                    continue
                try:
                    package, manifest = _package(doc_key, version_id)
                    try:
                        meta, stamp = _local_manifest(manifest, version_id, operation)
                    finally:
                        package.close()
                    operation.check()
                    if _local_info(path) != info:
                        raise access.LocalAccessError("changed")
                    evidence.append((entry.name, info, stamp))
                    if not source or source == meta["source"]:
                        rows.append(meta)
                except access.LocalAccessError as exc:
                    if exc.reason not in {"input", "protocol"}:
                        raise
                    evidence.append((entry.name, info, "invalid-package"))
                    invalid += 1
                except (VersionError, ValueError, TypeError, KeyError):
                    evidence.append((entry.name, info, "invalid-package"))
                    invalid += 1
    except FileNotFoundError:
        raise access.LocalAccessError("changed") from None
    operation.check()
    return rows, sorted(evidence), invalid


def _local_version_index(doc_key, source="", offset=0, limit=200, expected_index=""):
    from . import local_access as access
    operation = access.active_operation()
    # Validation is mandatory even for private owner calls. No path is accepted.
    access.make_request("local_version_index", {"doc_key": doc_key},
        {"source": source, "offset": offset, "limit": limit, "expected_index": expected_index})
    for _attempt in range(3):
        rows, first, invalid = _local_scan(doc_key, source)
        _later_rows, second, later_invalid = _local_scan(doc_key, source)
        if first == second and invalid == later_invalid:
            break
        operation.check()
    else:
        raise access.LocalAccessError("busy")
    stamp = _sha(_json_bytes({"doc_key": doc_key, "source": source, "entries": first}))
    if expected_index and expected_index != stamp:
        raise access.LocalAccessError("changed")
    operation.check()
    rows.sort(key=lambda item: item["version_id"], reverse=True)
    selected = rows[offset:offset + limit]
    return {"rows": selected, "index_stamp": stamp, "offset": offset, "limit": limit,
            "total": len(rows), "invalid_count": invalid,
            "next_offset": offset + len(selected) if offset + len(selected) < len(rows) else -1}


def _local_version_open(doc_key, version_id, expected_stamp=""):
    from . import local_access as access
    access.active_operation()
    access.make_request("local_version_open", {"doc_key": doc_key, "version_id": version_id},
                        {"expected_stamp": expected_stamp})
    _content, meta, stamp, sheets, pages = _local_content(doc_key, version_id, expected_stamp)
    return {"meta": meta, "package_stamp": stamp, "sheets": sheets, "pages": pages}


def _local_version_table_page(doc_key, version_id, tab_id, page=1, page_size=200,
                              sort_column="", descending=False, expected_stamp=""):
    from toolbox.table_sort_keys import sort_key, sort_records
    from . import local_access as access
    operation = access.active_operation()
    access.make_request("local_version_table_page", {"doc_key": doc_key,
        "version_id": version_id, "tab_id": tab_id}, {"page": page, "page_size": page_size,
        "sort_column": sort_column, "descending": descending, "expected_stamp": expected_stamp})
    content, meta, stamp, sheets, _pages = _local_content(doc_key, version_id, expected_stamp)
    sheet = next((item for item in content["sheets"] if item["tab_id"] == tab_id), None)
    descriptor = next((item for item in sheets if item["tab_id"] == tab_id), None)
    if sheet is None or descriptor is None:
        raise VersionError("该采集版本没有此工作表")
    rows = sheet["rows"]
    if sort_column != "":
        index = int(sort_column)
        if not 0 <= index <= len(sheet["columns"]):
            raise VersionError("排序列无效")
        column = sheet["columns"][index - 1] if index else None
        name = column.get("name") if type(column) is dict else str(column or "")
        def key(row):
            operation.step()
            return sort_key(row["values"].get(name) if index else row["row_no"])
        rows = sort_records(rows, key, ascending=not descending)
    operation.check()
    pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(page, pages)
    start = (page - 1) * page_size
    return {"meta": meta, "package_stamp": stamp, "sheet": descriptor,
            "rows": rows[start:start + page_size], "total": len(rows),
            "page": page, "pages": pages, "page_size": page_size}


def _local_version_body_chunk(doc_key, version_id, page_id, offset=0, limit=65536, expected_stamp=""):
    from . import local_access as access
    operation = access.active_operation()
    access.make_request("local_version_body_chunk", {"doc_key": doc_key,
        "version_id": version_id, "page_id": page_id},
        {"offset": offset, "limit": limit, "expected_stamp": expected_stamp})
    content, meta, stamp, _sheets, pages = _local_content(doc_key, version_id, expected_stamp)
    page = next((item for item in content["pages"] if item["id"] == page_id), None)
    descriptor = next((item for item in pages if item["id"] == page_id), None)
    if page is None or descriptor is None or offset > len(page["text"]):
        raise VersionError("正文页或片段位置无效")
    text = page["text"][offset:offset + limit]
    operation.check()
    return {"meta": meta, "package_stamp": stamp, "page": descriptor,
            "offset": offset, "next_offset": offset + len(text),
            "total_chars": len(page["text"]), "text": text,
            "complete": offset + len(text) == len(page["text"])}


def _local_version_asset_chunk(doc_key, version_id, asset_id, offset=0,
                               limit=65536, expected_stamp=""):
    """Verify an entire declared member while retaining only the selected bytes.

    This credential-free archive worker never imports an image decoder. The
    caller verifies the complete byte stream before its bounded raster worker
    handles the image format and pixels.
    """
    from . import local_access as access
    operation = access.active_operation()
    access.make_request("local_version_asset_chunk", {"doc_key": doc_key,
        "version_id": version_id, "asset_id": asset_id},
        {"offset": offset, "limit": limit, "expected_stamp": expected_stamp})
    target = _target(doc_key, version_id)
    before = _local_info(target)
    operation.check()
    package, manifest = _package(doc_key, version_id)
    try:
        meta, stamp = _local_manifest(manifest, version_id, operation)
        if stamp != expected_stamp:
            raise access.LocalAccessError("changed")
        asset = manifest["assets"].get(asset_id)
        if asset is None:
            raise VersionError("采集版本中没有该图片")
        entry = asset["entry"]
        declared = manifest["files"][entry]["size"]
        if (type(declared) is not int or not 0 < declared <= access.MAX_ASSET_BYTES
                or offset > declared):
            raise VersionError("采集版本图片大小或片段位置无效")
        digest, consumed, selected = hashlib.sha256(), 0, bytearray()
        with package.open(entry) as stream:
            while True:
                operation.step()
                chunk = stream.read(min(access.MAX_ASSET_CHUNK, declared - consumed + 1))
                operation.check()
                if not chunk:
                    break
                start = consumed
                consumed += len(chunk)
                if consumed > declared:
                    raise VersionError("采集版本图片完整性校验失败")
                operation.charge(len(chunk))
                digest.update(chunk)
                left, right = max(start, offset), min(consumed, offset + limit)
                if left < right:
                    selected.extend(chunk[left - start:right - start])
        if consumed != declared or digest.hexdigest() != asset_id:
            raise VersionError("采集版本图片完整性校验失败")
        operation.check()
    finally:
        package.close()
    operation.check()
    if _local_info(target) != before:
        raise access.LocalAccessError("changed")
    return {"meta": meta, "package_stamp": stamp, "asset_id": asset_id,
            "mime": asset["mime"], "sha256": asset_id, "total_bytes": declared,
            "offset": offset, "next_offset": offset + len(selected),
            "data_base64": base64.b64encode(selected).decode("ascii"),
            "complete": offset + len(selected) == declared}

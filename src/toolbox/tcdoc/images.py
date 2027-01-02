"""腾讯文档监控 · 智能表格图片字段增量采集。

同步表格时把类型 5（图片）字段里的 URL 登记到 tables.db 的 images 表，
再增量下载到 download/腾讯文档数据/图片/<文档>/<工作表>/<字段>/。

口径：
- 同一文档选中范围内，相同来源只请求一次，已校验的相同内容共用一份文件；
- 已落盘路径记录在 images.local_path，字段/行标题改名后继续沿用旧路径；
- 只下载腾讯文档图床（*.docs.qq.com），表格里其它外链不碰；
- 图片字段 URL 变化时才重新下载，并保留旧文件不删除。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from toolbox.utils import sanitize_filename

from . import config as cfg_mod
from . import storage_guard as guard
from . import tables as tables_mod
from . import job_runtime
from .tables import row_summary
from .table_image_batch import table_batch
from .task_progress import Reporter, Steps

CST = timezone(timedelta(hours=8))
IMAGE_TYPE = 5
WORKERS = 6
TIMEOUT = 60
MAX_BYTES = 128 * 1024 * 1024
MAX_DOWNLOAD_SECONDS = 120
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_DOC_SECONDS = 900
MAX_IMAGES_PER_DOC = 10_000
MAX_URL_LENGTH = 128 * 1024
MAX_IMAGE_PIXELS = 160_000_000  # 与 image_probe.MAX_SOURCE_PIXELS 一致，覆盖 15000×10000 原图

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0.0.0 Safari/537.36"),
    "Referer": "https://docs.qq.com/",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Encoding": "identity",
}

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".heic", ".heif"}
_CT_EXTS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
}
_URL_RE = re.compile(r"https?://[^\s<>\"'，,；;]+", re.IGNORECASE)
_TRAIL_PUNCT = ".,;，。；）)】]"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    doc_key TEXT NOT NULL,
    tab_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    field TEXT NOT NULL,
    idx INTEGER NOT NULL,
    tab_name TEXT,
    row_no INTEGER,
    summary TEXT,
    url TEXT,
    image_key TEXT,
    local_path TEXT DEFAULT '',
    file_size INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    error TEXT DEFAULT '',
    updated_at TEXT,
    PRIMARY KEY (doc_key, tab_id, record_id, field, idx));
CREATE INDEX IF NOT EXISTS idx_images_doc ON images (doc_key, tab_id, row_no);
"""


# ==================== 基础 ====================

@guard.serialized(lambda: cfg_mod.tables_db_path())
def init_db(path=None) -> Path:
    # tables owns the shared base schema; exact images-only legacy layouts are
    # accepted by its optional-schema contract, unknown layouts fail closed.
    path = tables_mod.init_db(path)
    with closing(guard.connect(path)) as conn:
        guard.initialize(conn, path, tables_mod._CURRENT_SCHEMA + _SCHEMA,
                         version=3, legacy=(tables_mod._CURRENT_SCHEMA,),
                         suffix=".pre-source-order-v3-images.bak", versioned_backup=True)
    return path


def _now() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def _emit(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except Exception as exc:  # 普通状态回调错误忽略，安全停止必须穿透。
            from . import http_api
            if isinstance(exc, (http_api.SessionStopped, job_runtime.JobCancelled)):
                raise
            pass


def _urls(text) -> list[str]:
    """图片单元格 → URL 列表（支持多图与夹杂标点，忽略非 http 链接）。"""
    out: list[str] = []
    for match in _URL_RE.findall(str(text or "")):
        url = match.strip().rstrip(_TRAIL_PUNCT)
        if url and url not in out:
            out.append(url)
    return out


def _image_source(url: str) -> tuple[str, str, str]:
    """保留图床、完整路径和可能决定图片内容的参数，不凭文件名或短摘要合并。"""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        query = parsed.query
        if parsed.path.strip("/") and re.fullmatch(r"docimg[0-9]*\.docs\.qq\.com", host):
            query = "&".join(p for p in query.split("&") if not re.fullmatch(r"[wh]=[0-9]+", p))
        return host, parsed.path, query
    except ValueError:
        return "", url, ""


def _image_key(url: str) -> str:
    return hashlib.sha256(json.dumps(_image_source(url)).encode("utf-8")).hexdigest()


def _allowed(url: str) -> bool:
    if (type(url) is not str or not url or len(url) > MAX_URL_LENGTH
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or "\\" in url or "#" in url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or parsed.port not in (None, 443)
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or parsed.netloc.lower() not in (host, host + ":443")
                or len(host) > 253 or not all(re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                    for label in host.split("."))):
            return False
    except ValueError:
        return False
    return host == "docs.qq.com" or host.endswith(".docs.qq.com")


def _ext(url: str) -> str:
    try:
        suffix = Path(urlsplit(url).path).suffix.lower()
    except ValueError:
        suffix = ""
    return suffix if suffix in _IMAGE_EXTS else ""


def _ext_from_ct(content_type: str) -> str:
    return _CT_EXTS.get((content_type or "").split(";", 1)[0].strip().lower(), "")


def _folder_name(name: str, max_len: int) -> str:
    return sanitize_filename(str(name or ""), max_len, "未命名")


def _doc_folder(doc_key: str, doc_name: str) -> str:
    name = _folder_name(doc_name, 40)
    key = str(doc_key or "")
    suffix = hashlib.md5(key.encode("utf-8")).hexdigest()[:6] if key else ""
    return f"{name}_{suffix}" if suffix else name


def _target_path(doc_name: str, rec: dict) -> Path:
    """按文档 / 工作表 / 字段归档；文件名带行摘要 + 记录 ID 便于翻找。"""
    from .revision import _history_dir
    field_dir = _history_dir("图片") / _doc_folder(rec.get("doc_key"), doc_name)
    field_dir = field_dir / _folder_name(rec.get("tab_name") or rec.get("tab_id"), 24)
    field_dir = field_dir / _folder_name(rec.get("field"), 16)
    summary = _folder_name(rec.get("summary") or f"第{rec.get('row_no') or 1}行", 24)
    rid = _folder_name(rec.get("record_id"), 16)
    idx = int(rec.get("idx") or 0) + 1
    suffix = _ext(rec.get("url") or "") or ".jpg"
    key = str(rec.get("image_key") or "")
    # 旧登记仍按原文件名补登记，新增、替换的图片使用更长的来源标识。
    key = _folder_name(key, 16 if len(key) == 64 else 8)
    return field_dir / f"{summary}_{rid}_{key}_{idx:02d}{suffix}"


def _relative(path: Path) -> str:
    from .revision import _history_dir
    try:
        return path.relative_to(_history_dir()).as_posix()
    except ValueError:
        return str(path)


def _absolute(local_path: str) -> Path:
    path = Path(local_path)
    return path if path.is_absolute() else cfg_mod.data_dir() / path


# ==================== 登记 ====================

def _prune_missing(conn, doc_key: str, tab_id: str, record_ids) -> None:
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _keep_records (record_id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _keep_records")
    conn.executemany("INSERT OR IGNORE INTO _keep_records VALUES (?)",
                     [(str(rid),) for rid in record_ids])
    conn.execute(
        "DELETE FROM images WHERE doc_key=? AND tab_id=? AND record_id NOT IN "
        "(SELECT record_id FROM _keep_records)", (doc_key, tab_id))


def _register_rows(conn, doc_key: str, sheet: dict, now: str,
                   prune: bool = False) -> int:
    tab_id = str(sheet.get("tab_id") or "")
    tab_name = str(sheet.get("tab_name") or tab_id)
    rows = sheet.get("rows") or []
    fields = [c.get("name") for c in (sheet.get("columns") or [])
              if c.get("name") and c.get("type") == IMAGE_TYPE]
    if not fields:
        if prune:
            conn.execute("DELETE FROM images WHERE doc_key=? AND tab_id=?",
                         (doc_key, tab_id))
        return 0
    if prune:
        # 行列表是完整快照时才清理已删除记录；文件保留在磁盘，方便找回
        _prune_missing(conn, doc_key, tab_id,
                       (str(row.get("record_id")) for row in rows))
    count = 0
    for row in rows:
        values = row.get("values") or {}
        record_id = str(row.get("record_id") or f"row{row.get('row_no') or 0}")
        row_no = int(row.get("row_no") or 0)
        summary = row_summary(values)
        for field in fields:
            urls = _urls(values.get(field))
            for idx, url in enumerate(urls):
                key = _image_key(url)
                old = conn.execute(
                    "SELECT url FROM images WHERE doc_key=? AND tab_id=? "
                    "AND record_id=? AND field=? AND idx=?",
                    (doc_key, tab_id, record_id, field, idx)).fetchone()
                if old is None:
                    conn.execute(
                        "INSERT INTO images (doc_key,tab_id,record_id,field,idx,tab_name,"
                        "row_no,summary,url,image_key,local_path,file_size,status,error,"
                        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,'',0,'pending','',?)",
                        (doc_key, tab_id, record_id, field, idx, tab_name, row_no,
                         summary, url, key, now))
                elif _image_source(str(old[0] or "")) != _image_source(url):
                    # 图片被替换：保留旧文件，新图重新落盘
                    conn.execute(
                        "UPDATE images SET tab_name=?, row_no=?, summary=?, url=?, "
                        "image_key=?, local_path='', file_size=0, status='pending', "
                        "error='', updated_at=? WHERE doc_key=? AND tab_id=? "
                        "AND record_id=? AND field=? AND idx=?",
                        (tab_name, row_no, summary, url, key, now, doc_key, tab_id,
                         record_id, field, idx))
                else:
                    conn.execute(
                        "UPDATE images SET tab_name=?, row_no=?, summary=?, url=?, "
                        "updated_at=? WHERE doc_key=? AND tab_id=? AND record_id=? "
                        "AND field=? AND idx=?",
                        (tab_name, row_no, summary, url, now, doc_key, tab_id,
                         record_id, field, idx))
                count += 1
            # 单元格图片变少时清掉多余登记，旧文件保留
            conn.execute(
                "DELETE FROM images WHERE doc_key=? AND tab_id=? AND record_id=? "
                "AND field=? AND idx>=?", (doc_key, tab_id, record_id, field, len(urls)))
    return count


@guard.serialized(lambda: cfg_mod.tables_db_path(), 2)
def register_sheet(doc_key: str, sheet: dict, path=None, prune: bool = False) -> int:
    """把一张工作表里的图片 URL 登记（同步流程调用，只写库不下载）。"""
    db = init_db(path)
    with closing(guard.connect(db)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        n = _register_rows(conn, str(doc_key), sheet, _now(), prune=prune)
        guard.commit(conn)
    return n


@guard.serialized(lambda: cfg_mod.tables_db_path(), 1)
def register_doc(doc_key: str, path=None, *, _check=None, _tab_ids=None) -> int:
    """从本地已同步的表格数据补登记图片（供「采集图片」按钮补采旧数据）。"""
    if _check:
        _check()
    db = init_db(path)
    total = 0
    now = _now()
    with closing(guard.connect(db)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        metas = conn.execute(
            "SELECT tab_id, tab_name, cols_json FROM sheets WHERE doc_key=? AND skipped=0",
            (str(doc_key),)).fetchall()
        for tab_id, tab_name, cols_json in metas:
            if _tab_ids is not None and tab_id not in _tab_ids:
                continue
            if _check:
                _check()
            try:
                columns = json.loads(cols_json or "[]")
            except json.JSONDecodeError:
                continue
            if not any(c.get("type") == IMAGE_TYPE for c in columns or []):
                continue
            rows = []
            for record_id, row_no, payload in conn.execute(
                    "SELECT record_id, row_no, data_json FROM rows "
                    "WHERE doc_key=? AND tab_id=?", (str(doc_key), tab_id)):
                if _check:
                    _check()
                try:
                    values = json.loads(payload or "{}")
                except json.JSONDecodeError:
                    values = {}
                rows.append({"record_id": record_id, "row_no": row_no, "values": values})
            total += _register_rows(conn, str(doc_key), {
                "tab_id": tab_id, "tab_name": tab_name,
                "columns": columns, "rows": rows}, now, prune=bool(columns))
            if _check:
                _check()
        if _check:
            _check()
        guard.commit(conn)
        if _check:
            _check()
    return total


# ==================== 下载 ====================

def _login_cookies(scope=None) -> dict:
    """从本轮固定身份派生防御副本，不在失败后降级或重新绑定身份。"""
    from . import http_api, session
    with http_api.job_identity_scope(scope) as active:
        try:
            # 与同包 _SessionClient 使用同一个不可变原票，不另存长期登录态。
            jar = dict(session.parse_cookie_string(active._identity))
        except Exception:
            active.stop(http_api.IdentityChanged)
        active.check()
        return jar


_TRANSIENT_IMAGE_STATUSES = frozenset((408, 425, 429, 500, 502, 503, 504))
_HTTP_IMAGE_FAILURE_RE = re.compile(r"图片下载失败：图床返回 HTTP [1-5][0-9]{2}\Z")
_INVALID_CACHE = "本地图片校验失败，已保留原文件"
_IMAGE_CONFLICT = "图片保存位置已有其他文件，未覆盖"
_SAFE_IMAGE_DOWNLOAD_FAILURES = frozenset((
    _INVALID_CACHE, _IMAGE_CONFLICT,
    "图片下载失败，请稍后重试",
    "图片保存失败，请稍后重试",
    "图片下载失败：图床响应不是支持的图片格式",
    "图片下载失败：图床响应长度异常",
    "图片下载失败：图床响应内容不完整",
    "图片下载失败：图床响应超过大小限制",
))


class _ImageFetchError(RuntimeError):
    """单张图片不可访问的固定原因；只记为单图失败，不停止整轮任务。"""


class _ImageBudget:
    """所有图片线程共享累计传输量和本轮截止，不因重试恢复配额。

    这里的响应字节只在图片文档级预算（MAX_TOTAL_BYTES）内累计，不再计入
    整轮通用 HTTP 的 MAX_TOTAL_RESPONSE_BYTES；超限仍停止整轮任务。
    """

    def __init__(self, scope, batch):
        self.scope = scope
        self.batch = batch
        self.publish_lock = threading.Lock()
        self.by_digest: dict[str, _CheckedImage] = {}
        self.started = time.monotonic()
        self._bytes = 0
        self._failed = False
        self._lock = threading.Lock()

    def check(self) -> None:
        self.scope.check()
        with self._lock:
            failed = self._failed
        if failed or time.monotonic() - self.started >= MAX_DOC_SECONDS:
            self.scope.stop()

    def consume(self, size: int) -> None:
        self.check()
        with self._lock:
            self._bytes += size
            exceeded = self._bytes > MAX_TOTAL_BYTES
            self._failed = self._failed or exceeded
        if exceeded:
            from . import http_api
            self.scope.stop(http_api.TrafficLimitExceeded)
        self.check()


def _safe_image_path(path: Path, scope=None) -> Path:
    """只允许图片根内普通路径；拒绝静态链接、重解析点和多硬链接。"""
    try:
        # Owned-part cleanup must still validate paths after scope cancellation.
        from toolbox.config_manager import EXPORT_CATEGORIES, get_export_dir_readonly
        path = Path(path)
        root = Path(os.path.abspath(Path(get_export_dir_readonly())
                                    / EXPORT_CATEGORIES["tcdoc"] / "图片"))
        if any(part == ".." for part in path.parts):
            raise ValueError
        path = Path(os.path.abspath(path))
        if path == root or not path.is_relative_to(root):
            raise ValueError
        for part in path.parts[1:]:
            stem = part.split(".", 1)[0].upper()
            if (":" in part or part.endswith((" ", "."))
                    or stem in {"CON", "PRN", "AUX", "NUL"}
                    or re.fullmatch(r"(?:COM|LPT)[1-9]", stem)):
                raise ValueError
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current /= part
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise ValueError
            if current == path:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError
        return path
    except (OSError, ValueError, TypeError):
        if scope is not None:
            scope.stop()
        raise RuntimeError("图片路径不可用") from None


def _remove_part(part: Path | None, owned) -> None:
    # 安全停止仍可清理本次独占暂存；不删除被替换成别的文件/链接的路径。
    if part is None or owned is None:
        return
    try:
        _safe_image_path(part)
        info = part.lstat()
        if (info.st_dev, info.st_ino) == owned:
            part.unlink()
    except (OSError, RuntimeError):
        pass


def _file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink


@dataclass(frozen=True)
class _CheckedImage:
    path: Path
    stamp: tuple
    digest: str

    def verify(self, scope):
        if _file_stamp(_safe_image_path(self.path, scope).lstat()) != self.stamp:
            scope.stop()


def _validate_file(path, check, scope, *, batch, extension=None):
    """每次按原文件大小有界读取；只有通过完整帧校验的同内容可复用。"""
    from .image_probe import ImageProbeError
    check()
    path = _safe_image_path(path, scope)
    stamp = _file_stamp(path.lstat())
    if not 0 < stamp[2] <= MAX_BYTES:
        raise ImageProbeError("size")
    with path.open("rb") as stream:
        if _file_stamp(os.fstat(stream.fileno())) != stamp:
            scope.stop()
        content = stream.read(stamp[2] + 1)
        if len(content) != stamp[2] or _file_stamp(os.fstat(stream.fileno())) != stamp:
            scope.stop()
    check()
    digest, actual, _ = batch.inspect(content, max_bytes=MAX_BYTES,
                                      max_pixels=MAX_IMAGE_PIXELS, check=check)
    expected = str(extension if extension is not None else path.suffix).lower()
    if expected == ".jpeg":
        expected = ".jpg"
    check()
    image = _CheckedImage(path, stamp, digest)
    image.verify(scope)
    if actual != expected:
        raise _ImageFetchError("图片格式校验失败")
    return image


def _cached_image(target, check, scope, *, batch, exact=False):
    """只复用原路径或同一下载目标的 JPEG 等价后缀，不扫描或覆盖其他文件。"""
    from .image_probe import ImageProbeError
    candidates = [target]
    alias = {".jpeg": ".jpg", ".jpg": ".jpeg"}.get(target.suffix.lower())
    if alias and not exact:
        candidates.append(target.with_suffix(alias))
    for candidate in candidates:
        check()
        path = _safe_image_path(candidate, scope)
        if not path.is_file():
            continue
        try:
            image = _validate_file(path, check, scope, batch=batch)
        except ImageProbeError as exc:
            if exc.reason not in {"decode", "format", "size", "dimensions", "pixels", "frames"}:
                raise
            raise _ImageFetchError(_INVALID_CACHE) from None
        except _ImageFetchError:
            raise _ImageFetchError(_INVALID_CACHE) from None
        check()
        return image
    return None


def _download(url: str, target: Path, cookies: dict | None = None,
              *, _budget) -> tuple[_CheckedImage, bool]:
    from . import http_api
    from .resource_guard import ResourceLimitError, reserve
    with http_api.job_identity_scope() as scope:
        budget = _budget
        if not isinstance(budget, _ImageBudget) or budget.scope is not scope:
            scope.stop()
        started = time.monotonic()

        def check():
            budget.check()
            if time.monotonic() - started >= MAX_DOWNLOAD_SECONDS:
                scope.stop()

        check()
        jar = _login_cookies(scope)
        if cookies is not None and (type(cookies) is not dict or cookies != jar):
            scope.stop(http_api.IdentityChanged)
        if not _allowed(url):
            scope.stop()
        target = _safe_image_path(target, scope)
        cached = _cached_image(target, check, scope, batch=budget.batch)
        if cached is not None:
            with budget.publish_lock:
                budget.by_digest.setdefault(cached.digest, cached)
            return cached, False
        headers = dict(HEADERS)
        # 子域图床仅公开请求，账户 Cookie 绝不发往 CDN；响应 Cookie 不复用。
        if urlsplit(url).hostname == "docs.qq.com" and jar:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in jar.items())
        for attempt in range(2):
            part = owned = None
            fd = None
            reservation = ExitStack()
            try:
                check()
                remaining = min(TIMEOUT, MAX_DOWNLOAD_SECONDS - (time.monotonic() - started),
                                MAX_DOC_SECONDS - (time.monotonic() - budget.started),
                                scope.remaining())
                if remaining <= 0:
                    scope.stop()
                with httpx.Client(headers=HEADERS, timeout=remaining, verify=True,
                                  trust_env=False, follow_redirects=False) as client:
                    client.cookies.clear()
                    check()
                    with ExitStack() as response_scope:
                        # Coordinate sending and response-header admission with account
                        # changes; streaming the body must not hold the account lease.
                        with scope.effect():
                            scope.reserve_request()
                            resp = response_scope.enter_context(client.stream(
                                "GET", url, headers=headers,
                                timeout=min(remaining, scope.remaining())))
                        check()
                        if resp.status_code != 200:
                            status = resp.status_code
                            # 图床（尤其无 Cookie 的公开 CDN）响应只影响这一张图；
                            # 账号身份是否失效只由 JobIdentityScope 的凭据/API 校验判定。
                            if status in _TRANSIENT_IMAGE_STATUSES and attempt == 0:
                                scope.wait(0.8)
                                check()
                                continue
                            if type(status) is int and 100 <= status <= 599:
                                raise _ImageFetchError(f"图片下载失败：图床返回 HTTP {status}")
                            raise _ImageFetchError("图片下载失败，请稍后重试")
                        ext = _ext_from_ct(resp.headers.get("content-type", ""))
                        if (not ext or resp.headers.get("content-encoding", "identity").lower()
                                not in ("", "identity")):
                            raise _ImageFetchError("图片下载失败：图床响应不是支持的图片格式")
                        length = resp.headers.get("content-length")
                        if length is not None and (not length.isascii() or not length.isdecimal()
                                or len(length) > 12 or not 0 < int(length) <= MAX_BYTES):
                            raise _ImageFetchError("图片下载失败：图床响应长度异常")
                        final = _safe_image_path(target.with_suffix(ext), scope)
                        if final.exists():
                            raise _ImageFetchError(_IMAGE_CONFLICT)
                        check()
                        reservation.enter_context(reserve(int(length) if length is not None else MAX_BYTES,
                                                          check=check))
                        with scope.effect():
                            check()
                            _safe_image_path(target, scope)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            _safe_image_path(target, scope)
                        fd, name = tempfile.mkstemp(prefix=".tcdoc-image-", suffix=".part",
                                                    dir=target.parent)
                        part = Path(name)
                        info = os.fstat(fd)
                        owned = (info.st_dev, info.st_ino)
                        done = 0
                        fh = os.fdopen(fd, "wb")
                        fd = None  # 之后由文件对象独占负责关闭。
                        with fh:
                            _safe_image_path(part, scope)
                            for chunk in resp.iter_raw():
                                check()
                                done += len(chunk)
                                # A dishonest short Content-Length must never allow a
                                # part file to outgrow the disk space reserved for it.
                                if done > MAX_BYTES or (length is not None and done > int(length)):
                                    raise _ImageFetchError("图片下载失败：图床响应超过大小限制")
                                # 图片字节只计入本文档的 _ImageBudget（512MiB），
                                # 不占用整轮通用接口的响应字节预算。
                                budget.consume(len(chunk))
                                fh.write(chunk)
                                check()
                            fh.flush()
                            os.fsync(fh.fileno())
                        check()
                        if done <= 0 or (length is not None and done != int(length)):
                            raise _ImageFetchError("图片下载失败：图床响应内容不完整")
                        _safe_image_path(part, scope)
                        current = part.lstat()
                        if (current.st_dev, current.st_ino) != owned:
                            scope.stop()
                        image = _validate_file(part, check, scope, batch=budget.batch, extension=ext)
                        if image.stamp[:2] != owned or image.stamp[2] != done:
                            scope.stop()
                        # 不同地址可能返回相同原图。查重和发布串行，网络读取仍并发。
                        with budget.publish_lock:
                            check()
                            previous = budget.by_digest.get(image.digest)
                            if previous is not None:
                                previous.verify(scope)
                                return previous, False
                            with scope.effect():
                                check()
                                image.verify(scope)
                                _safe_image_path(final, scope)
                                if os.name == "nt":
                                    os.rename(part, final)
                                else:
                                    os.link(part, final)
                                    part.unlink()
                            part = None
                            check()
                            published = _CheckedImage(final, image.stamp, image.digest)
                            published.verify(scope)
                            budget.by_digest[image.digest] = published
                            return published, True
            except http_api.SessionStopped as exc:
                scope.stop(type(exc))
            except ResourceLimitError:
                scope.stop()
            except _ImageFetchError as exc:
                check()
                raise RuntimeError(str(exc)) from None
            except FileExistsError:
                check()
                raise _ImageFetchError(_IMAGE_CONFLICT) from None
            except httpx.TransportError:
                check()
                if attempt == 0:
                    scope.wait(0.8)
                    check()
                    continue
                raise RuntimeError("图片下载失败，请稍后重试") from None
            except Exception:
                check()
                raise RuntimeError("图片保存失败，请稍后重试") from None
            finally:
                try:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            scope.stop()
                    _remove_part(part, owned)
                finally:
                    reservation.close()


def _update(conn, rec: dict, **fields) -> None:
    cols = ", ".join(f"{key}=?" for key in fields)
    conn.execute(
        f"UPDATE images SET {cols}, updated_at=? WHERE doc_key=? AND tab_id=? "
        "AND record_id=? AND field=? AND idx=?",
        (*fields.values(), _now(), rec["doc_key"], rec["tab_id"],
         rec["record_id"], rec["field"], rec["idx"]))


def download_doc(doc_key: str, doc_name: str, on_status=None, path=None,
                 limit: int = 0, tab_ids: set | None = None) -> dict:
    """下载该文档全部未落盘的图片，返回本次统计（limit 仅用于调试）。

    tab_ids：只处理这些子表的图片（自动维护按勾选范围同步）；None = 全部。
    """
    from . import http_api
    # Freeze only plain bounded inputs before any directory, lock or worker.
    if (tab_ids is not None and (type(tab_ids) not in (set, frozenset)
                                or len(tab_ids) > 1000)):
        raise job_runtime.JobRuntimeError("input")
    frozen_tabs = tab_ids.copy() if tab_ids is not None else None
    if (type(doc_key) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", doc_key) is None
            or not job_runtime._text(doc_name, 512)
            or any(0xD800 <= ord(char) <= 0xDFFF for char in doc_name)
            or type(limit) is not int or not 0 <= limit <= MAX_IMAGES_PER_DOC
            or (on_status is not None and not callable(on_status))
            or (frozen_tabs is not None and (len(frozen_tabs) > 1000
                or any(type(tab) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", tab) is None for tab in frozen_tabs)))):
        raise job_runtime.JobRuntimeError("input")
    if path is not None:
        # The legacy parameter is an assertion of the configured database,
        # never a worker-selected path or an additional storage capability.
        if type(path) not in (str, type(Path())):
            raise job_runtime.JobRuntimeError("input")
        from toolbox import config_manager
        expected = (Path(config_manager.get_export_dir_readonly())
                    / config_manager.EXPORT_CATEGORIES["tcdoc"] / "tables.db")
        if str(path) != str(expected):
            raise job_runtime.JobRuntimeError("input")
    frozen_tabs = sorted(frozen_tabs) if frozen_tabs is not None else None
    with http_api.job_identity_scope():
        result = _download_supervised(doc_key, doc_name, limit=limit,
                                      tab_ids=frozen_tabs, on_status=on_status)
        if not job_runtime.is_worker():
            check_download_result(result)
        return result


class _DownloadReceipt(dict):
    """Parent-only result bound to its original task, never sent over IPC."""

    __slots__ = ("_scope", "_snapshot", "_limit")

    def __init__(self, result, scope, limit):
        super().__init__(result)
        self["errors"] = list(result["errors"])
        self._scope = scope
        self._limit = limit
        self._snapshot = {**result, "errors": list(result["errors"])}


def check_download_result(result) -> None:
    """Recheck the original task before publishing an asynchronous result."""
    from . import http_api
    if type(result) is not _DownloadReceipt:
        raise http_api.SessionStopped("采集任务安全校验失败，已停止") from None
    result._scope.check()
    try:
        job_runtime._archive_result({"operation": "images_download", "kwargs": {
            "doc_key": result._snapshot["doc_key"], "limit": result._limit}}, dict(result))
    except job_runtime.JobRuntimeError:
        result._scope.stop()
    if dict(result) != result._snapshot:
        result._scope.stop()


def _download_receipt(result, scope, limit):
    from . import http_api
    if scope is not http_api._JOB_IDENTITY.get() or type(result) is not dict:
        scope.stop()
    receipt = _DownloadReceipt(result, scope, limit)
    check_download_result(receipt)
    return receipt


@job_runtime.supervised("images_download")
def _download_supervised(doc_key, doc_name, *, limit, tab_ids, on_status=None):
    # Supervision stays outside the durable workflow lock: the worker owns
    # lock waiting, database/HTTP/pool lifetimes, decoding and result creation.
    return _download_owned(doc_key, doc_name, on_status, limit=limit, tab_ids=tab_ids)


def _image_failure_message(exc: Exception) -> str:
    """把底层校验异常映射为固定中文原因，不泄露本地路径或任意异常文本。"""
    from .image_probe import ImageProbeError
    if isinstance(exc, ImageProbeError):
        return {
            "dimensions": "图片校验失败：尺寸或像素超出限制",
            "format": "图片校验失败：不支持的图片格式",
            "decode": "图片校验失败：文件损坏或无法解码",
            "size": "图片校验失败：文件超过大小限制",
            "pixels": "图片校验失败：累计像素超出限制",
            "frames": "图片校验失败：帧数超出限制",
            "timeout": "图片校验超时，请稍后重试",
            "busy": "图片校验繁忙，请稍后重试",
            "resources": "图片校验资源受限，请稍后重试",
            "cleanup": "图片校验进程回收失败，请稍后重试",
            "start": "图片校验进程无法启动，请稍后重试",
        }.get(getattr(exc, "reason", ""), "图片校验未通过")
    if isinstance(exc, RuntimeError) and str(exc) in ("图片格式校验失败", "图片路径不可用"):
        return str(exc)
    return "图片采集失败，请稍后重试"


def _download_failure_message(exc: Exception) -> str:
    """单图下载异常 → 固定、可校验的失败原因（不保留任意异常文本）。"""
    text = str(exc) if isinstance(exc, Exception) else ""
    if text in _SAFE_IMAGE_DOWNLOAD_FAILURES or _HTTP_IMAGE_FAILURE_RE.fullmatch(text):
        return text
    return "图片下载失败，请稍后重试"


def _failure_label(rec: dict) -> str:
    """定位失败图片：工作表/字段/行摘要#序号@图床主机（不含完整 URL 或签名）。"""
    def clean(value, limit):
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
        return text[:limit]

    tab = clean(rec.get("tab_name") or rec.get("tab_id"), 24) or "工作表"
    field = clean(rec.get("field"), 16) or "图片"
    summary = clean(rec.get("summary") or f"第{rec.get('row_no') or 1}行", 24)
    idx = int(rec.get("idx") or 0) + 1
    try:
        host = (urlsplit(str(rec.get("url") or "")).hostname or "").lower()
    except ValueError:
        host = ""
    label = f"{tab}/{field}/{summary}#{idx}"
    if host:
        label += f"@{host}"
    return label[:120]


def _failure_entry(index: int, rec: dict, message: str) -> str:
    return f"图片 {index}：{message}（{_failure_label(rec)}）"


@guard.serialized(lambda: cfg_mod.tables_db_path(), 3)
def _download_owned(doc_key, doc_name, on_status=None, path=None,
                    limit=0, tab_ids=None):
    from . import http_api
    with http_api.job_identity_scope() as scope, table_batch(doc_key) as batch:
        budget = _ImageBudget(scope, batch)
        try:
            return _download_doc(doc_key, doc_name, on_status, path, limit, tab_ids,
                                 scope, budget)
        except (http_api.SessionStopped, job_runtime.JobCancelled):
            raise
        except Exception as exc:
            budget.check()
            raise RuntimeError(_image_failure_message(exc)) from None


def _download_doc(doc_key, doc_name, on_status, path, limit, tab_ids, scope, budget):
    from . import http_api
    http_api.check_job_identity()
    with http_api.job_identity_scope(scope):
        if not isinstance(budget, _ImageBudget) or budget.scope is not scope:
            scope.stop()
    def check():
        budget.check()
        if isinstance(on_status, Reporter):
            on_status.check()

    def emit(text):
        check()
        _emit(on_status, text)
        check()

    check()
    doc_key = str(doc_key)
    db = init_db(path)
    check()
    register_doc(doc_key, db, _check=check, _tab_ids=tab_ids)
    check()
    with closing(guard.connect(db)) as conn, conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM images WHERE doc_key=? "
            "ORDER BY tab_id, row_no, field, idx LIMIT ?",
            (doc_key, MAX_IMAGES_PER_DOC + 1))]
    check()
    if len(rows) > MAX_IMAGES_PER_DOC:
        scope.stop()
    if tab_ids is not None:
        rows = [r for r in rows if r.get("tab_id") in tab_ids]
    total = len(rows)
    existing = done = failed = 0
    errors: list[str] = []
    missing = []
    by_source = {}
    pending = {}

    def fail(rec, message):
        nonlocal failed
        failed += 1
        _update(conn, rec, status="failed", error=message)
        if len(errors) < 20:
            errors.append(_failure_entry(failed, rec, message))

    def attach(rec, image):
        _update(conn, rec, status="done", local_path=_relative(image.path),
                file_size=image.stamp[2], error="")

    progress = Steps(emit, "检查本地图片", total)
    with closing(guard.connect(db)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        for rec in rows:
            check()
            if not _allowed(rec.get("url")):
                scope.stop()
            recorded = _absolute(rec["local_path"]) if rec.get("local_path") else None
            try:
                cached = None
                if recorded is not None:
                    cached = _cached_image(recorded, check, scope, batch=budget.batch, exact=True)
                if cached is None:
                    # 发布已成功但登记事务未提交时，可在下轮补登记。
                    cached = _cached_image(_target_path(doc_name, rec), check, scope,
                                           batch=budget.batch)
            except _ImageFetchError:
                if not limit or failed < limit:
                    fail(rec, _INVALID_CACHE)
            else:
                source = _image_source(rec["url"])
                if cached is None:
                    missing.append((source, rec))
                else:
                    existing += 1
                    if (rec.get("status") != "done" or rec.get("file_size") != cached.stamp[2]
                            or rec.get("error") or recorded != cached.path):
                        attach(rec, cached)
                    budget.by_digest.setdefault(cached.digest, cached)
                    first = by_source.setdefault(source, cached)
                    if first is not None and first.digest != cached.digest:
                        # 同一来源已登记过多种内容，不能任意挑一份替其它行补图。
                        by_source[source] = None
            progress.advance()
        # 完成扫描后再决定是否缺图，后面的行也能为前面的行提供已验证原件。
        for source, rec in missing:
            check()
            cached = by_source.get(source)
            if cached is not None:
                cached.verify(scope)
                attach(rec, cached)
                existing += 1
            else:
                pending.setdefault(source, []).append(rec)
        check()
        guard.commit(conn)
        check()

    if pending and (not limit or failed < limit):
        progress = Steps(emit, "下载缺失图片", len(pending))
        cookies = _login_cookies(scope)
        with closing(guard.connect(db)) as conn, conn, ThreadPoolExecutor(max_workers=WORKERS) as pool:
            guard.configure(conn)
            futures = {}

            def apply_result(future, group):
                nonlocal done, existing
                budget.check()
                try:
                    image, fresh = future.result()
                except http_api.SessionStopped:
                    raise
                except Exception as exc:
                    budget.check()
                    message = _download_failure_message(exc)
                    for rec in group:
                        if limit and failed + done >= limit:
                            break
                        budget.check()
                        fail(rec, message)
                else:
                    image.verify(scope)
                    for rec in group:
                        budget.check()
                        attach(rec, image)
                    done += int(fresh)
                    existing += len(group) - int(fresh)

            try:
                groups = iter(pending.values())
                # 每次只提交可立即执行的任务，取消后不继续补充队列。
                # 调试限额按新增及失败登记计数，逐组确认后才启动下一组。
                parallel = 1 if limit else WORKERS
                while True:
                    check()
                    while len(futures) < parallel and (not limit or failed + done < limit):
                        group = next(groups, None)
                        if not group:
                            break
                        check()
                        rec = group[0]
                        target = _safe_image_path(_target_path(doc_name, rec), scope)
                        future = pool.submit(http_api.run_with_job_identity, scope, _download,
                                             rec["url"], target, cookies, _budget=budget)
                        futures[future] = group
                    if not futures:
                        break
                    ready, _ = wait(futures, timeout=.2, return_when=FIRST_COMPLETED)
                    for future in ready:
                        apply_result(future, futures.pop(future))
                        progress.advance()
                        if progress.done % 10 == 0:
                            check()
                            guard.commit(conn)
                            check()
                check()
                guard.commit(conn)
                check()
            except job_runtime.JobCancelled:
                # 已经发出的请求正常收尾，登记已发布原图，避免下轮重复下载。
                for future in futures:
                    future.cancel()
                for future, group in futures.items():
                    if not future.cancelled():
                        apply_result(future, group)
                budget.check()
                guard.commit(conn)
                raise
            except http_api.SessionStopped as exc:
                for future in futures:
                    future.cancel()
                scope.stop(type(exc))
            except Exception:
                for future in futures:
                    future.cancel()
                scope.stop()
    emit(f"图片共 {total} 张，复用 {existing}，新增 {done}，失败 {failed}" if total else "该文档没有图片")
    return {"doc_key": doc_key, "total": total, "existing": existing,
            "downloaded": done, "failed": failed, "pending": 0, "errors": errors}


@guard.serialized(lambda: cfg_mod.tables_db_path(), 1)
def clear_doc(doc_key: str, path=None) -> int:
    """删除该文档的图片登记（已下载文件保留，便于重新添加文档后继续用）。"""
    db = init_db(path)
    with closing(guard.connect(db)) as conn, conn:
        guard.configure(conn)
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) FROM images WHERE doc_key=?",
                         (str(doc_key),)).fetchone()[0]
        conn.execute("DELETE FROM images WHERE doc_key=?", (str(doc_key),))
        guard.commit(conn)
    return int(n or 0)


def stats(doc_key: str, tab_id: str | None = None, path=None) -> dict:
    db = init_db(path)
    sql = ("SELECT COUNT(*), SUM(status='done'), SUM(status='failed') "
           "FROM images WHERE doc_key=?")
    args: list = [str(doc_key)]
    if tab_id:
        sql += " AND tab_id=?"
        args.append(str(tab_id))
    with closing(guard.connect(db)) as conn:
        total, done, failed = conn.execute(sql, args).fetchone()
    total, done, failed = int(total or 0), int(done or 0), int(failed or 0)
    return {"total": total, "done": done, "failed": failed,
            "pending": max(0, total - done - failed)}

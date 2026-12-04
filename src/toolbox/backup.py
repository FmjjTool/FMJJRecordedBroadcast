# -*- coding: utf-8 -*-
"""配置与资产备份：导出 / 导入。

配置备份（zip 单文件）：
  仅经安全策略支持的 JSON 设置、公开追踪账号列表与分组；不含登录数据和服务密钥。
  + dev 模式散落在模块旁的账号数据（music_account / tracker，打包后本就在 config/ 内）。
  排除资产库（collected.db / increment.db 归资产备份）、日志、缓存图片、SQLite 临时文件。

资产备份（zip 或文件夹）：
  config/collected.db + config/increment.db（sqlite 快照导出，导入时按主键合并）
  + 整个统一导出目录（download/，含已获取数据/媒体/弹幕/录制等全部产物）。

zip 内布局（文件夹模式同构，无压缩层）：
  backup_manifest.json        类型标记（config / assets）+ 统计
  config/<相对路径>            仅配置备份
  modules/<模块>/<文件名>      仅配置备份（dev 散落账号数据）
  data/<相对路径>              仅资产备份（导出目录全树）
  db/<库名>                    仅资产备份（sqlite 快照）
"""

import json
import contextlib
import hashlib
import io
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import zlib
import zipfile
from datetime import datetime
from pathlib import Path

from .config_manager import get_config_dir, get_export_dir

MANIFEST = "backup_manifest.json"

# config/ 目录内排除项：资产库（归资产备份）、日志、缓存图片目录、SQLite 临时/备份文件
# asset_index.db（资产管理扫描索引）是本地可再生缓存，不进备份、导入时也不合并
_CONFIG_EXCLUDE_FILES = {"collected.db", "increment.db", "rename_log.log",
                         "asset_index.db"}
_CONFIG_EXCLUDE_DIRS = {"cache"}
_CONFIG_EXCLUDE_SUFFIXES = (".db-wal", ".db-shm", ".bak")
_CONFIG_BACKUP_SUFFIXES = {".json", ".txt", ".ini", ".toml", ".yaml",
                           ".yml", ".xml", ".conf"}
_SECRET_CONFIG_FILES = {
    "cookies.json", "tcdoc_state.json", "github_auth.json",
    "webwiki_auth.json", "kugou_lite_session.json",
    "kugou_app_session.json", "kuwo_app_session.json",
    "douyin_login_state.json", "livestream_summary.json",
    "webwiki_analytics.json", "cookie.txt",
}
_CONFIG_IMPORT_MAX_ENTRIES = 1000
_CONFIG_IMPORT_MAX_FILE = 16 * 1024 * 1024
_CONFIG_IMPORT_MAX_TOTAL = 64 * 1024 * 1024
_ASSET_IMPORT_MAX_ENTRIES = 100_000
_ASSET_IMPORT_MAX_FILE = 20 * 1024 * 1024 * 1024
_ASSET_IMPORT_MAX_TOTAL = 50 * 1024 * 1024 * 1024
_IMPORT_MAX_RATIO = 250
_MANIFEST_MAX_BYTES = 1024 * 1024
_IMPORT_CHUNK_BYTES = 1024 * 1024
_CONFIG_TRANSACTION_DIR = ".backup-import-transaction"
_DB_MAX_TABLES = 64
_DB_MAX_ROWS = 5_000_000
_DB_MAX_CELL_BYTES = 16 * 1024 * 1024
_DB_TIMEOUT_SECONDS = 60

# dev 模式散落在模块旁的账号数据（frozen 时位于 config/，与目录扫描结果去重）
_MODULE_FILES = (
    ("music_account", "music_accounts.json"),
    ("music_account", "music_groups.json"),
    ("tracker", "accounts.json"),
    ("tracker", "groups.json"),
)

# 资产库清单（config/ 下，sqlite 快照导出）
_ASSET_DBS = ("collected.db", "increment.db")

# 媒体类文件 zip 时不压缩（本身已压缩，deflate 只浪费 CPU）
_STORED_SUFFIXES = {".mp4", ".flv", ".mkv", ".mov", ".avi", ".ts", ".m4v", ".wmv",
                    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
                    ".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac", ".opus",
                    ".zip", ".7z", ".rar"}
_ASSET_IMPORT_SUFFIXES = _STORED_SUFFIXES | {
    ".txt", ".json", ".jsonl", ".csv", ".tsv", ".md", ".html", ".htm",
    ".xml", ".xlsx", ".xls", ".pdf", ".ass", ".ssa", ".srt", ".vtt",
    ".lrc", ".log", ".yaml", ".yml", ".nfo", ".avif", ".heic", ".webm",
    ".m3u", ".m3u8", ".m4s", ".mpd", ".jpg_large", ".krc", ".qrc",
}

# 表名/列名白名单（导入的 sqlite 可能含任意对象名，防注入）
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_]+$")


class BackupError(Exception):
    """备份/导入失败（含校验不通过）。"""


def _cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise BackupError("已取消")


def _ts():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _fmt_size(n):
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n/1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n/1024/1024:.1f} MB"
    return f"{n/1024/1024/1024:.2f} GB"


def _module_file_path(mod: str, name: str) -> Path:
    """账号数据实际位置：源码运行=模块旁；打包后=config/。"""
    if (mod, name) not in _MODULE_FILES:
        raise BackupError("备份包含不允许导入的模块文件")
    if getattr(sys, "frozen", False):
        return get_config_dir() / name
    return Path(__file__).resolve().parent.parent / mod / name


def _safe_rel(rel_parts) -> bool:
    """zip/清单内相对路径安全检查：不允许 .. / 绝对路径 / 盘符。"""
    return bool(rel_parts) and all(
        p not in ("", ".", "..") and not p.endswith((" ", "."))
        and not any(c in p for c in ("/", "\\", ":", "\x00"))
        for p in rel_parts)


def _safe_rel_strict(rel_parts) -> bool:
    reserved = {"con", "prn", "aux", "nul",
                *(f"com{i}" for i in range(1, 10)),
                *(f"lpt{i}" for i in range(1, 10))}
    return (_safe_rel(rel_parts) and all(
        isinstance(p, str) and not any(ord(c) < 32 or c in '<>"|?*' for c in p)
        and p.split(".", 1)[0].casefold() not in reserved
        for p in rel_parts))


def _is_reparse(path: Path) -> bool:
    """Detect symbolic links and Windows reparse points without following them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(
        attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _safe_target(base: Path, rel_parts) -> Path:
    """Resolve an import target under a controlled root and reject linked components."""
    if not _safe_rel_strict(rel_parts):
        raise BackupError("备份包含不安全的文件路径")
    base = base.absolute()
    if any(_is_reparse(p) for p in (base, *base.parents)):
        raise BackupError("备份根目录包含符号链接或重解析点")
    root = base.resolve()
    target = root.joinpath(*rel_parts)
    probe = root
    for part in rel_parts:
        probe = probe / part
        if _is_reparse(probe):
            raise BackupError("备份目标包含符号链接或重解析点")
        if probe.is_file() and probe.stat().st_nlink > 1:
            raise BackupError("备份路径包含多链接文件")
        if probe.exists() and probe != target and not probe.is_dir():
            raise BackupError("备份目标路径不是目录")
    if not target.resolve(strict=False).is_relative_to(root):
        raise BackupError("备份目标路径超出允许目录")
    return target


def _secret_path(parts) -> bool:
    names = [str(p).casefold() for p in parts]
    if any(name in _SECRET_CONFIG_FILES for name in names):
        return True
    return any(
        name in {"browser", "browsers", "profile", "profiles", "cookies",
                 "sessions", "storage_state", "webengine"}
        or name.startswith(("login_", "login-"))
        for name in names[:-1])


# ==================== 配置导出 / 导入 ====================

_CONFIG_EXPORT_PATHS = {
    ("config.json",), ("music_accounts.json",), ("music_groups.json",),
    ("accounts.json",), ("groups.json",), ("proxy", "settings.json"),
}


def _export_secret_key(key):
    """Known credential fields, including legacy/camel-case spellings."""
    normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    return (any(word in normalized for word in (
        "cookie", "token", "password", "passwd", "secret", "credential",
        "authorization", "apikey", "privatekey", "accesskey", "session",
        "storagestate", "localstorage", "encrypted", "encryptionkey"))
        or normalized in {"auth", "headers", "requestheaders", "asrwhisperkey",
                          "llmkey", "providerurl", "subscriptionurl"}
        or normalized.endswith(("auth", "headers")))


def _export_secret_path(parts):
    return (_secret_path(parts) or any(
        _export_secret_key(part) or any(word in str(part).casefold() for word in (
            "profile", "snapshot", "backup", "storage_state"))
        for part in parts))


def _collect_config_entries(excluded=None) -> list:
    """Read names only; never open unknown files or credential/profile trees."""
    excluded = excluded if excluded is not None else [0]
    entries = []
    cfg = get_config_dir()
    _safe_target(cfg, (".config-export-root-check",))
    pending = [(cfg, ())]
    while pending:
        directory, relative = pending.pop()
        for p in sorted(directory.iterdir()):
            rel = relative + (p.name,)
            if rel == ("proxy",) and not _is_reparse(p) and p.is_dir():
                pending.append((p, rel))
            elif rel in _CONFIG_EXPORT_PATHS and not _export_secret_path(rel):
                entries.append((_safe_target(cfg, rel), ("config",) + rel))
            else:
                # Pruned directories count as one excluded item: no traversal
                # into profile/snapshot/provider trees just to count their files.
                excluded[0] += 1
    seen = {str(p.resolve()).casefold() for p, _ in entries}
    for mod, name in _MODULE_FILES:
        p = _module_file_path(mod, name)
        if p.exists() and str(p.resolve()).casefold() not in seen:
            entries.append((_safe_target(p.parent, (p.name,)), ("modules", mod, name)))
            seen.add(str(p.resolve()).casefold())
    if len(entries) + 1 > _CONFIG_IMPORT_MAX_ENTRIES:
        raise BackupError("配置条目数超过安全限额")
    return entries


def _export_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupError("配置 JSON 包含重复字段，未导出")
        result[key] = value
    return result


def _export_bad_number(_value):
    raise BackupError("配置 JSON 包含非有限数值，未导出")


def _export_check_text(value):
    """Reject opaque credentials; this is not a detector for arbitrary secrets."""
    from urllib.parse import parse_qsl, urlsplit

    stripped = value.strip()
    if (re.search(r"(?i)(?:bearer|basic)\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY|"
                  r"(?:api[ _-]?key|(?:access[ _-]?)?token|password|cookie|secret|authorization)[\"']?\s*[:=]", value)
            or stripped.startswith(("dpapi:", "gAAAAA", "sk-"))):
        raise BackupError("配置文本可能包含凭据，无法安全过滤，未导出")
    if stripped.startswith(("{", "[")):
        try:
            encoded = json.loads(stripped)
        except (ValueError, RecursionError):
            encoded = None
        if isinstance(encoded, (dict, list)):
            raise BackupError("配置包含不支持的序列化文本，未导出")
    for raw in re.findall(r"(?i)(?:https?|wss?|socks5h?)://[^\s<>\"']+", value):
        try:
            url = urlsplit(raw)
            if url.username is not None or url.password is not None:
                raise ValueError
            if url.fragment and not (url.fragment.startswith("/") and "?" in url.fragment):
                raise ValueError
            # Public account identifiers are supported. Other query/fragment
            # payloads may be signatures or service credentials and fail closed.
            public = {"id", "uid", "mid", "sec_uid", "uin", "bvid"}
            for query in (url.query, url.fragment.split("?", 1)[-1] if "=" in url.fragment else ""):
                if any(k.casefold() not in public for k, _ in parse_qsl(query, keep_blank_values=True)):
                    raise ValueError
        except ValueError:
            raise BackupError("配置 URL 可能包含凭据或不支持的参数，未导出") from None


def _export_sanitize(value, redacted, budget, depth=0):
    budget[0] += 1
    if depth > 64 or budget[0] > 100_000:
        raise BackupError("配置结构超过安全限额，未导出")
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _export_secret_key(key):
                redacted[0] += 1
                continue
            _export_check_text(key)
            result[key] = _export_sanitize(item, redacted, budget, depth + 1)
        return result
    if isinstance(value, list):
        return [_export_sanitize(item, redacted, budget, depth + 1) for item in value]
    if isinstance(value, str):
        _export_check_text(value)
    return value


def encode_supported_config_payload(value, rel, redacted):
    """Encode a supported decoded document without performing I/O.

    Desktop and workflows share the same schema and filtering policy.
    redacted is the caller-owned one-item legacy exclusion count.
    """
    from .config_manager import DEFAULT_CONVERT_CONFIG_DICT, DEFAULT_RENAME_CONFIG_DICT

    try:
        value = _export_sanitize(value, redacted, [0])
    except (ValueError, UnicodeError, RecursionError):
        raise BackupError("配置 JSON 损坏或结构不受支持，未导出") from None
    name = rel[-1]
    if name == "config.json":
        allowed = {"convert", "rename", "work_dir", "export_dir", "subtitle_formats"}
        if not isinstance(value, dict) or set(value) - allowed:
            raise BackupError("配置包含尚未支持的设置分区，未导出；原设置保持不变")
        for section, defaults in (("convert", DEFAULT_CONVERT_CONFIG_DICT),
                                  ("rename", DEFAULT_RENAME_CONFIG_DICT)):
            current = value.get(section, {})
            if not isinstance(current, dict) or set(current) - set(defaults):
                raise BackupError("配置包含尚未支持的设置字段，未导出；原设置保持不变")
            for key, item in current.items():
                expected = defaults[key]
                if expected is not None and type(item) is not type(expected):
                    raise BackupError("配置字段类型不受支持，未导出")
        if any(key in value and not isinstance(value[key], str)
               for key in ("work_dir", "export_dir")):
            raise BackupError("配置目录字段类型不受支持，未导出")
        formats = value.get("subtitle_formats", [])
        if not isinstance(formats, list) or any(not isinstance(item, str) for item in formats):
            raise BackupError("配置格式列表不受支持，未导出")
    elif name in {"accounts.json", "music_accounts.json"}:
        allowed = {"name", "url", "platform", "kind", "group_id", "group_ids",
                   "bilibili_mid", "douyin_sec_uid", "weibo_uid"}
        if (not isinstance(value, list) or any(not isinstance(item, dict)
                or set(item) - allowed for item in value)):
            raise BackupError("追踪账号结构不受支持，未导出")
        for item in value:
            if any(not isinstance(v, str) for k, v in item.items() if k != "group_ids"):
                raise BackupError("追踪账号字段类型不受支持，未导出")
            groups = item.get("group_ids", [])
            if not isinstance(groups, list) or any(not isinstance(v, str) for v in groups):
                raise BackupError("追踪账号分组类型不受支持，未导出")
    elif name in {"groups.json", "music_groups.json"}:
        if not isinstance(value, dict) or any(not isinstance(v, str) for v in value.values()):
            raise BackupError("追踪分组结构不受支持，未导出")
    elif rel == ("config", "proxy", "settings.json"):
        allowed = {"version", "enabled", "core_path", "core_mirror", "mixed_port",
                   "api_port", "mode", "provider_kind", "group", "updated_at"}
        if not isinstance(value, dict) or set(value) - allowed:
            raise BackupError("代理设置结构不受支持，未导出")
        for key, item in value.items():
            expected = bool if key == "enabled" else int if key in {"version", "mixed_port", "api_port"} else str
            if type(item) is not expected:
                raise BackupError("代理设置字段类型不受支持，未导出")
    else:
        raise BackupError("此配置文件尚未支持安全导出")
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def _export_payload(path, rel, redacted):
    """Parse supported stores only; never emit unreviewed raw bytes."""
    before = path.stat()
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink > 1
            or before.st_size > _CONFIG_IMPORT_MAX_FILE):
        raise BackupError("配置源不是普通单链接文件或超过安全限额")
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if (_is_reparse(path) or opened.st_nlink > 1
                or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
            raise BackupError("配置源在读取前发生变化，未导出")
        raw = source.read(_CONFIG_IMPORT_MAX_FILE + 1)
    after = path.stat()
    if (len(raw) > _CONFIG_IMPORT_MAX_FILE
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise BackupError("配置源在读取时发生变化或超过安全限额")
    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_export_json_pairs,
                           parse_constant=_export_bad_number)
    except (ValueError, UnicodeError, RecursionError):
        raise BackupError("配置 JSON 损坏或结构不受支持，未导出") from None
    return encode_supported_config_payload(value, rel, redacted)


def _export_destination(zip_path):
    path = Path(zip_path).absolute()
    if (path.suffix.casefold() != ".zip" or _secret_path((path.name,))
            or _export_secret_key(path.name) or "profile" in path.name.casefold()):
        raise BackupError("请选择普通 ZIP 文件作为配置备份目标")
    path = _safe_target(path.parent, (path.name,))
    protected = [get_config_dir().resolve()]
    protected.extend(_module_file_path(mod, name).parent.resolve() for mod, name in _MODULE_FILES)
    if any(path.is_relative_to(root) for root in protected):
        raise BackupError("配置备份不能写入配置源或账号数据目录")
    return path


def export_config(zip_path: str) -> dict:
    """Export supported non-secret settings atomically; exclusions are reported.

    excluded_files counts excluded files or pruned directory items, not the
    contents of credential trees. Unknown formats are never opened. Unknown
    structures inside a supported store reject the entire export.
    """
    temporary = None
    try:
        zp = _export_destination(zip_path)
        excluded, redacted = [0], [0]
        entries = _collect_config_entries(excluded)
        if not entries:
            raise BackupError("没有受支持的非秘密配置可导出；登录数据及未支持文件已排除")
        if sum(path.stat().st_size for path, _ in entries) > _CONFIG_IMPORT_MAX_TOTAL:
            raise BackupError("配置源总大小超过安全限额")
        payloads, total = [], 0
        for path, rel in entries:
            payload = _export_payload(path, rel, redacted)
            total += len(payload)
            if len(payload) > _CONFIG_IMPORT_MAX_FILE or total > _CONFIG_IMPORT_MAX_TOTAL:
                raise BackupError("配置总大小超过安全限额")
            payloads.append(("/".join(rel), payload))
        manifest = {
            "type": "config", "version": 1, "created": datetime.now().isoformat(),
            "generator": "FMJJRecordedBroadcast", "scope": "supported-non-secret-settings",
            "excluded_files": excluded[0], "redacted_fields": redacted[0],
            "files": [{"path": name, "bytes": len(payload),
                       "sha256": hashlib.sha256(payload).hexdigest()} for name, payload in payloads],
        }
        zp.parent.mkdir(parents=True, exist_ok=True)
        _export_destination(zp)
        with tempfile.NamedTemporaryFile(mode="w+b", prefix=".config-export-",
                                         suffix=".tmp", dir=zp.parent, delete=False) as stream:
            temporary = Path(stream.name)
            # Stored entries remain importable even for highly repetitive JSON.
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as archive:
                archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
                for name, payload in payloads:
                    archive.writestr(name, payload)
            stream.flush()
            os.fsync(stream.fileno())
        with zipfile.ZipFile(temporary, "r") as archive:
            _zip_preflight(archive, "config")
            if archive.testzip() is not None:
                raise BackupError("配置备份完整性检查失败，未发布")
        _export_destination(zp)
        os.replace(temporary, zp)
        temporary = None
        return {"files": len(payloads), "bytes": total, "size_text": _fmt_size(total),
                "excluded_files": excluded[0], "redacted_fields": redacted[0]}
    except (OSError, ValueError, zipfile.BadZipFile):
        raise BackupError("配置导出失败，未替换原备份；请检查路径、占用或配置格式") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass  # 不以清理失败覆盖安全错误；原备份未替换，残留仅为过滤后的暂存内容。


def _zip_preflight(z, kind, cancel=None):
    config = kind == "config"
    max_entries = _CONFIG_IMPORT_MAX_ENTRIES if config else _ASSET_IMPORT_MAX_ENTRIES
    max_file = _CONFIG_IMPORT_MAX_FILE if config else _ASSET_IMPORT_MAX_FILE
    max_total = _CONFIG_IMPORT_MAX_TOTAL if config else _ASSET_IMPORT_MAX_TOTAL
    infos = z.infolist()
    if len(infos) > max_entries:
        raise BackupError("备份条目数超过安全限额")
    seen, total = set(), 0
    for info in infos:
        _cancelled(cancel)
        raw = info.orig_filename
        parts = tuple(raw.rstrip("/").split("/"))
        if not _safe_rel_strict(parts) or raw != info.filename:
            raise BackupError("备份包含不安全的文件路径")
        key = "/".join(parts).casefold()
        if key in seen:
            raise BackupError("备份包含重复或大小写冲突路径")
        seen.add(key)
        mode = info.external_attr >> 16
        filetype = stat.S_IFMT(mode)
        if (filetype not in (0, stat.S_IFREG, stat.S_IFDIR)
                or info.external_attr & 0x400):
            raise BackupError("备份包含链接或特殊文件")
        if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise BackupError("备份包含不支持的加密或压缩格式")
        limit = min(max_file, _MANIFEST_MAX_BYTES) if raw == MANIFEST else max_file
        if info.file_size < 0 or info.compress_size < 0 or info.file_size > limit:
            raise BackupError("备份单文件大小超过安全限额")
        total += info.file_size
        if total > max_total:
            raise BackupError("备份展开总大小超过安全限额")
        if info.file_size > max(1, info.compress_size) * _IMPORT_MAX_RATIO:
            raise BackupError("备份压缩比超过安全限额")
        if info.is_dir() and info.file_size:
            raise BackupError("备份目录条目格式错误")
    if MANIFEST not in {i.filename for i in infos if not i.is_dir()}:
        raise BackupError("备份缺少 backup_manifest.json")
    return infos, max_file, max_total


def _copy_limited(source, dest, limit, budget, max_total, cancel=None):
    actual = 0
    while True:
        _cancelled(cancel)
        chunk = source.read(min(_IMPORT_CHUNK_BYTES, limit - actual + 1))
        if not chunk:
            break
        actual += len(chunk)
        budget[0] += len(chunk)
        if actual > limit or budget[0] > max_total:
            raise BackupError("备份实际读取大小超过安全限额")
        dest.write(chunk)
    return actual


def _read_zip_entry(z, info, dest, max_file, budget, max_total, cancel=None):
    with z.open(info) as source:
        size = _copy_limited(source, dest, min(info.file_size, max_file),
                             budget, max_total, cancel)
    if size != info.file_size:
        raise BackupError("备份文件长度与清单不一致")
    return size


def _parse_manifest(payload, kind):
    try:
        value = json.loads(payload.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        raise BackupError("备份清单格式错误") from None
    if (not isinstance(value, dict) or value.get("type") != kind
            or type(value.get("version")) is not int or value["version"] != 1):
        raise BackupError("备份类型或版本不受支持")
    return value


def _config_target(name, cfg):
    parts = tuple(name.split("/"))
    if not _safe_rel_strict(parts):
        raise BackupError("备份包含不安全的文件路径")
    if _secret_path(parts):
        raise BackupError("此备份包含受保护的登录数据，不能通过配置导入恢复")
    if parts[0] == "config" and len(parts) >= 2:
        target = _safe_target(cfg, parts[1:])
        # Windows may resolve an existing file alias to a different long name.
        rel = target.resolve(strict=False).relative_to(cfg.resolve()).parts
        if _secret_path(rel):
            raise BackupError("此备份包含受保护的登录数据，不能通过配置导入恢复")
        if (rel[0].casefold() in _CONFIG_EXCLUDE_DIRS
                or rel[-1].casefold() in _CONFIG_EXCLUDE_FILES
                or any(p.casefold().startswith(".backup-import") for p in rel)
                or Path(rel[-1]).suffix.lower() not in _CONFIG_BACKUP_SUFFIXES):
            raise BackupError("备份包含不允许导入的配置文件")
        return target
    if parts[0] == "modules" and len(parts) == 3:
        target = _module_file_path(parts[1], parts[2])
        return _safe_target(target.parent, (target.name,))
    raise BackupError("备份包含不允许导入的目录")


def _reserve_target(target, seen, ancestors):
    key = tuple(p.casefold() for p in target.resolve(strict=False).parts)
    prefixes = [key[:i] for i in range(1, len(key))]
    if key in seen or key in ancestors or any(p in seen for p in prefixes):
        raise BackupError("备份目标存在重复或文件与目录冲突")
    seen.add(key)
    ancestors.update(prefixes)


@contextlib.contextmanager
def _config_import_lock(cfg):
    path = _safe_target(cfg, (".backup-import.lock",))
    try:
        lock = path.open("a+b")
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if "lock" in locals():
            lock.close()
        raise BackupError("另一个配置导入正在执行，或无法取得导入锁") from None
    try:
        yield
    finally:
        lock.close()  # OS releases the lock even if the importing process exits.


def _digest_file(path, cancel=None):
    if not path.exists():
        return None
    if not path.is_file() or _is_reparse(path) or path.stat().st_nlink > 1:
        raise BackupError("配置目标不是普通文件")
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(_IMPORT_CHUNK_BYTES), b""):
            _cancelled(cancel)
            size += len(chunk)
            if size > _CONFIG_IMPORT_MAX_FILE:
                raise BackupError("配置文件实际大小超过安全限额")
            h.update(chunk)
    return h.hexdigest()


def _atomic_install(source, target):
    """Stage on the destination volume, flush, then atomically replace one file."""
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".backup-import-", dir=target.parent,
                                         delete=False) as dest:
            temp = Path(dest.name)
            with source.open("rb") as src:
                shutil.copyfileobj(src, dest, _IMPORT_CHUNK_BYTES)
            dest.flush()
            os.fsync(dest.fileno())
        shutil.copystat(source, temp)
        os.replace(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _write_journal(txn, journal):
    pending = txn / "journal.pending"
    payload = json.dumps(journal, ensure_ascii=False).encode("utf-8")
    if len(payload) > _MANIFEST_MAX_BYTES:
        raise BackupError("配置恢复日志超过安全限额")
    with pending.open("wb") as dest:
        dest.write(payload)
        dest.flush()
        os.fsync(dest.fileno())
    os.replace(pending, txn / "journal.json")


def _rollback_config(txn, journal, cfg):
    for index, entry in reversed(list(enumerate(journal["entries"]))):
        target = _config_target(entry["name"], cfg)
        current = _digest_file(target)
        if current == entry["old_hash"]:
            continue
        if current != entry["new_hash"]:
            raise BackupError("配置目标已被其他操作修改，停止自动恢复")
        if entry["old_hash"] is None:
            target.unlink()
        else:
            saved = _safe_target(txn, ("old", str(index)))
            if _digest_file(saved) != entry["old_hash"]:
                raise BackupError("配置恢复副本校验失败")
            _atomic_install(saved, target)


def _recover_config(txn, cfg):
    if not txn.exists():
        return
    if _is_reparse(txn):
        raise BackupError("配置恢复目录不是普通目录")
    try:
        journal_path = _safe_target(txn, ("journal.json",))
        if journal_path.stat().st_size > _MANIFEST_MAX_BYTES:
            raise ValueError()
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        if (not isinstance(journal, dict) or type(journal.get("version")) is not int
                or journal["version"] != 1
                or journal.get("state") not in {"prepared", "committing", "committed"}
                or not isinstance(journal.get("entries"), list)
                or len(journal["entries"]) > _CONFIG_IMPORT_MAX_ENTRIES):
            raise ValueError()
        targets, ancestors = set(), set()
        for entry in journal["entries"]:
            if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                    or not isinstance(entry.get("new_hash"), str)
                    or re.fullmatch(r"[0-9a-f]{64}", entry["new_hash"]) is None
                    or "old_hash" not in entry
                    or (entry["old_hash"] is not None and (
                        not isinstance(entry["old_hash"], str)
                        or re.fullmatch(r"[0-9a-f]{64}", entry["old_hash"]) is None))):
                raise ValueError()
            _reserve_target(_config_target(entry["name"], cfg), targets, ancestors)
        if journal["state"] == "committing":
            _rollback_config(txn, journal, cfg)
        shutil.rmtree(txn)
    except Exception:
        raise BackupError("上次配置导入恢复未完成；已保留恢复目录，请先处理后再导入") from None


def import_config(zip_path: str, cancel=None) -> dict:
    """Validate and stage the complete backup before a recoverable, atomic-per-file commit."""
    cfg = get_config_dir().absolute()
    txn = _safe_target(cfg, (_CONFIG_TRANSACTION_DIR,))
    try:
        with _config_import_lock(cfg):
            _recover_config(txn, cfg)
            # Read/CRC/parse failures must happen before taking any original-file snapshot.
            with zipfile.ZipFile(zip_path) as z, tempfile.TemporaryDirectory() as td:
                infos, max_file, max_total = _zip_preflight(z, "config", cancel)
                budget = [0]
                manifest = next(i for i in infos if i.filename == MANIFEST)
                buf = io.BytesIO()
                _read_zip_entry(z, manifest, buf, _MANIFEST_MAX_BYTES, budget, max_total, cancel)
                _parse_manifest(buf.getvalue(), "config")
                entries, targets, ancestors = [], set(), set()
                for info in infos:
                    if info.is_dir() or info.filename == MANIFEST:
                        continue
                    target = _config_target(info.filename, cfg)
                    _reserve_target(target, targets, ancestors)
                    stage = Path(td) / str(len(entries))
                    with stage.open("wb") as dest:
                        _read_zip_entry(z, info, dest, max_file, budget, max_total, cancel)
                    if target.suffix.lower() == ".json":
                        try:
                            parsed = json.loads(stage.read_text(encoding="utf-8-sig"))
                            if not isinstance(parsed, (dict, list)):
                                raise ValueError()
                        except (ValueError, UnicodeError, RecursionError):
                            raise BackupError("备份中的 JSON 配置格式错误") from None
                    entries.append((info.filename, target, stage))
                if not entries:
                    raise BackupError("备份包内没有可导入的配置文件")
                _cancelled(cancel)
                txn.mkdir()
                (txn / "old").mkdir()
                (txn / "new").mkdir()
                journal = {"version": 1, "state": "prepared", "entries": []}
                old_budget = [0]
                try:
                    for index, (name, target, stage) in enumerate(entries):
                        _cancelled(cancel)
                        _config_target(name, cfg)
                        if target.exists() and target.stat().st_size > max_file:
                            raise BackupError("原配置超过恢复限额，拒绝覆盖")
                        old_hash = _digest_file(target, cancel)
                        if old_hash is not None:
                            saved = txn / "old" / str(index)
                            with target.open("rb") as source, saved.open("wb") as dest:
                                _copy_limited(source, dest, max_file, old_budget, max_total, cancel)
                                dest.flush()
                                os.fsync(dest.fileno())
                            shutil.copystat(target, saved)
                            if _digest_file(txn / "old" / str(index)) != old_hash:
                                raise BackupError("原配置在备份时发生变化")
                        shutil.copy2(stage, txn / "new" / str(index))
                        journal["entries"].append({"name": name, "old_hash": old_hash,
                                                   "new_hash": _digest_file(stage)})
                    _write_journal(txn, journal)
                    _cancelled(cancel)
                    journal["state"] = "committing"
                    _write_journal(txn, journal)
                    for index, entry in enumerate(journal["entries"]):
                        _cancelled(cancel)
                        target = _config_target(entry["name"], cfg)
                        if _digest_file(target) != entry["old_hash"]:
                            raise BackupError("原配置已被其他操作修改，拒绝覆盖")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        _config_target(entry["name"], cfg)
                        _atomic_install(txn / "new" / str(index), target)
                    journal["state"] = "committed"
                    _write_journal(txn, journal)
                except BaseException as exc:
                    try:
                        if journal["state"] != "prepared":
                            _rollback_config(txn, journal, cfg)
                        shutil.rmtree(txn)
                    except Exception:
                        raise BackupError("配置导入失败且恢复未完成；已保留恢复目录，请勿继续覆盖") from None
                    if isinstance(exc, BackupError):
                        raise
                    raise BackupError("配置导入失败，原配置已保留") from None
                try:
                    shutil.rmtree(txn)
                except OSError:
                    # A committed journal is safe to clean at the next locked import.
                    pass
                return {"files": len(entries)}
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error, EOFError):
        raise BackupError("无法读取或校验配置备份，未完成导入") from None


# ==================== 资产导出 / 导入 ====================

def _snapshot_db(db_path: Path, tmp_path: Path):
    """sqlite 一致性快照（backup API，WAL 下也一致）。"""
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(tmp_path)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()


def _trusted_db_ddl(db_name, table):
    if db_name == "collected.db" and table == "videos":
        from .collected_store import _CREATE_TABLE
        return _CREATE_TABLE
    if (db_name == "increment.db" and _SAFE_NAME.fullmatch(table)
            and not table.startswith(("_", "sqlite_")) and len(table) <= 64):
        from .increment_db import COLUMNS
        cols = ", ".join(f'"{name}" {ctype}' for name, ctype in COLUMNS)
        return f'CREATE TABLE IF NOT EXISTS "{table}" ({cols})'
    raise BackupError("资产数据库包含不支持的表")


def _harden_db(conn, cancel):
    conn.enable_load_extension(False)
    conn.execute("PRAGMA trusted_schema=OFF")
    if conn.execute("PRAGMA trusted_schema").fetchone() != (0,):
        raise BackupError("当前 SQLite 缺少安全 schema 支持")
    if not hasattr(conn, "setlimit"):
        raise BackupError("当前 SQLite 缺少导入资源限制支持")
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _DB_MAX_CELL_BYTES)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 1024 * 1024)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 128)
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    deadline = time.monotonic() + _DB_TIMEOUT_SECONDS
    conn.set_progress_handler(lambda: int(
        (cancel is not None and cancel.is_set()) or time.monotonic() > deadline), 1000)


def _normalize_ddl(sql):
    return re.sub(r'[\s"\[\]]', '', sql or '').replace(chr(96), '').casefold().replace("ifnotexists", "")


def _verify_db_table(conn, db_name, table):
    ddl = _trusted_db_ddl(db_name, table)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                       (table,)).fetchone()
    if not sql:
        return None
    actual = conn.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
    with contextlib.closing(sqlite3.connect(":memory:")) as reference:
        reference.execute(ddl)
        expected = reference.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
    old_ddl = None
    if db_name == "increment.db":
        from .increment_db import COLUMNS
        old_cols = ", ".join(f'"{n}" {t}' for n, t in COLUMNS if n != "content_key")
        old_ddl = f'CREATE TABLE "{table}" ({old_cols})'
    same_shape = [tuple(r[1:]) for r in actual] == [tuple(r[1:]) for r in expected]
    old_shape = (old_ddl is not None and [tuple(r[1:]) for r in actual]
                 == [tuple(r[1:]) for r in expected if r[1] != "content_key"])
    allowed_sql = {_normalize_ddl(ddl)}
    if old_ddl:
        allowed_sql.add(_normalize_ddl(old_ddl))
    if (not (same_shape or old_shape) or _normalize_ddl(sql[0]) not in allowed_sql
            or any(row[3] != "pk" for row in conn.execute(f'PRAGMA index_list("{table}")'))):
        raise BackupError("资产数据库结构不匹配，拒绝外部 schema、约束或未知列")
    return [row[1] for row in actual]


def _import_db_tables(conn, db_name):
    objects = conn.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
    if len(objects) > _DB_MAX_TABLES * 4:
        raise BackupError("资产数据库对象数超过限额")
    tables = []
    for kind, name, sql in objects:
        if name.startswith("sqlite_"):
            continue
        if kind != "table" or "virtual" in (sql or "").casefold():
            raise BackupError("资产数据库包含不允许的视图、索引、触发器或虚拟表")
        if db_name == "increment.db" and name in {"_meta", "_content_keys"}:
            continue
        cols = _verify_db_table(conn, db_name, name)
        tables.append((name, cols))
    if len(tables) > _DB_MAX_TABLES:
        raise BackupError("资产数据库表数超过限额")
    return tables


def _open_import_db(imported, cancel):
    if not imported.is_file() or imported.stat().st_size == 0:
        raise BackupError("资产数据库为空或损坏")
    conn = sqlite3.connect(imported.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        _harden_db(conn, cancel)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except BaseException:
        conn.close()
        raise


def _db_batches(cursor, cancel):
    """Bound both row count and materialized values in an import batch."""
    batch, size = [], 0
    for row in cursor:
        _cancelled(cancel)
        row_size = sum(len(v) * 4 if isinstance(v, str) else
                       len(v) if isinstance(v, bytes) else 8 for v in row)
        if batch and (len(batch) >= 256 or size + row_size > _DB_MAX_CELL_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(row)
        size += row_size
    if batch:
        yield batch


def _validate_import_db(imported, db_name, cancel=None):
    with contextlib.closing(_open_import_db(imported, cancel)) as source:
        rows = 0
        for table, columns in _import_db_tables(source, db_name):
            cursor = source.execute(f'SELECT * FROM "{table}" NOT INDEXED')
            for batch in _db_batches(cursor, cancel):
                rows += len(batch)
                if rows > _DB_MAX_ROWS:
                    raise BackupError("资产数据库行数超过限额")
                key_pos = columns.index("dedup_key")
                if any(not isinstance(row[key_pos], str) or not row[key_pos] for row in batch):
                    raise BackupError("资产数据库去重键格式错误")


def _merge_db(target: Path, imported: Path, cancel=None) -> int:
    """Read external row values only; schema and dedup constraints are always local."""
    db_name = target.name
    if db_name not in _ASSET_DBS:
        raise BackupError("不允许导入该数据库")
    inserted, temporary = 0, None
    with contextlib.closing(_open_import_db(imported, cancel)) as source:
        tables = _import_db_tables(source, db_name)
        _cancelled(cancel)
        target = _safe_target(target.parent, (db_name,))
        if target.exists() and not target.is_file():
            raise BackupError("资产目标数据库不是普通文件")
        for suffix in ("-wal", "-shm", "-journal"):
            _safe_target(target.parent, (db_name + suffix,))
        target.parent.mkdir(parents=True, exist_ok=True)
        actual_target = target
        if not target.exists():
            with tempfile.NamedTemporaryFile(prefix=".backup-db-", dir=target.parent,
                                             delete=False) as temp:
                temporary = Path(temp.name)
            actual_target = temporary
        dst = None
        try:
            dst = sqlite3.connect(actual_target, timeout=5)
            _harden_db(dst, cancel)
            _import_db_tables(dst, db_name)
            dst.execute("BEGIN IMMEDIATE")
            rows = 0
            for table, columns in tables:
                _cancelled(cancel)
                have = _verify_db_table(dst, db_name, table)
                if have is None:
                    dst.execute(_trusted_db_ddl(db_name, table))
                elif db_name == "increment.db" and "content_key" not in have:
                    dst.execute(f'ALTER TABLE "{table}" ADD COLUMN "content_key" TEXT')
                names = ",".join(f'"{c}"' for c in columns)
                query = (f'INSERT INTO "{table}" ({names}) VALUES '
                         f'({",".join("?" for _ in columns)}) '
                         'ON CONFLICT(dedup_key) DO NOTHING')
                cursor = source.execute(f'SELECT {names} FROM "{table}" NOT INDEXED')
                for batch in _db_batches(cursor, cancel):
                    rows += len(batch)
                    if rows > _DB_MAX_ROWS:
                        raise BackupError("资产数据库行数超过限额")
                    key_pos = columns.index("dedup_key")
                    if any(not isinstance(row[key_pos], str) or not row[key_pos] for row in batch):
                        raise BackupError("资产数据库去重键格式错误")
                    before = dst.total_changes
                    dst.executemany(query, batch)
                    inserted += dst.total_changes - before
            dst.commit()
            dst.close()
            dst = None
            if temporary is not None and not _publish_asset(temporary, target):
                raise BackupError("资产目标数据库已被其他操作创建，请重试")
        except BaseException:
            if dst is not None:
                dst.rollback()
            raise
        finally:
            if dst is not None:
                dst.close()
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return inserted


def _collect_asset_files() -> list:
    """[(绝对路径, 相对导出根路径)]：统一导出目录全树。"""
    root = get_export_dir()
    files = []
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                files.append((p, p.relative_to(root)))
    return files


def export_assets(dest: str, mode: str = "zip",
                  on_progress=None, cancel=None) -> dict:
    """导出所有资产。

    mode="zip"：dest = zip 保存路径（已含 .zip）；
    mode="folder"：dest = 目标父目录，内部自动创建「资产备份_时间戳/」子目录。
    返回 {files, bytes, size_text, path, cancelled?}。
    """
    files = _collect_asset_files()
    cfg = get_config_dir()
    dbs = [cfg / n for n in _ASSET_DBS if (cfg / n).exists()]
    if not files and not dbs:
        raise BackupError("没有可备份的资产（导出目录与数据库均为空）")

    total = len(files) + len(dbs)
    done = 0
    total_bytes = sum(p.stat().st_size for p, _ in files)

    if mode == "folder":
        out_root = Path(dest) / f"资产备份_{_ts()}"
        out_root.mkdir(parents=True, exist_ok=True)
        data_dir = out_root / "data"
        db_dir = out_root / "db"
        try:
            for i, (p, rel) in enumerate(files):
                _cancelled(cancel)
                target = data_dir.joinpath(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                done += 1
                if on_progress:
                    on_progress(done, total, str(rel))
            db_dir.mkdir(parents=True, exist_ok=True)
            for dbp in dbs:
                _cancelled(cancel)
                _snapshot_db(dbp, db_dir / dbp.name)
                done += 1
                if on_progress:
                    on_progress(done, total, dbp.name)
            (out_root / MANIFEST).write_text(json.dumps({
                "type": "assets", "version": 1, "created": datetime.now().isoformat(),
                "generator": "FMJJRecordedBroadcast",
                "export_root": str(get_export_dir()),
                "files": len(files), "bytes": total_bytes,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except BackupError:
            shutil.rmtree(out_root, ignore_errors=True)
            return {"cancelled": True, "files": done, "path": ""}
        return {"files": done, "bytes": total_bytes,
                "size_text": _fmt_size(total_bytes), "path": str(out_root)}

    # zip 模式
    zp = Path(dest)
    zp.parent.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr(MANIFEST, json.dumps({
                "type": "assets", "version": 1, "created": datetime.now().isoformat(),
                "generator": "FMJJRecordedBroadcast",
                "export_root": str(get_export_dir()),
                "files": len(files), "bytes": total_bytes,
            }, ensure_ascii=False, indent=2))
            for p, rel in files:
                _cancelled(cancel)
                arc = "data/" + rel.as_posix()
                ctype = (zipfile.ZIP_STORED if p.suffix.lower() in _STORED_SUFFIXES
                         else zipfile.ZIP_DEFLATED)
                z.write(p, arc, compress_type=ctype)
                done += 1
                if on_progress:
                    on_progress(done, total, str(rel))
            with tempfile.TemporaryDirectory() as td:
                for dbp in dbs:
                    _cancelled(cancel)
                    tmp = Path(td) / dbp.name
                    _snapshot_db(dbp, tmp)
                    z.write(tmp, f"db/{dbp.name}", compress_type=zipfile.ZIP_DEFLATED)
                    done += 1
                    if on_progress:
                        on_progress(done, total, dbp.name)
    except BackupError:
        zp.unlink(missing_ok=True)
        return {"cancelled": True, "files": done, "path": ""}
    return {"files": done, "bytes": total_bytes,
            "size_text": _fmt_size(total_bytes), "path": str(zp)}


def import_assets(src: str, on_progress=None, cancel=None) -> dict:
    """导入资产备份（zip 包或备份文件夹，自动识别）。

    文件合并（已存在跳过），数据库按去重键合并（INSERT OR IGNORE）。
    返回 {files_copied, files_skipped, db_rows}。
    """
    src_path = Path(src)
    if src_path.suffix.lower() == ".zip" and src_path.is_file():
        return _import_assets_zip(src_path, on_progress, cancel)
    if src_path.is_dir() and (src_path / MANIFEST).is_file():
        return _import_assets_dir(src_path, on_progress, cancel)
    raise BackupError("请选择资产备份 zip 包或备份文件夹（内含 backup_manifest.json）")


def _check_assets_manifest(manifest) -> None:
    if (not isinstance(manifest, dict) or manifest.get("type") != "assets"
            or type(manifest.get("version")) is not int or manifest["version"] != 1):
        raise BackupError("备份类型或版本不受支持")


def _asset_target(name, export_root, cfg):
    parts = tuple(name.split("/"))
    if not _safe_rel_strict(parts):
        raise BackupError("备份包含不安全的文件路径")
    if parts[0] == "data" and len(parts) >= 2:
        if Path(parts[-1]).suffix.lower() not in _ASSET_IMPORT_SUFFIXES:
            raise BackupError("资产备份包含不支持的文件类型")
        return _safe_target(export_root, parts[1:]), False
    if parts[0] == "db" and len(parts) == 2 and parts[1] in _ASSET_DBS:
        return _safe_target(cfg, (parts[1],)), True
    raise BackupError("资产备份包含不允许的目录或数据库")


def _publish_asset(stage, target):
    """Publish a fully read file without ever replacing an existing user file."""
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".backup-asset-", dir=target.parent,
                                         delete=False) as dest:
            temp = Path(dest.name)
            with stage.open("rb") as source:
                shutil.copyfileobj(source, dest, _IMPORT_CHUNK_BYTES)
            dest.flush()
            os.fsync(dest.fileno())
        if os.name == "nt":
            # On Windows rename fails if the destination already exists.
            os.rename(temp, target)
        else:
            os.link(temp, target)
        return True
    except FileExistsError:
        return False
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _commit_assets(entries, export_root, cfg, on_progress, cancel):
    copied = skipped = db_rows = total_bytes = 0
    for i, (name, staged) in enumerate(entries, 1):
        _cancelled(cancel)
        target, is_db = _asset_target(name, export_root, cfg)
        if is_db:
            db_rows += _merge_db(target, staged, cancel=cancel)
        elif target.exists():
            if not target.is_file():
                raise BackupError("资产目标不是普通文件")
            skipped += 1
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            _asset_target(name, export_root, cfg)
            if _publish_asset(staged, target):
                copied += 1
                total_bytes += staged.stat().st_size
            else:
                skipped += 1
        if on_progress:
            on_progress(i, len(entries), name.split("/", 1)[-1])
    # Include UI's existing keys while keeping the detailed API result compatible.
    return {"files_copied": copied, "files_skipped": skipped, "db_rows": db_rows,
            "files": copied, "bytes": total_bytes, "size_text": _fmt_size(total_bytes)}


def _import_assets_zip(zp: Path, on_progress, cancel) -> dict:
    try:
        export_root, cfg = get_export_dir(), get_config_dir()
        with zipfile.ZipFile(zp) as z, tempfile.TemporaryDirectory() as td:
            infos, max_file, max_total = _zip_preflight(z, "assets", cancel)
            budget, buf = [0], io.BytesIO()
            manifest = next(i for i in infos if i.filename == MANIFEST)
            _read_zip_entry(z, manifest, buf, _MANIFEST_MAX_BYTES, budget, max_total, cancel)
            _parse_manifest(buf.getvalue(), "assets")
            entries, targets, ancestors = [], set(), set()
            for info in infos:
                if info.is_dir() or info.filename == MANIFEST:
                    continue
                target, is_db = _asset_target(info.filename, export_root, cfg)
                _reserve_target(target, targets, ancestors)
                staged = Path(td) / str(len(entries))
                with staged.open("wb") as dest:
                    _read_zip_entry(z, info, dest, max_file, budget, max_total, cancel)
                if is_db:
                    _validate_import_db(staged, target.name, cancel)
                entries.append((info.filename, staged))
            return _commit_assets(entries, export_root, cfg, on_progress, cancel)
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, sqlite3.Error, zipfile.BadZipFile, zlib.error, EOFError):
        raise BackupError("资产备份读取或导入失败；已完成的项目可在排除故障后安全重试") from None


def _import_assets_dir(root: Path, on_progress, cancel) -> dict:
    try:
        export_root, cfg = get_export_dir(), get_config_dir()
        manifest_path = _safe_target(root, (MANIFEST,))
        if manifest_path.stat().st_size > _MANIFEST_MAX_BYTES:
            raise BackupError("备份清单超过安全限额")
        budget, buf = [0], io.BytesIO()
        with manifest_path.open("rb") as source:
            _copy_limited(source, buf, _MANIFEST_MAX_BYTES, budget,
                          _ASSET_IMPORT_MAX_TOTAL, cancel)
        _parse_manifest(buf.getvalue(), "assets")
        files, seen, ancestors, declared, count = [], set(), set(), len(buf.getvalue()), 0
        for folder, dirs, names in os.walk(root, followlinks=False):
            _cancelled(cancel)
            for item in sorted(dirs + names):
                count += 1
                if count > _ASSET_IMPORT_MAX_ENTRIES:
                    raise BackupError("备份条目数超过安全限额")
                path = Path(folder) / item
                rel = path.relative_to(root)
                _safe_target(root, rel.parts)
                if path.is_dir():
                    continue
                if rel.as_posix() == MANIFEST:
                    continue
                if not path.is_file():
                    raise BackupError("资产备份包含特殊文件")
                target, is_db = _asset_target(rel.as_posix(), export_root, cfg)
                _reserve_target(target, seen, ancestors)
                size = path.stat().st_size
                declared += size
                if size > _ASSET_IMPORT_MAX_FILE or declared > _ASSET_IMPORT_MAX_TOTAL:
                    raise BackupError("资产备份展开大小超过安全限额")
                files.append((path, rel.as_posix(), is_db, size))
        with tempfile.TemporaryDirectory() as td:
            entries = []
            for source_path, name, is_db, size in files:
                _safe_target(root, source_path.relative_to(root).parts)
                staged = Path(td) / str(len(entries))
                with source_path.open("rb") as source, staged.open("wb") as dest:
                    actual = _copy_limited(source, dest, min(size, _ASSET_IMPORT_MAX_FILE),
                                           budget, _ASSET_IMPORT_MAX_TOTAL, cancel)
                if actual != size:
                    raise BackupError("资产源文件在读取时发生变化")
                if is_db:
                    _validate_import_db(staged, Path(name).name, cancel)
                entries.append((name, staged))
            return _commit_assets(entries, export_root, cfg, on_progress, cancel)
    except BackupError:
        raise
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        raise BackupError("资产备份读取或导入失败；已完成的项目可在排除故障后安全重试") from None

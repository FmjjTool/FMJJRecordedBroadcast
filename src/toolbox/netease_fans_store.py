"""网易云乐迷团统计快照的唯一写入方与只读读取设施（L5）。

primary: <统一导出目录>/账号追踪/网易云乐迷团/<歌手名>_<歌手ID>/
  - 乐迷团统计_YYYYMMDD_HHMMSS.json：每次成功抓取的历史快照
  - latest.json：最近一次成功快照

schema_version=1，只保存公开统计、歌手与乐迷团名称，不保存登录信息、请求头或凭据。
唯一写入方：``save_snapshot``；只读方：``netease_fans_service``、``content_collect_store``、
``webui_netease_fans``。读取不创建目录；写入前逐层核对路径，拒绝符号链接/联接与不安全
文件名，先写完整临时文件再排他发布历史快照，最后原子替换 latest。失败保留已有历史与
旧 latest，不截断原文件。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 1
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_HISTORY_ROWS = 1000
MAX_HISTORY_ENTRIES = 20000
MAX_HISTORY_READ_BYTES = 32 * 1024 * 1024
_MAX_COUNT = 2**53 - 1
_HISTORY_PREFIX = "乐迷团统计_"
_HISTORY_NAME = re.compile(r"乐迷团统计_([0-9]{8}_[0-9]{6})(?:_([1-9][0-9]{0,3}))?\.json\Z")


def _config_manager():
    from toolbox import config_manager
    return config_manager


def _root_readonly() -> Path:
    return _config_manager().get_export_subdir_path("netease_fans")


def _root_write() -> Path:
    from toolbox.config_manager import get_export_subdir
    return get_export_subdir("netease_fans")


def _text(value, limit: int, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise ValueError("快照缺少必要字段")
        return ""
    if type(value) is not str:
        raise ValueError("快照字段格式不正确")
    value = value.strip()
    if (len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or (required and not value)):
        raise ValueError("快照字段格式不正确")
    return value


def _identity(value, label: str) -> str:
    if (type(value) is not str or not value.isascii() or not value.isdigit()
            or value.startswith("0") or len(value) > 19):
        raise ValueError(label + "格式不正确")
    if int(value) > 2**63 - 1:
        raise ValueError(label + "格式不正确")
    return value


def _count(value) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_COUNT:
        raise ValueError("统计数值格式不正确")
    return value


def validate_snapshot(data) -> dict:
    """严格校验快照结构并返回规范化副本；不信任磁盘 JSON。"""
    if not isinstance(data, dict):
        raise ValueError("乐迷团快照格式无效")
    meta, artist, group, stats = (data.get("meta"), data.get("artist"),
                                  data.get("group"), data.get("stats"))
    if not all(isinstance(part, dict) for part in (meta, artist, group, stats)):
        raise ValueError("乐迷团快照格式无效")
    if (meta.get("platform") != "netease_fans"
            or type(meta.get("schema_version")) is not int
            or meta.get("schema_version") != SCHEMA_VERSION):
        raise ValueError("乐迷团快照版本不支持")
    artist_id = _identity(meta.get("artist_id"), "歌手 ID ")
    group_id = _identity(meta.get("group_id"), "乐迷团 ID ")
    fetched_at = _text(meta.get("fetched_at"), 19)
    try:
        parsed = datetime.strptime(fetched_at, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ValueError("快照抓取时间格式不正确") from None
    date_text = _text(meta.get("date"), 10)
    if date_text != parsed.strftime("%Y-%m-%d"):
        raise ValueError("快照日期格式不正确")
    if type(meta.get("logged_in")) is not bool:
        raise ValueError("快照登录标记格式不正确")
    if _identity(artist.get("artist_id"), "歌手 ID ") != artist_id:
        raise ValueError("快照歌手归属不一致")
    if _identity(group.get("group_id"), "乐迷团 ID ") != group_id:
        raise ValueError("快照乐迷团归属不一致")
    normalized = {
        "meta": {
            "platform": "netease_fans",
            "schema_version": SCHEMA_VERSION,
            "artist_id": artist_id,
            "group_id": group_id,
            "fetched_at": fetched_at,
            "date": date_text,
            "logged_in": meta["logged_in"],
        },
        "artist": {
            "artist_id": artist_id,
            "name": _text(artist.get("name"), 200),
        },
        "group": {
            "group_id": group_id,
            "name": _text(group.get("name"), 200),
            "fans_nameplate": _text(group.get("fans_nameplate"), 40, required=False),
            "brief": _text(group.get("brief"), 300, required=False),
        },
        "stats": {
            "total_members": _count(stats.get("total_members")),
            "active_members": _count(stats.get("active_members")),
            "new_members_week": _count(stats.get("new_members_week")),
            "played_song_uv": _count(stats.get("played_song_uv")),
            "fans_note_uv": _count(stats.get("fans_note_uv")),
        },
    }
    return normalized


def _folder_name(artist_name: str, artist_id: str) -> str:
    from toolbox.utils import sanitize_filename
    safe = sanitize_filename(artist_name, 40, "歌手", collapse_ws=False)
    if (not safe or safe in (".", "..") or Path(safe).name != safe
            or any(ord(char) < 32 or ord(char) == 127 for char in safe)
            or safe.upper() in {"CON", "PRN", "AUX", "NUL"}):
        safe = "歌手"
    return f"{safe}_{artist_id}"


def _reject_link(path: Path) -> None:
    if path.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(path):
        raise OSError("乐迷团快照保存路径不安全")
    try:
        attributes = path.lstat()
    except FileNotFoundError:
        return
    if getattr(attributes, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        raise OSError("乐迷团快照保存路径不安全")


def save_snapshot(data) -> Path:
    """校验后原子保存历史快照与 latest.json，返回历史快照路径。"""
    snapshot = validate_snapshot(data)
    try:
        text = json.dumps(snapshot, ensure_ascii=False, indent=2, allow_nan=False)
        reloaded = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("乐迷团快照格式无效") from None
    root = Path(_root_write()).absolute()
    folder = _folder_name(snapshot["artist"]["name"], snapshot["artist"]["artist_id"])
    directory = root / folder
    latest = directory / "latest.json"

    def check_directory():
        for candidate in (root, *directory.parents, directory, latest):
            _reject_link(candidate)
        if directory.exists() and not directory.is_dir():
            raise OSError("乐迷团快照目标不可写")
        if latest.exists() and not latest.is_file():
            raise OSError("乐迷团快照目标不可写")

    check_directory()
    directory.mkdir(parents=True, exist_ok=True)
    check_directory()
    fd, temporary = tempfile.mkstemp(prefix=".netease-fans-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        check_directory()
        path = None
        for sequence in range(1000):
            suffix = f"_{sequence + 1}" if sequence else ""
            candidate = directory / f"{_HISTORY_PREFIX}{stamp}{suffix}.json"
            try:
                os.link(temporary, candidate)
                path = candidate
                break
            except FileExistsError:
                continue
        if path is None:
            raise FileExistsError("乐迷团快照名称已占用，请稍后重试")
        check_directory()
        from toolbox.durable_io import atomic_write_json
        atomic_write_json(latest, reloaded)
        return path
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_file(path: Path, *, remaining: list[int] | None = None) -> dict | None:
    try:
        path = path.absolute()
        for candidate in (*path.parents, path):
            _reject_link(candidate)
        size = path.stat().st_size
        if (not path.is_file() or size > MAX_FILE_BYTES
                or (remaining is not None and size > remaining[0])):
            return None
        allowance = MAX_FILE_BYTES + 1
        if remaining is not None:
            allowance = min(allowance, remaining[0])
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > allowance:
                return None
            raw = stream.read(allowance)
            if remaining is not None:
                remaining[0] -= len(raw)
            if len(raw) > MAX_FILE_BYTES or os.fstat(stream.fileno()).st_size > len(raw):
                return None
        for candidate in (*path.parents, path):
            _reject_link(candidate)
        data = json.loads(raw.decode("utf-8-sig"))
        return validate_snapshot(data)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def history_snapshots() -> list[dict]:
    """只读历史，保留同秒多次抓取；latest 仅补充缺失的有效历史。

    全局最多枚举 MAX_HISTORY_ENTRIES 个目录项、读取 MAX_HISTORY_READ_BYTES
    字节；目录项超限时只处理已枚举子集，文件按名称时间倒序读取，字节不足的
    文件跳过。最终按抓取时间倒序返回最多 MAX_HISTORY_ROWS 条，不删除磁盘数据。
    """
    try:
        root = Path(_root_readonly()).absolute()
        for candidate in (*root.parents, root):
            _reject_link(candidate)
        if not root.is_dir():
            return []
    except (OSError, ValueError):
        return []

    entries_left = MAX_HISTORY_ENTRIES

    def entries(directory):
        nonlocal entries_left
        try:
            _reject_link(directory)
            with os.scandir(directory) as iterator:
                while entries_left > 0:
                    entry = next(iterator, None)
                    if entry is None:
                        break
                    entries_left -= 1
                    yield Path(entry.path)
        except OSError:
            return

    folders = []
    for folder in entries(root):
        try:
            _reject_link(folder)
            if folder.is_dir():
                folders.append(folder)
        except OSError:
            continue

    candidates = []
    for folder in sorted(folders):
        for path in entries(folder):
            match = _HISTORY_NAME.fullmatch(path.name)
            if match:
                candidates.append((match[1], int(match[2] or 1), path, False))
            elif path.name == "latest.json":
                # Read latest first so a missing/corrupt history still has a fallback.
                candidates.append(("~", 0, path, True))

    remaining = [MAX_HISTORY_READ_BYTES]
    rows, latest = [], []
    history_keys = set()

    def content_key(data):
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).digest()

    for stamp, sequence, path, is_latest in sorted(candidates, reverse=True):
        data = _load_file(path, remaining=remaining)
        if data is None or path.parent.name.rsplit("_", 1)[-1] != data["meta"]["artist_id"]:
            continue
        key = content_key(data)
        if is_latest:
            latest.append((key, data))
        else:
            history_keys.add(key)
            rows.append((data["meta"]["fetched_at"], stamp, sequence, path.parent.name, data))
    for key, data in latest:
        if key not in history_keys:
            history_keys.add(key)
            rows.append((data["meta"]["fetched_at"], "~", 0, "", data))
    rows.sort(key=lambda item: item[:4], reverse=True)
    return [item[4] for item in rows[:MAX_HISTORY_ROWS]]


def latest_snapshots() -> list[dict]:
    """只读已有 latest.json，按歌手去重保留最新一次；不创建目录。"""
    try:
        root = _root_readonly()
    except (OSError, ValueError):
        return []
    if not root.is_dir():
        return []
    try:
        folders = sorted(root.iterdir())[:1000]
    except OSError:
        return []
    rows = []
    for folder in folders:
        try:
            if folder.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(folder):
                continue
            if not folder.is_dir():
                continue
        except OSError:
            continue
        data = _load_file(folder / "latest.json")
        if data is None:
            continue
        rows.append(data)
    rows.sort(key=lambda item: item["meta"]["fetched_at"], reverse=True)
    seen, result = set(), []
    for data in rows:
        artist_id = data["meta"]["artist_id"]
        if artist_id in seen:
            continue
        seen.add(artist_id)
        result.append(data)
    return result


def latest_for(artist_id) -> dict | None:
    try:
        artist_id = _identity(artist_id, "歌手 ID ")
    except ValueError:
        return None
    for data in latest_snapshots():
        if data["meta"]["artist_id"] == artist_id:
            return data
    return None


def choices() -> list[dict]:
    """供任务设置的已抓取歌手候选；不创建目录、不把候选视为已订阅。"""
    rows = []
    for data in latest_snapshots()[:500]:
        artist = data["artist"]
        group = data["group"]
        artist_id = data["meta"]["artist_id"]
        label = f"{artist['name']} · {group['name']}".strip()
        rows.append({"value": artist_id, "label": label[:100] or artist_id})
    return rows

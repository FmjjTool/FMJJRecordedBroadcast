"""定时内容采集的唯一配置写入方与本地目录读取设施（L5）。

primary: config/tasks/content_collect.json，schema_version=1，只存显式订阅 ID 和参数；
旧版 config/content_collect.json 若仍存在则继续原位读写；新旧同组文件并存时拒绝选择。
readers: content_collect / task_center。按 kind + 规范 ID 去重，不迁移旧配置，
不读取或写入任何登录存储；删除计划不会删除订阅或采集历史。
本模块原子更新配置，同目录进程/线程锁保护更新与每类任务防重入。
logs/tasks/content_collect_*.log 为派生运行日志，每卷最多 1 MiB，满后写入新卷。
既有日志及旧轮转副本保留，不改写历史。
超话库、指数快照与乐迷团统计快照仅读元数据，历史仍由各自原有存储负责。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path

from toolbox.config_layout import (ConfigLayoutConflict, check_json_size, config_group_dir,
                                   file_version, read_config_object)
from toolbox.durable_io import atomic_write_json, exclusive_file_lock
from toolbox.output_privacy import json_bytes
from toolbox.task_file_log import append_line, clean_message

KINDS = ("chaohua", "douyin_index", "netease_fans")
SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1024 * 1024


class SettingsError(ValueError):
    """设置无法安全读取或写入；不包含路径或文件内容。"""


class LockBusy(SettingsError):
    """另一个进程或线程持有同一操作的锁。"""


def _config_dir() -> Path:
    from toolbox.config_manager import get_config_dir_readonly
    return get_config_dir_readonly()


def settings_path() -> Path:
    return config_group_dir(_config_dir(), "tasks") / "content_collect.json"


def load() -> dict:
    """缺文件返回空配置；损坏/未知版本明确报错，绝不自动覆盖。"""
    return _load(settings_path())


def _load(path: Path) -> dict:
    try:
        data = read_config_object(path, MAX_FILE_BYTES)
        if data is None:
            return {"schema_version": SCHEMA_VERSION, "collectors": {}}
        if (not isinstance(data, dict)
                or type(data.get("schema_version")) is not int
                or data["schema_version"] != SCHEMA_VERSION
                or not isinstance(data.get("collectors"), dict)
                or any(not isinstance(value, dict)
                       for value in data["collectors"].values())):
            raise SettingsError("采集订阅设置版本或格式不支持，未作修改")
        return data
    except SettingsError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise SettingsError("采集订阅设置无法读取，未作修改") from exc


@contextmanager
def exclusive_lock(name: str, *, wait: float = 0):
    """系统文件锁随进程退出释放，不用 PID/超时删除锁文件判断运行状态。"""
    if name not in ("settings", "log-chaohua", "log-douyin_index", "log-netease_fans",
                    "run-chaohua", "run-douyin_index", "run-netease_fans"):
        raise ValueError("未知的采集操作")
    with ExitStack() as stack:
        try:
            root = _config_dir()
            folder = config_group_dir(root, "tasks")
            folder.mkdir(parents=True, exist_ok=True)
            if config_group_dir(root, "tasks") != folder:
                raise SettingsError("采集配置位置发生变化，已停止写入")
            lock = folder / ("content_collect_" + name + ".lock")
            stack.enter_context(exclusive_file_lock(lock, timeout=wait))
            if config_group_dir(root, "tasks") != folder:
                raise SettingsError("采集配置位置发生变化，已停止写入")
        except ConfigLayoutConflict as exc:
            raise SettingsError("新旧目录均有采集配置，请先核对内容") from exc
        except TimeoutError as exc:
            raise LockBusy("另一项采集操作正在进行，请稍后再试") from exc
        except OSError as exc:
            raise SettingsError("采集操作锁无法建立，请检查写入权限") from exc
        yield root, folder


def save(kind: str, values: dict) -> None:
    if kind not in KINDS or not isinstance(values, dict):
        raise ValueError("未知的内容采集任务或参数格式错误")
    with exclusive_lock("settings", wait=5) as (root, folder):
        path = folder / "content_collect.json"
        try:
            version = file_version(path)
            data = _load(path)
            data["collectors"][kind] = values
            check_json_size(data, MAX_FILE_BYTES)
            if config_group_dir(root, "tasks") != folder or file_version(path) != version:
                raise SettingsError("采集配置在保存期间发生变化，已停止写入")
            atomic_write_json(path, data)
        except SettingsError:
            raise
        except (OSError, ValueError) as exc:
            raise SettingsError("采集订阅设置无法保存，原文件已保留") from exc


def clean_log_message(message) -> str:
    """Filter a whole status message and reject unsafe final representations."""
    return json.loads(json_bytes(clean_message(message)))


def log(kind: str, message: str) -> None:
    """过滤后有界追加。日志忙或保护不可用时保留旧日志与采集结果。"""
    if type(kind) is not str or kind not in KINDS:
        return
    try:
        message = clean_log_message(message)
        from toolbox.config_manager import get_log_path

        path = get_log_path("content_collect_" + kind + ".log", "tasks")
        append_line(path, message, max_bytes=1024 * 1024)
    except Exception:  # noqa: BLE001 - no unsafe diagnostic fallback
        pass


def topic_choices() -> list[dict]:
    """只读现有 topics，不初始化超话库，不把已有主题视为订阅。"""
    path = _config_dir() / "weibo_chaohua.db"
    if not path.is_file():
        return []
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        rows = conn.execute("SELECT topic_id, nick FROM topics ORDER BY last_seen DESC LIMIT 500").fetchall()
        return [{"value": str(row[0] or ""), "label": str(row[1] or row[0] or "")}
                for row in rows]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def index_choices() -> list[dict]:
    """只读已有 latest.json 的 UID/昵称，不创建指数输出目录。"""
    from toolbox.config_manager import export_category_path, get_export_dir_readonly
    root = export_category_path("douyin_index", get_export_dir_readonly())
    if not root.is_dir():
        return []
    rows = []
    try:
        folders = sorted(root.iterdir())[:500]
    except OSError:
        return []
    for folder in folders:
        latest = folder / "latest.json"
        try:
            if not latest.is_file() or latest.stat().st_size > 10 * 1024 * 1024:
                continue
            data = json.loads(latest.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            meta, author = data.get("meta") or {}, data.get("author") or {}
            uid = str(meta.get("uid") or author.get("aweme_id") or "")
            rows.append({"value": uid,
                         "label": str(author.get("user_name") or folder.name)})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return rows


def fans_choices() -> list[dict]:
    """只读已有乐迷团 latest.json 的歌手 ID/名称，不创建导出目录。"""
    from toolbox import netease_fans_store
    try:
        return netease_fans_store.choices()
    except Exception:  # noqa: BLE001 - 读取失败按无候选展示
        return []

"""固定配置分组与旧路径兼容。只解析和校验，不搬迁或改写文件。"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path


class ConfigLayoutConflict(OSError):
    """同一配置组的新旧位置都有文件，需要人工判定版本。"""


# 键是稳定的配置组名；目录浅且按用途分组。成员包括该组的锁和恢复副本。
_GROUPS = {
    "day_counter": ("day_counter.json", "day_counter.lock"),
    "certificates": ("certificate_prefixes.json", "certificate_prefixes.previous.json",
                     "certificate_prefixes.lock"),
    "tasks": ("content_collect.json", "content_collect_settings.lock",
              "content_collect_log-chaohua.lock", "content_collect_log-douyin_index.lock",
              "content_collect_log-netease_fans.lock",
              "content_collect_run-chaohua.lock", "content_collect_run-douyin_index.lock",
              "content_collect_run-netease_fans.lock",
              "task_results.json", "task_results.lock",
              "task_run_tcdoc.lock", "task_run_tracker.lock", "task_run_music.lock",
              "task_run_quark.lock", "task_run_webwiki.lock", "task_run_fangroups.lock",
              "task_run_info.lock", "task_run_chaohua.lock",
              "task_run_douyin_index.lock", "task_run_netease_fans.lock"),
}


def _check_directory(path: Path) -> None:
    from toolbox.config_manager import _check_directory_chain
    if ".." in path.parts:
        raise OSError("配置目录路径不安全，已停止读写")
    try:
        _check_directory_chain(path)
    except ValueError as exc:
        raise OSError("配置目录包含链接或非目录组件，已停止读写") from exc


def _check_regular(info: os.stat_result) -> None:
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1):
        raise OSError("配置文件不是普通单链接文件，已停止读写")


def checked_file(path: Path) -> os.stat_result | None:
    """只核验路径和文件元数据。文件缺失可以新建，无法核验时停止。"""
    _check_directory(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _check_regular(info)
    return info


def file_version(path: Path) -> tuple | None:
    """锁外的旧版本程序也可能写入，替换前比对文件身份、大小及修改时间。"""
    info = checked_file(path)
    if info is None:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("配置含重复字段")
        result[key] = value
    return result


def check_json_size(data: dict, limit: int) -> None:
    """与 atomic_write_json 的格式及当前系统换行一致，拒绝写出无法读回的文件。"""
    try:
        text = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1)
        if len(text.replace("\n", os.linesep).encode("utf-8")) > limit:
            raise ValueError("配置内容过大，已停止写入")
    except (TypeError, RecursionError) as exc:
        raise ValueError("配置格式无效，已停止写入") from exc


def read_config_object(path: Path, limit: int) -> dict | None:
    """只有文件不存在时才返回 None，损坏、重复键及非有限数字均不能当成空配置。"""
    info = checked_file(path)
    if info is None:
        return None
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        _check_regular(opened)
        if not os.path.samestat(opened, info):
            raise OSError("配置文件在读取期间发生变化")
        if opened.st_size > limit:
            raise ValueError("配置文件过大，已停止读取")
        raw = stream.read(limit + 1)
    after = checked_file(path)
    if (after is None or not os.path.samestat(after, opened)
            or after.st_mtime_ns != opened.st_mtime_ns or len(raw) != opened.st_size
            or after.st_size != len(raw) or len(raw) > limit):
        raise OSError("配置文件在读取期间发生变化")
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
        if not isinstance(data, dict):
            raise ValueError("配置必须为对象")
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        return data
    except (ValueError, RecursionError) as exc:
        raise ValueError("配置无法解析，原文件已保留") from exc


def config_group_dir(config_root: str | os.PathLike, group: str) -> Path:
    """按整组文件选择唯一目录。新配置用分类目录，已有配置、锁及副本留在原处。"""
    try:
        members = _GROUPS[group]
    except (KeyError, TypeError):
        raise ValueError("未知的配置分组") from None

    root = Path(config_root)
    _check_directory(root)
    root = root.absolute()
    grouped = root / group
    _check_directory(grouped)

    # 即便已找到主文件，也必须检查同组后续的锁和恢复副本。
    present = set()
    for folder in (root, grouped):
        for name in members:
            try:
                info = (folder / name).lstat()
            except FileNotFoundError:
                continue
            _check_regular(info)
            present.add(folder)
    if len(present) > 1:
        raise ConfigLayoutConflict("同一组配置同时存在于新旧目录，请先核对内容")
    return root if root in present else grouped

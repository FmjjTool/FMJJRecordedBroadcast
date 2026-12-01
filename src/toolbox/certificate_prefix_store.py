"""证书前缀目录的 L5 存储；仅由 certificate_prefixes 服务写入。

受控配置目录内 certificate_prefixes.json 是 primary；.previous.json 仅保留
上次有效内容以供人工恢复，不自动回读。schema/去重由服务负责，本层负责
限量读取、路径检查、跨进程锁与原子替换，不接触证书历史或其它配置。
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Callable

from toolbox.durable_io import atomic_write_json, exclusive_file_lock

FILE_NAME = "certificate_prefixes.json"
MAX_FILE_BYTES = 32 * 1024


def _check_path(path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(part):
            raise OSError("前缀配置路径不安全，已停止读写")
    if path.exists() and not stat.S_ISREG(path.stat().st_mode):
        raise OSError("前缀配置不是普通文件，已停止读写")


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("前缀配置含重复字段，已停止读写")
        result[key] = value
    return result


def load_payload(config_dir: Path) -> dict | None:
    target = Path(config_dir) / FILE_NAME
    _check_path(target)
    try:
        with target.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size > MAX_FILE_BYTES:
                raise ValueError("前缀配置过大，已停止读写")
            raw = stream.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("前缀配置过大，已停止读写")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(payload, dict):
            raise ValueError("前缀配置不是对象")
        return payload
    except (ValueError, UnicodeError) as exc:
        raise ValueError("前缀配置无法解析，原文件已保留") from exc


def change_payload(config_dir: Path, change: Callable[[dict | None], dict | None]) -> dict | None:
    """锁内读取后修改；失败不替换原文件，覆盖前备份上一有效版本。"""
    root = Path(config_dir)
    target = root / FILE_NAME
    backup = root / "certificate_prefixes.previous.json"
    lock = root / "certificate_prefixes.lock"
    for path in (target, backup, lock):
        _check_path(path)
    with exclusive_file_lock(lock, timeout=2):
        for path in (target, backup, lock):
            _check_path(path)
        previous = load_payload(root)
        payload = change(previous)
        if previous != payload:
            if previous is not None:
                atomic_write_json(backup, previous)
            atomic_write_json(target, payload)
    return payload

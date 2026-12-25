"""L5 persistence for day-counter events.

The sole writer is the day_counter service. The primary store is
config/day_counter/day_counter.json, with a sibling lock file. It is local
user data and is not derived from another store.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from toolbox.config_layout import (
    check_json_size, config_group_dir, file_version, read_config_object,
)
from toolbox.durable_io import atomic_write_json, exclusive_file_lock

FILE_NAME = "day_counter.json"
MAX_FILE_BYTES = 512 * 1024


def load_payload(config_dir: Path) -> dict | None:
    root = config_group_dir(config_dir, "day_counter")
    return read_config_object(root / FILE_NAME, MAX_FILE_BYTES)


def change_payload(config_dir: Path, change: Callable[[dict | None], dict]) -> dict:
    """Apply one validated service change under a cross-process lock."""
    if not callable(change):
        raise TypeError("配置更新操作无效")
    root = config_group_dir(config_dir, "day_counter")
    target = root / FILE_NAME
    lock = root / "day_counter.lock"

    def check_layout():
        if config_group_dir(config_dir, "day_counter") != root:
            raise OSError("倒数日数据位置已变化，已停止保存")

    with exclusive_file_lock(lock, timeout=2):
        check_layout()
        before = file_version(target)
        previous = read_config_object(target, MAX_FILE_BYTES)
        updated = change(previous)
        if previous != updated:
            if file_version(target) != before:
                raise OSError("倒数日数据已变化，已停止保存")
            check_json_size(updated, MAX_FILE_BYTES)
            check_layout()
            atomic_write_json(target, updated)
            if read_config_object(target, MAX_FILE_BYTES) != updated:
                raise OSError("倒数日数据写入核对失败")
    return updated

"""证书前缀目录的 L5 存储；仅由 certificate_prefixes 服务写入。

config/certificates/certificate_prefixes.json 是新安装的 primary；旧版 config/
根目录文件若存在则继续原位读写，新旧文件并存时拒绝自动选择。.previous.json 仅保留
上次有效内容以供人工恢复，不自动回读。schema/去重由服务负责，本层负责
限量读取、路径检查、跨进程锁与原子替换，不接触证书历史或其它配置。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from toolbox.config_layout import check_json_size, config_group_dir, file_version, read_config_object
from toolbox.durable_io import atomic_write_json, exclusive_file_lock

FILE_NAME = "certificate_prefixes.json"
MAX_FILE_BYTES = 32 * 1024


def load_payload(config_dir: Path) -> dict | None:
    root = config_group_dir(config_dir, "certificates")
    return read_config_object(root / FILE_NAME, MAX_FILE_BYTES)


def change_payload(config_dir: Path, change: Callable[[dict | None], dict | None]) -> dict | None:
    """锁内读取后修改；失败不替换原文件，覆盖前备份上一有效版本。"""
    root = config_group_dir(config_dir, "certificates")
    target = root / FILE_NAME
    backup = root / "certificate_prefixes.previous.json"
    lock = root / "certificate_prefixes.lock"

    def check_layout():
        if config_group_dir(config_dir, "certificates") != root:
            raise OSError("证书前缀配置位置在写入期间发生变化，已停止写入")

    with exclusive_file_lock(lock, timeout=2):
        check_layout()
        version = file_version(target)
        previous = read_config_object(target, MAX_FILE_BYTES)
        payload = change(previous)
        if previous != payload:
            if not isinstance(payload, dict) or file_version(target) != version:
                raise ValueError("前缀配置无效或已变化，原文件已保留")
            check_json_size(payload, MAX_FILE_BYTES)
            check_layout()
            if previous is not None:
                atomic_write_json(backup, previous)
                check_layout()
                if file_version(target) != version:
                    raise OSError("前缀配置在保存期间发生变化，已停止保存")
            atomic_write_json(target, payload)
    return payload

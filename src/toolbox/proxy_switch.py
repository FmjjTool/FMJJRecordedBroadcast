"""启动期轻量探测程序代理开关。

完整 proxy 包导入会连带加载内核、网络与加密配置模块；关闭代理时只读
settings.json 的 enabled 字段即可跳过，启用或无法确认时再交给
``proxy.bootstrap()`` 按既有保护逻辑读取、校验并恢复。
"""

from __future__ import annotations

import json

from toolbox.config_manager import get_config_dir_readonly

_MAX_BYTES = 64 * 1024


def may_be_enabled() -> bool:
    """仅当能确认代理关闭时返回 False；缺文件、启用或无法确认返回 True 路径。"""
    try:
        path = get_config_dir_readonly() / "proxy" / "settings.json"
        try:
            with path.open("rb") as handle:
                raw = handle.read(_MAX_BYTES + 1)
        except FileNotFoundError:
            return False
        if len(raw) > _MAX_BYTES:
            return True
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return True
    if not isinstance(data, dict):
        return True
    # 配置文件缺 enabled 时默认关闭；非 True 值由 normalize 收敛为关闭。
    return data.get("enabled") is True

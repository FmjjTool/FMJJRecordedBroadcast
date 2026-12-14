"""弹幕画布及直播间选择器的本地设置服务（L3，不引入 Qt 或平台连接）。"""
from toolbox import live_config_store as store


def load_overlay() -> dict:
    return store.load_settings("overlay")


def save_overlay(options: dict) -> None:
    store.save_settings("overlay", options)


def recent_room(platform: str) -> str:
    """只返回实际保存的房间，平台内置的默认房号不属于最近连接。"""
    if platform not in ("bili", "douyin"):
        raise ValueError("未知弹幕平台")
    return str(store.load_settings(platform).get("last_room") or "")


def douyin_rooms() -> dict:
    return store.load_rooms("douyin")

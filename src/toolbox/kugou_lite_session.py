"""酷狗概念版会话文件的轻量读写。

仅依赖配置目录与标准库，供启动登录状态检查等只需判断会话是否存在的场景使用，
避免只读一个 JSON 就导入整个 music 包（抓取器、pydantic、httpx 等）。
"""

import json
from pathlib import Path


def session_file() -> Path:
    from toolbox.config_manager import get_config_dir
    return get_config_dir() / "kugou_lite_session.json"


def load_session() -> dict:
    """读取已存会话：{guid, mid, token, userid[, nickname]}，无/损坏返回空 dict。"""
    f = session_file()
    if not f.exists():
        return {}
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        return d if d.get("token") else {}
    except Exception:
        return {}


def save_session(guid: str, mid: str, token: str, userid, nickname: str = "") -> None:
    """写会话；nickname 是扫码登录时接口返回的昵称（概念版没有可用的用户信息接口，
    不存下来状态行就只能显示用户ID）。"""
    f = session_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    old = load_session()
    nick = nickname or old.get("nickname") or ""
    f.write_text(json.dumps({
        "guid": guid, "mid": mid, "token": token, "userid": userid,
        "nickname": nick,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_session() -> None:
    try:
        session_file().unlink(missing_ok=True)
    except Exception:
        pass


def session_logged_in() -> bool:
    return bool(load_session().get("token"))

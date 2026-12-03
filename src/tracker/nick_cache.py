"""平台昵称缓存（config/nick_cache.json）。

为什么需要：QQ音乐（微信登录）的 musicu 用户接口恒返回 500003、快手的
graphql/rest 接口被 antispam 拦——登录态能确认，但昵称问不到。
只能在"登录成功那一刻"顺手抓一次存下来（QQ音乐取扫码换票返回的 nick，
快手在登录窗页面上下文里问一次 /rest/wd/user/profile）。

Cookie 管理弹窗展示昵称时，whoami 先问接口，问不到再读这里。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from toolbox.config_manager import get_config_dir

_LOCK = threading.RLock()
_MAX_CACHE_BYTES = 64 * 1024
_MAX_PLATFORMS = 32
_TOMBSTONES: set[str] = set()
_CACHE_INVALID = False

# 站点的占位/失效名（QQ音乐对没设昵称的账号返回「已注销」），存了反而误导
_BAD_NAMES = {"已注销", "用户已注销", "注销", "null", "None", "undefined", "-"}


def _file() -> Path:
    return get_config_dir() / "nick_cache.json"


def _load() -> dict:
    with _LOCK:
        if _CACHE_INVALID:
            return {}
        try:
            with _file().open("rb") as cache_file:
                raw = cache_file.read(_MAX_CACHE_BYTES + 1)
            if len(raw) > _MAX_CACHE_BYTES:
                return {}
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict) or len(data) > _MAX_PLATFORMS:
            return {}
        for platform, entry in data.items():
            if (type(platform) is not str or not platform or not isinstance(entry, dict)
                    or type(entry.get("name")) is not str
                    or ("userid" in entry and type(entry["userid"]) is not str)
                    or ("at" in entry and type(entry["at"]) is not str)):
                return {}
        return {platform: entry for platform, entry in data.items()
                if platform not in _TOMBSTONES}


def _write(data: dict) -> bool:
    """原子写入有界缓存；失败时不截断或覆盖现有文件。"""
    global _CACHE_INVALID
    temporary_path = None
    try:
        if not isinstance(data, dict) or len(data) > _MAX_PLATFORMS:
            return False
        for platform, entry in data.items():
            if (type(platform) is not str or not platform or not isinstance(entry, dict)
                    or type(entry.get("name")) is not str
                    or ("userid" in entry and type(entry["userid"]) is not str)
                    or ("at" in entry and type(entry["at"]) is not str)):
                return False
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        if len(payload) > _MAX_CACHE_BYTES:
            return False
        path = _file()
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_path = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(descriptor, "wb") as cache_file:
            cache_file.write(payload)
            cache_file.flush()
        os.replace(temporary_path, path)
        temporary_path = None
        _TOMBSTONES.clear()
        _CACHE_INVALID = False
        return True
    except Exception:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except Exception:
                pass
        return False


def save(platform: str, userid, name: str) -> None:
    """记一条昵称（空名/占位名不写，避免把有效昵称覆盖成「已注销」）。"""
    if (type(platform) is not str or not platform or len(platform) > _MAX_CACHE_BYTES
            or type(name) is not str or len(name) > _MAX_CACHE_BYTES):
        return
    name = name.strip()
    if not name or name in _BAD_NAMES:
        return
    if userid is None:
        user_id = ""
    elif type(userid) in (str, int):
        try:
            user_id = str(userid)
        except Exception:
            return
    else:
        return
    if len(user_id) > _MAX_CACHE_BYTES:
        return
    with _LOCK:
        d = _load()
        d[platform] = {"userid": user_id, "name": name,
                       "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _write(d)


def get(platform: str, userid="") -> str:
    """取缓存昵称；传了 userid 且与缓存账号不一致时返回空（防换号后张冠李戴）。"""
    if type(platform) is not str or not platform:
        return ""
    with _LOCK:
        if _CACHE_INVALID or platform in _TOMBSTONES:
            return ""
        entry = _load().get(platform)
        if not isinstance(entry, dict):
            return ""
        name = entry.get("name", "").strip()
        if not name:
            return ""
        cached_userid = entry.get("userid", "")
        if userid and cached_userid and str(cached_userid) != str(userid):
            return ""
        return name


def drop(platform: str) -> None:
    """清除某平台缓存（退出登录/清除 Cookie 时调用）。"""
    global _CACHE_INVALID
    if type(platform) is not str or not platform or len(platform) > _MAX_CACHE_BYTES:
        return
    with _LOCK:
        d = _load()
        if platform not in _TOMBSTONES:
            if len(_TOMBSTONES) < _MAX_PLATFORMS:
                _TOMBSTONES.add(platform)
            else:
                _TOMBSTONES.clear()
                _CACHE_INVALID = True
        if platform in d:
            d.pop(platform, None)
            if _write(d):
                return
            try:
                os.unlink(_file())
            except Exception:
                pass

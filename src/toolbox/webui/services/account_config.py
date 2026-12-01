"""统一账号配置的 L2 适配：仅消费既有 account_registry 用例。"""

from __future__ import annotations

import threading
from urllib.parse import urlsplit

from toolbox import account_registry
from toolbox.webui.errors import ApiError, Conflict


_EDITABLE_MODULES = ("tracker", "music")


def _payload(value, allowed, required=()) -> dict:
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise ValueError("账号配置参数无效，请刷新后重试")
    if any(key not in value for key in required):
        raise ValueError("账号配置参数不完整，请检查后重试")
    return value


def _text(value, label, *, limit=256, required=True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}格式无效")
    # Shared account names and URLs can reach a line/pipe-delimited store.
    if any(ord(char) < 32 or ord(char) == 127 or char in "|\u0085\u2028\u2029"
           for char in value):
        raise ValueError(f"{label}不能包含控制字符、换行或竖线")
    value = value.strip()
    if len(value) > limit or (required and not value):
        raise ValueError(f"请填写有效的{label}（最多 {limit} 字）")
    return value


def _url(value) -> str:
    value = _text(value, "账号链接", limit=2048)
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme.lower() in ("http", "https")
                 and bool(parsed.hostname) and not parsed.username
                 and not parsed.password)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("账号链接须为不含登录信息的 HTTP 或 HTTPS 地址")
    return value


def _gid(value) -> str:
    value = _text(value, "组编号", limit=2)
    if not account_registry.GROUP_ID_PATTERN.fullmatch(value):
        raise ValueError("组编号必须为重复数字，如 11、22、33")
    return value


def _gids(value) -> list[str]:
    if not isinstance(value, list) or len(value) > 10:
        raise ValueError("分组格式无效，请重新选择分组")
    return [_gid(item) for item in value]


def _delta(value) -> int:
    if type(value) is not int or value not in (-1, 1):
        raise ValueError("移动方向无效，请刷新后重试")
    return value


def _result(value, message="") -> dict:
    if isinstance(value, tuple):
        ok, message = value
    else:
        ok = value
    return {"ok": bool(ok), "message": message}


class AccountConfigService:
    def __init__(self):
        # Prevent overlapping submissions from this Web entry point. Storage
        # ownership and all account/group rules remain in account_registry.
        self._saving = threading.Lock()

    def overview(self) -> dict:
        if not self._saving.acquire(blocking=False):
            raise Conflict("账号配置正在保存，请稍后刷新")
        try:
            return self._overview()
        finally:
            self._saving.release()

    @staticmethod
    def _overview() -> dict:
        try:
            accounts = account_registry.list_accounts()
            groups = account_registry.groups()
        except Exception:
            raise ValueError("读取账号配置失败，请刷新后重试") from None
        rows = []
        for account in accounts:
            allowed = [m for m in _EDITABLE_MODULES if m in account["allowed"]]
            if not allowed:
                continue
            modules = account["modules"]
            rows.append({
                "id": account["id"], "name": account["name"],
                "url": account["url"], "platform": account["platform"],
                "platform_name": account["platform_name"],
                "modules": [m for m in _EDITABLE_MODULES if m in modules],
                "allowed_modules": allowed,
                "other_uses": [account_registry.MODULE_NAMES[m]
                               for m in account_registry.MODULES
                               if m in modules and m not in _EDITABLE_MODULES],
                "group_ids": list(account["group_ids"]),
                # Shared subscriptions/bindings require the desktop editor.
                "profile_editable": not any(m in modules for m in ("fan_groups", "live")),
            })
        return {"accounts": rows, "groups": groups, "group_order": list(groups)}

    @staticmethod
    def _account(account_id):
        account = account_registry.get_account(account_id)
        if account is None:
            raise ApiError("账号已不存在，请刷新列表后重试")
        if not any(m in account["allowed"] for m in _EDITABLE_MODULES):
            raise ApiError("该账号不支持音乐或网媒追踪")
        return account

    def _write(self, action):
        if not self._saving.acquire(blocking=False):
            raise Conflict("账号配置正在保存，请稍后重试")
        try:
            return action()
        except ApiError:
            raise
        except Exception:
            raise ValueError("保存账号配置失败，请刷新核对状态后重试") from None
        finally:
            self._saving.release()

    def add(self, payload: dict) -> dict:
        data = _payload(payload, ("name", "url", "modules", "group_ids"),
                        ("name", "url", "modules", "group_ids"))
        name = _text(data["name"], "账号名称", limit=120, required=False)
        url = _url(data["url"])
        modules = data["modules"]
        if (not isinstance(modules, list) or not modules or len(modules) > 2
                or any(not isinstance(m, str) or m not in _EDITABLE_MODULES
                       for m in modules)):
            raise ValueError("仅可选择音乐追踪或网媒追踪用途")
        gids = _gids(data["group_ids"])

        def save():
            platform = account_registry.platform_of(url)
            allowed = account_registry.allowed_modules(platform)
            if any(module not in allowed for module in modules):
                raise ApiError("该链接不支持全部所选用途，请核对账号平台和用途")
            return _result(account_registry.add_account(name, url, modules, gids))
        return self._write(save)

    def update(self, payload: dict) -> dict:
        data = _payload(payload, ("id", "name", "url"), ("id",))
        account_id = _text(data["id"], "账号标识")
        if "name" not in data and "url" not in data:
            raise ValueError("请填写需要修改的账号名称或链接")
        values = {}
        if "name" in data:
            values["name"] = _text(data["name"], "账号名称", limit=120, required=False)
        if "url" in data:
            values["url"] = _url(data["url"])

        def save():
            account = self._account(account_id)
            if any(m in account["modules"] for m in ("fan_groups", "live")):
                raise ApiError("该账号同时用于粉丝群或直播，请在桌面端统一编辑名称和链接")
            if "url" in values:
                platform = account_registry.platform_of(values["url"])
                allowed = account_registry.allowed_modules(platform)
                if not platform or any(m not in allowed for m in account["modules"]):
                    raise ApiError("新链接不支持账号现有用途，请使用兼容的主页链接")
            return _result(account_registry.update_account(account_id, **values))
        return self._write(save)

    def module(self, payload: dict) -> dict:
        data = _payload(payload, ("id", "module", "enabled"),
                        ("id", "module", "enabled"))
        account_id = _text(data["id"], "账号标识")
        module, enabled = data["module"], data["enabled"]
        if (not isinstance(module, str) or module not in _EDITABLE_MODULES
                or type(enabled) is not bool):
            raise ValueError("用途参数无效，仅可设置音乐或网媒追踪")

        def save():
            self._account(account_id)
            return _result(account_registry.set_module(account_id, module, enabled))
        return self._write(save)

    def account_groups(self, payload: dict) -> dict:
        data = _payload(payload, ("id", "group_ids"), ("id", "group_ids"))
        account_id = _text(data["id"], "账号标识")
        gids = _gids(data["group_ids"])

        def save():
            self._account(account_id)
            return _result(account_registry.set_group(account_id, gids))
        return self._write(save)

    def move(self, payload: dict) -> dict:
        data = _payload(payload, ("id", "delta"), ("id", "delta"))
        account_id = _text(data["id"], "账号标识")
        delta = _delta(data["delta"])

        def save():
            self._account(account_id)
            return _result(account_registry.move_account(account_id, delta))
        return self._write(save)

    def group_save(self, payload: dict) -> dict:
        data = _payload(payload, ("gid", "name"), ("gid", "name"))
        gid = _gid(data["gid"])
        name = _text(data["name"], "组名", limit=120)
        return self._write(lambda: _result(account_registry.add_group(gid, name)))

    def group_delete(self, payload: dict) -> dict:
        data = _payload(payload, ("gid",), ("gid",))
        gid = _gid(data["gid"])

        def remove():
            account_registry.delete_group(gid)
            # The existing contract has no per-store result. The client must
            # re-read the overview before reporting the observed outcome.
            return {"ok": True}
        return self._write(remove)

    def group_move(self, payload: dict) -> dict:
        data = _payload(payload, ("gid", "delta"), ("gid", "delta"))
        gid = _gid(data["gid"])
        delta = _delta(data["delta"])
        return self._write(lambda: _result(account_registry.move_group(gid, delta)))

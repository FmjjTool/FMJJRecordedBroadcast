"""本机专用 Edge 目录和非凭据开关。配置路径不接受外部输入。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from .durable_io import atomic_write_json
from .native_media_directory import locked_directory


PROFILE = "FMJJPassword"
EXTENSION_ID = "mfbcdcnpokpoajjciilocoachedjkima"
DIRECTORY = Path("FengMingToolbox") / "iCloudLogin"
_SETTING = "enabled.json"


class ICloudLoginError(RuntimeError):
    """只包含可直接显示的固定提示。"""


def _root():
    from .windows_application_environment import application_process_environment

    local = application_process_environment()["LOCALAPPDATA"]
    return Path(local) / DIRECTORY


def _read(directory):
    try:
        with directory.file(_SETTING) as stream:
            raw = stream.read(6)
    except FileNotFoundError:
        return False
    if raw not in (b"true", b"false"):
        raise ICloudLoginError("iCloud 密码设置格式异常，请检查本机配置。")
    return raw == b"true"


def enabled() -> bool:
    try:
        root = _root()
        try:
            with locked_directory(root) as directory:
                return _read(directory)
        except FileNotFoundError:
            return False
    except ICloudLoginError:
        raise
    except Exception:
        raise ICloudLoginError("无法安全读取 iCloud 密码设置，请检查本机目录。") from None


@contextmanager
def _exclusive(directory):
    # 以相对目录句柄独占打开，拒绝重解析点、硬链接和并发写入。
    with directory.native.opened("session.lock", directory.handle, directory=False,
                                 create=True, write=True):
        yield


def set_enabled(value: bool) -> None:
    if type(value) is not bool:
        raise ICloudLoginError("iCloud 密码开关值无效。")
    try:
        with locked_directory(_root(), create=True) as directory, _exclusive(directory):
            if _read(directory) != value:
                atomic_write_json(directory.path / _SETTING, value)
    except ICloudLoginError:
        raise
    except Exception:
        raise ICloudLoginError("无法保存设置，请关闭专用 Edge 并检查目录权限。") from None


def _check_user_data_policy():
    # Edge 的强制 UserDataDir 策略优先于启动参数。拒绝在重定向下启动。
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Policies\Microsoft\Edge", 0,
                                winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
                winreg.QueryValueEx(key, "UserDataDir")
        except FileNotFoundError:
            continue
        raise ICloudLoginError("系统策略指定了 Edge 数据目录，无法创建独立配置。")


@contextmanager
def profile(*, setup: bool):
    """整个驱动生命周期持有目录与互斥锁，禁止配置与登录争用同一份资料。"""
    if type(setup) is not bool:
        raise ICloudLoginError("专用 Edge 窗口类型无效。")
    try:
        _check_user_data_policy()
        with locked_directory(_root(), create=setup) as directory, _exclusive(directory):
            if not _read(directory) and not setup:
                raise ICloudLoginError("尚未勾选「使用 iCloud 密码」。")
            data = directory.path / "User Data"
            with (locked_directory(data, create=setup) as user_data,
                  locked_directory(data / PROFILE, create=setup) as account):
                user_data.check("Local State", missing_ok=True)
                account.check("Secure Preferences", missing_ok=True)
                if not account.check("Preferences", missing_ok=setup):
                    # 仅初始化新配置，不修改已有首选项或替用户授予扩展权限。
                    account.publish_bytes("Preferences", (
                        b'{"signin":{"allowed":false,"allowed_on_next_startup":false},'
                        b'"credentials_enable_service":false,"profile":{"password_manager_enabled":false}}'
                    ), 512)
                # 仅检查商店安装目录。启用状态和授权仍由 Edge 管理。
                try:
                    with locked_directory(account.path / "Extensions" / EXTENSION_ID):
                        pass
                except FileNotFoundError:
                    if not setup:
                        raise
                yield data
    except ICloudLoginError:
        raise
    except FileNotFoundError:
        raise ICloudLoginError("请先点「配置扩展」，在专用 Edge 中添加 iCloud 密码。") from None
    except Exception:
        raise ICloudLoginError("专用 Edge 正在使用或目录不可用，请关闭专用窗口后重试。") from None

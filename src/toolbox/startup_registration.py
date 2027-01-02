"""Windows 开机自动启动（当前用户注册表 Run 启动项）。

唯一写入方：HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run 下 VALUE_NAME 的值，
以及启用时清理同名 StartupApproved 禁用标记。注册表位置、值名与启动命令全部固定，
命令只按当前运行入口（打包 exe 或源码 main.py）生成，不接受外部传入路径、命令或
注册表位置；写入或删除后都重新读取核对再报告成功。
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from toolbox.config_manager import get_app_root
from version import APP_NAME

RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run")
VALUE_NAME = APP_NAME
_MAX_COMMAND_LENGTH = 260


class StartupError(RuntimeError):
    """开机自启用例的可展示错误（消息不含路径、堆栈或敏感信息）。"""


@dataclass(frozen=True)
class StartupStatus:
    """开机自启的系统真实状态（供桌面设置页展示）。"""

    supported: bool
    known: bool
    enabled: bool
    entry_present: bool = False
    blocked_by_windows: bool = False
    stale: bool = False
    error: str = ""


def _checked_file(path: Path, suffix: str, label: str) -> Path:
    text = str(path)
    if not path.is_absolute() or '"' in text or any(ord(ch) < 32 for ch in text):
        raise StartupError(f"无法生成开机启动命令：{label}路径无效。")
    if path.suffix.lower() != suffix:
        raise StartupError(f"无法生成开机启动命令：{label}不是受支持的文件。")
    try:
        if not path.is_file():
            raise StartupError(f"无法生成开机启动命令：找不到{label}。")
    except OSError:
        raise StartupError(f"无法生成开机启动命令：{label}无法访问。") from None
    return path


def _build_command(*, frozen: bool, executable: str, app_root: Path) -> str:
    if not executable:
        raise StartupError("无法生成开机启动命令：程序文件路径不可用。")
    if frozen:
        exe = _checked_file(Path(executable), ".exe", "程序文件")
        command = f'"{exe}"'
    else:
        exe_path = Path(executable)
        # 源码方式安装运行若由控制台解释器拉起，登录时改用同目录的无窗口版本。
        if exe_path.name.lower() == "python.exe":
            windowed = exe_path.with_name("pythonw.exe")
            try:
                if windowed.is_file():
                    exe_path = windowed
            except OSError:
                pass
        exe = _checked_file(exe_path, ".exe", "程序文件")
        script = _checked_file(app_root / "main.py", ".py", "主程序入口 main.py")
        command = f'"{exe}" "{script}"'
    if len(command) > _MAX_COMMAND_LENGTH:
        raise StartupError("无法生成开机启动命令：程序路径过长，Windows 启动项无法保存。")
    return command


def build_launch_command() -> str:
    """按当前运行入口生成开机启动命令行。"""
    return _build_command(
        frozen=bool(getattr(sys, "frozen", False)),
        executable=sys.executable or "",
        app_root=get_app_root(),
    )


def _load_winreg():
    if sys.platform != "win32":
        raise StartupError("无法设置开机自启：仅支持 Windows 系统。")
    try:
        import winreg
    except ImportError:
        raise StartupError("无法设置开机自启：当前环境缺少 Windows 注册表接口。") from None
    return winreg


def _read_entry(winreg):
    """读取本软件的 Run 值；注册表键或值不存在视为未登记，其它错误向上抛出。"""
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_SUBKEY, 0,
                winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
            try:
                value, value_type = winreg.QueryValueEx(key, VALUE_NAME)
            except FileNotFoundError:
                return False, None, None
    except FileNotFoundError:
        return False, None, None
    return True, value, value_type


def _approved_disabled(winreg) -> bool:
    """Windows 启动设置（StartupApproved）是否把本软件标记为禁用。"""
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, APPROVED_SUBKEY, 0,
                winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
            try:
                value, _value_type = winreg.QueryValueEx(key, VALUE_NAME)
            except FileNotFoundError:
                return False
    except FileNotFoundError:
        return False
    # 12 字节二进制记录：首字节奇数（通常 0x03）为禁用，偶数（0x02 / 0x06）或不存在为启用。
    return isinstance(value, (bytes, bytearray)) and bool(value) and (value[0] & 1) == 1


def query_status() -> StartupStatus:
    """只读查询当前用户开机自启的真实状态，不写注册表。"""
    try:
        winreg = _load_winreg()
    except StartupError as exc:
        return StartupStatus(
            supported=False, known=False, enabled=False, error=str(exc))

    try:
        expected = build_launch_command()
    except StartupError:
        expected = ""

    try:
        present, value, value_type = _read_entry(winreg)
        blocked = _approved_disabled(winreg) if present else False
    except OSError:
        return StartupStatus(
            supported=True, known=False, enabled=False,
            error="读取开机自启状态失败：系统启动项无法访问，请检查权限后重试。")

    matches = (
        bool(expected) and present and value_type == winreg.REG_SZ
        and isinstance(value, str) and value == expected)
    stale = bool(present and not matches)
    enabled = bool(matches and not blocked)
    return StartupStatus(
        supported=True, known=True, enabled=enabled,
        entry_present=bool(present), blocked_by_windows=blocked,
        stale=stale, error="")


def _delete_entry(winreg) -> None:
    access = winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_SUBKEY, 0, access) as key:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        return


def _clear_windows_block(winreg) -> None:
    access = winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED_SUBKEY, 0, access) as key:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        return
    except OSError:
        raise StartupError(
            "保存开机自启设置失败：无法解除 Windows 启动设置中的禁用状态，请检查后重试。") from None


def set_enabled(enabled: bool) -> tuple[bool, str]:
    """开启或关闭当前用户的开机自启；写入后读回核对，成功才返回 True。"""
    want = bool(enabled)
    try:
        winreg = _load_winreg()
    except StartupError as exc:
        return False, str(exc)

    try:
        if want:
            command = build_launch_command()
            access = (winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
                      | winreg.KEY_WOW64_64KEY)
            with winreg.CreateKeyEx(
                    winreg.HKEY_CURRENT_USER, RUN_SUBKEY, 0, access) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
            _clear_windows_block(winreg)
        else:
            command = ""
            _delete_entry(winreg)
    except StartupError as exc:
        return False, str(exc)
    except PermissionError:
        return False, "保存开机自启设置失败：没有修改系统启动项的权限，请检查后重试。"
    except OSError:
        return False, "保存开机自启设置失败：系统启动项不可写，请稍后重试。"

    try:
        present, value, value_type = _read_entry(winreg)
        blocked = _approved_disabled(winreg) if (want and present) else False
    except OSError:
        if want:
            return False, "设置开机自启失败：写入后无法读取核对，请重新打开本页确认状态。"
        return False, "关闭开机自启失败：删除后无法读取核对，请重新打开本页确认状态。"

    if want:
        if not (present and value_type == winreg.REG_SZ
                and isinstance(value, str) and value == command):
            return False, "设置开机自启失败：写入后未能核对生效，请重新打开本页确认状态后重试。"
        if blocked:
            return False, "设置开机自启失败：Windows 启动设置仍将该启动项标记为禁用，请在系统启动设置中检查后重试。"
        return True, "已开启开机自动启动"
    if present:
        return False, "关闭开机自启失败：启动项删除后仍然存在，请重新打开本页确认状态后重试。"
    return True, "已关闭开机自动启动"

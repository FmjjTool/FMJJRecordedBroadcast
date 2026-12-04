"""统一浏览器层：全应用 Playwright launch 的唯一入口。

体积方案（安装包优化 2026-09-05）：
- 安装包不再携带任何浏览器内核（原 QtWebEngine 由内嵌登录页承担、
  Playwright headless shell 226MB 改为按需下载）。
- 当前启动优先级：系统 Edge → 系统 Chrome。
- 本地 headless shell 尚缺独立发布者完整性清单，暂停下载和未验证缓存执行。
- 所有调用经 browser_process 的受控驱动上下文；驱动使用独立环境，
  系统浏览器使用明确的程序路径，不改共享进程环境。
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

# 仅允许系统渠道；不能执行未验证的旧缓存。
_CHANNELS = ("msedge", "chrome")
_LAUNCH_ARGS = frozenset({
    "--disable-blink-features=AutomationControlled", "--disable-notifications",
    "--no-proxy-server", "--disable-dev-shm-usage", "--mute-audio",
})
_LAUNCH_TIMEOUT_MS = 30000

# 下载来源须先有固定版本与独立摘要；当前未通过验收。
_DOWNLOAD_HOSTS = ()  # No mirror or moving browser archive is a trust source.

_APP_DIR_NAME = "FengMingToolbox"


def browsers_dir() -> Path:
    """Playwright 内核目录：FULL 版优先包内 browsers/，否则用户 LocalAppData。

    包内内核只读即可（浏览器用户数据由 Playwright 放临时目录），
    因此安装在 Program Files 下也能直接使用。
    """
    from toolbox import edition

    bundled = edition.bundled_dir("browsers")
    if getattr(sys, "frozen", False) and bundled.is_dir():
        return bundled
    base = Path(os.environ.get("LOCALAPPDATA", "")) or (Path.home() / "AppData" / "Local")
    return base / _APP_DIR_NAME / "browsers"


def ensure_env() -> None:
    """Compatibility no-op: the owned context builds each driver's environment.

    Never mutate the shared parent environment while another browser operation
    may be starting. Unverified downloaded browser caches remain disabled.
    """


def _selected_system_executable(owner, channel):
    relative = {'msedge': ('Microsoft', 'Edge', 'Application', 'msedge.exe'),
                'chrome': ('Google', 'Chrome', 'Application', 'chrome.exe')}[channel]
    for key in ('LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)'):
        base = owner.environment.get(key)
        if base:
            candidate = Path(base).joinpath(*relative)
            if candidate.is_file():
                return owner.pin_browser(candidate)
    return None


def launch(p, headless: bool = True, **kwargs):
    """按 Edge → Chrome 顺序启动，未知来源的本地内核明确拒绝。

    仅接收已审查的 args 和有限正 timeout（最多 30000 毫秒）。旧调用方的
    精确 --no-sandbox token 在此兼容转换并丢弃，实际启动始终开启沙箱，
    调用方不能通过 kwargs 或其它参数关闭。每次渠道尝试使用独立参数副本。
    """
    from .component_trust import ComponentTrustError
    if type(headless) is not bool or any(key not in {"args", "timeout"} for key in kwargs):
        raise ComponentTrustError("浏览器启动参数不在已审查范围内，已停止操作") from None
    args = kwargs.get("args", [])
    if type(args) not in (list, tuple):
        raise ComponentTrustError("浏览器启动参数不在已审查范围内，已停止操作") from None
    args = tuple(args)
    if any(type(arg) is not str or (arg not in _LAUNCH_ARGS and arg != "--no-sandbox")
           for arg in args):
        raise ComponentTrustError("浏览器启动参数不在已审查范围内，已停止操作") from None
    args = tuple(arg for arg in args if arg != "--no-sandbox")
    timeout = kwargs.get("timeout", _LAUNCH_TIMEOUT_MS)
    if type(timeout) not in (int, float) or not 0 < timeout <= _LAUNCH_TIMEOUT_MS:
        raise ComponentTrustError("浏览器启动超时不在已审查范围内，已停止操作") from None
    from .browser_process import _DriverOwner
    transport = getattr(p, '_fmjj_driver_transport', None)
    owner = getattr(transport, 'owner', None)
    if (not isinstance(owner, _DriverOwner) or owner.done.is_set()
            or owner.stop_requested.is_set() or owner.reason is not None):
        raise ComponentTrustError("浏览器驱动未建立受控生命周期，已停止操作") from None
    for ch in _CHANNELS:
        try:
            executable = _selected_system_executable(owner, ch)
        except Exception:
            raise ComponentTrustError("系统浏览器程序无法安全固定，已停止操作") from None
        if executable is None:
            continue
        try:
            return p.chromium.launch(
                headless=headless, channel=ch, executable_path=executable,
                chromium_sandbox=True,
                args=list(args), timeout=timeout,
            )
        except Exception:  # noqa: BLE001 - 仅在系统渠道间降级，不暴露底层参数
            continue
    raise ComponentTrustError("系统 Edge / Chrome 启动失败，未验证的采集内核不可执行，已停止操作") from None


def _driver_paths() -> tuple[Path, Path] | None:
    """返回 (node.exe, cli.js)；playwright 打包结构异常时返回 None。"""
    try:
        import playwright
        pkg = Path(playwright.__file__).resolve().parent
    except Exception:
        return None
    node = pkg / "driver" / "node.exe"
    cli = pkg / "driver" / "package" / "cli.js"
    if node.is_file() and cli.is_file():
        return node, cli
    return None


def headless_shell_installed() -> bool:
    """Unverified legacy caches are not reported as trusted installed components."""
    return False


def headless_shell_dirs() -> list[Path]:
    """本地下载的 Playwright headless shell 目录（不含系统 Edge/Chrome）。"""
    base = browsers_dir()
    if not base.is_dir():
        return []
    return [path for path in base.glob("chromium_headless_shell-*")
            if path.is_dir() and not path.is_symlink()]


def headless_shell_size() -> int:
    total = 0
    for folder in headless_shell_dirs():
        for path in folder.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


def uninstall_headless_shell() -> tuple[bool, int, str]:
    """只删除用户目录下下载的采集内核；系统 Edge/Chrome 与 FULL 内置不处理。"""
    from toolbox import edition

    base = browsers_dir().resolve()
    if getattr(sys, "frozen", False):
        try:
            if base == edition.bundled_dir("browsers").resolve():
                return False, 0, "FULL 版内置采集引擎不可卸载"
        except Exception:
            pass
    folders = headless_shell_dirs()
    if not folders:
        return False, 0, "未下载本地采集引擎"
    freed = 0
    failed = ""
    for folder in folders:
        try:
            folder = folder.resolve()
            if folder.parent != base or not folder.name.startswith("chromium_headless_shell-"):
                continue
            size = sum(path.stat().st_size for path in folder.rglob("*")
                       if path.is_file())
            shutil.rmtree(folder)
            freed += size
        except OSError as exc:
            failed = str(exc)
    if failed:
        return False, freed, f"部分内核文件无法删除（可能正在使用）：{failed}"
    return True, freed, "已卸载本地采集引擎，可重新下载"


def download_headless_shell(log=None) -> bool:
    """Fail closed until the browser archive has an independent publisher pin."""
    from .component_assets import require_browser_assets
    from .component_trust import ComponentTrustError
    try:
        require_browser_assets()
    except ComponentTrustError as exc:
        if log:
            log(str(exc))
        return False
    if log:
        log("采集内核尚未通过完整性验收，已停止下载")
    return False


def detect() -> dict:
    """检测浏览器环境（设置页「浏览器环境」展示用，不启动浏览器）。"""
    import winreg

    result = {"edge": None, "chrome": None, "shell": headless_shell_installed()}
    # Edge/Chrome 固定注册表位置取版本（不 launch，毫秒级）
    keys = {
        "edge": (r"SOFTWARE\Microsoft\Edge\BLBeacon", "version"),
        "chrome": (r"SOFTWARE\Google\Chrome\BLBeacon", "version"),
    }
    for name, (subkey, value) in keys.items():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                result[name] = winreg.QueryValueEx(k, value)[0]
        except OSError:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as k:
                    result[name] = winreg.QueryValueEx(k, value)[0]
            except OSError:
                result[name] = None
    return result

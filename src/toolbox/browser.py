"""统一浏览器层：全应用 Playwright launch 的唯一入口。

体积方案（安装包优化 2026-09-05）：
- 安装包不再携带任何浏览器内核（原 QtWebEngine 由内嵌登录页承担、
  Playwright headless shell 226MB 改为按需下载）。
- 当前启动优先级：系统 Edge → 系统 Chrome。
- 本地 headless shell 尚缺独立发布者完整性清单，暂停下载和未验证缓存执行。
- 打包态下 playwright/_impl/_transport.py 会强制 PLAYWRIGHT_BROWSERS_PATH=0
  （只查 exe 旁 driver/package/.local-browsers，见项目记忆 4a48a57），
  本模块在 launch 前统一改为用户目录，headless shell 下载后即可被第 3 级命中。
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

# 第三级仅作明确阻断；不能执行未验证的旧缓存。
_CHANNELS = ["msedge", "chrome", None]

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
    """frozen 态把 playwright 浏览器查找目录指向用户目录（幂等）。

    必须在 sync_playwright() 启动前调用；transport 的 env 是启动 driver 进程时
    快照的，事后设置不生效。
    """
    if getattr(sys, "frozen", False):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir())


def launch(p, headless: bool = True, **kwargs):
    """按 Edge → Chrome 顺序启动，未知来源的本地内核明确拒绝。

    参数与 playwright.chromium.launch 一致（args/timeout/proxy 等透传）。
    三级全失败时抛出最后一次的异常（调用方原有的 except 分支照常工作）。
    """
    from .component_trust import ComponentTrustError
    if any(key in kwargs for key in ("executable_path", "channel", "env", "ignore_default_args")):
        raise ComponentTrustError("浏览器启动参数不能替换可信启动路径，已停止操作")
    args = kwargs.get("args", [])
    if not isinstance(args, (list, tuple)) or any(
            not isinstance(arg, str) or arg not in {
                "--disable-blink-features=AutomationControlled", "--disable-notifications",
                "--no-proxy-server", "--no-sandbox", "--disable-dev-shm-usage", "--mute-audio"}
            for arg in args):
        raise ComponentTrustError("浏览器启动参数不在已审查范围内，已停止操作")
    ensure_env()
    last_err: Exception | None = None
    for ch in _CHANNELS:
        try:
            kw = dict(kwargs)
            if ch:
                kw["channel"] = ch
            else:
                from .component_assets import require_browser_assets
                require_browser_assets()
            return p.chromium.launch(headless=headless, **kw)
        except Exception as e:  # noqa: BLE001 - 逐级降级，最终抛出
            last_err = e
    raise last_err  # type: ignore[misc]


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

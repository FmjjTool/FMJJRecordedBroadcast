"""桌面登录专用 Edge。保留扩展配置，平台登录使用原生 InPrivate 窗口。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

from .icloud_profile import (DIRECTORY, EXTENSION_ID, PROFILE, ICloudLoginError, enabled,
                             profile, set_enabled)

__all__ = ["ICloudLoginError", "enabled", "set_enabled", "configure", "login_browser"]

_STORE = "https://microsoftedge.microsoft.com/addons/detail/icloud-passwords/" + EXTENSION_ID
_MANAGER = "edge://extensions/"
_STORE_LOCATIONS = ("FROM_MICROSOFT_STORE", "FROM_STORE")
_SETUP_SECONDS = 15 * 60


def _launch(p, data: Path, setup: bool, *, pins: ExitStack):
    from .browser import _selected_system_executable
    from .browser_process import _DriverOwner
    from .windows_executable import pinned_executable

    owner = getattr(getattr(p, "_fmjj_driver_transport", None), "owner", None)
    if (type(setup) is not bool or not isinstance(owner, _DriverOwner) or owner.done.is_set()
            or owner.stop_requested.is_set() or owner.reason is not None
            or data != Path(owner.environment["LOCALAPPDATA"]) / DIRECTORY / "User Data"):
        raise ICloudLoginError("无法确认专用 Edge 的启动环境。")
    executable = _selected_system_executable(owner, "msedge")
    if not executable:
        raise ICloudLoginError("未找到系统 Microsoft Edge，请安装后重试。")
    # 此 Edge 通过系统命令解释器启动原生消息主机。只给浏览器添加受控路径，
    # 不继承父进程的 COMSPEC，不修改共享驱动；固定文件直到整个驱动退出。
    env = {k: v for k, v in owner.environment.items() if not k.startswith("PW_")}
    try:
        command = Path(env["SYSTEMROOT"]) / "System32" / "cmd.exe"
        env["COMSPEC"] = pins.enter_context(pinned_executable(command, allow_hardlinks=True))
    except Exception:
        raise ICloudLoginError("无法安全启动 Edge 本机通信，请检查 Windows 系统组件。") from None
    args = ["--profile-directory=" + PROFILE, "--disable-sync", "--disable-background-mode"]
    if not setup:
        # Edge 的原生 InPrivate 才能让扩展后台按标签页 ID 回传消息。
        # Playwright new_context() 创建的另一种临时窗口无法完成此回传。
        args.extend(("--no-proxy-server", "--inprivate"))
    # 仅专用配置允许 Edge 加载已安装的扩展。使用受控驱动管道，无调试端口。
    return p.chromium.launch_persistent_context(
        str(data), channel="msedge", executable_path=executable, headless=False,
        chromium_sandbox=True, no_viewport=True, timeout=30000, args=args, env=env,
        ignore_default_args=["--disable-extensions", "--password-store=basic",
                             "--use-mock-keychain", "--disable-component-update",
                             "--disable-background-networking"],
    )


@contextmanager
def _edge(*, setup: bool):
    with profile(setup=setup) as data:
        try:
            from .browser_process import sync_playwright

            timeout = _SETUP_SECONDS + 60 if setup else 7200
            with ExitStack() as pins, sync_playwright(timeout=timeout) as p:
                base = _launch(p, data, setup, pins=pins)
                try:
                    if len(base.pages) != 1 or base.pages[0].url != "about:blank":
                        raise ICloudLoginError("专用 Edge 启动页异常，已停止打开登录页。")
                    page = base.pages[0]
                    page.goto("edge://version/", timeout=8000)
                    actual = page.locator("#profile_path").text_content(timeout=3000)
                    if page.url != "edge://version/" or not actual or Path(actual.strip()) != data / PROFILE:
                        raise ICloudLoginError("Edge 未使用专用配置，已停止打开登录页。")
                    yield base
                finally:
                    if base.browser.is_connected():
                        base.close()
        except ICloudLoginError:
            raise
        except ImportError:
            raise ICloudLoginError("缺少浏览器组件，请在「全局设置」中检测依赖。") from None
        except Exception:
            raise ICloudLoginError("无法使用专用 Edge，请检查浏览器和扩展，或取消勾选「使用 iCloud 密码」。") from None


# 在 Edge 自己的管理页只查询固定 ID。isEnabled 表示开关是否可改，
# 实际授权是 isActive。既不依赖界面语言、控件树，也不请求扩展内部数据。
_READ_EXTENSION = """id => new Promise(resolve => {
    if (location.origin !== 'edge://extensions' || location.pathname !== '/' ||
        typeof globalThis.chrome?.developerPrivate?.getExtensionInfo !== 'function') {
        resolve(null);
        return;
    }
    const timer = setTimeout(() => resolve(null), 700);
    chrome.developerPrivate.getExtensionInfo(id, info => {
        clearTimeout(timer);
        const error = chrome.runtime.lastError;
        if (error || !info) {
            resolve(error?.message?.startsWith('No such extension found') ? 'missing' : null);
            return;
        }
        resolve({id: info.id, state: info.state, type: info.type,
                 location: info.location, allowed: info.incognitoAccess?.isActive});
    });
})"""

_HINTS = {
    "missing": "请在「配置扩展」中添加 Apple 官方的 iCloud 密码扩展。",
    "source": "无法确认 iCloud 密码扩展来源，请在专用 Edge 中检查是否为商店官方版本。",
    "disabled": "iCloud 密码扩展已停用，请在「配置扩展」中启用。",
    "private": "iCloud 密码扩展已启用，请在「配置扩展」中打开「在 InPrivate 中允许」。",
    "unknown": "无法确认 iCloud 密码扩展状态，请重新打开「配置扩展」检查后重试。",
}


def _manager_page(page) -> bool:
    url = urlsplit(page.url)
    return (url.scheme, url.netloc, url.path) == ("edge", "extensions", "/")


def _read_status(page) -> str:
    if not _manager_page(page):
        return "unknown"
    info = page.evaluate(_READ_EXTENSION, EXTENSION_ID)
    if not _manager_page(page):
        return "unknown"
    if info == "missing":
        return "missing"
    if not isinstance(info, dict) or info.get("id") != EXTENSION_ID:
        return "unknown"
    if info.get("type") != "EXTENSION" or info.get("location") not in _STORE_LOCATIONS:
        return "source"
    if info.get("state") == "DISABLED":
        return "disabled"
    if info.get("state") != "ENABLED" or type(info.get("allowed")) is not bool:
        return "unknown"
    return "ready" if info["allowed"] else "private"


def _extension_status(page, stop=None) -> str:
    """启动时扩展可能尚未加载。只重查本机元数据，不使用上一次授权。"""
    try:
        page.goto(_MANAGER, wait_until="domcontentloaded", timeout=8000)
        for delay in (0, 100, 200, 400, 800):
            if stop is not None and stop.is_set():
                return "unknown"
            if delay:
                page.wait_for_timeout(delay)
            status = _read_status(page)
            if status in ("ready", "source") or not _manager_page(page):
                break
        return status
    except Exception:
        return "unknown"


def _store_url(url: str) -> bool:
    target = urlsplit(url)
    return (target.scheme == "https" and target.netloc == "microsoftedge.microsoft.com"
            and target.path.startswith("/addons/detail/")
            and target.path.rstrip("/").split("/")[-1] == EXTENSION_ID)


def configure(stop: threading.Event) -> None:
    """优先打开已安装扩展的详细信息，安装、授权和解锁全部留给用户。"""
    if not isinstance(stop, threading.Event):
        raise ICloudLoginError("无法控制专用 Edge 配置窗口。")
    if stop.is_set():
        return
    with _edge(setup=True) as base:
        if stop.is_set():
            return
        manager = base.pages[0]
        status = _extension_status(manager, stop)
        if stop.is_set():
            return
        try:
            if status == "missing":
                store = base.new_page()
                response = store.goto(_STORE, wait_until="commit", timeout=20000)
                if not response or not response.ok or not _store_url(response.url):
                    raise ICloudLoginError("无法确认 Edge 加载项商店页面，请检查网络后重试。")
            elif status != "unknown":
                manager.goto(_MANAGER + "?id=" + EXTENSION_ID, timeout=8000)
        except ICloudLoginError:
            raise
        except Exception:
            if stop.is_set() or not base.browser.is_connected():
                return
            if status != "missing":
                raise ICloudLoginError("无法打开扩展详细信息，请重新打开「配置扩展」。") from None
            raise ICloudLoginError("无法打开 Edge 加载项商店，请检查网络后重试。") from None
        deadline = time.monotonic() + _SETUP_SECONDS
        while not stop.is_set() and base.browser.is_connected() and base.pages:
            if time.monotonic() >= deadline:
                raise ICloudLoginError("专用 Edge 配置已超时，请重新打开。")
            current = base.pages[0]
            try:
                current.wait_for_timeout(200)
            except Exception:
                if base.browser.is_connected() and current in base.pages and not stop.is_set():
                    raise


@contextmanager
def login_browser(platform: str, stop: threading.Event):
    """复用通过检查的首个私密页，不另开上下文或切换到普通配置。"""
    from .icloud_window import LoginWindow, login_hosts

    login_hosts(platform)
    if not isinstance(stop, threading.Event) or stop.is_set():
        raise ICloudLoginError("已取消专用 Edge 登录。")
    with _edge(setup=False) as base:
        page = base.pages[0]
        status = _extension_status(page, stop)
        if status != "ready":
            raise ICloudLoginError(_HINTS[status])
        if stop.is_set() or base.pages != [page] or not _manager_page(page):
            raise ICloudLoginError("无法确认专用 Edge 登录页，请关闭多余标签后重试。")
        page.goto("about:blank", timeout=5000)
        if base.pages != [page]:
            raise ICloudLoginError("专用 Edge 登录页已更换，请重新打开浏览器登录。")
        yield LoginWindow(base, platform, stop)

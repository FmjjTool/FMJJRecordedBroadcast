"""软件更新：从 GitHub Releases 检查新版本、下载安装包、校验 SHA256、静默安装。

设计约束：
- 只有「安装版」才允许自动安装：读注册表 HKLM/HKCU\\Software\\FengMingToolbox 的
  InstallPath，与当前 sys.executable 所在目录比对。绿色版 / 源码运行只提示手动下载，
  否则安装器会在 Program Files 里再装出第二套程序。
- 程序常驻托盘，关闭主窗口只是隐藏，exe 仍被占用。因此安装前必须真正退出进程，
  由固定系统 PowerShell 等待进程句柄退出后再运行安装器，安装器负责拉起新版本。
- 发布流程（build.py）会在 dist/installer 生成 SHA256SUMS.txt，需一并上传到 Release；
  下载后强校验，Release 缺校验文件时不走自动安装。
"""

from __future__ import annotations

import hashlib
import base64
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

REPO = "FmjjTool/FMJJRecordedBroadcast"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
INSTALL_REG_KEY = r"Software\FengMingToolbox"
SETUP_PREFIX = "FengMingToolbox_Setup_"
FULL_SETUP_PREFIX = "FengMingToolbox_Full_Setup_"
SHA_SUMS_NAME = "SHA256SUMS.txt"
CHECK_INTERVAL = 24 * 3600  # 启动静默检查的最小间隔（秒）
_verified_installers: dict[str, str] = {}  # Only this process's verified downloads.
_RELEASE_HOSTS = frozenset({
    "api.github.com", "github.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
_MAX_RELEASE_REDIRECTS = 3
_MAX_RELEASE_METADATA_BYTES = 2 * 1024 * 1024
_MAX_RELEASE_ASSET_BYTES = 16 * 1024 ** 3
_MAX_RELEASE_ASSETS = 512
_MAX_UPDATE_TIMEOUT_SECONDS = 2 * 60 * 60
_DEFAULT_DOWNLOAD_TOTAL_SECONDS = 30 * 60
_MAX_UPDATE_BYTES_PER_SECOND = 64 * 1024 * 1024
_PROXY_KEYS = frozenset({"http", "https"})
_TAG_PATTERN = re.compile(r"v?[0-9]+(?:[.][0-9]+){0,3}(?:[-+][A-Za-z0-9.-]{1,64})?$")
_ASSET_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,179}[.]exe$")


class UpdateError(RuntimeError):
    """检查 / 下载 / 校验失败，message 直接展示给用户。"""


@dataclass
class ReleaseInfo:
    version: str                 # 规范化版本号，如 3.0.2
    tag: str
    name: str
    notes: str
    page_url: str
    asset_name: str              # 安装包文件名
    asset_url: str
    asset_size: int = 0
    sha_name: str = ""           # 校验文件名（空 = 该 Release 未提供）
    sha_url: str = ""
    published_at: str = ""
    assets: list = field(default_factory=list)

    @property
    def size_text(self) -> str:
        if self.asset_size <= 0:
            return "未知大小"
        return f"{self.asset_size / 1024 / 1024:.1f} MB"


# ==================== 版本比较 ====================

def parse_version(text: str) -> tuple:
    """'v3.0.10' → (3, 0, 10)；取数字段，忽略前后缀与预发布标记。"""
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in nums[:4]) if nums else ()


def is_newer(remote: str, current: str) -> bool:
    """按数字段比较（避免 3.0.10 被判成小于 3.0.9）。"""
    r, c = parse_version(remote), parse_version(current)
    if not r:
        return False
    width = max(len(r), len(c))
    return r + (0,) * (width - len(r)) > c + (0,) * (width - len(c))


# ==================== 查询 Release ====================

def _session_headers(current: str) -> dict:
    if not isinstance(current, str) or not re.fullmatch(r"[0-9A-Za-z.+_-]{1,64}", current):
        raise UpdateError("更新版本信息无效")
    return {
        "User-Agent": f"FengMingToolbox/{current} (+{RELEASES_PAGE})",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "identity",
    }


def _validate_edition(value: str) -> str:
    if value not in ('standard', 'full'):
        raise UpdateError('更新版本形态无效，已停止操作')
    return value


def _validate_tag(value: str) -> str:
    if (not isinstance(value, str) or not value.isascii()
            or not _TAG_PATTERN.fullmatch(value) or not parse_version(value)):
        raise UpdateError('GitHub Release 版本号无效')
    return value


def _pick_setup_asset(assets: Iterable[dict], edition: str = 'standard') -> Optional[dict]:
    edition = _validate_edition(edition)
    prefix = FULL_SETUP_PREFIX if edition == 'full' else SETUP_PREFIX
    found = []
    for asset in assets:
        name = asset.get('name')
        if isinstance(name, str) and name.startswith(prefix) and name.lower().endswith('.exe'):
            found.append(asset)
    if len(found) > 1:
        raise UpdateError('GitHub Release 含多个匹配安装包，已停止操作')
    return found[0] if found else None


def _pick_sha_asset(assets: Iterable[dict]) -> Optional[dict]:
    found = []
    for asset in assets:
        name = asset.get('name')
        if isinstance(name, str) and (name.casefold() == SHA_SUMS_NAME.casefold()
                                     or name.casefold().endswith('.sha256')):
            found.append(asset)
    if len(found) > 1:
        raise UpdateError('GitHub Release 含多个校验文件，已停止操作')
    return found[0] if found else None


def _validate_release_url(value: str) -> str:
    """Accept only fixed repository API/download paths or GitHub asset CDNs."""
    try:
        if (not isinstance(value, str) or not value or len(value) > 16384
                or not value.isascii()
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
                or chr(92) in value or chr(35) in value):
            raise ValueError
        parts = urlsplit(value)
        host = (parts.hostname or '').lower()
        port = parts.port
        decoded = unquote(parts.path)
        if (parts.scheme.lower() != 'https' or host not in _RELEASE_HOSTS
                or parts.username is not None or parts.password is not None
                or parts.fragment or port not in (None, 443)
                or chr(92) in decoded
                or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
                or any(p in ('.', '..') for p in decoded.split('/'))):
            raise ValueError
        if host == 'api.github.com':
            if parts.path != f'/repos/{REPO}/releases/latest' or parts.query:
                raise ValueError
        elif host == 'github.com':
            prefix = f'/{REPO}/releases/download/'
            if not parts.path.startswith(prefix) or parts.query:
                raise ValueError
        elif not parts.path.startswith('/'):
            raise ValueError
        return urlunsplit(('https', host, parts.path, parts.query, ''))
    except (TypeError, ValueError):
        raise UpdateError('更新来源不是受信任的 GitHub HTTPS 地址') from None


def _validate_asset_name(value: str, edition: str = 'standard') -> str:
    edition = _validate_edition(edition)
    if not isinstance(value, str) or not _ASSET_NAME_PATTERN.fullmatch(value):
        raise UpdateError('GitHub 安装包文件名无效')
    prefix = FULL_SETUP_PREFIX if edition == 'full' else SETUP_PREFIX
    if not value.startswith(prefix):
        raise UpdateError('GitHub 安装包文件名与当前版本形态不符')
    return value


def _validate_sha_name(value: str) -> str:
    if (not isinstance(value, str) or len(value) > 255
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value)
            or not (value.casefold() == SHA_SUMS_NAME.casefold()
                    or value.casefold().endswith('.sha256'))):
        raise UpdateError('GitHub 校验文件名无效')
    return value


def _validate_release_asset_url(value: str, tag: str, name: str) -> str:
    tag = _validate_tag(tag)
    if not isinstance(name, str):
        raise UpdateError('GitHub Release 文件名无效')
    url = _validate_release_url(value)
    parts = urlsplit(url)
    expected_path = f'/{REPO}/releases/download/{tag}/{name}'
    if parts.hostname != 'github.com' or parts.path != expected_path or parts.query:
        raise UpdateError('GitHub Release 下载地址与固定版本或文件名不符')
    return url


def _validate_release_info(info: ReleaseInfo) -> tuple[str, str]:
    if not isinstance(info, ReleaseInfo):
        raise UpdateError('GitHub Release 信息无效')
    tag = _validate_tag(info.tag)
    if type(info.asset_size) is not int or not 0 < info.asset_size <= _MAX_RELEASE_ASSET_BYTES:
        raise UpdateError('GitHub 安装包大小超出安全范围')
    name = info.asset_name
    if not isinstance(name, str) or not name.startswith((SETUP_PREFIX, FULL_SETUP_PREFIX)):
        raise UpdateError('GitHub 安装包文件名与当前版本形态不符')
    edition = 'full' if name.startswith(FULL_SETUP_PREFIX) else 'standard'
    name = _validate_asset_name(name, edition)
    asset_url = _validate_release_asset_url(info.asset_url, tag, name)
    if not isinstance(info.sha_name, str) or not info.sha_name or not isinstance(info.sha_url, str) or not info.sha_url:
        raise UpdateError('该版本未提供 SHA256 校验文件，无法自动下载')
    sha_name = _validate_sha_name(info.sha_name)
    _validate_release_asset_url(info.sha_url, tag, sha_name)
    if not isinstance(info.version, str) or not re.fullmatch(r'[0-9A-Za-z.+_-]{1,64}', info.version):
        raise UpdateError('GitHub Release 版本信息无效')
    return edition, asset_url


def _validate_proxies(proxies) -> dict:
    if proxies is None:
        return {}
    if not isinstance(proxies, dict) or any(key not in _PROXY_KEYS for key in proxies):
        raise UpdateError('更新代理参数无效，已停止操作')
    result = {}
    for key, value in proxies.items():
        if not isinstance(value, str) or not value or not value.isascii():
            raise UpdateError('更新代理参数无效，已停止操作')
        try:
            parsed = urlsplit(value)
            port = parsed.port
            if (parsed.scheme.lower() not in ('http', 'https')
                    or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or parsed.fragment or parsed.query
                    or chr(35) in value
                    or parsed.path not in ('', '/')
                    or any(ord(char) <= 32 or ord(char) == 127 for char in value)
                    or (port is not None and not 1 <= port <= 65535)):
                raise ValueError
        except (TypeError, ValueError):
            raise UpdateError('更新代理参数无效，已停止操作') from None
        host = parsed.hostname.lower()
        authority = f'[{host}]' if ':' in host and not host.startswith('[') else host
        port_text = f':{port}' if port is not None else ''
        result[key] = f'{parsed.scheme.lower()}://{authority}{port_text}'
    return result


def _timeout_value(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise UpdateError('更新超时时限无效')
    try:
        value = float(timeout)
    except (OverflowError, TypeError, ValueError):
        raise UpdateError('更新超时时限无效') from None
    if not math.isfinite(value) or not 0 < value <= _MAX_UPDATE_TIMEOUT_SECONDS:
        raise UpdateError('更新超时时限无效')
    return value


def _deadline_after(timeout: float) -> float:
    return time.monotonic() + _timeout_value(timeout)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UpdateError('更新操作超过总时限，已停止操作')
    return remaining


def _request_timeout(deadline: float, connect_cap: float = 6.0,
                     read_cap: float = 30.0) -> tuple[float, float]:
    left = _remaining(deadline)
    return min(connect_cap, left), min(_timeout_value(read_cap), left)


def _check_cancel(cancel) -> None:
    if cancel is None:
        return
    try:
        if cancel.is_set():
            raise UpdateError('已取消下载')
    except UpdateError:
        raise
    except Exception:
        raise UpdateError('下载取消状态读取失败') from None


def _content_length(response, limit: int, expected: Optional[int] = None) -> Optional[int]:
    raw = response.headers.get('Content-Length')
    if raw is None:
        return None
    if not isinstance(raw, str) or not re.fullmatch(r'[0-9]{1,20}', raw):
        raise UpdateError('GitHub 响应长度无效')
    value = int(raw)
    if value > limit or (expected is not None and value != expected):
        raise UpdateError('GitHub 响应长度与安全范围不符')
    return value


def _require_response_type(response, accepted: set[str], label: str) -> None:
    value = response.headers.get('Content-Type')
    if not isinstance(value, str) or value.split(';', 1)[0].strip().lower() not in accepted:
        raise UpdateError(f'{label}响应类型无效，已停止操作')
    encoding = response.headers.get('Content-Encoding', 'identity')
    if not isinstance(encoding, str) or encoding.strip().lower() not in ('', 'identity'):
        raise UpdateError(f'{label}响应编码无效，已停止操作')


def _read_limited_response(response, limit: int, deadline: Optional[float] = None,
                           cancel=None) -> bytes:
    try:
        declared = _content_length(response, limit)
        body = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            _check_cancel(cancel)
            if deadline is not None:
                _remaining(deadline)
            if not chunk:
                continue
            if not isinstance(chunk, (bytes, bytearray, memoryview)) or len(body) + len(chunk) > limit:
                raise UpdateError('GitHub 响应超过安全上限')
            body.extend(chunk)
            if deadline is not None:
                _remaining(deadline)
        if declared is not None and len(body) != declared:
            raise UpdateError('GitHub 响应长度不完整')
        return bytes(body)
    except UpdateError:
        raise
    except Exception:
        raise UpdateError('GitHub 响应读取失败') from None


class _ResponseLease:
    def __init__(self, response, session):
        self._response = response
        self._session = session
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._response, name)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._response.close()
        finally:
            self._session.close()


def _release_get(url: str, *, headers: dict, timeout=None, proxies=None,
                 deadline: Optional[float] = None,
                 read_timeout: float = 30.0,
                 redirect_hosts: Optional[set[str]] = None):
    """GET a GitHub release resource with explicit proxy and redirect policy."""
    import requests

    current = _validate_release_url(url)
    checked_proxies = _validate_proxies(proxies)
    allowed_redirects = (redirect_hosts if redirect_hosts is not None
                         else _RELEASE_HOSTS - {'api.github.com'})
    for hop in range(_MAX_RELEASE_REDIRECTS + 1):
        session = requests.Session()
        session.trust_env = False
        try:
            request_timeout = (_request_timeout(deadline, read_cap=read_timeout)
                               if deadline is not None else timeout)
            response = session.get(current, headers=headers, timeout=request_timeout,
                                   proxies=checked_proxies, stream=True,
                                   allow_redirects=False)
        except Exception:
            session.close()
            raise
        if response.status_code not in (301, 302, 303, 307, 308):
            return _ResponseLease(response, session)
        location = response.headers.get('Location')
        try:
            response.close()
        finally:
            session.close()
        if not isinstance(location, str) or not location or len(location) > 16384:
            raise UpdateError('GitHub 更新来源重定向缺少有效目标')
        if hop >= _MAX_RELEASE_REDIRECTS:
            raise UpdateError('GitHub 更新来源重定向过多')
        next_url = _validate_release_url(urljoin(current, location))
        if urlsplit(next_url).hostname not in allowed_redirects:
            raise UpdateError('GitHub 更新来源重定向目标不受信任')
        current = next_url
    raise UpdateError('GitHub 更新来源重定向过多')

def fetch_latest(current: str = '', timeout: float = 6.0,
                 proxies: Optional[dict] = None,
                 edition: Optional[str] = None) -> ReleaseInfo:
    """Fetch the latest release through the fixed GitHub API boundary."""
    import requests
    from toolbox import edition as edition_mod

    selected_edition = _validate_edition(edition if edition is not None else edition_mod.edition())
    deadline = _deadline_after(timeout)
    try:
        response = _release_get(
            API_LATEST, headers=_session_headers(current or '0'),
            deadline=deadline, read_timeout=timeout, proxies=proxies,
            redirect_hosts={'api.github.com'})
    except requests.Timeout:
        raise UpdateError('连接 GitHub 超时，请检查网络或代理设置') from None
    except requests.RequestException as exc:
        raise UpdateError(f'无法访问 GitHub：{exc.__class__.__name__}') from None
    except UpdateError:
        raise
    except Exception:
        raise UpdateError('无法访问 GitHub，更新检查已停止') from None

    try:
        if response.status_code == 403:
            raise UpdateError('GitHub 接口返回 403（请求过于频繁，请稍后再试）')
        if response.status_code == 404:
            raise UpdateError('仓库暂无 Release 版本')
        if response.status_code != 200:
            raise UpdateError(f'GitHub 接口返回 HTTP {response.status_code}')
        _require_response_type(response, {'application/json', 'application/vnd.github+json'}, 'GitHub API')
        body = _read_limited_response(response, _MAX_RELEASE_METADATA_BYTES, deadline)
        _remaining(deadline)
        data = json.loads(body.decode('utf-8'))
        if not isinstance(data, dict):
            raise UpdateError('GitHub 更新元数据格式无效')
    except UpdateError:
        raise
    except (UnicodeDecodeError, ValueError, TypeError):
        raise UpdateError('GitHub 返回内容无法解析') from None
    finally:
        response.close()

    raw_assets = data.get('assets')
    if not isinstance(raw_assets, list) or not raw_assets or len(raw_assets) > _MAX_RELEASE_ASSETS:
        raise UpdateError('GitHub 更新资产列表格式无效')
    seen_names = set()
    assets = []
    for item in raw_assets:
        if not isinstance(item, dict):
            raise UpdateError('GitHub 更新资产列表格式无效')
        name = item.get('name')
        size = item.get('size')
        url = item.get('browser_download_url')
        if (not isinstance(name, str) or not name or len(name) > 255
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or name.casefold() in seen_names
                or type(size) is not int or size < 0
                or not isinstance(url, str)):
            raise UpdateError('GitHub 更新资产字段无效')
        seen_names.add(name.casefold())
        assets.append(item)

    tag = _validate_tag(data.get('tag_name'))
    setup = _pick_setup_asset(assets, selected_edition)
    if setup is None:
        if selected_edition == 'full':
            raise UpdateError('该版本未上传 FULL 版安装包，请手动下载或等待下一版')
        raise UpdateError('该版本未上传安装包（Setup.exe）')
    asset_name = _validate_asset_name(setup['name'], selected_edition)
    asset_size = setup['size']
    if not 0 < asset_size <= _MAX_RELEASE_ASSET_BYTES:
        raise UpdateError('GitHub 安装包大小超出安全范围')
    asset_url = _validate_release_asset_url(setup['browser_download_url'], tag, asset_name)

    sha = _pick_sha_asset(assets)
    sha_name = ''
    sha_url = ''
    if sha is not None:
        sha_name = _validate_sha_name(sha['name'])
        if not 0 < sha['size'] <= _MAX_RELEASE_METADATA_BYTES:
            raise UpdateError('GitHub 校验文件大小超出安全范围')
        sha_url = _validate_release_asset_url(sha['browser_download_url'], tag, sha_name)

    name = data.get('name')
    notes = data.get('body')
    published_at = data.get('published_at')
    if (name is not None and not isinstance(name, str)
            or notes is not None and not isinstance(notes, str)
            or published_at is not None and not isinstance(published_at, str)):
        raise UpdateError('GitHub Release 字段格式无效')
    return ReleaseInfo(
        version='.'.join(str(n) for n in parse_version(tag)),
        tag=tag,
        name=name or tag,
        notes=notes or '',
        page_url=RELEASES_PAGE,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        sha_name=sha_name,
        sha_url=sha_url,
        published_at=published_at or '',
        assets=assets,
    )


def check_for_update(current: str, timeout: float = 6.0,
                     proxies: Optional[dict] = None,
                     edition: Optional[str] = None):
    """Return (ReleaseInfo | None, error | None); info is present only for a newer version."""
    info = fetch_latest(current, timeout=timeout, proxies=proxies, edition=edition)
    return (info, None) if is_newer(info.version, current) else (None, None)


# ==================== 下载与校验 ====================

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_sha_sums(text: str, filename: str) -> str:
    """Find one unambiguous SHA-256 record for the requested simple filename."""
    if not isinstance(text, str) or not isinstance(filename, str) or not filename:
        raise UpdateError('SHA256 校验内容格式无效')
    want = filename.casefold()
    found = ''
    for line in text.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        candidate = parts[-1].lstrip('*')
        if candidate.casefold() != want:
            continue
        if len(parts) != 2 or not re.fullmatch(r'[0-9a-fA-F]{64}', parts[0]):
            raise UpdateError('SHA256 校验记录格式无效')
        digest = parts[0].lower()
        if found and found != digest:
            raise UpdateError('SHA256 校验记录冲突，已停止操作')
        found = digest
    return found


def _has_reparse_point(info) -> bool:
    return bool(getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))


def _safe_directory(path: Path) -> Path:
    try:
        absolute = Path(os.path.abspath(os.fspath(path)))
        if not absolute.anchor:
            raise OSError
        current = Path(absolute.anchor)
        root_info = current.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or _has_reparse_point(root_info):
            raise OSError
        for part in absolute.parts[1:]:
            if not part:
                continue
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                try:
                    current.mkdir()
                except FileExistsError:
                    pass
                info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or _has_reparse_point(info):
                raise OSError
        return absolute
    except (OSError, TypeError, ValueError):
        raise UpdateError('更新目录不安全，已停止操作') from None


def _file_snapshot(path: Path, label: str) -> Optional[tuple[int, int, int, int]]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise UpdateError(f'{label}状态无法安全检查') from None
    if (not stat.S_ISREG(info.st_mode) or _has_reparse_point(info)
            or getattr(info, 'st_nlink', 0) != 1):
        raise UpdateError(f'{label}不是安全的普通单链接文件')
    return (info.st_dev, info.st_ino, info.st_size, getattr(info, 'st_mtime_ns', 0))


def _validated_download_dir(dest_dir: Path) -> Path:
    try:
        requested = os.path.normcase(os.path.abspath(os.fspath(dest_dir)))
        expected = os.path.normcase(os.path.abspath(os.fspath(download_dir())))
    except (OSError, TypeError, ValueError):
        raise UpdateError('更新目录无效，已停止操作') from None
    if requested != expected:
        raise UpdateError('更新目录不在受控的安装包下载位置')
    return _safe_directory(Path(expected))


def _cleanup_owned_partial(path: Path, identity: Optional[tuple[int, int]]) -> bool:
    if identity is None:
        return True
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (not stat.S_ISREG(info.st_mode) or _has_reparse_point(info)
            or getattr(info, 'st_nlink', 0) != 1
            or (info.st_dev, info.st_ino) != identity):
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def fetch_expected_sha(info: ReleaseInfo, timeout: float = 10.0,
                       proxies: Optional[dict] = None,
                       _deadline: Optional[float] = None,
                       _cancel=None,
                       _read_timeout: Optional[float] = None) -> str:
    import requests

    _validate_release_info(info)
    if _deadline is None:
        _deadline = _deadline_after(timeout)
    read_timeout = _timeout_value(timeout if _read_timeout is None else _read_timeout)
    _remaining(_deadline)
    try:
        response = _release_get(
            info.sha_url, headers=_session_headers(info.version), proxies=proxies,
            deadline=_deadline, read_timeout=read_timeout)
    except requests.Timeout:
        raise UpdateError('下载校验文件超时') from None
    except requests.RequestException as exc:
        raise UpdateError(f'校验文件下载失败：{exc.__class__.__name__}') from None
    except UpdateError:
        raise
    except Exception:
        raise UpdateError('校验文件下载失败，已停止操作') from None
    try:
        if response.status_code != 200:
            raise UpdateError(f'校验文件下载失败：HTTP {response.status_code}')
        _require_response_type(response, {'text/plain', 'application/octet-stream'}, 'SHA256')
        body = _read_limited_response(response, _MAX_RELEASE_METADATA_BYTES,
                                      _deadline, _cancel)
        _remaining(_deadline)
        text = body.decode('utf-8')
    except UpdateError:
        raise
    except (UnicodeDecodeError, ValueError):
        raise UpdateError('SHA256 校验文件编码无效') from None
    finally:
        response.close()
    expected = parse_sha_sums(text, info.asset_name)
    if not expected:
        raise UpdateError('校验文件里没有该安装包的记录，请手动下载')
    return expected


def download(info: ReleaseInfo, dest_dir: Path,
             progress: Optional[Callable[[int, int], None]] = None,
             cancel=None, timeout: float = 30.0,
             proxies: Optional[dict] = None,
             total_timeout: float = _DEFAULT_DOWNLOAD_TOTAL_SECONDS) -> Path:
    """Download and verify the installer under one bounded, cancellable deadline."""
    import requests

    read_timeout = _timeout_value(timeout)
    deadline = _deadline_after(total_timeout)
    _check_cancel(cancel)
    _validate_release_info(info)
    dest_dir = _validated_download_dir(dest_dir)
    target = dest_dir / info.asset_name
    partial = dest_dir / (info.asset_name + '.part')
    if len(str(target)) >= 240:
        raise UpdateError('更新目录路径过长，已停止操作')
    target_snapshot = _file_snapshot(target, '现有安装包')
    if _file_snapshot(partial, '已有临时安装包') is not None:
        raise UpdateError('已有临时安装包，请先安全处理后重试')

    expected = fetch_expected_sha(info, timeout=timeout, proxies=proxies,
                                  _deadline=deadline, _cancel=cancel,
                                  _read_timeout=read_timeout)
    _check_cancel(cancel)
    _remaining(deadline)
    digest = hashlib.sha256()
    rate_started = time.monotonic()
    done = 0
    declared = None
    partial_identity = None
    response = None
    try:
        response = _release_get(
            info.asset_url, headers=_session_headers(info.version), proxies=proxies,
            deadline=deadline, read_timeout=read_timeout)
        if response.status_code != 200:
            raise UpdateError(f'安装包下载失败：HTTP {response.status_code}')
        _require_response_type(
            response,
            {'application/octet-stream', 'application/x-msdownload', 'application/vnd.microsoft.portable-executable'},
            '安装包')
        declared = _content_length(response, _MAX_RELEASE_ASSET_BYTES, info.asset_size)
        _check_cancel(cancel)
        _remaining(deadline)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
        flags |= getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(partial, flags, 0o600)
        opened = os.fstat(fd)
        partial_identity = (opened.st_dev, opened.st_ino)
        with os.fdopen(fd, 'wb') as output:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                _check_cancel(cancel)
                _remaining(deadline)
                if not chunk:
                    continue
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise UpdateError('安装包响应块格式无效')
                if done + len(chunk) > min(info.asset_size, _MAX_RELEASE_ASSET_BYTES):
                    raise UpdateError('安装包超过声明大小或安全上限')
                written = output.write(chunk)
                if written != len(chunk):
                    raise UpdateError('安装包写入不完整')
                digest.update(chunk)
                done += len(chunk)
                minimum_elapsed = done / _MAX_UPDATE_BYTES_PER_SECOND
                actual_elapsed = max(0.0, time.monotonic() - rate_started)
                if minimum_elapsed > actual_elapsed:
                    delay = minimum_elapsed - actual_elapsed
                    if delay >= _remaining(deadline):
                        raise UpdateError('安装包下载速率限制超过总时限')
                    time.sleep(delay)
                    _check_cancel(cancel)
                _remaining(deadline)
                if progress is not None:
                    try:
                        progress(done, info.asset_size)
                    except Exception:
                        raise UpdateError('下载进度回调失败，已停止操作') from None
                    _remaining(deadline)
            output.flush()
            os.fsync(output.fileno())
        response.close()
        response = None
        if declared is not None and done != declared:
            raise UpdateError('安装包响应长度不完整')
        if done != info.asset_size:
            raise UpdateError(f'安装包大小不符（{done} / {info.asset_size} 字节）')
        if digest.hexdigest().lower() != expected:
            raise UpdateError('SHA256 校验失败，安装包可能损坏或被篡改')
        _check_cancel(cancel)
        _remaining(deadline)
        if _safe_directory(dest_dir) != dest_dir:
            raise UpdateError('更新目录状态发生变化，已停止操作')
        if _file_snapshot(target, '现有安装包') != target_snapshot:
            raise UpdateError('现有安装包在下载期间发生变化，已停止替换')
        current_partial = _file_snapshot(partial, '临时安装包')
        if current_partial is None or (current_partial[0], current_partial[1]) != partial_identity:
            raise UpdateError('临时安装包身份发生变化，已停止操作')
        os.replace(partial, target)
        partial_identity = None
        _verified_installers[str(target.resolve())] = expected
        return target
    except UpdateError:
        if not _cleanup_owned_partial(partial, partial_identity):
            raise UpdateError('下载失败，临时安装包无法安全清理') from None
        raise
    except requests.Timeout:
        if not _cleanup_owned_partial(partial, partial_identity):
            raise UpdateError('下载超时，临时安装包无法安全清理') from None
        raise UpdateError('安装包下载超时') from None
    except requests.RequestException as exc:
        if not _cleanup_owned_partial(partial, partial_identity):
            raise UpdateError('下载中断，临时安装包无法安全清理') from None
        raise UpdateError(f'安装包下载中断：{exc.__class__.__name__}') from None
    except OSError as exc:
        if not _cleanup_owned_partial(partial, partial_identity):
            raise UpdateError('安装包写入失败，临时文件无法安全清理') from None
        raise UpdateError(f'安装包写入失败：{exc.__class__.__name__}') from None
    except Exception:
        if not _cleanup_owned_partial(partial, partial_identity):
            raise UpdateError('下载失败，临时安装包无法安全清理') from None
        raise UpdateError('安装包下载失败，已停止操作') from None
    finally:
        if response is not None:
            response.close()

# ==================== 安装形态判断 ====================

def installed_dir() -> Optional[Path]:
    """安装器写入的安装目录；绿色版/从未安装过返回 None。"""
    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, INSTALL_REG_KEY) as key:
                value, _ = winreg.QueryValueEx(key, "InstallPath")
        except OSError:
            continue
        if value and os.path.isdir(value):
            return Path(value)
    return None


def app_dir() -> Path:
    """当前运行目录：打包后是 exe 所在目录，源码运行是项目根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def self_update_supported() -> tuple:
    """(是否可自动安装, 不能时的原因)。"""
    if not getattr(sys, "frozen", False):
        return False, "当前以源码方式运行，只能检查与下载"
    target = installed_dir()
    if target is None:
        return False, "未找到安装记录（绿色版），请手动下载安装包"
    if os.path.normcase(str(target.resolve())) != os.path.normcase(str(app_dir())):
        return False, "当前运行位置与安装记录不一致，请手动下载安装包"
    return True, ""


# ==================== 静默安装 ====================

def _script_path(value: Path) -> Path:
    path = Path(value)
    if (not path.is_absolute() or len(str(path)) > 240
            or any(ord(char) < 32 or char in '"%&|<>^!' for char in str(path))):
        raise UpdateError("更新路径含有不支持的字符，请重新下载到普通本地目录")
    return path


def build_wait_script(installer: Path, wait_pid: int, log_path: Optional[Path] = None,
                      *, expected_sha256: str = "") -> str:
    """Generate a literal-only script; timeout or inspection failure never installs."""
    if type(wait_pid) is not int or not 0 < wait_pid <= 0xFFFFFFFF:
        raise UpdateError("待退出进程标识无效")
    installer = _script_path(installer)
    if installer.suffix.lower() != ".exe":
        raise UpdateError("安装包类型无效")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha256):
        raise UpdateError("缺少已验证的安装包校验信息，请重新下载")
    log = _script_path(log_path) if log_path is not None else None
    literal = lambda value: "'" + str(value).replace("'", "''") + "'"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$old = $null", "$child = $null",
        "try {",
        f"  try {{ $old = [System.Diagnostics.Process]::GetProcessById({wait_pid}) }}",
        "  catch [System.ArgumentException] { $old = $null }",
        "  if ($null -ne $old -and -not $old.WaitForExit(300000)) { exit 2 }",
        f"  $installer = {literal(installer)}",
        "  $file = Get-Item -LiteralPath $installer -Force",
        "  if (($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { exit 3 }",
        "  $hash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash",
        f"  if ($hash -ne {literal(expected_sha256.lower())}) {{ exit 3 }}",
        "  $start = New-Object System.Diagnostics.ProcessStartInfo",
        "  $start.FileName = $installer",
        "  $start.WorkingDirectory = [IO.Path]::GetDirectoryName($installer)",
        "  $start.UseShellExecute = $false",
        "  $start.Arguments = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'",
        "  $child = [System.Diagnostics.Process]::Start($start)",
        "  if ($null -eq $child) { exit 4 }",
    ]
    if log is not None:
        lines.append(f"  [IO.File]::WriteAllText({literal(log)}, 'Installer started')")
    lines.extend([
        "  exit 0", "} catch { exit 1 } finally {",
        "  if ($null -ne $old) { $old.Dispose() }",
        "  if ($null -ne $child) { $child.Dispose() }",
        "  Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
        "}",
    ])
    return "\r\n".join(lines) + "\r\n"


def launch_installer(installer: Path, wait_pid: int) -> Path:
    """Detach a unique waiter for a verified download, never an arbitrary exe."""
    from .subprocess_guard import ProcessError, system_executable
    if os.name != "nt":
        raise UpdateError("自动安装仅支持 Windows")
    if type(wait_pid) is not int or not 0 < wait_pid <= 0xFFFFFFFF:
        raise UpdateError("待退出进程标识无效")
    supported, reason = self_update_supported()
    if not supported:
        raise UpdateError(reason)
    installer = _script_path(installer)
    try:
        resolved = installer.resolve(strict=True)
        if installer != resolved or not resolved.is_file():
            raise OSError
        expected = _verified_installers.get(str(resolved), "")
        if not expected or resolved.stat().st_size > 16 * 1024 ** 3:
            raise UpdateError("安装包没有本次下载校验记录，请重新下载")
        digest = hashlib.sha256()
        with resolved.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise UpdateError("安装包校验失败，请重新下载")
        executable = system_executable("WindowsPowerShell/v1.0/powershell.exe")
        _script_path(Path(tempfile.gettempdir()))
        folder = Path(tempfile.mkdtemp(prefix="FengMingToolbox_update_"))
        script = folder / "wait.ps1"
        content = build_wait_script(resolved, wait_pid, folder / "status.log",
                                    expected_sha256=expected)
        content = content.replace("$PSCommandPath", "'" + str(script).replace("'", "''") + "'")
        with script.open("x", encoding="utf-8-sig", newline="") as output:
            output.write(content)
        # Execute the exact in-memory bytes: no batch/file association, profile,
        # script-file execution-policy override, or reread of a mutable ps1 file.
        encoded = base64.b64encode(content.encode("utf-16le")).decode("ascii")
        subprocess.Popen([str(executable), "-NoLogo", "-NoProfile",
                          "-NonInteractive", "-EncodedCommand", encoded],
                         cwd=str(folder), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         shell=False, creationflags=0x00000008 | 0x08000000, close_fds=True)
        return script
    except UpdateError:
        raise
    except (OSError, ProcessError):
        raise UpdateError("更新等待器启动失败，请手动安装已下载的安装包") from None


def download_dir() -> Path:
    return Path(tempfile.gettempdir()) / "FengMingToolbox_update"


def should_check_now(last_check: float, now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    try:
        last = float(last_check or 0)
    except (TypeError, ValueError):
        last = 0.0
    return now - last >= CHECK_INTERVAL

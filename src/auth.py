"""
认证模块 - Cookie 管理
"""

import json
import os
import threading
import base64
import hashlib
import errno
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta

from toolbox.config_manager import get_config_dir

_console_instance = None


def _console():
    """按需创建终端输出对象，普通登录读取不加载 rich。"""
    global _console_instance
    if _console_instance is None:
        from rich.console import Console
        _console_instance = Console()
    return _console_instance

# 统一走 config_manager：exe 旁不可写（如装在 Program Files）时自动落 AppData
COOKIE_FILE = str(get_config_dir() / "cookies.json")
_cookie_lock = threading.RLock()
_identity_lease_state = threading.local()
_COOKIE_LOCK_TIMEOUT = 5.0
_COOKIE_MAX_BYTES = 4 * 1024 * 1024
_COOKIE_EPOCH_MAX = 2 ** 63 - 1


# ==================== Cookie 加密（Fernet + 本机标识派生密钥） ====================

def _machine_guid() -> str:
    """获取本机唯一标识（Windows MachineGuid，重装系统前保持不变），用于派生加密密钥。"""
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography")
        v, _ = winreg.QueryValueEx(k, "MachineGuid")
        return str(v)
    except Exception:
        pass
    try:
        import uuid
        node = uuid.getnode()
        if node:
            return f"node-{node}"
    except Exception:
        pass
    return "local-default"


def _fernet_key() -> bytes:
    """从本机标识派生 Fernet 密钥（SHA256 摘要 → urlsafe base64）。"""
    seed = f"fmjj-cookie-v1:{_machine_guid()}".encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(seed).digest())


class CookieEncryptionError(RuntimeError):
    """凭据无法安全加密，调用方必须停止保存。"""


class CookieStorageError(RuntimeError):
    """凭据存储不可安全更新；不向调用方暴露路径或底层异常。"""


class CookieIdentityError(CookieStorageError):
    """无法严格确认当前身份或取得匹配的执行租约。"""


class CookieIdentitySnapshot:
    """单次严格读取的有效身份；值和版本仅留在内存，不参与 repr。"""

    __slots__ = ("_platform", "_value", "_token", "_enabled")

    def __init__(self, platform, value, token, *, enabled=True):
        object.__setattr__(self, "_platform", platform)
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "_token", token)
        object.__setattr__(self, "_enabled", enabled is True)

    def __setattr__(self, name, value):
        raise AttributeError("身份快照不可修改")

    def __repr__(self):
        return "CookieIdentitySnapshot(<protected>)"

    @property
    def value(self):
        return self._value

    @property
    def token(self):
        return self._token

    @property
    def enabled(self):
        """同一次严格读取的总开关，供独立平台会话的只读门禁使用。"""
        return self._enabled


def _encrypt_cookie(s: str) -> str:
    """加密 cookie 值；依赖缺失或加密失败时拒绝保存，不回落为明文。"""
    if not s:
        return ""
    try:
        from cryptography.fernet import Fernet
        return "enc:" + Fernet(_fernet_key()).encrypt(s.encode("utf-8")).decode("ascii")
    except Exception:
        # 不传播底层异常文本，其中可能包含待加密值；此时尚未打开存储文件。
        raise CookieEncryptionError("凭据加密失败，未保存任何更改") from None


def _decrypt_cookie(s: str) -> str:
    """解密 cookie 值；无 "enc:" 前缀（旧明文）原样返回，解密失败（密钥不匹配）返回空。"""
    if not s:
        return ""
    if not s.startswith("enc:"):
        return s  # 旧格式明文，向后兼容
    try:
        from cryptography.fernet import Fernet
        return Fernet(_fernet_key()).decrypt(s[4:].encode("ascii")).decode("utf-8")
    except Exception:
        return ""  # 密钥不匹配（如重装系统），需重新登录

# 各平台 Cookie 有效期（天），0 表示永不过期
# 微博 SUB 实际有效期约 1 个月，过短会导致用户明明登录了却提示未登录
COOKIE_TTL_DAYS = {
    "weibo": 30,
    "douyin": 0,
    "bilibili": 0,
    # AcFun：acPasstoken 长期有效，失效只能重新登录，不按天数判过期
    "acfun": 0,
    "qq": 0,
    # 网易云歌单账号：只用于建歌单，与会员下载账号分开
    "netease_playlist": 0,
    "kugou": 0,
    "kuwo": 0,
    "5sing": 0,
    "xiaohongshu": 0,
    "kuaishou": 0,
    "taobao": 0,
    "xianyu": 0,
    "tcdoc": 0,
    # QQ群网页登录：skey/p_skey 长期有效，失效只能重新登录
    "qqgroup": 0,
    # 夸克网盘：服务端每次请求会下发新的 __puus（约 3 小时一轮），
    # 只要在有效期内用过就不该按天数判过期，所以不设 TTL
    "quark": 0,
    # 百度网盘：BDUSS 长期有效，失效只能重新登录，不按天数判过期
    "baidu": 0,
    # 移动云盘：网页登录后 token / skey 存在 Cookie 里，过期只能重新登录
    "yun139": 0,
    # 115 网盘：UID / CID / SEID 三件套长期有效，失效只能重新登录
    "115": 0,
}

# 平台 key -> 中文名（用于 UI 展示）
PLATFORM_NAMES = {
    "bilibili": "B站",
    "acfun": "AcFun",
    "douyin": "抖音",
    "weibo": "微博",
    "netease": "网易云",
    "netease_playlist": "网易云（歌单）",
    "qq": "QQ音乐",
    "kugou": "酷狗",
    "kugou_lite": "酷狗概念版",
    "kuwo": "酷我",
    "5sing": "5sing",
    "novelfm": "番茄音乐",
    "xiaohongshu": "小红书",
    "kuaishou": "快手",
    "taobao": "淘宝",
    "xianyu": "闲鱼",
    "tcdoc": "腾讯文档",
    "qqgroup": "QQ群",
    "quark": "夸克网盘",
    "baidu": "百度网盘",
    "yun139": "移动云盘",
    "115": "115网盘",
}

# cookies/cookie_times remain the single active record used by existing callers.
# cookie_accounts v1 holds labels, selection generations and inactive records.
# This module is the only writer. Merely reading an old store never migrates it.
_COOKIE_ACCOUNT_LIMIT = 12
_DEFAULT_ACCOUNT = "default"


@dataclass(frozen=True)
class CookieAccountRef:
    platform: str
    selected: str
    generation: int
    accounts: tuple
    managed: bool

    @property
    def key(self):
        return f"{self.selected}:{self.generation}"


def _account_platform(platform):
    if type(platform) is not str or platform not in PLATFORM_NAMES or platform == "kugou_lite":
        raise CookieStorageError("该登录类型不支持多账号选择")


def _account_label(label):
    if (type(label) is not str or not 1 <= len(label.strip()) <= 60
            or any(ord(c) < 32 or ord(c) == 127 for c in label)):
        raise CookieStorageError("账号名称应为 1–60 个字符，不能包含换行或控制字符")
    return label.strip()


def _validate_cookie_accounts(raw):
    groups = raw.get("cookie_accounts", {})
    if type(groups) is not dict or len(groups) > len(PLATFORM_NAMES):
        raise CookieStorageError("账号列表格式无效，未保存更改")
    for platform, group in groups.items():
        _account_platform(platform)
        if (type(group) is not dict
                or set(group) != {"v", "selected", "generation", "accounts"}
                or type(group["v"]) is not int or group["v"] != 1
                or type(group["generation"]) is not int
                or not 1 <= group["generation"] <= _COOKIE_EPOCH_MAX
                or type(group["selected"]) is not str
                or type(group["accounts"]) is not dict
                or not 2 <= len(group["accounts"]) <= _COOKIE_ACCOUNT_LIMIT
                or _DEFAULT_ACCOUNT not in group["accounts"]
                or group["selected"] not in group["accounts"]):
            raise CookieStorageError("账号列表格式无效，未保存更改")
        names = set()
        for account_id, entry in group["accounts"].items():
            if (type(account_id) is not str
                    or (account_id != _DEFAULT_ACCOUNT and (len(account_id) != 32
                        or any(c not in "0123456789abcdef" for c in account_id)))
                    or type(entry) is not dict
                    or not {"label"} <= set(entry) <= {"label", "cookie", "saved_at", "browser_state"}):
                raise CookieStorageError("账号记录格式无效，未保存更改")
            label = _account_label(entry["label"])
            if label != entry["label"] or label.casefold() in names:
                raise CookieStorageError("账号名称重复或格式无效，未保存更改")
            names.add(label.casefold())
            active = account_id == group["selected"]
            if active and ("cookie" in entry or "saved_at" in entry):
                raise CookieStorageError("当前账号记录冲突，未保存更改")
            if not active and (type(entry.get("cookie")) is not str
                               or type(entry.get("saved_at")) is not str
                               or len(entry["saved_at"]) > 19
                               or (entry["cookie"] and not entry["cookie"].startswith("enc:"))):
                raise CookieStorageError("备用账号记录无效，未保存更改")
            if "browser_state" in entry and (type(entry["browser_state"]) is not str
                    or (entry["browser_state"] and not entry["browser_state"].startswith("enc:"))):
                raise CookieStorageError("账号快照格式无效，未保存更改")


def _account_ref(raw, platform):
    group = raw.get("cookie_accounts", {}).get(platform)
    if group is None:
        return CookieAccountRef(platform, _DEFAULT_ACCOUNT, 0,
                                ((_DEFAULT_ACCOUNT, "默认账号"),), False)
    return CookieAccountRef(platform, group["selected"], group["generation"],
                            tuple((key, entry["label"]) for key, entry in group["accounts"].items()), True)


def cookie_account_ref(platform):
    """只读账号标识与名称，不解密、不迁移、不创建存储或锁文件。"""
    _account_platform(platform)
    with _cookie_lock:
        try:
            return _account_ref(_read_store()[0], platform)
        except CookieStorageError:
            raise
        except Exception:
            raise CookieStorageError("账号列表无法安全读取，请检查本机存储后重试") from None


def cookie_account_key(platform):
    """供派生健康状态绑定选择代次，读取失败必须拒绝采用旧状态。"""
    if platform == "kugou_lite":
        return "default:0"
    return cookie_account_ref(platform).key


def _check_account_ref(raw, platform, expected, *, required=False):
    if expected is None and not required:
        return
    current = _account_ref(raw, platform)
    if (type(expected) is not CookieAccountRef or expected.platform != platform
            or current.key != expected.key):
        raise CookieIdentityError("登录账号已切换，本次未保存，请重新打开登录窗口")


def _archive_active_account(raw, platform, group):
    value = raw.get("cookies", {}).get(platform, "")
    clear = _decrypt_cookie(value)
    if value.startswith("enc:") and not clear:
        raise CookieStorageError("当前登录信息无法安全读取，未切换账号")
    entry = group["accounts"][group["selected"]]
    entry["cookie"] = value if value.startswith("enc:") else _encrypt_cookie(clear)
    entry["saved_at"] = _cookie_times_from_raw(raw).get(platform, "")


def _activate_account(raw, platform, group, account_id):
    if group["generation"] >= _COOKIE_EPOCH_MAX:
        raise CookieStorageError("账号选择版本已达上限，未切换账号")
    target = group["accounts"][account_id]
    value = target.get("cookie", "")
    if value.startswith("enc:") and not _decrypt_cookie(value):
        raise CookieStorageError("所选登录信息无法安全读取，未切换账号")
    _archive_active_account(raw, platform, group)
    times = _cookie_times_from_raw(raw)
    cookies = raw.setdefault("cookies", {})
    if value:
        cookies[platform] = value
    else:
        cookies.pop(platform, None)
    saved_at = target.pop("saved_at", "")
    target.pop("cookie", None)
    times.pop(platform, None)
    if saved_at:
        times[platform] = saved_at
    raw["cookie_times"] = times
    group["selected"] = account_id
    group["generation"] += 1


def add_cookie_account(platform, label, *, expected):
    """显式新增并选中空账号，原记录仅在用户操作时保留为备用项。"""
    _account_platform(platform)
    label = _account_label(label)
    with _write_scope():
        raw, version = _read_store()
        _check_account_ref(raw, platform, expected, required=True)
        groups = raw.setdefault("cookie_accounts", {})
        group = groups.setdefault(platform, {"v": 1, "selected": _DEFAULT_ACCOUNT,
            "generation": 0, "accounts": {_DEFAULT_ACCOUNT: {"label": "默认账号"}}})
        if len(group["accounts"]) >= _COOKIE_ACCOUNT_LIMIT:
            raise CookieStorageError("每个平台最多保存 12 个账号")
        if label.casefold() in {entry["label"].casefold() for entry in group["accounts"].values()}:
            raise CookieStorageError("该平台已有同名账号，请换一个名称")
        account_id = uuid.uuid4().hex
        group["accounts"][account_id] = {"label": label}
        _activate_account(raw, platform, group, account_id)
        _validate_cookie_accounts(raw)
        _write_store(raw, version)
        return account_id


def select_cookie_account(platform, account_id, *, expected):
    """原子切换当前记录，保留各账号原加密值与保存时间，不自动登录。"""
    _account_platform(platform)
    with _write_scope():
        raw, version = _read_store()
        _check_account_ref(raw, platform, expected, required=True)
        group = raw.get("cookie_accounts", {}).get(platform)
        current = _account_ref(raw, platform)
        if type(account_id) is not str or account_id not in dict(current.accounts):
            raise CookieStorageError("所选账号不存在，请刷新账号列表")
        if account_id == current.selected:
            return
        _activate_account(raw, platform, group, account_id)
        _validate_cookie_accounts(raw)
        _write_store(raw, version)


def load_account_browser_state(platform, *, expected):
    """多账号快照留在统一加密存储，None 表示默认项可读原有快照。"""
    _account_platform(platform)
    with _cookie_lock:
        raw, _ = _read_store()
        _check_account_ref(raw, platform, expected, required=True)
        group = raw.get("cookie_accounts", {}).get(platform)
        if group and not raw.get("cookies", {}).get(platform):
            return ""
        entry = group["accounts"][group["selected"]] if group else {}
        value = entry.get("browser_state")
        if value is None:
            return None if expected.selected == _DEFAULT_ACCOUNT else ""
        clear = _decrypt_cookie(value)
        if value and not clear:
            raise CookieStorageError("账号快照无法安全读取")
        return clear


def save_account_browser_state(platform, text, *, expected):
    _account_platform(platform)
    if type(text) is not str or len(text.encode("utf8")) > _COOKIE_MAX_BYTES:
        raise CookieStorageError("账号快照超过限额或格式无效")
    encrypted = _encrypt_cookie(text)
    with _write_scope():
        raw, version = _read_store()
        _check_account_ref(raw, platform, expected, required=True)
        group = raw.get("cookie_accounts", {}).get(platform)
        if group is None:
            raise CookieStorageError("当前账号使用原有快照存储")
        if text and not raw.get("cookies", {}).get(platform):
            raise CookieIdentityError("当前账号尚无登录记录，未保存快照")
        group["accounts"][group["selected"]]["browser_state"] = encrypted
        _write_store(raw, version)


def _file_stamp(info) -> tuple:
    # Windows 的 fstat/lstat 对旧 st_ctime 字段语义不一致；内容摘要另行防冲突。
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def cookie_file_stamp() -> tuple | None:
    """轻量探针：只取凭据文件的文件戳，不读内容、不解密、不加锁。

    供高频「身份是否变化」比对使用。任何变化（含删除、替换、改写）都会让
    调用方退回全量严格核对，因此这里只做一次 lstat，不沿祖先目录做路径检查，
    也不返回任何凭据内容。
    """
    try:
        return _file_stamp(os.lstat(COOKIE_FILE))
    except (OSError, ValueError):
        return None


def _check_storage_path(path: Path, missing: bool = False):
    for candidate in (path, *path.parents):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            if candidate == path and missing:
                continue
            raise
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise CookieStorageError("凭据存储路径不安全，未保存更改")
        if candidate == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise CookieStorageError("凭据存储不是独立普通文件，未保存更改")


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _fdopen_owned(descriptor, mode):
    try:
        return os.fdopen(descriptor, mode)
    except BaseException:
        os.close(descriptor)
        raise


def _reject_json_constant(_value):
    raise ValueError("invalid JSON number")


def _read_store() -> tuple[dict, tuple | None]:
    """读取完整有效版本；更新路径不能把读取失败当作空存储。"""
    path = Path(COOKIE_FILE).absolute()
    _check_storage_path(path, missing=True)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return {}, None
    with _fdopen_owned(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise CookieStorageError("凭据存储不是独立普通文件，未保存更改")
        data = source.read(_COOKIE_MAX_BYTES + 1)
        after = os.fstat(source.fileno())
    if (len(data) > _COOKIE_MAX_BYTES or _file_stamp(before) != _file_stamp(after)
            or _file_stamp(path.lstat()) != _file_stamp(after)):
        raise CookieStorageError("凭据存储已变化或超过限额，未保存更改")
    raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_json_object,
                     parse_constant=_reject_json_constant)
    if (not isinstance(raw, dict)
            or not isinstance(raw.get("cookies", {}), dict)
            or any(not isinstance(k, str) or not isinstance(v, str)
                   for k, v in raw.get("cookies", {}).items())
            or not isinstance(raw.get("cookie_times", {}), dict)
            or any(not isinstance(v, str) for v in raw.get("cookie_times", {}).values())
            or ("cookie_enabled" in raw and type(raw["cookie_enabled"]) is not bool)
            or ("cookie_identity_epoch" in raw and (
                type(raw["cookie_identity_epoch"]) is not int
                or not 1 <= raw["cookie_identity_epoch"] <= _COOKIE_EPOCH_MAX))
            or ("updated_at" in raw and not isinstance(raw["updated_at"], str))):
        raise CookieStorageError("凭据存储格式无效，未保存更改")
    _validate_cookie_accounts(raw)
    return raw, (_file_stamp(after), hashlib.sha256(data).digest())


@contextmanager
def _write_scope(*, identity=False):
    """同线程、跨线程和协作进程均在整个读改写期间持锁。"""
    with _cookie_lock:
        if getattr(_identity_lease_state, "active", False):
            raise CookieIdentityError("身份执行期间不能更新凭据")
        lock = None
        entered = False
        try:
            path = Path(COOKIE_FILE).absolute()
            _check_storage_path(path, missing=True)
            lock_path = path.with_name("." + path.name + ".lock")
            _check_storage_path(lock_path, missing=True)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(lock_path, flags, 0o600)
            lock = _fdopen_owned(descriptor, "r+b")
            info = os.fstat(lock.fileno())
            _check_storage_path(lock_path)
            if (_file_stamp(info) != _file_stamp(lock_path.lstat())
                    or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                raise CookieStorageError("无法安全取得凭据存储锁")
            if info.st_size == 0:
                lock.write(b"0")
                lock.flush()
            deadline = time.monotonic() + _COOKIE_LOCK_TIMEOUT
            while True:
                try:
                    lock.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                        raise CookieStorageError("凭据存储正忙或无法锁定，未保存更改") from None
                    time.sleep(0.025)
            entered = True
            yield
        except (CookieEncryptionError, CookieStorageError):
            raise
        except Exception:
            if identity and entered:
                raise
            raise CookieStorageError("凭据存储更新失败，未保存更改") from None
        finally:
            if lock is not None:
                try:
                    lock.close()
                except Exception:
                    # 关闭错误不能覆盖此前的安全失败，亦不能把已提交写入报成失败。
                    pass


def _write_store(raw: dict, expected: tuple | None):
    """同盘暂存并 flush/fsync，校验原版本后发布；从不截断原文件。"""
    previous, current = _read_store()
    if current != expected:
        raise CookieStorageError("凭据存储已被其它操作修改，未保存更改")
    epoch = previous.get("cookie_identity_epoch", 0)
    if epoch >= _COOKIE_EPOCH_MAX:
        raise CookieStorageError("凭据身份版本已达上限，未保存更改")
    candidate = dict(raw)
    candidate["cookie_identity_epoch"] = epoch + 1
    payload = json.dumps(candidate, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    if len(payload) > _COOKIE_MAX_BYTES:
        raise CookieStorageError("凭据存储超过限额，未保存更改")
    path = Path(COOKIE_FILE).absolute()
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".cookies-save-", suffix=".tmp", dir=path.parent)
        with _fdopen_owned(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        _, current = _read_store()
        if current != expected:
            raise CookieStorageError("凭据存储已被其它操作修改，未保存更改")
        os.replace(temporary, path)
        temporary = None
        raw["cookie_identity_epoch"] = epoch + 1
        _invalidate_cache()
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass  # 不掩盖原失败；暂存内容已加密，不尝试清理其它操作的文件。


def _load_raw() -> dict:
    """只读失败按未登录处理；写入必须使用严格读取，不能覆盖坏文件。"""
    with _cookie_lock:
        try:
            return _read_store()[0]
        except Exception:
            return {}


# 内存缓存：mtime 变化才重读磁盘（避免 get_cookie 高频读文件）
_raw_cache: dict | None = None
_raw_cache_mtime: tuple | None = None


def _load_raw_cached() -> dict:
    """按文件身份、体积和纳秒时间戳缓存，识别原子替换。"""
    global _raw_cache, _raw_cache_mtime
    with _cookie_lock:
        try:
            mtime = _file_stamp(os.stat(COOKIE_FILE, follow_symlinks=False))
        except OSError:
            mtime = None
        if _raw_cache is None or _raw_cache_mtime != mtime:
            _raw_cache = _load_raw()
            _raw_cache_mtime = mtime
        return _raw_cache


def _invalidate_cache():
    """写文件后失效缓存，强制下次重读。"""
    global _raw_cache, _raw_cache_mtime
    _raw_cache = None
    _raw_cache_mtime = None


def load_cookies() -> dict[str, str]:
    """加载所有 Cookie（自动解密 enc: 前缀；不过滤过期）"""
    raw = _load_raw_cached().get("cookies", {})
    return {k: _decrypt_cookie(v) for k, v in raw.items() if isinstance(v, str)}


def _load_cookie_times() -> dict[str, str]:
    """加载各平台 Cookie 的保存时间"""
    return _cookie_times_from_raw(_load_raw_cached())


def _cookie_times_from_raw(raw: dict) -> dict[str, str]:
    # 修改保存/清除操作的时间记录前先复制，失败时不能污染已加载的缓存。
    times = dict(raw.get("cookie_times", {}))
    # 兼容旧格式：从全局 updated_at 推断
    if not times and raw.get("updated_at"):
        global_time = raw["updated_at"]
        for p in raw.get("cookies", {}):
            times[p] = global_time
    return times


def _identity_snapshot_locked(platform: str) -> CookieIdentitySnapshot:
    try:
        if (type(platform) is not str or not platform or len(platform) > 128
                or any(ord(char) < 32 or ord(char) == 127 for char in platform)):
            raise ValueError
        raw, version = _read_store()
        stored = raw.get("cookies", {}).get(platform, "")
        value = _decrypt_cookie(stored)
        if stored.startswith("enc:") and not value:
            raise ValueError
        ttl = COOKIE_TTL_DAYS.get(platform, 0)
        expired = False
        if value and ttl > 0:
            saved_at = _cookie_times_from_raw(raw).get(platform, "")
            if saved_at:
                saved = datetime.strptime(saved_at, "%Y-%m-%d %H:%M:%S")
                expired = datetime.now() - saved > timedelta(days=ttl)
        if not raw.get("cookie_enabled", True) or expired:
            value = ""
        # Epoch detects cooperative A→B→A, including enable/disable within one
        # timestamp tick. Legacy reads do not migrate; observed file versions
        # also fail closed. Non-cooperative replacement is not an atomic lease.
        token = (raw.get("cookie_identity_epoch"), version)
        return CookieIdentitySnapshot(platform, value, token,
                                      enabled=raw.get("cookie_enabled", True) is True)
    except Exception:
        raise CookieIdentityError("登录身份不可安全读取") from None


@contextmanager
def cookie_identity_lease(platform: str, expected: CookieIdentitySnapshot | None = None):
    """序列化协作管理器写入与一次受保护副作用；不撤回在途外部操作。

    复用规范写入锁。只读身份不会改写凭据或迁移旧格式；缺少锁文件时
    可能由现有锁协议创建非凭据锁文件。嵌套读取复用同线程租约。
    """
    def read():
        snapshot = _identity_snapshot_locked(platform)
        if expected is not None and (type(expected) is not CookieIdentitySnapshot
                or expected._platform != platform or expected.token != snapshot.token
                or expected.value != snapshot.value):
            raise CookieIdentityError("登录身份已变化")
        return snapshot

    if getattr(_identity_lease_state, "active", False):
        with _cookie_lock:
            snapshot = read()
            yield snapshot
            current = read()
            if current.token != snapshot.token or current.value != snapshot.value:
                raise CookieIdentityError("登录身份已变化")
        return
    with _write_scope(identity=True):
        _identity_lease_state.active = True
        try:
            snapshot = read()
            yield snapshot
            current = read()
            if current.token != snapshot.token or current.value != snapshot.value:
                raise CookieIdentityError("登录身份已变化")
        finally:
            _identity_lease_state.active = False


def cookie_identity_snapshot(platform: str) -> CookieIdentitySnapshot:
    """从同一 raw 读取开关、值和 TTL；读取失败绝不降级成匿名。"""
    with cookie_identity_lease(platform) as snapshot:
        return snapshot


def save_cookies(cookies: dict[str, str], cookie_times: dict[str, str] | None = None):
    """保存 Cookie 及时间戳（cookie 值加密后落盘）"""
    with _write_scope():
        raw, expected = _read_store()
        _cookies_for_update(raw)
        _save_cookies_locked(raw, expected, cookies, cookie_times)


def _save_cookies_locked(raw: dict, expected, cookies: dict[str, str], cookie_times):
    if (not isinstance(cookies, dict)
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in cookies.items())
            or (cookie_times is not None and (not isinstance(cookie_times, dict)
                or any(not isinstance(k, str) or not isinstance(v, str)
                       for k, v in cookie_times.items())))):
        raise CookieStorageError("凭据保存参数无效，未保存更改")
    raw["cookies"] = {k: _encrypt_cookie(v) for k, v in cookies.items()}
    raw["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if cookie_times is None:
        cookie_times = raw.get("cookie_times", {})
    raw["cookie_times"] = dict(cookie_times)
    _write_store(raw, expected)


def _cookies_for_update(raw: dict) -> dict[str, str]:
    cookies = {}
    for key, value in raw.get("cookies", {}).items():
        clear = _decrypt_cookie(value)
        if value.startswith("enc:") and not clear:
            raise CookieStorageError("已有凭据无法安全读取，未保存更改")
        cookies[key] = clear
    return cookies


def get_cookie(platform: str) -> str:
    """获取 Cookie，如果已过期或总开关关闭则返回空字符串"""
    if not is_cookie_enabled():
        return ""
    cookie_str = load_cookies().get(platform, "")
    if not cookie_str:
        return ""

    ttl = COOKIE_TTL_DAYS.get(platform, 0)
    if ttl <= 0:
        return cookie_str  # 永不过期

    times = _load_cookie_times()
    saved_at = times.get(platform, "")
    if not saved_at:
        return cookie_str  # 没有时间记录，先放行

    try:
        saved_dt = datetime.strptime(saved_at, "%Y-%m-%d %H:%M:%S")
        if datetime.now() - saved_dt > timedelta(days=ttl):
            _console().print(f"[yellow]! {platform} Cookie 已过期（超过 {ttl} 天），请重新登录[/yellow]")
            return ""
    except ValueError:
        pass

    return cookie_str


def is_cookie_enabled() -> bool:
    """Cookie 总开关状态（默认开启）"""
    return _load_raw_cached().get("cookie_enabled", True)


def set_cookie_enabled(enabled: bool):
    """设置 Cookie 总开关"""
    with _write_scope():
        raw, expected = _read_store()
        if type(enabled) is not bool:
            raise CookieStorageError("登录开关参数无效，未保存更改")
        raw["cookie_enabled"] = enabled
        _write_store(raw, expected)
    state = "[green]开启[/green]" if enabled else "[red]关闭[/red]"
    try:
        _console().print(f"Cookie 总开关已{state}")
    except Exception:
        pass  # 写入已成功；可选终端输出失败不改变保存结果。


def set_cookie(platform: str, cookie_str: str, *, expected_account=None):
    """保存 Cookie 并记录时间戳"""
    with _write_scope():
        raw, expected = _read_store()
        _check_account_ref(raw, platform, expected_account)
        all_cookies = _cookies_for_update(raw)
        all_cookies[platform] = cookie_str
        cookie_times = _cookie_times_from_raw(raw)
        cookie_times[platform] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        group = raw.get("cookie_accounts", {}).get(platform)
        if group and all_cookies.get(platform) != _decrypt_cookie(raw.get("cookies", {}).get(platform, "")):
            group["accounts"][group["selected"]]["browser_state"] = ""
        _save_cookies_locked(raw, expected, all_cookies, cookie_times)


def clear_cookie(platform: str, *, expected_account=None):
    """清除指定平台的 Cookie 及时间记录"""
    with _write_scope():
        raw, expected = _read_store()
        _check_account_ref(raw, platform, expected_account)
        all_cookies = _cookies_for_update(raw)
        all_cookies.pop(platform, None)
        cookie_times = _cookie_times_from_raw(raw)
        cookie_times.pop(platform, None)
        group = raw.get("cookie_accounts", {}).get(platform)
        if group:
            group["accounts"][group["selected"]]["browser_state"] = ""
        _save_cookies_locked(raw, expected, all_cookies, cookie_times)


def get_netease_cookie() -> str:
    """获取网易云 cookie（受总开关/TTL 控制，采集使用）。"""
    return get_cookie("netease")


def get_netease_cookie_stored() -> str:
    """已存储的网易云 Cookie（不看总开关、不校验过期）。
    仅供登录状态展示/用户名探测使用；采集请走 get_netease_cookie()。"""
    return load_cookies().get("netease", "")


NETEASE_DOWNLOAD_SLOT = "netease"           # 会员下载 / 采集
NETEASE_PLAYLIST_SLOT = "netease_playlist"  # 歌单创建（分权账号）


def get_netease_playlist_cookie() -> str:
    """歌单创建专用账号的 Cookie。

    单独登录过「网易云（歌单）」就用它；没有配置时回落到主账号，
    保持只有一个账号时的原有行为（调用方会在日志里注明用的是哪个账号）。
    """
    playlist = get_cookie(NETEASE_PLAYLIST_SLOT)
    return playlist or get_cookie(NETEASE_DOWNLOAD_SLOT)


def netease_playlist_configured() -> bool:
    """是否单独登录了歌单账号（不看总开关，只看有没有存过）。"""
    return bool((load_cookies().get(NETEASE_PLAYLIST_SLOT) or "").strip())


def get_cookie_age(platform: str) -> str:
    """返回 Cookie 已保存多久的描述文本，用于 UI 展示"""
    times = _load_cookie_times()
    saved_at = times.get(platform, "")
    if not saved_at:
        return ""
    try:
        saved_dt = datetime.strptime(saved_at, "%Y-%m-%d %H:%M:%S")
        delta = datetime.now() - saved_dt
        if delta.days > 0:
            return f"{delta.days}天前"
        elif delta.seconds >= 3600:
            return f"{delta.seconds // 3600}小时前"
        elif delta.seconds >= 60:
            return f"{delta.seconds // 60}分钟前"
        else:
            return "刚刚"
    except ValueError:
        return ""

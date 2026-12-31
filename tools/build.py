"""一键打包脚本：PyInstaller 绿色版 + Inno Setup 安装器。

用法（在项目根目录执行）：
  python tools/build.py                   # 完整流程：清理 → PyInstaller → 隐私扫描 → 生成/编译安装器
  python tools/build.py --skip-build      # 跳过 PyInstaller（复用 dist/），只重新生成并编译安装器
  python tools/build.py --no-installer    # 只出绿色版，不生成安装器
  python tools/build.py --name 名称        # 自定义产物目录/exe 名（默认 FengMingToolbox）

产物：
  dist/<NAME>/                              绿色版（双击 exe 直接用，无 CMD 窗口）
  dist/installer/<NAME>_Setup_v<版本>.exe   安装器（可选安装位置 / 写注册表 / 控制面板可卸载）

隐私保证：
  打包只收集代码模块 + 引擎资源（a_bogus.js 等），绝不携带 config/cookies.json、
  追踪账号等本机数据；打包完成后自动扫描 dist，发现隐私文件立即报错中止。
  安装包首次运行时由 init_all_configs() 重新生成默认配置。

依赖：
  隔离环境使用 tools/requirements-build.lock.cp315-win_amd64.txt；构建前逐文件校验。
  可信 wheel 放 _smoking/build-toolchain-wheels，或设置 FMJJ_BUILD_WHEELHOUSE。
  安装器（可选）：Inno Setup 6 — https://jrsoftware.org/isdl.php
"""

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time
import zipfile
import zlib
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent

# ---- 构建工具链校验（原 build_toolchain.py 合并） ----
LOCK_NAME = "requirements-build.lock.cp315-win_amd64.txt"
TARGET = "CPython 3.15 Windows AMD64 (build packages only)"
# name: version, wheel filename, bytes, independently pinned PyPI SHA-256
PINS = {
    "pip": ("26.3.1", "pip-26.3.1-py3-none-any.whl", 1951159,
            "5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb"),
    "setuptools": ("84.2.1", "setuptools-84.2.1-py3-none-any.whl", 876263,
                   "ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"),
    "pyinstaller": ("6.22.3", "pyinstaller-6.22.3-py3-none-win_amd64.whl", 1454907,
                    "500bd58c7bf7e584a8435adccbd763a0b918d5c12b08d74ff50fd79b2915458b"),
    "pyinstaller-hooks-contrib": ("2026.11", "pyinstaller_hooks_contrib-2026.11-py3-none-any.whl", 469359,
                                  "20709535dc4e30d19b1767097ce622f40e12c3112b88d084a1289d01f1183f1b"),
    "altgraph": ("0.17.5", "altgraph-0.17.5-py2.py3-none-any.whl", 21228,
                 "f3a22400bce1b0c701683820ac4f3b159cd301acab067c51c653e06961600597"),
    "pefile": ("2024.8.26", "pefile-2024.8.26-py3-none-any.whl", 74766,
               "76f8b485dcd3b1bb8166f1128d395fa3d87af26360c2358fb75b80019b957c6f"),
    "pywin32-ctypes": ("0.2.3", "pywin32_ctypes-0.2.3-py3-none-any.whl", 30756,
                       "8a1513379d709975552d202d942d9837758905c8d01eb82b8bcc30918929e7b8"),
    "packaging": ("26.4", "packaging-26.4-py3-none-any.whl", 140049,
                  "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"),
}
_OPTIONS = ("--index-url https://pypi.org/simple", "--only-binary=:all:", "--require-hashes")
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|$)", re.I)


class BuildToolchainError(RuntimeError):
    pass


def _fail(message):
    raise BuildToolchainError(message) from None


def _target():
    if (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 15)
            or sys.platform != "win32" or struct.calcsize("P") != 8
            or platform.machine().lower() not in ("amd64", "x86_64")):
        _fail("构建工具链仅支持 CPython 3.15 Windows AMD64，已停止构建")


def _target_info():
    _target()
    return LOCK_NAME, TARGET


def _local_path(path):
    path = Path(path).absolute()
    if str(path).startswith(("\\", "//")) or ".." in path.parts:
        _fail("构建校验路径不受支持，已停止构建")
    for part in (path, *path.parents):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            _fail("构建校验路径含链接或重解析点，已停止构建")
    return path


def _read(path, limit, exact=None):
    path = _local_path(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit or (exact is not None and info.st_size != exact):
        _fail("构建校验文件类型或长度不符，已停止构建")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit or (exact is not None and len(data) != exact):
        _fail("构建校验文件读取不完整，已停止构建")
    return data


def _relative(name):
    parts = name.split("/")
    if (not name or len(name) > 240 or any(ord(c) < 32 for c in name)
            or chr(92) in name or ":" in name
            or any(p in ("", ".", "..") or p.endswith((".", " ")) or _RESERVED.match(p) for p in parts)):
        _fail("构建 wheel 存在不安全路径，已停止构建")
    return PurePosixPath(name)


def validate_build_name(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 80
            or name in (".", "..") or name.endswith((".", " "))
            or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
            or _RESERVED.match(name)):
        _fail("构建产物名称不安全，已停止构建")
    return name


def validate_build_locations(root, name):
    root = _local_path(root)
    validate_build_name(name)
    for path in (root / "build", root / "dist", root / "dist" / name):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        _local_path(path)


def _wheel(path, name, pin):
    version, _filename, size, digest = pin
    raw = _read(path, size, size)
    if hashlib.sha256(raw).hexdigest() != digest:
        _fail("构建 wheel 与固定可信摘要不符，已停止构建")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) > 6000 or sum(i.file_size for i in members) > 64 * 1024 * 1024:
            _fail("构建 wheel 超过校验配额，已停止构建")
        names = [i.filename for i in members]
        if len({n.casefold() for n in names}) != len(names):
            _fail("构建 wheel 含重复路径，已停止构建")
        payload = {}
        for item in members:
            _relative(item.filename.rstrip("/"))
            if stat.S_ISLNK(item.external_attr >> 16) or item.file_size > 32 * 1024 * 1024:
                _fail("构建 wheel 条目不受支持，已停止构建")
            if not item.is_dir():
                payload[item.filename] = archive.read(item)
        metadata = [p for p in payload if len(p.split("/")) == 2 and p.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            _fail("构建 wheel 元数据不唯一，已停止构建")
        prefix = metadata[0].split("/")[0]
        record = prefix + "/RECORD"
        fields = BytesParser().parsebytes(payload[metadata[0]])
        canonical = lambda s: re.sub(r"[-_.]+", "-", s).lower()
        if canonical(fields.get("Name", "")) != name or fields.get("Version") != version:
            _fail("构建 wheel 身份不符，已停止构建")
        seen = set()
        for row in csv.reader(io.StringIO(payload[record].decode("utf-8"))):
            if len(row) != 3 or row[0] in seen or row[0] not in payload:
                _fail("构建 wheel RECORD 不完整，已停止构建")
            entry, expected, length = row
            seen.add(entry)
            if entry == record and not expected and not length:
                continue
            data = payload[entry]
            actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            if expected != "sha256=" + actual or length != str(len(data)):
                _fail("构建 wheel RECORD 校验失败，已停止构建")
        if seen != set(payload):
            _fail("构建 wheel 含未记录文件，已停止构建")
        # These eight fixed wheels install directly into site-packages. Do not
        # silently invent relocation rules for a later, differently built wheel.
        if any(p.split("/")[0].endswith(".data") for p in payload):
            _fail("构建 wheel 需要未审查的安装重定位，已停止构建")
        return payload, prefix


def _installation_roots():
    paths = sysconfig.get_paths()
    return tuple(dict.fromkeys(_local_path(paths[key]) for key in ("purelib", "platlib")))


def _runtime_import_paths(roots):
    """Restore only pywin32's fixed paths, without interpreting any .pth."""
    layouts = []
    for root in roots:
        paths = tuple(root / part for part in ("win32", "win32/lib", "pythonwin"))
        markers = (root / "pythoncom.py", *paths)
        if not any(path.exists() or path.is_symlink() for path in markers):
            continue  # The build-tools-only --version check needs no pywin32.
        paths = tuple(_local_path(path) for path in paths)
        if not all(path.is_dir() for path in paths):
            _fail("pywin32 固定导入目录不完整，已停止构建")
        layouts.append(paths)
    if len(layouts) > 1:
        _fail("pywin32 固定导入目录重复，已停止构建")
    return (*roots, *(layouts[0] if layouts else ()))


def _lock(lock_name):
    text = _read(TOOLS_DIR / lock_name, 16384).decode("utf-8")
    actual = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    expected = [*_OPTIONS, *(f"{name}=={pin[0]} --hash=sha256:{pin[3]}" for name, pin in sorted(PINS.items()))]
    if actual != expected:
        _fail("构建锁文件与可信清单不一致，已停止构建")


def _installed(payload, prefix, name, roots):
    candidates = []
    for root in roots:
        for directory in root.iterdir():
            suffix = next((s for s in (".dist-info", ".egg-info") if directory.name.endswith(s)), None)
            if suffix:
                stem = directory.name[:-len(suffix)].rsplit("-", 1)[0]
                if re.sub(r"[-_.]+", "-", stem).lower() == name:
                    candidates.append((root, directory.name))
    if len(candidates) != 1 or candidates[0][1] != prefix:
        _fail(f"构建依赖 {name} 版本缺失、重复或与固定锁不符，请在隔离环境按锁重建")
    root = candidates[0][0]
    for relative, expected in payload.items():
        if relative == prefix + "/RECORD":
            continue  # pip rewrites this; it is never used as our trust source.
        actual = _read(root / relative, len(expected), len(expected))
        if hashlib.sha256(actual).digest() != hashlib.sha256(expected).digest():
            _fail(f"构建依赖 {name} 安装内容与可信 wheel 不符，已停止构建")
    owned = {p.split("/")[0] for p in payload}
    inspected = 0
    for top in owned:
        location = _local_path(root / top)
        if not location.is_dir():
            continue
        for parent, directories, files in os.walk(location, followlinks=False):
            for directory in list(directories):
                _local_path(Path(parent) / directory)
                if directory == "__pycache__":
                    directories.remove(directory)
            for filename in files:
                inspected += 1
                if inspected > 10000:
                    _fail("构建依赖目录超过校验配额，已停止构建")
                path = _local_path(Path(parent) / filename)
                relative = path.relative_to(root).as_posix()
                generated = {prefix + "/INSTALLER", prefix + "/REQUESTED", prefix + "/direct_url.json"}
                if relative not in payload and relative not in generated and path.suffix != ".pyc":
                    _fail("构建依赖目录含未知文件，已停止构建")
    return sum(p != prefix + "/RECORD" for p in payload)


def _verify(wheelhouse):
    lock_name, target = _target_info()
    _lock(lock_name)
    wheelhouse = _local_path(wheelhouse or os.environ.get("FMJJ_BUILD_WHEELHOUSE")
                             or ROOT / "_smoking" / "build-toolchain-wheels")
    roots = _installation_roots()
    staged = {}
    count = 0
    for name, pin in sorted(PINS.items()):
        payload, prefix = _wheel(wheelhouse / pin[1], name, pin)
        count += _installed(payload, prefix, name, roots)
        if set(staged).intersection(payload):
            _fail("构建 wheel 文件所有权重叠，已停止构建")
        staged.update(payload)
    return {"target": target, "packages": len(PINS), "verified_files": count}, staged, roots


def verify_build_toolchain(*, wheelhouse=None):
    """Read/compare only; do not import build packages or trust installed RECORD."""
    try:
        return _verify(wheelhouse)[0]
    except BuildToolchainError:
        raise
    except (OSError, ValueError, KeyError, UnicodeError, csv.Error, zipfile.BadZipFile):
        _fail("构建可信材料缺失或无法校验，请按构建固定锁准备隔离环境与 wheel 目录")


_BOOTSTRAP = (
    "import json,runpy,sys; c=json.loads(sys.argv.pop(1)); "
    "sys.path.extend(c['paths']); sys.prefix=c['prefix']; "
    "sys.exec_prefix=c['exec_prefix']; sys.argv[0]='PyInstaller'; "
    "runpy.run_module('PyInstaller',run_name='__main__',alter_sys=True)"
)


def run_verified_pyinstaller(args, *, cwd, capture_output=False, text=False, timeout=1800):
    """Stage exact wheel bytes and launch without site/.pth or old pyc caches."""
    if (not isinstance(args, (list, tuple)) or not args
            or any(not isinstance(a, str) or any(ord(c) < 32 for c in a) for a in args)
            or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not 0 < timeout <= 1800 or (capture_output and list(args) != ["--version"])):
        _fail("构建进程参数不受支持，已停止构建")
    try:
        cwd = _local_path(cwd)
        _report, payload, roots = _verify(None)
        temporary_root = ROOT / "_smoking"
        temporary_root.mkdir(exist_ok=True)
        _local_path(temporary_root)
        with tempfile.TemporaryDirectory(prefix="build-toolchain-", dir=temporary_root) as temporary:
            temporary = _local_path(temporary)
            site = temporary / "site"
            site.mkdir()
            for relative, data in payload.items():
                destination = site / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            config = {"paths": [str(site), *(str(p) for p in _runtime_import_paths(roots))],
                      "prefix": sys.prefix, "exec_prefix": sys.exec_prefix}
            command = [sys.executable, "-I", "-S", "-B", "-X",
                       "pycache_prefix=" + str(temporary / "pycache"),
                       "-c", _BOOTSTRAP, json.dumps(config), *args]
            environment = {k: v for k, v in os.environ.items()
                           if not k.upper().startswith(("PYTHON", "PYINSTALLER", "_PYI_"))}
            return subprocess.run(command, cwd=cwd, env=environment, shell=False,
                                  stdin=subprocess.DEVNULL, capture_output=capture_output,
                                  text=text, timeout=timeout)
    except BuildToolchainError:
        raise
    except subprocess.TimeoutExpired:
        _fail("构建工具执行超过时限，已停止构建")
    except (OSError, ValueError, KeyError, UnicodeError, csv.Error, zipfile.BadZipFile):
        _fail("构建工具校验、隔离启动或临时目录收尾失败，已停止构建")

# ---- 打包配置 ----

# 打包后必须随包携带的引擎数据文件：(源路径, 包内相对目录)
ADD_DATA = [
    ("icon.ico", "."),  # Qt 窗口与任务栏共用，不只嵌入 exe
    ("src/toolbox/a_bogus.js", "toolbox"),
    ("src/toolbox/abogus_cli.js", "toolbox"),
    ("src/toolbox/share_codes", "toolbox/share_codes"),  # 资料分享图固定双二维码
    ("src/toolbox/_unlock_keys.json", "toolbox"),
    ("src/toolbox/bin", "toolbox/bin"),  # 内置二进制（7-Zip、Dolt）
    ("src/toolbox/cctv_cast", "toolbox/cctv_cast"),  # CCTV 投屏取流 worker 与 vendor 引擎
    ("src/skills", "skills"),  # 内置 AI Skill（设置页「下载 Skill」导出用）
    ("src/gui_qt/assets", "gui_qt/assets"),  # 音乐标签页官方风格图标
    ("src/toolbox/webui/static", "toolbox/webui/static"),  # WebUI 独立前端
]

# dist 中禁止出现的隐私/本机数据（文件名 / 目录名）
PRIVACY_FILES = {
    "cookies.json", "cookies.json.bak", "cache.json", "config.json",
    "accounts.json", "groups.json", "accounts.txt", "rename_log.log",
    "music_accounts.json", "music_groups.json", "collected.db",
}
PRIVACY_FILE_PATTERNS = [re.compile(r"^app_\d{8}_\d{6}.*\.log$")]
PRIVACY_DIRS = {"config", "logs", "download", "__pycache__"}
PRIVACY_FILES |= {
    "storage_state.json", "storage-state.json", "tcdoc_state.json",
    "github_auth.json", "webwiki_auth.json", "kugou_lite_session.json",
    "kugou_app_session.json", "kuwo_app_session.json", "douyin_login_state.json",
    "cookies", "cookies-journal", "login data", "login data-journal",
    "web data", "web data-journal", "local state",
}
PRIVACY_DIRS |= {
    "profile", "profiles", "browser_profile", "browser_profiles",
    "user_data", "user-data", "storage_state", "local storage", "session storage",
}
_PRIVACY_MAX_ENTRIES = 200_000
_PRIVACY_MAX_FILE = 8 * 1024 ** 3
_PRIVACY_MAX_TOTAL = 32 * 1024 ** 3
_PRIVACY_MAX_SECONDS = 300
_PRIVACY_CHUNK = 64 * 1024
_PRIVACY_OVERLAP = 16 * 1024
_PRIVACY_MAX_PREFIX = _PRIVACY_OVERLAP // 2
_PRIVACY_ZIP_MAX_CONTAINER = 128 * 1024 ** 2
_PRIVACY_ZIP_MAX_ENTRIES = 10_000
_PRIVACY_ZIP_MAX_FILE = 128 * 1024 ** 2
_PRIVACY_ZIP_MAX_TOTAL = 512 * 1024 ** 2
_PRIVACY_ZIP_MAX_RATIO = 250
_PRIVACY_ARCHIVE_SUFFIXES = {
    ".zip", ".whl", ".jar", ".7z", ".rar", ".gz", ".bz2", ".xz",
    ".tar", ".tgz", ".tbz", ".tbz2", ".txz",
}
_PRIVACY_SECRET_KEY = (
    rb"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    rb"secret[_-]?key|private[_-]?key|asr[_-]whisper[_-]key|"
    rb"(?:[a-z][a-z0-9]{0,63}[_-]){0,8}(?:token|password)|credential|cookie)"
)
# Quoted keys must end before the delimiter; bare keys cannot start in a URL
# query fragment such as '&token=' + encodeURIComponent(token).
_PRIVACY_QUOTED_KEY = (
    rb"(?<![a-z0-9_])(?:[\"']" + _PRIVACY_SECRET_KEY
    + rb"[\"']|(?<![^\s{,;(\[\x00-\x20])" + _PRIVACY_SECRET_KEY
    + rb")")
_PRIVACY_QUOTED_SECRET = re.compile(
    _PRIVACY_QUOTED_KEY
    + rb"\s*[:=]\s*([\"'])([^\"'\r\n]{1,512})(?:\1|(?=[^\"'\r\n]))", re.I)
_PRIVACY_ENV_SECRET = re.compile(
    rb"(?:^|[\r\n])[ \t]*" + _PRIVACY_SECRET_KEY
    # Bare ENV assignments use '=' and occupy the line; JS expressions do not.
    + rb"[ \t]*=[ \t]*(?=[^\s\"',;]{4097}|"
    rb"[^\s\"',;]{8,4096}[ \t]*(?:#|[\r\n]|$))([^\s\"',;]{8,4096})", re.I)
_PRIVACY_AUTH_SECRET = re.compile(
    rb"authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+([a-z0-9._~+/=-]{8,4096})", re.I)
_PRIVACY_PRIVATE_KEY = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----|"
    rb"(?<![a-z0-9])(?:sk-[a-z0-9_-]{20,}|gh[pousr]_[a-z0-9]{20,})", re.I)
# Assignment rules allow unbounded whitespace before a bounded value. Refuse
# overlong candidate prefixes before they can fall out of the streaming tail.
# The bounded value (at most 4097 bytes) fits in the other half. ENV trailing
# whitespace already ends its lookahead at each buffer's end-of-input.
_PRIVACY_ASSIGNMENT_PREFIXES = (
    (re.compile(_PRIVACY_QUOTED_KEY + rb"\s*(?:[:=]\s*)?", re.I), 0),
    (re.compile(rb"(?:^|[\r\n])[ \t]*(" + _PRIVACY_SECRET_KEY
                + rb"[ \t]*(?:=[ \t]*)?)", re.I), 1),
    (re.compile(rb"authorization[\"']?\s*(?:[:=]\s*[\"']?"
                rb"(?:(?:bearer|basic)\s*)?)?", re.I), 0),
)
_PRIVACY_PLACEHOLDERS = {
    b"your_api_key", b"your_token", b"your_password", b"replace_me",
    b"<api_key>", b"<token>", b"<password>", b"${api_key}", b"${token}",
}

# Only reviewed public false-positive findings are deferred, never whole files.
# Raw file SHA-256, exact byte count AND the complete finding set must match.
# Provenance/review: Progress/security/SEC-15_2026-12-03.md and
# Progress/security/RELEASE-3.0.6_2026-12-24.md. No path exception.
_PRIVACY_REVIEWED_PUBLIC = {
    # Public transport.py at 78978f3d (CRLF archive bytes): two runtime calls,
    # module.proxy_ts_token(...), are not static ENV credentials.
    "9d74619a5945787d66b0f41db6329f916ac5efdb896d1ebc123d66257a896c4d": (11720, frozenset({
        ("env", "d2642d7ebdca8a50689fed50270eabde6046a039d188ee951499da00107d3ff5"),
        ("env", "f35eaec45eaa433970b4a4b29312f7c07f5c67257f2ea08c2acc5ec1e1defee9"),
    })),
    # playwright 1.66.0: driver/node.exe.
    "0f5adbd4ce3862a1e2105a32f0eeef8343ce57292547ca2e41b2f82ffb86dc73": (99943752, frozenset({
        ("private", "2fe8cf4d6ad40f486c939dab0fac44eff3a373c06c670cd10f886ffbe90fb93c"),
        ("quoted", "88fe05620c41b3f766545ded3e521944eeda74e2652b43881346632b9a2a3432"),
        ("quoted", "8ae98686084cc6b028ca96f944209dbbefa5f6b54140aff3bc52ef954c8ab250"),
        ("quoted", "e7a19a1fbb2068b5ed254d1d7352533bb79441045d0752d2ab287cebc3a9b9da"),
    })),
    # playwright 1.66.0: driver/package/lib/coreBundle.js.
    "5fff298dfc612b706b890b3a560dea8d6eddf01007fe61f5ff4b90d0ca13b145": (3661491, frozenset({
        ("quoted", "3ba4d5270d8694d215c5b8cefb1c2436be10c677756dc6744dc4656adca14e3e"),
        ("quoted", "cdc18f34e0cabf5a8f7f2950050f3adafeda8f40dfe4364f7f83772b11881d61"),
    })),
    # playwright 1.66.0: playwright-cli/references/request-mocking.md.
    "659d700e0bdf3aab40ae6cdfc2fc79448e442d60314594b68ebc2e80deb3a16c": (3208, frozenset({
        ("quoted", "99cdea8447979782384b4617178ec57bcef321c0c083b2091ee5bb0790166048"),
    })),
    # PySide6 Essentials 6.12.1: Qt6Network.dll.
    "95736d63efbe7a83af21c48302ee943e3b3b81e06da218c42e6db0d1ceeaa9c9": (1753912, frozenset({
        ("private", "07b213c05939fb7f3f763f3ff68e73ba65d602ab7c027b9a535cb60e845ffcbb"),
        ("private", "3021d90eb9437b2d8f30e8363695c4418b5e5f1870801b5c317e9398ee0f572d"),
        ("private", "33ea101ddbe7c33be8f143a2779736d0264a4f4c8f323331a4aa9a1f72d8ab2a"),
        ("private", "8bcac7908eb950419537b91e19adc83ce2c9cbfdacf4f81157fdadfec11f7017"),
    })),
    # PySide6 Essentials 6.12.1: plugins/tls/qopensslbackend.dll.
    "2a4a8c00de0c475415d8a8c4f34e66d2e16a92e63641f9c25c047f879ac19a8e": (315192, frozenset({
        ("private", "3021d90eb9437b2d8f30e8363695c4418b5e5f1870801b5c317e9398ee0f572d"),
        ("private", "dec643eed02d96980d7003df682d77b28a23f90a6d2a0961886c8953c2e8cb4e"),
    })),
    # PySide6 Essentials 6.12.1: plugins/tls/qschannelbackend.dll.
    "f516af5fc205612431183f868734fa063567a7f862a5bc2d8e99b24d0f690680": (244536, frozenset({
        ("private", "3021d90eb9437b2d8f30e8363695c4418b5e5f1870801b5c317e9398ee0f572d"),
        ("private", "dec643eed02d96980d7003df682d77b28a23f90a6d2a0961886c8953c2e8cb4e"),
    })),
    # CPython 3.15.3 sqlite3.dll (official Windows AMD64 distribution).
    "2315ad5697237a82f2ff20be34325b09cbbb9b5d6d48c87105c859b8b6a80300": (1724128, frozenset({
        ("quoted", "8ae98686084cc6b028ca96f944209dbbefa5f6b54140aff3bc52ef954c8ab250"),
        ("quoted", "88fe05620c41b3f766545ded3e521944eeda74e2652b43881346632b9a2a3432"),
    })),
    # ONNX Runtime 1.32.0 official source build (isolated cp315 wheel SHA-256
    # 5fa590ab6eed870c36a04f981d095e19aceac0f5f2acfa10dd50d550b2a22b6f):
    # capi/onnxruntime.dll and capi/onnxruntime_pybind11_state.pyd.
    "0d3c0dc6a4de9e9f74caab2b78b201b6a4dc4d9165ae3b0c945e2b07298f3c4d": (23695872, frozenset({
        ("quoted", "8ae98686084cc6b028ca96f944209dbbefa5f6b54140aff3bc52ef954c8ab250"),
        ("quoted", "88fe05620c41b3f766545ded3e521944eeda74e2652b43881346632b9a2a3432"),
    })),
    "72c2d89a0a10b334fb89fe4a38cb3862e75adf69fb229bdb88718a0e25be51d0": (25247744, frozenset({
        ("quoted", "8ae98686084cc6b028ca96f944209dbbefa5f6b54140aff3bc52ef954c8ab250"),
        ("quoted", "88fe05620c41b3f766545ded3e521944eeda74e2652b43881346632b9a2a3432"),
    })),
    # Dolt 2.9.1 Windows AMD64 official binary (src/toolbox/bin/dolt/dolt.exe):
    # embedded SQL message "MASTER_PASSWORD = '%s'" false-positive.
    "deafdb5c65ec60dee7ff1cef3b30a12e20ce87747b201d7d173f8e49db537616": (130090496, frozenset({
        ("quoted", "cbdacf7375d14c9cc911ec5ded1a1752bab408ed0a9567b99eaa0a538d027d31"),
    })),
    # 内置二进制均放在 src/toolbox/bin，经 ADD_DATA 随包携带并在隐私扫描中检查。
}

_PRIVACY_REVIEWED_SIGNATURES = frozenset(
    item for _size, findings in _PRIVACY_REVIEWED_PUBLIC.values() for item in findings)

# 本地总结引擎与 GGUF 始终由用户按需下载，标准版和 FULL 均不得携带。
OPTIONAL_LLM_BINARY = re.compile(
    r"^(?:lib)?llama(?:[-_.].*)?\.(?:exe|dll|so(?:\.\d+)*|dylib|lib|a)$",
    re.IGNORECASE,
)

ISS_TEMPLATE = r"""; 由 tools/build.py 自动生成 — Inno Setup 6 脚本（安装目录可选 / 写注册表 / 可卸载）
; 手动编译：ISCC.exe installer.iss
; 注意：本文件里 {xxx} 是 Inno 常量（如 {app}），{{ 才是字面量大括号
#define MyAppName "封茗囧菌数据汇总库 统一维护工具箱"
#define MyAppNameEn "{APP_NAME}"
#define MyAppVersion "{APP_VERSION}"
#define MyAppPublisher "{APP_PUBLISHER}"
#define MyAppExeName "{APP_NAME}.exe"
; 版本形态：标准版留空 / FULL 版为 " FULL 版" 与 "_Full"
#define MyEditionTitle "{EDITION_TITLE}"
#define MyEditionFileSuffix "{EDITION_SUFFIX}"
#define MyEditionId "{EDITION_ID}"

; 优先用简体中文语言包（Inno 6.3+ 自带），未安装时回退英文向导
#if FileExists(CompilerPath + "\Languages\ChineseSimplified.isl")
  #define MsgFile "compiler:Languages\ChineseSimplified.isl"
#else
  #define MsgFile "compiler:Default.isl"
#endif

[Setup]
AppId={{8F6A2C71-9D4E-4B57-A3C2-7E9F01B5D384}
AppName={#MyAppName}{#MyEditionTitle}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}{#MyEditionTitle}
AppPublisher={#MyAppPublisher}
; 安装向导默认目录 = Program Files\FengMingToolbox，用户可在向导中自由修改
DefaultDirName={autopf}\{#MyAppNameEn}
DefaultGroupName={#MyAppName}
UninstallDisplayName={#MyAppName}{#MyEditionTitle}
UninstallDisplayIcon={app}\{#MyAppExeName}
OutputDir=..\dist\installer
OutputBaseFilename={#MyAppNameEn}{#MyEditionFileSuffix}_Setup_{#MyAppVersion}
{SETUP_ICON}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64

[Languages]
Name: "chs"; MessagesFile: "{#MsgFile}"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "quicklaunchicon"; Description: "{cm:CreateQuickLaunchIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\{#MyAppNameEn}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
; 运行期数据目录（日志/导出），提前授予普通用户可写权限
Name: "{app}\logs"; Permissions: users-modify
Name: "{app}\download"; Permissions: users-modify

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{userappdata}\Microsoft\Internet Explorer\Quick Launch\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: quicklaunchicon

[Registry]
; 自定义注册表项（记录安装位置/版本，供外部查询；卸载时自动清除）
Root: HKLM; Subkey: "Software\{#MyAppNameEn}"; ValueType: string; ValueName: "InstallPath"; ValueData: "{app}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\{#MyAppNameEn}"; ValueType: string; ValueName: "Version"; ValueData: "{#MyAppVersion}"; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\{#MyAppNameEn}"; ValueType: string; ValueName: "Edition"; ValueData: "{#MyEditionId}"; Flags: uninsdeletevalue
Root: HKLM; Subkey: "Software\{#MyAppNameEn}"; ValueType: string; ValueName: "Publisher"; ValueData: "{#MyAppPublisher}"; Flags: uninsdeletevalue
; 控制面板「应用与功能」的卸载条目（DisplayName/UninstallString/InstallLocation/
; DisplayIcon 等）由 Inno 自动写入 HKLM\...\CurrentVersion\Uninstall\..._is1

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即运行 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 默认保留用户数据（config\Cookie、下载记录、日志）；如需卸载时彻底清理，
; 取消下面注释：
; Type: filesandordirs; Name: "{app}\config"
; Type: filesandordirs; Name: "{app}\logs"
"""


def read_version_info() -> dict:
    ns = {}
    exec((ROOT / "src" / "version.py").read_text(encoding="utf-8"), ns)
    return {
        "APP_NAME": ns.get("APP_NAME", "FengMingToolbox"),
        "APP_DISPLAY_NAME": ns.get("APP_DISPLAY_NAME", "FengMingToolbox"),
        "APP_VERSION": ns.get("APP_VERSION", "0.0.0"),
        "APP_PUBLISHER": ns.get("APP_PUBLISHER", ""),
    }


def step(msg):
    print(f"\n=== {msg} ===")


def check_pyinstaller() -> bool:
    try:
        r = run_verified_pyinstaller(["--version"], cwd=ROOT,
                                     capture_output=True, text=True, timeout=60)
        if r.returncode == 0 and r.stdout.strip() == "6.22.3":
            print(f"PyInstaller {r.stdout.strip()} OK")
            return True
    except BuildToolchainError as exc:
        print(str(exc))
        return False
    except Exception:
        pass
    print("固定 PyInstaller 无法通过隔离版本检测，已停止构建")
    return False


def run_pyinstaller(name: str):
    # Direct callers receive the same gate, before either existing tree changes.
    validate_build_locations(ROOT, name)
    verify_build_toolchain()
    dist = ROOT / "dist" / name
    step(f"PyInstaller 打包 → dist/{name}")
    if dist.exists():
        shutil.rmtree(dist)
    build_dir = ROOT / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)

    cmd = [
        "--noconfirm", "--clean",
        "--onedir",
        "--windowed",             # 无 CMD 控制台（软件照常运行）
        "--name", name,
        "--paths", "src",
        "--exclude-module", "tkinter",
        # 环境里同时装有 PyQt5（pywebview 的 hook 会触发其收集），本项目只用 PySide6，
        # 显式排除以免 PyInstaller 报 "multiple Qt bindings" 中止
        "--exclude-module", "PyQt5",
        "--exclude-module", "PyQt5.sip",
        # 全源码零引用、纯传递依赖拖入的死重（安装包体积优化报告 2026-09-05）
        "--exclude-module", "matplotlib",
        "--exclude-module", "IPython",
        "--exclude-module", "jedi",
        "--exclude-module", "parso",
        # 选装的本地总结使用独立 llama.cpp 组件，不能误收集开发环境的 Python 绑定。
        "--exclude-module", "llama_cpp",
        # 函数体内动态 import 的模块，静态分析收不到，必须显式声明
        # （QtWebEngine 已移除：登录改走系统浏览器 + Playwright 嵌入）
        "--hidden-import", "qrcode",                        # 扫码登录二维码
    ]
    # 页面是懒加载的（main_window._page_class 用 importlib 按字符串导入），静态分析
    # 看不到 gui_qt.pages.*。注意 --collect-submodules 在 spec 执行阶段 sys.path 里
    # 还没有 src，收集结果为空（实测打包后切页报 ModuleNotFoundError: gui_qt.pages），
    # 所以这里直接按目录列出全部页面模块。
    pages_dir = ROOT / "src" / "gui_qt" / "pages"
    if pages_dir.is_dir():
        for f in sorted(pages_dir.glob("*.py")):
            if f.stem != "__init__":
                cmd += ["--hidden-import", f"gui_qt.pages.{f.stem}"]
    # 腾讯文档子模块按需导入；显式收集，保证打包后首次打开页签仍可加载。
    tcdoc_dir = ROOT / "src" / "toolbox" / "tcdoc"
    for f in sorted(tcdoc_dir.glob("*.py")):
        if f.stem != "__init__":
            cmd += ["--hidden-import", f"toolbox.tcdoc.{f.stem}"]
    # tracker 包同属函数体内懒加载（tracker 页里 from tracker.accounts 等动态 import），
    # 静态分析收不到，按包+子包目录显式声明（含 douyin_live 直播历史模块）
    tracker_dir = ROOT / "src" / "tracker"
    if tracker_dir.is_dir():
        for f in sorted(tracker_dir.glob("*.py")):
            if f.stem != "__init__":
                cmd += ["--hidden-import", f"tracker.{f.stem}"]
        collectors_dir = tracker_dir / "collectors"
        for f in sorted(collectors_dir.glob("*.py")):
            if f.stem != "__init__":
                cmd += ["--hidden-import", f"tracker.collectors.{f.stem}"]
    # 音乐账号追踪 + 定时任务：函数体内懒加载 / 无界面入口的模块，显式声明
    # （music_account.* 由 music_tracker 页动态导入；account_tracker_* 是计划任务入口）
    for mod in ("music_account.accounts", "music_account.collectors",
                "music_account.export_png", "toolbox.account_tracker_job",
                "toolbox.account_tracker_task", "toolbox.task_center"):
        cmd += ["--hidden-import", mod]
    icon = ROOT / "icon.ico"
    if icon.exists():
        cmd += ["--icon", str(icon)]
    else:
        print("（未找到 icon.ico，使用默认图标；放一个 icon.ico 到项目根即可自定义）")
    for src, dst in ADD_DATA:
        cmd += ["--add-data", f"{src};{dst}"]
    cmd.append("main.py")

    print("固定构建参数：" + " ".join(cmd))
    r = run_verified_pyinstaller(cmd, cwd=ROOT)
    if r.returncode != 0 or not (dist / f"{name}.exe").exists():
        sys.exit("PyInstaller 打包失败，请检查上方报错")
    print(f"绿色版完成：{dist}")


# ==================== 产物瘦身（安装包体积优化报告 2026-09-05） ====================
# PyInstaller 的 PySide6/playwright hook 全量拷贝运行时，以下白名单清理零功能损失：
# 1. WebEngine 调试/开发资源（F12 devtools，终端用户用不到，88MB）
# 2. 多语言文件（53 种语言 → 只留中文+英文兜底，约 92MB）
# 3. 源码零引用的 Qt DLL（3D/Charts/Pdf/Quick 风格包等，见 QT_DLL_KEEP 白名单）
PRUNE_FILES = [
    # WebEngine devtools/调试资源（*.debug.* 只服务于内嵌页 F12 调试）
    "PySide6/resources/qtwebengine_devtools_resources.debug.pak",
    "PySide6/resources/qtwebengine_resources.debug.pak",
    "PySide6/resources/qtwebengine_resources_100p.debug.pak",
    "PySide6/resources/qtwebengine_resources_200p.debug.pak",
    "PySide6/resources/v8_context_snapshot.debug.bin",
    "PySide6/resources/qtwebengine_devtools_resources.pak",
]

# Qt6*.dll 保留白名单：源码实际 import 的 5 个模块（Core/Gui/Widgets/Multimedia/
# MultimediaWidgets，2026-09-05 全源码统计）+ 各自的依赖链。WebEngine/Qml/Quick/
# WebChannel/Positioning/ShaderTools 随内嵌登录改走系统浏览器一并移除（~340MB）
QT_DLL_KEEP = {
    # 核心界面
    "Qt6Core", "Qt6Gui", "Qt6Widgets", "Qt6Network", "Qt6Svg", "Qt6OpenGL",
    "Qt6OpenGLWidgets", "Qt6Concurrent",
    # 视频预览（image_sorter）
    "Qt6Multimedia", "Qt6MultimediaWidgets",
    "Qt6SpatialAudio",
    # 其余非 Qt6* 前缀的 DLL（python310/vcruntime/avcodec 等）不受白名单管辖
}

# playwright 内置浏览器（改走系统 Edge 后整目录删除；下载兜底走用户目录）
PW_BROWSER_DIR = "playwright/driver/package/.local-browsers"

# 各语言目录的保留文件（zh-CN 主用 + en-US 兜底）
LOCALE_DIRS = [
    "PySide6/translations/qtwebengine_locales",
    "playwright/driver/package/.local-browsers/*/chrome-headless-shell-win64/locales",
]
LOCALE_KEEP = {"zh-CN.pak", "en-US.pak"}
QM_KEEP = {"qt_zh_CN.qm", "qtbase_zh_CN.qm"}


def _prune_report(removed: list, tag: str):
    if removed:
        mb = sum(s for _, s in removed) / 1048576
        print(f"  [{tag}] 删除 {len(removed)} 项，共 {mb:.1f} MB")


def prune(name: str):
    step("产物瘦身（调试资源 / 多语言 / 未用 Qt 模块）")
    internal = ROOT / "dist" / name / "_internal"
    if not internal.is_dir():
        return
    total_removed = []

    # 1. 指定文件（debug/devtools 资源）
    removed = []
    for rel in PRUNE_FILES:
        p = internal / rel
        if p.is_file():
            removed.append((rel, p.stat().st_size))
            p.unlink()
    _prune_report(removed, "调试资源")
    total_removed += removed

    # 2. Qt DLL 白名单之外的删除（Qt6*.dll）
    removed = []
    for p in (internal / "PySide6").glob("Qt6*.dll"):
        stem = p.stem  # Qt63DCore → 去掉 .dll
        if stem not in QT_DLL_KEEP:
            removed.append((p.name, p.stat().st_size))
            p.unlink()
    # 未用模块的 pyd 同步删除（源码 import 的 5 个模块 + QtMultimedia 的 shiboken
    # 内部依赖 QtNetwork——实测 import QtMultimedia 必拉起 QtNetwork.pyd，漏删即崩；
    # QtOpenGL.pyd 8.3MB 是大头）
    PYD_KEEP = {"QtCore", "QtGui", "QtWidgets", "QtNetwork", "QtMultimedia",
                "QtMultimediaWidgets"}
    for p in (internal / "PySide6").glob("*.pyd"):
        if p.name[:-4] not in PYD_KEEP:
            removed.append((p.name, p.stat().st_size))
            p.unlink()
    _prune_report(removed, "未用Qt模块")
    total_removed += removed

    # 3. QML 插件树（Widgets 应用不加载 QML；WebEngine 需要的核心 QtQuick 已在 DLL 白名单）
    #    实测删 qml/ 前先验证 WebEngine 登录窗，见报告二级方案
    qml = internal / "PySide6" / "qml"
    if qml.is_dir():
        removed = [("qml/", sum(f.stat().st_size for f in qml.rglob("*") if f.is_file()))]
        shutil.rmtree(qml)
        _prune_report(removed, "QML插件树")
        total_removed += removed

    # 4. playwright 内置浏览器（走系统 Edge 方案后不再打包）
    removed = []
    lb = internal / PW_BROWSER_DIR
    if lb.is_dir():
        size = sum(f.stat().st_size for f in lb.rglob("*") if f.is_file())
        removed.append((PW_BROWSER_DIR, size))
        shutil.rmtree(lb)
        _prune_report(removed, "PW内置浏览器")
        total_removed += removed

    # 5. 多语言 → 只留中英
    removed = []
    for pattern in LOCALE_DIRS:
        for loc_dir in internal.glob(pattern):
            if not loc_dir.is_dir():
                continue
            for pak in loc_dir.iterdir():
                if pak.is_file() and pak.name not in LOCALE_KEEP:
                    removed.append((str(pak.relative_to(internal)), pak.stat().st_size))
                    pak.unlink()
    trans = internal / "PySide6" / "translations"
    if trans.is_dir():
        for qm in trans.iterdir():
            if qm.is_file() and qm.suffix == ".qm" and qm.name not in QM_KEEP:
                removed.append((qm.name, qm.stat().st_size))
                qm.unlink()
    _prune_report(removed, "多余语言")
    total_removed += removed

    if total_removed:
        mb = sum(s for _, s in total_removed) / 1048576
        print(f"  瘦身合计：{len(total_removed)} 项，{mb:.1f} MB")
    else:
        print("  无可清理项")


class _PrivacyScanError(Exception):
    """Contains only a fixed rule label, never a filename, value or exception text."""


def _privacy_tick(state, *, entry=False):
    if entry:
        state["entries"] += 1
    if (state["entries"] > _PRIVACY_MAX_ENTRIES
            or time.monotonic() - state["started"] > _PRIVACY_MAX_SECONDS):
        raise _PrivacyScanError("扫描条目或时间超过限额")


def _privacy_path_rule(parts, is_dir):
    folded = tuple(part.casefold() for part in parts)
    leaf = folded[-1]
    if any(part in PRIVACY_DIRS for part in folded[:-1] if part):
        raise _PrivacyScanError("本机数据或浏览器用户目录")
    if is_dir:
        if leaf in PRIVACY_DIRS or leaf == "llama_cpp" or folded[-2:] == ("optional_components", "local_llm"):
            raise _PrivacyScanError("本机数据或选装推理目录")
        return
    if (leaf == ".env" or leaf.startswith(".env.")
            or any(leaf == blocked or ("." in blocked and leaf.startswith(blocked + "."))
                   for blocked in PRIVACY_FILES if blocked != "config.json")
            or any(pattern.match(leaf) for pattern in PRIVACY_FILE_PATTERNS)):
        raise _PrivacyScanError("凭据、登录快照或本机数据文件")
    # Model parameter files get only a filename exception, never a content exception.
    if (leaf.startswith("config.json.")
            or leaf == "config.json" and not (len(folded) >= 3 and folded[0] == "models")):
        raise _PrivacyScanError("本机配置文件")
    if (".gguf" in (suffix.casefold() for suffix in Path(leaf).suffixes)
            or OPTIONAL_LLM_BINARY.fullmatch(leaf)
            or leaf.startswith("llama_cpp_python-")):
        raise _PrivacyScanError("选装推理组件")


def _privacy_check_content(data, pending=None):
    # Removing NULs also covers UTF-16/32 ASCII credentials without decoding binaries.
    data = data.replace(b"\x00", b"")
    for pattern, group in _PRIVACY_ASSIGNMENT_PREFIXES:
        for match in pattern.finditer(data):
            if match.end(group) - match.start(group) > _PRIVACY_MAX_PREFIX:
                raise _PrivacyScanError("凭据候选前缀超过扫描限额")
    def finding(label, match, rule):
        signature = (label, hashlib.sha256(match.group(0)).hexdigest())
        if pending is not None and signature in _PRIVACY_REVIEWED_SIGNATURES:
            pending.add(signature)
            return
        raise _PrivacyScanError(rule)
    for match in _PRIVACY_PRIVATE_KEY.finditer(data):
        finding("private", match, "私钥或高置信密钥内容")
    for label, pattern, group in (("quoted", _PRIVACY_QUOTED_SECRET, 2),
                                  ("env", _PRIVACY_ENV_SECRET, 1),
                                  ("auth", _PRIVACY_AUTH_SECRET, 1)):
        for match in pattern.finditer(data):
            if match.group(group).strip().lower() not in _PRIVACY_PLACEHOLDERS:
                finding(label, match, "疑似凭据赋值或认证头内容")


def _privacy_archive_kind(head, suffix):
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if (suffix in _PRIVACY_ARCHIVE_SUFFIXES
            or head.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07",
                                b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00"))
            or head[257:263] in (b"ustar\x00", b"ustar ")):
        return "unsupported"
    return ""


def _privacy_read_stream(stream, limit, state, *, expanded=False, nested=False):
    actual, tail, head = 0, b"", b""
    digest, pending = hashlib.sha256(), set()
    while True:
        _privacy_tick(state)
        chunk = stream.read(min(_PRIVACY_CHUNK, limit - actual + 1))
        if not chunk:
            break
        if len(head) < 512:
            head = (head + chunk)[:512]
            if nested and _privacy_archive_kind(head, ""):
                raise _PrivacyScanError("不支持的嵌套归档")
        actual += len(chunk)
        state["bytes"] += len(chunk)
        if expanded:
            state["expanded"] += len(chunk)
        if (actual > limit or state["bytes"] > _PRIVACY_MAX_TOTAL
                or state["expanded"] > _PRIVACY_ZIP_MAX_TOTAL):
            raise _PrivacyScanError("扫描读取大小超过限额")
        digest.update(chunk)
        # Retain the same NUL-free view that the rules inspect. Raw NUL padding
        # must not evict a candidate that is still adjacent in that view.
        view = tail + chunk.replace(b"\x00", b"")
        _privacy_check_content(view, pending)
        tail = view[-_PRIVACY_OVERLAP:]
    if pending:
        reviewed = _PRIVACY_REVIEWED_PUBLIC.get(digest.hexdigest())
        if reviewed is None or actual != reviewed[0] or pending != reviewed[1]:
            raise _PrivacyScanError("疑似凭据内容不匹配已核对公开字节")
    return actual, head


def _privacy_zip_directory(stream, state):
    """Bound the central directory before ZipFile allocates per-entry objects."""
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    if size > _PRIVACY_ZIP_MAX_CONTAINER:
        raise _PrivacyScanError("归档容器大小超过限额")
    stream.seek(max(0, size - 65557))
    tail = stream.read(65557)
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or len(tail) - end < 22:
        raise _PrivacyScanError("归档目录记录损坏")
    record = tail[end:end + 22]
    number = lambda begin, length: int.from_bytes(record[begin:begin + length], "little")
    count, directory_size, offset = number(10, 2), number(12, 4), number(16, 4)
    if (number(4, 2) or number(6, 2) or number(8, 2) != count
            or count == 0xffff or offset == 0xffffffff or directory_size == 0xffffffff
            or count > _PRIVACY_ZIP_MAX_ENTRIES
            or end + 22 + number(20, 2) != len(tail)
            or offset + directory_size != size - len(tail) + end):
        raise _PrivacyScanError("归档目录数量、格式或边界不受支持")
    stream.seek(offset)
    actual, remaining = 0, directory_size
    while remaining:
        _privacy_tick(state)
        header = stream.read(46)
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            raise _PrivacyScanError("归档目录记录损坏")
        entry_size = 46 + sum(int.from_bytes(header[pos:pos + 2], "little") for pos in (28, 30, 32))
        actual += 1
        if entry_size > remaining or actual > _PRIVACY_ZIP_MAX_ENTRIES:
            raise _PrivacyScanError("归档目录条目超过限额")
        stream.seek(entry_size - 46, os.SEEK_CUR)
        remaining -= entry_size
    if actual != count:
        raise _PrivacyScanError("归档目录条目数不符")
    stream.seek(0)
    return offset


def _privacy_zip_layout(stream, entries, directory_offset, state):
    """Reject unindexed local records, gaps and inconsistent data descriptors."""
    end, offsets = 0, {}
    for info in sorted(entries, key=lambda entry: entry.header_offset):
        _privacy_tick(state)
        if info.header_offset != end:
            raise _PrivacyScanError("归档存在未索引内容或重叠记录")
        stream.seek(end)
        header = stream.read(30)
        if len(header) != 30 or header[:4] != b"PK\x03\x04":
            raise _PrivacyScanError("归档本地记录损坏")
        number = lambda begin, length: int.from_bytes(header[begin:begin + length], "little")
        if number(6, 2) != info.flag_bits or number(8, 2) != info.compress_type:
            raise _PrivacyScanError("归档本地记录与目录不符")
        if not info.flag_bits & 8 and (number(14, 4), number(18, 4), number(22, 4)) != (
                info.CRC, info.compress_size, info.file_size):
            raise _PrivacyScanError("归档本地大小或校验记录不符")
        offsets[info.header_offset] = end + 30 + number(26, 2) + number(28, 2)
        end = offsets[info.header_offset] + info.compress_size
        if info.flag_bits & 8:
            stream.seek(end)
            descriptor = stream.read(16)
            skip = 4 if descriptor.startswith(b"PK\x07\x08") else 0
            if len(descriptor) < skip + 12 or tuple(int.from_bytes(
                    descriptor[pos:pos + 4], "little") for pos in (skip, skip + 4, skip + 8)) != (
                    info.CRC, info.compress_size, info.file_size):
                raise _PrivacyScanError("归档数据描述记录不符")
            end += skip + 12
        if end > directory_offset:
            raise _PrivacyScanError("归档本地记录越界")
    if end != directory_offset:
        raise _PrivacyScanError("归档存在未索引内容")
    return offsets


def _privacy_zip_deflate_boundary(stream, info, data_offset, state):
    """ZipExtFile truncates to declared size; independently verify the full stream."""
    stream.seek(data_offset)
    remaining, produced = info.compress_size, 0
    decoder = zlib.decompressobj(-15)
    while remaining:
        _privacy_tick(state)
        chunk = stream.read(min(_PRIVACY_CHUNK, remaining))
        if not chunk:
            raise _PrivacyScanError("归档压缩流不完整")
        remaining -= len(chunk)
        while chunk:
            _privacy_tick(state)
            value = decoder.decompress(chunk, min(_PRIVACY_CHUNK, info.file_size - produced + 1))
            produced += len(value)
            if produced > info.file_size:
                raise _PrivacyScanError("归档真实展开大小与声明不符")
            chunk = decoder.unconsumed_tail
            if decoder.unused_data or (decoder.eof and (chunk or remaining)):
                raise _PrivacyScanError("归档压缩流包含未校验尾部")
    if not decoder.eof or produced != info.file_size:
        raise _PrivacyScanError("归档压缩流长度或终止标记不符")


def _privacy_zip(stream, state):
    try:
        directory_offset = _privacy_zip_directory(stream, state)
        with zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            if len(entries) > _PRIVACY_ZIP_MAX_ENTRIES:
                raise _PrivacyScanError("归档条目超过限额")
            data_offsets = _privacy_zip_layout(stream, entries, directory_offset, state)
            seen, declared = set(), 0
            for info in entries:
                _privacy_tick(state, entry=True)
                raw = info.orig_filename
                parts = tuple(raw.rstrip("/").split("/"))
                if (raw != info.filename or any(part in ("", ".", "..") for part in parts)
                        or any(part.endswith((".", " ")) or any(
                            ord(char) < 32 or char in '\\:"<>|?*' for char in part) for part in parts)):
                    raise _PrivacyScanError("归档路径不安全")
                key = "/".join(parts).casefold()
                if key in seen:
                    raise _PrivacyScanError("归档路径重复")
                seen.add(key)
                mode = stat.S_IFMT(info.external_attr >> 16)
                if (mode not in (0, stat.S_IFREG, stat.S_IFDIR) or info.external_attr & 0x400
                        or info.flag_bits & 1
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise _PrivacyScanError("归档包含链接、加密或不支持的格式")
                _privacy_path_rule(parts, info.is_dir())
                declared += info.file_size
                if (info.file_size < 0 or info.file_size > _PRIVACY_ZIP_MAX_FILE
                        or declared > _PRIVACY_ZIP_MAX_TOTAL
                        or (info.compress_type == zipfile.ZIP_STORED and info.compress_size != info.file_size)
                        or info.file_size > max(1, info.compress_size) * _PRIVACY_ZIP_MAX_RATIO):
                    raise _PrivacyScanError("归档展开大小或压缩比超过限额")
                if info.is_dir():
                    if info.file_size:
                        raise _PrivacyScanError("归档目录格式错误")
                elif Path(parts[-1]).suffix.casefold() in _PRIVACY_ARCHIVE_SUFFIXES:
                    raise _PrivacyScanError("不支持的嵌套归档")
                with archive.open(info) as item:
                    if info.compress_type == zipfile.ZIP_DEFLATED:
                        _privacy_zip_deflate_boundary(stream, info, data_offsets[info.header_offset], state)
                    actual, _head = _privacy_read_stream(item, info.file_size, state, expanded=True, nested=True)
                if actual != info.file_size:
                    raise _PrivacyScanError("归档读取长度不符")
    except _PrivacyScanError:
        raise
    except Exception:
        raise _PrivacyScanError("归档无法完整校验") from None


def _privacy_lstat(path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise _PrivacyScanError("不允许链接或重解析点")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise _PrivacyScanError("不允许特殊文件")
    return info


def _privacy_file(path, expected, state):
    if expected.st_size < 0 or expected.st_size > _PRIVACY_MAX_FILE:
        raise _PrivacyScanError("扫描单文件大小超过限额")
    # Recheck parents before opening, and the opened file identity before reading.
    for parent in path.parents:
        _privacy_lstat(parent)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if ((opened.st_dev, opened.st_ino, opened.st_size)
                != (expected.st_dev, expected.st_ino, expected.st_size) or opened.st_nlink != 1):
            raise _PrivacyScanError("扫描文件在打开时发生变化")
        actual, head = _privacy_read_stream(stream, expected.st_size, state)
        if actual != expected.st_size:
            raise _PrivacyScanError("扫描文件长度发生变化")
        kind = _privacy_archive_kind(head, path.suffix.casefold())
        if kind == "unsupported":
            raise _PrivacyScanError("不支持完整校验的归档格式")
        if kind == "zip":
            if expected.st_size > _PRIVACY_ZIP_MAX_CONTAINER:
                raise _PrivacyScanError("归档容器大小超过限额")
            stream.seek(0)
            _privacy_zip(stream, state)
        after = os.fstat(stream.fileno())
        if (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
            raise _PrivacyScanError("扫描文件在读取时发生变化")
        current = _privacy_lstat(path)
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
                opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns):
            raise _PrivacyScanError("扫描路径在读取时发生变化")


def privacy_scan(name: str):
    """Fail closed on names, bounded raw content and one ZIP layer; never print matches."""
    step("隐私扫描（文件名、凭据内容及受控 ZIP）")
    state = {"entries": 0, "bytes": 0, "expanded": 0, "started": time.monotonic()}
    try:
        if (not isinstance(name, str) or name in ("", ".", "..")
                or name.endswith((".", " ")) or any(char in name for char in "/\\:\x00")):
            raise _PrivacyScanError("产物名称不安全")
        dist = ROOT.absolute() / "dist" / name
        for path in (dist, *dist.parents):
            if not stat.S_ISDIR(_privacy_lstat(path).st_mode):
                raise _PrivacyScanError("产物根目录不存在或不可用")
        def walk_error(_error):
            raise _PrivacyScanError("目录无法完整遍历")
        for folder, dirs, files in os.walk(dist, followlinks=False, onerror=walk_error):
            _privacy_tick(state)
            for leaf in dirs + files:
                _privacy_tick(state, entry=True)
                path = Path(folder) / leaf
                info = _privacy_lstat(path)
                is_dir = stat.S_ISDIR(info.st_mode)
                _privacy_path_rule(path.relative_to(dist).parts, is_dir)
                if not is_dir:
                    _privacy_file(path, info, state)
    except _PrivacyScanError as exc:
        sys.exit("隐私扫描未通过（" + str(exc) + "）；已阻止分发，未输出文件名或匹配内容")
    except Exception:
        sys.exit("隐私扫描未能完整执行；已阻止分发，未输出底层错误或文件内容")
    print("扫描通过：受控文件名、原始内容及单层 ZIP 检查完成；未解析 PE/模型内部压缩资源")


def find_iscc() -> str | None:
    exe = shutil.which("ISCC.exe")
    if exe:
        return exe
    candidates = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 7", "ISCC.exe"),  # 按用户安装
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Inno Setup 6", "ISCC.exe"),
        r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe",
        r"C:\Program Files\Inno Setup 7\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        r"C:\Program Files\Inno Setup 6\ISCC.exe",
        r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe",
        r"C:\Program Files\Inno Setup 5\ISCC.exe",
    ]
    for p in candidates:
        if p and Path(p).exists():
            return p
    return None


def write_sha256sums(exes: list) -> Path:
    """生成客户端更新要用的校验文件（每个安装包一行，必须随 Release 上传）。"""
    import hashlib

    lines = []
    for exe in exes:
        h = hashlib.sha256()
        with exe.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        lines.append(f"{h.hexdigest()}  {exe.name}")
    sums = Path(exes[0]).parent / "SHA256SUMS.txt"
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sums


def installer_path(name: str, version: str, edition: str = "standard") -> Path:
    suffix = "_Full" if edition == "full" else ""
    return ROOT / "dist" / "installer" / f"{name}{suffix}_Setup_{version}.exe"


# ---- FULL 内置版：组件准备与装配 ----
WHISPER_MODELS = ("base",)


def prepare_full_vendor():
    """FULL requires a complete reviewed per-file manifest, never host caches."""
    sys.exit("FULL 准备已停止：CLIP 与浏览器缺发布者独立完整性清单，"
             "完整组件分发许可及逐文件收集尚未验收；未读取或复制本机组件")


def stage_full_bundle(dist: Path):
    """Do not silently package an incomplete or unverified FULL edition."""
    sys.exit("FULL 装配已停止：完整可信组件清单尚未验收；"
             "未复制供应商目录或写入 FULL_EDITION")


def build_installer(name: str, ver: dict, edition: str = "standard"):
    step("生成 Inno Setup 安装器")
    iss_dir = ROOT / "build"
    iss_dir.mkdir(exist_ok=True)
    iss = iss_dir / "installer.iss"
    # 安装器 exe 图标：项目根 icon.ico（iss 在 build/ 下编译，相对路径 ..\）
    setup_icon = ("SetupIconFile=..\\icon.ico" if (ROOT / "icon.ico").exists()
                  else "; 未找到项目根 icon.ico，安装器使用 Inno 默认图标")
    iss.write_text(
        ISS_TEMPLATE
        .replace("{APP_NAME}", name)
        .replace("{APP_VERSION}", ver["APP_VERSION"])
        .replace("{APP_PUBLISHER}", ver["APP_PUBLISHER"])
        .replace("{EDITION_TITLE}", " FULL 版" if edition == "full" else "")
        .replace("{EDITION_SUFFIX}", "_Full" if edition == "full" else "")
        .replace("{EDITION_ID}", edition)
        .replace("{SETUP_ICON}", setup_icon),
        encoding="utf-8-sig",  # BOM：保证 ISCC 正确识别 UTF-8 中文
    )
    print(f"安装脚本已生成：{iss}")

    iscc = find_iscc()
    if not iscc:
        print("未找到 Inno Setup（ISCC.exe），无法自动编译安装器。")
        print("  1) 安装 Inno Setup 6：https://jrsoftware.org/isdl.php")
        print("  2) 重跑 python tools/build.py --skip-build")
        return

    out = ROOT / "dist" / "installer"
    r = subprocess.run([iscc, str(iss)], cwd=iss_dir)
    exe = installer_path(name, ver["APP_VERSION"], edition)
    if r.returncode == 0 and exe.exists():
        print(f"安装器完成：{exe}（{exe.stat().st_size / 1048576:.1f} MB）")
    else:
        sys.exit("安装器编译失败，请查看 ISCC 输出")


def main():
    ap = argparse.ArgumentParser(description="封茗囧菌工具箱 打包脚本")
    ap.add_argument("--name", default=None, help="产物/exe 名称（默认取 version.py 的 APP_NAME）")
    ap.add_argument("--skip-build", action="store_true", help="跳过 PyInstaller，仅重新生成安装器")
    ap.add_argument("--no-installer", action="store_true", help="只打绿色版，不出安装器")
    ap.add_argument("--edition", choices=("standard", "full"), default="standard",
                    help="standard=标准版（默认）；full=FULL 内置版（需先 --prepare-full）")
    ap.add_argument("--prepare-full", action="store_true",
                    help="收集 FULL 版内置组件到 build_full_vendor/ 后退出")
    args = ap.parse_args()

    if args.prepare_full:
        prepare_full_vendor()
        return
    if args.edition == "full":
        # Validate before PyInstaller can clean shared build/dist directories.
        prepare_full_vendor()
    try:
        verify_build_toolchain()
    except BuildToolchainError as exc:
        sys.exit(str(exc))
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))
    from toolbox.dependency_lock import DependencyLockError, verify_runtime_lock
    try:
        verify_runtime_lock()
    except DependencyLockError as exc:
        sys.exit(str(exc))

    ver = read_version_info()
    try:
        name = validate_build_name(args.name if args.name is not None else ver["APP_NAME"])
        validate_build_locations(ROOT, name)
    except BuildToolchainError as exc:
        sys.exit(str(exc))
    print(f"应用：{ver['APP_DISPLAY_NAME']}  v{ver['APP_VERSION']}  制作：{ver['APP_PUBLISHER']}")
    print(f"产物名：{name}  形态：{args.edition}")

    if not args.skip_build:
        if not check_pyinstaller():
            sys.exit(1)
        try:
            run_pyinstaller(name)
        except BuildToolchainError as exc:
            sys.exit(str(exc))
        prune(name)

    if args.edition == "full":
        stage_full_bundle(ROOT / "dist" / name)

    privacy_scan(name)

    if args.no_installer:
        print("\n完成（--no-installer：未生成安装器）")
        return

    build_installer(name, ver, args.edition)
    version = ver["APP_VERSION"]
    existing = [p for p in (installer_path(name, version, "standard"),
                            installer_path(name, version, "full")) if p.exists()]
    if existing:
        sums = write_sha256sums(existing)
        print(f"\n校验文件：{sums}（{len(existing)} 行）")
        if args.edition == "full" and len(existing) < 2:
            print("  警告：本机没有同版本标准版安装器，校验文件只有 FULL 一行；"
                  "发布前请先构建标准版")
        print("  上传 Release 时请把 SHA256SUMS.txt 与安装包一起附上，"
              "客户端更新会强校验（缺文件则只允许手动下载）。")

    print("\n全部完成")
    print(f"  绿色版：dist\\{name}\\{name}.exe（无 CMD 窗口，双击即用）")
    print(f"  安装器：dist\\installer\\{installer_path(name, version, args.edition).name}"
          "（可选目录/注册表/可卸载）")


if __name__ == "__main__":
    main()

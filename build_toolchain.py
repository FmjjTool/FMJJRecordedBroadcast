"""Read-only wheel/installed-payload gate for the scoped Windows build tools.

This does not audit CPython, native libraries, runtime hooks or Inno Setup.
It never downloads or installs packages. Prepare an isolated build environment
and the hash-locked wheels separately; see the SEC-14 audit report.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import platform
import re
import stat
import struct
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
LOCK_NAME = "requirements-build.lock.cp312-win_amd64.txt"
LOCK_NAME_315 = "requirements-build.lock.cp315-win_amd64.txt"
TARGET = "CPython 3.12 Windows AMD64 (build packages only)"
TARGET_315 = "CPython 3.15 Windows AMD64 (build packages only)"
# name: version, wheel filename, bytes, independently pinned PyPI SHA-256
# The same 8 version-independent wheels are pinned for CPython 3.12 and 3.15.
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
    if (sys.implementation.name != "cpython" or sys.version_info[:2] not in ((3, 12), (3, 15))
            or sys.platform != "win32" or struct.calcsize("P") != 8
            or platform.machine().lower() not in ("amd64", "x86_64")):
        _fail("构建工具链尚无此 Python / 平台的已验证固定锁，已停止构建")


def _target_info():
    _target()
    if sys.version_info[:2] == (3, 15):
        return LOCK_NAME_315, TARGET_315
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
    text = _read(ROOT / lock_name, 16384).decode("utf-8")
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


def main():
    parser = argparse.ArgumentParser(description="只读校验固定构建工具链；不下载、安装或构建")
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(verify_build_toolchain(wheelhouse=args.wheelhouse), ensure_ascii=False))
    except BuildToolchainError as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()

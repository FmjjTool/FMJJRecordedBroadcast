"""一键打包脚本：PyInstaller 绿色版 + Inno Setup 安装器。

用法：
  python build.py                   # 完整流程：清理 → PyInstaller → 隐私扫描 → 生成/编译安装器
  python build.py --skip-build      # 跳过 PyInstaller（复用 dist/），只重新生成并编译安装器
  python build.py --no-installer    # 只出绿色版，不生成安装器
  python build.py --name 名称        # 自定义产物目录/exe 名（默认 FengMingToolbox）

产物：
  dist/<NAME>/                              绿色版（双击 exe 直接用，无 CMD 窗口）
  dist/installer/<NAME>_Setup_v<版本>.exe   安装器（可选安装位置 / 写注册表 / 控制面板可卸载）

隐私保证：
  打包只收集代码模块 + 引擎资源（a_bogus.js 等），绝不携带 config/cookies.json、
  追踪账号等本机数据；打包完成后自动扫描 dist，发现隐私文件立即报错中止。
  安装包首次运行时由 init_all_configs() 重新生成默认配置。

依赖：
  pip install pyinstaller
  安装器（可选）：Inno Setup 6 — https://jrsoftware.org/isdl.php
"""

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 打包后必须随包携带的引擎数据文件：(源路径, 包内相对目录)
ADD_DATA = [
    ("icon.ico", "."),  # Qt 窗口与任务栏共用，不只嵌入 exe
    ("src/toolbox/a_bogus.js", "toolbox"),
    ("src/toolbox/abogus_cli.js", "toolbox"),
    ("src/toolbox/_unlock_keys.json", "toolbox"),
    ("src/toolbox/bin", "toolbox/bin"),  # 内置 7-Zip（rar/7z/zip 解压与压缩）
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
_PRIVACY_QUOTED_SECRET = re.compile(
    rb"(?<![a-z0-9_])(?:[\"']" + _PRIVACY_SECRET_KEY
    + rb"[\"']|(?<![^\s{,;(\[\x00-\x20])" + _PRIVACY_SECRET_KEY
    + rb")\s*[:=]\s*([\"'])([^\"'\r\n]{1,512})(?:\1|(?=[^\"'\r\n]))", re.I)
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
_PRIVACY_PLACEHOLDERS = {
    b"your_api_key", b"your_token", b"your_password", b"replace_me",
    b"<api_key>", b"<token>", b"<password>", b"${api_key}", b"${token}",
}

# 本地总结引擎与 GGUF 始终由用户按需下载，标准版和 FULL 均不得携带。
OPTIONAL_LLM_BINARY = re.compile(
    r"^(?:lib)?llama(?:[-_.].*)?\.(?:exe|dll|so(?:\.\d+)*|dylib|lib|a)$",
    re.IGNORECASE,
)

ISS_TEMPLATE = r"""; 由 build.py 自动生成 — Inno Setup 6 脚本（安装目录可选 / 写注册表 / 可卸载）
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
        r = subprocess.run([sys.executable, "-m", "PyInstaller", "--version"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            print(f"PyInstaller {r.stdout.strip()} OK")
            return True
    except Exception:
        pass
    print("未检测到 PyInstaller，请先安装：pip install pyinstaller")
    return False


def run_pyinstaller(name: str):
    dist = ROOT / "dist" / name
    step(f"PyInstaller 打包 → dist/{name}")
    if dist.exists():
        shutil.rmtree(dist)
    build_dir = ROOT / "build"
    if build_dir.exists():
        shutil.rmtree(build_dir)

    cmd = [
        sys.executable, "-m", "PyInstaller",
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

    print(" ".join(cmd))
    r = subprocess.run(cmd, cwd=ROOT)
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


def optional_llm_bundle_hits(root: Path) -> list[str]:
    """只读检查误混入产物/供应商目录的选装本地总结组件，不删除或改写文件。"""
    hits = []
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        parts = tuple(part.casefold() for part in rel.parts)
        if path.is_dir():
            if (parts[-2:] == ("optional_components", "local_llm")
                    or path.name.casefold() == "llama_cpp"):
                hits.append(f"[可选推理目录] {rel}")
            continue
        if ".gguf" in (suffix.casefold() for suffix in path.suffixes):
            hits.append(f"[可选语言模型] {rel}")
        elif OPTIONAL_LLM_BINARY.fullmatch(path.name):
            hits.append(f"[可选推理程序] {rel}")
        elif path.name.casefold().startswith("llama_cpp_python-"):
            hits.append(f"[可选推理安装包] {rel}")
    return hits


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


def _privacy_check_content(data):
    # Removing NULs also covers UTF-16/32 ASCII credentials without decoding binaries.
    data = data.replace(b"\x00", b"")
    if _PRIVACY_PRIVATE_KEY.search(data):
        raise _PrivacyScanError("私钥或高置信密钥内容")
    for pattern, group in ((_PRIVACY_QUOTED_SECRET, 2),
                           (_PRIVACY_ENV_SECRET, 1), (_PRIVACY_AUTH_SECRET, 1)):
        for match in pattern.finditer(data):
            if match.group(group).strip().lower() not in _PRIVACY_PLACEHOLDERS:
                raise _PrivacyScanError("疑似凭据赋值或认证头内容")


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
    while True:
        _privacy_tick(state)
        chunk = stream.read(min(_PRIVACY_CHUNK, limit - actual + 1))
        if not chunk:
            break
        if not head:
            head = chunk[:512]
            if nested and _privacy_archive_kind(head, ""):
                raise _PrivacyScanError("不支持的嵌套归档")
        actual += len(chunk)
        state["bytes"] += len(chunk)
        if expanded:
            state["expanded"] += len(chunk)
        if (actual > limit or state["bytes"] > _PRIVACY_MAX_TOTAL
                or state["expanded"] > _PRIVACY_ZIP_MAX_TOTAL):
            raise _PrivacyScanError("扫描读取大小超过限额")
        _privacy_check_content(tail + chunk)
        tail = (tail + chunk)[-_PRIVACY_OVERLAP:]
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
# 供应商目录放在 build/ 之外，避免 run_pyinstaller 清理 build/ 时被删。
FULL_VENDOR = ROOT / "build_full_vendor"
WHISPER_MODELS = ("base",)


def _download_file(url: str, dest: Path, label: str):
    import requests

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        print(f"  已存在：{label}")
        return
    tmp = dest.with_name(dest.name + ".part")
    print(f"  下载：{label}")
    with requests.get(url, stream=True, timeout=(15, 180)) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(1024 * 256):
                if chunk:
                    f.write(chunk)
    tmp.replace(dest)


def prepare_full_vendor():
    """把 FULL 版需要的一切外部组件收集到 build_full_vendor/（只需跑一次）。"""
    step("准备 FULL 版内置组件")
    vendor = FULL_VENDOR
    (vendor / "bin").mkdir(parents=True, exist_ok=True)
    (vendor / "models").mkdir(parents=True, exist_ok=True)
    (vendor / "browsers").mkdir(parents=True, exist_ok=True)

    for exe in ("ffmpeg.exe", "ffprobe.exe"):
        dst = vendor / "bin" / exe
        if dst.exists():
            print(f"  已存在：bin/{exe}")
            continue
        src = shutil.which(exe)
        if not src:
            sys.exit(f"本机未找到 {exe}，请先安装 FFmpeg（或手动放入 {dst}）")
        shutil.copy2(src, dst)
        print(f"  复制：{exe} ← {src}")

    src = ROOT / "models" / "whisper-faster.exe"
    dst = vendor / "models" / "whisper-faster.exe"
    if not dst.exists():
        if not src.is_file():
            sys.exit(f"未找到本地转写程序：{src}")
        shutil.copy2(src, dst)
        print("  复制：whisper-faster.exe")

    sys.path.insert(0, str(ROOT / "src"))
    from toolbox import asr_engine, image_embedding

    for key in WHISPER_MODELS:
        folder = vendor / "models" / f"faster-whisper-{key}"
        if (folder / "model.bin").is_file():
            print(f"  已存在：faster-whisper-{key}")
            continue
        files = asr_engine._repo_file_list(key)
        if not files:
            sys.exit(f"模型 {key} 文件列表为空，请检查网络")
        repo = asr_engine.MODEL_REPO_TPL.format(key=key)
        for item in files:
            rel = item["Path"]
            url = asr_engine.MODELSCOPE_RESOLVE.format(repo=repo, path=rel)
            _download_file(url, folder / rel, f"faster-whisper-{key}/{rel}")

    clip_dir = vendor / "models" / "clip"
    if not any(clip_dir.glob("*.onnx")):
        last = None
        for url in image_embedding.MODEL_DOWNLOAD_URLS:
            try:
                _download_file(url, clip_dir / "vision_model_quantized.onnx", "CLIP 视觉编码器")
                last = None
                break
            except Exception as exc:  # noqa: BLE001 - 逐个源回退
                last = exc
                print(f"  源失败：{url}（{exc.__class__.__name__}）")
        if last is not None:
            sys.exit(f"CLIP 模型下载失败：{last}")

    browsers_root = (Path(os.environ.get("LOCALAPPDATA", ""))
                     / "ms-playwright")
    shells = sorted(browsers_root.glob("chromium_headless_shell-*"))
    target = vendor / "browsers" / shells[-1].name if shells else None
    if shells and not (target / "chrome-win" / "headless_shell.exe").is_file():
        shutil.copytree(shells[-1], target, dirs_exist_ok=True)
        print(f"  复制：{shells[-1].name}")
    elif target is not None:
        print(f"  已存在：{target.name}")
    else:
        print("  警告：未找到 chromium_headless_shell-*，FULL 包将不含采集引擎内核")
        print("        可先运行：python -m playwright install chromium-headless-shell")

    print(f"组件目录：{vendor}")


def stage_full_bundle(dist: Path):
    """把内置组件装配进 dist，并写入 FULL_EDITION 标记。"""
    step("装配 FULL 内置组件")
    optional_hits = optional_llm_bundle_hits(FULL_VENDOR)
    if optional_hits:
        print("本地总结 CPU/GPU 引擎与 GGUF 不随 FULL 包内置：")
        for hit in optional_hits:
            print("  " + hit)
        sys.exit("请将上述选装组件移出 FULL 供应商目录后重试；本次未复制内置组件")
    missing = []
    for rel in ("bin/ffmpeg.exe", "bin/ffprobe.exe", "models/whisper-faster.exe"):
        if not (FULL_VENDOR / rel).is_file():
            missing.append(rel)
    for key in WHISPER_MODELS:
        if not (FULL_VENDOR / "models" / f"faster-whisper-{key}" / "model.bin").is_file():
            missing.append(f"models/faster-whisper-{key}")
    if not any((FULL_VENDOR / "models" / "clip").glob("*.onnx")):
        missing.append("models/clip/*.onnx")
    if missing:
        sys.exit("FULL 内置组件不完整，请先运行：python build.py --prepare-full\n"
                 "缺少：" + "、".join(missing))

    for sub in ("bin", "models", "browsers"):
        src = FULL_VENDOR / sub
        if src.is_dir():
            shutil.copytree(src, dist / sub, dirs_exist_ok=True)
            size = sum(p.stat().st_size for p in src.rglob("*") if p.is_file())
            print(f"  {sub}/ → dist（{size / 1048576:.1f} MB）")
    (dist / "FULL_EDITION").write_text("full\n", encoding="utf-8")
    print("  写入标记：FULL_EDITION")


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
        print("  2) 重跑 python build.py --skip-build")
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

    ver = read_version_info()
    name = args.name or ver["APP_NAME"]
    print(f"应用：{ver['APP_DISPLAY_NAME']}  v{ver['APP_VERSION']}  制作：{ver['APP_PUBLISHER']}")
    print(f"产物名：{name}  形态：{args.edition}")

    if not args.skip_build:
        if not check_pyinstaller():
            sys.exit(1)
        run_pyinstaller(name)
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

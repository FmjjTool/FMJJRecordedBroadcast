"""PySide6 版桌面入口。

启动：python main.py
"""
import time as _startup_clock
_ENTRY_STARTED = _startup_clock.perf_counter()
_ENTRY_WALL = _startup_clock.time()
_ENTRY_CPU = _startup_clock.process_time()

import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

# 可选 Dolt 引擎：启用 config/dolt_engine.json 时，在导入任何业务模块/worker 前
# 安装 sqlite3 → Dolt 兼容层；未启用时保持原生 SQLite 不变。
from toolbox import dolt_compat as _dolt_compat
_dolt_compat.install()

# 私有图片解码入口必须早于任务、配置、账号与 Qt 初始化。打包后的
# multiprocessing 子进程由 freeze_support 消费，不进入普通应用分流。
if __name__ == "__main__":
    import multiprocessing as _image_multiprocessing
    _image_multiprocessing.freeze_support()

# Reject ambiguous early entry points before importing workers, initializing
# scheduled-process state, or starting any business handler.  The selectors
# below mirror the dispatch branches in this module; aliases that choose a
# different target are intentionally separate selectors.
_EARLY_ENTRY_SELECTORS = (
    "--migrate-compare-worker",
    "--tcdoc-image-probe-worker",
    "--tcdoc-audio-probe-worker",
    "--tcdoc-proofread-regex-worker",
    "--tcdoc-job-worker",
    "--webui-isolated-worker",
    "--wechat-unified-capture-worker",
    "--wechat-video-capture-worker",
    "--wechat-reading-detect-worker",
    "--cctv-cast-worker",
    "--webui",
    "--tcdoc-collect",
    "--tracker-collect",
    "--music-collect",
    "--quark-backup",
    "--webwiki-analytics",
    "--fan-groups-snapshot",
    "--info-collect",
    "--chaohua-collect",
    "--douyin-index-collect",
    "--netease-fans-collect",
    "--music-playlist",
)

def _reject_ambiguous_early_entry(argv):
    selected = [flag for flag in _EARLY_ENTRY_SELECTORS if flag in argv]
    repeated = any(argv.count(flag) > 1 for flag in selected)
    if len(selected) > 1 or repeated:
        try:
            if sys.stderr is not None:
                sys.stderr.write("入口参数冲突：一次只能指定一个运行模式。\n")
        except Exception:
            pass
        raise SystemExit(2)


_reject_ambiguous_early_entry(sys.argv)


def _run_entry_with_dolt(entry, *, task_id=None):
    """Only SQL-backed entry points require a server. Preserve the original business exit code."""
    if task_id in ("netease_fans", "douyin_index"):
        # These scheduled snapshots only use files. Neither depends on a SQL server.
        return entry()
    from toolbox import dolt_runtime as _dolt_runtime
    try:
        _dolt_runtime.begin_owner_session()
    except Exception:
        if task_id is None:
            raise
        from toolbox import task_run_store
        task_run_store.startup_failure(task_id, _ENTRY_WALL)
        return 1
    try:
        return entry()
    finally:
        _dolt_runtime.end_owner_session()

if "--migrate-compare-worker" in sys.argv:
    from toolbox.migrate_compare_worker import worker_main as _migrate_compare_main

    sys.exit(_migrate_compare_main())

if "--tcdoc-image-probe-worker" in sys.argv:
    from toolbox.tcdoc.image_probe import worker_main as _image_probe_main

    sys.exit(_image_probe_main())

# 私有音频标签入口必须早于任务、配置、账号与 Qt 初始化。
if "--tcdoc-audio-probe-worker" in sys.argv:
    from toolbox.tcdoc.audio_probe import worker_main as _audio_probe_main

    sys.exit(_audio_probe_main())

# 校对正则只接收父进程的文本批次，早于普通应用初始化分流。
if "--tcdoc-proofread-regex-worker" in sys.argv:
    from toolbox.tcdoc.proofreading.regex_rules import worker_main as _proofread_regex_main

    sys.exit(_proofread_regex_main())

# 三类采集 Job 的自有工作进程早于 Qt 分流；不代表全部腾讯操作隔离。
if "--tcdoc-job-worker" in sys.argv:
    from toolbox.tcdoc.job_runtime import worker_main as _tcdoc_worker_main

    sys.exit(_tcdoc_worker_main())

# 固定 WebUI 只读操作工作进程先于 Qt、配置与账号初始化，仅读私有管道。
if "--webui-isolated-worker" in sys.argv:
    from toolbox.webui.isolated_worker import main as _webui_isolated_main

    sys.exit(_webui_isolated_main())

# 共享代理工作进程先于 Qt、配置与账号初始化，仅接受父进程私有管道。
if "--wechat-unified-capture-worker" in sys.argv:
    from toolbox.wechat_unified_worker import main as _wechat_unified_main

    sys.exit(_wechat_unified_main())

# 缓存捕获及旧入口兼容；默认无系统代理，只有父进程私有管道。
if "--wechat-video-capture-worker" in sys.argv:
    from toolbox.wechat_video_worker import main as _wechat_video_main

    sys.exit(_wechat_video_main())

# 独立检测进程必须先于 Qt、配置与日志初始化；输入输出仅使用父进程私有管道。
if "--wechat-reading-detect-worker" in sys.argv:
    from toolbox.wechat_capture_worker import main as _wechat_detect_main

    sys.exit(_wechat_detect_main())

# CCTV 投屏取流工作进程：仅本机回环，父进程持有 stdin 管道保活。
if "--cctv-cast-worker" in sys.argv:
    from toolbox.cctv_cast.worker_entry import worker_main as _cctv_cast_main

    sys.exit(_cctv_cast_main())

# 普通入口统一记录；私有管道 worker 已提前分流，不改变其协议输出。
try:
    from app_logger import setup_logging
    setup_logging(console=any(flag in sys.argv for flag in _EARLY_ENTRY_SELECTORS))
except Exception:
    from toolbox.output_privacy import install_logging_filter
    install_logging_filter(full_errors=True)
    if sys.stderr is not None:
        sys.stderr.write("应用日志初始化失败：请检查日志目录权限与磁盘空间。\n")

# WebUI 独立服务入口：--webui 时只加载 Qt-free 服务端，不创建桌面窗口。
if "--webui" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    def _run_webui():
        # 在加载服务及其可选组件前消费父进程交接值，避免后续子进程继承。
        token = os.environ.pop("FMJJ_WEBUI_TOKEN", "")
        from toolbox.webui.runner import main as _webui_main
        return _webui_main(sys.argv, token=token)

    sys.exit(_run_entry_with_dolt(_run_webui))

# CLI-only output safety; workers, WebUI and the desktop keep their existing paths.
if any(flag in sys.argv for flag in (
        "--tcdoc-collect", "--tracker-collect", "--music-collect",
        "--quark-backup", "--webwiki-analytics", "--fan-groups-snapshot",
        "--info-collect", "--chaohua-collect", "--douyin-index-collect",
        "--netease-fans-collect", "--music-playlist")):
    from toolbox.output_privacy import (
        PrivacyStream as _CliPrivacyStream, clean_text as _cli_clean_text,
        final_log_text as _cli_final_log_text,
        install_logging_filter as _install_cli_logging_filter,
    )

    _install_cli_logging_filter(full_errors=True)
    for _cli_stream_name in ("stdout", "stderr"):
        _cli_stream = getattr(sys, _cli_stream_name)
        if _cli_stream is not None and not isinstance(_cli_stream, _CliPrivacyStream):
            setattr(sys, _cli_stream_name, _CliPrivacyStream(_cli_stream))

    if "--music-playlist" in sys.argv and sys.stdout is not None:
        class _CliPromptSink:
            def __init__(self, stream):
                self._stream = stream
                self._visible_prompt = ""

            def write(self, value):
                if type(value) is not str:
                    return 0
                prefix = self._visible_prompt
                suffix = value[len(prefix):] if prefix and value.startswith(prefix) else value
                # A replacement marker can also collide with the already shown
                # prompt. Validate the actual concatenation before releasing it.
                combined = prefix + suffix
                try:
                    accepted = (_cli_final_log_text(combined) == combined and
                                _cli_final_log_text(suffix) == suffix)
                except Exception:
                    accepted = False
                if accepted and suffix:
                    self._stream.write(suffix)
                    if "\n" in suffix or "\r" in suffix:
                        self._visible_prompt = ""
                return len(value)

            def flush(self):
                self._stream.flush()

            @property
            def encoding(self):
                return getattr(self._stream, "encoding", "utf-8")

        class _CliPromptPrivacyStream(_CliPrivacyStream):
            _prompt = "确认创建并写入以上歌单？输入 y 继续："

            def __init__(self, stream):
                super().__init__(_CliPromptSink(stream._stream))
                self._pending = stream._pending
                self._discard = stream._discard
                self._lock = stream._lock

            def write(self, data):
                with self._lock:
                    if (type(data) is str and data == self._prompt and
                            not self._pending and not self._discard and
                            not self._stream._visible_prompt):
                        try:
                            accepted = (len(data.encode("utf-8")) <= 16 * 1024 and
                                        _cli_clean_text(data) == data and
                                        _cli_final_log_text(data) == data)
                        except Exception:
                            accepted = False
                        if accepted:
                            self._stream._stream.write(data)
                            # Keep the context until a complete line is filtered;
                            # flush must never release an arbitrary partial line.
                            self._pending = data
                            self._stream._visible_prompt = data
                            return len(data)
                    return super().write(data)

        sys.stdout = _CliPromptPrivacyStream(sys.stdout)

# 任务分流前启用静默子进程；普通桌面 / WebUI / worker 参数不启用此策略。
from toolbox.task_scheduler import prepare_headless as _prepare_scheduled

_prepare_scheduled(sys.argv)

# 定时任务入口：打包后的 exe 带 --tcdoc-collect 参数时只跑一次腾讯文档采集，
# 不创建窗口、也不加载 Qt（Windows 计划任务每天调起）。必须在 PySide6 导入前拦截。
if "--tcdoc-collect" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.tcdoc.job import main as _tcdoc_job

    sys.exit(_run_entry_with_dolt(_tcdoc_job, task_id="tcdoc"))

# 账号追踪定时任务入口：--tracker-collect（网媒）/ --music-collect（音乐），
# 同样必须在 PySide6 导入前拦截（无窗口、不加载 Qt）。
if "--tracker-collect" in sys.argv or "--music-collect" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.account_tracker_job import main as _tracker_job

    _tracker_mode = "tracker" if "--tracker-collect" in sys.argv else "music"
    sys.exit(_run_entry_with_dolt(lambda: _tracker_job(_tracker_mode), task_id=_tracker_mode))

# 夸克网盘备份定时任务入口：--quark-backup（同样在 PySide6 导入前拦截，无窗口）。
if "--quark-backup" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.quark.job import main as _quark_job

    sys.exit(_run_entry_with_dolt(_quark_job, task_id="quark"))

# 站点访问统计定时任务入口：--webwiki-analytics（每日采集 mandisa.wiki 后台统计，
# 同样在 PySide6 导入前拦截，无窗口）。
if "--webwiki-analytics" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.webwiki.analytics_job import main as _wiki_analytics_job

    sys.exit(_run_entry_with_dolt(_wiki_analytics_job, task_id="webwiki"))

# 粉丝群人数快照定时任务入口：--fan-groups-snapshot（同样在 PySide6 导入前拦截）。
if "--fan-groups-snapshot" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.fan_groups_task import main as _fan_groups_job

    sys.exit(_run_entry_with_dolt(_fan_groups_job, task_id="fangroups"))

# 信息获取作品增量定时任务入口：--info-collect（同样在 PySide6 导入前拦截）。
if "--info-collect" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.info_collect_task import main as _info_collect_job

    sys.exit(_run_entry_with_dolt(_info_collect_job, task_id="info"))

# 内容采集定时入口：超话 / 抖音指数 / 网易云乐迷团；单次执行，不创建窗口或加载 Qt。
if ("--chaohua-collect" in sys.argv or "--douyin-index-collect" in sys.argv
        or "--netease-fans-collect" in sys.argv):
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.content_collect import main as _content_collect_job

    _content_mode = ("chaohua" if "--chaohua-collect" in sys.argv else
                    "douyin_index" if "--douyin-index-collect" in sys.argv else "netease_fans")
    sys.exit(_run_entry_with_dolt(lambda: _content_collect_job(_content_mode), task_id=_content_mode))

# 歌曲合集创建命令行入口：--music-playlist（无窗口，不加载 Qt）。
if "--music-playlist" in sys.argv:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from toolbox.music_playlist_job import main as _music_playlist_job

    _player_args = [arg for arg in sys.argv[1:] if arg != "--music-playlist"]
    sys.exit(_run_entry_with_dolt(lambda: _music_playlist_job(_player_args)))

from toolbox.startup_diagnostics import (
    bootstrap as _start_diagnostics, phase as _startup_phase,
    finish_current as _finish_diagnostics, install_exception_hook as _diagnostic_exception_hook,
    finish_failure as _diagnostic_failure,
)

# 所有无窗口入口均已分流；此处仍在 Qt/GUI 模块导入之前。
if __name__ == "__main__":
    try:
        _start_diagnostics(_ENTRY_STARTED, _ENTRY_WALL, _ENTRY_CPU)
    except Exception:
        pass  # 诊断自身不可阻止软件启动。

with _startup_phase("加载 Qt 组件"):
    from PySide6.QtWidgets import QApplication, QMessageBox

with _startup_phase("加载主界面模块"):
    from gui_qt.main_window import MainWindow
    from gui_qt import theme


def _headless_io():
    """无控制台启动（pythonw / 打包 --noconsole）时 stdout/stderr 为 None，
    print / rich / logging 会直接崩溃 — 统一补空流。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _minimize_console():
    """开发模式（python 直接启动、带控制台）时把 cmd 窗口自动最小化，
    避免挡住 GUI。打包 --noconsole / pythonw 启动时无控制台句柄，自动跳过。

    ConPTY 伪控制台（Windows Terminal / IDE 终端 / 隐藏启动的 python）必须用
    SW_HIDE 整体隐藏：这类窗口没有任务栏按钮，SW_MINIMIZE 会把它弹成屏幕
    左下角无法关闭的浮动小方块（PseudoConsoleWindow，只能随程序退出消失）。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if not hwnd:
            return
        u32 = ctypes.windll.user32
        cls = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(hwnd, cls, 64)
        if cls.value == "PseudoConsoleWindow" or not u32.IsWindowVisible(hwnd):
            u32.ShowWindow(hwnd, 0)   # SW_HIDE：伪控制台/已隐藏窗口直接隐藏
        else:
            u32.ShowWindow(hwnd, 6)   # SW_MINIMIZE：真实控制台最小化到任务栏
    except Exception:
        pass


def _suppress_child_consoles():
    """给 subprocess.Popen 补 CREATE_NO_WINDOW：
    ffmpeg / node 等子进程不再弹出黑窗（无论有无控制台都生效）；
    launcher 刻意要求 CREATE_NEW_CONSOLE 的调用不受影响。"""
    if os.name != "nt":
        return
    import subprocess
    _orig_init = subprocess.Popen.__init__

    def _patched(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0)
        if not flags & subprocess.CREATE_NEW_CONSOLE:
            flags |= subprocess.CREATE_NO_WINDOW
        kwargs["creationflags"] = flags
        return _orig_init(self, *args, **kwargs)

    subprocess.Popen.__init__ = _patched


_QT_NOISE = (
    # Windows 中文系统 Qt 字体回退链（雅黑/Tahoma/SimSun/Arial...）不含
    # 印度系文字字体，渲染抓取内容里的旁遮普语等外文时每条都刷警告
    "OpenType support missing",
    # Fixedsys 等老式位图字体无 DirectWrite FontFace，QTextEdit 等宽回退时刷
    "CreateFontFaceFromHDC",
    # 损坏/空图片数据缩略：占位图已兜底，无需每条警告
    "QPixmap::scaled: Pixmap is a null pixmap",
)

# "OpenType support missing" 实测是 QtInfoMsg（不是 warning），
# 只关 warning 级拦不住，必须连 info 级一起关
_FONTDB_RULES = "qt.text.font.db.info=false\nqt.text.font.db.warning=false"


def _install_qt_noise_filter():
    """吞掉已知无害的 Qt 运行期警告（setFilterRules 之外的兜底），
    其余消息照常输出到 stderr（带类别前缀，与 Qt 默认格式一致）。"""
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def _handler(msg_type, context, message):
        try:
            from toolbox.output_privacy import clean_text, final_log_text, MAX_TEXT_BYTES
            if type(message) is not str or len(message) > MAX_TEXT_BYTES:
                return
            if msg_type in (QtMsgType.QtDebugMsg, QtMsgType.QtInfoMsg,
                            QtMsgType.QtWarningMsg) and any(
                    n in message for n in _QT_NOISE):
                return
            cat = getattr(context, "category", "")
            if cat is None:
                cat = ""
            if type(cat) is not str or len(cat) > MAX_TEXT_BYTES:
                return
            has_category = bool(cat) and cat != "default"
            prefix_size = len(cat) + 2 if has_category else 0
            if len(message) > MAX_TEXT_BYTES - prefix_size:
                return
            line = f"{cat}: {message}" if has_category else message
            cleaned = clean_text(line)
            if type(cleaned) is not str:
                return
            final_line = cleaned + "\n"
            if len(final_line.encode("utf-8", errors="strict")) > 16 * 1024:
                return
            released = final_log_text(final_line)
            if type(released) is not str or released != final_line:
                return
            stream = sys.stderr or sys.__stderr__
            if stream is not None:
                stream.write(released)
        except Exception:
            pass

    qInstallMessageHandler(_handler)


def main():
    with _startup_phase("准备运行环境"):
        _headless_io()
        # 任何启动方式（python/pythonw/打包 exe）下都不让子进程弹黑框
        _suppress_child_consoles()
        # 开发模式启动后把 cmd 控制台窗口自动最小化（打包/pythonw 无控制台则跳过）
        _minimize_console()

    with _startup_phase("初始化配置"):
        from toolbox.config_manager import init_all_configs
        init_all_configs()

    # 普通入口已在加载业务模块前初始化日志；失败时在此重试，不按旧文件数删历史。
    try:
        with _startup_phase("初始化日志"):
            from app_logger import setup_logging
            setup_logging(console=False)
    except Exception:
        if sys.stderr is not None:
            sys.stderr.write("应用日志初始化失败：请检查日志目录权限与磁盘空间。\n")
    _diagnostic_exception_hook()

    # Dolt 数据服务随软件启动：由本进程拉起、绑定进程树，退出时关闭。
    with _startup_phase("启动 Dolt 数据服务"):
        from toolbox import dolt_runtime as _dolt_runtime
        _dolt_runtime.begin_owner_session()

    # QtWebEngine 已随内嵌登录改造移除（登录走系统 Edge + Playwright 嵌入），
    # AA_ShareOpenGLContexts 保留给 QtMultimedia 视频预览的 GL 上下文共享
    from PySide6.QtCore import Qt
    QApplication.setAttribute(Qt.AA_ShareOpenGLContexts, True)

    # Windows 中文系统的 Qt 字体回退链（雅黑/Tahoma/SimSun/Arial...）不含印度系文字字体，
    # 渲染抓取内容里的旁遮普语等外文时每条都刷 "OpenType support missing" 警告，关闭降噪
    from PySide6.QtCore import QLoggingCategory
    QLoggingCategory.setFilterRules(_FONTDB_RULES)
    _install_qt_noise_filter()

    with _startup_phase("初始化 Qt 应用"):
        app = QApplication(sys.argv)
        # 后台托盘模式下主窗口会被隐藏而不是关闭；关闭最后一个独立窗口时不能自动退出。
        app.setQuitOnLastWindowClosed(False)
        app.setStyle("Fusion")
        from gui_qt.app_icon import configure_app_icon
        configure_app_icon(app)
    # 主题：先装 setStyleSheet 自动重映射补丁，再按配置应用浅色/深色 QSS
    with _startup_phase("读取界面主题"):
        theme.init_theme()
        theme.install_auto_remap()
    # 跟随系统/定时对齐必须在首次上色前完成（只改内存态+配置，不碰 UI）：
    # 若留到 MainWindow 构造途中才翻转（原 _check_theme_schedule 启动对齐），
    # 骨架页已按旧主题构造，而 app.setPalette 对尚未显示的控件树不生效，
    # retheme 又只重映射内联样式 → 深底+白块混合态（骨架期右侧发黑的根因）
    with _startup_phase("应用界面主题"):
        theme.check_auto_switch()
        theme.apply_theme(app)

    # 右键菜单统一：Qt 自带的文本菜单是英文（&Copy / Select All）且无图标，
    # 这里换成中文 + 线形图标菜单，覆盖所有页面的输入框/日志/文本浏览区
    from gui_qt import context_menu
    context_menu.install()

    # 滚轮守卫：滚轮只滚页面，下拉框/页签不随滚轮悄悄改值（须在 QApplication 之后装）
    from gui_qt import wheel_guard
    wheel_guard.install()

    # 程序内代理：上次处于启用状态就在后台恢复内核与进程环境变量，不阻塞首屏。
    # 只影响本进程及其子进程，不改系统代理；失败只记日志，不打断启动。
    # 关闭时只轻量读取开关，避免启动导入整个 proxy 包。
    try:
        with _startup_phase("恢复本地代理"):
            from toolbox.proxy_switch import may_be_enabled as _proxy_may_be_enabled
            if _proxy_may_be_enabled():
                from toolbox.proxy import bootstrap as _proxy_bootstrap
                _proxy_bootstrap()
    except Exception:
        pass

    with _startup_phase("构造主窗口"):
        win = MainWindow()
    with _startup_phase("显示主窗口"):
        win.show()

    # 延后并在后台探测 FFmpeg；短暂超时只复检一次，不阻塞首屏或要求确认。
    def _post_startup_checks():
        import logging
        import threading
        from gui_qt.common import run_bg

        stopping = threading.Event()
        app.aboutToQuit.connect(stopping.set)
        logger = logging.getLogger("startup")

        def _probe_ffmpeg():
            with _startup_phase("检查媒体运行环境"):
                from toolbox.utils import find_ffmpeg_exe
                from toolbox.media_runtime import media_process_environment
                from toolbox.component_trust import ComponentTrustError
                from toolbox.subprocess_guard import ProcessError, run
                for attempt, timeout in enumerate((5, 15), 1):
                    if stopping.is_set():
                        return "cancelled", ""
                    started = _startup_clock.perf_counter()
                    try:
                        # 每次都重新校验当前来源，不绕过校验或切换其它程序。
                        executable = find_ffmpeg_exe(strict=True)
                        run([executable, "-version"], capture_output=True, timeout=timeout,
                            max_output_bytes=64 * 1024, check=True,
                            env=media_process_environment(), cancel=stopping.is_set)
                        kind = "ok"
                    except FileNotFoundError:
                        kind = "missing"
                    except ComponentTrustError:
                        kind = "trust"
                    except ProcessError as exc:
                        kind = exc.reason if exc.reason in {
                            "input", "start", "timeout", "cancelled", "output", "pipe",
                            "tree", "cleanup", "exit"} else "failed"
                    except Exception:
                        kind = "failed"
                    # 只记录固定分类及耗时，不输出路径、子进程正文或异常详情。
                    log = logger.info if kind in {"ok", "cancelled"} else logger.warning
                    log("FFmpeg 启动检查：attempt=%d result=%s elapsed_ms=%.0f",
                        attempt, kind, (_startup_clock.perf_counter() - started) * 1000)
                    if kind == "timeout" and attempt == 1 and not stopping.is_set():
                        continue
                    return kind, ""

        def _on_ffmpeg_checked(_result, err):
            # 完成回调回到主线程。超时不等于缺失，不缓存成功或修改媒体功能状态。
            kind, _detail = _result if _result is not None else ("failed", "")
            if err is not None:
                kind = "failed"
                logger.warning("FFmpeg 启动检查：result=worker_failed")
            if stopping.is_set() or kind == "cancelled":
                return
            if kind != "ok":
                if kind == "missing":
                    reason = "未找到可用的 FFmpeg"
                elif kind == "trust":
                    reason = "FFmpeg 路径或组件校验未通过"
                elif kind == "timeout":
                    reason = "FFmpeg 启动检查及复检均超时，尚未确认可用"
                else:
                    reason = "FFmpeg 启动检查失败，尚未确认可用"
                win.toast(reason + "；请在全局设置 → 运行环境与组件中检查。", "warning")

            # 浏览器环境只读注册表等本地信息，耗时很短。
            try:
                import logging
                from toolbox.browser import detect
                env = detect()
                logging.getLogger("startup").info(
                    "浏览器环境：Edge=%s Chrome=%s 采集引擎=%s",
                    env["edge"] or "无", env["chrome"] or "无",
                    "已下载" if env["shell"] else "未下载")
                if not (env["edge"] or env["chrome"] or env["shell"]):
                    QMessageBox.information(
                        win, "浏览器环境",
                        "未检测到系统 Edge / Chrome，也未下载过采集引擎。\n\n"
                        "数据采集功能需要浏览器内核。\n"
                        "请到「全局设置 → 运行环境与组件」检查或下载采集引擎。")
            except Exception:
                pass

        run_bg(_probe_ffmpeg, _on_ffmpeg_checked)

        # WebUI 独立服务：按设置自动启动（独立子进程，失败只记日志）
        def _start_webui_service():
            with _startup_phase("恢复 WebUI 服务"):
                from toolbox.webui_launcher import get_launcher
                get_launcher().start_if_enabled()

        run_bg(_start_webui_service, lambda _result, _err: None)

    # 桌面录制控制桥：供 WebUI 子进程远控录制（仅 127.0.0.1，随机端口 + 令牌，
    # 信息写 logs/webui_desktop_bridge.json；不改 config/download）
    record_bridge = None
    try:
        with _startup_phase("初始化桌面控制桥"):
            from gui_qt.live_record_bridge_controller import DesktopRecordController
            from toolbox.live_record_bridge import DesktopBridge
            record_bridge = DesktopBridge(DesktopRecordController(win))
            record_bridge.start()
    except Exception:
        import logging
        logging.getLogger("startup").warning("录制控制桥启动失败", exc_info=True)

    from PySide6.QtCore import QTimer
    QTimer.singleShot(1200, _post_startup_checks)

    code = app.exec()
    _finish_diagnostics("normal_exit")

    if record_bridge is not None:
        try:
            record_bridge.stop()
        except Exception:
            pass

    # WebUI 独立服务：停止由本软件启动的子进程，外部启动的实例不动
    try:
        from toolbox.webui_launcher import get_launcher
        get_launcher().shutdown()
    except Exception:
        pass

    # 代理收尾：停内核、恢复进程环境变量（幂等，页面 shutdown 已调用过也不影响）
    try:
        if "toolbox.proxy" in sys.modules:
            from toolbox.proxy import shutdown as _proxy_shutdown
            _proxy_shutdown()
    except Exception:
        pass

    # Dolt 数据服务：只关闭本进程拉起并持有的服务
    try:
        if "toolbox.dolt_runtime" in sys.modules:
            from toolbox import dolt_runtime as _dolt_runtime
            _dolt_runtime.end_owner_session()
    except Exception:
        pass

    # —— 退出兜底：确保 python 进程必然结束（根治退出后 CLI 窗口残留）——
    # Python 3.9+ 起 ThreadPoolExecutor 的工作线程是「非 daemon」线程：解释器
    # 退出时 concurrent.futures 注册的 _python_exit 会对它们做无超时 join。
    # 只要还有一个采集/下载任务卡在网络读上（无超时请求、count=0 全量 9999 页
    # 翻页、Playwright 兜底滚动），python.exe 就永远退不出去——开发模式下被
    # 最小化到任务栏的控制台窗口（cmd / PseudoConsole）会一直挂着，直到手动
    # 关闭（GUI 已消失但进程未死）。
    # closeEvent 已同步完成所有必须落盘的清理（停录制并同步打包回放包、终止
    # 启动器进程树），这里显式执行 atexit 收尾（日志落盘、回放临时目录清理）
    # 后强制结束进程：后台残余线程（守护线程 + 卡住的 executor 工作线程）一并
    # 带走，SQLite 落库本身是事务性写入，强退不伤数据。
    try:
        import atexit as _atexit
        _atexit._run_exitfuncs()  # 私有 API 但 3.8~3.13 稳定存在；幂等可重入
    except Exception:
        pass
    try:
        import logging
        logging.shutdown()
    except Exception:
        pass
    os._exit(code if isinstance(code, int) else 0)


if __name__ == "__main__":
    try:
        main()
    except BaseException as _startup_error:
        _diagnostic_failure(type(_startup_error).__name__)
        raise

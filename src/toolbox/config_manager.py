"""配置与运行路径 owner：config.json / cache.json；诊断日志独立在 logs/。"""
import json
import os
import re
import stat
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from dataclasses import dataclass, field


# ==================== 路径工具 ====================

def get_app_root() -> Path:
    # PyInstaller 打包后：以 exe 所在目录为根（config/download 都落在 exe 旁）
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent

def _writable_dir(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        # 每次检查独占一个临时文件。共享 .write_test 会被其他线程删除，
        # 将可写目录误判为不可写，使认证模块绑定到另一份 AppData 登录记录。
        with tempfile.TemporaryFile(mode="w+b", prefix=".write_test-", dir=d) as probe:
            probe.write(b"1")
            probe.flush()
        return True
    except OSError:
        return False

def get_config_dir() -> Path:
    cfg_dir = get_app_root() / "config"
    if not _writable_dir(cfg_dir):
        # exe 旁不可写（如安装在 Program Files）→ 落到用户 AppData，保证 Cookie/配置可保存
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        cfg_dir = base / "FengMingToolbox" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir


def get_config_dir_readonly() -> Path:
    """启动诊断仅读现有设置，不创建目录或探写文件；路径优先级由配置 owner 维护。"""
    cfg_dir = get_app_root() / "config"
    probe = cfg_dir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    writable = os.access(probe, os.W_OK)
    if sys.platform == "win32" and probe.is_dir():
        # 请求目录的创建权限但不创建任何文件，兼容 Program Files 的 ACL；
        # os.access 在 Windows 上仅靠只读属性不足以判断安装目录权限。
        try:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes, close.restype = [wintypes.HANDLE], wintypes.BOOL
            access = 2 if probe == cfg_dir else 4  # FILE_ADD_FILE / FILE_ADD_SUBDIRECTORY
            handle = create(str(probe), access, 7, None, 3, 0x02000000, None)
            writable = handle not in (None, ctypes.c_void_p(-1).value)
            if writable:
                close(handle)
        except (AttributeError, OSError):
            writable = False
    if writable:
        return cfg_dir
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "FengMingToolbox" / "config"


@contextmanager
def open_config_readonly_snapshot(probe):
    """专用安全只读入口；位置规则归 owner，原生打开与生命周期由 probe 负责。

    此入口不解析路径、不探测文件系统、不创建目录或文件。probe 必须在
    名字解析阶段拒绝链接并持有验证句柄；仅明确的安装目录 ACL 拒绝允许
    yield None 选择 AppData，缺失、共享冲突及未知失败必须抛出并阻断。
    旧配置读写调用者不接入本入口。
    """
    if not callable(probe):
        raise TypeError("只读配置入口需要显式原生 probe")
    root = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).parent.parent.parent)
    with probe(root / "config", require_writable=True) as snapshot:
        if snapshot is not None:
            yield snapshot
            return
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        with probe(base / "FengMingToolbox" / "config", require_writable=False) as fallback:
            if fallback is None:
                raise ValueError("config_unavailable")
            yield fallback


def performance_auto_start_readonly() -> bool:
    """启动入口读取唯一已有布尔键；缺失、损坏或不可读时不启用诊断。"""
    data = _read_json(get_config_dir_readonly() / "config.json")
    section = data.get("convert", {}) if isinstance(data, dict) else {}
    return isinstance(section, dict) and section.get("performance_auto_start") is True


def log_file_limit_readonly() -> int:
    """启动日志入口读取保留上限；缺失按 50，损坏或非法值关闭清理。"""
    path = get_config_dir_readonly() / "config.json"
    if not path.exists():
        return 50
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    section = data.get("convert", {})
    if not isinstance(section, dict):
        return 0
    if "max_log_files" not in section:
        return 50
    value = section.get("max_log_files")
    if type(value) is not int or not 0 <= value <= 100000:
        return 0
    return value

# 合并后的文件路径
def _cfg_path() -> Path:
    return get_config_dir() / "config.json"

def _cache_path() -> Path:
    return get_config_dir() / "cache.json"


# ==================== 统一读写 ====================

def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _write_json(path: Path, data: Dict[str, Any]):
    try:
        if Path(path).name == "config.json":
            primary, fallback = _recording_config_locations()
            if Path(path).absolute() not in {primary / "config.json", fallback / "config.json"}:
                raise OSError("不支持的公共配置位置")
            save_config_document(data)
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def save_config_document(document: Dict[str, Any]) -> None:
    """原子保存公共配置；腾讯子表选择始终保留磁盘当前值。

    子表授权只允许专用 CAS owner 修改。旧页面的整份设置快照不参与
    授权更新，其余配置值保留调用方原有算法；不处理缓存或账户存储。
    """
    from .convert_cache_store import save_config_preserving_tcdoc_scope
    try:
        save_config_preserving_tcdoc_scope(*_recording_config_locations(), document)
    except Exception:
        raise OSError("配置未能安全保存，请检查占用后重试") from None


# ==================== 旧文件迁移 ====================

def _migrate_if_needed():
    """首次运行时，从旧文件迁移数据到 config.json / cache.json"""
    root = get_app_root()
    cfg_dir = get_config_dir()

    # 检查是否需要迁移（旧文件存在且新文件不存在）
    need_migrate = not _cfg_path().exists() and any(
        (root / f).exists() or (cfg_dir / f).exists()
        for f in ["convert_config.json", "rename_config.json"]
    )

    if not need_migrate:
        return

    # --- 收集旧数据 ---
    # convert_config
    old_convert = {}
    for p in [root / "convert_config.json", cfg_dir / "convert_config.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_convert = json.load(f)
                break
            except Exception:
                pass

    # rename_config
    old_rename = {}
    for p in [root / "rename_config.json", cfg_dir / "rename_config.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_rename = json.load(f)
                break
            except Exception:
                pass

    # video_convert_cache
    old_vc_cache = {}
    for p in [root / ".video_convert_cache.json", cfg_dir / ".video_convert_cache.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_vc_cache = json.load(f)
                break
            except Exception:
                pass

    # rename_cache
    old_r_cache = {}
    for p in [root / "rename_cache.json", cfg_dir / "rename_cache.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_r_cache = json.load(f)
                break
            except Exception:
                pass

    # rename_history
    old_r_history = []
    for p in [root / "rename_history.json", cfg_dir / "rename_history.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_r_history = json.load(f)
                break
            except Exception:
                pass

    # 旧日志留在原处，不在配置迁移中读取、复制或截断；新日志统一写 logs/。

    # app_settings
    old_app = {}
    for p in [root / "app_settings.json", cfg_dir / "app_settings.json"]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    old_app = json.load(f)
                break
            except Exception:
                pass

    # --- 写入合并文件 ---
    config_data = {
        "convert": _merge_config(DEFAULT_CONVERT_CONFIG_DICT, old_convert),
        "rename": _merge_config(DEFAULT_RENAME_CONFIG_DICT, old_rename),
        "work_dir": old_app.get("work_dir", old_convert.get("work_dir", "")),
        "subtitle_formats": old_app.get("subtitle_formats", old_convert.get("subtitle_formats", ["text", "timed_text", "lrc"])),
    }
    _write_json(_cfg_path(), config_data)

    cache_data = {
        "convert_cache": old_vc_cache if isinstance(old_vc_cache, dict) else {},
        "rename_cache": old_r_cache if isinstance(old_r_cache, dict) else {"processed_files": [], "finished_folders": []},
        "rename_history": old_r_history if isinstance(old_r_history, list) else [],
    }
    _write_json(_cache_path(), cache_data)

    # 历史日志不迁移；配置目录不再生成诊断日志。


def _merge_config(default: dict, user: dict) -> dict:
    merged = default.copy()
    for k, v in user.items():
        if k in merged:
            merged[k] = v
    return merged


# ==================== 转换配置 ====================

DEFAULT_CONVERT_CONFIG_DICT = {
    "input_extensions": [".flv", ".mkv", ".ts", ".mov", ".avi", ".wmv", ".rmvb"],
    "output_extension": ".mp4",
    "output_dir": "",
    "delete_source_after_success": False,
    "retry_count": 2,
    "retry_delay_seconds": 1,
    "enable_encode_fallback": False,
    "encode_video_codec": "libx264",
    "encode_crf": 18,
    "encode_preset": "fast",
    "encode_audio_copy": True,
    "concurrent_count": 1,
    "preview_before_start": True,
    "preserve_metadata": True,
    "preserve_timestamps": True,
    "enable_cache": True,
    "cache_filename": ".video_convert_cache.json",
    "work_dir": "",
    "subtitle_formats": ["text", "timed_text", "lrc"],
    # 字幕页开关（未注册默认键的键会在 load 时被过滤丢弃，必须登记）
    "subtitle_use_date_folder": False,
    "subtitle_use_same_dir": True,
    # 音频提取页「提取后自动转字幕」（引擎/本地模型/输出开关，切换即保存）
    "asr_enabled": False,
    "asr_engine": "bijian",
    "asr_local_model": "base",
    "asr_skip_existing": True,
    "asr_output_txt": True,
    "asr_delete_audio": False,
    "asr_language": "zh",
    "asr_chunk_minutes": 10,
    "asr_concurrency": 3,
    "asr_whisper_base": "https://api.openai.com/v1",
    "asr_whisper_key": "",
    "asr_whisper_model": "whisper-1",
    # 视频合并页：合并方式/输出格式/输出位置
    "merge_mode": "copy",
    "merge_out_ext": ".mp4",
    "merge_same_dir": True,
    "merge_date_folder": False,
    # 视频剪辑页：切割/压缩/截图选项
    "editor_cut_export": "each",
    "editor_cut_mode": "copy",
    "editor_cut_same_dir": True,
    "editor_compress_preset": "normal",
    "editor_compress_res": "保持原始",
    "editor_compress_clean": True,
    "editor_shot_interval": 10,
    # 音频提取：first=只取第一条音轨 / all=全部音轨
    "audio_extract_mode": "first",
    # 资产页本地资源「增量模式(写入索引)」
    "local_inc_enabled": False,
    # 资产页本地资源：锁定的扫描根目录 + 锁定态 + 扫描深度（0=仅当前层，-1=全部层级）
    "local_folder": "",
    "local_folder_locked": False,
    "local_scan_depth": -1,
    # 音乐下载页「自动换源」
    "music_fallback_enabled": True,
    # 音乐下载页「下载封面」（读取时只保留已登记的键）
    "music_download_cover": True,
    # 音乐下载页「导出位置」双选项：默认位置(统一导出目录) / 固定位置
    "music_download_use_custom": False,
    "music_download_custom_dir": "",
    # 公众号解析页「导出位置」双选项
    "wechat_use_custom_dir": False,
    "wechat_custom_dir": "",
    # 已获取页导出格式
    "export_formats": ["json", "xlsx", "md"],
    # 已获取页：导出微博帖子时附带评论区聊天记录的前 N 页（0 = 不抓）
    "weibo_comment_pages": 2,
    "launcher_items": [],
    # 快捷跳转「网站」：多层收藏夹（浏览器导入的目录树与链接，独立于 launcher_items）
    "launcher_bookmarks": {},
    "migrate_target_dir": "",
    "max_log_files": 50,  # 启动时仅保留最近 N 个 app_*.log；0 关闭清理
    "memory_limit_mb": 2048,  # 桌面工作集软回收线；0 关闭自动回收
    "page_unload_minutes": 15,  # 离开页面后卸载空闲页；0 关闭
    "unload_pages_on_memory_pressure": True,  # 超出软上限时卸载空闲页
    "theme": "light",
    # 全软件桌面页面使用的可选图片背景（只保存用户图片路径，不复制图片）
    "background_image_path": "",
    "background_image_enabled": False,
    "theme_schedule_enabled": False,
    "theme_follow_system": False,
    "theme_light_time": "07:00",
    "theme_dark_time": "19:00",
    # 主窗口启动、关闭及最大化 / 还原过渡（桌面进程内视觉效果）
    "window_animations_enabled": True,
    # 弹幕姬主播信息卡底部备注（全局设置可改，每行一条）
    "remark_info": "抖音：歆慕\n微博：歆慕XINMU\nb站：歆慕XINMU\n使用信息请标明来源",
    # 账号获取「增量模式(写入数据库)」默认勾选状态（切换即保存）
    "inc_db_checked": True,
    # 账号获取「日期段」过滤范围（YYYY-MM-DD，空 = 该端不限；设置后获取只保留范围内发布内容）
    "fetch_date_start": "",
    "fetch_date_end": "",
    # 淘宝登录态远程验证：最近一次采集成功的卖家 userId（whoami 验证用）
    "taobao_verify_seller_id": "",
    # FFmpeg 自定义位置（目录或 ffmpeg.exe 完整路径；空 = 使用系统 PATH）
    "ffmpeg_path": "",
    # 关闭主窗口时隐藏到系统托盘，程序在后台继续运行（任务/录制不中断）
    "close_to_tray": True,
    # 性能诊断：启动桌面软件后自动普通采样；不自动开启 Python 分配追踪
    "performance_auto_start": False,
    # 软件更新：启动后静默检查 GitHub Releases（每天最多一次）+ 上次检查时间戳
    # + 用户选择「稍后」时忽略的版本号（避免同版本反复提示）
    "auto_check_update": True,
    "update_last_check": 0,
    "update_skip_version": "",
    # 全局设置：文件夹锁定（锁定后拖入文件夹不改变，直到解锁）
    "work_dir_locked": False,
    "export_dir_locked": False,
    # 腾讯文档监控页：文档清单（None = 从未配置过，此时用预置 4 个文档；
    # 用户删空清单会写成 []，不会再复活预置项）+ 定时采集 + 旧版数据迁移标记
    "tcdocs": None,
    "tcdoc_collect_time": "23:50",
    "tcdoc_extra_times": [],
    "tcdoc_schedule_mode": "daily",
    "tcdoc_interval_minutes": 30,
    "tcdoc_scheduled_actions": ["history", "tables"],  # 旧计划保留原采集范围
    "tcdoc_headless": True,
    "tcdoc_legacy_migrated": False,
    "tcdoc_table_page": 200,
    "tcdoc_auto_enabled": True,      # 自动维护总开关（定时任务是否同步）
    "tcdoc_sync_tabs": {},           # {doc_key: [子表名…]}，缺省 = 全部子表
    # 腾讯文档「中间层同步器」：上次选择的目标表格 + 时间范围 + 账号勾选
    "tcdoc_bridge_doc_key": "",
    "tcdoc_bridge_tab_id": "",
    "tcdoc_bridge_days": 30,
    "tcdoc_bridge_accounts": [],
    # 中间层：合作方过滤（腾讯表「发布账号」名单之外的账号只收录提到关键词的作品）
    "tcdoc_bridge_partner_filter": True,
    "tcdoc_bridge_subject_keywords": ["封茗囧菌", "囧菌"],
    # 中间层：免校对模式（上传不再要求先「同步前刷新」，直接推送本地数据）
    "tcdoc_skip_sync_refresh": False,
    # 中间层：字段映射（按目标表浮动配置，键见 toolbox/tcdoc/field_maps.py）
    "tcdoc_field_maps": {},
    # 资产页「图识别（以图搜图）」：CLIP 图像编码器 ONNX（空 = config/models 自动查找）
    "image_search_model": "",
    "image_search_topk": 30,
    # 周边页自动对齐：扫描件精裁模型开关（模型统一放在 models/scan_crop/）
    "scan_crop_model_enabled": True,
    # 本地资料站：固定使用 统一导出目录/本地资料站；GitHub 登录、2 个本地端口
    "webwiki_backend_port": 8000,
    "webwiki_site_port": 8090,
    "webwiki_open_browser": True,
    # 本地资料站 · 站点后台访问统计（mandisa.cn 内部 analytics API）
    "webwiki_analytics_api": "",        # 空 = 用内置地址
    "webwiki_analytics_scope": "human",  # human / qualified / all
    "webwiki_analytics_time": "09:10",   # 每日定时采集时间 HH:MM（多时间点列表首项）
    "webwiki_extra_times": [],            # 每天更多采集时间点（HH:MM 列表）
    "webwiki_schedule_mode": "daily",     # daily / interval / both
    "webwiki_interval_minutes": 60,
    "webwiki_analytics_time2": "",        # 旧版补采时间 1（仅兼容读取）
    "webwiki_analytics_time3": "",        # 旧版补采时间 2（仅兼容读取）
    # 网媒/音乐账号追踪：定时采集（注册 Windows 计划任务，关闭软件也按计划采集）
    "tracker_schedule_mode": "daily",
    "tracker_collect_time": "09:00",
    "tracker_extra_times": [],
    "tracker_interval_minutes": 60,
    "music_schedule_mode": "daily",
    "music_collect_time": "09:00",
    "music_extra_times": [],
    "music_interval_minutes": 60,
    # 夸克网盘备份：多组「本地目录 → 云端文件夹」映射 + 定时（注册 Windows 计划任务）
    "quark_backup_mappings": [],
    "quark_schedule_mode": "daily",
    "quark_backup_time": "02:30",
    "quark_extra_times": [],
    "quark_interval_minutes": 120,
    # 粉丝群快照：订阅名单在页面查询后自动写入 config/fan_groups_targets.json
    # （账号与登录里勾选「粉丝群快照」也会写同一份名单）
    "fangroups_schedule_mode": "daily",
    "fangroups_snapshot_time": "09:00",
    "fangroups_extra_times": [],
    "fangroups_interval_minutes": 360,
    # 粉丝群快照抓取平台（多选，顺序固定）；缺省时四个平台全部抓取
    "fangroups_platforms": ["douyin", "weibo", "bilibili", "qqgroup"],
    # 粉丝群页：上次查看的平台与各平台账号（仅用于进入页面自动恢复）
    "fan_groups_last_platform": "",
    "fan_groups_last_owners": {},
    # 信息获取作品增量：账号取 accounts.txt，只入库不下载媒体
    "info_schedule_mode": "daily",
    "info_collect_time": "08:30",
    "info_extra_times": [],
    "info_interval_minutes": 360,
    # 内容定时采集：订阅对象与业务参数由 content_collect_store 独立保存。
    "chaohua_schedule_mode": "daily",
    "chaohua_collect_time": "09:30",
    "chaohua_extra_times": [],
    "chaohua_interval_minutes": 720,
    "douyin_index_schedule_mode": "daily",
    "douyin_index_collect_time": "09:45",
    "douyin_index_extra_times": [],
    "douyin_index_interval_minutes": 720,
    "netease_fans_schedule_mode": "daily",
    "netease_fans_collect_time": "09:50",
    "netease_fans_extra_times": [],
    "netease_fans_interval_minutes": 720,
    # 首页看板「追踪账号」下钻抽屉：用户勾选要观察的账号 key；None = 未配置（默认全部观察）
    "home_watch_accounts": None,
    # 直播总结（大模型方案）：接口地址 / 模型名 / 每块字数 / 输出目录；
    # API Key 单独加密存 config/livestream_summary.json，不写进 config.json
    "livestream_summary_base_url": "https://api.openai.com/v1",
    "livestream_summary_api_format": "",
    "livestream_summary_model": "",
    "livestream_summary_chunk_chars": 6000,
    "livestream_summary_output_dir": "",
    "livestream_summary_mode": "ai",
    "livestream_summary_local": {},
    # WebUI 独立服务：设置页启动端口、自动启动与局域网访问（独立子进程）
    "webui_port": 8765,
    "webui_auto_start": False,
    "webui_lan": False,
    "webui_lan_insecure": False,
    # 公网隧道：none / cloudflare（快速隧道）/ tailscale / frp
    "webui_tunnel": "none",
    "webui_tunnel_frp_config": "",
    "webui_tunnel_frp_public_url": "",
}


def load_convert_config() -> Dict[str, Any]:
    data = _read_json(_cfg_path())
    user = data.get("convert", {})
    merged = DEFAULT_CONVERT_CONFIG_DICT.copy()
    for k, v in user.items():
        if k in merged:
            merged[k] = v
    # work_dir / subtitle_formats 可能在顶层
    for k in ("work_dir", "subtitle_formats"):
        if k in data:
            merged[k] = data[k]
    return merged


def _config_document_readonly() -> Dict[str, Any]:
    """固定 config.json 的原生只读快照；不调用旧定位器或迁移入口。"""
    from .convert_cache_store import config_readonly_probe

    with open_config_readonly_snapshot(config_readonly_probe) as document:
        return document


def load_convert_config_readonly() -> Dict[str, Any]:
    """安全读取已存在设置，沿用转换默认值及顶层覆盖语义。"""
    data = _config_document_readonly()
    return _merge_convert_document(data)


def _merge_convert_document(data):
    user = data.get("convert", {})
    if type(user) is not dict:
        raise ValueError("config_invalid")
    merged = DEFAULT_CONVERT_CONFIG_DICT.copy()
    for key, value in user.items():
        if key in merged:
            merged[key] = value
    for key in ("work_dir", "subtitle_formats"):
        if key in data:
            merged[key] = data[key]
    return merged


@contextmanager
def convert_config_readonly_session():
    """Hold a no-write/no-delete configuration snapshot for one file operation."""
    from .convert_cache_store import config_readonly_session_probe
    with open_config_readonly_snapshot(config_readonly_session_probe) as document:
        yield _merge_convert_document(document)


def save_convert_config(config: Dict[str, Any]):
    data = _read_json(_cfg_path())
    data["convert"] = {k: v for k, v in config.items()
                       if k not in ("work_dir", "subtitle_formats")}
    if "work_dir" in config:
        data["work_dir"] = config["work_dir"]
    if "subtitle_formats" in config:
        data["subtitle_formats"] = config["subtitle_formats"]
    _write_json(_cfg_path(), data)


def set_scan_crop_model_enabled(enabled: bool):
    cfg = load_convert_config()
    cfg["scan_crop_model_enabled"] = bool(enabled)
    save_convert_config(cfg)


# ==================== 转换缓存 ====================

def load_convert_cache() -> Dict[str, Any]:
    return _read_json(_cache_path()).get("convert_cache", {})


def save_convert_cache(cache: Dict[str, Any]):
    data = _read_json(_cache_path())
    data["convert_cache"] = cache
    _write_json(_cache_path(), data)


@contextmanager
def convert_cache_transaction():
    """转换缓存的显式安全事务；旧调用者仍保留既有读写行为。

    目录优先级由本 owner 提供，专用存储层逐级 no-follow 打开并持锁。
    不调用 get_config_dir()，不探写未经核验的目录，不接触配置或凭据。
    生命周期内同时持有线程锁与进程锁，保存失败或读回不一致必须抛出。
    """
    from .convert_cache_store import open_convert_cache_transaction

    root = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).parent.parent.parent)
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    with open_convert_cache_transaction(
            root / "config", base / "FengMingToolbox" / "config") as session:
        yield session


def save_subtitle_config_settings(formats, same_dir, date_folder):
    """只原子保存字幕格式及两个开关；不经旧配置整份尽力写入入口。

    专用存储只打开 config.json，锁定固定目标、拒绝链接并读回验证，
    其余字段原样保留；不打开任何账户、登录快照或凭据存储。
    """
    from .convert_cache_store import save_subtitle_settings

    root = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).parent.parent.parent)
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    save_subtitle_settings(root / "config", base / "FengMingToolbox" / "config",
                           formats, same_dir, date_folder)


# ==================== 重命名配置 ====================

@dataclass
class RenameConfig:
    root_path: str = ""
    account_list: List[str] = field(default_factory=lambda: [
        "封茗囧菌", "封茗囧菌的啊团", "封茗囧菌咨讯站", "琉璃若水"
    ])
    live_types: List[str] = field(default_factory=lambda: [
        "聊天", "游戏", "巡演", "签售", "线下", "生日", "调试", "跨年"
    ])
    video_suffix: str = ".mp4"
    subtitle_suffixes: List[str] = field(default_factory=lambda: [
        ".srt", ".lrc", ".txt", ".ass", ".vtt"
    ])
    skip_subfolders: List[str] = field(default_factory=lambda: [
        "修复", "合并", "线下", "琉璃直播间", "temp_video_fix"
    ])
    cache_file: str = "rename_cache.json"
    log_file: str = "rename_log.log"
    history_file: str = "rename_history.json"
    subtitle_match_threshold: float = 0.6
    extract_audio: bool = False
    audio_output_mode: str = "same"
    audio_output_dir: str = ""
    extra_info: str = "【腾讯文档】封茗囧菌数据汇总库 https://docs.qq.com/sheet/DRnd3bkhkQUR1aEJr"
    append_extra_info: bool = True
    platform_list: List[str] = field(default_factory=lambda: [
        "抖音", "B站", "微博", "小红书", "快手"
    ])
    default_account: str = ""  # 未指定时沿用账户列表首项
    default_platform: str = "抖音"
    preview_defaults: Dict[str, Any] = field(default_factory=dict)


DEFAULT_RENAME_CONFIG_DICT = {
    "account_list": ["封茗囧菌", "封茗囧菌的啊团", "封茗囧菌咨讯站", "琉璃若水"],
    "live_types": ["聊天", "游戏", "巡演", "签售", "线下", "生日", "调试", "跨年"],
    "video_suffix": ".mp4",
    "subtitle_suffixes": [".srt", ".lrc", ".txt", ".ass", ".vtt"],
    "skip_subfolders": ["修复", "合并", "线下", "琉璃直播间", "temp_video_fix"],
    "cache_file": "rename_cache.json",
    "log_file": "rename_log.log",
    "history_file": "rename_history.json",
    "subtitle_match_threshold": 0.6,
    "extract_audio": False,
    "audio_output_mode": "same",
    "audio_output_dir": "",
    "extra_info": "【腾讯文档】封茗囧菌数据汇总库 https://docs.qq.com/sheet/DRnd3bkhkQUR1aEJr",
    "append_extra_info": True,
    "platform_list": ["抖音", "B站", "微博", "小红书", "快手"],
    "default_account": "",
    "default_platform": "抖音",
    "preview_defaults": {},
    "launcher_items": [],
}

_rename_config: Optional[RenameConfig] = None


def load_rename_config_readonly() -> RenameConfig:
    """Read naming defaults from a pinned snapshot without changing desktop caches."""
    return _rename_config_from_document(_config_document_readonly())


def _rename_config_from_document(document):
    user = document.get("rename", {})
    if type(user) is not dict:
        raise ValueError("config_invalid")
    config = RenameConfig()
    for key, value in user.items():
        if key in config.__dataclass_fields__:
            setattr(config, key, value)
    return config


def load_organize_context_readonly() -> Dict[str, Any]:
    """One immutable config snapshot supplies the work root and skipped folders."""
    return _organize_context_from_document(_config_document_readonly())


def _organize_context_from_document(data):
    convert, rename = data.get("convert", {}), data.get("rename", {})
    if type(convert) is not dict or type(rename) is not dict:
        raise ValueError("config_invalid")
    work_dir = data.get("work_dir", convert.get("work_dir", ""))
    skipped = rename.get("skip_subfolders", RenameConfig().skip_subfolders)
    from .convert_cache_store import _component
    if (type(work_dir) is not str or not work_dir or len(work_dir) > 16000
            or type(skipped) is not list or len(skipped) > 256
            or any(type(name) is not str or not _component(name) for name in skipped)):
        raise ValueError("config_invalid")
    return {"work_dir": work_dir, "skip_subfolders": list(skipped)}


@contextmanager
def organize_context_readonly_session():
    """Pin work-root configuration for an entire recording-file operation."""
    from .convert_cache_store import config_readonly_session_probe
    with open_config_readonly_snapshot(config_readonly_session_probe) as document:
        yield _organize_context_from_document(document)


@contextmanager
def rename_context_readonly_session():
    """Pin naming settings and their work root from the same document."""
    from .convert_cache_store import config_readonly_session_probe
    with open_config_readonly_snapshot(config_readonly_session_probe) as document:
        context = _organize_context_from_document(document)
        context["rename"] = _rename_config_from_document(document)
        yield context


def _recording_config_locations():
    root = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).parent.parent.parent)
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return root / "config", base / "FengMingToolbox" / "config"


def save_rename_config_settings(patch):
    """Atomically patch naming fields, preserving all unrelated configuration."""
    from .convert_cache_store import save_rename_settings
    config = RenameConfig()
    user = save_rename_settings(*_recording_config_locations(), patch,
                                default_live_types=config.live_types,
                                default_accounts=config.account_list,
                                default_platforms=config.platform_list)
    for key, value in user.items():
        if key in config.__dataclass_fields__:
            setattr(config, key, value)
    global _rename_config
    _rename_config = config


def load_organize_config_readonly() -> Dict[str, Any]:
    """Read only existing fixed organize.json using the configuration priority."""
    from .convert_cache_store import organize_readonly_probe
    with open_config_readonly_snapshot(organize_readonly_probe) as document:
        return document


def save_organize_auto_upload(enabled):
    """Persist only the naming-to-upload preference; perform no external action."""
    from .convert_cache_store import save_organize_auto_upload as save
    save(*_recording_config_locations(), enabled)


def _upload_context_from_documents(config, organize, organize_exists):
    from .convert_cache_store import _upload_revision, _upload_templates, _upload_text
    context = _organize_context_from_document(config)
    templates, active = _upload_templates(organize)
    context.update(ffmpeg_path=_upload_text(config.get("convert", {}).get("ffmpeg_path", ""), 16000),
                   upload_templates=templates, active_upload_template=active,
                   revision=_upload_revision(config, organize, organize_exists))
    return context


@contextmanager
def upload_context_readonly_session():
    """Pin both existing posting documents without creating or probe-writing."""
    from .convert_cache_store import upload_readonly_probe
    with open_config_readonly_snapshot(upload_readonly_probe) as documents:
        yield _upload_context_from_documents(*documents)


def save_upload_template_settings(name, settings_or_none, expected_revision):
    """CAS only named posting templates; no account store or external action."""
    from .convert_cache_store import save_upload_template_settings as save
    documents = save(*_recording_config_locations(), name, settings_or_none, expected_revision,
                     validate_documents=_upload_context_from_documents)
    return _upload_context_from_documents(*documents)


def load_launcher_items_readonly():
    """Read the shared launcher list without path probes or migrations."""
    from .convert_cache_store import _launcher_items
    items, _ = _launcher_items(load_convert_config_readonly().get("launcher_items", []))
    return items


def load_launcher_items_with_revision():
    """Read launcher items together with their optimistic revision."""
    from .convert_cache_store import _launcher_items
    return _launcher_items(load_convert_config().get("launcher_items", []))


def save_launcher_items_settings(items, expected_revision):
    """Replace only launcher items under an optimistic revision check."""
    from .convert_cache_store import save_launcher_settings
    return save_launcher_settings(*_recording_config_locations(), items, expected_revision)


def save_launcher_bookmarks_settings(bookmarks, expected_revision):
    """Replace only launcher bookmarks under an optimistic revision check."""
    from .convert_cache_store import save_launcher_bookmarks
    return save_launcher_bookmarks(*_recording_config_locations(), bookmarks, expected_revision)


def migrate_launcher_links_settings(bookmarks, bookmarks_revision, items, items_revision):
    """Atomically migrate legacy launcher link items into bookmarks root."""
    from .convert_cache_store import migrate_launcher_links
    return migrate_launcher_links(*_recording_config_locations(), bookmarks, bookmarks_revision,
                                  items, items_revision)


def save_audio_config_settings(patch):
    """Patch only public audio/ASR settings; service secrets stay untouched."""
    from .convert_cache_store import save_audio_settings
    save_audio_settings(*_recording_config_locations(), patch)


def load_rename_config() -> RenameConfig:
    global _rename_config
    data = _read_json(_cfg_path())
    user = data.get("rename", {})
    if not user:
        _rename_config = RenameConfig()
        return _rename_config
    cfg = RenameConfig()
    for key, value in user.items():
        if hasattr(cfg, key):
            setattr(cfg, key, value)
    _rename_config = cfg
    return cfg


def save_rename_config(config: RenameConfig):
    global _rename_config
    _rename_config = config
    data = _read_json(_cfg_path())
    # 默认参数由专用补丁保存，常规设置或旧页面快照不能把它写回旧值。
    existing = data.get("rename", {})
    data["rename"] = {
        "account_list": config.account_list,
        "live_types": config.live_types,
        "video_suffix": config.video_suffix,
        "subtitle_suffixes": config.subtitle_suffixes,
        "skip_subfolders": config.skip_subfolders,
        "cache_file": config.cache_file,
        "log_file": config.log_file,
        "history_file": config.history_file,
        "subtitle_match_threshold": config.subtitle_match_threshold,
        "extract_audio": config.extract_audio,
        "audio_output_mode": config.audio_output_mode,
        "audio_output_dir": config.audio_output_dir,
        "extra_info": config.extra_info,
        "append_extra_info": config.append_extra_info,
        "platform_list": config.platform_list,
    }
    for key in ("default_account", "default_platform", "preview_defaults"):
        if isinstance(existing, dict) and key in existing:
            setattr(config, key, existing[key])
            data["rename"][key] = existing[key]
    _write_json(_cfg_path(), data)


def get_rename_config() -> RenameConfig:
    global _rename_config
    if _rename_config is None:
        _rename_config = load_rename_config()
    return _rename_config


# ==================== 重命名缓存 / 历史 ====================





# 保留兼容路径引用


# ==================== 路径兼容（返回None表示不再使用独立文件） ====================







# ==================== 统一导出目录 ====================

def get_export_dir_readonly() -> Path:
    """仅解析已保存的导出目录；不探写、创建目录或迁移旧文件。"""
    data = _read_json(get_config_dir_readonly() / "config.json")
    directory = data.get("export_dir") if isinstance(data, dict) else None
    return Path(directory) if directory else get_app_root() / "download"


def get_export_dir() -> Path:
    """统一导出目录（默认 软件根/download，不存在时自动创建）。"""
    data = _read_json(_cfg_path())
    d = data.get("export_dir", "")
    if d:
        p = Path(d)
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except Exception:
            pass
    return get_app_root() / "download"


def set_export_dir(path: str):
    data = _read_json(_cfg_path())
    data["export_dir"] = path
    _write_json(_cfg_path(), data)


def set_ffmpeg_path(path: str):
    """全局设置「FFmpeg 位置」：目录或 ffmpeg.exe 完整路径，空串 = 使用系统 PATH。"""
    data = _read_json(_cfg_path())
    data.setdefault("convert", {})["ffmpeg_path"] = path
    _write_json(_cfg_path(), data)


def _check_directory_chain(path):
    """Reject links/junctions and non-directories before any runtime mkdir/IO."""
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("unsafe_runtime_directory")
    for item in reversed((path, *path.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("unsafe_runtime_directory")
    return path


def get_log_dir(category=None):
    """Single log root, never config/download or a credential-store fallback."""
    if category not in (None, "tasks", "tcdoc", "webwiki", "recording", "webui"):
        raise ValueError("unknown_log_category")
    path = get_app_root() / "logs"
    if category:
        path /= category
    path = _check_directory_chain(path)
    path.mkdir(parents=True, exist_ok=True)
    return _check_directory_chain(path)


def get_log_path(name, category=None):
    if (type(name) is not str or not re.fullmatch(r"[\w.\-]{1,180}\.log", name)
            or name.startswith(".") or ":" in name):
        raise ValueError("invalid_log_filename")
    is_reserved = getattr(os.path, "isreserved", None)
    if is_reserved is not None:
        reserved = is_reserved(name)
    else:
        from pathlib import PureWindowsPath
        reserved = PureWindowsPath(name).is_reserved()
    if reserved:
        raise ValueError("invalid_log_filename")
    return get_log_dir(category) / name


# Old roots remain readable in place. No automatic move, merge or deletion.
LEGACY_EXPORT_CATEGORIES = {
    "subtitle": "字幕文件",
    "video_merge": "视频合并",
    "music": "歌曲文件",
    "music_info": "音乐信息",
    "tracker": "账号追踪数据",
    "music_tracker": "音乐账号数据",
    "video_data": "已获取数据",
    "danmaku": "弹幕文件",
    "danmaku_bili": "弹幕文件B站",
    "video_danmaku": "作品弹幕",
    "douyin_emoji": "抖音表情包",
    "douyin_comments": "评论区",
    "video_comments": "评论区",
    "wechat": "公众号文章",
    "douyin_index": "抖音指数",
    "douyin_shop": "抖音商品",
    "bili_shop": "B站小店",
    "fan_groups": "粉丝群",
    "tcdoc": "腾讯文档数据",
    "webwiki_monitor": "站点监控数据",
    "weibo_chaohua": "微博超话",
    "netease_fans": "网易云乐迷团",
    "livestream_summary": "直播总结",
    "images": "导出的图片", "image_crop": "图片裁切",
    "cover_source": "封面底图", "cover_output": "套版封面",
    "certificate": "证书", "bili_resource": "B站资源",
    "taobao_shop": "淘宝商品", "xianyu_shop": "闲鱼商品",
    "tickets": "票务演出", "offline_events": "线下现场视频",
    "live_record": "直播录制", "videos": "导出的视频",
    "netdisk": "网盘下载", "webwiki": "本地资料站",
    "quiz_tool": "刷题工具",
}

# Persistent primary stores retain their established root and security contract.
# All remaining outputs share a small number of type roots, created on demand.
EXPORT_CATEGORIES = {
    **LEGACY_EXPORT_CATEGORIES,
    "subtitle": "媒体/字幕文件", "video_merge": "媒体/视频合并",
    "videos": "媒体/导出的视频", "offline_events": "媒体/线下现场视频",
    "music": "音乐/歌曲文件", "music_info": "音乐/音乐信息",
    "tracker": "账号追踪/网媒账号", "music_tracker": "账号追踪/音乐账号",
    "douyin_index": "账号追踪/抖音指数", "fan_groups": "账号追踪/粉丝群",
    "weibo_chaohua": "账号追踪/微博超话", "netease_fans": "账号追踪/网易云乐迷团",
    "danmaku": "直播/弹幕/抖音", "danmaku_bili": "直播/弹幕/B站",
    "video_danmaku": "采集资料/作品弹幕",
    "live_record": "直播/录制", "livestream_summary": "直播/总结",
    "douyin_emoji": "图片/表情包/抖音", "bili_resource": "图片/B站资源",
    "qqmusic_resource": "图片/QQ音乐资源",
    "images": "图片/导出的图片", "image_crop": "图片/裁切",
    "cover_source": "图片/封面底图", "cover_output": "图片/套版封面",
    "certificate": "图片/证书",
    "douyin_comments": "采集资料/评论区", "video_comments": "采集资料/评论区",
    "wechat": "采集资料/公众号文章",
    "douyin_shop": "购物/抖音商品", "bili_shop": "购物/B站小店",
    "taobao_shop": "购物/淘宝商品", "xianyu_shop": "购物/闲鱼商品",
    "tickets": "购物/票务演出", "netdisk": "网盘/下载",
    "performance": "性能诊断",
    "quiz_tool": "本地工具/刷题工具",
    "chat_export": "本地工具/聊天记录",
}


def export_category_path(category, export_root):
    """Pure path selection, legacy-first, no mkdir/probe writes/migration.

    An existing legacy directory remains authoritative until the user explicitly
    relocates it; empty old roots are not removed behind the user's back either.
    Both reads and writes must use this owner rather than join the display map.
    """
    if type(category) is not str or category not in EXPORT_CATEGORIES:
        raise ValueError("unknown_export_category")
    root = _check_directory_chain(export_root)
    legacy_name = LEGACY_EXPORT_CATEGORIES.get(category)
    if legacy_name is not None:
        legacy = _check_directory_chain(root / legacy_name)
        if legacy.is_dir():
            return _check_directory_chain(legacy)
    return _check_directory_chain(root / EXPORT_CATEGORIES[category])


def export_category_names(export_root):
    """List existing registered leaves in both layouts, without mkdir or migration."""
    root = _check_directory_chain(export_root)
    names = dict.fromkeys((*LEGACY_EXPORT_CATEGORIES.values(), *EXPORT_CATEGORIES.values()))
    result = []
    for name in names:
        try:
            path = _check_directory_chain(root / name)
            if path.is_dir():
                result.append(name)
        except (OSError, ValueError):
            # An unsafe category must not hide other independent safe categories.
            continue
    return result


def export_named_category_path(name, export_root):
    """Resolve an exact registered display path; never treat user text as a key/path."""
    if (type(name) is not str or name not in
            {*LEGACY_EXPORT_CATEGORIES.values(), *EXPORT_CATEGORIES.values()}):
        raise ValueError("unknown_export_category")
    return _check_directory_chain(_check_directory_chain(export_root) / name)


def get_export_subdir_path(category: str) -> Path:
    """只返回已有分类路径；不建目录、探写或触发旧布局迁移。

    保存的统一导出位置与默认位置沿用 owner 的只读优先级，实际打开与
    创建由调用方在核验目录边界后完成。未知分类失败拒绝，不回退根目录。
    """
    if not isinstance(category, str) or category not in EXPORT_CATEGORIES:
        raise ValueError("unknown_export_category")
    return export_category_path(category, configured_export_root())


def configured_export_root() -> Path:
    """解析原生只读配置，无探写、回落或迁移。"""
    data = _config_document_readonly()
    directory = data.get("export_dir", "")
    if type(directory) is not str:
        raise ValueError("config_invalid")
    root = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).parent.parent.parent)
    return _check_directory_chain(Path(directory) if directory else root / "download")


def export_output_dir(category: str, child: str | None = None, *, create=True) -> Path:
    """只读时不建目录，写入时逐层创建，失败不切换根目录。"""
    from toolbox.convert_cache_store import ConvertCacheError
    from toolbox.media_file_guard import valid_name
    from toolbox.native_media_directory import locked_directory

    try:
        path = get_export_subdir_path(category)
        if child is not None:
            if not valid_name(child):
                raise ValueError("invalid_export_child")
            path = _check_directory_chain(path / child)
        if create:
            with locked_directory(path, create=True):
                pass
        return path
    except (OSError, ValueError, ConvertCacheError) as exc:
        raise OSError("导出目录不可用，请检查全局设置中的路径和目录权限") from exc


def get_export_subdir(category: str) -> Path:
    """Create only the requested, validated category; never migrate user files."""
    path = export_category_path(category, get_export_dir())
    path.mkdir(parents=True, exist_ok=True)
    return _check_directory_chain(path)


def get_music_download_dir_readonly() -> Path:
    """读取已选择的歌曲目录，不建目录、探写、迁移或在失败时切换输出位置。"""
    data = _read_json(get_config_dir_readonly() / "config.json")
    data = data if isinstance(data, dict) else {}
    cfg = data.get("convert", {})
    cfg = cfg if isinstance(cfg, dict) else {}
    custom = cfg.get("music_download_custom_dir", "")
    if cfg.get("music_download_use_custom") and custom:
        return Path(custom)
    export = data.get("export_dir", "")
    root = Path(export) if export else get_app_root() / "download"
    return export_category_path("music", root)


def get_music_download_dir() -> Path:
    """歌曲下载目录：优先「固定位置」（音乐下载页双选项），否则统一导出目录/歌曲文件。"""
    cfg = load_convert_config()
    d = cfg.get("music_download_custom_dir", "")
    if cfg.get("music_download_use_custom") and d:
        p = Path(d)
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p
        except OSError:
            pass
    return get_export_subdir("music")


_VD_LAYOUT_MIGRATED = False
_VD_LAYOUT_LOCK = threading.Lock()


def _migrate_video_data_layout(video_dir: Path):
    """旧目录结构 → 「平台_文件 / 平台_媒体」新结构（首次访问时一次性迁移）。

    旧：已获取数据/douyin（数据导出）+ 已获取数据/抖音（媒体，内含作者子目录）
    新：已获取数据/抖音_文件 + 已获取数据/抖音_媒体
    目标已存在时逐项合并，重名冲突加 `_旧` 后缀；线程安全，失败静默不阻塞主流程。
    """
    global _VD_LAYOUT_MIGRATED
    if _VD_LAYOUT_MIGRATED:
        return
    with _VD_LAYOUT_LOCK:
        if _VD_LAYOUT_MIGRATED:
            return
        try:
            import shutil
            from toolbox.utils import PLATFORM_CN, DATA_DIR_SUFFIX, MEDIA_DIR_SUFFIX
            for en, cn in PLATFORM_CN.items():
                for suffix, old in ((DATA_DIR_SUFFIX, en), (MEDIA_DIR_SUFFIX, cn)):
                    src = video_dir / old
                    dst = video_dir / f"{cn}{suffix}"
                    if not src.is_dir() or src == dst:
                        continue
                    if not dst.exists():
                        src.rename(dst)
                        continue
                    if src.resolve() == dst.resolve():
                        continue
                    for item in src.iterdir():
                        target = dst / item.name
                        if target.exists():
                            stem, ext = os.path.splitext(item.name)
                            target = dst / f"{stem}_旧{ext}"
                        shutil.move(str(item), str(target))
                    shutil.rmtree(src, ignore_errors=True)
        except Exception:
            pass  # 迁移失败不影响导出/下载主流程
        _VD_LAYOUT_MIGRATED = True


def ensure_export_structure():
    """Compatibility startup hook: create the root only, not unused categories."""
    _check_directory_chain(get_export_dir()).mkdir(parents=True, exist_ok=True)


# ==================== 工作目录 ====================

def set_work_dir(path: str) -> bool:
    """设置默认工作目录并保存。"""
    cfg = load_convert_config()
    cfg["work_dir"] = path
    save_convert_config(cfg)
    return True


def has_date_subfolders(directory: str) -> bool:
    """检查目录下是否存在日期格式（20XXXXXX）的子文件夹。"""
    from .date_folders import has_date_subfolders as _has_date_subfolders
    return _has_date_subfolders(directory)


# ==================== 初始化 ====================

def init_all_configs():
    # 迁移旧文件
    _migrate_if_needed()

    # 确保 config.json 存在
    if not _cfg_path().exists():
        _write_json(_cfg_path(), {
            "convert": DEFAULT_CONVERT_CONFIG_DICT.copy(),
            "rename": DEFAULT_RENAME_CONFIG_DICT.copy(),
            "work_dir": "",
            "subtitle_formats": ["text", "timed_text", "lrc"],
        })

    # 确保 cache.json 存在
    if not _cache_path().exists():
        _write_json(_cache_path(), {
            "convert_cache": {},
            "rename_cache": {"processed_files": [], "finished_folders": []},
            "rename_history": [],
        })

    # 日志由统一日志 owner 按需创建；不在 config 预建日志。

    # 只确保导出根存在，分类按实际使用创建
    ensure_export_structure()

    # 加载配置
    load_convert_config()
    load_rename_config()


def save_dashboard_watch_settings(selection, expected_revision):
    """Save only the existing dashboard watch key through the native owner."""
    from .convert_cache_store import save_dashboard_watch_settings as save
    return save(*_recording_config_locations(), selection, expected_revision)

@contextmanager
def image_sorter_context_readonly_session():
    """Pin the selected existing public settings and expose its canonical cache location."""
    from .convert_cache_store import image_sorter_readonly_probe
    with open_config_readonly_snapshot(image_sorter_readonly_probe) as context:
        yield context


def save_image_sorter_settings(patch, expected_revision):
    """CAS only public image_sorter keys; no legacy config locator or broad save."""
    from .convert_cache_store import save_image_sorter_settings as save
    save(*_recording_config_locations(), patch, expected_revision)
    with image_sorter_context_readonly_session() as context:
        return context


def get_memory_limit_mb():
    """Private config owner's read-only value; invalid config never authorizes GC."""
    document = _config_document_readonly()
    convert = document.get("convert", {})
    if type(convert) is not dict:
        raise ValueError("invalid_memory_limit")
    value = convert.get("memory_limit_mb", 2048)
    if type(value) is not int or not 0 <= value <= 131072:
        raise ValueError("invalid_memory_limit")
    return value


def save_memory_limit_settings(limit_mb):
    from .convert_cache_store import save_memory_limit_settings as save
    return save(*_recording_config_locations(), limit_mb)


def get_page_lifecycle_settings():
    """Read-only idle-page unload policy; invalid config rejects."""
    document = _config_document_readonly()
    convert = document.get("convert", {})
    if type(convert) is not dict:
        raise ValueError("invalid_page_lifecycle")
    minutes = convert.get("page_unload_minutes", 15)
    unload = convert.get("unload_pages_on_memory_pressure", True)
    if type(minutes) is not int or not 0 <= minutes <= 1440:
        raise ValueError("invalid_page_unload_minutes")
    if type(unload) is not bool:
        raise ValueError("invalid_unload_on_pressure")
    return minutes, unload


def save_page_lifecycle_settings(limit_mb, unload_minutes, unload_on_pressure):
    from .convert_cache_store import save_page_lifecycle_settings as save
    return save(*_recording_config_locations(), limit_mb, unload_minutes, unload_on_pressure)


def save_collection_config_settings(patch):
    """Update only public collection preferences under the config owner's lock."""
    from .convert_cache_store import save_collection_settings as save
    return save(*_recording_config_locations(), patch)


@contextmanager
def webwiki_settings_readonly_session():
    """Read public site settings without mkdir, legacy locators or credentials."""
    from .convert_cache_store import config_readonly_session_probe, _webwiki_settings_context
    primary, _fallback = _recording_config_locations()
    with open_config_readonly_snapshot(config_readonly_session_probe) as document:
        yield _webwiki_settings_context(document, primary.parent / "download")


def save_webwiki_settings(values, expected_revision):
    """Merge only the two site port keys using the native owner's CAS publication."""
    from .convert_cache_store import save_webwiki_settings as save
    primary, fallback = _recording_config_locations()
    return save(primary, fallback, values, expected_revision, primary.parent / "download")


@contextmanager
def music_tag_settings_readonly_session():
    """Pinned public tag preferences; no legacy migration or mkdir."""
    from .convert_cache_store import config_readonly_session_probe, _music_tag_settings_context
    with open_config_readonly_snapshot(config_readonly_session_probe) as document:
        yield _music_tag_settings_context(document)


def save_music_tag_settings(patch, expected_revision, *, columns=False):
    """Scoped owner for known public tag keys; preserves all unrelated data."""
    from .convert_cache_store import save_music_tag_settings as save
    return save(*_recording_config_locations(), patch, expected_revision, columns=columns)


# Process-local capability: paths/proofs remain private to the config owner.
import weakref as _playback_weakref
_PLAYBACK_SELECTION_KEY = object()
_PLAYBACK_SELECTION_LOCK = threading.Lock()
_PLAYBACK_SELECTIONS = _playback_weakref.WeakKeyDictionary()


class _ImageSorterPlaybackSelection:
    __slots__ = ('__weakref__',)

    def __new__(cls, key):
        if cls is not _ImageSorterPlaybackSelection or key is not _PLAYBACK_SELECTION_KEY:
            raise ValueError('invalid_image_sorter_playback_selection')
        return super().__new__(cls)

    def __reduce__(self):
        raise TypeError('image_sorter_playback_selection_is_process_local')

    def __reduce_ex__(self, protocol):
        return self.__reduce__()


@contextmanager
def image_sorter_playback_context_readonly_session(selection=None):
    """Pin one owner-selected location; resume never probes writes or falls back."""
    from .convert_cache_store import _image_sorter_playback_probe
    if selection is None:
        @contextmanager
        def select(directory_path, *, require_writable):
            with _image_sorter_playback_probe(directory_path,
                    require_writable=require_writable) as snapshot:
                if snapshot is None:
                    yield None
                else:
                    context, proof = snapshot
                    token = _ImageSorterPlaybackSelection(_PLAYBACK_SELECTION_KEY)
                    with _PLAYBACK_SELECTION_LOCK:
                        _PLAYBACK_SELECTIONS[token] = proof
                    yield context, token
        with open_config_readonly_snapshot(select) as selected:
            yield selected
        return
    if type(selection) is not _ImageSorterPlaybackSelection:
        raise ValueError('invalid_image_sorter_playback_selection')
    with _PLAYBACK_SELECTION_LOCK:
        proof = _PLAYBACK_SELECTIONS.get(selection)
    if proof is None:
        raise ValueError('invalid_image_sorter_playback_selection')
    with _image_sorter_playback_probe(proof[0], require_writable=False, expected=proof) as snapshot:
        if snapshot is None:
            raise ValueError('image_sorter_playback_selection_unavailable')
        context, _ = snapshot
        yield context, selection

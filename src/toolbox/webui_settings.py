"""WebUI 系统设置（L3）：工作目录 / 导出目录 / 外观主题。

与桌面端共用同一份配置；可选本地推理组件由独立的共享用例管理。
"""

import json
import math
from pathlib import Path, PosixPath, WindowsPath

from toolbox.config_manager import (get_export_dir, load_convert_config,
                                   save_convert_config, set_export_dir)

_THEMES = ("light", "dark", "auto")


def _dir_text(value) -> str:
    return str(value or "").strip()


def _check_dir(text: str, label: str) -> Path:
    path = Path(text)
    if not path.is_absolute():
        raise ValueError(f"{label}请填写完整路径")
    if path.parent == path:
        raise ValueError(f"{label}不要使用磁盘根目录，请选择具体文件夹")
    if not path.is_dir():
        raise ValueError(f"{label}不存在或不是文件夹")
    return path


def _settings_scalar(value):
    kind = type(value)
    if value is None or kind is bool:
        return value
    if kind is str:
        try:
            if len(value) <= 2 * 1024 * 1024 and len(value.encode("utf-8")) <= 2 * 1024 * 1024:
                return value
        except UnicodeError:
            pass
    elif kind is int and value.bit_length() <= 4096:
        return value
    elif kind is float and math.isfinite(value):
        return value
    raise ValueError() from None


def _settings_export(value):
    if type(value) is str:
        return _settings_scalar(value)
    if type(value) in (PosixPath, WindowsPath):
        parts = value.parts
        if len(parts) <= 100_000 and sum(len(part) + 1 for part in parts) <= 2 * 1024 * 1024:
            return value
    raise ValueError() from None


def _public_settings(data):
    try:
        from toolbox.output_privacy import json_bytes
        public = json.loads(json_bytes(data))
        if type(public) is not dict:
            raise ValueError()
        # These values drive editable settings; do not return a redacted path
        # or a removed/changed control that could be saved back as real data.
        for key, value in data.items():
            if key != "note" and (key not in public or type(public[key]) is not type(value)
                                   or public[key] != value):
                raise ValueError()
        return public
    except Exception:
        raise ValueError() from None


def _raw_system_settings() -> dict:
    """当前目录、迁移目标与主题设置（只读）。"""
    cfg = load_convert_config()
    if type(cfg) is not dict or len(cfg) > 100_000 or any(type(key) is not str for key in cfg):
        raise ValueError() from None
    return {
        "work_dir": _dir_text(_settings_scalar(cfg.get("work_dir"))),
        "export_dir": str(_settings_export(get_export_dir())),
        "migrate_target_dir": _dir_text(_settings_scalar(cfg.get("migrate_target_dir"))),
        "work_dir_locked": bool(_settings_scalar(cfg.get("work_dir_locked"))),
        "export_dir_locked": bool(_settings_scalar(cfg.get("export_dir_locked"))),
        "theme": str(_settings_scalar(cfg.get("theme")) or "light"),
        "theme_follow_system": bool(_settings_scalar(cfg.get("theme_follow_system"))),
        "note": "目录、迁移目标与主题与桌面端共用同一配置；本地推理模块与模型可在本页按需准备，"
                "其他依赖沿用桌面端的管理入口。",
    }


def system_settings() -> dict:
    """当前目录、迁移目标与主题设置（只读）。"""
    return _public_settings(_raw_system_settings())


def save_system_dirs(work_dir=None, export_dir=None,
                     migrate_target_dir=None,
                     confirmed: bool = False) -> dict:
    """保存工作目录 / 导出目录 / 迁移目标目录（空值表示不修改）。"""
    if not confirmed:
        raise ValueError("请确认后再保存目录设置")
    cfg = load_convert_config()
    work = _dir_text(work_dir)
    export = _dir_text(export_dir)
    migrate = _dir_text(migrate_target_dir)
    if not work and not export and not migrate:
        raise ValueError("请至少填写一个目录")
    changed = {}
    if work:
        if cfg.get("work_dir_locked"):
            raise ValueError("工作目录已锁定，请在桌面端解锁后再修改")
        path = _check_dir(work, "工作目录")
        cfg["work_dir"] = str(path)
        changed["work_dir"] = str(path)
    if export:
        if cfg.get("export_dir_locked"):
            raise ValueError("导出目录已锁定，请在桌面端解锁后再修改")
        path = _check_dir(export, "导出目录")
        changed["export_dir"] = str(path)
    if migrate:
        path = _check_dir(migrate, "迁移目标目录")
        source = _dir_text(cfg.get("work_dir"))
        if source:
            try:
                source_path = Path(source).resolve()
                if path.resolve() == source_path \
                        or source_path in path.resolve().parents \
                        or path.resolve() in source_path.parents:
                    raise ValueError(
                        "迁移目标目录不能与工作目录互为父子目录（会递归迁移）")
            except OSError as exc:
                raise ValueError(f"迁移目标目录不可用：{exc}") from exc
        cfg["migrate_target_dir"] = str(path)
        changed["migrate_target_dir"] = str(path)
    if "work_dir" in changed or "migrate_target_dir" in changed:
        save_convert_config(cfg)
    if "export_dir" in changed:
        set_export_dir(changed["export_dir"])
    data = _raw_system_settings()
    data["changed"] = changed
    data["ok"] = True
    return _public_settings(data)


def save_system_theme(theme) -> dict:
    """保存外观主题：light / dark / auto（跟随系统）。"""
    value = str(theme or "").strip()
    if value not in _THEMES:
        raise ValueError("主题只支持 light / dark / auto")
    cfg = load_convert_config()
    if value == "auto":
        cfg["theme_follow_system"] = True
    else:
        cfg["theme_follow_system"] = False
        cfg["theme"] = value
    save_convert_config(cfg)
    data = _raw_system_settings()
    data["changed"] = {"theme": value}
    data["ok"] = True
    return _public_settings(data)

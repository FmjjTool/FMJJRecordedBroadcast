"""QQ 群资料分享链接生成用例（本机 SnowLuma OneBot HTTP）。

页面只调用本模块的用例：定位本机 SnowLuma 目录，调用平台适配器生成完整
群资料分享链接，再交给既有 ``qq_groups_service.save_link`` 读取分享页并保存
订阅；不向页面返回或显示链接内容。链接只在内存中传递，落盘仍由既有
``fan_groups_task`` 唯一负责。
"""

from __future__ import annotations

import re
from pathlib import Path

from platforms import fan_groups as fg
from platforms import snowluma_qq
from toolbox import config_manager
from toolbox import qq_groups_service as groups

_GROUP_NO = re.compile(r"^[0-9]{5,12}$")


def _looks_like_snowluma(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        config_dir = path / "config"
        if not config_dir.is_dir():
            return False
        return any(item.is_file() for item in config_dir.glob("onebot_*.json"))
    except OSError:
        return False


def _sibling_candidates() -> list[Path]:
    try:
        app_root = Path(config_manager.get_app_root()).resolve()
        parent = app_root.parent
        children = sorted(parent.iterdir(), key=lambda item: item.name.lower())
    except OSError:
        return []
    found: list[Path] = []
    for child in children:
        if child == app_root or not child.is_dir():
            continue
        if "snowluma" not in child.name.lower():
            continue
        if _looks_like_snowluma(child):
            found.append(child)
    exact = [path for path in found if path.name.lower() in ("snowluma-qqshare", "snowluma")]
    return exact + [path for path in found if path not in exact]


def snowluma_root() -> Path:
    """返回可用的 SnowLuma 目录；优先已保存设置，其次软件同级自动发现。"""
    try:
        configured = str(config_manager.load_convert_config().get("snowluma_dir") or "").strip()
    except Exception:
        configured = ""
    if configured:
        path = Path(configured).expanduser()
        try:
            path = path.resolve()
        except OSError:
            path = None
        if path is not None and _looks_like_snowluma(path):
            return path
        raise snowluma_qq.SnowLumaUnavailable(
            "配置的 SnowLuma 目录无效或缺少 OneBot 配置，请在「更多 → SnowLuma 目录…」重新选择")
    for candidate in _sibling_candidates():
        return candidate
    raise snowluma_qq.SnowLumaUnavailable(
        "未找到本机 SnowLuma（需要包含 config/onebot_*.json 的目录）。"
        "请将 SnowLuma-QQShare 放在软件同级目录，或在「更多 → SnowLuma 目录…」选择其目录")


def snowluma_start_dir() -> str:
    """目录选择框的起始位置：当前可用或待修正的 SnowLuma 目录。"""
    try:
        configured = str(config_manager.load_convert_config().get("snowluma_dir") or "").strip()
    except Exception:
        configured = ""
    if configured:
        return configured
    try:
        return str(snowluma_root())
    except snowluma_qq.SnowLumaError:
        return ""


def set_snowluma_dir(path: str) -> Path:
    """保存用户选择的 SnowLuma 目录（只保存路径，不保存令牌）。"""
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("请选择 SnowLuma-QQShare 目录")
    try:
        target = Path(raw).expanduser().resolve()
    except OSError:
        raise ValueError("所选 SnowLuma 目录无法访问") from None
    if not _looks_like_snowluma(target):
        raise ValueError("所选目录不是有效的 SnowLuma 目录（缺少 config/onebot_*.json）")
    config = config_manager.load_convert_config()
    config["snowluma_dir"] = str(target)
    config_manager.save_convert_config(config)
    saved = str(config_manager.load_convert_config().get("snowluma_dir") or "").strip()
    if saved != str(target):
        raise ValueError("SnowLuma 目录设置保存失败，请检查配置文件是否可写")
    return target


def normalize_group_no(value: str) -> str:
    text = str(value or "").strip()
    if not _GROUP_NO.fullmatch(text):
        raise ValueError("请输入 5–12 位 QQ 群号")
    return text


def generate_share_link(group_no: str, *, root: Path | str | None = None) -> str:
    """通过 SnowLuma 生成完整群资料分享链接；只返回校验后的链接给内部用例。"""
    number = normalize_group_no(group_no)
    base = Path(root) if root is not None else snowluma_root()
    link = snowluma_qq.get_group_share_link(number, root=base)
    normalized = fg.qq_share_url(link)
    if fg.extract_qq_group_no(normalized) != number:
        raise snowluma_qq.SnowLumaGroupError(
            "SnowLuma 返回的分享链接与所选群号不一致，已拒绝保存")
    return normalized


def subscribe_group(group_no: str) -> groups.QQGroupRow:
    """用 SnowLuma 生成所选群完整分享链接，读取分享页并保存订阅。"""
    number = normalize_group_no(group_no)
    link = generate_share_link(number)
    row = groups.save_link(link)
    if row.no != number:
        raise ValueError("分享链接群号与所选群不一致，未保存")
    return row


def subscribe_missing(progress=None, cancel=None) -> dict:
    """为所有还没有分享链接的群（含按群号订阅）依次生成并保存。"""
    from toolbox.fan_groups_batch import _safe_error

    rows = groups.catalog()
    pending = [row for row in rows if row.source != "share"]
    total = len(pending)
    results: list[groups.QQGroupRow] = []
    errors: list[tuple[str, str]] = []
    cancelled = False
    handled = 0
    if not total:
        return {"total": 0, "ok": 0, "errors": errors, "results": results,
                "cancelled": False, "remaining": 0}
    try:
        root = snowluma_root()
    except snowluma_qq.SnowLumaUnavailable as exc:
        errors.append(("SnowLuma", str(exc)))
        return {"total": total, "ok": 0, "errors": errors, "results": results,
                "cancelled": False, "remaining": total}
    for index, row in enumerate(pending, 1):
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        label = row.name or row.no
        if progress:
            progress(index, total, label)
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        try:
            number = normalize_group_no(row.no)
            link = snowluma_qq.get_group_share_link(number, root=root)
            normalized = fg.qq_share_url(link)
            if fg.extract_qq_group_no(normalized) != number:
                raise snowluma_qq.SnowLumaGroupError("分享链接群号不一致，已拒绝保存")
            saved = groups.save_link(normalized)
            if saved.no != number:
                raise ValueError("分享链接群号与所选群不一致，未保存")
            results.append(saved)
            handled += 1
        except snowluma_qq.SnowLumaError as exc:
            errors.append((label, str(exc)))
            if isinstance(exc, snowluma_qq.SnowLumaUnavailable):
                break
            handled += 1
        except Exception as exc:
            errors.append((label, _safe_error(exc)))
            handled += 1
    return {"total": total, "ok": len(results), "errors": errors, "results": results,
            "cancelled": cancelled, "remaining": max(0, total - handled)}

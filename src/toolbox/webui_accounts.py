"""WebUI 采集任务：账号清单、设置快照、批量解析与按勾选账号采集。

批量解析与采集复用 L4（`download_ops` / `accounts_manager` /
`account_collection.collect_accounts` / `collected_store`），与桌面端同一套
识别与落库规则；不 import Qt。
"""

from __future__ import annotations

import json
import threading
from urllib.parse import urlparse

from toolbox.config_manager import load_convert_config, save_convert_config
from toolbox.output_privacy import json_bytes, public_payload
from toolbox.platform_names import MEDIA_PLATFORM_NAMES
from toolbox.task_file_log import clean_message

_MAX_BATCH_LINES = 200


def _public_output(value):
    """Return only a bounded, safe final JSON representation."""
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:  # noqa: BLE001 - fixed failure text can also collide
        raise ValueError() from None


def _public_text(value, *fallbacks):
    """Check output scalars before truth tests or string conversion."""
    for value in (value, *fallbacks):
        if type(value) not in (str, int, float, bool, type(None)):
            raise ValueError() from None
        if value:
            break
    return str(_public_output(value))


def _message(value):
    value = clean_message(value)
    if type(value) is not str:
        raise ValueError() from None
    return _public_output(value)


def _manager():
    import accounts_manager
    return accounts_manager


def _is_account_url(url: str) -> bool:
    """账号主页链接判定（与桌面端 info_accounts 同一规则）。"""
    u = (url or "").strip().lower()
    if not u:
        return False
    if ("space.bilibili.com/" in u or "m.bilibili.com/space/" in u
            or "douyin.com/user/" in u or "iesdouyin.com/share/user/" in u
            or "xiaohongshu.com/user/profile/" in u
            or "kuaishou.com/profile/" in u):
        return True
    p = urlparse(u)
    host, path = p.netloc, p.path.strip("/")
    if "weibo" in host:
        if path.startswith("u/") or path.startswith("n/"):
            return True
        if path and "/" not in path and path.isdigit():
            return True
    return False


def overview() -> dict:
    manager = _manager()
    try:
        accounts = manager.load_accounts()
    except Exception:
        accounts = []
    try:
        groups = manager.get_groups() or {}
    except Exception:
        groups = {}
    from platforms.base import URLRecognizer

    rows = []
    by_platform: dict[str, int] = {}
    for account in accounts:
        platform = ""
        try:
            platform = URLRecognizer.recognize(account.url) or ""
        except Exception:
            platform = ""
        group_text = "、".join(
            (_public_text(gid) + " " + _public_text(groups.get(str(gid)), "")).strip()
            for gid in account.group_ids if _public_text(gid))
        rows.append({
            "name": account.name or account.url,
            "url": account.url,
            "platform": platform,
            "platform_name": MEDIA_PLATFORM_NAMES.get(platform,
                                                     platform or "未知"),
            "groups": group_text,
            "note": account.note or "",
            "kind": account.kind or "auto",
        })
        by_platform[platform or "unknown"] = by_platform.get(
            platform or "unknown", 0) + 1
    cfg = load_convert_config()
    settings = {
        "count": 10,
        "rate_count": 10,
        "rate_interval": 10,
        "incremental": bool(cfg.get("inc_db_checked", True)),
        "auto_download": bool(cfg.get("auto_dl_checked", False)),
        "date_start": _public_text(cfg.get("fetch_date_start"), ""),
        "date_end": _public_text(cfg.get("fetch_date_end"), ""),
    }
    return _public_output({
        "accounts": rows,
        "total": len(rows),
        "by_platform": [
            {"key": key, "name": MEDIA_PLATFORM_NAMES.get(key, key),
             "count": count}
            for key, count in sorted(by_platform.items())
        ],
        "settings": settings,
        "note": ("可勾选账号后「获取最新」，或在下方批量解析链接；"
                 "运行日志与结果只在本次任务内显示。"),
    })


# ==================== 批量解析 / 采集 ====================

def _lines(text) -> list[str]:
    rows = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        rows.append(line)
    if not rows:
        raise ValueError("请输入账号主页或作品链接（一行一个）")
    if len(rows) > _MAX_BATCH_LINES:
        raise ValueError(f"单次最多 {_MAX_BATCH_LINES} 行，请分批处理")
    return rows


def parse_batch(payload: dict, log=None, on_progress=None,
                is_cancelled=None) -> dict:
    """逐行处理：账号主页 → 添加账号；作品链接 / 分享文案 → 解析并入库。"""
    from toolbox import download_ops
    from toolbox.collected_store import insert_items

    lines = _lines(payload.get("text"))
    manager = _manager()
    existing = {account.url for account in manager.load_accounts()}
    logs = []
    counts = {"accounts": 0, "duplicate_accounts": 0, "posts": 0,
              "new_posts": 0, "failed": 0}
    cancelled = False
    for index, raw in enumerate(lines, 1):
        if is_cancelled and is_cancelled():
            cancelled = True
            break
        _progress(on_progress, index - 1, len(lines), f"处理第 {index} 行")
        line = f"[{index}/{len(lines)}]"
        url = download_ops.extract_share_url(raw)
        if _is_account_url(url):
            if url in existing:
                counts["duplicate_accounts"] += 1
                _log(log, logs, "", builder=lambda:
                     f"{line} 账号已存在，跳过：{_public_text(url)[:60]}")
                continue
            name = ""
            try:
                from platforms.account_names import fetch_display_name
                name, _err = fetch_display_name(url)
            except Exception:  # noqa: BLE001 - 取名失败不影响添加
                name = ""
            if manager.add_account(url, name=name):
                existing.add(url)
                counts["accounts"] += 1
                _log(log, logs, "", builder=lambda:
                     f"{line} 已添加账号：{_public_text(name, '') or _public_text(url)[:60]}")
            else:
                counts["duplicate_accounts"] += 1
                _log(log, logs, "", builder=lambda:
                     f"{line} 账号已存在，跳过：{_public_text(url)[:60]}")
            continue
        try:
            info = download_ops.parse_url_info(raw)
        except Exception as exc:  # noqa: BLE001
            counts["failed"] += 1
            _log(log, logs, "", builder=lambda:
                 f"{line} {_public_text(url)[:70]}（{exc}）")
            continue
        added = int(insert_items([info]) or 0)
        counts["posts"] += 1
        counts["new_posts"] += added
        _log(log, logs, "", builder=lambda:
             f"{line} "
             + ("已存入「已获取」" if added else "已存在，未重复入库")
             + f"：{info.summary()}")
    _progress(on_progress, len(lines), len(lines), "处理完成")
    return _public_output({
        "ok": not cancelled,
        "cancelled": cancelled,
        "total": len(lines),
        "counts": counts,
        "logs": logs[-200:],
        "summary": (f"共 {len(lines)} 行：新增账号 {counts['accounts']}，"
                    f"重复账号 {counts['duplicate_accounts']}，"
                    f"作品 {counts['posts']} 条（新入库 {counts['new_posts']}），"
                    f"失败 {counts['failed']}")
                  + ("（已取消）" if cancelled else ""),
    })


def ensure_collectable(payload: dict) -> list:
    """Validate a trusted collection request before submitting a job."""
    from toolbox.account_collection_runtime import prepare_collection
    return list(prepare_collection(payload).accounts)


def collect(payload: dict, log=None, on_progress=None,
            is_cancelled=None) -> dict:
    """Delegate collection scopes, budgets and persistence to the shared use case."""
    from toolbox.account_collection_runtime import collect as run
    return run(payload, log=log, on_progress=on_progress, is_cancelled=is_cancelled)


def save_settings(payload: dict) -> dict:
    """Save only validated collection settings, then verify owner read-back."""
    from toolbox.account_collection_runtime import save_settings as save
    return save(payload)


def _log(log, logs, text: str, *, builder=None) -> None:
    try:
        if builder is not None:
            text = builder()
        if type(text) is str and not text:
            return
        text = _message(text)
    except Exception:  # noqa: BLE001 - output failure must not repeat business work
        return
    logs.append(text)
    if log:
        log(text)


def _progress(on_progress, done, total, text, *, builder=None) -> None:
    if on_progress:
        try:
            if builder is not None:
                text = builder()
            if type(done) is not int or type(total) is not int:
                return
            output = _public_output({"done": done, "total": total,
                                     "text": _message(text)})
            values = output["done"], output["total"], output["text"]
        except Exception:  # noqa: BLE001 - unsafe progress is omitted
            return
        on_progress(*values)

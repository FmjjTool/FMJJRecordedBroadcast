"""首页看板统计与账号快照（只读，不依赖 Qt）。

load_dashboard_data() 汇总 increment.db / weibo_chaohua.db / tables.db /
tcdoc.db / asset_index.db，返回首页直接渲染的 DTO。页面不再写 SQL。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from toolbox.dashboard_catalog import export_subdir as get_export_subdir
from toolbox.platform_names import ALL_PLATFORM_NAMES

ACCOUNT_PLATFORM_LABELS = ALL_PLATFORM_NAMES


def tracked_accounts_snapshot():
    """读取网媒 + 音乐账号配置，生成抽屉/看板共用的账号快照。"""
    accounts = []
    sources = []
    try:
        from tracker.accounts import load_accounts as load_media
        sources.append(("tracker", "网媒", load_media))
    except Exception:
        pass
    try:
        from music_account.accounts import load_accounts as load_music
        sources.append(("music", "音乐", load_music))
    except Exception:
        pass
    for source, source_label, loader in sources:
        try:
            items = loader() or []
        except Exception:
            continue
        for item in items:
            name = str(item.get("name") or "").strip() or "未命名账号"
            platform = str(item.get("platform") or "")
            url = str(item.get("url") or "")
            accounts.append({
                "key": f"{source}|{platform}|{url or name}",
                "name": name,
                "platform": platform,
                "platform_label": ACCOUNT_PLATFORM_LABELS.get(platform, platform or "未知"),
                "source": source,
                "source_label": source_label,
                "url": url,
            })
    return accounts


def watched_account_keys():
    """已保存的观察账号 key 集合；None 表示尚未配置（默认全部观察）。"""
    try:
        from toolbox.config_manager import load_convert_config
        raw = load_convert_config().get("home_watch_accounts")
        if isinstance(raw, list):
            return {str(item) for item in raw}
    except Exception:
        pass
    return None


def load_account_history(account):
    """读取单个账号最新两次采集记录（最新在前）。"""
    if account["source"] == "tracker":
        from tracker.accounts import load_history
    else:
        from music_account.accounts import load_history
    return (load_history(account["name"]) or [])[:2]


def tcdoc_docs(*, check=None):
    """受管读取文档选择；配置名称优先，历史来源不绑定当前账户。"""
    from toolbox.tcdoc import legacy_history
    return legacy_history.read_docs(check=check)["documents"]


def load_tcdoc_history(doc_key, *, check=None):
    """受管读取未绑定账户的近五条指标及每日修订次数。"""
    from toolbox.tcdoc import legacy_history
    return legacy_history.read_history(doc_key, check=check)


def load_dashboard_data():
    """只读汇总工作台数据，保留旧 DTO 字段供既有卡片与抽屉使用。"""
    from toolbox.dashboard_catalog import load_snapshot
    return load_snapshot()

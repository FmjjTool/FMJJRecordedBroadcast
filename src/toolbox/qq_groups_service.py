"""QQ群人数订阅用例。

数据源：
- 免登录：QQ群资料分享页（qun.qq.com/universal-share），每个群需要各自的分享链接。
- 登录查询（推荐）：QQ群登录态下按群号走群搜索接口，任意群（不要求已加入）都能取到
  群名、当前人数与人数上限；qinfo 只作备用。

存储：
- 订阅名单复用 config/fan_groups_targets.json，记录 platform=qqgroup、
  input=<分享链接>、name=<群名>，由 toolbox.fan_groups_task 唯一读写。
- 人数历史写 SQLite：download/粉丝群/QQ群/qq_groups.db（toolbox.qq_groups_store），
  不再生成 快照_*.json / 最新.json；群头像仍存 download/粉丝群/QQ群/<群号>/头像/。

本模块只做用例编排；页面不得直接拼请求或写订阅文件。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from platforms import fan_groups as fg
from toolbox import fan_groups_task as task
from toolbox import qq_groups_store as store


@dataclass
class QQGroupRow:
    no: str
    name: str
    share_url: str = ""     # 订阅输入：分享链接或群号
    source: str = ""        # share=分享链接，login=登录按群号
    member_count: int | None = None
    fetched_at: str = ""
    status: str = ""
    avatar: str = ""
    avatar_path: str = ""
    change: int | None = None
    is_new: bool = False

    @property
    def member_text(self) -> str:
        return str(self.member_count) if self.member_count is not None else "-"

    @property
    def delta_text(self) -> str:
        if self.is_new:
            return "新"
        if self.change is None:
            return "-"
        if self.change > 0:
            return f"+{self.change}"
        return str(self.change)


def _qq_targets() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for item in task.load_targets():
        if str(item.get("platform") or "") != "qqgroup":
            continue
        try:
            group_no = fg.extract_qq_group_no(item.get("input", ""))
        except ValueError:
            continue
        out[group_no] = item
    return out


def _row_from_target(no: str, default_name: str, target: dict | None,
                     latest: dict | None = None) -> QQGroupRow:
    share_url = str((target or {}).get("input") or "").strip()
    source = ""
    if share_url:
        source = "share" if fg.is_qq_share_text(share_url) else "login"
    name = str((target or {}).get("name") or "").strip() or default_name or no
    latest = latest if latest is not None else store.latest_group(no)
    count = None
    fetched_at = ""
    avatar = ""
    avatar_path = ""
    if latest:
        name = str(latest.get("name") or name)
        count = latest.get("member_count")
        avatar = str(latest.get("avatar") or "")
        avatar_path = str(latest.get("avatar_path") or "")
        fetched_at = str(latest.get("fetched_at") or "")
    if not share_url:
        status = "未订阅（粘贴群号或分享链接）"
    elif count is None:
        status = "已按群号订阅，待刷新" if source == "login" else "已订阅，待刷新"
    else:
        status = f"已更新 {fetched_at}" if fetched_at else "已更新"
    if not avatar_path:
        # 库里没记路径（或刚迁移）：直接看群目录里有没有头像
        try:
            d = fg.avatar_dir("qqgroup", no, create=False)
            files = sorted(p for p in d.iterdir() if p.is_file()) if d.exists() else []
            avatar_path = str(files[0]) if files else ""
        except OSError:
            avatar_path = ""
    return QQGroupRow(no=no, name=name, share_url=share_url, source=source,
                      member_count=count if isinstance(count, int) else None,
                      fetched_at=fetched_at, status=status, avatar=avatar,
                      avatar_path=avatar_path)


def catalog() -> list[QQGroupRow]:
    """官方目录 + 已订阅群合并后的展示行；目录顺序固定，自定义群追加在后面。"""
    targets = _qq_targets()
    official = fg.qq_group_catalog()
    latest = store.latest_many(
        list(targets) + [str(item.get("no") or "") for item in official])
    rows: list[QQGroupRow] = []
    seen: set[str] = set()
    for item in official:
        no = str(item.get("no") or "")
        if not no or no in seen:
            continue
        rows.append(_row_from_target(no, str(item.get("name") or ""),
                                      targets.get(no), latest.get(no, {})))
        seen.add(no)
    for no, target in targets.items():
        if no in seen:
            continue
        rows.append(_row_from_target(no, "", target, latest.get(no, {})))
    return rows


def safe_catalog() -> list[QQGroupRow]:
    """Web readback for the batch owner, without a pathname SQLite connection."""
    with task.safe_target_session() as session:
        targets={fg.extract_qq_group_no(item['input']):item for item in session.items
                 if item['platform']=='qqgroup'}
    groups={}
    try:
        with store.safe_history_session() as (history,_):
            for no in set(targets)|{row['no'] for row in fg.qq_group_catalog()}:
                groups[no]=history.latest(no)
    except FileNotFoundError:
        pass
    official=fg.qq_group_catalog()
    order=[row['no'] for row in official]+[no for no in targets if no not in {row['no'] for row in official}]
    names={row['no']:row['name'] for row in official}
    rows=[]
    for no in order:
        target=targets.get(no,{})
        latest=groups.get(no) or {}
        value=target.get('input','')
        from toolbox.fan_groups_store import read_avatar
        avatar_available=bool(read_avatar('qqgroup',no,metadata_only=True))
        rows.append(QQGroupRow(no=no,name=str(latest.get('name') or target.get('name') or names.get(no) or no),
            share_url=value,source=('share' if fg.is_qq_share_text(value) else 'login') if value else '',
            member_count=latest.get('member_count'),fetched_at=str(latest.get('fetched_at') or ''),
            status='已订阅' if value else '未订阅',avatar_path='available' if avatar_available else ''))
    return rows


def safe_history(no,limit=200):
    try:
        with store.safe_history_session() as (history,_):return history.history(no,limit)
    except FileNotFoundError:
        return []


def safe_history_all(limit=200):
    """一次会话读取全部群各自最近的记录，供历史窗口概览使用。"""
    try:
        with store.safe_history_session() as (history, _):
            return history.all_history(limit)
    except FileNotFoundError:
        return []


def save_link(target_input: str, name: str = "") -> QQGroupRow:
    """读取分享页或登录态群资料并写入/更新订阅；立即保存一次快照。"""
    group = fg.fetch_qqgroup_any(target_input)
    fg.download_group_avatar(group)
    group_no = group.group_id
    title = (name or "").strip() or group.name or group_no
    target = _qq_targets().get(group_no)
    if target:
        task.update_target("qqgroup", str(target.get("input") or ""),
                           target_input, title)
    else:
        task.add_target("qqgroup", target_input, title)
    previous = store.latest_snapshot(group_no)
    changes = fg.diff_members([group], previous)
    store.record(group, source="share" if fg.is_qq_share_text(target_input) else "login")
    change = changes.get(group_no)
    return QQGroupRow(
        no=group_no,
        name=title,
        share_url=target_input,
        source="share" if fg.is_qq_share_text(target_input) else "login",
        member_count=group.member_count,
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        status="已更新",
        avatar=group.avatar,
        avatar_path=group.avatar_path,
        change=change if isinstance(change, int) else None,
        is_new=previous is None or change is None,
    )


def remove(group_no: str) -> bool:
    """取消订阅；快照文件保留，便于重新订阅后继续对比。"""
    target = _qq_targets().get(str(group_no or "").strip())
    if not target:
        return False
    return task.remove_target("qqgroup", str(target.get("input") or ""))


def refresh_all(progress=None, cancel=None) -> dict:
    """刷新全部已订阅群；单个失败不阻断其他群。

    登录态只读取一次；已有本地头像不再重复下载；成功结果一次批量入库。
    """
    targets = _qq_targets()
    total = len(targets)
    results: list[QQGroupRow] = []
    errors: list[tuple[str, str]] = []
    pending = []
    latest = store.latest_many(list(targets))
    cookie = fg.qqgroup_cookie()
    cancelled = False
    for index, (group_no, target) in enumerate(targets.items(), 1):
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        label = str(target.get("name") or "").strip() or group_no
        if progress:
            progress(index, total, label)
        try:
            _, groups = fg.fetch_groups("qqgroup", str(target.get("input") or ""),
                                         cookie=cookie)
            group = groups[0]
            previous = latest.get(group.group_id)
            previous_payload = None
            if previous is not None:
                previous_payload = {
                    "platform": "qqgroup", "platform_label": "QQ群",
                    "owner_id": group.group_id, "fetched_at": previous["fetched_at"],
                    "note": "", "groups": [previous],
                }
            changes = fg.diff_members([group], previous_payload)
            source = ("share" if fg.is_qq_share_text(
                str(target.get("input") or "")) else "login")
            cached_avatar = str((previous or {}).get("avatar_path") or "")
            if cached_avatar and Path(cached_avatar).is_file():
                group.avatar_path = cached_avatar
            elif group.avatar:
                fg.download_group_avatar(group)
            pending.append((group, source))
            change = changes.get(group.group_id)
            results.append(QQGroupRow(
                no=group.group_id,
                name=group.name or label,
                share_url=str(target.get("input") or ""),
                source=source,
                member_count=group.member_count,
                fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                status="已更新",
                avatar=group.avatar,
                avatar_path=group.avatar_path,
                change=change if isinstance(change, int) else None,
                is_new=previous is None or change is None,
            ))
        except Exception as exc:  # noqa: BLE001 - 单个群失败不影响其他群
            errors.append((label, str(exc)))
    if pending:
        try:
            store.record_many(pending)
        except Exception as exc:  # noqa: BLE001 - 入库失败按整体错误返回
            errors.append(("保存历史", str(exc)))
    return {"total": total, "ok": len(results), "errors": errors,
            "results": results, "cancelled": cancelled}


def subscribe_catalog_by_login(progress=None, cancel=None) -> dict:
    """登录态下按群号订阅官方目录中的群；已有分享链接的群不覆盖。"""
    targets = _qq_targets()
    catalog = fg.qq_group_catalog()
    results: list[QQGroupRow] = []
    errors: list[tuple[str, str]] = []
    cancelled = False
    for index, item in enumerate(catalog, 1):
        if cancel is not None and cancel.is_set():
            cancelled = True
            break
        no = str(item.get("no") or "").strip()
        name = str(item.get("name") or "").strip() or no
        if not no:
            continue
        existing = targets.get(no)
        if existing and fg.is_qq_share_text(str(existing.get("input") or "")):
            continue
        if progress:
            progress(index, len(catalog), name)
        try:
            group = fg.fetch_qqgroup_by_cookie(no)
            fg.download_group_avatar(group)
            title = group.name or name
            if existing:
                task.update_target("qqgroup", str(existing.get("input") or ""),
                                   no, title)
            else:
                task.add_target("qqgroup", no, title)
            previous = store.latest_snapshot(no)
            changes = fg.diff_members([group], previous)
            store.record(group, source="login")
            change = changes.get(no)
            results.append(QQGroupRow(
                no=no, name=title, share_url=no, source="login",
                member_count=group.member_count,
                fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                status="已更新", avatar=group.avatar,
                avatar_path=group.avatar_path,
                change=change if isinstance(change, int) else None,
                is_new=previous is None or change is None,
            ))
        except Exception as exc:  # noqa: BLE001 - 单个群失败不影响其他群
            errors.append((name, str(exc)))
    return {"total": len(catalog), "ok": len(results), "errors": errors,
            "results": results, "cancelled": cancelled}


def refresh_avatars(force: bool = True, progress=None) -> dict:
    """重下已订阅群的群头像到各自群目录（不动人数与快照历史）。"""
    targets = _qq_targets()
    total = len(targets)
    ok = 0
    errors: list[tuple[str, str]] = []
    for index, (group_no, target) in enumerate(targets.items(), 1):
        label = str(target.get("name") or "").strip() or group_no
        if progress:
            progress(index, total, label)
        url = f"https://p.qlogo.cn/gh/{group_no}/{group_no}/"
        group = fg.FanGroup(platform="qqgroup", group_id=group_no,
                            name=label, group_no=group_no, avatar=url)
        if fg.download_group_avatar(group, force=force):
            ok += 1
        else:
            errors.append((label, "头像下载失败"))
    return {"total": total, "ok": ok, "errors": errors}


def history(group_no: str, limit: int = 500) -> list[dict]:
    """某群的历史人数（最新在前），供弹窗查看。"""
    return store.history(group_no, limit=limit)


def db_file() -> Path:
    """人数历史库文件路径（download/粉丝群/QQ群/qq_groups.db）。"""
    return store.db_path(create=False)


def export_rows(rows: list[QQGroupRow], *, path: Path | None = None) -> Path:
    """把当前展示行导出为 Excel（复用粉丝群导出格式）。"""
    failure = "粉丝群导出内容格式或资源限制校验失败，请减少数量后重试"
    if type(rows) is not list or len(rows) > 5000:
        raise ValueError(failure)
    groups = []
    changes: dict[str, int | None] = {}
    for row in rows:
        if (type(row) is not QQGroupRow or type(row.is_new) is not bool
                or any(type(value) is not str or len(value) > 32767 for value in (
                    row.no, row.name, row.avatar, row.avatar_path, row.status))
                or (row.member_count is not None and (type(row.member_count) is not int
                    or row.member_count < 0 or row.member_count.bit_length() > 53))
                or (row.change is not None and (type(row.change) is not int
                    or row.change.bit_length() > 53))):
            raise ValueError(failure)
        groups.append(fg.FanGroup(
            platform="qqgroup",
            group_id=row.no,
            name=row.name,
            member_count=row.member_count,
            group_no=row.no,
            avatar=row.avatar,
            avatar_path="" if row.avatar_path == "available" else row.avatar_path,
            entry_limit=row.status,
        ))
        if row.is_new:
            changes[row.no] = None
        elif row.change is not None:
            changes[row.no] = row.change
    from toolbox.config_manager import export_category_path, get_export_dir_readonly
    if path is None:
        path = (export_category_path("fan_groups", get_export_dir_readonly()) /
                fg.PLATFORM_LABELS["qqgroup"] / "all" /
                f"QQ群人数_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    return fg.export_xlsx("qqgroup", "all", groups, changes, path=path, overwrite=False)


def export_dir() -> Path:
    return fg.group_dir("qqgroup", "all", create=False)

"""QQ群人数订阅用例。

数据源：
- 免登录：QQ群资料分享页（qun.qq.com/universal-share），每个群需要各自的分享链接。
- 登录查询：QQ群登录态下按群号走群搜索接口，任意群（不要求已加入）都能取到
  群名、当前人数与人数上限；qinfo 只作备用。

存储：
- 订阅名单复用 config/fan_groups_targets.json，记录 platform=qqgroup、
  input=<分享链接>、name=<群名>，由 toolbox.fan_groups_task 唯一读写。
- 人数历史写 SQLite：download/粉丝群/QQ群/qq_groups.db（toolbox.qq_groups_store），
  不再生成 快照_*.json / 最新.json；群头像仍存 download/粉丝群/QQ群/<群号>/头像/。

本模块只做用例编排；页面不得直接拼请求或写订阅文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
from pathlib import Path
import re

from platforms import fan_groups as fg
from toolbox import fan_groups_control as control
from toolbox import fan_groups_task as task
from toolbox import qq_groups_store as store


@dataclass
class QQGroupRow:
    no: str
    name: str
    share_url: str = field(default="", repr=False)  # 订阅输入不进日志
    source: str = ""        # share=分享链接，login=登录按群号
    member_count: int | None = None
    fetched_at: str = ""
    status: str = ""
    avatar: str = ""
    avatar_path: str = ""
    change: int | None = None
    is_new: bool = False
    member_limit: int | None = None

    @property
    def revision(self) -> str:
        return _revision(self.share_url)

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


def _revision(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest() if value else ''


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
                      member_limit=(latest or {}).get('member_limit'),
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
            member_count=latest.get('member_count'), member_limit=latest.get('member_limit'),
            fetched_at=str(latest.get('fetched_at') or ''),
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


class QQProfileError(ValueError):
    """只含可直接显示的固定提示，不携带链接、路径或远端响应。"""


def _ensure_enabled(no: str) -> None:
    try:
        enabled = control.group_enabled("qqgroup", "", no)
    except ValueError as exc:
        raise QQProfileError(str(exc)) from None
    if not enabled:
        raise QQProfileError("该群已停用，请先在粉丝群主管理页启用后再操作")


def _profile_target(no):
    if type(no) is not str or not re.fullmatch(r'[0-9]{5,12}', no):
        raise QQProfileError('请选择一个有效的 QQ 群')
    with task.safe_target_session() as session:
        matches = [row for row in session.items if row['platform'] == 'qqgroup'
                   and fg.extract_qq_group_no(row['input']) == no]
        if len(matches) > 1:
            raise QQProfileError('同一群号有多条订阅，请先核对名单')
        default = next((item['name'] for item in fg.qq_group_catalog() if item['no'] == no), '')
        if not matches and not default:
            raise QQProfileError('该群已不在列表中，请重新加载')
        target = matches[0] if matches else {}
        return target.get('input', ''), target.get('name') or default or no, session.binding


def _checked_source(no, value):
    if (type(value) is not str or not 0 < len(value) <= 8192
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise QQProfileError('请输入一条完整的群资料分享链接或当前群号')
    value = value.strip()
    if value == no:
        return value
    if value.isdecimal():
        raise QQProfileError('群号与所选群不一致，请核对后重试')
    try:
        link = fg.qq_share_url(value)
    except ValueError:
        raise QQProfileError('请粘贴 QQ 群的完整资料分享链接，或输入当前群号') from None
    if fg.extract_qq_group_no(link) != no:
        raise QQProfileError('分享链接与所选群号不一致，请核对后重试')
    return link


def _fetch_profile(no, value, cancel):
    from toolbox import fan_groups_http as net
    from toolbox.fan_groups_store import safe_groups
    from toolbox.output_privacy import public_payload
    from .fan_groups_batch import _safe_error

    value = _checked_source(no, value)
    try:
        with net.scope(cancel) as budget:
            budget.check()
            group = fg.fetch_qqgroup_any(value)
            budget.check()
            safe_groups('qqgroup', no, [group])
            if (group.group_id != no or group.group_no != no or group.member_count is None
                    or not group.name.strip()):
                raise ValueError
            created = group.raw.get('created')
            return public_payload(dict(
                no=no, name=group.name, members=group.member_count, limit=group.member_limit,
                tags=group.tags, notice=group.notice, source='login' if value == no else 'share',
                created=datetime.fromtimestamp(created).strftime('%Y-%m-%d') if created else '',
                updated=datetime.now().strftime('%Y-%m-%d %H:%M:%S'), revision=_revision(value)))
    except Exception as exc:
        if cancel and cancel():
            raise ValueError('已取消') from None
        if value != no:
            raise QQProfileError('未能核对该群的公开人数，请检查分享链接是否有效') from None
        raise QQProfileError(_safe_error(exc)) from None


def group_profile(no: str, *, refresh=False, cancel=None) -> dict:
    """读取已有资料；用户主动刷新时只查该群，绝不订阅或改写快照。"""
    from toolbox.output_privacy import public_payload
    from toolbox.fan_groups_store import history_group, history_time

    value, name, binding = _profile_target(no)
    if type(refresh) is not bool:
        raise ValueError('群资料查询选项无效')
    if refresh and not value:
        raise QQProfileError('该群未订阅，只能查看已有资料')
    if value:
        value = _checked_source(no, value)
    history = safe_history(no, limit=200)
    latest = history_group(history[0], 'qqgroup') if history else {}
    data = dict(no=no, name=latest.get('name') or name, members=latest.get('member_count'),
                limit=latest.get('member_limit'), tags='', notice='', created='',
                source=('login' if value == no else 'share') if value else '',
                updated=history_time(history[0]['fetched_at']) if history else '',
                revision=_revision(value))
    if refresh:
        _ensure_enabled(no)
        data = _fetch_profile(no, value, cancel)
        if _profile_target(no)[2] != binding:
            raise QQProfileError('订阅名单已变化，请重新加载列表后再查询')
    if data['limit'] is None:
        previous = next((row for row in history if row.get('member_limit') is not None), None)
        if previous:
            data['last_limit'] = history_group(previous, 'qqgroup')['member_limit']
            data['limit_at'] = history_time(previous['fetched_at'])
    return public_payload(data)


def edit_source(no: str, value: str, *, revision: str, confirmed: bool, cancel=None) -> dict:
    """Replace one existing source without recording a refresh or changing the catalog."""
    if confirmed is not True or type(revision) is not str or not re.fullmatch('[a-f0-9]{64}', revision):
        raise QQProfileError('请先选中已有订阅并确认更换来源')
    current, _, binding = _profile_target(no)
    if not current or _revision(current) != revision:
        raise QQProfileError('该订阅已变化，请重新加载列表后再编辑')
    value = _checked_source(no, value)
    if current == value:
        raise QQProfileError('订阅来源没有变化，请输入新链接或当前群号')
    _ensure_enabled(no)
    profile = _fetch_profile(no, value, cancel)
    with task.safe_target_session(write=True) as session:
        if session.binding != binding:
            raise QQProfileError('订阅名单已变化，请重新加载列表后再编辑')
        if cancel and cancel():
            raise ValueError('已取消')
        session.replace_qq_sources({no: value}, {no: current})
    return profile


def save_link(target_input: str, name: str = "") -> QQGroupRow:
    """复用受控订阅用例；读取成功后才更新来源，分享查询不依赖登录。"""
    from toolbox import fan_groups_batch as batch

    if (type(target_input) is not str or not 0 < len(target_input) <= 8192
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in target_input)):
        raise ValueError("请粘贴单条完整群资料分享链接或群号")
    target_input = target_input.strip()
    source = "share" if fg.is_qq_share_text(target_input) else "login"
    if source == "share":
        target_input = fg.qq_share_url(target_input)
    try:
        group_no = fg.extract_qq_group_no(target_input)
    except ValueError:
        group_no = ""
    if group_no and not control.group_enabled("qqgroup", "", group_no):
        raise ValueError("该群已停用，请先在粉丝群主管理页启用后再订阅")
    plan = batch.preview({"mode": "custom", "text": target_input}, name=name)
    if plan["total"] != 1:
        raise ValueError("单条订阅只接受一个群号或完整群资料分享链接")
    result = batch.execute({"plan_id": plan["plan_id"], "confirmed": True})
    if result["ok"] != 1 or result["partial"]:
        error = next((row.get("error") for row in result["receipts"]
                      if row.get("error")), "群资料读取或订阅保存未完成，请刷新后核对")
        raise ValueError(error)
    row = result["results"][0]
    return QQGroupRow(
        no=row["no"],
        name=row["name"],
        share_url=target_input,
        source=source,
        member_count=row["members"],
        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        status="已更新",
        change=row["delta"],
        is_new=row["delta"] is None,
    )


def remove(group_no: str) -> bool:
    """取消订阅；快照文件保留，便于重新订阅后继续对比。"""
    target = _qq_targets().get(str(group_no or "").strip())
    if not target:
        return False
    return task.remove_target("qqgroup", str(target.get("input") or ""))


def refresh_one(no: str) -> QQGroupRow:
    """Use the current subscription without putting its link back into the input box."""
    if type(no) is not str or not re.fullmatch(r'[0-9]{5,12}', no):
        raise ValueError('请先选择已订阅的群')
    result = refresh_all(only_no=no)
    if result['errors']:
        raise ValueError(result['errors'][0][1])
    if not result['results']:
        raise ValueError('该群已取消订阅，请重新加载列表')
    return result['results'][0]


def refresh_all(progress=None, cancel=None, *, only_no=None) -> dict:
    """按固定订阅名单刷新；分享页不读取登录态，逐条安全保存成功结果。"""
    from toolbox import fan_groups_http as net
    from toolbox.fan_groups_store import read_avatar, safe_groups

    results: list[QQGroupRow] = []
    errors: list[tuple[str, str]] = []
    cancelled = False
    skipped = 0
    with net.scope(cancel.is_set if cancel is not None else None) as budget:
        with task.safe_target_session() as session:
            targets = {fg.extract_qq_group_no(row["input"]): row
                       for row in session.items if row["platform"] == "qqgroup"}
            disabled = control.disabled_group_ids("qqgroup", "")
            if only_no is not None:
                if only_no in disabled:
                    raise ValueError("该群已停用，请先在粉丝群主管理页启用后再刷新")
                targets = {no: item for no, item in targets.items() if no == only_no}
            if only_no is None and disabled:
                kept = {}
                for no, item in targets.items():
                    if no in disabled:
                        skipped += 1
                    else:
                        kept[no] = item
                targets = kept
            total = len(targets)
            for index, (group_no, target) in enumerate(targets.items(), 1):
                try:
                    budget.check()
                except net.FanGroupCancelled:
                    cancelled = True
                    break
                except net.FanGroupHTTPError as exc:
                    errors.append(("刷新", str(exc)))
                    break
                label = str(target.get("name") or "").strip() or group_no
                if progress:
                    progress(index, total, label)
                try:
                    value = target["input"]
                    _, groups = fg.fetch_groups("qqgroup", value)
                    safe_groups("qqgroup", group_no, groups)
                    group = groups[0]
                    if group.group_id != group_no:
                        raise ValueError("群资料编号不一致")
                    source = "share" if fg.is_qq_share_text(value) else "login"
                    if read_avatar("qqgroup", group_no, metadata_only=True):
                        group.avatar_path = "available"
                    elif group.avatar:
                        fg.download_group_avatar(group)
                    with store.safe_history_session(
                            write=True, check=budget.check, reserve=net.reserve_output) as (history, _):
                        previous = history.latest(group_no)
                        history.record(group, source)
                    old_count = (previous or {}).get("member_count")
                    change = (group.member_count - old_count
                              if type(group.member_count) is int and type(old_count) is int else None)
                    results.append(QQGroupRow(
                        no=group_no, name=group.name or label, share_url=value, source=source,
                        member_count=group.member_count, member_limit=group.member_limit,
                        fetched_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        status="已更新", avatar=group.avatar, avatar_path=group.avatar_path,
                        change=change, is_new=change is None,
                    ))
                except net.FanGroupCancelled:
                    cancelled = True
                    break
                except Exception as exc:  # 单个群失败不影响其他群；不透传路径或链接。
                    from toolbox.fan_groups_batch import _safe_error
                    errors.append((label, _safe_error(exc)))
                    if hasattr(exc, "receipt"):
                        errors[-1] = (label, "历史保存结果未能核对，请保留恢复备份并刷新检查")
                        break
    return {"total": total, "ok": len(results), "errors": errors,
            "results": results, "cancelled": cancelled, "skipped": skipped}


def subscribe_catalog_by_login(progress=None, cancel=None) -> dict:
    """登录态下按群号订阅官方目录中的群；已有分享链接或已停用的群跳过。"""
    targets = _qq_targets()
    disabled = control.disabled_group_ids("qqgroup", "")
    catalog = fg.qq_group_catalog()
    results: list[QQGroupRow] = []
    errors: list[tuple[str, str]] = []
    cancelled = False
    skipped = 0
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
        if no in disabled:
            skipped += 1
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
            "results": results, "cancelled": cancelled, "skipped": skipped}


def refresh_avatars(force: bool = True, progress=None) -> dict:
    """重下已订阅且启用群的群头像到各自群目录（不动人数与快照历史）。"""
    targets = _qq_targets()
    disabled = control.disabled_group_ids("qqgroup", "")
    skipped = sum(1 for group_no in targets if group_no in disabled)
    active = {no: target for no, target in targets.items() if no not in disabled}
    total = len(active)
    ok = 0
    errors: list[tuple[str, str]] = []
    for index, (group_no, target) in enumerate(active.items(), 1):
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
    return {"total": total, "ok": ok, "errors": errors, "skipped": skipped}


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

"""WebUI 粉丝群用例（L3，Qt-free）。

复用 QQ 群服务读取目录 / 历史、刷新与取消订阅；订阅与历史仍由既有 owner 写入。
"""

from __future__ import annotations

import json
import math
import re

from toolbox.output_privacy import clean_text, json_bytes, public_payload as _public


_QQ_ROW_CONTROLS = {
    "no": (str,), "members": (int, type(None)), "delta": (int, type(None)),
    "status": (str,), "has_avatar": (bool,), "subscribed": (bool,),
}
_BATCH_CONTROLS = {
    "total": (int,), "ok": (int,), "failed": (int,), "skipped": (int,),
    "unprocessed": (int,), "cancelled": (bool,), "partial": (bool,),
    "receipts": [{"index": (int,), "no": (str,), "name": (str,),
                  "state": (str,), "history_saved": (bool,),
                  "subscribed": (bool,), "verified": (bool,), "recovery": [(str,)]}],
    "results": [{"no": (str,), "name": (str,), "members": (int, type(None)),
                 "delta": (int, type(None)), "subscribed": (bool,)}],
}
_PLAN_CONTROLS = {
    "plan_id": (str,), "expires_in": (int,), "total": (int,),
    "items": [{"index": (int,), "no": (str,), "source": (str,), "action": (str,)}],
}


def _output_controls(value, schema):
    """Snapshot only materialized JSON controls; never invoke model protocols."""
    nodes = 0
    def project(item, rule):
        nonlocal nodes
        nodes += 1
        if nodes > 100000:
            raise ValueError
        if type(rule) is dict:
            if type(item) is not dict:
                raise ValueError
            return {key: project(item[key], child) for key, child in rule.items()}
        if type(rule) is list:
            if type(item) is not list or len(item) > 100000 - nodes:
                raise ValueError
            return [project(child, rule[0]) for child in item]
        kind = type(item)
        if kind not in rule or kind is float and not math.isfinite(item):
            raise ValueError
        return (kind.__name__, item.hex() if kind is float else item)
    return project(value, schema)


def _output_success(value, controls=None):
    try:
        expected = _output_controls(value, controls) if controls is not None else None
        cleaned = _public(value)
        result = json.loads(json_bytes(cleaned))
        if type(result) is not dict or result != cleaned:
            raise ValueError
        if controls is not None and _output_controls(result, controls) != expected:
            raise ValueError
        return result
    except Exception:
        raise ValueError() from None


def _output_batch_check(value):
    try:
        _output_controls(value, _BATCH_CONTROLS)
        for receipt in value["receipts"]:
            if (not re.fullmatch(r"[0-9]{5,12}", receipt["no"])
                    or receipt["state"] not in (
                        "completed", "skipped", "failed", "partial", "uncertain",
                        "cancelled", "unprocessed")):
                raise ValueError
        for row in value["results"]:
            if not re.fullmatch(r"[0-9]{5,12}", row["no"]):
                raise ValueError
    except Exception:
        raise ValueError() from None


def _output_batch(value, single=False):
    _output_batch_check(value)
    controls = _BATCH_CONTROLS
    if single:
        if value["results"]:
            controls = dict(controls, group_no=(str,), name=(str,), members=(int, type(None)))
    return _output_success(value, controls)


def _output_text(value):
    cleaned = clean_text(value)
    if (type(cleaned) is not str or len(cleaned.encode("utf-8")) > 16 * 1024
            or json.loads(json_bytes(cleaned)) != cleaned):
        raise ValueError
    return cleaned


class _OutputCallback:
    """Keep the owner's original truth test and external consumer exception path."""
    def __init__(self, consumer, progress):
        self.consumer, self.progress = consumer, progress

    def __bool__(self):
        return bool(self.consumer)

    def __call__(self, *values):
        try:
            if self.progress:
                fraction, message = values
                if (type(fraction) not in (int, float)
                        or type(fraction) is float and not math.isfinite(fraction)):
                    return
                text = _output_text(message)
                output = _output_success({"fraction": fraction, "message": text},
                    {"fraction": (int, float), "message": (str,)})
                arguments = (output["fraction"], output["message"])
            else:
                message, = values
                text = _output_text(message)
                output = _output_success({"message": text}, {"message": (str,)})
                arguments = (output["message"],)
        except Exception:
            return
        self.consumer(*arguments)


def _output_callback(consumer, progress=False):
    return consumer if consumer is None else _OutputCallback(consumer, progress)


def _service():
    from toolbox import qq_groups_service
    return qq_groups_service


def _qq_public_row(row) -> dict:
    """只输出展示字段，分享输入与本地头像路径不离开服务端。"""
    return _output_success({
        "no": row.no,
        "name": row.name,
        "members": row.member_count,
        "change": row.delta_text,
        "delta": getattr(row, "change", None),
        "status": row.status,
        "source": {"share": "分享链接", "login": "群号"}.get(row.source, "-"),
        "updated": row.fetched_at,
        "has_avatar": bool(row.avatar_path),
        "subscribed": bool(row.share_url),
    }, _QQ_ROW_CONTROLS)


def overview() -> dict:
    groups = [_qq_public_row(row) for row in _service().safe_catalog()]
    return _output_success({"groups": groups, "total": len(groups),
            "subscribed_count": sum(row["subscribed"] for row in groups),
            "note": "QQ群支持查询订阅、刷新、取消订阅、人数历史、导出与头像下载；取消订阅保留历史和头像。"},
            {"groups": [_QQ_ROW_CONTROLS], "total": (int,), "subscribed_count": (int,)})


def _qq_refresh_error(message: str) -> str:
    """平台异常可能含链接、路径或登录信息，只返回固定类别提示。"""
    text = str(message or "")
    if re.search(r"登录|认证|票据|cookie|token|credential|authorization", text, re.I):
        return "需要登录或登录状态已失效"
    if re.search(r"超时|timeout|timed out", text, re.I):
        return "请求超时，请稍后重试"
    status = re.search(r"\bHTTP\s*(\d{3})\b", text, re.I)
    if status:
        return f"读取群资料失败（HTTP {status.group(1)}）"
    return "刷新失败，请稍后重试"


def qq_refresh(payload: dict | None = None, on_log=None, is_cancelled=None,
               on_progress=None) -> dict:
    """刷新全部 QQ 群订阅；取消时保留已完成的历史记录和部分结果。"""
    if payload is not None and (type(payload) is not dict or payload):
        raise ValueError("刷新请求含未知参数")
    from toolbox.fan_groups_task import safe_target_session
    from toolbox import fan_groups_batch as batch
    with safe_target_session() as session:
        values=[row['input'] for row in session.items if row['platform']=='qqgroup']
    if not values:
        raise ValueError("还没有已订阅的QQ群，请先查询并订阅")
    plan=batch.preview({'mode':'custom','text':'\n'.join(values)})
    result=batch.execute({'plan_id':plan['plan_id'],'confirmed':True},
        _output_callback(on_log),is_cancelled,_output_callback(on_progress,True))
    _output_batch_check(result)
    result['errors']=[{'name':row['name'] or row['no'],'error':row.get('error','未完成')}
                      for row in result['receipts'] if row['state'] in {'failed','partial','uncertain'}]
    return _output_batch(result)


def qq_remove(payload: dict) -> dict:
    """仅取消订阅，不删除人数历史、头像或任何平台资料。"""
    if type(payload) is not dict or set(payload) != {"no", "confirmed"} or payload.get("confirmed") is not True:
        raise ValueError("取消订阅需要确认")
    group_no = payload.get("no")
    if type(group_no) is not str:
        raise ValueError("请输入有效的QQ群号")
    group_no = group_no.strip()
    if not re.fullmatch(r"[0-9]{5,12}", group_no):
        raise ValueError("请输入有效的QQ群号")
    try:
        from toolbox.fan_groups_task import safe_target_session
        with safe_target_session(write=True) as session:
            removed = session.remove_qq(group_no) is not None
    except Exception as exc:  # noqa: BLE001 - 不透传存储路径等内部信息
        raise ValueError("取消订阅失败，请稍后重试") from exc
    summary = "已取消订阅，人数历史与头像已保留" if removed else "该群未订阅，人数历史与头像已保留"
    return _output_success({"removed": removed, "group_no": group_no, "summary": summary},
                           {"removed": (bool,), "group_no": (str,)})


def history(group_no: str, limit: int = 200) -> dict:
    if (type(group_no) is not str or not re.fullmatch(r"[0-9]{5,12}",group_no)
            or type(limit) is not int or not 1 <= limit <= 500):
        raise ValueError("群号或历史数量无效")
    rows = []
    for row in _service().safe_history(group_no, limit=limit):
        rows.append({
            "time": row.get("fetched_at") or row.get("recorded_ts") or "",
            "members": row.get("member_count"),
            "name": row.get("name") or "",
        })
    return _output_success({"group_no": group_no, "rows": rows, "total": len(rows)},
        {"group_no": (str,), "total": (int,), "rows": [{"members": (int, type(None))}]})


class AvatarData:
    """Frozen presentation asset; no live path escapes the native read session."""
    suffix = ".jpg"
    def __init__(self,data): self.data=data
    def read_bytes(self): return self.data


def avatar_file(group_no: str):
    if type(group_no) is not str or not re.fullmatch(r"[0-9]{5,12}",group_no):
        raise ValueError("群号格式无效")
    from toolbox.fan_groups_store import read_avatar
    from platforms.fan_groups import normalize_avatar
    data=read_avatar('qqgroup',group_no)
    return AvatarData(normalize_avatar(data)) if data is not None else None


def query(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """按平台查询粉丝群（抖音 / 微博 / B站），保存快照并加入定时快照名单。"""
    from platforms import fan_groups as fg
    from toolbox import fan_groups_http as net, fan_groups_store as files
    from toolbox import fan_groups_task as target_owner, fan_groups_results

    if type(payload) is not dict or set(payload) != {"platform", "text"}:
        raise ValueError("粉丝群查询格式无效或含未知参数")
    platform = payload.get("platform")
    if platform not in ("douyin", "weibo", "bilibili"):
        raise ValueError("平台只支持抖音 / 微博 / B站")
    text = payload.get("text")
    if type(text) is not str or not 0 < len(text) <= 8192 or any(ord(ch) < 32 for ch in text):
        raise ValueError("请粘贴主页链接或输入 UID")
    text = text.strip()
    owner_id = fg.extract_owner_id(platform, text)
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,256}", owner_id):
        raise ValueError("账号编号格式无效")
    if is_cancelled and is_cancelled():
        raise ValueError("任务已取消")

    log = _output_callback(on_log)
    def say(message) -> None:
        if on_log:
            log("正在读取粉丝群资料")

    with net.scope(is_cancelled) as budget, files.configuration_scope():
        try:
            owner_id, groups = fg.fetch_groups(platform, text, progress=say)
            files.safe_groups(platform, owner_id, groups)
            budget.check()
        except Exception as exc:
            raise ValueError(_qq_refresh_error(str(exc))) from None
        try:
            previous = fg.load_latest(platform, owner_id)
            changes = fg.diff_members(groups, previous)
        except Exception:
            raise ValueError("历史快照未能安全读取，请核对后重试；未覆盖原文件") from None
        try:
            avatar_ok, avatar_total = fg.download_avatars(platform, owner_id, groups, progress=say)
        except net.FanGroupCancelled:
            raise ValueError("任务已取消，已完成头像保留，未保存快照") from None
        except Exception:
            avatar_ok, avatar_total = 0, 0
        budget.check()
        try:
            fg.save_snapshot(platform, owner_id, groups)
        except Exception:
            raise ValueError("快照保存未完成，已存在的快照或恢复备份保留，请刷新后核对") from None
        subscribed, sub_message = False, ""
        try:
            budget.check()
            with target_owner.safe_target_session(write=True) as session:
                session.upsert_profile(platform, fg.profile_url(platform, owner_id))
            subscribed = True
        except Exception:
            sub_message = "快照已保存，定时快照订阅未完成，请稍后核对"
        result_id = fan_groups_results.freeze(platform, owner_id, groups, changes)
    rows = []
    for group in groups:
        rows.append({
            "group_id": group.group_id,
            "name": group.name,
            "group_no": group.group_no,
            "members": group.member_count,
            "member_text": group.member_text,
            "change": changes.get(group.group_id),
            "tags": group.tags or "",
            "notice": group.notice or "",
            "url": fan_groups_results._https(group.url or ""),
            "avatar": bool(group.avatar_path),
        })
    label = fg.PLATFORM_LABELS.get(platform, platform)
    previous_at = str((previous or {}).get("fetched_at") or "")
    return _output_success({
        "platform": platform,
        "platform_label": label,
        "owner_id": owner_id,
        "groups": rows,
        "total": len(rows),
        "changes": len(changes),
        "avatars": {"ok": int(avatar_ok), "total": int(avatar_total)},
        "result_id": result_id,
        "result_expires_in": fan_groups_results.TTL,
        "previous_at": previous_at,
        "subscribed": bool(subscribed),
        "subscribe_note": str(sub_message or "")[:200],
        "summary": (f"{label} {owner_id}：查到 {len(rows)} 个群"
                    + (f"，头像 {avatar_ok}/{avatar_total}" if avatar_total else "")
                    + (f"，人数变化 {len(changes)} 个" if previous_at else "")
                    + ("，已加入定时快照" if subscribed else "")),
        "note": "快照已保存到粉丝群导出目录；查询不会修改群资料。",
    }, {"platform": (str,), "owner_id": (str,), "total": (int,), "changes": (int,),
        "result_id": (str,), "result_expires_in": (int,), "subscribed": (bool,),
        "avatars": {"ok": (int,), "total": (int,)},
        "groups": [{"group_id": (str,), "group_no": (str,),
                    "members": (int, type(None)), "change": (int, type(None)), "avatar": (bool,)}]})


def qq_batch_preview(payload):
    from toolbox.fan_groups_batch import preview
    return _output_success(preview(payload), _PLAN_CONTROLS)


def qq_batch(payload, on_log=None, is_cancelled=None, on_progress=None):
    from toolbox.fan_groups_batch import execute
    return _output_batch(execute(payload,_output_callback(on_log),is_cancelled,
                                 _output_callback(on_progress,True)))


def export_result(payload):
    from toolbox.fan_groups_results import export
    return export(payload)


def qq_export() -> dict:
    """把当前 QQ 群列表导出为 Excel（与桌面同一份格式），供网页直接下载。"""
    import secrets
    from toolbox import fan_groups_store as files
    service = _service()
    with files.configuration_scope():
        rows = service.safe_catalog()
        if not rows:
            raise ValueError("还没有群可导出")
        with files.session('qqgroup','all',write=True) as (owner,_):
            name='QQ群人数_'+secrets.token_hex(12)+'.xlsx'
            service.export_rows(rows,path=owner.path/name)
            data=owner.read(name,32*1024**2)
    return {"data": data, "filename": name}


def qq_avatars(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """下载 / 刷新已订阅群头像；已有文件默认复用。"""
    if (type(payload) is not dict or set(payload)-{'force'}
            or type(payload.get('force',False)) is not bool):
        raise ValueError("头像请求格式无效")
    from toolbox.fan_groups_task import safe_target_session
    from toolbox import fan_groups_http as net
    from platforms import fan_groups as fg
    log = _output_callback(on_log or (lambda _msg: None))
    force = payload.get("force",False)
    log("重新下载全部群头像" if force else "补齐缺失的群头像")

    with safe_target_session() as session:
        numbers=[fg.extract_qq_group_no(row['input']) for row in session.items if row['platform']=='qqgroup']
    if len(numbers)>100:
        raise ValueError("头像批次最多支持100个群")
    ok,errors,cancelled=0,[],False
    total=len(numbers)
    with net.scope(is_cancelled):
        for index,no in enumerate(numbers,1):
            try:net.check()
            except net.FanGroupCancelled:cancelled=True;break
            log(f"下载群头像 {index}/{total}")
            group=fg.FanGroup(platform='qqgroup',group_id=no,group_no=no,name=no,
                              avatar=f'https://p.qlogo.cn/gh/{no}/{no}/')
            try:done=fg.download_group_avatar(group,force=force)
            except net.FanGroupCancelled:cancelled=True;break
            if done:ok+=1
            else:errors.append((no,'头像下载未完成'))
    summary = f"已下载 {ok}/{total} 个群头像"
    if errors:
        summary += f"，失败 {len(errors)} 个"
    return _output_success({"ok": ok, "total": total,
            "errors": [{"name": name, "error": message}
                       for name, message in errors][:20],
            "summary": summary,"cancelled":cancelled,"unprocessed":total-ok-len(errors)},
        {"ok": (int,), "total": (int,), "cancelled": (bool,), "unprocessed": (int,)})


def qq_query(payload: dict, on_log=None, is_cancelled=None) -> dict:
    """粘贴群号或分享链接：读取群资料、保存快照并订阅（分享链接免登录）。"""
    if (type(payload) is not dict or set(payload)-{'text','name'}
            or type(payload.get('text')) is not str or type(payload.get('name','')) is not str
            or len(payload.get('name',''))>300):
        raise ValueError("群资料查询格式无效")
    text=payload['text'].strip()
    if not text or '\n' in text or '\r' in text:
        raise ValueError("请粘贴群号或群资料分享链接")
    from toolbox import fan_groups_batch as batch
    plan=batch.preview({'mode':'custom','text':text},name=payload.get('name',''))
    result=batch.execute({'plan_id':plan['plan_id'],'confirmed':True},_output_callback(on_log),is_cancelled)
    _output_batch_check(result)
    if result['results']:
        row=result['results'][0]
        result.update(group_no=row['no'],name=row['name'],members=row['members'])
    return _output_batch(result,single=True)

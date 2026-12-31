"""粉丝群 / QQ群人数快照 · Windows 计划任务（每天 / 按间隔）。

- 任务名：FengMingFanGroupsMonitor
- 命令：pythonw main.py --fan-groups-snapshot（打包后 FengMingToolbox.exe --fan-groups-snapshot）
- 订阅名单：粉丝群账号与 QQ 群共用 config/fan_groups_targets.json，
  每行 {platform, input, name?}；QQ 群记录 platform=qqgroup、input=<分享链接>。
- 抓取平台：任务设置 config/fan_groups_platforms（多选，缺省四个平台全选）；
  群级启停：config/fan_groups_group_state.json（toolbox.fan_groups_control 唯一读写）。
- 定时任务逐个重新查询并保存快照（人数变化以上次快照对比）；停用群按平台规则跳过，
  抖音/微博/B站停用群不写入新数据，仅保留上次资料。
- 日志：config/fan_groups_task.log（1 MiB 写前上限，满额保留旧记录）；
  QQ 群日志只写群号/群名，不写含 token 的分享链接。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

from toolbox import task_run_store
from toolbox.task_progress import cancelled_result
from toolbox import task_scheduler as _scheduler
from toolbox.task_file_log import append_line, clean_message


_SHARE_PREFIX = 'dpapi:fmjj-qq-share:v1:'
_SHARE_CONTEXT = b'FMJJRecordedBroadcast/fan_groups_targets/qqgroup/v1'


def _share_inputs(items, *, opening, existing=None):
    """Only the target owner handles the Windows user envelope. Read old URLs as is."""
    from platforms import fan_groups as fg

    result = []
    for item in items:
        row = dict(item)
        value = row['input']
        if row['platform'] == 'qqgroup':
            try:
                if opening and value.startswith('dpapi:'):
                    import win32crypt
                    if not value.startswith(_SHARE_PREFIX) or len(value) > 16384:
                        raise ValueError
                    blob = base64.b64decode(value[len(_SHARE_PREFIX):], validate=True)
                    _, raw = win32crypt.CryptUnprotectData(blob, _SHARE_CONTEXT, None, None, 1)
                    row['input'] = fg.qq_share_url(raw.decode('utf-8'))
                elif not opening and not value.isdecimal():
                    if existing and value in existing:
                        row['input'] = existing[value]
                        result.append(row)
                        continue
                    import win32crypt
                    raw = fg.qq_share_url(value).encode('utf-8')
                    blob = win32crypt.CryptProtectData(raw, None, _SHARE_CONTEXT, None, None, 1)
                    row['input'] = _SHARE_PREFIX + base64.b64encode(blob).decode('ascii')
                    if len(row['input']) > 16384:
                        raise ValueError
            except Exception:
                raise ValueError('无法安全读取或保存群资料链接，请核对 Windows 用户与订阅名单') from None
        result.append(row)
    return result


def _validate_targets(value, *, stored=False):
    """Strict bounded validation for the new batch path; legacy readers unchanged."""
    from toolbox.fan_groups_store import encoded
    if type(value) is not list or len(value) > 2000:
        raise ValueError('粉丝群订阅名单结构或数量无效')
    seen = set()
    for row in value:
        if (type(row) is not dict or set(row)-{'platform','input','name'}
                or row.get('platform') not in {'douyin','weibo','bilibili','qqgroup'}
                or type(row.get('input')) is not str or not 0 < len(row['input']) <= (
                    16384 if stored and row['platform'] == 'qqgroup' and row['input'].startswith(_SHARE_PREFIX) else 8192)
                or type(row.get('name','')) is not str or len(row.get('name',''))>300
                or any(ord(ch)<32 for ch in row['input']+row.get('name',''))):
            raise ValueError('粉丝群订阅名单含未知或无效条目，已保留原文件')
        key=(row['platform'],row['input'].casefold())
        if key in seen:
            raise ValueError('粉丝群订阅名单含重复条目，已保留原文件')
        seen.add(key)
    if len(encoded(value))>2*1024**2:
        raise ValueError('粉丝群订阅名单超过大小预算')
    return value


class TargetSession:
    """Canonical owner for batch target CAS; never accesses account stores."""
    def __init__(self, owner, config_hash):
        import hashlib
        from toolbox.fan_groups_store import decode, encoded
        self.owner=owner
        self.reserve=None
        self.snapshot=owner.snapshot('fan_groups_targets.json',missing_ok=True)
        raw = decode(owner.read('fan_groups_targets.json', 2*1024**2)) if self.snapshot else []
        self.items = _validate_targets(_share_inputs(_validate_targets(raw, stored=True), opening=True))
        self._envelopes = {item['input']: stored['input'] for item, stored in zip(self.items, raw)
                           if item['platform'] == 'qqgroup' and stored['input'].startswith(_SHARE_PREFIX)}
        self.binding={'configuration':config_hash,'directory':owner.identity,
                      'targets':hashlib.sha256(encoded(self.items)).hexdigest()}

    def upsert_qq(self, no, value, name):
        from platforms.fan_groups import extract_qq_group_no
        if extract_qq_group_no(value) != no:
            raise ValueError('群资料与目标群号不一致')
        items=[dict(row) for row in self.items]
        existing=next((row for row in items if row['platform']=='qqgroup'
                       and extract_qq_group_no(row['input'])==no),None)
        row={'platform':'qqgroup','input':value,'name':name}
        if existing is None:
            items.append(row)
        else:
            existing.clear();existing.update(row)
        return self._commit(items)

    def replace_qq_sources(self, changes, expected):
        """一次发布已核对的来源；只允许替换已有且唯一的同群记录。"""
        from platforms.fan_groups import extract_qq_group_no, qq_share_url
        if (type(changes) is not dict or not 1 <= len(changes) <= 100
                or type(expected) is not dict or changes.keys() != expected.keys()):
            raise ValueError('请选择要编辑的已有订阅')
        items = [dict(row) for row in self.items]
        found = set()
        for row in items:
            if row['platform'] != 'qqgroup':
                continue
            no = extract_qq_group_no(row['input'])
            if no not in changes:
                continue
            if no in found or row['input'] != expected[no]:
                raise ValueError('群订阅已变化或重复，请重新加载列表')
            value = changes[no]
            if value != no and extract_qq_group_no(qq_share_url(value)) != no:
                raise ValueError('新链接与所选群号不一致')
            row['input'] = value
            found.add(no)
        if found != changes.keys():
            raise ValueError('该群已取消订阅，请重新加载列表')
        return self._commit(items)

    def upsert_profile(self, platform, value, name=''):
        if platform not in {'douyin','weibo','bilibili'}:
            raise ValueError('粉丝群订阅平台无效')
        items=[dict(row) for row in self.items]
        existing=next((row for row in items if row['platform']==platform
                       and row['input'].casefold()==value.casefold()),None)
        if existing is None:
            items.append({'platform':platform,'input':value,'name':name})
        elif name:
            existing['name']=name
        return self._commit(items)

    def remove_qq(self,no):
        from platforms.fan_groups import extract_qq_group_no
        items=[dict(row) for row in self.items if row['platform']!='qqgroup'
               or extract_qq_group_no(row['input'])!=no]
        if len(items)==len(self.items):return None
        return self._commit(items)

    def _commit(self,items):
        from toolbox.fan_groups_store import encoded
        _validate_targets(items)
        stored = _share_inputs(items, opening=False, existing=self._envelopes)
        data = encoded(_validate_targets(stored, stored=True))
        if _share_inputs(stored, opening=True) != items:
            raise ValueError('群资料链接保存前核对失败')
        if self.reserve:self.reserve(len(data))
        receipt=self.owner.backup_replace('fan_groups_targets.json',data,self.snapshot)
        # Re-read through the published native object, not a Python in-memory list.
        try:
            self.snapshot=self.owner.snapshot('fan_groups_targets.json')
            if self.owner.read('fan_groups_targets.json',2*1024**2)!=data:
                raise ValueError
        except Exception:
            from toolbox.recording_file_store import RecordingPartialError
            raise RecordingPartialError(dict(receipt,verified=False)) from None
        self.items=items
        return receipt


def safe_target_session(*, write=False):
    """Select the existing config directory via its owner's safe protocol."""
    from contextlib import contextmanager
    @contextmanager
    def opened():
        import hashlib
        from toolbox import config_manager
        from toolbox.convert_cache_store import config_readonly_session_probe
        from toolbox.fan_groups_store import encoded
        from toolbox.recording_file_store import recording_directory
        @contextmanager
        def probe(directory, *, require_writable):
            with config_readonly_session_probe(directory,require_writable=require_writable) as value:
                yield (value,Path(directory)) if value is not None else None
        with config_manager.open_config_readonly_snapshot(probe) as (document,path):
            with recording_directory(path,write=write) as owner:
                owner.names(4096)
                yield TargetSession(owner,hashlib.sha256(encoded(document)).hexdigest())
    return opened()

TASK_NAME = _scheduler.TASK_NAMES["fangroups"]
FLAG = _scheduler.CLI_FLAGS["fangroups"]
LOG_MAX_BYTES = 1024 * 1024


def _config_dir() -> Path:
    from toolbox.config_manager import get_config_dir
    return get_config_dir()


def _targets_path() -> Path:
    return _config_dir() / "fan_groups_targets.json"


def load_targets() -> list[dict]:
    """已订阅的粉丝群主页列表（去重后）。"""
    try:
        data = json.loads(_targets_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        platform = str(item.get("platform") or "").strip()
        value = str(item.get("input") or "").strip()
        key = (platform, value.lower())
        if not platform or not value or key in seen:
            continue
        seen.add(key)
        record = {"platform": platform, "input": value}
        name = str(item.get("name") or "").strip()
        if name:
            record["name"] = name
        out.append(record)
    return _share_inputs(out, opening=True)


def add_target(platform: str, owner_input: str, name: str = "") -> bool:
    """把页面上查过的账号加入定时快照名单；已在名单里返回 False。"""
    platform = (platform or "").strip()
    owner_input = (owner_input or "").strip()
    if not platform or not owner_input:
        return False
    items = load_targets()
    key = (platform, owner_input.lower())
    if any((t["platform"], t["input"].lower()) == key for t in items):
        return False
    record = {"platform": platform, "input": owner_input}
    name = (name or "").strip()
    if name:
        record["name"] = name
    items.append(record)
    from toolbox.durable_io import atomic_write_json
    atomic_write_json(_targets_path(), _share_inputs(items, opening=False))
    return True


def update_target(platform: str, old_input: str, new_input: str = "",
                  name: str = "") -> bool:
    """修改订阅条目的链接与名称（账号中心改名/换链接时回写），保持原顺序。"""
    platform = (platform or "").strip()
    old_key = (old_input or "").strip().lower()
    if not platform or not old_key:
        return False
    items = load_targets()
    hit = None
    for item in items:
        if item["platform"] == platform and item["input"].lower() == old_key:
            hit = item
            break
    if hit is None:
        return False
    if (new_input or "").strip():
        hit["input"] = str(new_input).strip()
    name = (name or "").strip()
    if name:
        hit["name"] = name
    elif "name" in hit:
        hit.pop("name", None)
    from toolbox.durable_io import atomic_write_json
    atomic_write_json(_targets_path(), _share_inputs(items, opening=False))
    return True


def remove_target(platform: str, owner_input: str) -> bool:
    items = load_targets()
    key = (platform, (owner_input or "").strip().lower())
    kept = [t for t in items if (t["platform"], t["input"].lower()) != key]
    if len(kept) == len(items):
        return False
    from toolbox.durable_io import atomic_write_json
    atomic_write_json(_targets_path(), _share_inputs(kept, opening=False))
    try:
        from platforms import fan_groups as fg
        from toolbox import fan_groups_control as control
        if platform == "qqgroup":
            control.clear_group_state("qqgroup", "", fg.extract_qq_group_no(owner_input))
        else:
            control.clear_owner_state(platform, fg.extract_owner_id(platform, owner_input))
    except Exception:
        pass
    return True


# ==================== 日志 ====================

def log(message: str) -> None:
    try:
        from toolbox.config_manager import get_log_path
        append_line(get_log_path("fan_groups_task.log", "tasks"), message,
                    max_bytes=LOG_MAX_BYTES)
    except Exception:  # 日志保护失败不改变采集结果。
        pass


# ==================== 采集 ====================

def snapshot_all(progress=None, failures=None, *, feedback=None) -> tuple[int, int]:
    """按勾选平台和启用群逐个查询并写快照，返回 (成功, 实际处理总数)。"""
    from platforms import fan_groups as fg
    from toolbox import qq_groups_store as store
    from toolbox.fan_groups_http import scope
    from toolbox import fan_groups_control as control
    from urllib.parse import urlsplit
    import re

    hosts = {
        "bilibili": {"space.bilibili.com"},
        "weibo": {"weibo.com", "www.weibo.com", "weibo.cn", "m.weibo.cn"},
        "douyin": {"douyin.com", "www.douyin.com"},
        "qqgroup": {"qun.qq.com", "www.qun.qq.com", "jq.qq.com"},
    }
    # One native list/configuration lifetime and one aggregate network/output
    # budget cover every target, including earlier successful snapshots.
    with safe_target_session() as session, scope():
        targets = session.items
        for target in targets:
            platform, value = target["platform"], target["input"]
            fg.extract_owner_id(platform, value)
            if "://" in value:
                try:
                    parsed = urlsplit(value)
                    if (parsed.scheme not in ("https", "http") or
                            parsed.hostname not in hosts[platform] or
                            parsed.username is not None or parsed.password is not None or
                            parsed.fragment or "\\" in value or
                            parsed.port not in (None, 443 if parsed.scheme == "https" else 80)):
                        raise ValueError
                except (TypeError, ValueError):
                    raise ValueError("粉丝群订阅链接无效，请先在账号页核对") from None
            elif re.fullmatch(r'[A-Za-z0-9_-]{20,256}' if platform == "douyin"
                              else r'[0-9]{1,20}', value) is None:
                raise ValueError("粉丝群订阅须为完整官方链接或有效账号标识")
        from toolbox.task_center import get_fangroups_platforms
        selected_platforms = set(get_fangroups_platforms())
        disabled = control.load_disabled_groups()
        active = []
        skipped_platform = 0
        skipped_disabled = 0
        for target in targets:
            platform = target["platform"]
            if platform not in selected_platforms:
                skipped_platform += 1
                continue
            if platform == "qqgroup":
                group_no = fg.extract_qq_group_no(target["input"])
                if ("qqgroup", "", group_no) in disabled:
                    skipped_disabled += 1
                    continue
            active.append(target)
        if skipped_platform or skipped_disabled:
            log(f"本次跳过未勾选平台 {skipped_platform} 个、已停用群 {skipped_disabled} 个")
        return _snapshot_targets(active, fg, store, progress, failures, feedback=feedback)


def _snapshot_targets(targets, fg, store, progress, failures=None, *, feedback=None):
    """Run only the prevalidated, natively pinned scheduled target list."""
    from toolbox import fan_groups_control as control
    ok = 0
    if feedback and targets:
        feedback.report("已处理订阅", 0, len(targets))
    for index, target in enumerate(targets, 1):
        if feedback and feedback.is_set():
            break
        platform, value = target["platform"], target["input"]
        label = fg.PLATFORM_LABELS.get(platform, platform)
        safe = fg.safe_target_text(platform, value)
        if progress:
            progress(clean_message(f"[{index}/{len(targets)}] {label} {safe}"))
        try:
            if platform == "qqgroup":
                group_no = fg.extract_qq_group_no(value)
                if not control.group_enabled("qqgroup", "", group_no):
                    log(f"{label} {group_no}：已停用，跳过")
                    continue
            owner_id, groups = fg.fetch_groups(platform, value)
            if platform == "qqgroup":
                from toolbox.fan_groups_http import check, reserve_output
                # QQ群：头像进各自群目录，人数历史进 SQLite（不写 JSON 快照）
                for group in groups:
                    fg.download_group_avatar(group)
                with store.safe_history_session(write=True, check=check,
                                                reserve=reserve_output) as (history, _binding):
                    previous = history.latest(owner_id)
                    changes = fg.diff_members(groups, {"groups": [previous]} if previous else None)
                    for group in groups:
                        history.record(group, source="task")
                moved = sum(1 for v in changes.values() if v)
                log(f"{label} {owner_id}：{len(groups)} 个群，人数变化 {moved} 个，"
                    "已写入数据库")
                ok += 1
                continue
            previous = fg.load_latest(platform, owner_id)
            groups, skipped_ids = control.merge_disabled_groups(
                platform, owner_id, groups, previous)
            changes = fg.diff_members(groups, previous)
            for group_id in skipped_ids:
                changes.pop(group_id, None)
            snap = fg.save_snapshot(platform, owner_id, groups)
            moved = sum(1 for v in changes.values() if v)
            skipped_text = f"，跳过 {len(skipped_ids)} 个停用群" if skipped_ids else ""
            log(f"{label} {owner_id}：{len(groups)} 个群，人数变化 {moved} 个，"
                f"快照 {snap.name}{skipped_text}")
            ok += 1
        except Exception as exc:  # noqa: BLE001 - 单个账号失败不影响其它账号
            log(f"{label} {safe} 失败：{type(exc).__name__}: {exc}")
            if failures is not None:
                failures.append({"name": f"{label} {safe}",
                                 "reason": f"{type(exc).__name__}: {exc}"})
        finally:
            if feedback:
                feedback.report("已处理订阅", index, len(targets))
    return ok, len(targets)


def run_once(*, feedback=None) -> dict:
    """定时任务真实执行一次并记录结果（与 Windows 计划任务同一采集链路）。"""
    def work():
        log("===== 粉丝群快照定时任务开始 =====")
        failures = []
        try:
            if feedback:
                feedback.report("读取订阅列表")
                if feedback.is_set():
                    return cancelled_result()
            from toolbox.config_manager import init_all_configs
            init_all_configs()
            ok, total = snapshot_all(progress=log, failures=failures, feedback=feedback)
            if feedback and feedback.is_set() and ok + len(failures) < total:
                return cancelled_result(total, ok, failures)
            if total == 0:
                log("所选平台没有已启用的订阅对象，跳过")
                return {"status": "skipped", "ok": False,
                        "summary": "所选平台没有已启用的订阅对象，本次跳过",
                        "total": 0, "succeeded": 0, "failed": 0, "failures": []}
            status = "success" if ok == total else ("partial" if ok else "failed")
            log(f"===== 粉丝群快照定时任务结束：成功 {ok}/{total} =====")
            return {"status": status, "ok": status == "success",
                    "summary": f"粉丝群快照：成功 {ok}/{total}",
                    "total": total, "succeeded": ok, "failed": total - ok,
                    "skipped": 0, "failures": failures}
        except Exception as exc:  # noqa: BLE001
            log(f"定时任务失败：{type(exc).__name__}: {exc}")
            raise task_run_store.RunFailure("定时任务执行失败，请查看任务日志") from None

    return task_run_store.run_guarded("fangroups", work)


def main() -> int:
    return 0 if run_once().get("ok") else 1


# ==================== 计划任务（统一适配） ====================

_run = _scheduler._run


def _runner_command() -> str:
    return _scheduler._runner_command("fangroups")


def install_daily(time_str: str) -> tuple[bool, str]:
    return _scheduler._install_daily("fangroups", time_str)


def install_interval(minutes: int) -> tuple[bool, str]:
    return _scheduler._install_interval("fangroups", minutes)


def uninstall() -> tuple[bool, str]:
    return _scheduler._uninstall_task("fangroups")


def info() -> dict:
    return _scheduler._task_info("fangroups")

"""
账号管理模块 - 读取/写入 accounts.txt，支持分组、备注

文件格式 (accounts.txt):
  # 注释行（跳过）
  https://example.com                          → 纯 URL（兼容旧格式）
  11|游戏主播|抖音大号|https://www.douyin.com/xxx  → 组号|组名|备注|URL

组号规范: 必须为重复数字，如 11、22、33 ... 99

归属：config/accounts.txt 是「信息获取」账号的主数据，唯一写入方为本模块；
tracker/accounts.json 与 music_accounts.json 分别是网媒/音乐追踪的独立主数据。
三者不互为镜像，跨页同步只通过显式 plan/apply 接口执行。
读取视图按统一账号身份合并旧重复，原始编辑仍经 load_account_rows 或原生会话；
不会因读取名单而迁移原文件。账号 CRUD 复用带恢复副本和回读的原生写会话。
"""

import os
import re
import json
import threading
from dataclasses import dataclass, field
from urllib.parse import urlsplit

ACCOUNT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "accounts.txt")
GROUPS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "groups.json")

# 组号必须是 11, 22, 33, ..., 99 这样的重复双位数
GROUP_ID_PATTERN = re.compile(r"^(\d)\1$")  # 匹配 11, 22, 33, ...
_ACCOUNT_WRITE_LOCK = threading.RLock()
ACCOUNT_RECORD_PREFIX = "@fmjj-info-v1 "


def open_registry_session(store="accounts", *, write=False):
    """Dedicated native/CAS entry; legacy load/save callers remain unchanged."""
    from toolbox.account_config_store import InfoCodec, JsonCodec, owner_session
    if store == "accounts":
        return owner_session(ACCOUNT_FILE, InfoCodec(Account), write=write)
    if store == "groups":
        return owner_session(GROUPS_FILE, JsonCodec("groups"), write=write)
    raise ValueError("未知信息账号存储")


@dataclass
class Account:
    url: str
    name: str = ""           # 账号名
    group_ids: list = field(default_factory=list)  # 多个组号，如 ["11", "22"]
    group_name: str = ""     # 组名（主组名，向后兼容）
    note: str = ""           # 备注
    kind: str = ""           # 采集类型: ""=自动(按URL) / "video"=只视频 / "dynamic"=只动态 / "all"=全部
    info_enabled: bool = True  # 取消采集用途后保留身份，统一账号树仍可重新勾选

    @property
    def group_id(self) -> str:
        """兼容旧代码：返回第一个组号"""
        return self.group_ids[0] if self.group_ids else ""

    def to_line(self) -> str:
        """序列化为文件中的一行。采集类型作为尾段追加（三种格式统一，video/dynamic/all）。"""
        if type(self.info_enabled) is not bool:
            raise ValueError("信息获取启用状态无效")
        if not self.info_enabled:
            return ACCOUNT_RECORD_PREFIX + json.dumps(
                vars(self), ensure_ascii=False, separators=(",", ":"))
        if self.group_ids:
            gids = ",".join(self.group_ids)
            line = f"{gids}|{self.group_name}|{self.name}|{self.url}"
        elif self.name:
            line = f"{self.name}|{self.url}"
        else:
            line = self.url
        if self.note:
            line += f"|{self.note}"
        if self.kind in ("video", "dynamic", "all"):
            line += f"|{self.kind}"
        # 旧格式对无昵称备注、类型同名备注等存在歧义；不以重新启用丢字段。
        try:
            lossless = vars(Account.from_line(line)) == vars(self)
        except ValueError:
            lossless = False
        if not lossless:
            return ACCOUNT_RECORD_PREFIX + json.dumps(
                vars(self), ensure_ascii=False, separators=(",", ":"))
        return line

    @staticmethod
    def from_line(line: str) -> "Account":
        """从文件中的一行解析。兼容旧格式（组号|组名|备注|URL → 第三段当作账号名）。

        第3/4段自动纠偏：若账号名与 URL 位置填反（账号名是 http 开头），自动对调。
        尾段为采集类型标记（video/dynamic/all）时剥离为 kind。
        """
        line = line.strip()
        if line.startswith("@fmjj-info-"):
            if not line.startswith(ACCOUNT_RECORD_PREFIX) or len(line) > 16384:
                raise ValueError("信息账号记录版本或长度无效")
            def unique_keys(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("信息账号记录字段重复")
                    result[key] = value
                return result
            try:
                row = json.loads(line[len(ACCOUNT_RECORD_PREFIX):], object_pairs_hook=unique_keys)
                if (type(row) is not dict or set(row) != {"url", "name", "group_ids",
                        "group_name", "note", "kind", "info_enabled"}
                        or type(row["info_enabled"]) is not bool):
                    raise ValueError
                from toolbox.account_config_store import InfoCodec
                InfoCodec(Account).validate([row])
                return Account(**row)
            except (TypeError, ValueError, RecursionError):
                raise ValueError("信息账号停用记录无效，原数据已保留") from None
        parts = line.split("|")
        kind = ""
        if len(parts) >= 2 and parts[-1] in ("video", "dynamic", "all"):
            kind = parts.pop()
        # pipe 格式: 组号(逗号分隔可多组)|组名|账号名|URL[|备注]
        if len(parts) >= 4 and re.match(r'^[\d,]+$', parts[0]):
            gids = [g for g in parts[0].split(",") if g]
            name, url = parts[2], parts[3]
            # 账号名/URL 位置填反时自动纠偏
            if url and not re.match(r'^https?://', url) and re.match(r'^https?://', name or ""):
                name, url = url, name
            return Account(
                group_ids=gids,
                group_name=parts[1],
                name=name,
                url=url,
                note=parts[4] if len(parts) > 4 else "",
                kind=kind,
            )
        # 账号名|URL[|备注]
        if len(parts) in (2, 3) and not re.match(r'^https?://', parts[0]):
            return Account(name=parts[0], url=parts[1],
                           note=parts[2] if len(parts) > 2 else "", kind=kind)
        # 纯 URL
        return Account(url=parts[0] if parts else line, kind=kind)


# ========== 文件读写 ==========

def account_key(url: str) -> tuple[str, str]:
    """信息账号身份复用统一账号配置的规范化规则，不以昵称或分组判重。"""
    from toolbox.accounts_overview import canonical_url, infer_platform
    platform = infer_platform(url)
    return platform, canonical_url(platform, url)


def unique_accounts(accounts: list[Account]) -> list[Account]:
    """只读合并旧重复行；不迁移或清理源文件，首条链接与顺序保持不变。"""
    def effective_kind(account):
        if account_key(account.url)[0] == "bilibili":
            return account.kind or infer_kind_from_url(account.url) or "all"
        return account.kind or ""

    merged = {}
    result = []
    for source in accounts:
        key = account_key(source.url)
        target = merged.get(key) if source.url else None
        if target is None:
            target = Account(**{**vars(source), "group_ids": list(source.group_ids)})
            result.append(target)
            if source.url:
                merged[key] = target
            continue
        for field_name in ("name", "group_name", "note"):
            if not getattr(target, field_name):
                setattr(target, field_name, getattr(source, field_name))
        target.group_ids.extend(gid for gid in source.group_ids if gid not in target.group_ids)
        kinds = {effective_kind(target), effective_kind(source)}
        target.kind = ("all" if "all" in kinds or {"video", "dynamic"} <= kinds
                       else target.kind or source.kind)
    return result


def load_accounts() -> list[Account]:
    """加载唯一信息账号，旧重复仅在读取视图中合并。"""
    return unique_accounts([account for account in load_account_rows() if account.info_enabled])


def load_account_rows() -> list[Account]:
    """原始编辑行，不在无关配置写回时折叠其它账号或丢失分组占位行。"""
    if not os.path.exists(ACCOUNT_FILE):
        return []
    accounts = []
    with open(ACCOUNT_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                accounts.append(Account.from_line(line))
    return accounts


def save_accounts(accounts: list[Account]):
    """保存账号列表"""
    with open(ACCOUNT_FILE, "w", encoding="utf-8") as f:
        for a in accounts:
            f.write(a.to_line() + "\n")


# ========== CRUD ==========

def _parse_group_ids(group_id: str) -> list:
    """解析组号字符串（逗号分隔，支持中文逗号），过滤非法组号。"""
    if not group_id:
        return []
    result = []
    for g in str(group_id).replace("，", ",").split(","):
        g = g.strip()
        if g and GROUP_ID_PATTERN.match(g):
            result.append(g)
    return result


def infer_kind_from_url(url: str) -> str:
    """根据 URL 推断 B站账号采集类型。/dynamic → 动态、/video → 视频、其他 → 自动。"""
    if not isinstance(url, str):
        return ""
    try:
        parts = urlsplit(url or "")
        if (parts.scheme not in ("http", "https") or parts.hostname != "space.bilibili.com"
                or parts.username is not None or parts.password is not None
                or parts.port is not None or "\\" in url or any(char.isspace() for char in url)):
            return ""
        match = re.fullmatch(r"/[0-9]+/(dynamic|video)", parts.path.rstrip("/"))
        if match:
            return match.group(1)
    except (TypeError, ValueError):
        return ""
    return ""


def _validated_url(url: str) -> str:
    from toolbox.account_config_store import text
    url = text(url, 2048, empty=False).strip()
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.port is not None or "\\" in url or any(c.isspace() for c in url)
                or not account_key(url)[0]):
            raise ValueError
    except ValueError:
        raise ValueError("账号链接须为有效的平台主页链接") from None
    return url


def _commit_accounts(session, rows) -> None:
    receipt = session.commit(rows)
    if type(receipt) is not dict or receipt.get("verified") is not True:
        raise ValueError("账号保存结果无法核实，请刷新后核对")


def add_account(url: str, name: str = "", group_id: str = "", group_name: str = "", note: str = "", kind: str = "") -> bool:
    """添加账号。kind: ""=按URL自动推断 / "video"/"dynamic"/"all"=手动指定。"""
    name = name.replace("|", " ")
    group_name = group_name.replace("|", " ")
    note = note.replace("|", " ")
    # 账号名/URL 输入框填反时自动纠偏
    if name and url and not re.match(r'^https?://', url) and re.match(r'^https?://', name):
        url, name = name, url
    url = _validated_url(url)
    row = vars(Account(
        url=url, name=name,
        group_ids=_parse_group_ids(group_id), group_name=group_name, note=note,
        kind=kind or infer_kind_from_url(url),
    ))
    with _ACCOUNT_WRITE_LOCK, open_registry_session(write=True) as session:
        key = account_key(url)
        matches = [a for a in session.items if account_key(a["url"]) == key]
        if matches:
            if any(a.get("info_enabled", True) for a in matches):
                return False
            for previous in matches:
                previous["info_enabled"] = True
            _commit_accounts(session, session.items)
            return True
        _commit_accounts(session, [*session.items, row])
    return True


def update_account(url: str, name=None, group_id: str | None = None, group_name: str | None = None, note=None, kind=None, new_url: str = "") -> bool:
    """按 URL 更新账号的账号名/链接/分组/备注/采集类型。传 None 表示不修改。
    new_url 非空且与原 URL 不同时改链接（已有同链接账号则失败）；
    此时 kind 未显式指定的按新链接重新推断（平台可能变了）。"""
    if group_name is not None:
        group_name = group_name.replace("|", " ")
    from toolbox.account_config_store import text
    new_url = text(new_url or "", 2048).strip()
    url = _validated_url(url)
    if new_url:
        new_url = _validated_url(new_url)
    key = account_key(url)
    with _ACCOUNT_WRITE_LOCK, open_registry_session(write=True) as session:
        matches = [row for row in session.items if account_key(row["url"]) == key]
        if not matches:
            return False
        if new_url and account_key(new_url) != key and any(
                account_key(row["url"]) == account_key(new_url) for row in session.items):
            return False
        for acc in matches:
            if new_url and new_url != url:
                acc["url"] = new_url
                if kind is None:
                    acc["kind"] = infer_kind_from_url(new_url)
            if name is not None:
                acc["name"] = name.replace("|", " ")
            if note is not None:
                acc["note"] = note.replace("|", " ")
            if kind is not None:
                acc["kind"] = kind
            if group_id is not None:
                acc["group_ids"] = _parse_group_ids(group_id)
                if not acc["group_ids"]:
                    acc["group_name"] = ""
            if group_name is not None:
                acc["group_name"] = group_name
        _commit_accounts(session, session.items)
    return True


def move_account(url: str, delta: int) -> bool:
    """上移/下移账号（delta=-1 上移一位，+1 下移一位），跳过分组占位行。"""
    accounts = load_account_rows()
    idx = next((i for i, a in enumerate(accounts) if a.url == url), -1)
    if idx < 0:
        return False
    step = 1 if delta > 0 else -1
    j = idx
    moved = 0
    while moved < abs(delta):
        j += step
        if not (0 <= j < len(accounts)):
            return False
        if accounts[j].url:
            accounts[idx], accounts[j] = accounts[j], accounts[idx]
            idx = j
            moved += 1
    save_accounts(accounts)
    return True


def remove_account(url: str) -> bool:
    """仅取消信息获取勾选；全部旧重复行保留为停用身份，不清理账号树。"""
    key = account_key(_validated_url(url))
    with _ACCOUNT_WRITE_LOCK, open_registry_session(write=True) as session:
        matches = [row for row in session.items if account_key(row["url"]) == key]
        if not any(row.get("info_enabled", True) for row in matches):
            return False
        for row in matches:
            row["info_enabled"] = False
        _commit_accounts(session, session.items)
    return True


def delete_account(url: str) -> bool:
    """显式整账号删除时移除信息身份；采集页不调用此接口。"""
    key = account_key(_validated_url(url))
    with _ACCOUNT_WRITE_LOCK, open_registry_session(write=True) as session:
        keep = [row for row in session.items if account_key(row["url"]) != key]
        if len(keep) == len(session.items):
            return False
        _commit_accounts(session, keep)
    return True


# ========== 分组查询 ==========

def get_groups() -> dict[str, str]:
    """返回 {组号: 组名} 的映射。优先读 groups.json，兜底从账号汇总（兼容旧数据）。"""
    groups: dict[str, str] = {}
    if os.path.exists(GROUPS_FILE):
        try:
            with open(GROUPS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                groups = {str(k): str(v) for k, v in data.items() if str(k)}
        except Exception:
            pass
    # 兜底：从账号汇总（兼容旧数据，组名存在账号行里）
    for a in load_account_rows():
        for g in a.group_ids:
            if g and g not in groups:
                groups[g] = a.group_name
    return groups


def save_group(group_id: str, group_name: str) -> bool:
    """新建/更新一个分组（组号 + 组名），写入 groups.json。"""
    group_id = (group_id or "").strip()
    group_name = (group_name or "").strip()
    if not group_id or not group_name:
        return False
    groups = get_groups()
    groups[group_id] = group_name
    try:
        with open(GROUPS_FILE, "w", encoding="utf-8") as f:
            json.dump(groups, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def delete_group(group_id: str) -> None:
    """删除分组，并清空归属该组的账号绑定。"""
    groups = get_groups()
    if group_id in groups:
        groups.pop(group_id)
        try:
            with open(GROUPS_FILE, "w", encoding="utf-8") as f:
                json.dump(groups, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    accounts = load_account_rows()
    changed = False
    for a in accounts:
        if group_id in a.group_ids:
            a.group_ids = [g for g in a.group_ids if g != group_id]
            if not a.group_ids:
                a.group_name = ""
            changed = True
    if changed:
        save_accounts(accounts)


def move_group(group_id: str, delta: int) -> bool:
    """上移/下移分组（重排 groups.json 的键顺序，列表/下拉显示顺序随之变化）。"""
    groups = get_groups()
    keys = list(groups.keys())
    if group_id not in keys:
        return False
    idx = keys.index(group_id)
    j = idx + (1 if delta > 0 else -1)
    if not (0 <= j < len(keys)):
        return False
    keys[idx], keys[j] = keys[j], keys[idx]
    reordered = {k: groups[k] for k in keys}
    try:
        with open(GROUPS_FILE, "w", encoding="utf-8") as f:
            json.dump(reordered, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def get_accounts_by_group(group_id: str) -> list[Account]:
    """获取指定组号的所有账号"""
    return [a for a in load_accounts() if group_id in a.group_ids]

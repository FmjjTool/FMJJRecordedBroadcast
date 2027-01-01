"""腾讯文档成员名单：完整权限名单与人数交叉核验。

2026-12-30 前端契约与只读实测：
- POST /v2/privilege/get_user，以 local padId、type=2、version=v2 读取
  result.admin 与 result.collaborator 的完整名单，无分页。
- 合并后的原始记录数必须与同一身份、同一文档的 get_count 一致；
  空值、缺字段或数量不一致不保存。
- collaboratorsearch/list 是搜索索引，小名单可返回空，大名单也可能漏项，
  不能作为完整名单或失败回退来源。
- 同一 uid 可重复，人数核验使用原始记录数；落库去重并保留最高角色。
"""

from __future__ import annotations

import base64
import json
import sqlite3
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import http_api
from . import history_generations as history_store
from . import pull_layers
from . import storage_guard as guard
from . import tables as t
from .revision import (
    RevisionError, _login_user, _check_active, _storage_step, _connection, _sql, _sql_many, _commit,
    _json_snapshot, _save_workbook, _append, _history_dir, _MAX_STORAGE_ROWS, _read_limits,
)

CST = timezone(timedelta(hours=8))
PRIVILEGE_URL = "https://docs.qq.com/v2/privilege/get_user"
_MEMBER_STRUCTURE_ERROR = "成员名单结构不可用，采集已停止"

ROLE_LABELS = {
    0: "无权限", 1: "可查看", 2: "可编辑", 3: "可填写", 4: "可使用",
    5: "可上传下载", 6: "仅下载", 7: "可标注", 10: "外部权限", 12: "可填写",
    13: "可查看", 20: "可继承", 33: "特殊权限", 1024: "可管理", 2048: "所有者",
}
SOURCE_LABELS = {1: "QQ", 2: "QQ", 3: "微信", 4: "企业微信", 5: "邮箱"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    doc_key TEXT, uid TEXT, name TEXT, role_id INTEGER, role TEXT,
    avatar TEXT, uid_source INTEGER, source TEXT, corp_name TEXT, is_org INTEGER,
    is_creator INTEGER, type INTEGER, raw_json TEXT,
    first_seen TEXT, last_seen TEXT, active INTEGER DEFAULT 1,
    PRIMARY KEY (doc_key, uid));
CREATE INDEX IF NOT EXISTS idx_members_active ON members (doc_key, active, role_id DESC);
CREATE TABLE IF NOT EXISTS member_meta (
    doc_key TEXT PRIMARY KEY, title TEXT, pad_id TEXT, total_records INTEGER,
    unique_users INTEGER, roles_json TEXT, login_user TEXT,
    fetched_at TEXT, complete INTEGER);
"""


def _emit(on_status, text: str) -> None:
    if on_status:
        try:
            on_status(text)
        except http_api.SessionStopped as exc:
            scope = http_api._JOB_IDENTITY.get()
            if scope is not None:
                scope.stop(type(exc))
            raise
        except Exception:  # noqa: BLE001 - 状态回调不许影响采集
            _check_active()


def _role_label(role_id: int, kind: str = "") -> str:
    if role_id == 2 and (kind or "").lower() == "form":
        return "可填写"
    return ROLE_LABELS.get(role_id, f"角色{role_id}")


def _member_flag(value) -> bool:
    if type(value) not in (bool, int) or value not in (0, 1):
        raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
    return bool(value)


def _member_record(raw: dict, kind: str) -> dict:
    if type(raw) is not dict:
        raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
    uid = raw.get("uid")
    if (type(uid) is not str or not uid or uid != uid.strip() or len(uid) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in uid)):
        raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
    role_id = http_api._integer(raw.get("roleID"))
    uid_source = http_api._integer(raw.get("uidSource"))
    name = raw.get("nick", "")
    encoded = _member_flag(raw.get("Base64Nick", False))
    avatars = raw.get("avatar", [])
    corp_name = raw.get("corp_name", "")
    permissions = raw.get("permission_ids", [])
    if (type(name) is not str or len(name) > 64 * 1024
            or type(avatars) is not list or any(type(value) is not str for value in avatars)
            or type(corp_name) is not str or type(permissions) is not list):
        raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
    if encoded:
        try:
            decoded = base64.b64decode(name + "=" * (-len(name) % 4), validate=True)
        except (ValueError, UnicodeError):
            raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR) from None
        try:
            name = decoded.decode("utf-8")
        except UnicodeDecodeError:
            name = decoded.decode("latin-1")
    return {
        "uid": uid, "name": name, "role_id": role_id, "role": _role_label(role_id, kind),
        "avatar": avatars[0] if avatars else "", "uid_source": uid_source,
        "source": SOURCE_LABELS.get(uid_source, f"来源{uid_source}"),
        "corp_name": corp_name, "is_org": _member_flag(raw.get("is_org", False)),
        "is_creator": _member_flag(raw.get("is_creator", False)),
        "type": http_api._integer(raw.get("type", 0)),
        "permission_ids": permissions,
    }


@http_api._response_boundary
def collect(doc: dict, on_status=None) -> dict:
    """读取完整权限名单、交叉核对人数后按 uid 去重。"""
    pull_layers.require("members.collect", pull_layers.HTTP)
    jar, xsrf = http_api._login_fields()
    name = doc.get("name") or doc.get("key")
    key = str(doc.get("key") or t.doc_key_of(doc.get("url")) or "")
    kind = str(doc.get("kind") or "")

    _emit(on_status, f"读取文档版本：{name}")
    with http_api._client(jar) as client:
        sk = http_api.doc_skeleton(client, doc)
        pad_id = sk.get("pad_id") or ""
        if not pad_id:
            raise RevisionError("文档骨架里没有 padId（可能无权限 / 文档已删除）")
        login_user = _login_user(client, doc, xsrf)

        try:
            data = http_api._post_json(
                client, f"{PRIVILEGE_URL}?{urlencode({'xsrf': xsrf})}", doc,
                {"id": pad_id, "type": 2, "version": "v2", "xsrf": xsrf})
        except http_api.SessionStopped:
            raise
        except http_api.HttpError:
            raise RevisionError("成员名单接口请求失败") from None
        if type(data) is not dict:
            raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
        for field in ("retcode", "cgicode"):
            code = data.get(field, 0 if field == "cgicode" else None)
            if type(code) is not int or not -(2 ** 31) <= code < 2 ** 31:
                raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
            if code:
                raise RevisionError(f"成员名单接口返回错误（代码 {code}）")
        result = data.get("result")
        if type(result) is not dict:
            raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
        admins, collaborators = result.get("admin"), result.get("collaborator")
        if type(admins) is not list or type(collaborators) is not list:
            raise http_api.SessionStopped(_MEMBER_STRUCTURE_ERROR)
        total = len(admins) + len(collaborators)
        if not total:
            raise RevisionError("未返回有效成员，已保留原有名单")
        if total > _MAX_STORAGE_ROWS:
            raise http_api.SessionStopped("成员记录数超出单次处理限制")
        try:
            expected = http_api._members(client, doc, pad_id, xsrf)
        except http_api.SessionStopped:
            raise
        except http_api.HttpError:
            raise RevisionError("成员人数核验请求失败，已保留原有名单") from None
        if total != expected:
            raise http_api.SessionStopped("成员名单与人数不一致，已保留原有名单")
        seen: dict[str, dict] = {}
        for group in (admins, collaborators):
            for raw in group:
                _check_active()
                user = _member_record(raw, kind)
                prev = seen.get(user["uid"])
                if prev is None or user["role_id"] > prev["role_id"]:
                    seen[user["uid"]] = user
        _emit(on_status, f"成员名单与人数核对完成：{total} 条记录")

    users = sorted(seen.values(), key=lambda u: (-u["role_id"], u["name"]))
    role_counts: dict[str, int] = {}
    for user in users:
        _check_active()
        role_counts[user["role"]] = role_counts.get(user["role"], 0) + 1
    client.check()
    return {
        "doc_key": key, "name": name, "title": sk.get("title") or name,
        "pad_id": pad_id, "total_records": total,
        "unique_users": len(users), "users": users,
        "role_counts": role_counts, "login_user": login_user,
        "pages": 1, "complete": True,
        "fetched_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
    }


# ==================== 存储 ====================

def db_path() -> Path:
    return _history_dir() / "members.db"


def _legacy_schema():
    return _SCHEMA.replace("source TEXT, ", "")


def _appended_schema():
    return _legacy_schema() + "ALTER TABLE members ADD COLUMN source TEXT DEFAULT '';"


@_storage_step
def init_db(path=None) -> Path:
    """Initialize only the current sealed private generation workspace."""
    path = history_store.writer_path("members", supplied=path)
    work = history_store.writer_connection(path)
    if work.initialized:
        return path
    if history_store.local_target() is not None and Path(path).is_file():
        # 本机旧库已存在：只读校验布局，不迁移、不重建、不改版本。
        with _connection(path) as conn:
            _validate_read_schema(conn, None, canonical=False)
        work.initialized = True
        return path
    with _connection(path) as conn:
        with guard.effect():
            guard.initialize(conn, path, _SCHEMA + guard.CAPTURE_SCHEMA, version=2,
                current_variants=(_appended_schema() + guard.CAPTURE_SCHEMA,))
    work.initialized = True
    return path


@_storage_step
def capture_ticket(doc_key: str, path=None) -> int:
    """Removed mutable-current protocol; callers must use history.capture."""
    raise RevisionError("成员名单须通过完整采集代保存")


def _validate_read_schema(conn, doc_key, *, canonical):
    current = (_SCHEMA + guard.CAPTURE_SCHEMA,
               _appended_schema() + guard.CAPTURE_SCHEMA)
    if canonical:
        if (conn.execute("PRAGMA user_version").fetchone()[0] != 2
                or not any(guard._layout(conn) == guard._template(script)
                           for script in current)):
            raise guard.StorageSchemaError("成员采集代结构不可用")
        for table in ("members", "member_meta", "_tcdoc_capture_state"):
            if conn.execute("SELECT 1 FROM " + table + " WHERE doc_key IS NULL OR doc_key<>? LIMIT 1",
                            (doc_key,)).fetchone() is not None:
                raise guard.StorageSchemaError("成员采集代目标不一致")
    else:
        guard.validate_schema(conn, (*current, _SCHEMA, _legacy_schema(),
            _appended_schema(), _legacy_schema() + guard.CAPTURE_SCHEMA), version=2)


@_storage_step
def _write_json_snapshot(doc_key: str, db: Path, target: Path):
    with _connection(db) as conn:
        conn.row_factory = sqlite3.Row
        _sql(conn, "BEGIN")
        users = [dict(row) for row in _sql(conn,
            "SELECT uid,name,role_id,role,avatar,uid_source,source,corp_name,"
            "is_org,is_creator,type,first_seen,last_seen FROM members "
            "WHERE doc_key=? AND active=1 ORDER BY role_id DESC,name", (doc_key,))]
        info = _sql(conn, "SELECT * FROM member_meta WHERE doc_key=?", (doc_key,)).fetchone()
        info = dict(info) if info else {}
    _json_snapshot(target, {"doc_key": doc_key, "name": info.get("title"),
        "title": info.get("title"), "pad_id": info.get("pad_id"), "users": users,
        "total_records": info.get("total_records", 0), "unique_users": len(users),
        "role_counts": json.loads(info.get("roles_json") or "{}"),
        "login_user": {"name": info.get("login_user") or ""},
        "fetched_at": info.get("fetched_at"), "complete": bool(info.get("complete"))})


@_storage_step
def save(result: dict, path=None, *, expected_generation: int | None = None) -> dict:
    """当前名单快照入库（按 uid 去重，保留历史 first_seen）并导出 JSON/Excel。"""
    if expected_generation is not None:
        raise RevisionError("旧成员保存票据已停用")
    if type(result) is not dict:
        raise RevisionError("成员结果结构不可用")
    doc_key = guard.validate_capture_key(result.get("doc_key"))
    history_store.writer_path("members", doc_key, supplied=path)
    if result.get("complete") is not True:
        raise RevisionError("成员名单未完整返回，已保留原有名单")
    users = result.get("users")
    if not isinstance(users, (list, tuple)) or not users:
        raise RevisionError("未返回有效成员，已保留原有名单")
    if len(users) > _MAX_STORAGE_ROWS:
        raise RevisionError("成员记录数超出单次处理限制")
    path = init_db()
    now = result.get("fetched_at") or datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    with _connection(path, write=True) as conn:
        _sql(conn, "UPDATE members SET active=0 WHERE doc_key=?", (doc_key,))
        existing = {row[0] for row in _sql(conn,
            "SELECT uid FROM members WHERE doc_key=?", (doc_key,))}
        upsert = (
            "INSERT INTO members (doc_key, uid, name, role_id, role, avatar, "
            "uid_source, source, corp_name, is_org, is_creator, type, raw_json, "
            "first_seen, last_seen, active) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(doc_key, uid) DO UPDATE SET "
            "name=excluded.name, role_id=excluded.role_id, role=excluded.role, "
            "avatar=excluded.avatar, uid_source=excluded.uid_source, "
            "source=excluded.source, corp_name=excluded.corp_name, "
            "is_org=excluded.is_org, is_creator=excluded.is_creator, "
            "type=excluded.type, raw_json=excluded.raw_json, "
            "last_seen=excluded.last_seen, active=1")
        batch = []
        for user in users:
            _check_active()
            if user["uid"] not in existing:
                added += 1
                existing.add(user["uid"])
            batch.append((
                doc_key, user["uid"], user["name"], user["role_id"], user["role"],
                user["avatar"], user["uid_source"], user["source"], user["corp_name"],
                int(user["is_org"]), int(user["is_creator"]), user["type"],
                json.dumps(user, ensure_ascii=False), now, now, 1))
            if len(batch) == 64:
                _sql_many(conn, upsert, batch)
                batch.clear()
        _sql_many(conn, upsert, batch)
        unique = int(_sql(conn, "SELECT COUNT(*) FROM members WHERE doc_key=? AND active=1", (doc_key,)).fetchone()[0])
        roles = {row[0]: row[1] for row in _sql(conn, "SELECT role,COUNT(*) FROM members WHERE doc_key=? AND active=1 GROUP BY role", (doc_key,))}
        _sql(conn,
            "INSERT OR REPLACE INTO member_meta (doc_key, title, pad_id, total_records, "
            "unique_users, roles_json, login_user, fetched_at, complete) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (doc_key, result.get("title") or result.get("name"), result.get("pad_id"),
             int(result.get("total_records") or 0), unique,
             json.dumps(roles, ensure_ascii=False),
             (result.get("login_user") or {}).get("name") or "",
             now, 1 if result.get("complete") else 0))
        _commit(conn)

    out = {"doc_key": doc_key, "added": added, "db": path,
           "records": int(result.get("total_records") or 0),
           "unique": unique,
           "roles": roles, "json": None, "excel": None,
           "excel_error": ""}
    if history_store.local_target() is not None:
        # 本机旧库只保留 SQLite 数据；账户代次的 JSON/Excel 产物不生成。
        return out
    target = history_store.artifact_path("members", "snapshot.json")
    _write_json_snapshot(doc_key, path, target)
    out["json"] = target
    out["excel"] = export_excel(doc_key, result.get("name") or doc_key)
    return out


def _read_users(conn, doc_key: str, limit: int) -> tuple[list[dict], int]:
    total = _sql(conn,
        "SELECT COUNT(*) FROM members WHERE doc_key=? AND active=1",
        (str(doc_key),)).fetchone()[0]
    # Known legacy schemas without the derived source label remain readable;
    # the explicit legacy-unbound reader never adds that column in place.
    source = "source" if any(row[1] == "source" for row in _sql(conn,
        "PRAGMA table_info(members)")) else "''"
    rows = _sql(conn,
        "SELECT uid, name, role, role_id, " + source + ", corp_name, avatar, "
        "first_seen, last_seen FROM members WHERE doc_key=? AND active=1 "
        "ORDER BY role_id DESC, name LIMIT ?",
        (str(doc_key), int(limit))).fetchall()
    users = [{"uid": r[0], "name": r[1], "role": r[2], "role_id": r[3],
              "source": r[4], "corp_name": r[5], "avatar": r[6],
              "first_seen": r[7], "last_seen": r[8]} for r in rows]
    return users, total




def _read_meta(conn, doc_key: str) -> dict:
    row = _sql(conn,
        "SELECT title, total_records, unique_users, roles_json, login_user, "
        "fetched_at, complete FROM member_meta WHERE doc_key=?",
        (str(doc_key),)).fetchone()
    if not row:
        return {}
    try:
        roles = json.loads(row[3] or "{}")
    except json.JSONDecodeError:
        roles = {}
    return {"title": row[0], "records": row[1], "unique": row[2], "roles": roles,
            "login_user": row[4], "fetched_at": row[5], "complete": bool(row[6])}


@_storage_step
def load_users_with_meta(doc_key: str, limit: int = 5000,
                         path=None, *, view=None, legacy_unbound=False) -> tuple[list[dict], int, dict]:
    """在一次读快照中取得当前成员、总数与元数据。"""
    _read_limits(limit)
    with history_store.reader("members", doc_key, view=view, path=path,
                              legacy_unbound=legacy_unbound) as conn:
        if conn is None:
            return [], 0, {"storage_mode": "legacy-unbound"}
        users, total = _read_users(conn, doc_key, limit)
        meta_info = _read_meta(conn, doc_key)
        meta_info["storage_mode"] = "legacy-unbound" if legacy_unbound else "account-generation"
        if view is not None:
            meta_info["generation"] = view.generation
        return users, total, meta_info


@_storage_step
def meta(doc_key: str, path=None, *, view=None, legacy_unbound=False) -> dict:
    return load_users_with_meta(doc_key, limit=0, path=path, view=view,
                                legacy_unbound=legacy_unbound)[2]


# ==================== 导出 ====================

@_storage_step
def export_excel(doc_key: str, doc_name: str, path=None, target=None, *,
                 view=None, legacy_unbound=False) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    if history_store._ACTIVE.get() is not None:
        path = history_store.writer_path("members", doc_key, supplied=path)
        if target is not None or view is not None or legacy_unbound:
            raise RevisionError("成员导出目标无效")
        connection = _connection(path)
        target = history_store.artifact_path("members", "export.xlsx")
    else:
        if target is None:
            raise RevisionError("请明确选择导出目标")
        connection = history_store.reader("members", doc_key, view=view, path=path,
                                           legacy_unbound=legacy_unbound)
    with connection as conn:
        if conn is None:
            raise RevisionError("本地暂无成员名单")
        users, total = _read_users(conn, doc_key, limit=1_000_000)
        meta_info = _read_meta(conn, doc_key)
    target = Path(target)
    _check_active()

    wb = Workbook()
    ws = wb.active
    ws.title = "成员名单"
    head_fill = PatternFill("solid", fgColor="1F2937")
    head_font = Font(color="FFFFFF", bold=True)
    _append(ws, ["昵称", "权限等级", "账号来源", "UID", "企业", "首次出现", "最近出现"])
    for cell in ws[1]:
        _check_active()
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(vertical="center")
    for user in users:
        _check_active()
        _append(ws, [user["name"], user["role"], user["source"], user["uid"],
                   user["corp_name"], user["first_seen"], user["last_seen"]])
    widths = (24, 14, 12, 24, 20, 21, 21)
    for idx, width in enumerate(widths):
        _check_active()
        ws.column_dimensions[chr(65 + idx)].width = width
    ws.freeze_panes = "A2"

    if meta_info:
        info = wb.create_sheet("说明")
        _append(info, ["文档", meta_info.get("title") or doc_name])
        _append(info, ["当前登录账号", meta_info.get("login_user") or ""])
        _append(info, ["接口记录数", meta_info.get("records")])
        _append(info, ["去重后人数", meta_info.get("unique")])
        _append(info, ["权限分布", json.dumps(meta_info.get("roles") or {},
                                            ensure_ascii=False)])
        _append(info, ["拉取时间", meta_info.get("fetched_at")])
        _append(info, ["是否全量", "是" if meta_info.get("complete") else "否（部分页）"])
        info.column_dimensions["A"].width = 16
        info.column_dimensions["B"].width = 48
    _save_workbook(wb, target)
    return target

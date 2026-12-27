"""SQLite DDL → Dolt/MySQL DDL 与元数据合成。

迁移工具与兼容层共用：解析 SQLite CREATE TABLE/INDEX 文本，生成 MySQL DDL；
对运行时动态建表/恢复备份，同时合成与 SQLite 等价的 PRAGMA/索引元数据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from . import dolt_sql as S
from .dolt_sql import Tok, ident, sql_literal, render, tokenize, matching_paren, unquote_ident

COL_CONSTRAINT_WORDS = {
    "PRIMARY", "NOT", "NULL", "UNIQUE", "CHECK", "DEFAULT", "COLLATE",
    "REFERENCES", "GENERATED", "AS", "CONSTRAINT",
}
TABLE_CONSTRAINT_WORDS = {"PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"}
INTEGER_PK_TYPES = {"INTEGER"}


def _sig(tokens: list[Tok], start: int = 0):
    for i in range(start, len(tokens)):
        if tokens[i].kind not in ("ws", "comment"):
            return i
    return None


def _is_word(tok: Tok | None, word: str) -> bool:
    return tok is not None and tok.kind == "word" and tok.text.upper() == word.upper()


def _is_punct(tok: Tok | None, ch: str) -> bool:
    return tok is not None and tok.kind == "punct" and tok.text == ch


def _trim(tokens: list[Tok]) -> list[Tok]:
    a, b = 0, len(tokens)
    while a < b and tokens[a].kind in ("ws", "comment"):
        a += 1
    while b > a and tokens[b - 1].kind in ("ws", "comment"):
        b -= 1
    return tokens[a:b]


def _tokens_text(tokens: list[Tok]) -> str:
    return render(_trim(tokens)).strip()


def _split_top_level(tokens: list[Tok], sep: str = ",") -> list[list[Tok]]:
    parts, cur, depth = [], [], 0
    for t in tokens:
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth -= 1
        if t.kind == "punct" and t.text == sep and depth == 0:
            parts.append(cur)
            cur = []
        else:
            cur.append(t)
    parts.append(cur)
    return parts


def _parse_identifier(tokens: list[Tok], pos: int) -> tuple[str | None, int]:
    """从 sig token 位置解析可能带 schema 前缀的标识符。"""
    t = tokens[pos] if pos < len(tokens) else None
    if t is None or t.kind not in ("word", "backtick", "dquote", "bracket"):
        return None, pos
    name = unquote_ident(t)
    after = pos + 1
    j = _sig(tokens, after)
    if j is not None and _is_punct(tokens[j], "."):
        k = _sig(tokens, j + 1)
        if k is not None and tokens[k].kind in ("word", "backtick", "dquote", "bracket"):
            name = unquote_ident(tokens[k])
            after = k + 1
    return name, after


def _parse_ident_list(tokens: list[Tok]) -> list[str]:
    cols: list[str] = []
    for item in _split_top_level(tokens, ","):
        j = _sig(item, 0)
        if j is None:
            continue
        if item[j].kind in ("word", "backtick", "dquote", "bracket"):
            cols.append(unquote_ident(item[j]))
    return cols


def _parse_key_parts(tokens: list[Tok]) -> list[dict]:
    parts = []
    for item in _split_top_level(tokens, ","):
        item = _trim(item)
        if not item:
            continue
        sig = [t for t in item if t.kind not in ("ws", "comment")]
        if not sig:
            continue
        col = None
        if sig[0].kind in ("word", "backtick", "dquote", "bracket"):
            col = unquote_ident(sig[0])
        collate_nocase = any(
            i + 1 < len(sig) and _is_word(sig[i], "COLLATE") and _is_word(sig[i + 1], "NOCASE")
            for i in range(len(sig))
        )
        collate_bin = any(
            i + 1 < len(sig) and _is_word(sig[i], "COLLATE") and _is_word(sig[i + 1], "BINARY")
            for i in range(len(sig))
        )
        parts.append({
            "tokens": item,
            "column": col,
            "collate_nocase": collate_nocase,
            "collate_bin": collate_bin,
            "is_expression": sig[0].kind == "punct" and sig[0].text == "(" or (
                len(sig) >= 2 and sig[0].kind == "word" and _is_punct(sig[1], "(")
            ),
        })
    return parts


def _parse_reference(tokens: list[Tok], start: int) -> tuple[dict | None, int]:
    tokens_len = len(tokens)
    j = _sig(tokens, start)
    if j is None or tokens[j].kind not in ("word", "backtick", "dquote", "bracket"):
        return None, start
    ref_table, after = _parse_identifier(tokens, j)
    ref_cols: list[str] = []
    k = _sig(tokens, after)
    if k is not None and _is_punct(tokens[k], "("):
        try:
            close = matching_paren(tokens, k)
        except ValueError:
            close = k
        ref_cols = _parse_ident_list(tokens[k + 1:close])
        after = close + 1
    on_delete = on_update = ""
    # 解析 ON DELETE / ON UPDATE actions
    idx = after
    while True:
        q = _sig(tokens, idx)
        if q is None:
            break
        if _is_word(tokens[q], "ON"):
            q2 = _sig(tokens, q + 1)
            if q2 is not None and tokens[q2].kind == "word" and tokens[q2].text.upper() in ("DELETE", "UPDATE"):
                which = tokens[q2].text.upper()
                q3 = _sig(tokens, q2 + 1)
                action_words = []
                if q3 is not None and tokens[q3].kind == "word":
                    w1 = tokens[q3].text.upper()
                    action_words.append(w1)
                    q4 = _sig(tokens, q3 + 1)
                    if w1 == "SET" and q4 is not None and tokens[q4].kind == "word" and tokens[q4].text.upper() in ("NULL", "DEFAULT"):
                        action_words.append(tokens[q4].text.upper())
                        idx = q4 + 1
                    else:
                        idx = q3 + 1
                    action = " ".join(action_words)
                    if which == "DELETE":
                        on_delete = action
                    else:
                        on_update = action
                    continue
        break
    return {
        "ref_table": ref_table,
        "ref_cols": ref_cols,
        "on_delete": on_delete,
        "on_update": on_update,
    }, idx


def _consume_default_expr(tokens: list[Tok], q: int) -> tuple[int, list[Tok]]:
    tok = tokens[q]
    if _is_punct(tok, "("):
        close = matching_paren(tokens, q)
        return close + 1, tokens[q:close + 1]
    if tok.kind in ("string", "dquote", "number"):
        return q + 1, tokens[q:q + 1]
    if tok.kind == "punct" and tok.text in ("+", "-"):
        q2 = _sig(tokens, q + 1)
        if q2 is not None:
            return q2 + 1, tokens[q:q2 + 1]
        return q + 1, tokens[q:q + 1]
    if tok.kind == "word":
        q2 = _sig(tokens, q + 1)
        if q2 is not None and _is_punct(tokens[q2], "("):
            close = matching_paren(tokens, q2)
            return close + 1, tokens[q:close + 1]
        return q + 1, tokens[q:q + 1]
    return q + 1, tokens[q:q + 1]


@dataclass
class ColumnDef:
    name: str
    raw_type: str = ""
    notnull: bool = False
    default_tokens: list[Tok] | None = None
    pk: int = 0
    unique: bool = False
    autoincrement_keyword: bool = False
    auto_increment: bool = False
    collation: str = ""
    checks: list[list[Tok]] = field(default_factory=list)
    fks: list[dict] = field(default_factory=list)


@dataclass
class TableDef:
    name: str
    if_not_exists: bool = False
    columns: list[ColumnDef] = field(default_factory=list)
    primary: list[str] = field(default_factory=list)
    unique_constraints: list[dict] = field(default_factory=list)
    checks: list[list[Tok]] = field(default_factory=list)
    fks: list[dict] = field(default_factory=list)
    without_rowid: bool = False
    original_sql: str = ""
    sqlite_autoincrement: bool = False

    def column(self, name: str) -> ColumnDef | None:
        low = name.lower()
        for c in self.columns:
            if c.name.lower() == low:
                return c
        return None


def _parse_column(segment: list[Tok]) -> ColumnDef:
    contents = _trim(segment)
    sig = [i for i, t in enumerate(contents) if t.kind not in ("ws", "comment")]
    if not sig:
        raise ValueError("空列定义")
    name_tok = contents[sig[0]]
    if name_tok.kind not in ("word", "backtick", "dquote", "bracket"):
        raise ValueError(f"无法识别的列名：{name_tok.text}")
    col = ColumnDef(name=unquote_ident(name_tok))
    # 找声明类型结束位置
    type_end = len(contents)
    depth = 0
    for i in range(sig[0] + 1, len(contents)):
        t = contents[i]
        if _is_punct(t, "("):
            depth += 1
            continue
        if _is_punct(t, ")"):
            depth -= 1
            continue
        if depth == 0 and t.kind == "word" and t.text.upper() in COL_CONSTRAINT_WORDS:
            type_end = i
            break
    type_tokens = contents[sig[0] + 1:type_end]
    col.raw_type = render(_trim(type_tokens)).strip()
    rest = contents[type_end:]
    p = 0
    n = len(rest)
    while p < n:
        ws = _sig(rest, p)
        if ws is None:
            break
        tok = rest[ws]
        if tok.kind != "word":
            p = ws + 1
            continue
        low = tok.text.lower()
        if low == "constraint":
            q = _sig(rest, ws + 1)
            if q is not None:
                _, after = _parse_identifier(rest, q)
                p = after
            else:
                p = ws + 1
            continue
        if low == "primary":
            q = _sig(rest, ws + 1)
            if q is not None and _is_word(rest[q], "KEY"):
                # 列级主键
                col.pk = 1
                # 扫描紧随其后的 ON CONFLICT / ASC / DESC / AUTOINCREMENT
                k = q + 1
                while True:
                    kk = _sig(rest, k)
                    if kk is None:
                        k = n
                        break
                    wt = rest[kk]
                    if wt.kind == "word" and wt.text.upper() == "ON":
                        k2 = _sig(rest, kk + 1)
                        if k2 is not None and _is_word(rest[k2], "CONFLICT"):
                            k3 = _sig(rest, k2 + 1)
                            if k3 is not None and rest[k3].kind == "word":
                                k = k3 + 1
                                continue
                    if wt.kind == "word" and wt.text.upper() == "AUTOINCREMENT":
                        col.autoincrement_keyword = True
                        k = kk + 1
                        continue
                    if wt.kind == "word" and wt.text.upper() in ("ASC", "DESC"):
                        k = kk + 1
                        continue
                    k = kk
                    break
                p = k
                continue
        if low == "not":
            q = _sig(rest, ws + 1)
            if q is not None and _is_word(rest[q], "NULL"):
                col.notnull = True
                p = q + 1
                # skip ON CONFLICT ...
                k = _sig(rest, p)
                if k is not None and _is_word(rest[k], "ON"):
                    k2 = _sig(rest, k + 1)
                    if k2 is not None and _is_word(rest[k2], "CONFLICT"):
                        k3 = _sig(rest, k2 + 1)
                        if k3 is not None and rest[k3].kind == "word":
                            p = k3 + 1
                            continue
                continue
        if low == "null":
            p = ws + 1
            continue
        if low == "unique":
            col.unique = True
            p = ws + 1
            k = _sig(rest, p)
            if k is not None and _is_word(rest[k], "ON"):
                k2 = _sig(rest, k + 1)
                if k2 is not None and _is_word(rest[k2], "CONFLICT"):
                    k3 = _sig(rest, k2 + 1)
                    if k3 is not None and rest[k3].kind == "word":
                        p = k3 + 1
            continue
        if low == "check":
            q = _sig(rest, ws + 1)
            if q is not None and _is_punct(rest[q], "("):
                close = matching_paren(rest, q)
                col.checks.append(rest[q + 1:close])
                p = close + 1
                continue
            p = ws + 1
            continue
        if low == "default":
            q = _sig(rest, ws + 1)
            if q is not None:
                after, toks = _consume_default_expr(rest, q)
                col.default_tokens = toks
                p = after
                continue
            p = ws + 1
            continue
        if low == "collate":
            q = _sig(rest, ws + 1)
            if q is not None:
                col.collation = unquote_ident(rest[q])
                p = q + 1
                continue
            p = ws + 1
            continue
        if low == "references":
            q = _sig(rest, ws + 1)
            if q is not None:
                fk, after = _parse_reference(rest, q)
                if fk is not None:
                    fk["cols"] = [col.name]
                    col.fks.append(fk)
                p = after
                continue
            p = ws + 1
            continue
        if low in ("generated", "as"):
            break
        p = ws + 1
    return col


def parse_create_table(sql: str) -> TableDef:
    tokens = tokenize(sql)
    sig = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
    if not sig or not _is_word(tokens[sig[0]], "CREATE"):
        raise ValueError("不是 CREATE 语句")
    p = 1
    if p < len(sig) and tokens[sig[p]].kind == "word" and tokens[sig[p]].text.upper() in ("TEMP", "TEMPORARY"):
        p += 1
    if p >= len(sig) or not _is_word(tokens[sig[p]], "TABLE"):
        raise ValueError("不是 CREATE TABLE 语句")
    p += 1
    if_not_exists = False
    if p + 2 < len(sig) and _is_word(tokens[sig[p]], "IF") and _is_word(tokens[sig[p + 1]], "NOT") and _is_word(tokens[sig[p + 2]], "EXISTS"):
        if_not_exists = True
        p += 3
    name, _ = _parse_identifier(tokens, sig[p])
    if not name:
        raise ValueError("缺少表名")
    open_pos = None
    for q in sig[p:]:
        if _is_punct(tokens[q], "("):
            open_pos = q
            break
    if open_pos is None:
        raise ValueError("缺少 CREATE TABLE 列定义")
    close_pos = matching_paren(tokens, open_pos)
    body = tokens[open_pos + 1:close_pos]
    trailing = tokens[close_pos + 1:]
    tdef = TableDef(name=name, if_not_exists=if_not_exists)
    tdef.without_rowid = any(_is_word(t, "WITHOUT") for t in trailing) and any(_is_word(t, "ROWID") for t in trailing)
    segments = [seg for seg in _split_top_level(body, ",") if _trim(seg)]
    table_primary: list[str] = []
    table_uniques: list[dict] = []
    for seg in segments:
        seg = _trim(seg)
        first_idx = _sig(seg, 0)
        if first_idx is None:
            continue
        first = seg[first_idx]
        is_table_constraint = first.kind == "word" and first.text.upper() in TABLE_CONSTRAINT_WORDS
        constraint_name = None
        if _is_word(first, "CONSTRAINT"):
            cname_i = _sig(seg, first_idx + 1)
            if cname_i is not None:
                constraint_name = unquote_ident(seg[cname_i])
                kw_i = _sig(seg, cname_i + 1)
                if kw_i is not None and seg[kw_i].kind == "word" and seg[kw_i].text.upper() in TABLE_CONSTRAINT_WORDS:
                    first_idx = kw_i
                    first = seg[first_idx]
                else:
                    is_table_constraint = False
        if not is_table_constraint:
            tdef.columns.append(_parse_column(seg))
            continue
        kw = first.text.upper()
        if kw == "PRIMARY":
            q = _sig(seg, first_idx + 1)
            if q is not None and _is_word(seg[q], "KEY"):
                q2 = _sig(seg, q + 1)
                if q2 is not None and _is_punct(seg[q2], "("):
                    close = matching_paren(seg, q2)
                    table_primary = _parse_ident_list(seg[q2 + 1:close])
                    if any(_is_word(t, "AUTOINCREMENT") for t in seg[q2 + 1:close]):
                        tdef.sqlite_autoincrement = True
                        for cname in table_primary:
                            c = tdef.column(cname)
                            if c:
                                c.autoincrement_keyword = True
            continue
        if kw == "UNIQUE":
            q = _sig(seg, first_idx + 1)
            if q is not None and _is_punct(seg[q], "("):
                close = matching_paren(seg, q)
                cols = _parse_ident_list(seg[q + 1:close])
                if cols:
                    table_uniques.append({"name": constraint_name, "cols": cols})
            continue
        if kw == "CHECK":
            q = _sig(seg, first_idx + 1)
            if q is not None and _is_punct(seg[q], "("):
                close = matching_paren(seg, q)
                tdef.checks.append(seg[q + 1:close])
            continue
        if kw == "FOREIGN":
            q = _sig(seg, first_idx + 1)
            if q is not None and _is_word(seg[q], "KEY"):
                q2 = _sig(seg, q + 1)
                if q2 is not None and _is_punct(seg[q2], "("):
                    close = matching_paren(seg, q2)
                    cols = _parse_ident_list(seg[q2 + 1:close])
                    r = _sig(seg, close + 1)
                    if r is not None and _is_word(seg[r], "REFERENCES"):
                        fk, _ = _parse_reference(seg, r + 1)
                        if fk is not None:
                            fk["cols"] = cols
                            tdef.fks.append(fk)
            continue
    # PK 顺序与位置
    if table_primary:
        primary = table_primary
    else:
        primary = [c.name for c in tdef.columns if c.pk]
    tdef.primary = primary
    for i, c in enumerate(tdef.columns):
        c.pk = 0
    for pos, cname in enumerate(primary, 1):
        c = tdef.column(cname)
        if c:
            c.pk = pos
        else:
            raise ValueError(f"PRIMARY KEY 引用了不存在的列：{cname}")
    tdef.unique_constraints = table_uniques
    # 列级唯一约束并入 unique_constraints（放在表级约束之前以近似 SQLite 顺序）
    col_uniques = []
    for c in tdef.columns:
        if c.unique:
            col_uniques.append({"name": None, "cols": [c.name]})
    # 去重（列级 + 表级同列）
    seen = set()
    merged = []
    for item in col_uniques + tdef.unique_constraints:
        key = tuple(x.lower() for x in item["cols"])
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    tdef.unique_constraints = merged
    # CHECK
    for c in tdef.columns:
        for chk in c.checks:
            tdef.checks.append(chk)
    # FK（列级在前，表级在后；去重）
    all_fks = []
    for c in tdef.columns:
        all_fks.extend(c.fks)
    all_fks.extend(tdef.fks)
    seen_fk = set()
    fks = []
    for fk in all_fks:
        key = (tuple(x.lower() for x in fk.get("cols") or []), (fk.get("ref_table") or "").lower(), tuple(x.lower() for x in fk.get("ref_cols") or []))
        if key in seen_fk:
            continue
        seen_fk.add(key)
        fks.append(fk)
    tdef.fks = fks
    # 单 INTEGER PRIMARY KEY 自动生成/自增（SQLite rowid 别名）
    if len(primary) == 1:
        c = tdef.column(primary[0])
        if c and c.raw_type.strip().upper() in INTEGER_PK_TYPES:
            c.auto_increment = True
        if c and c.autoincrement_keyword:
            tdef.sqlite_autoincrement = True
    for c in tdef.columns:
        if c.autoincrement_keyword:
            tdef.sqlite_autoincrement = True
        if c.autoincrement_keyword and len(primary) == 1 and c.name.lower() == primary[0].lower():
            c.auto_increment = True
    # 保存原始 SQL（SQLite 会去掉 IF NOT EXISTS）
    orig_tokens = _strip_if_not_exists_from_create(tokens)
    tdef.original_sql = _tokens_text(orig_tokens)
    return tdef


def _strip_if_not_exists_from_create(tokens: list[Tok]) -> list[Tok]:
    out = list(tokens)
    sig = [i for i, t in enumerate(out) if t.kind not in ("ws", "comment")]
    for idx_pos in range(len(sig) - 2):
        i1, i2, i3 = sig[idx_pos], sig[idx_pos + 1], sig[idx_pos + 2]
        if (_is_word(out[i1], "IF") and _is_word(out[i2], "NOT") and _is_word(out[i3], "EXISTS")):
            # 仅移除 CREATE ... 后的 IF NOT EXISTS
            out[i1] = Tok("ws", "")
            out[i2] = Tok("ws", "")
            out[i3] = Tok("ws", "")
            break
    while out and out[-1].kind in ("ws", "comment"):
        out.pop()
    if out and _is_punct(out[-1], ";"):
        out.pop()
    return out


def parse_create_index(sql: str) -> dict:
    tokens = tokenize(sql)
    sig = [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]
    p = 0
    if p >= len(sig) or not _is_word(tokens[sig[p]], "CREATE"):
        raise ValueError("不是 CREATE 语句")
    p += 1
    unique = False
    if p < len(sig) and _is_word(tokens[sig[p]], "UNIQUE"):
        unique = True
        p += 1
    if p >= len(sig) or not _is_word(tokens[sig[p]], "INDEX"):
        raise ValueError("不是 CREATE INDEX 语句")
    p += 1
    if_not_exists = False
    if p + 2 < len(sig) and _is_word(tokens[sig[p]], "IF") and _is_word(tokens[sig[p + 1]], "NOT") and _is_word(tokens[sig[p + 2]], "EXISTS"):
        if_not_exists = True
        p += 3
    name, _ = _parse_identifier(tokens, sig[p])
    p += 1
    if p >= len(sig) or not _is_word(tokens[sig[p]], "ON"):
        raise ValueError("CREATE INDEX 缺少 ON")
    p += 1
    table, _ = _parse_identifier(tokens, sig[p])
    p += 1
    key_parts_tokens: list[Tok] = []
    where_tokens: list[Tok] = []
    if p < len(sig) and _is_punct(tokens[sig[p]], "("):
        open_pos = sig[p]
        close_pos = matching_paren(tokens, open_pos)
        key_parts_tokens = tokens[open_pos + 1:close_pos]
        after = close_pos + 1
        w = _sig(tokens, after)
        if w is not None and _is_word(tokens[w], "WHERE"):
            where_tokens = tokens[w + 1:]
    parts = _parse_key_parts(key_parts_tokens)
    # 去掉原始 sql 里的 IF NOT EXISTS
    orig = _strip_if_not_exists_from_create(tokens)
    # 若是 CREATE UNIQUE INDEX ... 前面没有 IF NOT EXISTS，原 _strip 也能处理
    return {
        "name": name,
        "table": table,
        "unique": unique,
        "if_not_exists": if_not_exists,
        "parts": parts,
        "where_tokens": where_tokens,
        "original_sql": _tokens_text(orig),
    }


def sqlite_type_category(raw_type: str, inferred: str | None = None) -> str:
    t = (raw_type or "").strip().upper()
    if not t:
        return inferred or "text"
    if "INT" in t:
        return "integer"
    if any(x in t for x in ("CHAR", "CLOB", "TEXT")):
        return "text"
    if "BLOB" in t or "BINARY" in t:
        return "blob"
    if any(x in t for x in ("REAL", "FLOA", "DOUB")):
        return "real"
    if any(x in t for x in ("NUM", "DEC")):
        return inferred if inferred in ("integer", "real") else "real"
    if "BOOL" in t:
        return "integer"
    # DATE/DATETIME 在 SQLite 中按 TEXT/NUMERIC 存储；本项目均按文本读写
    return "text"


def _mysql_type_for(col: ColumnDef, table: str, *, indexed: bool, max_lengths: dict, inferred_types: dict) -> str:
    raw = (col.raw_type or "").strip()
    up = raw.upper()
    cat = sqlite_type_category(raw, inferred_types.get((table.lower(), col.name.lower())))
    if "BOOL" in up:
        return "BIGINT"
    if cat == "integer":
        return "BIGINT"
    if cat == "real":
        return "DOUBLE"
    if cat == "blob":
        return "LONGBLOB"
    if indexed:
        maxlen = int(max_lengths.get((table.lower(), col.name.lower()), 0) or 0)
        # 选择能容纳现有数据且满足 InnoDB/Dolt 键长限制的长度
        candidates = [32, 64, 128, 191, 255, 512]
        if maxlen > 0:
            need = maxlen + 4
            chosen = next((c for c in candidates if c >= need), None)
            if chosen is None:
                raise ValueError(f"索引文本列过长：{table}.{col.name} 最大长度 {maxlen}")
        else:
            chosen = 255
        return f"VARCHAR({chosen})"
    return "LONGTEXT"


def _default_mysql_clause(col: ColumnDef, mysql_type: str) -> str:
    if not col.default_tokens:
        return ""
    toks = _trim(col.default_tokens)
    sig = [t for t in toks if t.kind not in ("ws", "comment")]
    if not sig:
        return ""
    expr: str
    is_text_column = mysql_type.startswith("LONG") or mysql_type.startswith("TEXT") or mysql_type.startswith("BLOB")
    if len(sig) == 1 and sig[0].kind in ("string", "dquote"):
        val = sig[0].value if sig[0].value is not None else sig[0].text[1:-1]
        lit = sql_literal(val)
        if is_text_column:
            return f"DEFAULT ({lit})"
        return f"DEFAULT {lit}"
    if len(sig) == 1:
        t = sig[0]
        if t.kind == "number":
            return f"DEFAULT {t.text}"
        if t.kind == "word":
            low = t.text.lower()
            if low == "null":
                return "DEFAULT NULL"
            if low == "true":
                return "DEFAULT 1"
            if low == "false":
                return "DEFAULT 0"
            if low in ("current_timestamp", "current_date", "current_time"):
                return f"DEFAULT {t.text.upper()}"
            return f"DEFAULT {t.text}"
    if len(sig) == 2 and sig[0].kind == "punct" and sig[0].text in ("+", "-") and sig[1].kind == "number":
        return f"DEFAULT {sig[0].text}{sig[1].text}"
    # 表达式默认值（含括号/函数调用）
    try:
        translated = S.translate_tokens(toks, S.DefaultContext())
        expr = render(translated).strip()
    except Exception:
        expr = render(toks).strip()
    if expr.startswith("(") and expr.endswith(")"):
        return f"DEFAULT {expr}"
    return f"DEFAULT ({expr})"


def _translate_expr(tokens: list[Tok]) -> str:
    try:
        return render(S.translate_tokens(tokens, S.DefaultContext())).strip()
    except Exception:
        return render(tokens).strip()


def _fk_sql(fk: dict, table_defs: dict[str, TableDef] | None, known_tables: set[str] | None) -> str | None:
    ref_table = fk.get("ref_table")
    if not ref_table:
        return None
    if known_tables is not None and ref_table.lower() not in {x.lower() for x in known_tables}:
        return None
    ref_cols = list(fk.get("ref_cols") or [])
    if not ref_cols and table_defs:
        ref_def = None
        for k, v in table_defs.items():
            if k.lower() == ref_table.lower():
                ref_def = v
                break
        if ref_def is not None:
            ref_cols = list(ref_def.primary)
    if not ref_cols:
        # MySQL 外键必须写 referenced columns
        return None
    cols = " , ".join(ident(c) for c in fk.get("cols") or [])
    rcols = " , ".join(ident(c) for c in ref_cols)
    clause = f"FOREIGN KEY ({cols}) REFERENCES {ident(ref_table)} ({rcols})"
    if fk.get("on_delete"):
        clause += f" ON DELETE {fk['on_delete']}"
    if fk.get("on_update"):
        clause += f" ON UPDATE {fk['on_update']}"
    return clause


def build_mysql_create(
    tdef: TableDef,
    *,
    indexed_columns: set[tuple[str, str]] | None = None,
    max_lengths: dict | None = None,
    inferred_types: dict | None = None,
    hidden_rowid: bool = False,
    known_tables: set[str] | None = None,
    table_defs: dict[str, TableDef] | None = None,
) -> tuple[str, dict]:
    indexed_columns = indexed_columns or set()
    max_lengths = max_lengths or {}
    inferred_types = inferred_types or {}
    tkey = tdef.name.lower()
    lines: list[str] = []
    mysql_types: dict[str, str] = {}
    for col in tdef.columns:
        indexed = (tkey, col.name.lower()) in indexed_columns or bool(col.pk) or col.unique
        mysql_type = _mysql_type_for(
            col, tdef.name, indexed=indexed, max_lengths=max_lengths, inferred_types=inferred_types,
        )
        mysql_types[col.name.lower()] = mysql_type
        parts = [ident(col.name), mysql_type]
        if col.collation and col.collation.lower() == "nocase" and mysql_type.startswith(("VARCHAR", "LONG", "TEXT")):
            parts.append("COLLATE utf8mb4_0900_ai_ci")
        if col.notnull or col.auto_increment:
            parts.append("NOT NULL")
        if col.auto_increment:
            parts.append("AUTO_INCREMENT")
        elif col.default_tokens:
            clause = _default_mysql_clause(col, mysql_type)
            if clause:
                parts.append(clause)
        lines.append(" ".join(parts))
    if hidden_rowid:
        lines.append("`__dolt_rowid` BIGINT AUTO_INCREMENT INVISIBLE UNIQUE")
    if tdef.primary:
        lines.append("PRIMARY KEY (" + ", ".join(ident(c) for c in tdef.primary) + ")")
    for i, uq in enumerate(tdef.unique_constraints, 1):
        cols = uq.get("cols") or []
        if not cols:
            continue
        name = f"uq_{tdef.name}_{i}"
        name = name[:60]
        lines.append(f"UNIQUE KEY {ident(name)} (" + ", ".join(ident(c) for c in cols) + ")")
    for chk in tdef.checks:
        expr = _translate_expr(chk)
        if expr:
            lines.append(f"CHECK ({expr})")
    for i, fk in enumerate(tdef.fks, 1):
        clause = _fk_sql(fk, table_defs, known_tables)
        if clause:
            fkname = f"fk_{tdef.name}_{i}"[:60]
            lines.append(f"CONSTRAINT {ident(fkname)} {clause}")
    ddl = f"CREATE TABLE {'IF NOT EXISTS ' if tdef.if_not_exists else ''}{ident(tdef.name)} (\n  " + ",\n  ".join(lines) + "\n)"
    return ddl, {"mysql_types": mysql_types}


def default_raw_text(col: ColumnDef) -> str | None:
    if not col.default_tokens:
        return None
    return render(col.default_tokens).strip()


def infer_column_types_from_sample(rows: Iterable[tuple], tdef: TableDef) -> dict[tuple[str, str], str]:
    """根据少量样本推断无声明类型列在 SQLite 中实际值的 typeof 类别。"""
    result: dict[tuple[str, str], str] = {}
    for col in tdef.columns:
        if (col.raw_type or "").strip():
            continue
        result[(tdef.name.lower(), col.name.lower())] = "text"
    return result


def build_sqlite_metadata(
    tdef: TableDef,
    *,
    inferred_types: dict | None = None,
    hidden_rowid: bool = False,
) -> dict:
    """为运行时新建表合成 SQLite 兼容元数据。"""
    inferred_types = inferred_types or {}
    col_names = [c.name for c in tdef.columns]
    col_index = {name.lower(): i for i, name in enumerate(col_names)}
    table_info = []
    table_xinfo = []
    for i, col in enumerate(tdef.columns):
        dflt = default_raw_text(col)
        row = [i, col.name, (col.raw_type or "").strip(), 1 if col.notnull else 0, dflt, col.pk]
        table_info.append(row)
        table_xinfo.append(row + [0])
    primary = list(tdef.primary)
    primary_is_rowid = False
    if len(primary) == 1:
        c = tdef.column(primary[0])
        if c and (c.raw_type or "").strip().upper() in INTEGER_PK_TYPES:
            primary_is_rowid = True
    master_rows = []
    index_list = []
    index_info_map: dict[str, list[list]] = {}
    auto_n = 0
    seq = 0
    if primary and not primary_is_rowid:
        auto_n += 1
        iname = f"sqlite_autoindex_{tdef.name}_{auto_n}"
        master_rows.append(["index", iname, tdef.name, 0, None])
        index_list.append([seq, iname, 1, "pk", 0])
        seq += 1
        index_info_map[iname] = [[j, col_index.get(cn.lower(), -2), cn] for j, cn in enumerate(primary)]
    for uq in tdef.unique_constraints:
        cols = uq.get("cols") or []
        if not cols:
            continue
        auto_n += 1
        iname = f"sqlite_autoindex_{tdef.name}_{auto_n}"
        master_rows.append(["index", iname, tdef.name, 0, None])
        index_list.append([seq, iname, 1, "u", 0])
        seq += 1
        index_info_map[iname] = [[j, col_index.get(cn.lower(), -2), cn] for j, cn in enumerate(cols)]
    inferred = {}
    for col in tdef.columns:
        inferred[col.name.lower()] = sqlite_type_category(
            col.raw_type, inferred_types.get((tdef.name.lower(), col.name.lower()))
        )
    rowid_map = {}
    if hidden_rowid:
        rowid_map[tdef.name.lower()] = "__dolt_rowid"
    elif primary and primary_is_rowid and primary:
        rowid_map[tdef.name.lower()] = primary[0]
    return {
        "table_info": table_info,
        "table_xinfo": table_xinfo,
        "index_list": index_list,
        "index_info": index_info_map,
        "master_index_rows": master_rows,
        "inferred_types": inferred,
        "rowid_map": rowid_map,
        "sqlite_autoincrement": bool(tdef.sqlite_autoincrement),
    }


def _is_not_null_where(where_tokens: list[Tok]) -> str | None:
    sig = [t for t in where_tokens if t.kind not in ("ws", "comment")]
    if len(sig) == 4 and sig[0].kind in ("word", "backtick", "dquote", "bracket") \
            and _is_word(sig[1], "IS") and _is_word(sig[2], "NOT") and _is_word(sig[3], "NULL"):
        return unquote_ident(sig[0])
    return None


def build_mysql_index(
    idx: dict,
    *,
    table_info: list[list],
    mysql_types: dict[str, str],
) -> dict:
    """把 parse_create_index 结果转为 MySQL 索引 DDL 与元信息。"""
    parts = idx.get("parts") or []
    if not parts:
        raise ValueError("索引缺少列")
    where_tokens = _trim(idx.get("where_tokens") or [])
    unique = bool(idx.get("unique"))
    partial = bool(where_tokens)
    col_index = {str(row[1]).lower(): int(row[0]) for row in table_info}
    index_info_rows: list[list] = []
    key_sql_parts: list[str] = []
    if where_tokens:
        nn_col = _is_not_null_where(where_tokens)
        if nn_col and nn_col.lower() in { (p.get("column") or "").lower() for p in parts }:
            # SQLite 部分唯一索引 WHERE col IS NOT NULL → MySQL 普通唯一索引允许多个 NULL
            partial_meta = True
            for i, part in enumerate(parts):
                col = part.get("column")
                if not col:
                    raise ValueError("不支持的复杂部分索引")
                mtype = mysql_types.get(col.lower(), "")
                if mtype.startswith(("LONG", "TEXT", "BLOB")):
                    raise ValueError(f"唯一索引列 {col} 为长文本类型，无法建立唯一索引")
                key_sql_parts.append(ident(col) + (" COLLATE utf8mb4_0900_ai_ci" if part.get("collate_nocase") else ""))
                index_info_rows.append([i, col_index.get(col.lower(), -2), col])
        else:
            if len(parts) != 1:
                raise ValueError("仅支持单列部分索引改写")
            partial_meta = True
            part = parts[0]
            col = part.get("column")
            where_sql = _translate_expr(where_tokens)
            if col:
                key_expr = f"LOWER({ident(col)})" if part.get("collate_nocase") else ident(col)
                index_info_rows.append([0, -2, None])
            else:
                key_sql_tokens = _trim(part.get("tokens") or [])
                if key_sql_tokens and _is_punct(key_sql_tokens[0], "(") and _is_punct(key_sql_tokens[-1], ")"):
                    key_sql_tokens = key_sql_tokens[1:-1]
                key_expr = _translate_expr(key_sql_tokens)
                index_info_rows.append([0, -2, None])
            key_sql_parts.append(f"(CASE WHEN ({where_sql}) THEN {key_expr} ELSE NULL END)")
    else:
        partial_meta = False
        for i, part in enumerate(parts):
            col = part.get("column")
            if col and not part.get("is_expression"):
                mtype = mysql_types.get(col.lower(), "")
                if mtype.startswith(("LONG", "TEXT", "BLOB")):
                    if unique:
                        raise ValueError(f"唯一索引列 {col} 为长文本类型，无法建立唯一索引")
                    key_sql = f"{ident(col)}(191)"
                else:
                    key_sql = ident(col) + (" COLLATE utf8mb4_0900_ai_ci" if part.get("collate_nocase") else "")
                key_sql_parts.append(key_sql)
                index_info_rows.append([i, col_index.get(col.lower(), -2), col])
            else:
                key_tokens = _trim(part.get("tokens") or [])
                if key_tokens and _is_punct(key_tokens[0], "(") and _is_punct(key_tokens[-1], ")"):
                    key_tokens = key_tokens[1:-1]
                expr = _translate_expr(key_tokens)
                if part.get("collate_nocase"):
                    expr = f"({expr} COLLATE utf8mb4_0900_ai_ci)"
                key_sql_parts.append(f"({expr})")
                index_info_rows.append([i, -2, None])
    keys_sql = ", ".join(key_sql_parts)
    sql = (
        f"CREATE {'UNIQUE ' if unique else ''}INDEX {ident(idx['name'])} "
        f"ON {ident(idx['table'])} ({keys_sql})"
    )
    return {
        "mysql_sql": sql,
        "index_list_entry": [0, idx["name"], 1 if unique else 0, "c", 1 if partial_meta else 0],
        "index_info_rows": index_info_rows,
        "partial": partial_meta,
    }
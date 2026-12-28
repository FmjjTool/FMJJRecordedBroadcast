"""SQLite SQL → Dolt/MySQL SQL 翻译器（兼容层内部使用）。

只处理本项目实际出现的 SQLite 语法与方言差异；所有改写都基于词法 token，
不会改写单引号字符串内的文本。目标是把大部分 SQLite 查询几乎原样交给 Dolt。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

SQLITE_MASTER_NAMES = {"sqlite_master", "sqlite_schema"}
RESERVED_IDENTIFIERS = {"key", "groups", "cursor", "sql", "vector"}
MYSQL_SAFE_KEYWORDS = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE",
    "GLOB", "BETWEEN", "EXISTS", "CASE", "WHEN", "THEN", "ELSE", "END", "AS",
    "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "ON", "USING", "GROUP",
    "BY", "ORDER", "ASC", "DESC", "HAVING", "LIMIT", "OFFSET", "UNION", "ALL",
    "DISTINCT", "INSERT", "INTO", "VALUES", "UPDATE", "SET", "DELETE", "CREATE",
    "TABLE", "INDEX", "VIEW", "IF", "PRIMARY", "UNIQUE", "CHECK", "DEFAULT",
    "REFERENCES", "FOREIGN", "CONSTRAINT", "COLLATE", "CAST", "OVER", "PARTITION",
    "ROWS", "RANGE", "PRECEDING", "FOLLOWING", "CURRENT", "ROW", "REPLACE",
    "IGNORE", "CONFLICT", "DO", "NOTHING", "EXCLUDED", "BEGIN", "COMMIT",
    "ROLLBACK", "PRAGMA", "VACUUM", "ANALYZE", "WITH", "RECURSIVE", "TRUE",
    "FALSE", "INT", "INTEGER", "TEXT", "REAL", "BLOB", "NUMERIC", "VARCHAR",
    "CHAR", "CHARACTER", "VARYING", "BIGINT", "SMALLINT", "TINYINT", "DOUBLE",
    "FLOAT", "DECIMAL", "DATE", "DATETIME", "TIMESTAMP", "TIME", "AUTO_INCREMENT",
    "AUTOINCREMENT", "INVISIBLE", "BINARY", "LOWER", "JSON_TYPE", "JSON_EXTRACT",
}


@dataclass
class Tok:
    kind: str
    text: str
    value: str | None = None

    def lower(self) -> str:
        return self.text.lower()


class BindingError(Exception):
    pass


def tokenize(sql: str) -> list[Tok]:
    out: list[Tok] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            j = i + 1
            while j < n and sql[j].isspace():
                j += 1
            out.append(Tok("ws", sql[i:j]))
            i = j
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i + 2)
            if j < 0:
                j = n
            out.append(Tok("comment", sql[i:j]))
            i = j
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(Tok("comment", sql[i:j]))
            i = j
            continue
        if ch == "'":
            j = i + 1
            val = []
            while j < n:
                c = sql[j]
                if c == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        val.append("'")
                        j += 2
                        continue
                    j += 1
                    break
                val.append(c)
                j += 1
            out.append(Tok("string", sql[i:j], "".join(val)))
            i = j
            continue
        if ch == '"':
            j = i + 1
            val = []
            while j < n:
                c = sql[j]
                if c == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        val.append('"')
                        j += 2
                        continue
                    j += 1
                    break
                val.append(c)
                j += 1
            out.append(Tok("dquote", sql[i:j], "".join(val)))
            i = j
            continue
        if ch == "`":
            j = i + 1
            val = []
            while j < n:
                c = sql[j]
                if c == "`":
                    if j + 1 < n and sql[j + 1] == "`":
                        val.append("`")
                        j += 2
                        continue
                    j += 1
                    break
                val.append(c)
                j += 1
            out.append(Tok("backtick", sql[i:j], "".join(val)))
            i = j
            continue
        if ch == "[":
            j = sql.find("]", i + 1)
            if j >= 0:
                out.append(Tok("bracket", sql[i:j + 1], sql[i + 1:j]))
                i = j + 1
                continue
        if ch == "?":
            out.append(Tok("placeholder", "?"))
            i += 1
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in ".xX_"):
                j += 1
            out.append(Tok("number", sql[i:j], sql[i:j]))
            i = j
            continue
        if ch.isalpha() or ch == "_" or ord(ch) > 127:
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "_$" or ord(sql[j]) > 127):
                j += 1
            out.append(Tok("word", sql[i:j], sql[i:j]))
            i = j
            continue
        two = sql[i:i + 2]
        if two in {"||", "<=", ">=", "<>", "!=", "==", "<<", ">>"}:
            out.append(Tok("punct", two))
            i += 2
            continue
        out.append(Tok("punct", ch))
        i += 1
    return out


def render(tokens: list[Tok]) -> str:
    return "".join(t.text for t in tokens)


def trim_statement(sql: str) -> str:
    toks = tokenize(sql)
    while toks and toks[-1].kind in ("ws", "comment"):
        toks.pop()
    if toks and toks[-1].kind == "punct" and toks[-1].text == ";":
        toks.pop()
    while toks and toks[0].kind in ("ws", "comment"):
        toks.pop(0)
    return render(toks).strip()


def split_statements(sql: str) -> list[str]:
    toks = tokenize(sql)
    parts, cur = [], []
    for t in toks:
        if t.kind == "punct" and t.text == ";":
            stmt = render(cur).strip()
            if stmt:
                parts.append(stmt)
            cur = []
        else:
            cur.append(t)
    tail = render(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def sig_positions(tokens: list[Tok]) -> list[int]:
    return [i for i, t in enumerate(tokens) if t.kind not in ("ws", "comment")]


def next_sig(tokens: list[Tok], start: int) -> int | None:
    for j in range(start, len(tokens)):
        if tokens[j].kind not in ("ws", "comment"):
            return j
    return None


def prev_sig(tokens: list[Tok], start: int) -> int | None:
    for j in range(start, -1, -1):
        if tokens[j].kind not in ("ws", "comment"):
            return j
    return None


def matching_paren(tokens: list[Tok], open_index: int) -> int:
    depth = 0
    for j in range(open_index, len(tokens)):
        t = tokens[j]
        if t.kind == "punct":
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
                if depth == 0:
                    return j
    raise ValueError("括号不匹配的 SQL")


def unquote_ident(tok_or_text) -> str:
    if isinstance(tok_or_text, Tok):
        if tok_or_text.kind == "dquote":
            return tok_or_text.value or ""
        if tok_or_text.kind == "backtick":
            return tok_or_text.value if tok_or_text.value is not None else tok_or_text.text[1:-1]
        if tok_or_text.kind == "bracket":
            return tok_or_text.value or ""
        return tok_or_text.text
    s = str(tok_or_text).strip()
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        return s[1:-1].replace("``", "`")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('""', '"')
    if len(s) >= 2 and s[0] == "[" and s[-1] == "]":
        return s[1:-1]
    return s


def sql_literal(value: str | None) -> str:
    """MySQL 单引号字符串字面量。"""
    if value is None:
        return "NULL"
    s = str(value)
    s = s.replace("\\", "\\\\").replace("'", "\\'")
    s = s.replace("\0", "\\0").replace("\n", "\\n").replace("\r", "\\r").replace("\x1a", "\\Z")
    return "'" + s + "'"


def ident(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def _word(text: str) -> Tok:
    return Tok("word", text, text)


def _punct(text: str) -> Tok:
    return Tok("punct", text)


def _ws(text: str = " ") -> Tok:
    return Tok("ws", text)


def _string(value: str) -> Tok:
    lit = sql_literal(value)
    return Tok("string", lit, value)


class DefaultContext:
    def __init__(self):
        self.local_offset = -time.timezone

    def get_column_type(self, table: str | None, column: str) -> str | None:
        return None

    def get_rowid_target(self, table: str) -> str | None:
        return None


def _convert_tokens_basic(tokens: list[Tok]) -> list[Tok]:
    out: list[Tok] = []
    for t in tokens:
        if t.kind == "comment":
            out.append(Tok("ws", " "))
        elif t.kind == "string" and "\\" in t.text:
            # SQLite 字面量中的反斜杠是普通字符，Dolt 会用它转义后一个字符。
            # 仅处理语句本身（例如 LIKE 的 ESCAPE），绑定参数仍由驱动编码。
            out.append(Tok("string", t.text.replace("\\", "\\\\"), t.value))
        elif t.kind == "dquote":
            val = t.value if t.value is not None else t.text[1:-1]
            if val == "":
                out.append(Tok("string", "''", ""))
            else:
                out.append(Tok("backtick", "`" + val.replace("`", "``") + "`", val))
        elif t.kind == "bracket":
            val = t.value or ""
            out.append(Tok("backtick", "`" + val.replace("`", "``") + "`", val))
        elif t.kind == "word":
            low = t.text.lower()
            if low in SQLITE_MASTER_NAMES:
                out.append(Tok("word", "__sqlite_master", "__sqlite_master"))
            elif low in RESERVED_IDENTIFIERS:
                out.append(Tok("backtick", "`" + t.text + "`", t.text))
            elif low == "isnull":
                out.extend([_word("IS"), _ws(), _word("NULL")])
            elif low == "notnull":
                out.extend([_word("IS"), _ws(), _word("NOT"), _ws(), _word("NULL")])
            else:
                out.append(t)
        elif t.kind == "punct" and t.text == "==":
            out.append(_punct("="))
        else:
            out.append(t)
    return out


def _remove_garbage(tokens: list[Tok]) -> list[Tok]:
    """去掉 SQLite 特有的 NOT INDEXED 等提示。"""
    out: list[Tok] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind == "word" and t.lower() == "not":
            j = next_sig(tokens, i + 1)
            if j is not None and tokens[j].kind == "word" and tokens[j].lower() == "indexed":
                i = j + 1
                continue
        out.append(t)
        i += 1
    return out


def _replace_main_qualifier(tokens: list[Tok]) -> list[Tok]:
    out: list[Tok] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind == "word" and t.lower() == "main":
            j = next_sig(tokens, i + 1)
            if j is not None and tokens[j].kind == "punct" and tokens[j].text == ".":
                k = next_sig(tokens, j + 1)
                if k is not None:
                    # 丢掉 main. 前缀，保留后面的对象名与空白
                    i = k
                    continue
        out.append(t)
        i += 1
    return out


def _replace_collations(tokens: list[Tok]) -> list[Tok]:
    out = []
    for t in tokens:
        if t.kind == "word" and t.lower() == "nocase":
            out.append(Tok("word", "utf8mb4_0900_ai_ci", "utf8mb4_0900_ai_ci"))
        elif t.kind == "word" and t.lower() == "binary":
            # 仅处理 COLLATE BINARY；CAST(... AS BINARY) 由 cast 转换生成，不应再动
            prev = out[-1] if out else None
            if prev is not None and prev.kind == "word" and prev.lower() == "collate":
                out.append(Tok("word", "utf8mb4_0900_bin", "utf8mb4_0900_bin"))
            else:
                out.append(t)
        else:
            out.append(t)
    return out


def _split_args(tokens: list[Tok]) -> list[list[Tok]]:
    args, cur, depth = [], [], 0
    for t in tokens:
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth -= 1
        if t.kind == "punct" and t.text == "," and depth == 0:
            args.append(cur)
            cur = []
        else:
            cur.append(t)
    args.append(cur)
    return args


def _trim_ws(tokens: list[Tok]) -> list[Tok]:
    a, b = 0, len(tokens)
    while a < b and tokens[a].kind in ("ws", "comment"):
        a += 1
    while b > a and tokens[b - 1].kind in ("ws", "comment"):
        b -= 1
    return tokens[a:b]


_DATE_MOD_RE = re.compile(
    r"^([+-]?\d+(?:\.\d+)?)\s*(second|seconds|minute|minutes|hour|hours|day|days)$",
    re.I,
)


def _translate_date_args(name: str, arg_tokens: list[list[Tok]], ctx) -> list[Tok]:
    args = [_trim_ws(a) for a in arg_tokens]
    local_offset = getattr(ctx, "local_offset", -time.timezone)
    original = render([*[x for a in args for x in (a + [_punct(",")])][:-1]])
    if not args or not args[0]:
        # SQLite date()/datetime() 无参：当前 UTC 时间
        if name == "date":
            return tokenize("CAST(UTC_DATE() AS CHAR)")
        return tokenize("CAST(UTC_TIMESTAMP() AS CHAR)")
    modifiers: list[str] = []
    for a in args[1:]:
        if len(a) == 1 and a[0].kind == "string":
            modifiers.append((a[0].value or "").strip().lower())
    if any(m == "unixepoch" for m in modifiers):
        expr_tokens = args[0]
        expr_txt = render(expr_tokens).strip()
        offset = 0
        local = False
        for m in modifiers:
            if m in ("unixepoch", "utc"):
                continue
            if m == "localtime":
                local = True
                continue
            match = _DATE_MOD_RE.match(m)
            if match:
                num = float(match.group(1))
                unit = match.group(2).lower()
                mult = {"second": 1, "seconds": 1, "minute": 60, "minutes": 60,
                        "hour": 3600, "hours": 3600, "day": 86400, "days": 86400}[unit]
                offset += int(round(num * mult))
                continue
            raise ValueError(f"不支持的 SQLite 日期修饰符：{m}")
        if local:
            offset += int(local_offset)
        inner = f"FROM_UNIXTIME(({expr_txt})" + (f" + ({offset})" if offset else "") + ")"
        if name == "date":
            return tokenize(f"CAST(DATE({inner}) AS CHAR)")
        return tokenize(f"CAST({inner} AS CHAR)")
    # 非 unixepoch：按文本日期解析；SQLite date() 支持 ISO-8601（含 T）
    expr_txt = render(args[0]).strip()
    if len(args) == 1:
        if name == "date":
            return tokenize(f"CAST(DATE(SUBSTRING_INDEX(CAST(({expr_txt}) AS CHAR), 'T', 1)) AS CHAR)")
        return tokenize(f"CAST(CAST(SUBSTRING_INDEX(CAST(({expr_txt}) AS CHAR), 'T', 1) AS DATETIME) AS CHAR)")
    # 少见：date('now', ...) 等
    raw_low = expr_txt.strip().strip("'").lower()
    if raw_low == "now":
        if name == "date":
            return tokenize("CAST(UTC_DATE() AS CHAR)")
        return tokenize("CAST(UTC_TIMESTAMP() AS CHAR)")
    if name == "date":
        return tokenize(f"CAST(DATE(SUBSTRING_INDEX(CAST(({expr_txt}) AS CHAR), 'T', 1)) AS CHAR)")
    return tokenize(f"CAST(CAST(SUBSTRING_INDEX(CAST(({expr_txt}) AS CHAR), 'T', 1) AS DATETIME) AS CHAR)")


def _infer_typeof_from_text(inner: list[Tok], ctx) -> str:
    sig = [t for t in inner if t.kind not in ("ws", "comment")]
    if len(sig) == 1 and sig[0].kind in ("word", "backtick", "dquote", "bracket"):
        col = unquote_ident(sig[0])
        typ = ctx.get_column_type(None, col)
        if typ:
            return typ
    if len(sig) == 3 and sig[1].kind == "punct" and sig[1].text == "." and sig[2].kind in ("word", "backtick"):
        table = unquote_ident(sig[0])
        col = unquote_ident(sig[2])
        typ = ctx.get_column_type(table, col)
        if typ:
            return typ
    return "text"


def _transform_paren_functions(tokens: list[Tok], ctx) -> list[Tok]:
    out: list[Tok] = []
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t.kind == "word":
            low = t.lower()
            if low in {"json_extract", "json_type", "typeof", "length", "date", "datetime", "cast", "max", "min"}:
                j = next_sig(tokens, i + 1)
                if j is not None and tokens[j].kind == "punct" and tokens[j].text == "(":
                    try:
                        close = matching_paren(tokens, j)
                    except ValueError:
                        out.append(t)
                        i += 1
                        continue
                    inner = tokens[j + 1:close]
                    if low in {"max", "min"}:
                        # SQLite 单参数是聚合，多参数才是逐行比较。嵌套函数里的逗号不分参。
                        name = t if len(_split_args(inner)) == 1 else _word(
                            "GREATEST" if low == "max" else "LEAST")
                        out.extend((name, _punct("(")))
                        out.extend(_transform_paren_functions(inner, ctx))
                        out.append(_punct(")"))
                    elif low == "json_extract":
                        processed = _transform_paren_functions(inner, ctx)
                        out.extend(tokenize("JSON_UNQUOTE(JSON_EXTRACT("))
                        out.extend(processed)
                        out.append(_punct(")"))
                        out.append(_punct(")"))
                    elif low == "json_type":
                        processed = _transform_paren_functions(inner, ctx)
                        out.extend(tokenize("LOWER(JSON_TYPE("))
                        out.extend(processed)
                        out.append(_punct(")"))
                        out.append(_punct(")"))
                    elif low == "typeof":
                        processed = _trim_ws(_transform_paren_functions(inner, ctx))
                        typ = _infer_typeof_from_text(processed, ctx)
                        expr = render(processed)
                        out.extend(tokenize(
                            f"CASE WHEN ({expr}) IS NULL THEN 'null' ELSE {sql_literal(typ)} END"
                        ))
                    elif low == "length":
                        processed = _transform_paren_functions(inner, ctx)
                        first = next_sig(processed, 0)
                        is_cast = (first is not None and processed[first].kind == "word"
                                   and processed[first].lower() == "cast")
                        out.extend(tokenize("LENGTH" if is_cast else "CHAR_LENGTH"))
                        out.append(_punct("("))
                        out.extend(processed)
                        out.append(_punct(")"))
                    elif low == "cast":
                        processed = _transform_paren_functions(inner, ctx)
                        # 处理 AS BLOB / TEXT / INTEGER / REAL
                        p2: list[Tok] = []
                        k = 0
                        while k < len(processed):
                            tk = processed[k]
                            if (tk.kind == "word" and tk.lower() == "blob"
                                    and p2 and any(x.kind == "word" and x.lower() == "as"
                                                   for x in p2[-6:])):
                                p2.append(_word("BINARY"))
                            elif (tk.kind == "word" and tk.lower() == "text"
                                  and p2 and any(x.kind == "word" and x.lower() == "as"
                                                 for x in p2[-6:])):
                                p2.append(_word("CHAR"))
                            elif (tk.kind == "word" and tk.lower() == "integer"
                                  and p2 and any(x.kind == "word" and x.lower() == "as"
                                                 for x in p2[-6:])):
                                p2.append(_word("SIGNED"))
                            elif (tk.kind == "word" and tk.lower() == "real"
                                  and p2 and any(x.kind == "word" and x.lower() == "as"
                                                 for x in p2[-6:])):
                                p2.append(_word("DOUBLE"))
                            else:
                                p2.append(tk)
                            k += 1
                        out.extend(tokenize("CAST("))
                        out.extend(p2)
                        out.append(_punct(")"))
                    elif low in {"date", "datetime"}:
                        args = _split_args(inner)
                        # 先递归处理每个参数（除纯字面量外）
                        proc_args = [_transform_paren_functions(a, ctx) for a in args]
                        try:
                            out.extend(_translate_date_args(low, proc_args, ctx))
                        except Exception:
                            raise
                    out.append(_ws())
                    i = close + 1
                    continue
        out.append(t)
        i += 1
    return out


def _like_operand_end(tokens: list[Tok], start: int) -> int:
    """返回从 start 开始的 LIKE pattern 表达式的最后一个 token 索引（含）。"""
    depth = 0
    stop_words = {
        "and", "or", "order", "group", "limit", "having", "offset", "escape",
        "union", "when", "then", "else", "end", "where", "on", "as", "join",
        "left", "inner", "outer", "cross",
    }
    last = None
    j = start
    while j < len(tokens):
        t = tokens[j]
        if t.kind in ("ws", "comment"):
            j += 1
            continue
        if t.kind == "punct":
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and t.text == ",":
                break
        if depth == 0 and t.kind == "word" and t.lower() in stop_words:
            break
        last = j
        j += 1
    if last is None:
        return -1
    return last


def _translate_like_glob(tokens: list[Tok]) -> list[Tok]:
    out: list[Tok] = []
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t.kind == "word" and t.lower() in {"like", "glob"}:
            is_glob = t.lower() == "glob"
            start = next_sig(tokens, i + 1)
            if start is None:
                out.append(t)
                i += 1
                continue
            end = _like_operand_end(tokens, start)
            if end < start:
                out.append(t)
                i += 1
                continue
            operand = tokens[start:end + 1]
            if is_glob:
                sig_ops = [x for x in operand if x.kind not in ("ws", "comment")]
                if len(sig_ops) == 1 and sig_ops[0].kind == "string":
                    raw_val = sig_ops[0].value or ""
                    converted = []
                    for ch in raw_val:
                        if ch == "*":
                            converted.append("%")
                        elif ch == "?":
                            converted.append("_")
                        elif ch in "%_\\":
                            converted.append("\\" + ch)
                        else:
                            converted.append(ch)
                    operand = [_string("".join(converted))]
                    collate = "utf8mb4_0900_bin"
                else:
                    # 非字面量 GLOB 无法安全改写；按原样保留会报错，显式指出
                    raise ValueError("不支持的动态 GLOB 表达式")
                keyword = "LIKE"
            else:
                collate = "utf8mb4_0900_ai_ci"
                keyword = "LIKE"
            out.append(_word(keyword))
            out.append(_ws())
            out.append(_punct("("))
            out.extend(operand)
            out.append(_ws())
            out.append(_word("COLLATE"))
            out.append(_ws())
            out.append(_word(collate))
            out.append(_punct(")"))
            i = end + 1
            continue
        out.append(t)
        i += 1
    return out


def _collect_table_refs(tokens: list[Tok]) -> list[str]:
    tables: list[str] = []
    n = len(tokens)
    for i, t in enumerate(tokens):
        if t.kind != "word":
            continue
        low = t.lower()
        if low in {"from", "join", "update", "into"}:
            j = next_sig(tokens, i + 1)
            if j is None:
                continue
            # 处理 INSERT INTO / DELETE FROM 等
            while j is not None and tokens[j].kind == "word" and tokens[j].lower() in {"or", "ignore", "replace", "rollback", "abort", "fail", "immediate"}:
                j = next_sig(tokens, j + 1)
            if j is None:
                continue
            tk = tokens[j]
            if tk.kind == "punct" and tk.text == "(":
                continue
            if tk.kind in ("word", "backtick", "dquote", "bracket"):
                name = unquote_ident(tk)
                if name.lower() in {"select", "values", "table"}:
                    continue
                k = next_sig(tokens, j + 1)
                if k is not None and tokens[k].kind == "punct" and tokens[k].text == ".":
                    k2 = next_sig(tokens, k + 1)
                    if k2 is not None and tokens[k2].kind in ("word", "backtick", "dquote", "bracket"):
                        name = unquote_ident(tokens[k2])
                if name and name not in tables and not name.startswith("__"):
                    tables.append(name)
    return tables


def _replace_rowid(tokens: list[Tok], ctx) -> list[Tok]:
    # 普通列查询、批量写入不需要加载整库的 rowid 映射。
    if not any(t.kind == "word" and t.lower() == "rowid" for t in tokens):
        return tokens
    tables = _collect_table_refs(tokens)
    candidates: dict[str, str] = {}
    for table in tables:
        target = ctx.get_rowid_target(table)
        if target:
            candidates[table] = target
    if not candidates:
        # 没识别出表时不改写，让 Dolt 报错以暴露问题
        return tokens
    # 收集表别名：FROM table [AS] alias
    aliases: dict[str, str] = {}
    for i, t in enumerate(tokens):
        if t.kind == "word" and t.lower() in {"from", "join", "update"}:
            j = next_sig(tokens, i + 1)
            if j is None or tokens[j].kind not in ("word", "backtick", "dquote", "bracket"):
                continue
            table = unquote_ident(tokens[j])
            if table not in candidates:
                continue
            k = next_sig(tokens, j + 1)
            if k is not None and tokens[k].kind == "word" and tokens[k].lower() == "as":
                k = next_sig(tokens, k + 1)
            if k is not None and tokens[k].kind in ("word", "backtick") and tokens[k].lower() not in {
                "where", "order", "group", "limit", "join", "left", "inner", "outer",
                "cross", "on", "using", "set", "values", "having", "union", "offset",
            }:
                aliases[unquote_ident(tokens[k])] = table
    default_target = None
    if len(candidates) == 1:
        default_target = next(iter(candidates.values()))
    else:
        # 多个表但目标列相同，可共用
        vals = set(candidates.values())
        if len(vals) == 1:
            default_target = next(iter(vals))
    out: list[Tok] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind == "word" and t.lower() == "rowid":
            prev = prev_sig(tokens, i - 1)
            target = default_target
            if prev is not None and tokens[prev].kind == "punct" and tokens[prev].text == ".":
                qprev = prev_sig(tokens, prev - 1)
                if qprev is not None and tokens[qprev].kind in ("word", "backtick", "dquote"):
                    q = unquote_ident(tokens[qprev])
                    table = aliases.get(q, q)
                    target = candidates.get(table)
            if target:
                out.append(Tok("backtick", ident(target), target))
                i += 1
                continue
        out.append(t)
        i += 1
    return out


def _find_insert_first_column(tokens: list[Tok]) -> Tok | None:
    # 找 INTO 后表的列清单
    for i, t in enumerate(tokens):
        if t.kind == "word" and t.lower() == "into":
            j = next_sig(tokens, i + 1)
            if j is None:
                return None
            k = next_sig(tokens, j + 1)
            if k is not None and tokens[k].kind == "punct" and tokens[k].text == ".":
                k = next_sig(tokens, k + 1)
            if k is not None and tokens[k].kind == "punct" and tokens[k].text == "(":
                first = next_sig(tokens, k + 1)
                if first is not None and tokens[first].kind in ("word", "backtick", "dquote", "bracket"):
                    return tokens[first]
            return None
    return None


def _translate_conflicts(tokens: list[Tok]) -> list[Tok]:
    sig = sig_positions(tokens)
    if not sig:
        return tokens
    first = tokens[sig[0]]
    first_low = first.lower() if first.kind == "word" else ""
    # INSERT OR REPLACE / INSERT OR IGNORE
    if first_low == "insert":
        # 找 OR 修饰
        if len(sig) >= 3 and tokens[sig[1]].kind == "word" and tokens[sig[1]].lower() == "or":
            mode = tokens[sig[2]].lower() if tokens[sig[2]].kind == "word" else ""
            if mode in {"replace", "ignore", "abort", "fail", "rollback"}:
                # 用 REPLACE / INSERT IGNORE / INSERT 替换前三个 token
                idx_or = sig[1]
                idx_mode = sig[2]
                new_first = "REPLACE" if mode == "replace" else "INSERT"
                tokens = list(tokens)
                tokens[sig[0]] = _word(new_first)
                # 删除 OR 与 mode（保留空白）
                for k in (idx_or, idx_mode):
                    tokens[k] = Tok("ws", "")
                # REPLACE 后应紧接 INTO（原 INSERT OR REPLACE INTO）变成 REPLACE INTO；INSERT IGNORE INTO 需要保留 IGNORE
                if mode == "ignore":
                    # 在 INSERT 后插入 IGNORE
                    tokens[sig[0]] = _word("INSERT")
                    tokens.insert(sig[0] + 1, Tok("ws", " "))
                    tokens.insert(sig[0] + 2, _word("IGNORE"))
    # 查找顶层 ON CONFLICT
    depth = 0
    conflict_idx = None
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind == "punct":
            if t.text == "(":
                depth += 1
            elif t.text == ")":
                depth -= 1
        elif depth == 0 and t.kind == "word" and t.lower() == "on":
            n1 = next_sig(tokens, i + 1)
            if n1 is not None and tokens[n1].kind == "word" and tokens[n1].lower() == "conflict":
                conflict_idx = i
                break
        i += 1
    if conflict_idx is None:
        return tokens
    n_conf = next_sig(tokens, conflict_idx + 1)
    if n_conf is None:
        return tokens
    # 解析 conflict target（可选括号）
    pos = next_sig(tokens, n_conf + 1)  # after CONFLICT word
    target_cols: list[Tok] = []
    if pos is not None and tokens[pos].kind == "punct" and tokens[pos].text == "(":
        try:
            close = matching_paren(tokens, pos)
        except ValueError:
            return tokens
        target_tokens = tokens[pos + 1:close]
        # 第一个列名
        for tk in target_tokens:
            if tk.kind in ("word", "backtick", "dquote", "bracket"):
                target_cols.append(tk)
                break
        pos = next_sig(tokens, close + 1)
    # 找 DO
    do_idx = pos
    while do_idx is not None and not (tokens[do_idx].kind == "word" and tokens[do_idx].lower() == "do"):
        do_idx = next_sig(tokens, do_idx + 1)
    if do_idx is None:
        return tokens
    action_idx = next_sig(tokens, do_idx + 1)
    if action_idx is None:
        return tokens
    action = tokens[action_idx].lower() if tokens[action_idx].kind == "word" else ""
    prefix = tokens[:conflict_idx]
    while prefix and prefix[-1].kind in ("ws", "comment"):
        prefix.pop()
    if action == "nothing":
        first_col = _find_insert_first_column(prefix) or (target_cols[0] if target_cols else None)
        if first_col is None:
            # 无法确定列时退回 INSERT IGNORE
            return _ensure_insert_ignore(prefix)
        col_name = unquote_ident(first_col)
        suffix = tokenize(f" ON DUPLICATE KEY UPDATE {ident(col_name)}={ident(col_name)}")
        return prefix + suffix
    if action == "update":
        set_idx = next_sig(tokens, action_idx + 1)
        if set_idx is None or tokens[set_idx].kind != "word" or tokens[set_idx].lower() != "set":
            return tokens
        assignment = tokens[set_idx + 1:]
        # 去掉可能的尾分号/空白
        while assignment and assignment[-1].kind in ("ws", "comment"):
            assignment.pop()
        if assignment and assignment[-1].kind == "punct" and assignment[-1].text == ";":
            assignment.pop()
        # excluded.col → VALUES(col)
        repl: list[Tok] = []
        k = 0
        while k < len(assignment):
            tk = assignment[k]
            if tk.kind == "word" and tk.lower() == "excluded":
                d = next_sig(assignment, k + 1)
                if d is not None and assignment[d].kind == "punct" and assignment[d].text == ".":
                    c = next_sig(assignment, d + 1)
                    if c is not None and assignment[c].kind in ("word", "backtick", "dquote", "bracket"):
                        col = assignment[c]
                        col_txt = ident(unquote_ident(col))
                        repl.extend(tokenize(f"VALUES({col_txt})"))
                        k = c + 1
                        continue
            repl.append(tk)
            k += 1
        return prefix + tokenize(" ON DUPLICATE KEY UPDATE ") + repl
    return tokens


def _ensure_insert_ignore(prefix: list[Tok]) -> list[Tok]:
    for i, t in enumerate(prefix):
        if t.kind == "word" and t.lower() == "insert":
            j = next_sig(prefix, i + 1)
            if j is not None and prefix[j].kind == "word" and prefix[j].lower() == "ignore":
                return prefix
            return prefix[:i + 1] + [_ws(), _word("IGNORE")] + prefix[i + 1:]
    return prefix


def translate_tokens(tokens: list[Tok], ctx=None) -> list[Tok]:
    ctx = ctx or DefaultContext()
    toks = _convert_tokens_basic(tokens)
    toks = _remove_garbage(toks)
    toks = _replace_main_qualifier(toks)
    toks = _replace_collations(toks)
    toks = _transform_paren_functions(toks, ctx)
    toks = _translate_like_glob(toks)
    toks = _replace_rowid(toks, ctx)
    toks = _translate_conflicts(toks)
    # 去掉尾部空语句分号
    while toks and toks[-1].kind in ("ws", "comment"):
        toks.pop()
    if toks and toks[-1].kind == "punct" and toks[-1].text == ";":
        toks.pop()
    return toks


def compile_execute(sql: str, params, ctx=None) -> tuple[str, tuple | None]:
    toks = translate_tokens(tokenize(sql), ctx)
    placeholder_count = sum(1 for t in toks if t.kind == "placeholder")
    if params is None:
        args = ()
    elif isinstance(params, dict):
        raise BindingError("不支持命名参数绑定")
    else:
        args = tuple(params)
    if placeholder_count == 0:
        if args:
            raise BindingError(
                f"SQL 语句不需要参数，但传入了 {len(args)} 个参数"
            )
        return render(toks), None
    if len(args) != placeholder_count:
        raise BindingError(
            f"SQL 绑定参数数量不匹配：需要 {placeholder_count}，实际 {len(args)}"
        )
    parts: list[str] = []
    pi = 0
    for t in toks:
        if t.kind == "placeholder":
            parts.append("%s")
            pi += 1
        else:
            parts.append(t.text.replace("%", "%%"))
    return "".join(parts), args


def compile_executemany(sql: str, seq, ctx=None) -> tuple[str | None, list[tuple] | None]:
    rows = [tuple(r) for r in seq]
    if not rows:
        return None, None
    toks = translate_tokens(tokenize(sql), ctx)
    placeholder_count = sum(1 for t in toks if t.kind == "placeholder")
    if placeholder_count == 0:
        raise BindingError("executemany 的 SQL 语句不包含参数占位符")
    for r in rows:
        if len(r) != placeholder_count:
            raise BindingError(
                f"SQL 绑定参数数量不匹配：需要 {placeholder_count}，实际 {len(r)}"
            )
    parts = []
    for t in toks:
        if t.kind == "placeholder":
            parts.append("%s")
        else:
            parts.append(t.text.replace("%", "%%"))
    return "".join(parts), rows


def first_keyword(tokens: list[Tok]) -> str:
    for t in tokens:
        if t.kind in ("ws", "comment"):
            continue
        return t.lower() if t.kind == "word" else t.text.lower()
    return ""

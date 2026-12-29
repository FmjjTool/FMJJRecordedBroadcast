"""Bounded regex transformations; untrusted patterns run only in an owned child."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import time

FLAG = "--tcdoc-proofread-regex-worker"
MAX_TEXT = 2 * 1024 * 1024
MAX_WIRE = 8 * 1024 * 1024
MAX_PATTERN = 1024
MAX_REPLACEMENT = 4096
_MESSAGES = {
    "pattern": "正则表达式或替换分组无效，请检查括号、转义和分组名称",
    "unmatched": "正则没有匹配到内容，请调整表达式后重试",
    "size": "正则输入或结果超过安全上限，未截断原值",
}


def _settings(rule, pattern, replacement):
    if (rule not in {"regex_extract", "regex_replace"}
            or type(pattern) is not str or not 0 < len(pattern) <= MAX_PATTERN
            or type(replacement) is not str or len(replacement) > MAX_REPLACEMENT):
        raise ValueError("正则规则需填写 1–1024 字符的表达式，替换文本最多 4096 字符")


def _replacement_tokens(compiled, replacement):
    tokens, pos = [], 0
    escapes = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\"}
    while pos < len(replacement):
        if replacement[pos] != "\\":
            end = replacement.find("\\", pos)
            end = len(replacement) if end < 0 else end
            tokens.append((False, replacement[pos:end]))
            pos = end
            continue
        pos += 1
        if pos >= len(replacement):
            raise re.error("replacement")
        char = replacement[pos]
        if char in escapes:
            tokens.append((False, escapes[char]))
            pos += 1
            continue
        if char == "g" and replacement[pos:pos + 2] == "g<":
            end = replacement.find(">", pos + 2)
            if end < 0:
                raise re.error("replacement")
            name = replacement[pos + 2:end]
            group = int(name) if name.isascii() and name.isdigit() else compiled.groupindex.get(name, -1)
            pos = end + 1
        elif char in "123456789":
            end = pos + 1
            if end < len(replacement) and replacement[end] in "0123456789":
                end += 1
            group, pos = int(replacement[pos:end]), end
        else:
            raise re.error("replacement")
        if not 0 <= group <= compiled.groups:
            raise re.error("replacement")
        tokens.append((True, group))
    return tokens


def _one(compiled, text, rule, tokens):
    if text is None:
        return {"value": None}
    if rule == "regex_extract":
        match = compiled.search(text)
        if match is None:
            return {"error": "unmatched"}
        return {"value": match.group(1 if compiled.groups else 0)}
    # Build substitutions incrementally; never allocate an unbounded re.sub result.
    parts, length, end = [], 0, 0
    for match in compiled.finditer(text):
        segment = text[end:match.start()]
        length += len(segment)
        if length > MAX_TEXT:
            return {"error": "size"}
        if segment:
            parts.append(segment)
        for is_group, token in tokens:
            changed = (match.group(token) or "") if is_group else token
            length += len(changed)
            if length > MAX_TEXT:
                return {"error": "size"}
            if changed:
                parts.append(changed)
        end = match.end()
    length += len(text) - end
    if length > MAX_TEXT:
        return {"error": "size"}
    parts.append(text[end:])
    return {"value": "".join(parts)}


def worker_main():
    """Fixed JSON-in/JSON-out protocol; no eval, files, imports or commands from input."""
    try:
        raw = sys.stdin.buffer.read(MAX_WIRE + 1)
        if len(raw) > MAX_WIRE:
            return 2
        data = json.loads(raw)
        if type(data) is not dict or set(data) != {"rule", "pattern", "replacement", "values"}:
            return 2
        _settings(data["rule"], data["pattern"], data["replacement"])
        values = data["values"]
        if (type(values) is not list or not 0 < len(values) <= 100
                or any(v is not None and (type(v) is not str or len(v) > MAX_TEXT) for v in values)):
            return 2
        try:
            compiled = re.compile(data["pattern"])
            tokens = _replacement_tokens(compiled, data["replacement"]) if data["rule"] == "regex_replace" else []
            result, output_size = [], 0
            for value in values:
                item = _one(compiled, value, data["rule"], tokens)
                output_size += len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 1
                if output_size > MAX_WIRE - 2:
                    return 2
                result.append(item)
        except (re.error, IndexError, RecursionError, OverflowError):
            result = [{"error": "pattern"} for _ in values]
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_WIRE:
            return 2
        sys.stdout.buffer.write(encoded)
        return 0
    except (ValueError, TypeError, KeyError, UnicodeError, MemoryError, RecursionError):
        return 2


def apply_many(values, rule, pattern, replacement="", *, cancel=None):
    """Transform one column in bounded batches, with cancellation and hard worker timeout."""
    from .contracts import ProofreadError
    from toolbox.subprocess_guard import ProcessError, run
    from toolbox.windows_process_environment import system_process_environment
    try:
        _settings(rule, pattern, replacement)
    except ValueError as exc:
        raise ProofreadError(str(exc)) from None
    if any(v is not None and (type(v) is not str or len(v) > MAX_TEXT) for v in values):
        raise ProofreadError(_MESSAGES["size"])
    command = ([str(Path(sys.executable).resolve()), FLAG] if getattr(sys, "frozen", False) else
               [str(Path(sys.executable).resolve()), "-I", "-B", str(Path(__file__).resolve())])
    result, batch, size = [], [], 0
    started = time.monotonic()

    def flush():
        if not batch:
            return
        if cancel and cancel():
            raise InterruptedError("校对已取消")
        if time.monotonic() - started > 30:
            raise ProofreadError("正则处理超过 30 秒，请缩小数据范围")
        raw = json.dumps({"rule": rule, "pattern": pattern, "replacement": replacement,
                          "values": batch}, ensure_ascii=False).encode("utf-8")
        if len(raw) > MAX_WIRE:
            raise ProofreadError(_MESSAGES["size"])
        try:
            remaining = 30 - (time.monotonic() - started)
            if remaining <= 0:
                raise ProofreadError("正则处理超过 30 秒，请缩小数据范围")
            output = run(command, input=raw, capture_output=True, timeout=min(3, remaining),
                         cwd=str(Path(sys.executable).resolve().parent),
                         env=system_process_environment(), cancel=cancel,
                         max_output_bytes=MAX_WIRE, check=True)
            rows = json.loads(output.stdout)
            if type(rows) is not list or len(rows) != len(batch):
                raise ValueError
            for item in rows:
                if type(item) is not dict or set(item) not in ({"value"}, {"error"}):
                    raise ValueError
                if "error" in item:
                    if item["error"] not in _MESSAGES:
                        raise ValueError
                    item["error"] = _MESSAGES[item["error"]]
                elif item["value"] is not None and (type(item["value"]) is not str
                                                     or len(item["value"]) > MAX_TEXT):
                    raise ValueError
            result.extend(rows)
        except ProcessError as exc:
            if exc.reason == "cancelled":
                raise InterruptedError("校对已取消") from None
            message = ("正则处理超时（单批 3 秒），请简化表达式" if exc.reason == "timeout" else
                       "正则受控处理失败，未生成可交接结果，请检查规则或缩小数据范围")
            raise ProofreadError(message) from None
        except (ValueError, OSError, UnicodeError):
            raise ProofreadError("正则处理结果校验失败，请重试") from None

    for value in values:
        if cancel and cancel():
            raise InterruptedError("校对已取消")
        wire_size = len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        if batch and (len(batch) >= 100 or size + wire_size > 512 * 1024):
            flush()
            batch, size = [], 0
        batch.append(value)
        size += wire_size
    flush()
    return result


if __name__ == "__main__":
    sys.exit(worker_main())

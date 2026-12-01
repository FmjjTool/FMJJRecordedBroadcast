"""Bounded offline document and timeline parsers; never render or follow links."""
from __future__ import annotations

import io
import json
import re
import zlib
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET


class DocumentError(ValueError):
    """A displayable error that never includes source content or paths."""


def dataset(key, name, fmt, rows, *, status=None, message="", evidence=None):
    return {"key": key, "name": name, "format": fmt, "rows": rows,
            "status": status or ("ready" if rows else "empty"),
            "message": message, "evidence": evidence or []}


def decode_text(data):
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else (
        "utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeError:
            continue
        controls = sum(ord(c) < 32 and c not in "\n\r\t\f" for c in text)
        if "\x00" in text or controls > max(1, len(text) // 100):
            raise DocumentError("文件含二进制控制字符，无法按文本读取")
        return text
    raise DocumentError("文本编码无法识别（支持 UTF-8、UTF-16 BOM、GB18030）")


def xml_root(data, *, max_depth=32, max_nodes=1000000):
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", data, re.I):
        raise DocumentError("XML 含不允许的 DTD 或实体声明")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, RecursionError) as exc:
        raise DocumentError("XML 内容损坏或格式无效") from exc
    stack, count = [(root, 1)], 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > max_depth or count > max_nodes:
            raise DocumentError("XML 层级或节点数量超过安全上限")
        stack.extend((child, depth + 1) for child in node)
    return root


def _tag(node):
    return node.tag.rsplit("}", 1)[-1]


class _HTML(HTMLParser):
    def __init__(self, check, max_rows):
        super().__init__(convert_charrefs=True)
        self.check, self.max_rows = check, max_rows
        self.parts, self.title, self.tables = [], [], []
        self.hidden, self.in_title = 0, False
        self.table_stack = []
        self.nodes = 0

    def handle_starttag(self, tag, attrs):
        self.check()
        self.nodes += 1
        if self.nodes > 250000:
            raise DocumentError("HTML 标签数量超过安全上限")
        if tag in ("script", "style", "noscript", "template"):
            self.hidden += 1
        if self.hidden:
            return
        if tag == "title":
            self.in_title = True
        if tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "section"):
            self.parts.append("\n")
        if tag == "table":
            if len(self.tables) >= 256:
                raise DocumentError("HTML 表格数量超过安全上限")
            table = []
            self.tables.append(table)
            self.table_stack.append({"rows": table, "row": None, "cell": None})
        elif tag == "tr" and self.table_stack:
            state = self.table_stack[-1]
            row = []
            state["rows"].append(row)
            state["row"] = row
            if len(state["rows"]) > self.max_rows:
                raise DocumentError("HTML 表格行数超过安全上限")
        elif tag in ("td", "th") and self.table_stack:
            state = self.table_stack[-1]
            if state["row"] is None:
                state["row"] = []
                state["rows"].append(state["row"])
            attributes = dict(attrs)
            if len(state["row"]) >= 2048:
                raise DocumentError("HTML 表格列数超过安全上限")
            cell = {"text": "", "header": tag == "th",
                    "colspan": attributes.get("colspan", "1"),
                    "rowspan": attributes.get("rowspan", "1")}
            state["row"].append(cell)
            state["cell"] = cell

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template"):
            self.hidden = max(0, self.hidden - 1)
            return
        if self.hidden:
            return
        if tag == "title":
            self.in_title = False
        if tag == "table" and self.table_stack:
            self.table_stack.pop()
        elif tag in ("td", "th") and self.table_stack:
            self.table_stack[-1]["cell"] = None

    def handle_data(self, data):
        if self.hidden:
            return
        if self.in_title:
            self.title.append(data)
        self.parts.append(data)
        if self.table_stack and self.table_stack[-1]["cell"] is not None:
            self.table_stack[-1]["cell"]["text"] += data


def _html(text, check, max_rows):
    parser = _HTML(check, max_rows)
    parser.feed(text)
    parser.close()
    body = re.sub(r"[ \t]+\n", "\n", "".join(parser.parts)).strip()
    out = [dataset("document", "正文", "HTML",
                   [{"title": "".join(parser.title).strip(), "text": body}] if body else [])]
    for index, rows in enumerate(parser.tables, 1):
        out.append(dataset(f"table:{index}", f"表格 {index}", "HTML",
                           [{"row": n, "cells": cells} for n, cells in enumerate(rows, 1)]))
    return out


def _docx(data, check, max_rows):
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

    def text_of(element):
        parts = []
        for node in element.iter():
            kind = _tag(node)
            if kind == "t":
                parts.append(node.text or "")
            elif kind in ("br", "cr"):
                parts.append("\n")
            elif kind == "tab":
                parts.append("\t")
        return "".join(parts)

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = xml_root(archive.read("word/document.xml"))
            body = root.find("w:body", ns)
            if body is None:
                raise DocumentError("DOCX 缺少正文结构")
            paragraphs, tables = [], []
            for block in body:
                check()
                if _tag(block) == "p":
                    paragraphs.append({"paragraph": len(paragraphs) + 1, "text": text_of(block)})
                elif _tag(block) == "tbl":
                    rows = []
                    for n, row in enumerate(block.findall("w:tr", ns), 1):
                        check()
                        rows.append({"row": n, "cells": [text_of(cell) for cell in row.findall("w:tc", ns)]})
                        if n > max_rows:
                            raise DocumentError("DOCX 表格行数超过安全上限")
                    tables.append(rows)
                if len(paragraphs) > max_rows or len(tables) > 256:
                    raise DocumentError("DOCX 内容数量超过安全上限")
            out = [dataset("document", "正文", "DOCX", paragraphs)]
            out.extend(dataset(f"table:{i}", f"表格 {i}", "DOCX", rows)
                       for i, rows in enumerate(tables, 1))
            if "docProps/core.xml" in archive.namelist():
                props = xml_root(archive.read("docProps/core.xml"))
                out.append(dataset("properties", "文档属性", "DOCX",
                                   [{"field": _tag(n), "value": n.text or ""} for n in props]))
            media = [{"entry": i.filename, "size_bytes": i.file_size}
                     for i in archive.infolist() if i.filename.startswith("word/media/") and not i.is_dir()]
            if media:
                out.append(dataset("attachments", "附件", "DOCX", media, status="metadata",
                                   message="附件仅登记包内名称和大小，不执行或解压"))
            return out
    except (KeyError, zipfile.BadZipFile) as exc:
        raise DocumentError("DOCX 包损坏或缺少正文") from exc


def _pdf(data, check, max_rows):
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf
        except ImportError:
            return [dataset("document", "正文", "PDF", [], status="missing_dependency",
                            message="缺少 PDF 读取组件 PyMuPDF，请在全局设置中检查依赖")]
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.needs_pass:
                return [dataset("document", "正文", "PDF", [], status="unsupported",
                                message="PDF 已加密，校对层不读取或保存密码")]
            if document.page_count > min(10000, max_rows):
                raise DocumentError("PDF 页数超过安全上限")
            rows, no_text = [], 0
            for index in range(document.page_count):
                check()
                text = document.load_page(index).get_text("text")
                no_text += not bool(text.strip())
                rows.append({"page": index + 1, "text": text})
            message, status = "", None
            if rows and no_text == len(rows):
                status, message = "metadata", "未提取到文字；扫描件需 OCR，本读取器未执行 OCR"
            elif no_text:
                message = f"有 {no_text} 页未提取到文字；图片或扫描页需另行 OCR"
            return [dataset("document", "正文", "PDF", rows, status=status, message=message),
                    dataset("properties", "文档属性", "PDF", [dict(document.metadata or {})], status="metadata")]
    except (DocumentError, InterruptedError):
        raise
    except Exception as exc:
        raise DocumentError("PDF 损坏或文字结构无法读取") from exc


def _seconds(value):
    match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})(?:[,.](\d{1,3}))?", value.strip())
    if not match:
        raise DocumentError("字幕时间戳无效")
    hours, minutes, seconds, fraction = match.groups()
    if int(minutes) >= 60 or int(seconds) >= 60:
        raise DocumentError("字幕时间戳超出范围")
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int((fraction or "0").ljust(3, "0")) / 1000


def _subtitles(text, fmt, check, max_rows):
    rows = []
    if fmt in ("ASS", "SSA"):
        fields = ["Layer", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text"]
        in_events = False
        for number, raw in enumerate(text.splitlines(), 1):
            check()
            line = raw.strip()
            if line.startswith("["):
                in_events = line.lower() == "[events]"
            elif in_events and line.lower().startswith("format:"):
                fields = [field.strip() for field in line.split(":", 1)[1].split(",")]
                if not {"start", "end", "text"} <= {f.lower() for f in fields}:
                    raise DocumentError("ASS/SSA 事件列缺少 Start、End 或 Text")
            elif in_events and line.lower().startswith("dialogue:"):
                values = line.split(":", 1)[1].lstrip().split(",", len(fields) - 1)
                if len(values) != len(fields):
                    raise DocumentError(f"字幕第 {number} 行的事件列不完整")
                event = dict(zip((f.lower() for f in fields), values))
                start, end = _seconds(event["start"]), _seconds(event["end"])
                if end < start:
                    raise DocumentError(f"字幕第 {number} 行的结束时间早于开始时间")
                rows.append({**event, "start": start, "end": end, "raw_text": event["text"],
                             "text": re.sub(r"\{[^}]*\}", "", event["text"]).replace(r"\N", "\n").replace(r"\n", "\n"),
                             "source_line": number})
            if len(rows) > max_rows:
                raise DocumentError("字幕行数超过安全上限")
    else:
        blocks = re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip())
        for block_number, block in enumerate(blocks, 1):
            check()
            lines = block.splitlines()
            if not lines:
                continue
            if fmt == "VTT" and (lines[0].startswith(("WEBVTT", "NOTE")) or lines[0].strip() in ("STYLE", "REGION")):
                continue
            stamp = next((i for i, line in enumerate(lines[:2]) if "-->" in line), None)
            if stamp is None:
                raise DocumentError(f"字幕第 {block_number} 段缺少时间轴")
            left, right = lines[stamp].split("-->", 1)
            right_parts = right.strip().split(maxsplit=1)
            if not right_parts:
                raise DocumentError(f"字幕第 {block_number} 段的时间轴不完整")
            start, end = _seconds(left), _seconds(right_parts[0])
            if end < start:
                raise DocumentError(f"字幕第 {block_number} 段的结束时间早于开始时间")
            rows.append({"start": start, "end": end, "text": "\n".join(lines[stamp + 1:]),
                         "identifier": lines[0] if stamp else "",
                         "settings": right_parts[1] if len(right_parts) > 1 else ""})
            if len(rows) > max_rows:
                raise DocumentError("字幕行数超过安全上限")
    return [dataset("subtitles", "字幕", fmt, rows)]


def _yrc(text, check):
    """Plain timed YRC only; retain JSON metadata and unmodified line bodies."""
    rows, metadata = [], []
    line_pattern = re.compile(r"^\[(\d+),(\d+)\](.*)$")
    word_pattern = re.compile(r"\((\d+),(\d+),(\d+)\)")

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError
            value[key] = item
        return value

    def invalid_constant(_value):
        raise ValueError

    for number, raw in enumerate(text.splitlines(), 1):
        check()
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"\[[A-Za-z_][A-Za-z_0-9]*:.*\]", line):
            continue  # Preserved by the shared lyric-tag reader below.
        if line.startswith("{"):
            try:
                value = json.loads(line, object_pairs_hook=pairs, parse_constant=invalid_constant)
            except (ValueError, TypeError, RecursionError):
                raise DocumentError(f"YRC 第 {number} 行元信息无效") from None
            if not isinstance(value, dict):
                raise DocumentError(f"YRC 第 {number} 行元信息不是对象")
            metadata.append({"field": "source_json", "value": value, "source_line": number})
            continue
        match = line_pattern.fullmatch(line)
        if not match:
            raise DocumentError(f"YRC 第 {number} 行不是可识别的明文时间轴；未执行加密解码")
        start, duration, body = int(match[1]), int(match[2]), match[3]
        markers, words = list(word_pattern.finditer(body)), []
        for index, marker in enumerate(markers):
            check()
            end = markers[index + 1].start() if index + 1 < len(markers) else len(body)
            words.append({"start_ms": int(marker[1]), "duration_ms": int(marker[2]),
                          "flag": int(marker[3]), "text": body[marker.end():end]})
        rows.append({"start": start / 1000, "end": (start + duration) / 1000,
                     "text": word_pattern.sub("", body), "words": words,
                     "raw_text": body, "source_line": number})
    return rows, metadata


def _lyrics(data, fmt, check, max_bytes):
    check()
    max_bytes = min(max_bytes, 8 * 1024 * 1024)
    if len(data) > max_bytes:
        raise DocumentError("歌词源文件超过安全上限（8 MB）")
    if fmt != "YRC":
        from toolbox.lyrics_engine import KRC_KEY, LyricConverter
    if fmt == "KRC":
        if not data.startswith(b"krc1"):
            raise DocumentError("KRC 文件头无效；明文歌词请使用 KRCD")
        chunks = []
        for offset in range(4, len(data), 1024 * 1024):
            check()
            chunks.append(bytes(value ^ KRC_KEY[(offset - 4 + index) % len(KRC_KEY)]
                                for index, value in enumerate(data[offset:offset + 1024 * 1024])))
        encoded = b"".join(chunks)
        decompressor = zlib.decompressobj()
        try:
            plain = decompressor.decompress(encoded, max_bytes + 1)
            if len(plain) > max_bytes or decompressor.unconsumed_tail or not decompressor.eof:
                raise DocumentError("KRC 解压内容超过上限或文件不完整")
            text = decode_text(plain)
        except zlib.error as exc:
            raise DocumentError("KRC 压缩内容损坏") from exc
    else:
        text = decode_text(data)
    if text.count("\n") > 100000:
        raise DocumentError("歌词行数超过安全上限")
    if fmt == "YRC":
        rows, metadata = _yrc(text, check)
    else:
        metadata = []
        converter = LyricConverter()
        parser = {"LRC": converter.parse_lrc, "KRC": converter.parse_krc, "KRCD": converter.parse_krc,
                  "KSC": converter.parse_ksc, "QRC": converter.parse_qrc,
                  "TRC": converter.parse_trc, "ELRC": converter.parse_trc}[fmt]
        rows = parser(text)
    check()
    if text.strip() and not rows:
        message = "未识别到歌词时间轴；QRC 仅支持明文，未执行加密 QRC 解密" if fmt == "QRC" else "歌词内容损坏或没有可识别时间轴"
        raise DocumentError(message)
    tags = metadata + [{"field": m.group(1), "value": m.group(2)} for m in
                       re.finditer(r"(?m)^\[([A-Za-z_][A-Za-z_0-9]*):(.*)\]\s*$", text)]
    message = "LRC/TRC/ELRC 的结束时间沿用既有解析器估计值，并非原文件明确结束时间" if fmt in ("LRC", "TRC", "ELRC") else ""
    if fmt == "YRC":
        message = "仅解析明文行和逐字毫秒时间；保留原始文本、逐字标记及 JSON 元信息，未执行加密解码"
    out = [dataset("lyrics", "歌词", fmt, rows, message=message)]
    if tags:
        out.append(dataset("lyric_metadata", "歌词信息", fmt, tags))
    return out


def _chapters(text, check):
    chapters, current, metadata = [], None, {}
    for number, raw in enumerate(text.splitlines(), 1):
        check()
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line == "[CHAPTER]":
            current = {}
            chapters.append(current)
        elif line.startswith("["):
            raise DocumentError(f"章节第 {number} 行含不支持的段落")
        else:
            key, sep, value = line.partition("=")
            if not sep or not key:
                raise DocumentError(f"章节第 {number} 行无效")
            (current if current is not None else metadata)[key] = value
    for row in chapters:
        try:
            numerator, denominator = row.get("TIMEBASE", "1/1000").split("/", 1)
            base = int(numerator) / int(denominator)
            row["start_seconds"] = int(row["START"]) * base
            row["end_seconds"] = int(row["END"]) * base
            if base <= 0 or row["end_seconds"] < row["start_seconds"]:
                raise ValueError
        except (KeyError, ValueError, ZeroDivisionError, OverflowError) as exc:
            raise DocumentError("章节时间基准或开始/结束值无效") from exc
    out = [dataset("chapters", "章节", "FFMETADATA", chapters)]
    if metadata:
        out.append(dataset("properties", "章节属性", "FFMETADATA", [metadata]))
    return out


def _edl(text, check):
    rows, metadata = [], {}
    pattern = re.compile(r"^(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(?:(\d+)\s+)?(\d+:\d{2}:\d{2}[:;]\d{2})\s+(\d+:\d{2}:\d{2}[:;]\d{2})\s+(\d+:\d{2}:\d{2}[:;]\d{2})\s+(\d+:\d{2}:\d{2}[:;]\d{2})\s*$")
    for number, raw in enumerate(text.splitlines(), 1):
        check()
        line = raw.strip()
        if not line:
            continue
        if line.startswith("*"):
            if rows:
                rows[-1]["comments"].append(line[1:].strip())
            continue
        match = pattern.fullmatch(line)
        if match:
            keys = ("event", "reel", "track", "transition", "transition_frames",
                    "source_in", "source_out", "record_in", "record_out")
            rows.append({**dict(zip(keys, match.groups())), "comments": []})
        elif re.match(r"^\d", line):
            raise DocumentError(f"EDL 第 {number} 行的事件格式无效")
        else:
            key, sep, value = line.partition(":")
            if sep:
                metadata[key.strip()] = value.strip()
            else:
                raise DocumentError(f"EDL 第 {number} 行无法识别")
    return [dataset("events", "剪辑事件", "EDL", rows, message="原样保留帧时间码，不猜测帧率换算秒数"),
            dataset("properties", "EDL 属性", "EDL", [metadata] if metadata else [])]


def _xml(data, check):
    root = xml_root(data)
    danmaku, other = [], []
    stack = [(root, "/" + _tag(root))]
    while stack:
        check()
        node, path = stack.pop()
        if _tag(node).lower() == "d" and "p" in node.attrib:
            parts = node.attrib["p"].split(",")
            row = {"text": node.text or "", "attributes": dict(node.attrib), "parameters": parts}
            for index, key in enumerate(("time", "mode", "font_size", "color", "timestamp", "pool", "user_hash", "id")):
                if index < len(parts):
                    row[key] = parts[index]
            danmaku.append(row)
        else:
            other.append({"path": path, "tag": _tag(node), "attributes": dict(node.attrib),
                          "text": node.text or "", "tail": node.tail or "", "children": len(node)})
        for index, child in reversed(list(enumerate(node))):
            stack.append((child, f"{path}/{_tag(child)}[{index + 1}]"))
    if danmaku:
        out = [dataset("danmaku", "弹幕", "XML", danmaku)]
        if other:
            out.append(dataset("properties", "XML 其他字段", "XML", other))
        return out
    return [dataset("elements", "XML 字段", "XML", other)]


def read_document(data, suffix, *, check, max_rows, max_bytes):
    fmt = suffix.lstrip(".").upper()
    if fmt == "DOCX":
        return _docx(data, check, max_rows)
    if fmt == "PDF":
        return _pdf(data, check, max_rows)
    if fmt in ("XML", "TTML"):
        result = _xml(data, check)
        if fmt == "TTML":
            for item in result:
                item["format"] = "TTML"
                item["message"] = "按 XML 结构保留 begin/end/dur 等原始时间属性；不猜测帧率或换算未声明的时间基准"
        return result
    if fmt in ("LRC", "YRC", "KRC", "KRCD", "KSC", "QRC", "TRC", "ELRC"):
        return _lyrics(data, fmt, check, max_bytes)
    text = decode_text(data)
    if fmt in ("SRT", "ASS", "SSA", "VTT"):
        return _subtitles(text, fmt, check, max_rows)
    if fmt in ("HTML", "HTM"):
        return _html(text, check, max_rows)
    if fmt == "EDL":
        return _edl(text, check)
    if fmt in ("FFMETA", "FFMETADATA") or text.lstrip().startswith(";FFMETADATA1"):
        return _chapters(text, check)
    title = ""
    if fmt in ("MD", "MARKDOWN"):
        match = re.search(r"(?m)^#{1,6}\s+(.+)$", text)
        title = match.group(1).strip() if match else ""
    return [dataset("document", "正文", fmt, [{"title": title, "text": text}] if text.strip() else [])]

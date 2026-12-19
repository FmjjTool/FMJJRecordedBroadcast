"""资产预览内容转换（L3，纯函数，不依赖 Qt）。

Markdown / HTML / DOCX / 纯文本 → 可嵌入的 HTML 片段。
"""

from __future__ import annotations

import csv
import html as html_lib
import io
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from archive_safety import ArchiveSafetyError, BoundedZip

MAX_DOCX_ARCHIVE_BYTES = 32 * 1024**2
MAX_DOCX_XML_BYTES = 8 * 1024**2
MAX_DOCX_TOTAL_BYTES = 96 * 1024**2
MAX_DOCX_ENTRIES = 2048
MAX_DOCX_RATIO = 300
MAX_DOCX_HTML_BYTES = 4 * 1024**2
MAX_DOCX_NODES = 100000


def fmt_size(n) -> str:
    n = int(n or 0)
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n/1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n/1024/1024:.1f} MB"
    return f"{n/1024/1024/1024:.2f} GB"


def read_text_file(path: str) -> str:
    """读文本文件（UTF-8 优先，GBK/GB18030 兜底）。"""
    data = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def md_to_html(text: str, base_dir: str) -> str:
    """公众号 MD 导出 → 可预览 HTML（标题/引用/加粗/图片）。"""
    lines = text.splitlines()
    out, para, quote = [], [], []

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            para.clear()

    def flush_quote():
        if quote:
            out.append("<blockquote>" + "".join(f"<p>{x}</p>" for x in quote)
                       + "</blockquote>")
            quote.clear()

    def inline(s: str) -> str:
        s = html_lib.escape(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    for raw in lines:
        line = raw.strip()
        m_img = re.match(r"^!\[([^\]]*)\]\(([^)]+)\)$", line)
        if m_img:
            flush_para()
            flush_quote()
            alt, src = m_img.group(1), m_img.group(2)
            if not re.match(r"^(https?:|data:|file:)", src, re.I):
                local = os.path.abspath(os.path.normpath(
                    os.path.join(base_dir, src)))
                src = Path(local).as_uri()
            out.append(f'<p><img src="{html_lib.escape(src, quote=True)}" '
                       f'alt="{html_lib.escape(alt, quote=True)}"></p>')
            continue
        m_h = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m_h:
            flush_para()
            flush_quote()
            level = min(len(m_h.group(1)) + 1, 6)
            out.append(f"<h{level}>{inline(m_h.group(2))}</h{level}>")
            continue
        if line in ("---", "***", "___"):
            flush_para()
            flush_quote()
            out.append("<hr>")
            continue
        if line.startswith(">"):
            flush_para()
            text_q = line.lstrip(">").strip()
            if text_q:
                quote.append(inline(text_q))
            continue
        if not line:
            flush_para()
            flush_quote()
            continue
        para.append(inline(line))
    flush_para()
    flush_quote()
    return "".join(out)


def html_to_content(html_text: str):
    """公众号 HTML 导出 → (标题, 正文 HTML)。"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html_text, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""
    node = soup.find("div", class_="content") or soup.body or soup
    for tag in node.find_all(["script", "style"]):
        tag.decompose()
    return title, node.decode_contents()


def docx_to_html(path: str) -> str:
    """有界 DOCX 正文预览；包、XML 或输出超限时返回空串。"""
    try:
        with BoundedZip(path, max_archive=MAX_DOCX_ARCHIVE_BYTES,
                        max_entries=MAX_DOCX_ENTRIES, max_member=MAX_DOCX_TOTAL_BYTES,
                        max_total=MAX_DOCX_TOTAL_BYTES, max_ratio=MAX_DOCX_RATIO, seconds=30) as archive:
            xml = archive.read("word/document.xml", limit=MAX_DOCX_XML_BYTES)
            if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", xml.replace(b"\x00", b""), re.I):
                raise ArchiveSafetyError()
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            out, used, depth, nodes = [], 0, 0, 0
            for event, element in ET.iterparse(io.BytesIO(xml), events=("start", "end")):
                archive.check()
                if event == "start":
                    nodes += 1
                    depth += 1
                    if (nodes > MAX_DOCX_NODES or depth > 64
                            or nodes == 1 and element.tag != ns + "document"):
                        raise ArchiveSafetyError()
                else:
                    depth -= 1
                    if element.tag == ns + "p":
                        line = "".join(node.text or "" for node in element.iter(ns + "t")).strip()
                        if line:
                            rendered = f"<p>{html_lib.escape(line)}</p>"
                            used += len(rendered.encode("utf-8"))
                            if used > MAX_DOCX_HTML_BYTES:
                                raise ArchiveSafetyError()
                            out.append(rendered)
                        element.clear()
            return "".join(out)
    except Exception:
        return ""


def text_preview_html(text: str, limit: int = 200000) -> str:
    text = text[:limit]
    style = ("white-space:pre-wrap; font-family:Consolas,'Microsoft YaHei';"
             " font-size:12px; color:#333;")
    return f'<pre style="{style}">' + html_lib.escape(text) + "</pre>"


def files_summary_html(files: list, empty_tip: str = "（没有可预览的文档）") -> str:
    if not files:
        return f'<p style="color:#888;">{empty_tip}</p>'
    rows = []
    for f in files[:300]:
        name = html_lib.escape(f.get("name") or "")
        size = fmt_size(f.get("size", 0))
        rows.append(f"<li>{name} <span style='color:#888;'>{size}</span></li>")
    more = "" if len(files) <= 300 else f"<p style='color:#888;'>… 其余 {len(files) - 300} 个文件</p>"
    return ("<p style='color:#666;'>该条目没有可内嵌预览的正文，包含以下文件：</p><ul>"
            + "".join(rows) + "</ul>" + more)


DANMAKU_STATS_HEADER = ("时间", "在线人数", "点赞数", "粉丝数", "累计观看")


def parse_danmaku_stats(text: str, limit: int = 2000) -> dict | None:
    """识别弹幕录制统计 CSV（B站/抖音）并解析为时间序列原始行。"""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
        header = next(reader)
    except (StopIteration, csv.Error):
        return None
    header = [(cell or "").strip() for cell in header]
    if tuple(header[:len(DANMAKU_STATS_HEADER)]) != DANMAKU_STATS_HEADER:
        return None
    width = len(DANMAKU_STATS_HEADER)
    rows, total = [], 0
    try:
        for raw in reader:
            cells = [((raw[i] if i < len(raw) else "") or "").strip()
                     for i in range(width)]
            if not any(cells):
                continue
            total += 1
            if len(rows) < limit:
                rows.append(cells)
    except csv.Error:
        return None
    if not rows:
        return None
    return {"columns": list(DANMAKU_STATS_HEADER), "rows": rows,
            "total": total, "truncated": total > len(rows)}


def load_danmaku_stats(path: str, limit: int = 2000,
                       max_bytes: int = 2_000_000) -> dict | None:
    """有界读取并解析弹幕统计 CSV；非该格式或读取失败返回 None。"""
    try:
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    cut = len(data) > max_bytes
    data = data[:max_bytes]
    if cut:
        # 截断点可能落在多字节字符或末行中间；只保留下一个换行前的完整行
        text = data.decode("utf-8-sig", errors="ignore")
        newline = text.rfind("\n")
        if newline >= 0:
            text = text[:newline]
    else:
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = data.decode("utf-8", errors="ignore")
    result = parse_danmaku_stats(text, limit=limit)
    if result is not None and cut:
        result["truncated"] = True
    return result

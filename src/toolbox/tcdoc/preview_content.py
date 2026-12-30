"""正文图文展示与导出 DTO 格式化；不执行网络请求或修改凭据。

桌面图片只引用受控进程解码并登记的 RGBA 资源；远程网页 HTML 不进入预览。
正文、标题及图片说明始终转义，桌面与导出共用同一图片清单。
"""

from __future__ import annotations

import os
import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote

MISSING_LINK_NOTICE = '部分引用目标不在本次存档，已保留文字并停用跳转。'


def image_counts(pages: list[dict]) -> dict:
    images = [image for page in pages for image in page.get("images", [])]
    return {"total": len(images),
            "downloaded": sum(image.get("status") == "downloaded" for image in images),
            "failed": sum(image.get("status") != "downloaded" for image in images),
            "uncaptured": sum(not page.get("images_captured", "images" in page)
                              for page in pages)}


def image_summary(pages: list[dict]) -> str:
    counts = image_counts(pages)
    if counts["uncaptured"]:
        return "旧存档尚未采图，点「重新抓取」补齐"
    if not counts["total"]:
        return "未发现正文图片"
    text = f"图片 {counts['downloaded']}/{counts['total']} 张"
    if counts["failed"]:
        text += f" · {counts['failed']} 张下载失败，可重新抓取"
    return text


def local_image_path(image: dict) -> Path:
    from .body_images import safe_image_path
    if image.get("status") != "downloaded" or not image.get("path"):
        raise ValueError("图片尚未下载")
    return safe_image_path(str(image["path"]))


def render_fragment(fragment, *, image_count, image_html, page_link=None,
                    external_link=None, image_layout=None, anchor_name=None, check=None):
    """Transform verified layout using trusted local resource callbacks.

    Callbacks are application code, never supplied by document content. The
    portable fragment cannot itself name a local file or remote image.
    """
    from .aio_layout import validate_fragment
    validate_fragment(fragment, image_count=image_count, check=check)

    class Renderer(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts, self.anchors = [], []
            self.widths = [1.0]

        def handle_starttag(self, tag, attrs):
            if check is not None:
                check()
            values = dict(attrs)
            ratio = self.widths[-1]
            if tag in ('td', 'th', 'table'):
                width = values.get('width', '')
                if not width:
                    match = re.search(r'(?:^|;)width:([0-9]+%)(?:;|$)', values.get('style', ''))
                    width = match[1] if match else ''
                if width.endswith('%'):
                    ratio *= int(width[:-1]) / 100
            if tag not in ('br', 'img', 'hr'):
                self.widths.append(ratio)
            if 'id' in values:
                renamed = anchor_name(values['id']) if anchor_name is not None else None
                if renamed is None:
                    del values['id']
                else:
                    values['id'] = renamed
            if tag == 'img':
                index = int(values['src'].rsplit('/', 1)[1])
                self.parts.append(image_html(index) if image_layout is None else
                                  image_layout(index, {**values, 'column_ratio': ratio,
                                                       'in_link': any(self.anchors)}))
                return
            if tag == 'a':
                href = values['href']
                target = (page_link(href.rsplit('/', 1)[1]) if page_link is not None else None) \
                    if href.startswith('tcdoc-page:/') else \
                    (external_link(href) if external_link is not None else None)
                self.anchors.append(target is not None)
                if target is None:
                    return
                values['href'] = target
                if not href.startswith('tcdoc-page:/'):
                    values['rel'] = 'noopener noreferrer'
            self.parts.append('<' + tag + ''.join(
                ' ' + key + '="' + escape(value, quote=True) + '"'
                for key, value in values.items()) + '>')

        def handle_endtag(self, tag):
            self.widths.pop()
            if tag != 'a' or self.anchors.pop():
                self.parts.append('</' + tag + '>')

        def handle_data(self, value):
            self.parts.append(escape(value, quote=True))

    renderer = Renderer()
    for start in range(0, len(fragment), 4096):
        if check is not None:
            check()
        renderer.feed(fragment[start:start + 4096])
    renderer.close()
    return ''.join(renderer.parts)


def image_presentations(fragment, *, image_count, check=None):
    selected = []
    render_fragment(fragment, image_count=image_count, image_html=lambda index: '',
                    image_layout=lambda index, layout: selected.append((index, layout)) or '',
                    check=check)
    return selected


class PageLinkIndex:
    """Closed reference map, validated once for a complete rendering pass."""
    def __init__(self, pages, *, check=None):
        from .aio_layout import fragment_anchor_ids
        self.pages = {}
        for index, page in enumerate(pages):
            if check is not None:
                check()
            self.pages[page['id']] = (index, fragment_anchor_ids(page.get('html') or '', check=check))

    def resolve(self, target):
        if type(target) is not str:
            return None
        key, separator, block = target.partition('#')
        entry = self.pages.get(key)
        if entry is None or separator and block not in entry[1]:
            return None
        return entry[0], ('page-' + str(entry[0] + 1) + '-' + block) if separator else ''


def page_link_target(pages, target):
    return PageLinkIndex(pages).resolve(target)


def has_page_heading(page):
    fragment = page.get('html') or ''
    key = page.get('id') or ''
    return (type(key) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', key) is not None
            and fragment.startswith('<div id="block-' + key + '"')
            and re.search(r'<h1(?:>| )', fragment) is not None)


def image_dimensions(presentation, width, height, max_width):
    """Fit within the current column and keep full-image proportions."""
    available = max(1, round(max_width * presentation.get('column_ratio', 1.0)))
    declared = presentation.get('width', '')
    selected = (max(1, round(available * int(declared[:-1]) / 100))
                if declared.endswith('%') else int(declared) if declared else width)
    shown_width = max(1, min(width, available, selected))
    return shown_width, max(1, round(height * shown_width / width))


def image_resource_key(page_index, image_index, presentation):
    if presentation.get('data-fit') == 'cover':
        return (page_index, image_index, 'cover', presentation.get('width'),
                presentation.get('height'), presentation.get('data-position', '50'),
                presentation.get('column_ratio', 1.0))
    return page_index, image_index


def html_for_pages(pages: list[dict], max_width: int = 780, *, resources=None, link_pages=None) -> str:
    """Render verified layout with registered RGBA resources only."""
    max_width = max(80, int(max_width))
    out = []
    link_pages = pages if link_pages is None else link_pages
    links = PageLinkIndex(link_pages)
    if image_counts(pages)["uncaptured"]:
        out.append("<p>旧存档尚未采集图片，点「重新抓取」补齐。</p>")
    for index, page in enumerate(pages):
        if index:
            out.append("<hr>")
        if len(pages) > 1 and not has_page_heading(page):
            out.append(f"<p><b>{escape(str(page.get('title') or f'第 {index + 1} 篇'))}</b></p>")
        images = page.get('images') or []
        used = set()

        def image_html(image_index, presentation=None):
            used.add(image_index)
            image = images[image_index]
            name = escape(str((presentation or {}).get('alt') or image.get("name") or f"图片 {image_index + 1}"))
            resource = (resources or {}).get(image_resource_key(index, image_index, presentation or {}))
            if resource is None:
                resource = (resources or {}).get((index, image_index))
            if (type(resource) is not dict or set(resource) != {"url", "width", "height"}
                    or type(resource["url"]) is not str
                    or not re.fullmatch(r"tcdoc-preview:/[0-9a-f]{32}/[0-9]+/[0-9]+", resource["url"])
                    or any(type(resource[key]) is not int or not 0 < resource[key] <= 2048
                           for key in ("width", "height"))):
                reason = escape(str(image.get("error") or "图片预览不可用或已达预览额度"))
                return f"<span>{name}：{reason}</span>"
            width, height = resource["width"], resource["height"]
            shown_width, shown_height = image_dimensions(presentation or {}, width, height, max_width)
            src = escape(resource["url"], quote=True)
            link = f"tcdoc-original:/{index}/{image_index}"
            note = ""
            if image.get("error"):
                note += " · " + escape(str(image["error"]))
            tag = (f'<img src="{src}" width="{shown_width}" '
                   f'height="{shown_height}" alt="{name}">')
            return (tag if (presentation or {}).get('in_link') else
                    f'<a href="{link}">{tag}</a>') + note

        if page.get('error'):
            out.append('<p>' + escape(str(page['error'])) + '</p>')
        fragment = page.get('html') or ''
        if fragment:
            missing_links = False
            def page_link(key):
                nonlocal missing_links
                if links.resolve(key) is None:
                    missing_links = True
                    return None
                return 'tcdoc-page:/' + key
            out.append(render_fragment(fragment, image_count=len(images), image_html=image_html,
                image_layout=image_html,
                anchor_name=lambda name: (links.resolve(page['id'] + '#' + name) or (0, ''))[1],
                page_link=page_link,
                external_link=lambda href: href))
            if missing_links:
                out.append('<p>' + MISSING_LINK_NOTICE + '</p>')
        elif page.get('text'):
            out.append('<p>' + escape(str(page['text'])).replace('\n', '<br>') + '</p>')
        elif not images and not page.get('error'):
            out.append('<p>（空白页）</p>')
        for image_index in range(len(images)):
            if image_index not in used:
                out.append('<p>' + image_html(image_index) + '</p>')
    return "<html><body>" + "".join(out) + "</body></html>"


def markdown_for_pages(pages: list[dict], relative_to: Path | None = None) -> str:
    """Markdown 带图片引用；自动快照用相对路径，独立导出可用本地文件 URL。"""
    chunks = []
    for index, page in enumerate(pages, 1):
        text = str(page.get("error") or page.get("text") or "")
        if not text and not page.get("images"):
            text = "（空白页）"
        if len(pages) > 1:
            title = str(page.get("title") or f"第 {index} 篇")
            text = f"━━━━━━━━ {index}. {title} ━━━━━━━━\n{text}"
        for image_index, image in enumerate(page.get("images") or [], 1):
            label = str(image.get("name") or f"图片 {image_index}").replace("\n", " ")
            label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
            try:
                target = local_image_path(image)
                uri = (quote(Path(os.path.relpath(target, relative_to)).as_posix(), safe="/.")
                       if relative_to is not None else target.as_uri())
                text += f"\n\n![{label}]({uri})"
            except (OSError, ValueError):
                text += f"\n\n[{label}：图片未下载，可重新抓取]"
        chunks.append(text)
    return "\n\n".join(chunks)

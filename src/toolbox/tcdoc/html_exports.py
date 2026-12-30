"""Bounded, credential-free single-file HTML body export.

This use case only generates text. text_exports remains the sole writer of
user-selected export files. Images are resolved by the registered document/page
selection in the native reader, decoded by its owned process and re-encoded
from verified RGBA pixels with the standard library. No document URL, local
path or original compressed image is handed to the exported browser.
"""
from __future__ import annotations

import base64
from html import escape
import re
import struct
import time
import zlib

from . import aio_layout, body_cache, body_preview, local_access, preview_content, preview_images
from .image_probe import ImageProbeError, MAX_RASTER_BYTES, validate_raster
from .local_access import LocalAccessError
from .text_exports import MAX_EXPORT_BYTES, TextExportError

_KEY = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_PAGE_ERROR = '页面未能完成读取，已保留旧存档，可重新抓取'
_CSP = ("default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none'")
_STYLE = (
    'body{margin:0;padding:24px;font-family:Arial,Microsoft YaHei,sans-serif;'
    'line-height:1.65;color:#222;background:#f5f6f8;overflow-wrap:anywhere}'
    'main{max-width:1080px;margin:auto}article,nav,header{background:#fff;'
    'padding:24px;margin:0 0 20px;border:1px solid #dedede;border-radius:8px}'
    'article>h2{border-bottom:1px solid #dedede;padding-bottom:12px}'
    'img{max-width:100%;height:auto}table{max-width:100%;border-collapse:collapse}'
    'td,th{overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}'
    '.missing,.warning{color:#9c4200}.image-note{font-size:12px;color:#666}'
    '@media print{body{padding:0;background:#fff}article{break-before:page;'
    'border:0;padding:0}nav{display:none}}'
)


class HtmlExportError(TextExportError):
    """Fixed safe feedback for incomplete or oversized offline exports."""


def _invalid():
    raise HtmlExportError('正文导出数据无效，请刷新文档后重试') from None


def _text(value, maximum, check, *, multiline=False):
    if type(value) is not str or len(value) > maximum:
        _invalid()
    size = 0
    for start in range(0, len(value), 4096):
        check()
        part = value[start:start + 4096]
        if any(0xD800 <= ord(char) <= 0xDFFF or ord(char) == 127
               or ord(char) < 32 and not (multiline and char in '\t\r\n')
               for char in part):
            _invalid()
        size += len(part.encode('utf-8'))
        if size > maximum:
            _invalid()
    return size


class _Output:
    def __init__(self, check):
        self.check, self.parts = check, []
        self.size = 3  # text_exports' UTF-8 BOM

    def ensure(self, amount):
        self.check()
        if amount > MAX_EXPORT_BYTES - self.size:
            raise HtmlExportError('离线 HTML 超出单次 128MiB 限制，请选择单篇后导出')

    def append(self, value):
        self.check()
        amount = len(value.encode('utf-8'))
        self.ensure(amount)
        self.parts.append(value)
        self.size += amount

    def finish(self):
        self.check()
        result = ''.join(self.parts)
        self.check()
        return result


def _png_uri(value, *, check, maximum):
    """Encode only a validated raster, with no codec import or metadata."""
    value = validate_raster(value)
    check()
    compressor = zlib.compressobj(6)
    compressed = bytearray()
    raw = value['data']
    stride = value['stride']
    # Filter bytes and zlib overhead are bounded in addition to the raster.
    ceiling = MAX_RASTER_BYTES + 128 * 1024

    def consume(chunk):
        check()
        if len(compressed) + len(chunk) > ceiling:
            raise HtmlExportError('图片编码超出离线导出限制，请选择单篇后重试')
        compressed.extend(chunk)
        if 4 * ((len(compressed) + 80 + 2) // 3) + 22 > maximum:
            raise HtmlExportError('离线 HTML 超出单次 128MiB 限制，请选择单篇后导出')

    for offset in range(0, len(raw), stride):
        check()
        consume(compressor.compress(b'\x00' + raw[offset:offset + stride]))
    consume(compressor.flush())

    def chunk(kind, data):
        check()
        return (struct.pack('>I', len(data)) + kind + data
                + struct.pack('>I', zlib.crc32(data, zlib.crc32(kind)) & 0xffffffff))

    png = (b'\x89PNG\r\n\x1a\n'
           + chunk(b'IHDR', struct.pack('>IIBBBBB', value['width'], value['height'], 8, 6, 0, 0, 0))
           + chunk(b'IDAT', bytes(compressed)) + chunk(b'IEND', b''))
    check()
    expected = 22 + 4 * ((len(png) + 2) // 3)
    if expected > maximum:
        raise HtmlExportError('离线 HTML 超出单次 128MiB 限制，请选择单篇后导出')
    parts = ['data:image/png;base64,']
    # Chunk boundaries are multiples of three, so only the last can be padded.
    for start in range(0, len(png), 48 * 1024):
        check()
        parts.append(base64.b64encode(png[start:start + 48 * 1024]).decode('ascii'))
    check()
    return ''.join(parts)


def _selection(pages, title, doc_key, cache_stamp, check):
    if (type(pages) is not list or not 1 <= len(pages) <= body_preview.MAX_PAGES
            or type(doc_key) is not str or not _KEY.fullmatch(doc_key)
            or type(cache_stamp) is not str or cache_stamp and not _HEX.fullmatch(cache_stamp)):
        _invalid()
    _text(title, 2048, check)
    if len(title) > 512:
        _invalid()
    selected, seen = [], set()
    text_bytes = html_bytes = images = downloaded = 0
    for page in pages:
        check()
        if type(page) is not dict:
            _invalid()
        page_id = page.get('id')
        if type(page_id) is not str or not _KEY.fullmatch(page_id) or page_id in seen:
            _invalid()
        seen.add(page_id)
        page_title = page.get('title', '')
        _text(page_title, 2048, check)
        if len(page_title) > 512:
            _invalid()
        level = page.get('level', 0)
        if type(level) is not int or not 0 <= level <= 32:
            _invalid()
        text = page.get('text', '')
        text_bytes += _text(text, body_preview.MAX_PAGE_BYTES, check, multiline=True)
        if text_bytes > body_preview.MAX_PAGE_TEXT_BYTES:
            _invalid()
        error = page.get('error', '')
        if type(error) is not str or error not in ('', _PAGE_ERROR):
            _invalid()
        entries = page.get('images', [])
        if type(entries) is not list or len(entries) > 200:
            _invalid()
        images += len(entries)
        if images > preview_images.MAX_PREVIEW_IMAGES:
            raise HtmlExportError('离线 HTML 每次最多包含 200 张图片，请缩小范围后导出')
        fragment = page.get('html', '')
        try:
            aio_layout.validate_fragment(fragment, image_count=len(entries), check=check)
        except aio_layout.LayoutError:
            raise HtmlExportError('正文排版校验失败，请重新抓取后导出') from None
        html_bytes += len(fragment.encode('utf-8'))
        if html_bytes > body_preview.MAX_HTML_BYTES:
            raise HtmlExportError('正文排版超出离线导出限制，请选择单篇后重试')
        checked_images, keys = [], set()
        for item in entries:
            check()
            if type(item) is not dict:
                _invalid()
            key, status = item.get('key'), item.get('status')
            if (type(key) is not str or not _HEX.fullmatch(key) or key in keys
                    or type(status) is not str or status not in ('downloaded', 'failed')):
                _invalid()
            keys.add(key)
            name = item.get('name', '')
            _text(name, 1024, check)
            if len(name) > 256:
                _invalid()
            checked_images.append({'key': key, 'status': status, 'name': name})
            downloaded += status == 'downloaded'
        selected.append({'id': page_id, 'title': page_title, 'level': level, 'text': text, 'html': fragment,
                         'error': error, 'images': checked_images})
    if downloaded and not _HEX.fullmatch(cache_stamp):
        raise HtmlExportError('本地图片存档标记缺失，请刷新文档后导出')
    return selected, downloaded


def _registered_asset(doc_key, page_id, image_key, cache_stamp, batch):
    """Recheck each page registration even when its PNG is reused across pages."""
    batch.check()
    remaining = batch.deadline - time.monotonic()
    if remaining <= 0:
        batch.stop('timeout')
    selector = {'doc_key': doc_key, 'page_id': page_id, 'image_key': image_key}
    options = {'expected_stamp': cache_stamp, 'offset': 0, 'limit': 1}
    value = local_access.call('local_body_asset_chunk', selector, options,
        check=batch.check, timeout=min(60.0, remaining))['result']
    body_cache.validate_chunk(selector, options, value)
    batch.body_transferred += len(base64.b64decode(value['data_base64'], validate=True))
    batch.check()
    return value['asset_id']


def document_for_pages(pages, title, *, doc_key, cache_stamp, check=None):
    """Return one inert offline HTML document from the current local selection.

    Downloaded images must still be readable under cache_stamp. A changed,
    unavailable or expired image selection rejects the whole export before the
    caller writes a file. Already failed captures remain explicit placeholders.
    Older pages without html use escaped text and their registered images.
    """
    if check is not None and not callable(check):
        _invalid()
    callback = check

    def check():
        if callback is not None:
            callback()

    check()
    selected, count = _selection(pages, title, doc_key, cache_stamp, check)

    class ExportBatch(preview_images.BodyPreviewBatch):
        def check(self):
            check()
            super().check()

    batch = ExportBatch(count)
    output = _Output(batch.check)
    anchors = {page['id']: 'page-' + str(index) for index, page in enumerate(selected, 1)}
    links = preview_content.PageLinkIndex(selected, check=batch.check)
    raster_html = {}
    try:
        output.append('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                      '<meta name="viewport" content="width=device-width,initial-scale=1">'
                      '<meta name="referrer" content="no-referrer">'
                      '<meta http-equiv="Content-Security-Policy" content="'
                      + escape(_CSP, quote=True) + '"><title>' + escape(title, quote=True)
                      + '</title><style>' + _STYLE + '</style></head><body><main><header><h1>'
                      + escape(title, quote=True) + '</h1></header>')
        if len(selected) > 1:
            output.append('<nav aria-label="目录"><ol>')
            levels = []
            for page in selected:
                batch.check()
                level = page['level']
                if levels and level > levels[-1]:
                    output.append('<ol>')
                else:
                    while levels and level <= levels[-1]:
                        output.append('</li>')
                        levels.pop()
                        if levels and level <= levels[-1]:
                            output.append('</ol>')
                # Only selected ancestors create list levels; partial selections
                # and skipped source levels never invent empty parent items.
                output.append('<li><a href="#' + anchors[page['id']] + '">'
                              + escape(page['title'] or '未命名页面', quote=True) + '</a>')
                levels.append(level)
            while levels:
                output.append('</li>')
                levels.pop()
                if levels:
                    output.append('</ol>')
            output.append('</ol></nav>')
        for page in selected:
            batch.check()
            output.append('<article id="' + anchors[page['id']] + '">')
            if not preview_content.has_page_heading(page):
                output.append('<h2>' + escape(page['title'] or '未命名页面', quote=True) + '</h2>')
            if page['error']:
                output.append('<p class="warning">' + escape(page['error'], quote=True) + '</p>')
            cached, used = {}, set()
            callback_bytes = 0

            def image_html(index, presentation=None):
                nonlocal callback_bytes
                batch.check()
                used.add(index)
                layout = presentation or {}
                cache_key = (index, layout.get('data-fit'), layout.get('height'),
                             layout.get('data-position'), layout.get('column_ratio'))
                if cache_key not in cached:
                    image = page['images'][index]
                    name = escape(image['name'] or f'图片 {index + 1}', quote=True)
                    if image['status'] != 'downloaded':
                        cached[cache_key] = '<span class="missing">' + name + '：图片未下载，请重新抓取</span>'
                    else:
                        asset_id = _registered_asset(doc_key, page['id'], image['key'], cache_stamp, batch)
                        # Browsers crop at the actual viewport width using
                        # bounded CSS. Retain the full anonymous safe raster so
                        # resizing does not crop an already cropped cover.
                        if asset_id not in raster_html:
                            pixels = preview_images.cached_body_resource(doc_key, page['id'], image['key'],
                                                                         cache_stamp, batch)
                            batch.check()
                            value = validate_raster(pixels.value)
                            uri = _png_uri(value, check=batch.check,
                                           maximum=MAX_EXPORT_BYTES - output.size - callback_bytes)
                            batch.check()
                            raster_html[asset_id] = (uri, value['width'], value['height'])
                            del value, pixels
                        uri, width, height = raster_html[asset_id]
                        cached[cache_key] = (uri, width, height, name)
                result = cached[cache_key]
                if type(result) is tuple:
                    uri, width, height, name = result
                    layout = presentation or {}
                    shown = layout.get('width', str(width))
                    height_attr = ''
                    style = 'max-width:100%;height:auto'
                    if layout.get('data-fit') == 'cover' and layout.get('height'):
                        height_attr = ' height="' + layout['height'] + '"'
                        style = ('max-width:100%;height:' + layout['height']
                                 + 'px;object-fit:cover;object-position:50% '
                                 + layout.get('data-position', '50') + '%')
                    result = ('<img src="' + uri + '" width="' + shown + '"' + height_attr
                              + ' style="' + style + '" alt="' + name + '">')
                # The same placeholder may recur. Charge every expansion before
                # the shared fragment renderer builds its joined output.
                callback_bytes += len(result.encode('utf-8'))
                output.ensure(callback_bytes)
                return result

            if page['html']:
                missing_links = False
                def page_link(target):
                    nonlocal missing_links
                    resolved = links.resolve(target)
                    if resolved is None:
                        missing_links = True
                        return None
                    index, block = resolved
                    return '#' + (block or anchors[selected[index]['id']])
                rendered = preview_content.render_fragment(page['html'], image_count=len(page['images']),
                    image_html=image_html, image_layout=image_html, page_link=page_link,
                    anchor_name=lambda name: (links.resolve(page['id'] + '#' + name) or (0, ''))[1],
                    external_link=lambda href: href if aio_layout.safe_link(href) == href else None,
                    check=batch.check)
                output.append(rendered)
                del rendered
                if missing_links:
                    output.append('<p class="warning">' + preview_content.MISSING_LINK_NOTICE + '</p>')
            else:
                text = page['text'] or ('（空白页）' if not page['images'] and not page['error'] else '')
                if text:
                    output.append('<p>' + escape(text, quote=True).replace('\n', '<br>') + '</p>')
            # Do not lose registered images when reading a legacy or partial
            # layout that did not carry an in-place placeholder.
            for index in range(len(page['images'])):
                if index not in used:
                    callback_bytes = 0
                    output.append('<p>' + image_html(index) + '</p>')
            output.append('</article>')
        output.append('</main></body></html>')
        batch.check()
        return output.finish()
    except (ImageProbeError, LocalAccessError, preview_images.PreviewStopped):
        raise HtmlExportError('图片未能完整读取，请刷新文档后重新导出') from None
    finally:
        batch.cancel()

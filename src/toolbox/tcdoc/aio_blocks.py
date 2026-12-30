"""Bounded, side-effect-free Tencent smart-document block rendering.

The caller owns authentication, pagination, and image downloading. Unknown
content and unresolved children stay explicit. Image URLs are transient output
and must not be logged or persisted by callers.
"""
from __future__ import annotations

import re
import math
import hashlib
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit

if __package__:
    from .aio_embeds import EmbedRenderer
    from .aio_tables import TableRenderer
    from .aio_layout import LayoutRenderer, background_color, reference_annotation, safe_link
    from .aio_canvas import CanvasError, render_canvas
else:  # Standalone, isolated parser validation.
    from aio_embeds import EmbedRenderer
    from aio_tables import TableRenderer
    from aio_layout import LayoutRenderer, background_color, reference_annotation, safe_link
    from aio_canvas import CanvasError, render_canvas

MAX_BLOCKS = 20_000
MAX_DEPTH = 64
MAX_TEXT_BYTES = 1024 * 1024
MAX_IMAGES = 200
MAX_PARTS = 20_000
MAX_URL = 4096
MAX_GENERATED_BYTES = 32 * 1024 * 1024
_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_SPACE = re.compile(r'(?:[A-Za-z0-9_-]{1,256}|[0-9]{1,20}\$[A-Za-z0-9_-]{1,256})\Z')
_KIND = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_PAGES = frozenset(('page', 'smartsheet_page'))
_TEXT = frozenset(('text', 'header1', 'header2', 'header3', 'header4', 'header5',
                   'header6', 'bulleted_list', 'numbered_list', 'quote', 'code'))
_CONTAINERS = frozenset(('page', 'smartsheet_page', 'column_list', 'column', 'callout',
                         'simple_table', 'simple_table_row', 'simple_table_cell'))
# These decorate existing visible text; annotation payloads are never fetched.
_DECORATIONS = frozenset(('b', 'i', 's', 'u', 'c', 'a', 'h', 'f', 't', 'p',
                          'ql', 'bql', 'e', 'g', 'color',
                          'background', 'background_color', 'text_color'))
_FILE_META = frozenset(('fileClassify', 'fileName', 'fileObjKey', 'fileShowType',
                        'fileSize', 'fileType', 'height', 'width', 'title'))
_EMBEDS = frozenset(('hina_mind_map', 'hina_flow_chart'))
_WARNING_MESSAGES = {
    **dict.fromkeys(('richtext_bql', 'layout_link'),
        '部分引用无法定位可用目标，已保留原文并停用跳转。'),
    'layout_missing_anchor': '部分引用的目标段落已不可用，已保留原文并停用跳转。',
    **dict.fromkeys(('richtext_t', 'richtext_p', 'richtext_ql', 'richtext_f',
                    'richtext_g', 'richtext_unknown', 'block_color', 'layout_compatibility'),
        '部分文字样式或引用使用兼容显示。'),
    **dict.fromkeys(('image_source', 'layout_image_limit', 'page_icon',
                    'page_cover_position', 'column_ratio', 'simple_table_order',
                    'simple_table_row', 'simple_table_cell', 'simple_table_columns'),
        '部分封面、图标、分栏或表格排版使用兼容显示。'),
    **dict.fromkeys(('canvas_tree_layout', 'canvas_scaled', 'canvas_geometry_approximate',
                    'canvas_style_unsupported', 'canvas_text_layout', 'canvas_font_substitution'),
        '思维导图与流程图已重建为静态图片，布局、主题、字体、换行和节点位置可能与编辑器不同。'),
    'canvas_content_unsupported': '部分画布效果无法还原，已保留可读取文字与可用图形。',
    **dict.fromkeys(('canvas_input', 'canvas_format', 'canvas_limit',
                    'canvas_dependency', 'canvas_unsupported'),
        '部分画布未能生成静态图片，已保留可读取文字。'),
}


class AioBlocksError(ValueError):
    """Rejected input; reason is a fixed code without document data."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__('Smart-document block parsing failed: ' + reason)


def _fail(reason):
    raise AioBlocksError(reason) from None


def _id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


class _Parser:
    def __init__(self, page_id, records, embeds, tables, check, document_key=None):
        if (not _id(page_id) or type(records) is not dict
                or document_key is not None and not _id(document_key)
                or check is not None and not callable(check)):
            _fail('input')
        blocks = records.get('block')
        if type(blocks) is not dict or len(blocks) > MAX_BLOCKS:
            _fail('limit' if type(blocks) is dict else 'input')
        self.page_id, self.blocks, self.check = page_id, blocks, check
        self.document_key = document_key
        if embeds is None:
            embeds = {}
        if (type(embeds) is not dict or len(embeds) > MAX_BLOCKS
                or any(not _id(key) for key in embeds)):
            _fail('embed-binding')
        self.embeds, self.used_embeds = embeds, set()
        if tables is None:
            tables = {}
        if (type(tables) is not dict or len(tables) > MAX_BLOCKS
                or any(not _id(key) for key in tables)):
            _fail('table-binding')
        self.tables, self.used_tables = tables, set()
        self.seen, self.active = set(), set()
        self.unsupported, self.missing, self.sources = [], [], []
        self._unsupported, self._missing = set(), set()
        self.warnings, self._warnings = [], set()
        self._mapped_anchor_links = set()
        self.parts = self.text_bytes = self.steps = 0
        self.generated_bytes = 0
        self.space = None
        self.layout = LayoutRenderer(self.checkpoint, _fail, link=self.page_link,
                                     image_reference=self.inline_image_reference, note=self.warn)
        self.layout_html = {}
        self.media = {}
        self.embed_renderer = EmbedRenderer(self.text, self.note, self.checkpoint, _fail)
        self.table_renderer = TableRenderer(self.text, self.note, self.checkpoint,
                                            _fail, self.image_reference, self.embed_renderer)

    def checkpoint(self):
        self.steps += 1
        if self.check is not None:
            self.check()
        if self.steps > MAX_BLOCKS * 8:
            _fail('limit')

    def note(self, reason):
        if reason not in self._unsupported:
            self._unsupported.add(reason)
            self.unsupported.append(reason)

    def warn(self, reason):
        """Visible content is retained; only its presentation is approximate."""
        if reason not in _WARNING_MESSAGES:
            reason = 'layout_compatibility'
        if reason not in self._warnings:
            self._warnings.add(reason)
            self.warnings.append(reason)

    def text(self, value, *, maximum=MAX_TEXT_BYTES):
        if type(value) is not str or len(value) > maximum:
            _fail('richtext')
        if any(0xD800 <= ord(c) <= 0xDFFF or ord(c) == 127
               or ord(c) < 32 and c not in '\t\r\n' for c in value):
            _fail('richtext')
        size = len(value.encode('utf-8'))
        if size > maximum:
            _fail('limit')
        self.text_bytes += size
        self.parts += 1
        if self.text_bytes + self.parts * 2 > MAX_TEXT_BYTES or self.parts > MAX_PARTS:
            _fail('limit')
        return value

    def rich(self, value):
        if type(value) is str:
            return self.text(value)
        if type(value) is not list or len(value) > MAX_PARTS:
            _fail('richtext')
        parts = []
        for segment in value:
            self.checkpoint()
            if (type(segment) is not list or not 1 <= len(segment) <= 2
                    or type(segment[0]) is not str):
                _fail('richtext')
            visible = segment[0]
            if len(segment) == 2:
                annotations = segment[1]
                if type(annotations) is not list or len(annotations) > 64:
                    _fail('richtext')
                for annotation in annotations:
                    if (type(annotation) is not list or not 1 <= len(annotation) <= 8
                            or type(annotation[0]) is not str
                            or not _KIND.fullmatch(annotation[0])):
                        _fail('richtext')
                    if annotation[0] not in _DECORATIONS:
                        self.warn('richtext_unknown')
                    code = annotation[0]
                    payload = annotation[1] if len(annotation) > 1 else None
                    if code in ('t', 'p', 'ql'):
                        reference = reference_annotation(code, payload)
                        if reference is None:
                            self.warn('richtext_' + code)
                        elif code in ('p', 'ql'):
                            visible = reference[1]
                    elif code in ('bql', 'f'):
                        # These payloads do not identify any fetched page/block
                        # in the verified corpus. Preserve the segment and mark
                        # the unresolved semantic instead of inventing a link.
                        self.warn('richtext_' + code)
                    elif code == 'g' and payload != 'default_background' and background_color(payload) is None:
                        self.warn('richtext_g')
            parts.append(self.text(visible))
        return ''.join(parts)

    def page_link(self, value):
        """Map only an exact current-document route to a local page."""
        selected = safe_link(value)
        if selected is None or self.document_key is None or selected.startswith('tcdoc-page:/'):
            return selected
        parts = urlsplit(selected)
        if (parts.scheme != 'https' or parts.hostname != 'docs.qq.com'
                or parts.path != '/aio/' + self.document_key):
            return selected
        fields = [item for key, item in parse_qsl(parts.query, max_num_fields=32) if key == 'p']
        if len(fields) != 1 or not _id(fields[0]):
            return selected
        suffix = ''
        if parts.fragment:
            if not parts.fragment.startswith('block-') or not _id(parts.fragment[6:]):
                return selected
            suffix = '#' + parts.fragment
        target = 'tcdoc-page:/' + fields[0] + suffix
        if suffix and fields[0] == self.page_id:
            self._mapped_anchor_links.add(target)
        return target

    def close_page_links(self, fragment):
        """Bind remapped self-page references to actual generated anchors.

        Only a pair of generated link tags may be removed. The original text
        and every other token remain unchanged, then the normal strict layout
        validator still checks the completed fragment. Merely having a record
        does not establish a target: it may be unreachable or inside a child
        page whose body was intentionally not absorbed here.
        """
        if not self._mapped_anchor_links:
            return fragment
        self.layout.bounded(fragment)
        candidates = self._mapped_anchor_links

        class Links(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=False)
                self.parts, self.links, self.ids = [], [], set()

            def handle_starttag(self, tag, attrs):
                values = dict(attrs)
                if 'id' in values:
                    self.ids.add(values['id'])
                target = values.get('href') if tag == 'a' else None
                target = target if target in candidates else None
                if tag == 'a':
                    self.links.append(target)
                self.parts.append((self.get_starttag_text(), target))

            def handle_endtag(self, tag):
                if tag == 'a' and not self.links:
                    _fail('layout')
                target = self.links.pop() if tag == 'a' else None
                self.parts.append(('</' + tag + '>', target))

            def handle_data(self, value):
                self.parts.append((value, None))

            def handle_entityref(self, name):
                self.parts.append(('&' + name + ';', None))

            def handle_charref(self, name):
                self.parts.append(('&#' + name + ';', None))

            def handle_startendtag(self, tag, attrs):
                _fail('layout')

            def handle_comment(self, value):
                _fail('layout')

            def handle_decl(self, value):
                _fail('layout')

            def unknown_decl(self, value):
                _fail('layout')

            def handle_pi(self, value):
                _fail('layout')

        links = Links()
        for start in range(0, len(fragment), 4096):
            self.checkpoint()
            links.feed(fragment[start:start + 4096])
        links.close()
        self.checkpoint()
        if links.links:
            _fail('layout')
        missing = {target for _, target in links.parts
                   if target is not None and target.partition('#')[2] not in links.ids}
        if not missing:
            return fragment
        self.warn('layout_missing_anchor')
        return ''.join(value for value, target in links.parts if target not in missing)

    def record(self, block_id):
        if not _id(block_id):
            _fail('record')
        entry = self.blocks.get(block_id)
        if entry is None:
            if block_id not in self._missing:
                self._missing.add(block_id)
                self.missing.append(block_id)
            return None
        if type(entry) is not dict or type(entry.get('value')) is not dict:
            _fail('record')
        block = entry['value']
        if (block.get('id') != block_id or type(block.get('type')) is not str
                or not _KIND.fullmatch(block['type'])
                or type(block.get('enabled')) is not bool
                or type(block.get('props')) is not dict
                or type(block.get('spaceId')) is not str
                or not _SPACE.fullmatch(block['spaceId'])):
            _fail('record')
        if not block['enabled']:
            _fail('record-disabled')
        if self.space is not None and block['spaceId'] != self.space:
            _fail('tree-space')
        return block

    def children(self, block):
        children = block.get('children', [])
        if type(children) is not list or len(children) > MAX_BLOCKS:
            _fail('record')
        if any(not _id(child) for child in children) or len(set(children)) != len(children):
            _fail('tree-cycle')
        return children

    def own_title(self, block, *, required=False):
        props = block['props']
        if 'title' not in props:
            if required:
                self.note(block['type'] + '_content')
            return None
        return self.rich(props['title'])

    def file(self, block):
        props = block['props']
        name = props.get('fileName')
        if type(name) is not str or not name.strip():
            self.note('file_name')
            name = None
        else:
            name = self.text(name, maximum=1024)
        # A file card exposes its name, not the binary contents. Object keys,
        # classification, and size are metadata, never download targets.
        if any(key not in _FILE_META and value not in (None, '', [], {}, False)
               for key, value in props.items()):
            self.note('file_content')
        return self.join([name, self.own_title(block)])

    def image(self, block):
        self.image_reference(block['props'].get('displaySource'), block['id'])

    def page_media(self, block):
        props, selected = block['props'], {}
        cover = props.get('pageCover') if block['type'] in _PAGES else None
        if cover not in (None, ''):
            index = self.image_reference(cover, block['id'], decorative=True)
            if index is not None:
                selected['cover'] = index
        position = props.get('pageCoverPosition', 50)
        if type(position) in (int, float) and 0 <= position <= 100 and math.isfinite(position):
            selected['position'] = round(position)
        elif position not in (None, ''):
            self.warn('page_cover_position')
        icon = props.get('linkIcon') if block['type'] == 'bookmark' else props.get('pageIcon')
        if type(icon) is str and icon.startswith(('https:', 'http:', 'file:', 'data:')):
            index = self.image_reference(icon, block['id'], decorative=True)
            if index is not None:
                selected['icon'] = index
        elif icon not in (None, ''):
            if (type(icon) is str and len(icon) <= 32
                    and not any(ord(char) < 32 or ord(char) == 127 for char in icon)):
                selected['emoji'] = self.text(icon, maximum=128)
            else:
                self.warn('page_icon')
        self.media[block['id']] = selected

    def column_ratios(self, children):
        if not children:
            return []
        if len(children) > 100:
            _fail('layout-limit')
        ratios = []
        for child in children:
            row = self.record(child)
            ratio = row['props'].get('columnRatio', 1) if row else 1
            if (type(ratio) not in (int, float) or not 0 < ratio <= 1_000_000
                    or not math.isfinite(ratio)):
                self.warn('column_ratio')
                ratio = 1
            ratios.append(ratio)
        total = sum(ratios)
        widths = [max(1, int(100 * value / total)) for value in ratios]
        while sum(widths) > 100:
            largest = max(range(len(widths)), key=widths.__getitem__)
            widths[largest] -= 1
        for index in range(100 - sum(widths)):
            widths[index % len(widths)] += 1
        return widths

    def inline_image_reference(self, source, node):
        return self.image_reference(source, node, decorative=True)

    def image_reference(self, source, node, *, decorative=False):
        issue = self.warn if decorative else self.note
        if type(source) is not str or not 1 <= len(source) <= MAX_URL:
            issue('image_source')
            return
        try:
            parsed = urlsplit(source)
            host = parsed.hostname or ''
            if (parsed.scheme != 'https' or parsed.username is not None
                    or parsed.password is not None or parsed.port not in (None, 443)
                    or parsed.fragment or '\\' in source
                    or any(ord(c) <= 32 or ord(c) == 127 for c in source)
                    or not any(host == base or host.endswith('.' + base)
                               for base in ('docs.qq.com', 'qpic.cn', 'gtimg.com'))):
                raise ValueError
        except ValueError:
            issue('image_source')
            return
        if len(self.sources) >= MAX_IMAGES:
            if decorative:
                self.warn('layout_image_limit')
                return
            _fail('limit')
        self.sources.append({'src': source, 'node': node})
        return len(self.sources) - 1

    def render_layout(self, block, title, children, images=(), *, reference=False, grid=None):
        selected = [self.layout_html.get(child, '') for child in children if child is not None]
        # Each list block owns a single item. Join adjacent generated wrappers so
        # an ordered list keeps 1, 2, 3 instead of restarting at every paragraph.
        grouped, pending, previous = [], [], ''
        def flush():
            if pending:
                grouped.append('<' + previous + '>' + ''.join(pending) + '</' + previous + '>')
                pending.clear()
        for fragment in selected:
            self.checkpoint()
            kind = ('ul' if fragment.startswith('<ul><li') and fragment.endswith('</li></ul>') else
                    'ol' if fragment.startswith('<ol><li') and fragment.endswith('</li></ol>') else '')
            if kind != previous or not kind:
                flush()
                previous = kind
            if kind:
                pending.append(fragment[4:-5])
            else:
                grouped.append(fragment)
        flush()
        self.layout_html[block['id']] = self.layout.block(block, title, grouped, images,
            reference=reference, grid=grid, media=self.media.get(block['id']),
            ratios=self.column_ratios(children) if block['type'] == 'column_list' else None)

    def table(self, block):
        entry = self.tables.get(block['id'])
        if entry is None:
            self.note('smartsheet')
            return self.own_title(block)
        if (type(entry) is not dict
                or set(entry) != {'kind', 'id', 'table_id', 'version', 'chunks'}
                or entry['kind'] != 'smartsheet'
                or not _id(entry['id']) or entry['id'] != block['props'].get('secretId')
                or not _id(entry['table_id']) or entry['table_id'] != block['props'].get('tableId')
                or type(entry['version']) is not int
                or not 0 <= entry['version'] <= 2 ** 53 - 1):
            _fail('table-binding')
        self.used_tables.add(block['id'])
        return self.join([self.own_title(block), self.table_renderer.render(entry, block['id'])])

    def embed(self, block):
        entry = self.embeds.get(block['id'])
        if entry is None:
            self.note(block['type'])
            return self.own_title(block)
        if (type(entry) is not dict or set(entry) != {'kind', 'id', 'version', 'content'}
                or entry['kind'] != block['type']
                or not _id(entry['id']) or entry['id'] != block['props'].get('hinaId')
                or type(entry['version']) is not int
                or not 0 <= entry['version'] <= 2 ** 53 - 1
                or type(entry['content']) is not str):
            _fail('embed-binding')
        self.used_embeds.add(block['id'])
        text = self.join([self.own_title(block),
                          self.embed_renderer.render(entry['kind'], entry['content'])])
        try:
            pictures = render_canvas(entry['kind'], entry['content'],
                                     check=self.checkpoint, note=self.warn)
        except CanvasError as error:
            self.warn('canvas_' + error.reason)
            return text
        if type(pictures) is not list or len(pictures) > 12:
            _fail('canvas')
        size = 0
        for data in pictures:
            self.checkpoint()
            if (type(data) is not bytes or not 33 <= len(data) <= 16 * 1024 * 1024
                    or data[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'):
                _fail('canvas')
            width = int.from_bytes(data[16:20], 'big')
            height = int.from_bytes(data[20:24], 'big')
            if not 1 <= width <= 4096 or not 1 <= height <= 4096 or width * height > 8 * 1024 * 1024:
                _fail('canvas')
            size += len(data)
        if size > 24 * 1024 * 1024 or self.generated_bytes + size > MAX_GENERATED_BYTES:
            self.warn('canvas_limit')
            return text
        if len(self.sources) + len(pictures) > MAX_IMAGES:
            _fail('limit')
        if pictures:
            self.warn('canvas_tree_layout')
        for data in pictures:
            self.checkpoint()
            self.sources.append({'src': 'tcdoc-generated:/' + hashlib.sha256(data).hexdigest(),
                                 'node': block['id'], 'content': data})
        self.generated_bytes += size
        return text

    def walk(self, block_id, parent=None, depth=0, *, columns=None):
        self.checkpoint()
        if depth > MAX_DEPTH or len(self.seen) >= MAX_BLOCKS:
            _fail('limit')
        if block_id in self.active or block_id in self.seen:
            _fail('tree-cycle')
        block = self.record(block_id)
        if block is None:
            return None
        if parent is not None and (block.get('parentId') != parent
                                   or block.get('parentTable') != 'block'):
            _fail('tree-parent')
        self.active.add(block_id)
        self.seen.add(block_id)
        try:
            kind = block['type']
            children = self.children(block)
            if kind in _PAGES or kind in ('bookmark', 'callout'):
                self.page_media(block)
            image_start = len(self.sources)
            if kind in _PAGES and block_id != self.page_id:
                # Another page is a reference, not an instruction to absorb its body.
                title = self.own_title(block, required=True)
                self.render_layout(block, title, [], reference=True)
                return title
            if kind == 'image':
                self.image(block)
                title = self.own_title(block)
            elif kind == 'bookmark':
                props = block['props']
                if (type(props.get('linkName', '')) is not str
                        or type(props.get('linkDescription', '')) is not str):
                    _fail('record')
                title = self.join([self.text(props.get('linkName', '')),
                                   self.text(props['linkDescription'], maximum=8192)
                                   if props.get('linkDescription') else None])
            elif kind == 'file':
                title = self.file(block)
            elif kind in _EMBEDS:
                title = self.embed(block)
            elif kind == 'smartsheet':
                title = self.table(block)
            elif kind in _TEXT:
                if (kind == 'text' and block['props'] in ({}, {'textAlign': 'center'})
                        and not children):
                    title = self.text('')  # Explicit empty paragraph.
                else:
                    title = self.own_title(block, required=True)
            elif kind == 'divider':
                title = None
            elif kind in _CONTAINERS:
                title = self.own_title(block) if kind not in _PAGES else None
            else:
                self.note(kind)
                title = self.own_title(block)
            images = tuple(range(image_start, len(self.sources)))
            grid = self.table_renderer.last_grid if kind == 'smartsheet' and block_id in self.used_tables else None
            if kind == 'simple_table':
                order = block['props'].get('tableColumnOrder')
                if (type(order) is not list or len(order) > 512
                        or any(not _id(key) for key in order) or len(set(order)) != len(order)):
                    self.warn('simple_table_order')
                    order = None
                rows = []
                for child in children:
                    row = self.record(child)
                    if row is not None and row['type'] != 'simple_table_row':
                        self.note('simple_table_row')
                    rows.append(self.walk(child, block_id, depth + 1, columns=order))
                self.render_layout(block, title, children, images)
                return self.join(([title] if title is not None else []) + rows)
            if kind == 'simple_table_row':
                keys, by_key = [], {}
                for child in children:
                    cell = self.record(child)
                    if cell is not None:
                        if cell['type'] != 'simple_table_cell':
                            self.note('simple_table_cell')
                        key = cell['props'].get('columnKey')
                        if not _id(key) or key in keys:
                            _fail('record')
                        keys.append(key)
                        by_key[key] = child
                    else:
                        keys.append(None)
                if columns is not None:
                    if any(key not in keys for key in columns):
                        self.note('simple_table_columns')
                    elif len(set(keys) - set(columns)):
                        self.warn('simple_table_order')
                    ordered = [by_key.get(key) for key in columns]
                    ordered.extend(child for key, child in by_key.items() if key not in columns)
                else:
                    ordered = children
                cells = [self.walk(child, block_id, depth + 1) if child is not None else None
                         for child in ordered]
                self.render_layout(block, title, ordered, images)
                return self.join(cells, separator='\t', keep_empty=True)
            body = [self.walk(child, block_id, depth + 1) for child in children]
            self.render_layout(block, title, children, images, grid=grid)
            return self.join(([title] if title is not None else []) + body)
        finally:
            self.active.remove(block_id)

    @staticmethod
    def join(parts, *, separator='\n', keep_empty=False):
        selected = ([part if part is not None else '' for part in parts] if keep_empty
                    else [part for part in parts if part is not None])
        if not selected:
            return None
        value = separator.join(selected)
        if len(value) > MAX_TEXT_BYTES or len(value.encode('utf-8')) > MAX_TEXT_BYTES:
            _fail('limit')
        return value

    def parse(self):
        self.checkpoint()
        root = self.record(self.page_id)
        if root is None or root['type'] not in _PAGES:
            _fail('root')
        self.space = root['spaceId']
        if root['type'] == 'smartsheet_page':
            self.note('smartsheet_page')
        if 'title' in root['props']:
            self.rich(root['props']['title'])
        if 'children' not in root:
            # Three reads confirmed this representation for collection rows
            # without a separate body. Never invent text from collection fields.
            if root['type'] != 'smartsheet_page' and not (root.get('parentTable') == 'collection'
                    and set(root['props']) == {'title'}):
                self.note('page_children')
        result = self.walk(self.page_id)
        if set(self.embeds) != self.used_embeds:
            _fail('embed-binding')
        if set(self.tables) != self.used_tables:
            _fail('table-binding')
        self.checkpoint()
        fragment = self.close_page_links(self.layout_html.get(self.page_id, ''))
        if self.warnings:
            messages = list(dict.fromkeys(_WARNING_MESSAGES[code] for code in self.warnings))
            explanation = self.layout.tag('p', self.layout.literal('排版说明：' + ''.join(messages)),
                                          style='color:#808080')
            if not fragment.endswith('</div>'):
                _fail('layout')
            fragment = fragment[:-6] + explanation + '</div>'
        return {'text': result if result is not None else '', 'sources': self.sources,
                'html': self.layout.finish(fragment, len(self.sources)),
                'unsupported': self.unsupported, 'missing': self.missing, 'warnings': tuple(self.warnings)}


def parse_page(page_id, records, *, embeds=None, tables=None, check=None, document_key=None):
    """Render merged records in children order; incomplete content stays explicit.

    records is the merged records mapping, not an API envelope. The caller must
    finish pagination and bind the requested page/document. check exceptions
    propagate unchanged. This module has no network, storage, or UI dependency.
    """
    return _Parser(page_id, records, embeds, tables, check, document_key).parse()

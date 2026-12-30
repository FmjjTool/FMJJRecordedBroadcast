"""Bounded text extraction for already-bound smart-document embeds.

Only verified JSON mind-map and uncompressed mxGraph XML structures are read.
The callbacks share the page's output budget, cancellation, and safe errors.
This module performs no I/O and never follows links or attachment references.
"""
from __future__ import annotations

import json
import math
import re
from html.parser import HTMLParser
from xml.etree import ElementTree

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_NODES = 20_000
MAX_DEPTH = 64
_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_FLOW_ID = re.compile(r'[A-Za-z0-9_.:-]{1,256}\Z')
_EMPTY = (None, '', False, [], {})
_TOPIC = frozenset(('id', 'title', 'children', 'summaries', 'boundaries',
                    'extensions', 'position', 'style', 'structureClass', 'collapse',
                    'freshTitle'))
_RICH_STYLE = frozenset(('paddingLeft', 'paddingRight', 'paddingTop', 'paddingBottom',
                         'whiteSpaceType', 'anchorCenter', 'columnNumber', 'columnSpace',
                         'handingChar4OneLine', 'handingMaxSpace', 'tailWhitespaceCalculation'))
_RICH_BOOL = frozenset(('anchorCenter', 'handingChar4OneLine'))
# Fixed structure enum of the public mind-map editor, not a title or topic ID.
_SKELETON_STRUCTURES = frozenset(('right', 'left', 'down', 'up', 'balanced', 'unbalanced',
    'balanced_clockwise', 'unbalanced_clockwise', 'tree', 'tree.left', 'fishbone',
    'fishbone.left', 'timeline', 'timeline.left', 'timeline.vertical', 'timeline.through'))
_XML_ATTRS = {
    'mxfile': frozenset(), 'diagram': frozenset(('id',)),
    'mxGraphModel': frozenset(('arrows', 'connect', 'dx', 'dy', 'fold', 'grid',
        'gridColor', 'gridSize', 'guides', 'page', 'pageHeight', 'pageScale',
        'pageStyle', 'pageTheme', 'pageWidth', 'tooltips')),
    'root': frozenset(),
    'mxCell': frozenset(('id', 'parent', 'style', 'value', 'vertex', 'edge',
                         'source', 'target', 'connectable', 'visible', 'collapsed')),
    'mxGeometry': frozenset(('as', 'height', 'width', 'x', 'y', 'relative')),
    'mxPoint': frozenset(('as', 'x', 'y')), 'Array': frozenset(('as',)),
}
_XML_CHILDREN = {'mxfile': frozenset(('diagram',)), 'diagram': frozenset(('mxGraphModel',)),
                 'mxGraphModel': frozenset(('root',)), 'root': frozenset(('mxCell',)),
                 'mxCell': frozenset(('mxGeometry',)),
                 'mxGeometry': frozenset(('mxPoint', 'Array')),
                 'Array': frozenset(('mxPoint',)), 'mxPoint': frozenset()}


def _identifier(value):
    return type(value) is str and _ID.fullmatch(value) is not None


class _Label(HTMLParser):
    _TAGS = frozenset(('div', 'p', 'span', 'b', 'strong', 'i', 'em', 'u', 's',
                        'strike', 'br', 'font', 'sub', 'sup', 'code', 'a',
                        'h1', 'h2', 'h3', 'h4', 'h5', 'h6'))
    _BREAKS = frozenset(('div', 'p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'))
    _ATTRS = frozenset(('style', 'class', 'align', 'color', 'face', 'size'))

    def __init__(self, owner):
        super().__init__(convert_charrefs=True)
        self.owner, self.parts, self.suppressed, self.depth = owner, [], [], 0

    def handle_starttag(self, tag, attrs):
        self.owner.check()
        self.depth += 1
        if self.depth > MAX_DEPTH:
            self.owner.fail('limit')
        if tag in ('script', 'style') or self.suppressed:
            self.suppressed.append(tag)
            self.owner.incomplete()
            return
        if tag not in self._TAGS:
            self.owner.incomplete()
        for key, value in attrs:
            if (key not in self._ATTRS or value is not None
                    and re.search(r'url\s*\(|(?:https?|data|javascript):', value, re.I)):
                self.owner.incomplete()
        if tag == 'br':
            self.parts.append('\n')
            self.depth -= 1
        elif tag in self._BREAKS and self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag != 'br':
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.owner.check()
        self.depth = max(0, self.depth - 1)
        if self.suppressed:
            if tag == self.suppressed[-1]:
                self.suppressed.pop()
            return
        if tag in self._BREAKS and self.parts and not self.parts[-1].endswith('\n'):
            self.parts.append('\n')

    def handle_data(self, data):
        self.owner.check()
        if not self.suppressed:
            self.parts.append(data)

    def handle_comment(self, data):
        self.owner.incomplete()

    def handle_decl(self, decl):
        self.owner.incomplete()

    def unknown_decl(self, data):
        self.owner.incomplete()


class EmbedRenderer:
    def __init__(self, text, note, check, fail):
        self.text, self.note, self.check, self.fail = text, note, check, fail
        self.raw_bytes = self.nodes = 0
        self.kind = None

    def incomplete(self):
        self.note(self.kind + '_content')

    def tick(self, depth=0):
        self.check()
        self.nodes += 1
        if depth > MAX_DEPTH or self.nodes > MAX_NODES:
            self.fail('limit')

    def unknown(self, value, allowed):
        if any(key not in allowed and item not in _EMPTY for key, item in value.items()):
            self.incomplete()

    def metadata(self, value, strings=(), numbers=(), booleans=()):
        for key in strings:
            if key in value and type(value[key]) is not str:
                self.fail('embed-format')
        for key in numbers:
            if key in value and (type(value[key]) not in (int, float)
                                 or type(value[key]) is float and not math.isfinite(value[key])):
                self.fail('embed-format')
        for key in booleans:
            if key in value and type(value[key]) is not bool:
                self.fail('embed-format')

    def join(self, parts):
        # All visible leaf strings already count against the caller's budget.
        value = '\n'.join(part for part in parts if part is not None)
        if len(value.encode('utf-8')) > 1024 * 1024:
            self.fail('limit')
        return value

    def render(self, kind, content):
        self.kind = kind
        if type(content) is not str or len(content) > MAX_INPUT_BYTES:
            self.fail('limit')
        try:
            size = len(content.encode('utf-8'))
        except UnicodeError:
            self.fail('embed-format')
        self.raw_bytes += size
        if self.raw_bytes > MAX_INPUT_BYTES:
            self.fail('limit')
        self.check()
        if kind == 'hina_mind_map':
            return self.mind(content)
        if kind == 'hina_flow_chart':
            return self.flow(content)
        self.fail('embed-format')

    def load_json(self, content):
        depth, quoted, escaped = 0, False, False
        for index, char in enumerate(content):
            if index % 1024 == 0:
                self.check()
            if quoted:
                if escaped:
                    escaped = False
                elif char == '\\':
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in '[{':
                depth += 1
                if depth > MAX_DEPTH:
                    self.fail('limit')
            elif char in ']}':
                depth -= 1
                if depth < 0:
                    self.fail('embed-format')
        if depth or quoted:
            self.fail('embed-format')

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    self.fail('embed-format')
                result[key] = value
            return result

        def invalid_constant(value):
            self.fail('embed-format')

        try:
            value = json.loads(content, object_pairs_hook=pairs, parse_constant=invalid_constant)
        except (ValueError, RecursionError) as error:
            # Preserve the caller's fixed-code error and cancellation identity.
            if hasattr(error, 'reason'):
                raise
            self.fail('embed-format')
        stack = [(value, 0)]
        while stack:
            item, depth = stack.pop()
            self.tick(depth)
            if type(item) is dict:
                stack.extend((entry, depth + 1) for entry in item.values())
                stack.extend((key, depth + 1) for key in item)
            elif type(item) is list:
                stack.extend((entry, depth + 1) for entry in item)
            elif type(item) is str:
                if any(0xD800 <= ord(c) <= 0xDFFF or ord(c) == 127
                       or ord(c) < 32 and c not in '\t\r\n' for c in item):
                    self.fail('embed-format')
            elif type(item) is float and not math.isfinite(item):
                self.fail('embed-format')
        return value

    def rich_title(self, value, depth=0):
        self.check()
        if type(value) is str:
            return self.text(value)
        if type(value) is not dict or depth > MAX_DEPTH:
            self.fail('embed-format' if depth <= MAX_DEPTH else 'limit')
        kind = value.get('type')
        if kind == 'text':
            self.unknown(value, {'type', 'text', 'color'})
            self.metadata(value, strings=('color',))
            if type(value.get('text')) is not str:
                self.fail('embed-format')
            return self.text(value['text'])
        if kind not in ('document', 'paragraph'):
            self.incomplete()
            return None
        self.unknown(value, {'type', 'children'} | (_RICH_STYLE if kind == 'document' else set()))
        if kind == 'document':
            self.metadata(value, strings=('tailWhitespaceCalculation',), booleans=_RICH_BOOL,
                          numbers=_RICH_STYLE - _RICH_BOOL - {'tailWhitespaceCalculation'})
        children = value.get('children')
        if type(children) is not list:
            self.fail('embed-format')
        parts = [self.rich_title(child, depth + 1) for child in children]
        if kind == 'document':
            return self.join(parts)
        return ''.join(part for part in parts if part is not None)

    def mind(self, content):
        value = self.load_json(content)
        if type(value) is not dict or type(value.get('content')) is not list or not value['content']:
            self.fail('embed-format')
        self.unknown(value, {'content', 'metaData'})
        metadata = value.get('metaData', {})
        if type(metadata) is not dict:
            self.fail('embed-format')
        self.unknown(metadata, {'creatorName', 'createTime'})
        self.metadata(metadata, strings=('creatorName', 'createTime'))
        parts = []
        for sheet in value['content']:
            self.check()
            if type(sheet) is not dict or not _identifier(sheet.get('id')):
                self.fail('embed-format')
            self.unknown(sheet, {'id', 'title', 'theme', 'rootTopic'})
            theme = sheet.get('theme', {})
            if type(theme) is not dict:
                self.fail('embed-format')
            self.unknown(theme, {'topic'})
            self.metadata(theme, strings=('topic',))
            if 'title' in sheet and sheet['title'] != '':
                parts.append(self.rich_title(sheet['title']))
            parts.append(self.topic(sheet.get('rootTopic'), set(), 0))
        visible = self.join(parts)
        if not visible.strip():
            self.incomplete()
        return visible

    def topic(self, value, seen, depth):
        self.check()
        if depth > MAX_DEPTH:
            self.fail('limit')
        if (type(value) is not dict or not _identifier(value.get('id'))
                or 'title' not in value or value['id'] in seen):
            self.fail('embed-format')
        seen.add(value['id'])
        self.unknown(value, _TOPIC)
        self.metadata(value, strings=('structureClass',), booleans=('collapse', 'freshTitle'))
        if value.get('boundaries') not in _EMPTY:
            self.incomplete()
        extensions = value.get('extensions', {})
        if type(extensions) is not dict:
            self.fail('embed-format')
        for namespace, extension in extensions.items():
            if type(extension) is not dict:
                self.fail('embed-format')
            allowed = {'type', 'enable'}
            if namespace == 'skeleton.structure':
                allowed.add('mainTopic')
                if 'mainTopic' in extension:
                    selected = extension['mainTopic']
                    if type(selected) is not str:
                        self.fail('embed-format')
                    if selected not in _SKELETON_STRUCTURES:
                        self.incomplete()
            self.unknown(extension, allowed)
            self.metadata(extension, strings=('type',), booleans=('enable',))
        for key, allowed in (('position', {'x', 'y'}), ('style', {'color'})):
            if key in value:
                if type(value[key]) is not dict:
                    self.fail('embed-format')
                self.unknown(value[key], allowed)
                self.metadata(value[key], strings=('color',) if key == 'style' else (),
                              numbers=('x', 'y') if key == 'position' else ())
        children = value.get('children', {})
        if type(children) is not dict:
            self.fail('embed-format')
        self.unknown(children, {'attached', 'detached', 'summary'})
        for group in ('attached', 'detached', 'summary'):
            if type(children.get(group, [])) is not list:
                self.fail('embed-format')
        summaries = value.get('summaries', [])
        if type(summaries) is not list:
            self.fail('embed-format')
        summary_ids = set()
        for item in children.get('summary', []):
            if type(item) is not dict or not _identifier(item.get('id')):
                self.fail('embed-format')
            summary_ids.add(item['id'])
        for summary in summaries:
            if (type(summary) is not dict or set(summary) != {'id', 'range', 'topicId'}
                    or not _identifier(summary['id']) or not _identifier(summary['topicId'])
                    or summary['topicId'] not in summary_ids
                    or type(summary['range']) is not list or len(summary['range']) != 2
                    or any(type(index) is not int for index in summary['range'])
                    or not 0 <= summary['range'][0] <= summary['range'][1]
                    < len(children.get('attached', []))):
                self.fail('embed-format')
        parts = [self.rich_title(value['title'])]
        for group in ('attached', 'detached', 'summary'):
            parts.extend(self.topic(child, seen, depth + 1) for child in children.get(group, []))
        return self.join(parts)

    def flow(self, content):
        # ElementTree never receives declarations, custom entities, or CDATA.
        if '<!' in content or '<?' in content:
            self.fail('embed-format')
        parser = ElementTree.XMLPullParser(events=('start', 'end'))
        stack, root = [], None
        for offset in range(0, len(content), 4096):
            self.check()
            try:
                parser.feed(content[offset:offset + 4096])
            except (ElementTree.ParseError, RecursionError):
                self.fail('embed-format')
            try:
                events = list(parser.read_events())
            except (ElementTree.ParseError, RecursionError):
                self.fail('embed-format')
            for event, element in events:
                if event == 'start':
                    self.tick(len(stack))
                    if element.tag not in _XML_ATTRS or set(element.attrib) - _XML_ATTRS[element.tag]:
                        self.fail('embed-format')
                    if stack and element.tag not in _XML_CHILDREN[stack[-1].tag]:
                        self.fail('embed-format')
                    if element.tag in ('mxGeometry', 'mxPoint'):
                        for key in ('x', 'y', 'width', 'height'):
                            if key not in element.attrib:
                                continue
                            value = element.attrib[key]
                            if (len(value) > 32 or not re.fullmatch(
                                    r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?', value)):
                                self.fail('embed-format')
                            selected = float(value)
                            if (not math.isfinite(selected) or abs(selected) > 1_000_000
                                    or key in ('width', 'height') and not 0 <= selected <= 100_000):
                                self.fail('embed-format')
                    if element.tag == 'mxGeometry':
                        if element.get('as') not in (None, 'geometry') or element.get('relative') not in (None, '0', '1'):
                            self.fail('embed-format')
                    elif element.tag == 'Array' and element.get('as') != 'points':
                        self.fail('embed-format')
                    elif element.tag == 'mxPoint':
                        role = element.get('as')
                        if (not stack or stack[-1].tag == 'Array' and role is not None
                                or stack[-1].tag == 'mxGeometry' and role not in ('sourcePoint', 'targetPoint', 'offset')):
                            self.fail('embed-format')
                    elif element.tag == 'mxCell':
                        if any(element.get(key) not in (None, '0', '1') for key in
                               ('vertex', 'edge', 'connectable', 'visible', 'collapsed')):
                            self.fail('embed-format')
                    if root is None:
                        root = element
                    stack.append(element)
                else:
                    if (element.text and element.text.strip()
                            or element.tail and element.tail.strip()):
                        self.fail('embed-format')
                    stack.pop()
        try:
            parser.close()
        except (ElementTree.ParseError, RecursionError):
            self.fail('embed-format')
        if root is None or root.tag != 'mxfile' or not len(root):
            self.fail('embed-format')
        parts = []
        for diagram in root:
            if len(diagram) != 1 or len(diagram[0]) != 1:
                self.fail('embed-format')
            graph_root = diagram[0][0]
            ids, parents = set(), {}
            for cell in graph_root:
                cell_id = cell.get('id')
                if (type(cell_id) is not str or not _FLOW_ID.fullmatch(cell_id)
                        or cell_id in ids or len(cell) > 1):
                    self.fail('embed-format')
                if len(cell):
                    roles = [child.get('as') for child in cell[0]]
                    if len(roles) != len(set(roles)):
                        self.fail('embed-format')
                ids.add(cell_id)
                parents[cell_id] = cell.get('parent')
            checked = set()
            for cell_id in ids:
                chain, current = set(), cell_id
                while current is not None and current not in checked:
                    self.check()
                    if current not in ids or current in chain:
                        self.fail('embed-format')
                    chain.add(current)
                    if len(chain) > MAX_DEPTH:
                        self.fail('limit')
                    current = parents[current]
                checked.update(chain)
            for cell in graph_root:
                self.check()
                if cell.get('parent') is not None and cell.get('parent') not in ids:
                    self.fail('embed-format')
                if any(cell.get(key) is not None and cell.get(key) not in ids
                       for key in ('source', 'target')):
                    self.fail('embed-format')
                if re.search(r'(?:image\s*=|url\s*\(|(?:https?|data|javascript):)', cell.get('style', ''), re.I):
                    self.incomplete()
                label = cell.get('value', '')
                html = _Label(self)
                html.feed(label)
                html.close()
                visible = ''.join(html.parts).rstrip('\n')
                if visible:
                    parts.append(self.text(visible))
        visible = self.join(parts)
        if not visible.strip():
            self.incomplete()
        return visible

"""Safe portable HTML fragments for verified smart-document blocks.

Only this module's fixed tags, attributes, styles and local placeholders are
generated. Raw document HTML is always escaped. The validator is also usable at
storage, preview and export boundaries; it never fetches a resource.
"""
from __future__ import annotations

import re
import math
from html import escape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_HTML_BYTES = 1024 * 1024
MAX_HTML_NODES = 100_000
MAX_HTML_DEPTH = 192
_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_IMAGE = re.compile(r'tcdoc-body-image:/([0-9]{1,6})\Z')
_PAGE = re.compile(r'tcdoc-page:/([A-Za-z0-9_-]{1,256})(?:#(block-[A-Za-z0-9_-]{1,256}))?\Z')
_ANCHOR = re.compile(r'block-[A-Za-z0-9_-]{1,256}\Z')
_TAGS = frozenset(('p', 'div', 'span', 'br', 'strong', 'em', 'u', 's', 'code',
                   'pre', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote',
                   'ul', 'ol', 'li', 'table', 'tbody', 'tr', 'td', 'th', 'a',
                   'img', 'hr'))
_VOID = frozenset(('br', 'img', 'hr'))
_COLORS = {'black': '#000000', 'white': '#ffffff', 'red': '#ff0000',
           'green': '#008000', 'blue': '#0000ff', 'gray': '#808080',
           'grey': '#808080', 'yellow': '#ffff00', 'orange': '#ff9900',
           'sky_blue': '#4aa4e8', 'transparent': 'transparent'}
_CARD_COLORS = {'light_blue_background': '#edf3ff', 'light_sky_blue_background': '#eaf7ff',
                'light_green_background': '#edf8ed', 'yellow_background': '#fff7d6',
                'sky_blue_background': '#dff3ff', 'blue_background': '#dce7ff',
                'light_orange_background': '#fff1e6', 'light_yellow_background': '#fffbe6'}
_QUERY = frozenset(('tab', 'page', 'lang', 'hl', 'v', 'p', 't', 'bvid', 'aid'))
_SENSITIVE = re.compile(
    r'cookie|token|ticket|secret|auth|session|signature|credential|password|passwd|xsrf|csrf|bearer|jwt'
    r'|(?:^|[_-])(?:code|key|sig|skey|sid|uin)(?:$|[_-])', re.I)
_FRAGMENT = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,127}\Z')


class LayoutError(ValueError):
    def __init__(self, reason='layout'):
        self.reason = reason
        super().__init__('Smart-document layout rejected: ' + reason)


def _reject(reason='layout'):
    raise LayoutError(reason) from None


def _safe_text(value):
    return (type(value) is str and not any(0xD800 <= ord(char) <= 0xDFFF
            or ord(char) == 127 or ord(char) < 32 and char not in '\t\r\n' for char in value))


def color(value):
    if type(value) is not str:
        return None
    value = value.strip().lower()
    if value in _COLORS:
        return _COLORS[value]
    if re.fullmatch(r'#[0-9a-f]{3}(?:[0-9a-f]{3})?', value):
        return value
    match = re.fullmatch(r'rgb\(\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*\)', value)
    if match and all(int(item) <= 255 for item in match.groups()):
        return '#{:02x}{:02x}{:02x}'.format(*(int(item) for item in match.groups()))
    return None


def background_color(value):
    return _CARD_COLORS.get(value) if type(value) is str else None


def font_size(value):
    if type(value) in (int, float) and 8 <= value <= 72:
        return str(round(value, 2)).rstrip('0').rstrip('.') if type(value) is float else str(value)
    if type(value) is str:
        match = re.fullmatch(r'([0-9]{1,2}(?:\.[0-9]{1,2})?)(?:px|pt)?', value)
        if match and 8 <= float(match[1]) <= 72:
            return match[1]
    return None


def safe_link(value):
    if (type(value) is not str or not 1 <= len(value) <= 4096 or not _safe_text(value)
            or any(ord(char) <= 32 for char in value) or '\\' in value):
        return None
    if _PAGE.fullmatch(value):
        return value
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 80 if parts.scheme == 'http' else 443)
                or not re.fullmatch(r'[A-Za-z0-9.-]+', parts.hostname)):
            return None
        fields = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=32)
        if (any(_SENSITIVE.search(key) or _SENSITIVE.search(item) for key, item in fields)
                or parts.fragment and (not _FRAGMENT.fullmatch(parts.fragment)
                                       or _SENSITIVE.search(parts.fragment))):
            return None
        query = [(key, item) for key, item in fields
                 if key in _QUERY and not _SENSITIVE.search(item) and len(item) <= 256
                 and _safe_text(item) and not any(ord(char) < 32 for char in item)]
        return urlunsplit((parts.scheme, parts.netloc, parts.path,
                           urlencode(query), parts.fragment))
    except ValueError:
        return None


def dimension(value, *, percent=False):
    if type(value) in (int, float) and 1 <= value <= 32768 and math.isfinite(value):
        return str(max(1, round(value)))
    if type(value) is str:
        if percent and re.fullmatch(r'(?:[1-9][0-9]?|100)%', value):
            return value
        if re.fullmatch(r'[1-9][0-9]{0,4}', value) and int(value) <= 32768:
            return value
    return None


def reference_annotation(code, payload):
    """Read the observed URL/title tuple; opaque trailing data stays unused."""
    if (code not in ('t', 'p', 'ql') or type(payload) is not list
            or len(payload) != (2 if code == 't' else 3) or safe_link(payload[0]) is None
            or type(payload[1]) is not str or len(payload[1]) > 2048
            or not _safe_text(payload[1])
            or code in ('p', 'ql') and (type(payload[2]) is not str or len(payload[2]) > 4096)):
        return None
    return payload[0], payload[1]


def _style_valid(name, value):
    if name in ('color', 'background-color', 'border-color'):
        return color(value) == value
    if name == 'font-size':
        return value.endswith('px') and font_size(value[:-2]) is not None
    if name == 'text-align':
        return value in ('left', 'center', 'right', 'justify')
    if name == 'vertical-align':
        return value in ('top', 'middle', 'bottom')
    if name == 'font-weight':
        return value in ('normal', 'bold')
    if name == 'font-style':
        return value in ('normal', 'italic')
    if name == 'text-decoration':
        return value in ('none', 'underline', 'line-through')
    if name == 'white-space':
        return value in ('normal', 'pre', 'pre-wrap')
    if name == 'border-collapse':
        return value == 'collapse'
    if name in ('padding', 'padding-left', 'margin', 'margin-left', 'text-indent'):
        return re.fullmatch(r'(?:[0-9]|[1-4][0-9]|50)px', value) is not None
    if name == 'border':
        return value == '0' or re.fullmatch(r'1px solid #[0-9a-f]{6}', value) is not None
    if name == 'width':
        return re.fullmatch(r'(?:[1-9][0-9]?|100)%', value) is not None
    return False


class _Validator(HTMLParser):
    def __init__(self, image_count, check):
        super().__init__(convert_charrefs=True)
        self.image_count, self.check = image_count, check
        self.stack, self.nodes = [], 0
        self.canonical = []
        self.ids, self.links = set(), []
        self.root_page = None

    def tick(self):
        if self.check is not None:
            self.check()
        self.nodes += 1
        if self.nodes > MAX_HTML_NODES:
            _reject('layout-limit')

    def handle_starttag(self, tag, attrs):
        self.tick()
        if tag not in _TAGS or len(self.stack) >= MAX_HTML_DEPTH:
            _reject()
        seen = set()
        for name, value in attrs:
            if name in seen or value is None or not _safe_text(value):
                _reject()
            seen.add(name)
            if name == 'id':
                if not _ANCHOR.fullmatch(value) or value in self.ids:
                    _reject('layout-anchor')
                self.ids.add(value)
                if not self.canonical and tag == 'div':
                    self.root_page = value[6:]
            elif name == 'style':
                declarations = value.split(';')
                properties = set()
                for declaration in declarations:
                    if not declaration or declaration.count(':') != 1:
                        _reject()
                    prop, selected = declaration.split(':', 1)
                    if prop in properties or not _style_valid(prop, selected):
                        _reject()
                    properties.add(prop)
            elif tag == 'img' and name == 'src':
                match = _IMAGE.fullmatch(value)
                if (not match or int(match[1]) >= 200
                        or self.image_count is not None and int(match[1]) >= self.image_count):
                    _reject()
            elif tag == 'img' and name == 'alt':
                if len(value) > 2048:
                    _reject()
            elif tag == 'img' and name in ('width', 'height'):
                if dimension(value, percent=name == 'width') != value:
                    _reject()
            elif tag == 'img' and name == 'data-fit':
                if value not in ('cover', 'contain'):
                    _reject()
            elif tag == 'img' and name == 'data-position':
                if not re.fullmatch(r'(?:[0-9]|[1-9][0-9]|100)', value):
                    _reject()
            elif tag == 'a' and name == 'href':
                if safe_link(value) != value:
                    _reject()
                match = _PAGE.fullmatch(value)
                if match and match[2]:
                    self.links.append((match[1], match[2]))
            elif tag in ('td', 'table') and name == 'width':
                if not _style_valid('width', value):
                    _reject()
            elif tag == 'ol' and name == 'start':
                if not re.fullmatch(r'[1-9][0-9]{0,5}', value):
                    _reject()
            elif tag == 'table' and name in ('cellpadding', 'cellspacing', 'border'):
                if not re.fullmatch(r'[0-9]|1[0-2]', value):
                    _reject()
            else:
                _reject()
        if tag == 'img' and 'src' not in seen or tag == 'a' and 'href' not in seen:
            _reject()
        self.canonical.append('<' + tag + ''.join(' ' + name + '="' + escape(value, quote=True) + '"'
                                                for name, value in attrs) + '>')
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag not in _VOID:
            _reject()
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.tick()
        if not self.stack or self.stack.pop() != tag:
            _reject()
        self.canonical.append('</' + tag + '>')

    def handle_data(self, data):
        self.tick()
        if not _safe_text(data):
            _reject()
        self.canonical.append(escape(data, quote=True))

    def handle_comment(self, data):
        _reject()

    def handle_decl(self, decl):
        _reject()

    def unknown_decl(self, data):
        _reject()

    def handle_pi(self, data):
        _reject()


def validate_fragment(fragment, *, image_count=None, check=None):
    """Return a validated portable fragment; reject all remote image sources."""
    if (type(fragment) is not str or len(fragment) > MAX_HTML_BYTES or not _safe_text(fragment)
            or len(fragment.encode('utf-8')) > MAX_HTML_BYTES
            or image_count is not None and (type(image_count) is not int or not 0 <= image_count <= 200)
            or check is not None and not callable(check)):
        _reject('layout-limit')
    if check is not None:
        check()
    parser = _Validator(image_count, check)
    for start in range(0, len(fragment), 4096):
        if check is not None:
            check()
        parser.feed(fragment[start:start + 4096])
    parser.close()
    if check is not None:
        check()
    if parser.stack or ''.join(parser.canonical) != fragment:
        _reject()
    if any(page == parser.root_page and anchor not in parser.ids for page, anchor in parser.links):
        _reject('layout-anchor')
    return fragment


validate_html = validate_fragment


def fragment_anchor_ids(fragment, *, check=None):
    """Read only validated, generated block anchors; never fetch a target."""
    validate_fragment(fragment, check=check)
    parser = _Validator(None, check)
    for start in range(0, len(fragment), 4096):
        if check is not None:
            check()
        parser.feed(fragment[start:start + 4096])
    parser.close()
    return frozenset(parser.ids)


class LayoutRenderer:
    def __init__(self, check, fail, *, link=None, image_reference=None, note=None):
        self.check, self.fail = check, fail
        self.generated = 0
        self.link = link or safe_link
        self.image_reference, self.note = image_reference, note
        self.node = None

    def bounded(self, value):
        self.check()
        if len(value) > MAX_HTML_BYTES or len(value.encode('utf-8')) > MAX_HTML_BYTES:
            self.fail('layout-limit')
        return value

    def literal(self, value):
        if value is None:
            return ''
        if not _safe_text(value):
            self.fail('layout')
        rendered = escape(value, quote=True).replace('\r\n', '\n').replace('\r', '\n').replace('\n', '<br>')
        self.generated += len(rendered.encode('utf-8'))
        if self.generated > MAX_HTML_BYTES:
            self.fail('layout-limit')
        return rendered

    def tag(self, name, content='', **attrs):
        self.check()
        if name not in _TAGS:
            self.fail('layout')
        attributes = ''.join(' ' + key + '="' + escape(value, quote=True) + '"' for key, value in attrs.items())
        opening = '<' + name + attributes + '>'
        closing = '' if name in _VOID else '</' + name + '>'
        self.generated += len((opening + closing).encode('utf-8'))
        if self.generated > MAX_HTML_BYTES:
            self.fail('layout-limit')
        return self.bounded(opening + content + closing)

    def rich(self, value):
        if type(value) is str:
            return self.literal(value)
        if type(value) is not list:
            return ''
        parts = []
        for segment in value:
            self.check()
            if type(segment) is not list or not segment or type(segment[0]) is not str:
                self.fail('layout')
            annotations = segment[1] if len(segment) == 2 else []
            label = segment[0]
            # Reference chips carry a one-character placeholder in the segment.
            # Only their documented visible title replaces it; the opaque
            # third item must never become rendered text.
            for annotation in annotations:
                reference = reference_annotation(annotation[0], annotation[1] if len(annotation) > 1 else None)
                if reference is not None and annotation[0] in ('p', 'ql'):
                    label = reference[1]
            text = self.literal(label)
            linked = False
            for annotation in annotations:
                self.check()
                code = annotation[0]
                payload = annotation[1] if len(annotation) > 1 else None
                tags = {'b': 'strong', 'i': 'em', 'u': 'u', 's': 's', 'c': 'code'}
                if code in tags:
                    text = self.tag(tags[code], text)
                elif code == 'a':
                    link = self.link(payload)
                    if link is not None and not linked:
                        text = self.tag('a', text, href=link)
                        linked = True
                    elif link is None and self.note is not None:
                        self.note('layout_link')
                elif code in ('t', 'p', 'ql'):
                    reference = reference_annotation(code, payload)
                    link = self.link(reference[0]) if reference is not None else None
                    if link is not None and not linked:
                        text = self.tag('a', text, href=link)
                        linked = True
                    elif link is None and self.note is not None:
                        self.note('layout_link')
                elif code == 'e' and self.image_reference is not None:
                    index = self.image_reference(payload, self.node)
                    if index is not None:
                        text = self.image(index, label, width='20', height='20', **{'data-fit':'contain'})
                elif code == 'g' and type(payload) is str and payload in _CARD_COLORS:
                    text = self.tag('span', text, style='background-color:' + _CARD_COLORS[payload])
                elif code in ('h', 'color', 'text_color') and color(payload):
                    text = self.tag('span', text, style='color:' + color(payload))
                elif code in ('background', 'background_color') and color(payload):
                    text = self.tag('span', text, style='background-color:' + color(payload))
            parts.append(text)
        return self.bounded(''.join(parts))

    def image(self, index, alt='', **attrs):
        if type(index) is not int or not 0 <= index < 200:
            self.fail('layout')
        return self.tag('img', src='tcdoc-body-image:/' + str(index), alt=alt[:512], **attrs)

    def grid(self, rows):
        output = []
        for row_index, row in enumerate(rows):
            self.check()
            cells = []
            for text, images in row:
                content = self.literal(text)
                content += ''.join(self.image(index) for index in images)
                cells.append(self.tag('th' if row_index == 0 else 'td', content,
                    style='border:1px solid #d9d9d9;padding:6px;vertical-align:top'))
            output.append(self.tag('tr', ''.join(cells)))
        return self.tag('table', ''.join(output), border='1', cellpadding='6', cellspacing='0', width='100%',
                        style='border-collapse:collapse;width:100%')

    def block(self, block, text, children, images=(), *, reference=False, grid=None,
              media=None, ratios=None):
        self.node = block['id']
        value = self._block(block, text, children, images, reference=reference, grid=grid,
                            media=media or {}, ratios=ratios)
        if reference or not value:
            return value
        # Attach anchors to existing elements, never wrap table rows/cells or
        # split adjacent list wrappers into invalid HTML.
        marker = '<li' if block['type'] in ('bulleted_list', 'numbered_list') else '<'
        offset = value.find(marker)
        end = value.find('>', offset)
        tag_end = value.find(' ', offset, end)
        if tag_end == -1:
            tag_end = end
        anchor = ' id="block-' + block['id'] + '"'
        self.generated += len(anchor)
        if self.generated > MAX_HTML_BYTES:
            self.fail('layout-limit')
        return self.bounded(value[:tag_end] + anchor + value[tag_end:])

    def _block(self, block, text, children, images=(), *, reference=False, grid=None,
               media=None, ratios=None):
        self.check()
        kind, props = block['type'], block['props']
        if kind in ('page', 'smartsheet_page') and not reference:
            own = ''
        elif grid is not None:
            own = self.rich(props['title']) if 'title' in props else ''
        else:
            own = self.rich(props['title']) if 'title' in props and kind not in ('file', 'smartsheet', 'hina_mind_map', 'hina_flow_chart') else self.literal(text)
        body = ''.join(children)
        align = props.get('textAlign')
        style = 'text-align:' + align if align in ('left', 'center', 'right', 'justify') else ''
        if props.get('hasTextIndent') is True:
            style += (';' if style else '') + 'text-indent:28px'
        attrs = {'style': style} if style else {}
        cover = self.image(media['cover'], '页面封面', width='100%', height='200', **{
            'data-fit': 'cover', 'data-position': str(media.get('position', 50))}) if 'cover' in media else ''
        icon = (self.image(media['icon'], '页面图标', width='32', height='32',
                          **{'data-fit':'contain'}) if 'icon' in media else self.literal(media.get('emoji', '')))
        if reference:
            own = self.tag('a', icon + (' ' if icon else '') + own, href='tcdoc-page:/' + block['id'])
            return self.tag('table', self.tag('tr', self.tag('td', cover + self.tag('p',own),
                style='border:1px solid #d9d9d9;padding:12px;vertical-align:top')),
                border='0', cellpadding='12', cellspacing='0', width='100%', style='width:100%')
        if kind in ('page', 'smartsheet_page'):
            title = self.rich(props['title']) if 'title' in props else ''
            header = cover + (self.tag('p', icon) if icon else '')
            header += self.tag('h1', title) if title else ''
            return self.tag('div', header + body)
        if kind == 'divider':
            return self.tag('hr') + body
        if kind == 'image':
            sizes = {key: value for key in ('width', 'height')
                     if (value := dimension(props.get(key), percent=key == 'width')) is not None}
            content = ''.join(self.image(index, **sizes, **{'data-fit':'contain'}) for index in images)
            if own:
                content += self.tag('p', own, **attrs)
            return self.tag('div', content + body, **attrs)
        if kind == 'column_list':
            cells = [self.tag('td', child, style='vertical-align:top;padding:6px',
                              width=str(ratios[index] if ratios else max(1, 100 // max(1, len(children)))) + '%')
                     for index, child in enumerate(children)]
            return self.tag('table', self.tag('tr', ''.join(cells)), border='0', cellpadding='6',
                            cellspacing='0', width='100%', style='width:100%')
        if kind == 'column':
            return self.tag('div', own + body, **attrs)
        if kind == 'callout':
            selected = props.get('blockColor')
            if selected is not None and type(selected) is not str:
                self.fail('layout')
            background = _CARD_COLORS.get(selected, '#f2f4f7')
            if selected not in (None, 'default_background') and selected not in _CARD_COLORS and self.note is not None:
                self.note('block_color')
            border = color(props.get('borderColor'))
            card_style = 'background-color:' + background + ';padding:12px;vertical-align:top'
            if border and border != 'transparent':
                card_style += ';border:1px solid ' + border
            return self.tag('table', self.tag('tr', self.tag('td', icon + (' ' if icon else '') + own + body,
                style=card_style)),
                border='0', cellpadding='12', cellspacing='0', width='100%', style='width:100%')
        if kind == 'simple_table':
            if props.get('tableColumnHeader') is True and children:
                first = children[0].replace('<tr', '<tr style="background-color:#f2f4f7;font-weight:bold"', 1)
                body = first + ''.join(children[1:])
            return (self.tag('p', own, **attrs) if own else '') + self.tag('table', body,
                border='1', cellpadding='6', cellspacing='0', width='100%', style='border-collapse:collapse;width:100%')
        if kind == 'simple_table_row':
            return self.tag('tr', body)
        if kind == 'simple_table_cell':
            alignment = props.get('horizontalAlign')
            vertical = props.get('verticalAlign')
            cell_style = ('border:1px solid #d9d9d9;padding:6px;vertical-align:'
                          + (vertical if vertical in ('top', 'middle', 'bottom') else 'top'))
            if alignment in ('left', 'center', 'right', 'justify'):
                cell_style += ';text-align:' + alignment
            return self.tag('td', own + body, style=cell_style)
        if grid is not None:
            return (self.tag('p', own, **attrs) if own else '') + self.grid(grid) + body
        if kind in ('hina_mind_map', 'hina_flow_chart') and images:
            return self.tag('div', ''.join(self.image(index, kind, width='100%',
                **{'data-fit':'contain'}) for index in images) + body, **attrs)
        if kind.startswith('header') and kind[-1:] in '123456':
            return self.tag('h' + kind[-1], own, **attrs) + body
        if kind == 'quote':
            return self.tag('blockquote', own + body, **attrs)
        if kind == 'code':
            language = props.get('codeLanguage', '')
            language = language if type(language) is str and re.fullmatch(r'[A-Za-z0-9_+# .-]{1,64}', language) else ''
            wrap = 'pre' if props.get('codeWrap') is False else 'pre-wrap'
            lines = (text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
            rows = []
            for number, line in enumerate(lines, 1):
                self.check()
                rows.append(self.tag('tr', self.tag('td', self.literal(str(number)),
                    style='color:#808080;text-align:right;padding:0px;vertical-align:top')
                    + self.tag('td', self.tag('pre', self.tag('code', self.literal(line) or '<br>'),
                        style='white-space:' + wrap + ';margin:0px'), style='padding:0px;vertical-align:top')))
            return (self.tag('p', self.literal(language)) if language else '') + self.tag('table',
                ''.join(rows), border='0', cellpadding='0', cellspacing='0', width='100%', style='width:100%') + body
        if kind in ('bulleted_list', 'numbered_list'):
            return self.tag('ul' if kind == 'bulleted_list' else 'ol', self.tag('li', own + body), **{})
        if kind == 'bookmark':
            target = props.get('linkUrl') or props.get('link') or props.get('url') or props.get('embedUrl')
            link = self.link(target)
            own = self.literal(props.get('linkName', ''))
            if link:
                own = self.tag('a', own, href=link)
            elif target and self.note is not None:
                self.note('layout_link')
            detail = self.literal(props.get('linkDescription', ''))
            content = icon + (' ' if icon else '') + own + (self.tag('p', detail) if detail else '')
            return self.tag('table', self.tag('tr', self.tag('td', content + body,
                style='border:1px solid #d9d9d9;padding:12px;vertical-align:top')),
                border='0', cellpadding='12', cellspacing='0', width='100%', style='width:100%')
        return self.tag('p', own if own else '<br>', **attrs) + body

    def finish(self, fragment, image_count):
        self.bounded(fragment)
        try:
            return validate_fragment(fragment, image_count=image_count, check=self.check)
        except LayoutError as error:
            self.fail(error.reason)

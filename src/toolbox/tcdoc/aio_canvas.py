"""Bounded static rasterization of verified AIO mind/flow document models.

This L4 renderer owns no storage, network, accounts or Qt objects. Only locally
installed, fixed font candidates are opened. Document HTML is parsed as inert
label text; SVG, images, scripts, custom fonts and external resources are never
executed or loaded. PNGs are derived visual copies, not editor screenshots.
Unknown visual features produce fixed notes. Tree layout and bounded scaling
preserve contents but differ from editor layout; callers disclose this fact.
"""
from __future__ import annotations

import io
import json
import math
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_SIDE = 4096
MAX_PIXELS = 7 * 1024 * 1024
MAX_TOTAL_PIXELS = 24 * 1024 * 1024
MAX_NODES = 4096
MAX_ELEMENTS = 50_000
MAX_DEPTH = 64
MAX_TEXT_BYTES = 256 * 1024
MAX_LABEL_BYTES = 16 * 1024
MAX_CANVASES = 12
MAX_PNG_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 24 * 1024 * 1024
MAX_SECONDS = 40.0
MAX_MEMORY_BYTES = 128 * 1024 * 1024
_MEMORY_LOCK = threading.Lock()
_MEMORY_USED = 0
_ID = re.compile(r'[A-Za-z0-9_.:-]{1,256}\Z')
_COLORS = {'black': '#000000', 'white': '#ffffff', 'red': '#ff0000',
           'green': '#008000', 'blue': '#0000ff', 'yellow': '#ffff00',
           'gray': '#808080', 'grey': '#808080', 'orange': '#ff9900',
           'none': None, 'transparent': None}
_NOTES = frozenset(('canvas_tree_layout', 'canvas_scaled', 'canvas_geometry_approximate',
    'canvas_style_unsupported', 'canvas_content_unsupported', 'canvas_text_layout',
    'canvas_font_substitution'))
_FONT_PATHS = {False: ('C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simhei.ttf',
    'C:/Windows/Fonts/simsun.ttc', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/System/Library/Fonts/PingFang.ttc'),
    True: ('C:/Windows/Fonts/msyhbd.ttc', 'C:/Windows/Fonts/simhei.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', '/System/Library/Fonts/PingFang.ttc')}


class CanvasError(ValueError):
    """Fixed-code failure; no source text, ID, URL or parser details escape."""
    def __init__(self, reason='format'):
        self.reason = reason if reason in ('input', 'format', 'limit', 'dependency', 'unsupported') else 'format'
        super().__init__('智能文档画布未能安全完成渲染：' + self.reason)


def _fail(reason='format'):
    raise CanvasError(reason) from None


@contextmanager
def _memory(amount, check):
    """Process-local admission before allocation; never touches a disk root.

    Callers reserve retained PNGs and model/font overhead for the whole call,
    then two RGBA-sized buffers plus two capped PNG buffers while rasterizing.
    This is a conservative cooperative ceiling, not an OS memory quota.
    """
    global _MEMORY_USED
    check()
    if type(amount) is not int or not 0 < amount <= MAX_MEMORY_BYTES:
        _fail('limit')
    with _MEMORY_LOCK:
        if _MEMORY_USED + amount > MAX_MEMORY_BYTES:
            _fail('limit')
        _MEMORY_USED += amount
    try:
        check()
        yield
        check()
    finally:
        with _MEMORY_LOCK:
            _MEMORY_USED -= amount


def _number(value, default=0.0, *, minimum=-1_000_000, maximum=1_000_000):
    if value is None:
        return default
    if type(value) is str:
        if len(value) > 32 or not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?', value):
            _fail()
        value = float(value)
    if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
        _fail()
    return float(value)


class _Budget:
    def __init__(self, check, note):
        self.check, self.callback = check, note
        self.deadline = time.monotonic() + MAX_SECONDS
        self.steps = self.nodes = self.text_bytes = self.pixels = self.output = 0
        self.notes, self.fonts = set(), {}

    def tick(self, count=1):
        if self.check is not None:
            self.check()
        self.steps += count
        if self.steps > 2_000_000 or time.monotonic() >= self.deadline:
            _fail('limit')

    def note(self, code):
        if code not in _NOTES:
            _fail()
        if code in ('canvas_tree_layout', 'canvas_scaled', 'canvas_geometry_approximate',
                    'canvas_font_substitution'):
            return  # Static reconstruction differences are disclosed by callers.
        if code not in self.notes:
            self.notes.add(code)
            if self.callback is not None:
                self.callback(code)
            else:
                _fail('unsupported')

    def text(self, value):
        self.tick()
        if type(value) is not str or len(value) > MAX_LABEL_BYTES:
            _fail('limit')
        if any(0xD800 <= ord(c) <= 0xDFFF or ord(c) == 127
               or ord(c) < 32 and c not in '\t\r\n' for c in value):
            _fail()
        amount = len(value.encode('utf-8'))
        self.text_bytes += amount
        if amount > MAX_LABEL_BYTES or self.text_bytes > MAX_TEXT_BYTES:
            _fail('limit')
        return value.replace('\r\n', '\n').replace('\r', '\n').replace('\t', '    ')

    def unknown(self, value, keys, *, visual=True):
        if any(k not in keys and v not in (None, '', False, [], {}) for k, v in value.items()):
            self.note('canvas_style_unsupported' if visual else 'canvas_content_unsupported')

    def font(self, size, bold=False):
        self.tick()
        key = (max(1, min(96, round(size))), bool(bold))
        if key not in self.fonts:
            from PIL import ImageFont
            value = None
            for path in _FONT_PATHS[key[1]]:
                try:
                    value = ImageFont.truetype(path, key[0])
                    break
                except OSError:
                    continue
            if value is None:
                self.note('canvas_font_substitution')
                value = ImageFont.load_default(size=key[0])
            if len(self.fonts) >= 24:
                self.fonts.pop(next(iter(self.fonts)))
            self.fonts[key] = value
        return self.fonts[key]


def _color(value, budget, default):
    if value is None:
        return default
    if type(value) is str:
        selected = value.strip().lower()
        if selected in _COLORS:
            return _COLORS[selected]
        if re.fullmatch(r'#[0-9a-f]{3}(?:[0-9a-f]{3})?', selected):
            return selected
        match = re.fullmatch(r'rgb\(\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*\)', selected)
        if match and all(int(v) <= 255 for v in match.groups()):
            return '#%02x%02x%02x' % tuple(int(v) for v in match.groups())
    budget.note('canvas_style_unsupported')
    return default


@dataclass
class _Run:
    text: str
    color: str | None = None
    size: float | None = None
    bold: bool = False


class _Label(HTMLParser):
    """Inert mxGraph label reader: text and a fixed inline style subset."""
    def __init__(self, budget):
        super().__init__(convert_charrefs=True)
        self.budget, self.runs, self.stack, self.suppressed = budget, [], [], 0

    def handle_starttag(self, tag, attrs):
        self.budget.tick()
        if len(self.stack) >= MAX_DEPTH:
            _fail('limit')
        style = dict(self.stack[-1][1]) if self.stack else {}
        if tag in ('script', 'style', 'svg', 'iframe', 'object') or self.suppressed:
            self.suppressed += 1
            self.budget.note('canvas_content_unsupported')
        elif tag not in ('p', 'div', 'span', 'br', 'b', 'strong', 'i', 'em', 'u',
                         's', 'strike', 'font', 'sub', 'sup', 'code', 'a',
                         'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self.budget.note('canvas_content_unsupported')
        if tag in ('b', 'strong'):
            style['bold'] = True
        if tag in ('i', 'em', 'u', 's', 'strike', 'sub', 'sup'):
            self.budget.note('canvas_text_layout')
        if re.fullmatch('h[1-6]', tag):
            style.update(size=30 - 3 * int(tag[1]), bold=True)
        for key, value in attrs:
            self.budget.tick()
            if key == 'color':
                style['color'] = _color(value, self.budget, '#222222')
            elif key == 'style' and value is not None and len(value) <= 4096:
                for term in value.split(';'):
                    if not term.strip():
                        continue
                    prop, sep, raw = term.partition(':')
                    prop, raw = prop.strip().lower(), raw.strip()
                    if not sep:
                        self.budget.note('canvas_style_unsupported')
                    elif prop == 'color':
                        style['color'] = _color(raw, self.budget, '#222222')
                    elif prop == 'font-weight' and raw in ('bold', '700'):
                        style['bold'] = True
                    elif prop == 'font-size' and re.fullmatch(r'[0-9]{1,2}(?:px|pt)', raw):
                        style['size'] = _number(raw[:-2], minimum=1, maximum=96)
                    elif prop == 'font-family':
                        self.budget.note('canvas_font_substitution')
                    elif prop not in ('white-space', 'text-align', 'margin', 'padding'):
                        self.budget.note('canvas_text_layout')
            elif key not in ('class', 'align'):
                self.budget.note('canvas_style_unsupported')
        if tag in ('p', 'div') or re.fullmatch('h[1-6]', tag):
            if self.runs and not self.runs[-1].text.endswith('\n'):
                self.runs.append(_Run('\n'))
        if tag == 'br':
            self.runs.append(_Run('\n'))
        else:
            self.stack.append((tag, style))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag != 'br':
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.budget.tick()
        if self.suppressed:
            self.suppressed -= 1
        if self.stack:
            if self.stack[-1][0] != tag:
                self.budget.note('canvas_text_layout')
            self.stack.pop()
        if tag in ('p', 'div') or re.fullmatch('h[1-6]', tag):
            if self.runs and not self.runs[-1].text.endswith('\n'):
                self.runs.append(_Run('\n'))

    def handle_data(self, data):
        if not self.suppressed:
            value = self.budget.text(data)
            self.runs.append(_Run(value, **(self.stack[-1][1] if self.stack else {})))

    def handle_comment(self, data):
        self.budget.note('canvas_content_unsupported')

    def handle_decl(self, decl):
        _fail()


def _rich(value, budget, depth=0):
    budget.tick()
    if depth > MAX_DEPTH:
        _fail('limit')
    if type(value) is str:
        return [_Run(budget.text(value))]
    if type(value) is not dict:
        _fail()
    kind = value.get('type')
    if kind == 'text':
        budget.unknown(value, {'type', 'text', 'color', 'bold', 'fontSize'})
        if 'bold' in value and type(value['bold']) is not bool:
            _fail()
        return [_Run(budget.text(value.get('text')), _color(value.get('color'), budget, None),
                     _number(value.get('fontSize'), None, minimum=1, maximum=96),
                     value.get('bold') is True)]
    if kind not in ('document', 'paragraph') or type(value.get('children')) is not list:
        budget.note('canvas_content_unsupported')
        return []
    budget.unknown(value, {'type', 'children', 'paddingLeft', 'paddingRight', 'paddingTop',
        'paddingBottom', 'whiteSpaceType', 'anchorCenter', 'columnNumber', 'columnSpace',
        'handingChar4OneLine', 'handingMaxSpace', 'tailWhitespaceCalculation'})
    result = []
    for child in value['children']:
        result.extend(_rich(child, budget, depth + 1))
        if type(child) is dict and child.get('type') == 'paragraph':
            result.append(_Run('\n'))
    return result


@dataclass
class _Node:
    key: str
    runs: list
    x: float = 0
    y: float = 0
    w: float = 180
    h: float = 48
    style: dict = field(default_factory=dict)
    lines: list = field(default_factory=list)
    layer: int = 0


@dataclass
class _Edge:
    source: str | None
    target: str | None
    points: list = field(default_factory=list)
    style: dict = field(default_factory=dict)
    runs: list = field(default_factory=list)


def _wrap(runs, width, style, budget):
    lines, line, used, height = [], [], 0.0, 18.0
    for run in runs:
        size = run.size or style.get('fontSize', 14)
        font = budget.font(size, run.bold or style.get('bold', False))
        part, part_width = '', 0.0
        for index, char in enumerate(run.text):
            if index % 128 == 0:
                budget.tick(128)
            advance = float(font.getlength(char)) if char != '\n' else 0
            if char == '\n' or used + advance > width and (line or part):
                if part:
                    line.append((_Run(part, run.color, size, run.bold), part_width))
                    part, part_width = '', 0.0
                lines.append((line, height))
                line, used, height = [], 0.0, 18.0
                if char == '\n':
                    continue
            part += char
            part_width += advance
            used += advance
            height = max(height, size * 1.35)
        if part:
            line.append((_Run(part, run.color, size, run.bold), part_width))
    if line or not lines:
        lines.append((line, height))
    return lines


class _Scene:
    def __init__(self, budget):
        self.budget, self.nodes, self.edges = budget, {}, []

    def add(self, node):
        self.budget.tick()
        self.budget.nodes += 1
        if self.budget.nodes > MAX_NODES or node.key in self.nodes:
            _fail('limit' if self.budget.nodes > MAX_NODES else 'format')
        node.lines = _wrap(node.runs, max(1, node.w - node.style.get('padLeft',10)
                            - node.style.get('padRight',10)), node.style, self.budget)
        needed = (sum(line[1] for line in node.lines) + node.style.get('padTop',8)
                  + node.style.get('padBottom',8)) if node.runs else 0
        if needed > node.h:
            node.h = needed  # Keep every label line; do not crop to editor geometry.
        self.nodes[node.key] = node

    def endpoint(self, key, other):
        node = self.nodes.get(key)
        if node is None:
            _fail()
        center = (node.x + node.w / 2, node.y + node.h / 2)
        dx, dy = other[0] - center[0], other[1] - center[1]
        if not dx and not dy:
            return center
        ratio = min(node.w / (2 * abs(dx)) if dx else math.inf,
                    node.h / (2 * abs(dy)) if dy else math.inf)
        if node.style.get('shape') == 'ellipse':
            ratio = 1 / math.sqrt((dx / (node.w / 2)) ** 2 + (dy / (node.h / 2)) ** 2)
        return center[0] + dx * ratio, center[1] + dy * ratio

    def separate(self):
        """Keep explicit positions when possible; enlarged labels stay visible."""
        columns = {}
        for node in sorted(self.nodes.values(), key=lambda n: (n.layer,n.y,n.x,n.key)):
            self.budget.tick()
            keys=range(math.floor((node.x-8)/256),math.floor((node.x+node.w+8)/256)+1)
            candidates={n.key:n for key in keys for n in columns.get(key,())}
            changed=True
            while changed:
                changed=False
                for index,other in enumerate(candidates.values()):
                    if index%128==0:self.budget.tick()
                    if (node.x < other.x+other.w+8 and node.x+node.w+8 > other.x
                            and node.y < other.y+other.h+8 and node.y+node.h+8 > other.y):
                        node.y=other.y+other.h+12
                        changed=True
                        self.budget.tick()
            for key in keys:columns.setdefault(key,[]).append(node)

    def edge_points(self, edge):
        source, target = self.nodes.get(edge.source), self.nodes.get(edge.target)
        points = list(edge.points)
        if source:
            following = points[0] if points else ((target.x + target.w / 2, target.y + target.h / 2) if target else None)
            if following is not None:
                points.insert(0, self.endpoint(edge.source, following))
        if target:
            previous = points[-1] if points else ((source.x + source.w / 2, source.y + source.h / 2) if source else None)
            if previous is not None:
                points.append(self.endpoint(edge.target, previous))
        return points

    def render(self):
        from PIL import Image, ImageDraw
        budget = self.budget
        budget.tick()
        points = [(n.x, n.y) for n in self.nodes.values()] + [(n.x + n.w, n.y + n.h) for n in self.nodes.values()]
        edge_paths = [self.edge_points(edge) for edge in self.edges]
        points.extend(point for path in edge_paths for point in path)
        edge_labels = []
        for edge, path in zip(self.edges, edge_paths):
            if not edge.runs or not path:
                continue
            middle = path[len(path)//2]
            label = _Node('', edge.runs, middle[0] - 90, middle[1] - 16, 180, 32,
                          {**edge.style, 'fill': None, 'stroke': None})
            label.lines = _wrap(label.runs, 160, label.style, budget)
            label.h = max(label.h, sum(line[1] for line in label.lines) + 16)
            edge_labels.append(label)
            points.extend(((label.x, label.y), (label.x + label.w, label.y + label.h)))
        if not points:
            budget.note('canvas_content_unsupported')
            _fail()
        left, top = min(p[0] for p in points) - 24, min(p[1] for p in points) - 24
        width, height = max(p[0] for p in points) - left + 24, max(p[1] for p in points) - top + 24
        if not all(math.isfinite(v) and 0 < v <= 4_000_000 for v in (width, height)):
            _fail('limit')
        scale = min(1.0, MAX_SIDE / width, MAX_SIDE / height, math.sqrt(MAX_PIXELS / (width * height)))
        if scale < 0.999:
            budget.note('canvas_scaled')
        size = (max(1, min(MAX_SIDE, math.floor(width * scale))), max(1, min(MAX_SIDE, math.floor(height * scale))))
        budget.pixels += size[0] * size[1]
        if budget.pixels > MAX_TOTAL_PIXELS:
            _fail('limit')
        with _memory(size[0] * size[1] * 8 + MAX_PNG_BYTES * 2, budget.tick):
            return self._rasterize(size, scale, left, top, edge_paths, edge_labels)

    def _rasterize(self, size, scale, left, top, edge_paths, edge_labels):
        from PIL import Image
        image = Image.new('RGB', size, '#ffffff')
        try:
            return self._paint(image, scale, left, top, edge_paths, edge_labels)
        finally:
            image.close()

    def _paint(self, image, scale, left, top, edge_paths, edge_labels):
        from PIL import ImageDraw
        budget = self.budget
        draw = ImageDraw.Draw(image)
        def xy(point):
            return ((point[0] - left) * scale, (point[1] - top) * scale)
        for edge, path in zip(self.edges, edge_paths):
            budget.tick()
            if len(path) < 2:
                budget.note('canvas_content_unsupported')
                continue
            selected = [xy(p) for p in path]
            color = edge.style.get('stroke', '#5f7089')
            stroke = max(1, round(edge.style.get('strokeWidth', 1.5) * scale))
            if color:
                _line(draw, selected, color, stroke, edge.style.get('dashed', False), budget)
                _arrow(draw, selected[-2], selected[-1], edge.style.get('endArrow', 'classic'), color, stroke)
                _arrow(draw, selected[1], selected[0], edge.style.get('startArrow', 'none'), color, stroke)
        for node in sorted(self.nodes.values(), key=lambda n: (n.layer, n.style.get('shape') != 'group')):
            budget.tick()
            x, y = xy((node.x, node.y))
            w, h = node.w * scale, node.h * scale
            box = (round(x), round(y), round(x + w), round(y + h))
            style = node.style
            fill, outline = style.get('fill', '#ffffff'), style.get('stroke', '#c4ccd7')
            stroke = max(1, round(style.get('strokeWidth', 1.2) * scale))
            shape = style.get('shape', 'rectangle')
            if shape == 'ellipse':
                draw.ellipse(box, fill=fill, outline=outline, width=stroke)
            elif shape in ('rhombus', 'triangle', 'hexagon', 'parallelogram'):
                vertices = {'rhombus': [(x+w/2,y),(x+w,y+h/2),(x+w/2,y+h),(x,y+h/2)],
                    'triangle': [(x+w/2,y),(x+w,y+h),(x,y+h)],
                    'hexagon': [(x+w*.2,y),(x+w*.8,y),(x+w,y+h/2),(x+w*.8,y+h),(x+w*.2,y+h),(x,y+h/2)],
                    'parallelogram': [(x+w*.2,y),(x+w,y),(x+w*.8,y+h),(x,y+h)]}[shape]
                draw.polygon(vertices, fill=fill)
                if outline:
                    draw.line(vertices + vertices[:1], fill=outline, width=stroke, joint='curve')
            elif shape != 'group':
                if style.get('rounded'):
                    draw.rounded_rectangle(box, radius=max(1, round(min(w, h)*.16)), fill=fill, outline=outline, width=stroke)
                else:
                    draw.rectangle(box, fill=fill, outline=outline, width=stroke)
            elif fill or outline:
                draw.rectangle(box, fill=fill, outline=None if style.get('dashed') else outline, width=stroke)
                if outline and style.get('dashed'):
                    _line(draw,[(x,y),(x+w,y),(x+w,y+h),(x,y+h),(x,y)],outline,stroke,True,budget)
            self.draw_label(draw, node, x, y, w, h, scale)
        for label in edge_labels:
            x,y = xy((label.x,label.y))
            self.draw_label(draw,label,x,y,label.w*scale,label.h*scale,scale)
        class Sink(io.BytesIO):
            def write(self, data):
                budget.tick()
                if self.tell() + len(data) > MAX_PNG_BYTES or budget.output + self.tell() + len(data) > MAX_OUTPUT_BYTES:
                    _fail('limit')
                return super().write(data)
        with Sink() as sink:
            image.save(sink, format='PNG', compress_level=6)
            result = sink.getvalue()
        budget.output += len(result)
        budget.tick()
        return result

    def draw_label(self, draw, node, x, y, w, h, scale):
        budget, style = self.budget, node.style
        total = sum(line[1] for line in node.lines) * scale
        vertical = style.get('verticalAlign', 'middle')
        top,bottom=style.get('padTop',8)*scale,style.get('padBottom',8)*scale
        pos_y = y + (top if vertical == 'top' else max(top,(h-total)/2) if vertical == 'middle' else max(top,h-total-bottom))
        for line, line_height in node.lines:
            budget.tick()
            line_width = sum(item[1] for item in line) * scale
            align = style.get('align', 'center')
            pad_left,pad_right=style.get('padLeft',10)*scale,style.get('padRight',10)*scale
            pos_x = x + (pad_left if align == 'left' else max(pad_left,w-line_width-pad_right) if align == 'right' else (w-line_width)/2)
            for run, advance in line:
                budget.tick()
                font = budget.font((run.size or style.get('fontSize',14))*scale, run.bold or style.get('bold',False))
                draw.text((pos_x,pos_y),run.text,font=font,fill=run.color or style.get('fontColor','#222222'),anchor='lt')
                pos_x += advance*scale
            pos_y += line_height*scale


def _line(draw, points, color, width, dashed, budget):
    if not dashed:
        draw.line(points, fill=color, width=width, joint='curve')
        return
    for start,end in zip(points,points[1:]):
        distance=math.hypot(end[0]-start[0],end[1]-start[1])
        for offset in range(0,math.ceil(distance),max(4,width*6)):
            budget.tick()
            a,b=offset/max(1,distance),min(distance,offset+max(2,width*3))/max(1,distance)
            draw.line([(start[0]+(end[0]-start[0])*p,start[1]+(end[1]-start[1])*p) for p in (a,b)],fill=color,width=width)


def _arrow(draw, start, end, kind, color, width):
    if kind in ('none',''):
        return
    dx,dy=end[0]-start[0],end[1]-start[1]
    length=math.hypot(dx,dy)
    if not length:
        return
    dx,dy=dx/length,dy/length
    size=max(6,width*4)
    a=(end[0]-dx*size-dy*size*.45,end[1]-dy*size+dx*size*.45)
    b=(end[0]-dx*size+dy*size*.45,end[1]-dy*size-dx*size*.45)
    if kind=='open':
        draw.line([a,end,b],fill=color,width=width)
    elif kind=='oval':
        draw.ellipse((end[0]-size/3,end[1]-size/3,end[0]+size/3,end[1]+size/3),fill=color)
    elif kind=='diamond':
        draw.polygon([end,a,(end[0]-dx*size*1.6,end[1]-dy*size*1.6),b],fill=color)
    else:
        draw.polygon([end,a,b],fill=color)


def _load_json(content,budget):
    depth=structural=0; quoted=escaped=False
    for index,char in enumerate(content):
        if index%1024==0:budget.tick()
        if quoted:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=='"':quoted=False
        elif char=='"':quoted=True
        elif char in '[{':
            depth+=1
            structural+=1
            if depth>MAX_DEPTH:_fail('limit')
        elif char==',':structural+=1
        elif char in ']}':
            depth-=1
            if depth<0:_fail()
        if structural>MAX_ELEMENTS*2:_fail('limit')
    if depth or quoted:_fail()
    def pairs(items):
        value={}
        for key,item in items:
            if key in value:_fail()
            value[key]=item
        return value
    def number(value):
        if len(value)>32:_fail('limit')
        result=float(value) if any(c in value for c in '.eE') else int(value)
        if not math.isfinite(result):_fail()
        return result
    try:
        value=json.loads(content,object_pairs_hook=pairs,parse_int=number,parse_float=number,parse_constant=lambda _: _fail())
    except (json.JSONDecodeError,UnicodeError,RecursionError):_fail()
    stack=[value]; count=0
    while stack:
        budget.tick(); count+=1
        if count>MAX_ELEMENTS:_fail('limit')
        item=stack.pop()
        if type(item) is dict:
            if any(any(0xD800<=ord(c)<=0xDFFF for c in key) for key in item):_fail()
            stack.extend(item.values())
        elif type(item) is list:stack.extend(item)
        elif type(item) is str and any(0xD800<=ord(c)<=0xDFFF for c in item):_fail()
    return value


def _chinese_number(number):
    digits = '零一二三四五六七八九'
    if number < 10:
        return digits[number]
    if number < 20:
        return '十' + (digits[number % 10] if number % 10 else '')
    if number < 100:
        return digits[number // 10] + '十' + (digits[number % 10] if number % 10 else '')
    for base, unit in ((1000, '千'), (100, '百')):
        if number >= base:
            remainder = number % base
            return digits[number // base] + unit + (('零' if remainder < base // 10 else '')
                + _chinese_number(remainder) if remainder else '')
    _fail()


def _mind(content,budget):
    value=_load_json(content,budget)
    if type(value) is not dict or type(value.get('content')) is not list or not 1<=len(value['content'])<=MAX_CANVASES:_fail()
    budget.unknown(value,{'content','metaData'},visual=False)
    output=[]
    for sheet in value['content']:
        budget.tick()
        if type(sheet) is not dict:_fail()
        budget.unknown(sheet,{'id','title','theme','rootTopic'})
        scene=_Scene(budget);children={};raw={};parents={}
        def visit(topic,parent=None,depth=0,ordinal=1):
            budget.tick()
            if (depth>MAX_DEPTH or type(topic) is not dict or type(topic.get('id')) is not str
                    or not _ID.fullmatch(topic['id'])):_fail()
            key=topic['id']
            if key in raw:_fail()
            raw[key]=topic;parents[key]=parent
            budget.unknown(topic,{'id','title','children','summaries','boundaries','extensions','position','style','structureClass','collapse','freshTitle'})
            extensions=topic.get('extensions',{})
            if type(extensions) is not dict:_fail()
            for namespace,extension in extensions.items():
                if type(extension) is not dict:_fail()
                budget.unknown(extension,{'type','enable','mainTopic'})
                if namespace not in ('skeleton.structure','summary.structure','topic.list','treeLayout.compactLayout'):
                    budget.note('canvas_style_unsupported')
                if namespace == 'topic.list' and extension.get('type') not in (None,'none','ChineseNumerals'):
                    budget.note('canvas_style_unsupported')
                if namespace == 'treeLayout.compactLayout' and type(extension.get('enable',True)) is not bool:
                    _fail()
            style=topic.get('style',{})
            if type(style) is not dict:_fail()
            budget.unknown(style,{'color','fillColor','backgroundColor','borderColor','lineColor','fontSize','shape','bold'})
            shape=style.get('shape','rounded')
            if shape not in ('rectangle','rounded','ellipse','rhombus','triangle','hexagon'):
                budget.note('canvas_style_unsupported');shape='rounded'
            normalized={'shape':'rectangle' if shape=='rounded' else shape,'rounded':shape=='rounded',
                'fill':_color(style.get('fillColor',style.get('backgroundColor')),budget,'#edf3ff' if parent is None else '#ffffff'),
                'stroke':_color(style.get('borderColor',style.get('lineColor')),budget,'#8fa9c4'),
                'fontColor':_color(style.get('color'),budget,'#222222'),
                'fontSize':_number(style.get('fontSize'),14,minimum=1,maximum=96),'bold':style.get('bold') is True}
            runs=_rich(topic.get('title',''),budget)
            if extensions.get('topic.list',{}).get('type') == 'ChineseNumerals':
                runs.insert(0,_Run(_chinese_number(ordinal)+'、'))
            scene.add(_Node(key,runs,style=normalized,layer=depth))
            group=topic.get('children',{})
            if type(group) is not dict:_fail()
            budget.unknown(group,{'attached','detached','summary'},visual=False)
            children[key]=[]
            for kind in ('attached','detached','summary'):
                entries=group.get(kind,[])
                if type(entries) is not list:_fail()
                for index,child in enumerate(entries):
                    child_key=visit(child,key,depth+1,index+1)
                    children[key].append(child_key)
                    if kind=='attached':scene.edges.append(_Edge(key,child_key,style={'endArrow':'none'}))
                    elif kind=='summary':
                        budget.note('canvas_geometry_approximate')
                        scene.edges.append(_Edge(key,child_key,style={'dashed':True,'endArrow':'none'}))
            return key
        root=visit(sheet.get('rootTopic'))
        vertical=(raw[root].get('structureClass')=='down' or raw[root].get('extensions',{}).get('skeleton.structure',{}).get('mainTopic')=='timeline.vertical')
        level_sizes={}
        for node in scene.nodes.values():
            level_sizes[node.layer]=max(level_sizes.get(node.layer,0),node.h if vertical else node.w)
        level_positions={0:0}
        for depth in range(1,max(level_sizes)+1):
            level_positions[depth]=level_positions[depth-1]+level_sizes[depth-1]+60
        next_y=0.0
        def place(key,depth=0):
            nonlocal next_y
            budget.tick()
            node=scene.nodes[key]
            spans=[place(child,depth+1) for child in children[key]]
            if spans:cy=(spans[0]+spans[-1])/2
            else:
                span=node.w if vertical else node.h
                cy=next_y+span/2;next_y+=span+30
            node.x,node.y=((cy-node.w/2,level_positions[depth]) if vertical
                           else (level_positions[depth],cy-node.h/2))
            position=raw[key].get('position')
            if position is not None:
                if type(position) is not dict or not {'x','y'}<=set(position):_fail()
                budget.unknown(position,{'x','y'})
                node.x=_number(position['x'])-node.w/2
                node.y=_number(position['y'])-node.h/2
                budget.note('canvas_geometry_approximate')
            else:budget.note('canvas_tree_layout')
            return cy
        place(root)
        scene.separate()
        # Range groups are static outlines; their labels remain real nodes.
        for key,topic in raw.items():
            attached=topic.get('children',{}).get('attached',[])
            for group_kind in ('summaries','boundaries'):
                groups=topic.get(group_kind,[])
                if type(groups) is not list:_fail()
                for group in groups:
                    budget.tick()
                    if type(group) is not dict:_fail()
                    budget.unknown(group,{'id','range','topicId','title','style'})
                    selected=group.get('range')
                    if (type(selected) is not list or len(selected)!=2
                            or any(type(n) is not int for n in selected)
                            or not 0<=selected[0]<=selected[1]<len(attached)):_fail()
                    nodes=[scene.nodes[item['id']] for item in attached[selected[0]:selected[1]+1]]
                    left=min(n.x for n in nodes)-12;top=min(n.y for n in nodes)-12
                    right=max(n.x+n.w for n in nodes)+12;bottom=max(n.y+n.h for n in nodes)+12
                    group_key='__range__'+str(len(scene.nodes))
                    group_runs=_rich(group.get('title',''),budget)
                    scene.add(_Node(group_key,group_runs,left,top,right-left,bottom-top,
                        {'shape':'group','fill':None,'stroke':'#93a6bd','dashed':True,
                         'align':'left','verticalAlign':'top'},layer=-1))
                    target=group.get('topicId')
                    if target is not None:
                        if type(target) is not str or target not in scene.nodes:_fail()
                        scene.edges.append(_Edge(group_key,target,style={'dashed':True,'endArrow':'none'}))
                    if group.get('style') not in (None,{},''):
                        budget.note('canvas_style_unsupported')
        theme=sheet.get('theme',{})
        if theme not in ({},None):
            if type(theme) is not dict:_fail()
            budget.unknown(theme,{'topic'})
            if type(theme.get('topic','default')) is not str:budget.note('canvas_style_unsupported')
            # Named editor presets do not execute. The fixed static palette
            # is disclosed as reconstruction; explicit per-node colors win.
        if sheet.get('title'):
            scene.add(_Node('__sheet_title__',_rich(sheet['title'],budget),
                min(n.x for n in scene.nodes.values()),min(n.y for n in scene.nodes.values())-60,400,40,
                {'fill':None,'stroke':None,'bold':True,'align':'left','fontSize':18}))
        output.append(scene.render())
    return output


_STYLE_KEYS=frozenset(('shape','rounded','fillColor','strokeColor','fontColor','fontSize',
    'fontStyle','fontFamily','align','verticalAlign','strokeWidth','dashed','dashPattern',
    'startArrow','endArrow','startFill','endFill','html','whiteSpace','spacing','spacingLeft',
    'spacingRight','spacingTop','spacingBottom','arcSize','shadow','glass','gradientColor',
    'rotation','horizontal','edgeStyle','curved','orthogonalLoop','jettySize','exitX','exitY',
    'entryX','entryY','exitDx','exitDy','entryDx','entryDy','exitPerimeter','entryPerimeter',
    'group','container','collapsible','recursiveResize','connectable','movable','resizable',
    'editable','deletable','cloneable','pointerEvents','labelPosition','verticalLabelPosition','overflow'))


def _flow_style(value,budget):
    if type(value) is not str or len(value)>8192:_fail()
    source={}
    for term in value.split(';'):
        if not term:continue
        key,sep,selected=term.partition('=')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,80}',key):
            budget.note('canvas_style_unsupported');continue
        if sep:source[key]=selected
        else:source['shape']=key
    budget.unknown(source,_STYLE_KEYS)
    shape=source.get('shape','rectangle')
    aliases={'rect':'rectangle','rhombus':'rhombus','ellipse':'ellipse','triangle':'triangle',
             'hexagon':'hexagon','parallelogram':'parallelogram','group':'group','label':'rectangle','text':'group'}
    if shape not in aliases and shape!='rectangle':budget.note('canvas_style_unsupported');shape='rectangle'
    shape=aliases.get(shape,shape)
    font_style=int(_number(source.get('fontStyle'),0,minimum=0,maximum=15))
    if font_style&14:budget.note('canvas_text_layout')
    for key in ('shadow','glass','gradientColor','rotation','horizontal','dashPattern',
                'labelPosition','verticalLabelPosition'):
        if source.get(key) not in (None,'','0','none','middle','center'):budget.note('canvas_style_unsupported')
    if source.get('fontFamily'):
        budget.note('canvas_font_substitution')
    if source.get('overflow') not in (None,'','hidden','visible','fill','width'):
        budget.note('canvas_style_unsupported')
    if source.get('curved')=='1' or source.get('edgeStyle') not in (None,'','none'):
        budget.note('canvas_geometry_approximate')
    arrows={}
    for key in ('startArrow','endArrow'):
        arrow=source.get(key,'none' if key=='startArrow' else 'classic')
        if arrow not in ('none','classic','block','open','oval','diamond',''):
            budget.note('canvas_style_unsupported');arrow='classic'
        arrows[key]=arrow
    align=source.get('align','center');vertical=source.get('verticalAlign','middle')
    if align not in ('left','center','right'):budget.note('canvas_text_layout');align='center'
    if vertical not in ('top','middle','bottom'):budget.note('canvas_text_layout');vertical='middle'
    spacing=_number(source.get('spacing'),0,minimum=-64,maximum=128)
    padding={}
    for side,default in (('Left',10),('Right',10),('Top',8),('Bottom',8)):
        padding['pad'+side]=max(0,default+spacing+_number(source.get('spacing'+side),0,minimum=-64,maximum=128))
    return {'shape':shape,'rounded':source.get('rounded')=='1',
        'fill':_color(source.get('fillColor'),budget,None if shape=='group' else '#ffffff'),
        'stroke':_color(source.get('strokeColor'),budget,None if shape=='group' else '#222222'),
        'fontColor':_color(source.get('fontColor'),budget,'#222222'),
        'fontSize':_number(source.get('fontSize'),14,minimum=1,maximum=96),'bold':bool(font_style&1),
        'strokeWidth':_number(source.get('strokeWidth'),1,minimum=.1,maximum=32),
        'align':align,'verticalAlign':vertical,'dashed':source.get('dashed')=='1',**arrows,**padding}


def _flow(content,budget):
    if '<!' in content or '<?' in content:_fail()
    parser=ET.XMLPullParser(events=('start','end'));depth=count=0;root=None
    try:
        for offset in range(0,len(content),4096):
            budget.tick();parser.feed(content[offset:offset+4096])
            for event,element in parser.read_events():
                if event=='start':
                    depth+=1;count+=1
                    if depth>MAX_DEPTH or count>MAX_ELEMENTS:_fail('limit')
                    if root is None:root=element
                    if len(element.attrib)>64:_fail('limit')
                    if element.tag not in ('mxfile','diagram','mxGraphModel','root','mxCell','mxGeometry','mxPoint','Array'):
                        budget.note('canvas_content_unsupported')
                else:depth-=1
        parser.close()
    except ET.ParseError:_fail()
    if root is None or root.tag!='mxfile' or not 1<=len(root)<=MAX_CANVASES:_fail()
    output=[]
    for diagram in root:
        budget.tick()
        if diagram.tag!='diagram' or len(diagram)!=1 or diagram[0].tag!='mxGraphModel':_fail()
        graph=diagram[0]
        if len(graph)!=1 or graph[0].tag!='root':_fail()
        scene=_Scene(budget);cells={};geometries={};styles={};positions={};layers={}
        for cell in graph[0]:
            budget.tick()
            if cell.tag!='mxCell':budget.note('canvas_content_unsupported');continue
            key=cell.get('id','')
            if not _ID.fullmatch(key) or key in cells:_fail()
            budget.unknown(cell.attrib,{'id','parent','style','value','vertex','edge','source','target','connectable','visible','collapsed'})
            if cell.get('collapsed')=='1':budget.note('canvas_geometry_approximate')
            cells[key]=cell
            if len(cells)>MAX_NODES:_fail('limit')
            geometries[key]=next((child for child in cell if child.tag=='mxGeometry'),None)
            if len(cell)>1:budget.note('canvas_content_unsupported')
            styles[key]=_flow_style(cell.get('style',''),budget)
        def position(key,active=None,depth=0):
            budget.tick()
            if key in positions:return positions[key]
            active=set() if active is None else active
            if key in active or key not in cells or depth>MAX_DEPTH:_fail()
            active.add(key);cell=cells[key];geo=geometries[key]
            parent=cell.get('parent');px=py=0.0
            if parent is not None:
                if not _ID.fullmatch(parent):_fail()
                px,py=position(parent,active,depth+1)
            x=y=0.0
            if geo is not None:
                budget.unknown(geo.attrib,{'as','x','y','width','height','relative'})
                x,y=_number(geo.get('x')),_number(geo.get('y'))
                if geo.get('relative')=='1' and cell.get('edge')!='1':
                    parent_geo=geometries.get(parent)
                    if parent_geo is None:_fail()
                    x*=_number(parent_geo.get('width'),minimum=0)
                    y*=_number(parent_geo.get('height'),minimum=0)
                    budget.note('canvas_geometry_approximate')
            active.remove(key);positions[key]=(px+x,py+y);layers[key]=layers.get(parent,-1)+1
            return positions[key]
        for key,cell in cells.items():
            position(key)
            if cell.get('edge')=='1' or cell.get('source') is not None or cell.get('target') is not None:continue
            geo=geometries[key];label=cell.get('value','')
            if geo is None and not label:continue
            x,y=positions[key]
            w=_number(geo.get('width') if geo is not None else None,180,minimum=0,maximum=100_000)
            h=_number(geo.get('height') if geo is not None else None,48,minimum=0,maximum=100_000)
            reader=_Label(budget);reader.feed(label);reader.close()
            scene.add(_Node(key,reader.runs,x,y,max(1,w),max(1,h),styles[key],layer=layers[key]))
        for key,cell in cells.items():
            if not(cell.get('edge')=='1' or cell.get('source') is not None or cell.get('target') is not None):continue
            budget.tick();source,target=cell.get('source'),cell.get('target')
            if source is not None and source not in scene.nodes or target is not None and target not in scene.nodes:_fail()
            points=[];start=end=None;geo=geometries[key];parent=cell.get('parent')
            ox,oy=positions.get(parent,(0,0))
            if geo is not None:
                for entry in geo:
                    selected=list(entry) if entry.tag=='Array' and entry.get('as')=='points' else [entry]
                    for point in selected:
                        budget.tick()
                        if point.tag!='mxPoint':budget.note('canvas_content_unsupported');continue
                        budget.unknown(point.attrib,{'x','y','as'})
                        value=(_number(point.get('x'))+ox,_number(point.get('y'))+oy)
                        if point.get('as')=='sourcePoint':start=value
                        elif point.get('as')=='targetPoint':end=value
                        elif point.get('as')=='offset':budget.note('canvas_text_layout')
                        else:points.append(value)
            if start is not None and source is None:points.insert(0,start)
            if end is not None and target is None:points.append(end)
            reader=_Label(budget);reader.feed(cell.get('value',''));reader.close()
            scene.edges.append(_Edge(source,target,points,styles[key],reader.runs))
        output.append(scene.render())
    return output


def render_canvas(kind, content, *, check=None, note=None) -> list[bytes]:
    """Render fixed mind-map JSON / uncompressed mxGraph XML into inert PNGs.

    Unknown visual capabilities emit fixed ``canvas_*`` notes. A generated tree
    layout, font substitution, changed text wrapping or downscaling is explicit;
    returning PNGs alone is never evidence of pixel-identical editor layout.
    Cancellation exceptions from either callback propagate without replacement.
    """
    if (kind not in ('hina_mind_map','hina_flow_chart') or type(content) is not str
            or check is not None and not callable(check) or note is not None and not callable(note)):
        _fail('input')
    if len(content)>MAX_INPUT_BYTES:_fail('limit')
    try:
        if len(content.encode('utf-8'))>MAX_INPUT_BYTES:_fail('limit')
    except UnicodeError:_fail()
    budget=_Budget(check,note);budget.tick()
    try:
        from PIL import Image,ImageDraw,ImageFont  # noqa: F401; existing optional dependency
    except ImportError:_fail('dependency')
    with _memory(MAX_OUTPUT_BYTES + 16 * 1024 * 1024, budget.tick):
        return _mind(content,budget) if kind=='hina_mind_map' else _flow(content,budget)

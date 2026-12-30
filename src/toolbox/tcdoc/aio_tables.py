"""Pure, bounded extraction of verified inline smart-table mutations.

Authentication and pagination belong to the HTTP reader. This module accepts
only frozen table bindings and shares the enclosing page's text/image and
decoded-input budgets. Image URLs remain transient source references.
"""
from __future__ import annotations

import base64
import binascii
import math
import re
import zlib
from datetime import datetime, timedelta, timezone

if __package__:
    from .aio_embeds import MAX_INPUT_BYTES
else:
    from aio_embeds import MAX_INPUT_BYTES

MAX_ROWS = 2000
MAX_COLUMNS = 512
MAX_CHUNKS = 128
_ID = re.compile(r'[A-Za-z0-9_-]{1,256}\Z')
_TAG = re.compile(r'k([0-9]+)\Z')
_CST = timezone(timedelta(hours=8))


def _id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _empty(value):
    return value is None or value is False or type(value) in (str, list, dict) and not value


class TableRenderer:
    def __init__(self, text, note, check, fail, image, decoder):
        self.text, self.note, self.check, self.fail = text, note, check, fail
        self.image, self.decoder = image, decoder
        self.last_grid, self.cell_images = [], []

    def incomplete(self):
        self.note('smartsheet_content')

    def unknown(self, value, allowed):
        if any(key not in allowed and not _empty(item) for key, item in value.items()):
            self.incomplete()

    def dictionary(self, value):
        if type(value) is not dict:
            self.fail('table-format')
        return value

    def audit(self, value, depth=0, active=None):
        self.decoder.tick(depth)
        active = set() if active is None else active
        if type(value) in (dict, list):
            if id(value) in active:
                self.fail('table-format')
            active.add(id(value))
            try:
                if type(value) is dict:
                    for key, item in value.items():
                        if type(key) is not str:
                            self.fail('table-format')
                        self.audit(key, depth + 1, active)
                        self.audit(item, depth + 1, active)
                else:
                    for item in value:
                        self.audit(item, depth + 1, active)
            finally:
                active.remove(id(value))
        elif type(value) is str:
            if (len(value) > MAX_INPUT_BYTES
                    or any(0xD800 <= ord(c) <= 0xDFFF or ord(c) == 127
                           or ord(c) < 32 and c not in '\t\r\n' for c in value)):
                self.fail('table-format')
            self.decoder.raw_bytes += len(value.encode('utf-8'))
        elif type(value) is float:
            if not math.isfinite(value):
                self.fail('table-format')
        elif value is not None and type(value) not in (bool, int):
            self.fail('table-format')
        self.decoder.raw_bytes += 2
        if self.decoder.raw_bytes > MAX_INPUT_BYTES:
            self.fail('limit')

    def normalize(self, value):
        self.check()
        if type(value) is list:
            return [self.normalize(item) for item in value]
        if type(value) is not dict:
            return value
        result = {}
        for key, item in value.items():
            match = _TAG.fullmatch(key)
            key = match[1] if match else key
            if key in result:
                self.fail('table-format')
            result[key] = self.normalize(item)
        return result

    def blob(self, value):
        if type(value) in (dict, list):
            return self.normalize(value)
        if type(value) is not str or not value:
            self.fail('table-format')
        content = value
        if not content.lstrip().startswith(('[', '{')):
            try:
                raw = base64.b64decode(content + '=' * (-len(content) % 4), validate=True)
                inflater = zlib.decompressobj()
                remaining = MAX_INPUT_BYTES - self.decoder.raw_bytes
                decoded = inflater.decompress(raw, remaining + 1)
                if (len(decoded) > MAX_INPUT_BYTES or inflater.unconsumed_tail
                        or not inflater.eof or inflater.unused_data):
                    self.fail('limit')
                content = decoded.decode('utf-8')
            except (ValueError, binascii.Error, UnicodeError, zlib.error) as error:
                if hasattr(error, 'reason'):
                    raise
                self.fail('table-format')
            self.decoder.raw_bytes += len(decoded)
            if self.decoder.raw_bytes > MAX_INPUT_BYTES:
                self.fail('limit')
        return self.normalize(self.decoder.load_json(content))

    def order(self, value):
        if (type(value) is not list or any(not _id(item) for item in value)
                or len(value) != len(set(value))):
            self.fail('table-format')
        return value

    def fields(self, body):
        holder = self.dictionary(body.get('3'))
        fields = self.dictionary(holder.get('3'))
        if not fields or len(fields) > MAX_COLUMNS:
            self.fail('table-format')
        result = {}
        for key, value in fields.items():
            self.check()
            if (not _id(key) or type(value) is not dict or type(value.get('30')) is not str
                    or type(value.get('31')) is not int or not 1 <= value['31'] <= 1000):
                self.fail('table-format')
            options = {}
            for option_key in ('9', '17'):
                container = value.get(option_key, {})
                if type(container) is not dict:
                    self.fail('table-format')
                entries = container.get('3', [])
                if type(entries) is not list:
                    self.fail('table-format')
                for option in entries:
                    if (type(option) is not dict or not _id(option.get('1'))
                            or type(option.get('2')) is not str or option['1'] in options):
                        self.fail('table-format')
                    options[option['1']] = option['2']
            result[key] = {'name': value['30'], 'type': value['31'], 'options': options}
        views = holder.get('4', [])
        if type(views) is not list:
            self.fail('table-format')
        order = []
        for view in views:
            if type(view) is not dict:
                self.fail('table-format')
            config = view.get('3')
            if type(config) is dict:
                order.append({'id': view.get('30'), 'fields': self.order(config.get('2', [])),
                              'records': self.order(config.get('1', []))})
        return result, order

    def cell(self, cell, field, node):
        if cell is None:
            return self.text('')
        if type(cell) is not dict:
            self.fail('table-format')
        kind, key = field['type'], str(field['type'])
        if '30' in cell and (type(cell['30']) is not int or cell['30'] != kind):
            self.fail('table-format')
        if ('31' in cell and type(cell['31']) is not str
                or '32' in cell and type(cell['32']) not in (str, int)):
            self.fail('table-format')
        self.unknown(cell, {key, '30', '31', '32'})
        value = cell.get(key)
        if _empty(value):
            return self.text('')
        if kind in (1, 16):
            if type(value) is str:
                return self.text(value)
            if type(value) is not list:
                self.fail('table-format')
            parts = []
            for segment in value:
                if (type(segment) is not dict or type(segment.get('2')) is not str
                        or '1' in segment and type(segment['1']) is not str):
                    self.fail('table-format')
                self.unknown(segment, {'1', '2'})
                parts.append(self.text(segment['2']))
            return ''.join(parts)
        if kind == 3:
            if value not in (True, False, 'true', 'false', 0, 1, '0', '1'):
                self.fail('table-format')
            return self.text('是' if value in (True, 'true', 1, '1') else '')
        if kind in (4, 12, 13):
            if type(value) not in (str, int) or (type(value) is str and not re.fullmatch(r'-?[0-9]{1,16}', value)):
                self.fail('table-format')
            try:
                date = datetime.fromtimestamp(int(value) / 1000, _CST)
            except (ValueError, OSError, OverflowError):
                self.fail('table-format')
            return self.text(date.strftime('%Y-%m-%d %H:%M' if kind in (12, 13) else '%Y-%m-%d'))
        if kind in (9, 17):
            selected = value if type(value) is list else [value]
            if any(not _id(item) for item in selected):
                self.fail('table-format')
            if any(item not in field['options'] for item in selected):
                self.incomplete()
            return '、'.join(self.text(field['options'].get(item, '')) for item in selected)
        if kind == 5:
            if type(value) is not list:
                self.fail('table-format')
            for image in value:
                self.check()
                if type(image) is not dict:
                    self.fail('table-format')
                self.unknown(image, {'1', '2', '3', '4', '5'})
                if (any(type(image.get(key)) is not str for key in ('1', '2', '3'))
                        or any(type(image.get(key)) not in (int, float) for key in ('4', '5'))):
                    self.fail('table-format')
                index = self.image(image.get('3'), node)
                if index is not None:
                    self.cell_images.append(index)
            return self.text('')
        if kind in (23, 24):
            if type(value) is not list:
                self.fail('table-format')
            parts = []
            for item in value:
                visible = '2' if kind == 23 else '1'
                if type(item) is not dict or type(item.get(visible)) is not str:
                    self.fail('table-format')
                self.unknown(item, {'1', '2', '3', '4'} if kind == 23 else {'1'})
                if kind == 23 and any(type(item.get(key)) is not str for key in ('1', '3', '4')):
                    self.fail('table-format')
                parts.append(self.text(item[visible]))
            return '、'.join(parts)
        self.incomplete()
        return self.text('')

    def render(self, entry, node):
        chunks = entry['chunks']
        if type(chunks) is not list or not 1 <= len(chunks) <= MAX_CHUNKS:
            self.fail('table-format')
        self.audit(chunks)
        fields, views, records, dimensions, start, view_id, pad = None, None, {}, None, 0, None, None
        for chunk_index, chunk in enumerate(chunks):
            self.check()
            if (type(chunk) is not dict or chunk.get('sheetId') != entry['table_id']
                    or type(chunk.get('rev')) is not int or chunk['rev'] != entry['version']
                    or type(chunk.get('startrow')) is not int or chunk['startrow'] != start
                    or type(chunk.get('endrow')) is not int or chunk['endrow'] < -1
                    or chunk['endrow'] != -1 and chunk['endrow'] < start):
                self.fail('table-binding')
            if pad is not None and chunk.get('globalPadId') != pad:
                self.fail('table-binding')
            pad = chunk.get('globalPadId')
            if type(pad) is not str or not pad:
                self.fail('table-binding')
            if view_id is not None and chunk.get('viewID') != view_id:
                self.fail('table-binding')
            view_id = chunk.get('viewID')
            if not _id(view_id):
                self.fail('table-binding')
            attributed = self.dictionary(chunk.get('initialAttributedText'))
            text = attributed.get('text')
            if type(text) is not list or not text:
                self.fail('table-format')
            for part in text:
                self.check()
                self.dictionary(part)
                rows, columns = part.get('max_row'), part.get('max_col')
                if (type(rows) is not int or not 0 <= rows <= MAX_ROWS
                        or type(columns) is not int or not 1 <= columns <= MAX_COLUMNS
                        or dimensions is not None and dimensions != (rows, columns)):
                    self.fail('table-format')
                dimensions = rows, columns
                if ('start_row_index' in part and (type(part['start_row_index']) is not int
                        or part['start_row_index'] != start)
                        or 'end_row_index' in part and (type(part['end_row_index']) is not int
                        or part['end_row_index'] != min(chunk['endrow'], rows - 1))):
                    self.fail('table-format')
                mutations = self.blob(part.get('smartsheet'))
                if type(mutations) is list and len(mutations) == 1 and type(mutations[0]) is list:
                    mutations = mutations[0]
                if type(mutations) is not list or not mutations:
                    self.fail('table-format')
                for mutation in mutations:
                    self.check()
                    if type(mutation) is not dict or type(mutation.get('t')) is not int:
                        self.fail('table-format')
                    body = self.dictionary(mutation.get('c'))
                    self.unknown(mutation, {'t', 'v', 'c', 'o', 'isVisible'})
                    if body.get('1') != entry['table_id']:
                        self.fail('table-binding')
                    if mutation['t'] == 3005:
                        current_fields, current_views = self.fields(body)
                        if fields is not None and (fields != current_fields or views != current_views):
                            self.fail('table-format')
                        fields, views = current_fields, current_views
                    elif mutation['t'] == 3028:
                        container = self.dictionary(body.get('2'))
                        for row_id, wrap in self.dictionary(container.get('1')).items():
                            if not _id(row_id) or type(wrap) is not dict or type(wrap.get('1')) is not dict:
                                self.fail('table-format')
                            self.unknown(wrap, {'1'})
                            if row_id in records and records[row_id] != wrap['1']:
                                self.fail('table-format')
                            records[row_id] = wrap['1']
                    else:
                        self.incomplete()
            if chunk['endrow'] == -1:
                if len(chunks) != 1:
                    self.fail('table-format')
                start = dimensions[0]
            else:
                start = chunk['endrow'] + 1
            if chunk_index + 1 < len(chunks) and start >= dimensions[0]:
                self.fail('table-format')
        if (fields is None or dimensions is None or len(fields) != dimensions[1]
                or len(records) != dimensions[0] or start < dimensions[0]):
            self.fail('table-format')
        view = next((item for item in views if item['id'] == view_id), None)
        if view is None:
            view = next((item for item in views if item['fields']), None)
        field_order = view['fields'] if view and view['fields'] else list(fields)
        record_order = view['records'] if view and view['records'] else list(records)
        if set(field_order) - set(fields) or set(record_order) - set(records):
            self.fail('table-format')
        field_order = list(field_order) + [key for key in fields if key not in field_order]
        record_order = list(record_order) + [key for key in records if key not in record_order]
        names = [self.text(fields[key]['name']) for key in field_order]
        lines = ['\t'.join(names)]
        self.last_grid = [[(name, ()) for name in names]]
        for row_id in record_order:
            self.check()
            row = records[row_id]
            self.unknown(row, set(fields))
            rendered, grid_row = [], []
            for key in field_order:
                self.cell_images = []
                content = self.cell(row.get(key), fields[key], node)
                rendered.append(content)
                grid_row.append((content, tuple(self.cell_images)))
            self.last_grid.append(grid_row)
            lines.append('\t'.join(rendered))
        value = '\n'.join(lines)
        if len(value.encode('utf-8')) > 1024 * 1024:
            self.fail('limit')
        return value

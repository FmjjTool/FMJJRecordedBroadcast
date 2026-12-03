"""Pure bounded rename-library contract; no configuration or filesystem access."""
from __future__ import annotations

import json
import re
import unicodedata

TOKENS = (
    'source_name', 'format', 'resolution', 'file_size', 'created_time',
    'modified_time', 'captured_time', 'codec', 'fps', 'duration', 'bitrate',
    'maker', 'camera_model', 'lens_model', 'iso', 'aperture', 'exposure_time',
    'focal_length', 'date', 'time', 'datetime',
)
DEFAULT_TEMPLATES = {
    '原名': '{source_name}',
    '日期_原名': '{date}_{source_name}',
    '时间戳_原名': '{datetime}_{source_name}',
}
MAX_TEMPLATES, MAX_TAGS, MAX_BYTES = 64, 128, 64 * 1024


def _text(value, limit):
    if (type(value) is not str or not 0 < len(value) <= limit
            or value != value.strip()
            or any(unicodedata.category(char) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for char in value)):
        raise ValueError('重命名库文字不正确')
    return value


def pattern(value):
    value = _text(value, 1000)
    if any(char in value for char in '/\\'):
        raise ValueError('重命名模板不能包含目录分隔符')
    position = 0
    for match in re.finditer(r'\{([^{}]*)\}', value):
        if '{' in value[position:match.start()] or '}' in value[position:match.start()]:
            raise ValueError('模板占位符不正确')
        if match.group(1) not in TOKENS:
            raise ValueError('模板占位符不正确')
        position = match.end()
    if '{' in value[position:] or '}' in value[position:]:
        raise ValueError('模板占位符不正确')
    return value


def templates(value):
    if type(value) is not dict or len(value) > MAX_TEMPLATES:
        raise ValueError('重命名模板库不正确')
    result = {_text(name, 64): pattern(text) for name, text in value.items()}
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > MAX_BYTES:
        raise ValueError('重命名模板库超过大小限制')
    return result


def normalized_tag(value):
    value = _text(value, 64)
    core = value.lstrip('_').strip()
    if not core or any(char in value for char in '<>:"/\\|?*{}'):
        raise ValueError('分类词不正确')
    return '_' + core


def tags(value):
    if type(value) is not list or len(value) > MAX_TAGS:
        raise ValueError('分类词库不正确')
    seen, result = set(), []
    for text in value:
        normalized_tag(text)
        if text in seen:
            raise ValueError('分类词重复')
        seen.add(text)
        result.append(text)
    return result


def selected_tags(value, library):
    if type(value) is not list or len(value) > 32:
        raise ValueError('每次最多选择32个分类词')
    available = tags(library)
    seen, result = set(), []
    for text in value:
        if type(text) is not str or text not in available or text in seen:
            raise ValueError('所选分类词不存在或重复')
        seen.add(text)
        result.append(text)
    return result


def append_tags(stem, selected, library):
    for text in selected_tags(selected, library):
        suffix = normalized_tag(text)
        if not stem.endswith(suffix) and not stem.endswith(suffix.lstrip('_')):
            stem += suffix
    return stem


def browser_spec():
    return {'tokens': list(TOKENS), 'defaults': dict(DEFAULT_TEMPLATES),
            'limits': {'templates': MAX_TEMPLATES, 'tags': MAX_TAGS,
                       'name': 64, 'pattern': 1000, 'selection': 32}}

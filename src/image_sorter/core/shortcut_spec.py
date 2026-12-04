"""Qt-free, bounded shared shortcut data and browser capability contract.

This module does not locate/read/write configuration or instantiate managers.
Defaults mirror ShortcutManager; storage retains submitted spelling and aliases.
"""
from __future__ import annotations

import copy
import re

ACTION_LABELS = {
    'undo': '撤销', 'prev_file': '上一张', 'next_file': '下一张',
    'delete_file': '删除文件', 'keep_file': '保留文件',
    'play_or_keep': '播放/保留', 'favorite_file': '收藏文件',
    'go_parent_folder': '返回上一级文件夹',
    **{f'quick_classify_{i}': f'快速分类到第{i}个文件夹' for i in range(1, 10)},
    'quick_delete_0': '快速删除（主键盘0）',
    **{f'enter_subfolder_{i}': f'进入第{i}个子文件夹（小键盘）' for i in range(1, 10)},
    'enter_parent_folder_keypad': '返回上一级（小键盘0）',
}
DEFAULT_SHORTCUTS = {
    'undo': ['Ctrl+Z'], 'prev_file': ['Left', 'A'],
    'next_file': ['Right', 'D'], 'delete_file': ['Up', 'W', 'Delete'],
    'keep_file': ['Down', 'S'], 'play_or_keep': ['Return', 'Enter', 'Space'],
    'favorite_file': ['F'], 'go_parent_folder': ['Backspace'],
    **{f'quick_classify_{i}': [str(i)] for i in range(1, 10)},
    'quick_delete_0': ['0'],
    **{f'enter_subfolder_{i}': [f'Num+{i}'] for i in range(1, 10)},
    'enter_parent_folder_keypad': ['Num+0'],
}
_MODIFIERS = {'CTRL': 'Ctrl', 'CONTROL': 'Ctrl', 'ALT': 'Alt',
              'SHIFT': 'Shift', 'META': 'Meta', 'CMD': 'Meta',
              'NUM': 'Num', 'KEYPAD': 'Num', 'NUMPAD': 'Num'}
_KEYS = {key.upper(): key for key in (
    'Left', 'Right', 'Up', 'Down', 'Delete', 'Backspace', 'Space',
    'Return', 'Enter', 'Home', 'End', 'PageUp', 'PageDown', 'Insert',
    'Tab', 'Escape', *(f'F{i}' for i in range(1, 25)))}
_KEYS.update({'ESC': 'Escape', 'PGUP': 'PageUp', 'PGDN': 'PageDown'})
MAX_BINDINGS = 4


def normalize_shortcut(value):
    """Parse a single sequence without accepting unknown/duplicate modifiers."""
    if (type(value) is not str or not 1 <= len(value) <= 40
            or any(not 32 <= ord(char) <= 126 for char in value)):
        raise ValueError('invalid_image_sorter_shortcuts')
    parts = value.split('+')
    if any(not part.strip() for part in parts):
        raise ValueError('invalid_image_sorter_shortcuts')
    parts = [part.strip().upper() for part in parts]
    key = parts[-1]
    key = key if re.fullmatch('[A-Z0-9]', key) else _KEYS.get(key)
    modifiers = [_MODIFIERS.get(part) for part in parts[:-1]]
    if key is None or None in modifiers or len(set(modifiers)) != len(modifiers):
        raise ValueError('invalid_image_sorter_shortcuts')
    return '+'.join([mod for mod in ('Ctrl', 'Alt', 'Shift', 'Meta', 'Num')
                     if mod in modifiers] + [key])


def browser_key(value, *, action=None):
    """Map the playback action's keypad Enter without rewriting stored data."""
    normalized = normalize_shortcut(value)
    return 'Num+Enter' if action == 'play_or_keep' and normalized == 'Enter' else normalized


def browser_compatible(value, *, action=None):
    """Avoid browser/OS focus, navigation and window command combinations."""
    normalized = normalize_shortcut(value)
    if action == 'play_or_keep' and normalized in ('Enter', 'Num+Enter'):
        return True
    parts = normalized.split('+')
    modifiers, key = parts[:-1], parts[-1]
    if modifiers == ['Ctrl']:
        return key == 'Z'
    if modifiers == ['Num']:
        return key in '0123456789' and len(key) == 1
    if modifiers not in ([], ['Shift']):
        return False
    if key in ('Tab', 'Escape', 'Enter') or re.fullmatch(r'F[0-9]+', key):
        return False
    if modifiers == ['Shift'] and re.fullmatch('[0-9]', key):
        return False
    return True


def validate_shortcuts(mapping, *, for_browser=False):
    """Validate overrides, effective defaults and cross-action collisions.

    Unknown existing shapes fail closed on read, without rewriting storage.
    Browser saves additionally reject unusable bindings of executable actions.
    Runtime aliases must be unambiguous without changing stored spelling.
    """
    if type(mapping) is not dict or set(mapping) - DEFAULT_SHORTCUTS.keys():
        raise ValueError('invalid_image_sorter_shortcuts')
    seen, runtime_seen = {}, {}
    for action, defaults in DEFAULT_SHORTCUTS.items():
        bindings = mapping.get(action, defaults)
        if type(bindings) is not list or not 1 <= len(bindings) <= MAX_BINDINGS:
            raise ValueError('invalid_image_sorter_shortcuts')
        own, runtime_own = set(), set()
        for binding in bindings:
            normalized = normalize_shortcut(binding)
            runtime = browser_key(binding, action=action)
            if (normalized in own or (normalized in seen and seen[normalized] != action)
                    or runtime in runtime_own
                    or (runtime in runtime_seen and runtime_seen[runtime] != action)):
                raise ValueError('conflicting_image_sorter_shortcuts')
            if for_browser and not browser_compatible(binding, action=action):
                raise ValueError('unsupported_browser_shortcut')
            own.add(normalized)
            runtime_own.add(runtime)
            seen[normalized] = action
            runtime_seen[runtime] = action
    return copy.deepcopy(mapping)


def browser_spec(mapping, *, valid=True):
    """Return bounded public capability data, never raw invalid storage."""
    if valid:
        try:
            mapping = validate_shortcuts(mapping)
        except ValueError:
            valid = False
    mapping = mapping if valid else {}
    actions = []
    for action, defaults in DEFAULT_SHORTCUTS.items():
        bindings = list(mapping.get(action, defaults))
        available = valid and all(browser_compatible(key, action=action) for key in bindings)
        reason = ('现有快捷键配置无法核实；自定义模式已停用，请在桌面核对。' if not valid else
                  '' if available else '包含浏览器或系统保留组合；请改为支持的按键后保存。')
        actions.append({'id': action, 'label': ACTION_LABELS[action],
                        'defaults': list(defaults), 'bindings': bindings,
                        'keys': [browser_key(key, action=action) for key in bindings] if available else [],
                        'available': available, 'editable': valid,
                        'reason': reason})
    return {'version': 1, 'valid': valid, 'max_bindings': MAX_BINDINGS,
            'actions': actions,
            'note': '自定义模式沿用桌面语义：D/→ 为下一项，S/↓ 保留到所选目录（无所选时使用默认目录）；固定模式 D/→ 仍为保留。仅媒体浏览区聚焦时生效。'}

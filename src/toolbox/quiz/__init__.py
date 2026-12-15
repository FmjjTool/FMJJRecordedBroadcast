"""默认版刷题工具的本机题库、分组、子集和快捷键用例。

沿用 quiz.db schema 2（题目、选项、子集、进度均按关系表保存）。题库标识是
稳定的数字字符串，编辑生成新版本。原版带有选项字母的模型只在界面和判分中
使用，入库时转换回无前缀格式。
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import store, exchange
from .models import Question, QuestionBank
from .practice import (DEFAULT_KEYS, LETTERS, MAX_QUESTIONS, Question as Row,
                       QuizError, number, text)
from .shortcut_defaults import DEFAULT_SHORTCUTS
from .store import StoreError

ERRORS = (QuizError, StoreError)


def shortcuts(values=None):
    keys = values if values is not None else store.read_keys()
    if keys is None:
        return dict(DEFAULT_SHORTCUTS)
    if isinstance(keys, dict) and keys.keys() == DEFAULT_KEYS.keys():
        keys = {new: keys[old] for new, old in zip(DEFAULT_SHORTCUTS, DEFAULT_KEYS)}
    if not isinstance(keys, dict) or keys.keys() != DEFAULT_SHORTCUTS.keys():
        raise QuizError('请检查快捷键设置')
    keys = {key: text(value, 80) for key, value in keys.items()}
    nonempty = [v.casefold() for v in keys.values() if v]
    if len(nonempty) != len(set(nonempty)):
        raise QuizError('快捷键有重复，请调整后重试')
    if values is not None:
        store.save_keys(keys)
    return keys


def _question(row, tags=(), stats=None):
    data = asdict(row)
    data['options'] = [f'{k}. {val}' for k, val in zip(LETTERS, row.options)]
    data['tags'] = [text(tag) for tag in tags]
    if stats:
        data.update(attempt_count=stats['attempts'], correct_count=stats['correct'])
    return Question.from_dict(data)


def rows(bank):
    for q in bank.questions:
        values = q.to_dict()
        values['options'] = [option.removeprefix(f'{k}. ') for k, option in zip(LETTERS, q.options)]
        yield Row.parse(q.id, values)


def load_bank(key, *, snapshot=None):
    row, stats = store.read_bank(int(key))
    try:
        raw = row['data'] if snapshot is None else snapshot
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            raise ValueError
        bank = QuestionBank(row['name'])
        bank.key, bank.edition = str(row['id']), row['edition']
        bank.next_id = number(data['next_id'], 1, 2**63-1)
        bank.groups = data.get('groups', {})
        bank.subset_meta = data.get('subset_meta', {})
        bank.source_file = data.get('source_file')
        bank.source_hash = data.get('source_hash', '')
        for item in data['questions']:
            q = Row.parse(item['id'], item)
            bank.add_question(_question(q, item.get('tags', []), stats.get(q.id)))
        return bank
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise QuizError('题库数据不完整，请检查题库或重新导入') from None


def reload_bank(bank):
    current = load_bank(bank.key)
    bank.__dict__.update(current.__dict__)


def save_bank(bank):
    if len(bank) > MAX_QUESTIONS:
        raise QuizError('单个题库最多 10000 题，请拆分后重试')
    items = [dict(asdict(row), tags=[text(t) for t in q.tags]) for row, q in zip(rows(bank), bank.questions)]
    ids = {q.id for q in bank.questions}
    if len(ids) != len(items):
        raise QuizError('题目编号重复')
    groups = {}
    for name, group in bank.groups.items():
        kept = [qid for qid in group if qid in ids]
        if kept:
            groups[text(name, required=True)] = kept
    meta = {name: bank.subset_meta[name] for name in groups if name in bank.subset_meta}
    data = dict(questions=items, groups=groups, subset_meta=meta,
                next_id=max(bank.next_id, max(ids, default=0) + 1),
                source_file=bank.source_file, source_hash=bank.source_hash)
    key, edition = store.save_edition(int(bank.key) if bank.key else None, bank.edition, data,
                                      text(bank.name, required=True))
    bank.key, bank.edition, bank.next_id, bank.groups, bank.subset_meta = (
        str(key), edition, data['next_id'], groups, meta)


def import_bank(path, sheets=None, cancel=None, name=None):
    """多工作表先返回选择列表。只记录本次实际导入的源文件，忽略 JSON 内的来源。"""
    names, questions, digest = exchange.read_questions(path, sheets, cancel)
    if names:
        return names, None
    bank = QuestionBank(Path(path).stem if name is None else name)
    bank.questions = [_question(q) for q in questions]
    if Path(path).suffix.lower() in ('.xlsx', '.csv'):
        bank.source_file, bank.source_hash = str(path), digest
    exchange.check(cancel)
    save_bank(bank)
    return [], bank


def export_bank(bank, path):
    exchange.export_rows(path, list(rows(bank)))


def source_available(bank):
    return exchange.source_available(bank.source_file, bank.source_hash)


def write_back(bank):
    try:
        current = load_bank(bank.key)
        if not current.source_hash or current.edition != bank.edition:
            raise QuizError('题库已更改，请重新打开后再试')
        digest, backup = exchange.write_back(current.source_file, current.source_hash, list(rows(current)))
    except (OSError, ValueError, ImportError):
        return False, '无法回写，请检查原文件是否变动或被占用。可以使用「导出题库」另存。'
    bank.source_hash = digest
    try:
        save_bank(bank)
    except ERRORS:
        return False, '源文件已写入并备份，来源状态保存失败，请重新导入后再回写。'
    return True, f'已回写源文件，备份为 {backup.name}'


class BankService:
    """对接原版题库面板的收藏、最近使用、分组及回收操作。"""

    def __init__(self):
        self.scan()

    load = staticmethod(load_bank)

    def scan(self, keyword='', only_favorite=False, group=''):
        entries = store.catalog()
        self.favorite_banks = {str(r['id']) for r in entries if r['favorite']}
        self.bank_groups = {str(r['id']): r['category'] for r in entries if r['category']}
        self.recent = {str(r['id']) for r in entries if r['recent']}
        return [(r['name'], str(r['id'])) for r in entries
                if keyword.strip().casefold() in r['name'].casefold()
                and (not only_favorite or r['favorite'])
                and (group in ('', '全部分组') or r['category'] == ('' if group == '未分组' else group))]

    @staticmethod
    def display_label(name, key, is_fav, is_recent, group):
        tag = f'[{group}] ' if group else ''
        # 宿主界面会过滤 emoji，用 BMP 星标区分收藏（★）与最近使用（☆）。
        return ('★ ' if is_fav else '☆ ' if is_recent else '') + tag + name

    def all_group_names(self):
        return sorted(set(self.bank_groups.values()))

    def group_of(self, key):
        return self.bank_groups.get(key)

    def toggle_favorite(self, key):
        favorite = key not in self.favorite_banks
        store.change_bank(int(key), 'favorite', favorite)
        if favorite:
            self.favorite_banks.add(key)
        else:
            self.favorite_banks.discard(key)
        return favorite

    @staticmethod
    def mark_recent_bank(key):
        store.change_bank(int(key), 'recent', time.time_ns())

    @staticmethod
    def location(key):
        bank = load_bank(key)
        return exchange.source_directory(bank.source_file, bank.source_hash)

    @staticmethod
    def read_bank_name(key):
        return load_bank(key).name

    @staticmethod
    def rename_bank(bank, name):
        try:
            name = text(name, required=True)
            store.change_bank(int(bank.key), 'name', name)
            bank.name = name
            return True, name, bank.key
        except ERRORS as exc:
            return False, str(exc), bank.key

    @staticmethod
    def delete_bank(key):
        store.change_bank(int(key), 'archived', True)
        return True, '', key

    @staticmethod
    def archived():
        return [(r['name'], str(r['id'])) for r in store.catalog(True)]

    @staticmethod
    def restore(key):
        store.change_bank(int(key), 'archived', False)

    def assign_group(self, key, name):
        name = text(name)
        if name in ('全部分组', '未分组'):
            return False, '请换一个分组名'
        store.change_bank(int(key), 'category', name)
        self.scan()
        return True, name

    def unassign_group(self, key):
        old = self.group_of(key)
        self.assign_group(key, '')
        return bool(old), old

    def create_group_and_assign(self, key, name):
        if not name.strip() or name.strip() in self.all_group_names():
            return False, '分组名不能为空或与已有分组重复'
        return self.assign_group(key, name)

    def rename_group(self, old, new):
        new = text(new)
        if not new or new in ('全部分组', '未分组') or new in self.all_group_names():
            return False, '分组名无效或已存在', 0
        count = store.regroup(old, new)
        self.scan()
        return True, new, count

    def delete_group(self, name):
        count = store.regroup(name, '')
        self.scan()
        return True, name, count


@dataclass
class Subset:
    id: str
    name: str
    bank_key: str
    question_ids: list[int]
    created_at: str
    last_practiced_at: str = ''


class SubsetManager:
    """子集仍存于所属题库版本的 groups 字段，补充原版的标识和时间。"""

    def __init__(self):
        self.bank = None

    def list_for_bank(self, key):
        bank = self.bank
        if bank is None or bank.key != key:
            return []
        result = []
        for name, ids in bank.groups.items():
            meta = bank.subset_meta.setdefault(name, {'id': uuid.uuid4().hex, 'created_at': ''})
            result.append(Subset(meta['id'], name, key, ids, meta['created_at'], meta.get('last', '')))
        return result

    def get(self, uid):
        return next((s for s in self.list_for_bank(self.bank.key) if s.id == uid), None)

    def _save(self):
        try:
            save_bank(self.bank)
        except ERRORS:
            reload_bank(self.bank)
            raise

    def create(self, name, key, ids):
        name = text(name)
        if not name or name in self.bank.groups or key != self.bank.key:
            return None
        uid = uuid.uuid4().hex
        self.bank.groups[name] = ids
        self.bank.subset_meta[name] = {'id': uid, 'created_at': datetime.now().isoformat()}
        self._save()
        return self.get(uid)

    def rename(self, uid, name):
        name = text(name)
        if not name or name in self.bank.groups:
            return False
        old = self.get(uid).name
        self.bank.groups[name] = self.bank.groups.pop(old)
        self.bank.subset_meta[name] = self.bank.subset_meta.pop(old)
        self._save()
        return True

    def update_questions(self, uid, ids):
        self.bank.groups[self.get(uid).name] = ids
        self._save()

    def touch_practiced(self, uid):
        self.bank.subset_meta[self.get(uid).name]['last'] = datetime.now().isoformat()
        self._save()

    def delete(self, uid):
        name = self.get(uid).name
        self.bank.groups.pop(name)
        self.bank.subset_meta.pop(name)
        self._save()

    def prune_missing(self, valid_ids):
        """题目删除后清理子集里失效的编号，空子集一并移除。"""
        changed = 0
        touched = False
        for name in list(self.bank.groups):
            old = self.bank.groups[name]
            kept = [qid for qid in old if qid in valid_ids]
            if kept == old:
                continue
            touched = True
            changed += len(old) - len(kept)
            if kept:
                self.bank.groups[name] = kept
            else:
                self.bank.groups.pop(name)
                self.bank.subset_meta.pop(name, None)
        if touched:
            self._save()
        return changed


def wrong_ids(bank):
    _, stats = store.read_bank(int(bank.key))
    return [q.id for q in bank.questions if stats.get(q.id, {}).get('wrong')]


def clear_wrong(bank):
    store.clear_wrong(int(bank.key))

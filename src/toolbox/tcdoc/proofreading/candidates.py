"""将五表原有业务取值和已关联的校对方案应用于本批真实候选，禁止重选来源。"""
from __future__ import annotations

from copy import deepcopy

from .. import bridge
from . import matching, service, store
from .contracts import ProofreadError


_PROTECTED = {
    'posts': {*bridge.LINK_COLUMNS, '发布平台', '作品ID'},
    'lives': {'直播标题', '开始时间', '直播链接1'},
    'songs': {'歌曲名称', 'B站链接'},
    'events': {'活动名称', '活动日期', '场馆地址', '活动歌单_网易云', '活动歌单_酷狗', '活动歌单_QQ'},
    'merch': {'周边名称', '周边价格', '首发日期', '获取方式', '来源渠道'},
}


def rules(doc, tab, origin):
    return store.upload_link(doc, tab, origin)


def apply(records, target, fields, profile, origin, pairs, *, cancel=None):
    """内置转换保留原业务语义，显式绑定只调整本次可写内容。"""
    doc, tab = target['doc_key'], target['tab_id']
    plan = rules(doc, tab, origin)
    if not plan:
        return records, None, [{} for _ in records]
    rows = []
    for record in records:
        row = dict(record if profile == 'lives' else record['columns'])
        row['_raw'] = record.get('_raw') or row.get('_raw') or {}
        rows.append(row)
    dataset = service.legacy_plan(dict(target, columns=fields), rows,
                                  mappings={'*': pairs})['dataset']
    by_id = {f['fieldID']: f for f in fields}
    names = matching.columns(profile, doc, tab, fields, direct=origin == 'direct')
    internal = {name: k for k, name in names.items() if name}
    raw_targets = {title for title, source in pairs.items()
                   if isinstance(source, str) and source.startswith('@')}
    protected = _PROTECTED[profile] | {names.get(key) for key in _PROTECTED[profile]}
    # 专用回填与禁写列不能借 @ 原始字段映射取得普通字段写入能力。
    protected |= {'活动歌单_网易云', '活动歌单_酷狗', '活动歌单_QQ'}
    if profile == 'songs':
        protected |= {bridge.SONG_BILI_COLUMN, names.get(bridge.SONG_BILI_COLUMN)}
    allowed_keys = {names.get(k) for k in _PROTECTED[profile]}
    if profile == 'posts':
        allowed_keys = {names[k] for k in bridge.LINK_COLUMNS}
    elif profile != 'lives':
        allowed_keys = {names[matching.NAMES[profile]]}
    if by_id.get(plan['match_field'], {}).get('fieldTitle') not in allowed_keys:
        raise ProofreadError('上传关联的行匹配列与业务身份不一致，请重新测试方案')
    bindings, used = [], set()
    for binding in plan['bindings']:
        field = by_id.get(binding['target'])
        title = (field or {}).get('fieldTitle')
        is_raw = title in raw_targets
        if ((title not in internal and not is_raw) or title in used
                or field['fieldType'] not in (1, 2, 3, 4, 8, 9, 17)
                or is_raw and title in protected):
            raise ProofreadError('关联的字段已失效、重复或不允许写入，请检查上传方案')
        used.add(title)
        bindings.append((binding, field, title))
    regex = service._regex_values(dataset, bindings, cancel=cancel)
    result, overrides = [], []
    missing = object()
    for index, (record, original) in enumerate(zip(records, dataset['rows'])):
        if cancel and cancel():
            raise InterruptedError('校对已取消')
        output = dict(rows[index])
        override = {}
        for binding, field, title in bindings:
            raw = service.value_at(original, binding['source'], missing=missing)
            if raw is missing:
                raise ProofreadError(f'第 {index+1} 条缺少「{title}」对应的来源字段，请重测上传方案')
            if title in regex:
                converted = regex[title][index]
                if converted.get('error'):
                    raise ProofreadError(f'「{title}」的正则处理未通过，请重新测试')
                value = converted['value']
            else:
                value = service.apply_rule(raw, binding['rule'], binding.get('argument', ''), cancel=cancel)
            if isinstance(value, (list, dict)):
                if field['fieldType'] != 1:
                    raise ProofreadError(f'「{title}」需要单个值，请调整规则')
                value = service._json(value)
            if title in raw_targets:
                # 不改原始 JSON，也不让原编码器再用旧 raw 值覆盖已校对结果。
                # None 明确表示本次新增不写该列，不能回退原始值。
                from .business import _encode
                override[title], _missing = _encode(field, value, profile)
                continue
            key = internal[title]
            value = '' if value is None else str(value)
            if key in _PROTECTED[profile] and str(output.get(key) or '') != value:
                raise ProofreadError(f'上传方案不能改变「{title}」的业务身份或专用内容')
            output[key] = value
        result.append(output if profile == 'lives' else {**record, 'columns': output})
        overrides.append(override)
    return result, plan, overrides


def merge_values(values, kinds, skipped, overrides, fields):
    """在原编码完成后合入已校对的 raw 最终值，显式空值也移除旧编码。"""
    by_title = {field['fieldTitle']: field for field in fields}
    if (not isinstance(overrides, dict) or len(by_title) != len(fields)
            or any(title not in by_title or by_title[title]['fieldType'] not in (1, 2, 3, 4, 8, 9, 17)
                   for title in overrides)):
        raise ProofreadError('已校对的原始字段目标已失效，请重新核对')
    values, kinds, skipped = deepcopy(values), dict(kinds), dict(skipped)
    for title, encoded in overrides.items():
        values.pop(title, None)
        kinds.pop(title, None)
        skipped.pop(title, None)
        if encoded is not None:
            values[title] = deepcopy(encoded)
            kinds[title] = by_title[title]['fieldType']
    return values, kinds, skipped


def images(profile, record, names, fields, kinds, skipped, merch_images):
    """仅接受该业务的图片角色，已准备的附件不能改投其它可见图片列。"""
    groups = {}
    if profile == 'merch':
        groups = merch_images(record)
    elif profile != 'lives':
        role = '宣传图' if profile == 'events' else '封面图'
        if record.get('_images'):
            groups[role] = record['_images']
        if profile == 'posts':
            if not record.get('_comment_images_prepared'):
                raise ProofreadError('请在校对前准备评论区图片')
            if record.get('_comment_images'):
                groups['评论区图片'] = record['_comment_images']
    checked = {}
    for role, images in groups.items():
        title = names.get(role)
        field = fields.get(title, {})
        if (field.get('fieldType') not in ((5, 6) if profile == 'merch' else (5,))
                or title in checked or (role != '评论区图片' and profile != 'merch' and kinds.get(title) != 5)):
            if role == '评论区图片':
                skipped[role] = '缺少独立的评论区图片列，已跳过'
                continue
            raise ProofreadError(f'请核对「{role}」的图片列，未上传附件')
        checked[title] = (role, images)
    return checked


def choices(values, kinds, fields, profile):
    created = {}
    for title, kind in kinds.items():
        if kind not in (9, 17):
            continue
        options = fields[title].get('_options') or []
        for value in values.get(title) or []:
            name = value.get('text')
            hits = [o for o in options if o.get('text') == name]
            if hits:
                if len(hits) != 1 or not hits[0].get('id') or value.get('id') != hits[0]['id']:
                    raise ProofreadError(f'「{title}」存在不唯一或已变化的下拉选项')
            elif (profile == 'posts' and title in {'发布账号', '发布平台', '动态类型', '发布位置'}
                  and not value.get('id') and name and name == name.strip() and len(name.splitlines()) == 1):
                created.setdefault(title, []).append(name)
            else:
                raise ProofreadError(f'「{title}」不能自动添加此选项')
    return created

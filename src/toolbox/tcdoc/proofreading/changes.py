"""专用回填的字段、行身份、旧值和提交内容校对。无客户端读写和界面依赖。"""
from __future__ import annotations

from copy import deepcopy

from . import dispatch
from .contracts import ProofreadError


def unique(records, record_id):
    matches = [r for r in records if r.get('recordID') == record_id]
    if not record_id or len(matches) != 1 or not isinstance(matches[0].get('values'), dict):
        raise ProofreadError('无法唯一核对云端记录，请重新读取')
    return matches[0]


def field_signature(fields):
    result = [(f.get('fieldID'), f.get('fieldTitle'), int(f.get('fieldType') or 0)) for f in fields]
    ids, titles = {f[0] for f in result}, {f[1] for f in result}
    if not all(ids) or not all(titles) or len(ids) != len(result) or len(titles) != len(result):
        raise ProofreadError('回填列缺少唯一身份，已停止')
    return result


def cover_basis(local, items, fields, cloud):
    """绑定每个本地文件、目标记录和旧图片列表，不保存图片字节。"""
    if len(local) != len(items):
        raise ProofreadError('回填清单与校对数量不一致')
    seen, rows = set(), []
    for source, result in zip(local, items):
        image = source['_image']
        rid = result.get('record_id')
        old = None
        if result.get('status') == 'matched':
            if rid in seen:
                raise ProofreadError('多张本地封面命中同一条记录，请分开核对')
            seen.add(rid)
            old = unique(cloud, rid)['values'].get(result['field'])
        rows.append((str(image.path), dispatch.attachment(image), result, old))
    return {'columns': field_signature(fields), 'records': deepcopy(rows)}


def playlist_value(field_title, url, field_type, name=''):
    from ..protection_rules import validate_playlist_url
    validate_playlist_url(field_title, url)
    if int(field_type) == 8:
        return [{'type': 'url', 'text': str(name or '').strip() or url, 'link': url}]
    if int(field_type) == 1:
        return [{'type': 'text', 'text': url}]
    raise ProofreadError('歌单链接必须写入指定的链接或文本列')


def playlist_change(record, column, fields, url, field_type, name):
    from ..protection_rules import _playlist_current
    old = record['values'].get(column)
    if _playlist_current(old) != '':
        raise ProofreadError('歌单回填只允许原本为空的列')
    signature = field_signature([f for f in fields if f.get('fieldTitle') == column])
    if len(signature) != 1 or signature[0][2] != field_type:
        raise ProofreadError('活动歌单字段已经变化')
    encoded = playlist_value(column, url, field_type, name)
    update = dispatch.row_update(record['recordID'], {column: encoded})
    return {'column': signature, 'old': old, 'update': update}


def summary_basis(text, identities):
    return {'column': 'AI 摘要', 'rows': identities, 'value': text}

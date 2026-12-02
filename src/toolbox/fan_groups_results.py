"""Immutable current-query fan-group snapshots used by the existing XLSX exporter.

In-memory snapshots are derived, bounded and expire after one hour. No browser
rows, paths or platform inputs are accepted by export; no second on-disk cache.
"""
from collections import OrderedDict
import copy
import re
import secrets
import threading
import time

from . import fan_groups_store as files
from .output_privacy import public_payload

_LOCK=threading.Lock()
_RESULTS=OrderedDict()
TTL=3600
MAX_BYTES=16*1024**2


def _prune():
    now=time.monotonic()
    for key in list(_RESULTS):
        if _RESULTS[key]['deadline']<=now:_RESULTS.pop(key)


def _https(url):
    from urllib.parse import urlsplit
    if not url:return ''
    try:
        parts=urlsplit(url)
        if (parts.scheme=='https' and not parts.username and not parts.password
                and parts.port in (None,443) and parts.hostname
                and any(parts.hostname==host or parts.hostname.endswith('.'+host)
                        for host in ('weibo.com','douyin.com','bilibili.com'))):return url
    except ValueError:pass
    return ''


def freeze(platform,owner_id,groups,changes):
    files.safe_groups(platform,owner_id,groups)
    rows=[]
    for group in groups:
        item=group.to_dict()
        item.pop('raw',None)
        item['avatar_path']=''
        item['avatar']=''
        item['url']=_https(item['url'])
        rows.append(public_payload(item))
    payload={'platform':platform,'owner_id':owner_id,'groups':rows,
             'changes':{key:value for key,value in changes.items()}}
    data=files.encoded(payload)
    with files.session(platform,owner_id) as (_,binding):pass
    token=secrets.token_hex(16)
    with _LOCK:
        _prune()
        while _RESULTS and (len(_RESULTS)>=8 or sum(row['size'] for row in _RESULTS.values())+len(data)>MAX_BYTES):
            _RESULTS.popitem(last=False)
        _RESULTS[token]={'deadline':time.monotonic()+TTL,'data':data,'binding':binding,'size':len(data)}
    return token


def export(payload):
    from platforms import fan_groups as fg
    if (type(payload) is not dict or set(payload)!={'result_id'}
            or type(payload['result_id']) is not str or not re.fullmatch(r'[0-9a-f]{32}',payload['result_id'])):
        raise ValueError('粉丝群导出只接受本次结果编号')
    with _LOCK:
        _prune()
        snapshot=copy.deepcopy(_RESULTS.get(payload['result_id']))
    if snapshot is None:
        raise ValueError('本次结果已过期、被回收或服务已重启，请重新查询')
    result=files.decode(snapshot['data'])
    platform,owner_id=result['platform'],result['owner_id']
    if platform not in {'douyin','weibo','bilibili'}:
        raise ValueError('本次结果不支持此导出入口')
    groups=[fg.FanGroup(**{key:value for key,value in row.items() if key!='platform_label'})
            for row in result['groups']]
    files.safe_groups(platform,owner_id,groups)
    with files.session(platform,owner_id,write=True,expected=snapshot['binding']) as (owner,binding):
        if binding!=snapshot['binding']:
            raise ValueError('导出配置或目录身份已变化，请重新查询')
        name='粉丝群结果_'+secrets.token_hex(12)+'.xlsx'
        fg.export_xlsx(platform,owner_id,groups,result['changes'],path=owner.path/name,overwrite=False)
        data=owner.read(name,32*1024**2)
    return {'data':data,'filename':name}

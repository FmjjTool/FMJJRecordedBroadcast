"""L3 media classification plans, bound to desktop settings and native files.

Capabilities are process-local, expiring and single-use. A confirmed execution
returns per-item observed effects; neither failures nor missing HTTP responses
authorize an automatic retry. Desktop settings and cache remain canonical.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import copy
from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import threading
import time

from image_sorter.constants import BUILTIN_FOLDERS, SUPPORTED_IMAGE_FORMATS, SUPPORTED_FORMATS
from image_sorter.core.classification import render_auto_rename_stem
from image_sorter.core import safe_cache
from . import image_sorter_guard as guard
from . import image_sorter_media as media
from .image_sorter_guard import recording_directory
from .recording_file_store import RecordingPartialError

_LOCK = threading.RLock()
_SCANS, _PLANS = {}, {}
_TTL, _RECEIPT_TTL, _CAP = 300, 86400, 32
_TOKEN = re.compile(r'^[a-f0-9]{32}$')
_MAX_BATCH = 200


def payload(raw, allowed, required=()):
    if type(raw) is not dict or set(raw) - set(allowed) or set(required) - set(raw):
        raise ValueError('媒体请求字段不正确，请刷新页面')
    return raw


@contextmanager
def context():
    from .config_manager import image_sorter_context_readonly_session
    with image_sorter_context_readonly_session() as value:
        if not value:
            raise ValueError('媒体设置不可用，请先完成初始设置')
        yield value


def _trim(table, ttl):
    now = time.monotonic()
    for key in list(table):
        item = table[key]
        age = now - item['created']
        if not item.get('running') and age > (_RECEIPT_TTL if item.get('receipt') else ttl):
            del table[key]


def _put(table, value):
    with _LOCK:
        _trim(table, _TTL)
        if len(table) >= _CAP:
            raise ValueError('媒体会话已达上限，请稍后重试')
        token = secrets.token_hex(16)
        table[token] = dict(value, created=time.monotonic())
        return token


def _stamp(value):
    return datetime.fromtimestamp(value / 1e9).strftime('%Y-%m-%d %H:%M:%S')


def _date_rows(rows, cache_root, budget):
    # Desktop fast grouping: a stat-matching cached timestamp, otherwise mtime.
    # Date strings are host-local, as in the desktop resolver; browsers must not
    # reinterpret them in their own timezone. This read never persists misses.
    with safe_cache.grouping_session(cache_root, check=budget.check) as cache:
        for row in rows:
            snapshot = row['snapshot']
            value = cache.timestamp(str(Path(row['base']) / row['rel']),
                                    snapshot['size'], snapshot['mtime_ns'], row['created_ns'])
            row['grouping_timestamp'] = snapshot['mtime_ns'] / 1e9 if value is None else value
            row['date_source'] = 'mtime' if value is None else 'cache'
            try:
                value = row['grouping_timestamp']
                date = datetime.fromtimestamp(value) if value > 0 else None
            except (ValueError, OSError, OverflowError):
                date = None
            if date is None:
                row['date_keys'] = ['date/unknown', 'date/unknown/month', 'date/unknown/day']
                row['date_labels'] = ['未知', '??', '??']
                row['date_label'] = '未知日期'
            else:
                year, month, day = date.strftime('%Y'), date.strftime('%m'), date.strftime('%d')
                row['date_keys'] = ['date/' + year, 'date/' + year + '/' + month,
                                    'date/' + year + '/' + month + '/' + day]
                row['date_labels'] = [year + '年', month + '月', day + '日']
                row['date_label'] = date.strftime('%Y-%m-%d')


def _date_groups(items, rows):
    groups = {}
    for index, row in rows:
        for depth, key in enumerate(row['date_keys']):
            group = groups.setdefault(key, {'key': key, 'parent': row['date_keys'][depth - 1] if depth else '',
                'label': row['date_labels'][depth], 'depth': depth, 'count': 0})
            group['count'] += 1
    return sorted(groups.values(), key=lambda group: (group['key'].startswith('date/unknown'),
                  tuple(-int(part) for part in group['key'].split('/')[1:]) if not group['key'].startswith('date/unknown') else (), group['depth']))


def _target(root, name):
    return str(Path(root) / guard.relative(name))


def targets(settings, folder=''):
    base = settings['work_dir']
    if not base:
        return []
    base = guard.root(base)
    folder=guard.relative(folder) if folder else ''
    result, observed = [], {}
    with recording_directory(base,folder) as owner:
        names = owner.names(guard.MAX_ENTRIES)
        for name in names:
            if name.startswith('.'):
                continue
            try:
                with recording_directory(base, guard.relative(folder+'/'+name if folder else name)) as child:
                    observed[name] = child.directory_snapshot()
            except ValueError:
                # Plain regular files may coexist in the classification root;
                # links/unsupported nodes must never become target folders.
                owner.snapshot(name)
    for name in dict.fromkeys([*(BUILTIN_FOLDERS.values() if not folder else []), *observed]):
        result.append({'name': name, 'target': folder+'/'+name if folder else name,
                       'builtin': not folder and name in BUILTIN_FOLDERS.values(),
                       'exists': name in observed})
    return result


def folder_overview(folder=''):
    if type(folder) is not str:
        raise ValueError('分类目录不正确')
    folder=guard.relative(folder) if folder else ''
    with context() as ctx:
        return {'folder':folder,'parent':folder.rpartition('/')[0],
                'targets':targets(ctx['settings'],folder)}


def overview():
    with context() as ctx:
        settings = copy.deepcopy(ctx['settings'])
        folders = []
        for index, base in enumerate(settings['source_folders']):
            with recording_directory(guard.root(base)):
                folders.append({'index': index, 'path': base})
        return {'folders': folders, 'work_dir': settings['work_dir'],
                'work_dir_name': Path(settings['work_dir']).name if settings['work_dir'] else '',
                'targets': targets(settings), 'can_write': bool(settings['work_dir']),
                'settings': settings, 'revision': ctx['revision'],
                'note': '写操作先预览再确认；删除移入「删除」目录。视频预览为首帧，另存不会覆盖源文件。'}


def scan(kind='all', keyword='', limit=500, *, sort_order=None, sample_size=None,
         review_target='', is_cancelled=None, on_progress=None):
    if type(kind) is not str or kind not in {'all', 'image', 'video'}:
        raise ValueError('媒体类型不正确')
    if type(keyword) is not str or len(keyword) > 200 or any(ord(c) < 32 for c in keyword):
        raise ValueError('搜索词不正确')
    if type(limit) is not int or not 1 <= limit <= 2000:
        raise ValueError('显示数量应为 1–2000')
    if sort_order is not None and (type(sort_order) is not str or sort_order not in {'path', 'create_time', 'random'}):
        raise ValueError('媒体排序不正确')
    if sample_size is not None and (type(sample_size) is not int or not 1 <= sample_size <= 2000):
        raise ValueError('抽样数量应为 1–2000')
    if type(review_target) is not str:
        raise ValueError('复检目录不正确')
    budget = guard.Budget(is_cancelled, on_progress)
    with context() as ctx:
        settings = ctx['settings']
        bases = settings['source_folders']
        if review_target:
            if not settings['work_dir']:
                raise ValueError('请先设置分类工作目录')
            bases = [_target(settings['work_dir'], review_target)]
        rows, seen = [], set()
        for base in bases:
            observed = guard.observe(base, formats=SUPPORTED_FORMATS, budget=budget)
            for row in observed['rows']:
                identity = tuple(row['snapshot']['identity'])
                if identity in seen:
                    continue
                seen.add(identity)
                parent, _, name = row['rel'].rpartition('/')
                rows.append(dict(row, base=observed['root'], root_identity=observed['identity'],
                                 directory=observed['entries'][parent], name=name,
                                 kind='image' if Path(name).suffix.lower() in SUPPORTED_IMAGE_FORMATS else 'video'))
            budget.report(len(rows), max(1, len(rows)), '媒体目录已完整扫描')
        _date_rows(rows, ctx['cache_root'], budget)
        order = sort_order or settings['sort_order']
        if order == 'random':
            secrets.SystemRandom().shuffle(rows)
        elif order == 'create_time':
            rows.sort(key=lambda row: (-row['grouping_timestamp'], str(Path(row['base']) / row['rel']).lower()))
        else:
            rows.sort(key=lambda row: (row['base'].casefold(), row['rel'].casefold(), row['rel']))
        token = _put(_SCANS, {'revision': ctx['revision'], 'rows': rows})
        matches = [(index, row) for index, row in enumerate(rows)
                   if (kind == 'all' or row['kind'] == kind)
                   and keyword.casefold() in row['name'].casefold()]
        if sample_size is not None:
            matches = secrets.SystemRandom().sample(matches, min(sample_size, len(matches)))
        items = [dict(ref=f'{token}:{index}', name=row['name'], folder=Path(row['base']).name,
                      kind=row['kind'], is_image=row['kind']=='image', size=row['snapshot']['size'],
                      mtime=_stamp(row['snapshot']['mtime_ns']),
                       created=_stamp(row['created_ns']), date_key=row['date_keys'][-1],
                       date_keys=row['date_keys'], date_label=row['date_label'], date_source=row['date_source'])
                 for index, row in matches[:limit]]
        return {'scan_id': token, 'kind': kind, 'keyword': keyword, 'items': items,
                'date_groups': _date_groups(items, matches[:limit]), 'date_groups_scope': 'shown',
                'shown': len(items), 'total_files':len(rows),
                'images':sum(row['kind']=='image' for row in rows),
                'videos':sum(row['kind']=='video' for row in rows),
                'bytes':sum(row['snapshot']['size'] for row in rows),
                'truncated':len(matches)>limit, 'limit':limit, 'sort_order':order,
                'review_target':review_target, 'sample_size':sample_size,
                'note':'扫描标识五分钟内有效；复检与抽样不改变源目录设置。'}


def _selected(refs, revision, maximum=_MAX_BATCH):
    if type(refs) is not list or not 1 <= len(refs) <= maximum:
        raise ValueError(f'请选择 1–{maximum} 个媒体')
    selected, seen = [], set()
    with _LOCK:
        _trim(_SCANS, _TTL)
        for ref in refs:
            if type(ref) is not str or re.fullmatch('[a-f0-9]{32}:[0-9]{1,5}', ref) is None:
                raise ValueError('媒体标识无效，请重新扫描')
            token, index = ref.split(':')
            stored = _SCANS.get(token)
            if stored is None or stored['revision'] != revision or int(index) >= len(stored['rows']):
                raise ValueError('扫描或设置已过期，请重新扫描')
            row = copy.deepcopy(stored['rows'][int(index)])
            identity = tuple(row['snapshot']['identity'])
            if identity in seen:
                raise ValueError('选择中包含同一媒体的重复标识')
            seen.add(identity)
            selected.append(dict(row, ref=ref))
    return selected


@contextmanager
def _opened(row, *, write=False):
    with guard.opened_file(row['base'], row['rel'], write=write,
                          expected_root=row['root_identity'], expected=row['snapshot']) as opened:
        owner, name, snapshot = opened
        guard.namespace(owner, row['directory'], root_identity=row['root_identity'])
        yield owner, name, snapshot


def read_media(ref, *, details=False, is_cancelled=None):
    budget = guard.Budget(is_cancelled)
    with context() as ctx:
        row = _selected([ref], ctx['revision'])[0]
        with _opened(row) as (owner, name, snapshot):
            snapshot = dict(guard.meta(snapshot), sha256=guard.digest(owner, name, snapshot, budget))
            return {'info': media.metadata(owner,name,snapshot,cancel=is_cancelled)} if details else media.preview(owner,name,snapshot,cancel=is_cancelled)


def _unique(name, occupied):
    guard.leaf(name)
    candidate = name
    for number in range(10001):
        if candidate.casefold() not in occupied:
            occupied.add(candidate.casefold())
            return candidate
        path = Path(name)
        candidate = f'{path.stem} ({number+1}){path.suffix}'
        guard.leaf(candidate)
    raise ValueError('同名文件过多，请更换目标目录')


def _target_state(settings, name, *, allow_builtin=False,allow_missing=False):
    if not settings['work_dir']:
        raise ValueError('请先设置分类工作目录')
    base, name = guard.root(settings['work_dir']), guard.relative(name)
    folder,_,leaf=name.rpartition('/')
    with recording_directory(base,folder) as parent:
        root_state = {'identity':parent.directory_snapshot()['identity'], 'names':parent.names(guard.MAX_ENTRIES)}
        root_id = parent.root_identity
        if leaf not in root_state['names']:
            if not allow_missing and (not allow_builtin or name not in BUILTIN_FOLDERS.values()):
                raise ValueError('目标分类目录不存在')
            return {'base':base,'name':name,'leaf':leaf,'folder':folder,
                    'exists':False,'root_identity':root_id,'parent':root_state}
        with recording_directory(base,name) as target:
            state={'identity':target.directory_snapshot()['identity'],'names':target.names(guard.MAX_ENTRIES)}
    return {'base':base,'name':name,'leaf':leaf,'folder':folder,
            'exists':True,'root_identity':root_id,'parent':root_state,'directory':state}


def plan(raw, *, is_cancelled=None, on_progress=None):
    payload(raw, {'action','refs','target','name','new_name','options'}, {'action'})
    action=raw['action']
    if type(action) is not str or action not in {'copy','move','delete','rename','output','folder_create','folder_rename','folder_archive'}:
        raise ValueError('媒体操作不正确')
    budget=guard.Budget(is_cancelled,on_progress)
    with context() as ctx:
        settings=ctx['settings']
        folder=action.startswith('folder_')
        allowed=({'action','name','new_name'} if action=='folder_rename' else
                 {'action','name'} if folder else
                 {'action','refs','name'} if action=='rename' else
                 {'action','refs','options','target'} if action=='output' else
                 {'action','refs'} if action=='delete' else {'action','refs','target'})
        payload(raw,allowed,{'action','name'} if folder else {'action','refs'})
        if folder:
            name=guard.relative(raw.get('name'))
            if name in BUILTIN_FOLDERS.values() and action!='folder_create':
                raise ValueError('内置分类目录不能改名或归档')
            target=_target_state(settings,name,allow_missing=action=='folder_create')
            base=target['base']
            state=target['parent']
            if action=='folder_create':
                if target['leaf'].casefold() in {value.casefold() for value in state['names']}:
                    raise ValueError('同名目录或文件已经存在')
                new_name=name
                new_leaf=target['leaf']
            else:
                target['tree']=guard.observe(_target(base,name),formats=None,budget=budget)
                new_leaf=(guard.leaf(raw.get('new_name')) if action=='folder_rename'
                          else '.fmjj-image-sorter-archived-'+secrets.token_hex(12))
                new_name=target['folder']+'/'+new_leaf if target['folder'] else new_leaf
                if new_leaf.casefold() in {value.casefold() for value in state['names']}:
                    raise ValueError('同名目录或文件已经存在')
            rows=[]
            visible=[{'name':name,'target_name':new_name,'target':Path(base).name}]
            stored={'revision':ctx['revision'],'action':action,'target':target,'name':name,
                    'new_name':new_name,'new_leaf':new_leaf,'rows':rows}
        else:
            rows=_selected(raw['refs'],ctx['revision'])
            if action=='rename' and len(rows)!=1:
                raise ValueError('每次只能重命名一个媒体')
            if action=='rename':
                name=guard.leaf(raw.get('name'))
                if not Path(name).suffix:
                    name+=Path(rows[0]['name']).suffix
                if Path(name).suffix.lower() != Path(rows[0]['name']).suffix.lower():
                    raise ValueError('重命名不能改变媒体扩展名')
                target=None
            else:
                target=_target_state(settings,BUILTIN_FOLDERS['deleted'] if action=='delete' else raw.get('target'),allow_builtin=True)
            options=media.output_options(raw.get('options')) if action=='output' else None
            occupied=set(value.casefold() for value in (target.get('directory',{}).get('names',[]) if target else rows[0]['directory']['names']))
            visible=[]
            for index,row in enumerate(rows):
                budget.report(index,len(rows),'校验媒体计划')
                if target and os.path.normcase(str(Path(row['base'])/Path(row['rel']).parent))==os.path.normcase(_target(target['base'],target['name'])):
                    raise ValueError('媒体已在目标分类目录，请选择其它目录')
                with _opened(row) as (owner,source,snapshot):
                    if snapshot['size']<=0:
                        raise ValueError('空媒体文件不能分类，请先核对源文件')
                    snapshot=dict(guard.meta(snapshot),sha256=guard.digest(owner,source,snapshot,budget))
                    row['snapshot']=snapshot
                    if action!='rename':
                        row['md5']=guard.digest(owner,source,snapshot,budget,'md5')
                    output_name=name if action=='rename' else row['name']
                    if action=='output':
                        if row['kind']!=options['kind']:
                            raise ValueError('另存选项与媒体类型不一致')
                        output_name=Path(row['name']).stem+'.'+options['format']
                    elif action in {'copy','move','delete'} and settings['auto_rename_enabled']:
                        info=media.metadata(owner,source,snapshot,cancel=is_cancelled)
                        stem=render_auto_rename_stem(settings['auto_rename_pattern'],Path(_target(target['base'],target['name']))/row['name'],Path(row['base'])/row['rel'],info)[:150].rstrip(' ._')
                        if not stem:
                            raise ValueError('自动命名结果为空，请修改模板')
                        output_name=stem+Path(row['name']).suffix
                    if action=='rename':
                        if output_name.casefold() in occupied:
                            raise ValueError('新名称已存在或仅大小写不同')
                        guard.leaf(output_name)
                        row['target_name']=output_name
                    else:
                        row['target_name']=_unique(output_name,occupied)
                visible.append({'ref':row['ref'],'name':row['name'],'target_name':row['target_name'],'target':target['name'] if target else '原目录'})
            stored={'revision':ctx['revision'],'action':action,'target':target,'options':options,'rows':rows,'cache_root':ctx['cache_root']}
        token=_put(_PLANS,stored)
        return {'plan_id':token,'expires_in':_TTL,'action':action,'count':len(visible),'items':visible,
                'summary':f'待确认 {len(visible)} 项媒体操作；执行前将重新核验内容与目标目录。'}


def receipt(token):
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError('计划标识不正确')
    with _LOCK:
        _trim(_PLANS,_TTL)
        item=_PLANS.get(token)
        if item is None:
            raise ValueError('计划已过期或服务已重启；请先核对目录，勿自动重试')
        if item.get('receipt') is not None:
            return copy.deepcopy(item['receipt'])
        return {'plan_id':token,'status':'running' if item.get('running') else 'ready','ok':0,'failed':0,'items':[],
                'summary':'操作正在执行，请等待实际回执' if item.get('running') else '计划尚未执行'}


def _open_execution(stored,stack,budget):
    action,target=stored['action'],stored['target']
    owners={}
    def acquire(base,folder,write):
        key=(os.path.normcase(base),folder.casefold(),write)
        if key not in owners:
            owners[key]=stack.enter_context(recording_directory(base,folder,write=write))
        return owners[key]
    if target:
        parent=acquire(target['base'],target['folder'],True)
        guard.namespace(parent,target['parent'],root_identity=target['root_identity'])
        if target['exists']:
            destination=acquire(target['base'],target['name'],True)
            guard.namespace(destination,target['directory'],root_identity=target['root_identity'])
        else:
            destination=None
    else:
        destination=None
    for row in stored['rows']:
        budget.check()
        folder,_,name=row['rel'].rpartition('/')
        owner=acquire(row['base'],folder,action in {'move','delete','rename'})
        guard.namespace(owner,row['directory'],root_identity=row['root_identity'])
        snapshot=owner.snapshot(name)
        if not guard.same(row['snapshot'],snapshot) or guard.digest(owner,name,snapshot,budget)!=row['snapshot']['sha256']:
            raise ValueError('媒体内容与已确认计划不一致，请重新扫描')
        row['owner']=owner
    if target and not target['exists']:
        budget.check()
        guard.create_folder(parent,target['leaf'])
        stored['created_target']=True
        destination=acquire(target['base'],target['name'],True)
    return destination


def _folder_effect(stored,budget):
    budget.check()
    target=stored['target']
    base=target['base']
    proof={'name':stored['name'],'target_name':stored['new_name'],'changed':False,'verified':False}
    try:
        with recording_directory(base,target['folder'],write=True) as owner:
            guard.namespace(owner,target['parent'],root_identity=target['root_identity'])
            if stored['action']=='folder_create':
                budget.check()
                actual=guard.create_folder(owner,stored['new_leaf'])
            else:
                before=target['tree']
                after=guard.observe(_target(base,stored['name']),formats=None,budget=budget)
                if before!=after:
                    raise ValueError('分类目录内容已经变化，请重新预览')
                actual=guard.rename_folder(base,stored['name'],stored['new_leaf'],target['directory'],budget,internal=True)
            proof['changed']=True
            with recording_directory(base,stored['new_name']) as observed:
                if observed.directory_snapshot()['identity']!=actual['identity']:
                    raise ValueError('分类目录写后身份未核实')
        return {'name':stored['name'],'target_name':stored['new_name'],'status':'completed','verified':True}
    except RecordingPartialError:
        raise
    except Exception:
        if proof['changed']:
            raise RecordingPartialError(proof) from None
        raise


def execute(raw, *, is_cancelled=None, on_progress=None):
    payload(raw,{'plan_id','confirmed'},{'plan_id','confirmed'})
    token=raw['plan_id']
    if raw['confirmed'] is not True or type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise ValueError('请确认有效的媒体预览计划')
    with _LOCK:
        _trim(_PLANS,_TTL)
        stored=_PLANS.get(token)
        if stored is None:
            raise ValueError('计划已过期，请核对目录后重新预览')
        if stored.get('running') or stored.get('receipt'):
            raise ValueError('此计划已提交；请查看原计划回执，不要重复执行')
        stored['running']=True
    budget=guard.Budget(is_cancelled,on_progress)
    rows=stored['rows']
    result={'plan_id':token,'status':'rejected','ok':0,'failed':0,'items':[]}
    effect=False
    try:
        with context() as ctx:
            if ctx['revision']!=stored['revision']:
                raise ValueError('媒体设置已经变化，请重新预览')
            if stored['action'].startswith('folder_'):
                try:
                    item=_folder_effect(stored,budget)
                except RecordingPartialError as exc:
                    effect=True
                    result['items'].append({'name':stored['name'],'target_name':stored['new_name'],
                                            'status':'uncertain','verified':False,'effect':exc.receipt})
                    raise
                effect=True
                result['items'].append(item)
            else:
                with ExitStack() as stack:
                    cache=(stack.enter_context(safe_cache.session(ctx['cache_root'],check=budget.check))
                           if stored['action']!='rename' else None)
                    destination=_open_execution(stored,stack,budget)
                    effect=bool(stored.get('created_target'))
                    for index,row in enumerate(rows):
                        budget.report(index,len(rows),'执行已确认的媒体操作')
                        owner=row['owner']
                        item={key:row[key] for key in ('ref','name','target_name')}
                        item.update(status='uncertain',verified=False,classified_recorded=False)
                        try:
                            if stored['action']=='rename':
                                owner.rename(row['name'],row['target_name'],expected=row['snapshot'])
                                effect=True
                                try:
                                    actual=owner.snapshot(row['target_name'])
                                    verified=actual['identity']==row['snapshot']['identity'] and owner.hash(row['target_name'],max_bytes=guard.MAX_FILE_BYTES,check=budget.check)==row['snapshot']['sha256']
                                    if not verified:
                                        raise ValueError('媒体改名后内容未核实')
                                except Exception:
                                    raise RecordingPartialError({'renamed':True,'verified':False})
                            elif stored['action']=='output':
                                actual=media.output(owner,row['name'],row['snapshot'],destination,row['target_name'],stored['options'],cancel=is_cancelled,on_progress=on_progress)
                            elif stored['action']=='copy':
                                actual=guard.copy_file(owner,row['name'],row['snapshot'],destination,row['target_name'],budget)
                            else:
                                actual=guard.move_file(owner,row['name'],row['snapshot'],destination,row['target_name'],budget)
                            effect=True
                            item.update(status='completed',verified=True)
                            result['items'].append(item)
                            if cache is not None:
                                # Another save is not the same content as its source.
                                value=row['md5']
                                if stored['action']=='output':
                                    value=guard.digest(destination,row['target_name'],actual,budget,'md5')
                                cache.mark([value,row['md5']])
                                item['classified_recorded']=True
                        except RecordingPartialError as exc:
                            effect=True
                            item.update(status='uncertain',effect=exc.receipt,reason='文件已发生变化，写后核对未完成')
                            if item not in result['items']:
                                result['items'].append(item)
                            raise
                        except Exception:
                            if item not in result['items']:
                                item['status']='failed'
                                result['items'].append(item)
                            raise
        result['status']='completed'
    except (guard.Cancelled,media.MediaCancelled):
        result['status']='partial' if effect else 'cancelled'
        result['reason']='操作已取消，请核对逐项回执'
    except RecordingPartialError as exc:
        effect=True
        if not any(item['status']=='uncertain' for item in result['items']):
            result['items'].append({'name':stored.get('name',(stored.get('target') or {}).get('name','')),
                                    'status':'uncertain','verified':False,'effect':exc.receipt})
        result['status']='uncertain'
        result['reason']='文件或目录可能已经变化，写后核对未完成；请先核对实际回执'
    except Exception as exc:
        effect=effect or bool(stored.get('created_target'))
        uncertain=any(item['status']=='uncertain' for item in result['items'])
        result['status']='uncertain' if uncertain else 'partial' if effect else 'rejected'
        result['reason']=str(exc) if isinstance(exc,ValueError) else '媒体操作未完成，请核对实际回执'
    finally:
        for row in rows:
            row.pop('owner',None)
        attempted={item.get('ref') for item in result['items']}
        for row in rows:
            if row['ref'] not in attempted:
                result['items'].append({key:row[key] for key in ('ref','name','target_name')} | {
                    'status':'not_attempted','verified':False,'classified_recorded':False})
        result['ok']=sum(item['status']=='completed' and item.get('verified') for item in result['items'])
        result['failed']=len(rows or [None])-result['ok']
        result['summary']=f'实际完成 {result["ok"]} 项，未完成 {result["failed"]} 项；状态 {result["status"]}'
        if stored.get('created_target'):
            result['created_target']=stored['target']['name']
    # Configuration CAS must happen after the read-only settings pin closes.
    if result['status']=='completed' and stored['action'] in {'folder_rename','folder_archive'}:
        try:
            from .config_manager import save_image_sorter_settings
            with context() as current:
                configured=list(current['settings']['classified_target_folders'])
                revision=current['revision']
                if revision!=stored['revision']:
                    raise ValueError('目录已经变化，但设置版本已变化')
            old_path=str(Path(stored['target']['base'])/stored['name'])
            old=os.path.normcase(old_path)
            replacement=str(Path(stored['target']['base'])/stored['new_name'])
            changed=[]
            for value in configured:
                key=os.path.normcase(os.path.normpath(value))
                if key==old or key.startswith(old+os.sep):
                    changed.append(replacement+os.path.normpath(value)[len(old_path):]
                                   if stored['action']=='folder_rename' else None)
                else:
                    changed.append(value)
            if changed!=configured:
                save_image_sorter_settings({'classified_target_folders':[value for value in changed if value is not None]},revision)
        except Exception:
            result.update(status='partial',reason='目录已变化，但分类目录记录未同步；请核对设置')
            result['summary']=f'目录已变化；分类目录记录未同步，状态 partial'
    with _LOCK:
        stored['running']=False
        stored['receipt']=copy.deepcopy(result)
    return result


def save_settings(raw):
    payload(raw,{'revision','patch','confirmed'},{'revision','patch','confirmed'})
    if raw['confirmed'] is not True:
        raise ValueError('请确认设置变更')
    from .config_manager import save_image_sorter_settings
    patch=raw['patch']
    if type(patch) is not dict:
        raise ValueError('媒体设置不正确')
    with ExitStack() as stack:
        for key in ('source_folders','classified_target_folders'):
            if key in patch:
                if type(patch[key]) is not list or len(patch[key])>(32 if key=='source_folders' else 128):
                    raise ValueError('目录列表不正确')
                for value in patch[key]:
                    stack.enter_context(recording_directory(guard.root(value)))
        if patch.get('work_dir'):
            stack.enter_context(recording_directory(guard.root(patch['work_dir'])))
        with context() as current:
            work=patch.get('work_dir',current['settings']['work_dir'])
            if 'classified_target_folders' in patch:
                for value in patch['classified_target_folders']:
                    if not work or os.path.commonpath([guard.root(work),guard.root(value)]).casefold()!=guard.root(work).casefold() or guard.root(value).casefold()==guard.root(work).casefold():
                        raise ValueError('分类目录必须位于工作目录内')
        saved=save_image_sorter_settings(patch,raw['revision'])
    return {'settings':saved['settings'],'revision':saved['revision'],'summary':'媒体设置已按版本保存'}


def _classified_roots(settings):
    if not settings['work_dir']:
        return []
    work=guard.root(settings['work_dir'])
    result=[]
    candidates=[str(Path(work)/name) for name in BUILTIN_FOLDERS.values()]+settings['classified_target_folders']
    for value in candidates:
        base=guard.root(value)
        try:
            rel=Path(base).relative_to(Path(work)).as_posix()
        except ValueError:
            raise ValueError('已分类目录超出工作目录，请先核对媒体设置') from None
        rel=guard.relative(rel)
        state=_target_state(settings,rel,allow_missing=True)
        if not state['exists']:
            continue
        key=os.path.normcase(base)
        if any(key==os.path.normcase(old) or key.startswith(os.path.normcase(old)+os.sep) for old in result):
            continue
        result=[old for old in result if not os.path.normcase(old).startswith(key+os.sep)]
        result.append(base)
    return result


def analysis(refs, *, duplicates=False, keep_rule='latest', is_cancelled=None,on_progress=None):
    if type(keep_rule) is not str or keep_rule not in {'latest','manual'}:
        raise ValueError('重复文件保留规则不正确')
    budget=guard.Budget(is_cancelled,on_progress)
    with context() as ctx:
        rows=_selected(refs,ctx['revision'],guard.MAX_ENTRIES)
        groups={}
        with safe_cache.session(ctx['cache_root'],check=budget.check) as cache:
            classified=cache.classified()
            if not duplicates and ctx['settings']['work_dir']:
                for base in _classified_roots(ctx['settings']):
                    observed=guard.observe(base,formats=SUPPORTED_FORMATS,budget=budget)
                    for row in observed['rows']:
                        with guard.opened_file(base,row['rel'],expected_root=observed['identity'],expected=row['snapshot']) as (owner,name,snapshot):
                            classified.add(guard.digest(owner,name,snapshot,budget,'md5'))
            for index,row in enumerate(rows):
                budget.report(index,len(rows),'计算媒体内容 MD5')
                with _opened(row) as (owner,name,snapshot):
                    value=guard.digest(owner,name,snapshot,budget,'md5')
                groups.setdefault(value,[]).append(row)
        if duplicates:
            result=[]
            for group in groups.values():
                if len(group)<2:
                    continue
                if keep_rule=='latest':
                    group.sort(key=lambda row:(row['snapshot']['mtime_ns'],row['rel']),reverse=True)
                result.append([row['ref'] for row in group])
            return {'groups':result,'duplicate_count':sum(map(len,result)),
                    'summary':f'检测到 {len(result)} 组重复文件，共 {sum(map(len,result))} 个'}
        kept=[row['ref'] for value,group in groups.items() if value not in classified for row in group]
        return {'refs':kept,'kept':len(kept),'excluded':len(rows)-len(kept),
                'summary':f'已排除 {len(rows)-len(kept)} 个已分类文件，保留 {len(kept)} 个文件'}

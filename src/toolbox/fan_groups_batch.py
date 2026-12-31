"""Bounded QQ subscription batches; immutable, one-use server plans.

fan_groups_task remains the sole target writer and qq_groups_store the history
writer. Their two commit points have separate receipts; no cross-file atomicity
or automatic rollback is claimed. Raw share links never enter the public DTO.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import re
import secrets
import threading
import time

from platforms import fan_groups as fg
from . import fan_groups_control as control
from . import fan_groups_task as targets
from . import qq_groups_store as history_store
from . import fan_groups_http as net
from .fan_groups_store import safe_groups

_LOCK=threading.Lock()
_PLANS=OrderedDict()
_BUSY=threading.Lock()
MAX_ITEMS=100
MAX_OUTPUT=128*1024**2
TTL=300


class BatchFailure(ValueError):
    def __init__(self,result):
        super().__init__('批次结束时未能完整核对状态，已完成回执保留，请刷新后检查')
        self.result=result


class BatchWriteLimit(ValueError):
    pass


def _request(payload,allowed):
    if type(payload) is not dict or set(payload)-allowed:
        raise ValueError('粉丝群请求格式无效或含未知参数')


def _parse_input(value):
    if type(value) is not str or not 0<len(value)<=8192 or any(ord(ch)<32 for ch in value):
        raise ValueError('群号或分享链接格式无效')
    value=value.strip()
    if not re.fullmatch(r'[0-9]{5,12}',value):
        value=fg.qq_share_url(value)
        net.target(value,'GET')
    no=fg.extract_qq_group_no(value)
    return no,value,'share' if fg.is_qq_share_text(value) else 'login'


def preview(payload,*,name=''):
    _request(payload,{'mode','text'})
    mode=payload.get('mode')
    if type(mode) is not str or mode not in {'catalog','custom'}:
        raise ValueError('请选择自定义导入或按群号订阅目录')
    if mode=='catalog':
        if payload.get('text','')!='':
            raise ValueError('目录订阅不接受自定义文本')
        source=[(row['no'],row['name']) for row in fg.qq_group_catalog()]
    else:
        text=payload.get('text')
        if type(text) is not str or len(text)>128*1024 or '\x00' in text:
            raise ValueError('批量输入超过大小预算或格式无效')
        source=[(line.strip(),'') for line in text.splitlines() if line.strip()]
    if not 0<len(source)<=MAX_ITEMS:
        raise ValueError(f'每批请提供1–{MAX_ITEMS}条记录')
    if (type(name) is not str or len(name)>300 or any(ord(ch)<32 for ch in name)
            or name and len(source)!=1):
        raise ValueError('自定义群名仅支持单条记录且须为有效文本')
    if name:source=[(source[0][0],name.strip())]
    # Full validation finishes before storing a plan or making any network call.
    normalized=[]
    for index,(value,name) in enumerate(source,1):
        try:no,value,kind=_parse_input(value)
        except ValueError:
            raise ValueError(f'第{index}条不是有效群号或受控分享链接') from None
        normalized.append({'index':index,'no':no,'input':value,'name':name,'source':kind})
    with targets.safe_target_session() as session:
        existing={fg.extract_qq_group_no(row['input']):row for row in session.items
                  if row['platform']=='qqgroup'}
        disabled=control.disabled_group_ids('qqgroup','')
        seen=set()
        for row in normalized:
            previous=existing.get(row['no'])
            preserve_share=(mode=='catalog' and previous and fg.is_qq_share_text(previous['input']))
            row['action']=('skip' if row['no'] in seen or preserve_share or row['no'] in disabled else
                           'update' if previous else 'subscribe')
            if previous and not row['name']:row['name']=previous.get('name','')
            seen.add(row['no'])
        binding=copy.deepcopy(session.binding)
    token=secrets.token_hex(32)
    public=[{key:row[key] for key in ('index','no','name','source','action')} for row in normalized]
    now=time.monotonic()
    with _LOCK:
        for key in list(_PLANS):
            if _PLANS[key]['deadline']<=now:_PLANS.pop(key)
        while len(_PLANS)>=8:_PLANS.popitem(last=False)
        _PLANS[token]={'deadline':now+TTL,'binding':binding,'items':normalized,'mode':mode}
    return {'plan_id':token,'expires_in':TTL,'total':len(public),'items':public,
            'note':'逐条查询并保存订阅；已有分享链接或已停用的群跳过。取消保留已完成记录；历史与订阅分别核对。'}


def _safe_error(exc):
    if isinstance(exc,net.FanGroupCancelled):return '已取消'
    text=str(exc)
    if re.search(r'登录|账号|认证|票据|cookie|token',text,re.I):return '需要登录或账号状态已变化'
    if re.search(r'预算|限制|超过',text):return '请求或数据超过安全预算'
    if re.search(r'路径|链接文件|目录|存储|历史库|名单|写入|占用|快照',text):return '本地状态未能安全核对，请刷新后检查'
    return '群资料读取或保存未完成，请稍后核对'


def execute(payload,on_log=None,is_cancelled=None,on_progress=None):
    _request(payload,{'plan_id','confirmed'})
    token=payload.get('plan_id')
    if (type(token) is not str or not re.fullmatch(r'[0-9a-f]{64}',token)
            or payload.get('confirmed') is not True):
        raise ValueError('批量订阅需要有效计划与明确确认')
    if not _BUSY.acquire(blocking=False):
        raise ValueError('粉丝群批次正在执行，请稍后重试')
    result=None
    try:
        with _LOCK:plan=_PLANS.pop(token,None)
        if plan is None or plan['deadline']<=time.monotonic():
            raise ValueError('批次已过期、已使用或服务已重启，请重新预览')
        result={'total':len(plan['items']),'ok':0,'failed':0,'skipped':0,'unprocessed':0,
                'receipts':[],'results':[],'cancelled':False,'partial':False}
        written=0
        def reserve(size):
            nonlocal written
            if type(size) is not int or size<0 or written+size>MAX_OUTPUT:
                raise BatchWriteLimit('粉丝群批次输出超过累计大小预算')
            written+=size
        with net.scope(is_cancelled) as budget:
            with targets.safe_target_session(write=True) as session:
                if session.binding!=plan['binding']:
                    raise ValueError('配置或订阅名单已变化，请重新预览')
                disabled=control.disabled_group_ids('qqgroup','')
                session.reserve=reserve
                for row in plan['items']:
                    try:budget.check()
                    except net.FanGroupCancelled:
                        result['cancelled']=True;break
                    except net.FanGroupHTTPError:
                        result['partial']=True;break
                    receipt={'index':row['index'],'no':row['no'],'name':row['name'],
                             'state':'unprocessed','history_saved':False,'subscribed':False,
                             'verified':False,'recovery':[]}
                    if row['action']=='skip' or row['no'] in disabled:
                        receipt.update(state='skipped',verified=True)
                        if row['no'] in disabled:
                            receipt['error']='该群已停用，已跳过'
                        result['skipped']+=1;result['receipts'].append(receipt);continue
                    message=f"处理QQ群 {row['index']}/{result['total']}"
                    if on_log:on_log(message)
                    if on_progress:on_progress((row['index']-1)/result['total'],message)
                    try:
                        group=fg.fetch_qqgroup_any(row['input'])
                        safe_groups('qqgroup',row['no'],[group])
                        if group.group_id!=row['no']:
                            raise ValueError('群资料编号不一致')
                        # Preserve single-query / refresh avatar behavior through
                        # the same bounded anonymous image owner as manual refresh.
                        fg.download_group_avatar(group)
                        budget.check()
                        receipt['name']=row['name'] or group.name or row['no']
                        with history_store.safe_history_session(write=True,check=budget.check,reserve=reserve) as (history,_):
                            previous=history.latest(row['no'])
                            saved=history.record(group,row['source'])
                            receipt['history_saved']=True
                            if saved.get('backup'):receipt['recovery'].append(saved['backup'])
                        budget.check()
                        saved=session.upsert_qq(row['no'],row['input'],receipt['name'])
                        receipt['subscribed']=True
                        if saved.get('backup'):receipt['recovery'].append(saved['backup'])
                        receipt.update(state='completed',verified=True)
                        result['ok']+=1
                        old=(previous or {}).get('member_count')
                        delta=(group.member_count-old if type(old) is int and type(group.member_count) is int else None)
                        result['results'].append({'no':row['no'],'name':receipt['name'],'members':group.member_count,
                                                  'delta':delta,'subscribed':True})
                    except net.FanGroupCancelled:
                        receipt.update(state='cancelled',error='已取消')
                        result['cancelled']=True
                    except BatchWriteLimit:
                        receipt.update(state='partial' if receipt['history_saved'] else 'failed',
                                       error='批次输出超过累计大小预算，已停止后续项目')
                        result['failed']+=1
                        result['partial']=True
                        result['receipts'].append(receipt)
                        break
                    except Exception as exc:
                        receipt.update(state='partial' if receipt['history_saved'] else 'failed',error=_safe_error(exc))
                        result['failed']+=1
                        if hasattr(exc,'receipt'):
                            receipt.update(state='uncertain',error='写入结果未能核对，请保留恢复备份并刷新检查')
                            extra=exc.receipt
                            if type(extra) is dict and type(extra.get('backup')) is str:
                                receipt['recovery'].append(extra['backup'])
                            result['partial']=True
                    result['receipts'].append(receipt)
                    if result['cancelled'] or receipt['state']=='uncertain':break
                    # An account change/budget exhaustion stops the complete batch.
                    try:budget.check()
                    except net.FanGroupCancelled:
                        result['cancelled']=True;break
                    except net.FanGroupHTTPError:
                        result['partial']=True;break
        result['unprocessed']=result['total']-len(result['receipts'])
        result['partial']=bool(result['partial'] or result['unprocessed'] or any(
            row['history_saved'] and not row['subscribed'] for row in result['receipts']))
        result['summary']=(f"已订阅 {result['ok']}/{result['total']}，失败 {result['failed']}，"
                           f"跳过 {result['skipped']}，未处理 {result['unprocessed']}"
                           +('；已取消，已完成记录保留' if result['cancelled'] else ''))
        if on_progress:on_progress(len(result['receipts'])/max(result['total'],1),result['summary'])
        from .output_privacy import public_payload
        return public_payload(result)
    except Exception:
        if result is not None and result['receipts']:
            result['partial']=True
            result['unprocessed']=result['total']-len(result['receipts'])
            result['summary']='批次未完整结束，已完成回执与恢复备份保留，请刷新后检查'
            from .output_privacy import public_payload
            raise BatchFailure(public_payload(result)) from None
        raise
    finally:
        _BUSY.release()

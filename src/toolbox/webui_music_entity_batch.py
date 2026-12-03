"""L3 explicit, one-shot 300-row exports of server-frozen entity selections.

No browser rows, destination paths, platform calls or automatic continuation are
accepted. Completed ranges advance only after a whole package is attached.
"""
from __future__ import annotations

import copy
import re
import secrets
import threading

from .webui_music_export import BasicRecordExports

ROUND_LIMIT=300
MAX_PLANS=64
MAX_STATES=8
FORMAT='basic_all'
_CONFIRM={'plan_id','batch_id','revision','offset','count','format','confirmed'}


class EntityBatchError(ValueError):
    def __init__(self,code='invalid_input',message='基础信息导出参数无效，请重新核对批次'):
        self.code=code
        super().__init__(message)


class MusicEntityBatchExports:
    def __init__(self,catalog,*,exporter=None):
        self.catalog=catalog
        self.exporter=exporter if exporter is not None else BasicRecordExports()
        self._lock=threading.RLock()
        self._closed=threading.Event()
        self._states={}
        self._plans={}

    def close(self):
        self._closed.set()
        with self._lock:
            for plan in self._plans.values():
                if plan['status']=='prepared': plan['status']='closed'
                plan.pop('job_status',None)

    def _check(self):
        if self._closed.is_set(): raise EntityBatchError('closed','基础信息导出服务已关闭')

    @staticmethod
    def _identity(payload,keys):
        if type(payload) is not dict or set(payload)!=keys:
            raise EntityBatchError()
        if type(payload.get('batch_id')) is not str or not re.fullmatch(r'v_[A-Za-z0-9_-]{32}',payload['batch_id']):
            raise EntityBatchError()

    def _state(self,batch_id):
        descriptor=self.catalog.batch_descriptor(batch_id)
        state=self._states.get(batch_id)
        if state is None:
            for key,old in tuple(self._states.items()):
                self._reconcile(old)
                previous=self._plans.get(old['plan_id'])
                if self.catalog.clock()>=old['deadline'] and (not previous or previous['status'] not in {'queued','running','awaiting_job'}):
                    self._plans.pop(old['plan_id'],None);del self._states[key]
            if len(self._states)>=MAX_STATES: raise EntityBatchError('limited','导出批次缓存已满，请稍后重试')
            state={'source':descriptor,'completed':0,'ranges':[],'plan_id':'',
                'deadline':self.catalog.clock()+descriptor['expires_in']+1}
            self._states[batch_id]=state
        elif any(descriptor[k]!=state['source'][k] for k in descriptor if k!='expires_in'):
            raise EntityBatchError('binding_changed','批次来源发生变化，请重新选择')
        self._reconcile(state)
        return state,descriptor

    def _reconcile(self,state):
        plan=self._plans.get(state['plan_id'])
        if not plan or plan['status'] not in {'queued','running','awaiting_job'}: return
        probe=plan.get('job_status')
        if probe is None: return
        status=probe()
        if status is None: return
        if status=='done' and plan['status']=='awaiting_job':
            if state['completed']!=plan['offset']: raise EntityBatchError('binding_changed','导出范围发生变化')
            state['completed']+=plan['count']
            state['ranges'].append({'start':plan['offset']+1,'end':state['completed']})
            plan['status']='completed'
        else:
            plan['status']='cancelled' if status=='cancelled' else 'failed'
            plan.pop('receipt',None)
        plan.pop('job_status',None)

    def _public(self,state,descriptor=None):
        source=copy.deepcopy(descriptor or state['source'])
        completed=state['completed']; total=source['total']
        plan=self._plans.get(state['plan_id'])
        result={'batch_id':source['batch_id'],'revision':source['revision'],
            'source':source,'total':total,'completed_count':completed,
            'completed_ranges':copy.deepcopy(state['ranges']),
            'remaining_count':total-completed,
            'remaining_range':{'start':completed+1,'end':total} if completed<total else None,
            'round_limit':ROUND_LIMIT,'format':FORMAT,'basic_fields_only':True,
            'status':plan['status'] if plan else 'ready'}
        if plan:
            result['plan']={key:plan[key] for key in ('plan_id','batch_id','revision','offset','count','format','status')}
            result['plan']['range']={'start':plan['offset']+1,'end':plan['offset']+plan['count']}
            if 'receipt' in plan: result['receipt']=copy.deepcopy(plan['receipt'])
        return result

    def status(self,payload):
        self._identity(payload,{'batch_id'})
        with self._lock:
            self._check()
            state,descriptor=self._state(payload['batch_id'])
            return self._public(state,descriptor)

    def prepare(self,payload):
        self._identity(payload,{'batch_id','format'})
        if type(payload['format']) is not str or payload['format']!=FORMAT: raise EntityBatchError()
        with self._lock:
            self._check()
            state,descriptor=self._state(payload['batch_id'])
            previous=self._plans.get(state['plan_id'])
            if previous and previous['status'] in {'queued','running','awaiting_job'}:
                raise EntityBatchError('busy','本批次已有导出任务，请重读原任务状态')
            if previous and previous['status']=='prepared': return self._public(state,descriptor)
            if state['completed']>=descriptor['total']:
                raise EntityBatchError('complete','本批次基础信息已全部导出')
            if previous: self._plans.pop(previous['plan_id'],None)
            if len(self._plans)>=MAX_PLANS:
                raise EntityBatchError('limited','导出轮次缓存已满，请重新读取并选择批次')
            plan={'plan_id':'p_'+secrets.token_urlsafe(24),'batch_id':descriptor['batch_id'],
                'revision':descriptor['revision'],'offset':state['completed'],
                'count':min(ROUND_LIMIT,descriptor['total']-state['completed']),
                'format':FORMAT,'status':'prepared'}
            self._plans[plan['plan_id']]=plan; state['plan_id']=plan['plan_id']
            return self._public(state,descriptor)

    def claim(self,payload):
        self._identity(payload,_CONFIRM)
        if (type(payload['plan_id']) is not str or not re.fullmatch(r'p_[A-Za-z0-9_-]{32}',payload['plan_id'])
                or type(payload['revision']) is not str or not re.fullmatch(r'[0-9a-f]{64}',payload['revision'])
                or type(payload['offset']) is not int or not 0<=payload['offset']<10000
                or type(payload['count']) is not int or not 1<=payload['count']<=ROUND_LIMIT
                or type(payload['format']) is not str or payload['format']!=FORMAT
                or payload['confirmed'] is not True): raise EntityBatchError()
        with self._lock:
            self._check()
            state,_=self._state(payload['batch_id'])
            plan=self._plans.get(payload['plan_id'])
            if (plan is None or state['plan_id']!=payload['plan_id']
                    or any(plan[key]!=payload[key] for key in _CONFIRM-{'confirmed'})
                    or plan['status']!='prepared'):
                raise EntityBatchError('binding_changed','导出确认已失效或已提交，请重读原任务状态')
            plan['status']='queued'
            return plan['plan_id']

    def submission_failed(self,plan_id):
        with self._lock:
            plan=self._plans.get(plan_id)
            if plan and plan['status']=='queued': plan['status']='failed'

    def bind_job(self,plan_id,status):
        if not callable(status): raise EntityBatchError()
        with self._lock:
            plan=self._plans.get(plan_id)
            if plan is None or 'job_status' in plan: raise EntityBatchError()
            plan['job_status']=status

    def run(self,plan_id,output_dir,*,checkpoint,on_progress,publish_file,is_cancelled):
        with self._lock:
            self._check()
            plan=self._plans.get(plan_id)
            if plan is None or plan['status']!='queued': raise EntityBatchError('replay','导出轮次已执行或未确认')
            plan['status']='running'
        def check():
            self._check(); checkpoint()
            if is_cancelled(): raise InterruptedError('基础信息导出已取消')
        try:
            check()
            descriptor=self.catalog.batch_descriptor(plan['batch_id'])
            records=self.catalog.batch_records(plan['batch_id'],is_cancelled=is_cancelled)
            if descriptor['revision']!=plan['revision'] or len(records)!=descriptor['total']:
                raise EntityBatchError('binding_changed','批次来源发生变化，未导出本轮')
            chosen=records[plan['offset']:plan['offset']+plan['count']]
            export_plan={key:plan[key] for key in ('batch_id','revision','offset','count','format')}
            public,archive,receipt=self.exporter.export_records(chosen,descriptor,export_plan,output_dir,
                checkpoint=check,on_progress=on_progress,is_cancelled=lambda:self._closed.is_set() or is_cancelled())
            check()
            self.catalog.batch_records(plan['batch_id'],is_cancelled=is_cancelled)
            with self._lock:
                check()
                publish_file(archive,receipt)
                check()
                state=self._states[plan['batch_id']]
                # The JobManager still has final quotas/cancellation to settle.
                # Count this range only after its trusted terminal status is done.
                plan['status']='awaiting_job'; plan['receipt']=public
                return self._public(state,self.catalog.batch_descriptor(plan['batch_id']))
        except BaseException:
            with self._lock:
                plan['status']='cancelled' if self._closed.is_set() or is_cancelled() else 'failed'
            raise

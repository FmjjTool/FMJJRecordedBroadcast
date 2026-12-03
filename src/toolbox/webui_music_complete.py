"""L3 owner for one WebUI app's read-only music snapshots and matching.

The frozen catalog, matcher and entity catalog remain the sole business owners.
This facade owns lifecycle and DTO boundaries and delegates explicitly confirmed
bounded basic-field exports. It has no cloud write, media download, legacy
resolver, account or configuration mutation path.
"""
from __future__ import annotations

import copy
import threading

from .music_complete_catalog import CompleteSongCatalog
from .music_complete_match import CompleteSongMatcher
from .music_entity_catalog import MusicEntityCatalog
from .webui_music_entity_batch import MusicEntityBatchExports

_FIELDS={
    'local_query':{'snapshot_id','query','singer','album','date_from','date_to','sort','direction','page_size','cursor'},
    'local_batch':{'snapshot_id','ids','album_id'},
    'batch_page':{'batch_id','page_size','cursor'},
    'match':{'batch_id','platforms','match_id'},
    'match_result':{'match_id','offset','page_size'},
    'entity':{'platform','kind','target'},
    'continue_entity':{'entity_id'},
    'entity_query':{'entity_id','query','sort','direction','page_size','cursor'},
    'entity_batch':{'entity_id','ids','all'},
    'entity_batch_page':{'batch_id','offset','page_size'},
    'entity_export_prepare':{'batch_id','format'},
    'entity_export_status':{'batch_id'},
    'entity_export':{'plan_id','batch_id','revision','offset','count','format','confirmed'},
}


class MusicCompleteOwner:
    def __init__(self, *, catalog=None, matcher=None, entities=None, entity_exports=None):
        self.catalog=catalog if catalog is not None else CompleteSongCatalog()
        self.matcher=matcher if matcher is not None else CompleteSongMatcher(self.catalog)
        self.entities=entities if entities is not None else MusicEntityCatalog()
        self.entity_exports=entity_exports if entity_exports is not None else MusicEntityBatchExports(self.entities)
        self._closed=threading.Event()

    def close(self):
        self._closed.set()
        self.entity_exports.close()
        try:
            self.matcher.close()
        finally:
            try:
                self.entities.close()
            finally:
                self.catalog.close()

    def _check(self):
        if self._closed.is_set(): raise ValueError('完整歌曲服务已关闭')

    def payload(self, operation, payload):
        self._check()
        if (operation not in _FIELDS or type(payload) is not dict
                or set(payload)-_FIELDS[operation]):
            raise ValueError('完整歌曲操作参数格式无效')
        return copy.deepcopy(payload)

    @staticmethod
    def job_summary(result):
        """Keep handles after cancellation without exceeding job result quotas.

        Full immutable results stay in their owners. The browser reads an
        explicit page after receiving this summary, including cancelled jobs.
        """
        value=copy.deepcopy({key:item for key,item in result.items() if key!='items'})
        value['items']=[]
        value['page_required']=True
        value['preview_truncated']=bool(result.get('items') or result.get('result_total'))
        if 'next_cursor' in value: value['next_cursor']=''
        if 'offset' in value:
            value['offset']=0
            value['has_more']=bool(value.get('result_total'))
            value['next_offset']=0 if value['has_more'] else None
        return value

    def capture_local_query(self, payload, *, is_cancelled=None):
        body=self.payload('local_query',payload)
        return self.catalog.query(body,is_cancelled=is_cancelled)

    def local_query(self, payload):
        body=self.payload('local_query',payload)
        if type(body.get('snapshot_id')) is not str or not body['snapshot_id']:
            raise ValueError('首轮完整歌曲读取须通过后台任务')
        return self.catalog.query(body)

    def local_batch(self, payload):
        return self.catalog.create_batch(self.payload('local_batch',payload))

    def batch_page(self, payload):
        return self.catalog.batch_page(self.payload('batch_page',payload))

    def match(self, payload, *, is_cancelled=None):
        return self.matcher.run(self.payload('match',payload),is_cancelled=is_cancelled)

    def match_result(self, payload):
        return self.matcher.result(self.payload('match_result',payload))

    def entity(self, payload, *, is_cancelled=None):
        return self.entities.open(self.payload('entity',payload),is_cancelled=is_cancelled)

    def continue_entity(self, payload, *, is_cancelled=None):
        return self.entities.continue_fetch(self.payload('continue_entity',payload),is_cancelled=is_cancelled)

    def entity_query(self, payload):
        return self.entities.query(self.payload('entity_query',payload))

    def entity_batch(self, payload):
        return self.entities.create_batch(self.payload('entity_batch',payload))

    def entity_batch_page(self, payload):
        body=self.payload('entity_batch_page',payload)
        offset,size=body.get('offset',0),body.get('page_size',50)
        if type(offset) is not int or not 0<=offset<=10000 or type(size) is not int or not 1<=size<=100:
            raise ValueError('实体选择分页参数无效')
        records=self.entities.batch_records(body.get('batch_id'))
        if offset>len(records): raise ValueError('实体选择分页位置无效')
        items=[]
        for index,row in enumerate(records[offset:offset+size],offset):
            item=row.public(); item['song_id']=item.pop('id')
            items.append({'row_no':index+1,**item})
        following=offset+len(items)
        return {'batch_id':body['batch_id'],'total':len(records),'offset':offset,
            'items':items,'has_more':following<len(records),
            'next_offset':following if following<len(records) else None}

    def entity_export_prepare(self,payload):
        return self.entity_exports.prepare(self.payload('entity_export_prepare',payload))

    def entity_export_status(self,payload):
        return self.entity_exports.status(self.payload('entity_export_status',payload))

    def claim_entity_export(self,payload):
        return self.entity_exports.claim(self.payload('entity_export',payload))

    def entity_export_submission_failed(self,plan_id):
        self.entity_exports.submission_failed(plan_id)

    def bind_entity_export_job(self,plan_id,status):
        self.entity_exports.bind_job(plan_id,status)

    def run_entity_export(self,plan_id,output_dir,**kwargs):
        self._check()
        return self.entity_exports.run(plan_id,output_dir,**kwargs)

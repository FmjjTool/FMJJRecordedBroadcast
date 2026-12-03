"""L3 online-entity collection, authenticated cursors and immutable selections.

Every continuation uses a server-owned target and provider cursor. Collected
pages are committed together or rejected without advancing. UI pagination sorts
the entire collected set first and binds its cursor to that exact revision.
Selections pin immutable row objects; selecting an entire entity requires proven
enumeration completeness. This module has no auth, export, download or cloud I/O.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass,field
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import unicodedata

from music.complete_metadata import MetadataError,MetadataSong,_id
from music.complete_transport import Budget,MetadataHTTPError,MetadataCancelled
from music.entity_pages import (EntityProvider,EntityError,EntityPage,EntityState,
                                MAX_ENTITY_ROWS,encoded,parse_target)

TTL_SECONDS=900
MAX_ENTITIES=4
MAX_BATCHES=8
MAX_PAGES_PER_RUN=10
MAX_TOTAL_PAGES=1005
MAX_MEMORY_BYTES=16*1024**2
MAX_ENTITY_REQUESTS=1200
MAX_ENTITY_RECEIVED_BYTES=64*1024**2
MAX_PAGE_SIZE=200
_SORTS={'row_no','title','singer','album','duration'}


class EntityCatalogError(ValueError):
    def __init__(self,code='invalid_input',message='线上实体查询或选择参数无效'):
        self.code=code
        super().__init__(message)


@dataclass
class _Entity:
    id: str
    target: object
    created: float
    lock: object=field(default_factory=threading.Lock)
    name: str=''
    rows: list=field(default_factory=list)
    ids: dict=field(default_factory=dict)
    seen: set=field(default_factory=set)
    next_state: object=None
    started: bool=False
    terminal: bool=False
    complete: bool=False
    status: str='partial'
    message: str=''
    expected: int|None=None
    snapshot_kind: str=''
    membership_revision: str=''
    revision: str=''
    pages: int=0
    size: int=1024
    state_size: int=0
    requests: int=0
    received: int=0


@dataclass(frozen=True)
class _Batch:
    id: str
    entity_id: str
    created: float
    rows: tuple
    row_ids: tuple
    revision: str
    source_complete: bool
    scope: str
    size: int
    platform: str
    kind: str
    name: str
    snapshot_kind: str


def _norm(value): return unicodedata.normalize('NFC',value).casefold()


def _row_size(row): return 2*len(encoded(row.public()))+1024


def _state_size(state):
    if state is None: return 0
    return 1024+sum(64+2*len(i) for i in state.ids)


class _EntityBudget(Budget):
    def __init__(self,entity,cancelled):
        super().__init__(cancelled)
        self.previous_requests=entity.requests
        self.previous_received=entity.received

    def charge(self,*,received=0,request=False):
        super().charge(received=received,request=request)
        if (self.previous_requests+self.requests>MAX_ENTITY_REQUESTS
                or self.previous_received+self.received>MAX_ENTITY_RECEIVED_BYTES):
            raise MetadataHTTPError('source_limited','实体跨轮累计请求或接收字节预算已满，已完成页保留')


class MusicEntityCatalog:
    def __init__(self,*,provider=None,clock=time.monotonic):
        self.provider=provider if provider is not None else EntityProvider()
        self.clock=clock
        self._entities=OrderedDict(); self._batches={}
        self._key=secrets.token_bytes(32)
        self._closed=threading.Event(); self._lock=threading.RLock()

    def close(self):
        self._closed.set()
        with self._lock: self._entities.clear(); self._batches.clear()

    def _check(self):
        if self._closed.is_set(): raise EntityCatalogError('closed','线上实体服务已关闭')
        now=self.clock()
        for key,value in tuple(self._entities.items()):
            if now-value.created>=TTL_SECONDS and not value.lock.locked(): del self._entities[key]
        for key,value in tuple(self._batches.items()):
            if now-value.created>=TTL_SECONDS: del self._batches[key]

    def _memory(self): return sum(x.size for x in self._entities.values())+sum(x.size for x in self._batches.values())

    def _get(self,identity):
        self._check()
        if type(identity) is not str or not re.fullmatch(r'e_[A-Za-z0-9_-]{32}',identity): raise EntityCatalogError()
        value=self._entities.get(identity)
        if value is None or self.clock()-value.created>=TTL_SECONDS: raise EntityCatalogError('expired','实体快照已过期，请重新抓取')
        return value

    def _row_id(self,entity,index,row):
        return 'u_'+hmac.new(self._key,encoded((entity.id,index,row.platform,row.id)),hashlib.sha256).hexdigest()[:32]

    def _item(self,entity,index):
        row=entity.rows[index]
        value=row.public(); value['song_id']=value.pop('id')
        return {'id':self._row_id(entity,index,row),'row_no':index+1,**value}

    def _summary(self,entity):
        return {'entity_id':entity.id,'platform':entity.target.platform,'kind':entity.target.kind,'name':entity.name,
            'status':entity.status,'complete':entity.complete,
            'can_continue':not entity.terminal and not self._closed.is_set() and self.clock()-entity.created<TTL_SECONDS,
            'expected_total':entity.expected,'available_total':len(entity.rows),'snapshot_kind':entity.snapshot_kind,
            'membership_revision':entity.membership_revision,'revision':entity.revision,'pages_received':entity.pages,
            'message':entity.message,'items':[self._item(entity,i) for i in range(min(20,len(entity.rows)))],
            'preview_truncated':len(entity.rows)>20,'expires_in':max(0,int(TTL_SECONDS-(self.clock()-entity.created)))}

    def open(self,payload,*,is_cancelled=None):
        if type(payload) is not dict or set(payload)!={'platform','kind','target'}: raise EntityCatalogError()
        target=parse_target(payload['platform'],payload['kind'],payload['target'])
        with self._lock:
            self._check()
            if len(self._entities)>=MAX_ENTITIES or self._memory()+1024>MAX_MEMORY_BYTES:
                raise EntityCatalogError('limited','实体缓存已满，请稍后重试')
            entity=_Entity('e_'+secrets.token_urlsafe(24),target,self.clock())
            entity.revision=hashlib.sha256(encoded((entity.id,0))).hexdigest()
            self._entities[entity.id]=entity
        return self._collect(entity,is_cancelled)

    def continue_fetch(self,payload,*,is_cancelled=None):
        if type(payload) is not dict or set(payload)!={'entity_id'}: raise EntityCatalogError()
        with self._lock: entity=self._get(payload['entity_id'])
        return self._collect(entity,is_cancelled)

    def _collect(self,entity,cancelled):
        with self._lock:
            self._check()
            if entity.id not in self._entities or self.clock()-entity.created>=TTL_SECONDS:
                raise EntityCatalogError('expired','实体快照已过期，请重新抓取')
            if not entity.lock.acquire(blocking=False): raise EntityCatalogError('busy','此实体正在抓取，请等待本轮结束')
        budget=_EntityBudget(entity,lambda:self._closed.is_set() or bool(cancelled and cancelled()))
        try:
            for _ in range(MAX_PAGES_PER_RUN):
                with self._lock:
                    if entity.terminal: break
                    if entity.pages>=MAX_TOTAL_PAGES:
                        entity.status='limited'; entity.terminal=True; entity.message='实体累计页数超过预算，已收集页保留'; break
                    state=entity.next_state
                budget.check()
                page=(self.provider.begin(entity.target,budget=budget) if not entity.started
                      else self.provider.fetch(state,budget=budget))
                budget.check()
                self._accept(entity,page)
            with self._lock:
                if not entity.terminal:
                    entity.status='partial'; entity.message='本轮分页预算已完成，可继续剩余页'
                return self._summary(entity)
        except MetadataCancelled:
            with self._lock:
                entity.status='cancelled'; entity.message='实体抓取已取消，已完成页保留'
                return self._summary(entity)
        except (EntityError,MetadataError,MetadataHTTPError) as error:
            with self._lock:
                fatal=error.code in ('changed','invalid_input','invalid_target')
                if error.code=='source_limited': entity.status='limited'; entity.terminal=True
                elif error.code=='limited': entity.status='partial'
                elif fatal: entity.status='incomplete'; entity.terminal=True
                else: entity.status='unavailable'
                entity.message=str(error)
                return self._summary(entity)
        finally:
            with self._lock:
                entity.requests+=budget.requests
                entity.received+=budget.received
            entity.lock.release()

    def _accept(self,entity,page):
        if (type(page) is not EntityPage or page.target!=entity.target or type(page.items) is not tuple
                or len(page.items)>MAX_ENTITY_ROWS or type(page.name) is not str or len(page.name)>1000
                or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in page.name)
                or type(page.complete) is not bool or page.status not in {'complete','partial','incomplete','unsupported'}
                or page.complete!=(page.status=='complete')
                or (page.next_state is not None)!=(page.status=='partial')
                or page.snapshot_kind not in {'single_response','fixed_membership','page_totals_only'}
                or (page.next_state is not None and (type(page.next_state) is not EntityState or page.next_state.target!=entity.target))
                or (page.complete and page.next_state is not None)
                or (page.expected_total is not None and (type(page.expected_total) is not int or not 0<=page.expected_total<=10000000))):
            raise EntityError('changed','实体分页响应与服务端目标或状态不一致')
        for row in page.items:
            if type(row) is not MetadataSong or row.platform!=entity.target.platform: raise EntityError('changed','实体曲目平台不符')
            _id(row.id,row.platform)
            if any(type(v) is not str or len(v)>2048 or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in v)
                   for v in (row.title,row.singer,row.album,row.url,row.mode)):
                raise EntityError('parse_changed','实体曲目字段不符合边界')
            if not row.title or type(row.duration) is not int or not 0<=row.duration<=86400: raise EntityError()
        with self._lock:
            self._check()
            if entity.id not in self._entities: raise EntityCatalogError('closed','线上实体服务已关闭')
            if self.clock()-entity.created>=TTL_SECONDS:
                raise EntityError('changed','实体快照在抓取期间过期，当前页未提交，请重新抓取')
            if entity.started and entity.snapshot_kind!=page.snapshot_kind: raise EntityError('changed','实体快照类型发生变化')
            if page.next_state is not None and entity.started and page.next_state==entity.next_state:
                raise EntityError('changed','实体分页游标未推进，已停止重复抓取')
            if entity.expected is not None and page.expected_total!=entity.expected: raise EntityError('changed','实体总数发生变化')
            if (entity.membership_revision and page.snapshot_kind=='fixed_membership'
                    and page.membership_revision!=entity.membership_revision): raise EntityError('changed','固定成员快照发生变化')
            current_ids=[r.id for r in page.items]
            if page.snapshot_kind=='page_totals_only' and (len(set(current_ids))!=len(current_ids) or entity.seen.intersection(current_ids)):
                raise EntityError('changed','空间分页返回重复曲目，拒绝伪造完整性')
            count=len(entity.rows)+len(page.items)
            if page.expected_total is not None and count>page.expected_total: raise EntityError('changed','累计曲目数超过声明总数')
            if page.complete and (page.expected_total is None or count!=page.expected_total):
                raise EntityError('changed','实体结束标记与累计曲目总数不一致')
            state_size=_state_size(page.next_state)
            additional=sum(_row_size(r) for r in page.items)+state_size-entity.state_size
            if count>MAX_ENTITY_ROWS or self._memory()+additional>MAX_MEMORY_BYTES:
                entity.status='limited'; entity.terminal=True; entity.complete=False
                entity.message='实体累计曲目或内存预算已满，当前页未提交，已完成页保留'
                return
            start=len(entity.rows)
            for index,row in enumerate(page.items,start):
                entity.ids[self._row_id(entity,index,row)]=index
            entity.rows.extend(page.items); entity.seen.update(current_ids)
            entity.name=page.name; entity.expected=page.expected_total
            entity.next_state=page.next_state; entity.started=True; entity.pages+=1
            entity.terminal=page.next_state is None; entity.complete=page.complete
            entity.status=page.status; entity.message=page.message; entity.snapshot_kind=page.snapshot_kind
            entity.membership_revision=page.membership_revision; entity.state_size=state_size; entity.size+=additional
            entity.revision=hashlib.sha256(encoded((entity.revision,[r.public() for r in page.items],page.complete,page.expected_total))).hexdigest()

    def query(self,payload):
        allowed={'entity_id','query','sort','direction','page_size','cursor'}
        if type(payload) is not dict or set(payload)-allowed: raise EntityCatalogError()
        query=payload.get('query',''); sort=payload.get('sort','row_no'); direction=payload.get('direction','none')
        size=payload.get('page_size',50); cursor=payload.get('cursor','')
        if (type(query) is not str or len(query)>200 or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in query)
                or type(sort) is not str or sort not in _SORTS or type(direction) is not str or direction not in {'asc','desc','none'}
                or type(size) is not int or not 1<=size<=MAX_PAGE_SIZE or type(cursor) is not str or len(cursor)>1024):
            raise EntityCatalogError()
        with self._lock:
            entity=self._get(payload.get('entity_id'))
            binding=hashlib.sha256(encoded((entity.id,entity.revision,query,sort,direction,size))).hexdigest()
            offset=0
            if cursor:
                try:
                    raw=base64.urlsafe_b64decode(cursor+'='*((-len(cursor))%4))
                    body,mac=raw[:-32],raw[-32:]
                    if not hmac.compare_digest(hmac.new(self._key,body,hashlib.sha256).digest(),mac): raise ValueError
                    actual,offset=json.loads(body)
                    if actual!=binding or type(offset) is not int or not 0<offset<=MAX_ENTITY_ROWS: raise ValueError
                except Exception: raise EntityCatalogError('expired','查询游标已失效或实体新增了页，请从首页刷新') from None
            indexes=[i for i,r in enumerate(entity.rows) if _norm(query) in _norm(r.title+' '+r.singer+' '+r.album)]
            if direction!='none' and sort!='row_no':
                def key(index):
                    value=getattr(entity.rows[index],sort)
                    return _norm(value) if type(value) is str else value
                nonempty=[i for i in indexes if key(i) not in ('',0,None)]
                empty=[i for i in indexes if key(i) in ('',0,None)]
                indexes=sorted(nonempty,key=key,reverse=direction=='desc')+empty
            elif direction=='desc': indexes.reverse()
            chosen=indexes[offset:offset+size]; following=offset+len(chosen)
            next_cursor=''
            if following<len(indexes):
                body=encoded((binding,following)); mac=hmac.new(self._key,body,hashlib.sha256).digest()
                next_cursor=base64.urlsafe_b64encode(body+mac).decode().rstrip('=')
            result=self._summary(entity)
            result.update(items=[self._item(entity,i) for i in chosen],total=len(indexes),next_cursor=next_cursor,
                          has_more=bool(next_cursor),preview_truncated=False)
            return result

    def create_batch(self,payload):
        if type(payload) is not dict or set(payload)-{'entity_id','ids','all'} or ('ids' in payload)==('all' in payload): raise EntityCatalogError()
        with self._lock:
            entity=self._get(payload.get('entity_id'))
            if 'all' in payload:
                if payload['all'] is not True or not entity.complete:
                    raise EntityCatalogError('incomplete','整实体选择需要完整性核对通过；可单独选择已取得的行')
                indexes=list(range(len(entity.rows))); scope='entity'
            else:
                ids=payload['ids']
                if (type(ids) is not list or not 1<=len(ids)<=MAX_ENTITY_ROWS
                        or any(type(x) is not str or not re.fullmatch(r'u_[a-f0-9]{32}',x) for x in ids)
                        or len(set(ids))!=len(ids) or any(x not in entity.ids for x in ids)):
                    raise EntityCatalogError('binding_changed','选择包含其它实体或失效行')
                indexes=sorted(entity.ids[x] for x in ids); scope='selection'
            if not indexes: raise EntityCatalogError('empty','实体没有可选择曲目')
            size=512+96*len(indexes)
            if len(self._batches)>=MAX_BATCHES or self._memory()+size>MAX_MEMORY_BYTES:
                raise EntityCatalogError('limited','实体选择缓存已满')
            batch=_Batch('v_'+secrets.token_urlsafe(24),entity.id,entity.created,
                tuple(entity.rows[i] for i in indexes),tuple(self._row_id(entity,i,entity.rows[i]) for i in indexes),
                entity.revision,entity.complete,scope,size,entity.target.platform,
                entity.target.kind,entity.name,entity.snapshot_kind)
            self._batches[batch.id]=batch
            return {'batch_id':batch.id,'entity_id':entity.id,'revision':batch.revision,'scope':scope,
                'source_complete':batch.source_complete,'total':len(batch.rows),'preview_truncated':len(batch.rows)>20,
                'items':[{'id':batch.row_ids[n],'song_id':r.id,**{k:v for k,v in r.public().items() if k!='id'}} for n,r in enumerate(batch.rows[:20])],
                'expires_in':max(0,int(TTL_SECONDS-(self.clock()-batch.created)))}

    def batch_records(self,batch_id,*,is_cancelled=None):
        with self._lock:
            self._check()
            if is_cancelled and is_cancelled(): raise InterruptedError('实体批次读取已取消')
            if type(batch_id) is not str or not re.fullmatch(r'v_[A-Za-z0-9_-]{32}',batch_id): raise EntityCatalogError()
            batch=self._batches.get(batch_id)
            if batch is None: raise EntityCatalogError('expired','实体选择已过期，请重新选择')
            return batch.rows

    def batch_descriptor(self,batch_id):
        """Return the frozen selection contract without exposing private storage."""
        with self._lock:
            self.batch_records(batch_id)
            batch=self._batches[batch_id]
            return {'batch_id':batch.id,'entity_id':batch.entity_id,
                'revision':batch.revision,'scope':batch.scope,
                'source_complete':batch.source_complete,'total':len(batch.rows),
                'platform':batch.platform,'kind':batch.kind,'name':batch.name,
                'snapshot_kind':batch.snapshot_kind,
                'expires_in':max(0,int(TTL_SECONDS-(self.clock()-batch.created)))}

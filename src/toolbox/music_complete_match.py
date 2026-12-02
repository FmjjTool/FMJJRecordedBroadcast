"""L3 resumable, read-only complete-song metadata matching.

The catalogue alone supplies immutable selected rows. Browser payloads contain
opaque batch/match handles and platform names, never songs, URLs or identifiers.
Partial/cancelled runs keep completed platform receipts; continuation binds the
same batch and platform order. No cloud write, export, media or credential API.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
from dataclasses import dataclass, field
import json
import re
import secrets
import threading
import time
import unicodedata

from music.complete_metadata import MetadataError, MetadataProvider, PLATFORMS, link_id
from music.complete_transport import Budget, MetadataHTTPError, MetadataCancelled

TTL_SECONDS = 900
MAX_MATCHES = 4
MAX_PAIRS_PER_RUN = 30
MAX_MEMORY_BYTES = 16 * 1024**2
MAX_PAGE_SIZE = 100


class MatchError(ValueError):
    def __init__(self, code='invalid_input', message='完整歌曲匹配参数无效，请重新选择'):
        self.code = code
        super().__init__(message)


@dataclass
class _Receipt:
    id: str
    batch_id: str
    platforms: tuple
    records: tuple
    created: float
    size: int
    next_index: int = 0
    status: str = 'partial'
    message: str = ''
    exhausted: bool = False
    rows: dict = field(default_factory=dict)
    lock: object = field(default_factory=threading.Lock)


def _text(value):
    return ''.join(unicodedata.normalize('NFC',value).casefold().split())


def _singers(value):
    return frozenset(_text(part) for part in re.split(r'[、,/，&;；]+',value) if _text(part))


def _duration(value):
    if type(value) is not str: return None
    if re.fullmatch(r'[0-9]{1,2}:[0-5][0-9]',value):
        m,s=value.split(':'); return int(m)*60+int(s)
    if re.fullmatch(r'[0-9]{1,5}',value): return int(value)
    return None


def _evidence(row, song):
    title = bool(_text(row.title)) and _text(row.title)==_text(song.title)
    source_singers, target_singers = _singers(row.singer), _singers(song.singer)
    singer = bool(source_singers) and source_singers==target_singers
    album = bool(_text(row.album) and _text(song.album)) and _text(row.album)==_text(song.album)
    expected = _duration(row.duration)
    duration = expected is not None and song.duration>0 and abs(expected-song.duration)<=3
    conflicts=[]
    if _text(row.album) and _text(song.album) and not album: conflicts.append('album')
    if expected is not None and song.duration>0 and not duration: conflicts.append('duration')
    # Preserve all title/version text. Substring/fuzzy agreement is candidate-only.
    if song.mode=='伴奏' and not any(word in _text(row.title) for word in ('伴奏','instrumental','offvocal')):
        conflicts.append('mode')
    score=60*title+30*singer+5*album+5*duration
    return {'title_exact':title,'singer_exact':singer,'album_exact':album,
            'duration_close':duration,'conflicts':conflicts,'score':score,
            'eligible':bool(title and singer and not conflicts)}


def _size(value):
    return 2*len(json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8'))+512


def _source_size(records):
    try:
        if type(records) is not tuple: raise ValueError
        total=0
        for row in records:
            values=(row.title,row.singer,row.album,row.duration)
            if (type(row.id) is not str or not re.fullmatch(r'r_[a-f0-9]{32}',row.id)
                    or type(row.row_no) is not int or not 0<=row.row_no<=2**31-1
                    or any(type(v) is not str for v in values) or type(row.links) is not tuple
                    or len(row.links)>len(PLATFORMS)
                    or any(type(p) is not tuple or len(p)!=2 or type(p[0]) is not str
                           or p[0] not in PLATFORMS or type(p[1]) is not str for p in row.links)
                    or len({p for p,_ in row.links})!=len(row.links)):
                raise ValueError
            total+=512+sum(len(v.encode('utf-8'))*2 for v in values)
            total+=sum(len(v.encode('utf-8'))*2 for _,v in row.links)
        return total
    except (AttributeError,TypeError,ValueError,UnicodeError):
        raise MatchError('invalid_source','完整歌曲批次字段无效，未发起匹配') from None


def _platform(row, platform, provider, budget):
    result={'status':'unavailable','source':'','metadata_complete':False,
            'search_complete':False,'link_state':'absent','message':'','items':[]}
    if (len(row.title)>500 or len(row.singer)>1000 or not row.title.strip()
            or any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in row.title+row.singer)):
        result.update(message='源歌曲字段超过匹配边界，未发起请求')
        return result
    links=dict(row.links)
    saved=links.get(platform,'')
    if saved:
        try:
            identity=link_id(platform,saved)
            result['link_state']='validated'
            candidates=provider.detail(platform,identity,budget=budget)
            checked=[{'song':s.public(),'evidence':_evidence(row,s)} for s in candidates]
            result['link_state']='matched' if any(x['evidence']['eligible'] for x in checked) else 'metadata_mismatch'
            if len(checked)==1 and checked[0]['evidence']['eligible']:
                result.update(status='matched',source='link',items=checked,
                              message='已存链接标识、歌名和演唱者一致；仅核对基本元数据')
                return result
        except (MetadataError,MetadataHTTPError) as error:
            if error.code in ('limited','cancelled'): raise
            result['link_state']=error.code
    keyword=f'{row.singer} {row.title}'.strip()
    if len(keyword)>1000:
        result.update(message='源歌曲搜索词超过大小预算，未发起搜索')
        return result
    try:
        candidates=provider.search(platform,keyword,budget=budget,limit=8)
        checked=[{'song':s.public(),'evidence':_evidence(row,s)} for s in candidates]
        checked.sort(key=lambda x:(-x['evidence']['score'],x['song']['id']))
        eligible=[x for x in checked if x['evidence']['eligible']]
        result.update(source='search',items=checked,
            status='matched' if len(eligible)==1 else 'candidates' if checked else 'no_match',
            message=('单页搜索中有唯一的歌名和演唱者一致项；仍需人工核对版本' if len(eligible)==1
                     else '仅展示受限搜索候选，不代表平台完整曲库' if checked
                     else '本次受限搜索未返回候选，不代表平台不存在该歌曲'))
    except (MetadataError,MetadataHTTPError) as error:
        if error.code in ('limited','cancelled'): raise
        result.update(status='unsupported' if error.code=='unsupported' else 'unavailable',message=str(error))
    return result


class CompleteSongMatcher:
    def __init__(self, catalog, *, provider=None, clock=time.monotonic):
        self.catalog=catalog
        self.provider=provider if provider is not None else MetadataProvider()
        self.clock=clock
        self._receipts=OrderedDict()
        self._lock=threading.RLock()
        self._closed=threading.Event()

    def close(self):
        self._closed.set()
        with self._lock: self._receipts.clear()

    def _check(self):
        if self._closed.is_set(): raise MatchError('closed','歌曲匹配服务已关闭')
        now=self.clock()
        for key,receipt in tuple(self._receipts.items()):
            if now-receipt.created>=TTL_SECONDS and not receipt.lock.locked():
                del self._receipts[key]

    def _get(self, identity):
        self._check()
        if type(identity) is not str or not re.fullmatch(r'm_[A-Za-z0-9_-]{32}',identity): raise MatchError()
        receipt=self._receipts.get(identity)
        if receipt is None or self.clock()-receipt.created>=TTL_SECONDS:
            raise MatchError('expired','匹配结果已过期，请重新选择歌曲')
        return receipt

    def _public(self, receipt, offset=0, page_size=20):
        total_pairs=len(receipt.records)*len(receipt.platforms)
        rows=list(receipt.rows.values())
        items=copy.deepcopy(rows[offset:offset+page_size])
        return {'match_id':receipt.id,'batch_id':receipt.batch_id,'platforms':list(receipt.platforms),
            'status':receipt.status,'complete':receipt.next_index==total_pairs,
            'can_continue':receipt.next_index<total_pairs and not receipt.exhausted
                           and not self._closed.is_set() and self.clock()-receipt.created<TTL_SECONDS,
            'total':len(receipt.records),'total_pairs':total_pairs,'processed_pairs':receipt.next_index,
            'next_index':receipt.next_index,'message':receipt.message,'items':items,
            'result_total':len(rows),'offset':offset,'has_more':offset+len(items)<len(rows),
            'next_offset':offset+len(items) if offset+len(items)<len(rows) else None,
            'expires_in':max(0,int(TTL_SECONDS-(self.clock()-receipt.created)))}

    def result(self, payload):
        if type(payload) is not dict or set(payload)-{'match_id','offset','page_size'}: raise MatchError()
        offset,pages=payload.get('offset',0),payload.get('page_size',20)
        if type(offset) is not int or not 0<=offset<=5000 or type(pages) is not int or not 1<=pages<=MAX_PAGE_SIZE:
            raise MatchError()
        with self._lock:
            return self._public(self._get(payload.get('match_id')),offset,pages)

    def run(self, payload, *, is_cancelled=None):
        if type(payload) is not dict or set(payload)-{'batch_id','platforms','match_id'}: raise MatchError()
        batch_id=payload.get('batch_id')
        platforms=payload.get('platforms',list(PLATFORMS))
        if (type(batch_id) is not str or not re.fullmatch(r'b_[A-Za-z0-9_-]{32}',batch_id)
                or type(platforms) is not list or not 1<=len(platforms)<=len(PLATFORMS)
                or any(type(p) is not str or p not in PLATFORMS for p in platforms)
                or len(set(platforms))!=len(platforms)):
            raise MatchError()
        platforms=tuple(platforms)
        with self._lock:
            self._check()
            if payload.get('match_id'):
                receipt=self._get(payload['match_id'])
                if receipt.batch_id!=batch_id or receipt.platforms!=platforms: raise MatchError('binding_changed','续接目标或平台已变化，请重新匹配')
            else:
                if 'match_id' in payload and payload['match_id'] not in ('',None): raise MatchError()
                records=self.catalog.batch_records(batch_id,is_cancelled=is_cancelled)
                if type(records) is not tuple:
                    raise MatchError('invalid_source','完整歌曲批次字段无效，未发起匹配')
                if not records or len(records)>5000: raise MatchError('limited','歌曲选择数量超过匹配预算')
                estimated=_source_size(records)
                if (len(self._receipts)>=MAX_MATCHES or estimated>MAX_MEMORY_BYTES
                        or sum(r.size for r in self._receipts.values())+estimated>MAX_MEMORY_BYTES):
                    raise MatchError('limited','歌曲匹配缓存已满，请稍后重试或减少选择')
                receipt=_Receipt('m_'+secrets.token_urlsafe(24),batch_id,platforms,records,self.clock(),estimated)
                self._receipts[receipt.id]=receipt
            if not receipt.lock.acquire(blocking=False): raise MatchError('busy','此批歌曲正在匹配，请等待本轮结束')
        def stopped():
            return self._closed.is_set() or bool(is_cancelled and is_cancelled())
        budget=Budget(stopped)
        try:
            if receipt.exhausted: return self.result({'match_id':receipt.id})
            steps=0
            while receipt.next_index<len(receipt.records)*len(platforms) and steps<MAX_PAIRS_PER_RUN:
                budget.check()
                row_index,platform_index=divmod(receipt.next_index,len(platforms))
                row=receipt.records[row_index]
                platform=platforms[platform_index]
                outcome=_platform(row,platform,self.provider,budget)
                budget.check()
                with self._lock:
                    self._check()
                    if receipt.id not in self._receipts: raise MatchError('closed','歌曲匹配服务已关闭')
                    try:
                        additional=_size(outcome)
                    except (TypeError,ValueError,UnicodeError):
                        outcome={'status':'unavailable','source':'','metadata_complete':False,
                            'search_complete':False,'link_state':'parse_changed',
                            'message':'平台元数据不能安全编码，本项结果未采用','items':[]}
                        additional=_size(outcome)
                    if sum(r.size for r in self._receipts.values())+additional>MAX_MEMORY_BYTES:
                        receipt.exhausted=True
                        receipt.status='limited'
                        receipt.message='匹配结果已达到内存预算，已完成结果保留；请减少选择后重试'
                        break
                    entry=receipt.rows.setdefault(row_index,{'id':row.id,'row_no':row.row_no,
                        'title':row.title,'singer':row.singer,'album':row.album,'platforms':{}})
                    entry['platforms'][platform]=outcome
                    receipt.size+=additional
                    receipt.next_index+=1
                steps+=1
            with self._lock:
                if not receipt.exhausted:
                    receipt.status='completed' if receipt.next_index==len(receipt.records)*len(platforms) else 'partial'
                    receipt.message=('已完成所选歌曲的受限元数据匹配；平台能力及单项结果详见回执'
                                     if receipt.status=='completed' else '本轮处理已完成，可继续剩余歌曲')
                return self._public(receipt)
        except MetadataCancelled:
            with self._lock:
                receipt.status='cancelled'
                receipt.message=('歌曲匹配服务已关闭，本轮停止' if self._closed.is_set()
                                 else '匹配已取消，已完成结果保留，可继续剩余歌曲')
                return self._public(receipt)
        except MetadataHTTPError as error:
            if error.code!='limited': raise
            with self._lock:
                receipt.status='partial'; receipt.message=str(error)
                return self._public(receipt)
        finally:
            receipt.lock.release()

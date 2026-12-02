"""L4 bounded online entity pages using only already-present HTTPS contracts.

Structured QQ/NetEase single responses require an explicit matching total.
NetEase playlist metadata is paged over a fixed trackIds manifest. Native 5sing
artist SSR lists have actual page/total contracts; their consistency is labelled
page_totals_only, never an atomic remote snapshot. HTTP-only entity interfaces,
artist hot-song/search substitutes and shared-library 5sing albums are refused.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import html
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from .complete_transport import Client, MetadataHTTPError, decode_json
from .complete_metadata import (PLATFORMS, MetadataSong, MetadataError, _dict,
                                _id, _list, _netease, _qq, _text)

MAX_ENTITY_ROWS=10000
KINDS=('playlist','album','artist')
_MODES=('yc','fc','bz')
_RESERVED={'index','default','music','song','yc','fc','bz','dj','zj','search','user','users','m',
           'my','album','topic','index.html','gd','singer','list','static','fans','friend','api'}


class EntityError(ValueError):
    def __init__(self, code='parse_changed', message='线上实体响应无法核实完整性'):
        self.code=code
        super().__init__(message)


@dataclass(frozen=True,slots=True)
class EntityTarget:
    platform: str
    kind: str
    identity: str


@dataclass(frozen=True,slots=True)
class EntityState:
    target: EntityTarget
    name: str=''
    total: int|None=None
    ids: tuple[str,...]=()
    offset: int=0
    members_complete: bool=False
    revision: str=''
    owner: str=''
    mode_index: int=0
    page: int=1
    mode_offset: int=0
    mode_totals: tuple[tuple[str,int],...]=()


@dataclass(frozen=True,slots=True)
class EntityPage:
    target: EntityTarget
    name: str
    items: tuple[MetadataSong,...]=()
    expected_total: int|None=None
    next_state: EntityState|None=None
    complete: bool=False
    status: str='incomplete'
    message: str=''
    snapshot_kind: str='single_response'
    membership_revision: str=''


def _count(value, *, optional=False):
    if value is None and optional: return None
    if type(value) is str and re.fullmatch(r'[0-9]{1,8}',value): value=int(value)
    if type(value) is not int or not 0<=value<=10000000: raise EntityError()
    return value


def parse_target(platform, kind, value):
    if (type(platform) is not str or platform not in PLATFORMS or type(kind) is not str or kind not in KINDS
            or type(value) is not str or not value or len(value)>2048
            or any(ord(c)<=32 or ord(c)>=127 for c in value) or '\\' in value):
        raise EntityError('invalid_input','请输入受支持平台的实体 ID 或确切页面链接')
    identity=value
    try:
        if '://' in value:
            p=urlsplit(value)
            hosts={'qq':{'y.qq.com'},'netease':{'music.163.com'},'kugou':{'www.kugou.com','m.kugou.com'},
                   'kuwo':{'www.kuwo.cn','kuwo.cn'},'5sing':{'5sing.kugou.com'}}
            if (p.scheme not in ('http','https') or p.port not in (None,80 if p.scheme=='http' else 443)
                    or p.hostname not in hosts[platform] or p.username is not None or p.password is not None): raise ValueError
            path,query=p.path,p.query
            if platform=='netease' and p.fragment:
                if path not in ('','/') or query or not p.fragment.startswith('/'+kind+'?'): raise ValueError
                sub=urlsplit(p.fragment); path,query=sub.path,sub.query
            elif p.fragment: raise ValueError
            pairs=parse_qsl(query,keep_blank_values=True,strict_parsing=True,max_num_fields=16) if query else []
            if len({k for k,_ in pairs})!=len(pairs): raise ValueError
            q=dict(pairs)
            patterns={
                'qq':{'playlist':r'/n/ryqq/playlist/([1-9][0-9]{0,19})/?','album':r'/n/ryqq/albumDetail/([A-Za-z0-9]{8,64})/?','artist':r'/n/ryqq/singer/([A-Za-z0-9]{8,64})/?'},
                'netease':{kind:rf'/{kind}/([1-9][0-9]{{0,19}})/?'},
                'kuwo':{'playlist':r'/playlist_detail/([1-9][0-9]{0,19})/?','album':r'/album_detail/([1-9][0-9]{0,19})/?','artist':r'/singer_detail/([1-9][0-9]{0,19})/?'},
                'kugou':{'playlist':r'/yy/special/single/([1-9][0-9]{0,19})(?:\.html)?/?','album':r'/album/([1-9][0-9]{0,19})(?:\.html)?/?','artist':r'/singer/(?:info/|home/)?([A-Za-z0-9]{1,40})(?:\.html)?/?'},
                '5sing':{'playlist':r'/([1-9][0-9]{0,19}/dj/[a-fA-F0-9]{1,64})\.html','album':r'/([1-9][0-9]{0,19}/zj/[a-fA-F0-9]{1,64})\.html','artist':r'/([A-Za-z0-9_-]{3,40})(?:/default\.html|/)?'}}
            m=re.fullmatch(patterns[platform][kind],path)
            if m: identity=m.group(1)
            elif platform=='netease' and path=='/'+kind: identity=q.get('id','')
            else: raise ValueError
            if platform=='netease' and 'id' in q and identity!=q['id']: raise ValueError
        if platform=='qq': pattern=r'[A-Za-z0-9]{8,64}' if kind!='playlist' else r'[1-9][0-9]{0,19}'
        elif platform=='5sing':
            pattern=r'[A-Za-z0-9_-]{3,40}' if kind=='artist' else rf'[1-9][0-9]{{0,19}}/{"dj" if kind=="playlist" else "zj"}/[a-fA-F0-9]{{1,64}}'
        elif platform=='kugou' and kind=='artist': pattern=r'[A-Za-z0-9]{1,40}'
        else: pattern=r'[1-9][0-9]{0,19}'
        if not re.fullmatch(pattern,identity) or (platform=='5sing' and kind=='artist' and identity.lower() in _RESERVED): raise ValueError
        return EntityTarget(platform,kind,identity)
    except Exception:
        raise EntityError('invalid_input','实体链接的主机、类型或标识不匹配') from None


class EntityClient(Client):
    """Reuse fixed transport after validating this adapter's exact new routes."""
    def request(self, method, url, *, budget, params=None, data=None):
        budget.check()
        params={} if params is None else params
        data={} if data is None else data
        try:
            if type(url) is not str or type(params) is not dict or type(data) is not dict: raise ValueError
            p=urlsplit(url)
            if (p.scheme!='https' or p.port not in (None,443) or p.username is not None or p.password is not None
                    or p.query or p.fragment or any(ord(c)<=32 or ord(c)>=127 for c in url) or '\\' in url): raise ValueError
            host,path=p.hostname,p.path
            valid=False; kind='json'
            if method=='GET' and host=='c.y.qq.com' and not data:
                if path=='/v8/fcg-bin/fcg_v8_album_detail_cp.fcg':
                    valid=(set(params)=={'albummid','format'} and type(params['albummid']) is str
                           and re.fullmatch(r'[A-Za-z0-9]{8,64}',params['albummid']) and params['format']=='json')
                elif path=='/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg':
                    fixed={'type':1,'json':1,'utf8':1,'onlysong':0,'format':'json','g_tk':5381,'loginUin':0,'hostUin':0,
                           'inCharset':'utf8','outCharset':'utf-8','notice':0,'platform':'yqq','needNewCode':0}
                    valid=(set(params)==set(fixed)|{'disstid'} and type(params['disstid']) is str
                           and re.fullmatch(r'[1-9][0-9]{0,19}',params['disstid'])
                           and all(type(params[k]) is type(v) and params[k]==v for k,v in fixed.items()))
            elif host=='music.163.com':
                if method=='POST' and path=='/api/v6/playlist/detail' and not params:
                    valid=set(data)=={'id'} and type(data['id']) is str and re.fullmatch(r'[1-9][0-9]{0,19}',data['id'])
                elif method=='GET' and not params and not data and re.fullmatch(r'/api/v1/album/[1-9][0-9]{0,19}',path): valid=True
                elif method=='GET' and path=='/api/song/detail' and not data and set(params)=={'ids'} and type(params['ids']) is str:
                    valid=bool(re.fullmatch(r'\[[1-9][0-9]{0,19}(?:,[1-9][0-9]{0,19}){0,99}\]',params['ids']))
            elif host=='5sing.kugou.com' and method=='GET' and not params and not data:
                valid=bool(re.fullmatch(r'/(?:[A-Za-z0-9_-]{3,40}/(?:default\.html|(?:yc|fc|bz)/[1-9][0-9]{0,2}\.html)|[1-9][0-9]{0,19}/dj/[a-fA-F0-9]{1,64}\.html)',path))
                kind='html'
            if not valid: raise ValueError
            path+=('?'+urlencode(params)) if params else ''
            body=urlencode(data).encode('ascii') if data else b''
            if len(path)>8192 or len(body)>8192: raise ValueError
        except Exception:
            raise EntityError('invalid_target','实体请求不在受控 HTTPS 路由范围') from None
        budget.charge(request=True)
        return self._exchange(method,host,path,body,kind,budget)


class EntityProvider:
    def __init__(self, *, client=None):
        self.client=client if client is not None else EntityClient()

    def _json(self,method,url,budget,**kwargs):
        return decode_json(self.client.request(method,url,budget=budget,**kwargs),budget.check)

    def _html(self,path,budget):
        raw=self.client.request('GET','https://5sing.kugou.com/'+path,budget=budget)
        try: return raw.decode('utf-8-sig')
        except UnicodeError: raise EntityError('parse_changed','实体页面编码无法核实') from None

    def begin(self,target,*,budget):
        budget.check()
        if type(target) is not EntityTarget or parse_target(target.platform,target.kind,target.identity)!=target: raise EntityError('invalid_input')
        p,k=target.platform,target.kind
        if p in ('kugou','kuwo'):
            return EntityPage(target,'',status='unsupported',message='现有实体分页契约仅有 HTTP；未猜测 HTTPS 或发起请求')
        if k=='artist' and p in ('qq','netease'):
            return EntityPage(target,'',status='unsupported',message='现有接口仅为同名搜索或热门歌曲，不能作为歌手完整曲库')
        if p=='5sing' and k=='album':
            return EntityPage(target,'',status='unsupported',message='没有已核实的原生公开专辑曲目契约；未使用酷狗共享专辑替代')
        try:
            if p=='qq': return self._qq_entity(target,budget)
            if p=='netease' and k=='album': return self._netease_album(target,budget)
            if p=='netease':
                data=self._json('POST','https://music.163.com/api/v6/playlist/detail',budget,data={'id':target.identity})
                if type(data.get('code')) is not int or data['code']!=200: raise EntityError('unavailable','平台暂未提供歌单')
                info=_dict(data.get('playlist'))
                if _id(info.get('id'),'netease')!=target.identity: raise EntityError('changed','平台返回的歌单标识不一致')
                total=_count(info.get('trackCount'))
                if type(info.get('trackIds')) is list and len(info['trackIds'])>MAX_ENTITY_ROWS:
                    raise EntityError('source_limited','歌单成员清单超过累计行数预算')
                manifest=_list(info.get('trackIds'),MAX_ENTITY_ROWS)
                ids=tuple(_id(_dict(row).get('id'),'netease') for row in manifest)
                if len(ids)>total: raise EntityError('changed','歌单成员数量与声明总数冲突')
                state=EntityState(target,_text(info.get('name'),required=True),total,ids,
                    members_complete=len(ids)==total,revision=hashlib.sha256(encoded(ids)).hexdigest())
                return self._netease_tracks(state,budget)
            if k=='playlist': return self._fivesing_playlist(target,budget)
            body=self._html(target.identity+'/default.html',budget)
            owner=re.search(r'OwnerUserID\s*=\s*([1-9][0-9]{0,19})(?![0-9])',body)
            nick=re.search(r"OwnerNickName\s*=\s*'([^']{1,1000})'",body)
            if not owner or not nick: raise EntityError()
            if target.identity.isdigit() and owner.group(1)!=target.identity: raise EntityError('changed','空间账号标识不一致')
            state=EntityState(target,name=_text(nick.group(1),required=True),owner=owner.group(1))
            return self._fivesing_page(state,budget)
        except MetadataError as error:
            raise EntityError(error.code,str(error)) from None

    def fetch(self,state,*,budget):
        budget.check()
        if type(state) is not EntityState: raise EntityError('invalid_input')
        if state.target.platform=='netease' and state.target.kind=='playlist':
            return self._netease_tracks(state,budget)
        if state.target.platform=='5sing' and state.target.kind=='artist':
            return self._fivesing_page(state,budget)
        raise EntityError('unsupported','实体没有已核实的续页契约')

    def _qq_entity(self,target,budget):
        if target.kind=='album':
            data=self._json('GET','https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_detail_cp.fcg',budget,
                            params={'albummid':target.identity,'format':'json'})
            if type(data.get('code')) is not int or data['code']!=0: raise EntityError('unavailable','平台暂未提供专辑')
            wrapper=_dict(data.get('data')); info=_dict(wrapper.get('getAlbumInfo') or wrapper)
            identity=info.get('Falbum_mid') or info.get('mid')
            if identity is not None and identity!=target.identity: raise EntityError('changed','专辑标识不一致')
            name=_text(info.get('Falbum_name') or info.get('name'),required=True)
            total=_count(info.get('Fsongcount'),optional=True)
            raw=wrapper.get('getSongInfo',wrapper.get('list',wrapper.get('songlist')))
            rows=tuple(_qq({**_dict(r),'albumname':name}) for r in _list(raw,MAX_ENTITY_ROWS))
        else:
            params={'type':1,'json':1,'utf8':1,'onlysong':0,'disstid':target.identity,'format':'json','g_tk':5381,
                    'loginUin':0,'hostUin':0,'inCharset':'utf8','outCharset':'utf-8','notice':0,'platform':'yqq','needNewCode':0}
            data=self._json('GET','https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg',budget,params=params)
            if 'code' in data and (type(data['code']) is not int or data['code']!=0): raise EntityError('unavailable','平台暂未提供歌单')
            groups=_list(data.get('cdlist'),1)
            if len(groups)!=1: raise EntityError()
            info=_dict(groups[0])
            if _id(info.get('dissid'),'netease')!=target.identity: raise EntityError('changed','歌单标识不一致')
            name=_text(info.get('dissname'),required=True)
            total=_count(info.get('total_song_num'),optional=True)
            rows=tuple(_qq(r) for r in _list(info.get('songlist'),MAX_ENTITY_ROWS))
        complete=total is not None and len(rows)==total
        if total is not None and len(rows)>total: raise EntityError('changed','实体返回曲目超过声明总数')
        return EntityPage(target,name,rows,total,complete=complete,status='complete' if complete else 'incomplete',
                          message='单响应曲目数已核对声明总数' if complete else '单响应缺少完整总数或存在截断，没有已核实的续页参数')

    def _netease_album(self,target,budget):
        data=self._json('GET','https://music.163.com/api/v1/album/'+target.identity,budget)
        if type(data.get('code')) is not int or data['code']!=200: raise EntityError('unavailable','平台暂未提供专辑')
        info=_dict(data.get('album'))
        if _id(info.get('id'),'netease')!=target.identity: raise EntityError('changed','专辑标识不一致')
        name=_text(info.get('name'),required=True)
        total=_count(info.get('size'),optional=True)
        rows=tuple(_netease(r) for r in _list(data.get('songs'),MAX_ENTITY_ROWS))
        if total is not None and len(rows)>total: raise EntityError('changed','专辑曲目超过声明总数')
        complete=total is not None and total==len(rows)
        return EntityPage(target,name,rows,total,complete=complete,status='complete' if complete else 'incomplete',
                          message='单响应曲目数已核对声明总数' if complete else '专辑响应缺少完整总数或存在截断，未视作完整专辑')

    def _netease_tracks(self,state,budget):
        ids=state.ids[state.offset:state.offset+100]
        rows=()
        if ids:
            data=self._json('GET','https://music.163.com/api/song/detail',budget,params={'ids':'['+','.join(ids)+']'})
            if type(data.get('code')) is not int or data['code']!=200: raise EntityError('unavailable','平台未返回本批歌曲资料')
            songs=tuple(_netease(r) for r in _list(data.get('songs'),100))
            mapped={r.id:r for r in songs}
            if len(mapped)!=len(songs) or set(mapped)!=set(ids):
                raise EntityError('unavailable','本批歌曲资料缺失、重复或标识不符；未推进游标，可重试')
            rows=tuple(mapped[i] for i in ids)
        offset=state.offset+len(ids)
        next_state=replace(state,offset=offset) if offset<len(state.ids) else None
        complete=next_state is None and state.members_complete
        return EntityPage(state.target,state.name,rows,state.total,next_state,complete,
            'complete' if complete else 'partial' if next_state else 'incomplete',
            '按首次固定成员清单取资料；不保证远端当前时刻仍未改变' if state.members_complete
            else '平台成员清单少于声明总数，仅保存已提供成员，未视作完整歌单',
            'fixed_membership',state.revision)

    def _fivesing_page(self,state,budget):
        mode=_MODES[state.mode_index]
        body=self._html(f'{state.target.identity}/{mode}/{state.page}.html',budget)
        owner=re.search(r'OwnerUserID\s*=\s*([1-9][0-9]{0,19})(?![0-9])',body)
        if owner and owner.group(1)!=state.owner: raise EntityError('changed','空间分页所属账号变化')
        counts=re.findall(r'song_tit_total[^>]*>\(([0-9]{1,8})首\)',body)
        if len(counts)!=1: raise EntityError('parse_changed','空间页缺少唯一的曲目总数，未按空页处理')
        total=_count(counts[0]); totals=dict(state.mode_totals)
        if mode in totals and totals[mode]!=total: raise EntityError('changed','空间分页总数发生变化，请重新抓取')
        totals[mode]=total
        if sum(totals.values())>MAX_ENTITY_ROWS: raise EntityError('source_limited','空间声明曲目数超过累计预算')
        entries=re.findall(r'<strong class="lt list_name"><a[^>]*href="(?:https?://5sing\.kugou\.com)?/?((?:yc|fc|bz)/[1-9][0-9]{0,19})\.html"[^>]*title="([^"]{1,2000})"',body)
        if len(entries)!=min(10,max(0,total-state.mode_offset)) or state.mode_offset>total:
            raise EntityError('parse_changed','空间页条目数与页号、总数不符，未推进游标')
        songs=[]
        for identity,title in entries:
            if not identity.startswith(mode+'/'): raise EntityError('changed','空间分页混入其它作品类别')
            clean=_text(title,required=True,limit=2000)
            prefix=state.name+' - '
            if clean.startswith(prefix): clean=clean[len(prefix):].strip()
            songs.append(MetadataSong('5sing',identity,_text(clean,required=True,limit=500),state.name,
                         url=f'https://5sing.kugou.com/{identity}.html',mode={'yc':'原唱','fc':'翻唱','bz':'伴奏'}[mode]))
        offset=state.mode_offset+len(songs)
        if offset<total:
            if state.page>=999: raise EntityError('source_limited','空间分页超过页数预算')
            next_state=replace(state,page=state.page+1,mode_offset=offset,mode_totals=tuple(totals.items()))
        elif state.mode_index<2:
            next_state=replace(state,mode_index=state.mode_index+1,page=1,mode_offset=0,mode_totals=tuple(totals.items()))
        else: next_state=None
        expected=sum(totals.values()) if len(totals)==3 else None
        return EntityPage(state.target,state.name,tuple(songs),expected,next_state,next_state is None,
                          'complete' if next_state is None else 'partial',
                          '已按原唱、翻唱、伴奏分页核对声明总数；平台未提供原子快照版本',
                          'page_totals_only',hashlib.sha256(encoded((state.owner,sorted(totals.items())))).hexdigest())

    def _fivesing_playlist(self,target,budget):
        body=self._html(target.identity+'.html',budget)
        title=re.findall(r'<title>([^<]{1,2000})</title>',body,re.I)
        if len(title)!=1: raise EntityError()
        name=_text(html.unescape(title[0]).split(' - ',1)[0],required=True,limit=500)
        counts={int(x) for x in re.findall(r'([0-9]{1,8})\s*首',body)}
        total=_count(next(iter(counts))) if len(counts)==1 else None
        entries=re.findall(r'href="(?:https?://5sing\.kugou\.com)?/?((?:yc|fc|bz)/[1-9][0-9]{0,19})\.html"[^>]*>\s*([^<]{1,500}?)\s*</a>',body)
        if len(entries)>MAX_ENTITY_ROWS: raise EntityError('source_limited','歌单页面曲目超过累计预算')
        seen=set(); songs=[]
        for identity,title in entries:
            if identity in seen: continue
            seen.add(identity)
            songs.append(MetadataSong('5sing',identity,_text(title,required=True,limit=500),'',
                         url=f'https://5sing.kugou.com/{identity}.html'))
        return EntityPage(target,name,tuple(songs),total,status='incomplete',
                          message='仅有单页 HTML，未核实列表边界与续页契约，不能视作完整歌单')


def encoded(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')

"""L4 metadata-only adapters for the complete-song catalogue matcher.

Routes and field contracts come from the existing five scrapers, not invented
HTTPS substitutions. HTTP-only Kugou metadata, Kuwo detail and 5sing shared-hash
search/detail stay explicitly unsupported. No scraper full-detail/play/lyrics,
authentication manager, download or account API is invoked.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import html
import re
from urllib.parse import parse_qsl, urlsplit

from .complete_transport import Client, MetadataHTTPError, decode_json

PLATFORMS = ('qq','netease','kugou','kuwo','5sing')


class MetadataError(ValueError):
    def __init__(self, code='parse_changed', message='平台歌曲元数据结构无法核实'):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class MetadataSong:
    platform: str
    id: str
    title: str
    singer: str
    album: str = ''
    duration: int = 0
    url: str = ''
    mode: str = ''

    def public(self):
        return asdict(self)


def _id(value, platform):
    if type(value) is int and not isinstance(value,bool): value = str(value)
    pattern = r'[A-Za-z0-9]{8,64}' if platform=='qq' else (
        r'(?:yc|fc|bz)/[1-9][0-9]{0,19}' if platform=='5sing' else r'[1-9][0-9]{0,19}')
    if type(value) is not str or not re.fullmatch(pattern,value): raise MetadataError()
    return value


def link_id(platform, value):
    """Extract an identity from a known saved webpage, never fetch that URL.

    Share tracking values are discarded; duplicate identity fields and unknown
    hosts/routes cannot be treated as platform evidence. Native 5sing identity
    remains distinct from the Kugou shared-library hash namespace.
    """
    if platform not in PLATFORMS or type(value) is not str or not value or len(value)>4096:
        raise MetadataError('invalid_link','已存歌曲链接无法核实，将尝试受控搜索')
    try:
        if '\\' in value or any(ord(c)<=32 or ord(c)>=127 for c in value): raise ValueError
        p = urlsplit(value)
        if p.scheme not in ('http','https') or p.port not in (None,80 if p.scheme=='http' else 443): raise ValueError
        if p.username is not None or p.password is not None: raise ValueError
        hosts = {'qq':{'y.qq.com'},'netease':{'music.163.com'},
                 'kuwo':{'www.kuwo.cn','kuwo.cn'},'kugou':{'www.kugou.com','m.kugou.com'},
                 '5sing':{'5sing.kugou.com'}}
        if p.hostname not in hosts[platform]: raise ValueError
        path, query = p.path, p.query
        if platform=='netease' and p.fragment:
            if path not in ('','/') or query or not p.fragment.startswith('/song?'): raise ValueError
            sub = urlsplit(p.fragment)
            path, query = sub.path, sub.query
        elif p.fragment: raise ValueError
        pairs = parse_qsl(query,keep_blank_values=True,max_num_fields=16,strict_parsing=True) if query else []
        if len({k for k,_ in pairs})!=len(pairs): raise ValueError
        q = dict(pairs)
        result = ''
        if platform=='qq':
            m = re.fullmatch(r'/(?:n/ryqq/songDetail|n/yqq/song|song)/([A-Za-z0-9]{8,64})(?:\.html)?/?',path)
            result = m.group(1) if m else q.get('songmid','') if path in ('/','/n/yqq/song.html') else ''
            if 'songmid' in q and result!=q['songmid']: raise ValueError
        elif platform=='netease':
            m = re.fullmatch(r'/song/([1-9][0-9]{0,19})/?',path)
            result = m.group(1) if m else q.get('id','') if path=='/song' else ''
            if 'id' in q and result!=q['id']: raise ValueError
        elif platform=='kuwo':
            m = re.fullmatch(r'/(?:play_detail|yinyue)/([1-9][0-9]{0,19})/?',path)
            result = m.group(1) if m else ''
        elif platform=='5sing':
            m = re.fullmatch(r'/(?:m/)?((?:yc|fc|bz)/[1-9][0-9]{0,19})(?:\.html)?/?',path)
            result = m.group(1) if m else ''
        elif platform=='kugou':
            # Metadata transport is unsupported even for a recognizable hash.
            raise MetadataError('unsupported','酷狗现有元数据接口仅有 HTTP，暂不发起请求')
        return _id(result,platform)
    except MetadataError as error:
        if error.code=='unsupported': raise
        raise MetadataError('invalid_link','已存歌曲链接无法核实，将尝试受控搜索') from None
    except Exception:
        raise MetadataError('invalid_link','已存歌曲链接无法核实，将尝试受控搜索') from None


def _text(value, *, required=False, limit=1000):
    if value is None and not required: return ''
    if type(value) is not str or len(value)>limit: raise MetadataError()
    value = html.unescape(value).strip()
    if any(ord(c)<32 or ord(c)==127 or 0xD800<=ord(c)<=0xDFFF for c in value) or (required and not value): raise MetadataError()
    return value


def _seconds(value, *, milliseconds=False):
    if value is None or value=='': return 0
    if type(value) is str and re.fullmatch(r'[0-9]{1,9}',value): value=int(value)
    if type(value) not in (int,float) or not 0<=value<=(86400000 if milliseconds else 86400):
        raise MetadataError()
    return int(value/1000 if milliseconds else value)


def _dict(value):
    if type(value) is not dict: raise MetadataError()
    return value


def _list(value, maximum=20):
    if type(value) is not list or len(value)>maximum: raise MetadataError()
    return value


def _singers(value):
    result = []
    for row in _list(value,30): result.append(_text(_dict(row).get('name'),required=True,limit=200))
    return '、'.join(result)


def _qq(row, *, detail=False):
    row = _dict(row)
    sid = _id(row.get('mid') or row.get('songmid'),'qq')
    album = _dict(row.get('album') or {}) if detail else {}
    return MetadataSong('qq',sid,_text(row.get('name') or row.get('songname'),required=True,limit=500),
        _singers(row.get('singer',[])),_text(album.get('name','') if detail else row.get('albumname','')),
        _seconds(row.get('interval',0)),f'https://y.qq.com/n/ryqq/songDetail/{sid}')


def _netease(row):
    row = _dict(row)
    sid = _id(row.get('id'),'netease')
    album = _dict(row.get('al') or row.get('album') or {})
    return MetadataSong('netease',sid,_text(row.get('name'),required=True,limit=500),
        _singers(row.get('ar') or row.get('artists') or []),_text(album.get('name','')),
        _seconds(row.get('dt',row.get('duration',0)),milliseconds=True),f'https://music.163.com/song?id={sid}')


def _kuwo(row):
    row = _dict(row)
    rid = row.get('MUSICRID')
    if type(rid) is not str or not rid.startswith('MUSIC_'): raise MetadataError()
    sid = _id(rid[6:],'kuwo')
    return MetadataSong('kuwo',sid,_text(row.get('SONGNAME') or row.get('NAME'),required=True,limit=500),
        _text(row.get('ARTIST') or row.get('SINGER') or ''),_text(row.get('ALBUM','')),
        _seconds(row.get('DURATION',0)))


class MetadataProvider:
    def __init__(self, *, client=None):
        self.client = client if client is not None else Client()

    def _json(self, method, url, budget, **kwargs):
        return decode_json(self.client.request(method,url,budget=budget,**kwargs),budget.check)

    def detail(self, platform, identity, *, budget):
        budget.check()
        if platform not in PLATFORMS: raise MetadataError('invalid_input','歌曲平台无效')
        if platform in ('kugou','kuwo'):
            raise MetadataError('unsupported','当前平台详情仅有 HTTP 契约，未发起请求')
        identity = _id(identity,platform)
        if platform=='qq':
            data=self._json('GET','https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg',budget,
                            params={'songmid':identity,'format':'json'})
            if type(data.get('code')) is not int or data['code']!=0: raise MetadataError('unavailable','平台暂未提供歌曲详情')
            row=data.get('data')
            if type(row) is list:
                if len(row)!=1: raise MetadataError()
                row=row[0]
            result=_qq(row,detail=True)
        elif platform=='netease':
            data=self._json('GET','https://music.163.com/api/song/detail',budget,params={'ids':f'[{identity}]'})
            if type(data.get('code')) is not int or data['code']!=200: raise MetadataError('unavailable','平台暂未提供歌曲详情')
            rows=_list(data.get('songs'),1)
            if not rows: return ()
            result=_netease(rows[0])
        else:
            raw=self.client.request('GET',f'https://5sing.kugou.com/{identity}.html',budget=budget)
            try: body=raw.decode('utf-8-sig')
            except UnicodeError: raise MetadataError() from None
            matches=re.findall(r'<title\s*>([^<]{1,2048})</title\s*>',body,re.I)
            if len(matches)!=1: raise MetadataError()
            parts=html.unescape(matches[0]).rsplit(' - ',2)
            if len(parts)!=3 or parts[2].strip()!='5sing音乐': raise MetadataError()
            result=MetadataSong('5sing',identity,_text(parts[0],required=True,limit=500),
                _text(parts[1],required=True),url=f'https://5sing.kugou.com/{identity}.html',
                mode={'yc':'原唱','fc':'翻唱','bz':'伴奏'}[identity.split('/')[0]])
        budget.check()
        if result.id!=identity: raise MetadataError('identity_mismatch','平台返回歌曲与已存链接标识不一致')
        return (result,)

    def search(self, platform, keyword, *, budget, limit=8):
        budget.check()
        if platform not in PLATFORMS or type(limit) is not int or not 1<=limit<=20:
            raise MetadataError('invalid_input','歌曲搜索参数无效')
        if platform in ('kugou','5sing'):
            raise MetadataError('unsupported','现有共享搜索仅有 HTTP 契约，未发起请求')
        if platform=='qq':
            data=self._json('GET','https://c.y.qq.com/soso/fcgi-bin/client_search_cp',budget,
                params={'w':keyword,'format':'json','p':1,'n':limit,'type':0})
            if 'code' in data and (type(data['code']) is not int or data['code']!=0):
                raise MetadataError('unavailable','平台暂未提供歌曲搜索')
            rows=_list(_dict(_dict(data.get('data')).get('song')).get('list'),limit)
            result=tuple(_qq(row) for row in rows)
        elif platform=='netease':
            data=self._json('POST','https://music.163.com/api/search/get',budget,
                data={'s':keyword,'type':1,'offset':0,'limit':limit})
            if type(data.get('code')) is not int or data['code']!=200: raise MetadataError('unavailable','平台暂未提供歌曲搜索')
            wrapper=_dict(data.get('result'))
            # Missing songs is only a proved empty search with explicit zero total.
            rows=wrapper.get('songs',[] if type(wrapper.get('songCount')) is int and wrapper['songCount']==0 else None)
            result=tuple(_netease(row) for row in _list(rows,limit))
        else:
            params={'vipver':1,'client':'kt','ft':'music','cluster':0,'strategy':2012,
                    'encoding':'utf8','rformat':'json','mobi':1,'issubtitle':1,'show_copyright_off':1,
                    'pn':0,'rn':limit,'all':keyword}
            data=self._json('GET','https://www.kuwo.cn/search/searchMusicBykeyWord',budget,params=params)
            result=tuple(_kuwo(row) for row in _list(data.get('abslist'),limit))
        budget.check()
        if len({s.id for s in result})!=len(result): raise MetadataError('parse_changed','平台搜索返回重复歌曲标识')
        return result

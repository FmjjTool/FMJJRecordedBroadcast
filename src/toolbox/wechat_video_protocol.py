"""L4: bounded video-account bridge parsing; no IO or account state.

Capability: desktop page/bridge metadata only, no timeline/search/authentication.
The callback supplies a playable media URL; signed URLs and decode seeds stay
in session memory. Paid/DRM media and image posts are not downloaded as video.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from itertools import islice
from urllib.parse import unquote, urlsplit

VIDEO_HOST = "channels.weixin.qq.com"
LITEAPP_HOST = "liteapp.weixin.qq.com"
MEDIA_HOSTS = ("finder.video.qq.com",)
MAX_PAYLOAD = 262144
MAX_ITEMS = 200
DIAGNOSTIC_STAGES = frozenset((
    'proxy_connections', 'video_connects', 'upstream_tls', 'client_tls',
    'http_requests', 'html_responses', 'html_injected', 'page_ready',
    'bridge_ready', 'bridge_invoke', 'media_callbacks', 'valid_media',
    'stale_callback', 'proxy_errors',
    'cache_scans', 'cache_candidates', 'cache_media', 'cache_errors',
))
BRIDGE_EVENTS = frozenset(('page_ready', 'bridge_ready', 'bridge_invoke'))


class VideoError(RuntimeError):
    """Only static, safe text may cross the presentation boundary."""


def media_url(value):
    if (not isinstance(value, str) or not value or len(value) > 16384
            or any(ord(c) < 33 or ord(c) > 126 for c in value)):
        raise VideoError("视频地址格式无效，请重新捕获")
    try:
        p = urlsplit(value)
        if (p.scheme != "https" or p.hostname not in MEDIA_HOSTS
                or p.port not in (None, 443) or p.username or p.password
                or p.fragment or not p.path.startswith("/")):
            raise ValueError
    except ValueError:
        raise VideoError("视频地址不属于支持的视频号媒体服务") from None
    return value


def _text(value, limit=160):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c for c in value[:4096] if c.isprintable()).split())[:limit]


def _number(value):
    if isinstance(value, bool):
        return 0
    try:
        result = float(value)
        return result if math.isfinite(result) and 0 <= result <= 10**12 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def media_identity(value, decode_key=''):
    """Session-only hash for matching refreshed signatures, never an object ID.

    A validated, unique encfilekey plus the decoding seed and media path must
    agree. Without those fields only an exact URL/seed match is safe. This
    helper does not authorize merging distinct known platform object IDs.
    """
    value = media_url(value)
    if (not isinstance(decode_key, str) or (decode_key and
            (not re.fullmatch(r'[0-9]{1,20}', decode_key) or int(decode_key) >= 2**64))):
        raise VideoError("视频解码信息无效，请重新捕获")
    parts = urlsplit(value)
    fields = parts.query.split('&')
    keys = [raw for field in fields[:101] for name, sep, raw in [field.partition('=')]
            if sep and name == 'encfilekey']
    identity = ['url', value, decode_key]
    if decode_key and len(fields) <= 100 and len(keys) == 1:
        try:
            key = unquote(keys[0], errors='strict')
        except (ValueError, UnicodeError):
            key = ''
        if key and len(key) <= 8192 and all(33 <= ord(c) <= 126 for c in key):
            identity = ['media', parts.hostname, parts.path, key, decode_key]
    return hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode('ascii')).hexdigest()


def _payload(value):
    if isinstance(value, (bytes, str)):
        if len(value) > MAX_PAYLOAD:
            return None
        try:
            return json.loads(value)
        except (ValueError, UnicodeError, RecursionError):
            return None
    return value


def _field(value, snake, camel=None, default=None):
    if snake in value:
        return value[snake]
    return value.get(camel, default) if camel else default


def extract_video_metadata(payload, *, source='network') -> list[dict]:
    """Project explicit platform media objects; never infer from page text.

    The original desktop transfer uses jsapi_resp.resp_json -> data.object ->
    object_desc.media. Camel-case forms are accepted at the same field boundary.
    Unknown fields, credentials, complete responses and DOM text are excluded.
    """
    if source not in ('bridge', 'page', 'network'):
        return []
    payload = _payload(payload)
    found, visited_objects, known_titles = {}, set(), set()
    pending = [(payload, 0)]
    visited = 0
    while pending and visited < 3000 and len(found) < MAX_ITEMS:
        item, depth = pending.pop()
        visited += 1
        if depth > 14:
            continue
        if isinstance(item, str):
            if len(item) <= MAX_PAYLOAD and item.lstrip().startswith(("{", "[")):
                parsed = _payload(item)
                if isinstance(parsed, (dict, list)):
                    pending.append((parsed, depth + 1))
            continue
        if not isinstance(item, (list, dict)) or id(item) in visited_objects:
            continue
        visited_objects.add(id(item))
        if isinstance(item, list):
            pending.extend((v, depth + 1) for v in item[:MAX_ITEMS])
            continue
        desc = _field(item, 'object_desc', 'objectDesc')
        if isinstance(desc, dict) and isinstance(desc.get('media'), list):
            contact = item.get('contact')
            contact = contact if isinstance(contact, dict) else {}
            author = _text(_field(contact, 'nickname', 'nickName')
                           or _field(item, 'nickname', 'nickName'))
            title = _text(desc.get('description'))
            status = ('complete' if title and author else 'partial' if title or author else 'missing')
            for index, media in enumerate(desc['media'][:30]):
                if not isinstance(media, dict):
                    continue
                if str(_field(desc, 'media_type', 'mediaType', '')) == '4':
                    continue
                value, token = media.get('url', ''), _field(media, 'url_token', 'urlToken', '')
                if isinstance(value, str):
                    value = value.strip()
                if isinstance(token, str) and token:
                    value = value + token if isinstance(value, str) else ''
                if isinstance(value, str) and value.startswith('http://finder.video.qq.com/'):
                    value = 'https://' + value[7:]
                try:
                    value = media_url(value)
                except VideoError:
                    continue
                if 'wxampicformat' in value or '/251/20304/' in value:
                    continue
                seed = _field(media, 'decode_key', 'decodeKey', '')
                if seed is None:
                    seed = ''
                elif isinstance(seed, (str, int)) and not isinstance(seed, bool):
                    seed = str(seed)
                else:
                    continue
                if seed and (not re.fullmatch(r'[0-9]{1,20}', seed) or int(seed) >= 2**64):
                    continue
                raw_id = _field(item, 'id', default=_field(item, 'object_id', 'objectId', ''))
                identifier = _text(str(raw_id) if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else '', 80)
                identity = ((identifier + ':' + str(index)) if identifier else
                            json.dumps([value, seed], separators=(',', ':')))
                key = hashlib.sha256(identity.encode()).hexdigest()[:20]
                # Known platform IDs remain stable, but separate encrypted
                # variants in one response must not erase each other's seed.
                # A platform object ID/index can occur in conflicting copies
                # within one callback. Never combine one media pair's URL
                # with another copy's title or author.
                variant = (key, seed, media_identity(value, seed))
                if title:
                    known_titles.add(variant)
                record = {'id': key, 'title': title or '视频号视频', 'author': author,
                          'url': value, 'decode_key': seed,
                          'size': int(_number(_field(media, 'file_size', 'fileSize', media.get('size', 0)))),
                          'duration': _number(_field(media, 'video_play_len', 'videoPlayLen', media.get('duration', 0))),
                          'metadata_source': source, 'metadata_status': status,
                          'object_key': key if identifier else ''}
                previous = found.get(variant)
                if previous is None:
                    found[variant] = record
                else:
                    for name in ('title', 'author', 'size', 'duration'):
                        if record[name] and (name != 'title' or title):
                            previous[name] = record[name]
                    previous['metadata_status'] = ('complete' if variant in known_titles and previous['author']
                                                   else 'partial' if variant in known_titles or previous['author']
                                                   else 'missing')
                if len(found) >= MAX_ITEMS:
                    break
        # Inspect bounded nested containers only; scalar fields are not forwarded.
        pending.extend((v, depth + 1) for k, v in islice(item.items(), 100)
                       if k not in ('object_desc', 'objectDesc', 'contact')
                       and isinstance(v, (dict, list, str)))
    return list(found.values())


def extract_videos(payload) -> list[dict]:
    """Parse only original transfer envelopes and our projected envelope."""
    payload = _payload(payload)
    command = payload.get('cmdName') if isinstance(payload, dict) else None
    if not isinstance(command, str) or len(command) > 128 or 'finderH5ExtTransfer' not in command:
        return []
    source = payload.get('metadata_source', 'bridge')
    return extract_video_metadata(payload, source=source)


def bridge_script(path: str, capability: str = '') -> bytes:
    """Bounded metadata observer; no DOM guesses or authentication forwarding.

    Observe the original transfer callbacks plus explicit page/JSON metadata.
    Each session restores its own wrappers and cancels clone readers at expiry.
    Native Promise, return, throw, callback receiver and removal semantics remain.
    """
    code = r"""(()=>{'use strict';
const endpoint=__ENDPOINT__,capability=__CAPABILITY__,key='__fmjjVideoObserverState';
if(!window.location||!window.location.host)return;
const pageHost=window.location.host,liteapp=pageHost==='liteapp.weixin.qq.com';
if(pageHost!=='channels.weixin.qq.com'&&!liteapp)return;
const previous=window[key];
if(previous&&previous.version===2&&!previous.stopped&&typeof previous.update==='function'){
previous.update(endpoint,capability);return}
if(previous&&typeof previous.cleanup==='function')previous.cleanup();
else if(previous&&previous.version===1){previous.deadline=0;previous.pending=[];
if(previous.timer!==null)clearInterval(previous.timer);try{if(previous.socket)previous.socket.close()}catch(_){}}
const state={version:2,endpoint,capability,stopped:false,deadline:0,timer:null,events:{},epoch:0,
socket:null,connected:false,pending:[],restorers:[],listeners:new Set(),readers:new Set(),
xhrs:new Set(),bridges:new WeakMap(),seen:new Map(),messages:0,networkReads:0,
work:{bridge:60000,page:30000,network:60000},lastPageScan:-1000,
liteApi:null,webpackRequire:null,harvesting:false,liteScan:0};
window[key]=state;
function releaseXhr(record){state.xhrs.delete(record);for(const name of ['load','error','abort','timeout']){
try{record.xhr.removeEventListener(name,record.done)}catch(_){}}}
function cleanup(){if(state.stopped)return;state.stopped=true;
if(state.timer!==null){clearInterval(state.timer);state.timer=null}
try{document.removeEventListener('WeixinJSBridgeReady',tick)}catch(_){}
try{window.removeEventListener('pagehide',cleanup)}catch(_){}
for(const record of state.listeners){try{record.off.call(record.receiver,record.name,record.wrapped);
record.on.call(record.receiver,record.name,record.callback)}catch(_){}}
state.listeners.clear();
for(let index=state.restorers.length-1;index>=0;index--){try{state.restorers[index]()}catch(_){}}
state.restorers=[];
for(const record of Array.from(state.xhrs))releaseXhr(record);
for(const reader of state.readers){try{Promise.resolve(reader.cancel()).catch(()=>{})}catch(_){}}
state.readers.clear();state.pending=[];state.connected=false;state.seen.clear();
const socket=state.socket;state.socket=null;try{if(socket)socket.close()}catch(_){}
try{if(window[key]===state)delete window[key]}catch(_){}
}
state.cleanup=cleanup;
function active(){if(state.stopped)return false;if(Date.now()>=state.deadline){cleanup();return false}return true}
function replace(object,name,original,wrapped){if(state.restorers.length>=64)return false;
try{Object.defineProperty(wrapped,'__fmjjObserver',{value:state});
Object.defineProperty(wrapped,'__fmjjOriginal',{value:original});object[name]=wrapped;
if(object[name]!==wrapped)return false;
state.restorers.push(()=>{if(object[name]===wrapped)object[name]=original});return true}catch(_){return false}}
function unwrapped(fn){while(fn&&fn.__fmjjObserver===state&&fn.__fmjjOriginal)fn=fn.__fmjjOriginal;return fn}
function post(data){try{if(!active())return false;const body=JSON.stringify(data);
if(body.length>=60000)return false;const socket=state.socket;if(!socket)return false;
if(state.connected&&socket.readyState===1){socket.send(body);return true}
if(socket.readyState<=1&&state.pending.length<8){state.pending.push(body);return true}
}catch(_){}return false}
function connect(){try{const socket=new WebSocket('wss://channels.weixin.qq.com'+state.endpoint);state.socket=socket;
socket.onmessage=function(event){if(!active()||state.socket!==socket||state.connected||event.data!==state.capability)return;
state.connected=true;const pending=state.pending;state.pending=[];
for(const body of pending){if(active()&&socket.readyState===1)socket.send(body)}};
socket.onclose=socket.onerror=function(){if(state.socket===socket)cleanup()};
}catch(_){cleanup()}}
function stage(event){if(!state.events[event]){state.events[event]=true;post({event})}}
function text(value,limit=160){if(typeof value!=='string')return '';
return Array.from(value.slice(0,4096)).map(c=>c.charCodeAt(0)<32||c.charCodeAt(0)===127?' ':c)
.join('').replace(/ +/g,' ').trim().slice(0,limit)}
function field(value,snake,camel,fallback){return Object.prototype.hasOwnProperty.call(value,snake)?value[snake]:
(camel&&Object.prototype.hasOwnProperty.call(value,camel)?value[camel]:fallback)}
function numeric(value){if(typeof value!=='number'&&typeof value!=='string')return 0;
const result=Number(value);return Number.isFinite(result)&&result>=0&&result<=1000000000000?result:0}
function seed(value){if(value===undefined||value===null||value==='')return '';
if(typeof value==='number'){if(!Number.isSafeInteger(value)||value<0)return null;value=String(value)}
if(typeof value!=='string'||value.length<1||value.length>20||!/^[0-9]+$/.test(value))return null;
if(value.length===20&&value>'18446744073709551615')return null;return value}
function allowedResponse(value){try{if(typeof value!=='string'||value.length>16384)return false;
const parsed=new URL(value);return parsed.protocol==='https:'&&parsed.hostname==='channels.weixin.qq.com'
&&(!parsed.port||parsed.port==='443')&&!parsed.username&&!parsed.password}catch(_){return false}}
function media(value,token){if(typeof value!=='string')return '';
value=value.trim();if(typeof token==='string'&&token)value+=token;
if(value.startsWith('http://finder.video.qq.com/'))value='https://'+value.slice(7);
if(!value||value.length>16384||Array.from(value).some(c=>c.charCodeAt(0)<33||c.charCodeAt(0)>126))return '';
try{const parsed=new URL(value);if(parsed.protocol!=='https:'||parsed.hostname!=='finder.video.qq.com'
||(parsed.port&&parsed.port!=='443')||parsed.username||parsed.password||parsed.hash||!parsed.pathname.startsWith('/'))return ''}
catch(_){return ''}return value.includes('wxampicformat')||value.includes('/251/20304/')?'':value}
function project(value){const desc=field(value,'object_desc','objectDesc');
if(!desc||typeof desc!=='object'||!Array.isArray(desc.media))return null;
const type=field(desc,'media_type','mediaType','');if(String(type)==='4')return null;
const contact=value.contact&&typeof value.contact==='object'?value.contact:{};
let identifier=field(value,'id',null,field(value,'object_id','objectId',''));
if(typeof identifier==='number')identifier=Number.isSafeInteger(identifier)?String(identifier):'';
const projected={id:text(identifier,80),nickname:text(field(contact,'nickname','nickName','')||field(value,'nickname','nickName','')),
object_desc:{description:text(desc.description),media_type:typeof type==='number'?numeric(type):text(type,16),media:[]}};
let cost=0,count=0;
for(const item of desc.media.slice(0,30)){
if(!item||typeof item!=='object'){projected.object_desc.media.push(null);continue}
const url=media(item.url,field(item,'url_token','urlToken','')),decode=seed(field(item,'decode_key','decodeKey',''));
if(!url||decode===null){projected.object_desc.media.push(null);continue}
const record={url,decode_key:decode,file_size:numeric(field(item,'file_size','fileSize',item.size)),
video_play_len:numeric(field(item,'video_play_len','videoPlayLen',item.duration))};
const length=JSON.stringify(record).length;if(cost+length>47000)break;
projected.object_desc.media.push(record);cost+=length;count++}
return count?projected:null}
function send(value,source){if(!active()||state.messages>=200||!(source in state.work)||state.work[source]<=0)return;
let nodes=0;const visited=new WeakSet();
function walk(v,depth){if(++nodes>1200||--state.work[source]<0||depth>12||!v||state.messages>=200)return;
if(typeof v==='string'){if(v.length<=262144){const first=v.trimStart()[0];if(first==='{'||first==='['){
try{walk(JSON.parse(v),depth+1)}catch(_){}}}return}
if(typeof v!=='object'||visited.has(v))return;visited.add(v);
if(Array.isArray(v)){for(const item of v.slice(0,200))walk(item,depth+1);return}
const object=project(v);if(object){const signature=source+JSON.stringify(object);
if(!state.seen.has(signature)&&post({cmdName:'finderH5ExtTransfer',metadata_source:source,objects:[object]})){
state.messages++;state.seen.set(signature,true);if(state.seen.size>128)state.seen.delete(state.seen.keys().next().value)}}
for(const name of Object.keys(v).slice(0,100)){if(name!=='object_desc'&&name!=='objectDesc'&&name!=='contact')walk(v[name],depth+1)}
}
try{walk(value,0)}catch(_){}
}
function observe(value,source,epoch=state.epoch){if(epoch!==state.epoch)return;send(value,source);
try{if(active()&&value&&typeof value.then==='function'){
Promise.resolve(value).then(result=>{if(epoch===state.epoch)send(result,source)},()=>{})}}catch(_){}}
function installBridge(){const bridge=window.WeixinJSBridge;if(!bridge||typeof bridge!=='object')return;
if(typeof bridge.invoke==='function'){
const original=bridge.invoke;if(original.__fmjjObserver!==state){function invoke(){
if(!active())return original.apply(this,arguments);
const args=Array.from(arguments),epoch=state.epoch,relevant=typeof args[0]==='string'&&args[0].length<=128&&args[0].includes('finderH5ExtTransfer');
if(relevant){stage('bridge_invoke');observe(args[1],'bridge',epoch);if(typeof args[2]==='function'){
const callback=args[2];args[2]=function(){observe(Array.from(arguments),'bridge',epoch);
const result=callback.apply(this,arguments);observe(result,'bridge',epoch);return result}}}
const result=original.apply(this,args);if(relevant)observe(result,'bridge',epoch);return result}
replace(bridge,'invoke',original,invoke)}stage('bridge_ready')}
let context=state.bridges.get(bridge);if(!context){context={callbacks:new WeakMap()};state.bridges.set(bridge,context)}
const remover=unwrapped(typeof bridge.off==='function'?bridge.off:bridge.removeListener);
if(typeof bridge.on==='function'&&typeof remover==='function'&&bridge.on.__fmjjObserver!==state){
const original=bridge.on;function on(){const args=Array.from(arguments),name=args[0],callback=args[1];
if(!active()||typeof name!=='string'||name.length>128||!/finder|channel|video/i.test(name)
||typeof callback!=='function'||state.listeners.size>=256)return original.apply(this,args);
let mapping=context.callbacks.get(callback);if(!mapping){mapping=new Map();context.callbacks.set(callback,mapping)}
let record=mapping.get(name);if(!record){record={name,callback,receiver:this,on:original,off:remover,context};
record.wrapped=function(){observe(Array.from(arguments),'bridge');const result=callback.apply(this,arguments);observe(result,'bridge');return result}}
args[1]=record.wrapped;const result=original.apply(this,args);mapping.set(name,record);state.listeners.add(record);return result}
replace(bridge,'on',original,on)}
for(const method of ['off','removeListener']){if(typeof bridge[method]!=='function'||bridge[method].__fmjjObserver===state)continue;
const original=bridge[method];function off(){const args=Array.from(arguments),name=args[0],callback=args[1];
const mapping=typeof callback==='function'?context.callbacks.get(callback):null,record=mapping&&mapping.get(name);
if(record)args[1]=record.wrapped;const result=original.apply(this,args);
for(const current of Array.from(state.listeners)){if(current.context===context&&current.name===name
&&(typeof callback!=='function'||current.callback===callback)){state.listeners.delete(current);const values=context.callbacks.get(current.callback);
if(values)values.delete(name)}}return result}replace(bridge,method,original,off)}
}
function installIlinkBridge(){const bridge=window.IlinkJSBridge;
if(!bridge||typeof bridge!=='object'||typeof bridge.invoke!=='function'||bridge.invoke.__fmjjObserver===state)return;
const original=bridge.invoke;function invoke(){
if(!active())return original.apply(this,arguments);
const args=Array.from(arguments),epoch=state.epoch,relevant=typeof args[0]==='string'&&args[0].length<=128&&args[0].includes('finderH5ExtTransfer');
if(relevant){stage('bridge_invoke');observe(args[1],'bridge',epoch);
if(typeof args[2]==='function'){const callback=args[2];args[2]=function(){observe(Array.from(arguments),'bridge',epoch);
const result=callback.apply(this,arguments);observe(result,'bridge',epoch);return result}}}
const result=original.apply(this,args);if(relevant)observe(result,'bridge',epoch);return result}
replace(bridge,'invoke',original,invoke);stage('bridge_ready')}
function liteappApi(){if(!liteapp)return null;if(state.liteApi)return state.liteApi;
const now=Date.now();if(now-state.liteScan<1000)return null;state.liteScan=now;
const chunks=window.webpackChunk,root=document.querySelector('#app');
if(!chunks||!root||!root.__vue_app__)return null;
if(!state.webpackRequire){try{chunks.push([['fmjj_liteapp_'+now],{},function(require){state.webpackRequire=require}])}catch(_){return null}}
if(!state.webpackRequire||!state.webpackRequire.m)return null;
let fallback=null;
for(const id of Object.keys(state.webpackRequire.m)){
try{const factory=state.webpackRequire.m[id],source=typeof factory==='function'?factory.toString():'';
if(!source.includes('async finderGetCommentDetail(')||source.includes('new class'))continue;
const exports=state.webpackRequire(id);
const found=Object.values(exports||{}).find(v=>v&&typeof v==='function'&&v.prototype&&v.prototype.finderGetCommentDetail);
if(!found)continue;
if(typeof found.prototype.finderGetFollowList==='function'&&typeof found.prototype.finderUserPage==='function'){
state.liteApi=found.prototype;return state.liteApi}
fallback=fallback||found.prototype}catch(_){}}
return fallback}
function installLiteApp(){const api=liteappApi();if(!api||api.__fmjjHooked)return;api.__fmjjHooked=true;
const names=['finderInit','finderGetCommentDetail','finderGetCommentList','finderPcFlow','finderGetRecommend',
'finderGetInteractionedFeedList','finderGetPlayHistory','finderGetFollowList','finderUserPage','finderGetFeedH5Url'];
for(const name of names){try{const desc=Object.getOwnPropertyDescriptor(api,name);
if(!desc||!desc.configurable||typeof desc.value!=='function'||desc.value.__fmjjObserver===state)continue;
const original=desc.value;async function wrapped(){const result=await Reflect.apply(original,this,arguments);
try{send(result,'bridge')}catch(_){}return result}
Object.defineProperty(wrapped,'__fmjjObserver',{value:state});Object.defineProperty(wrapped,'__fmjjOriginal',{value:original});
Object.defineProperty(api,name,Object.assign({},desc,{value:wrapped}))}catch(_){}}}
function installPinia(){if(!liteapp)return;const root=document.querySelector('#app'),app=root&&root.__vue_app__;
const props=app&&app.config&&app.config.globalProperties,pinia=props&&props.$pinia;
if(!pinia||!pinia._s)return;
for(const id of ['feed','home']){const store=pinia._s.get(id);
if(!store||store.__fmjjBound)continue;store.__fmjjBound=true;
const emit=function(){try{const feed=id==='feed'?store.feed:store.flowCurrentFeed;if(feed)send(feed,'page')}catch(_){}};
try{if(typeof store.$subscribe==='function')store.$subscribe(emit)}catch(_){}
try{if(typeof store.$onAction==='function')store.$onAction(function(ctx){ctx.after(emit)})}catch(_){}}}
function updateHarvest(button,text){if(button)button.textContent=text}
function mountHarvestButton(){if(!liteapp||!document.body)return null;
let button=document.getElementById('__fmjj_harvest__');
if(button)return button;button=document.createElement('button');button.id='__fmjj_harvest__';button.type='button';
button.textContent='采集关注';button.style.cssText='position:fixed;right:18px;bottom:18px;z-index:2147483647;padding:8px 14px;border-radius:16px;border:none;background:#07c160;color:#fff;font-size:13px;cursor:pointer;opacity:.92';
button.onclick=function(){void harvestFollows(button)};document.body.appendChild(button);return button}
async function harvestFollows(button){if(!liteapp||state.harvesting)return;
const api=liteappApi();if(!api||typeof api.finderGetFollowList!=='function'||typeof api.finderUserPage!=='function'){
updateHarvest(button,'接口未就绪');setTimeout(function(){updateHarvest(button,'采集关注')},2000);return}
state.harvesting=true;updateHarvest(button,'采集准备中…');
let calls=0,failures=0,circuit=false;const started=Date.now();
async function gate(){if(calls>=40)throw new Error('limit');
if(Date.now()-started<60000&&calls>=20)await new Promise(r=>setTimeout(r,1600));calls++}
async function call(fn,args){for(let attempt=0;attempt<3;attempt++){
try{await gate();const result=await fn.call(api,args);
if(result&&result.errCode===0)return result;failures+=1;if(failures>=3)circuit=true}
catch(_){failures+=1;if(failures>=3)circuit=true}
if(circuit)throw new Error('circuit');await new Promise(r=>setTimeout(r,1500+attempt*1500))}
throw new Error('retry')}
try{let lastBuffer='',authors=[],seen={};
for(let page=0;page<10;page++){const result=await call(api.finderGetFollowList,{lastBuffer:lastBuffer});
const data=result.data||{},list=data.contactList||[];
for(const contact of list){if(contact&&contact.username&&!seen[contact.username]){seen[contact.username]=1;authors.push(contact)}}
lastBuffer=data.lastBuffer||'';if(!data.continueFlag||!lastBuffer||!list.length)break;
updateHarvest(button,'已发现 '+authors.length+' 个关注');await new Promise(r=>setTimeout(r,1600))}
authors=authors.slice(0,12);let total=0;
for(const author of authors){if(circuit)break;updateHarvest(button,'采集 '+(author.nickname||author.username)+'…');let marker='';
for(let page=0;page<3;page++){const result=await call(api.finderUserPage,{username:author.username,finderUsername:author.username,lastBuffer:marker,needFansCount:0,objectId:'0'});
const data=result.data||{},feeds=data.object||[];
for(const feed of feeds){send(feed,'bridge');total+=1}
marker=data.lastBuffer||'';if(!marker||!feeds.length)break;await new Promise(r=>setTimeout(r,1600))}
await new Promise(r=>setTimeout(r,1200))}
updateHarvest(button,'完成 '+total+' 条');setTimeout(function(){updateHarvest(button,'再次采集')},3000)}
catch(_){updateHarvest(button,'已停止');setTimeout(function(){updateHarvest(button,'再次采集')},3000)}
finally{state.harvesting=false}}
async function inspectResponse(response,epoch){if(epoch!==state.epoch||!active()||state.networkReads>=80||state.readers.size>=16
||!response||!allowedResponse(response.url)||!response.headers||typeof response.headers.get!=='function')return;
let reader;try{const type=(response.headers.get('content-type')||'').split(';')[0].trim().toLowerCase();
if(type!=='application/json'&&type!=='text/json'&&!type.endsWith('+json'))return;
const header=response.headers.get('content-length');if(header&&(!/^[0-9]+$/.test(header)||Number(header)>262144))return;
state.networkReads++;const clone=response.clone();if(!clone.body||typeof clone.body.getReader!=='function')return;
reader=clone.body.getReader();state.readers.add(reader);
const decoder=new TextDecoder('utf-8',{fatal:true});let count=0,body='';
while(epoch===state.epoch&&active()){const chunk=await reader.read();if(epoch!==state.epoch||!active())return;if(chunk.done){body+=decoder.decode();send(body,'network');return}
if(!(chunk.value instanceof Uint8Array))return;count+=chunk.value.byteLength;if(count>262144)return;
body+=decoder.decode(chunk.value,{stream:true})}
}catch(_){}finally{if(reader){state.readers.delete(reader);try{await reader.cancel()}catch(_){}
try{reader.releaseLock()}catch(_){}}}}
function installNetwork(){if(typeof window.fetch==='function'&&window.fetch.__fmjjObserver!==state){
const original=window.fetch;function fetch(){const epoch=state.epoch,result=original.apply(this,arguments);
try{if(active())Promise.resolve(result).then(response=>{void inspectResponse(response,epoch)},()=>{})}catch(_){}return result}
replace(window,'fetch',original,fetch)}
const proto=window.XMLHttpRequest&&window.XMLHttpRequest.prototype;
if(!proto||typeof proto.send!=='function'||proto.send.__fmjjObserver===state)return;
const original=proto.send;function sendXhr(){let record;
if(active()&&state.xhrs.size<64&&typeof this.addEventListener==='function'){
const xhr=this,epoch=state.epoch;record={xhr,done:function(event){try{if(event.type==='load'&&epoch===state.epoch&&active()&&state.networkReads<80&&allowedResponse(xhr.responseURL)){
const responseType=xhr.responseType;if(responseType==='json'){state.networkReads++;send(xhr.response,'network')}
else if(responseType===''||responseType==='text'){const type=typeof xhr.getResponseHeader==='function'?(xhr.getResponseHeader('content-type')||'').split(';')[0].trim().toLowerCase():'';
if(type==='application/json'||type==='text/json'||type.endsWith('+json')){state.networkReads++;const body=xhr.responseText;if(typeof body==='string'&&body.length<=262144)send(body,'network')}}}
}catch(_){}finally{releaseXhr(record)}}};
try{for(const name of ['load','error','abort','timeout'])xhr.addEventListener(name,record.done);state.xhrs.add(record)}
catch(_){releaseXhr(record);record=null}}
try{return original.apply(this,arguments)}catch(error){if(record)releaseXhr(record);throw error}}
replace(proto,'send',original,sendXhr)}
function pageState(){if(Date.now()-state.lastPageScan<1000)return;state.lastPageScan=Date.now();
for(const name of ['__INITIAL_STATE__','__NEXT_DATA__','__NUXT__','__PRELOADED_STATE__']){
try{send(window[name],'page')}catch(_){}}
try{const element=document.getElementById('__NEXT_DATA__');if(element&&typeof element.textContent==='string'
&&element.textContent.length<=262144)send(element.textContent,'page')}catch(_){}}
function tick(){if(!active())return;
try{installBridge()}catch(_){}
try{installIlinkBridge()}catch(_){}
try{installLiteApp()}catch(_){}
try{installPinia()}catch(_){}
try{installNetwork()}catch(_){}
try{pageState()}catch(_){}
try{if(liteapp&&!state.harvesting)mountHarvestButton()}catch(_){}}
state.update=function(path,proof){if(state.stopped)return;state.epoch++;
for(const record of Array.from(state.xhrs))releaseXhr(record);
for(const reader of state.readers){try{Promise.resolve(reader.cancel()).catch(()=>{})}catch(_){}}
state.readers.clear();const old=state.socket;state.socket=null;
try{if(old)old.close()}catch(_){}state.endpoint=path;state.capability=proof;state.connected=false;state.pending=[];
state.deadline=Date.now()+120000;state.events={};state.messages=0;state.networkReads=0;state.seen.clear();
state.work={bridge:60000,page:30000,network:60000};state.lastPageScan=-1000;
connect();stage('page_ready');tick();if(!state.stopped&&state.timer===null)state.timer=setInterval(tick,250)};
try{document.addEventListener('WeixinJSBridgeReady',tick)}catch(_){}
try{window.addEventListener('pagehide',cleanup)}catch(_){}
state.update(endpoint,capability);
})();"""
    return code.replace("__ENDPOINT__", json.dumps(path)).replace("__CAPABILITY__", json.dumps(capability)).encode("utf-8")

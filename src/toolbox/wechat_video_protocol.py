"""L4: bounded video-account bridge parsing; no IO or account state.

Capability: desktop bridge metadata only, no timeline/search/authentication.
The callback supplies a playable media URL; signed URLs and decode seeds stay
in session memory. Paid/DRM media and image posts are not downloaded as video.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from urllib.parse import urlsplit

VIDEO_HOST = "channels.weixin.qq.com"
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
    return " ".join("".join(c for c in value if c.isprintable()).split())[:limit]


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and 0 <= result <= 10**12 else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def extract_videos(payload) -> list[dict]:
    """Parse original bridge envelopes and our minimal injected envelope."""
    if isinstance(payload, bytes):
        if len(payload) > MAX_PAYLOAD:
            return []
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeError, RecursionError):
            return []
    command = payload.get("cmdName") if isinstance(payload, dict) else None
    if not isinstance(command, str) or len(command) > 128 or 'finderH5ExtTransfer' not in command:
        return []
    found, seen = [], set()
    pending = [(payload, 0)]
    visited = 0
    while pending and visited < 3000 and len(found) < MAX_ITEMS:
        item, depth = pending.pop()
        visited += 1
        if depth > 14:
            continue
        if isinstance(item, str) and len(item) <= MAX_PAYLOAD:
            if item.lstrip().startswith(("{", "[")):
                try:
                    pending.append((json.loads(item), depth + 1))
                except (ValueError, RecursionError):
                    pass
        elif isinstance(item, list):
            pending.extend((v, depth + 1) for v in item[:MAX_ITEMS])
        elif isinstance(item, dict):
            desc = item.get("object_desc")
            if isinstance(desc, dict) and isinstance(desc.get("media"), list):
                contact = item.get("contact")
                author = _text((contact.get("nickname") if isinstance(contact, dict) else "")
                               or item.get("nickname"))
                for index, media in enumerate(desc["media"][:30]):
                    if len(found) >= MAX_ITEMS:
                        break
                    if not isinstance(media, dict):
                        continue
                    if str(desc.get("media_type", "")) == "4":
                        continue
                    value, token = media.get("url", ""), media.get("url_token", "")
                    if isinstance(value, str):
                        value = value.strip()
                    if isinstance(token, str) and token:
                        value = value + token if isinstance(value, str) else ""
                    # Desktop responses sometimes supply the same public CDN via HTTP.
                    # Upgrade that exact host to TLS, never downgrade verification.
                    if isinstance(value, str) and value.startswith("http://finder.video.qq.com/"):
                        value = "https://" + value[7:]
                    try:
                        value = media_url(value)
                    except VideoError:
                        continue
                    if "wxampicformat" in value or "/251/20304/" in value:
                        continue
                    seed = media.get("decode_key", "")
                    seed = str(seed) if isinstance(seed, (str, int)) and not isinstance(seed, bool) else ""
                    if seed and (not re.fullmatch(r"[0-9]{1,20}", seed) or int(seed) >= 2**64):
                        continue
                    identifier = _text(str(item.get("id", item.get("object_id", ""))), 80)
                    # A stable object id deduplicates refreshed CDN signatures.
                    identity = (identifier + ":" + str(index)) if identifier else value
                    key = hashlib.sha256(identity.encode()).hexdigest()[:20]
                    if key in seen:
                        continue
                    seen.add(key)
                    found.append({"id": key, "title": _text(desc.get("description")) or "视频号视频",
                                  "author": author, "url": value, "decode_key": seed,
                                  "size": int(_number(media.get("file_size", media.get("size", 0)))),
                                  "duration": _number(media.get("video_play_len", media.get("duration", 0)))})
            # Ignore unrelated scalar headers, tokens and request metadata.
            pending.extend((v, depth + 1) for k, v in list(item.items())[:100]
                           if k not in ("object_desc", "contact") and isinstance(v, (dict, list, str)))
    return found


def bridge_script(path: str, capability: str = '') -> bytes:
    """Independent bridge observer; preserves callbacks' return/throw semantics."""
    code = r"""(()=>{'use strict';
const endpoint=__ENDPOINT__,capability=__CAPABILITY__,key='__fmjjVideoObserverState';
const previous=window[key];
if(previous&&previous.version===1&&typeof previous.update==='function'){previous.update(endpoint,capability);return}
const state={version:1,endpoint,capability,deadline:Date.now()+120000,timer:null,events:{},
socket:null,connected:false,pending:[]};
window[key]=state;
function post(data){try{if(Date.now()>state.deadline)return;const body=JSON.stringify(data);
if(body.length>=60000)return;const socket=state.socket;if(!socket)return;
if(state.connected&&socket.readyState===1)socket.send(body);
else if(socket.readyState<=1&&state.pending.length<8)state.pending.push(body);}catch(_){}}
function connect(){try{const socket=new WebSocket('wss://'+window.location.host+state.endpoint);state.socket=socket;
socket.onmessage=function(event){if(state.socket!==socket||state.connected||event.data!==state.capability)return;
state.connected=true;const pending=state.pending;state.pending=[];
pending.forEach(body=>{if(Date.now()<=state.deadline&&socket.readyState===1)socket.send(body)})};
socket.onclose=socket.onerror=function(){if(state.socket===socket){state.connected=false;state.pending=[]}};
}catch(_){state.socket=null;state.pending=[]}}
function stage(event){if(!state.events[event]){state.events[event]=true;post({event})}}
function send(value){try{const objects=[];let nodes=0;
function walk(v,d){if(++nodes>1200||d>12||!v)return;
if(typeof v==='string'){if(v.length<262144&&/^[\s]*[\[{]/.test(v)){try{walk(JSON.parse(v),d+1)}catch(_){}}return}
if(typeof v!=='object')return;
if(v.object_desc&&Array.isArray(v.object_desc.media)){const x=v.object_desc;
objects.push({id:String(v.id||v.object_id||''),nickname:String((v.contact||{}).nickname||v.nickname||''),
object_desc:{description:String(x.description||''),media_type:x.media_type,media:x.media.slice(0,30).map(m=>({
url:m.url,url_token:m.url_token,decode_key:m.decode_key,file_size:m.file_size,video_play_len:m.video_play_len}))}})}
Object.keys(v).slice(0,100).forEach(k=>{if(k!=='object_desc'&&k!=='contact')walk(v[k],d+1)})}
walk(value,0);if(objects.length)post({cmdName:'finderH5ExtTransfer',objects});
}catch(_){}}
function observe(value){send(value);try{if(value&&typeof value.then==='function')
Promise.resolve(value).then(send,()=>{});}catch(_){}}
function install(){const bridge=window.WeixinJSBridge;if(!bridge||typeof bridge.invoke!=='function')return false;
const original=bridge.invoke;if(original.__fmjjObserver===state){stage('bridge_ready');return true}
function invoke(){const args=Array.from(arguments),relevant=typeof args[0]==='string'&&args[0].length<=128&&args[0].includes('finderH5ExtTransfer');
if(relevant){stage('bridge_invoke');observe(args[1]);
if(typeof args[2]==='function'){const callback=args[2];args[2]=function(){observe(Array.from(arguments));
const result=callback.apply(this,arguments);observe(result);return result}}}
const result=original.apply(this,args);if(relevant)observe(result);return result}
Object.defineProperty(invoke,'__fmjjObserver',{value:state});bridge.invoke=invoke;stage('bridge_ready');return true}
function tick(){if(Date.now()>state.deadline){clearInterval(state.timer);state.timer=null;
state.pending=[];state.connected=false;if(state.socket)state.socket.close();return}
try{install()}catch(_){}}
state.update=function(path,proof){const old=state.socket;state.socket=null;if(old)old.close();
state.endpoint=path;state.capability=proof;state.connected=false;state.pending=[];
state.deadline=Date.now()+120000;state.events={};connect();stage('page_ready');
tick();if(state.timer===null)state.timer=setInterval(tick,250)};
state.update(endpoint,capability);document.addEventListener('WeixinJSBridgeReady',tick);
})();"""
    return code.replace("__ENDPOINT__", json.dumps(path)).replace("__CAPABILITY__", json.dumps(capability)).encode("utf-8")

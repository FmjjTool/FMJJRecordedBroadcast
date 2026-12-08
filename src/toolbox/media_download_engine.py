"""Qt-free controlled collected-media adapters and native output engine.

Only server records reach this engine. It never uses legacy URL parsers, browser
sessions, automatic redirects, shell tools, untrusted filenames or output paths.
Unimplemented refresh/mux contracts remain explicit per-record limitations.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, ExitStack, nullcontext
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import threading
from urllib.parse import urlencode, urlsplit

from platforms.media_cover import cover_in_images, select_media_cover
from .media_download_http import Budget, MediaDownloadError, get_json, open_response, target
from .media_file_guard import valid_name
from .native_media_directory import locked_directory
from .platform_names import MEDIA_PLATFORM_NAMES
from .utils import sanitize_filename

QUALITY_LABELS = ('最高画质', '8K', '杜比视界', 'HDR', '4K',
                  '1080P60', '1080P', '720P', '480P')
THREAD_OPTIONS = (1, 2, 4, 8, 16, 32, 64)
_QN = dict(zip(QUALITY_LABELS[1:], (127,126,125,120,116,80,64,32)))
_EXTENSIONS = ('.jpg','.png','.gif','.webp','.heic','.heif','.mp4','.mov','.webm')
_ID = re.compile(r'[A-Za-z0-9_:-]{1,128}\Z')
_BVID = re.compile(r'BV[A-Za-z0-9]{10}\Z')
_AVID = re.compile(r'av[0-9]{1,20}\Z', re.I)
_TIERS = ('mp4_1080p_mp4','mp4_720p_mp4','mp4_hd_mp4','mp4_sd_mp4')


def options(quality, threads):
    if type(quality) is not str or quality not in QUALITY_LABELS:
        raise ValueError('画质选项不正确')
    if type(threads) is not int or threads not in THREAD_OPTIONS:
        raise ValueError('下载线程须为 1、2、4、8、16、32 或 64')
    return quality, threads


def capabilities():
    return {'qualities': list(QUALITY_LABELS), 'threads': list(THREAD_OPTIONS),
            'default_quality': '最高画质', 'default_threads': 4,
            'thread_mode': 'parallel_files', 'single_file_segments': False,
            'quality_note': 'B站仅受控 progressive 流；其他平台使用已采集直链。指定画质无可核实对应流时明确失败，不静默降档。',
            'thread_note': '线程为同时下载文件数的上限；单文件使用单流，不进行 Range 分段。',
            'platforms': {
                'bilibili': {'stored_media': True, 'refresh': 'progressive_api',
                             'dash_mux': False, 'best_scope': 'highest_available_progressive'},
                'weibo': {'stored_media': True, 'refresh': 'detail_api'},
                'douyin': {'stored_media': True, 'refresh': False},
                'xiaohongshu': {'stored_media': True, 'refresh': False},
                'kuaishou': {'stored_media': True, 'refresh': False}},
            'unsupported_note': '不支持的 CDN、过期直链刷新、DASH 合并、未核实的画质映射均返回明确限制；不会回退旧下载分支。'}


class Identity:
    """Read-only managed identity, checked under the existing native lease."""
    def __init__(self, platform):
        try:
            import auth
            self.platform = platform
            self.snapshot = auth.cookie_identity_snapshot(platform)
        except Exception:
            raise MediaDownloadError('identity', '登录身份不可安全核实') from None

    @contextmanager
    def lease(self):
        try:
            import auth
            with auth.cookie_identity_lease(self.platform, self.snapshot) as current:
                yield current
        except MediaDownloadError:
            raise
        except Exception:
            raise MediaDownloadError('identity', '登录状态已变化，下载已停止') from None

    def check(self):
        with self.lease():
            pass

    def json(self, url, budget):
        with self.lease() as current:
            return get_json(url, self.platform, budget, cookie=current.value)


@dataclass(frozen=True)
class Task:
    record: int
    platform: str
    url: str
    folder: tuple[str, str]
    stem: str
    kind: str
    identity: Identity | None = None
    quality: str = 'stored'


def _url(value, platform):
    if type(value) is not str or len(value) > 16384:
        raise MediaDownloadError('target', '已采集媒体地址格式无效')
    if value.startswith('//'):
        value = 'https:' + value
    if value.startswith('http://'):
        value = 'https://' + value[7:]
    target(value, platform)
    return value


def _bounded_text(value, maximum):
    if type(value) is not str or len(value) > maximum:
        raise MediaDownloadError('record', '已采集条目字段格式无效')
    return value


def _bili_video_id(info):
    video_id = info.video_id
    if _BVID.fullmatch(video_id) or _AVID.fullmatch(video_id):
        return video_id
    if video_id.startswith('dyn_') and type(info.raw_data) is dict:
        try:
            archive = info.raw_data['modules']['module_dynamic']['major']['archive']
            bvid = archive.get('bvid', '')
            if type(bvid) is str and _BVID.fullmatch(bvid):
                return bvid
        except (KeyError, TypeError, AttributeError):
            pass
    return ''


def _bili_urls(video_id, quality, budget, identity):
    if quality not in ('最高画质','1080P','720P','480P'):
        raise MediaDownloadError('unsupported', '该 B站画质需要尚未接入的受控 DASH 合并')
    parameter = {'bvid': video_id} if _BVID.fullmatch(video_id) else {'aid': video_id[2:]}
    data = identity.json('https://api.bilibili.com/x/web-interface/view?' + urlencode(parameter), budget)
    if type(data.get('code')) is not int or data['code'] != 0 or type(data.get('data')) is not dict:
        raise MediaDownloadError('platform', 'B站作品接口拒绝或结构已变化')
    data = data['data']
    cid, bvid = data.get('cid'), data.get('bvid')
    if (type(cid) is not int or not 0 < cid < 10**20 or type(bvid) is not str
            or not _BVID.fullmatch(bvid)
            or 'bvid' in parameter and bvid != video_id
            or 'aid' in parameter and str(data.get('aid')) != video_id[2:]):
        raise MediaDownloadError('parse', 'B站作品身份或分P标识核验失败')
    qn = 127 if quality == '最高画质' else _QN[quality]
    data = identity.json('https://api.bilibili.com/x/player/playurl?' + urlencode(
        {'bvid':bvid, 'cid':cid, 'qn':qn, 'fnval':0, 'fourk':1}), budget)
    if type(data.get('code')) is not int or data['code'] != 0 or type(data.get('data')) is not dict:
        raise MediaDownloadError('platform', 'B站播放接口拒绝或结构已变化')
    data = data['data']
    actual = data.get('quality')
    if type(actual) is not int or actual not in (6,16,32,64,74,80,112,116,120,125,126,127):
        raise MediaDownloadError('parse', 'B站实际画质字段无效')
    if quality != '最高画质' and actual != qn:
        raise MediaDownloadError('unsupported', '平台未提供所选画质，已拒绝静默降档')
    streams = data.get('durl')
    if type(streams) is not list or not 0 < len(streams) <= 32:
        raise MediaDownloadError('unsupported', 'B站未提供受控 progressive 流，DASH 合并尚未接入')
    urls = []
    for stream in streams:
        if type(stream) is not dict or type(stream.get('url')) is not str:
            raise MediaDownloadError('parse', 'B站媒体分段结构已变化')
        urls.append(_url(stream['url'], 'bilibili'))
    return urls, f'progressive_qn_{actual}'


def _weibo_video(data, quality):
    page = data.get('page_info') or {}
    if type(page) is not dict:
        raise MediaDownloadError('parse', '微博媒体字段结构已变化')
    media = page.get('media_info') or {}
    urls = page.get('urls') or {}
    if type(media) is not dict or type(urls) is not dict:
        raise MediaDownloadError('parse', '微博媒体字段结构已变化')
    if quality != '最高画质':
        keys = {'1080P':('mp4_1080p_mp4',), '720P':('mp4_720p_mp4',),
                '480P':('mp4_sd_mp4',)}.get(quality, ())
        for key in keys:
            if media.get(key) or urls.get(key):
                return media.get(key) or urls[key], quality
        raise MediaDownloadError('unsupported', '微博未提供所选画质的可核实直链')
    for key in _TIERS + ('stream_url_hd','stream_url','mp4_url'):
        if media.get(key) or urls.get(key):
            return media.get(key) or urls[key], key
    return '', 'none'


def _refresh_weibo(info, quality, budget, identity):
    data = identity.json('https://m.weibo.cn/api/statuses/show?' + urlencode({'id':info.video_id}), budget)
    aliases = (str(data.get('id', '')), data.get('idstr'), data.get('bid'))
    if info.video_id not in aliases or type(data.get('user')) is not dict:
        raise MediaDownloadError('parse', '微博作品身份或详情结构核验失败')
    return _weibo_video(data, quality)


def plan(info, record, quality, budget, identities=None):
    """Resolve only registered platform contracts, never a supplied page URL."""
    platform = _bounded_text(getattr(info,'platform',None), 64)
    if platform not in MEDIA_PLATFORM_NAMES or platform == 'acfun':
        raise MediaDownloadError('unsupported', '该平台尚无受控媒体下载契约')
    video_id = _bounded_text(getattr(info,'video_id',None), 128)
    if not _ID.fullmatch(video_id):
        raise MediaDownloadError('record', '已采集条目缺少稳定作品标识')
    author = sanitize_filename(_bounded_text(info.author, 2048), 40, '未知')
    title = sanitize_filename(_bounded_text(info.title, 8192), 48, '作品')
    when = re.sub('[^0-9]', '', _bounded_text(info.publish_time, 64)[:10]) or '未标日期'
    digest = hashlib.sha256((platform+'|'+video_id).encode()).hexdigest()[:12]
    stem = f'{when}_{author}_{title}_{digest}'
    folder = (MEDIA_PLATFORM_NAMES[platform]+'_媒体', author)
    if any(not valid_name(part) for part in folder) or not valid_name(stem+'.mp4'):
        raise MediaDownloadError('record', '已采集条目无法生成安全输出名称')
    tasks, rejected = [], []
    identities = identities if identities is not None else {}

    def managed_identity():
        if platform not in identities:
            identities[platform] = Identity(platform)
        identities[platform].check()
        return identities[platform]
    images = getattr(info,'images',[])
    live = getattr(info,'live_photos',[])
    if (type(images) is not list or type(live) is not list
            or len(images) > 200 or len(live) > 200):
        raise MediaDownloadError('record', '单条媒体数量或结构超出限制')

    def add(url, kind, suffix, *, identity=None, selected='stored'):
        try:
            url = _url(url, platform)
            if platform == 'weibo' and kind in ('image','cover'):
                url = re.sub(r'^(https://w[a-z][0-9]*\.sinaimg\.cn/)[a-z0-9]+/',
                             r'\1large/', url, count=1, flags=re.I)
            tasks.append(Task(record,platform,url,folder,stem+suffix,kind,identity,selected))
        except MediaDownloadError as exc:
            rejected.append({'record':record,'kind':kind,'status':'unsupported',
                             'code':exc.code,'message':str(exc)})

    cover = getattr(info,'cover_url','')
    if type(cover) is not str or len(cover)>16384:
        raise MediaDownloadError('record', '封面地址格式无效')
    cover = select_media_cover(info)
    if cover and not cover_in_images(cover, images, platform):
        add(cover,'cover','_封面')
    for index,url in enumerate(images,1):
        add(url,'image',f'_图{index:03d}')
    for index,url in enumerate(live,1):
        add(url,'live',f'_live{index:03d}')
    video = _bounded_text(getattr(info,'video_url',''), 16384)
    real_bvid = _bili_video_id(info) if platform == 'bilibili' else ''
    if real_bvid:
        try:
            identity = managed_identity()
            urls, actual = _bili_urls(real_bvid, quality, budget, identity)
            for index,url in enumerate(urls,1):
                add(url,'video',f'_{actual}_分段{index:02d}',identity=identity,selected=actual)
        except MediaDownloadError as exc:
            if exc.code == 'identity':
                budget.stop('identity','登录状态已变化，剩余下载已停止')
            rejected.append({'record':record,'kind':'video','status':'unsupported' if exc.code=='unsupported' else 'failed',
                             'code':exc.code,'message':str(exc)})
    elif video and platform != 'bilibili' and not (platform=='douyin' and info.kind in ('note','image')):
        identity = None
        try:
            if platform == 'weibo':
                identity = managed_identity()
                video, actual = _refresh_weibo(info, quality, budget, identity)
                if not video:
                    raise MediaDownloadError('unsupported', '微博详情未提供可核实视频直链')
            elif quality != '最高画质':
                raise MediaDownloadError('unsupported', '该平台存量直链不能核实所选画质，请选择最高画质或重新采集')
            else:
                actual = 'stored_quality_unverified'
            add(video,'video','_'+actual,identity=identity,selected=actual)
        except MediaDownloadError as exc:
            if exc.code == 'identity':
                budget.stop('identity','登录状态已变化，剩余下载已停止')
            rejected.append({'record':record,'kind':'video','status':'unsupported' if exc.code in {'unsupported','target'} else 'failed',
                             'code':exc.code,'message':str(exc)})
    if not tasks and not rejected:
        rejected.append({'record':record,'kind':'record','status':'unsupported',
                         'code':'empty','message':'该条目没有受控契约支持的媒体'})
    budget.consume(files=len(tasks))
    return tasks,rejected


def _format(data, content_type, kind):
    mime = content_type.split(';',1)[0].strip().lower()
    ext = None
    if data.startswith(b'\xff\xd8\xff'): ext='.jpg'
    elif data.startswith(b'\x89PNG\r\n\x1a\n'): ext='.png'
    elif data.startswith((b'GIF87a',b'GIF89a')): ext='.gif'
    elif len(data)>=12 and data[:4]==b'RIFF' and data[8:12]==b'WEBP': ext='.webp'
    elif len(data)>=12 and data[4:8]==b'ftyp':
        ext = '.heic' if data[8:12] in (b'heic',b'heix',b'hevc',b'mif1') else '.mov' if mime=='video/quicktime' else '.mp4'
    elif data.startswith(b'\x1aE\xdf\xa3'): ext='.webm'
    image = kind in ('image','cover')
    allowed = ({'image/jpeg','image/png','image/gif','image/webp','image/heic','image/heif'} if image
               else {'video/mp4','video/quicktime','video/webm'})
    if (ext is None or mime not in allowed|{'application/octet-stream'}
            or image != (ext in ('.jpg','.png','.gif','.webp','.heic','.heif'))):
        raise MediaDownloadError('format', '媒体类型或文件标识不符合下载契约')
    return ext


def _transfer(task, directory, budget):
    outcome = {'record':task.record,'kind':task.kind,'quality':task.quality,
               'status':'failed','bytes':0}
    published = None
    try:
        budget.check(effect=True)
        if task.identity: task.identity.check()
        for ext in _EXTENSIONS:
            name = task.stem+ext
            if directory.check(name,missing_ok=True):
                return {**outcome,'status':'skipped','name':'/'.join((*task.folder,name)),
                        'verified':False,'message':'同名文件已存在，保留原文件；未核实已有内容'}
        with open_response(task.url,task.platform,budget) as response:
            chunks = iter(response.chunks())
            first = next(chunks)
            while len(first)<64:
                try:
                    first+=next(chunks)
                except StopIteration:
                    break
            ext = _format(first[:64],response.headers.get('content-type',''),task.kind)
            name = task.stem+ext
            if not valid_name(name):
                raise MediaDownloadError('output','输出名称不符合安全策略')
            with directory.temporary() as temporary:
                # Every ancestor and this CREATE-only temporary entry remain
                # natively pinned; no path can be replaced during Python I/O.
                with open(temporary.path,'wb',buffering=0) as stream:
                    for chunk in (first,):
                        budget.check(effect=True)
                        if stream.write(chunk) != len(chunk):
                            raise OSError('short media write')
                        outcome['bytes']+=len(chunk)
                    for chunk in chunks:
                        budget.check(effect=True)
                        if stream.write(chunk) != len(chunk):
                            raise OSError('short media write')
                        outcome['bytes']+=len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                budget.check(effect=True)
                with task.identity.lease() if task.identity else nullcontext():
                    budget.check(effect=True)
                    published=temporary.publish(name)
                    outcome.update(status='downloaded',name='/'.join((*task.folder,name)))
        return outcome
    except FileExistsError:
        return {**outcome,'status':'skipped','verified':False,
                'message':'目标被另一操作创建，已保留已有文件'}
    except Exception as exc:
        if published is not None:
            return {**outcome,'status':'published_unverified','code':'output',
                    'message':'文件已发布，但后续核验或临时文件清理失败，请核对结果'}
        code = exc.code if isinstance(exc,MediaDownloadError) else 'output'
        if code == 'identity':
            try: budget.stop('identity','登录状态已变化，剩余下载已停止')
            except MediaDownloadError: pass
        return {**outcome,'status':'cancelled' if code=='cancelled' else 'failed',
                'code':code,'message':str(exc) if isinstance(exc,MediaDownloadError)
                                        else '下载输出未完成，已有文件保持不变'}


def download_tasks(tasks, root, budget, threads, *, on_progress=None, log=None):
    """Bounded parallel files. No Range segmentation or overwriting fallback."""
    if type(budget) is not Budget or type(threads) is not int or threads not in THREAD_OPTIONS:
        raise ValueError('受控下载参数无效')
    if type(tasks) is not list or len(tasks)>budget.max_files or any(type(t) is not Task for t in tasks):
        raise ValueError('受控下载任务无效')
    if not tasks: return [],0
    outcomes=[]
    completed=set()
    workers=min(threads,len(tasks))
    try:
        with ExitStack() as stack:
            budget.check(effect=True)
            base=stack.enter_context(locked_directory(Path(root),create=True))
            directories={}
            for folder in dict.fromkeys(t.folder for t in tasks):
                budget.check(effect=True)
                if len(folder)!=2 or any(not valid_name(part) for part in folder):
                    raise MediaDownloadError('output','媒体输出目录无效')
                directories[folder]=stack.enter_context(locked_directory(base.path.joinpath(*folder),create=True))
            with ThreadPoolExecutor(max_workers=workers,thread_name_prefix='collected-media') as pool:
                futures={pool.submit(_transfer,task,directories[task.folder],budget):index
                         for index,task in enumerate(tasks)}
                callback_failed=False
                for future in as_completed(futures):
                    outcome=future.result()
                    completed.add(futures[future])
                    outcomes.append(outcome)
                    if not callback_failed:
                        try:
                            if log: log(f"媒体 {len(outcomes)}/{len(tasks)}：{outcome['status']}")
                            if on_progress: on_progress(len(outcomes),len(tasks),'正在下载受控媒体')
                        except Exception:
                            callback_failed=True
                            try: budget.stop('checkpoint','下载进度通道失败，剩余操作已停止')
                            except MediaDownloadError: pass
    except Exception as exc:
        code=exc.code if isinstance(exc,MediaDownloadError) else 'output'
        outcomes.append({'record':-1,'kind':'batch','status':'failed','code':code,
                         'message':'下载执行或输出目录校验失败，请核对已完成文件'})
    for index,task in enumerate(tasks):
        if index not in completed:
            outcomes.append({'record':task.record,'kind':task.kind,'status':'unstarted',
                             'code':budget.reason[0] if budget.reason else 'output',
                             'message':'该文件未确认开始或完成，请核对本次回执'})
    return outcomes,workers

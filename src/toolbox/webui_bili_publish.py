"""L3 upload use cases with expiring, identity-bound confirmation plans.

Inspection never creates an upload or history file. Execution consumes one plan,
pins configuration and native file owners, checks hashes and account principal
again, and never replays an unknown external write.
"""
from __future__ import annotations
from contextlib import ExitStack
import copy
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import string
import threading
import time
from urllib.parse import urlsplit

from . import config_manager
from .media_file_guard import valid_name, validate_relative_paths
from .recording_file_store import recording_directory

_SETTING_KEYS = ('title', 'desc', 'tags', 'tid', 'creation_statement', 'season',
                 'source', 'cover', 'date', 'auto_publish', 'platform', 'threads')
_TEXT_LIMITS = {'title':512, 'desc':4096, 'tags':1024, 'season':128,
                'source':2048, 'cover':16000, 'date':17}
_STATES = {'uploading', 'submitting', 'uncertain', 'published', 'failed', 'uploaded'}
_STATE_DIRS = {'config', 'configs', 'settings', 'auth', 'credentials', 'profile',
               'profiles', 'login', 'session', 'sessions', 'cookie', 'cookies',
               'token', 'tokens', 'account', 'accounts'}
_STATE_FILES = {'cookie.txt', 'cookies.txt', 'cookies.json', 'cookie.json',
                'config.json', 'storage_state.json', 'tcdoc_state.json',
                'accounts.json', 'accounts.txt', 'credentials.json', 'token.json'}
_MAX_FILES, _MAX_MEDIA, _MAX_TOTAL = 20, 64 * 1024**3, 256 * 1024**3
_MAX_COVER, _TTL, _MAX_PLANS = 20 * 1024**2, 300, 32
_MAX_PLAN_BYTES, _INSPECTION_SECONDS = 4 * 1024**2, 240
_PLANS, _LOCK = {}, threading.Lock()


class PublishCancelled(RuntimeError):
    def __init__(self, message='投稿已取消；请核对任务回执', result=None):
        super().__init__(message)
        self.result = copy.deepcopy(result or {'state':'cancelled', 'summary':message})


class PublishFailure(ValueError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = copy.deepcopy(result or {'state':'failed', 'summary':message})


def _bu():
    from . import bili_upload
    return bili_upload


def _text(value, maximum, *, multiline=False, empty=True):
    if (type(value) is not str or len(value) > maximum or not empty and not value
            or any((ord(char) < 32 and (not multiline or char not in '\r\n\t'))
                   or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ValueError('投稿文本格式无效或超过长度预算')
    return value


def _json_bytes(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          allow_nan=False, separators=(',', ':')).encode('utf-8')
    except Exception:
        raise ValueError('投稿参数无法安全编码') from None


def _format_template(value):
    try:
        for _, field, spec, conversion in string.Formatter().parse(value):
            if field is not None and (field not in {'日期', '平台', '文件名', 'P数', '分P说明'}
                                      or spec or conversion):
                raise ValueError
    except (ValueError, TypeError):
        raise ValueError('文案模板仅支持 {日期}、{平台}、{文件名}、{P数}、{分P说明}') from None


def _settings(raw, *, template=False):
    bu = _bu()
    if type(raw) is not dict or set(raw) - set(_SETTING_KEYS):
        raise ValueError('投稿设置包含不支持的字段')
    merged = {key:copy.deepcopy(raw.get(key, bu.DEFAULTS[key])) for key in _SETTING_KEYS}
    for key, limit in _TEXT_LIMITS.items():
        _text(merged[key], limit, multiline=key == 'desc')
    for key in ('title', 'desc'):_format_template(merged[key])
    if merged['platform'] == '抖音':merged['platform'] = '抖子'
    if (type(merged['tid']) is not int or not 0 <= merged['tid'] <= 10000000
            or type(merged['threads']) is not int or not 1 <= merged['threads'] <= 8
            or type(merged['auto_publish']) is not bool
            or type(merged['creation_statement']) is not str
            or merged['creation_statement'] not in {item[0] for item in bu.CREATION_STATEMENTS}
            or type(merged['platform']) is not str or merged['platform'] not in bu.SOURCE_PLATFORMS):
        raise ValueError('投稿分区、并发、声明、平台或开关格式无效')
    if merged['date'] and re.fullmatch(r'20\d{6}(?:~20\d{6})?', merged['date']) is None:
        raise ValueError('日期须为 YYYYMMDD 或 YYYYMMDD~YYYYMMDD')
    tags = [item.strip() for item in merged['tags'].replace('，', ',').split(',') if item.strip()]
    if not 1 <= len(tags) <= 12 or any(len(item) > 20 for item in tags) or len(set(tags)) != len(tags):
        raise ValueError('请填写 1–12 个不重复标签，每个最多 20 字符')
    if merged['season'] != merged['season'].strip():raise ValueError('合集名称不能带首尾空白')
    source = merged['source']
    if source:
        try:
            url = urlsplit(source)
            if (url.scheme != 'https' or not url.hostname or url.username or url.password
                    or url.port not in (None, 443) or '\\' in source or any(char.isspace() for char in source)):
                raise ValueError
        except ValueError:
            raise ValueError('转载来源须为有效 HTTPS 链接') from None
    if template:merged['date'] = ''
    if len(_json_bytes(merged)) > 32768:raise ValueError('投稿设置超过总大小预算')
    return merged


def _template_name(name):
    _text(name, 30, empty=False)
    if name != name.strip():raise ValueError('模板名称不能带首尾空白')
    return name


def _context(raw):
    if type(raw) is not dict:raise ValueError('投稿配置快照无效')
    root, revision, skipped = raw.get('work_dir'), raw.get('revision'), raw.get('skip_subfolders', [])
    if (type(root) is not str or not re.match(r'^[A-Za-z]:[\\/]', root)
            or len(root) > 16000 or any(part in ('.', '..') for part in root.replace('\\', '/').split('/'))
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in root)
            or any(part.casefold() in _STATE_DIRS for part in PureWindowsPath(root).parts[1:])
            or type(skipped) is not list or len(skipped) > 256 or any(not valid_name(part) for part in skipped)
            or type(revision) is not str or re.fullmatch('[a-f0-9]{64}', revision) is None):
        raise ValueError('工作目录或投稿配置版本无效')
    templates, active = raw.get('upload_templates'), raw.get('active_upload_template')
    if type(templates) is not dict or len(templates) > 64 or type(active) is not str:
        raise ValueError('投稿模板列表无效或超过预算')
    result = {}
    for name, value in templates.items():
        _template_name(name)
        if type(value) is not dict or set(value) != set(_SETTING_KEYS):
            raise ValueError('已有投稿模板字段不完整，请在全局设置中核对')
        result[name] = _settings(value, template=True)
    if active and active not in result:raise ValueError('当前投稿模板不存在，请刷新核对')
    return {'work_dir':os.path.normcase(os.path.abspath(root)), 'skip_subfolders':sorted(set(skipped)),
            'revision':revision, 'upload_templates':result, 'active_upload_template':active}


def _templates_result(context):
    return {'items':[{'name':name, 'settings':copy.deepcopy(value)}
                     for name, value in context['upload_templates'].items()],
            'active':context['active_upload_template'], 'revision':context['revision']}


def templates():
    with config_manager.upload_context_readonly_session() as raw:
        return _templates_result(_context(raw))


def save_template(payload):
    if type(payload) is not dict or set(payload) - {'name', 'action', 'settings', 'revision'}:
        raise ValueError('模板操作参数无效')
    name = _template_name(payload.get('name'))
    action, revision = payload.get('action', 'save'), payload.get('revision')
    if action not in ('save', 'delete') or type(revision) is not str or re.fullmatch('[a-f0-9]{64}', revision) is None:
        raise ValueError('模板操作或版本无效，请刷新后重试')
    if action == 'delete' and 'settings' in payload:raise ValueError('删除模板不能同时修改设置')
    settings = _settings(payload.get('settings'), template=True) if action == 'save' else None
    try:
        config_manager.save_upload_template_settings(name, settings, revision)
        current = templates()
    except Exception:
        raise ValueError('投稿模板无法安全保存或版本已变化，请刷新核对') from None
    found = next((item for item in current['items'] if item['name'] == name), None)
    if (action == 'save' and (found is None or found['settings'] != settings or current['active'] != name)
            or action == 'delete' and found is not None):
        raise ValueError('模板保存后的核对未通过，请刷新核对')
    return dict(current, ok=True, summary=('已删除模板：' if action == 'delete' else '已保存模板：') + name)


def _public_history(rows):
    items = []
    for key, state, data in rows:
        if (type(key) is not str or re.fullmatch('[a-f0-9]{64}', key) is None
                or state not in _STATES or type(data) is not dict):raise ValueError('投稿历史结构无效，已保留原库')
        account = data.get('account', {})
        if type(account) is not dict:raise ValueError('投稿历史账号结构无效')
        title, name = data.get('title', ''), account.get('name', '')
        _text(title, 512);_text(name, 128)
        items.append({'task':key, 'state':state, 'title':title, 'account':name,
                      'can_retry':state in {'failed', 'uploaded'}})
    return items


def _history_result(value, rows_key):
    try:
        from .output_privacy import public_payload, json_bytes
        output = json.loads(json_bytes(public_payload(value)))

        def same(before, after, path=()):
            if type(before) is not type(after):return False
            kind = type(before)
            if kind is dict:
                return (list(before) == list(after)
                        and all(same(child, after[key], path + (key,))
                                for key, child in before.items()))
            if kind is list:
                return (len(before) == len(after)
                        and all(same(left, right, path + (index,))
                                for index, (left, right) in enumerate(zip(before, after))))
            if kind is str and (len(path) == 3 and path[0] == rows_key
                                and type(path[1]) is int and path[2] in ('title', 'account')):
                return True
            if kind is float:return before.hex() == after.hex()
            return before == after

        if not same(value, output):raise ValueError
        return output
    except Exception:
        raise ValueError() from None


def _raw_history():
    try:items = _public_history(_bu().UploadHistory().recent())
    except Exception:
        raise ValueError('无法安全读取投稿历史，已保留原库，请在全局设置中核对') from None
    return {'items':items, 'total':len(items),
            'note':'已投稿、提交中或结果不明的任务禁止重试；仅已明确失败或仅上传的任务可重试。'}


def history():
    return _history_result(_raw_history(), 'items')


def allow_retry(payload):
    if (type(payload) is not dict or set(payload) != {'task', 'confirmed'}
            or payload.get('confirmed') is not True or type(payload.get('task')) is not str
            or re.fullmatch('[a-f0-9]{64}', payload['task']) is None):
        raise ValueError('请使用完整任务标识并明确确认重试')
    store = _bu().UploadHistory()
    try:
        rows = [row for row in store.recent() if row[0] == payload['task']]
        if len(rows) != 1 or rows[0][1] not in {'failed', 'uploaded'}:raise ValueError
        key, _, data = rows[0];store.save(key, 'failed', data)
        if not any(row[0] == key and row[1] == 'failed' for row in store.recent()):raise ValueError
    except Exception:
        raise ValueError('任务状态不允许安全重试，或保存后核对失败，请先核对官方投稿管理') from None
    return {'ok':True, 'task':key, 'summary':'已确认该任务可重试；重新预检后才能上传'}


def overview():
    recent = _raw_history()['items'][:20]
    logged_in, account, uploader = False, {}, None
    try:
        uploader = _bu().BiliUploader();account = uploader.check_account();logged_in = True
    except Exception:pass
    finally:
        if uploader is not None:uploader.close()
    bu = _bu()
    return _history_result({'settings':{key:copy.deepcopy(bu.DEFAULTS[key]) for key in _SETTING_KEYS},
            'statements':[{'value':key, 'label':label} for key, label, *_ in bu.CREATION_STATEMENTS],
            'threads_max':bu.MAX_UPLOAD_THREADS, 'logged_in':logged_in, 'account':account,
            'recent':recent, 'note':'预检只读。确认计划后才会真实上传；结果不明时禁止自动重试。'}, 'recent')


def _flatten_categories(data):
    if type(data) is not dict:raise ValueError('分区列表结构无效')
    raw = data.get('typelist', data.get('type_list'))
    result, seen, visited = [], set(), [0]
    def visit(nodes, prefix='', depth=0):
        if type(nodes) is dict:nodes = list(nodes.values())
        if type(nodes) is not list or len(nodes) > 1024 or depth > 8:raise ValueError('分区列表结构无效或超过预算')
        for node in nodes:
            visited[0] += 1
            if visited[0] > 1024 or type(node) is not dict:raise ValueError('分区节点无效或超过预算')
            name = node.get('name', node.get('typename'));_text(name, 128, empty=False)
            label = prefix + name
            if len(label) > 512:raise ValueError('分区名称超过预算')
            children = node.get('children', node.get('sub'))
            if children:visit(children, label + '/', depth + 1);continue
            value = node.get('id', node.get('tid', node.get('typeid')))
            if type(value) is not int or not 0 < value <= 10000000 or value in seen:raise ValueError('分区标识无效或重复')
            seen.add(value);result.append({'id':value, 'name':label})
    visit(raw)
    if not result:raise ValueError('账号没有可核实的可用分区')
    return result


def categories():
    uploader = None
    try:
        uploader = _bu().BiliUploader();uploader.check_account()
        items = _flatten_categories(uploader.creator_info())
    except Exception:
        raise ValueError('无法完整核实当前账号可用分区，请稍后重试') from None
    finally:
        if uploader is not None:uploader.close()
    return {'items':items, 'total':len(items), 'note':'仅可选择当前账号已核实的可用分区。'}


def _check(deadline, cancelled=None):
    if cancelled is not None and cancelled():raise PublishCancelled()
    if time.monotonic() >= deadline:raise ValueError('投稿预检超过时间预算，请缩小选择范围')


def _relative_paths(raw, context):
    paths = validate_relative_paths(raw, max_files=_MAX_FILES)
    blocked = _STATE_DIRS | {part.casefold() for part in context['skip_subfolders']}
    for path in paths:
        parts = path.split('/')
        if (any(part.casefold() in blocked for part in parts[:-1]) or parts[-1].casefold() in _STATE_FILES
                or Path(parts[-1]).suffix.lower() not in _bu().VIDEO_EXTS):
            raise ValueError('请选择工作目录内允许投稿的视频')
    return paths


def _cover_relative(value, context):
    if not value:return ''
    if Path(value).is_absolute():
        try:value = Path(value).relative_to(Path(context['work_dir'])).as_posix()
        except ValueError:raise ValueError('手动封面须位于当前工作目录内') from None
    relative = validate_relative_paths([value], max_files=1)[0];parts = relative.split('/')
    if (any(part.casefold() in _STATE_DIRS or part.casefold() in {
            item.casefold() for item in context['skip_subfolders']} for part in parts[:-1])
            or parts[-1].casefold() in _STATE_FILES
            or Path(parts[-1]).suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}):
        raise ValueError('封面来源或图片格式不在允许范围内')
    return relative


def _image(content, *, check=None):
    from .image_safety import ImageSafetyError, image_validate
    try:
        image_validate(content, max_bytes=_MAX_COVER, max_pixels=20000000, max_side=8192,
                       allowed_formats=('JPEG', 'PNG', 'WEBP', 'BMP'), check=check)
    except ImageSafetyError:
        raise ValueError('封面无法完整解码或超过像素预算') from None


def _local(stack, context, paths, settings, check, expected=None):
    owners, directories, snapshots, absolute, total = {}, {}, {}, [], 0
    def owner_for(relative):
        parts = relative.split('/');folder = '/'.join(parts[:-1])
        if folder not in owners:
            owner = stack.enter_context(recording_directory(context['work_dir'], folder));owners[folder] = owner
            directories[folder] = {'root_identity':list(owner.root_identity), 'identity':list(owner.identity)}
            if expected is not None and directories[folder] != expected['directories'].get(folder):
                raise ValueError('工作目录或选中文件夹已变化，请重新预检')
        return owners[folder], parts[-1]
    for relative in paths:
        check();owner, name = owner_for(relative);snapshot = owner.snapshot(name, for_external=True)
        if not 0 < snapshot['size'] <= _MAX_MEDIA or time.time_ns() - snapshot['mtime_ns'] < 30 * 10**9:
            raise ValueError('视频为空、超过大小预算或最近 30 秒仍有写入')
        total += snapshot['size']
        if total > _MAX_TOTAL:raise ValueError('本次视频总量超过安全预算')
        reference = expected['snapshots'].get(relative) if expected is not None else snapshot
        owner.hash(name, _MAX_MEDIA, expected=reference, check=check)
        snapshots[relative] = owner.snapshot(name);absolute.append(owner.path / name)
    if len({tuple(value['identity']) for value in snapshots.values()}) != len(paths):
        raise ValueError('视频列表包含同一个文件的重复标识')
    cover = _cover_relative(settings['cover'], context)
    if cover:
        check();owner, name = owner_for(cover);snapshot = owner.snapshot(name, for_external=True)
        if not 0 < snapshot['size'] <= _MAX_COVER:raise ValueError('封面为空或超过 20 MiB')
        reference = expected['snapshots'].get(cover) if expected is not None else snapshot
        if expected is not None and reference is None:raise ValueError('封面确认快照不存在')
        content = owner.read(name, _MAX_COVER, expected=reference);_image(content, check=check)
        snapshots[cover] = owner.snapshot(name);cover_path = str(owner.path / name)
    else:
        from .utils import find_ffmpeg_exe
        if not find_ffmpeg_exe(strict=True):raise ValueError('未选择封面且未找到受支持的 FFmpeg')
        cover_path = ''
    if expected is not None and (snapshots != expected['snapshots'] or directories != expected['directories']):
        raise ValueError('视频或封面内容已变化，请重新预检')
    return {'paths':absolute, 'total_bytes':total, 'snapshots':snapshots,
            'directories':directories, 'cover':cover, 'cover_path':cover_path}


def _remote(uploader, settings, metadata):
    account = uploader.check_account();categories = _flatten_categories(uploader.creator_info())
    found = [item for item in categories if item['id'] == metadata['tid']]
    if len(found) != 1:raise ValueError('分区不在当前账号已核实的可用列表内')
    wanted, season, seasons = settings['season'], None, []
    if wanted:
        seasons = uploader.list_seasons();found_seasons = [item for item in seasons if item['title'] == wanted]
        if len(found_seasons) != 1:raise ValueError('合集不存在或名称不唯一，请重新选择')
        chosen = found_seasons[0]
        section = next((part for part in chosen['sections'] if part['title'] == '正片'),
                       chosen['sections'][0] if chosen['sections'] else None)
        if section is None:raise ValueError('所选合集没有可核实的小节')
        season = {'id':chosen['id'], 'title':chosen['title'], 'section_id':section['id']}
    return {'account':account, 'categories':categories, 'season':season,
            'seasons':[item['title'] for item in seasons], 'tid_name':found[0]['name'],
            'auth_identity':uploader.auth_identity}


def _public_check(paths, settings, local, metadata, remote):
    checks = [{'key':key, 'label':label, 'ok':True, 'fatal':True, 'detail':detail}
              for key, label, detail in (
                  ('files', '视频文件', f'{len(paths)} 个文件，内容与文件身份已核验'),
                  ('metadata', '标题 / 标签 / 分区', '投稿内容已核验'),
                  ('cover', '封面', '已核验手动封面' if local['cover'] else '将使用 FFmpeg 提取首帧'),
                  ('account', 'B站账号', '服务端账号身份已核验'),
                  ('category', '分区可用', remote['tid_name']),
                  ('season', '合集', settings['season'] or '不加入合集'))]
    public_metadata = {key:copy.deepcopy(metadata[key]) for key in ('title', 'desc', 'tag', 'tid', 'copyright', 'source')}
    public_metadata['tid_name'] = remote['tid_name']
    return {'ok':True, 'blocking':'', 'checks':checks, 'account':copy.deepcopy(remote['account']),
            'metadata':public_metadata, 'parts':len(paths), 'total_bytes':local['total_bytes'],
            'names':[Path(path).name for path in paths], 'seasons':remote['seasons'],
            'categories':remote['categories'], 'auto_publish':settings['auto_publish'],
            'season':settings['season'], 'note':'预检只读；确认计划后才会真实上传。计划仅可使用一次。'}


def precheck(payload):
    if type(payload) is not dict or set(payload) != {'paths', 'settings'}:raise ValueError('投稿预检参数无效')
    settings = _settings(payload['settings']);deadline = time.monotonic() + _INSPECTION_SECONDS
    check = lambda:_check(deadline);uploader = None
    try:
        with ExitStack() as stack:
            context = _context(stack.enter_context(config_manager.upload_context_readonly_session()))
            paths = _relative_paths(payload['paths'], context);local = _local(stack, context, paths, settings, check)
            _bu().validate_renamed_videos(local['paths']);metadata = _bu().build_metadata(local['paths'], settings)
            uploader = _bu().BiliUploader();remote = _remote(uploader, settings, metadata);check()
            _public_history(uploader.history.recent())
            plan = {'context':context, 'paths':paths, 'settings':settings, 'snapshots':local['snapshots'],
                    'directories':local['directories'], 'metadata':metadata, 'remote':remote, 'created':time.monotonic()}
            plan['bytes'] = len(_json_bytes(plan));result = _public_check(paths, settings, local, metadata, remote)
    except (PublishCancelled, ValueError):raise
    except Exception:
        raise ValueError('无法安全完成投稿预检；未上传或创建稿件，请核对设置与账号') from None
    finally:
        if uploader is not None:uploader.close()
    now = time.monotonic()
    with _LOCK:
        for key in [key for key, value in _PLANS.items() if now - value['created'] >= _TTL]:_PLANS.pop(key)
        if len(_PLANS) >= _MAX_PLANS or sum(value['bytes'] for value in _PLANS.values()) + plan['bytes'] > _MAX_PLAN_BYTES:
            raise ValueError('待确认投稿计划达到预算，请稍后重新预检')
        plan_id = secrets.token_hex(32);_PLANS[plan_id] = plan
    return dict(result, plan_id=plan_id, expires_in=_TTL)


def _result(result):
    state = result.get('state')
    if state not in {'published', 'uploaded', 'uncertain', 'failed', 'cancelled'}:
        raise ValueError('投稿结果状态无法核实，请核对官方投稿管理')
    messages = {'published':'已投稿，等待 B站审核', 'uploaded':'已上传，未提交投稿',
                'uncertain':'外部写入结果不明，请核对官方投稿管理，禁止自动重试',
                'failed':'投稿未完整完成，请核对任务回执', 'cancelled':'投稿已取消，请核对任务回执'}
    public = {'state':state, 'summary':messages[state], 'note':'已投稿、提交中或结果不明的历史记录保留防重状态。'}
    for key, maximum in (('bvid', 32), ('aid', 32), ('task', 64), ('season', 128), ('season_note', 512)):
        value = result.get(key, '')
        if type(value) is int and key == 'aid':value = str(value)
        _text(value, maximum);public[key] = value
    if result.get('history_verified') is False:
        public['history_verified'] = False;public['summary'] += '；本地历史核对未完成，请保留恢复备份并核对'
    return public


def upload(payload, on_progress=None, on_log=None, is_cancelled=None):
    if (type(payload) is not dict or set(payload) != {'plan_id', 'confirmed'}
            or payload.get('confirmed') is not True or type(payload.get('plan_id')) is not str
            or re.fullmatch('[a-f0-9]{64}', payload['plan_id']) is None):
        raise ValueError('请先预检并明确确认有效投稿计划')
    with _LOCK:plan = _PLANS.pop(payload['plan_id'], None)
    if plan is None or time.monotonic() - plan['created'] >= _TTL:
        raise ValueError('投稿计划不存在、已使用或已过期，请重新预检')
    bu = _bu();cancel = threading.Event();watch_stop = threading.Event();uploader = None
    def cancelled():
        try:return bool(is_cancelled and is_cancelled())
        except Exception:return True
    def watch():
        while not watch_stop.wait(0.1):
            if cancelled():cancel.set();return
    def progress(done, total, text):
        if cancelled():cancel.set()
        if on_progress:on_progress(float(done) / total if total else None, str(text)[:512])
    watcher = threading.Thread(target=watch, daemon=True);watcher.start()
    try:
        _check(time.monotonic() + 1, cancelled)
        with ExitStack() as stack:
            context = _context(stack.enter_context(config_manager.upload_context_readonly_session()))
            if context != plan['context']:raise ValueError('工作目录或投稿配置已变化，请重新预检')
            deadline = time.monotonic() + _INSPECTION_SECONDS;check = lambda:_check(deadline, cancelled)
            local = _local(stack, context, plan['paths'], plan['settings'], check, expected=plan)
            metadata = bu.build_metadata(local['paths'], plan['settings'])
            if metadata != plan['metadata']:raise ValueError('投稿内容已变化，请重新预检')
            uploader = bu.BiliUploader(cancel=cancel, on_progress=progress)
            remote = _remote(uploader, plan['settings'], metadata);check()
            if remote != plan['remote']:raise ValueError('账号、分区或合集已变化，请重新预检')
            settings = dict(plan['settings'], cover=local['cover_path'])
            if on_log:on_log('投稿确认已核验，开始执行一次性上传计划')
            expected = {'account':remote['account'], 'metadata':metadata,
                        'season':remote['season'], 'auth_identity':remote['auth_identity']}
            return _result(uploader.run(local['paths'], settings, expected=expected))
    except bu.UploadCancelled:
        result = {'state':'cancelled', 'task':uploader.task_key if uploader else ''}
        if uploader and uploader.task_state == 'uncertain':result['state'] = 'uncertain'
        raise PublishCancelled(result=_result(result)) from None
    except bu.UploadError as error:
        state = getattr(error, 'state', None) or (uploader.task_state if uploader else '') or 'failed'
        result = dict(getattr(error, 'result', {}) or {}, state=state)
        if uploader:result.setdefault('task', uploader.task_key)
        public = _result(result);receipt = getattr(error, 'receipt', None)
        if type(receipt) is dict:
            public['history_recovery'] = {key:receipt[key] for key in ('name', 'backup', 'published')
                                         if key in receipt and type(receipt[key]) in (str, bool)}
        raise PublishFailure(public['summary'], public) from None
    finally:
        watch_stop.set();watcher.join(timeout=1)
        if uploader is not None:uploader.close()

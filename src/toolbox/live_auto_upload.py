"""整场录制结束后的自动命名与上传编排（L3）。

流程：标准命名（默认沿用命名投稿标题模板；非封茗囧菌主播按给出的主播名称命名）
→ 网盘增量上传（现有映射，云端保留本地相对路径）→ B站投稿（沿用命名投稿
账户/分区/合集设置）。

只处理单文件场次；分段场次保留原样并提示在命名投稿页处理，避免自动生成
不符合分P规则的名称。已处理场次按文件签名记录在
``config/live_auto_upload.json``；结果不明只记录、不自动重试。
本模块不保存 Cookie，不修改发布平台数据；网盘与投稿分别调用既有 L3 引擎。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time

from . import bili_upload as BU
from . import rename_engine
from .durable_io import atomic_write_json
from .organize_engine import VIDEO_EXTS
from .quark import backup as quark_backup
from .quark import config as quark_config
from .utils import sanitize_filename

_STATE_LOCK = threading.RLock()
_STATE_NAME = 'live_auto_upload.json'
_PLATFORM = {'douyin': '抖子', 'bilibili': 'B站'}
_DEFAULT_TITLE_PREFIX = '封茗囧菌'
_BASE_TIME = re.compile(r'^(?P<name>.+)_(?P<ts>\d{8}-\d{6})$')
_WAIT_STABLE_SECONDS = 31


class AutoUploadError(RuntimeError):
    """用户可读的自动上传失败；不包含凭据、绝对路径或平台响应原文。"""


def _config_dir():
    from .config_manager import get_config_dir
    return get_config_dir()


def _state_path():
    return _config_dir() / _STATE_NAME


def _load_state():
    try:
        data = json.loads(_state_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(state):
    atomic_write_json(_state_path(), state)


def signature(path):
    stat = Path(path).stat()
    return '%s|%d|%d' % (str(Path(path).resolve()).casefold(), stat.st_size,
                         stat.st_mtime_ns)


def upload_settings():
    raw = BU.load_settings()
    upload = raw.get('upload') if isinstance(raw.get('upload'), dict) else {}
    return {**BU.DEFAULTS, **upload}


def _given_title(name):
    """非封茗囧菌主播按给出的主播名称命名；封茗囧菌本人或空名称继续用模板。"""
    given = sanitize_filename(str(name or '').strip(), 80, '', collapse_ws=False)
    return given if given and _DEFAULT_TITLE_PREFIX not in given else ''


def build_title(platform, stem, date_compact, name=''):
    """生成自动命名标题：默认走命名投稿模板，非封茗囧菌主播按给出的名称命名。"""
    given = _given_title(name)
    if given:
        return given
    values = {'日期': date_compact, '文件名': stem,
              '平台': _PLATFORM.get(platform, str(platform or '')),
              'P数': 1, '分P说明': ''}
    try:
        title = upload_settings()['title'].format(**values).strip()
    except (KeyError, ValueError, IndexError) as error:
        raise AutoUploadError('标题模板无法用于自动命名，请检查命名投稿设置') from error
    return title


def _timing(video):
    match = _BASE_TIME.match(video.stem)
    if match:
        text = match['ts']
        return text[:8], text[9:]
    moment = datetime.fromtimestamp(video.stat().st_mtime)
    return moment.strftime('%Y%m%d'), moment.strftime('%H%M%S')


def standard_target(video, title, *, preserve=False):
    date_compact, clock = _timing(video)
    date = '%s-%s-%s' % (date_compact[:4], date_compact[4:6], date_compact[6:8])
    when = '%s-%s-%s' % (clock[:2], clock[2:4], clock[4:6])
    if preserve:
        name = sanitize_filename(title, 80, '无标题', collapse_ws=False)
    else:
        name = rename_engine.clean_special_chars(title) or '无标题'
    return video.parent / ('%s_%s_%s%s' % (date, when, name, video.suffix.lower()))


def _unique_target(target):
    if not target.exists():
        return target
    for number in range(1, 1000):
        candidate = target.with_name('%s_%d%s' % (target.stem, number, target.suffix))
        if not candidate.exists():
            return candidate
    raise AutoUploadError('目标文件名冲突，无法完成自动命名')


def rename_session(video, title, *, preserve=False):
    target = _unique_target(standard_target(video, title, preserve=preserve))
    if os.path.normcase(str(target)) == os.path.normcase(str(video)):
        return video
    names = sorted(item.name for item in video.parent.iterdir() if item.is_file())
    plans = rename_engine.companion_name_plan(video.name, target.name, names)
    os.rename(video, target)
    for old_name, new_name in plans:
        source = video.parent / old_name
        destination = video.parent / new_name
        if source.is_file() and not destination.exists():
            os.rename(source, destination)
    return target


def upload_bilibili(video, cancel=None, on_progress=None):
    cancel = cancel or threading.Event()
    config = {**upload_settings(), 'date': ''}

    def report(current, total, text):
        if on_progress:
            on_progress('%d%% · %s' % (int(current * 100 / max(1, total)), text))

    uploader = BU.BiliUploader(cancel=cancel, on_progress=report)
    try:
        return uploader.run([str(video)], config)
    finally:
        uploader.close()


def netdisk_mappings(video):
    result = []
    path = Path(video).resolve()
    for mapping in quark_config.load_mappings():
        if not mapping.enabled or not mapping.local_dir:
            continue
        try:
            relative = path.relative_to(Path(mapping.local_dir).resolve())
        except (OSError, ValueError):
            continue
        result.append((mapping, relative.as_posix()))
    return result


def upload_netdisk(video, mapping, relative, stop_event=None):
    return quark_backup.run_mapping(
        mapping, stop_event=stop_event, _planned_files=[(Path(video), relative)])


def _wait_stable(video, cancel):
    age = time.time() - video.stat().st_mtime
    wait = max(0.0, _WAIT_STABLE_SECONDS - age)
    if wait and cancel.wait(wait):
        raise AutoUploadError('自动上传已取消')


def _record(keys, record):
    with _STATE_LOCK:
        state = _load_state()
        for key in keys:
            state[key] = record
        _save_state(state)


def process_session(files, platform, *, manual=False, cancel=None, on_progress=None, name=''):
    """命名并上传一场录制；返回可展示的结果摘要。"""
    cancel = cancel or threading.Event()
    videos = [Path(path) for path in files
              if Path(path).suffix.lower() in VIDEO_EXTS and Path(path).is_file()]
    if not videos:
        return {'state': 'skipped', 'message': '没有可上传的视频'}
    if len(videos) > 1:
        return {'state': 'skipped', 'message': '分段场次需在命名投稿页处理'}
    video = videos[0]
    key = signature(video)
    with _STATE_LOCK:
        if key in _load_state():
            return {'state': 'skipped', 'message': '该场已处理过，未重复上传'}
        state = _load_state()
        state[key] = {'state': 'pending', 'manual': bool(manual),
                      'at': time.strftime('%Y-%m-%d %H:%M:%S')}
        _save_state(state)
    record = {'state': 'uncertain', 'manual': bool(manual),
              'at': time.strftime('%Y-%m-%d %H:%M:%S')}
    keys = [key]
    try:
        if on_progress:
            on_progress('自动命名：读取命名投稿设置')
        date_compact = _timing(video)[0]
        title = build_title(platform, video.stem, date_compact, name)
        renamed = rename_session(video, title, preserve=bool(_given_title(name)))
        keys.append(signature(renamed))
        record['title'] = title
        record['video'] = str(renamed)
        netdisk = []
        netdisk_ok = True
        for mapping, relative in netdisk_mappings(renamed):
            if cancel.is_set():
                raise AutoUploadError('自动上传已取消')
            if on_progress:
                on_progress('网盘上传：%s' % mapping.remote_dir)
            try:
                result = upload_netdisk(renamed, mapping, relative, stop_event=cancel)
            except Exception as error:  # noqa: BLE001
                netdisk_ok = False
                netdisk.append({'ok': False, 'uploaded': 0, 'message': str(error)})
                continue
            netdisk_ok = netdisk_ok and bool(result.ok)
            netdisk.append({'ok': bool(result.ok), 'uploaded': int(result.uploaded),
                            'message': result.message})
        record['netdisk'] = netdisk
        if on_progress:
            on_progress('B站投稿：等待文件稳定后上传')
        _wait_stable(renamed, cancel)
        bili = upload_bilibili(renamed, cancel=cancel, on_progress=on_progress)
        record['bili'] = bili
        record['state'] = 'done' if netdisk_ok else 'partial'
        record['message'] = '自动上传完成' if netdisk_ok else 'B站已完成，网盘存在失败项'
    except Exception as error:  # noqa: BLE001
        record['state'] = 'uncertain'
        record['message'] = str(error) or '自动上传结果不明'
    _record(keys, record)
    return record
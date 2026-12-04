"""L3 desktop video-account capture/download use cases.

Session-only owner of media DTOs (maximum 200); never persists signed media URLs,
decoding seeds, authentication data, or raw bridge responses. No Qt dependency.
Default capture only observes local cache. Optional system settings belong
solely to the independent worker's reversible lease.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time

from toolbox.wechat_video_protocol import (
    VideoError, MAX_ITEMS, DIAGNOSTIC_STAGES, media_identity, media_url,
)
from toolbox.wechat_video_download import cipher_available, download_video

_MESSAGES = {
    'idle': '未开始捕获', 'starting': '正在准备视频缓存监听',
    'detecting': '正在监听视频缓存，请在电脑微信打开并播放视频号视频',
    'restoring': '正在停止视频缓存监听，请稍候',
    'cancelled': '已停止视频捕获',
    'expired': '本轮视频捕获已结束',
    'error': '视频捕获未完成，请重试',
}
_PROXY_MESSAGES = {
    'starting': '正在准备微信统一代理',
    'detecting': '微信统一代理已开启，请在电脑微信中新打开视频号视频',
    'restoring': '正在还原网络设置，请勿强制退出',
    'cancelled': '已停止捕获并还原网络设置',
    'expired': '本轮捕获已结束，网络设置已还原',
}
_ERRORS = {
    'existing_proxy': '当前已有系统代理或自动代理，捕获未开始；请关闭后重试',
    'busy': '微信统一代理正在结束本轮，请稍后重试',
    'certificate_install_failed': '未能信任本次临时视频证书，捕获未开始',
    'certificate_prepare_failed': '无法准备临时视频证书，捕获未开始',
    'proxy_read_failed': '无法读取系统代理设置，捕获未开始',
    'proxy_write_failed': '未能设置临时代理，已尝试还原',
}


def _spawn_worker(*, proxy_enabled=False):
    if proxy_enabled:
        from toolbox.wechat_capture_hub import get_capture_hub
        return get_capture_hub().open('video')
    root = Path(__file__).resolve().parents[2]
    flag = '--wechat-video-capture-worker'
    argv = ([sys.executable, flag] if getattr(sys, 'frozen', False) else
            [sys.executable, '-B', str(root / 'main.py'), flag])
    environment = os.environ.copy()
    for name in ('FMJJ_WECHAT_SESSION_ENDPOINT', 'FMJJ_WECHAT_SESSION_CAPABILITY', 'SSLKEYLOGFILE'):
        environment.pop(name, None)
    return subprocess.Popen(argv, cwd=str(root), env=environment, shell=False,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


class WechatVideoController:
    def __init__(self, *, process_factory=None, downloader=None, clock=None, platform=None):
        self._factory = process_factory
        self._downloader = downloader or download_video
        self._clock = clock or time.monotonic
        self._platform = os.name if platform is None else platform
        self._lock, self._pipe_lock = threading.RLock(), threading.Lock()
        self._stop, self._download_stop = threading.Event(), threading.Event()
        self._process = None
        self._items = {}
        self._state, self._message = 'idle', _MESSAGES['idle']
        self._busy = self._download_busy = False
        self._proxy_enabled = False
        self._cleanup_ok, self._cleanup_failed = True, False
        self._recovery_required = False
        self._deadline = 0
        self._diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)
        self._started_at = None
        self._download_progress, self._download_message = 0, ''

    def status(self):
        with self._lock:
            return dict(state=self._state, message=self._message, busy=self._busy,
                        cleanup_ok=self._cleanup_ok, cleanup_failed=self._cleanup_failed,
                        recovery_required=self._recovery_required,
                        proxy_enabled=self._proxy_enabled,
                        diagnostics=dict(self._diagnostics), diagnostic_message=self._diagnostic_message(),
                        remaining_seconds=max(0, int(self._deadline - self._clock())) if self._busy and self._state != 'restoring' else 0,
                        download_busy=self._download_busy, download_progress=self._download_progress,
                        download_message=self._download_message)

    def _diagnostic_message(self):
        if self._started_at is None or self._state in ('idle', 'starting', 'restoring', 'error'):
            return ''
        d = self._diagnostics
        pending = sum(v.get('metadata_status') != 'complete' for v in self._items.values())
        if d['valid_media'] and not pending:
            return ('已识别视频名称与下载信息' if self._items else
                    '已捕获媒体地址，尚无可展示的视频信息')
        prefix = '本轮已结束；' if not self._busy and self._state in ('expired', 'cancelled') else ''
        if pending:
            prefix += f'列表中 {pending} 条名称或作者未补全；'
        def describe(message):
            return prefix + message
        if not pending and self._busy and self._clock() - self._started_at < 8:
            return ''
        if not self._proxy_enabled:
            if pending:
                return describe('当前仅监听本地缓存，缓存不提供名称与作者')
            if d['cache_errors']:
                return describe('尚未识别视频；本地视频缓存部分不可读，请播放另一条视频后重试')
            if d['cache_scans']:
                return describe('已检查本地视频缓存，尚未识别视频；请在电脑微信打开并播放视频号视频')
            return describe('本地视频缓存监听尚未就绪')
        if d['stale_callback']:
            return describe('当前视频窗口仍在使用上一轮页面；请关闭视频窗口后重新打开内容')
        # Page events travel on separate requests and can arrive out of order.
        # Describe the furthest proven stage, never assume all earlier pings arrived.
        # Cache media do not prove that this round's page observer is running.
        if d['bridge_invoke'] or d['media_callbacks']:
            return describe('已收到视频号页面信息，但尚缺少名称或作者；请打开另一条视频重试'
                            if pending else '已收到视频号信息，但尚未识别到可下载的视频')
        if d['bridge_ready']:
            return describe('视频号页面已就绪，尚未收到视频信息；请打开另一条视频')
        if d['page_ready']:
            return describe('视频号页面已运行，尚未收到可补全名称与作者的视频信息')
        if d['html_injected']:
            return describe('已处理视频号页面，尚未收到页面脚本响应')
        if d['video_connects'] and d['client_tls']:
            return describe('尚未加载新的可识别页面；请关闭视频窗口后重新打开内容')
        if d['video_connects'] and d['upstream_tls']:
            return describe('微信尚未完成安全连接，当前版本可能不兼容此代理方式')
        if d['video_connects']:
            return describe('视频号服务器连接尚未完成，请检查网络是否可用')
        if d['proxy_connections']:
            return describe('尚未收到视频号页面连接；请关闭视频窗口后重新打开内容')
        if d['cache_scans']:
            if d['cache_errors']:
                return describe('本地视频缓存部分不可读，代理未收到视频号页面连接')
            return describe('已检查本地视频缓存，代理未收到视频号页面连接')
        return describe('尚未收到视频号页面连接；当前微信可能未使用系统代理')

    def items(self):
        with self._lock:
            return [dict(id=v['id'], title=v['title'], author=v['author'], size=v['size'],
                         duration=v['duration'], status=v.get('status', '待下载'),
                         metadata_status=v.get('metadata_status', 'missing'),
                         metadata_source=v.get('metadata_source', v.get('source', 'bridge')),
                         downloadable=not v.get('decode_key') or cipher_available())
                    for v in self._items.values()]

    def _set(self, state, message=None):
        default = _PROXY_MESSAGES.get(state, _MESSAGES[state]) if self._proxy_enabled else _MESSAGES[state]
        self._state, self._message = state, message or default

    def start(self, *, consent=False, proxy_enabled=False):
        with self._lock:
            if self._busy or self._download_busy or self._recovery_required or not self._cleanup_ok:
                return self.status()
            if consent is not True:
                self._set('error', '请先确认本次视频缓存监听说明')
                return self.status()
            if type(proxy_enabled) is not bool:
                self._set('error', '视频捕获方式无效，请重新选择')
                return self.status()
            if self._platform != 'nt':
                self._set('error', '视频捕获只支持 Windows 桌面端')
                return self.status()
            self._stop.clear()
            self._proxy_enabled = proxy_enabled
            self._busy, self._cleanup_ok, self._cleanup_failed = True, True, False
            self._deadline = self._clock() + 120
            self._started_at = self._clock()
            self._diagnostics = dict.fromkeys(DIAGNOSTIC_STAGES, 0)
            self._set('starting')
            try:
                threading.Thread(target=self._run, daemon=True, name='wechat-video-capture').start()
            except Exception:
                self._busy = False
                self._set('error')
            return self.status()

    def stop(self):
        with self._lock:
            if self._busy:
                self._stop.set()
                self._set('restoring')
            return self.status()

    def clear(self):
        with self._lock:
            if self._busy or self._download_busy:
                return False
            self._items.clear()
            return True

    def _send(self, process, data):
        try:
            with self._pipe_lock:
                process.stdin.write((json.dumps(data) + '\n').encode('ascii'))
                process.stdin.flush()
            return True
        except Exception:
            return False

    @staticmethod
    def _read(process, events):
        try:
            while True:
                line = process.stdout.readline(65537)
                if not line:
                    break
                if len(line) > 65536 or not line.endswith(b'\n'):
                    events.put(None)
                    while line and not line.endswith(b'\n'):
                        line = process.stdout.readline(65537)
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError
                    events.put(event)
                except (ValueError, UnicodeError, RecursionError):
                    events.put(None)
        finally:
            events.put({'state': 'eof'})

    def _add(self, item):
        if (not isinstance(item, dict) or not re.fullmatch(r'[a-f0-9]{20}', str(item.get('id', '')))
                or any(not isinstance(item.get(k), str) or len(item[k]) > 160 for k in ('title', 'author'))):
            raise ValueError
        value = media_url(item.get('url'))
        seed = item.get('decode_key', '')
        if not isinstance(seed, str) or (seed and (not re.fullmatch(r'[0-9]{1,20}', seed) or int(seed) >= 2**64)):
            raise ValueError
        source = item.get('source', 'bridge')
        if source not in ('bridge', 'cache'):
            raise ValueError
        metadata_source = item.get('metadata_source', source)
        if metadata_source not in ('bridge', 'page', 'network', 'cache'):
            raise ValueError
        if item.get('metadata_status', 'missing') not in ('complete', 'partial', 'missing'):
            raise ValueError
        object_key = item.get('object_key', item['id'] if source == 'bridge' else '')
        if not isinstance(object_key, str) or (object_key and not re.fullmatch(r'[a-f0-9]{20}', object_key)):
            raise ValueError
        identity = media_identity(value, seed)
        with self._lock:
            def same_object(record):
                return (record.get('decode_key', '') == seed
                        and (record.get('media_identity')
                             or media_identity(record['url'], record['decode_key'])) == identity
                        and not (object_key and record.get('object_key')
                                 and object_key != record['object_key']))

            media_matches = [v for v in self._items.values()
                             if same_object(v) and (v.get('media_identity')
                                 or media_identity(v['url'], v['decode_key'])) == identity]
            ambiguous = (not object_key and len({v['object_key'] for v in media_matches
                                                 if v.get('object_key')}) > 1)

            def compatible(record):
                return same_object(record) and not (ambiguous and record.get('object_key'))

            previous = self._items.get(item['id'])
            if previous is not None and not compatible(previous):
                previous = None
            if previous is None:
                previous = next((v for v in self._items.values()
                                 if v.get('source_ids', {}).get(source) == item['id']
                                 and compatible(v)), None)
            if previous is None:
                # Exact signatures and validated encfilekey/seed identities can
                # enrich a cache row. Never merge distinct known object IDs.
                # Reposts can share media bytes. Anonymous metadata must not
                # choose an arbitrary author among different known posts.
                candidates = [v for v in media_matches if compatible(v)]
                previous = next((v for v in candidates
                                 if object_key and v.get('object_key') == object_key), None)
                if previous is None:
                    previous = next(iter(candidates), None)
            if previous is None and len(self._items) >= MAX_ITEMS:
                return
            size, duration = item.get('size', 0), item.get('duration', 0)
            if (type(size) is not int or not 0 <= size <= 10**12
                    or type(duration) not in (int, float) or not 0 <= duration <= 10**12):
                raise ValueError
            source_ids = dict(previous.get('source_ids', {})) if previous else {}
            source_ids[source] = item['id']
            identifier = previous['id'] if previous else item['id']
            if previous is None and identifier in self._items:
                # A platform ID (or URL-derived ID) can recur with a different
                # decoding seed. Keep both rows, including the old selection
                # and download status; never overwrite through the dict key.
                for collision in range(MAX_ITEMS + 1):
                    identifier = hashlib.sha256(json.dumps(
                        [item['id'], identity, object_key, collision],
                        separators=(',', ':')).encode('ascii')).hexdigest()[:20]
                    if identifier not in self._items:
                        break
                else:
                    return
            generic = ('', '视频号视频', '视频号视频（缓存捕获）')
            current = dict(previous) if previous else {}
            meaningful = item['title'].strip() not in generic or bool(item['author'].strip())
            for name, incoming in (('title', item['title']), ('author', item['author']),
                                   ('size', size), ('duration', duration)):
                if name == 'title':
                    if incoming.strip() not in generic or not current.get(name):
                        current[name] = incoming
                elif incoming or name not in current:
                    current[name] = incoming
            keep_richer = previous and previous.get('source') == 'bridge' and source == 'cache'
            if not keep_richer:
                current.update(url=value, decode_key=seed, media_identity=identity)
            if meaningful or not previous:
                current['metadata_source'] = metadata_source
            named = current.get('title', '').strip() not in generic
            attributed = bool(current.get('author', '').strip())
            current.update(id=identifier, source_ids=source_ids,
                           source='bridge' if source == 'bridge' or (previous and previous.get('source') == 'bridge') else 'cache',
                           object_key=object_key or current.get('object_key', ''),
                           metadata_status='complete' if named and attributed else 'partial' if named or attributed else 'missing',
                           status=previous.get('status', '待下载') if previous else '待下载')
            self._items[identifier] = current

    def _run(self):
        process = terminal = None
        malformed, sent_command = False, None
        try:
            process = (self._factory() if self._factory is not None else
                       _spawn_worker(proxy_enabled=self._proxy_enabled))
            with self._lock:
                self._process = process
                self._cleanup_ok = False
            events = queue.Queue(maxsize=256)
            threading.Thread(target=self._read, args=(process, events), daemon=True, name='wechat-video-events').start()
            if not self._send(process, {'command': 'start', 'timeout': 120,
                                        'proxy_enabled': self._proxy_enabled}):
                self._stop.set()
            shared_deadline = getattr(process, 'capture_deadline', None)
            if type(shared_deadline) in (int, float):
                with self._lock:
                    self._deadline = shared_deadline
            while True:
                expired = (self._state in ('starting', 'detecting')
                           and self._clock() >= self._deadline)
                command = ('stop' if self._stop.is_set() or malformed else
                           'finish' if expired and self._proxy_enabled else
                           'stop' if expired else None)
                if command and (sent_command is None
                                or command == 'stop' and sent_command == 'finish'):
                    with self._lock:
                        self._set('restoring')
                    self._send(process, {'command': command})
                    sent_command = command
                try:
                    event = events.get(timeout=0.15)
                except queue.Empty:
                    continue
                if event is None:
                    malformed = True
                    continue
                if 'diagnostics' in event:
                    diagnostic = event['diagnostics']
                    if (not isinstance(diagnostic, dict) or set(diagnostic) != DIAGNOSTIC_STAGES
                            or any(type(v) is not int or not 0 <= v <= 1000000 for v in diagnostic.values())):
                        malformed = True
                        continue
                    with self._lock:
                        self._diagnostics = dict(diagnostic)
                state = event.get('state')
                if state == 'eof':
                    break
                if terminal is not None or state not in _MESSAGES or state == 'idle':
                    malformed = True
                    continue
                if state in ('cancelled', 'expired', 'error'):
                    if event.get('cleanup_ok') is not True:
                        malformed = True
                    else:
                        terminal = event
                    continue
                if 'video' in event:
                    if state != 'detecting':
                        malformed = True
                    else:
                        try:
                            self._add(event['video'])
                        except (ValueError, VideoError):
                            malformed = True
                with self._lock:
                    if state == 'restoring':
                        self._cleanup_failed = event.get('cleanup_failed') is True
                        self._set(state)
                    elif sent_command is None:
                        self._set(state)
            with self._lock:
                if not terminal:
                    self._cleanup_failed = self._recovery_required = True
                    self._set('error', '捕获进程意外结束，无法确认还原；请检查系统代理与临时视频证书'
                              if self._proxy_enabled else '捕获进程意外结束，无法确认缓存监听已停止')
                else:
                    # The final record is only a candidate until process exit
                    # and our pipes have also been confirmed below.
                    self._set('restoring')
        except Exception:
            with self._lock:
                if process is not None:
                    self._cleanup_ok = False
                    self._cleanup_failed = self._recovery_required = True
                self._set('error', ('捕获中断，请检查系统网络设置' if self._proxy_enabled
                                   else '捕获中断，无法确认缓存监听已停止')
                          if process else '无法启动视频捕获进程')
        finally:
            stopped, pipes_closed, exit_code = process is None, True, None
            if process is not None:
                try:
                    process.stdin.close()  # EOF asks the independent child to restore.
                except BaseException:
                    pipes_closed = False
                try:
                    exit_code = process.wait(timeout=3)
                    stopped = type(exit_code) is int
                except BaseException:
                    pass  # Never terminate a worker which may still own a lease.
                try:
                    process.stdout.close()
                except BaseException:
                    pipes_closed = False
            with self._lock:
                self._busy = False
                if stopped and pipes_closed:
                    self._process = None
                    if process is not None:
                        clean = (terminal is not None and not malformed
                                 and exit_code == int(terminal['state'] == 'error'))
                        self._cleanup_ok = clean
                        self._cleanup_failed = self._recovery_required = not clean
                        if clean:
                            self._set(terminal['state'], _ERRORS.get(terminal.get('code')))
                        else:
                            self._set('error', '捕获终态未通过校验，请检查系统网络设置' if self._proxy_enabled
                                      else '捕获终态未通过校验，无法开始新一轮缓存监听')
                else:
                    # Keep ownership and reject another capture round until
                    # process exit is known; the worker may own a proxy lease.
                    self._process = process
                    self._cleanup_ok = False
                    self._cleanup_failed = self._recovery_required = True
                    self._set('error', '捕获进程停止未确认，请检查系统网络设置' if self._proxy_enabled
                              else '捕获进程停止未确认，无法开始新一轮缓存监听')

    @staticmethod
    def output_dir():
        from toolbox.wechat_library import current_export_dir
        return str(Path(current_export_dir()) / '视频号')

    def open_output_dir(self):
        directory = Path(self.output_dir())
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(str(directory))

    def download(self, ids, output_dir=None, on_event=None):
        with self._lock:
            if (self._download_busy or self._recovery_required or self._cleanup_failed
                    or self._state in ('starting', 'restoring')
                    or (self._busy and self._state != 'detecting')
                    or (not self._busy and not self._cleanup_ok)
                    or not isinstance(ids, (list, tuple))):
                return False
            selected = [dict(v) for key, v in self._items.items() if key in ids]
            if not selected:
                return False
            self._download_busy = True
            self._download_stop.clear()
            self._download_progress, self._download_message = 0, '正在准备视频下载'
        def run():
            from toolbox.utils import sanitize_filename
            def event(name, *args):
                if on_event:
                    try:
                        on_event(name, *args)
                    except Exception:
                        pass
            done, failed, last_error = 0, 0, ''
            try:
                target = output_dir or self.output_dir()
                event('plan', 'serial', len(selected), 1)
                for index, item in enumerate(selected):
                    if self._download_stop.is_set():
                        break
                    name = item['title']
                    event('start', name)
                    with self._lock:
                        self._items[item['id']]['status'] = '下载中'
                    def progress(received, total):
                        event('bytes', name, received, total)
                        with self._lock:
                            self._download_progress = min(100, int(100 * (index + received / total) / len(selected))) if total else None
                            self._download_message = f'正在下载 {index + 1}/{len(selected)}'
                    try:
                        stem = sanitize_filename((item['author'] + ' - ' if item['author'] else '') + item['title'], max_len=100) + '_' + item['id'][:8]
                        self._downloader(item, target, stem, cancelled=self._download_stop.is_set, progress=progress)
                        done += 1
                        status = '已下载'
                        event('done', name, True)
                    except Exception as error:
                        failed += 1
                        status = '已停止' if self._download_stop.is_set() else '下载失败'
                        last_error = str(error) if isinstance(error, VideoError) else '视频下载失败，请重新捕获后重试'
                        with self._lock:
                            self._download_message = last_error
                        event('done', name, False)
                    with self._lock:
                        self._items[item['id']]['status'] = status
                with self._lock:
                    self._download_progress = 100 if not self._download_stop.is_set() else self._download_progress
                    self._download_message = ('已停止；' if self._download_stop.is_set() else '') + f'完成 {done} 条，失败 {failed} 条'
                    if last_error:
                        self._download_message += '；' + last_error
            except Exception:
                with self._lock:
                    self._download_message = '无法准备下载目录，请检查导出位置'
            finally:
                with self._lock:
                    self._download_busy = False
        try:
            threading.Thread(target=run, daemon=True, name='wechat-video-download').start()
            return True
        except Exception:
            with self._lock:
                self._download_busy = False
            return False

    def cancel_download(self):
        self._download_stop.set()


_controller = None
_controller_lock = threading.Lock()


def get_controller():
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = WechatVideoController()
            atexit.register(_controller.stop)
            atexit.register(_controller.cancel_download)
        return _controller

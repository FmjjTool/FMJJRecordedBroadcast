"""L3 single desktop entry for video cache or a shared WeChat proxy round.

This module only composes the existing owners. It never handles account data,
network leases, captured media or downloads. Reading remains lazy and its own
controller remains the only installer of the short-lived reading session.
"""
from __future__ import annotations

import atexit
import threading

_DIAGNOSTIC_FIELDS = (
    'proxy_connections', 'connect_requests', 'wechat_connects',
    'upstream_tls', 'client_tls', 'http_requests',
    'observer_disabled', 'valid_candidates',
)
_STATES = frozenset(('idle', 'starting', 'detecting', 'restoring',
                     'succeeded', 'cancelled', 'expired', 'error'))
_CACHE_MESSAGES = {
    'idle': '尚未开始检测', 'starting': '正在准备视频缓存监听',
    'detecting': '正在监听本地视频缓存，请在电脑微信打开并播放视频号视频',
    'restoring': '正在停止视频缓存监听，请稍候',
    'cancelled': '已停止本次视频缓存监听',
    'expired': '本轮视频缓存监听已结束', 'error': '视频缓存监听未完成，请重试',
}
_PROXY_MESSAGES = {
    'starting': '正在准备微信统一检测',
    'detecting': '统一代理已开启，请在电脑微信新打开并播放内容；识别文章后仍继续捕获视频，点击结束检测后使用阅读信息',
    'restoring': '正在还原临时网络设置，请勿强制退出',
    'succeeded': '已识别公众号阅读信息，本轮统一检测已结束；已捕获视频可继续下载',
    'cancelled': '已停止统一检测并还原临时网络设置',
    'expired': '本轮微信统一检测已结束，临时网络设置已还原',
    'error': '微信统一检测未完成，请重试',
}


def _video_controller():
    from toolbox.wechat_video import get_controller
    return get_controller()


def _reading_controller():
    from toolbox.wechat_detection import get_detector
    return get_detector()


def _idle():
    return dict(state='idle', busy=False, cleanup_ok=True, cleanup_failed=False,
                recovery_required=False, remaining_seconds=0, message='',
                diagnostics=dict.fromkeys(_DIAGNOSTIC_FIELDS, 0), download_busy=False)


class WechatCaptureController:
    """Non-blocking composition advanced by the single entry's status polling."""

    def __init__(self, *, video=None, reading=None, video_factory=None, reading_factory=None):
        self._video = video
        self._reading = reading
        self._video_factory = video_factory or _video_controller
        self._reading_factory = reading_factory or _reading_controller
        self._lock = threading.RLock()
        self._last = {'video': _idle(), 'reading': _idle()}
        self._round = False
        self._owned_video = self._owned_reading = False
        self._pending_reading = self._stopping = self._user_stopped = False
        self._proxy_enabled = False
        self._fault = False
        self._failure = ''
        self._stop_sent = set()
        self._final = None

    def _owner(self, kind):
        name = '_' + kind
        owner = getattr(self, name)
        if owner is None:
            owner = getattr(self, name + '_factory')()
            setattr(self, name, owner)
        return owner

    def _snapshot(self, kind):
        try:
            raw = self._owner(kind).status()
            if (not isinstance(raw, dict) or raw.get('state') not in _STATES
                    or any(type(raw.get(k)) is not bool for k in ('busy', 'cleanup_ok'))
                    or any(type(raw.get(k, False)) is not bool
                           for k in ('cleanup_failed', 'recovery_required', 'download_busy'))
                    or type(raw.get('remaining_seconds', 0)) is not int
                    or not 0 <= raw.get('remaining_seconds', 0) <= 120
                    or not isinstance(raw.get('message', ''), str)):
                raise ValueError
            result = {k: raw.get(k, False) for k in
                      ('busy', 'cleanup_ok', 'cleanup_failed', 'recovery_required', 'download_busy')}
            result.update(state=raw['state'], remaining_seconds=raw.get('remaining_seconds', 0),
                          message=raw.get('message', '')[:400],
                          diagnostics=dict.fromkeys(_DIAGNOSTIC_FIELDS, 0))
            if kind == 'reading':
                diagnostic = raw.get('diagnostics')
                if (not isinstance(diagnostic, dict) or set(diagnostic) != set(_DIAGNOSTIC_FIELDS)
                        or any(type(n) is not int or not 0 <= n <= 1000000
                               for n in diagnostic.values())):
                    raise ValueError
                result['diagnostics'] = dict(diagnostic)
            self._last[kind] = result
        except Exception:
            # A status failure cannot attest that a launched owner restored its state.
            self._fault = True
            result = dict(self._last[kind])
            result.update(cleanup_ok=False, cleanup_failed=True, recovery_required=True)
            self._last[kind] = result
        return dict(result)

    def _stop_owners(self, *, retry=False):
        self._pending_reading = False
        self._stopping = True
        for kind in ('video', 'reading'):
            if not getattr(self, '_owned_' + kind) or (kind in self._stop_sent and not retry):
                continue
            self._stop_sent.add(kind)
            try:
                self._owner(kind).stop()
            except Exception:
                self._fault = True
                self._last[kind].update(cleanup_ok=False, cleanup_failed=True, recovery_required=True)

    def _advance(self, video, reading):
        if self._fault:
            self._stop_owners()
        elif self._pending_reading and not self._stopping:
            if video['busy'] and video['state'] == 'detecting':
                self._pending_reading = False
                try:
                    owner = self._owner('reading')
                    self._owned_reading = True
                    self._last['reading'] = {**_idle(), 'state': 'starting',
                                             'busy': True, 'cleanup_ok': False}
                    owner.start(consent=True)
                    reading = self._snapshot('reading')
                except Exception:
                    self._failure = '公众号检测未能开始，正在结束本轮统一检测'
                    self._stop_owners()
            elif not video['busy']:
                self._pending_reading = False
        if self._owned_reading and reading is not None and not reading['busy']:
            if reading['state'] in ('error', 'idle'):
                self._failure = reading['message'] or '公众号检测未能开始，本轮统一检测已结束'
                self._stop_owners()
            elif reading['state'] in ('cancelled', 'expired'):
                self._stop_owners()
        if self._stopping:
            video = self._snapshot('video')
            if self._owned_reading:
                reading = self._snapshot('reading')
        return video, reading

    def _result(self, video, reading=None):
        owners = [video] + ([reading] if reading is not None else [])
        busy = any(owner['busy'] for owner in owners)
        failed = self._fault or any(owner['cleanup_failed'] for owner in owners)
        recovery = self._fault or any(owner['recovery_required'] for owner in owners)
        clean = (not busy and not failed and not recovery
                 and all(owner['cleanup_ok'] for owner in owners))
        ready = bool(reading and reading['state'] == 'succeeded' and clean)
        if busy:
            if (self._stopping or any(owner['state'] == 'restoring' for owner in owners)
                    or (reading is not None and any(not owner['busy'] for owner in owners))):
                state = 'restoring'
            elif any(owner['state'] == 'starting' for owner in owners):
                state = 'starting'
            else:
                state = 'detecting'
        elif self._fault or self._failure or not clean:
            state = 'error'
        elif ready:
            state = 'succeeded'
        elif reading and reading['state'] in ('expired', 'error'):
            state = reading['state']
        elif self._user_stopped:
            state = 'cancelled'
        else:
            state = reading['state'] if reading else video['state']
            if state not in ('idle', 'cancelled', 'expired', 'error'):
                state = 'error'
        message = (_PROXY_MESSAGES if self._proxy_enabled else _CACHE_MESSAGES).get(state, '')
        if self._fault:
            message = ('暂时无法确认微信检测状态，请检查系统代理及临时证书后重新启动程序'
                       if self._proxy_enabled else
                       '暂时无法确认视频缓存监听状态，请检查后台监听后重新启动程序')
        elif self._failure:
            message = self._failure
        elif state == 'error':
            source = reading if reading and reading['state'] == 'error' else video
            message = source['message'] or message
        return dict(state=state, busy=busy, cleanup_ok=clean, cleanup_failed=bool(failed),
                    recovery_required=bool(recovery), remaining_seconds=(
                        min(owner['remaining_seconds'] for owner in owners if owner['busy'])
                        if busy and state in ('starting', 'detecting') else 0),
                    message=message, diagnostics=dict(reading['diagnostics']) if reading else
                    dict.fromkeys(_DIAGNOSTIC_FIELDS, 0), proxy_enabled=self._proxy_enabled,
                    session_ready=ready, download_busy=video['download_busy'])

    def status(self):
        with self._lock:
            video = self._snapshot('video')
            if not self._round:
                if (self._final is not None and not video['busy'] and video['cleanup_ok']
                        and not video['cleanup_failed'] and not video['recovery_required']
                        and not self._fault):
                    return {**self._final, 'diagnostics': dict(self._final['diagnostics']),
                            'download_busy': video['download_busy']}
                return self._result(video)
            reading = self._snapshot('reading') if self._owned_reading else None
            video, reading = self._advance(video, reading)
            result = self._result(video, reading)
            if not result['busy'] and result['cleanup_ok']:
                self._round = False
                self._final = {**result, 'diagnostics': dict(result['diagnostics'])}
            return result

    def start(self, *, consent=False, proxy_enabled=False):
        with self._lock:
            current = self.status()
            # A rejected new attempt must not re-emit an earlier round's ready event.
            current['session_ready'] = False
            if self._final is not None:
                self._final['session_ready'] = False
            if (current['busy'] or not current['cleanup_ok'] or current['recovery_required']
                    or current['download_busy']):
                return current
            if consent is not True or type(proxy_enabled) is not bool:
                self._final = {**current, 'state': 'error',
                               'message': '请确认本次监听说明并选择有效的检测方式'}
                return {**self._final, 'diagnostics': dict(self._final['diagnostics'])}
            self._proxy_enabled = proxy_enabled
            if proxy_enabled:
                # status()/construction do not authenticate or install a reading session.
                # Do this before joining the hub, so a legacy reading round stays unowned.
                reading = self._snapshot('reading')
                if self._fault:
                    return self.status()
                if (reading['busy'] or not reading['cleanup_ok']
                        or reading['cleanup_failed'] or reading['recovery_required']):
                    self._final = {**current, 'state': 'error', 'proxy_enabled': True,
                                   'message': '已有公众号检测尚未结束或完成还原，本轮统一检测未开始'}
                    return {**self._final, 'diagnostics': dict(self._final['diagnostics'])}
            self._round = self._owned_video = True
            self._owned_reading = self._stopping = self._user_stopped = False
            self._pending_reading = proxy_enabled
            self._failure, self._final = '', None
            self._stop_sent.clear()
            self._last['video'] = {**_idle(), 'state': 'starting', 'busy': True, 'cleanup_ok': False}
            try:
                self._owner('video').start(consent=True, proxy_enabled=proxy_enabled)
            except Exception:
                self._failure = '视频监听未能开始，正在结束本轮检测'
                self._stop_owners()
            return self.status()

    def stop(self):
        with self._lock:
            if self._round:
                self._user_stopped = True
                self._stop_owners(retry=True)
            return self.status()

    def finish(self):
        """User completion keeps a candidate; shutdown/failed status use stop."""
        with self._lock:
            if self._round:
                self._pending_reading = False
                self._stopping = True
                self._user_stopped = True
                if self._owned_reading and not self._fault:
                    try:
                        self._owner('reading').finish()
                    except Exception:
                        self._fault = True
                        self._stop_owners()
                else:
                    self._stop_owners()
            return self.status()


_controller = None
_controller_lock = threading.Lock()


def get_controller():
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = WechatCaptureController()
            atexit.register(_controller.stop)
        return _controller

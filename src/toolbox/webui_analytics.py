"""Qt-free statistics use cases: bounded days, one active run and per-day receipts."""
from __future__ import annotations

from datetime import date, timedelta
import json
import threading
import time

from toolbox.output_privacy import json_bytes, public_payload
from toolbox.webwiki import analytics, analytics_store

_RUN_LOCK = threading.Lock()
MAX_SECONDS = 180.0


def request(payload):
    if type(payload) is not dict:
        raise ValueError('统计请求格式无效，请重新选择')
    mode = payload.get('mode')
    keys = {'scope', 'mode', 'confirmed'} | ({'date'} if mode == 'date' else set())
    if set(payload) != keys or payload.get('confirmed') is not True or type(mode) is not str or mode not in {'today','date','recent7'}:
        raise ValueError('请确认统计口径与采集日期')
    try:
        scope = analytics.validate_scope(payload['scope'])
    except analytics.AnalyticsError:
        raise ValueError('统计口径无效，请重新选择') from None
    today = analytics.today()
    if mode == 'date':
        try:
            days = (analytics.validate_date(payload['date'], base=today),)
        except analytics.AnalyticsError:
            raise ValueError('统计日期须为今天或近90天内的有效日期') from None
    elif mode == 'today':
        days = (today,)
    else:
        base = date.fromisoformat(today)
        days = tuple((base-timedelta(days=index)).isoformat() for index in range(1,8))
    return {'scope':scope, 'mode':mode, 'days':days}


def _public_output(value):
    try:
        return json.loads(json_bytes(public_payload(value)))
    except Exception:
        raise ValueError() from None


def _public_receipt(value):
    def controls(receipt):
        if (type(receipt) is not dict or len(receipt) > 32
                or any(type(key) is not str for key in receipt)):
            raise ValueError()
        fields = ('version', 'scope', 'mode', 'status', 'requested', 'saved',
                  'failed', 'needs_review', 'cancelled')
        header = tuple(receipt[key] for key in fields)
        if (type(header[0]) is not int or header[0] != 1
                or any(type(item) is not str for item in header[1:4])
                or any(type(item) is not int for item in header[4:])
                or not 1 <= header[4] <= 7
                or any(not 0 <= item <= header[4] for item in header[5:])):
            raise ValueError()
        rows = receipt['results']
        if type(rows) is not list or len(rows) != header[4]:
            raise ValueError()
        detail = []
        for row in rows:
            if (type(row) is not dict or len(row) > 32
                    or any(type(key) is not str for key in row)):
                raise ValueError()
            identity = tuple(row[key] for key in ('date', 'scope', 'status', 'verified'))
            if (any(type(item) is not str for item in identity[:3])
                    or type(identity[3]) is not bool):
                raise ValueError()
            detail.append(identity)
        return header, tuple(detail)

    try:
        expected = controls(value)
        output = _public_output(value)
        if controls(output) != expected:
            raise ValueError()
        return output
    except Exception:
        raise ValueError() from None


def overview(query):
    if type(query) is not dict or set(query)-{'scope'}:
        raise ValueError('统计查询格式无效')
    scope = query.get('scope')
    if scope is not None:
        try: analytics.validate_scope(scope)
        except analytics.AnalyticsError:
            raise ValueError('统计口径无效，请重新选择') from None
    return _public_output(analytics.overview_ro(scope))


class Reservation:
    def __init__(self, selected):
        if not _RUN_LOCK.acquire(blocking=False):
            raise ValueError('已有统计采集正在进行，请等待结束后重新确认')
        self.selected = selected
        self.lock = threading.Lock()
        self.started = self.closed = False

    def abort(self):
        # An admission exception may occur after worker creation. Either the
        # worker already owns the reservation, or it will refuse before I/O.
        with self.lock:
            if not self.started and not self.closed:
                self.closed = True
                _RUN_LOCK.release()

    def run(self, on_log=None, is_cancelled=None):
        with self.lock:
            if self.closed or self.started:
                raise ValueError('本次统计任务已失效，请重新确认')
            self.started = True
        try:
            result = _execute(self.selected, on_log, is_cancelled)
        finally:
            with self.lock:
                if not self.closed:
                    self.closed = True
                    _RUN_LOCK.release()
        return _public_receipt(result)


def reserve(payload):
    return Reservation(request(payload))


def collect(payload, on_log=None, is_cancelled=None):
    return reserve(payload).run(on_log, is_cancelled)


def _execute(selected, on_log, is_cancelled):
    results, deadline = [], time.monotonic()+MAX_SECONDS
    scope, days = selected['scope'], selected['days']
    stopped = False
    def cancelled():
        return bool(is_cancelled and is_cancelled()) or time.monotonic() >= deadline
    try:
        with analytics_store.configuration() as context:
            # Keep the original settings pinned throughout the bounded run.
            # Credentials are opened by the existing read-only owner per day.
            analytics.api_url(context)
            for day in days:
                if stopped or cancelled():
                    results.append({'date':day,'scope':scope,'status':'cancelled' if cancelled() else 'not_started','verified':False})
                    continue
                try:
                    row = analytics.collect(scope,day,on_log,is_cancelled=cancelled,context=context)
                    results.append({'date':day,'scope':scope,'status':'saved','verified':True,
                        'visitors':row['visitors'],'sessions':row['sessions'],
                        'pageviews':row['pageviews'],'online':row['online']})
                except analytics.AnalyticsError as error:
                    status = 'cancelled' if error.code == 'cancelled' else 'failed'
                    results.append({'date':day,'scope':scope,'status':status,'verified':False,
                                    'message':analytics._log_text(str(error))})
                    stopped = bool(error.stop_batch)
                except (analytics.StorageError,analytics_store.AnalyticsStoreError) as error:
                    results.append({'date':day,'scope':scope,
                        'status':'needs_review' if getattr(error,'unknown',False) else 'failed',
                        'verified':False,'message':analytics._log_text(str(error))})
                    stopped = True
    except Exception as error:
        # Setup or close failure must never erase verified earlier days. A
        # close failure marks the last attempted day uncertain for review.
        if results and results[-1]['status']=='saved':
            results[-1].update(status='needs_review',verified=False,message='采集会话未完整核对，请刷新历史核对')
        while len(results)<len(days):
            results.append({'date':days[len(results)],'scope':scope,'status':'not_started',
                'verified':False,'message':(analytics._log_text(str(error))
                    if isinstance(error,(analytics.AnalyticsError,analytics_store.AnalyticsStoreError))
                    else '采集会话未完整结束，请刷新同口径历史后核对')})
    saved = sum(row['status']=='saved' and row['verified'] for row in results)
    review = sum(row['status']=='needs_review' for row in results)
    failed = sum(row['status']=='failed' for row in results)
    cancelled_count = sum(row['status']=='cancelled' for row in results)
    state = ('verified' if saved==len(days) else 'needs_review' if review
             else 'cancelled' if cancelled_count else 'partial' if saved else 'failed')
    return {'version':1,'scope':scope,'mode':selected['mode'],'status':state,
        'requested':len(days),'saved':saved,'failed':failed,'needs_review':review,
        'cancelled':cancelled_count,'results':results,
        'summary':f'统计采集已核对 {saved}/{len(days)} 天；已完成的数据保留。'
            + ('部分结果待核对，请刷新同口径历史后确认。' if review else '')}

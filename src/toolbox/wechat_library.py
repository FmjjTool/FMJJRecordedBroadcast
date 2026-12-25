"""公众号资料与文章归档用例（L3，Qt-free）。

桌面与 WebUI 共用，元数据仅经 wechat_store 写入；网络只经平台适配。
同步与导出只读取用户当前获准的阅读会话，固定批次身份，不持久化/刷新登录态；
导出只给同公众号长链附短期参数，图片匿名，认证拒绝不回退。
同一公众号同步和同一导出根目录均有跨进程排他锁。导出不包含请求快照。
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from toolbox import wechat_store as store
from toolbox import output_privacy
from toolbox.durable_io import exclusive_file_lock

STATUS_LABELS = store.STATUS_LABELS
MAX_LINKS = 30
MAX_EXPORT = 200
MAX_INDEX = 50000
_MAX_INDEX_CELL_BYTES = 65536
_MAX_INDEX_BYTES = 8 * 1024 * 1024
FORMATS = ('html', 'docx', 'md', 'pdf')
# “抓取全部”持续读取到平台返回历史末尾，同时保留异常保护上限，
# 防止平台返回不断前进的伪分页时任务无限运行。
MAX_ALL_SYNC_PAGES = 1000


class WechatCancelled(ValueError):
    code = 'Cancelled'


class WechatUserError(ValueError):
    """本用例定义的安全提示，不能装入外部异常文本。"""


def extract_urls(text):
    from platforms.wechat_article import extract_urls as extract
    return extract(str(text or ''))


def current_export_dir():
    from toolbox.config_manager import get_export_subdir, load_convert_config
    cfg = load_convert_config()
    if cfg.get('wechat_use_custom_dir') and cfg.get('wechat_custom_dir'):
        return str(Path(str(cfg['wechat_custom_dir'])).resolve())
    return str(get_export_subdir('wechat'))


def list_accounts(keyword='', sort='', order='', offset=0, limit=200):
    return store.list_accounts(keyword, sort, order, offset, limit)


def save_account(biz, name='', remark=''):
    return store.save_account(biz, name, remark)


def list_articles(biz='', keyword='', date_from='', date_to='', status='', sort='', order='', offset=0, limit=200):
    return store.list_articles(biz, keyword, date_from, date_to, status, sort, order, offset, limit)


def safe_error(exc):
    """不把网络异常的请求 URL、响应体或磁盘绝对路径传到日志/前端。"""
    if isinstance(exc, WechatUserError):
        return str(exc)
    code = getattr(exc, 'code', '')
    if code in ('AuthRequired', 'auth_required'):
        if getattr(exc, 'phase', '') == 'history':
            return '阅读信息已失效或未获平台认可，请重新检测并打开所选公众号文章，完成还原后重试'
        if getattr(exc, 'phase', '') == 'article':
            return '阅读信息已变化或过期，请重新检测后重试'
        return '需要登录，请在登录状态可用后重试'
    if code in ('RateLimited', 'rate_limited'):
        return '请求过于频繁，请稍后重试'
    if code in ('Blocked', 'blocked'):
        # 只消费适配器的固定分类；外部异常原文、响应和任意状态均不回显。
        reason, status = getattr(exc, 'reason', ''), getattr(exc, 'http_status', None)
        reason = reason if type(reason) is str else ''
        if reason == 'http_denied':
            suffix = f'（HTTP {status}）' if type(status) is int and status in (403, 451) else ''
            return f'平台暂时拒绝访问{suffix}，请在微信中检查文章是否可正常阅读后重试'
        if reason == 'redirect':
            suffix = (f'（HTTP {status}）' if type(status) is int
                      and status in (301, 302, 303, 307, 308) else '')
            return f'平台要求验证或返回不受支持的跳转{suffix}，已停止访问，请检查文章后重试'
        if reason == 'verification':
            if getattr(exc, 'phase', '') in ('html', 'article'):
                return '平台要求验证，请在「链接导出」重新粘贴完整的微信分享链接后重试'
            return '平台返回验证或非预期页面，请在微信中检查文章后重试'
        if reason == 'untrusted_target':
            suffix = (f'（HTTP {status}）' if type(status) is int
                      and status in (301, 302, 303, 307, 308) else '')
            return f'平台返回不受支持的访问目标{suffix}，已停止访问，请检查文章后重试'
        if reason == 'private_reflection':
            return '响应中检测到非公开阅读信息，已停止归档，请检查文章后重试'
        if reason == 'redirect_limit':
            return '平台跳转次数过多，已停止访问，请稍后重试'
        return '平台暂时拒绝访问，请稍后重试'
    if code in ('NotFound', 'not_found'):
        if getattr(exc, 'phase', '') == 'image':
            return '图片资源不存在或已失效'
        return '文章不存在或已删除'
    if code in ('NetworkError', 'network_error'):
        return '网络连接失败或请求超时，请检查网络后重试'
    if code in ('ParseChanged', 'parse_changed'):
        if getattr(exc, 'phase', '') == 'image':
            return '图片响应格式或内容可能已变化，请稍后重试'
        return '文章结构可能已变化，请检查链接后重试'
    if code in ('Unsupported', 'unsupported'):
        return '当前文章类型或历史读取方式暂不支持'
    if isinstance(exc, ImportError):
        return '导出组件不可用，请到全局设置检查依赖后重试'
    if isinstance(exc, PermissionError):
        return '导出位置不可写，请选择其他位置后重试'
    if isinstance(exc, WechatCancelled):
        return '已取消'
    return '抓取或导出失败，请检查网络、文章权限及导出位置后重试'


user_error = safe_error


def _check(cancel):
    if cancel and cancel():
        raise WechatCancelled('已取消')


def _progress(callback, done, total, text):
    if callback:
        callback(int(done), int(total), str(text))


def _log(callback, text):
    if callback:
        callback(store.clean_text(text, 700))


def _cooldown(cancel, seconds=1.2):
    deadline = time.monotonic() + seconds
    event = threading.Event()
    while time.monotonic() < deadline:
        _check(cancel)
        event.wait(min(.1, max(0., deadline - time.monotonic())))


def _urls(text) -> dict[str, str]:
    from platforms.wechat_article import extract_article_links
    if len(str(text or '')) > 200000:
        raise WechatUserError('链接文本过长，请分批处理')
    urls = extract_article_links(str(text or ''))
    if not urls:
        raise WechatUserError('未识别到公众号文章链接，请检查后重试')
    if len(urls) > MAX_LINKS:
        raise WechatUserError('单次最多 30 篇文章，请分批处理')
    return urls


def _record(article):
    from platforms.wechat_article import canonical_article_url
    article.url = canonical_article_url(article.url)
    record = {key: getattr(article, key, '') for key in
              ('url', 'title', 'account', 'biz', 'author', 'publish_time')}
    # 对 metadata 中的完整 URL 同样做去敏，正文由平台层清洗。
    for key in ('title', 'account', 'author'):
        record[key] = store.clean_text(record[key], 500 if key == 'title' else 160)
        setattr(article, key, record[key])
    biz = str(record.get('biz') or '')
    url_biz = parse_qs(urlsplit(article.url).query).get('__biz', [''])[0]
    if biz and url_biz and biz != url_biz:
        raise WechatUserError('文章链接与所属公众号不一致，已停止归档')
    record['biz'] = article.biz = biz = store.validate_biz(biz or url_biz) if biz or url_biz else ''
    if biz:
        account = store.save_account(biz, record.get('account') or '', remark=None,
                                     avatar=getattr(article, 'avatar', '') or getattr(article, 'avatar_url', ''))
        record['account'] = article.account = record['account'] or account['name']
    return store.upsert_article(record)[0]


def collect_links(text, on_progress=None, on_log=None, is_cancelled=None):
    from platforms.wechat_article import fetch_article
    urls = _urls(text)
    ok = failed = account_unidentified = account_name_missing = 0
    cancelled = False
    for n, (url, request_url) in enumerate(urls.items(), 1):
        try:
            _check(is_cancelled)
            _progress(on_progress, n - 1, len(urls), f'抓取文章 {n}/{len(urls)}')
            article = fetch_article(request_url)
            _check(is_cancelled)
            _record(article)
            ok += 1
            detail = ''
            if not article.biz:
                account_unidentified += 1
                detail = '（未识别到所属公众号）'
            elif not article.account:
                account_name_missing += 1
                detail = '（公众号名称未识别）'
            _log(on_log, f'[{n}/{len(urls)}] 已归档：{article.title}{detail}')
        except WechatCancelled:
            cancelled = True
            break
        except Exception as exc:
            failed += 1
            key = store.article_id(url)
            if store.get_article(key) is None:
                store.upsert_article({'url': url, 'title': '待重试文章'})
            store.set_status(key, 'failed', safe_error(exc))
            _log(on_log, f'[{n}/{len(urls)}] {safe_error(exc)}')
        try:
            _progress(on_progress, n, len(urls), f'已归档 {ok} 篇，失败 {failed} 篇')
            if n < len(urls):
                _cooldown(is_cancelled)
        except WechatCancelled:
            cancelled = True
            break
    summary = f'{"已取消" if cancelled else "已完成"}：归档 {ok} 篇，失败 {failed} 篇'
    if account_unidentified:
        summary += f'；{account_unidentified} 篇未识别到所属公众号'
    if account_name_missing:
        summary += f'；{account_name_missing} 篇公众号名称未识别'
    return {'ok': ok, 'failed': failed, 'cancelled': cancelled, 'summary': summary,
            'account_unidentified': account_unidentified, 'account_name_missing': account_name_missing}


def sync_account(biz, mode='latest', max_pages=10, on_progress=None, on_log=None, is_cancelled=None):
    from platforms.wechat_article import fetch_history_page
    from wechat_session import get_session, is_current
    biz = store.validate_biz(biz)
    if mode not in ('latest', 'continue', 'all') or not 1 <= int(max_pages) <= 50:
        raise WechatUserError('同步模式或页数范围无效')
    account = store.get_account(biz)
    if not account:
        raise WechatUserError('请先从文章链接识别并保存公众号资料')
    session = get_session()
    if session is None:
        raise WechatUserError('阅读信息尚不可用或已过期，请在统一检测中重新打开目标文章，并等待本轮检测及还原完成')
    if session.biz != biz:
        raise WechatUserError('本轮阅读信息不属于所选公众号，请重新检测并打开所选公众号的文章')
    cursor = int(account.get('cursor') or 0) if mode in ('continue', 'all') else 0
    if mode in ('continue', 'all') and account.get('history_done'):
        return {'ok': 0, 'failed': 0, 'summary': '历史记录已读取完毕，可同步最新文章'}
    digest = hashlib.sha256(biz.encode()).hexdigest()[:20]
    lock = store._path().parent / ('wechat_sync_' + digest + '.lock')
    added = pages = 0
    cancelled = False
    stopped_at_existing = False
    exhausted = False
    page_limit = MAX_ALL_SYNC_PAGES if mode == 'all' else int(max_pages)
    limit_reached = False
    seen_cursors = set()
    with exclusive_file_lock(lock, timeout=0):
        for _ in range(page_limit):
            try:
                _check(is_cancelled)
                if not is_current(session):
                    raise WechatUserError('阅读信息已变化或过期，请重新开始本次同步')
                _progress(on_progress, pages, int(max_pages) if mode != 'all' else 0,
                          f'抓取第 {pages + 1} 页')
                _check(is_cancelled)
                if not is_current(session):
                    raise WechatUserError('阅读信息已变化或过期，请重新开始本次同步')
                page = fetch_history_page(biz, cursor, session)
                _check(is_cancelled)
                if not is_current(session):
                    raise WechatUserError('阅读信息已变化或过期，本次同步已停止')
                records = page.get('articles')
                if not isinstance(records, list) or len(records) > 200:
                    raise WechatUserError('文章列表结构可能已变化，请稍后重试')
                for record in records:
                    _check(is_cancelled)
                    if str(record.get('biz') or '') != biz:
                        raise WechatUserError('返回的公众号与本次目标不一致，已停止同步')
                    if store.has_metadata(record['url']):
                        stopped_at_existing = mode == 'latest'
                        if stopped_at_existing:
                            break
                        continue
                    record = dict(record)
                    if not record.get('account'):
                        record['account'] = account.get('name') or ''
                    store.upsert_article(record)
                    added += 1
                pages += 1
                more = bool(page.get('has_more'))
                next_cursor = int(page.get('next_offset', cursor))
                if more and next_cursor <= cursor:
                    raise WechatUserError('历史分页未前进，已停止同步，请稍后重试')
                exhausted = not more
                if mode in ('continue', 'all'):
                    store.set_cursor(biz, next_cursor, done=exhausted)
                elif not account.get('cursor') and not stopped_at_existing:
                    # 首次最新同步建立继续读取断点；后续最新不覆盖旧的历史断点。
                    store.set_cursor(biz, next_cursor, done=exhausted)
                else:
                    store.touch_sync(biz)
                _log(on_log, f'第 {pages} 页已完成，新增 {added} 篇')
                _progress(on_progress, pages, int(max_pages) if mode != 'all' else 0,
                          f'已读取 {pages} 页，新增 {added} 篇')
                cursor = next_cursor
                if stopped_at_existing or exhausted:
                    break
                if mode == 'all' and next_cursor in seen_cursors:
                    limit_reached = True
                    break
                seen_cursors.add(cursor)
                _cooldown(is_cancelled)
            except WechatCancelled:
                cancelled = True
                break
        else:
            limit_reached = True
    note = ('（遇到已归档文章）' if stopped_at_existing else
            '（已到历史末尾）' if exhausted else
            '（已读取保护上限，可继续抓取）' if limit_reached else
            '（可从断点继续）')
    return {'ok': added, 'failed': 0, 'pages': pages, 'cancelled': cancelled,
            'limit_reached': limit_reached,
            'summary': f'{"已取消" if cancelled else "已完成"}：新增 {added} 篇{note}'}


def _formats(formats):
    if not isinstance(formats, (list, tuple)):
        raise WechatUserError('请选择导出格式')
    result = list(dict.fromkeys(str(f) for f in formats))
    if not result or any(f not in FORMATS for f in result):
        raise WechatUserError('请选择支持的导出格式')
    return result


def _export_one(article, formats, out_dir, on_log, on_progress, is_cancelled, index, total, on_phase=None):
    if on_phase:
        on_phase('准备导出组件')
    from platforms.wechat_article import download_images, download_videos
    from exporters import wechat_writer
    if on_phase:
        on_phase('写入归档')
    key = _record(article)
    _check(is_cancelled)
    if on_phase:
        on_phase('读取图片')
    downloaded, failed = download_images(
        article, progress=lambda n, m, title: _progress(
            on_progress, index - 1, total, f'文章 {index}/{total} · 图片 {n}/{m}'),
        should_cancel=is_cancelled or (lambda: False), threads=6, raise_errors=True)
    _check(is_cancelled)
    if failed:
        raise WechatUserError(f'{failed} 张图片抓取失败，整篇未导出，请稍后重试')
    if article.videos:
        if on_phase:
            on_phase('读取视频')
        _, videos_failed = download_videos(
            article, should_cancel=is_cancelled or (lambda: False))
        _check(is_cancelled)
        if videos_failed:
            _log(on_log, f'[{index}/{total}] {videos_failed} 个视频未能下载，导出中保留原链接')
    if on_phase:
        on_phase('写入文件')
    rel_dir, stem = wechat_writer.build_article_path(article, str(out_dir))
    target = (out_dir / rel_dir).resolve()
    if not target.is_relative_to(out_dir.resolve()):
        raise WechatUserError('导出目录无效')
    target.parent.mkdir(parents=True, exist_ok=True)
    # 在相同卷暂存整篇输出，成功后再逐文件原子替换；不删除用户已有文件。
    with tempfile.TemporaryDirectory(prefix='.wechat-', dir=target.parent) as tmp:
        stage = Path(tmp) / stem
        stage.mkdir()
        video_sources = {}
        if article.videos:
            video_dir = stage / '视频'
            video_dir.mkdir()
            for video_index, video in enumerate(article.videos):
                if not video.data:
                    continue
                name = f'{video_index + 1:03d}.mp4'
                (video_dir / name).write_bytes(video.data)
                video_sources[video_index] = f'视频/{name}'
        if 'html' in formats:
            wechat_writer.export_html(article, str(stage / (stem + '.html')),
                                      video_sources=video_sources)
        if 'docx' in formats:
            wechat_writer.export_docx(article, str(stage / (stem + '.docx')))
        if 'md' in formats:
            wechat_writer.export_markdown(article, str(stage), video_sources=video_sources)
        _check(is_cancelled)
        if on_phase:
            on_phase('写入文件')
        target.mkdir(parents=True, exist_ok=True)
        for source in stage.rglob('*'):
            if source.is_file():
                if on_phase:
                    on_phase('写入文件')
                destination = target / source.relative_to(stage)
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, destination)
    pdf_job = None
    if 'pdf' in formats:
        if on_phase:
            on_phase('准备 PDF')
        pdf_job = {'html': wechat_writer.build_full_html(article),
                   'path': str(target / (stem + '.pdf')), 'title': article.title, 'id': key}
    if on_phase:
        on_phase('写入归档')
    store.set_status(key, 'pdf_pending' if pdf_job else 'exported')
    _log(on_log, f'[{index}/{total}] 已导出：{article.title}' + ('（PDF 待生成）' if pdf_job else ''))
    return key, pdf_job


def _export_urls(urls, formats, out_dir, on_progress=None, on_log=None, is_cancelled=None,
                 *, require_reading_session=False):
    from platforms.wechat_article import AuthRequired, canonical_article_url, fetch_article
    from wechat_session import get_session
    if type(require_reading_session) is not bool:
        raise WechatUserError('导出读取方式无效，请重新发起导出')
    formats = _formats(formats)
    # 无会话的任务保持公开；有会话的任务也不会在中途换用另一份身份。
    session_snapshot = get_session()
    # 检测交付后的导出必须在实际执行时仍有有效会话，不能因排队或过期静默匿名。
    # 先于目录、排他锁、归档状态及网络操作拒绝；直接调用服务也受此门禁保护。
    if require_reading_session and session_snapshot is None:
        raise AuthRequired('阅读信息尚未就绪或已失效，导出未开始', phase='article')
    def check_session():
        if session_snapshot is not None:
            current = get_session()
            if (current is None or current.identity != session_snapshot.identity
                    or current.biz != session_snapshot.biz):
                raise AuthRequired('阅读信息已变化或过期，本次导出已停止', phase='article')
    out_dir = Path(out_dir or current_export_dir()).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    ok = failed = 0
    pdf_jobs = []
    cancelled = False
    stopped = False
    stop_reason = ''
    first_error = ''
    with exclusive_file_lock(out_dir / '.wechat-export.lock', timeout=0):
        for n, (url, request_url) in enumerate(urls.items(), 1):
            # 只有映射的键是可入库的公开地址，值只交给正文适配器。
            key = store.article_id(url)
            phase = '读取正文'
            current_error = ''
            read_mode = ''
            def set_phase(value):
                nonlocal phase
                phase = value
                check_session()
            try:
                _check(is_cancelled)
                _progress(on_progress, n - 1, len(urls), f'抓取文章 {n}/{len(urls)}')
                _check(is_cancelled)
                check_session()
                public_url = canonical_article_url(url)
                target_biz = parse_qs(urlsplit(public_url).query).get('__biz', [''])[0]
                if session_snapshot is None:
                    read_mode = '通过公开链接直接读取'
                elif not target_biz:
                    read_mode = '公开读取（短链接无法核对所属公众号）'
                elif target_biz != session_snapshot.biz:
                    read_mode = '公开读取（阅读信息与目标公众号不匹配）'
                else:
                    read_mode = '当前公众号阅读信息'
                _log(on_log, f'[{n}/{len(urls)}] 读取方式：{read_mode}')
                # 日志回调与进度回调一样，不能在取消或身份变化后继续发请求。
                _check(is_cancelled)
                check_session()
                article = (fetch_article(request_url, session_snapshot=session_snapshot,
                                         should_cancel=is_cancelled)
                           if session_snapshot is not None
                           else fetch_article(request_url, should_cancel=is_cancelled))
                _check(is_cancelled)
                check_session()
                phase = '写入归档'
                key = _record(article)
                _, pdf_job = _export_one(article, formats, out_dir, on_log, on_progress, is_cancelled, n, len(urls), set_phase)
                if pdf_job:
                    pdf_jobs.append(pdf_job)
                ok += 1
            except WechatCancelled:
                cancelled = True
                break
            except Exception as exc:
                failed += 1
                current_error = f'{phase}失败：{safe_error(exc)}'
                if phase == '读取正文':
                    current_error = f'本篇未生成文件。{current_error}'
                    if read_mode:
                        current_error += f'。读取方式为{read_mode}'
                first_error = first_error or current_error
                if store.get_article(key) is None:
                    store.upsert_article({'url': url, 'title': '待重试文章'})
                store.set_status(key, 'failed', current_error)
                _log(on_log, f'[{n}/{len(urls)}] {current_error}')
                stopped = getattr(exc, 'code', '') in (
                    'AuthRequired', 'auth_required', 'Blocked', 'blocked',
                    'RateLimited', 'rate_limited')
                if stopped:
                    stop_reason = current_error
            try:
                detail = f'；{current_error}' if current_error else ''
                _progress(on_progress, n, len(urls), f'已导出 {ok} 篇，失败 {failed} 篇' + detail)
                if stopped:
                    break
                if n < len(urls):
                    _cooldown(is_cancelled)
            except WechatCancelled:
                cancelled = True
                break
    remaining = len(urls) - ok - failed
    state = '已取消' if cancelled else ('已停止' if stopped else '已完成')
    summary = f'{state}：导出 {ok} 篇，失败 {failed} 篇'
    if remaining:
        summary += f'，未处理 {remaining} 篇'
    if stop_reason or first_error:
        summary += '；' + (stop_reason or first_error)
    return {'ok': ok, 'failed': failed, 'cancelled': cancelled, 'pdf_jobs': pdf_jobs,
            'stopped': stopped, 'remaining': remaining, 'first_error': first_error, 'stop_reason': stop_reason,
            'summary': summary}


def export_links(text, formats, out_dir=None, on_progress=None, on_log=None, is_cancelled=None,
                 *, require_reading_session=False):
    return _export_urls(_urls(text), formats, out_dir, on_progress, on_log, is_cancelled,
                        require_reading_session=require_reading_session)


def export_articles(ids, formats, out_dir=None, on_progress=None, on_log=None, is_cancelled=None,
                    *, require_reading_session=False):
    if not isinstance(ids, (list, tuple)) or not 1 <= len(ids) <= MAX_EXPORT:
        raise WechatUserError('请勾选 1–200 篇文章后导出')
    records = [store.get_article(key) for key in dict.fromkeys(str(key) for key in ids)]
    if any(r is None for r in records):
        raise WechatUserError('部分文章不存在，请刷新列表后重试')
    # 归档不持久化分享校验参数，重试仍按已存的公开地址读取。
    urls = {r['url']: r['url'] for r in records}
    return _export_urls(urls, formats, out_dir, on_progress, on_log, is_cancelled,
                        require_reading_session=require_reading_session)


def retry_failed(biz='', formats=(), out_dir=None, on_progress=None, on_log=None, is_cancelled=None,
                 *, require_reading_session=False):
    if type(require_reading_session) is not bool:
        raise WechatUserError('导出读取方式无效，请重新发起导出')
    records = list_articles(biz=biz, status='failed', limit=MAX_EXPORT)['items']
    if not records:
        return {'ok': 0, 'failed': 0, 'pdf_jobs': [], 'summary': '没有需要重试的失败文章'}
    return export_articles([r['id'] for r in records], formats, out_dir, on_progress, on_log, is_cancelled,
                           require_reading_session=require_reading_session)


def finish_pdf(key, success, error=''):
    store.set_status(key, 'exported' if success else 'failed', '' if success else 'PDF 生成失败，请重试')


def _csv_cell(value, *, public_article_url=False):
    """Filter exact, bounded text before CSV escaping, including direct callers."""
    if value is None:
        value = ''
    try:
        if (type(value) is not str or len(value) > _MAX_INDEX_CELL_BYTES
                or len(value.encode('utf-8')) > _MAX_INDEX_CELL_BYTES):
            raise ValueError
        text = output_privacy.clean_text(value)
        if (type(text) is not str or len(text) > _MAX_INDEX_CELL_BYTES
                or len(text.encode('utf-8')) > _MAX_INDEX_CELL_BYTES):
            raise ValueError
        # The store validator permits only public article identity parameters.
        # Preserve those after the shared filter has ruled out labelled/known
        # secrets; its general URL policy otherwise drops __biz/idx/sn too.
        if public_article_url and text.startswith('https://mp.weixin.qq.com/'):
            try:
                store.article_id(value)
            except ValueError:
                pass
            else:
                text = value
    except Exception:
        raise WechatUserError('清单内容格式或资源限制校验失败，未导出') from None
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')) else text


def index_csv(filters=None):
    if filters is None:
        filters = {}
    if type(filters) is not dict or len(filters) > 64:
        raise WechatUserError('清单筛选格式无效，未导出')
    allowed = ('biz', 'keyword', 'date_from', 'date_to', 'status', 'sort', 'order')
    selected = {}
    for key, value in filters.items():
        if type(key) is not str:
            raise WechatUserError('清单筛选格式无效，未导出')
        if key in allowed:
            if type(value) is not str or len(value) > _MAX_INDEX_CELL_BYTES:
                raise WechatUserError('清单筛选格式无效，未导出')
            selected[key] = value
    filters = selected

    def read_page(offset):
        page = list_articles(**filters, offset=offset, limit=200)
        if (type(page) is not dict or type(page.get('total')) is not int
                or not 0 <= page['total'] <= MAX_INDEX
                or type(page.get('items')) is not list
                or len(page['items']) > min(200, page['total'])):
            raise WechatUserError('清单数量或格式无效，请缩小筛选范围后重试')
        return page

    first = read_page(0)
    output = bytearray([239, 187, 191])

    def write_row(values):
        stream = io.StringIO(newline='')
        csv.writer(stream).writerow(values)
        data = stream.getvalue().encode('utf-8')
        if len(data) > _MAX_INDEX_BYTES - len(output):
            raise WechatUserError('清单文件超过 8 MiB，请缩小筛选范围后导出')
        output.extend(data)

    write_row(['格式版本', '公众号', '标题', '发布时间', '状态', '公开链接', '说明'])
    rows = first['items']
    count = 0
    while True:
        for row in rows:
            fields = ('account', 'title', 'publish_time', 'status', 'url', 'error')
            if (type(row) is not dict or any(field not in row for field in fields)
                    or type(row['status']) is not str or count >= MAX_INDEX):
                raise WechatUserError('清单内容格式或资源限制校验失败，未导出')
            write_row([_csv_cell('1'), _csv_cell(row['account']),
                       _csv_cell(row['title']), _csv_cell(row['publish_time']),
                       _csv_cell(STATUS_LABELS.get(row['status'], row['status'])),
                       _csv_cell(row['url'], public_article_url=True),
                       _csv_cell(row['error'])])
            count += 1
        if count >= first['total'] or not rows:
            break
        rows = read_page(count)['items']
        if count + len(rows) > MAX_INDEX:
            raise WechatUserError('清单数量已变化，请缩小范围后重试')
    return bytes(output)


def export_index(filters, out_path):
    data = index_csv(filters)
    target = Path(out_path)
    if target.suffix.lower() != '.csv':
        target = target.with_suffix('.csv')
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.wechat-index-', suffix='.tmp', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    count = max(0, sum(1 for _ in csv.reader(io.StringIO(data.decode('utf-8-sig')))) - 1)
    return {'count': count, 'path': str(target), 'summary': f'已导出 {count} 条清单记录'}

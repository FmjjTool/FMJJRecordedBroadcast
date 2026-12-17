"""公众号文章订阅源（RSS 2.0 / JSON Feed 1.1）。

只读取 wechat_library.db 中的公开元数据，不抓取正文、不读取凭据、不发起网络请求。
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

FEED_TITLE = "公众号文章"
_TZ = timezone(timedelta(hours=8))
_MAX_LIMIT = 200


def _article_rows(limit=50, biz='', path=None):
    from toolbox import wechat_store
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError("订阅条数不正确") from None
    if not 1 <= limit <= _MAX_LIMIT:
        raise ValueError("订阅条数超出范围")
    payload = wechat_store.list_articles(
        biz=str(biz or ''), sort='publish_time', order='desc', limit=limit, path=path)
    return payload.get('items') or []


def _published(value):
    text = str(value or '').strip()
    for fmt in ('%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=_TZ)
        except ValueError:
            continue
    return None


def _description(row):
    parts = []
    if row.get('account'):
        parts.append('公众号：' + str(row['account']))
    if row.get('author'):
        parts.append('作者：' + str(row['author']))
    if row.get('publish_time'):
        parts.append('发布时间：' + str(row['publish_time']))
    return '　|　'.join(parts)


def build_feed(*, limit=50, format='rss', biz='', path=None) -> bytes:
    fmt = str(format or 'rss').lower()
    if fmt not in ('rss', 'json'):
        raise ValueError("订阅格式不支持")
    rows = _article_rows(limit=limit, biz=biz, path=path)
    return _json_feed(rows) if fmt == 'json' else _rss(rows)


def _rss(rows) -> bytes:
    items = []
    for row in rows:
        title = html.escape(str(row.get('title') or '未命名文章'))
        link = html.escape(str(row.get('url') or ''))
        guid = html.escape(str(row.get('id') or row.get('url') or ''))
        description = html.escape(_description(row))
        published = _published(row.get('publish_time'))
        pubdate = f'<pubDate>{format_datetime(published)}</pubDate>' if published else ''
        items.append(
            f'<item><title>{title}</title><link>{link}</link>'
            f'<guid isPermaLink="false">{guid}</guid>'
            f'<description>{description}</description>{pubdate}</item>')
    xml = ('<?xml version="1.0" encoding="utf-8"?>'
           '<rss version="2.0"><channel>'
           f'<title>{html.escape(FEED_TITLE)}</title>'
           '<link>https://mp.weixin.qq.com/</link>'
           '<description>公众号文章资料库</description>'
           '<language>zh-CN</language>' + ''.join(items) +
           '</channel></rss>')
    return xml.encode('utf-8')


def _json_feed(rows) -> bytes:
    feed = {
        'version': 'https://jsonfeed.org/version/1.1',
        'title': FEED_TITLE,
        'home_page_url': 'https://mp.weixin.qq.com/',
        'description': '公众号文章资料库',
        'items': [],
    }
    for row in rows:
        item = {
            'id': str(row.get('id') or row.get('url') or ''),
            'url': str(row.get('url') or ''),
            'title': str(row.get('title') or '未命名文章'),
            'content_text': _description(row),
        }
        published = _published(row.get('publish_time'))
        if published:
            item['date_published'] = published.isoformat()
        feed['items'].append(item)
    return json.dumps(feed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
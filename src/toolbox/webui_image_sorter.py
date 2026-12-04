"""L3 media-sorter API using the desktop's settings, naming and MD5 ledger.

File writes are capability-bound preview/confirm operations. No legacy path
resolution, broad configuration writer or best-effort cache is used here.
"""
from __future__ import annotations

from . import image_sorter_plans as workflow

Cancelled = workflow.guard.Cancelled
MediaCancelled = workflow.media.MediaCancelled


def validate_payload(raw, allowed, required=()):
    return workflow.payload(raw, allowed, required)


def overview():
    return workflow.overview()


def targets(folder=''):
    return workflow.folder_overview(folder)


def scan(kind='all', keyword='', limit=500, **kwargs):
    return workflow.scan(kind, keyword, limit, **kwargs)


def preview(ref, *, is_cancelled=None):
    return workflow.read_media(ref, is_cancelled=is_cancelled)


def metadata(ref, *, is_cancelled=None):
    return workflow.read_media(ref, details=True, is_cancelled=is_cancelled)


def create_playback_manager():
    """Create one server-owned playback lifecycle; no module-global pool."""
    from .image_sorter_playback import PlaybackManager
    return PlaybackManager()



def plan(payload, **kwargs):
    return workflow.plan(payload, **kwargs)


def execute(payload, **kwargs):
    return workflow.execute(payload, **kwargs)


def receipt(plan_id):
    return workflow.receipt(plan_id)


def save_settings(payload):
    return workflow.save_settings(payload)


def md5_filter(refs, *, is_cancelled=None, on_progress=None):
    return workflow.analysis(refs, is_cancelled=is_cancelled, on_progress=on_progress)


def duplicate_scan(refs, *, keep_rule='latest', is_cancelled=None, on_progress=None):
    return workflow.analysis(refs, duplicates=True, keep_rule=keep_rule,
                             is_cancelled=is_cancelled, on_progress=on_progress)


def resolve(*args, **kwargs):
    raise ValueError('原始路径接口已关闭，请使用有界媒体预览')


def transfer(*args, **kwargs):
    raise ValueError('请先预览分类计划，再按计划标识确认执行')


def delete_to_trash(*args, **kwargs):
    raise ValueError('请先预览移入删除目录的计划，再确认执行')


def rename(*args, **kwargs):
    raise ValueError('请先预览重命名计划，再确认执行')

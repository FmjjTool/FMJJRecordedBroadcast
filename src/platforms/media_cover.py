"""Pure media-cover selection; no requests, credentials, storage or image decoding.

Weibo card artwork is not necessarily a video poster. Keep that distinction at
parse time and reapply it to old collected records immediately before download.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_MAX_URL = 16384
_VIDEO_KEYS = ("mp4_1080p_mp4", "mp4_720p_mp4", "mp4_hd_mp4", "mp4_sd_mp4",
               "stream_url_hd", "stream_url", "mp4_url", "h5_url")
_NONVIDEO_TYPES = {"audio", "music", "song", "article", "user", "profile",
                   "topic", "webpage", "event"}
_AVATAR_HOST = re.compile(r"tva[x]?\d*\.sinaimg\.(?:cn|com)\Z", re.I)
_AUDIO_EXTS = (".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _image_url(value):
    value = _mapping(value).get("url", "") if isinstance(value, dict) else value
    if not isinstance(value, str) or len(value) > _MAX_URL:
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    value = value.strip()
    if value.startswith("//"):
        value = "https:" + value
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 80, 443)):
            return ""
    except ValueError:
        return ""
    return value


def media_image_key(url, platform=""):
    """Same image across scheme/Weibo CDN tiers, not arbitrary query identities."""
    url = _image_url(url)
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname.lower()
    if platform == "weibo" and any(host == suffix or host.endswith("." + suffix)
                                   for suffix in ("sinaimg.cn", "sinaimg.com")):
        # Sina uses the uploaded image ID as its filename; resizing/cropping,
        # CDN shard and query flags must not turn one image into two downloads.
        filename = parts.path.rsplit("/", 1)[-1]
        if filename:
            return "sinaimg", filename
    return host, parts.port, parts.path, parts.query


def cover_in_images(cover, images, platform=""):
    key = media_image_key(cover, platform)
    return key is not None and any(media_image_key(url, platform) == key
                                   for url in images[:200])


def _cover_candidate(value, avatars, platform):
    url = _image_url(value)
    if not url:
        return ""
    if platform == "weibo" and _AVATAR_HOST.fullmatch(urlsplit(url).hostname):
        return ""
    key = media_image_key(url, platform)
    if any(key == media_image_key(avatar, platform) for avatar in avatars if avatar):
        return ""
    return url


def _video_container(container):
    kind = str(container.get("type") or container.get("object_type") or "").lower()
    if kind in _NONVIDEO_TYPES:
        return False
    if kind == "video":
        return True
    media = _mapping(container.get("media_info"))
    urls = _mapping(container.get("urls"))
    stream = _mapping(container.get("stream"))
    values = [media.get(key) or urls.get(key) for key in _VIDEO_KEYS]
    values.extend((stream.get("hd_url"), stream.get("url")))
    for value in values:
        url = _image_url(value)
        if url and not urlsplit(url).path.lower().endswith(_AUDIO_EXTS):
            return True
    return False


def _weibo_body_images(data):
    pics = data.get("pics")
    infos = _mapping(data.get("pic_infos"))
    if isinstance(pics, list):
        for pic in pics[:200]:
            pic = _mapping(pic)
            detail = _mapping(infos.get(pic.get("pid")))
            yield (detail.get("original") or pic.get("largest") or pic.get("large")
                   or pic.get("url") or pic.get("middle"))
    for detail in list(infos.values())[:200]:
        detail = _mapping(detail)
        yield detail.get("original") or detail.get("large") or detail.get("middle")
    yield data.get("original_pic")


def weibo_cover_url(data, *, images=(), fallback="", author_face=""):
    """Video posters > body images; never author avatars or non-video cards.

    Missing fields and malformed optional cover nodes are skipped. Existing
    records can supply a fallback, but a known card/avatar cannot re-enter via it.
    """
    data = _mapping(data)
    user = _mapping(data.get("user"))
    avatars = [author_face, data.get("avatar"), user.get("avatar_hd"),
               user.get("avatar_large"), user.get("profile_image_url")]

    def first(values):
        for value in values:
            candidate = _cover_candidate(value, avatars, "weibo")
            if candidate:
                return candidate
        return ""

    page = _mapping(data.get("page_info"))
    media = _mapping(page.get("media_info"))
    page_covers = (media.get("poster"), media.get("cover_image"),
                   media.get("cover_url"), media.get("pic_url"), page.get("page_pic"))
    card_covers = []
    if _video_container(page):
        cover = first(page_covers)
        if cover:
            return cover
    else:
        card_covers.extend(page_covers)
    # h5 Component_Play_Playinfo has its poster at the top level.
    if data.get("media_id") or data.get("cover_image"):
        cover = first((data.get("cover_image"),))
        if cover:
            return cover
    objects = data.get("url_objects")
    if isinstance(objects, list):
        for entry in objects[:200]:
            outer = _mapping(_mapping(entry).get("object"))
            inner = _mapping(outer.get("object")) or outer
            object_covers = (inner.get("image"), inner.get("cover_image"),
                             inner.get("cover_url"))
            if _video_container(inner):
                cover = first(object_covers)
                if cover:
                    return cover
            else:
                card_covers.extend(object_covers)
    cover = first(images[:200]) or first(_weibo_body_images(data))
    if cover:
        return cover
    # Old parsers also stored media_info.pic_url and arbitrary link images.
    # None of those known non-video card images may re-enter via fallback.
    fallback_key = media_image_key(fallback, "weibo")
    if fallback_key is not None and any(
            media_image_key(card, "weibo") == fallback_key for card in card_covers):
        return ""
    return first((fallback,))


def select_media_cover(info):
    """Choose without mutating a VideoInfo or the raw response it carries."""
    platform = getattr(info, "platform", "")
    cover = getattr(info, "cover_url", "")
    avatar = getattr(info, "author_face", "")
    if platform == "weibo":
        images = getattr(info, "images", ())
        return weibo_cover_url(getattr(info, "raw_data", None),
                               images=images if isinstance(images, (list, tuple)) else (),
                               fallback=cover, author_face=avatar)
    return _cover_candidate(cover, [avatar], platform)

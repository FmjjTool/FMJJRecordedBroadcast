"""Versioned, offline field metadata for saved proofreading datasets (L3).

These are reviewed *presentation contracts*, not replacement producer schemas.
Every contract names its existing producer.  Importing a producer package here
would initialise parsers/configuration, so this module imports only the standard
library, reads no source files and works in packaged applications.  Updating a
producer contract requires reviewing its template and advancing its version.

Core fields remain visible without samples.  Canonical field keys never depend
on sample contents; reviewed aliases describe equivalent saved source paths.
The service resolves those paths and returns their original values unchanged.
Unknown/nested record sets retain an explicit sample-only state.  Extra/raw
fields are intentionally left to the service's supervised field discovery.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re


@dataclass(frozen=True)
class _Field:
    canonical: str
    label: str
    kind: str = "string"
    unit: str = ""
    aliases: tuple[str, ...] = ()
    nullable: bool = True
    required: bool = False
    note: str = ""


@dataclass(frozen=True)
class _Template:
    identifier: str
    label: str
    producer: str
    items: tuple[_Field, ...]
    version: str = "1"
    extension_paths: tuple[str, ...] = ()


def _f(key, label, kind="string", unit="", aliases=(), *,
       nullable=True, required=False, note=""):
    return _Field(key, label, kind, unit, tuple(aliases), nullable, required, note)


def _pointer(value):
    if value.startswith("/"):
        return value
    return "/" + value.replace("~", "~0").replace("/", "~1").replace("*", "~2")


_VIDEO = _Template(
    "saved-video", "作品与动态",
    "platforms/base.py:VideoInfo; exporters/writer.py:export_json; toolbox/increment_db.py:COLUMNS", (
        _f("platform", "平台标识", aliases=("/平台",)),
        _f("kind", "作品类型", note="video/dynamic/image；中文导出的类型文案单列保留"),
        _f("/类型", "作品类型文案"),
        _f("video_id", "作品ID", aliases=("/视频ID", "/作品ID")),
        _f("title", "标题", aliases=("/标题",)),
        _f("description", "正文", aliases=("/正文",)),
        _f("author", "作者", aliases=("/作者",)),
        _f("author_id", "作者ID", aliases=("/作者ID",)),
        _f("author_face", "作者头像", aliases=("/作者头像",)),
        _f("play_count", "播放量／阅览量", "integer", "次",
           ("/播放量", "/阅览量"), note="微博为阅览口径；不同平台计数不可直接视为同一统计总体"),
        *(_f(key, label, "integer", "次", ("/" + label,)) for key, label in (
            ("like_count", "点赞数"), ("comment_count", "评论数"),
            ("share_count", "分享数"), ("favorite_count", "收藏数"),
            ("danmaku_count", "弹幕数"), ("coin_count", "投币数"))),
        _f("duration", "时长（秒）", "integer", "秒",
           note="原始模型为秒；不与中文导出的格式化时长文本互为别名"),
        _f("/时长", "格式化时长", note="中文导出为 m:ss 或 h:mm:ss 文本"),
        _f("cover_url", "封面URL", aliases=("/封面URL",)),
        _f("video_url", "作品链接", note="部分平台原值可能是时效媒体直链"),
        _f("/链接", "导出作品公开链接", note="由 VideoInfo.public_url 生成；保留与媒体直链的区别"),
        _f("publish_time", "发布时间", "datetime", aliases=("/发布时间",),
           note="保存的文本时间；未标注时区时不自行推断"),
        _f("tags", "标签", "array", aliases=("/标签",)),
        *(_f(key, label, aliases=("/" + label,)) for key, label in (
            ("category", "分类"), ("dimension", "分辨率"),
            ("copyright", "版权"), ("music", "音乐"))),
        _f("raw_url", "原始URL", aliases=("/原始URL",)),
        _f("raw_data", "原始业务数据", "object", aliases=("/原始数据",)),
        _f("fetched_at", "获取时间", "datetime", aliases=("/获取时间",)),
        _f("images", "图片URL列表", "array"),
        _f("live_photos", "实况图片视频列表", "array"),
    ), extension_paths=("/raw_data", "/原始数据", "/raw_json", "/data"))

_VIDEO_TABLE_ALIASES = {
    "play_count": ("/播放~1阅览",), "like_count": ("/点赞",),
    "comment_count": ("/评论",), "share_count": ("/分享",),
    "favorite_count": ("/收藏",),
}
_VIDEO_TABLE_KEYS = frozenset({
    "platform", "video_id", "title", "description", "author", "author_id",
    "play_count", "like_count", "comment_count", "share_count", "favorite_count",
    "/时长", "cover_url", "/链接", "publish_time", "raw_url", "fetched_at",
})
_VIDEO_TABLE = _Template(
    "saved-video-spreadsheet", "作品表格导出", "exporters/writer.py:export_xlsx",
    (_f("序号", "导出序号", "integer"),) + tuple(
        replace(item, aliases=item.aliases + _VIDEO_TABLE_ALIASES.get(item.canonical, ()))
        for item in _VIDEO.items if item.canonical in _VIDEO_TABLE_KEYS
    ) + (_f("标签文本", "导出标签文本", aliases=("/标签",),
            note="XLSX 用逗号拼接标签；与 JSON 标签数组分开保留，不自动拆分"),))
_INCREMENT = _Template(
    "saved-video-increment", "作品增量归档",
    "toolbox/increment_db.py:COLUMNS; platforms/base.py:VideoInfo",
    tuple(replace(item, kind="string", aliases=(),
                  note="增量库 tags 列保存 JSON 数组文本；保留原字符串，不自动反序列化")
          if item.canonical == "tags" else item for item in _VIDEO.items) + (
        _f("dedup_key", "归档去重键"), _f("content_key", "内容关联键"),
        _f("raw_json", "完整作品JSON文本"),
    ), extension_paths=("/raw_json", "/_decoded/raw_json", "/raw_data"))

_TRACKER_COMMON = (
    _f("account", "归档账号", aliases=("/_source_context/账号归档名称",)),
    _f("time", "采集时间", "datetime", aliases=("/_time",)),
    _f("platform", "平台标识"), _f("name", "账号昵称"),
    _f("fans", "粉丝数", "integer", "人", note="缺失与零不同；结合 fans_source/fans_approximate 判断口径"),
    _f("following", "关注数", "integer", "人"),
    _f("sign", "简介／签名"), _f("level", "等级", "integer"),
    _f("error", "采集错误"),
)
_TRACKER = _Template(
    "media-account-metrics", "网媒账号指标",
    "tracker/accounts.py:_RECORD_FIELDS; toolbox/tracker_history_db.py:_KNOWN_FIELDS",
    _TRACKER_COMMON + (
        _f("likes", "获赞数", "integer", "次"),
        _f("video_count", "作品数", "integer", "条"),
        _f("weibo_count", "微博数", "integer", "条"),
        _f("official_title", "官方认证"), _f("verified_reason", "认证说明"),
        _f("verified", "认证标记", "boolean"),
        _f("fans_source", "粉丝统计来源"),
        _f("fans_approximate", "粉丝数是否为约数", "boolean"),
        _f("interactions", "微博转评赞合计", "integer", "次",
           note="仅微博获赞、转发、评论三项齐全时可计算"),
    ), extension_paths=("/record_extra",))
_MUSIC_TRACKER = _Template(
    "music-account-metrics", "音乐账号指标",
    "music_account/accounts.py:_RECORD_FIELDS; toolbox/tracker_history_db.py:_KNOWN_FIELDS",
    _TRACKER_COMMON + (
        _f("kind", "账号类型", note="user/artist/singer，指标含义随类型及平台变化"),
        _f("listens", "平台听众／收听指标", "integer",
           note="平台可能采用月听众等不同周期；不默认等同累计播放次数"),
        *(_f(key, label, "integer", unit) for key, label, unit in (
            ("songs", "歌曲数", "首"), ("albums", "专辑数", "张"),
            ("mvs", "MV数", "个"), ("works", "平台作品数", "个"))),
        _f("region", "地区"), _f("birthday", "生日", "date"),
        _f("extra", "平台补充说明", note="账号指标中的 extra 是说明文本，与歌曲模型 extra 对象不同"),
        _f("avatar", "头像URL"),
    ), extension_paths=("/record_extra",))
_LIVE = _Template(
    "media-account-lives", "账号直播历史",
    "tracker/douyin_live.py:_LIVE_HEADERS; toolbox/tracker_history_db.py:_EXPECTED_COLUMNS[live_records]", (
        _f("account", "归档账号", aliases=("/_source_context/账号归档名称",)),
        _f("start", "开播时间", "datetime", aliases=("/开播时间",)),
        _f("end", "结束时间", "datetime", aliases=("/结束时间",)),
        _f("dur", "直播时长", "number", "分钟", ("/时长(分钟)",),
           note="旧保存格式可能使用数字文本或空字符串；模板不强制转换"),
        _f("title", "直播标题", aliases=("/标题",)),
        _f("room_id", "房间号", aliases=("/房间号",),
           note="文本标识；房间号不能单独标识某一场直播"),
        _f("hide", "隐藏状态", aliases=("/隐藏",), note="保存文案：是／否"),
    ))

_SONG_COMMON = (
    _f("title", "完整标题", aliases=("/完整标题",)),
    _f("subtitle", "副标题", aliases=("/副标题",)),
    _f("singer", "歌手", aliases=("/歌手",)),
    _f("singer_id", "歌手ID", aliases=("/歌手ID",)),
    _f("release_date", "发行日期", "date", aliases=("/发行时间", "/发行日期")),
    _f("publish_time", "发布时间戳", "integer", "毫秒", ("/发布时间戳",)),
    _f("genre", "流派", aliases=("/流派",)),
    _f("language", "语种", aliases=("/语种",)),
    _f("platform", "平台标识", aliases=("/平台标识",)),
    _f("platform_name", "平台名称", aliases=("/平台",)),
    _f("url", "页面URL", aliases=("/URL链接", "/URL")),
    _f("collected_at", "采集时间", "datetime", aliases=("/采集时间",)),
    _f("extra", "API扩展业务数据", "object", aliases=("/API原始数据",)),
)
_SONG = _Template(
    "music-song", "歌曲信息",
    "music/models.py:SongInfo,FileInfo,MVInfo,PayInfo; music/exporter.py:_build_full_record", (
        _f("song_id", "歌曲ID", aliases=("/歌曲ID",)),
        _f("song_name", "歌曲名", aliases=("/歌曲名",)),
        _f("alias", "别名", "array", aliases=("/别名",)),
        _f("singer_mid", "歌手MID", aliases=("/歌手MID",)),
        _f("album_name", "专辑名", aliases=("/专辑名",)),
        _f("album_id", "专辑ID", aliases=("/专辑ID",)),
        _f("track_no", "曲目序号", "integer", aliases=("/曲目序号",)),
        _f("disc_no", "碟片号", aliases=("/碟片号",)),
        _f("duration", "时长（秒）", "integer", "秒", ("/时长(秒)", "/时长(s)")),
        _f("interval", "平台原始时长", "integer", note="单位随平台原始数据而定，不自动视为毫秒"),
        _f("/时长(毫秒)", "导出时长（毫秒）", "integer", "毫秒"),
        _f("bpm", "BPM", "number", "拍/分钟", ("/BPM",)),
        _f("lyrics", "歌词", aliases=("/歌词",)),
        _f("fetch_warnings", "补充信息提示", "array", aliases=("/补充提示",)),
        _f("cover_url", "歌曲封面", aliases=("/歌曲图片",)),
        _f("mv", "MV信息", "object"),
        _f("/mv/id", "MV ID", aliases=("/MV_ID",)),
        _f("/mv/vid", "MV视频ID", aliases=("/MV_VID",)),
        _f("/mv/name", "MV名称"), _f("/mv/title", "MV标题"),
        _f("files", "音质文件", "array", aliases=("/音质文件",)),
        *(_f(key, label, "integer", "字节", ("/" + label,)) for key, label in (
            ("size128", "文件大小_128k"), ("size320", "文件大小_320k"),
            ("sizeflac", "文件大小_FLAC"))),
        _f("play_url", "音乐直链", aliases=("/音乐直链",)),
        _f("preview_begin", "试听开始", "integer", "毫秒"),
        _f("preview_end", "试听结束", "integer", "毫秒"),
        _f("pay", "付费信息", "object"),
        _f("/pay/fee", "付费类型", "integer", aliases=("/付费类型",)),
        _f("/pay/pay_play", "付费试听", "integer", aliases=("/付费试听",)),
        _f("/pay/pay_down", "付费下载", "integer", aliases=("/付费下载",)),
        _f("/pay/price_track", "单曲价格", "integer", "分", ("/单曲价格",)),
        _f("/pay/price_album", "专辑价格", "integer", "分"),
        _f("popularity", "平台热度", "number", aliases=("/热度",)),
        _f("mode", "5sing模式", aliases=("/模式",)),
    ) + _SONG_COMMON, extension_paths=("/extra", "/API原始数据",))
_ALBUM = _Template(
    "music-album", "专辑信息",
    "music/models.py:AlbumInfo; music/exporter.py:_album_to_chinese", (
        _f("album_id", "专辑ID", aliases=("/专辑ID",)),
        _f("album_name", "专辑名", aliases=("/专辑名",)),
        _f("description", "专辑简介", aliases=("/专辑简介", "/简介")),
        _f("album_type", "专辑类型", aliases=("/专辑类型", "/类型")),
        _f("company", "发行公司", aliases=("/发行公司",)),
        _f("cover_url", "封面URL", aliases=("/封面URL", "/封面")),
        _f("song_count", "曲目数", "integer", "首", ("/曲目数",)),
        _f("songs", "曲目列表", "array", aliases=("/曲目列表",)),
    ) + _SONG_COMMON, extension_paths=("/extra", "/API原始数据",))
_MUSIC_BATCH = _Template(
    "music-search-batch", "音乐检索批次",
    "music/models.py:SearchResult; music/exporter.py:_export_full_json", (
        _f("keyword", "检索关键词", aliases=("/检索关键词",)),
        _f("platforms_available", "上线平台列表", "array"),
        _f("/上线平台", "上线平台文案"),
        _f("total_songs", "总歌曲数", "integer", "首", ("/总歌曲数",)),
        _f("total_albums", "总专辑数", "integer", "张", ("/总专辑数",)),
        _f("songs", "歌曲列表", "array", aliases=("/歌曲列表",)),
        _f("albums", "专辑列表", "array", aliases=("/专辑列表",)),
        _f("fivesing_results", "5sing分模式", "object", aliases=("/5sing分模式",)),
        _f("collected_at", "采集时间", "datetime", aliases=("/采集时间",)),
    ))
_MUSIC_FILE = _Template(
    "music-quality-file", "音质文件信息", "music/models.py:FileInfo; music/exporter.py:_build_full_record", (
        _f("quality", "音质", aliases=("/音质",)),
        _f("size", "文件大小", "integer", "字节", ("/大小(bytes)",)),
        _f("extension", "扩展名", aliases=("/扩展名",)),
        _f("bitrate", "比特率", "integer", "bps", ("/比特率",)),
        _f("sr", "采样率", "integer", "Hz", ("/采样率",)),
        _f("url", "文件直链", aliases=("/直链",)),
    ))

_NETEASE_FANS = _Template(
    "netease-fans-snapshot", "网易云乐迷团快照",
    "toolbox/netease_fans_store.py:validate_snapshot", (
        _f("/meta/platform", "平台标识", required=True, nullable=False),
        _f("/meta/schema_version", "快照版本", "integer", required=True, nullable=False),
        _f("/meta/artist_id", "歌手ID", aliases=("/artist/artist_id",), required=True, nullable=False),
        _f("/meta/group_id", "乐迷团ID", aliases=("/group/group_id",), required=True, nullable=False),
        _f("/meta/fetched_at", "采集时间", "datetime", required=True, nullable=False),
        _f("/meta/date", "统计日期", "date", required=True, nullable=False),
        _f("/meta/logged_in", "采集时已登录", "boolean", required=True, nullable=False,
           note="仅保存的布尔状态；影响今日UV口径，不含登录信息"),
        _f("/artist/name", "歌手名", required=True, nullable=False),
        _f("/group/name", "乐迷团名", required=True, nullable=False),
        _f("/group/fans_nameplate", "粉丝铭牌"), _f("/group/brief", "乐迷团简介"),
        _f("/stats/total_members", "成员总数", "integer", "人", required=True, nullable=False),
        _f("/stats/active_members", "活跃成员数", "integer", "人", required=True, nullable=False),
        _f("/stats/new_members_week", "本周新增成员", "integer", "人/周", required=True, nullable=False),
        *(_f(path, label, "integer", "人/日", required=True, nullable=False,
             note="每日零点重置；未登录时平台可能返回零，不能与缺失混同")
          for path, label in (("/stats/played_song_uv", "今日听歌人数"),
                              ("/stats/fans_note_uv", "今日发布笔记人数"))),
    ))

_FAN_GROUP = _Template(
    "fan-group-row", "粉丝群记录",
    "toolbox/fan_groups_db.py:_SCHEMA[groups]; platforms/fan_groups.py:FanGroup", (
        *(_f(key, label) for key, label in (
            ("group_id", "群ID"), ("name", "群名"), ("group_no", "群号"),
            ("owner_uid", "群主UID"), ("entry_limit", "进群条件"),
            ("avatar", "头像URL"), ("avatar_path", "头像文件"),
            ("tags", "标签"), ("notice", "公告／简介"), ("url", "群链接"))),
        _f("member_count", "群人数", "integer", "人"),
        _f("member_limit", "群人数上限", "integer", "人"),
        _f("raw_json", "原始业务JSON"),
    ), extension_paths=("/raw_json", "/raw"))
_FAN_SNAPSHOT = _Template(
    "fan-group-snapshot", "粉丝群快照", "toolbox/fan_groups_db.py:_SCHEMA[snapshots]", (
        _f("platform", "平台标识"), _f("owner_id", "所属账号ID"),
        _f("fetched_at", "采集时间", "datetime"),
        _f("recorded_ts", "记录时间戳", "number", "秒"),
        _f("note", "备注"), _f("created_at", "保存时间", "datetime"),
        _f("groups", "群记录列表", "array"),
    ))
_QQ_GROUP = _Template(
    "qq-group-snapshot", "QQ群人数历史", "toolbox/qq_groups_store.py:_SCHEMA[group_snapshot]", (
        _f("group_no", "群号"), _f("name", "群名"),
        _f("member_count", "群人数", "integer", "人"),
        _f("member_limit", "群人数上限", "integer", "人"),
        _f("avatar", "头像URL"), _f("avatar_path", "头像文件"),
        _f("source", "查询来源"), _f("fetched_at", "采集时间", "datetime"),
        _f("recorded_ts", "记录时间戳", "number", "秒"),
    ))
_CHAT_MESSAGE = _Template(
    "chat-message", "聊天消息", "toolbox/chat_export_store.py:_ensure_schema[messages]", (
        _f("conv_uid", "所属会话ID"), _f("seq", "会话内序号", "integer"),
        _f("msg_id", "消息ID"), _f("ts", "消息时间戳", "integer", "毫秒"),
        _f("text_search", "消息检索文本"), _f("from_search", "发送方检索文本"),
        _f("data_json", "完整消息JSON"),
    ), extension_paths=("/data_json", "/_decoded/data_json"))
_CHAT_CONVERSATION = _Template(
    "chat-conversation", "聊天会话", "toolbox/chat_export_store.py:_ensure_schema[conversations]", (
        _f("uid", "会话ID"), _f("name", "会话名称"),
        _f("position", "会话序号", "integer"), _f("is_group", "群聊标记", "integer"),
        _f("avatar", "头像URL"), _f("count", "消息数", "integer", "条"),
        _f("last_ts", "末条消息时间戳", "integer", "毫秒"),
        _f("data_json", "完整会话JSON"),
    ), extension_paths=("/data_json", "/_decoded/data_json"))
_WEB_METRICS = _Template(
    "webwiki-visit-snapshot", "站点访问统计", "toolbox/webwiki/analytics.py:_SCHEMA[snapshots]", (
        _f("stat_date", "统计日期", "date"),
        _f("scope", "统计范围", note="human/qualified/all，范围不同不可直接混合比较"),
        _f("generated_at", "统计生成时间", "datetime"),
        *(_f(key, label, "integer", unit) for key, label, unit in (
            ("visitors", "访客数", "人"), ("sessions", "会话数", "次"),
            ("pageviews", "浏览量", "次"), ("online", "在线人数", "人"))),
        _f("fetched_at", "采集时间", "datetime"), _f("payload", "完整统计JSON"),
    ), extension_paths=("/payload", "/_decoded/payload"))
_TAG_HISTORY = _Template(
    "music-tag-history", "音乐标签历史", "music/tag_history.py:_SNAPSHOT_FIELDS", (
        _f("filepath", "文件路径"), _f("createtime", "修改时间戳", "number", "秒"),
        *(_f(key, label) for key, label in (
            ("title", "标题"), ("artist", "艺人"), ("album", "专辑"),
            ("albumartist", "专辑艺人"), ("year", "年份"), ("track", "音轨序号"),
            ("track_count", "音轨总数"), ("disc", "碟片序号"), ("disc_count", "碟片总数"),
            ("genre", "流派"), ("composer", "作曲"), ("lyricist", "作词"),
            ("comment", "备注"), ("lyrics", "歌词"))),
    ))
_ATTRIBUTES = _Template(
    "saved-file-attributes", "附件属性",
    "toolbox/tcdoc/proofreading/sources.py:_read; toolbox/tcdoc/proofreading/readers.py:read_file", (
        _f("文件名", "文件名", aliases=("/file_name",)),
        _f("相对路径", "相对路径"),
        _f("文件类型", "文件类型", aliases=("/extension",)),
        _f("文件大小", "文件大小", "integer", "字节", ("/size_bytes",)),
        _f("修改时间戳", "修改时间戳", "number", "秒"),
    ))

# The catalogue is policy only: being listed never implies parsed/sample data.
_SAMPLE_ONLY = frozenset({
    "download_files", "collected_exports", "video_comments", "video_danmaku",
    "wechat", "douyin_index", "weibo_chaohua", "tcdoc_history",
    "tickets", "shop_taobao", "shop_douyin", "shop_bili", "shop_xianyu",
    "music_playlist", "live_record", "bili_danmaku", "douyin_danmaku",
    "subtitles", "lyrics", "video_segments", "livestream_summary", "certificate_maker",
})
_ATTACHMENT_ONLY = frozenset({
    "bili_resources", "douyin_emoji", "music_files", "recording_files",
    "cover_maker", "image_crop", "image_sorter",
})
_KNOWN = _SAMPLE_ONLY | _ATTACHMENT_ONLY | frozenset({
    "collected", "increment", "tracker_metrics", "tracker_lives", "music_tracker",
    "music_info", "netease_fans", "fan_groups", "qq_groups", "chat_history",
    "webwiki_metrics", "music_tag_history",
})


def _hints(dataset):
    values = []
    for name in ("logical_key", "logical_dataset", "logical_type", "key", "name"):
        value = dataset.get(name)
        if isinstance(value, str) and len(value) <= 4096:
            values.append(value)
    evidence = dataset.get("evidence")
    for entry in evidence[:32] if isinstance(evidence, list) else ():
        if isinstance(entry, dict):
            for name in ("table", "dataset"):
                value = entry.get(name)
                if isinstance(value, str) and len(value) <= 4096:
                    values.append(value)
    normalized = set()
    for value in values:
        value = re.sub(r"[（(][^（）()]*[）)](?: · [a-z_]+)?$", "", value).strip()
        normalized.add(value.casefold())
        normalized.add(re.split(r"[/#:]", value)[-1].strip().casefold())
    return normalized


def _export_contract(dataset):
    """Recognise reviewed export structures from metadata and row keys only.

    Export-directory roles are filename classifications, not schema proof.
    A root JSON record therefore also needs platform, work ID and title keys in
    every supplied row. No field values participate in detection. The upper
    bound matches the source adapter's existing aggregate record ceiling.
    """
    hints = _hints(dataset)
    groups = dataset.get("source_groups")
    roles = {part.strip() for value in groups[:128] if isinstance(value, str) and len(value) <= 4096
             for part in value.split(" / ")} if isinstance(groups, list) else set()
    for name in ("logical_key", "logical_dataset", "key", "name"):
        value = dataset.get(name)
        if isinstance(value, str) and len(value) <= 4096:
            roles.update(part.strip() for part in value.split(" / "))
    if roles & {"原始参数", "评论记录"}:
        return None, "excluded_raw_or_comment_role", "directory_role"
    reader_keys, formats = set(), set()
    keys = dataset.get("reader_dataset_keys")
    for key in keys[:128] if isinstance(keys, list) else ():
        if isinstance(key, str) and len(key) <= 4096:
            reader_keys.add(key.casefold())
    value = dataset.get("format")
    if isinstance(value, str):
        formats.add(value.upper())
    evidence = dataset.get("evidence")
    for entry in evidence[:128] if isinstance(evidence, list) else ():
        if not isinstance(entry, dict):
            continue
        value = entry.get("dataset")
        if isinstance(value, str) and len(value) <= 4096:
            reader_keys.add(value.casefold())
        value = entry.get("format")
        if isinstance(value, str):
            formats.add(value.upper())
    rows = dataset.get("rows")
    if not isinstance(rows, list) or not rows:
        return None, "no_structural_sample_or_schema_marker", "none"
    if len(rows) > 500000:
        return None, "structural_detection_limit_exceeded", "row_keys"
    identity_keys = (("platform", "平台"), ("video_id", "视频ID", "作品ID"), ("title", "标题"))
    if not all(isinstance(row, dict) and all(any(key in row for key in choices)
               for choices in identity_keys) for row in rows):
        return None, "mixed_or_unreviewed_record_keys", "row_keys"
    if reader_keys == {"json:/"} and formats == {"JSON"}:
        return _VIDEO, "video_json_root_key_contract", "reader_dataset_and_all_row_keys"
    if reader_keys == {"sheet:视频信息"} and formats and formats <= {"XLSX", "XLSM", "XLTX", "XLTM"}:
        return _VIDEO_TABLE, "video_export_worksheet_key_contract", "reader_dataset_and_all_row_keys"
    # The isolated reader DTO can be used before aggregation as well.
    if not reader_keys and hints & {"sheet:视频信息", "视频信息"} and formats == {"XLSX"}:
        return _VIDEO_TABLE, "video_export_worksheet_key_contract", "worksheet_and_all_row_keys"
    return None, "unreviewed_reader_dataset", "reader_dataset_and_all_row_keys"


def _select(dataset):
    if not isinstance(dataset, dict):
        raise ValueError("模板数据集格式无效")
    sid = dataset.get("source_id")
    if not isinstance(sid, str) or sid not in _KNOWN:
        return None, "unknown_source"
    hints = _hints(dataset)
    if hints == {"尚无已保存成果"}:
        hints = set()
    if hints & {"文件属性", "附件属性"}:
        return _ATTRIBUTES, "metadata_only"
    if sid in _ATTACHMENT_ONLY:
        return _ATTRIBUTES, "metadata_only"
    if sid == "collected_exports":
        template, _detection, _evidence_kind = _export_contract(dataset)
        return template, "ready" if template is not None else "sample_only"
    if sid in {"collected", "increment"}:
        if sid == "collected" and hints & {"视频信息"}:
            return _VIDEO_TABLE, "ready"
        if not hints or hints & {"videos", "记录", "作品主记录", "平台增量归档",
                                 "douyin", "bilibili", "weibo", "kuaishou",
                                 "xiaohongshu", "xigua", "acfun", "other"}:
            return (_INCREMENT if sid == "increment" else _VIDEO), "ready"
    if sid in {"tracker_metrics", "music_tracker"}:
        # The source already isolates metric records. Legacy workbooks may use
        # arbitrary worksheet names; do not make their fixed fields disappear.
        if not hints & {"live_records", "直播历史", "直播记录", "record_extra"}:
            return (_MUSIC_TRACKER if sid == "music_tracker" else _TRACKER), "ready"
    if sid == "tracker_lives":
        return _LIVE, "ready"
    if sid == "music_info":
        if hints & {"songs", "歌曲", "歌曲列表", "所有歌曲", "歌曲明细", "歌曲完整信息"}:
            return _SONG, "ready"
        if hints & {"albums", "专辑", "专辑列表", "专辑信息"}:
            return _ALBUM, "ready"
        if hints & {"files", "音质文件"}:
            return _MUSIC_FILE, "ready"
        if not hints or hints & {"json:/", "导出批次", "记录", "检索批次"}:
            return _MUSIC_BATCH, "ready"
    if sid == "netease_fans" and (not hints or hints & {"json:/", "记录", "快照"}):
        return _NETEASE_FANS, "ready"
    if sid == "fan_groups":
        if hints & {"groups", "群记录"}:
            return _FAN_GROUP, "ready"
        if not hints or hints & {"snapshots", "快照批次", "记录", "json:/"}:
            return _FAN_SNAPSHOT, "ready"
    if sid == "qq_groups" and (not hints or hints & {"group_snapshot", "groups", "群记录", "记录"}):
        return _QQ_GROUP, "ready"
    if sid == "chat_history":
        if hints & {"messages"}:
            return _CHAT_MESSAGE, "ready"
        if hints & {"conversations"}:
            return _CHAT_CONVERSATION, "ready"
    if sid == "webwiki_metrics" and (not hints or hints & {"snapshots", "记录"}):
        return _WEB_METRICS, "ready"
    if sid == "music_tag_history" and (not hints or hints & {"tag_history", "记录"}):
        return _TAG_HISTORY, "ready"
    return None, "sample_only"


def describe(dataset):
    """Return stable template identity/coverage without reading external state.

    ``ready`` certifies a reviewed core *field contract*, never source data or
    complete dynamic-field coverage.  Status is independent of sample count.
    It never replaces the dataset's separate read/empty/error status.
    """
    template, status = _select(dataset)
    detection = {"detection": "reviewed_source_contract",
                 "evidence_kind": "source_id_and_logical_dataset"}
    if dataset.get("source_id") == "collected_exports" and status != "metadata_only":
        _matched, reason, evidence_kind = _export_contract(dataset)
        detection = {"detection": reason, "evidence_kind": evidence_kind}
    elif template is None:
        detection = {"detection": "unreviewed_source_or_dataset", "evidence_kind": "none"}
    if template is None:
        return {"template_id": "", "template_version": "1",
                "coverage": "sample", "status": status,
                "message": ("来源未登记；仅显示经安全读取的样例字段" if status == "unknown_source"
                            else "尚无足够结构证据确认作品导出；保留样例字段，未据目录名称推断字段"
                            if dataset.get("source_id") == "collected_exports"
                            else "此逻辑数据集暂无已核对的固定模板；从样例补足字段，动态范围尚未证明完整"),
                "producer_reference": "", "extension_paths": [], **detection}
    return {"template_id": template.identifier, "template_version": template.version,
            "coverage": "metadata" if status == "metadata_only" else "core",
            "status": status,
            "message": ("仅有附件属性模板，未识别或解析附件正文" if status == "metadata_only"
                        else "固定核心字段；样例补充动态字段，未提供的值不当作零或空字符串"),
            "producer_reference": template.producer,
            "extension_paths": list(template.extension_paths), **detection}


def fields(dataset):
    """Return fresh field DTOs with stable canonical JSON Pointer keys.

    ``key`` is the existing JSON Pointer syntax used by the proofreading service;
    it equals ``canonical_key`` across samples, batches and source spellings.
    ``aliases`` lists reviewed paths that the service can resolve while keeping
    the original source value and reporting its actual path. Aliases do not
    imply a unit, text-format, timezone or platform-semantic conversion.  An
    absent sample produces no fabricated value, example, zero or default.
    """
    template, _status = _select(dataset)
    if template is None:
        return []
    result = []
    for item in template.items:
        primary = _pointer(item.canonical)
        candidates = tuple(dict.fromkeys((primary, *item.aliases)))
        result.append({"key": primary, "canonical_key": primary, "label": item.label,
                       "type": item.kind, "unit": item.unit,
                       "aliases": [path for path in candidates if path != primary],
                       "nullable": item.nullable, "required": item.required,
                       "template_id": template.identifier, "template_version": template.version,
                       "origin": "template", "semantic_note": item.note,
                       "producer_reference": template.producer})
    return result

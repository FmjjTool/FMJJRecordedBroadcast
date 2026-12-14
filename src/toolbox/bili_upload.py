"""B站创作中心 UPOS 分片上传与可配置投稿。网页内部接口可能随站点变更。"""
import base64
from io import BytesIO
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
from .media_process import run_media
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from contextlib import contextmanager, ExitStack
from urllib.parse import parse_qsl, urlparse

import requests

from .bili_upload_http import Budget as UploadBudget, Session as UploadSession, UploadHTTPError, target as _http_target
from .bili_upload_history import UploadHistory as _UploadHistory, HistoryError

from toolbox.date_folders import (
    DATE_RANGE_SEP, date_folder_range, format_date_range, split_date_range,
)
from toolbox.durable_io import atomic_write_json
from toolbox.organize_engine import VIDEO_EXTS, _locked_reader
from toolbox.utils import (
    extract_date_from_filename, extract_date_range_from_filename,
)

UPLOAD_PAGE = "https://member.bilibili.com/platform/upload/video/frame"
DEFAULTS = {"title": "封茗囧菌{日期}直播全程无弹幕{分P说明}～", "desc": "",
            "tags": "封茗囧菌,直播录播", "tid": 0,
            "creation_statement": "self", "season": "封茗囧菌直播",
            "source": "", "cover": "", "date": "", "auto_publish": True, "platform": "抖子",
            "threads": 3}
SOURCE_PLATFORMS = ("抖子", "B站")
# 创作声明：网页投稿页只允许选一条。名称后面的数字是（版权类型, 是否禁止转载, 声明 ID）。
CREATION_STATEMENTS = (
    ("self", "内容为自制：未经作者允许，禁止转载", 1, 1, -1),
    ("repost", "内容为转载（原直播录播）", 2, 0, -1),
    ("none", "内容无需标注", 1, 0, -1),
    ("ai", "含有AI生成内容", 1, 0, 1),
    ("fiction", "含有虚构演绎内容", 1, 0, 2),
    ("promotion", "内容含营销信息", 1, 0, 3),
    ("opinion", "内容为个人观点，仅供参考", 1, 0, 4),
)
SEASON_LIST_API = "https://member.bilibili.com/x2/creative/web/seasons"
# 合集小节：读回稿件列表 + 追加稿件（对齐 biliup 的 season/section 契约）。
SEASON_SECTION_API = "https://member.bilibili.com/x2/creative/web/season/section"
SEASON_ADD_API = "https://member.bilibili.com/x2/creative/web/season/section/episodes/add"
# 投稿响应丢失后只读核对：稿件管理列表按状态过滤，只读最近几页。
ARCHIVE_LIST_API = "https://member.bilibili.com/x/web/archives"
ARCHIVE_STATUS = "is_pubing,pubed,not_pubed"
ARCHIVE_PAGES = 2       # 核对只看最近两页，不为一次校对翻整本稿件
ARCHIVE_WINDOW = 900    # 只认投稿尝试前 15 分钟之后创建的稿件，避免认到同日同标题的旧稿
# 预上传节点按序尝试：某个节点的域名/连接不通时换下一个，避免整场投稿卡在第 1 个分片。
UPLOAD_CDNS = ("bda2", "alia", "cos")
UPLOAD_THREADS = 3       # 并行分片线程数默认值（与 biliup 默认一致）
MAX_UPLOAD_THREADS = 8   # 并行上限：再多只会互相抢带宽，还容易触发风控
UPLOAD_ATTEMPTS = 10     # 单个分片最多尝试次数
UPLOAD_BACKOFF = 1.0     # 重试退避起点（秒），逐次翻倍、上限 8 秒


def upload_threads(value=None):
    """并行分片线程数：1～8，缺省 3。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return UPLOAD_THREADS
    return max(1, min(MAX_UPLOAD_THREADS, number))


def today_compact():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")


def normalize_platform(value):
    value = "抖子" if value in ("抖音", "douyin") else value
    return value if value in SOURCE_PLATFORMS else "抖子"


def creation_statement(value):
    """创作声明 → (名称, 版权类型, 是否禁止转载, 声明 ID)；未识别的值按自制处理。"""
    key = str(value or "").strip()
    for code, label, copyright_type, no_reprint, statement_id in CREATION_STATEMENTS:
        if key in (code, label):
            return label, copyright_type, no_reprint, statement_id
    return CREATION_STATEMENTS[0][1:]


def detect_source_platform(paths):
    """从标准录播文件名的平台字段识别一致来源；未知或混选时不猜测。"""
    aliases = {"抖音": "抖子", "抖子": "抖子", "douyin": "抖子",
               "b站": "B站", "bilibili": "B站"}
    platforms = set()
    for path in paths:
        match = re.match(r"^\d{4}-\d{2}-\d{2}(?:~\d{4}-\d{2}-\d{2})?_\d{2}-\d{2}-\d{2}_[^_]+(?:_[^_]*)*?_(?:有弹幕|无弹幕)_([^_]+)(?:_|$)", Path(path).stem)
        platform = aliases.get(match[1].casefold()) if match else ""
        if not platform:
            return ""
        platforms.add(platform)
    return next(iter(platforms)) if len(platforms) == 1 else ""


def video_path_key(path):
    """同一文件的路径标识，统一分隔符、相对段及Windows大小写。"""
    return os.path.normcase(str(Path(path).resolve()))


def unique_video_paths(paths):
    result, seen = [], set()
    for path in paths:
        key = video_path_key(path)
        if key not in seen:
            seen.add(key)
            result.append(str(Path(path)))
    return result


def unique_video_records(records):
    """保留首条记录及顺序；扫描记录优先于旧的传入记录。"""
    result, seen = [], set()
    for record in records:
        key = video_path_key(record["path"])
        if key not in seen:
            seen.add(key)
            result.append({**record, "path": str(Path(record["path"]))})
    return result


def scan_workspace_videos(work_dir):
    """只读当前工作目录的视频，跳过链接、junction 与元数据临时目录。"""
    from toolbox.rename_engine import is_standard_recording_name
    if not work_dir or not Path(work_dir).is_dir():
        return []
    root, records = Path(work_dir).resolve(), []
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not name.startswith(".fmjj-")
                         and not (Path(folder) / name).is_symlink()
                         and not getattr(Path(folder) / name, "is_junction", lambda: False)())
        for name in sorted(names):
            path = Path(folder) / name
            if path.suffix.lower() not in VIDEO_EXTS or path.is_symlink() or not path.is_file():
                continue
            date = extract_date_from_filename(name) or extract_date_from_filename(Path(folder).name) or ""
            records.append({"path": str(path), "date": date,
                            "renamed": is_standard_recording_name(name)})
    return sorted(records, key=lambda item: (item["date"], item["path"]))


def cookie_identity(cookie):
    return hashlib.sha256(cookie.encode("utf-8")).hexdigest() if cookie else ""


def credential_identity():
    from auth import get_cookie
    return cookie_identity(get_cookie("bilibili"))


def validate_renamed_videos(paths):
    pending = [Path(path).name for path in paths if not is_renamed_video(path)]
    if pending:
        raise ValueError("请先在命名投稿页完成命名，再开始投稿：" + "、".join(pending[:3]))


def is_renamed_video(path):
    from toolbox.rename_engine import is_standard_recording_name
    return is_standard_recording_name(str(path))


def multipart_count(paths, date=""):
    """只把今天同一主播/平台/弹幕版本的有效录播算作一条稿件的多个 P。"""
    today = today_compact()
    start_date, end_date = split_date_range(date)
    if len(paths) < 2:
        return 0
    if start_date:
        # 跨天范围只要包含今天，就允许今天把整场录播作为一条稿件的多个 P。
        if not start_date <= today <= (end_date or start_date):
            return 0
    groups, unique = set(), set()
    for value in paths:
        path = Path(value)
        if not is_renamed_video(path) or path.suffix.lower() not in VIDEO_EXTS:
            return 0
        file_start, file_end = extract_date_range_from_filename(path.name)
        if start_date:
            if not start_date <= file_start <= (end_date or start_date):
                return 0
        elif file_start != today:
            return 0
        # 标准交互命名中，日期/时间后是账户；直播类型和附加标题可以不同。
        match = re.match(r"^\d{4}-\d{2}-\d{2}(?:~\d{4}-\d{2}-\d{2})?_\d{2}-\d{2}-\d{2}_([^_]+)(?:_[^_]*)*?_(有弹幕|无弹幕)_([^_]+)(?:_|$)", path.stem)
        if not match:
            return 0
        platform = match[3]
        platform = "抖子" if platform in ("抖音", "抖子", "douyin") else platform
        groups.add((match[1], match[2], platform))
        try:
            if path.is_symlink() or not path.is_file() or not path.stat().st_size:
                return 0
            unique.add(os.path.normcase(str(path.resolve())))
        except OSError:
            return 0
    return len(paths) if len(groups) == 1 and len(unique) == len(paths) else 0


def load_settings():
    from toolbox.config_manager import get_config_dir
    try:
        result = json.loads((get_config_dir() / "organize.json").read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    from toolbox.config_manager import get_config_dir
    atomic_write_json(get_config_dir() / "organize.json", settings)


def date_value_for_paths(paths):
    """选中视频 → 日期文本；同一天可组成跨天范围 `20261124~20261126`。"""
    values = [extract_date_range_from_filename(Path(path).name) for path in paths]
    starts = {start for start, _end in values if start}
    if len(starts) != 1:
        return ""
    start = next(iter(starts))
    end = max((end or start) for value_start, end in values if value_start == start)
    for path in paths:
        folder_start, folder_end = date_folder_range(Path(path).parent.name)
        if folder_start == start:
            end = max(end, folder_end or start)
    return format_date_range(start, end)


def build_metadata(paths, settings):
    config = {**DEFAULTS, **settings}
    if not paths:
        raise ValueError("请先选择视频")
    ranges = [extract_date_range_from_filename(Path(path).name) for path in paths]
    file_starts = {start for start, _end in ranges if start}
    configured = str(config.get("date") or "").strip()
    configured_start, configured_end = split_date_range(configured)
    if configured and not configured_start:
        raise ValueError("日期须为 YYYYMMDD 或 YYYYMMDD~YYYYMMDD")
    if configured_start:
        start = configured_start
    elif len(file_starts) == 1:
        start = next(iter(file_starts))
    else:
        raise ValueError("无法识别同一场日期，请填写日期或按日期分组投稿")
    end = configured_end or start
    if DATE_RANGE_SEP not in configured.replace("～", DATE_RANGE_SEP):
        for file_start, file_end in ranges:
            if file_start == start:
                end = max(end, file_end or start)
        for path in paths:
            folder_start, folder_end = date_folder_range(Path(path).parent.name)
            if folder_start == start:
                end = max(end, folder_end or start)
    if end < start:
        raise ValueError("结束日期不能早于开始日期")
    from datetime import datetime
    datetime.strptime(start, "%Y%m%d")
    datetime.strptime(end, "%Y%m%d")
    compact = format_date_range(start, end)
    count = len(paths)
    parts = multipart_count(paths, compact)
    if count > 1 and not parts:
        raise ValueError("只有今天同一主播、平台、弹幕版本的多个有效录播才可组成一条分P稿件；请按条件分组或单独选择视频")
    values = {"日期": compact, "文件名": Path(paths[0]).stem, "P数": count,
              "平台": normalize_platform(config.get("platform")),
              "分P说明": (f"（分{'两' if parts == 2 else parts} p）" if parts else "")}
    try:
        title = config["title"].format(**values).strip()
        desc = config["desc"].format(**values)
    except (KeyError, ValueError, IndexError) as error:
        raise ValueError("文案模板仅支持 {日期}、{平台}、{文件名}、{P数}、{分P说明}") from error
    if not title or len(title) > 80:
        raise ValueError("标题须为 1～80 个字符")
    if len(desc) > 2000:
        raise ValueError("简介不能超过 2000 字符")
    tid = int(config.get("tid") or 0)
    if tid <= 0:
        raise ValueError("请填写投稿分区 ID（图片未提供分区）")
    tags = [tag.strip() for tag in str(config["tags"]).replace("，", ",").split(",") if tag.strip()]
    if not 1 <= len(tags) <= 12:
        raise ValueError("请填写 1～12 个标签，以逗号分隔")
    _, copyright, no_reprint, statement_id = creation_statement(config.get("creation_statement"))
    if copyright == 2 and not str(config["source"]).strip():
        raise ValueError("创作声明为“内容为转载”时请填写原直播来源链接")
    return {"title": title, "desc": desc, "tag": ",".join(tags), "tid": tid,
            "copyright": copyright, "source": config["source"] if copyright == 2 else "",
            "dynamic": "", "cover": "", "desc_format_id": 0, "interactive": 0,
            "no_reprint": no_reprint, "creation_statement": {"id": statement_id},
            "open_elec": 0, "origin_state": 0,
            "subtitles": {"lan": "", "open": 0}, "up_close_danmaku": False,
            "up_close_reply": False, "up_selection_reply": False}


class UploadError(RuntimeError):
    pass


class UploadCancelled(UploadError):
    pass


class UploadNodeError(UploadError):
    """单个 CDN 节点不可用（域名不通、连不上、初始化被拒）；还没传任何分片，可换节点重试。"""


class UploadLinkError(UploadNodeError):
    """分片阶段线路中断：已传部分会作废，换线路等于整段重传，须限量使用。"""


class UploadUncertainError(UploadError):
    """An external write may have completed; automatic replay is forbidden."""
    state = 'uncertain'


def _failure_reason(error):
    """把 requests 异常翻成一句能直接定位的失败原因。"""
    text = str(error)
    if isinstance(error, requests.exceptions.ConnectTimeout):
        return "连接超时"
    if isinstance(error, requests.exceptions.ReadTimeout):
        return "传输超时（120 秒无响应）"
    if isinstance(error, requests.exceptions.SSLError):
        return "TLS 握手失败"
    if "NameResolutionError" in text or "Name or service not known" in text \
            or "getaddrinfo failed" in text or "No address associated with hostname" in text:
        return "域名解析失败"
    if isinstance(error, requests.exceptions.Timeout):
        return "请求超时"
    if isinstance(error, requests.exceptions.ConnectionError):
        return "连接被重置或中断"
    return type(error).__name__


def _remote_hint(value, limit=60):
    """远端提示只保留可读字符并截断，不回显原始响应正文。"""
    if type(value) is not str:
        return ""
    text = "".join(char for char in value
                   if char.isprintable() and char not in '<>&"\'\\`').strip()
    return text[:limit]


class UploadHistory(_UploadHistory):
    """Compatibility owner; validation errors retain the upload error contract."""
    @contextmanager
    def connect(self, **kwargs):
        try:
            with super().connect(**kwargs) as db:
                yield db
        except HistoryError as exc:
            error = UploadError(str(exc))
            if hasattr(exc, 'receipt'):error.receipt = dict(exc.receipt)
            raise error from None

    def claim(self, key, data, **kwargs):
        try:return super().claim(key, data, **kwargs)
        except HistoryError as exc:raise UploadError(str(exc)) from None

    def save(self, key, state, data):
        try:return super().save(key, state, data)
        except HistoryError as exc:raise UploadError(str(exc)) from None

    def release(self, key):
        try:return super().release(key)
        except HistoryError as exc:raise UploadError(str(exc)) from None


class BiliUploader:
    def __init__(self, cookie=None, on_progress=None, cancel=None, history=None):
        self.managed_auth = cookie is None
        if cookie is None:
            from auth import get_cookie
            cookie = get_cookie("bilibili")
        from http.cookies import SimpleCookie
        parsed = SimpleCookie()
        if (type(cookie) is not str or len(cookie) > 16384
                or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in cookie)):
            raise UploadError('账户认证状态无效或超过大小预算，请在统一账户管理中核对')
        try:
            parsed.load(cookie)
        except Exception:
            raise UploadError('账户认证状态无法安全解析，请在统一账户管理中核对') from None
        if "SESSDATA" not in parsed or "bili_jct" not in parsed:
            raise UploadError("请先在 Cookie 管理登录 B站并启用 Cookie，需要 SESSDATA 与 bili_jct")
        self.csrf = parsed["bili_jct"].value
        if not 0 < len(self.csrf) <= 256 or any(ord(char) <= 32 or ord(char) >= 127 for char in self.csrf):
            raise UploadError('账户认证状态缺少有效请求校验值，请在统一账户管理中核对')
        self.auth_identity = cookie_identity(cookie)
        self.cancel = cancel or threading.Event()
        self._budget = UploadBudget(self._check_cancel)
        self.member = UploadSession('member', self._budget)
        self.member.headers.update({"Cookie": cookie, "User-Agent": "Mozilla/5.0",
                                    "Referer": UPLOAD_PAGE, "Origin": "https://member.bilibili.com"})
        # UPOS 客户端只携带一次性上传授权，绝不转发账号 Cookie。
        self.upos = UploadSession('upos', self._budget)
        self.probe = UploadSession('probe', self._budget)
        # 上传节点一律直连：环境代理（HTTP_PROXY/HTTPS_PROXY）常让分片 PUT 连不上，
        # 且失败时只剩一句“网络错误”，很难判断是代理还是节点的问题。
        self.upos.trust_env = False
        self._lines = None
        self.threads = UPLOAD_THREADS
        self.cancel = cancel or threading.Event()
        self.progress = on_progress or (lambda done, total, text: None)
        self.history = history or UploadHistory()
        self.task_key, self.task_state = '', ''

    def close(self):
        self.member.close()
        self.upos.close()
        self.probe.close()

    def _check_cancel(self):
        if self.cancel.is_set():
            raise UploadCancelled("已取消；本地视频保留")
        if self.managed_auth and credential_identity() != self.auth_identity:
            raise UploadCancelled("Cookie 管理的登录状态已改变，本任务已停止；请重新进入投稿窗口")

    def _json(self, session, method, url, **kwargs):
        # node=True：请求的是上传节点，失败要带上原因并允许换节点重试。
        node = kwargs.pop("node", False)
        self._check_cancel()
        try:
            response = session.request(method, url, timeout=(15, 120), allow_redirects=False, **kwargs)
        except UploadHTTPError as error:
            if error.uncertain:
                raise UploadUncertainError('外部上传请求结果不明；已停止自动重发，请核对任务状态') from None
            if node and method == 'GET':
                raise UploadNodeError('节点连接或响应未完整完成') from None
            raise UploadError('投稿连接或响应未完整完成，请核对任务状态') from None
        except requests.RequestException as error:
            reason = _failure_reason(error)
            if node:
                raise UploadNodeError(f"节点请求失败（{reason}）") from error
            raise UploadError(f"网络请求失败或超时（{reason}），请重试/检查任务状态") from error
        if node and method == 'GET' and response.status_code >= 400:
            raise UploadNodeError(f"节点返回 HTTP {response.status_code}")
        if response.status_code == 412:
            raise UploadError("B站返回 412 风控；请在官方投稿页面检查登录和验证后重试")
        if response.status_code >= 500 and method != 'GET':
            raise UploadUncertainError('外部写入返回服务端错误，结果不明；已停止自动重发')
        if response.status_code >= 400 or 300 <= response.status_code < 400:
            raise UploadError(f"接口返回 HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            if method != 'GET':
                raise UploadUncertainError('外部请求响应无效，结果不明；已停止自动重发') from None
            if node:
                raise UploadNodeError("节点未返回 JSON") from error
            raise UploadError("接口未返回 JSON，可能需要网页登录验证") from error
        if type(data) is not dict:
            if method != 'GET':
                raise UploadUncertainError('外部请求响应结构无效，结果不明；已停止自动重发')
            raise UploadError("接口响应结构发生变化")
        return data

    @staticmethod
    def _require_ok(data):
        code = data.get("code")
        if type(code) is not int or code != 0:
            detail = _remote_hint(data.get("message"))
            suffix = ""
            if type(code) is int:
                suffix = f"（code={code}" + (f"，{detail}" if detail else "") + "）"
            raise UploadError('B站接口拒绝请求或响应状态无效' + suffix)
        result = data.get('data')
        if type(result) is not dict:
            raise UploadError('B站接口数据结构无效')
        return result

    def check_account(self):
        data = self._require_ok(self._json(self.member, "GET", "https://api.bilibili.com/x/web-interface/nav"))
        if data.get('isLogin') is not True:
            raise UploadError("B站登录已失效，请重新登录")
        mid, name = data.get('mid'), data.get('uname')
        if (type(mid) is not int or not 0 < mid < 2**63
                or name is not None and (type(name) is not str or len(name) > 128
                    or any(ord(char) < 32 or 127 <= ord(char) <= 159
                           or 0xD800 <= ord(char) <= 0xDFFF for char in name))):
            raise UploadError('账号验证响应结构无效')
        return {'mid':mid, 'name':name or str(mid)}

    def creator_info(self):
        return self._require_ok(self._json(self.member, "GET",
                                           "https://member.bilibili.com/x/vupre/web/archive/pre"))

    def list_seasons(self):
        """Read a complete bounded list; incomplete or ambiguous pages fail closed."""
        seasons, seen = [], set()
        for page in range(1, 11):
            data = self._require_ok(self._json(self.member, "GET", SEASON_LIST_API,
                                               params={"pn": page, "ps": 50}))
            raw = data.get('seasons')
            if type(raw) is not list or len(raw) > 50:
                raise UploadError('合集列表结构无效，无法核实完整目标')
            for item in raw:
                if type(item) is not dict:
                    raise UploadError('合集列表结构无效')
                season = item.get('season', item)
                sections = item.get('sections', {})
                if type(season) is not dict or type(sections) is not dict:
                    raise UploadError('合集或小节结构无效')
                sid, title, parts = season.get('id'), season.get('title'), sections.get('sections', [])
                if (type(sid) is not int or not 0 < sid < 2**63 or sid in seen
                        or type(title) is not str or not 0 < len(title) <= 128
                        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in title)
                        or type(parts) is not list or len(parts) > 100):
                    raise UploadError('合集目标无效或分页重复')
                result, section_ids = [], set()
                for part in parts:
                    if (type(part) is not dict or type(part.get('id')) is not int
                            or not 0 < part['id'] < 2**63 or part['id'] in section_ids
                            or type(part.get('title')) is not str or len(part['title']) > 128
                            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in part['title'])):
                        raise UploadError('合集小节目标无效')
                    section_ids.add(part['id']);result.append({'id':part['id'], 'title':part['title']})
                seen.add(sid);seasons.append({'id':sid, 'title':title, 'sections':result})
            if len(raw) < 50:
                return seasons
        raise UploadError('合集分页超过安全预算，无法核实完整目标')

    def resolve_season(self, name):
        """合集名称 → {id, title, section_id}：先精确匹配标题，再按包含匹配。"""
        wanted = str(name or "").strip()
        if not wanted:
            return None
        seasons = self.list_seasons()
        found = [season for season in seasons if season["title"] == wanted]
        if len(found) != 1:
            raise UploadError('合集名称不存在或不唯一，请在官方页面核对')
        season = found[0]
        section = next((part for part in season["sections"] if part["title"] == "正片"),
                       season["sections"][0] if season["sections"] else None)
        if section is None:
            raise UploadError('合集没有可核实的小节，已停止添加')
        return {"id": season["id"], "title": season["title"], "section_id": section["id"]}

    def season_target(self, settings):
        """合集名称 → (目标, 提示)；查询失败只记提示，不打断这次投稿。"""
        name = str(settings.get("season", DEFAULTS["season"]) or "").strip()
        if not name:
            return None, ""
        try:
            return self.resolve_season(name), ""
        except (UploadError, KeyError, TypeError, ValueError, AttributeError) as error:
            return None, f"未能加入合集“{name}”：{error}"

    def _season_joined(self, aid, section_id):
        """读回小节稿件列表，确认 aid 已在合集；查询失败按“未加入”处理，不影响已完成的投稿。"""
        try:
            data = self._require_ok(self._json(self.member, "GET", SEASON_SECTION_API,
                                               params={"id": section_id, "sort": "desc"}))
        except (UploadError, KeyError, TypeError, ValueError):
            return False
        section, episodes = data.get("section"), data.get("episodes")
        if (type(section) is not dict or section.get("id") != section_id
                or type(episodes) is not list or len(episodes) > 2000):
            return False
        for episode in episodes:
            if type(episode) is not dict:
                return False
            if episode.get("aid") == aid:
                return True
        return False

    def _add_season_episode(self, aid, season, cid, title):
        """把稿件追加到合集小节；返回体必须 code=0，结果不明交给读回核对。"""
        payload = {"sectionId": season["section_id"],
                   "episodes": [{"aid": aid, "cid": cid, "title": title, "charging_pay": 0}],
                   "csrf": self.csrf}
        try:
            data = self._json(self.member, "POST", SEASON_ADD_API,
                              params={"csrf": self.csrf}, json=payload)
        except UploadUncertainError:
            return      # 结果不明交给读回核对，不在这里断言失败
        # 成功时 data 常为 null，不能按“必须有 data 对象”校验；非 0 才交给统一报错。
        if data.get("code") != 0:
            self._require_ok(data)

    def attach_season(self, aid, season, title, cid=0):
        """投稿成功后把稿件放进合集；是否成功以读回小节稿件列表为准。"""
        aid, section_id = int(aid), int(season["section_id"])
        if self._season_joined(aid, section_id):
            return
        if type(cid) is not int or not 0 < cid < 2**63:
            raise UploadError('缺少稿件分P标识，未能加入合集')
        # 只写一次：重复追加同一条稿件可能生成重复小节条目，宁可报告未确认。
        self._add_season_episode(aid, season, cid, title)
        for _wait in range(3):
            if self._season_joined(aid, section_id):
                return
            if self.cancel.wait(1):
                raise UploadCancelled('已取消；本地视频保留') from None
        raise UploadError('合集加入后未能读回确认')

    def restore_season(self, key, season_name):
        """已投稿任务补加合集：核对账号与任务后追加小节并读回确认，不改动已发布内容。"""
        if type(key) is not str or re.fullmatch('[a-f0-9]{64}', key) is None:
            raise UploadError('投稿任务标识无效')
        name = str(season_name or '').strip()
        if not name:
            raise UploadError('请先在“加入合集”里选择要补加的合集')
        try:
            records = self.history.recent()
        except UploadError:
            raise UploadError('无法读取投稿历史，已停止补加合集') from None
        row = next((item for item in records if item[0] == key), None)
        if row is None:
            raise UploadError('投稿任务不在最近记录里，无法补加合集')
        state, data = row[1], row[2]
        if state != 'published':
            raise UploadError('只有已投稿的任务可以补加合集')
        result = data.get('result') if type(data) is dict else None
        aid = result.get('aid') if type(result) is dict else None
        if type(aid) is not int or not 0 < aid < 2**63:
            raise UploadError('该任务缺少稿件编号，无法补加合集')
        recorded = data.get('account') if type(data.get('account')) is dict else {}
        if self.check_account()['mid'] != recorded.get('mid'):
            raise UploadError('当前账号与投稿时的账号不一致，已停止补加合集')
        videos = data.get('videos')
        cid = (videos[0].get('cid') if type(videos) is list and videos
               and type(videos[0]) is dict else None)
        if type(cid) is not int or not 0 < cid < 2**63:
            raise UploadError('该任务缺少分P标识，无法补加合集')
        season, note = self.season_target({'season': name})
        if season is None:
            raise UploadError(note or f'未能匹配合集“{name}”')
        self.attach_season(aid, season, str(data.get('title') or ''), cid=cid)
        return {'aid': aid, 'season': str(season.get('title') or name)}

    def _upload_video(self, path, complete_before, total_size):
        """按线路依次尝试（参考 biliup）：一条线路整段失败才换下一条，避免重复上传。"""
        path = Path(path)
        size = path.stat().st_size
        before = (size, path.stat().st_mtime_ns)
        lines = self._upload_lines()
        failures = []
        switched = 0
        for position, line in enumerate(lines):
            name = str(line.get("upcdn") or "upos")
            try:
                return self._upload_via_line(path, size, before, line, complete_before, total_size)
            except UploadLinkError as error:
                # 已经传了一部分才断线：换线路意味着整段重传，只允许有限次数。
                switched += 1
                failures.append(f"{name}：{error}")
                if switched >= 2 or position + 1 >= len(lines):
                    raise UploadError("上传线路都没能完成（" + "；".join(failures) +
                                      "）；分片阶段已换过 " + str(switched) + " 条线路，本地视频保留") from None
                following = str(lines[position + 1].get("upcdn") or "下一条")
                self.progress(complete_before, total_size,
                              f"{name} 分片连接中断（{error}），改用 {following} 线路从头重传 {path.name}")
            except UploadNodeError as error:
                failures.append(f"{name}：{error}")
                if position + 1 < len(lines):
                    following = str(lines[position + 1].get("upcdn") or "下一条")
                    self.progress(complete_before, total_size,
                                  f"{name} 线路不可用（{error}），改用 {following} 重试 {path.name}")
        raise UploadError("上传线路都没能完成（" + "；".join(failures) + "）；本地视频保留")

    def _upload_lines(self):
        """预上传线路：优先用 B 站 ?r=probe 的实测结果，失败再退回固定清单。"""
        if self._lines is None:
            self._lines = self._probe_lines()
        return self._lines or [{"upcdn": cdn, "probe_version": "20211012"} for cdn in UPLOAD_CDNS]

    def _probe_lines(self):
        """Bounded credential-free probes; fixed CDN fallback remains available."""
        try:
            data = self._json(self.member, "GET", "https://member.bilibili.com/preupload",
                              params={"r": "probe"})
        except UploadError:
            return []
        raw = data.get('lines')
        if type(raw) is not list or len(raw) > 32:
            return []
        lines = []
        for line in raw:
            if type(line) is not dict or line.get('os') != 'upos':
                continue
            query, url = line.get('query'), line.get('probe_url')
            if type(query) is not str or len(query) > 256 or type(url) is not str or len(url) > 4096:
                continue
            try:pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
            except ValueError:continue
            values = dict(pairs)
            if (len(values) != len(pairs) or set(values) - {'upcdn', 'probe_version'}
                    or re.fullmatch('[A-Za-z0-9_-]{1,32}', values.get('upcdn', '')) is None
                    or 'probe_version' in values and re.fullmatch('[0-9]{8}', values['probe_version']) is None):
                continue
            url = 'https:' + url if url.startswith('//') else url
            lines.append({'query':query, 'probe_url':url, 'params':values})
            if len(lines) == 8:break
        if not lines:
            return []
        costs = {}

        def cost(line):
            start = time.monotonic()
            try:
                response = self.probe.get(line['probe_url'], timeout=(2, 3), allow_redirects=False)
                if not 200 <= response.status_code < 300:return None
            except (UploadHTTPError, UploadError):
                return None
            return time.monotonic() - start

        pool = ThreadPoolExecutor(max_workers=min(8, len(lines)))
        try:
            jobs = {pool.submit(cost, line): line for line in lines}
            for job in as_completed(list(jobs), timeout=6):
                try:
                    value = job.result()
                except Exception:
                    continue
                if value is not None:
                    costs[str(jobs[job]["query"])] = value
        except Exception:
            pass
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        ordered = sorted(lines, key=lambda line: costs.get(str(line["query"]), float("inf")))
        return [dict(line['params']) for line in ordered if line['query'] in costs]

    def _upload_via_line(self, path, size, before, line, complete_before, total_size):
        pre = self._json(self.member, "GET", "https://member.bilibili.com/preupload", params={
            "profile": "ugcfx/bup", "name": path.name, "size": size, "r": "upos", "ssl": 0,
            "version": "2.14.0", "build": "2100400", "probe_version": "20211012", **line})
        if type(pre.get('OK')) is not int or pre['OK'] != 1:
            raise UploadError("预上传被拒绝，请在官方投稿页面检查账号")
        endpoint = str(pre.get("endpoint") or "")
        endpoint = "https:" + endpoint if endpoint.startswith("//") else endpoint
        host = urlparse(endpoint)
        try:_http_target(endpoint, 'upos', 'POST')
        except UploadHTTPError:raise UploadNodeError('返回了无法识别的上传地址') from None
        if host.path not in ('', '/') or host.query or host.fragment:
            raise UploadNodeError("返回了无法识别的上传地址")
        uri = str(pre.get("upos_uri") or "")
        if (not uri.startswith("upos://") or len(uri) > 4096 or any(char in uri for char in '?#\\')
                or any(ord(char) <= 32 or ord(char) >= 127 for char in uri)
                or any(part in ("", ".", "..") for part in uri[7:].split("/"))):
            raise UploadNodeError("返回的文件标识不合法")
        url = endpoint.rstrip("/") + "/" + uri[7:]
        auth, chunk_size, biz_id = pre.get('auth'), pre.get('chunk_size'), pre.get('biz_id')
        if type(auth) is not str or not 0 < len(auth) <= 8192 or any(ord(char) < 32 or ord(char) >= 127 for char in auth):
            raise UploadNodeError('上传临时授权无效')
        headers = {'x-upos-auth':auth}
        if (type(chunk_size) is not int or not 1 <= chunk_size <= 64 * 1024 * 1024
                or math.ceil(size / chunk_size) > 32768 or type(biz_id) is not int or not 0 < biz_id < 2**63):
            raise UploadNodeError("返回的分片大小不合法")
        init = self._json(self.upos, "POST", url, headers=headers, node=True, params={
            "uploads": "", "output": "json", "profile": "ugcfx/bup", "filesize": size,
            "partsize": chunk_size, "biz_id": pre["biz_id"]})
        if (type(init.get('OK')) is not int or init['OK'] != 1 or type(init.get('upload_id')) is not str
                or not 0 < len(init['upload_id']) <= 512 or any(ord(char) < 32 for char in init['upload_id'])):
            raise UploadUncertainError('上传初始化响应未能确认结果，已停止自动重发')
        chunks = math.ceil(size / chunk_size)
        parts = self._upload_chunks(url, headers, path, chunk_size, chunks, size,
                                    init["upload_id"], complete_before, total_size)
        if (path.stat().st_size, path.stat().st_mtime_ns) != before:
            raise UploadError("上传期间视频变化，本次不投稿")
        # 初始化与分片传输之间可能相隔很久；服务端会回收空闲连接，
        # 但本地 socket 仍可能看起来可用。合并请求必须重新建连，
        # 只丢弃已完成请求的连接，不重发任何已开始的外部写入。
        self.upos.discard_connections()
        result = self._json(self.upos, 'POST', url, headers=headers, json={'parts':parts}, params={
            'output':'json', 'name':path.name, 'profile':'ugcfx/bup',
            'uploadId':init['upload_id'], 'biz_id':biz_id})
        if type(result.get('OK')) is not int or result['OK'] != 1:
            raise UploadUncertainError('分片合并未能确认完整成功，已停止自动重发')
        key = result.get('key')
        if (type(key) is not str or not 0 < len(key) <= 4096 or any(ord(char) <= 32 or ord(char) >= 127 for char in key)
                or any(char in key for char in '?#\\') or any(part in ('', '.', '..') for part in key.lstrip('/').split('/'))):
            raise UploadUncertainError('分片合并未返回有效文件标识，结果不明')
        return {"filename": os.path.splitext(str(result["key"]).lstrip("/"))[0],
                "title": path.stem[:80], "desc": "", "cid": pre["biz_id"]}

    def _upload_chunks(self, url, headers, path, chunk_size, chunks, size, upload_id,
                       complete_before, total_size):
        """多线程并行传分片：单连接被限速、网关空闲超时时更快，也不容易整段卡住。

        连接失败只把该分片放回待补传队列，其余分片继续；同一 upload_id 内最多补传
        两轮。只有结果不明才立即停止——那才可能已经被服务端接收。
        """
        if type(chunks) is not int or not 1 <= chunks <= 32768:
            raise UploadError('上传分片数量超过预算')
        parts = [None] * chunks
        errors, lock = [], threading.Lock()
        fatal, stopped = [], threading.Event()
        finished = [0]

        def run(numbers):
            """并发上传给定分片号，返回连接失败、值得再补一轮的分片号。"""
            queue = list(numbers)
            cursor = [0]
            retry = []

            def worker():
                while not self.cancel.is_set() and not stopped.is_set():
                    with lock:
                        if cursor[0] >= len(queue):
                            return
                        number = queue[cursor[0]]
                        cursor[0] += 1
                    start = number * chunk_size
                    try:
                        with open(path, "rb") as stream:
                            stream.seek(start)
                            chunk = stream.read(chunk_size)
                    except OSError as error:
                        with lock:
                            errors.append((number, f"读取文件失败（{error}）", 0))
                        return
                    if not chunk:
                        with lock:
                            errors.append((number, "上传期间文件被截断", 0))
                        return
                    try:
                        response, reason = self._put_chunk(url, headers, chunk, upload_id,
                                                           number, chunks, start, size)
                    except UploadUncertainError as error:
                        with lock:fatal.append(error)
                        stopped.set()
                        return
                    except UploadLinkError:
                        # 连接始终没建立，服务端没收到：留到下一轮只补这一片。
                        with lock:retry.append(number)
                        continue
                    except Exception as error:
                        with lock:fatal.append(error)
                        stopped.set()
                        return
                    if reason:
                        with lock:
                            errors.append((number, reason,
                                           response.status_code if response is not None else 0))
                        return
                    etag = response.headers.get('ETag', '').strip('"')
                    # ETag 只是合并时的辅助标识：个别线路不返回或返回异常值时
                    # 保留空值继续合并，避免一个可选响应头把整场投稿判成“结果不明”。
                    if len(etag) > 1024 or any(ord(char) < 32 for char in etag):
                        etag = ''
                    parts[number] = {"partNumber": number + 1, "eTag": etag}
                    with lock:
                        finished[0] += 1
                        done = finished[0]
                    try:
                        self.progress(min(total_size, complete_before + done * chunk_size),
                                      total_size, f"上传 {path.name} · {done}/{chunks}")
                    except Exception:
                        with lock:fatal.append(UploadError('上传进度回调未完整完成，已停止本次任务'))
                        stopped.set();return

            threads = [threading.Thread(target=worker, daemon=True)
                       for _ in range(max(1, min(self.threads, len(queue))))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            return retry

        pending = run(range(chunks))
        self._check_cancel()
        rounds = 0
        while pending and not fatal and not errors and rounds < 2:
            rounds += 1
            self.progress(min(total_size, complete_before + finished[0] * chunk_size), total_size,
                          f"上传 {path.name} · 补传 {len(pending)} 个失败分片（第 {rounds}/2 轮）")
            pending = run(pending)
            self._check_cancel()
        if fatal:
            unknown = next((error for error in fatal if isinstance(error, UploadUncertainError)), None)
            if unknown is not None:raise unknown
            if isinstance(fatal[0], UploadError):raise fatal[0]
            raise UploadError('上传工作线程未完整完成，已停止本次任务')
        if errors:
            number, reason, status = sorted(errors)[0]
            detail = f"第 {number + 1}/{chunks} 个分片上传失败（{reason}）"
            # 4xx 多半是鉴权/参数问题，换线路没用；5xx、超时、断连、504 网关超时都算线路故障。
            if 400 <= status < 500 and status not in (408, 429):
                raise UploadError(detail + "；本地视频保留")
            raise UploadError(detail + '；已停止本次任务')
        if pending:
            raise UploadLinkError(f"{len(pending)} 个分片连接失败（单分片重试 5 次、"
                                  f"补传 {rounds} 轮仍未恢复）")
        if any(part is None for part in parts):
            raise UploadError('上传缺少完整分片，已拒绝合并')
        return parts

    def _put_chunk(self, url, headers, chunk, upload_id, number, chunks, start, size):
        """One bounded PUT; 连接阶段失败（请求未发出）可安全重试，结果不明绝不重发。"""
        for attempt in range(6):
            self._check_cancel()
            response = None
            try:
                response = self.upos.put(url, data=chunk, headers=headers, timeout=(15, 120),
                    allow_redirects=False, params={"partNumber": number + 1, "uploadId": upload_id,
                        "chunk": number, "chunks": chunks, "size": len(chunk), "start": start,
                        "end": start + len(chunk), "total": size})
                text = response.text.strip()
            except UploadHTTPError as error:
                if error.uncertain or response is not None:
                    raise UploadUncertainError('分片上传结果不明，已停止自动重发') from None
                # 连接都没建立起来，服务端必然没收到：退避后只重传这一个分片，
                # 不要因为一次抖动把已经传了几分钟的前面分片全部作废。
                if attempt < 5:
                    if self.cancel.wait(2 ** attempt):
                        raise UploadCancelled('已取消；本地视频保留') from None
                    continue
                raise UploadLinkError(f"第 {number + 1}/{chunks} 个分片连接失败（网络中断或超时，"
                                      "重试 5 次仍未恢复）") from None
            if 200 <= response.status_code < 300 and text in ('', 'MULTIPART_PUT_SUCCESS'):
                return response, ''
            if response.status_code >= 500 or 200 <= response.status_code < 400:
                raise UploadUncertainError('分片响应未能确认写入结果，已停止自动重发')
            return response, f'HTTP {response.status_code}'

    def _upload_cover(self, video, cover):
        from .image_safety import image_jpeg
        from .recording_file_store import recording_directory, recording_temporary_directory
        from .utils import find_ffmpeg_exe
        self._check_cancel()
        def normalized(content):
            data = image_jpeg(content, width=1920, height=1080, quality=90,
                              jpeg_bytes=2 * 1024**2, max_bytes=20 * 1024**2,
                              max_pixels=20000000, max_side=8192,
                              allowed_formats=('JPEG', 'PNG', 'WEBP', 'BMP'),
                              check=self._check_cancel)
            if not 0 < len(data) <= 2 * 1024**2:
                raise UploadError('封面超过大小预算')
            return data
        try:
            if cover:
                path = Path(cover)
                if not path.is_absolute() or path.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}:
                    raise UploadError('封面路径或格式无效')
                with recording_directory(path.parent) as source:
                    source.snapshot(path.name, for_external=True)
                    image_data = normalized(source.read(path.name, 20 * 1024**2))
            else:
                with recording_temporary_directory() as owner:
                    with owner.external_output() as stage:
                        result = run_media([find_ffmpeg_exe(), '-v', 'error', '-ss', '0', '-i', str(video),
                            '-frames:v', '1', '-vf', 'scale=1280:-2', '-f', 'image2', '-vcodec', 'mjpeg',
                            '-fs', str(2 * 1024**2), '-y', str(stage.path)],
                            capture_output=True, timeout=60, cancel=self.cancel.is_set, max_output_bytes=65536)
                        if result.returncode:raise UploadError('视频首帧提取未完整完成')
                        with owner.seal_external(stage, 2 * 1024**2):
                            with open(stage.path, 'rb') as stream:content = stream.read(2 * 1024**2 + 1)
                            image_data = normalized(content)
        except UploadError:
            raise
        except Exception:
            self._check_cancel()
            raise UploadError('封面未能安全读取或生成，已停止上传') from None
        self._check_cancel()
        data_uri = 'data:image/jpeg;base64,' + base64.b64encode(image_data).decode('ascii')
        data = self._require_ok(self._json(self.member, 'POST', 'https://member.bilibili.com/x/vu/web/cover/up',
            data={'cover':data_uri, 'csrf':self.csrf}))
        url = data.get('url')
        if type(url) is not str or not 0 < len(url) <= 4096:
            return "", "B站封面接口没有返回有效地址，本次改为不带封面投稿"
        # B站常返回 http:// 或 // 开头的封面地址，统一升级到受控 HTTPS 再核对。
        url = 'https:' + url if url.startswith('//') else url
        url = 'https://' + url[7:] if url.startswith('http://') else url
        try:_http_target(url, 'cover', 'GET')
        except UploadHTTPError:
            # 封面只是装饰，域名没收录不该拦住整场投稿：丢弃封面继续，B站会自动截帧。
            return "", "B站返回的封面地址不在受控域名内，本次改为不带封面投稿"
        return url, ""

    def recorded_aids(self):
        """本机已登记的稿件 aid；读不到历史返回 None，调用方不得据此认领稿件。"""
        try:
            records = self.history.recent()
        except UploadError:
            return None
        aids = set()
        for _key, _state, data in records:
            result = data.get('result') if type(data) is dict else None
            if type(result) is dict and type(result.get('aid')) is int:
                aids.add(result['aid'])
        return aids

    def confirm_submitted(self, title, not_before):
        """投稿请求结果不明时，用稿件列表只读核对是否已经收稿。

        返回 (result, checked)：checked 为 True 表示列表结构已核实；
        result 为 {'aid','bvid'} 才代表确认收稿。网络或结构异常一律
        (None, False)，让调用方继续保留“结果不明”的防重状态。
        """
        wanted = str(title or '').strip()[:80]
        if not wanted:
            return None, False
        for page in range(1, ARCHIVE_PAGES + 1):
            try:
                data = self._require_ok(self._json(self.member, "GET", ARCHIVE_LIST_API,
                                                   params={"status": ARCHIVE_STATUS, "pn": page}))
            except UploadError:
                return None, False
            meta, audits = data.get('page'), data.get('arc_audits')
            if (type(meta) is not dict or type(meta.get('ps')) is not int or not 0 < meta['ps'] <= 100
                    or type(meta.get('count')) is not int or meta['count'] < 0):
                return None, False
            if audits is None:
                if meta['count'] == 0:
                    return None, True
                return None, False
            if type(audits) is not list or len(audits) > meta['ps']:
                return None, False
            for item in audits:
                archive = item.get('Archive') if type(item) is dict else None
                if type(archive) is not dict:
                    return None, False
                aid, bvid, name = archive.get('aid'), archive.get('bvid'), archive.get('title')
                if (type(aid) is not int or not 0 < aid < 2**63 or type(bvid) is not str
                        or re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid) is None
                        or type(name) is not str):
                    return None, False
                created = archive.get('ptime') if type(archive.get('ptime')) is int else archive.get('ctime')
                if (type(created) is int and created >= not_before
                        and name.strip()[:80] == wanted):
                    return {"aid": aid, "bvid": bvid}, True
            if len(audits) < meta['ps'] or page * meta['ps'] >= meta['count']:
                return None, True
        return None, True

    def run(self, paths, settings, *, expected=None):
        from .recording_file_store import recording_directory
        if (type(paths) is not list or not 1 <= len(paths) <= 20 or type(settings) is not dict
                or any(not isinstance(path, (str, Path)) for path in paths)):
            raise UploadError('投稿参数格式无效')
        if any(not Path(path).is_absolute() or '..' in Path(path).parts for path in paths):
            raise UploadError('视频路径无效')
        if len({str(Path(path)).casefold() for path in paths}) != len(paths):
            raise UploadError('视频路径重复')
        if expected is not None and (type(expected) is not dict
                or set(expected) != {'account', 'metadata', 'season', 'auth_identity'}):
            raise UploadError('投稿确认快照无效')
        validate_renamed_videos(paths)
        self.threads = upload_threads(settings.get("threads"))
        # 在封面/分片/提交期间阻止 Windows 写入，防止暂停写盘的录制视频被当成整场。
        with ExitStack() as readers:
            total_bytes, sources = 0, []
            source_deadline = time.monotonic() + 240
            def source_check():
                self._check_cancel()
                if time.monotonic() >= source_deadline:
                    raise UploadError('投稿内容校验超过时间预算，请缩小选择范围')
            for path in paths:
                source_check()
                owner = readers.enter_context(recording_directory(Path(path).parent))
                info = owner.snapshot(Path(path).name, for_external=True)
                if not 0 < info['size'] <= 64 * 1024**3:
                    raise UploadError('视频为空或超过大小预算')
                total_bytes += info['size']
                if total_bytes > 256 * 1024**3:
                    raise UploadError('单次投稿视频总量超过安全预算')
                digest = owner.hash(Path(path).name, 64 * 1024**3,
                                    expected=info, check=source_check)
                sources.append({'path':str(Path(path).resolve()), 'sha256':digest,
                                **owner.snapshot(Path(path).name)})
            return self._run_locked(paths, settings, expected=expected, sources=sources)

    def _run_locked(self, paths, settings, *, expected=None, sources=None):
        paths = [Path(path).resolve() for path in paths]
        metadata = build_metadata(paths, settings)
        snapshots = []
        for path in paths:
            if not path.is_file() or path.suffix.lower() not in VIDEO_EXTS or path.is_symlink():
                raise UploadError("只支持普通视频文件")
            stat = path.stat()
            if not stat.st_size:
                raise UploadError("不能上传空视频")
            if time.time_ns() - stat.st_mtime_ns < 30 * 10**9:
                raise UploadError("视频最近仍有写入，请等待录制结束至少30秒后上传")
            snapshots.append((str(path), stat.st_size, stat.st_mtime_ns))
        account = self.check_account()
        season, season_note = self.season_target(settings)
        if expected is not None:
            if (account != expected['account'] or metadata != expected['metadata']
                    or self.auth_identity != expected['auth_identity']):
                raise UploadError('账号或投稿内容已变化，请重新预检确认')
            if season != expected['season'] or season_note:
                raise UploadError('合集目标已变化或无法核实，请重新预检确认')
        legacy_identity = json.dumps([account['mid'], snapshots], ensure_ascii=False).encode('utf-8')
        legacy_key = hashlib.sha256(legacy_identity).hexdigest()
        if type(sources) is not list or len(sources) != len(paths):
            raise UploadError('投稿内容快照无效')
        identity = json.dumps([account['mid'], 'sha256-v2', sources],
                              ensure_ascii=False, sort_keys=True).encode('utf-8')
        key = hashlib.sha256(identity).hexdigest()
        task = self.history.claim(key, {"title": metadata["title"], "account": account,
                                       "paths": [str(path) for path in paths], "sources":sources,
                                       "videos": []}, legacy_key=legacy_key)
        self.task_key, self.task_state = key, 'uploading'
        status = "failed"
        joined = ""
        attempted_at = 0
        try:
            videos = task.get('videos')
            if type(videos) is not list or len(videos) > len(paths):
                raise UploadError('投稿历史的分片列表无效，已停止复用')
            for index, video in enumerate(videos):
                if (type(video) is not dict or set(video) != {'filename', 'title', 'desc', 'cid'}
                        or type(video['filename']) is not str or not 0 < len(video['filename']) <= 4096
                        or any(ord(char) <= 32 or ord(char) >= 127 for char in video['filename'])
                        or any(char in video['filename'] for char in '?#\\')
                        or any(part in ('', '.', '..') for part in video['filename'].split('/'))
                        or video['title'] != paths[index].stem[:80] or video['desc'] != ''
                        or type(video['cid']) is not int or not 0 < video['cid'] < 2**63):
                    raise UploadError('投稿历史的已上传内容无法安全核实，已停止复用')
            # 封面接口只上传图片资源、不会创建稿件，失败重试不会产生重复投稿；
            # 这里不升级成“结果不明”的防重状态，避免一次封面超时把整场投稿锁死。
            try:
                metadata["cover"], cover_note = self._upload_cover(paths[0], settings.get("cover") or "")
            except UploadUncertainError as error:
                raise UploadError(f"封面未能确认上传成功（{error}）；此时还没有创建稿件，可直接重试") from None
            total = sum(item[1] for item in snapshots)
            completed = 0
            for index, path in enumerate(paths):
                if index >= len(task["videos"]):
                    task["videos"].append(self._upload_video(path, completed, total))
                    self.history.save(key, "uploading", task)
                completed += snapshots[index][1]
            for path, size, mtime in snapshots:
                current = Path(path).stat()
                if (current.st_size, current.st_mtime_ns) != (size, mtime):
                    raise UploadError("视频已变化，本次不投稿")
            metadata["videos"] = task["videos"]
            if not settings.get("auto_publish", True):
                status = "uploaded"
                return {"state": status, "task": key, "title": metadata["title"],
                        "season_note": season_note, "cover_note": cover_note}
            self._check_cancel()
            metadata["csrf"] = self.csrf
            # 从此处开始，超时/取消均不能证明服务器未收稿，禁止自动重发。
            status = "uncertain"
            self.history.save(key, "submitting", task)
            attempted_at = int(time.time()) - ARCHIVE_WINDOW
            response = self._json(self.member, "POST", "https://member.bilibili.com/x/vu/web/add/v3",
                                   params={"csrf": self.csrf}, json=metadata)
            if type(response.get('code')) is not int:
                raise UploadUncertainError('投稿响应状态无效，结果不明')
            if response['code'] != 0:
                self._require_ok(response)
            raw_result = response.get('data')
            if type(raw_result) is not dict:
                raise UploadUncertainError('投稿响应缺少完整稿件标识，结果不明')
            aid, bvid = raw_result.get('aid'), raw_result.get('bvid')
            if (aid is not None and (type(aid) is not int or not 0 < aid < 2**63)
                    or bvid is not None and (type(bvid) is not str or re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid) is None)
                    or aid is None and bvid is None):
                raise UploadUncertainError('投稿响应没有有效稿件标识，结果不明')
            result = {key:value for key,value in (('aid',aid), ('bvid',bvid)) if value is not None}
            if season and result.get("aid"):
                try:
                    first = metadata["videos"][0] if metadata.get("videos") else {}
                    self.attach_season(result["aid"], season, metadata["title"], cid=first.get("cid"))
                    joined = season.get("title", "")
                except (UploadError, KeyError, TypeError, ValueError) as error:
                    season_note = (f"已投稿成功，但合集“{season['title']}”未能加入：{error}；"
                                   "可稍后在 B站投稿管理里手动加入该合集")
            task["result"] = result
            status = "published"
            return {"state": status, **result, "task": key, "title": metadata["title"],
                    "season": joined, "season_note": season_note,
                    "cover_note": cover_note}
        except UploadUncertainError as error:
            if status == 'uncertain':
                # 只有 add/v3 已经发出时才可能产生稿件，必须保留防重状态。
                task['uncertain_stage'] = 'external_write'
                # 投稿响应丢失不等于投稿失败：先只读核对稿件列表，能确认收稿就直接收口。
                result, checked = (None, False)
                if attempted_at and not self.cancel.is_set():
                    result, checked = self.confirm_submitted(metadata["title"], attempted_at)
                known = self.recorded_aids() if result is not None else None
                if result is not None and known is not None and result["aid"] not in known:
                    task['result'] = result
                    status = 'published'
                    return {"state": status, **result, "task": key, "title": metadata["title"],
                            "season": "", "season_note": season_note, "cover_note": cover_note,
                            "recovered_note": "投稿响应丢失，已按稿件列表核对确认收稿；"
                                              "合集如需加入请在 B站投稿管理核对"}
                if checked and result is None:
                    raise UploadUncertainError(
                        '投稿响应丢失；已核对稿件列表未见本次稿件，可在上传历史解除防重后重试') from None
                raise
            # 分片、合并、封面阶段都不会创建稿件：保持可重试，不要求人工核对。
            raise UploadError(f"{error}；此时还没有创建稿件，可直接重试") from None
        finally:
            self.task_state = status
            try:
                self.history.save(key, status, task)
            except UploadError as error:
                error.state = status
                error.result = {'state':status, 'task':key, 'history_verified':False,
                                **task.get('result', {})}
                raise

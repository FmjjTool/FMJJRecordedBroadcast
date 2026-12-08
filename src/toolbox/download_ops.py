"""下载共享操作（对应原版 info_pages / download_page 中重复的下载逻辑）。

供「已获取」「账号获取」等页共用：条目分组、B站分类、画质映射、
抖音直链刷新、多平台 URL 解析、B站下载执行、非 B站媒体下载。
"""

import os
import random
import re
import time

from toolbox.config_manager import get_export_subdir

# 纯 BV号/AV号 输入（不带域名前缀）
_BARE_BV_RE = re.compile(r"^bv([a-zA-Z0-9]{10})$", re.IGNORECASE)
_BARE_AV_RE = re.compile(r"^av(\d+)$", re.IGNORECASE)

# 分享口令文本中提取 URL（ASCII URL 字符集，遇中文/空白自然截断）
_URL_IN_TEXT_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")


def extract_share_url(text: str) -> str:
    """整段分享口令 → 第一条 URL；纯 URL / 纯 BV号输入原样返回。"""
    s = text.strip()
    m = _URL_IN_TEXT_RE.search(s)
    if m:
        return m.group(0).rstrip(".,;:!?")
    return s


def _normalize_bare_bili_id(url: str) -> str:
    """纯 BV/AV 号 → 标准 B站视频 URL（bv 前缀大写，ID 正文保持原样）。"""
    s = url.strip()
    m = _BARE_BV_RE.match(s)
    if m:
        return f"https://www.bilibili.com/video/BV{m.group(1)}"
    m = _BARE_AV_RE.match(s)
    if m:
        return f"https://www.bilibili.com/video/av{m.group(1)}"
    return url

# multi_downloader 返回的中文平台名 → 英文标识（COLLECTED / 下载目录共用英文键）
MULTI_PLATFORM_EN = {
    "抖音": "douyin",
    "微博": "weibo",
    "小红书": "xiaohongshu",
    "快手": "kuaishou",
    "好看视频": "haokan",
    "微视": "weishi",
    "梨视频": "pear",
    "皮皮搞笑": "pipigx",
}


def parse_url_info(url: str):
    """解析单条 URL → VideoInfo（账号获取页批量输入用）。

    B站/抖音/微博走完整解析器（信息全），其余 7 个视频平台（小红书/快手/
    好看/微视/梨视频/皮皮搞笑）走 multi_downloader 构造最小 VideoInfo。
    支持整段分享口令（含"复制打开抖音极速版…"等文字）自动提取其中的 URL。
    无法识别时抛 ValueError。
    """
    from platforms import URLRecognizer, get_parser
    from platforms.base import VideoInfo, now_str

    url = extract_share_url(url)
    url = _normalize_bare_bili_id(url)
    platform = URLRecognizer.recognize(url)
    parser = get_parser(platform) if platform else None
    if parser:
        info = parser.parse(url)
        if not info:
            raise ValueError("获取失败（可能反爬，需 Cookie）")
        # 空壳防护：无标题/作者/图集/封面的"成功"是风控中间页或已删内容，
        # 不能当结果展示并入库（下载必然 0 个文件，还误导"获取成功"）
        if not (info.title or info.author or info.images or info.cover_url):
            raise ValueError("获取失败：内容可能已删除、被风控拦截或需要 Cookie")
        return info

    from multi_downloader import parse_video
    d = parse_video(url)  # 无法识别的域名抛 ValueError
    if not (d.get("title") or d.get("author") or d.get("images") or d.get("video_url")):
        raise ValueError("获取失败：链接可能不是作品页或内容已被删除")
    info = VideoInfo(
        platform=MULTI_PLATFORM_EN.get(d.get("platform", ""), d.get("platform") or "unknown"),
        kind="video",
        video_id=str(d.get("video_id") or url[:64]),
        title=d.get("title", ""),
        author=d.get("author", ""),
        author_id=str(d.get("author_id", "") or ""),
        play_count=int(d.get("play_count", 0) or 0),
        like_count=int(d.get("like_count", 0) or 0),
        comment_count=int(d.get("comment_count", 0) or 0),
        cover_url=d.get("cover_url", ""),
        video_url=d.get("video_url", ""),
        publish_time=d.get("publish_time", ""),
        raw_url=url,
        fetched_at=now_str(),
    )
    if d.get("images"):
        info.images = d["images"]
    return info


def resolve_items(items):
    """按平台分组：返回 (bili_items, non_bili_items)。"""
    bili = [i for i in items if i.platform == "bilibili"]
    non_bili = [i for i in items if i.platform != "bilibili"]
    return bili, non_bili


def classify_bili(bili_items):
    """分类 B站条目：图文动态(draw)走图片，视频(bv/av/AV动态)走 playurl。"""
    bv_items, draw_items = [], []
    for info in bili_items:
        vid = info.video_id or ""
        rd = info.raw_data or {}
        rtype = (rd.get("type", "") or "").upper()
        if vid.startswith("dyn_") and "DRAW" in rtype:
            draw_items.append(info)
        elif vid.startswith("dyn_") and "AV" in rtype:
            major = ((rd.get("modules", {}) or {}).get("module_dynamic", {}) or {}).get("major", {}) or {}
            arch = major.get("archive", {}) or {}
            real_bvid = arch.get("bvid", "")
            if real_bvid:
                info.video_id = real_bvid
            bv_items.append(info)
        elif vid.startswith("BV") or vid.lower().startswith("av"):
            bv_items.append(info)
        else:
            draw_items.append(info)  # 兜底当动态
    return bv_items, draw_items


def quality_to_qn(label):
    """画质下拉选项 → B站 qn 编号。最高画质返回 None（B站自动选最高）。"""
    return {"8K": 127, "杜比视界": 126, "HDR": 125, "4K": 120,
            "1080P60": 116, "1080P": 80, "720P": 64, "480P": 32}.get(label)


def refresh_douyin_urls(items, quality):
    """抖音条目重新解析拿新直链（存量直链有时效性）+ 按画质选。

    图集笔记（is_note）：回填 images 列表；video_url 置空——存量值是
    背景音乐 mp3 直链，不清掉会被当视频下载。"""
    for info in items:
        if info.platform != "douyin" or not getattr(info, "video_id", ""):
            continue
        try:
            from multi_downloader import parse_video
            d = parse_video(f"https://www.douyin.com/video/{info.video_id}", quality=quality)
            if d.get("is_note"):
                info.kind = "note"
                info.video_url = ""
                if d.get("images"):
                    info.images = d["images"]
            elif d.get("video_url"):
                info.video_url = d["video_url"]
        except Exception:
            pass


def refresh_xhs_urls(items):
    """小红书条目补真实直链。账号获取的卡片条目 video_url 是笔记页链接
    （含 xsec_token），media_downloader 只认 CDN 直链会静默跳过视频。
    逐条解析笔记页回填视频流/图片/类型；已是直链（账号获取解析入库路径
    走 parse() 拿到过直链）的条目跳过，不重复请求。"""
    from media_downloader import _is_direct_media_url
    xhs_items = [i for i in items
                 if getattr(i, "platform", "") == "xiaohongshu"
                 and getattr(i, "video_url", "")
                 and not _is_direct_media_url(i.video_url)]
    if not xhs_items:
        return
    from platforms import get_parser
    parser = get_parser("xiaohongshu")
    import time as _t
    for idx, info in enumerate(xhs_items):
        if idx:
            _t.sleep(0.5)  # 连续访问笔记页间隔，降低风控
        try:
            new = parser.parse(info.raw_url or info.video_url)
        except Exception:
            continue
        if not new:
            continue
        info.video_url = new.video_url
        info.images = new.images
        info.kind = new.kind
        if new.duration:
            info.duration = new.duration
        if new.like_count:
            info.like_count = new.like_count


def refresh_weibo_urls(items):
    """微博条目重新解析拿新直链（weibocdn 直链带 Expires 签名，几天后 403）。

    候选链接依次尝试：raw_url（fid 播放器页/详情页链接；时间线批量采集的
    raw_url 常是用户主页链接，不可用）→ detail/{video_id}（video_id 是微博 mid）。
    成功则同步更新 raw_data（media_downloader 微博分支从 raw_data 挖清晰度直链）。
    """
    weibo_items = [i for i in items if getattr(i, "platform", "") == "weibo"]
    if not weibo_items:
        return
    from platforms import get_parser
    parser = get_parser("weibo")
    for info in weibo_items:
        ru = getattr(info, "raw_url", "") or ""
        candidates = []
        if ru and any(k in ru for k in
                      ("fid=", "/detail/", "/status/", "/tv/show/", "h5.video.weibo.com")):
            candidates.append(ru)
        vid = str(getattr(info, "video_id", "") or "")
        if vid.isdigit():
            candidates.append(f"https://m.weibo.cn/detail/{vid}")
        for u in candidates:
            try:
                new = parser.parse(u)
                if new and new.video_url:
                    info.video_url = new.video_url
                    # 刷新直链时同步纠正旧卡片封面；空值同样有效，不沿用头像。
                    info.cover_url = new.cover_url
                    info.author_face = new.author_face
                    if new.raw_data:
                        info.raw_data = new.raw_data
                    break
            except Exception:
                continue


def get_bilibili_cookie():
    try:
        from auth import get_cookie
        return get_cookie("bilibili") or ""
    except Exception:
        return ""


def do_bilibili_download(bv_items, draw_items, non_bili, quality, ck,
                         quality_label="最高画质", log=None,
                         threads=1, on_task_event=None):
    """实际 B站下载（后台线程内执行）。

    每个视频前随机等待 3~60 秒（防反爬硬性条件）；
    draw_items 下动态图片，non_bili 走 media_downloader（抖音重新解析）。
    log(msg) 可选：实时日志回调（需线程安全）。
    threads（2/4/8/16/32/64）：单视频 = 流分段数（IDM 风格）；
        多视频 = 同时在下的视频数（每个视频内部单流，与媒体下载语义一致）。
    on_task_event 可选：同 download_media 的事件回调（B站视频作为文件槽位参与）。
    返回 (paths, draw_stats, other_stats, errors)。
    """
    from bilibili_download import download_bilibili_by_bvid
    from media_downloader import download_media
    out_dir = str(get_export_subdir("video_data"))
    paths, errors = [], []

    def progress_cb(done, total, name):
        if log:
            log(f"({done}/{total}) {name}")

    def _evt(*event):
        if on_task_event is not None:
            try:
                on_task_event(*event)
            except Exception:
                pass

    # 面板 plan 事件：多视频并行（threads=并行数）；单视频 serial 单槽位
    # （视频流/音频流内部已按 threads 分段并行，外层一个进度槽）
    if bv_items and on_task_event is not None:
        if len(bv_items) > 1 and threads > 1:
            _evt("plan", "parallel", len(bv_items), min(threads, len(bv_items)))
        else:
            _evt("plan", "serial", len(bv_items), 1)

    def _dl_one(idx: int, info, file_threads: int, wait_mode: str):
        """下载单个 B站视频（串行循环体 / 并行 worker 共用）。"""
        title = (info.title or info.video_id)[:40]
        # 防反爬等待：串行首个不等（保持原行为）；并行每任务随机错峰
        if wait_mode == "parallel" or (wait_mode == "serial" and idx > 0):
            wait = random.uniform(3, 60)
            if log:
                log(f"随机等待 {wait:.1f}s（防反爬）...")
            time.sleep(wait)
        _evt("start", f"{title}.mp4")
        if log:
            log(f"正在下载 {title}...")
        try:
            path = download_bilibili_by_bvid(
                info.video_id, quality=quality, cookie=ck,
                out_dir=out_dir, title=info.title,
                author=info.author, publish_time=info.publish_time,
                threads=file_threads,
                progress_cb=(lambda d, t, _n=title:
                             _evt("bytes", f"{_n}.mp4", d, t)),
            )
            paths.append(path)
            _evt("done", f"{title}.mp4", True)
            if log:
                log(f"完成 {title} → {os.path.basename(str(path))}")
        except Exception as e:
            errors.append(f"{title}: {str(e)[:40]}")
            _evt("done", f"{title}.mp4", False)
            if log:
                log(f"失败 {title} → {e}")

    if bv_items:
        if len(bv_items) == 1 or threads <= 1:
            for idx, info in enumerate(bv_items):
                _dl_one(idx, info, threads if len(bv_items) == 1 else 1,
                        "serial")
        else:
            # 多视频并行：threads = 同时在下的视频数（每视频内部单流）
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(threads, len(bv_items))) as pool:
                futs = [pool.submit(_dl_one, i, info, 1, "parallel")
                        for i, info in enumerate(bv_items)]
                for f in futs:
                    f.result()

    draw_stats = None
    if draw_items:
        if log:
            log(f"下载 {len(draw_items)} 个动态图片...")
        try:
            draw_stats = download_media(draw_items, base_dir=out_dir,
                                        download_images=True, download_live=False,
                                        download_videos=False,
                                        progress_callback=progress_cb if log else None,
                                        wait_range=(0.5, 1.5),
                                        quiet=True,
                                        threads=threads,
                                        on_task_event=on_task_event)
        except Exception as e:
            errors.append(f"动态图片: {str(e)[:40]}")
            if log:
                log(f"动态图片失败: {e}")

    other_stats = None
    if non_bili:
        if log:
            log(f"下载 {len(non_bili)} 个其他媒体...")
        try:
            refresh_douyin_urls(non_bili, quality_label)
            refresh_xhs_urls(non_bili)
            other_stats = download_media(non_bili, base_dir=out_dir,
                                         progress_callback=progress_cb if log else None,
                                         wait_range=(0.5, 1.5),
                                         quiet=True,
                                         threads=threads,
                                         on_task_event=on_task_event)
        except Exception as e:
            errors.append(f"其他: {str(e)[:40]}")
            if log:
                log(f"其他失败: {e}")
    return paths, draw_stats, other_stats, errors


def download_media_items(items, log=None, threads=1, on_task_event=None):
    """非 B站媒体下载（后台线程内执行）。返回 stats dict。

    threads / on_task_event 透传给 download_media（多线程下载，见其 docstring）。
    GUI 手动下载传小等待区间（与资产页一致）：默认 3~60 秒防反爬区间是为
    命令行批量采集设计的，GUI 单帖下载场景下 live 图前动辄 30-60 秒静默
    等待，用户感知为「卡住」。微博 sinaimg/抖音 CDN 小间隔连发实测无限流。
    """
    from media_downloader import download_media
    base_dir = str(get_export_subdir("video_data"))

    def progress_cb(done, total, name):
        if log:
            log(f"({done}/{total}) {name}")

    return download_media(items, base_dir=base_dir,
                          progress_callback=progress_cb if log else None,
                          wait_range=(0.5, 1.5),
                          quiet=True,
                          threads=threads,
                          on_task_event=on_task_event)


def download_items_mixed(items, quality_label="最高画质", threads=1,
                         log=None, on_task_event=None) -> str:
    """混合条目一键下载（已获取页 / 账号获取自动下载共用）。返回汇总文本。

    B站条目按画质直下（视频走 playurl、DRAW 动态走图片），非 B站先刷新
    时效直链（抖音/微博/小红书）再走 media_downloader。
    """
    bili_items = [i for i in items if i.platform == "bilibili"]
    non_bili = [i for i in items if i.platform != "bilibili"]
    if bili_items:
        bv_items, draw_items = classify_bili(bili_items)
        quality = quality_to_qn(quality_label)
        ck = get_bilibili_cookie()
        paths, draw_stats, other_stats, errors = do_bilibili_download(
            bv_items, draw_items, non_bili, quality, ck,
            quality_label=quality_label, log=log, threads=threads,
            on_task_event=on_task_event)
        return summarize_download(paths, draw_stats, other_stats, errors)
    refresh_douyin_urls(items, quality_label)
    refresh_weibo_urls(items)
    refresh_xhs_urls(items)
    stats = download_media_items(items, log=log, threads=threads,
                                 on_task_event=on_task_event) or {}
    parts = [f"图片 {stats.get('images', 0)}", f"封面 {stats.get('covers', 0)}",
             f"Live图 {stats.get('live', 0)}", f"视频 {stats.get('videos', 0)}"]
    if stats.get("skipped", 0):
        parts.append(f"跳过已下载 {stats['skipped']}")
    return " | ".join(parts)


def summarize_download(paths, draw_stats, other_stats, errors):
    """汇总下载结果为提示文本（对应原版 done 回调的拼接逻辑）。"""
    lines = []
    if paths:
        lines.append(f"B站视频: {len(paths)} 个")
    if draw_stats:
        lines.append(f"动态图片: {draw_stats.get('images', 0)} 张")
    if other_stats:
        line = (f"其他: 图 {other_stats.get('images', 0)}"
                f" / 封面 {other_stats.get('covers', 0)}"
                f" / 视频 {other_stats.get('videos', 0)}")
        if other_stats.get("skipped", 0):
            line += f"（跳过已下载 {other_stats['skipped']}）"
        lines.append(line)
    msg = " | ".join(lines) or "无内容下载"
    if errors:
        msg += f"（失败 {len(errors)} 条）"
    return msg


def download_capabilities():
    """The controlled Web/automatic-download contract, separate from legacy UI."""
    from toolbox.media_download_engine import capabilities
    from toolbox.media_download_http import (MAX_FILE_BYTES, MAX_TOTAL_BYTES,
                                            MAX_SECONDS, MAX_FILES, MAX_REQUESTS)
    return {**capabilities(), 'max_records': 500, 'max_files': MAX_FILES,
            'max_file_bytes': MAX_FILE_BYTES, 'max_total_bytes': MAX_TOTAL_BYTES,
            'max_seconds': MAX_SECONDS, 'max_requests': MAX_REQUESTS,
            'cancel': True, 'output_mode': 'native_ntfs_no_clobber',
            'resume': False, 'available': True}


def validate_download_request(payload):
    """No browser media URLs, filenames, credentials or output paths accepted."""
    from toolbox.media_download_engine import options
    if type(payload) is not dict or not set(payload) <= {'keys','quality','threads'}:
        raise ValueError('下载参数格式不正确')
    keys = payload.get('keys')
    if (type(keys) is not list or not 0 < len(keys) <= 500
            or any(type(key) is not str or not key or len(key)>2048
                   or any(ord(char)<32 or ord(char)==127 for char in key) for key in keys)):
        raise ValueError('请选择 1–500 个有效采集条目')
    if len(set(keys)) != len(keys):
        raise ValueError('所选采集条目不能重复')
    quality, threads = options(payload.get('quality','最高画质'),payload.get('threads',4))
    return {'keys':list(keys),'quality':quality,'threads':threads}


def download_collected(payload, *, log=None, on_progress=None, is_cancelled=None,
                       checkpoint=None):
    """L3 Web entry: resolve trusted records by stored keys before execution."""
    from toolbox import collected_store
    request = validate_download_request(payload)
    if checkpoint is not None:
        checkpoint()
    if is_cancelled is not None and is_cancelled():
        from toolbox.media_download_http import MediaDownloadError
        raise MediaDownloadError('cancelled','下载已取消，尚未开始')
    stored = collected_store.read_by_keys(request['keys'],include_raw=True)
    if any(key not in stored for key in request['keys']):
        raise ValueError('所选条目已变化或不存在，请刷新后重新勾选')
    return download_trusted_items([stored[key] for key in request['keys']],
        quality_label=request['quality'],threads=request['threads'],log=log,
        on_progress=on_progress,is_cancelled=is_cancelled,checkpoint=checkpoint)


class ControlledDownloadSession:
    """One automatic-download operation retains quotas and managed identities."""
    def __init__(self, *, is_cancelled=None,checkpoint=None,budget=None):
        from toolbox.media_download_http import Budget
        self.budget=budget or Budget(cancelled=is_cancelled,checkpoint=checkpoint)
        if type(self.budget) is not Budget:
            raise ValueError('受控下载预算无效')
        self.identities={}
        self.root=None


def download_trusted_items(items, quality_label='最高画质', threads=4, *, log=None,
                           on_progress=None,is_cancelled=None,checkpoint=None,
                           budget=None,session=None):
    """L3 shared owner for W21 and W20's server-owned collected records.

    Call once per collection, or pass one Budget across batches. Each batch is
    bounded to 500 records. Pass one ControlledDownloadSession across batches
    to retain quotas, managed identity and the owner-selected output root.
    Never pass browser-created records to this entry.
    """
    from toolbox import media_download_engine as engine
    from toolbox.media_download_http import Budget, MediaDownloadError
    from toolbox.config_manager import get_export_subdir_path
    from platforms.base import VideoInfo

    engine.options(quality_label,threads)
    if (type(items) is not list or not 0 < len(items) <= 500
            or any(type(info) is not VideoInfo for info in items)):
        raise ValueError('受控下载需要 1–500 条服务端采集记录')
    if session is not None and (type(session) is not ControlledDownloadSession or budget is not None):
        raise ValueError('受控下载会话无效')
    session=session or ControlledDownloadSession(is_cancelled=is_cancelled,checkpoint=checkpoint,budget=budget)
    budget=session.budget
    tasks, outcomes = [],[]
    root = None
    workers = 0
    planned_records = 0
    for index,info in enumerate(items):
        try:
            budget.check(effect=True)
            batch,rejected = engine.plan(info,index,quality_label,budget,session.identities)
            tasks.extend(batch)
            outcomes.extend(rejected)
            planned_records += 1
        except MediaDownloadError as exc:
            outcomes.append({'record':index,'kind':'record','status':
                'unsupported' if exc.code=='unsupported' else 'cancelled' if exc.code=='cancelled' else 'failed',
                'code':exc.code,'message':str(exc)})
            if budget.reason is not None:
                for remaining in range(index+1,len(items)):
                    outcomes.append({'record':remaining,'kind':'record','status':'unstarted',
                                     'code':exc.code,'message':'资源或取消边界已停止后续条目'})
                break
        except Exception:
            outcomes.append({'record':index,'kind':'record','status':'failed',
                             'code':'record','message':'采集记录无法安全解析'})
    if tasks:
        if budget.reason is None:
            try:
                budget.check(effect=True)
                if session.root is None:
                    session.root=get_export_subdir_path('video_data')
                root=session.root
                transferred,workers = engine.download_tasks(tasks,root,budget,threads,
                    on_progress=on_progress,log=log)
                outcomes.extend(transferred)
                tasks=[]
            except Exception as exc:
                # Engine returns individual I/O failures; an exception here is
                # pre-execution setup/resource failure. No legacy fallback.
                code=exc.code if isinstance(exc,MediaDownloadError) else 'output'
                message=str(exc) if isinstance(exc,MediaDownloadError) else '受控输出目录不可用，下载未能完整执行'
                outcomes.append({'record':-1,'kind':'batch','status':'failed',
                                 'code':code,'message':message})
        if tasks:
            code=budget.reason[0] if budget.reason else 'output'
            outcomes.extend({'record':task.record,'kind':task.kind,'status':'unstarted',
                             'code':code,'message':'下载执行已停止，该文件未确认完成'} for task in tasks)
    counts={name:sum(row['status']==name for row in outcomes) for name in
            ('downloaded','skipped','failed','unsupported','cancelled','unstarted','published_unverified')}
    cancelled=bool(budget.reason and budget.reason[0]=='cancelled')
    limited=bool(budget.reason and budget.reason[0] in {'timeout','budget','checkpoint'})
    incomplete=any(counts[name] for name in ('failed','unsupported','cancelled','unstarted','published_unverified'))
    status=('cancelled' if cancelled else 'limited' if limited else
            'partial' if incomplete and (counts['downloaded'] or counts['skipped']) else
            'error' if incomplete else 'done')
    summary=(f"已下载 {counts['downloaded']}，保留已有 {counts['skipped']}，失败 {counts['failed']}，"
             f"不支持 {counts['unsupported']}，未开始 {counts['unstarted']}"
             + ('；已取消，已完成文件保留' if cancelled else '；达到安全预算' if limited else '')
             + (f"；{counts['published_unverified']} 个文件已发布但需核对" if counts['published_unverified'] else ''))
    if log:
        log(summary)
    file_counts={key:value for key,value in counts.items() if key!='cancelled'}
    return {'version':1,'ok':status=='done','complete':status=='done','status':status,
            'count':len(items),'planned_records':planned_records,'cancelled':cancelled,
            'cancelled_files':counts['cancelled'],'limited':limited,**file_counts,
            'bytes_received':budget.received,'requests':budget.requests,
            'requested_threads':threads,'effective_workers':workers,
            'thread_mode':'parallel_files','single_file_segments':False,
            'quality':quality_label,'quality_scope':engine.capabilities()['quality_note'],
            'resumable':False,'files':outcomes,'summary':summary}

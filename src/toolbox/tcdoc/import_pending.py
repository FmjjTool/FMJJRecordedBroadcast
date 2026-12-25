"""中间层业务上传与旧 CLI 兼容逻辑。

桌面上传按选中表和业务类型校验，周边图鉴仅新增已确认的商品归档。
旧 CLI 保持独立预览/执行签名。
"""

from __future__ import annotations

import argparse
import copy
import functools
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, urlsplit
from unittest.mock import patch


def _is_reserved(name):
    # PureWindowsPath.is_reserved 在 3.15 已移除；3.13+ 使用 os.path.isreserved。
    check = getattr(os.path, "isreserved", None)
    return check(name) if check is not None else PureWindowsPath(name).is_reserved()


sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from toolbox import increment_db
from toolbox.tcdoc import bridge, comment_images, config as tc_cfg, data_protection, field_maps, push_history, tables
from toolbox.tcdoc.import_local import (
    ALIASES, BEIJING, CHOICE_COLUMNS, MAX_IMAGE_BYTES, ImportErrorDetail, LocalImage,
    LocalImportClient, ManagedAuth, TEST_TARGET, UnknownWriteResult, field_options,
    _ImageOperation, install_readonly_guard, managed_cookie_reader, validate_target, weibo_key,
)
from toolbox.tcdoc.image_delivery import DeliveryBatch, MAX_IMAGES, fetch_source
from toolbox.tcdoc.resource_guard import ResourceLimitError
from toolbox.utils import PLATFORM_CN, sanitize_filename


_WRITE_THREAD_LOCK = threading.Lock()
_PROOFREAD_CONSUMED = set()


@contextmanager
def _write_lock():
    """上传互斥：同进程线程锁 + 跨进程文件锁，抢占失败立即报错。

    桌面批量上传 / 单条试写 / 资产页单条上传与 WebUI 写回都经过
    run() / write_lives() / run_proofread()，统一在此拦截并发写入。
    """
    if not _WRITE_THREAD_LOCK.acquire(blocking=False):
        raise ImportErrorDetail("另一个上传任务正在进行，请稍后再试")
    handle = None
    try:
        try:
            path = tc_cfg.data_dir() / "上传互斥.lock"
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a+b")
        except OSError as exc:
            raise ImportErrorDetail(f"无法创建上传互斥文件：{exc}") from exc
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ImportErrorDetail("另一个上传任务正在进行，请稍后再试") from exc
        yield
    finally:
        if handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()
        _WRITE_THREAD_LOCK.release()


def _serialized_write(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if kwargs.get("apply", False):
            with _write_lock():
                return fn(*args, **kwargs)
        return fn(*args, **kwargs)
    return wrapper


def link_key(link: str) -> str | None:
    """按平台分开主键，禁止标题相同的跨平台作品相互去重。"""
    key = weibo_key(link)
    if key:
        return key
    try:
        url = urlsplit(str(link).strip())
    except ValueError:
        return None
    host = (url.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if url.scheme not in {"https", "http"}:
        return None
    patterns = {
        "bilibili.com": ("bilibili:video:", r"^/video/(BV[0-9A-Za-z]+|av\d+)/?$"),
        "t.bilibili.com": ("bilibili:dynamic:", r"^/(\d+)/?$"),
        "douyin.com": ("douyin:", r"^/(?:video|note)/(\d+)/?$"),
        "kuaishou.com": ("kuaishou:", r"^/short-video/([A-Za-z0-9_-]+)/?$"),
        "xiaohongshu.com": ("xiaohongshu:", r"^/(?:explore|discovery/item)/([A-Fa-f0-9]+)/?$"),
    }
    if host not in patterns:
        return None
    prefix, pattern = patterns[host]
    match = re.match(pattern, url.path)
    return prefix + match[1] if match else None


def read_db(path: Path):
    if not path.is_file():
        raise ImportErrorDetail(f"中间层来源数据库缺失：{path.name}")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def pending_result(project: Path, days=30):
    """复用中间层算法，两个实际 DB 读取入口改为独立进程中的只读快照。

    不调用其 init_db、迁移、WAL 设置、真实配置初始化或 GUI 登录流程。
    """
    since = bridge._since_date(days)
    with closing(read_db(project / "download/腾讯文档数据/tables.db")) as conn:
        remote = [{"values": json.loads(r[0])} for r in conn.execute(
            "SELECT data_json FROM rows WHERE doc_key=? AND tab_id=? ORDER BY row_no",
            ("DRnd3bkhkQUR1aEJr", "ss_h2uh2s"))]
    with closing(read_db(project / "config/collected.db")) as conn:
        collected = [json.loads(r[0]) for r in conn.execute(
            "SELECT data FROM videos WHERE json_extract(data,'$.publish_time')>=? ORDER BY rowid", (since,))]
    inc = []
    with closing(read_db(project / "config/increment.db")) as conn:
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for platform in PLATFORM_CN:
            if platform not in tables:
                continue
            for row in conn.execute(f'SELECT * FROM "{platform}" WHERE publish_time>=?', (since,)):
                item = dict(row)
                item["platform"] = platform
                inc.append(item)
    with patch.object(bridge, "load_remote", return_value=remote), \
            patch.object(increment_db, "iter_items", return_value=inc):
        result = bridge.build_pending("DRnd3bkhkQUR1aEJr", "ss_h2uh2s", days=days,
                                      accounts="default", collected=collected)
        sources = bridge.collect_local_items(days, collected)
    wanted = set(result["accounts"])
    return result, [i for i in sources if i.get("author") in wanted]


def _source_paths(project: Path, item: dict) -> dict[str, list[Path]]:
    platform = item.get("platform")
    if platform not in PLATFORM_CN:
        return {}
    author = sanitize_filename(item.get("author") or "未知")
    title = sanitize_filename(item.get("title") or "", 50)
    day = re.sub(r"[^0-9]", "", str(item.get("publish_time") or "")[:10])
    directory = project / "download/已获取数据" / (PLATFORM_CN[platform] + "_媒体") / author
    stem = f"{day}_{author}_{title}"
    stems = _owned_stems(directory, stem, [str(item.get("video_id") or "")])
    raw = json.loads(item.get("raw_json") or "{}")
    album = item.get("images") or raw.get("images") or raw.get("image_urls") or []
    if not isinstance(album, list):
        raise ImportErrorDetail("本地图片列表格式异常")
    mapping = {}
    for index, url in enumerate(album, 1):
        if not isinstance(url, str):
            continue
        # 下载器会按 Content-Type 改扩展名（抖音图集存成 .webp、.png 原图存成 .png），
        # 候选必须覆盖所有图片扩展名，不能只按 URL 后缀或 .jpg 猜。
        suffix = "" if len(album) == 1 else f"_{index}"
        mapping.setdefault(url, []).extend(
            directory / (s + suffix + ext) for s in stems for ext in _IMAGE_SUFFIXES)
    cover = str(item.get("cover_url") or "")
    if cover and cover not in album:
        # 旧 B站下载器把封面直接保存为 stem.jpg；新媒体下载器使用 _封面 后缀。
        mapping.setdefault(cover, []).extend(
            directory / (s + "_封面" + ext) for s in stems for ext in _IMAGE_SUFFIXES)
        mapping.setdefault(cover, []).extend(
            directory / (s + ext) for s in stems for ext in _IMAGE_SUFFIXES)
    return mapping


_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")

# 目录名 → (目录 mtime_ns, {小写文件名: 路径})；作者媒体目录动辄上万文件，
# 逐行 glob 会把比对拖到分钟级，整批行共用一次扫描结果。
# 有界缓存：单条目可达数万 Path，条目数超限时按插入序淘汰最旧目录，防长期增长。
_DIR_INDEX_MAX = 8
_DIR_INDEX: dict[str, tuple[int, dict[str, Path]]] = {}


def _dir_index(directory: Path) -> dict[str, Path]:
    directory = Path(directory)
    try:
        stamp = directory.stat().st_mtime_ns
    except OSError:
        stamp = 0
    key = str(directory)
    cached = _DIR_INDEX.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    files: dict[str, Path] = {}
    if stamp:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_file():
                            files[entry.name.lower()] = Path(entry.path)
                    except OSError:
                        continue
        except OSError:
            files = {}
    _DIR_INDEX.pop(key, None)
    _DIR_INDEX[key] = (stamp, files)
    while len(_DIR_INDEX) > _DIR_INDEX_MAX:
        _DIR_INDEX.pop(next(iter(_DIR_INDEX)))
    return files


_OWNERS_CACHE: dict[str, tuple[int, dict]] = {}
_OWNERS_CACHE_MAX = 64


def _stem_owners(directory: Path) -> dict:
    """作者目录的 .stem_owners.json（按文件 mtime 缓存，避免逐条重复解析）。"""
    path = Path(directory) / ".stem_owners.json"
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return {}
    key = str(path)
    cached = _OWNERS_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        owners = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        owners = {}
    if not isinstance(owners, dict):
        owners = {}
    _OWNERS_CACHE.pop(key, None)
    _OWNERS_CACHE[key] = (stamp, owners)
    while len(_OWNERS_CACHE) > _OWNERS_CACHE_MAX:
        _OWNERS_CACHE.pop(next(iter(_OWNERS_CACHE)))
    return owners


def _stem_files(directory: Path, stem: str) -> list[Path]:
    """按「日期_账号_标题」取本地图片：先 _封面 后同名（一次查表，不 glob）。"""
    index = _dir_index(directory)
    stem = stem.lower()
    covers = [index.get(stem + "_封面" + suffix) for suffix in _IMAGE_SUFFIXES]
    plain = [index.get(stem + suffix) for suffix in _IMAGE_SUFFIXES]
    return [path for path in covers + plain if path is not None]


def _owned_stems(directory: Path, stem: str, owner_ids) -> list[str]:
    """优先使用作品已登记的文件名，不借用同标题其它作品的文件。"""
    owners = _stem_owners(directory)
    identities = {str(value) for value in owner_ids if value}

    def safe(value):
        # 归属登记只提供文件主名，不能把目录、驱动器或控制字符带入候选。
        return (isinstance(value, str) and value not in {"", ".", ".."}
                and not any(ord(char) < 32 or char in '<>:"/\\|?*' for char in value)
                and not value.endswith((".", " ")))

    registered = {}
    for name, owner in owners.items():
        if safe(name):
            registered.setdefault(name.lower(), []).append((name, owner))
    owned = [name for name, owner in owners.items()
             if isinstance(owner, str) and owner in identities]
    if owned:
        # 有明确登记时仅使用其文件；不能因本作品缺图再借用未登记的同名旧图。
        # 文件查表不区分大小写，归属比较须一致；大小写别名归属冲突时拒绝。
        selected = {}
        for name in owned:
            if safe(name) and all(isinstance(owner, str) and owner in identities
                                  for _, owner in registered[name.lower()]):
                selected.setdefault(name.lower(), name)
        return sorted(selected.values(), key=lambda name: name.lower() != stem.lower())
    return [stem] if safe(stem) and stem.lower() not in registered else []


def _existing_files(paths) -> list[Path]:
    """候选路径中真实存在的文件（按目录扫描缓存判断，不逐条 stat）。

    同一个 URL 常被成百上千条作品共用（微博默认缩略图），必须先按目录分组，
    否则每条候选都要一次 stat，比对会被拖到几分钟。
    """
    grouped: dict[Path, list[Path]] = {}
    for path in paths:
        path = Path(path)
        grouped.setdefault(path.parent, []).append(path)
    found: list[Path] = []
    for directory, group in grouped.items():
        index = _dir_index(directory)
        for path in group:
            hit = index.get(path.name.lower())
            if hit is not None:
                found.append(hit)
    return found


def stem_images(project: Path, columns: dict) -> list[Path]:
    """视频类条目的本地封面兜底：按「日期_账号_标题」定位 _封面 / 同名图片。

    仅在中间层只给出一张图（视频封面）且 URL 精确匹配失败时使用，
    避免多图微博按标题误配到别的图片。
    """
    platform = bridge.CN_TO_PLATFORM.get(str(columns.get("发布平台") or ""))
    if platform not in PLATFORM_CN:
        return []
    author = sanitize_filename(columns.get("发布账号") or "未知")
    title = sanitize_filename(columns.get("作品标题") or "", 50)
    day = re.sub(r"[^0-9]", "", str(columns.get("发布时间") or "")[:10])
    directory = project / "download/已获取数据" / (PLATFORM_CN[platform] + "_媒体") / author
    if not directory.is_dir():
        return []
    identities = []
    for name in ("作品链接", "动态链接(b站)"):
        try:
            key = link_key(columns.get(name) or "")
        except ValueError:
            key = None
        if key and key.split(":", 1)[0] == platform:
            identity = key.rsplit(":", 1)[-1]
            identities.append(identity)
            if key.startswith("bilibili:dynamic:"):
                identities.append("dyn_" + identity)
    stems = _owned_stems(directory, f"{day}_{author}_{title}", identities)
    return [path for stem in stems for path in _stem_files(directory, stem)]


def build_catalogue(project: Path, sources: list[dict]) -> dict:
    """本地条目 → 图片 URL 到候选文件的映射（GUI 与命令行共用）。"""
    catalogue: dict[str, list[Path]] = {}
    for item in sources:
        for url, paths in _source_paths(project, item).items():
            catalogue.setdefault(url, []).extend(paths)
    return catalogue


def _resolve_row_images(project: Path, columns: dict, album: list, catalogue: dict,
                        memo: dict | None = None):
    """待同步行的图片 URL → 本地文件（相对项目根）+ 缺图槽位。

    memo 用于整批行之间复用「这个 URL 的本地文件有哪些」，大批比对时调用方传入。
    """
    project = Path(project)
    paths, gaps = [], []
    for slot, url in enumerate(album, 1):
        if memo is not None and url in memo:
            existing = list(memo[url])
        else:
            candidates = list(dict.fromkeys(catalogue.get(url, [])))
            existing = _existing_files(candidates)
            if memo is not None:
                memo[url] = existing
        if not existing and len(album) == 1:
            # 视频条目的封面 URL 带有时效签名，精确匹配常落空；
            # 单图条目按本地 stem 兜底，多图条目不做模糊匹配。
            existing = stem_images(project, columns)
        if existing:
            # 候选路径都拼自已解析的项目根，直接字符串比对即可；
            # 逐张 resolve() 会多一次 realpath 系统调用，几千张时非常慢。
            chosen = existing[0]
            if not chosen.is_relative_to(project / "download/已获取数据"):
                raise ImportErrorDetail("图片路径越出本地媒体目录")
            paths.append(chosen.relative_to(project).as_posix())
        else:
            gaps.append(slot)
    return paths, gaps


def records_from_rows(project: Path, rows: list[dict], catalogue: dict):
    """中间层待同步行 → 可导入记录（含本地图片路径与缺图槽位）。"""
    project = Path(project).resolve()
    records, missing = [], []
    memo: dict[str, list[Path]] = {}
    for row in rows:
        columns = {name: str(row.get(name) or "") for name in bridge.COLUMNS}
        key = link_key(columns["作品链接"] or columns["动态链接(b站)"])
        if not key:
            raise ImportErrorDetail("待同步行缺少可确定身份的原帖链接")
        album = list(row.get("_images") or [])
        paths, gaps = _resolve_row_images(project, columns, album, catalogue, memo)
        for slot in gaps:
            url = album[slot - 1] if 0 < slot <= len(album) else ""
            candidates = list(dict.fromkeys(catalogue.get(url, [])))
            # URL 仅供本进程必要下载使用，不写清单、日志或报告。
            missing.append({"key": key, "slot": slot, "url": url,
                            "path": candidates[0] if candidates else None})
        records.append({"key": key, "columns": columns, "images": paths,
                        "expected_images": len(album), "missing_slots": gaps,
                        "_raw": dict(row.get("_raw") or {})})
    return records, missing


def annotate_local_images(project: Path, rows: list[dict], catalogue: dict) -> None:
    """只读标注每行图片的本地情况：_local_images 已下载 / _missing_images 缺图。

    中间层只比对元数据，不下载媒体；界面必须区分「有图片链接」与「图片在本地」，
    否则会出现「显示 42 张图、上传却说缺图」的矛盾。
    """
    project = Path(project).resolve()
    memo: dict[str, list[Path]] = {}
    for row in rows:
        album = list(row.get("_images") or [])
        if not album:
            row["_local_images"] = row["_missing_images"] = 0
            continue
        columns = {name: str(row.get(name) or "") for name in bridge.COLUMNS}
        try:
            paths, gaps = _resolve_row_images(project, columns, album, catalogue, memo)
        except ImportErrorDetail:
            paths, gaps = [], list(range(1, len(album) + 1))
        row["_local_images"] = len(paths)
        row["_missing_images"] = len(gaps)


def fetch_missing_images(records: list[dict], missing: list[dict], cache=None,
                         workers: int = 4, limit: int | None = None) -> int:
    """缺图记录按 URL 在线补图到中间层缓存，返回补上的张数。

    只写 data_dir 下的缓存目录，不动用户「已获取数据」媒体库；
    单张失败保持缺图，不中断上传。
    """
    from concurrent.futures import ThreadPoolExecutor

    by_key = {record["key"]: record for record in records}
    todo = [(by_key[item["key"]], item) for item in missing
            if item.get("key") in by_key and item.get("url")]
    if not todo:
        return 0
    if limit is not None:
        todo = todo[:limit]
    cache_dir = Path(cache) if cache else tc_cfg.data_dir() / "中间层/图片缓存"
    batch = _CoverBatch()

    def one(pair):
        record, item = pair
        return record, item, _fetch_cover(item["url"], cache_dir, timeout=12, batch=batch)

    fetched = 0
    with ThreadPoolExecutor(max_workers=min(8, max(1, int(workers)))) as pool:
        for record, item, image in pool.map(one, todo):
            batch.check()
            if image is None:
                continue
            record.setdefault("_images", []).append(image)
            gaps = record.get("missing_slots") or []
            if item["slot"] in gaps:
                gaps.remove(item["slot"])
            fetched += 1
    return fetched


def _join_notes(*notes) -> str:
    return "；".join(dict.fromkeys(str(note).strip() for note in notes if str(note).strip()))


def prepare_comment_images(record: dict, *, export_root=None, cache_dir=None,
                           out_root=None, identities=None) -> None:
    """为官方动态记录准备账号评论索引图 + 她评论中的原图。

    只读本地 comments.json，生成图写中间层派生目录，原图写中间层图片缓存；
    失败只记 comment_note，不阻断主记录上传。
    """
    if record.get("_comment_images_prepared"):
        return
    batch = _CoverBatch()
    batch.check()
    record["_comment_images_prepared"] = True
    record["_comment_images"] = []
    notes: list[str] = []
    try:
        index = comment_images.find_artist_comments(
            record.get("columns") or {}, export_root=export_root, identities=identities)
        batch.check()
        if not index.artist_comments:
            record["comment_note"] = index.reason or "本地评论中没有封茗囧菌本人评论"
            return

        media_root = Path(out_root) if out_root else tc_cfg.data_dir() / "中间层/评论区图片"
        pages: list[Path] = []
        try:
            batch.check()
            pages = comment_images.render_index_image(index, out_root=out_root)
            batch.check()
        except ResourceLimitError:
            raise
        except Exception:  # noqa: BLE001 - 生成图失败不阻断主记录
            batch.check()
            notes.append("评论区长图生成失败")

        images: list[LocalImage] = []
        for page in pages:
            try:
                batch.admit()
                images.append(LocalImage.inspect(Path(page), media_root,
                    check=batch.check, consume=batch.consume))
            except ImportErrorDetail:
                notes.append("评论区长图无法上传")

        urls = comment_images.artist_image_urls(index)
        cache = Path(cache_dir) if cache_dir else tc_cfg.data_dir() / "中间层/图片缓存"
        failed = 0
        seen: set[Path] = set()
        for url in urls:
            image = _fetch_cover(url, cache, timeout=12, batch=batch)
            if image is None:
                failed += 1
                continue
            if image.path in seen:
                continue
            seen.add(image.path)
            images.append(image)
        if failed:
            notes.append(
                f"评论区原图 {failed}/{len(urls)} 张下载失败（链接可能已过期，请重新抓取评论）")
        elif not urls and images:
            notes.append("她只发了文字评论，没有原图")

        record["_comment_images"] = images
        if notes:
            record["comment_note"] = _join_notes(*notes)
        elif not images:
            record["comment_note"] = "没有可写入的评论区图片"
    except ResourceLimitError:
        batch.cancel()
        raise
    except Exception:  # noqa: BLE001 - 评论区图片是补充项，不阻断上传
        batch.check()
        record["_comment_images"] = []
        record["comment_note"] = "评论区图片准备失败"


# ==================== 完整歌曲：封面下载 + 记录 ====================

_MIME_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
             "image/bmp": ".bmp", "image/webp": ".webp"}
class _CoverBatch(DeliveryBatch):
    """One caller-owned budget; capture the Job before entering its pool."""
    def __init__(self):
        operation = _ImageOperation()
        super().__init__(check=operation.check)
        self._budget_lock = threading.RLock()
        self._attempts = 0

    def admit(self, timeout=20):
        self.check()
        if type(timeout) not in (int, float) or not 0 < timeout <= 20:
            raise ValueError("图片处理时限无效")
        with self._budget_lock:
            self.deadline = min(self.deadline, time.monotonic() + timeout)
            self._attempts += 1
            if self._attempts > MAX_IMAGES:
                self.cancel()
            self.check()

    def consume(self, count):
        with self._budget_lock:
            super().consume(count)


def _cache_root(cache):
    root, cache = Path(tc_cfg.resource_root()), Path(cache)
    if any(part in {".", ".."} for part in (*root.parts, *cache.parts)):
        raise ValueError("图片缓存路径无效")
    root, cache = root.absolute(), cache.absolute()
    if cache not in {root / "中间层" / "图片缓存", root / "中间层" / "封面缓存"}:
        raise ValueError("图片缓存越出允许目录")
    return cache, root


def _cover_path(url: str, cache: Path, *, batch=None) -> LocalImage | None:
    """Legacy names are read-only candidates, never evidence of validity."""
    batch = batch or _CoverBatch()
    batch.check()
    try:
        from .image_delivery import _target
        _target(url)
        cache, root = _cache_root(cache)
        names = (hashlib.sha256(url.encode("utf-8")).hexdigest(),
                 hashlib.sha1(url.encode("utf-8")).hexdigest()[:20])
        for name in names:
            for ext in _MIME_EXT.values():
                batch.check()
                try:
                    return LocalImage.inspect(cache / (name + ext), root,
                        check=batch.check, consume=batch.consume)
                except ImportErrorDetail:
                    batch.check()
    except (OSError, ValueError, ImportErrorDetail):
        batch.check()
    return None


def _fetch_cover(url: str, cache: Path, timeout: float = 20, *, batch=None) -> LocalImage | None:
    """Anonymous bounded download and no-clobber publish under full-root quota."""
    from toolbox.media_file_guard import locked_directory
    from . import resource_guard
    batch = batch or _CoverBatch()
    batch.admit(timeout)
    try:
        cache, root = _cache_root(cache)
        cached = _cover_path(url, cache, batch=batch)
        if cached is not None:
            return cached
        content = fetch_source(url, batch)
        name = hashlib.sha256(url.encode("utf-8")).hexdigest()
        image = LocalImage._from_bytes(cache / (name + ".img"), content, root, check=batch.check)
        output = image.data if image.data is not None else content
        path = cache / (name + _MIME_EXT[image.mime])
        batch.check()
        with locked_directory(root, create=True):
            with resource_guard.reserve(len(output), root=root, check=batch.check):
                with locked_directory(cache, create=True) as directory:
                    try:
                        directory.publish_bytes(path.name, output, MAX_IMAGE_BYTES)
                    except FileExistsError:
                        # Another caller won; only its fully revalidated bytes count.
                        return LocalImage.inspect(path, root,
                            check=batch.check, consume=batch.consume)
        batch.check()
        result = LocalImage(path, len(output), hashlib.sha256(output).hexdigest(),
                            image.mime, media_root=root)
        object.__setattr__(result, "_validated", True)
        return result
    except ResourceLimitError:
        batch.cancel()
        raise
    except (OSError, ValueError, ImportErrorDetail):
        batch.check()
        return None


def song_records_from_rows(project: Path, rows: list[dict]) -> list[dict]:
    """完整歌曲待同步行 → 可导入记录（封面下载到本地缓存）。"""
    from concurrent.futures import ThreadPoolExecutor

    project = Path(project).resolve()
    cache = tc_cfg.data_dir() / "中间层" / "封面缓存"
    batch = _CoverBatch()

    def fetch(row):
        url = str(row.get("_cover_url") or "").strip()
        return _fetch_cover(url, cache, batch=batch) if url else None

    with ThreadPoolExecutor(max_workers=6) as pool:
        covers = list(pool.map(fetch, rows))
    records = []
    # 表头只决定展示顺序，字段重命名时仍要保留内部列供预检和映射。
    song_columns = tuple(dict.fromkeys((*bridge.song_columns(), *field_maps.INTERNAL_FIELDS["songs"])))
    for row, cover in zip(rows, covers):
        batch.check()
        columns = {name: str(row.get(name) or "") for name in song_columns}
        key = "song:" + bridge._song_title_key(columns["歌曲名称"])
        if key == "song:":
            raise ImportErrorDetail("待同步歌曲缺少歌曲名称")
        expected = 1 if str(row.get("_cover_url") or "").strip() else 0
        images, gaps = [], []
        if cover is not None:
            images.append(cover)
        elif expected:
            gaps.append(1)
        records.append({
            "key": key,
            "title": columns["歌曲名称"],
            "account": columns["演唱者"],
            "platform": "多平台",
            "time": columns["首发日期"],
            "columns": columns,
            "images": [str(image.path) for image in images],
            "expected_images": expected,
            "missing_slots": gaps,
            "_raw": dict(row.get("_raw") or {}),
            "_images": images,
        })
    return records


SONG_TEXT_FIELDS = ("歌曲名称", "演唱者", "歌曲简介", "完整歌词", "歌曲时长",
                    "作词人", "作曲人", "出品方", "所属专辑")
SONG_CHOICE_FIELDS = ("语言", "合唱形式")
SONG_DATE_FIELDS = ("首发日期",)


def _remark_plan(columns: dict, fields: list[dict], skipped: dict,
                 doc_key="", tab_id=""):
    """备注列计划：返回 (写入值, 字段类型, 字段名)；没有备注列时返回 (None, None, None)。

    任何程序写入（批量/单行/自动推送）都会调用它把
    「自动推送程序上传+北京时间」追加到已有备注后面；表里没这一列就静默跳过
    （不拦下整条记录、也不改表结构），字段存在但不是文本类型时记一笔原因。
    列名默认兼容「备注信息」（四张子表）与「备注」（官方动态新增列）；
    config 里若把另一列映射成备注来源，就写那一列；被映射成 JSON 来源的备注列跳过。
    """
    pairs = field_maps.mapping(doc_key, tab_id)
    titles = {str(field.get("fieldTitle") or "") for field in fields}
    target = next((column for column, source in pairs.items()
                   if source in bridge.REMARK_ALIASES and column in titles), "")
    if not target:
        target = next((name for name in bridge.REMARK_ALIASES
                       if name not in pairs and name in titles), "")
    if not target:
        return None, None, None
    names = (target,)
    hits = [f for f in fields if str(f.get("fieldTitle") or "") in names]
    if not hits:
        # 目标表没有备注列：静默跳过，不新增字段、不影响其它列
        return None, None, None
    hits.sort(key=lambda f: (names.index(str(f.get("fieldTitle")))
                             if str(f.get("fieldTitle")) in names else len(names)))
    field = hits[0]
    title = str(field.get("fieldTitle"))
    if int(field.get("fieldType") or 0) != 1:
        skipped[title] = "备注字段不是文本类型"
        return None, None, None
    existing = next((columns.get(name) for name in bridge.REMARK_ALIASES
                     if columns.get(name)), columns.get(title))
    text = bridge.append_auto_remark(existing)
    return [{"type": "text", "text": text}], 1, title


# B站链接是搜索匹配得到的（song_bili.py），按用户规矩「新字段先单条试写 + 读回校验」
# 再放批量白名单：试写通过前保持 False，预览里显式标「未写入」，不静默跳过。
SONG_BILI_WRITE_ENABLED = False


def make_song_plan(record: dict, fields: list[dict], doc_key="", tab_id=""):
    """完整歌曲字段计划：只写明确支持的文本/日期/单选/链接/封面字段。

    「B站链接」列（type 8）已按本地快照表头核过，但它是搜索匹配得到的，不属于
    官方平台链接，按约定「新字段先单条试写 + 读回校验」：试写通过前本批显式记
    「未写入」，不静默丢弃、也不冒充成功（见 SONG_BILI_WRITE_ENABLED）。
    字段映射（config tcdoc_field_maps）可把这些内部列改写到目标表别的列。
    """
    if doc_key or tab_id:
        _validate_song_target(doc_key, tab_id)
    columns = record["columns"]
    by_title: dict[str, list[dict]] = {}
    for field in fields:
        by_title.setdefault(str(field.get("fieldTitle") or ""), []).append(field)

    def unique(name: str) -> dict:
        target = field_maps.target(doc_key, tab_id, name)
        if not target:
            raise ImportErrorDetail(f"字段已按映射配置为不写：{name}")
        if target == bridge.SONG_BILI_COLUMN:
            raise ImportErrorDetail("B站链接列不能作为其他歌曲字段的目标")
        hits = by_title.get(target) or []
        if len(hits) != 1:
            raise ImportErrorDetail(f"字段无法唯一匹配：{name}→{target}")
        return hits[0]

    values, kinds, skipped = {}, {}, {}
    names = SONG_TEXT_FIELDS + SONG_CHOICE_FIELDS + SONG_DATE_FIELDS + bridge.SONG_LINK_COLUMNS
    for name in names:
        value = str(columns.get(name) or "").strip()
        if not value:
            continue
        if not field_maps.target(doc_key, tab_id, name):
            # 配置里明确「不写」：静默跳过，不算错误
            continue
        if name == "歌曲简介" and field_maps.target(doc_key, tab_id, name) not in by_title:
            skipped[name] = "目标缺少歌曲简介字段"
            continue
        field = unique(name)
        kind = field.get("fieldType")
        if name in SONG_TEXT_FIELDS and kind == 1:
            encoded = [{"type": "text", "text": value}]
        elif name in SONG_DATE_FIELDS and kind == 4:
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                raise ImportErrorDetail(f"{name}无法识别") from None
            date = date.replace(tzinfo=BEIJING) if date.tzinfo is None else date.astimezone(BEIJING)
            encoded = str(int(date.timestamp() * 1000))
        elif name in SONG_CHOICE_FIELDS and kind in {9, 17}:
            options = [o for o in field_options(field) if o.get("text") == value and o.get("id")]
            if len(options) != 1:
                skipped[name] = "没有匹配的既有选项"
                continue
            encoded = [options[0]]
        elif name in bridge.SONG_LINK_COLUMNS and kind == 8:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                skipped[name] = "链接无法识别"
                continue
            encoded = [{"type": "url", "text": value, "link": value}]
        else:
            skipped[name] = "字段类型不匹配"
            continue
        values[field["fieldTitle"]] = encoded
        kinds[field["fieldTitle"]] = kind

    remark, remark_kind, remark_title = _remark_plan(columns, fields, skipped,
                                                     doc_key, tab_id)
    if remark is not None:
        values[remark_title] = remark
        kinds[remark_title] = remark_kind

    if bridge.SONG_BILI_COLUMN in values:
        raise ImportErrorDetail("B站链接列不能作为其他歌曲字段的目标")
    for column, _ in field_maps.raw_targets(doc_key, tab_id):
        if len(by_title.get(column, [])) > 1 or column in values or column == bridge.SONG_BILI_COLUMN:
            raise ImportErrorDetail("歌曲原始字段映射目标重复或受限")
    _apply_raw_sources(record, fields, values, kinds, skipped, doc_key, tab_id)

    bili = str(columns.get(bridge.SONG_BILI_COLUMN) or "").strip()
    bili_title = field_maps.target(doc_key, tab_id, bridge.SONG_BILI_COLUMN)
    if bili and bili_title:
        hits = by_title.get(bili_title) or []
        if not SONG_BILI_WRITE_ENABLED:
            skipped[bridge.SONG_BILI_COLUMN] = "B站链接待单条试写校验后启用（本批未写入）"
        elif len(hits) != 1:
            skipped[bridge.SONG_BILI_COLUMN] = "目标缺少字段"
        elif int(hits[0].get("fieldType") or 0) != 8:
            skipped[bridge.SONG_BILI_COLUMN] = "字段类型不匹配"
        else:
            parts = urlsplit(bili)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                skipped[bridge.SONG_BILI_COLUMN] = "链接无法识别"
            else:
                values[bili_title] = [{"type": "url", "text": bili, "link": bili}]
                kinds[bili_title] = 8

    if record.get("_images") and field_maps.target(doc_key, tab_id, "封面图"):
        field = unique("封面图")
        if field.get("fieldType") != 5:
            raise ImportErrorDetail("封面图字段不是图片类型")
        kinds[field["fieldTitle"]] = field["fieldType"]

    title = field_maps.target(doc_key, tab_id, "歌曲名称")
    if not title or title not in values:
        raise ImportErrorDetail("必需字段无法写入：歌曲名称")
    return values, kinds, skipped


# ==================== 线下活动 / 周边图鉴：仅新增写回 ====================
# 两张表按用户 2026-11-21 的授权只开放「新增」，不修改、不删除已有行；
# 文本、日期、链接与下拉由字段计划处理；周边商品图片由独立的安全图片流程写入。

CANDIDATE_FIELDS = {
    "events": {
        "title": "活动名称",
        "text": ("活动名称", "城市", "场馆名称", "票档价格", "场馆地址（文本）"),
        "date": ("活动日期",),
        "choice": ("年份", "活动状态", "活动类型", "舞台环节", "签售环节"),
        "link": ("购票链接 1",),
        "image": ("宣传图",),
        # 场馆地址列是 type 22 地理位置：OpenAPI 连真实腾讯地图 POI 也返回 22037，
        # 只写文本列「场馆地址（文本）」（见下方 skipped 标注）。
        "required": ("活动名称",),
    },
    "merch": {
        "title": "周边名称",
        "text": ("周边名称", "周边价格", "来源渠道"),
        "date": ("首发日期",),
        "choice": ("获取方式",),
        "link": (),
        "image": (),
        "required": ("周边名称",),
    },
}


def _date_ms(value: str):
    """YYYY-MM-DD → 腾讯日期列要求的毫秒时间戳；无法识别返回原因。"""
    day = str(value or "")[:10]
    if not day:
        return None, "日期为空"
    try:
        moment = datetime.fromisoformat(day)
    except ValueError:
        return None, "日期无法识别"
    moment = (moment.replace(tzinfo=BEIJING)
              if moment.tzinfo is None else moment.astimezone(BEIJING))
    return str(int(moment.timestamp() * 1000)), None


def _apply_raw_sources(record: dict, fields: list[dict], values: dict, kinds: dict,
                       skipped: dict, doc_key="", tab_id=""):
    """字段映射里「腾讯列 ← @本地JSON字段」的部分：取值后按目标列类型编码。"""
    entries = field_maps.raw_targets(doc_key, tab_id)
    if not entries:
        return
    by_title = {str(field.get("fieldTitle") or ""): field
                for field in fields if field.get("fieldTitle")}
    raw = record.get("_raw") or {}
    for column, source in entries:
        if column in values:
            continue   # 已有程序字段写入同一列：程序值优先
        field = by_title.get(column)
        if field is None:
            skipped[column] = "目标缺少字段"
            continue
        text = field_maps.raw_value(raw, source).strip()
        if not text:
            continue
        kind = int(field.get("fieldType") or 1)
        if kind == 1:
            values[column] = [{"type": "text", "text": text}]
            kinds[column] = 1
        elif kind == 4:
            encoded, why = _date_ms(text)
            if why:
                skipped[column] = why
                continue
            values[column] = encoded
            kinds[column] = 4
        elif kind == 8:
            parts = urlsplit(text)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                skipped[column] = "链接无法识别"
                continue
            values[column] = [{"type": "url", "text": text, "link": text}]
            kinds[column] = 8
        elif kind in {9, 17}:
            options = [o for o in field_options(field)
                       if o.get("text") == text and o.get("id")]
            if len(options) != 1:
                skipped[column] = "没有匹配的既有选项"
                continue
            values[column] = options
            kinds[column] = kind
        elif kind == 5:
            skipped[column] = "图片列按图片流程处理，不能用 JSON 字段写入"
        else:
            skipped[column] = "字段类型不匹配"


def make_candidate_plan(record: dict, fields: list[dict], profile: str = "events",
                        doc_key="", tab_id=""):
    """线下活动 / 周边图鉴字段计划：只写明确支持的列，不新建下拉选项。

    线下活动可写「宣传图」图片列（本地封面/宣传图）；已存在行只追加该图片列。
    周边图鉴图片由独立的商品图片流程处理；来源提供的价格和发布日期必须映射到
    唯一且类型兼容的表字段，否则预检阻止该候选。字段映射（config tcdoc_field_maps）
    把这些内部列改写到目标表别的列；映射成空串的字段不写。
    """
    spec = CANDIDATE_FIELDS.get(profile) or CANDIDATE_FIELDS["events"]
    columns = record.get("columns") or {}
    by_title: dict[str, list[dict]] = {}
    for field in fields:
        by_title.setdefault(str(field.get("fieldTitle") or ""), []).append(field)

    def target_of(name: str) -> str:
        return field_maps.target(doc_key, tab_id, name)

    def one(name: str):
        """内部字段名 → 目标表字段；映射为不写或列缺失时返回 None。"""
        target = target_of(name)
        if not target:
            return None
        hits = by_title.get(target) or []
        return hits[0] if len(hits) == 1 else None

    if profile == "merch":
        if record.get("_existing"):
            raise ImportErrorDetail("周边图鉴只允许新增候选行")
        _validate_merch_fields(record, fields, doc_key, tab_id)

    values, kinds, skipped = {}, {}, {}
    is_existing = bool(record.get("_existing"))
    if is_existing:
        # 已存在行只追加「宣传图」：文本/日期/选项/链接一律不重写
        for name in spec.get("image") or ():
            if not record.get("_images"):
                continue
            field = one(name)
            if field is None:
                skipped[name] = "目标缺少字段或已配置为不写"
            elif int(field.get("fieldType") or 0) == 5:
                kinds[str(field.get("fieldTitle"))] = 5
            else:
                skipped[name] = "字段不是图片类型"
        return values, kinds, skipped
    for name in spec["text"]:
        value = str(columns.get(name) or "").strip()
        if not value:
            continue
        field = one(name)
        if field is None:
            skipped[name] = "目标缺少字段或已配置为不写"
            continue
        title = str(field.get("fieldTitle"))
        kind = int(field.get("fieldType") or 1)
        if kind == 1:
            values[title] = [{"type": "text", "text": value}]
            kinds[title] = kind
        else:
            skipped[name] = "字段类型不匹配"

    for name in spec["date"]:
        value = str(columns.get(name) or "").strip()
        if not value:
            continue
        field = one(name)
        if field is None:
            skipped[name] = "目标缺少字段或已配置为不写"
            continue
        title = str(field.get("fieldTitle"))
        kind = int(field.get("fieldType") or 1)
        if kind == 4:
            encoded, why = _date_ms(value)
            if why:
                skipped[name] = why
                continue
            values[title] = encoded
            kinds[title] = kind
        elif kind == 1:
            values[title] = [{"type": "text", "text": value}]
            kinds[title] = kind
        else:
            skipped[name] = "字段类型不匹配"

    for name in spec["choice"]:
        value = str(columns.get(name) or "").strip()
        if not value:
            continue
        field = one(name)
        if field is None:
            skipped[name] = "目标缺少字段或已配置为不写"
            continue
        title = str(field.get("fieldTitle"))
        kind = int(field.get("fieldType") or 1)
        if profile == "merch" and name == "获取方式" and kind == 1:
            values[title] = [{"type": "text", "text": value}]
            kinds[title] = kind
            continue
        if kind not in {9, 17}:
            skipped[name] = "字段不是单选类型"
            continue
        options = [o for o in field_options(field)
                   if o.get("text") == value and o.get("id")]
        if len(options) != 1:
            skipped[name] = "没有匹配的既有选项"
            continue
        values[title] = options
        kinds[title] = kind

    for name in spec["link"]:
        value = str(columns.get(name) or "").strip()
        if not value:
            continue
        field = one(name)
        if field is None:
            skipped[name] = "目标缺少字段或已配置为不写"
            continue
        title = str(field.get("fieldTitle"))
        kind = int(field.get("fieldType") or 1)
        if kind == 8:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                skipped[name] = "链接无法识别"
                continue
            values[title] = [{"type": "url", "text": value, "link": value}]
            kinds[title] = kind
        elif kind == 1:
            values[title] = [{"type": "text", "text": value}]
            kinds[title] = kind
        else:
            skipped[name] = "字段类型不匹配"

    # 场馆地址（type 22 地理位置列）写不进去：2026-11-24 用真实腾讯地图 POI 实测仍
    # ret=22037。这里显式标注「未写入」，避免再出现「预览有值、表里永远空」。
    if str(columns.get("场馆地址") or "").strip() and one("场馆地址") is not None:
        skipped["场馆地址"] = "地址列（地理位置）不支持 OpenAPI 写入，已写「场馆地址（文本）」"

    for name in spec.get("image") or ():
        if not record.get("_images"):
            continue
        field = one(name)
        if field is None:
            skipped[name] = "目标缺少字段或已配置为不写"
        elif int(field.get("fieldType") or 0) == 5:
            kinds[str(field.get("fieldTitle"))] = 5
        else:
            skipped[name] = "字段不是图片类型"

    # 商品备注只记录本次推送时间，不继承旧版价格/销量摘要。
    remark, remark_kind, remark_title = _remark_plan(
        {} if profile == "merch" else columns, fields, skipped, doc_key, tab_id)
    if remark is not None:
        values[remark_title] = remark
        kinds[remark_title] = remark_kind

    _apply_raw_sources(record, fields, values, kinds, skipped, doc_key, tab_id)

    required_fields = list(spec["required"])
    if profile == "merch":
        required_fields.extend(name for name in ("周边价格", "首发日期")
                               if str(columns.get(name) or "").strip())
    for required in dict.fromkeys(required_fields):
        title = target_of(required)
        if not title or title not in values:
            raise ImportErrorDetail(f"必需字段无法写入：{required}")
    return values, kinds, skipped


def _candidate_columns(row: dict) -> dict:
    """候选行 → 表格列字典；下划线开头的内部字段不参与写入。"""
    return {str(key): ("" if value is None else str(value))
            for key, value in (row or {}).items() if not str(key).startswith("_")}


def event_key(columns: dict) -> str:
    return "event:" + bridge._song_title_key(columns.get("活动名称"))


def merch_key(columns: dict) -> str:
    return "merch:" + bridge._song_title_key(columns.get("周边名称"))


def _candidate_record(columns: dict, key: str, title: str, account: str,
                      platform: str, day: str, images=None, existing: bool = False,
                      raw=None) -> dict:
    images = list(images or [])
    return {"key": key, "title": title, "account": account, "platform": platform,
            "time": day, "columns": columns, "images": [str(i.path) for i in images],
            "expected_images": len(images), "missing_slots": [], "_images": images,
            "_existing": existing, "_raw": dict(raw or {})}


def _promo_local_images(row: dict, media_root: Path) -> list:
    """行内本地封面/宣传图 → LocalImage；缺文件或越出票务目录的跳过。"""
    paths = [str(p) for p in (row.get("_promo_images") or [])]
    if not paths:
        paths = [str(p) for p in (row.get("_images") or [])
                 if Path(str(p)).parent.name in ("cover", "images")]
    images, seen = [], set()
    for text in paths:
        try:
            image = LocalImage.inspect(Path(text), media_root)
        except ImportErrorDetail:
            continue
        if image.upload_name in seen:
            continue
        seen.add(image.upload_name)
        images.append(image)
    return images


def event_records_from_rows(rows: list[dict]) -> list[dict]:
    """线下活动候选行 → 可上传记录：新增行带本地宣传图，已存在行只追加图片。"""
    from toolbox.config_manager import export_category_path, get_export_dir

    media_root = export_category_path("tickets", Path(get_export_dir()))
    records = []
    for row in rows:
        columns = _candidate_columns(row)
        name = str(columns.get("活动名称") or "").strip()
        if not name:
            continue
        records.append(_candidate_record(
            columns, event_key(columns), name,
            str(columns.get("城市") or columns.get("活动类型") or ""),
            "线下活动", str(columns.get("活动日期") or ""),
            images=_promo_local_images(row, media_root),
            existing=bool(row.get("_existing")), raw=row.get("_raw")))
    return records


def merch_records_from_rows(rows: list[dict]) -> list[dict]:
    """周边图鉴候选行 → 可上传记录，并保留本地商品图/现场图路径。"""
    records = []
    for row in rows:
        columns = _candidate_columns(row)
        name = str(columns.get("周边名称") or "").strip()
        if not name:
            continue
        record = _candidate_record(
            columns, merch_key(columns), name,
            str(columns.get("来源渠道") or ""), "周边图鉴",
            str(columns.get("首发日期") or ""), raw=row.get("_raw"))
        raw = record["_raw"]
        paths, site = bridge.shopping_image_paths(raw)
        record["_image_paths"] = list(row.get("_images") or paths)
        record["_image_paths_site"] = list(row.get("_image_paths_site") or site)
        record["_shop_sidecar"] = row.get("_shop_sidecar") or ""
        if row.get("_existing"):
            record["blocked"] = "周边图鉴只允许新增候选行"
        else:
            try:
                groups = _merch_image_groups(record)
                record["_merch_digests"] = _merch_digests(groups)
                record["expected_images"] = len({img.path for group in groups.values() for img in group})
                record["_merch_mapping"] = field_maps.signature(bridge.SONG_DOC_KEY, bridge.MERCH_TAB_ID)
            except ImportErrorDetail as exc:
                record["blocked"] = str(exc)
        records.append(record)
    return records


def event_remote_keys(rows: list[dict], doc_key="", tab_id="") -> set[str]:
    keys = set()
    title = field_maps.target(doc_key, tab_id, "活动名称")
    if not title:
        return keys
    for row in rows:
        name = bridge._song_title_key(
            _live_cell_text((row.get("values") or {}).get(title)))
        if name:
            keys.add("event:" + name)
    return keys


def merch_remote_keys(rows: list[dict], doc_key="", tab_id="") -> set[str]:
    keys = set()
    title = field_maps.target(doc_key, tab_id, "周边名称")
    if not title:
        return keys
    for row in rows:
        name = bridge._song_title_key(
            _live_cell_text((row.get("values") or {}).get(title)))
        if name:
            keys.add("merch:" + name)
    return keys


def song_remote_keys(rows: list[dict], doc_key="", tab_id="") -> dict[str, list]:
    """远端完整歌曲按歌曲名建立身份键，用于跳过已存在歌曲。"""
    keys: dict[str, list] = {}
    title = field_maps.target(doc_key, tab_id, "歌曲名称")
    if not title:
        return keys
    for row in rows:
        values = row.get("values") or {}
        key = bridge._song_title_key(bridge._song_cell_text(values.get(title)))
        if key:
            keys.setdefault(key, []).append(row.get("recordID"))
    return keys


def count_song_title_keys(rows: list[dict], doc_key="", tab_id="") -> dict[str, int]:
    return {key: len(ids) for key, ids in song_remote_keys(rows, doc_key, tab_id).items()}


def make_manifest(project=ROOT, days=30):
    project = project.resolve()
    result, sources = pending_result(project, days)
    catalogue = build_catalogue(project, sources)
    records, missing = records_from_rows(project, result["rows"], catalogue)
    manifest = {"version": 1, "created_at": datetime.now(BEIJING).isoformat(),
                "source": {"doc_key": "DRnd3bkhkQUR1aEJr", "tab_id": "ss_h2uh2s", "stats": result["stats"]},
                "records": records}
    return manifest, missing


def load_manifest(path: Path, project=ROOT, skip_missing=False):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        raise ImportErrorDetail("无法读取中间层导入清单") from None
    if data.get("version") != 1 or not isinstance(data.get("records"), list) or not 1 <= len(data["records"]) <= 50:
        raise ImportErrorDetail("中间层导入清单版本或记录数异常")
    records = copy.deepcopy(data["records"])
    seen = set()
    for record in records:
        columns = record["columns"]
        key = link_key(columns.get("作品链接") or columns.get("动态链接(b站)"))
        if not key or key != record.get("key") or key in seen:
            raise ImportErrorDetail("导入清单主键缺失、不一致或重复")
        seen.add(key)
        if record.get("missing_slots") and not skip_missing:
            raise ImportErrorDetail("有本地缺图，请补齐或显式选择 --skip-missing-images")
        record["_images"] = [LocalImage.inspect(project / p, project / "download/已获取数据")
                             for p in record["images"]]
        if len(record["_images"]) + len(record.get("missing_slots", [])) != record["expected_images"]:
            raise ImportErrorDetail("图集数量与中间层清单不一致")
    return records


# ==================== 直播记录：API 写回（只构造 payload，不发送） ====================

LIVE_FIELDS = ("直播账户", "直播标题", "开始时间", "结束时间", "直播平台", "直播链接1")
LIVE_REQUIRED_FIELDS = ("直播标题", "开始时间")
# 公式列只登记跳过原因，永不写入
LIVE_READONLY_FIELDS = ("直播时长", "直播距今")


def live_key(row: dict) -> str:
    """直播行的去重键：优先回放链接，其次「开始日期 + 标题」。"""
    label, url = tables.split_link(row.get("直播链接1"))
    if url:
        return "link:" + url
    day = str(row.get("开始时间") or "")[:10]
    title = str(row.get("直播标题") or "").strip()
    return f"date:{day}|{title}"


def live_key_from_values(values: dict, doc_key="", tab_id="") -> str:
    """远端表格行（按列名取值）→ 直播去重键；列名按字段映射解析。"""
    values = values or {}

    def text(name):
        title = field_maps.target(doc_key, tab_id, name)
        return _live_cell_text(values.get(title)) if title else ""

    def day(name):
        title = field_maps.target(doc_key, tab_id, name)
        return _ms_to_day(values.get(title)) if title else ""

    return live_key({"直播标题": text("直播标题"),
                     "开始时间": day("开始时间"),
                     "直播链接1": text("直播链接1")})


def make_live_plan(record: dict, fields: list[dict], available_only=True,
                   doc_key="", tab_id=""):
    """直播记录行 → OpenAPI values/kinds/skipped，只做编码，不发送请求。

    公式列（直播时长/直播距今）不写；多选列没有既有选项时跳过该字段并记原因；
    链接列写成 `[{type:url, text:显示文本, link:URL}]`，保留两级结构。
    字段映射（config tcdoc_field_maps）把这些内部列改写到目标表别的列。
    """
    values, kinds, skipped = {}, {}, {}
    for name in LIVE_READONLY_FIELDS:
        title = field_maps.target(doc_key, tab_id, name)
        if title and any(f.get("fieldTitle") == title for f in fields):
            skipped[name] = "公式列不写"
    for name in LIVE_FIELDS:
        target = field_maps.target(doc_key, tab_id, name)
        raw = record.get(name, "")
        if not target:
            continue
        hits = [f for f in fields if f.get("fieldTitle") == target]
        if len(hits) != 1:
            if not available_only:
                raise ImportErrorDetail(f"字段无法唯一匹配：{name}→{target}")
            skipped[name] = "目标缺少字段"
            continue
        field = hits[0]
        title, kind = field["fieldTitle"], int(field.get("fieldType") or 1)
        if kind == 19:
            skipped[name] = "公式列不写"
            continue
        if name in ("直播账户", "直播平台") and kind in {9, 17}:
            text = str(raw or "").strip()
            if not text:
                continue
            options = [o for o in field_options(field)
                       if o.get("text") == text and o.get("id")]
            if len(options) != 1:
                skipped[name] = "没有匹配的既有选项"
                continue
            values[title] = options
            kinds[title] = kind
            continue
        if kind == 4:  # 日期：腾讯要求毫秒时间戳
            day = str(raw or "")[:10]
            if not day:
                continue
            try:
                moment = datetime.fromisoformat(day)
            except ValueError:
                skipped[name] = "日期无法识别"
                continue
            moment = (moment.replace(tzinfo=BEIJING)
                      if moment.tzinfo is None else moment.astimezone(BEIJING))
            values[title] = str(int(moment.timestamp() * 1000))
            kinds[title] = kind
            continue
        if kind == 8:  # 链接：保留显示文本 + URL
            label, url = tables.split_link(raw)
            if not url:
                continue
            values[title] = [{"type": "url", "text": label or url, "link": url}]
            kinds[title] = kind
            continue
        if kind == 1:  # 文本
            text = str(raw or "")
            if not text:
                continue
            values[title] = [{"type": "text", "text": text}]
            kinds[title] = kind
            continue
        skipped[name] = "字段类型不匹配"
    remark, remark_kind, remark_title = _remark_plan(record, fields, skipped,
                                                     doc_key, tab_id)
    if remark is not None:
        values[remark_title] = remark
        kinds[remark_title] = remark_kind
    _apply_raw_sources(record, fields, values, kinds, skipped, doc_key, tab_id)
    for required in LIVE_REQUIRED_FIELDS:
        title = field_maps.target(doc_key, tab_id, required)
        if not title or title not in values:
            raise ImportErrorDetail(f"必需字段无法写入：{required}")
    return values, kinds, skipped


def preview_lives(rows: list[dict], fields: list[dict], remote_keys=(),
                  available_only=True, doc_key="", tab_id="") -> dict:
    """直播记录写回预演：返回每条 payload 与跳过去重结果，**不发送任何请求**。"""
    remote = {str(key) for key in (remote_keys or ())}
    out: dict = {"records": [], "duplicates": [], "errors": [], "sent": 0}
    for row in rows:
        key = live_key(row)
        try:
            values, kinds, skipped = make_live_plan(row, fields, available_only,
                                                   doc_key, tab_id)
        except ImportErrorDetail as exc:
            out["errors"].append({"key": key, "title": row.get("直播标题"),
                                  "error": str(exc)})
            continue
        item = {"key": key, "title": row.get("直播标题"),
                "operation": "skip" if key in remote else "add",
                "skipped_fields": skipped, "values": values, "kinds": kinds}
        if key in remote:
            out["duplicates"].append(item)
        else:
            out["records"].append(item)
    return out


def _live_cell_text(raw) -> str:
    """OpenAPI 单元格值 → 纯文本（链接取 URL、文本取 text、日期原样）。"""
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, dict):
                parts.append(str(item.get("link") or item.get("text") or ""))
            elif item not in (None, ""):
                parts.append(str(item))
        return " ".join(p for p in parts if p)
    if isinstance(raw, dict):
        return str(raw.get("link") or raw.get("text") or "")
    return str(raw or "")


def _ms_to_day(raw) -> str:
    """毫秒时间戳 → YYYY-MM-DD（已是日期文本则截前 10 位）。"""
    text = str(raw or "").strip()
    if text.isdigit() and len(text) >= 12:
        try:
            return datetime.fromtimestamp(int(text) / 1000, tz=BEIJING).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    return text[:10]


@_serialized_write
def write_lives(client, rows: list[dict], *, limit: int = 1, apply: bool = True,
                verify_each: bool = True, emit=lambda event: None) -> dict:
    """直播记录写回：预演 → 去重 → addRecords → 读回校验。

    limit=1 时只写第一条（单条试写）；apply=False 只返回预演结果，不调用任何写接口。
    """
    fields = client.get_fields()
    before = client.get_records()
    known = {live_key_from_values(record.get("values") or {},
                                  client.doc_key, client.tab_id)
             for record in before}
    preview = preview_lives(rows, fields, remote_keys=known, available_only=True,
                            doc_key=client.doc_key, tab_id=client.tab_id)
    receipt = {"phase": "complete", "apply": apply, "rows_before": len(before),
               "rows_after": len(before), "sent": 0,
               "added": [], "skipped": [item["key"] for item in preview["duplicates"]],
               "errors": preview["errors"]}
    if not apply:
        receipt["preview"] = preview
        return receipt

    todo = preview["records"]
    if limit and int(limit) > 0:
        todo = todo[:int(limit)]
    if todo:
        data_protection.validate_batch_count(len(todo))
        for item in todo:
            data_protection.validate_write(client.doc_key, client.tab_id, {
                "addRecords": {"records": [{"values": item["values"]}]}}, fields=fields)

    def save_history(status="成功", note=""):
        remark_text = ""
        remark_titles = set(bridge.REMARK_ALIASES) | {
            field_maps.target(client.doc_key, client.tab_id, name)
            for name in bridge.REMARK_ALIASES}
        for item in todo:
            for title in remark_titles:
                if not title:
                    continue
                block = (item.get("values") or {}).get(title)
                if isinstance(block, list) and block and isinstance(block[0], dict):
                    remark_text = str(block[0].get("text") or "")
                    break
            if remark_text:
                break
        push_history.record(
            tab_name=getattr(client, "sheet_title", "") or "",
            tab_id=str(getattr(client, "tab_id", "") or ""),
            doc_key=str(getattr(client, "doc_key", "") or ""),
            profile="lives", source="单条试写", status=status,
            added=len(receipt["added"]), skipped=len(receipt["skipped"]),
            failed=sum(1 for added in receipt["added"] if not added.get("verified")),
            record_ids=[added.get("record_id") for added in receipt["added"]],
            remark=remark_text, note=note)

    try:
        for item in todo:
            rid = client.add_record(item["values"])
            receipt["sent"] += 1
            added = {"key": item["key"], "title": item["title"], "record_id": rid,
                     "verified": False, "skipped_fields": item["skipped_fields"]}
            if verify_each:
                fresh = client.get_records()
                saved = [row for row in fresh if row.get("recordID") == rid]
                if len(saved) != 1:
                    raise ImportErrorDetail(f"新增记录未查回：{rid}")
                checks = verify(saved[0], item["values"], item["kinds"], [])
                added["checks"] = checks
                added["verified"] = bool(checks) and all(checks.values())
                if not added["verified"]:
                    raise ImportErrorDetail(f"读回不一致，停止后续写入：{rid}")
                receipt["rows_after"] = len(fresh)
            receipt["added"].append(added)
            emit({"phase": "record_created", **added})
    except ImportErrorDetail as exc:
        save_history("失败", str(exc))
        raise
    save_history()
    return receipt


def make_plan(record: dict, fields: list[dict], available_only=False,
              allow_new_options=False, doc_key="", tab_id=""):
    columns = record["columns"]
    aliases = {**ALIASES, "作品时长": ("作品时长",), "动态链接(b站)": ("动态链接(b站)",)}
    # 字段映射：内部字段名 → 目标表列名；映射成空串的字段本次不写
    for name in list(aliases):
        target = field_maps.target(doc_key, tab_id, name)
        if not target:
            aliases.pop(name, None)
        elif target != name:
            aliases[name] = (target,)
    values, kinds, skipped = {}, {}, {}
    for name, names in aliases.items():
        value = columns.get(name, "")
        hits = [f for f in fields if f.get("fieldTitle") in names]
        if len(hits) != 1:
            if not available_only:
                raise ImportErrorDetail(f"字段无法唯一匹配：{name}")
            skipped[name] = "目标缺少字段"
            continue
        f = hits[0]
        title, kind = f["fieldTitle"], f["fieldType"]
        if name == "封面图":
            if kind != 5:
                raise ImportErrorDetail("封面图字段不是图片类型")
            kinds[title] = kind
            continue
        if name in CHOICE_COLUMNS and kind in {9, 17}:
            options = [o for o in field_options(f) if o.get("text") == value and o.get("id")]
            if len(options) == 1:
                encoded = [options[0]]
            elif allow_new_options and value:
                # 只给文本、不给 id：腾讯表格按「快速添加」新建该选项（新 UP 主自动登记）
                encoded = [{"text": value}]
            elif not available_only:
                raise ImportErrorDetail(f"字段没有唯一既有选项：{name}")
            else:
                skipped[name] = "没有匹配的既有选项"
                continue
        elif name == "发布时间" and kind == 4:
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                raise ImportErrorDetail("发布时间无法识别") from None
            date = date.replace(tzinfo=BEIJING) if date.tzinfo is None else date.astimezone(BEIJING)
            encoded = str(int(date.timestamp() * 1000))
        elif name in {"作品链接", "动态链接(b站)"} and kind == 8:
            if not value:
                continue
            if not link_key(value):
                raise ImportErrorDetail("原帖链接无法确定平台身份")
            encoded = [{"type": "url", "text": value, "link": value}]
        elif kind == 1:
            encoded = [{"type": "text", "text": value}]
        else:
            if not available_only:
                raise ImportErrorDetail(f"字段类型不匹配：{name}")
            skipped[name] = "字段类型不匹配"
            continue
        values[title] = encoded
        kinds[title] = kind
    remark, remark_kind, remark_title = _remark_plan(columns, fields, skipped,
                                                     doc_key, tab_id)
    if remark is not None:
        values[remark_title] = remark
        kinds[remark_title] = remark_kind
    _apply_raw_sources(record, fields, values, kinds, skipped, doc_key, tab_id)
    for required in ("作品标题", "作品内容", "发布时间"):
        title = field_maps.target(doc_key, tab_id, required)
        if not title or title not in values:
            raise ImportErrorDetail(f"必需字段无法写入：{required}")
    # 沿用本次已校验的字段别名，旧表中的「链接」也是作品链接。
    link_titles = [title for name in bridge.LINK_COLUMNS for title in aliases.get(name, ())]
    if not any(title and kinds.get(title) == 8 for title in link_titles):
        raise ImportErrorDetail("没有可写的原帖链接字段")
    if record.get("_images") and not any(kind == 5 for kind in kinds.values()):
        raise ImportErrorDetail("没有可写的图片字段")
    return values, kinds, skipped


def new_choice_options(records: list[dict], fields: list[dict],
                       doc_key="", tab_id="") -> dict[str, list[str]]:
    """这批记录会新建的下拉选项：{字段名: [新选项文本...]}。

    只用于上传前向用户确认；不写任何东西。字段映射改到别的列时按目标列名找字段。
    """
    by_title = {f.get("fieldTitle"): f for f in fields if f.get("fieldTitle")}
    out: dict[str, list[str]] = {}
    for record in records:
        for name in CHOICE_COLUMNS:
            value = str(record["columns"].get(name) or "").strip()
            target = field_maps.target(doc_key, tab_id, name)
            if not target:
                continue
            field = by_title.get(target)
            if not value or field is None or field.get("fieldType") not in {9, 17}:
                continue
            if any(o.get("text") == value and o.get("id") for o in field_options(field)):
                continue
            bucket = out.setdefault(target, [])
            if value not in bucket:
                bucket.append(value)
    return out


def count_remote_keys(rows: list[dict], doc_key="", tab_id="") -> dict[str, int]:
    """按原帖链接统计出现次数：>1 说明表里已有重复行。"""
    counts: dict[str, int] = {}
    for row in rows:
        for key in remote_keys([row], doc_key, tab_id):
            counts[key] = counts.get(key, 0) + 1
    return counts


def remote_keys(rows: list[dict], doc_key="", tab_id="", *, cell_keys=None):
    keys = {}
    titles = []
    link_title = field_maps.target(doc_key, tab_id, "作品链接")
    if link_title:
        titles.append(link_title)
        if link_title == "作品链接":
            titles.append("链接")   # 旧表把这一列叫「链接」
    dyn_title = field_maps.target(doc_key, tab_id, "动态链接(b站)")
    if dyn_title:
        titles.append(dyn_title)
    for row in rows:
        values = row.get("values") or {}
        for title in titles:
            cell = values.get(title)
            matches = (cell_keys(cell) if cell_keys else
                       (link_key(part.get("link", "")) for part in cell or [] if isinstance(part, dict)))
            for key in matches:
                if key:
                    keys.setdefault(key, []).append(row["recordID"])
    return keys


def _plain_text(value) -> str:
    """读回核对用：忽略空白差异（备注换行、表格自动补空格不算不一致）。"""
    return re.sub(r"\s+", "", str(value or ""))


def verify(row: dict, values: dict, kinds: dict, images: list[LocalImage],
           image_groups: dict[str, list[LocalImage]] | None = None, *,
           match_image_ids: bool = False):
    saved, checks = row.get("values") or {}, {}
    for title, kind in kinds.items():
        actual, expected = saved.get(title), values.get(title)
        if kind == 5:
            group = list(images) if image_groups is None else list(image_groups.get(title) or [])
            entries = actual or []
            checks[title] = isinstance(entries, list) and len(entries) == len(group) and all(isinstance(i, dict) for i in entries)
            if checks[title] and group:
                checks[title] = [i.get("title") for i in entries] == [i.upload_name for i in group]
                if match_image_ids:
                    ids = [i.get("id") or i.get("imageID") for i in entries]
                    checks[title] = (checks[title] and ids == [i["imageID"] for i in expected]
                                     and len(set(ids)) == len(group))
                else:
                    checks[title] = (checks[title] and
                                     len({i.get("id") for i in entries if i.get("id")}) == len(group))
        elif kind == 1:
            actual_text = "".join(str(i.get("text") or "") for i in actual or [] if isinstance(i, dict))
            target = ((expected or [{}])[0].get("text")
                      if isinstance(expected, list) else expected)
            checks[title] = _plain_text(actual_text) == _plain_text(target)
        elif kind == 8:
            checks[title] = isinstance(actual, list) and any(i.get("link") == expected[0]["link"] for i in actual if isinstance(i, dict))
        elif kind == 4:
            checks[title] = str(actual) == str(expected)
        else:
            # 单选/多选：按文本核对（新选项由表格快速添加，写入时还没有 id）
            checks[title] = (isinstance(actual, list)
                             and [str(i.get("text") or "") for i in actual if isinstance(i, dict)]
                             == [str(i.get("text") or "") for i in expected if isinstance(i, dict)])
    return checks


CHOICE_TITLES = ("发布账号", "发布平台", "动态类型", "发布位置")


def choice_values(record: dict, fields: list[dict], doc_key="", tab_id=""):
    """为四个单选列构造写入值：已有同名选项复用其 id，缺失时只给文本由表内快速添加。"""
    values, skipped = {}, {}
    for name in CHOICE_TITLES:
        target = field_maps.target(doc_key, tab_id, name)
        text = str(record["columns"].get(name) or "").strip()
        if not target:
            continue
        hits = [f for f in fields if f.get("fieldTitle") == target]
        if len(hits) != 1:
            skipped[name] = "目标缺少字段"
            continue
        field = hits[0]
        if field.get("fieldType") not in {9, 17}:
            skipped[name] = "字段不是单选类型"
            continue
        if not text:
            skipped[name] = "本地值为空"
            continue
        title = str(field.get("fieldTitle"))
        existing = [o for o in field_options(field) if o.get("text") == text and o.get("id")]
        values[title] = [{"id": existing[0]["id"], "text": text}] if existing else [{"text": text}]
    return values, skipped


class ChoiceFillClient(LocalImportClient):
    """仅补写四个单选列：沿用同一身份校验，拒绝其他改动。"""

    def update_records(self, records: list[dict]) -> list[dict]:
        validate_target(self.doc_key, self.tab_id, self.allow_test)
        if (self.doc_key, self.tab_id) != TEST_TARGET:
            raise ImportErrorDetail("补写选项仅允许本次授权测试目标")
        if not records:
            return []
        allowed = {field_maps.target(self.doc_key, self.tab_id, name)
                   for name in CHOICE_TITLES}
        for record in records:
            if (not str(record.get("recordID") or "")
                    or set(record.get("values") or {}) - allowed):
                raise ImportErrorDetail("只允许按 recordID 补写四个单选列")
        path = (f"/smartbook/v2/files/{quote(self.file_id, safe='')}"
                f"/sheets/{quote(self.tab_id, safe='')}")
        data = self._request("POST", path, {"updateRecords": {"records": records}}, record_write=True)
        result = data.get("updateRecords")
        rows = result.get("records") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) != len(records):
            raise UnknownWriteResult("补写结果缺少逐条回执，请按 recordID 读回核对")
        return rows


def fill_choices(client, records, *, apply=False, emit=lambda event: None):
    """按中间层清单补写四个单选列，并逐条读回核对文本。"""
    fields = client.get_fields()
    before = client.get_records()
    by_key = {}
    for row in before:
        for key, ids in remote_keys([row], client.doc_key, client.tab_id).items():
            by_key.setdefault(key, ids[0])
    plan, updates = [], []
    for record in records:
        rid = by_key.get(record["key"])
        values, skipped = choice_values(record, fields, client.doc_key, client.tab_id)
        plan.append({"key": record["key"], "title": record["columns"]["作品标题"],
                     "record_id": rid, "values": {k: v[0].get("text") for k, v in values.items()},
                     "skipped_fields": skipped})
        if values and rid:
            updates.append({"recordID": rid, "values": values})
    emit({"phase": "fill_preview", "apply": apply, "rows_before": len(before),
          "planned": len(updates), "records": plan})
    result = {"phase": "fill_complete", "apply": apply, "rows_before": len(before),
              "updated": 0, "verified": 0, "failed": []}
    if not apply:
        return result
    if client.get_fields() != fields:
        raise ImportErrorDetail("字段在预览后变化，请重新预览")
    receipts = client.update_records(updates)
    result["updated"] = len(receipts)
    after = {row["recordID"]: row for row in client.get_records()}
    for item in updates:
        saved = after.get(item["recordID"])
        ok = bool(saved)
        if ok:
            for title, expected in item["values"].items():
                actual = [i.get("text") for i in (saved.get("values") or {}).get(title) or [] if isinstance(i, dict)]
                if actual != [expected[0].get("text")]:
                    ok = False
        if ok:
            result["verified"] += 1
        else:
            result["failed"].append(item["recordID"])
    emit(result)
    if result["failed"]:
        raise ImportErrorDetail("补写后读回不一致，请按 record_id 核对")
    return result


def _record_title(record: dict) -> str:
    return str(record.get("title") or record["columns"].get("歌曲名称")
               or record["columns"].get("作品标题") or "")


def _image_write_entries(values: dict, title: str = "宣传图") -> list[dict]:
    """读回值里的图片条目 → 可回写 imageID；缺图片 ID 时报错，避免覆盖丢图。"""
    raw = (values or {}).get(title)
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list) or not all(isinstance(i, dict) for i in raw):
        raise ImportErrorDetail("目标行图片列格式异常，无法安全追加")
    entries = []
    for item in raw:
        image_id = str(item.get("id") or item.get("imageID") or "")
        if not image_id:
            raise ImportErrorDetail("目标行已有图片缺少图片 ID，请在腾讯文档里手动补图")
        entries.append({"imageID": image_id})
    return entries


def _image_titles(values: dict, title: str = "宣传图") -> list[str]:
    raw = (values or {}).get(title)
    if not isinstance(raw, list):
        return []
    return [str(i.get("title") or "") for i in raw if isinstance(i, dict)]


def _event_live_index(rows: list[dict], doc_key="", tab_id="") -> dict:
    """线上记录 → 活动键对应的 record；同名只取第一条。"""
    index = {}
    title = field_maps.target(doc_key, tab_id, "活动名称")
    if not title:
        return index
    for row in rows:
        values = row.get("values") or {}
        key = "event:" + bridge._song_title_key(_live_cell_text(values.get(title)))
        if key != "event:" and key not in index:
            index[key] = row
    return index


def _validate_merch_fields(record, fields, doc_key, tab_id):
    """商品只写入选定的周边图鉴，关键列不允许用其它来源静默替换。"""
    validate_target(doc_key, tab_id)
    if tab_id != bridge.MERCH_TAB_ID:
        raise ImportErrorDetail("当前目标不是周边图鉴，请重新选择并比对")
    pairs = field_maps.mapping(doc_key, tab_id)
    if "_merch_mapping" in record and record["_merch_mapping"] != tuple(sorted(pairs.items())):
        raise ImportErrorDetail("周边字段映射已更改，请重新比对并确认")
    expected = {"周边名称": (1,), "周边价格": (1,), "产品图": (5, 6), "封面图": (5, 6)}
    if record.get("_image_paths_site"):
        expected["现场图"] = (5, 6)
    if record["columns"].get("首发日期"):
        expected["首发日期"] = (1, 4)
    # 类型异常不得退回文本写入。保留用户的自定义列名与显式不写的可选列。
    names = {field.get("fieldTitle") for field in fields}
    for column, source in pairs.items():
        if column not in names or not source:
            continue
        if column in bridge.REMARK_ALIASES:
            if source not in bridge.REMARK_ALIASES:
                raise ImportErrorDetail("周边备注只能使用程序上传备注，请检查字段映射")
        elif column in field_maps.INTERNAL_FIELDS["merch"] and source != column:
            raise ImportErrorDetail(f"周边字段来源冲突：{column}，请检查字段映射")
    for internal in field_maps.INTERNAL_FIELDS["merch"]:
        title = field_maps.target(doc_key, tab_id, internal)
        hits = [f for f in fields if title and f.get("fieldTitle") == title]
        if not hits and internal not in expected:
            continue
        if (len(hits) != 1 or sum(source == internal for source in pairs.values()) > 1):
            raise ImportErrorDetail(f"请检查「{internal}」列是否存在、唯一且已启用写入")
        kind = hits[0].get("fieldType")
        if (type(kind) not in (str, int) or not str(kind).isdecimal()
                or len(str(kind)) > 2 or int(kind) == 0):
            raise ImportErrorDetail(f"「{internal}」字段类型无效，请刷新表格")
        if internal in bridge.REMARK_ALIASES and int(kind) != 1:
            raise ImportErrorDetail("周边备注需要文本列，请检查表格列类型")
        if internal in expected and int(kind) not in expected[internal]:
            raise ImportErrorDetail(f"「{internal}」字段类型不符，请检查表格列类型")


def _merch_image_groups(record: dict) -> dict:
    """只接受本商品旁车列出的本地文件，确认前和持锁提交前均核对。"""
    from toolbox.config_manager import export_category_path, get_export_dir_readonly
    from toolbox.image_safety import read_image_bytes
    from toolbox.shopping_archive import inside, item_key, metadata_path

    raw = record.get("_raw") or {}
    root = export_category_path("taobao_shop", Path(get_export_dir_readonly()))
    if not record.get("_image_paths"):
        raise ImportErrorDetail("缺少本地商品图，请先在购物解析下载该商品的图片")
    try:
        if record.get("_shop_sidecar"):
            sidecar = inside(record["_shop_sidecar"], root)
        elif raw.get("本地图片目录"):
            # 旧展示行可能只保留原始资料。目录只是定位提示，仍须重读旁车。
            sidecar = metadata_path(inside(raw["本地图片目录"], root), "item.json")
        else:
            raise ImportErrorDetail("请先在购物解析归档商品详情和图片，再重新比对")
        data = bridge.read_shop_item(sidecar, root)
        folder = sidecar.parent.parent if sidecar.parent.name == "资料" else sidecar.parent
        key = item_key(data.get("商品ID"))
        # 老目录没有归档信息。存在时必须与商品资料属于同一件商品。
        manifest_path = inside(folder / "资料" / "归档信息.json", folder)
        if manifest_path.exists():
            manifest = json.loads(read_image_bytes(manifest_path, 65536).decode("utf-8-sig"))
            if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
                    or manifest.get("kind") != "shopping_archive"
                    or str(manifest.get("item_id") or "") != key):
                raise ImportErrorDetail("归档信息与商品资料不一致，请重新归档后比对")
        if data.get("本地图片目录") and inside(data["本地图片目录"], root) != folder:
            raise ImportErrorDetail("商品图片目录与归档不一致，请重新比对")
        candidate = bridge.shopping_candidate(data)
        columns = record["columns"]
        if (data != raw or record.get("key") != merch_key(columns)
                or any(columns.get(name, "") != candidate[key] for name, key in (
                    ("周边名称", "name"), ("周边价格", "price"), ("首发日期", "date"),
                    ("来源渠道", "author"), ("获取方式", "acquire")))
                or record.get("_image_paths") != candidate["images"]
                or record.get("_image_paths_site", []) != candidate["site_images"]):
            raise ImportErrorDetail("商品资料或图片清单已变更，请重新比对并确认")
        groups = {}
        for title, paths in (("产品图", candidate["images"]), ("现场图", candidate["site_images"])):
            if not paths:
                continue
            groups[title] = [LocalImage.inspect(Path(path), folder) for path in paths]
        groups["封面图"] = groups["产品图"][:1]
        return groups
    except (OSError, ValueError, TypeError, RecursionError):
        raise ImportErrorDetail("商品归档不可用或图片路径不安全，请重新归档后比对") from None


def _merch_digests(groups):
    return {name: tuple((image.path, image.digest) for image in images)
            for name, images in groups.items()}


def _merch_upload(client, groups, receipt, emit, key):
    """按已预检的目标列上传，同一文件（含首图封面）只提交一次。"""
    tickets, entries = {}, {}
    for title, images in groups.items():
        entries[title] = []
        for image in images:
            if image.path not in tickets:
                image.read_verified()
                ticket = client.upload_image(image)
                if not isinstance(ticket, str) or not ticket.strip():
                    raise ImportErrorDetail("商品图片上传未返回有效 ID，未新增该行")
                tickets[image.path] = ticket
                receipt["uploaded_images"] += 1
                emit({"phase": "image_uploaded", "key": key,
                      "name": image.upload_name, "kind": "merch"})
            entry = {"imageID": tickets[image.path]}
            if entry in entries[title]:
                raise ImportErrorDetail("同一商品图片列返回重复 ID，未新增该行")
            entries[title].append(entry)
    return entries, len(tickets)


def append_candidates(records: list[dict], live: dict, doc_key="",
                      tab_id="") -> list[dict]:
    """已存在活动只保留还有本地图片可追加的行；已补齐的丢弃。

    `live` 是 `_event_live_index(get_records())` 的结果；桌面与 WebUI 共用。
    保留下来的行会把 `_images` 收紧成待追加的图片，并写入 `_record_id`。
    """
    promo_title = field_maps.target(doc_key, tab_id, "宣传图") or "宣传图"
    kept = []
    for record in records:
        if not record.get("_existing"):
            continue
        row = live.get(record["key"])
        if row is None:
            record["blocked"] = "目标活动行已不存在，请重新比对"
            kept.append(record)
            continue
        values = row.get("values") or {}
        present = set(_image_titles(values, promo_title))
        missing = [image for image in record.get("_images") or []
                   if image.upload_name not in present]
        if not missing:
            continue
        record["_images"] = missing
        record["images"] = [str(image.path) for image in missing]
        record["_record_id"] = str(row.get("recordID") or "")
        record["_existing_images"] = len(present)
        kept.append(record)
    return kept


def _validate_song_target(doc_key, tab_id):
    validate_target(doc_key, tab_id)
    if (doc_key, tab_id) != (bridge.SONG_DOC_KEY, bridge.SONG_TAB_ID):
        raise ImportErrorDetail("歌曲与上传目标不一致，请重新选择完整歌曲")


@_serialized_write
def run(client, records, *, apply=False, available_only=False, verify_each=True,
        emit=lambda event: None, profile="posts", allow_new_options=False,
        source="上传", approved_options=None, post_review=None):
    """预览并导入记录。

    verify_each=True（命令行默认）逐条新增后立刻读回，异常即停；
    周边图鉴始终逐条读回。其它界面批量上传传 False 时整批新增完只读回一次。
    profile="songs" 仅用于完整歌曲：按歌曲名去重，只新增。
    新增下拉选项须通过 approved_options 精确批准；旧布尔参数本身不授予新增权限。
    source 只用于推送历史（批量上传 / 单行上传等）。
    post_review 仅供资产页在同一写入锁内复核已确认的作品、刷新状态及取消请求。
    """
    if post_review is not None:
        if profile != "posts" or not apply or not verify_each or available_only:
            raise ImportErrorDetail("资产上传须逐条新增并读回核验")
        post_review.check_target(client, records)
    if profile == "songs":
        _validate_song_target(client.doc_key, client.tab_id)
        verify_each = True
    if profile == "merch":
        verify_each = True
        validate_target(client.doc_key, client.tab_id)
        if client.tab_id != bridge.MERCH_TAB_ID:
            raise ImportErrorDetail("商品与上传目标不一致，请重新选择周边图鉴")
    if available_only and (client.doc_key, client.tab_id) != TEST_TARGET:
        raise ImportErrorDetail("只写可用字段的例外仅允许本次授权测试目标")
    fields = client.get_fields()
    doc_key, tab_id = client.doc_key, client.tab_id
    if profile == "songs":
        plans = [(record, *make_song_plan(record, fields, doc_key, tab_id))
                 for record in records]
    elif profile in ("events", "merch"):
        plans = [(record, *make_candidate_plan(record, fields, profile, doc_key, tab_id))
                 for record in records]
    else:
        plans = [(record, *make_plan(record, fields, available_only, bool(apply) or allow_new_options,
                                     doc_key, tab_id))
                 for record in records]
    comment_field = None
    if profile == "posts":
        comment_title = field_maps.target(doc_key, tab_id,
                                          comment_images.COMMENT_FIELD_TITLE)
        comment_field = next(
            (field for field in fields
             if str(field.get("fieldTitle") or "") == comment_title
             and int(field.get("fieldType") or 0) == 5), None)
    before = client.get_records()
    if profile == "songs":
        known = {"song:" + key for key in song_remote_keys(before, doc_key, tab_id)}
    elif profile == "events":
        known = event_remote_keys(before, doc_key, tab_id)
    elif profile == "merch":
        known = merch_remote_keys(before, doc_key, tab_id)
    elif post_review is not None:
        known = post_review.known_keys(fields, before)
    else:
        known = set(remote_keys(before, doc_key, tab_id))
    live_events = (_event_live_index(before, doc_key, tab_id)
                   if profile == "events" else {})

    def operation(record) -> str:
        if record.get("_existing"):
            return "append_images"
        return "skip" if record["key"] in known else "add"

    emit({"phase": "preview", "apply": apply, "doc_key": client.doc_key, "tab_id": client.tab_id,
          "records": [{"key": r["key"], "title": _record_title(r),
                       "images": r["expected_images"] if profile == "merch" else len(r["_images"]),
                       "comment_images": len(r.get("_comment_images") or []),
                       "comment_note": r.get("comment_note") or "",
                       "missing_images": len(r["missing_slots"]), "skipped_fields": skipped,
                       "operation": operation(r)}
                      for r, v, k, skipped in plans]})
    receipt = {"phase": "complete", "doc_key": client.doc_key, "tab_id": client.tab_id, "apply": apply,
               "rows_before": len(before), "rows_after": len(before), "added": [], "skipped": [],
               "appended": [],
               "uploaded_images": 0, "uploaded_comment_images": 0,
               "comment_image_failures": 0,
               "missing_images": sum(len(r["missing_slots"]) for r in records),
               "updated": 0, "deleted": 0}
    if not apply:
        return receipt

    writing = [(record, values, kinds) for record, values, kinds, _ in plans
               if operation(record) != "skip"]
    if profile == "posts":
        needed = new_choice_options([record for record, _, _ in writing], fields, doc_key, tab_id)
        approved = approved_options if approved_options is not None else {}
        if post_review is not None and not writing:
            approved = {}  # 确认期间全部已上传，本次不会写记录或新增选项。
        if (type(approved) is not dict
                or any(type(title) is not str or type(names) is not list
                       or any(type(name) is not str for name in names)
                       or len(names) != len(set(names)) for title, names in approved.items())
                or {title: sorted(names) for title, names in approved.items()}
                   != {title: sorted(names) for title, names in needed.items()}):
            raise ImportErrorDetail("本批新增下拉选项与已确认内容不一致，请重新确认后上传")
    merch_groups = {}
    if writing:
        data_protection.validate_batch_count(len(writing))
        for record, values, kinds in writing:
            if post_review is not None:
                post_review.check_choices(values, kinds)
            if profile == "posts" and not record.get("_comment_images_prepared"):
                emit({"phase": "comment_prepare", "key": record["key"],
                      "title": _record_title(record)})
                prepare_comment_images(record)
                emit({"phase": "comment_prepared", "key": record["key"],
                      "count": len(record.get("_comment_images") or []),
                      "note": record.get("comment_note") or ""})
            proposed = copy.deepcopy(values)
            if profile == "merch":
                if record.get("blocked"):
                    raise ImportErrorDetail(str(record["blocked"]))
                groups = _merch_image_groups(record)
                if _merch_digests(groups) != record.get("_merch_digests"):
                    raise ImportErrorDetail("预览后商品图片发生变化，请重新比对并确认")
                mapped = {field_maps.target(doc_key, tab_id, title): group
                          for title, group in groups.items()}
                if not all(mapped) or len(mapped) != len(groups) or mapped.keys() & values.keys():
                    raise ImportErrorDetail("商品图片列映射无效，请重新核对")
                merch_groups.setdefault(record["key"], mapped)
                for title, group in mapped.items():
                    proposed[title] = [{"imageID": "pending-local-validation"} for _ in group]
            cover_source = ("宣传图" if profile == "events"
                            else "封面图" if profile in ("posts", "songs") else "")
            cover_title = (field_maps.target(doc_key, tab_id, cover_source)
                           if cover_source else "")
            image_title = (cover_title if cover_title and kinds.get(cover_title) == 5
                           else next((title for title, kind in kinds.items() if kind == 5), ""))
            if cover_title and image_title and record.get("_images"):
                proposed[image_title] = [{"imageID": "pending-local-validation"}]
            comment_title = str((comment_field or {}).get("fieldTitle") or "")
            if (record.get("_comment_images") and comment_title
                    and comment_title != image_title):
                proposed[comment_title] = [{"imageID": "pending-local-validation"}]
            data_protection.validate_write(doc_key, tab_id, {
                "addRecords": {"records": [{"values": proposed}]}}, fields=fields)

    remark_text = ""
    remark_titles = set(bridge.REMARK_ALIASES) | {
        field_maps.target(doc_key, tab_id, name) for name in bridge.REMARK_ALIASES}
    for _record, values, _kinds, _skipped in plans:
        for title in remark_titles:
            if not title:
                continue
            block = values.get(title)
            if isinstance(block, list) and block and isinstance(block[0], dict):
                remark_text = str(block[0].get("text") or "")
                break
        if remark_text:
            break

    def save_history(status="成功", note=""):
        push_history.record(
            tab_name=getattr(client, "sheet_title", "") or "",
            tab_id=str(getattr(client, "tab_id", "") or ""),
            doc_key=str(getattr(client, "doc_key", "") or ""),
            profile=profile, source=source, status=status,
            added=len(receipt["added"]), skipped=len(receipt["skipped"]),
            images=receipt["uploaded_images"],
            failed=sum(1 for item in receipt["added"] if not item.get("verified")),
            record_ids=[item.get("record_id") for item in receipt["added"]],
            remark=remark_text, note=note)

    try:
        pending_verify = []
        pending_append_verify = []
        if post_review is not None and writing:
            post_review.begin_write()
        for record, values, kinds, skipped in plans:
            try:
                if post_review is not None:
                    post_review.check_cancelled()
                if record.get("_existing"):
                    live = live_events.get(record["key"])
                    if live is None:
                        raise ImportErrorDetail("目标活动行已不存在，请重新比对后再上传")
                    rid = str(live.get("recordID") or "")
                    if not rid:
                        raise ImportErrorDetail("目标活动行缺少 recordID，无法追加宣传图")
                    live_values = live.get("values") or {}
                    promo_title = field_maps.target(doc_key, tab_id, "宣传图") or "宣传图"
                    existing_entries = _image_write_entries(live_values, promo_title)
                    existing_names = set(_image_titles(live_values, promo_title))
                    pending_images = [image for image in record["_images"]
                                      if image.upload_name not in existing_names]
                    if not pending_images:
                        receipt["skipped"].append({"key": record["key"], "record_ids": [rid]})
                        continue
                    image_title = next(
                        (title for title, kind in kinds.items() if kind == 5), "")
                    if not image_title:
                        raise ImportErrorDetail("目标表没有可写的「宣传图」图片列")
                    tickets = []
                    for image in pending_images:
                        image.read_verified()
                        tickets.append(client.upload_image(image))
                        receipt["uploaded_images"] += 1
                        emit({"phase": "image_uploaded", "key": record["key"],
                              "name": image.path.name, "kind": "promo"})
                    client.update_image_field(
                        rid, image_title,
                        existing_entries + [{"imageID": ticket} for ticket in tickets])
                    item = {"key": record["key"], "title": _record_title(record),
                            "record_id": rid, "image_count": len(pending_images),
                            "cover_image_count": 0, "comment_image_count": 0,
                            "comment_failed_count": 0, "comment_note": "",
                            "missing_images": 0, "skipped_fields": skipped,
                            "verified": False, "appended": True,
                            "existing_images": len(existing_entries)}
                    receipt["appended"].append(item)
                    receipt["updated"] += 1
                    emit({"phase": "images_appended", **item})
                    pending_append_verify.append(
                        (item, rid, len(existing_entries), pending_images))
                    continue
                if record["key"] in known:
                    receipt["skipped"].append({"key": record["key"], "record_ids": []})
                    continue
                cover_source = ("宣传图" if profile == "events"
                        else "封面图" if profile in ("posts", "songs") else "")
                cover_title = (field_maps.target(doc_key, tab_id, cover_source)
                               if cover_source else "")
                image_groups = merch_groups.get(record["key"], {})
                merch_entries, merch_count = {}, 0
                if profile == "merch":
                    if not receipt["added"]:
                        from toolbox import sync_refresh
                        allowed, why = sync_refresh.upload_allowed(
                            client.doc_key, client.tab_id)
                        if not allowed:
                            raise ImportErrorDetail(str(why))
                        sync_refresh.invalidate("周边图鉴即将提交")
                        if sync_refresh.is_fresh(client.doc_key, client.tab_id)[0]:
                            raise ImportErrorDetail("刷新凭证无法作废，未提交商品图片或记录")
                    merch_entries, merch_count = _merch_upload(
                        client, image_groups, receipt, emit, record["key"])
                # 配置成「不写图片列」时不传图，免得白传一轮
                images = record["_images"] if cover_title else []
                for image in images:
                    image.read_verified()
                tickets = []
                for image in images:
                    tickets.append(client.upload_image(image))
                    receipt["uploaded_images"] += 1
                    emit({"phase": "image_uploaded", "key": record["key"],
                          "name": image.path.name, "kind": "cover"})

                image_title = (cover_title if cover_title and kinds.get(cover_title) == 5
                               else next((title for title, kind in kinds.items()
                                          if kind == 5), ""))
                comment_selected = (list(record.get("_comment_images") or [])
                                    if profile == "posts" else [])
                comment_note = str(record.get("comment_note") or "")
                comment_tickets = []
                comment_uploaded = []
                comment_title = str((comment_field or {}).get("fieldTitle") or "")
                if comment_selected and image_title == comment_title:
                    comment_note = _join_notes(
                        comment_note, "封面图与评论区图片是同一字段，未写入评论区图片")
                    comment_selected = []
                if comment_selected and comment_field is None:
                    comment_note = _join_notes(
                        comment_note, "目标表没有可写的「评论区图片」字段")
                elif comment_selected:
                    for image in comment_selected:
                        try:
                            image.read_verified()
                        except ImportErrorDetail:
                            comment_note = _join_notes(
                                comment_note, "评论区图片跳过：文件已变化")
                            continue
                        try:
                            ticket = client.upload_image(image)
                        except ImportErrorDetail:
                            comment_note = _join_notes(
                                comment_note, "评论区图片上传失败")
                            continue
                        comment_tickets.append(ticket)
                        comment_uploaded.append(image)
                        receipt["uploaded_images"] += 1
                        receipt["uploaded_comment_images"] += 1
                        emit({"phase": "image_uploaded", "key": record["key"],
                              "name": image.path.name, "kind": "comment"})
                comment_failed = len(comment_selected) - len(comment_uploaded)

                values = copy.deepcopy(values)
                values.update(merch_entries)
                kinds.update(dict.fromkeys(merch_entries, 5))
                if tickets and image_title:
                    values[image_title] = [{"imageID": ticket} for ticket in tickets]
                if comment_tickets and comment_field is not None:
                    values[comment_title] = [
                        {"imageID": ticket} for ticket in comment_tickets]
                    kinds[comment_title] = 5
                if image_title:
                    image_groups[image_title] = images
                if comment_tickets:
                    image_groups[comment_title] = comment_uploaded

                rid = client.add_record(values)
                known.add(record["key"])
                added = {"key": record["key"], "title": _record_title(record), "record_id": rid,
                         "image_count": len(images) + len(comment_uploaded) + merch_count,
                         "cover_image_count": 1 if merch_entries else len(images),
                         "comment_image_count": len(comment_uploaded),
                         "comment_failed_count": comment_failed,
                         "comment_note": comment_note,
                         "missing_images": len(record["missing_slots"]),
                         "skipped_fields": skipped, "verified": False}
                receipt["added"].append(added)
                receipt["comment_image_failures"] += comment_failed
                receipt["rows_after"] = receipt["rows_before"] + len(receipt["added"])
                emit({"phase": "record_created", **added})
                if verify_each:
                    fresh = client.get_records()
                    saved = [row for row in fresh if row.get("recordID") == rid]
                    if len(saved) != 1:
                        raise ImportErrorDetail("新增记录未查回，请按 record_id 核对")
                    checks = verify(saved[0], values, kinds, images, image_groups,
                                    match_image_ids=profile == "merch")
                    added.update({"verified": all(checks.values()), "checks": checks})
                    receipt["rows_after"] = len(fresh)
                    if post_review is not None and added["verified"]:
                        # 复用逐条读回的最新清单，不再给刚被其他端上传的后续作品传图。
                        try:
                            known.update(post_review.known_keys(fields, fresh, saved_key=record["key"]))
                        except ImportErrorDetail:
                            added["verified"] = False
                            raise
                    emit({"phase": "readback", **added})
                    if not added["verified"]:
                        raise ImportErrorDetail("读回不一致，停止后续条目")
                else:
                    pending_verify.append((added, values, kinds, images, image_groups))
            except ImportErrorDetail as exc:
                emit({**receipt, "phase": "stopped", "key": record["key"], "error": str(exc),
                      "unknown_record_outcome": isinstance(exc, UnknownWriteResult)})
                raise

        if pending_verify:
            fresh = client.get_records()
            saved_by_id = {str(row.get("recordID")): row for row in fresh if row.get("recordID")}
            counts = (count_song_title_keys(fresh, doc_key, tab_id) if profile == "songs"
                      else count_remote_keys(fresh, doc_key, tab_id))
            for added, values, kinds, images, image_groups in pending_verify:
                if profile in ("events", "merch"):
                    # 候选表只给「新增」授权，重复性由名称键在上方 already-skip 判断
                    added["duplicate"] = False
                    lookup = ""
                else:
                    lookup = added["key"][5:] if profile == "songs" else added["key"]
                    added["duplicate"] = counts.get(lookup, 0) > 1
                saved = saved_by_id.get(str(added["record_id"]))
                if saved is None:
                    emit({"phase": "readback", **added})
                    continue
                checks = verify(saved, values, kinds, images, image_groups)
                added.update({"verified": all(checks.values()), "checks": checks})
                emit({"phase": "readback", **added})
            receipt["rows_after"] = len(fresh)
            receipt["duplicates"] = [item["key"] for item in receipt["added"] if item.get("duplicate")]
        if pending_append_verify:
            fresh = client.get_records()
            by_id = {str(row.get("recordID")): row for row in fresh if row.get("recordID")}
            for item, rid, before_count, images in pending_append_verify:
                row = by_id.get(rid)
                promo_title = field_maps.target(doc_key, tab_id, "宣传图") or "宣传图"
                titles = _image_titles((row or {}).get("values") or {}, promo_title)
                ok = (row is not None
                      and len(titles) == before_count + len(images)
                      and all(image.upload_name in titles for image in images))
                item["verified"] = ok
                emit({"phase": "readback", **item})
                if not ok:
                    raise ImportErrorDetail("追加宣传图后读回不一致，请到表格里核对")
            receipt["rows_after"] = len(fresh)
    except ImportErrorDetail as exc:
        save_history("失败", str(exc))
        raise
    save_history(note=(f"追加宣传图 {len(receipt['appended'])} 条"
                       if receipt["appended"] else ""))
    return receipt




def _proofread_client(payload, client=None):
    from toolbox.tcdoc.proofreading import business

    business.validate_handoff(payload)
    target = payload["target"]
    validate_target(str(target["doc_key"]), str(target["tab_id"]))
    if client is None:
        import auth as auth_module
        client = LocalImportClient(
            ManagedAuth(lambda: auth_module.get_cookie("tcdoc_openapi")),
            str(target["doc_key"]), str(target["tab_id"]))
        client.connect()
    if (str(client.doc_key), str(client.tab_id)) != (
            str(target["doc_key"]), str(target["tab_id"])):
        raise ImportErrorDetail("校对目标与中间层连接不一致，请重新校对")
    return client


def _proofread_read(client):
    try:
        return client.get_fields(), client.get_records()
    except Exception:
        raise ImportErrorDetail("读取云端字段或记录失败，请重新比对；未自动重试") from None


def proofread_cloud_preview(payload, *, client=None, cancel=None):
    """Read-only comparison of a confirmed business plan with the live table."""
    from toolbox.tcdoc.proofreading import business

    business.validate_handoff(payload, cancel=cancel)
    if payload["business"]["request"]["request_id"] in _PROOFREAD_CONSUMED:
        raise ImportErrorDetail("这份校对结果已经执行过，请重新读取校对")
    client = _proofread_client(payload, client)
    fields, rows = _proofread_read(client)
    return business.preview(payload, fields, rows, cancel=cancel)


def _proofread_schema_unchanged(before, after, allowed_options):
    """Allow only options created by preceding verified rows in this batch."""
    if set(before) != set(after):
        return False
    for fid, old in before.items():
        fresh = after[fid]
        if any(old.get(key) != fresh.get(key)
               for key in ("fieldID", "fieldTitle", "fieldType")):
            return False
        original = old.get("_options") or []
        current = fresh.get("_options") or []
        if [option for option in current if option in original] != original:
            return False
        extras = [option for option in current if option not in original]
        names = [str(option.get("text") or "") for option in extras]
        if (len(names) != len(set(names)) or any(
                name not in allowed_options.get(old["fieldTitle"], set())
                for name in names)):
            return False
    return True


def _proofread_verify(row, values, kinds, images, image_groups):
    from toolbox.tcdoc import openapi
    legacy_kinds = {title: kind for title, kind in kinds.items() if kind not in (2, 3)}
    checks = verify(row, values, legacy_kinds, images, image_groups)
    saved = row.get("values") or {}
    for title, kind in kinds.items():
        if kind in (2, 3):
            field = {"fieldType": kind}
            checks[title] = (openapi.value_key(field, saved.get(title)) ==
                             openapi.value_key(field, values.get(title)))
    return checks


def run_proofread(payload, cloud_preview, selected_ids, *, approved_options=None,
                  client=None, emit=None, cancel=None):
    """Write only frozen reviewed values, under the existing cross-process lock.

    Legacy defaults, downloads and comment rendering belong before review. This
    writer never calls make_plan, field_maps, or a media preparation function.
    A request is consumed at the first remote write attempt, including images.
    """
    from toolbox import sync_refresh
    from toolbox.tcdoc.proofreading import business

    emit = emit or (lambda event: None)
    payload, cloud_preview = copy.deepcopy(payload), copy.deepcopy(cloud_preview)
    business.validate_handoff(payload, cancel=cancel)
    request = payload["business"]["request"]
    request_id = str(request["request_id"])
    client = _proofread_client(payload, client)
    receipt = {"phase": "complete", "apply": True,
               "doc_key": client.doc_key, "tab_id": client.tab_id,
               "request_id": request_id, "rows_before": 0, "rows_after": 0,
               "added": [], "skipped": [], "uploaded_images": 0,
               "uploaded_comment_images": 0, "missing_images": 0,
               "updated": 0, "deleted": 0, "verified": True,
               "unknown_record_outcome": False, "cancelled": False,
               "created_options": {}}
    attempted = False
    history_remark = ""

    def check():
        if cancel and cancel():
            receipt["cancelled"] = True
            raise InterruptedError("上传已取消，已完成的记录保留，请重新校对")

    def gate():
        allowed, why = sync_refresh.upload_allowed()
        if not allowed:
            raise ImportErrorDetail(str(why))

    def begin_attempt():
        nonlocal attempted
        if not attempted:
            gate()
            # invalidate() may swallow storage errors. Verify the gate is really
            # stale before the first remote side effect; otherwise do not write.
            sync_refresh.invalidate("校对业务上传即将提交")
            if sync_refresh.is_fresh()[0]:
                raise ImportErrorDetail("刷新凭证无法作废，未提交云端操作；请检查本地存储")
            _PROOFREAD_CONSUMED.add(request_id)
        attempted = True

    def history(status, note=""):
        try:
            push_history.record(
                tab_name=str(payload["target"].get("tab_name") or ""),
                tab_id=client.tab_id, doc_key=client.doc_key,
                profile=request["profile"], source=request["source"], status=status,
                added=len(receipt["added"]), skipped=len(receipt["skipped"]),
                images=receipt["uploaded_images"],
                failed=sum(not item["verified"] for item in receipt["added"]),
                record_ids=[item["record_id"] for item in receipt["added"]],
                remark=history_remark, note=note)
        except Exception:
            receipt["history_warning"] = "云端结果已保留，本地推送历史保存失败"

    check()
    gate()
    with _write_lock():
        try:
            check()
            gate()
            if request_id in _PROOFREAD_CONSUMED:
                raise ImportErrorDetail("这份校对结果已经执行过，请重新读取校对")
            fields, rows = _proofread_read(client)
            entries = business.validate_selected(
                payload, cloud_preview, fields, rows, selected_ids,
                approved_options=approved_options, cancel=cancel)
            writing = [entry for entry in entries if entry["operation"] != "skip"]
            if writing:
                data_protection.validate_batch_count(len(writing))
                for entry in writing:
                    proposed = copy.deepcopy(entry["values"])
                    for title, images in entry["image_groups"].items():
                        if images:
                            proposed[title] = [{"imageID": "pending-local-validation"}]
                    data_protection.validate_write(client.doc_key, client.tab_id, {
                        "addRecords": {"records": [{"values": proposed}]}}, fields=fields)
            remark_title = next((title for title, fid in payload["mapping"].items()
                                 if fid == request.get("remark_field_id")), "")
            if remark_title:
                history_remark = next(("".join(str(part.get("text") or "")
                                              for part in entry["values"].get(remark_title, [])
                                              if isinstance(part, dict))
                                       for entry in entries if entry["operation"] == "add"), "")
            receipt["rows_before"] = receipt["rows_after"] = len(rows)
            allowed_created = {}
            baseline = cloud_preview["schema"]

            def recheck(entry):
                check()
                current_fields, current_rows = _proofread_read(client)
                fresh = business.preview(payload, current_fields, current_rows, cancel=cancel)
                current = next((action for action in fresh["actions"]
                                if action["source_id"] == entry["source_id"]), {})
                if (not _proofread_schema_unchanged(baseline, fresh["schema"], allowed_created)
                        or current.get("review_fingerprint", current.get("fingerprint")) !=
                        entry.get("review_fingerprint", entry.get("fingerprint"))):
                    raise ImportErrorDetail("云端字段、选项或当前行匹配已变化，已停止；请重新校对")
                check()
                return current_rows

            for index, entry in enumerate(entries):
                check()
                if index:
                    recheck(entry)
                if entry["operation"] == "skip":
                    receipt["skipped"].append({
                        key: copy.deepcopy(entry.get(key))
                        for key in ("source_id", "key", "title", "record_ids")})
                    continue
                values = copy.deepcopy(entry["values"])
                groups = entry["image_groups"]
                for title, images in groups.items():
                    tickets = []
                    for image in images:
                        check()
                        image.read_verified()
                        begin_attempt()
                        try:
                            ticket = client.upload_image(image)
                        except data_protection.ProtectionError:
                            raise
                        except Exception:
                            raise UnknownWriteResult("图片上传结果无法确认，已停止且不会自动重试；请人工核对") from None
                        tickets.append({"imageID": ticket})
                        receipt["uploaded_images"] += 1
                        is_comment = any(image is candidate for candidate in entry["comment_images"])
                        receipt["uploaded_comment_images"] += int(is_comment)
                        emit({"phase": "image_uploaded", "key": entry["key"],
                              "name": image.upload_name, "kind": "comment" if is_comment else "cover"})
                    if tickets:
                        values[title] = tickets
                # Uploads may take time; another cloud editor is not bound by our lock.
                recheck(entry)
                check()
                begin_attempt()
                try:
                    rid = client.add_record(values)
                    if not isinstance(rid, str) or not rid:
                        raise UnknownWriteResult("新增回执缺少记录身份")
                    added = {"source_id": entry["source_id"], "key": entry["key"],
                             "title": entry["title"], "record_id": rid,
                             "verified": False, "image_count": sum(map(len, groups.values())),
                             "cover_image_count": len(entry["images"]),
                             "comment_image_count": len(entry["comment_images"]),
                             "checks": {}}
                    receipt["added"].append(added)
                    emit({"phase": "record_created", **added})
                    fresh = client.get_records()
                    matches = [row for row in fresh if str(row.get("recordID") or "") == rid]
                    if len(matches) != 1:
                        raise UnknownWriteResult("新增记录未能唯一读回")
                    checks = _proofread_verify(matches[0], values, entry["kinds"], entry["images"], groups)
                    saved_preview = business.preview(payload, client.get_fields(), fresh)
                    saved_action = next((action for action in saved_preview["actions"]
                                         if action["source_id"] == entry["source_id"]), {})
                    checks["唯一对应"] = saved_action.get("record_ids") == [rid]
                    added.update({"verified": bool(checks) and all(checks.values()), "checks": checks})
                    receipt["rows_after"] = len(fresh)
                    emit({"phase": "readback", **added})
                    if not added["verified"]:
                        raise UnknownWriteResult("新增记录读回内容不一致")
                except data_protection.ProtectionError:
                    raise
                except Exception:
                    raise UnknownWriteResult("新增结果未能确认，已停止且不会自动重试；请到腾讯文档核对") from None
                created_now = {title: [name for name in names
                                       if name not in allowed_created.get(title, set())]
                               for title, names in entry["created_options"].items()}
                for title, names in entry["created_options"].items():
                    allowed_created.setdefault(title, set()).update(names)
                    receipt["created_options"].setdefault(title, []).extend(
                        name for name in names if name not in receipt["created_options"][title])
                added["created_options"] = {title: names for title, names in created_now.items() if names}
                receipt["missing_images"] += len(entry.get("missing_slots") or [])
            _PROOFREAD_CONSUMED.add(request_id)
        except Exception as exc:
            receipt["verified"] = False
            receipt["unknown_record_outcome"] = isinstance(exc, UnknownWriteResult)
            exc.receipt = copy.deepcopy(receipt)
            emit({**receipt, "phase": "stopped", "error": str(exc)})
            if attempted:
                history("失败", str(exc))
            raise
        finally:
            if attempted:
                # Invalidate before releasing the shared lock, even on cancel/unknown.
                try:
                    sync_refresh.invalidate("校对业务上传已尝试，需重新刷新后再写")
                except Exception:
                    receipt["refresh_warning"] = "刷新凭证再次作废失败；本次请求已消费，请人工检查"
    history("成功")
    return receipt


def _snapshot_manifest_path(target) -> Path:
    from toolbox.tcdoc import revision

    try:
        directory = revision._history_dir("中间层")
        target = revision._output_path(target)
        if (any(_is_reserved(part) for part in target.parts[1:])
                or target == directory or not target.is_relative_to(directory)
                or target.exists() and not target.is_file()):
            raise ValueError("invalid manifest output")
    except InterruptedError:
        raise
    except (OSError, TypeError, ValueError):
        revision._check_active()
        raise ImportErrorDetail("中间层清单路径无效，只能保存在专用目录") from None
    return target


def _write_snapshot_manifest(target, data) -> Path:
    from toolbox.tcdoc import revision

    target = _snapshot_manifest_path(target)
    try:
        with revision._atomic_output(target) as stream:
            for chunk in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(data):
                revision._check_active()
                stream.write(chunk)
        revision._check_active()
    except InterruptedError:
        raise
    except (OSError, TypeError, ValueError, revision.RevisionError):
        revision._check_active()
        raise ImportErrorDetail(
            "生成中间层清单失败，请检查资源限额、磁盘空间与文件占用") from None
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doc-key", required=True)
    parser.add_argument("--tab-id", required=True)
    parser.add_argument("--allow-test-document", action="store_true")
    parser.add_argument("--manifest", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--snapshot", action="store_true")
    modes.add_argument("--apply", action="store_true")
    parser.add_argument("--available-fields-only", action="store_true")
    parser.add_argument("--skip-missing-images", action="store_true")
    parser.add_argument("--fill-choices", action="store_true",
                        help="按清单补写发布账号/发布平台/动态类型/发布位置四个单选列")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    def emit(event):
        print(json.dumps(event, ensure_ascii=False), flush=True)
    try:
        validate_target(args.doc_key, args.tab_id, args.allow_test_document)
        if args.snapshot and args.fill_choices:
            raise ImportErrorDetail("生成清单与补写单选列不能同时执行")
        if args.snapshot:
            target = _snapshot_manifest_path(args.manifest)
            data, missing = make_manifest(days=args.days)
            target = _write_snapshot_manifest(target, data)
            emit({"phase": "snapshot", "file": str(target), "stats": data["source"]["stats"],
                  "local_images": sum(len(r["images"]) for r in data["records"]),
                  "missing_images": len(missing), "missing": [{"key": i["key"], "slot": i["slot"],
                    "name": i["path"].name if i["path"] else None} for i in missing]})
            return 0
        install_readonly_guard()
        records = load_manifest(args.manifest, skip_missing=args.skip_missing_images)
        auth = ManagedAuth(managed_cookie_reader())
        client_cls = ChoiceFillClient if args.fill_choices else LocalImportClient
        client = client_cls(auth, args.doc_key, args.tab_id, args.allow_test_document)
        client.connect()
        if args.fill_choices:
            emit(fill_choices(client, records, apply=args.apply, emit=emit))
        else:
            emit(run(client, records, apply=args.apply,
                     available_only=args.available_fields_only, emit=emit))
        return 0
    except ImportErrorDetail as exc:
        emit({"phase": "error", "error": str(exc), "unknown_record_outcome": isinstance(exc, UnknownWriteResult)})
        return 3 if isinstance(exc, UnknownWriteResult) else 2


if __name__ == "__main__":
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())

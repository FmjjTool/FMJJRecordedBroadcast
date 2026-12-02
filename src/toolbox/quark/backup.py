# -*- coding: utf-8 -*-
"""夸克网盘备份 · 备份引擎（扫描 → 比对 → 上传 → 记录）。

GUI「立即备份」和 Windows 计划任务（`main.py --quark-backup`）走的是同一份实现，
区别只在有没有进度回调。

增量口径（增量追加，云端多余文件不删）：
1. 状态库无记录 → 传；
2. size 或 mtime 变化 → 传；
3. 状态库有记录且未变 → 跳过；
4. 状态库无记录但云端同名同大小 → 直接补记录跳过（防止状态库被删后整盘重传）。
"""

from __future__ import annotations

import fnmatch
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from toolbox.netdisk_progress import TransferSpeed

from . import state
from .config import Mapping, load_mappings


class QuarkAuthError(RuntimeError):
    """未登录 / Cookie 总开关关闭 / Cookie 已失效。"""


@dataclass
class BackupResult:
    mapping_id: str = ""
    local_dir: str = ""
    remote_dir: str = ""
    scanned: int = 0
    uploaded: int = 0
    skipped: int = 0
    failed: int = 0
    bytes: int = 0
    started_at: str = ""
    finished_at: str = ""
    errors: list[str] = field(default_factory=list)
    message: str = ""
    ok: bool = True
    # 本次上传后生成的分享（share_url 为空表示没建）
    share_dir: str = ""
    share_url: str = ""
    share_passcode: str = ""

    def summary(self) -> str:
        parts = [f"扫描 {self.scanned}", f"上传 {self.uploaded}",
                 f"跳过 {self.skipped}"]
        if self.failed:
            parts.append(f"失败 {self.failed}")
        if self.bytes:
            parts.append(human_size(self.bytes))
        return " · ".join(parts)


def human_size(num: float) -> str:
    num = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TB"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ==================== 客户端 ====================

def build_client(provider: str = "quark", lanes=None):
    """按 Cookie 管理的当前登录态构造对应后端的客户端。

    各后端的客户端接口一致（list_index / ensure_dir / upload_file / delete_files / digest），
    所以引擎本身不区分夸克还是百度。`lanes` 为分片上传并发路数，留空读全局设置。
    """
    from auth import get_cookie

    provider = (provider or "quark").strip()
    from .config import PROVIDERS
    if provider not in PROVIDERS:
        raise QuarkAuthError('网盘平台不受支持')
    if lanes is None:
        from .config import load_upload_lanes
        lanes = load_upload_lanes()
    cookie = get_cookie(provider)
    if not cookie:
        from .config import PROVIDERS
        name = PROVIDERS.get(provider, provider)
        raise QuarkAuthError(
            f"{name}未登录或 Cookie 总开关已关闭，请到「Cookie 管理 → {name}」登录后再试")
    if provider == "baidu":
        from toolbox.baidu.api import BaiduClient
        return BaiduClient(cookie, lanes=lanes)
    if provider == "yun139":
        from toolbox.yun139.api import Yun139Client
        return Yun139Client(cookie, lanes=lanes)
    if provider == "115":
        from toolbox.drive115.api import Drive115Client
        return Drive115Client(cookie)
    from .api import QuarkClient
    return QuarkClient(cookie, lanes=lanes)



# ==================== 扫描 ====================

def _excluded(rel_path: str, patterns: list[str]) -> bool:
    """按相对路径匹配排除规则（同时看 basename 和前缀目录）。"""
    rel_path = rel_path.replace("\\", "/").lstrip("./")
    name = rel_path.rsplit("/", 1)[-1]
    for pattern in patterns:
        pat = pattern.strip().lstrip("./")
        if not pat:
            continue
        if fnmatch.fnmatch(rel_path, pat) or fnmatch.fnmatch(name, pat):
            return True
        if pat.endswith("/*") and rel_path.startswith(pat[:-1]):
            return True
        if rel_path == pat or rel_path.startswith(pat + "/"):
            return True
    return False


def iter_files(mapping: Mapping):
    """遍历映射的本地目录，产出 (绝对路径, 相对路径)。目录级排除会整体跳过。"""
    root = Path(mapping.local_dir)
    if not root.is_dir():
        return
    patterns = mapping.exclude_patterns()
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for name in dirnames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if not _excluded(rel, patterns):
                keep.append(name)
        dirnames[:] = sorted(keep)
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _excluded(rel, patterns):
                continue
            yield Path(dirpath) / name, rel


def _remote_path(mapping: Mapping, rel_path: str) -> str:
    base = mapping.remote_dir.strip("/")
    parent = rel_path.replace("\\", "/").rsplit("/", 1)[0] if "/" in rel_path else ""
    if base and parent:
        return f"{base}/{parent}"
    return base or parent


def _emit(progress, **payload):
    if progress is None:
        return
    try:
        progress(payload)
    except Exception:  # noqa: BLE001 - 界面回调异常不能打断备份
        pass


def _say(log, message: str):
    if log is not None:
        try:
            log(message)
        except Exception:  # noqa: BLE001
            pass


# 这些错误重试也没用：权限、容量、平台硬限制，直接失败让上层记一条
_NO_RETRY_HINTS = ("0 字节", "5 GB", "未登录", "认证失败", "签名错误",
                   "不存在", "无权限", "空间不足", "容量不足")


def _is_retryable(exc: Exception) -> bool:
    """判断一次上传失败值不值得从断点重试。

    受控传输、协议校验、鉴权与硬限制失败不重试，避免重放结果不明的写入；
    其余旧调用链的可恢复错误才沿用有界重试。
    """
    if getattr(exc, 'retryable', None) is False or getattr(exc, "is_auth", False):
        return False
    text = str(exc)
    return not any(hint in text for hint in _NO_RETRY_HINTS)


def _upload_with_retry(client, path, remote_dir: str, *, hashes, resume,
                       on_stage, on_progress, log, rel: str,
                       attempts: int = 3, stop_event=None):
    """上传一个文件，可恢复错误自动从断点重试（指数退避）。

    网页协议上传大文件最怕「跑到 90% 掉一次线整份重来」；这里配合 Provider
    的断点续传，掉线后只补没传完的分片。
    """
    last: Exception | None = None
    for index in range(max(1, attempts)):
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("已手动停止")
        try:
            return client.upload_file(
                path, remote_dir, hashes=hashes, resume=resume,
                on_stage=on_stage, on_progress=on_progress)
        except Exception as exc:  # noqa: BLE001 - 分类后再决定是否重试
            last = exc
            if stop_event is not None and stop_event.is_set():
                raise
            if index >= attempts - 1 or not _is_retryable(exc):
                raise
            delay = 3 * (2 ** index)
            _say(log, f"传输中断，{delay}s 后从断点重试（第 {index + 2}/{attempts} 次）："
                      f"{rel}  {exc}")
            if stop_event is not None:
                if stop_event.wait(delay):
                    raise RuntimeError("已手动停止") from exc
            else:
                time.sleep(delay)
    if last is not None:
        raise last
    raise RuntimeError("上传未执行")


# ==================== 单条映射 ====================

def run_mapping(mapping: Mapping, client=None, progress=None, log=None,
                stop_event=None, force: bool = False, *, _planned_files=None) -> BackupResult:
    """执行一条映射的备份，返回结果（不抛业务异常，鉴权失败写入 errors）。"""
    result = BackupResult(mapping_id=mapping.id, local_dir=mapping.local_dir,
                          remote_dir=mapping.remote_dir, started_at=_now())
    files = (_planned_files if _planned_files is not None else
             list(iter_files(mapping)) if mapping.local_dir else [])
    result.scanned = len(files)
    original_progress = progress

    def progress(payload):
        payload = dict(payload)
        payload.setdefault("processed_files", result.uploaded + result.skipped + result.failed)
        payload.setdefault("total_files", len(files))
        payload.setdefault("speed", 0.0)
        _emit(original_progress, **payload)

    def setup_failed(message, detail=None):
        result.ok = False
        result.failed = len(files)
        result.message = message
        result.errors.append(detail or message)
        result.finished_at = _now()
        progress({"phase": "mapping_failed", "name": mapping.title(),
                  "message": message, "percent": 100})
        return result

    if not mapping.local_dir or not Path(mapping.local_dir).is_dir():
        return setup_failed("本地目录不存在",
                            f"本地目录不存在：{mapping.local_dir or '(空)'}")
    if not mapping.remote_dir:
        return setup_failed("未设置云端目录", "未设置云端目标文件夹")
    if not files:
        result.finished_at = _now()
        result.message = "本地目录没有可备份的文件"
        progress({"phase": "done", "current": 0, "total": 0, "percent": 100})
        return result

    _say(log, f"[{mapping.remote_dir}] 待处理 {len(files)} 个文件")
    touched_dirs: set[str] = set()
    try:
        if client is None:
            client = build_client(mapping.provider)
        from toolbox.netdisk_http import (NetdiskSession, bind_resume,
                                         validate_remote_dir, validate_upload_source)
        if isinstance(getattr(client, 'session', None), NetdiskSession):
            client.session.cancelled = stop_event.is_set if stop_event is not None else None
            client.session.check_active()
        if not getattr(client, "supports_upload", True):
            # 115 这类「只有浏览 + 下载」的后端：先明确拒绝，别建目录、别传文件
            return setup_failed(f"{mapping.provider_label()} 的上传还没接入，"
                                f"当前只支持浏览与下载")
    except QuarkAuthError as exc:
        return setup_failed(str(exc))
    except Exception as exc:  # noqa: BLE001 - 网络 / 接口错误
        return setup_failed(f"连接{mapping.provider_label()}失败：{exc}")

    remote_cache: dict[str, dict] = {}
    index_cache: dict[str, dict] = {}
    total = len(files)
    # 总字节数用来算全局进度：大文件（几 GB 的视频）靠文件计数看不出进展
    total_bytes = 0
    for path, _rel in files:
        try:
            total_bytes += path.stat().st_size
        except OSError:
            pass
    done_bytes = 0
    active_sent = 0
    speed_meter = TransferSpeed()

    def file_done(rel, size, status):
        progress({"phase": "file_done", "name": rel, "size": size,
                  "sent": size if status != "failed" else 0,
                  "status": status, "current": result.uploaded + result.skipped + result.failed,
                  "total": total, "percent": _percent()})

    def _percent(sent_extra: int = 0) -> int:
        if total_bytes <= 0:
            return 0
        return int(min(100, (done_bytes + sent_extra) * 100 / total_bytes))

    def _cloud_index(remote_dir: str) -> dict:
        if remote_dir not in index_cache:
            index_cache[remote_dir] = client.list_index(remote_dir)
        return index_cache[remote_dir]

    for index, (path, rel) in enumerate(files, start=1):
        active_sent = 0
        if stop_event is not None and stop_event.is_set():
            result.message = "已手动停止"
            break
        _emit(progress, phase="run", current=index - 1, total=total,
              percent=_percent(), name=rel)
        try:
            _checked_path, stat = validate_upload_source(path)
            remote_dir = validate_remote_dir(_remote_path(mapping, rel))
            resume = state.ResumeHandle(mapping.provider or "quark", str(path),
                                        stat.st_size, stat.st_mtime, remote_dir)
            if isinstance(getattr(client, 'session', None), NetdiskSession):
                resume = bind_resume(resume, client.session)
            has_resume = bool(resume.load())
            preflight = getattr(client, 'validate_upload_resume', None)
            validated_resume = bool(has_resume and callable(preflight)
                                    and preflight(path, remote_dir, resume=resume))
        except Exception:  # noqa: BLE001 - 本地源和断点必须先于云端副作用验证
            result.failed += 1
            result.errors.append(f"{rel}：本地文件或上传断点校验失败，未访问云端")
            file_done(rel, 0, "failed")
            continue

        if mapping.max_file_mb and stat.st_size > mapping.max_file_mb * 1024 * 1024:
            result.skipped += 1
            done_bytes += stat.st_size
            _say(log, f"跳过（超过 {mapping.max_file_mb} MB）：{rel}")
            file_done(rel, stat.st_size, "skipped")
            continue

        try:
            # 已核验的原任务必须先续传/确认，不能被同名大小去重或建目录替代。
            cloud_index = {} if validated_resume else _cloud_index(remote_dir)
        except Exception as exc:  # noqa: BLE001 - 未知目录状态不得当作空目录上传
            result.failed += 1
            done_bytes += stat.st_size
            result.errors.append(f'{rel}：云端目录读取失败，未上传')
            _say(log, f'读取云端目录失败，已停止该文件：{remote_dir or "/"}')
            file_done(rel, stat.st_size, 'failed')
            continue

        cloud = cloud_index.get(path.name) or {}
        cloud_size = cloud.get("size")
        record = state.get_record(mapping.id, str(path))
        same_meta = bool(record) and int(record["size"]) == stat.st_size \
            and abs(float(record["mtime"]) - stat.st_mtime) < 1e-6

        # 快路径：本地没动过 + 云端大小一致 → 不算 md5 直接跳过（3 GB 视频也秒过）
        if not force and same_meta and cloud_size == stat.st_size:
            result.skipped += 1
            done_bytes += stat.st_size
            file_done(rel, stat.st_size, "skipped")
            continue

        # 慢路径：算 md5 判内容。只有内容（或云端那一份）真的变了才重传
        _emit(progress, phase="hash", name=rel, size=stat.st_size,
              current=index - 1, total=total, percent=_percent())
        try:
            md5, sha1 = client.digest(path)
        except Exception:  # noqa: BLE001 - 取消、身份变化或校验失败均不得继续上传
            result.failed += 1
            done_bytes += stat.st_size
            result.errors.append(f"{rel}：文件校验失败，未上传")
            _say(log, f"校验失败，已停止该文件：{rel}")
            file_done(rel, stat.st_size, "failed")
            continue

        if not force and cloud_size == stat.st_size and (
                (record and record.get("md5") == md5) or not record):
            # 内容一致（或云端同名同大小、本机无记录）：不覆盖，只刷新记录
            state.put_record(mapping.id, str(path), remote_dir, stat.st_size,
                             stat.st_mtime, md5, (record or {}).get("fid") or cloud.get("fid", ""))
            result.skipped += 1
            done_bytes += stat.st_size
            _say(log, f"内容一致，跳过：{rel}")
            file_done(rel, stat.st_size, "skipped")
            continue

        try:
            speed_meter.reset()
            active_sent = 0
            _emit(progress, phase="file", name=rel, sent=0, size=stat.st_size,
                  current=index - 1, total=total, percent=_percent())
            if stat.st_size >= 100 * 1024 * 1024:
                _say(log, f"开始上传：{rel}  {human_size(stat.st_size)}（分片上传，进度见进度条）")
            # 尚无跨平台原子替换/回滚协议，不能先删旧文件再冒险上传。
            # 历史状态库 fid 也不能充当当前账户的删除授权。
            if mapping.replace_changed and cloud:
                from toolbox.netdisk_http import NetdiskHTTPError
                raise NetdiskHTTPError('云端存在同名旧版本，安全替换尚未实现；已保留并停止该文件')
            if has_resume:
                _say(log, f"从断点续传：{rel}")
            def upload_progress(sent, size):
                nonlocal active_sent
                active_sent = max(0, min(int(sent), int(size)))
                _emit(progress, phase="file", name=rel, sent=sent, size=size,
                      current=index - 1, total=total, percent=_percent(sent),
                      speed=speed_meter.sample(sent))

            def upload_stage(stage, _name, size):
                nonlocal active_sent
                active_sent = 0
                speed_meter.reset()
                _emit(progress, phase=("hash" if stage == "hash" else "file"),
                      name=rel, size=size, sent=0, current=index - 1,
                      total=total, percent=_percent())

            info = _upload_with_retry(
                client, path, remote_dir, hashes=(md5, sha1), resume=resume,
                log=log, rel=rel, stop_event=stop_event,
                on_stage=upload_stage, on_progress=upload_progress,
            )
            state.put_record(mapping.id, str(path), remote_dir, stat.st_size,
                             stat.st_mtime, info.get("md5", md5), info.get("fid", ""))
            cloud_index[path.name] = {"fid": info.get("fid", ""), "size": stat.st_size}
            done_bytes += stat.st_size
            result.uploaded += 1
            result.bytes += stat.st_size
            touched_dirs.add(remote_dir)
            active_sent = 0
            note = "（秒传）" if info.get("instant") else ""
            _say(log, f"已上传{note}：{rel}  {human_size(stat.st_size)}")
            file_done(rel, stat.st_size, "uploaded")
        except Exception as exc:  # noqa: BLE001 - 单个文件失败不打断整批
            if stop_event is not None and stop_event.is_set():
                result.message = "已手动停止"
                break
            result.failed += 1
            done_bytes += stat.st_size
            active_sent = 0
            message = f"{rel}：{exc}"
            result.errors.append(message)
            _say(log, f"上传失败：{message}")
            index_cache.pop(remote_dir, None)
            file_done(rel, stat.st_size, "failed")

    result.finished_at = _now()
    _share_uploaded_folder(client, mapping, result, touched_dirs, log)
    if result.failed:
        result.ok = False
        result.message = result.message or f"{result.failed} 个文件失败"
    elif not result.message:
        result.message = "完成"
    cancelled = stop_event is not None and stop_event.is_set()
    processed = result.uploaded + result.skipped + result.failed
    _emit(progress, phase="done", current=processed, total=total,
          percent=_percent(active_sent) if cancelled else 100, name="", cancelled=cancelled)
    try:
        state.add_run(result)
    except Exception:  # noqa: BLE001 - 记录失败不影响备份结果
        pass
    return result


# ==================== 分享 ====================

_SHARE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def share_passcode(length: int = 4) -> str:
    """随机提取码（去掉容易看混的 0/o/1/l/i）。"""
    return "".join(secrets.choice(_SHARE_ALPHABET) for _ in range(length))


def share_target_dir(mapping: Mapping, touched: set[str]) -> str:
    """本次上传涉及的文件夹：多个子目录取共同目录，最外只到映射根目录。"""
    root = (mapping.remote_dir or "").strip("/")
    dirs = [d.strip("/") for d in touched if d and d.strip("/")]
    if not dirs:
        return root
    common: list[str] = []
    for column in zip(*(d.split("/") for d in dirs)):
        if len(set(column)) != 1:
            break
        common.append(column[0])
    path = "/".join(common)
    if root and not (path == root or path.startswith(root + "/")):
        return root
    return path


def _share_uploaded_folder(client, mapping: Mapping, result: BackupResult,
                           touched: set[str], log) -> None:
    """备份后给本次上传的文件夹建分享链接；失败只记日志，不算备份失败。"""
    if not (mapping.share and result.uploaded and touched):
        return
    if (mapping.provider or "quark") != "quark":
        _say(log, f"{mapping.provider_label()} 暂不支持自动创建分享链接，已跳过")
        return
    target = share_target_dir(mapping, touched)
    title = target.rsplit("/", 1)[-1] if target else "备份"
    passcode = share_passcode() if mapping.share_passcode else ""
    try:
        fid = client.ensure_dir(target) if target else "0"
        url, code = client.create_share(fid, title, expire=mapping.share_expire, passcode=passcode)
    except Exception as exc:  # noqa: BLE001 - 分享失败不影响备份结果
        message = f"创建分享链接失败（{title}）：{exc}"
        result.errors.append(message)
        _say(log, message)
        return
    result.share_dir = target
    result.share_url = url
    result.share_passcode = code
    _say(log, f"分享链接（{title or '根目录'}）：{url}" + (f"  提取码：{code}" if code else ""))


# ==================== 全部映射 ====================

def run_all(mappings: list[Mapping] | None = None, progress=None, log=None,
            stop_event=None, force: bool = False) -> list[BackupResult]:
    """按顺序跑全部启用的映射；鉴权失败时只报一次错，不重复请求。"""
    # 未决断点可能对应已产生云端副作用的任务，不能仅按年龄静默删除后重建。
    items = [m for m in (mappings if mappings is not None else load_mappings())
             if m.enabled and m.local_dir]
    results: list[BackupResult] = []
    if not items:
        _emit(progress, phase="done", processed_files=0, total_files=0,
              percent=100, speed=0.0)
        return results

    clients: dict = {}
    auth_error: str = ""
    total = len(items)
    # 一次扫描得到全批文件数，各映射复用相同清单，避免上传中总数跳动。
    planned = [list(iter_files(mapping)) for mapping in items]
    total_files = sum(len(files) for files in planned)
    processed_files = 0

    def fail_mapping(mapping, count, message):
        nonlocal processed_files
        failed = BackupResult(mapping_id=mapping.id, local_dir=mapping.local_dir,
                              remote_dir=mapping.remote_dir, scanned=count, failed=count,
                              started_at=_now(), finished_at=_now(), ok=False,
                              message=message, errors=[message])
        results.append(failed)
        processed_files += count
        _emit(progress, phase="mapping_failed", name=mapping.title(), message=message,
              processed_files=processed_files, total_files=total_files, speed=0.0)

    for index, mapping in enumerate(items):
        if stop_event is not None and stop_event.is_set():
            break
        _emit(progress, phase="mapping", index=index, total=total,
              name=mapping.title(), processed_files=processed_files,
              total_files=total_files, speed=0.0)
        if auth_error:
            fail_mapping(mapping, len(planned[index]), auth_error)
            continue
        try:
            provider = mapping.provider or "quark"
            if provider not in clients:
                clients[provider] = build_client(provider)
            client = clients[provider]
        except QuarkAuthError as exc:
            auth_error = str(exc)
            fail_mapping(mapping, len(planned[index]), auth_error)
            _say(log, auth_error)
            continue
        offset = processed_files

        def mapping_progress(payload):
            nonlocal processed_files
            payload = dict(payload)
            processed_files = offset + int(payload.get("processed_files") or 0)
            payload.update(processed_files=processed_files, total_files=total_files)
            _emit(progress, **payload)

        result = run_mapping(mapping, client=client, progress=mapping_progress, log=log,
                             stop_event=stop_event, force=force,
                             _planned_files=planned[index])
        results.append(result)
        _say(log, f"[{mapping.remote_dir}] {result.summary()}")
    _emit(progress, phase="done", processed_files=processed_files,
          total_files=total_files, speed=0.0,
          cancelled=stop_event is not None and stop_event.is_set())
    return results

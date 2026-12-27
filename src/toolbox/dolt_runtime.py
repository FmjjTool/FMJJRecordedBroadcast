"""完整 Dolt（MySQL 协议 / dolt sql-server）隔离运行时配置与服务端管理。

只在隔离环境启用：当 config/dolt_engine.json 存在且 enabled=true 时，
本项目通过 dolt-compat 兼容层访问 Dolt；否则所有 sqlite3 行为保持不变。
"""
from __future__ import annotations

import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

# 这些 SQLite 表有 rowid 查询，但主键不是 INTEGER 别名；迁移/动态创建时需加隐藏自增列。
HIDDEN_ROWID_TABLES = {
    "config/collected.db": {"videos"},
    "config/increment.db": {"acfun", "bilibili", "douyin", "kuaishou", "weibo", "xiaohongshu"},
    "config/quiz/quiz.db": {"shortcuts"},
}


def needs_hidden_rowid(rel: str, table: str) -> bool:
    rel = str(rel).replace("\\", "/").strip("/").lower()
    return str(table).lower() in HIDDEN_ROWID_TABLES.get(rel, set())


def module_root() -> Path:
    return Path(__file__).resolve().parents[2]


def config_path() -> Path:
    raw = os.environ.get("FMJJ_DOLT_CONFIG", "").strip()
    if raw:
        return Path(raw)
    return module_root() / "config" / "dolt_engine.json"


@dataclass(frozen=True)
class DatabaseEntry:
    rel: str
    db: str
    path: Path


@dataclass(frozen=True)
class DoltConfig:
    path: Path
    enabled: bool
    root: Path
    dolt_exe: Path
    data_dir: Path
    host: str
    port: int
    user: str
    password: str
    log_file: Path
    pid_file: Path
    entries: tuple[DatabaseEntry, ...]
    path_index: dict[str, DatabaseEntry]


# 进程树归属：主程序/顶级入口拉起并持有 dolt sql-server（Windows Job Object
# KILL_ON_JOB_CLOSE 兜底）；其子进程只消费不拉起。环境变量仅传给后代进程，
# 本进程的角色由导入时快照 _CHILD_AT_IMPORT 与运行态 _OWNED_SERVER 决定。
_CHILD_ENV = "FMJJ_DOLT_CHILD"
_CHILD_AT_IMPORT = os.environ.get(_CHILD_ENV) == "1"
_LOCK = threading.RLock()
_CACHE: tuple[tuple, DoltConfig | None] | None = None
_SERVER_PROCESS: subprocess.Popen | None = None
_SERVER_JOB = None
_OWNED_SERVER = False
_CONSUMER_ONLY = _CHILD_AT_IMPORT
_ATEXIT_REGISTERED = False


def _norm_key(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(path))))


def path_key(path: Path | str) -> str:
    return _norm_key(path)


def _parse_config(path: Path) -> DoltConfig | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Dolt 隔离配置无法读取：{path}：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Dolt 隔离配置格式无效")
    enabled = bool(data.get("enabled", False))
    root = Path(str(data.get("root") or module_root()))
    if not root.is_absolute():
        root = (path.parent.parent / root).resolve()
    entries: list[DatabaseEntry] = []
    index: dict[str, DatabaseEntry] = {}
    raw_entries = data.get("databases") or []
    if isinstance(raw_entries, dict):
        raw_entries = [{"rel": k, **v} for k, v in raw_entries.items()]
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("rel") or "").replace("\\", "/").strip("/")
        db = str(item.get("db") or "").strip()
        if not rel or not db:
            continue
        entry = DatabaseEntry(rel=rel, db=db, path=(root / rel).resolve())
        entries.append(entry)
        index[_norm_key(entry.path)] = entry
        # 兼容相对路径 / 未解析路径
        index[_norm_key(root / rel)] = entry
    dolt_exe = Path(str(data.get("dolt_exe") or ""))
    if not dolt_exe.is_absolute():
        dolt_exe = (root / dolt_exe).resolve()
    data_dir = Path(str(data.get("data_dir") or ""))
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()
    log_file = Path(str(data.get("log_file") or (data_dir.parent / "dolt_server.log")))
    if not log_file.is_absolute():
        log_file = (root / log_file).resolve()
    pid_file = Path(str(data.get("pid_file") or (data_dir.parent / "dolt_server.pid")))
    if not pid_file.is_absolute():
        pid_file = (root / pid_file).resolve()
    return DoltConfig(
        path=path,
        enabled=enabled,
        root=root,
        dolt_exe=dolt_exe,
        data_dir=data_dir,
        host=str(data.get("host") or "127.0.0.1"),
        port=int(data.get("port") or 14407),
        user=str(data.get("user") or "root"),
        password=str(data.get("password") or ""),
        log_file=log_file,
        pid_file=pid_file,
        entries=tuple(entries),
        path_index=index,
    )


def load_config(force: bool = False) -> DoltConfig | None:
    global _CACHE
    path = config_path()
    explicit = bool(os.environ.get("FMJJ_DOLT_CONFIG", "").strip())
    try:
        stat = path.stat()
        stamp = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        if explicit:
            raise RuntimeError(f"找不到 Dolt 配置文件：{path}")
        with _LOCK:
            # 运行中配置文件被移除时沿用已加载映射，避免回落原生 SQLite 写入占位文件。
            if _CACHE is not None and _CACHE[1] is not None and _CACHE[0][0] == str(path):
                return _CACHE[1]
        return None
    with _LOCK:
        if not force and _CACHE is not None and _CACHE[0] == stamp:
            return _CACHE[1]
        cfg = _parse_config(path)
        _CACHE = (stamp, cfg)
        return cfg


def enabled() -> bool:
    # 配置损坏/读取失败必须抛出，由启动入口拒绝运行，不能静默回退原生 SQLite。
    cfg = load_config()
    return bool(cfg and cfg.enabled and cfg.entries)


def get_entry_for_path(path) -> DatabaseEntry | None:
    cfg = load_config()
    if not cfg or not cfg.enabled:
        return None
    raw = os.fspath(path)
    if raw.startswith("file:"):
        try:
            parts = urlsplit(raw)
            raw_path = unquote(parts.path or "")
            if os.name == "nt" and raw_path.startswith("/") and len(raw_path) > 2 and raw_path[2] == ":":
                raw_path = raw_path[1:]
            if not raw_path:
                netloc = unquote(parts.netloc or "")
                if netloc and netloc != "localhost":
                    raw_path = netloc
            raw = raw_path
        except Exception:
            return None
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return None
    candidates = []
    p = Path(raw)
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(Path.cwd() / p)
        candidates.append(cfg.root / p)
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            resolved = candidate.absolute()
        entry = cfg.path_index.get(_norm_key(resolved))
        if entry is not None:
            return entry
        # 若给定路径本身是配置条目的相对路径但位于其他位置，按相对路径同名匹配，
        # 仍必须保证传入路径真实位于隔离 root 之下，防止误路由真实项目文件。
        try:
            rel = resolved.relative_to(cfg.root.resolve(strict=False)).as_posix()
        except Exception:
            rel = None
        if rel is not None:
            for item in cfg.entries:
                if item.rel == rel:
                    return item
    return None


def entry_by_rel(rel: str, cfg: DoltConfig | None = None) -> DatabaseEntry | None:
    cfg = cfg or load_config()
    if not cfg:
        return None
    rel = rel.replace("\\", "/").strip("/")
    for item in cfg.entries:
        if item.rel == rel:
            return item
    return None


def entry_by_db(db: str, cfg: DoltConfig | None = None) -> DatabaseEntry | None:
    cfg = cfg or load_config()
    if not cfg:
        return None
    for item in cfg.entries:
        if item.db == db:
            return item
    return None


def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _read_log_tail(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_bytes()[-limit:]
        return data.decode("utf-8", "replace")
    except Exception:
        return ""


def server_responding(cfg: DoltConfig) -> bool:
    if not _port_open(cfg.host, cfg.port):
        return False
    try:
        import pymysql

        conn = pymysql.connect(
            host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password,
            charset="utf8mb4", connect_timeout=2, read_timeout=3, write_timeout=3,
            autocommit=True,
        )
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def _owner_file(cfg: DoltConfig) -> Path:
    return cfg.pid_file.with_suffix(".owner.json")


def _pid_alive(pid: int) -> bool:
    """只读判断 PID 是否仍存活；不发送任何信号。"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                                    ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_owner(cfg: DoltConfig) -> tuple[int, str] | None:
    try:
        data = json.loads(_owner_file(cfg).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    image = data.get("image")
    if type(pid) is not int or pid <= 0:
        return None
    return pid, image if type(image) is str else ""


def _write_owner(cfg: DoltConfig) -> None:
    """写入本进程所有权标记；失败必须拒绝启动，避免其它实例把活服务误判为无主。"""
    path = _owner_file(cfg)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"pid": os.getpid(), "image": Path(sys.executable).name.lower()},
                             ensure_ascii=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"Dolt 服务所有权标记写入失败，已拒绝启动：{path}：{exc}") from exc


def _owner_alive(cfg: DoltConfig) -> bool:
    record = _read_owner(cfg)
    if record is None:
        return False
    pid, image = record
    if pid == os.getpid():
        return bool(_OWNED_SERVER)
    if not _pid_alive(pid):
        return False
    if image:
        name = _process_image_name(pid)
        if name and name != image:
            return False
    return True


def _mark_consumer() -> None:
    global _CONSUMER_ONLY
    _CONSUMER_ONLY = True
    if not _CHILD_AT_IMPORT:
        os.environ[_CHILD_ENV] = "1"


def _remove_markers(cfg: DoltConfig, expected_pid: int | None = None) -> None:
    try:
        if expected_pid is None:
            cfg.pid_file.unlink(missing_ok=True)
        else:
            raw = cfg.pid_file.read_text(encoding="utf-8").strip()
            if raw == str(expected_pid):
                cfg.pid_file.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        record = _read_owner(cfg)
        if record is not None and record[0] == os.getpid():
            _owner_file(cfg).unlink(missing_ok=True)
    except OSError:
        pass


def _clear_runtime_markers(cfg: DoltConfig) -> None:
    for path in (cfg.pid_file, _owner_file(cfg)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _wait_responding(cfg: DoltConfig, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if server_responding(cfg):
            return True
        time.sleep(0.15)
    return server_responding(cfg)


def _wait_port_closed(cfg: DoltConfig, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not _port_open(cfg.host, cfg.port):
            return True
        time.sleep(0.15)
    return not _port_open(cfg.host, cfg.port)


def _terminate_process(proc: subprocess.Popen, timeout: float = 8.0) -> bool:
    try:
        if proc.poll() is not None:
            return True
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                return False
            return True
    except Exception:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            return False
        return proc.poll() is not None


def _close_kill_job(job) -> None:
    if job is None:
        return
    try:
        from .process_tree import close_job
        close_job(job)
    except Exception:
        pass


def _server_command(cfg: DoltConfig) -> list[str]:
    return [
        str(cfg.dolt_exe), "sql-server",
        "--data-dir", str(cfg.data_dir),
        "-H", cfg.host,
        "-P", str(cfg.port),
        "--loglevel", "warning",
    ]


def _prepare_dirs(cfg: DoltConfig) -> None:
    if not cfg.dolt_exe.is_file():
        raise RuntimeError(f"找不到 Dolt 可执行文件：{cfg.dolt_exe}")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
    cfg.pid_file.parent.mkdir(parents=True, exist_ok=True)


def _spawn_owned(cfg: DoltConfig, timeout: float) -> DoltConfig:
    """拉起本进程独占的 dolt sql-server：Job Object 绑定 + 退出自动关闭。"""
    global _SERVER_PROCESS, _SERVER_JOB, _OWNED_SERVER, _ATEXIT_REGISTERED
    _prepare_dirs(cfg)
    from .process_tree import assign_job, create_kill_job
    old_proc, old_job = _SERVER_PROCESS, _SERVER_JOB
    _SERVER_PROCESS = None
    _SERVER_JOB = None
    _OWNED_SERVER = False
    if old_job is not None:
        _close_kill_job(old_job)
    if old_proc is not None and old_proc.poll() is None:
        _terminate_process(old_proc, timeout=3.0)
    job = create_kill_job()
    if not job:
        raise RuntimeError("无法建立 Dolt 服务进程树保护，已拒绝启动")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    log_handle = open(cfg.log_file, "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            _server_command(cfg), stdin=subprocess.DEVNULL, stdout=log_handle,
            stderr=log_handle, creationflags=creationflags, close_fds=True,
        )
    except Exception as exc:
        _close_kill_job(job)
        raise RuntimeError(f"Dolt 服务启动失败：{exc}") from exc
    finally:
        log_handle.close()
    assigned = False
    try:
        assigned = bool(assign_job(job, proc))
    except Exception:
        assigned = False
    if not assigned:
        _terminate_process(proc, timeout=5.0)
        _close_kill_job(job)
        raise RuntimeError("无法将 Dolt 服务纳入程序进程树，已拒绝启动")
    _SERVER_PROCESS = proc
    _SERVER_JOB = job
    _OWNED_SERVER = True
    if not _ATEXIT_REGISTERED:
        try:
            atexit.register(shutdown_owned)
            _ATEXIT_REGISTERED = True
        except Exception:
            pass
    try:
        cfg.pid_file.write_text(str(proc.pid), encoding="utf-8")
    except OSError:
        pass
    try:
        _write_owner(cfg)
    except Exception:
        _OWNED_SERVER = False
        _SERVER_PROCESS = None
        _SERVER_JOB = None
        _terminate_process(proc, timeout=5.0)
        _close_kill_job(job)
        _remove_markers(cfg, expected_pid=proc.pid)
        raise
    if not _CHILD_AT_IMPORT:
        os.environ[_CHILD_ENV] = "1"
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            if server_responding(cfg):
                # 极端并发下端口被其它服务顶替：不抢占，只释放自身所有权。
                _OWNED_SERVER = False
                _SERVER_PROCESS = None
                _SERVER_JOB = None
                _close_kill_job(job)
                _remove_markers(cfg, expected_pid=proc.pid)
                _mark_consumer()
                return cfg
            last_error = f"Dolt 服务进程提前退出（code={proc.returncode}）"
            break
        if _port_open(cfg.host, cfg.port):
            try:
                if server_responding(cfg):
                    return cfg
            except Exception as exc:
                last_error = str(exc)
        time.sleep(0.15)
    if proc.poll() is None:
        _terminate_process(proc, timeout=5.0)
        last_error = last_error or "等待端口超时，已终止未就绪的子进程"
    _OWNED_SERVER = False
    _SERVER_PROCESS = None
    _SERVER_JOB = None
    _close_kill_job(job)
    _remove_markers(cfg, expected_pid=proc.pid)
    raise RuntimeError(
        f"Dolt 服务启动失败：{last_error or '等待端口超时'}；日志：\n{_read_log_tail(cfg.log_file)}"
    )


def _spawn_persistent(cfg: DoltConfig, timeout: float) -> DoltConfig:
    """维护命令行 `dolt_db.py start` 的常驻手动模式：不绑定本进程 Job、退出不关闭。"""
    global _SERVER_PROCESS
    _prepare_dirs(cfg)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    log_handle = open(cfg.log_file, "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            _server_command(cfg), stdin=subprocess.DEVNULL, stdout=log_handle,
            stderr=log_handle, creationflags=creationflags, close_fds=True,
        )
    except Exception as exc:
        raise RuntimeError(f"Dolt 服务启动失败：{exc}") from exc
    finally:
        log_handle.close()
    _SERVER_PROCESS = proc
    try:
        cfg.pid_file.write_text(str(proc.pid), encoding="utf-8")
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            if server_responding(cfg):
                _SERVER_PROCESS = None
                return cfg
            last_error = f"Dolt 服务进程提前退出（code={proc.returncode}）"
            break
        if _port_open(cfg.host, cfg.port):
            try:
                if server_responding(cfg):
                    return cfg
            except Exception as exc:
                last_error = str(exc)
        time.sleep(0.15)
    if proc.poll() is None:
        _terminate_process(proc, timeout=5.0)
        _SERVER_PROCESS = None
        try:
            cfg.pid_file.unlink(missing_ok=True)
        except OSError:
            pass
        last_error = last_error or "等待端口超时，已终止未就绪的子进程"
    elif proc.poll() is not None:
        try:
            cfg.pid_file.unlink(missing_ok=True)
        except OSError:
            pass
        _SERVER_PROCESS = None
    raise RuntimeError(
        f"Dolt 服务启动失败：{last_error or '等待端口超时'}；日志：\n{_read_log_tail(cfg.log_file)}"
    )


def shutdown_owned(cfg: DoltConfig | None = None) -> bool:
    """停止本进程持有的 dolt sql-server，关闭 Job 句柄并清理运行标记（幂等）。"""
    global _SERVER_PROCESS, _SERVER_JOB, _OWNED_SERVER
    with _LOCK:
        if not _OWNED_SERVER:
            return False
        proc, job = _SERVER_PROCESS, _SERVER_JOB
        _OWNED_SERVER = False
        _SERVER_PROCESS = None
        _SERVER_JOB = None
        if cfg is None:
            try:
                cfg = load_config()
            except Exception:
                cfg = None
        stopped = True
        if proc is not None:
            stopped = _terminate_process(proc, timeout=8.0)
        _close_kill_job(job)
        if cfg is not None:
            _wait_port_closed(cfg, 5.0)
            _remove_markers(cfg, expected_pid=proc.pid if proc is not None else None)
        return stopped


def begin_owner_session(timeout: float = 40.0) -> DoltConfig | None:
    """主程序与顶级入口启动时调用：启用 Dolt 时立即拉起或复用服务。

    已有存活的其它实例持有服务时转为只读消费方（不持有、不关闭）；无主的
    遗留服务会被清理后由本进程重新拉起并纳入自身进程树。子进程只消费。
    """
    if not enabled():
        return None
    cfg = load_config()
    if cfg is None:
        return None
    if _CHILD_AT_IMPORT:
        _CONSUMER_ONLY = True
        return cfg
    with _LOCK:
        if _OWNED_SERVER:
            if _SERVER_PROCESS is not None and _SERVER_PROCESS.poll() is None and server_responding(cfg):
                return cfg
            return _spawn_owned(cfg, timeout)
        if server_responding(cfg):
            if _owner_alive(cfg):
                _mark_consumer()
                return cfg
            # 无主遗留服务：清理后重新拉起独占服务。
            stop_server(cfg)
            if not _wait_port_closed(cfg, 5.0):
                raise RuntimeError("Dolt 端口被未登记进程占用，无法建立独占服务")
        elif _owner_alive(cfg):
            if _wait_responding(cfg, min(timeout, 10.0)):
                _mark_consumer()
                return cfg
            raise RuntimeError("Dolt 服务由其它运行中的程序实例持有，当前未能就绪")
        if _port_open(cfg.host, cfg.port):
            stop_server(cfg, wait=3.0)
            if not _wait_port_closed(cfg, 3.0):
                raise RuntimeError("Dolt 端口被未登记进程占用，无法启动服务")
        return _spawn_owned(cfg, timeout)


def end_owner_session() -> bool:
    """顶级入口退出时调用：只关闭本进程拉起并持有的 Dolt 服务。"""
    return shutdown_owned()


def ensure_server(cfg: DoltConfig | None = None, timeout: float = 40.0,
                  *, persistent: bool = False) -> DoltConfig:
    cfg = cfg or load_config()
    if cfg is None:
        raise RuntimeError("未找到 Dolt 隔离配置 config/dolt_engine.json")
    if not cfg.enabled:
        raise RuntimeError("Dolt 隔离引擎未启用")
    if server_responding(cfg):
        return cfg
    with _LOCK:
        if server_responding(cfg):
            return cfg
        if _OWNED_SERVER:
            return _spawn_owned(cfg, timeout)
        if _CONSUMER_ONLY:
            if _owner_alive(cfg) and _wait_responding(cfg, min(timeout, 5.0)):
                return cfg
            raise RuntimeError("Dolt 服务未运行（该服务由主程序/入口进程持有，子进程不能自行拉起）")
        if _owner_alive(cfg):
            if _wait_responding(cfg, min(timeout, 10.0)):
                _mark_consumer()
                return cfg
            raise RuntimeError("Dolt 服务由其它运行中的程序实例持有，当前未能就绪")
        if _port_open(cfg.host, cfg.port):
            stop_server(cfg, wait=3.0)
            if not _wait_port_closed(cfg, 3.0):
                raise RuntimeError("Dolt 端口被未登记进程占用，无法启动服务")
        if persistent:
            return _spawn_persistent(cfg, timeout)
        return _spawn_owned(cfg, timeout)


def _process_image_name(pid: int) -> str:
    """只读核对 PID 对应进程映像名，供停止服务时防陈旧 PID 误杀。"""
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                return ""
            import csv
            import io
            for row in csv.reader(io.StringIO(result.stdout)):
                if len(row) >= 2 and row[1].strip() == str(pid):
                    return Path(row[0].strip()).name.lower()
            return ""
        comm = Path(f"/proc/{pid}/comm")
        if comm.is_file():
            return comm.read_text(encoding="utf-8", errors="replace").strip().lower()
    except Exception:
        return ""
    return ""


def stop_server(cfg: DoltConfig | None = None, wait: float = 8.0) -> bool:
    cfg = cfg or load_config()
    if cfg is None:
        return False
    pid = None
    try:
        raw = cfg.pid_file.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            pid = int(raw)
    except OSError:
        pid = None
    if pid is None or pid <= 0:
        return False
    image = _process_image_name(pid)
    if image not in {"dolt.exe", "dolt"}:
        # PID 已不存在或已被其它程序复用：不按陈旧 PID 结束进程。
        if not server_responding(cfg):
            _clear_runtime_markers(cfg)
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=15, check=False,
            )
        except Exception:
            return False
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not _port_open(cfg.host, cfg.port):
            _clear_runtime_markers(cfg)
            return True
        time.sleep(0.15)
    return False


def admin_connect(cfg: DoltConfig | None = None, *, db: str | None = None,
                  autocommit: bool = True, foreign_keys: int = 0,
                  version_commits: bool = True):
    """返回配置好会话参数的 PyMySQL 连接。"""
    cfg = ensure_server(cfg)
    import pymysql

    conn = pymysql.connect(
        host=cfg.host, port=cfg.port, user=cfg.user, password=cfg.password,
        database=db, charset="utf8mb4", autocommit=autocommit,
        connect_timeout=10, read_timeout=600, write_timeout=600,
    )
    try:
        init_session(conn, foreign_keys=foreign_keys, version_commits=version_commits)
    except Exception:
        conn.close()
        raise
    return conn


def init_session(conn, *, foreign_keys: int = 0, version_commits: bool = True) -> None:
    with conn.cursor() as cur:
        try:
            cur.execute("SET NAMES utf8mb4 COLLATE utf8mb4_0900_bin")
        except Exception:
            cur.execute("SET NAMES utf8mb4")
        cur.execute("SET SESSION sql_mode='PIPES_AS_CONCAT,NO_ENGINE_SUBSTITUTION'")
        cur.execute("SET time_zone='+00:00'")
        if version_commits:
            # 每次 SQL 事务提交自动生成一个 Dolt 版本提交，应用无需感知版本控制
            cur.execute("SET SESSION dolt_transaction_commit=1")
        cur.execute(f"SET FOREIGN_KEY_CHECKS={1 if foreign_keys else 0}")


def local_offset_seconds() -> int:
    """SQLite localtime 使用的系统本地时区偏移（当前时刻）。"""
    try:
        return int(-time.altzone if time.daylight and time.localtime().tm_isdst else -time.timezone)
    except Exception:
        return 28800


def status(cfg: DoltConfig | None = None) -> dict:
    cfg = cfg or load_config()
    if cfg is None:
        return {"configured": False}
    return {
        "configured": True,
        "enabled": cfg.enabled,
        "root": str(cfg.root),
        "dolt_exe": str(cfg.dolt_exe),
        "data_dir": str(cfg.data_dir),
        "host": cfg.host,
        "port": cfg.port,
        "pid_file": str(cfg.pid_file),
        "log_file": str(cfg.log_file),
        "running": _port_open(cfg.host, cfg.port),
        "databases": len(cfg.entries),
    }


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=2))
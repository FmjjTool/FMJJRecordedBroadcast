"""Owned proxy child: suspended creation, Job assignment, then primary resume.

Uses the shared Job API without changing existing launchers or their lifetime.
Only the native owner returned for this launch is eligible for failure cleanup.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

from toolbox import process_tree
from . import install, launch_environment, launch_guard, native_spawn, settings, snapshot


class ProcessError(RuntimeError):
    def __init__(self, message, *, cleanup_incomplete=False, proc=None):
        super().__init__(message)
        self.cleanup_incomplete = cleanup_incomplete
        self.proc = proc


def _resume(proc):
    native_spawn.resume(proc)
    return True


def stop(proc, job):
    protected = True
    if job is not None:
        try:
            protected = process_tree.terminate_job(job)
        except BaseException:
            # The Job value was consumed by this attempt even if its receipt
            # was lost. Still reap the exact root owner; never reuse the Job.
            protected = False
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
            if isinstance(proc, native_spawn.NativeProcess):
                native_spawn.close_exited(proc)
        except BaseException as exc:
            if not isinstance(exc, Exception):
                exc.cleanup_incomplete = True
                exc.proc = proc
                raise
            raise ProcessError("代理子任务未能停止，请检查本次操作状态",
                               cleanup_incomplete=True, proc=proc) from None
    if not protected:
        raise ProcessError("无法确认代理进程树已全部回收，请检查本次操作状态",
                           cleanup_incomplete=True, proc=proc)


def _spawn_owned(argv, *, cwd, env):
    """Private Job primitive; only start() supplies reviewed production inputs."""
    if (sys.platform != "win32" or not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv)
            or not Path(argv[0]).is_absolute() or not Path(cwd).is_absolute()
            or not isinstance(env, dict)):
        raise ProcessError("当前环境无法安全创建代理子任务，已停止操作")
    job = process_tree.create_kill_job()
    if job is None:
        raise ProcessError("无法建立代理子任务保护，已停止操作")
    proc = None
    try:
        proc = native_spawn.create_suspended(argv, cwd=cwd, env=env)
        native_spawn.require_mitigations(proc)
        if not process_tree.assign_job(job, proc) or not _resume(proc):
            raise ProcessError("无法绑定代理子任务保护，已停止操作")
        return proc, job
    except BaseException as exc:
        if proc is None:
            proc = getattr(exc, "proc", None)
        try:
            stop(proc, job)
        except ProcessError:
            raise ProcessError("代理子任务启动收尾状态无法确认，已停止操作",
                               cleanup_incomplete=True, proc=proc) from None
        if proc is None and getattr(exc, "cleanup_incomplete", False):
            # A previous unknown owner is retained by the native boundary;
            # closing this attempt's empty Job cannot resolve that state.
            raise ProcessError("代理原生资源状态未确认，已停止新的启动",
                               cleanup_incomplete=True) from None
        if not isinstance(exc, Exception):
            raise
        raise ProcessError("代理子任务未能安全启动，已停止操作") from None


def _launch_inputs(argv, cwd, env):
    if (type(argv) is not list or len(argv) != 5
            or not (env is None or type(env) is dict and not env)
            or any(type(arg) is not str or not arg or "\x00" in arg for arg in argv)):
        raise ProcessError("代理启动参数未通过安全校验，已停止操作")
    # Take owned snapshots before validation; caller mutation cannot change the
    # executable or flags between this check and CreateProcess. Environment
    # values are derived independently below; legacy empty env is accepted.
    argv = list(argv)
    target = launch_guard.local_path(argv[0])
    directory = launch_guard.local_path(os.fspath(cwd))
    data_dir = launch_guard.local_path(argv[2])
    runtime = launch_guard.local_path(argv[4])
    if (argv[1] != "-d" or argv[3] != "-f" or directory != settings.proxy_dir()
            or data_dir != directory
            or target != settings.bin_dir() / "mihomo.exe"):
        raise ProcessError("代理启动目标或配置路径不受控，已停止操作")
    try:
        snapshot.require(runtime)
    except snapshot.SnapshotError:
        raise ProcessError("代理运行快照未通过保护校验，已停止操作") from None
    environment = launch_environment.child_environment()
    return [str(target), "-d", str(directory), "-f", str(runtime)], str(directory), environment


def start(argv, *, cwd, env=None):
    """The only production launch boundary: pin, verify, create, bind, resume."""
    proc = job = None
    try:
        argv, cwd, env = _launch_inputs(argv, cwd, env)
        with launch_guard.locked_executable(argv[0]) as target:
            # Re-derive the image digest from the pinned publisher ZIP while
            # the exact image and every ancestor are held against replacement.
            if install.require_verified_core(target) != target:
                raise ProcessError("代理内核未通过完整性校验，已停止操作")
            snapshot.require(argv[4])
            proc, job = _spawn_owned(argv, cwd=cwd, env=env)
        return proc, job
    except BaseException as exc:
        if proc is not None or job is not None:
            stop(proc, job)
        if isinstance(exc, ProcessError) or not isinstance(exc, Exception):
            raise
        raise ProcessError("代理启动文件或保护未通过校验，已停止操作",
                           cleanup_incomplete=bool(getattr(exc, "cleanup_incomplete", False)),
                           proc=getattr(exc, "proc", None)) from None

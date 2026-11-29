"""Read-only compatibility table loading with stable source-file evidence.

The existing table parser remains the data owner. This adapter only applies the
proofreading readers' safety limits and records evidence; it never saves files.
"""
from __future__ import annotations

from datetime import date, datetime, time as datetime_time, timedelta
from hashlib import sha256
import io
import time
import zipfile

from toolbox.tcdoc import openapi
from . import readers


def _validation_value(value):
    if isinstance(value, (datetime, date, datetime_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, dict):
        return {key: _validation_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_validation_value(child) for child in value]
    return value


def load_table(path, *, cancel=None):
    """Return (headers, rows, evidence) only for a complete, unchanged local file."""
    started = time.monotonic()

    def check():
        if cancel is not None and cancel():
            raise InterruptedError("已取消兼容文件读取")
        if time.monotonic() - started > readers.MAX_READ_SECONDS:
            raise readers.ReaderError("兼容文件读取超时，请缩小文件后重试")

    check()
    path, _root = readers._safe_path(path)
    if path.suffix.lower() not in {".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".xltx", ".xltm", ".json"}:
        raise readers.ReaderError("兼容导入仅支持 CSV、TSV、Excel 或 JSON 表格")
    before = readers._stamp(path)
    raw = readers._read_bytes(path, check)
    if path.suffix.lower() in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            readers._zip_info(archive, check)
    headers, rows = openapi.load_table(str(path))
    check()
    if len(headers) > readers.MAX_COLUMNS or len(rows) > readers.MAX_ROWS:
        raise readers.ReaderError("兼容表格行列数超过安全上限，请拆分文件后重试")
    readers._tree(_validation_value(rows), check)
    if before != readers._stamp(path):
        raise readers.ReaderError("兼容文件正在变化，请保存完成后重新载入")
    evidence = {"path": str(path), "size": before[2], "mtime_ns": before[3],
                "sha256": sha256(raw).hexdigest()}
    return headers, rows, [evidence]

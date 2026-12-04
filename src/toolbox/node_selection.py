"""Select existing local Node software; execution remains in the signer owner."""
from __future__ import annotations

from pathlib import Path
import shutil

from .dependency_probe import _regular_file
from .subprocess_guard import ProcessError


def select_node_executable() -> str:
    """Use an absolute PATH selection, then the installed Playwright driver.

    PATH is an explicit local software trust choice. Neither path shape nor
    version detection authenticates its publisher or DLL dependency closure.
    Host-agent-private installation paths are never guessed here.
    """
    candidates = [shutil.which('node'), shutil.which('node.exe')]
    try:
        from .browser import _driver_paths
        driver = _driver_paths()
        if driver:
            candidates.append(driver[0])
    except Exception:
        pass
    for value in candidates:
        if value is None:
            continue
        path = _regular_file(value, limit=512 * 1024 * 1024)
        if path is not None and Path(path).name.casefold() == 'node.exe':
            return str(path)
    raise ProcessError('start')

"""Local-media argv policy shared by the approved media engines."""
from __future__ import annotations

import os
from pathlib import Path

from .subprocess_guard import ProcessError, run
from .media_runtime import media_process_environment
from .media_stream_process import pinned_media_executable


def _local_path(value, *, exists):
    if (not isinstance(value, str) or not value or '://' in value
            or any(ord(char) < 32 for char in value)):
        raise ProcessError('input')
    try:
        path = Path(value).resolve(strict=exists)
        if exists and not path.is_file():
            raise ValueError
        if not exists and not path.parent.is_dir():
            raise ValueError
        return str(path)
    except (OSError, ValueError):
        raise ProcessError('input') from None


def media_command(cmd, *, probe=False, stdin=False):
    """Normalize file operands and restrict input protocols, including playlists."""
    if not isinstance(cmd, (list, tuple)) or len(cmd) < 2:
        raise ProcessError('input')
    try:
        command = [os.fspath(item) for item in cmd]
    except TypeError:
        raise ProcessError('input') from None
    if any(not isinstance(item, str) or '\x00' in item for item in command):
        raise ProcessError('input')
    for index, item in enumerate(command):
        if item == '-protocol_whitelist' and (index + 1 >= len(command)
                                              or command[index + 1] != 'file,pipe,fd'):
            raise ProcessError('input')
    if probe:
        return [command[0], '-protocol_whitelist', 'file,pipe,fd',
                *command[1:-1], _local_path(command[-1], exists=True)]
    result = [command[0]]
    for index, item in enumerate(command[1:], 1):
        if item == '-i':
            if index + 1 >= len(command):
                raise ProcessError('input')
            result.extend(['-protocol_whitelist', 'file,pipe,fd', item])
        elif command[index - 1] == '-i':
            if item == '-' and stdin:
                result.append(item)
            elif (index >= 3 and command[index - 3:index - 1] == ['-f', 'lavfi']
                  and item == 'anullsrc=channel_layout=stereo:sample_rate=48000'):
                result.append(item)
            else:
                result.append(_local_path(item, exists=True))
        else:
            result.append(item)
    if command[-1] not in ('-', 'pipe:1'):
        result[-1] = _local_path(command[-1], exists=False)
    return result


def run_media(cmd, *, probe=False, timeout=3600, **kwargs):
    command = media_command(cmd, probe=probe, stdin=kwargs.get('input') is not None)
    if not probe and '-nostdin' not in command:
        command.insert(1, '-nostdin')
    kwargs['env'] = media_process_environment()
    # Pin before revalidation and retain ownership through process/tree cleanup.
    with pinned_media_executable(command[0], probe=probe) as executable:
        command[0] = executable
        return run(command, timeout=timeout, **kwargs)

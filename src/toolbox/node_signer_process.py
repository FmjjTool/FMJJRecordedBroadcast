"""Execute the bundled a_bogus pair with a selected local Node installation.

The two audited JavaScript files are fixed by digest and native read handles.
Their closure is the Node built-in fs/path modules and that same held pair; no
node_modules resolution or parent Node startup environment is used. Selecting
Node remains a local software trust decision, not publisher/DLL authentication.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import threading
import time

from .subprocess_guard import ProcessError, run
from .windows_executable import WindowsExecutablePin
from .windows_input_pin import WindowsInputPin
from .windows_process_environment import system_process_environment

_SCRIPT_DIGESTS = {
    'abogus_cli.js': 'a5c0c1769eaa173c4fb2686d3c71c2b98c1a23e9f0f6bdd05a107718492c8a94',
    'a_bogus.js': 'b5dfcfb9d893df3aa071f953d276003f7f8684b23bcd711cbe9b99586483fc75',
}
_VERSION = re.compile(rb'v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'
                      rb'(?:-[0-9A-Za-z.-]{1,48})?(?:\+[0-9A-Za-z.-]{1,48})?(?:\r?\n)?')
_SIGNATURE = re.compile(rb'([A-Za-z0-9+/_=-]{1,4096})(?:\r?\n)?')
_WRAPPER = (
    '"use strict";'
    'const fs=require("fs");'
    'const raw=fs.readFileSync(0);'
    'if(raw.length>131072||process.argv.length!==2)process.exit(2);'
    'let p;try{p=JSON.parse(raw.toString("utf8"));}catch(_){process.exit(2);}'
    'if(!p||Array.isArray(p)||Object.keys(p).sort().join(",")!=="query,user_agent"'
    '||typeof p.query!=="string"||typeof p.user_agent!=="string"'
    '||p.query.length<1||p.query.length>16384'
    '||p.user_agent.length<1||p.user_agent.length>1024'
    r'||/[\x00-\x1f\x7f]/.test(p.query+p.user_agent))process.exit(2);'
    'const cli=process.argv[1];'
    'process.argv[2]=p.query;process.argv[3]=p.user_agent;require(cli);'
)
_BLOCKED = threading.Event()
_RETAINED = []


def _payload(query, user_agent):
    for value, limit in ((query, 16384), (user_agent, 1024)):
        if (type(value) is not str or not 1 <= len(value) <= limit
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise ProcessError('input')
        try:
            if len(value.encode('utf-16-le')) // 2 > limit:
                raise ProcessError('input')
        except UnicodeEncodeError:
            raise ProcessError('input') from None
    return json.dumps({'query': query, 'user_agent': user_agent},
                      ensure_ascii=True, separators=(',', ':')).encode('ascii')


def _verify_script(pin, expected):
    try:
        path = Path(pin.path)
        if not 0 < path.stat().st_size <= 128 * 1024:
            raise ProcessError('start')
        with path.open('rb') as stream:
            data = stream.read(128 * 1024 + 1)
        if (not 0 < len(data) <= 128 * 1024
                or hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest() != expected):
            raise ProcessError('start')
    except ProcessError:
        raise
    except Exception:
        raise ProcessError('start') from None


def _retain(pins):
    _BLOCKED.set()
    _RETAINED.append(tuple(pins))


@contextmanager
def _signing_pins(node):
    if _BLOCKED.is_set():
        raise ProcessError('cleanup')
    pins, retain = [], False
    try:
        executable = WindowsExecutablePin(node)
        pins.append(executable)
        directory = Path(__file__).parent
        for name, expected in _SCRIPT_DIGESTS.items():
            pin = WindowsInputPin(directory / name)
            pins.append(pin)
            _verify_script(pin, expected)
        yield executable.executable, pins[1].path
    except ProcessError as error:
        retain = error.reason == 'cleanup'
        raise
    except BaseException:
        # An unexpected execution failure cannot establish that the child tree
        # stopped. Keep the source identities rather than guessing cleanup.
        retain = True
        raise ProcessError('cleanup') from None
    finally:
        if retain:
            _retain(pins)
        else:
            for pin in reversed(pins):
                try:
                    closed = pin.close()
                except BaseException:
                    closed = False
                if not closed:
                    _retain(pins)
                    raise ProcessError('cleanup') from None


def _output(result):
    if (result.returncode != 0 or type(result.stdout) is not bytes
            or type(result.stderr) is not bytes or result.stderr):
        raise ProcessError('exit')
    return result.stdout


def sign_douyin_query(node, query, user_agent):
    """Return one signature or raise a fixed, data-free ProcessError.

    The caller selects an installed local node.exe. Only the bundled two-file
    signer can run here. Both probes share a 15-second child execution budget;
    signing input travels in a bounded JSON stdin document, never argv/env.
    """
    payload = _payload(query, user_agent)
    if _BLOCKED.is_set():
        raise ProcessError('cleanup')
    try:
        if Path(node).name.casefold() != 'node.exe':
            raise ProcessError('input')
    except (TypeError, ValueError):
        raise ProcessError('input') from None
    try:
        environment = system_process_environment()
    except Exception:
        raise ProcessError('start') from None
    deadline = time.monotonic() + 15
    with _signing_pins(node) as (executable, cli):
        version = run([executable, '--version'], cwd=str(Path(executable).parent),
            env=environment, timeout=3, max_output_bytes=4096, check=True)
        if _VERSION.fullmatch(_output(version)) is None:
            raise ProcessError('output')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProcessError('timeout')
        result = run([executable, '-e', _WRAPPER, '--', cli],
            cwd=str(Path(executable).parent), env=environment, input=payload,
            timeout=min(15, remaining), max_output_bytes=64 * 1024, check=True)
        match = _SIGNATURE.fullmatch(_output(result))
        if match is None:
            raise ProcessError('output')
        return match.group(1).decode('ascii')

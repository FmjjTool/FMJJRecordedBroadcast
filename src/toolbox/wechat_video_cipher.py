"""L5 pure ISAAC64 keystream for the video header's XOR transform.

The media seed occupies the first of 256 seed words.  Results are consumed
from word 255 to word 0, with each word serialized in big-endian byte order.
This module performs no I/O and keeps no seed or keystream in shared state.
"""
from __future__ import annotations

_MASK = (1 << 64) - 1
_GOLDEN = 0x9E3779B97F4A7C13
_HEADER_LIMIT = 131072


def _mix(values):
    a, b, c, d, e, f, g, h = values
    a = (a - e) & _MASK
    f ^= h >> 9
    h = (h + a) & _MASK
    b = (b - f) & _MASK
    g ^= (a << 9) & _MASK
    a = (a + b) & _MASK
    c = (c - g) & _MASK
    h ^= b >> 23
    b = (b + c) & _MASK
    d = (d - h) & _MASK
    a ^= (c << 15) & _MASK
    c = (c + d) & _MASK
    e = (e - a) & _MASK
    b ^= d >> 14
    d = (d + e) & _MASK
    f = (f - b) & _MASK
    c ^= (e << 20) & _MASK
    e = (e + f) & _MASK
    g = (g - c) & _MASK
    d ^= f >> 17
    f = (f + g) & _MASK
    h = (h - d) & _MASK
    e ^= (g << 14) & _MASK
    g = (g + h) & _MASK
    return a, b, c, d, e, f, g, h


def _generate_block(memory, a, b, c):
    c = (c + 1) & _MASK
    b = (b + c) & _MASK
    result = []
    for index in range(256):
        value = memory[index]
        shift = index & 3
        if shift == 0:
            a = ~(a ^ (a << 21)) & _MASK
        elif shift == 1:
            a ^= a >> 5
        elif shift == 2:
            a ^= (a << 12) & _MASK
        else:
            a ^= a >> 33
        a = (a + memory[(index + 128) & 255]) & _MASK
        mixed = (memory[(value >> 3) & 255] + a + b) & _MASK
        memory[index] = mixed
        b = (memory[(mixed >> 11) & 255] + value) & _MASK
        result.append(b)
    return result, a, b, c


def generate_keystream(seed: int, length: int = _HEADER_LIMIT) -> bytes:
    """Return a prefix of the 128 KiB media header mask.

    ``seed`` must fit in an unsigned 64-bit integer.  The length is bounded
    to the encrypted header region; bytes after that region need no mask.
    Each call starts a fresh generator, so shorter requests are exact
    prefixes of the default result.
    """
    if type(seed) is not int or not 0 <= seed <= _MASK:
        raise ValueError('seed must be an unsigned 64-bit integer')
    if type(length) is not int or not 0 <= length <= _HEADER_LIMIT:
        raise ValueError('length must be between 0 and 131072 bytes')
    if not length:
        return b''

    results = [seed] + [0] * 255
    memory = [0] * 256
    values = (_GOLDEN,) * 8
    for _ in range(4):
        values = _mix(values)
    # The second pass incorporates the entire seed into all state words.
    for source in (results, memory):
        for offset in range(0, 256, 8):
            values = _mix(tuple((value + source[offset + index]) & _MASK
                                for index, value in enumerate(values)))
            memory[offset:offset + 8] = values

    output = bytearray()
    a = b = c = 0
    while len(output) < length:
        results, a, b, c = _generate_block(memory, a, b, c)
        output.extend(b''.join(value.to_bytes(8, 'big') for value in reversed(results)))
    return bytes(output[:length])

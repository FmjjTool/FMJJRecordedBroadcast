"""抖音 a_bogus 与 x-secsdk-web-signature 纯 Python 实现。

移植自参考项目的 douyin-downloader-rust 签名算法，消除 Node 运行时依赖。
仅做纯计算，不访问网络、不读取凭据；签名输入与输出不得写入日志。
"""
from __future__ import annotations

import hashlib
import struct
import time
import urllib.parse

_IV = [0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
       0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E]
_TJ = [0x79CC4519] * 16 + [0x7A879D8A] * 48
_S4 = b"Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe="
_S3 = b"ckdp1h4ZKsUB80/Mfvw36XIgR25+WQAlEi7NLboqYTOPuzmFjJnryx9HVGDaStCe"
_WINDOW_ENV_STR = "1536|747|1536|834|0|30|0|0|1536|834|1536|864|1525|747|24|24|Win32"
WEBSIGN_CONST = "A96D855A08C0A9707F8BEF0D9A527E4E"
_ENCODE_SAFE = "!*'()"
_SIG_KEY = "x-secsdk-web-signature"
_TS_KEY = "timestamp"


def _rotate_left(value: int, count: int) -> int:
    count %= 32
    return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF


def _ff(x: int, y: int, z: int, j: int) -> int:
    return x ^ y ^ z if j < 16 else (x & y) | (x & z) | (y & z)


def _gg(x: int, y: int, z: int, j: int) -> int:
    return x ^ y ^ z if j < 16 else (x & y) | ((~x & 0xFFFFFFFF) & z)


def _p0(x: int) -> int:
    return x ^ _rotate_left(x, 9) ^ _rotate_left(x, 17)


def _p1(x: int) -> int:
    return x ^ _rotate_left(x, 15) ^ _rotate_left(x, 23)


def _sm3_compress(state: list[int], block: bytes) -> None:
    w = [0] * 68
    w_prime = [0] * 64
    for i in range(16):
        w[i] = struct.unpack(">I", block[i * 4:(i + 1) * 4])[0]
    for i in range(16, 68):
        w[i] = (_p1(w[i - 16] ^ w[i - 9] ^ _rotate_left(w[i - 3], 15))
                ^ _rotate_left(w[i - 13], 7) ^ w[i - 6]) & 0xFFFFFFFF
    for i in range(64):
        w_prime[i] = w[i] ^ w[i + 4]
    a = list(state)
    for i in range(64):
        ss1 = _rotate_left(
            (_rotate_left(a[0], 12) + a[4] + _rotate_left(_TJ[i], i)) & 0xFFFFFFFF, 7)
        ss2 = ss1 ^ _rotate_left(a[0], 12)
        tt1 = (_ff(a[0], a[1], a[2], i) + a[3] + ss2 + w_prime[i]) & 0xFFFFFFFF
        tt2 = (_gg(a[4], a[5], a[6], i) + a[7] + ss1 + w[i]) & 0xFFFFFFFF
        a[3], a[2], a[1], a[0] = a[2], _rotate_left(a[1], 9), a[0], tt1
        a[7], a[6], a[5], a[4] = a[6], _rotate_left(a[5], 19), a[4], _p0(tt2)
    for i in range(8):
        state[i] = (state[i] ^ a[i]) & 0xFFFFFFFF


def sm3_hash(data: bytes) -> bytes:
    state = list(_IV)
    buf = bytearray(data)
    total_len = len(data)
    buf.append(0x80)
    while len(buf) % 64 != 56:
        buf.append(0)
    buf.extend(struct.pack(">Q", total_len * 8))
    for offset in range(0, len(buf), 64):
        _sm3_compress(state, bytes(buf[offset:offset + 64]))
    return b"".join(struct.pack(">I", word) for word in state)


def rc4_encrypt(plaintext: bytes, key: bytes) -> bytes:
    box = list(range(256))
    j = 0
    for i in range(256):
        j = (j + box[i] + key[i % len(key)]) & 0xFF
        box[i], box[j] = box[j], box[i]
    i = j = 0
    output = bytearray()
    for byte in plaintext:
        i = (i + 1) & 0xFF
        j = (j + box[i]) & 0xFF
        box[i], box[j] = box[j], box[i]
        output.append(box[(box[i] + box[j]) & 0xFF] ^ byte)
    return bytes(output)


def _custom_base64_encode(data: bytes, table: bytes = _S4) -> str:
    result: list[str] = []
    pad = len(data) % 3
    data_len = len(data) - pad
    for i in range(0, data_len, 3):
        number = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2]
        result.extend(chr(table[(number >> shift) & 0x3F])
                      for shift in (18, 12, 6, 0))
    if pad == 1:
        number = data[data_len] << 16
        result.extend((chr(table[(number >> 18) & 0x3F]),
                       chr(table[(number >> 12) & 0x3F]), "=", "="))
    elif pad == 2:
        number = (data[data_len] << 16) | (data[data_len + 1] << 8)
        result.extend((chr(table[(number >> 18) & 0x3F]),
                       chr(table[(number >> 12) & 0x3F]),
                       chr(table[(number >> 6) & 0x3F]), "="))
    return "".join(result)


def _mix_random_byte(value: int, value_mask: int, salt: int, salt_mask: int) -> int:
    return ((value & value_mask) | (salt & salt_mask)) & 0xFF


def _generate_random_bytes() -> bytes:
    now = time.time_ns()
    r1 = ((now & 0xFFFFFFFF) * 10000) % 10000
    r2 = (((now >> 32) & 0xFFFFFFFF) * 10000) % 10000
    r3 = (((now >> 16) & 0xFFFFFFFF) * 10000) % 10000
    return bytes((
        _mix_random_byte(r1, 0xAA, 3, 0x55), _mix_random_byte(r1, 0x55, 3, 0xAA),
        _mix_random_byte(r1 >> 8, 0xAA, 45, 0x55), _mix_random_byte(r1 >> 8, 0x55, 45, 0xAA),
        _mix_random_byte(r2, 0xAA, 1, 0x55), _mix_random_byte(r2, 0x55, 1, 0xAA),
        _mix_random_byte(r2 >> 8, 0xAA, 0, 0x55), _mix_random_byte(r2 >> 8, 0x55, 0, 0xAA),
        _mix_random_byte(r3, 0xAA, 1, 0x55), _mix_random_byte(r3, 0x55, 1, 0xAA),
        _mix_random_byte(r3 >> 8, 0xAA, 5, 0x55), _mix_random_byte(r3 >> 8, 0x55, 5, 0xAA),
    ))


def _generate_rc4_bb(params: str, user_agent: str, args: tuple[int, int, int]) -> bytes:
    start_time = int(time.time() * 1000)
    params_hash2 = sm3_hash(sm3_hash(params.encode()))
    cus_hash2 = sm3_hash(sm3_hash(b"cus"))
    ua_key = bytes((0, 1, args[2] & 0xFF))
    ua_encoded = _custom_base64_encode(rc4_encrypt(user_agent.encode(), ua_key), _S3)
    ua_hash = sm3_hash(ua_encoded.encode())
    end_time = int(time.time() * 1000)
    b = bytearray(73)
    b[8] = 3
    for offset, value in ((44, end_time), (20, start_time), (26, args[0]), (34, args[2])):
        b[offset] = (value >> 24) & 0xFF
        b[offset + 1] = (value >> 16) & 0xFF
        b[offset + 2] = (value >> 8) & 0xFF
        b[offset + 3] = value & 0xFF
    b[38], b[39] = params_hash2[21], params_hash2[22]
    b[40], b[41] = cus_hash2[21], cus_hash2[22]
    b[42], b[43] = ua_hash[23], ua_hash[24]
    b[18] = 44
    b[51] = (6241 >> 8) & 0xFF
    b[56] = b[57] = 6383 & 0xFF
    b[58] = (6383 >> 8) & 0xFF
    window_env = _WINDOW_ENV_STR.encode()
    b[64] = b[65] = len(window_env) & 0xFF
    b[72] = (b[18] ^ b[20] ^ b[26] ^ b[30] ^ b[38] ^ b[40] ^ b[42]
             ^ b[21] ^ b[27] ^ b[31] ^ b[35] ^ b[39] ^ b[41] ^ b[43]
             ^ b[22] ^ b[28] ^ b[32] ^ b[36] ^ b[23] ^ b[29] ^ b[33] ^ b[37]
             ^ b[44] ^ b[45] ^ b[46] ^ b[47] ^ b[48] ^ b[49] ^ b[50]
             ^ b[24] ^ b[25] ^ b[52] ^ b[53] ^ b[54] ^ b[55]
             ^ b[57] ^ b[58] ^ b[59] ^ b[60] ^ b[65] ^ b[66] ^ b[70] ^ b[71])
    bb = bytearray()
    bb.append(b[18])
    bb.append(b[20])
    bb.extend(b[52:55])
    bb.extend(b[26:59])
    bb.extend(b[38:44])
    bb.extend(b[21:23])
    bb.extend(b[27:38])
    bb.extend(b[44:61])
    bb.extend(b[24:26])
    bb.extend(b[65:67])
    bb.extend(b[70:72])
    bb.extend(window_env)
    bb.append(b[72])
    return rc4_encrypt(bytes(bb), bytes((121,)))


def sign(params: str, user_agent: str, args: tuple[int, int, int] = (0, 1, 14)) -> str:
    return _custom_base64_encode(_generate_random_bytes() + _generate_rc4_bb(
        params, user_agent, args)) + "="


def sign_detail(params: str, user_agent: str) -> str:
    return sign(params, user_agent, (0, 1, 14))


def sign_reply(params: str, user_agent: str) -> str:
    return sign(params, user_agent, (0, 1, 8))


def _encode_component(value) -> str:
    return urllib.parse.quote(str(value), safe=_ENCODE_SAFE, encoding="utf-8")


def canonical_query(query: str) -> str:
    parts = []
    for pair in query.split("&"):
        if not pair:
            continue
        key, value = pair.split("=", 1) if "=" in pair else (pair, "")
        key = urllib.parse.unquote_plus(key, encoding="utf-8", errors="replace")
        value = urllib.parse.unquote_plus(value, encoding="utf-8", errors="replace")
        parts.append("%s=%s" % (key, _encode_component(value)))
    return "&".join(parts)


def sign_secsdk(url: str, ts: int | None = None, uifid: str | None = None):
    """返回 (timestamp, signature, signed_query)。纯计算，不读取 Cookie。"""
    if ts is None:
        ts = int(time.time())
    ts = int(ts)
    _, _, raw_query = url.partition("?")
    kept = [pair for pair in raw_query.split("&") if pair
            and pair.split("=", 1)[0] not in (_TS_KEY, _SIG_KEY)]
    canon = canonical_query("&".join(kept))
    names = [pair.split("=", 1)[0] for pair in canon.split("&") if pair]
    if "uifid" not in names and uifid:
        canon = ("%s&uifid=%s" % (canon, _encode_component(uifid))
                 if canon else "uifid=%s" % _encode_component(uifid))
    signed_query = ("%s&%s=%d" % (canon, _TS_KEY, ts)) if canon else "%s=%d" % (_TS_KEY, ts)
    uifid_value = ""
    for pair in signed_query.split("&"):
        if pair.startswith("uifid="):
            uifid_value = urllib.parse.unquote_plus(pair[6:], encoding="utf-8", errors="replace")
            break
    if not uifid_value and uifid:
        uifid_value = uifid
    plain = "%s_%d_%s_%s" % (uifid_value, ts, WEBSIGN_CONST, signed_query)
    return ts, hashlib.md5(plain.encode("utf-8")).hexdigest(), signed_query


def sign_secsdk_url(url: str, ts: int | None = None, uifid: str | None = None) -> str:
    base, _, _ = url.partition("?")
    _, signature, signed_query = sign_secsdk(url, ts=ts, uifid=uifid)
    return "%s?%s&%s=%s" % (base, signed_query, _SIG_KEY, signature)
# -*- coding: utf-8 -*-
"""115 网盘 Web API 客户端（Cookie 直连，纯 Python）。

与另外三个网盘后端共用同一组引擎接口：
`list_entries` / `list_index` / `ensure_dir` / `delete_files` / `digest` /
`upload_file` / `download_links` / `download_headers` / `session`。

能力矩阵（2026-11 核对，上传协议对齐 115 官方客户端 27.0.5.7）：

| 能力 | 状态 | 接口 |
| --- | --- | --- |
| 登录态 / 昵称 | 支持 | `GET my.115.com/?ct=ajax&ac=nav` |
| 浏览目录（分页） | 支持 | `GET webapi.115.com/files` |
| 新建目录 | 支持 | `POST webapi.115.com/files/add` |
| 下载直链 | 支持 | `GET webapi.115.com/files/download?pickcode=` |
| 上传（秒传 + OSS 直传） | 支持 | `proapi.115.com/app/uploadinfo` → `uplb.115.com/4.0/initupload.php`（EC115 加密）→ 阿里云 OSS `PUT` |
| 删除到回收站 | 支持 | `POST webapi.115.com/rb/delete`（`fid[i]` + `pid[i]` 成对） |
| 生成分享 | 未接入 | 115 分享另有一套签名，暂不做 |

上传协议要点（来自 115 官方客户端行为，2026-11 复核）：

- `POST proapi.115.com/app/uploadinfo` → `user_id` + `userkey`（签名用）；
- 初始调度 `POST uplb.115.com/4.0/initupload.php?k_ec=<token>`，请求体是
  **EC115 加密后的表单**（P-224 ECDH + AES-CBC），响应体同样加密后回；
- 表单含 `fileid`（整文件 SHA1 大写）、`target=U_1_<目录cid>`、`sig`、`token`、
  `t`（毫秒时间戳）、`topupload=true`；需要二次校验时带 `sign_key` + `sign_val`；
- `status=2` 是秒传成功；否则拿 `bucket / object / callback` 走阿里云 OSS
  `PUT`（回调里完成入库），令牌来自 `GET uplb.115.com/3.0/gettoken.php`。

已知限制：

- 下载直链与请求 UA 绑定，下载时必须用申请时同一个 UA；
- 115 的下载 CDN（`cdnfhnfile.115.com`）可能要求 Cookie；受控传输不向 CDN
  发送账号或响应下发的 Cookie，因此这类路径明确阻断，不回显 CDN 原文；
- 请求头不发 `Origin`（CDN 会按跨域请求 403）；
- 上传走单次 OSS `PUT`，单文件上限 5 GB；更大的文件会明确报错（未做 OSS 分片）；
- 删除要 `fid + pid` 成对提交，pid 取自列目录时的缓存（没列过的 fid 退回根目录，
  115 会拒绝，返回 False 而不是静默成功）；
- 非会员限速是服务端策略，本客户端不做任何绕过。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import stat
import time
import zlib
from contextlib import contextmanager
from datetime import datetime
from email.utils import formatdate
from pathlib import Path
from urllib.parse import quote, urlencode

import requests
from toolbox.netdisk_http import (NetdiskSession, PageGuard, bind_resume, upload_guard,
                                 validate_upload_source,
                                 load_json_object, validate_remote_dir as checked_remote_dir)
from toolbox.netdisk_progress import UploadProgress

API_BASE = "https://webapi.115.com"
NAV_URL = "https://my.115.com/?ct=ajax&ac=nav"
UPLOAD_INFO_URL = "https://proapi.115.com/app/uploadinfo"
UPLOAD_INIT_URL = "https://uplb.115.com/4.0/initupload.php"
OSS_TOKEN_URL = "https://uplb.115.com/3.0/gettoken.php"
APP_VERSION_URL = "https://appversion.115.com/1/web/1.0/api/chrome"
OSS_ENDPOINT = "cn-shenzhen.oss.aliyuncs.com"
OSS_USER_AGENT = "aliyun-sdk-android/2.9.1"
UPLOAD_APP_VERSION = "37.3.3"  # 兜底值；实际优先用 115 版本接口返回的当前客户端版本
# 115 客户端里写死的两个盐
_UPLOAD_MD5_SALT = "Qclm8MGWUv59TnrR0XPg"
_EC_CRC_SALT = b"^j>WD3Kr?J2gLFjD4W2y@"
# EC115 的远端公钥（P-224，X||Y 各 28 字节）
_EC_REMOTE_KEY = bytes([
    0x57, 0xA2, 0x92, 0x57, 0xCD, 0x23, 0x20, 0xE5,
    0xD6, 0xD1, 0x43, 0x32, 0x2F, 0xA4, 0xBB, 0x8A,
    0x3C, 0xF9, 0xD3, 0xCC, 0x62, 0x3E, 0xF5, 0xED,
    0xAC, 0x62, 0xB7, 0x67, 0x8A, 0x89, 0xC9, 0x1A,
    0x83, 0xBA, 0x80, 0x0D, 0x61, 0x29, 0xF5, 0x22,
    0xD0, 0x34, 0xC8, 0x95, 0xDD, 0x24, 0x65, 0x24,
    0x3A, 0xDD, 0xC2, 0x50, 0x95, 0x3B, 0xEE, 0xBA,
])

REFERER = "https://115.com/"
ROOT_ID = "0"
PAGE_SIZE = 1150
TIMEOUT = 60
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# 注意：不要给 UA 拼 "115Browser/..." 去伪装客户端。实测这样取链会被判
# 「文件大小超出限制，请使用115电脑端下载」，下载 CDN 也会回
# "ua not match cookie"，把本来可用的 Chrome UA 组合毁掉。

_AUTH_HINTS = ("登录", "登入", "授权", "认证", "token", "sign")


class Drive115Error(RuntimeError):
    """接口返回 state=false，或网络 / 鉴权失败。"""
    retryable = False

    def __init__(self, code, message: str = "", path: str = ""):
        self.code = code
        self.message = message or "未知错误"
        self.path = path
        super().__init__(f"[{code}] {self.message}")

    @property
    def is_auth(self) -> bool:
        text = str(self.message).lower()
        return any(hint in text for hint in _AUTH_HINTS)


def _source_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def _open_upload_source(path, check=None):
    """路径与实际句柄分别前后复核；Windows 的两种 ctime 不跨 API 比较。"""
    if check is not None:
        check()
    path, before = validate_upload_source(path)
    if before.st_size > 5 * 1024 ** 3:
        raise Drive115Error(-1, '115 单文件直传上限 5 GB')
    with open(path, 'rb') as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or _source_identity(opened) != _source_identity(before):
            raise Drive115Error(-1, '上传源文件身份发生变化，已停止')
        yield handle, before
        if check is not None:
            check()
        after_handle = os.fstat(handle.fileno())
        _, after = validate_upload_source(path)
        if (_source_identity(after_handle) != _source_identity(opened)
                or after_handle.st_ctime_ns != opened.st_ctime_ns
                or _source_identity(after) != _source_identity(before)
                or after.st_ctime_ns != before.st_ctime_ns):
            raise Drive115Error(-1, '上传读取期间源文件发生变化，已停止')
        if check is not None:
            check()


def file_hashes(path, check=None) -> tuple[str, str]:
    """每次实际读取并复核长度、身份；返回小写 MD5 / SHA1。"""
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    with _open_upload_source(path, check) as (handle, info):
        total = 0
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            if check is not None:
                check()
            total += len(chunk)
            if total > info.st_size:
                raise Drive115Error(-1, '上传源文件长度发生变化，已停止')
            md5.update(chunk)
            sha1.update(chunk)
        if total != info.st_size:
            raise Drive115Error(-1, '上传源文件读取不完整，已停止')
    return md5.hexdigest(), sha1.hexdigest()


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bounded_text(value, maximum: int = 4096, *, empty: bool = False) -> bool:
    return (isinstance(value, str) and (bool(value) or empty)
            and len(value) <= maximum
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def _positive_id(value) -> str:
    if type(value) is int and 0 < value < 10 ** 20:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,19}', value):
        return value
    raise Drive115Error(-1, '账户标识结构异常')


def _credential_data(payload, path: str) -> dict:
    """115 票据接口允许直接对象或 data 对象，失败标记不能被有效字段掩盖。"""
    if (not isinstance(payload, dict)
            or ('state' in payload and payload['state'] is not True)
            or ('success' in payload and payload['success'] is not True)
            or ('errno' in payload and not (
                (type(payload['errno']) is int and payload['errno'] == 0)
                or payload['errno'] == '0'))):
        raise Drive115Error(-1, '平台拒绝凭证请求或响应结构异常', path)
    data = payload.get('data', payload)
    if not isinstance(data, dict):
        raise Drive115Error(-1, '凭证响应结构异常', path)
    return data


def _list_integer(value, *, minimum: int = 0, maximum: int = 2 ** 63 - 1) -> int:
    """列表数字只接受原生整数或规范十进制，不能把错误字段变成零。"""
    if type(value) is int:
        parsed = value
    elif (isinstance(value, str) and 0 < len(value) <= 20
          and value.isascii() and value.isdecimal()
          and (value == '0' or not value.startswith('0'))):
        parsed = int(value)
    else:
        raise Drive115Error(-1, '目录响应数字字段结构异常', '/files')
    if not minimum <= parsed <= maximum:
        raise Drive115Error(-1, '目录响应数字字段超出范围', '/files')
    return parsed


def _list_id(value, *, root: bool = False, aliases: bool = False) -> str:
    if aliases and isinstance(value, str) and value in ('', '/'):
        return ROOT_ID
    return str(_list_integer(value, minimum=0 if root else 1, maximum=10 ** 20 - 1))


def _list_text(value, maximum: int, *, empty: bool = False) -> str:
    if (not isinstance(value, str) or (not value and not empty)
            or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise Drive115Error(-1, '目录响应文本字段结构异常', '/files')
    return value


def _list_date(value):
    if value is None or (value == '' and isinstance(value, str)):
        return value
    if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
        _list_integer(value, maximum=253402300799999)
        return value
    text = _list_text(value, 128)
    # fromisoformat 会归一越界时区并接受任意单字符分隔，先限定协议格式。
    if not re.fullmatch(
            r'\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}'
            r'(?::\d{2}(?:\.\d{1,9})?)?'
            r'(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)?)?', text, re.ASCII):
        raise Drive115Error(-1, '目录响应日期字段结构异常', '/files')
    try:
        # 115 的 t 为日期时间文本；u 也可能返回整数或十进制时间戳。
        datetime.fromisoformat(text)
    except ValueError:
        raise Drive115Error(-1, '目录响应日期字段结构异常', '/files') from None
    return value


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _upload_sig(user_id: str, file_id: str, target: str, userkey: str) -> str:
    """115 上传 `sig`：内层 SHA1 取小写 hex，最终结果转大写（大小写错了会被判 sig invalid）。"""
    inner = hashlib.sha1(f"{user_id}{file_id}{target}0".encode()).hexdigest()
    return hashlib.sha1(f"{userkey}{inner}000000".encode()).hexdigest().upper()


def _upload_token(user_id: str, file_id: str, file_size, sign_key: str,
                  sign_val: str, stamp: int, app_ver: str) -> str:
    """115 上传 `token`（全部小写 hex）。"""
    user_md5 = _md5_hex(user_id.encode())
    raw = (f"{_UPLOAD_MD5_SALT}{file_id}{file_size}{sign_key}{sign_val}"
           f"{user_id}{stamp}{user_md5}{app_ver}")
    return _md5_hex(raw.encode())


def _sha1_range_file(path: Path, start: int, end: int) -> str:
    """算文件 [start, end] 区间的 SHA1（大写），用于二次校验。"""
    digest = hashlib.sha1()
    with _open_upload_source(path) as (handle, info):
        if (type(start) is not int or type(end) is not int
                or not 0 <= start <= end < info.st_size
                or end - start + 1 > 8 * 1024 * 1024):
            raise Drive115Error(-1, '二次校验范围超限', '/initupload')
        handle.seek(start)
        left = end - start + 1
        while left > 0:
            chunk = handle.read(min(1024 * 1024, left))
            if not chunk:
                raise Drive115Error(-1, '二次校验读取不完整', '/initupload')
            digest.update(chunk)
            left -= len(chunk)
    return digest.hexdigest().upper()


def _lz4_decompress(src: bytes) -> bytes:
    """LZ4 block 解压（115 的响应体只用了 block 格式，没有帧头）。"""
    out = bytearray()
    index = 0
    total = len(src)
    limit = 4 * 1024 * 1024

    def next_byte():
        nonlocal index
        if index >= total:
            raise Drive115Error(-1, '115 响应解压失败（截断）')
        value = src[index]
        index += 1
        return value

    while index < total:
        token = src[index]
        index += 1
        literals = token >> 4
        if literals == 15:
            while True:
                extra = next_byte()
                literals += extra
                if extra != 255:
                    break
        if index + literals > total or len(out) + literals > limit:
            raise Drive115Error(-1, '115 响应解压失败（长度超限）')
        out += src[index:index + literals]
        index += literals
        if index >= total:
            break
        offset = next_byte() | (next_byte() << 8)
        match_len = token & 0x0F
        if match_len == 15:
            while True:
                extra = next_byte()
                match_len += extra
                if extra != 255:
                    break
        match_len += 4
        start = len(out) - offset
        if offset == 0 or start < 0 or len(out) + match_len > limit:
            raise Drive115Error(-1, "115 响应解压失败（LZ4 偏移越界）")
        for _ in range(match_len):
            out.append(out[start])
            start += 1
    return bytes(out)


class _EC115Cipher:
    """115 客户端的上传加密：P-224 ECDH 派生 AES key/iv，请求用 CBC，响应再解 LZ4。"""

    def __init__(self):
        from cryptography.hazmat.primitives.asymmetric import ec

        remote = ec.EllipticCurvePublicNumbers(
            int.from_bytes(_EC_REMOTE_KEY[:28], "big"),
            int.from_bytes(_EC_REMOTE_KEY[28:], "big"),
            ec.SECP224R1(),
        ).public_key()
        private = ec.generate_private_key(ec.SECP224R1())
        secret = private.exchange(ec.ECDH(), remote)
        self.key = secret[:16]
        self.iv = secret[-16:]
        numbers = private.public_key().public_numbers()
        prefix = 0x03 if numbers.y & 1 else 0x02
        # 29 = 28 字节 X + 1 字节压缩点前缀
        self.pub_key = bytes([29, prefix]) + numbers.x.to_bytes(28, "big")

    def encrypt(self, plain: bytes) -> bytes:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        padder = padding.PKCS7(128).padder()
        data = padder.update(plain) + padder.finalize()
        encryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).encryptor()
        return encryptor.update(data) + encryptor.finalize()

    def decrypt(self, cipher_text: bytes) -> bytes:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        usable = len(cipher_text) - len(cipher_text) % 16
        decryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).decryptor()
        data = decryptor.update(cipher_text[:usable]) + decryptor.finalize()
        if len(data) < 2:
            raise Drive115Error(-1, "115 响应过短，无法解密")
        length = data[0] | (data[1] << 8)
        return _lz4_decompress(data[2:2 + length])

    def encode_token(self, timestamp_ms: int) -> str:
        r1 = secrets.token_bytes(1)[0]
        r2 = secrets.token_bytes(1)[0]
        stamp = int(timestamp_ms & 0xFFFFFFFF).to_bytes(4, "big")
        buf = bytearray()
        for i in range(15):
            buf.append(self.pub_key[i] ^ r1)
        buf += bytes([r1, 0x73 ^ r1])
        buf += bytes([r1, r1, r1])
        for i in range(4):
            buf.append(r1 ^ stamp[3 - i])
        for i in range(15, len(self.pub_key)):
            buf.append(self.pub_key[i] ^ r2)
        buf += bytes([r2, 0x01 ^ r2])
        buf += bytes([r2, r2, r2])
        crc = zlib.crc32(_EC_CRC_SALT + bytes(buf)) & 0xFFFFFFFF
        buf += bytes(reversed(crc.to_bytes(4, "big")))
        return base64.b64encode(bytes(buf)).decode()


def _oss_signature(secret: str, method: str, content_md5: str, content_type: str,
                   date: str, oss_headers: dict[str, str], resource: str) -> str:
    """阿里云 OSS V1 签名（PUT 单对象）。"""
    import hmac

    canonical = "".join(f"{key.lower()}:{value}\n"
                        for key, value in sorted(oss_headers.items()))
    to_sign = (f"{method}\n{content_md5}\n{content_type}\n{date}\n"
               f"{canonical}{resource}")
    digest = hmac.new(secret.encode(), to_sign.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


class Drive115Client:
    """一个登录态一个实例；目录 id 缓存按云端路径。

    115 用字符串 `cid` 表示目录（根为 `"0"`），文件 / 目录的 `fid` 是各自 id，
    文件另带 `pc`（pickcode）用于取直链。
    """

    # 备份引擎据此判断能否走上传；115 已接入秒传 + OSS 直传
    supports_upload = True
    download_provider = "drive115"

    @staticmethod
    def _parse_cookie(cookie: str) -> dict[str, str]:
        jar: dict[str, str] = {}
        for part in (cookie or "").split(";"):
            if "=" in part:
                key, _, value = part.partition("=")
                key = key.strip()
                if key:
                    jar[key] = value.strip()
        return jar

    def __init__(self, cookie: str, user_agent: str = DEFAULT_UA):
        cookie = (cookie or "").strip()
        if not cookie:
            raise Drive115Error(-1, "115 网盘未登录")
        self.cookie = cookie
        self.user_agent = user_agent
        self.session = NetdiskSession('115', cookie)
        # 会话罐仅供既有账户 API；受控下载不读取该罐，不能向 CDN 扩散账号 Cookie。
        self._account_cookies = self._parse_cookie(cookie)
        self.session.cookies.update(self._account_cookies)
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Referer": REFERER,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            # 故意不设 Origin：115 的下载 CDN 对带 Origin 的 GET 会按跨域请求处理并 403
        })
        self._dir_cache: dict[str, str] = {"": ROOT_ID, "/": ROOT_ID}
        self._pid_of: dict[str, str] = {}
        self._index_cache: dict[str, dict] = {}
        self._digest_cache: dict[tuple, tuple[str, str]] = {}
        self._user_id = ""
        # 直链探活只缓存已验证 UA，不保存远端下发的下载 Cookie。
        self._download_checked = False
        self._download_ua = ""
        # 探活全部被拒后缓存原因：同一批后续文件直接失败，不再各等 6 次重试
        self._download_blocked = ""
        self.has_kid = "KID" in self._account_cookies
        self._app_version = ""
        self._app_versions: list[str] = []
        self._version_confirmed = False
        self._cleanup_tried: set[tuple[str, str]] = set()

    # ==================== 基础 ====================

    def _request(self, method: str, path: str, **kwargs) -> dict:
        secure_download = kwargs.pop("secure_download", False)
        timeout = kwargs.pop('timeout', TIMEOUT)
        url = kwargs.pop("url", None) or f"{API_BASE}{path}"
        try:
            if secure_download:
                kwargs["allow_redirects"] = False
            resp = self.session.request(method, url, timeout=timeout, **kwargs)
        except (requests.RequestException, OSError) as exc:
            if secure_download:
                raise Drive115Error(-1, "下载链接接口连接失败", path) from None
            raise Drive115Error(-1, '网络连接失败', path) from None
        if secure_download and not 200 <= resp.status_code < 300:
            resp.close()
            raise Drive115Error(-1, "下载链接接口拒绝请求或发生跳转", path)
        if resp.status_code in (401, 403):
            raise Drive115Error(resp.status_code, "登录已失效，请重新登录 115", path)
        try:
            payload = resp.json()
        except ValueError:
            raise Drive115Error(-1, f"接口返回非 JSON（HTTP {resp.status_code}）", path)
        if not isinstance(payload, dict):
            raise Drive115Error(-1, "接口返回结构异常", path)
        if not isinstance(payload.get('state'), bool):
            raise Drive115Error(-1, '接口响应结构已变化', path)
        if payload.get("state") is False:
            code = payload.get("errno")
            if code in (None, 0, "0"):
                code = payload.get("code") or -1
            code = code if type(code) is int and -100000000 <= code <= 100000000 else -1
            raise Drive115Error(code, '平台拒绝请求', path)
        return payload

    def user_info(self) -> dict:
        """当前登录账号（`uname` / `uid`）；未登录由调用方按异常处理。"""
        payload = self._request("GET", "", url=NAV_URL)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise Drive115Error(-1, '账户响应结构异常')
        uid = _positive_id(data.get('uid', data.get('user_id')))
        name = data.get('uname', data.get('user_name', ''))
        if not _bounded_text(name, 256, empty=True):
            raise Drive115Error(-1, '账户响应结构异常')
        return {'uid': uid, 'uname': name}

    @property
    def user_id(self) -> str:
        if self._user_id:
            return self._user_id
        data = self.user_info()
        self._user_id = data['uid']
        return self._user_id

    # ==================== 目录 ====================

    def iter_dir(self, cid: str = ROOT_ID, page_size: int = PAGE_SIZE):
        """逐页列出目录（115 单页上限 1150，超过要翻页）。"""
        guard = PageGuard(page_size)
        cid = _list_id(cid, root=True, aliases=True)
        offset = 0
        expected_total = None
        expected_count_present = None
        seen_ids: set[str] = set()
        while True:
            payload = self._request("GET", "/files", timeout=guard.timeout(TIMEOUT), params={
                "aid": 1, "cid": cid, "o": "user_ptime", "asc": 0,
                "offset": offset, "show_dir": 1, "limit": page_size,
                "fc_mix": 0,
            })
            batch = payload.get("data")
            guard.take(batch)
            count_present = 'count' in payload
            total = _list_integer(payload['count']) if count_present else None
            if (expected_count_present is not None and count_present != expected_count_present
                    or expected_total is not None and total != expected_total):
                raise Drive115Error(-1, '目录总数在分页期间变化，已停止', '/files')
            if 'offset' in payload and _list_integer(payload['offset']) != offset:
                raise Drive115Error(-1, '目录分页偏移不一致，已停止', '/files')
            limit = (_list_integer(payload['limit'], minimum=1, maximum=page_size)
                     if 'limit' in payload else page_size)
            if 'cid' in payload and _list_id(payload['cid'], root=True) != cid:
                raise Drive115Error(-1, '目录响应所属资源不一致，已停止', '/files')
            if (len(batch) > limit or (total is not None
                    and (offset + len(batch) > total or (not batch and offset < total)))):
                raise Drive115Error(-1, '目录分页数量不一致，已停止', '/files')
            # 原始列表也供上传确认使用：整页完成契约验证后才暴露原字段或写缓存。
            entries = [self._entry_data(raw, cid) for raw in batch]
            page_ids = [entry['fid'] for entry in entries]
            if len(set(page_ids)) != len(page_ids) or seen_ids.intersection(page_ids):
                raise Drive115Error(-1, '目录分页包含重复资源，已停止', '/files')
            self._pid_of.update({fid: cid for fid in page_ids})
            seen_ids.update(page_ids)
            expected_total = total
            expected_count_present = count_present
            if batch:
                yield batch
            offset += len(batch)
            if (total is not None and offset >= total
                    or total is None and len(batch) < limit):
                break

    def list_dir(self, cid: str = ROOT_ID) -> list[dict]:
        """列一页或多页目录（115 单页上限 1150，超过要翻页）。"""
        return [item for batch in self.iter_dir(cid) for item in batch]

    @staticmethod
    def _is_dir(raw: dict) -> bool:
        """`fc == "0"` 是 115 的目录标记，`ico == "folder"` 是旧版口径。"""
        if not isinstance(raw, dict):
            raise Drive115Error(-1, '目录条目结构异常', '/files')
        icon = _list_text(raw['ico'], 128, empty=True) if 'ico' in raw else ''
        if 'fc' not in raw:
            if not icon:
                raise Drive115Error(-1, '目录条目缺少类型标记', '/files')
            return icon == 'folder'
        kind = _list_integer(raw['fc'], maximum=1)
        if (kind == 1 and icon == 'folder') or (kind == 0 and icon not in ('', 'folder')):
            raise Drive115Error(-1, '目录条目类型标记冲突', '/files')
        return kind == 0

    @classmethod
    def _entry_data(cls, raw: dict, parent: str) -> dict:
        """纯解析，不写缓存；直接调用与整页列表共用相同字段契约。"""
        parent = _list_id(parent, root=True, aliases=True)
        is_dir = cls._is_dir(raw)
        if is_dir:
            identifiers = [_list_id(raw[key]) for key in ('fid', 'cid') if key in raw]
            if not identifiers or len(set(identifiers)) != 1:
                raise Drive115Error(-1, '目录条目标识不一致', '/files')
            fid = identifiers[0]
        else:
            fid = _list_id(raw.get('fid'))
            if 'cid' in raw and _list_id(raw['cid'], root=True) != parent:
                raise Drive115Error(-1, '文件所属目录不一致', '/files')
        if fid == parent:
            raise Drive115Error(-1, '目录条目不能冒充父资源', '/files')
        if 'pid' in raw and _list_id(raw['pid'], root=True) != parent:
            raise Drive115Error(-1, '条目所属父目录不一致', '/files')
        names = [_list_text(raw[key], 4096) for key in ('n', 'fn') if key in raw]
        if (not names or len(set(names)) != 1 or names[0] in ('.', '..')
                or '/' in names[0] or '\\' in names[0]):
            raise Drive115Error(-1, '目录条目名称结构异常', '/files')
        size = _list_integer(raw['s']) if 's' in raw else None
        if not is_dir and size is None:
            raise Drive115Error(-1, '目录文件缺少长度', '/files')
        pick = _list_text(raw.get('pc', ''), 1024, empty=is_dir)
        for key in ('t', 'u'):
            if key in raw:
                _list_date(raw[key])
        return {
            "file_name": names[0],
            "fid": fid,
            # 直链按 pickcode 申请（下载页的 download_id 语义）
            "download_id": pick,
            "dir": is_dir,
            "size": 0 if is_dir else size,
            "updated_at": raw.get("t") or raw.get("u") or "",
        }

    def _entry(self, raw: dict, parent: str) -> dict:
        entry = self._entry_data(raw, parent)
        self._pid_of[entry['fid']] = _list_id(parent, root=True, aliases=True)
        return entry

    def iter_entries(self, cid: str = ROOT_ID, page_size: int = PAGE_SIZE):
        """逐页产出下载页统一结构，首分页返回后即可渲染。"""
        cid = _list_id(cid, root=True, aliases=True)
        for batch in self.iter_dir(cid, page_size):
            yield [self._entry(raw, cid) for raw in batch]

    def list_entries(self, cid: str = ROOT_ID) -> list[dict]:
        """下载页使用的统一结构；目录的 `fid` 直接就是子目录 cid。"""
        return [entry for batch in self.iter_entries(cid) for entry in batch]

    def ensure_dir(self, remote_dir: str) -> str:
        """从根核对唯一目录；新目录须经父目录只读确认，不信路径缓存。"""
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        if not remote_dir:
            return ROOT_ID
        cid = ROOT_ID
        walked = ""
        seen = {ROOT_ID}
        resolved = {}
        for part in remote_dir.split("/"):
            walked = f"{walked}/{part}" if walked else part
            matches = [entry for entry in self.list_entries(cid)
                       if entry['file_name'] == part]
            if matches:
                if len(matches) != 1 or not matches[0]['dir']:
                    raise Drive115Error(-1, '云端目标目录不唯一或类型异常，已停止')
                next_id = _list_id(matches[0]['fid'])
            else:
                payload = self._request("POST", "/files/add",
                                        data={"pid": cid, "cname": part})
                data = payload.get("data")
                if data is not None and not isinstance(data, dict):
                    raise Drive115Error(-1, '新建目录响应结构异常，已停止', '/files/add')
                nested = data if isinstance(data, dict) else {}
                try:
                    ids = [_list_id(obj[key]) for obj, keys in (
                        (payload, ('cid',)), (nested, ('cid', 'file_id')))
                        for key in keys if key in obj]
                    if not ids or len(set(ids)) != 1 or ids[0] in seen:
                        raise ValueError('id')
                    for obj in (payload, nested):
                        if 'pid' in obj and _list_id(obj['pid'], root=True) != cid:
                            raise ValueError('parent')
                        if 'cname' in obj and obj['cname'] != part:
                            raise ValueError('name')
                except (Drive115Error, ValueError):
                    raise Drive115Error(-1, '新建目录响应结构异常，已停止', '/files/add') from None
                next_id = ids[0]
                matches = [entry for entry in self.list_entries(cid)
                           if entry['file_name'] == part]
                if (len(matches) != 1 or not matches[0]['dir']
                        or matches[0]['fid'] != next_id):
                    raise Drive115Error(-1, '新建目录尚未唯一确认，已停止', '/files/add')
            if next_id in seen:
                raise Drive115Error(-1, '云端目录层级异常，已停止')
            seen.add(next_id)
            cid = next_id
            resolved[walked] = cid
        self.session.check_active()
        self._dir_cache.update(resolved)
        return cid

    def list_index(self, remote_dir: str) -> dict[str, dict]:
        """`文件名 → {fid, size}`；目录不存在时按空目录处理。"""
        self.session.check_active()
        remote_dir = checked_remote_dir(remote_dir or '')
        cid = ROOT_ID
        seen = {ROOT_ID}
        for name in remote_dir.split('/') if remote_dir else ():
            matches = [entry for entry in self.list_entries(cid) if entry['file_name'] == name]
            if not matches:
                self.session.check_active()
                return {}
            if len(matches) != 1 or not matches[0]['dir'] or matches[0]['fid'] in seen:
                raise Drive115Error(-1, '云端目标目录不唯一或层级异常，已停止')
            cid = matches[0]['fid']
            seen.add(cid)
        index: dict[str, dict] = {}
        names = set()
        for entry in self.list_entries(cid):
            if entry['file_name'] in names:
                raise Drive115Error(-1, '云端目录存在同名条目，无法安全建立索引')
            names.add(entry['file_name'])
            if entry["dir"]:
                continue
            index[entry["file_name"]] = {
                "fid": entry["fid"], "size": entry["size"]}
        self.session.check_active()
        self._index_cache[remote_dir] = index
        return index

    def delete_files(self, fids: list[str]) -> bool:
        """按 `fid + pid` 删到回收站；没有 pid 的 fid 退回根目录（多半会失败）。"""
        ids = [str(f) for f in fids if f]
        if not ids:
            return True
        data: dict[str, str] = {}
        for i, fid in enumerate(ids):
            data[f"fid[{i}]"] = fid
            data[f"pid[{i}]"] = self._pid_of.get(fid, ROOT_ID)
        try:
            self._request("POST", "/rb/delete", data=data)
            return True
        except Drive115Error:
            return False

    # ==================== 下载 ====================

    def _fetch_download(self, pick: str) -> tuple[str, dict]:
        """按 pickcode 取直链与 UA，不接收远端下发的 Cookie。"""
        payload = self._request("GET", "/files/download", params={
            "pickcode": pick, "_": int(time.time() * 1000)}, secure_download=True)
        data = payload.get("data")
        nested = data if isinstance(data, dict) else {}
        url = str(payload.get("file_url") or nested.get("file_url")
                  or nested.get("url") or "")
        if not url:
            raise Drive115Error(-1, "未取到下载直链", "/files/download")
        meta: dict = {}
        for source in (payload, nested):
            for key in ("user_agent",):
                value = source.get(key)
                if isinstance(value, str) and value and key not in meta:
                    meta[key] = value
        return url, meta

    def _probe_link(self, url: str, ua: str) -> tuple[int, str]:
        """探活与实际下载使用同一个受控传输，不读取或回显响应正文。"""
        from toolbox.quark.download import DownloadError
        from toolbox.quark.download_http import DownloadHTTPError, open_download

        headers = {"User-Agent": ua, "Cookie": self.cookie,
                   "Referer": REFERER, "Accept": "*/*"}
        try:
            with open_download(url, headers, provider=self.download_provider, session=self.session) as resp:
                return resp.status_code, ""
        except DownloadHTTPError as exc:
            if exc.retryable:
                return 0, "下载探活连接失败"
            raise DownloadError(str(exc)) from None

    def download_links(self, pickcodes: list[str]) -> dict[str, str]:
        """按 pickcode 取直链；需要向 CDN 发送凭据的路径明确阻断。"""
        from toolbox.quark.download import DownloadError

        if self._download_blocked:
            raise DownloadError(self._download_blocked)

        links: dict[str, str] = {}
        metas: dict[str, dict] = {}
        for pick in [str(p) for p in pickcodes if p]:
            links[pick], metas[pick] = self._fetch_download(pick)
        if not links:
            raise Drive115Error(-1, "未取到下载直链", "/files/download")

        if self._download_checked:
            return links

        first = next(iter(links))
        meta = metas[first]
        # 直链可能绑定响应里下发的 UA，优先用它
        ua = str(meta.get("user_agent") or self.user_agent)
        code, _detail = self._probe_link(links[first], ua)
        if code == 0:
            return links
        if code in (200, 206):
            self._download_checked = True
            self._download_ua = ua
            return links
        message = "115 拒绝受控下载；CDN 凭据兼容尚未实现，已停止重试"
        self._download_blocked = message
        raise DownloadError(message)

    # ==================== 上传（待接入） ====================

    def download_headers(self) -> dict:
        """UA 与申请时一致；Cookie 由传输层只向确切服务主机发送。"""
        headers = {"User-Agent": self._download_ua or self.user_agent,
                   "Cookie": self.cookie, "Referer": REFERER, "Accept": "*/*"}
        return headers

    def digest(self, path) -> tuple[str, str]:
        return file_hashes(path, self.session.check_active)

    def _assert_upload_content(self, path, size, hashes):
        current = file_hashes(path, self.session.check_active)
        if (path.stat().st_size != size or current != hashes):
            raise Drive115Error(-1, '上传内容与初始摘要不符，断点已保留并停止')

    def validate_upload_resume(self, path, remote_dir: str, *, resume) -> bool:
        """目录操作/去重前只校验本地断点，不发请求、不改断点。"""
        self.session.check_active()
        path, info = validate_upload_source(path)
        remote_dir = checked_remote_dir(remote_dir or '')
        saved = bind_resume(resume, self.session).load()
        if not saved:
            return False
        md5, sha1 = file_hashes(path, self.session.check_active)
        self._checked_upload_state(saved, path, remote_dir, info.st_size, md5, sha1.upper())
        self.session.check_active()
        return True

    @staticmethod
    def _checked_upload_state(saved, path, remote_dir, size, md5, sha1) -> dict:
        if not saved:
            return {}
        fields = {'_identity', 'schema', 'md5', 'sha1', 'size', 'name', 'remote_dir',
                  'cid', 'phase', 'pick_code', 'instant'}
        if (set(saved) != fields or type(saved.get('schema')) is not int or saved['schema'] != 1
                or saved.get('md5') != md5 or saved.get('sha1') != sha1
                or type(saved.get('size')) is not int or saved['size'] != size
                or not 0 < size <= 5 * 1024 ** 3
                or saved.get('name') != path.name or saved.get('remote_dir') != remote_dir
                or not _bounded_text(saved.get('cid'), 1024)
                or saved.get('phase') != 'confirm'
                or not _bounded_text(saved.get('pick_code'), 1024)
                or type(saved.get('instant')) is not bool):
            raise Drive115Error(-1, '上传断点与文件或目标不符或结果不明，已保留并停止')
        _list_id(saved['cid'], root=True)
        return saved

    def _resume_parent(self, remote_dir: str, expected: str) -> str:
        """恢复只读逐级解析当前路径；不使用目录缓存，不创建替代目录。"""
        self.session.check_active()
        cid = ROOT_ID
        seen = {ROOT_ID}
        for name in remote_dir.split('/') if remote_dir else ():
            self.session.check_active()
            matches = [item for item in self.list_entries(cid) if item['file_name'] == name]
            if len(matches) != 1 or not matches[0]['dir']:
                raise Drive115Error(-1, '原上传目录缺失或不唯一，断点已保留并停止')
            cid = _list_id(matches[0]['fid'])
            if cid in seen:
                raise Drive115Error(-1, '原上传目录层级异常，断点已保留并停止')
            seen.add(cid)
        self.session.check_active()
        if cid != expected:
            raise Drive115Error(-1, '原上传目录身份已变化，断点已保留并停止')
        return cid

    @upload_guard
    def upload_file(self, local_path, remote_dir: str, on_progress=None,
                    on_stage=None, hashes=None, resume=None) -> dict:
        """上传一个文件：先试秒传，未命中再走阿里云 OSS 直传（单次 PUT）。

        `resume` 只自动恢复已确认回执的目录核对；初始化或 PUT 结果不明时保留拒绝重放。
        `hashes` 可提供引擎摘要，但必须与当前源文件重新计算结果一致。
        """
        path = Path(local_path)
        source_info = path.stat()
        size = source_info.st_size
        if size <= 0:
            raise Drive115Error(-1, "115 不允许上传 0 字节文件")
        if size > 5 * 1024 ** 3:
            raise Drive115Error(-1, "115 单文件直传上限 5 GB（更大的文件暂未支持分片）")
        remote_dir = checked_remote_dir(remote_dir or '')

        def _assert_initial_source() -> None:
            self.session.check_active()
            _checked_path, current = validate_upload_source(path)
            if (_source_identity(current) != _source_identity(source_info)
                    or current.st_ctime_ns != source_info.st_ctime_ns):
                raise Drive115Error(-1, '上传源文件在初始校验期间变化，断点已保留并停止')

        if on_stage is not None:
            on_stage("hash", path.name, size)
        _assert_initial_source()
        md5, sha1 = file_hashes(path, self.session.check_active)
        _assert_initial_source()
        content_hashes = (md5, sha1)
        sha1 = sha1.upper()
        if hashes is not None and (not isinstance(hashes, (tuple, list)) or len(hashes) != 2
                or hashes[0] != md5 or not isinstance(hashes[1], str) or hashes[1].upper() != sha1):
            raise Drive115Error(-1, '上传摘要与当前文件不符，已停止')

        saved = self._checked_upload_state(resume.load() if resume is not None else {},
                                           path, remote_dir, size, md5, sha1)
        cid, pick_code, instant = '', '', False
        phase = 'initializing'
        if saved:
            cid = self._resume_parent(remote_dir, saved['cid'])
            pick_code, instant = saved['pick_code'], saved['instant']
            phase = 'confirm'

        def _persist() -> None:
            if resume is not None:
                resume.save({'schema': 1, 'md5': md5, 'sha1': sha1, 'size': size,
                             'name': path.name, 'remote_dir': remote_dir, 'cid': cid,
                             'phase': phase, 'pick_code': pick_code, 'instant': instant})

        def _finish() -> dict:
            self._assert_upload_content(path, size, content_hashes)
            confirmed_fid = self._confirm_upload(cid, path.name, size, pick_code)
            if on_progress is not None:
                try:
                    on_progress(size, size)
                except Exception:  # noqa: BLE001 - 界面回调不改变已完成结果
                    pass
            self._assert_upload_content(path, size, content_hashes)
            if resume is not None:
                resume.clear()
            self._index_cache.pop(remote_dir, None)
            return {'fid': confirmed_fid, 'instant': instant, 'visible': True,
                    'md5': md5, 'size': size}

        if phase == 'confirm':
            return _finish()
        # 目录请求前也保存意图；响应不明时后续任务不能重放目录创建。
        _persist()
        cid = self.ensure_dir(remote_dir)
        if not _bounded_text(cid, 1024):
            raise Drive115Error(-1, '上传目标目录未确认，已停止')
        _persist()
        user_id, userkey = self._upload_credentials()
        target = f"U_1_{cid}"

        last_error: Drive115Error | None = None
        candidates = self._app_version_candidates()
        for app_ver in candidates:
            self._app_version = app_ver
            # 首档多给一次机会：同一 fileid 连续申请时 115 偶尔回 token invalid，
            # 换个新时间戳重签一次通常就过；其余档只试一次
            attempts = 2 if app_ver == candidates[0] else 1
            for _ in range(attempts):
                try:
                    self._assert_upload_content(path, size, content_hashes)
                    payload, data, status, pick_code, bucket, obj, callback = self._init_upload(
                        path, sha1, size, target, user_id, userkey, app_ver, on_stage,
                        expected_hashes=content_hashes)
                except Drive115Error as exc:
                    text = str(exc)
                    if "升级到最新版本" in text:
                        last_error = exc
                        break            # 版本太旧：换下一档
                    if "token invalid" in text:
                        last_error = exc
                        continue         # 同版本重签再试一次
                    raise
                self._version_confirmed = True
                self._assert_upload_content(path, size, content_hashes)
                if status == 2:
                    phase, instant = 'confirm', True
                    _persist()
                    return _finish()
                if not (bucket and obj):
                    raise Drive115Error(
                        -1, '上传初始化未返回有效存储信息', '/initupload')
                if on_stage is not None:
                    on_stage("upload", path.name, size)
                self._assert_upload_content(path, size, content_hashes)
                phase = 'uploading'
                _persist()
                self._oss_put(path, bucket, obj, callback, size, on_progress,
                              expected_hashes=content_hashes)
                phase = 'confirm'
                _persist()
                return _finish()
            if (app_ver == candidates[0] and last_error is not None
                    and "token invalid" in str(last_error)):
                # 首档（已验证可用的版本）两次都 token invalid：不是版本问题，别再换档空转
                break
        if last_error is not None:
            # 禁止因初始化失败删除已有同名文件，也不创建诊断用临时条目。
            raise Drive115Error(last_error.code, '上传初始化被拒，云端已有文件未改动', last_error.path)
        raise Drive115Error(-1, "115 上传初始化失败", "/initupload")

    def _confirm_upload(self, cid: str, name: str, size: int, pick_code: str) -> str:
        if not _bounded_text(pick_code, 1024):
            raise Drive115Error(-1, '上传完成文件号未确认，须人工核对')
        # 完成确认读取原始字段，不能让列表显示用的 str/int 容错制造成功。
        matches = []
        for raw in self.list_dir(cid):
            raw_size = raw.get('s')
            exact_size = (type(raw_size) is int and raw_size == size) or (
                isinstance(raw_size, str) and raw_size == str(size))
            fid, raw_name = raw.get('fid'), raw.get('n', raw.get('fn'))
            if (not self._is_dir(raw) and isinstance(raw_name, str) and raw_name == name
                    and exact_size and raw.get('pc') == pick_code):
                if type(fid) is int and fid > 0:
                    matches.append(str(fid))
                elif _bounded_text(fid, 1024):
                    matches.append(fid)
        if len(matches) != 1:
            raise Drive115Error(-1, '上传后未确认同一文件和长度，须人工核对')
        return matches[0]

    def _probe_filename(self, path: Path, sha1: str, size: int, target: str,
                        user_id: int, userkey: str, app_ver: str) -> str:
        """诊断用：换一个 ASCII 临时文件名再申请一次初始化（不上传文件）。

        通过 → 说明 115 拒绝的是原文件名；仍失败 → 与文件名无关。
        """
        suffix = path.suffix or ""
        probe_name = f"qw_probe_{sha1[:8]}{suffix}"
        try:
            _payload, _data, status, _pick, _b, _o, _c = self._init_upload(
                path, sha1, size, target, user_id, userkey, app_ver, None,
                filename=probe_name)
            return f"临时名通过（status={status}）"
        except Drive115Error as exc:
            text = str(exc)
            if "被 115 拒绝" in text:
                return f"临时名仍失败：{text[:120]}"
            return f"临时名异常：{text[:120]}"

    def _same_name_entry(self, cid: str, name: str) -> dict | None:
        """目标目录里与本地同名的文件（用于清理残留下同名条目）。"""
        try:
            for entry in self.list_entries(cid):
                if not entry.get("dir") and entry.get("file_name") == name:
                    return entry
        except Drive115Error:
            return None
        return None

    def _init_upload(self, path: Path, sha1: str, size: int, target: str,
                     user_id: int, userkey: str, app_ver: str, on_stage,
                     filename: str | None = None, *, expected_hashes=None):
        """一次上传初始化（含二次校验重试），成功返回响应拆好的字段。"""
        name = filename or path.name
        sign_key, sign_val = "", ""
        cipher = _EC115Cipher()
        payload: dict = {}
        data: dict = {}
        for attempt in range(2):
            self.session.check_active()
            if expected_hashes is not None:
                self._assert_upload_content(path, size, expected_hashes)
            stamp = int(time.time() * 1000)
            user_id_str = str(user_id)
            sig = _upload_sig(user_id_str, sha1, target, userkey)
            token = _upload_token(user_id_str, sha1, size, sign_key, sign_val,
                                  stamp, app_ver)
            form = {
                "appid": "0",
                "appversion": app_ver,
                "userid": user_id_str,
                "filename": name,
                "filesize": str(size),
                "fileid": sha1,
                "target": target,
                "sig": sig,
                "topupload": "true",
                "t": str(stamp),
                "token": token,
            }
            if sign_key and sign_val:
                form["sign_key"] = sign_key
                form["sign_val"] = sign_val
            body = cipher.encrypt(urlencode(form).encode())
            try:
                resp = self.session.post(
                    f"{UPLOAD_INIT_URL}?k_ec={quote(cipher.encode_token(stamp))}",
                    data=body,
                    headers={**self._upload_headers(),
                             "Content-Type": "application/x-www-form-urlencoded"},
                    timeout=TIMEOUT * 2)
            except (requests.RequestException, OSError) as exc:
                raise Drive115Error(-1, '上传初始化请求失败', '/initupload') from None
            if resp.status_code != 200:
                raise Drive115Error(resp.status_code,
                                    '上传初始化被拒绝',
                                    "/initupload")
            try:
                payload = load_json_object(cipher.decrypt(resp.content))
            except Drive115Error:
                raise
            except Exception as exc:  # noqa: BLE001 - 解密/JSON 失败都算协议异常
                raise Drive115Error(-1, '上传初始化响应无法解析', '/initupload') from None
            if not isinstance(payload, dict):
                raise Drive115Error(-1, '上传初始化响应结构异常')
            if 'state' in payload and payload['state'] is not True:
                raise Drive115Error(-1, '上传初始化被拒绝', '/initupload')
            nested = payload.get("data")
            if 'data' in payload and not isinstance(nested, dict):
                raise Drive115Error(-1, '上传初始化响应结构异常', '/initupload')
            data = nested if isinstance(nested, dict) else payload
            status = data.get('status', payload.get('status'))
            if type(status) is not int:
                raise Drive115Error(-1, '上传初始化状态不明确', '/initupload')
            status_code = _int(data.get("statuscode", payload.get("statuscode")))
            sign_key = str(data.get("sign_key") or payload.get("sign_key") or "")
            sign_check = str(data.get("sign_check") or payload.get("sign_check") or "")
            # 二次校验：客户端按 status 6/7/8 或 statuscode 700/701/702 触发
            need_check = status in (6, 7, 8) or status_code in (700, 701, 702)
            if need_check and attempt == 0 and sign_key and sign_check:
                if on_stage is not None:
                    on_stage("hash", path.name, size)
                sign_val = self._sha1_range(path, sign_check)
                self.session.check_active()
                continue
            break

        status = data.get('status', payload.get('status'))
        pick_code = data.get('pick_code', data.get('pickcode', payload.get('pick_code', '')))
        bucket, obj = data.get('bucket', ''), data.get('object', '')
        callback = data.get('callback', {})
        if type(status) is not int or status not in (1, 2):
            status_code = _int(data.get("statuscode", payload.get("statuscode")))
            status_msg = str(data.get("statusmsg") or payload.get("statusmsg")
                             or data.get("message") or "")
            message = ('请升级到最新版本' if '升级到最新版本' in status_msg else
                       'token invalid' if status_msg.lower() == 'token invalid' else '上传初始化被拒绝')
            raise Drive115Error(-1, message, '/initupload')
        if (not _bounded_text(pick_code, 1024)
                or (status == 1 and (not isinstance(bucket, str)
                    or not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket)
                    or not _bounded_text(obj)))
                or not isinstance(callback, dict)
                or set(callback) - {'callback', 'callback_var'}
                or any(not _bounded_text(value, 65536, empty=True) for value in callback.values())):
            raise Drive115Error(-1, '上传初始化存储信息结构异常', '/initupload')
        return payload, data, status, pick_code, bucket, obj, callback

    # ==================== 上传辅助 ====================

    _upload_user: tuple[int, str] | None = None

    def _app_version_candidates(self) -> list[str]:
        """上传初始化要用的 `appversion` 候选。

        115 的 `token` 把版本号字符串一起 MD5，版本串与服务端要求不一致会回
        `token invalid`；版本过旧会回「请升级到最新版本」。所以按「接口各端版本 →
        本机 115Life 版本 → 带构建号」依次尝试，命中即缓存。
        """
        if self._app_versions:
            if self._version_confirmed and self._app_version:
                return [self._app_version]
            return list(self._app_versions)
        values: list[str] = []
        # 37.3.3 是当前能过版本门槛且 token 被接受的一档（实测 36.x 会回「请升级」）
        values.extend([UPLOAD_APP_VERSION, "37.3.3.2026110914", "37.3.3.0"])
        try:
            payload = self.session.get(APP_VERSION_URL, timeout=TIMEOUT).json()
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            # 协议归属 115浏览器（win/win64），其次是 115Life（window_115）
            for key in ("win", "win64", "window_115"):
                item = data.get(key)
                if isinstance(item, dict):
                    value = str(item.get("version_code") or item.get("version") or "").strip()
                    if value:
                        values.append(value)
        except (requests.RequestException, OSError, ValueError):
            pass
        values.extend([UPLOAD_APP_VERSION, "37.3.3.2026110914", "37.3.3.0"])
        unique: list[str] = []
        for value in values:
            if value and value not in unique:
                unique.append(value)
        self._app_versions = unique
        return list(unique)

    def _current_app_version(self) -> str:
        if self._app_version:
            return self._app_version
        candidates = self._app_version_candidates()
        return candidates[0] if candidates else UPLOAD_APP_VERSION

    def _upload_headers(self) -> dict:
        """上传接口用与客户端版本一致的 UA（webapi 的 Chrome UA 保持不动）。"""
        return {"User-Agent": f"Mozilla/5.0 115Browser/{self._current_app_version()}"}

    def _upload_credentials(self) -> tuple[int, str]:
        """`app/uploadinfo` 给 user_id + userkey（签名用），一次登录只取一次。"""
        if self._upload_user:
            return self._upload_user
        try:
            # 与官方客户端一致：POST + JSON 内容类型（无内容类型时 115 可能给降级凭证）
            resp = self.session.post(UPLOAD_INFO_URL, json={},
                                     headers=self._upload_headers(), timeout=TIMEOUT)
            payload = resp.json()
        except (requests.RequestException, OSError, ValueError):
            raise Drive115Error(-1, '取上传凭证失败', '/app/uploadinfo') from None
        data = _credential_data(payload, '/app/uploadinfo')
        user_id = int(_positive_id(data.get('user_id', data.get('userid', data.get('uid')))))
        userkey = data.get('userkey', data.get('user_key'))
        if not _bounded_text(userkey):
            raise Drive115Error(-1,
                                '上传凭证结构异常', '/app/uploadinfo')
        self._upload_user = (user_id, userkey)
        return self._upload_user

    @staticmethod
    def _sha1_range(path: Path, range_spec: str) -> str:
        """`sign_check` 形如 `0-131071`：算这段字节的 SHA1（大写）。"""
        try:
            start_text, end_text = str(range_spec).split("-", 1)
            start, end = int(start_text), int(end_text)
        except (ValueError, TypeError):
            raise Drive115Error(-1, '二次校验范围格式异常', '/initupload') from None
        if not 0 <= start <= end < path.stat().st_size or end - start + 1 > 8 * 1024 * 1024:
            raise Drive115Error(-1, '二次校验范围超限', '/initupload')
        return _sha1_range_file(path, start, end)

    def _oss_token(self) -> dict:
        try:
            payload = self.session.get(OSS_TOKEN_URL,
                                       headers=self._upload_headers(),
                                       timeout=TIMEOUT).json()
        except (requests.RequestException, OSError, ValueError):
            raise Drive115Error(-1, '取 OSS 上传令牌失败', '/3.0/gettoken.php') from None
        data = _credential_data(payload, '/3.0/gettoken.php')
        token = {
            'key_id': data.get('AccessKeyId', data.get('AccessKeyID')),
            'key_secret': data.get('AccessKeySecret'),
            'security': data.get('SecurityToken'),
        }
        if not all(_bounded_text(value, 65536) for value in token.values()):
            raise Drive115Error(-1,
                                '上传令牌结构异常',
                                "/3.0/gettoken.php")
        return token

    def _oss_put(self, path: Path, bucket: str, obj: str, callback: dict,
                 size: int, on_progress=None, *, expected_hashes=None) -> None:
        """单次 PUT 到阿里云 OSS；回调由 115 校验，成功即入库。"""
        current = file_hashes(path, self.session.check_active)
        if expected_hashes is None:
            expected_hashes = current
        if current != expected_hashes or path.stat().st_size != size:
            raise Drive115Error(-1, '上传内容与初始化摘要不符，已停止')
        token = self._oss_token()
        oss_headers = {
            "x-oss-security-token": token["security"],
        }
        cb = str(callback.get("callback") or "")
        cb_var = str(callback.get("callback_var") or "")
        if cb:
            oss_headers["x-oss-callback"] = base64.b64encode(cb.encode()).decode()
        if cb_var:
            oss_headers["x-oss-callback-var"] = base64.b64encode(cb_var.encode()).decode()
        date = formatdate(usegmt=True)
        resource = f"/{bucket}/{obj}"
        signature = _oss_signature(token["key_secret"], "PUT", "", "", date,
                                   oss_headers, resource)
        headers = {
            "Date": date,
            "Authorization": f"OSS {token['key_id']}:{signature}",
            "User-Agent": OSS_USER_AGENT,
            **oss_headers,
        }
        url = f"https://{bucket}.{OSS_ENDPOINT}/{quote(obj, safe='/')}"
        self.session.authorize_upload(url)

        transfer = UploadProgress(size, callback=on_progress)
        session = self.session

        class CheckedReader:
            def __init__(self, handle):
                self.handle, self.position = handle, 0
                self.md5, self.sha1 = hashlib.md5(), hashlib.sha1()

            def tell(self):
                return self.position

            def seek(self, offset, whence=0):
                position = offset if whence == 0 else self.position + offset if whence == 1 else size + offset
                if position != self.position:
                    raise Drive115Error(-1, '上传请求体不能重放，结果须人工核对')
                return position

            def verify(self):
                session.check_active()
                if (self.position != size
                        or (self.md5.hexdigest(), self.sha1.hexdigest()) != expected_hashes):
                    raise Drive115Error(-1, '实际上传内容或长度不符，断点已保留并停止')

            def read(self, amount=-1):
                session.check_active()
                if self.position == size:
                    self.verify()
                    return b''
                remaining = size - self.position
                amount = min(remaining, 1024 * 1024, amount) if amount is not None and amount >= 0 else min(remaining, 1024 * 1024)
                if amount == 0:
                    return b''
                data = self.handle.read(amount)
                if not data or len(data) > amount:
                    raise Drive115Error(-1, '实际上传源文件读取不完整，已停止')
                self.position += len(data)
                self.md5.update(data)
                self.sha1.update(data)
                if self.position == size:
                    self.verify()
                session.check_active()
                return data

        def _send():
            with _open_upload_source(path, session.check_active) as (handle, info):
                if info.st_size != size:
                    raise Drive115Error(-1, '上传源文件长度发生变化，已停止')
                reader = CheckedReader(handle)
                body = transfer.reader(reader, size, 0)
                response = session.put(url, data=body, headers=headers, timeout=(30, 600))
                reader.verify()
                return response

        try:
            resp = _send()
        except (requests.RequestException, OSError) as exc:
            raise Drive115Error(-1, 'OSS 上传中断，结果须人工核对', '/oss') from None
        if resp.status_code == 200:
            transfer.finish(0, size)
            self._assert_upload_content(path, size, expected_hashes)
            return
        raise Drive115Error(resp.status_code,
                            '上传被拒绝', '/oss')

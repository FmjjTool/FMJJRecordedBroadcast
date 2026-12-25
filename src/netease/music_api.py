"""网易云音乐API模块

提供网易云音乐相关API接口的封装，包括：
- 音乐URL获取
- 歌曲详情获取
- 歌词获取
- 搜索功能
- 歌单和专辑详情
- 二维码登录
"""

import json
import re
import ssl
import urllib.parse
import time
from random import randrange
from typing import Dict, List, Optional, Tuple, Any
from hashlib import md5
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes




# 常量定义
class APIConstants:
    """API相关常量"""
    AES_KEY = b"e82ckenh8dichen8"
    USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36 Chrome/91.0.4472.164 NeteaseMusicDesktop/2.10.2.200154'
    REFERER = 'https://music.163.com/'
    
    # API URLs
    SONG_URL_V1 = "https://interface3.music.163.com/eapi/song/enhance/player/url/v1"
    SONG_DETAIL_V3 = "https://interface3.music.163.com/api/v3/song/detail"
    LYRIC_API = "https://interface3.music.163.com/api/song/lyric"
    SEARCH_API = 'https://music.163.com/api/cloudsearch/pc'
    PLAYLIST_DETAIL_API = 'https://music.163.com/api/v6/playlist/detail'
    ALBUM_DETAIL_API = 'https://music.163.com/api/v1/album/'
    QR_UNIKEY_API = 'https://interface3.music.163.com/eapi/login/qrcode/unikey'
    QR_LOGIN_API = 'https://interface3.music.163.com/eapi/login/qrcode/client/login'
    
    # 默认配置
    DEFAULT_CONFIG = {
        "os": "pc",
        "appver": "",
        "osver": "",
        "deviceId": "pyncm!"
    }
    
    DEFAULT_COOKIES = {
        "os": "pc",
        "appver": "",
        "osver": "",
        "deviceId": "pyncm!"
    }


class CryptoUtils:
    """加密工具类"""
    
    @staticmethod
    def hex_digest(data: bytes) -> str:
        """将字节数据转换为十六进制字符串"""
        return "".join([hex(d)[2:].zfill(2) for d in data])
    
    @staticmethod
    def hash_digest(text: str) -> bytes:
        """计算MD5哈希值"""
        return md5(text.encode("utf-8")).digest()
    
    @staticmethod
    def hash_hex_digest(text: str) -> str:
        """计算MD5哈希值并转换为十六进制字符串"""
        return CryptoUtils.hex_digest(CryptoUtils.hash_digest(text))
    
    @staticmethod
    def encrypt_params(url: str, payload: Dict[str, Any]) -> str:
        """加密请求参数"""
        url_path = urllib.parse.urlparse(url).path.replace("/eapi/", "/api/")
        digest = CryptoUtils.hash_hex_digest(f"nobody{url_path}use{json.dumps(payload)}md5forencrypt")
        params = f"{url_path}-36cd479b6b5-{json.dumps(payload)}-36cd479b6b5-{digest}"
        
        # AES加密
        padder = padding.PKCS7(algorithms.AES(APIConstants.AES_KEY).block_size).padder()
        padded_data = padder.update(params.encode()) + padder.finalize()
        cipher = Cipher(algorithms.AES(APIConstants.AES_KEY), modes.ECB())
        encryptor = cipher.encryptor()
        enc = encryptor.update(padded_data) + encryptor.finalize()
        
        return CryptoUtils.hex_digest(enc)


def _request_error_code(error: BaseException) -> str:
    """Keep wrapped TLS failures out of the transport-retry permission."""
    pending, visited = [error], set()
    tls_types = (requests.exceptions.SSLError, ssl.SSLError,
                 requests.packages.urllib3.exceptions.SSLError)
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        if len(visited) >= 32:
            return ""
        visited.add(id(current))
        if isinstance(current, tls_types):
            return "tls"
        if len(current.args) > 32:
            return ""
        related = (current.__cause__, current.__context__,
                   getattr(current, "reason", None),
                   getattr(current, "original_error", None), *current.args)
        pending.extend(item for item in related if isinstance(item, BaseException))
    return "network"


class HTTPClient:
    """HTTP客户端类"""

    # 网易会随机掐断新建的连接（实测约 30% 在 TLS 握手阶段被断开），
    # 但已建立的长连接不会被掐 → 复用 Session + 小退避重试兜底
    RETRY_TIMES = 4
    ALLOWED_API_HOSTS = frozenset({"interface3.music.163.com", "music.163.com"})
    ALLOWED_API_ROUTES = frozenset({
        ("POST", "interface3.music.163.com", "/eapi/song/enhance/player/url/v1"),
        ("POST", "interface3.music.163.com", "/api/v3/song/detail"),
        ("POST", "interface3.music.163.com", "/api/song/lyric"),
        ("POST", "interface3.music.163.com", "/eapi/login/qrcode/unikey"),
        ("POST", "interface3.music.163.com", "/eapi/login/qrcode/client/login"),
        ("POST", "music.163.com", "/api/cloudsearch/pc"),
        ("POST", "music.163.com", "/api/v6/playlist/detail"),
        ("GET", "music.163.com", "/api/artist/top/song"),
    })
    MAX_RESPONSE_BYTES = 16 * 1024 * 1024
    _session: Optional["requests.Session"] = None

    @staticmethod
    def get_session() -> requests.Session:
        """进程级长连接（避免每次请求重建连接被服务器掐断，同时省去握手延迟）"""
        if HTTPClient._session is None:
            HTTPClient._session = requests.Session()
        return HTTPClient._session

    @staticmethod
    def request(method: str, url: str, **kwargs) -> requests.Response:
        """通过固定 HTTPS API 主机执行无重定向、有限响应的请求。"""
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except (TypeError, ValueError):
            raise APIException("音乐 API 目标地址无效") from None
        if (method not in {"GET", "POST"} or parsed.scheme.lower() != "https"
                or (parsed.hostname or "").lower() not in HTTPClient.ALLOWED_API_HOSTS
                or port not in (None, 443) or parsed.username is not None
                or parsed.password is not None or parsed.fragment
                or any(key in kwargs for key in ("timeout", "allow_redirects", "stream",
                                                  "proxies", "verify", "cert"))):
            raise APIException("音乐 API 请求目标或参数不受支持")
        host = (parsed.hostname or "").lower()
        path = parsed.path
        allowed_route = (method, host, path) in HTTPClient.ALLOWED_API_ROUTES
        if not allowed_route and host == "music.163.com":
            for prefix in ("/api/v1/album/", "/api/artist/albums/",
                           "/api/artist/"):
                if path.startswith(prefix):
                    suffix = path[len(prefix):]
                    if suffix.isascii() and suffix.isdecimal():
                        allowed_route = ((method, prefix) in {
                            ("GET", "/api/v1/album/"),
                            ("GET", "/api/artist/"),
                            ("GET", "/api/artist/albums/"),
                        })
                    break
        if not allowed_route:
            raise APIException("音乐 API 请求目标或参数不受支持")

        session = HTTPClient.get_session()
        session.trust_env = True
        for attempt in range(HTTPClient.RETRY_TIMES):
            response = None
            try:
                # Keep the existing system/application proxy behavior explicit.
                # A proxy failure is returned to the caller; there is no direct fallback.
                response = session.request(
                    method, url, timeout=(10, 30), allow_redirects=False,
                    stream=True, **kwargs)
                if 300 <= response.status_code < 400:
                    raise APIException("音乐 API 返回了重定向，已拒绝继续请求")
                response.raise_for_status()
                declared = response.headers.get("Content-Length")
                if declared is not None:
                    declared = declared.strip()
                    if not declared.isdecimal() or int(declared) > HTTPClient.MAX_RESPONSE_BYTES:
                        raise APIException("音乐 API 响应超过安全大小限制")
                body = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    if len(body) + len(chunk) > HTTPClient.MAX_RESPONSE_BYTES:
                        raise APIException("音乐 API 响应超过安全大小限制")
                    body.extend(chunk)
                response._content = bytes(body)
                response._content_consumed = True
                return response
            except requests.exceptions.SSLError:
                raise APIException(
                    "音乐 API TLS 校验失败", error_code="tls") from None
            except (requests.ConnectionError, requests.Timeout) as exc:
                code = _request_error_code(exc)
                if code != "network":
                    message = ("音乐 API TLS 校验失败" if code == "tls"
                               else "音乐 API 网络请求失败")
                    raise APIException(message, error_code=code) from None
                if attempt < HTTPClient.RETRY_TIMES - 1:
                    time.sleep(2 ** attempt)
            except requests.RequestException:
                raise APIException("音乐 API 网络请求失败") from None
            finally:
                if response is not None:
                    response.close()
        raise APIConnectionError("音乐 API 连接失败，重试后仍不可用") from None

    @staticmethod
    def post_retry(url: str, data: Dict[str, Any],
                   cookies: Optional[Dict[str, str]] = None) -> requests.Response:
        """通用POST请求：连接被服务器掐断时自动重试"""
        headers = {
            'User-Agent': APIConstants.USER_AGENT,
            'Referer': APIConstants.REFERER,
        }

        return HTTPClient.request("POST", url, headers=headers, cookies=cookies, data=data)

    @staticmethod
    def post_request(url: str, params: str, cookies: Dict[str, str]) -> str:
        """发送eapi加密POST请求并返回文本响应"""
        request_cookies = APIConstants.DEFAULT_COOKIES.copy()
        request_cookies.update(cookies)
        return HTTPClient.post_retry(url, {"params": params}, request_cookies).text

    @staticmethod
    def post_request_full(url: str, params: str, cookies: Dict[str, str]) -> requests.Response:
        """发送eapi加密POST请求并返回完整响应对象"""
        request_cookies = APIConstants.DEFAULT_COOKIES.copy()
        request_cookies.update(cookies)
        return HTTPClient.post_retry(url, {"params": params}, request_cookies)


class APIException(Exception):
    """API异常类"""
    def __init__(self, message: str, *, error_code: str = ""):
        super().__init__(message)
        self.error_code = error_code


class APIConnectionError(APIException):
    """连接/超时重试耗尽；TLS 与业务拒绝不属于此类。"""
    def __init__(self, message: str):
        super().__init__(message, error_code="network")


def _normalize_media_url(value: Any) -> Optional[str]:
    """只把网易官方 CDN 的标准 HTTP 地址升级为 HTTPS。"""
    if value is None or value == "":
        return value
    if (not isinstance(value, str) or len(value) > 8192 or "\\" in value
            or any(ord(char) <= 0x20 or ord(char) == 0x7f for char in value)):
        raise APIException("媒体下载地址无效")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except (TypeError, ValueError):
        raise APIException("媒体下载地址无效") from None
    scheme = parsed.scheme.lower()
    if (scheme not in {"http", "https"}
            or port not in (None, 80 if scheme == "http" else 443)
            or parsed.netloc.endswith(":") or parsed.username is not None
            or parsed.password is not None or parsed.fragment
            or len(host) > 253 or not host.isascii()
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
            or any(not label or len(label) > 63 or label.startswith("-")
                   or label.endswith("-") for label in host.split("."))
            or (host != "music.126.net" and not host.endswith(".music.126.net"))):
        raise APIException("媒体下载目标不受支持")
    if scheme == "http":
        return urllib.parse.urlunsplit(("https", host, parsed.path, parsed.query, ""))
    return value


def _same_song_id(requested, returned) -> bool:
    """Match only positive, bounded platform IDs without coercing other types."""
    def number(value):
        if type(value) is int:
            return value if 0 < value <= 2 ** 63 - 1 else None
        if (isinstance(value, str) and 0 < len(value) <= 19
                and value.isascii() and value.isdecimal()):
            parsed = int(value)
            return parsed if 0 < parsed <= 2 ** 63 - 1 else None
        return None

    expected = number(requested)
    return expected is not None and expected == number(returned)


class NeteaseAPI:
    """网易云音乐API主类"""
    
    def __init__(self):
        self.http_client = HTTPClient()
        self.crypto_utils = CryptoUtils()
    
    def get_song_url(self, song_id: int, quality: str, cookies: Dict[str, str]) -> Dict[str, Any]:
        """获取歌曲播放URL
        
        Args:
            song_id: 歌曲ID
            quality: 音质等级 (standard, exhigh, lossless, hires, sky, jyeffect, jymaster)
            cookies: 用户cookies
            
        Returns:
            包含歌曲URL信息的字典
            
        Raises:
            APIException: API调用失败时抛出
        """
        try:
            if not _same_song_id(song_id, song_id):
                raise APIException("歌曲 ID 无效")
            config = APIConstants.DEFAULT_CONFIG.copy()
            config["requestId"] = str(randrange(20000000, 30000000))
            
            payload = {
                'ids': [song_id],
                'level': quality,
                'encodeType': 'flac',
                'header': json.dumps(config),
            }
            
            if quality == 'sky':
                payload['immerseType'] = 'c51'
            
            params = self.crypto_utils.encrypt_params(APIConstants.SONG_URL_V1, payload)
            response_text = self.http_client.post_request(APIConstants.SONG_URL_V1, params, cookies)
            
            result = json.loads(response_text)
            if not isinstance(result, dict):
                raise APIException("解析音乐地址响应失败")
            if result.get('code') != 200:
                raise APIException("获取歌曲URL失败，平台暂未提供可用结果")
            data = result.get('data')
            if data is not None:
                if not isinstance(data, list) or len(data) > 1:
                    raise APIException("解析音乐地址响应失败")
                for item in data:
                    if (not isinstance(item, dict)
                            or not _same_song_id(song_id, item.get('id'))):
                        raise APIException("解析音乐地址响应失败")
                    if 'url' in item:
                        item['url'] = _normalize_media_url(item['url'])
            
            return result
        except (json.JSONDecodeError, KeyError):
            raise APIException("解析音乐地址响应失败") from None
    
    def get_song_detail(self, song_id: int) -> Dict[str, Any]:
        """获取歌曲详细信息

        Args:
            song_id: 歌曲ID

        Returns:
            单首歌曲的字典（含 name/ar/al/dt/picUrl 等字段），
            找不到时返回空字典 {}

        Raises:
            APIException: API 调用失败（code != 200）时抛出
        """
        try:
            if not _same_song_id(song_id, song_id):
                raise APIException("歌曲 ID 无效")
            data = {'c': json.dumps([{"id": song_id, "v": 0}])}
            response = HTTPClient.post_retry(APIConstants.SONG_DETAIL_V3, data)

            result = response.json()
            if not isinstance(result, dict):
                raise APIException("解析歌曲详情响应失败")
            if result.get('code') != 200:
                raise APIException("获取歌曲详情失败，平台暂未提供可用结果")

            songs = result.get('songs')
            if songs is None:
                return {}
            if (not isinstance(songs, list) or len(songs) > 1
                    or any(not isinstance(song, dict)
                           or not _same_song_id(song_id, song.get('id')) for song in songs)):
                raise APIException("解析歌曲详情响应失败")
            return songs[0] if songs else {}
        except requests.RequestException:
            raise APIException("获取歌曲详情请求失败") from None
        except json.JSONDecodeError:
            raise APIException("解析歌曲详情响应失败") from None
    
    def get_lyric(self, song_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
        """获取歌词信息

        Args:
            song_id: 歌曲ID
            cookies: 用户cookies

        Returns:
            {'lrc': str, 'tlyric': str} 干净结构（歌词可能为空字符串）

        Raises:
            APIException: API调用失败时抛出
        """
        try:
            if not _same_song_id(song_id, song_id):
                raise APIException("歌曲 ID 无效")
            data = {
                'id': song_id,
                'cp': 'false',
                'tv': '0',
                'lv': '0',
                'rv': '0',
                'kv': '0',
                'yv': '0',
                'ytv': '0',
                'yrv': '0'
            }

            response = HTTPClient.post_retry(APIConstants.LYRIC_API, data, cookies)

            result = response.json()
            if not isinstance(result, dict):
                raise APIException("解析歌词响应失败")
            if result.get('code') != 200:
                raise APIException("获取歌词失败，平台暂未提供可用结果")

            lyrics = {}
            for name in ('lrc', 'tlyric'):
                item = result.get(name)
                if item is None:
                    item = {}
                if not isinstance(item, dict):
                    raise APIException("解析歌词响应失败")
                text = item.get('lyric')
                if text is None:
                    text = ''
                if not isinstance(text, str):
                    raise APIException("解析歌词响应失败")
                lyrics[name] = text
            return lyrics
        except requests.RequestException:
            raise APIException("获取歌词请求失败") from None
        except json.JSONDecodeError:
            raise APIException("解析歌词响应失败") from None
    
    def search_music(self, keywords: str, cookies: Dict[str, str], limit: int = 10) -> List[Dict[str, Any]]:
        """搜索音乐
        
        Args:
            keywords: 搜索关键词
            cookies: 用户cookies
            limit: 返回数量限制
            
        Returns:
            歌曲信息列表
            
        Raises:
            APIException: API调用失败时抛出
        """
        try:
            data = {'s': keywords, 'type': 1, 'limit': limit}
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER
            }
            
            response = HTTPClient.request("POST", APIConstants.SEARCH_API, data=data,
                                         headers=headers, cookies=cookies)
            
            result = response.json()
            if result.get('code') != 200:
                raise APIException(f"搜索失败: {result.get('message', '未知错误')}")
            
            songs = []
            for item in result.get('result', {}).get('songs') or []:
                if not isinstance(item, dict) or not item.get('id') or not item.get('name'):
                    continue
                artists = item.get('ar') or item.get('artists') or []
                album = item.get('al') or item.get('album') or {}
                song_info = {
                    'id': item['id'],
                    'name': item['name'],
                    'artists': '/'.join(a['name'] for a in artists if isinstance(a, dict) and a.get('name')),
                    'album': album.get('name') or '',
                    'album_id': str(album.get('id') or ''),
                    'duration': item.get('dt') or item.get('duration') or 0,
                    'picUrl': album.get('picUrl') or ''
                }
                songs.append(song_info)
            
            return songs
        except requests.RequestException as e:
            raise APIException(f"搜索请求失败: {e}")
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析搜索响应失败: {e}")

    def search_album(self, keywords: str, cookies: Dict[str, str], limit: int = 20) -> List[Dict[str, Any]]:
        """搜索专辑（type=10）

        Returns:
            [{id, name, artist, picUrl}]
        """
        try:
            data = {'s': keywords, 'type': 10, 'limit': limit}
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER
            }
            response = HTTPClient.request("POST", APIConstants.SEARCH_API, data=data,
                                         headers=headers, cookies=cookies)
            result = response.json()
            if result.get('code') != 200:
                raise APIException(f"搜索专辑失败: {result.get('message', '未知错误')}")
            albums = []
            for item in result.get('result', {}).get('albums', []):
                artist = item.get('artist', {}) or {}
                albums.append({
                    'id': item['id'],
                    'name': item.get('name', ''),
                    'artist': artist.get('name', ''),
                    'picUrl': item.get('picUrl', ''),
                })
            return albums
        except requests.RequestException as e:
            raise APIException(f"搜索专辑请求失败: {e}")
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析专辑搜索响应失败: {e}")

    def get_playlist_detail(self, playlist_id: int, cookies: Dict[str, str], *, max_tracks: int | None = None) -> Dict[str, Any]:
        """获取歌单详情

        Args:
            playlist_id: 歌单ID
            cookies: 用户cookies

        Returns:
            {'code': 200, 'playlist': {...}, 'tracks': [...]}
        """
        try:
            data = {'id': playlist_id}
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER
            }
            
            response = HTTPClient.request("POST", APIConstants.PLAYLIST_DETAIL_API, data=data,
                                         headers=headers, cookies=cookies)
            
            result = response.json()
            if result.get('code') != 200:
                raise APIException(f"获取歌单详情失败: {result.get('message', '未知错误')}")
            
            playlist = result.get('playlist', {})
            info = {
                'id': playlist.get('id'),
                'name': playlist.get('name'),
                'coverImgUrl': playlist.get('coverImgUrl'),
                'creator': playlist.get('creator', {}).get('nickname', ''),
                'trackCount': playlist.get('trackCount'),
                'description': playlist.get('description', ''),
                'tracks': []
            }
            
            # 获取所有trackIds并分批获取详细信息
            track_ids = [str(t['id']) for t in playlist.get('trackIds', [])]
            if max_tracks is not None:
                track_ids = track_ids[:max(1, min(int(max_tracks), len(track_ids)))]
            for i in range(0, len(track_ids), 100):
                batch_ids = track_ids[i:i+100]
                song_data = {'c': json.dumps([{'id': int(sid), 'v': 0} for sid in batch_ids])}

                song_resp = HTTPClient.post_retry(APIConstants.SONG_DETAIL_V3, song_data, cookies)

                song_result = song_resp.json()
                for song in song_result.get('songs', []):
                    # 登录态下 VIP/下架歌曲的 ar/al 可能是 [{name: null}] 占位 → 全字段防 None
                    artists = '/'.join((ar.get('name') or '') for ar in (song.get('ar') or []))
                    al = song.get('al') or {}
                    info['tracks'].append({
                        'id': song.get('id'),
                        'name': song.get('name') or '',
                        'artists': artists or '未知歌手',
                        'album': al.get('name') or '',
                        'picUrl': al.get('picUrl') or '',
                        'duration': song.get('dt', 0)
                    })
            
            return info
        except requests.RequestException as e:
            raise APIException(f"获取歌单详情请求失败: {e}")
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析歌单详情响应失败: {e}")
    
    def get_album_detail(self, album_id: int, cookies: Dict[str, str], *, max_songs: int | None = None) -> Dict[str, Any]:
        """获取专辑详情
        
        Args:
            album_id: 专辑ID
            cookies: 用户cookies
            
        Returns:
            专辑详情信息
            
        Raises:
            APIException: API调用失败时抛出
        """
        try:
            url = f'{APIConstants.ALBUM_DETAIL_API}{album_id}'
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER
            }
            
            response = HTTPClient.request("GET", url, headers=headers, cookies=cookies)
            
            result = response.json()
            if result.get('code') != 200:
                raise APIException(f"获取专辑详情失败: {result.get('message', '未知错误')}")
            
            album = result.get('album') or {}
            # /api/v1/album/ 直接给 picUrl；老响应只有加密 pic，需要再拼一次
            cover = album.get('picUrl') or self.get_pic_url(album.get('pic'))
            info = {
                'id': album.get('id'),
                'name': album.get('name') or '',
                'coverImgUrl': cover,
                'artist': (album.get('artist') or {}).get('name', ''),
                'publishTime': album.get('publishTime') or 0,
                'description': album.get('description') or '',
                'size': album.get('size') or 0,
                'songs': []
            }

            songs = result.get('songs') or []
            if max_songs is not None:
                songs = songs[:max(1, min(int(max_songs), len(songs)))]
            for song in songs:
                al = song.get('al') or {}
                ar = song.get('ar') or []
                info['songs'].append({
                    'id': song.get('id'),
                    'name': song.get('name') or '',
                    'artists': '/'.join((a.get('name') or '') for a in ar),
                    'album': al.get('name') or '',
                    'picUrl': al.get('picUrl') or self.get_pic_url(al.get('pic')),
                    'duration': song.get('dt') or 0,
                })

            if not info['size']:
                info['size'] = len(info['songs'])
            if not info['coverImgUrl']:
                info['coverImgUrl'] = next(
                    (s['picUrl'] for s in info['songs'] if s['picUrl']), '')

            return info
        except requests.RequestException as e:
            raise APIException(f"获取专辑详情请求失败: {e}")
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析专辑详情响应失败: {e}")
    
    # ------------------------------------------------------------------
    # 歌手主页（artist 搜索 / 详情 / 热门歌曲 / 专辑）
    def search_artist(self, keywords: str, cookies: Dict[str, str], limit: int = 10) -> List[Dict[str, Any]]:
        """搜索歌手（type=100）

        Returns:
            [{id, name, picUrl, musicSize, albumSize, alias}]
        """
        try:
            data = {'s': keywords, 'type': 100, 'limit': limit}
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER,
            }
            response = HTTPClient.request("POST", APIConstants.SEARCH_API, data=data,
                                         headers=headers, cookies=cookies)
            result = response.json()
            if result.get('code') != 200:
                raise APIException(f"搜索歌手失败: {result.get('message', '未知错误')}")
            artists = []
            for item in result.get('result', {}).get('artists', []):
                artists.append({
                    'id': item.get('id'),
                    'name': item.get('name', ''),
                    'picUrl': item.get('picUrl', ''),
                    'musicSize': item.get('musicSize', 0),
                    'albumSize': item.get('albumSize', 0),
                    'alias': item.get('alias') or [],
                })
            return artists
        except requests.RequestException as e:
            raise APIException(f"搜索歌手请求失败: {e}")
        except json.JSONDecodeError as e:
            raise APIException(f"解析歌手搜索响应失败: {e}")

    def get_artist_detail(self, artist_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
        """歌手详情（/api/artist/{id}）"""
        try:
            url = f'https://music.163.com/api/artist/{artist_id}'
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER,
            }
            response = HTTPClient.request("GET", url, headers=headers, cookies=cookies)
            result = response.json()
            artist = result.get('artist') or {}
            return {
                'id': artist.get('id') or artist_id,
                'name': artist.get('name', ''),
                'picUrl': artist.get('picUrl') or artist.get('cover', ''),
                'briefDesc': artist.get('briefDesc', '') or '',
                'musicSize': artist.get('musicSize', 0),
                'albumSize': artist.get('albumSize', 0),
                'alias': artist.get('alias') or [],
            }
        except requests.RequestException as e:
            raise APIException(f"获取歌手详情请求失败: {e}")
        except json.JSONDecodeError as e:
            raise APIException(f"解析歌手详情响应失败: {e}")

    def get_artist_songs(self, artist_id: int, *, limit: int | None = None) -> List[Dict[str, Any]]:
        """歌手热门歌曲（/api/artist/top/song）→ 页面行结构"""
        try:
            url = 'https://music.163.com/api/artist/top/song'
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER,
            }
            response = HTTPClient.request("GET", url, params={'id': artist_id},
                                         headers=headers)
            result = response.json()
            raw_songs = result.get('songs') or []
            if limit is not None:
                raw_songs = raw_songs[:max(1, min(int(limit), len(raw_songs)))]
            songs = []
            for song in raw_songs:
                al = song.get('al') or {}
                songs.append({
                    'id': song.get('id'),
                    'name': song.get('name', ''),
                    'artists': '/'.join(a.get('name', '') for a in (song.get('ar') or [])),
                    'album': al.get('name', ''),
                    'album_id': al.get('id'),
                    'picUrl': al.get('picUrl', ''),
                    'duration': song.get('dt', 0),
                })
            return songs
        except requests.RequestException as e:
            raise APIException(f"获取歌手歌曲请求失败: {e}")
        except json.JSONDecodeError as e:
            raise APIException(f"解析歌手歌曲响应失败: {e}")

    def get_artist_albums(self, artist_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """歌手专辑（/api/artist/albums/{id}）→ [{id, name, picUrl, size, publishTime, artist}]"""
        try:
            url = f'https://music.163.com/api/artist/albums/{artist_id}'
            headers = {
                'User-Agent': APIConstants.USER_AGENT,
                'Referer': APIConstants.REFERER,
            }
            response = HTTPClient.request("GET", url, params={'limit': limit},
                                         headers=headers)
            result = response.json()
            albums = []
            for album in result.get('hotAlbums') or []:
                albums.append({
                    'id': album.get('id'),
                    'name': album.get('name', ''),
                    'artist': (album.get('artist') or {}).get('name', ''),
                    'picUrl': album.get('picUrl', ''),
                    'size': album.get('size', 0),
                    'publishTime': album.get('publishTime', 0),
                })
            return albums
        except requests.RequestException as e:
            raise APIException(f"获取歌手专辑请求失败: {e}")
        except json.JSONDecodeError as e:
            raise APIException(f"解析歌手专辑响应失败: {e}")

    def netease_encrypt_id(self, id_str: str) -> str:
        """网易云加密图片ID算法
        Args:
            id_str: 图片ID字符串
            
        Returns:
            加密后的字符串
        """
        import base64
        import hashlib
        
        magic = list('3go8&$8*3*3h0k(2)2')
        song_id = list(id_str)
        
        for i in range(len(song_id)):
            song_id[i] = chr(ord(song_id[i]) ^ ord(magic[i % len(magic)]))
        
        m = ''.join(song_id)
        md5_bytes = hashlib.md5(m.encode('utf-8')).digest()
        result = base64.b64encode(md5_bytes).decode('utf-8')
        result = result.replace('/', '_').replace('+', '-')
        
        return result
    
    def get_pic_url(self, pic_id: Optional[int], size: int = 300) -> str:
        """获取网易云加密歌曲/专辑封面直链
        
        Args:
            pic_id: 封面ID
            size: 图片尺寸
            
        Returns:
            图片URL
        """
        if pic_id is None:
            return ''
        
        enc_id = self.netease_encrypt_id(str(pic_id))
        return f'https://p3.music.126.net/{enc_id}/{pic_id}.jpg?param={size}y{size}'


class QRLoginManager:
    """二维码登录管理器"""
    
    def __init__(self):
        self.http_client = HTTPClient()
        self.crypto_utils = CryptoUtils()
    
    def generate_qr_key(self) -> Optional[str]:
        """生成二维码的key
        
        Returns:
            成功返回unikey，失败返回None
            
        Raises:
            APIException: API调用失败时抛出
        """
        try:
            config = APIConstants.DEFAULT_CONFIG.copy()
            config["requestId"] = str(randrange(20000000, 30000000))
            
            payload = {
                'type': 1,
                'header': json.dumps(config)
            }
            
            params = self.crypto_utils.encrypt_params(APIConstants.QR_UNIKEY_API, payload)
            response = self.http_client.post_request_full(APIConstants.QR_UNIKEY_API, params, {})
            
            result = json.loads(response.text)
            if result.get('code') == 200:
                return result.get('unikey')
            else:
                raise APIException(f"生成二维码key失败: {result.get('message', '未知错误')}")
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析二维码key响应失败: {e}")
    
    def create_qr_login(self) -> Optional[str]:
        """创建登录二维码并在控制台显示
        
        Returns:
            成功返回unikey，失败返回None
        """
        try:
            import qrcode
            
            unikey = self.generate_qr_key()
            if not unikey:
                print("生成二维码key失败")
                return None
            
            # 创建二维码
            qr = qrcode.QRCode()
            qr.add_data(f'https://music.163.com/login?codekey={unikey}')
            qr.make(fit=True)
            
            # 在控制台显示二维码
            qr.print_ascii(tty=True)
            print("\n请使用网易云音乐APP扫描上方二维码登录")
            return unikey
        except ImportError:
            print("请安装qrcode库: pip install qrcode")
            return None
        except Exception as e:
            print(f"创建二维码失败: {e}")
            return None
    
    def check_qr_login(self, unikey: str) -> Tuple[int, Dict[str, str]]:
        """检查二维码登录状态
        
        Args:
            unikey: 二维码key
            
        Returns:
            (登录状态码, cookie字典)
            
        Raises:
            APIException: API调用失败时抛出
        """
        try:
            config = APIConstants.DEFAULT_CONFIG.copy()
            config["requestId"] = str(randrange(20000000, 30000000))
            
            payload = {
                'key': unikey,
                'type': 1,
                'header': json.dumps(config)
            }
            
            params = self.crypto_utils.encrypt_params(APIConstants.QR_LOGIN_API, payload)
            response = self.http_client.post_request_full(APIConstants.QR_LOGIN_API, params, {})
            
            result = json.loads(response.text)
            cookie_dict = {}
            
            if result.get('code') == 803:
                # 登录成功，提取cookie
                all_cookies = response.headers.get('Set-Cookie', '').split(', ')
                for cookie_str in all_cookies:
                    if 'MUSIC_U=' in cookie_str:
                        cookie_dict['MUSIC_U'] = cookie_str.split('MUSIC_U=')[1].split(';')[0]
            
            return result.get('code', -1), cookie_dict
        except (json.JSONDecodeError, KeyError) as e:
            raise APIException(f"解析登录状态响应失败: {e}")
    
    def qr_login(self) -> Optional[str]:
        """完整的二维码登录流程
        
        Returns:
            成功返回cookie字符串，失败返回None
        """
        try:
            unikey = self.create_qr_login()
            if not unikey:
                return None
            
            while True:
                code, cookies = self.check_qr_login(unikey)
                
                if code == 803:
                    print("\n登录成功！")
                    return f"MUSIC_U={cookies['MUSIC_U']};os=pc;appver=8.9.70;"
                elif code == 801:
                    print("\r等待扫码...", end='')
                elif code == 802:
                    print("\r扫码成功，请在手机上确认登录...", end='')
                else:
                    print(f"\n登录失败，错误码：{code}")
                    return None
                
                time.sleep(2)
        except KeyboardInterrupt:
            print("\n用户取消登录")
            return None
        except Exception as e:
            print(f"\n登录过程中发生错误: {e}")
            return None


# 向后兼容的函数接口
def url_v1(song_id: int, level: str, cookies: Dict[str, str]) -> Dict[str, Any]:
    """获取歌曲URL（向后兼容）"""
    api = NeteaseAPI()
    return api.get_song_url(song_id, level, cookies)


def name_v1(song_id: int) -> Dict[str, Any]:
    """获取歌曲详情（向后兼容）"""
    api = NeteaseAPI()
    return api.get_song_detail(song_id)


def lyric_v1(song_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
    """获取歌词（向后兼容）"""
    api = NeteaseAPI()
    return api.get_lyric(song_id, cookies)


def search_music(keywords: str, cookies: Dict[str, str], limit: int = 10) -> List[Dict[str, Any]]:
    """搜索音乐（向后兼容）"""
    api = NeteaseAPI()
    return api.search_music(keywords, cookies, limit)


def search_album(keywords: str, cookies: Dict[str, str], limit: int = 20) -> List[Dict[str, Any]]:
    """搜索专辑（向后兼容）"""
    api = NeteaseAPI()
    return api.search_album(keywords, cookies, limit)


def playlist_detail(playlist_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
    """获取歌单详情（向后兼容）"""
    api = NeteaseAPI()
    return api.get_playlist_detail(playlist_id, cookies)


def album_detail(album_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
    """获取专辑详情（向后兼容）"""
    api = NeteaseAPI()
    return api.get_album_detail(album_id, cookies)


def get_pic_url(pic_id: Optional[int], size: int = 300) -> str:
    """获取图片URL（向后兼容）"""
    api = NeteaseAPI()
    return api.get_pic_url(pic_id, size)


def qr_login() -> Optional[str]:
    """二维码登录（向后兼容）"""
    manager = QRLoginManager()
    return manager.qr_login()


def get_song_detail(song_id: int) -> Dict[str, Any]:
    """获取单曲详情（清晰命名别名）。"""
    return NeteaseAPI().get_song_detail(song_id)


def get_lyric(song_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
    """获取歌词（清晰命名别名）。"""
    return NeteaseAPI().get_lyric(song_id, cookies)


def search_artist(keywords: str, cookies: Dict[str, str], limit: int = 10) -> List[Dict[str, Any]]:
    """搜索歌手（type=100）。"""
    return NeteaseAPI().search_artist(keywords, cookies, limit)


def artist_detail(artist_id: int, cookies: Dict[str, str]) -> Dict[str, Any]:
    """歌手详情。"""
    return NeteaseAPI().get_artist_detail(artist_id, cookies)


def artist_songs(artist_id: int) -> List[Dict[str, Any]]:
    """歌手热门歌曲。"""
    return NeteaseAPI().get_artist_songs(artist_id)


def artist_albums(artist_id: int, limit: int = 50) -> List[Dict[str, Any]]:
    """歌手专辑列表。"""
    return NeteaseAPI().get_artist_albums(artist_id, limit)


if __name__ == "__main__":
    # 测试代码
    print("网易云音乐API模块")
    print("支持的功能:")
    print("- 歌曲URL获取")
    print("- 歌曲详情获取")
    print("- 歌词获取")
    print("- 音乐搜索")
    print("- 歌单详情")
    print("- 专辑详情")
    print("- 二维码登录")

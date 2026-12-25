"""
======================================================================
  酷我音乐 (kuwo.cn) 抓取器
  API: search.kuwo.cn + m.kuwo.cn  |  数据: 搜索+歌词(移动端)+专辑+播放直链+全extra
======================================================================
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Optional

from ..base_scraper import BaseScraper, merge_song_details
from ..metadata import duration_fields, fields, lyric_lines
from ..models import SongInfo, AlbumInfo, PlaylistInfo, FileInfo, PayInfo
from ..utils import (
    KUWO_COOKIE_KEY, get_client, kuwo_secret, kuwo_web_token,
    make_headers, parse_duration, safe_json,
)


def _same_song(info, song_id) -> bool:
    identity = info.get("musicId") or info.get("rid") or info.get("id")
    return not identity or str(identity).removeprefix("MUSIC_") == str(song_id)


class KuwoScraper(BaseScraper):
    platform = "kuwo"
    platform_name = "酷我音乐"

    SEARCH_URL = "https://www.kuwo.cn/search/searchMusicBykeyWord"
    SEARCH_PARAMS = "vipver=1&client=kt&ft=music&cluster=0&strategy=2012&encoding=utf8&rformat=json&mobi=1&issubtitle=1&show_copyright_off=1"
    LYRIC_URL  = "http://m.kuwo.cn/newh5/singles/songinfoandlrc"
    WEB_DETAIL_URL = "https://www.kuwo.cn/api/www/music/musicInfo"
    NPL_URL = "http://nplserver.kuwo.cn/pl.svc"

    # ------------------------------------------------------------------
    def search_song(self, keyword: str, page: int = 1, limit: int = 10) -> list[SongInfo]:
        """双搜策略：1)完整关键词+过滤 2)仅歌手名+歌名匹配 合并去重"""
        songs = []
        seen = set()

        # 第一轮：完整关键词搜索
        songs1 = self._do_search(keyword, page, limit * 2)
        for s in songs1:
            if not _match_any(keyword, s.song_name, s.singer):
                continue
            if s.song_id not in seen:
                seen.add(s.song_id)
                songs.append(s)

        # 第二轮：如果关键词含空格，用歌手名单独搜（扩大覆盖）
        parts = keyword.strip().split()
        if len(parts) >= 2 and len(songs) < limit:
            # 找最长的中文片段作为歌手名
            singer_kw = max(parts, key=len)
            try:
                songs2 = self._do_search(singer_kw, 1, limit * 3)
            except Exception:
                if not songs:
                    raise
                return songs[:limit]
            # 按歌名匹配
            for s in songs2:
                if s.song_id in seen:
                    continue
                if _match_any(keyword, s.song_name, s.singer):
                    seen.add(s.song_id)
                    songs.append(s)

        return songs[:limit]

    def _do_search(self, keyword: str, page: int, limit: int) -> list[SongInfo]:
        """单次搜索"""
        from urllib.parse import quote
        full_url = f"{self.SEARCH_URL}?{self.SEARCH_PARAMS}&pn={(page - 1) * limit}&rn={limit}&all={quote(keyword)}"
        headers = make_headers(referer="https://www.kuwo.cn/")
        with get_client() as client:
            resp = client.get(full_url, headers=headers)
        data = safe_json(resp.text)
        if not data:
            return []
        return self._search_rows(data.get("abslist", []), self._parse_search_item,
                                 id_pattern=r"[0-9]{1,20}")

    def _parse_search_item(self, item: dict) -> SongInfo:
        item = fields(item)
        rid = str(item.get("MUSICRID", "")).removeprefix("MUSIC_")
        song_name = (item.get("SONGNAME") or item.get("NAME", "")).replace("&nbsp;", " ").replace("\u0026", "&")
        singer = (item.get("ARTIST") or item.get("SINGER", "")).replace("\u0026", "&")
        # www 详情/专辑接口有反爬；封面用搜索自带 web_albumpic_short（120px）升级 700 大图
        pic_short = item.get("web_albumpic_short", "") or ""
        pic_short = re.sub(r"^\d+/", "", pic_short)
        cover = item.get("PICPATH", "") or item.get("pic", "") or (
            f"https://img1.kuwo.cn/star/albumcover/700/{pic_short}" if pic_short else "")
        return SongInfo(
            song_id=rid, song_name=song_name, title=song_name, singer=singer,
            album_name=item.get("ALBUM", ""), album_id=str(item.get("ALBUMID", "")),
            **duration_fields(item.get("DURATION")),
            language=_detect_lang(song_name),
            cover_url=cover,
            platform=self.platform, platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/play_detail/{rid}",
            extra=_remainder(item, "MUSICRID SONGNAME NAME ARTIST SINGER ALBUM ALBUMID PICPATH pic web_albumpic_short"),
        )

    # ------------------------------------------------------------------
    def _mobile_info(self, song_id: str) -> dict:
        """游客补资料遇到超时或断网时，同一 ID 最多再试一次。两次共用原请求预算。"""
        from ..metadata_http import active, error_code

        params = {"musicId": song_id, "httpsStatus": 1}
        headers = make_headers(referer="http://m.kuwo.cn/")
        for attempt in range(2):
            try:
                with get_client(timeout=15) as client:
                    resp = client.get(self.LYRIC_URL, params=params, headers=headers)
                return fields(fields(safe_json(resp.text)).get("data"))
            except Exception as exc:
                if attempt or not active() or error_code(exc) not in {"timeout", "network_error"}:
                    raise
                time.sleep(0.25)

    def get_song_detail(self, song_id: str) -> Optional[SongInfo]:
        from ..metadata_http import error_code

        if not re.fullmatch(r"[0-9]{1,20}", str(song_id)) or not int(song_id):
            return None
        reason = "未返回资料"
        try:
            wrapper = self._mobile_info(song_id)
        except Exception as exc:
            code = error_code(exc)
            if code in {"cancelled", "limited", "invalid_target"}:
                raise
            reason = {
                "timeout": "请求超时", "network_error": "连接失败", "certificate": "证书校验失败",
                "rate_limited": "请求过于频繁", "denied": "拒绝访问", "parse_changed": "返回格式异常",
                "unavailable": "暂不可用",
            }.get(code, "请求失败")
            wrapper = {}
        info = fields(wrapper.get("songinfo")) or wrapper
        if not _same_song(info, song_id) or not _same_song(wrapper, song_id):
            return None
        lrc_list = wrapper.get("lrclist") or info.get("lrclist") or []
        if not isinstance(lrc_list, list):
            reason = "返回格式异常"
            lrc_list = []
        lyrics = lyric_lines(lrc_list)

        song_name = info.get("songName") or info.get("name", "")
        if not song_name and not lyrics:
            fallback = self._web_song_detail(song_id)
            if fallback:
                fallback.fetch_warnings.append(f"歌曲与歌词接口{reason}，已保留网页详情")
            return fallback
        singer = info.get("artist", "")
        album_name = info.get("album", "")
        cover = info.get("pic", info.get("htsPic", ""))
        cover = re.sub(r"/(\d+)/", "/700/", cover, count=1) if cover else ""
        # 接口偶发漏 artist/专辑，用搜索结果回填
        if song_name and (not singer or not album_name):
            try:
                for cand in self._do_search(song_name, 1, 10):
                    if cand.song_id == str(song_id):
                        singer = singer or cand.singer
                        album_name = album_name or cand.album_name
                        cover = cover or cand.cover_url
                        break
            except Exception:
                pass

        # 文件格式：接口两种形态——dict(含直链) 或 "MP3128|OGG192|ALFLAC|..." 字符串
        files = _parse_formats(info.get("formats"))
        album_id = info.get("albumId", info.get("albumid", ""))
        album_id = "" if album_id in (None, 0, "0") else str(album_id)
        duration_raw = info.get("duration") or info.get("songTime") or 0
        detail = SongInfo(
            song_id=song_id,
            song_name=song_name,
            title=song_name,
            singer=singer,
            album_name=album_name,
            album_id=album_id,
            **duration_fields(duration_raw),
            language=_detect_lang(song_name),
            release_date=str(info.get("releaseDate") or ""),
            lyrics=lyrics,
            cover_url=cover,
            files=files,
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/play_detail/{song_id}",
            extra=_remainder(info, "songName artist album albumId pic htsPic formats lrclist"),
        )
        if lyrics and any(isinstance(row, dict) and "time" in row for row in lrc_list):
            # 酷我逐行分开给出时间和正文。展示仍用正文，导出保留原始时间精度。
            detail.extra["lrclist"] = [
                {key: row[key] for key in ("time", "lineLyric") if key in row}
                for row in lrc_list if isinstance(row, dict) and isinstance(row.get("lineLyric"), str)]
        elif not lyrics and reason == "返回格式异常":
            detail.fetch_warnings.append("歌词返回格式异常，歌曲详情仍可用")
        if not all((song_name, detail.duration, detail.singer, detail.album_name, detail.cover_url)):
            web = self._web_song_detail(song_id)
            if web is not None:
                merge_song_details(detail, web)
            elif not song_name:
                detail.fetch_warnings.append("单曲详情未返回，已保留同一歌曲的歌词")
        return detail

    def _web_song_detail(self, song_id: str) -> Optional[SongInfo]:
        """移动端详情接口返回“音乐查询失败”时，回退网页接口补齐基础详情。

        兜底只请求酷我官方固定主机且不跟随重定向；网页接口不提供歌词时
        保留空歌词，由页面提示平台暂未提供歌词。
        """
        try:
            with get_client(timeout=15) as client:
                token = kuwo_web_token(client)
                secret = kuwo_secret(token) if token else ""
                if not secret:
                    return None
                headers = make_headers(
                    referer=f"https://www.kuwo.cn/play_detail/{song_id}",
                    extra={
                        "Secret": secret,
                        "Cookie": f"{KUWO_COOKIE_KEY}={token}",
                        "csrf": token,
                        "X-Requested-With": "XMLHttpRequest",
                    },
                )
                response = client.get(
                    self.WEB_DETAIL_URL,
                    params={
                        "mid": song_id, "httpsStatus": "1",
                        "reqId": str(uuid.uuid4()), "plat": "web_www", "from": "",
                    },
                    headers=headers,
                    follow_redirects=False,
                )
        except Exception:
            return None
        if response.status_code != 200 or len(response.text) > 1_000_000:
            return None
        payload = safe_json(response.text)
        if not isinstance(payload, dict) or payload.get("code") != 200:
            return None
        info = payload.get("data")
        if not isinstance(info, dict) or not _same_song(info, song_id):
            return None
        song_name = str(info.get("name") or info.get("songName") or "").strip()
        if not song_name:
            return None
        album_id = info.get("albumid", info.get("albumId", ""))
        album_id = "" if album_id in (None, 0, "0") else str(album_id)
        duration_raw = info.get("duration") or info.get("songTime") or 0
        return SongInfo(
            song_id=str(song_id),
            song_name=song_name,
            title=song_name,
            singer=str(info.get("artist") or "").strip(),
            album_name=str(info.get("album") or "").strip(),
            album_id=album_id,
            **duration_fields(duration_raw),
            language=_detect_lang(song_name),
            cover_url=str(info.get("pic") or info.get("albumpic") or info.get("pic120") or ""),
            release_date=str(info.get("releaseDate") or ""),
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/play_detail/{song_id}",
            extra=_remainder(info, "name artist album albumid pic albumpic pic120 releaseDate online"),
        )

    # ------------------------------------------------------------------
    def get_album(self, album_id: str, *, max_songs: int | None = None) -> Optional[AlbumInfo]:
        if not album_id or album_id == "0":
            return None
        try:
            album = self._get_album_legacy(album_id, max_songs=max_songs)
        except Exception:
            album = None
        if album is not None:
            return album
        page_size = max(1, min(int(max_songs), 100)) if max_songs is not None else 100
        params = {"albumid": album_id, "pn": 1, "rn": page_size, "httpsStatus": 1}
        headers = make_headers(referer="http://www.kuwo.cn/", extra={"csrf": "", "X-Requested-With": "XMLHttpRequest"})
        with get_client() as client:
            try:
                client.get("http://www.kuwo.cn/", headers=make_headers())
            except Exception:
                pass
            resp = client.get("http://www.kuwo.cn/api/www/album/albumInfo", params=params, headers=headers)
        data = safe_json(resp.text)
        if not data or data.get("code") != 200:
            return None

        info = fields(data.get("data"))
        returned_id = info.get("albumid") or info.get("albumId") or info.get("id")
        if not info or returned_id and str(returned_id) != str(album_id):
            return None
        songs_data = info.get("musicList", [])
        album_name = info.get("name", info.get("album", ""))

        album_songs = [
            SongInfo(
                song_id=str(item.get("rid", "")),
                song_name=item.get("name", ""),
                singer=item.get("artist", ""),
                album_name=album_name, album_id=album_id,
                **duration_fields(item.get("duration")),
                platform=self.platform, platform_name=self.platform_name,
                url=f"http://www.kuwo.cn/play_detail/{item.get('rid', '')}",
                extra=_remainder(item, "rid name artist"),
            ) for item in map(fields, songs_data[:page_size]) if item.get("rid")
        ]

        return AlbumInfo(
            album_id=album_id, album_name=album_name, title=album_name,
            singer=info.get("artist", ""),
            release_date=info.get("releaseDate", ""),
            description=info.get("info") or info.get("desc") or "",
            company=info.get("company") if isinstance(info.get("company"), str) else "",
            language=_detect_lang(album_name),
            cover_url=info.get("pic", info.get("htsPic", "")),
            song_count=len(album_songs), songs=album_songs,
            platform=self.platform, platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/album_detail/{album_id}",
            extra=_remainder(info, "name album artist releaseDate info desc pic htsPic musicList"),
        )

    # ------------------------------------------------------------------
    def _rs(self, params: dict) -> dict:
        """search.kuwo.cn/r.s 老接口（游客可用，返回 JSON）"""
        base = {"encoding": "utf8", "rformat": "json", "mobi": 1}
        base.update(params)
        headers = make_headers(referer="https://www.kuwo.cn/")
        with get_client() as client:
            resp = client.get("http://search.kuwo.cn/r.s", params=base, headers=headers)
        return safe_json(resp.text) or {}

    def _get_album_legacy(self, album_id: str, *, max_songs: int | None = None) -> Optional[AlbumInfo]:
        """专辑详情走老接口 stype=albuminfo（www 接口有反爬）"""
        page_size = max(1, min(int(max_songs), 200)) if max_songs is not None else 200
        data = fields(self._rs({"stype": "albuminfo", "albumid": album_id, "pn": 0, "rn": page_size}))
        name = data.get("name") or data.get("album") or ""
        if not name or data.get("albumid") and str(data["albumid"]) != str(album_id):
            return None
        songs = []
        for item in map(fields, (data.get("musiclist") or [])[:page_size]):
            rid = str(item.get("rid") or item.get("id") or "").replace("MUSIC_", "")
            if not rid:
                continue
            songs.append(SongInfo(
                song_id=rid,
                song_name=item.get("name", ""),
                singer=item.get("artist", "") or data.get("artist", ""),
                album_name=name,
                album_id=album_id,
                **duration_fields(item.get("duration")),
                language=_detect_lang(item.get("name", "")),
                platform=self.platform,
                platform_name=self.platform_name,
                url=f"http://www.kuwo.cn/play_detail/{rid}",
                extra=_remainder(item, "rid id name artist"),
            ))
        return AlbumInfo(
            album_id=album_id,
            album_name=name,
            title=name,
            singer=data.get("artist", ""),
            singer_id=str(data.get("artistid", "")),
            release_date=data.get("pub", "") or data.get("releaseDate", ""),
            description=data.get("info") or data.get("desc") or "",
            company=data.get("company") if isinstance(data.get("company"), str) else "",
            language=_detect_lang(name),
            cover_url=data.get("hts_img", "") or data.get("img", "") or data.get("pic", ""),
            song_count=int(data.get("songnum") or len(songs)),
            songs=songs,
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/album_detail/{album_id}",
            extra=_remainder(data, "name album artist artistid pub releaseDate info hts_img img pic songnum musiclist"),
        )

    # ------------------------------------------------------------------
    # 专辑搜索 / ID 解析
    def search_album(self, keyword: str, limit: int = 30) -> list[AlbumInfo]:
        data = self._rs({"all": keyword, "ft": "album", "pn": 0, "rn": limit})
        albums = []
        for item in data.get("albumlist") or []:
            album_id = str(item.get("albumid") or item.get("id") or "")
            name = item.get("name") or item.get("falbum") or item.get("album") or ""
            if not album_id or not name:
                continue
            albums.append(AlbumInfo(
                album_id=album_id,
                album_name=name,
                title=name,
                singer=item.get("artist") or "",
                singer_id=str(item.get("artistid") or ""),
                release_date=item.get("pub", "") or item.get("releaseDate", ""),
                description=item.get("info", ""),
                cover_url=item.get("hts_img", "") or item.get("img", ""),
                song_count=int(item.get("musiccnt") or item.get("songnum") or 0),
                platform=self.platform,
                platform_name=self.platform_name,
                url=f"http://www.kuwo.cn/album_detail/{album_id}",
                extra=_remainder(item, "albumid id name falbum album artist artistid pub releaseDate info hts_img img songnum"),
            ))
        return albums

    @staticmethod
    def extract_album_id(text: str) -> str:
        """album_detail/{id}、albumid={id} 或纯数字"""
        s = (text or "").strip()
        if not s:
            return ""
        m = (re.search(r"/album_detail/(\d+)", s)
             or re.search(r"albumid=(\d+)", s))
        if m:
            return m.group(1)
        if s.isdigit():
            return s
        return ""

    # ------------------------------------------------------------------
    # 歌手主页
    def search_artist(self, keyword: str, limit: int = 10) -> list[dict]:
        data = self._rs({"all": keyword, "ft": "artist", "pn": 0, "rn": limit})
        artists = []
        for item in data.get("abslist") or []:
            aid = str(item.get("ARTISTID") or item.get("DC_TARGETID") or "")
            name = item.get("ARTIST") or ""
            if not aid or not name:
                continue
            artists.append({
                "id": aid,
                "name": name,
                "pic": item.get("hts_PICPATH") or item.get("PICPATH") or "",
                "song_count": int(item.get("SONGNUM") or 0),
                "album_count": int(item.get("ALBUMNUM") or 0),
                "desc": item.get("desc") or item.get("DESC") or "",
            })
        return artists

    def get_artist(self, artist_id: str, name: str = "", *, max_songs: int | None = None) -> Optional[dict]:
        info = {}
        if name:
            for cand in self.search_artist(name, 10):
                if str(cand.get("id")) == str(artist_id):
                    info = cand
                    break
        if not info:
            data = self._rs({"stype": "artistinfo", "artistid": artist_id})
            if not (data.get("name") or data.get("ARTIST") or data.get("artist")):
                return None
            info = {
                "id": artist_id,
                "name": data.get("name") or data.get("ARTIST") or data.get("artist") or "",
                "pic": data.get("hts_pic") or data.get("pic") or "",
                # artistinfo 接口用 musicnum/albumnum，songnum 只在搜索结果里出现
                "song_count": int(data.get("songnum") or data.get("musicnum") or 0),
                "album_count": int(data.get("albumnum") or 0),
                "desc": data.get("desc") or data.get("info") or "",
            }
        artist_name = info.get("name") or name
        if not artist_name:
            return None

        songs, seen = [], set()
        song_limit = max(1, min(int(max_songs), 80)) if max_songs is not None else 80
        for song in self._do_search(artist_name, 1, song_limit):
            if str(song.extra.get("ARTISTID") or "") != str(artist_id):
                continue
            if song.song_id in seen:
                continue
            seen.add(song.song_id)
            songs.append(song)

        albums = [a for a in self.search_album(artist_name, 40)
                  if str(a.singer_id) == str(artist_id)]

        return {
            "id": artist_id,
            "name": artist_name,
            "pic": info.get("pic") or "",
            "desc": info.get("desc") or "",
            "song_count": info.get("song_count") or len(songs),
            "album_count": info.get("album_count") or len(albums),
            "url": f"https://www.kuwo.cn/singer_detail/{artist_id}",
            "songs": songs,
            "albums": albums,
        }

    @staticmethod
    def extract_artist_id(text: str) -> str:
        """singer_detail/{id}、artist_detail/{id}、artistid={id} 或纯数字

        酷我站点复制出来的歌手主页链接是 /singer_detail/{id}（SSR 页，带 singerInfo），
        /artist_detail/{id} 只是历史别名，两个都要认。
        """
        s = (text or "").strip()
        if not s:
            return ""
        m = (re.search(r"/(?:singer|artist)_detail/(\d+)", s)
             or re.search(r"artistid=(\d+)", s))
        if m:
            return m.group(1)
        if s.isdigit():
            return s
        return ""

    # ------------------------------------------------------------------
    def get_playlist(self, playlist_id: str, *, max_songs: int | None = None) -> Optional[PlaylistInfo]:
        """酷我歌单解析：nplserver pl.svc 老接口（游客可用，分页，偶发抽风重试一次）"""
        result = self._get_playlist_once(playlist_id, max_songs=max_songs)
        if result is None:
            result = self._get_playlist_once(playlist_id, max_songs=max_songs)
        return result

    def _get_playlist_once(self, playlist_id: str, *, max_songs: int | None = None) -> Optional[PlaylistInfo]:
        headers = make_headers(referer="http://www.kuwo.cn/")
        songs: list[SongInfo] = []
        total, title, creator, cover, desc, playnum = 0, "", "", "", "", 0
        pn = 0
        if max_songs is not None:
            max_songs = max(1, min(int(max_songs), 5000))
        with get_client() as client:
            while True:
                page_size = min(100, max_songs - len(songs)) if max_songs is not None else 100
                if page_size <= 0:
                    break
                resp = client.get(self.NPL_URL,
                                  params={"op": "getlistinfo", "pid": playlist_id, "pn": pn, "rn": page_size,
                                          "encode": "utf8", "keyset": "pl2012", "identity": "kuwo",
                                          "pcmp4": 1, "vipver": "MUSIC_9.0.5.0_W1", "newver": 1},
                                  headers=headers)
                data = safe_json(resp.text)
                if not data:
                    break
                if pn == 0:
                    title = data.get("title", "") or ""
                    creator = data.get("uname", "") or ""
                    cover = data.get("pic", "") or ""
                    desc = data.get("info", "") or ""
                    playnum = int(data.get("playnum", 0) or 0)
                    total = int(data.get("total", 0) or 0)
                batch = data.get("musiclist") or []
                if not batch:
                    break
                songs.extend(self._parse_npl_song(item) for item in batch[:page_size])
                if max_songs is not None and len(songs) >= max_songs:
                    break
                if total and len(songs) >= total:
                    break
                if len(batch) < 100:
                    break
                pn += 1
                if pn > 50:  # 防御性上限 5000 首
                    break
        if not title and not songs:
            return None

        return PlaylistInfo(
            playlist_id=str(playlist_id),
            name=title,
            creator=creator,
            cover_url=cover,
            description=desc,
            song_count=total or len(songs),
            play_count=playnum,
            songs=songs,
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/playlist_detail/{playlist_id}",
            extra={},
        )

    def _parse_npl_song(self, item: dict) -> SongInfo:
        """nplserver 歌单曲目解析"""
        song_name = item.get("name", "") or item.get("displaysongname", "")
        singer = item.get("artist", "") or item.get("displayartistname", "") or item.get("FARTIST", "")
        album_name = item.get("album", "") or item.get("displayalbumname", "")
        pic = item.get("albumpic", "") or item.get("musicPic", "")
        pic = re.sub(r"/(\d+)/", "/700/", pic, count=1) if pic else ""
        return SongInfo(
            song_id=str(item.get("id", "")),
            song_name=song_name,
            title=song_name,
            singer=singer,
            album_name=album_name,
            album_id=str(item.get("albumid", "") or ""),
            duration=parse_duration(item.get("duration", 0)),
            interval=int(item.get("duration", 0)) if str(item.get("duration", "")).isdigit() else 0,
            language=_detect_lang(song_name),
            cover_url=pic,
            files=_parse_minfo(item.get("MINFO", "")),
            pay=_parse_payinfo(item.get("payInfo")),
            platform=self.platform,
            platform_name=self.platform_name,
            url=f"http://www.kuwo.cn/play_detail/{item.get('id', '')}",
            extra=_remainder(item, "id name artist album albumid albumpic musicPic duration MINFO N_MINFO payInfo displaysongname displayartistname displayalbumname FARTIST FSONGNAME FALBUM AARTIST"),
        )

    # ------------------------------------------------------------------
    def get_play_url(self, song_id: str) -> str:
        """酷我播放直链 - antiserver 格式"""
        # song_id 即 rid (不含 MUSIC_ 前缀)
        return f"http://antiserver.kuwo.cn/anti.s?format=mp3&rid=MUSIC_{song_id}&response=res&type=convert_url&br=128kmp3"

    # ------------------------------------------------------------------
    @staticmethod
    def extract_song_id(text: str) -> str:
        """从输入解析歌曲 rid：play_detail/xxx、yinyue/xxx、rid=xxx 或纯数字"""
        s = (text or "").strip()
        if not s:
            return ""
        m = re.search(r"play_detail/(\d+)", s) or re.search(r"yinyue/(\d+)", s) \
            or re.search(r"[?&]rid=(\d+)", s)
        if m:
            return m.group(1)
        if s.isdigit():
            return s
        return ""

    @staticmethod
    def extract_playlist_id(text: str) -> str:
        """从输入解析歌单 pid：playlist_detail/xxx、pid=xxx 或纯数字"""
        s = (text or "").strip()
        if not s:
            return ""
        m = re.search(r"playlist_detail/(\d+)", s) or re.search(r"[?&]pid=(\d+)", s) \
            or re.search(r"/playlists/(\d+)", s)
        if m:
            return m.group(1)
        if s.isdigit():
            return s
        return ""


# ------------------------------------------------------------------

def _parse_formats(formats) -> list[FileInfo]:
    """详情格式元数据；码率统一 bps，音频扩展名不夹带数字。"""
    files = []
    if isinstance(formats, str):
        for code in formats.upper().split("|"):
            match = re.fullmatch(r"(MP3|OGG|WMA|AAC)(\d+)", code)
            if match:
                files.append(FileInfo(quality=f"{match.group(2)}kbps",
                                      extension=match.group(1).lower(),
                                      bitrate=int(match.group(2)) * 1000))
            elif code in ("ALFLAC", "FLAC", "APE"):
                ext = "flac" if code in ("ALFLAC", "FLAC") else "ape"
                files.append(FileInfo(quality=ext.upper(), extension=ext))
    elif isinstance(formats, dict):
        for key in ("128kbps", "192kbps", "320kbps", "flac", "ape"):
            url = formats.get(key)
            if not isinstance(url, str) or not url:
                continue
            rate = int(key[:-4]) * 1000 if key.endswith("kbps") else 0
            ext = "mp3" if rate else key
            files.append(FileInfo(quality=key if rate else key.upper(),
                                  url=url, extension=ext, bitrate=rate))
    return files


def _parse_minfo(minfo: str) -> list[FileInfo]:
    """解析 nplserver MINFO 音质串：level:p,bitrate:300,format:ogg,size:6.18Mb;..."""
    files = []
    if not minfo:
        return files
    for seg in minfo.split(";"):
        kv = {}
        for part in seg.split(","):
            if ":" in part:
                k, v = part.split(":", 1)
                kv[k] = v
        fmt = kv.get("format", "")
        if not fmt or fmt in ("mgg", "mflac"):  # 跳过加密格式
            continue
        size = 0
        m = re.match(r"^([\d.]+)([KM]?)b$", kv.get("size", ""), re.I)
        if m:
            size = int(float(m.group(1)) * (1024 if m.group(2).upper() == "K" else 1024 * 1024))
        files.append(FileInfo(quality=f"{kv.get('bitrate', '')}kbps" if fmt == "mp3" else fmt.upper(),
                              size=size, extension=fmt.lower(),
                              bitrate=int(kv.get("bitrate", 0) or 0)))
    return files


def _parse_payinfo(pay: dict) -> PayInfo:
    if not isinstance(pay, dict):
        return PayInfo()
    fee_type = pay.get("feeType") or {}
    fee = 0
    if isinstance(fee_type, dict):
        for v in fee_type.values():
            try:
                if str(v) not in ("0", ""):
                    fee = max(fee, int(v))
            except (TypeError, ValueError):
                pass
    return PayInfo(
        fee=fee,
        pay_play=1 if str(pay.get("cannotOnlinePlay", "0")) == "1" else 0,
        pay_down=1 if str(pay.get("cannotDownload", "0")) == "1" else 0,
    )


def _detect_lang(name: str) -> str:
    if not name: return ""
    if re.search(r'[\u4e00-\u9fff]', name): return "国语"
    if re.search(r'[\u3040-\u309f\u30a0-\u30ff]', name): return "日语"
    if re.search(r'[\uac00-\ud7af]', name): return "韩语"
    return "外语"


def _remainder(obj: dict, exclude: str) -> dict:
    skip = set(exclude.split())
    return {k: v for k, v in obj.items() if k not in skip}


def _match_any(keyword: str, song_name: str, singer: str) -> bool:
    parts = keyword.strip().split()
    if len(parts) <= 1:
        return True
    sn = (song_name or "").lower()
    si = (singer or "").lower()
    # 多词搜索：最长片段（通常是歌手名）必须命中歌手或歌名
    longest = max(parts, key=len).lower()
    if len(longest) >= 2 and longest not in si and longest not in sn:
        return False
    # 其他片段至少命中一个
    for p in parts:
        p = p.lower()
        if len(p) >= 2 and (p in sn or p in si):
            return True
    return False
